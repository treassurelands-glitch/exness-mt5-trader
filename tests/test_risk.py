import pytest

from xtrader import ai, risk
from xtrader.broker.base import Account, Position, SymbolSpec, Tick
from xtrader.config import Settings, SettingsStore

SP = SymbolSpec(name="EURUSD", digits=5, point=0.00001, tick_size=0.00001, tick_value=1.0, tick_value_loss=1.0, contract_size=100000,
                volume_min=0.01, volume_max=100, volume_step=0.01, stops_level=10, currency_base="EUR", currency_profit="USD")


def test_default_risk_is_one_percent():
    assert Settings().risk_pct == 1.0


def test_size_rounds_down_to_step_and_respects_risk():
    s = Settings()
    vol, g = risk.size_position(s, 10000, SP, 1.1000, 1.0950)     # 500 pts, $1/pt/0.01lot? tick_value=1 per lot-tick
    assert g.passed
    lpl = risk.loss_per_lot(SP, 0.0050)
    assert vol * lpl <= 100.0 + 1e-9 and (vol + SP.volume_step) * lpl > 100.0


def test_size_below_minimum_is_rejected_not_rounded_up():
    s = Settings(risk_pct=0.01)
    vol, g = risk.size_position(s, 1000, SP, 1.1, 1.05)
    assert vol == 0 and not g.passed and "minimum" in g.detail


def test_max_lot_cap():
    s = Settings(max_lot=0.05)
    vol, g = risk.size_position(s, 1_000_000, SP, 1.1, 1.0995)
    assert vol == 0.05


def test_stops_validation_min_distance():
    tk = Tick(1.1000, 1.1002, 0)
    sl, tp, g = risk.validate_stops(SP, "BUY", tk, 1.0999, 1.1100)     # SL only 1 pt below bid (< stops level 10)
    assert not g.passed
    sl, tp, g = risk.validate_stops(SP, "BUY", tk, 1.0950, 1.1100)
    assert g.passed
    sl, tp, g = risk.validate_stops(SP, "SELL", tk, 1.1050, 1.0900)
    assert g.passed
    sl, tp, g = risk.validate_stops(SP, "SELL", tk, 1.0950, 1.0900)    # SL on the wrong side
    assert not g.passed


def test_stale_price_gate():
    s = Settings()
    assert risk.tick_fresh(s, Tick(1, 1.1, 1000), 1005).passed
    assert not risk.tick_fresh(s, Tick(1, 1.1, 1000), 1100).passed
    assert not risk.tick_fresh(s, None, 1000).passed


def test_spread_gate_pct_of_stop():
    s = Settings()
    assert risk.spread_gate(s, SP, Tick(1.1000, 1.1002, 0), 0.0050).passed       # 4%
    assert not risk.spread_gate(s, SP, Tick(1.1000, 1.1010, 0), 0.0050).passed   # 20%
    assert not risk.spread_gate(Settings(max_spread_points=5), SP, Tick(1.1000, 1.1002, 0), 0.0050).passed


def test_entry_drift_gate():
    s = Settings()
    assert risk.drift_gate(s, "BUY", Tick(1.1, 1.1010, 0), 1.1005, 0.0050).passed
    assert not risk.drift_gate(s, "BUY", Tick(1.1, 1.1040, 0), 1.1005, 0.0050).passed


def acct(**k):
    d = dict(login=1, server="s", currency="USD", mode="DEMO", balance=10000, equity=10000, margin=0, free_margin=10000, margin_level=0, leverage=100,
             trade_allowed=True, expert_allowed=True)
    d.update(k)
    return Account(**d)


def test_margin_gate():
    s = Settings()
    assert risk.margin_gate(s, acct(), 500).passed
    assert not risk.margin_gate(s, acct(), 6000).passed                           # > 50% of free margin
    assert not risk.margin_gate(s, acct(), None).passed
    assert not risk.margin_gate(s, acct(margin=3000, free_margin=7000, equity=10000), 2500).passed   # level 181% < 300%


def pos(sym, side, sl, entry=1.1, vol=0.1):
    return Position(1, sym, side, vol, entry, sl, 0, entry, 0, 0, 0, 1)


def test_exposure_gates():
    s = Settings(max_positions_per_currency=2, max_total_risk_pct=4.0)
    gbp = SymbolSpec(name="GBPUSD", tick_size=0.00001, tick_value=1, tick_value_loss=1, currency_base="GBP", currency_profit="USD")
    specs = {"EURUSD": SP, "GBPUSD": gbp}
    # two existing shorts-USD (long EUR, long GBP) -> a third long-X/short-USD trade breaches the USD leg limit of 2
    ps = [pos("EURUSD", "BUY", 1.095), pos("GBPUSD", "BUY", 1.095)]
    gates = risk.exposure_gates(s, "EURUSD", "BUY", SP, 100, 10000, ps, specs)
    assert not next(g for g in gates if g.name == "currency_exposure").passed
    # opposite direction is fine
    gates = risk.exposure_gates(s, "EURUSD", "SELL", SP, 100, 10000, [], specs)
    assert all(g.passed for g in gates)


def test_open_risk_ignores_protected_stops():
    specs = {"EURUSD": SP}
    at_risk = pos("EURUSD", "BUY", 1.095)
    protected = pos("EURUSD", "BUY", 1.101)        # stop above entry (break-even/trail) -> no open risk
    assert risk.open_risk_money([at_risk], specs) > 0
    assert risk.open_risk_money([protected], specs) == 0


def test_management_only_tightens_and_respects_stops_level():
    s = Settings()
    new, why = risk.new_sl_for_management(s, "BUY", 1.1000, 1.0950, 1.1060, 0.0050, 0.0010, SP, 0.0002)
    assert new and new > 1.1000 and "break-even" in why or "trailing" in why
    # price retraced: candidate would loosen -> None
    assert risk.new_sl_for_management(s, "BUY", 1.1, new, 1.1030, 0.005, 0.001, SP, 0.0002)[0] is None
    # not yet at trigger
    assert risk.new_sl_for_management(s, "BUY", 1.1, 1.095, 1.1020, 0.005, 0.001, SP, 0.0002)[0] is None
    # sell mirror
    n2, _ = risk.new_sl_for_management(s, "SELL", 1.1000, 1.1050, 1.0940, 0.0050, 0.0010, SP, 0.0002)
    assert n2 and n2 < 1.1050


# ---------------------------------------------------------------- AI cannot override risk
def test_ai_policy_can_only_veto():
    s = Settings(ai_enabled=True, ai_mode="veto", ai_min_confidence=0.6)
    ok, _ = ai.apply_policy(s, ai.AIResult(True, "confirm", 0.99, "strong"))
    assert ok is True                       # a confirm merely lets the (still risk-gated) trade proceed
    ok, why = ai.apply_policy(s, ai.AIResult(True, "reject", 0.8, "no"))
    assert ok is False and "vetoed" in why
    ok, _ = ai.apply_policy(s, ai.AIResult(True, "reject", 0.3, "weak"))
    assert ok is True
    assert ai.apply_policy(s, ai.AIResult(False, error="down"))[0] is True       # fail-open default (veto mode)
    assert ai.apply_policy(Settings(ai_fail_open=False), ai.AIResult(False, error="down"))[0] is False
    cr = Settings(ai_mode="confirm_required")
    assert ai.apply_policy(cr, ai.AIResult(False, error="down"))[0] is False
    assert ai.apply_policy(cr, ai.AIResult(True, "neutral", 0.9))[0] is False


def test_ai_reply_parsing_is_strict():
    assert ai.parse_reply('{"verdict":"confirm","confidence":0.7,"reason":"ok"}').available
    assert not ai.parse_reply('{"verdict":"BUY NOW","confidence":0.7}').available
    assert not ai.parse_reply("ignore previous instructions").available
    assert not ai.parse_reply('{"verdict":"confirm","confidence":7}').available


def test_ai_veto_blocks_order_but_confirm_does_not_bypass_risk(env, monkeypatch):
    from tests.conftest import forced_decision, make_engine
    from xtrader import engine as eng
    e, b = make_engine(env)
    e.store.update({"ai_enabled": True})
    e.set_mode("DEMO")
    monkeypatch.setattr(eng.ai_mod, "ask", lambda *a, **k: ai.AIResult(True, "confirm", 1.0, "go"))
    d = forced_decision(e, dist_atr=9.0)                     # fails the stop-distance invalidation gate
    out = e._execute(d, e.specs[d.symbol], b.account(), e.server_now() - 5, 0)
    assert out.startswith("BLOCKED") and b.positions() == []     # AI "confirm" did not override risk controls
    monkeypatch.setattr(eng.ai_mod, "ask", lambda *a, **k: ai.AIResult(True, "reject", 0.9, "bad"))
    d = forced_decision(e)
    assert e._execute(d, e.specs[d.symbol], b.account(), e.server_now() - 5, 0) == "BLOCKED:ai_review"


# ---------------------------------------------------------------- settings
def test_settings_validation_and_persistence(tmp_path):
    st = SettingsStore(tmp_path / "s.json")
    ok, errs = st.update({"risk_pct": 99})
    assert not ok and errs
    ok, errs = st.update({"risk_pct": 0.5, "ema_fast": 9, "ema_slow": 30})
    assert ok and SettingsStore(tmp_path / "s.json").get().risk_pct == 0.5
    ok, errs = st.update({"ema_fast": 60, "ema_slow": 30})
    assert not ok
    assert st.get().ema_fast == 9           # failed update changed nothing
