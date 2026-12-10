"""Явный разделяемый контекст состояния и зависимостей для сервисов обходчика."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any

from .config import Config
from .crawler_helpers import AbortScan
from .models import CrawlerMetrics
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
    navigator: Any
    manual_answers: dict
    bot: str
    media_dir: Path | None
    volatile: list[re.Pattern]
    graph: NavigationGraph
    planner: RoutePlanner
    executor: NavigationExecutor
    metrics: CrawlerMetrics = field(default_factory=CrawlerMetrics)
    action_retries: dict[str, int] = field(default_factory=dict)
    stopped: bool = False
    exhausted_unexplored: bool = False
    run_started: bool = False
    run_actions: int = 0
    current_screen_id: str | None = None
    current_msg: Any = None
    current_msg_rowid: int | None = None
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

    def set_position(self, screen_id: str, msg: Any, msg_rowid: int | None) -> None:
        self.current_screen_id = screen_id
        self.current_msg = msg
        self.current_msg_rowid = msg_rowid

    def bump_errors(self) -> None:
        self.consecutive_errors += 1
        if self.consecutive_errors >= self.cfg.max_consecutive_errors:
            raise AbortScan("too many consecutive errors")

    def reset_errors(self) -> None:
        self.consecutive_errors = 0
