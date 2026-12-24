"""Наблюдение и фингерпринтинг экранов при DAST-обходе ботов."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from typing import Any

from .capture import capture_message, extract_buttons
from .crawler_context import CrawlerContext
from .crawler_helpers import outcome_event_type, select_nav_index
from .fingerprint import (
    button_fingerprint,
    normalize_text,
    route_fingerprint,
    route_id_of,
    screen_fingerprint,
    screen_id_of,
)
from .models import ButtonRef, MessageCapture, PressOutcome, ScreenRef


def _build_route_path_steps(
    parent_path: list[dict[str, Any]],
    screen_id: str,
    entry_action: str | None,
    entry_button_fp: str | None,
    entry_extra: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    path_steps = list(parent_path)
    if entry_action is None:
        return path_steps
    step = {
        "screen_id": screen_id,
        "action": entry_action,
        "button_fp": entry_button_fp or "",
    }
    if entry_extra:
        step.update(entry_extra)
    return path_steps + [step]


class ScreenObserver:
    """Фиксирует экраны, сообщения, кнопки, медиа и маршруты в состоянии обходчика."""

    def __init__(
        self,
        context: CrawlerContext,
        *,
        on_alt_entry_candidate: Callable[..., None] | None = None,
    ) -> None:
        self.ctx = context
        self._on_alt_entry_candidate = on_alt_entry_candidate

    def capture_and_fp(
        self,
        msg: Any,
        event_type: str,
        context_key: str | None = None,
    ) -> tuple[MessageCapture, list[ButtonRef], str]:
        ctx = self.ctx
        capture = capture_message(msg, ctx.bot, event_type, ctx.state)
        buttons = extract_buttons(getattr(msg, "reply_markup", None), capture.message_id)
        ctx.safety.classify_buttons(buttons, capture.raw_text, has_force_reply=capture.has_force_reply)
        fp = screen_fingerprint(
            capture.raw_text,
            [e.to_dict() for e in capture.entities],
            [b.to_dict() for b in buttons],
            [m.to_dict() for m in capture.media],
            ctx.volatile,
            has_force_reply=capture.has_force_reply,
            context_key=context_key,
        )
        return capture, buttons, fp

    def _resolve_effective_fingerprint(
        self,
        capture: Any,
        buttons: list[Any],
        base_fp: str,
        context_key: str | None,
        force_context_split: bool,
    ) -> str:
        ctx = self.ctx
        if not context_key or not (force_context_split or base_fp in ctx.divergent_base_fps):
            return base_fp
        primary_ctx = ctx.primary_entry_context.get(base_fp)
        if not force_context_split and not (primary_ctx and context_key != primary_ctx):
            return base_fp
        return screen_fingerprint(
            capture.raw_text,
            [e.to_dict() for e in capture.entities],
            [b.to_dict() for b in buttons],
            [m.to_dict() for m in capture.media],
            ctx.volatile,
            has_force_reply=capture.has_force_reply,
            context_key=context_key,
        )

    def _upsert_screen_meta(
        self,
        screen_id: str,
        fp: str,
        depth: int,
        raw_text: str,
        requires_input: bool,
    ) -> tuple[bool, bool, int | None]:
        ctx = self.ctx
        existing = ctx.state.get_screen_by_fp(ctx.bot, fp)
        prev_depth = existing["depth_min"] if existing is not None else None
        _, is_created = ctx.state.upsert_screen(
            ctx.bot,
            screen_id,
            fp,
            depth,
            normalize_text(raw_text, ctx.volatile),
            requires_input,
        )
        if not is_created and requires_input:
            ctx.state.set_screen_requires_input(ctx.bot, screen_id, True)
        became_eligible = (
            (not is_created)
            and (prev_depth is None or prev_depth >= ctx.cfg.max_depth)
            and (depth < ctx.cfg.max_depth)
        )
        return is_created, became_eligible, prev_depth

    def _persist_route_and_frontier(
        self,
        *,
        screen_id: str,
        fp: str,
        base_fp: str,
        depth: int,
        created: bool,
        became_eligible: bool,
        prev_depth: int | None,
        parent_route_id: str | None,
        parent_path: list[dict[str, Any]],
        entry_action: str | None,
        entry_button_fp: str | None,
        entry_extra: dict[str, Any] | None,
        context_key: str | None,
        buttons: list[Any],
        pressable: list[Any],
        requires_input: bool,
    ) -> None:
        ctx = self.ctx
        path_steps = _build_route_path_steps(
            parent_path, screen_id, entry_action, entry_button_fp, entry_extra
        )
        rfp = route_fingerprint(fp, parent_route_id, entry_action, entry_action_id=entry_button_fp)
        route_id = route_id_of(rfp)
        stored_route_id, _ = ctx.state.upsert_route(
            ctx.bot, route_id, rfp, parent_route_id, screen_id, path_steps, depth
        )
        ctx.last_observed_route_id = stored_route_id
        if (created or became_eligible) and depth < ctx.cfg.max_depth and (pressable or requires_input):
            ctx.state.push_frontier(ctx.bot, stored_route_id, screen_id, path_steps, depth)
        if not created and fp == base_fp and self._on_alt_entry_candidate is not None:
            self._on_alt_entry_candidate(
                ctx,
                screen_id=screen_id,
                base_fp=base_fp,
                existing_depth=prev_depth,
                parent_route_id=parent_route_id,
                parent_path=parent_path,
                entry_action=entry_action,
                entry_button_fp=entry_button_fp,
                entry_extra=entry_extra,
                path_steps=path_steps,
                route_id=stored_route_id,
                depth=depth,
                context_key=context_key,
                buttons=buttons,
            )

    def _persist_message_and_route(
        self,
        *,
        capture: Any,
        buttons: list[Any],
        pressable: list[Any],
        screen_id: str,
        fp: str,
        base_fp: str,
        depth: int,
        created: bool,
        became_eligible: bool,
        prev_depth: int | None,
        create_route: bool,
        parent_route_id: str | None,
        parent_path: list[dict[str, Any]],
        entry_action: str | None,
        entry_button_fp: str | None,
        entry_extra: dict[str, Any] | None,
        context_key: str | None,
        requires_input: bool,
    ) -> tuple[int, bool]:
        ctx = self.ctx
        msg_rowid = ctx.state.insert_message(capture, screen_id)
        ctx.state.insert_button_instances(ctx.bot, screen_id, msg_rowid, buttons)
        if created:
            fps = [button_fingerprint(b.label, b.callback_hex, b.url, b.button_type) for b in buttons]
            ctx.state.insert_buttons(ctx.bot, screen_id, msg_rowid, buttons, fps)

        if create_route:
            self._persist_route_and_frontier(
                screen_id=screen_id,
                fp=fp,
                base_fp=base_fp,
                depth=depth,
                created=created,
                became_eligible=became_eligible,
                prev_depth=prev_depth,
                parent_route_id=parent_route_id,
                parent_path=parent_path,
                entry_action=entry_action,
                entry_button_fp=entry_button_fp,
                entry_extra=entry_extra,
                context_key=context_key,
                buttons=buttons,
                pressable=pressable,
                requires_input=requires_input,
            )

        screen_row = ctx.state.get_screen_by_fp(ctx.bot, fp)
        eff_req_input = bool(screen_row["requires_input"]) if screen_row else requires_input
        return msg_rowid, eff_req_input

    async def _download_primary_media(self, msg: Any, capture: MessageCapture) -> None:
        ctx = self.ctx
        if capture.media and ctx.navigator is not None and ctx.media_dir is not None:
            primary_media = next((m for m in capture.media if m.kind != "web_preview"), None)
            if primary_media is not None:
                primary_media.file_path = await ctx.navigator.download_media(msg, ctx.media_dir)

    async def observe(
        self,
        msg: Any,
        event_type: str,
        depth: int,
        parent_route_id: str | None,
        parent_path: list[dict[str, Any]],
        entry_action: str | None,
        entry_button_fp: str | None,
        create_route: bool = True,
        entry_extra: dict[str, Any] | None = None,
        context_key: str | None = None,
        force_context_split: bool = False,
    ) -> tuple[ScreenRef, bool, int]:
        """Фиксирует экран: canonical screen + версионное сообщение + button instances + маршрут."""
        ctx = self.ctx
        capture, buttons, base_fp = await asyncio.to_thread(self.capture_and_fp, msg, event_type)
        fp = self._resolve_effective_fingerprint(
            capture, buttons, base_fp, context_key, force_context_split
        )
        screen_id = screen_id_of(fp)
        ctx.base_fp_by_screen[screen_id] = base_fp
        allowed_types = ("callback", "reply") if ctx.cfg.press_reply_keyboard else ("callback",)
        pressable = [b for b in buttons if not b.blocked_reason and b.button_type in allowed_types]
        requires_input = ctx.safety.screen_requires_input(
            capture.raw_text, capture.has_force_reply, [b.label for b in pressable]
        )

        created, became_eligible, prev_depth = await asyncio.to_thread(
            self._upsert_screen_meta, screen_id, fp, depth, capture.raw_text, requires_input
        )
        if created and context_key and fp == base_fp and base_fp not in ctx.primary_entry_context:
            ctx.primary_entry_context[base_fp] = context_key
        ctx.graph.add_node(screen_id)
        await self._download_primary_media(msg, capture)

        ctx.last_observed_route_id = None
        msg_rowid, eff_req_input = await asyncio.to_thread(
            partial(
                self._persist_message_and_route,
                capture=capture, buttons=buttons, pressable=pressable,
                screen_id=screen_id, fp=fp, base_fp=base_fp, depth=depth,
                created=created, became_eligible=became_eligible, prev_depth=prev_depth,
                create_route=create_route, parent_route_id=parent_route_id,
                parent_path=parent_path, entry_action=entry_action,
                entry_button_fp=entry_button_fp, entry_extra=entry_extra,
                context_key=context_key, requires_input=requires_input,
            )
        )

        if ctx.current_msg is not None and getattr(msg, "id", None) == getattr(ctx.current_msg, "id", None):
            ctx.set_position(
                screen_id, msg, msg_rowid,
                route_id=ctx.last_observed_route_id or ctx.current_route_id,
            )
        return (
            ScreenRef(screen_id=screen_id, fingerprint=fp, depth=depth, requires_input=eff_req_input),
            created,
            msg_rowid,
        )

    async def observe_outcome_messages(
        self,
        outcome: PressOutcome,
        depth: int,
        entry_prefix: str | None = None,
        context_key: str | None = None,
    ) -> tuple[object, ScreenRef, int] | None:
        """Наблюдает primary и extra_messages с create_route=False и выбирает навигационный экран."""
        if outcome.message is None:
            return None
        msgs = [(outcome.kind, outcome.message)]
        for kind, m in (getattr(outcome, "extra_messages", None) or []):
            msgs.append((kind, m))
        observed: list[tuple[object, ScreenRef, bool, int]] = []
        for i, (kind, m) in enumerate(msgs):
            entry = None
            if entry_prefix is not None:
                entry = entry_prefix if i == 0 else f"{entry_prefix} (+{i})"
            ref, created, rowid = await self.observe(
                m,
                outcome_event_type(kind),
                depth,
                None,
                [],
                entry,
                None,
                create_route=False,
                context_key=context_key,
            )
            observed.append((m, ref, created, rowid))
        if not observed:
            return None
        nav_idx = select_nav_index([m for m, _ref, _c, _r in observed])
        nav_msg, nav_ref, _created, nav_rowid = observed[nav_idx]
        return nav_msg, nav_ref, nav_rowid

    async def process_start_outcome(self, outcome: PressOutcome) -> tuple[object, ScreenRef, int] | None:
        """Единая обработка ответа на /start (primary + extras)."""
        return await self.observe_outcome_messages(outcome, depth=0, entry_prefix="/start")

    async def observe_outcome_for_step(
        self, outcome: PressOutcome, depth: int = 0, context_key: str | None = None
    ) -> tuple[object | None, ScreenRef | None, int | None]:
        """Обработка multi-message ответа при переходе по графу."""
        res = await self.observe_outcome_messages(outcome, depth=depth, context_key=context_key)
        return res if res is not None else (None, None, None)
