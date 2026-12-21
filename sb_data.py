# -*- coding: utf-8 -*-
"""行情数据层: 腾讯行情接口、分时数据、代码规范化、搜索与格式化。

保持"只用标准库"的约束, 便于打包成免安装 exe。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import socket
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

# 兜底: urlopen 的 timeout 不覆盖 DNS 解析, 网络抖动时会让取数线程无限挂起
socket.setdefaulttimeout(10.0)

QUOTE_URL = "https://qt.gtimg.cn/q={codes}"
SINA_URL = "https://hq.sinajs.cn/list={codes}"
EAST_URL = ("https://push2.eastmoney.com/api/qt/ulist.np/get"
            "?fltt=2&invt=2&fields={fields}&secids={secids}")
MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={code}&_var=min_data"
KLINE_URL = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
             "?param={code},{period},,,{count},qfq")
# 同一接口的三个入口。web.ifzq 边缘节点会间歇返回 HTTP 501（几分钟自愈），
# 因此按顺序兜底，并把最近一次成功的域名提到最前，避免每次都先撞坏节点。
KLINE_HOSTS = (
    "https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},{period},,,{count},qfq",
    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get"
    "?param={code},{period},,,{count},qfq",
    KLINE_URL,
)
KLINE_HOST_GOOD = ""          # 最近一次成功的 KLINE_HOSTS 成员
KLINE_LAST_ERROR = ""         # 最近一次取数失败的描述(写日志/失败态用)
TICK_URL = ("https://stock.gtimg.cn/data/index.php"
            "?appn=detail&action=data&c={code}&p={page}")
SEARCH_URL = "https://smartbox.gtimg.cn/s3/?q={kw}&t=all"
RELEASES_API = "https://api.github.com/repos/gdy4803-maker/stock-bar/releases?per_page=20"


def version_tuple(text: str) -> tuple[int, int, int]:
    """'v1.3.6' / '1.3.6' -> (1, 3, 6); 非数字段按 0 处理。"""
    parts = []
    for chunk in (text or "").lstrip("vV").split(".")[:3]:
        num = ""
        for ch in chunk:
            if ch.isdigit():
                num += ch
            else:
                break
        parts.append(int(num or 0))
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


def fetch_latest_release(timeout: float = 10.0):
    """查询 GitHub 最新 Release, 返回 {tag, url, size} 或 None(失败静默)。

    用 releases 列表而非 /latest —— 后者不返回"预发布"版本。
    """
    try:
        with urllib.request.urlopen(RELEASES_API, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        best = None
        for rel in (data if isinstance(data, list) else []):
            if rel.get("draft"):
                continue
            tag = str(rel.get("tag_name") or "")
            url = None
            size = 0
            for a in rel.get("assets") or []:
                if str(a.get("name") or "").endswith("-win64.zip"):
                    url = a.get("browser_download_url")
                    size = int(a.get("size") or 0)
                    break
            if tag and url and (best is None or version_tuple(tag) > version_tuple(best["tag"])):
                best = {"tag": tag, "url": url, "size": size}
        return best
    except Exception:
        pass
    return None


def download_file(url: str, dest: str, timeout: float = 60.0, progress=None) -> bool:
    """流式下载到 dest; progress(已下, 总量) 可选。失败返回 False。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            with open(dest, "wb") as f:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress:
                        try:
                            progress(done, total)
                        except Exception:
                            pass
        return os.path.getsize(dest) > 0
    except Exception:
        return False

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Referer": "https://gu.qq.com/",
    "Accept": "*/*",
}
# 新浪行情必须带财经站 Referer, 否则 403
SINA_HEADERS = dict(HEADERS, Referer="https://finance.sina.com.cn")

MARKETS = ("sh", "sz", "bj", "hk", "us")

# 美股搜索源会带交易所后缀：usqqq.oq / usspy.am / usbrk.b.n。
# 行情接口只认 usQQQ（不带后缀），K 线接口反而需要 .OQ/.N/.AM。
_US_EXCHANGE_SUFFIXES = {"oq", "n", "am", "ny", "nasdaq", "nyse", "us"}
_US_KLINE_EXCHANGES = ("OQ", "N", "AM")
_US_KLINE_SUFFIX: dict[str, str] = {}


TYPE_LABEL = {
    "GP-A": "A股", "GP-B": "B股", "ETF": "ETF", "ZS": "指数", "KCB": "科创板",
    "CYS": "创业板", "LOF": "LOF", "FJ": "分级", "QZ": "权证", "HK": "港股",
    "US": "美股", "KZZ": "可转债",
}


# ---------------- 数据结构 ----------------
@dataclass(slots=True)
class Quote:
    code: str
    name: str
    price: float
    prev_close: float
    open: float
    high: float
    low: float
    change: float
    pct: float
    volume: float          # 手
    amount: float          # 万元
    time: str              # YYYYMMDDHHMMSS
    dp: int = 2            # 价格小数位
    is_index: bool = False
    bid1: float = 0.0      # 买一价
    ask1: float = 0.0      # 卖一价
    bid1_vol: float = 0.0  # 买一量(集合竞价时 = 虚拟撮合量)
    ask1_vol: float = 0.0  # 卖一量
    buy_rest: float = 0.0  # 买余量(集合竞价: 撮合后未成交的买单)
    sell_rest: float = 0.0 # 卖余量(集合竞价: 撮合后未成交的卖单)
    bid_prices: list = field(default_factory=list)   # 买一~买五价
    bid_vols: list = field(default_factory=list)     # 买一~买五量(手)
    ask_prices: list = field(default_factory=list)   # 卖一~卖五价
    ask_vols: list = field(default_factory=list)     # 卖一~卖五量(手)
    turnover: float = 0.0      # 换手率 %
    amplitude: float = 0.0     # 振幅 %
    limit_up: float = 0.0      # 涨停价
    limit_down: float = 0.0    # 跌停价
    volume_ratio: float = 0.0  # 量比


@dataclass(slots=True)
class MinuteSeries:
    code: str
    points: list = field(default_factory=list)   # [(HH:MM, price), ...]
    prev_close: float = 0.0
    date: str = ""
    volumes: list = field(default_factory=list)      # 每分钟成交量(手)
    amounts: list = field(default_factory=list)      # 每分钟成交额(元)
    avg_prices: list = field(default_factory=list)   # 每分钟累计均价
    # 交易时段: "a"=A股 9:30-11:30/13:00-15:00(240分) "hk"=港股 9:30-12:00/13:00-16:00(330分)
    #           "us"=美股 9:30-16:00(390分, 点位标签为北京时间, 按相对开盘的分钟数定位)
    session: str = "a"


# 各市场的交易分钟数(分时图 X 轴总长度)
SESSION_MINUTES = {"a": 240, "hk": 330, "us": 390}


def session_of(code: str) -> str:
    code = str(code or "")
    if code.startswith("hk"):
        return "hk"
    if code.startswith("us"):
        return "us"
    return "a"


def _hhmm(t: str) -> int:
    try:
        return int(str(t)[:2]) * 60 + int(str(t)[3:5])
    except (TypeError, ValueError):
        return -1


def minute_pos(t: str, session: str = "a", idx: int = 0, first: str = "") -> int:
    """把一个分时点映射成"交易分钟序"(0..SESSION_MINUTES[session])。

    - A股: 9:30=0, 11:30=120, 午休压缩, 13:00=120, 15:00=240
    - 港股: 9:30=0, 12:00=150, 午休压缩, 13:00=150, 16:00=330
    - 美股: 点位标签是北京时间(冬令 22:30-05:00 / 夏令 21:30-04:00), 不能按钟点映射;
            用"相对第一个点(开盘)经过的分钟数"定位, 夏令时切换自动适应。
    """
    total = SESSION_MINUTES.get(session, 240)
    if session == "us":
        cur, base = _hhmm(t), _hhmm(first or t)
        if cur < 0 or base < 0:
            return 0
        d = (cur - base) % 1440
        return max(0, min(total, d))
    mins = _hhmm(t)
    if mins < 0:
        return 0
    if session == "hk":
        if mins <= 12 * 60:
            return max(0, min(150, mins - (9 * 60 + 30)))
        if mins < 13 * 60:
            return 150
        return max(0, min(total, 150 + mins - 13 * 60))
    if mins <= 11 * 60 + 30:
        return max(0, min(120, mins - (9 * 60 + 30)))
    if mins < 13 * 60:
        return 120
    return max(0, min(total, 120 + mins - 13 * 60))


def session_range(session: str = "a", first_label: str = "") -> tuple:
    """分时图两端的时间文字(实际时区)。

    美股按首个点的北京时间标签推：开盘那一点就是标签时间，收盘 = 开盘 + 390 分钟
    （夏令时 21:30–04:00 / 冬令时 22:30–05:00，自动跟随）。
    """
    if session == "us":
        base = _hhmm(first_label) if first_label else -1
        if base < 0:
            return ("", "")
        end = (base + SESSION_MINUTES["us"]) % 1440
        return ("%02d:%02d" % (base // 60, base % 60), "%02d:%02d" % (end // 60, end % 60))
    if session == "hk":
        return ("09:30", "16:00")
    return ("09:30", "15:00")


def shift_hhmm(base: str, minutes: int) -> str:
    """从某个 HH:MM 起偏移若干分钟(跨午夜取模), 用于美股按北京时间标刻度。"""
    m0 = _hhmm(base)
    if m0 < 0:
        return ""
    m = (m0 + int(minutes)) % 1440
    return "%02d:%02d" % (m // 60, m % 60)


def pos_to_hhmm(pos: int, session: str = "a") -> str:
    pos = int(pos)
    if session == "hk":
        mins = (9 * 60 + 30 + pos) if pos <= 150 else (13 * 60 + pos - 150)
    elif session == "us":
        mins = 9 * 60 + 30 + pos
    else:
        mins = (9 * 60 + 30 + pos) if pos <= 120 else (13 * 60 + pos - 120)
    mins %= 1440
    return "%02d:%02d" % (mins // 60, mins % 60)


@dataclass(slots=True)
class KlineBar:
    date: str
    open: float
    close: float
    high: float
    low: float
    volume: float          # 腾讯 A 股日线为手；Alpha158 引擎会按 100 股/手换算
    amount: float = 0.0    # 成交额(元)；接口不带时按 close*volume*100 估算


@dataclass(slots=True)
class Tick:
    seq: int
    time: str
    price: float
    change: float
    volume: float      # 手
    amount: float      # 元
    side: str          # B 买 / S 卖 / M 中性


@dataclass(slots=True)
class Symbol:
    code: str
    name: str
    kind: str = ""

    @property
    def kind_label(self) -> str:
        return TYPE_LABEL.get(self.kind, self.kind or "")


# ---------------- 代码规范化 ----------------
def _normalize_us(raw: str) -> str:
    """把美股代码统一为腾讯行情用的 usTICKER 形式。

    QQQ / usqqq / usqqq.oq / QQQ.OQ      -> usQQQ
    BRK.B / usBRK.B / usbrk.b.n          -> usBRK.B
    交易所后缀只去掉最后一段，类别后缀（BRK.B 的 .B）保留。
    """
    body = str(raw or "").strip().lower().replace(" ", "")
    if body.startswith("us"):
        body = body[2:]
    body = body.strip("$")
    if not body:
        return ""
    parts = [p for p in body.split(".") if p]
    if not parts:
        return ""
    if len(parts) >= 2 and parts[-1] in _US_EXCHANGE_SUFFIXES:
        parts.pop()
    ticker = ".".join(parts).upper()
    if not ticker or not re.fullmatch(r"[A-Z0-9]+(?:[.\-][A-Z0-9]+)*", ticker):
        return ""
    return "us" + ticker


def normalize_code(raw: str, as_index: bool = False) -> str:
    """统一代码：A 股补市场前缀，美股去交易所后缀并补 us。

    规则:
      6/5 -> sh (沪市主板/科创板/ETF),  0/3/1 -> sz (深市/创业板/ETF),
      4/8 -> bj (北交所),  9 -> bj (北交所指数)
      usQQQ / QQQ / usqqq.oq -> usQQQ；BRK.B / usbrk.b.n -> usBRK.B
      as_index=True: 000xxx -> sh, 399xxx -> sz, 899xxx -> bj
    """
    raw = str(raw or "").strip().lower().replace(" ", "")
    if not raw:
        return ""
    if raw.startswith("us") and len(raw) > 2:
        return _normalize_us(raw)
    if raw[:2] in ("sh", "sz", "bj", "hk") and len(raw) > 2:
        return raw
    if not raw.isdigit():
        # 不带前缀的字母代码按美股处理：QQQ、AAPL、BRK.B。
        if re.fullmatch(r"[a-z0-9]+(?:[.\-][a-z0-9]+)*", raw) and any(c.isalpha() for c in raw):
            return _normalize_us(raw)
        return raw
    if as_index:
        if raw.startswith("000"):
            return "sh" + raw
        if raw.startswith(("399", "899")):
            return ("bj" if raw.startswith("899") else "sz") + raw
    if raw.startswith(("6", "5")):
        return "sh" + raw
    if raw.startswith(("0", "3", "1")):
        return "sz" + raw
    if raw.startswith(("4", "8", "9")):
        return "bj" + raw
    return raw


def is_index_code(code: str) -> bool:
    """粗判指数(仅用于缺少上下文时); 精确判断请用 Quote.is_index。"""
    code = (code or "").lower()
    num = code[2:]
    return (code.startswith("sh") and num.startswith("000")) or \
           (code.startswith("sz") and num.startswith("399")) or \
           (code.startswith("bj") and num.startswith("899"))


def market_label(code: str, is_index: bool = False) -> str:
    if is_index:
        return "指数"
    prefix = (code or "")[:2]
    return {"sh": "沪市", "sz": "深市", "bj": "北交所", "hk": "港股", "us": "美股"}.get(prefix, "")


def code_digits(code: str) -> str:
    code = code or ""
    return code[2:] if code[:2] in MARKETS else code


# ---------------- 拉取行情 ----------------
def _to_float(value: str, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _round2(v: float) -> float:
    return round(v + 0.0, 2)


# ---------------- 模拟盘: 交易费用与持仓推导 ----------------
DEFAULT_FEES = {
    "stock_rate": 0.00009,   # 股票佣金费率: 万0.9
    "stock_min": 5.0,        # 股票佣金起收(元)
    "fund_rate": 0.00006,    # ETF/场内基金佣金: 万0.6
    "fund_min": 0.1,         # ETF 起收(元)
    "stamp_rate": 0.0005,    # 卖出印花税: 万5(仅股票)
}


def is_fund(code: str) -> bool:
    """ETF / LOF 等场内基金(按代码段判断)。

    上交所: 50(封基/LOF) 51(ETF/LOF) 52(ETF 新段, 如 520920) 56(ETF) 58(LOF)
    深交所: 15(基金/ETF) 16(LOF) 18(封基)
    """
    c = code[2:] if len(code) > 2 else code
    return c.startswith(("50", "51", "52", "56", "58", "15", "16", "18"))


def trade_fee(code: str, side: str, price: float, lots: int, fees=None) -> float:
    """估算交易费用(元) = 佣金(按品种费率/起收) + 卖出印花税(仅股票)。

    fees 可覆盖默认费率: stock_rate/stock_min/fund_rate/fund_min/stamp_rate。
    """
    f = dict(DEFAULT_FEES)
    if isinstance(fees, dict):
        for k in DEFAULT_FEES:
            try:
                if k in fees:
                    f[k] = float(fees[k])
            except (TypeError, ValueError):
                pass
    try:
        amount = float(price) * int(lots) * 100.0
    except (TypeError, ValueError):
        return 0.0
    if amount <= 0:
        return 0.0
    if is_fund(code):
        fee = max(amount * f["fund_rate"], f["fund_min"])
    else:
        fee = max(amount * f["stock_rate"], f["stock_min"])
        if side == "sell":
            fee += amount * f["stamp_rate"]
    return round(fee, 2)


@dataclass(slots=True)
class Position:
    lots: int = 0            # 当前持仓(手)
    avg_cost: float = 0.0    # 平均成本(元), 0 表示成本未知
    realized: float = 0.0    # 已实现盈亏(元, 历史累计)
    buy_amount: float = 0.0  # 累计买入金额
    sell_amount: float = 0.0 # 累计卖出金额
    fees: float = 0.0        # 累计费用


def position_of(trades):
    """平均成本法推导持仓, 返回 (Position, rows)。

    买入: 费用计入成本; 卖出: 按当时均价结算已实现盈亏, 均价不变。
    rows 与 trades 等长, 每项 {"lots_after","avg_after","pnl"}。
    """
    pos = Position()
    rows = []
    for t in trades or []:
        rec = {"lots_after": pos.lots, "avg_after": pos.avg_cost, "pnl": None}
        if isinstance(t, dict):
            side = t.get("side")
            try:
                price = float(t.get("price") or 0)
                lots = int(t.get("lots") or 0)
                fee = float(t.get("fee") or 0)
            except (TypeError, ValueError):
                price, lots, fee = 0.0, 0, 0.0
            if lots > 0 and side == "buy":
                prev_shares = pos.lots * 100
                pos.lots += lots
                pos.fees += fee
                if price > 0:
                    pos.buy_amount += price * lots * 100.0
                    new_shares = pos.lots * 100
                    pos.avg_cost = ((prev_shares * pos.avg_cost
                                     + price * lots * 100.0 + fee) / new_shares
                                    if new_shares else 0.0)
            elif lots > 0 and side == "sell":
                sell_lots = min(lots, pos.lots)
                if sell_lots > 0:
                    pos.sell_amount += price * sell_lots * 100.0
                    pos.fees += fee
                    rec["pnl"] = ((price - pos.avg_cost) * sell_lots * 100.0 - fee
                                  if pos.avg_cost > 0 else 0.0)
                    pos.realized += rec["pnl"]
                    pos.lots -= sell_lots
        rec["lots_after"] = pos.lots
        rec["avg_after"] = pos.avg_cost
        rows.append(rec)
    return pos, rows


def day_pnl_of(trades, price: float, prev_close: float, today: str = "",
               quote_time: str = "") -> float:
    """今日盈亏(元) —— 每一份股数都有"参考价", 离场/持有都结算:

    参考价: 昨日就有的股数 → 昨收; 今天买入的股数 → 买入价
    结算价: 今天卖出的股数 → 卖出价; 现在还持有的股数 → 现价

    今日成交按时间顺序 FIFO: 卖出先消耗最老的份额并按其参考价当场结算,
    所以"买入后卖出""清仓"当天同样有今日盈亏。超卖部分忽略(与持仓推导一致)。

    quote_time(YYYYMMDDHHMMSS): 行情时间戳; 若不是当天的行情(9 点前接口给的
    还是昨天的数据)则今日盈亏记 0 —— 否则昨天的涨跌会被算进今天。
    """
    today = today or _dt.date.today().isoformat()
    if quote_time and str(quote_time)[:8] != today.replace("-", ""):
        return 0.0
    items = [t for t in (trades or []) if isinstance(t, dict)]
    # 1) 今日之前的成交 -> 昨收时的持仓, 作为"老仓"份额(参考价=昨收)
    prior = [t for t in items if str(t.get("time", ""))[:10] < today]
    prior_pos, _ = position_of(prior)
    tranches: list[list[float]] = []
    if prior_pos.lots > 0 and prev_close > 0:
        tranches.append([float(prior_pos.lots * 100), float(prev_close)])
    # 2) 今日成交: 买=追加份额(参考价=买价), 卖=FIFO 消耗并当场结算
    day = [t for t in items if str(t.get("time", ""))[:10] == today]
    day.sort(key=lambda t: str(t.get("time", "")))
    pnl = 0.0
    for t in day:
        try:
            tp = float(t.get("price") or 0)
            shares = float(int(t.get("lots") or 0) * 100)
        except (TypeError, ValueError):
            continue
        if shares <= 0 or tp <= 0:
            continue
        side = t.get("side")
        if side == "buy":
            tranches.append([shares, tp])
        elif side == "sell":
            remain = shares
            while remain > 0 and tranches:
                tr = tranches[0]
                take = min(remain, tr[0])
                pnl += (tp - tr[1]) * take      # 卖出价 - 该份额的参考价
                tr[0] -= take
                remain -= take
                if tr[0] <= 1e-9:
                    tranches.pop(0)
    # 3) 剩余份额用现价结算
    for shares, ref in tranches:
        if shares > 0 and price > 0:
            pnl += (price - ref) * shares
    return pnl


def day_base_of(trades, prev_close: float, today: str = "") -> float:
    """今日盈亏的"基数"(元) —— 与 day_pnl_of 同一套分批口径:

    老仓份额按昨收、今日买入份额按买价; 卖出消耗掉的份额也按其参考价计入基数。
    今日涨幅 = day_pnl_of(...) / day_base_of(...) × 100 —— 这样"今日买入有亏损"时
    金额与涨幅两种显示才对得上(此前涨幅全按昨收算, 与金额口径不一致)。
    """
    today = today or _dt.date.today().isoformat()
    items = [t for t in (trades or []) if isinstance(t, dict)]
    prior = [t for t in items if str(t.get("time", ""))[:10] < today]
    prior_pos, _ = position_of(prior)
    tranches: list[list[float]] = []
    if prior_pos.lots > 0 and prev_close > 0:
        tranches.append([float(prior_pos.lots * 100), float(prev_close)])
    day = [t for t in items if str(t.get("time", ""))[:10] == today]
    day.sort(key=lambda t: str(t.get("time", "")))
    base = 0.0
    for t in day:
        try:
            tp = float(t.get("price") or 0)
            shares = float(int(t.get("lots") or 0) * 100)
        except (TypeError, ValueError):
            continue
        if shares <= 0 or tp <= 0:
            continue
        if t.get("side") == "buy":
            tranches.append([shares, tp])
        elif t.get("side") == "sell":
            remain = shares
            while remain > 0 and tranches:
                tr = tranches[0]
                take = min(remain, tr[0])
                base += tr[1] * take           # 卖出消耗份额的参考价基数
                tr[0] -= take
                remain -= take
                if tr[0] <= 1e-9:
                    tranches.pop(0)
    for shares, ref in tranches:
        base += ref * shares                   # 仍持有份额的参考价基数
    return base


def sold_today(trades, today: str = "") -> bool:
    """今天是否有卖出成交(用于识别"今日清仓", 今天清仓的仍计入今日盈亏)。"""
    today = today or _dt.date.today().isoformat()
    for t in (trades or []):
        if not isinstance(t, dict) or t.get("side") != "sell":
            continue
        if str(t.get("time", ""))[:10] == today:
            try:
                if int(t.get("lots") or 0) > 0:
                    return True
            except (TypeError, ValueError):
                continue
    return False


def _quote_date(q) -> str:
    """从腾讯/新浪的行情时间中提取 YYYYMMDD。

    A 股为 ``20261124140211``，港股/美股则可能是
    ``2026/11/24 13:47:08`` 或 ``2026-11-23 16:00:01``。
    """
    digits = "".join(ch for ch in str(getattr(q, "time", "") or "") if ch.isdigit())
    return digits[:8] if len(digits) >= 8 else ""


def quote_is_today(q, today: str = "") -> bool:
    """行情是否为当天数据。

    A 股开盘前接口仍返回昨日行情，需按日期归零；港股/美股的 ``time``
    带日期分隔符，且美股交易日与本地日历可能错位，不能再用
    ``time[:8]`` 直接比较，否则涨跌幅会被全部判成 0%。
    """
    date = _quote_date(q)
    if not date:
        return False
    code = str(getattr(q, "code", "") or "").lower()
    if code[:2] in ("hk", "us"):
        # 海外行情以行情源日期为准；只要时间字段可解析就视为有效，
        # 避免美股盘后/本地日期不同导致涨跌幅恒为 0。
        return True
    today = "".join(ch for ch in
                    (today or _dt.date.today().isoformat()) if ch.isdigit())[:8]
    return date == today


def today_pct(q):
    """今日涨跌幅(%): A 股行情不是当天的(9 点前)按 0 计 —— 与今日盈亏口径一致,
    避免"今日盈亏 0 但涨幅是昨天的"这种不一致；港股/美股按行情源涨幅显示。"""
    if q is None:
        return None
    if not quote_is_today(q):
        return 0.0
    return q.pct


def _price_dp(raw: str) -> int:
    raw = (raw or "").strip()
    if "." in raw:
        return max(0, min(3, len(raw.split(".", 1)[1])))
    return 2


def _fetch_tencent(codes, index_set, timeout: float) -> dict[str, Quote]:
    """腾讯行情(主源): 批量、稳定, 更新节奏约 1~3s。"""
    url = QUOTE_URL.format(codes=",".join(codes))
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    text = raw.decode("gbk", errors="replace")

    result: dict[str, Quote] = {}
    for line in text.strip().split(";"):
        line = line.strip()
        if not line or "=" not in line:
            continue
        var, _, payload = line.partition("=")
        code = var.strip()
        if code.startswith("v_"):
            code = code[2:]
        payload = payload.strip().strip('"')
        fields = payload.split("~")
        if len(fields) < 38 or not fields[1]:
            continue
        try:
            price_raw = fields[3] or "0"
            price = _to_float(fields[3])
            prev = _to_float(fields[4])
            if price <= 0 or prev <= 0:
                # 集合竞价/停牌时常返回 0 价或空价: 丢弃, 保留上一次有效行情
                # (否则会出现 (0-昨收)/昨收 = -100% 的假跌幅)
                continue
            result[code] = Quote(
                code=code,
                name=fields[1],
                price=price,
                prev_close=prev,
                open=_to_float(fields[5]),
                high=_to_float(fields[33]),
                low=_to_float(fields[34]),
                change=_to_float(fields[31]),
                pct=_to_float(fields[32]),
                volume=_to_float(fields[36]),
                amount=_to_float(fields[37]),
                time=fields[30],
                dp=_price_dp(price_raw),
                is_index=code in index_set,
                bid1=_to_float(fields[9]) if len(fields) > 9 else 0.0,
                ask1=_to_float(fields[19]) if len(fields) > 19 else 0.0,
                bid1_vol=_to_float(fields[10]) if len(fields) > 20 else 0.0,
                ask1_vol=_to_float(fields[20]) if len(fields) > 20 else 0.0,
                buy_rest=_to_float(fields[12]) if len(fields) > 22 else 0.0,
                sell_rest=_to_float(fields[22]) if len(fields) > 22 else 0.0,
                bid_prices=[_to_float(fields[i]) if len(fields) > i else 0.0
                            for i in (9, 11, 13, 15, 17)],
                bid_vols=[_to_float(fields[i]) if len(fields) > i else 0.0
                          for i in (10, 12, 14, 16, 18)],
                ask_prices=[_to_float(fields[i]) if len(fields) > i else 0.0
                            for i in (19, 21, 23, 25, 27)],
                ask_vols=[_to_float(fields[i]) if len(fields) > i else 0.0
                          for i in (20, 22, 24, 26, 28)],
                turnover=_to_float(fields[38]) if len(fields) > 38 else 0.0,
                amplitude=_to_float(fields[43]) if len(fields) > 43 else 0.0,
                limit_up=_to_float(fields[47]) if len(fields) > 47 else 0.0,
                limit_down=_to_float(fields[48]) if len(fields) > 48 else 0.0,
                volume_ratio=_to_float(fields[49]) if len(fields) > 49 else 0.0,
            )
        except (IndexError, ValueError):
            continue
    return result


def _fetch_sina(codes, index_set, timeout: float) -> dict[str, Quote]:
    """新浪行情(副源): A股全覆盖, 与腾讯互有先后 —— 合并后能比任一单源更快看到新价。

    字段: 0名称 1今开 2昨收 3最新 4最高 5最低 ... 8成交量(股) 9成交额(元) 30日期 31时间
    """
    codes = [c for c in codes if c[:2] in ("sh", "sz", "bj")]
    if not codes:
        return {}
    url = SINA_URL.format(codes=",".join(codes))
    req = urllib.request.Request(url, headers=SINA_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("gbk", errors="replace")

    result: dict[str, Quote] = {}
    for line in text.strip().splitlines():
        line = line.strip().rstrip(";")
        if not line or "=" not in line:
            continue
        var, _, payload = line.partition("=")
        code = var.strip()
        if code.startswith("var "):
            code = code[4:].strip()
        if code.startswith("hq_str_"):
            code = code[len("hq_str_"):]
        f = payload.strip().strip('"').split(",")
        if len(f) < 32 or not f[0]:
            continue
        try:
            price_raw = f[3] or "0"
            price = _to_float(f[3])
            prev = _to_float(f[2])
            if price <= 0 or prev <= 0:
                # 集合竞价/停牌时常返回 0 价或空价: 丢弃, 保留上一次有效行情
                # (否则 (0-昨收)/昨收 会算出 -100% 的假跌幅)
                continue
            stamp = (f[30].replace("-", "") + f[31].replace(":", ""))[:14]
            result[code] = Quote(
                code=code,
                name=f[0],
                price=price,
                prev_close=prev,
                open=_to_float(f[1]),
                high=_to_float(f[4]),
                low=_to_float(f[5]),
                change=_round2(price - prev),
                pct=_round2((price / prev - 1) * 100),
                volume=_to_float(f[8]) / 100.0,        # 股 -> 手(对齐腾讯)
                amount=_to_float(f[9]) / 10000.0,      # 元 -> 万元(对齐腾讯)
                time=stamp,
                dp=_price_dp(price_raw),
                is_index=code in index_set,
            )
        except (IndexError, ValueError, ZeroDivisionError):
            continue
    return result


def _fetch_eastmoney(codes, index_set, timeout: float) -> dict[str, Quote]:
    """东方财富源(第三源)——腾讯/新浪全挂时兜底接管。

    字段(实测校准): f2=现价 f3=涨跌% f4=涨跌额 f5=量(手) f6=额(元)
    f12=代码 f13=市场 f14=名称 f15=高 f16=低 f17=开 f18=昨收
    """
    if not codes:
        return {}
    def _secid(c: str) -> list[str]:
        if c.startswith("sh"):
            return ["1." + c[2:]]
        if c.startswith(("sz", "bj")):
            return ["0." + c[2:]]
        if c.startswith("hk"):
            return ["116." + c[2:]]
        if c.startswith("us"):
            # 东财美股按交易所分区：105 纳指、106 纽交所、107 美交所。
            return [m + "." + c[2:] for m in ("105", "106", "107")]
        return []

    secid_list = []
    for c in codes:
        secid_list.extend(_secid(c))
    secids = ",".join(secid_list)
    fields = "f2,f3,f4,f5,f6,f12,f13,f14,f15,f16,f17,f18"
    url = EAST_URL.format(fields=fields, secids=secids)
    req = urllib.request.Request(url, headers={
        "User-Agent": HEADERS["User-Agent"], "Referer": "https://quote.eastmoney.com/"})
    raw = None
    last_exc: Exception | None = None
    for attempt in range(3):                 # 东财偶发拒连/限流: 退避重试
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            break
        except Exception as exc:
            last_exc = exc
            import time as _t
            _t.sleep(0.6 * (attempt + 1))
    if raw is None:
        raise last_exc if last_exc else RuntimeError("东财无响应")
    payload = json.loads(raw.decode("utf-8", "replace"))
    rows = ((payload.get("data") or {}).get("diff")) or []
    by_num = {c[2:].upper(): c for c in codes}
    now = _dt.datetime.now().strftime("%Y%m%d%H%M%S")
    out: dict[str, Quote] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        num = str(r.get("f12") or "").upper()
        code = by_num.get(num)
        if not code:
            continue
        price_raw = str(r.get("f2") or "")
        price = _to_float(price_raw)
        prev = _to_float(r.get("f18"))
        if price <= 0 or prev <= 0:
            continue
        out[code] = Quote(
            code=code,
            name=str(r.get("f14") or code),
            price=price,
            prev_close=prev,
            open=_to_float(r.get("f17")),
            high=_to_float(r.get("f15")),
            low=_to_float(r.get("f16")),
            change=_to_float(r.get("f4")),
            pct=_to_float(r.get("f3")),
            volume=_to_float(r.get("f5")),          # 手
            amount=_to_float(r.get("f6")) / 10000.0,  # 元 -> 万元
            time=now,
            dp=_price_dp(price_raw),
            is_index=code in index_set,
        )
    return out


def fetch_quotes(codes, index_codes=(), timeout: float = 6.0) -> dict[str, Quote]:
    """批量拉取实时行情, 返回 {code: Quote}。网络/解析异常会向上抛出。

    腾讯 + 新浪双源并发, 按行情时间戳取更新的那条 ——
    交易所 L1 快照约 3s 一拍, 两源刷新相位不同, 合并后比任一单源更快看到新价。
    两源都失败时用东方财富兜底(第三源)。
    """
    codes = [normalize_code(c) for c in codes if c]
    if not codes:
        return {}
    index_set = {normalize_code(c) for c in (index_codes or ()) if c}

    from concurrent.futures import ThreadPoolExecutor
    tencent: dict[str, Quote] = {}
    sina: dict[str, Quote] = {}
    errors: list[Exception] = []
    pool = ThreadPoolExecutor(max_workers=2)
    try:
        f_qq = pool.submit(_fetch_tencent, codes, index_set, timeout)
        f_sn = pool.submit(_fetch_sina, codes, index_set, timeout)
        for fut, name, key in ((f_qq, "腾讯", "tencent"), (f_sn, "新浪", "sina")):
            try:
                data = fut.result(timeout=timeout + 2.0)   # 有界等待: 单源卡死不拖垮整体
            except Exception as exc:      # 单源失败/超时不影响另一源
                errors.append(exc if isinstance(exc, Exception) else RuntimeError(name))
                continue
            if key == "tencent":
                tencent = data
            else:
                sina = data
    finally:
        # 不等挂住的线程: 立刻返回, 让上层继续用已有数据
        pool.shutdown(wait=False, cancel_futures=True)
    if not tencent and not sina:
        # 第三源兜底: 东财(主源全挂时接管, 保证行情不断)
        try:
            east = _fetch_eastmoney(codes, index_set, timeout)
        except Exception as exc:
            errors.append(exc if isinstance(exc, Exception) else RuntimeError("东财"))
            raise errors[0] if errors else RuntimeError("行情源无数据")
        if not east:
            raise errors[0] if errors else RuntimeError("行情源无数据")
        return east

    merged = dict(tencent)
    for code, q in sina.items():
        cur = merged.get(code)
        # 时间戳(YYYYMMDDHHMMSS)字典序即时间序; 相同则保留腾讯
        if cur is None or str(q.time) > str(cur.time):
            if cur is not None:
                # 新浪源不带五档盘口: 沿用腾讯的买一/卖一(否则盘口会变 0)
                if q.bid1 <= 0 and cur.bid1 > 0:
                    q.bid1, q.ask1 = cur.bid1, cur.ask1
                if q.bid1_vol <= 0 and cur.bid1_vol > 0:
                    q.bid1_vol, q.ask1_vol = cur.bid1_vol, cur.ask1_vol
                    q.buy_rest, q.sell_rest = cur.buy_rest, cur.sell_rest
                # 新浪只有买一/卖一: 五档与换手/振幅等指标沿用腾讯
                if not q.bid_prices and cur.bid_prices:
                    q.bid_prices, q.bid_vols = cur.bid_prices, cur.bid_vols
                    q.ask_prices, q.ask_vols = cur.ask_prices, cur.ask_vols
                if q.turnover <= 0:
                    q.turnover = cur.turnover
                if q.amplitude <= 0:
                    q.amplitude = cur.amplitude
                if q.limit_up <= 0:
                    q.limit_up, q.limit_down = cur.limit_up, cur.limit_down
                if q.volume_ratio <= 0:
                    q.volume_ratio = cur.volume_ratio
            merged[code] = q
    return merged


# ---------------- 分时 ----------------
def fetch_minutes(code: str, timeout: float = 4.0) -> MinuteSeries | None:
    """拉取当日分时数据; 失败返回 None。"""
    code = normalize_code(code)
    if not code:
        return None
    url = MINUTE_URL.format(code=code)
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    text = raw.decode("utf-8", errors="replace")
    start = text.find("{")
    if start < 0:
        return None
    # 接口可能带 var 前缀 / 尾随分号, 用 JSONDecoder 只取第一个对象
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return None
    node = (obj.get("data") or {}).get(code)
    if not isinstance(node, dict):
        return None
    inner = node.get("data") or {}
    rows = inner.get("data") or []
    points = []
    cum_vols = []
    cum_amts = []
    for row in rows:
        parts = str(row).split()
        if len(parts) < 2:
            continue
        label = parts[0]
        try:
            price = float(parts[1])
        except ValueError:
            continue
        if len(label) == 4 and label.isdigit():
            label = label[:2] + ":" + label[2:]
        points.append((label, price))
        cum_vols.append(_to_float(parts[2]) if len(parts) > 2 else 0.0)
        cum_amts.append(_to_float(parts[3]) if len(parts) > 3 else 0.0)
    prev_close = 0.0
    try:
        qt = node.get("qt", {}).get(code) or []
        if len(qt) > 4:
            prev_close = _to_float(qt[4])
    except Exception:
        prev_close = 0.0
    if not points:
        return None

    # 接口给的是"累计成交量/累计成交额", 差分得到每分钟量; 均价用累计额/累计量
    volumes, amounts = [], []
    for i, cv in enumerate(cum_vols):
        prev_cv = cum_vols[i - 1] if i else 0.0
        volumes.append(max(0.0, cv - prev_cv))
        prev_amt = cum_amts[i - 1] if i else 0.0
        amounts.append(max(0.0, cum_amts[i] - prev_amt) if cum_amts else 0.0)
    avg_prices = []
    run_pv = run_v = 0.0
    for i, cv in enumerate(cum_vols):
        p = points[i][1]
        v = volumes[i]
        run_pv += p * v
        run_v += v
        vwap = 0.0
        if cum_amts and cv > 0:
            vwap = cum_amts[i] / (cv * 100.0)
        # 指数/异常单位时 vwap 会明显偏离点位, 回落到成交量加权均价
        if vwap > 0 and p > 0 and 0.4 <= vwap / p <= 2.5:
            avg_prices.append(vwap)
        elif run_v > 0:
            avg_prices.append(run_pv / run_v)
        else:
            avg_prices.append(sum(x[1] for x in points[:i + 1]) / (i + 1))
    session = session_of(code)
    if session == "us" and len(points) < 5:
        # 腾讯普通 minute 接口对美股只给 1 个点(收盘价), 分时图会只剩一个点。
        # 先走腾讯专门的 usMinute 接口(美东 09:30–16:00 完整 391 点, 带夏/冬令时标记),
        # 失败再退东财分时; 两个都失败时保留腾讯的 1 个点以免空白。
        for fetcher in (_fetch_minutes_tx_us, _fetch_minutes_em_us):
            try:
                em = fetcher(code, timeout)
            except Exception:
                em = None
            if em is not None:
                return em
    return MinuteSeries(code=code, points=points, prev_close=prev_close,
                        date=str(inner.get("date") or ""),
                        volumes=volumes, amounts=amounts, avg_prices=avg_prices,
                        session=session)


def _nth_sunday(year: int, month: int, n: int):
    """某年某月的第 n 个周日(1-based)。"""
    import datetime as _dt
    d = _dt.date(year, month, 1)
    d += _dt.timedelta(days=(6 - d.weekday()) % 7)      # 本月第一个周日
    return d + _dt.timedelta(weeks=n - 1)


def _us_et_offset(season_hint="", date_str="") -> int:
    """美东 -> 北京 的小时差: 冬令时(EST) 13 小时, 夏令时(EDT) 12 小时。"""
    hint = str(season_hint or "").lower()
    if "summer" in hint or "edt" in hint:
        return 12
    if "winter" in hint or "est" in hint:
        return 13
    import datetime as _dt
    try:
        d = _dt.datetime.strptime(str(date_str), "%Y%m%d").date()
    except (TypeError, ValueError):
        d = _dt.date.today()
    # 美国夏令时: 3 月第二个周日 ~ 11 月第一个周日
    return 12 if _nth_sunday(d.year, 3, 2) <= d < _nth_sunday(d.year, 11, 1) else 13


def _fetch_minutes_tx_us(code: str, timeout: float = 5.0) -> MinuteSeries | None:
    """腾讯美股分时: data.usQQQ.data.data = ["0930 666.85 1589895", ...] (美东时间, 累计量)。
    转成北京时间标签后返回, 横轴仍按 390 分钟定位。"""
    url = "https://web.ifzq.gtimg.cn/appstock/app/usMinute/query?code=%s" % code
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            obj = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None
    node = ((obj or {}).get("data") or {}).get(code) or {}
    rows = ((node.get("data") or {}).get("data")) or []
    if len(rows) < 5:
        return None
    qt = node.get("qt") or {}
    season = None
    try:
        seasons = qt.get("v_usSeason") or []
        for tok in seasons:                      # ["summer^20260308", "winter^20261101", "winter", ...]
            if isinstance(tok, str) and "^" not in tok and tok:
                season = tok
    except Exception:
        season = None
    if not season:
        season = (node.get("pandata") or {}).get("season")
    date = str((node.get("data") or {}).get("date") or "").replace("-", "")
    off = _us_et_offset(season, date)
    points, vols, amts, avg_prices = [], [], [], []
    run_v, run_a = 0.0, 0.0
    prev_cum = 0.0
    for row in rows:
        parts = str(row).split()
        if len(parts) < 2:
            continue
        hm = parts[0].strip()
        if len(hm) < 4 or not hm.isdigit():
            continue
        try:
            price = float(parts[1])
            cum = float(parts[2]) if len(parts) > 2 else 0.0
        except ValueError:
            continue
        et_min = int(hm[:2]) * 60 + int(hm[2:4])
        bj = (et_min + off * 60) % 1440           # 美东 -> 北京时间
        points.append(("%02d:%02d" % (bj // 60, bj % 60), price))
        step = max(0.0, cum - prev_cum)           # 接口第三列是当日累计成交量
        prev_cum = cum
        run_v += step
        step_amt = step * price
        run_a += step_amt
        vols.append(step)
        amts.append(step_amt)
        avg_prices.append(run_a / run_v if run_v > 0 else price)
    if len(points) < 5:
        return None
    arr = qt.get(code) or []
    try:
        prev_close = float(arr[4]) if len(arr) > 4 and arr[4] else 0.0
    except (TypeError, ValueError):
        prev_close = 0.0
    date = str((node.get("data") or {}).get("date") or "").replace("-", "")
    return MinuteSeries(code=code, points=points, prev_close=prev_close, date=date,
                        volumes=vols, amounts=amts, avg_prices=avg_prices, session="us")


# 东财分时接口: 多个域名轮询, 单个域名经常直接断开连接
_EM_TREND_HOSTS = ("18.push2his.eastmoney.com", "91.push2his.eastmoney.com",
                  "push2his.eastmoney.com")
_EM_US_MARKET = {"OQ": "105", "AM": "107", "N": "106"}   # 腾讯交易所后缀 -> 东财市场前缀
_EM_US_SECID: dict[str, str] = {}


def _em_us_candidates(code: str) -> list[str]:
    sym = code[2:] if code.lower().startswith("us") else code
    out = []
    cached = _EM_US_SECID.get(code)
    if cached:
        out.append(cached)
    suffix = _US_KLINE_SUFFIX.get(code)
    markets = ([_EM_US_MARKET[suffix]] if suffix in _EM_US_MARKET else []) + ["105", "106", "107"]
    for m in markets:
        secid = "%s.%s" % (m, sym)
        if secid not in out:
            out.append(secid)
    return out


def _fetch_minutes_em_us(code: str, timeout: float = 4.0) -> MinuteSeries | None:
    sym = code[2:]
    headers = dict(HEADERS)
    headers["Referer"] = "https://quote.eastmoney.com/"
    fields = ("fields1=f1,f2,f3,f4,f5,f6,f7,f8&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
              "&iscr=0&ndays=1&ut=fa5fd1943c7b386f172d6893dbfba10b")
    for secid in _em_us_candidates(code):
        for host in _EM_TREND_HOSTS:
            url = "https://%s/api/qt/stock/trends2/get?secid=%s&%s" % (host, secid, fields)
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    obj = json.loads(resp.read().decode("utf-8", errors="replace"))
            except Exception:
                continue
            data = obj.get("data") if isinstance(obj, dict) else None
            rows = (data or {}).get("trends") or []
            if len(rows) < 5:
                continue
            points, cum_vols, cum_amts = [], [], []
            for row in rows:
                parts = str(row).split(",")
                if len(parts) < 4:
                    continue
                try:
                    close = float(parts[2])
                    vol = float(parts[5]) if len(parts) > 5 and parts[5] else 0.0
                    amt = float(parts[6]) if len(parts) > 6 and parts[6] else 0.0
                except ValueError:
                    continue
                stamp = parts[0].strip()          # "2026-12-02 22:30" (北京时间)
                points.append((stamp[-5:], close))
                cum_vols.append(vol)
                cum_amts.append(amt)
            if len(points) < 5:
                continue
            _EM_US_SECID[code] = secid
            _US_KLINE_SUFFIX[code] = {v: k for k, v in _EM_US_MARKET.items()}.get(secid.split(".")[0], "OQ")
            try:
                prev_close = float((data or {}).get("prePrice") or 0.0)
            except (TypeError, ValueError):
                prev_close = 0.0
            # 东财给的是每分钟量/额, 直接当每分钟量用; 均价 = 累计额/累计量
            avg_prices, run_v, run_a = [], 0.0, 0.0
            for i, (close, vol, amt) in enumerate(zip([p[1] for p in points], cum_vols, cum_amts)):
                run_v += vol
                run_a += amt
                vwap = run_a / run_v if run_v > 0 and run_a > 0 else 0.0
                if vwap > 0 and 0.4 <= vwap / close <= 2.5:
                    avg_prices.append(vwap)
                else:
                    avg_prices.append(sum(p[1] for p in points[:i + 1]) / (i + 1))
            date = str(rows[-1]).split(",")[0].strip()[:10].replace("-", "")
            return MinuteSeries(code=code, points=points, prev_close=prev_close, date=date,
                                volumes=cum_vols, amounts=cum_amts, avg_prices=avg_prices,
                                session="us")
    return None


# ---------------- K线 ----------------
def _kline_amount(code: str, close: float, volume: float) -> float:
    """估算腾讯日线成交额(元)。

    腾讯 qfqday 行通常只有 6 列，没有成交额；A 股 volume 单位为手，
    按 100 股/手折算。仅为 VWAP0 等因子提供一致的量价口径，不是逐笔真值。
    """
    if close <= 0 or volume <= 0:
        return 0.0
    shares = volume * 100.0 if str(code).startswith(("sh", "sz", "bj")) else volume
    return float(close) * float(shares)


def _kline_hosts() -> list[str]:
    """K 线域名尝试顺序: 上次成功的排最前, 其余按默认顺序。"""
    hosts = list(KLINE_HOSTS)
    if KLINE_HOST_GOOD in hosts:
        hosts.remove(KLINE_HOST_GOOD)
        hosts.insert(0, KLINE_HOST_GOOD)
    return hosts


def _host_of(template: str) -> str:
    try:
        return template.split("//", 1)[-1].split("/", 1)[0]
    except (IndexError, AttributeError):
        return "?"


def _fetch_kline_one(code: str, period: str = "day", count: int = 320,
                     timeout: float = 6.0, host: str | None = None) -> list[KlineBar]:
    """单个腾讯代码的 K 线；code 必须与接口返回的 key 完全一致。

    host 为空时按 _kline_hosts() 顺序逐个域名重试，任一成功即记下该域名。
    全部失败时返回 []，并把原因写进 KLINE_LAST_ERROR 供 UI 显示与日志。
    """
    global KLINE_HOST_GOOD, KLINE_LAST_ERROR
    if not code or period not in ("day", "week", "month"):
        return []
    templates = [host] if host else _kline_hosts()
    err = ""
    for template in templates:
        url = template.format(code=code, period=period, count=max(10, int(count)))
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err = "HTTP %s @ %s" % (exc.code, _host_of(template))
            continue
        except Exception as exc:                      # noqa: BLE001 网络类异常统一兜底
            err = "%s @ %s" % (type(exc).__name__, _host_of(template))
            continue
        start = text.find("{")
        if start < 0:
            err = "响应非 JSON @ %s" % _host_of(template)
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            err = "JSON 解析失败 @ %s" % _host_of(template)
            continue
        node = (obj.get("data") or {}).get(code)
        if not isinstance(node, dict):
            err = "无该代码数据 @ %s" % _host_of(template)
            continue
        rows = node.get("qfq" + period) or node.get(period) or []
        bars = []
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                continue
            try:
                d = str(row[0])
                o, c, h, l = (float(row[1]), float(row[2]),
                              float(row[3]), float(row[4]))
                v = float(row[5])
                amt = float(row[6]) if len(row) >= 7 and row[6] not in (None, "") else 0.0
            except (TypeError, ValueError):
                continue
            if min(o, c, h, l) <= 0:
                continue
            if amt <= 0:
                amt = _kline_amount(code, c, v)
            bars.append(KlineBar(date=d, open=o, close=c, high=h, low=l,
                                 volume=v, amount=amt))
        if not bars:
            err = "空数据 @ %s" % _host_of(template)
            continue
        bars.sort(key=lambda b: b.date)
        KLINE_HOST_GOOD = template
        KLINE_LAST_ERROR = ""
        return bars
    KLINE_LAST_ERROR = "%s,%s %s" % (code, period, err or "取数失败")
    return []


def fetch_kline(code: str, period: str = "day", count: int = 320,
                timeout: float = 6.0) -> list[KlineBar]:
    """拉取前复权 K 线(日/周/月); 失败返回 []。

    美股行情代码是 usQQQ，但腾讯 K 线接口需要交易所后缀
    （QQQ=.OQ、SPY=.AM、BRK.B=.N），因此按交易所顺序试一次并缓存。
    """
    code = normalize_code(code)
    if not code or period not in ("day", "week", "month"):
        return []
    if not code.startswith("us"):
        return _fetch_kline_one(code, period, count, timeout)

    target = max(10, min(int(count), 60))
    cached = _US_KLINE_SUFFIX.get(code)
    candidates = []
    if cached:
        candidates.append(code + "." + cached)
    candidates.extend(code + "." + suffix for suffix in _US_KLINE_EXCHANGES)
    candidates.append(code)
    candidates = list(dict.fromkeys(candidates))

    best: list[KlineBar] = []
    best_code = ""
    for candidate in candidates:
        try:
            bars = _fetch_kline_one(candidate, period, count, timeout)
        except Exception:
            continue
        if len(bars) > len(best):
            best, best_code = bars, candidate
        if len(best) >= target:
            break
    if best_code and best_code != code:
        suffix = best_code.rsplit(".", 1)[-1]
        if suffix in _US_KLINE_EXCHANGES:
            _US_KLINE_SUFFIX[code] = suffix
    return best


# ---------------- 逐笔成交 ----------------
def fetch_ticks(code: str, page: int = 0, timeout: float = 4.0) -> list[Tick]:
    """腾讯逐笔成交分页; p=0 最早, 页码递增向最新。空页返回 []。"""
    code = normalize_code(code)
    if not code:
        return []
    url = TICK_URL.format(code=code, page=max(0, int(page)))
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", errors="replace")
    start = text.find("[")
    if start < 0:
        return []
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return []
    if not isinstance(obj, list) or len(obj) < 2 or not isinstance(obj[1], str):
        return []
    out = []
    for item in obj[1].split("|"):
        parts = item.split("/")
        if len(parts) < 7:
            continue
        try:
            out.append(Tick(
                seq=int(parts[0]),
                time=parts[1],
                price=float(parts[2]),
                change=float(parts[3]),
                volume=float(parts[4]),
                amount=float(parts[5]),
                side=parts[6].strip().upper()[:1] or "M",
            ))
        except (TypeError, ValueError):
            continue
    return out


def find_last_tick_page(code: str, timeout: float = 4.0,
                        max_page: int = 256) -> int:
    """二分/指数探测当日逐笔最后一页(接口不返回总页数)。"""
    if not code:
        return 0

    def nonempty(p):
        try:
            return bool(fetch_ticks(code, p, timeout=timeout))
        except Exception:
            return False

    if not nonempty(0):
        return 0
    lo, hi, probe = 0, 1, 1
    while probe <= max_page and nonempty(probe):
        lo, probe = probe, probe * 2
        hi = probe
    hi = min(hi, max_page)
    # 最后一个非空页在 [lo, hi)
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if nonempty(mid):
            lo = mid
        else:
            hi = mid
    return lo


# ---------------- 分时历史(5日分时用) ----------------
_HIST_SAVED: dict[tuple[str, str], float] = {}


def _history_path(base_dir: str, code: str) -> str:
    safe = "".join(ch for ch in code if ch.isalnum() or ch in "._-") or "unknown"
    return os.path.join(base_dir, "minute_history", safe + ".json")


def save_minute_history(series: MinuteSeries | None, base_dir: str,
                        min_interval: float = 300.0) -> None:
    """把当日分时存档, 供 5 日分时拼接; 同一只股票每 5 分钟最多写一次。"""
    if not series or not series.points or not series.date or not base_dir:
        return
    key = (series.code, str(series.date))
    now = time.time()
    if now - _HIST_SAVED.get(key, 0.0) < min_interval:
        return
    path = _history_path(base_dir, series.code)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        days = data.get("days") if isinstance(data.get("days"), dict) else {}
        days[str(series.date)] = {
            "prev_close": series.prev_close,
            "points": [[t, p] for t, p in series.points],
            "volumes": series.volumes,
            "amounts": series.amounts,
            "avg_prices": series.avg_prices,
        }
        data = {"code": series.code, "days": days}
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        # 原地覆盖，不用 os.replace（删旧文件会被本机文件保护钩子丢进回收站）
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        _HIST_SAVED[key] = now
    except OSError:
        pass


def load_minute_history(code: str, base_dir: str,
                        days: int = 5) -> list[MinuteSeries]:
    """读取最近 N 个交易日的分时存档(升序)。"""
    if not code or not base_dir:
        return []
    path = _history_path(base_dir, code)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    raw_days = data.get("days") if isinstance(data.get("days"), dict) else {}
    out = []
    for date in sorted(raw_days)[-max(1, int(days)):]:
        d = raw_days.get(date) or {}
        points = [(str(p[0]), float(p[1])) for p in (d.get("points") or [])
                  if isinstance(p, (list, tuple)) and len(p) >= 2]
        if not points:
            continue
        out.append(MinuteSeries(
            code=code,
            points=points,
            prev_close=float(d.get("prev_close") or 0.0),
            date=str(date),
            volumes=[float(x) for x in (d.get("volumes") or [])],
            amounts=[float(x) for x in (d.get("amounts") or [])],
            avg_prices=[float(x) for x in (d.get("avg_prices") or [])],
        ))
    return out


# ---------------- 搜索 ----------------
def search_symbols(keyword: str, timeout: float = 8.0) -> list[Symbol]:
    """腾讯联想搜索, 返回 Symbol 列表(A股/ETF/指数/港股/美股)。"""
    keyword = (keyword or "").strip()
    if not keyword:
        return []
    url = SEARCH_URL.format(kw=urllib.parse.quote(keyword))
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    text = raw.decode("gbk", errors="replace")
    if '"' not in text:
        return []
    body = text.split('"', 2)[1]
    if "\\u" in body:
        try:  # 接口偶尔返回 \uXXXX 转义, 借 JSON 解码器还原
            body = json.loads('"' + body + '"')
        except Exception:
            pass
    out: list[Symbol] = []
    seen = set()
    for item in body.split("^"):
        parts = item.split("~")
        if len(parts) < 5:
            continue
        market, num, name, _pinyin, kind = parts[0], parts[1], parts[2], parts[3], parts[4]
        if market not in MARKETS or not num or not name:
            continue
        # 搜索源给美股代码带交易所后缀（usqqq.oq）；统一成 usQQQ，
        # 否则加入自选后行情接口会查不到。
        code = normalize_code(market + num)
        if not code or code in seen:
            continue
        seen.add(code)
        if market == "us" and "etf" in name.lower():
            kind = "ETF"
        elif market == "us":
            kind = "US"
        out.append(Symbol(code=code, name=name, kind=kind))
    return out


# ---------------- 格式化 ----------------
def _trim_zeros(text: str, min_frac: int) -> str:
    """去掉无意义的尾随 0, 但至少保留 min_frac 位小数(不同行情源小数位不一致时统一观感)。"""
    if "." not in text:
        return text
    int_part, frac = text.rsplit(".", 1)
    frac = frac.rstrip("0")
    if len(frac) < min_frac:
        frac = frac.ljust(min_frac, "0")
    return (int_part + "." + frac) if frac else int_part


def fmt_price(value: float, dp: int = 2) -> str:
    try:
        v = float(value)
        s = "{:,.{dp}f}".format(v, dp=dp)
        return _trim_zeros(s, 2 if abs(v) >= 1 else 3)
    except (TypeError, ValueError):
        return "--"


def fmt_change(value: float, dp: int = 2) -> str:
    try:
        v = float(value)
        s = "{:+,.{dp}f}".format(v, dp=dp)
        sign = s[0] if s[:1] in "+-" else ""
        return sign + _trim_zeros(s.lstrip("+-"), 2 if abs(v) >= 1 else 3)
    except (TypeError, ValueError):
        return "--"


def fmt_pct(value: float | None, signed: bool = True) -> str:
    if value is None:
        return "--.--%"
    try:
        return ("{:+.2f}%" if signed else "{:.2f}%").format(float(value))
    except (TypeError, ValueError):
        return "--.--%"


def fmt_volume(volume: float) -> str:
    """成交量单位: 手。"""
    v = float(volume or 0)
    if v >= 1e8:
        return f"{v / 1e8:.2f}亿手"
    if v >= 1e4:
        return f"{v / 1e4:.2f}万手"
    return f"{v:,.0f}手"


def fmt_amount(amount: float) -> str:
    """成交额单位: 万元(接口原始单位)。"""
    a = float(amount or 0)
    if a >= 1e4:
        return f"{a / 1e4:.2f}亿"
    return f"{a:,.0f}万"


def fmt_quote_volume(code: str, volume: float) -> str:
    """按市场显示成交量：A 股用「手」，港股/美股用「股」。"""
    v = float(volume or 0)
    if (code or "").lower().startswith(("hk", "us")):
        if v >= 1e8:
            return f"{v / 1e8:.2f}亿股"
        if v >= 1e4:
            return f"{v / 1e4:.2f}万股"
        return f"{v:,.0f}股"
    return fmt_volume(v)


def fmt_quote_amount(code: str, amount: float) -> str:
    """按市场显示成交额：A 股用万元/亿元，美股用美元，港股用港元。"""
    a = float(amount or 0)
    prefix = (code or "").lower()[:2]
    unit = "美元" if prefix == "us" else ("港元" if prefix == "hk" else "")
    if unit:
        if a >= 1e8:
            return f"{a / 1e8:.2f}亿{unit}"
        if a >= 1e4:
            return f"{a / 1e4:.2f}万{unit}"
        return f"{a:,.0f}{unit}"
    return fmt_amount(a)


def fmt_yi_wan(value: float) -> str:
    """金额(元)按 亿/万 显示, 最多 2 位小数: 12.35亿 / 72.39万 / 8,600。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "--"
    if abs(v) >= 1e8:
        return ("%.2f" % (v / 1e8)).rstrip("0").rstrip(".") + "亿"
    if abs(v) >= 1e4:
        return ("%.2f" % (v / 1e4)).rstrip("0").rstrip(".") + "万"
    return "{:,.0f}".format(v)


# ---------------- 集合竞价评分 ----------------
def auction_score(samples, prev_close: float, weights=None):
    """集合竞价评分(-10 ~ +10): 返回 {"total","items","verdict","tone"}。

    samples: [(时间戳, 虚拟撮合价, 虚拟撮合量, 买余量, 卖余量), ...]
    weights: 可选 [w1..w5, b] —— 用历史数据训练出的权重(逻辑回归);
    规则总分 total 始终为五项得分之和; 传入 weights 时只额外返回 model_total/model_prob
    作为模型参考, 不覆盖规则总分。每项 -2 ~ +2 并附依据文字, 评分透明可核对。
    """
    if not samples or prev_close <= 0:
        return None
    prices = [float(s[1]) for s in samples if s[1] > 0]
    vols = [float(s[2]) for s in samples]
    if len(prices) < 2:
        return None
    buy = float(samples[-1][3])
    sell = float(samples[-1][4])
    last = prices[-1]
    gap = (last - prev_close) / prev_close * 100.0
    items = []

    # 1) 高开幅度: 温和高开最有利, 过度反应不加分
    if gap > 4.0:
        s1, d1 = 1, f"高开 {gap:.2f}% 偏大, 过度反应不加分"
    elif gap >= 1.0:
        s1, d1 = 2, f"高开 {gap:.2f}%, 温和高开偏强"
    elif gap >= 0.3:
        s1, d1 = 1, f"高开 {gap:.2f}%, 略偏强"
    elif gap > -0.3:
        s1, d1 = 0, f"平开 {gap:.2f}%, 多空均衡"
    elif gap > -1.0:
        s1, d1 = -1, f"低开 {abs(gap):.2f}%, 略偏弱"
    elif gap > -4.0:
        s1, d1 = -2, f"低开 {abs(gap):.2f}%, 抛压偏大"
    else:
        s1, d1 = -1, f"低开 {abs(gap):.2f}% 偏大, 过度反应或有修复"
    items.append(("高开幅度", s1, d1))

    # 2) 撮合价趋势(后 1/3 时段的边际变化)
    k = max(2, len(prices) // 3)
    slope = (last - prices[-k]) / prev_close * 100.0
    if slope > 0.3:
        s2, d2 = 2, f"撮合价稳步上移 {slope:+.2f}%, 买盘持续"
    elif slope > 0.05:
        s2, d2 = 1, f"撮合价小幅上移 {slope:+.2f}%"
    elif slope >= -0.05:
        s2, d2 = 0, f"撮合价横盘 {slope:+.2f}%"
    elif slope >= -0.3:
        s2, d2 = -1, f"撮合价小幅走低 {slope:+.2f}%"
    else:
        s2, d2 = -2, f"撮合价持续走低 {slope:+.2f}%, 卖盘持续"
    items.append(("撮合趋势", s2, d2))

    # 3) 买卖余量(撮合后未成交的买/卖单 = 直接的供需失衡)
    total_rest = buy + sell
    if total_rest <= 0:
        s3, d3 = 0, "无余量(撮合价上买卖充分匹配)"
    else:
        ratio = buy / total_rest
        if ratio >= 0.75:
            s3, d3 = 2, f"买压 {ratio * 100:.0f}%, 买方主导"
        elif ratio >= 0.6:
            s3, d3 = 1, f"买压 {ratio * 100:.0f}%, 略偏买方"
        elif ratio > 0.4:
            s3, d3 = 0, f"买压 {ratio * 100:.0f}%, 多空均衡"
        elif ratio > 0.25:
            s3, d3 = -1, f"卖压 {(1 - ratio) * 100:.0f}%, 略偏卖方"
        else:
            s3, d3 = -2, f"卖压 {(1 - ratio) * 100:.0f}%, 卖方主导"
    items.append(("买卖力量", s3, d3))

    # 4) 量价配合(末段量能 vs 首段)
    m = max(2, len(vols) // 3)
    v_head = sum(vols[:m]) / m
    v_tail = sum(vols[-m:]) / m
    price_up = last >= prices[0]
    vol_up = v_tail > v_head * 1.3 if v_head > 0 else v_tail > 0
    if vol_up and price_up:
        s4, d4 = 2, "价升量增, 抢筹配合"
    elif vol_up and not price_up:
        s4, d4 = -2, "价跌量增, 抛压释放"
    elif not vol_up and price_up:
        s4, d4 = 0, "价升量缩, 上涨缺量"
    else:
        s4, d4 = -1, "价跌量缩, 观望为主"
    items.append(("量价配合", s4, d4))

    # 5) 价格稳定(后半段波动 + 9:20 前后是否"画图")
    half = prices[len(prices) // 2:]
    hi2, lo2 = max(half), min(half)
    wave = (hi2 - lo2) / prev_close * 100.0
    early_peak = max(prices[:max(2, len(prices) // 2)])
    drop = (early_peak - last) / prev_close * 100.0
    if wave <= 0.3 and drop < 0.5:
        s5, d5 = 1, f"价格稳定(波动 {wave:.2f}%), 意图真实"
    elif drop >= 1.0:
        s5, d5 = -1, f"前期冲高回落 {drop:.2f}%, 疑似虚挂撤单"
    elif wave > 1.5:
        s5, d5 = -1, f"波动较大(振幅 {wave:.2f}%), 分歧明显"
    else:
        s5, d5 = 0, f"波动 {wave:.2f}%, 常规"
    items.append(("价格稳定", s5, d5))

    scores = [x[1] for x in items]
    # 规则评分必须始终等于五项得分之和, 保证界面总分与明细可核对。
    # 训练权重只额外给出 model_total / model_prob 作为模型参考, 不覆盖规则总分。
    rule_total = max(-10, min(10, sum(scores)))
    model_total = None
    model_prob = None
    if weights and len(weights) >= 6:
        z = sum(w * s for w, s in zip(weights[:5], scores)) + weights[5]
        prob = 1.0 / (1.0 + __import__("math").exp(-max(-30.0, min(30.0, z))))
        model_prob = prob
        model_total = max(-10, min(10, int(round((prob - 0.5) * 20))))
    total = rule_total
    if total >= 4:
        verdict, tone = "偏多：可买入/持有", "pos"
    elif total <= -4:
        verdict, tone = "偏空：回避/卖出", "neg"
    else:
        verdict, tone = "中性：观望为宜", "flat"
    return {"total": total, "items": items, "verdict": verdict, "tone": tone,
            "gap": gap, "buy_ratio": (buy / (buy + sell)) if (buy + sell) > 0 else 0.5,
            "rule_total": rule_total, "model_total": model_total,
            "model_prob": model_prob}


def train_logistic(rows, lr: float = 0.25, epochs: int = 400):
    """纯 Python 逻辑回归训练 —— 样本小(几百条×5特征), 无需 numpy/sklearn。

    rows: [([s1..s5], label 0/1), ...]  其中 s_i = 各项得分(-2..2),
    label = 当日涨幅>0(1) 或 <=0(0)。
    返回 [w1..w5, b] 或 None(样本不足/无区分度)。
    """
    if not rows or len(rows) < 60:
        return None
    labels = {y for _f, y in rows}
    if len(labels) < 2:
        return None                      # 全是同向样本, 训不出来
    w = [0.0] * 5
    b = 0.0
    n = float(len(rows))
    math_exp = __import__("math").exp
    for _ in range(epochs):
        gw = [0.0] * 5
        gb = 0.0
        for feats, y in rows:
            z = sum(w[i] * feats[i] for i in range(5)) + b
            p = 1.0 / (1.0 + math_exp(-max(-30.0, min(30.0, z))))
            e = p - y
            for i in range(5):
                gw[i] += e * feats[i]
            gb += e
        w = [w[i] - lr * gw[i] / n for i in range(5)]
        b -= lr * gb / n
    return [round(v, 6) for v in w] + [round(b, 6)]


def model_accuracy(rows, weights) -> float | None:
    """模型在样本上的准确率(阈值 0.5); weights=None 时评估内置启发式。"""
    if not rows:
        return None
    ok = 0
    for feats, y in rows:
        if weights and len(weights) >= 6:
            z = sum(weights[i] * feats[i] for i in range(5)) + weights[5]
            prob = 1.0 / (1.0 + __import__("math").exp(-max(-30.0, min(30.0, z))))
            pred = 1 if prob >= 0.5 else 0
        else:
            pred = 1 if sum(feats) > 0 else 0     # 启发式: 各项得分和>0 看多
        ok += (1 if pred == y else 0)
    return ok / float(len(rows))


# ---------------- 大模型研判 ----------------
LLM_PRESETS = {
    "deepseek": {"base": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    "mimo": {"base": "https://api.xiaomimimo.com/v1", "model": "mimo-v2.6-pro"},
    "custom": {"base": "", "model": ""},
}

MCP_STOCK_URL = "http://82.156.17.205/cnstock/mcp"
_mcp_cache: dict[str, tuple[float, str]] = {}      # code -> (时间, 文本)


def mcp_stock_brief(code: str, timeout: float = 20.0, cache_sec: float = 1800.0,
                    level: str = "brief"):
    """调用 mcp-cn-a-stock 工具, 返回该股数据文本; 失败返回 None。

    level: brief=基本面+历史统计 | full=再加技术分析(信号摘要+最近3日指标明细)。
    带 30 分钟缓存, 避免重复请求触发限流。
    """
    sym = (code or "").upper()
    if not sym:
        return None
    now = __import__("time").time()
    hit = _mcp_cache.get((sym, level))
    if hit and now - hit[0] < cache_sec:
        return hit[1]

    def _rpc(method, params=None, rid=1):
        body = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            body["params"] = params
        req = urllib.request.Request(MCP_STOCK_URL,
                                     data=json.dumps(body).encode("utf-8"), method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/event-stream")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
        if not raw.strip():
            return {}                    # notification 只回 202 无正文
        # streamable-http: SSE("event: message\ndata: {...}") 或纯 JSON
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        return json.loads(raw)

    try:
        _rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                            "clientInfo": {"name": "stockbar", "version": "1.0"}})
        _rpc("notifications/initialized", {}, rid=None)
        data = _rpc("tools/call", {"name": (level if level in ("brief", "medium", "full")
                                            else "brief"),
                                   "arguments": {"symbol": sym}}, rid=2)
        text = ""
        for item in (data.get("result", {}).get("content") or []):
            if isinstance(item, dict) and item.get("type") == "text":
                text += item.get("text", "")
        text = text.strip()
        if level == "full" and text:
            # 裁剪: 只留"信号摘要"+ 指标表头 + 最近 3 行(避免 prompt 过长)
            keep = []
            lines = text.splitlines()
            table_seen = 0
            for ln in lines:
                if ln.startswith("|") and "---" not in ln:
                    table_seen += 1
                    if table_seen > 4:
                        continue
                elif ln.startswith("|") and "---" in ln:
                    keep.append(ln)
                    continue
                if table_seen > 4 and ln.startswith("|"):
                    continue
                keep.append(ln)
            text = "\n".join(keep)[:2200]
        if text:
            _mcp_cache[(sym, level)] = (now, text)
        return text or None
    except Exception:
        return None


def mcp_strength(code: str):
    """从 MCP 数据提取相对强度(RPS 近似)与形态提示(给评分卡/AI 用)。

    返回 {"alpha": {"5"/"20"/"60": x}, "high20":.., "price":.., "flags":[...]} 或 None。
    """
    t = mcp_stock_brief(code)
    if not t:
        return None
    out = {"alpha": {}, "high20": None, "low20": None, "price": None, "flags": []}
    for ln in t.splitlines():
        s = ln.strip()
        if "跑赢" in s or "Alpha" in s:
            nums = []
            for c in s.split("|"):
                c = c.strip().replace("%", "").replace("+", "")
                try:
                    nums.append(float(c))
                except (TypeError, ValueError):
                    continue
            for key, i in (("1", 0), ("5", 1), ("20", 2), ("60", 3)):
                if len(nums) > i:
                    out["alpha"][key] = nums[i]
        if "20日" in s and "最高" in s:
            try:
                out["high20"] = float(s.split("最高:")[1].split()[0])
            except Exception:
                pass
            try:
                out["low20"] = float(s.split("最低:")[1].split()[0])
            except Exception:
                pass
        if s.startswith("- 今日:") or s.startswith("- 当日:"):
            try:
                out["price"] = float(s.split(":")[1].split()[0])
            except Exception:
                pass
    a60 = out["alpha"].get("60")
    a20 = out["alpha"].get("20")
    if a60 is not None:
        if a60 >= 15:
            out["flags"].append("RPS强势(60日跑赢基准 %+.1f%%)" % a60)
        elif a60 <= -10:
            out["flags"].append("RPS弱势(60日跑输基准 %+.1f%%)" % a60)
    if out["price"] and out["high20"] and out["price"] >= out["high20"] * 0.995:
        out["flags"].append("接近/突破20日新高")
    if a20 is not None and a20 >= 10:
        out["flags"].append("中期上升趋势(20日跑赢 %+.1f%%)" % a20)
    return out


def scan_market(limit: int = 40, timeout: float = 15.0):
    """当日异动扫描: 全市场 A 股快照(新浪主源/东财兜底) -> 筛放量大涨。

    返回 [{"code","name","price","pct","amount"(元),"volume"(手)}, ...] 按涨幅降序。
    规则: 涨幅>=4% 且 成交额>=2亿, 取前 limit 只。
    """
    out = market_snapshot(min_pct=4.0, min_amount=2e8, limit=limit, timeout=timeout)
    return out


STRATEGIES = ("海龟突破", "RPS突破", "放量突破", "高窄旗形", "涨停洗盘", "跌停反包", "强势回调")


def _strategy_hits(r, st):
    """单只股票命中哪些策略 -> {策略名: 依据}; 未命中的不出现。"""
    a = st.get("alpha") or {}
    a20, a60 = a.get("20"), a.get("60")
    p, h20, l20 = st.get("price"), st.get("high20"), st.get("low20")
    hits = {}
    # 海龟突破: 20日新高 + 成交额过亿 + 阳线(防诱多)
    if p and h20 and p >= h20 * 0.998 and r["amount"] >= 1e8 and r["pct"] > 0:
        hits["海龟突破"] = "20日新高+成交额%.1f亿" % (r["amount"] / 1e8)
    # RPS 突破: 60日跑赢基准>=20% + 20日趋势向上
    if a60 is not None and a60 >= 20 and (a20 or 0) > 0:
        hits["RPS突破"] = "60日跑赢%+.0f%%/20日%+.0f%%" % (a60, a20 or 0)
    # 放量突破: 涨幅>=4% + 成交额>=2亿 + 逼近/突破20日高点
    if r["pct"] >= 4 and r["amount"] >= 2e8 and p and h20 and p >= h20 * 0.97:
        hits["放量突破"] = "涨幅%+.1f%%+成交额%.1f亿" % (r["pct"], r["amount"] / 1e8)
    # 高窄旗形: 20日振幅<25% + 逼近高点 + 60日强势
    if p and h20 and l20 and h20 > l20 and (h20 - l20) / max(p, 0.01) < 0.25 \
            and p >= h20 * 0.97 and (a60 or 0) >= 15:
        hits["高窄旗形"] = "振幅%.0f%%+逼近高点" % ((h20 - l20) / p * 100)
    # 涨停洗盘(近似): 短期横盘整理 + 60日强势 + 逼近高点
    if -2.0 <= r["pct"] <= 2.0 and p and h20 and p >= h20 * 0.93 and (a60 or 0) >= 15:
        hits["涨停洗盘"] = "整理中+60日跑赢%+.0f%%" % (a60 or 0)
    # 跌停反包(近似): 大涨收复 + 中期趋势向上
    if r["pct"] >= 5 and (a20 or 0) > 0 and (a60 or 0) >= 10:
        hits["跌停反包"] = "强反弹%+.1f%%" % r["pct"]
    # 强势回调: 60日强 + 20日回调
    if (a60 or 0) >= 15 and (a20 or 0) < -2:
        hits["强势回调"] = "60日%+.0f%%/20日%+.0f%%" % (a60 or 0, a20 or 0)
    return hits


def select_stocks(check: int = 60, strategies=None, on_progress=None):
    """收盘后选股: 全市场快照初筛 -> 逐只取历史(MCP) -> 策略命中打分 -> 排序。

    strategies: 使用哪些策略(默认全部); 结果含 hits(命中策略及依据)。
    """
    use = set(strategies) if strategies else set(STRATEGIES)
    snap = market_snapshot(min_pct=1.5, min_amount=3e8, limit=max(check * 3, 200))
    if not snap:
        return []
    out = []
    for i, r in enumerate(snap[:check]):
        if on_progress:
            try:
                on_progress(i + 1, min(check, len(snap)), r["name"])
            except Exception:
                pass
        st = mcp_strength(r["code"]) or {}
        all_hits = _strategy_hits(r, st)
        hits = {k: v for k, v in all_hits.items() if k in use}
        score = len(hits) * 2           # 命中越多越可靠
        r = dict(r)
        r["score"] = score
        r["hits"] = hits
        r["reasons"] = "、".join("%s(%s)" % (k, v) for k, v in hits.items()) or "无命中"
        out.append(r)
    out = [r for r in out if r["score"] > 0]
    out.sort(key=lambda x: (-x["score"], -x["pct"]))
    return out[:20]


def market_snapshot(min_pct: float = 4.0, min_amount: float = 2e8,
                    limit: int = 400, timeout: float = 15.0,
                    max_pages: int = 3):
    """全市场 A 股快照(按涨幅降序): 主用新浪排行接口, 失败退回东财。

    新浪: Market_Center.getHQNodeData(node=hs_a, sort=changepercent) 80条/页。
    max_pages 默认 3 页，保持原“收盘选股”的轻量初筛；Alpha158 全市场扫描
    传 max_pages=80、min_pct=-100、min_amount=0。
    """
    out = []
    seen = set()
    pages = max(1, min(int(max_pages), 100))
    # ---- 主源: 新浪全市场排行 ----
    try:
        for page in range(1, pages + 1):
            url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   "Market_Center.getHQNodeData?page=%d&num=80&sort=changepercent&asc=0"
                   "&node=hs_a&symbol=&_s_r_a=page" % page)
            req = urllib.request.Request(url, headers={
                "User-Agent": HEADERS["User-Agent"],
                "Referer": "https://finance.sina.com.cn/"})
            raw = urllib.request.urlopen(req, timeout=timeout).read()
            rows = json.loads(raw.decode("utf-8", "replace"))
            if not rows:
                break
            for r in rows:
                if not isinstance(r, dict):
                    continue
                try:
                    pct = float(r.get("changepercent") or 0)
                    amount = float(r.get("amount") or 0)      # 元
                    price = float(r.get("trade") or 0)
                except (TypeError, ValueError):
                    continue
                if price <= 0 or pct < min_pct or amount < min_amount:
                    continue
                code = str(r.get("symbol") or "")
                if not code or code in seen:
                    continue
                seen.add(code)
                out.append({"code": code,
                            "name": str(r.get("name") or ""),
                            "price": price, "pct": pct, "amount": amount,
                            "volume": float(r.get("volume") or 0) / 100.0})
            if len(out) >= limit:
                break
    except Exception:
        out = []
    if out:
        out.sort(key=lambda x: x["pct"], reverse=True)
        return out[:limit]
    # ---- 兜底: 东财 ----
    return _snapshot_eastmoney(min_pct, min_amount, limit, timeout,
                               max_pages=max_pages)


def market_snapshot_all(timeout: float = 15.0, limit: int = 6000,
                        max_pages: int = 80):
    """全市场快照，不做涨幅/成交额过滤；供 Alpha158 全市场打分使用。"""
    return market_snapshot(min_pct=-100.0, min_amount=0.0, limit=limit,
                           timeout=timeout, max_pages=max_pages)


def _snapshot_eastmoney(min_pct, min_amount, limit, timeout, max_pages=1):
    out = []
    seen = set()
    pages = max(1, min(int(max_pages), 100))
    for pn in range(1, pages + 1):
        url = ("https://push2.eastmoney.com/api/qt/clist/get?pn=%d&pz=600&po=1&np=1"
               "&fltt=2&invt=2&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23&fid=f3"
               "&fields=f2,f3,f5,f6,f12,f13,f14" % pn)
        req = urllib.request.Request(url, headers={
            "User-Agent": HEADERS["User-Agent"], "Referer": "https://quote.eastmoney.com/"})
        raw = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    raw = r.read()
                break
            except Exception:
                import time as _t
                _t.sleep(0.8 * (attempt + 1))
        if raw is None:
            break
        try:
            rows = ((json.loads(raw.decode("utf-8", "replace")).get("data") or {}).get("diff")) or []
        except Exception:
            break
        if not rows:
            break
        for r in rows:
            if not isinstance(r, dict):
                continue
            try:
                pct = float(r.get("f3") or 0)
                amount = float(r.get("f6") or 0)
                price = float(r.get("f2") or 0)
            except (TypeError, ValueError):
                continue
            if price <= 0 or pct < min_pct or amount < min_amount:
                continue
            num = str(r.get("f12") or "")
            mkt = str(r.get("f13") or "0")
            code = ("sh" if mkt == "1" else "sz") + num
            if code in seen:
                continue
            seen.add(code)
            out.append({"code": code, "name": str(r.get("f14") or num),
                        "price": price, "pct": pct, "amount": amount,
                        "volume": float(r.get("f5") or 0)})
        if len(out) >= limit:
            break
    out.sort(key=lambda x: x["pct"], reverse=True)
    return out[:limit]


def llm_key(cfg=None) -> str:
    """API Key: config.json 的 llm_key 优先；环境变量 STOCKPICK_LLM_KEY，兼容旧 STOCKBAR_LLM_KEY。"""
    k = ""
    if isinstance(cfg, dict):
        k = str(cfg.get("llm_key") or "").strip()
    return (k or os.environ.get("STOCKPICK_LLM_KEY", "").strip()
            or os.environ.get("STOCKBAR_LLM_KEY", "").strip())


def llm_ask(cfg, prompt: str, system: str = "", timeout: float = 60.0):
    """调 OpenAI 兼容接口 /chat/completions, 返回文本; 失败返回 None。

    配置: llm_enabled / llm_base / llm_model / llm_key(或环境变量)。
    llm_max_tokens: 输出上限（默认 4096；推理型模型思考过程也计入，2000 会被思考吃光导致正文截断）。
    """
    if not isinstance(cfg, dict) or not cfg.get("llm_enabled"):
        return None, "未启用 AI 研判(设置里开启)"
    key = llm_key(cfg)
    if not key:
        return None, "未配置 API Key(设置里填写, 或设置环境变量 STOCKPICK_LLM_KEY)"
    base = str(cfg.get("llm_base") or "").strip().rstrip("/")
    model = str(cfg.get("llm_model") or "").strip()
    if not base:
        preset = LLM_PRESETS.get(str(cfg.get("llm_provider") or "deepseek"))
        base = (preset or {}).get("base", "")
        model = model or (preset or {}).get("model", "")
    if not base or not model:
        return None, "接口地址/模型名未配置"
    if not base.endswith("/chat/completions"):
        base = base + "/chat/completions"
    try:
        max_tokens = int(cfg.get("llm_max_tokens", 4096))
    except (TypeError, ValueError):
        max_tokens = 4096
    max_tokens = max(256, min(16384, max_tokens))
    msgs = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": prompt})
    body = json.dumps({"model": model, "messages": msgs,
                       "temperature": 0.4, "max_tokens": max_tokens}).encode("utf-8")
    try:
        req = urllib.request.Request(base, data=body, method="POST")
        req.add_header("Authorization", "Bearer " + key)
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", HEADERS["User-Agent"])
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return data["choices"][0]["message"]["content"].strip(), None
    except Exception as exc:
        return None, "AI 调用失败: %s" % (str(exc)[:120],)


def fmt_money(value: float) -> str:
    try:
        return "{:,.2f}".format(float(value))
    except (TypeError, ValueError):
        return "--"


def fmt_money_signed(value: float) -> str:
    try:
        return "{:+,.2f}".format(float(value))
    except (TypeError, ValueError):
        return "--"


def change_color(pct, pal: dict) -> str:
    """按涨跌返回颜色(涨=pos, 跌=neg, 平/无=flat)。"""
    try:
        if pct is None:
            return pal["flat"]
        if pct > 0:
            return pal["pos"]
        if pct < 0:
            return pal["neg"]
    except (TypeError, AttributeError):
        pass
    return pal["flat"]


def fmt_quote_time(raw: str) -> str:
    """行情时间统一显示为 HH:MM:SS；兼容 A 股纯数字与港美股带日期分隔符。"""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) >= 14:
        return f"{digits[8:10]}:{digits[10:12]}:{digits[12:14]}"
    if len(digits) >= 6:
        return f"{digits[-6:-4]}:{digits[-4:-2]}:{digits[-2:]}"
    return "--:--:--"


def fmt_date(raw: str) -> str:
    raw = str(raw or "")
    if len(raw) >= 8:
        return f"{raw[4:6]}-{raw[6:8]}"
    return ""


def session_state(raw_time: str) -> str:
    """根据行情时间推断交易状态: 交易中 / 已收盘 / 休市 / 未开盘。"""
    raw = str(raw_time or "")
    if len(raw) < 12:
        return ""
    try:
        day = _dt.date(int(raw[0:4]), int(raw[4:6]), int(raw[6:8]))
        hh, mm = int(raw[8:10]), int(raw[10:12])
    except ValueError:
        return ""
    if day.weekday() >= 5:
        return "休市"
    if day != _dt.date.today():
        return "休市"
    minutes = hh * 60 + mm
    if minutes < 9 * 60 + 15:
        return "未开盘"
    if minutes <= 11 * 60 + 30 or 13 * 60 <= minutes <= 15 * 60:
        return "交易中"
    if 11 * 60 + 30 < minutes < 13 * 60:
        return "午间休市"
    return "已收盘"


def _quote_parts(raw_time: str):
    """'20261202160001' -> (date, hh, mm, ss); 解析失败返回 None。"""
    digits = "".join(ch for ch in str(raw_time or "") if ch.isdigit())
    if len(digits) < 12:
        return None
    try:
        return (_dt.date(int(digits[0:4]), int(digits[4:6]), int(digits[6:8])),
                int(digits[8:10]), int(digits[10:12]), int(digits[12:14] or 0))
    except ValueError:
        return None


def fmt_quote_time_disp(raw_time: str, code: str = "") -> str:
    """行情时间按"北京时间"显示: 美股返回的 16:00(美东) 会显示成 05:00。"""
    if session_of(code) != "us":
        return fmt_quote_time(raw_time)
    parts = _quote_parts(raw_time)
    if not parts:
        return fmt_quote_time(raw_time)
    day, hh, mm, ss = parts
    off = _us_et_offset("", day.strftime("%Y%m%d"))
    total = (hh * 60 + mm + off * 60) % 1440
    return "%02d:%02d:%02d" % (total // 60, total % 60, ss)


def session_state_any(raw_time: str, code: str = "") -> str:
    """交易状态(按各市场自己的时段判断, 美股先换算成北京时间)。"""
    sess = session_of(code)
    if sess == "a":
        return session_state(raw_time)
    parts = _quote_parts(raw_time)
    if not parts:
        return ""
    day, hh, mm, _ss = parts
    if day.weekday() >= 5:
        return "休市"
    minutes = hh * 60 + mm
    if sess == "us":
        # 直接用美东时间判断(接口时间就是美东): 09:30–16:00 为盘中
        if minutes < 9 * 60 + 30:
            return "未开盘"
        return "交易中" if minutes <= 16 * 60 else "已收盘"
    if sess == "hk":
        if minutes < 9 * 60 + 30:
            return "未开盘"
        if minutes <= 12 * 60 or 13 * 60 <= minutes <= 16 * 60:
            return "交易中"
        if 12 * 60 < minutes < 13 * 60:
            return "午间休市"
        return "已收盘"
    return session_state(raw_time)
