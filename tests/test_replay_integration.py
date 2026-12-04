"""End-to-end replay: the REAL engine pipeline (features -> strategy -> gates -> execution -> management) is driven candle by
candle over synthetic simulator history. Nothing is monkeypatched in the engine. Counts are checked for integrity only -
profitability of synthetic data means nothing and is not asserted."""
import pandas as pd
import pytest

from xtrader.broker.sim_broker import SimBroker
from xtrader.config import SettingsStore
from xtrader.db import DB
from xtrader.engine import Engine
from xtrader.secrets_store import Secrets


class ReplayBroker(SimBroker):
    """Serves history only up to a cursor (the 'present'), so the engine sees a growing market."""
    def __init__(self, **k):
        super().__init__(**k)
        self.cursor = None
        self.now = 0.0

    def _advance(self, name):
        pass

    def rates(self, symbol, tf_minutes, count):
        m = self.m1[symbol]
        m = m[m["time"] <= self.cursor]
        r = m.set_index("time").resample(f"{tf_minutes}min", label="left", closed="left").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna().reset_index()
        return r.tail(count).reset_index(drop=True)

    def tick(self, symbol):
        from xtrader.broker.base import Tick
        sp = self.specs[symbol]
        m = self.m1[symbol]
        px = float(m[m["time"] <= self.cursor]["close"].iloc[-1])
        half = sp.spread_points * sp.point / 2
        return Tick(round(px - half, sp.digits), round(px + half, sp.digits), self.now)


@pytest.mark.slow
def test_replay_pipeline_integrity(tmp_path, monkeypatch):
    monkeypatch.setenv("XTRADER_HOME", str(tmp_path))
    store = SettingsStore(tmp_path / "s.json")
    ok, errs = store.update({"include_symbols": "SIM_EURUSD,SIM_XAUUSD", "min_confluence": 0, "req_ema": False, "req_mtf": False,
                             "engulf_vol_lookback": 2, "max_signal_age_bars": 1.0, "max_sl_adr_frac": 2.0, "max_sl_atr": 6.0,
                             "max_spread_pct_of_sl": 60, "max_trades_per_day": 50, "scan_interval_s": 1, "max_tick_age_s": 60,
                             "max_entry_drift_r": 2.0, "max_daily_loss_pct": 50, "max_drawdown_pct": 80, "max_total_risk_pct": 20,
                             "max_positions_per_currency": 10, "max_open_positions": 10})
    assert ok, errs
    b = ReplayBroker(seed=5, history_days=14)
    db = DB(tmp_path / "t.db")
    e = Engine(b, store, db, Secrets())
    e.connect()
    start = b.m1["SIM_EURUSD"]["time"].iloc[-1] - pd.Timedelta(days=5)
    b.cursor = start
    e.clock = lambda: b.now
    e.set_mode("DEMO")

    def epoch(ts):
        return float((ts - pd.Timestamp("1970-01-01")).total_seconds())

    end = b.m1["SIM_EURUSD"]["time"].iloc[-1] - pd.Timedelta(minutes=30)
    t = start
    cycles = 0
    while t < end:
        b.cursor = t
        b.now = epoch(t) + 5          # 5 seconds after a candle boundary
        e.cycle()
        cycles += 1
        t += pd.Timedelta(minutes=15)
    assert cycles > 400
    assert e.last_error == "" or "health" not in e.last_error
    errs = [x for x in db.events(1000) if x["level"] == "ERROR"]
    assert not errs, errs[:3]

    audits = db.audit_list(limit=1000)
    orders = [a for a in audits if a["kind"] == "ORDER" and a["accepted"]]
    setups = [a for a in audits if a["kind"] == "SETUP"]
    assert setups, "pipeline produced no audited setups"
    trades = db.trades_all()
    assert len(trades) == len(orders)
    keys = [t_["signal_key"] for t_ in trades]
    assert len(keys) == len(set(keys)), "duplicate order for the same candle signal"
    for tr in trades:
        assert tr["initial_sl"] and tr["initial_tp"]
        if tr["side"] == "BUY":
            assert tr["initial_sl"] < tr["entry"] < tr["initial_tp"]
        else:
            assert tr["initial_tp"] < tr["entry"] < tr["initial_sl"]
        assert tr["risk_money"] <= 10_000 * 0.0105 * 1.5      # never far above the 1% budget (slippage/rounding margin)
    for a in audits:
        assert a["summary"]
    # every rejected order attempt explains itself with at least one failed gate
    for a in [x for x in audits if x["kind"] == "ORDER" and not x["accepted"]][:50]:
        d = db.audit_get(a["id"])["detail"]
        assert any(not g["passed"] for g in d["gates"])
    print(f"\nreplay: cycles={cycles} setups={len(setups)} orders={len(orders)} "
          f"manage_actions={len([a for a in audits if a['kind'] == 'MANAGE'])} deals={len(b._deals)}")
