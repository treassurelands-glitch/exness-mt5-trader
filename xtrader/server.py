"""Local execution bridge API (Flask). Security model:
  * binds to 127.0.0.1 only, random free port per launch
  * every /api call needs the per-launch random token (header X-XT-Token); the token is handed to the UI window only
  * Host header must be 127.0.0.1:<port> (blocks DNS-rebinding); a present Origin header must match too (blocks cross-site calls)
  * no CORS headers are ever sent
"""
from __future__ import annotations

import hmac
import platform
import sys
import time
from dataclasses import asdict
from pathlib import Path

from flask import Flask, Response, abort, jsonify, make_response, request

from . import __version__
from .backtest import load_csv, run_backtest
from .broker.base import BrokerError
from .config import Settings, TF_MINUTES, data_dir
from . import equity_guard
from .engine import Engine, ModeError
from .phone import PhoneBridge, PhoneError


def resource_dir() -> Path:
    base = getattr(sys, "_MEIPASS", None)
    return Path(base) / "xtrader" / "ui" if base else Path(__file__).parent / "ui"


def create_app(engine: Engine, token: str, port: int) -> Flask:
    app = Flask(__name__)
    app.config["JSON_SORT_KEYS"] = False
    host_ok = {f"127.0.0.1:{port}", f"localhost:{port}"}
    phone = getattr(engine, "phone", None) or PhoneBridge(engine)      # optional phone companion; OFF until the user enables it
    engine.phone = phone

    _cache: dict = {}

    @app.before_request
    def guard():
        if request.host not in host_ok:
            abort(403)
        origin = request.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] not in host_ok:
            abort(403)
        if request.path.startswith("/api/"):
            sent = request.headers.get("X-XT-Token", "")
            if not hmac.compare_digest(sent, token):
                abort(401)

    @app.after_request
    def headers(resp):
        if request.method != "GET":
            _cache.clear()          # any write invalidates cached reads so the UI never shows pre-change state
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data:"
        return resp

    def err(msg, code=400):
        return jsonify(error=msg), code

    @app.errorhandler(BrokerError)
    def _be(e):
        return err(str(e), 502)

    @app.errorhandler(PhoneError)
    def _pe(e):
        return err(str(e), 409)

    @app.errorhandler(ModeError)
    def _me(e):
        return err(str(e), 409)

    # ---------------------------------------------------------------- UI
    @app.get("/")
    def index():
        supplied = request.args.get("t", "") or request.cookies.get("xt", "")
        if not hmac.compare_digest(supplied, token):
            return Response("Open this application from its own window.", 401)
        html = (resource_dir() / "index.html").read_text("utf-8").replace("__XT_TOKEN__", token)
        resp = make_response(html)
        resp.set_cookie("xt", token, httponly=True, samesite="Strict")
        return resp

    # ---------------------------------------------------------------- state
    def cached(key, ttl, fn):
        """Tiny TTL cache so several viewers (desktop window + phone) and fast pollers cannot pile work onto the terminal link."""
        now = time.monotonic()
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        val = fn()
        _cache[key] = (now, val)
        return val

    @app.get("/api/state")
    def state():
        return jsonify(cached("state", 0.4, engine.snapshot))

    @app.get("/api/scanner")
    def scanner():
        rows = list(engine.scanner.values())
        order = {"TRADED": 0, "ACCEPTED": 1, "REJECTED": 2, "NO_SETUP": 3, "MARKET_CLOSED": 4, "NO_DATA": 5, "ERROR": 6}
        rows.sort(key=lambda r: (order.get(r.get("state"), 9), r["symbol"]))
        return jsonify(rows=rows, total=len(rows), coverage=engine.universe_report.get("label", "not scanned yet"), complete=engine.universe_report.get("complete"))

    @app.get("/api/scanner/report")
    def scanner_report():
        return jsonify(engine.scan_report())

    @app.get("/api/scanner/excluded")
    def scanner_excluded():
        return jsonify(excluded=engine.universe_report.get("excluded", []), reasons=engine.universe_report.get("excluded_by_reason", {}))

    @app.post("/api/symbols/refresh")
    def symbols_refresh():
        engine.refresh_symbols()
        return jsonify(ok=True, total=len(engine.specs))

    @app.get("/api/chart")
    def chart():
        symbol = request.args.get("symbol", "").strip()
        if not symbol:
            return err("symbol is required")
        return jsonify(engine.chart_data(symbol, max(30, min(int(request.args.get("bars", 150)), 400))))

    @app.post("/api/manual_order")
    def manual_order():
        j = request.get_json(silent=True) or {}
        if j.get("confirm") is not True:
            return err("Confirmation required")
        return jsonify(engine.manual_order(str(j.get("symbol", "")), str(j.get("side", ""))))

    @app.get("/api/equity_guard")
    def guard_status():
        return jsonify(equity_guard.status(engine, engine.account))

    @app.post("/api/equity_guard/recapture")
    def guard_recapture():
        j = request.get_json(silent=True) or {}
        if j.get("confirm") is not True:
            return err("Confirmation required")
        equity_guard.recapture(engine, str(j.get("which", "")))
        return jsonify(equity_guard.status(engine, engine.account))

    @app.post("/api/equity_guard/reset")
    def guard_reset():
        j = request.get_json(silent=True) or {}
        return jsonify(equity_guard.reset(engine, str(j.get("confirm", "")), str(j.get("action", "recapture"))))

    @app.get("/api/events")
    def events_feed():
        try:
            lim = max(1, min(int(request.args.get("limit", 100)), 500))
        except ValueError:
            return err("limit must be a number")
        return jsonify(events=engine.db.events(lim))

    @app.get("/api/chart/live")
    def chart_live():
        symbol = request.args.get("symbol", "").strip()
        if not symbol:
            return err("symbol is required")
        return jsonify(cached("live:" + symbol, 0.5, lambda: engine.chart_live(symbol)))

    @app.get("/api/positions")
    def positions():
        out = []
        for p in engine.broker.positions():
            d = p.to_dict()
            tr = engine.db.trade_get(p.ticket)
            d["initial_sl"] = tr["initial_sl"] if tr else None
            d["ours"] = p.magic == engine.s.order_magic
            out.append(d)
        return jsonify(positions=out, orders=[o.to_dict() for o in engine.broker.orders()])

    @app.post("/api/positions/<int:ticket>/close")
    def close_pos(ticket):
        r = engine.broker.close_position(ticket)
        engine.log("INFO", f"Manual close {ticket}: {r.message}")
        return jsonify(ok=r.ok, message=r.message, status=r.status)

    @app.post("/api/orders/<int:ticket>/cancel")
    def cancel_order(ticket):
        r = engine.broker.cancel_order(ticket)
        return jsonify(ok=r.ok, message=r.message)

    @app.get("/api/history")
    def history():
        return jsonify(trades=list(reversed(engine.history(int(request.args.get("days", 90))))))

    @app.get("/api/analytics")
    def analytics():
        return jsonify(engine.analytics())

    # ---------------------------------------------------------------- audit
    @app.get("/api/audit")
    def audit():
        acc = request.args.get("accepted")
        rows = engine.db.audit_list(limit=min(int(request.args.get("limit", 200)), 1000), symbol=request.args.get("symbol", ""),
                                    accepted=None if acc in (None, "") else int(acc), kind=request.args.get("kind", ""))
        return jsonify(rows=rows)

    @app.get("/api/audit/<int:id_>")
    def audit_one(id_):
        r = engine.db.audit_get(id_)
        return jsonify(r) if r else err("not found", 404)

    # ---------------------------------------------------------------- connection / mode / safety
    @app.post("/api/connect")
    def connect():
        j = request.get_json(silent=True) or {}
        params = {"path": j.get("path") or engine.s.terminal_path}
        if j.get("login"):
            params.update(login=int(j["login"]), password=str(j.get("password", "")), server=str(j.get("server", "")))
        return jsonify(engine.connect(**params))          # password is passed through and never stored

    @app.post("/api/disconnect")
    def disconnect():
        engine.disconnect()
        return jsonify(ok=True)

    @app.post("/api/mode")
    def mode():
        j = request.get_json(silent=True) or {}
        return jsonify(engine.set_mode(str(j.get("mode", "")), j.get("confirm")))

    @app.post("/api/emergency_stop")
    def emergency():
        return jsonify(engine.emergency_stop())

    @app.post("/api/emergency_reset")
    def emergency_reset():
        engine.reset_emergency((request.get_json(silent=True) or {}).get("confirm", ""))
        return jsonify(ok=True)

    @app.post("/api/halts/<name>/clear")
    def clear_halt(name):
        engine.clear_halt(name)
        return jsonify(ok=True)

    # ---------------------------------------------------------------- phone companion (managed from the PC only)
    @app.get("/api/phone")
    def phone_status():
        return jsonify(phone.status())

    @app.post("/api/phone/enable")
    def phone_enable():
        return jsonify(phone.start())

    @app.post("/api/phone/disable")
    def phone_disable():
        phone.stop()
        return jsonify(phone.status())

    @app.post("/api/phone/pair")
    def phone_pair():
        phone.new_pairing()
        return jsonify(phone.status())

    @app.post("/api/phone/revoke")
    def phone_revoke():
        ok = phone.revoke(str((request.get_json(silent=True) or {}).get("id", "")))
        return jsonify(ok=ok, **phone.status()) if ok else err("unknown device", 404)

    # ---------------------------------------------------------------- settings
    @app.get("/api/settings")
    def get_settings():
        return jsonify(settings=asdict(engine.s), schema=Settings.schema(), ai_key_stored=engine.secrets.has("ai_api_key"), ai_key_secure=engine.secrets.secure)

    @app.post("/api/settings")
    def set_settings():
        ok, errs = engine.store.update(request.get_json(silent=True) or {})
        if not ok:
            return jsonify(ok=False, errors=errs), 422
        engine.cache.clear()           # re-evaluate with the new rules
        engine.log("INFO", "Settings updated")
        return jsonify(ok=True)

    @app.post("/api/ai/key")
    def ai_key():
        engine.secrets.set("ai_api_key", str((request.get_json(silent=True) or {}).get("key", "")).strip())
        return jsonify(ok=True, stored=engine.secrets.has("ai_api_key"))

    @app.post("/api/ai/test")
    def ai_test():
        from . import ai
        r = ai.ask(engine.s, engine.secrets.get("ai_api_key"), {"symbol": "TEST", "side": "BUY", "note": "connectivity test; reply with verdict neutral"})
        return jsonify(available=r.available, verdict=r.verdict, confidence=r.confidence, reason=r.reason, error=r.error)

    # ---------------------------------------------------------------- backtest
    @app.post("/api/backtest")
    def backtest():
        j = request.get_json(silent=True) or {}
        s = engine.s
        symbol = str(j.get("symbol", "")).strip()
        spread_points = j.get("spread_points")
        point, digits = 0.00001, 5
        if j.get("csv"):
            df = load_csv(j["csv"])
            point = float(j.get("point") or 0.00001)
            digits = int(j.get("digits") or 5)
            symbol = symbol or "CSV"
        else:
            if engine.conn != "CONNECTED":
                return err("Connect to the terminal first (or paste CSV data)", 409)
            if not engine.specs:
                engine.universe()
            sp = engine.specs.get(symbol)
            if not sp:
                return err(f"Unknown symbol {symbol}", 404)
            point, digits = sp.point, sp.digits
            if spread_points is None:
                spread_points = sp.spread_points
            n = min(int(j.get("bars", 20000)), 100000)
            df = engine._closed(engine.broker.rates(symbol, TF_MINUTES[s.timeframe], n), TF_MINUTES[s.timeframe])
        sp_price = float(spread_points or 0) * point
        res = run_backtest(df, s, symbol, spread_price=sp_price, start_equity=float(j.get("equity", 10000)), digits=digits, point=point)
        res["spread_points_used"] = spread_points
        return jsonify(res)

    # ---------------------------------------------------------------- diagnostics
    @app.get("/api/diagnostics")
    def diagnostics():
        from .broker.mt5_broker import find_terminals
        try:
            term = engine.broker.terminal_status()
        except Exception as e:
            term = {"connected": False, "error": str(e)}
        skew = None
        try:
            if engine.specs:
                name = next(iter(engine.specs))
                tk = engine.broker.tick(name)
                if tk:
                    skew = round(engine.now_utc() - (tk.time - engine.s.server_utc_offset_hours * 3600), 1)
        except Exception:
            pass
        cats = {}
        for sp in engine.specs.values():
            cats[sp.category or "?"] = cats.get(sp.category or "?", 0) + 1
        return jsonify(app_version=__version__, python=platform.python_version(), os=platform.platform(), broker=engine.broker.kind, terminal=term,
                       terminals_found=find_terminals(), connection=engine.conn, halts=engine.halts, last_error=engine.last_error,
                       bridge={"bind": f"127.0.0.1:{port}", "token_required": True, "host_header_check": True, "origin_check": True, "cors": "never sent"},
                       symbols_total=len(engine.specs), symbols_by_category=cats, scanned=len(engine.scanner), last_cycle_ms=round(engine.last_cycle_ms),
                       price_clock_skew_s=skew, data_dir=str(data_dir()), ai_key_stored=engine.secrets.has("ai_api_key"), ai_key_encrypted=engine.secrets.secure,
                       events=engine.db.events(100), engine_thread_alive=bool(engine._thread and engine._thread.is_alive()))

    return app
