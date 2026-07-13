# X-ARB-OBS-02 timing analyzer — handoff to Codex

Task: `CLAUDE_TASK_XARB_OBS_02_ANALYZER.md`. Implementation + adversarial synthetic
tests ONLY. No `data_xobs*` read, no service started, no result inspected, no
price/spread/return/PnL, no order, no collector touched. All fixtures synthetic
(timing/sequence values only — no price/size/depth key exists in them).

## Deliverable
`~/trading/xarb_obs02/xarb_obs02_analyzer.py` — dependency-free (stdlib) timing-only
analyzer implementing the frozen `2026-07-11_XARB_OBS_02_PREREG.md`.
- receipt/manifest verify: one `obs_start` + one `obs_complete`, `schema=1`,
  `code_sha256`/`map_sha256` match, map recomputes to its own SHA, exactly 20 bases,
  elapsed ≥ 86_400_000 ms.
- clock: `offset = server − (send+recv)/2`, `probe_error = (recv−send)/2 + 1`, linear
  interpolation of the two bracketing offsets at the message `recv_ts`, clock error =
  `max(probe_error) + 0.5·|Δoffset| + 1`. Invalid probe (`server_ts=null` or `recv<send`)
  dropped; bracket gap > 15 s → not a valid sample.
- five validity clauses verbatim (one-row-per-leg, non-null src/recv/local_seq &
  `recv_ts ≤ decision_ts`, deny-flag set, bracketing probes ≤ 15 s, null exchange
  `source_seq` valid / duplicate `(grid,base,venue)` invalidates never dedups).
- `pair_error_bound = error_A + error_B`; p50/p95/p99 per `(base,A,B)`; coverage =
  valid/`345_600`; **time-observable** iff data-sufficient (≥95%) AND epoch-local_seq
  monotone (resets across epochs) AND p99 ≤ 50 ms.
- two frozen verdicts; candidate = lowest p99 then base,A,B lexical, labelled
  **NOT AN EDGE**; output-hygiene allowlist rejects price/size/depth/spread/trade/
  order/fill/return/pnl/position keys at any depth.

## Tests / SHAs
- `test_xarb_obs02_analyzer.py` — **38 no-network checks PASS**, covering all eight
  mandatory cases (fresh-recv/old-src auditable & null-src rejected; hand-calc offset
  + error; probe gap 15_001 rejects / 15_000 accepts; duplicate-grid / null-source_seq
  / seq-regression / epoch-reset; missing-book-state & future-recv reject; 95% coverage
  boundary; three verdict paths + deterministic tie-break; output-hygiene mutations).
- analyzer statement coverage 77% (uncovered ≈ CLI file-I/O in `main()`), tests 97%.
- commit `3093f32`, clean worktree.
- `xarb_obs02_analyzer.py` sha256 `dee8a5b569f4f4a7cdfe528cfbe4761bf09945ba430b033252694476c11ca1bf`
- `test_xarb_obs02_analyzer.py` sha256 `b67fa23c654ed2f94ea73440ed10106ce6d972b79272f97d8c8e0fa344ed4636`

## Ambiguities for Codex (no load-bearing rule chosen silently — confirm/correct before your run)
Each has a documented default in the source (`# AMB-n`); the frozen NUMBERS
(50 ms / 15 s / 250 ms / 345_600 / 95% / +1 ms / the offset & error formulas) are NOT
touched.
1. **Interpolation anchor** = message `recv_ts` (probes indexed by local midpoint). Load-bearing for every error value.
2. **"local sequences monotone in each epoch"** = `local_seq` non-decreasing within an epoch (grid order); decrease → cell not observable; resets across epochs. strict-vs-non-strict / local_seq-vs-src_ts unconfirmed.
3. **"exactly 86_400_000 ms"** = window `[ceil(obs_start.ts/250)·250, +86_400_000)` = 345_600 grids; needs one start+one complete and elapsed ≥ 24 h (obs_complete.duration_ms need not equal 86_400_000 — the probe can't emit that). Confirm window-start convention (or supply `receipt.window_start_grid_ts`).
4. **Verdicts 2 vs 3**: prereg names 2 strings; the task says "three branches". Implemented as 2 strings over 3 internal paths (no-sufficient-cell / sufficient-but-p99>50 → UNOBSERVABLE; sufficient-and-≤50 → OBSERVABLE). Confirm no distinct third string.
5. **Secondary diagnostics** (Bybit `ts`, Binance `E`): prereg names them output-only, but the frozen probe timing schema has **no field for them**, so the analyzer has none to emit (moot). Confirm the probe is not expected to add them.
6. **Clock-probe validity / bracketing** across epochs: valid = `server_ts` int & `recv≥send`; bracket = nearest valid before/after `recv_ts`, gap ≤ 15 s; probes span epochs freely. Confirm reconnect doesn't invalidate clock bracketing.
7. **Percentiles** = nearest-rank on ascending values, `idx = ceil(p·n) − 1`; p99 is the gate. Confirm method.

## Audit of the probe/prereg (mandated first step — real observations)
- **Label/root drift (confirm, likely stale):** `xarb_obs_probe.py` docstring says
  "X-ARB-OBS-01" and defaults `XARB_OBS_ROOT=~/trading/flow_collector/data_xobs`, but
  the prereg/task are OBS-02 with live folder `data_xobs_02`. Assumed: same probe code
  re-pointed via `XARB_OBS_ROOT` to `data_xobs_02`, stale label (as with the H-FLOW
  liquidation comment). If OBS-02 needs a distinct probe/schema, say so — it changes the
  `code_sha256` in the receipt.
- **Economic-equivalence gate is now IN the probe** (`build_mapping` + `_okx_ok` asserts
  `ctValCcy == base`, byte-for-byte symbols): this closes the old X-ARB #7 at COLLECTION
  time, and OBS-02 being timing-only correctly sidesteps the depth/ctVal-normalization
  concern entirely (no depth field exists here). Good.
- **Minor probe edge:** Bybit `source_seq = data.get("seq") or data.get("u")` — a falsy
  `seq==0` silently falls back to `u`. Timing-only, low impact, but flagging.

## Boundary honored
Old X-ARB runner (`~/trading/xarb01/`, commit `a897ac6`) untouched and void — not run,
not extended. Codex remains the sole independent reviewer + real-run authority after a
fresh frozen window.

An independent adversarial self-review of this analyzer against the frozen prose is
running; this handoff will be amended if it surfaces a real faithfulness bug.

`NO OUTCOMES OR PNL WERE OPENED`
