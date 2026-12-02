# -*- coding: utf-8 -*-
"""Alpha158 core-73 feature builder, aligned with the original walk-forward model.

This module is intentionally kept outside the tkinter main program: it needs
numpy/pandas and will be used by the standalone inference engine (P1).

Feature order is identical to the recovered training script:
kbar 9, price 4, rolling 12 * windows (5/10/20/30/60) = 73.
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
