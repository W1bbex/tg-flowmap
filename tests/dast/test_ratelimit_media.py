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
                Path(file).write_bytes(b"img-bytes")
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
            assert saved_photo is not None and Path(saved_photo).exists()
            assert acquire_calls == 1

            # Uncached media acquires limiter once and downloads
            ok_msg = FakeMessage(2, "ok", document=Doc(2, size=50))
            saved = await nav.download_media(ok_msg, media_dir)
            assert saved is not None and Path(saved).exists()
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
