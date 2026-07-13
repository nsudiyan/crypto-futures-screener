# H-FLOW-01 outcome preregistration — DRAFT (UNFROZEN)

Status: **DRAFT. Nothing here is frozen. No outcome/PnL run is authorised.**
Every threshold, cost and gate below is marked `UNFROZEN` and is subject to Codex
review. Freezing = Codex approves, this file's sha256 is recorded, and only then does
`hflow_outcome_firewall.FROZEN_PREREG_SHA256` get set (until then the outcome reader is
sealed). Thresholds are NEVER chosen after looking at any outcome/price-after-D.

## 1. Hypothesis (causal, not a candle shape)
A perpetual short crowd that is being FORCED to cover produces a brief, measurable
imbalance: a burst of **short liquidations** (buy-to-close), **aggressive taker-buy
flow**, and **ask-side depletion**, arising from a prior **negative-normalized-funding
+ rising-OI** state. H-FLOW-01 asks only whether that as-of signature exists and is
selectable — the outcome (does price move enough after costs?) is a SEPARATE, later,
firewalled question.

## 2. Universe & as-of clock (UNFROZEN)
- Only H-FLOW collector **schema-v2-or-later** windows, which carry `recv_ts`.
- Decision clock = `recv_ts`-based (as in the verified replay); no exchange-time or
  future value is ever used.
- Membership = the collector's **dynamic top-150** as recorded at each decision
  (`universe_snapshot_id`), never a today's-list backfill.
- Every reconnect/gap/late-packet/exclusion is honoured from the collector manifest;
  a tainted minute is `excluded`, never zero-filled (proven by the replay+verifier).

## 3. Feature contract & BLOCKING data requirements
Present in the verified feature replay (usable now): `liq_short_notional_5m`,
`taker_buy_share_1m`, `a10_ratio` (ask depletion), `funding_rate` (raw), `oi_value`
(as-of), plus `exclusion_flags`.

**BLOCKING data requirements — Codex owns the canonical feature contract; do NOT invent
or fill these. Calibration cannot freeze until they are in the live candidate schema:**
1. **Honest ΔOI-4h** (as-of, point-in-time) — the "rising OI" precondition. The replay
   emits `oi_value` as-of but NOT the 4-hour OI change. Required.
2. **Normalized funding** (cadence-adjusted, since intervals differ 8h/4h/1h across
   symbols) — the "negative funding" precondition. Replay carries raw `funding_rate`.
   Required as a distinct normalized field.
3. **Candidate-time execution quote capture** — the live book updates ≈1×/minute per
   symbol, so it CANNOT honestly price a "5-second entry". A quote recorded at the
   candidate `decision_ts` is required before any forward-paper entry. (Codex noted he
   will add/fix this.) No drawn/interpolated entry price is permitted.

## 4. Calibration protocol (feature-only, no outcomes)
- Input: **exactly 14 complete UTC days** of feature-only live candidate observations
  (schema-v2+). No price/return/PnL/fill/future-book after any D may be opened during
  calibration — enforced physically by the outcome firewall.
- **Definition of "eligible minute" (pinned, closes the council's undefined-denominator
  hole):** a minute is eligible iff the verified feature replay marks it `eligible=True`
  — i.e. `excluded=False` AND the full as-of feature vector is present (short-liq 5m,
  taker share 1m, a10 ratio, normalized funding, ΔOI-4h, OI/funding as-of). Excluded/
  tainted minutes are NOT in the percentile denominator. This population is fixed by the
  replay, not chosen at calibration time; no per-symbol weighting, no re-population.
- **Percentile timing (pinned):** the percentiles below are fixed in THIS draft, before
  any calibration data is examined. Calibration may compute only the threshold VALUES at
  those pre-fixed percentiles over the eligible population. Re-choosing a percentile after
  seeing a distribution is forbidden and would void the freeze.
- **Deterministic threshold-selection rule (UNFROZEN percentiles, fixed BEFORE data):**
  a candidate fires iff ALL hold on the 14-day feature distributions —
  `liq_short_notional_5m ≥ P_liq`, `taker_buy_share_1m ≥ P_taker`,
  `a10_ratio ≤ P_ask`, `normalized_funding ≤ P_fund` (more negative), `ΔOI_4h ≥ P_oi` —
  where each `P_*` is the value at a **pre-registered percentile** of that feature's
  own 14-day distribution over eligible minutes. Proposed percentiles (UNFROZEN,
  Codex to set): P_liq=P90, P_taker=P75, P_ask=P25, P_fund=P25, P_oi=P75. Calibration
  computes the concrete threshold VALUES from the distributions; the percentiles
  themselves are the only reviewable parameters and are fixed before results exist.
  No post-hoc tuning; no per-symbol special-casing.
- **Eligibility / minimum-count failure paths:** if the 14-day window has any UTC day
  with >X% excluded minutes, or fewer than **N_min eligible candidate-minutes** total
  (proposed N_min UNFROZEN), or any trigger feature has a degenerate distribution
  (e.g., all-zero), calibration **FAILS → no freeze → INCONCLUSIVE (collect more)**.
  These failure paths are mandatory, not optional.

## 5. Candidate selection & logs (UNFROZEN)
- Global candidate ordering across symbols by decision time; on ties, by
  turnover-rank of the day's universe snapshot (deterministic).
- Per-symbol **cooldown** and a **daily cap** (values UNFROZEN) to prevent one storm
  from dominating; every suppressed candidate writes a mandatory reason log.
- Candidate manifests carry ONLY the firewall allowlist; each is validated by
  `hflow_outcome_firewall.validate_candidate` before being written.

## 6. Forward-paper observation protocol (UNFROZEN — NOT authorised)
- Entry observation: at the candidate-time quote (requirement §3.3), taker-side, no
  maker fill assumed; exit observation at a fixed horizon (UNFROZEN).
- Realistic cost inputs (UNFROZEN): taker fee + slippage grid, funding paid over the
  hold — modelled as a CONSERVATIVE cost, named as a model not a historical fact.
- **KILLED gates (UNFROZEN):** net-of-cost forward result ≤ 0 on the paper window, or
  it fails to survive the conservative cost, or fewer than **100 paper candidates /
  60 days** (whichever later) — ⇒ KILLED, no live money, no threshold re-tuning.

## 7. Validation, untouched test, promotion
- Calibrate thresholds on the 14-day feature-only window ONLY.
- Forward-paper is the out-of-sample check; a separate untouched forward block is held
  before any promotion discussion.
- **Paper execution is NOT authorised by this document.** Promotion to real money is
  out of scope and requires a separate, later, explicitly-approved decision.

## 7a. No hidden degrees of freedom after calibration (council 2026-07-11)
The complete set of tunable parameters is enumerated and frozen ONCE at Codex review:
{the five percentiles, N_min, X%-excluded-day threshold, cooldown, daily cap, cost/slippage
grid, exit horizon}. There is no other lever. All are fixed BEFORE the 14-day calibration
data and BEFORE any outcome exists. A failed KILLED gate does NOT license re-tuning any of
them — a re-tune is a NEW hypothesis with a new prereg, not a second look at this one. The
slippage grid is reported at every point (0.14/0.31/0.71-class), not chosen to pass.

## 8. Firewall binding
While this file is a draft, `FROZEN_PREREG_SHA256 is None` and the outcome reader
fails closed before opening any file. Freezing means: Codex approves; this file's
sha256 is pinned into the firewall; only a reviewed outcome reader behind that exact
hash may ever read post-D data. No outcome study begins before that.

NO OUTCOMES OR PNL WERE OPENED
