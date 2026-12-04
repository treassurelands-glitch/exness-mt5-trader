"""SQLite persistence: decision audit trail, idempotency keys, trade records, key/value state, event log."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Optional


class DB:
    def __init__(self, path):
        self.path = str(path)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, timeframe TEXT,
                bar_time TEXT, side TEXT, kind TEXT, accepted INTEGER, summary TEXT, detail TEXT);
            CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit(ts);
            CREATE INDEX IF NOT EXISTS ix_audit_sym ON audit(symbol);
            CREATE TABLE IF NOT EXISTS signals(key TEXT PRIMARY KEY, ts REAL, status TEXT);
            CREATE TABLE IF NOT EXISTS trades(ticket INTEGER PRIMARY KEY, symbol TEXT, side TEXT, volume REAL, entry REAL,
                initial_sl REAL, initial_tp REAL, risk_dist REAL, risk_money REAL, opened REAL, ref_price REAL,
                slippage_points REAL, mode TEXT, account INTEGER, signal_key TEXT, audit_id INTEGER);
            CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, level TEXT, msg TEXT);
            """)

    # ---- audit
    def audit(self, symbol, timeframe, bar_time, side, kind, accepted, summary, detail: dict) -> int:
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO audit(ts,symbol,timeframe,bar_time,side,kind,accepted,summary,detail) VALUES(?,?,?,?,?,?,?,?,?)",
                (time.time(), symbol, timeframe, bar_time, side, kind, int(bool(accepted)), summary, json.dumps(detail, default=str)))
            self.conn.commit()
            return cur.lastrowid

    def audit_list(self, limit=200, symbol: str = "", accepted: Optional[int] = None, kind: str = ""):
        q, a = "SELECT id,ts,symbol,timeframe,bar_time,side,kind,accepted,summary FROM audit WHERE 1=1", []
        if symbol:
            q += " AND symbol LIKE ?"; a.append(f"%{symbol}%")
        if accepted is not None:
            q += " AND accepted=?"; a.append(int(accepted))
        if kind:
            q += " AND kind=?"; a.append(kind)
        q += " ORDER BY id DESC LIMIT ?"; a.append(int(limit))
        with self._lock:
            return [dict(r) for r in self.conn.execute(q, a)]

    def audit_get(self, id_: int):
        with self._lock:
            r = self.conn.execute("SELECT * FROM audit WHERE id=?", (id_,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["detail"] = json.loads(d["detail"] or "{}")
        return d

    def setup_counts(self, since_ts: float) -> dict:
        with self._lock:
            rows = self.conn.execute("SELECT side, accepted, COUNT(*) n FROM audit WHERE kind='SETUP' AND ts>=? GROUP BY side, accepted", (since_ts,)).fetchall()
        out = {"BUY": {"accepted": 0, "rejected": 0}, "SELL": {"accepted": 0, "rejected": 0}, "unsided_rejected": 0}
        for r in rows:
            if r["side"] in ("BUY", "SELL"):
                out[r["side"]]["accepted" if r["accepted"] else "rejected"] += r["n"]
            else:
                out["unsided_rejected"] += r["n"]
        return out

    # ---- idempotency
    def claim_signal(self, key: str) -> bool:
        """True only for the first caller ever to claim this key (survives restarts)."""
        with self._lock:
            cur = self.conn.execute("INSERT OR IGNORE INTO signals(key,ts,status) VALUES(?,?,?)", (key, time.time(), "claimed"))
            self.conn.commit()
            return cur.rowcount == 1

    def signal_status(self, key: str, status: str):
        with self._lock:
            self.conn.execute("UPDATE signals SET status=? WHERE key=?", (status, key))
            self.conn.commit()

    def signal_seen(self, key: str) -> bool:
        with self._lock:
            return self.conn.execute("SELECT 1 FROM signals WHERE key=?", (key,)).fetchone() is not None

    # ---- trades
    def trade_add(self, **t):
        cols = ",".join(t)
        with self._lock:
            self.conn.execute(f"INSERT OR REPLACE INTO trades({cols}) VALUES({','.join('?' * len(t))})", list(t.values()))
            self.conn.commit()

    def trade_get(self, ticket: int):
        with self._lock:
            r = self.conn.execute("SELECT * FROM trades WHERE ticket=?", (ticket,)).fetchone()
        return dict(r) if r else None

    def trades_all(self):
        with self._lock:
            return [dict(r) for r in self.conn.execute("SELECT * FROM trades ORDER BY opened DESC")]

    def trades_count_since(self, ts: float) -> int:
        with self._lock:
            return self.conn.execute("SELECT COUNT(*) FROM trades WHERE opened>=?", (ts,)).fetchone()[0]

    # ---- kv / events
    def kv_get(self, k: str, default: Any = None):
        with self._lock:
            r = self.conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def kv_set(self, k: str, v: Any):
        with self._lock:
            self.conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", (k, json.dumps(v)))
            self.conn.commit()

    def event(self, level: str, msg: str):
        with self._lock:
            self.conn.execute("INSERT INTO events(ts,level,msg) VALUES(?,?,?)", (time.time(), level, msg))
            self.conn.execute("DELETE FROM events WHERE id < (SELECT MAX(id)-5000 FROM events)")
            self.conn.commit()

    def events(self, limit=200):
        with self._lock:
            return [dict(r) for r in self.conn.execute("SELECT ts,level,msg FROM events ORDER BY id DESC LIMIT ?", (limit,))]
