"""Выполнение действий, прохождение локальных путей и исследование экранов."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from .config import DEFAULT_BACK_WORDS
from .crawler_helpers import AbortScan, _outcome_event_type, select_nav_index
from .fingerprint import match_button_instance, route_fingerprint, route_id_of, stable_action_id
from .models import ButtonRef, ScreenRef

if TYPE_CHECKING:
    from .crawler import BotCrawler

logger = logging.getLogger(__name__)
_BACK_WORD_SET = frozenset(w.lower() for w in DEFAULT_BACK_WORDS)


class ActionRunner:
    """Исполняет прямые действия, локальные графовые переходы и frontier-ветки."""

    def __init__(self, crawler: BotCrawler) -> None:
        self._crawler = crawler

    def _record_button_metric(self, button_type: str | None) -> None:
        c = self._crawler
        if button_type == "callback":
            c.metrics.callbacks_pressed += 1
            c.state.metric_incr(c.bot, "callbacks_pressed", 1)
        elif button_type == "reply":
            c.metrics.reply_buttons_pressed += 1
            c.state.metric_incr(c.bot, "reply_buttons_pressed", 1)

    def _mark_edge_unstable(self, source_screen_id: str, action_id: str) -> None:
        c = self._crawler
        c.graph.mark_edge_unstable(source_screen_id, action_id)
        c.metrics.unstable_edges += 1
        c.state.metric_incr(c.bot, "unstable_edges", 1)

    def _prepare_direct_action(
        self, screen_id: str, action_id: str
    ) -> tuple[str, dict | None, list[Any], int, int | None]:
        c = self._crawler
        screen = c.state.get_screen(c.bot, screen_id)
        if screen is not None and screen["depth_min"] >= c.cfg.max_depth:
            return "skip", None, [], 0, None
        if c._current_msg is None:
            return "no_msg", None, [], 0, None

        actions = c.state.actions_for_screen(c.bot, screen_id)
        act = next((a for a in actions if a["action_id"] == action_id), None)
        if not act:
            c.state.mark_action_explored(c.bot, action_id)
            return "skip", None, [], 0, None

        instances = (
            c.state.button_instances_for_message(c._current_msg_rowid)
            if c._current_msg_rowid
            else []
        ) or c.state.button_instances_for_screen(c.bot, screen_id)
        depth = screen["depth_min"] if screen else 0
        return "ready", act, instances, depth, c._current_msg_rowid

    def _commit_direct_action_failure(self, screen_id: str, action_id: str, exec_res: Any) -> None:
        if exec_res.outcome is not None:
            self._crawler._bump_action()
        self._handle_failed_direct_action(screen_id, action_id, exec_res.reason)

    def _commit_direct_action_success(
        self, screen_id: str, action_id: str, act: dict, depth: int, from_rowid: int | None, exec_res: Any
    ) -> None:
        c = self._crawler
        c._consecutive_errors = 0
        c.action_retries.pop(action_id, None)
        self._record_button_metric(act.get("button_type"))

        dest_sid = exec_res.actual_screen_ref.screen_id if exec_res.actual_screen_ref else screen_id
        c.graph.record_transition(
            source_screen_id=screen_id,
            action_id=action_id,
            destination_screen_id=dest_sid,
            result_type=exec_res.outcome.kind if exec_res.outcome else "edit",
            success=True,
        )

        b_db_id = c.state.button_db_id(c.bot, screen_id, act.get("row"), act.get("col"))
        c.state.add_transition(
            c.bot,
            screen_id,
            dest_sid,
            act.get("label", ""),
            act.get("button_type", ""),
            exec_res.outcome.kind if exec_res.outcome else "edit",
            b_db_id,
            None,
            from_rowid,
            exec_res.nav_rowid,
        )
        if exec_res.outcome and exec_res.outcome.callback is not None and b_db_id is not None:
            c.state.add_callback(
                c.bot, b_db_id, getattr(exec_res.outcome, "action_id", None), exec_res.outcome.callback
            )

        if dest_sid != screen_id:
            self._record_direct_route(screen_id, dest_sid, action_id, act, depth)

        c.state.mark_action_explored(c.bot, action_id)
        next_msg = exec_res.nav_msg if exec_res.nav_msg is not None else c._current_msg
        next_rowid = exec_res.nav_rowid if exec_res.nav_rowid is not None else c._current_msg_rowid
        c._set_position(dest_sid, next_msg, next_rowid)
        c._bump_action()

    async def execute_direct_action(self, screen_id: str, action_id: str | None) -> None:
        """Прямое выполнение действия на текущем экране."""
        if not action_id:
            return
        c = self._crawler
        status, act, instances, depth, from_rowid = await asyncio.to_thread(
            self._prepare_direct_action, screen_id, action_id
        )
        if status == "skip":
            return
        if status == "no_msg":
            await self._handle_missing_current_msg(screen_id, action_id)
            return
        assert act is not None

        await c._ensure_action_budget_async()
        exec_res = await c.executor.execute_action_by_id(
            act,
            c._current_msg,
            instances,
            lambda out: c._observe_outcome_for_step(out, depth=depth + 1),
        )
        if not exec_res.success:
            await asyncio.to_thread(self._commit_direct_action_failure, screen_id, action_id, exec_res)
            return

        await asyncio.to_thread(
            self._commit_direct_action_success, screen_id, action_id, act, depth, from_rowid, exec_res
        )

    def _record_missing_current_msg(self, screen_id: str, action_id: str) -> None:
        c = self._crawler
        retries = c.action_retries.get(action_id, 0) + 1
        c.action_retries[action_id] = retries
        c._bump_errors()
        if retries >= c.cfg.max_replans_per_target:
            c.state.mark_action_explored(c.bot, action_id)
            c.planner.record_replan_failure(screen_id)
            c.state.errors_add(
                c.bot,
                "action_no_current_msg",
                f"действие {action_id} на {screen_id} пропущено: нет текущего сообщения",
            )

    async def _handle_missing_current_msg(self, screen_id: str, action_id: str) -> None:
        await asyncio.to_thread(self._record_missing_current_msg, screen_id, action_id)
        await asyncio.sleep(0.1)

    def _handle_failed_direct_action(self, screen_id: str, action_id: str, reason: str) -> None:
        c = self._crawler
        if "blocked" in reason:
            c.state.mark_action_explored(c.bot, action_id)
            c.action_retries.pop(action_id, None)
            return

        retries = c.action_retries.get(action_id, 0) + 1
        c.action_retries[action_id] = retries
        c._bump_errors()
        if retries >= c.cfg.max_replans_per_target:
            c.state.mark_action_explored(c.bot, action_id)
            c.planner.record_replan_failure(screen_id)
            c.state.errors_add(
                c.bot,
                "action_exhausted",
                f"действие {action_id} на {screen_id} исчерпало лимит {retries} попыток: {reason}",
            )
        else:
            c.state.errors_add(
                c.bot,
                "transient_action_error",
                f"действие {action_id} на {screen_id} попытка {retries}/{c.cfg.max_replans_per_target}: {reason}",
            )

    def _record_direct_route(
        self, screen_id: str, dest_sid: str, action_id: str, act: dict, depth: int
    ) -> None:
        c = self._crawler
        known = [
            r for r in c.state.routes_all(c.bot)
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
        dest_screen = c.state.get_screen(c.bot, dest_sid)
        dest_fp = dest_screen["fingerprint"] if dest_screen else dest_sid
        rfp = route_fingerprint(dest_fp, parent_route_id, action_id)
        new_route_id = route_id_of(rfp)
        c.state.upsert_route(c.bot, new_route_id, rfp, parent_route_id, dest_sid, new_path, depth + 1)

    def _prepare_local_edge(self, edge: Any) -> tuple[dict | None, list[Any], int]:
        c = self._crawler
        actions = c.state.actions_for_screen(c.bot, edge.source_screen_id)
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
            c.state.button_instances_for_message(c._current_msg_rowid)
            if c._current_msg_rowid
            else []
        ) or c.state.button_instances_for_screen(c.bot, edge.source_screen_id)
        src_screen = c.state.get_screen(c.bot, edge.source_screen_id)
        next_depth = (src_screen["depth_min"] if src_screen else 0) + 1
        return act, instances, next_depth

    def _commit_local_edge_outcome(self, edge: Any, act: dict, next_depth: int, res: Any) -> bool:
        c = self._crawler
        if not res.success:
            if res.outcome is not None:
                c._bump_action()
            self._mark_edge_unstable(edge.source_screen_id, edge.action_id)
            return False

        if res.actual_screen_ref is None and (
            res.reason != "answer_only" or edge.source_screen_id != edge.destination_screen_id
        ):
            c._bump_action()
            self._mark_edge_unstable(edge.source_screen_id, edge.action_id)
            return False

        c._bump_action()
        next_sid = res.actual_screen_ref.screen_id if res.actual_screen_ref else edge.destination_screen_id
        next_msg = res.nav_msg if res.nav_msg is not None else c._current_msg
        next_rowid = res.nav_rowid if res.nav_rowid is not None else c._current_msg_rowid
        c._set_position(next_sid, next_msg, next_rowid)

        if next_sid != edge.destination_screen_id:
            existing_routes = [
                r for r in c.state.routes_all(c.bot)
                if r.get("screen_id") == next_sid and r.get("status") != "stale"
            ]
            if not existing_routes:
                self._record_direct_route(edge.source_screen_id, next_sid, edge.action_id, act, next_depth - 1)
            self._mark_edge_unstable(edge.source_screen_id, edge.action_id)
            return False
        return True

    async def execute_local_path(self, path_edges: list[Any]) -> bool:
        """Пошаговое прохождение маршрута в графе переходов."""
        c = self._crawler
        for edge in path_edges:
            if c._current_screen_id != edge.source_screen_id or c._current_msg is None:
                return False

            act, instances, next_depth = await asyncio.to_thread(self._prepare_local_edge, edge)
            if not act:
                return False

            await c._ensure_action_budget_async()
            res = await c.executor.execute_action_by_id(
                act,
                c._current_msg,
                instances,
                lambda out: c._observe_outcome_for_step(out, depth=next_depth),
            )
            if not await asyncio.to_thread(self._commit_local_edge_outcome, edge, act, next_depth, res):
                return False

        return True

    def _load_explore_pressable(self, screen_id: str) -> list[ButtonRef]:
        c = self._crawler
        buttons = c.state.buttons_for_screen(c.bot, screen_id)
        allowed_types = ("callback", "reply") if c.cfg.press_reply_keyboard else ("callback",)
        return [b for b in buttons if not b.blocked_reason and b.button_type in allowed_types]

    def _prepare_explore_button(self, screen_id: str, b: ButtonRef) -> tuple[str, ButtonRef | None]:
        c = self._crawler
        cur_instances = (
            c.state.button_instances_for_message(c._current_msg_rowid)
            if c._current_msg_rowid
            else []
        ) or c.state.button_instances_for_screen(c.bot, screen_id)

        matched_inst, conf, _ = match_button_instance(b, cur_instances)
        if matched_inst is None or conf < 0.8:
            logger.warning(
                f"Пропуск нажатия кнопки {b.label!r}: "
                f"актуальный экземпляр не найден или низкая уверенность ({conf:.2f} < 0.8)"
            )
            c.state.errors_add(
                c.bot,
                "stale_button",
                f"Кнопка {b.label!r} не найдена на актуальном экране (confidence={conf:.2f})",
            )
            c._bump_errors()
            return "skip", None

        btn_to_press = c.executor.to_button_ref(matched_inst, c._current_msg.id)
        btn_to_press.db_id = b.db_id

        if getattr(c, "safety", None) is not None:
            scr_row = c.state.get_screen(c.bot, screen_id)
            scr_txt = (scr_row["text_norm"] or "") if scr_row else ""
            can_press, block_reason = c.safety.button_verdict(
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
        c = self._crawler
        screen_id = item["screen_id"]
        path = item["path"]
        depth = item["depth"]
        if depth >= c.cfg.max_depth:
            return True
        pressable = await asyncio.to_thread(self._load_explore_pressable, screen_id)
        for b in pressable:
            if c.stopped:
                return True
            if await asyncio.to_thread(c.state.button_explored, c.bot, b.db_id):
                continue
            await c._ensure_action_budget_async()
            if c._current_screen_id != screen_id or c._current_msg is None:
                ok = await c._return_to_screen(screen_id, path, item.get("route_id"))
                if not ok:
                    await asyncio.to_thread(
                        c.state.errors_add,
                        c.bot,
                        "replay_failed",
                        f"не удалось вернуться на экран {screen_id} для кнопки {b.label!r}",
                    )
                    c._bump_errors()
                    return False

            action_state, btn_to_press = await asyncio.to_thread(
                self._prepare_explore_button, screen_id, b
            )
            if action_state != "press" or btn_to_press is None:
                continue

            await c._ensure_action_budget_async()
            outcome = await c.navigator.press_button(btn_to_press, c._current_msg.id)
            await c._record_press(btn_to_press, item, outcome, depth)
            if outcome.kind == "error":
                c._bump_errors()
            elif outcome.kind in ("edit", "new", "answer_only"):
                c._consecutive_errors = 0
        await c._maybe_answer_input(screen_id, item)
        return True

    def _begin_record_press(self, b: ButtonRef, item: dict) -> tuple[str, int | None]:
        c = self._crawler
        c._bump_action()
        self._record_button_metric(b.button_type)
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
        return act_id, c._current_msg_rowid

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
        c = self._crawler
        route_id = item.get("route_id")
        c.state.add_transition(
            c.bot,
            item["screen_id"],
            to_screen_id,
            b.label,
            b.button_type,
            outcome.kind,
            b.db_id,
            route_id,
            from_rowid,
            to_rowid,
        )
        if outcome.callback is not None:
            c.state.add_callback(
                c.bot, b.db_id, getattr(outcome, "action_id", None), outcome.callback
            )

        dst_screen = to_screen_id or (item["screen_id"] if outcome.kind == "answer_only" else None)
        if dst_screen:
            c.graph.record_transition(
                source_screen_id=item["screen_id"],
                action_id=act_id,
                destination_screen_id=dst_screen,
                result_type=outcome.kind,
                success=(outcome.kind in ("edit", "new", "answer_only")),
            )
        if outcome.kind in ("edit", "new", "answer_only"):
            c.state.mark_action_explored(c.bot, act_id)

    async def record_press(self, b: ButtonRef, item: dict, outcome, depth: int) -> None:
        c = self._crawler
        act_id, from_rowid = await asyncio.to_thread(self._begin_record_press, b, item)
        route_id = item.get("route_id")
        path = item["path"]

        msgs: list[tuple[str, object]] = []
        if outcome.message is not None:
            msgs.append((_outcome_event_type(outcome.kind), outcome.message))
        for kind, m in (getattr(outcome, "extra_messages", None) or []):
            msgs.append((_outcome_event_type(kind), m))

        nav_idx = select_nav_index([m for _event_type, m in msgs])
        observed: list[tuple[object, ScreenRef, bool, int]] = []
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
            ref, created, rowid = await c._observe(
                m,
                event_type,
                depth + 1,
                route_id,
                path,
                entry,
                act_id if is_nav else None,
                create_route=is_nav,
                entry_extra=extra,
            )
            observed.append((m, ref, created, rowid))

        to_screen_id: str | None = None
        to_rowid: int | None = None
        nav_created = False
        if observed:
            nav_msg, nav_ref, nav_created, to_rowid = observed[nav_idx]
            to_screen_id = nav_ref.screen_id
            c._set_position(to_screen_id, nav_msg, to_rowid)
        else:
            c._current_msg_rowid = from_rowid

        await asyncio.to_thread(
            self._finish_record_press, b, item, outcome, act_id, from_rowid, to_screen_id, to_rowid
        )

        if nav_created and to_screen_id:
            await c._maybe_answer_input(to_screen_id, item)
