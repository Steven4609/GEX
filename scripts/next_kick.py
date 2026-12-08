"""算出下一次自动更新的时间（Unix 秒），给 GitHub 的“接力”任务用；不需要再接力时不输出任何内容。

GitHub 自带的定时任务经常延迟几个小时甚至整段不触发，所以每次更新结束后，由它自己预约下一次：
  盘中（开盘 12 分钟后到收盘前）：下一个 :02 / :17 / :32 / :47（约每 15 分钟一次）
  收盘后：收盘 1 小时 47 分（17:47 ET，提前收盘日相应提前）出盘后报告；盘后报告失败则 30 分钟后重试
  盘后报告出完以后：下一个交易日开盘 12 分钟后（9:42 ET），周末和休市日自动跳过
用法：python scripts/next_kick.py   （测试时可用环境变量 GEX_NOW="2026-12-08 10:05" 指定美东时间）
"""
import math
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from run import ET, post_done  # noqa: E402


def next_kick(now: pd.Timestamp):
    import exchange_calendars as xc

    cal = xc.get_calendar("XNYS")
    d = now.normalize().tz_localize(None)
    if cal.is_session(d):
        op, cl = cal.session_open(d).tz_convert(ET), cal.session_close(d).tz_convert(ET)
        first = op + pd.Timedelta(minutes=12)
        post = cl + pd.Timedelta(minutes=107)
        if now < first:
            return first
        if now < cl:
            q = now.floor("15min") + pd.Timedelta(minutes=2)
            while q <= now + pd.Timedelta(minutes=1):
                q += pd.Timedelta(minutes=15)
            return q if q < cl else post
        if not post_done(d.strftime("%Y-%m-%d")) and now < cl + pd.Timedelta(hours=14):
            return post if now < post else now + pd.Timedelta(minutes=30)
    nxt = cal.date_to_session(d + pd.Timedelta(days=1), direction="next")
    return cal.session_open(nxt).tz_convert(ET) + pd.Timedelta(minutes=12)


if __name__ == "__main__":
    now = pd.Timestamp(os.environ["GEX_NOW"], tz=ET) if os.environ.get("GEX_NOW") else pd.Timestamp.now(tz=ET)
    t = next_kick(now)
    if t is not None:
        print(math.floor(t.timestamp()))
        print(f"下一次自动更新：{t:%Y-%m-%d %H:%M} ET", file=sys.stderr)
