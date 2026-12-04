"""Phone companion bridge (optional, OFF at every app start).

The trading engine and the MT5 connection stay on the Windows PC. This module lets a phone on the SAME private network watch the bot and use
two controls. It is a second, separate listener with a deliberately tiny API; the desktop's own localhost bridge is unchanged.

Security model
  * disabled until the user clicks "Enable phone access" in the desktop app; disabled again every time the app starts
  * binds to the PC's private LAN address only (never 0.0.0.0); refuses clients whose address is not private/loopback/link-local
    (so an accidental router port-forward from the internet is refused)
  * Host header must be a private IP literal / localhost / *.local on our port (blocks DNS rebinding); Origin, if sent, must match; no CORS
  * pairing: the desktop shows a one-time 6-digit code (5 min, single use, lock-out after 5 wrong tries); the phone swaps it for a long random
    device token. Only a SHA-256 hash of the token is stored. Devices can be revoked from the desktop.
  * allow-listed endpoints only. NOT reachable from the phone: settings, connect/disconnect, API keys, cancel orders, emergency RESET,
    diagnostics, backtests. The phone can: view, press EMERGENCY STOP, switch mode between ANALYSIS ONLY and DEMO, and close one of the
    BOT's own positions (never a manual one).
    REAL execution can never be enabled from the phone (403) - it needs the typed confirmation on the PC.
  * every phone action is written to the event log with the device name and address
  * plain HTTP on the local network (no TLS): use only on a Wi-Fi you trust
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import socket
import threading
import time
from typing import Optional

from flask import Flask, Response, abort, jsonify, request
from werkzeug.serving import make_server

from .broker.base import BrokerError

PAIR_TTL_S = 300
MAX_PAIR_FAILS = 5
PAIR_LOCK_S = 300
IP_FAIL_LIMIT = 10
IP_LOCK_S = 60
MAX_DEVICES = 8
DEFAULT_PORT = 8765


class PhoneError(Exception):
    pass


# Explicit allow-list. Python's ipaddress.is_private is far too broad for a security check: it also accepts documentation, benchmarking and
# reserved ranges (e.g. 203.0.113.0/24, 198.18.0.0/15, 240.0.0.0/4, 2001:db8::/32), so it is deliberately NOT used.
_ALLOWED_NETS = [ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",          # RFC 1918 private LANs
    "127.0.0.0/8", "::1/128",                                  # loopback
    "169.254.0.0/16", "fe80::/10",                             # link-local
    "fc00::/7")]                                               # IPv6 unique-local


def _is_private(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in n for n in _ALLOWED_NETS if n.version == ip.version)


def lan_ips() -> list[str]:
    """Private IPv4 addresses of this PC (best effort, no packets are sent)."""
    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            found.append(ip)
    except OSError:
        pass
    out = []
    for ip in found:
        if ip not in out and _is_private(ip) and not ip.startswith("127.") and not ip.startswith("169.254."):
            out.append(ip)
    return out


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class PhoneBridge:
    def __init__(self, engine, bind_host: Optional[str] = None, port: int = DEFAULT_PORT):
        self.engine = engine
        self.bind_host = bind_host           # tests pass 127.0.0.1; production uses the detected private LAN address
        self.port = port
        self.enabled = False
        self._server = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._pair: Optional[dict] = None
        self._pair_fails = 0
        self._pair_locked_until = 0.0
        self._ip_fail: dict[str, list] = {}
        self._seen_saved = 0.0
        self.app = self._make_app()

    # ------------------------------------------------------------------ device store (hashes only)
    def _devices(self) -> dict:
        return dict(self.engine.db.kv_get("phone.devices", {}) or {})

    def _save(self, devs: dict):
        self.engine.db.kv_set("phone.devices", devs)

    def devices_view(self) -> list[dict]:
        return [{"id": k, "name": v["name"], "created": v["created"], "last_seen": v.get("last_seen"), "ip": v.get("ip")} for k, v in self._devices().items()]

    def revoke(self, device_id: str) -> bool:
        with self._lock:
            devs = self._devices()
            if device_id not in devs:
                return False
            name = devs.pop(device_id)["name"]
            self._save(devs)
        self.engine.log("WARN", f"Phone '{name}' was revoked (no longer paired)")
        return True

    def _auth(self, token: str) -> Optional[tuple[str, dict]]:
        if not token:
            return None
        h = _hash(token)
        found = None
        for did, d in self._devices().items():
            if hmac.compare_digest(d["hash"], h):
                found = (did, d)
        return found

    def _touch(self, did: str, ip: str):
        now = time.time()
        if now - self._seen_saved < 30:
            return
        with self._lock:
            devs = self._devices()
            if did in devs:
                devs[did]["last_seen"], devs[did]["ip"] = now, ip
                self._save(devs)
                self._seen_saved = now

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> dict:
        with self._lock:
            if self.enabled:
                return self.status()
            host = self.bind_host
            if not host:
                ips = lan_ips()
                if not ips:
                    raise PhoneError("No private network address found. Connect this PC to your home/office Wi-Fi or LAN first.")
                host = ips[0]
            try:
                srv = make_server(host, self.port, self.app, threaded=True)
            except OSError as e:
                raise PhoneError(f"Could not open port {self.port} on {host}: {e}") from e
            self.port = srv.server_port
            self.bind_host = host
            self._server = srv
            self._thread = threading.Thread(target=srv.serve_forever, daemon=True, name="phone-bridge")
            self._thread.start()
            self.enabled = True
        self.engine.log("WARN", f"Phone access ENABLED on http://{host}:{self.port} (local network only)")
        return self.status()

    def stop(self):
        with self._lock:
            if not self.enabled:
                return
            srv, self._server, self.enabled, self._pair = self._server, None, False, None
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        self.engine.log("INFO", "Phone access DISABLED")

    def new_pairing(self) -> dict:
        with self._lock:
            if not self.enabled:
                raise PhoneError("Enable phone access first")
            if time.time() < self._pair_locked_until:
                raise PhoneError("Pairing is locked after too many wrong codes. Wait a few minutes.")
            if len(self._devices()) >= MAX_DEVICES:
                raise PhoneError(f"Maximum {MAX_DEVICES} paired phones. Revoke one first.")
            self._pair = {"code": f"{secrets.randbelow(1_000_000):06d}", "exp": time.time() + PAIR_TTL_S}
            self._pair_fails = 0
            return {"code": self._pair["code"], "expires_in": PAIR_TTL_S}

    def status(self) -> dict:
        with self._lock:
            pair = None
            if self._pair and self._pair["exp"] > time.time():
                pair = {"code": self._pair["code"], "expires_in": int(self._pair["exp"] - time.time())}
            return {"enabled": self.enabled, "port": self.port, "bind": self.bind_host if self.enabled else None,
                    "urls": [f"http://{self.bind_host}:{self.port}"] if self.enabled and self.bind_host else [],
                    "pairing": pair, "pairing_locked": time.time() < self._pair_locked_until, "devices": self.devices_view()}

    # ------------------------------------------------------------------ rate limiting
    def _blocked(self, ip: str) -> bool:
        rec = self._ip_fail.get(ip)
        return bool(rec and rec[1] > time.time())

    def _fail(self, ip: str):
        rec = self._ip_fail.setdefault(ip, [0, 0.0])
        rec[0] += 1
        if rec[0] >= IP_FAIL_LIMIT:
            rec[0], rec[1] = 0, time.time() + IP_LOCK_S

    # ------------------------------------------------------------------ the allow-listed web app
    def _host_ok(self, host: str) -> bool:
        name, _, port = host.rpartition(":")
        if not name or port != str(self.port):
            return False
        name = name.strip("[]").lower()
        return name == "localhost" or name.endswith(".local") or _is_private(name)

    def _make_app(self) -> Flask:
        from .engine import ModeError                      # local import: engine imports nothing from here
        app = Flask(__name__)
        bridge = self
        ui = None

        def page() -> str:
            nonlocal ui
            if ui is None:
                from .server import resource_dir
                ui = (resource_dir() / "m.html").read_text("utf-8")
            return ui

        @app.before_request
        def guard():
            ip = request.remote_addr or ""
            if not _is_private(ip):
                abort(403)
            if bridge._blocked(ip):
                abort(429)
            if not bridge._host_ok(request.host):
                abort(403)
            origin = request.headers.get("Origin")
            if origin and origin.split("://", 1)[-1] != request.host:
                abort(403)
            p = request.path
            if p.startswith("/m/api/"):
                auth = bridge._auth(request.headers.get("X-Phone-Token", ""))
                if not auth:
                    bridge._fail(ip)
                    abort(401)
                request.environ["phone.device"] = auth
                bridge._touch(auth[0], ip)

        @app.after_request
        def headers(resp):
            resp.headers["Cache-Control"] = "no-store"
            resp.headers["X-Content-Type-Options"] = "nosniff"
            resp.headers["Referrer-Policy"] = "no-referrer"
            resp.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data:"
            return resp

        def err(msg, code=400):
            return jsonify(error=msg), code

        def who():
            did, d = request.environ["phone.device"]
            return d["name"], request.remote_addr

        @app.errorhandler(ModeError)
        def _me(e):
            return err(str(e), 409)

        @app.errorhandler(BrokerError)
        def _be(e):
            return err(str(e), 502)

        @app.errorhandler(404)
        def _nf(e):
            return err("not found", 404)

        @app.errorhandler(401)
        def _un(e):
            return err("not paired", 401)

        @app.errorhandler(403)
        def _fb(e):
            return err("forbidden", 403)

        @app.errorhandler(429)
        def _tm(e):
            return err("too many attempts", 429)

        # ---- public (no secrets): the page itself, icon, manifest, pairing
        @app.get("/")
        @app.get("/m")
        def index():
            return Response(page(), mimetype="text/html")

        @app.get("/manifest.webmanifest")
        def manifest():
            return jsonify(name="Exness Trader", short_name="XTrader", start_url="/m", display="standalone", background_color="#0e141b", theme_color="#0e141b",
                           icons=[{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}])

        @app.get("/icon.svg")
        def icon():
            svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#0e141b"/>'
                   '<path d="M12 44 L26 28 L36 36 L52 16" fill="none" stroke="#3ea6ff" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/></svg>')
            return Response(svg, mimetype="image/svg+xml")

        @app.post("/m/pair")
        def pair():
            ip = request.remote_addr or ""
            j = request.get_json(silent=True) or {}
            code = str(j.get("code", "")).strip()
            name = "".join(ch for ch in str(j.get("name", "Phone")) if ch.isprintable())[:30].strip() or "Phone"
            with bridge._lock:
                if time.time() < bridge._pair_locked_until:
                    return err("Pairing is locked. Wait a few minutes.", 429)
                pr = bridge._pair
                ok = bool(pr and pr["exp"] > time.time() and code and hmac.compare_digest(pr["code"], code))
                if not ok:
                    bridge._fail(ip)
                    if pr:
                        bridge._pair_fails += 1
                        if bridge._pair_fails >= MAX_PAIR_FAILS:
                            bridge._pair, bridge._pair_locked_until = None, time.time() + PAIR_LOCK_S
                            bridge.engine.log("WARN", f"Phone pairing LOCKED after {MAX_PAIR_FAILS} wrong codes (last from {ip})")
                    return err("Wrong or expired code", 401)
                bridge._pair = None                                  # single use
                token = secrets.token_urlsafe(32)
                devs = bridge._devices()
                did = secrets.token_hex(6)
                devs[did] = {"name": name, "hash": _hash(token), "created": time.time(), "last_seen": time.time(), "ip": ip}
                bridge._save(devs)
            bridge.engine.log("WARN", f"Phone '{name}' paired from {ip}")
            return jsonify(token=token, name=name)

        # ---- authenticated, read-only views
        e = self.engine

        @app.get("/m/api/state")
        def state():
            s = e.snapshot()
            s["device"] = who()[0]
            return jsonify(s)

        @app.get("/m/api/positions")
        def positions():
            out = []
            for p in e.broker.positions():
                d = p.to_dict()
                d["ours"] = p.magic == e.s.order_magic
                out.append(d)
            return jsonify(positions=out, orders=[o.to_dict() for o in e.broker.orders()])

        @app.post("/m/api/positions/<int:ticket>/close")
        def close_position(ticket):
            """Close ONE of this bot's own positions (manual trades are managed in the MT5 app). The result is what the terminal confirmed."""
            name, ip = who()
            pos = next((p for p in e.broker.positions() if p.ticket == ticket), None)
            if pos is None:
                return err("Position not found (already closed?)", 404)
            if pos.magic != e.s.order_magic:
                return err("This is a manual position, not one of the bot's. Close it in the MT5 app.", 403)
            r = e.broker.close_position(ticket)
            e.log("WARN" if r.ok else "ERROR", f"Close of {pos.symbol} #{ticket} requested from phone '{name}' ({ip}): {'CLOSED' if r.ok else 'FAILED'} - {r.message}")
            return jsonify(ok=r.ok, message=r.message, status=r.status, symbol=pos.symbol)

        @app.get("/m/api/signals")
        def signals():
            keys = ("symbol", "state", "side", "score", "summary", "candle", "spread")
            rows = [{k: r.get(k) for k in keys} for r in list(e.scanner.values())]
            acc = [r for r in rows if r["state"] in ("ACCEPTED", "TRADED")]
            rej = [r for r in rows if r["state"] == "REJECTED" and r["side"]][:20]
            counts: dict = {}
            for r in rows:
                counts[r["state"]] = counts.get(r["state"], 0) + 1
            return jsonify(accepted=acc[:50], rejected=rej, counts=counts, coverage=e.universe_report.get("label", ""))

        @app.get("/m/api/audit")
        def audit():
            rows = e.db.audit_list(limit=min(int(request.args.get("limit", 30)), 50), kind=request.args.get("kind", ""))
            return jsonify(rows=rows)

        @app.get("/m/api/history")
        def history():
            return jsonify(trades=list(reversed(e.history(30)))[:40])

        @app.get("/m/api/chart")
        def chart():
            sym = request.args.get("symbol", "").strip()
            if not sym:
                return err("symbol is required")
            return jsonify(e.chart_data(sym, max(30, min(int(request.args.get("bars", 120)), 300))))

        @app.get("/m/api/chart/live")
        def chart_live():
            sym = request.args.get("symbol", "").strip()
            if not sym:
                return err("symbol is required")
            return jsonify(e.chart_live(sym))

        @app.get("/m/api/symbols")
        def symbols():
            return jsonify(symbols=[s.name for s in e.universe()][:300])

        # ---- the only two controls
        @app.post("/m/api/emergency_stop")
        def emergency():
            name, ip = who()
            e.log("WARN", f"EMERGENCY STOP requested from phone '{name}' ({ip})")
            return jsonify(e.emergency_stop(f"User pressed EMERGENCY STOP on phone '{name}'"))

        @app.post("/m/api/mode")
        def mode():
            name, ip = who()
            m = str((request.get_json(silent=True) or {}).get("mode", "")).upper()
            if m == "REAL":
                e.log("WARN", f"Phone '{name}' ({ip}) tried to enable REAL - refused")
                return err("REAL execution can only be enabled on the PC, with the typed confirmation.", 403)
            if m not in ("OFF", "DEMO"):
                return err("mode must be OFF or DEMO")
            e.log("WARN", f"Mode change to {m} requested from phone '{name}' ({ip})")
            return jsonify(e.set_mode(m))

        return app
