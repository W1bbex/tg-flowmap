<div align="center">

# tg-flowmap

**Инструмент статического (AST) и динамического (Telethon) анализа и сравнения Telegram-ботов.**

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Tests](https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/W1bbex/459f378489d53b17ac5961f94e7a5184/raw/tg-flowmap.json&style=for-the-badge)](https://github.com/W1bbex/tg-flowmap/actions/workflows/tests.yml)
[![License](https://img.shields.io/badge/License-MIT-22C55E?style=for-the-badge)](./LICENSE)

</div>

`tg-flowmap` строит граф экранов и переходов Telegram-бота без запуска исходного кода (SAST), обходит живой интерфейс доступного бота через Telethon (DAST) и формирует сравнительный отчёт с промптом для анализа UX.

## Возможности

- **SAST (статический AST-анализ).** Разбирает код ботов на `aiogram`, `pyTelegramBotAPI` (`telebot`) и `python-telegram-bot` без запуска и без внешних зависимостей. Помечает неполный разбор флагом `incomplete_coverage`.
- **Линтинг интерфейса.** Находит незарегистрированные команды (`ORPHAN_COMMAND`), команды без обработчиков (`GHOST_COMMAND`), экраны без возврата (`MISSING_BACK`), тупики (`DEAD_END`) и недостижимые обработчики (`DANGLING_HANDLER`), валидирует `icon_custom_emoji_id`.
- **DAST (Telethon-краулер).** Обходит живого бота по графу переходов с профилями скорости `safe` / `balanced` / `fast`, фильтром опасных действий и сохранением состояния в SQLite. Флаг `complete` отражает исчерпание очереди в пределах заданных лимитов.
- **Сравнение и экспорт для ИИ.** Сопоставляет два бота, формирует матрицу `output/comparison.md` и файл `output/llm_prompt.md`. Предупреждает о пропущенных файлах и неполных экспортах.

## Архитектура

| Слой | Назначение |
| :--- | :--- |
| `tg_flowmap/core/` | Модель графа (`BotMap`), метрики сравнения и генератор промптов (`llm_exporter.py`) |
| `tg_flowmap/sast/` | AST-парсер, безопасный вычислитель выражений без `eval()` и набор линтеров |
| `tg_flowmap/dast/` | Telethon-краулер, планировщик обхода, фильтр безопасности и SQLite-хранилище |
| `tg_flowmap/visualizer/` | Генерация автономных HTML5/SVG интерактивных карт |
| `tg_flowmap/cli.py`, `sast_output.py`, `compare_loader.py` | Команды CLI (`sast`, `dast`, `compare`) и экспорт отчётов |

Инварианты кодовой базы проверяются в CI: размер Python-модулей в `tg_flowmap/` ограничен `<= 500` LOC, цикломатическая сложность `C901 <= 10`, кросс-модульные приватные импорты запрещены.

## Быстрый старт

1. Установка из пакета или исходников:
   ```bash
   # Базовый режим (SAST, без внешних зависимостей)
   pip install tg-flowmap

   # С Telethon для DAST-обхода
   pip install "tg-flowmap[dast]"

   # Полный комплект (DAST + терминальное меню Rich/Questionary)
   pip install "tg-flowmap[full]"
   ```
2. Статический анализ своего бота (SAST):
   ```bash
   tg-flowmap sast path/to/my_bot
   ```
   Отчёт сохраняется в `output/my_bot_report.md`; флаги: `--html` (интерактивная карта), `--strict` (ненулевой код при ошибках), `-t`/`--token` (токен для загрузки эмодзи), `-o`/`--output` (каталог отчётов).
3. Обход живого бота (DAST):
   ```bash
   tg-flowmap dast @competitor_bot
   ```
   Результаты сохраняются в `output/competitor_bot/`. Дополнительные флаги: `--config`, `--speed`, `-o`/`--output`, `--allow-manual-answers`. Коды завершения: `1` при ошибке обхода или отсутствии результата, `130` при прерывании пользователем, `0` для `done`, `paused`, `limit_reached` и `skipped`. Автоподстановка из `manual_answers.json` выключена по умолчанию и включается флагом `allow_manual_answers: true`.
4. Сравнение двух ботов:
   ```bash
   tg-flowmap compare path/to/my_bot @competitor_bot
   ```
   Сохраняет `output/comparison.md` и `output/llm_prompt.md`. Если ни один файл проблемного источника разобрать не удалось, команда завершается с кодом `1`.
5. Интерактивный запуск:
   `python run.py` (Windows / Linux / macOS) или `run.bat` на Windows (поддерживает перетаскивание файла/папки бота). Пункт `[4]` строит карту встроенного примера `examples/sample_bot.py`.

## Пример вывода SAST

```text
============================================================
  TG-FLOWMAP — Telegram Bot Analyzer (SAST)
============================================================
Цель:              my_shop_bot
Всего экранов:     54
Всего кнопок:      41
Всего связей:      35
Непроверенных:     0
Клавиатур найдено: 31
Тупиков (Dead-end):0
Ошибок эмодзи:     0
Без кнопки Назад:  2
------------------------------------------------------------

НАЙДЕННЫЕ ДЕФЕКТЫ И ПРЕДУПРЕЖДЕНИЯ:
  1. [ORPHAN_COMMAND] Команда '/promo' объявлена в хэндлере, но отсутствует в 'set_my_commands'.
  2. [MISSING_BACK] В экране 'catalog:filter' нет кнопки возврата.
  3. [DANGLING_HANDLER] Обработчик 'admin_dump' определён в коде, но ни одна кнопка на него не ссылается.

Отчёт сохранён: output/my_shop_bot_report.md
JSON-структура сохранена: output/my_shop_bot_data.json
```

## Пример AI-промпта (`llm_prompt.md`)

```markdown
# Telegram Bot UX Benchmark: my_bot vs @competitor_bot

| Метрика | my_bot | @competitor_bot |
| :--- | :---: | :---: |
| Всего экранов | 14 | 32 |
| Всего кнопок | 28 | 64 |
| Тупиковые кнопки | 0 | 0 |
| Экраны без кнопки «Назад» | 0 | 2 |

[Структура экранов и кнопок обоих ботов...]
```

## Разработка и проверка

```bash
ruff check tg_flowmap run.py tests
mypy tg_flowmap run.py
pytest --cov=tg_flowmap --cov-fail-under=85
```

Тестовый набор покрывает SAST, DAST, фильтр безопасности, хранение состояния, коды завершения DAST и архитектурные границы.

## Лицензия

Проект распространяется под лицензией [MIT](./LICENSE).
