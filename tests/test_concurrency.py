"""Emergency stop versus order submission. Uses the SIMULATOR broker with pause hooks - it proves our locking logic,
NOT behaviour of a real MT5 terminal."""
import random
import threading
import time

import pytest

from tests.conftest import forced_decision, make_engine
from xtrader import engine as eng


def run_execute(e, d, out, key="r", age=5.0):
    sp = e.specs[d.symbol]
    out[key] = e._execute(d, sp, e.broker.account(), e.server_now() - age, 0)


def start(target, *a):
    t = threading.Thread(target=target, args=a, daemon=True)
    t.start()
    return t


def test_emergency_while_order_waits_before_send_blocks_the_order(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    b.check_gate = threading.Event()                    # order is parked inside the broker preflight
    out = {}
    t1 = start(run_execute, e, forced_decision(e), out)
    assert b.check_entered.wait(5)
    rep = e.emergency_stop()                             # activated while the order is waiting to execute
    assert rep["halted"] and rep["confirmed_flat"] is True and not rep["in_flight_wait_timed_out"]
    b.check_gate.set()                                   # now let the parked order continue
    t1.join(10)
    assert out["r"] == "BLOCKED:final_recheck", out
    assert b.sent_count == 0 and b.positions() == []
    row = e.db.audit_list(kind="ORDER")[0]
    gates = e.db.audit_get(row["id"])["detail"]["gates"]
    assert any(g["name"] == "final_recheck" and not g["passed"] and "emergency" in g["detail"] for g in gates)


def test_emergency_during_send_waits_then_flattens_the_fill(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    b.send_gate = threading.Event()                      # order is inside the critical section, parked in send
    out, rep = {}, {}
    t1 = start(run_execute, e, forced_decision(e), out)
    assert b.send_entered.wait(5)
    t2 = start(lambda: rep.update(e.emergency_stop()))
    time.sleep(0.4)
    assert e._emergency.is_set(), "latch must be set immediately, before any waiting"
    assert t2.is_alive(), "emergency_stop must wait for the in-flight order (mutual exclusion)"
    b.send_gate.set()
    t1.join(10); t2.join(15)
    assert out["r"] == "FILLED"                          # it was already past the final re-check, so it completes ...
    assert rep["confirmed_flat"] is True and len(rep["closed"]) == 1      # ... and the emergency flatten then closes it
    assert b.positions() == [] and rep["failed"] == []
    # nothing can be submitted after the emergency was confirmed
    d2 = forced_decision(e, "SIM_GBPUSD", dist_atr=2.0)
    out2 = {}
    run_execute(e, d2, out2, "x")
    assert out2["x"] == "ANALYSIS_ONLY" and b.sent_count == 1          # mode is OFF after an emergency
    # even if the mode were somehow forced back on, the latch alone still blocks submission
    e.mode, e.armed_login = "DEMO", b.account().login
    out3 = {}
    run_execute(e, d2, out3, "y")
    assert out3["y"].startswith("BLOCKED") and b.sent_count == 1


def test_emergency_wait_timeout_still_flattens_late_fill(env, monkeypatch):
    monkeypatch.setattr(eng, "EMERGENCY_WAIT_S", 0.3)
    e, b = make_engine(env)
    e.set_mode("DEMO")
    b.send_gate = threading.Event()
    out, rep = {}, {}
    t1 = start(run_execute, e, forced_decision(e), out)
    assert b.send_entered.wait(5)
    rep.update(e.emergency_stop())                       # returns after the 0.3 s bounded wait
    assert rep["in_flight_wait_timed_out"] is True
    b.send_gate.set()                                    # the order now fills AFTER the emergency flatten already ran
    t1.join(10)
    assert b.positions() == [], "a fill that lands during an active emergency must be flattened by the order path itself"


def test_no_order_is_ever_sent_after_emergency_confirmed_under_stress(env):
    e, b = make_engine(env)
    e.store.update({"max_positions_per_symbol": 5, "max_open_positions": 100, "max_total_risk_pct": 50, "max_positions_per_currency": 50,
                    "max_trades_per_day": 500, "risk_pct": 0.1, "max_spread_pct_of_sl": 100})
    e.set_mode("DEMO")
    stop = threading.Event()
    syms = ["SIM_EURUSD", "SIM_GBPUSD", "SIM_XAUUSD", "SIM_US500", "SIM_BTCUSD", "SIM_USDJPY"]
    errors = []

    def hammer(sym, seed):
        r = random.Random(seed)
        i = 0
        while not stop.is_set():
            i += 1
            try:
                d = forced_decision(e, sym, r.choice(["BUY", "SELL"]), dist_atr=3.0)
                d.bar_time = f"2024-01-01 00:{i:02d}:00-{seed}"
                e._execute(d, e.specs[sym], e.broker.account(), e.server_now() - 5, 0)
            except Exception as ex:
                errors.append(repr(ex))
            time.sleep(r.random() * 0.01)

    ts = [start(hammer, s, k) for k, s in enumerate(syms)]
    time.sleep(0.8)
    rep = e.emergency_stop()
    sent_at_confirm = b.sent_count
    time.sleep(0.8)                                      # workers keep hammering after the emergency
    stop.set()
    for t in ts:
        t.join(5)
    assert not errors, errors[:3]
    assert sent_at_confirm > 0, "stress test must actually have placed orders before the emergency"
    assert b.sent_count == sent_at_confirm, "an order was submitted after emergency stop was confirmed"
    assert rep["confirmed_flat"] is True and b.positions() == []


def test_set_mode_cannot_rearm_during_emergency(env):
    e, b = make_engine(env)
    e.emergency_stop()
    with pytest.raises(eng.ModeError):
        e.set_mode("DEMO")
    e.reset_emergency("RESET")
    assert not e._emergency.is_set()
    e.set_mode("DEMO")


def test_emergency_latch_persists_across_restart_and_blocks_orders(env):
    e, b = make_engine(env)
    e.emergency_stop()
    e2 = type(e)(b, e.store, e.db)
    assert e2._emergency.is_set() and "emergency" in e2.halts
    e2.connect(); e2.cycle()
    with pytest.raises(eng.ModeError):
        e2.set_mode("DEMO")


# ------------------------------------------------------------------ final re-check immediately before order_send
def test_final_recheck_catches_account_switch_after_preflight(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    orig = b.account
    def switched():
        a = orig(); a.login = 4242; return a
    b.check_hook = lambda: setattr(b, "account", switched)   # account changes AFTER the early gates, DURING preflight
    out = {}
    run_execute_with_orig(e, b, out, orig)
    assert out["r"] == "BLOCKED:final_recheck" and b.sent_count == 0 and e.mode == "OFF"


def run_execute_with_orig(e, b, out, orig):
    d = forced_decision(e)
    sp = e.specs[d.symbol]
    a = orig()
    out["r"] = e._execute(d, sp, a, e.server_now() - 5, 0)


def test_final_recheck_catches_account_type_change(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    orig = b.account
    def real():
        a = orig(); a.mode = "REAL"; return a
    b.check_hook = lambda: setattr(b, "account", real)
    out = {}
    run_execute_with_orig(e, b, out, orig)
    assert out["r"] == "BLOCKED:final_recheck" and b.sent_count == 0 and e.mode == "OFF"


def test_final_recheck_catches_connection_loss(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    b.check_hook = lambda: setattr(b, "drop_connection", True)
    out = {}
    run_execute(e, forced_decision(e), out)
    assert out["r"] == "BLOCKED:final_recheck" and b.sent_count == 0


def test_final_recheck_catches_daily_loss_that_happens_mid_execution(env):
    from xtrader.broker.base import Deal
    e, b = make_engine(env)
    e.set_mode("DEMO")
    def loss():
        b.balance -= 500
        b._deals.append(Deal(9, 9, "SIM_EURUSD", "SELL", "OUT", 1, 1.0, -500.0, 0, 0, time.time(), 52603))
    b.check_hook = loss
    out = {}
    run_execute(e, forced_decision(e), out)
    assert out["r"] == "BLOCKED:final_recheck" and "daily_loss" in e.halts and b.sent_count == 0


def test_final_recheck_catches_mode_switched_off_mid_execution(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    b.check_hook = lambda: e.set_mode("OFF")
    out = {}
    run_execute(e, forced_decision(e), out)
    assert out["r"] == "BLOCKED:final_recheck" and b.sent_count == 0


# ------------------------------------------------------------------ emergency flatten honesty
def test_flatten_reports_positions_that_could_not_be_closed(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    run_execute(e, forced_decision(e), {})
    run_execute(e, forced_decision(e, "SIM_GBPUSD", dist_atr=2.0), {})
    t_stuck = b.positions()[0].ticket
    b.fail_close.add(t_stuck)
    e._flatten_pause = 0.0
    rep = e.emergency_stop()
    assert rep["confirmed_flat"] is False
    assert [f["ticket"] for f in rep["failed"]] == [t_stuck] and "refused" in rep["failed"][0]["reason"]
    assert len(rep["closed"]) == 1 and len(b.positions()) == 1


def test_flatten_cancels_own_pending_orders_and_leaves_foreign_ones(env):
    e, b = make_engine(env)
    mine = b.add_pending("SIM_EURUSD", e.s.order_magic)
    foreign = b.add_pending("SIM_EURUSD", 999)
    rep = e.emergency_stop()
    assert mine in rep["orders_cancelled"] and foreign in {o.ticket for o in b.orders()} and rep["confirmed_flat"] is True


def test_flatten_reports_uncancellable_orders(env):
    e, b = make_engine(env)
    t = b.add_pending("SIM_EURUSD", e.s.order_magic)
    b.fail_cancel.add(t)
    e._flatten_pause = 0.0
    rep = e.emergency_stop()
    assert rep["confirmed_flat"] is False and [o["ticket"] for o in rep["orders_failed"]] == [t]


def test_flatten_does_not_touch_manual_positions(env):
    from xtrader.broker.base import Position
    e, b = make_engine(env)
    b._pos[1] = Position(1, "SIM_EURUSD", "BUY", 0.1, 1.08, 1.07, 1.1, 1.08, 0, 0, time.time(), 555, "manual")
    rep = e.emergency_stop()
    assert 1 in b._pos and rep["confirmed_flat"] is True


def test_emergency_when_terminal_unreachable_reports_not_flat(env):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    run_execute(e, forced_decision(e), {})
    b.drop_connection = True
    rep = e.emergency_stop()
    assert rep["halted"] and rep["confirmed_flat"] is False and rep["flatten"] is False
    assert any("could NOT be closed" in x for x in rep["errors"])


def test_flatten_disabled_by_setting_is_reported_not_hidden(env):
    e, b = make_engine(env)
    e.store.update({"flatten_on_emergency": False})
    e.set_mode("DEMO")
    run_execute(e, forced_decision(e), {})
    rep = e.emergency_stop()
    assert rep["confirmed_flat"] is None and len(b.positions()) == 1 and rep["errors"]
