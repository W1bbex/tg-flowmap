"""Три уровня ограничения частоты:
1. per-bot limiter — случайная задержка delay_min..delay_max между действиями бота;
2. global account limiter — минимальный интервал между ЛЮБЫМИ запросами сессии;
3. FloodGate — глобальный FloodWait-гейт: любой FloodWaitError останавливает
   ВСЕ задачи аккаунта на wait+jitter (лимиты у Telegram аккаунтовые).
"""

from __future__ import annotations

import asyncio
import math
import random
import time


def extract_flood_wait_seconds(exc: Exception) -> float | None:
    """Safely extracts a finite non-negative FloodWait delay in seconds."""
    raw = getattr(exc, "seconds", None)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return val


class PerBotLimiter:
    def __init__(self, delay_min: float, delay_max: float):
        self.delay_min = max(0.0, delay_min)
        self.delay_max = max(self.delay_min, delay_max)

    async def wait(self) -> None:
        await asyncio.sleep(random.uniform(self.delay_min, self.delay_max))


class GlobalLimiter:
    """Сериализует любые запросы аккаунта с минимальным интервалом."""

    def __init__(self, min_interval: float):
        self.min_interval = max(0.0, min_interval)
        self._lock = asyncio.Lock()
        self._next_time = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            target_time = max(now, self._next_time)
            self._next_time = target_time + self.min_interval
            wait = target_time - now

        if wait > 0:
            await asyncio.sleep(wait)


class FloodGate:
    """Глобальный гейт паузы: все задачи ждут await wait_open() перед действием."""

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._event.set()
        self._deadline = 0.0
        self._generation = 0
        self._lock = asyncio.Lock()

    @property
    def paused(self) -> bool:
        return not self._event.is_set()

    @property
    def generation(self) -> int:
        return self._generation

    async def wait_open(self) -> None:
        await self._event.wait()

    async def pause(self, seconds: float) -> None:
        if isinstance(seconds, bool):
            return
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            return
        if not math.isfinite(seconds) or seconds <= 0.0:
            return
        async with self._lock:
            deadline = time.monotonic() + seconds
            if deadline <= self._deadline:
                return  # уже стоит более длинная пауза
            self._deadline = deadline
            self._generation += 1
            self._event.clear()
        loop = asyncio.get_running_loop()
        loop.call_later(seconds + 0.05, self._check_release, deadline)

    def _check_release(self, deadline: float) -> None:
        # отпускаем только если это актуальный дедлайн (не отменён более длинным)
        if deadline >= self._deadline - 1e-9:
            now = time.monotonic()
            if now >= deadline - 0.1:
                self._event.set()
            else:
                remaining = max(0.01, self._deadline - now)
                asyncio.get_running_loop().call_later(remaining + 0.01, self._check_release, self._deadline)
