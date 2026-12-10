"""Equity goal / equity protection kill-switch. MOCKED MT5 (the simulator broker) only: no real or demo terminal, REAL never enabled."""
import pytest

from tests.conftest import FakeRealBroker, forced_decision, make_engine
from xtrader import equity_guard, hedge
from xtrader.engine import Engine, ModeError
from xtrader.secrets_store import Secrets

SYM = "SIM_EURUSD"
BASE = {"max_spread_pct_of_sl": 100, "max_total_risk_pct": 50, "max_positions_per_currency": 20, "max_trades_per_day": 500, "max_daily_loss_pct": 50,
        "min_margin_level_pct": 100, "max_margin_use_pct": 100, "risk_pct": 0.1, "allow_multiple_entries": True, "max_positions_per_symbol": 10,
        "min_entry_interval_s": 0, "max_open_positions": 20, "max_auto_positions": 20}


def cfg(e, **kw):
    ok, errs = e.store.update({**BASE, **kw})
    assert ok, errs


def open_auto(e, n, side="BUY", sym=SYM):
    d = forced_decision(e, sym, side, dist_atr=2.0)
    d.bar_time = f"2024-01-01 00:{n:02d}:00"
    return e._execute(d, e.specs[sym], e.broker.account(), e.server_now() - 5, 0)


def tick(e, **eq):
    """One engine cycle's worth of guard work against the (mocked) account; optionally force equity/balance as MT5 would report them."""
    e.positions = e.broker.positions()
    a = e.broker.account()
    for k, v in eq.items():
        setattr(a, k, v)
    equity_guard.run(e, a)
    return a


def test_fixed_goal_start_target_and_trigger(env):
    e, b = make_engine(env)
    cfg(e, equity_goal_enabled=True, equity_goal_type="fixed", equity_goal_value=50.0)
    a = tick(e)
    st = equity_guard.status(e, a)
    assert st["goal"]["start"] == a.equity and st["goal"]["target"] == pytest.approx(a.equity + 50)
    assert not equity_guard.locked(e)
    tick(e, equity=a.equity + 49.99)
    assert not equity_guard.locked(e)
    tick(e, equity=a.equity + 50.0)                         # reaches (>=) the target
    assert equity_guard.locked(e)
    assert equity_guard.status(e, a)["lock"]["kind"] == "goal"


def test_example_500_plus_50_equals_550(env):
    e, b = make_engine(env)
    b.balance = 500.0
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e)
    assert a.equity == 500.0 and equity_guard.status(e, a)["goal"]["target"] == 550.0


def test_percentage_goal(env):
    e, b = make_engine(env)
    b.balance = 500.0
    cfg(e, equity_goal_enabled=True, equity_goal_type="percent", equity_goal_value=10)
    a = tick(e)
    assert equity_guard.status(e, a)["goal"]["target"] == pytest.approx(550.0)
    tick(e, equity=549.0)
    assert not equity_guard.locked(e)
    tick(e, equity=550.0)
    assert equity_guard.locked(e)


def test_uses_equity_not_balance(env):
    e, b = make_engine(env)
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e)
    tick(e, balance=a.balance + 10000, equity=a.equity + 1)        # a big balance with little equity gain must not trigger
    assert not equity_guard.locked(e)


def test_target_with_multiple_open_trades_closes_all_and_verifies(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e)
    for i in range(1, 4):
        assert open_auto(e, i) == "FILLED"
    # a position placed by hand in the terminal (other magic) must be closed too: the kill-switch covers the whole account
    from xtrader.broker.base import OrderRequest
    tk = b.tick(SYM)
    b.send_market(OrderRequest(SYM, "BUY", 0.01, tk.ask, 0.0, 0.0, 50, 111, "by hand"))
    assert len(b.positions()) >= 4
    tick(e, equity=a.equity + 60)
    assert b.positions() == []                                    # every position, whatever its magic or category
    lock = equity_guard.status(e, a)["lock"]
    assert lock["active"] and lock["verified"] and lock["attempts"] == 1
    assert e.mode == "OFF" and "equity_guard" in e.halts


def test_target_with_hedge_positions_closes_hedges_too(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, equity_goal_enabled=True, equity_goal_value=50, hedge_enabled=True, hedge_trigger_mode="pips", hedge_trigger_pips=1, hedge_max_spread_points=100000)
    a = tick(e)
    open_auto(e, 1); open_auto(e, 2)
    e.positions = b.positions()
    # force the hedges open: fake a floating loss by moving the market through the mocked tick
    from xtrader.broker.base import Tick
    orig = b.tick
    mid = (orig(SYM).bid + orig(SYM).ask) / 2 - 0.0060
    sp = e.specs[SYM]
    b.tick = lambda s: Tick(bid=round(mid - sp.spread_points * sp.point / 2, sp.digits), ask=round(mid + sp.spread_points * sp.point / 2, sp.digits), time=0) if s == SYM else orig(s)
    for _ in range(3):
        hedge.run(e, b.account()); e.positions = b.positions()
    assert any(hedge.is_hedge(p) for p in b.positions())
    tick(e, equity=a.equity + 75)
    assert b.positions() == [] and equity_guard.status(e, a)["lock"]["verified"]


def test_equity_loss_protection_fixed_and_percent(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, equity_protect_enabled=True, equity_protect_type="percent", equity_protect_value=5)
    a = tick(e)
    assert equity_guard.status(e, a)["protect"]["stop"] == pytest.approx(a.equity * 0.95)
    open_auto(e, 1)
    tick(e, equity=a.equity * 0.96)
    assert not equity_guard.locked(e)
    tick(e, equity=a.equity * 0.95)
    assert equity_guard.locked(e) and b.positions() == [] and equity_guard.status(e, a)["lock"]["kind"] == "protect"


def test_fixed_loss_protection(env):
    e, b = make_engine(env)
    cfg(e, equity_protect_enabled=True, equity_protect_type="fixed", equity_protect_value=100.0)
    a = tick(e)
    assert equity_guard.status(e, a)["protect"]["stop"] == pytest.approx(a.equity - 100)
    tick(e, equity=a.equity - 100.01)
    assert equity_guard.locked(e)


def test_orders_are_blocked_while_locked_manual_auto_and_mode(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e); tick(e, equity=a.equity + 50)
    assert equity_guard.locked(e)
    assert open_auto(e, 9) in ("ANALYSIS_ONLY",) or open_auto(e, 10).startswith("BLOCKED")
    with pytest.raises(ModeError):
        e.manual_order(SYM, "BUY")
    with pytest.raises(ModeError):
        e.set_mode("DEMO")
    with pytest.raises(ModeError):
        e.reset_emergency("RESET")                               # the plain emergency reset cannot bypass the kill-switch
    assert b.positions() == []


def test_no_duplicate_execution(env):
    e, b = make_engine(env)
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e)
    tick(e, equity=a.equity + 60)
    n_deals = len(b.deals(0))
    for _ in range(5):
        tick(e, equity=a.equity + 60)
    assert len(b.deals(0)) == n_deals and equity_guard.status(e, a)["lock"]["attempts"] == 1
    msgs = [r["msg"] for r in e.db.events(200) if "EQUITY TARGET REACHED" in r["msg"]]
    assert sum("closing ALL positions" in m for m in msgs) == 1          # one activation entry, never repeated
    assert sum("MT5 confirms" in m for m in msgs) == 1


def test_mt5_disconnect_during_closing_keeps_lock_and_resumes(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e)
    open_auto(e, 1); open_auto(e, 2)
    b.drop_connection = True
    tick(e, equity=a.equity + 60)
    lock = equity_guard.status(e, a)["lock"]
    assert lock["active"] and not lock["verified"]               # nothing is claimed closed
    with pytest.raises(ModeError):
        e.manual_order(SYM, "BUY")                               # still locked while disconnected
    with pytest.raises(ModeError):
        equity_guard.reset(e, "ACKNOWLEDGE")                     # reset refused until MT5 confirms
    b.drop_connection = False                                    # terminal comes back
    e.conn = "CONNECTED"
    tick(e)
    lock = equity_guard.status(e, a)["lock"]
    assert lock["verified"] and b.positions() == []


def test_close_failure_is_retried_until_confirmed(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e)
    open_auto(e, 1)
    t = b.positions()[0].ticket
    b.fail_close.add(t)
    tick(e, equity=a.equity + 60)
    assert not equity_guard.status(e, a)["lock"]["verified"] and len(b.positions()) == 1
    b.fail_close.clear()
    tick(e)
    assert equity_guard.status(e, a)["lock"]["verified"] and b.positions() == []


def test_restart_after_activation_stays_locked(env):
    tmp, store, db = env
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e)
    open_auto(e, 1)
    tick(e, equity=a.equity + 60)
    assert equity_guard.locked(e)
    e2 = Engine(b, store, db, Secrets())                          # application restarted
    assert e2._emergency.is_set() and equity_guard.locked(e2)
    e2.connect(); e2.cycle()
    assert "equity_guard" in e2.halts and e2.mode == "OFF"
    with pytest.raises(ModeError):
        e2.set_mode("DEMO")
    assert e2.db.kv_get("emergency") is True


def test_restart_resumes_unfinished_closing(env):
    tmp, store, db = env
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e)
    open_auto(e, 1)
    b.fail_close.add(b.positions()[0].ticket)
    tick(e, equity=a.equity + 60)
    assert not equity_guard.status(e, a)["lock"]["verified"]
    b.fail_close.clear()
    e2 = Engine(b, store, db, Secrets())
    e2.connect(); e2.cycle()                                       # first cycle after the restart resumes closing
    assert equity_guard.status(e2, e2.account)["lock"]["verified"] and b.positions() == []


def test_manual_reset_requires_ack_and_verified_flat_and_never_auto_reenables(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e)
    tick(e, equity=a.equity + 60)
    with pytest.raises(ModeError):
        equity_guard.reset(e, "yes")
    r = equity_guard.reset(e, "ACKNOWLEDGE", "recapture")
    assert r["ok"] and not equity_guard.locked(e) and e.mode == "OFF" and not e._emergency.is_set()
    st = equity_guard.status(e, b.account())
    assert st["goal"]["start"] == b.account().equity                # new baseline = live equity, chosen by the user's action
    tick(e)                                                         # equity is below the NEW target: no instant re-trigger
    assert not equity_guard.locked(e)
    e.set_mode("DEMO")                                              # trading can be armed again, but only by the user
    assert e.mode == "DEMO"


def test_reset_disable_switches_the_protection_off(env):
    e, b = make_engine(env)
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e); tick(e, equity=a.equity + 60)
    equity_guard.reset(e, "ACKNOWLEDGE", "disable")
    assert e.s.equity_goal_enabled is False and equity_guard.status(e, a)["goal"]["start"] is None


def test_target_is_never_reset_automatically_and_survives_setting_changes(env):
    e, b = make_engine(env)
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e)
    start = equity_guard.status(e, a)["goal"]["start"]
    for _ in range(3):
        tick(e)
    cfg(e, equity_goal_value=80)
    st = equity_guard.status(e, a)["goal"]
    assert st["start"] == start and st["target"] == pytest.approx(start + 80)   # start stays; target recalculated from it


def test_different_account_does_not_use_the_old_baseline(env):
    e, b = make_engine(env)
    cfg(e, equity_goal_enabled=True, equity_goal_value=50)
    a = tick(e)
    a2 = e.broker.account(); a2.login = 424242; a2.equity = a.equity + 10000
    equity_guard.run(e, a2)
    assert not equity_guard.locked(e)
    assert equity_guard.status(e, a2)["goal"]["account_changed"] is True


def test_final_recheck_blocks_an_order_when_equity_is_already_past_target(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, equity_goal_enabled=True, equity_goal_value=0.01)
    a = tick(e)
    b.balance += 5                                                  # equity rises past the target between two guard polls
    out = open_auto(e, 1)
    assert out.startswith("BLOCKED") and b.positions() == []


def test_disabled_by_default_and_settings_roundtrip(env):
    from xtrader.config import Settings
    s = Settings()
    assert s.equity_goal_enabled is False and s.equity_protect_enabled is False
    e, b = make_engine(env)
    for bad in ({"equity_goal_value": 0}, {"equity_goal_type": "x"}, {"equity_protect_type": "percent", "equity_protect_value": 100}):
        ok, errs = e.store.update(bad)
        assert not ok, bad
