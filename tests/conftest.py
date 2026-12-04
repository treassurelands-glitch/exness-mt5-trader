import pytest

from xtrader.broker.sim_broker import SimBroker
from xtrader.config import SettingsStore
from xtrader.db import DB
from xtrader.engine import Engine
from xtrader.secrets_store import Secrets
from xtrader.strategy import Decision


class FakeRealBroker(SimBroker):
    """Simulator that claims to be a REAL account - used only to test the REAL-mode confirmation gate."""
    def account(self):
        a = super().account()
        a.mode, a.login = "REAL", 123456
        return a


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XTRADER_HOME", str(tmp_path))
    store = SettingsStore(tmp_path / "settings.json")
    db = DB(tmp_path / "t.db")
    return tmp_path, store, db


def make_engine(env, broker_cls=SimBroker):
    tmp, store, db = env
    b = broker_cls(seed=1)
    e = Engine(b, store, db, Secrets())
    e.connect()
    e.cycle()          # populate specs/positions/risk view
    return e, b


def forced_decision(e, sym="SIM_EURUSD", side="BUY", dist_atr=1.0):
    """A setup that looks accepted; used to exercise execution + risk layers deterministically."""
    tk = e.broker.tick(sym)
    sp = e.specs[sym]
    atr = sp.point * 400
    ref = tk.ask if side == "BUY" else tk.bid
    sl = ref - dist_atr * atr if side == "BUY" else ref + dist_atr * atr
    return Decision(symbol=sym, timeframe=e.s.timeframe, bar_time="2024-01-01 00:00:00", side=side, accepted=True, summary="forced",
                    ref_price=ref, sl=sl, atr=atr, risk_dist_ref=abs(ref - sl), invalidation="x", exit_rules="y", score="test")
