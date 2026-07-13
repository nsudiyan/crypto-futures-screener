#!/usr/bin/env python3
"""X-ARB-OBS-02 — timing-only cross-venue observability analyzer.

Implements EXACTLY the frozen contract `2026-07-11_XARB_OBS_02_PREREG.md`.

It answers ONE mechanical, timing-only question: for which fixed
`(base, venue A, venue B)` triples can this server map public-book source times
onto its local clock with a conservative p99 `pair_error_bound <= 50 ms`?  That
establishes only whether a later cross-venue feasibility test is *measurable*.
It is NOT AN EDGE.

The analyzer never reads, derives or emits a price, size, depth, spread, trade,
order, fill, return, PnL or position field.  Its inputs carry timestamps,
sequences and integrity flags only.

Frozen numbers below are copied verbatim from the prereg; NONE is chosen here.
Genuine edge-semantics the frozen prose does not fully pin down are enumerated
in AMBIGUITIES and reported to Codex, never silently baked into a load-bearing
rule.  The concrete default used for each is marked `# AMB-n`.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
from array import array
from bisect import bisect_right
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

# --------------------------------------------------------------------------- #
# Frozen constants (verbatim from the prereg / probe).                        #
# --------------------------------------------------------------------------- #
SCHEMA = 1
VENUES: tuple[str, ...] = ("by", "bn", "ok")
GRID_MS = 250
WINDOW_MS = 86_400_000                       # exactly 24 h
DENOM = WINDOW_MS // GRID_MS                  # 345_600 grid points / cell / day
PROBE_MAX_GAP_MS = 15_000                     # adjacent bracketing probe gap <= 15 s
P99_MAX_MS = 50.0                             # time-observable iff p99 pair_error_bound <= 50 ms
COVERAGE_MIN = 0.95                           # data-sufficient iff coverage >= 95 %
TS_RESOLUTION_MS = 1                          # "+1 ms timestamp resolution"
PROBE_ERR_ADD_MS = 1                          # probe_error = (recv-send)/2 + 1 ms

# §Exact sampling: a grid is invalid for a leg if ANY of these flags is present.
DENY_FLAGS = frozenset({
    "missing_book_state",
    "missing_primary_source_ts",
    "source_seq_regression",
    "source_seq_unorderable",
})

VERDICT_UNOBSERVABLE = "UNOBSERVABLE / NO X-ARB"
VERDICT_OBSERVABLE = "OBSERVABLE FOR ONE FRESH X-ARB PREREG — NOT AN EDGE"

# Output hygiene: no economic field may ever leave this analyzer.
FORBIDDEN_OUTPUT_TOKENS = (
    "price", "size", "depth", "spread", "trade", "order", "fill",
    "return", "pnl", "position", "profit", "notional", "qty", "volume",
)

AMBIGUITIES = [
    "AMB-1 Interpolation anchor: clock offset is interpolated at the message's "
    "recv_ts (probes are indexed by their local midpoint (send+recv)/2). src_ts / "
    "grid_ts / decision_ts anchors were rejected; recv_ts is the local time the "
    "measurement was taken. Load-bearing for every error value — confirm.",
    "AMB-2 'primary source-time local sequences monotone in each epoch' is read as: "
    "for each leg (venue,base), within each epoch, local_seq is NON-DECREASING when "
    "rows are taken in grid_ts order (equal allowed because the last book state "
    "repeats across grids; a decrease => cell not time-observable). strict-vs-"
    "non-strict and local_seq-vs-src_ts unconfirmed.",
    "AMB-3 'exactly 86,400,000 ms': the window is [window_start_grid, "
    "window_start_grid + 86_400_000) = exactly 345_600 grids, where "
    "window_start_grid = ceil(obs_start.ts / 250)*250 (or receipt.window_start_grid_ts "
    "if supplied). Requires exactly one obs_start + one obs_complete and elapsed "
    ">= 86_400_000 ms. obs_complete.duration_ms need not equal 86_400_000 exactly "
    "(the probe cannot emit that). Confirm window-start convention.",
    "AMB-4 Verdicts: the prereg names TWO verdict strings; the task test mentions "
    "'three branches'. Implemented as 2 strings over 3 internal paths "
    "(no-data-sufficient-cell -> UNOBSERVABLE; sufficient but p99>50 -> UNOBSERVABLE; "
    "sufficient and p99<=50 -> OBSERVABLE). Confirm no distinct third string is wanted.",
    "AMB-5 Secondary diagnostics: the prereg mentions Bybit `ts` / Binance `E` as "
    "output-only diagnostics, but the frozen probe timing schema has no field for "
    "them, so the analyzer has none to emit. Confirm the probe is not expected to add "
    "them (clause is moot for the analyzer).",
    "AMB-6 Clock-probe validity: a probe is valid iff server_ts is an int AND "
    "send_ts <= recv_ts (a recv<send probe is a 'future/negative-RTT' reject). "
    "Bracketing = nearest valid probe with mid<=recv_ts and nearest with mid>recv_ts, "
    "gap<=15 s. Clock probes are venue-level and span epochs freely (independent REST "
    "time calls). Confirm reconnect/epoch does not invalidate clock bracketing.",
    "AMB-7 Percentiles: p50/p95/p99 of the per-cell pair_error_bound population "
    "(one value per VALID grid sample) via nearest-rank on the ascending sorted values "
    "(index = ceil(p/100 * n) - 1). p99 is the gate. Confirm percentile method.",
]


class RefuseAnalysis(Exception):
    """Integrity gate failed: never analyze."""


# --------------------------------------------------------------------------- #
# Output hygiene                                                              #
# --------------------------------------------------------------------------- #
def assert_output_clean(obj: Any, path: str = "") -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            lowered = str(key).lower()
            for token in FORBIDDEN_OUTPUT_TOKENS:
                if token in lowered:
                    raise ValueError(f"forbidden output key token {token!r} at {path}/{key}")
            assert_output_clean(value, f"{path}/{key}")
    elif isinstance(obj, (list, tuple)):
        for i, value in enumerate(obj):
            assert_output_clean(value, f"{path}[{i}]")


# --------------------------------------------------------------------------- #
# I/O                                                                         #
# --------------------------------------------------------------------------- #
def _open_text(path: Path):
    return gzip.open(path, "rt") if path.suffix == ".gz" else path.open("rt")


def iter_records(paths: Iterable[Path]) -> Iterable[dict[str, Any]]:
    for path in paths:
        with _open_text(path) as fh:
            for line in fh:
                line = line.strip()
                if line:
                    yield json.loads(line)


def map_sha256(mapping: Any) -> str:
    return hashlib.sha256(
        json.dumps(mapping, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


# --------------------------------------------------------------------------- #
# Receipt / manifest verification                                            #
# --------------------------------------------------------------------------- #
def _verify(manifest: list[dict[str, Any]], receipt: dict[str, Any]) -> tuple[int, int, dict[str, Any]]:
    """Require one obs_start + one obs_complete, matching hashes, and a full 24 h.

    Returns (window_start_grid_ts, window_end_ts_exclusive, obs_start)."""
    starts = [r for r in manifest if r.get("ev") == "obs_start"]
    completes = [r for r in manifest if r.get("ev") == "obs_complete"]
    if len(starts) != 1:
        raise RefuseAnalysis(f"need exactly one obs_start, got {len(starts)}")
    if len(completes) != 1:
        raise RefuseAnalysis(f"need exactly one obs_complete, got {len(completes)}")
    start, complete = starts[0], completes[0]
    if int(start.get("schema", -1)) != SCHEMA:
        raise RefuseAnalysis("obs_start schema != 1")
    for field in ("code_sha256", "map_sha256"):
        if start.get(field) != receipt.get(field):
            raise RefuseAnalysis(f"receipt/{field} mismatch")
    mp = start.get("map")
    if not isinstance(mp, list) or len(mp) != 20:
        raise RefuseAnalysis("obs_start map must hold exactly 20 base records")
    if map_sha256(mp) != start.get("map_sha256"):
        raise RefuseAnalysis("obs_start map does not match its own map_sha256")
    start_ts, complete_ts = int(start["ts"]), int(complete["ts"])
    if complete_ts - start_ts < WINDOW_MS:  # AMB-3: full 24 h collected
        raise RefuseAnalysis(
            f"collection shorter than 24 h: {complete_ts - start_ts} ms"
        )
    if "window_start_grid_ts" in receipt:
        wsg = int(receipt["window_start_grid_ts"])
    else:
        wsg = math.ceil(start_ts / GRID_MS) * GRID_MS  # AMB-3
    return wsg, wsg + WINDOW_MS, start


# --------------------------------------------------------------------------- #
# Clock probes -> per-venue interpolation table                              #
# --------------------------------------------------------------------------- #
class VenueClock:
    """Sorted valid probes for one venue; linear-interpolates offset + error."""

    __slots__ = ("mids", "offsets", "errors")

    def __init__(self) -> None:
        self.mids: list[float] = []
        self.offsets: list[float] = []
        self.errors: list[float] = []

    def add_sorted(self, triples: list[tuple[float, float, float]]) -> None:
        triples.sort(key=lambda t: t[0])
        for mid, offset, error in triples:
            self.mids.append(mid)
            self.offsets.append(offset)
            self.errors.append(error)

    def interp_at(self, recv_ts: int) -> tuple[float, float] | None:
        """Return (offset_interpolated, clock_error) at recv_ts, or None if unbracketed."""
        mids = self.mids
        if not mids:
            return None
        # prev = last mid <= recv_ts ; nxt = first mid > recv_ts   (AMB-1, AMB-6)
        j = bisect_right(mids, recv_ts)
        if j == 0 or j == len(mids):
            return None
        i = j - 1
        span = mids[j] - mids[i]
        if span > PROBE_MAX_GAP_MS:  # clause 4: adjacent gap <= 15 s
            return None
        frac = 0.0 if span == 0 else (recv_ts - mids[i]) / span
        offset = self.offsets[i] + frac * (self.offsets[j] - self.offsets[i])
        drift = 0.5 * abs(self.offsets[j] - self.offsets[i])  # half offset movement
        error = max(self.errors[i], self.errors[j]) + drift + TS_RESOLUTION_MS
        return offset, error

    def error_at(self, recv_ts: int) -> float | None:
        """Clock error bound for a message received at recv_ts, or None if unbracketed."""
        result = self.interp_at(recv_ts)
        return None if result is None else result[1]

    def source_local(self, src_ts: int, recv_ts: int) -> tuple[float, float] | None:
        """Auditable mapping source_local = src_ts - offset, with its clock error bound.

        recv_ts is the interpolation anchor (AMB-1); src_ts is the value being mapped,
        so a fresh recv_ts can never disguise an old src_ts — the two are kept distinct."""
        result = self.interp_at(recv_ts)
        if result is None:
            return None
        offset, error = result
        return src_ts - offset, error


def build_clocks(clock_rows: Iterable[dict[str, Any]]) -> dict[str, VenueClock]:
    staging: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    for row in clock_rows:
        if int(row.get("schema", -1)) != SCHEMA:
            continue
        for probe in row.get("probes") or []:
            venue = probe.get("venue")
            if venue not in VENUES:
                continue
            try:
                send, recv = int(probe["send_ts"]), int(probe["recv_ts"])
                server = probe["server_ts"]
            except (KeyError, TypeError, ValueError):
                continue
            if server is None or recv < send:  # AMB-6: invalid / future / negative-RTT
                continue
            server = int(server)
            mid = (send + recv) / 2
            offset = server - mid
            probe_error = (recv - send) / 2 + PROBE_ERR_ADD_MS
            staging[venue].append((mid, offset, probe_error))
    clocks: dict[str, VenueClock] = {}
    for venue in VENUES:
        clock = VenueClock()
        clock.add_sorted(staging.get(venue, []))
        clocks[venue] = clock
    return clocks


# --------------------------------------------------------------------------- #
# Per-leg validity + error                                                    #
# --------------------------------------------------------------------------- #
def leg_error(
    rows: list[dict[str, Any]], venue: str, clocks: dict[str, VenueClock]
) -> tuple[float | None, str]:
    """Return (clock_error, reason). error is None iff the leg is not a valid sample."""
    if len(rows) == 0:
        return None, "missing"
    if len(rows) > 1:
        return None, "duplicate"  # clause 5: duplicate invalidates, never dedups
    row = rows[0]
    flags = row.get("flags") or []
    if any(f in DENY_FLAGS for f in flags):
        return None, "deny_flag"
    src_ts, recv_ts, local_seq = row.get("src_ts"), row.get("recv_ts"), row.get("local_seq")
    if src_ts is None or recv_ts is None or local_seq is None:  # clause 2
        return None, "null_required_field"
    try:
        recv_ts_i = int(recv_ts)
        decision_ts = int(row["decision_ts"])
    except (KeyError, TypeError, ValueError):
        return None, "malformed"
    if recv_ts_i > decision_ts:  # clause 2: recv_ts <= decision_ts (as-of / no future)
        return None, "future_recv"
    error = clocks[venue].error_at(recv_ts_i)  # clause 4: bracketing probes <= 15 s
    if error is None:
        return None, "no_clock_bracket"
    return error, "valid"


# --------------------------------------------------------------------------- #
# Core                                                                        #
# --------------------------------------------------------------------------- #
def analyze(
    timing_rows: Iterable[dict[str, Any]],
    clock_rows: Iterable[dict[str, Any]],
    manifest_rows: Iterable[dict[str, Any]],
    receipt: dict[str, Any],
) -> dict[str, Any]:
    manifest = list(manifest_rows)
    wsg, wend, start = _verify(manifest, receipt)
    bases = [rec["base"] for rec in start["map"]]
    base_set = set(bases)
    clocks = build_clocks(clock_rows)

    directed = [(a, b) for a in VENUES for b in VENUES if a != b]

    # per (base, A, B) -> array of pair_error_bound over valid grid samples
    cell_bounds: dict[tuple[str, str, str], array] = {
        (base, a, b): array("d") for base in bases for a, b in directed
    }
    # leg monotonicity per (venue, base): per-epoch last local_seq
    mono_state: dict[tuple[str, str], dict[str, Any]] = {}
    leg_monotone: dict[tuple[str, str], bool] = {}
    counters: dict[str, int] = defaultdict(int)

    def flush_grid(base_rows: dict[str, dict[str, list[dict[str, Any]]]]) -> None:
        for base, venue_rows in base_rows.items():
            if base not in base_set:
                counters["off_universe_grid_rows"] += 1
                continue
            # monotonicity tracking (per leg, per epoch) — uses the single row if present
            leg_err: dict[str, float | None] = {}
            for venue in VENUES:
                rows = venue_rows.get(venue, [])
                _track_monotone(mono_state, leg_monotone, venue, base, rows)
                err, reason = leg_error(rows, venue, clocks)
                leg_err[venue] = err
                if err is None:
                    counters[f"leg_{reason}"] += 1
            for a, b in directed:
                ea, eb = leg_err[a], leg_err[b]
                if ea is not None and eb is not None:
                    cell_bounds[(base, a, b)].append(ea + eb)

    # stream timing rows grouped by grid_ts (probe writes are grid-ordered).
    current_grid: int | None = None
    base_rows: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for row in timing_rows:
        if int(row.get("schema", -1)) != SCHEMA:
            counters["non_schema_rows"] += 1
            continue
        try:
            grid = int(row["grid_ts"])
        except (KeyError, TypeError, ValueError):
            counters["malformed_grid_rows"] += 1
            continue
        if not (wsg <= grid < wend):  # AMB-3: only the fixed 24 h window
            counters["out_of_window_rows"] += 1
            continue
        if current_grid is None:
            current_grid = grid
        elif grid != current_grid:
            flush_grid(base_rows)
            base_rows = defaultdict(lambda: defaultdict(list))
            current_grid = grid
        base_rows[row.get("base")][row.get("venue")].append(row)
    if current_grid is not None:
        flush_grid(base_rows)

    return _assemble(bases, directed, cell_bounds, leg_monotone, dict(counters), wsg)


def _track_monotone(
    mono_state: dict[tuple[str, str], dict[str, Any]],
    leg_monotone: dict[tuple[str, str], bool],
    venue: str,
    base: str,
    rows: list[dict[str, Any]],
) -> None:
    """AMB-2: local_seq must be non-decreasing within each epoch (per leg)."""
    if len(rows) != 1:
        return
    row = rows[0]
    local_seq, epoch = row.get("local_seq"), row.get("epoch")
    if local_seq is None or epoch is None:
        return
    key = (venue, base)
    leg_monotone.setdefault(key, True)
    st = mono_state.get(key)
    if st is None or st["epoch"] != epoch:
        mono_state[key] = {"epoch": epoch, "last": int(local_seq)}
        return
    if int(local_seq) < st["last"]:
        leg_monotone[key] = False
    else:
        st["last"] = int(local_seq)


def _percentiles(values: array) -> dict[str, float] | None:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)

    def pick(p: float) -> float:
        idx = math.ceil(p * n) - 1  # AMB-7 nearest-rank, 1-based -> 0-based
        return ordered[max(0, min(idx, n - 1))]

    return {"p50": round(pick(0.50), 6), "p95": round(pick(0.95), 6), "p99": round(pick(0.99), 6)}


def _assemble(
    bases: list[str],
    directed: list[tuple[str, str]],
    cell_bounds: dict[tuple[str, str, str], array],
    leg_monotone: dict[tuple[str, str], bool],
    counters: dict[str, int],
    window_start_grid_ts: int,
) -> dict[str, Any]:
    cells: dict[str, Any] = {}
    observable: list[tuple[float, str, str, str]] = []
    for base in bases:
        for a, b in directed:
            bounds = cell_bounds[(base, a, b)]
            valid = len(bounds)
            coverage = valid / DENOM
            pct = _percentiles(bounds)
            monotone = leg_monotone.get((a, base), True) and leg_monotone.get((b, base), True)
            data_sufficient = coverage >= COVERAGE_MIN
            time_observable = bool(
                data_sufficient and monotone and pct is not None and pct["p99"] <= P99_MAX_MS
            )
            if time_observable:
                observable.append((pct["p99"], base, a, b))
            cells[f"{base}:{a}->{b}"] = {
                "valid_samples": valid,
                "coverage": round(coverage, 6),
                "data_sufficient": data_sufficient,
                "epoch_local_seq_monotone": monotone,
                "pair_error_bound_ms": pct,
                "time_observable": time_observable,
            }

    if observable:
        verdict = VERDICT_OBSERVABLE
        # lowest p99, then base, A, B lexically
        best = min(observable, key=lambda t: (t[0], t[1], t[2], t[3]))
        selected = {
            "cell": f"{best[1]}:{best[2]}->{best[3]}",
            "p99_pair_error_bound_ms": best[0],
            "label": "NOT AN EDGE",
        }
    else:
        verdict = VERDICT_UNOBSERVABLE
        selected = None

    report = {
        "study": "X-ARB-OBS-02",
        "statement": "TIMING OBSERVABILITY ONLY — NOT AN EDGE; NO PRICE/SIZE/DEPTH/RETURN/PNL COMPUTED",
        "verdict": verdict,
        "selected_candidate": selected,
        "parameters": {
            "schema": SCHEMA,
            "grid_ms": GRID_MS,
            "window_ms": WINDOW_MS,
            "denominator_per_cell": DENOM,
            "probe_max_gap_ms": PROBE_MAX_GAP_MS,
            "p99_max_ms": P99_MAX_MS,
            "coverage_min": COVERAGE_MIN,
            "ts_resolution_ms": TS_RESOLUTION_MS,
            "deny_flags": sorted(DENY_FLAGS),
        },
        "window_start_grid_ts": window_start_grid_ts,
        "counts": {
            "cells_total": len(cells),
            "cells_data_sufficient": sum(1 for c in cells.values() if c["data_sufficient"]),
            "cells_time_observable": sum(1 for c in cells.values() if c["time_observable"]),
        },
        "ingest_counters": counters,
        "cells": cells,
    }
    assert_output_clean(report)
    return report


# --------------------------------------------------------------------------- #
# CLI                                                                         #
# --------------------------------------------------------------------------- #
def _expand(values: list[str], stem: str) -> list[Path]:
    paths: list[Path] = []
    for value in values:
        p = Path(value)
        if p.is_dir():
            paths.extend(sorted(p.glob(f"{stem}.jsonl*")))
            paths.extend(sorted(p.glob(f"*/{stem}.jsonl*")))
        else:
            paths.append(p)
    return paths


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--timing", nargs="+", required=True, help="timing jsonl/gz or day dirs")
    parser.add_argument("--clock", nargs="+", required=True, help="clock jsonl/gz or day dirs")
    parser.add_argument("--manifest", nargs="+", required=True, help="manifest jsonl/gz or day dirs")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    receipt = json.loads(args.receipt.read_text())
    timing = _expand(args.timing, "timing")
    clock = _expand(args.clock, "clock")
    manifest = _expand(args.manifest, "manifest")
    if not timing:
        raise SystemExit("no timing files found")

    try:
        report = analyze(
            iter_records(timing), iter_records(clock), iter_records(manifest), receipt
        )
    except RefuseAnalysis as exc:
        refusal = {
            "study": "X-ARB-OBS-02",
            "verdict": "REFUSED — INTEGRITY GATE FAILED",
            "reason": str(exc),
            "statement": "NO ANALYSIS PERFORMED — NO OUTCOME OR PNL WAS OPENED",
        }
        encoded = json.dumps(refusal, sort_keys=True, indent=2)
        if args.out:
            args.out.write_text(encoded + "\n")
        print(encoded)
        raise SystemExit(2)

    encoded = json.dumps(report, sort_keys=True, indent=2)
    if args.out:
        args.out.write_text(encoded + "\n")
    print(encoded)


if __name__ == "__main__":
    main()
