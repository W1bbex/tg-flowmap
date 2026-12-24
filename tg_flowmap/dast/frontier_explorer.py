"""Legacy frontier-обход экрана и фиксация нажатий кнопок в DAST."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from .crawler_context import CrawlerContext
from .crawler_helpers import outcome_event_type, select_nav_index
from .fingerprint import entry_context_of, match_button_instance, stable_action_id
from .live_safety import check_live_button_safety
from .models import ButtonRef, ScreenRef

if TYPE_CHECKING:
    from .observer import ScreenObserver
    from .recovery import RecoveryService

logger = logging.getLogger(__name__)


class FrontierExplorer:
    """Исследует неисследованные кнопки legacy frontier-элемента и записывает переходы."""

    def __init__(
        self,
        context: CrawlerContext,
        observer: ScreenObserver,
        recovery: RecoveryService,
    ) -> None:
        self.ctx = context
        self._observer = observer
        self._recovery = recovery

    def load_pressable(self, screen_id: str) -> list[ButtonRef]:
        ctx = self.ctx
        buttons = ctx.state.buttons_for_screen(ctx.bot, screen_id)
        allowed_types = ("callback", "reply") if ctx.cfg.press_reply_keyboard else ("callback",)
        return [b for b in buttons if not b.blocked_reason and b.button_type in allowed_types]

    def _prepare_explore_button(self, screen_id: str, b: ButtonRef) -> tuple[str, ButtonRef | None]:
        ctx = self.ctx
        if ctx.current_msg is None:
            return "skip", None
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

        can_press, block_reason = check_live_button_safety(
            ctx.safety,
            label=btn_to_press.label,
            button_type=btn_to_press.button_type,
            callback_data=btn_to_press.callback_data,
            requires_password=btn_to_press.requires_password,
            current_msg=ctx.current_msg,
            state=ctx.state,
            bot=ctx.bot,
            screen_id=screen_id,
        )
        if not can_press:
            logger.warning(
                f"Пропуск нажатия кнопки {btn_to_press.label!r} по live SafetyFilter: {block_reason}"
            )
            return "skip", None
        return "press", btn_to_press

    async def explore(self, item: dict[str, Any]) -> bool:
        """Нажимает неисследованные кнопки экрана и при необходимости отвечает на ввод."""
        ctx = self.ctx
        screen_id = item["screen_id"]
        path = item["path"]
        depth = item["depth"]
        if depth >= ctx.cfg.max_depth:
            return True
        pressable = await asyncio.to_thread(self.load_pressable, screen_id)
        for b in pressable:
            if ctx.stopped:
                return True
            if b.db_id is not None and await asyncio.to_thread(ctx.state.button_explored, ctx.bot, b.db_id):
                continue
            await ctx.ensure_action_budget_async()
            if ctx.current_screen_id != screen_id or ctx.current_msg is None:
                ok = await self._recovery.return_to_screen(screen_id, path, item.get("route_id"))
                if not ok or ctx.current_msg is None:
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

    def _begin_record_press(self, b: ButtonRef, item: dict[str, Any]) -> tuple[str, int | None]:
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
        return act_id, self.ctx.current_msg_rowid

    def _finish_record_press(
        self,
        b: ButtonRef,
        item: dict[str, Any],
        outcome: Any,
        act_id: str,
        from_rowid: int | None,
        to_screen_id: str | None,
        to_rowid: int | None,
    ) -> None:
        ctx = self.ctx
        route_id = item.get("route_id")
        press_action_id = str(getattr(outcome, "action_id", None) or "")
        is_success = outcome.kind in ("edit", "new", "answer_only")
        if is_success:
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
            ctx.state.add_callback(ctx.bot, b.db_id, press_action_id, outcome.callback)

        dst_screen = to_screen_id or (item["screen_id"] if outcome.kind == "answer_only" else None)
        if dst_screen:
            ctx.graph.record_transition(
                source_screen_id=item["screen_id"],
                action_id=act_id,
                destination_screen_id=dst_screen,
                result_type=outcome.kind,
                success=is_success,
            )
        if is_success:
            ctx.action_attempts.pop(act_id, None)
            ctx.state.mark_action_explored(ctx.bot, act_id)
        else:
            attempts = ctx.action_attempts.get(act_id, 0) + 1
            ctx.action_attempts[act_id] = attempts
            if attempts >= ctx.cfg.max_replans_per_target:
                ctx.state.mark_action_exhausted(
                    ctx.bot, act_id, f"action_exhausted:{outcome.kind}", attempts=attempts
                )
                ctx.action_attempts.pop(act_id, None)
        ctx.record_button_press(b.button_type, outcome, purpose="explore")

    async def _observe_press_messages(
        self,
        b: ButtonRef,
        item: dict[str, Any],
        outcome: Any,
        act_id: str,
        depth: int,
    ) -> tuple[str | None, int | None, bool]:
        ctx = self.ctx
        msgs: list[tuple[str, object]] = []
        if outcome.message is not None:
            msgs.append((outcome_event_type(outcome.kind), outcome.message))
        for kind, msg in (getattr(outcome, "extra_messages", None) or []):
            msgs.append((outcome_event_type(kind), msg))
        if not msgs:
            return None, None, False

        nav_idx = select_nav_index([msg for _event_type, msg in msgs])
        observed: list[tuple[object, ScreenRef, bool, int, str | None]] = []
        for idx, (event_type, msg) in enumerate(msgs):
            is_nav = idx == nav_idx
            entry = b.label if is_nav else f"{b.label} (+{idx})"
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
                msg,
                event_type,
                depth + 1,
                item.get("route_id"),
                item["path"],
                entry,
                act_id if is_nav else None,
                create_route=is_nav,
                entry_extra=extra,
                context_key=entry_context_of(item["screen_id"], act_id, b.label) if is_nav else None,
            )
            observed.append((msg, ref, created, rowid, ctx.last_observed_route_id if is_nav else None))

        nav_msg, nav_ref, nav_created, to_rowid, nav_route_id = observed[nav_idx]
        to_screen_id = nav_ref.screen_id
        ctx.set_position(to_screen_id, nav_msg, to_rowid, route_id=nav_route_id)
        return to_screen_id, to_rowid, nav_created

    async def record_press(self, b: ButtonRef, item: dict[str, Any], outcome: Any, depth: int) -> None:
        """Сохраняет ответ бота на нажатие кнопки в граф, историю переходов и маршруты."""
        act_id, from_rowid = await asyncio.to_thread(self._begin_record_press, b, item)
        to_screen_id, to_rowid, nav_created = await self._observe_press_messages(
            b, item, outcome, act_id, depth
        )
        if to_screen_id is None:
            self.ctx.current_msg_rowid = from_rowid

        await asyncio.to_thread(
            self._finish_record_press, b, item, outcome, act_id, from_rowid, to_screen_id, to_rowid
        )
        if nav_created and to_screen_id:
            await self._recovery.maybe_answer_input(to_screen_id, item)
