"""調降 isolated 槓桿前自動補保證金（plan docs/plans/2026-10-14-isolated-margin-topup.md）。"""
import pytest

from src import instrument, monitor, resilience
from src.resilience import VERIFIED_OK


# ── Task 1：純函式 ───────────────────────────────────────────────
def test_topup_matches_live_incident_numbers():
    # 2026-10-15 實跑數字：posValue / marginUsed / 目標槓桿 → 補額
    assert instrument.isolated_margin_topup(30.05, 6.96, 1) == pytest.approx(24.59, abs=0.01)   # DELL
    assert instrument.isolated_margin_topup(29.93, 5.13, 3) == pytest.approx(6.35, abs=0.01)    # SNDK
    assert instrument.isolated_margin_topup(33.63, 4.03, 3) == pytest.approx(8.68, abs=0.01)    # SMSN


def test_topup_zero_when_margin_already_sufficient():
    assert instrument.isolated_margin_topup(30.0, 31.5, 1) == 0.0     # 已夠 → 不補
    assert instrument.isolated_margin_topup(30.0, 30.0, 1) == 0.0     # 剛好夠 → 不補（不為了緩衝多付）


def test_topup_buffer_scales_with_size():
    # 大部位：緩衝取 2%（100）而非固定 1.5
    assert instrument.isolated_margin_topup(10000.0, 100.0, 2) == pytest.approx(5000.0, abs=0.01)


def test_topup_defensive_inputs():
    assert instrument.isolated_margin_topup(0.0, 0.0, 1) == 0.0
    assert instrument.isolated_margin_topup(30.0, 5.0, 0) == 0.0
    assert instrument.isolated_margin_topup(30.0, 5.0, -1) == 0.0


# ── Task 1：monitor 部位 dict 帶 margin_used ─────────────────────
def test_parse_positions_carries_margin_used():
    data = {"assetPositions": [{"type": "oneWay", "position": {
        "coin": "xyz:DELL", "szi": "0.06", "entryPx": "513.01",
        "leverage": {"type": "isolated", "value": 4, "rawUsd": "-23.09"},
        "positionValue": "30.05", "unrealizedPnl": "-0.86", "marginUsed": "6.96",
    }}]}
    pos = monitor._parse_positions(data, dex="xyz")["xyz:DELL"]
    assert pos["margin_used"] == pytest.approx(6.96)
    assert pos["notional"] == pytest.approx(30.05)
    assert pos["leverage"] == 4 and pos["leverage_type"] == "isolated"


def test_parse_positions_margin_used_defaults_to_zero():
    data = {"assetPositions": [{"position": {"coin": "BTC", "szi": "0.1", "leverage": {"type": "cross", "value": 40}}}]}
    assert monitor._parse_positions(data)["BTC"]["margin_used"] == 0.0


# ── Task 1：ResilientExchange.update_isolated_margin ────────────
class _FakeSDK:
    def __init__(self, fail=0):
        self.fail = fail; self.calls = 0
    def update_isolated_margin(self, amount, name):
        self.calls += 1
        if self.calls <= self.fail:
            raise ConnectionError("Connection reset by peer")
        return {"status": "ok", "response": {"type": "default"}}


def test_wrapper_topup_verify_true_skips_resend():
    sdk = _FakeSDK(fail=99)
    rex = resilience.ResilientExchange(sdk)
    assert rex.update_isolated_margin(24.59, "xyz:DELL", _verify=lambda: True) == VERIFIED_OK
    assert sdk.calls == 1                       # 驗證已送達 → 不重送（避免重複補錢）


def test_wrapper_topup_verify_false_resends():
    sdk = _FakeSDK(fail=1)
    rex = resilience.ResilientExchange(sdk)
    res = rex.update_isolated_margin(24.59, "xyz:DELL", _verify=lambda: False)
    assert res["status"] == "ok" and sdk.calls == 2


def test_wrapper_topup_without_verify_does_not_retry():
    sdk = _FakeSDK(fail=99)
    rex = resilience.ResilientExchange(sdk)
    with pytest.raises(ConnectionError):
        rex.update_isolated_margin(24.59, "xyz:DELL")
    assert sdk.calls == 1


def test_wrapper_topup_strips_verify_before_sdk():
    class Strict:
        def update_isolated_margin(self, amount, name):   # 不接受 _verify
            return {"status": "ok"}
    rex = resilience.ResilientExchange(Strict())
    assert rex.update_isolated_margin(1.0, "xyz:DELL", _verify=lambda: True)["status"] == "ok"
