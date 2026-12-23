# -*- coding: utf-8 -*-
"""Alpha158 core-73 feature builder, aligned with the original walk-forward model.

This module is intentionally kept outside the tkinter main program: it needs
numpy/pandas and will be used by the standalone inference engine (P1).

Feature order is identical to the recovered training script:
kbar 9, price 4, rolling 12 * windows (5/10/20/30/60) = 73,
then 7 M4-enhanced factors appended (v2.3.8): M4_PATH_EFF M4_PV_CORR M4_AMT_FLOW
M4_GAP_SPLIT M4_DOWNSIDE_ASYM M4R2_AMT_SURGE M4R2_EXT_EXHAUST -> 80 total.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

WINDOWS = (5, 10, 20, 30, 60)
EPS = 1e-12


def build_features(o, c, h, l, v, amt):
    """Return (n, 73) float32 features. All factors are ratios, no scaling."""
    o = pd.Series(o, dtype="float64")
    c = pd.Series(c, dtype="float64")
    h = pd.Series(h, dtype="float64")
    l = pd.Series(l, dtype="float64")
    v = pd.Series(v, dtype="float64")
    amt = pd.Series(amt, dtype="float64")
    hl = (h - l + EPS)
    vwap = (amt / (v + EPS)).where(v > 0, c)
    feats = {}
    # kbar
    feats["KMID"] = (c - o) / (o + EPS)
    feats["KLEN"] = (h - l) / (o + EPS)
    feats["KMID2"] = (c - o) / hl
    feats["KUP"] = (h - np.maximum(o, c)) / (o + EPS)
    feats["KUP2"] = (h - np.maximum(o, c)) / hl
    feats["KLOW"] = (np.minimum(o, c) - l) / (o + EPS)
    feats["KLOW2"] = (np.minimum(o, c) - l) / hl
    feats["KSFT"] = (2 * c - h - l) / (o + EPS)
    feats["KSFT2"] = (2 * c - h - l) / hl
    # price / close
    feats["OPEN0"] = o / (c + EPS)
    feats["HIGH0"] = h / (c + EPS)
    feats["LOW0"] = l / (c + EPS)
    feats["VWAP0"] = vwap / (c + EPS)
    # rolling
    for w in WINDOWS:
        feats["ROC%d" % w] = c.shift(w) / (c + EPS)
        feats["MA%d" % w] = c.rolling(w, min_periods=w).mean() / (c + EPS)
        feats["STD%d" % w] = c.rolling(w, min_periods=w).std() / (c + EPS)
        feats["MAX%d" % w] = h.rolling(w, min_periods=w).max() / (c + EPS)
        feats["MIN%d" % w] = l.rolling(w, min_periods=w).min() / (c + EPS)
        lo = l.rolling(w, min_periods=w).min()
        hi = h.rolling(w, min_periods=w).max()
        feats["RSV%d" % w] = (c - lo) / (hi - lo + EPS)
        up = (c > c.shift(1)).astype("float64")
        dn = (c < c.shift(1)).astype("float64")
        feats["CNTP%d" % w] = up.rolling(w, min_periods=w).mean()
        feats["CNTD%d" % w] = feats["CNTP%d" % w] - dn.rolling(w, min_periods=w).mean()
        d = c.diff()
        feats["SUMP%d" % w] = d.clip(lower=0).rolling(w, min_periods=w).sum() / (
            d.abs().rolling(w, min_periods=w).sum() + EPS)
        feats["VMA%d" % w] = v.rolling(w, min_periods=w).mean() / (v + EPS)
        feats["VSTD%d" % w] = v.rolling(w, min_periods=w).std() / (v + EPS)
        dv = v.diff()
        feats["VSUMP%d" % w] = dv.clip(lower=0).rolling(w, min_periods=w).sum() / (
            dv.abs().rolling(w, min_periods=w).sum() + EPS)
    # ---- M4 增强因子（MiniMax M4 交付，2026-12-21，两轮回测筛出 7 个；只追加在末尾，顺序与训练一致）----
    r_pct = c.pct_change()
    # 第一轮 5 个
    disp = c / c.shift(10) - 1.0
    path = r_pct.abs().rolling(10, min_periods=5).sum()
    feats["M4_PATH_EFF"] = (disp / (path + EPS)).clip(-1.0, 1.0)
    damt = np.log(amt.where(amt > 0)).diff()
    feats["M4_PV_CORR"] = r_pct.rolling(20, min_periods=10).corr(damt).clip(-1.0, 1.0)
    signed_amt = np.sign(c.diff()) * amt
    flow = signed_amt.rolling(10, min_periods=5).sum()
    total = amt.rolling(10, min_periods=5).sum()
    feats["M4_AMT_FLOW"] = (flow / (total + EPS)).clip(-1.0, 1.0)
    gap = np.log((o / c.shift(1)).clip(lower=EPS))
    intraday = np.log((c / o).clip(lower=EPS))
    scale_gap = r_pct.rolling(20, min_periods=10).std() * np.sqrt(5.0)
    feats["M4_GAP_SPLIT"] = ((gap.rolling(5).sum() - intraday.rolling(5).sum()) / (scale_gap + EPS)).clip(-5.0, 5.0)
    up_sq = np.sqrt((r_pct.clip(lower=0.0) ** 2).rolling(20, min_periods=10).mean())
    down_sq = np.sqrt((r_pct.clip(upper=0.0) ** 2).rolling(20, min_periods=10).mean())
    feats["M4_DOWNSIDE_ASYM"] = ((down_sq - up_sq) / (down_sq + up_sq + EPS)).clip(-1.0, 1.0)
    # 第二轮 2 个强因子（另有 8 个弱因子未收）
    la = np.log(amt + EPS)
    la_med = la.rolling(60).median()
    la_mad = (la - la_med).abs().rolling(60).mean()
    feats["M4R2_AMT_SURGE"] = ((la - la_med) / (1.4826 * la_mad + EPS)).clip(-5.0, 5.0)
    r_log = np.log(c / c.shift(1))
    r3 = np.log(c / c.shift(3))
    scale3 = r_log.rolling(20).std() * np.sqrt(3) + EPS
    feats["M4R2_EXT_EXHAUST"] = (-(r3 / scale3)).clip(-5.0, 5.0)
    names = list(feats.keys())
    mat = np.empty((len(c), len(names)), dtype="float32")
    for i, k in enumerate(names):
        mat[:, i] = feats[k].to_numpy(dtype="float32", na_value=np.nan)
    mat[:, :] = np.where(np.isfinite(mat), mat, np.nan)
    return mat, names


def feature_names():
    """Return the exact 73-column order without building a matrix."""
    dummy = np.ones(2, dtype="float64")
    _, names = build_features(dummy, dummy, dummy, dummy, dummy, dummy)
    return names


def arrays_from_bars(bars):
    """Convert KlineBar-like objects to adjusted OHLCV/amount arrays.

    KlineBar.volume from Tencent A-share daily data is in lots (手).
    Feature training used shares; amount used raw close * raw volume.
    For forward-adjusted bars, amount / (volume*100) equals adjusted close,
    which is the same VWAP convention as the recovered training script.
    """
    o = np.array([b.open for b in bars], dtype="float64")
    c = np.array([b.close for b in bars], dtype="float64")
    h = np.array([b.high for b in bars], dtype="float64")
    l = np.array([b.low for b in bars], dtype="float64")
    volume_lots = np.array([b.volume for b in bars], dtype="float64")
    v = volume_lots * 100.0
    amt = np.array([b.amount for b in bars], dtype="float64")
    # Older/cached KlineBar objects may not have amount; fall back to close*shares.
    if not np.any(amt > 0):
        amt = c * v
    return o, c, h, l, v, amt


def build_from_bars(bars):
    return build_features(*arrays_from_bars(bars))
