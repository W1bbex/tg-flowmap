from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from telethon.tl.functions.messages import GetBotCallbackAnswerRequest

from tg_flowmap.dast.config import Config
from tg_flowmap.dast.models import ButtonRef
from tg_flowmap.dast.navigator import EventRouter, Navigator
from tg_flowmap.dast.ratelimit import FloodGate, GlobalLimiter, PerBotLimiter
from tg_flowmap.dast.timeline_log import ActionLogger, TimelineWriter


def _make_navigator(tmp_path, client, *, cfg_overrides=None):
    cfg = Config(
        root=tmp_path,
        delay_min=0.0,
        delay_max=0.0,
        global_min_interval=0.0,
        wait_response_timeout=0.05,
        wait_stabilization=0.02,
        start_cooldown=0.0,
        **(cfg_overrides or {}),
    )
    from tg_flowmap.dast.state import State

    state = State(tmp_path / "nav.db")
    state.register_bot("@nav_bot", 1)
    writer = TimelineWriter(tmp_path / "nav.jsonl")
    action_logger = ActionLogger(state, writer)
    router = EventRouter()
    gate = FloodGate()
    nav = Navigator(
        client=client,
        bot="@nav_bot",
        chat="chat_peer",
        router=router,
        cfg=cfg,
        state=state,
        logger=action_logger,
        per_bot_limiter=PerBotLimiter(0.0, 0.0),
        global_limiter=GlobalLimiter(0.0),
        flood_gate=gate,
    )
    return nav, router, gate, state, writer


def test_event_router_drain_and_wait_result_timeout_and_extras():
    async def scenario():
        router = EventRouter()
        router.feed("new", "stale_1")
        router.feed("edit", "stale_2")
        router.drain()
        assert router._queue.empty()

        # Timeout immediately when timeout <= 0 or no event arrives
        primary_empty, extras_empty = await router.wait_result(0.0, 0.01)
        assert primary_empty is None
        assert extras_empty == []

        router.feed("new", "msg_1")
        router.feed("edit", "msg_2")
        primary, extras = await router.wait_result(0.1, 0.02)
        assert primary == ("new", "msg_1")
        assert extras == [("edit", "msg_2")]

    asyncio.run(scenario())


def test_navigator_send_start_respects_cooldown_and_tracks_delivery(tmp_path, monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    class StartClient:
        def __init__(self, router: EventRouter):
            self.router = router
            self.sent: list[str] = []

        async def send_message(self, _chat, text: str) -> None:
            self.sent.append(text)
            self.router.feed("new", SimpleNamespace(id=len(self.sent), message="Welcome"))

    client = StartClient(EventRouter())
    nav, router, _gate, state, writer = _make_navigator(tmp_path, client)
    client.router = router
    nav.cfg.start_cooldown = 10.0

    async def scenario():
        first = await nav.send_start()
        assert first.kind == "new"
        assert first.delivered is True
        assert [s for s in sleeps if s >= 1.0] == []

        second = await nav.send_start()
        assert second.kind == "new"
        cooldown_sleeps = [s for s in sleeps if s >= 1.0]
        assert len(cooldown_sleeps) == 1
        assert cooldown_sleeps[0] > 0
        assert client.sent == ["/start", "/start"]

    try:
        asyncio.run(scenario())
    finally:
        writer.close()
        state.close()


def test_navigator_send_message_handles_floodwait_bad_seconds_and_cancellation(tmp_path, monkeypatch):
    monkeypatch.setattr("random.uniform", lambda _a, _b: 1.0)

    class FloodWaitErr(Exception):
        def __init__(self, seconds):
            super().__init__(f"flood {seconds}")
            self.seconds = seconds

    class FlakyClient:
        def __init__(self):
            self.mode = "flood"

        async def send_message(self, _chat, _text: str) -> None:
            if self.mode == "flood":
                raise FloodWaitErr(3)
            if self.mode == "bad_seconds":
                raise FloodWaitErr("not_an_int")
            raise asyncio.CancelledError()

    client = FlakyClient()
    nav, _router, gate, state, writer = _make_navigator(tmp_path, client)

    async def scenario():
        out_fw = await nav.send_text("hello")
        assert out_fw.kind == "error"
        assert out_fw.delivered is False
        assert gate.paused is True

        fresh_gate = FloodGate()
        nav.flood_gate = fresh_gate
        client.mode = "bad_seconds"
        out_bad = await nav.send_text("hello")
        assert out_bad.kind == "error"
        assert fresh_gate.paused is False

        client.mode = "cancel"
        with pytest.raises(asyncio.CancelledError):
            await nav.send_text("hello")
        rows = state.timeline_all("@nav_bot")
        assert any(r["action"] == "text:manual_answer" and r["status"] == "interrupted" for r in rows)

    try:
        asyncio.run(scenario())
    finally:
        writer.close()
        state.close()


def test_navigator_press_button_covers_blocked_callback_reply_unsupported_and_errors(tmp_path, monkeypatch):
    monkeypatch.setattr("random.uniform", lambda _a, _b: 1.0)

    class CallbackFloodErr(Exception):
        def __init__(self, seconds: int):
            super().__init__(f"cb flood {seconds}s")
            self.seconds = seconds

    class NavClient:
        def __init__(self, router: EventRouter):
            self.router = router
            self.cb_mode = "ok_with_msg"
            self.sent_texts: list[str] = []
            self.requests: list[object] = []

        async def __call__(self, req):
            self.requests.append(req)
            if self.cb_mode == "ok_with_msg":
                self.router.feed("edit", SimpleNamespace(id=42, message="Updated"))
                return SimpleNamespace(message="Done", alert=False, url=None, cache_time=0)
            if self.cb_mode == "answer_only":
                return SimpleNamespace(message="Toast", alert=True, url=None, cache_time=5)
            if self.cb_mode == "cb_flood":
                raise CallbackFloodErr(4)
            raise RuntimeError("cb rpc failure")

        async def send_message(self, _chat, text: str) -> None:
            self.sent_texts.append(text)
            if text == "CancelTrigger":
                raise asyncio.CancelledError()
            if text == "CrashTrigger":
                raise RuntimeError("send crash")
            self.router.feed("new", SimpleNamespace(id=50, message=f"Reply:{text}"))

    client = NavClient(EventRouter())
    nav, router, gate, state, writer = _make_navigator(tmp_path, client)
    client.router = router

    async def scenario():
        # 1. Blocked and password buttons never hit client
        blocked = ButtonRef(0, 0, "Buy", "callback", blocked_reason="checkout_screen")
        out_blk = await nav.press_button(blocked, 10)
        assert out_blk.kind == "error" and out_blk.error == "blocked:checkout_screen"

        pw_btn = ButtonRef(0, 1, "Pass", "callback", requires_password=True)
        out_pw = await nav.press_button(pw_btn, 10)
        assert out_pw.kind == "error" and out_pw.error == "requires_password"

        # 2. Inline callback updating message
        cb_btn = ButtonRef(0, 2, "Open", "callback", callback_data=b"open:1")
        out_cb = await nav.press_button(cb_btn, 10)
        assert out_cb.kind == "edit"
        assert isinstance(client.requests[-1], GetBotCallbackAnswerRequest)
        assert out_cb.callback is not None and out_cb.callback.message == "Done"

        # 3. Inline callback answer_only
        client.cb_mode = "answer_only"
        out_ans = await nav.press_button(cb_btn, 10)
        assert out_ans.kind == "answer_only"
        assert out_ans.callback is not None and out_ans.callback.alert is True

        # 4. Inline callback FloodWait + generic callback exception
        client.cb_mode = "cb_flood"
        out_fw = await nav.press_button(cb_btn, 10)
        assert out_fw.kind == "error"
        assert out_fw.error == "floodwait:4"
        assert gate.paused is True

        nav.flood_gate = FloodGate()
        client.cb_mode = "cb_err"
        out_err = await nav.press_button(cb_btn, 10)
        assert out_err.kind == "error"
        assert "RuntimeError: cb rpc failure" in (out_err.error or "")

        # 5. Reply button enabled vs disabled / unsupported
        reply_btn = ButtonRef(1, 0, "Catalog", "reply")
        out_reply = await nav.press_button(reply_btn, 10)
        assert out_reply.kind == "new"
        assert client.sent_texts == ["Catalog"]

        nav.cfg.press_reply_keyboard = False
        out_unsup = await nav.press_button(reply_btn, 10)
        assert out_unsup.kind == "error"
        assert "unsupported button type: reply" in (out_unsup.error or "")

        # 6. CancelledError and unexpected exception during press_button
        nav.cfg.press_reply_keyboard = True
        with pytest.raises(asyncio.CancelledError):
            await nav.press_button(ButtonRef(1, 1, "CancelTrigger", "reply"), 10)

        out_crash = await nav.press_button(ButtonRef(1, 2, "CrashTrigger", "reply"), 10)
        assert out_crash.kind == "error" and "send crash" in (out_crash.error or "")

        # 7. download_media returns None when disabled in config
        nav.cfg.download_media = False
        assert await nav.download_media(SimpleNamespace(id=1), tmp_path / "media") is None

    try:
        asyncio.run(scenario())
    finally:
        writer.close()
        state.close()


def _make_navigator_with_blocked_button(cfg, state, tmp_path):
    from tg_flowmap.dast.navigator import Navigator
    from tg_flowmap.dast.ratelimit import FloodGate
    from tg_flowmap.dast.timeline_log import ActionLogger, TimelineWriter

    writer = TimelineWriter(tmp_path / "nav_guard.jsonl")
    logger = ActionLogger(state, writer)

    class PerBot:
        async def wait(self):
            return None

    class Glob:
        async def acquire(self):
            return None

    class Router(EventRouter):
        async def wait_result(self, timeout, stabilization):
            return None, []

    class Client:
        async def send_message(self, *a, **k):
            raise AssertionError("blocked button must not be pressed")

    nav = Navigator(Client(), "@fake_bot", "chat", Router(), cfg, state, logger, PerBot(), Glob(), FloodGate())
    return nav, writer


def test_navigator_refuses_blocked_button(cfg, state, tmp_path):
    blocked = ButtonRef(
        row=0, col=0, label="Buy", button_type="callback", callback_data=b"buy", blocked_reason="danger_word:buy"
    )

    async def scenario():
        nav, writer = _make_navigator_with_blocked_button(cfg, state, tmp_path)
        outcome = await nav.press_button(blocked, 1)
        writer.close()
        return outcome

    outcome = asyncio.run(scenario())
    assert outcome.kind == "error"
    assert "blocked" in (outcome.error or "")


def test_navigator_refuses_requires_password_button(cfg, state, tmp_path):
    btn = ButtonRef(row=0, col=0, label="Confirm", button_type="callback", callback_data=b"x", requires_password=True)

    async def scenario():
        nav, writer = _make_navigator_with_blocked_button(cfg, state, tmp_path)
        outcome = await nav.press_button(btn, 1)
        writer.close()
        return outcome

    outcome = asyncio.run(scenario())
    assert outcome.kind == "error"
    assert "requires_password" in (outcome.error or "")


def test_event_router_wait_result_multiple_extras_contract():
    """EventRouter.wait_result() returns extras as `(kind, msg)` tuples."""
    from conftest import FakeMessage

    async def scenario():
        router = EventRouter()
        m1 = FakeMessage(101, "Primary", out=False)
        m2 = FakeMessage(102, "Extra 1", out=False)
        m3 = FakeMessage(103, "Extra 2 edited", out=False)

        router.feed("new", m1)
        router.feed("new", m2)
        router.feed("edit", m3)

        return await router.wait_result(timeout=1.0, stabilization=0.05)

    primary, extras = asyncio.run(scenario())
    assert primary is not None
    assert primary[0] == "new" and primary[1].id == 101
    assert len(extras) == 2
    assert extras[0][0] == "new" and extras[0][1].id == 102
    assert extras[1][0] == "edit" and extras[1][1].id == 103
    for item in extras:
        assert isinstance(item, tuple)
        assert len(item) == 2
        assert isinstance(item[0], str)
        assert hasattr(item[1], "id")


def test_press_button_skips_wait_result_on_floodwait_and_rpc_error_but_waits_on_callback_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr("random.uniform", lambda _a, _b: 1.0)

    class FloodWaitError(Exception):
        def __init__(self, seconds: int):
            super().__init__(f"flood {seconds}s")
            self.seconds = seconds

    class BotResponseTimeoutError(Exception):
        pass

    class CallbackClient:
        def __init__(self, router: EventRouter):
            self.router = router
            self.mode = "flood"

        async def __call__(self, _req):
            if self.mode == "flood":
                raise FloodWaitError(3)
            if self.mode == "rpc_err":
                raise RuntimeError("MESSAGE_ID_INVALID")
            self.router.feed("edit", SimpleNamespace(id=77, message="Updated without callback answer"))
            raise BotResponseTimeoutError("Bot did not answer callback in time")

    client = CallbackClient(EventRouter())
    nav, router, _gate, state, writer = _make_navigator(tmp_path, client)
    client.router = router

    wait_calls = 0
    orig_wait = router.wait_result

    async def counting_wait_result(timeout: float, stabilization: float):
        nonlocal wait_calls
        wait_calls += 1
        return await orig_wait(timeout, stabilization)

    router.wait_result = counting_wait_result  # type: ignore[method-assign]
    cb_btn = ButtonRef(0, 0, "Open", "callback", callback_data=b"open")

    async def scenario():
        out_fw = await nav.press_button(cb_btn, 10)
        assert out_fw.kind == "error"
        assert out_fw.error == "floodwait:3"
        assert wait_calls == 0

        nav.flood_gate = FloodGate()
        client.mode = "rpc_err"
        out_rpc = await nav.press_button(cb_btn, 10)
        assert out_rpc.kind == "error"
        assert "RuntimeError: MESSAGE_ID_INVALID" in (out_rpc.error or "")
        assert wait_calls == 0

        client.mode = "cb_timeout"
        out_to = await nav.press_button(cb_btn, 10)
        assert wait_calls == 1
        assert out_to.kind == "edit"

    try:
        asyncio.run(scenario())
    finally:
        writer.close()
        state.close()


def test_event_router_adaptive_stabilization_fast_exit_vs_loading_stub():
    import time

    from conftest import FakeMessage, inline_markup

    async def scenario():
        router = EventRouter()

        # 1. Ready interactive message (buttons + non-loading text) exits early (~0.15-0.25s instead of 0.8s)
        ready_msg = FakeMessage(1, "Главное меню", reply_markup=inline_markup([[("Каталог", b"cat")]]))
        router.feed("new", ready_msg)
        t0 = time.monotonic()
        primary, extras = await router.wait_result(2.0, 0.8, adaptive=True)
        elapsed_ready = time.monotonic() - t0
        assert primary == ("new", ready_msg)
        assert extras == []
        assert elapsed_ready < 0.45

        # 2. Loading placeholder holds full stabilization window and captures delayed menu
        loading_msg = FakeMessage(2, "⏳ Загрузка каталога...", reply_markup=inline_markup([[("Отмена", b"c")]]))
        actual_menu = FakeMessage(3, "Каталог", reply_markup=inline_markup([[("Товар", b"p1")]]))
        router.feed("new", loading_msg)

        async def push_delayed():
            await asyncio.sleep(0.28)
            router.feed("new", actual_menu)

        feeder = asyncio.create_task(push_delayed())
        primary2, extras2 = await router.wait_result(2.0, 0.5, adaptive=True)
        await feeder
        assert primary2 == ("new", loading_msg)
        assert extras2 == [("new", actual_menu)]

        # 3. Buttonless text holds full stabilization window too
        bare_msg = FakeMessage(4, "Готово", reply_markup=None)
        followup = FakeMessage(5, "Выберите раздел:", reply_markup=inline_markup([[("Ок", b"ok")]]))
        router.feed("new", bare_msg)

        async def push_bare_followup():
            await asyncio.sleep(0.28)
            router.feed("new", followup)

        feeder_real = asyncio.create_task(push_bare_followup())
        primary3, extras3 = await router.wait_result(2.0, 0.5, adaptive=True)
        await feeder_real
        assert primary3 == ("new", bare_msg)
        assert extras3 == [("new", followup)]

    asyncio.run(scenario())
