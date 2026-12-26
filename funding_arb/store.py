"""SQLite: история сканов (для устойчивости связок) и бумажные позиции."""

from __future__ import annotations

import json
import os
import sqlite3
import time

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (ts INTEGER PRIMARY KEY, n_quotes INTEGER, venues TEXT);
CREATE TABLE IF NOT EXISTS opps (
    ts INTEGER, key TEXT, gross_apr REAL, net_apr REAL,
    short_rate REAL, long_rate REAL, short_iv REAL, long_iv REAL, basis REAL,
    PRIMARY KEY (ts, key));
CREATE INDEX IF NOT EXISTS opps_key ON opps(key, ts);
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT, asset TEXT, short_venue TEXT, long_venue TEXT,
    short_symbol TEXT, long_symbol TEXT, short_mult REAL, long_mult REAL,
    short_iv REAL, long_iv REAL,
    qty REAL,                      -- монет актива на каждой ноге (дельта-нейтрально)
    entry_ts INTEGER, entry_short REAL, entry_long REAL,
    fees REAL DEFAULT 0, funding REAL DEFAULT 0,
    last_short_rate REAL, last_long_rate REAL, last_ts INTEGER,
    last_short_px REAL, last_long_px REAL,
    worst_leg_move REAL DEFAULT 0, below_exit INTEGER DEFAULT 0,
    status TEXT DEFAULT 'open',    -- open / closed
    exit_ts INTEGER, exit_short REAL, exit_long REAL, exit_reason TEXT, pnl REAL);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""


class Store:
    def __init__(self, path: str = config.DB_PATH):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for col in ("min_hold_until INTEGER", "below_since INTEGER", "neg_since INTEGER", "anomaly TEXT"):
            try:
                self.db.execute(f"ALTER TABLE positions ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass                                   # колонка уже есть
        self.db.commit()

    # ── сканы ──
    def save_scan(self, ts: int, n_quotes: int, venues: dict, opps: list) -> None:
        self.db.execute("INSERT OR REPLACE INTO scans VALUES (?,?,?)",
                        (ts, n_quotes, json.dumps(venues)))
        self.db.executemany(
            "INSERT OR REPLACE INTO opps VALUES (?,?,?,?,?,?,?,?,?)",
            [(ts, o.key, o.gross_apr, o.net_apr, o.short.rate, o.long.rate,
              o.short.interval_h, o.long.interval_h, o.basis) for o in opps])
        # храним 30 дней — этого хватает для вердикта и не раздувает диск
        cutoff = ts - 30 * 86400
        self.db.execute("DELETE FROM opps WHERE ts < ?", (cutoff,))
        self.db.execute("DELETE FROM scans WHERE ts < ?", (cutoff,))
        self.db.commit()

    def persistence(self, key: str, now: int, window_sec: int = 3600) -> float:
        """Доля сканов за последний час, где связка была выше порога."""
        total = self.db.execute("SELECT COUNT(*) FROM scans WHERE ts > ?",
                                (now - window_sec,)).fetchone()[0]
        if total < 3:
            return 0.0
        hits = self.db.execute("SELECT COUNT(*) FROM opps WHERE key=? AND ts > ? AND gross_apr >= ?",
                               (key, now - window_sec, config.MIN_GROSS_APR)).fetchone()[0]
        return hits / total

    def first_scan_ts(self) -> int | None:
        r = self.db.execute("SELECT MIN(ts) FROM scans").fetchone()[0]
        return int(r) if r else None

    # ── позиции ──
    def open_positions(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM positions WHERE status='open'").fetchall()

    def closed_positions(self, since: int = 0) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM positions WHERE status='closed' AND entry_ts >= ? ORDER BY exit_ts",
                               (since,)).fetchall()

    def last_exit(self, asset: str) -> int:
        r = self.db.execute("SELECT MAX(exit_ts) FROM positions WHERE asset=? AND status='closed'", (asset,)).fetchone()[0]
        return int(r or 0)

    def insert_position(self, **kw) -> None:
        cols = ",".join(kw)
        self.db.execute(f"INSERT INTO positions ({cols}) VALUES ({','.join('?' * len(kw))})",
                        tuple(kw.values()))
        self.db.commit()

    def update_position(self, pid: int, **kw) -> None:
        sets = ",".join(f"{k}=?" for k in kw)
        self.db.execute(f"UPDATE positions SET {sets} WHERE id=?", (*kw.values(), pid))
        self.db.commit()

    # ── ключ-значение (время последней сводки, алерты) ──
    def get(self, k: str, default=None):
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, k: str, v) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, json.dumps(v)))
        self.db.commit()

    @staticmethod
    def now() -> int:
        return int(time.time())
