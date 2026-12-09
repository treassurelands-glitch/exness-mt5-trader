"""Controlled hedging. SIMULATOR only: proves our rules and gating, not behaviour on a real hedging account."""
import time

import pytest

from tests.conftest import forced_decision, make_engine
from xtrader import hedge
from xtrader.broker.base import Tick
from xtrader.config import Settings

SYM = "SIM_EURUSD"


class Mkt:
    """Controllable price for one symbol (patched over the simulator's random walk)."""
    def __init__(self, b, e):
        self.b, self.sp = b, e.specs[SYM]
        self.mid = (b.tick(SYM).bid + b.tick(SYM).ask) / 2
        self.spread_pts = self.sp.spread_points
        orig = b.tick
        b.tick = lambda s: self._tk() if s == SYM else orig(s)

    def _tk(self):
        h = self.spread_pts * self.sp.point / 2
        return Tick(bid=round(self.mid - h, self.sp.digits), ask=round(self.mid + h, self.sp.digits), time=time.time())

    def move_pips(self, pips):
        self.mid += pips * 10 * self.sp.point


def setup(env, **cfg):
    e, b = make_engine(env)
    e.set_mode("DEMO")
    base = {"hedge_enabled": True, "hedge_trigger_mode": "pips", "hedge_trigger_pips": 30, "hedge_max_spread_points": 100000,
            "max_spread_pct_of_sl": 100, "hedge_equity_stop_pct": 50}
    ok, errs = e.store.update({**base, **cfg})
    assert ok, errs
    m = Mkt(b, e)
    assert e._execute(forced_decision(e, SYM, "BUY", dist_atr=2.0), e.specs[SYM], e.broker.account(), e.server_now() - 5, 0) == "FILLED"
    refresh(e)
    return e, b, m


def refresh(e):
    e.positions = e.broker.positions()
    return e.broker.account()


def cycle(e):
    a = refresh(e)
    hedge.run(e, a)
    return refresh(e), e.positions


def hedges_of(e):
    return [p for p in e.positions if hedge.is_hedge(p)]


def test_off_by_default_and_never_hedges_when_disabled(env):
    assert Settings().hedge_enabled is False
    e, b, m = setup(env, hedge_enabled=False)
    m.move_pips(-60)
    cycle(e)
    assert hedges_of(e) == []


def test_no_hedge_before_trigger(env):
    e, b, m = setup(env)
    m.move_pips(-10)
    cycle(e)
    assert hedges_of(e) == []


def test_hedge_opens_once_opposite_same_size_with_mirrored_levels(env):
    e, b, m = setup(env)
    par = [p for p in e.positions if not hedge.is_hedge(p)][0]
    m.move_pips(-45)
    _, ps = cycle(e)
    hs = hedges_of(e)
    assert len(hs) == 1
    h = hs[0]
    assert h.side == "SELL" and h.symbol == SYM and h.volume == par.volume and h.comment == f"XH{par.ticket}"
    assert h.sl == pytest.approx(par.tp) and h.tp == pytest.approx(par.sl)
    for _ in range(5):                       # never a second hedge for the same trade
        cycle(e)
    assert len(hedges_of(e)) == 1


def test_closed_hedge_is_never_reopened(env):
    e, b, m = setup(env)
    m.move_pips(-45)
    cycle(e)
    h = hedges_of(e)[0]
    b.close_position(h.ticket)
    for _ in range(3):
        cycle(e)
    assert hedges_of(e) == []


def test_half_hedge_ratio(env):
    e, b, m = setup(env, hedge_ratio=0.5)
    par = [p for p in e.positions if not hedge.is_hedge(p)][0]
    m.move_pips(-45)
    cycle(e)
    h = hedges_of(e)[0]
    assert h.volume == pytest.approx(par.volume * 0.5, abs=e.specs[SYM].volume_step)


def test_ratio_above_one_is_rejected_by_settings(env):
    e, b = make_engine(env)
    for bad in (2.0, 0.0, 1.0001):
        ok, errs = e.store.update({"hedge_ratio": bad})
        assert not ok and errs
    assert e.store.settings.hedge_ratio == 1.0


def test_spread_above_limit_blocks_hedge(env):
    e, b, m = setup(env, hedge_max_spread_points=25)
    m.spread_pts = 40
    m.move_pips(-60)
    cycle(e)
    assert hedges_of(e) == []


def test_netting_account_never_gets_a_hedge(env, monkeypatch):
    e, b, m = setup(env)
    m.move_pips(-60)
    a = refresh(e)
    a.margin_mode = "NETTING"
    hedge.run(e, a)
    refresh(e)
    assert hedges_of(e) == []


def test_basket_exit_closes_both_at_net_target(env):
    e, b, m = setup(env, hedge_ratio=0.5, hedge_basket_target_money=10.0)
    m.move_pips(-45)
    cycle(e)
    assert len(hedges_of(e)) == 1
    a = refresh(e)
    for p in e.positions:                    # price comes back: trade recovers, hedge loses less than the trade gains
        p.profit = 30.0 if not hedge.is_hedge(p) else -5.0
    hedge.run(e, a)
    assert refresh(e) is not None and [p for p in e.positions if p.magic == e.s.order_magic] == []


def test_basket_not_closed_below_target(env):
    e, b, m = setup(env, hedge_basket_target_money=10.0)
    m.move_pips(-45)
    cycle(e)
    a = refresh(e)
    for p in e.positions:
        p.profit = 3.0 if not hedge.is_hedge(p) else 2.0
    hedge.run(e, a)
    refresh(e)
    assert len([p for p in e.positions if p.magic == e.s.order_magic]) == 2


def test_hedge_trailing_stop_only_tightens(env):
    e, b, m = setup(env, hedge_trail_pips=15)
    m.move_pips(-45)
    cycle(e)
    sl0 = hedges_of(e)[0].sl
    m.move_pips(-25)                         # market keeps falling: SELL hedge in profit by 25 pips (> 15)
    cycle(e)
    sl1 = hedges_of(e)[0].sl
    assert sl1 < sl0
    m.move_pips(+10)                         # small bounce must not loosen the stop
    cycle(e)
    assert hedges_of(e)[0].sl == pytest.approx(sl1)


def test_orphan_hedge_is_closed(env):
    e, b, m = setup(env)
    m.move_pips(-45)
    cycle(e)
    par = [p for p in e.positions if not hedge.is_hedge(p)][0]
    b.close_position(par.ticket)
    cycle(e)
    assert hedges_of(e) == []


def test_equity_stop_closes_everything_and_latches(env):
    e, b, m = setup(env, hedge_equity_stop_pct=0.5)
    m.move_pips(-45)
    cycle(e)
    a = refresh(e)
    a.equity = a.balance * 0.9
    hedge.run(e, a)
    assert e._emergency.is_set()
    assert [p for p in b.positions() if p.magic == e.s.order_magic] == []


def test_hedge_not_managed_as_a_normal_trade(env):
    e, b, m = setup(env)
    m.move_pips(-45)
    cycle(e)
    h = hedges_of(e)[0]
    e._manage(e.broker.account())            # normal management (breakeven/trend/time stop) must leave hedges alone
    assert any(p.ticket == h.ticket for p in b.positions())
