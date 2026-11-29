# -*- coding: utf-8 -*-
"""站上枯荣线（收盘价 > MA60）家数：市场温度指标。

data/price_hist.json 保存每只股票最近 KEEP 个交易日收盘价（默认 180 天），
据此可同时计算「当日」与「过去 BACKFILL 个交易日」的站线家数。
"""
import csv
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import requests
import urllib3

urllib3.disable_warnings()

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
HIST = os.path.join(DATA_DIR, "price_hist.json")
OUT = os.path.join(DATA_DIR, "ma60.json")
KEEP = 800      # 保存的历史长度（约 3 年）
MA = 60         # 默认均线周期（保留兼容）
MA_LIST = (20, 60, 120, 250)  # 可切换的锚定均线
BACKFILL = 760  # 最多回补的历史天数

H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
     "Referer": "https://quote.eastmoney.com/"}
S = requests.Session()
S.trust_env = False
FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"


def _secid(code):
    return ("1." if code.startswith("6") else "0.") + code


def snapshot():
    rows = []
    for pn in range(1, 80):
        r = S.get("https://push2.eastmoney.com/api/qt/clist/get",
                  params={"pn": pn, "pz": 100, "po": 0, "np": 1, "fltt": 2, "invt": 2,
                          "fid": "f20", "fs": FS, "fields": "f12,f14,f2,f3"},
                  headers=H, timeout=20, verify=False)
        items = ((r.json() or {}).get("data") or {}).get("diff") or []
        if not items:
            break
        for x in items:
            try:
                code = str(x.get("f12"))
                px = float(x.get("f2") or 0)
                if px <= 0:
                    continue
                rows.append({"code": code, "name": str(x.get("f14")), "price": px,
                             "chg": float(x.get("f3") or 0)})
            except Exception:
                continue
    return rows


def kline(code, lmt=KEEP):
    try:
        r = S.get("https://push2his.eastmoney.com/api/qt/stock/kline/get",
                  params={"secid": _secid(code), "klt": 101, "fqt": 1, "lmt": lmt,
                          "end": "20500101", "fields1": "f1,f2,f3",
                          "fields2": "f51,f53"},
                  headers=H, timeout=20, verify=False)
        ks = ((r.json() or {}).get("data") or {}).get("klines") or []
        return code, [float(k.split(",")[1]) for k in ks if k]
    except Exception:
        return code, []


def trade_dates(n=BACKFILL):
    """最近 n 个交易日（升序）"""
    try:
        with open(os.path.join(DATA_DIR, "sh_index.csv"), encoding="utf-8-sig") as f:
            ds = [r.get("日期") or r.get("date") for r in csv.DictReader(f)]
        ds = sorted({d for d in ds if d})
        if ds:
            return ds[-n:]
    except Exception:
        pass
    return [time.strftime("%Y-%m-%d")]


def main():
    rows = snapshot()
    if len(rows) < 4000:
        print(f"  [WARN] 快照不足 {len(rows)} 只，跳过")
        return None

    hist = {}
    if os.path.exists(HIST):
        try:
            hist = json.load(open(HIST, encoding="utf-8"))
        except Exception:
            hist = {}

    live = {r["code"]: r for r in rows}
    # 仅在「从未采集」或「历史不足一个均线周期」时回补，其余每天只追加当日收盘价
    need = [c for c in live if len(hist.get(c) or []) < MA]
    if need:
        print(f"  [INFO] 需补历史 {len(need)} 只")
        with ThreadPoolExecutor(max_workers=16) as ex:
            for code, closes in ex.map(kline, need):
                if len(closes) >= MA:
                    hist[code] = closes[-KEEP:]

    dates = trade_dates(BACKFILL)
    tdate = dates[-1] if dates else time.strftime("%Y-%m-%d")

    prev = {}
    if os.path.exists(OUT):
        try:
            prev = json.load(open(OUT, encoding="utf-8"))
        except Exception:
            prev = {}
    same_day = (prev.get("date") == tdate)

    # 1) 更新每只股票的最新收盘价
    for code, z in live.items():
        closes = hist.get(code) or []
        if not closes:
            continue
        if same_day:
            closes[-1] = z["price"]
        else:
            closes.append(z["price"])
        hist[code] = closes[-KEEP:]

    # 2) 逐日回算站线家数（多周期）
    n_days = len(dates)
    periods = list(MA_LIST)
    counts = {p: [0] * n_days for p in periods}
    totals = {p: [0] * n_days for p in periods}
    for code, closes in hist.items():
        L = len(closes)
        if L < periods[0]:
            continue
        pre = [0.0] * (L + 1)
        for i2, v in enumerate(closes):
            pre[i2 + 1] = pre[i2] + v
        for p in periods:
            if L < p:
                continue
            max_j = min(BACKFILL, L - p + 1, n_days)
            cp = counts[p]
            tp = totals[p]
            for j2 in range(max_j):
                idx = L - 1 - j2
                ma = (pre[idx + 1] - pre[idx + 1 - p]) / p
                d = n_days - 1 - j2
                tp[d] += 1
                if closes[idx] > ma:
                    cp[d] += 1

    prev_mas = (prev.get("mas") or {})
    out = {"date": tdate, "mas": {}}
    for p in periods:
        key = str(p)
        hs = {h["date"]: h for h in ((prev_mas.get(key) or {}).get("hist") or [])}
        for i2, d in enumerate(dates):
            if totals[p][i2] >= 1000:
                hs[d] = {"date": d, "above": counts[p][i2],
                         "total": totals[p][i2],
                         "pct": round(counts[p][i2] / totals[p][i2] * 100, 1)}
        hl = [hs[k] for k in sorted(hs.keys())]
        latest_p = hl[-1] if hl else {}
        out["mas"][key] = {"date": latest_p.get("date", tdate),
                           "above": latest_p.get("above"),
                           "total": latest_p.get("total"),
                           "pct": latest_p.get("pct"), "hist": hl}

    m60 = out["mas"].get("60") or {}
    out.update({"above": m60.get("above"), "total": m60.get("total"),
                "pct": m60.get("pct"), "hist": m60.get("hist") or []})
    hist_list = out["hist"]

    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    json.dump({c: hist[c][-KEEP:] for c in live if hist.get(c)},
              open(HIST, "w", encoding="utf-8"))
    print(f"  [OK] 站上 MA60 {out['above']}/{out['total']} 家（{out['pct']}%），"
          f"历史 {len(hist_list)} 个交易日")
    return out


if __name__ == "__main__":
    main()
