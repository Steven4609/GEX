"""全市场期权异动扫描（网页“期权大单”页最上面的“全市场异动股”）。

思路：免费数据里没有现成的全市场异动清单，所以分三步做。
  1. 今天各标的的期权成交：Cboe 旗下 4 家期权交易所（Cboe Options、BZX、C2、EDGX）官网公布的当天逐合约成交量 CSV，
     盘中实时更新。这 4 家约占全美期权成交的四分之一，用每只标的在 OCC 数据里的 Cboe 份额，折算成全市场成交量。
  2. 平时的成交水平：OCC（美国期权清算公司）每天公布每只标的前一交易日在各交易所的成交量（隔天才有）。
     保存最近 20 个交易日，算每只标的的 20 日平均成交量。今天的折算成交量 ÷ 20 日均量 = 成交倍数。
  3. 对成交倍数最高、或单个合约成交金额特别大的约 40 只标的，抓 CBOE 期权链（有未平仓量和 delta），
     用和“重点标的”相同的规则找异动合约（scripts/flow.py 的 scan）。
  最后打“期权异动”标记：成交倍数 ≥ 3 且新开仓大单金额 ≥ $100 万，或成交倍数 ≥ 5。

OCC 每天的数据存在 data/occ/YYYY-MM-DD.csv.gz（只存当天成交 ≥ 100 张的标的），保留 40 个文件。
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import math
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OCC_DIR = ROOT / "data" / "occ"
CBOE_MKTS = ("cone", "opt", "ctwo", "exo")            # Cboe Options、BZX、C2、EDGX
CBOE_EX = {"CBOE", "BATS", "C2", "EDGX"}              # 同样 4 家在 OCC 数据里的名字
INDEXES = {"SPX", "SPXW", "SPXPM", "XSP", "VIX", "VIXW", "NDX", "NDXP", "RUT", "RUTW", "MRUT", "DJX", "XND", "OEX", "XEO", "SPXEW"}
HIST_DAYS = 20
KEEP_FILES = 40


# ---------------------------------------------------------------- OCC history
def occ_day(sess, day: str):
    """一个交易日每只标的的成交：{标的: [总张数, call, put, Cboe 4 家张数]}。OCC 每笔成交按买卖双方各记一次，这里除以 2。"""
    f = OCC_DIR / f"{day}.csv.gz"
    if f.exists():
        out = {}
        with gzip.open(f, "rt", encoding="utf-8") as fh:
            for r in csv.reader(fh):
                out[r[0]] = [int(x) for x in r[1:5]]
        return out
    url = ("https://marketdata.theocc.com/volume-query?reportDate=" + day.replace("-", "") +
           "&format=csv&volumeQueryType=O&symbolType=ALL&symbol=&reportType=D&accountType=ALL&productKind=ALL&porc=BOTH")
    x = sess.get(url, timeout=90)
    if x.status_code != 200 or not x.text.startswith("quantity"):
        return None
    acc = defaultdict(lambda: [0, 0, 0, 0])
    for r in csv.reader(io.StringIO(x.text)):
        if len(r) < 6 or not r[0].isdigit():
            continue
        q = int(r[0])
        a = acc[r[1]]
        a[0] += q
        a[1 if r[4] == "C" else 2] += q
        if r[5] in CBOE_EX:
            a[3] += q
    out = {u: [v // 2 for v in a] for u, a in acc.items() if a[0] // 2 >= 100}
    OCC_DIR.mkdir(parents=True, exist_ok=True)
    with gzip.open(f, "wt", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        for u in sorted(out):
            w.writerow([u] + out[u])
    return out


def occ_history(sess, session: str, cal, log=print):
    """最近 20 个已公布的交易日（不含今天）。缺的文件会补抓，第一次运行要抓 20 天，约 1 分钟。"""
    days = []
    d = cal.previous_session(session)
    tries = 0
    while len(days) < HIST_DAYS and tries < HIST_DAYS + 10:
        tries += 1
        ds = d.strftime("%Y-%m-%d")
        data = occ_day(sess, ds)
        if data is not None:
            days.append((ds, data))
        elif not days:
            log(f"  OCC {ds} 还没公布，往前找")
        d = cal.previous_session(d)
        time.sleep(0.3)
    files = sorted(OCC_DIR.glob("*.csv.gz"))
    for f in files[:-KEEP_FILES]:
        f.unlink()
    return days


# ---------------------------------------------------------------- today's Cboe-group volume
def cboe_today(sess):
    """{标的: {"vol": 张数, "call": .., "put": .., "prem": 金额, "contracts": [(合约描述, 张数, 金额), ...]}}"""
    agg = defaultdict(lambda: {"vol": 0, "call": 0, "put": 0, "prem": 0.0, "big": defaultdict(lambda: [0, 0.0])})
    for mkt in CBOE_MKTS:
        x = sess.get(f"https://www.cboe.com/us/options/market_statistics/symbol_data/csv/?mkt={mkt}", timeout=90)
        x.raise_for_status()
        for r in csv.DictReader(io.StringIO(x.text)):
            try:
                v = int(r["Volume"])
                px = float(r["Last Price"] or 0)
            except Exception:
                continue
            if v <= 0:
                continue
            a = agg[r["Symbol"]]
            a["vol"] += v
            a["call" if r["Call/Put"] == "C" else "put"] += v
            a["prem"] += v * px * 100
            k = (r["Call/Put"], r["Expiration"], float(r["Strike Price"]))
            a["big"][k][0] += v
            a["big"][k][1] += v * px * 100
        time.sleep(0.5)
    return agg


# ---------------------------------------------------------------- scan
def scan(session: str, now: datetime, cal, sess, chain_getter, exclude, names_fn=None, earn_fn=None, log=print, max_chains=30):
    import flow as flowmod

    hist = occ_history(sess, session, cal, log)
    if len(hist) < 5:
        raise RuntimeError(f"OCC 历史数据不足（只有 {len(hist)} 天）")
    last_day, last = hist[0]
    avg = defaultdict(float)
    for _, data in hist:
        for u, v in data.items():
            avg[u] += v[0] / len(hist)
    today = cboe_today(sess)
    if sum(a["vol"] for a in today.values()) < 1_000_000:
        raise RuntimeError("Cboe 官网的当天成交数据还没开始或已清空（开盘前、或半夜之后运行时会这样）")
    rows = []
    for u, a in today.items():
        if u in INDEXES or u in exclude or not u.isalpha():
            continue
        lv = last.get(u)
        share = lv[3] / lv[0] if lv and lv[0] >= 2000 and lv[3] > 0 else 0.25
        share = min(max(share, 0.08), 0.9)
        est = a["vol"] / share
        base = avg.get(u, 0)
        if est < 5000:
            continue
        rvol = est / base if base >= 300 else None
        bigc = max(a["big"].items(), key=lambda kv: kv[1][1])
        rows.append({"t": u, "est": round(est), "cboe": a["vol"], "share": round(share, 3), "avg": round(base), "rvol": None if rvol is None else round(rvol, 2),
                     "callShare": round(a["call"] / a["vol"], 3), "premCboe": round(a["prem"]), "maxContract": {"cp": bigc[0][0], "exp": bigc[0][1], "K": bigc[0][2], "vol": bigc[1][0], "prem": round(bigc[1][1])}})
    # candidates: highest volume multiples, plus names with one very large contract on the Cboe exchanges
    # 候选：成交倍数最高的 18 只、平时几乎没有期权成交而今天放量的 3 只、单个合约成交金额最大的 9 只（多为大公司的大单）
    by_rvol = sorted([r for r in rows if r["rvol"] is not None], key=lambda r: -r["rvol"])[:18]
    new_names = sorted([r for r in rows if r["rvol"] is None], key=lambda r: -r["est"])[:3]
    by_big = sorted(rows, key=lambda r: -r["maxContract"]["prem"])[:9]
    cand = {r["t"]: r for r in by_big + by_rvol + new_names}
    cands = list(cand.values())[:max_chains]
    log(f"  全市场：今天 Cboe 4 家有成交的标的 {len(today)} 只，候选 {len(cands)} 只；OCC 历史 {len(hist)} 天（最近 {last_day}）")
    out, errors = [], []
    for r in cands:
        try:
            j = chain_getter(r["t"])
            res, _ = flowmod.scan(r["t"], j, now)
        except Exception as e:
            errors.append({"t": r["t"], "error": str(e)[:160]})
            continue
        if not res["S"] or res["S"] < 3:
            continue
        newp = sum(x["prem"] for x in res["top"] if x["new"])
        newc = sum(x["prem"] for x in res["top"] if x["new"] and x["cp"] == "C")
        tot = (res["callPrem"] - res["zdCallPrem"]) + (res["putPrem"] - res["zdPutPrem"])
        # CBOE 期权链里的成交量是全市场合计（不止 Cboe 4 家），用它重算今天的成交量和成交倍数，比按份额折算准
        vol = res["callVol"] + res["putVol"]
        if vol < 2000:
            continue
        r["est"] = vol
        r["callShare"] = round(res["callVol"] / vol, 3)
        rv = r["rvol"] = round(vol / r["avg"], 2) if r["avg"] >= 300 else None
        flag = (rv is not None and ((rv >= 3 and newp >= 1e6) or rv >= 5)) or (rv is None and newp >= 1e6)
        big_new = newp >= 1e7
        score = (rv if rv is not None else 5) * math.log10(max(newp, 1e4) / 1e4 + 1) + (5 if big_new else 0)
        out.append({**r, "S": res["S"], "src": res["src"], "bigNew": big_new, "chg": res["chg"], "ts": res["ts"], "callPrem": res["callPrem"], "putPrem": res["putPrem"],
                    "zdCallPrem": res["zdCallPrem"], "zdPutPrem": res["zdPutPrem"], "premTotal": round(tot), "newPrem": round(newp), "newCall": round(newc),
                    "top": res["top"][:5], "most": res["most"], "flag": bool(flag), "score": round(score, 3)})
        time.sleep(0.5)
    out.sort(key=lambda x: (-(x["flag"] or x["bigNew"]), -x["score"]))
    out = out[:25]
    if names_fn:
        for x in out:
            try:
                x["name"] = names_fn(x["t"])
            except Exception:
                x["name"] = None
    if earn_fn:
        try:
            soon = earn_fn()
            for x in out:
                if x["t"] in soon:
                    x["earn"] = soon[x["t"]]
        except Exception as e:
            log(f"  财报日历：{e}")
    return {"session": session, "occDay": last_day, "histDays": len(hist), "nToday": len(today), "items": out, "errors": errors}


def earnings_soon(sess, cal, session: str, days=5, log=print):
    """未来几个交易日（含今天）公布财报的公司：{代码: 日期}。数据来自 Nasdaq 财报日历。"""
    out = {}
    d = cal.date_to_session(session, direction="next")
    for _ in range(days):
        ds = d.strftime("%Y-%m-%d")
        try:
            x = sess.get(f"https://api.nasdaq.com/api/calendar/earnings?date={ds}", timeout=30,
                         headers={"Accept": "application/json", "Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/"})
            for r in ((x.json().get("data") or {}).get("rows") or []):
                out.setdefault(r.get("symbol"), ds)
        except Exception as e:
            log(f"  Nasdaq 财报 {ds}: {e}")
        d = cal.next_session(d)
        time.sleep(0.3)
    return out
