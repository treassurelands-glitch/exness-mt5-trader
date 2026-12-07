"""User-chosen fixed pip stop/take-profit mode. Default behaviour is unchanged; safety checks still apply."""
import pytest
from xtrader.config import Settings
from xtrader.strategy import fixed_exit_prices, pip_size, plan_exit, plan_tp, exit_rules_text


def test_default_mode_is_the_original_structure_exit():
    s = Settings()
    assert s.exit_mode == "structure"
    assert plan_exit(s, "BUY", 1.1, 1.0, 5) == (1.0, plan_tp("BUY", 1.1, 1.0, s.rr))


@pytest.mark.parametrize("digits,pip", [(5, 0.0001), (3, 0.01), (2, 0.01), (4, 0.0001)])
def test_pip_size(digits, pip):
    assert pip_size(digits) == pytest.approx(pip)


def test_fixed_prices_both_sides():
    s = Settings(exit_mode="fixed_pips", sl_pips=25, tp_pips=40)
    sl, tp = plan_exit(s, "BUY", 1.1, 1.0, 5)
    assert sl == pytest.approx(1.0975) and tp == pytest.approx(1.104)
    sl, tp = plan_exit(s, "SELL", 150.0, 151.0, 3)
    assert sl == pytest.approx(150.25) and tp == pytest.approx(149.6)


def test_rules_text_states_fixed_mode():
    assert "25-pip stop" in exit_rules_text(Settings(exit_mode="fixed_pips"))


def _synth():
    import numpy as np
    from tests.test_strategy import synthetic_bars
    return np, synthetic_bars


def test_stop_beyond_safety_limit_is_rejected_not_altered():
    from xtrader.backtest import prepare
    from xtrader.strategy import evaluate_bar
    np, synthetic_bars = _synth()
    s = Settings(exit_mode="fixed_pips", sl_pips=5000.0, min_confluence=0, req_ema=False, req_mtf=False)
    f = prepare(synthetic_bars(6000, seed=3), s)
    checked = 0
    for i in np.flatnonzero((f.bull_engulf | f.bear_engulf) & f.vol_ok)[:200]:
        d = evaluate_bar(f, int(i), s, "T", 5)
        if any(c.name == "history" for c in d.checks) or not d.side:
            continue
        stop = [c for c in d.checks if c.name == "stop"][0]
        assert not stop.passed and not d.accepted           # rejected, never clamped
        assert abs(d.ref_price - d.sl) == pytest.approx(5000 * 0.0001)
        checked += 1
    assert checked > 0


def test_backtest_in_fixed_mode_uses_the_chosen_distances():
    from xtrader.backtest import run_backtest
    np, synthetic_bars = _synth()
    s = Settings(exit_mode="fixed_pips", sl_pips=25, tp_pips=50, min_confluence=0, req_mtf=False, use_mtf=False,
                 max_sl_adr_frac=2.0, max_sl_atr=10.0, min_sl_atr=0.01)
    res = run_backtest(synthetic_bars(20000, seed=5), s, "SYNTH", spread_price=0.00005)
    assert res["n_trades"] > 0
    for tr in res["trades"]:
        assert abs(tr["entry"] - tr["sl"]) == pytest.approx(25 * 0.0001, abs=2e-5)


def test_maximum_entry_level_accepts_setups_standard_rejects_and_keeps_stop_check():
    from xtrader.backtest import prepare
    from xtrader.strategy import evaluate_bar
    np, synthetic_bars = _synth()
    std = Settings()
    mx = Settings(req_ema=False, req_mtf=False, min_confluence=0)
    f = prepare(synthetic_bars(8000, seed=3), std)
    acc_std = acc_mx = 0
    for i in np.flatnonzero((f.bull_engulf | f.bear_engulf) & f.vol_ok):
        ds, dm = evaluate_bar(f, int(i), std, "T", 5), evaluate_bar(f, int(i), mx, "T", 5)
        acc_std += ds.accepted
        acc_mx += dm.accepted
        if dm.accepted:
            assert [c for c in dm.checks if c.name == "stop"][0].passed      # stop-distance safety is never bypassed
        if ds.accepted:
            assert dm.accepted                                                # Maximum is a superset of Standard
    assert acc_mx > acc_std
