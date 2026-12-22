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
from .alt_branch_prober import AltBranchProber, queue_alt_entry_if_eligible
from .config import Config
from .crawler_context import CrawlerContext
from .crawler_helpers import AbortScan, run_db_shielded
from .fingerprint import route_fingerprint, route_id_of
from .frontier_explorer import FrontierExplorer
from .models import NavigatorProtocol, ScreenRef
from .navigation_executor import NavigationExecutor
from .navigation_graph import NavigationGraph
from .observer import ScreenObserver
from .recovery import RecoveryService
from .route_planner import NavigationPlan, RoutePlanner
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
        navigator: NavigatorProtocol,
        manual_answers: dict[str, Any],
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
        self.context.load_divergent_contexts()

        self.observer = ScreenObserver(
            self.context,
            on_alt_entry_candidate=queue_alt_entry_if_eligible,
        )
        self.recovery = RecoveryService(
            self.context,
            observer=self.observer,
        )
        self.frontier_explorer = FrontierExplorer(
            self.context,
            observer=self.observer,
            recovery=self.recovery,
        )
        self.action_runner = ActionRunner(
            self.context,
            observer=self.observer,
            recovery=self.recovery,
            frontier_explorer=self.frontier_explorer,
        )
        self.recovery.set_local_path_executor(self.action_runner.execute_local_path)
        self.alt_prober = AltBranchProber(
            self.context,
            observer=self.observer,
            recovery=self.recovery,
        )

    def _load_metrics(self) -> None:
        ctx = self.context
        m = ctx.state.metrics_all(ctx.bot)
        for k, v in m.items():
            if hasattr(ctx.metrics, k):
                setattr(ctx.metrics, k, v)

    def _prepare_run_state(self, resume: bool) -> bool:
        """Синхронно подготавливает состояние бота к запуску/возобновлению обхода."""
        ctx = self.context
        ctx.run_started = False
        ctx.run_actions = 0
        ctx.state.set_bot_status(ctx.bot, "running")
        ctx.state.progress_set(ctx.bot, "run_started", "0")
        ctx.state.progress_set(ctx.bot, "run_actions", "0")
        ctx.state.progress_set(ctx.bot, "depth_limited_actions", "0")
        ctx.state.progress_set(ctx.bot, "limit_reason", "")
        ctx.state.progress_set(
            ctx.bot,
            "press_reply_keyboard",
            "1" if ctx.cfg.press_reply_keyboard else "0",
        )
        if resume:
            ctx.state.mark_stale_pending(ctx.bot)
            ctx.state.requeue_running_frontier(ctx.bot)
            ctx.load_divergent_contexts()
        has_screens = bool(ctx.state.screens_all(ctx.bot))
        return not has_screens or not resume or (
            ctx.planner.frontier_strategy == "graph_only" and ctx.current_screen_id is None
        )

    def _count_depth_limited_actions(self) -> int:
        ctx = self.context
        unexplored = ctx.state.unexplored_actions_all(
            ctx.bot,
            include_reply=ctx.cfg.press_reply_keyboard,
        )
        depth_by_screen = {
            s["screen_id"]: s["depth_min"]
            for s in ctx.state.screens_all(ctx.bot)
        }
        return (
            sum(
                len(acts)
                for sid, acts in unexplored.items()
                if depth_by_screen.get(sid, 0) >= ctx.cfg.max_depth
            )
            + int(ctx.depth_limited_alt_probes)
        )

    def _finalize_loop_status(self) -> str:
        """Определяет и сохраняет итоговый статус после штатного завершения _loop."""
        ctx = self.context
        if ctx.stopped or ctx.state.frontier_active_count(ctx.bot) > 0 or ctx.exhausted_unexplored:
            status = "paused"
        else:
            status = "done"
        depth_limited = self._count_depth_limited_actions()
        ctx.state.progress_set(ctx.bot, "depth_limited_actions", str(depth_limited))
        ctx.state.progress_set(ctx.bot, "limit_reason", "max_depth" if depth_limited > 0 else "")
        ctx.state.set_bot_status(ctx.bot, status)
        return status

    def _handle_abort_status(self, reason: str) -> str:
        """Фиксирует статус остановки по AbortScan."""
        ctx = self.context
        depth_limited = self._count_depth_limited_actions()
        ctx.state.progress_set(ctx.bot, "depth_limited_actions", str(depth_limited))
        if reason in ("max_actions_per_bot reached", "max_restarts_per_bot reached"):
            has_pending = (
                ctx.state.frontier_active_count(ctx.bot) > 0
                or bool(ctx.state.unexplored_actions_all(ctx.bot, include_reply=ctx.cfg.press_reply_keyboard))
                or bool(ctx.alt_entry_routes)
            )
            status = (
                "limit_reached"
                if (reason == "max_restarts_per_bot reached" or has_pending or not ctx.run_started)
                else "done"
            )
            limit_reason = (
                ("max_actions_per_bot" if reason == "max_actions_per_bot reached" else "max_restarts_per_bot")
                if status == "limit_reached"
                else ("max_depth" if depth_limited > 0 else "")
            )
            ctx.state.progress_set(ctx.bot, "limit_reason", limit_reason)
            ctx.state.set_bot_status(ctx.bot, status)
            return status
        ctx.state.progress_set(ctx.bot, "limit_reason", "max_depth" if depth_limited > 0 else "")
        ctx.state.errors_add(ctx.bot, "abort", reason)
        ctx.state.set_bot_status(ctx.bot, "error", reason)
        return "error"

    def _handle_crash_status(self, exc: Exception) -> None:
        ctx = self.context
        ctx.state.errors_add(ctx.bot, "crash", f"{type(exc).__name__}: {exc}")
        ctx.state.set_bot_status(ctx.bot, "error", str(exc))

    def _finalize_interrupted_status(self) -> None:
        ctx = self.context
        info = ctx.state.bot_info(ctx.bot)
        if info and info.get("status") == "running":
            ctx.state.set_bot_status(ctx.bot, "paused" if ctx.stopped else "error", "interrupted")

    async def run(self, resume: bool = False) -> str:
        """Запуск обхода. Возвращает финальный статус бота (done | limit_reached | paused | error)."""
        ctx = self.context
        ctx.exhausted_unexplored = False
        need_start = await asyncio.to_thread(self._prepare_run_state, resume)
        try:
            if need_start:
                started = await self._start_conversation()
                if not started:
                    await asyncio.to_thread(ctx.state.set_bot_status, ctx.bot, "error", "нет ответа на /start")
                    return "error"
            await self._loop()
            return await asyncio.to_thread(self._finalize_loop_status)
        except asyncio.CancelledError:
            await run_db_shielded(ctx.state.set_bot_status, ctx.bot, "paused", "cancelled")
            raise
        except KeyboardInterrupt:
            ctx.stopped = True
            await run_db_shielded(ctx.state.set_bot_status, ctx.bot, "paused", "interrupted")
            raise
        except AbortScan as e:
            return await run_db_shielded(self._handle_abort_status, e.reason)
        except Exception as e:  # noqa: BLE001 — краш обхода не должен ронять соседнего бота
            await run_db_shielded(self._handle_crash_status, e)
            return "error"
        finally:
            await run_db_shielded(ctx.save_divergent_contexts)
            await run_db_shielded(self._finalize_interrupted_status)

    def stop(self) -> None:
        self.context.stopped = True

    def _record_start_bump(self) -> None:
        ctx = self.context
        ctx.mark_run_started()
        ctx.bump_action()
        ctx.metrics.start_count += 1
        ctx.state.metric_incr(ctx.bot, "start_count", 1)

    def _commit_start_route(self, nav_ref: ScreenRef) -> str:
        ctx = self.context
        rfp = route_fingerprint(nav_ref.fingerprint, None, "/start")
        route_id = route_id_of(rfp)
        stored_route_id, route_created = ctx.state.upsert_route(
            ctx.bot, route_id, rfp, None, nav_ref.screen_id, [], 0
        )
        buttons = ctx.state.buttons_for_screen(ctx.bot, nav_ref.screen_id)
        allowed_types = ("callback", "reply") if ctx.cfg.press_reply_keyboard else ("callback",)
        pressable = [b for b in buttons if not b.blocked_reason and b.button_type in allowed_types]
        if route_created and (pressable or nav_ref.requires_input):
            ctx.state.push_frontier(ctx.bot, stored_route_id, nav_ref.screen_id, [], 0)
        return stored_route_id

    # ------------------------------------------------------------ сценарий обхода
    async def _start_conversation(self) -> bool:
        ctx = self.context
        await ctx.ensure_action_budget_async()
        outcome = await ctx.navigator.send_start()
        await asyncio.to_thread(self._record_start_bump)
        if outcome.message is None:
            await ctx.ensure_action_budget_async()
            outcome = await ctx.navigator.send_start()
            await asyncio.to_thread(self._record_start_bump)
        if outcome.message is None:
            return False

        nav_res = await self.observer.process_start_outcome(outcome)
        if nav_res is None:
            return False
        nav_msg, nav_ref, nav_rowid = nav_res

        root_route_id = await asyncio.to_thread(self._commit_start_route, nav_ref)
        ctx.set_position(nav_ref.screen_id, nav_msg, nav_rowid, route_id=root_route_id)
        return True

    async def _ensure_position(self, item: dict[str, Any]) -> bool:
        ctx = self.context
        item_route_id = item.get("route_id")
        has_alt = any(a.get("original_screen_id") == item["screen_id"] for a in ctx.alt_entry_routes)
        wrong_route = (
            has_alt
            and bool(item_route_id)
            and bool(ctx.current_route_id)
            and ctx.current_route_id != item_route_id
        )
        if not wrong_route and ctx.current_screen_id == item["screen_id"] and ctx.current_msg is not None:
            return True
        return await self.recovery.return_to_screen(
            item["screen_id"],
            item["path"],
            item_route_id,
            force_replay=wrong_route,
        )

    def _frontier_item_has_work(self, legacy_item: dict[str, Any]) -> bool:
        ctx = self.context
        screen_id = legacy_item["screen_id"]
        screen = ctx.state.get_screen(ctx.bot, screen_id)
        if screen is None or legacy_item["depth"] >= ctx.cfg.max_depth:
            return True
        if (
            screen["requires_input"]
            and ctx.state.progress_get(ctx.bot, f"answered:{screen_id}", "") != "1"
        ):
            return True
        pressable = self.frontier_explorer.load_pressable(screen_id)
        if not pressable:
            return True
        return any(
            b.db_id is None or not ctx.state.button_explored(ctx.bot, b.db_id)
            for b in pressable
        )

    async def _handle_frontier_item(
        self, legacy_item: dict[str, Any], visits: dict[str, int], failed_targets: set[str]
    ) -> None:
        ctx = self.context
        screen_id = legacy_item["screen_id"]
        if not await asyncio.to_thread(self._frontier_item_has_work, legacy_item):
            await asyncio.to_thread(ctx.state.finish_frontier, legacy_item["id"], "done")
            return
        visits[screen_id] = visits.get(screen_id, 0) + 1
        if visits[screen_id] > ctx.cfg.max_same_screen_visits:
            await asyncio.to_thread(ctx.state.finish_frontier, legacy_item["id"], "skipped")
            return
        try:
            positioned = await self._ensure_position(legacy_item)
            if positioned:
                explored_ok = await self.action_runner.explore(legacy_item)
                if explored_ok is False:
                    await asyncio.to_thread(ctx.state.finish_frontier, legacy_item["id"], "skipped")
                    failed_targets.add(screen_id)
                else:
                    await asyncio.to_thread(ctx.state.finish_frontier, legacy_item["id"], "done")
            else:
                await asyncio.to_thread(ctx.state.finish_frontier, legacy_item["id"], "skipped")
                failed_targets.add(screen_id)
                ctx.bump_errors()
        except AbortScan:
            await asyncio.to_thread(ctx.state.requeue_frontier, legacy_item["id"])
            raise

    def _record_local_return_success(self, plan: NavigationPlan) -> None:
        ctx = self.context
        if plan.target_screen_id is None:
            return
        ctx.planner.clear_replan_failures(plan.target_screen_id)
        ctx.metrics.successful_local_returns += 1
        ctx.metrics.avoided_replays += 1
        ctx.metrics.estimated_actions_saved += max(0, 3 - len(plan.path_edges))
        ctx.state.metric_incr(ctx.bot, "successful_local_returns", 1)
        ctx.state.metric_incr(ctx.bot, "avoided_replays", 1)

    def _record_local_path_failure(self, target_screen_id: str) -> bool:
        ctx = self.context
        fails = ctx.planner.record_local_path_failure(target_screen_id)
        ctx.metrics.replans += 1
        ctx.state.metric_incr(ctx.bot, "replans", 1)
        exhausted = fails >= ctx.cfg.max_replans_per_target
        if exhausted:
            ctx.state.errors_add(
                ctx.bot,
                "local_path_exhausted",
                f"локальный переход до экрана {target_screen_id} исчерпал {fails} попыток",
            )
        return exhausted and ctx.planner.frontier_strategy == "graph_only"

    def _record_recovery_failure(self, target_screen_id: str) -> bool:
        ctx = self.context
        fails = ctx.planner.record_replan_failure(target_screen_id)
        exhausted = fails >= ctx.cfg.max_replans_per_target
        if exhausted:
            err_type = "recovery_exhausted"
            err_msg = f"целевой экран {target_screen_id} исчерпал {fails} попыток восстановления"
        else:
            err_type = "transient_recovery_error"
            err_msg = (
                f"целевой экран {target_screen_id} "
                f"попытка восстановления {fails}/{ctx.cfg.max_replans_per_target}"
            )
        ctx.state.errors_add(ctx.bot, err_type, err_msg)
        return exhausted

    async def _handle_graph_step(self, plan: NavigationPlan, failed_targets: set[str]) -> None:
        ctx = self.context
        if plan.target_screen_id is None or plan.target_action_id is None:
            return
        if plan.plan_type == "direct":
            await self.action_runner.execute_direct_action(plan.target_screen_id, plan.target_action_id)
            return

        if plan.plan_type == "local_path":
            ok = await self.action_runner.execute_local_path(plan.path_edges)
            if ok and ctx.current_screen_id == plan.target_screen_id:
                await asyncio.to_thread(self._record_local_return_success, plan)
                await self.action_runner.execute_direct_action(plan.target_screen_id, plan.target_action_id)
                return
            if await asyncio.to_thread(self._record_local_path_failure, plan.target_screen_id):
                failed_targets.add(plan.target_screen_id)
            ctx.bump_errors()
            return

        if plan.plan_type == "recovery_start":
            ok = await self.recovery.replay_path(plan.target_screen_id, plan.recovery_path_steps, plan.recovery_route_id)
            if ok:
                ctx.planner.clear_replan_failures(plan.target_screen_id)
                await self.action_runner.execute_direct_action(plan.target_screen_id, plan.target_action_id)
                return
            if await asyncio.to_thread(self._record_recovery_failure, plan.target_screen_id):
                failed_targets.add(plan.target_screen_id)
            ctx.bump_errors()

    def _eligible_unexplored_actions(self) -> dict[str, list[dict[str, Any]]]:
        ctx = self.context
        unexplored = ctx.state.unexplored_actions_all(
            ctx.bot,
            include_reply=ctx.cfg.press_reply_keyboard,
        )
        screens = ctx.state.screens_all(ctx.bot)
        eligible = {
            screen["screen_id"]
            for screen in screens
            if screen["depth_min"] < ctx.cfg.max_depth
        }
        return {
            sid: acts for sid, acts in unexplored.items()
            if sid in eligible and acts
        }

    async def _finish_legacy_loop(self, failed_targets: set[str]) -> None:
        if failed_targets:
            self.context.exhausted_unexplored = True
            return
        if await asyncio.to_thread(self._eligible_unexplored_actions):
            self.context.exhausted_unexplored = True

    async def _loop(self) -> None:
        ctx = self.context
        visits: dict[str, int] = {}
        failed_targets: set[str] = set()
        nav_mode = getattr(ctx.cfg, "navigation_mode", "graph")

        while not ctx.stopped:
            actions_done = await asyncio.to_thread(ctx.actions_count)
            if actions_done >= ctx.cfg.max_actions_per_bot:
                raise AbortScan("max_actions_per_bot reached")
            if not ctx.run_started:
                await asyncio.to_thread(ctx.mark_run_started)

            legacy_item = await asyncio.to_thread(ctx.state.pop_frontier, ctx.bot)
            if legacy_item is not None:
                await self._handle_frontier_item(legacy_item, visits, failed_targets)
                continue

            if nav_mode == "legacy":
                await self._finish_legacy_loop(failed_targets)
                return

            eligible_unexplored = await asyncio.to_thread(self._eligible_unexplored_actions)
            unexplored = {
                sid: acts for sid, acts in eligible_unexplored.items()
                if sid not in failed_targets
            }
            if not unexplored:
                if ctx.alt_entry_routes and not eligible_unexplored:
                    await self.alt_prober.probe_next()
                    continue
                if eligible_unexplored:
                    ctx.exhausted_unexplored = True
                return

            plan = await asyncio.to_thread(
                ctx.planner.plan_next_step,
                ctx.current_screen_id,
                unexplored,
                known_routes=lambda: ctx.state.routes_all(ctx.bot),
            )
            if plan.plan_type == "exhausted":
                ctx.exhausted_unexplored = True
                await asyncio.to_thread(
                    ctx.state.errors_add,
                    ctx.bot,
                    "navigation_exhausted",
                    f"остались недостижимые экраны с неисследованными действиями ({len(unexplored)})",
                )
                return

            await self._handle_graph_step(plan, failed_targets)
