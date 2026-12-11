"""Trading engine: scan -> decide -> gate -> execute -> manage. Every step is audited.

Safety invariants (see tests/test_engine.py):
  * Mode is never persisted and never changes silently: OFF -> DEMO/REAL only by explicit user action;
    any account change/mismatch drops the engine to OFF.
  * REAL requires the connected account to actually be REAL, a typed phrase, the retyped login number and a risk acknowledgement.
  * Server-side SL and TP are attached to every order. The risk layer runs after strategy and AI and cannot be bypassed.
  * An order whose outcome is unknown is reconciled against the terminal, never blindly retried.
  * Emergency stop and order submission are mutually exclusive at the critical boundary (see "Lock ownership" below).

Lock ownership (acquisition order is always  exec_lock -> lock, never the reverse):
  _emergency (Event)  set FIRST by emergency_stop(), without any lock. Once set it is never cleared except by reset_emergency().
                      Every order path re-reads it inside the critical section, so no order can be submitted after it is set.
  exec_lock           held ONLY around "final re-check + claim signal + broker.send_market + fill recording". emergency_stop()
                      acquires it (bounded wait) after setting the Event so an order already being sent is finished and visible
                      to the flatten that follows. Nothing else is ever done while holding it that could wait on emergency_stop().
  lock                guards mode changes (set_mode / _drop_mode callers that need atomicity).
"""
from __future__ import annotations

import hashlib
import math
import threading
import time
import traceback
from typing import Optional

import pandas as pd

from . import ai as ai_mod
from . import risk
from .analytics import summarize, trades_from_deals
from .broker.base import Account, Broker, BrokerError, OrderRequest, Position, ResultUnknown, SymbolSpec
from .config import Settings, SettingsStore, TF_MINUTES
from .db import DB
from .indicators import build_features
from .risk import Gate
from .secrets_store import Secrets
from . import equity_guard, hedge
from .strategy import Decision, evaluate_bar, exit_rules_text, plan_exit, plan_tp, trend_exit

REAL_PHRASE = "ENABLE REAL TRADING"
EMERGENCY_WAIT_S = 20.0          # max time emergency_stop waits for an order already inside the critical section


class ModeError(Exception):
    pass


class Engine:
    def __init__(self, broker: Broker, store: SettingsStore, db: DB, secrets: Optional[Secrets] = None, clock=time.time):
        self.broker, self.store, self.db, self.secrets, self.clock = broker, store, db, secrets or Secrets(), clock
        self.lock = threading.RLock()
        self.exec_lock = threading.Lock()          # critical order-submission section (see module docstring)
        self._emergency = threading.Event()        # emergency latch: once set, no order may be submitted
        self._flatten_pause = 0.3
        self._late_closed: list[int] = []          # positions closed by an order path that filled during an active emergency
        self.mode = "OFF"
        self.armed_login: Optional[int] = None
        self._hedge_last_log: dict = {}
        self._last_entry: dict = {}                 # symbol -> server time of the last AUTO entry sent
        self.halts: dict[str, str] = {}
        self.conn = "DISCONNECTED"
        self.conn_params: dict = {}
        self._fails = 0
        self._next_reconnect = 0.0
        self.specs: dict[str, SymbolSpec] = {}
        self._specs_at = 0.0
        self.scanner: dict[str, dict] = {}
        self.universe_report: dict = {}
        self.scan = dict(running=False, started_at=None, completed_at=None, duration_s=None, last_success_at=None, progress=0, total=0,
                         cycles=0, overruns=0, last_overrun_s=None, overlap_prevented=0, aborted=False)
        self._scan_lock = threading.Lock()        # a scan cycle can never overlap another one
        self._last_service = 0.0
        self._checked: dict[str, tuple] = {}
        self.cache: dict[str, dict] = {}
        self._arm_pass = False                       # set when the user arms execution: act at once on signals already accepted for the latest candle
        self._trend_checked: dict[int, str] = {}
        self._inflight: set[str] = set()
        self.last_cycle_ms = 0.0
        self.last_cycle_at = 0.0
        self.last_error = ""
        self.account: Optional[Account] = None
        self.positions: list[Position] = []
        self.risk_view: dict = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._guard_lock = threading.Lock()
        if equity_guard.locked(self):                    # kill-switch state survives restarts; the lock is re-applied before anything runs
            self.db.kv_set("emergency", True)
        if self.db.kv_get("emergency", False):
            self._emergency.set()
            self.halts["emergency"] = "Emergency stop latched (persisted). Reset deliberately to continue."

    # ------------------------------------------------------------------ helpers
    @property
    def s(self) -> Settings:
        return self.store.get()

    def now_utc(self) -> float:
        return self.clock()

    def server_now(self) -> float:
        return self.now_utc() + self.s.server_utc_offset_hours * 3600

    def log(self, level: str, msg: str):
        self.db.event(level, msg)

    @staticmethod
    def _bar_epoch(t) -> float:
        return float((pd.Timestamp(t) - pd.Timestamp("1970-01-01")).total_seconds())

    def _closed(self, df: pd.DataFrame, tf_min: int) -> pd.DataFrame:
        """Drop the still-forming candle: only COMPLETED candles are ever analysed."""
        if len(df) and self._bar_epoch(df["time"].iloc[-1]) + tf_min * 60 > self.server_now():
            return df.iloc[:-1].reset_index(drop=True)
        return df.reset_index(drop=True)

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="engine", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _run(self):
        while not self._stop.is_set():
            t0 = time.time()
            try:
                self.cycle()
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                self.log("ERROR", "cycle failed: " + traceback.format_exc(limit=3))
            self.last_cycle_ms = (time.time() - t0) * 1000
            self._stop.wait(max(0.2, self.s.scan_interval_s - (time.time() - t0)))

    # ------------------------------------------------------------------ connection
    def connect(self, **params) -> dict:
        info = self.broker.connect(**params)
        self.conn_params = params
        self.conn = "CONNECTED"
        self._fails = 0
        self.halts.pop("connection", None)
        self.specs = {}
        self._specs_at = 0
        acct = self.broker.account()
        self.account = acct
        if self.mode != "OFF" and acct.login != self.armed_login:
            self._drop_mode(f"Account changed to {acct.login} while {self.mode} was armed")
        self.log("INFO", f"Connected: {acct.mode} account {acct.login} on {acct.server}")
        return {**info, "account": acct.to_dict()}

    def disconnect(self):
        self._drop_mode("Disconnected by user") if self.mode != "OFF" else None
        self.broker.shutdown()
        self.conn = "DISCONNECTED"
        self.account = None

    def _health(self) -> bool:
        try:
            ok = self.broker.is_connected()
            if ok:
                self.account = self.broker.account()
        except Exception as e:
            ok = False
            self.last_error = f"health: {e}"
        if ok:
            if self.conn != "CONNECTED":
                self.log("INFO", "Connection restored - reconciling state")
                self.halts.pop("connection", None)
                if self.mode != "OFF" and self.account.login != self.armed_login:
                    self._drop_mode("Account differs after reconnect")
            self.conn, self._fails = "CONNECTED", 0
            return True
        self._fails += 1
        if self.conn == "CONNECTED":
            self.log("WARN", "Connection to terminal lost - new entries halted; broker-side SL/TP remain active")
        self.conn = "DEGRADED" if self._fails < 3 else "DISCONNECTED"
        self.halts["connection"] = "Terminal connection lost"
        if self.conn_params is not None and self.now_utc() >= self._next_reconnect and self.account is not None:
            self._next_reconnect = self.now_utc() + min(5 * 2 ** min(self._fails, 4), 60)
            try:
                self.broker.connect(**self.conn_params)
            except Exception as e:
                self.last_error = f"reconnect: {e}"
        return False

    # ------------------------------------------------------------------ mode control
    def _drop_mode(self, why: str):
        if self.mode != "OFF":
            self.log("WARN", f"Mode {self.mode} -> OFF: {why}")
        self.mode, self.armed_login = "OFF", None

    def set_mode(self, mode: str, confirm: Optional[dict] = None) -> dict:
        mode = mode.upper()
        if mode == "OFF":                       # never blocks behind an in-flight order; the critical section re-reads the mode
            with self.lock:
                self._drop_mode("User selected OFF")
                return self.mode_info()
        if mode not in ("DEMO", "REAL"):
            raise ModeError("Unknown mode")
        with self.exec_lock, self.lock:         # arming is serialised with order submission
            if self.conn != "CONNECTED" or self.account is None:
                raise ModeError("Connect to a terminal first")
            if self._emergency.is_set() or "emergency" in self.halts:
                raise ModeError("Emergency stop is latched - reset it first")
            if "drawdown" in self.halts:
                raise ModeError("Drawdown limit reached - reset the drawdown lock first")
            a = self.broker.account()
            if mode == "DEMO":
                if a.mode not in ("DEMO", "SIM"):
                    raise ModeError(f"The connected account is {a.mode}. DEMO execution cannot be enabled on it; "
                                    "connect a demo account in the terminal or use the explicit REAL confirmation.")
            else:
                if a.mode != "REAL":
                    raise ModeError(f"The connected account is {a.mode}, not REAL.")
                c = confirm or {}
                if c.get("phrase") != REAL_PHRASE:
                    raise ModeError(f"Type {REAL_PHRASE!r} exactly to enable REAL execution")
                if str(c.get("login", "")).strip() != str(a.login):
                    raise ModeError("Re-type the connected account number to confirm which account will trade real money")
                if c.get("ack") is not True:
                    raise ModeError("You must acknowledge that real money can be lost")
            self.mode, self.armed_login = mode, a.login
            self._arm_pass = True
            self.log("WARN" if mode == "REAL" else "INFO", f"Execution ENABLED: {mode} on account {a.login} ({a.server}) by explicit user action")
            return self.mode_info()

    def mode_info(self) -> dict:
        a = self.account
        label = {"OFF": "ANALYSIS ONLY (no orders)", "DEMO": "DEMO EXECUTION", "REAL": "REAL MONEY EXECUTION"}[self.mode]
        if a and a.mode == "SIM":
            label = label.replace("DEMO EXECUTION", "SIMULATOR EXECUTION (synthetic)")
        return {"mode": self.mode, "label": label, "account_mode": a.mode if a else None, "armed_login": self.armed_login}

    # ------------------------------------------------------------------ emergency
    def emergency_stop(self, reason="User pressed EMERGENCY STOP", all_positions: bool = False, force: bool = False) -> dict:
        """Latch, wait for any in-flight order, flatten this app's positions, cancel its pending orders, and REPORT the truth.

        Order of operations is deliberate (see module docstring): 1) latch with no lock, 2) wait (bounded) for an order already
        inside the critical section, 3) drop mode, 4) flatten and verify against the terminal."""
        self._late_closed.clear()
        self._emergency.set()                                   # 1. from this instant no order path may submit
        self.db.kv_set("emergency", True)                       #    persistent across restarts
        self.halts["emergency"] = reason
        got = self.exec_lock.acquire(timeout=EMERGENCY_WAIT_S)  # 2. let an order that is mid-send finish so the flatten sees it
        try:
            with self.lock:
                self._drop_mode("Emergency stop")
        finally:
            if got:
                self.exec_lock.release()
        if self.s.flatten_on_emergency or force:
            rep = self._flatten(all_positions)
        else:
            rep = {"flatten": False, "closed": [], "failed": [], "orders_cancelled": [], "orders_failed": [], "confirmed_flat": None,
                   "errors": ["flatten_on_emergency is disabled: positions were left open"]}
        rep["closed"] = sorted(set(rep["closed"]) | set(self._late_closed))     # include fills closed by the order path itself
        rep.update(halted=True, in_flight_wait_timed_out=not got)
        lvl = "CRITICAL"
        self.log(lvl, f"EMERGENCY STOP: {reason}; closed={rep['closed']} failed={rep['failed']} orders_cancelled={rep['orders_cancelled']} "
                      f"orders_failed={rep['orders_failed']} confirmed_flat={rep['confirmed_flat']}" + ("; in-flight wait timed out" if not got else ""))
        return rep

    def _flatten(self, all_positions: bool = False) -> dict:
        """Close every position and cancel every pending order carrying this app's magic number; verified against the terminal."""
        magic = self.s.order_magic
        mine = (lambda x: True) if all_positions else (lambda x: x.magic == magic)      # equity kill-switch: every position/order on the account
        rep = {"flatten": True, "closed": [], "failed": [], "orders_cancelled": [], "orders_failed": [], "confirmed_flat": False, "errors": []}
        try:
            connected = self.broker.is_connected()
        except Exception as e:
            connected = False
            rep["errors"].append(f"connection check failed: {e}")
        if not connected:
            rep["errors"].append("terminal not connected: positions could NOT be closed; server-side SL/TP remain active")
            rep["flatten"] = False
            return rep
        seen: dict[int, str] = {}
        reasons: dict[int, str] = {}
        cancelled: set[int] = set()
        clean_reads = 0
        for _ in range(6):
            try:
                orders = [o for o in self.broker.orders() if mine(o)]
                for o in orders:
                    try:
                        r = self.broker.cancel_order(o.ticket)
                        if r.ok:
                            cancelled.add(o.ticket)
                    except Exception as e:
                        rep["errors"].append(f"cancel {o.ticket}: {e}")
                pos = [p for p in self.broker.positions() if mine(p)]
                for p in pos:
                    seen[p.ticket] = p.symbol
                    try:
                        r = self.broker.close_position(p.ticket)
                        if not r.ok:
                            reasons[p.ticket] = f"{r.status}: {r.message}"
                    except Exception as e:
                        reasons[p.ticket] = f"{type(e).__name__}: {e}"
                time.sleep(self._flatten_pause)
                rem_pos = [p for p in self.broker.positions() if mine(p)]
                rem_ord = [o for o in self.broker.orders() if mine(o)]
            except Exception as e:
                rep["errors"].append(f"{type(e).__name__}: {e}")
                break
            if not rem_pos and not rem_ord:
                clean_reads += 1
                if clean_reads >= 2:            # two clean reads in a row: also catches a late fill appearing after the first
                    break
            else:
                clean_reads = 0
        try:
            rem_pos = [p for p in self.broker.positions() if mine(p)]
            rem_ord = [o for o in self.broker.orders() if mine(o)]
        except Exception as e:
            rep["errors"].append(f"final verification failed: {e}")
            return rep
        still = {p.ticket: p for p in rem_pos}
        rep["closed"] = sorted(tk for tk in seen if tk not in still)
        rep["failed"] = [{"ticket": tk, "symbol": p.symbol, "reason": reasons.get(tk, "still open after close attempts")} for tk, p in still.items()]
        rep["orders_cancelled"] = sorted(cancelled - {o.ticket for o in rem_ord})
        rep["orders_failed"] = [{"ticket": o.ticket, "symbol": o.symbol} for o in rem_ord]
        rep["confirmed_flat"] = not rem_pos and not rem_ord
        return rep

    def reset_emergency(self, confirm: str):
        if equity_guard.locked(self):
            raise ModeError("The equity kill-switch is active. Acknowledge and reset it under Settings > Risk first.")
        if confirm != "RESET":
            raise ModeError("Type RESET to clear the emergency stop")
        self.db.kv_set("emergency", False)
        self.halts.pop("emergency", None)
        self._emergency.clear()
        self.log("WARN", "Emergency stop cleared by user; mode remains OFF until re-armed")

    def clear_halt(self, name: str):
        if name not in ("order_unconfirmed", "drawdown", "protection_failed"):
            raise ModeError("This halt cannot be cleared manually")
        if name == "drawdown" and self.account:
            self.db.kv_set(f"dd_lock:{self.account.login}", False)
            self.db.kv_set(f"peak:{self.account.login}", self.account.equity)
        self.halts.pop(name, None)
        self.log("WARN", f"Halt '{name}' cleared by user")

    # ------------------------------------------------------------------ main cycle
    def cycle(self):
        if self.conn == "DISCONNECTED" and self.account is None:
            return                                  # never connected: nothing to do
        if not self._health():
            return
        acct = self.account
        self.positions = self.broker.positions()
        self._check_account_consistency(acct)
        self._update_risk(acct)
        try:
            equity_guard.run(self, acct)
        except Exception as e:                                  # the guard must never take the engine down, but its failure must be visible
            self.log("ERROR", f"Equity guard error: {type(e).__name__}: {e}")
        if self.mode != "OFF":
            self._manage(acct)
        try:
            self._scan(acct)
        finally:
            if self.mode != "OFF" or self._arm_pass:
                self._arm_pass = False           # one pass only; later signals follow the normal per-candle path

    def _check_account_consistency(self, acct: Account):
        if self.mode == "OFF":
            return
        if acct.login != self.armed_login:
            self._drop_mode(f"Account changed from {self.armed_login} to {acct.login}")
        elif self.mode == "REAL" and acct.mode != "REAL":
            self._drop_mode(f"Account type is now {acct.mode}")
        elif self.mode == "DEMO" and acct.mode not in ("DEMO", "SIM"):
            self._drop_mode(f"Account type is now {acct.mode}")

    def _day_start(self) -> float:
        off = self.s.server_utc_offset_hours * 3600
        return math.floor((self.now_utc() + off) / 86400) * 86400 - off

    def _update_risk(self, acct: Account):
        s = self.s
        ds = self._day_start()
        deals = self.broker.deals(ds)
        realised = sum(d.profit + d.swap + d.commission for d in deals if d.entry in ("OUT", "INOUT", "OUT_BY"))
        floating = sum(p.profit + p.swap for p in self.positions)
        start_bal = acct.balance - realised
        loss = risk.daily_loss_pct(realised, floating, start_bal)
        if self.db.kv_get(f"daily_lock:{acct.login}") == ds:
            self.halts["daily_loss"] = "Daily loss limit reached earlier today"
        elif loss >= s.max_daily_loss_pct:
            self.db.kv_set(f"daily_lock:{acct.login}", ds)
            self.halts["daily_loss"] = f"Daily loss {loss:.2f}% reached limit {s.max_daily_loss_pct:g}%"
            self.log("CRITICAL", self.halts["daily_loss"])
            if s.close_on_daily_loss:
                for p in [p for p in self.positions if p.magic == s.order_magic]:
                    try:
                        self.broker.close_position(p.ticket)
                    except Exception as e:
                        self.log("ERROR", f"close on daily loss failed {p.ticket}: {e}")
        else:
            self.halts.pop("daily_loss", None)
        pk = max(self.db.kv_get(f"peak:{acct.login}", acct.equity), acct.equity)
        self.db.kv_set(f"peak:{acct.login}", pk)
        dd = risk.drawdown_pct(pk, acct.equity)
        if self.db.kv_get(f"dd_lock:{acct.login}", False) or dd >= s.max_drawdown_pct:
            if not self.db.kv_get(f"dd_lock:{acct.login}", False):
                self.db.kv_set(f"dd_lock:{acct.login}", True)
                self.log("CRITICAL", f"Drawdown {dd:.2f}% reached limit {s.max_drawdown_pct:g}% - trading locked until manual reset")
            self.halts["drawdown"] = f"Drawdown {dd:.2f}% from peak equity {pk:.2f} (limit {s.max_drawdown_pct:g}%)"
        tr_today = self.db.trades_count_since(ds)
        self.risk_view = dict(daily_pnl=round(realised + floating, 2), daily_loss_pct=round(loss, 2), day_start_balance=round(start_bal, 2),
                              peak_equity=round(pk, 2), drawdown_pct=round(dd, 2), daily_limit_pct=s.max_daily_loss_pct, drawdown_limit_pct=s.max_drawdown_pct, trades_today=tr_today,
                              open_risk_pct=round(risk.open_risk_money(self.positions, self.specs) / max(acct.equity, 1) * 100, 2))

    # ------------------------------------------------------------------ universe & scan
    def refresh_symbols(self):
        """Re-read the COMPLETE symbol list and every specification from the terminal."""
        self.specs = {sp.name: sp for sp in self.broker.symbols()}
        self._specs_at = self.now_utc()

    def universe(self) -> list[SymbolSpec]:
        """The scanning universe = symbols the connected terminal actually returned AND marks tradable for new entries
        (FULL, LONGONLY, SHORTONLY). Disabled / close-only symbols are excluded. Nothing is hard-coded. Every exclusion has a reason."""
        if not self.specs or self.now_utc() - self._specs_at > 300:
            self.refresh_symbols()
        s = self.s
        cats = [c.lower() for c in s.csv_list("include_categories")]
        only = set(s.csv_list("include_symbols"))
        excl = set(s.csv_list("exclude_symbols"))
        out, excluded, tradable = [], [], 0
        for sp in sorted(self.specs.values(), key=lambda x: x.name):
            reason = None
            if sp.trade_mode == "DISABLED":
                reason = "trading_disabled"
            elif sp.trade_mode == "CLOSEONLY":
                reason = "close_only"
            elif sp.trade_mode not in ("FULL", "LONGONLY", "SHORTONLY"):
                reason = f"unknown_trade_mode:{sp.trade_mode}"
            else:
                tradable += 1
                if cats and sp.category.lower() not in cats:
                    reason = "category_filter"
                elif only and not Settings.symbol_matches(sp.name, only):
                    reason = "not_in_include_list"
                elif excl and Settings.symbol_matches(sp.name, excl):
                    reason = "excluded_by_user"
            if reason:
                excluded.append({"symbol": sp.name, "reason": reason, "category": sp.category})
            else:
                out.append(sp)
        eligible = len(out)
        truncated = bool(s.max_symbols) and eligible > s.max_symbols
        if truncated:
            excluded += [{"symbol": sp.name, "reason": "beyond_max_symbols", "category": sp.category} for sp in out[s.max_symbols:]]
            out = out[: s.max_symbols]
        filters_active = bool(cats or only or excl)
        if truncated:
            label = f"LIMITED: scanning {len(out)} of {eligible} eligible symbols (max_symbols={s.max_symbols}) - this is NOT all markets"
        elif filters_active:
            label = f"FILTERED: scanning {len(out)} of {tradable} tradable symbols (category/symbol filters are active)"
        else:
            label = f"ALL TRADABLE: scanning all {len(out)} tradable symbols the terminal exposes"
        reasons: dict[str, int] = {}
        for e in excluded:
            reasons[e["reason"]] = reasons.get(e["reason"], 0) + 1
        issues = [{"symbol": sp.name, "problems": pr} for sp in out if (pr := risk.spec_problems(sp))]
        self.universe_report = dict(total_returned=len(self.specs), tradable=tradable, scan_target=len(out), truncated=truncated, filters_active=filters_active,
                                    max_symbols=s.max_symbols, complete=not truncated and not filters_active, label=label, excluded_total=len(excluded),
                                    excluded_by_reason=reasons, excluded=excluded[:3000], unsupported_specs=issues,
                                    by_trade_mode={m: sum(1 for x in self.specs.values() if x.trade_mode == m) for m in sorted({x.trade_mode for x in self.specs.values()})},
                                    refreshed_at=self._specs_at)
        return out

    def _service(self, force: bool = False):
        """Called between symbols during a long scan so BE/trailing/exits, risk locks and mode consistency are never starved by the scan."""
        now = time.time()
        if not force and now - self._last_service < 2.0:
            return
        self._last_service = now
        try:
            a = self.account
            if a is None:
                return
            self.positions = self.broker.positions()
            self._check_account_consistency(a)
            self._update_risk(a)
            if self.mode != "OFF":
                self._manage(a)
        except Exception as e:
            self.last_error = f"service: {type(e).__name__}: {e}"

    def _scan(self, acct: Account):
        if not self._scan_lock.acquire(blocking=False):      # defensive: cycles are sequential, but overlap is made impossible, not assumed
            self.scan["overlap_prevented"] += 1
            return
        st = self.scan
        try:
            s = self.s
            tf = TF_MINUTES[s.timeframe]
            uni = self.universe()
            names = {sp.name for sp in uni}
            for gone in [k for k in self.scanner if k not in names]:
                del self.scanner[gone]
            st.update(running=True, started_at=self.now_utc(), completed_at=None, progress=0, total=len(uni), aborted=False)
            t0 = time.time()
            for i, sp in enumerate(uni):
                if self._stop.is_set():
                    st["aborted"] = True
                    break
                try:
                    self._scan_symbol(sp, tf, acct)
                except BrokerError as e:                          # symbol cannot be selected / has no history on this terminal
                    self._row(sp, state="NO_DATA", summary=f"history unavailable: {str(e)[:150]}")
                except Exception as e:
                    self._row(sp, state="ERROR", summary=f"{type(e).__name__}: {str(e)[:150]}")
                finally:
                    try:
                        if sp.name not in {p.symbol for p in self.positions}:
                            self.broker.release_symbol(sp.name)          # keep Market Watch small; only symbols WE added are removed
                    except Exception:
                        pass
                st["progress"] = i + 1
                self._service()
            dur = time.time() - t0
            st.update(running=False, completed_at=self.now_utc(), duration_s=round(dur, 2), cycles=st["cycles"] + 1)
            if not st["aborted"]:
                st["last_success_at"] = st["completed_at"]
            if dur > s.scan_interval_s:                          # report the truth, then simply continue: next cycle starts immediately
                st["overruns"] += 1
                st["last_overrun_s"] = round(dur, 2)
            self.last_cycle_at = self.now_utc()
        finally:
            st["running"] = False
            self._scan_lock.release()

    def scan_report(self) -> dict:
        rows = list(self.scanner.values())
        by_state: dict[str, int] = {}
        for r in rows:
            by_state[r.get("state", "PENDING")] = by_state.get(r.get("state", "PENDING"), 0) + 1
        def names(state):
            return sorted(r["symbol"] for r in rows if r.get("state") == state)
        def side_counts(side):
            sr = [r for r in rows if r.get("side") == side]
            return {"accepted": sum(1 for r in sr if r.get("state") in ("ACCEPTED", "TRADED")), "triggers_latest_candle": len(sr),
                    "symbols_accepted": sorted(r["symbol"] for r in sr if r.get("state") in ("ACCEPTED", "TRADED"))[:200]}
        since = self.now_utc() - 86400
        return dict(universe={k: v for k, v in self.universe_report.items() if k != "excluded"}, scan=dict(self.scan), states=by_state,
                    analysed_current_candle=sum(by_state.get(k, 0) for k in ("NO_SETUP", "REJECTED", "ACCEPTED", "TRADED")),
                    no_history=names("NO_DATA")[:300], stale_price_or_market_closed=names("MARKET_CLOSED")[:300], errors=names("ERROR")[:100],
                    unsupported_specs=self.universe_report.get("unsupported_specs", [])[:300],
                    buy=side_counts("BUY"), sell=side_counts("SELL"), last_24h=self.db.setup_counts(since),
                    interval_s=self.s.scan_interval_s, server_time=self.server_now())

    def _row(self, sp, **kw):
        row = self.scanner.get(sp.name, {"symbol": sp.name, "category": sp.category})
        row.update(kw)
        row["updated"] = self.now_utc()
        self.scanner[sp.name] = row
        return row

    def _scan_symbol(self, sp: SymbolSpec, tf: int, acct: Account):
        s = self.s
        tf_s = tf * 60
        boundary = math.floor(self.server_now() / tf_s) * tf_s           # close time of the most recent candle that should exist
        c0 = self.cache.get(sp.name)
        if c0 and c0["bar_end"] >= boundary:                              # already analysed this candle: nothing new to fetch
            self._row(sp, checked_at=self.now_utc())
            if self._arm_pass and self.mode != "OFF" and c0["decision"].accepted:
                # Auto Trade was just switched on: a signal already accepted on the latest closed candle is acted on now instead of
                # waiting for the next candle. It goes through _execute, so every gate (signal age, duplicate, spread, risk, halts) still applies.
                d0 = c0["decision"]
                aid = self.db.audit(sp.name, d0.timeframe, d0.bar_time, d0.side, "SETUP", True, "Auto Trade armed: acting on current signal | " + d0.summary, {"decision": d0.to_dict(), "mode": self.mode})
                outcome = self._execute(d0, sp, acct, c0["bar_end"], aid)
                self._row(sp, state="TRADED" if outcome in ("FILLED", "PARTIAL") else "ACCEPTED", summary=d0.summary + " | " + outcome)
                self.log("INFO", f"Auto Trade armed - {sp.name} {d0.side} current signal: {outcome}")
            return
        last = self._checked.get(sp.name)
        if last and last[0] == boundary and time.time() - last[1] < 60:   # no new candle yet (market closed / feed lag): re-check each minute
            return
        self._checked[sp.name] = (boundary, time.time())
        tk = self.broker.tick(sp.name)
        spread = ((tk.ask - tk.bid) / sp.point) if tk and sp.point else None
        quick = self._closed(self.broker.rates(sp.name, tf, 3), tf)
        if quick.empty:
            self._row(sp, state="NO_DATA", spread_pts=spread, summary="No completed candles (history unavailable)")
            return
        bar_t = quick["time"].iloc[-1]
        bar_end = self._bar_epoch(bar_t) + tf * 60
        if self.server_now() - bar_end > max(tf * 60 * 3, 3600 * 3):
            self._row(sp, state="MARKET_CLOSED", spread_pts=spread, bar_time=str(bar_t), summary="No recent candle (market closed or feed stale)")
            return
        c = self.cache.get(sp.name)
        if c and c["bar"] == str(bar_t):
            self._row(sp, spread_pts=spread)
            return
        prim = self._closed(self.broker.rates(sp.name, tf, s.bars_primary), tf)
        mm = TF_MINUTES[s.mtf_timeframe]
        h1 = self._closed(self.broker.rates(sp.name, 60, 300), 60)
        mtf = self._closed(self.broker.rates(sp.name, mm, 300), mm)
        # Daily bars: the day in progress is KEPT on purpose. It is used only as the row that today's signal candles attach to; every
        # value read from it (ADR, previous-day high/low) is shifted by one day in build_features, so nothing from today leaks into today's
        # decision. Dropping it (as for the signal-timeframe candles) left ADR empty for the whole current day and rejected every setup live.
        d1 = self.broker.rates(sp.name, 1440, s.adr_days + 15)
        if len(prim) < max(s.ema_slow, s.sma_period) + 60 or h1.empty or mtf.empty or len(d1) < 5:
            self._row(sp, state="NO_DATA", spread_pts=spread, summary="Not enough history to analyse")
            return
        f = build_features(prim, h1, mtf, d1, tf, mm, s)
        i = len(f) - 1
        d = evaluate_bar(f, i, s, sp.name, sp.digits)
        self.cache[sp.name] = {"bar": str(bar_t), "feat": f.tail(3).reset_index(drop=True), "atr": d.atr, "decision": d, "bar_end": bar_end}
        r = f.iloc[i]
        state = "ACCEPTED" if d.accepted else ("REJECTED" if d.side or d.summary.startswith("Engulfing") else "NO_SETUP")
        self._row(sp, state=state, side=d.side, score=d.score, summary=d.summary, bar_time=str(bar_t), spread_pts=spread,
                  trend="UP" if r["ema_f"] > r["ema_s"] else "DOWN", range_used=None if pd.isna(r["range_used"]) else round(float(r["range_used"]) * 100),
                  adr=None if pd.isna(r["adr"]) else float(r["adr"]))
        if state == "NO_SETUP":
            return
        audit_id = self.db.audit(sp.name, d.timeframe, d.bar_time, d.side, "SETUP", d.accepted, d.summary, {"decision": d.to_dict(), "mode": self.mode})
        if d.accepted:
            outcome = self._execute(d, sp, acct, bar_end, audit_id)
            self._row(sp, state="TRADED" if outcome in ("FILLED", "PARTIAL") else "ACCEPTED", summary=d.summary + " | " + outcome)

    # ------------------------------------------------------------------ execution
    def _execute(self, d: Decision, sp: SymbolSpec, acct: Account, bar_end_server: float, audit_id: int, manual: bool = False) -> str:
        s = self.s
        gates: list[Gate] = []
        key = f"{sp.name}|{d.side}|{d.timeframe}|{d.bar_time}|{s.order_magic}"

        def fail(reason_gate: Gate = None, extra: Optional[dict] = None) -> str:
            self._last_block = (reason_gate.name + ": " + reason_gate.detail) if reason_gate else "see audit"
            self.db.audit(sp.name, d.timeframe, d.bar_time, d.side, "ORDER", False,
                          "Not executed: " + (reason_gate.name + " - " + reason_gate.detail if reason_gate else "see gates"),
                          {"gates": [g.to_dict() for g in gates], "setup_audit_id": audit_id, "mode": self.mode, **(extra or {})})
            return "BLOCKED:" + (reason_gate.name if reason_gate else "gates")

        def chk(g: Gate) -> bool:
            gates.append(g)
            return g.passed

        if self.mode == "OFF" and not manual:
            return "ANALYSIS_ONLY"
        a = self.broker.account()
        if self.mode == "OFF":      # manual order while Auto Trade is OFF: allowed on DEMO/SIM accounts only; REAL needs REAL mode armed
            acct_ok = a.mode in ("DEMO", "SIM")
        else:
            acct_ok = (a.login == self.armed_login) and ((self.mode == "REAL" and a.mode == "REAL") or (self.mode == "DEMO" and a.mode in ("DEMO", "SIM")))
        if not chk(Gate("account_mode", acct_ok, f"Armed {self.mode} on {self.armed_login}; connected {a.mode} {a.login}")):
            self._drop_mode("account/mode mismatch at execution") if self.mode != "OFF" else None; return fail(gates[-1])
        if not chk(Gate("halts", not self.halts, "; ".join(self.halts.values()) or "none")): return fail(gates[-1])
        if not chk(Gate("connection", self.conn == "CONNECTED", self.conn)): return fail(gates[-1])
        term = self.broker.terminal_status()
        if not chk(Gate("trading_permitted", a.trade_allowed and a.expert_allowed and term.get("trade_allowed", True),
                        f"account trade={a.trade_allowed} expert={a.expert_allowed}; terminal algo trading={term.get('trade_allowed', True)}")): return fail(gates[-1])
        side_ok = sp.trade_mode == "FULL" or (sp.trade_mode == "LONGONLY" and d.side == "BUY") or (sp.trade_mode == "SHORTONLY" and d.side == "SELL")
        if not chk(Gate("symbol_side", side_ok, f"symbol trade mode {sp.trade_mode} for a {d.side}")): return fail(gates[-1])
        if not chk(risk.signal_age_gate(s, bar_end_server - s.server_utc_offset_hours * 3600, TF_MINUTES[s.timeframe], self.now_utc())): return fail(gates[-1])
        ds = self._day_start()
        n_today = self.db.trades_count_since(ds)
        if not chk(Gate("max_trades_day", n_today < s.max_trades_per_day, f"{n_today} trades today (max {s.max_trades_per_day})")): return fail(gates[-1])
        if not chk(Gate("duplicate_signal", not self.db.signal_seen(key), "signal key not used before" if not self.db.signal_seen(key) else "this candle's signal was already processed")): return fail(gates[-1])
        if not chk(Gate("duplicate_inflight", key not in self._inflight, "no order in flight")): return fail(gates[-1])
        positions = self.broker.positions()
        tk = self.broker.tick(sp.name)
        if not chk(risk.tick_fresh(s, tk, self.now_utc())): return fail(gates[-1])
        entry = tk.ask if d.side == "BUY" else tk.bid
        risk_dist = abs(entry - d.sl)
        buy = d.side == "BUY"
        crossed = (entry <= d.sl) if buy else (entry >= d.sl)
        if not chk(Gate("invalidation", not crossed and risk_dist >= s.min_sl_atr * d.atr * 0.5 and risk_dist <= s.max_sl_atr * d.atr * 1.25,
                        f"Live entry {entry} vs stop {round(d.sl, sp.digits)}: risk {risk_dist / d.atr:.2f} ATR; setup {'void: price crossed the stop' if crossed else 'still valid'}")): return fail(gates[-1])
        if not chk(risk.drift_gate(s, d.side, tk, d.ref_price, d.risk_dist_ref)): return fail(gates[-1])
        if not chk(risk.spread_gate(s, sp, tk, risk_dist)): return fail(gates[-1])
        capital = a.equity if s.risk_basis == "equity" else a.balance
        category = "MANUAL" if manual else "AUTO"
        auto_times = [p.time for p in positions if p.symbol == sp.name and risk.position_category(p, s.order_magic) == "AUTO"]
        last_entry = max([self._last_entry.get(sp.name, 0.0)] + auto_times) or None
        for g in risk.exposure_gates(s, sp.name, d.side, sp, capital * s.risk_pct / 100, capital, positions, self.specs,
                                     category, self.server_now(), last_entry):
            if not chk(g): return fail(g)
        # ---- optional AI: may only veto; risk layer still runs afterwards
        if s.ai_enabled:
            res = ai_mod.ask(s, self.secrets.get("ai_api_key"), self._ai_payload(d, sp))
            allow, why = ai_mod.apply_policy(s, res)
            if not chk(Gate("ai_review", allow, why)): return fail(gates[-1])
        # ---- fresh, validated broker specification (never size on stale volume/tick data)
        try:
            sp = self.broker.symbol_spec(sp.name)
            self.specs[sp.name] = sp
            fresh = Gate("spec_fresh", True, "specification re-read from terminal immediately before sizing")
        except Exception as e:
            fresh = Gate("spec_fresh", False, f"could not refresh specification: {e}")
        if not chk(fresh): return fail(gates[-1])
        problems = risk.spec_problems(sp)
        if not chk(Gate("spec_valid", not problems, "; ".join(problems) or "tick size/value, volume limits and step are usable")): return fail(gates[-1])
        # ---- sizing, broker validation, margin
        sl0, tp0 = plan_exit(s, d.side, entry, d.sl, sp.digits)
        sl, tp, gstops = risk.validate_stops(sp, d.side, tk, sl0, tp0)
        if not chk(gstops): return fail(gates[-1])
        vol, gs = risk.size_position(s, capital, sp, entry, sl)
        if not chk(gs): return fail(gs)
        loss = risk.loss_per_lot(sp, abs(entry - sl)) * vol
        for g in risk.exposure_gates(s, sp.name, d.side, sp, loss, capital, positions, self.specs, category)[-1:]:
            if not chk(g): return fail(g)
        if not chk(risk.margin_gate(s, a, self.broker.calc_margin(d.side, sp.name, vol, entry))): return fail(gates[-1])
        req = OrderRequest(sp.name, d.side, vol, entry, sl, tp, s.max_slippage_points, s.order_magic, ("XM" if manual else "XT") + hashlib.sha1(key.encode()).hexdigest()[:10])
        chk_res = self.broker.check_order(req)
        if not chk(Gate("broker_check", chk_res.ok, f"{chk_res.retcode} {chk_res.message}")): return fail(gates[-1])
        # ================= CRITICAL SECTION: final re-check + claim + send are one atomic step w.r.t. emergency_stop() =================
        with self.exec_lock:
            final = self._final_recheck(manual)
            gates.append(final)
            if not final.passed:
                return fail(final)
            if not self.db.claim_signal(key):
                gates.append(Gate("duplicate_signal", False, "claimed by another path")); return fail(gates[-1])
            self._inflight.add(key)
            try:
                outcome = self._submit(req, d, sp, sl, tp, loss, key, a, gates, audit_id, fail)
                if outcome in ("FILLED", "PARTIAL") and not manual:
                    self._last_entry[sp.name] = self.server_now()
                return outcome
            finally:
                self._inflight.discard(key)

    def manual_order(self, symbol: str, side: str) -> dict:
        """User-initiated market order from the dashboard. Goes through the same risk sizing, spread, margin, exposure and broker gates
        as automatic trades. Allowed on DEMO/SIM accounts at any time; on REAL accounts only when REAL execution is already armed."""
        side = side.upper()
        if side not in ("BUY", "SELL"):
            raise ModeError("Side must be BUY or SELL")
        if self.conn != "CONNECTED" or self.account is None:
            raise ModeError("Connect to a terminal first")
        if self._emergency.is_set() or "emergency" in self.halts:
            raise ModeError("Emergency stop is latched - reset it first")
        sp = self.specs.get(symbol)
        if sp is None:
            raise ModeError(f"{symbol} is not in the scanned symbol list")
        a = self.broker.account()
        if self.mode == "OFF" and a.mode == "REAL":
            raise ModeError("This is a REAL account. Enable REAL execution (typed confirmation) before placing manual orders on it.")
        tf = TF_MINUTES[self.s.timeframe]
        prim = self._closed(self.broker.rates(symbol, tf, max(self.s.atr_period * 3, 60)), tf)
        from .indicators import atr as _atr
        av = _atr(prim, self.s.atr_period).iloc[-1] if len(prim) > self.s.atr_period + 2 else None
        if av is None or pd.isna(av) or av <= 0:
            raise ModeError("Not enough price history to size a stop for this symbol")
        tk = self.broker.tick(symbol)
        ref = tk.ask if side == "BUY" else tk.bid
        sl = ref - 2.0 * float(av) if side == "BUY" else ref + 2.0 * float(av)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(self.now_utc()))
        d = Decision(symbol=symbol, timeframe=self.s.timeframe, bar_time="manual " + stamp, side=side, accepted=True,
                     summary=f"Manual {side} from the dashboard", ref_price=ref, sl=sl, atr=float(av), risk_dist_ref=abs(ref - sl),
                     invalidation="manual order", exit_rules=exit_rules_text(self.s), score="manual")
        audit_id = self.db.audit(symbol, d.timeframe, d.bar_time, side, "MANUAL", True, d.summary, {"decision": d.to_dict(), "mode": self.mode})
        self._last_block = ""
        outcome = self._execute(d, sp, a, self.server_now(), audit_id, manual=True)
        self.log("INFO", f"Manual {side} {symbol}: {outcome}" + (f" ({self._last_block})" if self._last_block else ""))
        return {"outcome": outcome, "ok": outcome in ("FILLED", "PARTIAL"), "reason": self._last_block, "stop": "fixed pips" if self.s.exit_mode == "fixed_pips" else "2 x ATR"}

    def _final_recheck(self, manual: bool = False) -> Gate:
        """Run INSIDE the critical section immediately before order_send(): everything that could have changed while the order
        was being prepared is re-read from the terminal, not trusted from earlier in the cycle."""
        if self._emergency.is_set() or "emergency" in self.halts:
            return Gate("final_recheck", False, "emergency stop is active - order not submitted")
        if self.mode not in ("DEMO", "REAL") and not manual:
            return Gate("final_recheck", False, f"execution mode is {self.mode} - order not submitted")
        try:
            if not self.broker.is_connected():
                return Gate("final_recheck", False, "terminal not connected")
            a = self.broker.account()
            self.account = a
            self.positions = self.broker.positions()
            self._update_risk(a)                        # refreshes daily-loss and drawdown halts from live data
        except Exception as e:
            return Gate("final_recheck", False, f"could not re-verify account state: {type(e).__name__}: {e}")
        eg = equity_guard.breached(self, a)
        if eg:
            return Gate("final_recheck", False, "equity kill-switch: " + eg)
        if self.mode == "OFF":
            if a.mode not in ("DEMO", "SIM"):
                return Gate("final_recheck", False, f"manual order with Auto Trade OFF is allowed on demo accounts only, not {a.mode}")
            if self.conn != "CONNECTED" or self.halts:
                return Gate("final_recheck", False, "not connected or a halt is active")
            return Gate("final_recheck", True, f"manual order on {a.mode} account {a.login}: emergency clear, connected, no halts")
        if a.login != self.armed_login:
            self._drop_mode("account changed before order_send")
            return Gate("final_recheck", False, f"account login {a.login} differs from armed {self.armed_login}")
        type_ok = (self.mode == "REAL" and a.mode == "REAL") or (self.mode == "DEMO" and a.mode in ("DEMO", "SIM"))
        if not type_ok:
            self._drop_mode("account type changed before order_send")
            return Gate("final_recheck", False, f"account type {a.mode} does not match armed mode {self.mode}")
        if self.conn != "CONNECTED":
            return Gate("final_recheck", False, f"connection state {self.conn}")
        if self.halts:
            return Gate("final_recheck", False, "halt active: " + "; ".join(self.halts.values()))
        return Gate("final_recheck", True, f"emergency clear, mode {self.mode}, account {a.login} ({a.mode}) verified, connected, no halts")

    def _submit(self, req: OrderRequest, d: Decision, sp: SymbolSpec, sl: float, tp: float, planned_loss: float, key: str,
                a: Account, gates: list, audit_id: int, fail) -> str:
        s = self.s
        t_send = self.now_utc()
        try:
            res = self.broker.send_market(req)                 # the one and only submission for this signal
        except ResultUnknown as e:
            res = self._reconcile(req, t_send, str(e))
        if res.status == "PLACED":                             # accepted but unconfirmed is NEVER a fill
            res = self._reconcile(req, t_send, "broker returned PLACED without confirmed execution")
        info = {"broker_result": res.to_dict(), "requested_volume": req.volume, "filling_policy": req.filling or res.filling}
        if not res.ok:
            if res.retcode in (10014, 10016):          # invalid volume / invalid stops: our cached specification may be stale
                self._specs_at = 0
            self.db.signal_status(key, res.status.lower())
            gates.append(Gate("order_send", False, f"{res.status}: {res.retcode} {res.message}"))
            return fail(gates[-1], {**info, "final_status": res.status})
        fill, vol = res.price, res.volume
        slip = abs(fill - req.price) / sp.point
        actual_loss = risk.loss_per_lot(sp, abs(fill - sl)) * vol
        self.db.signal_status(key, res.status.lower())
        self.db.trade_add(ticket=res.ticket, symbol=sp.name, side=d.side, volume=vol, entry=fill, initial_sl=sl, initial_tp=tp,
                          risk_dist=abs(fill - sl), risk_money=actual_loss, opened=self.now_utc(), ref_price=d.ref_price, slippage_points=slip,
                          mode=self.mode, account=a.login, signal_key=key, audit_id=audit_id)
        gates.append(Gate("order_send", True, f"{res.status}: {vol:g} of {req.volume:g} @ {fill} (position {res.ticket}, filling {req.filling or res.filling}); "
                                              f"slippage {slip:.0f} pts; SL {sl} TP {tp}"))
        if slip > s.max_slippage_points:
            self.log("WARN", f"Slippage {slip:.0f} pts on {sp.name} exceeded {s.max_slippage_points}")
        if res.status == "PARTIAL":
            self.log("WARN", f"PARTIAL fill on {sp.name}: {vol:g} of {req.volume:g}; remainder cancelled, risk recorded on the actual volume")
        ok_prot, prot = self._verify_protection(res.ticket, sl, tp, sp)
        gates.append(Gate("protection", ok_prot, prot))
        self.db.audit(sp.name, d.timeframe, d.bar_time, d.side, "ORDER", True,
                      f"{res.status} {d.side} {vol:g}/{req.volume:g} {sp.name} @ {fill} SL {sl} TP {tp} [{self.mode}]" + ("" if ok_prot else " - PROTECTION FAILED"),
                      {"gates": [g.to_dict() for g in gates], "setup_audit_id": audit_id, "mode": self.mode, "invalidation": d.invalidation,
                       "exit_rules": d.exit_rules, "final_status": res.status, **info})
        self.log("INFO", f"ORDER {res.status} {d.side} {vol:g}/{req.volume:g} {sp.name} @ {fill} [{self.mode}]")
        if self._emergency.is_set() and s.flatten_on_emergency:
            # an emergency stop was activated while this order was in flight and its bounded wait expired: this fill must not survive it
            rep = self._flatten()
            self._late_closed.extend(rep["closed"])
            self.log("CRITICAL", f"Order filled during an active emergency stop; flattened: closed={rep['closed']} failed={rep['failed']}")
        return res.status

    def _verify_protection(self, ticket: int, sl: float, tp: float, sp: SymbolSpec) -> tuple[bool, str]:
        """After a confirmed fill, read the position back: SL and TP must really be on it. If not, re-apply; if that fails, flatten it."""
        tol = sp.point * 1.5
        def on_position():
            for p in self.broker.positions():
                if p.ticket == ticket:
                    return p
            return None
        try:
            p = on_position()
            if p is None:
                return True, "position no longer open (closed immediately); nothing to protect"
            if abs(p.sl - sl) <= tol and abs(p.tp - tp) <= tol:
                return True, f"SL {p.sl} and TP {p.tp} confirmed on the open position"
            r = self.broker.modify_sltp(ticket, sl, tp)
            if r.ok:
                return True, f"SL/TP were missing or different on the position; re-applied and confirmed ({sl}/{tp})"
            c = self.broker.close_position(ticket)
            self.halts["protection_failed"] = f"Position {ticket} on {sp.name} could not be protected with SL/TP; close {'confirmed' if c.ok else 'FAILED - close it manually'}"
            self.log("CRITICAL", self.halts["protection_failed"])
            return False, self.halts["protection_failed"]
        except Exception as e:
            self.halts["protection_failed"] = f"Could not verify SL/TP on position {ticket}: {e}"
            self.log("CRITICAL", self.halts["protection_failed"])
            return False, self.halts["protection_failed"]

    def _ai_payload(self, d: Decision, sp: SymbolSpec) -> dict:
        return {"symbol": sp.name, "side": d.side, "timeframe": d.timeframe, "checks": [{"name": c.name, "passed": c.passed, "detail": c.detail} for c in d.checks],
                "ref_price": d.ref_price, "stop": d.sl, "rr": self.s.rr, "score": d.score}

    def _reconcile(self, req: OrderRequest, t_send: float, why: str):
        """Outcome unknown/unconfirmed: look at the terminal. Found -> confirmed fill (actual volume/price). Not found -> halt, require manual review.
        Never re-sends the order."""
        from .broker.base import OrderResult
        for _ in range(5):
            time.sleep(self._flatten_pause if self._flatten_pause < 0.4 else 0.4)
            try:
                for p in self.broker.positions():
                    if p.symbol == req.symbol and p.magic == req.magic and p.comment == req.comment[:31] and p.side == req.side:
                        self.log("WARN", f"Unknown order result reconciled: position {p.ticket} exists ({why})")
                        st = "FILLED" if p.volume + 1e-9 >= req.volume else "PARTIAL"
                        return OrderResult(True, 10009, f"reconciled: {why}", p.ticket, p.price_open, p.volume, status=st, requested_volume=req.volume)
            except Exception:
                pass
        self.halts["order_unconfirmed"] = f"Order result unknown for {req.symbol} ({why}) and no position found - verify in the terminal, then clear"
        self.log("CRITICAL", self.halts["order_unconfirmed"])
        return OrderResult(False, -2, "result unknown, not retried", status="UNKNOWN", requested_volume=req.volume)

    # ------------------------------------------------------------------ position management
    def _manage(self, acct: Account):
        s = self.s
        if self.conn != "CONNECTED":
            return
        tfm = TF_MINUTES[s.timeframe]
        try:
            hedge.run(self, acct)
        except Exception as e:                                  # hedging must never break normal management
            self.log("ERROR", f"Hedge module error: {type(e).__name__}: {e}")
        for p in [p for p in self.positions if p.magic == s.order_magic and not hedge.is_hedge(p)]:
            sp = self.specs.get(p.symbol)
            tk = self.broker.tick(p.symbol)
            if not sp or not tk:
                continue
            tr = self.db.trade_get(p.ticket)
            if not tr:
                if not p.sl:
                    continue
                rd = abs(p.price_open - p.sl)
                self.db.trade_add(ticket=p.ticket, symbol=p.symbol, side=p.side, volume=p.volume, entry=p.price_open, initial_sl=p.sl, initial_tp=p.tp,
                                  risk_dist=rd, risk_money=risk.loss_per_lot(sp, rd) * p.volume, opened=p.time, ref_price=p.price_open, slippage_points=0,
                                  mode=self.mode, account=acct.login, signal_key="adopted", audit_id=0)
                tr = self.db.trade_get(p.ticket)
            c = self.cache.get(p.symbol)
            price = tk.bid if p.side == "BUY" else tk.ask
            new_sl, why = risk.new_sl_for_management(s, p.side, p.price_open, p.sl, price, tr["risk_dist"], c["atr"] if c else None, sp, tk.ask - tk.bid)
            if new_sl is not None:
                r = self.broker.modify_sltp(p.ticket, new_sl, p.tp)
                self.db.audit(p.symbol, s.timeframe, "", p.side, "MANAGE", r.ok, f"SL {p.sl} -> {new_sl}: {why}" + ("" if r.ok else f" FAILED {r.message}"), {"ticket": p.ticket})
            close_why = ""
            if s.trend_exit_enabled and c and self._trend_checked.get(p.ticket) != c["bar"]:
                self._trend_checked[p.ticket] = c["bar"]
                if c["bar_end"] > p.time and trend_exit(c["feat"], len(c["feat"]) - 1, p.side):
                    close_why = "candle closed back through slow EMA against the position"
            if s.max_bars_in_trade and (self.server_now() - p.time) >= s.max_bars_in_trade * tfm * 60:
                close_why = close_why or f"time stop after {s.max_bars_in_trade} bars"
            if close_why:
                r = self.broker.close_position(p.ticket)
                self.db.audit(p.symbol, s.timeframe, "", p.side, "MANAGE", r.ok, f"Closed: {close_why}" + ("" if r.ok else f" FAILED {r.message}"), {"ticket": p.ticket})

    # ------------------------------------------------------------------ chart (read-only view; uses the same features/decision code as the scanner)
    def chart_data(self, symbol: str, bars: int = 150) -> dict:
        s = self.s
        tf = TF_MINUTES[s.timeframe]
        mm = TF_MINUTES[s.mtf_timeframe]
        if self.conn != "CONNECTED":
            raise BrokerError("Not connected to the terminal")
        if not self.specs:
            self.universe()
        sp = self.specs.get(symbol)
        if not sp:
            raise BrokerError(f"Unknown symbol {symbol}")
        raw_prim = self.broker.rates(symbol, tf, max(s.bars_primary, bars + 250))
        prim = self._closed(raw_prim, tf)
        h1 = self._closed(self.broker.rates(symbol, 60, 300), 60)
        mtf = self._closed(self.broker.rates(symbol, mm, 300), mm)
        d1 = self.broker.rates(symbol, 1440, s.adr_days + 15)       # day in progress kept as a key only (see _scan_symbol)
        if prim.empty or len(prim) < 60:
            raise BrokerError("Not enough completed candles to draw a chart")
        f = build_features(prim, h1, mtf, d1, tf, mm, s)
        n = min(int(bars), len(f))
        start = len(f) - n
        num = lambda v: None if pd.isna(v) else float(v)
        candles, markers = [], []
        for i in range(start, len(f)):
            r = f.iloc[i]
            candles.append({"t": int(self._bar_epoch(r["time"])), "o": float(r["open"]), "h": float(r["high"]), "l": float(r["low"]), "c": float(r["close"]),
                            "v": float(r["volume"]), "ema_f": num(r["ema_f"]), "ema_s": num(r["ema_s"]), "ema_l": num(r["ema_l"]), "sma": num(r["sma"])})
            if bool(r["bull_engulf"]) or bool(r["bear_engulf"]):
                dcs = evaluate_bar(f, i, s, symbol, sp.digits)
                side = "BUY" if bool(r["bull_engulf"]) else "SELL"
                if not bool(r["vol_ok"]):
                    kind = "ENGULF_NO_VOLUME"
                else:
                    kind = f"{dcs.side}_{'ACCEPTED' if dcs.accepted else 'REJECTED'}"
                markers.append({"i": i - start, "side": side, "kind": kind, "note": dcs.summary})
        last = f.iloc[-1]
        levels = {k: num(last[k]) for k in ("P", "R1", "R2", "S1", "S2", "pd_hi", "pd_lo", "day_hi", "day_lo")}
        tk = self.broker.tick(symbol)
        forming = self._forming_candle(raw_prim, prim)
        return {"symbol": symbol, "timeframe": s.timeframe, "digits": sp.digits, "forming": forming, "candles": candles, "markers": markers, "levels": levels,
                "adr": num(last["adr"]), "range_used_pct": None if pd.isna(last["range_used"]) else round(float(last["range_used"]) * 100),
                "tick": {"bid": tk.bid, "ask": tk.ask} if tk else None, "trade_mode": sp.trade_mode,
                "note": "Indicators and markers use closed candles only. Markers: engulfing candles (green/red = accepted setup, hollow = engulfing but rejected, grey = volume rule failed)."}

    def _forming_candle(self, raw: pd.DataFrame, closed: pd.DataFrame) -> Optional[dict]:
        """The candle still being built (display only: it is NEVER used for signals - those wait for the close)."""
        if raw is None or len(raw) <= len(closed):
            return None
        r = raw.iloc[-1]
        return {"t": int(self._bar_epoch(r["time"])), "o": float(r["open"]), "h": float(r["high"]), "l": float(r["low"]), "c": float(r["close"]), "v": float(r["volume"])}

    def chart_live(self, symbol: str) -> dict:
        """Cheap, frequent poll for the chart: current tick + the forming candle straight from the terminal (no indicator work)."""
        if self.conn != "CONNECTED":
            raise BrokerError("Not connected to the terminal")
        tf = TF_MINUTES[self.s.timeframe]
        raw = self.broker.rates(symbol, tf, 2)
        closed = self._closed(raw, tf)
        tk = self.broker.tick(symbol)
        last_closed = int(self._bar_epoch(closed["time"].iloc[-1])) if len(closed) else None
        return {"symbol": symbol, "forming": self._forming_candle(raw, closed), "last_closed_t": last_closed,
                "tick": {"bid": tk.bid, "ask": tk.ask, "time": tk.time} if tk else None, "server_time": self.server_now()}

    # ------------------------------------------------------------------ views
    def history(self, days=90) -> list[dict]:
        deals = self.broker.deals(self.now_utc() - days * 86400)
        risk_map = {t["ticket"]: t["risk_money"] for t in self.db.trades_all()}
        return trades_from_deals(deals, self.s.order_magic, risk_map)

    def analytics(self) -> dict:
        return summarize(self.history(365))

    def snapshot(self) -> dict:
        a = self.account
        return {"mode": self.mode_info(), "connection": self.conn, "broker": self.broker.kind, "account": a.to_dict() if a else None,
                "halts": self.halts, "risk": self.risk_view, "settings_risk_pct": self.s.risk_pct, "settings_rr": self.s.rr, "guard": equity_guard.status(self, self.account), "settings_per_symbol": self.s.max_positions_per_symbol, "settings_multi": self.s.allow_multiple_entries, "settings_hedge": self.s.hedge_enabled, "settings_include_symbols": self.s.include_symbols, "settings_req_trend": bool(self.s.req_ema and self.s.req_mtf), "settings_entry_level": ("maximum" if (not self.s.req_ema and not self.s.req_mtf and self.s.min_confluence == 0) else "standard"), "settings_exit_mode": self.s.exit_mode, "settings_sl_pips": self.s.sl_pips, "settings_tp_pips": self.s.tp_pips, "settings_max_open": self.s.max_open_positions, "settings_daily_loss": self.s.max_daily_loss_pct, "settings_tf": self.s.timeframe,
                "scan": {"symbols": len(self.scanner), "accepted": sum(1 for r in self.scanner.values() if r.get("state") in ("ACCEPTED", "TRADED")),
                         "last_cycle_ms": round(self.last_cycle_ms), "last_cycle_at": self.last_cycle_at, "running": self.scan["running"],
                         "duration_s": self.scan["duration_s"], "progress": self.scan["progress"], "total": self.scan["total"],
                         "coverage": self.universe_report.get("label", "not scanned yet"), "complete": self.universe_report.get("complete"),
                         "tradable": self.universe_report.get("tradable"), "returned": self.universe_report.get("total_returned")},
                "positions": [p.to_dict() for p in self.positions], "last_error": self.last_error, "server_time": self.server_now()}
