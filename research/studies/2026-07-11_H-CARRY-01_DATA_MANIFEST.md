# DATA MANIFEST — H-CARRY-01 (spot / perp / funding)

Статус: скачивание спота запущено 2026-07-11; перп и funding переиспользуются
из проверенного контура backtest_6y (их манифесты уже существуют и починены).

| серия | источник | глубина | манифест |
|---|---|---|---|
| spot 1ч BTC/ETH/SOL | Bybit v5 kline category=spot, чанки [start,end) по 1000 | BTC/ETH с 2021-07, SOL с 2022-01 (разведка 11.07) | backtest_6y/data/spot_manifest/{SYM}.json — каждый чанк: границы/retCode/n/время; дыры 1ч-сетки |
| perp 1ч BTC/ETH/SOL | ресемпл НАШИХ 30м из backtest_6y/data/klines (агрегация 2×30м → 1ч, только полные пары) | с 2020-04 | six_year DATA_MANIFEST (репарация 108/108, ошибок 0) |
| funding BTC/ETH/SOL | backtest_6y/data/funding (фактические settlement с ts) | с 2020-04 | six_year манифесты; кадентность фиксируется фактическим интервалом |

Правила: ошибка API ≠ пустой ответ (лог чанков); спот и перп НЕ смешиваются;
ресемпл перпа — в ядре с селфчеком границ (нет пары 30м-баров → часа нет).
Хранение: backtest_6y/data/spot/{SYM}.json.gz.
