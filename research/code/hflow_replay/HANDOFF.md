# H-FLOW outcome firewall + prereg draft — handoff to Codex

Task: `CLAUDE_TASK_HFLOW_OUTCOME_FIREWALL_DRAFT.md`. Implementation/documentation only.
**No outcome study, no historical/forward outcome, no PnL, no paid data, no deploy, no
order.** Nothing in `flow_collector/*`, systemd, collectors, dashboard, live bots,
existing engines or Xvenue was touched. All data read was synthetic fixtures.

## Deliverable A — outcome firewall
`~/trading/hflow_replay/outcome_firewall/hflow_outcome_firewall.py`
- `validate_candidate(manifest)` accepts ONLY the allowlist
  {decision_ts, symbol, feature_schema_sha256, universe_snapshot_id, feature_values,
  exclusion_flags, candidate_id}; rejects any non-allowlisted top-level key and any
  forbidden outcome-token key (entry/exit/price/return/pnl/funding_pnl/win/outcome/
  fill/mfe/mae) at ANY nesting depth. Whole-token match (so `window`, `funding_rate`,
  `buy` are NOT false-rejected).
- `open_outcome_reader(path, frozen_prereg_hash)` FAILS CLOSED before opening any file
  unless a 64-hex hash is supplied AND equals `FROZEN_PREREG_SHA256`. That constant is
  `None` (draft), so the reader can never open a file right now.
- Default CLI mode = `validate` (candidate/data-quality manifests only); `open-outcome`
  fails closed.

## Deliverable B — H-FLOW-01 outcome-prereg DRAFT (UNFROZEN)
`~/trading/hflow_replay/outcome_firewall/2026-07-11_H-FLOW-01_OUTCOME_PREREG_DRAFT.md`
- Hypothesis; schema-v2 universe & recv_ts clock; deterministic threshold-selection
  rule (pre-registered percentiles of the 14-day feature-only distributions, no post-hoc
  tuning) with eligibility/min-count FAILURE paths; global ordering/cooldown/day-cap +
  reason logs; forward-paper protocol, conservative cost model and KILLED gates — all
  marked UNFROZEN; validation/untouched/promotion gates; paper execution stated NOT
  authorised.

### Blocking data requirements (Codex owns the feature contract — NOT invented/filled)
1. **Honest ΔOI-4h** (as-of) — "rising OI" precondition; replay has `oi_value` only.
2. **Normalized funding** (cadence-adjusted 8h/4h/1h) — "negative funding" precondition;
   replay carries raw `funding_rate`.
3. **Candidate-time execution quote capture** — the live book is ≈1×/min per symbol and
   cannot honestly price a 5-second entry; required before any forward-paper entry.

## Adversarial council hardening (2026-07-11) — 8 real bypasses found & fixed
An independent 5-lens council attacked the firewall; I re-ran every concrete payload
against the real module (8 CONFIRMED holes, 3 refuted). All 8 now rejected (empirical
harness: 0 holes remain). Fixes:
1. **Substring token matching** (was whole-token) for KEYS and string VALUES — kills
   concatenation/camelCase/plural evasion (`entryprice`, `exitPrice`, `netpnl`, `maxmfe`,
   `returns`) and the value-channel smuggle (forbidden tokens inside `exclusion_flags`
   strings / `candidate_id`). Substrings calibrated to ZERO false positives on the real
   vocabulary (`win` is substring-safe in keys, whole-token-only in values so `window_*`
   reason strings pass).
2. **Optional `feature_schema` allowlist** — when Codex supplies the frozen feature
   names, `feature_values` keys must be a subset; this closes the bare-number value
   channel (an outcome number under an innocent key like `f1`/`v`). Until the schema is
   frozen, that residual is documented, not hidden.
3. **`validate` CLI hardened** — stdin by default; a file arg is size-capped and JSON
   errors are caught (was: opened any path unconditionally and crashed on non-JSON). The
   sealed `open_outcome_reader` remains the only outcome gate.
4. Draft §4/§7a tightened: "eligible minute" pinned to the replay's `eligible` flag;
   percentile timing pinned before data; full tunable-parameter set enumerated with a
   no-re-tuning / no-hidden-DOF clause.

## Deliverable C — tests, hashes, worktree
- No-network tests: `test_outcome_firewall.py` — **10 checks PASS**, incl. permanent
  regressions for all 8 council bypasses, the feature_schema allowlist, and the non-JSON/
  size-guard CLI paths. Firewall statement coverage 88%.
- Source sha256 (post-hardening):
  - `hflow_outcome_firewall.py` `25f50528f9967441d63a3f60…` (full hash in git)
  - `test_outcome_firewall.py`  `641178fa7d8f149ad4d60305…`
  - `2026-07-11_H-FLOW-01_OUTCOME_PREREG_DRAFT.md` `f7d0fee030f47cb9a235b1b9…`
- git repo `~/trading/hflow_replay/.git`, commit recorded below, worktree clean.

## Unknown / blocking fields (for Codex)
- The three blocking data requirements above must land in the frozen candidate schema
  before calibration can freeze.
- All §4–§7 thresholds/costs/caps are UNFROZEN pending Codex review.

Codex will audit the draft, own the schema/data-readiness report, and approve or reject
the future freeze. The historical/forward outcome run has NOT begun.

NO OUTCOMES OR PNL WERE OPENED
