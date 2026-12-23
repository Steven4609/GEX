"""方向信号跟踪（试验）：每个交易日的盘后报告，为每只标的记下几个常见的期权方向信号，
下一个交易日收盘后回填实际涨跌，统计每个信号猜对方向的比例。只用于检验，不用于预测。

信号（+1 = 看涨，-1 = 看跌，0 = 不表态）：
  零伽马位  价格在零伽马位之上 +1，之下 -1。常见说法：在零伽马之上更容易涨。
  成交偏向  当天 call 成交金额 ÷ put 成交金额：大于 1.5 为 +1，小于 0.67 为 -1，其余 0。
  大额新仓  期权大单里的新开仓（成交量 ≥ 1.5 倍未平仓量），按成交价位置判断买卖方：
            买 call（成交在卖价附近）和卖 put（成交在买价附近）算看涨金额，买 put 和卖 call 算看跌金额；
            看涨减看跌的净额超过两者之和的 20% 时给 ±1，其余 0。
  偏斜      约 30 天期、delta 约 0.25 的 put 与 call 的隐含波动率之差，和这只标的前 10–20 次记录的中位数比：
            高于中位数（下跌保护变贵）为 -1，低于为 +1；记录不足 10 次时为 0。
另外记下伽马环境（正 / 负），用来检验“负伽马时波动更大”这一说法（统计次日涨跌的平均绝对值）。

对照组：“一直看涨”的命中率（= 次日上涨的比例）。一个信号只有长期明显高于对照组，才说明它有用。
"""
import csv
import statistics
from pathlib import Path

FILE = Path(__file__).resolve().parent.parent / "data" / "signals.csv"
COLS = ["日期 date", "标的 ticker", "收盘 close", "伽马环境 regime", "距零伽马 zero_dist%", "call/put 金额比 cp_ratio",
        "大额新仓净额 new_net_m", "偏斜 skew", "零伽马位 s_zero", "成交偏向 s_flow", "大额新仓 s_new", "偏斜 s_skew",
        "下一交易日 next_date", "下一日收盘 next_close", "次日涨跌 next_ret%"]
SIGS = [("s_zero", 8), ("s_flow", 9), ("s_new", 10), ("s_skew", 11)]


def read():
    if not FILE.exists():
        return []
    with FILE.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))[1:]


def write(rows):
    FILE.parent.mkdir(parents=True, exist_ok=True)
    with FILE.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        w.writerows(rows)


def _new_net(top):
    bull = bear = 0.0
    for r in top or []:
        if not r.get("new") or r.get("side") not in ("ask", "bid"):
            continue
        buy = r["side"] == "ask"
        if (r["cp"] == "C") == buy:
            bull += r["prem"]
        else:
            bear += r["prem"]
    return bull - bear, bull + bear


def make_rows(session, next_session, state, flow_results, old_rows):
    """为盘后报告里的每只标的生成一行信号。"""
    fr = {r["t"]: r for r in (flow_results or [])}
    out = []
    for t, s in state.items():
        if not isinstance(s, dict) or "S" not in s or s.get("dayClose") is None:
            continue
        close = s["dayClose"]
        zd = (close / s["zero"] - 1) * 100 if s.get("zero") else None
        f = fr.get(t) or {}
        cp = f["callPrem"] / f["putPrem"] if f.get("putPrem") else None
        net, gross = _new_net(f.get("top"))
        sk = f.get("skew")
        hist = [float(r[7]) for r in old_rows if r[1] == t and r[7] not in ("", None) and r[0] < session][-20:]
        s_zero = 0 if zd is None else (1 if zd > 0 else -1)
        s_flow = 0 if cp is None else (1 if cp > 1.5 else -1 if cp < 1 / 1.5 else 0)
        s_new = 0 if gross <= 0 or abs(net) < 0.2 * gross else (1 if net > 0 else -1)
        s_skew = 0
        if sk is not None and len(hist) >= 10:
            med = statistics.median(hist)
            s_skew = -1 if sk > med else 1 if sk < med else 0
        out.append([session, t, round(close, 2), s.get("regime") or "", "" if zd is None else round(zd, 2),
                    "" if cp is None else round(cp, 2), round(net / 1e6, 2), "" if sk is None else sk,
                    s_zero, s_flow, s_new, s_skew, next_session, "", ""])
    return out


def fill(rows, session, state):
    """回填下一交易日（= 本次盘后报告的交易日）的收盘价和涨跌。"""
    n = 0
    for r in rows:
        if r[12] == session and r[13] == "" and isinstance(state.get(r[1]), dict) and state[r[1]].get("dayClose"):
            c = state[r[1]]["dayClose"]
            r[13], r[14] = round(c, 2), round((c / float(r[2]) - 1) * 100, 3)
            n += 1
    return n


def update(session, next_session, state, flow_results):
    rows = read()
    filled = fill(rows, session, state)
    new = make_rows(session, next_session, state, flow_results, rows)
    keys = {(r[0], r[1]) for r in new}
    rows = [r for r in rows if (r[0], r[1]) not in keys] + new
    rows.sort(key=lambda r: (r[0], r[1]))
    write(rows)
    return filled, summary(rows)


def summary(rows=None):
    rows = read() if rows is None else rows
    ev = [r for r in rows if r[14] not in ("", None)]
    if not ev:
        return {"n": 0}
    ev = [[str(x) for x in r] for r in ev]
    ret = lambda r: float(r[14])
    out = {"n": len(ev), "days": len({r[0] for r in ev}), "upShare": round(sum(ret(r) > 0 for r in ev) / len(ev), 3), "sig": {}}
    for name, i in SIGS:
        act = [r for r in ev if r[i] not in ("", "0")]
        longs = [ret(r) for r in act if r[i] == "1"]
        shorts = [ret(r) for r in act if r[i] == "-1"]
        hit = sum((ret(r) > 0) == (r[i] == "1") for r in act if ret(r) != 0)
        nz = sum(1 for r in act if ret(r) != 0)
        out["sig"][name] = {"n": len(act), "hit": round(hit / nz, 3) if nz else None,
                            "longRet": round(statistics.mean(longs), 3) if longs else None, "nLong": len(longs),
                            "shortRet": round(statistics.mean(shorts), 3) if shorts else None, "nShort": len(shorts)}
    # 伽马环境：各标的本身波动差别很大（个股远大于指数 ETF），所以先除以该标的全部记录的平均绝对涨跌，
    # 得到“相对波幅”（1 = 该标的的平常水平），再比较正伽马和负伽马
    base = {}
    for r in ev:
        base.setdefault(r[1], []).append(abs(ret(r)))
    base = {t: statistics.mean(v) for t, v in base.items()}
    for reg in ("pos", "neg"):
        xs = [abs(ret(r)) / base[r[1]] for r in ev if r[3] == reg and base[r[1]] > 0]
        out[reg] = {"n": len(xs), "rel": round(statistics.mean(xs), 3) if xs else None}
    return out
