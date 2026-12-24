"""Единая live-проверка безопасности кнопок перед нажатием в DAST."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .capture import is_force_reply

if TYPE_CHECKING:
    from .safety import SafetyFilter


def message_has_force_reply(msg: object | None) -> bool:
    """True, если актуальное сообщение содержит ReplyForceReply/ReplyKeyboardForceReply."""
    if msg is None:
        return False
    return is_force_reply(getattr(msg, "reply_markup", None))


def resolve_live_screen_text(
    state: Any,
    bot: str,
    screen_id: str | None,
    current_msg: object | None = None,
) -> str:
    """Возвращает исходный текст экрана для live-проверки безопасности (без потери цен)."""
    if current_msg is not None:
        raw = getattr(current_msg, "raw_text", None) or getattr(current_msg, "message", None)
        if isinstance(raw, str) and raw:
            return raw

    if state is not None and screen_id:
        latest = state.latest_message_text(bot, screen_id)
        if isinstance(latest, str) and latest:
            return latest
        scr_row = state.get_screen(bot, screen_id)
        if scr_row is not None:
            return str(scr_row["text_norm"] or "")
    return ""


def check_live_button_safety(
    safety: SafetyFilter | None,
    *,
    label: str,
    button_type: str,
    callback_data: bytes | str | None = None,
    requires_password: bool = False,
    current_msg: object | None = None,
    state: Any = None,
    bot: str = "",
    screen_id: str | None = None,
) -> tuple[bool, str | None]:
    """Проверяет допустимость нажатия кнопки по живому тексту и ForceReply-разметке."""
    if safety is None:
        return True, None
    screen_text = resolve_live_screen_text(state, bot, screen_id, current_msg)
    cb_arg = callback_data if isinstance(callback_data, (bytes, bytearray)) or callback_data is None else str(callback_data).encode("utf-8", errors="ignore")
    return safety.button_verdict(
        label=label,
        button_type=button_type,
        screen_text=screen_text,
        callback_data=cb_arg,
        requires_password=requires_password,
        has_force_reply=message_has_force_reply(current_msg),
    )
