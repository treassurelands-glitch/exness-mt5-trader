"""Account equity goal (profit target) and equity protection (loss stop): a persistent kill-switch.

 * Uses ACTUAL MT5 account equity (never balance, never simulated figures).
 * Runs inside the engine thread, so it keeps monitoring when the dashboard is closed.
 * When triggered: the state is saved FIRST, trading is latched off (autonomous, manual, hedge), then EVERY position and pending order on the
   connected account is closed through MT5 and re-read to verify. Nothing is reported as closed until MT5 confirms it.
 * If MT5 is disconnected or a close fails, the lock stays and verification resumes on every cycle after reconnection.
 * Only a deliberate user action (typed acknowledgement) clears it, and even then trading stays OFF and a new baseline is chosen by the
   user. Nothing here ever resets the target or re-enables autonomous trading by itself.
"""
from __future__ import annotations

import time
from typing import Optional

STATE_KEY = "equity_guard_state"
CFG_KEY = "equity_guard_cfg"
ACK = "ACKNOWLEDGE"
KINDS = {"goal": "EQUITY TARGET REACHED", "protect": "EQUITY LOSS PROTECTION TRIGGERED"}


def _state(engine) -> Optional[dict]:
    st = engine.db.kv_get(STATE_KEY, None)
    return st if st and st.get("active") else None


def locked(engine) -> bool:
    return _state(engine) is not None


def _cfg(engine) -> dict:
    return engine.db.kv_get(CFG_KEY, {}) or {}


def goal_target(s, start: float) -> float:
    return start + (s.equity_goal_value if s.equity_goal_type == "fixed" else start * s.equity_goal_value / 100.0)


def protect_stop(s, start: float) -> float:
    return start - (s.equity_protect_value if s.equity_protect_type == "fixed" else start * s.equity_protect_value / 100.0)


def breached(engine, acct) -> str:
    """Non-empty text if the guard is locked or `acct.equity` is already past a threshold (used right before an order is sent)."""
    if locked(engine):
        return "locked until you acknowledge and reset it"
    s, cfg = engine.s, _cfg(engine)
    g, p = cfg.get("goal"), cfg.get("protect")
    if s.equity_goal_enabled and g and g.get("login") == acct.login and acct.equity >= goal_target(s, g["start"]):
        return f"equity {acct.equity:.2f} is at/above the target {goal_target(s, g['start']):.2f}"
    if s.equity_protect_enabled and p and p.get("login") == acct.login and acct.equity <= protect_stop(s, p["start"]):
        return f"equity {acct.equity:.2f} is at/below the stop {protect_stop(s, p['start']):.2f}"
    return ""


def status(engine, acct) -> dict:
    s, cfg, st = engine.s, _cfg(engine), _state(engine)
    out = {"equity": acct.equity if acct else None, "balance": acct.balance if acct else None, "currency": acct.currency if acct else "",
           "goal": {"enabled": s.equity_goal_enabled, "type": s.equity_goal_type, "value": s.equity_goal_value, "start": None, "target": None, "account_changed": False},
           "protect": {"enabled": s.equity_protect_enabled, "type": s.equity_protect_type, "value": s.equity_protect_value, "start": None, "stop": None, "account_changed": False},
           "lock": st}
    g, p = cfg.get("goal"), cfg.get("protect")
    if g:
        out["goal"].update(start=g["start"], target=round(goal_target(s, g["start"]), 2), login=g.get("login"),
                           account_changed=bool(acct and g.get("login") != acct.login))
    if p:
        out["protect"].update(start=p["start"], stop=round(protect_stop(s, p["start"]), 2), login=p.get("login"),
                              account_changed=bool(acct and p.get("login") != acct.login))
    return out


def _save_state(engine, st: dict):
    engine.db.kv_set(STATE_KEY, st)


def _capture(engine, which: str, acct, why: str):
    cfg = _cfg(engine)
    cfg[which] = {"start": round(float(acct.equity), 2), "login": acct.login, "at": time.time()}
    engine.db.kv_set(CFG_KEY, cfg)
    s = engine.s
    if which == "goal":
        engine.log("INFO", f"Equity goal armed ({why}): starting equity {acct.equity:.2f}, target {goal_target(s, acct.equity):.2f} {acct.currency}")
    else:
        engine.log("INFO", f"Equity protection armed ({why}): starting equity {acct.equity:.2f}, stop {protect_stop(s, acct.equity):.2f} {acct.currency}")


def recapture(engine, which: str):
    """User-requested: take a new starting equity from the live account."""
    from .engine import ModeError
    if locked(engine):
        raise ModeError("Acknowledge and reset the active kill-switch first")
    if which not in ("goal", "protect"):
        raise ModeError("which must be 'goal' or 'protect'")
    if engine.conn != "CONNECTED" or engine.account is None:
        raise ModeError("Connect to a terminal first")
    _capture(engine, which, engine.broker.account(), "recaptured by user")


def _verify_close(engine, st: dict, rep: dict):
    st["attempts"] = st.get("attempts", 0) + 1
    st["last_report"] = {"closed": rep.get("closed", []), "failed": rep.get("failed", []), "orders_failed": rep.get("orders_failed", []),
                         "errors": rep.get("errors", []), "confirmed_flat": rep.get("confirmed_flat")}
    st["verified"] = bool(rep.get("confirmed_flat"))
    if st["verified"]:
        st["verified_at"] = time.time()
        engine.log("CRITICAL", f"{KINDS[st['kind']]}: MT5 confirms every position and pending order on the account is closed (closed tickets: {rep.get('closed', [])}). Trading stays locked until you acknowledge.")
    else:
        engine.log("CRITICAL", f"{KINDS[st['kind']]}: closing NOT yet confirmed by MT5 (failed: {rep.get('failed', [])}; errors: {rep.get('errors', [])}). Trading stays locked and closing is retried automatically.")
    _save_state(engine, st)


def run(engine, acct) -> None:
    s = engine.s
    st = _state(engine)
    # ---- 1. an active lock whose closing is not yet verified: keep closing (this is also the resume-after-reconnect / after-restart path)
    if st:
        engine.halts["equity_guard"] = f"{KINDS[st['kind']]} - trading locked until you acknowledge and reset"
        engine._emergency.set()
        if not st.get("verified") and engine.conn == "CONNECTED":
            if engine._guard_lock.acquire(blocking=False):
                try:
                    _verify_close(engine, st, engine._flatten(all_positions=True))
                finally:
                    engine._guard_lock.release()
        return
    # ---- 2. capture / release baselines (captured from the live account, only when enabled; never silently replaced)
    cfg = _cfg(engine)
    for which, on in (("goal", s.equity_goal_enabled), ("protect", s.equity_protect_enabled)):
        if on and which not in cfg:
            _capture(engine, which, acct, "enabled")
        elif not on and which in cfg:
            cfg = _cfg(engine); cfg.pop(which, None); engine.db.kv_set(CFG_KEY, cfg)
    cfg = _cfg(engine)
    # ---- 3. evaluate against ACTUAL equity (protection first if both fire in the same reading)
    p, g = cfg.get("protect"), cfg.get("goal")
    if s.equity_protect_enabled and p and p.get("login") == acct.login and acct.equity <= protect_stop(s, p["start"]):
        _trigger(engine, "protect", acct, protect_stop(s, p["start"]))
    elif s.equity_goal_enabled and g and g.get("login") == acct.login and acct.equity >= goal_target(s, g["start"]):
        _trigger(engine, "goal", acct, goal_target(s, g["start"]))


def _trigger(engine, kind: str, acct, threshold: float):
    if not engine._guard_lock.acquire(blocking=False):      # another trigger is already running: never execute twice
        return
    try:
        if locked(engine):
            return
        st = {"active": True, "kind": kind, "equity": round(float(acct.equity), 2), "balance": round(float(acct.balance), 2),
              "threshold": round(float(threshold), 2), "currency": acct.currency, "login": acct.login, "at": time.time(),
              "verified": False, "attempts": 0}
        _save_state(engine, st)                              # persisted BEFORE anything else: a crash mid-closing still restarts locked
        engine.halts["equity_guard"] = f"{KINDS[kind]} - trading locked until you acknowledge and reset"
        engine.log("CRITICAL", f"{KINDS[kind]}: equity {acct.equity:.2f} {acct.currency} vs threshold {threshold:.2f} (balance {acct.balance:.2f}). "
                               f"Autonomous trading disabled, new orders blocked, closing ALL positions on account {acct.login} now.")
        rep = engine.emergency_stop(f"{KINDS[kind]} (equity {acct.equity:.2f}, threshold {threshold:.2f})", all_positions=True, force=True)
        _verify_close(engine, st, rep)
    finally:
        engine._guard_lock.release()


def reset(engine, confirm: str, action: str = "recapture") -> dict:
    """The only way out. Requires the typed acknowledgement and MT5-verified flat account; trading stays OFF afterwards."""
    from .engine import ModeError
    st = _state(engine)
    if not st:
        raise ModeError("The equity kill-switch is not active")
    if confirm != ACK:
        raise ModeError(f"Type {ACK} to acknowledge")
    if action not in ("recapture", "disable"):
        raise ModeError("action must be 'recapture' (new starting equity) or 'disable'")
    if not st.get("verified"):
        raise ModeError("MT5 has not yet confirmed that every position is closed. Closing is still being retried; reset is not possible until it is confirmed.")
    if engine.conn != "CONNECTED":
        raise ModeError("Connect to the terminal so the closed state can be re-checked")
    left = engine.broker.positions()
    if left:
        st["verified"] = False
        _save_state(engine, st)
        raise ModeError(f"{len(left)} position(s) are open again on the account; closing will be retried. Reset refused.")
    kind = st["kind"]
    acct = engine.broker.account()
    with engine._guard_lock:
        engine.db.kv_set(STATE_KEY, None)
        engine.halts.pop("equity_guard", None)
        engine.halts.pop("emergency", None)
        engine.db.kv_set("emergency", False)
        engine._emergency.clear()
        if action == "disable":
            engine.store.update({"equity_goal_enabled": False} if kind == "goal" else {"equity_protect_enabled": False})
            cfg = _cfg(engine); cfg.pop(kind, None); engine.db.kv_set(CFG_KEY, cfg)
        else:
            _capture(engine, kind, acct, "new baseline after acknowledgement")
    engine.log("WARN", f"Equity kill-switch ({kind}) acknowledged and reset by user ({action}); trading mode remains OFF until you re-arm it")
    return {"ok": True, "mode": engine.mode}
