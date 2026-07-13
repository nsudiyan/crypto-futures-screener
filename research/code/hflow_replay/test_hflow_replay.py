#!/usr/bin/env python3
"""No-network tests for the H-FLOW feature replay + independent verifier.

Covers the six required checks from the contract:
  1) both liquidation semantics (Bybit Sell=short, Tardis buy=short);
  2) an event with local_timestamp > D is invisible at D;
  3) a book snapshot received after D never enters a10 / the median;
  4) inverse / non-USDT contract is rejected, not converted;
  5) duplicate and out-of-order (gap) receipt ⇒ minute excluded, not zero-filled;
  6) engine and verifier produce identical feature/candidate timestamps on a fixture.

Fixtures are generated in a temp dir; nothing touches the network or real data.
"""
from __future__ import annotations

import csv, gzip, json, os, tempfile

import hflow_replay as R
import hflow_verifier as V
from hflow_liquidation_schema import from_bybit_live, from_tardis_csv, SchemaError

US = 1_000_000
MIN_US = 60 * US


def _w(path, header, rows):
    with open(path, "w", newline="") as fh:
        wr = csv.writer(fh); wr.writerow(header)
        for r in rows:
            wr.writerow(r)


def build_fixture(dir_, *, extra_liq=None, dup_trade=False, ooo_trade=False,
                  late_book=False, ticker_dup=False, liq_bad_side=False):
    """~20 min of clean BTCUSDT data (µs), enough to clear 5m + 15-snapshot warm-up."""
    sym = "BTCUSDT"
    # minute-aligned base so fixture minutes line up with the replay's 60000ms grid
    base_ex = (1_700_000_000 * US // MIN_US) * MIN_US
    LAT = 200_000                           # 200 ms receipt latency (local = ex + LAT)
    def L(ex): return ex + LAT              # local_timestamp from exchange ts

    liq_h = ["exchange", "symbol", "timestamp", "local_timestamp", "side", "price", "amount"]
    tr_h = ["exchange", "symbol", "timestamp", "local_timestamp", "id", "side", "price", "amount"]
    bk_h = ["exchange", "symbol", "timestamp", "local_timestamp"] + \
        [f"asks[{i}].price" for i in range(10)] + [f"asks[{i}].amount" for i in range(10)]
    tk_h = ["exchange", "symbol", "timestamp", "local_timestamp",
            "funding_timestamp", "funding_rate", "open_interest", "last_price", "mark_price"]

    liq, tr, bk, tk = [], [], [], []
    N_MIN = 20
    for m in range(N_MIN):
        m0 = base_ex + m * MIN_US
        # book: 30 snapshots/min (2s apart) — realistic Tardis density, fresh at close
        for s in range(30):
            ex = m0 + s * 2 * US
            aprice = [100.0 + i for i in range(10)]
            aamt = [1.0] * 10
            a10 = sum(p * q for p, q in zip(aprice, aamt))   # constant = 1045.0
            r = ["bybit", sym, ex, L(ex)] + aprice + aamt
            bk.append(r)
        # trades: 3 buys of 10 notional + 1 sell of 10 → buy share 30/40 = 0.75
        for s, (side, amt) in enumerate([("buy", 1), ("buy", 1), ("buy", 1), ("sell", 1)]):
            ex = m0 + (s * 10 + 5) * US
            tr.append(["bybit", sym, ex, L(ex), f"t{m}_{s}", side, 10.0, amt])
        # one short liquidation (tardis side=buy) of notional 500 each minute
        ex = m0 + 30 * US
        liq.append(["bybit", sym, ex, L(ex), "buy", 100.0, 5.0])
        # ticker every 10s (realistic dense derivative_ticker feed)
        for s in range(6):
            ex = m0 + (s * 10 + 1) * US
            tk.append(["bybit", sym, ex, L(ex), base_ex, 0.0001, 1_000_000.0, 100.0, 100.0])

    if dup_trade:                            # TRUE duplicate: same trade id re-delivered (minute 18)
        ex = base_ex + 18 * MIN_US + 5 * US
        tr.append(["bybit", sym, ex, L(ex), "t18_0", "buy", 10.0, 1])   # id "t18_0" already exists
    if ooo_trade:                            # out-of-order RECEIPT in minute 17 (local>=ts, valid row,
        ex = base_ex + 17 * MIN_US + 10 * US  # but appended last ⇒ recv drops below prior file rows)
        tr.append(["bybit", sym, ex, ex + LAT, "t_ooo", "buy", 10.0, 1])
    if late_book:                            # snapshot received AFTER minute-19 close but ex before
        ex = base_ex + 19 * MIN_US - 1 * US
        local = base_ex + 19 * MIN_US + 30 * US       # received 30s after the close
        r = ["bybit", sym, ex, local] + [9999.0] * 10 + [1.0] * 10
        bk.append(r)
    if ticker_dup:                           # exact-duplicate ticker row (same local µs) in minute 18
        ex = base_ex + 18 * MIN_US + 1 * US
        tk.append(["bybit", sym, ex, L(ex), base_ex, 0.0001, 1_000_000.0, 100.0, 100.0])
    if liq_bad_side:                         # malformed USDT-linear liquidation (unknown side), minute 18
        ex = base_ex + 18 * MIN_US + 30 * US
        liq.append(["bybit", sym, ex, L(ex), "unknown", 100.0, 5.0])
    for spec in (extra_liq or []):
        liq.append(spec)

    p = {}
    for name, h, data in (("liq", liq_h, liq), ("trades", tr_h, tr),
                          ("book", bk_h, bk), ("ticker", tk_h, tk)):
        path = os.path.join(dir_, f"{name}.csv")
        _w(path, h, data)
        p[name] = path
    return p, base_ex


def test_1_both_liq_semantics():
    live = from_bybit_live({"ts": 1, "s": "ABCUSDT", "side": "Sell", "v": 2, "p": 10})
    tard = from_tardis_csv({"timestamp": 1, "local_timestamp": 2, "symbol": "ABCUSDT",
                            "side": "buy", "amount": 2, "price": 10})
    assert live.liquidated_position == tard.liquidated_position == "short"
    assert from_bybit_live({"ts": 1, "s": "ABCUSDT", "side": "Buy", "v": 1, "p": 2}).liquidated_position == "long"
    # replay picks up the tardis buy-liq as SHORT notional
    with tempfile.TemporaryDirectory() as d:
        p, base = build_fixture(d)
        rowsr = list(R.run(p["liq"], p["trades"], p["book"], p["ticker"]))
        elig = [r for r in rowsr if r["eligible"]]
        assert elig and all(r["liq_short_notional_5m"] > 0 for r in elig[3:]), "short liq not counted"
    print("  ✓ 1 both liquidation semantics")


def test_2_future_local_ts_invisible():
    with tempfile.TemporaryDirectory() as d:
        # add a HUGE short liq whose local_timestamp is AFTER the decision minute close
        base = (1_700_000_000 * US // MIN_US) * MIN_US
        # decision minute m=10 closes at exchange base + 11*MIN; put liq received 30s later
        future_liq = ["bybit", "BTCUSDT", base + 10 * MIN_US + 30 * US,
                      base + 11 * MIN_US + 30 * US, "buy", 100.0, 9999.0]
        p, _ = build_fixture(d, extra_liq=[future_liq])
        rows = {r["decision_ts"]: r for r in R.run(p["liq"], p["trades"], p["book"], p["ticker"])}
        D = (base + 11 * MIN_US) // 1000            # close of minute 10 in ms
        r = rows.get(D)
        assert r is not None and not r["excluded"]
        # the 9999*100 notional must NOT be in this minute's 5m window (received after D)
        assert r["liq_short_notional_5m"] < 100_000, "future liquidation leaked into window"
    print("  ✓ 2 event with local_timestamp > D is invisible")


def test_3_future_book_not_in_a10():
    with tempfile.TemporaryDirectory() as d:
        p, base = build_fixture(d, late_book=True)   # a 9999-priced snapshot received after m19 close
        rows = {r["decision_ts"]: r for r in R.run(p["liq"], p["trades"], p["book"], p["ticker"])}
        D = (base + 19 * MIN_US) // 1000
        r = rows.get(D)
        if r and not r["excluded"] and r.get("a10_asof") is not None:
            assert r["a10_asof"] < 5000, "future book snapshot became as-of a10"
            assert r["a10_prev_median"] < 5000, "future book snapshot entered median"
    print("  ✓ 3 book received after D never enters a10")


def test_4_inverse_rejected():
    try:
        from_tardis_csv({"timestamp": 1, "local_timestamp": 2, "symbol": "BTCUSD",
                         "side": "buy", "amount": 1, "price": 2})
        raise AssertionError("inverse BTCUSD must raise SchemaError")
    except SchemaError:
        pass
    # replay: an inverse liq row for a different symbol is simply not counted (skipped)
    with tempfile.TemporaryDirectory() as d:
        base = (1_700_000_000 * US // MIN_US) * MIN_US
        inv = ["bybit", "BTCUSD", base + 5 * MIN_US, base + 5 * MIN_US + 200_000, "buy", 100.0, 9999.0]
        p, _ = build_fixture(d, extra_liq=[inv])
        rows = list(R.run(p["liq"], p["trades"], p["book"], p["ticker"], symbol="BTCUSDT"))
        assert all(r.get("liq_short_notional_5m", 0) < 100_000 for r in rows), "inverse leaked"
    print("  ✓ 4 inverse / non-USDT rejected, not converted")


def test_5_dup_and_gap_exclude():
    with tempfile.TemporaryDirectory() as d:
        p, base = build_fixture(d, dup_trade=True)
        rows = {r["decision_ts"]: r for r in R.run(p["liq"], p["trades"], p["book"], p["ticker"])}
        D = (base + 19 * MIN_US) // 1000            # minute 18 closes here
        r = rows.get(D)
        assert r is not None and r["excluded"] and r["exclusion_reason"] == "duplicate_row", \
            f"dup not excluded: {r}"
    with tempfile.TemporaryDirectory() as d:
        p, base = build_fixture(d, ooo_trade=True)
        rows = {r["decision_ts"]: r for r in R.run(p["liq"], p["trades"], p["book"], p["ticker"])}
        D = (base + 18 * MIN_US) // 1000            # minute 17 closes here
        r = rows.get(D)
        assert r is not None and r["excluded"] and r["exclusion_reason"] == "order_conflict", \
            f"gap not excluded: {r}"
    print("  ✓ 5 duplicate & out-of-order ⇒ excluded, not zero-filled")


def test_6_engine_equals_verifier():
    with tempfile.TemporaryDirectory() as d:
        p, base = build_fixture(d)
        out = os.path.join(d, "replay.jsonl")
        with open(out, "w") as fh:
            for r in R.run(p["liq"], p["trades"], p["book"], p["ticker"]):
                assert set(r) <= R.ALLOWED_KEYS and not (set(r) & R.FORBIDDEN_KEYS)
                fh.write(json.dumps(r, sort_keys=True) + "\n")
        res = V.verify(out, p["liq"], p["trades"], p["book"], p["ticker"], "BTCUSDT")
        assert res["fail_count"] == 0, f"engine≠verifier: {res['fails']}"
        # sanity: at least some eligible minutes with the known taker share 0.75
        rowsr = [json.loads(l) for l in open(out)]
        elig = [r for r in rowsr if r["eligible"]]
        assert elig, "no eligible minutes produced"
        assert all(abs(r["taker_buy_share_1m"] - 0.75) < 1e-9 for r in elig), "taker share wrong"
    print("  ✓ 6 engine == verifier on fixture (identical timestamps & features)")


def _clean_replay(d):
    p, base = build_fixture(d)
    out = os.path.join(d, "replay.jsonl")
    with open(out, "w") as fh:
        for r in R.run(p["liq"], p["trades"], p["book"], p["ticker"]):
            fh.write(json.dumps(r, sort_keys=True) + "\n")
    return p, out


def test_neg_1_verifier_catches_field_mutation():
    # Codex reproduced: mutating flags/funding_timestamp_us previously gave fail_count 0.
    with tempfile.TemporaryDirectory() as d:
        p, out = _clean_replay(d)
        rows = [json.loads(l) for l in open(out)]
        i = next(k for k, r in enumerate(rows) if r["eligible"])
        rows[i]["flags"] = rows[i]["flags"] + ["BOGUS"]
        rows[i]["funding_timestamp_us"] = (rows[i]["funding_timestamp_us"] or 0) + 7
        open(out, "w").write("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n")
        res = V.verify(out, p["liq"], p["trades"], p["book"], p["ticker"], "BTCUSDT")
        assert res["fail_count"] > 0, "verifier missed flags/funding_timestamp_us mutation"
    print("  ✓ neg1 verifier catches flags + funding_timestamp_us mutation")


def test_neg_2_verifier_catches_duplicate_output_row():
    with tempfile.TemporaryDirectory() as d:
        p, out = _clean_replay(d)
        rows = [json.loads(l) for l in open(out)]
        rows.append(dict(rows[10]))            # duplicate an emitted decision_ts
        open(out, "w").write("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n")
        res = V.verify(out, p["liq"], p["trades"], p["book"], p["ticker"], "BTCUSDT")
        assert res["fail_count"] > 0, "verifier missed a duplicate output row"
    print("  ✓ neg2 verifier catches duplicate output row")


def test_neg_3_ticker_integrity_excludes():
    with tempfile.TemporaryDirectory() as d:
        p, base = build_fixture(d, ticker_dup=True)
        rows = {r["decision_ts"]: r for r in R.run(p["liq"], p["trades"], p["book"], p["ticker"])}
        D = (base + 19 * MIN_US) // 1000       # minute 18 close
        r = rows.get(D)
        assert r and r["excluded"] and not r["eligible"] and r["exclusion_reason"] == "duplicate_row", \
            f"duplicate ticker row not excluded: {r}"
    print("  ✓ neg3 duplicate ticker row ⇒ minute excluded (was silently eligible)")


def test_neg_4_malformed_usdt_liq_taints():
    with tempfile.TemporaryDirectory() as d:
        p, base = build_fixture(d, liq_bad_side=True)
        rows = {r["decision_ts"]: r for r in R.run(p["liq"], p["trades"], p["book"], p["ticker"])}
        D = (base + 19 * MIN_US) // 1000       # minute 18 close (within the tainted 5m window)
        r = rows.get(D)
        assert r and r["excluded"] and not r["eligible"] and r["exclusion_reason"] == "unknown_unit", \
            f"malformed USDT liquidation not tainted: {r}"
    print("  ✓ neg4 malformed USDT liquidation ⇒ minute tainted (was silently eligible)")


if __name__ == "__main__":
    test_1_both_liq_semantics()
    test_2_future_local_ts_invisible()
    test_3_future_book_not_in_a10()
    test_4_inverse_rejected()
    test_5_dup_and_gap_exclude()
    test_6_engine_equals_verifier()
    test_neg_1_verifier_catches_field_mutation()
    test_neg_2_verifier_catches_duplicate_output_row()
    test_neg_3_ticker_integrity_excludes()
    test_neg_4_malformed_usdt_liq_taints()
    print("ALL 10 CHECKS PASSED — NO OUTCOMES OR PNL WERE OPENED")
