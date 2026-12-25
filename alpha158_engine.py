# -*- coding: utf-8 -*-
"""Alpha158-LGBM low-vol 5 live inference engine for StockPick.

Usage:
  python alpha158_engine.py bootstrap --data data/alpha158_p1_data/alg_main_data.json
  python alpha158_engine.py select --db alpha158_live.sqlite --models alpha158_models.pkl
  python alpha158_engine.py sync --db alpha158_live.sqlite --workers 6
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from alpha158_features import build_features, feature_names  # noqa: E402

UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}
QFQ_PAT = re.compile(r'(_\d{4}_\d{2}_\d{2}):"([0-9.]+)"')
# 150 根：73 因子最多需要 60 根；v2.3.8 的 M4R2_AMT_SURGE 需 60 日 median + 60 日 MAD（共 119 根）才有末值
KEEP_BARS = 150
MIN_BARS = 121
# 每日 sync 拉取/写入的日线根数：必须 > MIN_BARS，给停牌股留余量
FETCH_BARS = 230


def connect(db):
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE IF NOT EXISTS bars(
        code TEXT NOT NULL, date TEXT NOT NULL,
        raw_o REAL, raw_c REAL, raw_h REAL, raw_l REAL, raw_v REAL, raw_amt REAL,
        q_o REAL, q_c REAL, q_h REAL, q_l REAL,
        PRIMARY KEY(code, date))""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_bars_date ON bars(date)")
    con.commit()
    return con


def bootstrap(args):
    con = connect(args.db)
    with open(args.data, encoding="utf-8") as f:
        d = json.load(f)
    n = 0
    for s in d["stocks"]:
        bars = s["bars"][-KEEP_BARS:]
        rows = [(s["code"], b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[8], b[9], b[10], b[11])
                for b in bars]
        con.executemany("INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        n += len(rows)
        if len(s["bars"]) and len(s["bars"]) % 100 == 0:
            pass
    con.commit()
    print(json.dumps({"db": args.db, "stocks": len(d["stocks"]), "bars": n}, ensure_ascii=False))


def _fetch_sina(code):
    raw_url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "CN_MarketData.getKLineData?symbol=%s&scale=240&ma=no&datalen=%d" % (code, FETCH_BARS + 20))
    qfq_url = "https://finance.sina.com.cn/realstock/company/%s/qianfuquan.js?d=%s" % (
        code, time.strftime("%Y-%m-%d"))
    raw = json.loads(urllib.request.urlopen(urllib.request.Request(raw_url, headers=UA), timeout=25)
                     .read().decode("utf-8"))
    qs = urllib.request.urlopen(urllib.request.Request(qfq_url, headers=UA), timeout=25).read().decode("utf-8")
    qmap = {}
    for k, v in QFQ_PAT.findall(qs):
        qmap[k[1:].replace("_", "-")] = float(v)
    rows = []
    for x in raw[-FETCH_BARS:]:
        day = x["day"]
        o, c, h, l, v = float(x["open"]), float(x["close"]), float(x["high"]), float(x["low"]), float(x["volume"])
        qc = qmap.get(day)
        if qc and c > 0:
            fac = qc / c
            qo, qh, ql = o * fac, h * fac, l * fac
        else:
            qo, qc, qh, ql = o, c, h, l
        rows.append((code, day, o, c, h, l, v, c * v, qo, qc, qh, ql))
    return code, rows


def sync(args):
    con = connect(args.db)
    codes = [r[0] for r in con.execute("SELECT DISTINCT code FROM bars ORDER BY code")]
    if args.limit:
        codes = codes[:args.limit]
    errors = []
    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(_fetch_sina, c): c for c in codes}
        for fut in as_completed(futs):
            try:
                code, rows = fut.result()
                con.executemany("INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        # 每 100 只提交一次（逐只 commit 在机械盘/慢盘上 fsync 极慢，同步会被拖到 1 小时以上）
                if done % 100 == 0:
                    con.commit()
            except Exception as e:
                errors.append((futs[fut], repr(e)))
            done += 1
            if done % 100 == 0:
                print("sync", done, "/", len(codes), "errors", len(errors), flush=True)
        con.commit()
    print(json.dumps({"codes": len(codes), "errors": len(errors), "details": errors[-5:]}, ensure_ascii=False))


def _model_for_date(bundle, date):
    blocks = bundle["blocks"]
    chosen = blocks[0]
    for b in blocks:
        if b[0] <= date:
            chosen = b
    return chosen[0], bundle["models"][chosen[0]]


def _is_st_name(name):
    s = str(name or "").upper().replace(" ", "").replace("　", "")
    return "ST" in s


def _load_universe_names(db_path=None):
    """从 mainboard_universe.json 读取 code -> 名称（优先数据目录 / 当前目录 / 脚本目录）。"""
    cands = []
    base = os.path.dirname(os.path.abspath(db_path)) if db_path else ""
    if base:
        cands.append(os.path.join(base, "mainboard_universe.json"))
    cands += [os.path.join(os.getcwd(), "mainboard_universe.json"),
              os.path.join(HERE, "mainboard_universe.json")]
    seen = set()
    for p in cands:
        if not p or p in seen or not os.path.exists(p):
            continue
        seen.add(p)
        try:
            with open(p, encoding="utf-8-sig") as f:
                data = json.load(f)
            rows = data.get("stocks") if isinstance(data, dict) else data
            names = {}
            for s in (rows or []):
                if isinstance(s, dict) and s.get("code"):
                    names[str(s["code"]).lower()] = str(s.get("name") or "")
            if names:
                return names
        except Exception:
            continue
    return {}


def select(args):
    con = connect(args.db)
    with open(args.models, "rb") as f:
        bundle = pickle_load(f)
    last_date = con.execute("SELECT MAX(date) FROM bars").fetchone()[0]
    signal_date = args.date or last_date
    block, model = _model_for_date(bundle, signal_date)
    names = list(bundle["feature_names"])
    exclude_st = bool(getattr(args, "exclude_st", False))
    min_price = max(0.0, float(getattr(args, "min_price", 0.0) or 0.0))
    universe_names = _load_universe_names(args.db)
    rows = []
    for code, in con.execute("SELECT DISTINCT code FROM bars ORDER BY code"):
        stock_name = universe_names.get(str(code).lower(), "")
        if exclude_st and _is_st_name(stock_name):
            continue
        bars = list(con.execute(
            "SELECT date,raw_o,raw_c,raw_h,raw_l,raw_v,raw_amt,q_o,q_c,q_h,q_l "
            "FROM bars WHERE code=? AND date<=? ORDER BY date DESC LIMIT ?",
            (code, signal_date, KEEP_BARS)))
        if len(bars) < MIN_BARS:
            continue
        # 只在信号日当天仍有交易数据的标的参与选股；停牌/退市旧数据不能进入 picks。
        if str(bars[0][0]) != str(signal_date):
            continue
        bars.reverse()
        raw_close_today = float(bars[-1][2] or 0.0)
        if raw_close_today <= 0 or (min_price > 0 and raw_close_today < min_price):
            continue
        b = bars[-1]
        raw_c = np.array([x[2] for x in bars], dtype="float64")
        adj_c = np.array([x[8] for x in bars], dtype="float64")
        factor = np.where(raw_c > 0, adj_c / raw_c, 1.0)
        o = np.array([x[7] for x in bars], dtype="float64")
        c = adj_c
        h = np.array([x[9] for x in bars], dtype="float64")
        l = np.array([x[10] for x in bars], dtype="float64")
        v = np.array([x[5] for x in bars], dtype="float64") * factor
        amt = np.array([x[6] for x in bars], dtype="float64")
        mat, got = build_features(o, c, h, l, v, amt)
        want = list(names)
        # 兼容旧 bundle：bundle 里的 feature_names 是 got 的前缀时只取前 len(want) 列（v2.3.8 起追加了 M4 因子）
        if len(want) > len(got) or list(got[:len(want)]) != want:
            raise RuntimeError("feature order mismatch")
        mat = mat[:, :len(want)]
        if not np.isfinite(mat[-1]).all():
            continue
        rets = np.diff(c[-22:]) / c[-22:-1]
        vol20 = float(np.std(rets) * 100)
        score = float(model.predict(mat[-1:])[0])
        rows.append({"code": code, "name": stock_name, "date": b[0], "score": score, "vol20": vol20,
                     "raw_close": raw_c[-1], "qfq_close": c[-1],
                     "prev_raw_close": raw_c[-2] if len(raw_c) > 1 else 0.0})
    rows.sort(key=lambda x: -x["score"])
    top = rows[:args.top]
    picks = sorted(top, key=lambda x: x["vol20"])[:args.lowvol]
    out = {"signal_date": signal_date, "model_block": block, "universe": len(rows),
           "top": top, "picks": picks}
    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(json.dumps({"out": args.out, "signal_date": signal_date, "universe": len(rows),
                          "picks": [p["code"] for p in picks]}, ensure_ascii=False))
    else:
        print(text)


def pickle_load(f):
    import pickle
    return pickle.load(f)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bootstrap")
    b.add_argument("--db", default=os.path.join(HERE, "alpha158_live.sqlite"))
    b.add_argument("--data", default=os.path.join(HERE, "data", "alpha158_p1_data", "alg_main_data.json"))
    b.set_defaults(func=bootstrap)
    s = sub.add_parser("select")
    s.add_argument("--db", default=os.path.join(HERE, "alpha158_live.sqlite"))
    s.add_argument("--models", default=os.path.join(HERE, "alpha158_models.pkl"))
    s.add_argument("--date", default=None)
    s.add_argument("--top", type=int, default=20)
    s.add_argument("--lowvol", type=int, default=5)
    s.add_argument("--exclude-st", action="store_true", help="过滤名称含 ST / *ST 的股票")
    s.add_argument("--min-price", type=float, default=2.0,
                   help="过滤信号日收盘价低于该价格的股票（默认 2 元，0 关闭）")
    s.add_argument("--out", default=None)
    s.set_defaults(func=select)
    y = sub.add_parser("sync")
    y.add_argument("--db", default=os.path.join(HERE, "alpha158_live.sqlite"))
    y.add_argument("--workers", type=int, default=6)
    y.add_argument("--limit", type=int, default=0)
    y.set_defaults(func=sync)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
