"""Восстановление навигации, replay маршрутов и обработка текстового ввода при обходе."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from .crawler_helpers import AbortScan, _outcome_event_type, mask_secret, select_nav_index
from .fingerprint import match_button_instance

if TYPE_CHECKING:
    from .crawler import BotCrawler

logger = logging.getLogger(__name__)


class RecoveryService:
    """Сервис возврата на целевой экран, replay от /start и ручного ввода."""

    def __init__(self, crawler: BotCrawler) -> None:
        self._crawler = crawler

    def _record_local_return(self, actions_saved: int = 0) -> None:
        c = self._crawler
        c.metrics.successful_local_returns += 1
        c.metrics.avoided_replays += 1
        if actions_saved > 0:
            c.metrics.estimated_actions_saved += actions_saved
        c.state.metric_incr(c.bot, "successful_local_returns", 1)
        c.state.metric_incr(c.bot, "avoided_replays", 1)

    def _select_replay_button(self, step: dict, cur_instances: list) -> object | None:
        c = self._crawler
        matched_inst, conf, _ = match_button_instance(step, cur_instances)
        if matched_inst is not None and conf >= 0.8:
            return c.executor.to_button_ref(matched_inst, c._current_msg.id)

        cur_buttons = c.state.buttons_for_screen(c.bot, c._current_screen_id)
        for cand in cur_buttons:
            if (cand.label == step.get("action") or cand.label == step.get("label")) and not cand.blocked_reason:
                m_inst, m_conf, _ = match_button_instance(cand, cur_instances)
                if m_inst is not None and m_conf >= 0.8:
                    return c.executor.to_button_ref(m_inst, c._current_msg.id)
        return None

    def _find_local_return_path(self, target_screen_id: str):
        c = self._crawler
        return c.graph.find_shortest_path(
            c._current_screen_id, target_screen_id, min_confidence=0.2
        )

    def _begin_recovery_start(self) -> None:
        c = self._crawler
        c.metrics.recovery_start_count += 1
        c.state.metric_incr(c.bot, "recovery_start_count", 1)

    async def return_to_screen(
        self, target_screen_id: str, path: list[dict], route_id: str | None = None
    ) -> bool:
        c = self._crawler
        target = await asyncio.to_thread(c.state.get_screen, c.bot, target_screen_id)
        if target is None:
            return False

        # 1) Быстрая попытка: локальный путь через граф
        if c._current_msg is not None and c._current_screen_id:
            local_path = await asyncio.to_thread(self._find_local_return_path, target_screen_id)
            if local_path is not None and 0 < len(local_path) <= c.cfg.recovery_start_cost:
                ok = await c._execute_local_path(local_path)
                if ok and c._current_screen_id == target_screen_id:
                    await asyncio.to_thread(
                        self._record_local_return, max(0, len(path) + 1 - len(local_path))
                    )
                    return True

            # 2) Попытка нажать кнопку Back с текущего экрана (эвристика возврата)
            if await self._try_back_button_return(target_screen_id, target, path):
                return True

        # 3) Полный replay: /start + путь
        await asyncio.to_thread(self._begin_recovery_start)
        return await c._replay_path(target_screen_id, path, route_id)

    def _prepare_back_button(self):
        c = self._crawler
        cur_buttons = c.state.buttons_for_screen(c.bot, c._current_screen_id)
        back_btn = c.safety.find_back_button(cur_buttons)
        if back_btn is None:
            return None, None

        cur_instances = (
            c.state.button_instances_for_message(c._current_msg_rowid)
            if c._current_msg_rowid
            else []
        ) or c.state.button_instances_for_screen(c.bot, c._current_screen_id)

        matched_inst, conf, _ = match_button_instance(back_btn, cur_instances)
        if matched_inst is None or conf < 0.8:
            logger.warning(
                f"Пропуск возврата по кнопке {back_btn.label!r}: "
                f"актуальный экземпляр не найден или низкая уверенность ({conf:.2f} < 0.8)"
            )
            return None, None

        prev_screen_id = c._current_screen_id
        btn_to_press = c.executor.to_button_ref(matched_inst, c._current_msg.id)
        if getattr(c, "safety", None) is not None:
            scr_row = c.state.get_screen(c.bot, prev_screen_id) if prev_screen_id else None
            scr_txt = (scr_row["text_norm"] or "") if scr_row else ""
            can_press, block_reason = c.safety.button_verdict(
                label=btn_to_press.label,
                button_type=btn_to_press.button_type,
                screen_text=scr_txt,
                callback_data=btn_to_press.callback_data,
                requires_password=btn_to_press.requires_password,
            )
            if not can_press:
                logger.warning(
                    f"Пропуск возврата по кнопке {btn_to_press.label!r} по live SafetyFilter: {block_reason}"
                )
                return None, None
        return back_btn, btn_to_press

    def _commit_back_button_transition(
        self, prev_screen_id: str | None, back_btn, btn_to_press, ref, outcome_kind: str
    ) -> None:
        c = self._crawler
        act_candidates = c.state.actions_for_screen(c.bot, prev_screen_id)
        matched_act = next(
            (a for a in act_candidates if a["row"] == back_btn.row and a["col"] == back_btn.col),
            None,
        )
        rec_action_id = matched_act["action_id"] if matched_act else (btn_to_press.button_fp or "act_back")
        c.graph.record_transition(prev_screen_id, rec_action_id, ref.screen_id, outcome_kind, success=True)

    async def _try_back_button_return(self, target_screen_id: str, target: dict, path: list[dict]) -> bool:
        c = self._crawler
        prev_screen_id = c._current_screen_id
        back_btn, btn_to_press = await asyncio.to_thread(self._prepare_back_button)
        if back_btn is None or btn_to_press is None:
            return False
        await c._ensure_action_budget_async()
        outcome = await c.navigator.press_button(btn_to_press, c._current_msg.id)
        await asyncio.to_thread(c._bump_action)
        if outcome.message is None:
            return False

        nav_res = await c._observe_outcome_messages(outcome, depth=target["depth_min"])
        if nav_res is None:
            return False
        nav_msg, ref, rowid = nav_res
        await asyncio.to_thread(
            self._commit_back_button_transition, prev_screen_id, back_btn, btn_to_press, ref, outcome.kind
        )
        c._set_position(ref.screen_id, nav_msg, rowid)

        if ref.fingerprint == target["fingerprint"]:
            await asyncio.to_thread(self._record_local_return, max(0, len(path) + 1 - 1))
            return True

        next_path = await asyncio.to_thread(
            c.graph.find_shortest_path, ref.screen_id, target_screen_id, min_confidence=0.2
        )
        if next_path is not None and 0 < len(next_path) <= c.cfg.recovery_start_cost:
            ok_next = await c._execute_local_path(next_path)
            if ok_next and c._current_screen_id == target_screen_id:
                await asyncio.to_thread(self._record_local_return)
                return True
        return False

    def _increment_restarts_checked(self) -> int:
        c = self._crawler
        restarts = c.state.progress_incr(c.bot, "restarts")
        if restarts > c.cfg.max_restarts_per_bot:
            raise AbortScan("max_restarts_per_bot reached")
        return restarts

    async def replay_path(
        self, target_screen_id: str, path: list[dict], route_id: str | None
    ) -> bool:
        """Возврат через /start + повтор пути с использованием актуальных button instances."""
        c = self._crawler
        await asyncio.to_thread(self._increment_restarts_checked)
        action_id = await c.logger.start_action(
            c.bot, "replay", {"target": target_screen_id, "steps": len(path)}
        )
        try:
            await c._ensure_action_budget_async()
            outcome = await c.navigator.send_start()
            await asyncio.to_thread(c._bump_action)
            if outcome.message is None:
                await c.logger.finish_action(action_id, c.bot, "error", error="нет ответа на /start")
                return False
            nav_res = await c._process_start_outcome(outcome)
            if nav_res is None:
                await c.logger.finish_action(
                    action_id, c.bot, "error", error="нет валидных сообщений на /start"
                )
                return False
            nav_msg, nav_ref, nav_rowid = nav_res
            c._set_position(nav_ref.screen_id, nav_msg, nav_rowid)
            if not path:
                ok = nav_ref.screen_id == target_screen_id
                if ok:
                    await c.logger.finish_action(action_id, c.bot, "success")
                else:
                    await c._mark_stale(route_id, action_id, "корневой экран не совпал при replay")
                return ok

            for i, step in enumerate(path):
                if c._current_screen_id == step["screen_id"]:
                    continue
                if not await self._replay_step(i, step, path, route_id, action_id):
                    return False

            await c.logger.finish_action(action_id, c.bot, "success")
            return True
        except AbortScan:
            await c.logger.finish_action(action_id, c.bot, "error", error="abort")
            raise

    def _record_replay_text_bump(self) -> None:
        c = self._crawler
        c._bump_action()
        c.metrics.text_answers_sent += 1
        c.state.metric_incr(c.bot, "text_answers_sent", 1)

    def _prepare_replay_step_button(self, step: dict):
        c = self._crawler
        cur_instances = (
            c.state.button_instances_for_message(c._current_msg_rowid)
            if c._current_msg_rowid
            else []
        ) or c.state.button_instances_for_screen(c.bot, c._current_screen_id)
        btn = self._select_replay_button(step, cur_instances)
        if btn is None:
            return None, "кнопка шага не найдена в актуальных instances сообщения"

        if getattr(c, "safety", None) is not None:
            scr_row = c.state.get_screen(c.bot, c._current_screen_id) if c._current_screen_id else None
            scr_txt = (scr_row["text_norm"] or "") if scr_row else ""
            can_press, block_reason = c.safety.button_verdict(
                label=btn.label,
                button_type=btn.button_type,
                screen_text=scr_txt,
                callback_data=btn.callback_data,
                requires_password=btn.requires_password,
            )
            if not can_press:
                return None, f"кнопка {btn.label!r} заблокирована live SafetyFilter ({block_reason})"
        return btn, None

    def _record_replay_button_bump(self, button_type: str) -> None:
        c = self._crawler
        c._bump_action()
        if button_type == "callback":
            c.metrics.callbacks_pressed += 1
            c.state.metric_incr(c.bot, "callbacks_pressed", 1)
        elif button_type == "reply":
            c.metrics.reply_buttons_pressed += 1
            c.state.metric_incr(c.bot, "reply_buttons_pressed", 1)

    async def _replay_step(
        self, index: int, step: dict, path: list[dict], route_id: str | None, action_id: str
    ) -> bool:
        c = self._crawler
        expected_screen = step["screen_id"]
        if step.get("step_type") == "text":
            await c._ensure_action_budget_async()
            await asyncio.to_thread(self._record_replay_text_bump)
            outcome = await c.navigator.send_text(step.get("text") or "", why="replay")
            if outcome.message is None:
                await c._mark_stale(route_id, action_id, f"шаг {index}: нет ответа на текст")
                return False
            nav_res = await c._observe_outcome_messages(outcome, depth=index + 1)
            if nav_res is None:
                await c._mark_stale(route_id, action_id, f"шаг {index}: нет валидного ответа на текст")
                return False
            nav_msg, ref, rowid = nav_res
            if ref.screen_id != expected_screen:
                await c._mark_stale(
                    route_id,
                    action_id,
                    f"шаг {index}: несовпадение экрана после текста ({ref.screen_id} != {expected_screen})",
                )
                return False
            c._set_position(ref.screen_id, nav_msg, rowid)
            return True

        btn, err_reason = await asyncio.to_thread(self._prepare_replay_step_button, step)
        if btn is None:
            await c._mark_stale(route_id, action_id, f"шаг {index}: {err_reason}")
            return False

        await c._ensure_action_budget_async()
        await asyncio.to_thread(self._record_replay_button_bump, btn.button_type)

        outcome = await c.navigator.press_button(btn, c._current_msg.id)
        if outcome.message is None:
            await c._mark_stale(route_id, action_id, f"шаг {index}: нет ответа на нажатие")
            return False
        nav_res = await c._observe_outcome_messages(outcome, depth=index + 1)
        if nav_res is None:
            await c._mark_stale(route_id, action_id, f"шаг {index}: нет валидного ответа на нажатие")
            return False
        nav_msg, ref, rowid = nav_res
        if ref.screen_id != expected_screen:
            await c._mark_stale(
                route_id,
                action_id,
                f"шаг {index}: несовпадение экрана ({ref.screen_id} != {expected_screen})",
            )
            return False
        c._set_position(ref.screen_id, nav_msg, rowid)
        return True

    def _mark_stale_sync(self, route_id: str | None, why: str) -> None:
        c = self._crawler
        if route_id:
            c.state.mark_route_stale(c.bot, route_id)
        c.state.errors_add(c.bot, "replay_mismatch", why)

    async def mark_stale(self, route_id: str | None, action_id: str, why: str) -> None:
        c = self._crawler
        await asyncio.to_thread(self._mark_stale_sync, route_id, why)
        await c.logger.finish_action(action_id, c.bot, "error", error=why)

    def _prepare_manual_answer(self, screen_id: str, item: dict | None):
        c = self._crawler
        row = c.state.get_screen(c.bot, screen_id)
        if not row or not row["requires_input"]:
            return None, None, None
        once_key = f"answered:{screen_id}"
        if c.state.progress_get(c.bot, once_key, "") == "1":
            return None, None, None
        text = c.state.latest_message_text(c.bot, screen_id)
        answer = c.safety.manual_answer(c.manual_answers, c.bot, text or "")
        if not answer:
            return None, None, None
        base_path = list((item or {}).get("path") or [])
        for r in c.state.routes_all(c.bot):
            if r["screen_id"] == screen_id and r.get("status") != "stale":
                base_path = list(r["path"])
                break
        return row, answer, base_path

    def _record_manual_answer_bump(self) -> None:
        c = self._crawler
        c._bump_action()
        c.metrics.text_answers_sent += 1
        c.state.metric_incr(c.bot, "text_answers_sent", 1)

    async def maybe_answer_input(self, screen_id: str, item: dict | None) -> None:
        """Экран требует ввода: один ответ из manual_answers.json (без повторов)."""
        c = self._crawler
        row, answer, base_path = await asyncio.to_thread(self._prepare_manual_answer, screen_id, item)
        if row is None or not answer:
            return
        route_id = (item or {}).get("route_id")
        once_key = f"answered:{screen_id}"
        if c._current_screen_id != screen_id or c._current_msg is None:
            ok = await c._return_to_screen(screen_id, base_path, route_id)
            if not ok or c._current_screen_id != screen_id:
                return
        from_rowid = c._current_msg_rowid
        await c._ensure_action_budget_async()
        outcome = await c.navigator.send_text(answer, why="manual_answer")
        await asyncio.to_thread(self._record_manual_answer_bump)
        if outcome.message is not None:
            await asyncio.to_thread(c.state.progress_set, c.bot, once_key, "1")
            masked = f"manual answer: {mask_secret(answer)}"
            msgs = [(_outcome_event_type(outcome.kind), outcome.message)]
            for kind, m in (getattr(outcome, "extra_messages", None) or []):
                msgs.append((_outcome_event_type(kind), m))
            nav_idx = select_nav_index([m for _et, m in msgs])
            observed = []
            for i, (et, m) in enumerate(msgs):
                is_nav = i == nav_idx
                entry = masked if is_nav else f"{masked} (+{i})"
                extra = {"step_type": "text", "text": answer} if is_nav else None
                ref, _created, rowid = await c._observe(
                    m,
                    et,
                    row["depth_min"] + 1,
                    route_id,
                    base_path,
                    entry,
                    None,
                    create_route=is_nav,
                    entry_extra=extra,
                )
                observed.append((m, ref, rowid))
            nav_msg, nav_ref, nav_rowid = observed[nav_idx]
            await asyncio.to_thread(
                c.state.add_transition,
                c.bot,
                screen_id,
                nav_ref.screen_id,
                masked,
                "manual_answer",
                outcome.kind,
                None,
                route_id,
                from_rowid,
                nav_rowid,
            )
            c._set_position(nav_ref.screen_id, nav_msg, nav_rowid)
