"""几率校准：用跟踪表里已经评估过的行，修正随机游走模型的“碰到”和“收在外侧”几率。

为什么要校准：随机游走模型只用隐含波动率，实际中隐含波动率通常高于后来的真实波动，
所以模型系统性地高估“碰到”的几率（跟踪表显示高估约 13 个百分点）。

做法（逻辑回归校准，也叫 Platt 校准）：
  校准后几率 = 1 / (1 + exp(-(a + b × logit(原始几率))))
  a、b 用全部已评估的行拟合（同一份报告的重复行先去掉），并向“不校准”（a=0、b=1）收缩，
  样本越少收缩越强，避免样本少时过度修正。
  已评估的行少于 MIN_ROWS 行、或少于 MIN_DAYS 个评估日时，不校准（原样输出）。
每次运行都会重新拟合，所以样本越多越准；跟踪表同时保存原始几率，拟合永远基于原始几率。
"""
import math

MIN_ROWS = 100
MIN_DAYS = 10
SHRINK = 20.0  # 向 a=0、b=1 收缩的强度


def logit(p):
    p = min(max(p, 0.005), 0.995)
    return math.log(p / (1 - p))


def _fit(xs, ys):
    """带收缩的逻辑回归（牛顿法），返回 (a, b)。"""
    a, b = 0.0, 1.0
    for _ in range(60):
        ga, gb = SHRINK * a, SHRINK * (b - 1)
        haa, hab, hbb = SHRINK, 0.0, SHRINK
        for x, y in zip(xs, ys):
            p = 1 / (1 + math.exp(-(a + b * x)))
            w = p * (1 - p)
            ga += p - y
            gb += (p - y) * x
            haa += w
            hab += w * x
            hbb += w * x * x
        det = haa * hbb - hab * hab
        if det <= 0:
            break
        da = (hbb * ga - hab * gb) / det
        db = (haa * gb - hab * ga) / det
        a, b = a - da, b - db
        if abs(da) + abs(db) < 1e-9:
            break
    return a, b


def _pct(s):
    try:
        return float(str(s).rstrip("%")) / 100
    except ValueError:
        return None


def fit(rows):
    """rows：跟踪表的行（列顺序同 run.py 的 TRACK_COLS）。原始几率在第 17、18 列，旧行没有时用第 8、9 列。
    返回 {"touch": [a, b], "close": [a, b], "n": 行数, "days": 评估日数}，样本不够时 touch/close 为 None。"""
    seen, xt, yt, xc, yc, days = set(), [], [], [], [], set()
    for r in rows:
        if r[10] not in ("是", "否"):
            continue
        key = (r[0], r[1], r[2], r[3], r[4])
        if key in seen:
            continue
        seen.add(key)
        pt = _pct(r[16]) if len(r) > 16 and r[16] else _pct(r[7])
        pc = _pct(r[17]) if len(r) > 17 and r[17] else _pct(r[8])
        if pt is None or pc is None:
            continue
        days.add(r[9])
        xt.append(logit(pt))
        yt.append(1 if r[10] == "是" else 0)
        if r[11] in ("是", "否"):
            xc.append(logit(pc))
            yc.append(1 if r[11] == "是" else 0)
    out = {"n": len(xt), "days": len(days), "touch": None, "close": None}
    if len(xt) >= MIN_ROWS and len(days) >= MIN_DAYS:
        out["touch"] = [round(v, 4) for v in _fit(xt, yt)]
        if len(xc) >= MIN_ROWS:
            out["close"] = [round(v, 4) for v in _fit(xc, yc)]
    return out


def apply(p, w):
    if w is None or p is None:
        return p
    return 1 / (1 + math.exp(-(w[0] + w[1] * logit(p))))


def apply_all(obj, cal):
    """把报告里所有价位（带 touch 和 K 的字典）的几率换成校准后的值，原始值存进 touchRaw / closeRaw。"""
    if isinstance(obj, dict):
        if "touch" in obj and "K" in obj and "touchRaw" not in obj:
            obj["touchRaw"], obj["closeRaw"] = obj["touch"], obj.get("close")
            obj["touch"] = round(min(1.0, apply(obj["touch"], cal.get("touch"))), 4)
            if obj.get("close") is not None:
                obj["close"] = round(min(obj["touch"], apply(obj["close"], cal.get("close"))), 4)
            return
        for v in obj.values():
            apply_all(v, cal)
    elif isinstance(obj, list):
        for v in obj:
            apply_all(v, cal)
