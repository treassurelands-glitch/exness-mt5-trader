import pytest

from tests.conftest import make_engine
from xtrader.server import create_app

TOKEN, PORT = "tok-123", 5555


@pytest.fixture
def client(env):
    e, b = make_engine(env)
    app = create_app(e, TOKEN, PORT)
    c = app.test_client()
    orig = c.open
    c.open = lambda *a, **k: orig(*a, **{"base_url": f"http://127.0.0.1:{PORT}", **k})
    return c, e, b


H = {"X-XT-Token": TOKEN}


def test_api_requires_token(client):
    c, e, b = client
    assert c.get("/api/state").status_code == 401
    assert c.get("/api/state", headers={"X-XT-Token": "wrong"}).status_code == 401
    assert c.get("/api/state", headers=H).status_code == 200


def test_wrong_host_blocked_dns_rebinding(client):
    c, e, b = client
    r = c.get("/api/state", headers=H, base_url="http://evil.example.com")
    assert r.status_code == 403


def test_foreign_origin_blocked_and_no_cors_headers(client):
    c, e, b = client
    assert c.get("/api/state", headers={**H, "Origin": "https://evil.example"}).status_code == 403
    r = c.get("/api/state", headers={**H, "Origin": f"http://127.0.0.1:{PORT}"})
    assert r.status_code == 200 and "Access-Control-Allow-Origin" not in r.headers


def test_index_needs_token_and_injects_it(client):
    c, e, b = client
    assert c.get("/").status_code == 401
    r = c.get(f"/?t={TOKEN}")
    assert r.status_code == 200 and TOKEN.encode() in r.data and b"__XT_TOKEN__" not in r.data


def test_real_mode_endpoint_refuses_without_confirmation(client):
    c, e, b = client
    r = c.post("/api/mode", json={"mode": "REAL"}, headers=H)
    assert r.status_code == 409 and e.mode == "OFF"


def test_demo_mode_on_simulator_and_mode_visible_in_state(client):
    c, e, b = client
    assert c.post("/api/mode", json={"mode": "DEMO"}, headers=H).status_code == 200
    s = c.get("/api/state", headers=H).get_json()
    assert s["mode"]["mode"] == "DEMO" and "SIMULATOR" in s["mode"]["label"]


def test_settings_roundtrip_and_validation(client):
    c, e, b = client
    j = c.get("/api/settings", headers=H).get_json()
    assert j["settings"]["risk_pct"] == 1.0 and any(f["key"] == "risk_pct" for f in j["schema"])
    assert c.post("/api/settings", json={"risk_pct": 0.5}, headers=H).status_code == 200
    assert c.post("/api/settings", json={"risk_pct": 50}, headers=H).status_code == 422
    assert e.s.risk_pct == 0.5
    assert "ai_api_key" not in str(j)           # secrets never exposed


def test_ai_key_never_returned(client):
    c, e, b = client
    c.post("/api/ai/key", json={"key": "sk-secret-xyz"}, headers=H)
    for path in ("/api/settings", "/api/diagnostics", "/api/state"):
        assert b"sk-secret-xyz" not in c.get(path, headers=H).data


def test_audit_scanner_diagnostics_endpoints(client):
    c, e, b = client
    e.cycle()
    assert c.get("/api/scanner", headers=H).get_json()["total"] >= 1
    assert c.get("/api/audit", headers=H).status_code == 200
    d = c.get("/api/diagnostics", headers=H).get_json()
    assert d["bridge"]["bind"].startswith("127.0.0.1") and d["symbols_total"] >= 1


def test_backtest_endpoint_with_csv(client):
    import io
    from tests.helpers import synthetic_bars
    c, e, b = client
    df = synthetic_bars(8000, seed=2)
    buf = io.StringIO(); df.to_csv(buf, index=False)
    r = c.post("/api/backtest", json={"csv": buf.getvalue(), "symbol": "SYNTH"}, headers=H)
    assert r.status_code == 200
    j = r.get_json()
    assert "assumptions" in j and j["symbol"] == "SYNTH"


def test_emergency_endpoint(client):
    c, e, b = client
    r = c.post("/api/emergency_stop", json={}, headers=H)
    assert r.get_json()["halted"] and "emergency" in e.halts


def test_chart_endpoint_is_token_protected_read_only_and_closed_candles_only(client):
    import math
    c, e, b = client
    assert c.get("/api/chart?symbol=SIM_EURUSD").status_code == 401
    assert c.get("/api/chart", headers=H).status_code == 400                       # symbol required
    assert c.get("/api/chart?symbol=NOPE", headers=H).status_code == 502          # unknown symbol -> clean error
    sent = b.sent_count
    r = c.get("/api/chart?symbol=SIM_EURUSD&bars=120", headers=H)
    assert r.status_code == 200
    d = r.get_json()
    assert len(d["candles"]) == 120 and d["symbol"] == "SIM_EURUSD" and d["digits"] == 5
    tf_s = 15 * 60
    assert d["candles"][-1]["t"] + tf_s <= e.server_now(), "the still-forming candle must never be drawn"
    assert all(cd["h"] >= max(cd["o"], cd["c"]) and cd["l"] <= min(cd["o"], cd["c"]) for cd in d["candles"])
    assert d["adr"] is not None and not math.isnan(d["adr"]) and d["levels"]["P"] is not None
    assert all(0 <= m["i"] < 120 and m["kind"].split("_")[0] in ("BUY", "SELL", "ENGULF") for m in d["markers"])
    assert b.sent_count == sent, "chart must never place orders"


def test_chart_disconnected_is_a_clean_error(client):
    c, e, b = client
    e.disconnect()
    assert c.get("/api/chart?symbol=SIM_EURUSD", headers=H).status_code == 502


def test_chart_live_returns_forming_candle_and_tick_without_touching_closed_data(client):
    c, e, b = client
    assert c.get("/api/chart/live?symbol=SIM_EURUSD").status_code == 401
    assert c.get("/api/chart/live", headers=H).status_code == 400
    full = c.get("/api/chart?symbol=SIM_EURUSD&bars=60", headers=H).get_json()
    live = c.get("/api/chart/live?symbol=SIM_EURUSD", headers=H).get_json()
    tf_s = 15 * 60
    assert live["tick"]["ask"] >= live["tick"]["bid"]
    assert live["forming"] is not None and live["forming"]["t"] + tf_s > e.server_now(), "forming candle must be the unfinished one"
    assert live["forming"]["t"] == full["candles"][-1]["t"] + tf_s, "forming candle directly follows the last closed candle"
    assert live["last_closed_t"] == full["candles"][-1]["t"]
    assert full["forming"] is not None and full["forming"]["t"] == live["forming"]["t"]
    assert all(cd["t"] + tf_s <= e.server_now() for cd in full["candles"]), "closed list never contains the forming candle"
    c2 = c.get("/api/chart/live?symbol=NOPE", headers=H)
    assert c2.status_code == 502


def test_six_pairs_setting_roundtrip_via_api(client):
    c, e, b = client
    r = c.post("/api/settings", headers=H, json={"include_symbols": "XAUUSD,EURUSD,USDJPY,GBPUSD,AUDUSD,USDCAD", "include_categories": "", "max_symbols": 0})
    assert r.status_code == 200 and e.s.include_symbols.startswith("XAUUSD")
    assert c.post("/api/settings", headers=H, json={"include_symbols": ""}).status_code == 200 and e.s.include_symbols == ""


def test_events_feed_token_protected_and_long_ema_in_chart(client):
    c, e, b = client
    assert c.get("/api/events").status_code == 401
    r = c.get("/api/events?limit=5", headers=H)
    assert r.status_code == 200 and isinstance(r.get_json()["events"], list) and len(r.get_json()["events"]) <= 5
    assert c.get("/api/events?limit=abc", headers=H).status_code == 400
    d = c.get("/api/chart?symbol=SIM_EURUSD", headers=H).get_json()
    assert "ema_l" in d["candles"][-1]


def test_quick_settings_roundtrip_in_state_and_persist_to_disk(client):
    import json
    c, e, b = client
    r = c.post("/api/settings", json={"risk_pct": 0.5, "rr": 3.0, "max_open_positions": 2, "timeframe": "M30"}, headers=H)
    assert r.status_code == 200
    st = c.get("/api/state", headers=H).get_json()
    assert (st["settings_risk_pct"], st["settings_rr"], st["settings_max_open"], st["settings_tf"]) == (0.5, 3.0, 2, "M30")
    assert json.loads(e.store.path.read_text("utf-8"))["risk_pct"] == 0.5          # remembered for the next launch
    assert c.post("/api/settings", json={"risk_pct": 99}, headers=H).status_code == 422   # safety limits still enforced
    assert c.get("/api/state", headers=H).get_json()["settings_risk_pct"] == 0.5


def test_fixed_pip_mode_roundtrip_and_validation(client):
    c, e, b = client
    r = c.post("/api/settings", json={"exit_mode": "fixed_pips", "sl_pips": 30, "tp_pips": 45}, headers=H)
    assert r.status_code == 200
    st = c.get("/api/state", headers=H).get_json()
    assert (st["settings_exit_mode"], st["settings_sl_pips"], st["settings_tp_pips"]) == ("fixed_pips", 30, 45)
    assert c.post("/api/settings", json={"exit_mode": "anything"}, headers=H).status_code == 422
    assert c.post("/api/settings", json={"sl_pips": 0}, headers=H).status_code == 422


def test_entry_level_state_flag(client):
    c, e, b = client
    c.post("/api/settings", json={"req_ema": False, "req_mtf": False, "min_confluence": 0}, headers=H)
    assert c.get("/api/state", headers=H).get_json()["settings_entry_level"] == "maximum"
    c.post("/api/settings", json={"req_ema": True, "req_mtf": True, "min_confluence": 3}, headers=H)
    assert c.get("/api/state", headers=H).get_json()["settings_entry_level"] == "standard"


def test_manual_order_endpoint_requires_token_and_confirmation(client):
    c, e, b = client
    assert c.post("/api/manual_order", json={"symbol": "SIM_EURUSD", "side": "BUY", "confirm": True}).status_code == 401
    assert c.post("/api/manual_order", json={"symbol": "SIM_EURUSD", "side": "BUY"}, headers=H).status_code == 400
    c.post("/api/settings", json={"max_spread_pct_of_sl": 50}, headers=H)     # simulator spreads are wide vs its ATR
    r = c.post("/api/manual_order", json={"symbol": "SIM_EURUSD", "side": "BUY", "confirm": True}, headers=H)
    assert r.status_code == 200 and r.get_json()["ok"]


def test_hedge_settings_validated_and_exposed(client):
    c, e, b = client
    assert c.post("/api/settings", json={"hedge_ratio": 2.0}, headers=H).status_code == 422
    assert c.post("/api/settings", json={"hedge_trigger_mode": "bogus"}, headers=H).status_code == 422
    assert c.post("/api/settings", json={"hedge_enabled": True, "hedge_ratio": 0.5, "hedge_trail_pips": 12}, headers=H).status_code == 200
    assert c.get("/api/state", headers=H).get_json()["settings_hedge"] is True


def test_multi_trade_settings_roundtrip_and_ranges(client):
    c, e, b = client
    assert c.post("/api/settings", json={"max_positions_per_symbol": 51}, headers=H).status_code == 422
    assert c.post("/api/settings", json={"max_positions_per_symbol": 12, "allow_multiple_entries": True, "max_auto_positions": 8,
                                         "max_manual_positions": 4, "max_hedge_positions": 3, "min_entry_interval_s": 10}, headers=H).status_code == 200
    st = c.get("/api/state", headers=H).get_json()
    assert st["settings_per_symbol"] == 12 and st["settings_multi"] is True


def test_equity_guard_endpoints_and_state(client):
    c, e, b = client
    assert c.get("/api/equity_guard").status_code == 401
    assert c.post("/api/settings", json={"equity_goal_enabled": True, "equity_goal_type": "fixed", "equity_goal_value": 25}, headers=H).status_code == 200
    e.cycle()
    s = c.get("/api/equity_guard", headers=H).get_json()
    assert s["goal"]["enabled"] and s["goal"]["start"] is not None and s["goal"]["target"] == round(s["goal"]["start"] + 25, 2) and s["lock"] is None
    assert c.post("/api/equity_guard/reset", json={"confirm": "ACKNOWLEDGE"}, headers=H).status_code == 409      # nothing to reset
    assert c.post("/api/equity_guard/recapture", json={"which": "goal"}, headers=H).status_code == 400            # needs confirm
    assert c.post("/api/equity_guard/recapture", json={"which": "goal", "confirm": True}, headers=H).status_code == 200
    assert "guard" in c.get("/api/state", headers=H).get_json()
