"""Exness MT5 Trader - launcher.

  ExnessTrader.exe                 normal start (attach to the locally running MT5 terminal)
  ExnessTrader.exe --simulator     offline SIMULATOR with synthetic prices (no terminal needed; never REAL)
  ExnessTrader.exe --no-window     serve only (prints the local URL)
"""
from __future__ import annotations

import argparse
import secrets
import socket
import subprocess
import sys
import threading
import webbrowser

from werkzeug.serving import make_server

from xtrader.config import SettingsStore, data_dir
from xtrader.db import DB
from xtrader.engine import Engine
from xtrader.secrets_store import Secrets
from xtrader.server import create_app

LOCK_PORT = 47651          # held for the process lifetime => only ONE instance may run (prevents duplicate trading)


def single_instance() -> socket.socket:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        print("Exness MT5 Trader is already running.")
        sys.exit(1)
    s.listen(1)
    return s


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def open_window(url: str, title: str):
    try:
        import webview  # pywebview -> Edge WebView2 (bundled bootstrapper in the installer)
        webview.create_window(title, url, width=1380, height=880, min_size=(420, 600), text_select=True)   # allow selecting/copying text
        webview.start()
        return
    except Exception:
        pass
    if sys.platform == "win32":
        for exe in ("msedge", "chrome"):
            try:
                subprocess.Popen(["cmd", "/c", "start", "", exe, f"--app={url}", "--window-size=1380,880"])
                input_wait()
                return
            except Exception:
                continue
    webbrowser.open(url)
    input_wait()


def input_wait():
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--simulator", action="store_true")
    ap.add_argument("--no-window", action="store_true")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--url-file", default="", help="write the local URL here (used by automated smoke tests)")
    args = ap.parse_args()

    lock = single_instance()           # noqa: F841 (kept alive)
    if args.simulator:
        from xtrader.broker.sim_broker import SimBroker
        broker = SimBroker()
    else:
        from xtrader.broker.mt5_broker import MT5Broker
        broker = MT5Broker()
    store, db = SettingsStore(), DB(data_dir() / "xtrader.db")
    engine = Engine(broker, store, db, Secrets())
    token, port = secrets.token_urlsafe(32), args.port or free_port()
    app = create_app(engine, token, port)
    server = make_server("127.0.0.1", port, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    engine.start()
    if args.simulator:
        engine.connect()
    url = f"http://127.0.0.1:{port}/?t={token}"
    if args.url_file:
        open(args.url_file, "w").write(url)
    try:
        if args.no_window:
            print(url)
            input_wait()
        else:
            open_window(url, "Exness MT5 Trader" + (" - SIMULATOR" if args.simulator else ""))
    finally:
        try:
            engine.phone.stop()        # phone access never survives the app
        except Exception:
            pass
        engine.stop()                  # positions keep their server-side SL/TP when the app closes
        server.shutdown()


if __name__ == "__main__":
    main()
