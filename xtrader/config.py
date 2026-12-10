"""User-configurable settings, persisted as JSON. The schema drives the Settings UI.

Account mode (OFF / DEMO / REAL) is deliberately NOT a persisted setting: every launch starts in
OFF (scan-and-audit only) so REAL execution can never be re-enabled silently by a saved file.
"""
from __future__ import annotations

import json
import os
import pathlib
import threading
from dataclasses import dataclass, field, fields, asdict

TF_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}


def data_dir() -> pathlib.Path:
    override = os.environ.get("XTRADER_HOME")
    if override:
        p = pathlib.Path(override)
    else:
        base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
        p = pathlib.Path(base) / "ExnessTrader"
    p.mkdir(parents=True, exist_ok=True)
    return p


def F(default, group, label, help="", **kw):
    return field(default=default, metadata=dict(group=group, label=label, help=help, **kw))


@dataclass
class Settings:
    # ---- Risk -------------------------------------------------------------------------
    risk_pct: float = F(1.0, "Risk", "Risk per trade (%)", "Share of equity risked if the stop loss is hit.", min=0.01, max=5.0, step=0.01)
    risk_basis: str = F("equity", "Risk", "Risk basis", "Capital the percentage is applied to.", choices=["equity", "balance"])
    max_open_positions: int = F(5, "Risk", "Max open positions", min=1, max=100)
    max_positions_per_symbol: int = F(1, "Risk", "Max trades per symbol", "Counts MANUAL and AUTO trades on one instrument (hedges are limited separately). With 'Allow multiple entries' OFF, AUTO is held to 1 per symbol regardless.", min=1, max=50)
    allow_multiple_entries: bool = F(False, "Risk", "Allow multiple entries", "ON: the autonomous strategy may open further positions on a symbol when new qualifying signals appear, up to the per-symbol limit. OFF: one AUTO position per symbol.")
    min_entry_interval_s: int = F(45, "Risk", "Minimum seconds between AUTO entries on one symbol", "Applies when 'Allow multiple entries' is ON.", min=0, max=86400)
    max_auto_positions: int = F(5, "Risk", "Max AUTO trades", "Autonomous strategy entries only (hedges are not counted here). Total limit above still applies.", min=1, max=100)
    max_manual_positions: int = F(5, "Risk", "Max MANUAL trades", "Trades placed with the BUY/SELL buttons. Total limit above still applies.", min=1, max=100)
    max_hedge_positions: int = F(5, "Risk", "Max HEDGE trades", "Hedges still count toward the total limit, margin and exposure.", min=1, max=100)
    max_positions_per_currency: int = F(2, "Risk", "Max same-direction positions per currency", "Limits correlated exposure (e.g. several long-EUR trades).", min=1, max=20)
    max_total_risk_pct: float = F(4.0, "Risk", "Max total open risk (%)", "Sum of risk of all open positions (stops at/behind entry count as zero).", min=0.1, max=50, step=0.1)
    max_lot: float = F(0.0, "Risk", "Max lot per order (0 = broker max)", min=0, max=1000, step=0.01)
    max_daily_loss_pct: float = F(3.0, "Risk", "Daily loss limit (%)", "Realised + floating loss today that locks new entries until the next day.", min=0.1, max=50, step=0.1)
    equity_goal_enabled: bool = F(False, "Risk", "Enable Equity Goal (profit target kill-switch)", "When the account's actual MT5 equity reaches the target: autonomous trading is switched off, new orders are blocked, ALL positions on the connected account are closed and verified, and trading stays locked until you acknowledge and reset.")
    equity_goal_type: str = F("fixed", "Risk", "Goal: target profit type", choices=["fixed", "percent"])
    equity_goal_value: float = F(50.0, "Risk", "Goal: target profit (account currency or %)", "Fixed amount or percentage of the starting equity, depending on the type above.", min=0.01, max=1000000000, step=0.5)
    equity_protect_enabled: bool = F(False, "Risk", "Enable Equity Protection (loss kill-switch)", "When actual MT5 equity falls to the stop threshold: same lock-and-close action as the goal.")
    equity_protect_type: str = F("percent", "Risk", "Protection: maximum equity drawdown type", choices=["percent", "fixed"])
    equity_protect_value: float = F(10.0, "Risk", "Protection: maximum equity drawdown (% or account currency)", "Measured from the equity recorded when protection was activated.", min=0.01, max=1000000000, step=0.5)
    max_drawdown_pct: float = F(10.0, "Risk", "Max drawdown from peak equity (%)", "Locks trading until you manually reset.", min=0.5, max=90, step=0.5)
    max_trades_per_day: int = F(10, "Risk", "Max new trades per day", min=1, max=500)
    close_on_daily_loss: bool = F(False, "Risk", "Close all positions when daily loss limit hits")
    min_margin_level_pct: float = F(300.0, "Risk", "Min margin level after entry (%)", min=100, max=10000, step=10)
    max_margin_use_pct: float = F(50.0, "Risk", "Max share of free margin one trade may use (%)", min=1, max=100, step=1)
    # ---- Execution safeguards ------------------------------------------------------------
    max_spread_pct_of_sl: float = F(15.0, "Execution", "Max spread (% of stop distance)", min=1, max=100, step=1)
    max_spread_points: int = F(0, "Execution", "Max spread in points (0 = off)", min=0, max=100000)
    max_tick_age_s: int = F(10, "Execution", "Max tick age (s) - stale price guard", min=1, max=300)
    max_slippage_points: int = F(20, "Execution", "Max slippage / deviation (points)", min=0, max=5000)
    max_entry_drift_r: float = F(0.25, "Execution", "Max price drift since signal (R)", "Reject if price already ran this far from the signal candle close.", min=0.0, max=2.0, step=0.05)
    max_signal_age_bars: float = F(0.5, "Execution", "Max signal age (fraction of a candle)", "Do not trade a signal older than this after its candle closed.", min=0.05, max=3.0, step=0.05)
    server_utc_offset_hours: float = F(0.0, "Execution", "Broker server UTC offset (h)", "Exness servers run on UTC (0).", min=-12, max=14, step=0.5)
    order_magic: int = F(52603, "Execution", "Order magic number", "Identifies this app's orders.", min=1, max=2147483647)
    flatten_on_emergency: bool = F(True, "Execution", "Emergency stop closes this app's positions")
    # ---- Entries / exits -----------------------------------------------------------------
    hedge_enabled: bool = F(False, "Hedging", "Controlled hedging (OFF by default)", "When ON and the account is in MT5 HEDGING mode, one opposite order is opened if a trade of this bot falls into the loss distance below. Max 1 hedge per trade. A hedge locks a loss in place; it does not remove risk and costs spread twice.")
    hedge_trigger_mode: str = F("atr", "Hedging", "Hedge trigger measured in", "atr: multiples of ATR; pips: fixed pips of floating loss", choices=["atr", "pips"])
    hedge_trigger_atr: float = F(1.5, "Hedging", "Trigger: floating loss (x ATR)", "Used when trigger mode is atr (ATR period from Exits).", min=0.2, max=10, step=0.1)
    hedge_trigger_pips: float = F(30.0, "Hedging", "Trigger: floating loss (pips)", "Used when trigger mode is pips.", min=1, max=100000, step=1)
    hedge_ratio: float = F(1.0, "Hedging", "Hedge size / initial size", "1.0 = full lock, 0.5 = half. Never above 1.0 and never multiplied (no martingale).", min=0.1, max=1.0, step=0.05)
    hedge_basket_target_money: float = F(10.0, "Hedging", "Basket exit: net profit (account currency)", "Close the trade and its hedge together when their combined profit, including swap and commission, reaches this amount.", min=0.1, max=1000000, step=0.5)
    hedge_trail_pips: float = F(15.0, "Hedging", "Hedge trailing stop (pips)", "Trails behind price once the hedge is in profit by this distance.", min=1, max=100000, step=1)
    hedge_max_spread_points: float = F(25.0, "Hedging", "No hedge if spread above (points)", "Avoids opening a hedge during rollover spread spikes.", min=1, max=100000, step=1)
    hedge_equity_stop_pct: float = F(5.0, "Hedging", "Emergency equity stop (% of balance)", "While hedging is ON: if equity falls this far below balance, all of this bot's trades are closed and trading is halted (Emergency Stop).", min=0.5, max=50, step=0.5)
    exit_mode: str = F("structure", "Exits", "Stop-loss / take-profit mode", "structure: stop beyond the pattern, take-profit as an R multiple. fixed_pips: your own pip distances (stop-distance ATR/ADR safety checks still apply).", choices=["structure", "fixed_pips"])
    sl_pips: float = F(25.0, "Exits", "Fixed stop loss (pips)", "Used only in fixed_pips mode. 1 pip = 0.0001 (0.01 on 3-digit JPY pairs; the smallest price step on 2-digit instruments).", min=0.5, max=100000, step=0.5)
    tp_pips: float = F(25.0, "Exits", "Fixed take profit (pips)", "Used only in fixed_pips mode.", min=0.5, max=100000, step=0.5)
    rr: float = F(2.0, "Exits", "Take-profit (R multiple)", min=0.5, max=10, step=0.1)
    atr_period: int = F(14, "Exits", "ATR period", min=2, max=100)
    sl_buffer_atr: float = F(0.1, "Exits", "Stop buffer beyond pattern (x ATR)", min=0, max=2, step=0.05)
    min_sl_atr: float = F(0.5, "Exits", "Min stop distance (x ATR)", min=0.1, max=5, step=0.05)
    max_sl_atr: float = F(3.0, "Exits", "Max stop distance (x ATR) - wider setups are rejected", min=0.5, max=10, step=0.1)
    max_sl_adr_frac: float = F(0.5, "Exits", "Max stop distance (fraction of ADR)", min=0.05, max=2, step=0.05)
    be_enabled: bool = F(True, "Exits", "Break-even enabled")
    be_trigger_r: float = F(1.0, "Exits", "Break-even trigger (R)", min=0.2, max=5, step=0.1)
    be_offset_points: int = F(0, "Exits", "Break-even offset (points beyond entry+spread)", min=0, max=10000)
    trail_enabled: bool = F(True, "Exits", "Trailing stop enabled")
    trail_start_r: float = F(1.5, "Exits", "Trailing starts at (R)", min=0.2, max=10, step=0.1)
    trail_atr_mult: float = F(2.0, "Exits", "Trailing distance (x ATR)", min=0.2, max=10, step=0.1)
    trend_exit_enabled: bool = F(True, "Exits", "Exit when a candle closes back through the slow EMA")
    max_bars_in_trade: int = F(0, "Exits", "Time stop in bars (0 = off)", min=0, max=5000)
    # ---- Strategy ------------------------------------------------------------------------
    timeframe: str = F("M15", "Strategy", "Signal timeframe", choices=["M5", "M15", "M30", "H1"])
    mtf_timeframe: str = F("H4", "Strategy", "Higher-timeframe context", choices=["H1", "H4", "D1"])
    ema_fast: int = F(21, "Strategy", "EMA fast", min=2, max=200)
    ema_slow: int = F(50, "Strategy", "EMA slow", min=3, max=400)
    ema_long: int = F(200, "Strategy", "EMA long (optional filter)", min=10, max=1000)
    use_ema_long: bool = F(False, "Strategy", "Require price beyond long EMA")
    sma_period: int = F(100, "Strategy", "SMA period", min=5, max=500)
    sma_slope_bars: int = F(5, "Strategy", "SMA slope lookback (bars)", min=1, max=100)
    engulf_vol_lookback: int = F(5, "Strategy", "Engulfing volume must exceed prior N candles", min=1, max=20)
    momentum_lookback: int = F(10, "Strategy", "Body momentum lookback (bars)", min=3, max=100)
    momentum_ratio: float = F(1.5, "Strategy", "Body momentum ratio (dominant / opposing)", min=1.0, max=10, step=0.1)
    pivot_min_room_r: float = F(1.0, "Strategy", "Min room to next hourly pivot level (R)", min=0, max=10, step=0.1)
    adr_days: int = F(14, "Strategy", "Average daily range days", min=3, max=60)
    max_range_used_pct: float = F(100.0, "Strategy", "Reject when today's range used exceeds (% of ADR)", min=20, max=300, step=5)
    box_pos_limit: float = F(0.85, "Strategy", "Daily box: do not buy above / sell below mirror (0-1)", min=0.5, max=1.0, step=0.05)
    use_ema: bool = F(True, "Strategy", "Check: EMA trend")
    use_mtf: bool = F(True, "Strategy", "Check: higher-timeframe EMA trend")
    use_sma: bool = F(True, "Strategy", "Check: SMA confirmation")
    use_pivot: bool = F(True, "Strategy", "Check: hourly pivot bias and room")
    use_momentum: bool = F(True, "Strategy", "Check: candle-body momentum")
    use_range: bool = F(True, "Strategy", "Check: daily range box / ADR")
    req_ema: bool = F(True, "Strategy", "Required: EMA trend")
    req_mtf: bool = F(True, "Strategy", "Required: higher-timeframe trend")
    req_sma: bool = F(False, "Strategy", "Required: SMA")
    req_pivot: bool = F(False, "Strategy", "Required: pivot")
    req_momentum: bool = F(False, "Strategy", "Required: momentum")
    req_range: bool = F(False, "Strategy", "Required: daily range")
    min_confluence: int = F(3, "Strategy", "Min optional checks passed (of those enabled and not required)", min=0, max=6)
    # ---- Scanner -------------------------------------------------------------------------
    scan_interval_s: int = F(5, "Scanner", "Scan cycle (s)", min=1, max=300)
    include_categories: str = F("", "Scanner", "Only categories (comma list, empty = all)", "Matched against the first path segment, e.g. Forex, Metals, Crypto, Indices.")
    exclude_symbols: str = F("", "Scanner", "Exclude symbols (comma list)", "Names may be written with or without the Exness account suffix (m, c, z, r): EURUSD matches EURUSDm.")
    include_symbols: str = F("", "Scanner", "Only these symbols (comma list, empty = all)", "Names may be written with or without the Exness account suffix (m, c, z, r): EURUSD matches EURUSDm. Use the 'My 6 pairs' button below to set the XAUUSD, EURUSD, USDJPY, GBPUSD, AUDUSD, USDCAD list.")
    max_symbols: int = F(0, "Scanner", "Max symbols scanned (0 = all tradable)", "Any non-zero value LIMITS the scan; the dashboard then shows LIMITED and never claims all markets are scanned.", min=0, max=5000)
    bars_primary: int = F(500, "Scanner", "History bars fetched per symbol", min=200, max=5000)
    # ---- External AI (optional) ----------------------------------------------------------
    ai_enabled: bool = F(False, "AI", "Enable external AI confirmation")
    ai_provider: str = F("anthropic", "AI", "Provider", choices=["anthropic", "openai-compatible"])
    ai_endpoint: str = F("https://api.anthropic.com/v1/messages", "AI", "Endpoint URL")
    ai_model: str = F("claude-sonnet-5-5", "AI", "Model name")
    ai_mode: str = F("veto", "AI", "AI role", "veto: AI may only reject. confirm_required: trade needs an explicit AI confirm.", choices=["veto", "confirm_required"])
    ai_min_confidence: float = F(0.6, "AI", "Min AI confidence to act", min=0, max=1, step=0.05)
    ai_timeout_s: int = F(20, "AI", "Timeout (s)", min=3, max=120)
    ai_fail_open: bool = F(True, "AI", "If AI is unreachable, continue on deterministic result (veto mode only)")
    # ---- Terminal ------------------------------------------------------------------------
    terminal_path: str = F("", "Terminal", "MT5 terminal64.exe path (empty = auto-detect)")

    # ------------------------------------------------------------------------------------
    @classmethod
    def schema(cls):
        out = []
        for f in fields(cls):
            m = dict(f.metadata)
            t = "bool" if f.type in (bool, "bool") else "int" if f.type in (int, "int") else "float" if f.type in (float, "float") else "str"
            out.append(dict(key=f.name, type=t, default=f.default, **m))
        return out

    def validate(self) -> list[str]:
        errs = []
        if self.ema_fast >= self.ema_slow:
            errs.append("EMA fast must be smaller than EMA slow")
        if self.max_sl_atr <= self.min_sl_atr:
            errs.append("Max stop (ATR) must exceed min stop (ATR)")
        if self.trail_start_r < self.be_trigger_r and self.trail_enabled and self.be_enabled:
            errs.append("Trailing should start at or after the break-even trigger")
        if TF_MINUTES[self.mtf_timeframe] <= TF_MINUTES[self.timeframe]:
            errs.append("Higher timeframe must be above the signal timeframe")
        if self.equity_goal_type == "percent" and self.equity_goal_value > 1000:
            errs.append("Equity goal percentage must be 1000 or less")
        if self.equity_protect_type == "percent" and self.equity_protect_value >= 100:
            errs.append("Equity protection percentage must be below 100")
        if self.risk_pct > 2:
            pass  # allowed, UI warns
        return errs

    @staticmethod
    def symbol_matches(name: str, wanted: set) -> bool:
        """Exact name, or the wanted base name plus ONE known Exness account suffix (m / c / z / r). Base name is case-insensitive; the suffix must be the exact lowercase letter.
        Deliberately not a prefix match: EURUSD must never match EURUSDT or XAUUSD247m."""
        n = name.lower()
        for w in wanted:
            w = w.lower()
            if n == w or (n.startswith(w) and name[len(w):] in ("m", "c", "z", "r")):      # suffix itself is exact lowercase, as Exness uses it
                return True
        return False

    def csv_list(self, name: str) -> list[str]:
        return [x.strip() for x in str(getattr(self, name)).split(",") if x.strip()]


class SettingsStore:
    def __init__(self, path: pathlib.Path | None = None):
        self.path = path or (data_dir() / "settings.json")
        self._lock = threading.RLock()
        self.settings = Settings()
        self.load()

    def load(self):
        with self._lock:
            if self.path.exists():
                try:
                    raw = json.loads(self.path.read_text("utf-8"))
                    self.settings, _ = self._apply(Settings(), raw)
                except Exception:
                    self.settings = Settings()

    @staticmethod
    def _apply(base: Settings, raw: dict):
        errors = []
        meta = {f.name: f for f in fields(Settings)}
        for k, v in raw.items():
            f = meta.get(k)
            if not f:
                continue
            m = f.metadata
            try:
                if f.type in (bool, "bool"):
                    v = bool(v)
                elif f.type in (int, "int"):
                    v = int(float(v))
                elif f.type in (float, "float"):
                    v = float(v)
                else:
                    v = str(v)
                if "min" in m and v < m["min"] or "max" in m and v > m["max"]:
                    errors.append(f"{m['label']}: must be between {m.get('min')} and {m.get('max')}")
                    continue
                if "choices" in m and v not in m["choices"]:
                    errors.append(f"{m['label']}: invalid choice")
                    continue
                setattr(base, k, v)
            except (TypeError, ValueError):
                errors.append(f"{m['label']}: invalid value")
        return base, errors

    def update(self, raw: dict):
        with self._lock:
            candidate = Settings(**asdict(self.settings))
            candidate, errors = self._apply(candidate, raw)
            errors += candidate.validate()
            if errors:
                return False, errors
            self.settings = candidate
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(candidate), indent=2), "utf-8")
            os.replace(tmp, self.path)
            return True, []

    def get(self) -> Settings:
        return self.settings
