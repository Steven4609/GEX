"""GEX 小报 · GitHub 版主脚本

做什么（每次运行）：
  1. 用纽交所日历判断模式：盘前 pre / 盘中 mid / 盘后 post，以及几率算到哪天收盘（horizon）。
  2. 抓 SPY、QQQ 和自选股的期权链：先用 CBOE 延迟行情；CBOE 不通时改用 Yahoo Finance（gamma 用 Black-Scholes 自算）。
  3. 调用 compute.mjs 计算（算法与 Claude 定时任务完全一致）。
  4. 调用 events.py 抓事件（经济数据、联储讲话、大型科技股财报、异动股新闻）。
  5. 写 data/latest.json、data/reports/<时间>.json，更新 data/tracking.csv（盘后先回填当天到期的行）。
  6. 清理 30 天前的报告文件。

定时任务分两种：
  盘中自动更新：交易日开盘 10 分钟后到收盘前，约每 15 分钟一次（文件名以 -live.json 结尾，同一天只保留最新一份，
               不写跟踪表，避免同一天重复记很多行把统计拉偏）。
  盘后报告：最近一个交易日收盘 1 小时 45 分之后，每个交易日一份。

用法：
  python scripts/run.py --scheduled          定时任务：盘中（开盘 10 分钟后到收盘前）做盘中自动更新；
                                             收盘 1 小时 45 分之后、且这个交易日还没出过盘后报告时做盘后报告；其余时间跳过
  python scripts/run.py                      手动：立即按当前时间运行
  python scripts/run.py --tickers "NVDA,TSLA" 同时把自选股清单改成这些代码（写入 config/watchlist.txt）
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
REPORTS = DATA / "reports"
WATCH = ROOT / "config" / "watchlist.txt"
TRACK = DATA / "tracking.csv"
ET = ZoneInfo("America/New_York")
CORE = [("SPY", "SPXL", "SPXS"), ("QQQ", "TQQQ", "SQQQ")]
MAX_WATCH = 12
KEEP_DAYS = 30


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- calendar
def post_done(session: str) -> bool:
    """这个交易日的盘后报告是否已经生成（按报告里的 session 字段判断，延迟到次日凌晨生成的也算）。"""
    for f in sorted(REPORTS.glob("*-post.json"), reverse=True)[:15]:
        try:
            if json.loads(f.read_text(encoding="utf-8")).get("session") == session:
                return True
        except Exception:
            pass
    return False


def last_report_time(day: str):
    """这一天最近一份报告的生成时间（当天零点起的分钟数），没有则为 None。"""
    best = None
    for f in REPORTS.glob(day + "-*.json"):
        m = re.match(r"\d{4}-\d{2}-\d{2}-(\d{2})(\d{2})-", f.name)
        if m:
            v = int(m.group(1)) * 60 + int(m.group(2))
            best = v if best is None else max(best, v)
    return best


def decide(now: pd.Timestamp, scheduled: bool):
    import exchange_calendars as xc

    cal = xc.get_calendar("XNYS")
    d = now.normalize().tz_localize(None)
    out = {"et_now": now.strftime("%Y-%m-%d %H:%M")}
    if scheduled and cal.is_session(d) and cal.session_open(d) + pd.Timedelta(minutes=10) <= now < cal.session_close(d):
        # 定时任务 · 盘中自动更新（约每 15 分钟一次）。GitHub 偶尔会把几次延迟的定时任务挤在一起触发，
        # 所以距离上一份报告不到 8 分钟就跳过。
        close = cal.session_close(d).tz_convert(ET)
        out.update(action="run", mode="mid", live=True, horizon=d.strftime("%Y-%m-%d"), session=d.strftime("%Y-%m-%d"))
        last = last_report_time(d.strftime("%Y-%m-%d"))
        if last is not None and 0 <= (now.hour * 60 + now.minute) - last < 8:
            return {**out, "action": "skip", "reason": f"上一份报告刚在 {last // 60:02d}:{last % 60:02d} ET 生成"}
    elif scheduled:
        # 定时任务 · 盘后报告：找最近一个已经收盘的交易日。收盘后 1 小时 45 分到 14 小时之间、且它的盘后报告还没生成时才做。
        # GitHub 的定时任务常常延迟几个小时，甚至拖到第二天凌晨，这样延迟了也能补上当天的盘后报告。
        last = cal.date_to_session(d, direction="previous")
        if cal.session_close(last) > now:
            last = cal.previous_session(last)
        close = cal.session_close(last).tz_convert(ET)
        since = (now - close).total_seconds() / 3600
        out.update(mode="post", session=last.strftime("%Y-%m-%d"), horizon=cal.next_session(last).strftime("%Y-%m-%d"))
        if since < 1.75:
            return {**out, "action": "skip", "reason": f"还没到盘后时段（{now:%H:%M} ET，收盘后 {since:.1f} 小时）"}
        if since > 14:
            return {**out, "action": "skip", "reason": f"不在盘后时段（{now:%H:%M} ET，离上个交易日收盘已 {since:.0f} 小时）"}
        if post_done(out["session"]):
            return {**out, "action": "skip", "reason": f"{out['session']} 的盘后报告已生成"}
        out["action"] = "run"
    elif not cal.is_session(d):
        # manual run on a non-trading day: treat as after the last session's close
        last = cal.date_to_session(d, direction="previous")
        out.update(action="run", mode="post", horizon=cal.date_to_session(d, direction="next").strftime("%Y-%m-%d"), session=last.strftime("%Y-%m-%d"))
        close = cal.session_close(last).tz_convert(ET)
    else:
        close = cal.session_close(d).tz_convert(ET)
        h = now.hour + now.minute / 60
        if h < 9.5:
            mode, hz = "pre", d.strftime("%Y-%m-%d")
        elif now < close:
            mode, hz = "mid", d.strftime("%Y-%m-%d")
        else:
            mode, hz = "post", cal.next_session(d).strftime("%Y-%m-%d")
        out.update(action="run", mode=mode, horizon=hz, session=d.strftime("%Y-%m-%d"))
    hzs = pd.Timestamp(out["horizon"])
    out["close"] = close.strftime("%H:%M")
    out["hz_len"] = int((cal.session_close(hzs) - cal.session_open(hzs)).total_seconds() // 60)
    cn = []
    for k in range(1, 8):
        day = d + pd.Timedelta(days=k)
        if day.weekday() < 5 and not cal.is_session(day):
            cn.append({"date": day.strftime("%Y-%m-%d"), "kind": "holiday"})
        elif cal.is_session(day):
            c2 = cal.session_close(day).tz_convert(ET)
            if c2.hour < 16:
                cn.append({"date": day.strftime("%Y-%m-%d"), "kind": "early", "close": c2.strftime("%H:%M")})
    out["cal_note"] = cn
    return out


# ---------------------------------------------------------------- data sources
_session = None


def http():
    global _session
    if _session is None:
        try:
            from curl_cffi import requests as creq

            _session = creq.Session(impersonate="chrome")
        except Exception:  # pragma: no cover
            import requests

            _session = requests.Session()
            _session.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    return _session


def cboe_sym(t: str) -> str:
    return "_" + t if t in {"SPX", "NDX", "RUT", "VIX", "XSP", "DJX"} else t


def cboe_get(path: str):
    url = "https://cdn.cboe.com/api/global/delayed_quotes/" + path
    r = http().get(url, timeout=60, headers={"Referer": "https://www.cboe.com/", "Accept": "application/json,text/plain,*/*"})
    if r.status_code != 200:
        raise RuntimeError(f"CBOE {path} HTTP {r.status_code}")
    return r.json()


OPT_RE = re.compile(r"^([A-Z]+?)(\d{6})([CP])(\d{8})$")


RAW = {}  # 抓过的原始期权链（CBOE 或 Yahoo 转成的同样格式），期权大单页面直接复用，不用再抓一次
FRESH_MIN = None  # CBOE 数据最早可接受的日期（美东），由 main() 设置


def cboe_checked(t: str):
    """抓 CBOE 期权链，并检查是不是最新的。
    实测 CBOE 的免费接口只及时更新热门标的；冷门股票的数据可能停在几周前（时间戳可以看出来），这种要改用 Yahoo。"""
    j = cboe_get(f"options/{cboe_sym(t)}.json")
    ts = j.get("timestamp") or ""
    try:
        et = datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo("UTC")).astimezone(ET)
    except Exception:
        raise RuntimeError(f"CBOE 数据没有时间戳（{ts!r}）")
    if FRESH_MIN and et.strftime("%Y-%m-%d") < FRESH_MIN:
        raise RuntimeError(f"CBOE 数据过期（最后更新 {et:%Y-%m-%d %H:%M} ET）")
    return j


def chain_raw(t: str, now: datetime, max_days=None):
    """期权大单和全市场扫描用：先用 CBOE（检查是否最新），不行就用 Yahoo。"""
    if t in RAW:
        return RAW[t]
    try:
        j = cboe_checked(t)
    except Exception as e:
        log(f"  {t} CBOE 不可用（{e}），改用 Yahoo")
        j, _ = yahoo_raw(t, now, max_days=max_days)
    RAW[t] = j
    return j


def norm_cboe(t: str):
    j = cboe_checked(t)
    RAW[t] = j
    d = j["data"]
    base = t.replace(".", "").replace("-", "")
    roots = {base, base + "W"} if t in {"SPX", "NDX", "RUT", "VIX", "XSP", "DJX"} else {base}
    opts = []
    for o in d.get("options", []):
        m = OPT_RE.match(o.get("option", ""))
        # 只收标准合约：代码根必须等于标的本身（指数另收周度 W 系列），和 Claude 版一致，排除调整后合约（如 B1SPY…、NVDA1…）
        if not m or m.group(1) not in roots:
            continue
        opts.append({"option": "X" + m.group(2) + m.group(3) + m.group(4), "open_interest": o.get("open_interest") or 0, "iv": o.get("iv") or 0, "gamma": o.get("gamma") or 0})
    data = {k: d.get(k) for k in ("close", "current_price", "prev_day_close", "price_change_percent", "high", "low", "last_trade_time")}
    data["options"] = opts
    hist = None
    try:
        h = cboe_get(f"charts/historical/{cboe_sym(t)}.json")
        hist = [float(x["close"]) for x in h["data"]][-260:]
    except Exception as e:
        log(f"  {t} 历史价格取不到（CBOE）：{e}")
    return {"src": "cboe", "root": "X", "timestamp": j.get("timestamp"), "data": data}, hist


def bs_gamma(S, K, T, iv, r=0.04):
    if iv <= 0 or T <= 0 or S <= 0:
        return 0.0
    v = iv * math.sqrt(T)
    d1 = (math.log(S / K) + (r + iv * iv / 2) * T) / v
    return math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi) / (S * v)


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def yahoo_raw(t: str, now: datetime, max_days=None):
    """用 yfinance 拼出和 CBOE 同样格式的期权链（成交量、未平仓量、买卖价、最后成交价、隐含波动率；delta 和 gamma 用 Black-Scholes 自算）。"""
    import yfinance as yf

    ysym = "^" + t if t in {"SPX", "NDX", "RUT", "VIX"} else t
    tk = yf.Ticker(ysym)
    h = tk.history(period="1y", auto_adjust=False)
    if h.empty:
        raise RuntimeError(f"Yahoo 没有 {t} 的行情")
    closes = [float(x) for x in h["Close"].tolist()]
    last_day = h.index[-1].date()
    today = now.date()
    fi = tk.fast_info
    cur = float(fi.get("lastPrice") or closes[-1])
    close, prev = closes[-1], closes[-2]
    hi, lo = float(h["High"].iloc[-1]), float(h["Low"].iloc[-1])
    S = cur or close
    root = t.replace(".", "").replace("-", "")
    opts = []
    for exp in tk.options:
        ex = datetime.strptime(exp, "%Y-%m-%d").replace(hour=16, tzinfo=ET)
        days = (ex - now).total_seconds() / 86400
        if days <= 0 or (max_days and days > max_days):
            continue
        T = days / 365
        try:
            ch = tk.option_chain(exp)
        except Exception as e:
            log(f"  {t} {exp} 期权链取不到：{e}")
            continue
        yy = ex.strftime("%y%m%d")
        for cp, df in (("C", ch.calls), ("P", ch.puts)):
            for _, row in df.iterrows():
                num = lambda k: (0 if row.get(k) is None or pd.isna(row.get(k)) else float(row.get(k)))
                K = float(row["strike"])
                iv = num("impliedVolatility")
                if iv < 0.01 or iv > 5:
                    iv = 0.0
                g = bs_gamma(S, K, T, iv) if iv else 0.0
                delta = None
                if iv:
                    d1 = (math.log(S / K) + (0.04 + iv * iv / 2) * T) / (iv * math.sqrt(T))
                    delta = ncdf(d1) if cp == "C" else ncdf(d1) - 1
                opts.append({"option": f"{root}{yy}{cp}{int(round(K * 1000)):08d}", "open_interest": int(num("openInterest")), "volume": int(num("volume")),
                             "iv": iv, "gamma": g, "delta": delta, "bid": num("bid"), "ask": num("ask"), "last_trade_price": num("lastPrice")})
        time.sleep(0.2)
    base = prev if last_day == today else close
    data = {"close": close, "current_price": cur, "prev_day_close": prev if last_day == today else close, "price_change_percent": (cur / base - 1) * 100 if base else None,
            "high": hi, "low": lo, "last_trade_time": f"{last_day}T16:00:00", "options": opts}
    return {"src": "yahoo", "root": root, "timestamp": now.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M:%S"), "data": data}, closes[-260:]


def norm_yahoo(t: str, now: datetime):
    j, closes = yahoo_raw(t, now)
    RAW[t] = j
    d = j["data"]
    opts = []
    for o in d["options"]:
        m = OPT_RE.match(o["option"])
        if not m or not o["open_interest"] or not o["iv"]:
            continue
        opts.append({"option": "X" + m.group(2) + m.group(3) + m.group(4), "open_interest": o["open_interest"], "iv": o["iv"], "gamma": o["gamma"]})
    data = {k: d[k] for k in ("close", "current_price", "prev_day_close", "price_change_percent", "high", "low", "last_trade_time")}
    data["options"] = opts
    return {"src": "yahoo", "root": "X", "timestamp": j["timestamp"], "data": data}, closes


def quote_only(t: str, now: datetime):
    """Close / prev close / last trade time for a leveraged ETF."""
    try:
        j = cboe_get(f"options/{t}.json")
        d = j["data"]
        return {k: d.get(k) for k in ("close", "prev_day_close", "last_trade_time", "current_price")}, "cboe"
    except Exception as e:
        log(f"  {t} CBOE 报价取不到：{e}，改用 Yahoo")
    import yfinance as yf

    h = yf.Ticker(t).history(period="5d", auto_adjust=False)
    closes = h["Close"].tolist()
    last_day = h.index[-1].date()
    return {"close": float(closes[-1]), "prev_day_close": float(closes[-2]), "last_trade_time": f"{last_day}T16:00:00"}, "yahoo"


def fetch_ticker(t: str, now: datetime, prefer: str):
    errs = []
    order = ["cboe", "yahoo"] if prefer != "yahoo" else ["yahoo", "cboe"]
    for src in order:
        try:
            raw, hist = norm_cboe(t) if src == "cboe" else norm_yahoo(t, now)
            n = sum(1 for o in raw["data"]["options"] if o["open_interest"] > 0)
            if n == 0:
                raise RuntimeError("期权链为空")
            if hist is None and src == "cboe":
                try:
                    _, hist = norm_yahoo_hist(t)
                except Exception:
                    pass
            log(f"  {t}: {src}，{n} 个有未平仓量的合约")
            return raw, hist, errs
        except Exception as e:
            errs.append(f"{src}: {e}")
            log(f"  {t} {src} 失败：{e}")
    raise RuntimeError("；".join(errs))


def norm_yahoo_hist(t):
    import yfinance as yf

    h = yf.Ticker(t).history(period="1y", auto_adjust=False)
    return None, [float(x) for x in h["Close"].tolist()][-260:]


# ---------------------------------------------------------------- watchlist
def read_watchlist():
    if not WATCH.exists():
        return []
    out = []
    for line in WATCH.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip().upper()
        if line and re.fullmatch(r"[A-Z][A-Z.\-]{0,9}", line) and line not in out:
            out.append(line)
    return out


def write_watchlist(spec: str):
    ticks = []
    for x in re.split(r"[\s,，;；]+", spec.upper()):
        x = x.strip().lstrip("$^")
        if x and re.fullmatch(r"[A-Z][A-Z.\-]{0,9}", x) and x not in ticks and x not in ("SPY", "QQQ"):
            ticks.append(x)
    ticks = ticks[:MAX_WATCH]
    WATCH.parent.mkdir(parents=True, exist_ok=True)
    WATCH.write_text("# 自选股代码，每行一个（最多 %d 个）。网页上的“更新”按钮会改写这个文件。\n" % MAX_WATCH + "\n".join(ticks) + "\n", encoding="utf-8")
    return ticks


# ---------------------------------------------------------------- tracking
TRACK_COLS = ["报告日期 date", "时段 session", "标的 ticker", "方向 dir", "价位 level", "类型 type", "报告时价格 price",
              "预测碰到 p_touch", "预测收在外侧 p_close", "评估日 eval_date", "实际碰到 touched", "实际收在外侧 closed_beyond",
              "评估日收盘 eval_close", "报告时日高 rep_high", "报告时日低 rep_low", "数据源 src",
              "原始预测碰到 p_touch_raw", "原始预测收在外侧 p_close_raw"]
# “预测碰到 / 预测收在外侧”是报告上显示的几率（校准后）；“原始预测……”是随机游走模型的原始几率，校准只用原始几率拟合。
# 加入校准之前的行没有原始列，读入时用前两列补上（那时显示的就是原始几率）。


def track_read():
    if not TRACK.exists():
        return []
    with TRACK.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))[1:]
    for r in rows:
        if len(r) < 18:
            r += [""] * (16 - len(r)) + [r[7], r[8]]
    return rows


def track_write(rows):
    with TRACK.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(TRACK_COLS)
        w.writerows(rows)


def track_eval(rows, state, today):
    """Post-market: fill rows whose eval date is today (same rules as the Claude task's track.py)."""
    n = 0
    for r in rows:
        if r[9] != today or r[10] != "待定":
            continue
        s = state.get(r[2])
        if not s:
            continue
        H, L, C, K = s["dayHi"], s["dayLo"], s["dayClose"], float(r[4])
        rep_hi = float(r[13]) if r[13] not in ("", None) else None
        rep_lo = float(r[14]) if r[14] not in ("", None) else None
        if r[3] == "跌破":
            if rep_lo is not None and rep_lo <= K:
                touched = "是" if L < rep_lo else "不确定"
            else:
                touched = "是" if L <= K else "否"
            beyond = "是" if C < K else "否"
        else:
            if rep_hi is not None and rep_hi >= K:
                touched = "是" if H > rep_hi else "不确定"
            else:
                touched = "是" if H >= K else "否"
            beyond = "是" if C > K else "否"
        r[10], r[11], r[12] = touched, beyond, round(C, 2)
        n += 1
    return n


def track_new(state, results):
    seg = {"pre": "盘前", "mid": "盘中 " + state["time"], "post": "盘后"}[state["mode"]]
    src = {a["t"]: a["src"] for a in results}
    out = []
    for a in results:
        s = state[a["t"]]
        for l in s["lv"]:
            out.append([state["date"], seg, a["t"], "升穿" if l["dir"] == "up" else "跌破", l["K"], l["type"], s["S"],
                        f"{round(l['touch'] * 100)}%", f"{round(l['close'] * 100)}%", state["horizon"], "待定", "待定", "",
                        "" if s["hi"] is None else s["hi"], "" if s["lo"] is None else s["lo"], src[a["t"]],
                        f"{round(l.get('touchRaw', l['touch']) * 100)}%", f"{round(l.get('closeRaw', l['close']) * 100)}%"])
    return out


def track_dedupe(rows):
    """频繁手动更新会让同一标的在短时间内重复记很多行，把胜率统计拉偏。
    规则：同一天、同一标的、同一时段类型（盘前 / 盘中 / 盘后）的报告，60 分钟内只保留最后一份的行。"""
    def minute(seg):
        m = re.search(r"(\d{1,2}):(\d{2})", seg)
        return int(m.group(1)) * 60 + int(m.group(2)) if m else None
    groups = {}
    for i, r in enumerate(rows):
        typ = r[1].split(" ")[0]
        groups.setdefault((r[0], typ, r[2]), {}).setdefault(r[1], []).append(i)
    drop = set()
    for g in groups.values():
        segs = sorted(g, key=lambda x: minute(x) if minute(x) is not None else -1)
        keep_t = None
        for seg in reversed(segs):  # newest first
            t = minute(seg)
            if keep_t is None or t is None or keep_t - t >= 60:
                keep_t = t if t is not None else keep_t
                if t is None and keep_t is not None and seg != segs[-1]:
                    drop.update(g[seg]); continue
                continue
            drop.update(g[seg])
    out, seen = [], {}
    for i, r in enumerate(rows):  # 同一份报告重复写入的完全相同的行，只留最后一次
        if i in drop:
            continue
        k = tuple(r[:6])
        if k in seen:
            out[seen[k]] = None
        seen[k] = len(out)
        out.append(r)
    return [r for r in out if r is not None]


def track_summary(rows, cal=None):
    """按类型、标的分组：实际碰到率 vs 原始预测平均 vs 校准后预测平均（用当前的校准参数换算全部行），显示在网页上。"""
    import calib

    cal = cal or {}
    groups = {}
    for r in rows:
        if r[10] not in ("是", "否"):
            continue
        pt, pc = float(r[16].rstrip("%")) / 100, float(r[17].rstrip("%")) / 100
        ct = calib.apply(pt, cal.get("touch"))
        cc = min(ct, calib.apply(pc, cal.get("close")))
        for key in ("all", r[5], r[2]):
            g = groups.setdefault(key, {"n": 0, "hit": 0, "pred": 0.0, "cal": 0.0, "nb": 0, "beyond": 0, "predb": 0.0, "calb": 0.0})
            g["n"] += 1
            g["hit"] += r[10] == "是"
            g["pred"] += pt
            g["cal"] += ct
            if r[11] in ("是", "否"):
                g["nb"] += 1
                g["beyond"] += r[11] == "是"
                g["predb"] += pc
                g["calb"] += cc
    return {k: {"n": g["n"], "hit": round(g["hit"] / g["n"], 3), "pred": round(g["pred"] / g["n"], 3), "cal": round(g["cal"] / g["n"], 3),
                "beyond": round(g["beyond"] / g["nb"], 3) if g["nb"] else None, "predBeyond": round(g["predb"] / g["nb"], 3) if g["nb"] else None,
                "calBeyond": round(g["calb"] / g["nb"], 3) if g["nb"] else None}
            for k, g in groups.items()}


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scheduled", action="store_true")
    ap.add_argument("--tickers", default=None, help="新的自选股清单（逗号或空格分隔）；不填则沿用 config/watchlist.txt")
    ap.add_argument("--source", default=os.environ.get("GEX_SOURCE", "cboe"), choices=["cboe", "yahoo"])
    ap.add_argument("--no-events", action="store_true")
    args = ap.parse_args()

    now = pd.Timestamp(os.environ["GEX_NOW"], tz=ET) if os.environ.get("GEX_NOW") else pd.Timestamp.now(tz=ET)  # GEX_NOW 只用于测试
    dec = decide(now, args.scheduled)
    log(json.dumps(dec, ensure_ascii=False))
    if dec["action"] != "run":
        log("跳过：" + dec["reason"])
        return 0
    global FRESH_MIN
    import exchange_calendars as _xc
    _cal = _xc.get_calendar("XNYS")
    # 盘前用的是上一个交易日收盘后的数据；其余时段要求是当天（报告所属交易日）的数据
    FRESH_MIN = _cal.previous_session(dec["session"]).strftime("%Y-%m-%d") if dec["mode"] == "pre" else dec["session"]

    spec = (args.tickers or "").strip()
    if spec.lower() in ("none", "-", "clear"):
        watch = write_watchlist("")  # 网页上清空了自选股
    elif spec:
        watch = write_watchlist(spec)
    else:
        watch = read_watchlist()
    log("自选股：" + (", ".join(watch) or "（无）"))

    nowdt = now.to_pydatetime()
    tickers, fetch_errors, sources = [], [], {}
    for t, bull, bear in CORE + [(w, None, None) for w in watch]:
        try:
            raw, hist, errs = fetch_ticker(t, nowdt, args.source)
            sources[t] = raw["src"]
            if errs:
                fetch_errors.append({"t": t, "error": "；".join(errs), "recovered": True})
            etf = {}
            if bull:
                etf["bull"], _ = quote_only(bull, nowdt)
                etf["bear"], _ = quote_only(bear, nowdt)
            tickers.append({"t": t, "bull": bull, "bear": bear, "raw": raw, "hist": hist, "etf": etf})
        except Exception as e:
            fetch_errors.append({"t": t, "error": str(e), "recovered": False})
    if not any(x["t"] in ("SPY", "QQQ") for x in tickers):
        log("SPY 和 QQQ 都取不到数据，本次不更新")
        (DATA / "last_error.json").write_text(json.dumps({"time": dec["et_now"], "errors": fetch_errors}, ensure_ascii=False, indent=1), encoding="utf-8")
        return 1

    prev = None
    latest = DATA / "latest.json"
    if latest.exists():
        try:
            prev = json.loads(latest.read_text(encoding="utf-8")).get("state")
        except Exception:
            prev = None

    # 盘后报告如果是在交易日之后才算的（定时任务拖到第二天凌晨、或周末 / 假日手动运行），
    # 计算时把“当前时间”定在该交易日的 23:59，几率和期权剩余天数才和当晚算的一致
    cnow = now
    if dec["mode"] == "post" and dec["session"] != now.strftime("%Y-%m-%d"):
        cnow = pd.Timestamp(dec["session"] + " 23:59", tz=ET)
    run = {"mode": dec["mode"], "horizon": dec["horizon"], "close": dec["close"], "hzLen": dec["hz_len"], "session": dec["session"],
           "now": {"y": cnow.year, "m": cnow.month, "d": cnow.day, "H": cnow.hour, "M": cnow.minute}}
    p = subprocess.run(["node", str(ROOT / "scripts" / "compute.mjs")], input=json.dumps({"run": run, "tickers": tickers}),
                       capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        log(p.stderr)
        raise SystemExit("compute.mjs 出错")
    res = json.loads(p.stdout)
    state = res["state"]
    # 几率校准：用跟踪表里已评估的行修正随机游走几率（样本不够时不改），原始值保存在 touchRaw / closeRaw
    sys.path.insert(0, str(ROOT / "scripts"))
    import calib

    cal = calib.fit(track_read())
    calib.apply_all(res["results"], cal)
    calib.apply_all(state, cal)
    log(f"几率校准：依据 {cal['n']} 行、{cal['days']} 个评估日；碰到 {cal['touch']}，收在外侧 {cal['close']}")
    state["label_mode"] = dec["mode"]

    events, ev_err, watch_news = None, None, None
    if not args.no_events:
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import events as evmod

            events = evmod.collect(now=now, mode=dec["mode"], session=dec["session"], horizon=dec["horizon"], watch=watch)
            if watch:
                try:
                    watch_news = evmod.watch_news(watch, now)
                except Exception as e:
                    log("自选股新闻抓取失败：" + str(e))
        except Exception as e:
            ev_err = str(e)
            log("事件抓取失败：" + ev_err)

    # 期权大单：SPY / QQQ / IWM、8 家大型科技股和自选股
    flow = None
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import flow as flowmod
        from events import MEGA

        ftick = list(dict.fromkeys(["SPY", "QQQ", "IWM"] + MEGA + watch))
        flow = flowmod.collect(ftick, dec["session"], nowdt, lambda t: chain_raw(t, nowdt), RAW, log)
        log(f"期权大单：{len(flow['results'])} 只标的，{sum(len(r['top']) for r in flow['results'])} 个异动合约")
    except Exception as e:
        log("期权大单失败：" + str(e))

    # 全市场期权异动：不含上面已覆盖的标的
    market, market_err = None, None
    try:
        import exchange_calendars as xc
        import market as mkmod
        import events as evmod2

        mcal = xc.get_calendar("XNYS")
        covered = set(["SPY", "QQQ", "IWM"] + evmod2.MEGA + watch)
        market = mkmod.scan(dec["session"], nowdt, mcal, http(), lambda t: chain_raw(t, nowdt, max_days=250), covered,
                            names_fn=evmod2.company_name, earn_fn=lambda: mkmod.earnings_soon(http(), mcal, dec["session"], log=log), log=log)
        log(f"全市场：列出 {len(market['items'])} 只，其中标记异动 {sum(1 for x in market['items'] if x['flag'])} 只")
    except Exception as e:
        market_err = str(e)[:300]
        log("全市场扫描失败：" + market_err)

    # tracking
    rows = track_read()
    filled = track_eval(rows, state, dec["session"]) if dec["mode"] == "post" else 0
    # 盘中自动更新不写跟踪表（一天会跑二十多次，同一价位重复记录会把统计拉偏）；手动更新和盘后报告照常写
    new = [] if dec.get("live") else track_new(state, res["results"])
    # 同一分钟重复运行：先去掉同一报告标签的旧行
    keys = {(r[0], r[1], r[2]) for r in new}
    rows = [r for r in rows if (r[0], r[1], r[2]) not in keys] + new
    rows = track_dedupe(rows)
    track_write(rows)

    # 方向信号跟踪（试验）：只在盘后报告记录和回填
    import signals as sigmod

    sig_filled = 0
    try:
        if dec["mode"] == "post":
            import exchange_calendars as xc2

            c2 = xc2.get_calendar("XNYS")
            nxt = c2.next_session(pd.Timestamp(dec["session"])).strftime("%Y-%m-%d")
            sig_filled, sig_sum = sigmod.update(dec["session"], nxt, state, (flow or {}).get("results"))
            log(f"方向信号：回填 {sig_filled} 行")
        sig_sum = sigmod.summary()
    except Exception as e:
        log("方向信号失败：" + str(e))
        sig_sum = None

    report = {
        "generated": now.strftime("%Y-%m-%d %H:%M ET"),
        "generated_utc": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
        "trigger": ("live" if dec.get("live") else "scheduled") if args.scheduled else "manual",
        "mode": dec["mode"], "session": dec["session"], "horizon": dec["horizon"], "close": dec["close"],
        "calNote": dec["cal_note"], "isOpex": res["isOpex"],
        "core": [a for a in res["results"] if a["t"] in ("SPY", "QQQ")],
        "watch": [a for a in res["results"] if a["t"] not in ("SPY", "QQQ")],
        "watchlist": watch,
        "errors": fetch_errors + [{"t": e["t"], "error": e["error"], "recovered": False} for e in res["errors"]],
        "events": events, "eventsError": ev_err, "watchNews": watch_news, "flow": flow, "market": market, "marketError": market_err,
        "prev": prev, "state": state,
        "tracking": {"filled": filled, "rows": len(rows), "summary": track_summary(rows, cal), "calib": cal},
        "signals": sig_sum,
    }
    REPORTS.mkdir(parents=True, exist_ok=True)
    name = f"{now:%Y-%m-%d-%H%M}-{'live' if dec.get('live') else dec['mode']}.json"
    if dec.get("live"):  # 盘中自动更新：同一天只保留最新一份，历史菜单不会被挤满
        for f in REPORTS.glob(now.strftime("%Y-%m-%d") + "-*-live.json"):
            f.unlink()
    (REPORTS / name).write_text(json.dumps(report, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    latest.write_text(json.dumps(report, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    cutoff = (now - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    for f in REPORTS.glob("*.json"):
        if f.name[:10] < cutoff:
            f.unlink()
    idx = sorted((f.name for f in REPORTS.glob("*.json")), reverse=True)
    (DATA / "index.json").write_text(json.dumps(idx), encoding="utf-8")
    (DATA / "last_error.json").unlink(missing_ok=True)
    log(f"完成：{name}；回填 {filled} 行；跟踪表共 {len(rows)} 行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
