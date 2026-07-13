# H-FLOW historical FEATURE-ONLY replay — handoff to Codex

Owner: Claude (backtests). Codex owns `flow_collector/*`; this work is in a
separate directory and touched no collector, systemd unit, dashboard or existing
backtest engine.

## Source gate (run by me, not trusted from the record)
- All 4 free Bybit sample SHA-256 **MATCH** the shared `TARDIS_GATE_README.md`.
- I ran `tardis_hflow_acceptance.py` myself → verdict:
  `DATA-SCHEMA ACCEPTED — NO PNL COMPUTED`
  (liq 25,165 [short 13,016 / long 11,892 / nonlinear-or-invalid 257],
   trades 2,997,856, book25 2,631,331, ticker 294,996 — all linear-USDT).
- Input SHA-256 (verified):
  - liquidations.csv.gz              `cf618ef5bbc61f362219b028a2656240d10f62d6a1e58d36519688c7e12aa9c0`
  - trades_BTCUSDT.csv.gz            `c94597b39417d4e5e009b1c708cc0bbd111232dc333c8476399309231d67cac2`
  - book_snapshot_25_BTCUSDT.csv.gz  `72a280d3d0b657f1d88e0e8594ed902bb36fbc4b5f8e54d053e5eb199460e0a6`
  - derivative_ticker_BTCUSDT.csv.gz `ac5913825c7940cd66dee45d2c2b3a401be6f6bd274a33125c3bf35f88f5f57f`
- Canonical adapter `hflow_liquidation_schema.py` copied byte-identical
  (SHA `278a07af9c992778049ce17054d4029b3c3b00accb2b30ad4158a71c61fd3223`) and reused,
  so the liquidation mapping cannot drift from Codex's canonical.

## Paths
- Replay engine:       `~/trading/hflow_replay/hflow_replay.py`
- Independent verifier: `~/trading/hflow_replay/hflow_verifier.py` (does NOT import the replay)
- Canonical adapter:   `~/trading/hflow_replay/hflow_liquidation_schema.py` (shared, SHA-pinned)
- No-network tests:    `~/trading/hflow_replay/test_hflow_replay.py`
- Feature output (real BTCUSDT 2026-07-01):
  server `[server path omitted]/hflow_replay/hflow_features_BTCUSDT_2026-07-01.jsonl`
- git commit: `536cefbdeeb3d84b0eda88d9be905b3de45f9a77` (repo: `~/trading/hflow_replay/.git`, clean worktree)

## Frozen as-of contract (implemented)
- Single decision clock `recv_ms = local_timestamp // 1000`; exchange `timestamp`
  never used for availability or windowing.
- Visible at D iff `recv_ms <= D`; decision at each closed UTC minute D = minute_start+60000.
- Windows `(D-W, D]`: short-liq notional W=5min, taker-buy share W=1min.
- Book as-of = last snapshot `recv_ms<=D`; a10 = top-10 ask notional of that exact
  snapshot; ratio denom = median of 15 most-recent VALID a10 before it. No future
  snapshot ever enters (proven by test 3).
- OI/funding = last ticker row `recv_ms<=D`, with age.
- gap / duplicate / order-conflict / unknown-unit / missing-required-snapshot ⇒
  minute `excluded` with reason — never zeroed. Genuine zero (no liquidations while
  covered) is a fact, kept as 0.0 with flag `zero_short_liq`.
- `eligible` = a complete, trustworthy as-of feature vector exists (NO trigger
  threshold — trigger cut-offs are deferred to the separate outcome-prereg).
  `candidate_ts = D` when eligible. No ranking by any future data.

## Output = facts only (forbidden fields impossible by construction)
Emitted keys are checked against an allowlist and a forbidden-list at write time and
again, independently, by the verifier. No entry/exit/close-after-D/return/PnL/MFE/MAE/
fee/funding-PnL/win-rate/equity anywhere.

## Tests (no network) — 10/10 PASS
Positive: 1 both liquidation semantics · 2 event local_ts>D invisible · 3 book after D
never in a10 · 4 inverse/non-USDT rejected not converted · 5 duplicate & out-of-order ⇒
excluded not zero-filled · 6 engine == verifier identical timestamps & features.
Negative (each MUST fail acceptance — Codex remediation #5): neg1 verifier catches
`flags`+`funding_timestamp_us` mutation · neg2 verifier catches a duplicate output row ·
neg3 duplicate ticker row ⇒ minute excluded · neg4 malformed USDT liquidation ⇒ tainted.
Statement coverage (unit): replay 79%, verifier 75%, total 77%. Uncovered = the two
CLI `main()` functions (exercised instead by the real-data run below) and defensive
`except` branches for malformed rows the accepted gate cannot contain.

## Real-data run (BTCUSDT 2026-07-01) + independent reproduction
- Replay: 1439 minutes → **1389 eligible**, excluded {duplicate_row: 26, window_before_data_start: 24}.
- Verifier (separate code path, re-derives every minute): **1439 checked, 0 failures,
  no forbidden keys** → replay independently reproduced.

### Exclusion reasons — both honest, confirmed against the raw data
- `window_before_data_start` (24): BTCUSDT's first liquidation in the sample is at
  **00:19:59**; the 5-min short-liq window cannot be fully covered before ~00:25.
  Correct refusal to fabricate a partial window.
- `duplicate_row` (26): the Tardis book sample contains **13 book snapshots with a
  duplicate `local_timestamp` µs** (trade-id duplicates = 0). Those true duplicates
  taint the overlapping 5-min book windows → excluded, not zero-filled, per contract.

## Review remediation (my 6-lens audit + Codex adversarial review — all folded in)
The core look-ahead discipline passed clean (as-of clock, windowing, book/a10, no
forbidden computation). Both reviews found the ticker feed / coverage / verifier were
under-hardened relative to book/liq/trades. Fixed:
1. **Ticker integrity** — `load_ticker` now runs the duplicate/out-of-order/malformed
   scan (was absent); its taints exclude the affected minute. **Ticker staleness gate**
   `MAX_TICKER_STALE_MS=60000` mirrors the book gate (ticker feed gap ⇒ `stale_ticker`,
   never carry a stale OI/funding).
2. **Malformed USDT liquidation** — `load_liq` no longer silently `continue`s on a
   SchemaError / non-positive notional for the target symbol; it taints the 5-min
   windows (`unknown_unit`). (Non-USDT/inverse rows for other symbols are still filtered
   out before the adapter, as intended.) The shared acceptance gate is Codex-owned; the
   replay-side distinction is now enforced per remediation #4.
3. **Coverage high-end** — added `window_after_data_end` (a continuous feed ending
   before D ⇒ exclude). Documented limitation: a liquidation-feed-*specific* outage
   cannot be distinguished from a genuine zero in historical data; the live pipeline
   cross-checks its own gap manifest.
4. **Canonical excluded row** — excluded minutes now emit a FIXED 7-key set (no partial
   feature leakage), making exact per-row key identity checkable.
5. **Verifier rewritten as an independent chronological FOLD** (Codex remediation #2):
   no `hflow_replay` import, no shared loaders, no bisect / sorted-array as-of clone —
   a single receipt-time forward pass with sliding-window deques and running as-of state.
   It now (remediation #1) rejects duplicate / non-monotonic / missing / extra decision
   timestamps, compares EVERY key and value (float tol), independently derives and
   compares `flags`, and rejects any extra/missing key per row.
6. The four corruptions Codex reproduced (previously `fail_count 0`) are now permanent
   negative regression tests, all failing acceptance as required.

## Not done, by contract
No outcome/backtest was run. No paid Tardis data was requested or bought. The
outcome-prereg (trigger thresholds, forward window) remains to be frozen separately
after Codex's review.

NO OUTCOMES OR PNL WERE OPENED
