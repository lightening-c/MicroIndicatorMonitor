# -*- coding: utf-8 -*-
"""一次性重建枯荣线历史（2014 起）。

对每只股票拉取日线，按「从最新交易日往前对齐」的方式，
逐日计算 MA20/60/120/250 的站上家数，分块累加，避免一次性占用过多内存。
重建后 price_hist.json 只保留最近 DAILY_KEEP 天，供后续每日增量使用。
"""
import csv
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

import requests
import urllib3

from fetch_ma60 import UNIVERSES, universe_members

urllib3.disable_warnings()

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
HIST = os.path.join(DATA_DIR, "price_hist.json")
OUT = os.path.join(DATA_DIR, "ma60.json")
DAILY_KEEP = 320
PERIODS = (20, 60, 120, 250)
START = "2014-01-01"

H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
     "Referer": "https://quote.eastmoney.com/"}
S = requests.Session()
S.trust_env = False
FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"


def secid(code):
    return ("1." if code.startswith("6") else "0.") + code


def all_codes():
    codes = []
    for pn in range(1, 80):
        r = S.get("https://push2.eastmoney.com/api/qt/clist/get",
                  params={"pn": pn, "pz": 100, "po": 0, "np": 1, "fltt": 2, "invt": 2,
                          "fid": "f20", "fs": FS, "fields": "f12,f2"},
                  headers=H, timeout=25, verify=False)
        items = ((r.json() or {}).get("data") or {}).get("diff") or []
        if not items:
            break
        for x in items:
            try:
                if float(x.get("f2") or 0) > 0:
                    codes.append(str(x.get("f12")))
            except Exception:
                continue
    return codes


def trade_dates():
    with open(os.path.join(DATA_DIR, "sh_index.csv"), encoding="utf-8-sig") as f:
        ds = sorted({(r.get("日期") or r.get("date")) for r in csv.DictReader(f) if r})
    ds = [d for d in ds if d and d >= START]
    return ds


def fetch(code, lmt):
    try:
        r = S.get("https://push2his.eastmoney.com/api/qt/stock/kline/get",
                  params={"secid": secid(code), "klt": 101, "fqt": 1, "lmt": lmt,
                          "end": "20500101", "fields1": "f1,f2,f3", "fields2": "f51,f53"},
                  headers=H, timeout=30, verify=False)
        ks = ((r.json() or {}).get("data") or {}).get("klines") or []
        return code, [float(k.split(",")[1]) for k in ks if k]
    except Exception:
        return code, []


def main():
    dates = trade_dates()
    n = len(dates)
    print(f"  [INFO] 交易日 {n} 个：{dates[0]} ~ {dates[-1]}")

    codes = all_codes()
    print(f"  [INFO] 股票 {len(codes)} 只")
    if len(codes) < 3000:
        print("  [WARN] 股票列表异常，退出")
        return

    members = universe_members(codes)
    ukeys = [u for u, _ in UNIVERSES]
    counts = {u: {p: [0] * n for p in PERIODS} for u in ukeys}
    totals = {u: {p: [0] * n for p in PERIODS} for u in ukeys}
    rev = {c: [] for c in codes}
    for u in ukeys:
        for c in members.get(u, ()):
            if c in rev:
                rev[c].append(u)

    lmt = n + max(PERIODS) + 20
    keep = {}

    done = 0
    for i in range(0, len(codes), 200):
        chunk = codes[i:i + 200]
        with ThreadPoolExecutor(max_workers=16) as ex:
            for code, closes in ex.map(lambda c: fetch(c, lmt), chunk):
                done += 1
                L = len(closes)
                if L < PERIODS[0]:
                    continue
                keep[code] = closes[-DAILY_KEEP:]
                pre = [0.0] * (L + 1)
                for k, v in enumerate(closes):
                    pre[k + 1] = pre[k] + v
                unis = rev.get(code) or []
                if not unis:
                    continue
                for p in PERIODS:
                    # 该股第 idx 根K线对应 dates[i2]，idx = L - n + i2
                    start_i = max(0, n - L)
                    for i2 in range(start_i, n):
                        idx = L - n + i2
                        if idx + 1 < p:
                            continue
                        ma = (pre[idx + 1] - pre[idx + 1 - p]) / p
                        hit = closes[idx] > ma
                        for u in unis:
                            totals[u][p][i2] += 1
                            if hit:
                                counts[u][p][i2] += 1
        print(f"  [INFO] 已处理 {done}/{len(codes)}")

    def _build(u, min_total):
        res = {}
        floor = "2019-12-01" if u == "star50" else "0000"
        for p in PERIODS:
            hl = []
            for i2, d in enumerate(dates):
                if d >= floor and totals[u][p][i2] >= min_total:
                    hl.append({"date": d, "above": counts[u][p][i2], "total": totals[u][p][i2],
                               "pct": round(counts[u][p][i2] / totals[u][p][i2] * 100, 1)})
            last = hl[-1] if hl else {}
            res[str(p)] = {"date": last.get("date"), "above": last.get("above"),
                           "total": last.get("total"), "pct": last.get("pct"), "hist": hl}
        return res

    out = {"date": dates[-1], "mas": _build("all", 500), "unis": {}}
    for uk, uname in UNIVERSES:
        if uk == "all":
            continue
        out["unis"][uk] = {"name": uname, "mas": _build(uk, 10 if uk=="star50" else 100)}
        m = out["unis"][uk]["mas"]["60"]
        print(f"  [OK] {uname} MA60: {m.get('above')}/{m.get('total')}（{m.get('pct')}%）")
    m60 = out["mas"]["60"]
    print(f"  [OK] 中证全指 MA60: {m60.get('above')}/{m60.get('total')}（{m60.get('pct')}%）")

    m60 = out["mas"]["60"]
    out.update({"above": m60.get("above"), "total": m60.get("total"),
                "pct": m60.get("pct"), "hist": m60.get("hist") or []})
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    json.dump(keep, open(HIST, "w", encoding="utf-8"))
    print(f"  [OK] 重建完成，价格缓存 {len(keep)} 只 × 近 {DAILY_KEEP} 天")
    return out


if __name__ == "__main__":
    main()
