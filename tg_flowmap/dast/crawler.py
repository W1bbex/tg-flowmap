"""State-aware graph-first обходчик Telegram-ботов.

Ключевые принципы:
- Граф-первый подход (Graph-First Locality Navigation): исследование соседних веток
  через локальный переход (Back/Меню) по графу вместо постоянного /start с корня.
- Callback-data opaque: токены кнопок никогда не считаются семантическим маршрутом;
  каждая версия сообщения хранит собственные button instances; random hash не
  создаёт новый канонический экран.
- Безопасность: блокировка покупок, платежей, подтверждений, опасных reply-кнопок.
- Multi-message: поддержка цепочек сообщений (Processing -> Actual menu) во всех сценариях.
- Полный учёт action budget для всех типов действий.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from .action_runner import ActionRunner
from .config import Config
from .crawler_context import CrawlerContext
from .crawler_helpers import AbortScan, run_db_shielded
from .fingerprint import route_fingerprint, route_id_of
from .models import ButtonRef, CrawlerMetrics, ScreenRef
from .navigation_executor import NavigationExecutor
from .navigation_graph import NavigationGraph
from .observer import ScreenObserver
from .recovery import RecoveryService
from .route_planner import RoutePlanner
from .safety import SafetyFilter
from .state import State
from .timeline_log import ActionLogger


class BotCrawler:
    """Координатор обхода Telegram-бота через композицию специализированных сервисов."""

    def __init__(
        self,
        cfg: Config,
        state: State,
        logger: ActionLogger,
        safety: SafetyFilter,
        navigator,
        manual_answers: dict,
        bot: str,
        media_dir: Path | None = None,
    ):
        graph = NavigationGraph(bot, state)
        planner = RoutePlanner(
            bot,
            graph,
            recovery_start_cost=getattr(cfg, "recovery_start_cost", 3.0),
            edge_confidence_threshold=getattr(cfg, "edge_confidence_threshold", 0.6),
            max_replans_per_target=getattr(cfg, "max_replans_per_target", 2),
            frontier_strategy=getattr(cfg, "frontier_strategy", "graph_locality"),
        )
        executor = NavigationExecutor(bot, navigator, graph, safety)
        self.context = CrawlerContext(
            cfg=cfg,
            state=state,
            logger=logger,
            safety=safety,
            navigator=navigator,
            manual_answers=manual_answers,
            bot=bot,
            media_dir=media_dir,
            volatile=cfg.compiled_volatile(),
            graph=graph,
            planner=planner,
            executor=executor,
        )
        self._load_metrics()

        self.observer = ScreenObserver(self.context)
        self.recovery = RecoveryService(
            self.context,
            observer=self.observer,
            execute_local_path=lambda path_edges: self.action_runner.execute_local_path(path_edges),
        )
        self.action_runner = ActionRunner(
            self.context,
            observer=self.observer,
            recovery=self.recovery,
        )

    @property
    def cfg(self) -> Config:
        return self.context.cfg

    @cfg.setter
    def cfg(self, value: Config) -> None:
        self.context.cfg = value

    @property
    def state(self) -> State:
        return self.context.state

    @state.setter
    def state(self, value: State) -> None:
        self.context.state = value

    @property
    def logger(self) -> ActionLogger:
        return self.context.logger

    @logger.setter
    def logger(self, value: ActionLogger) -> None:
        self.context.logger = value

    @property
    def safety(self) -> SafetyFilter:
        return self.context.safety

    @safety.setter
    def safety(self, value: SafetyFilter) -> None:
        self.context.safety = value

    @property
    def navigator(self) -> Any:
        return self.context.navigator

    @navigator.setter
    def navigator(self, value: Any) -> None:
        self.context.navigator = value

    @property
    def manual_answers(self) -> dict:
        return self.context.manual_answers

    @manual_answers.setter
    def manual_answers(self, value: dict) -> None:
        self.context.manual_answers = value

    @property
    def bot(self) -> str:
        return self.context.bot

    @bot.setter
    def bot(self, value: str) -> None:
        self.context.bot = value

    @property
    def media_dir(self) -> Path | None:
        return self.context.media_dir

    @media_dir.setter
    def media_dir(self, value: Path | None) -> None:
        self.context.media_dir = value

    @property
    def volatile(self):
        return self.context.volatile

    @volatile.setter
    def volatile(self, value) -> None:
        self.context.volatile = value

    @property
    def graph(self) -> NavigationGraph:
        return self.context.graph

    @graph.setter
    def graph(self, value: NavigationGraph) -> None:
        self.context.graph = value

    @property
    def planner(self) -> RoutePlanner:
        return self.context.planner

    @planner.setter
    def planner(self, value: RoutePlanner) -> None:
        self.context.planner = value

    @property
    def executor(self) -> NavigationExecutor:
        return self.context.executor

    @executor.setter
    def executor(self, value: NavigationExecutor) -> None:
        self.context.executor = value

    @property
    def metrics(self) -> CrawlerMetrics:
        return self.context.metrics

    @metrics.setter
    def metrics(self, value: CrawlerMetrics) -> None:
        self.context.metrics = value

    @property
    def action_retries(self) -> dict[str, int]:
        return self.context.action_retries

    @action_retries.setter
    def action_retries(self, value: dict[str, int]) -> None:
        self.context.action_retries = value

    @property
    def stopped(self) -> bool:
        return self.context.stopped

    @stopped.setter
    def stopped(self, value: bool) -> None:
        self.context.stopped = value

    @property
    def _exhausted_unexplored(self) -> bool:
        return self.context.exhausted_unexplored

    @_exhausted_unexplored.setter
    def _exhausted_unexplored(self, value: bool) -> None:
        self.context.exhausted_unexplored = value

    @property
    def _current_screen_id(self) -> str | None:
        return self.context.current_screen_id

    @_current_screen_id.setter
    def _current_screen_id(self, value: str | None) -> None:
        self.context.current_screen_id = value

    @property
    def _current_msg(self) -> Any:
        return self.context.current_msg

    @_current_msg.setter
    def _current_msg(self, value: Any) -> None:
        self.context.current_msg = value

    @property
    def _current_msg_rowid(self) -> int | None:
        return self.context.current_msg_rowid

    @_current_msg_rowid.setter
    def _current_msg_rowid(self, value: int | None) -> None:
        self.context.current_msg_rowid = value

    @property
    def _consecutive_errors(self) -> int:
        return self.context.consecutive_errors

    @_consecutive_errors.setter
    def _consecutive_errors(self, value: int) -> None:
        self.context.consecutive_errors = value

    def _load_metrics(self) -> None:
        m = self.state.metrics_all(self.bot)
        for k, v in m.items():
            if hasattr(self.metrics, k):
                setattr(self.metrics, k, v)

    def _prepare_run_state(self, resume: bool) -> bool:
        """Синхронно подготавливает состояние бота к запуску/возобновлению обхода."""
        self.state.set_bot_status(self.bot, "running")
        if resume:
            self.state.mark_stale_pending(self.bot)
            self.state.requeue_running_frontier(self.bot)
        has_screens = bool(self.state.screens_all(self.bot))
        return not has_screens or not resume or (
            self.planner.frontier_strategy == "graph_only" and self._current_screen_id is None
        )

    def _finalize_loop_status(self) -> str:
        """Определяет и сохраняет итоговый статус после штатного завершения _loop."""
        if self.stopped or self.state.frontier_active_count(self.bot) > 0 or self._exhausted_unexplored:
            status = "paused"
        else:
            status = "done"
        self.state.set_bot_status(self.bot, status)
        return status

    def _handle_abort_status(self, reason: str) -> str:
        """Фиксирует статус остановки по AbortScan."""
        if reason in ("max_actions_per_bot reached", "max_restarts_per_bot reached"):
            has_pending = (
                self.state.frontier_active_count(self.bot) > 0
                or bool(self.state.unexplored_actions_all(self.bot, include_reply=self.cfg.press_reply_keyboard))
            )
            status = (
                "limit_reached"
                if (reason == "max_restarts_per_bot reached" or has_pending)
                else "done"
            )
            self.state.set_bot_status(self.bot, status)
            return status
        self.state.errors_add(self.bot, "abort", reason)
        self.state.set_bot_status(self.bot, "error", reason)
        return "error"

    def _handle_crash_status(self, exc: Exception) -> None:
        self.state.errors_add(self.bot, "crash", f"{type(exc).__name__}: {exc}")
        self.state.set_bot_status(self.bot, "error", str(exc))

    def _finalize_interrupted_status(self) -> None:
        info = self.state.bot_info(self.bot)
        if info and info.get("status") == "running":
            self.state.set_bot_status(self.bot, "paused" if self.stopped else "error", "interrupted")

    async def run(self, resume: bool = False) -> str:
        """Запуск обхода. Возвращает финальный статус бота (done | limit_reached | paused | error)."""
        self._exhausted_unexplored = False
        need_start = await asyncio.to_thread(self._prepare_run_state, resume)
        try:
            if need_start:
                started = await self._start_conversation()
                if not started:
                    await asyncio.to_thread(self.state.set_bot_status, self.bot, "error", "нет ответа на /start")
                    return "error"
            await self._loop()
            return await asyncio.to_thread(self._finalize_loop_status)
        except asyncio.CancelledError:
            await run_db_shielded(self.state.set_bot_status, self.bot, "paused", "cancelled")
            raise
        except KeyboardInterrupt:
            self.stopped = True
            await run_db_shielded(self.state.set_bot_status, self.bot, "paused", "interrupted")
            raise
        except AbortScan as e:
            return await run_db_shielded(self._handle_abort_status, e.reason)
        except Exception as e:  # noqa: BLE001 — краш обхода не должен ронять соседнего бота
            await run_db_shielded(self._handle_crash_status, e)
            return "error"
        finally:
            await run_db_shielded(self._finalize_interrupted_status)

    def stop(self) -> None:
        self.stopped = True

    def _actions(self) -> int:
        return self.context.actions_count()

    def _ensure_action_budget(self) -> None:
        """Проверяет остаток бюджета действий строго до отправки внешнего запроса."""
        self.context.ensure_action_budget()

    async def _ensure_action_budget_async(self) -> None:
        await self.context.ensure_action_budget_async()

    def _bump_action(self) -> int:
        """Считает каждое Telegram-действие в общем бюджете."""
        return self.context.bump_action()

    def _set_position(self, screen_id: str, msg, msg_rowid: int | None) -> None:
        self.context.set_position(screen_id, msg, msg_rowid)

    def _bump_errors(self) -> None:
        self.context.bump_errors()

    # ------------------------------------------------------------ делегаты сервисов
    def _capture_and_fp(self, msg, event_type: str):
        return self.observer.capture_and_fp(msg, event_type)

    async def _observe(
        self,
        msg,
        event_type: str,
        depth: int,
        parent_route_id: str | None,
        parent_path: list[dict],
        entry_action: str | None,
        entry_button_fp: str | None,
        create_route: bool = True,
        entry_extra: dict | None = None,
    ) -> tuple[ScreenRef, bool, int]:
        return await self.observer.observe(
            msg,
            event_type,
            depth,
            parent_route_id,
            parent_path,
            entry_action,
            entry_button_fp,
            create_route=create_route,
            entry_extra=entry_extra,
        )

    async def _observe_outcome_messages(
        self, outcome, depth: int, entry_prefix: str | None = None
    ) -> tuple[object, ScreenRef, int] | None:
        return await self.observer.observe_outcome_messages(outcome, depth, entry_prefix=entry_prefix)

    async def _process_start_outcome(self, outcome) -> tuple[object, ScreenRef, int] | None:
        return await self.observer.process_start_outcome(outcome)

    async def _observe_outcome_for_step(
        self, outcome, depth: int = 0
    ) -> tuple[object | None, ScreenRef | None, int | None]:
        return await self.observer.observe_outcome_for_step(outcome, depth=depth)

    async def _return_to_screen(
        self, target_screen_id: str, path: list[dict], route_id: str | None = None
    ) -> bool:
        return await self.recovery.return_to_screen(target_screen_id, path, route_id)

    async def _replay_path(
        self, target_screen_id: str, path: list[dict], route_id: str | None
    ) -> bool:
        return await self.recovery.replay_path(target_screen_id, path, route_id)

    async def _mark_stale(self, route_id: str | None, action_id: str, why: str) -> None:
        await self.recovery.mark_stale(route_id, action_id, why)

    async def _maybe_answer_input(self, screen_id: str, item: dict | None) -> None:
        await self.recovery.maybe_answer_input(screen_id, item)

    async def _execute_direct_action(self, screen_id: str, action_id: str | None) -> None:
        await self.action_runner.execute_direct_action(screen_id, action_id)

    async def _execute_local_path(self, path_edges: list[Any]) -> bool:
        return await self.action_runner.execute_local_path(path_edges)

    async def _explore(self, item: dict) -> bool:
        return await self.action_runner.explore(item)

    async def _record_press(self, b: ButtonRef, item: dict, outcome, depth: int) -> None:
        await self.action_runner.record_press(b, item, outcome, depth)

    def _record_start_bump(self) -> None:
        self._bump_action()
        self.metrics.start_count += 1
        self.state.metric_incr(self.bot, "start_count", 1)

    def _commit_start_route(self, nav_ref: ScreenRef) -> None:
        rfp = route_fingerprint(nav_ref.fingerprint, None, "/start")
        route_id = route_id_of(rfp)
        _, route_created = self.state.upsert_route(
            self.bot, route_id, rfp, None, nav_ref.screen_id, [], 0
        )
        buttons = self.state.buttons_for_screen(self.bot, nav_ref.screen_id)
        allowed_types = ("callback", "reply") if self.cfg.press_reply_keyboard else ("callback",)
        pressable = [b for b in buttons if not b.blocked_reason and b.button_type in allowed_types]
        if route_created and (pressable or nav_ref.requires_input):
            self.state.push_frontier(self.bot, route_id, nav_ref.screen_id, [], 0)

    # ------------------------------------------------------------ сценарий обхода
    async def _start_conversation(self) -> bool:
        await self._ensure_action_budget_async()
        outcome = await self.navigator.send_start()
        await asyncio.to_thread(self._record_start_bump)
        if outcome.message is None:
            await self._ensure_action_budget_async()
            outcome = await self.navigator.send_start()
            await asyncio.to_thread(self._record_start_bump)
        if outcome.message is None:
            return False

        nav_res = await self._process_start_outcome(outcome)
        if nav_res is None:
            return False
        nav_msg, nav_ref, nav_rowid = nav_res

        await asyncio.to_thread(self._commit_start_route, nav_ref)
        self._set_position(nav_ref.screen_id, nav_msg, nav_rowid)
        return True

    async def _ensure_position(self, item: dict) -> bool:
        if self._current_screen_id == item["screen_id"] and self._current_msg is not None:
            return True
        return await self._return_to_screen(item["screen_id"], item["path"], item.get("route_id"))

    async def _handle_frontier_item(
        self, legacy_item: dict, visits: dict[str, int], failed_targets: set[str]
    ) -> None:
        screen_id = legacy_item["screen_id"]
        visits[screen_id] = visits.get(screen_id, 0) + 1
        if visits[screen_id] > self.cfg.max_same_screen_visits:
            await asyncio.to_thread(self.state.finish_frontier, legacy_item["id"], "skipped")
            return
        try:
            positioned = await self._ensure_position(legacy_item)
            if positioned:
                explored_ok = await self._explore(legacy_item)
                if explored_ok is False:
                    await asyncio.to_thread(self.state.finish_frontier, legacy_item["id"], "skipped")
                    failed_targets.add(screen_id)
                else:
                    await asyncio.to_thread(self.state.finish_frontier, legacy_item["id"], "done")
            else:
                await asyncio.to_thread(self.state.finish_frontier, legacy_item["id"], "skipped")
                failed_targets.add(screen_id)
                self._bump_errors()
        except AbortScan:
            await asyncio.to_thread(self.state.requeue_frontier, legacy_item["id"])
            raise

    def _record_local_return_success(self, plan) -> None:
        self.planner.clear_replan_failures(plan.target_screen_id)
        self.metrics.successful_local_returns += 1
        self.metrics.avoided_replays += 1
        self.metrics.estimated_actions_saved += max(0, 3 - len(plan.path_edges))
        self.state.metric_incr(self.bot, "successful_local_returns", 1)
        self.state.metric_incr(self.bot, "avoided_replays", 1)

    def _record_local_path_failure(self, target_screen_id: str) -> bool:
        fails = self.planner.record_local_path_failure(target_screen_id)
        self.metrics.replans += 1
        self.state.metric_incr(self.bot, "replans", 1)
        exhausted = fails >= self.cfg.max_replans_per_target
        if exhausted:
            self.state.errors_add(
                self.bot,
                "local_path_exhausted",
                f"локальный переход до экрана {target_screen_id} исчерпал {fails} попыток",
            )
        return exhausted and self.planner.frontier_strategy == "graph_only"

    def _record_recovery_failure(self, target_screen_id: str) -> bool:
        fails = self.planner.record_replan_failure(target_screen_id)
        exhausted = fails >= self.cfg.max_replans_per_target
        if exhausted:
            err_type = "recovery_exhausted"
            err_msg = f"целевой экран {target_screen_id} исчерпал {fails} попыток восстановления"
        else:
            err_type = "transient_recovery_error"
            err_msg = (
                f"целевой экран {target_screen_id} "
                f"попытка восстановления {fails}/{self.cfg.max_replans_per_target}"
            )
        self.state.errors_add(self.bot, err_type, err_msg)
        return exhausted

    async def _handle_graph_step(self, plan, failed_targets: set[str]) -> None:
        if plan.plan_type == "direct":
            await self._execute_direct_action(plan.target_screen_id, plan.target_action_id)
            return

        if plan.plan_type == "local_path":
            ok = await self._execute_local_path(plan.path_edges)
            if ok and self._current_screen_id == plan.target_screen_id:
                await asyncio.to_thread(self._record_local_return_success, plan)
                await self._execute_direct_action(plan.target_screen_id, plan.target_action_id)
                return
            if await asyncio.to_thread(self._record_local_path_failure, plan.target_screen_id):
                failed_targets.add(plan.target_screen_id)
            self._bump_errors()
            return

        if plan.plan_type == "recovery_start":
            self.metrics.recovery_start_count += 1
            await asyncio.to_thread(self.state.metric_incr, self.bot, "recovery_start_count", 1)
            ok = await self._replay_path(plan.target_screen_id, plan.recovery_path_steps, plan.recovery_route_id)
            if ok:
                self.planner.clear_replan_failures(plan.target_screen_id)
                await self._execute_direct_action(plan.target_screen_id, plan.target_action_id)
                return
            if await asyncio.to_thread(self._record_recovery_failure, plan.target_screen_id):
                failed_targets.add(plan.target_screen_id)
            self._bump_errors()

    async def _loop(self) -> None:
        visits: dict[str, int] = {}
        failed_targets: set[str] = set()
        nav_mode = getattr(self.cfg, "navigation_mode", "graph")

        while not self.stopped:
            actions_done = await asyncio.to_thread(self._actions)
            if actions_done >= self.cfg.max_actions_per_bot:
                raise AbortScan("max_actions_per_bot reached")

            legacy_item = await asyncio.to_thread(self.state.pop_frontier, self.bot)
            if legacy_item is not None:
                await self._handle_frontier_item(legacy_item, visits, failed_targets)
                continue

            if nav_mode == "legacy":
                if failed_targets:
                    self._exhausted_unexplored = True
                else:
                    unexplored_legacy = await asyncio.to_thread(
                        self.state.unexplored_actions_all,
                        self.bot,
                        include_reply=self.cfg.press_reply_keyboard,
                    )
                    screens_legacy = await asyncio.to_thread(self.state.screens_all, self.bot)
                    eligible_legacy = {
                        screen["screen_id"]
                        for screen in screens_legacy
                        if screen["depth_min"] < self.cfg.max_depth
                    }
                    if any(sid in eligible_legacy for sid in unexplored_legacy):
                        self._exhausted_unexplored = True
                return

            unexplored = await asyncio.to_thread(
                self.state.unexplored_actions_all,
                self.bot,
                include_reply=self.cfg.press_reply_keyboard,
            )
            screens = await asyncio.to_thread(self.state.screens_all, self.bot)
            eligible = {
                screen["screen_id"]
                for screen in screens
                if screen["depth_min"] < self.cfg.max_depth
            }
            eligible_unexplored = {
                sid: acts for sid, acts in unexplored.items()
                if sid in eligible and acts
            }
            unexplored = {
                sid: acts for sid, acts in eligible_unexplored.items()
                if sid not in failed_targets
            }
            if not unexplored:
                if eligible_unexplored:
                    self._exhausted_unexplored = True
                return

            plan = await asyncio.to_thread(
                self.planner.plan_next_step,
                self._current_screen_id,
                unexplored,
                known_routes=lambda: self.state.routes_all(self.bot),
            )
            if plan.plan_type == "exhausted":
                self._exhausted_unexplored = True
                await asyncio.to_thread(
                    self.state.errors_add,
                    self.bot,
                    "navigation_exhausted",
                    f"остались недостижимые экраны с неисследованными действиями ({len(unexplored)})",
                )
                return

            await self._handle_graph_step(plan, failed_targets)
