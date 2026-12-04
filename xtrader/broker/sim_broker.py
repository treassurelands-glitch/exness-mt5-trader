"""Offline SIMULATOR broker: synthetic random-walk prices + paper fills.

This is NOT market data and NOT a demo account. It exists for development, tests and trying the UI without a terminal.
Its account mode is "SIM" and the engine refuses to arm REAL execution on it.
"""
from __future__ import annotations

import threading
import time
from typing import Optional

import numpy as np
import pandas as pd

from .base import (Account, Broker, BrokerError, Deal, Order, OrderRequest, OrderResult, Position, SymbolSpec, Tick)
from ..config import TF_MINUTES

_SYMS = [
    ("SIM_EURUSD", "Forex\\Majors", 1.0850, 5, "EUR", "USD", 100000, 0.0006, 0.00001),
    ("SIM_GBPUSD", "Forex\\Majors", 1.2700, 5, "GBP", "USD", 100000, 0.0007, 0.00001),
    ("SIM_USDJPY", "Forex\\Majors", 150.00, 3, "USD", "JPY", 100000, 0.07, 0.001),
    ("SIM_XAUUSD", "Metals", 2350.0, 2, "XAU", "USD", 100, 1.6, 0.01),
    ("SIM_US500", "Indices", 5200.0, 1, "US500", "USD", 1, 3.0, 0.1),
    ("SIM_BTCUSD", "Crypto", 65000.0, 2, "BTC", "USD", 1, 35.0, 0.01),
]


class SimBroker(Broker):
    kind = "SIM"

    def __init__(self, seed: int = 42, balance: float = 10000.0, history_days: int = 40):
        self._lock = threading.RLock()
        self.rng = np.random.default_rng(seed)
        self._connected = False
        self.balance0 = balance
        self.balance = balance
        self._ticket = 1000
        self._pos: dict[int, Position] = {}
        self._deals: list[Deal] = []
        self.specs: dict[str, SymbolSpec] = {}
        self.m1: dict[str, pd.DataFrame] = {}
        self.vol: dict[str, float] = {}
        self._last_wiggle: dict[str, float] = {}
        self.history_days = history_days
        self.fail_next_send = False       # test hook: simulate "result unknown"
        self.drop_connection = False      # test hook
        self.partial_fraction = None      # test hook: fill only this fraction of the requested volume (PARTIAL)
        self.force_status = None          # test hook: return an unresolved status (e.g. "PLACED") without executing
        self.fail_close = set()           # test hook: tickets whose close request is refused
        self.fail_cancel = set()          # test hook: order tickets whose cancellation is refused
        self.send_gate = None             # test hook: threading.Event the send waits on (concurrency tests)
        self.check_gate = None            # test hook: threading.Event the preflight waits on
        self.check_hook = None            # test hook: callable run inside the preflight (to change state mid-execution)
        self.check_entered = threading.Event()
        self.send_entered = threading.Event()
        self.sent_count = 0               # number of orders that actually reached the "broker"
        self._orders: dict[int, Order] = {}
        self.fill_log: list[str] = []

    # --- connection
    def connect(self, path="", login=0, password="", server=""):
        with self._lock:
            now = pd.Timestamp.now('UTC').tz_localize(None).floor("min")
            n = self.history_days * 1440
            idx = pd.date_range(end=now, periods=n, freq="1min")
            for name, cat, px, dg, b, q, cs, spread, pt in _SYMS:
                if name in self.specs:
                    continue
                sigma = px * 0.00025
                ret = self.rng.normal(0, sigma, n)
                close = px + np.cumsum(ret) - np.cumsum(ret)[-1]
                close = np.maximum(close, px * 0.2)
                open_ = np.r_[close[0], close[:-1]]
                hi = np.maximum(open_, close) + np.abs(self.rng.normal(0, sigma / 2, n))
                lo = np.minimum(open_, close) - np.abs(self.rng.normal(0, sigma / 2, n))
                self.m1[name] = pd.DataFrame({"time": idx, "open": open_, "high": hi, "low": lo, "close": close,
                                              "volume": self.rng.integers(20, 300, n)})
                self.vol[name] = sigma
                tv = 1.0 if q == "USD" else 0.67
                self.specs[name] = SymbolSpec(name=name, path=f"{cat}\\{name}", category=cat.split("\\")[0], digits=dg, point=pt, tick_size=pt,
                                              tick_value=pt * cs * (1 if q == "USD" else 1 / 150), tick_value_loss=pt * cs * (1 if q == "USD" else 1 / 150),
                                              contract_size=cs, volume_min=0.01, volume_max=50, volume_step=0.01, stops_level=10,
                                              currency_base=b, currency_profit=q, spread_points=int(spread / pt))
            self._connected = True
        return {"connected": True, "simulator": True, "message": "Offline SIMULATOR connected (synthetic prices, not market data)"}

    def shutdown(self):
        self._connected = False

    def is_connected(self):
        return self._connected and not self.drop_connection

    def terminal_status(self):
        return {"connected": self.is_connected(), "trade_allowed": True, "dlls_allowed": False, "path": "(simulator)",
                "name": "Simulator", "company": "Built-in", "build": 0, "ping_ms": 0}

    # --- market data
    def _advance(self, name):
        m = self.m1[name]
        now = pd.Timestamp.now('UTC').tz_localize(None).floor("min")
        last = m["time"].iloc[-1]
        if now > last:
            k = int((now - last).total_seconds() // 60)
            for _ in range(min(k, 2000)):
                sig = self.vol[name]
                o = float(m["close"].iloc[-1])
                c = max(o + self.rng.normal(0, sig), o * 0.5)
                row = {"time": m["time"].iloc[-1] + pd.Timedelta(minutes=1), "open": o, "high": max(o, c) + abs(self.rng.normal(0, sig / 2)),
                       "low": min(o, c) - abs(self.rng.normal(0, sig / 2)), "close": c, "volume": int(self.rng.integers(20, 300))}
                m.loc[len(m)] = row
        elif time.time() - self._last_wiggle.get(name, 0) >= 1.0:
            # live-tick wiggle of the forming candle (at most once per second so price is stable within a call sequence)
            self._last_wiggle[name] = time.time()
            i = len(m) - 1
            c = float(m.at[i, "close"]) + self.rng.normal(0, self.vol[name] * 0.2)
            m.at[i, "close"] = c
            m.at[i, "high"] = max(m.at[i, "high"], c)
            m.at[i, "low"] = min(m.at[i, "low"], c)

    def symbols(self):
        return list(self.specs.values())

    def rates(self, symbol, tf_minutes, count):
        with self._lock:
            if symbol not in self.m1:
                raise BrokerError(f"unknown symbol {symbol}")
            self._advance(symbol)
            m = self.m1[symbol]
            if tf_minutes == 1:
                return m.tail(count).reset_index(drop=True)
            r = m.set_index("time").resample(f"{tf_minutes}min", label="left", closed="left").agg(
                {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna().reset_index()
            return r.tail(count).reset_index(drop=True)

    def tick(self, symbol) -> Optional[Tick]:
        with self._lock:
            if symbol not in self.m1:
                return None
            self._advance(symbol)
            sp = self.specs[symbol]
            mid = float(self.m1[symbol]["close"].iloc[-1])
            half = sp.spread_points * sp.point / 2
            return Tick(bid=round(mid - half, sp.digits), ask=round(mid + half, sp.digits), time=time.time())

    # --- account
    def _floating(self):
        tot = 0.0
        for p in self._pos.values():
            tk = self.tick(p.symbol)
            sp = self.specs[p.symbol]
            px = tk.bid if p.side == "BUY" else tk.ask
            p.price_current = px
            diff = (px - p.price_open) if p.side == "BUY" else (p.price_open - px)
            p.profit = round(diff / sp.tick_size * sp.tick_value * p.volume, 2)
            tot += p.profit
        return tot

    def _check_stops(self):
        for p in list(self._pos.values()):
            tk = self.tick(p.symbol)
            px = tk.bid if p.side == "BUY" else tk.ask
            hit = None
            if p.side == "BUY":
                hit = "sl" if p.sl and px <= p.sl else "tp" if p.tp and px >= p.tp else None
            else:
                hit = "sl" if p.sl and px >= p.sl else "tp" if p.tp and px <= p.tp else None
            if hit:
                self._close(p, p.sl if hit == "sl" else p.tp, f"[{hit}]")

    def _close(self, p: Position, price: float, comment=""):
        sp = self.specs[p.symbol]
        diff = (price - p.price_open) if p.side == "BUY" else (p.price_open - price)
        profit = round(diff / sp.tick_size * sp.tick_value * p.volume, 2)
        self.balance += profit
        self._ticket += 1
        self._deals.append(Deal(self._ticket, p.ticket, p.symbol, "SELL" if p.side == "BUY" else "BUY", "OUT", p.volume, price, profit, 0.0, 0.0, time.time(), p.magic, comment))
        self._pos.pop(p.ticket, None)

    def account(self):
        with self._lock:
            self._check_stops()
            fl = self._floating()
            margin = sum(self.specs[p.symbol].contract_size * p.volume * p.price_open / 100 for p in self._pos.values())
            eq = self.balance + fl
            return Account(login=9999999, server="Simulator", currency="USD", mode="SIM", balance=round(self.balance, 2), equity=round(eq, 2),
                           margin=round(margin, 2), free_margin=round(eq - margin, 2), margin_level=round(eq / margin * 100, 1) if margin else 0.0,
                           leverage=100, trade_allowed=True, expert_allowed=True, name="Simulator")

    def positions(self):
        with self._lock:
            self._check_stops()
            self._floating()
            return list(self._pos.values())

    def deals(self, since_ts):
        with self._lock:
            return [d for d in self._deals if d.time >= since_ts]

    def calc_margin(self, side, symbol, volume, price):
        sp = self.specs.get(symbol)
        return None if not sp else round(sp.contract_size * volume * price / 100, 2)

    def check_order(self, req):
        self.check_entered.set()
        if self.check_hook is not None:
            self.check_hook()
        if self.check_gate is not None:
            self.check_gate.wait(10)
        sp = self.specs.get(req.symbol)
        if not sp or req.volume < sp.volume_min or req.volume > sp.volume_max:
            return OrderResult(False, 10014, "Invalid volume", status="REJECTED", requested_volume=req.volume)
        req.filling = "IOC"
        return OrderResult(True, 0, "OK (filling IOC)", status="CHECKED", requested_volume=req.volume, filling="IOC")

    def send_market(self, req: OrderRequest):
        from .base import ResultUnknown
        self.send_entered.set()
        if self.send_gate is not None:
            self.send_gate.wait(10)
        with self._lock:
            if self.force_status:
                return OrderResult(False, 10008, "request accepted, execution unconfirmed", status=self.force_status, requested_volume=req.volume)
            if self.fail_next_send:
                self.fail_next_send = False
                # simulate: the order WAS filled but the reply was lost
                self._fill(req)
                raise ResultUnknown("timeout waiting for broker reply")
            return self._fill(req)

    def _fill(self, req):
        tk = self.tick(req.symbol)
        if tk is None:
            return OrderResult(False, 10021, "No quotes", status="REJECTED", requested_volume=req.volume)
        sp = self.specs[req.symbol]
        px = tk.ask if req.side == "BUY" else tk.bid
        if abs(px - req.price) > req.deviation * sp.point:
            return OrderResult(False, 10020, "Requote / price moved beyond deviation", status="REJECTED", requested_volume=req.volume)
        vol = req.volume
        if self.partial_fraction:
            from ..risk import volume_grid_floor
            vol = volume_grid_floor(req.volume * self.partial_fraction, sp.volume_min, sp.volume_max, sp.volume_step) or sp.volume_min
        self._ticket += 1
        self.sent_count += 1
        self._pos[self._ticket] = Position(self._ticket, req.symbol, req.side, vol, px, req.sl, req.tp, px, 0.0, 0.0, time.time(), req.magic, req.comment)
        self.fill_log.append(f"{req.side} {vol}/{req.volume} {req.symbol} @ {px}")
        full = vol >= req.volume - 1e-12
        return OrderResult(True, 10009 if full else 10010, "Done" if full else "Partial", ticket=self._ticket, price=px, volume=vol,
                           status="FILLED" if full else "PARTIAL", requested_volume=req.volume, filling="IOC")

    def modify_sltp(self, ticket, sl, tp):
        with self._lock:
            p = self._pos.get(ticket)
            if not p:
                return OrderResult(False, 10013, "No such position", status="REJECTED")
            p.sl, p.tp = sl, tp
            return OrderResult(True, 10009, "Done", ticket=ticket)

    def close_position(self, ticket):
        with self._lock:
            p = self._pos.get(ticket)
            if not p:
                return OrderResult(False, 10013, "No such position", ticket=ticket, status="REJECTED")
            if ticket in self.fail_close:
                return OrderResult(False, 10006, "close refused (test hook)", ticket=ticket, status="REJECTED")
            tk = self.tick(p.symbol)
            self._close(p, tk.bid if p.side == "BUY" else tk.ask, "[manual]")
            return OrderResult(True, 10009, "closed", ticket=ticket, status="FILLED")

    def add_pending(self, symbol, magic, vol=0.01, price=1.0):
        self._ticket += 1
        self._orders[self._ticket] = Order(self._ticket, symbol, "BUY_LIMIT", vol, price, 0.0, 0.0, time.time(), magic, "pending")
        return self._ticket

    def orders(self):
        return list(self._orders.values())

    def cancel_order(self, ticket):
        with self._lock:
            if ticket not in self._orders:
                return OrderResult(False, 10013, "No such order", ticket=ticket, status="REJECTED")
            if ticket in self.fail_cancel:
                return OrderResult(False, 10006, "cancel refused (test hook)", ticket=ticket, status="REJECTED")
            self._orders.pop(ticket)
            return OrderResult(True, 10009, "cancelled", ticket=ticket, status="CANCELLED")

    def symbol_spec(self, symbol):
        if symbol not in self.specs:
            raise BrokerError(f"unknown symbol {symbol}")
        return self.specs[symbol]
