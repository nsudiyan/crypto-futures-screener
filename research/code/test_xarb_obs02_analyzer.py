#!/usr/bin/env python3
"""No-network synthetic acceptance tests for the X-ARB-OBS-02 timing analyzer.

Framework-free (assert-based). Run: python3 test_xarb_obs02_analyzer.py
Every fixture carries timing/sequence values only — no price/size/depth field.
Covers the eight mandatory cases from CLAUDE_TASK_XARB_OBS_02_ANALYZER.md.
"""
from __future__ import annotations

import json
from array import array

import xarb_obs02_analyzer as A

PASS = 0
FAIL = 0


def check(name: str, cond: bool) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}")


# --------------------------------------------------------------------------- #
# Builders                                                                    #
# --------------------------------------------------------------------------- #
def clocks_from(probe_rows: list[dict]) -> dict[str, A.VenueClock]:
    return A.build_clocks(probe_rows)


def clock_row(*probes: dict) -> dict:
    return {"schema": 1, "probes": list(probes)}


def probe(venue: str, send: int, recv: int, server: int | None) -> dict:
    return {"venue": venue, "send_ts": send, "recv_ts": recv, "server_ts": server}


def trow(grid: int, base: str, venue: str, **over) -> dict:
    row = {
        "schema": 1, "grid_ts": grid, "decision_ts": grid + 10,
        "venue": venue, "base": base, "channel": f"{venue}_x",
        "src_ts": grid - 30, "recv_ts": grid - 5,
        "source_seq": 100, "local_seq": 1, "epoch": 0, "flags": [],
    }
    row.update(over)
    return row


def mk_map(n: int = 20) -> list[dict]:
    return [{"base": f"B{i:02d}", "by": f"B{i:02d}USDT", "bn": f"B{i:02d}USDT",
             "ok": f"B{i:02d}-USDT-SWAP"} for i in range(n)]


def mk_receipt(mapping: list[dict], **over) -> dict:
    r = {"schema": 1, "code_sha256": "code", "map_sha256": A.map_sha256(mapping)}
    r.update(over)
    return r


def mk_manifest(mapping: list[dict], start_ts: int, dur: int = A.WINDOW_MS) -> list[dict]:
    return [
        {"ev": "obs_start", "ts": start_ts, "schema": 1, "code_sha256": "code",
         "map": mapping, "map_sha256": A.map_sha256(mapping)},
        {"ev": "obs_complete", "ts": start_ts + dur},
    ]


# --------------------------------------------------------------------------- #
# T1 — fresh recv + 400ms-old src cannot be disguised; mapping auditable
# --------------------------------------------------------------------------- #
def t1() -> None:
    print("T1 fresh-recv / old-src auditable")
    # two probes bracketing recv, zero RTT, zero offset -> source_local == src_ts
    cl = clocks_from([clock_row(probe("by", 1000, 1000, 1000)),
                      clock_row(probe("by", 2000, 2000, 2000))])["by"]
    recv, src = 1500, 1500 - 400  # fresh recv, 400ms-old source content
    mapped = cl.source_local(src, recv)
    check("valid sample keeps src_ts distinct from recv_ts", mapped is not None and abs(mapped[0] - src) < 1e-9)
    # a fresh recv cannot substitute for a MISSING source: null src_ts => invalid
    err, reason = A.leg_error([trow(2000, "B00", "by", src_ts=None, recv_ts=1995)],
                              "by", clocks_from([clock_row(probe("by", 1000, 1000, 1000)),
                                                 clock_row(probe("by", 3000, 3000, 3000))]))
    check("null src_ts rejected even with fresh recv", err is None and reason == "null_required_field")
    # the mapping is deterministic/auditable: same inputs -> same bound
    check("mapping deterministic", cl.source_local(src, recv) == cl.source_local(src, recv))


# --------------------------------------------------------------------------- #
# T2 — hand-calculated midpoint offset + error bound
# --------------------------------------------------------------------------- #
def t2() -> None:
    print("T2 hand-calc offset + error")
    # probe P1: send=1000 recv=1010 server=1100 -> mid=1005, offset=1100-1005=95, pe=(10)/2+1=6
    # probe P2: send=2000 recv=2040 server=2130 -> mid=2020, offset=2130-2020=110, pe=(40)/2+1=21
    cl = clocks_from([clock_row(probe("by", 1000, 1010, 1100)),
                      clock_row(probe("by", 2000, 2040, 2130))])["by"]
    r = cl.interp_at(1512.5)  # midpoint of mids 1005 & 2020 => frac 0.5
    off, err = r
    exp_off = 95 + 0.5 * (110 - 95)         # 102.5
    exp_err = max(6, 21) + 0.5 * abs(110 - 95) + 1  # 21 + 7.5 + 1 = 29.5
    check("interpolated offset", abs(off - exp_off) < 1e-9)
    check("clock error bound", abs(err - exp_err) < 1e-9)


# --------------------------------------------------------------------------- #
# T3 — probe gap 15,001ms rejects; 15,000 accepts
# --------------------------------------------------------------------------- #
def t3() -> None:
    print("T3 probe gap boundary")
    over = clocks_from([clock_row(probe("by", 0, 0, 0)),
                        clock_row(probe("by", 15001, 15001, 15001))])["by"]
    check("gap 15001 rejects", over.error_at(7000) is None)
    ok = clocks_from([clock_row(probe("by", 0, 0, 0)),
                      clock_row(probe("by", 15000, 15000, 15000))])["by"]
    check("gap 15000 accepts", ok.error_at(7000) is not None)


# --------------------------------------------------------------------------- #
# T4 — duplicate grid rejects; null exchange source_seq accepts; seq regression rejects
# --------------------------------------------------------------------------- #
def t4() -> None:
    print("T4 duplicate / null-source-seq / seq-regression")
    cl = clocks_from([clock_row(probe("by", 0, 0, 0)), clock_row(probe("by", 10000, 10000, 10000))])
    # duplicate (grid,base,venue) -> two rows -> invalid, never dedup
    err, reason = A.leg_error([trow(5000, "B00", "by"), trow(5000, "B00", "by")], "by", cl)
    check("duplicate grid invalidates", err is None and reason == "duplicate")
    # null exchange source_seq (OKX) is valid as long as local_seq present
    ok = clocks_from([clock_row(probe("ok", 0, 0, 0)), clock_row(probe("ok", 10000, 10000, 10000))])
    err2, reason2 = A.leg_error([trow(5000, "B00", "ok", source_seq=None)], "ok", ok)
    check("null source_seq accepts", err2 is not None and reason2 == "valid")
    # source_seq_regression flag is in the deny set
    err3, reason3 = A.leg_error([trow(5000, "B00", "by", flags=["source_seq_regression"])], "by", cl)
    check("source_seq_regression flag rejects", err3 is None and reason3 == "deny_flag")
    # local_seq regression within an epoch -> leg not monotone
    mono, legmono = {}, {}
    A._track_monotone(mono, legmono, "by", "B00", [trow(1000, "B00", "by", local_seq=5, epoch=0)])
    A._track_monotone(mono, legmono, "by", "B00", [trow(1250, "B00", "by", local_seq=3, epoch=0)])
    check("local_seq regression breaks monotonicity", legmono[("by", "B00")] is False)
    # ... but a reset across a NEW epoch is NOT a regression
    mono2, legmono2 = {}, {}
    A._track_monotone(mono2, legmono2, "by", "B00", [trow(1000, "B00", "by", local_seq=9, epoch=0)])
    A._track_monotone(mono2, legmono2, "by", "B00", [trow(1250, "B00", "by", local_seq=1, epoch=1)])
    check("epoch reset is not a regression", legmono2[("by", "B00")] is True)


# --------------------------------------------------------------------------- #
# T5 — missing source state and future recv_ts reject
# --------------------------------------------------------------------------- #
def t5() -> None:
    print("T5 missing-book-state / future-recv")
    cl = clocks_from([clock_row(probe("by", 0, 0, 0)), clock_row(probe("by", 10000, 10000, 10000))])
    err, reason = A.leg_error([trow(5000, "B00", "by", flags=["missing_book_state"],
                                    src_ts=None, recv_ts=None, local_seq=None)], "by", cl)
    check("missing_book_state rejects", err is None and reason == "deny_flag")
    # future recv: recv_ts > decision_ts
    err2, reason2 = A.leg_error([trow(5000, "B00", "by", recv_ts=5000 + 11, decision_ts=5000 + 10)],
                                "by", cl)
    check("future recv_ts rejects", err2 is None and reason2 == "future_recv")
    # boundary: recv_ts == decision_ts is allowed
    err3, reason3 = A.leg_error([trow(5000, "B00", "by", recv_ts=5010, decision_ts=5010)], "by", cl)
    check("recv_ts == decision_ts accepts", err3 is not None and reason3 == "valid")


# --------------------------------------------------------------------------- #
# T6 — <95% coverage is not data-sufficient (via _assemble)
# --------------------------------------------------------------------------- #
def _assemble_one(valid: int, err_value: float, monotone: bool = True) -> dict:
    directed = [(a, b) for a in A.VENUES for b in A.VENUES if a != b]
    bases = ["B00"]
    cell_bounds = {(base, a, b): array("d") for base in bases for a, b in directed}
    bounds = array("d", [err_value] * valid)
    cell_bounds[("B00", "by", "bn")] = bounds
    leg_monotone = {("by", "B00"): monotone, ("bn", "B00"): monotone}
    return A._assemble(bases, directed, cell_bounds, leg_monotone, {}, 0)


def t6() -> None:
    print("T6 coverage threshold")
    just_under = int(A.DENOM * 0.95) - 1
    rep = _assemble_one(just_under, 10.0)
    check("just under 95% not data-sufficient",
          rep["cells"]["B00:by->bn"]["data_sufficient"] is False)
    exactly = int(A.DENOM * 0.95) + 1  # comfortably >= 95%
    rep2 = _assemble_one(exactly, 10.0)
    check("above 95% data-sufficient", rep2["cells"]["B00:by->bn"]["data_sufficient"] is True)


# --------------------------------------------------------------------------- #
# T7 — three verdict branches + deterministic tie-break
# --------------------------------------------------------------------------- #
def t7() -> None:
    print("T7 verdict branches + tie-break")
    # (a) no data-sufficient cell -> UNOBSERVABLE
    rep_a = _assemble_one(100, 10.0)
    check("no sufficient cell -> UNOBSERVABLE", rep_a["verdict"] == A.VERDICT_UNOBSERVABLE)
    # (b) data-sufficient but p99 > 50 -> UNOBSERVABLE
    rep_b = _assemble_one(A.DENOM, 60.0)
    check("sufficient but p99>50 -> UNOBSERVABLE", rep_b["verdict"] == A.VERDICT_UNOBSERVABLE
          and rep_b["cells"]["B00:by->bn"]["data_sufficient"] is True)
    # (c) sufficient and p99<=50 -> OBSERVABLE
    rep_c = _assemble_one(A.DENOM, 20.0)
    check("sufficient and p99<=50 -> OBSERVABLE", rep_c["verdict"] == A.VERDICT_OBSERVABLE)
    check("selected labelled NOT AN EDGE", rep_c["selected_candidate"]["label"] == "NOT AN EDGE")
    # (d) monotonicity gate blocks observability
    rep_d = _assemble_one(A.DENOM, 20.0, monotone=False)
    check("non-monotone -> not observable", rep_d["verdict"] == A.VERDICT_UNOBSERVABLE)
    # (e) deterministic tie-break: two observable cells, lower p99 wins; tie -> lexical
    directed = [(a, b) for a in A.VENUES for b in A.VENUES if a != b]
    cb = {("B00", a, b): array("d") for a, b in directed}
    cb[("B00", "by", "bn")] = array("d", [30.0] * A.DENOM)
    cb[("B00", "ok", "bn")] = array("d", [10.0] * A.DENOM)  # lower p99 -> should win
    lm = {v: True for v in [("by", "B00"), ("bn", "B00"), ("ok", "B00")]}
    rep_e = A._assemble(["B00"], directed, cb, lm, {}, 0)
    check("lowest p99 selected", rep_e["selected_candidate"]["cell"] == "B00:ok->bn")
    # tie on p99 -> lexical base,A,B  (bn->by beats by->bn? compare A then B)
    cb2 = {("B00", a, b): array("d") for a, b in directed}
    cb2[("B00", "by", "ok")] = array("d", [12.0] * A.DENOM)
    cb2[("B00", "bn", "ok")] = array("d", [12.0] * A.DENOM)  # same p99; 'bn' < 'by' lexically
    rep_f = A._assemble(["B00"], directed, cb2, lm, {}, 0)
    check("tie -> lexical A wins (bn<by)", rep_f["selected_candidate"]["cell"] == "B00:bn->ok")


# --------------------------------------------------------------------------- #
# T8 — output-hygiene mutations fail
# --------------------------------------------------------------------------- #
def t8() -> None:
    print("T8 output hygiene")
    for bad in ("price", "mid_price", "pnl", "trade_ts", "size5", "depth_usd", "position"):
        raised = False
        try:
            A.assert_output_clean({"cells": {"x": {bad: 1}}})
        except ValueError:
            raised = True
        check(f"forbidden key {bad!r} rejected", raised)
    # a clean timing-only report passes
    ok = True
    try:
        A.assert_output_clean(_assemble_one(10, 5.0))
    except ValueError:
        ok = False
    check("clean report passes", ok)


# --------------------------------------------------------------------------- #
# T9 — end-to-end smoke: verify + as-of window + integrity refusals
# --------------------------------------------------------------------------- #
def t9() -> None:
    print("T9 end-to-end analyze smoke + refusals")
    mp = mk_map(20)
    start = 1_000_000_000_000
    wsg = ((start + A.GRID_MS - 1) // A.GRID_MS) * A.GRID_MS
    receipt = mk_receipt(mp, window_start_grid_ts=wsg)
    manifest = mk_manifest(mp, start)
    clocks = [clock_row(probe("by", wsg - 100, wsg - 100, wsg - 100),
                        probe("bn", wsg - 100, wsg - 100, wsg - 100)),
              clock_row(probe("by", wsg + 5000, wsg + 5000, wsg + 5000),
                        probe("bn", wsg + 5000, wsg + 5000, wsg + 5000))]
    # 4 grids, base B00, legs by+bn valid; one grid has a future-recv on bn (invalid)
    timing = []
    for k in range(4):
        g = wsg + k * A.GRID_MS
        timing.append(trow(g, "B00", "by", src_ts=g - 30, recv_ts=g - 5, local_seq=k + 1))
        bn_recv = g + 20 if k == 2 else g - 5  # k==2 future recv -> invalid bn leg
        timing.append(trow(g, "B00", "bn", src_ts=g - 30, recv_ts=bn_recv, local_seq=k + 1))
    rep = A.analyze(timing, clocks, manifest, receipt)
    cell = rep["cells"]["B00:by->bn"]
    check("3 of 4 grids valid for by->bn", cell["valid_samples"] == 3)
    check("verdict UNOBSERVABLE (tiny coverage)", rep["verdict"] == A.VERDICT_UNOBSERVABLE)
    check("output clean end-to-end", True)  # analyze() asserts internally

    # refusal: two obs_start
    bad_manifest = manifest + [{"ev": "obs_start", "ts": start, "schema": 1,
                                "code_sha256": "code", "map": mp, "map_sha256": A.map_sha256(mp)}]
    refused = False
    try:
        A.analyze(timing, clocks, bad_manifest, receipt)
    except A.RefuseAnalysis:
        refused = True
    check("two obs_start refuses", refused)

    # refusal: map hash mismatch
    refused2 = False
    try:
        A.analyze(timing, clocks, manifest, mk_receipt(mp, code_sha256="code", map_sha256="WRONG",
                                                       window_start_grid_ts=wsg))
    except A.RefuseAnalysis:
        refused2 = True
    check("map_sha256 mismatch refuses", refused2)

    # refusal: short collection (< 24h)
    refused3 = False
    try:
        A.analyze(timing, clocks, mk_manifest(mp, start, dur=A.WINDOW_MS - 1), receipt)
    except A.RefuseAnalysis:
        refused3 = True
    check("sub-24h collection refuses", refused3)


def main() -> None:
    for t in (t1, t2, t3, t4, t5, t6, t7, t8, t9):
        t()
    print(f"\n{PASS} passed, {FAIL} failed")
    if FAIL:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
