"""Выполнение действий, прохождение локальных путей и исследование экранов."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .config import DEFAULT_BACK_WORDS
from .crawler_context import CrawlerContext
from .crawler_helpers import _outcome_event_type, select_nav_index
from .fingerprint import (
    entry_context_of,
    match_button_instance,
    route_fingerprint,
    route_id_of,
    stable_action_id,
)
from .models import ButtonRef, ScreenRef
from .observer import ScreenObserver
from .recovery import RecoveryService

logger = logging.getLogger(__name__)
_BACK_WORD_SET = frozenset(w.lower() for w in DEFAULT_BACK_WORDS)


class ActionRunner:
    """Исполняет прямые действия, локальные графовые переходы и frontier-ветки."""

    def __init__(
        self,
        context: CrawlerContext,
        observer: ScreenObserver,
        recovery: RecoveryService,
    ) -> None:
        self.ctx = context
        self._observer = observer
        self._recovery = recovery

    def _mark_edge_unstable(self, source_screen_id: str, action_id: str) -> None:
        ctx = self.ctx
        ctx.graph.mark_edge_unstable(source_screen_id, action_id)
        ctx.metrics.unstable_edges += 1
        ctx.state.metric_incr(ctx.bot, "unstable_edges", 1)

    def _prepare_direct_action(
        self, screen_id: str, action_id: str
    ) -> tuple[str, dict | None, list[Any], int, int | None]:
        ctx = self.ctx
        screen = ctx.state.get_screen(ctx.bot, screen_id)
        if screen is not None and screen["depth_min"] >= ctx.cfg.max_depth:
            return "skip", None, [], 0, None
        if ctx.current_msg is None:
            return "no_msg", None, [], 0, None

        actions = ctx.state.actions_for_screen(ctx.bot, screen_id)
        act = next((a for a in actions if a["action_id"] == action_id), None)
        if not act:
            ctx.state.mark_action_explored(ctx.bot, action_id)
            return "skip", None, [], 0, None

        instances = (
            ctx.state.button_instances_for_message(ctx.current_msg_rowid)
            if ctx.current_msg_rowid
            else []
        ) or ctx.state.button_instances_for_screen(ctx.bot, screen_id)
        depth = screen["depth_min"] if screen else 0
        return "ready", act, instances, depth, ctx.current_msg_rowid

    def _commit_direct_action_failure(
        self, screen_id: str, action_id: str, act: dict, exec_res: Any
    ) -> None:
        self._handle_failed_direct_action(screen_id, action_id, exec_res.reason)
        if exec_res.outcome is not None:
            self.ctx.record_button_press(
                act.get("button_type"), exec_res.outcome, purpose="explore"
            )

    def _commit_direct_action_success(
        self, screen_id: str, action_id: str, act: dict, depth: int, from_rowid: int | None, exec_res: Any
    ) -> tuple[str, bool, int, dict | None]:
        ctx = self.ctx
        ctx.reset_errors()
        ctx.action_retries.pop(action_id, None)
        ctx.action_attempts.pop(action_id, None)

        dest_sid = exec_res.actual_screen_ref.screen_id if exec_res.actual_screen_ref else screen_id
        ctx.graph.record_transition(
            source_screen_id=screen_id,
            action_id=action_id,
            destination_screen_id=dest_sid,
            result_type=exec_res.outcome.kind if exec_res.outcome else "edit",
            success=True,
        )

        b_db_id = ctx.state.button_db_id(ctx.bot, screen_id, act.get("row"), act.get("col"))
        press_action_id = str(getattr(exec_res.outcome, "action_id", None) or "")
        ctx.state.add_transition(
            ctx.bot,
            screen_id,
            dest_sid,
            act.get("label", ""),
            act.get("button_type", ""),
            exec_res.outcome.kind if exec_res.outcome else "edit",
            b_db_id,
            None,
            from_rowid,
            exec_res.nav_rowid,
            action_id=press_action_id or None,
        )
        if exec_res.outcome and exec_res.outcome.callback is not None and b_db_id is not None:
            ctx.state.add_callback(
                ctx.bot, b_db_id, press_action_id, exec_res.outcome.callback
            )

        route_item: dict | None = None
        if dest_sid != screen_id:
            new_route_id, new_path = self._record_direct_route(screen_id, dest_sid, action_id, act, depth)
            route_item = {"screen_id": dest_sid, "route_id": new_route_id, "path": new_path}

        ctx.state.mark_action_explored(ctx.bot, action_id)
        next_msg = exec_res.nav_msg if exec_res.nav_msg is not None else ctx.current_msg
        next_rowid = exec_res.nav_rowid if exec_res.nav_rowid is not None else ctx.current_msg_rowid
        next_route_id = route_item["route_id"] if route_item is not None else None
        ctx.set_position(dest_sid, next_msg, next_rowid, route_id=next_route_id)
        ctx.record_button_press(act.get("button_type"), exec_res.outcome, purpose="explore")

        dest_screen = ctx.state.get_screen(ctx.bot, dest_sid)
        dest_depth = dest_screen["depth_min"] if dest_screen is not None else depth + 1
        dest_requires_input = (
            bool(exec_res.actual_screen_ref.requires_input)
            if exec_res.actual_screen_ref is not None
            else bool(dest_screen and dest_screen["requires_input"])
        )
        return dest_sid, dest_requires_input, dest_depth, route_item

    async def execute_direct_action(self, screen_id: str, action_id: str | None) -> None:
        """Прямое выполнение действия на текущем экране."""
        if not action_id:
            return
        ctx = self.ctx
        status, act, instances, depth, from_rowid = await asyncio.to_thread(
            self._prepare_direct_action, screen_id, action_id
        )
        if status == "skip":
            return
        if status == "no_msg":
            await self._handle_missing_current_msg(screen_id, action_id)
            return
        assert act is not None

        await ctx.ensure_action_budget_async()
        entry_ctx = entry_context_of(screen_id, action_id, act.get("label"))
        exec_res = await ctx.executor.execute_action_by_id(
            act,
            ctx.current_msg,
            instances,
            lambda out: self._observer.observe_outcome_for_step(
                out, depth=depth + 1, context_key=entry_ctx
            ),
        )
        if not exec_res.success:
            await asyncio.to_thread(
                self._commit_direct_action_failure, screen_id, action_id, act, exec_res
            )
            return

        dest_sid, dest_requires_input, dest_depth, route_item = await asyncio.to_thread(
            self._commit_direct_action_success, screen_id, action_id, act, depth, from_rowid, exec_res
        )
        if dest_requires_input and dest_sid and dest_depth < ctx.cfg.max_depth:
            await self._recovery.maybe_answer_input(dest_sid, route_item)

    def _record_missing_current_msg(self, screen_id: str, action_id: str) -> None:
        ctx = self.ctx
        retries = ctx.action_retries.get(action_id, 0) + 1
        attempts = ctx.action_attempts.get(action_id, 0) + 1
        ctx.action_retries[action_id] = retries
        ctx.action_attempts[action_id] = attempts
        ctx.bump_errors()
        if retries >= ctx.cfg.max_replans_per_target:
            ctx.state.mark_action_exhausted(
                ctx.bot, action_id, "action_no_current_msg", attempts=attempts
            )
            ctx.action_retries.pop(action_id, None)
            ctx.action_attempts.pop(action_id, None)
            ctx.state.errors_add(
                ctx.bot,
                "action_no_current_msg",
                f"действие {action_id} на {screen_id} пропущено: нет текущего сообщения",
            )

    async def _handle_missing_current_msg(self, screen_id: str, action_id: str) -> None:
        await asyncio.to_thread(self._record_missing_current_msg, screen_id, action_id)
        await asyncio.sleep(0.1)

    def _handle_failed_direct_action(self, screen_id: str, action_id: str, reason: str) -> None:
        ctx = self.ctx
        if "blocked" in reason:
            ctx.state.mark_action_explored(ctx.bot, action_id)
            ctx.action_retries.pop(action_id, None)
            ctx.action_attempts.pop(action_id, None)
            return

        retries = ctx.action_retries.get(action_id, 0) + 1
        attempts = ctx.action_attempts.get(action_id, 0) + 1
        ctx.action_retries[action_id] = retries
        ctx.action_attempts[action_id] = attempts
        ctx.bump_errors()
        if retries >= ctx.cfg.max_replans_per_target:
            ctx.state.mark_action_exhausted(
                ctx.bot, action_id, f"action_exhausted:{reason}", attempts=attempts
            )
            ctx.action_retries.pop(action_id, None)
            ctx.action_attempts.pop(action_id, None)
            ctx.state.errors_add(
                ctx.bot,
                "action_exhausted",
                f"действие {action_id} на {screen_id} исчерпало лимит {retries} попыток: {reason}",
            )
        else:
            ctx.state.errors_add(
                ctx.bot,
                "transient_action_error",
                f"действие {action_id} на {screen_id} попытка {retries}/{ctx.cfg.max_replans_per_target}: {reason}",
            )

    def _record_direct_route(
        self, screen_id: str, dest_sid: str, action_id: str, act: dict, depth: int
    ) -> tuple[str, list[dict]]:
        ctx = self.ctx
        known = [
            r for r in ctx.state.routes_all(ctx.bot)
            if r.get("screen_id") == screen_id and r.get("status") != "stale"
        ]
        parent_path = known[0]["path"] if known else []
        parent_route_id = known[0]["route_id"] if known else None
        step = {
            "screen_id": dest_sid,
            "action": act.get("label", "") or action_id,
            "button_fp": act.get("button_fp", "") or action_id,
            "step_type": act.get("button_type", "callback"),
            "button_type": act.get("button_type", "callback"),
            "row": act.get("row"),
            "col": act.get("col"),
            "label": act.get("label", ""),
            "action_id": action_id,
        }
        new_path = parent_path + [step]
        dest_screen = ctx.state.get_screen(ctx.bot, dest_sid)
        dest_fp = dest_screen["fingerprint"] if dest_screen else dest_sid
        rfp = route_fingerprint(dest_fp, parent_route_id, action_id)
        new_route_id = route_id_of(rfp)
        ctx.state.upsert_route(ctx.bot, new_route_id, rfp, parent_route_id, dest_sid, new_path, depth + 1)
        return new_route_id, new_path

    def _prepare_local_edge(self, edge: Any) -> tuple[dict | None, list[Any], int]:
        ctx = self.ctx
        actions = ctx.state.actions_for_screen(ctx.bot, edge.source_screen_id)
        act = next((a for a in actions if a["action_id"] == edge.action_id), None)
        if not act:
            act = next(
                (
                    a for a in actions
                    if edge.action_id in (a.get("action_id", ""), a.get("button_fp", ""))
                    or (edge.action_id == "act_back" and a.get("label", "").lower() in _BACK_WORD_SET)
                ),
                None,
            )
        if not act:
            self._mark_edge_unstable(edge.source_screen_id, edge.action_id)
            return None, [], 0

        instances = (
            ctx.state.button_instances_for_message(ctx.current_msg_rowid)
            if ctx.current_msg_rowid
            else []
        ) or ctx.state.button_instances_for_screen(ctx.bot, edge.source_screen_id)
        src_screen = ctx.state.get_screen(ctx.bot, edge.source_screen_id)
        next_depth = (src_screen["depth_min"] if src_screen else 0) + 1
        return act, instances, next_depth

    def _commit_local_edge_outcome(self, edge: Any, act: dict, next_depth: int, res: Any) -> bool:
        ctx = self.ctx
        btn_type = act.get("button_type")
        if not res.success:
            self._mark_edge_unstable(edge.source_screen_id, edge.action_id)
            if res.outcome is not None:
                ctx.record_button_press(btn_type, res.outcome, purpose="local_nav")
            return False

        if res.actual_screen_ref is None and (
            res.reason != "answer_only" or edge.source_screen_id != edge.destination_screen_id
        ):
            self._mark_edge_unstable(edge.source_screen_id, edge.action_id)
            ctx.record_button_press(btn_type, res.outcome, purpose="local_nav")
            return False

        next_sid = res.actual_screen_ref.screen_id if res.actual_screen_ref else edge.destination_screen_id
        next_msg = res.nav_msg if res.nav_msg is not None else ctx.current_msg
        next_rowid = res.nav_rowid if res.nav_rowid is not None else ctx.current_msg_rowid
        ctx.set_position(next_sid, next_msg, next_rowid)

        if next_sid != edge.destination_screen_id:
            existing_routes = [
                r for r in ctx.state.routes_all(ctx.bot)
                if r.get("screen_id") == next_sid and r.get("status") != "stale"
            ]
            if not existing_routes:
                self._record_direct_route(edge.source_screen_id, next_sid, edge.action_id, act, next_depth - 1)
            self._mark_edge_unstable(edge.source_screen_id, edge.action_id)
            ctx.record_button_press(btn_type, res.outcome, purpose="local_nav")
            return False
        ctx.record_button_press(btn_type, res.outcome, purpose="local_nav")
        return True

    async def execute_local_path(self, path_edges: list[Any]) -> bool:
        """Пошаговое прохождение маршрута в графе переходов."""
        ctx = self.ctx
        for edge in path_edges:
            if ctx.current_screen_id != edge.source_screen_id or ctx.current_msg is None:
                return False

            act, instances, next_depth = await asyncio.to_thread(self._prepare_local_edge, edge)
            if not act:
                return False

            await ctx.ensure_action_budget_async()
            edge_ctx = entry_context_of(edge.source_screen_id, edge.action_id, act.get("label"))
            res = await ctx.executor.execute_action_by_id(
                act,
                ctx.current_msg,
                instances,
                lambda out: self._observer.observe_outcome_for_step(
                    out, depth=next_depth, context_key=edge_ctx
                ),
            )
            if not await asyncio.to_thread(self._commit_local_edge_outcome, edge, act, next_depth, res):
                return False

        return True

    def _load_explore_pressable(self, screen_id: str) -> list[ButtonRef]:
        ctx = self.ctx
        buttons = ctx.state.buttons_for_screen(ctx.bot, screen_id)
        allowed_types = ("callback", "reply") if ctx.cfg.press_reply_keyboard else ("callback",)
        return [b for b in buttons if not b.blocked_reason and b.button_type in allowed_types]

    def _prepare_explore_button(self, screen_id: str, b: ButtonRef) -> tuple[str, ButtonRef | None]:
        ctx = self.ctx
        cur_instances = (
            ctx.state.button_instances_for_message(ctx.current_msg_rowid)
            if ctx.current_msg_rowid
            else []
        ) or ctx.state.button_instances_for_screen(ctx.bot, screen_id)

        matched_inst, conf, _ = match_button_instance(b, cur_instances)
        if matched_inst is None or conf < 0.8:
            logger.warning(
                f"Пропуск нажатия кнопки {b.label!r}: "
                f"актуальный экземпляр не найден или низкая уверенность ({conf:.2f} < 0.8)"
            )
            ctx.state.errors_add(
                ctx.bot,
                "stale_button",
                f"Кнопка {b.label!r} не найдена на актуальном экране (confidence={conf:.2f})",
            )
            ctx.bump_errors()
            return "skip", None

        btn_to_press = ctx.executor.to_button_ref(matched_inst, ctx.current_msg.id)
        btn_to_press.db_id = b.db_id

        if ctx.safety is not None:
            scr_row = ctx.state.get_screen(ctx.bot, screen_id)
            scr_txt = (scr_row["text_norm"] or "") if scr_row else ""
            can_press, block_reason = ctx.safety.button_verdict(
                label=btn_to_press.label,
                button_type=btn_to_press.button_type,
                screen_text=scr_txt,
                callback_data=btn_to_press.callback_data,
                requires_password=btn_to_press.requires_password,
            )
            if not can_press:
                logger.warning(
                    f"Пропуск нажатия кнопки {btn_to_press.label!r} по live SafetyFilter: {block_reason}"
                )
                return "skip", None
        return "press", btn_to_press

    async def explore(self, item: dict) -> bool:
        ctx = self.ctx
        screen_id = item["screen_id"]
        path = item["path"]
        depth = item["depth"]
        if depth >= ctx.cfg.max_depth:
            return True
        pressable = await asyncio.to_thread(self._load_explore_pressable, screen_id)
        for b in pressable:
            if ctx.stopped:
                return True
            if b.db_id is not None and await asyncio.to_thread(ctx.state.button_explored, ctx.bot, b.db_id):
                continue
            await ctx.ensure_action_budget_async()
            if ctx.current_screen_id != screen_id or ctx.current_msg is None:
                ok = await self._recovery.return_to_screen(screen_id, path, item.get("route_id"))
                if not ok:
                    await asyncio.to_thread(
                        ctx.state.errors_add,
                        ctx.bot,
                        "replay_failed",
                        f"не удалось вернуться на экран {screen_id} для кнопки {b.label!r}",
                    )
                    ctx.bump_errors()
                    return False

            action_state, btn_to_press = await asyncio.to_thread(
                self._prepare_explore_button, screen_id, b
            )
            if action_state != "press" or btn_to_press is None:
                continue

            await ctx.ensure_action_budget_async()
            outcome = await ctx.navigator.press_button(btn_to_press, ctx.current_msg.id)
            await self.record_press(btn_to_press, item, outcome, depth)
            if outcome.kind == "error":
                ctx.bump_errors()
            elif outcome.kind in ("edit", "new", "answer_only"):
                ctx.reset_errors()
        await self._recovery.maybe_answer_input(screen_id, item)
        return True

    def _begin_record_press(self, b: ButtonRef, item: dict) -> tuple[str, int | None]:
        ctx = self.ctx
        act_id = stable_action_id(
            source_screen_id=item["screen_id"],
            row=b.row,
            col=b.col,
            label=b.label,
            button_type=b.button_type,
            style_icon_id=b.style_icon_id,
            requires_password=b.requires_password,
            url=b.url,
        )
        return act_id, ctx.current_msg_rowid

    def _finish_record_press(
        self,
        b: ButtonRef,
        item: dict,
        outcome: Any,
        act_id: str,
        from_rowid: int | None,
        to_screen_id: str | None,
        to_rowid: int | None,
    ) -> None:
        ctx = self.ctx
        route_id = item.get("route_id")
        press_action_id = str(getattr(outcome, "action_id", None) or "")
        ctx.state.add_transition(
            ctx.bot,
            item["screen_id"],
            to_screen_id,
            b.label,
            b.button_type,
            outcome.kind,
            b.db_id,
            route_id,
            from_rowid,
            to_rowid,
            action_id=press_action_id or None,
        )
        if outcome.callback is not None and b.db_id is not None:
            ctx.state.add_callback(
                ctx.bot, b.db_id, press_action_id, outcome.callback
            )

        dst_screen = to_screen_id or (item["screen_id"] if outcome.kind == "answer_only" else None)
        if dst_screen:
            ctx.graph.record_transition(
                source_screen_id=item["screen_id"],
                action_id=act_id,
                destination_screen_id=dst_screen,
                result_type=outcome.kind,
                success=(outcome.kind in ("edit", "new", "answer_only")),
            )
        if outcome.kind in ("edit", "new", "answer_only"):
            ctx.action_attempts.pop(act_id, None)
            ctx.state.mark_action_explored(ctx.bot, act_id)
        else:
            ctx.action_attempts[act_id] = ctx.action_attempts.get(act_id, 0) + 1
        ctx.record_button_press(b.button_type, outcome, purpose="explore")

    async def record_press(self, b: ButtonRef, item: dict, outcome, depth: int) -> None:
        ctx = self.ctx
        act_id, from_rowid = await asyncio.to_thread(self._begin_record_press, b, item)
        route_id = item.get("route_id")
        path = item["path"]

        msgs: list[tuple[str, object]] = []
        if outcome.message is not None:
            msgs.append((_outcome_event_type(outcome.kind), outcome.message))
        for kind, m in (getattr(outcome, "extra_messages", None) or []):
            msgs.append((_outcome_event_type(kind), m))

        nav_idx = select_nav_index([m for _event_type, m in msgs])
        observed: list[tuple[object, ScreenRef, bool, int, str | None]] = []
        for i, (event_type, m) in enumerate(msgs):
            is_nav = i == nav_idx
            entry = b.label if is_nav else f"{b.label} (+{i})"
            extra = (
                {
                    "step_type": "button",
                    "action_id": act_id,
                    "row": b.row,
                    "col": b.col,
                    "label": b.label,
                    "button_type": b.button_type,
                }
                if is_nav
                else None
            )
            ref, created, rowid = await self._observer.observe(
                m,
                event_type,
                depth + 1,
                route_id,
                path,
                entry,
                act_id if is_nav else None,
                create_route=is_nav,
                entry_extra=extra,
                context_key=entry_context_of(item["screen_id"], act_id, b.label) if is_nav else None,
            )
            observed.append((m, ref, created, rowid, ctx.last_observed_route_id if is_nav else None))

        to_screen_id: str | None = None
        to_rowid: int | None = None
        nav_created = False
        if observed:
            nav_msg, nav_ref, nav_created, to_rowid, nav_route_id = observed[nav_idx]
            to_screen_id = nav_ref.screen_id
            ctx.set_position(to_screen_id, nav_msg, to_rowid, route_id=nav_route_id)
        else:
            ctx.current_msg_rowid = from_rowid

        await asyncio.to_thread(
            self._finish_record_press, b, item, outcome, act_id, from_rowid, to_screen_id, to_rowid
        )

        if nav_created and to_screen_id:
            await self._recovery.maybe_answer_input(to_screen_id, item)
