# -*- coding: utf-8 -*-
"""ETF 资金跟踪增强面板：25 只核心宽基 ETF 的爆量雷达、20 日均线与盘后净申购。

数据源
------
- 腾讯 day/query：近 5 个交易日 1 分钟价/量/额（累计成交额差分得到每分钟成交额）
- 新浪 5 分钟 K 线（1023 根 ≈ 21 个交易日，含 amount）：20 日均额与量比
- data/nfgj_shares/*.csv（交易所份额）+ data/nfgj_px.csv（日线收盘）：盘后净申购估算

输出
----
- data/etf_flow_1m.csv / etf_flow_5m.csv：追加合并、去重
- data/etf_flow_panels.json：看板面板数据
"""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests
import yaml

from paths import DATA_DIR, CONFIG_FILE


def _short_name(name):
    s = str(name or "").strip()
    for suf in ("交易型开放式指数证券投资基金", "ETF"):
        s = s.replace(suf, "")
    return s or str(name or "")


def load_pool():
    """按 config.yaml 的 nfgj.indices 读取各指数全量 ETF 名单（与上方 ETF 资金跟踪同口径）。"""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = (yaml.safe_load(f) or {}).get("nfgj", {}) or {}
    except Exception:
        cfg = {}
    pool, seen = [], set()
    for g in cfg.get("indices") or []:
        key = g.get("key")
        gname = g.get("name") or key
        p = os.path.join(DATA_DIR, f"nfgj_etf_list_{key}.csv")
        if not key or not os.path.exists(p):
            continue
        try:
            d = pd.read_csv(p, dtype={"code": str})
        except Exception:
            continue
        for r in d.itertuples(index=False):
            code = str(getattr(r, "code", "") or "").strip()
            if not code or "." not in code or code in seen:
                continue
            seen.add(code)
            pool.append((gname, _short_name(getattr(r, "name", "") or code), code))
    return pool


POOL = load_pool()
META = {code: {"group": g, "name": n} for g, n, code in POOL}

FILE_1M = os.path.join(DATA_DIR, "etf_flow_1m.csv")
FILE_5M = os.path.join(DATA_DIR, "etf_flow_5m.csv")
FILE_15M = os.path.join(DATA_DIR, "etf_flow_15m.csv")
FILE_OUT = os.path.join(DATA_DIR, "etf_flow_panels.json")

HDR_TX = {"User-Agent": "Mozilla/5.0"}
HDR_SINA = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"}

MORNING = ("09:35", "11:30")
AFTERNOON = ("13:00", "15:00")
KEEP_1M_DAYS = 30
KEEP_5M_DAYS = 70
KEEP_15M_DAYS = 70


def _sym(code):
    num, ex = code.split(".")
    return ("sh" if ex.upper() == "SH" else "sz") + num


def is_valid_slot(t):
    return (MORNING[0] <= t <= MORNING[1]) or (AFTERNOON[0] <= t <= AFTERNOON[1])


def _session():
    s = requests.Session()
    s.trust_env = False
    return s


def fetch_1m(sess, code):
    """腾讯 day/query：近 5 个交易日 1 分钟数据。返回 rows。"""
    sym = _sym(code)
    days = []
    for attempt in range(3):
        try:
            r = sess.get("https://web.ifzq.gtimg.cn/appstock/app/day/query",
                         params={"code": sym}, headers=HDR_TX, timeout=15)
            days = ((r.json() or {}).get("data") or {}).get(sym, {}).get("data") or []
            if days:
                break
        except Exception:
            pass
        time.sleep(0.6 * (attempt + 1))
    if not days:
        return []
    rows = []
    for day in days:
        date = str(day.get("date") or "")
        if len(date) != 8:
            continue
        prev_amt = 0.0
        prev_vol = 0.0
        for line in day.get("data") or []:
            p = str(line).split()
            if len(p) < 4 or len(p[0]) != 4:
                continue
            raw_t = p[0]
            t = raw_t[:2] + ":" + raw_t[2:]
            try:
                price = float(p[1])
                cumvol = float(p[2])
                cumamt = float(p[3])
            except ValueError:
                continue
            amt = cumamt - prev_amt
            vol = cumvol - prev_vol
            prev_amt, prev_vol = cumamt, cumvol
            rows.append((date, t, code, price, vol, amt))
    return rows


def fetch_5m(sess, code, scale="5"):
    """新浪 K 线（1023 根；scale=5 约 21 日，scale=15 约 64 日）。返回 rows。"""
    sym = _sym(code)
    arr = []
    for attempt in range(4):
        try:
            r = sess.get("https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData",
                         params={"symbol": sym, "scale": str(scale), "ma": "no", "datalen": "1023"},
                         headers=HDR_SINA, timeout=15)
            text = r.text
            i, j = text.find("(["), text.rfind("]")
            arr = json.loads(text[i + 1:j + 1]) if i >= 0 and j > i else []
            if arr:
                break
        except Exception:
            pass
        time.sleep(0.8 * (attempt + 1))
    if not arr:
        return []
    rows = []
    for x in arr:
        day = str(x.get("day") or "")
        if len(day) < 16:
            continue
        date = day[:10].replace("-", "")
        t = day[11:16]
        try:
            rows.append((date, t, code, float(x["open"]), float(x["high"]), float(x["low"]),
                         float(x["close"]), float(x["volume"]), float(x["amount"])))
        except Exception:
            continue
    return rows


def fetch_15m(sess, code):
    """新浪 15 分钟 K 线（1023 根 ≈ 64 个交易日），用于 15 分钟回溯。"""
    return fetch_5m(sess, code, scale="15")


def _merge_store(path, rows, cols, keep_days):
    if not rows:
        return pd.read_csv(path, dtype={"date": str, "time": str, "code": str}) if os.path.exists(path) else pd.DataFrame(columns=cols)
    new = pd.DataFrame(rows, columns=cols)
    if os.path.exists(path):
        try:
            old = pd.read_csv(path, dtype={"date": str, "time": str, "code": str})
            df = pd.concat([old, new], ignore_index=True)
        except Exception:
            df = new
    else:
        df = new
    df = df.drop_duplicates(subset=["date", "time", "code"], keep="last")
    dates = sorted(df["date"].astype(str).unique())[-keep_days:]
    df = df[df["date"].astype(str).isin(dates)]
    df = df.sort_values(["date", "time", "code"]).reset_index(drop=True)
    df.to_csv(path, index=False, encoding="utf-8-sig")
    return df


def merge_pulses(df, gap_min=2):
    """合并间隔 <= gap_min 分钟的爆量片段。"""
    df = df.sort_values("time").copy()
    if df.empty:
        return df
    mins = df["time"].map(lambda t: int(t[:2]) * 60 + int(t[3:5]))
    df["gap"] = mins.diff().fillna(1e9)
    df["grp"] = (df["gap"] > gap_min).cumsum()
    return df.groupby("grp").agg(
        start=("time", "min"), end=("time", "max"), amt=("amt", "sum"),
        peak=("amt", "max"), peak_ir=("ir", "max"),
    ).reset_index(drop=True)


def detect_burst_1m(min_df, hist_median):
    """1 分钟主检：IR>=7.5 且金额>=0.25亿；或 IR>=14 且金额>=0.12亿。"""
    d = min_df[min_df["time"].map(is_valid_slot)].copy()
    if d.empty:
        return d, d
    d["hist"] = d["time"].map(hist_median)
    d["ir"] = d["amt"] / d["hist"]
    cond1 = (d["ir"] >= 7.5) & (d["amt"] >= 0.25e8)
    cond2 = (d["ir"] >= 14) & (d["amt"] >= 0.12e8)
    hit = d[cond1 | cond2].copy()
    pulses = merge_pulses(hit, gap_min=2)
    if not pulses.empty:
        dur = pulses.apply(lambda r: (int(r["end"][:2]) * 60 + int(r["end"][3:]) - int(r["start"][:2]) * 60 - int(r["start"][3:])), axis=1)
        pulses = pulses[(pulses["amt"] >= 3e8) & (dur >= 2)].copy()
    return pulses, hit


def radar_score(vr, burst_info=None, amt_total=None):
    """0-100 动向雷达评分（amt_total 单位：亿元）。

    无爆量：clamp(round(vr*14), 6, 20)（稳落「今天没上班」）。
    有爆量：6 底分 + min(64, log10(1+amt/10)/log10(71)*64)
            + min(30, 只数*14 + 倍数*9 + 单分峰值*7) * min(1, amt/(amt+30))。
    """
    if burst_info is None:
        return int(np.clip(round(vr * 14), 6, 20))
    base = 6
    main = min(64, np.log10(1 + amt_total / 10) / np.log10(71) * 64)
    count = burst_info.get("count", 0)
    max_mult = burst_info.get("max_mult", 0)
    max_single = burst_info.get("max_single", 0)
    aux = min(30, count * 14 + max_mult * 9 + max_single * 7)
    gate = min(1.0, amt_total / (amt_total + 30))
    return int(np.clip(base + main + aux * gate, 0, 100))


def radar_tier(score):
    if score <= 24:
        return "今天没上班"
    if score <= 49:
        return "喝茶摸鱼"
    if score <= 74:
        return "下场扫货"
    if score <= 89:
        return "重仓猛干"
    return "梭哈"


def _progress(now=None):
    """已开盘进度 0-1（收盘后为 1）。"""
    now = now or pd.Timestamp.now()
    hm = now.hour * 60 + now.minute
    curve = [(9 * 60 + 30, 0.0), (10 * 60, 0.22), (10 * 60 + 30, 0.33), (11 * 60, 0.42),
             (11 * 60 + 30, 0.52), (13 * 60, 0.52), (13 * 60 + 30, 0.63), (14 * 60, 0.74),
             (14 * 60 + 30, 0.86), (15 * 60, 1.0)]
    if hm <= curve[0][0]:
        return 0.0
    if hm >= curve[-1][0]:
        return 1.0
    for (h0, v0), (h1, v1) in zip(curve, curve[1:]):
        if h0 <= hm <= h1:
            return round(v0 + (v1 - v0) * (hm - h0) / (h1 - h0), 4)
    return 1.0


def _load_shares():
    """读交易所份额：{(code, date): shares}。"""
    out = {}
    sdir = os.path.join(DATA_DIR, "nfgj_shares")
    if not os.path.isdir(sdir):
        return out
    for fn in sorted(os.listdir(sdir)):
        if not fn.endswith(".csv"):
            continue
        try:
            d = pd.read_csv(os.path.join(sdir, fn), dtype={"date": str, "code": str})
            for r in d.itertuples(index=False):
                out[(str(r.code), str(r.date))] = float(r.shares)
        except Exception:
            continue
    return out


def _load_px():
    """读日线收盘：{(code, date): close}。"""
    out = {}
    p = os.path.join(DATA_DIR, "nfgj_px.csv")
    if not os.path.exists(p):
        return out
    try:
        d = pd.read_csv(p, dtype={"date": str, "code": str})
        for r in d.itertuples(index=False):
            try:
                out[(str(r.code), str(r.date))] = float(r.close)
            except Exception:
                continue
    except Exception:
        pass
    return out


def _minute_range(start, end):
    """生成 start..end 之间（含端点）的 HH:MM 分钟序列。"""
    a = int(start[:2]) * 60 + int(start[3:5])
    b = int(end[:2]) * 60 + int(end[3:5])
    return [f"{m // 60:02d}:{m % 60:02d}" for m in range(a, b + 1)]


def fetch_index_1m(sess, sym="sh000001"):
    """腾讯 day/query 取上证综指近 5 日 1 分钟数据（用于叠加走势线）。"""
    days = []
    for attempt in range(3):
        try:
            r = sess.get("https://web.ifzq.gtimg.cn/appstock/app/day/query",
                         params={"code": sym}, headers=HDR_TX, timeout=15)
            days = ((r.json() or {}).get("data") or {}).get(sym, {}).get("data") or []
            if days:
                break
        except Exception:
            pass
        time.sleep(0.6 * (attempt + 1))
    if not days:
        print(f"  [WARN] 指数分钟数据获取失败: {sym}")
        return []
    rows = []
    for day in days:
        date = str(day.get("date") or "")
        if len(date) != 8:
            continue
        for line in day.get("data") or []:
            p = str(line).split()
            if len(p) < 2 or len(p[0]) != 4:
                continue
            t = p[0][:2] + ":" + p[0][2:]
            try:
                price = float(p[1])
            except ValueError:
                continue
            rows.append((date, t, price))
    return rows


def _net_subscription(shares, px, nav_alt=None):
    """(今日份额 - 昨日份额) × 单位净值；用收盘价近似净值，并做拆分折算。

    nav_alt：nfgj_px 未覆盖的代码（如 A500 / 上证指数 ETF）用 5 分钟收盘价兜底。
    """
    nav_alt = nav_alt or {}
    result = {}
    # 统一口径日：取 90% 以上成分都有份额的最新日期，避免沪深披露不同步造成日期混用
    pool_codes = set(c for _g, _n, c in POOL)
    cnt = {}
    for (c, d) in shares.keys():
        if c in pool_codes:
            cnt[d] = cnt.get(d, 0) + 1
    full = [d for d, n in cnt.items() if n >= len(pool_codes) * 0.9]
    common_d1 = max(full) if full else None
    for _g, _n, code in POOL:
        dates = sorted(d for (c, d) in shares.keys() if c == code and (common_d1 is None or d <= common_d1))
        if len(dates) < 2:
            continue
        d0, d1 = dates[-2], dates[-1]
        s0, s1 = shares.get((code, d0)), shares.get((code, d1))
        n0 = px.get((code, d0)) or nav_alt.get((code, d0))
        n1 = px.get((code, d1)) or nav_alt.get((code, d1))
        if s0 is None or s1 is None or n0 is None or n1 is None or n0 <= 0 or n1 <= 0:
            continue
        ratio = s1 / s0 if s0 else 0
        split = False
        if ratio > 1.2 and (n0 / n1) > 1.1 and abs((n0 / n1) / ratio - 1) < 0.15:
            split = True
            s0_adj = s0 * ratio
        else:
            s0_adj = s0
        delta = s1 - s0_adj
        result[code] = {
            "net_yi": round(delta * n1 / 1e8, 2),
            "share_delta_yi": round(delta / 1e8, 2),
            "nav": round(n1, 4),
            "date": d1,
            "prev_date": d0,
            "split": split,
        }
    return result


def _to_min(t):
    return int(t[:2]) * 60 + int(t[3:5])


def detect_burst_5m(day5m, hist_med):
    """5 分钟兜底：当日相对当日中位数 ≥4.5 且相对历史同槽中位数 ≥3 且 ≥0.6 亿；
    或 当日 ≥8 且历史 ≥4 且 ≥0.35 亿；相邻 5m 合并，合计 ≥3 亿且峰值 ≥5× 记大脉冲。"""
    d = day5m.sort_values("time").copy()
    if d.empty:
        return pd.DataFrame()
    med_day = float(d["amt"].median())
    d["r_day"] = d["amt"] / med_day if med_day > 0 else 0.0
    d["r_hist"] = d["amt"] / d["time"].map(hist_med)
    c1 = (d["r_day"] >= 4.5) & (d["r_hist"] >= 3) & (d["amt"] >= 0.6e8)
    c2 = (d["r_day"] >= 8) & (d["r_hist"] >= 4) & (d["amt"] >= 0.35e8)
    hit = d[c1 | c2].copy()
    if hit.empty:
        return pd.DataFrame()
    mins = hit["time"].map(_to_min)
    hit["grp"] = (mins.diff().fillna(1e9) > 5).cumsum()
    pulses = hit.groupby("grp").agg(
        start=("time", "first"), end=("time", "last"), amt=("amt", "sum"),
        peak_amt=("amt", "max"), peak_r_hist=("r_hist", "max"), peak_r_day=("r_day", "max"),
    ).reset_index(drop=True)
    return pulses[(pulses["amt"] >= 3e8) & (pulses["peak_r_hist"] >= 5)].reset_index(drop=True)


def _phase15(t):
    if t <= "10:30":
        return "早盘"
    if "11:00" <= t <= "11:30":
        return "午盘前"
    if t >= "14:30":
        return "尾盘"
    return "盘中"


def scan_pulses_15m(df15m):
    """近 64 日 15 分钟回溯：相对当日中位数 ≥4× 且相对前置历史同槽中位数 ≥3× 且单根 ≥3 亿。"""
    events = []
    if df15m is None or df15m.empty:
        return events
    for _g, _n, code in POOL:
        sub = df15m[df15m["code"] == code]
        if sub.empty:
            continue
        pv = sub.pivot_table(index="date", columns="time", values="amount", aggfunc="sum").sort_index()
        pv = pv[pv.notna().sum(axis=1) >= 8]
        if len(pv) < 5:
            continue
        day_med = pv.median(axis=1)
        hist_med = pv.expanding().median().shift(1)
        r_day = pv.div(day_med, axis=0)
        r_hist = pv / hist_med
        cond = (r_day >= 4) & (r_hist >= 3) & (pv >= 3e8)
        for d in pv.index:
            for t in pv.columns:
                if bool(cond.at[d, t]):
                    meta = META[code]
                    events.append({
                        "date": str(d), "time": str(t), "code": code,
                        "name": meta["name"], "group": meta["group"],
                        "amt_yi": round(float(pv.at[d, t]) / 1e8, 2),
                        "r_day": round(float(r_day.at[d, t]), 1),
                        "r_hist": round(float(r_hist.at[d, t]), 1),
                        "phase": _phase15(str(t)),
                    })
    events.sort(key=lambda x: (x["date"], x["time"]), reverse=True)
    return events


def build_panels(df1m, df5m, idx_rows=None, df15m=None):
    if df1m.empty:
        raise RuntimeError("无 1 分钟数据")
    latest = sorted(df1m["date"].astype(str).unique())[-1]

    # ---- 5m: 每日每只成交额与 20 日均线 ----
    amt5 = df5m.copy()
    bars = amt5.groupby(["code", "date"]).size().unstack(fill_value=0)
    full_dates = sorted([d for d in bars.columns if (bars[d] >= 46).sum() >= 20])
    amt5 = amt5[amt5["date"].isin(full_dates)]
    daily_code = amt5.groupby(["date", "code"])["amount"].sum().unstack(fill_value=0) / 1e8
    pool_daily = daily_code.sum(axis=1).sort_index()
    latest5 = pool_daily.index[-1]
    prev_dates = [d for d in pool_daily.index if d < latest5][-20:]
    ma20 = float(pool_daily.loc[prev_dates].mean()) if prev_dates else None
    today_total = float(pool_daily.loc[latest5]) if latest5 in pool_daily.index else 0.0
    prev5 = [d for d in pool_daily.index if d < latest5][-5:]
    avg5 = float(pool_daily.loc[prev5].mean()) if prev5 else None
    prev5_days = [d for d in pool_daily.index if d < latest5][-15:]
    now = pd.Timestamp.now()
    progress = _progress(now) if str(latest5) == now.strftime("%Y%m%d") else 1.0
    if progress <= 0:
        progress = 1.0
    pool_vr = (today_total / avg5) if avg5 else 0.0
    ma20_ratio = (today_total / (ma20 * progress)) if ma20 else 0.0

    # 每只 ETF：量比、20 日量能比
    per = {}
    for _g, _n, code in POOL:
        if code not in daily_code.columns:
            continue
        s = daily_code[code].sort_index()
        s = s[s.index.isin(pool_daily.index)]
        prev20 = s[[d for d in s.index if d < latest5][-20:]]
        prev5c = s[[d for d in s.index if d < latest5][-5:]]
        tday = float(s.loc[latest5]) if latest5 in s.index else 0.0
        mean20 = float(prev20.mean()) if len(prev20) else None
        mean5 = float(prev5c.mean()) if len(prev5c) else None
        per[code] = {
            "amount_yi": round(tday, 2),
            "vr": round(tday / mean5, 2) if mean5 else None,
            "ma20_ratio": round(tday / (mean20 * progress), 2) if mean20 else None,
        }

    # ---- 1m: 爆量检测 ----
    d1 = df1m[df1m["date"].astype(str) == latest].copy()
    prev1_days = sorted([d for d in df1m["date"].astype(str).unique() if d < latest])[-15:]
    etfs = []
    pool_hit_ir = []
    pool_max_single = 0.0
    for _g, _n, code in POOL:
        meta = META[code]
        cur = d1[d1["code"] == code]
        if cur.empty:
            continue
        cur_day = cur.copy()
        # 历史同槽中位数（仅用前 5-15 日）
        hist = df1m[(df1m["code"] == code) & (df1m["date"].astype(str).isin(prev1_days))].copy()
        hist_median = {}
        if len(prev1_days) >= 2 and not hist.empty:
            hist_median = hist.groupby("time")["amount"].median().to_dict()
        pulses, hit = detect_burst_1m(cur_day[["time", "amount"]].rename(columns={"amount": "amt"}).assign(code=code), hist_median) if hist_median else (pd.DataFrame(), pd.DataFrame())
        bcount = int(len(pulses))
        burst_list = []
        burst_src = ""
        max_ir = 0.0
        max_single = 0.0
        if bcount:
            burst_src = "1m"
            max_ir = float(pulses["peak_ir"].max())
            max_single = float(pulses["peak"].max()) / 1e8
            pool_hit_ir.append(float(hit["ir"].max()) if len(hit) else 0.0)
            pool_max_single = max(pool_max_single, max_single)
            for r in pulses.itertuples(index=False):
                burst_list.append({
                    "start": r.start, "end": r.end,
                    "amt_yi": round(r.amt / 1e8, 2),
                    "peak_ir": round(r.peak_ir, 1),
                    "src": "1m",
                })
        else:
            # 5 分钟兜底：捕捉 1 分钟级别未达阈值、但 5 分钟成片放量的快速扫单
            try:
                d5 = df5m[(df5m["code"] == code) & (df5m["date"].astype(str) == str(latest5))][["time", "amount"]].rename(columns={"amount": "amt"}).sort_values("time")
                h5 = df5m[(df5m["code"] == code) & (df5m["date"].astype(str).isin(prev5_days))]
                if len(prev5_days) >= 2 and not d5.empty and not h5.empty:
                    hm5 = h5.groupby("time")["amount"].median().to_dict()
                    p5 = detect_burst_5m(d5, hm5)
                    if len(p5):
                        burst_src = "5m"
                        bcount = int(len(p5))
                        max_ir = float(p5["peak_r_hist"].max())
                        max_single = float(p5["peak_amt"].max()) / 1e8
                        pool_hit_ir.append(max_ir)
                        pool_max_single = max(pool_max_single, max_single)
                        for r in p5.itertuples(index=False):
                            burst_list.append({
                                "start": r.start, "end": r.end,
                                "amt_yi": round(r.amt / 1e8, 2),
                                "peak_ir": round(r.peak_r_hist, 1),
                                "src": "5m",
                            })
            except Exception:
                pass
        info = per.get(code, {})
        burst_amt_e = round(sum(p["amt_yi"] for p in burst_list), 2) if burst_list else 0.0
        etfs.append({
            "code": code, "name": meta["name"], "group": meta["group"],
            "amount_yi": info.get("amount_yi"),
            "vr": info.get("vr"),
            "ma20_ratio": info.get("ma20_ratio"),
            "burst_count": bcount,
            "burst_src": burst_src,
            "burst_amt_yi": burst_amt_e,
            "max_ir": round(max_ir, 1),
            "max_single_yi": round(max_single, 2),
            "pulses": burst_list,
        })

    # 当日池分钟成交额（25 只合计）与爆量分钟
    d1v = d1[d1["time"].between("09:30", "15:00")]
    pool_min = d1v.groupby("time")["amount"].sum().sort_index() / 1e8
    burst_minutes = set()
    for e in etfs:
        for p in e["pulses"]:
            st = p["start"]
            if p.get("src") == "5m":
                m0 = _to_min(st) - 4
                st = f"{m0 // 60:02d}:{m0 % 60:02d}"
            burst_minutes.update(_minute_range(st, p["end"]))
    pool_minute = [{"time": t, "amount_yi": round(float(v), 2), "burst": t in burst_minutes}
                   for t, v in pool_min.items()]
    peak_time = str(pool_min.idxmax()) if len(pool_min) else ""
    pool_peak = float(pool_min.max()) if len(pool_min) else 0.0
    pool_max_single = pool_peak  # 雷达「单分峰值」按池合计口径

    burst_count = sum(1 for e in etfs if e["burst_count"] > 0)
    max_mult = max(pool_hit_ir) if pool_hit_ir else 0.0
    burst_amt = round(sum(e["burst_amt_yi"] for e in etfs), 2)  # 今日流入 = 爆量时段成交额合计
    burst_info = None
    if burst_count > 0:
        burst_info = {"count": burst_count, "max_mult": round(max_mult, 1), "max_single": round(pool_max_single, 2)}
    score = radar_score(pool_vr, burst_info, burst_amt)

    # ---- 盘后净申购 ----
    shares = _load_shares()
    px = _load_px()
    nav_alt = df5m.groupby(["code", "date"])["close"].last().to_dict()
    net = _net_subscription(shares, px, nav_alt)
    net_asof = max((v["date"] for v in net.values()), default="")
    for e in etfs:
        n = net.get(e["code"], {})
        e["net_yi"] = n.get("net_yi")
        e["net_date"] = n.get("date")
        e["prev_date"] = n.get("prev_date")
        e["split"] = n.get("split", False)
    net_sum = round(sum(v["net_yi"] for v in net.values()), 2) if net else None

    etfs.sort(key=lambda e: (e["burst_count"], e["amount_yi"] or 0), reverse=True)

    # 当日 5m 累计成交额 vs 近 20 日均值曲线
    today5 = df5m[df5m["date"].astype(str) == latest5]
    slot_amt = today5.groupby("time")["amount"].sum().sort_index() / 1e8
    cum_today, acc = [], 0.0
    for t, v in slot_amt.items():
        acc += float(v)
        cum_today.append({"time": t, "amount_yi": round(acc, 2)})
    prev20_dates = [d for d in pool_daily.index if d < latest5][-20:]
    pv = df5m[df5m["date"].astype(str).isin(prev20_dates)]
    bs = pv.groupby(["date", "time"])["amount"].sum().reset_index()
    bs["amt_yi"] = bs["amount"] / 1e8
    piv = bs.pivot(index="date", columns="time", values="amt_yi").fillna(0).sort_index()
    mean_cum = piv.cumsum(axis=1).mean(axis=0).sort_index()
    cum_avg20 = [{"time": t, "amount_yi": round(float(v), 2)} for t, v in mean_cum.items()]

    # 上证综指分钟走势（当日）
    idx_line = []
    if idx_rows:
        idx_line = [{"time": t, "level": p} for d, t, p in idx_rows
                    if str(d) == str(latest) and "09:30" <= t <= "15:00"]

    burst_etfs = [{"code": e["code"], "name": e["name"], "group": e["group"],
                   "amount_yi": e["burst_amt_yi"]} for e in etfs if e["burst_count"] > 0]
    burst_etfs.sort(key=lambda x: x["amount_yi"] or 0, reverse=True)

    # 20 日均线序列（用于图表）
    ma_series = []
    vals = pool_daily.values
    idx = list(pool_daily.index)
    for i, d in enumerate(idx):
        if i >= 19:
            ma_series.append({"date": d, "ma20": round(float(np.mean(vals[i - 19:i + 1])), 2)})
        else:
            ma_series.append({"date": d, "ma20": None})

    ev15 = scan_pulses_15m(df15m)
    by_phase = {}
    for x in ev15:
        by_phase[x["phase"]] = by_phase.get(x["phase"], 0) + 1
    days15 = int(df15m["date"].nunique()) if df15m is not None and not df15m.empty else 0

    payload = {
        "asof": latest,
        "sample_days": len(prev1_days),
        "pool": {
            "total_yi": round(today_total, 2),
            "ma20_yi": round(ma20, 2) if ma20 else None,
            "ma20_ratio": round(ma20_ratio, 2),
            "vr": round(pool_vr, 2),
            "burst_count": burst_count,
            "max_mult": round(min(max_mult, 99.9), 1),
            "max_single_yi": round(pool_max_single, 2),
            "peak_yi": round(pool_peak, 2),
            "peak_time": peak_time,
            "inflow_yi": burst_amt,
            "burst_amt_yi": burst_amt,
            "score": score,
            "tier": radar_tier(score),
        },
        "daily": [{"date": d, "amount_yi": round(float(pool_daily.loc[d]), 2)} for d in pool_daily.index],
        "ma20": ma_series,
        "etfs": etfs,
        "burst_etfs": burst_etfs,
        "pool_minute": pool_minute,
        "index_minute": idx_line,
        "cum_today": cum_today,
        "cum_avg20": cum_avg20,
        "pulses_15m": ev15[:120],
        "pulses_15m_summary": {"days": days15, "count": len(ev15), "by_phase": by_phase},
        "net": {
            "asof": net_asof,
            "sum_yi": net_sum,
            "items": [{"code": c, **v} for c, v in sorted(net.items(), key=lambda kv: kv[1]["net_yi"], reverse=True)],
        },
    }
    return payload


def main():
    t0 = time.time()
    sess = _session()
    codes = [c for _g, _n, c in POOL]
    rows_1m, rows_5m, rows_15m = [], [], []
    print(f"[INFO] 全量 ETF 名单: {len(POOL)} 只 · {len(set(g for g,_n,_c in POOL))} 个大分组", flush=True)
    with ThreadPoolExecutor(max_workers=8) as ex:
        f1 = {c: ex.submit(fetch_1m, sess, c) for c in codes}
        f5 = {c: ex.submit(fetch_5m, sess, c) for c in codes}
        f15 = {c: ex.submit(fetch_15m, sess, c) for c in codes}
        for c in codes:
            try:
                rows_1m.extend(f1[c].result())
            except Exception as e:
                print(f"[WARN] 1m {c} 失败 {type(e).__name__}")
            try:
                rows_5m.extend(f5[c].result())
            except Exception as e:
                print(f"[WARN] 5m {c} 失败 {type(e).__name__}")
            try:
                rows_15m.extend(f15[c].result())
            except Exception as e:
                print(f"[WARN] 15m {c} 失败 {type(e).__name__}")

    df1m = _merge_store(FILE_1M, rows_1m, ["date", "time", "code", "price", "volume", "amount"], KEEP_1M_DAYS)
    df5m = _merge_store(FILE_5M, rows_5m, ["date", "time", "code", "open", "high", "low", "close", "volume", "amount"], KEEP_5M_DAYS)
    df15m = _merge_store(FILE_15M, rows_15m, ["date", "time", "code", "open", "high", "low", "close", "volume", "amount"], KEEP_15M_DAYS)
    df1m = df1m.astype({"date": str, "time": str, "code": str})
    df5m = df5m.astype({"date": str, "time": str, "code": str})
    df15m = df15m.astype({"date": str, "time": str, "code": str})
    miss1 = [c for c in codes if c not in set(df1m[df1m["date"] == df1m["date"].max()]["code"])]
    miss5 = [c for c in codes if c not in set(df5m[df5m["date"] == df5m["date"].max()]["code"])]
    miss15 = [c for c in codes if c not in set(df15m[df15m["date"] == df15m["date"].max()]["code"])]
    if miss1:
        print(f"[WARN] 1 分钟数据缺失: {miss1}")
    if miss5:
        print(f"[WARN] 5 分钟数据缺失: {miss5}")
    if miss15:
        print(f"[WARN] 15 分钟数据缺失: {miss15}")
    try:
        idx_rows = fetch_index_1m(sess, "sh000001")
    except Exception:
        idx_rows = []

    payload = build_panels(df1m, df5m, idx_rows, df15m)
    with open(FILE_OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    p = payload["pool"]
    s15 = payload.get("pulses_15m_summary") or {}
    print(f"[OK] ETF 资金面板: asof={payload['asof']} 样本={payload['sample_days']}日 "
          f"合计={p['total_yi']}亿 量比={p['vr']} 20日均={p['ma20_yi']}亿({p['ma20_ratio']}x) "
          f"爆量={p['burst_count']}只 雷达={p['score']}({p['tier']}) 净申购={payload['net']['sum_yi']}亿 "
          f"15m回溯={s15.get('count')}次/{s15.get('days')}日 用时{time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
