"""Manual BUY/SELL from the dashboard. SIMULATOR only: proves our gating, not a real MT5 fill."""
import pytest
from tests.conftest import FakeRealBroker, make_engine
from xtrader.engine import ModeError


def loosen_sim_spread(e):
    # the simulator's spreads are wide relative to its M15 ATR; widen ONLY this test's spread allowance so the fill path is exercised
    e.store.update({"max_spread_pct_of_sl": 50})


def test_manual_order_is_blocked_by_the_spread_gate_under_default_settings(env):
    e, b = make_engine(env)
    r = e.manual_order("SIM_EURUSD", "BUY")
    assert not r["ok"] and r["outcome"] == "BLOCKED:spread" and "Spread" in r["reason"] and b.positions() == []


def test_manual_buy_and_sell_on_demo_with_auto_trade_off_are_protected_and_audited(env):
    e, b = make_engine(env)
    assert e.mode == "OFF"
    loosen_sim_spread(e)
    r = e.manual_order("SIM_EURUSD", "BUY")
    assert r["ok"], r
    r2 = e.manual_order("SIM_GBPUSD", "SELL")
    assert r2["ok"], r2
    ps = {p.symbol: p for p in b.positions()}
    assert ps["SIM_EURUSD"].side == "BUY" and ps["SIM_GBPUSD"].side == "SELL"
    assert all(p.sl and p.tp for p in ps.values())
    assert any(a["kind"] == "MANUAL" for a in e.db.audit_list(kind="MANUAL"))
    assert e.mode == "OFF"            # a manual order never arms automatic trading


def test_manual_order_blocked_on_real_account_unless_real_mode_armed(env):
    e, b = make_engine(env, FakeRealBroker)
    with pytest.raises(ModeError):
        e.manual_order("SIM_EURUSD", "BUY")
    assert b.positions() == []


def test_manual_order_blocked_by_emergency_latch(env):
    e, b = make_engine(env)
    e.emergency_stop()
    with pytest.raises(ModeError):
        e.manual_order("SIM_EURUSD", "BUY")
    assert b.positions() == []


def test_manual_order_still_passes_the_risk_gates(env):
    e, b = make_engine(env)
    e.store.update({"max_open_positions": 1, "max_spread_pct_of_sl": 50})
    assert e.manual_order("SIM_EURUSD", "BUY")["ok"]
    r = e.manual_order("SIM_GBPUSD", "SELL")
    assert not r["ok"] and r["outcome"].startswith("BLOCKED")
    assert len(b.positions()) == 1


def test_bad_side_and_unknown_symbol_rejected(env):
    e, _ = make_engine(env)
    with pytest.raises(ModeError):
        e.manual_order("SIM_EURUSD", "HOLD")
    with pytest.raises(ModeError):
        e.manual_order("NOPE", "BUY")
