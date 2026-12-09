"""Controlled hedging (OFF by default, user-enabled).

Rules, exactly as specified by the user:
 * Only this bot's own positions (its MagicNumber) are watched. A hedge is tagged with the comment ``XH<parent ticket>``.
 * When a trade's floating loss reaches the trigger distance (pips or x ATR) ONE opposite order is opened on the same symbol.
   At most one hedge per trade, ever (remembered in the database, so a closed hedge is never re-opened).
 * Hedge size = initial size x ratio (ratio <= 1.0). No multipliers, no martingale.
 * No hedge if the spread is above the limit, the account is not in HEDGING mode, or any normal execution gate fails.
 * Basket exit: when the combined net profit (profit + swap + commission) of trade and hedge reaches the target, both are closed.
 * The hedge trails behind price by the trailing distance once it is in profit by that distance.
 * Emergency equity stop: if equity falls the chosen % below balance, everything of this bot is closed and trading is halted.

A hedge does NOT remove risk: it freezes the floating loss, costs the spread a second time and adds margin use. The hedge's own
protective levels are the mirror of the parent's: stop at the parent's take-profit, target at the parent's stop-loss.
"""
from __future__ import annotations

import time

from . import risk
from .broker.base import OrderRequest, ResultUnknown
from .strategy import pip_size

PREFIX = "XH"
MAX_HEDGES_PER_TRADE = 1          # fixed by design; not a setting


def is_hedge(p) -> bool:
    return (p.comment or "").startswith(PREFIX)


def parent_of(p):
    try:
        return int((p.comment or "")[len(PREFIX):])
    except ValueError:
        return None


def trigger_distance(s, sp, atr_value):
    """Price distance of floating loss that triggers a hedge, or None if it cannot be determined."""
    if s.hedge_trigger_mode == "pips":
        return s.hedge_trigger_pips * pip_size(sp.digits)
    if atr_value and atr_value > 0:
        return s.hedge_trigger_atr * atr_value
    return None


def floating_loss_distance(p, tk) -> float:
    price = tk.bid if p.side == "BUY" else tk.ask
    return (p.price_open - price) if p.side == "BUY" else (price - p.price_open)


def hedge_volume(s, sp, parent_volume):
    return risk.volume_grid_floor(parent_volume * min(s.hedge_ratio, 1.0), sp.volume_min, sp.volume_max, sp.volume_step)


def trail_sl(h, tk, sp, trail_pips):
    """New trailing stop for a hedge position, or None if no improvement is possible/allowed."""
    dist = trail_pips * pip_size(sp.digits)
    min_gap = max(sp.stops_level, sp.freeze_level) * sp.point
    if h.side == "BUY":
        price = tk.bid
        if price - h.price_open < dist:
            return None
        new = round(price - dist, sp.digits)
        if (h.sl and new <= h.sl) or price - new < min_gap:
            return None
    else:
        price = tk.ask
        if h.price_open - price < dist:
            return None
        new = round(price + dist, sp.digits)
        if (h.sl and new >= h.sl) or new - price < min_gap:
            return None
    return new


def commissions(engine, positions) -> dict:
    """position ticket -> total commission charged so far (negative numbers), from the deal history."""
    if not positions:
        return {}
    since = min(p.time for p in positions) - 3600
    try:
        deals = engine.broker.deals(since)
    except Exception:
        return {}
    ids = {p.ticket for p in positions}
    out: dict = {}
    for d in deals:
        if d.position_id in ids:
            out[d.position_id] = out.get(d.position_id, 0.0) + d.commission
    return out


def run(engine, acct) -> None:
    s = engine.s
    if not s.hedge_enabled or engine.conn != "CONNECTED":
        return
    # ---- emergency equity stop (checked first, before anything is opened)
    if acct.balance > 0 and (acct.balance - acct.equity) / acct.balance * 100 >= s.hedge_equity_stop_pct and not engine._emergency.is_set():
        engine.log("ERROR", f"Hedging equity stop: equity {acct.equity:.2f} is {(acct.balance - acct.equity) / acct.balance * 100:.1f}% below balance {acct.balance:.2f}")
        engine.emergency_stop(f"Hedging equity stop ({s.hedge_equity_stop_pct:g}% of balance)")
        return
    if engine._emergency.is_set() or "emergency" in engine.halts:
        return
    own = [p for p in engine.positions if p.magic == s.order_magic]
    parents = {p.ticket: p for p in own if not is_hedge(p)}
    hedges = [p for p in own if is_hedge(p)]
    by_parent = {parent_of(h): h for h in hedges}

    # ---- orphan hedges (their trade is gone): close, a hedge is never meant to stand alone
    for h in hedges:
        if parent_of(h) not in parents:
            r = engine.broker.close_position(h.ticket)
            engine.db.audit(h.symbol, s.timeframe, "", h.side, "HEDGE", r.ok, f"Closed orphan hedge #{h.ticket}: its trade #{parent_of(h)} is no longer open" + ("" if r.ok else f" FAILED {r.message}"), {"ticket": h.ticket})

    # ---- trailing stop on every live hedge
    for h in hedges:
        sp, tk = engine.specs.get(h.symbol), engine.broker.tick(h.symbol)
        if not sp or not tk or parent_of(h) not in parents:
            continue
        new = trail_sl(h, tk, sp, s.hedge_trail_pips)
        if new is not None:
            r = engine.broker.modify_sltp(h.ticket, new, h.tp)
            engine.db.audit(h.symbol, s.timeframe, "", h.side, "HEDGE", r.ok, f"Hedge #{h.ticket} trailing stop {h.sl} -> {new}" + ("" if r.ok else f" FAILED {r.message}"), {"ticket": h.ticket})

    # ---- basket exit
    baskets = [(parents[k], h) for k, h in by_parent.items() if k in parents]
    if baskets:
        comm = commissions(engine, [x for pair in baskets for x in pair])
        for par, h in baskets:
            net = sum(x.profit + x.swap + comm.get(x.ticket, 0.0) for x in (par, h))
            if net >= s.hedge_basket_target_money:
                ra, rb = engine.broker.close_position(par.ticket), engine.broker.close_position(h.ticket)
                engine.db.audit(par.symbol, s.timeframe, "", par.side, "HEDGE", ra.ok and rb.ok,
                                f"Basket exit: net {net:.2f} >= {s.hedge_basket_target_money:g}; closed #{par.ticket} ({'ok' if ra.ok else ra.message}) and hedge #{h.ticket} ({'ok' if rb.ok else rb.message})",
                                {"ticket": par.ticket, "hedge": h.ticket, "net": net})
                engine.log("INFO", f"Hedge basket closed on {par.symbol}: net {net:.2f}")

    # ---- open a hedge where the trigger is reached
    done = set(engine.db.kv_get("hedged_parents", []) or [])
    for tk_id, par in parents.items():
        if tk_id in done or tk_id in by_parent or engine.broker is None:
            continue
        sp, tk = engine.specs.get(par.symbol), engine.broker.tick(par.symbol)
        c = engine.cache.get(par.symbol)
        if not sp or not tk:
            continue
        trig = trigger_distance(s, sp, c["atr"] if c else None)
        if trig is None or floating_loss_distance(par, tk) < trig:
            continue
        reason = _open_hedge(engine, acct, par, sp, tk, done)
        if reason:
            now = time.time()
            if now - engine._hedge_last_log.get(tk_id, 0) > 120:      # do not spam the log every cycle
                engine._hedge_last_log[tk_id] = now
                engine.log("WARN", f"Hedge for #{tk_id} {par.symbol} not opened: {reason}")


def _open_hedge(engine, acct, par, sp, tk, done) -> str:
    """Returns '' when a hedge was sent, otherwise the reason it was not."""
    s = engine.s
    allp = engine.positions
    if len(allp) >= s.max_open_positions:
        return f"total open trades limit reached ({len(allp)}/{s.max_open_positions})"
    n_h = sum(1 for p in allp if p.magic == s.order_magic and is_hedge(p))
    if n_h >= s.max_hedge_positions:
        return f"hedge limit reached ({n_h}/{s.max_hedge_positions})"
    if is_hedge(par):
        return "never hedge a hedge"
    if acct.margin_mode != "HEDGING":
        return f"account is in {acct.margin_mode} mode; an opposite order would close the trade instead of hedging it"
    if sp.trade_mode not in ("FULL",):
        return f"symbol trade mode is {sp.trade_mode}"
    spread_pts = (tk.ask - tk.bid) / sp.point
    if spread_pts > s.hedge_max_spread_points:
        return f"spread {spread_pts:.0f} points is above the {s.hedge_max_spread_points:g}-point limit"
    if not (par.sl or par.tp):
        return "the trade has no stop/target to mirror"
    if engine.mode == "OFF" and acct.mode not in ("DEMO", "SIM"):
        return "REAL account and Auto Trade is OFF"
    side = "SELL" if par.side == "BUY" else "BUY"
    vol = hedge_volume(s, sp, par.volume)
    if vol <= 0:
        return f"hedge size below the broker minimum volume ({sp.volume_min})"
    entry = tk.bid if side == "SELL" else tk.ask
    sl_raw = par.tp if par.tp else (entry + (1 if side == "SELL" else -1) * 3 * abs(entry - par.sl))
    tp_raw = par.sl if par.sl else 0.0
    sl, tp, g = risk.validate_stops(sp, side, tk, sl_raw, tp_raw)
    if not g.passed:
        return "stops invalid for the broker: " + g.detail
    mg = risk.margin_gate(s, acct, engine.broker.calc_margin(side, par.symbol, vol, entry))
    if not mg.passed:
        return "margin: " + mg.detail
    req = OrderRequest(par.symbol, side, vol, entry, sl, tp, s.max_slippage_points, s.order_magic, f"{PREFIX}{par.ticket}")
    chk = engine.broker.check_order(req)
    if not chk.ok:
        return f"broker check failed: {chk.retcode} {chk.message}"
    with engine.exec_lock:
        fin = engine._final_recheck(manual=True)
        if not fin.passed:
            return fin.detail
        t_send = engine.now_utc()
        try:
            res = engine.broker.send_market(req)
        except ResultUnknown as e:
            res = engine._reconcile(req, t_send, str(e))
        if res.status == "PLACED":
            res = engine._reconcile(req, t_send, "hedge order returned PLACED without confirmed execution")
        sent = res.ok and res.status in ("FILLED", "PARTIAL")
        if sent:
            try:
                engine.positions = engine.broker.positions()          # later checks in this same cycle must see the new hedge
            except Exception:
                pass
            done.add(par.ticket)
            engine.db.kv_set("hedged_parents", sorted(done)[-500:])       # never hedge the same trade twice, even after restart
        engine.db.audit(par.symbol, s.timeframe, "", side, "HEDGE", sent,
                        f"Hedge {side} {vol} on trade #{par.ticket} ({par.side} {par.volume}) at {res.price}: {res.status}" + ("" if sent else f" {res.message}"),
                        {"parent": par.ticket, "ratio": s.hedge_ratio, "sl": sl, "tp": tp, "spread_points": round(spread_pts, 1)})
    engine.log("INFO" if sent else "WARN", f"Hedge {side} {vol} {par.symbol} for #{par.ticket}: {res.status}")
    return "" if sent else f"order not confirmed: {res.status} {res.message}"
