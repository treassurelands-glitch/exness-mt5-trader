"""Historical simulation using exactly the live strategy code. Results are hypothetical, never a forecast.

Assumptions (also returned with every result): signal on closed candle, fill at next candle open (+ fixed spread for
buys), stop assumed hit first if SL and TP fall in one candle, break-even/trailing/trend-exit decided on candle close
and applied from the next candle, no swap/commission/slippage beyond the spread you enter, sizing assumed to be exactly
risk% of running equity (no lot rounding).
"""
from __future__ import annotations

import math
from typing import Optional

import numpy as np
import pandas as pd

from .config import Settings, TF_MINUTES
from .indicators import build_features, resample
from .strategy import evaluate_bar, plan_exit, plan_tp, trend_exit

ASSUMPTIONS = [
    "Hypothetical historical simulation; past results do not predict future results.",
    "Signals use closed candles only; fills at the next candle open, buys pay the configured spread.",
    "If stop and target are both inside one candle the stop is assumed to hit first.",
    "Break-even, trailing and trend exits are decided at candle close and apply from the next candle.",
    "Position size assumed to be exactly the configured risk % of running equity; swap, commission and extra slippage are not modelled.",
]


def prepare(prim: pd.DataFrame, s: Settings, h1=None, mtf=None, d1=None) -> pd.DataFrame:
    tf = TF_MINUTES[s.timeframe]
    mm = TF_MINUTES[s.mtf_timeframe]
    if tf > 60:
        raise ValueError("Backtest signal timeframe must be H1 or lower")
    h1 = h1 if h1 is not None else (prim if tf == 60 else resample(prim, 60))
    mtf = mtf if mtf is not None else resample(prim, mm)
    d1 = d1 if d1 is not None else resample(prim, 1440)
    return build_features(prim, h1, mtf, d1, tf, mm, s)


def run_backtest(prim: pd.DataFrame, s: Settings, symbol: str = "", spread_price: float = 0.0,
                 start_equity: float = 10000.0, digits: int = 5, point: float = 0.00001) -> dict:
    prim = prim.sort_values("time").reset_index(drop=True)
    if len(prim) < 600:
        raise ValueError("Need at least 600 completed candles for a meaningful backtest")
    f = prepare(prim, s)
    n = len(f)
    O, H, L, C = (f[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    T = f["time"].to_numpy()
    ATR = f["atr"].to_numpy(float)
    trig = (f["bull_engulf"] | f["bear_engulf"]).to_numpy() & f["vol_ok"].to_numpy()
    warm = max(s.ema_slow, s.sma_period + s.sma_slope_bars, s.momentum_lookback, s.atr_period, 30) + 5

    trades, equity, eq_curve = [], start_equity, [(str(T[0])[:19], start_equity)]
    pos = None
    pending = None
    signals = rejected = 0
    for i in range(warm, n):
        if pending is not None and pos is None:
            side, sl0 = pending["side"], pending["sl"]
            entry = O[i] + (spread_price if side == "BUY" else 0.0)
            sl0, tp0 = plan_exit(s, side, entry, sl0, digits)
            risk = abs(entry - sl0)
            valid = ((side == "BUY" and O[i] > sl0) or (side == "SELL" and O[i] + spread_price < sl0)) \
                and risk > 0 and abs(entry - pending["ref"]) <= s.max_entry_drift_r * pending["risk_ref"]
            if valid:
                pos = dict(side=side, entry=entry, sl=sl0, sl0=sl0, tp=tp0, risk=risk,
                           i0=i, t0=T[i], pending_exit=False)
            pending = None
        if pos is not None:
            side = pos["side"]
            exit_px = reason = None
            if pos["pending_exit"]:
                exit_px, reason = (O[i] if side == "BUY" else O[i] + spread_price), "trend_exit"
            elif side == "BUY":
                if L[i] <= pos["sl"]:
                    exit_px, reason = min(pos["sl"], O[i]), "stop" if pos["sl"] < pos["entry"] else "stop_protected"
                elif H[i] >= pos["tp"]:
                    exit_px, reason = pos["tp"], "target"
            else:
                if H[i] + spread_price >= pos["sl"]:
                    exit_px, reason = max(pos["sl"], O[i] + spread_price), "stop" if pos["sl"] > pos["entry"] else "stop_protected"
                elif L[i] + spread_price <= pos["tp"]:
                    exit_px, reason = pos["tp"], "target"
            if exit_px is None:
                # candle-close management for next candle
                prof = (C[i] - pos["entry"]) if side == "BUY" else (pos["entry"] - (C[i] + spread_price))
                r_now = prof / pos["risk"]
                if s.be_enabled and r_now >= s.be_trigger_r:
                    be = pos["entry"] + (s.be_offset_points * point if side == "BUY" else -s.be_offset_points * point)
                    pos["sl"] = max(pos["sl"], be) if side == "BUY" else min(pos["sl"], be)
                if s.trail_enabled and r_now >= s.trail_start_r and not math.isnan(ATR[i]):
                    cand = C[i] - s.trail_atr_mult * ATR[i] if side == "BUY" else C[i] + spread_price + s.trail_atr_mult * ATR[i]
                    pos["sl"] = max(pos["sl"], cand) if side == "BUY" else min(pos["sl"], cand)
                if s.trend_exit_enabled and trend_exit(f, i, side):
                    pos["pending_exit"] = True
                if s.max_bars_in_trade and i - pos["i0"] >= s.max_bars_in_trade:
                    pos["pending_exit"] = True
            else:
                # buys exit at bid-level prices; sells exit at ask-level prices (bid + spread) - already in exit_px
                pnl = (exit_px - pos["entry"]) if side == "BUY" else (pos["entry"] - exit_px)
                R = pnl / pos["risk"]
                money = R * equity * s.risk_pct / 100
                equity += money
                trades.append(dict(side=side, entry_time=str(pos["t0"])[:19], exit_time=str(T[i])[:19], entry=round(pos["entry"], digits),
                                   exit=round(exit_px, digits), sl=round(pos["sl0"], digits), R=round(R, 3), pnl=round(money, 2),
                                   bars=int(i - pos["i0"]), reason=reason))
                eq_curve.append((str(T[i])[:19], round(equity, 2)))
                pos = None
        if pos is None and pending is None and trig[i] and i < n - 1:
            d = evaluate_bar(f, i, s, symbol, digits)
            signals += 1
            if d.accepted:
                pending = dict(side=d.side, sl=d.sl, ref=d.ref_price, risk_ref=d.risk_dist_ref)
            else:
                rejected += 1
    if pos is not None:  # mark open trade, excluded from stats
        open_note = f"1 trade still open at end of data ({pos['side']}), excluded from statistics"
    else:
        open_note = None
    out = metrics(trades, start_equity, eq_curve)
    out.update(symbol=symbol, timeframe=s.timeframe, bars=n, from_=str(T[0])[:19], to=str(T[-1])[:19],
               triggers=signals, rejected_setups=rejected, open_note=open_note, assumptions=ASSUMPTIONS,
               settings_used={k: getattr(s, k) for k in ("risk_pct", "rr", "ema_fast", "ema_slow", "sma_period", "momentum_lookback", "min_confluence")},
               trades=trades, equity_curve=eq_curve[:: max(1, len(eq_curve) // 400)] + [eq_curve[-1]])
    return out


def metrics(trades: list, start_equity: float, eq_curve=None) -> dict:
    n = len(trades)
    if n == 0:
        return dict(n_trades=0, note="No completed trades in this sample.")
    R = np.array([t["R"] for t in trades])
    wins, losses = R[R > 0], R[R <= 0]
    eq = np.array([e for _, e in (eq_curve or [])] or [start_equity])
    peak = np.maximum.accumulate(eq)
    dd = float(((peak - eq) / peak).max() * 100)
    gp, gl = wins.sum(), -losses.sum()
    return dict(n_trades=n, win_rate=round(len(wins) / n * 100, 1), avg_R=round(float(R.mean()), 3),
                expectancy_R=round(float(R.mean()), 3), profit_factor=round(float(gp / gl), 2) if gl > 0 else None,
                net_R=round(float(R.sum()), 2), start_equity=start_equity, end_equity=round(float(eq[-1]), 2),
                return_pct=round(float((eq[-1] / start_equity - 1) * 100), 2), max_drawdown_pct=round(dd, 2),
                avg_win_R=round(float(wins.mean()), 2) if len(wins) else 0, avg_loss_R=round(float(losses.mean()), 2) if len(losses) else 0,
                best_R=round(float(R.max()), 2), worst_R=round(float(R.min()), 2),
                longest_losing_streak=_streak(R <= 0))


def _streak(mask) -> int:
    best = cur = 0
    for m in mask:
        cur = cur + 1 if m else 0
        best = max(best, cur)
    return best


def load_csv(text: str) -> pd.DataFrame:
    """Accepts MT5 export or generic CSV: time/date, open, high, low, close, tick_volume|volume."""
    import io
    df = pd.read_csv(io.StringIO(text), sep=None, engine="python")
    df.columns = [c.strip().strip("<>").lower() for c in df.columns]
    if "date" in df.columns and "time" in df.columns and not np.issubdtype(df["time"].dtype, np.datetime64):
        df["time"] = pd.to_datetime(df["date"].astype(str) + " " + df["time"].astype(str))
    elif "time" in df.columns:
        df["time"] = pd.to_datetime(df["time"])
    elif "date" in df.columns:
        df["time"] = pd.to_datetime(df["date"])
    else:
        raise ValueError("CSV needs a time or date column")
    vcol = next((c for c in ("tick_volume", "tickvol", "volume", "vol") if c in df.columns), None)
    df["volume"] = df[vcol] if vcol else 0
    for c in ("open", "high", "low", "close"):
        if c not in df.columns:
            raise ValueError(f"CSV missing column: {c}")
    return df[["time", "open", "high", "low", "close", "volume"]].dropna().sort_values("time").reset_index(drop=True)
