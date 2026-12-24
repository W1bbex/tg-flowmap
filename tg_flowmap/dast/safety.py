"""Контекстный фильтр опасных кнопок/экранов + manual answers.

Кнопка проверяется по СВОЕМУ тексту и по КОНТЕКСТУ экрана. Каждая блокировка
возвращается с точной причиной (сохраняется в карте).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from .config import Config

if TYPE_CHECKING:
    from .models import ButtonRef


class _BackButtonProtocol(Protocol):
    label: str
    blocked_reason: str | None


_BtnT = TypeVar("_BtnT", bound=_BackButtonProtocol)

WALLET_REGEXES = [
    re.compile(r"0x[0-9a-fA-F]{40}"),
    re.compile(r"\bT[1-9A-HJ-NP-Za-km-z]{33}\b"),        # TRON / USDT TRC20
    re.compile(r"\bbc1[a-z0-9]{20,60}\b", re.IGNORECASE),               # Bitcoin bech32
    re.compile(r"\b[13][a-km-zA-HJ-NP-Z1-9]{25,34}\b"),                 # Bitcoin legacy
    re.compile(r"\b[EU]Q[0-9a-zA-Z_-]{46}\b"),                          # TON / Telegram Open Network
]
PAYMENT_INSTRUCTION_WORDS = [
    "переведите", "перевод на", "send the exact amount", "scan the qr", "отсканируй",
    "отсканируйте", "сканируйте", "оплатите в течение",
    "payment instructions", "инструкция по оплате", "реквизиты для оплаты",
]
QUANTITY_WORDS = ["количество", "кол-во", "quantity", "штук", "шт.", "шт:"]
PASSWORD_WORDS = ["пароль", "password", "пин-код", "pin code", "пинкод"]
DESTRUCTIVE_WORDS = [
    "удалить", "удалите", "удаление", "стереть", "сбросить", "сбросьте", "сброс",
    "очистить", "очистите", "уничтожить", "деактивировать", "заблокировать",
    "отменить подписку", "delete", "remove", "erase", "wipe", "reset",
    "destroy", "clear", "deactivate", "terminate", "revoke", "cancel subscription",
]
CONFIRMATION_PROMPT_WORDS = [
    "вы уверены", "уверены", "подтвердите", "подтвердить", "подтверждение",
    "точно хотите", "необратим", "действительно хотите", "are you sure",
    "confirm", "confirmation", "irreversible", "cannot be undone",
    "permanent", "proceed",
]
SAFE_ABORT_WORDS = [
    "нет", "no", "не надо", "отмена", "отменить", "cancel",
    "назад", "back", "abort", "keep", "оставить", "вернуться",
]
PROCEED_WORDS = [
    "далее", "дальше", "вперёд", "вперед", "продолжить", "оформить", "готово",
    "next", "continue", "proceed", "submit", "order", "finish", "done",
]
CANCEL_WORDS = ["cancel", "отмена", "отменить", "stop", "стоп", "прервать"]
ACTION_CONFIRMATION_WORDS = [
    "вы уверены", "точно хотите", "действительно хотите",
    "подтвердите", "подтвердить заказ", "подтвердить оплату",
    "подтвердить действие", "подтвердить списание", "подтвердить покупку",
    "are you sure", "please confirm", "confirm your", "confirm action",
    "confirm order", "confirm payment", "confirm purchase",
    "irreversible", "cannot be undone", "необратим",
]
INPUT_PROMPT_IMPERATIVES = [
    "введите", "введи", "укажите", "укажи", "напишите", "напиши",
    "отправьте", "отправь", "пришлите", "пришли", "впишите", "впиши",
    "заполните", "заполни",
    "enter your", "enter the", "enter a", "please enter",
    "type your", "type the", "type a", "please type",
    "input your", "input the", "please input",
    "send your", "send the", "send a", "send me", "please send",
    "reply with", "write your", "provide your", "paste your",
]
INPUT_PROMPT_WEAK_WORDS = [
    "e-mail", "email", "код", "code", "send", "enter", "type", "input",
]
INPUT_PROMPT_WORDS = [*INPUT_PROMPT_IMPERATIVES, *INPUT_PROMPT_WEAK_WORDS]

_CODE_WORD_RE = re.compile(r"(?:\b|_|^)(?:код[а-яё]*|code)(?:\b|_|$)", re.UNICODE)
_LEADING_EN_INPUT_RE = re.compile(r"(?:^|[.!?\n]\s*)(?:enter|type|input|send)\b", re.UNICODE)

_EMOJI_CHARS = re.compile(
    "["
    "\U0001F000-\U0001FAFF"      # emoji main + supplementary
    "\u2600-\u27BF"              # misc symbols/dingbats
    "\u2190-\u21FF"              # arrows
    "\u2B00-\u2BFF"              # misc symbols and arrows
    "\uFE0F\u200D\u20E3"         # variation selector, ZWJ, keycap
    "\u2705\u274C\u2764\u2B50"   # часто используемые
    "]+"
)
_DESTRUCTIVE_EMOJIS = frozenset({"🗑", "❌", "✖", "✕", "🚫", "⛔"})
_NON_PRESSABLE_BUTTON_TYPES = frozenset({"url", "switch_inline", "switch_inline_current", "game", "login_url", "web_app", "user_profile", "request_poll", "request_location", "request_contact", "other"})
_SCREEN_BLOCK_FLAGS = (("is_checkout", "checkout_screen"), ("has_wallet", "payment_screen"), ("has_payment_instruction", "payment_screen"), ("password_required", "password_required"))


def is_emoji_only(label: str) -> bool:
    """True, если в метке нет ни одного word-символа (буквы/цифры/underscore)."""
    rest = _EMOJI_CHARS.sub("", label or "")
    return not re.search(r"\w", rest, re.UNICODE)


_CAMEL_BOUNDARY_RE = re.compile(r"([a-zа-яё0-9])([A-ZА-ЯЁ])")
_HOMOGLYPH_MAP = str.maketrans("аеорсухіАЕОРСУХІ", "aeopcyxiAEOPCYXI")
def _norm(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s if s is not None else "").strip()).lower()


def _fold_danger_text(text: str) -> str:
    return _norm(_CAMEL_BOUNDARY_RE.sub(r"\1 \2", text or "").translate(_HOMOGLYPH_MAP))


def _compile_named_word_patterns(words: Iterable[str]) -> list[tuple[str, re.Pattern[str]]]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for raw in words:
        norm = _norm(raw)
        if norm:
            compiled.append((norm, re.compile(r"(?:\b|_|^)" + re.escape(norm) + r"(?:\b|_|$)", re.UNICODE)))
    return compiled


def _compile_word_patterns(words: Iterable[str]) -> list[re.Pattern[str]]:
    return [pat for _, pat in _compile_named_word_patterns(words)]


class SafetyFilter:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.danger_words = [_norm(w) for w in cfg.danger_words if w]
        self.danger_patterns = _compile_named_word_patterns(self.danger_words)
        self.checkout_words = [_norm(w) for w in cfg.checkout_words if w]
        self.back_words = [_norm(w) for w in cfg.back_words if w]
        self.safe_nav_words = {_norm(w) for w in cfg.safe_nav_words if w}
        self.allowed_labels = {_norm(w) for w in cfg.allowed_button_labels if w}
        self.price_re = cfg.compiled_price()
        self.blocked_patterns = cfg.compiled_blocked()
        self.quantity_words = [_norm(w) for w in QUANTITY_WORDS]
        self.password_words = [_norm(w) for w in PASSWORD_WORDS]
        self.payment_instruction_words = [_norm(w) for w in PAYMENT_INSTRUCTION_WORDS]
        self.cancel_words = [_norm(w) for w in CANCEL_WORDS]
        self.input_prompt_words = [_norm(w) for w in INPUT_PROMPT_WORDS]
        self.strict_allowlist = bool(getattr(cfg, "strict_allowlist", False))
        self.destructive_patterns = _compile_word_patterns(DESTRUCTIVE_WORDS)
        self.confirmation_patterns = _compile_word_patterns(CONFIRMATION_PROMPT_WORDS)
        self.action_confirmation_patterns = _compile_word_patterns(ACTION_CONFIRMATION_WORDS)
        self.safe_abort_patterns = _compile_word_patterns(SAFE_ABORT_WORDS)
        self.cancel_patterns = _compile_word_patterns(CANCEL_WORDS)
        self.proceed_patterns = _compile_word_patterns(PROCEED_WORDS)
        self.strong_input_patterns = _compile_word_patterns(INPUT_PROMPT_IMPERATIVES)
        self.weak_input_patterns = _compile_word_patterns(INPUT_PROMPT_WEAK_WORDS)

    def find_danger_word(self, text: str) -> str | None:
        if not text:
            return None
        norm = _norm(text)
        folded = _fold_danger_text(text)
        for cand in ((norm,) if folded == norm else (norm, folded)):
            for word, pat in self.danger_patterns:
                if pat.search(cand):
                    return word
        return None

    def _is_destructive_confirmation(self, normalized_text: str) -> bool:
        if not normalized_text:
            return False
        has_destructive = any(pat.search(normalized_text) for pat in self.destructive_patterns)
        if not has_destructive:
            return False
        return "?" in normalized_text or any(pat.search(normalized_text) for pat in self.confirmation_patterns)

    def _is_safe_abort(self, label: str) -> bool:
        lnorm = _norm(label)
        if not lnorm:
            return False
        if self.find_danger_word(label):
            return False
        if any(pat.search(lnorm) for pat in self.destructive_patterns):
            return False
        return self.is_back(label) or any(pat.search(lnorm) for pat in self.safe_abort_patterns)

    def _is_exit_label(self, label: str) -> bool:
        if self._is_safe_abort(label):
            return True
        lnorm = _norm(label)
        if not lnorm or self.find_danger_word(label):
            return False
        if any(pat.search(lnorm) for pat in self.destructive_patterns):
            return False
        return any(pat.search(lnorm) for pat in self.cancel_patterns)

    def _is_confirmation_prompt(self, normalized_text: str) -> bool:
        if not normalized_text:
            return False
        if self._is_destructive_confirmation(normalized_text):
            return True
        if _CODE_WORD_RE.search(normalized_text) and self._has_explicit_input_prompt(normalized_text):
            return False
        return any(pat.search(normalized_text) for pat in self.action_confirmation_patterns)

    def _is_price_only_label(self, label: str) -> bool:
        lnorm = _norm(label)
        if not lnorm or not self.price_re.search(lnorm):
            return False
        rest = self.price_re.sub(" ", lnorm)
        rest = _EMOJI_CHARS.sub(" ", rest)
        return not any(ch.isalpha() for ch in rest)

    def _has_explicit_input_prompt(self, normalized_text: str) -> bool:
        if not normalized_text:
            return False
        return any(pat.search(normalized_text) for pat in self.strong_input_patterns) or bool(
            _LEADING_EN_INPUT_RE.search(normalized_text)
        )

    def _is_proceed_action(self, label: str) -> bool:
        lnorm = _norm(label)
        if not lnorm or self.is_back(label):
            return False
        return any(pat.search(lnorm) for pat in self.proceed_patterns)

    # ------------------------------------------------------------------ экран
    def screen_context(self, screen_text: str) -> dict[str, bool]:
        raw_text = screen_text or ""
        t = _norm(raw_text)
        return {
            "is_checkout": any(w in t for w in self.checkout_words),
            "has_wallet": any(rx.search(raw_text) or rx.search(t) for rx in WALLET_REGEXES),
            "has_payment_instruction": any(w in t for w in self.payment_instruction_words),
            "has_price": bool(self.price_re.search(raw_text) or self.price_re.search(t)),
            "has_quantity": any(w in t for w in self.quantity_words),
            "password_required": any(w in t for w in self.password_words),
            "is_destructive_confirmation": self._is_destructive_confirmation(t),
            "is_confirmation_prompt": self._is_confirmation_prompt(t),
        }

    def screen_is_sensitive(self, screen_text: str) -> bool:
        ctx = self.screen_context(screen_text)
        return (
            ctx["is_checkout"]
            or ctx["has_wallet"]
            or ctx["has_payment_instruction"]
            or ctx["password_required"]
            or ctx["is_destructive_confirmation"]
            or ctx["is_confirmation_prompt"]
        )

    # ----------------------------------------------------------------- кнопка
    def _is_known_button_purpose(self, label: str, lnorm: str, is_proceed: bool) -> bool:
        label_plain = _norm(_EMOJI_CHARS.sub(" ", label or ""))
        is_safe_nav = (
            self._is_exit_label(label)
            or (
                (lnorm in self.safe_nav_words or (bool(label_plain) and label_plain in self.safe_nav_words))
                and not is_proceed
                and not self.find_danger_word(lnorm)
            )
        )
        return is_safe_nav or lnorm in self.allowed_labels

    def _check_callback_payload(self, callback_data: bytes | bytearray | str | None) -> str | None:
        if not callback_data:
            return None
        cb_text = ""
        if isinstance(callback_data, (bytes, bytearray)):
            cb_text = callback_data.decode("utf-8", errors="ignore")
        elif isinstance(callback_data, str):
            cb_text = callback_data
        cbnorm = _norm(cb_text)
        cb_danger = self.find_danger_word(cbnorm)
        if cb_danger:
            return f"danger_callback_word:{cb_danger}"
        for pat in self.blocked_patterns:
            if pat.search(cbnorm):
                return f"blocked_pattern_in_callback:{pat.pattern}"
        return None

    def _check_hard_blocks(
        self,
        label: str,
        lnorm: str,
        screen_text: str,
        ctx: dict[str, Any],
        is_proceed: bool,
        known_purpose: bool,
        callback_data: bytes | bytearray | str | None,
    ) -> str | None:
        if self.price_re.search(lnorm) and (self.find_danger_word(label) or is_proceed):
            return "price_with_action_word"
        if is_emoji_only(label) and not known_purpose and (ctx["has_price"] or self.screen_is_sensitive(screen_text)):
            return "emoji_only_on_sensitive_screen"
        for key, reason in _SCREEN_BLOCK_FLAGS:
            if ctx[key]:
                return reason
        if ctx["is_destructive_confirmation"] and not self._is_safe_abort(label):
            return "destructive_confirmation_screen"
        cb_reason = self._check_callback_payload(callback_data)
        if cb_reason is not None:
            return cb_reason
        if ctx["has_price"] and ctx["has_quantity"] and not known_purpose:
            return "quantity_total_unknown_action"
        if ctx["is_confirmation_prompt"] and not self._is_safe_abort(label):
            return "confirmation_screen"
        return None

    def _check_soft_blocks(
        self,
        label: str,
        lnorm: str,
        screen_text: str,
        ctx: dict[str, Any],
        known_purpose: bool,
        has_force_reply: bool,
    ) -> str | None:
        stripped_emoji = re.sub(r"[\s\ufe0f]+", "", label or "")
        if is_emoji_only(label) and stripped_emoji and all(ch in _DESTRUCTIVE_EMOJIS for ch in stripped_emoji):
            return "destructive_emoji_button"

        danger_hit = self.find_danger_word(label)
        if danger_hit:
            return f"danger_word:{danger_hit}"

        for pat in self.blocked_patterns:
            if pat.search(lnorm):
                return f"blocked_pattern:{pat.pattern}"

        if self._is_price_only_label(label):
            return "price_only_button"
        if ctx["has_price"] and not known_purpose:
            return "price_screen_unknown_action"
        if (has_force_reply or self._has_explicit_input_prompt(_norm(screen_text))) and not self._is_exit_label(label):
            return "input_required_screen"
        if self.strict_allowlist and not known_purpose:
            return "strict_allowlist_unknown_action"
        return None

    def button_verdict(
        self,
        label: str,
        button_type: str,
        screen_text: str,
        callback_data: bytes | None = None,
        requires_password: bool = False,
        has_force_reply: bool = False,
    ) -> tuple[bool, str | None]:
        """(can_press, reason). reason=None -> можно нажимать.

        Жёсткие блоки (requires_password, цена+действие, checkout/payment/
        password/confirmation-экраны) НЕ обходятся ручным allowlist. Allowlist
        снимает только мягкие блоки по тексту кнопки и ограничения контекста
        ввода / strict_allowlist.
        """
        if requires_password:
            return False, "requires_password"
        if button_type in _NON_PRESSABLE_BUTTON_TYPES:
            return False, f"button_type:{button_type}_not_activated"

        lnorm = _norm(label)
        if not lnorm:
            return False, "empty_label"

        ctx = self.screen_context(screen_text)
        is_proceed = self._is_proceed_action(label)
        known_purpose = self._is_known_button_purpose(label, lnorm, is_proceed)

        hard_reason = self._check_hard_blocks(label, lnorm, screen_text, ctx, is_proceed, known_purpose, callback_data)
        if hard_reason is not None:
            return False, hard_reason

        if lnorm in self.allowed_labels:
            return True, None

        soft_reason = self._check_soft_blocks(label, lnorm, screen_text, ctx, known_purpose, has_force_reply)
        if soft_reason is not None:
            return False, soft_reason

        return True, None

    def classify_buttons(
        self,
        buttons: list[ButtonRef],
        screen_text: str,
        *,
        has_force_reply: bool = False,
    ) -> list[ButtonRef]:
        """Проставляет blocked_reason каждой кнопке (list of ButtonRef)."""
        for b in buttons:
            can, reason = self.button_verdict(
                b.label, b.button_type, screen_text, b.callback_data,
                requires_password=getattr(b, "requires_password", False),
                has_force_reply=has_force_reply,
            )
            b.blocked_reason = reason if not can else None

        allowed_types = ("callback", "reply") if self.cfg.press_reply_keyboard else ("callback",)
        nav_labels = [
            b.label for b in buttons
            if not b.blocked_reason and b.button_type in allowed_types
        ]
        if self.screen_requires_input(screen_text, has_force_reply, nav_labels):
            for b in buttons:
                if (
                    b.blocked_reason is None
                    and not self._is_exit_label(b.label)
                    and _norm(b.label) not in self.allowed_labels
                ):
                    b.blocked_reason = "input_required_screen"
        return buttons

    # ------------------------------------------------------------------ misc
    def is_back(self, label: str) -> bool:
        lnorm = _norm(label)
        lnorm_no_vs = lnorm.replace("\ufe0f", "")
        for bw in self.back_words:
            if not bw:
                continue
            if any(ch.isalnum() or ch == "_" for ch in bw):
                if re.search(r'(?:\b|_|^)' + re.escape(bw) + r'(?:\b|_|$)', lnorm, re.UNICODE):
                    return True
            else:
                bw_clean = bw.replace("\ufe0f", "")
                if bw_clean and bw_clean in lnorm_no_vs:
                    return True
        return False

    def find_back_button(self, buttons: Iterable[_BtnT]) -> _BtnT | None:
        """Первая pressable кнопка возврата (blocked_reason is None)."""
        for b in buttons:
            if self.is_back(b.label) and not b.blocked_reason:
                return b
        return None

    def requires_input_hint(self, text: str, has_force_reply: bool) -> bool:
        if has_force_reply:
            return True
        t = (text or "").strip()
        if not t:
            return False
        return t.endswith(("?", ":", "："))

    def screen_requires_input(
        self, text: str, has_force_reply: bool,
        pressable_labels: list[str] | None = None,
    ) -> bool:
        """Экран ожидает текстовый ввод от пользователя.

        Признаки: ForceReply; явный запрос ввода (введите/укажите/enter your/…);
        ИЛИ текст-вопрос с ?/: на конце / слабое слово ввода, когда нет
        навигационных кнопок кроме выхода/отмены.
        """
        if has_force_reply:
            return True
        t = _norm(text or "")
        if self._has_explicit_input_prompt(t):
            return True
        labels = [lbl for lbl in (pressable_labels or []) if _norm(lbl)]
        has_nav_buttons = any(not self._is_exit_label(lbl) for lbl in labels)
        if has_nav_buttons:
            return False
        if self.requires_input_hint(text, has_force_reply=False):
            return True
        if not t:
            return False
        return any(pat.search(t) for pat in self.weak_input_patterns)

    # -------------------------------------------------------- manual answers
    @staticmethod
    def manual_answer(manual_answers: dict[str, Any], bot: str, screen_text: str) -> str | None:
        bot_cfg = (
            manual_answers.get(bot)
            or manual_answers.get(bot.lower())
            or manual_answers.get(bot.lstrip("@"))
            or manual_answers.get(bot.lstrip("@").lower())
            or manual_answers.get(f"@{bot.lstrip('@')}")
            or manual_answers.get(f"@{bot.lstrip('@')}".lower())
        )
        if not bot_cfg:
            return None
        for entry in bot_cfg.get("screens", []):
            m = entry.get("match", "")
            if not m:
                continue
            if entry.get("match_type") == "regex":
                try:
                    matched = bool(re.search(m, screen_text or ""))
                except re.error:
                    continue
            else:
                matched = m.strip() == (screen_text or "").strip()
            if matched:
                ans = entry.get("answer")
                return ans if isinstance(ans, str) else None
        return None
