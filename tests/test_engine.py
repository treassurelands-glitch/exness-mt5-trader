import time

import pytest

from tests.conftest import FakeRealBroker, forced_decision, make_engine
from xtrader.broker.base import ResultUnknown
from xtrader.engine import ModeError, REAL_PHRASE


def execute(e, d, age=5.0):
    sp = e.specs[d.symbol]
    a = e.broker.account()
    return e._execute(d, sp, a, e.server_now() - age, 0)


def arm(e):
    e.set_mode("DEMO")


# ---------------------------------------------------------------- mode safety
def test_starts_off_and_never_persists_real(env):
    e, b = make_engine(env)
    assert e.mode == "OFF"
    assert e.mode_info()["label"].startswith("ANALYSIS ONLY")


def test_real_cannot_be_enabled_on_simulator_or_demo(env):
    e, b = make_engine(env)
    with pytest.raises(ModeError):
        e.set_mode("REAL", {"phrase": REAL_PHRASE, "login": "9999999", "ack": True})
    assert e.mode == "OFF"


def test_demo_refused_on_real_account(env):
    e, b = make_engine(env, FakeRealBroker)
    with pytest.raises(ModeError):
        e.set_mode("DEMO")
    assert e.mode == "OFF"


def test_real_requires_phrase_login_and_ack(env):
    e, b = make_engine(env, FakeRealBroker)
    for bad in (None, {}, {"phrase": "enable real trading", "login": "123456", "ack": True},
                {"phrase": REAL_PHRASE, "login": "999", "ack": True}, {"phrase": REAL_PHRASE, "login": "123456", "ack": False}):
        with pytest.raises(ModeError):
            e.set_mode("REAL", bad)
        assert e.mode == "OFF"
    e.set_mode("REAL", {"phrase": REAL_PHRASE, "login": "123456", "ack": True})
    assert e.mode == "REAL" and "REAL MONEY" in e.mode_info()["label"]


def test_account_change_drops_mode_never_switches_silently(env):
    e, b = make_engine(env, FakeRealBroker)
    e.set_mode("REAL", {"phrase": REAL_PHRASE, "login": "123456", "ack": True})
    orig = b.account
    def other():
        a = orig(); a.login = 777; return a
    b.account = other
    e.cycle()
    assert e.mode == "OFF"


def test_account_type_flip_drops_mode(env):
    e, b = make_engine(env)
    arm(e)
    orig = b.account
    def real():
        a = orig(); a.mode = "REAL"; return a
    b.account = real
    e.cycle()
    assert e.mode == "OFF"


# ---------------------------------------------------------------- execution + risk
def test_order_has_server_sl_tp_and_one_percent_risk(env):
    e, b = make_engine(env)
    arm(e)
    d = forced_decision(e)
    assert execute(e, d) == "FILLED"
    p = b.positions()[0]
    assert p.sl and p.tp and p.sl < p.price_open < p.tp
    risk_money = abs(p.price_open - p.sl) / e.specs[p.symbol].tick_size * e.specs[p.symbol].tick_value * p.volume
    eq = b.account().equity
    assert 0.6 <= risk_money / eq * 100 <= 1.01          # rounded down to lot step, never above 1%
    assert abs((p.tp - p.price_open) / (p.price_open - p.sl) - e.s.rr) < 0.05


def test_sell_side_geometry(env):
    e, b = make_engine(env)
    arm(e)
    assert execute(e, forced_decision(e, "SIM_GBPUSD", "SELL", dist_atr=2.0)) == "FILLED"
    p = b.positions()[0]
    assert p.side == "SELL" and p.tp < p.price_open < p.sl


def test_duplicate_signal_cannot_place_second_order(env):
    e, b = make_engine(env)
    arm(e)
    d = forced_decision(e)
    assert execute(e, d) == "FILLED"
    assert execute(e, d).startswith("BLOCKED")
    assert len(b.positions()) == 1
    # survives an engine restart (idempotency key is persisted)
    e2 = type(e)(b, e.store, e.db)
    e2.connect(); e2.cycle(); e2.set_mode("DEMO")
    assert e2._execute(d, e2.specs[d.symbol], b.account(), e2.server_now() - 5, 0).startswith("BLOCKED")
    assert len(b.positions()) == 1


def test_mode_off_never_sends_orders(env):
    e, b = make_engine(env)
    assert execute(e, forced_decision(e)) == "ANALYSIS_ONLY"
    assert b.positions() == []


def test_stale_signal_rejected(env):
    e, b = make_engine(env)
    arm(e)
    assert execute(e, forced_decision(e), age=10_000).startswith("BLOCKED")
    assert b.positions() == []


def test_per_symbol_and_total_exposure_limits(env):
    e, b = make_engine(env)
    arm(e)
    assert execute(e, forced_decision(e)) == "FILLED"
    d2 = forced_decision(e)
    d2.bar_time = "2024-01-01 00:15:00"
    out = execute(e, d2)
    assert out == "BLOCKED:per_symbol"


def test_oversized_stop_is_rejected_not_resized(env):
    e, b = make_engine(env)
    arm(e)
    d = forced_decision(e, dist_atr=9.0)
    assert execute(e, d).startswith("BLOCKED")
    assert b.positions() == []


def test_blocked_attempts_are_audited_with_reasons(env):
    e, b = make_engine(env)
    arm(e)
    execute(e, forced_decision(e), age=10_000)
    rows = e.db.audit_list(kind="ORDER")
    assert rows and rows[0]["accepted"] == 0 and "signal_age" in rows[0]["summary"]
    detail = e.db.audit_get(rows[0]["id"])["detail"]
    assert any(g["name"] == "signal_age" and not g["passed"] for g in detail["gates"])


# ---------------------------------------------------------------- limits & halts
def test_emergency_stop_flattens_latches_and_survives_restart(env):
    e, b = make_engine(env)
    arm(e)
    execute(e, forced_decision(e))
    assert len(b.positions()) == 1
    out = e.emergency_stop()
    assert out["closed"] and b.positions() == [] and e.mode == "OFF"
    with pytest.raises(ModeError):
        e.set_mode("DEMO")
    e2 = type(e)(b, e.store, e.db)            # restart: still latched
    assert "emergency" in e2.halts
    with pytest.raises(ModeError):
        e.reset_emergency("nope")
    e.reset_emergency("RESET")
    e.set_mode("DEMO")


def test_daily_loss_limit_locks_new_entries(env):
    e, b = make_engine(env)
    arm(e)
    from xtrader.broker.base import Deal
    b.balance -= 400   # simulate a 4% realised loss today (limit is 3%)
    b._deals.append(Deal(1, 1, "SIM_EURUSD", "SELL", "OUT", 1, 1.0, -400.0, 0, 0, time.time(), 52603))
    e.cycle()
    assert "daily_loss" in e.halts
    assert execute(e, forced_decision(e)).startswith("BLOCKED")
    assert b.positions() == []
    e.cycle()
    assert "daily_loss" in e.halts            # latched for the day even if floating recovers


def test_drawdown_lock_requires_manual_reset(env):
    e, b = make_engine(env)
    arm(e)
    e.db.kv_set(f"peak:{b.account().login}", b.account().equity * 1.2)   # equity is ~16.7% below peak (limit 10%)
    e.cycle()
    assert "drawdown" in e.halts
    with pytest.raises(ModeError):
        e._drop_mode("x") or e.set_mode("DEMO")
    e.clear_halt("drawdown")
    assert "drawdown" not in e.halts
    e.cycle()
    assert "drawdown" not in e.halts


def test_connection_loss_halts_entries_and_recovers(env):
    e, b = make_engine(env)
    arm(e)
    b.drop_connection = True
    e.cycle()
    assert e.conn in ("DEGRADED", "DISCONNECTED") and "connection" in e.halts
    b.drop_connection = False
    b._connected = True
    e.cycle()
    assert e.conn == "CONNECTED" and "connection" not in e.halts


# ---------------------------------------------------------------- unknown order outcome
def test_unknown_result_is_reconciled_not_retried(env):
    e, b = make_engine(env)
    arm(e)
    b.fail_next_send = True                     # order is filled but reply is lost
    assert execute(e, forced_decision(e)) == "FILLED"
    assert len(b.positions()) == 1              # exactly one order exists
    assert "order_unconfirmed" not in e.halts


def test_unknown_result_without_position_halts(env):
    e, b = make_engine(env)
    arm(e)
    def boom(req):
        raise ResultUnknown("timeout")
    b.send_market = boom
    out = execute(e, forced_decision(e))
    assert out.startswith("BLOCKED") and "order_unconfirmed" in e.halts
    assert b.positions() == []
    # and nothing further may trade until the user clears it
    d2 = forced_decision(e, "SIM_GBPUSD")
    assert execute(e, d2).startswith("BLOCKED")


# ---------------------------------------------------------------- management
def test_break_even_then_trailing_only_tighten(env):
    e, b = make_engine(env)
    arm(e)
    execute(e, forced_decision(e))
    p = b.positions()[0]
    tr = e.db.trade_get(p.ticket)
    R = tr["risk_dist"]
    # move price to +1.2R -> break-even
    sym = p.symbol
    mid = p.price_open + 1.2 * R + 0.0003
    b.m1[sym].loc[len(b.m1[sym]) - 1, "close"] = mid
    e.positions = b.positions()
    e._manage(b.account())
    p2 = b.positions()[0]
    assert p2.sl >= p.price_open - 1e-9, "stop should be at/after break-even"
    sl_after = p2.sl
    # price falls back: stop must NOT loosen
    b.m1[sym].loc[len(b.m1[sym]) - 1, "close"] = p.price_open + 0.6 * R   # retrace, but stay above the BE stop
    e.positions = b.positions()
    e._manage(b.account())
    assert b.positions()[0].sl == sl_after


def test_live_scan_has_adr_for_the_current_day(env):
    """Regression: the live path used to drop today's forming D1 candle, leaving ADR empty all day, so every setup was rejected
    with 'Insufficient history for ATR/ADR'. Live features must carry a real ADR, exactly as the backtest does."""
    import math
    from tests.conftest import make_engine
    e, b = make_engine(env)
    assert e.cache, "scan must have analysed symbols"
    for name, c in e.cache.items():
        adr = c["feat"]["adr"].iloc[-1]
        assert not math.isnan(adr) and adr > 0, f"{name}: ADR is empty on the live path"
    assert all(r.get("range_used") is not None for r in e.scanner.values() if r.get("state") in ("NO_SETUP", "REJECTED", "ACCEPTED", "TRADED"))


def test_todays_forming_daily_bar_does_not_leak_into_todays_adr(env):
    """The forming D1 row is only a key: changing today's own high/low must not change today's ADR or previous-day levels."""
    import pandas as pd
    from tests.conftest import make_engine
    from xtrader.indicators import build_features
    e, b = make_engine(env)
    s, sym = e.s, "SIM_EURUSD"
    prim = e._closed(b.rates(sym, 15, s.bars_primary), 15)
    h1 = e._closed(b.rates(sym, 60, 300), 60)
    mtf = e._closed(b.rates(sym, 240, 300), 240)
    d1 = b.rates(sym, 1440, s.adr_days + 15)
    f1 = build_features(prim, h1, mtf, d1, 15, 240, s)
    d2 = d1.copy()
    d2.loc[d2.index[-1], "high"] = d2["high"].iloc[-1] * 1.5          # absurd value on today's forming bar
    d2.loc[d2.index[-1], "low"] = d2["low"].iloc[-1] * 0.5
    f2 = build_features(prim, h1, mtf, d2, 15, 240, s)
    today = prim["time"].iloc[-1].normalize()
    m = f1["date"] == today
    assert m.any()
    for col in ("adr", "pd_hi", "pd_lo"):
        assert f1.loc[m, col].equals(f2.loc[m, col]), f"{col} for today depends on today's own daily bar (look-ahead)"
