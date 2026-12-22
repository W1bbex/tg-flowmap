"""Явный разделяемый контекст состояния и зависимостей для сервисов обходчика."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .crawler_helpers import AbortScan
from .divergent_contexts import (
    load_divergent_contexts as _load_divergent_contexts,
)
from .divergent_contexts import (
    save_divergent_contexts as _save_divergent_contexts,
)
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
    manual_answers: dict[str, Any]
    bot: str
    media_dir: Path | None
    volatile: list[re.Pattern[str]]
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

    def save_divergent_contexts(self) -> None:
        _save_divergent_contexts(self)

    def load_divergent_contexts(self) -> None:
        _load_divergent_contexts(self)

    def bump_errors(self) -> None:
        self.consecutive_errors += 1
        if self.consecutive_errors >= self.cfg.max_consecutive_errors:
            raise AbortScan("too many consecutive errors")

    def reset_errors(self) -> None:
        self.consecutive_errors = 0
