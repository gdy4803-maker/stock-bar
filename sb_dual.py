# -*- coding: utf-8 -*-
"""2.0.3 双动量模拟盘: DUAL-1 独立账本。

设计:
  - 9 只 ETF: 6 只风险资产 + 黄金/国债 3 只防御资产;
  - 每月首个交易日按上一交易日收盘计算 12 个月动量, 风险资产取前 2, 各 47.5%;
  - 风险资产无正动量时, 买防御资产中 12 个月动量最高的一只, 95%;
  - 15% 移动止损, 次日开盘/盘中触发即卖; 严格 T+1, 1 手=100 股;
  - 独立 paper_dual.json, 不碰 2.0.2 的 paper_account.json 与算法 A。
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
from sb_theme import set_topmost
from sb_ui import BaseDialog
from sb_widgets import CanvasButton, setup_ttk

DUAL_FILE = "paper_dual.json"

RISK = (
    ("sh510300", "沪深300ETF"),
    ("sh510500", "中证500ETF"),
    ("sz159915", "创业板ETF"),
    ("sz159949", "创业板50ETF"),
    ("sh512100", "中证1000ETF"),
    ("sh588000", "科创50ETF"),
)
DEFENSE = (
    ("sh518880", "黄金ETF"),
    ("sh511010", "国债ETF"),
    ("sh511260", "十年国债ETF"),
)
UNIVERSE = RISK + DEFENSE
NAME_MAP = {c: n for c, n in UNIVERSE}

DEFAULT_SETTINGS = {
    "init_cash": 30000.0,
    "top_n": 2,              # 风险资产持仓数; 2=稳健版
    "stop_pct": 15.0,        # 从持仓峰值回撤多少卖出
    "slippage_bps": 10.0,    # 单边 0.1%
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


def _market_open(now: dt.datetime | None = None) -> bool:
    now = now or dt.datetime.now()
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    return (9 * 60 + 30 <= mins < 11 * 60 + 30) or (13 * 60 <= mins < 14 * 60 + 57)


class DualEngine:
    """DUAL-1 双动量 ETF 轮动引擎; 不依赖 Tk, 可用假 app 单测。"""

    def __init__(self, app, auto_load: bool = True, path: str | None = None,
                 settings: dict | None = None):
        self.app = app
        self.auto_load = bool(auto_load)
        self.clock = lambda: dt.datetime.now()
        cfg = getattr(app, "cfg", {}) or {}
        raw_settings = settings if isinstance(settings, dict) else (
            cfg.get("dual") if isinstance(cfg, dict) else None)
        self.settings = self._norm_settings(raw_settings)
        self.base_dir = str(getattr(app, "base_dir", "") or
                            os.path.dirname(os.path.abspath(__file__)))
        self.path = os.path.abspath(path) if path else os.path.join(self.base_dir, DUAL_FILE)
        self._lock = threading.RLock()
        self._quotes: dict[str, object] = {}
        self._reject_seen: set[tuple] = set()
        self._bars: dict[str, list] = {}
        self._bars_at = 0.0
        self._data_error = ""
        self._data_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_equity_at = 0.0
        self.window = None
        self.account = self._load()
        self._roll_day(self.clock())

    # ---------------- 配置 / 账本 ----------------------------
    def _norm_settings(self, raw) -> dict:
        s = dict(DEFAULT_SETTINGS)
        if isinstance(raw, dict):
            s.update(raw)
        s["init_cash"] = max(1000.0, _float(s.get("init_cash"), 30000.0))
        s["top_n"] = max(1, min(2, _int(s.get("top_n"), 2)))
        s["stop_pct"] = max(5.0, min(30.0, _float(s.get("stop_pct"), 15.0)))
        s["slippage_bps"] = max(0.0, min(50.0, _float(s.get("slippage_bps"), 10.0)))
        return s

    def _new_account(self) -> dict:
        init = float(self.settings["init_cash"])
        now = _now_iso(self.clock())
        return {
            "version": 2,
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
            "last_rebalance_month": "",
            "target": [],
            "target_date": "",
            "last_signal": {},
        }

    def _load(self) -> dict:
        raw = None
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8-sig") as f:
                    raw = json.load(f)
            except Exception as exc:
                self._log("读取双动量账本失败: %r" % (exc,))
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
        for key in ("created_at", "updated_at", "trade_date", "last_rebalance_month",
                    "target_date"):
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
            positions[code] = {
                "code": code,
                "name": str(p.get("name") or NAME_MAP.get(code, "")),
                "lots": lots,
                "available_lots": avail,
                "avg_cost": avg,
                "first_time": str(p.get("first_time") or ""),
                "last_time": str(p.get("last_time") or ""),
                "peak": max(0.0, _float(p.get("peak"), avg)),
                "target_weight": max(0.0, _float(p.get("target_weight"), 0.0)),
                "entry_month": str(p.get("entry_month") or ""),
            }
        acct["positions"] = positions
        trades = [t for t in (acct.get("trades") or [])
                  if isinstance(t, dict) and t.get("side") in ("buy", "sell")]
        acct["trades"] = trades[-5000:]
        acct["rejects"] = [r for r in (acct.get("rejects") or []) if isinstance(r, dict)][-600:]
        acct["equity"] = [e for e in (acct.get("equity") or []) if isinstance(e, dict)][-2000:]
        for key in ("day_buys", "day_sells"):
            src = acct.get(key) if isinstance(acct.get(key), dict) else {}
            acct[key] = {str(k): max(0, _int(v, 0)) for k, v in src.items()}
        target = []
        for t in (acct.get("target") or []):
            if isinstance(t, dict) and str(t.get("code") or "") in NAME_MAP:
                target.append({
                    "code": str(t["code"]), "name": str(t.get("name") or NAME_MAP[t["code"]]),
                    "weight": max(0.0, _float(t.get("weight"), 0.0)),
                    "momentum": _float(t.get("momentum"), 0.0),
                })
        acct["target"] = target
        last = acct.get("last_signal") if isinstance(acct.get("last_signal"), dict) else {}
        acct["last_signal"] = {str(k): _float(v) for k, v in last.items()}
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
                self._log("保存双动量账本失败: %r" % (exc,))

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
        self._reject_seen.clear()
        return True

    def set_running(self, running: bool) -> None:
        self.account["running"] = bool(running)
        if running:
            self._roll_day(self.clock())
            self.ensure_data(force=True)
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
        self._reject_seen.clear()
        self._last_equity_at = 0.0
        self._save()
        self._notify()

    def position_codes(self) -> list[str]:
        return list(self.account.get("positions", {}).keys())

    def watch_codes(self) -> list[str]:
        return [c for c, _ in UNIVERSE]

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

    # ---------------- 数据 / 信号 ----------------------------
    def ensure_data(self, force: bool = False) -> None:
        if not self.auto_load:
            return
        th = self._data_thread
        if th is not None and th.is_alive():
            return
        if not force and self._bars and time.time() - self._bars_at < 600.0:
            return
        self._data_thread = threading.Thread(target=self._load_data,
                                            name="dual-data-loader", daemon=True)
        self._data_thread.start()

    def _load_data(self) -> None:
        bars = {}
        errors = []
        for code, _ in UNIVERSE:
            if self._stop.is_set():
                return
            try:
                b = D.fetch_kline(code, "day", 520)
                if b:
                    bars[code] = b
                else:
                    errors.append(code + "空")
            except Exception as exc:
                errors.append("%s:%r" % (code, exc))
            time.sleep(0.15)
        with self._lock:
            self._bars = bars
            self._bars_at = time.time()
            self._data_error = "; ".join(errors[:3])
        self._notify()

    def data_status(self) -> dict:
        codes = len(self._bars)
        last_dates = []
        for bars in self._bars.values():
            if bars:
                last_dates.append(str(getattr(bars[-1], "date", "")))
        return {"codes": codes, "total": len(UNIVERSE),
                "last_date": max(last_dates) if last_dates else "",
                "error": self._data_error,
                "ready": len(self._bars) >= 6}

    def _bars_before(self, code: str, today: str) -> list:
        bars = self._bars.get(code) or []
        return [b for b in bars if str(getattr(b, "date", "")) < today]

    def _momentum(self, code: str, today: str) -> float | None:
        bars = self._bars_before(code, today)
        if len(bars) < 253:
            return None
        try:
            return float(bars[-1].close) / float(bars[-253].close) - 1.0
        except (TypeError, ValueError, ZeroDivisionError):
            return None

    def _compute_target(self, today: str) -> tuple[list[dict], str]:
        risk_mom = {}
        for code, _ in RISK:
            mom = self._momentum(code, today)
            if mom is not None:
                risk_mom[code] = mom
        defense_mom = {}
        for code, _ in DEFENSE:
            mom = self._momentum(code, today)
            if mom is not None:
                defense_mom[code] = mom
        if len(risk_mom) < 4:
            return [], "风险资产数据不足 %d/6" % len(risk_mom)
        if not defense_mom:
            return [], "防御资产数据不足"
        positive = sorted(((c, m) for c, m in risk_mom.items() if m > 0),
                          key=lambda x: x[1], reverse=True)
        if positive:
            top = positive[:max(1, min(2, _int(self.settings.get("top_n"), 2)))]
            weight = 0.95 / len(top)
            return ([{"code": c, "name": NAME_MAP[c], "weight": round(weight, 4),
                      "momentum": round(m, 4)} for c, m in top], "")
        best = max(defense_mom.items(), key=lambda x: x[1])
        return ([{"code": best[0], "name": NAME_MAP[best[0]], "weight": 0.95,
                  "momentum": round(best[1], 4)}], "")

    def _target_codes(self) -> set[str]:
        return {str(t.get("code") or "") for t in (self.account.get("target") or [])}

    # ---------------- 行情主循环 ----------------------------
    def on_quotes(self, quotes: dict) -> None:
        if quotes:
            self._quotes.update(quotes)
        if not self.account.get("running"):
            return
        now = self.clock()
        self._roll_day(now)
        if not _market_open(now):
            self._maybe_equity(now)
            return
        self.ensure_data()
        if not self.data_status()["ready"]:
            return
        changed = False
        try:
            changed |= self._maybe_rebalance(now)
            changed |= self._check_stops(now)
        except Exception as exc:
            self._log("双动量处理异常: %r" % (exc,))
        self._maybe_equity(now, force=changed)
        if changed:
            self._save()
            self._notify()

    def _maybe_rebalance(self, now: dt.datetime) -> bool:
        today = self._today(now)
        month = today[:7]
        if self.account.get("last_rebalance_month") == month:
            return False
        target, err = self._compute_target(today)
        if not target:
            if err:
                self._data_error = err
            return False
        self.account["last_rebalance_month"] = month
        self.account["target_date"] = today
        self.account["target"] = target
        self.account["last_signal"] = {t["code"]: t["momentum"] for t in target}
        changed = False
        # 先卖不在目标里的旧仓
        for code, p in list(self.account.get("positions", {}).items()):
            if code not in {t["code"] for t in target}:
                q = self._quote(code)
                if q is not None and _float(getattr(q, "price", 0)) > 0:
                    changed |= self._sell_all(code, p, q, now, "月度调仓")
        # 再买目标里尚未持有的
        for t in target:
            code = t["code"]
            if code in self.account.get("positions", {}):
                continue
            q = self._quote(code)
            if q is None:
                continue
            changed |= self._buy_target(t, q, now)
        self._log("双动量调仓 %s: %s" % (
            month, " / ".join("%s %.1f%%" % (t["name"], t["weight"] * 100) for t in target)))
        return changed

    def _check_stops(self, now: dt.datetime) -> bool:
        changed = False
        stop_pct = float(self.settings.get("stop_pct", 15.0)) / 100.0
        for code, p in list(self.account.get("positions", {}).items()):
            q = self._quote(code)
            if q is None:
                continue
            price = _float(getattr(q, "price", 0))
            if price <= 0:
                continue
            p["peak"] = max(_float(p.get("peak"), p.get("avg_cost", 0.0)), price)
            stop_line = _float(p.get("peak"), price) * (1.0 - stop_pct)
            if price <= stop_line:
                if _int(p.get("available_lots"), 0) <= 0:
                    self._reject(code, p.get("name") or "", price, "T+1不可卖",
                                 "移动止损触发但当日买入份额不可卖", now)
                else:
                    changed |= self._sell_all(code, p, q, now, "移动止损")
        return changed

    def _tick(self, q) -> float:
        return 10 ** (-max(0, min(4, _int(getattr(q, "dp", 2), 2))))

    def _limit_up(self, q) -> float:
        return _float(getattr(q, "limit_up", 0), 0.0)

    def _limit_down(self, q) -> float:
        return _float(getattr(q, "limit_down", 0), 0.0)

    def _equity(self) -> float:
        mv = 0.0
        for code, p in self.account.get("positions", {}).items():
            q = self._quote(code)
            price = _float(getattr(q, "price", 0)) if q is not None else 0.0
            if price <= 0:
                price = _float(p.get("avg_cost"), 0.0)
            mv += price * _int(p.get("lots"), 0) * 100.0
        return float(self.account.get("cash", 0.0)) + mv

    # ---------------- 买入 ----------------------------
    def _buy_target(self, t: dict, q, now: dt.datetime) -> bool:
        code = t["code"]
        price = _float(getattr(q, "price", 0))
        if price <= 0:
            return False
        today = self._today(now)
        if not D.quote_is_today(q, today):
            return self._reject(code, t["name"], price, "行情非当日",
                                "行情源仍是上一交易日数据", now)
        if _float(getattr(q, "volume", 0)) <= 0:
            return self._reject(code, t["name"], price, "停牌", "无成交量", now)
        if getattr(q, "is_index", False):
            return self._reject(code, t["name"], price, "非ETF", "指数不参与", now)
        dp = max(0, min(4, _int(getattr(q, "dp", 2), 2)))
        tick = 10 ** (-dp)
        limit_up = self._limit_up(q)
        if limit_up > 0 and price >= limit_up - tick / 2:
            return self._reject(code, t["name"], price, "涨停买不进",
                                "涨停价 %s" % D.fmt_price(limit_up, dp), now)
        if _int(self.account.get("day_buys", {}).get(code), 0) >= 1:
            return self._reject(code, t["name"], price, "当日已买",
                                "同一标的当日最多买 1 笔", now)
        cash = float(self.account.get("cash", 0.0))
        equity = max(self._equity(), 1.0)
        weight = max(0.0, min(0.95, _float(t.get("weight"), 0.0)))
        budget = min(equity * weight, cash)
        slip = float(self.settings.get("slippage_bps", 10.0)) / 10000.0
        fill = _round_price(price * (1.0 + slip), dp)
        fees = getattr(self.app, "cfg", {}).get("fees")
        step = fill * 100.0
        lots = int(max(0.0, budget - 5.0) // step) if step > 0 else 0
        while lots > 0 and fill * lots * 100.0 + D.trade_fee(code, "buy", fill, lots, fees) > cash:
            lots -= 1
        if lots <= 0:
            return self._reject(code, t["name"], price, "资金不足",
                                "不足 1 手（100 股）", now)
        amount = round(fill * lots * 100.0, 2)
        fee = round(D.trade_fee(code, "buy", fill, lots, fees), 2)
        total = amount + fee
        self.account["cash"] = round(cash - total, 2)
        now_s = _now_iso(now)
        name = str(getattr(q, "name", "") or t["name"])
        p = {
            "code": code, "name": name, "lots": lots, "available_lots": 0,
            "avg_cost": round((amount + fee) / (lots * 100.0), 4),
            "first_time": now_s, "last_time": now_s, "peak": fill,
            "target_weight": weight, "entry_month": today[:7],
        }
        self.account.setdefault("positions", {})[code] = p
        counts = self.account.setdefault("day_buys", {})
        counts[code] = _int(counts.get(code), 0) + 1
        trade = {
            "id": len(self.account.get("trades", [])) + 1,
            "time": now_s, "code": code, "name": name, "side": "buy",
            "price": fill, "lots": lots, "amount": amount, "fee": fee,
            "pnl": None, "hold_days": None, "mfe_pct": None, "mae_pct": None,
            "reason": "双动量调仓 %.1f%%" % (weight * 100.0), "signal": "rebalance",
            "target": dict(t),
        }
        self.account.setdefault("trades", []).append(trade)
        self._log("双动量买入 %s %d手 @ %s 目标%.1f%% 现金%.2f" % (
            name or code, lots, D.fmt_price(fill, dp), weight * 100, self.account["cash"]))
        return True

    # ---------------- 卖出 ----------------------------
    def _sell_all(self, code: str, p: dict, q, now: dt.datetime, reason: str) -> bool:
        price = _float(getattr(q, "price", 0))
        if price <= 0:
            return False
        today = self._today(now)
        if not D.quote_is_today(q, today):
            return self._reject(code, p.get("name") or "", price, "行情非当日",
                                "行情源仍是上一交易日数据", now)
        if _float(getattr(q, "volume", 0)) <= 0:
            return self._reject(code, p.get("name") or "", price, "停牌", "无成交量", now)
        dp = max(0, min(4, _int(getattr(q, "dp", 2), 2)))
        tick = 10 ** (-dp)
        limit_down = self._limit_down(q)
        if limit_down > 0 and price <= limit_down + tick / 2:
            return self._reject(code, p.get("name") or "", price, "跌停卖不出",
                                "跌停价 %s" % D.fmt_price(limit_down, dp), now)
        available = _int(p.get("available_lots"), 0)
        if available <= 0:
            return self._reject(code, p.get("name") or "", price, "T+1不可卖",
                                "当日买入份额次日才可卖", now)
        lots = available
        slip = float(self.settings.get("slippage_bps", 10.0)) / 10000.0
        fill = _round_price(price * (1.0 - slip), dp)
        amount = round(fill * lots * 100.0, 2)
        fees = getattr(self.app, "cfg", {}).get("fees")
        fee = round(D.trade_fee(code, "sell", fill, lots, fees), 2)
        avg = _float(p.get("avg_cost"), 0.0)
        pnl = round((fill - avg) * lots * 100.0 - fee, 2)
        self.account["cash"] = round(float(self.account.get("cash", 0.0)) + amount - fee, 2)
        p["lots"] = _int(p.get("lots"), 0) - lots
        p["available_lots"] = max(0, _int(p.get("available_lots"), 0) - lots)
        p["last_time"] = _now_iso(now)
        first = _parse_dt(p.get("first_time") or "")
        hold_days = round((now - first).total_seconds() / 86400.0, 2) if first else None
        mfe = mae = None
        if avg > 0:
            mfe = round((_float(p.get("peak"), avg) - avg) / avg * 100.0, 2)
            mae = round((avg - _float(p.get("avg_cost"), avg)) / avg * 100.0, 2)
        trade = {
            "id": len(self.account.get("trades", [])) + 1,
            "time": p["last_time"], "code": code,
            "name": p.get("name") or str(getattr(q, "name", "")),
            "side": "sell", "price": fill, "lots": lots, "amount": amount, "fee": fee,
            "pnl": pnl, "hold_days": hold_days, "mfe_pct": mfe, "mae_pct": mae,
            "reason": reason, "signal": "stop" if "止损" in reason else "rebalance",
        }
        self.account.setdefault("trades", []).append(trade)
        if p["lots"] <= 0:
            self.account.get("positions", {}).pop(code, None)
        counts = self.account.setdefault("day_sells", {})
        counts[code] = _int(counts.get(code), 0) + 1
        self._log("双动量卖出 %s %s %d手 @ %s 盈亏%.2f 现金%.2f" % (
            p.get("name") or code, reason, lots, D.fmt_price(fill, dp), pnl,
            self.account["cash"]))
        return True

    def _reject(self, code: str, name: str, price: float, reason: str,
                detail: str, now: dt.datetime | None = None) -> bool:
        now = now or self.clock()
        key = (self._today(now), code, reason)
        if key in self._reject_seen:
            return False
        self._reject_seen.add(key)
        self.account.setdefault("rejects", []).append({
            "time": _now_iso(now), "code": code, "name": name,
            "price": round(_float(price), 4), "reason": reason, "detail": detail,
        })
        self.account["rejects"] = self.account["rejects"][-600:]
        return True

    def _quote(self, code: str):
        return self._quotes.get(code) or (getattr(self.app, "quotes", {}) or {}).get(code)

    # ---------------- 统计 ----------------------------
    def stats(self) -> dict:
        positions = self.account.get("positions", {})
        trades = self.account.get("trades", [])
        cash = _float(self.account.get("cash"), 0.0)
        mv = 0.0
        for code, p in positions.items():
            q = self._quote(code)
            price = _float(getattr(q, "price", 0)) if q is not None else 0.0
            if price <= 0:
                price = _float(p.get("avg_cost"), 0.0)
            mv += price * _int(p.get("lots"), 0) * 100.0
        equity = cash + mv
        init = _float(self.account.get("init_cash"), 1.0) or 1.0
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
            price = _float(getattr(q, "price", 0)) or _float(
                positions.get(code, {}).get("avg_cost"), 0.0)
            prev = _float(getattr(q, "prev_close", 0))
            day_pnl += D.day_pnl_of(by_code.get(code, []), price, prev, today,
                                    str(getattr(q, "time", "") or ""))
        sells = [t for t in trades if t.get("side") == "sell" and t.get("pnl") is not None]
        wins = [t for t in sells if _float(t.get("pnl")) > 0]
        losses = [t for t in sells if _float(t.get("pnl")) < 0]
        win_rate = (len(wins) / len(sells) * 100.0) if sells else None
        pf = None
        if losses:
            pf = sum(_float(t.get("pnl")) for t in wins) / abs(
                sum(_float(t.get("pnl")) for t in losses))
        series = [_float(e.get("equity")) for e in self.account.get("equity", [])]
        series.append(equity)
        peak = 0.0
        max_dd = 0.0
        for v in series:
            if v <= 0:
                continue
            peak = max(peak, v)
            if peak > 0:
                max_dd = max(max_dd, (peak - v) / peak * 100.0)
        holds = [_float(t.get("hold_days")) for t in sells
                 if t.get("hold_days") is not None]
        mfes = [_float(t.get("mfe_pct")) for t in sells if t.get("mfe_pct") is not None]
        maes = [_float(t.get("mae_pct")) for t in sells if t.get("mae_pct") is not None]
        return {
            "equity": equity, "cash": cash, "market_value": mv,
            "day_pnl": day_pnl, "total_pnl": equity - init,
            "return_pct": (equity - init) / init * 100.0,
            "realized": sum(_float(t.get("pnl")) for t in sells),
            "closed": len(sells), "win_rate": win_rate, "profit_factor": pf,
            "max_drawdown": max_dd,
            "avg_hold": (sum(holds) / len(holds)) if holds else None,
            "avg_mfe": (sum(mfes) / len(mfes)) if mfes else None,
            "avg_mae": (sum(maes) / len(maes)) if maes else None,
            "trade_count": len(trades), "reject_count": len(self.account.get("rejects", [])),
            "position_count": len(positions), "max_positions": 2,
            "running": bool(self.account.get("running")),
            "init_cash": init,
            "target": list(self.account.get("target") or []),
            "target_date": str(self.account.get("target_date") or ""),
            "last_rebalance_month": str(self.account.get("last_rebalance_month") or ""),
            "data": self.data_status(),
        }

    def position_rows(self) -> list[dict]:
        rows = []
        stop_pct = float(self.settings.get("stop_pct", 15.0)) / 100.0
        target = {t["code"]: t for t in self.account.get("target", [])}
        for code, p in self.account.get("positions", {}).items():
            q = self._quote(code)
            price = _float(getattr(q, "price", 0)) if q is not None else 0.0
            if price <= 0:
                price = _float(p.get("avg_cost"), 0.0)
            lots = _int(p.get("lots"), 0)
            avg = _float(p.get("avg_cost"), 0.0)
            mv = price * lots * 100.0
            fl = (price - avg) * lots * 100.0 if avg > 0 else 0.0
            flpct = (price / avg - 1.0) * 100.0 if avg > 0 else 0.0
            peak = _float(p.get("peak"), price)
            stop_line = peak * (1.0 - stop_pct)
            if _int(p.get("available_lots"), 0) <= 0:
                state = "T+1"
            elif price <= stop_line:
                state = "止损区"
            else:
                state = "持有"
            rows.append({
                "code": code, "name": p.get("name") or NAME_MAP.get(code, code),
                "lots": lots, "available": _int(p.get("available_lots"), 0),
                "avg": avg, "price": price, "dp": max(0, min(4, _int(getattr(q, "dp", 2), 2))),
                "mv": mv, "fl": fl, "flpct": flpct,
                "stop": stop_line, "peak": peak,
                "target_weight": _float(target.get(code, {}).get("weight"), 0.0),
                "first": str(p.get("first_time") or ""), "state": state,
            })
        return rows

    def target_rows(self) -> list[dict]:
        rows = []
        positions = self.account.get("positions", {})
        for t in self.account.get("target", []):
            rows.append(dict(t, held=bool(t.get("code") in positions)))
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
            "cash": round(_float(self.account.get("cash")), 2),
        })
        self.account["equity"] = self.account["equity"][-2000:]

    def export_csv(self) -> list[str]:
        stamp = self.clock().strftime("%Y%m%d_%H%M%S")
        paths = []
        trades_path = os.path.join(self.base_dir, "dual_trades_%s.csv" % stamp)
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
        rejects_path = os.path.join(self.base_dir, "dual_rejects_%s.csv" % stamp)
        with open(rejects_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["时间", "代码", "名称", "价格", "原因", "说明"])
            for r in self.account.get("rejects", []):
                w.writerow([r.get("time"), r.get("code"), r.get("name"),
                            r.get("price"), r.get("reason"), r.get("detail")])
        paths.append(rejects_path)
        return paths


class DualWindow(BaseDialog):
    """双动量模拟盘窗口; 独立账本, 不显示算法 A 的持仓。"""

    key = "dual"
    follow_app_topmost = True
    COLS_POS = (
        ("name", "名称", 96, "w"), ("code", "代码", 66, "w"),
        ("lots", "持仓(手)", 58, "e"), ("avail", "可卖", 50, "e"),
        ("cost", "成本", 70, "e"), ("price", "现价", 70, "e"),
        ("mv", "市值", 84, "e"), ("fl", "浮动盈亏", 84, "e"),
        ("flpct", "盈亏%", 62, "e"), ("stop", "移动止损", 76, "e"),
        ("peak", "峰值", 68, "e"), ("state", "状态", 72, "c"),
    )
    COLS_TARGET = (
        ("name", "名称", 96, "w"), ("code", "代码", 66, "w"),
        ("weight", "目标权重", 72, "e"), ("mom", "12月动量", 84, "e"),
        ("held", "当前", 60, "c"),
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
        self.engine = app.dual
        super().__init__(app, "双动量模拟盘 · 初始 3 万", 1160, 740,
                         min_size=(1000, 640))
        self.header("双动量模拟盘 · 初始 3 万",
                    "ETF 轮动 · 每月调仓 · 15% 移动止损 · 独立账本")
        self._build()
        self.engine.attach_window(self)
        self.refresh()
        self._tick()
        self._apply_topmost()
        self._fit_work_area()
        self.win.after(80, self._fit_work_area)

    def _fit_work_area(self):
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
        body.grid_rowconfigure(2, weight=3)
        body.grid_rowconfigure(3, weight=2)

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

        target_card = self._card(body, "本月目标 / 12 个月动量")
        target_card.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self.target_tree = self._tree(target_card, self.COLS_TARGET, height=3)
        self.target_hint = self._hint(self.target_tree, "开始后按月度动量生成目标")

        pos_card = self._card(body, "持仓明细")
        pos_card.grid(row=2, column=0, sticky="nsew", pady=(0, 8))
        self.pos_tree = self._tree(pos_card, self.COLS_POS, height=7)
        self.pos_hint = self._hint(self.pos_tree, "暂无持仓；每月调仓后持有前 2 名 ETF")

        bottom = tk.Frame(body, bg=pal["panel"])
        bottom.grid(row=3, column=0, sticky="nsew")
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
        self.foot.grid(row=4, column=0, sticky="ew", pady=(8, 0))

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
        data = st["data"]
        target = st["target"]
        if st["running"]:
            self.status.config(
                text="运行中 · 数据 %d/%d · 目标 %d 只 · 本月调仓 %s · 拒单 %d" % (
                    data["codes"], data["total"], len(target),
                    st["last_rebalance_month"] or "待生成", st["reject_count"]),
                fg=pal["accent"])
            self.run_btn.text = "暂停"
        else:
            self.status.config(
                text="已暂停 · 数据 %d/%d · 目标 %d 只 · 拒单 %d" % (
                    data["codes"], data["total"], len(target), st["reject_count"]),
                fg=pal["muted"])
            self.run_btn.text = "开始"
        try:
            self.run_btn._draw()
        except Exception:
            pass

        self.target_tree.delete(*self.target_tree.get_children())
        trows = self.engine.target_rows()
        for t in trows:
            values = (t.get("name") or "", D.code_digits(t.get("code") or ""),
                      "%.1f%%" % (_float(t.get("weight")) * 100),
                      "%+.2f%%" % (_float(t.get("momentum")) * 100),
                      "持有" if t.get("held") else "待买")
            self.target_tree.insert("", "end", values=values,
                                    tags=("up" if t.get("held") else "flat",))
        self._hint_show(self.target_hint, not trows)

        self.pos_tree.delete(*self.pos_tree.get_children())
        rows = self.engine.position_rows()
        for r in rows:
            values = (
                r["name"], D.code_digits(r["code"]), r["lots"], r["available"],
                D.fmt_price(r["avg"], r["dp"]), D.fmt_price(r["price"], r["dp"]),
                D.fmt_money(r["mv"]), D.fmt_money_signed(r["fl"]),
                D.fmt_pct(r["flpct"]), D.fmt_price(r["stop"], r["dp"]),
                D.fmt_price(r["peak"], r["dp"]), r["state"],
            )
            tag = "up" if r["fl"] > 0 else ("down" if r["fl"] < 0 else "flat")
            self.pos_tree.insert("", "end", values=values, tags=(tag,))
        self._hint_show(self.pos_hint, not rows)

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
                tag = "up" if _float(pnl) > 0 else ("down" if _float(pnl) < 0 else "flat")
            self.trade_tree.insert("", "end", values=values, tags=(tag,))
        self._hint_show(self.trade_hint, not trades)

        self.reject_tree.delete(*self.reject_tree.get_children())
        rejects = self.engine.reject_rows()
        for r in rejects:
            self.reject_tree.insert("", "end", values=(
                str(r.get("time") or "")[11:], r.get("name") or "",
                D.fmt_price(_float(r.get("price")), 2), r.get("reason") or "",
                r.get("detail") or "",
            ))
        self._hint_show(self.reject_hint, not rejects)

        pf = st["profit_factor"]
        pf_text = "-" if pf is None else ("∞" if not math.isfinite(pf) else "%.2f" % pf)
        hold = "-" if st["avg_hold"] is None else "%.1f" % st["avg_hold"]
        win = "-" if st["win_rate"] is None else "%.1f%%" % st["win_rate"]
        self.foot.config(
            text="已平仓 %d 笔 · 胜率 %s · 盈亏比 %s · 最大回撤 %.2f%% · "
                 "平均持仓 %s 天 · 累计成交 %d 笔 · 下次调仓 下月首个交易日" % (
                     st["closed"], win, pf_text, st["max_drawdown"], hold, st["trade_count"]))

    def _toggle(self):
        self.engine.toggle_running()
        self.refresh()

    def _reset(self):
        if not messagebox.askokcancel(
                "重置双动量模拟盘",
                "将清空当前 DUAL-1 的持仓、成交、拒单与权益，重新回到 3 万初始资金。\n"
                "算法 A 的 paper_account.json 不受影响。继续？"):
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
                self.win.after(1500, self._tick)
        except tk.TclError:
            pass
