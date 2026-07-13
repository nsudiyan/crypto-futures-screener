#!/usr/bin/env python3
"""INDEPENDENT verifier for the H-FLOW feature replay — chronological FOLD.

Architecturally independent of the engine (Codex review 2026-07-11, remediation #2):
it does NOT import `hflow_replay`, uses NONE of its loaders, and uses NO bisect /
sorted-array as-of lookup. Instead it merges all raw rows into a single receipt-time
event stream, interleaves minute-close markers, and processes them in ONE forward
fold — maintaining sliding-window deques (evicted as D advances) and running as-of
state (last book / last ticker / last-16 valid a10). At each minute close it emits
the feature row and compares to the replay's output.

Output-identity (remediation #1): rejects duplicate / non-monotonic / missing / extra
decision timestamps, compares EVERY emitted key and value (float tolerance),
independently derives and compares `flags`, and rejects any unexpected extra or
missing key on every row.

It MAY import the shared, SHA-pinned canonical liquidation adapter (input under test).
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
from collections import deque
from statistics import median

from hflow_liquidation_schema import SchemaError, from_tardis_csv

MIN = 60_000
LIQ_W = 300_000
TAKER_W = 60_000
HIST = 15
LEVELS = 10
BOOK_STALE = 5_000
TICK_STALE = 60_000
TOL = 1e-6

ALLOWED = {
    "decision_ts", "symbol", "liq_short_notional_5m", "liq_short_count_5m",
    "liq_long_notional_5m", "taker_buy_share_1m", "taker_trade_count_1m",
    "taker_total_notional_1m", "a10_asof", "a10_prev_median", "a10_ratio",
    "a10_asof_recv_ms", "oi_value", "oi_asof_recv_ms", "oi_age_ms", "funding_rate",
    "funding_asof_recv_ms", "funding_age_ms", "funding_timestamp_us", "excluded",
    "exclusion_reason", "flags", "eligible", "candidate_ts",
}
FORBIDDEN = {"entry", "exit", "close", "return", "ret", "pnl", "mfe", "mae", "fee",
             "fees", "funding_pnl", "win", "winrate", "win_rate", "hit_rate",
             "equity", "outcome", "exit_price", "entry_price", "price_after"}


def _raw(path):
    op = gzip.open if str(path).endswith(".gz") else open
    with op(path, "rt", newline="") as fh:
        yield from csv.DictReader(fh)


def scan(path, sym, kind):
    """Own parse of one stream, in FILE order: build events + integrity taints + bounds.
    Returns (events:list[(recv,payload)], taint:dict[set], dmin, dmax)."""
    events, dup, conf, inval, unknown = [], set(), set(), set(), set()
    seen, prev = set(), None
    for r in _raw(path):
        if str(r["symbol"]).upper() != sym:
            continue
        try:
            ts, lo = int(r["timestamp"]), int(r["local_timestamp"])
            if ts <= 0 or lo < ts:
                raise ValueError
            recv = lo // 1000
        except (KeyError, TypeError, ValueError):
            try:
                inval.add(int(r["timestamp"]) // 1000)
            except (KeyError, TypeError, ValueError):
                pass
            continue
        if prev is not None and recv < prev:
            conf.add(recv)
        prev = recv
        key = int(r["local_timestamp"]) if kind in ("book", "ticker") \
            else (r.get("id") or tuple(sorted(r.items())))
        if key in seen:
            dup.add(recv)
        seen.add(key)
        if kind == "book":
            try:
                a = sum(float(r[f"asks[{i}].price"]) * float(r[f"asks[{i}].amount"]) for i in range(LEVELS))
                a = a if a > 0 else None
            except (KeyError, TypeError, ValueError):
                a = None
            events.append((recv, ("book", a)))
        elif kind == "liq":
            try:
                ev = from_tardis_csv(r)
            except SchemaError:
                unknown.add(recv); continue
            if ev.notional_usdt <= 0:
                unknown.add(recv); continue
            events.append((recv, ("liq", ev.liquidated_position, ev.notional_usdt)))
        elif kind == "trades":
            side = r["side"]
            if side not in ("buy", "sell"):
                unknown.add(recv); continue
            events.append((recv, ("trade", side, float(r["amount"]) * float(r["price"]))))
        else:  # ticker
            g = lambda c: (float(r[c]) if r.get(c) not in (None, "") else None)
            ft = int(r["funding_timestamp"]) if r.get("funding_timestamp") not in (None, "") else None
            events.append((recv, ("ticker", g("open_interest"), g("funding_rate"), ft)))
    dmin = min((e[0] for e in events), default=None)
    dmax = max((e[0] for e in events), default=None)
    return events, {"dup": dup, "conf": conf, "inval": inval, "unknown": unknown}, dmin, dmax


def _excl(D, sym, reason):
    return {"decision_ts": D, "symbol": sym, "flags": [], "excluded": True,
            "exclusion_reason": reason, "eligible": False, "candidate_ts": None}


def build_fold(liq_p, tr_p, bk_p, tk_p, sym):
    sym = sym.upper()
    ev_l, T_l, lmin, lmax = scan(liq_p, sym, "liq")
    ev_t, T_t, tmin, tmax = scan(tr_p, sym, "trades")
    ev_b, T_b, bmin, bmax = scan(bk_p, sym, "book")
    ev_k, T_k, kmin, kmax = scan(tk_p, sym, "ticker")
    T = {"liq": T_l, "trades": T_t, "book": T_b, "ticker": T_k}
    dmins = [bmin, lmin, tmin, kmin]
    if any(x is None for x in dmins):
        return {}, []
    earliest = max(dmins)
    latest = min(x for x in (bmax, tmax, kmax) if x is not None)  # continuous feeds
    lo = ((min(dmins) // MIN) + 1) * MIN
    hi = (max(bmax, lmax, tmax, kmax) // MIN) * MIN
    # merge all events + minute markers; at equal recv, events (0) precede marker (1)
    stream = ev_l + ev_t + ev_b + ev_k + [(D, ("MINUTE",)) for D in range(lo, hi + 1, MIN)]
    stream.sort(key=lambda e: (e[0], 1 if e[1][0] == "MINUTE" else 0))

    liq_win, tr_win = deque(), deque()
    valid_a10 = deque(maxlen=HIST + 1)
    last_book = last_tk = None
    rows = {}
    order = []
    for recv, p in stream:
        kind = p[0]
        if kind == "book":
            last_book = (recv, p[1])
            if p[1] is not None:
                valid_a10.append((recv, p[1]))
        elif kind == "liq":
            liq_win.append((recv, p[1], p[2]))
        elif kind == "trade":
            tr_win.append((recv, p[1], p[2]))
        elif kind == "ticker":
            last_tk = (recv, p[1], p[2], p[3])
        else:  # MINUTE close D
            D = recv
            while liq_win and liq_win[0][0] <= D - LIQ_W:
                liq_win.popleft()
            while tr_win and tr_win[0][0] <= D - TAKER_W:
                tr_win.popleft()
            row = _emit(D, sym, liq_win, tr_win, last_book, valid_a10, last_tk, T, earliest, latest)
            rows[D] = row; order.append(D)
    return rows, order


def _emit(D, sym, liq_win, tr_win, last_book, valid_a10, last_tk, T, earliest, latest):
    if earliest is None or (D - LIQ_W) < earliest:
        return _excl(D, sym, "window_before_data_start")
    if latest is None or D > latest:
        return _excl(D, sym, "window_after_data_end")
    ov = lambda s, lo: any(lo < t <= D for t in s)
    for kind, lo in (("liq", D - LIQ_W), ("trades", D - TAKER_W),
                     ("book", D - LIQ_W), ("ticker", D - TICK_STALE)):
        if ov(T[kind]["dup"], lo):
            return _excl(D, sym, "duplicate_row")
        if ov(T[kind]["conf"], lo) or ov(T[kind]["inval"], lo):
            return _excl(D, sym, "order_conflict")
    if ov(T["trades"]["unknown"], D - TAKER_W) or ov(T["liq"]["unknown"], D - LIQ_W):
        return _excl(D, sym, "unknown_unit")

    flags = []
    sn = sum(n for _, pos, n in liq_win if pos == "short")
    ln = sum(n for _, pos, n in liq_win if pos == "long")
    cnt = sum(1 for _, pos, n in liq_win if pos == "short")
    row = {"decision_ts": D, "symbol": sym, "flags": flags,
           "liq_short_notional_5m": round(sn, 6), "liq_short_count_5m": cnt,
           "liq_long_notional_5m": round(ln, 6)}
    if sn == 0.0:
        flags.append("zero_short_liq")

    bn = sum(n for _, side, n in tr_win if side == "buy")
    tot = sum(n for _, _, n in tr_win)
    row["taker_trade_count_1m"] = len(tr_win)
    row["taker_total_notional_1m"] = round(tot, 6)
    row["taker_buy_share_1m"] = round(bn / tot, 8) if tot > 0 else None
    if tot == 0:
        flags.append("no_taker_flow")

    if last_book is None or last_book[1] is None:
        return _excl(D, sym, "no_book_asof")
    if D - last_book[0] > BOOK_STALE:
        return _excl(D, sym, "stale_book")
    va = list(valid_a10)
    if not va or va[-1][0] != last_book[0]:
        return _excl(D, sym, "no_book_asof")
    prev = [a for _, a in va[:-1]]
    if len(prev) < HIST:
        return _excl(D, sym, "insufficient_book_history")
    med = median(prev[-HIST:])
    if med <= 0:
        return _excl(D, sym, "no_book_asof")
    row["a10_asof"] = round(last_book[1], 6)
    row["a10_asof_recv_ms"] = last_book[0]
    row["a10_prev_median"] = round(med, 6)
    row["a10_ratio"] = round(last_book[1] / med, 8)

    if last_tk is None:
        return _excl(D, sym, "no_ticker_asof")
    if D - last_tk[0] > TICK_STALE:
        return _excl(D, sym, "stale_ticker")
    if last_tk[1] is None or last_tk[2] is None:
        return _excl(D, sym, "no_ticker_asof")
    row["oi_value"] = last_tk[1]; row["oi_asof_recv_ms"] = last_tk[0]; row["oi_age_ms"] = D - last_tk[0]
    row["funding_rate"] = last_tk[2]; row["funding_asof_recv_ms"] = last_tk[0]
    row["funding_age_ms"] = D - last_tk[0]; row["funding_timestamp_us"] = last_tk[3]
    row["excluded"] = False; row["exclusion_reason"] = None
    row["eligible"] = (row["taker_buy_share_1m"] is not None and row["a10_ratio"] is not None
                       and row["oi_value"] is not None and row["funding_rate"] is not None)
    row["candidate_ts"] = D if row["eligible"] else None
    return row


def _cmp(x, y):
    if isinstance(x, float) or isinstance(y, float):
        if x is None or y is None:
            return x == y
        return abs(x - y) <= TOL
    return x == y


def verify(replay_jsonl, liq_p, tr_p, bk_p, tk_p, sym="BTCUSDT"):
    fold_rows, fold_order = build_fold(liq_p, tr_p, bk_p, tk_p, sym)
    replay = [json.loads(l) for l in open(replay_jsonl)]
    fails = []
    rts = [r["decision_ts"] for r in replay]
    # decision_ts must be strictly increasing by exactly one minute (no dup/gap/reorder)
    for i in range(1, len(rts)):
        if rts[i] <= rts[i - 1]:
            fails.append(("nonmonotonic_or_duplicate_decision_ts", rts[i - 1], rts[i]))
        elif rts[i] - rts[i - 1] != MIN:
            fails.append(("gap_in_decision_ts", rts[i - 1], rts[i]))
    # exact set equality vs the independently-derived fold grid
    miss = sorted(set(fold_order) - set(rts))[:10]
    extra = sorted(set(rts) - set(fold_order))[:10]
    if miss:
        fails.append(("missing_minutes", miss, None))
    if extra:
        fails.append(("extra_minutes", extra, None))
    # per-row full identity
    for r in replay:
        D = r["decision_ts"]
        bad = (set(r) - ALLOWED) | (set(r) & FORBIDDEN)
        if bad:
            fails.append(("forbidden_or_unknown_key", D, sorted(bad)))
        mine = fold_rows.get(D)
        if mine is None:
            fails.append(("replay_minute_absent_from_fold", D, None)); continue
        if set(r) != set(mine):
            fails.append(("key_set_mismatch", D, (sorted(set(mine) - set(r)), sorted(set(r) - set(mine)))))
            continue
        for k in mine:
            if k == "flags":
                if sorted(r.get("flags", [])) != sorted(mine["flags"]):
                    fails.append(("flags_mismatch", D, (mine["flags"], r.get("flags"))))
            elif not _cmp(mine[k], r.get(k)):
                fails.append(("value_mismatch", D, (k, mine[k], r.get(k))))
    return {"checked": len(fold_order), "replay_rows": len(replay),
            "fail_count": len(fails), "fails": fails[:40]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--replay", required=True)
    ap.add_argument("--liquidations", required=True)
    ap.add_argument("--trades", required=True)
    ap.add_argument("--book25", required=True)
    ap.add_argument("--ticker", required=True)
    ap.add_argument("--symbol", default="BTCUSDT")
    a = ap.parse_args()
    res = verify(a.replay, a.liquidations, a.trades, a.book25, a.ticker, a.symbol)
    print(json.dumps({k: v for k, v in res.items() if k != "fails"}, sort_keys=True))
    if res["fail_count"]:
        for f in res["fails"]:
            print("FAIL", f)
        print("VERIFIER: DIVERGENCE — replay NOT independently reproduced")
        raise SystemExit(1)
    print("VERIFIER: PASS — replay independently reproduced by chronological fold, full key identity")
    print("NO OUTCOMES OR PNL WERE OPENED")


if __name__ == "__main__":
    main()
