import numpy as np
import pandas as pd
import pytest

from xtrader.config import Settings
from xtrader.indicators import engulfing, build_features, resample, body_momentum, pivots
from xtrader.backtest import run_backtest, metrics, prepare
from xtrader.strategy import evaluate_bar, plan_tp
from tests.helpers import synthetic_bars, bars_from


def test_engulfing_requires_volume_above_each_prior_five():
    rows = [(1.10, 1.101, 1.099, 1.1005, 100)] * 5
    rows += [(1.1010, 1.1012, 1.0990, 1.0995, 90)]          # bearish candle
    rows += [(1.0993, 1.1030, 1.0990, 1.1025, 101)]         # bullish engulfing, vol 101 > all prior 5 (max 100)
    e = engulfing(bars_from(rows), 5)
    assert bool(e.bull_engulf.iloc[-1]) and bool(e.vol_ok.iloc[-1])
    rows[-1] = (1.0993, 1.1030, 1.0990, 1.1025, 100)         # equal to the max -> must fail (strictly greater)
    e = engulfing(bars_from(rows), 5)
    assert bool(e.bull_engulf.iloc[-1]) and not bool(e.vol_ok.iloc[-1])


def test_bearish_engulfing_detected():
    rows = [(1.10, 1.101, 1.099, 1.1005, 100)] * 5
    rows += [(1.0990, 1.1012, 1.0988, 1.1008, 90)]          # bullish
    rows += [(1.1011, 1.1013, 1.0970, 1.0975, 500)]         # bearish engulfing
    e = engulfing(bars_from(rows), 5)
    assert bool(e.bear_engulf.iloc[-1]) and bool(e.vol_ok.iloc[-1])


def test_body_momentum_sums():
    rows = [(1.0, 1.2, 0.9, 1.1, 1), (1.1, 1.15, 0.8, 0.9, 1), (1.0, 1.3, 1.0, 1.2, 1)]
    m = body_momentum(bars_from(rows), 3)
    assert m.mom_bull.iloc[-1] == pytest.approx(0.3)
    assert m.mom_bear.iloc[-1] == pytest.approx(0.2)


def test_pivots_formula():
    p = pivots(pd.Series([1.2]), pd.Series([1.0]), pd.Series([1.1]))
    assert p.P.iloc[0] == pytest.approx(1.1)
    assert p.R1.iloc[0] == pytest.approx(1.2) and p.S1.iloc[0] == pytest.approx(1.0)


def test_no_lookahead_in_higher_timeframe_join():
    s = Settings()
    df = synthetic_bars(3000)
    f = prepare(df, s)
    h1 = resample(df, 60)
    # pick a signal bar and check the pivot used comes from an H1 candle that had closed by then
    k = 1500
    close_t = f["close_time"].iloc[k]
    done = h1[h1["time"] + pd.Timedelta(minutes=60) <= close_t].iloc[-1]
    assert f["P"].iloc[k] == pytest.approx((done.high + done.low + done.close) / 3)
    # the same must be true after truncating future data (features at k unchanged)
    f2 = prepare(df.iloc[: k + 1].copy(), s)
    for col in ("P", "mtf_ema_f", "adr", "range_used", "ema_s", "atr"):
        assert f2[col].iloc[k] == pytest.approx(f[col].iloc[k], rel=1e-9, nan_ok=True), col


def test_plan_tp_geometry():
    assert plan_tp("BUY", 1.10, 1.09, 2.0) == pytest.approx(1.12)
    assert plan_tp("SELL", 1.10, 1.11, 2.0) == pytest.approx(1.08)


def test_decisions_are_always_explained_and_stop_on_correct_side():
    s = Settings(min_confluence=0, req_ema=False, req_mtf=False, max_sl_adr_frac=2.0, max_sl_atr=10.0)
    f = prepare(synthetic_bars(6000, seed=3), s)
    seen = 0
    for i in np.flatnonzero((f.bull_engulf | f.bear_engulf) & f.vol_ok)[:200]:
        d = evaluate_bar(f, int(i), s, "TEST")
        assert d.summary
        if d.side and any(c.name == "history" for c in d.checks):
            assert not d.accepted and "history" in d.summary.lower()   # warm-up bars are rejected, explained
            continue
        if d.side:
            seen += 1
            assert d.checks and d.invalidation
            assert (d.sl < d.ref_price) if d.side == "BUY" else (d.sl > d.ref_price)
    assert seen > 0


def test_rejection_when_required_check_fails():
    s = Settings(req_ema=True, use_ema=True)
    f = prepare(synthetic_bars(6000, seed=11), s)
    rejected = 0
    for i in np.flatnonzero((f.bull_engulf | f.bear_engulf) & f.vol_ok):
        d = evaluate_bar(f, int(i), s, "T")
        ema = [c for c in d.checks if c.name == "ema"]
        if any(c.name == "history" for c in d.checks):
            continue
        if ema and not ema[0].passed:
            assert not d.accepted and "EMA trend" in d.summary
            rejected += 1
    assert rejected > 0


def test_backtest_runs_and_is_consistent():
    s = Settings(min_confluence=0, req_mtf=False, use_mtf=False, max_sl_adr_frac=2.0, max_sl_atr=10.0)
    df = synthetic_bars(20000, seed=5)
    res = run_backtest(df, s, "SYNTH", spread_price=0.00005)
    assert res["n_trades"] > 5
    assert len(res["trades"]) == res["n_trades"]
    # reported net R equals the sum of trade R
    assert res["net_R"] == pytest.approx(sum(t["R"] for t in res["trades"]), abs=0.05)
    # no trade can lose more than ~1R plus gap/spread slippage
    assert min(t["R"] for t in res["trades"]) > -1.6
    assert res["assumptions"]
    # determinism
    assert run_backtest(df, s, "SYNTH", spread_price=0.00005)["net_R"] == res["net_R"]


def test_backtest_costs_reduce_results():
    s = Settings(min_confluence=0, req_mtf=False, use_mtf=False, max_sl_adr_frac=2.0, max_sl_atr=10.0)
    df = synthetic_bars(20000, seed=5)
    free = run_backtest(df, s, "S", spread_price=0.0)
    costly = run_backtest(df, s, "S", spread_price=0.0003)
    assert costly["net_R"] < free["net_R"]


def test_metrics_empty_has_no_fabricated_numbers():
    m = metrics([], 10000)
    assert m["n_trades"] == 0 and "win_rate" not in m
