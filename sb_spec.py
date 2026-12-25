# -*- coding: utf-8 -*-
"""Alpha158 十只等权（规格策略）运行时支撑：等权指数、门控、目标波动、交易日历。

口径与 data/spec/backtest_spec.py 一致：
  门控   信号日等权指数收盘 > 自身 20 日均值
  波动率 w = min(1, 8% / 近 60 日等权指数年化波动)
  熔断   当年累计收益 ≤ -8% 后当年不再开新仓（由会话自己维护）
  持有   5 个交易日，第 6 个交易日开盘卖出
单笔预算：总资产 < 2×本金 → 本金/10；≥ 2×本金 → 总资产/10（保本金，用利润跑）。
"""
from __future__ import annotations

import datetime as _dt
import math
import os
import sqlite3
from decimal import Decimal, ROUND_HALF_UP

import numpy as np

DB_FILE = "alpha158_live.sqlite"

_CACHE = {"db": None, "mtime": None, "ew": None}
_PREV_CACHE = {"today": "", "prev": ""}


def _db_path(base_dir: str) -> str:
    return os.path.join(str(base_dir or ""), DB_FILE)


def ew_series(base_dir: str, days: int = 140):
    """从本地 sqlite 现算等权指数（用前复权收盘），返回 (dates, level)。

    只用最近 days 个交易日，够算 MA20 与 60 日波动即可。数据缺失时返回 (None, None)。
    """
    path = _db_path(base_dir)
    if not os.path.exists(path):
        return None, None
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    if _CACHE["db"] == path and _CACHE["mtime"] == mtime and _CACHE["ew"] is not None:
        return _CACHE["ew"]

    try:
        con = sqlite3.connect(path, timeout=15)
        try:
            rows = list(con.execute(
                "SELECT DISTINCT date FROM bars ORDER BY date DESC LIMIT ?", (int(days) + 1,)))
            dates = sorted(str(r[0]) for r in rows)
            if len(dates) < 25:
                return None, None
            prev_map, level, out_dates = {}, [], []
            for d in dates:
                cur = {str(c): float(v) for c, v in con.execute(
                    "SELECT code, q_c FROM bars WHERE date=?", (d,)) if v}
                if prev_map:
                    rets = [cur[c] / prev_map[c] for c in cur
                            if c in prev_map and prev_map[c] > 0 and cur[c] > 0]
                    # 复权价偶尔有整段重算，截断到涨跌停区间后再取均值，避免单日污染指数
                    arr = np.clip(np.asarray(rets, dtype="float64"), 0.89, 1.11) if rets else None
                    r = float(arr.mean()) - 1.0 if arr is not None and len(arr) else 0.0
                    level.append((level[-1] if level else 1.0) * (1.0 + r))
                    out_dates.append(d)
                prev_map = cur
        finally:
            con.close()
    except Exception:
        return None, None
    if len(level) < 25:
        return None, None
    _CACHE.update(db=path, mtime=mtime, ew=(out_dates, np.array(level, dtype="float64")))
    return _CACHE["ew"]


def gate_on(level, ma: int = 20) -> bool:
    if level is None or len(level) < ma + 1:
        return True
    return bool(level[-1] > float(np.mean(level[-ma - 1:-1])))


def vol_scale(level, target: float = 0.08, win: int = 60) -> float:
    """目标波动系数；数据不足按 1.0（不缩仓）。"""
    if level is None or len(level) < win + 2:
        return 1.0
    seg = np.asarray(level[-(win + 1):], dtype="float64")
    if np.any(seg <= 0):
        return 1.0
    rets = np.diff(seg) / seg[:-1]
    vol = float(np.std(rets) * math.sqrt(252))
    if vol <= 0:
        return 1.0
    return max(0.0, min(1.0, float(target) / vol))


def db_max_date(base_dir: str) -> str:
    """库内最新一根日线的日期；读不到返回 ''。"""
    path = _db_path(base_dir)
    if not os.path.exists(path):
        return ""
    try:
        con = sqlite3.connect(path, timeout=10)
        try:
            row = con.execute("SELECT MAX(date) FROM bars").fetchone()
            return str(row[0] or "") if row else ""
        finally:
            con.close()
    except Exception:
        return ""


def prev_trade_date(today: str | None = None) -> str:
    """上一个已收盘的交易日（严格早于 today）；取不到返回 ''。

    用上证指数日线判断：交易日盘中接口会带出当日未完成 bar，按 < today 过滤掉。
    结果按 today 缓存，跨日自动失效。
    """
    today = str(today or _dt.date.today().isoformat())
    if _PREV_CACHE["today"] == today and _PREV_CACHE["prev"]:
        return _PREV_CACHE["prev"]
    try:
        import sb_data
        bars = sb_data.fetch_kline("sh000001", period="day", count=10, timeout=6.0)
    except Exception:
        bars = []
    ds = sorted(str(b.date) for b in (bars or []) if str(b.date) < today)
    if not ds:
        return ""
    _PREV_CACHE.update(today=today, prev=ds[-1])
    return ds[-1]


def data_fresh(base_dir: str, today: str | None = None):
    """库内最新日期是否已覆盖上一个交易日。返回 (ok, db_date, expect)。

    DB 断更时门控/均线会停在旧日期上（曾把「该买」误判成「空仓」），
    所以库没跟上最近一个交易日一律视为不可交易；拿不到上一交易日也按不新鲜处理。
    """
    today = str(today or _dt.date.today().isoformat())
    db_date = db_max_date(base_dir)
    expect = prev_trade_date(today)
    if not db_date or not expect:
        return False, db_date, expect
    return db_date >= expect, db_date, expect


def trading_days(base_dir: str, d1: str, d2: str):
    """(d1, d2] 之间的交易日数量；库未覆盖到 d2 的部分按工作日折算。

    库断更时若只数库里的日期会永远是 0 → 持仓永远不到期、永不卖出，
    所以超出库内最新日期的部分按工作日估算（节假日会多算，但好过永远不到期）。
    """
    n_db = 0
    db_last = ""
    path = _db_path(base_dir)
    if os.path.exists(path):
        try:
            con = sqlite3.connect(path, timeout=10)
            try:
                db_last = str(con.execute("SELECT MAX(date) FROM bars").fetchone()[0] or "")
                n_db = int(con.execute(
                    "SELECT COUNT(DISTINCT date) FROM bars WHERE date>? AND date<=?",
                    (str(d1), str(d2))).fetchone()[0] or 0)
            finally:
                con.close()
        except Exception:
            pass
    try:
        a = _dt.date.fromisoformat(str(d1))
        b = _dt.date.fromisoformat(str(d2))
    except Exception:
        return n_db
    if b <= a:
        return 0
    start = a
    if db_last:
        try:
            start = max(a, _dt.date.fromisoformat(db_last))
        except Exception:
            start = a
    extra = 0
    cur = start + _dt.timedelta(days=1)
    while cur <= b:
        if cur.weekday() < 5:
            extra += 1
        cur += _dt.timedelta(days=1)
    return n_db + extra


def slot_budget(equity: float, init: float, slots: int) -> float:
    """单笔预算：未翻倍时只跑本金；总资产 ≥ 2×本金 后按总资产/仓位数复利。"""
    slots = max(1, int(slots))
    init = max(1.0, float(init))
    equity = float(equity or init)
    if equity < 2.0 * init:
        return init / slots
    return equity / slots


# ---------------- 涨跌停 / ST 规则 ----------------
def is_st_name(name: str) -> bool:
    """股票名称是否带 ST / *ST / SST（风险警示）。"""
    s = str(name or "").upper().replace(" ", "").replace("　", "")
    return "ST" in s


def limit_ratio(code: str, name: str = "") -> float:
    """按板块确定涨跌幅限制比例。

    主板 10%（含 ST/*ST，当前主板 ST 涨跌停同为 10%）；创业板 / 科创板 20%（含 ST）；
    北交所 30%。（新股无涨跌幅限制的极少数情况不进入本策略：候选要求 ≥121 根日线）
    """
    c = str(code or "").lower()
    if c.startswith(("sz300", "sz301", "sh688", "sh689")):
        return 0.20
    if c.startswith("bj"):
        return 0.30
    return 0.10


def limit_prices(code: str, prev_close: float, name: str = ""):
    """按昨收算涨跌停价：round(昨收 × (1 ± 比例), 2)，交易所口径四舍五入。

    返回 (涨停价, 跌停价)；昨收无效时返回 (0.0, 0.0)。
    """
    try:
        p = Decimal(str(prev_close))
    except Exception:
        return 0.0, 0.0
    if p <= 0:
        return 0.0, 0.0
    r = Decimal(str(limit_ratio(code, name)))
    one = Decimal("1")
    q = Decimal("0.01")
    up = (p * (one + r)).quantize(q, rounding=ROUND_HALF_UP)
    down = (p * (one - r)).quantize(q, rounding=ROUND_HALF_UP)
    return float(up), float(down)


def prev_close_from_db(base_dir: str, code: str, date: str | None = None) -> float:
    """从行情库取 date 之前最后一个交易日的原始收盘价（不复权），取不到返回 0。"""
    path = _db_path(base_dir)
    if not path or not os.path.exists(path):
        return 0.0
    date = str(date or _dt.date.today().isoformat())
    try:
        con = sqlite3.connect(path, timeout=10)
        try:
            row = con.execute(
                "SELECT raw_c FROM bars WHERE code=? AND date<? ORDER BY date DESC LIMIT 1",
                (str(code), date)).fetchone()
            return float(row[0] or 0.0) if row else 0.0
        finally:
            con.close()
    except Exception:
        return 0.0
