"""DEMO-account verification harness - run on the Windows PC where the Exness MT5 terminal is installed and logged in to a DEMO account.

    python tools/demo_verify.py discover                      # read-only: connection, symbol discovery, filling-policy preflight (order_check)
    python tools/demo_verify.py trade --minutes 240           # additionally ARMS DEMO and lets the NORMAL strategy trade genuine setups

Safety rules (enforced in code, not by convention):
  * refuses to run unless the connected account is DEMO; it never calls set_mode("REAL") and has no code path that could
  * it never fabricates, forces or relaxes a signal: a BUY or SELL is verified ONLY if the strategy produces a real setup
  * results are read back from the MT5 terminal (positions / deals); a side with no setup is reported PENDING, never PASS
  * evidence is written to demo_verify_evidence.json next to this script's working directory
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xtrader.broker.base import OrderRequest                   # noqa: E402
from xtrader.broker.mt5_broker import MT5Broker, ret_name       # noqa: E402
from xtrader.config import SettingsStore, data_dir              # noqa: E402
from xtrader.db import DB                                       # noqa: E402
from xtrader.engine import Engine                               # noqa: E402
from xtrader.secrets_store import Secrets                       # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["discover", "trade"])
    ap.add_argument("--path", default="", help="terminal64.exe path (optional)")
    ap.add_argument("--minutes", type=int, default=240, help="how long the 'trade' stage lets the strategy look for genuine setups")
    ap.add_argument("--out", default="demo_verify_evidence.json")
    a = ap.parse_args()
    ev: dict = {"started": time.strftime("%Y-%m-%d %H:%M:%S"), "stage": a.stage, "source": "pending"}

    b = MT5Broker()
    store = SettingsStore(data_dir() / "demo_verify_settings.json")
    eng = Engine(b, store, DB(data_dir() / "demo_verify.db"), Secrets())
    info = eng.connect(path=a.path)
    acct = eng.account
    ev["source"] = f"broker kind={b.kind}, account mode={acct.mode} (evidence counts as real-terminal only if kind=MT5 and mode=DEMO)"
    ev["connection"] = {"login": acct.login, "server": acct.server, "account_mode": acct.mode, "currency": acct.currency, "balance": acct.balance, "terminal": b.terminal_status()}
    if acct.mode != "DEMO":
        ev["result"] = f"ABORTED: connected account is {acct.mode}, this tool only runs on DEMO"
        Path(a.out).write_text(json.dumps(ev, indent=2, default=str)); print(ev["result"]); return 2

    # ---- symbol discovery (what the terminal itself returns)
    eng.refresh_symbols()
    uni = eng.universe()
    ev["discovery"] = {k: v for k, v in eng.universe_report.items() if k != "excluded"}
    ev["discovery"]["excluded_sample"] = eng.universe_report["excluded"][:50]

    # ---- filling-policy preflight, one symbol per category, BOTH directions; order_check has no side effects
    fills = {}
    seen = set()
    for sp in uni:
        if sp.category in seen:
            continue
        tk = b.tick(sp.name)
        if not tk:
            continue
        seen.add(sp.category)
        row = {"symbol": sp.name, "trade_mode": sp.trade_mode, "exec_mode": sp.exec_mode, "filling_flags": sp.filling_flags}
        for side in ("BUY", "SELL"):
            if (side == "BUY" and sp.trade_mode == "SHORTONLY") or (side == "SELL" and sp.trade_mode == "LONGONLY"):
                row[side] = "skipped: symbol direction restricted"; continue
            req = OrderRequest(sp.name, side, sp.volume_min, tk.ask if side == "BUY" else tk.bid, 0.0, 0.0, 50, eng.s.order_magic, "XTverify")
            r = b.check_order(req)
            row[side] = {"ok": r.ok, "filling": r.filling, "message": r.message}
        fills[sp.category] = row
    ev["filling_preflight_by_category"] = fills

    if a.stage == "trade":
        eng.set_mode("DEMO")                       # DEMO only; set_mode itself re-checks the account type
        end = time.time() + a.minutes * 60
        print(f"DEMO execution armed on {acct.login}. Waiting up to {a.minutes} min for GENUINE strategy setups (nothing is forced)...")
        while time.time() < end and eng.mode == "DEMO" and not eng.halts:
            eng.cycle()
            have = {p.side for p in b.positions() if p.magic == eng.s.order_magic}
            if {"BUY", "SELL"} <= have:
                break
            time.sleep(5)
        orders = [r for r in eng.db.audit_list(kind="ORDER", limit=500)]
        ev["order_audit"] = [eng.db.audit_get(r["id"]) for r in orders]
        ev["open_positions_from_terminal"] = [p.to_dict() for p in b.positions() if p.magic == eng.s.order_magic]
        ev["deals_from_terminal"] = [d.__dict__ for d in b.deals(time.time() - a.minutes * 60 - 600) if d.magic == eng.s.order_magic]
        ev["halts"] = dict(eng.halts)
        for side in ("BUY", "SELL"):
            filled = [o for o in ev["order_audit"] if o["side"] == side and o["accepted"] and o["detail"].get("final_status") in ("FILLED", "PARTIAL")]
            confirmed = [f for f in filled if any(p["ticket"] == f["detail"]["broker_result"].get("ticket") for p in ev["open_positions_from_terminal"])
                         or any(d["position_id"] == f["detail"]["broker_result"].get("ticket") for d in ev["deals_from_terminal"])]
            ev[f"{side}_verdict"] = "PASS (confirmed in MT5 positions/deals)" if confirmed else "PENDING - no genuine setup produced / not confirmed; nothing was forced"
        eng.emergency_stop("end of verification session")      # leave the account flat
        ev["final_flatten"] = {"confirmed_flat": not b.positions() or all(p.magic != eng.s.order_magic for p in b.positions())}

    ev["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    Path(a.out).write_text(json.dumps(ev, indent=2, default=str))
    print(json.dumps({k: ev[k] for k in ev if k in ("connection", "BUY_verdict", "SELL_verdict")}, indent=2, default=str))
    print(f"Universe: {ev['discovery']['label']}")
    print(f"Evidence written to {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
