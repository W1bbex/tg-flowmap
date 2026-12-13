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

from .action_runner import ActionRunner
from .config import Config
from .crawler_context import CrawlerContext
from .crawler_helpers import AbortScan, _outcome_event_type, run_db_shielded, select_nav_index
from .fingerprint import (
    entry_context_of,
    match_button_instance,
    route_fingerprint,
    route_id_of,
    screen_id_of,
    stable_action_id,
)
from .models import ScreenRef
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
        self.context.load_divergent_contexts()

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

    async def _ensure_position(self, item: dict) -> bool:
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

    def _frontier_item_has_work(self, legacy_item: dict) -> bool:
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
        pressable = self.action_runner._load_explore_pressable(screen_id)
        if not pressable:
            return True
        return any(
            b.db_id is None or not ctx.state.button_explored(ctx.bot, b.db_id)
            for b in pressable
        )

    async def _handle_frontier_item(
        self, legacy_item: dict, visits: dict[str, int], failed_targets: set[str]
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

    def _record_local_return_success(self, plan) -> None:
        ctx = self.context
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

    async def _handle_graph_step(self, plan, failed_targets: set[str]) -> None:
        ctx = self.context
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

    async def _enter_alt_branch(self, alt: dict):
        ctx = self.context
        from_screen = alt["from_screen"]
        parent_route = alt.get("parent_route_id")
        parent_path = alt.get("parent_path") or []
        if ctx.current_screen_id != from_screen or ctx.current_msg is None:
            ok = await self.recovery.return_to_screen(from_screen, parent_path, parent_route)
            if not ok or ctx.current_msg is None:
                return None, None

        def _prepare_entry():
            actions = ctx.state.actions_for_screen(ctx.bot, from_screen)
            act = next((a for a in actions if a["action_id"] == alt.get("action_id")), None)
            if act is None and alt.get("label"):
                act = next((a for a in actions if a["label"] == alt["label"]), None)
            if act is None:
                return None
            instances = (
                ctx.state.button_instances_for_message(ctx.current_msg_rowid)
                if ctx.current_msg_rowid
                else []
            ) or ctx.state.button_instances_for_screen(ctx.bot, from_screen)
            matched_inst, conf, _ = match_button_instance(act, instances)
            if matched_inst is None or conf < 0.8:
                return None
            btn = ctx.executor.to_button_ref(matched_inst, ctx.current_msg.id)
            if btn.blocked_reason or btn.requires_password:
                return None
            if ctx.safety is not None:
                scr_row = ctx.state.get_screen(ctx.bot, from_screen)
                scr_txt = (scr_row["text_norm"] or "") if scr_row else ""
                can_press, _ = ctx.safety.button_verdict(
                    label=btn.label,
                    button_type=btn.button_type,
                    screen_text=scr_txt,
                    callback_data=btn.callback_data,
                    requires_password=btn.requires_password,
                )
                if not can_press:
                    return None
            return btn

        entry_btn = await asyncio.to_thread(_prepare_entry)
        if entry_btn is None:
            return None, None
        await ctx.ensure_action_budget_async()
        enter_outcome = await ctx.navigator.press_button(entry_btn, ctx.current_msg.id)
        await asyncio.to_thread(ctx.record_button_press, entry_btn.button_type, enter_outcome, "local_nav")
        if enter_outcome.message is None:
            return None, None
        return enter_outcome, entry_btn

    def _alt_probe_candidates(self, original_sid: str, alt: dict) -> list[tuple[dict, set[str]]]:
        ctx = self.context
        alt_cb_by_pos = alt.get("callbacks_by_pos") or {}
        orig_msgs = ctx.state.button_instances_for_screen(ctx.bot, original_sid)
        orig_cb_by_pos = {
            (inst.get("row"), inst.get("col"), inst.get("button_type")): inst.get("callback_data")
            for inst in orig_msgs
        }
        outgoing = ctx.graph.get_outgoing(original_sid)
        allowed_types = ("callback", "reply") if ctx.cfg.press_reply_keyboard else ("callback",)
        candidates: list[tuple[int, dict, set[str]]] = []
        for act in ctx.state.actions_for_screen(ctx.bot, original_sid):
            if act.get("blocked_reason") or act.get("button_type") not in allowed_types:
                continue
            norm_lbl = (act.get("label_norm") or "").lower()
            if any(bw and bw in norm_lbl for bw in getattr(ctx.safety, "back_words", ())):
                continue
            dsts = {e.destination_screen_id for e in outgoing if e.action_id == act["action_id"]}
            if not dsts:
                continue
            pos = (act.get("row"), act.get("col"), act.get("button_type"))
            token_changed = int(alt_cb_by_pos.get(pos) == orig_cb_by_pos.get(pos))
            candidates.append((token_changed, act, dsts))
        candidates.sort(key=lambda item: item[0])
        return [(act, dsts) for _, act, dsts in candidates[:3]]

    async def _split_alt_screen(self, alt: dict, entered_msg: object, enter_kind: str) -> tuple[str, str | None, list[dict]]:
        ctx = self.context
        ctx.divergent_base_fps.add(alt["base_fp"])
        await asyncio.to_thread(ctx.save_divergent_contexts)
        split_ref, _split_created, _split_rowid = await self.observer.observe(
            entered_msg,
            _outcome_event_type(enter_kind),
            alt["depth"],
            alt["parent_route_id"],
            alt["parent_path"],
            alt["label"],
            alt["action_id"],
            create_route=True,
            entry_extra=alt.get("entry_extra"),
            context_key=alt["entry_context"],
            force_context_split=True,
        )
        split_route_id = ctx.last_observed_route_id
        split_path = list(alt["parent_path"]) + [
            {
                "screen_id": split_ref.screen_id,
                "action": alt["label"],
                "button_fp": alt["action_id"],
                **(alt.get("entry_extra") or {}),
            }
        ]

        def _retarget() -> None:
            ctx.graph.retarget_edge(
                alt["from_screen"],
                alt["action_id"],
                alt["original_screen_id"],
                split_ref.screen_id,
                result_type=enter_kind,
            )
            ctx.state.retarget_transitions(
                ctx.bot,
                alt["from_screen"],
                alt["label"],
                alt["original_screen_id"],
                split_ref.screen_id,
            )
            if alt.get("route_id"):
                ctx.state.delete_route(ctx.bot, alt["route_id"])

        await asyncio.to_thread(_retarget)
        return split_ref.screen_id, split_route_id, split_path

    async def _probe_next_alt_entry(self) -> bool:
        ctx = self.context
        if not ctx.alt_entry_routes:
            return False
        alt = ctx.alt_entry_routes[0]
        if int(alt.get("depth") or 0) >= ctx.cfg.max_depth:
            ctx.alt_entry_routes.pop(0)
            ctx.depth_limited_alt_probes += 1
            await asyncio.to_thread(ctx.save_divergent_contexts)
            return False

        alt = ctx.alt_entry_routes.pop(0)
        alt_key = (alt["original_screen_id"], alt["entry_context"])
        try:
            if alt["base_fp"] in ctx.divergent_base_fps:
                enter_outcome, _ = await self._enter_alt_branch(alt)
                if enter_outcome is None or enter_outcome.message is None:
                    ctx.probed_alt_entries.add(alt_key)
                    return False
                split_sid, split_route_id, _ = await self._split_alt_screen(
                    alt, enter_outcome.message, enter_outcome.kind
                )
                split_rowid = await asyncio.to_thread(
                    lambda: (ctx.state.latest_message_with_details(ctx.bot, split_sid) or {}).get("id")
                )
                ctx.probed_alt_entries.add(alt_key)
                ctx.set_position(split_sid, enter_outcome.message, split_rowid, route_id=split_route_id)
                await asyncio.to_thread(ctx.save_divergent_contexts)
                return True

            candidates = await asyncio.to_thread(self._alt_probe_candidates, alt["original_screen_id"], alt)
            if not candidates:
                ctx.probed_alt_entries.add(alt_key)
                return False

            enter_outcome, _ = await self._enter_alt_branch(alt)
            if enter_outcome is None or enter_outcome.message is None:
                ctx.probed_alt_entries.add(alt_key)
                return False
            nav_res = await self.observer.observe_outcome_messages(enter_outcome, depth=alt["depth"])
            if nav_res is None:
                ctx.probed_alt_entries.add(alt_key)
                return False
            entered_msg, entered_ref, entered_rowid = nav_res
            ctx.set_position(entered_ref.screen_id, entered_msg, entered_rowid)

            for idx, (cand, expected_dsts) in enumerate(candidates):
                if idx > 0 and (ctx.current_msg is not entered_msg or ctx.current_screen_id != entered_ref.screen_id):
                    enter_outcome, _ = await self._enter_alt_branch(alt)
                    if enter_outcome is None or enter_outcome.message is None:
                        break
                    nav_res2 = await self.observer.observe_outcome_messages(enter_outcome, depth=alt["depth"])
                    if nav_res2 is None:
                        break
                    entered_msg, entered_ref, entered_rowid = nav_res2
                    ctx.set_position(entered_ref.screen_id, entered_msg, entered_rowid)

                def _prep_cand():
                    instances = (
                        ctx.state.button_instances_for_message(ctx.current_msg_rowid)
                        if ctx.current_msg_rowid
                        else []
                    ) or ctx.state.button_instances_for_screen(ctx.bot, entered_ref.screen_id)
                    matched, conf, _ = match_button_instance(cand, instances)
                    if matched is None or conf < 0.8:
                        return None
                    btn = ctx.executor.to_button_ref(matched, ctx.current_msg.id)
                    if btn.blocked_reason or btn.requires_password:
                        return None
                    if ctx.safety is not None:
                        scr = ctx.state.get_screen(ctx.bot, entered_ref.screen_id)
                        ok, _ = ctx.safety.button_verdict(
                            label=btn.label,
                            button_type=btn.button_type,
                            screen_text=(scr["text_norm"] or "") if scr else "",
                            callback_data=btn.callback_data,
                            requires_password=btn.requires_password,
                        )
                        if not ok:
                            return None
                    return btn

                cand_btn = await asyncio.to_thread(_prep_cand)
                if cand_btn is None:
                    continue
                if alt["depth"] >= ctx.cfg.max_depth:
                    ctx.depth_limited_alt_probes += 1
                    break
                await ctx.ensure_action_budget_async()
                probe_out = await ctx.navigator.press_button(cand_btn, ctx.current_msg.id)
                if probe_out.kind not in ("edit", "new") or probe_out.message is None:
                    await asyncio.to_thread(ctx.record_button_press, cand_btn.button_type, probe_out, "local_nav")
                    continue

                probe_msgs = [
                    ("edit" if probe_out.kind == "edit" else "new", probe_out.message),
                    *(getattr(probe_out, "extra_messages", None) or []),
                ]
                nav_idx = select_nav_index([m for _k, m in probe_msgs]) if len(probe_msgs) > 1 else 0
                nav_kind, nav_msg = probe_msgs[nav_idx]
                _, _, dest_fp = await asyncio.to_thread(
                    self.observer.capture_and_fp, nav_msg, _outcome_event_type(nav_kind)
                )
                dest_sid_preview = screen_id_of(dest_fp)
                if dest_sid_preview in expected_dsts:
                    await asyncio.to_thread(ctx.record_button_press, cand_btn.button_type, probe_out, "local_nav")
                    obs_same = await self.observer.observe_outcome_messages(probe_out, depth=alt["depth"] + 1)
                    if obs_same is not None:
                        ctx.set_position(obs_same[1].screen_id, obs_same[0], obs_same[2])
                    continue

                # Расхождение подтверждено: расщепляем экран по контексту входа
                split_sid, split_route_id, split_path = await self._split_alt_screen(
                    alt, entered_msg, enter_outcome.kind
                )
                split_act_id = stable_action_id(
                    source_screen_id=split_sid,
                    row=int(cand.get("row") or 0),
                    col=int(cand.get("col") or 0),
                    label=str(cand.get("label") or ""),
                    button_type=str(cand.get("button_type") or "callback"),
                    style_icon_id=cand.get("style_icon_id"),
                    requires_password=bool(cand.get("style_requires_password")),
                    url=cand.get("url"),
                )
                dest_ctx = entry_context_of(split_sid, split_act_id, cand.get("label"))
                dest_ref, _dest_created, dest_rowid = await self.observer.observe(
                    nav_msg,
                    _outcome_event_type(nav_kind),
                    alt["depth"] + 1,
                    split_route_id,
                    split_path,
                    str(cand.get("label") or ""),
                    split_act_id,
                    create_route=True,
                    entry_extra={
                        "step_type": "button",
                        "action_id": split_act_id,
                        "row": cand.get("row"),
                        "col": cand.get("col"),
                        "label": cand.get("label"),
                        "button_type": cand.get("button_type"),
                    },
                    context_key=dest_ctx,
                )
                dest_route_id = ctx.last_observed_route_id
                for extra_i, (ekind, emsg) in enumerate(probe_msgs):
                    if extra_i == nav_idx:
                        continue
                    await self.observer.observe(
                        emsg,
                        _outcome_event_type(ekind),
                        alt["depth"] + 1,
                        None,
                        [],
                        None,
                        None,
                        create_route=False,
                        context_key=dest_ctx,
                    )

                def _commit_divergent() -> None:
                    b_db_id = ctx.state.button_db_id(ctx.bot, split_sid, cand.get("row"), cand.get("col"))
                    press_aid = str(getattr(probe_out, "action_id", None) or "")
                    ctx.state.add_transition(
                        ctx.bot,
                        split_sid,
                        dest_ref.screen_id,
                        str(cand.get("label") or ""),
                        str(cand.get("button_type") or "callback"),
                        nav_kind,
                        b_db_id,
                        split_route_id,
                        entered_rowid,
                        dest_rowid,
                        action_id=press_aid or None,
                    )
                    if probe_out.callback is not None and b_db_id is not None:
                        ctx.state.add_callback(ctx.bot, b_db_id, press_aid, probe_out.callback)
                    ctx.graph.record_transition(
                        source_screen_id=split_sid,
                        action_id=split_act_id,
                        destination_screen_id=dest_ref.screen_id,
                        result_type=nav_kind,
                        success=True,
                    )
                    ctx.state.mark_action_explored(ctx.bot, split_act_id)
                    ctx.record_button_press(cand_btn.button_type, probe_out, "explore")
                    ctx.set_position(dest_ref.screen_id, nav_msg, dest_rowid, route_id=dest_route_id)

                await asyncio.to_thread(_commit_divergent)
                ctx.probed_alt_entries.add(alt_key)
                await asyncio.to_thread(ctx.save_divergent_contexts)
                return True

            ctx.probed_alt_entries.add(alt_key)
            await asyncio.to_thread(ctx.save_divergent_contexts)
            return False
        except AbortScan:
            ctx.alt_entry_routes.insert(0, alt)
            ctx.probed_alt_entries.discard(alt_key)
            raise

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
                if failed_targets:
                    ctx.exhausted_unexplored = True
                else:
                    unexplored_legacy = await asyncio.to_thread(
                        ctx.state.unexplored_actions_all,
                        ctx.bot,
                        include_reply=ctx.cfg.press_reply_keyboard,
                    )
                    screens_legacy = await asyncio.to_thread(ctx.state.screens_all, ctx.bot)
                    eligible_legacy = {
                        screen["screen_id"]
                        for screen in screens_legacy
                        if screen["depth_min"] < ctx.cfg.max_depth
                    }
                    if any(sid in eligible_legacy for sid in unexplored_legacy):
                        ctx.exhausted_unexplored = True
                return

            unexplored = await asyncio.to_thread(
                ctx.state.unexplored_actions_all,
                ctx.bot,
                include_reply=ctx.cfg.press_reply_keyboard,
            )
            screens = await asyncio.to_thread(ctx.state.screens_all, ctx.bot)
            eligible = {
                screen["screen_id"]
                for screen in screens
                if screen["depth_min"] < ctx.cfg.max_depth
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
                if ctx.alt_entry_routes and not eligible_unexplored:
                    await self._probe_next_alt_entry()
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
