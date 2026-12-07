"""Transparent confluence strategy. Pure functions: same code path for live scanning and backtests.

ENTRY  (all must hold, evaluated on a CLOSED candle):
  1. Trigger: bullish/bearish engulfing candle whose volume exceeds each of the prior N completed candles.
  2. Every *required* enabled check passes.
  3. At least `min_confluence` of the enabled, non-required checks pass.
  4. Stop (pattern extreme -/+ ATR buffer) lies within the ATR and ADR limits.
  Execution happens at the next price after the close; take-profit = entry +/- rr x risk.
EXIT   server-side SL/TP always; break-even; ATR trailing; optional close-through-slow-EMA; optional time stop.
INVALID the setup is void if price crosses the stop before entry, drifts > max_entry_drift_r from the signal
        close, or the signal is older than max_signal_age_bars.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Optional

import pandas as pd

from .config import Settings


@dataclass
class Check:
    name: str
    label: str
    passed: bool
    required: bool
    detail: str


@dataclass
class Decision:
    symbol: str
    timeframe: str
    bar_time: str
    side: Optional[str] = None           # BUY / SELL / None
    accepted: bool = False
    summary: str = ""
    checks: list = field(default_factory=list)
    ref_price: float = 0.0               # signal candle close
    sl: float = 0.0                      # absolute stop price
    atr: float = 0.0
    risk_dist_ref: float = 0.0
    invalidation: str = ""
    exit_rules: str = ""
    score: str = ""

    def to_dict(self):
        return asdict(self)


def _f(x, nd=5):
    try:
        return f"{float(x):.{nd}f}"
    except (TypeError, ValueError):
        return "n/a"


def plan_tp(side: str, entry: float, sl: float, rr: float) -> float:
    risk = abs(entry - sl)
    return entry + rr * risk if side == "BUY" else entry - rr * risk


def pip_size(digits: int) -> float:
    """1 pip: 10 points on 3/5-digit symbols, otherwise the smallest price step."""
    return 10.0 ** -digits * (10 if digits in (3, 5) else 1)


def fixed_exit_prices(s: Settings, side: str, entry: float, digits: int) -> tuple[float, float]:
    pip = pip_size(digits)
    sl_d, tp_d = s.sl_pips * pip, s.tp_pips * pip
    return (entry - sl_d, entry + tp_d) if side == "BUY" else (entry + sl_d, entry - tp_d)


def plan_exit(s: Settings, side: str, entry: float, structure_sl: float, digits: int) -> tuple[float, float]:
    """(stop, take-profit) for an order at `entry` under the user's chosen exit mode."""
    if s.exit_mode == "fixed_pips":
        return fixed_exit_prices(s, side, entry, digits)
    return structure_sl, plan_tp(side, entry, structure_sl, s.rr)


def exit_rules_text(s: Settings) -> str:
    tpt = f"fixed {s.sl_pips:g}-pip stop and {s.tp_pips:g}-pip take-profit" if s.exit_mode == "fixed_pips" else f"stop beyond the pattern and {s.rr:g}R take-profit"
    parts = [f"Server-side stop loss and take-profit ({tpt}) are attached to every order."]
    if s.be_enabled:
        parts.append(f"Break-even at +{s.be_trigger_r:g}R.")
    if s.trail_enabled:
        parts.append(f"ATR trailing ({s.trail_atr_mult:g}x) from +{s.trail_start_r:g}R.")
    if s.trend_exit_enabled:
        parts.append("Close if a candle closes back through the slow EMA against the position.")
    if s.max_bars_in_trade:
        parts.append(f"Time stop after {s.max_bars_in_trade} bars.")
    return " ".join(parts)


def evaluate_bar(f: pd.DataFrame, i: int, s: Settings, symbol: str, digits: int = 5) -> Decision:
    """Evaluate closed candle i of feature frame f. Returns a Decision (accepted or rejected, always explained)."""
    r = f.iloc[i]
    d = Decision(symbol=symbol, timeframe=s.timeframe, bar_time=str(r["time"]), ref_price=float(r["close"]),
                 atr=float(r["atr"]) if pd.notna(r["atr"]) else 0.0, exit_rules=exit_rules_text(s))
    bull = bool(r["bull_engulf"]) and bool(r["vol_ok"])
    bear = bool(r["bear_engulf"]) and bool(r["vol_ok"])
    if not (bull or bear):
        if bool(r["bull_engulf"]) or bool(r["bear_engulf"]):
            d.summary = (f"Engulfing candle found but volume {_f(r['volume'] if 'volume' in r else 0, 0)} did not exceed each of the "
                         f"prior {s.engulf_vol_lookback} candles (max {_f(r['prior_vol_max'], 0)}).")
        else:
            d.summary = "No engulfing trigger."
        return d
    side = "BUY" if bull else "SELL"
    d.side = side
    buy = side == "BUY"
    d.checks.append(Check("trigger", "Engulfing + volume", True, True,
                          f"{'Bullish' if buy else 'Bearish'} engulfing; volume {_f(r['volume'], 0)} > prior-{s.engulf_vol_lookback} max {_f(r['prior_vol_max'], 0)}"))
    c = float(r["close"])
    nd = digits

    def need(x):
        return pd.notna(x)

    if s.use_ema:
        ok = need(r["ema_s"]) and ((r["ema_f"] > r["ema_s"] and c > r["ema_s"]) if buy else (r["ema_f"] < r["ema_s"] and c < r["ema_s"]))
        if ok and s.use_ema_long:
            ok = need(r["ema_l"]) and ((c > r["ema_l"]) if buy else (c < r["ema_l"]))
        d.checks.append(Check("ema", "EMA trend", bool(ok), s.req_ema,
                              f"EMA{s.ema_fast} {_f(r['ema_f'], nd)} / EMA{s.ema_slow} {_f(r['ema_s'], nd)}, close {_f(c, nd)}"
                              + (f", EMA{s.ema_long} {_f(r['ema_l'], nd)}" if s.use_ema_long else "")))
    if s.use_mtf:
        ok = need(r["mtf_ema_s"]) and ((r["mtf_ema_f"] > r["mtf_ema_s"] and r["mtf_close"] > r["mtf_ema_s"]) if buy
                                       else (r["mtf_ema_f"] < r["mtf_ema_s"] and r["mtf_close"] < r["mtf_ema_s"]))
        d.checks.append(Check("mtf", f"{s.mtf_timeframe} trend", bool(ok), s.req_mtf,
                              f"{s.mtf_timeframe} EMA{s.ema_fast} {_f(r['mtf_ema_f'], nd)} vs EMA{s.ema_slow} {_f(r['mtf_ema_s'], nd)}"))
    if s.use_sma:
        ok = need(r["sma"]) and need(r["sma_prev"]) and ((c > r["sma"] and r["sma"] > r["sma_prev"]) if buy else (c < r["sma"] and r["sma"] < r["sma_prev"]))
        d.checks.append(Check("sma", "SMA confirmation", bool(ok), s.req_sma,
                              f"SMA{s.sma_period} {_f(r['sma'], nd)} (was {_f(r['sma_prev'], nd)} {s.sma_slope_bars} bars ago), close {_f(c, nd)}"))
    if s.use_momentum:
        dom, opp = (r["mom_bull"], r["mom_bear"]) if buy else (r["mom_bear"], r["mom_bull"])
        ok = need(dom) and need(opp) and (dom >= s.momentum_ratio * opp if opp > 0 else dom > 0)
        d.checks.append(Check("momentum", "Body momentum", bool(ok), s.req_momentum,
                              f"{'Bull' if buy else 'Bear'} bodies {_f(dom, nd)} vs {'bear' if buy else 'bull'} {_f(opp, nd)} over {s.momentum_lookback} bars (need x{s.momentum_ratio:g})"))

    # stop and risk geometry (needed by pivot-room and range checks)
    a = d.atr
    if not a or not need(r["adr"]):
        d.summary = "Insufficient history for ATR/ADR; setup rejected."
        d.checks.append(Check("history", "History", False, True, "ATR or ADR not available yet"))
        return d
    prev = f.iloc[i - 1] if i > 0 else r
    if buy:
        sl = min(float(r["low"]), float(prev["low"])) - s.sl_buffer_atr * a
        risk = c - sl
    else:
        sl = max(float(r["high"]), float(prev["high"])) + s.sl_buffer_atr * a
        risk = sl - c
    if s.exit_mode == "fixed_pips":
        risk = s.sl_pips * pip_size(digits)               # the user's own distance: not clamped, only checked below
    else:
        risk = max(risk, s.min_sl_atr * a)
    sl = c - risk if buy else c + risk
    d.sl, d.risk_dist_ref = sl, risk
    geo_ok = risk <= s.max_sl_atr * a and risk <= s.max_sl_adr_frac * float(r["adr"]) and (s.exit_mode != "fixed_pips" or risk >= s.min_sl_atr * a)
    d.checks.append(Check("stop", "Stop distance", bool(geo_ok), True,
                          f"Stop {_f(sl, nd)} = {_f(risk / a, 2)} ATR, {_f(risk / r['adr'], 2)} of ADR (limits {s.max_sl_atr:g} ATR / {s.max_sl_adr_frac:g} ADR)"))

    if s.use_pivot:
        lv = {k: r[k] for k in ("P", "R1", "R2", "S1", "S2")}
        if not need(lv["P"]):
            ok, det = False, "no completed H1 pivot yet"
        else:
            bias = c > lv["P"] if buy else c < lv["P"]
            beyond = [v for v in lv.values() if (v > c if buy else v < c)]
            room = (min(beyond) - c if buy else c - max(beyond)) if beyond else float("inf")
            ok = bool(bias) and room >= s.pivot_min_room_r * risk
            det = (f"H1 pivot {_f(lv['P'], nd)} ({'above' if c > lv['P'] else 'below'}); nearest "
                   f"{'resistance' if buy else 'support'} room {'open' if room == float('inf') else _f(room / risk, 2) + 'R'} (need {s.pivot_min_room_r:g}R)")
        d.checks.append(Check("pivot", "Hourly pivot", bool(ok), s.req_pivot, det))
    if s.use_range:
        ru, bp = r["range_used"], r["box_pos"]
        lim = s.box_pos_limit if buy else 1 - s.box_pos_limit
        pos_ok = (not need(bp)) or (bp <= lim if buy else bp >= lim)
        ok = need(ru) and ru * 100 <= s.max_range_used_pct and pos_ok
        d.checks.append(Check("range", "Daily range box / ADR", bool(ok), s.req_range,
                              f"Today's range {_f(ru * 100, 0)}% of ADR (max {s.max_range_used_pct:g}%), box position {_f(bp, 2)} (limit {'<=' if buy else '>='} {_f(lim, 2)}); ADR {_f(r['adr'], nd)}"))

    req_fail = [c_ for c_ in d.checks if c_.required and not c_.passed]
    opt = [c_ for c_ in d.checks if not c_.required and c_.name not in ("trigger", "stop", "history")]
    opt_pass = sum(1 for c_ in opt if c_.passed)
    need_opt = min(s.min_confluence, len(opt))
    d.score = f"{opt_pass}/{len(opt)} optional (need {need_opt}); {sum(1 for c_ in d.checks if c_.required and c_.passed)}/{sum(1 for c_ in d.checks if c_.required)} required"
    if req_fail:
        d.summary = f"{side} rejected: required check failed - " + ", ".join(c_.label for c_ in req_fail)
    elif opt_pass < need_opt:
        d.summary = f"{side} rejected: confluence {opt_pass}/{len(opt)} below minimum {need_opt}"
    else:
        d.accepted = True
        d.summary = f"{side} accepted on closed candle: {d.score}"
    inv_dir = "below" if buy else "above"
    d.invalidation = (f"Void if price trades {inv_dir} {_f(sl, nd)} before entry, drifts more than {s.max_entry_drift_r:g}R from {_f(c, nd)}, "
                      f"or is older than {s.max_signal_age_bars:g} candle(s).")
    return d


def trend_exit(f: pd.DataFrame, i: int, side: str) -> bool:
    r = f.iloc[i]
    if pd.isna(r["ema_s"]):
        return False
    return r["close"] < r["ema_s"] if side == "BUY" else r["close"] > r["ema_s"]
