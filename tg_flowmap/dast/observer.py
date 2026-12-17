"""Наблюдение и фингерпринтинг экранов при DAST-обходе ботов."""

from __future__ import annotations

import asyncio
from typing import Any

from .capture import capture_message, extract_buttons
from .crawler_context import CrawlerContext
from .crawler_helpers import _outcome_event_type, select_nav_index
from .fingerprint import (
    button_fingerprint,
    normalize_text,
    route_fingerprint,
    route_id_of,
    screen_fingerprint,
    screen_id_of,
)
from .models import ScreenRef


class ScreenObserver:
    """Фиксирует экраны, сообщения, кнопки, медиа и маршруты в состоянии обходчика."""

    def __init__(self, context: CrawlerContext) -> None:
        self.ctx = context

    def capture_and_fp(
        self,
        msg,
        event_type: str,
        context_key: str | None = None,
    ):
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

    def _queue_alt_entry_if_eligible(
        self,
        *,
        screen_id: str,
        base_fp: str,
        existing_depth: int | None,
        parent_route_id: str | None,
        parent_path: list[dict],
        entry_action: str | None,
        entry_button_fp: str | None,
        entry_extra: dict | None,
        path_steps: list[dict],
        route_id: str,
        depth: int,
        context_key: str | None,
        buttons: list[Any],
    ) -> None:
        ctx = self.ctx
        if depth <= 0 or depth >= ctx.cfg.max_depth or not context_key or base_fp in ctx.divergent_base_fps:
            return
        if existing_depth is not None and existing_depth == 0:
            return
        primary_ctx = ctx.primary_entry_context.get(base_fp)
        if not primary_ctx or context_key == primary_ctx:
            return
        from_screen = (
            parent_path[-1]["screen_id"]
            if parent_path
            else (context_key.split("|", 1)[0] if "|" in context_key else None)
        )
        if not from_screen or from_screen == screen_id:
            return
        if any(step.get("screen_id") == screen_id for step in parent_path):
            return
        norm_entry = normalize_text(entry_action or "")
        if any(bw and bw in norm_entry for bw in getattr(ctx.safety, "back_words", ())):
            return
        alt_key = (screen_id, context_key)
        if alt_key in ctx.probed_alt_entries:
            return
        if any(
            (a.get("original_screen_id"), a.get("entry_context")) == alt_key
            for a in ctx.alt_entry_routes
        ):
            return
        ctx.alt_entry_routes.append({
            "original_screen_id": screen_id,
            "base_fp": base_fp,
            "entry_context": context_key,
            "parent_route_id": parent_route_id,
            "parent_path": list(parent_path),
            "from_screen": from_screen,
            "action_id": entry_button_fp or "",
            "label": entry_action or "",
            "entry_extra": dict(entry_extra) if entry_extra else None,
            "route_id": route_id,
            "path": list(path_steps),
            "depth": depth,
            "callbacks_by_pos": {
                (b.row, b.col, b.button_type): b.callback_data
                for b in buttons
                if b.callback_data is not None
            },
        })

    async def observe(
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
        context_key: str | None = None,
        force_context_split: bool = False,
    ) -> tuple[ScreenRef, bool, int]:
        """Фиксирует экран: canonical screen + версионное сообщение + button instances + маршрут."""
        ctx = self.ctx
        capture, buttons, base_fp = self.capture_and_fp(msg, event_type)
        effective_ctx = None
        if context_key and (force_context_split or base_fp in ctx.divergent_base_fps):
            primary_ctx = ctx.primary_entry_context.get(base_fp)
            if force_context_split or (primary_ctx and context_key != primary_ctx):
                effective_ctx = context_key

        if effective_ctx:
            fp = screen_fingerprint(
                capture.raw_text,
                [e.to_dict() for e in capture.entities],
                [b.to_dict() for b in buttons],
                [m.to_dict() for m in capture.media],
                ctx.volatile,
                has_force_reply=capture.has_force_reply,
                context_key=effective_ctx,
            )
        else:
            fp = base_fp
        screen_id = screen_id_of(fp)
        ctx.base_fp_by_screen[screen_id] = base_fp
        allowed_types = ("callback", "reply") if ctx.cfg.press_reply_keyboard else ("callback",)
        pressable = [
            b for b in buttons
            if not b.blocked_reason and b.button_type in allowed_types
        ]
        nav_labels = [
            b.label for b in buttons
            if not b.blocked_reason and b.button_type in allowed_types
        ]
        requires_input = ctx.safety.screen_requires_input(
            capture.raw_text,
            capture.has_force_reply,
            nav_labels,
        )

        def _upsert_screen_meta() -> tuple[bool, bool, int | None]:
            existing = ctx.state.get_screen_by_fp(ctx.bot, fp)
            prev_depth = existing["depth_min"] if existing is not None else None
            _, is_created = ctx.state.upsert_screen(
                ctx.bot,
                screen_id,
                fp,
                depth,
                normalize_text(capture.raw_text, ctx.volatile),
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

        created, became_eligible, prev_depth = await asyncio.to_thread(_upsert_screen_meta)
        if created and context_key and fp == base_fp and base_fp not in ctx.primary_entry_context:
            ctx.primary_entry_context[base_fp] = context_key
        ctx.graph.add_node(screen_id)

        if capture.media and ctx.navigator is not None and ctx.media_dir is not None:
            primary_media = next((m for m in capture.media if m.kind != "web_preview"), None)
            if primary_media is not None:
                primary_media.file_path = await ctx.navigator.download_media(msg, ctx.media_dir)

        ctx.last_observed_route_id = None

        def _persist_message_and_route() -> tuple[int, bool]:
            msg_rowid = ctx.state.insert_message(capture, screen_id)
            ctx.state.insert_button_instances(ctx.bot, screen_id, msg_rowid, buttons)
            if created:
                fps = [button_fingerprint(b.label, b.callback_hex, b.url, b.button_type) for b in buttons]
                ctx.state.insert_buttons(ctx.bot, screen_id, msg_rowid, buttons, fps)

            if create_route:
                path_steps = list(parent_path)
                if entry_action is not None:
                    step = {
                        "screen_id": screen_id,
                        "action": entry_action,
                        "button_fp": entry_button_fp or "",
                    }
                    if entry_extra:
                        step.update(entry_extra)
                    path_steps = path_steps + [step]
                rfp = route_fingerprint(fp, parent_route_id, entry_action, entry_action_id=entry_button_fp)
                route_id = route_id_of(rfp)
                stored_route_id, _ = ctx.state.upsert_route(
                    ctx.bot, route_id, rfp, parent_route_id, screen_id, path_steps, depth
                )
                ctx.last_observed_route_id = stored_route_id
                if (created or became_eligible) and depth < ctx.cfg.max_depth and (pressable or requires_input):
                    ctx.state.push_frontier(ctx.bot, stored_route_id, screen_id, path_steps, depth)
                if not created and fp == base_fp:
                    self._queue_alt_entry_if_eligible(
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

            screen_row = ctx.state.get_screen_by_fp(ctx.bot, fp)
            eff_req_input = bool(screen_row["requires_input"]) if screen_row else requires_input
            return msg_rowid, eff_req_input

        msg_rowid, eff_req_input = await asyncio.to_thread(_persist_message_and_route)

        if ctx.current_msg is not None and getattr(msg, "id", None) == getattr(ctx.current_msg, "id", None):
            ctx.set_position(
                screen_id,
                msg,
                msg_rowid,
                route_id=ctx.last_observed_route_id or ctx.current_route_id,
            )

        return (
            ScreenRef(
                screen_id=screen_id,
                fingerprint=fp,
                depth=depth,
                requires_input=eff_req_input,
            ),
            created,
            msg_rowid,
        )

    async def observe_outcome_messages(
        self,
        outcome,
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
                _outcome_event_type(kind),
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

    async def process_start_outcome(self, outcome) -> tuple[object, ScreenRef, int] | None:
        """Единая обработка ответа на /start (primary + extras)."""
        return await self.observe_outcome_messages(outcome, depth=0, entry_prefix="/start")

    async def observe_outcome_for_step(
        self, outcome, depth: int = 0, context_key: str | None = None
    ) -> tuple[object | None, ScreenRef | None, int | None]:
        """Обработка multi-message ответа при переходе по графу."""
        res = await self.observe_outcome_messages(outcome, depth=depth, context_key=context_key)
        return res if res is not None else (None, None, None)
