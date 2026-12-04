"""Engine-level execution confirmation. SIMULATOR only: these prove our handling of broker results (DONE/PLACED/PARTIAL/rejected),
NOT that a real Exness/MT5 terminal behaves this way. A BUY/SELL here is a simulated order, never a real MT5 test."""
import time

from tests.conftest import forced_decision, make_engine
from xtrader.broker.base import OrderResult


def run(e, d, age=5.0):
    return e._execute(d, e.specs[d.symbol], e.broker.account(), e.server_now() - age, 0)


def order_audit(e):
    row = e.db.audit_list(kind="ORDER")[0]
    return e.db.audit_get(row["id"])


def test_simulated_buy_and_sell_are_filled_protected_and_audited(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    assert run(e, forced_decision(e, "SIM_EURUSD", "BUY")) == "FILLED"
    assert run(e, forced_decision(e, "SIM_GBPUSD", "SELL", dist_atr=2.0)) == "FILLED"
    sides = {p.symbol: p for p in b.positions()}
    assert sides["SIM_EURUSD"].side == "BUY" and sides["SIM_GBPUSD"].side == "SELL"
    for p in sides.values():
        assert p.sl and p.tp, "SL and TP must be on the position"
        tr = e.db.trade_get(p.ticket)
        assert tr["volume"] == p.volume and tr["risk_money"] > 0
    ad = order_audit(e)
    assert ad["detail"]["final_status"] == "FILLED" and ad["detail"]["broker_result"]["status"] == "FILLED"
    assert any(g["name"] == "protection" and g["passed"] for g in ad["detail"]["gates"])


def test_placed_without_confirmed_position_is_not_a_fill_and_halts(env):
    e, b = make_engine(env)
    e._flatten_pause = 0.0
    e.set_mode("DEMO")
    b.force_status = "PLACED"
    out = run(e, forced_decision(e))
    assert out == "BLOCKED:order_send" and b.positions() == []
    assert "order_unconfirmed" in e.halts and b.sent_count == 0
    ad = order_audit(e)
    assert ad["accepted"] in (0, False) and ad["detail"]["final_status"] == "UNKNOWN"
    assert e.db.trades_all() == [], "an unconfirmed order must not be recorded as a trade"


def test_placed_then_position_found_is_reconciled_to_actual_fill(env):
    e, b = make_engine(env)
    e._flatten_pause = 0.0
    e.set_mode("DEMO")
    d = forced_decision(e)
    orig = b.send_market
    def placed_but_filled(req):
        r = orig(req)                                  # position really exists at the broker ...
        return OrderResult(False, 10008, "placed", status="PLACED", requested_volume=req.volume)   # ... but reply says only PLACED
    b.send_market = placed_but_filled
    assert run(e, d) == "FILLED"
    assert len(b.positions()) == 1 and b.sent_count == 1, "no second order may be sent"
    assert "order_unconfirmed" not in e.halts


def test_unknown_result_never_resends(env):
    e, b = make_engine(env)
    e._flatten_pause = 0.0
    e.set_mode("DEMO")
    b.fail_next_send = True                            # filled, but reply lost
    assert run(e, forced_decision(e)) == "FILLED"
    assert b.sent_count == 1 and len(b.positions()) == 1


def test_partial_fill_records_actual_volume_and_risk(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    b.partial_fraction = 0.5
    assert run(e, forced_decision(e)) == "PARTIAL"
    p = b.positions()[0]
    tr = e.db.trade_get(p.ticket)
    ad = order_audit(e)
    req_vol = ad["detail"]["requested_volume"]
    assert p.volume < req_vol and tr["volume"] == p.volume
    full_risk = e.specs[p.symbol]
    from xtrader import risk
    assert abs(tr["risk_money"] - risk.loss_per_lot(full_risk, tr["risk_dist"]) * p.volume) < 0.01
    assert ad["detail"]["final_status"] == "PARTIAL" and "PARTIAL" in ad["summary"]


def test_broker_rejection_is_recorded_with_real_status_and_not_retried(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    b.send_market = lambda req: OrderResult(False, 10006, "Request rejected", status="REJECTED", requested_volume=req.volume)
    assert run(e, forced_decision(e)) == "BLOCKED:order_send"
    ad = order_audit(e)
    assert ad["detail"]["broker_result"]["retcode"] == 10006 and ad["detail"]["final_status"] == "REJECTED"
    assert e.db.trades_all() == [] and b.positions() == []


def test_duplicate_signal_is_blocked(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    d = forced_decision(e)
    assert run(e, d) == "FILLED"
    assert run(e, d) == "BLOCKED:duplicate_signal" and b.sent_count == 1


def test_missing_sl_tp_is_reapplied_or_position_closed_and_halted(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    orig = b.send_market
    def strip(req):
        r = orig(req)
        b._pos[r.ticket].sl = b._pos[r.ticket].tp = 0.0          # broker "lost" the protection
        return r
    b.send_market = strip
    assert run(e, forced_decision(e)) == "FILLED"
    p = b.positions()[0]
    assert p.sl and p.tp and "protection_failed" not in e.halts          # re-applied and confirmed
    # now make modify fail as well -> position must be closed and a halt raised
    e.halts.clear()
    b.modify_sltp = lambda t, sl, tp: OrderResult(False, 10016, "invalid stops", status="REJECTED")
    assert run(e, forced_decision(e, "SIM_GBPUSD", dist_atr=2.0)) == "FILLED"
    assert "protection_failed" in e.halts and all(p.symbol != "SIM_GBPUSD" for p in b.positions())
    ad = order_audit(e)
    assert any(g["name"] == "protection" and not g["passed"] for g in ad["detail"]["gates"])


def test_account_switch_resets_mode_and_blocks_execution(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    orig = b.account
    def other():
        a = orig(); a.login = 777; return a
    b.account = other
    e.cycle()
    assert e.mode == "OFF"
    assert run(e, forced_decision(e)) == "ANALYSIS_ONLY" and b.sent_count == 0


def test_real_mode_requires_deliberate_confirmation_and_sim_cannot_be_real(env):
    import pytest
    from tests.conftest import FakeRealBroker
    from xtrader import engine as eng
    e, b = make_engine(env, FakeRealBroker)
    with pytest.raises(eng.ModeError):
        e.set_mode("REAL")
    with pytest.raises(eng.ModeError):
        e.set_mode("REAL", {"login": 123456, "phrase": "wrong"})
    assert e.mode == "OFF" and b.sent_count == 0


def test_breakeven_and_trailing_are_recorded_only_when_broker_confirms(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    assert run(e, forced_decision(e)) == "FILLED"
    p = b.positions()[0]
    sp = e.specs[p.symbol]
    sl0 = p.sl
    tr = e.db.trade_get(p.ticket)
    tk_price = p.price_open + 1.2 * tr["risk_dist"]                  # move the market so that BE/trail is due
    orig_tick = b.tick
    from xtrader.broker.base import Tick
    def moved(sym):
        t = orig_tick(sym)
        if sym == p.symbol:
            return Tick(bid=round(tk_price, sp.digits), ask=round(tk_price + sp.spread_points * sp.point, sp.digits), time=time.time())
        return t
    b.tick = moved
    # refused modification: nothing may be recorded as successful
    real_mod = b.modify_sltp
    b.modify_sltp = lambda t, sl, tp: OrderResult(False, 10016, "refused", status="REJECTED")
    e.positions = b.positions()
    e._manage(e.account)
    rows = [r for r in e.db.audit_list(kind="MANAGE")]
    assert rows and all(not r["accepted"] for r in rows) and all("FAILED" in r["summary"] for r in rows)
    assert b.positions()[0].sl == sl0
    # accepted modification: recorded as success and the SL really moved (only ever tightened)
    b.modify_sltp = real_mod
    e._manage(e.account)
    new = b.positions()[0].sl
    assert new > sl0
    ok_rows = [r for r in e.db.audit_list(kind="MANAGE") if r["accepted"]]
    assert ok_rows


def test_failed_management_close_is_not_recorded_as_success(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    e.store.update({"max_bars_in_trade": 1})
    assert run(e, forced_decision(e)) == "FILLED"
    p = b.positions()[0]
    p.time -= 10 * 3600
    b.fail_close.add(p.ticket)
    e.positions = b.positions()
    e._manage(e.account)
    rows = e.db.audit_list(kind="MANAGE")
    assert rows and not rows[0]["accepted"] and "FAILED" in rows[0]["summary"]
    assert len(b.positions()) == 1


def test_stale_spec_is_refreshed_before_sizing_and_invalid_spec_rejected(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    b.specs["SIM_EURUSD"].volume_step = 0.0                         # terminal now reports an unusable specification
    out = run(e, forced_decision(e))
    assert out == "BLOCKED:spec_valid" and b.sent_count == 0
