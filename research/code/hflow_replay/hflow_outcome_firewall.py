#!/usr/bin/env python3
"""H-FLOW outcome firewall (task: CLAUDE_TASK_HFLOW_OUTCOME_FIREWALL_DRAFT.md).

A physical boundary that makes it impossible to accidentally open an outcome / PnL
field while the H-FLOW-01 preregistration is still a DRAFT.

Two guarantees:
  1. A candidate manifest may carry ONLY the fixed allowlist below. Any non-allowlisted
     top-level key, or ANY key at ANY nesting depth whose name is a forbidden
     outcome-token (entry/exit/price/return/pnl/funding_pnl/win/outcome/fill/mfe/mae),
     is rejected.
  2. The outcome reader FAILS CLOSED before opening any file unless an explicit
     frozen-prereg hash is supplied AND matches the module's frozen hash. The prereg
     is a DRAFT, so `FROZEN_PREREG_SHA256 is None` ⇒ the reader can never open a file.

This module reads NO real price/return/PnL/fill/future data. It only validates the
shape of candidate/data-quality manifests. Nothing here runs an outcome study.
"""
from __future__ import annotations

import argparse
import json
import re
import sys

# Frozen-prereg hash. Stays None until Codex reviews and the prereg is frozen.
# While None, the outcome reader is permanently sealed.
FROZEN_PREREG_SHA256: str | None = None

# The ONLY keys a candidate manifest may carry (task Deliverable A.1).
CANDIDATE_ALLOWLIST = frozenset({
    "decision_ts", "symbol", "feature_schema_sha256", "universe_snapshot_id",
    "feature_values", "exclusion_flags", "candidate_id",
})

# Outcome-field tokens rejected at any nesting depth (task A.2). SUBSTRING-matched, not
# whole-token — the adversarial council (2026-07-11) proved whole-token matching lets
# concatenations/camelCase/plurals through (entryprice, exitPrice, netpnl, maxmfe,
# returns). Substrings are calibrated to have ZERO false positives against the real
# H-FLOW vocabulary (feature keys, allowlist keys, exclusion-reason strings, symbol/
# hex ids). "win" is substring-safe in KEYS (no legit key contains it) but only
# whole-token-safe in VALUES (the legit reason string "window_*" contains "win").
KEY_SUBSTR = frozenset({"entry", "exit", "price", "return", "pnl", "fill", "mfe",
                        "mae", "outcome", "win", "funding_pnl"})
# For string VALUES: drop "price" (a snapshot id could legitimately contain it) and use
# whole-token for "win" (so a "window_*" reason value is not false-rejected).
VALUE_SUBSTR = frozenset({"entry", "exit", "return", "pnl", "fill", "mfe", "mae",
                          "outcome", "funding_pnl"})
VALUE_WHOLE = frozenset({"win"})
FORBIDDEN_EXACT = frozenset({"funding_pnl"})


class FirewallError(ValueError):
    """A manifest tried to carry a disallowed or outcome-shaped field/value, or the
    outcome reader was invoked without a valid frozen-prereg hash."""


def _tokens(name: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", str(name).lower()) if t}


def _key_forbidden(name) -> bool:
    low = str(name).lower()
    return (low in FORBIDDEN_EXACT or any(s in low for s in KEY_SUBSTR))


def _value_forbidden(s: str) -> bool:
    low = str(s).lower()
    return any(sub in low for sub in VALUE_SUBSTR) or bool(_tokens(low) & VALUE_WHOLE)


def _scan_forbidden(obj, path: str = "") -> list[str]:
    """Recursively collect paths of every forbidden dict KEY *or* string VALUE."""
    bad: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            here = f"{path}.{k}" if path else str(k)
            if _key_forbidden(k):
                bad.append("key:" + here)
            bad += _scan_forbidden(v, here)
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            bad += _scan_forbidden(v, f"{path}[{i}]")
    elif isinstance(obj, str):
        if _value_forbidden(obj):
            bad.append("value:" + path)
    return bad


def validate_candidate(manifest: dict, feature_schema=None) -> dict:
    """Return the manifest unchanged iff it is a clean candidate/data-quality record.
    Raise FirewallError otherwise. Never opens or reads any outcome data.

    `feature_schema` (optional): a frozen allowlist of exact feature names. When
    supplied, `feature_values` keys must be a SUBSET of it — the strong defence against
    the bare-number value channel (an outcome number smuggled under an innocent key
    like `f1`/`v`). Codex owns the frozen feature contract; until it exists, the
    hardened token/value blocklist below is the fallback and CANNOT stop a bare number
    under an arbitrary innocent key (documented residual)."""
    if not isinstance(manifest, dict):
        raise FirewallError("candidate manifest must be a JSON object")
    extra = set(manifest) - CANDIDATE_ALLOWLIST
    if extra:
        raise FirewallError(f"non-allowlisted top-level key(s): {sorted(extra)}")
    bad = _scan_forbidden(manifest)
    if bad:
        raise FirewallError(f"forbidden outcome-field name(s)/value(s) at: {sorted(bad)}")
    if feature_schema is not None:
        fv = manifest.get("feature_values")
        if not isinstance(fv, dict):
            raise FirewallError("feature_values must be an object when a feature_schema is enforced")
        unknown = set(fv) - set(feature_schema)
        if unknown:
            raise FirewallError(f"feature name(s) not in the frozen feature_schema: {sorted(unknown)}")
    return manifest


def open_outcome_reader(path: str, frozen_prereg_hash: str | None = None):
    """Outcome reader. FAILS CLOSED *before* opening `path` unless a frozen-prereg hash
    is supplied and equals the module's FROZEN_PREREG_SHA256. While the prereg is a
    draft (FROZEN_PREREG_SHA256 is None), this can never open a file."""
    if FROZEN_PREREG_SHA256 is None:
        raise FirewallError(
            "outcome reader SEALED: prereg is still a DRAFT (no frozen hash exists) — "
            "failing closed, file not opened")
    if not frozen_prereg_hash:
        raise FirewallError(
            "outcome reader SEALED: no --frozen-prereg-hash supplied — failing closed, "
            "file not opened")
    if not re.fullmatch(r"[0-9a-f]{64}", str(frozen_prereg_hash)):
        raise FirewallError("outcome reader SEALED: hash is not a 64-hex sha256 — failing closed")
    if frozen_prereg_hash != FROZEN_PREREG_SHA256:
        raise FirewallError(
            "outcome reader SEALED: supplied hash does not match the frozen prereg — "
            "failing closed, file not opened")
    # Unreachable while draft. When frozen, a reviewed outcome reader would live here.
    raise FirewallError("outcome reader not implemented in draft phase")  # pragma: no cover


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="H-FLOW outcome firewall (draft phase)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="validate a candidate/data-quality manifest (default mode)")
    v.add_argument("manifest", nargs="?", default="-",
                   help="path to a JSON candidate manifest; default '-' = stdin")
    o = sub.add_parser("open-outcome", help="attempt to open an outcome file (fails closed while draft)")
    o.add_argument("path")
    o.add_argument("--frozen-prereg-hash", default=None)
    a = ap.parse_args(argv)

    if a.cmd == "validate":
        # stdin by default. A file arg is read defensively: size-capped (a candidate
        # manifest is tiny; refuse to slurp a large outcome dump) and JSON errors are
        # caught (never crash mid-read). `validate` is a candidate-manifest linter only;
        # it is NOT the outcome gate — the sealed open_outcome_reader is.
        MAX_BYTES = 1_000_000
        if a.manifest == "-":
            raw = sys.stdin.read(MAX_BYTES + 1)
        else:
            import os
            if os.path.isfile(a.manifest) and os.path.getsize(a.manifest) > MAX_BYTES:
                print(json.dumps({"accepted": False,
                                  "error": f"manifest exceeds {MAX_BYTES} bytes — refusing to read (not a candidate manifest?)"}))
                return 2
            with open(a.manifest, "r", encoding="utf-8", errors="strict") as fh:
                raw = fh.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            print(json.dumps({"accepted": False, "error": "input exceeds size cap — refused"}))
            return 2
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            print(json.dumps({"accepted": False, "error": f"not a JSON candidate manifest: {e}"}))
            return 2
        try:
            clean = validate_candidate(parsed)
        except FirewallError as e:
            print(json.dumps({"accepted": False, "error": str(e)}))
            return 2
        print(json.dumps({"accepted": True, "candidate": clean}, sort_keys=True))
        print("NO OUTCOMES OR PNL WERE OPENED")
        return 0

    # open-outcome: must fail closed
    try:
        open_outcome_reader(a.path, a.frozen_prereg_hash)
    except FirewallError as e:
        print(json.dumps({"opened": False, "error": str(e)}))
        print("NO OUTCOMES OR PNL WERE OPENED")
        return 3
    return 0  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
