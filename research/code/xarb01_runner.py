#!/usr/bin/env python3
"""X-ARB-01 outcome-free feasibility runner.

Implements EXACTLY the frozen preregistration
``2026-07-11_RESEARCH_DIRECTOR_DECISION_XARB_01.md`` bound by
``2026-07-11_XARB_01_FREEZE_RECEIPT.json``.

It answers one mechanical question: do persistent, two-sided cross-venue quote
crossings survive all-in reserves of 14 / 31 / 71 bp under a conservative as-of
and data-quality contract?  It is a FEASIBILITY GATE.  It never reads, derives
or emits a future price, return, position, order, fill, PnL, MFE, MAE or win.

Design notes (see FROZEN spec sections in brackets):
- Decision clock is the fixed 250 ms UTC lattice [spec 5].  For each lattice
  point D the "current" quote of a venue is the latest sealed row with
  ``flush_ts <= D`` and age ``D - flush_ts <= 1000 ms`` [spec 3].  Because that
  current-fresh quote is piecewise-constant in D, buckets are computed by
  interval projection, not by iterating 345_600 empty points per day.
- Each of the seven UTC days is evaluated INDEPENDENTLY from its own records; no
  freshness is carried across day-file boundaries.  A quote sealed in the final
  <=1000 ms of a day is therefore not used to price the first buckets of the
  next day.  This is a conservative edge loss of at most a few buckets out of
  345_600 (<0.01 %), far below the 95 % coverage gate.  [Ambiguity #6.]
- Every threshold below is copied from the frozen file; NONE is chosen here.
  Genuine ambiguities are enumerated in AMBIGUITIES and reported to Codex, never
  silently resolved into a load-bearing parameter.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import random
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

# --------------------------------------------------------------------------- #
# Frozen constants (verbatim from the preregistration / receipt).             #
# --------------------------------------------------------------------------- #
SCHEMA = 3
COSTS_BP: tuple[int, ...] = (14, 31, 71)
VENUES: tuple[str, ...] = ("by", "bn", "ok")

MAX_QUOTE_AGE_MS = 1_000              # spec 3: D - flush_ts <= 1000 ms
RECONNECT_GUARD_MS = 10_000           # spec 3: exclude within 10 s of a bad event
DEPTH_TARGET_USD = 1_000.0            # spec 3: observed L5 notional >= $1000 both legs
BUCKET_MS = 250                       # spec 5: 250 ms decision buckets
EXPECTED_BUCKETS_PER_DAY = 86_400_000 // BUCKET_MS   # spec 5: 345_600, by formula

EPISODE_SEPARATION_MS = 10_000        # spec 4: a >=10 s dry spell separates episodes
EPISODE_MIN_POINTS = 4                # spec 4: >= four qualifying sealed decisions
EPISODE_MAX_ADJ_GAP_MS = 1_000        # spec 4: each adjacent distance <= 1000 ms
EPISODE_MIN_SPAN_MS = 750             # spec 4: D4 - D1 >= 750 ms

COVERAGE_MIN = 0.95                   # spec 5: valid coverage >= 95 % of expected buckets, every day
BOOTSTRAP_N = 10_000                  # spec 5: 10_000 day-block resamples
BOOTSTRAP_SEED = 20260711            # task item 7: fixed seed

KILLED_MIN_C71_EPISODES = 20          # spec 6: >= 20 persistent c=71 episodes
KILLED_MIN_DAYS = 4                   # spec 6: episodes in >= 4 of 7 UTC days
EVAL_DAYS = 7

# Manifest / clock bad-event vocabulary (from the X-VENUE integrity contract,
# mirrored from the accepted X-ARB-00B auditor).
BAD_EVENTS = {"late_xex_fragment", "map_source_empty", "gzip_fail", "FATAL_disk"}
BAD_EVENT_SUFFIXES = ("_close", "_error", "_crash")

# Output key hygiene: no outcome/PnL-shaped field may ever leave this program.
FORBIDDEN_OUTPUT_TOKENS = (
    "price_after", "future", "return", "pnl", "fill", "mfe", "mae", "win",
    "position", "entry", "exit", "outcome", "profit", "revenue", "roi",
)

VERDICT_DATA_INSUFFICIENT = "DATA-INSUFFICIENT / NO-TRADE"
VERDICT_KILLED = "KILLED AS EXECUTABLE ROUTE / NO-TRADE"
VERDICT_ELIGIBLE = "ELIGIBLE FOR SEPARATE PAPER-EXECUTION PREREG — NOT CONFIRMED"

# Interpretation choices reported to Codex (see spec sections). The runner is
# faithful to every FROZEN number; these are edge semantics the frozen prose
# does not fully pin down. Codex confirms/corrects before the real 18-Jul run.
AMBIGUITIES = [
    "1. Episode separation uses gap >= 10_000 ms to start a new episode (spec 4 "
    "'after 10 seconds without a qualifying point'). '>' vs '>=' unconfirmed.",
    "2. An episode counts once iff SOME window of four CONSECUTIVE qualifying "
    "decisions has all adjacent gaps <= 1000 ms and span >= 750 ms (existential "
    "reading of spec 4 'there exist at least four ...').",
    "3. Coverage-valid bucket = both legs fresh + BBO-valid + L5 depth KNOWN + "
    "not bad-event-excluded. A known depth < $1000 is valid coverage but "
    "non-qualifying (depth is a qualification filter, not a coverage filter); "
    "UNKNOWN depth is an exclusion per spec 3.",
    "4. Decision instant D = left edge of each 250 ms bucket (D_k = midnight + "
    "k*250). 'flush_ts <= D' uses this D. Right-edge convention unconfirmed.",
    "5. Bad-event exclusion window is [e, e+10_000 ms] (a decision within 10 s "
    "AFTER a bad event is excluded), matching the accepted X-ARB-00B auditor.",
    "6. Days are evaluated independently from their own day-files; no cross-"
    "midnight freshness carry-in (conservative, <0.01 % of buckets).",
    "7. Canonical map = top-level JSON object; its keys are the 20 bases. SHA is "
    "sha256(json.dumps(map, sort_keys=True, separators=(',',':'))). Codex must "
    "confirm the real map JSON structure so the receipt SHA matches.",
    "8. An extra UTC day outside the 7-day window => REFUSE. A missing day (or a "
    "day below 95 % coverage) => that route is not data-sufficient; if no route "
    "is data-sufficient the verdict is DATA-INSUFFICIENT.",
]


class RefuseEvaluation(Exception):
    """Raised when receipt/schema/map/day integrity fails: never evaluate."""


# --------------------------------------------------------------------------- #
# Output hygiene                                                               #
# --------------------------------------------------------------------------- #
def assert_output_clean(obj: Any, path: str = "") -> None:
    """Recursively forbid any outcome/PnL-shaped key anywhere in the report."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            lowered = str(key).lower()
            for token in FORBIDDEN_OUTPUT_TOKENS:
                if token in lowered:
                    raise ValueError(
                        f"forbidden output key token {token!r} at {path}/{key}"
                    )
            assert_output_clean(value, f"{path}/{key}")
    elif isinstance(obj, (list, tuple)):
        for i, value in enumerate(obj):
            assert_output_clean(value, f"{path}[{i}]")


# --------------------------------------------------------------------------- #
# Receipt / map / schema verification                                         #
# --------------------------------------------------------------------------- #
def canonical_map_sha256(map_obj: Any) -> str:
    encoded = json.dumps(map_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def window_days(receipt: dict[str, Any]) -> list[str]:
    """Return the exactly-seven UTC day strings named by the receipt."""
    win = receipt["evaluation_window"]
    first = datetime.strptime(win["first_utc_day"], "%Y-%m-%d").replace(tzinfo=UTC)
    days = [(first.timestamp() + i * 86_400) for i in range(EVAL_DAYS)]
    out = [datetime.fromtimestamp(t, UTC).date().isoformat() for t in days]
    if out[-1] != win["last_utc_day"] or int(win.get("complete_utc_days", 0)) != EVAL_DAYS:
        raise RefuseEvaluation(
            f"receipt window is not exactly seven days: {win}"
        )
    return out


def verify_receipt(receipt: dict[str, Any], map_obj: Any) -> list[str]:
    """Refuse evaluation unless schema=3, map SHA and window all match. Returns days."""
    contract = receipt.get("data_contract", {})
    if int(contract.get("schema", -1)) != SCHEMA:
        raise RefuseEvaluation(f"receipt schema != {SCHEMA}: {contract.get('schema')!r}")
    expected_map_sha = contract.get("canonical_20_base_map_sha256")
    actual_map_sha = canonical_map_sha256(map_obj)
    if actual_map_sha != expected_map_sha:
        raise RefuseEvaluation(
            f"canonical map SHA mismatch: got {actual_map_sha}, receipt {expected_map_sha}"
        )
    bases = sorted(map_obj) if isinstance(map_obj, dict) else []
    if len(bases) != int(contract.get("universe_size", -1)) or len(bases) != 20:
        raise RefuseEvaluation(
            f"universe must be exactly 20 bases, got {len(bases)}"
        )
    return window_days(receipt)


# --------------------------------------------------------------------------- #
# Record ingestion & classification                                           #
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


def quote_is_valid_bbo(row: dict[str, Any]) -> bool:
    """schema=3 row with a well-ordered receipt clock and a positive two-sided BBO."""
    try:
        if int(row.get("schema", -1)) != SCHEMA:
            return False
        if row.get("e") not in VENUES or not isinstance(row.get("s"), str):
            return False
        rmin, rmax, flush = int(row["rmin"]), int(row["rmax"]), int(row["flush_ts"])
        if not (rmin <= rmax <= flush):
            return False
        return float(row["a"]) > 0 and float(row["b"]) > 0
    except (KeyError, TypeError, ValueError):
        return False


def _depth(row: dict[str, Any], side: str) -> float | None:
    """L5 notional on the ask (buy leg) or bid (sell leg) side; None if unknown."""
    key = "a5" if side == "ask" else "b5"
    try:
        return float(row[key])
    except (KeyError, TypeError, ValueError):
        return None


def _utc_day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, UTC).date().isoformat()


def _day_midnight_ms(day_iso: str) -> int:
    dt = datetime.strptime(day_iso, "%Y-%m-%d").replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


# --------------------------------------------------------------------------- #
# Bad events (reconnect / clock / manifest) -> per-key sorted timestamps       #
# --------------------------------------------------------------------------- #
def bad_event_times(
    manifest_rows: Iterable[dict[str, Any]],
    clock_rows: Iterable[dict[str, Any]] = (),
) -> dict[str | None, list[int]]:
    out: dict[str | None, list[int]] = defaultdict(list)
    for row in manifest_rows:
        ev = str(row.get("ev", ""))
        if (ev in BAD_EVENTS or ev.endswith(BAD_EVENT_SUFFIXES)) and isinstance(row.get("ts"), int):
            out[row.get("e")].append(int(row["ts"]))
    for row in clock_rows:
        if int(row.get("schema", -1)) != SCHEMA:
            continue
        probes = row.get("probes")
        if not isinstance(probes, list):
            continue
        failed, seen, event_ts = False, set(), 0
        for probe in probes:
            try:
                venue = str(probe["venue"])
                send_ts, recv_ts = int(probe["send_ts"]), int(probe["recv_ts"])
                failed = failed or venue not in set(VENUES) or send_ts > recv_ts or probe.get("server_ts") is None
                seen.add(venue)
                event_ts = max(event_ts, recv_ts)
            except (KeyError, TypeError, ValueError):
                failed = True
        if (failed or seen != set(VENUES)) and event_ts:
            out[None].append(event_ts)
    for values in out.values():
        values.sort()
    return dict(out)


def _excluded_intervals_for_pair(
    bad: dict[str | None, list[int]], venue_a: str, venue_b: str
) -> list[tuple[int, int]]:
    """Merged time intervals [e, e+10s] excluding a decision on route A->B."""
    events: list[int] = []
    for key in (venue_a, venue_b, None):
        events.extend(bad.get(key, []))
    events.sort()
    merged: list[tuple[int, int]] = []
    for e in events:
        lo, hi = e, e + RECONNECT_GUARD_MS
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


# --------------------------------------------------------------------------- #
# Lattice / interval helpers                                                   #
# --------------------------------------------------------------------------- #
def _bucket_range(lo_ms: int, hi_ms: int, midnight_ms: int) -> tuple[int, int] | None:
    """Lattice indices k with D_k = midnight + k*250 in [lo, hi] inclusive, clamped to the day."""
    if hi_ms < lo_ms:
        return None
    k_lo = max(0, math.ceil((lo_ms - midnight_ms) / BUCKET_MS))
    k_hi = min(EXPECTED_BUCKETS_PER_DAY - 1, (hi_ms - midnight_ms) // BUCKET_MS)
    if k_hi < k_lo:
        return None
    return (k_lo, k_hi)


def _subtract_ranges(base: tuple[int, int], holes: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """base minus a list of (k_lo,k_hi) hole ranges, returning surviving sub-ranges."""
    survivors = [base]
    for h_lo, h_hi in holes:
        nxt: list[tuple[int, int]] = []
        for s_lo, s_hi in survivors:
            if h_hi < s_lo or h_lo > s_hi:
                nxt.append((s_lo, s_hi))
                continue
            if h_lo > s_lo:
                nxt.append((s_lo, h_lo - 1))
            if h_hi < s_hi:
                nxt.append((h_hi + 1, s_hi))
        survivors = nxt
    return survivors


def _current_fresh_intervals(quotes: list[dict[str, Any]]) -> list[tuple[int, int, dict[str, Any]]]:
    """For a venue's day quotes (sorted, de-duped by flush_ts), the time window
    [start, end] (inclusive, ms) during which each quote is BOTH current
    (flush_ts <= D < next flush) AND fresh (D - flush_ts <= 1000)."""
    out: list[tuple[int, int, dict[str, Any]]] = []
    n = len(quotes)
    for i, q in enumerate(quotes):
        f = int(q["flush_ts"])
        hi = f + MAX_QUOTE_AGE_MS
        if i + 1 < n:
            hi = min(hi, int(quotes[i + 1]["flush_ts"]) - 1)
        if hi >= f:
            out.append((f, hi, q))
    return out


def _dedupe_current(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep, per flush_ts, the row with the largest (rmax, t) — deterministic like X-ARB-00B."""
    by_flush: dict[int, dict[str, Any]] = {}
    for row in rows:
        f = int(row["flush_ts"])
        prev = by_flush.get(f)
        key = (int(row["rmax"]), int(row["t"]) if row.get("t") is not None else -1)
        if prev is None:
            by_flush[f] = row
        else:
            pkey = (int(prev["rmax"]), int(prev["t"]) if prev.get("t") is not None else -1)
            if key >= pkey:
                by_flush[f] = row
    return [by_flush[f] for f in sorted(by_flush)]


def _overlaps(
    a: list[tuple[int, int, dict[str, Any]]],
    b: list[tuple[int, int, dict[str, Any]]],
) -> Iterable[tuple[int, int, dict[str, Any], dict[str, Any]]]:
    """Merge two sorted fresh-interval lists into (lo, hi, quote_a, quote_b) overlaps."""
    i = j = 0
    while i < len(a) and j < len(b):
        a_lo, a_hi, qa = a[i]
        b_lo, b_hi, qb = b[j]
        lo, hi = max(a_lo, b_lo), min(a_hi, b_hi)
        if lo <= hi:
            yield (lo, hi, qa, qb)
        if a_hi <= b_hi:
            i += 1
        else:
            j += 1


# --------------------------------------------------------------------------- #
# Episode detection (pure)                                                      #
# --------------------------------------------------------------------------- #
def _has_persistent_window(times: list[int]) -> bool:
    """Exists four consecutive points with each adjacent gap <=1000 ms and span >=750 ms."""
    for i in range(len(times) - EPISODE_MIN_POINTS + 1):
        w = times[i : i + EPISODE_MIN_POINTS]
        if all(w[k + 1] - w[k] <= EPISODE_MAX_ADJ_GAP_MS for k in range(len(w) - 1)) and (
            w[-1] - w[0]
        ) >= EPISODE_MIN_SPAN_MS:
            return True
    return False


def episode_starts(qual_times: list[int]) -> list[int]:
    """Return the start time of each COUNTED persistent episode from sorted qualifying times.

    Episodes are separated by a >= 10 s dry spell; an episode counts once iff it
    contains a valid four-point persistence window (spec 4)."""
    if not qual_times:
        return []
    starts: list[int] = []
    current = [qual_times[0]]
    for t in qual_times[1:]:
        if t - current[-1] >= EPISODE_SEPARATION_MS:
            if _has_persistent_window(current):
                starts.append(current[0])
            current = [t]
        else:
            current.append(t)
    if _has_persistent_window(current):
        starts.append(current[0])
    return starts


# --------------------------------------------------------------------------- #
# Day-block bootstrap (deterministic)                                          #
# --------------------------------------------------------------------------- #
def day_block_bootstrap(daily_counts: list[int]) -> dict[str, float]:
    """10_000 UTC-day block resamples (fixed seed) of episodes/day; 95 % CI of the mean."""
    rng = random.Random(BOOTSTRAP_SEED)
    n = len(daily_counts)
    means: list[float] = []
    for _ in range(BOOTSTRAP_N):
        sample = [daily_counts[rng.randrange(n)] for _ in range(n)]
        means.append(sum(sample) / n)
    means.sort()
    lo = means[int(0.025 * (BOOTSTRAP_N - 1))]
    hi = means[int(math.ceil(0.975 * (BOOTSTRAP_N - 1)))]
    return {
        "mean_episodes_per_day": round(sum(daily_counts) / n, 6),
        "ci95_low": round(lo, 6),
        "ci95_high": round(hi, 6),
    }


# --------------------------------------------------------------------------- #
# Core analysis                                                                 #
# --------------------------------------------------------------------------- #
def analyze(
    xex_rows: Iterable[dict[str, Any]],
    manifest_rows: Iterable[dict[str, Any]],
    clock_rows: Iterable[dict[str, Any]],
    receipt: dict[str, Any],
    canonical_map: Any,
) -> dict[str, Any]:
    """Run the frozen X-ARB-01 feasibility accounting. No future price/PnL is ever touched."""
    days = verify_receipt(receipt, canonical_map)
    day_set = set(days)
    bases = sorted(canonical_map)

    # Partition valid rows by (day, base, venue); refuse on any out-of-window day.
    per: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    counters: Counter[str] = Counter()
    for row in xex_rows:
        if int(row.get("schema", -1)) != SCHEMA:
            counters["non_schema3_rows"] += 1
            continue
        if not quote_is_valid_bbo(row):
            counters["malformed_rows"] += 1
            continue
        day = _utc_day(int(row["flush_ts"]))
        if day not in day_set:
            raise RefuseEvaluation(f"record on out-of-window UTC day {day}: extra day violation")
        base = row["s"]
        if base not in canonical_map:
            counters["off_universe_rows"] += 1
            continue
        per[(day, base, row["e"])].append(row)

    bad = bad_event_times(manifest_rows, clock_rows)

    routes = [
        (base, a, b)
        for base in bases
        for a in VENUES
        for b in VENUES
        if a != b
    ]

    # coverage[route][day] = valid bucket count ; episodes[route][cost][day] = count
    coverage: dict[tuple[str, str, str], dict[str, int]] = {
        r: {d: 0 for d in days} for r in routes
    }
    episodes: dict[tuple[str, str, str], dict[int, dict[str, int]]] = {
        r: {c: {d: 0 for d in days} for c in COSTS_BP} for r in routes
    }
    excl: dict[tuple[str, str, str], Counter] = {r: Counter() for r in routes}

    for base in bases:
        for a in VENUES:
            for b in VENUES:
                if a == b:
                    continue
                route = (base, a, b)
                pair_excluded = _excluded_intervals_for_pair(bad, a, b)
                for day in days:
                    midnight = _day_midnight_ms(day)
                    a_rows = _dedupe_current(per.get((day, base, a), []))
                    b_rows = _dedupe_current(per.get((day, base, b), []))
                    if not a_rows or not b_rows:
                        continue
                    a_int = _current_fresh_intervals(a_rows)
                    b_int = _current_fresh_intervals(b_rows)
                    # excluded bucket ranges for this day
                    excl_ranges: list[tuple[int, int]] = []
                    for e_lo, e_hi in pair_excluded:
                        rng = _bucket_range(e_lo, e_hi, midnight)
                        if rng:
                            excl_ranges.append(rng)
                    qual_times: dict[int, list[int]] = {c: [] for c in COSTS_BP}
                    for lo, hi, qa, qb in _overlaps(a_int, b_int):
                        base_range = _bucket_range(lo, hi, midnight)
                        if base_range is None:
                            continue
                        # depth known? (buy leg consumes ask a5, sell leg consumes bid b5)
                        ask_depth = _depth(qa, "ask")
                        bid_depth = _depth(qb, "bid")
                        survivors = _subtract_ranges(base_range, excl_ranges)
                        excl_here = (base_range[1] - base_range[0] + 1) - sum(
                            s_hi - s_lo + 1 for s_lo, s_hi in survivors
                        )
                        if excl_here:
                            excl[route]["reconnect_guard_buckets"] += excl_here
                        if ask_depth is None or bid_depth is None:
                            for s_lo, s_hi in survivors:
                                excl[route]["depth_unknown_buckets"] += s_hi - s_lo + 1
                            continue
                        # valid coverage buckets (data present, clean, known depth)
                        for s_lo, s_hi in survivors:
                            coverage[route][day] += s_hi - s_lo + 1
                        gross_bp = 10_000.0 * (float(qb["b"]) / float(qa["a"]) - 1.0)
                        depth_ok = ask_depth >= DEPTH_TARGET_USD and bid_depth >= DEPTH_TARGET_USD
                        if not depth_ok:
                            continue
                        for c in COSTS_BP:
                            if gross_bp - c > 0:
                                for s_lo, s_hi in survivors:
                                    qual_times[c].extend(
                                        midnight + k * BUCKET_MS for k in range(s_lo, s_hi + 1)
                                    )
                    for c in COSTS_BP:
                        starts = episode_starts(sorted(qual_times[c]))
                        episodes[route][c][day] = len(starts)

    return _assemble(days, routes, coverage, episodes, excl, dict(sorted(counters.items())))


def _assemble(
    days: list[str],
    routes: list[tuple[str, str, str]],
    coverage: dict[tuple[str, str, str], dict[str, int]],
    episodes: dict[tuple[str, str, str], dict[int, dict[str, int]]],
    excl: dict[tuple[str, str, str], Counter],
    counters: dict[str, int],
) -> dict[str, Any]:
    route_reports: dict[str, Any] = {}
    data_sufficient: list[tuple[str, str, str]] = []
    passing: list[tuple[str, str, str]] = []

    for route in routes:
        base, a, b = route
        cov_frac = {
            d: coverage[route][d] / EXPECTED_BUCKETS_PER_DAY for d in days
        }
        is_sufficient = all(cov_frac[d] >= COVERAGE_MIN for d in days)
        c71_daily = [episodes[route][71][d] for d in days]
        c71_total = sum(c71_daily)
        c71_days_present = sum(1 for v in c71_daily if v > 0)
        boot = day_block_bootstrap(c71_daily) if is_sufficient else None
        route_passes = bool(
            is_sufficient
            and c71_total >= KILLED_MIN_C71_EPISODES
            and c71_days_present >= KILLED_MIN_DAYS
            and boot is not None
            and boot["ci95_low"] > 0
        )
        if is_sufficient:
            data_sufficient.append(route)
        if route_passes:
            passing.append(route)
        route_reports[f"{base}:{a}->{b}"] = {
            "data_sufficient": is_sufficient,
            "coverage_fraction_by_day": {d: round(cov_frac[d], 6) for d in days},
            "min_coverage_fraction": round(min(cov_frac.values()), 6),
            "episodes_by_cost": {
                str(c): {
                    "total": sum(episodes[route][c][d] for d in days),
                    "days_present": sum(1 for d in days if episodes[route][c][d] > 0),
                    "by_day": {d: episodes[route][c][d] for d in days},
                }
                for c in COSTS_BP
            },
            "c71_bootstrap": boot,
            "exclusions": dict(sorted(excl[route].items())),
            "passes_executable_gate": route_passes,
        }

    if not data_sufficient:
        verdict = VERDICT_DATA_INSUFFICIENT
        selected = None
    elif passing:
        verdict = VERDICT_ELIGIBLE
        # deterministic: most c=71 episodes, then lexical base, buy, sell
        selected = min(
            passing,
            key=lambda r: (
                -sum(episodes[r][71][d] for d in days),
                r[0],
                r[1],
                r[2],
            ),
        )
    else:
        verdict = VERDICT_KILLED
        selected = None

    report = {
        "study": "X-ARB-01",
        "statement": "FEASIBILITY ONLY — NO FUTURE PRICE, POSITION, RETURN OR PNL WAS COMPUTED",
        "verdict": verdict,
        "selected_route": (
            f"{selected[0]}:{selected[1]}->{selected[2]}" if selected else None
        ),
        "parameters": {
            "schema": SCHEMA,
            "cost_grid_bp": list(COSTS_BP),
            "max_quote_age_ms": MAX_QUOTE_AGE_MS,
            "reconnect_guard_ms": RECONNECT_GUARD_MS,
            "depth_target_usd": DEPTH_TARGET_USD,
            "bucket_ms": BUCKET_MS,
            "expected_buckets_per_day": EXPECTED_BUCKETS_PER_DAY,
            "episode_separation_ms": EPISODE_SEPARATION_MS,
            "episode_min_points": EPISODE_MIN_POINTS,
            "episode_max_adjacent_gap_ms": EPISODE_MAX_ADJ_GAP_MS,
            "episode_min_span_ms": EPISODE_MIN_SPAN_MS,
            "coverage_min": COVERAGE_MIN,
            "bootstrap_n": BOOTSTRAP_N,
            "bootstrap_seed": BOOTSTRAP_SEED,
            "killed_min_c71_episodes": KILLED_MIN_C71_EPISODES,
            "killed_min_days": KILLED_MIN_DAYS,
        },
        "days": days,
        "counts": {
            "routes_total": len(routes),
            "routes_data_sufficient": len(data_sufficient),
            "routes_passing_gate": len(passing),
        },
        "ingest_counters": counters,
        "routes": route_reports,
    }
    assert_output_clean(report)
    return report


# --------------------------------------------------------------------------- #
# CLI                                                                          #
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
    parser.add_argument("--receipt", required=True, type=Path, help="freeze receipt json")
    parser.add_argument("--map", required=True, type=Path, help="canonical 20-base map json")
    parser.add_argument("--xex", nargs="+", required=True, help="xex jsonl/gz files or day dirs")
    parser.add_argument("--manifest", nargs="*", default=[], help="manifest jsonl/gz or day dirs")
    parser.add_argument("--clock", nargs="*", default=[], help="clock jsonl/gz or day dirs")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    receipt = json.loads(args.receipt.read_text())
    canonical_map = json.loads(args.map.read_text())
    xex_paths = _expand(args.xex, "xex")
    if not xex_paths:
        raise SystemExit("no xex files found")
    manifest_paths = _expand(args.manifest, "manifest")
    clock_paths = _expand(args.clock, "clock")

    try:
        report = analyze(
            iter_records(xex_paths),
            iter_records(manifest_paths),
            iter_records(clock_paths),
            receipt,
            canonical_map,
        )
    except RefuseEvaluation as exc:
        refusal = {
            "study": "X-ARB-01",
            "verdict": "REFUSED — INTEGRITY GATE FAILED",
            "reason": str(exc),
            "statement": "NO EVALUATION PERFORMED — NO OUTCOME OR PNL WAS OPENED",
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
