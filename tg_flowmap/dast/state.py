"""Composed SQLite state facade delegating across domain storage repositories."""

from __future__ import annotations

import sqlite3
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from .models import ButtonRef, CallbackResult, MessageCapture
from .storage.actions_repo import ActionsRepository
from .storage.db import Database, utcnow
from .storage.navigation_repo import NavigationRepository
from .storage.screens_repo import ScreensRepository

__all__ = ["State", "utcnow"]


class State:
    """Thread-safe SQLite repository facade composed of Screens, Actions, and Navigation stores."""

    def __init__(self, db_path: Path | str):
        self._db = Database(db_path)
        self.db_path = self._db.db_path
        self._lock = self._db.lock
        self._conn = self._db.conn
        self.screens = ScreensRepository(self._db)
        self.actions = ActionsRepository(self._db)
        self.navigation = NavigationRepository(self._db)

    def close(self) -> None:
        self._db.close()

    def _migrate(self) -> None:
        self._db._migrate()

    def _exec(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        return self._db.exec(sql, params)

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return self._db.query(sql, params)

    def _query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self._db.query_one(sql, params)

    def transaction(self) -> AbstractContextManager[sqlite3.Connection]:
        return self._db.transaction()

    # ------------------------------------------------------------------ bots & screens
    def register_bot(self, username: str, chat_id: int | None = None) -> None:
        self.screens.register_bot(username, chat_id)

    def set_bot_status(self, username: str, status: str, error: str | None = None) -> None:
        self.screens.set_bot_status(username, status, error)

    def bot_info(self, username: str) -> dict[str, Any] | None:
        return self.screens.bot_info(username)

    def list_bots(self) -> list[dict[str, Any]]:
        return self.screens.list_bots()

    def reset_bot(self, username: str) -> None:
        self.screens.reset_bot(username)

    def upsert_screen(
        self, bot: str, screen_id: str, fingerprint: str, depth: int, text_norm: str, requires_input: bool = False
    ) -> tuple[int, bool]:
        return self.screens.upsert_screen(bot, screen_id, fingerprint, depth, text_norm, requires_input)

    def get_screen_by_fp(self, bot: str, fingerprint: str) -> sqlite3.Row | None:
        return self.screens.get_screen_by_fp(bot, fingerprint)

    def get_screen(self, bot: str, screen_id: str) -> sqlite3.Row | None:
        return self.screens.get_screen(bot, screen_id)

    def set_screen_requires_input(self, bot: str, screen_id: str, value: bool = True) -> None:
        self.screens.set_screen_requires_input(bot, screen_id, value)

    def screens_all(self, bot: str) -> list[dict[str, Any]]:
        return self.screens.screens_all(bot)

    def next_message_version(self, bot: str, chat_id: int, message_id: int) -> int:
        return self.screens.next_message_version(bot, chat_id, message_id)

    def insert_message(self, cap: MessageCapture, screen_id: str | None) -> int:
        return self.screens.insert_message(cap, screen_id)

    def latest_message_text(self, bot: str, screen_id: str) -> str:
        return self.screens.latest_message_text(bot, screen_id)

    def latest_message_with_details(self, bot: str, screen_id: str) -> dict[str, Any] | None:
        return self.screens.latest_message_with_details(bot, screen_id)

    def screen_texts_map(self, bot: str) -> dict[str, str]:
        return self.screens.screen_texts_map(bot)

    def screen_premium_emojis(self, bot: str) -> dict[str, set[str]]:
        return self.screens.screen_premium_emojis(bot)

    def screen_message_versions(self, bot: str, screen_id: str) -> list[dict[str, Any]]:
        return self.screens.screen_message_versions(bot, screen_id)

    def screen_media_rows(self, bot: str, screen_id: str) -> list[dict[str, Any]]:
        return self.screens.screen_media_rows(bot, screen_id)

    def screens_with_photo_media(self, bot: str) -> set[str]:
        return self.screens.screens_with_photo_media(bot)

    def latest_messages_details_map(self, bot: str) -> dict[str, dict[str, Any]]:
        return self.screens.latest_messages_details_map(bot)

    def screen_message_counts(self, bot: str) -> dict[str, int]:
        return self.screens.screen_message_counts(bot)

    def screen_message_versions_map(self, bot: str) -> dict[str, list[dict[str, Any]]]:
        return self.screens.screen_message_versions_map(bot)

    def screen_media_rows_map(self, bot: str) -> dict[str, list[dict[str, Any]]]:
        return self.screens.screen_media_rows_map(bot)

    def upsert_emoji_document(self, document_id: str, symbol: str | None) -> None:
        self.screens.upsert_emoji_document(document_id, symbol)

    def messages_all(self, bot: str) -> list[dict[str, Any]]:
        return self.screens.messages_all(bot)

    def emoji_documents_all(self, bot: str | None = None) -> list[dict[str, Any]]:
        return self.screens.emoji_documents_all(bot)

    def emoji_occurrences_all(self, bot: str | None = None) -> list[dict[str, Any]]:
        return self.screens.emoji_occurrences_all(bot)

    # ------------------------------------------------------------------ buttons & actions
    def button_db_id(self, bot: str, screen_id: str, row: int | None, col: int | None) -> int | None:
        return self.actions.button_db_id(bot, screen_id, row, col)

    def insert_buttons(
        self, bot: str, screen_id: str, message_rowid: int, buttons: list[ButtonRef], button_fps: list[str]
    ) -> list[int]:
        return self.actions.insert_buttons(bot, screen_id, message_rowid, buttons, button_fps)

    def buttons_for_screen(self, bot: str, screen_id: str) -> list[ButtonRef]:
        return self.actions.buttons_for_screen(bot, screen_id)

    def buttons_all(self, bot: str) -> list[dict[str, Any]]:
        return self.actions.buttons_all(bot)

    def insert_button_instances(
        self, bot: str, screen_id: str, message_rowid: int, buttons: list[ButtonRef]
    ) -> list[int]:
        return self.actions.insert_button_instances(bot, screen_id, message_rowid, buttons)

    def button_instances_for_message(self, message_rowid: int) -> list[dict[str, Any]]:
        return self.actions.button_instances_for_message(message_rowid)

    def button_instances_for_screen(self, bot: str, screen_id: str) -> list[dict[str, Any]]:
        return self.actions.button_instances_for_screen(bot, screen_id)

    def actions_for_screen(self, bot: str, source_screen_id: str) -> list[dict[str, Any]]:
        return self.actions.actions_for_screen(bot, source_screen_id)

    def actions_all(self, bot: str) -> dict[str, dict[str, Any]]:
        return self.actions.actions_all(bot)

    def transitions_by_button_rowid(self, bot: str) -> dict[int, dict[str, Any]]:
        return self.actions.transitions_by_button_rowid(bot)

    def transitions_by_button_and_action_id(self, bot: str) -> dict[tuple[int, str], dict[str, Any]]:
        return self.actions.transitions_by_button_and_action_id(bot)

    def transitions_unkeyed_by_button_rowid(self, bot: str) -> dict[int, dict[str, Any]]:
        return self.actions.transitions_unkeyed_by_button_rowid(bot)

    def unexplored_actions_all(self, bot: str, include_reply: bool = True) -> dict[str, list[dict[str, Any]]]:
        return self.actions.unexplored_actions_all(bot, include_reply=include_reply)

    def mark_action_explored(self, bot: str, action_id: str) -> None:
        self.actions.mark_action_explored(bot, action_id)

    def mark_action_exhausted(self, bot: str, action_id: str, reason: str, attempts: int = 0) -> None:
        self.actions.mark_action_exhausted(bot, action_id, reason, attempts=attempts)

    def exhausted_actions_list(self, bot: str, include_reply: bool = True) -> list[dict[str, Any]]:
        return self.actions.exhausted_actions_list(bot, include_reply=include_reply)

    def unreachable_stale_actions_count(self, bot: str, include_reply: bool = True) -> int:
        return self.actions.unreachable_stale_actions_count(bot, include_reply=include_reply)

    def add_callback(self, bot: str, button_rowid: int, action_id: str, res: CallbackResult) -> int:
        return self.actions.add_callback(bot, button_rowid, action_id, res)

    def callbacks_all(self, bot: str) -> list[dict[str, Any]]:
        return self.actions.callbacks_all(bot)

    def button_explored(self, bot: str, button_rowid: int) -> bool:
        return self.actions.button_explored(bot, button_rowid)

    def add_transition(
        self,
        bot: str,
        from_screen: str,
        to_screen: str | None,
        action: str,
        action_type: str,
        result_type: str,
        button_rowid: int | None,
        route_id: str | None,
        from_message_rowid: int | None,
        to_message_rowid: int | None,
        action_id: str | None = None,
    ) -> int:
        return self.actions.add_transition(
            bot, from_screen, to_screen, action, action_type, result_type,
            button_rowid, route_id, from_message_rowid, to_message_rowid, action_id=action_id,
        )

    def transitions_all(self, bot: str) -> list[dict[str, Any]]:
        return self.actions.transitions_all(bot)

    def retarget_transitions(
        self,
        bot: str,
        from_screen: str,
        action_label: str,
        old_to_screen: str,
        new_to_screen: str,
        action_id: str | None = None,
    ) -> int:
        return self.actions.retarget_transitions(
            bot, from_screen, action_label, old_to_screen, new_to_screen, action_id=action_id
        )

    # ------------------------------------------------------------------ navigation & telemetry
    def upsert_graph_edge(self, bot: str, edge: dict[str, Any]) -> None:
        self.navigation.upsert_graph_edge(bot, edge)

    def delete_graph_edge(
        self,
        bot: str,
        source_screen_id: str,
        action_id: str,
        destination_screen_id: str,
    ) -> int:
        return self.navigation.delete_graph_edge(bot, source_screen_id, action_id, destination_screen_id)

    def graph_edges_all(self, bot: str) -> list[dict[str, Any]]:
        return self.navigation.graph_edges_all(bot)

    def metric_incr(self, bot: str, key: str, delta: int = 1) -> int:
        return self.navigation.metric_incr(bot, key, delta)

    def metric_set(self, bot: str, key: str, value: int) -> None:
        self.navigation.metric_set(bot, key, value)

    def metric_get(self, bot: str, key: str, default: int = 0) -> int:
        return self.navigation.metric_get(bot, key, default)

    def metrics_all(self, bot: str) -> dict[str, int]:
        return self.navigation.metrics_all(bot)

    def upsert_route(
        self, bot: str, route_id: str, route_fp: str, parent_route: str | None,
        screen_id: str, path: list[dict[str, Any]], depth: int,
    ) -> tuple[str, bool]:
        return self.navigation.upsert_route(bot, route_id, route_fp, parent_route, screen_id, path, depth)

    def mark_route_stale(self, bot: str, route_id: str) -> None:
        self.navigation.mark_route_stale(bot, route_id)

    def delete_route(self, bot: str, route_id: str) -> int:
        return self.navigation.delete_route(bot, route_id)

    def routes_all(self, bot: str) -> list[dict[str, Any]]:
        return self.navigation.routes_all(bot)

    def push_frontier(self, bot: str, route_id: str, screen_id: str, path: list[dict[str, Any]], depth: int) -> None:
        self.navigation.push_frontier(bot, route_id, screen_id, path, depth)

    def pop_frontier(self, bot: str) -> dict[str, Any] | None:
        return self.navigation.pop_frontier(bot)

    def requeue_frontier(self, frontier_id: int) -> None:
        self.navigation.requeue_frontier(frontier_id)

    def finish_frontier(self, frontier_id: int, status: str = "done") -> None:
        self.navigation.finish_frontier(frontier_id, status)

    def frontier_pending_count(self, bot: str) -> int:
        return self.navigation.frontier_pending_count(bot)

    def frontier_active_count(self, bot: str) -> int:
        return self.navigation.frontier_active_count(bot)

    def requeue_running_frontier(self, bot: str) -> int:
        return self.navigation.requeue_running_frontier(bot)

    def progress_get(self, bot: str, key: str, default: str = "0") -> str:
        return self.navigation.progress_get(bot, key, default)

    def progress_set(self, bot: str, key: str, value: str) -> None:
        self.navigation.progress_set(bot, key, value)

    def progress_incr(self, bot: str, key: str, by: int = 1) -> int:
        return self.navigation.progress_incr(bot, key, by)

    def timeline_create(self, action_id: str, bot: str, action: str, payload: dict[str, Any]) -> None:
        self.navigation.timeline_create(action_id, bot, action, payload)

    def timeline_update(
        self, action_id: str, status: str, duration_ms: int | None = None, error: str | None = None
    ) -> None:
        self.navigation.timeline_update(action_id, status, duration_ms, error)

    def mark_stale_pending(self, bot: str) -> int:
        return self.navigation.mark_stale_pending(bot)

    def timeline_all(self, bot: str) -> list[dict[str, Any]]:
        return self.navigation.timeline_all(bot)

    def errors_add(self, bot: str, kind: str, message: str, context: str = "") -> None:
        self.navigation.errors_add(bot, kind, message, context)

    def errors_list(self, bot: str, limit: int = 50) -> list[dict[str, Any]]:
        return self.navigation.errors_list(bot, limit)
