"""Загрузка и валидация config.json + manual_answers.json."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from tg_flowmap.core.fs_utils import atomic_write_text

PACKAGE_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_DANGER_WORDS = [
    "buy", "buying", "bought", "purchase", "purchased", "purchasing",
    "pay", "paying", "paid", "payment", "confirm", "confirmed", "confirming",
    "checkout", "deposit", "top up", "topup", "withdraw", "withdrawal", "transfer",
    "купить", "купите", "куплю", "оплатить", "оплатите", "оплачу", "подтвердить", "подтвердите",
    "подтверждаю", "пополнить", "пополните", "оплата", "покупка", "оформить заказ", "оформите заказ",
    "заказать", "закажите", "вывести", "вывод", "выведите", "перевести", "переведите", "перевод",
    "delete", "deleted", "deleting", "remove", "removed", "removing",
    "clear", "cleared", "clearing", "reset", "ban", "kick", "wipe", "destroy", "erase",
    "стереть", "сбросить", "сбросьте", "удалить", "удалите", "забанить", "очистить", "очистите", "вытереть",
]

DEFAULT_CHECKOUT_WORDS = [
    "checkout", "payment", "оплата", "к оплате", "ваш заказ", "your order",
    "подтверждение заказа", "confirm order", "реквизиты", "пополнение баланса", "счёт на оплату",
    "счет на оплату", "счёт к оплате", "счет к оплате", "способ оплаты",
    "payment method", "invoice", "списание", "списать",
]

DEFAULT_PRICE_REGEX = (
    r"(?i)("
    r"[$€£₽₴₸]\s?\d+(?:[.,]\d+)?"
    r"|\d+(?:[.,]\d+)?\s?(?:(?:USD|EUR|RUB|USDT|TON|BTC|ETH|UAH|KZT|BYN|руб|тенге|stars?|зв[её]зд[аы]?)\b\.?|[₽$€£₴₸]|⭐\ufe0f?)"
    r")"
)

DEFAULT_BACK_WORDS = ["back", "назад", "⬅", "◀", "←"]

DEFAULT_VOLATILE_PATTERNS = [
    r"\d{2}[./]\d{2}[./]\d{2,4}",
    r"\d{1,2}:\d{2}(:\d{2})?",
    r"(?i)оста[лт][а-яё]*\s*[:—-]?\s*\d+",
    r"(?i)в наличии\s*[:—-]?\s*\d+",
    r"(?i)кол-во\s*[:—-]?\s*\d+",
    r"#\d+",
    r"[$€£₽]\s?\d+([.,]\d+)?",
    r"(?i)\d+([.,]\d+)?\s?(USD|RUB|руб|₽|\$)",
]

# Слова навигации: кнопка с таким текстом считается "известного назначения"
DEFAULT_SAFE_NAV_WORDS = [
    "menu", "меню", "catalog", "каталог", "home", "главная", "profile", "профиль",
    "support", "поддержка", "help", "помощь", "faq", "back", "назад",
    "info", "инфо", "cart", "корзина", "settings", "настройки",
    "language", "язык", "about", "о нас", "отзывы", "reviews", "rules", "правила",
]

SPEED_PROFILES: dict[str, dict[str, float]] = {
    "safe": {
        "delay_min": 2.0,
        "delay_max": 5.0,
        "wait_stabilization": 3.0,
        "wait_response_timeout": 15.0,
        "start_cooldown": 20.0,
        "global_min_interval": 1.0,
    },
    "balanced": {
        "delay_min": 0.3,
        "delay_max": 0.7,
        "wait_stabilization": 0.9,
        "wait_response_timeout": 15.0,
        "start_cooldown": 6.0,
        "global_min_interval": 1.0,
    },
    "fast": {
        "delay_min": 0.1,
        "delay_max": 0.2,
        "wait_stabilization": 0.9,
        "wait_response_timeout": 10.0,
        "start_cooldown": 5.0,
        "global_min_interval": 1.0,
    },
}
_BALANCED_TIMING = SPEED_PROFILES["balanced"]


@dataclass
class Config:
    api_id: int = 0
    api_hash: str = ""
    session_name: str = "market_research"
    bots: list[str] = field(default_factory=list)
    language: str = "ru"
    speed_profile: str = "balanced"               # "safe" | "balanced" | "fast"
    adaptive_stabilization: bool = True
    delay_min: float = _BALANCED_TIMING["delay_min"]
    delay_max: float = _BALANCED_TIMING["delay_max"]
    max_depth: int = 8
    max_actions_per_bot: int = 300
    max_parallel_bots: int = 1
    wait_response_timeout: float = _BALANCED_TIMING["wait_response_timeout"]
    wait_stabilization: float = _BALANCED_TIMING["wait_stabilization"]
    start_cooldown: float = _BALANCED_TIMING["start_cooldown"]
    max_restarts_per_bot: int = 15
    max_consecutive_errors: int = 10
    max_same_screen_visits: int = 5
    global_min_interval: float = _BALANCED_TIMING["global_min_interval"]
    press_reply_keyboard: bool = True
    download_media: bool = True
    media_max_size_mb: float = 25.0
    export_timeline_json: bool = True
    navigation_mode: str = "graph"                 # "graph" | "legacy"
    frontier_strategy: str = "graph_locality"      # "graph_locality" | "graph_only" | "bfs" | "dfs"
    recovery_start_cost: float = 3.0
    max_replans_per_target: int = 2
    edge_confidence_threshold: float = 0.6
    progress_interval_seconds: float = 3.0
    telethon_log_max_mb: float = 5.0
    telethon_log_backups: int = 3
    danger_words: list[str] = field(default_factory=lambda: list(DEFAULT_DANGER_WORDS))
    checkout_words: list[str] = field(default_factory=lambda: list(DEFAULT_CHECKOUT_WORDS))
    price_regex: str = DEFAULT_PRICE_REGEX
    back_words: list[str] = field(default_factory=lambda: list(DEFAULT_BACK_WORDS))
    blocked_button_patterns: list[str] = field(default_factory=list)
    allowed_button_labels: list[str] = field(default_factory=list)
    strict_allowlist: bool = False
    allow_manual_answers: bool = False
    volatile_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_VOLATILE_PATTERNS))
    safe_nav_words: list[str] = field(default_factory=lambda: list(DEFAULT_SAFE_NAV_WORDS))
    root: Path = field(default_factory=Path.cwd, repr=False, compare=False)
    custom_output_dir: Path | None = field(default=None, repr=False, compare=False)

    def _clamp_float(self, val: Any, default: float, *, low: float, high: float | None = None) -> float:
        try:
            f = float(val)
        except (TypeError, ValueError):
            f = default
        if not math.isfinite(f):
            f = default
        f = max(low, f)
        return min(high, f) if high is not None else f

    def _clamp_runtime_bounds(self) -> None:
        # max_parallel_bots: default 1, максимум 2 (вручную)
        self.max_parallel_bots = min(2, max(1, int(self.max_parallel_bots)))
        self.max_depth = max(1, int(self.max_depth))
        self.max_actions_per_bot = max(1, int(self.max_actions_per_bot))
        self.max_restarts_per_bot = max(0, int(self.max_restarts_per_bot))
        self.max_consecutive_errors = max(1, int(self.max_consecutive_errors))
        self.max_same_screen_visits = max(1, int(self.max_same_screen_visits))
        self.delay_min = self._clamp_float(self.delay_min, _BALANCED_TIMING["delay_min"], low=0.1)
        self.delay_max = max(self.delay_min, self._clamp_float(self.delay_max, _BALANCED_TIMING["delay_max"], low=self.delay_min))
        self.wait_response_timeout = self._clamp_float(self.wait_response_timeout, _BALANCED_TIMING["wait_response_timeout"], low=3.0)
        self.wait_stabilization = self._clamp_float(self.wait_stabilization, _BALANCED_TIMING["wait_stabilization"], low=0.5)
        self.start_cooldown = self._clamp_float(self.start_cooldown, _BALANCED_TIMING["start_cooldown"], low=5.0)
        self.global_min_interval = self._clamp_float(self.global_min_interval, _BALANCED_TIMING["global_min_interval"], low=0.0)
        self.media_max_size_mb = self._clamp_float(self.media_max_size_mb, 20.0, low=0.0)
        self.recovery_start_cost = self._clamp_float(self.recovery_start_cost, 15.0, low=1.0)
        self.max_replans_per_target = max(1, int(self.max_replans_per_target))
        self.edge_confidence_threshold = self._clamp_float(self.edge_confidence_threshold, 0.7, low=0.0, high=1.0)
        self.progress_interval_seconds = self._clamp_float(self.progress_interval_seconds, 10.0, low=0.5)
        self.telethon_log_max_mb = self._clamp_float(self.telethon_log_max_mb, 10.0, low=0.5)
        self.telethon_log_backups = max(1, int(self.telethon_log_backups))

    def apply_speed_profile(self, profile: str) -> None:
        raw_profile = (str(profile) if profile else "balanced").strip().lower()
        norm_profile = raw_profile if raw_profile in SPEED_PROFILES else "balanced"
        self.speed_profile = norm_profile
        preset = SPEED_PROFILES[norm_profile]
        for key, value in preset.items():
            setattr(self, key, float(value))
        self._clamp_runtime_bounds()

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        if self.custom_output_dir is not None:
            self.custom_output_dir = Path(self.custom_output_dir)
        self.adaptive_stabilization = bool(self.adaptive_stabilization)
        self.strict_allowlist = bool(self.strict_allowlist)
        self.allow_manual_answers = bool(self.allow_manual_answers)
        raw_profile = (str(self.speed_profile) if self.speed_profile else "balanced").strip().lower()
        self.speed_profile = raw_profile if raw_profile in SPEED_PROFILES else "balanced"
        if self.speed_profile != "balanced" and all(
            getattr(self, key) == _BALANCED_TIMING[key] for key in _BALANCED_TIMING
        ):
            for key, value in SPEED_PROFILES[self.speed_profile].items():
                setattr(self, key, float(value))
        self._clamp_runtime_bounds()
        self.bots = _clean_bots(self.bots)

        # Мягкая миграция и нормализация navigation_mode: "graph" (default) и "legacy"
        nav_mode = (str(self.navigation_mode) if self.navigation_mode else "graph").strip().lower()
        if nav_mode in ("legacy", "replay"):
            self.navigation_mode = "legacy"
        elif nav_mode in ("graph", "frontier_first"):
            self.navigation_mode = "graph"
        else:
            self.navigation_mode = "graph"

        # Мягкая миграция и нормализация frontier_strategy: "graph_locality" (default), "graph_only", "bfs", "dfs"
        f_strat = (str(self.frontier_strategy) if self.frontier_strategy else "graph_locality").strip().lower()
        if f_strat in ("graph_locality", "locality"):
            self.frontier_strategy = "graph_locality"
        elif f_strat in ("graph_only", "bfs", "dfs"):
            self.frontier_strategy = f_strat
        else:
            self.frontier_strategy = "graph_locality"

    # ---- пути -------------------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.root / "explorer.db"

    @property
    def output_dir(self) -> Path:
        if self.custom_output_dir is not None:
            return self.custom_output_dir
        return self.root / "output"

    @property
    def session_path(self) -> Path:
        raw_name = str(self.session_name or "").strip() or "market_research"
        root_resolved = self.root.resolve()
        candidate = (self.root / raw_name).resolve()
        if not candidate.is_relative_to(root_resolved):
            raise ValueError(f"session_name escapes root directory: {self.session_name!r}")
        return candidate

    @property
    def config_path(self) -> Path:
        return self.root / "config.json"

    @property
    def media_max_size_bytes(self) -> int:
        return int(self.media_max_size_mb * 1024 * 1024)

    # ---- компиляция регулярных выражений ----------------------------------
    def compiled_volatile(self) -> list[re.Pattern[str]]:
        return [_compile_pat(p) for p in self.volatile_patterns]

    def compiled_price(self) -> re.Pattern[str]:
        return _compile_pat(self.price_regex)

    def compiled_blocked(self) -> list[re.Pattern[str]]:
        return [_compile_pat(p) for p in self.blocked_button_patterns]

    # ---- (де)сериализация --------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        d = {}
        for f in fields(self):
            if f.name == "root":
                continue
            val = getattr(self, f.name)
            if isinstance(val, Path):
                val = str(val)
            d[f.name] = val
        return d

    def save(self, path: Path | None = None) -> None:
        path = Path(path or self.config_path)
        atomic_write_text(
            path,
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
            mode=0o600,
        )


def _compile_pat(p: str) -> re.Pattern[str]:
    try:
        return re.compile(p, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(p), re.IGNORECASE)


def _clean_bots(bots: Any) -> list[str]:
    """Валидация списка ботов: только list[str]; пустые и дубликаты удаляются,
    порядок сохраняется (обратная совместимость config.json)."""
    if bots is None:
        return []
    if not isinstance(bots, list) or not all(
            isinstance(b, str) for b in bots):
        raise ValueError("config.json: поле 'bots' должно быть списком строк "
                         "вида [\"@bot_username\", ...]")
    seen: set[str] = set()
    out: list[str] = []
    for raw in bots:
        norm = normalize_bot_username(raw)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        out.append(norm)
    return out


def normalize_bot_username(username: str) -> str:
    """Приводит любое написание к '@name' (нижний регистр)."""
    u = (username or "").strip()
    if not u:
        return ""
    m = re.search(r"(?:t\.me/|@(?:))([A-Za-z0-9_]{1,64})", u)
    if m and ("t.me/" in u or u.startswith("@")):
        return "@" + m.group(1).lower()
    if re.fullmatch(r"[A-Za-z0-9_]{1,64}", u):
        return "@" + u.lower()
    return u.lower()


def load_config(path: Path | str | None = None) -> Config:
    path = Path(path) if path else PACKAGE_ROOT / "config.json"
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            raise ValueError(f"Не удалось прочитать конфиг {path}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("Конфиг должен быть JSON-объектом")
    known = {f.name for f in fields(Config)}
    nullable_fields = {"custom_output_dir"}
    payload: dict[str, Any] = {}
    raw_profile = data.get("speed_profile")
    if isinstance(raw_profile, str):
        norm_profile = raw_profile.strip().lower()
        if norm_profile in SPEED_PROFILES:
            payload.update(SPEED_PROFILES[norm_profile])
            payload["speed_profile"] = norm_profile
    payload.update({
        k: v for k, v in data.items()
        if k in known and (v is not None or k in nullable_fields)
    })
    cfg = Config(**payload)
    cfg.root = path.parent
    return cfg


def save_config(cfg: Config, path: Path | None = None) -> None:
    cfg.save(path)


def load_manual_answers(path: Path | str | None = None) -> dict[str, Any]:
    path = Path(path) if path else PACKAGE_ROOT / "manual_answers.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}
