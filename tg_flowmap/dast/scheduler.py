"""Scheduler: 1..2 задач обхода на одном Telethon-клиенте (одна сессия).

- один общий GlobalLimiter и FloodGate на аккаунт; разрешение entity
  (client.get_entity) тоже проходит через общий лимитер и гейт;
- у каждого бота своя EventRouter-очередь, PerBotLimiter, TimelineWriter
  и ActionLogger (timeline.jsonl лежит в output/<bot>/);
- в EventRouter попадают ТОЛЬКО входящие сообщения бота (out=False);
- изолированное выполнение: ошибка одного бота не останавливает остальных;
- периодический компактный вывод прогресса без спама в консоль;
- полное логирование Telethon в logs/telethon.log с ротацией.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from tg_flowmap.core.fs_utils import safe_bot_slug

from .auth import create_client, ensure_authorized
from .config import Config, load_manual_answers, normalize_bot_username
from .crawler import BotCrawler
from .crawler_helpers import run_db_shielded
from .logging_setup import setup_logging
from .navigator import EventRouter, Navigator
from .ratelimit import FloodGate, GlobalLimiter, PerBotLimiter, extract_flood_wait_seconds
from .safety import SafetyFilter
from .state import State
from .timeline_log import ActionLogger, TimelineWriter

logger = logging.getLogger(__name__)


def bot_output_dir(cfg: Config, bot: str) -> Path:
    return cfg.output_dir / safe_bot_slug(bot)


def _feed_incoming(router: EventRouter, kind: str, message: Any) -> None:
    if getattr(message, "out", False):
        return
    router.feed(kind, message)


def _make_event_handler(router: EventRouter, kind: str) -> Callable[[Any], Awaitable[None]]:
    async def handler(event: Any) -> None:
        _feed_incoming(router, kind, event.message)

    return handler


def _is_bot_entity(entity: Any) -> bool:
    return getattr(entity, "id", None) is not None and getattr(entity, "bot", None) is True


async def _resolve_entity(
    client: Any, bot: str, global_limiter: GlobalLimiter, flood_gate: FloodGate
) -> Any:
    while True:
        await flood_gate.wait_open()
        gen_before = getattr(flood_gate, "generation", 0)
        await global_limiter.acquire()
        if not getattr(flood_gate, "paused", False) and getattr(flood_gate, "generation", 0) == gen_before:
            break
    try:
        return await client.get_entity(bot)
    except Exception as e:  # noqa: BLE001
        fw = extract_flood_wait_seconds(e)
        if fw is not None:
            await flood_gate.pause(fw + random.uniform(1, 5))
        raise


def _dedupe_bots(bots: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in bots:
        bot = normalize_bot_username(raw or "")
        if not bot or bot in seen:
            continue
        seen.add(bot)
        out.append(bot)
    return out


def _collect_progress_lines(state: State, bots: list[str]) -> list[str]:
    lines = []
    for b in bots:
        screens_n = len(state.screens_all(b))
        actions_n = int(state.progress_get(b, "actions", "0"))
        frontier_n = state.frontier_active_count(b)
        metrics = state.metrics_all(b)
        starts_n = int(metrics.get("start_count", state.progress_get(b, "restarts", "0")))
        errors_n = len(state.errors_list(b))
        status = (state.bot_info(b) or {}).get("status", "running")
        lines.append(
            f"[{b}] status: {status} | screens: {screens_n} | actions: {actions_n} "
            f"| frontier: {frontier_n} | starts: {starts_n} | errors: {errors_n}"
        )
    return lines


async def _progress_monitor(state: State, bots: list[str], interval: float) -> None:
    """Периодически выводит компактную строку прогресса:
    bot | screens | actions | frontier | starts | errors"""
    while True:
        await asyncio.sleep(interval)
        lines = await run_db_shielded(_collect_progress_lines, state, bots)
        if lines:
            logger.info(" | ".join(lines))


async def _resolve_and_register_bot(
    client: Any,
    state: State,
    global_limiter: GlobalLimiter,
    flood_gate: FloodGate,
    username: str,
) -> tuple[Any | None, str | None]:
    try:
        entity = await _resolve_entity(client, username, global_limiter, flood_gate)
        if not _is_bot_entity(entity):
            msg = "target is not a Telegram bot"
            logger.error(
                "Цель %s не является ботом (id=%r, bot=%r)",
                username,
                getattr(entity, "id", None),
                getattr(entity, "bot", None),
            )
            await asyncio.to_thread(state.register_bot, username)
            await asyncio.to_thread(state.set_bot_status, username, "error", msg)
            return None, f"error: {msg}"
        existing = await asyncio.to_thread(state.bot_info, username)
        existing_chat_id = existing.get("chat_id") if existing else None
        if existing_chat_id is not None and getattr(entity, "id", None) is not None and int(existing_chat_id) != int(entity.id):
            msg = f"bot chat_id mismatch ({existing_chat_id} != {entity.id})"
            logger.error(
                "Отказ обхода %s: изменился chat_id (%s -> %s), чтобы не смешать данные разных ботов.",
                username,
                existing_chat_id,
                entity.id,
            )
            return None, f"error: {msg}"
        await asyncio.to_thread(state.register_bot, username, entity.id)
        return entity, None
    except Exception as e:  # noqa: BLE001
        logger.error("Ошибка разрешения бота %s: %s", username, e, exc_info=True)
        await asyncio.to_thread(state.register_bot, username)
        await asyncio.to_thread(state.set_bot_status, username, "error", f"resolve failed: {e}")
        return None, f"error: resolve failed: {e}"


async def _setup_bot_runner(
    client: Any,
    events: Any,
    cfg: Config,
    state: State,
    safety: SafetyFilter,
    manual_answers: dict[str, Any],
    global_limiter: GlobalLimiter,
    flood_gate: FloodGate,
    semaphore: asyncio.Semaphore,
    username: str,
    resume: bool,
    writers: list[TimelineWriter],
    crawlers: dict[str, BotCrawler],
    handlers: list[tuple[Callable[[Any], Awaitable[None]]]],
) -> tuple[asyncio.Task[str] | None, str | None]:
    """Разрешает сущность бота, настраивает обработчики и запускает task обхода."""
    bot_dir = bot_output_dir(cfg, username)
    bot_dir.mkdir(parents=True, exist_ok=True)
    (bot_dir / "media").mkdir(exist_ok=True)

    entity, err = await _resolve_and_register_bot(client, state, global_limiter, flood_gate, username)
    if err is not None:
        return None, err

    router = EventRouter()
    writer = TimelineWriter(bot_dir / "timeline.jsonl")
    writers.append(writer)
    act_logger = ActionLogger(state, writer)

    h_new = _make_event_handler(router, "new")
    h_edit = _make_event_handler(router, "edit")
    client.add_event_handler(h_new, events.NewMessage(chats=entity))
    client.add_event_handler(h_edit, events.MessageEdited(chats=entity))
    handlers.extend([(h_new,), (h_edit,)])

    navigator = Navigator(
        client,
        username,
        entity,
        router,
        cfg,
        state,
        act_logger,
        PerBotLimiter(cfg.delay_min, cfg.delay_max),
        global_limiter,
        flood_gate,
    )
    crawler = BotCrawler(
        cfg,
        state,
        act_logger,
        safety,
        navigator,
        manual_answers,
        username,
        media_dir=bot_dir / "media",
    )
    crawlers[username] = crawler

    async def _runner(c: BotCrawler = crawler, uname: str = username) -> str:
        async with semaphore:
            try:
                return await c.run(resume=resume)
            except Exception as exc:  # noqa: BLE001
                logger.error("Ошибка обходчика для %s: %s", uname, exc, exc_info=True)
                await asyncio.to_thread(state.set_bot_status, uname, "error", str(exc))
                return "error"

    return asyncio.create_task(_runner(), name=f"crawl:{username}"), None


async def _close_scan_resources(
    client: Any, handlers: list[Any], writers: list[TimelineWriter], state: State | None
) -> None:
    for (h,) in handlers:
        try:
            client.remove_event_handler(h)
        except Exception as exc:  # noqa: BLE001 — teardown must continue for remaining handlers
            logger.debug("Ошибка снятия event handler при остановке: %s", exc)
    for w in writers:
        await asyncio.to_thread(w.close)
    if state is not None:
        await asyncio.to_thread(state.close)
    try:
        await client.disconnect()
    except Exception as exc:  # noqa: BLE001 — best-effort disconnect during teardown
        logger.debug("Ошибка disconnect при остановке: %s", exc)


async def _teardown_scan(
    client: Any,
    progress_task: asyncio.Task[Any] | None,
    tasks: list[asyncio.Task[Any]],
    crawlers: dict[str, BotCrawler],
    handlers: list[Any],
    writers: list[TimelineWriter],
    state: State | None,
) -> None:
    """Корректно отменяет задачи, снимает обработчики событий и закрывает ресурсы."""
    for crawler in crawlers.values():
        crawler.stop()
    pending_tasks = [t for t in tasks if not t.done()]
    if progress_task is not None:
        progress_task.cancel()
        if not progress_task.done():
            pending_tasks.append(progress_task)
    try:
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
    finally:
        await _close_scan_resources(client, handlers, writers, state)


def _load_scan_manual_answers(cfg: Config) -> dict[str, Any]:
    if not cfg.allow_manual_answers:
        return {}
    manual_answers = load_manual_answers(cfg.root / "manual_answers.json")
    if manual_answers:
        logger.warning("Включена автоотправка ответов из manual_answers.json (значения скрыты).")
    return manual_answers


async def _collect_task_statuses(
    state: State,
    scheduled_bots: list[str],
    tasks: list[asyncio.Task[str]],
) -> dict[str, str]:
    statuses: dict[str, str] = {}
    if not tasks:
        return statuses
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for bot, res in zip(scheduled_bots, results, strict=True):
        if isinstance(res, BaseException):
            statuses[bot] = f"error: {res}"
            await asyncio.to_thread(state.set_bot_status, bot, "error", str(res))
        else:
            statuses[bot] = str(res)
    return statuses


async def run_scan(cfg: Config, bots: list[str], resume: bool = False) -> dict[str, str]:
    """Обходит список ботов. Возвращает {username: финальный статус}."""
    from telethon import events

    setup_logging(
        log_dir=cfg.root / "logs",
        max_mb=getattr(cfg, "telethon_log_max_mb", 5.0),
        backup_count=getattr(cfg, "telethon_log_backups", 3),
    )
    bots = _dedupe_bots(bots)
    if not bots:
        return {}

    client = await create_client(cfg)
    state: State | None = None
    writers: list[TimelineWriter] = []
    crawlers: dict[str, BotCrawler] = {}
    tasks: list[asyncio.Task[str]] = []
    handlers: list[tuple[Callable[[Any], Awaitable[None]]]] = []
    progress_task: asyncio.Task[None] | None = None

    try:
        if not await ensure_authorized(client):
            raise RuntimeError(
                "Не удалось авторизоваться в Telegram. Запустите ещё раз и пройдите "
                "вход (телефон → код → 2FA)."
            )
        state = State(cfg.db_path)
        global_limiter = GlobalLimiter(cfg.global_min_interval)
        flood_gate = FloodGate()
        semaphore = asyncio.Semaphore(cfg.max_parallel_bots)
        manual_answers = _load_scan_manual_answers(cfg)
        safety = SafetyFilter(cfg)

        progress_task = asyncio.create_task(
            _progress_monitor(state, bots, getattr(cfg, "progress_interval_seconds", 3.0))
        )
        scheduled_bots: list[str] = []
        statuses: dict[str, str] = {}
        for username in bots:
            task, err_status = await _setup_bot_runner(
                client, events, cfg, state, safety, manual_answers,
                global_limiter, flood_gate, semaphore, username, resume,
                writers, crawlers, handlers,
            )
            if err_status is not None or task is None:
                if err_status is not None:
                    statuses[username] = err_status
                continue
            tasks.append(task)
            scheduled_bots.append(username)
        statuses.update(await _collect_task_statuses(state, scheduled_bots, tasks))
        return statuses
    finally:
        await _teardown_scan(client, progress_task, tasks, crawlers, handlers, writers, state)
