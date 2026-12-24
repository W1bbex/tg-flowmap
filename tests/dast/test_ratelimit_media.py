from __future__ import annotations

import asyncio
import time
from pathlib import Path

from tg_flowmap.dast.config import Config
from tg_flowmap.dast.navigator import EventRouter, Navigator
from tg_flowmap.dast.ratelimit import FloodGate, GlobalLimiter
from tg_flowmap.dast.state import State
from tg_flowmap.dast.timeline_log import ActionLogger, TimelineWriter


def test_global_limiter_reacquires_spacing_after_floodgate_reopens(tmp_path: Path):
    state = State(tmp_path / "ratelimit_burst.db")
    writer = TimelineWriter(tmp_path / "tl.jsonl")
    try:
        cfg = Config(root=tmp_path)
        logger = ActionLogger(state, writer)
        gate = FloodGate()
        global_limiter = GlobalLimiter(min_interval=0.14)

        class ZeroPerBot:
            async def wait(self):
                return None

        nav_a = Navigator(None, "@bot_a", "a", EventRouter(), cfg, state, logger, ZeroPerBot(), global_limiter, gate)
        nav_b = Navigator(None, "@bot_b", "b", EventRouter(), cfg, state, logger, ZeroPerBot(), global_limiter, gate)

        orig_acquire = global_limiter.acquire
        acquired_before_pause = asyncio.Event()
        entered_count = 0

        async def instrumented_acquire():
            nonlocal entered_count
            await orig_acquire()
            entered_count += 1
            if entered_count == 2 and not acquired_before_pause.is_set():
                acquired_before_pause.set()
                await gate.pause(0.15)

        global_limiter.acquire = instrumented_acquire

        exit_times: list[float] = []

        async def worker(nav: Navigator):
            await nav._through_limiters()
            exit_times.append(time.monotonic())

        async def scenario():
            await asyncio.gather(worker(nav_a), worker(nav_b))

        asyncio.run(scenario())
        assert len(exit_times) == 2
        gap = abs(exit_times[1] - exit_times[0])
        assert gap >= 0.09, f"Expected GlobalLimiter spacing >= 0.09s after FloodGate reopen, got {gap:.4f}s"
    finally:
        writer.close()
        state.close()


def test_navigator_download_media_uses_limiters_and_pauses_floodgate(tmp_path: Path):
    from conftest import FakeMessage

    state = State(tmp_path / "media_limit.db")
    writer = TimelineWriter(tmp_path / "tl.jsonl")
    try:
        cfg = Config(root=tmp_path, download_media=True, media_max_size_mb=1.0)
        logger = ActionLogger(state, writer)
        gate = FloodGate()
        acquire_calls = 0

        class CountingLimiter:
            async def acquire(self):
                nonlocal acquire_calls
                acquire_calls += 1

        class ZeroPerBot:
            async def wait(self):
                return None

        class FloodWaitMediaError(Exception):
            def __init__(self, seconds: int):
                super().__init__(f"FloodWait {seconds}s")
                self.seconds = seconds

        class MediaClient:
            def __init__(self):
                self.fail_next = False

            async def download_media(self, _msg, file: str):
                if self.fail_next:
                    raise FloodWaitMediaError(2)
                await asyncio.to_thread(Path(file).write_bytes, b"img-bytes")
                return file

        class Doc:
            def __init__(self, doc_id: int, size: int = 100):
                self.id = doc_id
                self.size = size
                self.mime_type = "image/png"

        class PhotoSize:
            def __init__(self, size: int | None = None, sizes: list[int] | None = None):
                if size is not None:
                    self.size = size
                if sizes is not None:
                    self.sizes = sizes

        class Photo:
            def __init__(self, photo_id: int, sizes):
                self.id = photo_id
                self.sizes = sizes

        client = MediaClient()
        nav = Navigator(client, "@media_bot", "c", EventRouter(), cfg, state, logger, ZeroPerBot(), CountingLimiter(), gate)
        media_dir = tmp_path / "media"

        async def scenario():
            # Oversized media skips both download and limiter
            big_msg = FakeMessage(1, "big", document=Doc(1, size=10_000_000))
            assert await nav.download_media(big_msg, media_dir) is None
            assert acquire_calls == 0

            # Oversized photos (PhotoSize and PhotoSizeProgressive) also skip download and limiter
            big_photo_msg = FakeMessage(11, "big_photo", photo=Photo(11, [PhotoSize(size=1024), PhotoSize(size=5_000_000)]))
            assert await nav.download_media(big_photo_msg, media_dir) is None
            assert acquire_calls == 0

            prog_photo_msg = FakeMessage(12, "prog_photo", photo=Photo(12, [PhotoSize(sizes=[100_000, 3_500_000])]))
            assert await nav.download_media(prog_photo_msg, media_dir) is None
            assert acquire_calls == 0

            # Photo within max_size_bytes downloads normally
            small_photo_msg = FakeMessage(13, "ok_photo", photo=Photo(13, [PhotoSize(size=512)]))
            saved_photo = await nav.download_media(small_photo_msg, media_dir)
            assert saved_photo is not None and await asyncio.to_thread(Path(saved_photo).exists)
            assert acquire_calls == 1

            # Uncached media acquires limiter once and downloads
            ok_msg = FakeMessage(2, "ok", document=Doc(2, size=50))
            saved = await nav.download_media(ok_msg, media_dir)
            assert saved is not None and await asyncio.to_thread(Path(saved).exists)
            assert acquire_calls == 2

            # Cached media hits disk without hitting limiter again
            cached = await nav.download_media(ok_msg, media_dir)
            assert cached == saved
            assert acquire_calls == 2

            # FloodWaitError during download triggers FloodGate pause
            client.fail_next = True
            fw_msg = FakeMessage(3, "fw", document=Doc(3, size=50))
            assert await nav.download_media(fw_msg, media_dir) is None
            assert acquire_calls == 3
            assert gate.paused is True

        asyncio.run(scenario())
    finally:
        writer.close()
        state.close()


def test_media_size_guard_skips_download(tmp_path):
    """Oversized documents are skipped without invoking client.download_media."""
    from conftest import FakeMessage

    from tg_flowmap.dast.media import download_media

    class ExplodingClient:
        async def download_media(self, *a, **k):
            raise AssertionError("oversized media must not be downloaded")

    class Doc:
        size = 10 * 1024 * 1024
        id = 1
        mime_type = "image/png"

    msg = FakeMessage(30, "cap", document=Doc())
    result = asyncio.run(download_media(ExplodingClient(), msg, tmp_path, max_size_bytes=1024))
    assert result is None


def test_media_single_download_and_web_preview_metadata(tmp_path):
    from conftest import FakeMessage

    from tg_flowmap.dast.media import download_media

    downloads = []

    class OkClient:
        async def download_media(self, msg, file=None):
            await asyncio.to_thread(Path(file).write_bytes, b"image data")
            downloads.append(file)
            return file

    class Doc:
        size = 100
        id = 42
        mime_type = "image/png"

    class Web:
        id = 999

    msg = FakeMessage(31, "caption with link", document=Doc())
    msg.web_preview = Web()

    p = asyncio.run(download_media(OkClient(), msg, tmp_path))
    assert p is not None
    assert downloads == [p]
    assert p.endswith(".png")

    class BrokenClient:
        async def download_media(self, msg, file=None):
            await asyncio.to_thread(Path(file).write_bytes, b"partial-corrupted")
            raise RuntimeError("network fail")

    msg_broken = FakeMessage(32, "broken", document=Doc())
    p_broken = asyncio.run(download_media(BrokenClient(), msg_broken, tmp_path))
    assert p_broken is None
    assert not any("msg32" in f.name for f in Path(tmp_path).iterdir())


def test_crawler_observes_single_media_download_and_stores_db(cfg, state, tmp_path):
    from conftest import FakeMessage, make_crawler

    from tg_flowmap.dast.models import PressOutcome

    download_calls = []

    class MockNav:
        async def send_start(self):
            return PressOutcome(kind="new", message=msg_start)

        async def download_media(self, msg, media_dir):
            download_calls.append(msg.id)
            target = tmp_path / f"msg{msg.id}.png"
            target.write_bytes(b"png data")
            return str(target)

    class Doc:
        size = 50
        id = 77
        mime_type = "image/png"

    class Web:
        id = 88

    msg_start = FakeMessage(40, "Menu with media", document=Doc())
    msg_start.web_preview = Web()

    crawler, _ = make_crawler(cfg, state, MockNav(), "@media_bot", tmp_path)
    status = asyncio.run(crawler.run())
    assert status == "done"
    assert download_calls == [40]

    media_rows = state._query("SELECT kind, file_path FROM media WHERE bot=? ORDER BY id", ("@media_bot",))
    assert len(media_rows) == 2
    doc_row = [r for r in media_rows if r["kind"] != "web_preview"][0]
    web_row = [r for r in media_rows if r["kind"] == "web_preview"][0]
    assert doc_row["file_path"] is not None and "msg40.png" in doc_row["file_path"]
    assert web_row["file_path"] is None


def test_media_file_name_scheme():
    from conftest import FakeMessage

    from tg_flowmap.dast.media import media_file_name

    class Doc:
        mime_type = "image/png"
        id = 12345

    msg = FakeMessage(9, "")
    name = media_file_name(msg, "photo", "12345", doc=Doc())
    assert name.startswith("msg9_photo_") and "12345" in name and name.endswith(".png")


def test_extract_flood_wait_seconds_and_media_name_sanitization():
    from types import SimpleNamespace

    from tg_flowmap.dast.media import media_file_name
    from tg_flowmap.dast.ratelimit import FloodGate, extract_flood_wait_seconds

    assert extract_flood_wait_seconds(SimpleNamespace(seconds=float("inf"))) is None
    assert extract_flood_wait_seconds(SimpleNamespace(seconds=float("nan"))) is None
    assert extract_flood_wait_seconds(SimpleNamespace(seconds=True)) is None
    assert extract_flood_wait_seconds(SimpleNamespace(seconds="bad")) is None
    assert extract_flood_wait_seconds(SimpleNamespace(seconds=-1)) is None
    assert extract_flood_wait_seconds(SimpleNamespace(seconds=12.5)) == 12.5

    async def _check_gate():
        gate = FloodGate()
        await gate.pause(0.0)
        assert gate.paused is False
        await gate.pause(float("inf"))
        assert gate.paused is False

    asyncio.run(_check_gate())

    evil_msg = SimpleNamespace(id="../../etc/passwd", photo=object(), document=None)
    safe_name = media_file_name(evil_msg, "photo", "1", index="../../x")
    assert "/" not in safe_name and "\\" not in safe_name


def test_floodgate_race_task_b_does_not_send_during_pause():
    import time

    from tg_flowmap.dast.ratelimit import FloodGate

    async def scenario():
        gate = FloodGate()
        passed_global = asyncio.Event()
        go_to_gate = asyncio.Event()
        limiter_hits = []

        async def bot_b_request():
            await asyncio.sleep(0)
            limiter_hits.append(time.monotonic())
            passed_global.set()
            await go_to_gate.wait()
            await gate.wait_open()
            return time.monotonic()

        task_b = asyncio.create_task(bot_b_request())
        await passed_global.wait()
        await gate.pause(0.2)
        paused_at = time.monotonic()
        go_to_gate.set()
        sent_at = await task_b
        return sent_at, paused_at, limiter_hits

    sent_at, paused_at, limiter_hits = asyncio.run(scenario())
    assert limiter_hits
    assert sent_at >= paused_at + 0.15


def test_get_entity_goes_through_limiter_and_gate():
    import time

    from tg_flowmap.dast import scheduler
    from tg_flowmap.dast.ratelimit import FloodGate

    calls = []

    class FakeClient:
        async def get_entity(self, bot):
            calls.append(("get_entity", bot))
            return type("E", (), {"id": 123})()

    async def scenario():
        gate = FloodGate()
        await gate.pause(0.15)
        limiter_acquired = []

        class L:
            async def acquire(self):
                limiter_acquired.append(1)

        t0 = time.monotonic()
        ent = await scheduler._resolve_entity(FakeClient(), "@ratelimit_bot", L(), gate)
        return ent, time.monotonic() - t0, limiter_acquired, calls

    ent, dt, limiter_acquired, calls = asyncio.run(scenario())
    assert ent.id == 123
    assert limiter_acquired
    assert dt >= 0.12
    assert calls == [("get_entity", "@ratelimit_bot")]


def test_global_limiter_ticket_leaky_bucket():
    """Verifies that GlobalLimiter calculates intervals without holding lock during sleep."""
    from tg_flowmap.dast.ratelimit import GlobalLimiter

    limiter = GlobalLimiter(min_interval=0.05)

    async def _worker():
        t0 = asyncio.get_event_loop().time()
        await limiter.acquire()
        t1 = asyncio.get_event_loop().time()
        return t1 - t0

    async def _main():
        return await asyncio.gather(_worker(), _worker(), _worker())

    delays = asyncio.run(_main())
    assert len(delays) == 3
    assert delays[0] < 0.04
    assert delays[1] >= 0.04
