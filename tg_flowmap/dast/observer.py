"""Наблюдение и фингерпринтинг экранов при DAST-обходе ботов."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from .capture import capture_message, extract_buttons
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

if TYPE_CHECKING:
    from .crawler import BotCrawler


class ScreenObserver:
    """Фиксирует экраны, сообщения, кнопки, медиа и маршруты в состоянии обходчика."""

    def __init__(self, crawler: BotCrawler) -> None:
        self._crawler = crawler

    def capture_and_fp(self, msg, event_type: str):
        c = self._crawler
        capture = capture_message(msg, c.bot, event_type, c.state)
        buttons = extract_buttons(getattr(msg, "reply_markup", None), capture.message_id)
        c.safety.classify_buttons(buttons, capture.raw_text)
        fp = screen_fingerprint(
            capture.raw_text,
            [e.to_dict() for e in capture.entities],
            [b.to_dict() for b in buttons],
            [m.to_dict() for m in capture.media],
            c.volatile,
            has_force_reply=capture.has_force_reply,
        )
        return capture, buttons, fp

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
    ) -> tuple[ScreenRef, bool, int]:
        """Фиксирует экран: canonical screen + версионное сообщение + button instances + маршрут."""
        c = self._crawler
        capture, buttons, fp = c._capture_and_fp(msg, event_type)
        screen_id = screen_id_of(fp)
        allowed_types = ("callback", "reply") if c.cfg.press_reply_keyboard else ("callback",)
        pressable = [
            b for b in buttons
            if not b.blocked_reason and b.button_type in allowed_types
        ]
        nav_labels = [
            b.label for b in buttons
            if not b.blocked_reason and b.button_type in ("callback", "reply")
        ]
        requires_input = c.safety.screen_requires_input(
            capture.raw_text,
            capture.has_force_reply,
            nav_labels,
        )

        def _upsert_screen_meta() -> bool:
            existing = c.state.get_screen_by_fp(c.bot, fp)
            is_created = existing is None
            if is_created:
                _, is_created = c.state.upsert_screen(
                    c.bot,
                    screen_id,
                    fp,
                    depth,
                    normalize_text(capture.raw_text, c.volatile),
                    requires_input,
                )
            elif requires_input:
                c.state.set_screen_requires_input(c.bot, screen_id, True)
            return is_created

        created = await asyncio.to_thread(_upsert_screen_meta)
        c.graph.add_node(screen_id)

        if capture.media and c.navigator is not None and c.media_dir is not None:
            primary_media = next((m for m in capture.media if m.kind != "web_preview"), None)
            if primary_media is not None:
                primary_media.file_path = await c.navigator.download_media(msg, c.media_dir)

        def _persist_message_and_route() -> tuple[int, bool]:
            msg_rowid = c.state.insert_message(capture, screen_id)
            c.state.insert_button_instances(c.bot, screen_id, msg_rowid, buttons)
            if created:
                fps = [button_fingerprint(b.label, b.callback_hex, b.url, b.button_type) for b in buttons]
                c.state.insert_buttons(c.bot, screen_id, msg_rowid, buttons, fps)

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
                rfp = route_fingerprint(fp, parent_route_id, entry_action)
                route_id = route_id_of(rfp)
                c.state.upsert_route(c.bot, route_id, rfp, parent_route_id, screen_id, path_steps, depth)
                if created and depth < c.cfg.max_depth and (pressable or requires_input):
                    c.state.push_frontier(c.bot, route_id, screen_id, path_steps, depth)

            screen_row = c.state.get_screen_by_fp(c.bot, fp)
            eff_req_input = bool(screen_row["requires_input"]) if screen_row else requires_input
            return msg_rowid, eff_req_input

        msg_rowid, eff_req_input = await asyncio.to_thread(_persist_message_and_route)

        if c._current_msg is not None and getattr(msg, "id", None) == getattr(c._current_msg, "id", None):
            c._set_position(screen_id, msg, msg_rowid)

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
            ref, created, rowid = await self._crawler._observe(
                m, _outcome_event_type(kind), depth, None, [], entry, None, create_route=False
            )
            observed.append((m, ref, created, rowid))
        if not observed:
            return None
        nav_idx = select_nav_index([m for m, _ref, _c, _r in observed])
        nav_msg, nav_ref, _created, nav_rowid = observed[nav_idx]
        return nav_msg, nav_ref, nav_rowid

    async def process_start_outcome(self, outcome) -> tuple[object, ScreenRef, int] | None:
        """Единая обработка ответа на /start (primary + extras)."""
        return await self._crawler._observe_outcome_messages(outcome, depth=0, entry_prefix="/start")

    async def observe_outcome_for_step(
        self, outcome, depth: int = 0
    ) -> tuple[object | None, ScreenRef | None, int | None]:
        """Обработка multi-message ответа при переходе по графу."""
        res = await self._crawler._observe_outcome_messages(outcome, depth=depth)
        return res if res is not None else (None, None, None)
