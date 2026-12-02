# -*- coding: utf-8 -*-
"""SQLite K-line cache for the Alpha158 engine (P0/P1).

Only standard-library dependencies. The main tkinter app does not import this
module; the standalone engine uses it to avoid re-fetching 3k+ stocks every run.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import threading
import time

import sb_data

DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "alpha158_cache.sqlite")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS kline (
    code TEXT PRIMARY KEY,
    fetched_at TEXT NOT NULL,
    count INTEGER NOT NULL,
    payload TEXT NOT NULL
);
"""


class KlineCache:
    def __init__(self, path: str = DEFAULT_PATH):
        self.path = str(path)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.execute(_SCHEMA)
            conn.execute("PRAGMA journal_mode=WAL")

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10.0)
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @staticmethod
    def _age_hours(text: str) -> float:
        try:
            then = dt.datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S")
            return (dt.datetime.now() - then).total_seconds() / 3600.0
        except Exception:
            return 1e9

    def get(self, code: str, max_age_hours: float = 6.0):
        code = sb_data.normalize_code(code)
        if not code:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT fetched_at, payload FROM kline WHERE code=?", (code,)
            ).fetchone()
        if not row:
            return None
        if max_age_hours is not None and self._age_hours(row[0]) > float(max_age_hours):
            return None
        try:
            raw = json.loads(row[1])
        except Exception:
            return None
        bars = []
        for item in raw:
            try:
                bars.append(sb_data.KlineBar(
                    date=str(item[0]), open=float(item[1]), close=float(item[2]),
                    high=float(item[3]), low=float(item[4]), volume=float(item[5]),
                    amount=float(item[6]) if len(item) > 6 else 0.0,
                ))
            except (TypeError, ValueError, IndexError):
                continue
        return bars or None

    def put(self, code: str, bars):
        code = sb_data.normalize_code(code)
        if not code or not bars:
            return False
        payload = [[b.date, b.open, b.close, b.high, b.low, b.volume, b.amount]
                   for b in bars]
        now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO kline(code, fetched_at, count, payload) VALUES(?,?,?,?) "
                "ON CONFLICT(code) DO UPDATE SET fetched_at=excluded.fetched_at, "
                "count=excluded.count, payload=excluded.payload",
                (code, now, len(bars), json.dumps(payload, ensure_ascii=False,
                                                  separators=(",", ":"))),
            )
        return True

    def get_or_fetch(self, code: str, count: int = 320,
                     max_age_hours: float = 6.0, retries: int = 2):
        code = sb_data.normalize_code(code)
        if not code:
            return None
        cached = self.get(code, max_age_hours=max_age_hours)
        if cached and len(cached) >= min(int(count), 60):
            return cached
        for attempt in range(max(1, int(retries) + 1)):
            try:
                bars = sb_data.fetch_kline(code, count=count, timeout=8.0)
            except Exception:
                bars = []
            if bars:
                self.put(code, bars)
                return bars
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
        return None

    def sync(self, codes, count: int = 320, max_age_hours: float = 6.0,
             progress=None):
        """Fetch missing/stale codes sequentially; return (ok, failed)."""
        ok, failed = [], []
        for i, code in enumerate(codes):
            bars = self.get_or_fetch(code, count=count,
                                     max_age_hours=max_age_hours)
            if bars:
                ok.append(code)
            else:
                failed.append(code)
            if progress and ((i + 1) % 20 == 0 or i + 1 == len(codes)):
                progress(i + 1, len(codes), len(ok), len(failed))
        return ok, failed

    def summary(self):
        with self._lock, self._connect() as conn:
            n, bars = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(count),0) FROM kline"
            ).fetchone()
            latest = conn.execute("SELECT MAX(fetched_at) FROM kline").fetchone()[0]
        return {"codes": int(n), "bars": int(bars), "latest": latest or ""}
