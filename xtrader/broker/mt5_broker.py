"""MT5 bridge: talks to the locally installed Exness MetaTrader 5 terminal through the official `MetaTrader5`
Python package (shared-memory/IPC with the local terminal - no network service is exposed).

All terminal calls are serialised behind one lock (the package is not thread-safe).
The package is Windows-only; it is bundled inside the installer, so users install no Python.
"""
from __future__ import annotations

import glob
import os
import threading
import time
from typing import Optional

import pandas as pd

from .base import (Account, Broker, BrokerError, Deal, Order, OrderRequest, OrderResult, Position, ResultUnknown, SymbolSpec, Tick)

TRADE_MODES = {0: "DISABLED", 1: "LONGONLY", 2: "SHORTONLY", 3: "CLOSEONLY", 4: "FULL"}
EXEC_MODES = {0: "REQUEST", 1: "INSTANT", 2: "MARKET", 3: "EXCHANGE"}
ACC_MODES = {0: "DEMO", 1: "CONTEST", 2: "REAL"}

RET_DONE, RET_PLACED, RET_PARTIAL = 10009, 10008, 10010
RET_INVALID_FILL, RET_NO_CHANGES = 10030, 10025
# Outcome genuinely unknown -> never retried blindly, always reconciled against the terminal:
#   10011 request processing error, 10012 request timeout, 10031 no connection with the trade server
RET_UNKNOWN = (10011, 10012, 10031)
RET_NAMES = {10004: "REQUOTE", 10006: "REJECT", 10007: "CANCEL", 10008: "PLACED", 10009: "DONE", 10010: "DONE_PARTIAL", 10011: "ERROR",
             10012: "TIMEOUT", 10013: "INVALID", 10014: "INVALID_VOLUME", 10015: "INVALID_PRICE", 10016: "INVALID_STOPS", 10017: "TRADE_DISABLED",
             10018: "MARKET_CLOSED", 10019: "NO_MONEY", 10020: "PRICE_CHANGED", 10021: "PRICE_OFF", 10022: "INVALID_EXPIRATION",
             10023: "ORDER_CHANGED", 10024: "TOO_MANY_REQUESTS", 10025: "NO_CHANGES", 10026: "SERVER_DISABLES_AT", 10027: "CLIENT_DISABLES_AT",
             10028: "LOCKED", 10029: "FROZEN", 10030: "INVALID_FILL", 10031: "CONNECTION", 10032: "ONLY_REAL", 10033: "LIMIT_ORDERS",
             10034: "LIMIT_VOLUME", 10035: "INVALID_ORDER", 10036: "POSITION_CLOSED"}


def ret_name(code: int) -> str:
    return RET_NAMES.get(code, str(code))


def find_terminals() -> list[str]:
    cands = []
    for root in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        cands += glob.glob(os.path.join(root, "MetaTrader 5*", "terminal64.exe"))
        cands += glob.glob(os.path.join(root, "*Exness*", "terminal64.exe"))
    return sorted(set(cands))


class MT5Broker(Broker):
    kind = "MT5"

    def __init__(self, module=None):
        self._lock = threading.RLock()
        self.mt5 = module
        self._connected = False
        self._added: set[str] = set()
        self._specs: dict[str, SymbolSpec] = {}
        self._last_error = ""
        self.poll_interval = 0.5      # seconds between confirmation polls (tests shorten this)
        self.poll_tries = 8
        self.sync_tries = 6           # attempts to read history from a symbol that was just added to Market Watch

    # ---------------------------------------------------------------- connection
    def _m(self):
        if self.mt5 is None:
            try:
                import MetaTrader5 as m  # type: ignore
            except ImportError as e:
                raise BrokerError("The MetaTrader5 Python package is unavailable (Windows only).") from e
            self.mt5 = m
        return self.mt5

    def connect(self, path="", login=0, password="", server=""):
        m = self._m()
        with self._lock:
            kw = {}
            paths = [path] if path else (find_terminals() or [""])
            ok = False
            for p in paths:
                kw = {"path": p} if p else {}
                if login:
                    kw.update(login=int(login), password=password, server=server)
                if m.initialize(**kw):
                    ok = True
                    break
            if not ok:
                self._connected = False
                self._last_error = str(m.last_error())
                raise BrokerError(f"Could not attach to MT5 terminal: {self._last_error}. Start the Exness MT5 terminal and log in first.")
            self._connected = True
            ti = m.terminal_info()
            ai = m.account_info()
            return {"connected": True, "terminal": getattr(ti, "name", ""), "path": getattr(ti, "path", ""),
                    "login": getattr(ai, "login", 0), "server": getattr(ai, "server", "")}

    def shutdown(self):
        with self._lock:
            try:
                self._m().shutdown()
            finally:
                self._connected = False

    def is_connected(self):
        with self._lock:
            if not self._connected:
                return False
            ti = self._m().terminal_info()
            return bool(ti and ti.connected)

    def terminal_status(self):
        with self._lock:
            m = self._m()
            ti = m.terminal_info()
            if not ti:
                return {"connected": False, "error": str(m.last_error())}
            return {"connected": bool(ti.connected), "trade_allowed": bool(ti.trade_allowed), "dlls_allowed": bool(ti.dlls_allowed),
                    "path": ti.path, "name": ti.name, "company": ti.company, "build": ti.build, "ping_ms": getattr(ti, "ping_last", 0) / 1000.0,
                    "version": str(m.version()) if hasattr(m, "version") else ""}

    # ---------------------------------------------------------------- market data
    def _spec_from(self, s) -> SymbolSpec:
        path = s.path or ""
        return SymbolSpec(name=s.name, path=path, category=path.split("\\")[0] if path else "", digits=s.digits, point=s.point,
                          tick_size=s.trade_tick_size or s.point, tick_value=s.trade_tick_value, tick_value_loss=s.trade_tick_value_loss or s.trade_tick_value,
                          contract_size=s.trade_contract_size, volume_min=s.volume_min, volume_max=s.volume_max, volume_step=s.volume_step,
                          stops_level=s.trade_stops_level, freeze_level=s.trade_freeze_level, currency_base=s.currency_base,
                          currency_profit=s.currency_profit, trade_mode=TRADE_MODES.get(s.trade_mode, "DISABLED"),
                          filling_flags=s.filling_mode, exec_mode=EXEC_MODES.get(getattr(s, "trade_exemode", 2), "MARKET"), spread_points=s.spread)

    def symbols(self):
        """EVERY symbol the connected terminal exposes (visible in Market Watch or not), with its real trade mode."""
        with self._lock:
            res = self._m().symbols_get() or []
            out = []
            for s in res:
                spec = self._spec_from(s)
                out.append(spec)
                self._specs[s.name] = spec
            return out

    def symbol_spec(self, symbol):
        with self._lock:
            s = self._m().symbol_info(symbol)
            if s is None or not hasattr(s, "trade_tick_size"):
                if symbol in self._specs:
                    return self._specs[symbol]
                raise BrokerError(f"Unknown symbol {symbol}")
            spec = self._spec_from(s)
            self._specs[symbol] = spec
            return spec

    def release_symbol(self, symbol):
        with self._lock:
            if symbol in self._added:
                self._m().symbol_select(symbol, False)     # refused by MT5 if it has positions/orders/charts - harmless
                self._added.discard(symbol)

    def _ensure(self, symbol: str):
        m = self._m()
        info = m.symbol_info(symbol)
        if info is None:
            raise BrokerError(f"Unknown symbol {symbol}")
        if not info.visible:
            if not m.symbol_select(symbol, True):
                raise BrokerError(f"Cannot select {symbol}")
            self._added.add(symbol)

    def release_symbols(self, keep: set):
        with self._lock:
            m = self._m()
            for s in list(self._added):
                if s not in keep:
                    m.symbol_select(s, False)
                    self._added.discard(s)

    def rates(self, symbol, tf_minutes, count):
        with self._lock:
            m = self._m()
            self._ensure(symbol)
            tf = {1: m.TIMEFRAME_M1, 5: m.TIMEFRAME_M5, 15: m.TIMEFRAME_M15, 30: m.TIMEFRAME_M30, 60: m.TIMEFRAME_H1,
                  240: m.TIMEFRAME_H4, 1440: m.TIMEFRAME_D1}[tf_minutes]
            arr = None
            for _ in range(self.sync_tries if symbol in self._added else 1):     # freshly selected symbols need a moment to sync
                arr = m.copy_rates_from_pos(symbol, tf, 0, int(count))
                if arr is not None and len(arr) > 0:
                    break
                time.sleep(self.poll_interval)
            if arr is None or len(arr) == 0:
                raise BrokerError(f"No rates for {symbol}: {m.last_error()}")
            df = pd.DataFrame(arr)
            df["time"] = pd.to_datetime(df["time"], unit="s")
            return df.rename(columns={"tick_volume": "volume"})[["time", "open", "high", "low", "close", "volume"]]

    def tick(self, symbol) -> Optional[Tick]:
        with self._lock:
            t = self._m().symbol_info_tick(symbol)
            return Tick(t.bid, t.ask, float(t.time)) if t else None

    # ---------------------------------------------------------------- account
    def account(self):
        with self._lock:
            a = self._m().account_info()
            if a is None:
                raise BrokerError(f"account_info failed: {self._m().last_error()}")
            return Account(login=a.login, server=a.server, currency=a.currency, mode=ACC_MODES.get(a.trade_mode, "UNKNOWN"), balance=a.balance,
                           equity=a.equity, margin=a.margin, free_margin=a.margin_free, margin_level=a.margin_level, leverage=a.leverage,
                           trade_allowed=bool(a.trade_allowed), expert_allowed=bool(a.trade_expert), name=a.name, company=a.company,
                           margin_mode={0: "NETTING", 1: "EXCHANGE", 2: "HEDGING"}.get(getattr(a, "margin_mode", 2), "HEDGING"))

    def positions(self):
        with self._lock:
            res = self._m().positions_get()
            if res is None:
                raise BrokerError(f"positions_get failed: {self._m().last_error()}")
            return [Position(p.ticket, p.symbol, "BUY" if p.type == 0 else "SELL", p.volume, p.price_open, p.sl, p.tp, p.price_current,
                             p.profit, p.swap, float(p.time), p.magic, p.comment) for p in res]

    def orders(self):
        with self._lock:
            res = self._m().orders_get() or []
            return [Order(o.ticket, o.symbol, str(o.type), o.volume_current, o.price_open, o.sl, o.tp, float(o.time_setup), o.magic, o.comment) for o in res]

    def deals(self, since_ts):
        import datetime as dt
        with self._lock:
            res = self._m().history_deals_get(dt.datetime.utcfromtimestamp(since_ts), dt.datetime.utcnow() + dt.timedelta(days=2)) or []
            ent = {0: "IN", 1: "OUT", 2: "INOUT", 3: "OUT_BY"}
            out = []
            for d in res:
                if d.type not in (0, 1):      # skip balance/credit/etc operations
                    continue
                out.append(Deal(d.ticket, d.position_id, d.symbol, "BUY" if d.type == 0 else "SELL", ent.get(d.entry, "OTHER"), d.volume, d.price,
                                d.profit, d.swap, d.commission, float(d.time), d.magic, d.comment))
            return out

    def calc_margin(self, side, symbol, volume, price):
        with self._lock:
            m = self._m()
            return m.order_calc_margin(m.ORDER_TYPE_BUY if side == "BUY" else m.ORDER_TYPE_SELL, symbol, volume, price)


    # ---------------------------------------------------------------- filling policy
    def _filling_candidates(self, spec: SymbolSpec, closing: bool = False) -> list[tuple[str, int]]:
        """Filling policies this symbol permits, best first.

        SYMBOL_FILLING_MODE flags: bit0 = FOK allowed, bit1 = IOC allowed. RETURN is not permitted for market-execution
        symbols (Exness forex/metals/indices/crypto are market execution), so it is only offered for other modes.
        Entries prefer FOK (all-or-nothing: no partial fills to size around); closes prefer IOC (get out as much as possible)."""
        m = self._m()
        fok, ioc, ret = (m.ORDER_FILLING_FOK, "FOK"), (m.ORDER_FILLING_IOC, "IOC"), (m.ORDER_FILLING_RETURN, "RETURN")
        supported = []
        if spec.filling_flags & 1:
            supported.append(fok)
        if spec.filling_flags & 2:
            supported.append(ioc)
        if spec.exec_mode != "MARKET":
            supported.append(ret)
        order = [ioc, fok, ret] if closing else [fok, ioc, ret]
        cands = [c for c in order if c in supported]
        # nothing advertised -> let the (side-effect-free) order_check arbitrate between all three
        return [(c[1], c[0]) for c in (cands or order)]

    def _spec_for(self, symbol: str) -> SymbolSpec:
        return self._specs.get(symbol) or self.symbol_spec(symbol)

    def _deal_request(self, req: OrderRequest, filling_const: int) -> dict:
        m = self._m()
        return {"action": m.TRADE_ACTION_DEAL, "symbol": req.symbol, "volume": req.volume,
                "type": m.ORDER_TYPE_BUY if req.side == "BUY" else m.ORDER_TYPE_SELL, "price": req.price, "sl": req.sl, "tp": req.tp,
                "deviation": req.deviation, "magic": req.magic, "comment": req.comment[:31], "type_time": m.ORDER_TIME_GTC,
                "type_filling": filling_const}

    def _preflight(self, request: dict, cands: list[tuple[str, int]]):
        """order_check (no side effects) each candidate policy until one is accepted. Returns (name, result, last_result)."""
        m = self._m()
        last = None
        for name, const in cands:
            request = {**request, "type_filling": const}
            r = m.order_check(request)
            last = r
            if r is None:
                return None, None, f"order_check failed: {m.last_error()}"
            if r.retcode in (0, RET_DONE):
                return name, request, ""
            if r.retcode != RET_INVALID_FILL:
                return None, None, f"{r.retcode} {ret_name(r.retcode)}: {r.comment} (filling {name})"
        return None, None, f"no supported filling policy (tried {', '.join(n for n, _ in cands)}): {getattr(last, 'comment', '')}"

    def check_order(self, req):
        with self._lock:
            spec = self._spec_for(req.symbol)
            name, request, err = self._preflight(self._deal_request(req, 0), self._filling_candidates(spec))
            if name is None:
                return OrderResult(False, -1, err, status="REJECTED", requested_volume=req.volume)
            req.filling = name
            return OrderResult(True, 0, f"OK (filling {name})", status="CHECKED", requested_volume=req.volume, filling=name)

    # ---------------------------------------------------------------- entries
    def _positions_for(self, symbol: str):
        return list(self._m().positions_get(symbol=symbol) or [])

    def _find_new_position(self, req: OrderRequest, before: set):
        m = self._m()
        want = 0 if req.side == "BUY" else 1
        for _ in range(self.poll_tries):
            found = [p for p in self._positions_for(req.symbol) if p.ticket not in before and p.magic == req.magic and p.type == want]
            if found:
                return found[0]
            time.sleep(self.poll_interval)
        return None

    def _executed(self, req: OrderRequest, pos, retcode: int, filling: str, via: str) -> OrderResult:
        """Actual executed volume/price from the DEALS of the new position (falls back to the position itself)."""
        m = self._m()
        vol, notional = 0.0, 0.0
        try:
            for d in (m.history_deals_get(position=pos.ticket) or []):
                if d.entry == 0 and d.type in (0, 1):               # DEAL_ENTRY_IN
                    vol += d.volume
                    notional += d.volume * d.price
        except Exception:
            pass
        if vol <= 0:
            vol, notional = pos.volume, pos.volume * pos.price_open
        price = notional / vol if vol else pos.price_open
        self._cancel_remainder(req)
        full = vol + 1e-9 >= req.volume
        status = "FILLED" if full else "PARTIAL"
        return OrderResult(True, retcode, f"{status} {vol:g}/{req.volume:g} @ {price} ({via})", ticket=pos.ticket, price=price, volume=vol,
                           status=status, requested_volume=req.volume, filling=filling, retcode_name=ret_name(retcode))

    def _cancel_remainder(self, req: OrderRequest):
        """A partially filled order may leave a resting remainder; cancel it so volume cannot grow after we recorded the fill."""
        m = self._m()
        try:
            for o in (m.orders_get(symbol=req.symbol) or []):
                if o.magic == req.magic:
                    m.order_send({"action": m.TRADE_ACTION_REMOVE, "order": o.ticket})
        except Exception:
            pass

    def send_market(self, req):
        with self._lock:
            m = self._m()
            if not req.filling:
                c = self.check_order(req)
                if not c.ok:
                    return c
            spec = self._spec_for(req.symbol)
            cands = [c for c in self._filling_candidates(spec) if c[0] == req.filling] or self._filling_candidates(spec)[:1]
            request = self._deal_request(req, cands[0][1])
            before = {p.ticket for p in self._positions_for(req.symbol)}
            r = m.order_send(request)                      # ---- the ONE and only send; never repeated automatically
            if r is None:
                return self._reconcile_unknown(req, before, f"order_send returned None: {m.last_error()}")
            code = r.retcode
            name = ret_name(code)
            if code in RET_UNKNOWN:
                return self._reconcile_unknown(req, before, f"{code} {name}: {r.comment}")
            if code in (RET_DONE, RET_PARTIAL):
                pos = self._find_new_position(req, before)
                if pos is None:
                    return self._reconcile_unknown(req, before, f"{name} reported but no position visible")
                return self._executed(req, pos, code, req.filling, "confirmed via deals/positions")
            if code == RET_PLACED:
                return self._resolve_placed(req, r, before)
            return OrderResult(False, code, f"{name}: {r.comment}", status="REJECTED", requested_volume=req.volume, filling=req.filling, retcode_name=name)

    def _resolve_placed(self, req: OrderRequest, r, before: set) -> OrderResult:
        """PLACED means 'request accepted', NOT 'filled'. Resolve it against positions/orders; never report a fill unless one exists."""
        m = self._m()
        order_ticket = getattr(r, "order", 0)
        pos = self._find_new_position(req, before)
        if pos is not None:
            return self._executed(req, pos, RET_PLACED, req.filling, "PLACED then confirmed")
        still_pending = bool(order_ticket and m.orders_get(ticket=order_ticket))
        if still_pending:
            m.order_send({"action": m.TRADE_ACTION_REMOVE, "order": order_ticket})
            time.sleep(self.poll_interval)
            pos = self._find_new_position(req, before)          # it may have filled while we cancelled
            if pos is not None:
                return self._executed(req, pos, RET_PLACED, req.filling, "filled during cancel")
            if m.orders_get(ticket=order_ticket):
                raise ResultUnknown("order PLACED, still pending, cancel not confirmed")
            return OrderResult(False, RET_PLACED, "PLACED but never executed; order cancelled", status="CANCELLED", requested_volume=req.volume,
                               filling=req.filling, retcode_name="PLACED")
        # no position, no pending order: ask history what became of it
        try:
            h = m.history_orders_get(ticket=order_ticket) if order_ticket else None
            if h and h[0].state in (2, 5, 6):                  # CANCELED, REJECTED, EXPIRED
                return OrderResult(False, RET_PLACED, f"PLACED then ended without execution (state {h[0].state})", status="CANCELLED",
                                   requested_volume=req.volume, filling=req.filling, retcode_name="PLACED")
        except Exception:
            pass
        raise ResultUnknown("order PLACED but its outcome cannot be determined")

    def _reconcile_unknown(self, req: OrderRequest, before: set, why: str) -> OrderResult:
        """Outcome unknown: look for the position the order would have created. Found -> confirmed. Not found -> ResultUnknown (engine halts)."""
        pos = self._find_new_position(req, before)
        if pos is not None:
            return self._executed(req, pos, RET_DONE, req.filling, f"reconciled after: {why}")
        raise ResultUnknown(why)

    # ---------------------------------------------------------------- management (each action confirmed against the terminal)
    def _poll(self, predicate):
        for _ in range(self.poll_tries):
            v = predicate()
            if v:
                return v
            time.sleep(self.poll_interval)
        return predicate()

    def modify_sltp(self, ticket, sl, tp):
        with self._lock:
            m = self._m()
            p = m.positions_get(ticket=ticket)
            if not p:
                return OrderResult(False, 10013, "Position not found", status="REJECTED")
            spec = self._spec_for(p[0].symbol)
            tol = spec.point * 0.5

            def confirmed():
                q = m.positions_get(ticket=ticket)
                return bool(q) and abs(q[0].sl - sl) <= tol and abs(q[0].tp - tp) <= tol

            r = m.order_send({"action": m.TRADE_ACTION_SLTP, "position": ticket, "symbol": p[0].symbol, "sl": sl, "tp": tp, "magic": p[0].magic})
            if r is None or r.retcode in RET_UNKNOWN:
                ok = self._poll(confirmed)          # unknown outcome: the position's own SL/TP is the truth
                return OrderResult(bool(ok), -2 if not ok else RET_DONE, "reconciled" if ok else "modification NOT confirmed by terminal", ticket=ticket,
                                   status="FILLED" if ok else "REJECTED")
            if r.retcode in (RET_DONE, RET_NO_CHANGES):
                ok = self._poll(confirmed)
                return OrderResult(bool(ok), r.retcode, r.comment if ok else "terminal reported DONE but SL/TP not visible on the position",
                                   ticket=ticket, status="FILLED" if ok else "REJECTED", retcode_name=ret_name(r.retcode))
            return OrderResult(False, r.retcode, f"{ret_name(r.retcode)}: {r.comment}", ticket=ticket, status="REJECTED", retcode_name=ret_name(r.retcode))

    def close_position(self, ticket):
        with self._lock:
            m = self._m()
            p = m.positions_get(ticket=ticket)
            if not p:
                return OrderResult(False, 10013, "Position not found (already closed?)", ticket=ticket, status="REJECTED")
            p = p[0]
            spec = self._spec_for(p.symbol)
            t = m.symbol_info_tick(p.symbol)
            buy = p.type == 0
            base = {"action": m.TRADE_ACTION_DEAL, "position": ticket, "symbol": p.symbol, "volume": p.volume,
                    "type": m.ORDER_TYPE_SELL if buy else m.ORDER_TYPE_BUY, "price": t.bid if buy else t.ask, "deviation": 50,
                    "magic": p.magic, "comment": "XT close", "type_time": m.ORDER_TIME_GTC}
            name, request, err = self._preflight(base, self._filling_candidates(spec, closing=True))
            if name is None:
                return OrderResult(False, -1, "close preflight failed: " + err, ticket=ticket, status="REJECTED")
            vol0 = p.volume
            r = m.order_send(request)
            code = getattr(r, "retcode", None)
            if r is not None and code not in RET_UNKNOWN and code not in (RET_DONE, RET_PARTIAL, RET_PLACED):
                return OrderResult(False, code, f"{ret_name(code)}: {r.comment}", ticket=ticket, status="REJECTED", filling=name, retcode_name=ret_name(code))

            def gone():
                q = m.positions_get(ticket=ticket)
                return (not q) or q[0].volume < vol0 - 1e-9

            if self._poll(gone):
                q = m.positions_get(ticket=ticket)
                left = q[0].volume if q else 0.0
                return OrderResult(True, code or RET_DONE, "closed" if not q else f"PARTIAL close, {left:g} still open", ticket=ticket,
                                   volume=vol0 - left, status="FILLED" if not q else "PARTIAL", filling=name, retcode_name=ret_name(code or RET_DONE))
            return OrderResult(False, code or -2, "close NOT confirmed: position is still open", ticket=ticket, status="REJECTED", filling=name)

    def cancel_order(self, ticket):
        with self._lock:
            m = self._m()
            if not m.orders_get(ticket=ticket):
                return OrderResult(False, 10013, "Order not found", ticket=ticket, status="REJECTED")
            r = m.order_send({"action": m.TRADE_ACTION_REMOVE, "order": ticket})
            ok = self._poll(lambda: not m.orders_get(ticket=ticket))
            return OrderResult(bool(ok), getattr(r, "retcode", -2), "cancelled" if ok else "cancel NOT confirmed", ticket=ticket,
                               status="CANCELLED" if ok else "REJECTED")
