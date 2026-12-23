"""期权大单 / 异动（网页“期权大单”页的数据）。

数据：CBOE 延迟行情的整条期权链。每个合约有当天累计成交量、未平仓量、最后成交价、买一 / 卖一价、
隐含波动率、delta。CBOE 免费数据没有逐笔成交，所以：
  - 看不到单笔大单（block / sweep），只能看“某合约当天累计成交”；
  - 买卖方向只能看“最后一笔成交价靠近卖价还是买价”，只代表最后一笔，不代表全天。

做什么：
  1. 每只标的：call / put 的成交量和成交金额（权利金），另外单独统计当天到期（0DTE）的部分。
  2. 异动合约：非当天到期、|delta| ≤ 0.95、成交 ≥ 500 张、金额够大，并且成交量 ≥ 原未平仓量 1.5 倍（大概率新开仓）；
     再加上金额特别大的合约。每只标的最多 8 个，按金额排序。
  3. 组合单提示：同一到期日、成交量相差 5% 以内的其他合约，列为“可能同一组合的其他腿”。
  4. 次日核对：把每个交易日列出的异动合约存进 data/flow_history.json；
     下一个交易日用最新的未平仓量（每天开盘前更新）对比，判断是否真的开了新仓。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
HIST = Path(__file__).resolve().parent.parent / "data" / "flow_history.json"
OPT = re.compile(r"^([A-Z]+?)(\d{6})([CP])(\d{8})$")
INDEX_ETF = {"SPY", "QQQ", "IWM", "DIA"}
KEEP_SESSIONS = 10


def scan(t: str, j: dict, now: datetime) -> dict:
    d = j["data"]
    S0 = d.get("current_price") or d.get("close")
    root = t.replace(".", "").replace("-", "")
    rows, oi_map = [], {}
    tot = {"C": [0, 0.0], "P": [0, 0.0]}
    zd = {"C": [0, 0.0], "P": [0, 0.0]}
    for o in d.get("options", []):
        m = OPT.match(o.get("option", ""))
        if not m or m.group(1) != root:
            continue
        oi = o.get("open_interest") or 0
        oi_map[o["option"]] = oi
        vol = o.get("volume") or 0
        if vol <= 0:
            continue
        exp = datetime.strptime(m.group(2), "%y%m%d").replace(hour=16, tzinfo=ET)
        days = (exp - now).total_seconds() / 86400
        if days < 0:
            continue
        cp, K = m.group(3), int(m.group(4)) / 1000
        bid, ask = o.get("bid") or 0, o.get("ask") or 0
        last = o.get("last_trade_price") or 0
        mid = (bid + ask) / 2 if bid and ask else 0
        px = last or mid
        prem = vol * px * 100
        tot[cp][0] += vol
        tot[cp][1] += prem
        if days < 1:
            zd[cp][0] += vol
            zd[cp][1] += prem
        side = None
        if last and bid and ask and ask > bid:
            pos = (last - bid) / (ask - bid)
            side = "ask" if pos >= 0.75 else "bid" if pos <= 0.25 else "mid"
        otm = (K / S0 - 1) * (1 if cp == "C" else -1) if S0 else None
        rows.append({"c": o["option"], "cp": cp, "K": K, "exp": exp.strftime("%Y-%m-%d"), "dte": round(days, 1), "vol": int(vol), "oi": int(oi),
                     "px": round(px, 2), "prem": round(prem), "iv": o.get("iv"), "delta": o.get("delta"), "side": side,
                     "otm": None if otm is None else round(otm * 100, 1)})
    big = 2e6 if t in INDEX_ETF else 5e5
    # 排除深度价内：|delta| > 0.95，或价内超过 30%（Yahoo 的深度价内合约隐含波动率常常失真，delta 不可靠）
    ok = lambda r: r["dte"] >= 1 and r["delta"] is not None and abs(r["delta"]) <= 0.95 and (r["otm"] is None or r["otm"] > -30)
    unusual = [r for r in rows if ok(r) and r["vol"] >= 500 and r["prem"] >= big and (r["oi"] == 0 or r["vol"] >= 1.5 * r["oi"])]
    whales = [r for r in rows if ok(r) and r["prem"] >= (2e7 if t in INDEX_ETF else 5e6)]
    # 先放金额最大的 3 个特大单（不论是否新开仓），再用异动合约补满 8 个
    pick = {r["c"]: r for r in sorted(whales, key=lambda r: -r["prem"])[:3]}
    for r in sorted(unusual, key=lambda r: -r["prem"]):
        if len(pick) >= 8:
            break
        pick.setdefault(r["c"], r)
    top = sorted(pick.values(), key=lambda r: -r["prem"])
    most = sorted([r for r in rows if ok(r)], key=lambda r: -r["prem"])[:3]  # 金额最大的 3 个合约（不论是否异动），供全市场列表参考
    for r in top:
        r["new"] = r["oi"] == 0 or r["vol"] >= 1.5 * r["oi"]
        legs = [x for x in rows if x["c"] != r["c"] and x["exp"] == r["exp"] and x["vol"] >= 300 and abs(x["vol"] - r["vol"]) <= 0.05 * r["vol"]]
        r["legs"] = [{"cp": x["cp"], "K": x["K"], "vol": x["vol"], "side": x["side"]} for x in sorted(legs, key=lambda x: -x["vol"])[:3]]
    return {"t": t, "S": S0, "chg": d.get("price_change_percent"), "ts": j.get("timestamp"), "src": j.get("src", "cboe"),
            "callVol": int(tot["C"][0]), "putVol": int(tot["P"][0]), "callPrem": round(tot["C"][1]), "putPrem": round(tot["P"][1]),
            "zdCallPrem": round(zd["C"][1]), "zdPutPrem": round(zd["P"][1]), "nUnusual": len(unusual), "top": top, "skew": skew(rows),
            "most": [{**r, "new": r["oi"] == 0 or r["vol"] >= 1.5 * r["oi"]} for r in most]}, oi_map


def skew(rows):
    """隐含波动率偏斜：最接近 30 天（7–45 天内）的到期日里，delta 约 -0.25 的 put 与 delta 约 0.25 的 call
    的隐含波动率之差（百分点）。数值越大，说明市场越愿意多付钱买下跌保护。取不到时返回 None。"""
    exps = {}
    for r in rows:
        if 7 <= r["dte"] <= 45 and r["iv"] and r["delta"] is not None:
            exps.setdefault(r["exp"], []).append(r)
    if not exps:
        return None
    best = min(exps, key=lambda e: abs(exps[e][0]["dte"] - 30))
    puts = [r["iv"] for r in exps[best] if r["cp"] == "P" and -0.35 <= r["delta"] <= -0.15]
    calls = [r["iv"] for r in exps[best] if r["cp"] == "C" and 0.15 <= r["delta"] <= 0.35]
    if not puts or not calls:
        return None
    return round((sum(puts) / len(puts) - sum(calls) / len(calls)) * 100, 2)


def load_hist():
    try:
        return json.loads(HIST.read_text(encoding="utf-8"))
    except Exception:
        return {}


def confirm(hist: dict, session: str, oi_maps: dict) -> dict | None:
    """用今天的未平仓量核对上一个交易日列出的异动合约。"""
    prev = sorted(k for k in hist if k < session)
    if not prev:
        return None
    ps = prev[-1]
    out = []
    for it in hist[ps]:
        m = oi_maps.get(it["t"])
        if m is None or it["c"] not in m:
            continue
        now_oi = m[it["c"]]
        dlt = now_oi - it["oi"]
        status = "opened" if dlt >= 0.5 * it["vol"] else "partly" if dlt > 0.1 * it["vol"] else "notOpened"
        out.append({**it, "oiNow": now_oi, "dOi": dlt, "status": status})
    out.sort(key=lambda x: -x["prem"])
    return {"session": ps, "items": out}


def save_hist(hist: dict, session: str, results: list):
    hist[session] = [{"t": r["t"], "c": x["c"], "cp": x["cp"], "K": x["K"], "exp": x["exp"], "vol": x["vol"], "oi": x["oi"], "prem": x["prem"], "side": x["side"]}
                     for r in results for x in r["top"] if x["exp"] > session]
    for k in sorted(hist)[:-KEEP_SESSIONS]:
        del hist[k]
    HIST.write_text(json.dumps(hist, separators=(",", ":")), encoding="utf-8")


def collect(tickers, session: str, now: datetime, getter, cache: dict, log=print):
    """getter(t) 返回 CBOE 原始 JSON；cache 里已有的（GEX 计算时抓过的）直接用。"""
    results, errors, oi_maps = [], [], {}
    for t in tickers:
        try:
            j = cache.get(t) or getter(t)
            r, oi_map = scan(t, j, now)
            results.append(r)
            oi_maps[t] = oi_map
        except Exception as e:
            errors.append({"t": t, "error": str(e)[:200]})
            log(f"  期权大单 {t}: {e}")
    hist = load_hist()
    conf = confirm(hist, session, oi_maps)
    if results:
        save_hist(hist, session, results)
    return {"results": results, "errors": errors, "confirm": conf, "session": session}
