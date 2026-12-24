"""Безопасная отправка ручных текстовых ответов из manual_answers.json в DAST."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from .crawler_context import CrawlerContext
from .crawler_helpers import outcome_event_type, select_nav_index

if TYPE_CHECKING:
    from .observer import ScreenObserver


class ManualInputService:
    """Обрабатывает экраны ожидания ввода с опциональным opt-in из manual_answers.json."""

    def __init__(
        self,
        context: CrawlerContext,
        observer: ScreenObserver,
        return_to_screen: Callable[[str, list[dict[str, Any]], str | None], Awaitable[bool]],
    ) -> None:
        self.ctx = context
        self._observer = observer
        self._return_to_screen = return_to_screen

    def _prepare_manual_answer(
        self, screen_id: str, item: dict[str, Any] | None
    ) -> tuple[Any | None, str | None, list[dict[str, Any]] | None, str | None]:
        ctx = self.ctx
        if not getattr(ctx.cfg, "allow_manual_answers", False):
            return None, None, None, None
        row = ctx.state.get_screen(ctx.bot, screen_id)
        if not row or not row["requires_input"]:
            return None, None, None, None
        once_key = f"answered:{screen_id}"
        if ctx.state.progress_get(ctx.bot, once_key, "") == "1":
            return None, None, None, None
        text = ctx.state.latest_message_text(ctx.bot, screen_id)
        if ctx.safety.screen_is_sensitive(text or ""):
            return None, None, None, None
        answer = ctx.safety.manual_answer(ctx.manual_answers, ctx.bot, text or "")
        if not answer:
            return None, None, None, None
        base_path = list((item or {}).get("path") or [])
        target_route_id = (item or {}).get("route_id") if (item or {}).get("screen_id") == screen_id else None
        for r in ctx.state.routes_all(ctx.bot):
            if r["screen_id"] == screen_id and r.get("status") != "stale":
                base_path = list(r["path"])
                target_route_id = r.get("route_id")
                break
        return row, answer, base_path, target_route_id

    def _record_manual_answer_bump(self) -> None:
        ctx = self.ctx
        ctx.bump_action()
        ctx.metrics.text_answers_sent += 1
        ctx.state.metric_incr(ctx.bot, "text_answers_sent", 1)

    async def _observe_manual_answer_outcome(
        self,
        outcome: Any,
        screen_id: str,
        depth: int,
        route_id: str | None,
        base_path: list[dict[str, Any]],
        from_rowid: int | None,
    ) -> None:
        ctx = self.ctx
        masked = "manual answer: [скрыто]"
        msgs = [(outcome_event_type(outcome.kind), outcome.message)]
        for kind, msg in (getattr(outcome, "extra_messages", None) or []):
            msgs.append((outcome_event_type(kind), msg))
        nav_idx = select_nav_index([msg for _et, msg in msgs])
        observed = []
        for idx, (et, msg) in enumerate(msgs):
            is_nav = idx == nav_idx
            entry = masked if is_nav else f"{masked} (+{idx})"
            extra = {"step_type": "text"} if is_nav else None
            ref, _created, rowid = await self._observer.observe(
                msg,
                et,
                depth + 1,
                route_id,
                base_path,
                entry,
                None,
                create_route=is_nav,
                entry_extra=extra,
            )
            observed.append((msg, ref, rowid))
        nav_msg, nav_ref, nav_rowid = observed[nav_idx]
        await asyncio.to_thread(
            ctx.state.add_transition,
            ctx.bot,
            screen_id,
            nav_ref.screen_id,
            masked,
            "manual_answer",
            outcome.kind,
            None,
            route_id,
            from_rowid,
            nav_rowid,
        )
        ctx.set_position(nav_ref.screen_id, nav_msg, nav_rowid)

    async def maybe_answer_input(self, screen_id: str, item: dict[str, Any] | None) -> None:
        """Экран требует ввода: один ответ из manual_answers.json (без повторов)."""
        ctx = self.ctx
        row, answer, base_path, route_id = await asyncio.to_thread(
            self._prepare_manual_answer, screen_id, item
        )
        if row is None or not answer or base_path is None:
            return
        if int(row["depth_min"] or 0) >= ctx.cfg.max_depth:
            return
        once_key = f"answered:{screen_id}"
        if ctx.current_screen_id != screen_id or ctx.current_msg is None:
            ok = await self._return_to_screen(screen_id, base_path, route_id)
            if not ok or ctx.current_screen_id != screen_id:
                return
        live_text = (
            getattr(ctx.current_msg, "raw_text", None)
            or getattr(ctx.current_msg, "message", None)
            or getattr(ctx.current_msg, "text", None)
            or ""
        )
        if live_text:
            if ctx.safety.screen_is_sensitive(live_text):
                return
            live_answer = ctx.safety.manual_answer(ctx.manual_answers, ctx.bot, live_text)
            if not live_answer:
                return
            answer = live_answer
        from_rowid = ctx.current_msg_rowid
        await ctx.ensure_action_budget_async()
        outcome = await ctx.navigator.send_text(answer, why="manual_answer")
        await asyncio.to_thread(self._record_manual_answer_bump)
        if getattr(outcome, "delivered", False) or outcome.message is not None:
            await asyncio.to_thread(ctx.state.progress_set, ctx.bot, once_key, "1")
        if outcome.message is not None:
            await self._observe_manual_answer_outcome(
                outcome, screen_id, row["depth_min"], route_id, base_path, from_rowid
            )
