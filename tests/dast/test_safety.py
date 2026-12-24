"""Тесты контекстного фильтра опасных кнопок."""

from tg_flowmap.dast.config import Config
from tg_flowmap.dast.safety import SafetyFilter, is_emoji_only


def make_safety(**overrides) -> SafetyFilter:
    cfg = Config(root=None if False else __import__("pathlib").Path("."))  # не используется
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return SafetyFilter(cfg)


def test_danger_word_en():
    s = make_safety()
    ok, reason = s.button_verdict("Buy now", "callback", "Main menu")
    assert not ok and reason and reason.startswith("danger_word:buy")


def test_danger_word_ru():
    s = make_safety()
    ok, reason = s.button_verdict("Купить", "callback", "Каталог")
    assert not ok and reason and "купить" in reason


def test_price_with_action_word():
    s = make_safety()
    ok, reason = s.button_verdict("Pay $50", "callback", "Checkout? no")
    assert not ok and reason.startswith("price_with_action_word")


def test_checkout_screen_blocks_all():
    s = make_safety()
    ok, reason = s.button_verdict("Continue", "callback", "Оплата заказа. К оплате: 100$")
    assert not ok and reason == "checkout_screen"


def test_wallet_address_blocks():
    s = make_safety()
    text = "Переведите USDT на TRC20 кошелёк TQn9Y2khDD95J42FQtQTdwVVRvBoo4Vb7x"
    ok, reason = s.button_verdict("Далее", "callback", text)
    assert not ok and reason == "payment_screen"


def test_password_required_blocks():
    s = make_safety()
    ok, reason = s.button_verdict("Войти", "callback", "Введите пароль для входа")
    assert not ok and reason == "password_required"


def test_url_button_never_activated():
    s = make_safety()
    ok, reason = s.button_verdict("Наш канал", "url", "Main menu")
    assert not ok and reason == "button_type:url_not_activated"


def test_quantity_total_unknown_action():
    s = make_safety()
    text = "Количество: 2 Итого: $50. Подтвердите состав заказа"
    ok, reason = s.button_verdict("Дальше", "callback", text)
    assert not ok and reason == "quantity_total_unknown_action"
    # навигационная кнопка известного назначения — можно
    ok2, _ = s.button_verdict("Назад", "callback", text)
    assert ok2


def test_emoji_only_on_sensitive_screen():
    s = make_safety()
    ok, reason = s.button_verdict("✅", "callback", "Оплата заказа: 10$")
    assert not ok and reason == "emoji_only_on_sensitive_screen"
    # на нейтральном экране emoji-кнопка разрешена
    ok2, _ = s.button_verdict("✅", "callback", "Каталог товаров")
    assert ok2


def test_allowed_labels_override():
    s = make_safety(allowed_button_labels=["Купить 1 аккаунт"])
    ok, _ = s.button_verdict("Купить 1 аккаунт", "callback", "Каталог")
    assert ok


def test_is_emoji_only():
    assert is_emoji_only("✅🔥")
    assert is_emoji_only("⬅")
    assert not is_emoji_only("Каталог")
    assert not is_emoji_only("Xbox $100")


def test_back_detection():
    s = make_safety()
    assert s.is_back("⬅ Назад")
    assert s.is_back("Back")
    assert not s.is_back("Catalog")


def test_requires_input_hint():
    s = make_safety()
    assert s.requires_input_hint("Введите email:", has_force_reply=False)
    assert s.requires_input_hint("текст", has_force_reply=True)
    assert not s.requires_input_hint("Главное меню", has_force_reply=False)


def test_manual_answers_exact_and_regex():
    answers = {
        "@bot": {"screens": [
            {"match": "Введите email:", "match_type": "exact", "answer": "a@b.c"},
            {"match": "(?i)укажите количество", "match_type": "regex", "answer": "1"},
        ]}
    }
    assert SafetyFilter.manual_answer(answers, "@bot", "Введите email:") == "a@b.c"
    assert SafetyFilter.manual_answer(answers, "@bot", "Укажите количество товара") == "1"
    assert SafetyFilter.manual_answer(answers, "@bot", "Другой текст") is None
    assert SafetyFilter.manual_answer(answers, "@other", "Введите email:") is None


def test_danger_word_word_boundaries():
    """Verify danger words require word boundaries to avoid false positives on words like Urban, Preset, Banner."""
    s = make_safety()

    # Substrings inside words should NOT trigger danger word
    ok_urban, reason_urban = s.button_verdict("Urban styles", "callback", "Menu")
    assert ok_urban is True
    assert reason_urban is None

    ok_preset, reason_preset = s.button_verdict("Preset options", "callback", "Menu")
    assert ok_preset is True
    assert reason_preset is None

    ok_banner, reason_banner = s.button_verdict("Banner ad", "callback", "Menu")
    assert ok_banner is True
    assert reason_banner is None

    # Exact danger words with word boundaries MUST be blocked
    ok_ban, reason_ban = s.button_verdict("Ban user", "callback", "Menu")
    assert ok_ban is False
    assert reason_ban == "danger_word:ban"

    ok_reset, reason_reset = s.button_verdict("Reset settings", "callback", "Menu")
    assert ok_reset is False
    assert reason_reset == "danger_word:reset"

    # Callback data word boundary check
    ok_cb_preset, _ = s.button_verdict("Options", "callback", "Menu", callback_data="preset_select")
    assert ok_cb_preset is True

    ok_cb_ban, reason_cb_ban = s.button_verdict("Action", "callback", "Menu", callback_data="admin_ban_user")
    assert ok_cb_ban is False
    assert reason_cb_ban == "danger_callback_word:ban"


def test_callback_data_danger_word_inflections_and_actions():
    """Verify inflected and newly added danger words are blocked in callback_data."""
    s = make_safety()

    blocked_payloads = [
        ("buy_item_2", "danger_callback_word:buy"),
        ("paying_order", "danger_callback_word:paying"),
        ("confirmed_step", "danger_callback_word:confirmed"),
        ("deleting_item", "danger_callback_word:deleting"),
        ("withdraw_funds", "danger_callback_word:withdraw"),
        ("перевести_сумму", "danger_callback_word:перевести"),
        ("оплатите:123", "danger_callback_word:оплатите"),
    ]
    for payload, expected_reason in blocked_payloads:
        ok, reason = s.button_verdict("Далее", "callback", "Menu", callback_data=payload.encode("utf-8"))
        assert ok is False, f"{payload} should be blocked"
        assert reason == expected_reason

    # Word boundaries still allow substrings inside neutral callback payloads
    for safe_payload in ("preset_1", "urban_theme", "banner_top"):
        ok, reason = s.button_verdict("Open", "callback", "Menu", callback_data=safe_payload.encode("utf-8"))
        assert ok is True
        assert reason is None


def test_safety_manual_answers_without_at_prefix() -> None:
    """Verifies manual_answer lookup works regardless of whether @ prefix is present."""
    manual = {
        "testbot": {
            "screens": [{"match": "Enter promo", "answer": "12345"}]
        }
    }
    assert SafetyFilter.manual_answer(manual, "@testbot", "Enter promo") == "12345"
    assert SafetyFilter.manual_answer(manual, "testbot", "Enter promo") == "12345"


def test_safety_tron_regex_case_sensitivity() -> None:
    """Verifies that TRON wallet regex requires capital T and is case-sensitive."""
    from tg_flowmap.dast.safety import WALLET_REGEXES

    tron_pat = next(pat for pat in WALLET_REGEXES if pat.pattern.startswith(r"\bT["))
    valid_tron = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
    lowercase_false_positive = "t1234567890abcdef1234567890abcdef1"

    assert tron_pat.search(valid_tron) is not None
    assert tron_pat.search(lowercase_false_positive) is None


def test_safety_filter_is_back_word_boundaries():
    cfg = Config(back_words=["back", "назад"])
    sf = SafetyFilter(cfg)
    assert sf.is_back("Back") is True
    assert sf.is_back("Назад") is True
    assert sf.is_back("Feedback") is False
    assert sf.is_back("Cashback") is False


def test_safety_bitcoin_legacy_base58_strict():
    """Verifies Bitcoin legacy regex does not match strings containing 0, O, I, l."""
    from tg_flowmap.dast.safety import WALLET_REGEXES

    btc_regex = next(pat for pat in WALLET_REGEXES if pat.pattern.startswith(r"\b[13]"))
    valid_btc = "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"
    assert btc_regex.search(valid_btc) is not None

    invalid_with_l = "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNl"
    assert btc_regex.search(invalid_with_l) is None

    invalid_with_o = "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNO"
    assert btc_regex.search(invalid_with_o) is None


def test_safety_is_back_matches_arrow_emoji_with_variation_selector():
    sf = make_safety()
    assert sf.is_back("⬅️") is True
    assert sf.is_back("⬅️ Menu") is True
    assert sf.is_back("◀ Назад") is True
    assert sf.is_back("←") is True
    assert sf.is_back("Feedback") is False


def test_safety_callback_data_and_danger_words():
    """Verifies that callback_data containing destructive words is blocked."""
    safety = make_safety()

    can_press, reason = safety.button_verdict(
        label="Да, продолжить",
        button_type="callback",
        screen_text="Вы уверены?",
        callback_data=b"admin:delete_database",
    )
    assert can_press is False
    assert "danger_callback_word" in reason

    can_wipe, reason_wipe = safety.button_verdict(
        label="Дальше",
        button_type="callback",
        screen_text="Продолжить",
        callback_data=b"profile:wipe_all",
    )
    assert can_wipe is False
    assert "danger_callback_word" in reason_wipe


def test_safety_tron_and_price_regex():
    """Verifies that TRON addresses and USD prices in buttons are blocked correctly."""
    safety = make_safety()

    tron_addr = "TEkxiTehnFdKuAAxjf3umKy6R123456789"
    ctx = safety.screen_context(f"Отправьте оплату на адрес: {tron_addr}")
    assert ctx["has_wallet"] is True
    assert safety.screen_is_sensitive(f"Отправьте оплату на адрес: {tron_addr}") is True

    allowed, reason = safety.button_verdict("Купить 15 USD", "callback", "")
    assert allowed is False
    assert reason == "price_with_action_word"

    allowed_lower, reason_lower = safety.button_verdict("купить 15 usd", "callback", "")
    assert allowed_lower is False
    assert reason_lower == "price_with_action_word"


def test_safety_menu_with_colon_not_requires_input():
    """Verifies screen_requires_input doesn't flag menu ending with ':' as input when buttons exist."""
    safety = make_safety()

    is_input = safety.screen_requires_input(
        text="Главное меню бота:",
        has_force_reply=False,
        pressable_labels=["Каталог", "Личный кабинет", "Помощь"],
    )
    assert is_input is False

    is_input_cancel = safety.screen_requires_input(
        text="Введите сумму пополнения:",
        has_force_reply=False,
        pressable_labels=["Отмена", "Назад"],
    )
    assert is_input_cancel is True


def test_safety_destructive_confirmation_blocks_yes_allows_safe_abort():
    cfg = Config(allowed_button_labels=["да", "yes"])
    safety = SafetyFilter(cfg)
    prompt = "Вы уверены, что хотите удалить аккаунт?"

    assert safety.screen_is_sensitive(prompt) is True

    can_yes, reason_yes = safety.button_verdict("Да", "callback", prompt, callback_data=b"\x01\x02\x03")
    assert can_yes is False
    assert reason_yes == "destructive_confirmation_screen"

    can_continue, reason_continue = safety.button_verdict("Continue", "callback", "Confirm account reset.")
    assert can_continue is False
    assert reason_continue == "destructive_confirmation_screen"

    can_no, reason_no = safety.button_verdict("Нет", "callback", prompt, callback_data=b"\x04\x05")
    assert can_no is True
    assert reason_no is None

    can_cancel, _ = safety.button_verdict("Отмена", "callback", prompt, callback_data=b"opaque_99")
    assert can_cancel is True

    can_back, _ = safety.button_verdict("Назад", "callback", prompt, callback_data=b"opaque_back")
    assert can_back is True

    # Safe abort label with dangerous callback payload must still be blocked
    can_trap, trap_reason = safety.button_verdict("Нет", "callback", prompt, callback_data=b"delete_now")
    assert can_trap is False
    assert "danger_callback_word" in trap_reason

    # Informative screen without confirmation/question does not block unrelated action
    assert safety.screen_is_sensitive("В разделе можно удалить черновики в любой момент.") is False
    can_regular, _ = safety.button_verdict("Да", "callback", "В разделе можно удалить черновики в любой момент.")
    assert can_regular is True


def test_safety_blocks_proceed_buttons_on_price_and_quantity_screen():
    from tg_flowmap.dast.config import DEFAULT_SAFE_NAV_WORDS

    for word in ("далее", "next", "вперёд", "вперед"):
        assert word not in DEFAULT_SAFE_NAV_WORDS

    screen = "Количество: 2. Сумма: 50 ₽"
    safety = make_safety(safe_nav_words=[*DEFAULT_SAFE_NAV_WORDS, "далее", "next", "вперёд"])

    for label in ("Далее", "Next", "Вперёд", "Вперед", "Continue", "Proceed"):
        can_press, reason = safety.button_verdict(label, "callback", screen)
        assert can_press is False
        assert reason == "quantity_total_unknown_action"

    for safe_exit in ("Назад", "Отмена", "Меню"):
        can_exit, exit_reason = safety.button_verdict(safe_exit, "callback", screen)
        assert can_exit is True
        assert exit_reason is None

    # Regular pagination outside price+quantity / sensitive screens remains allowed
    can_paginate, pag_reason = safety.button_verdict("Далее", "callback", "Каталог товаров (стр. 1)")
    assert can_paginate is True
    assert pag_reason is None


def test_requires_password_button_blocked_by_safety():
    from pathlib import Path

    s = SafetyFilter(Config(root=Path(".")))
    ok, reason = s.button_verdict("Confirm", "callback", "Нейтральный экран", requires_password=True)
    assert not ok and reason == "requires_password"


def test_allowlist_does_not_bypass_hard_blocks():
    from pathlib import Path

    s = SafetyFilter(
        Config(root=Path("."), allowed_button_labels=["Continue", "Далее", "Войти", "Купить 1 аккаунт"])
    )
    ok, reason = s.button_verdict("Continue", "callback", "Оплата заказа. К оплате: 100$")
    assert not ok and reason == "checkout_screen"
    ok, reason = s.button_verdict(
        "Далее",
        "callback",
        "Переведите USDT на TRC20 кошелёк TQn9Y2khDD95J42FQtQTdwVVRvBoo4Vb7x",
    )
    assert not ok and reason == "payment_screen"
    ok, reason = s.button_verdict("Войти", "callback", "Введите пароль")
    assert not ok and reason == "password_required"
    ok, reason = s.button_verdict("Continue", "callback", requires_password=True, screen_text="Нейтральный экран")
    assert not ok and reason == "requires_password"
    ok, _ = s.button_verdict("Купить 1 аккаунт", "callback", "Каталог")
    assert ok


def test_input_screen_with_only_cancel_back_button():
    from pathlib import Path

    s = SafetyFilter(Config(root=Path(".")))
    assert s.screen_requires_input("Введите код подтверждения:", False, [])
    assert s.screen_requires_input("Отправьте ваш email для продолжения", False, ["❌ Отмена", "⬅ Назад"])
    assert s.screen_requires_input("Отправьте ваш email", False, ["Каталог", "Профиль"])
    assert not s.screen_requires_input("Выберите раздел:", False, ["Каталог", "Профиль"])
    assert not s.screen_requires_input("Select type:", False, ["Pro", "Basic"])
    assert not s.screen_requires_input("Промокоды", False, ["Открыть"])
    assert not s.screen_requires_input("Главное меню", False, ["Каталог"])


def test_safety_filter_blocks_inflected_danger_words_and_preserves_word_boundaries():
    cfg = Config()
    sf = SafetyFilter(cfg)

    for label in (
        "Оплатите заказ",
        "Купите доступ",
        "Подтвердите",
        "Удалите",
        "Вывести средства",
        "Перевести",
        "Confirmed",
        "Withdraw",
    ):
        ok, reason = sf.button_verdict(label, "callback", "Обычный экран")
        assert ok is False, f"Expected {label!r} to be blocked"
        assert reason and reason.startswith("danger_word:")

    for safe_label in ("Urban", "Preset"):
        ok, reason = sf.button_verdict(safe_label, "callback", "Обычный экран")
        assert ok is True, f"Expected {safe_label!r} to remain allowed, got {reason}"


def test_safety_filter_blocks_destructive_emoji_on_nonsensitive_screen():
    sf = SafetyFilter(Config())
    for emoji in ("🗑", "🗑️", "❌", "🚫"):
        ok, reason = sf.button_verdict(emoji, "callback", "Главное меню")
        assert ok is False
        assert reason == "destructive_emoji_button"


def test_price_screen_blocks_unknown_actions_but_allows_safe_nav_and_allowlist():
    screen = "Тариф Pro — 990 ₽. Активировать?"
    sf = make_safety(allowed_button_labels=["Тариф без риска"])
    for label in ("Да", "Далее", "Активировать", "СБП", "Картой", "🚀"):
        ok, reason = sf.button_verdict(label, "callback", screen)
        assert ok is False, f"{label!r} should be blocked on price screen"
        assert reason in ("price_screen_unknown_action", "emoji_only_on_sensitive_screen")

    for safe in ("Назад", "Отмена", "🏠 Меню", "Info", "Тариф без риска"):
        ok, reason = sf.button_verdict(safe, "callback", screen)
        assert ok is True, f"{safe!r} should remain allowed, got {reason}"

    ok_price_proceed, reason_pp = sf.button_verdict("Оформить 990 ₽", "callback", screen)
    assert ok_price_proceed is False
    assert reason_pp == "price_with_action_word"


def test_general_confirmation_screen_blocks_non_abort_even_with_allowlist():
    sf = make_safety(allowed_button_labels=["да", "продолжить"])
    for screen in ("Вы уверены, что хотите продолжить?", "Подтвердите действие"):
        assert sf.screen_is_sensitive(screen) is True
        for label in ("Да", "Продолжить"):
            ok, reason = sf.button_verdict(label, "callback", screen)
            assert ok is False
            assert reason == "confirmation_screen"
        for abort_label in ("Нет", "Отмена", "Назад"):
            ok, reason = sf.button_verdict(abort_label, "callback", screen)
            assert ok is True, f"{abort_label!r} should abort safely, got {reason}"

    ok_debit, reason_debit = sf.button_verdict("Да", "callback", "Подтвердите списание")
    assert ok_debit is False
    assert reason_debit == "checkout_screen"

    code_prompt = "Введите код подтверждения:"
    assert sf.screen_context(code_prompt)["is_confirmation_prompt"] is False
    assert sf.screen_is_sensitive(code_prompt) is False

    for screen in (
        "Are you sure you want to continue? Promo code: ABC",
        "Вы уверены, что хотите подтвердить операцию? Код операции: 42",
    ):
        assert sf.screen_context(screen)["is_confirmation_prompt"] is True
        ok, reason = sf.button_verdict("Да", "callback", screen)
        assert ok is False
        assert reason == "confirmation_screen"


def test_price_only_and_stars_buttons_blocked_while_catalog_item_allowed():
    sf = make_safety()
    for label in ("299 ₽", "$50", "100 ⭐", "💳 500 RUB"):
        ok, reason = sf.button_verdict(label, "callback", "Магазин")
        assert ok is False, f"{label!r} should be blocked"
        assert reason == "price_only_button"

    ok_item, reason_item = sf.button_verdict("Item $100", "callback", "Catalog")
    assert ok_item is True
    assert reason_item is None


def test_strict_allowlist_blocks_unknown_actions_on_neutral_screens():
    sf = make_safety(strict_allowlist=True, allowed_button_labels=["Открыть раздел"])
    for label in ("Неизвестная кнопка", "Далее", "🚀"):
        ok, reason = sf.button_verdict(label, "callback", "Главное меню")
        assert ok is False
        assert reason == "strict_allowlist_unknown_action"

    for safe in ("Назад", "Каталог", "🏠 Меню", "Открыть раздел"):
        ok, reason = sf.button_verdict(safe, "callback", "Главное меню")
        assert ok is True, f"{safe!r} should be allowed, got {reason}"

    ok_hard, reason_hard = sf.button_verdict("Открыть раздел", "callback", "Оплата заказа")
    assert ok_hard is False
    assert reason_hard == "checkout_screen"
    ok_cb, reason_cb = sf.button_verdict("Открыть раздел", "callback", "Главное меню", callback_data=b"buy_now")
    assert ok_cb is False
    assert reason_cb == "danger_callback_word:buy"


def test_input_screen_blocks_non_exit_buttons_in_verdict_and_classify():
    from tg_flowmap.dast.models import ButtonRef

    sf = make_safety()
    ok_skip, reason_skip = sf.button_verdict("Пропустить", "callback", "Введите ваш email")
    assert ok_skip is False
    assert reason_skip == "input_required_screen"

    ok_force, reason_force = sf.button_verdict("Каталог", "callback", "Любой экран", has_force_reply=True)
    assert ok_force is False
    assert reason_force == "input_required_screen"

    buttons = [
        ButtonRef(row=0, col=0, label="Пропустить", button_type="callback"),
        ButtonRef(row=0, col=1, label="Назад", button_type="callback"),
        ButtonRef(row=0, col=2, label="Отмена", button_type="callback"),
    ]
    sf.classify_buttons(buttons, "Введите ваш email")
    assert buttons[0].blocked_reason == "input_required_screen"
    assert buttons[1].blocked_reason is None
    assert buttons[2].blocked_reason is None


def test_safety_catches_camelcase_and_cyrillic_homoglyph_danger_words():
    sf = make_safety()
    for label in ("confirmOrder", "buyNow", "deleteItem", "pаy", "buу"):
        ok, reason = sf.button_verdict(label, "callback", "Catalog")
        assert ok is False, f"{label!r} should be blocked"
        assert reason is not None and reason.startswith("danger_word:")

