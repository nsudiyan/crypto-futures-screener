#!/usr/bin/env python3
"""No-network tests for the H-FLOW outcome firewall. No real PnL, no outcome data."""
from __future__ import annotations

import json
import hflow_outcome_firewall as F


# A clean candidate uses the real feature-schema names (none are outcome tokens).
CLEAN = {
    "decision_ts": 1783762800000,
    "symbol": "BTCUSDT",
    "feature_schema_sha256": "0" * 64,
    "universe_snapshot_id": "top150@2026-07-01T00:00Z",
    "candidate_id": "BTCUSDT-1783762800000",
    "feature_values": {
        "liq_short_notional_5m": 125000.0,
        "liq_short_count_5m": 7,
        "taker_buy_share_1m": 0.71,
        "taker_total_notional_1m": 980000.0,
        "a10_ratio": 0.42,
        "a10_asof_recv_ms": 1783762799880,
        "oi_value": 21084030.2,
        "oi_age_ms": 1200,
        "funding_rate": -0.0004,
        "funding_age_ms": 1200,
    },
    "exclusion_flags": ["zero_short_liq"],   # list of reason strings (values, not keys)
}


def test_clean_validates_and_roundtrips():
    out = F.validate_candidate(json.loads(json.dumps(CLEAN)))
    assert out == CLEAN, "exact candidate fields must survive round-trip unchanged"
    assert not F._scan_forbidden(out), "clean output must contain no forbidden keys"
    print("  ✓ clean candidate validates + exact round-trip + no forbidden keys")


def test_non_allowlisted_toplevel_rejected():
    for bad_key in ("entry", "pnl", "note", "score"):
        m = dict(CLEAN); m[bad_key] = 1
        try:
            F.validate_candidate(m); raise AssertionError(f"{bad_key} must be rejected")
        except F.FirewallError:
            pass
    print("  ✓ any non-allowlisted top-level key rejected")


def test_nested_forbidden_key_rejected():
    for bad in ("mfe", "mae", "exit_price", "entry", "fill", "pnl", "funding_pnl",
                "realized_return", "win", "outcome_price"):
        m = json.loads(json.dumps(CLEAN))
        m["feature_values"][bad] = 1.0
        try:
            F.validate_candidate(m); raise AssertionError(f"nested {bad} must be rejected")
        except F.FirewallError:
            pass
    # deeply nested (feature_values -> dict -> forbidden)
    m = json.loads(json.dumps(CLEAN))
    m["feature_values"]["book"] = {"ask_depletion": 0.3, "exit_price": 100.0}
    try:
        F.validate_candidate(m); raise AssertionError("deeply nested exit_price must be rejected")
    except F.FirewallError:
        pass
    print("  ✓ nested & deeply-nested forbidden keys rejected")


def test_no_false_rejection_on_real_vocabulary():
    # every real H-FLOW feature key + normalized/ΔOI additions must be accepted as KEYS
    m = json.loads(json.dumps(CLEAN))
    for ok in ("normalized_funding", "delta_oi_4h", "doi_4h", "ask_depletion_ratio",
               "funding_asof_recv_ms", "taker_buy_share_1m"):
        m["feature_values"][ok] = 1.0
    # every real exclusion-reason string must be accepted as a VALUE (window≠win token)
    m["exclusion_flags"] = ["window_before_data_start", "window_after_data_end",
                            "no_taker_flow", "stale_book", "stale_ticker", "duplicate_row",
                            "order_conflict", "unknown_unit", "insufficient_book_history",
                            "no_book_asof", "no_ticker_asof", "zero_short_liq"]
    F.validate_candidate(m)   # must not raise
    print("  ✓ no false rejection on the real feature keys + exclusion-reason values")


# ── permanent regressions for the 8 bypasses the adversarial council confirmed ──
COUNCIL_BYPASSES = [
    {"feature_values": {"entryprice": 100.5}},                      # concatenation
    {"feature_values": {"exitPrice": 200.0}},                       # camelCase
    {"exclusion_flags": {"realizedpnl": 9.0, "winflag": True, "outcomeknown": 1}},
    {"feature_values": {"maxmfe": 12.3, "maxmae": -4.1}},           # mfe/mae fused
    {"symbol": "BTCUSDT", "feature_values": {"returns": [0.12, -0.03]}},  # plural
    {"symbol": "BTCUSDT", "feature_values": {"exitprice": 43120.0, "netpnl": 9.3}},
    {"exclusion_flags": ["realized_return_0_042", "exit_filled_43010", "pnl_positive"]},  # string list
    {"candidate_id": "ret=+0.042;pnl=+130usd;win=1;exit_price=43010"},   # string value channel
]


def test_council_bypasses_now_rejected():
    for i, m in enumerate(COUNCIL_BYPASSES):
        try:
            F.validate_candidate(json.loads(json.dumps(m)))
            raise AssertionError(f"council bypass #{i} STILL accepted: {m}")
        except F.FirewallError:
            pass
    print(f"  ✓ all {len(COUNCIL_BYPASSES)} council-confirmed bypasses now rejected")


def test_feature_schema_allowlist_closes_bare_number_channel():
    schema = set(CLEAN["feature_values"])          # frozen allowed feature names
    F.validate_candidate(json.loads(json.dumps(CLEAN)), feature_schema=schema)  # ok
    for smuggle in ({"f1": 0.042, "f2": 43010.0},  # innocent-named bare numbers
                    {"v": 43010.0}, {"entryprice": 1.0}):
        m = json.loads(json.dumps(CLEAN)); m["feature_values"] = smuggle
        try:
            F.validate_candidate(m, feature_schema=schema)
            raise AssertionError(f"schema allowlist let unknown feature through: {smuggle}")
        except F.FirewallError:
            pass
    print("  ✓ feature_schema allowlist rejects unknown/bare-number feature keys")


def test_cli_non_json_and_size_guard():
    import io, contextlib, tempfile, os
    with tempfile.TemporaryDirectory() as d:
        # a non-JSON 'outcome' file must NOT crash validate (Codex/council lens 4)
        p = os.path.join(d, "outcomes.csv")
        open(p, "w").write("ts,entry_price,pnl\n1,100,50\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = F.main(["validate", p])
        assert rc == 2 and json.loads(buf.getvalue())["accepted"] is False, "non-JSON must be a clean reject, not a crash"
        # size cap: an oversized file is refused before full interpretation
        big = os.path.join(d, "big.json"); open(big, "w").write("{" + '"x":1,' * 200000 + '"y":2}')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = F.main(["validate", big])
        assert rc == 2, "oversized manifest must be refused"
    print("  ✓ validate: non-JSON rejected cleanly (no crash); oversized refused")


def test_outcome_reader_fails_closed_no_hash():
    # nonexistent path + no hash: must raise FirewallError (SEALED), NOT FileNotFoundError
    try:
        F.open_outcome_reader("/definitely/not/a/real/path.jsonl", frozen_prereg_hash=None)
        raise AssertionError("outcome reader must fail closed without a hash")
    except FileNotFoundError:
        raise AssertionError("reader OPENED the file — it must fail closed BEFORE opening")
    except F.FirewallError as e:
        assert "SEALED" in str(e)
    print("  ✓ outcome reader fails closed before opening (no hash)")


def test_outcome_reader_sealed_even_with_valid_format_hash():
    # a well-formed 64-hex hash still fails while the prereg is a draft (FROZEN is None)
    assert F.FROZEN_PREREG_SHA256 is None, "prereg must be unfrozen in draft phase"
    try:
        F.open_outcome_reader("/definitely/not/a/real/path.jsonl", frozen_prereg_hash="a" * 64)
        raise AssertionError("must stay sealed while draft")
    except FileNotFoundError:
        raise AssertionError("reader OPENED the file — must fail closed while draft")
    except F.FirewallError as e:
        assert "SEALED" in str(e)
    print("  ✓ outcome reader stays sealed even with a valid-format hash (draft)")


def test_cli_modes():
    import io, contextlib
    # validate mode accepts clean, prints no forbidden keys
    import tempfile, os
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "c.json"); open(p, "w").write(json.dumps(CLEAN))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = F.main(["validate", p])
        assert rc == 0 and "NO OUTCOMES OR PNL WERE OPENED" in buf.getvalue()
        assert not F._scan_forbidden(json.loads(buf.getvalue().splitlines()[0])["candidate"])
        # validate rejects a forbidden manifest with non-zero rc
        bad = json.loads(json.dumps(CLEAN)); bad["feature_values"]["pnl"] = 1
        open(p, "w").write(json.dumps(bad))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = F.main(["validate", p])
        assert rc == 2 and json.loads(buf.getvalue())["accepted"] is False
        # open-outcome fails closed
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = F.main(["open-outcome", "/no/such/file"])
        assert rc == 3 and "NO OUTCOMES OR PNL WERE OPENED" in buf.getvalue()
    print("  ✓ CLI: validate accepts/rejects; open-outcome fails closed")


if __name__ == "__main__":
    test_clean_validates_and_roundtrips()
    test_non_allowlisted_toplevel_rejected()
    test_nested_forbidden_key_rejected()
    test_no_false_rejection_on_real_vocabulary()
    test_council_bypasses_now_rejected()
    test_feature_schema_allowlist_closes_bare_number_channel()
    test_cli_non_json_and_size_guard()
    test_outcome_reader_fails_closed_no_hash()
    test_outcome_reader_sealed_even_with_valid_format_hash()
    test_cli_modes()
    print("ALL FIREWALL CHECKS PASSED — NO OUTCOMES OR PNL WERE OPENED")
