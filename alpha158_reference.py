# -*- coding: utf-8 -*-
"""Frozen copy of the original feature builder used before P0.

Only used by the P0 parity test. Do not change formulas here without changing
the production builder and re-running the parity check.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

WINDOWS = (5, 10, 20, 30, 60)
EPS = 1e-12


def build_features(o, c, h, l, v, amt):
    o = pd.Series(o, dtype="float64")
    c = pd.Series(c, dtype="float64")
    h = pd.Series(h, dtype="float64")
    l = pd.Series(l, dtype="float64")
    v = pd.Series(v, dtype="float64")
    amt = pd.Series(amt, dtype="float64")
    hl = (h - l + EPS)
    vwap = (amt / (v + EPS)).where(v > 0, c)
    feats = {}
    feats["KMID"] = (c - o) / (o + EPS)
    feats["KLEN"] = (h - l) / (o + EPS)
    feats["KMID2"] = (c - o) / hl
    feats["KUP"] = (h - np.maximum(o, c)) / (o + EPS)
    feats["KUP2"] = (h - np.maximum(o, c)) / hl
    feats["KLOW"] = (np.minimum(o, c) - l) / (o + EPS)
    feats["KLOW2"] = (np.minimum(o, c) - l) / hl
    feats["KSFT"] = (2 * c - h - l) / (o + EPS)
    feats["KSFT2"] = (2 * c - h - l) / hl
    feats["OPEN0"] = o / (c + EPS)
    feats["HIGH0"] = h / (c + EPS)
    feats["LOW0"] = l / (c + EPS)
    feats["VWAP0"] = vwap / (c + EPS)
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


def build_from_reference_bars(bars):
    """bars = [date, raw_o, raw_c, raw_h, raw_l, volume, amount, pct,
    qfq_o, qfq_c, qfq_h, qfq_l] exactly as the training dataset.
    """
    raw_c = np.array([b[2] for b in bars], dtype="float64")
    adj_c = np.array([b[9] for b in bars], dtype="float64")
    factor = np.where(raw_c > 0, adj_c / raw_c, 1.0)
    o = np.array([b[8] for b in bars], dtype="float64")
    c = adj_c
    h = np.array([b[10] for b in bars], dtype="float64")
    l = np.array([b[11] for b in bars], dtype="float64")
    v = np.array([b[5] for b in bars], dtype="float64") * factor
    amt = np.array([b[6] for b in bars], dtype="float64")
    return build_features(o, c, h, l, v, amt)
