#!/usr/bin/env python3
"""H-FLOW historical FEATURE-ONLY replay (contract: PROMPT_FOR_CLAUDE_HFLOW_REPLAY_RU.md).

Answers exactly one question per (symbol, closed minute D):
    "Which as-of features and candidate flag were KNOWN at decision time D?"
It must NOT be able to answer "what happened to price afterwards". There is no
entry, exit, close-after-D, return, PnL, MFE/MAE, fee, funding-PnL, win-rate or
equity here — by construction (see ALLOWED_KEYS / FORBIDDEN_KEYS, enforced by the
independent verifier).

FROZEN AS-OF RULES (single clock, no look-ahead):
  * The only decision clock is `recv_ms = local_timestamp // 1000` (Tardis µs → ms).
    Exchange `timestamp` is NEVER used for availability or windowing.
  * A source row is visible at D iff `recv_ms <= D`.
  * Decision at each closed UTC minute: D = minute_start + 60_000 (minute close, ms).
  * Trailing windows are half-open-low / closed-high: (D - W, D].
      - 5-min canonical SHORT-liquidation notional: W = 300_000.
      - 1-min taker-buy share:                      W =  60_000.
  * Book: use the LAST book_snapshot_25 with recv_ms <= D ("as-of snapshot").
    a10 = Σ top-10 ask notional of THAT exact snapshot. Ratio denominator =
    median of the 15 most recent VALID a10 of snapshots received strictly before
    the as-of snapshot (all recv_ms <= D). No future update/snapshot ever enters.
  * OI/funding: last derivative_ticker row with recv_ms <= D; age = D - recv_ms.
  * Any gap, out-of-order receipt, duplicate, unknown/non-USDT unit or absence of
    a required snapshot marks the minute `excluded` with a reason — never zero.

Canonical liquidation mapping is delegated to the SHARED, SHA-pinned adapter
`hflow_liquidation_schema.py` (Tardis side=buy → short; Bybit Sell → short).
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
from bisect import bisect_right, bisect_left
from statistics import median
from pathlib import Path
from typing import Iterable

from hflow_liquidation_schema import SchemaError, from_tardis_csv

# ── frozen parameters (subject to Codex review, NOT tuned to any outcome) ──
MINUTE_MS = 60_000
LIQ_WINDOW_MS = 300_000            # 5 minutes
TAKER_WINDOW_MS = 60_000          # 1 minute
A10_HISTORY = 15                  # median over previous 15 valid a10 snapshots
BOOK_LEVELS = 10                  # top-10 notional
MAX_BOOK_STALE_MS = 5_000         # as-of book older than this ⇒ excluded (feed gap)
MAX_TICKER_STALE_MS = 60_000      # as-of OI/funding older than this ⇒ excluded (ticker feed gap)

# ── output schema guardrails (the verifier enforces these independently) ──
ALLOWED_KEYS = {
    "decision_ts", "symbol",
    "liq_short_notional_5m", "liq_short_count_5m", "liq_long_notional_5m",
    "taker_buy_share_1m", "taker_trade_count_1m", "taker_total_notional_1m",
    "a10_asof", "a10_prev_median", "a10_ratio", "a10_asof_recv_ms",
    "oi_value", "oi_asof_recv_ms", "oi_age_ms",
    "funding_rate", "funding_asof_recv_ms", "funding_age_ms", "funding_timestamp_us",
    "excluded", "exclusion_reason", "flags", "eligible", "candidate_ts",
}
FORBIDDEN_KEYS = {
    "entry", "exit", "close", "close_after_d", "price_after", "return", "ret",
    "pnl", "mfe", "mae", "fee", "fees", "funding_pnl", "win", "winrate",
    "win_rate", "hit_rate", "equity", "outcome", "exit_price", "entry_price",
}
EXCLUSION_REASONS = {
    "window_before_data_start", "window_after_data_end", "no_book_asof",
    "insufficient_book_history", "stale_book", "no_ticker_asof", "stale_ticker",
    "duplicate_row", "order_conflict", "unknown_unit",
}


def _rows(path: str | Path) -> Iterable[dict]:
    op = gzip.open if str(path).endswith(".gz") else open
    with op(path, "rt", newline="") as fh:
        yield from csv.DictReader(fh)


def recv_ms_of(row: dict) -> int:
    """The single as-of clock: local receipt time in ms. Rejects future receipt."""
    ts, local = int(row["timestamp"]), int(row["local_timestamp"])
    if ts <= 0 or local < ts:
        raise SchemaError("local_timestamp precedes exchange timestamp")
    return local // 1000


def _guarded_recv(row: dict, invalid: set) -> int | None:
    """recv_ms, or None (recording an integrity taint) for a malformed local<ts row.
    Accepted samples never hit this (the gate rejects such files), but a single bad
    row must taint its minute, not crash the replay."""
    try:
        return recv_ms_of(row)
    except (SchemaError, KeyError, TypeError, ValueError):
        try:
            invalid.add(int(row["timestamp"]) // 1000)
        except (KeyError, TypeError, ValueError):
            pass
        return None


def _integrity_scan(recv_list: list[int], full_rows: list[tuple]) -> tuple[set[int], set[int]]:
    """Return (dup_recv_ms, order_conflict_recv_ms). recv_list is file order."""
    dup, conflict, seen = set(), set(), set()
    prev = None
    for rm, key in zip(recv_list, full_rows):
        if prev is not None and rm < prev:
            conflict.add(rm)               # out of receipt order
        if key in seen:
            dup.add(rm)                     # exact duplicate row
        seen.add(key)
        prev = rm
    return dup, conflict


# ── book: precompute per-snapshot a10, keep receipt order ──
def load_book(path: str | Path, symbol: str) -> dict:
    recv, a10, valid, keys, invalid = [], [], [], [], set()
    for r in _rows(path):
        if str(r["symbol"]).upper() != symbol:
            continue
        rm = _guarded_recv(r, invalid)
        if rm is None:
            continue
        try:
            ask = sum(float(r[f"asks[{i}].price"]) * float(r[f"asks[{i}].amount"])
                      for i in range(BOOK_LEVELS))
            ok = ask > 0
        except (KeyError, TypeError, ValueError):
            ask, ok = None, False
        recv.append(rm); a10.append(ask); valid.append(ok)
        keys.append(int(r["local_timestamp"]))     # unique receipt µs = snapshot identity
    dup, conflict = _integrity_scan(recv, keys)
    # stable sort by recv (Tardis is already sorted; keep index for as-of walk)
    order = sorted(range(len(recv)), key=lambda i: recv[i])
    return {"recv": [recv[i] for i in order], "a10": [a10[i] for i in order],
            "valid": [valid[i] for i in order], "dup": dup, "conflict": conflict,
            "invalid": invalid,
            "data_min": min(recv) if recv else None, "data_max": max(recv) if recv else None}


def load_liq(path: str | Path, symbol: str) -> dict:
    recv, short_n, long_n, keys, invalid, unknown = [], [], [], [], set(), set()
    for r in _rows(path):
        if str(r["symbol"]).upper() != symbol:
            continue                            # different symbol / inverse: not our stream
        rm = _guarded_recv(r, invalid)
        if rm is None:
            continue
        try:
            ev = from_tardis_csv(r)            # canonical: buy→short, sell→long, USDT-only
        except SchemaError:
            unknown.add(rm); continue          # malformed side/unit on OUR USDT symbol ⇒ taint
        if ev.notional_usdt <= 0:
            unknown.add(rm); continue          # non-positive notional ⇒ taint, never zero-fill
        recv.append(rm)
        short_n.append(ev.notional_usdt if ev.liquidated_position == "short" else 0.0)
        long_n.append(ev.notional_usdt if ev.liquidated_position == "long" else 0.0)
        keys.append(r.get("id") or tuple(sorted(r.items())))   # true-dup key
    dup, conflict = _integrity_scan(recv, keys)
    order = sorted(range(len(recv)), key=lambda i: recv[i])
    return {"recv": [recv[i] for i in order], "short": [short_n[i] for i in order],
            "long": [long_n[i] for i in order], "dup": dup, "conflict": conflict,
            "invalid": invalid, "unknown": unknown,
            "data_min": min(recv) if recv else None, "data_max": max(recv) if recv else None}


def load_trades(path: str | Path, symbol: str) -> dict:
    recv, buy_n, sell_n, keys, unknown, invalid = [], [], [], [], set(), set()
    for r in _rows(path):
        if str(r["symbol"]).upper() != symbol:
            continue
        rm = _guarded_recv(r, invalid)
        if rm is None:
            continue
        if not str(r["symbol"]).upper().endswith("USDT"):
            unknown.add(rm); continue
        notion = float(r["amount"]) * float(r["price"])
        side = r["side"]
        if side == "buy":
            buy_n.append(notion); sell_n.append(0.0)
        elif side == "sell":
            buy_n.append(0.0); sell_n.append(notion)
        else:
            unknown.add(rm); continue
        recv.append(rm)
        keys.append(r.get("id") or tuple(sorted(r.items())))   # true-dup key
    dup, conflict = _integrity_scan(recv, keys)
    order = sorted(range(len(recv)), key=lambda i: recv[i])
    return {"recv": [recv[i] for i in order], "buy": [buy_n[i] for i in order],
            "sell": [sell_n[i] for i in order], "dup": dup, "conflict": conflict,
            "unknown": unknown, "invalid": invalid,
            "data_min": min(recv) if recv else None, "data_max": max(recv) if recv else None}


def load_ticker(path: str | Path, symbol: str) -> dict:
    recv, oi, fr, ft, keys, invalid = [], [], [], [], [], set()
    for r in _rows(path):
        if str(r["symbol"]).upper() != symbol:
            continue
        rm = _guarded_recv(r, invalid)          # malformed local<ts ⇒ taint, never crash
        if rm is None:
            continue
        recv.append(rm)
        oi.append(float(r["open_interest"]) if r.get("open_interest") not in (None, "") else None)
        fr.append(float(r["funding_rate"]) if r.get("funding_rate") not in (None, "") else None)
        ft.append(int(r["funding_timestamp"]) if r.get("funding_timestamp") not in (None, "") else None)
        keys.append(int(r["local_timestamp"]))  # unique receipt µs = ticker-row identity
    dup, conflict = _integrity_scan(recv, keys)  # ticker is a required as-of input ⇒ must be checked
    order = sorted(range(len(recv)), key=lambda i: recv[i])
    return {"recv": [recv[i] for i in order], "oi": [oi[i] for i in order],
            "fr": [fr[i] for i in order], "ft": [ft[i] for i in order],
            "dup": dup, "conflict": conflict, "invalid": invalid,
            "data_min": min(recv) if recv else None, "data_max": max(recv) if recv else None}


def _window_overlaps(tainted: set[int], lo: int, hi: int) -> bool:
    return any(lo < t <= hi for t in tainted)


def replay_minute(D: int, symbol: str, book: dict, liq: dict, trades: dict, ticker: dict) -> dict:
    """Compute the as-of feature row for the minute closing at D. Pure function."""
    row = {"decision_ts": D, "symbol": symbol, "flags": []}
    excl = None

    # coverage: LOW end needs every feed (incl. the sparse liq feed) to have started;
    # HIGH end gates on the CONTINUOUS feeds (book/trades/ticker) — a liquidation
    # tail-absence while those are live is a genuine zero, not a gap. NB: a
    # liquidation-feed-SPECIFIC outage cannot be told apart from genuine zero in
    # historical data alone (documented limitation; the live pipeline cross-checks
    # its own gap manifest).
    dmins = [book["data_min"], liq["data_min"], trades["data_min"], ticker["data_min"]]
    earliest = max(dmins) if all(x is not None for x in dmins) else None
    cont_max = [book["data_max"], trades["data_max"], ticker["data_max"]]
    latest = min(cont_max) if all(x is not None for x in cont_max) else None
    if earliest is None or (D - LIQ_WINDOW_MS) < earliest:
        excl = "window_before_data_start"
    elif latest is None or D > latest:
        excl = "window_after_data_end"

    # integrity taint in any relevant window ⇒ exclude (ticker gated on its staleness window)
    if excl is None:
        for s, lo in ((liq, D - LIQ_WINDOW_MS), (trades, D - TAKER_WINDOW_MS),
                      (book, D - LIQ_WINDOW_MS), (ticker, D - MAX_TICKER_STALE_MS)):
            if _window_overlaps(s.get("dup", set()), lo, D):
                excl = "duplicate_row"; break
            if _window_overlaps(s.get("conflict", set()), lo, D) or _window_overlaps(s.get("invalid", set()), lo, D):
                excl = "order_conflict"; break
        if excl is None and (_window_overlaps(trades.get("unknown", set()), D - TAKER_WINDOW_MS, D)
                             or _window_overlaps(liq.get("unknown", set()), D - LIQ_WINDOW_MS, D)):
            excl = "unknown_unit"

    # ── liquidation 5m (short, canonical) — genuine 0.0 is a fact, not a gap ──
    if excl is None:
        lo, hi = D - LIQ_WINDOW_MS, D
        i0 = bisect_right(liq["recv"], lo)
        i1 = bisect_right(liq["recv"], hi)
        sn = sum(liq["short"][i0:i1]); ln = sum(liq["long"][i0:i1])
        cnt = sum(1 for x in liq["short"][i0:i1] if x > 0)
        row["liq_short_notional_5m"] = round(sn, 6)
        row["liq_short_count_5m"] = cnt
        row["liq_long_notional_5m"] = round(ln, 6)
        if sn == 0.0:
            row["flags"].append("zero_short_liq")

    # ── taker-buy share 1m (notional) ──
    if excl is None:
        lo, hi = D - TAKER_WINDOW_MS, D
        i0 = bisect_right(trades["recv"], lo)
        i1 = bisect_right(trades["recv"], hi)
        bn = sum(trades["buy"][i0:i1]); sen = sum(trades["sell"][i0:i1])
        tot = bn + sen
        row["taker_trade_count_1m"] = i1 - i0
        row["taker_total_notional_1m"] = round(tot, 6)
        if tot > 0:
            row["taker_buy_share_1m"] = round(bn / tot, 8)
        else:
            row["taker_buy_share_1m"] = None
            row["flags"].append("no_taker_flow")

    # ── a10 as-of + ratio to median of previous 15 valid ──
    if excl is None:
        k = bisect_right(book["recv"], D) - 1        # last snapshot recv_ms <= D
        if k < 0:
            excl = "no_book_asof"
        elif not book["valid"][k]:
            excl = "no_book_asof"                     # as-of snapshot itself unusable
        elif (D - book["recv"][k]) > MAX_BOOK_STALE_MS:
            excl = "stale_book"
        else:
            prev, j = [], k - 1          # 15 most-recent VALID prior a10 (early-stop)
            while j >= 0 and len(prev) < A10_HISTORY:
                if book["valid"][j]:
                    prev.append(book["a10"][j])
                j -= 1
            if len(prev) < A10_HISTORY:
                excl = "insufficient_book_history"
            else:
                a10 = book["a10"][k]
                med = median(prev)        # order-independent
                row["a10_asof"] = round(a10, 6)
                row["a10_asof_recv_ms"] = book["recv"][k]
                row["a10_prev_median"] = round(med, 6)
                row["a10_ratio"] = round(a10 / med, 8) if med > 0 else None
                if med <= 0:
                    excl = "no_book_asof"

    # ── OI / funding as-of (with staleness gate, mirroring the book feed) ──
    if excl is None:
        j = bisect_right(ticker["recv"], D) - 1
        if j < 0:
            excl = "no_ticker_asof"
        elif (D - ticker["recv"][j]) > MAX_TICKER_STALE_MS:
            excl = "stale_ticker"                 # ticker feed gap ⇒ exclude, don't carry stale value
        elif ticker["oi"][j] is None or ticker["fr"][j] is None:
            excl = "no_ticker_asof"
        else:
            row["oi_value"] = ticker["oi"][j]
            row["oi_asof_recv_ms"] = ticker["recv"][j]
            row["oi_age_ms"] = D - ticker["recv"][j]
            row["funding_rate"] = ticker["fr"][j]
            row["funding_asof_recv_ms"] = ticker["recv"][j]
            row["funding_age_ms"] = D - ticker["recv"][j]
            row["funding_timestamp_us"] = ticker["ft"][j]

    # ── finalize ──
    if excl is not None:
        # canonical excluded row: FIXED 7-key set, zero partial-feature leakage
        return {"decision_ts": D, "symbol": symbol, "flags": [],
                "excluded": True, "exclusion_reason": excl,
                "eligible": False, "candidate_ts": None}
    # non-excluded ⇒ every feature block ran ⇒ full 24-key set is present
    row["excluded"] = False
    row["exclusion_reason"] = None
    # eligible = complete trustworthy as-of vector (NO trigger threshold — that is
    # deferred to the separate outcome-prereg; here a candidate = full clean vector)
    row["eligible"] = (row["taker_buy_share_1m"] is not None
                       and row["a10_ratio"] is not None
                       and row["oi_value"] is not None
                       and row["funding_rate"] is not None)
    row["candidate_ts"] = D if row["eligible"] else None
    return row


def run(liq_path, trades_path, book_path, ticker_path, symbol="BTCUSDT",
        d_start=None, d_end=None) -> Iterable[dict]:
    symbol = symbol.upper()
    book = load_book(book_path, symbol)
    liq = load_liq(liq_path, symbol)
    trades = load_trades(trades_path, symbol)
    ticker = load_ticker(ticker_path, symbol)
    mins = [x for x in (book["data_min"], liq["data_min"], trades["data_min"], ticker["data_min"])
            if x is not None]
    maxs = [x for x in (book["data_max"], liq["data_max"], trades["data_max"], ticker["data_max"])
            if x is not None]
    if not mins:
        return
    lo = d_start if d_start is not None else ((min(mins) // MINUTE_MS) + 1) * MINUTE_MS
    hi = d_end if d_end is not None else (max(maxs) // MINUTE_MS) * MINUTE_MS
    D = lo
    while D <= hi:
        yield replay_minute(D, symbol, book, liq, trades, ticker)
        D += MINUTE_MS


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--liquidations", required=True)
    ap.add_argument("--trades", required=True)
    ap.add_argument("--book25", required=True)
    ap.add_argument("--ticker", required=True)
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    n, elig, exc = 0, 0, {}
    with open(a.out, "w") as fh:
        for r in run(a.liquidations, a.trades, a.book25, a.ticker, a.symbol):
            bad = set(r) - ALLOWED_KEYS
            assert not bad, f"forbidden/unknown output key(s): {bad}"
            fh.write(json.dumps(r, sort_keys=True) + "\n")
            n += 1
            elig += int(r["eligible"])
            if r["excluded"]:
                exc[r["exclusion_reason"]] = exc.get(r["exclusion_reason"], 0) + 1
    print(json.dumps({"minutes": n, "eligible": elig, "excluded_by_reason": exc,
                      "symbol": a.symbol}, sort_keys=True))
    print("NO OUTCOMES OR PNL WERE OPENED")


if __name__ == "__main__":
    main()
