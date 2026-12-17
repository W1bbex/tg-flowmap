"""Исполнитель навигационных действий (Navigation Executor).

Отвечает за безопасное выполнение шагов:
- Проверка свежести и актуальности button instance;
- Структурное сопоставление кнопки (с проверкой confidence);
- Соблюдение safety-ограничений (отказ от нажатия заблокированных/опасных кнопок);
- Вызов Navigator и обработка multi-message ответа;
- Сверка полученного канонического экрана с ожидаемым;
- Обновление рёбер графа (успех / ошибка / нестабильность).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .models import ButtonRef, PressOutcome, ScreenRef
from .navigation_graph import NavigationGraph
from .screen_identity import _extract_field, match_button_instance


@dataclass
class StepExecutionResult:
    success: bool
    outcome: PressOutcome | None = None
    actual_screen_ref: ScreenRef | None = None
    nav_msg: object | None = None
    nav_rowid: int | None = None
    mismatch: bool = False
    reason: str = ""


class NavigationExecutor:
    def __init__(self, bot: str, navigator, graph: NavigationGraph, safety):
        self.bot = bot
        self.navigator = navigator
        self.graph = graph
        self.safety = safety

    async def execute_action_by_id(
        self,
        action: dict | Any,
        current_msg: object,
        current_instances: list[dict | Any],
        observe_callback,
    ) -> StepExecutionResult:
        """Находит актуальный button instance для действия и выполняет нажатие."""
        if current_msg is None:
            return StepExecutionResult(success=False, reason="current_msg_is_none")

        # 1. Структурное сопоставление действия с кнопками текущего сообщения
        btn_inst, confidence, match_reason = match_button_instance(action, current_instances)
        if btn_inst is None or confidence < 0.8:
            return StepExecutionResult(
                success=False,
                reason=f"button_match_failed (confidence={confidence}, reason={match_reason})",
            )

        # 2. Проверка блокировки по безопасности (включая актуальный SafetyFilter при resume)
        blocked = _extract_field(btn_inst, "blocked_reason", None)
        if blocked:
            return StepExecutionResult(
                success=False,
                reason=f"button_blocked_by_safety: {blocked}",
            )
        if self.safety is not None:
            lbl = _extract_field(btn_inst, "label", "")
            btype = _extract_field(btn_inst, "button_type", "callback")
            cb_raw = _extract_field(btn_inst, "callback_data", None)
            req_pwd = bool(
                _extract_field(btn_inst, "requires_password", False)
                or _extract_field(btn_inst, "style_requires_password", False)
            )
            scr_txt = getattr(current_msg, "raw_text", None) or getattr(current_msg, "message", "") or ""
            has_force_reply = type(getattr(current_msg, "reply_markup", None)).__name__ == "ReplyKeyboardForceReply"
            can_press, safety_reason = self.safety.button_verdict(
                label=str(lbl or ""),
                button_type=str(btype or "callback"),
                screen_text=str(scr_txt),
                callback_data=cb_raw,
                requires_password=req_pwd,
                has_force_reply=has_force_reply,
            )
            if not can_press:
                return StepExecutionResult(
                    success=False,
                    reason=f"button_blocked_by_safety: {safety_reason}",
                )

        # 3. Подготовка ButtonRef для навигатора
        msg_id = getattr(current_msg, "id", 0)
        btn_ref = self.to_button_ref(btn_inst, msg_id)

        # 4. Нажатие кнопки
        outcome = await self.navigator.press_button(btn_ref, msg_id)

        # 5. Обработка входящих сообщений через observe_callback
        nav_msg, nav_ref, nav_rowid = await observe_callback(outcome)
        if nav_ref is None:
            if getattr(outcome, "kind", "") == "answer_only":
                return StepExecutionResult(
                    success=True,
                    outcome=outcome,
                    actual_screen_ref=None,
                    nav_msg=None,
                    nav_rowid=None,
                    reason="answer_only",
                )
            return StepExecutionResult(
                success=False,
                outcome=outcome,
                reason=f"no_valid_response (outcome_kind={outcome.kind})",
            )

        return StepExecutionResult(
            success=True,
            outcome=outcome,
            actual_screen_ref=nav_ref,
            nav_msg=nav_msg,
            nav_rowid=nav_rowid,
            reason="success",
        )

    def _to_button_ref(self, inst: dict | Any, msg_id: int) -> ButtonRef:
        return self.to_button_ref(inst, msg_id)

    def to_button_ref(self, inst: dict | Any, msg_id: int) -> ButtonRef:
        if isinstance(inst, ButtonRef):
            inst.message_id = msg_id
            return inst

        d = inst if isinstance(inst, dict) else getattr(inst, "__dict__", {})
        cb_data = d.get("callback_data")
        if isinstance(cb_data, str):
            cb_data = cb_data.encode("utf-8")
        elif cb_data is None and d.get("callback_b64"):
            try:
                import base64
                cb_data = base64.b64decode(d["callback_b64"])
            except (ValueError, TypeError):
                cb_data = None

        raw_row = d.get("row")
        raw_col = d.get("col")
        raw_label = d.get("label")
        raw_type = d.get("button_type")
        style = d.get("style", {}) if isinstance(d.get("style"), dict) else {}
        return ButtonRef(
            row=int(raw_row) if raw_row is not None else 0,
            col=int(raw_col) if raw_col is not None else 0,
            label="" if raw_label is None else str(raw_label),
            button_type="callback" if raw_type is None else str(raw_type),
            callback_data=cb_data,
            url=d.get("url"),
            custom_emoji_id=d.get("custom_emoji_id"),
            message_id=msg_id,
            blocked_reason=d.get("blocked_reason"),
            db_id=d.get("db_id") or d.get("id"),
            button_fp=d.get("button_fp"),
            style_bg_primary=bool(style.get("bg_primary", d.get("style_bg_primary", False))),
            style_bg_success=bool(style.get("bg_success", d.get("style_bg_success", False))),
            style_bg_danger=bool(style.get("bg_danger", d.get("style_bg_danger", False))),
            style_icon_id=style.get("icon_document_id", d.get("style_icon_id")),
            requires_password=bool(
                d.get("requires_password")
                or style.get("requires_password")
                or d.get("style_requires_password", False)
            ),
        )
