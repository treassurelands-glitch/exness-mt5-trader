"""Pressing Auto Trade ON acts at once on a signal already accepted for the latest closed candle. SIMULATOR only."""
from tests.conftest import make_engine, forced_decision


def _seed(e):
    d = forced_decision(e)
    e.cache["SIM_EURUSD"] = {"bar": "x", "feat": None, "atr": d.atr, "decision": d, "bar_end": 10 ** 12}
    calls = []
    e._execute = lambda dd, sp, acct, be, aid, manual=False: (calls.append(dd.symbol) or "FILLED")
    return calls


def test_arming_acts_once_on_the_current_accepted_signal(env):
    e, b = make_engine(env)
    calls = _seed(e)
    e.cycle()
    assert calls == []                     # analysis only: nothing is executed
    e.set_mode("DEMO")
    e.cycle()
    assert calls == ["SIM_EURUSD"]         # acted on immediately after arming
    e.cycle()
    assert calls == ["SIM_EURUSD"]         # one pass only; no repeat on the same candle
    assert e._arm_pass is False


def test_arm_pass_does_not_run_while_off(env):
    e, b = make_engine(env)
    calls = _seed(e)
    e._arm_pass = True
    e.cycle()
    assert calls == [] and e._arm_pass is False
