# -*- coding: utf-8 -*-
"""Alpha158 每日数据任务：sync -> 检查数据库 -> select。

由主程序内置定时器调用；设置页也提供“立即更新数据并选股”。
任务在后台线程执行，不阻塞 Tk 主循环；状态通过 app._q 回传。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time

DB_FILE = "alpha158_live.sqlite"
MODELS_FILE = "alpha158_models.pkl"
PICKS_FILE = "alpha158_picks_latest.json"
SPEC_MODELS_FILE = "alpha158_models_spec.pkl"
SPEC_PICKS_FILE = "spec_picks_latest.json"
LOG_FILE = "alpha158_job.log"
ENGINE_PY = "alpha158_engine.py"
ENGINE_EXE = "alpha158_engine.exe"

MIN_TODAY_BARS = 1000          # 当日至少要有这么多只日线，才允许生成 picks
MAX_SYNC_ERROR_RATIO = 0.05    # 同步失败超过 5% 视为数据源异常


def db_max_date(path: str) -> str:
    if not path or not os.path.exists(path):
        return ""
    try:
        con = sqlite3.connect(path, timeout=30)
        try:
            row = con.execute("SELECT MAX(date) FROM bars").fetchone()
            return str(row[0] or "") if row else ""
        finally:
            con.close()
    except Exception:
        return ""


def db_today_count(path: str, date: str) -> int:
    if not path or not os.path.exists(path):
        return 0
    try:
        con = sqlite3.connect(path, timeout=30)
        try:
            row = con.execute("SELECT COUNT(DISTINCT code) FROM bars WHERE date=?", (date,)).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            con.close()
    except Exception:
        return 0


def _last_json(text: str):
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except Exception:
                pass
    return {}


class Alpha158Job:
    """一次只允许一个实例运行；状态可被设置页/主程序读取。"""

    def __init__(self, app, base_dir: str | None = None, notify=None):
        self.app = app
        self.base_dir = str(base_dir or getattr(app, "base_dir", "") or os.getcwd())
        self._notify = notify if callable(notify) else self._default_notify
        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None

        prev = {}
        try:
            raw = (getattr(app, "cfg", {}) or {}).get("alpha_last_job")
            if isinstance(raw, dict):
                prev = dict(raw)
        except Exception:
            prev = {}
        if prev.get("status") == "running" or prev.get("running"):
            prev["running"] = False
            prev["status"] = "unknown"
            prev["stage"] = ""
            prev["message"] = "上次任务未正常结束"
        prev.setdefault("running", False)
        prev.setdefault("status", "idle")
        prev.setdefault("ok", None)
        prev.setdefault("stage", "")
        prev.setdefault("message", "")
        self.state = prev

    # ---------- 对外状态 ----------
    @property
    def is_running(self) -> bool:
        with self._lock:
            return bool(self._running)

    def _default_notify(self, state: dict):
        q = getattr(self.app, "_q", None)
        if q is not None:
            try:
                q.put(("alpha158_job", dict(state)))
            except Exception:
                pass

    def _emit(self, **updates):
        with self._lock:
            self.state.update(updates)
            snapshot = dict(self.state)
        try:
            self._notify(snapshot)
        except Exception:
            pass
        return snapshot

    def _log(self, text: str):
        try:
            path = os.path.join(self.base_dir, LOG_FILE)
            with open(path, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + str(text) + "\n")
        except OSError:
            pass

    # ---------- 前置检查 ----------
    def _engine_cmd(self) -> list[str]:
        frozen = bool(getattr(sys, "frozen", False))
        if frozen:
            candidates = (
                os.path.join(self.base_dir, ENGINE_EXE),
                os.path.join(self.base_dir, "alpha158_engine", ENGINE_EXE),
            )
            for path in candidates:
                if os.path.exists(path):
                    return [path]
            raise RuntimeError("缺少 alpha158_engine.exe，请把独立推理引擎放到程序目录")
        engine = os.path.join(self.base_dir, ENGINE_PY)
        if not os.path.exists(engine):
            raise RuntimeError("缺少 alpha158_engine.py")
        return [sys.executable, engine]

    def _preflight(self):
        cmd = self._engine_cmd()
        db = os.path.join(self.base_dir, DB_FILE)
        models = os.path.join(self.base_dir, MODELS_FILE)
        if not os.path.exists(db):
            raise RuntimeError("缺少 %s" % DB_FILE)
        if not os.path.exists(models):
            raise RuntimeError("缺少 %s" % MODELS_FILE)
        return cmd, db, models

    # ---------- 启动 ----------
    def start(self, reason: str = "manual") -> bool:
        with self._lock:
            if self._running:
                return False
            self._running = True
        try:
            cmd, db, models = self._preflight()
        except Exception as exc:
            with self._lock:
                self._running = False
            self._emit(running=False, status="error", ok=False,
                       stage="", message=str(exc), reason=str(reason),
                       finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
            self._log("启动失败: %s" % exc)
            return False

        started = time.strftime("%Y-%m-%d %H:%M:%S")
        self._emit(running=True, status="running", ok=None,
                   stage="准备同步行情数据…", message="",
                   reason=str(reason), last_run=started,
                   finished_at="", signal_date="", universe=0, picks_count=0,
                   today_count=0, sync_errors=0)
        self._log("开始任务 reason=%s" % reason)
        self._thread = threading.Thread(
            target=self._work, args=(reason, started, cmd, db, models), daemon=True)
        self._thread.start()
        return True

    # ---------- 执行 ----------
    def _work(self, reason: str, started: str, engine: list[str], db: str, models: str):
        t0 = time.time()
        today = time.strftime("%Y-%m-%d")
        try:
            self._emit(stage="同步行情数据…（约 10–20 分钟）")
            p1 = self._run(engine + ["sync", "--db", db, "--workers", "12"], timeout=2700)
            out1 = (p1.stdout or "") + (p1.stderr or "")
            if p1.returncode != 0:
                raise RuntimeError("sync 退出码 %d：%s" % (p1.returncode, out1[-300:].strip()))
            info = _last_json(out1)
            errors = int(info.get("errors") or 0)
            codes = int(info.get("codes") or 0)
            max_date = db_max_date(db)
            today_count = db_today_count(db, today)

            if not max_date:
                raise RuntimeError("同步后数据库为空")
            if errors > max(8, int(codes * MAX_SYNC_ERROR_RATIO)):
                raise RuntimeError("同步失败过多：%d/%d" % (errors, codes))
            if max_date != today:
                msg = "同步完成，但数据库没有今天的数据（最新 %s），未生成 picks" % max_date
                self._finish("no_data", False, msg, started, today,
                             max_date=max_date, today_count=today_count, sync_errors=errors)
                return
            if today_count < MIN_TODAY_BARS:
                raise RuntimeError("今日有效日线只有 %d 只，数据不完整，未生成 picks" % today_count)

            stage = "数据已更新到 %s（%d 只），生成 picks…" % (today, today_count)
            if errors:
                stage = "数据已更新到 %s（%d 只，%d 个同步失败），生成 picks…" % (
                    today, today_count, errors)
            self._emit(stage=stage, today_count=today_count, sync_errors=errors)
            p2 = self._run(engine + ["select", "--db", db, "--models", models,
                                     "--exclude-st", "--min-price", "2.0",
                                     "--out", os.path.join(self.base_dir, PICKS_FILE)], timeout=300)
            out2 = (p2.stdout or "") + (p2.stderr or "")
            if p2.returncode != 0:
                raise RuntimeError("select 退出码 %d：%s" % (p2.returncode, out2[-300:].strip()))
            picks_path = os.path.join(self.base_dir, PICKS_FILE)
            try:
                with open(picks_path, encoding="utf-8") as f:
                    picks = json.load(f)
            except Exception as exc:
                raise RuntimeError("读取 %s 失败：%s" % (PICKS_FILE, exc))
            signal_date = str(picks.get("signal_date") or "")
            if not signal_date:
                raise RuntimeError("picks 缺少 signal_date")
            if signal_date != today:
                raise RuntimeError("picks 信号日 %s 与数据库日期 %s 不一致" % (signal_date, today))
            universe = int(picks.get("universe") or 0)
            picks_count = len(picks.get("picks") or [])
            spec_count = self._run_spec_select(engine, db)
            msg = "已更新到 %s，股票池 %d，入选 %d 只" % (signal_date, universe, picks_count)
            if spec_count:
                msg += "；十只等权候选 %d 只" % spec_count
            self._finish("success", True, msg, started, today,
                         signal_date=signal_date, universe=universe,
                         picks_count=picks_count, today_count=today_count,
                         sync_errors=errors, max_date=max_date)
        except subprocess.TimeoutExpired as exc:
            self._finish("error", False, "任务超时：%s" % exc, started, today)
        except Exception as exc:
            self._finish("error", False, str(exc), started, today)

    def _run_spec_select(self, engine: list[str], db: str) -> int:
        """用年度冻结模型再选一次，给「十只等权」会话准备 40 个候选；失败不影响主任务。"""
        models = os.path.join(self.base_dir, SPEC_MODELS_FILE)
        if not os.path.exists(models):
            self._log("跳过十只等权选股：缺少 %s" % SPEC_MODELS_FILE)
            return 0
        try:
            proc = self._run(engine + ["select", "--db", db, "--models", models,
                                       "--top", "40", "--lowvol", "5", "--exclude-st",
                                       "--min-price", "2.0",
                                       "--out", os.path.join(self.base_dir, SPEC_PICKS_FILE)],
                             timeout=600)
            if proc.returncode != 0:
                self._log("十只等权选股失败：%s" % ((proc.stdout or "")[-300:]))
                return 0
            with open(os.path.join(self.base_dir, SPEC_PICKS_FILE), encoding="utf-8") as f:
                data = json.load(f)
            return len(data.get("top") or [])
        except Exception as exc:
            self._log("十只等权选股异常：%r" % (exc,))
            return 0

    def _run(self, cmd: list[str], timeout: int):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        kwargs = dict(cwd=self.base_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                      text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env)
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.run(cmd, **kwargs)

    def _finish(self, status: str, ok: bool, message: str, started: str,
                today: str, **extra):
        finished = time.strftime("%Y-%m-%d %H:%M:%S")
        elapsed = 0
        try:
            elapsed = int(time.mktime(time.strptime(finished, "%Y-%m-%d %H:%M:%S"))
                          - time.mktime(time.strptime(started, "%Y-%m-%d %H:%M:%S")))
        except Exception:
            pass
        with self._lock:
            self._running = False
        updates = dict(running=False, status=status, ok=bool(ok), stage="",
                       message=str(message), finished_at=finished, elapsed_sec=elapsed,
                       last_run=started, today=today)
        updates.update(extra)
        if ok:
            updates["last_success"] = finished
        self._emit(**updates)
        self._log("%s %s (%ss): %s" % (status, "OK" if ok else "FAIL", elapsed, message))
