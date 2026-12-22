"""Навигатор: /start, нажатия inline/reply кнопок, ожидание результата.

Все действия проходят конвейер: safety → timeline (pending) → лимитеры
(per-bot → global → FloodGate) → запрос → timeline (финальный статус).
Внутри одного бота действия строго последовательны; атрибуция ответов —
через per-bot очередь событий (фильтр по chat_id делает scheduler).
"""

from __future__ import annotations

import asyncio
import random
import time
from pathlib import Path
from typing import Any

from .config import Config
from .models import ButtonRef, CallbackResult, PressOutcome
from .ratelimit import FloodGate, GlobalLimiter, PerBotLimiter
from .state import State
from .timeline_log import ActionLogger
from .tl_serial import clean

_LOADING_HINTS = (
    "загрузка",
    "загружаю",
    "подождите",
    "минуточку",
    "секунду",
    "обработка",
    "обрабатываю",
    "loading",
    "please wait",
    "processing",
    "working",
    "fetching",
    "⏳",
    "⌛",
    "🔄",
)


def _is_ready_interactive_message(msg: object) -> bool:
    markup = getattr(msg, "reply_markup", None)
    rows = getattr(markup, "rows", None) if markup is not None else None
    has_buttons = bool(rows and any(getattr(row, "buttons", None) for row in rows))
    if not has_buttons:
        return False
    raw_text = getattr(msg, "raw_text", None)
    if not isinstance(raw_text, str):
        raw_text = getattr(msg, "message", None)
    if not isinstance(raw_text, str):
        raw_text = getattr(msg, "text", None)
    low = (raw_text or "").strip().lower()
    return not any(hint in low for hint in _LOADING_HINTS)


def _is_callback_timeout_error(err: str) -> bool:
    low = err.lower()
    return (
        low.startswith(("botresponsetimeouterror:", "timeouterror:"))
        or "bot_response_timeout" in low
    )


class EventRouter:
    """Per-bot очередь входящих new/edit событий чата."""

    def __init__(self, *, adaptive: bool = True) -> None:
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self.adaptive = adaptive

    def feed(self, kind: str, message: Any) -> None:
        self._queue.put_nowait((kind, message))

    def drain(self) -> None:
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def wait_result(
        self, timeout: float, stabilization: float, *, adaptive: bool | None = None
    ) -> tuple[tuple[str, Any] | None, list[tuple[str, Any]]]:
        """(primary(kind, message) | None, extras). После первичного события
        ждёт тишины stabilization секунд (или сокращённое окно, если пришло готовое меню)."""
        use_adaptive = self.adaptive if adaptive is None else adaptive
        primary = None
        extras: list[tuple[str, Any]] = []
        start = time.monotonic()
        while primary is None:
            remain = timeout - (time.monotonic() - start)
            if remain <= 0:
                break
            try:
                kind, msg = await asyncio.wait_for(self._queue.get(), timeout=remain)
                primary = (kind, msg)
            except asyncio.TimeoutError:
                break
        if primary is None:
            return None, extras
        hard_deadline = start + timeout * 2
        latest_msg = primary[1]
        while True:
            eff_stab = (
                min(stabilization, max(0.15, stabilization * 0.25))
                if (use_adaptive and stabilization > 0 and _is_ready_interactive_message(latest_msg))
                else stabilization
            )
            remain = min(eff_stab, hard_deadline - time.monotonic())
            if remain <= 0:
                break
            try:
                kind, msg = await asyncio.wait_for(self._queue.get(), timeout=remain)
                extras.append((kind, msg))
                latest_msg = msg
            except asyncio.TimeoutError:
                break  # тишина stabilization секунд — стабилизировалось
        return primary, extras


class Navigator:
    def __init__(
        self,
        client: Any,
        bot: str,
        chat: Any,
        router: EventRouter,
        cfg: Config,
        state: State,
        logger: ActionLogger,
        per_bot_limiter: PerBotLimiter,
        global_limiter: GlobalLimiter,
        flood_gate: FloodGate,
    ) -> None:
        self.client = client
        self.bot = bot
        self.chat = chat
        self.router = router
        self.cfg = cfg
        self.state = state
        self.logger = logger
        self.per_bot = per_bot_limiter
        self.global_limiter = global_limiter
        self.flood_gate = flood_gate
        self._last_start_ts: float | None = None

    # ------------------------------------------------------------- конвейер
    async def _through_limiters(self) -> None:
        """Порядок: per-bot задержка, затем согласованная проверка FloodGate и GlobalLimiter."""
        await self.per_bot.wait()
        while True:
            await self.flood_gate.wait_open()
            gen_before = getattr(self.flood_gate, "generation", 0)
            await self.global_limiter.acquire()
            if (
                not getattr(self.flood_gate, "paused", False)
                and getattr(self.flood_gate, "generation", 0) == gen_before
            ):
                break

    def _flood_wait_seconds(self, exc: Exception) -> int | None:
        try:
            seconds = getattr(exc, "seconds", None)
            return int(seconds) if seconds is not None else None
        except (TypeError, ValueError):
            return None

    # -------------------------------------------------------------- экшены
    async def _handle_action_exception(
        self, action_id: str, t0: float, exc: Exception, *, delivered: bool = False,
    ) -> PressOutcome:
        fw = self._flood_wait_seconds(exc)
        if fw is not None:
            await self.flood_gate.pause(fw + random.uniform(1, 5))
        duration_ms = int((time.monotonic() - t0) * 1000)
        await self.logger.finish_action(
            action_id, self.bot, "error", duration_ms=duration_ms, error=str(exc),
        )
        return PressOutcome(
            kind="error",
            error=str(exc),
            duration_ms=duration_ms,
            action_id=action_id,
            delivered=delivered,
        )

    async def _send_message_action(
        self,
        action_name: str,
        start_payload: dict[str, Any],
        text: str,
        *,
        mark_start_ts: bool = False,
    ) -> PressOutcome:
        action_id = await self.logger.start_action(self.bot, action_name, start_payload)
        t0 = time.monotonic()
        delivered = False
        try:
            await self._through_limiters()
            self.router.drain()
            await self.client.send_message(self.chat, text)
            delivered = True
            if mark_start_ts:
                self._last_start_ts = time.monotonic()
            if hasattr(self.router, "adaptive"):
                self.router.adaptive = getattr(self.cfg, "adaptive_stabilization", True)
            primary, extras = await self.router.wait_result(
                self.cfg.wait_response_timeout,
                self.cfg.wait_stabilization,
            )
            duration_ms = int((time.monotonic() - t0) * 1000)
            if primary is None:
                out = PressOutcome(
                    kind="timeout",
                    duration_ms=duration_ms,
                    action_id=action_id,
                    delivered=delivered,
                )
                status = "timeout"
            else:
                out = PressOutcome(
                    kind=primary[0],
                    message=primary[1],
                    extra_messages=extras,
                    duration_ms=duration_ms,
                    action_id=action_id,
                    delivered=delivered,
                )
                status = "success"
            await self.logger.finish_action(
                action_id, self.bot, status, duration_ms=duration_ms, payload={"result": out.kind},
            )
            return out
        except asyncio.CancelledError:
            await self.logger.finish_action(action_id, self.bot, "interrupted", error="cancelled")
            raise
        except Exception as e:  # noqa: BLE001
            return await self._handle_action_exception(action_id, t0, e, delivered=delivered)

    async def send_start(self) -> PressOutcome:
        # повторный /start не чаще start_cooldown
        if self._last_start_ts is not None:
            since = time.monotonic() - self._last_start_ts
            if since < self.cfg.start_cooldown:
                await asyncio.sleep(self.cfg.start_cooldown - since)
        return await self._send_message_action("/start", {}, "/start", mark_start_ts=True)

    async def send_text(self, text: str, why: str = "manual_answer") -> PressOutcome:
        """Отправка разрешённого текста (manual_answers.json) — тот же конвейер."""
        masked_text = f"[скрыто, длина {len(text or '')}]"
        return await self._send_message_action(f"text:{why}", {"text": masked_text}, text)

    async def _dispatch_button_press(
        self, action_id: str, button: ButtonRef, message_id: int
    ) -> tuple[CallbackResult | None, str | None, bool, PressOutcome | None]:
        if button.button_type == "callback" and button.callback_data is not None:
            cb, err = await self._press_callback(button, message_id)
            return cb, err, (err is None or _is_callback_timeout_error(err)), None
        if button.button_type == "reply" and self.cfg.press_reply_keyboard:
            await self.client.send_message(self.chat, button.label)
            return None, None, True, None
        error = f"unsupported button type: {button.button_type}"
        await self.logger.finish_action(action_id, self.bot, "blocked", error=error)
        return None, error, False, PressOutcome(kind="error", action_id=action_id, error=error)

    async def _await_button_events(self, err: str | None) -> tuple[tuple[str, Any] | None, list[tuple[str, Any]]]:
        if err is not None and not _is_callback_timeout_error(err):
            return None, []
        if hasattr(self.router, "adaptive"):
            self.router.adaptive = getattr(self.cfg, "adaptive_stabilization", True)
        return await self.router.wait_result(
            self.cfg.wait_response_timeout,
            self.cfg.wait_stabilization,
        )

    @staticmethod
    def _classify_press_outcome(
        primary: tuple[str, Any] | None, err: str | None, cb: CallbackResult | None
    ) -> tuple[str, Any, str]:
        if primary is not None:
            return primary[0], primary[1], "success"
        if err is not None:
            return "error", None, "error"
        if cb is not None and cb.exception is None:
            return "answer_only", None, "success"
        return "timeout", None, "timeout"

    async def press_button(self, button: ButtonRef, message_id: int) -> PressOutcome:
        """Нажатие inline-callback или reply-кнопки. Полный результат
        GetBotCallbackAnswerRequest сохраняется в PressOutcome.callback.
        Заблокированная safety-фильтром кнопка не нажимается НИКОГДА,
        даже при прямом вызове."""
        payload = {
            "label": button.label, "button_type": button.button_type,
            "callback_hex": button.callback_hex, "url": button.url,
            "screen_msg_id": message_id,
        }
        action_id = await self.logger.start_action(self.bot, "press", payload)
        if button.blocked_reason or button.requires_password:
            reason = ("requires_password" if button.requires_password
                      else f"blocked:{button.blocked_reason}")
            await self.logger.finish_action(action_id, self.bot, "blocked", error=reason)
            return PressOutcome(kind="error", action_id=action_id, error=reason)
        t0 = time.monotonic()
        delivered = False
        try:
            await self._through_limiters()
            self.router.drain()
            cb, err, delivered, blocked_outcome = await self._dispatch_button_press(
                action_id, button, message_id
            )
            if blocked_outcome is not None:
                return blocked_outcome
            primary, extras = await self._await_button_events(err)
            duration_ms = int((time.monotonic() - t0) * 1000)
            kind, message, status = self._classify_press_outcome(primary, err, cb)
            if cb is not None:
                cb.duration_ms = duration_ms
            await self.logger.finish_action(
                action_id, self.bot, status, duration_ms=duration_ms, error=err,
                payload={"result": kind, "answer": cb.message if cb else None})
            return PressOutcome(
                kind=kind, message=message, callback=cb,
                duration_ms=duration_ms, extra_messages=extras, error=err,
                action_id=action_id, delivered=delivered)
        except asyncio.CancelledError:
            await self.logger.finish_action(action_id, self.bot, "interrupted", error="cancelled")
            raise
        except Exception as e:  # noqa: BLE001
            return await self._handle_action_exception(action_id, t0, e, delivered=delivered)

    async def _press_callback(
        self, button: ButtonRef, message_id: int,
    ) -> tuple[CallbackResult, str | None]:
        """Raw GetBotCallbackAnswerRequest: полный разбор ответа/исключения."""
        from telethon.tl.functions.messages import GetBotCallbackAnswerRequest

        try:
            res = await self.client(
                GetBotCallbackAnswerRequest(
                    peer=self.chat, msg_id=int(message_id), data=button.callback_data
                )
            )
            cb = CallbackResult(
                message=getattr(res, "message", None),
                alert=bool(getattr(res, "alert", False)),
                url=getattr(res, "url", None),
                cache_time=getattr(res, "cache_time", None),
                raw=clean(res),
            )
            return cb, None
        except Exception as e:  # noqa: BLE001
            cb = CallbackResult(
                exception=f"{type(e).__name__}: {e}",
                raw=clean(e),
            )
            fw = self._flood_wait_seconds(e)
            if fw is not None:
                await self.flood_gate.pause(fw + random.uniform(1, 5))
                return cb, f"floodwait:{fw}"
            return cb, f"{type(e).__name__}: {e}"

    async def download_media(self, msg: Any, media_dir: Path, index: int | None = None) -> str | None:
        from .media import download_media

        if not self.cfg.download_media:
            return None
        return await download_media(
            self.client,
            msg,
            media_dir,
            max_size_bytes=self.cfg.media_max_size_bytes,
            index=index,
            before_download=self._through_limiters,
            flood_gate=self.flood_gate,
        )
