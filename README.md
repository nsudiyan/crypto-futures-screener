# Crypto Futures Screener & Alert Bot

Скринер бессрочных фьючерсов **Bybit** с детекцией торговых сетапов, AI-фильтром на базе Claude, трекингом ликвидаций, чтением сигнальных Telegram-каналов и интерактивными алертами в Telegram.

> ⚠️ **Дисклеймер.** Это исследовательский / образовательный инструмент. Он **не** даёт финансовых советов и **не** является готовой прибыльной стратегией. Торговля фьючерсами с плечом сопряжена с высоким риском полной потери депозита. Используй на свой страх и риск. Внутренние аудиты в репозитории (`*_AUDIT*.md`, `backtests/*_REPORT.md`) честно описывают слабые места и то, что устойчивый эдж **не доказан** — читай их перед тем, как доверять сигналам.

> 📊 **Обновление (июль 2026):** инструмент прошёл серию жёстких предрегистрированных
> проверок на реальный торговый эдж. Итог честный — **5 гипотез, все `KILLED`:
> торгуемого преимущества после издержек пока не найдено.** Полный прозрачный
> отчёт с цифрами, методологией и выводами: **[`RESEARCH_LOG_2026-07.md`](RESEARCH_LOG_2026-07.md)**.

### Полный исследовательский снимок для ревью

Актуальный безопасный пакет Pulse (включая проваленные гипотезы, prereg,
results, аудиты, новые H-FLOW/X-ARB контуры и проверяющий код) находится в
[`research/pulse_research/README.md`](research/pulse_research/README.md).
Отдельные исходники и датированные документы лежат в
[`research/code/`](research/code/) и [`research/studies/`](research/studies/).

В пакет намеренно не входят сырые свечные архивы, runtime-логи, базы,
токены, серверные доступы и приватная конфигурация каналов.

---

## Что умеет

- **Скринер сетапов** (`screener.py`) — Bybit V5 public API: funding rate, OI-дивергенция, FVG / Order Blocks, sweeps ликвидности, CVD, мультитаймфрейм-структура. Скоринг и грейдинг кандидатов.
- **Детектор пампов** (`pump_detector.py`) и **рагов/дампов** (`rug_detector.py`).
- **Трекер ликвидаций** (`liquidation_tracker.py`) — WebSocket-поток, агрегация в SQLite.
- **AI-фильтр в реальном времени** (`claude_realtime_filter.py`, `claude_analyst.py`, `chart_analyzer.py`) — Claude оценивает сетап / размечает график перед алертом.
- **Чтение Telegram-каналов** (`channel_reader.py`) — парсинг сигнальных каналов (Telethon / MTProto).
- **Telegram-бот** (`telegram_bot.py`, `telegram_alerts.py`) — кнопочные алерты, логирование сделок, команды.
- **Веб-дашборд** (`web_dashboard.py` + `dashboard_alpha7.html`) — статус демонов, лента сигналов, винрейт на реальных данных.
- **Учёт исходов** (`outcome_tracker.py`, `reject_tracker.py`) — резолв сделок, контрфакты по отклонённым сигналам, аналитика.
- **Бэктест** (`backtester.py`, каталог `backtests/`).

Подробная карта системы — в `КАРТА_ПРОЕКТА.md` и `СХЕМА_системы.html`. Текущий статус — в `STATE.md`.

## Стек

- Python 3.11+ (тестировалось на macOS / Homebrew Python)
- Bybit V5 Public API (ключи **не** нужны для рыночных данных)
- Telegram Bot API + MTProto (Telethon)
- Anthropic Claude API (опционально — для AI-фильтра и анализа графиков)
- SQLite (хранение ликвидаций), JSON-файлы состояния

## Установка

```bash
git clone <URL-этого-репозитория>
cd crypto-futures-screener

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## Конфигурация

Все секреты — через переменные окружения / файл `.env` (он в `.gitignore` и **никогда не коммитится**).

```bash
cp .env.example .env
# заполни значения в .env
```

Минимум для алертов в Telegram:

| Переменная | Где взять |
|---|---|
| `TELEGRAM_BOT_TOKEN` | [@BotFather](https://t.me/BotFather) |
| `TELEGRAM_CHAT_ID` | [@userinfobot](https://t.me/userinfobot) |

Для чтения каналов (`channel_reader.py`): `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_SESSION_STRING` (получить: `python3 channel_reader.py setup`) — см. [my.telegram.org](https://my.telegram.org).

Для AI-фильтра / анализа графиков: `ANTHROPIC_API_KEY` ([console.anthropic.com](https://console.anthropic.com)).

Опциональные источники данных: `COINALYZE_API_KEY`, `CRYPTOPANIC_API_KEY`, `SOSOVALUE_API_KEY`, `LUNARCRUSH_API_KEY`, `ETHERSCAN_API_KEY`. Без них соответствующие фичи работают в ограниченном режиме.

## Запуск

Скрипты-обёртки сами подгружают `.env`. Путь к python в них — `/opt/homebrew/bin/python3`; поправь под свой интерпретатор (или активируй venv и вызывай скрипты напрямую).

```bash
./run_screener.sh        # скринер сетапов (top-50, min-score 35)
./run_liqtracker.sh      # трекер ликвидаций
./run_channelreader.sh   # чтение Telegram-каналов
./run_bot.sh             # Telegram-бот (демон) + boost_watcher
./run_dashboard.sh       # веб-дашборд
```

Прямой вызов скринера:

```bash
python3 screener.py --top-n 50 --min-score 35
```

На macOS демоны удобно держать под `launchd` (LaunchAgents). Примеры — в каталоге `archive/scanner_v1/`.

## Тесты

```bash
python3 -m pytest
```

## Структура

```
screener.py              главный скринер Bybit-фьючерсов
pump_detector.py         детектор пампов
rug_detector.py          детектор рагов/дампов
liquidation_tracker.py   WebSocket-трекер ликвидаций → SQLite
channel_reader.py        чтение сигнальных Telegram-каналов
telegram_bot.py          Telegram-бот (кнопки, команды, логи сделок)
telegram_alerts.py       формирование и отправка алертов
claude_realtime_filter.py  AI-фильтр сетапов (Claude)
chart_analyzer.py        AI-разметка графиков (Claude Vision)
web_dashboard.py         веб-дашборд (+ dashboard_alpha7.html)
outcome_tracker.py       учёт исходов сделок
reject_tracker.py        контрфакты по отклонённым сигналам
free_data.py             бесплатные источники (funding, OI, macro)
backtester.py            бэктест-движок
tests/                   pytest
backtests/               отчёты и датасеты бэктестов
*_AUDIT*.md              внутренние аудиты (слабые места — читать!)
```

## Лицензия

Лицензия не указана — по умолчанию все права защищены. Если хочешь разрешить переиспользование, добавь файл `LICENSE` (например, MIT).
