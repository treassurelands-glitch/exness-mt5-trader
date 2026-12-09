"""Risk controls. Pure functions - no I/O - so every safeguard is unit-testable.

The risk layer has the final word: nothing in the strategy or the optional AI can bypass a failed Gate.
"""
from __future__ import annotations

import math
from decimal import ROUND_FLOOR, Decimal
from dataclasses import dataclass, asdict
from typing import Optional

from .broker.base import Account, Position, SymbolSpec, Tick
from .config import Settings


@dataclass
class Gate:
    name: str
    passed: bool
    detail: str

    def to_dict(self):
        return asdict(self)


def floor_step(x: float, step: float) -> float:
    if step <= 0:
        return x
    return math.floor(round(x / step, 9)) * step


def _d(x) -> Decimal:
    return Decimal(repr(float(x))) if not isinstance(x, Decimal) else x


def volume_grid_floor(v: float, vmin: float, vmax: float, step: float) -> float:
    """Largest valid broker volume <= v: an exact multiple of `step`, within [vmin, vmax]. 0.0 if none is affordable.

    Exact Decimal arithmetic (no binary-float artefacts); ALWAYS rounds down, so risk is never rounded up and volume
    is never raised to the minimum lot. (If a broker's minimum were not itself a multiple of the step, only true step
    multiples are produced and the broker's order_check remains the final arbiter.)"""
    if step <= 0 or vmin <= 0 or vmax < vmin:
        return 0.0
    dv, dmin, dmax, dstep = _d(v), _d(vmin), _d(vmax), _d(step)
    cap = min(dv, dmax)
    k = (cap / dstep).to_integral_value(rounding=ROUND_FLOOR)
    vol = k * dstep
    if vol < dmin:
        return 0.0
    return float(vol)


def round_volume(v: float, spec: SymbolSpec) -> float:
    return volume_grid_floor(v, spec.volume_min, spec.volume_max, spec.volume_step)


def loss_per_lot(spec: SymbolSpec, dist: float) -> float:
    tv = spec.tick_value_loss or spec.tick_value
    if spec.tick_size <= 0 or tv <= 0:
        return 0.0
    return dist / spec.tick_size * tv


def spec_problems(spec: SymbolSpec) -> list[str]:
    """Reasons a symbol's broker specification cannot be used for risk-based sizing (empty list = usable)."""
    out = []
    if spec.point <= 0:
        out.append("point size <= 0")
    if spec.tick_size <= 0:
        out.append("tick size <= 0")
    if (spec.tick_value_loss or spec.tick_value) <= 0:
        out.append("tick value <= 0")
    if spec.contract_size <= 0:
        out.append("contract size <= 0")
    if spec.volume_step <= 0:
        out.append("volume step <= 0")
    if spec.volume_min <= 0:
        out.append("volume min <= 0")
    if spec.volume_max < spec.volume_min:
        out.append("volume max < min")
    return out


def _decimal_loss_per_lot(spec: SymbolSpec, entry: float, sl: float) -> Decimal:
    """Loss per lot for the entry->stop distance in exact decimals. Prices are first quantised to the symbol's digits (the
    precision the broker quotes), which removes binary-float subtraction noise such as 1.1000-1.0950 != 0.0050."""
    dist = abs(_d(round(entry, spec.digits)) - _d(round(sl, spec.digits)))
    tv = _d(spec.tick_value_loss or spec.tick_value)
    ts = _d(spec.tick_size)
    if ts <= 0 or tv <= 0:
        return Decimal(0)
    return dist / ts * tv


def size_position(s: Settings, capital: float, spec: SymbolSpec, entry: float, sl: float) -> tuple[float, Gate]:
    """Lots so that a stop-out loses at most risk_pct of capital. Exact decimal arithmetic; always rounds DOWN to the broker's
    volume step; never rounds up to the minimum lot - if the budget cannot afford the minimum volume the trade is rejected."""
    lpl = _decimal_loss_per_lot(spec, entry, sl)
    if lpl <= 0 or capital <= 0:
        return 0.0, Gate("sizing", False, "Cannot compute loss per lot (missing tick value / capital)")
    if spec.volume_step <= 0 or spec.volume_min <= 0 or spec.volume_max < spec.volume_min:
        return 0.0, Gate("sizing", False, f"Unsupported broker volume specification (min {spec.volume_min}, max {spec.volume_max}, step {spec.volume_step})")
    risk_money = _d(capital) * _d(s.risk_pct) / Decimal(100)
    raw = risk_money / lpl
    cap = min(spec.volume_max, s.max_lot) if s.max_lot > 0 else spec.volume_max
    vol = volume_grid_floor(raw, spec.volume_min, cap, spec.volume_step)
    if vol <= 0:
        why = "below broker minimum" if raw < _d(spec.volume_min) else "application max_lot is below the broker minimum"
        return 0.0, Gate("sizing", False, f"Risk budget {float(risk_money):.2f} allows {float(raw):.4f} lots, {why} {spec.volume_min}. Not rounded up (would exceed risk).")
    actual = _d(vol) * lpl
    return vol, Gate("sizing", True, f"{vol:g} lots (step {spec.volume_step:g}) risks {float(actual):.2f} ({float(actual / _d(capital) * 100):.2f}% of {capital:.2f}); budget {float(risk_money):.2f}")


def validate_stops(spec: SymbolSpec, side: str, tick: Tick, sl: float, tp: float) -> tuple[float, float, Gate]:
    """Round to broker digits and enforce the minimum stop distance (stops level + freeze level)."""
    d = spec.digits
    sl, tp = round(sl, d), round(tp, d)
    minpts = max(spec.stops_level, spec.freeze_level)
    mind = minpts * spec.point
    if side == "BUY":
        ref = tick.bid
        ok = sl < ref - mind and tp > ref + mind and sl < tp
        det = f"SL {sl} / TP {tp} vs bid {ref}; min distance {mind:g} ({minpts} pts)"
    else:
        ref = tick.ask
        ok = sl > ref + mind and tp < ref - mind and sl > tp
        det = f"SL {sl} / TP {tp} vs ask {ref}; min distance {mind:g} ({minpts} pts)"
    return sl, tp, Gate("broker_stops", bool(ok), det)


def tick_fresh(s: Settings, tick: Optional[Tick], now_utc: float) -> Gate:
    if tick is None:
        return Gate("price_fresh", False, "No tick available")
    age = now_utc - (tick.time - s.server_utc_offset_hours * 3600)
    return Gate("price_fresh", age <= s.max_tick_age_s and tick.bid > 0 and tick.ask > 0, f"Tick age {age:.1f}s (max {s.max_tick_age_s}s)")


def spread_gate(s: Settings, spec: SymbolSpec, tick: Tick, risk_dist: float) -> Gate:
    sp = tick.ask - tick.bid
    pts = sp / spec.point if spec.point else 0
    pct = sp / risk_dist * 100 if risk_dist > 0 else 999
    ok = pct <= s.max_spread_pct_of_sl and (s.max_spread_points == 0 or pts <= s.max_spread_points)
    return Gate("spread", ok, f"Spread {pts:.0f} pts = {pct:.1f}% of stop distance (max {s.max_spread_pct_of_sl:g}%"
                + (f", {s.max_spread_points} pts" if s.max_spread_points else "") + ")")


def drift_gate(s: Settings, side: str, tick: Tick, ref_price: float, risk_ref: float) -> Gate:
    px = tick.ask if side == "BUY" else tick.bid
    drift = (px - ref_price) if side == "BUY" else (ref_price - px)   # positive = price already ran in our favour/against? (adverse if + for buy)
    r = abs(px - ref_price) / risk_ref if risk_ref > 0 else 999
    return Gate("entry_drift", r <= s.max_entry_drift_r, f"Price moved {r:.2f}R since the signal close (max {s.max_entry_drift_r:g}R)")


def signal_age_gate(s: Settings, bar_close_utc: float, tf_minutes: int, now_utc: float) -> Gate:
    age = now_utc - bar_close_utc
    lim = s.max_signal_age_bars * tf_minutes * 60
    return Gate("signal_age", 0 <= age <= lim, f"Signal candle closed {age:.0f}s ago (max {lim:.0f}s)")


def currency_legs(spec: SymbolSpec, side: str):
    base = spec.currency_base or spec.name
    quote = spec.currency_profit or "USD"
    return [(base, 1 if side == "BUY" else -1), (quote, -1 if side == "BUY" else 1)]


def open_risk_money(positions: list[Position], specs: dict[str, SymbolSpec]) -> float:
    tot = 0.0
    for p in positions:
        sp = specs.get(p.symbol)
        if not sp or not p.sl:
            continue
        adverse = (p.price_open - p.sl) if p.side == "BUY" else (p.sl - p.price_open)
        if adverse > 0:
            tot += loss_per_lot(sp, adverse) * p.volume
    return tot


def position_category(p, magic: Optional[int] = None) -> str:
    """AUTO / MANUAL / HEDGE from the order comment this app stamps on every order (XT.. / XM.. / XH..).
    Positions with another magic number (placed by hand in the terminal or by other robots) are OTHER: they count toward the total only."""
    if magic is not None and p.magic != magic:
        return "OTHER"
    c = getattr(p, "comment", "") or ""
    return "HEDGE" if c.startswith("XH") else ("MANUAL" if c.startswith("XM") else "AUTO")


def exposure_gates(s: Settings, symbol: str, side: str, spec: SymbolSpec, new_risk_money: float, capital: float,
                   positions: list[Position], specs: dict[str, SymbolSpec], category: str = "AUTO",
                   now_server: Optional[float] = None, last_entry: Optional[float] = None) -> list[Gate]:
    g = []
    g.append(Gate("max_positions", len(positions) < s.max_open_positions, f"{len(positions)} open incl. hedges (max {s.max_open_positions})"))
    cat_limit = s.max_manual_positions if category == "MANUAL" else s.max_auto_positions
    n_cat = sum(1 for p in positions if position_category(p, s.order_magic) == category)
    g.append(Gate("category_limit", n_cat < cat_limit, f"{n_cat} {category} open (max {cat_limit})"))
    same = [p for p in positions if p.symbol == symbol and position_category(p, s.order_magic) != "HEDGE"]
    if category == "AUTO" and not s.allow_multiple_entries:
        g.append(Gate("per_symbol", len(same) < 1, f"{len(same)} open on {symbol} (Allow multiple entries is OFF: max 1)"))
    else:
        g.append(Gate("per_symbol", len(same) < s.max_positions_per_symbol, f"{len(same)} open on {symbol} (max {s.max_positions_per_symbol})"))
    if category == "AUTO" and s.allow_multiple_entries and last_entry is not None and now_server is not None and s.min_entry_interval_s > 0:
        wait = s.min_entry_interval_s - (now_server - last_entry)
        g.append(Gate("entry_interval", wait <= 0, f"last AUTO entry on {symbol} was {now_server - last_entry:.0f} s ago (min {s.min_entry_interval_s} s)"))
    legs = {}
    for p in positions:
        sp = specs.get(p.symbol)
        if sp:
            for cur, sgn in currency_legs(sp, p.side):
                legs.setdefault((cur, sgn), 0)
                legs[(cur, sgn)] += 1
    worst, worst_n = "", 0
    for cur, sgn in currency_legs(spec, side):
        n = legs.get((cur, sgn), 0)
        if n + 1 > worst_n:
            worst, worst_n = f"{'long' if sgn > 0 else 'short'} {cur}", n + 1
    g.append(Gate("currency_exposure", worst_n <= s.max_positions_per_currency, f"Would be {worst_n} positions {worst} (max {s.max_positions_per_currency})"))
    total = open_risk_money(positions, specs) + new_risk_money
    pct = total / capital * 100 if capital > 0 else 999
    g.append(Gate("total_risk", pct <= s.max_total_risk_pct + 1e-9, f"Total open risk would be {pct:.2f}% (max {s.max_total_risk_pct:g}%)"))
    return g


def margin_gate(s: Settings, acct: Account, margin_needed: Optional[float]) -> Gate:
    if margin_needed is None:
        return Gate("margin", False, "Broker could not compute required margin")
    if margin_needed > acct.free_margin * s.max_margin_use_pct / 100:
        return Gate("margin", False, f"Needs {margin_needed:.2f} margin; limit {s.max_margin_use_pct:g}% of free margin {acct.free_margin:.2f}")
    new_margin = acct.margin + margin_needed
    lvl = acct.equity / new_margin * 100 if new_margin > 0 else float("inf")
    return Gate("margin", lvl >= s.min_margin_level_pct, f"Margin {margin_needed:.2f}; level after entry {lvl:.0f}% (min {s.min_margin_level_pct:g}%)")


def daily_loss_pct(realised_today: float, floating: float, start_balance: float) -> float:
    return -(realised_today + floating) / start_balance * 100 if start_balance > 0 else 0.0


def drawdown_pct(peak: float, equity: float) -> float:
    return (peak - equity) / peak * 100 if peak > 0 else 0.0


def new_sl_for_management(s: Settings, side: str, entry: float, cur_sl: float, price: float, risk_dist: float,
                          atr: Optional[float], spec: SymbolSpec, spread: float):
    """Break-even then ATR trailing. Only ever tightens the stop. Returns (new_sl|None, reason)."""
    if risk_dist <= 0:
        return None, ""
    buy = side == "BUY"
    prof = (price - entry) if buy else (entry - price)
    r = prof / risk_dist
    cand, why = None, ""
    if s.be_enabled and r >= s.be_trigger_r:
        off = spread + s.be_offset_points * spec.point
        cand, why = (entry + off if buy else entry - off), f"break-even at {r:.2f}R"
    if s.trail_enabled and r >= s.trail_start_r and atr:
        t = price - s.trail_atr_mult * atr if buy else price + s.trail_atr_mult * atr
        if cand is None or (t > cand if buy else t < cand):
            cand, why = t, f"trailing {s.trail_atr_mult:g}xATR at {r:.2f}R"
    if cand is None:
        return None, ""
    cand = round(cand, spec.digits)
    improves = (cand > cur_sl + spec.point * 0.5) if buy else (cur_sl == 0 or cand < cur_sl - spec.point * 0.5)
    if not improves:
        return None, ""
    mind = max(spec.stops_level, spec.freeze_level) * spec.point
    if buy and cand > price - mind - spec.point * 0.5:
        return None, ""
    if (not buy) and cand < price + mind + spec.point * 0.5:
        return None, ""
    return cand, why
