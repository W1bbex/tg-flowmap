"""Явный разделяемый контекст состояния и зависимостей для сервисов обходчика."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any

from .config import Config
from .crawler_helpers import AbortScan
from .models import CrawlerMetrics, NavigatorProtocol
from .navigation_executor import NavigationExecutor
from .navigation_graph import NavigationGraph
from .route_planner import RoutePlanner
from .safety import SafetyFilter
from .state import State
from .timeline_log import ActionLogger


@dataclass
class CrawlerContext:
    """Хранит зависимости, метрики и текущую позицию DAST-обходчика."""

    cfg: Config
    state: State
    logger: ActionLogger
    safety: SafetyFilter
    navigator: NavigatorProtocol
    manual_answers: dict
    bot: str
    media_dir: Path | None
    volatile: list[re.Pattern]
    graph: NavigationGraph
    planner: RoutePlanner
    executor: NavigationExecutor
    metrics: CrawlerMetrics = field(default_factory=CrawlerMetrics)
    action_retries: dict[str, int] = field(default_factory=dict)
    action_attempts: dict[str, int] = field(default_factory=dict)
    stopped: bool = False
    exhausted_unexplored: bool = False
    run_started: bool = False
    run_actions: int = 0
    current_screen_id: str | None = None
    current_msg: Any = None
    current_msg_rowid: int | None = None
    current_route_id: str | None = None
    last_observed_route_id: str | None = None
    base_fp_by_screen: dict[str, str] = field(default_factory=dict)
    primary_entry_context: dict[str, str] = field(default_factory=dict)
    divergent_base_fps: set[str] = field(default_factory=set)
    alt_entry_routes: list[dict[str, Any]] = field(default_factory=list)
    probed_alt_entries: set[tuple[str, str]] = field(default_factory=set)
    depth_limited_alt_probes: int = 0
    consecutive_errors: int = 0

    def actions_count(self) -> int:
        return int(self.state.progress_get(self.bot, "actions", "0"))

    def ensure_action_budget(self) -> None:
        """Проверяет остаток бюджета действий строго до отправки внешнего запроса."""
        if self.actions_count() >= self.cfg.max_actions_per_bot:
            raise AbortScan("max_actions_per_bot reached")

    async def ensure_action_budget_async(self) -> None:
        await asyncio.to_thread(self.ensure_action_budget)

    def mark_run_started(self) -> None:
        if not self.run_started:
            self.run_started = True
            self.state.progress_set(self.bot, "run_started", "1")

    def record_button_press(
        self, button_type: str | None, outcome: Any | None = None, purpose: str = "explore"
    ) -> int:
        """Единая точка учёта отправки нажатия кнопки (тип, назначение, неуспешная отправка)."""
        reached_telegram = (
            True
            if outcome is None
            else (bool(getattr(outcome, "delivered", False)) or getattr(outcome, "kind", "") != "error")
        )
        if reached_telegram:
            if button_type == "callback":
                self.metrics.callbacks_pressed += 1
                self.state.metric_incr(self.bot, "callbacks_pressed", 1)
            elif button_type == "reply":
                self.metrics.reply_buttons_pressed += 1
                self.state.metric_incr(self.bot, "reply_buttons_pressed", 1)
            if purpose == "explore":
                self.metrics.explore_button_presses += 1
                self.state.metric_incr(self.bot, "explore_button_presses", 1)
            elif purpose == "local_nav":
                self.metrics.local_nav_button_presses += 1
                self.state.metric_incr(self.bot, "local_nav_button_presses", 1)
            elif purpose == "replay":
                self.metrics.replay_button_presses += 1
                self.state.metric_incr(self.bot, "replay_button_presses", 1)
        else:
            self.metrics.failed_button_sends += 1
            self.state.metric_incr(self.bot, "failed_button_sends", 1)
        return self.bump_action()

    def bump_action(self) -> int:
        """Считает каждое Telegram-действие в общем бюджете."""
        n = self.state.progress_incr(self.bot, "actions")
        self.run_actions += 1
        self.state.progress_incr(self.bot, "run_actions")
        self.metrics.telegram_actions += 1
        self.state.metric_incr(self.bot, "telegram_actions", 1)
        if n > self.cfg.max_actions_per_bot:
            raise AbortScan("max_actions_per_bot reached")
        return n

    def set_position(
        self,
        screen_id: str,
        msg: Any,
        msg_rowid: int | None,
        route_id: str | None = None,
    ) -> None:
        self.current_screen_id = screen_id
        self.current_msg = msg
        self.current_msg_rowid = msg_rowid
        self.current_route_id = route_id

    @staticmethod
    def _serialize_alt_route(alt: dict[str, Any]) -> dict[str, Any]:
        copy_alt = dict(alt)
        cb_map = alt.get("callbacks_by_pos") or {}
        serialized_cbs: list[list[Any]] = []
        for pos, raw_cb in cb_map.items():
            if isinstance(pos, (tuple, list)) and len(pos) == 3:
                if isinstance(raw_cb, (bytes, bytearray)):
                    serialized_cbs.append([pos[0], pos[1], pos[2], "b64", base64.b64encode(raw_cb).decode("ascii")])
                elif isinstance(raw_cb, str):
                    serialized_cbs.append([pos[0], pos[1], pos[2], "str", raw_cb])
        copy_alt["callbacks_by_pos"] = serialized_cbs
        return copy_alt

    @staticmethod
    def _deserialize_alt_route(raw: Any) -> dict[str, Any] | None:
        if not isinstance(raw, dict) or not raw.get("original_screen_id") or not raw.get("entry_context"):
            return None
        copy_alt = dict(raw)
        cb_map: dict[tuple[Any, Any, Any], Any] = {}
        for item in raw.get("callbacks_by_pos") or []:
            if isinstance(item, list) and len(item) == 5:
                r, c, bt, kind, val = item
                if kind == "b64" and isinstance(val, str):
                    try:
                        cb_map[(r, c, bt)] = base64.b64decode(val.encode("ascii"))
                    except ValueError:
                        continue
                elif kind == "str":
                    cb_map[(r, c, bt)] = val
        copy_alt["callbacks_by_pos"] = cb_map
        return copy_alt

    def save_divergent_contexts(self) -> None:
        payload = {
            "divergent_base_fps": sorted(self.divergent_base_fps),
            "primary_entry_context": dict(self.primary_entry_context),
            "probed_alt_entries": sorted([sid, ck] for sid, ck in self.probed_alt_entries),
            "alt_entry_routes": [self._serialize_alt_route(a) for a in self.alt_entry_routes],
            "depth_limited_alt_probes": int(self.depth_limited_alt_probes),
        }
        self.state.progress_set(
            self.bot,
            "divergent_contexts",
            json.dumps(payload, ensure_ascii=False),
        )

    def _merge_primary_and_probed(self, data: dict[str, Any]) -> None:
        fps = data.get("divergent_base_fps")
        if isinstance(fps, list):
            self.divergent_base_fps.update(str(fp) for fp in fps if fp)
        prim = data.get("primary_entry_context")
        if isinstance(prim, dict):
            for key, val in prim.items():
                if isinstance(key, str) and isinstance(val, str) and key and val:
                    self.primary_entry_context.setdefault(key, val)
        probed = data.get("probed_alt_entries")
        if isinstance(probed, list):
            for item in probed:
                if isinstance(item, list) and len(item) == 2:
                    self.probed_alt_entries.add((str(item[0]), str(item[1])))
        dl = data.get("depth_limited_alt_probes")
        if isinstance(dl, int) and dl >= 0:
            self.depth_limited_alt_probes = dl

    def _merge_alt_entry_routes(self, raw_alts: Any) -> None:
        if not isinstance(raw_alts, list):
            return
        existing = {
            (a.get("original_screen_id"), a.get("entry_context"))
            for a in self.alt_entry_routes
        }
        for raw_alt in raw_alts:
            parsed = self._deserialize_alt_route(raw_alt)
            if parsed is None:
                continue
            key = (parsed.get("original_screen_id"), parsed.get("entry_context"))
            if key not in existing and key not in self.probed_alt_entries:
                existing.add(key)
                self.alt_entry_routes.append(parsed)

    def load_divergent_contexts(self) -> None:
        raw = self.state.progress_get(self.bot, "divergent_contexts", "")
        if not raw or raw == "0":
            return
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(data, dict):
            return
        self._merge_primary_and_probed(data)
        self._merge_alt_entry_routes(data.get("alt_entry_routes"))

    def bump_errors(self) -> None:
        self.consecutive_errors += 1
        if self.consecutive_errors >= self.cfg.max_consecutive_errors:
            raise AbortScan("too many consecutive errors")

    def reset_errors(self) -> None:
        self.consecutive_errors = 0
