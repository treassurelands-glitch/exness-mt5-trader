"""Multiple simultaneous trades: limits, categories, duplicate protection, independent hedges, restart recovery.
SIMULATOR / mocked MT5 only. Nothing here touches a real or demo terminal and REAL execution is never enabled."""
import pytest

from tests.conftest import forced_decision, make_engine
from xtrader import hedge, risk
from xtrader.broker.base import Tick
from xtrader.config import Settings
from xtrader.engine import Engine
from xtrader.secrets_store import Secrets

SYM = "SIM_EURUSD"
BASE = {"max_spread_pct_of_sl": 100, "max_total_risk_pct": 50, "max_positions_per_currency": 20, "max_trades_per_day": 500,
        "max_daily_loss_pct": 50, "min_margin_level_pct": 100, "max_margin_use_pct": 100, "risk_pct": 0.1}


def cfg(e, **kw):
    ok, errs = e.store.update({**BASE, **kw})
    assert ok, errs


def auto(e, side="BUY", sym=SYM, n=0):
    d = forced_decision(e, sym, side, dist_atr=2.0)
    d.bar_time = f"2024-01-01 00:{n:02d}:00"          # a distinct candle => a distinct signal
    return e._execute(d, e.specs[sym], e.broker.account(), e.server_now() - 5, 0)


def refresh(e):
    e.positions = e.broker.positions()
    return e.broker.account()


def mine(e):
    return [p for p in e.broker.positions() if p.magic == e.s.order_magic]


def test_defaults_preserve_old_behaviour_and_new_ranges(env):
    s = Settings()
    assert s.allow_multiple_entries is False and s.max_positions_per_symbol == 1 and s.max_open_positions == 5
    assert s.min_entry_interval_s == 45
    s2 = Settings(max_positions_per_symbol=50, max_open_positions=100, max_auto_positions=100, max_manual_positions=100, max_hedge_positions=100)
    assert not s2.validate()
    _, store, _ = env
    for bad in ({"max_positions_per_symbol": 51}, {"max_positions_per_symbol": 0}, {"max_open_positions": 101}, {"max_open_positions": 0}, {"max_auto_positions": 101}):
        ok, errs = store.update(bad)
        assert not ok and errs, bad
    ok, errs = store.update({"max_positions_per_symbol": 50, "max_open_positions": 100})
    assert ok, errs


def test_multiple_entries_off_allows_only_one_auto_per_symbol(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, max_positions_per_symbol=10, allow_multiple_entries=False)
    assert auto(e, n=1) == "FILLED"
    assert auto(e, n=2) == "BLOCKED:per_symbol"


def test_multiple_buys_on_one_symbol(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, allow_multiple_entries=True, max_positions_per_symbol=3, min_entry_interval_s=0, max_open_positions=10, max_auto_positions=10)
    assert [auto(e, "BUY", n=i) for i in range(1, 4)] == ["FILLED"] * 3
    assert auto(e, "BUY", n=4) == "BLOCKED:per_symbol"
    assert len([p for p in mine(e) if p.symbol == SYM and p.side == "BUY"]) == 3


def test_multiple_sells_on_one_symbol(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, allow_multiple_entries=True, max_positions_per_symbol=2, min_entry_interval_s=0, max_open_positions=10, max_auto_positions=10)
    assert [auto(e, "SELL", n=i) for i in range(1, 3)] == ["FILLED"] * 2
    assert auto(e, "SELL", n=3) == "BLOCKED:per_symbol"


def test_buy_and_sell_simultaneously_on_a_hedging_account(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, allow_multiple_entries=True, max_positions_per_symbol=4, min_entry_interval_s=0, max_open_positions=10, max_auto_positions=10)
    assert auto(e, "BUY", n=1) == "FILLED" and auto(e, "SELL", n=2) == "FILLED"
    sides = sorted(p.side for p in mine(e) if p.symbol == SYM)
    assert sides == ["BUY", "SELL"]


def test_total_open_trades_limit(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, allow_multiple_entries=True, max_positions_per_symbol=50, min_entry_interval_s=0, max_open_positions=3, max_auto_positions=50)
    res = [auto(e, "BUY", n=i) for i in range(1, 5)]
    assert res[:3] == ["FILLED"] * 3 and res[3] == "BLOCKED:max_positions"


def test_max_auto_limit_and_manual_limit_are_separate(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, allow_multiple_entries=True, max_positions_per_symbol=50, min_entry_interval_s=0, max_open_positions=10, max_auto_positions=2, max_manual_positions=1)
    assert auto(e, n=1) == "FILLED" and auto(e, n=2) == "FILLED"
    assert auto(e, n=3) == "BLOCKED:category_limit"
    assert e.manual_order(SYM, "BUY")["ok"]                          # MANUAL has its own allowance
    r = e.manual_order(SYM, "SELL")
    assert not r["ok"] and r["outcome"] == "BLOCKED:category_limit"
    cats = sorted(risk.position_category(p, e.s.order_magic) for p in mine(e))
    assert cats == ["AUTO", "AUTO", "MANUAL"]


def test_manual_and_auto_are_identified_separately_by_comment(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, allow_multiple_entries=True, max_positions_per_symbol=5, min_entry_interval_s=0, max_open_positions=10)
    auto(e, n=1); e.manual_order(SYM, "BUY")
    comments = sorted(p.comment[:2] for p in mine(e))
    assert comments == ["XM", "XT"]


def test_minimum_entry_interval_is_configurable(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, allow_multiple_entries=True, max_positions_per_symbol=5, max_open_positions=10, max_auto_positions=10, min_entry_interval_s=3600)
    assert auto(e, n=1) == "FILLED"
    assert auto(e, n=2) == "BLOCKED:entry_interval"
    cfg(e, min_entry_interval_s=0)
    assert auto(e, n=3) == "FILLED"


def test_duplicate_signal_is_never_executed_twice(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, allow_multiple_entries=True, max_positions_per_symbol=5, min_entry_interval_s=0, max_open_positions=10, max_auto_positions=10)
    assert auto(e, n=7) == "FILLED"
    assert auto(e, n=7) == "BLOCKED:duplicate_signal"
    assert len(mine(e)) == 1


def test_aggregate_risk_limit_stops_stacking(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, allow_multiple_entries=True, max_positions_per_symbol=50, min_entry_interval_s=0, max_open_positions=50, max_auto_positions=50,
        risk_pct=1.0, max_total_risk_pct=2.5)
    out = [auto(e, n=i) for i in range(1, 6)]
    assert out[:2] == ["FILLED", "FILLED"] and "BLOCKED:total_risk" in out[2:]
    assert risk.open_risk_money(b.positions(), e.specs) / e.broker.account().equity * 100 <= 2.5 + 1e-6


def test_each_extra_trade_is_sized_independently_from_current_equity(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, allow_multiple_entries=True, max_positions_per_symbol=5, min_entry_interval_s=0, max_open_positions=10, max_auto_positions=10, risk_pct=1.0)
    auto(e, n=1); auto(e, n=2)
    ps = mine(e)
    for p in ps:
        loss = risk.loss_per_lot(e.specs[SYM], abs(p.price_open - p.sl)) * p.volume
        assert loss <= e.broker.account().equity * 0.01 * 1.01          # every position respects the per-trade budget on its own


def test_margin_gate_still_applies_to_extra_trades(env):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, allow_multiple_entries=True, max_positions_per_symbol=50, min_entry_interval_s=0, max_open_positions=50, max_auto_positions=50,
        risk_pct=5.0, max_margin_use_pct=1)
    assert auto(e, n=1).startswith("BLOCKED")


# ------------------------------------------------------------------ hedges with several trades
class Mkt:
    def __init__(self, b, e):
        self.b, self.sp = b, e.specs[SYM]
        self.mid = (b.tick(SYM).bid + b.tick(SYM).ask) / 2
        orig = b.tick
        b.tick = lambda s: self._tk() if s == SYM else orig(s)

    def _tk(self):
        import time
        h = self.sp.spread_points * self.sp.point / 2
        return Tick(bid=round(self.mid - h, self.sp.digits), ask=round(self.mid + h, self.sp.digits), time=time.time())

    def move_pips(self, p):
        self.mid += p * 10 * self.sp.point


def hedge_env(env, **kw):
    e, b = make_engine(env); e.set_mode("DEMO")
    cfg(e, hedge_enabled=True, hedge_trigger_mode="pips", hedge_trigger_pips=30, hedge_max_spread_points=100000, hedge_equity_stop_pct=50,
        allow_multiple_entries=True, max_positions_per_symbol=10, min_entry_interval_s=0, max_open_positions=20, max_auto_positions=10, **kw)
    return e, b, Mkt(b, e)


def run_hedge(e):
    a = refresh(e)
    hedge.run(e, a)
    refresh(e)


def test_each_original_gets_its_own_single_hedge_and_hedges_are_never_hedged(env):
    e, b, m = hedge_env(env)
    assert auto(e, "BUY", n=1) == "FILLED" and auto(e, "BUY", n=2) == "FILLED"
    refresh(e)
    m.move_pips(-50)
    for _ in range(6):
        run_hedge(e)
    ps = mine(e)
    originals = [p for p in ps if not hedge.is_hedge(p)]
    hedges = [p for p in ps if hedge.is_hedge(p)]
    assert len(originals) == 2 and len(hedges) == 2
    assert {hedge.parent_of(h) for h in hedges} == {p.ticket for p in originals}       # one hedge each, none duplicated
    assert all(hedge.parent_of(h) not in {x.ticket for x in hedges} for h in hedges)  # no hedge of a hedge


def test_hedge_counts_toward_total_but_not_auto_limit(env):
    e, b, m = hedge_env(env, max_hedge_positions=5)
    cfg(e, max_open_positions=3, max_auto_positions=2)
    assert auto(e, "BUY", n=1) == "FILLED" and auto(e, "BUY", n=2) == "FILLED"
    refresh(e)
    m.move_pips(-50)
    run_hedge(e); run_hedge(e)
    ps = mine(e)
    assert len([p for p in ps if hedge.is_hedge(p)]) == 1                 # third slot of the TOTAL limit (3) taken by one hedge; the second is refused
    assert risk.position_category(ps[0], e.s.order_magic) in ("AUTO", "HEDGE")
    # the AUTO allowance (2) is untouched by the hedge: with a free total slot a new AUTO would only be blocked by AUTO count itself
    cfg(e, max_open_positions=10)
    assert auto(e, "SELL", n=3) == "BLOCKED:category_limit"
    cfg(e, max_auto_positions=3)
    assert auto(e, "SELL", n=4) == "FILLED"


def test_hedge_limit_setting(env):
    e, b, m = hedge_env(env, max_hedge_positions=1)
    auto(e, n=1); auto(e, n=2); refresh(e)
    m.move_pips(-50)
    for _ in range(4):
        run_hedge(e)
    assert len([p for p in mine(e) if hedge.is_hedge(p)]) == 1


def test_restart_recovery_keeps_positions_hedges_and_blocks_duplicates(env):
    tmp, store, db = env
    e, b, m = hedge_env(env)
    auto(e, n=1); auto(e, n=2); refresh(e)
    m.move_pips(-50)
    run_hedge(e); run_hedge(e)
    before = sorted(p.ticket for p in mine(e))
    assert len(before) == 4
    # "restart": a brand-new engine on the same broker, database and settings file
    e2 = Engine(b, store, db, Secrets())
    e2.connect(); e2.cycle()
    e2.positions = b.positions()
    for _ in range(4):
        hedge.run(e2, b.account())
        e2.positions = b.positions()
    assert sorted(p.ticket for p in mine(e2)) == before                        # nothing re-hedged, nothing lost
    d = forced_decision(e2, SYM, "BUY"); d.bar_time = "2024-01-01 00:01:00"
    e2.set_mode("DEMO")
    assert e2._execute(d, e2.specs[SYM], b.account(), e2.server_now() - 5, 0) == "BLOCKED:duplicate_signal"   # signal memory survived


def test_settings_persist_on_disk_and_old_files_upgrade(env):
    tmp, store, db = env
    ok, errs = store.update({"allow_multiple_entries": True, "max_positions_per_symbol": 12, "max_auto_positions": 7, "min_entry_interval_s": 90})
    assert ok, errs
    from xtrader.config import SettingsStore
    again = SettingsStore(store.path)
    assert (again.settings.allow_multiple_entries, again.settings.max_positions_per_symbol, again.settings.max_auto_positions, again.settings.min_entry_interval_s) == (True, 12, 7, 90)
    import json
    old = json.loads(store.path.read_text("utf-8"))
    for k in ("allow_multiple_entries", "min_entry_interval_s", "max_auto_positions", "max_manual_positions", "max_hedge_positions"):
        old.pop(k)
    old["risk_pct"] = 0.7
    store.path.write_text(json.dumps(old), "utf-8")
    up = SettingsStore(store.path).settings
    assert up.risk_pct == 0.7 and up.allow_multiple_entries is False and up.max_auto_positions == 5          # old file keeps values, new keys get safe defaults
