"""Synthetic OHLCV generators used ONLY to unit-test code paths. Never presented as market data."""
import numpy as np
import pandas as pd


def synthetic_bars(n=4000, tf_min=15, seed=7, start="2024-01-01", drift=0.0, vol=0.0004):
    rng = np.random.default_rng(seed)
    t = pd.date_range(start, periods=n, freq=f"{tf_min}min")
    ret = rng.normal(drift, vol, n)
    close = 1.1 * np.exp(np.cumsum(ret))
    open_ = np.r_[close[0], close[:-1]] * (1 + rng.normal(0, vol / 8, n))
    hi = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, vol / 2, n)))
    lo = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, vol / 2, n)))
    v = rng.integers(50, 500, n)
    return pd.DataFrame({"time": t, "open": open_, "high": hi, "low": lo, "close": close, "volume": v})


def bars_from(rows, start="2024-01-01", tf_min=15):
    t = pd.date_range(start, periods=len(rows), freq=f"{tf_min}min")
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"])
    df.insert(0, "time", t)
    return df
