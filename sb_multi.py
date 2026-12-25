# -*- coding: utf-8 -*-
"""多算法模拟盘底座。

每个算法一个独立账本文件：
  paper_sessions/alpha158.json
  paper_sessions/algo_a.json
  paper_sessions/dual1.json

现金、持仓、成交、净值、股票池均按 session 隔离；同一股票可以被多个算法分别持有，
不合并、不净额、不共享现金。旧 paper_account.json / paper_dual.json 只在首次启动时
导入为 algo_a / dual1 快照，之后由各 session 自己记账。
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import shutil
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import sb_data as D
import sb_paper
import sb_dual
import sb_spec as SP
from sb_ui import BaseDialog
from sb_widgets import CanvasButton, setup_ttk
from sb_theme import set_topmost

SESSION_DIR = "paper_sessions"
_REFRESH_SAVE_TS = {}          # 会话 id -> 上次因刷新落盘的时间戳（刷新落盘限频 15 秒）
INDEX_FILE = "paper_sessions.json"
PICKS_FILE = "alpha158_picks_latest.json"
ALPHA158_MIN_PRICE = 2.0

DEFAULT_SESSIONS = (
    {"id": "alpha158", "name": "Alpha158 低波5", "algo": "alpha158",
     "init_cash": 30000.0, "max_positions": 5, "sizing_mode": "fixed",
     "per_trade_amount": 6000.0, "per_trade_pct": 20.0, "max_single_pct": 50.0,
     "stop_pct": 7.0, "hold_days": 5, "slippage_bps": 0.0,
     "commission_rate": 0.00025, "min_commission": 5.0, "stamp_duty": 0.001,
     "pool": [], "pool_mode": "auto", "source": "alpha158"},
    {"id": "algo_a", "name": "算法 A 狙击", "algo": "algo_a",
     "init_cash": 30000.0, "max_positions": 5, "sizing_mode": "pct",
     "per_trade_amount": 0.0, "per_trade_pct": 20.0, "max_single_pct": 50.0,
     "stop_pct": 7.0, "hold_days": 5, "slippage_bps": 0.0,
     "commission_rate": 0.00025, "min_commission": 5.0, "stamp_duty": 0.001,
     "pool": [], "pool_mode": "manual", "source": "legacy_account"},
    {"id": "dual1", "name": "DUAL-1 双动量", "algo": "dual1",
     "init_cash": 30000.0, "max_positions": 2, "sizing_mode": "pct",
     "per_trade_amount": 0.0, "per_trade_pct": 47.5, "max_single_pct": 50.0,
     "stop_pct": 15.0, "hold_days": 0, "slippage_bps": 10.0,
     "commission_rate": 0.00025, "min_commission": 5.0, "stamp_duty": 0.001,
     "pool": ["sh510300", "sh510500", "sz159915", "sz159949",
              "sh512100", "sh588000", "sh518880", "sh511010", "sh511260"],
     "pool_mode": "fixed", "source": "legacy_dual"},
    # 规格策略：每日打分前 10 等权、5 个交易日轮动，MA20 门控 + 年内 -8% 熔断。
    # vol_target 默认关：3 万本金档 vol target 会把单笔压到 3000×0.30≈900 元，A 股一手都买不进；
    # 本金 ≥10 万后再把 vol_target 置 True（此时单笔 ≈3000 元，8% 目标波动才生效）。
    # min_price：低价股过滤，开盘价低于 2 元不买。
    {"id": "spec158", "name": "Alpha158 十只等权", "algo": "spec158",
     "init_cash": 30000.0, "max_positions": 10, "sizing_mode": "fixed",
     "per_trade_amount": 3000.0, "per_trade_pct": 10.0, "max_single_pct": 50.0,
     "stop_pct": 7.0, "hold_days": 5, "slippage_bps": 0.0,
     "commission_rate": 0.0000791, "min_commission": 5.0, "stamp_duty": 0.0005,
     "vol_target": False, "min_price": 2.0,
     "pool": [], "pool_mode": "auto", "source": "spec158"},
)


def _today() -> str:
    return dt.date.today().isoformat()


def _market_open(now=None) -> bool:
    now = now or dt.datetime.now()
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    return (9 * 60 + 30 <= mins < 11 * 60 + 30) or (13 * 60 <= mins < 14 * 60 + 57)


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _i(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


class PaperSession:
    """单算法账本；不依赖 Tk，可单独测试。"""

    def __init__(self, base_dir: str, cfg: dict):
        self.base_dir = str(base_dir)
        self.dir = os.path.join(self.base_dir, SESSION_DIR)
        self.id = str(cfg["id"])
        self.cfg = self._norm(cfg)
        self.path = os.path.join(self.dir, self.id + ".json")
        self._lock = threading.RLock()
        self.state = self._load()
        self.save()

    @staticmethod
    def _norm(cfg):
        c = dict(cfg)
        c["id"] = str(c.get("id") or "session")
        c["name"] = str(c.get("name") or c["id"])
        c["algo"] = str(c.get("algo") or c["id"])
        c["init_cash"] = max(1000.0, _f(c.get("init_cash"), 30000.0))
        c["max_positions"] = max(1, min(30, _i(c.get("max_positions"), 5)))
        c["sizing_mode"] = "fixed" if str(c.get("sizing_mode")) == "fixed" else "pct"
        c["per_trade_amount"] = max(0.0, _f(c.get("per_trade_amount"), 0.0))
        c["per_trade_pct"] = max(0.0, min(100.0, _f(c.get("per_trade_pct"), 20.0)))
        c["max_single_pct"] = max(1.0, min(100.0, _f(c.get("max_single_pct"), 50.0)))
        c["stop_pct"] = max(0.0, min(50.0, _f(c.get("stop_pct"), 7.0)))
        c["hold_days"] = max(0, _i(c.get("hold_days"), 5))
        c["slippage_bps"] = max(0.0, min(100.0, _f(c.get("slippage_bps"), 0.0)))
        c["commission_rate"] = max(0.0, _f(c.get("commission_rate"), 0.00025))
        c["min_commission"] = max(0.0, _f(c.get("min_commission"), 5.0))
        c["stamp_duty"] = max(0.0, _f(c.get("stamp_duty"), 0.001))
        c["min_price"] = max(0.0, _f(c.get("min_price"), 2.0 if c["id"] == "spec158" else 0.0))
        c["pool"] = [str(x) for x in (c.get("pool") or []) if str(x)]
        c["source"] = str(c.get("source") or "")
        return c

    def _blank(self):
        now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return {
            "version": 1, "id": self.id, "config": self.cfg,
            "cash": float(self.cfg["init_cash"]), "running": False,
            "created_at": now, "updated_at": now, "trade_date": "",
            "positions": {}, "trades": [], "rejects": [], "equity": [],
            "last_signal_date": "",
        }

    def _load(self):
        base = self._blank()
        if not os.path.exists(self.path):
            return base
        try:
            with open(self.path, encoding="utf-8-sig") as f:
                raw = json.load(f)
        except Exception:
            try:
                with open(self.path + ".tmp", encoding="utf-8-sig") as f:
                    raw = json.load(f)        # 正式文件写残时回退到 .tmp 兜底
            except Exception:
                return base
        if not isinstance(raw, dict):
            return base
        base.update({k: raw.get(k, base[k]) for k in base})
        base["cash"] = max(0.0, _f(base.get("cash"), self.cfg["init_cash"]))
        base["running"] = bool(base.get("running", False))
        base["positions"] = self._norm_positions(base.get("positions"))
        for key in ("trades", "rejects", "equity"):
            base[key] = list(base.get(key) or [])
        return base

    def _norm_positions(self, raw):
        out = {}
        for code, p in (raw or {}).items():
            if not isinstance(code, str) or not isinstance(p, dict):
                continue
            shares = max(0, _i(p.get("shares"), 0))
            if shares <= 0:
                continue
            out[code] = {
                "code": code, "name": str(p.get("name") or ""),
                "shares": shares, "available": max(0, min(shares, _i(p.get("available"), shares))),
                "avg_cost": max(0.0, _f(p.get("avg_cost"), 0.0)),
                "buy_date": str(p.get("buy_date") or ""),
                "stop": max(0.0, _f(p.get("stop"), 0.0)),
                "last_price": max(0.0, _f(p.get("last_price"), p.get("avg_cost") or 0.0)),
                "peak": max(0.0, _f(p.get("peak"), p.get("avg_cost") or 0.0)),
            }
        return out

    def save(self):
        with self._lock:
            self.state["config"] = self.cfg
            self.state["updated_at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            os.makedirs(self.dir, exist_ok=True)
            text = json.dumps(self.state, ensure_ascii=False, indent=2)
            tmp = self.path + ".tmp"
            # 先落一份 .tmp 兜底，再原地覆盖正式文件。
            # 不用 os.replace：它会删掉旧文件，本机的文件保护钩子会把被删文件丢进回收站
            # （refresh 每 1.5 秒存一次 → 每秒 2 个 alpha158.json/spec158.json 刷爆回收站）。
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(text)

    # ---------------- 账本 ----------------
    def total_equity(self):
        return float(self.state["cash"]) + sum(
            _f(p.get("last_price"), p.get("avg_cost")) * _i(p.get("shares"), 0)
            for p in self.state["positions"].values())

    def position_count(self):
        return len(self.state["positions"])

    def set_running(self, on: bool):
        self.state["running"] = bool(on)
        self.save()

    def set_pool(self, codes):
        self.cfg["pool"] = [str(c) for c in codes if str(c)]
        self.save()

    def apply_cfg(self, cfg):
        self.cfg = self._norm(cfg)
        self.save()

    def reset(self):
        keep = dict(self.cfg)
        self.state = self._blank()
        self.cfg = keep
        self.save()

    def roll_day(self, date=None):
        date = str(date or _today())
        if self.state.get("trade_date") == date:
            return
        for p in self.state["positions"].values():
            if str(p.get("buy_date") or "") < date:
                p["available"] = _i(p.get("shares"), 0)
        self.state["trade_date"] = date
        self.save()

    def _reject(self, code, price, reason, detail=""):
        self.state["rejects"].append({
            "time": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "code": code, "price": round(_f(price), 3),
            "reason": reason, "detail": detail,
        })
        self.state["rejects"] = self.state["rejects"][-500:]
        self.save()

    def _fee_buy(self, amount):
        return max(_f(self.cfg["min_commission"]), amount * _f(self.cfg["commission_rate"]))

    def _fee_sell(self, amount):
        return (max(_f(self.cfg["min_commission"]), amount * _f(self.cfg["commission_rate"]))
                + amount * _f(self.cfg["stamp_duty"]))

    def budget(self):
        if self.cfg["sizing_mode"] == "fixed":
            return min(float(self.cfg["per_trade_amount"]), self.state["cash"])
        return max(0.0, self.total_equity() * float(self.cfg["per_trade_pct"]) / 100.0)

    def _quote_limits(self, code, quote, date=None, name=""):
        """涨跌停价：优先用昨收按板块规则现算，缺失再退回行情自带的涨跌停价。"""
        if quote is None:
            return 0.0, 0.0
        nm = str(getattr(quote, "name", "") or name or "")
        prev = _f(getattr(quote, "prev_close", 0.0), 0.0)
        if prev <= 0:
            prev = SP.prev_close_from_db(self.base_dir, code, date)
        if prev > 0:
            lu, ld = SP.limit_prices(code, prev, nm)
            if lu > 0 and ld > 0:
                return lu, ld
        return (_f(getattr(quote, "limit_up", 0.0), 0.0),
                _f(getattr(quote, "limit_down", 0.0), 0.0))

    def buy(self, code, name, price, date=None, budget=None, stop_pct=None, reason="手动买入",
            quote=None):
        date = str(date or _today())
        price = _f(price)
        if not self.state["running"]:
            self._reject(code, price, "未启动", self.cfg["name"])
            return False
        if price <= 0:
            self._reject(code, price, "无有效价格")
            return False
        limit_up, _ = self._quote_limits(code, quote, date, name)
        if limit_up > 0 and price >= limit_up - 0.005:
            self._reject(code, price, "涨停不可买", "涨停价 %.2f" % limit_up)
            return False
        if self.cfg["pool"] and code not in self.cfg["pool"]:
            self._reject(code, price, "不在股票池", code)
            return False
        if code in self.state["positions"]:
            self._reject(code, price, "已有持仓", "同一算法不重复加仓")
            return False
        if len(self.state["positions"]) >= int(self.cfg["max_positions"]):
            self._reject(code, price, "持仓已满", str(self.cfg["max_positions"]))
            return False
        slip = price * (1.0 + _f(self.cfg["slippage_bps"]) / 10000.0)
        budget = _f(budget, self.budget())
        budget = min(budget, self.state["cash"])
        shares = int(math.floor(budget / slip / 100.0) * 100)
        if shares < 100:
            self._reject(code, price, "不足1手", "预算 %.2f" % budget)
            return False
        amount = shares * slip
        fee = self._fee_buy(amount)
        if amount + fee > self.state["cash"] + 1e-6:
            shares -= 100
            amount = shares * slip
            fee = self._fee_buy(amount)
            if shares < 100 or amount + fee > self.state["cash"]:
                self._reject(code, price, "资金不足", "需 %.2f" % (amount + fee))
                return False
        self.state["cash"] -= amount + fee
        stop = _f(stop_pct, self.cfg["stop_pct"])
        self.state["positions"][code] = {
            "code": code, "name": str(name or code), "shares": shares, "available": 0,
            "avg_cost": round(amount / shares, 4), "buy_date": date,
            "stop": round(slip * (1.0 - stop / 100.0), 3) if stop > 0 else 0.0,
            "last_price": round(slip, 3), "peak": round(slip, 3),
        }
        self.state["trades"].append({
            "time": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "date": date,
            "side": "BUY", "code": code, "name": str(name or code), "price": round(slip, 3),
            "shares": shares, "amount": round(amount, 2), "fee": round(fee, 2),
            "reason": reason,
        })
        self.save()
        return True

    def sell(self, code, price, date=None, reason="手动卖出", quote=None):
        date = str(date or _today())
        p = self.state["positions"].get(code)
        if not p:
            self._reject(code, price, "无持仓")
            return False
        if str(p.get("buy_date") or "") >= date:
            self._reject(code, price, "T+1不可卖", "买入日 %s" % p.get("buy_date"))
            return False
        price = _f(price)
        if price <= 0:
            self._reject(code, price, "无有效价格")
            return False
        _, limit_down = self._quote_limits(code, quote, date, p.get("name") or "")
        if limit_down > 0 and price <= limit_down + 0.005:
            self._reject(code, price, "跌停不可卖", "跌停价 %.2f" % limit_down)
            return False
        shares = _i(p.get("shares"), 0)
        slip = price * (1.0 - _f(self.cfg["slippage_bps"]) / 10000.0)
        amount = shares * slip
        fee = self._fee_sell(amount)
        cost = _f(p.get("avg_cost"), 0.0) * shares
        pnl = amount - fee - cost
        self.state["cash"] += amount - fee
        self.state["trades"].append({
            "time": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "date": date,
            "side": "SELL", "code": code, "name": p.get("name") or code,
            "price": round(slip, 3), "shares": shares, "amount": round(amount, 2),
            "fee": round(fee, 2), "pnl": round(pnl, 2), "reason": reason,
        })
        del self.state["positions"][code]
        self.save()
        return True

    def mark(self, quotes):
        for code, p in list(self.state["positions"].items()):
            q = quotes.get(code) if quotes else None
            price = _f(getattr(q, "price", 0.0), 0.0) if q is not None else 0.0
            if price > 0:
                p["last_price"] = round(price, 3)
                p["peak"] = max(_f(p.get("peak"), price), price)
        self.save()

    def check_exits(self, quotes, date=None):
        date = str(date or _today())
        for code, p in list(self.state["positions"].items()):
            price = _f(getattr(quotes.get(code), "price", 0.0), 0.0) if quotes else 0.0
            if price <= 0:
                continue
            stop = _f(p.get("stop"), 0.0)
            if stop > 0 and price <= stop:
                self.sell(code, price, date, "跌破止损 %.2f" % stop, quote=quotes.get(code) if quotes else None)
                continue
            hold = _i(self.cfg["hold_days"], 0)
            if hold > 0:
                try:
                    held = (dt.date.fromisoformat(date) - dt.date.fromisoformat(str(p.get("buy_date")))).days
                except Exception:
                    held = 0
                if held >= hold:
                    self.sell(code, price, date, "持有满 %d 日" % hold,
                              quote=quotes.get(code) if quotes else None)


class SpecSession(PaperSession):
    """Alpha158 十只等权（规格策略）：开盘成交、5 个交易日持有、门控/波动率/熔断。

    与其它会话的差别：
      1. 买入、卖出都按当日开盘价（行情缺开盘价时回退最新价）
      2. 持满 cfg["hold_days"] 个**交易日**后，下一个交易日开盘卖出（不是自然日）
      3. 每日首次开盘执行时先判门控（等权指数 > MA20）与年内熔断（≤ -8% 停开新仓）；
       数据库没跟上上一个交易日时一律不开仓（避免拿旧数据算出门控）
    4. 目标波动系数 w = min(1, 8% / 60 日等权指数年化波动) 仅当 cfg["vol_target"]=True 才乘；
       3 万本金档默认关（w=1），否则单笔 ≈900 元连一手都买不进
    5. 单笔预算 = 本金/10；总资产翻倍后改按 总资产/10（保本金，用利润跑）
    6. 信号必须是上一交易日的（信号日 != 上一交易日 → 不交易）
    7. 低价股过滤：开盘价 < cfg["min_price"]（默认 2 元）不买，记入拒单
    8. ST 过滤：股票名称含 ST / *ST 不买，记入拒单
    9. 涨跌停：按前收盘价 × 板块涨跌幅比例四舍五入算涨跌停价（主板 10%，含 ST/*ST /
       创业板科创板 20% / 北交所 30%）；开盘涨停买不进（顺延下一候选），开盘跌停卖不出（次日再试）
    """

    def _blank(self):
        base = super()._blank()
        base["spec"] = {"trip_year": "", "trip_hit": False,
                        "year_start": float(self.cfg["init_cash"]),
                        "last_open_date": "", "gate": None, "w": 1.0, "note": "",
                        "data_date": ""}
        return base

    def _load(self):
        st = super()._load()
        sp = st.get("spec")
        if not isinstance(sp, dict):
            sp = {}
        sp.setdefault("trip_year", "")
        sp.setdefault("trip_hit", False)
        sp.setdefault("year_start", float(self.cfg["init_cash"]))
        sp.setdefault("last_open_date", "")
        sp.setdefault("gate", None)
        sp.setdefault("w", 1.0)
        sp.setdefault("note", "")
        sp.setdefault("data_date", "")
        st["spec"] = sp
        # 旧版每次界面刷新都往 equity 追加一条，同一天会堆出上千条重复净值；
        # 按日期去重（同一天保留最后一条），净值曲线/最大回撤才不会被拉平
        dedup = {}
        for e in st.get("equity") or []:
            if isinstance(e, dict) and e.get("date"):
                dedup[str(e.get("date"))] = e
        st["equity"] = [dedup[k] for k in sorted(dedup)]
        return st

    # ---------- 工具 ----------
    @staticmethod
    def _open_px(q):
        if q is None:
            return 0.0
        px = _f(getattr(q, "open", 0.0), 0.0)
        if px <= 0:
            px = _f(getattr(q, "price", 0.0), 0.0)
        return px

    def check_exits(self, quotes, date=None):
        """盘中只做止损；满持仓天数的卖出在次日开盘执行（见 execute_open）。"""
        date = str(date or _today())
        for code, p in list(self.state["positions"].items()):
            q = quotes.get(code) if quotes else None
            price = _f(getattr(q, "price", 0.0), 0.0) if q is not None else 0.0
            stop = _f(p.get("stop"), 0.0)
            if price > 0 and stop > 0 and price <= stop:
                self.sell(code, price, date, "跌破止损 %.2f" % stop, quote=q)

    def _sync_trip(self, date):
        sp = self.state["spec"]
        year = str(date)[:4]
        eq = self.total_equity()
        if sp.get("trip_year") != year:
            sp["trip_year"] = year
            sp["year_start"] = _f(eq, self.cfg["init_cash"])
            sp["trip_hit"] = False
        start = _f(sp.get("year_start"), self.cfg["init_cash"])
        if not sp.get("trip_hit") and start > 0 and eq <= start * (1.0 - 0.08):
            sp["trip_hit"] = True
            sp["note"] = "年内回撤触发熔断（%s），本年停开新仓" % year
        return sp

    def execute_open(self, quotes, date=None, picks=None, signal_date=""):
        """每个交易日开盘执行一次：先卖后买。返回 (卖出数, 买入数, 说明)。"""
        date = str(date or _today())
        quotes = quotes or {}
        self.roll_day(date)
        self.mark(quotes)

        # 1) 卖出：持满交易日按开盘价，止损在 check_exits 处理
        sold = 0
        hold_td = max(1, _i(self.cfg.get("hold_days"), 5))
        for code, p in list(self.state["positions"].items()):
            q = quotes.get(code)
            if q is None:
                continue
            held = SP.trading_days(self.base_dir, str(p.get("buy_date") or ""), date)
            if held < hold_td:
                continue
            px = self._open_px(q)
            if px <= 0:
                continue
            if self.sell(code, px, date, "持有满 %d 个交易日" % hold_td, quote=q):
                sold += 1

        # 2) 风控状态：门控关 / 熔断 / 数据过期时仓位系数直接归零，只卖不买
        sp = self._sync_trip(date)
        dates, level = SP.ew_series(self.base_dir)
        fresh, db_date, expect = SP.data_fresh(self.base_dir, date)
        # 数据不新鲜时门控不认：拿旧日期算出来的「开/关」都不能用来开仓
        gate = SP.gate_on(level) if (level is not None and fresh) else False
        # vol target 只在配置打开时才乘；3 万本金档固定 w=1（见 DEFAULT_SESSIONS 注释）
        w = SP.vol_scale(level) if (self.cfg.get("vol_target") and level is not None) else 1.0
        if sp.get("trip_hit") or not gate:
            w = 0.0
        sp["gate"] = bool(gate)
        sp["w"] = round(float(w), 3)
        sp["data_date"] = db_date or ""
        sp["last_open_date"] = date
        self.save()

        if not self.state.get("running"):
            return sold, 0, "会话未启动"
        if not fresh:
            sp["note"] = "数据过期（库内最新 %s，应为 %s），禁止开仓" % (
                db_date or "--", expect or "--")
            self.save()
            return sold, 0, sp["note"]
        if sp.get("trip_hit"):
            return sold, 0, "年内熔断生效（w=0），只卖不买"
        if not gate:
            return sold, 0, "等权指数跌破 MA20，门控关闭（w=0），只卖不买"
        if signal_date and self.state.get("last_signal_date") == signal_date:
            return sold, 0, "信号 %s 已执行过" % signal_date
        if signal_date and signal_date != expect:
            sp["note"] = "信号日 %s 不是上一交易日 %s，信号已过期，不交易" % (signal_date, expect)
            self.save()
            return sold, 0, sp["note"]

        # 3) 买入：按分数顺序，跳涨停/停牌，直到持仓满
        codes = [str(c) for c in (picks or []) if c]
        if not codes:
            return sold, 0, "无候选股"
        eq = self.total_equity()
        budget = SP.slot_budget(eq, self.cfg["init_cash"], _i(self.cfg["max_positions"], 10)) * w
        min_px = _f(self.cfg.get("min_price"), 0.0)
        bought = 0
        for code in codes:
            if len(self.state["positions"]) >= _i(self.cfg["max_positions"], 10):
                break
            q = quotes.get(code)
            if q is None:
                continue
            px = self._open_px(q)
            if px <= 0:
                continue
            name = str(getattr(q, "name", code) or code)
            if SP.is_st_name(name):
                self._reject(code, px, "ST股过滤", "名称含 ST：%s" % name)
                continue
            if min_px > 0 and px < min_px:
                self._reject(code, px, "低价股过滤", "开盘价 %.2f < %.2f" % (px, min_px))
                continue
            if self.buy(code, name, px, date=date, budget=budget,
                        reason="规格策略 %s" % (signal_date or date), quote=q):
                bought += 1
        sp["last_open_date"] = date
        if signal_date:
            self.state["last_signal_date"] = signal_date
        sp["note"] = "门控开 · w=%.2f · 本次买 %d 卖 %d" % (w, bought, sold)
        self.save()
        return sold, bought, sp["note"]


class EngineSession:
    """把原有 PaperEngine / DualEngine 包成独立 session。

    账本仍是各自的 JSON 文件，不与旧窗口共用；但复用原算法的信号和撮合逻辑。
    """

    def __init__(self, app, base_dir, cfg):
        self.app = app
        self.base_dir = base_dir
        self.cfg = dict(cfg)
        self.id = str(cfg["id"])
        self.algo = str(cfg.get("algo") or self.id)
        self.kind = "dual" if self.algo == "dual1" else "paper"
        self.dir = os.path.join(base_dir, SESSION_DIR)
        self.path = os.path.join(self.dir, self.id + "_engine.json")
        if self.kind == "dual":
            self.cfg.setdefault("top_n", int(self.cfg.get("max_positions") or 2))
            self.engine = sb_dual.DualEngine(app, path=self.path, settings=self.cfg)
        else:
            self.engine = sb_paper.PaperEngine(app, path=self.path, settings=self.cfg)

    @property
    def state(self):
        st = self.engine.stats()
        positions = {}
        for r in self.engine.position_rows():
            lots = int(r.get("lots") or 0)
            positions[str(r.get("code"))] = {
                "code": r.get("code"), "name": r.get("name") or r.get("code"),
                "shares": lots * 100, "available": int(r.get("available") or 0) * 100,
                "avg_cost": float(r.get("avg") or 0.0), "buy_date": str(r.get("first") or ""),
                "stop": float(r.get("stop") or 0.0),
                "last_price": float(r.get("price") or 0.0),
                "peak": float(r.get("peak") or 0.0),
            }
        return {
            "cash": float(st.get("cash") or 0.0),
            "running": bool(st.get("running")),
            "init_cash": float(st.get("init_cash") or self.cfg["init_cash"]),
            "positions": positions,
            "trades": self.engine.account.get("trades") or [],
            "equity": self.engine.account.get("equity") or [],
        }

    def total_equity(self):
        return float(self.engine.stats().get("equity") or 0.0)

    def position_count(self):
        return int(self.engine.stats().get("position_count") or 0)

    def set_running(self, on):
        self.engine.set_running(bool(on))

    def reset(self):
        self.engine.reset()

    def set_pool(self, codes, mode="manual"):
        self.cfg["pool"] = [str(c) for c in codes if str(c)]
        self.cfg["pool_mode"] = mode
        self.apply_cfg(self.cfg)

    def save(self):
        try:
            self.engine._save()
        except Exception:
            pass

    def apply_cfg(self, cfg):
        self.cfg = dict(cfg)
        if self.kind == "dual":
            self.cfg.setdefault("top_n", int(self.cfg.get("max_positions") or 2))
            self.engine.settings = self.engine._norm_settings(self.cfg)
        else:
            self.engine.settings = self.engine._norm_settings(self.cfg)
        self.save()

    def on_quotes(self, quotes):
        self.engine.on_quotes(quotes)


class MultiPaper:
    """管理多个独立 session：Alpha158 用通用账本，A/DUAL 复用原引擎独立账本。"""

    def __init__(self, app):
        self.app = app
        self.base_dir = str(getattr(app, "base_dir", "") or os.path.dirname(os.path.abspath(__file__)))
        self.index_path = os.path.join(self.base_dir, INDEX_FILE)
        self.sessions = {}
        self._lock = threading.RLock()
        os.makedirs(os.path.join(self.base_dir, SESSION_DIR), exist_ok=True)
        saved = self._read_index()
        for base in DEFAULT_SESSIONS:
            cfg = dict(base)
            cfg.update(saved.get(base["id"], {}))
            if base["id"] in ("algo_a", "dual1"):
                self._seed_engine_ledger(base["id"])
                if base["id"] == "algo_a":
                    cfg = self._seed_a_pool(cfg)
                else:
                    cfg["pool"] = list(base["pool"])
                    cfg["pool_mode"] = "fixed"
                self.sessions[base["id"]] = EngineSession(self.app, self.base_dir, cfg)
            elif base["id"] == "spec158":
                self.sessions[base["id"]] = SpecSession(self.base_dir, self._with_fees(cfg))
            else:
                self.sessions[base["id"]] = PaperSession(self.base_dir, cfg)
        self.save_index()
        self._backup_legacy()

    def _with_fees(self, cfg):
        """规格会话的成本跟随设置页手续费（股票佣金/起收/印花税）。"""
        out = dict(cfg)
        fees = (getattr(self.app, "cfg", {}) or {}).get("fees") or {}
        if isinstance(fees, dict) and fees:
            out["commission_rate"] = max(0.0, _f(fees.get("stock_rate"), out["commission_rate"]))
            out["min_commission"] = max(0.0, _f(fees.get("stock_min"), out["min_commission"]))
            out["stamp_duty"] = max(0.0, _f(fees.get("stamp_rate"), out["stamp_duty"]))
        return out

    def _backup_legacy(self):
        """旧根账本只做一次只读备份，不删除、不再写入。"""
        for fname in ("paper_account.json", "paper_dual.json"):
            path = os.path.join(self.base_dir, fname)
            bak = path + ".bak-v2.1.2"
            if os.path.exists(path) and not os.path.exists(bak):
                try:
                    shutil.copy2(path, bak)
                except Exception:
                    pass

    def _seed_a_pool(self, cfg):
        """算法 A 首次接入 P3 时，把当前自选+旧持仓迁成独立池；只做一次。"""
        if cfg.get("pool_seeded"):
            return cfg
        cfg["pool_mode"] = "manual"
        if cfg.get("pool"):
            cfg["pool_seeded"] = True
            return cfg
        codes = []
        for c in (getattr(self.app, "cfg", {}).get("stocks") or []):
            c = str(c or "").lower()
            if c and c not in codes:
                codes.append(c)
        path = os.path.join(self.base_dir, SESSION_DIR, "algo_a_engine.json")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            for c in (data.get("positions") or {}):
                c = str(c or "").lower()
                if c and c not in codes:
                    codes.append(c)
        except Exception:
            pass
        cfg["pool"] = codes
        cfg["pool_seeded"] = True
        return cfg

    def _read_index(self):
        try:
            with open(self.index_path, encoding="utf-8-sig") as f:
                raw = json.load(f)
            return {str(c.get("id")): c for c in raw.get("sessions", [])
                    if isinstance(c, dict) and c.get("id")}
        except Exception:
            return {}

    def _legacy_files(self, fname):
        found = []
        for root in (self.base_dir, *[
                os.path.join(self.base_dir, "dist", n)
                for n in (os.listdir(os.path.join(self.base_dir, "dist"))
                          if os.path.isdir(os.path.join(self.base_dir, "dist")) else [])
                if os.path.isdir(os.path.join(self.base_dir, "dist", n))]):
            path = os.path.join(root, fname)
            if os.path.exists(path):
                found.append(path)
        found.sort(key=lambda p: os.path.getsize(p), reverse=True)
        return found

    def _seed_engine_ledger(self, sid):
        fname = "paper_account.json" if sid == "algo_a" else "paper_dual.json"
        target = os.path.join(self.base_dir, SESSION_DIR, sid + "_engine.json")
        if os.path.exists(target):
            return
        files = self._legacy_files(fname)
        if files:
            try:
                shutil.copy2(files[0], target)
            except Exception:
                pass

    def save_index(self):
        os.makedirs(self.base_dir, exist_ok=True)
        with open(self.index_path, "w", encoding="utf-8") as f:
            json.dump({"sessions": [s.cfg for s in self.sessions.values()]},
                      f, ensure_ascii=False, indent=2)

    def list(self):
        return list(self.sessions.values())

    def get(self, sid):
        return self.sessions.get(str(sid))

    def watch_codes(self):
        """三会话独立池、Alpha158 当日候选和全部持仓的行情并集。"""
        codes = []

        def add(code):
            code = str(code or "").lower()
            if code and code not in codes:
                codes.append(code)

        for s in self.sessions.values():
            try:
                for c in (s.cfg.get("pool") or []):
                    add(c)
            except Exception:
                pass
            try:
                if s.cfg.get("id") == "alpha158":
                    with open(os.path.join(self.base_dir, PICKS_FILE), encoding="utf-8") as f:
                        data = json.load(f)
                    for p in (data.get("picks") or []):
                        add((p or {}).get("code"))
                if s.cfg.get("id") == "spec158":
                    for fname in ("spec_picks_latest.json", PICKS_FILE):
                        try:
                            with open(os.path.join(self.base_dir, fname), encoding="utf-8") as f:
                                data = json.load(f)
                        except Exception:
                            continue
                        rows = data.get("top") or data.get("picks") or []
                        for p in rows[:40]:
                            add((p or {}).get("code"))
                        break
                for c in (s.state.get("positions") or {}):
                    add(c)
            except Exception:
                pass
        return codes

    def on_quotes(self, quotes):
        for s in self.sessions.values():
            try:
                if hasattr(s, "on_quotes"):
                    s.on_quotes(quotes)
                else:
                    s.mark(quotes)
                    s.check_exits(quotes)
            except Exception:
                pass
        try:
            self._auto_alpha(quotes)
        except Exception:
            pass
        try:
            self._auto_spec(quotes)
        except Exception:
            pass

    def _spec_picks(self):
        """十只等权候选：只读年度冻结模型产出的 spec_picks_latest.json（top 40）。

        不能退回 alpha158_picks_latest.json —— 那是另一个模型 + 低波 5 的产物，
        混进来等于把没验证过的选股规则当成规格策略。
        """
        path = os.path.join(self.base_dir, "spec_picks_latest.json")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return "", []
        sig = str(data.get("signal_date") or "")
        rows = data.get("top") or data.get("picks") or []
        codes = [str((p or {}).get("code") or "") for p in rows][:40]
        codes = [c for c in codes if c]
        if not codes:
            return "", []
        return sig, codes

    def _auto_spec(self, quotes):
        """交易日 9:30 后首次行情到达时，执行一次十只等权会话（先卖后买）。"""
        s = self.get("spec158")
        if not s or not s.state.get("running") or not _market_open():
            return
        today = _today()
        if (s.state.get("spec") or {}).get("last_open_date") == today:
            return
        try:
            sig, codes = self._spec_picks()
        except Exception:
            return
        # 过期信号（sig != 上一交易日）/ 数据过期都在 execute_open 里统一拦截：
        # 先卖后买 —— 到期持仓照常在开盘卖出，只是不开新仓
        s.execute_open(quotes, date=today, picks=codes, signal_date=sig)

    def _auto_alpha(self, quotes):
        """交易日 9:30 后首次行情到达时，自动执行一次当日 Alpha158 信号。"""
        s = self.get("alpha158")
        if not s or not s.state.get("running") or not _market_open():
            return
        path = os.path.join(self.base_dir, PICKS_FILE)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return
        sig = str(data.get("signal_date") or "")
        if not sig or s.state.get("last_signal_date") == sig:
            return
        try:
            age = (dt.date.today() - dt.date.fromisoformat(sig)).days
            if age < 0 or age > 7:
                return
        except Exception:
            return
        self.execute_alpha158(quotes, date=_today())

    def execute_alpha158(self, quotes, date=None):
        s = self.get("alpha158")
        if not s:
            return 0, "无 Alpha158 会话"
        path = os.path.join(self.base_dir, PICKS_FILE)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            return 0, "读取选股失败: %r" % (exc,)
        picks = [str(p.get("code") or "") for p in (data.get("picks") or [])]
        picks = [c for c in picks if c]
        if not picks:
            return 0, "今日无选股"
        sig = str(data.get("signal_date") or "")
        if s.state.get("last_signal_date") == sig:
            return 0, "信号 %s 已执行过" % sig
        s.set_pool(picks)
        if not s.state["running"]:
            return 0, "Alpha158 会话未启动"
        bought = 0
        for c in picks:
            q = quotes.get(c) if quotes else None
            price = _f(getattr(q, "price", 0.0), 0.0) if q else 0.0
            name = str(getattr(q, "name", c) or c) if q else c
            if SP.is_st_name(name):
                s._reject(c, price, "ST股过滤", "名称含 ST：%s" % name)
                continue
            if 0 < price < ALPHA158_MIN_PRICE:
                s._reject(c, price, "低价股过滤",
                          "现价 %.2f < %.2f" % (price, ALPHA158_MIN_PRICE))
                continue
            if price > 0 and s.buy(c, name, price, date=date, reason="Alpha158 %s" % sig, quote=q):
                bought += 1
        s.state["last_signal_date"] = sig
        s.save()
        return bought, "信号 %s 买入 %d 只" % (sig, bought)


class MultiPaperWindow(BaseDialog):
    key = "multi"
    follow_app_topmost = True
    COLS_POS = (
        ("name", "名称", 88, "w"), ("code", "代码", 64, "w"),
        ("shares", "股数", 58, "e"), ("avail", "可卖", 50, "e"),
        ("cost", "成本", 62, "e"), ("price", "现价", 62, "e"),
        ("mv", "市值", 78, "e"), ("pnl", "浮动盈亏", 82, "e"),
        ("pnlpct", "盈亏%", 62, "e"), ("stop", "止损", 64, "e"),
        ("date", "买入日", 82, "w"), ("state", "状态", 68, "c"),
    )
    COLS_TRADE = (
        ("time", "时间", 96, "w"), ("side", "方向", 38, "c"),
        ("name", "名称", 78, "w"), ("price", "价格", 56, "e"),
        ("shares", "股数", 48, "e"), ("amount", "金额", 70, "e"),
        ("fee", "费用", 48, "e"), ("pnl", "本笔盈亏", 68, "e"),
        ("reason", "触发原因", 130, "w"),
    )
    COLS_REJECT = (
        ("time", "时间", 62, "w"), ("name", "名称/代码", 82, "w"),
        ("price", "价格", 50, "e"), ("reason", "原因", 88, "w"),
        ("detail", "说明", 130, "w"),
    )

    def __init__(self, app, initial_sid=None):
        self.app = app
        self.engine = app.multi
        self.current_id = "alpha158"
        ids = [s.id for s in self.engine.list()]
        if initial_sid in ids:
            self.current_id = initial_sid
        self.tab_btns = {}
        self._tick_job = None
        super().__init__(app, "多算法模拟盘 · 独立账本", 1160, 760, min_size=(960, 600))
        self.header("多算法模拟盘", "Alpha158 / 算法 A / DUAL-1 / 十只等权 · 各自现金、持仓、股票池，互不共用")
        self._build()
        self.refresh()
        self._apply_topmost()
        self._tick()

    def _apply_topmost(self):
        try:
            if not bool(self.app.cfg.get("topmost", True)):
                self.win.attributes("-topmost", False)
        except Exception:
            pass

    def _tree(self, parent, cols, height=5):
        pal = self.pal
        wrap = tk.Frame(parent, bg=pal["panel_soft"],
                        highlightbackground=pal["border"], highlightthickness=1)
        wrap.grid_rowconfigure(0, weight=1)
        wrap.grid_columnconfigure(0, weight=1)
        tree = ttk.Treeview(wrap, columns=[c[0] for c in cols], show="headings",
                            style="SB.Treeview", height=height)
        for cid, label, width, anchor in cols:
            tree.heading(cid, text=label, anchor=anchor)
            tree.column(cid, width=int(width * self.S), anchor=anchor, stretch=True)
        tree.tag_configure("pos", foreground=pal["pos"])
        tree.tag_configure("neg", foreground=pal["neg"])
        scroll = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview,
                               style="SB.Vertical.TScrollbar")
        tree.configure(yscrollcommand=scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        return wrap, tree

    def _card(self, parent, title):
        pal = self.pal
        card = tk.Frame(parent, bg=pal["panel_alt"],
                        highlightbackground=pal["border"], highlightthickness=1)
        tk.Label(card, text=title, bg=pal["panel_alt"], fg=pal["muted"],
                 font=self.fonts.label()).pack(anchor="w", padx=12, pady=(7, 2))
        return card

    def _hint(self, tree, text):
        lab = tk.Label(tree, text=text, bg=self.pal["panel_soft"],
                       fg=self.pal["faint"], font=self.fonts.label())
        lab.place(relx=0.5, rely=0.55, anchor="center")
        lab.lift()
        return lab

    @staticmethod
    def _hint_show(lab, show):
        try:
            if show:
                lab.place(relx=0.5, rely=0.55, anchor="center")
                lab.lift()
            else:
                lab.place_forget()
        except tk.TclError:
            pass

    def _build(self):
        pal, S = self.pal, self.S
        setup_ttk(self.win, pal, self.fonts, S)
        body = tk.Frame(self.body, bg=pal["panel"])
        body.pack(fill="both", expand=True, padx=18, pady=(6, 10))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(2, weight=3)
        body.grid_rowconfigure(3, weight=2)

        # 算法切换条
        tabs = tk.Frame(body, bg=pal["panel"])
        tabs.grid(row=0, column=0, sticky="ew", pady=(0, 7))
        tk.Label(tabs, text="算法会话", bg=pal["panel"], fg=pal["muted"],
                 font=self.fonts.label()).pack(side="left", padx=(0, 8))
        for s in self.engine.list():
            b = tk.Button(tabs, text="", command=lambda sid=s.id: self.select_session(sid),
                          bg=pal["panel_alt"], fg=pal["text"],
                          activebackground=pal["selected"], activeforeground=pal["accent"],
                          relief="flat", bd=0, padx=10, pady=5, width=18,
                          anchor="w", justify="left", font=self.fonts.label())
            b.pack(side="left", padx=(0, 5))
            self.tab_btns[s.id] = b
        self.btn_exec = CanvasButton(tabs, "执行 Alpha158 信号", self._execute, pal,
                                     self.fonts, kind="ghost", width=146, height=30,
                                     scale=S, bg=pal["panel"])
        self.btn_exec.pack(side="right", padx=(5, 0))
        self.btn_refresh = CanvasButton(tabs, "刷新", self.refresh, pal, self.fonts,
                                        kind="quiet", width=62, height=30,
                                        scale=S, bg=pal["panel"])
        self.btn_refresh.pack(side="right", padx=(5, 0))

        # 账户指标 + 控制 + 参数
        stats = tk.Frame(body, bg=pal["panel_alt"],
                         highlightbackground=pal["border"], highlightthickness=1)
        stats.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        grid = tk.Frame(stats, bg=pal["panel_alt"])
        grid.pack(fill="x", padx=12, pady=(8, 2))
        self.stat_labels = {}
        metrics = (("total", "总资产"), ("cash", "可用资金"), ("mv", "持仓市值"),
                   ("pnl", "浮动盈亏"), ("cum", "累计收益"), ("ret", "收益率"))
        for i, (key, label) in enumerate(metrics):
            grid.columnconfigure(i, weight=1, uniform="stat")
            box = tk.Frame(grid, bg=pal["panel_alt"])
            box.grid(row=0, column=i, sticky="ew")
            tk.Label(box, text=label, bg=pal["panel_alt"], fg=pal["muted"],
                     font=self.fonts.tiny()).pack(anchor="w")
            lab = tk.Label(box, text="--", bg=pal["panel_alt"], fg=pal["text"],
                           font=self.fonts.num(1))
            lab.pack(anchor="w")
            self.stat_labels[key] = lab

        ctrl = tk.Frame(stats, bg=pal["panel_alt"])
        ctrl.pack(fill="x", padx=12, pady=(2, 5))
        self.var_title = tk.StringVar(value="选择一个算法")
        self.status = tk.Label(ctrl, textvariable=self.var_title, bg=pal["panel_alt"],
                               fg=pal["muted"], font=self.fonts.label())
        self.status.pack(side="left")
        self.btn_close = CanvasButton(ctrl, "关闭", self.close, pal, self.fonts,
                                      kind="quiet", width=64, height=30,
                                      scale=S, bg=pal["panel_alt"])
        self.btn_close.pack(side="right")
        self.btn_reset = CanvasButton(ctrl, "重置账本", self._reset, pal, self.fonts,
                                      kind="danger", width=82, height=30,
                                      scale=S, bg=pal["panel_alt"])
        self.btn_reset.pack(side="right", padx=(0, 6))
        self.btn_pool = CanvasButton(ctrl, "股票池", self._edit_pool, pal, self.fonts,
                                     kind="quiet", width=92, height=30,
                                     scale=S, bg=pal["panel_alt"])
        self.btn_pool.pack(side="right", padx=(0, 6))
        self.btn_save = CanvasButton(ctrl, "保存配置", self._save_cfg, pal, self.fonts,
                                     kind="ghost", width=82, height=30,
                                     scale=S, bg=pal["panel_alt"])
        self.btn_save.pack(side="right", padx=(0, 6))
        self.btn_run = CanvasButton(ctrl, "启动", self._toggle, pal, self.fonts,
                                    kind="primary", width=76, height=30,
                                    scale=S, bg=pal["panel_alt"])
        self.btn_run.pack(side="right", padx=(0, 6))

        cfg = tk.Frame(stats, bg=pal["panel_alt"])
        cfg.pack(fill="x", padx=12, pady=(0, 8))
        self.vars = {}
        for key, label in (("per_trade_amount", "单笔金额"), ("per_trade_pct", "单笔%"),
                           ("max_positions", "最大持仓"), ("stop_pct", "止损%"),
                           ("hold_days", "持有日"), ("min_price", "最低价")):
            box = tk.Frame(cfg, bg=pal["panel_alt"])
            box.pack(side="left", padx=(0, 10))
            tk.Label(box, text=label, bg=pal["panel_alt"], fg=pal["muted"],
                     font=self.fonts.tiny()).pack(anchor="w")
            var = tk.StringVar()
            self.vars[key] = var
            ttk.Entry(box, textvariable=var, width=8).pack(anchor="w")

        # 持仓明细
        pos_card = self._card(body, "持仓明细")
        pos_card.grid(row=2, column=0, sticky="nsew", pady=(0, 8))
        wrap, self.tree_pos = self._tree(pos_card, self.COLS_POS, height=7)
        wrap.pack(fill="both", expand=True, padx=8, pady=(2, 8))
        self.pos_hint = self._hint(self.tree_pos, "暂无持仓")

        # 成交 / 拒单
        bottom = tk.Frame(body, bg=pal["panel"])
        bottom.grid(row=3, column=0, sticky="nsew")
        bottom.grid_columnconfigure(0, weight=3, uniform="bottom")
        bottom.grid_columnconfigure(1, weight=2, uniform="bottom")
        bottom.grid_rowconfigure(0, weight=1)
        trade_card = self._card(bottom, "成交记录")
        trade_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        tw, self.trade_tree = self._tree(trade_card, self.COLS_TRADE, height=5)
        tw.pack(fill="both", expand=True, padx=8, pady=(2, 8))
        self.trade_hint = self._hint(self.trade_tree, "暂无成交")
        reject_card = self._card(bottom, "拒单记录（为什么没买到）")
        reject_card.grid(row=0, column=1, sticky="nsew")
        rw, self.reject_tree = self._tree(reject_card, self.COLS_REJECT, height=5)
        rw.pack(fill="both", expand=True, padx=8, pady=(2, 8))
        self.reject_hint = self._hint(self.reject_tree, "暂无拒单")

        self.foot = tk.Label(body, text="", bg=pal["panel"], fg=pal["faint"],
                             font=self.fonts.tiny(), anchor="w")
        self.foot.grid(row=4, column=0, sticky="ew", pady=(8, 0))

    def select_session(self, sid):
        if not self.engine.get(str(sid)):
            return
        self.current_id = str(sid)
        self._style_tabs()
        self._show_selected()

    def _style_tabs(self):
        pal = self.pal
        for sid, btn in self.tab_btns.items():
            s = self.engine.get(sid)
            if not s:
                continue
            active = sid == self.current_id
            eq = s.total_equity()
            btn.configure(
                text="%s\n%s · %s" % (s.cfg["name"], D.fmt_money(eq),
                                      "运行" if s.state["running"] else "暂停"),
                bg=pal["selected"] if active else pal["panel_alt"],
                fg=pal["accent"] if active else pal["text"],
                relief="flat", bd=0)

    def refresh(self):
        try:
            if not self.win.winfo_exists():
                return
        except tk.TclError:
            return
        keep = self.current_id
        self.engine.on_quotes(getattr(self.app, "quotes", {}))
        ids = [s.id for s in self.engine.list()]
        for s in self.engine.list():
            eq = s.total_equity()
            # Alpha158 通用账本自己记净值；A/DUAL 由原引擎记，避免重复写
            if not hasattr(s, "engine"):
                eqs = s.state["equity"]
                today = _today()
                row = {"date": today, "equity": round(eq, 2)}
                if eqs and str(eqs[-1].get("date")) == today:
                    eqs[-1] = row          # 同一天只保留最新一条，不再每次刷新都追加
                else:
                    eqs.append(row)
                    s.state["equity"] = eqs[-2000:]
                now_ts = time.time()
                if now_ts - _REFRESH_SAVE_TS.get(s.id, 0.0) >= 15.0:
                    _REFRESH_SAVE_TS[s.id] = now_ts
                    s.save()
        if keep not in ids:
            keep = "alpha158" if "alpha158" in ids else (ids[0] if ids else "")
        self.current_id = keep
        self._style_tabs()
        self._show_selected()

    def _selected(self):
        return self.engine.get(self.current_id)

    def _stats(self, s):
        if hasattr(s, "engine"):
            st = s.engine.stats()
            rows = s.engine.position_rows()
            open_pnl = sum(_f(r.get("fl"), 0.0) for r in rows)
            return {
                "equity": _f(st.get("equity")), "cash": _f(st.get("cash")),
                "mv": _f(st.get("market_value")), "open_pnl": open_pnl,
                "total_pnl": _f(st.get("total_pnl")), "return_pct": _f(st.get("return_pct")),
                "closed": int(st.get("closed") or 0), "win_rate": st.get("win_rate"),
                "profit_factor": st.get("profit_factor"),
                "max_drawdown": _f(st.get("max_drawdown")),
                "avg_hold": st.get("avg_hold"), "avg_mfe": st.get("avg_mfe"),
                "avg_mae": st.get("avg_mae"), "trade_count": int(st.get("trade_count") or 0),
                "reject_count": int(st.get("reject_count") or 0),
                "position_count": int(st.get("position_count") or 0),
                "max_positions": int(st.get("max_positions") or s.cfg.get("max_positions") or 0),
                "running": bool(st.get("running")), "init_cash": _f(st.get("init_cash")),
            }
        positions = s.state.get("positions") or {}
        trades = list(s.state.get("trades") or [])
        cash = _f(s.state.get("cash"))
        mv = 0.0
        open_pnl = 0.0
        for p in positions.values():
            shares = _i(p.get("shares"))
            price = _f(p.get("last_price"), p.get("avg_cost"))
            mv += price * shares
            open_pnl += (price - _f(p.get("avg_cost"))) * shares
        equity = cash + mv
        init = _f(s.cfg.get("init_cash"), 1.0) or 1.0
        total_pnl = equity - init
        sells = [t for t in trades if str(t.get("side") or "").upper() == "SELL"
                 and t.get("pnl") is not None]
        wins = [t for t in sells if _f(t.get("pnl")) > 0]
        losses = [t for t in sells if _f(t.get("pnl")) < 0]
        win_rate = (len(wins) / len(sells) * 100.0) if sells else None
        pf = None
        if losses:
            pf = sum(_f(t.get("pnl")) for t in wins) / abs(sum(_f(t.get("pnl")) for t in losses))
        series = [_f(e.get("equity")) for e in (s.state.get("equity") or [])]
        series.append(equity)
        peak = max_dd = 0.0
        for v in series:
            if v <= 0:
                continue
            peak = max(peak, v)
            if peak > 0:
                max_dd = max(max_dd, (peak - v) / peak * 100.0)
        return {
            "equity": equity, "cash": cash, "mv": mv, "open_pnl": open_pnl,
            "total_pnl": total_pnl, "return_pct": total_pnl / init * 100.0,
            "closed": len(sells), "win_rate": win_rate, "profit_factor": pf,
            "max_drawdown": max_dd, "avg_hold": None, "avg_mfe": None, "avg_mae": None,
            "trade_count": len(trades), "reject_count": len(s.state.get("rejects") or []),
            "position_count": len(positions),
            "max_positions": int(s.cfg.get("max_positions") or 0),
            "running": bool(s.state.get("running")), "init_cash": init,
        }

    def _position_rows(self, s):
        out = []
        if hasattr(s, "engine"):
            for r in s.engine.position_rows():
                shares = _i(r.get("lots")) * 100
                out.append({
                    "code": str(r.get("code") or ""),
                    "name": r.get("name") or r.get("code") or "",
                    "shares": shares, "available": _i(r.get("available")) * 100,
                    "cost": _f(r.get("avg")), "price": _f(r.get("price")),
                    "mv": _f(r.get("mv")), "pnl": _f(r.get("fl")),
                    "pnlpct": _f(r.get("flpct")), "stop": _f(r.get("stop")),
                    "date": str(r.get("first") or "")[5:16], "state": r.get("state") or "持有",
                })
            return out
        hold = _i(s.cfg.get("hold_days"), 0)
        for p in (s.state.get("positions") or {}).values():
            shares = _i(p.get("shares"))
            avail = _i(p.get("available"))
            cost = _f(p.get("avg_cost"))
            price = _f(p.get("last_price"), cost)
            stop = _f(p.get("stop"))
            pnl = (price - cost) * shares
            state = "持有"
            if avail <= 0:
                state = "T+1"
            elif stop > 0 and price <= stop:
                state = "止损区"
            elif hold > 0:
                try:
                    held = (dt.date.today() - dt.date.fromisoformat(str(p.get("buy_date")))).days
                    if held >= hold:
                        state = "到期"
                except Exception:
                    pass
            out.append({
                "code": str(p.get("code") or ""), "name": p.get("name") or p.get("code") or "",
                "shares": shares, "available": avail, "cost": cost, "price": price,
                "mv": price * shares, "pnl": pnl,
                "pnlpct": (price / cost - 1.0) * 100.0 if cost > 0 else 0.0,
                "stop": stop, "date": str(p.get("buy_date") or "")[5:16], "state": state,
            })
        return out

    def _trade_rows(self, s):
        if hasattr(s, "engine"):
            rows = self.engine_trade_rows(s)
            return rows
        rows = []
        for t in list(s.state.get("trades") or [])[-160:][::-1]:
            rows.append({
                "time": str(t.get("time") or "")[5:], "side": t.get("side") or "",
                "name": t.get("name") or t.get("code") or "", "price": _f(t.get("price")),
                "shares": _i(t.get("shares")), "amount": _f(t.get("amount")),
                "fee": _f(t.get("fee")), "pnl": t.get("pnl"),
                "reason": self._reason_text(t.get("reason")),
            })
        return rows

    @staticmethod
    def _reason_text(reason):
        return str(reason or "").replace("Alpha158 ", "A158 ")[:18]

    @staticmethod
    def engine_trade_rows(s):
        try:
            rows = s.engine.trade_rows()
        except Exception:
            rows = []
        out = []
        for t in rows:
            side = str(t.get("side") or "")
            out.append({
                "time": str(t.get("time") or "")[5:], "side": side.upper(),
                "name": t.get("name") or t.get("code") or "", "price": _f(t.get("price")),
                "shares": _i(t.get("lots")) * 100, "amount": _f(t.get("amount")),
                "fee": _f(t.get("fee")), "pnl": t.get("pnl"),
                "reason": MultiPaperWindow._reason_text(t.get("reason")),
            })
        return out[:160]

    @staticmethod
    def _reject_rows(s):
        if hasattr(s, "engine"):
            try:
                rows = s.engine.reject_rows()
            except Exception:
                rows = []
            return [{"time": str(r.get("time") or "")[5:], "name": r.get("name") or r.get("code") or "",
                     "price": _f(r.get("price")), "reason": r.get("reason") or "",
                     "detail": r.get("detail") or ""} for r in rows[:120]]
        rows = []
        for r in list(s.state.get("rejects") or [])[-120:][::-1]:
            rows.append({"time": str(r.get("time") or "")[5:],
                         "name": r.get("name") or r.get("code") or "",
                         "price": _f(r.get("price")), "reason": r.get("reason") or "",
                         "detail": r.get("detail") or ""})
        return rows

    def _set_stat(self, key, text, color=None):
        lab = self.stat_labels.get(key)
        if lab is not None:
            lab.config(text=text, fg=color or self.pal["text"])

    def _show_selected(self):
        s = self._selected()
        if not s:
            return
        pal = self.pal
        st = self._stats(s)
        title = "%s · %s · 持仓 %d/%d · 成交 %d · 拒单 %d" % (
            s.cfg["name"], "运行中" if st["running"] else "已暂停",
            st["position_count"], st["max_positions"], st["trade_count"], st["reject_count"])
        if s.id == "spec158":
            sp = s.state.get("spec") or {}
            if sp.get("gate") is None:
                title += " · 门控未判定（下次开盘执行）"
            else:
                gate_open = bool(sp.get("gate"))
                w_show = 0.0 if (not gate_open or sp.get("trip_hit")) else _f(sp.get("w"), 1.0)
                title += " · 门控%s w=%.2f%s" % (
                    "开" if gate_open else "关", w_show,
                    " · 本年熔断" if sp.get("trip_hit") else "")
        self.var_title.set(title)
        self.status.configure(fg=pal["accent"] if st["running"] else pal["muted"])
        self._set_stat("total", D.fmt_money(st["equity"]))
        self._set_stat("cash", D.fmt_money(st["cash"]))
        self._set_stat("mv", D.fmt_money(st["mv"]))
        self._set_stat("pnl", D.fmt_money_signed(st["open_pnl"]),
                       D.change_color(st["open_pnl"], pal))
        self._set_stat("cum", D.fmt_money_signed(st["total_pnl"]),
                       D.change_color(st["total_pnl"], pal))
        self._set_stat("ret", D.fmt_pct(st["return_pct"]),
                       D.change_color(st["return_pct"], pal))
        self.btn_run.text = "暂停" if st["running"] else "启动"
        try:
            self.btn_run._draw()
        except Exception:
            pass
        mode = str(s.cfg.get("pool_mode") or "auto")
        n_pool = len(s.cfg.get("pool") or [])
        self.btn_pool.text = ("池 自动" if mode == "auto" else
                              "池 9 ETF" if s.id == "dual1" else "池 %d 只" % n_pool)
        try:
            self.btn_pool._draw()
        except Exception:
            pass

        for key, var in self.vars.items():
            var.set(str(s.cfg.get(key, "")))

        self.tree_pos.delete(*self.tree_pos.get_children())
        rows = self._position_rows(s)
        for r in rows:
            values = (
                r["name"], D.code_digits(r["code"]), r["shares"], r["available"],
                "%.3f" % r["cost"], "%.3f" % r["price"], "%.0f" % r["mv"],
                "%+.0f" % r["pnl"], "%+.2f%%" % r["pnlpct"], "%.3f" % r["stop"],
                r["date"], r["state"],
            )
            tag = "pos" if r["pnl"] >= 0 else "neg"
            self.tree_pos.insert("", "end", values=values, tags=(tag,))
        self._hint_show(self.pos_hint, not rows)

        self.trade_tree.delete(*self.trade_tree.get_children())
        trades = self._trade_rows(s)
        for t in trades:
            side = "买入" if str(t["side"]).upper() in ("BUY", "B") else "卖出"
            pnl = t.get("pnl")
            values = (t["time"], side, t["name"], "%.3f" % t["price"], t["shares"],
                      "%.0f" % t["amount"], "%.2f" % t["fee"],
                      "-" if pnl is None else "%+.0f" % _f(pnl), t["reason"])
            tag = "pos" if (pnl is not None and _f(pnl) >= 0) else "neg"
            self.trade_tree.insert("", "end", values=values, tags=(tag,))
        self._hint_show(self.trade_hint, not trades)

        self.reject_tree.delete(*self.reject_tree.get_children())
        rejects = self._reject_rows(s)
        for r in rejects:
            self.reject_tree.insert("", "end", values=(
                r["time"], r["name"], "%.3f" % r["price"], r["reason"], r["detail"]))
        self._hint_show(self.reject_hint, not rejects)

        pf = st["profit_factor"]
        pf_text = "-" if pf is None else ("∞" if not math.isfinite(pf) else "%.2f" % pf)
        hold = "-" if st["avg_hold"] is None else "%.1f" % st["avg_hold"]
        mfe = "-" if st["avg_mfe"] is None else "%+.2f%%" % st["avg_mfe"]
        mae = "-" if st["avg_mae"] is None else "%+.2f%%" % st["avg_mae"]
        win = "-" if st["win_rate"] is None else "%.1f%%" % st["win_rate"]
        self.foot.config(
            text="已平仓 %d 笔 · 胜率 %s · 盈亏比 %s · 最大回撤 %.2f%% · "
                 "平均持仓 %s 天 · MFE/MAE %s/%s · 累计成交 %d 笔" % (
                     st["closed"], win, pf_text, st["max_drawdown"], hold, mfe, mae,
                     st["trade_count"]))


    def _edit_pool(self):
        s = self._selected()
        if not s:
            return
        mode = str(s.cfg.get("pool_mode") or "auto")
        if s.id == "alpha158" or mode == "auto":
            messagebox.showinfo(
                "股票池 · 自动",
                "Alpha158 池自动跟随当日选股结果，不需要手工编辑。\n"
                "信号执行后会把当日 picks 写入该会话股票池，次日可继续按新信号覆盖。",
                parent=self.win)
            return
        if s.id == "dual1" or mode == "fixed":
            pool = [c for c in (s.cfg.get("pool") or [])]
            messagebox.showinfo(
                "股票池 · 固定",
                "DUAL-1 固定 9 只 ETF（只读，防止策略漂移）：\n\n" + "\n".join(pool),
                parent=self.win)
            return
        top = tk.Toplevel(self.win)
        top.title("%s · 独立股票池" % s.cfg["name"])
        top.transient(self.win)
        top.grab_set()
        top.configure(bg=self.pal["panel"])
        top.geometry("430x420")
        tk.Label(top, text="每行一个代码，支持 600000 / sh600000 / 510300",
                 bg=self.pal["panel"], fg=self.pal["muted"],
                 font=self.fonts.label()).pack(anchor="w", padx=16, pady=(14, 4))
        txt = tk.Text(top, width=42, height=13, wrap="none",
                      font=self.fonts.label(), bg=self.pal["panel_soft"],
                      fg=self.pal["text"], insertbackground=self.pal["text"],
                      relief="flat", highlightthickness=1,
                      highlightbackground=self.pal["border"])
        txt.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        txt.insert("1.0", "\n".join(s.cfg.get("pool") or []))
        bar = tk.Frame(top, bg=self.pal["panel"])
        bar.pack(fill="x", padx=16, pady=(0, 14))

        def save():
            raw = txt.get("1.0", "end").replace("，", " ").replace(",", " ")
            codes, bad = [], []
            for token in raw.split():
                c = D.normalize_code(token)
                if not c.startswith(("sh", "sz", "bj")):
                    bad.append(token)
                elif c not in codes:
                    codes.append(c)
            if bad:
                messagebox.showwarning("代码无效", "以下代码无法识别：\n" + "\n".join(bad), parent=top)
                return
            s.set_pool(codes, "manual")
            self.engine.save_index()
            try:
                self.app._restart_worker()
            except Exception:
                pass
            top.destroy()
            self.refresh()

        CanvasButton(bar, "取消", top.destroy, self.pal, self.fonts,
                     kind="quiet", width=70, height=30, scale=self.S,
                     bg=self.pal["panel"]).pack(side="right")
        CanvasButton(bar, "保存股票池", save, self.pal, self.fonts,
                     kind="primary", width=104, height=30, scale=self.S,
                     bg=self.pal["panel"]).pack(side="right", padx=(0, 6))

    def _toggle(self):
        s = self._selected()
        if s:
            s.set_running(not s.state["running"])
            self.refresh()

    def _reset(self):
        s = self._selected()
        if not s:
            return
        if not messagebox.askyesno("重置账本", "清空 %s 的现金、持仓、成交？" % s.cfg["name"], parent=self.win):
            return
        s.reset()
        self.refresh()

    def _save_cfg(self):
        s = self._selected()
        if not s:
            return
        for key, var in self.vars.items():
            try:
                s.cfg[key] = float(var.get()) if key != "max_positions" and key != "hold_days" else int(var.get())
            except ValueError:
                pass
        if hasattr(s, "apply_cfg"):
            s.apply_cfg(s.cfg)
        else:
            s.cfg = s._norm(s.cfg)
            s.save()
        self.engine.save_index()
        self.refresh()

    def _execute(self):
        s = self._selected()
        if not s:
            return
        quotes = getattr(self.app, "quotes", {})
        if s.id == "spec158":
            sig, codes = self.engine._spec_picks()
            sold, bought, msg = s.execute_open(quotes, date=_today(), picks=codes, signal_date=sig)
            self.refresh()
            messagebox.showinfo("十只等权信号", "%s\n卖出 %d 只，买入 %d 只" % (msg, sold, bought),
                                parent=self.win)
            return
        if s.id != "alpha158":
            messagebox.showinfo("仅 Alpha158", "先选择 Alpha158 会话。", parent=self.win)
            return
        n, msg = self.engine.execute_alpha158(quotes)
        self.refresh()
        messagebox.showinfo("Alpha158 信号", msg, parent=self.win)

    def close(self):
        try:
            if self._tick_job:
                self.win.after_cancel(self._tick_job)
        except Exception:
            pass
        super().close()

    def _tick(self):
        try:
            if not self.win.winfo_exists():
                return
            self.refresh()
            self._tick_job = self.win.after(1500, self._tick)
        except tk.TclError:
            return
