# -*- coding: utf-8 -*-
"""股票智能选股悬浮窗 (StockPick)
============================================
基于 AI 大模型的桌面选股悬浮窗：行情、板块成分、标签内选股与 AI 研判压缩在一条悬浮条上。
  - 左边: 当前自选股涨跌幅(点击/方向键切换)
  - 中间: 持仓当日盈亏(有持仓时显示)
  - 右边: 指数涨跌幅
  - 悬停: 弹出详情卡(名称/现价/涨跌/分时图/OHLC/量额/持仓盈亏)
  - 右键: 深色菜单(设置/自选/持仓/切换/置顶/帮助/退出)

技术要点:
  - 双窗口: 视觉窗口(色键透明, 只画文字/胶囊) + 交互窗口(几乎全透明, 整块命中),
    保证"背景透明"的同时, 悬停/点击/拖动都容易命中。
  - 全部 UI 由 tkinter Canvas 自绘, 只依赖标准库, 可打包为单文件 exe。
  - 支持多显示器、高 DPI、深浅主题、红涨绿跌/绿涨红跌、开机自启。

数据源: 腾讯行情接口 https://qt.gtimg.cn/ (免费、低延迟, A股约3秒/笔)
用法:
    python stock_bar.py          启动
    python stock_bar.py --check  自检: 拉取一次行情并打印
    python stock_bar.py --help   查看帮助
配置: 同目录 config.json (首次运行自动生成); 日志: stock_bar.log
"""
from __future__ import annotations

import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import unicodedata
from ctypes import wintypes

try:
    import winreg
except ImportError:  # pragma: no cover - 仅 Windows
    winreg = None

import sb_data as D
import sb_detail
import sb_ui
import sb_alpha158
import sb_multi
import alpha158_job
from sb_theme import (Fonts, KEY_COLOR, Screen, darken, draw_round_rect,
                      enable_dpi_awareness, focus_window, force_topmost,
                      insert_below, lighten, mix, palette, sample_screen_rect,
                      set_topmost, set_window_alpha)
from sb_widgets import MenuPopup

APP_NAME = "股票智能选股悬浮窗"
APP_NAME_EN = "StockPick"
APP_VERSION = "2.3.12"
REPO_URL = "https://github.com/gdy4803-maker/stock-bar"

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOG_PATH = os.path.join(BASE_DIR, "stock_bar.log")
LOCK_PATH = os.path.join(BASE_DIR, "stock_bar.lock")
UPDATE_CACHE = os.path.join(BASE_DIR, "update_cache.json")   # 更新检查结果缓存

INTERVALS = (0.5, 1, 2, 3, 5, 10)

DEFAULT_CONFIG = {
    "stocks": [
        "sh600519", "sz300750", "sz002594", "sh688981", "sz000858", "sh601318",
    ],
    "index": "sh000001",
    "interval_seconds": 2,
    "opacity": 0.92,
    "bg_opacity": 1.0,        # 胶囊背景不透明度; 0 = 只显示文字(透明背景)
    "topmost": True,
    "font_size": 12,
    "window_pos": None,
    "holdings": {},
    "holdings_layout": {},           # 持仓窗口布局记忆(尺寸/两个列表高度)
    "fees": dict(D.DEFAULT_FEES),   # 交易手续费: 佣金费率/起收/印花税
    "appearance": "pill",     # pill=胶囊(带名称) | compact=紧凑(仅数字) | multi=多股同看
    "multi_view_count": 5,    # 多股同看：列表显示的个股数量(上限=自选股数)
    "theme": "dark",          # dark | light
    "show_name": True,        # 胶囊里是否显示股票名称
    "cn_colors": True,        # True=红涨绿跌, False=绿涨红跌
    "card_mode": "detail",    # detail=详细(含分时图) | simple=简洁(纯文字)
    "card_opacity": 1.0,      # 悬停卡片透明度 0.10 ~ 1.0
    "window_opacity": 1.0,    # 所有弹窗/详细窗口不透明度 0.40 ~ 1.0
    "pnl_display": "money",   # 行情条持仓段显示: money=当日盈亏金额 | pct=涨幅
    "dock_taskbar": False,    # True=嵌入任务栏(左), 拖动只在任务栏内滑动
    "alpha_auto_enabled": True,       # 交易日收盘后自动 sync + select
    "alpha_auto_time": "16:00",       # 自动执行时间（程序需保持运行）
    "alpha_auto_last_date": "",       # 自动任务已完成/跳过的日期
    "alpha_last_job": {},             # 最近一次 Alpha158 任务结果
    "paper": {                # 2.0.2 策略模拟盘（算法 A）
        "init_cash": 30000.0,
        "max_positions": 5,
        "per_trade_pct": 20.0,
        "max_single_pct": 50.0,
        "allow_secondary": True,
        "auto_sell": True,
        "breakeven_after_tp1": True,
        "slippage_bps": 0.0,
        "exclude_st": True,
    },
    "dual": {                 # 2.0.3 双动量模拟盘（DUAL-1，独立账本）
        "init_cash": 30000.0,
        "top_n": 2,
        "stop_pct": 15.0,
        "slippage_bps": 10.0,
    },
}

INPUT_BG = "#0B0C10"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "StockBar"
STARTUP_DIR = os.path.join(os.environ.get("APPDATA", ""),
                           r"Microsoft\Windows\Start Menu\Programs\Startup")
STARTUP_FILE = os.path.join(STARTUP_DIR, "StockBar.vbs")
STARTUP_COMMON_DIR = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"),
                                  r"Microsoft\Windows\Start Menu\Programs\StartUp")
STARTUP_COMMON_FILE = os.path.join(STARTUP_COMMON_DIR, "StockBar.vbs")
STARTUP_FILES = (STARTUP_FILE, STARTUP_COMMON_FILE)


# ---------------- 配置 ----------------
def _default_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg["stocks"] = list(DEFAULT_CONFIG["stocks"])
    cfg["holdings"] = {}
    cfg["fees"] = dict(DEFAULT_CONFIG["fees"])
    cfg["paper"] = dict(DEFAULT_CONFIG["paper"])
    cfg["dual"] = dict(DEFAULT_CONFIG["dual"])
    cfg["alpha_last_job"] = {}
    return cfg


def normalize_config(raw: dict | None) -> dict:
    cfg = _default_config()
    if isinstance(raw, dict):
        cfg.update(raw)
    # 自选股
    stocks, seen = [], set()
    for code in cfg.get("stocks") or []:
        if not isinstance(code, str):
            continue
        code = D.normalize_code(code)
        if code and code not in seen:
            seen.add(code)
            stocks.append(code)
    cfg["stocks"] = stocks[:40]
    cfg["index"] = D.normalize_code(str(cfg.get("index") or "sh000001"), as_index=True)
    try:
        interval = float(cfg.get("interval_seconds", 2))
    except (TypeError, ValueError):
        interval = 2.0
    if interval not in INTERVALS:
        interval = min(INTERVALS, key=lambda v: abs(v - interval))
    cfg["interval_seconds"] = interval
    try:
        cfg["opacity"] = max(0.10, min(1.0, float(cfg.get("opacity", 0.92))))
    except (TypeError, ValueError):
        cfg["opacity"] = 0.92
    if raw is None:
        bg = 1.0                            # 全新配置: 背景默认不透明
    elif isinstance(raw, dict) and "bg_opacity" in raw:
        try:
            bg = float(cfg.get("bg_opacity", 1.0))
        except (TypeError, ValueError):
            bg = 1.0
    else:
        bg = cfg["opacity"]                 # 旧配置迁移: 原整体不透明度视为背景
    cfg["bg_opacity"] = max(0.0, min(1.0, bg))
    try:
        cfg["font_size"] = max(10, min(16, int(cfg.get("font_size", 12))))
    except (TypeError, ValueError):
        cfg["font_size"] = 12
    cfg["topmost"] = bool(cfg.get("topmost", True))
    cfg["show_name"] = bool(cfg.get("show_name", True))
    cfg["cn_colors"] = bool(cfg.get("cn_colors", True))
    if cfg.get("appearance") == "minimal":
        cfg["appearance"] = "compact"
    if cfg.get("appearance") not in ("pill", "compact", "multi"):
        cfg["appearance"] = "pill"
    try:
        mvc = int(cfg.get("multi_view_count", 5))
    except (TypeError, ValueError):
        mvc = 5
    cfg["multi_view_count"] = max(1, min(max(1, len(cfg.get("stocks") or [])), mvc))
    if cfg.get("card_mode") not in ("detail", "simple"):
        cfg["card_mode"] = "detail"
    try:
        card_op = float(cfg.get("card_opacity", 1.0))
    except (TypeError, ValueError):
        card_op = 1.0
    cfg["card_opacity"] = max(0.10, min(1.0, card_op))
    try:
        win_op = float(cfg.get("window_opacity", 1.0))
    except (TypeError, ValueError):
        win_op = 1.0
    cfg["window_opacity"] = max(0.40, min(1.0, win_op))
    if cfg.get("pnl_display") not in ("money", "pct"):
        cfg["pnl_display"] = "money"
    if cfg.get("theme") not in ("dark", "light"):
        cfg["theme"] = "dark"
    cfg["dock_taskbar"] = bool(cfg.get("dock_taskbar", False))
    if cfg.get("appearance") == "multi":
        cfg["dock_taskbar"] = False      # 多股同看不支持嵌入任务栏
    cfg["alpha_auto_enabled"] = bool(cfg.get("alpha_auto_enabled", True))
    raw_time = str(cfg.get("alpha_auto_time") or "16:00").strip()
    try:
        hh, mm = [int(x) for x in raw_time.split(":")[:2]]
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            cfg["alpha_auto_time"] = "%02d:%02d" % (hh, mm)
        else:
            cfg["alpha_auto_time"] = "16:00"
    except Exception:
        cfg["alpha_auto_time"] = "16:00"
    raw_last = str(cfg.get("alpha_auto_last_date") or "")
    cfg["alpha_auto_last_date"] = raw_last[:10] if len(raw_last) >= 10 else ""
    last_job = cfg.get("alpha_last_job")
    cfg["alpha_last_job"] = dict(last_job) if isinstance(last_job, dict) else {}
    paper = dict(DEFAULT_CONFIG["paper"])
    raw_paper = cfg.get("paper")
    if isinstance(raw_paper, dict):
        paper.update(raw_paper)
    try:
        paper["init_cash"] = max(1000.0, float(paper.get("init_cash", 30000.0)))
    except (TypeError, ValueError):
        paper["init_cash"] = 30000.0
    try:
        paper["max_positions"] = max(1, min(20, int(paper.get("max_positions", 5))))
    except (TypeError, ValueError):
        paper["max_positions"] = 5
    for key, default, lo, hi in (
            ("per_trade_pct", 20.0, 5.0, 100.0),
            ("max_single_pct", 50.0, 10.0, 100.0),
            ("slippage_bps", 0.0, 0.0, 50.0)):
        try:
            paper[key] = max(lo, min(hi, float(paper.get(key, default))))
        except (TypeError, ValueError):
            paper[key] = default
    for key in ("allow_secondary", "auto_sell", "breakeven_after_tp1", "exclude_st"):
        paper[key] = bool(paper.get(key, DEFAULT_CONFIG["paper"][key]))
    cfg["paper"] = paper
    dual = dict(DEFAULT_CONFIG["dual"])
    raw_dual = cfg.get("dual")
    if isinstance(raw_dual, dict):
        dual.update(raw_dual)
    try:
        dual["init_cash"] = max(1000.0, float(dual.get("init_cash", 30000.0)))
    except (TypeError, ValueError):
        dual["init_cash"] = 30000.0
    try:
        dual["top_n"] = max(1, min(2, int(dual.get("top_n", 2))))
    except (TypeError, ValueError):
        dual["top_n"] = 2
    for key, default, lo, hi in (
            ("stop_pct", 15.0, 5.0, 30.0),
            ("slippage_bps", 10.0, 0.0, 50.0)):
        try:
            dual[key] = max(lo, min(hi, float(dual.get(key, default))))
        except (TypeError, ValueError):
            dual[key] = default
    cfg["dual"] = dual
    pos = cfg.get("window_pos")
    if not (isinstance(pos, dict) and isinstance(pos.get("x"), (int, float))
            and isinstance(pos.get("y"), (int, float))):
        cfg["window_pos"] = None
    holdings = {}
    for code, h in (cfg.get("holdings") or {}).items():
        if not isinstance(code, str) or not isinstance(h, dict):
            continue
        code = D.normalize_code(code)
        if not code:
            continue
        trades = []
        raw_trades = h.get("trades")
        if isinstance(raw_trades, list):
            for t in raw_trades:
                if not isinstance(t, dict):
                    continue
                side = t.get("side")
                if side not in ("buy", "sell"):
                    continue
                try:
                    price = float(t.get("price") or 0)
                    lots = int(t.get("lots") or 0)
                    fee = float(t.get("fee") or 0)
                except (TypeError, ValueError):
                    continue
                if lots <= 0 or price < 0:
                    continue
                trades.append({
                    "time": str(t.get("time") or "")[:24],
                    "side": side,
                    "price": round(price, 4),
                    "lots": lots,
                    "fee": round(max(0.0, fee), 2),
                    "note": str(t.get("note") or "")[:40],
                })
        else:
            # 旧格式(手数+成本价)迁移为一条"期初持仓"买入记录
            try:
                lots = int(h.get("lots", 0))
            except (TypeError, ValueError):
                lots = 0
            try:
                cost = float(h.get("cost")) if h.get("cost") else 0.0
            except (TypeError, ValueError):
                cost = 0.0
            if lots > 0:
                trades.append({"time": "期初", "side": "buy",
                               "price": round(max(0.0, cost), 4),
                               "lots": lots, "fee": 0.0, "note": "期初持仓"})
        if trades:
            holdings[code] = {"trades": trades}
    cfg["holdings"] = holdings
    # 交易手续费(可配置): 缺项/非法值回落默认
    fees = dict(D.DEFAULT_FEES)
    for k, v in (cfg.get("fees") or {}).items():
        if k in fees:
            try:
                fv = float(v)
                if fv >= 0:
                    fees[k] = fv
            except (TypeError, ValueError):
                pass
    cfg["fees"] = fees
    # 持仓窗口布局记忆
    lay = cfg.get("holdings_layout")
    clean_lay = {}
    if isinstance(lay, dict):
        for k in ("w", "h", "h_top", "h_log"):
            try:
                v = int(lay.get(k) or 0)
                if v > 0:
                    clean_lay[k] = v
            except (TypeError, ValueError):
                pass
    cfg["holdings_layout"] = clean_lay
    return cfg


def load_config() -> dict:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                return normalize_config(json.load(f))
        except Exception:
            try:
                os.replace(CONFIG_PATH, CONFIG_PATH + ".bak")
            except OSError:
                pass
    return normalize_config(None)


def save_config(cfg: dict) -> bool:
    try:
        text = json.dumps(cfg, ensure_ascii=False, indent=2)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        # 原地覆盖，不用 os.replace：删旧文件的动作在本机会被文件保护钩子丢进回收站
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            f.write(text)
        return True
    except OSError:
        return False


def _short_name(name: str, limit: int = 4) -> str:
    """名称截断到 limit 个字符; 不切断连续的字母/数字。"""
    n = (name or "").strip()
    if not n or len(n) <= limit:
        return n
    cut = n[:limit]
    if n[limit - 1].isascii() and n[limit - 1].isalnum():
        j = limit
        while j < len(n) and n[j].isascii() and n[j].isalnum():
            j += 1
        return n[:j]
    return cut


def _index_short(name: str) -> str:
    n = (name or "").strip()
    for key, short in (("上证指数", "上证"), ("深证成指", "深成"), ("创业板指", "创业板"),
                       ("科创50", "科创50"), ("北证50", "北证50"), ("沪深300", "沪深300"),
                       ("中证500", "中证500"), ("中证1000", "中证1000")):
        if n.startswith(key):
            return short
    return _short_name(n, 4) or "指数"


# ---------------- 开机自启 ----------------
TASK_NAME = "StockBar"


def _autostart_parts() -> tuple[str, str]:
    """返回 (程序路径, 参数)。"""
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable), ""
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        cand = exe[:-len("python.exe")] + "pythonw.exe"
        if os.path.exists(cand):
            exe = cand
    return exe, f'"{os.path.join(BASE_DIR, "stock_bar.py")}"'


def _autostart_command() -> str:
    exe, args = _autostart_parts()
    return f'"{exe}" {args}'.rstrip()


def _startup_vbs() -> str:
    """生成登录时静默启动的 VBS(注册表不可写时的备用方案)。"""
    cmd = _autostart_command()
    arg = '"' + cmd.replace('"', '""') + '"'
    return 'CreateObject("WScript.Shell").Run ' + arg + ', 0, False\r\n'


def _write_startup_vbs() -> bool:
    errors = []
    for path in STARTUP_FILES:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="mbcs", newline="\r\n") as f:
                f.write(_startup_vbs())
            return True
        except OSError as exc:
            errors.append(f"{path}: {exc!r}")
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") +
                    "写入启动文件夹失败: " + " | ".join(errors) + "\n")
    except OSError:
        pass
    return False


def _remove_startup_vbs() -> None:
    for path in STARTUP_FILES:
        try:
            os.remove(path)
        except OSError:
            pass


def _sched_task_exists() -> bool:
    """计划任务方式的开机自启是否已注册。"""
    try:
        p = subprocess.run(["schtasks", "/query", "/tn", TASK_NAME],
                           capture_output=True, timeout=10)
        return p.returncode == 0
    except Exception:
        return False


def _write_sched_task() -> bool:
    """用计划任务(登录触发)注册开机自启 —— 注册表/启动文件夹被安全软件拦截时的第三通道。

    当前用户可在不提权的情况下注册自己的登录任务(PowerShell TaskScheduler cmdlet)。
    """
    exe, args = _autostart_parts()

    def q(s: str) -> str:
        return s.replace("'", "''")

    ps = (
        "$a=New-ScheduledTaskAction -Execute '%s' -Argument '%s';"
        "$t=New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME;"
        "Register-ScheduledTask -TaskName '%s' -Action $a -Trigger $t "
        "-RunLevel Limited -Force | Out-Null"
    ) % (q(exe), q(args), q(TASK_NAME))
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True, timeout=40)
        ok = p.returncode == 0 and _sched_task_exists()
    except Exception:
        ok = False
    if not ok:
        try:
            err = (p.stderr or b"").decode("mbcs", "ignore").strip()
        except Exception:
            err = "?"
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") +
                        f"计划任务自启注册失败: {err}\n")
        except OSError:
            pass
    return ok


def _remove_sched_task() -> bool:
    """删除计划任务, 返回 True 表示删除后仍然存在(被拦截)。"""
    try:
        subprocess.run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"],
                       capture_output=True, timeout=20)
    except Exception:
        pass
    if _sched_task_exists():
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false"],
                capture_output=True, timeout=30)
        except Exception:
            pass
    return _sched_task_exists()


def _autostart_fast_paths() -> bool:
    """不跑 schtasks 子进程的自启检查(启动文件夹 / 注册表 Run), 毫秒级。"""
    if any(os.path.exists(p) for p in STARTUP_FILES):
        return True
    if winreg is not None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                winreg.QueryValueEx(key, RUN_VALUE)
            return True
        except Exception:
            pass
    return False


def is_autostart() -> bool:
    return _autostart_fast_paths() or _sched_task_exists()


def set_autostart(enabled: bool) -> bool:
    """依次尝试: 注册表 Run -> 启动文件夹 VBS -> 计划任务。

    前两条容易被安全软件(如火绒"启动项防护")拦截, 计划任务是另一条通道。
    """
    if not enabled:
        if winreg is not None:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                    winreg.KEY_SET_VALUE) as key:
                    try:
                        winreg.DeleteValue(key, RUN_VALUE)
                    except FileNotFoundError:
                        pass
            except Exception:
                pass
        _remove_startup_vbs()
        still_task = _remove_sched_task()
        # 复用 _remove_sched_task 内部已有的查询结果, 不再额外跑一次 schtasks /query
        return not (_autostart_fast_paths() or still_task)

    errors = []
    # 1) 注册表
    if winreg is not None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ,
                                  _autostart_command())
            _remove_startup_vbs()
            _remove_sched_task()
            return True
        except Exception as exc:
            errors.append(f"注册表: {exc!r}")
    # 2) 启动文件夹
    if _write_startup_vbs():
        _remove_sched_task()
        return True
    errors.append("启动文件夹: 被拒绝")
    # 3) 计划任务
    if _write_sched_task():
        return True
    errors.append("计划任务: 被拒绝")
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") +
                    "写入开机自启失败(三种方式): " + " | ".join(errors) + "\n")
    except OSError:
        pass
    return False


# ---------------- 单实例 ----------------
def _pid_alive(pid: int) -> bool:
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        code = wintypes.DWORD()
        ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return code.value == 259
    except Exception:
        return False


def _pid_image(pid: int) -> str:
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return ""
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
        ctypes.windll.kernel32.CloseHandle(h)
        return buf.value if ok else ""
    except Exception:
        return ""


def _instance_pid() -> int:
    """已有实例返回其 PID, 否则返回 0。"""
    try:
        with open(LOCK_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        pid = int(data.get("pid", 0))
        exe = str(data.get("exe", ""))
    except Exception:
        return 0
    if pid <= 0 or not _pid_alive(pid):
        return 0
    running = os.path.basename(_pid_image(pid)).lower()
    mine = os.path.basename(sys.executable).lower()
    if running and mine and running != mine:
        return 0
    return pid


def _write_lock() -> None:
    try:
        with open(LOCK_PATH, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "exe": os.path.abspath(sys.executable),
                       "started": time.strftime("%Y-%m-%d %H:%M:%S")}, f)
    except OSError:
        pass


def _remove_lock() -> None:
    try:
        if _instance_pid() == os.getpid():
            os.remove(LOCK_PATH)
    except OSError:
        pass


def _flash_existing() -> None:
    """让已在运行的窗口闪一下并置前。"""
    try:
        user32 = ctypes.windll.user32
        user32.FindWindowW.restype = ctypes.c_void_p
        user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        hwnd = user32.FindWindowW(None, APP_NAME)
        if not hwnd:
            return
        user32.SetForegroundWindow(hwnd)
        for _ in range(3):
            user32.ShowWindow(hwnd, 0)
            time.sleep(0.16)
            user32.ShowWindow(hwnd, 8)
            time.sleep(0.16)
    except Exception:
        pass


# ---------------- 主程序 ----------------
class StockBar:
    INTERVALS = INTERVALS

    def __init__(self, cfg: dict):
        self.version = APP_VERSION
        self.name = APP_NAME
        self.name_en = APP_NAME_EN
        self.repo_url = REPO_URL
        self.base_dir = BASE_DIR
        self.cfg = normalize_config(cfg)
        self.screen = Screen()
        self.quotes: dict[str, D.Quote] = {}
        self.pick_codes: list[str] = []
        self.pick_index = 0
        self.index_code = ""
        self._detail_names: dict[str, str] = {}
        self.pal = palette(self.cfg["theme"], self.cfg["cn_colors"])
        self.multi = sb_multi.MultiPaper(self)
        self._dialogs: dict[str, object] = {}
        self._q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._gen = 0
        self._last_msg_at = time.time()      # 看门狗: 最近一次收到取数线程消息的时间
        self._alpha_auto_next_try = 0.0       # 自动任务失败后的重试时间
        self.alpha_job = alpha158_job.Alpha158Job(self, notify=self._on_alpha_job_state)
        self._auction: dict[str, list] = {}  # 集合竞价采样 {code: [(时间戳, 虚拟撮合价), ...]}
        self._auction_prev: dict[str, float] = {}   # 存档里的昨收(行情为空时兜底)
        self._score_weights = None         # 训练出的评分权重(无则用启发式)
        self._update_info = None             # 发现的新版本 {tag,url,size}
        self._update_stage = ""              # 更新进度文案
        self._update_check_state = ""        # "" 未检查 | ok 成功 | fail 失败(限流/网络)
        self._updating = False
        self._minute_cache: dict[str, tuple[float, D.MinuteSeries | None]] = {}
        self._minute_pending: set[str] = set()
        self._minute_waiters: dict[str, list] = {}
        self._menu: MenuPopup | None = None
        self._card = None
        self._drag = None
        self._pressed = False
        self._hovering = False
        self._hover_zone = "pick"
        self._hover_code = ""            # 多股样式: 当前悬停的个股代码
        self._hover_row_key = None       # 多股样式: 当前悬停行 (kind, code)
        self._last_pointer = None        # 上一次轮询的鼠标位置(区分"键盘换焦点"与"鼠标换行")
        self._rows = []                  # 多股样式: 各行命中区 [{kind, code, y0, y1}]
        self._multi_top = 0              # 兼容旧字段(已不再滚动); 真正的行内容见 _multi_slots
        self._multi_slots = []           # 多股样式: 每行显示的股票(自选子集, 可单独换股)
        self._multi_focus = 0            # 多股样式: 当前焦点行下标(快捷键只换这一行)
        self._active_appearance = ""     # 已生效的显示样式(用于识别"刚打开多股"时重排持仓优先)
        self._drag_moved = False         # 本次按下是否已超过拖动阈值
        self._hover_after = None
        self._auction_saved = ""         # 竞价数据当天是否已存盘
        self._ai_auto_date = ""          # AI 研判当天是否已自动跑过
        self._error = False
        self._last_vals: dict[str, float | None] = {}
        self._flash: dict[str, float] = {}
        self._x = self._y = 0
        self._w = self._h = 0
        self._first_place = True
        self._tick = 0
        self._wall_cache = None      # (采样时间, 壁纸采样色)
        self._text_key = None        # 文字层色键 = 文字背后合成色
        self._bg_alpha_on = None     # 已应用的层透明度(避免无谓的属性设置)
        self._text_alpha_on = None
        self._topmost_on = None

        self.root = tk.Tk()
        self.root.report_callback_exception = self._tk_callback_error
        self.root.title(APP_NAME)
        try:
            import sb_logo
            self._logo_photo = sb_logo.photo()
            self.root.iconphoto(True, self._logo_photo)   # 窗口左上角 Logo
        except Exception:
            self._logo_photo = None
        self.root.overrideredirect(True)
        # 文字层: 色键 = 胶囊底色, ClearType 会混到底色上, 文字锐利无彩边
        self.root.configure(bg=self.pal["bar_bg"])
        try:
            self.root.tk.call("tk", "scaling", self.screen.dpi / 72.0)
        except tk.TclError:
            pass
        self.scale = max(0.75, min(3.0, self.screen.dpi / 96.0))
        self.fonts = Fonts(self.root, self.cfg["font_size"])
        self.ui_fonts = Fonts(self.root, 12)
        self.card_fonts = Fonts(self.root, 11)
        try:
            self.root.attributes("-transparentcolor", self.pal["bar_bg"])
        except tk.TclError:
            pass
        self.root.attributes("-alpha", self.cfg["opacity"])
        self.root.attributes("-topmost", self.cfg["topmost"])
        self._make_click_through(self.root)

        self.canvas = tk.Canvas(self.root, bg=self.pal["bar_bg"], highlightthickness=0, bd=0,
                                width=10, height=10)
        self.canvas.place(x=0, y=0, width=10, height=10)

        # 背景层: 只画胶囊底色, 单独控制不透明度(0 = 纯文字)
        self.bg = tk.Toplevel(self.root)
        self.bg.overrideredirect(True)
        self.bg.configure(bg=KEY_COLOR)
        self.bg.attributes("-topmost", self.cfg["topmost"])
        try:
            self.bg.attributes("-transparentcolor", KEY_COLOR)
            self.bg.attributes("-alpha", self.cfg["bg_opacity"])
        except tk.TclError:
            pass
        self._make_click_through(self.bg)
        self.bg_canvas = tk.Canvas(self.bg, bg=KEY_COLOR, highlightthickness=0, bd=0,
                                   width=10, height=10)
        self.bg_canvas.place(x=0, y=0, width=10, height=10)

        self.input = tk.Toplevel(self.root)
        self.input.overrideredirect(True)
        self.input.configure(bg=INPUT_BG)
        self.input.attributes("-topmost", self.cfg["topmost"])
        try:
            self.input.attributes("-alpha", 0.02)   # 先建立分层窗口
        except tk.TclError:
            pass
        # 压到 1/255: 肉眼不可见, 但仍参与鼠标命中 (alpha=0 会失去命中)
        set_window_alpha(self.input, 1)
        self.input_frame = tk.Frame(self.input, bg=INPUT_BG)
        self.input_frame.pack(fill="both", expand=True)

        for w in (self.input,):
            # 只绑 Toplevel: 子控件的 bindtags 天然包含 Toplevel, 避免 input 与 input_frame
            # 双绑定导致 press/release 各触发两次
            w.bind("<Button-1>", self._on_press)
            w.bind("<B1-Motion>", self._on_drag)
            w.bind("<ButtonRelease-1>", self._on_release)
            w.bind("<Button-3>", self._on_menu)
        self.input.bind("<Left>", lambda e: self._switch(-1))
        self.input.bind("<Right>", lambda e: self._switch(1))
        self.input.bind("<Up>", lambda e: self._switch(-1))
        self.input.bind("<Down>", lambda e: self._switch(1))
        self.input.bind("<Escape>", lambda e: self._hide_card())
        self.input.bind("<Key-1>", lambda e: self._card_view("stock"))
        self.input.bind("<Key-2>", lambda e: self._card_view("holdings"))
        self.input.bind("<Key-3>", lambda e: self._card_view("auction"))
        self.input.bind("<Key-t>", lambda e: self._ai_now())
        self.input.bind("<Key-T>", lambda e: self._ai_now())
        self.input.bind("<Control-Shift-S>", lambda e: self.open_settings())
        self.input.bind("<Control-m>", lambda e: self.open_manage())
        self.input.bind("<Control-h>", lambda e: self.open_holdings())
        self.input.bind("<Control-Shift-P>", lambda e: self.open_multi("algo_a"))
        self.input.bind("<Control-Shift-D>", lambda e: self.open_multi("dual1"))
        self.input.bind("<Control-Shift-A>", lambda e: self.open_alpha158())
        self.input.bind("<Control-Shift-M>", lambda e: self.open_multi())
        self.input.bind("<Control-c>", lambda e: self.copy_quotes())
        self.input.bind("<F5>", lambda e: self.reload_config())
        self.input.bind("<F1>", lambda e: self.open_help())
        self.input.bind("<Return>", lambda e: self.open_detail_hover())

        self._load_lists()
        self._load_auction_cache()     # 载入今日竞价存档(重启后评分卡立即可用)
        self._maybe_train_weights()    # 攒够样本自动训练评分权重(越用越准)
        self._card = sb_ui.InfoCard(self)
        self._render_bar(force=True)
        self._restack_bar()
        self._active_appearance = self.cfg.get("appearance", "")
        self._restart_worker()
        self._after_queue = self.root.after(100, self._poll_queue)
        self._after_mouse = self.root.after(100, self._poll_mouse)
        self._after_alpha = self.root.after(30000, self._alpha_schedule_tick)
        self.root.after(60, self._startup_pulse)

    # ---------- 基础 ----------
    def _make_click_through(self, win) -> None:
        try:
            GWL_EXSTYLE = -20
            WS_EX_TRANSPARENT = 0x00000020
            user32 = ctypes.windll.user32
            user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
            user32.SetWindowLongW.restype = ctypes.c_long
            user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.GetWindowLongW.restype = ctypes.c_long
            user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            user32.GetAncestor.restype = ctypes.c_void_p
            child = win.winfo_id()
            frame = user32.GetAncestor(child, 2) or 0   # GA_ROOT: 真正的顶层框架
            for hwnd in (child, frame):
                if not hwnd:
                    continue
                style = user32.GetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE)
                user32.SetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE,
                                      style | WS_EX_TRANSPARENT)
        except Exception:
            pass

    def _enforce_click_through(self):
        """重设文字层/背景层的鼠标穿透。

        Tk 的 wm attributes(-alpha / -topmost / -transparentcolor) 会重建窗口样式,
        把 WS_EX_TRANSPARENT 清掉; 一旦文字层或背景层压在交互层上方又不再穿透,
        点击就会被它们吞掉(多股列表点行没反应、右键菜单/拖动失效)。
        每次改完窗口属性或调整层级后都要重设。
        """
        self._make_click_through(self.root)
        self._make_click_through(self.bg)

    def _log(self, msg: str) -> None:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
        except OSError:
            pass

    def _load_lists(self) -> None:
        self.pick_codes = [D.normalize_code(c) for c in self.cfg.get("stocks", []) if c]
        if self.pick_index >= len(self.pick_codes):
            self.pick_index = 0
        self.index_code = D.normalize_code(str(self.cfg.get("index", "sh000001")), as_index=True)
        if self.cfg.get("appearance") == "multi":
            self._sync_multi_slots()

    def _current_pick_code(self) -> str:
        if self.cfg.get("appearance") == "multi":
            slots = getattr(self, "_multi_slots", None) or []
            focus = int(getattr(self, "_multi_focus", 0) or 0)
            if slots and 0 <= focus < len(slots):
                return slots[focus]
        if not self.pick_codes:
            return ""
        return self.pick_codes[self.pick_index % len(self.pick_codes)]

    def bar_rect(self):
        return self._x, self._y, max(1, self._w), max(1, self._h)

    # ---------- 渲染 ----------
    def _text_palette(self):
        """文字配色随背景明暗自适应, 任意透明度/壁纸下都保持可读。"""
        key = self._composite_key()
        try:
            lum = (0.299 * int(key[1:3], 16) + 0.587 * int(key[3:5], 16)
                   + 0.114 * int(key[5:7], 16))
        except Exception:
            lum = 0.0
        return palette("light" if lum >= 148 else "dark", bool(self.cfg.get("cn_colors", True)))

    def _color(self, pct, pal=None) -> str:
        pal = pal or self.pal
        if pct is None:
            return pal["flat"]
        if pct > 0:
            return pal["pos"]
        if pct < 0:
            return pal["neg"]
        return pal["flat"]

    def _flash_apply(self, color: str, until: float, pal=None) -> str:
        pal = pal or self.pal
        if until > time.time():
            # 浅色背景用压暗, 深色背景用提亮, 保证闪烁可见
            return darken(color, 0.30) if pal.get("name") == "light" else lighten(color, 0.42)
        return color

    def _flash_color(self, role: str, color: str, pal=None) -> str:
        return self._flash_apply(color, self._flash.get(role, 0), pal)

    def _pct_of(self, code: str) -> float | None:
        q = self.quotes.get(code)
        return D.today_pct(q)

    def _bar_parts(self):
        pal, F, S = self._text_palette(), self.fonts, self.scale
        mode = self.cfg["appearance"]
        pick = self.quotes.get(self._current_pick_code())
        idx = self.quotes.get(self.index_code)
        pnl = self._pnl_display_value()
        parts = []

        def add(text, font, color, gap=0, kind="text"):
            parts.append({"text": text, "font": font, "color": color,
                          "gap": gap * S, "kind": kind})

        pick_pct = D.today_pct(pick)
        pick_color = self._flash_color("pick", self._color(pick_pct, pal), pal)
        pick_text = D.fmt_pct(pick_pct)
        idx_pct = D.today_pct(idx)
        idx_color = self._flash_color("index", self._color(idx_pct, pal), pal)
        idx_text = D.fmt_pct(idx_pct)
        pnl_color = self._flash_color("pnl", self._color(pnl, pal), pal)
        if self.cfg.get("pnl_display", "money") == "pct":
            pnl_text = D.fmt_pct(pnl) if pnl is not None else "--"
        else:
            pnl_text = D.fmt_money_signed(pnl) if pnl is not None else "--"
        name = _short_name(pick.name, 4) if pick else ""

        if mode == "compact":
            add(pick_text, F.num(), pick_color, 0, "pick")
            if pnl is not None:
                add("", F.label(), pal["border"], 9, "seppnl")
                add(pnl_text, F.num(), pnl_color, 9, "pnl")
            if self.index_code:
                add("", F.label(), pal["border"], 9, "sep")
                add(_index_short(idx.name) if idx else "指数", F.label(), pal["muted"], 9, "idxname")
                add(idx_text, F.num(), idx_color, 4, "index")
            return parts, 11 * S, 0

        # 胶囊
        if self.cfg["show_name"] and name:
            add(name, F.name(), pal["text_dim"], 0, "name")
            add(pick_text, F.num(), pick_color, 6, "pick")
        else:
            add(pick_text, F.num(), pick_color, 0, "pick")
        if pnl is not None:
            add("", F.label(), pal["border"], 9, "seppnl")
            add("持仓", F.label(), pal["muted"], 9, "pnlname")
            add(pnl_text, F.num(), pnl_color, 4, "pnl")
        if self.index_code:
            add("", F.label(), pal["border"], 9, "sep")
            add(_index_short(idx.name) if idx else "指数", F.label(), pal["muted"], 9, "idxname")
            add(idx_text, F.num(), idx_color, 4, "index")
        return parts, 12 * S, 0

    # ---------- 多股同看（appearance == "multi"）----------
    def _multi_active(self) -> bool:
        return self.cfg.get("appearance") == "multi" and bool(self.pick_codes)

    def _multi_count(self, codes=None) -> int:
        codes = self.pick_codes if codes is None else codes
        try:
            n = int(self.cfg.get("multi_view_count", 5) or 5)
        except (TypeError, ValueError):
            n = 5
        return max(1, min(max(1, len(codes or [])), n))

    def _held_codes(self) -> list[str]:
        """当前仍有持仓(lots>0)的股票代码(按 config holdings 顺序)。"""
        holdings = self.cfg.get("holdings") or {}
        out = []
        for code, h in holdings.items():
            if not code or not isinstance(h, dict):
                continue
            try:
                pos, _ = D.position_of(h.get("trades") or [])
                if pos.lots > 0:
                    out.append(D.normalize_code(code))
            except Exception:
                continue
        return out

    def _multi_priority_codes(self) -> list[str]:
        """多股列表的填充顺序: 自选里的持仓股优先, 其余按自选顺序。"""
        codes = self.pick_codes or []
        held = set(self._held_codes())
        first = [c for c in codes if c in held]
        rest = [c for c in codes if c not in held]
        return first + rest

    def _sync_multi_slots(self, reset: bool = False):
        """校准多股列表的每一行: 去掉已不在自选的股, 不足 N 只时从自选补足。

        每行独立绑定一只自选股; 换股只换那一行, 其余行不动。
        reset=True(刚打开多股)时按"持仓股优先"重排; 否则保留现有行再从持仓/自选补足。
        """
        codes = self.pick_codes or []
        if not codes:
            self._multi_slots = []
            self._multi_focus = 0
            return
        n = self._multi_count(codes)
        slots = []
        if not reset:
            for c in (getattr(self, "_multi_slots", None) or []):
                if c in codes and c not in slots:
                    slots.append(c)
                if len(slots) >= n:
                    break
        for c in self._multi_priority_codes():
            if len(slots) >= n:
                break
            if c not in slots:
                slots.append(c)
        self._multi_slots = slots
        if not slots:
            self._multi_focus = 0
        else:
            try:
                f = int(getattr(self, "_multi_focus", 0) or 0)
            except (TypeError, ValueError):
                f = 0
            self._multi_focus = max(0, min(f, len(slots) - 1))
        self._sync_pick_from_multi()

    def _sync_pick_from_multi(self):
        """把当前焦点行的股票同步到 pick_index(单行模式的"当前股"字段)。"""
        slots = getattr(self, "_multi_slots", None) or []
        focus = int(getattr(self, "_multi_focus", 0) or 0)
        if slots and 0 <= focus < len(slots) and slots[focus] in self.pick_codes:
            self.pick_index = self.pick_codes.index(slots[focus])

    def _visible_pick_codes(self) -> list[str]:
        """多股样式显示的个股: 每一行各自绑定的自选股(不随滚动/选中重排)。"""
        if not self.pick_codes:
            self._multi_slots = []
            self._multi_focus = 0
            return []
        self._sync_multi_slots()
        return list(self._multi_slots)

    def _multi_cycle_slot(self, slot: int, delta: int) -> bool:
        """把第 slot 行换成自选里的下一只/上一只(跳过其它行正在显示的), 其余行不变。"""
        slots = getattr(self, "_multi_slots", None) or []
        codes = self.pick_codes or []
        if not slots or not codes or not (0 <= slot < len(slots)):
            return False
        cur = slots[slot]
        other = set(slots) - {cur}
        cand = None
        if cur in codes:
            base = codes.index(cur)
            total = len(codes)
            step_dir = 1 if delta >= 0 else -1
            for step in range(1, total + 1):
                c = codes[(base + step_dir * step) % total]
                if c not in other:
                    cand = c
                    break
        else:
            for c in codes:
                if c not in other:
                    cand = c
                    break
        if not cand or cand == cur:
            return False
        slots[slot] = cand
        self._multi_focus = slot
        self._sync_pick_from_multi()
        return True

    def _flash_until_stock(self, code: str) -> float:
        until = self._flash.get("pick:" + code, 0)
        if code == self._current_pick_code():
            until = max(until, self._flash.get("pick", 0))
        return until

    def _multi_rows(self):
        """构造多股列表行（未布局）: 个股行 + 持仓行 + 上证行, 两列对齐。"""
        pal, F, S = self._text_palette(), self.fonts, self.scale
        show_name = bool(self.cfg.get("show_name", True))
        rows = []
        for slot, code in enumerate(self._visible_pick_codes()):
            q = self.quotes.get(code)
            pct = D.today_pct(q)
            color = self._flash_apply(self._color(pct, pal), self._flash_until_stock(code), pal)
            label = _short_name(q.name, 4) if q else D.code_digits(code)
            if not show_name:
                label = ""
            selected = slot == int(getattr(self, "_multi_focus", 0) or 0)
            rows.append({"kind": "stock", "code": code, "slot": slot, "label": label,
                         "value": D.fmt_pct(pct),
                         "label_color": pal["text"] if selected else pal["text_dim"],
                         "value_color": color, "label_font": F.name(),
                         "value_font": F.num(),
                         "selected": selected})
        pnl = self._pnl_display_value()
        if pnl is not None:
            if rows:
                rows.append({"kind": "sep"})
            if self.cfg.get("pnl_display", "money") == "pct":
                ptext = D.fmt_pct(pnl)
            else:
                ptext = D.fmt_money_signed(pnl)
            rows.append({"kind": "pnl", "code": "", "label": "持仓" if show_name else "", "value": ptext,
                         "label_color": pal["muted"],
                         "value_color": self._flash_color("pnl", self._color(pnl, pal), pal),
                         "label_font": F.label(), "value_font": F.num()})
        if self.index_code:
            if rows and rows[-1]["kind"] != "sep":
                rows.append({"kind": "sep"})
            idx = self.quotes.get(self.index_code)
            idx_pct = D.today_pct(idx)
            rows.append({"kind": "index", "code": self.index_code,
                         "label": ((_index_short(idx.name) if idx else "指数") if show_name else ""),
                         "value": D.fmt_pct(idx_pct),
                         "label_color": pal["muted"],
                         "value_color": self._flash_color("index", self._color(idx_pct, pal), pal),
                         "label_font": F.label(), "value_font": F.num()})
        return rows

    def _multi_metrics(self, rows, S):
        """量多股列表尺寸: 两列对齐, 标签列取最宽, 数值列右对齐。"""
        line_h = 0
        for r in rows:
            if r["kind"] == "sep":
                continue
            line_h = max(line_h, r["label_font"].metrics("linespace"),
                         r["value_font"].metrics("linespace"))
        if not line_h:
            line_h = int(16 * S)
        label_w = value_w = 0
        for r in rows:
            if r["kind"] == "sep":
                continue
            label_w = max(label_w, r["label_font"].measure(r["label"]))
            value_w = max(value_w, r["value_font"].measure(r["value"]))
        pad_x = int(14 * S)
        pad_y = int(9 * S)
        row_h = line_h + int(7 * S)
        sep_h = int(10 * S)
        col_gap = int(16 * S)
        inner_w = max(label_w + col_gap + value_w, int(56 * S))
        total_w = pad_x * 2 + inner_w
        total_h = pad_y * 2
        for r in rows:
            total_h += sep_h if r["kind"] == "sep" else row_h
        return {"pad_x": pad_x, "pad_y": pad_y, "row_h": row_h, "sep_h": sep_h,
                "label_w": label_w, "value_w": value_w, "col_gap": col_gap,
                "inner_w": inner_w, "w": total_w, "h": total_h, "line_h": line_h}

    def _row_at(self, rel_y: float):
        """多股样式: 窗口内 y 坐标 → 命中行 {kind, code, y0, y1}; 分隔线/空白返回 None。"""
        if self.cfg.get("appearance") != "multi":
            return None
        for r in getattr(self, "_rows", []):
            if r["y0"] <= rel_y < r["y1"]:
                return r
        return None

    def _resolve_multi_hover(self, rel_y: float, pointer_moved: bool):
        """多股样式: 决定当前悬停行 (kind, code)。

        鼠标没动时保留已有悬停行: 键盘切股/点击后焦点可以停在别的行,
        不会在下一个 100ms 轮询里被鼠标位置抢回去; 鼠标一动立即恢复跟随鼠标。
        """
        key = getattr(self, "_hover_row_key", None)
        if not pointer_moved and key:
            for r in getattr(self, "_rows", []):
                if (r["kind"], r["code"]) == key:
                    return key
        row = self._row_at(rel_y)
        return (row["kind"], row["code"]) if row is not None else None

    def _set_hover_row(self, kind: str, code: str):
        """点击行后把悬停焦点固定到该行(卡片/快捷键据此切换)。"""
        self._hovering = True
        self._hover_zone = kind
        self._hover_code = code
        self._hover_row_key = (kind, code)

    def _hover_target_code(self) -> str:
        """AI 研判 / 详情卡 的目标股: 多股样式悬停个股行优先, 其余用当前选中股。"""
        if self.cfg.get("appearance") == "multi" and getattr(self, "_hover_row_key", None):
            kind, code = self._hover_row_key
            if kind == "stock" and code:
                return code
        return self._current_pick_code()

    def _render_multi(self, force: bool = False):
        S, pal = self.scale, self.pal
        rows = self._multi_rows()
        wx, wy, ww, wh = self.screen.work_area(self._x + self._w // 2, self._y + self._h // 2)
        max_h = max(int(90 * S), wh - int(24 * S))
        # 屏幕高度保护: 行数多到超过工作区高度时, 从末尾个股行开始裁
        m = self._multi_metrics(rows, S)
        while m["h"] > max_h and any(r["kind"] == "stock" for r in rows):
            for i in range(len(rows) - 1, -1, -1):
                if rows[i]["kind"] == "stock":
                    del rows[i]
                    break
            m = self._multi_metrics(rows, S)
        width, height = int(round(m["w"])), int(round(m["h"]))
        y = m["pad_y"]
        for r in rows:
            hh = m["sep_h"] if r["kind"] == "sep" else m["row_h"]
            r["y0"], r["y1"] = y, y + hh
            y += hh
        self._rows = [{"kind": r["kind"], "code": r["code"], "slot": r.get("slot"),
                       "y0": r["y0"], "y1": r["y1"]}
                      for r in rows if r["kind"] != "sep"]
        sig = ("multi", round(float(self.cfg.get("opacity", 1.0)), 2),
               round(float(self.cfg.get("bg_opacity", 1.0)), 2),
               self.cfg["theme"], self.cfg["font_size"], self.cfg["show_name"],
               bool(self.cfg.get("cn_colors", True)), self._hovering, self._pressed,
               self._error, self._hover_row_key, self._current_pick_code(),
               int(getattr(self, "_multi_focus", 0) or 0),
               tuple((r["kind"], r.get("label", ""), r.get("value", ""), r.get("value_color", ""),
                      r.get("selected"), r.get("label_color", "")) for r in rows))
        if not force and sig == getattr(self, "_bar_sig", None) and (width, height) == (self._w, self._h):
            return
        self._bar_sig = sig
        # 必须清空两层画布再画: 否则每次刷新/悬停/点击都在旧文字上叠一层 -> 糊成一坨
        self.canvas.delete("all")
        self.bg_canvas.delete("all")
        text_op = float(self.cfg.get("opacity", 1.0))
        restack = False
        bg_op = self._effective_bg_op()
        try:
            bg_a = max(0.0, min(1.0, bg_op))
            if bg_a != self._bg_alpha_on:
                self._bg_alpha_on = bg_a
                self.bg.attributes("-alpha", bg_a)
                restack = True
            tx_a = max(0.0, min(1.0, text_op))
            if tx_a != self._text_alpha_on:
                self._text_alpha_on = tx_a
                self.root.attributes("-alpha", tx_a)
                restack = True
        except tk.TclError:
            pass
        if self._apply_text_key():
            restack = True
        self._enforce_click_through()    # -alpha 也会清掉穿透样式
        restack = self._resize_bar(width, height) or restack
        radius = min(11 * S, width / 2, height / 2)
        hovered = None
        if self._hover_row_key:
            for r in rows:
                if r["kind"] != "sep" and (r["kind"], r["code"]) == self._hover_row_key:
                    hovered = r
                    break
        if bg_op > 0.001:
            fill = pal["press"] if self._pressed else pal["bar_bg"]
            if self._error:
                border = pal["warn"]
            elif self._hovering:
                border = mix(pal["bar_border"], pal["accent"], 0.35)
            else:
                border = pal["bar_border"]
            draw_round_rect(self.bg_canvas, 0.5, 0.5, width - 0.5, height - 0.5,
                            radius, fill, border, 1)
        c = self.canvas
        lx = m["pad_x"]
        rx = width - m["pad_x"] - 1
        for r in rows:
            if r["kind"] == "sep":
                sy = (r["y0"] + r["y1"]) / 2
                c.create_line(m["pad_x"] * 0.5, sy, width - m["pad_x"] * 0.5, sy,
                              fill=pal["border"])
                continue
            if hovered is not None and r is hovered:
                # 悬停行高亮(画在文字层, 纯文字模式也可见)
                draw_round_rect(c, 4 * S, r["y0"] - 1 * S, width - 4 * S, r["y1"] + 1 * S,
                                max(4 * S, radius - 5 * S),
                                mix(pal["bar_bg"], pal["accent"], 0.24), "", 1)
            cy = (r["y0"] + r["y1"]) / 2 - 0.5
            if r["label"]:
                c.create_text(lx, cy, text=r["label"], anchor="w",
                              fill=r["label_color"], font=r["label_font"])
            c.create_text(rx, cy, text=r["value"], anchor="e",
                          fill=r["value_color"], font=r["value_font"])
        if restack:
            self._restack_bar()

    def _effective_bg_op(self) -> float:
        """实际生效的背景不透明度: 嵌入任务栏时不画胶囊底色。"""
        if self.cfg.get("dock_taskbar"):
            return 0.0
        return max(0.0, min(1.0, float(self.cfg.get("bg_opacity", 1.0))))

    # ---------- 文字层色键: 与背后合成色一致, 抗锯齿无彩边 ----------
    def _wall_color(self):
        """采样行情条四周一圈的壁纸颜色(避开自身与详情卡), 带缓存。"""
        now = time.time()
        if self._wall_cache and now - self._wall_cache[0] < 20:
            return self._wall_cache[1]
        if self._card is not None and self._card.visible:
            # 详情卡可能盖住采样区, 沿用旧值
            return self._wall_cache[1] if self._wall_cache else None
        x, y, w, h = self._x, self._y, max(1, self._w), max(1, self._h)
        s, t = 6, 4   # 离窗口 6px, 采样条厚 4px
        regions = ((x, y - s - t, w, t), (x, y + h + s, w, t),
                   (x - s - t, y, t, h), (x + w + s, y, t, h))
        rs = gs = bs = n = 0
        for rx, ry, rw, rh in regions:
            # 裁剪到虚拟屏幕内: 屏幕外会采到黑边, 把合成色算偏
            x0 = max(int(rx), self.screen.vx)
            y0 = max(int(ry), self.screen.vy)
            x1 = min(int(rx + rw), self.screen.vx + self.screen.vw)
            y1 = min(int(ry + rh), self.screen.vy + self.screen.vh)
            if x1 - x0 < 2 or y1 - y0 < 2:
                continue
            color = sample_screen_rect(x0, y0, x1 - x0, y1 - y0)
            if color:
                rs += color[0]
                gs += color[1]
                bs += color[2]
                n += 1
        if not n:
            return self._wall_cache[1] if self._wall_cache else None
        wall = "#%02X%02X%02X" % (rs // n, gs // n, bs // n)
        self._wall_cache = (now, wall)
        return wall

    def _composite_key(self):
        """文字背后的合成色: 胶囊底色按透明度混入壁纸。"""
        bg_op = self._effective_bg_op()
        if bg_op >= 0.995:
            return self.pal["bar_bg"]
        wall = self._wall_color()
        if wall is None:
            return self.pal["bar_bg"]
        return mix(self.pal["bar_bg"], wall, max(0.0, 1.0 - bg_op))

    def _apply_text_key(self) -> bool:
        key = self._composite_key()
        if key == self._text_key:
            return False
        self._text_key = key
        try:
            self.root.configure(bg=key)
            self.canvas.configure(bg=key)
            self.root.attributes("-transparentcolor", key)
        except tk.TclError:
            pass
        self._enforce_click_through()    # -transparentcolor 会清掉穿透样式
        return True

    def _restack_bar(self):
        """维持层级: 胶囊层 -> 文字层 -> 交互层 -> 卡片/菜单/对话框。

        设置窗口属性(Tk 内部会重新布置窗口)会打乱 z 序,
        交互层被压到下面会导致鼠标点击被背景层吞掉。
        """
        try:
            if self.cfg.get("topmost", True):
                force_topmost(self.bg)
                force_topmost(self.root)
                force_topmost(self.input)
            else:
                # 必须清掉顶层框架的 WS_EX_TOPMOST(Tk 的 -topmost 管不到),
                # 否则"窗口置顶"开关关不掉
                set_topmost(self.bg, False)
                set_topmost(self.root, False)
                set_topmost(self.input, False)
                insert_below(self.bg, self.root)
                insert_below(self.root, self.input)
            if self._card is not None and getattr(self._card, "visible", False):
                force_topmost(self._card.win)
            if self._menu is not None:
                force_topmost(self._menu)
            # 对话框按"最近激活顺序"压栈: 最后点过的窗口最后压, 才会待在最上面。
            # 以前按字典(打开)顺序, 每次点行情条都会把后打开的窗口重新压到用户正在用的窗口上。
            for dlg in self._dialog_order():
                win = getattr(dlg, "win", None)
                if win is not None and getattr(dlg, "_dialog_topmost", True):
                    force_topmost(win)
            self._enforce_click_through()
        except tk.TclError:
            pass

    # ---- 对话框激活顺序(决定多个窗口重叠时谁在上面) ----
    def _dialog_order(self):
        alive = []
        for dlg in getattr(self, "_dialog_z", []):
            win = getattr(dlg, "win", None)
            if win is not None and win.winfo_exists():
                alive.append(dlg)
        self._dialog_z = alive
        return alive

    def _dialog_touch(self, dlg):
        z = [d for d in getattr(self, "_dialog_z", []) if d is not dlg]
        z.append(dlg)
        self._dialog_z = z

    def _dialog_forget(self, dlg):
        self._dialog_z = [d for d in getattr(self, "_dialog_z", []) if d is not dlg]

    def _render_bar(self, force: bool = False):
        if not self.root.winfo_exists():
            return
        if self._multi_active():
            self._render_multi(force)
            return
        parts, pad, _ = self._bar_parts()
        line_h = max(p["font"].metrics("linespace") for p in parts) if parts else 16
        if self.cfg["appearance"] == "pill":
            h = int(line_h + 13 * self.scale)
        else:
            h = int(line_h + 10 * self.scale)
        radius = h / 2
        width = pad * 2
        for p in parts:
            width += p["gap"] + (1 if p["kind"] in ("sep", "seppnl") else p["font"].measure(p["text"]))
        width = max(int(round(width)), int(40 * self.scale))
        sig = (self.cfg["appearance"], self.cfg["show_name"], self.cfg["theme"],
               self.cfg["font_size"], round(self.cfg["opacity"], 2),
               round(float(self.cfg.get("bg_opacity", 1.0)), 2),
               bool(self.cfg.get("dock_taskbar")),
               self._hovering, self._pressed, self._error,
               tuple((p["text"], p["color"], round(p["gap"], 1)) for p in parts))
        if not force and sig == getattr(self, "_bar_sig", None) and (width, h) == (self._w, self._h):
            return
        self._bar_sig = sig
        pal = self.pal
        self.canvas.delete("all")
        self.bg_canvas.delete("all")
        # 嵌入任务栏时不画胶囊底色: 文字直接落在任务栏上, 像天气组件一样"长"在任务栏里
        bg_op = self._effective_bg_op()
        text_op = float(self.cfg.get("opacity", 1.0))
        restack = False
        try:
            # 背景层 / 文字层各自独立透明度, 不再共用一个窗口 alpha
            # (属性只在变化时设置: Tk 改窗口属性会打乱 z 序)
            bg_a = max(0.0, min(1.0, bg_op))
            if bg_a != self._bg_alpha_on:
                self._bg_alpha_on = bg_a
                self.bg.attributes("-alpha", bg_a)
                restack = True
            tx_a = max(0.0, min(1.0, text_op))
            if tx_a != self._text_alpha_on:
                self._text_alpha_on = tx_a
                self.root.attributes("-alpha", tx_a)
                restack = True
        except tk.TclError:
            pass
        if self._apply_text_key():
            restack = True
        self._enforce_click_through()    # -alpha 也会清掉穿透样式
        # 属性变化落定后再改几何: Tk 的 geometry() 是异步的,
        # 属性触发的窗口刷新会把未落地的移动请求冲掉
        restack = self._resize_bar(width, h) or restack
        if bg_op > 0.001:
            fill = pal["press"] if self._pressed else pal["bar_bg"]
            if self._error:
                border = pal["warn"]
            elif self._hovering:
                border = mix(pal["bar_border"], pal["accent"], 0.35)
            else:
                border = pal["bar_border"]
            draw_round_rect(self.bg_canvas, 0.5, 0.5, width - 0.5, h - 0.5,
                            radius, fill, border, 1)
        # 文字始终画在 root 层, 由 root 的 -alpha 控制文字不透明度
        c = self.canvas
        x = pad
        cy = h / 2
        self._index_zone_left = None
        self._zone_pnl_left = None
        for p in parts:
            x += p["gap"]
            color = p["color"]
            if p["kind"] in ("sep", "seppnl"):
                if p["kind"] == "seppnl" and self._zone_pnl_left is None:
                    self._zone_pnl_left = x     # 持仓分隔线 = 持仓段左界(无持仓时不存在)
                c.create_line(x, h * 0.3, x, h * 0.7, fill=color)
                x += 1
            else:
                if p["kind"] in ("idxname", "index") and self._index_zone_left is None:
                    self._index_zone_left = x - 4 * self.scale
                c.create_text(x, cy - 0.5, text=p["text"], anchor="w", fill=color,
                              font=p["font"])
                x += p["font"].measure(p["text"])
        if self._index_zone_left is None:
            self._index_zone_left = width
        if restack:
            self._restack_bar()

    def _resize_bar(self, w: int, h: int) -> bool:
        w, h = max(1, int(w)), max(1, int(h))
        if (w, h) == (self._w, self._h):
            return False
        first = self._first_place
        if self._first_place:
            pos = self.cfg.get("window_pos")
            if isinstance(pos, dict):
                x, y = int(pos["x"]), int(pos["y"])
            else:
                wx, wy, ww, wh = self.screen.work_area(self.screen.vx + 100, self.screen.vy + 100)
                x = wx + ww - w - int(18 * self.scale)
                y = wy + wh - h - int(10 * self.scale)
            self._first_place = False
        else:
            x, y = self._x, self._y
        if self.cfg.get("dock_taskbar"):
            # 嵌入任务栏:
            #  首次启动 -> 优先用记忆的位置(dock_pos), 没有记忆才扫空位做障碍物判断;
            #  之后尺寸变化 -> 只跟随、不搬家(避免弹窗被当障碍物/冲掉拖好的位置)
            if first:
                dp = self.cfg.get("dock_pos")
                if isinstance(dp, dict):
                    x, y = self._dock_pos(w, h, rescan=False,
                                          x_hint=int(dp["x"]))   # 恢复记忆的位置
                else:
                    x, y = self._dock_pos(w, h, rescan=True)    # 无记忆: 扫一次空位
            else:
                x, y = self._dock_pos(w, h, rescan=False)
        x, y = self.screen.clamp(x, y, w, h)
        self._x, self._y = x, y
        self._w, self._h = w, h
        self._wall_cache = None
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.canvas.place(x=0, y=0, width=w, height=h)
        self.bg.geometry(f"{w}x{h}+{x}+{y}")
        self.bg_canvas.place(x=0, y=0, width=w, height=h)
        self.input.geometry(f"{w}x{h}+{x}+{y}")
        self.root.update_idletasks()   # 先落地, 避免被后续层级维护冲掉
        return True

    def _set_pos(self, x: int, y: int):
        x, y = self.screen.clamp(x, y, self._w, self._h)
        self._x, self._y = x, y
        self.root.geometry(f"+{x}+{y}")
        self.bg.geometry(f"+{x}+{y}")
        self.input.geometry(f"+{x}+{y}")
        # Tk 的 geometry() 异步生效: 若随后有 SetWindowPos(层级维护)会把移动冲掉,
        # 这里立刻落位
        self.root.update_idletasks()
        self._wall_cache = None   # 位置变了, 重新采样壁纸

    def _startup_pulse(self):
        if not self.root.winfo_exists():
            return
        self._flash["pick"] = time.time() + 1.2
        self._render_bar(force=True)
        self.root.after(1300, lambda: self._render_bar(force=True))

    # ---------- 交互 ----------
    def _on_press(self, event):
        self._hide_card()
        self._pressed = True
        self._render_bar(force=True)
        self._drag = (event.x_root, event.y_root, self._x, self._y)
        self._drag_moved = False
        try:
            self.input.focus_force()
        except tk.TclError:
            pass
        focus_window(self.input)   # OS 层焦点, 保证快捷键可用

    def _drag_threshold(self) -> float:
        """按下→松开的累计位移超过该值才算拖动, 否则按点击处理(防止手抖误判)。"""
        return 6.0 * max(1.0, self.scale)

    def _on_drag(self, event):
        if not self._drag:
            return
        dx = event.x_root - self._drag[0]
        dy = event.y_root - self._drag[1]
        if not self._drag_moved and abs(dx) + abs(dy) < self._drag_threshold():
            return                      # 未超阈值: 不搬窗口, 保留为点击
        self._drag_moved = True
        if self.cfg.get("dock_taskbar"):
            # 嵌入模式: 只在任务栏条带内左右滑动
            bx, by, bw, bh = self.screen.taskbar_band(event.x_root, event.y_root)
            nx = max(bx, min(self._drag[2] + dx, bx + bw - self._w))
            self._set_pos(nx, by + max(0, (bh - self._h) // 2))
            return
        self._set_pos(self._drag[2] + dx, self._drag[3] + dy)

    def _on_release(self, event):
        if not self._drag:
            return
        dx = event.x_root - self._drag[0]
        dy = event.y_root - self._drag[1]
        self._drag = None
        moved = self._drag_moved or (abs(dx) + abs(dy) >= self._drag_threshold())
        self._drag_moved = False
        was_pressed = self._pressed
        self._pressed = False
        self._render_bar(force=was_pressed)
        if moved:
            self.cfg["window_pos"] = {"x": self._x, "y": self._y}
            if self.cfg.get("dock_taskbar"):
                self.cfg["dock_pos"] = {"x": self._x, "y": self._y}   # 记忆嵌入位置
            self.save_config()
            self._restack_bar()
        elif True:
            if self.cfg.get("appearance") == "multi":
                # 多股样式: 个股行=把这一行换成自选里的下一只(其它行不变) | 持仓行=切换 涨幅/金额 | 上证行=无
                row = self._row_at(event.y_root - self._y)
                if row is None:
                    self._hide_card()
                    return
                if row["kind"] == "stock":
                    slot = row.get("slot")
                    if not isinstance(slot, int) or not (0 <= slot < len(self._multi_slots)):
                        slot = (self._multi_slots.index(row["code"])
                                if row["code"] in self._multi_slots else self._multi_focus)
                    self._multi_focus = slot
                    changed = self._multi_cycle_slot(slot, 1)
                    new_code = self._multi_slots[slot] if self._multi_slots else row["code"]
                    if changed:
                        self._flash["pick"] = time.time() + 0.28
                    self._hide_card()
                    self._set_hover_row("stock", new_code)
                    self._render_bar(force=True)
                    self._show_card()          # 换成新股票后立即显示它的卡片
                    if changed:
                        self.root.after(320, self._safe_render)
                elif row["kind"] == "pnl":
                    self._hide_card()
                    self._set_hover_row("pnl", "")
                    self._toggle_pnl_display()
                    self._show_card()
                else:
                    self._hide_card()
                return
            # 分区点击: 个股段=切换股票 | 持仓段=切换 涨幅/金额 | 指数段=无
            rel = event.x_root - self._x
            idx_left = self._index_zone_left or self._w
            pnl_left = self._zone_pnl_left
            if pnl_left is not None and pnl_left <= rel < idx_left:
                self._toggle_pnl_display()
            elif rel < (pnl_left or idx_left):
                self._switch(1)

    def _on_menu(self, event):
        self._hide_card()
        if self.cfg.get("appearance") == "multi":
            # 右键某行先把当前焦点切到这一行(不换股), 菜单/AI 研判就以该股为目标
            row = self._row_at(event.y_root - self._y)
            if row is not None and row["kind"] == "stock":
                slot = row.get("slot")
                if isinstance(slot, int) and 0 <= slot < len(self._multi_slots):
                    self._multi_focus = slot
                    self._sync_pick_from_multi()
                    self._set_hover_row("stock", row["code"])
                    self._render_bar(force=True)
            elif row is not None and row["kind"] == "pnl":
                self._set_hover_row("pnl", "")
        self._show_menu(event.x_root, event.y_root)

    def _switch(self, delta: int):
        if not self.pick_codes:
            return
        if self.cfg.get("appearance") == "multi":
            # 多股样式: 快捷键只把"焦点行"这一只换成自选里的上一只/下一只, 其它行不变
            slots = self._visible_pick_codes()
            if not slots:
                return
            slot = int(getattr(self, "_multi_focus", 0) or 0)
            if not (0 <= slot < len(slots)):
                slot = 0
            # 鼠标正悬停在某个个股行时, 方向键换的就是这一行(和 T/1/2/3 的悬停目标一致)
            if self._hovering and self._hover_zone == "stock":
                hk = getattr(self, "_hover_row_key", None)
                if hk and hk[0] == "stock" and hk[1] in slots:
                    slot = slots.index(hk[1])
            old_code = slots[slot]
            old_hover = getattr(self, "_hover_row_key", None)
            if not self._multi_cycle_slot(slot, delta):
                return
            new_code = self._multi_slots[slot]
            self._flash["pick"] = time.time() + 0.28
            if self._hovering and self._hover_zone == "stock":
                # 悬停的就是被换掉的那行: 卡片跟着换成的新股票(鼠标没动时轮询不会抢回)
                if old_hover == ("stock", old_code):
                    self._set_hover_row("stock", new_code)
                elif old_hover and old_hover[0] == "stock":
                    self._set_hover_row("stock", old_hover[1])
                self._hide_card()
                self._render_bar(force=True)
                self._show_card()
            else:
                self._hide_card()
                self._render_bar(force=True)
            self.root.after(320, lambda: self._render_bar(force=True))
            return
        self.pick_index = (self.pick_index + delta) % len(self.pick_codes)
        self._hide_card()
        self._flash["pick"] = time.time() + 0.28
        self._render_bar(force=True)
        self.root.after(320, lambda: self._render_bar(force=True))

    def _ai_now(self):
        """快捷键 T: 竞价评分卡 + 立即 AI 研判(需悬浮行情条上)。"""
        if not self._hovering:
            return
        code = self._hover_target_code()
        if not code:
            return
        self._card.code = code
        self._card.show_auction(code)
        self._card._ask_ai()

    def _card_view(self, kind: str):
        """快捷键 1/2/3: 切换详情卡视图(个股 / 持仓总览 / 竞价评分)。
        仅在鼠标悬浮行情条上时生效; 鼠标移开卡片照常消失。"""
        if not self._hovering:
            return
        code = self._hover_target_code()
        if not code:
            return
        self._card.code = code
        if kind == "auction":
            self._card.show_auction(code)
            self._maybe_auto_ai()        # 9:25 后打开评分卡会自动研判(每天一次)
        elif kind == "holdings":
            self._card.show_holdings()
        else:
            self._card.show(code)

    def _maybe_auto_ai(self):
        """9:25 撮合后对"当前显示的那只"自动跑一次 AI 研判(每天只调一次)。"""
        if not self.cfg.get("llm_enabled"):
            return                        # 由「自动研判」开关统一控制
        if getattr(self, "_ai_auto_date", "") == time.strftime("%Y-%m-%d"):
            return                        # 今天已经自动跑过
        t = time.localtime()
        if t.tm_hour * 60 + t.tm_min < 9 * 60 + 25:
            return                        # 还在竞价中, 等 9:25 撮合后
        self._ai_auto_date = time.strftime("%Y-%m-%d")
        code = self._current_pick_code()
        if not code:
            return
        self._card.code = code
        self._card._ask_ai()

    def _toggle_pnl_display(self):
        """点击持仓段: 切换 涨幅 / 金额 显示。"""
        cur = self.cfg.get("pnl_display", "money")
        self.cfg["pnl_display"] = "pct" if cur != "pct" else "money"
        self._flash["pnl"] = time.time() + 0.28
        self._render_bar(force=True)
        self.save_config()

    def _select_pick(self, code: str):
        if code not in self.pick_codes:
            return
        if self.cfg.get("appearance") == "multi":
            slots = self._visible_pick_codes()
            if not slots:
                return
            slot = int(getattr(self, "_multi_focus", 0) or 0)
            if not (0 <= slot < len(slots)):
                slot = 0
            if code in slots:
                slot = slots.index(code)        # 已在列表里: 只切焦点, 不动任何行
            else:
                self._multi_slots[slot] = code  # 不在列表里: 换掉焦点行, 其它行不变
            self._multi_focus = slot
            self._sync_pick_from_multi()
            self._flash["pick"] = time.time() + 0.28
            self._hide_card()
            if self._hovering:
                self._set_hover_row("stock", code)
            self._render_bar(force=True)
            if self._hovering:
                self._show_card()
            self.root.after(320, self._safe_render)
            return
        self.pick_index = self.pick_codes.index(code)
        self._flash["pick"] = time.time() + 0.28
        self._hide_card()
        self._render_bar(force=True)
        self.root.after(320, self._safe_render)

    # ---------- 悬停 ----------
    def _poll_mouse(self):
        try:
            if not self.root.winfo_exists():
                return
            px, py = self.root.winfo_pointerxy()
            pointer_moved = (px, py) != getattr(self, "_last_pointer", None)
            self._last_pointer = (px, py)
            x, y, w, h = self.bar_rect()
            on_bar = x <= px <= x + w and y <= py <= y + h
            # 鼠标在卡片上也算"未离开"(否则无法点击卡片里的按钮),
            # 但分区切换只在行情条上生效: 鼠标在卡片上左右移动不应切换卡片内容
            on_card = False
            if not on_bar and self._card and self._card.visible:
                try:
                    cx, cy = self._card.win.winfo_rootx(), self._card.win.winfo_rooty()
                    if cx <= px <= cx + self._card.w and cy <= py <= cy + self._card.h:
                        on_card = True
                except tk.TclError:
                    pass
            if on_bar:
                rowkey = None
                if self.cfg.get("appearance") == "multi":
                    resolved = self._resolve_multi_hover(py - y, pointer_moved)
                    if resolved is None:
                        # 分隔线/内边距: 仍在条上, 但不改变当前焦点
                        zone = self._hover_zone
                        code = self._hover_code
                    else:
                        zone, code = resolved
                        rowkey = resolved
                else:
                    rel = px - x
                    if rel >= (self._index_zone_left or w):
                        zone = "index"
                    elif self._zone_pnl_left is not None and rel >= self._zone_pnl_left:
                        zone = "pnl"
                    else:
                        zone = "pick"
                    code = (self._current_pick_code() if zone == "pick"
                            else self.index_code if zone == "index" else "")
                if not self._hovering:
                    self._hovering = True
                    self._hover_zone = zone
                    self._hover_code = code
                    if rowkey is not None:
                        self._hover_row_key = rowkey
                    self._render_bar(force=True)
                    self._schedule_card()
                elif (zone != self._hover_zone or code != getattr(self, "_hover_code", "")
                      or (rowkey is not None and rowkey != self._hover_row_key)):
                    self._hover_zone = zone
                    self._hover_code = code
                    if rowkey is not None:
                        self._hover_row_key = rowkey
                    if self.cfg.get("appearance") == "multi":
                        self._render_bar(force=True)
                    if self._card and self._card.visible:
                        self._show_card()
            elif on_card:
                # 仅维持悬停状态(卡片不消失), 保持当前分区与卡片内容不变
                if not self._hovering:
                    self._hovering = True
                    self._render_bar(force=True)
            else:
                if self._hovering:
                    self._hovering = False
                    self._hover_row_key = None
                    self._hover_code = ""
                    self._cancel_hover()
                    self._render_bar(force=True)
                if self._card and self._card.visible:
                    self._card.hide()
            self._after_mouse = self.root.after(100, self._poll_mouse)
        except tk.TclError:
            pass

    def _schedule_card(self):
        if self._hover_after:
            try:
                self.root.after_cancel(self._hover_after)
            except tk.TclError:
                pass
        self._hover_after = self.root.after(260, self._show_card)

    def _cancel_hover(self):
        if self._hover_after:
            try:
                self.root.after_cancel(self._hover_after)
            except tk.TclError:
                pass
            self._hover_after = None

    def _show_card(self):
        self._hover_after = None
        if not self._hovering or self._menu:
            return
        if self._hover_zone == "pnl":
            self._card.show_holdings()      # 持仓段: 真实持仓总览
            return
        if self.cfg.get("appearance") == "multi" and self._hover_zone == "stock":
            code = getattr(self, "_hover_code", "") or self._current_pick_code()
        else:
            code = self.index_code if self._hover_zone == "index" else self._current_pick_code()
        if not code or code not in self.quotes:
            return
        self._card.show(code)

    def _hide_card(self):
        if self._card:
            self._card.hide()

    # ---------- 数据 ----------
    def _restart_worker(self, force: bool = False):
        codes = [c for c in self.pick_codes if c]
        for c in (self.cfg.get("holdings") or {}):
            if c and c not in codes:
                codes.append(c)   # 持仓但不在自选的也要拉行情
        paper = getattr(self, "multi", None)
        if paper is not None:
            for c in paper.watch_codes():
                if c and c not in codes:
                    codes.append(c)   # 多算法三会话池/持仓统一订阅
        if self.index_code and self.index_code not in codes:
            codes.append(self.index_code)
        interval = max(0.5, float(self.cfg["interval_seconds"]))
        spec = (tuple(codes), self.index_code, interval)
        if (not force and spec == getattr(self, "_worker_spec", None)
                and self._worker and self._worker.is_alive()):
            return
        self._worker_spec = spec
        self._gen += 1
        gen = self._gen
        old_stop = getattr(self, "_stop", None)
        if old_stop is not None:
            old_stop.set()
        self._stop = threading.Event()
        stop = self._stop
        self._worker = threading.Thread(target=self._worker_loop,
                                        args=(gen, codes, self.index_code, interval, stop),
                                        daemon=True)
        self._worker.start()

    def _fetch_allowed(self) -> bool:
        """请求时段检查: 'trading'=交易日 9:00–16:00 才请求; 'all'=全天请求。

        非请求时段不打接口(省请求/省电), 但界面保持上次数据不动。
        """
        if (self.cfg or {}).get("fetch_mode", "trading") != "trading":
            return True
        t = time.localtime()
        if t.tm_wday >= 5:                 # 周末不交易, 不请求
            return False
        mins = t.tm_hour * 60 + t.tm_min
        return 9 * 60 <= mins < 16 * 60

    def _worker_loop(self, gen: int, codes: list[str], index_code: str,
                     interval: float, stop: threading.Event):
        failures = 0
        first = True                # 启动时无条件拉一次(不受请求时段限制), 先有数据
        while not stop.is_set():
            started = time.time()
            if not first and not self._fetch_allowed():
                stop.wait(20.0)            # 非请求时段: 只等待, 不打接口
                continue
            first = False
            try:
                quotes = D.fetch_quotes(codes, index_codes=[index_code], timeout=6.0)
                if quotes:
                    self._q.put(("data", gen, quotes))
                    failures = 0
                else:
                    failures += 1
                    self._q.put(("error", gen, "empty"))
            except Exception as exc:
                failures += 1
                self._q.put(("error", gen, str(exc)))
            wait = interval if failures == 0 else min(30.0, interval * (2 ** min(failures, 4)))
            elapsed = time.time() - started
            stop.wait(max(0.1, wait - elapsed))

    def _poll_queue(self):
        if not self.root.winfo_exists():
            return
        # 看门狗: 取数线程挂死(DNS/网络抖动)超过 20 秒没有消息就自动重启。
        # 非请求时段(交易时段设置)线程故意静默等待, 不算挂死 —— 刷新看门狗计时即可。
        if self._worker is not None and time.time() - self._last_msg_at > 20.0:
            self._last_msg_at = time.time()
            if self._fetch_allowed():
                self._log("行情线程超时无响应, 自动重启")
                self._restart_worker(force=True)
        try:
            while True:
                kind, *payload = self._q.get_nowait()
                self._last_msg_at = time.time()
                try:
                    if kind == "data":
                        gen, quotes = payload
                        if gen == self._gen:
                            self._on_data(quotes)
                    elif kind == "error":
                        gen = payload[0]
                        if gen == self._gen:
                            self._set_error(True)
                    elif kind == "minutes":
                        code, series = payload
                        self._on_minutes(code, series)
                    elif kind == "update_check":
                        self._on_update_check(payload[0])
                    elif kind == "alpha158_job":
                        self._apply_alpha_job_state(payload[0])
                    elif kind == "update_stage":
                        self._update_stage = payload[0]
                        dlg = self._dialogs.get("settings")
                        if dlg is not None and hasattr(dlg, "refresh_update_status"):
                            dlg.refresh_update_status()
                    elif kind == "update_done":
                        self._log("更新已交接给新版进程, 退出")
                        self.root.after(200, self.quit)
                except Exception as exc:
                    # 单条消息处理失败(如某次渲染异常)不能拖垮整个轮询链
                    self._log("处理 %s 消息异常: %r" % (kind, exc))
        except queue.Empty:
            pass
        except Exception as exc:
            self._log("轮询异常: %r" % exc)
        self._tick += 1
        # 嵌入任务栏时任务栏会把自己抬到最上层, 需要更频繁地压回去
        every = 3 if self.cfg.get("dock_taskbar") else 20
        if self._tick % every == 0:
            self._keep_on_top()
        try:
            self._after_queue = self.root.after(100, self._poll_queue)
        except tk.TclError:
            pass

    def _on_data(self, quotes: dict):
        self.quotes.update(quotes)
        try:
            if self.multi is not None:
                self.multi.on_quotes(quotes)
        except Exception as exc:
            self._log("多算法模拟盘处理行情异常: %r" % (exc,))
        self._collect_auction(quotes)
        self._save_auction_data()        # 9:25 后静默存盘(每天一次)
        self._backfill_labels()          # 收盘后补当日涨跌标签(训练用)
        self._maybe_auto_ai()            # 9:25 撮合后自动 AI 研判(每天一次)
        if self._error:
            self._error = False
        now = time.time()
        for role, code in (("pick", self._current_pick_code()), ("index", self.index_code)):
            new = quotes.get(code)
            if new is None:
                continue
            old = self._last_vals.get(role)
            if old is not None and abs(old - new.pct) > 1e-9:
                self._flash[role] = now + 0.22
            self._last_vals[role] = new.pct
        if self.cfg.get("appearance") == "multi":
            for code in self._visible_pick_codes():
                if code == self._current_pick_code():
                    continue
                new = quotes.get(code)
                if new is None:
                    continue
                role = "pick:" + code
                old = self._last_vals.get(role)
                if old is not None and abs(old - new.pct) > 1e-9:
                    self._flash[role] = now + 0.22
                self._last_vals[role] = new.pct
        pnl = self._pnl_display_value()
        if pnl is not None and self._last_vals.get("pnl") is not None:
            if abs(self._last_vals["pnl"] - pnl) > 1e-9:
                self._flash["pnl"] = now + 0.22
        self._last_vals["pnl"] = pnl
        self._render_bar(force=True)
        if self._card and self._card.visible:
            self._card.refresh()
        if any(v > now for v in self._flash.values()):
            self.root.after(240, self._safe_render)

    def _safe_render(self):
        """延迟渲染的安全包装: 窗口销毁后残留的 after 回调不再报错。"""
        try:
            self._render_bar(force=True)
        except tk.TclError:
            pass

    def _tk_callback_error(self, exc, val, tb):
        """Tk 回调异常统一进日志(打包成窗口程序时写 stderr 可能引发二次崩溃)。"""
        try:
            self._log("界面回调异常: %s: %s" % (getattr(exc, "__name__", exc), val))
        except Exception:
            pass

    def _set_error(self, error: bool):
        if self._error != error:
            self._error = error
            self._render_bar(force=True)
            if self._card and self._card.visible:
                self._card.refresh()

    def _total_pnl_pct(self):
        """持仓段"涨幅"显示: 与金额口径一致 —— 涨幅 = 今日盈亏 / 基数。

        基数用 day_base_of(老仓按昨收、今日买入按买价), 否则"今日买入有亏损"时
        金额对、涨幅却对不上(此前涨幅全按昨收算)。
        """
        total_pnl = 0.0
        total_base = 0.0
        holdings = self.cfg.get("holdings", {})
        codes = [c for c in self.pick_codes if c]
        for c in holdings:
            if c and c not in codes:
                codes.append(c)
        for code in codes:
            h = holdings.get(code)
            q = self.quotes.get(code)
            if not h or not q or not D.quote_is_today(q):
                continue                 # 行情非当日(9 点前): 不计, 与今日盈亏口径一致
            pos, _ = D.position_of(h.get("trades"))
            if pos.lots <= 0 and not D.sold_today(h.get("trades")):
                continue
            total_pnl += D.day_pnl_of(h.get("trades"), q.price, q.prev_close,
                                      quote_time=q.time)
            total_base += D.day_base_of(h.get("trades"), q.prev_close)
        if not total_base:
            return None                  # 无持仓 / 行情非当日: 不显示持仓段
        return total_pnl / total_base * 100.0

    def _total_day_pnl(self):
        """持仓当日盈亏合计(元): 老仓按昨收、当日新买按买入价(见 D.day_pnl_of)。"""
        total = 0.0
        counted = 0
        holdings = self.cfg.get("holdings", {})
        codes = [c for c in self.pick_codes if c]
        for c in holdings:
            if c and c not in codes:
                codes.append(c)
        for code in codes:
            h = holdings.get(code)
            q = self.quotes.get(code)
            if not h or not q:
                continue
            pos, _ = D.position_of(h.get("trades"))
            if pos.lots <= 0 and not D.sold_today(h.get("trades")):
                continue                 # 今日清仓也计入(今天亏的钱就是今天的)
            counted += 1
            total += D.day_pnl_of(h.get("trades"), q.price, q.prev_close, quote_time=q.time)
        return total if counted else None

    def _collect_auction(self, quotes: dict):
        """集合竞价(9:15–9:25)采样 —— 复用行情轮询, 不额外请求网络。

        竞价期间接口给的(实测):
          现价 = 虚拟撮合价; 买一量 = 虚拟撮合量;
          买二量/卖二量 = 撮合后未成交的买/卖余量(多空力量对比)。
        每次行情刷新顺手记一点, 累积起来就是竞价走势图的数据源。
        """
        t = time.localtime()
        mins = t.tm_hour * 60 + t.tm_min
        if not (9 * 60 + 15 <= mins < 9 * 60 + 25):
            return
        today = time.strftime("%Y%m%d")
        for code, q in quotes.items():
            if not q or q.price <= 0 or str(q.time)[:8] != today:
                continue
            rec = (q.time, q.price, float(q.bid1_vol or 0),
                   float(q.buy_rest or 0), float(q.sell_rest or 0))
            arr = self._auction.setdefault(code, [])
            if arr and arr[-1][0] == q.time:
                arr[-1] = rec                 # 同一时间戳: 覆盖为最新
            else:
                arr.append(rec)
            if len(arr) > 800:                # 上限保护(10 分钟足够)
                del arr[:len(arr) - 800]

    def _auction_dir(self) -> str:
        """竞价存档目录: 程序目录下的 auction_data(与之前一致)。

        首次使用会把 %LOCALAPPDATA%\\StockBar 的存档合并回来(取样本多的一份),
        打包/升级由 tools\\build.ps1 与升级跳过清单保证不丢。
        """
        d = os.path.join(BASE_DIR, "auction_data")
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass
        # 兼容: 曾短暂存到 %LOCALAPPDATA%, 把那边的数据合并回来
        alt = os.path.join(os.environ.get("LOCALAPPDATA") or "", "StockBar", "auction_data")
        if os.path.isdir(alt) and os.path.abspath(alt) != os.path.abspath(d):
            try:
                for name in os.listdir(alt):
                    if not name.endswith(".json"):
                        continue
                    src_p, dst_p = os.path.join(alt, name), os.path.join(d, name)
                    if not os.path.exists(dst_p):
                        shutil.copy2(src_p, dst_p)
                        continue
                    a = json.load(open(dst_p, "r", encoding="utf-8"))
                    b = json.load(open(src_p, "r", encoding="utf-8"))
                    merged = (a.get("stocks") or {})
                    for code, st in (b.get("stocks") or {}).items():
                        cur = merged.get(code)
                        if not cur or len(st.get("samples") or []) > len(cur.get("samples") or []):
                            merged[code] = st
                    a["stocks"] = merged
                    with open(dst_p, "w", encoding="utf-8") as f:
                        json.dump(a, f, ensure_ascii=False)
            except Exception:
                pass
        return d

    def _load_auction_cache(self):
        """启动时把最近几天的竞价存档载入内存 —— 重启后评分卡/AI 立即可用,
        当天没采到时也能显示"最近一次"的评分(如早盘前)。"""
        try:
            folder = self._auction_dir()
            files = sorted([f for f in os.listdir(folder) if f.endswith(".json")],
                           reverse=True)[:3]        # 最近 3 天
            n = 0
            for name in files:
                path = os.path.join(folder, name)
                try:
                    d = json.load(open(path, "r", encoding="utf-8"))
                except Exception:
                    continue
                for code, st in (d.get("stocks") or {}).items():
                    arr = [(s[0], s[1], s[2], s[3], s[4])
                           for s in (st.get("samples") or []) if len(s) >= 5]
                    if not arr:
                        continue
                    cur = self._auction.get(code) or []
                    # 合并并按时间去重(存档里的优先保留)
                    seen = {s[0] for s in arr}
                    self._auction[code] = arr + [s for s in cur if s[0] not in seen]
                    try:
                        self._auction_prev[code] = float(st.get("prev_close") or 0)
                    except (TypeError, ValueError):
                        pass
                    n += 1
            self._log("竞价存档: 载入 %d 项(最近 %d 天) 路径=%s" % (n, len(files), folder))
        except Exception as exc:
            self._log("竞价存档载入失败: %s" % repr(exc)[:120])

    def _backfill_labels(self):
        """补训练标签: 收盘后把"当日涨跌幅"写入当天存档(供越用越准的训练)。"""
        t = time.localtime()
        if t.tm_hour * 60 + t.tm_min < 15 * 60:
            return                        # 收盘后才补
        try:
            path = os.path.join(self._auction_dir(), time.strftime("%Y-%m-%d") + ".json")
            if not os.path.exists(path):
                return
            d = json.load(open(path, "r", encoding="utf-8"))
            changed = False
            for code, st in (d.get("stocks") or {}).items():
                if st.get("day_pct") is not None:
                    continue
                q = self.quotes.get(code)
                if q and D.quote_is_today(q):
                    st["day_pct"] = round(float(q.pct or 0), 4)
                    st["day_close"] = round(float(q.price or 0), 4)
                    changed = True
            if changed:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False)
                self._log("已补充当日涨跌标签")
        except Exception:
            pass

    def _read_score_weights(self, path: str):
        """只接受明确优于启发式基线的权重；劣化模型继续用五项规则总分。"""
        try:
            if not os.path.exists(path):
                return None
            d = json.load(open(path, "r", encoding="utf-8"))
            wt = d.get("weights")
            acc = float(d.get("accuracy") or 0)
            base = float(d.get("baseline_accuracy") or 0)
            if wt and len(wt) >= 6 and acc > base:
                return [float(x) for x in wt]
            if wt:
                self._log("忽略评分权重: 模型 %.1f%% 不高于规则基线 %.1f%%, 继续用五项总分"
                          % (acc * 100, base * 100))
        except Exception as exc:
            self._log("读取评分权重失败: %s" % repr(exc)[:100])
        return None

    def _maybe_train_weights(self):
        """攒够样本后自动训练评分权重(纯 Python 逻辑回归, 不依赖第三方库)。

        触发: 启动时; 新增可用样本 >= 30 且距上次训练 >= 1 天。
        结果存 auction_data\\weights.json; 只有验证准确率高于启发式基线才启用，
        否则规则评分继续使用五项直接相加，避免总分与明细不一致。
        """
        try:
            folder = self._auction_dir()
            wpath = os.path.join(folder, "weights.json")
            rows = []
            for name in sorted(os.listdir(folder)):
                if not name.endswith(".json") or name == "weights.json":
                    continue
                try:
                    d = json.load(open(os.path.join(folder, name), "r", encoding="utf-8"))
                except Exception:
                    continue
                for code, st in (d.get("stocks") or {}).items():
                    if st.get("day_pct") is None:
                        continue              # 无标签, 跳过
                    smp = st.get("samples") or []
                    pc = float(st.get("prev_close") or 0)
                    if pc <= 0 or len(smp) < 2:
                        continue
                    sc = D.auction_score(smp, pc)
                    if not sc:
                        continue
                    feats = [x[1] for x in sc["items"]]
                    label = 1 if float(st.get("day_pct") or 0) > 0 else 0
                    rows.append((feats, label))
            # 上次训练时间控制(避免每次启动都训)
            last = 0.0
            existing = self._read_score_weights(wpath) if os.path.exists(wpath) else None
            self._score_weights = existing
            if os.path.exists(wpath):
                try:
                    last = float(json.load(open(wpath, "r", encoding="utf-8")).get("trained_at") or 0)
                except Exception:
                    last = 0.0
            if len(rows) < 60 or (time.time() - last) < 86400:
                return
            weights = D.train_logistic(rows)
            if not weights:
                self._score_weights = existing
                return
            old_acc = D.model_accuracy(rows, None)
            new_acc = D.model_accuracy(rows, weights)
            if new_acc <= old_acc:
                self._log("评分权重未启用: %d 样本, 模型准确率 %.1f%% 不高于规则基线 %.1f%%"
                          % (len(rows), new_acc * 100, old_acc * 100))
                self._score_weights = existing
                return
            with open(wpath, "w", encoding="utf-8") as f:
                json.dump({"weights": weights, "samples": len(rows),
                           "accuracy": round(new_acc, 4),
                           "baseline_accuracy": round(old_acc, 4),
                           "trained_at": time.time()}, f, ensure_ascii=False)
            self._score_weights = weights
            self._log("评分权重已训练: %d 样本, 准确率 %.1f%%(原 %.1f%%)"
                      % (len(rows), new_acc * 100, old_acc * 100))
        except Exception as exc:
            self._log("权重训练失败: %s" % repr(exc)[:120])

    def _save_auction_data(self, force: bool = False):
        """9:25 后把当天竞价采样存盘(静默攒数据, 供日后训练评分权重)。

        落盘: auction_data/YYYY-MM-DD.json —— 每天几 KB ~ 几十 KB, 不影响性能;
        同一天多次启动会合并而不是覆盖; 任何异常都静默吞掉(攒数据不打扰用户)。
        force=True: 退出时兜底, 不受"今日已存"与 9:25 限制(内存里可能有未落盘的采样)。
        """
        if not self._auction:
            return
        today = time.strftime("%Y-%m-%d")
        if not force and getattr(self, "_auction_saved", "") == today:
            return
        if not force and time.localtime().tm_hour * 60 + time.localtime().tm_min < 9 * 60 + 25:
            return
        today = time.strftime("%Y-%m-%d")
        try:
            folder = self._auction_dir()
            path = os.path.join(folder, today + ".json")
            out = {"date": today, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "stocks": {}}
            if os.path.exists(path):
                try:
                    old = json.load(open(path, "r", encoding="utf-8"))
                    out["stocks"] = old.get("stocks") or {}
                except Exception:
                    pass
            for code, samples in self._auction.items():
                if not samples:
                    continue
                q = self.quotes.get(code)
                out["stocks"][code] = {
                    "name": q.name if q else "",
                    "prev_close": q.prev_close if q else 0.0,
                    "open": q.open if q else 0.0,          # 9:30 后有值, 用于训练标签
                    "samples": [list(s) for s in samples],
                }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False)
            self._auction_saved = today
            self._log("竞价数据已存档: %s" % path)
        except Exception:
            pass                              # 静默: 攒数据绝不打扰用户

    def _pnl_display_value(self):
        """持仓段显示值: 按设置返回涨幅(%)或当日盈亏(元)。"""
        if self.cfg.get("pnl_display", "money") == "pct":
            return self._total_pnl_pct()
        return self._total_day_pnl()

    # ---------- 分时 ----------
    def request_minutes(self, code: str, callback):
        if not code:
            return
        cached = self._minute_cache.get(code)
        if cached:
            callback(code, cached[1])
            if time.time() - cached[0] < 30:
                return
        self._minute_waiters.setdefault(code, []).append(callback)
        if code in self._minute_pending:
            return
        self._minute_pending.add(code)
        threading.Thread(target=self._minute_worker, args=(code,), daemon=True).start()

    def _minute_worker(self, code: str):
        series = None
        try:
            series = D.fetch_minutes(code, timeout=4.0)
        except Exception:
            series = None
        self._q.put(("minutes", code, series))

    def _on_minutes(self, code: str, series):
        self._minute_cache[code] = (time.time(), series)
        self._minute_pending.discard(code)
        if series:
            try:
                D.save_minute_history(series, self.base_dir)
            except Exception:
                pass
        for cb in self._minute_waiters.pop(code, []):
            try:
                cb(code, series)
            except Exception:
                pass

    # ---------- 菜单 ----------
    def _show_menu(self, x: int, y: int):
        pal, F = self.pal, self.fonts
        pick_code = self._current_pick_code()
        items = []
        if self._update_info:
            items.append({"type": "cmd", "accent": True,
                          "label": "⬆ 发现新版本 %s（点击更新）" % self._update_info.get("tag", ""),
                          "command": self.start_update})
            items.append({"type": "sep"})
        items += [
            {"type": "cmd", "label": "设置…", "shortcut": "Ctrl+Shift+S", "command": self.open_settings},
            {"type": "sep"},
            {"type": "cmd", "label": "管理自选股…", "shortcut": "Ctrl+M", "command": self.open_manage},
            {"type": "cmd", "label": "自选强弱排序…", "command": self.open_strength},
            {"type": "cmd", "label": "收盘选股…", "command": self.open_select},
            {"type": "cmd", "label": "Alpha158 低波5 选股…", "shortcut": "Ctrl+Shift+A",
             "command": self.open_alpha158},
            {"type": "cmd", "label": "当日异动扫描…", "command": self.open_scan},
            {"type": "cmd", "label": "持仓设置…", "shortcut": "Ctrl+H", "command": self.open_holdings},
            {"type": "cmd", "label": "多算法模拟盘…", "shortcut": "Ctrl+Shift+M",
             "command": self.open_multi},
        ]
        stock_items = []
        for code in self.pick_codes:
            q = self.quotes.get(code)
            label = _short_name(q.name, 6) if q else D.code_digits(code)
            if q:
                label += "  " + D.fmt_pct(D.today_pct(q))
            stock_items.append({"type": "check", "label": label, "checked": code == pick_code,
                                "checked_fn": (lambda c=code: c == self._current_pick_code()),
                                "command": lambda c=code: self._select_pick(c)})
        if stock_items:
            items.append({"type": "sub", "label": "切换股票", "items": stock_items})
        items.append({"type": "check", "label": "窗口置顶", "checked": bool(self.cfg["topmost"]),
                      "checked_fn": lambda: bool(self.cfg["topmost"]),
                      "command": self.toggle_topmost})
        multi_mode = self.cfg.get("appearance") == "multi"
        items.append({"type": "check",
                      "label": "嵌入任务栏（左）" + ("（多股样式不支持）" if multi_mode else ""),
                      "checked": bool(self.cfg.get("dock_taskbar")),
                      "disabled": multi_mode,
                      "checked_fn": lambda: bool(self.cfg.get("dock_taskbar")),
                      "command": self.toggle_dock})
        items.append({"type": "sep"})
        items.append({"type": "cmd", "label": "回到右下角", "command": self.move_to_corner})
        items.append({"type": "cmd", "label": "使用帮助…", "shortcut": "F1",
                      "command": self.open_help})
        items.append({"type": "sep"})
        items.append({"type": "cmd", "label": "退出", "command": self.quit, "danger": True})
        menu = MenuPopup(self.root, items, pal, F, scale=self.scale,
                         on_close=self._menu_closed)
        menu.show_at(x, y)
        self._menu = menu

    def _menu_closed(self):
        self._menu = None
        # 菜单会抢走焦点, 关闭后还给交互层, 快捷键继续可用
        try:
            self.input.focus_force()
        except tk.TclError:
            pass
        focus_window(self.input)

    # ---------- 设置 ----------
    def save_config(self) -> bool:
        return save_config(self.cfg)

    def apply_settings(self):
        was_docked = bool(self.cfg.get("dock_taskbar"))
        prev_appearance = getattr(self, "_active_appearance", "")
        self.cfg = normalize_config(self.cfg)
        entering_multi = (self.cfg.get("appearance") == "multi" and prev_appearance != "multi")
        if self.cfg.get("appearance") != "multi":
            self._rows = []
            self._hover_row_key = None
            self._hover_code = ""
        self.save_config()
        self.pal = palette(self.cfg["theme"], self.cfg["cn_colors"])
        self.fonts = Fonts(self.root, self.cfg["font_size"])
        # 窗口属性只在真正变化时设置: 无谓的属性调用会打乱 z 序并触发整窗重绘
        restack = False
        try:
            topmost = bool(self.cfg["topmost"])
            if topmost != self._topmost_on:
                self._topmost_on = topmost
                self.root.attributes("-topmost", topmost)
                self.bg.attributes("-topmost", topmost)
                self.input.attributes("-topmost", topmost)
                restack = True
        except tk.TclError:
            pass
        self._load_lists()
        if self.cfg.get("appearance") == "multi":
            # 刚打开多股: 按"持仓股优先"重新排; 其余设置变更保留现有行
            self._sync_multi_slots(reset=entering_multi)
        self._active_appearance = self.cfg.get("appearance", "")
        self._bar_sig = None
        # 设置变更后让已打开的自定义窗口刷新 palette(尤其是红涨绿跌切换)
        for dlg in list((getattr(self, "_dialogs", {}) or {}).values()):
            try:
                dlg.on_app_settings()
            except Exception:
                pass
        # 透明度/文字色键由 _render_bar 按需设置, 并在必要时恢复层级
        self._render_bar(force=True)
        if was_docked and not self.cfg.get("dock_taskbar") and self.cfg.get("appearance") == "multi":
            self.move_to_corner()        # 切到多股样式: 退出任务栏嵌入, 回到浮动位置
        self._restart_worker()
        if restack:
            self._restack_bar()
        if self._card and self._card.visible:
            self._card.refresh()

    def set_interval(self, sec: float):
        self.cfg["interval_seconds"] = float(sec)
        self.save_config()
        self._restart_worker()

    # ---------- Alpha158 每日数据任务 ----------
    def _on_alpha_job_state(self, state: dict):
        """后台任务线程 -> Tk 队列（不能直接碰任何控件）。"""
        try:
            self._q.put(("alpha158_job", dict(state)))
        except Exception:
            pass

    def _apply_alpha_job_state(self, state: dict):
        if not isinstance(state, dict):
            return
        dlg = self._dialogs.get("settings")
        if dlg is not None and hasattr(dlg, "refresh_alpha_status"):
            dlg.refresh_alpha_status()
        if state.get("running"):
            return
        today = time.strftime("%Y-%m-%d")
        job_day = str(state.get("today") or today)
        status = str(state.get("status") or "")
        reason = str(state.get("reason") or "")
        if reason == "auto" and status in ("success", "no_data"):
            self.cfg["alpha_auto_last_date"] = job_day
        if reason == "auto" and status == "error":
            # 网络/数据源临时失败：释放当天占位，10 分钟后由内置定时器再试
            self.cfg["alpha_auto_last_date"] = ""
            self._alpha_auto_next_try = time.time() + 600
        try:
            keys = ("status", "ok", "message", "last_run", "last_success",
                    "signal_date", "universe", "picks_count", "reason")
            self.cfg["alpha_last_job"] = {k: state.get(k) for k in keys}
            self.save_config()
        except Exception:
            pass
        self._log("Alpha158 任务 %s: %s" % (status, state.get("message") or ""))
        if status == "success":
            win = self._dialogs.get("alpha158")
            if win is not None:
                try:
                    win.refresh()
                except Exception:
                    pass

    def _alpha_schedule_minutes(self) -> int:
        raw = str(self.cfg.get("alpha_auto_time") or "16:00")
        try:
            hh, mm = [int(x) for x in raw.split(":")[:2]]
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                return hh * 60 + mm
        except Exception:
            pass
        return 16 * 60

    def _alpha_schedule_tick(self):
        """内置定时器：只在交易日到点后触发一次；程序退出则不会运行。"""
        try:
            if self.cfg.get("alpha_auto_enabled", True) and not self.alpha_job.is_running:
                now = time.localtime()
                today = time.strftime("%Y-%m-%d", now)
                if now.tm_wday < 5 and now.tm_hour * 60 + now.tm_min >= self._alpha_schedule_minutes():
                    if self.cfg.get("alpha_auto_last_date") != today and time.time() >= self._alpha_auto_next_try:
                        if not self.start_alpha158_update("auto"):
                            self._alpha_auto_next_try = time.time() + 600
        except Exception as exc:
            self._log("Alpha158 定时任务检查异常: %r" % (exc,))
        try:
            self._after_alpha = self.root.after(30000, self._alpha_schedule_tick)
        except tk.TclError:
            self._after_alpha = None

    def start_alpha158_update(self, reason: str = "manual") -> bool:
        """设置页/定时器共用入口。返回 False 表示已有任务或前置检查失败。"""
        job = getattr(self, "alpha_job", None)
        if job is None:
            return False
        if job.is_running:
            return False
        win = self._dialogs.get("alpha158")
        if win is not None and getattr(win, "_busy", False):
            self._log("Alpha158 窗口正在选股，跳过本次任务")
            return False
        ok = job.start(reason)
        if ok and reason == "auto":
            # 先占住当天，防止任务跑到一半退出程序后，下次启动又启动一份 sync
            self.cfg["alpha_auto_last_date"] = time.strftime("%Y-%m-%d")
            self.save_config()
        if not ok:
            self._log("Alpha158 任务启动失败: %s" % (job.state.get("message") or ""))
        return ok

    def toggle_topmost(self):
        self.cfg["topmost"] = not bool(self.cfg["topmost"])
        self.apply_settings()

    def set_stocks(self, codes: list[str]):
        self.cfg["stocks"] = codes
        self.save_config()
        self.apply_settings()

    def add_pick(self, code: str | None) -> bool:
        """把一只股票加入自选; 已存在返回 False, 自选满 40 只也不再加。"""
        code = D.normalize_code(code or "")
        if not code:
            return False
        if code in (self.cfg.get("stocks") or []):
            return False
        if len(self.cfg.get("stocks") or []) >= 40:
            return False
        self.cfg.setdefault("stocks", []).append(code)
        self.save_config()
        self._load_lists()
        self._restart_worker(force=True)
        try:
            self._render_bar(force=True)
        except Exception:
            pass
        self._log("已加入自选: %s" % code)
        return True

    def refresh_pnl(self):
        self._render_bar(force=True)
        if self._card and self._card.visible:
            self._card.refresh()

    def holdings_trades(self, code: str) -> list:
        """某只股票的持仓设置成交记录(只读副本)。"""
        node = (self.cfg.get("holdings") or {}).get(code)
        if isinstance(node, dict):
            trades = node.get("trades")
            if isinstance(trades, list):
                return trades
        return []

    def add_holding_trade(self, code: str, side: str, price: float, lots: int,
                          note: str = "") -> dict | None:
        """写入一条持仓设置成交(详细窗口与持仓设置共用)，返回该条记录。

        口径与持仓设置完全一致: 费用按设置页费率估算、不做资金校验、不卡 T+1。
        """
        code = str(code or "")
        side = "sell" if str(side).lower() == "sell" else "buy"
        try:
            price = float(price)
            lots = int(lots)
        except (TypeError, ValueError):
            return None
        if not code or price <= 0 or lots <= 0:
            return None
        fee = D.trade_fee(code, side, price, lots, self.cfg.get("fees"))
        trade = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "side": side,
                 "price": round(price, 4), "lots": lots,
                 "fee": round(fee, 2), "note": str(note or "")[:40]}
        hold = self.cfg.get("holdings")
        if not isinstance(hold, dict):
            hold = {}
            self.cfg["holdings"] = hold
        node = hold.get(code)
        if not isinstance(node, dict) or not isinstance(node.get("trades"), list):
            node = {"trades": []}
            hold[code] = node
        node["trades"].append(trade)
        self.save_config()
        self.refresh_pnl()
        win = self._dialogs.get("holdings")
        reload_fn = getattr(win, "reload_trades", None) if win is not None else None
        if callable(reload_fn):
            try:
                reload_fn()
            except Exception:
                pass
        self._log("持仓设置 %s %s %d手 @ %s 费%.2f%s" % (
            "买入" if side == "buy" else "卖出", code, lots,
            D.fmt_price(price, 2), fee, (" " + trade["note"]) if trade["note"] else ""))
        return trade

    def reset_appearance(self):
        keep = {k: self.cfg.get(k) for k in ("stocks", "holdings", "window_pos")}
        cfg = _default_config()
        cfg.update({k: v for k, v in keep.items() if v is not None})
        self.cfg = normalize_config(cfg)
        self.save_config()
        self.apply_settings()

    def open_settings(self):
        self._open_dialog("settings", lambda: sb_ui.SettingsWindow(self))

    def open_manage(self):
        self._open_dialog("manage", lambda: sb_ui.ManageStocksWindow(self))

    def open_strength(self):
        self._open_dialog("strength", lambda: sb_ui.StrengthWindow(self))

    def open_select(self):
        self._open_dialog("select", lambda: sb_ui.SelectWindow(self))

    def open_scan(self):
        self._open_dialog("scan", lambda: sb_ui.ScanWindow(self))

    def open_holdings(self):
        self._open_dialog("holdings", lambda: sb_ui.HoldingsWindow(self))

    def open_paper(self):
        # 兼容旧快捷键：算法 A 已并入多算法模拟盘
        self.open_multi("algo_a")

    def open_dual(self):
        # 兼容旧快捷键：DUAL-1 已并入多算法模拟盘
        self.open_multi("dual1")

    def open_alpha158(self):
        self._open_dialog("alpha158", lambda: sb_alpha158.Alpha158Window(self))

    def open_multi(self, sid: str | None = None):
        if self.multi is None:
            self.multi = sb_multi.MultiPaper(self)
        win = self._dialogs.get("multi")
        if win is not None:
            try:
                if sid:
                    win.select_session(sid)
                win.raise_()
                return
            except Exception:
                self._dialogs.pop("multi", None)
        self._open_dialog("multi", lambda: sb_multi.MultiPaperWindow(self, sid))

    def _open_dialog(self, key: str, factory):
        win = self._dialogs.get(key)
        if win is not None:
            try:
                win.raise_()
                return
            except Exception:
                self._dialogs.pop(key, None)
        self._hide_card()
        try:
            factory()
        except Exception:
            import traceback
            self._log("打开窗口失败:\n" + traceback.format_exc())

    # ---- 开机自启状态 ----
    # is_autostart() 最终会跑一次 `schtasks /query` 子进程，在部分机器(有安全软件拦截子进程时)
    # 要等 5 秒以上。设置页画界面时绝不能同步等它，所以改为后台探测 + 缓存。
    def _probe_autostart(self):
        try:
            state = bool(is_autostart())
        except Exception:
            state = False
        self._autostart_state = state

    def autostart_state(self, wait=False):
        """返回缓存的开机自启状态。未探测完: wait=False 立即返回 None(并触发后台探测),
        wait=True 阻塞到有结果(仅用于用户主动操作后的校验)。"""
        if getattr(self, "_autostart_state", None) is None:
            if wait:
                self._probe_autostart()
            elif not getattr(self, "_autostart_probing", False):
                self._autostart_probing = True
                def run():
                    try:
                        self._probe_autostart()
                    finally:
                        self._autostart_probing = False
                threading.Thread(target=run, daemon=True).start()
        return getattr(self, "_autostart_state", None)

    def is_autostart(self) -> bool:
        """需要确定值时调用(会阻塞到探测完成)；界面绘制请用 autostart_state()。"""
        return bool(self.autostart_state(wait=True))

    def set_autostart(self, enabled: bool) -> bool:
        ok = set_autostart(enabled)
        if ok:
            self._autostart_state = bool(enabled)
        if not ok:
            self._log("写入开机自启失败")
        return ok

    def reload_config(self):
        self.cfg = load_config()
        self.apply_settings()
        self._log("配置已重新加载")

    def open_help(self):
        self._open_dialog("help", lambda: sb_ui.HelpWindow(self))

    def open_detail_hover(self):
        """Enter: 按当前悬停分区打开个股/指数大窗口, 持仓段打开持仓设置。"""
        if self.cfg.get("appearance") == "multi" and getattr(self, "_hover_row_key", None):
            kind, code = self._hover_row_key
            if kind == "pnl":
                self.open_holdings()
                return
            if kind == "index":
                self.open_stock_detail(self.index_code)
                return
            if kind == "stock":
                self.open_stock_detail(code or self._current_pick_code())
                return
        if self._hover_zone == "pnl":
            self.open_holdings()
        elif self._hover_zone == "index":
            self.open_stock_detail(self.index_code)
        else:
            self.open_stock_detail(self._current_pick_code())

    def open_stock_detail(self, code: str | None = None, name: str = ""):
        """打开个股/指数详细窗口; 已打开则复用并切换股票。"""
        code = D.normalize_code(code or self._current_pick_code())
        if not code:
            return
        if name:
            self._detail_names[code] = str(name)
        win = self._dialogs.get("stock_detail")
        if win is not None:
            try:
                win.show(code)
                win.raise_()
                return
            except Exception:
                self._dialogs.pop("stock_detail", None)
        self._hide_card()
        try:
            sb_detail.StockDetailWindow(self, code)
        except Exception:
            import traceback
            self._log("打开股票详情失败:\n" + traceback.format_exc())

    def open_tag_stock_window(self, tag, code: str | None = None):
        """打开标签成分窗口（单例）；code 为当前来源股票，优先选中它。"""
        code = D.normalize_code(code or self._current_pick_code())
        if not code:
            return
        win = self._dialogs.get("tag_stocks")
        if win is not None:
            try:
                win.set_scope(tag, code)
                win.raise_()
                return
            except Exception:
                self._dialogs.pop("tag_stocks", None)
        self._hide_card()
        try:
            sb_detail.TagStockWindow(self, tag, code)
        except Exception:
            import traceback
            self._log("打开标签成分窗口失败:\n" + traceback.format_exc())

    # ---------- 任务栏嵌入 ----------
    def _dock_pos(self, w: int | None = None, h: int | None = None,
                  rescan: bool = True, x_hint: int | None = None) -> tuple[int, int]:
        """嵌入任务栏(左)时的目标坐标: 垂直居中; rescan=True 才找任务栏空位。

        rescan=False 保持当前 x(x_hint 优先), 用于"跟随尺寸不搬家"和"恢复记忆位置"。
        """
        w = self._w if w is None else w
        h = self._h if h is None else h
        bx, by, bw, bh = self.screen.taskbar_band(self._x + self._w // 2,
                                                 self._y + self._h // 2)
        if rescan:
            # 找任务栏里的空位(避开天气组件/开始按钮等已有元素), 找不到才贴左端
            gap = self.screen.find_free_span(bx, by, bw, bh, w + int(24 * self.scale),
                                            ignore=(self._x, self._x + self._w))
            x = gap if gap is not None else bx + int(12 * self.scale)
        else:
            x = x_hint if x_hint is not None else self._x
        y = by + max(0, (bh - h) // 2)
        return self.screen.clamp(x, y, w, h)

    def set_dock(self, enabled: bool):
        if enabled and self.cfg.get("appearance") == "multi":
            # 多股样式不支持嵌入任务栏
            self.cfg["dock_taskbar"] = False
            self._render_bar(force=True)
            self.save_config()
            return
        self.cfg["dock_taskbar"] = bool(enabled)
        # 先渲染(把 alpha/色键等属性变化落定), 再移动:
        # Tk 的 geometry() 是异步的, 属性变化会把未落地的移动请求弄丢
        self._render_bar(force=True)
        if enabled:
            self._set_pos(*self._dock_pos())
            self._dock_band = self.screen.taskbar_band(self._x + self._w // 2,
                                                       self._y + self._h // 2)
            self.cfg["window_pos"] = {"x": self._x, "y": self._y}
            self.cfg["dock_pos"] = {"x": self._x, "y": self._y}     # 记忆嵌入位置
        self.save_config()
        self._restack_bar()

    def toggle_dock(self):
        self.set_dock(not bool(self.cfg.get("dock_taskbar")))

    def move_to_corner(self):
        self.cfg["dock_taskbar"] = False
        wx, wy, ww, wh = self.screen.work_area(self.screen.vx + 100, self.screen.vy + 100)
        x = wx + ww - self._w - int(18 * self.scale)
        y = wy + wh - self._h - int(10 * self.scale)
        self._set_pos(x, y)
        self.cfg["window_pos"] = {"x": self._x, "y": self._y}
        self.save_config()

    # ---------- 复制 ----------
    def copy_quotes(self):
        lines = [f"{APP_NAME}  {time.strftime('%Y-%m-%d %H:%M:%S')}"]
        multi = self.cfg.get("appearance") == "multi"
        codes = self._visible_pick_codes() if multi else [self._current_pick_code()]
        if self.index_code:
            codes = list(codes) + [self.index_code]
        seen = set()
        for code in codes:
            if not code or code in seen:
                continue
            seen.add(code)
            q = self.quotes.get(code)
            if not q:
                continue
            lines.append(f"{q.name}({D.code_digits(code)}) {D.fmt_price(q.price, q.dp)} "
                         f"{D.fmt_change(q.change if D.quote_is_today(q) else 0.0, q.dp)} "
                         f"{D.fmt_pct(D.today_pct(q))}")
            h = self.cfg.get("holdings", {}).get(code)
            if h and not q.is_index:
                pos, _ = D.position_of(h.get("trades"))
                if pos.lots > 0:
                    dpnl = D.day_pnl_of(h.get("trades"), q.price, q.prev_close,
                                        quote_time=q.time)
                    lines.append(f"    持仓 {pos.lots}手  当日盈亏 {D.fmt_money_signed(dpnl)}")
        if multi:
            pnl = self._pnl_display_value()
            if pnl is not None:
                ptext = (D.fmt_pct(pnl) if self.cfg.get("pnl_display", "money") == "pct"
                         else D.fmt_money_signed(pnl))
                lines.append(f"持仓合计 {ptext}")
        try:
            self.input.clipboard_clear()
            self.input.clipboard_append("\n".join(lines))
            self._toast("已复制行情")
        except tk.TclError:
            pass

    def _toast(self, _text: str):
        """轻量反馈: 让边框闪一下。"""
        self._flash["pick"] = time.time() + 0.25
        self._render_bar(force=True)

    # ---------- 置顶 ----------
    def _keep_on_top(self):
        self._restack_bar()
        if self.cfg.get("dock_taskbar"):
            # 任务栏位置/高度变化(换显示器、改设置等)时重新嵌入; 不重扫空位
            # (重扫会把弹出的设置/持仓窗口当成障碍物, 让胶囊乱跳)
            band = self.screen.taskbar_band(self._x + self._w // 2, self._y + self._h // 2)
            if band != getattr(self, "_dock_band", None):
                self._dock_band = band
                self._set_pos(*self._dock_pos(rescan=False))

    # ---------- 启动/退出 ----------
    def _cancel_pollers(self):
        for attr in ("_after_queue", "_after_mouse", "_after_alpha"):
            aid = getattr(self, attr, None)
            if aid:
                try:
                    self.root.after_cancel(aid)
                except tk.TclError:
                    pass
                setattr(self, attr, None)

    # ---------- 更新 ----------
    def _start_update_check(self):
        # 结果落盘缓存: 反复重启不再重复消耗 GitHub API 额度(60 次/小时)。
        # 成功结果缓存 6 小时; 失败(null)只缓存 15 分钟 —— 否则一次限流会让
        # 之后 6 小时都"查不到更新"(低版本用户表现为偶尔能查到偶尔不行)。
        try:
            with open(UPDATE_CACHE, encoding="utf-8") as f:
                cache = json.load(f)
            info = cache.get("info")
            ttl = 6 * 3600 if isinstance(info, dict) else 15 * 60
            if time.time() - float(cache.get("at", 0)) < ttl:
                self._on_update_check(info)
                return
        except Exception:
            pass
        if time.time() - getattr(self, "_last_check_at", 0.0) < 1800:
            return
        threading.Thread(target=self._check_update_worker, daemon=True).start()

    def _check_update_worker(self):
        self._last_check_at = time.time()
        info = D.fetch_latest_release()
        try:
            with open(UPDATE_CACHE, "w", encoding="utf-8") as f:
                json.dump({"at": time.time(), "info": info}, f, ensure_ascii=False)
        except OSError:
            pass
        self._q.put(("update_check", info))

    def _on_update_check(self, info):
        """检查结果: 有新版本则记下, 菜单与设置里会出现更新入口。"""
        if not info:
            self._update_check_state = "fail"       # 限流/网络失败: 不谎报"已是最新"
        else:
            self._update_check_state = "ok"
            try:
                newer = D.version_tuple(info.get("tag", "")) > D.version_tuple(APP_VERSION)
            except Exception:
                newer = False
            if newer:
                self._update_info = info
                self._log("发现新版本 %s" % info.get("tag"))
        dlg = self._dialogs.get("settings")
        if dlg is not None and hasattr(dlg, "refresh_update_status"):
            dlg.refresh_update_status()

    def start_update(self):
        """下载并安装新版本(会重启到新版)。"""
        info = self._update_info
        if not info or self._updating:
            return
        if not getattr(sys, "frozen", False):
            self._update_stage = "源码运行模式不支持自动更新"
            self._q.put(("update_stage", self._update_stage))
            return
        self._updating = True
        self._update_stage = "准备下载…"
        self._q.put(("update_stage", self._update_stage))
        threading.Thread(target=self._update_worker, args=(info,), daemon=True).start()

    def _update_worker(self, info):
        import shutil
        import tempfile
        import zipfile
        stage_root = os.path.join(tempfile.gettempdir(), "stockbar_update")
        try:
            shutil.rmtree(stage_root, ignore_errors=True)
            os.makedirs(stage_root, exist_ok=True)
            zip_path = os.path.join(stage_root, "update.zip")

            def progress(done, total):
                if total > 0:
                    self._update_stage = "下载中 %d%%" % int(done * 100 / total)
                else:
                    self._update_stage = "下载中 %.1fMB" % (done / 1048576)

            if not D.download_file(info["url"], zip_path, progress=progress):
                raise RuntimeError("下载失败, 请检查网络")
            self._update_stage = "校验并解压…"
            self._q.put(("update_stage", self._update_stage))
            with zipfile.ZipFile(zip_path) as zf:
                zf.extractall(stage_root)
            staging = stage_root
            for name in sorted(os.listdir(stage_root)):
                p = os.path.join(stage_root, name)
                if os.path.isdir(p) and any(f.lower().endswith(".exe") for f in os.listdir(p)):
                    staging = p
                    break
            new_exe = None
            for f in sorted(os.listdir(staging)):
                if f.lower().endswith(".exe"):
                    new_exe = os.path.join(staging, f)
                    break
            if not new_exe:
                raise RuntimeError("安装包里没有可执行文件")
            app_dir = getattr(self, "base_dir", "") or os.path.dirname(sys.executable)
            old_exe = os.path.basename(sys.executable)
            self._update_stage = "正在重启到新版本…"
            self._q.put(("update_stage", self._update_stage))
            subprocess.Popen([new_exe, "--apply-update", staging, app_dir, old_exe],
                             cwd=staging, close_fds=True)
            self._q.put(("update_done", None))
        except Exception as exc:
            self._updating = False
            self._update_stage = "更新失败: %s" % exc
            self._q.put(("update_stage", self._update_stage))

    def run(self):
        self._log(f"启动 v{APP_VERSION}, 自选 {len(self.pick_codes)} 只, 模式 {self.cfg['appearance']}")
        try:
            self.root.after(3000, self._start_update_check)   # 启动后 3 秒静默检查更新
            self.root.mainloop()
        finally:
            self._stop.set()
            self._cancel_pollers()
            try:
                self.root.destroy()
            except tk.TclError:
                pass
            self._log("退出")
            _remove_lock()

    def quit(self):
        self._log("用户退出")
        self._save_auction_data(force=True)   # 退出兜底: 未到 9:25 也先把采样存下
        self._backfill_labels()               # 退出前补一次标签
        self._stop.set()
        self._cancel_pollers()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


# ---------------- 自检 ----------------
def _disp_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _fit(text: str, width: int) -> str:
    """按显示宽度截断(含中文), 再补齐到 width。"""
    text = str(text or "")
    out, used = "", 0
    for ch in text:
        cw = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if used + cw > width - 1:
            out += "…"
            used += 1
            break
        out += ch
        used += cw
    return out + " " * max(0, width - used)


def check_mode() -> int:
    cfg = load_config()
    codes = [c for c in cfg["stocks"]]
    if cfg["index"] not in codes:
        codes.append(cfg["index"])
    print(f"自选 {len(cfg['stocks'])} 只 + 指数 {cfg['index']}，正在拉取实时行情…\n")
    try:
        quotes = D.fetch_quotes(codes, index_codes=[cfg["index"]])
    except Exception as exc:
        print("拉取失败:", exc)
        return 1
    head = (_fit("代码", 10) + _fit("名称", 16) + _fit("现价", 10) +
            _fit("涨跌", 9) + _fit("涨跌幅", 9) + "行情时间")
    print(head)
    for code in codes:
        q = quotes.get(code)
        if q:
            tag = " [指数]" if code == cfg["index"] else ""
            print(_fit(code, 10) + _fit(q.name, 16) + _fit(D.fmt_price(q.price, q.dp), 10) +
                  _fit(D.fmt_change(q.change, q.dp), 9) + _fit(D.fmt_pct(q.pct), 9) +
                  D.fmt_quote_time(q.time) + tag)
        else:
            print(_fit(code, 10) + "无数据")
    print(f"\n共获取 {len(quotes)} 条。代码格式: sh600519 / sz000001 / hk00700 / usAAPL / QQQ。")
    return 0


def apply_update_from_staging(staging: str, app_dir: str, old_exe: str) -> int:
    """自举更新: 由"新 exe"从临时目录完成替换(运行中的 exe 不能覆盖自己)。

    流程: 等旧 exe 退出 -> _internal 整体换新(带回滚) -> 复制其余文件(跳过 config.json)
          -> 删除旧 exe -> 从原目录启动新版。
    """
    import shutil

    log_path = os.path.join(app_dir, "update.log")

    def log(msg):
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
        except OSError:
            pass

    log("apply-update: staging=%s app=%s old=%s" % (staging, app_dir, old_exe))
    if not (staging and app_dir and os.path.isdir(staging)):
        log("参数无效")
        return 1
    # 1) 等旧 exe 退出(能改名即视为已退出)
    old_path = os.path.join(app_dir, old_exe) if old_exe else ""
    old_bak = (old_path + ".old") if old_path else ""
    for i in range(60):
        try:
            if old_path and os.path.exists(old_path):
                os.rename(old_path, old_bak)
                log("旧 exe 已让位(等待 %d 秒)" % i)
            break
        except OSError:
            time.sleep(1)
    # 2) 覆盖 _internal(整体替换, 失败回滚), 其余文件直接复制
    #    用户数据一律不动: config/auction_data(竞价存档)/日志
    skip = {"config.json", "stock_bar.log", "stock_bar.lock", "update.log",
            "auction_data", "update_cache.json"}
    new_exe = os.path.basename(sys.executable)
    try:
        for name in sorted(os.listdir(staging)):
            if name in skip:
                continue
            src = os.path.join(staging, name)
            dst = os.path.join(app_dir, name)
            if os.path.isdir(src):
                if name == "_internal":
                    bak = dst + ".old"
                    if os.path.isdir(dst):
                        if os.path.isdir(bak):
                            shutil.rmtree(bak, ignore_errors=True)
                        os.rename(dst, bak)
                    try:
                        shutil.copytree(src, dst)
                    except Exception:
                        shutil.rmtree(dst, ignore_errors=True)
                        if os.path.isdir(bak):
                            os.rename(bak, dst)          # 回滚
                        raise
                    shutil.rmtree(bak, ignore_errors=True)
                else:
                    shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
        log("文件替换完成")
    except Exception as exc:
        log("替换失败: %r" % exc)
        if old_bak and os.path.exists(old_bak) and not os.path.exists(old_path):
            os.rename(old_bak, old_path)                 # 回滚旧 exe
        return 1
    # 3) 从原目录启动新版, 清理旧 exe
    target = os.path.join(app_dir, new_exe)
    try:
        subprocess.Popen([target], cwd=app_dir, close_fds=True)
        log("已启动新版: %s" % target)
    except Exception as exc:
        log("启动新版失败: %r" % exc)
        return 1
    for junk in (old_bak,):
        try:
            if junk and os.path.exists(junk):
                os.remove(junk)
        except OSError:
            pass
    return 0


def main() -> int:
    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        return 0
    if "--version" in sys.argv or "-v" in sys.argv:
        print(f"{APP_NAME} · {APP_NAME_EN} v{APP_VERSION}")
        return 0
    if "--autostart" in sys.argv:
        enable = "--on" in sys.argv
        ok = set_autostart(enable)
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") +
                        f"autostart test enable={enable} ok={ok} current={is_autostart()}\n")
        except OSError:
            pass
        return 0 if ok else 1
    if "--check" in sys.argv:
        return check_mode()
    if "--apply-update" in sys.argv:
        i = sys.argv.index("--apply-update")
        args = sys.argv[i + 1:i + 4]
        return apply_update_from_staging(args[0] if args else "",
                                         args[1] if len(args) > 1 else "",
                                         args[2] if len(args) > 2 else "")

    enable_dpi_awareness()
    pid = _instance_pid()
    if pid:
        _flash_existing()
        return 0
    _write_lock()
    try:
        cfg = load_config()
        save_config(cfg)
        app = StockBar(cfg)
        app.run()
        return 0
    except Exception:
        import traceback
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + "启动失败:\n")
                traceback.print_exc(file=f)
        except OSError:
            pass
        raise
    finally:
        _remove_lock()


if __name__ == "__main__":
    sys.exit(main())


