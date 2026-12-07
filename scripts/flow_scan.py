"""期权大单 / 异动扫描（试验版，结果只打印到日志，不改网页和数据文件）。

数据：CBOE 延迟行情（约 15 分钟延迟）的整条期权链，每个合约有当天累计成交量、未平仓量、
最后成交价、买一 / 卖一价、隐含波动率、delta。
CBOE 免费数据没有逐笔成交，所以：
  - 看不到单笔大单（block / sweep），只能看“某合约当天累计成交”；
  - 买卖方向只能用“最后一笔成交价靠近卖价还是买价”粗略推测，不代表全天的成交。

用法：python scripts/flow_scan.py SPY QQQ NVDA ...
"""
import json
import re
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from curl_cffi import requests as creq

ET = ZoneInfo("America/New_York")
S = creq.Session(impersonate="chrome")
OPT = re.compile(r"^([A-Z]+?)(\d{6})([CP])(\d{8})$")
INDEX_ETF = {"SPY", "QQQ", "IWM", "DIA"}


def get(t):
    r = S.get(f"https://cdn.cboe.com/api/global/delayed_quotes/options/{t}.json", timeout=60, headers={"Referer": "https://www.cboe.com/"})
    r.raise_for_status()
    return r.json()


def scan(t, now, keys_printed=[False]):
    j = get(t)
    d = j["data"]
    S0 = d.get("current_price") or d.get("close")
    if not keys_printed[0] and d.get("options"):
        print("FIELDS", sorted(d["options"][0].keys()), file=sys.stderr)
        keys_printed[0] = True
    rows = []
    tot = {"C": [0, 0.0], "P": [0, 0.0]}
    zd = {"C": [0, 0.0], "P": [0, 0.0]}  # 当天到期（0DTE）单独统计
    for o in d.get("options", []):
        m = OPT.match(o.get("option", ""))
        if not m or m.group(1) != t:
            continue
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
        oi = o.get("open_interest") or 0
        spread = ask - bid
        side = None
        if last and bid and ask and spread > 0:
            pos = (last - bid) / spread
            side = "ask" if pos >= 0.75 else "bid" if pos <= 0.25 else "mid"
        otm = (K / S0 - 1) * (1 if cp == "C" else -1)
        rows.append({"c": o["option"], "cp": cp, "K": K, "exp": exp.strftime("%Y-%m-%d"), "dte": round(days, 1), "vol": vol, "oi": oi,
                     "voi": round(vol / oi, 2) if oi else None, "px": px, "bid": bid, "ask": ask, "prem": round(prem), "iv": o.get("iv"),
                     "delta": o.get("delta"), "side": side, "otm": round(otm * 100, 1)})
    big = 2e6 if t in INDEX_ETF else 5e5
    # 异动：非当天到期、成交量 >= 500 张、金额够大、成交量明显超过原有未平仓量（大概率是新开仓）；
    # 排除深度价内（|delta| > 0.95，多为换仓、合成或做市对冲）
    ok = lambda r: r["dte"] >= 1 and r["delta"] is not None and abs(r["delta"]) <= 0.95
    unusual = [r for r in rows if ok(r) and r["vol"] >= 500 and r["prem"] >= big and (r["oi"] == 0 or r["vol"] >= 1.5 * r["oi"])]
    whales = [r for r in rows if ok(r) and r["prem"] >= (2e7 if t in INDEX_ETF else 5e6)]
    pick = {r["c"]: r for r in sorted(unusual, key=lambda r: -r["prem"])[:8]}
    for r in sorted(whales, key=lambda r: -r["prem"])[:5]:
        pick.setdefault(r["c"], r)
    top = sorted(pick.values(), key=lambda r: -r["prem"])
    # 可能的组合单：同一到期日、成交量相差 5% 以内的另一条腿
    for r in top:
        legs = [x for x in rows if x["c"] != r["c"] and x["exp"] == r["exp"] and x["vol"] >= 300 and abs(x["vol"] - r["vol"]) <= 0.05 * r["vol"]]
        r["legs"] = [f'{x["cp"]}{x["K"]:g}({x["vol"]:.0f},{x["side"]})' for x in legs[:3]]
    return {"t": t, "S": S0, "chg": d.get("price_change_percent"), "ts": j.get("timestamp"),
            "callVol": tot["C"][0], "putVol": tot["P"][0], "callPrem": round(tot["C"][1]), "putPrem": round(tot["P"][1]),
            "pcVol": round(tot["P"][0] / tot["C"][0], 2) if tot["C"][0] else None,
            "pcPrem": round(tot["P"][1] / tot["C"][1], 2) if tot["C"][1] else None,
            "zdCallPrem": round(zd["C"][1]), "zdPutPrem": round(zd["P"][1]),
            "nUnusual": len(unusual), "top": top}


def main():
    now = datetime.now(ET)
    out = {"time": now.strftime("%Y-%m-%d %H:%M ET"), "results": [], "errors": []}
    for t in sys.argv[1:]:
        try:
            out["results"].append(scan(t, now))
        except Exception as e:
            out["errors"].append({"t": t, "error": str(e)})
        time.sleep(1)
    print("===FLOW-JSON-BEGIN===")
    print(json.dumps(out, separators=(",", ":")))
    print("===FLOW-JSON-END===")


if __name__ == "__main__":
    main()
