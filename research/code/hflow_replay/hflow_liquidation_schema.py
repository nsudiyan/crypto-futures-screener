#!/usr/bin/env python3
"""Canonical liquidation adapter for H-FLOW research.

Never compare provider-specific ``side`` fields directly. Bybit V5 live data
labels the liquidated *position* (Sell = short liquidated); Tardis normalized
CSV labels the liquidation *order* (buy = short position liquidated).

The live collector's H-FLOW universe is USDT linear contracts. This adapter
rejects non-USDT rows rather than applying a meaningless ``amount * price``
conversion to inverse contracts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


class SchemaError(ValueError):
    """A source row cannot be safely interpreted as a linear liquidation."""


@dataclass(frozen=True)
class Liquidation:
    timestamp_ms: int
    received_ms: int | None
    symbol: str
    liquidated_position: str  # exactly ``short`` or ``long``
    notional_usdt: float
    source: str


def _position(source: str, side: str) -> str:
    if source == "bybit_live_v5":
        # Bybit V5 allLiquidation S is the position side.
        table = {"Sell": "short", "Buy": "long"}
    elif source == "tardis_normalized":
        # Tardis liquidation CSV side is the forced liquidation order side.
        table = {"buy": "short", "sell": "long"}
    else:
        raise SchemaError(f"unknown liquidation source: {source}")
    try:
        return table[side]
    except KeyError as exc:
        raise SchemaError(f"invalid {source} side: {side!r}") from exc


def _linear_usdt(symbol: str) -> str:
    symbol = str(symbol).upper()
    if not symbol.endswith("USDT"):
        raise SchemaError(f"not a Bybit USDT-linear instrument: {symbol}")
    return symbol


def from_bybit_live(row: Mapping[str, object]) -> Liquidation:
    """Adapt a raw row already emitted by flow_collector/collector.py."""
    symbol = _linear_usdt(str(row["s"]))
    return Liquidation(
        timestamp_ms=int(row["ts"]),
        received_ms=None,
        symbol=symbol,
        liquidated_position=_position("bybit_live_v5", str(row["side"])),
        notional_usdt=float(row["v"]) * float(row["p"]),
        source="bybit_live_v5",
    )


def from_tardis_csv(row: Mapping[str, object]) -> Liquidation:
    """Adapt a normalized Tardis liquidation CSV row (timestamps in µs)."""
    symbol = _linear_usdt(str(row["symbol"]))
    timestamp_us, local_timestamp_us = int(row["timestamp"]), int(row["local_timestamp"])
    if timestamp_us <= 0 or local_timestamp_us < timestamp_us:
        raise SchemaError("Tardis local_timestamp is not a valid as-of receipt time")
    return Liquidation(
        timestamp_ms=timestamp_us // 1_000,
        received_ms=local_timestamp_us // 1_000,
        symbol=symbol,
        liquidated_position=_position("tardis_normalized", str(row["side"])),
        notional_usdt=float(row["amount"]) * float(row["price"]),
        source="tardis_normalized",
    )


def _selfcheck() -> None:
    # Same economic event: a short gets liquidated and buys to close.
    live = from_bybit_live({"ts": 1_000, "s": "ABCUSDT", "side": "Sell", "v": 2, "p": 10})
    tardis = from_tardis_csv({
        "timestamp": 1_000_000, "local_timestamp": 1_100_000,
        "symbol": "ABCUSDT", "side": "buy", "amount": 2, "price": 10,
    })
    assert live.liquidated_position == tardis.liquidated_position == "short"
    assert live.notional_usdt == tardis.notional_usdt == 20.0
    assert from_bybit_live({"ts": 1, "s": "ABCUSDT", "side": "Buy", "v": 1, "p": 2}).liquidated_position == "long"
    assert from_tardis_csv({"timestamp": 1, "local_timestamp": 1, "symbol": "ABCUSDT", "side": "sell", "amount": 1, "price": 2}).liquidated_position == "long"
    try:
        from_tardis_csv({"timestamp": 1, "local_timestamp": 1, "symbol": "BTCUSD", "side": "buy", "amount": 1, "price": 2})
    except SchemaError:
        pass
    else:
        raise AssertionError("inverse contract must be rejected")
    try:
        from_tardis_csv({"timestamp": 2_000, "local_timestamp": 1_999, "symbol": "ABCUSDT", "side": "buy", "amount": 1, "price": 2})
    except SchemaError:
        pass
    else:
        raise AssertionError("future receipt time must be rejected")


if __name__ == "__main__":
    _selfcheck()
    print("H-FLOW liquidation schema self-check: OK")
