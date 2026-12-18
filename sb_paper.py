# -*- coding: utf-8 -*-
"""2.0.2 策略模拟盘: 3 万独立账本 + 狙击点位自动买卖。

设计要点:
  - 只交易 A 股股票与场内 ETF(沪深京), 按 T+1、1 手=100 股、涨跌停规则模拟;
  - 买入信号复用 sb_levels.build_plan 的“理想买入/二次买入”候选点位,
    每日首次生成后锁定, 盘中只比价, 不重算, 避免计划漂移;
  - 涨停/跌停/停牌/资金不足/T+1 等全部拒单并留痕, 便于评估算法;
  - 独立 paper_account.json, 不与手工“持仓设置”账本混算。
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import re
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import sb_data as D
import sb_levels as L
from sb_theme import set_topmost
from sb_ui import BaseDialog
from sb_widgets import CanvasButton, setup_ttk

PAPER_FILE = "paper_account.json"

DEFAULT_SETTINGS = {
    "init_cash": 30000.0,
    "max_positions": 5,
    "per_trade_pct": 20.0,      # 单票基准预算: 初始资金的 20%
    "max_single_pct": 50.0,     # 单票最大成本占当前总资产的比例(保底 1 手用)
    "allow_secondary": True,    # 允许二次买入
    "auto_sell": True,          # 自动止损/止盈
    "breakeven_after_tp1": True,
    "slippage_bps": 0.0,        # 单边滑点, 万分之几
    "exclude_st": True,
}


def _now_iso(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def _parse_dt(text: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _float(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value, default=0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _round_price(value: float, dp: int) -> float:
    dp = max(0, min(4, int(dp or 2)))
    return round(float(value) + 0.0, dp)


class PaperEngine:
    """模拟交易引擎; 不依赖 Tk, 可在测试里用假 app 直接驱动。"""

    def __init__(self, app, auto_load: bool = True, path: str | None = None,
                 settings: dict | None = None):
        self.app = app
        self.auto_load = bool(auto_load)
        self.clock = lambda: dt.datetime.now()
        cfg = getattr(app, "cfg", {}) or {}
        raw_settings = settings if isinstance(settings, dict) else (
            cfg.get("paper") if isinstance(cfg, dict) else None)
        self.settings = self._norm_settings(raw_settings)
        self.base_dir = str(getattr(app, "base_dir", "") or
                            os.path.dirname(os.path.abspath(__file__)))
        self.path = os.path.abspath(path) if path else os.path.join(self.base_dir, PAPER_FILE)
        self._lock = threading.RLock()
        self._quotes: dict[str, object] = {}
        self._plans: dict[str, dict] = {}
        self._plan_fail: dict[str, tuple[float, str]] = {}
        self._reject_seen: set[tuple] = set()
        self._plan_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.window = None
        self._last_equity_at = 0.0
        self.account = self._load()
        self._roll_day(self.clock())

    # ---------------- 配置 / 账本 ----------------------------
    def _norm_settings(self, raw) -> dict:
        s = dict(DEFAULT_SETTINGS)
        if isinstance(raw, dict):
            s.update(raw)
        s["init_cash"] = max(1000.0, _float(s.get("init_cash"), 30000.0))
        s["max_positions"] = max(1, min(20, _int(s.get("max_positions"), 5)))
        s["per_trade_pct"] = max(5.0, min(100.0, _float(s.get("per_trade_pct"), 20.0)))
        s["max_single_pct"] = max(10.0, min(100.0, _float(s.get("max_single_pct"), 50.0)))
        s["allow_secondary"] = bool(s.get("allow_secondary", True))
        s["auto_sell"] = bool(s.get("auto_sell", True))
        s["breakeven_after_tp1"] = bool(s.get("breakeven_after_tp1", True))
        s["slippage_bps"] = max(0.0, min(50.0, _float(s.get("slippage_bps"), 0.0)))
        s["exclude_st"] = bool(s.get("exclude_st", True))
        s["pool_mode"] = str(s.get("pool_mode") or "auto")
        s["pool"] = [str(c or "").lower() for c in (s.get("pool") or []) if str(c or "").strip()]
        return s

    def _new_account(self) -> dict:
        init = float(self.settings["init_cash"])
        now = _now_iso(self.clock())
        return {
            "version": 1,
            "init_cash": init,
            "cash": init,
            "running": False,
            "created_at": now,
            "updated_at": now,
            "trade_date": "",
            "positions": {},
            "trades": [],
            "rejects": [],
            "equity": [],
            "day_buys": {},
            "day_sells": {},
        }

    def _load(self) -> dict:
        raw = None
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8-sig") as f:
                    raw = json.load(f)
            except Exception as exc:
                self._log("读取模拟盘账本失败: %r" % (exc,))
                try:
                    os.replace(self.path, self.path + ".bad")
                except OSError:
                    pass
        if not isinstance(raw, dict):
            raw = {}
        return self._normalize_account(raw)

    def _normalize_account(self, raw: dict) -> dict:
        acct = self._new_account()
        acct.update({k: raw.get(k, acct[k]) for k in acct.keys()})
        acct["init_cash"] = max(1000.0, _float(acct.get("init_cash"), 30000.0))
        acct["cash"] = max(0.0, _float(acct.get("cash"), acct["init_cash"]))
        acct["running"] = bool(acct.get("running", False))
        for key in ("created_at", "updated_at", "trade_date"):
            acct[key] = str(acct.get(key) or "")
        positions = {}
        for code, p in (acct.get("positions") or {}).items():
            if not isinstance(code, str) or not isinstance(p, dict):
                continue
            lots = max(0, _int(p.get("lots"), 0))
            if lots <= 0:
                continue
            avail = max(0, min(lots, _int(p.get("available_lots"), lots)))
            avg = max(0.0, _float(p.get("avg_cost"), 0.0))
            plan = p.get("plan") if isinstance(p.get("plan"), dict) else {}
            positions[code] = {
                "code": code,
                "name": str(p.get("name") or ""),
                "lots": lots,
                "available_lots": avail,
                "avg_cost": avg,
                "tranches": max(1, min(2, _int(p.get("tranches"), 1))),
                "first_time": str(p.get("first_time") or ""),
                "last_time": str(p.get("last_time") or ""),
                "peak": max(0.0, _float(p.get("peak"), avg)),
                "trough": max(0.0, _float(p.get("trough"), avg)) or avg,
                "tp1_done": bool(p.get("tp1_done", False)),
                "stop": max(0.0, _float(p.get("stop"), _float(plan.get("stop"), 0.0))),
                "plan": dict(plan),
            }
        acct["positions"] = positions
        trades = []
        for t in (acct.get("trades") or []):
            if not isinstance(t, dict) or t.get("side") not in ("buy", "sell"):
                continue
            trades.append(t)
        acct["trades"] = trades[-5000:]
        rejects = [r for r in (acct.get("rejects") or []) if isinstance(r, dict)]
        acct["rejects"] = rejects[-600:]
        eq = [e for e in (acct.get("equity") or []) if isinstance(e, dict)]
        acct["equity"] = eq[-2000:]
        for key in ("day_buys", "day_sells"):
            src = acct.get(key) if isinstance(acct.get(key), dict) else {}
            acct[key] = {str(k): max(0, _int(v, 0)) for k, v in src.items()}
        return acct

    def _save(self) -> None:
        with self._lock:
            self.account["updated_at"] = _now_iso(self.clock())
            tmp = self.path + ".tmp"
            try:
                text = json.dumps(self.account, ensure_ascii=False, indent=2)
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(text)
                # 原地覆盖，不用 os.replace（删旧文件会被本机文件保护钩子丢进回收站）
                with open(self.path, "w", encoding="utf-8") as f:
                    f.write(text)
            except OSError as exc:
                self._log("保存模拟盘账本失败: %r" % (exc,))

    def _log(self, msg: str) -> None:
        fn = getattr(self.app, "_log", None)
        if callable(fn):
            try:
                fn(msg)
            except Exception:
                pass

    # ---------------- 运行状态 ----------------------------
    def _today(self, now: dt.datetime | None = None) -> str:
        return (now or self.clock()).date().isoformat()

    def _roll_day(self, now: dt.datetime | None = None) -> bool:
        today = self._today(now)
        if self.account.get("trade_date") == today:
            return False
        for p in self.account.get("positions", {}).values():
            p["available_lots"] = p["lots"]
        self.account["day_buys"] = {}
        self.account["day_sells"] = {}
        self.account["trade_date"] = today
        self._plans.clear()
        self._plan_fail.clear()
        self._reject_seen.clear()
        return True

    def set_running(self, running: bool) -> None:
        self.account["running"] = bool(running)
        if running:
            self._roll_day(self.clock())
        self._save()
        self._notify()

    def toggle_running(self) -> bool:
        self.set_running(not bool(self.account.get("running")))
        return bool(self.account.get("running"))

    def is_running(self) -> bool:
        return bool(self.account.get("running"))

    def reset(self) -> None:
        self.account = self._new_account()
        self.account["trade_date"] = self._today()
        self._plans.clear()
        self._plan_fail.clear()
        self._reject_seen.clear()
        self._last_equity_at = 0.0
        self._save()
        self._notify()

    def position_codes(self) -> list[str]:
        return list(self.account.get("positions", {}).keys())

    def attach_window(self, win) -> None:
        self.window = win

    def detach_window(self, win) -> None:
        if self.window is win:
            self.window = None

    def _notify(self) -> None:
        win = self.window
        if win is None:
            return
        root = getattr(self.app, "root", None)
        try:
            if root is not None:
                root.after(0, win.refresh)
            else:
                win.refresh()
        except Exception:
            pass

    # ---------------- 行情 / 计划 ----------------------------
    def _market_open(self, now: dt.datetime | None = None, side: str = "buy") -> bool:
        now = now or self.clock()
        if now.weekday() >= 5:
            return False
        mins = now.hour * 60 + now.minute
        return (9 * 60 + 30 <= mins < 11 * 60 + 30) or (13 * 60 <= mins < 14 * 60 + 57)

    @staticmethod
    def _is_a_code(code: str) -> bool:
        """沪深京 A 股/ETF 代码; 指数与 B 股排除。"""
        code = str(code or "").lower()
        if not code.startswith(("sh", "sz", "bj")):
            return False
        body = code[2:]
        if code.startswith("sh") and body.startswith(("000", "880", "999")):
            return False
        if code.startswith("sz") and body.startswith(("399",)):
            return False
        if code.startswith("sh") and body.startswith("900"):
            return False
        if code.startswith("sz") and body.startswith("200"):
            return False
        return True

    def _watch_codes(self) -> list[str]:
        cfg = getattr(self.app, "cfg", {}) or {}
        mode = str(self.settings.get("pool_mode") or "auto")
        codes = []
        if mode in ("manual", "fixed"):
            # P3 独立池：不再回退主程序自选，池为空就不产生新计划。
            for c in (self.settings.get("pool") or []):
                c = str(c or "").lower()
                if c and c not in codes:
                    codes.append(c)
        else:
            for c in (cfg.get("stocks") or []):
                c = str(c or "").lower()
                if c and c not in codes:
                    codes.append(c)
        for c in self.position_codes():
            if c and c not in codes:
                codes.append(c)
        return [c for c in codes if self._is_a_code(c)]

    def _plan_today(self, code: str, today: str) -> dict | None:
        with self._lock:
            entry = self._plans.get(code)
            if entry and entry.get("date") == today:
                return entry.get("snapshot")
        return None

    def ensure_plans(self) -> None:
        if not self.auto_load:
            return
        today = self._today()
        missing = []
        for code in self._watch_codes():
            if self._plan_today(code, today):
                continue
            fail = self._plan_fail.get(code)
            if fail and time.time() - fail[0] < 300.0:
                continue
            missing.append(code)
        if not missing:
            return
        th = self._plan_thread
        if th is not None and th.is_alive():
            return
        self._plan_thread = threading.Thread(
            target=self._load_plans, args=(missing, today),
            name="paper-plan-loader", daemon=True)
        self._plan_thread.start()

    def _load_plans(self, codes: list[str], today: str) -> None:
        for code in codes:
            if self._stop.is_set():
                return
            try:
                bars = D.fetch_kline(code, "day", 160)
                q = self._quotes.get(code)
                if q is None:
                    q = (getattr(self.app, "quotes", {}) or {}).get(code)
                plan = L.build_plan(code, bars, q)
                snap = self._plan_snapshot(plan)
                if snap:
                    with self._lock:
                        self._plans[code] = {"date": today, "snapshot": snap}
                    self._plan_fail.pop(code, None)
                else:
                    note = getattr(plan, "note", "") if plan is not None else "K线不足"
                    self._plan_fail[code] = (time.time(), note or "无有效点位")
            except Exception as exc:
                self._plan_fail[code] = (time.time(), "取K线失败: %r" % (exc,))
            time.sleep(0.25)
        self._notify()

    def _plan_snapshot(self, plan) -> dict | None:
        if plan is None or getattr(plan, "quality", "poor") == "poor":
            return None
        if getattr(plan, "trend", "unknown") == "weak":
            return None
        ideal = plan.selected("ideal")
        stop = plan.selected("stop")
        tp1 = plan.selected("tp1")
        if not (ideal and stop and tp1):
            return None
        rr = plan.rr()
        if rr is None or rr < 1.5:
            return None
        dp = max(0, min(4, _int(getattr(plan, "dp", 2), 2)))
        atr = max(0.0, _float(getattr(plan, "atr", 0.0), 0.0))
        tick = 10 ** (-dp)
        entry_low = max(float(ideal.low) - 0.3 * atr, float(stop.high) + tick)
        entry_high = float(ideal.high)
        if entry_low > entry_high:
            return None
        sec = plan.selected("secondary")
        sec_low = sec_high = 0.0
        if sec is not None:
            sec_low = max(float(sec.low) - 0.3 * atr, float(stop.high) + tick)
            sec_high = float(sec.high)
            if sec_low > sec_high:
                sec_low = sec_high = 0.0
        tp2 = plan.selected("tp2")
        return {
            "ideal_low": round(float(ideal.low), 4),
            "ideal_high": round(float(ideal.high), 4),
            "entry_low": round(entry_low, 4),
            "entry_high": round(entry_high, 4),
            "secondary_low": round(sec_low, 4),
            "secondary_high": round(sec_high, 4),
            "stop": round(float(stop.high), 4),
            "tp1": round(float(tp1.low), 4),
            "tp2": round(float(tp2.low), 4) if tp2 else 0.0,
            "atr": round(atr, 4),
            "rr": round(float(rr), 3),
            "dp": dp,
            "quality": str(getattr(plan, "quality", "")),
            "trend": str(getattr(plan, "trend", "")),
            "ideal_id": str(getattr(ideal, "cid", "")),
            "secondary_id": str(getattr(sec, "cid", "")) if sec else "",
            "bars_count": _int(getattr(plan, "bars_count", 0)),
            "bars_date": str(getattr(plan, "bars_date", "")),
            "asof": str(getattr(plan, "asof", "")),
            "note": str(getattr(plan, "note", "") or ""),
        }

    # ---------------- 主循环 ----------------------------
    def on_quotes(self, quotes: dict) -> None:
        """由主程序行情线程回调; 所有交易判断都在这里完成。"""
        if quotes:
            self._quotes.update(quotes)
        if not self.account.get("running"):
            return
        now = self.clock()
        self._roll_day(now)
        if not self._market_open(now):
            return
        self.ensure_plans()
        changed = self._evaluate(quotes or {}, now)
        self._maybe_equity(now, force=changed)
        if changed:
            self._save()
            self._notify()

    def _evaluate(self, quotes: dict, now: dt.datetime) -> bool:
        today = self._today(now)
        changed = False
        for code, p in list(self.account.get("positions", {}).items()):
            q = quotes.get(code) or self._quotes.get(code)
            if q is not None and _float(getattr(q, "price", 0)) > 0:
                price = float(q.price)
                p["peak"] = max(float(p.get("peak") or 0.0), price)
                p["trough"] = min(float(p.get("trough") or price), price)
            if self._market_open(now) and self.settings.get("auto_sell"):
                changed |= self._sell_one(code, q, p, now, today)
        if self._market_open(now):
            for code in self._watch_codes():
                q = quotes.get(code) or self._quotes.get(code)
                if q is None:
                    continue
                changed |= self._buy_one(code, q, now, today)
        return changed

    def _tick(self, q) -> float:
        dp = max(0, min(4, _int(getattr(q, "dp", 2), 2)))
        return 10 ** (-dp)

    def _limit_up(self, q) -> float:
        try:
            v = float(getattr(q, "limit_up", 0) or 0)
        except (TypeError, ValueError):
            v = 0.0
        return v if v > 0 else 0.0

    def _limit_down(self, q) -> float:
        try:
            v = float(getattr(q, "limit_down", 0) or 0)
        except (TypeError, ValueError):
            v = 0.0
        return v if v > 0 else 0.0

    def _equity(self) -> float:
        mv = 0.0
        for code, p in self.account.get("positions", {}).items():
            q = self._quotes.get(code)
            price = float(getattr(q, "price", 0) or 0) if q is not None else 0.0
            if price <= 0:
                price = float(p.get("avg_cost") or 0.0)
            mv += price * _int(p.get("lots"), 0) * 100.0
        return float(self.account.get("cash", 0.0)) + mv

    # ---------------- 买入 ----------------------------
    def _buy_one(self, code: str, q, now: dt.datetime, today: str) -> bool:
        mode = str(self.settings.get("pool_mode") or "auto")
        if mode in ("manual", "fixed") and code not in (self.settings.get("pool") or []):
            if code in self.account.get("positions", {}):
                return False
            return self._reject(code, getattr(q, "name", ""), _float(getattr(q, "price", 0)),
                                "不在股票池", "该会话只允许交易自己的独立池", now)
        snap = self._plan_today(code, today)
        if not snap:
            return False
        try:
            price = float(getattr(q, "price", 0) or 0)
        except (TypeError, ValueError):
            return False
        if price <= 0:
            return False
        dp = max(0, min(4, _int(snap.get("dp", 0), 2)))
        tick = 10 ** (-dp)
        p = self.account.get("positions", {}).get(code)
        role = ""
        if p:
            if not self.settings.get("allow_secondary") or _int(p.get("tranches"), 1) >= 2:
                return False
            sec_high = float(snap.get("secondary_high") or 0.0)
            sec_low = float(snap.get("secondary_low") or 0.0)
            if sec_high <= 0 or sec_low <= 0:
                return False
            if price <= sec_high + tick / 2 and price >= sec_low - tick / 2:
                role = "secondary"
        else:
            entry_high = float(snap.get("entry_high") or 0.0)
            entry_low = float(snap.get("entry_low") or 0.0)
            if entry_high <= 0 or entry_low <= 0:
                return False
            if price <= entry_high + tick / 2 and price >= entry_low - tick / 2:
                role = "ideal"
        if not role:
            return False
        if price <= float(snap.get("stop") or 0.0) + tick / 2:
            return self._reject(code, getattr(q, "name", ""), price,
                                "计划失效", "跌破止损，当日计划作废", now)
        if not D.quote_is_today(q, today):
            return self._reject(code, getattr(q, "name", ""), price,
                                "行情非当日", "行情源仍是上一交易日数据", now)
        if _float(getattr(q, "volume", 0)) <= 0:
            return self._reject(code, getattr(q, "name", ""), price,
                                "停牌", "无成交量", now)
        if getattr(q, "is_index", False):
            return self._reject(code, getattr(q, "name", ""), price,
                                "非A股", "指数不参与模拟交易", now)
        name = str(getattr(q, "name", "") or "")
        if self.settings.get("exclude_st") and ("ST" in name.upper() or "退" in name):
            return self._reject(code, name, price, "ST", "ST/退市整理标的不参与", now)
        if not p and len(self.account.get("positions", {})) >= _int(self.settings.get("max_positions"), 5):
            return self._reject(code, name, price, "持仓已满",
                                "最多 %d 只" % _int(self.settings.get("max_positions"), 5), now)
        if _int(self.account.get("day_buys", {}).get(code), 0) >= 2:
            return self._reject(code, name, price, "当日已买", "同一标的当日最多买 2 笔", now)
        if _int(self.account.get("day_sells", {}).get(code), 0) > 0:
            return self._reject(code, name, price, "当日已卖", "当日卖出后不再回补", now)
        limit_up = self._limit_up(q)
        if limit_up > 0 and price >= limit_up - tick / 2:
            detail = "涨停价 %s" % D.fmt_price(limit_up, dp)
            if _float(getattr(q, "ask1_vol", 0)) <= 0:
                detail += "，卖一为空（一字板）"
            return self._reject(code, name, price, "涨停买不进", detail, now)

        lots = self._size_lots(code, price, dp, p)
        if lots <= 0:
            return self._reject(code, name, price, "资金不足",
                                "不足 1 手（100 股）或超出单票上限", now)
        return self._execute_buy(code, q, p, snap, role, price, lots, now)

    def _size_lots(self, code: str, price: float, dp: int, existing: dict | None) -> int:
        cash = float(self.account.get("cash", 0.0))
        if cash <= 0:
            return 0
        equity = max(self._equity(), 1.0)
        budget = min(float(self.account.get("init_cash", 0.0)) *
                     float(self.settings.get("per_trade_pct", 20.0)) / 100.0, cash)
        step = price * 100.0
        fees = getattr(self.app, "cfg", {}).get("fees")

        def cost(lots: int) -> float:
            return price * lots * 100.0 + D.trade_fee(code, "buy", price, lots, fees)

        max_lots = int(max(0.0, budget - 5.0) // step) if step > 0 else 0
        if max_lots >= 1:
            lots = max_lots
            while lots > 0 and cost(lots) > cash + 1e-6:
                lots -= 1
            if lots > 0 and existing:
                pos_value = float(existing.get("lots") or 0) * 100.0 * \
                    float(existing.get("avg_cost") or 0)
                while lots > 0 and pos_value + cost(lots) > equity * \
                        float(self.settings.get("max_single_pct", 50.0)) / 100.0:
                    lots -= 1
            if lots >= 1:
                return int(lots)
        c1 = cost(1)
        if c1 <= cash + 1e-6 and c1 <= equity * \
                float(self.settings.get("max_single_pct", 50.0)) / 100.0:
            if existing:
                pos_value = float(existing.get("lots") or 0) * 100.0 * \
                    float(existing.get("avg_cost") or 0)
                if pos_value + c1 > equity * \
                        float(self.settings.get("max_single_pct", 50.0)) / 100.0:
                    return 0
            return 1
        return 0

    def _execute_buy(self, code: str, q, p: dict | None, snap: dict,
                     role: str, price: float, lots: int, now: dt.datetime) -> bool:
        dp = max(0, min(4, _int(snap.get("dp", 0), 2)))
        slip = float(self.settings.get("slippage_bps", 0.0)) / 10000.0
        fill = _round_price(price * (1.0 + slip), dp)
        amount = round(fill * lots * 100.0, 2)
        fees = getattr(self.app, "cfg", {}).get("fees")
        fee = round(D.trade_fee(code, "buy", fill, lots, fees), 2)
        total = amount + fee
        cash = float(self.account.get("cash", 0.0))
        if total > cash + 1e-6:
            while lots > 0 and fill * lots * 100.0 + \
                    D.trade_fee(code, "buy", fill, lots, fees) > cash:
                lots -= 1
            if lots <= 0:
                return self._reject(code, getattr(q, "name", ""), price,
                                    "资金不足", "成交前现金不足", now)
            amount = round(fill * lots * 100.0, 2)
            fee = round(D.trade_fee(code, "buy", fill, lots, fees), 2)
            total = amount + fee
        self.account["cash"] = round(cash - total, 2)
        now_s = _now_iso(now)
        name = str(getattr(q, "name", "") or "")
        if p:
            prev_shares = _int(p.get("lots"), 0) * 100
            new_shares = prev_shares + lots * 100
            p["avg_cost"] = round((prev_shares * float(p.get("avg_cost") or 0)
                                   + amount + fee) / new_shares, 4) if new_shares else 0.0
            p["lots"] = _int(p.get("lots"), 0) + lots
            p["tranches"] = min(2, _int(p.get("tranches"), 1) + 1)
            p["last_time"] = now_s
            p["peak"] = max(float(p.get("peak") or fill), fill)
            p["trough"] = min(float(p.get("trough") or fill), fill)
        else:
            p = {
                "code": code, "name": name, "lots": lots, "available_lots": 0,
                "avg_cost": round((amount + fee) / (lots * 100.0), 4),
                "tranches": 1, "first_time": now_s, "last_time": now_s,
                "peak": fill, "trough": fill, "tp1_done": False,
                "stop": float(snap.get("stop") or 0.0), "plan": dict(snap),
            }
            self.account.setdefault("positions", {})[code] = p
        counts = self.account.setdefault("day_buys", {})
        counts[code] = _int(counts.get(code), 0) + 1
        if role == "secondary":
            label = "二次买入区 %s–%s" % (
                D.fmt_price(float(snap.get("secondary_low") or 0), dp),
                D.fmt_price(float(snap.get("secondary_high") or 0), dp))
            signal = "secondary"
        else:
            label = "理想买入区 %s–%s" % (
                D.fmt_price(float(snap.get("ideal_low") or 0), dp),
                D.fmt_price(float(snap.get("ideal_high") or 0), dp))
            signal = "ideal"
        trade = {
            "id": len(self.account.get("trades", [])) + 1,
            "time": now_s, "code": code, "name": name, "side": "buy",
            "price": fill, "lots": lots, "amount": amount, "fee": fee,
            "pnl": None, "hold_days": None, "mfe_pct": None, "mae_pct": None,
            "reason": label, "signal": signal,
            "plan": {
                "ideal_low": snap.get("ideal_low"), "ideal_high": snap.get("ideal_high"),
                "stop": snap.get("stop"), "tp1": snap.get("tp1"),
                "tp2": snap.get("tp2"), "rr": snap.get("rr"),
                "quality": snap.get("quality"),
            },
        }
        self.account.setdefault("trades", []).append(trade)
        self._log("模拟买入 %s %s %d手 @ %s 费%.2f 现金%.2f" % (
            name or code, signal, lots, D.fmt_price(fill, dp), fee, self.account["cash"]))
        return True

    # ---------------- 卖出 ----------------------------
    def _sell_one(self, code: str, q, p: dict, now: dt.datetime, today: str) -> bool:
        if q is None:
            return False
        try:
            price = float(getattr(q, "price", 0) or 0)
        except (TypeError, ValueError):
            return False
        if price <= 0:
            return False
        plan = p.get("plan") if isinstance(p.get("plan"), dict) else {}
        dp = max(0, min(4, _int(plan.get("dp", 0), 2)))
        tick = 10 ** (-dp)
        stop = float(p.get("stop") or plan.get("stop") or 0.0)
        tp1 = float(plan.get("tp1") or 0.0)
        tp2 = float(plan.get("tp2") or 0.0)
        if stop <= 0:
            return False
        trigger = ""
        if price <= stop + tick / 2:
            trigger = "stop"
        elif not p.get("tp1_done") and tp1 > 0 and price >= tp1 - tick / 2:
            trigger = "tp1"
        elif p.get("tp1_done") and tp2 > 0 and price >= tp2 - tick / 2:
            trigger = "tp2"
        if not trigger:
            return False
        if not D.quote_is_today(q, today):
            return self._reject(code, p.get("name") or getattr(q, "name", ""), price,
                                "行情非当日", "行情源仍是上一交易日数据", now)
        if _float(getattr(q, "volume", 0)) <= 0:
            return self._reject(code, p.get("name") or getattr(q, "name", ""), price,
                                "停牌", "无成交量，无法卖出", now)
        limit_down = self._limit_down(q)
        if limit_down > 0 and price <= limit_down + tick / 2:
            return self._reject(code, p.get("name") or getattr(q, "name", ""), price,
                                "跌停卖不出", "跌停价 %s" % D.fmt_price(limit_down, dp), now)
        available = _int(p.get("available_lots"), 0)
        if available <= 0:
            return self._reject(code, p.get("name") or getattr(q, "name", ""), price,
                                "T+1不可卖", "当日买入份额次日才可卖", now)
        lots = available
        if trigger == "tp1":
            lots = available if _int(p.get("lots"), 0) <= 1 else max(1, _int(p.get("lots"), 0) // 2)
            lots = min(lots, available)
        return self._execute_sell(code, q, p, trigger, price, lots, now)

    def _execute_sell(self, code: str, q, p: dict, trigger: str,
                      price: float, lots: int, now: dt.datetime) -> bool:
        plan = p.get("plan") if isinstance(p.get("plan"), dict) else {}
        dp = max(0, min(4, _int(plan.get("dp", 0), 2)))
        slip = float(self.settings.get("slippage_bps", 0.0)) / 10000.0
        fill = _round_price(price * (1.0 - slip), dp)
        amount = round(fill * lots * 100.0, 2)
        fees = getattr(self.app, "cfg", {}).get("fees")
        fee = round(D.trade_fee(code, "sell", fill, lots, fees), 2)
        avg = float(p.get("avg_cost") or 0.0)
        pnl = round((fill - avg) * lots * 100.0 - fee, 2)
        self.account["cash"] = round(float(self.account.get("cash", 0.0)) + amount - fee, 2)
        p["lots"] = _int(p.get("lots"), 0) - lots
        p["available_lots"] = max(0, _int(p.get("available_lots"), 0) - lots)
        p["last_time"] = _now_iso(now)
        if trigger == "tp1":
            p["tp1_done"] = True
            if self.settings.get("breakeven_after_tp1") and avg > 0:
                p["stop"] = max(float(p.get("stop") or 0.0), avg)
        first = _parse_dt(p.get("first_time") or "")
        hold_days = round((now - first).total_seconds() / 86400.0, 2) if first else None
        mfe = mae = None
        if avg > 0:
            mfe = round((float(p.get("peak") or avg) - avg) / avg * 100.0, 2)
            mae = round((float(p.get("trough") or avg) - avg) / avg * 100.0, 2)
        trade = {
            "id": len(self.account.get("trades", [])) + 1,
            "time": p["last_time"], "code": code,
            "name": p.get("name") or str(getattr(q, "name", "")),
            "side": "sell", "price": fill, "lots": lots, "amount": amount, "fee": fee,
            "pnl": pnl, "hold_days": hold_days, "mfe_pct": mfe, "mae_pct": mae,
            "reason": {"stop": "止损", "tp1": "止盈1", "tp2": "止盈2"}.get(trigger, trigger),
            "signal": trigger,
            "plan": {
                "stop": plan.get("stop"), "tp1": plan.get("tp1"),
                "tp2": plan.get("tp2"), "rr": plan.get("rr"),
            },
        }
        self.account.setdefault("trades", []).append(trade)
        if p["lots"] <= 0:
            self.account.get("positions", {}).pop(code, None)
        counts = self.account.setdefault("day_sells", {})
        counts[code] = _int(counts.get(code), 0) + 1
        self._log("模拟卖出 %s %s %d手 @ %s 盈亏%.2f 现金%.2f" % (
            p.get("name") or code, trade["reason"], lots,
            D.fmt_price(fill, dp), pnl, self.account["cash"]))
        return True

    def _reject(self, code: str, name: str, price: float, reason: str,
                detail: str, now: dt.datetime | None = None) -> bool:
        now = now or self.clock()
        today = self._today(now)
        key = (today, code, reason)
        if key in self._reject_seen:
            return False
        self._reject_seen.add(key)
        self.account.setdefault("rejects", []).append({
            "time": _now_iso(now), "code": code, "name": name,
            "price": round(float(price or 0.0), 4), "reason": reason, "detail": detail,
        })
        self.account["rejects"] = self.account["rejects"][-600:]
        return True

    # ---------------- 统计 ----------------------------
    def _quote(self, code: str):
        return self._quotes.get(code) or (getattr(self.app, "quotes", {}) or {}).get(code)

    def stats(self) -> dict:
        positions = self.account.get("positions", {})
        trades = self.account.get("trades", [])
        cash = float(self.account.get("cash", 0.0))
        mv = 0.0
        for code, p in positions.items():
            q = self._quote(code)
            price = float(getattr(q, "price", 0) or 0) if q is not None else 0.0
            if price <= 0:
                price = float(p.get("avg_cost") or 0.0)
            mv += price * _int(p.get("lots"), 0) * 100.0
        equity = cash + mv
        init = float(self.account.get("init_cash", 0.0)) or 1.0
        today = self._today()
        by_code: dict[str, list] = {}
        for t in trades:
            by_code.setdefault(str(t.get("code") or ""), []).append(t)
        codes = set(positions.keys()) | {str(t.get("code") or "") for t in trades
                                          if str(t.get("time", ""))[:10] == today}
        day_pnl = 0.0
        for code in codes:
            q = self._quote(code)
            if q is None:
                continue
            price = float(getattr(q, "price", 0) or 0) or float(
                positions.get(code, {}).get("avg_cost") or 0)
            prev = float(getattr(q, "prev_close", 0) or 0)
            day_pnl += D.day_pnl_of(by_code.get(code, []), price, prev, today,
                                    str(getattr(q, "time", "") or ""))
        sells = [t for t in trades if t.get("side") == "sell" and t.get("pnl") is not None]
        wins = [t for t in sells if float(t.get("pnl") or 0) > 0]
        losses = [t for t in sells if float(t.get("pnl") or 0) < 0]
        win_rate = (len(wins) / len(sells) * 100.0) if sells else None
        profit_factor = None
        if losses:
            profit_factor = sum(float(t.get("pnl") or 0) for t in wins) / abs(
                sum(float(t.get("pnl") or 0) for t in losses))
        series = [float(e.get("equity") or 0) for e in self.account.get("equity", [])]
        series.append(equity)
        peak = 0.0
        max_dd = 0.0
        for v in series:
            if v <= 0:
                continue
            peak = max(peak, v)
            if peak > 0:
                max_dd = max(max_dd, (peak - v) / peak * 100.0)
        holds = [float(t.get("hold_days")) for t in sells if t.get("hold_days") is not None]
        mfes = [float(t.get("mfe_pct")) for t in sells if t.get("mfe_pct") is not None]
        maes = [float(t.get("mae_pct")) for t in sells if t.get("mae_pct") is not None]
        return {
            "equity": equity, "cash": cash, "market_value": mv,
            "day_pnl": day_pnl, "total_pnl": equity - init,
            "return_pct": (equity - init) / init * 100.0,
            "realized": sum(float(t.get("pnl") or 0) for t in sells),
            "closed": len(sells), "win_rate": win_rate,
            "profit_factor": profit_factor, "max_drawdown": max_dd,
            "avg_hold": (sum(holds) / len(holds)) if holds else None,
            "avg_mfe": (sum(mfes) / len(mfes)) if mfes else None,
            "avg_mae": (sum(maes) / len(maes)) if maes else None,
            "trade_count": len(trades), "reject_count": len(self.account.get("rejects", [])),
            "position_count": len(positions), "max_positions": _int(self.settings.get("max_positions"), 5),
            "watch_count": len(self._watch_codes()),
            "plan_count": sum(1 for c in self._watch_codes() if self._plan_today(c, today)),
            "running": bool(self.account.get("running")),
            "init_cash": init,
        }

    def position_rows(self) -> list[dict]:
        rows = []
        for code, p in self.account.get("positions", {}).items():
            q = self._quote(code)
            plan = p.get("plan") if isinstance(p.get("plan"), dict) else {}
            dp = max(0, min(4, _int(plan.get("dp", 0), 2)))
            price = float(getattr(q, "price", 0) or 0) if q is not None else 0.0
            if price <= 0:
                price = float(p.get("avg_cost") or 0.0)
            lots = _int(p.get("lots"), 0)
            avg = float(p.get("avg_cost") or 0.0)
            mv = price * lots * 100.0
            fl = (price - avg) * lots * 100.0 if avg > 0 else 0.0
            flpct = (price / avg - 1.0) * 100.0 if avg > 0 else 0.0
            if _int(p.get("available_lots"), 0) <= 0:
                state = "T+1"
            elif p.get("tp1_done"):
                state = "止盈1已卖"
            elif price <= float(p.get("stop") or 0.0):
                state = "止损区"
            else:
                state = "持有"
            rows.append({
                "code": code, "name": p.get("name") or (getattr(q, "name", "") if q else code),
                "lots": lots, "available": _int(p.get("available_lots"), 0),
                "avg": avg, "price": price, "dp": dp, "mv": mv,
                "fl": fl, "flpct": flpct,
                "stop": float(p.get("stop") or plan.get("stop") or 0.0),
                "tp1": float(plan.get("tp1") or 0.0),
                "tp2": float(plan.get("tp2") or 0.0),
                "first": str(p.get("first_time") or ""), "state": state,
            })
        return rows

    def trade_rows(self, limit: int = 160) -> list[dict]:
        return [dict(t) for t in reversed(self.account.get("trades", [])[-limit:])]

    def reject_rows(self, limit: int = 120) -> list[dict]:
        return [dict(r) for r in reversed(self.account.get("rejects", [])[-limit:])]

    def _maybe_equity(self, now: dt.datetime | None = None, force: bool = False) -> None:
        now = now or self.clock()
        if not self.account.get("running"):
            return
        stamp = time.time()
        if not force and stamp - self._last_equity_at < 300.0:
            return
        self._last_equity_at = stamp
        equity = self._equity()
        self.account.setdefault("equity", []).append({
            "time": _now_iso(now), "equity": round(equity, 2),
            "cash": round(float(self.account.get("cash", 0.0)), 2),
        })
        self.account["equity"] = self.account["equity"][-2000:]

    # ---------------- 导出 ----------------------------
    def export_csv(self) -> list[str]:
        stamp = self.clock().strftime("%Y%m%d_%H%M%S")
        paths = []
        trades_path = os.path.join(self.base_dir, "paper_trades_%s.csv" % stamp)
        with open(trades_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["时间", "方向", "代码", "名称", "价格", "手数", "金额",
                        "费用", "本笔盈亏", "持有天数", "MFE%", "MAE%", "触发原因"])
            for t in self.account.get("trades", []):
                w.writerow([
                    t.get("time"), "买入" if t.get("side") == "buy" else "卖出",
                    t.get("code"), t.get("name"), t.get("price"), t.get("lots"),
                    t.get("amount"), t.get("fee"), t.get("pnl") or "",
                    t.get("hold_days") if t.get("hold_days") is not None else "",
                    t.get("mfe_pct") if t.get("mfe_pct") is not None else "",
                    t.get("mae_pct") if t.get("mae_pct") is not None else "",
                    t.get("reason"),
                ])
        paths.append(trades_path)
        rejects_path = os.path.join(self.base_dir, "paper_rejects_%s.csv" % stamp)
        with open(rejects_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["时间", "代码", "名称", "价格", "原因", "说明"])
            for r in self.account.get("rejects", []):
                w.writerow([r.get("time"), r.get("code"), r.get("name"),
                            r.get("price"), r.get("reason"), r.get("detail")])
        paths.append(rejects_path)
        return paths


class PaperWindow(BaseDialog):
    """策略模拟盘窗口: 持仓、成交、拒单、统计; 与持仓设置同一套视觉。"""

    key = "paper"
    follow_app_topmost = True
    COLS_POS = (
        ("name", "名称", 96, "w"), ("code", "代码", 66, "w"),
        ("lots", "持仓(手)", 58, "e"), ("avail", "可卖", 50, "e"),
        ("cost", "成本", 70, "e"), ("price", "现价", 70, "e"),
        ("mv", "市值", 84, "e"), ("fl", "浮动盈亏", 84, "e"),
        ("flpct", "盈亏%", 62, "e"), ("stop", "止损", 68, "e"),
        ("tp1", "止盈1", 68, "e"), ("tp2", "止盈2", 68, "e"),
        ("opened", "买入时间", 88, "w"), ("state", "状态", 72, "c"),
    )
    COLS_TRADE = (
        ("time", "时间", 104, "w"), ("side", "方向", 42, "c"),
        ("name", "名称", 84, "w"), ("price", "价格", 64, "e"),
        ("lots", "手数", 44, "e"), ("amount", "金额", 76, "e"),
        ("fee", "费用", 56, "e"), ("pnl", "本笔盈亏", 76, "e"),
        ("reason", "触发原因", 120, "w"),
    )
    COLS_REJECT = (
        ("time", "时间", 70, "w"), ("name", "名称", 84, "w"),
        ("price", "价格", 56, "e"), ("reason", "原因", 94, "w"),
        ("detail", "说明", 140, "w"),
    )

    def __init__(self, app):
        self.engine = app.paper
        super().__init__(app, "策略模拟盘 · 初始 3 万", 1140, 700,
                         min_size=(980, 620))
        self.header("策略模拟盘 · 初始 3 万",
                    "A股/ETF · T+1 · 狙击点位自动买卖 · 独立账本")
        self._build()
        self.engine.attach_window(self)
        self.refresh()
        self._tick()
        self._apply_topmost()
        self._fit_work_area()
        self.win.after(80, self._fit_work_area)

    def _fit_work_area(self):
        """避免窗口底部压到任务栏(标题栏另留 38px)。"""
        try:
            m = re.match(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)", self.win.geometry())
            if not m:
                return
            w, h, x, y = (int(m.group(i)) for i in range(1, 5))
            wa = self.app.screen.work_area(x, y)
            max_y = wa[1] + wa[3] - h - 38
            if y > max_y:
                self.win.geometry(f"{w}x{h}+{x}+{max_y}")
        except Exception:
            pass

    def _apply_topmost(self):
        # 回归测试会把主程序 topmost 关掉; 窗口跟随该设置, 避免盖住桌面
        if not bool(self.app.cfg.get("topmost", True)):
            try:
                self.win.attributes("-topmost", False)
            except tk.TclError:
                pass
            try:
                set_topmost(self.win, False)
            except Exception:
                pass

    def raise_(self):
        super().raise_()
        self._apply_topmost()

    def on_app_settings(self):
        super().on_app_settings()
        try:
            setup_ttk(self.win, self.pal, self.fonts, self.S)
        except Exception:
            pass
        self.refresh()

    def close(self):
        self.engine.detach_window(self)
        super().close()

    # ---------- 构建 ----------
    def _card(self, parent, title):
        pal = self.pal
        card = tk.Frame(parent, bg=pal["panel_alt"],
                        highlightbackground=pal["border"], highlightthickness=1)
        tk.Label(card, text=title, bg=pal["panel_alt"], fg=pal["muted"],
                 font=self.fonts.label()).pack(anchor="w", padx=12, pady=(8, 2))
        return card

    def _tree(self, parent, cols, height=5):
        pal = self.pal
        wrap = tk.Frame(parent, bg=pal["panel_soft"])
        wrap.pack(fill="both", expand=True, padx=8, pady=(2, 8))
        wrap.grid_rowconfigure(0, weight=1)
        wrap.grid_columnconfigure(0, weight=1)
        tree = ttk.Treeview(wrap, columns=[c[0] for c in cols], show="headings",
                            style="SB.Treeview", height=height)
        for cid, label, width, anchor in cols:
            tree.heading(cid, text=label, anchor=anchor)
            tree.column(cid, width=int(width * self.S), anchor=anchor, stretch=True)
        for tag, col in (("up", pal["pos"]), ("down", pal["neg"]), ("flat", pal["text"])):
            tree.tag_configure(tag, foreground=col)
        scroll = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview,
                               style="SB.Vertical.TScrollbar")
        tree.configure(yscrollcommand=scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        return tree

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
        body.grid_rowconfigure(1, weight=3)
        body.grid_rowconfigure(2, weight=2)

        # 顶部指标 + 控制
        stats = tk.Frame(body, bg=pal["panel_alt"],
                         highlightbackground=pal["border"], highlightthickness=1)
        stats.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        grid = tk.Frame(stats, bg=pal["panel_alt"])
        grid.pack(fill="x", padx=12, pady=(8, 2))
        self.stat_labels = {}
        metrics = (("total", "总资产"), ("cash", "可用资金"), ("mv", "持仓市值"),
                   ("day", "今日盈亏"), ("pnl", "累计收益"), ("ret", "收益率"))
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
        ctrl.pack(fill="x", padx=12, pady=(2, 10))
        self.status = tk.Label(ctrl, text="", bg=pal["panel_alt"], fg=pal["muted"],
                               font=self.fonts.label())
        self.status.pack(side="left")
        CanvasButton(ctrl, "关闭", self.close, pal, self.fonts, kind="quiet",
                     width=72, height=30, scale=S, bg=pal["panel_alt"]).pack(side="right")
        CanvasButton(ctrl, "导出CSV", self._export, pal, self.fonts,
                     width=88, height=30, scale=S, bg=pal["panel_alt"]).pack(
            side="right", padx=(0, 8))
        CanvasButton(ctrl, "重置3万", self._reset, pal, self.fonts, kind="danger",
                     width=88, height=30, scale=S, bg=pal["panel_alt"]).pack(
            side="right", padx=(0, 8))
        self.run_btn = CanvasButton(ctrl, "开始", self._toggle, pal, self.fonts,
                                    kind="primary", width=80, height=30, scale=S,
                                    bg=pal["panel_alt"])
        self.run_btn.pack(side="right", padx=(0, 8))

        # 持仓
        pos_card = self._card(body, "持仓明细")
        pos_card.grid(row=1, column=0, sticky="nsew", pady=(0, 8))
        self.pos_tree = self._tree(pos_card, self.COLS_POS, height=7)
        self.pos_hint = self._hint(self.pos_tree, "暂无持仓；开始后按狙击点位自动买入")

        # 成交 / 拒单 并排
        bottom = tk.Frame(body, bg=pal["panel"])
        bottom.grid(row=2, column=0, sticky="nsew")
        bottom.grid_columnconfigure(0, weight=3, uniform="bottom")
        bottom.grid_columnconfigure(1, weight=2, uniform="bottom")
        bottom.grid_rowconfigure(0, weight=1)
        trade_card = self._card(bottom, "成交记录")
        trade_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        self.trade_tree = self._tree(trade_card, self.COLS_TRADE, height=5)
        self.trade_hint = self._hint(self.trade_tree, "暂无成交")
        reject_card = self._card(bottom, "信号 / 拒单（为什么没买到）")
        reject_card.grid(row=0, column=1, sticky="nsew")
        self.reject_tree = self._tree(reject_card, self.COLS_REJECT, height=5)
        self.reject_hint = self._hint(self.reject_tree, "暂无拒单")

        self.foot = tk.Label(body, text="", bg=pal["panel"], fg=pal["faint"],
                             font=self.fonts.tiny(), anchor="w")
        self.foot.grid(row=3, column=0, sticky="ew", pady=(8, 0))

    # ---------- 刷新 ----------
    def _set_stat(self, key, text, color=None):
        lab = self.stat_labels.get(key)
        if lab is not None:
            lab.config(text=text, fg=color or self.pal["text"])

    def refresh(self):
        try:
            if not self.win.winfo_exists():
                return
        except tk.TclError:
            return
        st = self.engine.stats()
        pal = self.pal
        self._set_stat("total", D.fmt_money(st["equity"]))
        self._set_stat("cash", D.fmt_money(st["cash"]))
        self._set_stat("mv", D.fmt_money(st["market_value"]))
        self._set_stat("day", D.fmt_money_signed(st["day_pnl"]),
                       D.change_color(st["day_pnl"], pal))
        self._set_stat("pnl", D.fmt_money_signed(st["total_pnl"]),
                       D.change_color(st["total_pnl"], pal))
        self._set_stat("ret", D.fmt_pct(st["return_pct"]),
                       D.change_color(st["return_pct"], pal))
        if st["running"]:
            self.status.config(
                text="运行中 · 计划 %d/%d · 持仓 %d/%d · 拒单 %d" % (
                    st["plan_count"], st["watch_count"], st["position_count"],
                    st["max_positions"], st["reject_count"]),
                fg=pal["accent"])
            self.run_btn.text = "暂停"
        else:
            self.status.config(
                text="已暂停 · 计划 %d/%d · 持仓 %d/%d · 拒单 %d" % (
                    st["plan_count"], st["watch_count"], st["position_count"],
                    st["max_positions"], st["reject_count"]),
                fg=pal["muted"])
            self.run_btn.text = "开始"
        try:
            self.run_btn._draw()
        except Exception:
            pass

        # 持仓
        self.pos_tree.delete(*self.pos_tree.get_children())
        rows = self.engine.position_rows()
        for r in rows:
            values = (
                r["name"], D.code_digits(r["code"]), r["lots"], r["available"],
                D.fmt_price(r["avg"], r["dp"]), D.fmt_price(r["price"], r["dp"]),
                D.fmt_money(r["mv"]), D.fmt_money_signed(r["fl"]),
                D.fmt_pct(r["flpct"]), D.fmt_price(r["stop"], r["dp"]),
                D.fmt_price(r["tp1"], r["dp"]), D.fmt_price(r["tp2"], r["dp"]),
                str(r["first"])[5:16], r["state"],
            )
            tag = "up" if r["fl"] > 0 else ("down" if r["fl"] < 0 else "flat")
            self.pos_tree.insert("", "end", values=values, tags=(tag,))
        self._hint_show(self.pos_hint, not rows)

        # 成交
        self.trade_tree.delete(*self.trade_tree.get_children())
        trades = self.engine.trade_rows()
        for t in trades:
            side = "买入" if t.get("side") == "buy" else "卖出"
            pnl = t.get("pnl")
            values = (
                str(t.get("time") or "")[5:],
                side, t.get("name") or "", D.fmt_price(_float(t.get("price")), 2),
                t.get("lots"), D.fmt_money(_float(t.get("amount"))),
                D.fmt_money(_float(t.get("fee"))),
                D.fmt_money_signed(_float(pnl)) if pnl is not None else "-",
                t.get("reason") or "",
            )
            if pnl is None:
                tag = "flat"
            else:
                tag = "up" if float(pnl) > 0 else ("down" if float(pnl) < 0 else "flat")
            self.trade_tree.insert("", "end", values=values, tags=(tag,))
        self._hint_show(self.trade_hint, not trades)

        # 拒单
        self.reject_tree.delete(*self.reject_tree.get_children())
        rejects = self.engine.reject_rows()
        for r in rejects:
            self.reject_tree.insert("", "end", values=(
                str(r.get("time") or "")[11:], r.get("name") or "",
                D.fmt_price(_float(r.get("price")), 2), r.get("reason") or "",
                r.get("detail") or "",
            ))
        self._hint_show(self.reject_hint, not rejects)

        # 统计脚注
        pf = st["profit_factor"]
        pf_text = "-" if pf is None else ("∞" if not math.isfinite(pf) else "%.2f" % pf)
        hold = "-" if st["avg_hold"] is None else "%.1f" % st["avg_hold"]
        mfe = "-" if st["avg_mfe"] is None else "%+.2f%%" % st["avg_mfe"]
        mae = "-" if st["avg_mae"] is None else "%+.2f%%" % st["avg_mae"]
        win = "-" if st["win_rate"] is None else "%.1f%%" % st["win_rate"]
        self.foot.config(
            text="已平仓 %d 笔 · 胜率 %s · 盈亏比 %s · 最大回撤 %.2f%% · "
                 "平均持仓 %s 天 · MFE/MAE %s/%s · 累计成交 %d 笔" % (
                     st["closed"], win, pf_text, st["max_drawdown"], hold,
                     mfe, mae, st["trade_count"]))

    # ---------- 操作 ----------
    def _toggle(self):
        self.engine.toggle_running()
        self.refresh()

    def _reset(self):
        if not messagebox.askokcancel(
                "重置模拟盘",
                "将清空当前模拟持仓、成交、拒单与权益，重新回到 3 万初始资金。\n"
                "现有手工“持仓设置”不受影响。继续？"):
            return
        self.engine.reset()
        self.refresh()

    def _export(self):
        paths = self.engine.export_csv()
        messagebox.showinfo("导出完成", "\n".join(paths))

    def _tick(self):
        try:
            if self.win.winfo_exists():
                self.refresh()
                self.win.after(1200, self._tick)
        except tk.TclError:
            pass
