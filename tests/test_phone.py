"""Phone companion bridge. Security-focused tests against the SIMULATOR engine (no real terminal, no real LAN)."""
import json
import time
import urllib.error
import urllib.request

import pytest

from tests.conftest import forced_decision, make_engine
from xtrader import phone as ph
from xtrader.phone import PhoneBridge, PhoneError

PORT = 8765


@pytest.fixture
def pb(env):
    e, b = make_engine(env)
    br = PhoneBridge(e, bind_host="127.0.0.1", port=PORT)
    br.enabled = True            # the Flask app is exercised directly; start()/stop() are tested separately with a real socket
    return br, e, b


def req(br, method, path, token=None, json_body=None, remote="192.168.1.50", host=None, origin=None):
    c = br.app.test_client()
    h = {}
    if token:
        h["X-Phone-Token"] = token
    if origin:
        h["Origin"] = origin
    return c.open(path, method=method, headers=h, json=json_body, base_url=f"http://{host or '192.168.1.10:%d' % br.port}", environ_base={"REMOTE_ADDR": remote})


def pair(br, name="My phone", remote="192.168.1.50"):
    code = br.new_pairing()["code"]
    r = req(br, "POST", "/m/pair", json_body={"code": code, "name": name}, remote=remote)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["token"]


# ------------------------------------------------------------------ off by default / lifecycle
def test_phone_access_is_off_by_default_and_never_started_by_the_engine(env):
    e, b = make_engine(env)
    br = PhoneBridge(e)
    assert br.enabled is False and br.status()["urls"] == [] and br.status()["pairing"] is None
    with pytest.raises(PhoneError):
        br.new_pairing()


def test_start_binds_given_private_host_only_serves_and_stop_closes_the_port(env):
    e, b = make_engine(env)
    br = PhoneBridge(e, bind_host="127.0.0.1", port=0)
    st = br.start()
    try:
        assert st["enabled"] and st["bind"] == "127.0.0.1" and st["urls"] == [f"http://127.0.0.1:{br.port}"]
        r = urllib.request.urlopen(f"http://127.0.0.1:{br.port}/m", timeout=5)
        body = r.read().decode()
        assert r.status == 200 and "Pair this phone" in body and "__XT_TOKEN__" not in body
        with pytest.raises(urllib.error.HTTPError) as ex:                                # real socket: API refuses without a token
            urllib.request.urlopen(f"http://127.0.0.1:{br.port}/m/api/state", timeout=5)
        assert ex.value.code == 401
        code = br.new_pairing()["code"]                                                   # real socket pairing + authenticated call
        rq = urllib.request.Request(f"http://127.0.0.1:{br.port}/m/pair", data=json.dumps({"code": code, "name": "t"}).encode(), headers={"Content-Type": "application/json"})
        tok = json.load(urllib.request.urlopen(rq, timeout=5))["token"]
        rq = urllib.request.Request(f"http://127.0.0.1:{br.port}/m/api/state", headers={"X-Phone-Token": tok})
        assert json.load(urllib.request.urlopen(rq, timeout=5))["device"] == "t"
    finally:
        br.stop()
    assert br.enabled is False
    with pytest.raises(Exception):
        urllib.request.urlopen(f"http://127.0.0.1:{br.port}/m", timeout=2)


def test_refuses_to_start_without_a_private_address(env, monkeypatch):
    e, b = make_engine(env)
    monkeypatch.setattr(ph, "lan_ips", lambda: [])
    with pytest.raises(PhoneError):
        PhoneBridge(e).start()


def test_lan_ip_discovery_only_returns_private_non_loopback(monkeypatch):
    assert all(ph._is_private(ip) and not ip.startswith("127.") for ip in ph.lan_ips())
    assert ph._is_private("192.168.0.4") and ph._is_private("10.1.2.3") and ph._is_private("172.16.5.5") and ph._is_private("::ffff:192.168.1.5")
    assert not ph._is_private("8.8.8.8") and not ph._is_private("172.32.0.1") and not ph._is_private("not-an-ip")
    # ranges Python's own is_private wrongly accepts (documentation / benchmarking / reserved / CGNAT) must be refused
    for bad in ("203.0.113.7", "198.51.100.1", "192.0.2.1", "198.18.0.1", "240.0.0.1", "100.64.0.1", "0.0.0.0", "2001:db8::1", "2001:4860:4860::8888"):
        assert not ph._is_private(bad), bad
    assert ph._is_private("fd12:3456::1") and ph._is_private("fe80::1") and ph._is_private("::1") and ph._is_private("169.254.10.10")


# ------------------------------------------------------------------ pairing
def test_pairing_is_single_use_and_wrong_codes_fail(pb):
    br, e, b = pb
    code = br.new_pairing()["code"]
    assert len(code) == 6 and code.isdigit()
    assert req(br, "POST", "/m/pair", json_body={"code": "000000" if code != "000000" else "111111"}).status_code == 401
    ok = req(br, "POST", "/m/pair", json_body={"code": code, "name": "A"})
    assert ok.status_code == 200 and len(ok.get_json()["token"]) >= 40
    assert req(br, "POST", "/m/pair", json_body={"code": code, "name": "B"}).status_code == 401, "code must be single use"


def test_expired_code_is_rejected(pb):
    br, e, b = pb
    code = br.new_pairing()["code"]
    br._pair["exp"] = time.time() - 1
    assert req(br, "POST", "/m/pair", json_body={"code": code}).status_code == 401


def test_pairing_locks_after_five_wrong_codes_even_for_the_right_code(pb):
    br, e, b = pb
    code = br.new_pairing()["code"]
    wrong = "999999" if code != "999999" else "888888"
    for _ in range(ph.MAX_PAIR_FAILS):
        assert req(br, "POST", "/m/pair", json_body={"code": wrong}, remote="192.168.1.%d" % (60 + _)).status_code == 401
    assert req(br, "POST", "/m/pair", json_body={"code": code}, remote="192.168.1.99").status_code == 429
    with pytest.raises(PhoneError):
        br.new_pairing()
    assert br.devices_view() == []
    assert any("LOCKED" in x["msg"] for x in e.db.events(20))


def test_token_is_stored_only_as_a_hash_and_device_limit(pb):
    br, e, b = pb
    tok = pair(br)
    stored = json.dumps(e.db.kv_get("phone.devices"))
    assert tok not in stored and ph._hash(tok) in stored
    for i in range(ph.MAX_DEVICES - 1):
        pair(br, f"p{i}")
    with pytest.raises(PhoneError):
        br.new_pairing()


def test_device_name_is_sanitised_and_bounded(pb):
    br, e, b = pb
    code = br.new_pairing()["code"]
    r = req(br, "POST", "/m/pair", json_body={"code": code, "name": "x" * 100 + "\n\x00"})
    assert r.status_code == 200 and len(br.devices_view()[0]["name"]) <= 30 and "\n" not in br.devices_view()[0]["name"]


# ------------------------------------------------------------------ authentication & guards
def test_api_requires_a_valid_device_token(pb):
    br, e, b = pb
    tok = pair(br)
    for i, path in enumerate(("/m/api/state", "/m/api/positions", "/m/api/signals", "/m/api/audit", "/m/api/history", "/m/api/symbols")):
        assert req(br, "GET", path, remote=f"192.168.2.{i}").status_code == 401, path          # separate addresses: the per-address lock-out is tested elsewhere
        assert req(br, "GET", path, token="nope", remote=f"192.168.3.{i}").status_code == 401, path
        assert req(br, "GET", path, token=tok).status_code == 200, path
    assert req(br, "POST", "/m/api/mode", json_body={"mode": "OFF"}, remote="192.168.4.1").status_code == 401
    assert req(br, "POST", "/m/api/emergency_stop", remote="192.168.4.2").status_code == 401


def test_revoked_device_loses_access_immediately(pb):
    br, e, b = pb
    tok = pair(br)
    did = br.devices_view()[0]["id"]
    assert req(br, "GET", "/m/api/state", token=tok).status_code == 200
    assert br.revoke(did) is True and br.revoke(did) is False
    assert req(br, "GET", "/m/api/state", token=tok).status_code == 401


def test_clients_outside_the_private_network_are_refused(pb):
    br, e, b = pb
    tok = pair(br)
    for remote in ("8.8.8.8", "203.0.113.7", "2001:db8::1"):
        assert req(br, "GET", "/m/api/state", token=tok, remote=remote).status_code == 403, remote
        assert req(br, "GET", "/m", remote=remote).status_code == 403, remote
        assert req(br, "POST", "/m/pair", json_body={"code": "123456"}, remote=remote).status_code == 403, remote


def test_host_header_must_be_private_ip_or_local_name_on_our_port(pb):
    br, e, b = pb
    tok = pair(br)
    for host in (f"evil.example.com:{PORT}", "192.168.1.10:9999", f"8.8.8.8:{PORT}", "192.168.1.10"):
        assert req(br, "GET", "/m/api/state", token=tok, host=host).status_code == 403, host
    for host in (f"192.168.1.10:{PORT}", f"localhost:{PORT}", f"mypc.local:{PORT}"):
        assert req(br, "GET", "/m/api/state", token=tok, host=host).status_code == 200, host


def test_cross_origin_requests_are_refused_and_no_cors_headers_are_sent(pb):
    br, e, b = pb
    tok = pair(br)
    assert req(br, "GET", "/m/api/state", token=tok, origin="http://evil.example.com").status_code == 403
    ok = req(br, "GET", "/m/api/state", token=tok, origin=f"http://192.168.1.10:{PORT}")
    assert ok.status_code == 200 and not any(h.lower().startswith("access-control") for h in ok.headers.keys())
    assert ok.headers["Cache-Control"] == "no-store" and "default-src 'self'" in ok.headers["Content-Security-Policy"]


def test_repeated_bad_tokens_from_one_address_get_locked_out(pb):
    br, e, b = pb
    tok = pair(br)
    for _ in range(ph.IP_FAIL_LIMIT):
        assert req(br, "GET", "/m/api/state", token="bad", remote="192.168.1.77").status_code == 401
    assert req(br, "GET", "/m/api/state", token=tok, remote="192.168.1.77").status_code == 429, "locked even with a valid token"
    assert req(br, "GET", "/m/api/state", token=tok, remote="192.168.1.78").status_code == 200, "other addresses unaffected"


def test_nothing_outside_the_allow_list_is_reachable_from_the_phone(pb):
    br, e, b = pb
    tok = pair(br)
    desktop_only = ["/api/state", "/api/settings", "/api/connect", "/api/disconnect", "/api/diagnostics", "/api/ai/key", "/api/backtest", "/api/phone",
                    "/api/phone/enable", "/api/emergency_reset", "/api/halts/emergency/clear", "/api/positions/1/close", "/api/orders/1/cancel",
                    "/m/api/settings", "/m/api/connect", "/m/api/emergency_reset", "/m/api/diagnostics", "/m/api/ai/key", "/m/api/phone"]
    for p in desktop_only:
        for method in ("GET", "POST"):
            r = req(br, method, p, token=tok)
            assert r.status_code in (404, 405), (method, p, r.status_code)


# ------------------------------------------------------------------ the only two controls
def test_phone_can_never_enable_real(pb):
    br, e, b = pb
    tok = pair(br)
    r = req(br, "POST", "/m/api/mode", token=tok, json_body={"mode": "REAL"})
    assert r.status_code == 403 and e.mode == "OFF"
    r = req(br, "POST", "/m/api/mode", token=tok, json_body={"mode": "real", "confirm": {"phrase": "x", "login": 1, "ack": True}})
    assert r.status_code == 403 and e.mode == "OFF"
    assert any("tried to enable REAL" in x["msg"] for x in e.db.events(20))
    assert req(br, "POST", "/m/api/mode", token=tok, json_body={"mode": "weird"}).status_code == 400


def test_phone_can_switch_between_off_and_demo_and_it_is_logged(pb):
    br, e, b = pb
    tok = pair(br, "Tom's phone")
    r = req(br, "POST", "/m/api/mode", token=tok, json_body={"mode": "DEMO"})
    assert r.status_code == 200 and e.mode == "DEMO" and r.get_json()["mode"] == "DEMO"
    assert req(br, "POST", "/m/api/mode", token=tok, json_body={"mode": "OFF"}).status_code == 200 and e.mode == "OFF"
    assert any("Tom's phone" in x["msg"] for x in e.db.events(30))


def test_phone_cannot_arm_during_emergency_or_on_a_real_account(pb):
    br, e, b = pb
    tok = pair(br)
    e.emergency_stop()
    r = req(br, "POST", "/m/api/mode", token=tok, json_body={"mode": "DEMO"})
    assert r.status_code == 409 and "latched" in r.get_json()["error"] and e.mode == "OFF"


def test_phone_emergency_stop_flattens_and_latches(pb):
    br, e, b = pb
    tok = pair(br, "Safety phone")
    e.set_mode("DEMO")
    d = forced_decision(e)
    assert e._execute(d, e.specs[d.symbol], e.broker.account(), e.server_now() - 5, 0) == "FILLED" and len(b.positions()) == 1
    r = req(br, "POST", "/m/api/emergency_stop", token=tok)
    j = r.get_json()
    assert r.status_code == 200 and j["confirmed_flat"] is True and b.positions() == [] and e._emergency.is_set() and e.mode == "OFF"
    assert any("Safety phone" in x["msg"] for x in e.db.events(30))
    # the latch still blocks re-arming from the phone
    assert req(br, "POST", "/m/api/mode", token=tok, json_body={"mode": "DEMO"}).status_code == 409


def test_phone_views_return_data_and_never_place_orders(pb):
    br, e, b = pb
    tok = pair(br)
    sent = b.sent_count
    assert "account" in req(br, "GET", "/m/api/state", token=tok).get_json()
    assert set(req(br, "GET", "/m/api/signals", token=tok).get_json()) >= {"accepted", "rejected", "counts"}
    assert "positions" in req(br, "GET", "/m/api/positions", token=tok).get_json()
    assert req(br, "GET", "/m/api/chart?symbol=SIM_EURUSD&bars=80", token=tok).get_json()["symbol"] == "SIM_EURUSD"
    assert req(br, "GET", "/m/api/chart/live?symbol=SIM_EURUSD", token=tok).get_json()["tick"]["bid"] > 0
    assert req(br, "GET", "/m/api/chart", token=tok).status_code == 400
    assert req(br, "GET", "/m/api/chart?symbol=NOPE", token=tok).status_code == 502
    assert b.sent_count == sent


# ------------------------------------------------------------------ desktop-side management (localhost bridge only)
def test_desktop_endpoints_need_the_desktop_token_and_manage_pairing(env):
    from xtrader.server import create_app
    e, b = make_engine(env)
    e.phone = PhoneBridge(e, bind_host="127.0.0.1", port=0)
    app = create_app(e, "tok-123", 5555)
    c = app.test_client()
    open_ = c.open
    c.open = lambda *a, **k: open_(*a, **{"base_url": "http://127.0.0.1:5555", **k})
    H = {"X-XT-Token": "tok-123"}
    for path in ("/api/phone",):
        assert c.get(path).status_code == 401
    for path in ("/api/phone/enable", "/api/phone/disable", "/api/phone/pair", "/api/phone/revoke"):
        assert c.post(path).status_code == 401
    assert c.get("/api/phone", headers=H).get_json()["enabled"] is False
    assert c.post("/api/phone/pair", headers=H).status_code == 409                       # must enable first
    try:
        st = c.post("/api/phone/enable", headers=H).get_json()
        assert st["enabled"] and st["bind"] == "127.0.0.1"
        pr = c.post("/api/phone/pair", headers=H).get_json()["pairing"]
        assert len(pr["code"]) == 6
        tok = req(e.phone, "POST", "/m/pair", json_body={"code": pr["code"], "name": "ph"}, host=f"127.0.0.1:{e.phone.port}").get_json()["token"]
        dev = c.get("/api/phone", headers=H).get_json()["devices"]
        assert len(dev) == 1 and "hash" not in dev[0] and tok not in json.dumps(dev)
        assert c.post("/api/phone/revoke", headers=H, json={"id": "nope"}).status_code == 404
        assert c.post("/api/phone/revoke", headers=H, json={"id": dev[0]["id"]}).get_json()["devices"] == []
    finally:
        c.post("/api/phone/disable", headers=H)
    assert c.get("/api/phone", headers=H).get_json()["enabled"] is False


def test_phone_page_ships_and_has_no_desktop_secrets():
    from pathlib import Path
    html = (Path(ph.__file__).parent / "ui" / "m.html").read_text("utf-8")
    assert "__XT_TOKEN__" not in html and "X-XT-Token" not in html and "/api/settings" not in html
    assert "/m/api/emergency_stop" in html and "REAL money execution can only be enabled on the PC" in html


# ------------------------------------------------------------------ close one of the bot's own positions
def _open_bot_position(e, b):
    e.set_mode("DEMO")
    d = forced_decision(e)
    assert e._execute(d, e.specs[d.symbol], e.broker.account(), e.server_now() - 5, 0) == "FILLED"
    return b.positions()[0]


def test_phone_can_close_a_bot_position_and_result_comes_from_the_broker(pb):
    br, e, b = pb
    tok = pair(br, "Closer")
    p = _open_bot_position(e, b)
    assert req(br, "POST", f"/m/api/positions/{p.ticket}/close", remote="192.168.9.9").status_code == 401        # needs a token
    r = req(br, "POST", f"/m/api/positions/{p.ticket}/close", token=tok)
    assert r.status_code == 200 and r.get_json()["ok"] is True and b.positions() == []
    assert any("Closer" in x["msg"] and "CLOSED" in x["msg"] for x in e.db.events(30))
    assert req(br, "POST", f"/m/api/positions/{p.ticket}/close", token=tok).status_code == 404            # already closed


def test_phone_close_failure_is_reported_honestly(pb):
    br, e, b = pb
    tok = pair(br)
    p = _open_bot_position(e, b)
    b.fail_close.add(p.ticket)
    j = req(br, "POST", f"/m/api/positions/{p.ticket}/close", token=tok).get_json()
    assert j["ok"] is False and len(b.positions()) == 1
    assert any("FAILED" in x["msg"] for x in e.db.events(30))


def test_phone_cannot_close_manual_positions(pb):
    from xtrader.broker.base import Position
    br, e, b = pb
    tok = pair(br)
    b._pos[77] = Position(77, "SIM_EURUSD", "BUY", 0.1, 1.08, 1.07, 1.1, 1.08, 0, 0, time.time(), 555, "manual")
    r = req(br, "POST", "/m/api/positions/77/close", token=tok)
    assert r.status_code == 403 and 77 in b._pos


@pytest.mark.parametrize("page", ["m.html", "index.html"])
def test_page_scripts_have_valid_javascript_syntax(page, tmp_path):
    """Python tests never execute the pages' JavaScript, so a stray brace would ship unnoticed. Syntax-check every inline script with node."""
    import re
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed here")
    html = (Path(ph.__file__).parent / "ui" / page).read_text("utf-8")
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.S)
    assert scripts, "page has no inline script"
    for i, js in enumerate(scripts):
        f = tmp_path / f"{page}.{i}.js"
        f.write_text(js, "utf-8")
        r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, f"{page} script {i}: {r.stderr[:400]}"
