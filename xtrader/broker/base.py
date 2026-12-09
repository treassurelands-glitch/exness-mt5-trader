"""Broker abstraction. The engine only talks to this interface (MT5 bridge or offline simulator)."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Optional

import pandas as pd


class BrokerError(Exception):
    pass


class ResultUnknown(BrokerError):
    """Order outcome could not be determined (timeout/None). Caller must reconcile, never blindly retry."""


@dataclass
class SymbolSpec:
    name: str
    path: str = ""
    category: str = ""
    digits: int = 5
    point: float = 0.00001
    tick_size: float = 0.00001
    tick_value: float = 1.0
    tick_value_loss: float = 1.0
    contract_size: float = 100000.0
    volume_min: float = 0.01
    volume_max: float = 100.0
    volume_step: float = 0.01
    stops_level: int = 0
    freeze_level: int = 0
    currency_base: str = ""
    currency_profit: str = ""
    trade_mode: str = "FULL"      # FULL / LONGONLY / SHORTONLY / CLOSEONLY / DISABLED
    filling_flags: int = 0
    exec_mode: str = "MARKET"      # REQUEST / INSTANT / MARKET / EXCHANGE (SYMBOL_TRADE_EXEMODE)
    spread_points: int = 0

    def to_dict(self):
        return asdict(self)


@dataclass
class Tick:
    bid: float
    ask: float
    time: float          # server epoch seconds (Exness: UTC)


@dataclass
class Account:
    login: int
    server: str
    currency: str
    mode: str            # DEMO / REAL / CONTEST / SIM
    balance: float
    equity: float
    margin: float
    free_margin: float
    margin_level: float
    leverage: int
    trade_allowed: bool       # account allows trading
    expert_allowed: bool      # account allows automated trading
    name: str = ""
    company: str = ""
    margin_mode: str = "HEDGING"      # NETTING / EXCHANGE / HEDGING

    def to_dict(self):
        return asdict(self)


@dataclass
class Position:
    ticket: int
    symbol: str
    side: str            # BUY / SELL
    volume: float
    price_open: float
    sl: float
    tp: float
    price_current: float
    profit: float
    swap: float
    time: float
    magic: int
    comment: str = ""

    def to_dict(self):
        return asdict(self)


@dataclass
class Order:
    ticket: int
    symbol: str
    type: str
    volume: float
    price: float
    sl: float
    tp: float
    time: float
    magic: int
    comment: str = ""

    def to_dict(self):
        return asdict(self)


@dataclass
class Deal:
    ticket: int
    position_id: int
    symbol: str
    side: str
    entry: str           # IN / OUT / INOUT / OTHER
    volume: float
    price: float
    profit: float
    swap: float
    commission: float
    time: float
    magic: int
    comment: str = ""

    def to_dict(self):
        return asdict(self)


@dataclass
class OrderRequest:
    symbol: str
    side: str
    volume: float
    price: float
    sl: float
    tp: float
    deviation: int
    magic: int
    comment: str
    filling: str = ""          # chosen filling policy (FOK/IOC/RETURN); set by check_order() after preflight


@dataclass
class OrderResult:
    """Outcome of a trading request.

    status:  FILLED    execution confirmed, full requested volume
             PARTIAL   execution confirmed, less than the requested volume (see `volume`)
             PLACED    broker accepted the request but execution is NOT confirmed (never treated as a fill)
             CANCELLED order was accepted then cancelled/expired without executing
             REJECTED  definitively refused by the broker (nothing executed)
             CHECKED   preflight order_check passed (nothing sent)
    `ok` is True only when real execution (FILLED/PARTIAL) or a confirmed modification/close happened.
    """
    ok: bool
    retcode: int
    message: str
    ticket: int = 0            # position ticket for entries
    price: float = 0.0         # actual average fill price
    volume: float = 0.0        # actual filled volume
    status: str = ""
    requested_volume: float = 0.0
    filling: str = ""
    retcode_name: str = ""

    def __post_init__(self):
        if not self.status:
            self.status = "FILLED" if self.ok else "REJECTED"

    def to_dict(self):
        return asdict(self)


class Broker:
    kind = "ABSTRACT"

    # --- connection
    def connect(self, path: str = "", login: int = 0, password: str = "", server: str = "") -> dict: raise NotImplementedError
    def shutdown(self): ...
    def is_connected(self) -> bool: raise NotImplementedError
    def terminal_status(self) -> dict: raise NotImplementedError
    # --- market data
    def symbols(self) -> list[SymbolSpec]: raise NotImplementedError
    def symbol_spec(self, symbol: str) -> SymbolSpec:
        """Fresh specification for one symbol (used before sizing so stale volume/tick data is never relied on)."""
        for s in self.symbols():
            if s.name == symbol:
                return s
        raise BrokerError(f"unknown symbol {symbol}")
    def release_symbol(self, symbol: str): ...
    def rates(self, symbol: str, tf_minutes: int, count: int) -> pd.DataFrame: raise NotImplementedError
    def tick(self, symbol: str) -> Optional[Tick]: raise NotImplementedError
    def release_symbols(self, keep: set): ...
    # --- account / trading
    def account(self) -> Account: raise NotImplementedError
    def positions(self) -> list[Position]: raise NotImplementedError
    def orders(self) -> list[Order]: raise NotImplementedError
    def deals(self, since_ts: float) -> list[Deal]: raise NotImplementedError
    def calc_margin(self, side: str, symbol: str, volume: float, price: float) -> Optional[float]: raise NotImplementedError
    def check_order(self, req: OrderRequest) -> OrderResult: raise NotImplementedError
    def send_market(self, req: OrderRequest) -> OrderResult: raise NotImplementedError
    def modify_sltp(self, ticket: int, sl: float, tp: float) -> OrderResult: raise NotImplementedError
    def close_position(self, ticket: int) -> OrderResult: raise NotImplementedError
    def cancel_order(self, ticket: int) -> OrderResult: raise NotImplementedError
