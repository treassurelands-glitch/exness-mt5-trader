"""Performance analytics computed ONLY from the account's real closed deals - nothing is estimated or invented."""
from __future__ import annotations

import numpy as np

from .broker.base import Deal


def trades_from_deals(deals: list[Deal], magic: int | None, risk_by_pos: dict[int, float]) -> list[dict]:
    by = {}
    for d in sorted(deals, key=lambda x: x.time):
        if magic is not None and d.magic != magic:
            continue
        by.setdefault(d.position_id, []).append(d)
    out = []
    for pid, ds in by.items():
        outs = [d for d in ds if d.entry in ("OUT", "INOUT", "OUT_BY")]
        ins = [d for d in ds if d.entry == "IN"]
        if not outs:
            continue
        pnl = sum(d.profit + d.swap + d.commission for d in ds)
        side = ins[0].side if ins else ("SELL" if outs[0].side == "BUY" else "BUY")
        risk = risk_by_pos.get(pid)
        out.append(dict(position=pid, symbol=outs[-1].symbol, side=side, volume=outs[-1].volume,
                        open_time=ins[0].time if ins else None, close_time=outs[-1].time,
                        open_price=ins[0].price if ins else None, close_price=outs[-1].price, pnl=round(pnl, 2),
                        R=round(pnl / risk, 2) if risk else None, comment=outs[-1].comment))
    return sorted(out, key=lambda t: t["close_time"])


def summarize(trades: list[dict]) -> dict:
    n = len(trades)
    if n == 0:
        return {"n_trades": 0, "note": "No closed trades recorded yet. Nothing is shown rather than estimated."}
    pnl = np.array([t["pnl"] for t in trades])
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    cum = np.cumsum(pnl)
    peak = np.maximum.accumulate(np.r_[0, cum])[1:]
    dd = float((peak - cum).max()) if n else 0.0
    rs = [t["R"] for t in trades if t["R"] is not None]
    sym, side = {}, {}
    for t in trades:
        for d, k in ((sym, t["symbol"]), (side, t["side"])):
            e = d.setdefault(k, {"n": 0, "pnl": 0.0, "wins": 0})
            e["n"] += 1; e["pnl"] = round(e["pnl"] + t["pnl"], 2); e["wins"] += t["pnl"] > 0
    gl = -losses.sum()
    return dict(n_trades=n, net_pnl=round(float(pnl.sum()), 2), win_rate=round(len(wins) / n * 100, 1),
                profit_factor=round(float(wins.sum() / gl), 2) if gl > 0 else None,
                avg_win=round(float(wins.mean()), 2) if len(wins) else 0.0, avg_loss=round(float(losses.mean()), 2) if len(losses) else 0.0,
                expectancy=round(float(pnl.mean()), 2), max_drawdown_money=round(dd, 2),
                avg_R=round(float(np.mean(rs)), 2) if rs else None, trades_with_R=len(rs),
                equity_curve=[round(float(x), 2) for x in cum], by_symbol=sym, by_side=side,
                note="Computed from closed deals only. Small samples are statistically unreliable; past results do not predict future results.")
