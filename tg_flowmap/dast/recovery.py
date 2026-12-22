"""Восстановление навигации, replay маршрутов и обработка текстового ввода при обходе."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from .crawler_context import CrawlerContext
from .crawler_helpers import AbortScan
from .fingerprint import entry_context_of, match_button_instance
from .live_safety import check_live_button_safety
from .manual_input import ManualInputService
from .models import ButtonRef, ScreenRef
from .navigation_graph import EdgeInfo
from .observer import ScreenObserver

logger = logging.getLogger(__name__)


class RecoveryService:
    """Сервис возврата на целевой экран, replay от /start и ручного ввода."""

    def __init__(
        self,
        context: CrawlerContext,
        observer: ScreenObserver,
        execute_local_path: Callable[[list[Any]], Awaitable[bool]] | None = None,
        manual_input: ManualInputService | None = None,
    ) -> None:
        self.ctx = context
        self._observer = observer
        self._execute_local_path = execute_local_path
        self.manual_input = manual_input or ManualInputService(
            context,
            observer,
            self._call_return_to_screen,
        )

    async def _call_return_to_screen(
        self, screen_id: str, path: list[dict[str, Any]], route_id: str | None
    ) -> bool:
        # Late lookup preserves instance overrides/mocks on `return_to_screen`.
        return await self.return_to_screen(screen_id, path, route_id)

    def set_local_path_executor(
        self, execute_local_path: Callable[[list[Any]], Awaitable[bool]]
    ) -> None:
        """Attaches the local graph path executor after dependent services are initialized."""
        self._execute_local_path = execute_local_path

    def _record_local_return(self, actions_saved: int = 0) -> None:
        ctx = self.ctx
        ctx.metrics.successful_local_returns += 1
        ctx.metrics.avoided_replays += 1
        if actions_saved > 0:
            ctx.metrics.estimated_actions_saved += actions_saved
        ctx.state.metric_incr(ctx.bot, "successful_local_returns", 1)
        ctx.state.metric_incr(ctx.bot, "avoided_replays", 1)

    def _select_replay_button(self, step: dict[str, Any], cur_instances: list[dict[str, Any]]) -> Any | None:
        ctx = self.ctx
        if ctx.current_msg is None:
            return None
        matched_inst, conf, _ = match_button_instance(step, cur_instances)
        if matched_inst is not None and conf >= 0.8:
            return ctx.executor.to_button_ref(matched_inst, ctx.current_msg.id)

        cur_sid = ctx.current_screen_id
        if cur_sid is None:
            return None
        cur_buttons = ctx.state.buttons_for_screen(ctx.bot, cur_sid)
        for cand in cur_buttons:
            if (cand.label == step.get("action") or cand.label == step.get("label")) and not cand.blocked_reason:
                m_inst, m_conf, _ = match_button_instance(cand, cur_instances)
                if m_inst is not None and m_conf >= 0.8:
                    return ctx.executor.to_button_ref(m_inst, ctx.current_msg.id)
        return None

    def _find_local_return_path(self, target_screen_id: str) -> list[EdgeInfo] | None:
        ctx = self.ctx
        if ctx.current_screen_id is None:
            return None
        return ctx.graph.find_shortest_path(
            ctx.current_screen_id,
            target_screen_id,
            min_confidence=getattr(ctx.cfg, "edge_confidence_threshold", 0.6),
        )

    def _record_recovery_start_bump(self) -> None:
        ctx = self.ctx
        ctx.metrics.recovery_start_count += 1
        ctx.state.metric_incr(ctx.bot, "recovery_start_count", 1)
        ctx.bump_action()

    async def return_to_screen(
        self,
        target_screen_id: str,
        path: list[dict[str, Any]],
        route_id: str | None = None,
        *,
        force_replay: bool = False,
    ) -> bool:
        ctx = self.ctx
        target = await asyncio.to_thread(ctx.state.get_screen, ctx.bot, target_screen_id)
        if target is None:
            return False

        # 1) Быстрая попытка: локальный путь через граф (если не требуется точный контекст маршрута)
        if not force_replay and ctx.current_msg is not None and ctx.current_screen_id:
            local_path = await asyncio.to_thread(self._find_local_return_path, target_screen_id)
            if (
                self._execute_local_path is not None
                and local_path is not None
                and 0 < len(local_path) <= ctx.cfg.recovery_start_cost
            ):
                ok = await self._execute_local_path(local_path)
                if ok and ctx.current_screen_id == target_screen_id:
                    await asyncio.to_thread(
                        self._record_local_return, max(0, len(path) + 1 - len(local_path))
                    )
                    return True

            # 2) Попытка нажать кнопку Back с текущего экрана (эвристика возврата)
            if await self._try_back_button_return(target_screen_id, target, path):
                return True

        # 3) Полный replay: /start + путь
        return await self.replay_path(target_screen_id, path, route_id)

    def _prepare_back_button(self) -> tuple[ButtonRef | None, ButtonRef | None]:
        ctx = self.ctx
        if ctx.current_screen_id is None:
            return None, None
        cur_buttons = ctx.state.buttons_for_screen(ctx.bot, ctx.current_screen_id)
        back_btn = ctx.safety.find_back_button(cur_buttons)
        if back_btn is None:
            return None, None

        cur_instances = (
            ctx.state.button_instances_for_message(ctx.current_msg_rowid)
            if ctx.current_msg_rowid
            else []
        ) or (ctx.state.button_instances_for_screen(ctx.bot, ctx.current_screen_id) if ctx.current_screen_id else [])

        matched_inst, conf, _ = match_button_instance(back_btn, cur_instances)
        if matched_inst is None or conf < 0.8:
            logger.warning(
                f"Пропуск возврата по кнопке {back_btn.label!r}: "
                f"актуальный экземпляр не найден или низкая уверенность ({conf:.2f} < 0.8)"
            )
            return None, None

        prev_screen_id = ctx.current_screen_id
        btn_to_press = ctx.executor.to_button_ref(matched_inst, ctx.current_msg.id)
        can_press, block_reason = check_live_button_safety(
            ctx.safety,
            label=btn_to_press.label,
            button_type=btn_to_press.button_type,
            callback_data=btn_to_press.callback_data,
            requires_password=btn_to_press.requires_password,
            current_msg=ctx.current_msg,
            state=ctx.state,
            bot=ctx.bot,
            screen_id=prev_screen_id,
        )
        if not can_press:
            logger.warning(
                f"Пропуск возврата по кнопке {btn_to_press.label!r} по live SafetyFilter: {block_reason}"
            )
            return None, None
        return back_btn, btn_to_press

    def _commit_back_button_transition(
        self,
        prev_screen_id: str | None,
        prev_msg_rowid: int | None,
        back_btn: ButtonRef,
        btn_to_press: ButtonRef,
        ref: ScreenRef,
        to_rowid: int | None,
        outcome: Any,
        target_screen_id: str,
        target_fp: str,
    ) -> None:
        ctx = self.ctx
        if prev_screen_id is None:
            return
        act_candidates = ctx.state.actions_for_screen(ctx.bot, prev_screen_id)
        matched_act = next(
            (a for a in act_candidates if a["row"] == back_btn.row and a["col"] == back_btn.col),
            None,
        )
        rec_action_id = matched_act["action_id"] if matched_act else (btn_to_press.button_fp or "act_back")
        edge = ctx.graph.record_transition(
            prev_screen_id, rec_action_id, ref.screen_id, outcome.kind, success=True
        )
        confirmed = (
            outcome.kind in ("edit", "new")
            and ref.screen_id == target_screen_id
            and ref.fingerprint == target_fp
            and edge.is_stable
        )
        if confirmed:
            b_db_id = ctx.state.button_db_id(ctx.bot, prev_screen_id, back_btn.row, back_btn.col)
            press_action_id = str(getattr(outcome, "action_id", None) or "")
            ctx.state.add_transition(
                ctx.bot,
                prev_screen_id,
                ref.screen_id,
                back_btn.label,
                back_btn.button_type,
                outcome.kind,
                b_db_id,
                None,
                prev_msg_rowid,
                to_rowid,
                action_id=press_action_id or None,
            )
            if outcome.callback is not None and b_db_id is not None:
                ctx.state.add_callback(ctx.bot, b_db_id, press_action_id, outcome.callback)
            ctx.state.mark_action_explored(ctx.bot, rec_action_id)

    async def _try_back_button_return(self, target_screen_id: str, target: Any, path: list[dict[str, Any]]) -> bool:
        ctx = self.ctx
        prev_screen_id = ctx.current_screen_id
        prev_msg_rowid = ctx.current_msg_rowid
        back_btn, btn_to_press = await asyncio.to_thread(self._prepare_back_button)
        if back_btn is None or btn_to_press is None:
            return False
        back_ctx = entry_context_of(prev_screen_id, back_btn.button_fp, back_btn.label)
        await ctx.ensure_action_budget_async()
        outcome = await ctx.navigator.press_button(btn_to_press, ctx.current_msg.id)
        await asyncio.to_thread(
            ctx.record_button_press, btn_to_press.button_type, outcome, "local_nav"
        )
        if outcome.message is None:
            return False

        nav_res = await self._observer.observe_outcome_messages(
            outcome, depth=target["depth_min"], context_key=back_ctx
        )
        if nav_res is None:
            return False
        nav_msg, ref, rowid = nav_res
        await asyncio.to_thread(
            self._commit_back_button_transition,
            prev_screen_id,
            prev_msg_rowid,
            back_btn,
            btn_to_press,
            ref,
            rowid,
            outcome,
            target_screen_id,
            target["fingerprint"],
        )
        ctx.set_position(ref.screen_id, nav_msg, rowid)

        if ref.fingerprint == target["fingerprint"]:
            await asyncio.to_thread(self._record_local_return, max(0, len(path) + 1 - 1))
            return True

        next_path = await asyncio.to_thread(
            ctx.graph.find_shortest_path,
            ref.screen_id,
            target_screen_id,
            min_confidence=getattr(ctx.cfg, "edge_confidence_threshold", 0.6),
        )
        if (
            self._execute_local_path is not None
            and next_path is not None
            and 0 < len(next_path) <= ctx.cfg.recovery_start_cost
        ):
            ok_next = await self._execute_local_path(next_path)
            if ok_next and ctx.current_screen_id == target_screen_id:
                await asyncio.to_thread(self._record_local_return)
                return True
        return False

    def _increment_restarts_checked(self) -> int:
        ctx = self.ctx
        restarts = ctx.state.progress_incr(ctx.bot, "restarts")
        if restarts > ctx.cfg.max_restarts_per_bot:
            raise AbortScan("max_restarts_per_bot reached")
        return restarts

    async def _restart_for_replay(self, action_id: str) -> tuple[object, ScreenRef, int] | None:
        ctx = self.ctx
        await ctx.ensure_action_budget_async()
        outcome = await ctx.navigator.send_start()
        await asyncio.to_thread(self._record_recovery_start_bump)
        if outcome.message is None:
            await ctx.logger.finish_action(action_id, ctx.bot, "error", error="нет ответа на /start")
            return None
        nav_res = await self._observer.process_start_outcome(outcome)
        if nav_res is None:
            await ctx.logger.finish_action(
                action_id, ctx.bot, "error", error="нет валидных сообщений на /start"
            )
            return None
        return nav_res

    async def _verify_replay_result(
        self, target_screen_id: str, path: list[dict[str, Any]], route_id: str | None, action_id: str
    ) -> bool:
        ctx = self.ctx
        if not path:
            ok = ctx.current_screen_id == target_screen_id
            if ok:
                await ctx.logger.finish_action(action_id, ctx.bot, "success")
            else:
                await self.mark_stale(route_id, action_id, "корневой экран не совпал при replay")
            return ok

        for i, step in enumerate(path):
            if ctx.current_screen_id == step["screen_id"]:
                continue
            if not await self._replay_step(i, step, path, route_id, action_id):
                return False

        if ctx.current_screen_id != target_screen_id:
            await self.mark_stale(
                route_id,
                action_id,
                f"итоговый экран после replay не совпал ({ctx.current_screen_id} != {target_screen_id})",
            )
            return False

        if route_id:
            ctx.current_route_id = route_id
        await ctx.logger.finish_action(action_id, ctx.bot, "success")
        return True

    async def _finish_interrupted_replay(self, action_id: str, exc: BaseException) -> None:
        if isinstance(exc, AbortScan):
            await self.ctx.logger.finish_action(action_id, self.ctx.bot, "error", error="abort")
        elif isinstance(exc, asyncio.CancelledError):
            await self.ctx.logger.finish_action(action_id, self.ctx.bot, "interrupted", error="cancelled")
        else:
            await self.ctx.logger.finish_action(
                action_id, self.ctx.bot, "error", error=f"{type(exc).__name__}: {exc}"
            )

    async def replay_path(
        self, target_screen_id: str, path: list[dict[str, Any]], route_id: str | None
    ) -> bool:
        """Возврат через /start + повтор пути с использованием актуальных button instances."""
        ctx = self.ctx
        if any(step.get("step_type") == "text" for step in path):
            # Manual input is never automatically replayed, including legacy paths.
            return False
        await asyncio.to_thread(self._increment_restarts_checked)
        action_id = await ctx.logger.start_action(
            ctx.bot, "replay", {"target": target_screen_id, "steps": len(path)}
        )
        finished = False
        try:
            nav_res = await self._restart_for_replay(action_id)
            if nav_res is None:
                finished = True
                return False
            nav_msg, nav_ref, nav_rowid = nav_res
            ctx.set_position(nav_ref.screen_id, nav_msg, nav_rowid)
            ok = await self._verify_replay_result(target_screen_id, path, route_id, action_id)
            finished = True
            return ok
        except (AbortScan, asyncio.CancelledError, Exception) as exc:
            if not finished:
                await self._finish_interrupted_replay(action_id, exc)
            raise

    def _prepare_replay_step_button(self, step: dict[str, Any]) -> tuple[Any | None, str | None]:
        ctx = self.ctx
        cur_instances = (
            ctx.state.button_instances_for_message(ctx.current_msg_rowid)
            if ctx.current_msg_rowid
            else []
        ) or (ctx.state.button_instances_for_screen(ctx.bot, ctx.current_screen_id) if ctx.current_screen_id else [])
        btn = self._select_replay_button(step, cur_instances)
        if btn is None:
            return None, "кнопка шага не найдена в актуальных instances сообщения"

        can_press, block_reason = check_live_button_safety(
            ctx.safety,
            label=btn.label,
            button_type=btn.button_type,
            callback_data=btn.callback_data,
            requires_password=btn.requires_password,
            current_msg=ctx.current_msg,
            state=ctx.state,
            bot=ctx.bot,
            screen_id=ctx.current_screen_id,
        )
        if not can_press:
            return None, f"кнопка {btn.label!r} заблокирована live SafetyFilter ({block_reason})"
        return btn, None

    async def _replay_step(
        self, index: int, step: dict[str, Any], path: list[dict[str, Any]], route_id: str | None, action_id: str
    ) -> bool:
        ctx = self.ctx
        expected_screen = step["screen_id"]
        if step.get("step_type") == "text":
            return False

        btn, err_reason = await asyncio.to_thread(self._prepare_replay_step_button, step)
        if btn is None:
            await self.mark_stale(route_id, action_id, f"шаг {index}: {err_reason}")
            return False

        await ctx.ensure_action_budget_async()
        outcome = await ctx.navigator.press_button(btn, ctx.current_msg.id)
        await asyncio.to_thread(ctx.record_button_press, btn.button_type, outcome, "replay")
        if outcome.message is None:
            await self.mark_stale(route_id, action_id, f"шаг {index}: нет ответа на нажатие")
            return False
        step_ctx = entry_context_of(
            ctx.current_screen_id,
            step.get("action_id") or step.get("button_fp"),
            step.get("action"),
        )
        nav_res = await self._observer.observe_outcome_messages(
            outcome, depth=index + 1, context_key=step_ctx
        )
        if nav_res is None:
            await self.mark_stale(route_id, action_id, f"шаг {index}: нет валидного ответа на нажатие")
            return False
        nav_msg, ref, rowid = nav_res
        if ref.screen_id != expected_screen:
            await self.mark_stale(
                route_id,
                action_id,
                f"шаг {index}: несовпадение экрана ({ref.screen_id} != {expected_screen})",
            )
            return False
        ctx.set_position(ref.screen_id, nav_msg, rowid)
        return True

    def _mark_stale_sync(self, route_id: str | None, why: str) -> None:
        ctx = self.ctx
        if route_id:
            ctx.state.mark_route_stale(ctx.bot, route_id)
        ctx.state.errors_add(ctx.bot, "replay_mismatch", why)

    async def mark_stale(self, route_id: str | None, action_id: str, why: str) -> None:
        ctx = self.ctx
        await asyncio.to_thread(self._mark_stale_sync, route_id, why)
        await ctx.logger.finish_action(action_id, ctx.bot, "error", error=why)

    async def maybe_answer_input(self, screen_id: str, item: dict[str, Any] | None) -> None:
        """Экран требует ввода: один ответ из manual_answers.json (без повторов)."""
        await self.manual_input.maybe_answer_input(screen_id, item)
