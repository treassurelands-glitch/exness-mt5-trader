"""Broker volume-step handling: exact, always rounded DOWN, never raised to the minimum, never above the risk budget."""
import random
from decimal import Decimal

import pytest

from xtrader import risk
from xtrader.broker.base import SymbolSpec
from xtrader.config import Settings

STEPS = [0.01, 0.1, 0.25, 0.5, 1.0]


def spec(step, vmin=None, vmax=500.0, digits=5, tick_value=1.0):
    point = 10 ** -digits
    return SymbolSpec(name="T", digits=digits, point=point, tick_size=point, tick_value=tick_value, tick_value_loss=tick_value, contract_size=100000,
                      volume_min=vmin if vmin is not None else step, volume_max=vmax, volume_step=step)


def dec(x):
    return Decimal(repr(float(x)))


@pytest.mark.parametrize("step", STEPS)
def test_every_volume_is_an_exact_step_multiple_and_never_exceeds_budget(step):
    rnd = random.Random(1234)
    produced = 0
    for _ in range(3000):
        sp = spec(step, vmin=step * rnd.choice([1, 1, 2, 4]))
        s = Settings(risk_pct=rnd.choice([0.1, 0.25, 0.5, 1.0, 2.0, 5.0]), max_lot=rnd.choice([0, 0, 3.0, 10.0]))
        capital = rnd.uniform(500, 500_000)
        entry = round(rnd.uniform(0.5, 2.0), 5)
        dist_pts = rnd.randint(30, 3000)
        sl = round(entry - dist_pts * sp.point, 5)
        vol, gate = risk.size_position(s, capital, sp, entry, sl)
        budget = dec(capital) * dec(s.risk_pct) / 100
        lpl = risk._decimal_loss_per_lot(sp, entry, sl)
        if vol == 0:
            # rejected only if even the minimum volume would exceed the budget (never "rounded up")
            assert not gate.passed
            assert dec(sp.volume_min) * lpl > budget or s.max_lot and s.max_lot < sp.volume_min
            continue
        produced += 1
        d = dec(vol)
        assert d % dec(step) == 0, f"{vol} is not a multiple of {step}"
        assert d >= dec(sp.volume_min) and d <= dec(sp.volume_max)
        if s.max_lot:
            assert d <= dec(s.max_lot)
        assert d * lpl <= budget, f"risk {d * lpl} exceeds budget {budget}"           # never rounds risk upward
        assert (d + dec(step)) * lpl > budget or d + dec(step) > dec(min(sp.volume_max, s.max_lot or sp.volume_max)), "not the largest valid volume"
    assert produced > 500, "test must actually exercise sizing"


@pytest.mark.parametrize("raw,step,vmin,expected", [
    (0.37, 0.01, 0.01, 0.37), (0.37, 0.1, 0.1, 0.3), (0.37, 0.25, 0.25, 0.25), (0.74, 0.25, 0.25, 0.5), (0.99, 0.5, 0.5, 0.5),
    (2.99, 1.0, 1.0, 2.0), (0.07, 0.01, 0.01, 0.07), (0.3, 0.1, 0.1, 0.3), (1.0, 0.25, 0.25, 1.0),
])
def test_known_roundings(raw, step, vmin, expected):
    assert risk.volume_grid_floor(raw, vmin, 500, step) == expected


@pytest.mark.parametrize("raw,step,vmin", [(0.24, 0.25, 0.25), (0.49, 0.5, 0.5), (0.99, 1.0, 1.0), (0.009, 0.01, 0.01), (0.09, 0.1, 0.1)])
def test_below_minimum_is_zero_never_raised_to_minimum(raw, step, vmin):
    assert risk.volume_grid_floor(raw, vmin, 500, step) == 0.0


def test_trade_rejected_when_budget_cannot_afford_minimum_volume():
    sp = spec(0.25)
    vol, g = risk.size_position(Settings(risk_pct=0.01), 1000, sp, 1.1, 1.05)
    assert vol == 0 and not g.passed and "minimum" in g.detail and "Not rounded up" in g.detail


def test_max_lot_and_volume_max_are_respected():
    sp = spec(0.25, vmax=2.0)
    vol, _ = risk.size_position(Settings(), 10_000_000, sp, 1.1, 1.0995)
    assert vol == 2.0
    vol, _ = risk.size_position(Settings(max_lot=0.5), 10_000_000, sp, 1.1, 1.0995)
    assert vol == 0.5


def test_max_lot_below_broker_minimum_rejects():
    vol, g = risk.size_position(Settings(max_lot=0.1), 10_000_000, spec(0.25), 1.1, 1.0995)
    assert vol == 0 and not g.passed


def test_float_noise_in_price_subtraction_does_not_lose_a_step():
    # 1.1000 - 1.0950 is not exactly 0.005 in binary floating point; exact decimals must still give 0.20 lots at 1% of 10k
    vol, g = risk.size_position(Settings(), 10000, spec(0.01), 1.1000, 1.0950)
    assert vol == 0.2 and g.passed


def test_floating_point_artifacts_in_raw_volume_never_round_up():
    # 0.1 + 0.2 style artefacts: result must still be <= the exact decimal value
    assert risk.volume_grid_floor(0.30000000000000004, 0.1, 100, 0.1) == 0.3
    assert risk.volume_grid_floor(0.29999999999999993, 0.1, 100, 0.1) == 0.2


def test_unsupported_volume_spec_is_rejected():
    for bad in (spec(0.01, vmin=0.0), spec(0.0)):
        vol, g = risk.size_position(Settings(), 10000, bad, 1.1, 1.095)
        assert vol == 0 and not g.passed
    assert risk.spec_problems(spec(0.0)) and not risk.spec_problems(spec(0.01))


def test_equity_basis_changes_sizing_when_configured():
    sp = spec(0.01)
    eq, _ = risk.size_position(Settings(risk_basis="equity"), 20000, sp, 1.1, 1.095)
    assert eq == 0.4                                 # sizing receives the capital the engine chose (equity)
    assert risk.size_position(Settings(), 10000, sp, 1.1, 1.095)[0] == 0.2


def test_tick_value_scaling_non_usd_instrument():
    sp = spec(0.01, digits=3, tick_value=0.6667)      # e.g. JPY-quoted pair expressed in account currency
    vol, g = risk.size_position(Settings(), 10000, sp, 150.000, 149.500)
    lpl = risk._decimal_loss_per_lot(sp, 150.0, 149.5)
    assert g.passed and dec(vol) * lpl <= Decimal(100)
