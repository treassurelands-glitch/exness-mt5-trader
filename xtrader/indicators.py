"""Vectorised indicators. Every input bar passed in must be a COMPLETED candle.

Columns expected: time (UTC, datetime64), open, high, low, close, volume (MT5 tick volume).
Higher-timeframe values are joined with an as-of rule on candle *close* time, so a bar never
sees a higher-timeframe candle that had not finished yet (no look-ahead).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .config import Settings, TF_MINUTES


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


def atr(df: pd.DataFrame, n: int) -> pd.Series:
    pc = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def pivots(h: pd.Series, l: pd.Series, c: pd.Series) -> pd.DataFrame:
    p = (h + l + c) / 3
    return pd.DataFrame({"P": p, "R1": 2 * p - l, "S1": 2 * p - h, "R2": p + (h - l), "S2": p - (h - l)})


def engulfing(df: pd.DataFrame, vol_lookback: int) -> pd.DataFrame:
    """Body-engulfing candles. Volume must exceed EACH of the prior N completed candles."""
    o, c, v = df["open"], df["close"], df["volume"]
    po, pc = o.shift(1), c.shift(1)
    bull = (c > o) & (pc < po) & (o <= pc) & (c >= po)
    bear = (c < o) & (pc > po) & (o >= pc) & (c <= po)
    prior_max = v.shift(1).rolling(vol_lookback, min_periods=vol_lookback).max()
    vol_ok = v > prior_max
    return pd.DataFrame({"bull_engulf": bull, "bear_engulf": bear, "vol_ok": vol_ok.fillna(False),
                         "prior_vol_max": prior_max})


def body_momentum(df: pd.DataFrame, lookback: int) -> pd.DataFrame:
    body = df["close"] - df["open"]
    bull = body.clip(lower=0).rolling(lookback, min_periods=lookback).sum()
    bear = (-body).clip(lower=0).rolling(lookback, min_periods=lookback).sum()
    return pd.DataFrame({"mom_bull": bull, "mom_bear": bear})


def resample(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """Resample OHLCV to a higher timeframe (left-labelled). Used by backtests on a single series."""
    r = df.set_index("time").resample(f"{minutes}min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
    return r.reset_index()


def _ns(s: pd.Series) -> pd.Series:
    return s.astype("datetime64[ns]")


def build_features(prim: pd.DataFrame, h1: pd.DataFrame, mtf: pd.DataFrame, d1: pd.DataFrame,
                   tf_min: int, mtf_min: int, s: Settings) -> pd.DataFrame:
    df = prim.reset_index(drop=True).copy()
    df["time"] = _ns(df["time"])
    df["close_time"] = df["time"] + pd.Timedelta(minutes=tf_min)
    df["date"] = df["time"].dt.normalize()

    df["ema_f"] = ema(df["close"], s.ema_fast)
    df["ema_s"] = ema(df["close"], s.ema_slow)
    df["ema_l"] = ema(df["close"], s.ema_long)
    df["sma"] = sma(df["close"], s.sma_period)
    df["sma_prev"] = df["sma"].shift(s.sma_slope_bars)
    df["atr"] = atr(df, s.atr_period)
    df = df.join(engulfing(df, s.engulf_vol_lookback)).join(body_momentum(df, s.momentum_lookback))

    # --- hourly pivots from the last COMPLETED H1 candle at each signal candle's close
    hh = h1.copy()
    hh["time"] = _ns(hh["time"])
    pv = pivots(hh["high"], hh["low"], hh["close"])
    pv["avail"] = hh["time"] + pd.Timedelta(minutes=60)
    pv = pv.dropna().sort_values("avail")
    df = pd.merge_asof(df, pv, left_on="close_time", right_on="avail", direction="backward").drop(columns=["avail"])

    # --- higher-timeframe EMA trend
    mm = mtf.copy()
    mm["time"] = _ns(mm["time"])
    mt = pd.DataFrame({"mtf_close": mm["close"], "mtf_ema_f": ema(mm["close"], s.ema_fast),
                       "mtf_ema_s": ema(mm["close"], s.ema_slow)})
    mt["avail"] = mm["time"] + pd.Timedelta(minutes=mtf_min)
    mt = mt.dropna().sort_values("avail")
    df = pd.merge_asof(df, mt, left_on="close_time", right_on="avail", direction="backward").drop(columns=["avail"])

    # --- daily range box (running, from signal-timeframe bars) and average daily range (completed days only)
    g = df.groupby("date")
    df["day_hi"] = g["high"].cummax()
    df["day_lo"] = g["low"].cummin()
    dd = d1.copy()
    dd["time"] = _ns(dd["time"])
    dd["rng"] = dd["high"] - dd["low"]
    dd["adr"] = dd["rng"].rolling(s.adr_days, min_periods=max(3, s.adr_days // 2)).mean().shift(1)
    dd["pd_hi"] = dd["high"].shift(1)
    dd["pd_lo"] = dd["low"].shift(1)
    dmap = dd.assign(date=dd["time"].dt.normalize()).drop_duplicates("date").set_index("date")
    for col in ("adr", "pd_hi", "pd_lo"):
        df[col] = df["date"].map(dmap[col])
    rng = (df["day_hi"] - df["day_lo"]).replace(0, np.nan)
    df["range_used"] = (df["day_hi"] - df["day_lo"]) / df["adr"]
    df["box_pos"] = (df["close"] - df["day_lo"]) / rng
    return df
