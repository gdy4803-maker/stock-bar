# -*- coding: utf-8 -*-
"""Alpha158 低波 5 选股窗口。

只读 alpha158_engine.py 产出的 JSON；不改动原有 7 策略选股窗口、算法 A 或 DUAL-1 的账本。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from sb_ui import BaseDialog
from sb_widgets import setup_ttk
import sb_spec as SP

PICKS_FILE = "alpha158_picks_latest.json"
UNIVERSE_FILE = "mainboard_universe.json"
ENGINE_FILE = "alpha158_engine.py"
STOP_PCT = 7.0
MIN_PRICE = 2.0


class Alpha158Window(BaseDialog):
    key = "alpha158"
    follow_app_topmost = True
    COLS = (
        ("rank", "排名", 46, "c"), ("code", "代码", 66, "w"),
        ("name", "名称", 92, "w"), ("score", "模型分", 78, "e"),
        ("vol", "20日波动%", 82, "e"), ("price", "最新价", 74, "e"),
        ("buy", "计划买入", 78, "e"), ("stop", "止损", 74, "e"),
        ("limit", "次日涨停", 78, "e"), ("state", "状态", 82, "c"),
    )

    def __init__(self, app):
        self.app = app
        self.base_dir = str(getattr(app, "base_dir", "") or os.path.dirname(os.path.abspath(__file__)))
        self.data = {}
        self.names = {}
        self._busy = False
        super().__init__(app, "Alpha158 选股 · 低波 5", 1080, 700, min_size=(900, 560))
        self.header("Alpha158-LGBM 低波 5",
                    "73 因子 · 2026 分块模型 · top20 → 20 日波动最低 5 · 仅研究/模拟")
        self._build()
        self._load_names()
        self.refresh()
        self._apply_topmost()

    def _apply_topmost(self):
        try:
            if not bool(self.app.cfg.get("topmost", True)):
                self.win.attributes("-topmost", False)
        except Exception:
            pass

    def _card(self, parent, title):
        pal = self.pal
        card = tk.Frame(parent, bg=pal["panel_alt"],
                        highlightbackground=pal["border"], highlightthickness=1)
        tk.Label(card, text=title, bg=pal["panel_alt"], fg=pal["muted"],
                 font=self.fonts.label()).pack(anchor="w", padx=12, pady=(8, 2))
        return card

    def _load_names(self):
        path = os.path.join(self.base_dir, UNIVERSE_FILE)
        try:
            with open(path, encoding="utf-8") as f:
                rows = json.load(f).get("stocks", [])
            self.names = {x["code"]: str(x.get("name") or "") for x in rows}
        except Exception:
            self.names = {}

    def _build(self):
        pal, S = self.pal, self.S
        setup_ttk(self.win, pal, self.fonts, S)
        body = tk.Frame(self.body, bg=pal["panel"])
        body.pack(fill="both", expand=True, padx=18, pady=(6, 10))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(2, weight=1)

        bar = tk.Frame(body, bg=pal["panel"])
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.var_date = tk.StringVar(value="--")
        self.var_model = tk.StringVar(value="--")
        self.var_universe = tk.StringVar(value="--")
        self.var_picks = tk.StringVar(value="--")
        for label, var in (("信号日", self.var_date), ("模型块", self.var_model),
                           ("股票池", self.var_universe), ("入选", self.var_picks)):
            cell = tk.Frame(bar, bg=pal["panel"])
            cell.pack(side="left", padx=(0, 18))
            tk.Label(cell, text=label, bg=pal["panel"], fg=pal["muted"],
                     font=self.fonts.label()).pack(anchor="w")
            tk.Label(cell, textvariable=var, bg=pal["panel"], fg=pal["text"],
                     font=self.fonts.ui(1, True)).pack(anchor="w")
        self.btn_refresh = ttk.Button(bar, text="刷新", command=self.refresh)
        self.btn_refresh.pack(side="right", padx=4)
        self.btn_run = ttk.Button(bar, text="重跑选股", command=self._run_engine)
        self.btn_run.pack(side="right", padx=4)
        self.btn_add = ttk.Button(bar, text="加自选", command=self._add_selected)
        self.btn_add.pack(side="right", padx=4)
        self.btn_paper = ttk.Button(bar, text="同步到 Alpha158 账本", command=self._sync_paper)
        self.btn_paper.pack(side="right", padx=4)

        tip = tk.Label(body, text="双击加入自选；计划买入按次日开盘执行，止损为买入价 -7%。"
                                 "模型分只用于排序，不构成投资建议。",
                       bg=pal["panel"], fg=pal["muted"], font=self.fonts.label(), anchor="w")
        tip.grid(row=1, column=0, sticky="ew", pady=(0, 6))

        wrap = tk.Frame(body, bg=pal["panel_soft"],
                        highlightbackground=pal["border"], highlightthickness=1)
        wrap.grid(row=2, column=0, sticky="nsew")
        wrap.grid_rowconfigure(0, weight=1)
        wrap.grid_columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(wrap, columns=[c[0] for c in self.COLS],
                                 show="headings", style="SB.Treeview")
        for cid, label, width, anchor in self.COLS:
            self.tree.heading(cid, text=label, anchor=anchor)
            self.tree.column(cid, width=int(width * S), anchor=anchor, stretch=True)
        self.tree.tag_configure("pick", foreground=pal["pos"])
        self.tree.tag_configure("normal", foreground=pal["text"])
        scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview,
                               style="SB.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<Double-1>", lambda e: self._add_selected())

        detail = tk.Frame(body, bg=pal["panel"])
        detail.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self.var_detail = tk.StringVar(value="尚未加载选股结果。")
        tk.Label(detail, textvariable=self.var_detail, bg=pal["panel"], fg=pal["muted"],
                 font=self.fonts.label(), anchor="w", justify="left").pack(fill="x")

        self.status = tk.Label(body, text="", bg=pal["panel"], fg=pal["faint"],
                               font=self.fonts.label(), anchor="w")
        self.status.grid(row=4, column=0, sticky="ew", pady=(4, 0))

    def refresh(self):
        path = os.path.join(self.base_dir, PICKS_FILE)
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except Exception as exc:
            self.data = {}
            self.status.configure(text="未找到 %s：%s" % (PICKS_FILE, exc))
            for iid in self.tree.get_children():
                self.tree.delete(iid)
            return
        top = self.data.get("top") or []
        picks = {p.get("code") for p in (self.data.get("picks") or [])}
        self.var_date.set(str(self.data.get("signal_date") or "--"))
        self.var_model.set(str(self.data.get("model_block") or "--")[:4] + " 起")
        self.var_universe.set(str(self.data.get("universe") or "--"))
        self.var_picks.set("%d / top%d" % (len(picks), len(top)))
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for i, p in enumerate(top, 1):
            code = str(p.get("code") or "")
            name = self.names.get(code, "")
            price = float(p.get("raw_close") or 0)
            stop = price * (1 - STOP_PCT / 100.0)
            limit_up = SP.limit_prices(code, price, name)[0] if price > 0 else 0.0
            live = (getattr(self.app, "quotes", {}) or {}).get(code)
            at_limit = bool(live is not None and limit_up > 0
                            and float(getattr(live, "price", 0) or 0) >= limit_up - 0.005)
            tag = "pick" if code in picks else "normal"
            if SP.is_st_name(name):
                state = "ST不买"
            elif price <= 0 or price < MIN_PRICE:
                state = "低价不买"
            elif at_limit:
                state = "涨停不可买"
            else:
                state = "入选" if code in picks else "候选"
            self.tree.insert("", "end", iid=code, values=(
                i, code, name, "%.4f" % float(p.get("score") or 0),
                "%.2f" % float(p.get("vol20") or 0), "%.3f" % price,
                "%.3f" % price, "%.3f" % stop, "%.3f" % limit_up, state), tags=(tag,))
        self.status.configure(text="已加载 %s；双击候选可加入自选。" % os.path.basename(path))
        self.var_detail.set("信号日 %s；计划买入按次日开盘执行，低于 %.0f 元不买，止损 -%.0f%%。"
                            % (self.data.get("signal_date") or "--", MIN_PRICE, STOP_PCT))

    def _selected_code(self):
        sel = self.tree.selection()
        return str(sel[0]) if sel else None

    def _add_selected(self):
        code = self._selected_code()
        if not code:
            return
        try:
            added = self.app.add_pick(code)
            self.status.configure(text=("已加入自选：" if added else "已在自选或已满 40 只：") + code)
        except Exception as exc:
            messagebox.showerror("加入自选失败", repr(exc), parent=self.win)

    def _run_engine(self):
        if self._busy:
            return
        job = getattr(self.app, "alpha_job", None)
        if job is not None and job.is_running:
            messagebox.showinfo("任务进行中",
                                "设置里的 Alpha158 数据更新任务正在运行，请等它结束。",
                                parent=self.win)
            return
        engine = os.path.join(self.base_dir, ENGINE_FILE)
        frozen = bool(getattr(sys, "frozen", False))
        if frozen:
            exe_a = os.path.join(self.base_dir, "alpha158_engine.exe")
            exe_b = os.path.join(self.base_dir, "alpha158_engine", "alpha158_engine.exe")
            if not (os.path.exists(exe_a) or os.path.exists(exe_b)):
                messagebox.showwarning("缺少引擎", "缺少 alpha158_engine.exe，请先打包推理引擎", parent=self.win)
                return
        elif not os.path.exists(engine):
            messagebox.showwarning("缺少引擎", "未找到 alpha158_engine.py", parent=self.win)
            return
        self._busy = True
        self.btn_run.configure(state="disabled")
        self.status.configure(text="正在重跑 Alpha158 选股…（约 15–30 秒）")

        def work():
            db = os.path.join(self.base_dir, "alpha158_live.sqlite")
            models = os.path.join(self.base_dir, "alpha158_models.pkl")
            out = os.path.join(self.base_dir, PICKS_FILE)
            if frozen:
                exe = os.path.join(self.base_dir, "alpha158_engine.exe")
                if not os.path.exists(exe):
                    exe = os.path.join(self.base_dir, "alpha158_engine", "alpha158_engine.exe")
                cmd = [exe, "select", "--db", db, "--models", models, "--out", out]
            else:
                cmd = [sys.executable, engine, "select", "--db", db, "--models", models, "--out", out]
            try:
                p = subprocess.run(cmd, cwd=self.base_dir, capture_output=True, text=True, timeout=180)
                ok = p.returncode == 0
                msg = (p.stdout or p.stderr or "")[-500:]
            except Exception as exc:
                ok = False
                msg = repr(exc)

            def done():
                self._busy = False
                self.btn_run.configure(state="normal")
                self.status.configure(text=("重跑完成：" if ok else "重跑失败：") + msg)
                if ok:
                    self.refresh()
            try:
                self.win.after(0, done)
            except tk.TclError:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _sync_paper(self):
        if not self.data:
            return
        picks = [str(p.get("code") or "") for p in (self.data.get("picks") or [])]
        picks = [c for c in picks if c]
        if not picks:
            messagebox.showinfo("没有选股", "当前没有可同步的 picks。", parent=self.win)
            return
        try:
            if getattr(self.app, "multi", None) is None:
                import sb_multi
                self.app.multi = sb_multi.MultiPaper(self.app)
            s = self.app.multi.get("alpha158")
            s.set_pool(picks)
            self.status.configure(text="已同步 %d 只到 Alpha158 独立股票池；在「多算法模拟盘」启动后可用。" % len(picks))
        except Exception as exc:
            messagebox.showerror("同步失败", repr(exc), parent=self.win)

    def close(self):
        super().close()
