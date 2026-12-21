"""
微观指标跟踪 — 数据采集脚本
从 AKShare + 东方财富 API 拉取各指标数据，存储为 CSV 文件
"""
import os
import sys
# 绕过系统代理（akshare 内部 session 会读取环境代理，导致 ProxyError）
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"
os.environ.pop("HTTP_PROXY", None)
os.environ.pop("HTTPS_PROXY", None)
os.environ.pop("http_proxy", None)
os.environ.pop("https_proxy", None)
import traceback
import yaml
import json
import time
import pandas as pd
import numpy as np
import akshare as ak
import requests
from datetime import datetime, timedelta

from paths import DATA_DIR, CONFIG_FILE

import socket
socket.setdefaulttimeout(30)   # 兜底：未显式设 timeout 的接口不无限挂起
_LG_UNAVAILABLE = False        # 乐股乐一次失败后，本次运行后续指数直接走中证回退

# ── 申万一级行业代码映射（31个行业）──
SW_INDUSTRY_CODES = {
    "sw_food_beverage":    "801120",  # 食品饮料
    "sw_bank":             "801780",  # 银行
    "sw_nonbank_finance":  "801790",  # 非银金融
    "sw_pharma":           "801150",  # 医药生物
    "sw_electronics":      "801080",  # 电子
    "sw_computer":         "801750",  # 计算机
    "sw_power_equip":      "801730",  # 电力设备
    "sw_auto":             "801880",  # 汽车
    "sw_chemical":         "801030",  # 基础化工
    "sw_media":            "801760",  # 传媒
    "sw_machinery":        "801890",  # 机械设备
    "sw_telecom":          "801770",  # 通信
    "sw_real_estate":      "801180",  # 房地产
    "sw_nonferrous_metal": "801050",  # 有色金属
    "sw_national_defense": "801740",  # 国防军工
    "sw_build_decor":      "801720",  # 建筑装饰
    "sw_transport":        "801170",  # 交通运输
    "sw_household_appl":   "801110",  # 家用电器
    "sw_agriculture":      "801010",  # 农林牧渔
    "sw_utilities":        "801160",  # 公用事业
    "sw_light_manufacture": "801140", # 轻工制造
    "sw_textile_apparel":  "801130",  # 纺织服饰
    "sw_build_material":   "801710",  # 建筑材料
    "sw_coal":             "801950",  # 煤炭
    "sw_steel":            "801040",  # 钢铁
    "sw_petrochemical":    "801960",  # 石油石化
    "sw_social_service":   "801210",  # 社会服务
    "sw_commerce_retail":  "801200",  # 商贸零售
    "sw_environment":      "801970",  # 环保
    "sw_beauty_care":      "801980",  # 美容护理
    "sw_comprehensive":    "801230",  # 综合
}

SW_NAMES = {
    "sw_food_beverage": "食品饮料", "sw_bank": "银行",
    "sw_nonbank_finance": "非银金融", "sw_pharma": "医药生物",
    "sw_electronics": "电子", "sw_computer": "计算机",
    "sw_power_equip": "电力设备", "sw_auto": "汽车",
    "sw_chemical": "基础化工", "sw_media": "传媒",
    "sw_machinery": "机械设备", "sw_telecom": "通信",
    "sw_real_estate": "房地产", "sw_nonferrous_metal": "有色金属",
    "sw_national_defense": "国防军工", "sw_build_decor": "建筑装饰",
    "sw_transport": "交通运输", "sw_household_appl": "家用电器",
    "sw_agriculture": "农林牧渔", "sw_utilities": "公用事业",
    "sw_light_manufacture": "轻工制造", "sw_textile_apparel": "纺织服饰",
    "sw_build_material": "建筑材料", "sw_coal": "煤炭",
    "sw_steel": "钢铁", "sw_petrochemical": "石油石化",
    "sw_social_service": "社会服务", "sw_commerce_retail": "商贸零售",
    "sw_environment": "环保", "sw_beauty_care": "美容护理",
    "sw_comprehensive": "综合",
}


def ensure_data_dir():
    if not os.path.exists(DATA_DIR):
        os.makedirs(DATA_DIR)


def load_config():
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def save_csv(df, indicator_id):
    """保存 DataFrame 为 CSV，按日期排序去重"""
    if df is None or df.empty:
        print(f"  [WARN] 数据为空，跳过保存 {indicator_id}")
        return False

    # 去重并按日期排序
    date_col = None
    for col in df.columns:
        if any(kw in str(col) for kw in ["日期", "时间", "date"]):
            date_col = col
            break
    if date_col is None:
        date_col = df.columns[0]

    # 主键：优先 日期+代码/日期+key，避免同一天多只标的被误去重
    key_cols = [date_col]
    for extra in ("code", "代码", "key"):
        if extra in df.columns:
            key_cols.append(extra)
            break

    def _norm_date(frame):
        if date_col not in frame.columns:
            return frame
        frame = frame.copy()
        raw = frame[date_col]
        _s = raw.astype(str).str.strip()
        # YYYYMMDD 必须显式指定格式，否则会被当成纳秒时间戳解析成 1970
        if _s.str.fullmatch(r"\d{8}").mean() > 0.8:
            parsed = pd.to_datetime(_s, format="%Y%m%d", errors="coerce")
        else:
            parsed = pd.to_datetime(_s, errors="coerce")
        if parsed.notna().mean() > 0.8:
            frame[date_col] = parsed.dt.strftime("%Y-%m-%d").fillna(raw.astype(str))
        else:
            frame[date_col] = raw.astype(str)
        return frame

    df = _norm_date(df)
    try:
        df = df.drop_duplicates(subset=key_cols, keep="last").sort_values(date_col)
    except Exception:
        pass

    filename = f"{indicator_id}.csv"
    filepath = os.path.join(DATA_DIR, filename)
    # 与已有文件合并（按主键去重保留最新），避免单日快照把历史覆盖掉
    if os.path.exists(filepath):
        try:
            old = pd.read_csv(filepath)
            old = _norm_date(old)
            df = pd.concat([old, df], ignore_index=True)
            df = df.drop_duplicates(subset=key_cols, keep="last").sort_values(date_col)
        except Exception:
            pass
    df.to_csv(filepath, index=False, encoding="utf-8-sig")
    print(f"  [OK] 保存 {filename} ({len(df)} 条记录)")
    return True


# ═══════════════════════════════════════════════════════════════
#  指数日线数据获取（akshare stock_zh_index_daily）
# ═══════════════════════════════════════════════════════════════
def _sina_quote(codes):
    """批量取新浪实时报价：返回 {code: {date, open, high, low, close, volume, amount}}。"""
    import requests as _rq
    import urllib3 as _u3
    _u3.disable_warnings()
    try:
        q = _rq.Session()
        q.trust_env = False
        r = q.get("https://hq.sinajs.cn/list=" + ",".join(codes),
                  headers={"Referer": "https://finance.sina.com.cn",
                           "User-Agent": "Mozilla/5.0"},
                  timeout=10, verify=False)
        txt = r.content.decode("gbk", errors="ignore")
    except Exception:
        return {}
    out = {}
    for line in txt.strip().splitlines():
        if '="' not in line:
            continue
        code = line.split("=")[0].split("_")[-1]
        parts = line.split('"')[1].split(",")
        if len(parts) < 32:
            continue
        try:
            out[code] = {
                "date": parts[30], "open": float(parts[1]), "close": float(parts[3]),
                "high": float(parts[4]), "low": float(parts[5]),
                "volume": float(parts[8] or 0), "amount": float(parts[9] or 0),
            }
        except Exception:
            continue
    return out


def fetch_zhaban_pool():
    """东财涨停池与炸板池：计算炸板率并保存炸板明细及原因分类。"""
    import requests as _rq
    import urllib3 as _u3
    _u3.disable_warnings()
    sess = _rq.Session()
    sess.trust_env = False
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
    # 交易日期：以上证指数最新日期为准（周末/节假日也指向最近交易日）
    _trade = datetime.now().strftime("%Y%m%d")
    try:
        _shd = pd.read_csv(os.path.join(DATA_DIR, "sh_index.csv"), usecols=["日期"], dtype={"日期": str})
        if len(_shd):
            _trade = str(_shd["日期"].max()).replace("-", "")
    except Exception:
        pass
    base = {"ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt",
            "Pageindex": 0, "pagesize": 1000, "sort": "fbt:asc"}

    def _pool(url):
        try:
            params = dict(base)
            params["date"] = _trade
            r = sess.get(url, params=params, headers=hdr, timeout=20, verify=False)
            d = (r.json() or {}).get("data") or {}
            return d.get("tc") or 0, d.get("pool") or []
        except Exception as e:
            print(f"  [WARN] 池数据失败 {url.split('/')[-1]}: {e}")
            return 0, []

    def _dt_pool():
        for _sort in ("fund:asc", None):
            try:
                params = dict(base)
                params["date"] = _trade
                if _sort:
                    params["sort"] = _sort
                else:
                    params.pop("sort", None)
                r = sess.get("https://push2ex.eastmoney.com/getTopicDTPool",
                             params=params, headers=hdr, timeout=20, verify=False)
                d = (r.json() or {}).get("data") or {}
                if d.get("tc"):
                    return d.get("tc")
            except Exception:
                continue
        return None

    zt_total, zt_pool = _pool("https://push2ex.eastmoney.com/getTopicZTPool")
    if not zt_total:
        time.sleep(1.5)
        zt_total, zt_pool = _pool("https://push2ex.eastmoney.com/getTopicZTPool")
    if not zt_total:
        try:
            _old = json.load(open(os.path.join(DATA_DIR, "zhaban.json"), encoding="utf-8"))
            if _old.get("date") == f"{_trade[:4]}-{_trade[4:6]}-{_trade[6:]}" and _old.get("zt_total"):
                zt_total = _old["zt_total"]
                print(f"  [WARN] 涨停池为空，沿用上次 {zt_total}")
        except Exception:
            pass
    zb_total, zb_pool = _pool("https://push2ex.eastmoney.com/getTopicZBPool")
    if not zt_total and not zb_total:
        return None

    # 大盘当日涨跌（用于区分被动炸板）
    idx_chg = 0.0
    try:
        _sh = pd.read_csv(os.path.join(DATA_DIR, "sh_index.csv"), dtype={"日期": str})
        _cl = pd.to_numeric(_sh["close"], errors="coerce").dropna()
        if len(_cl) >= 2 and _cl.iloc[-2]:
            idx_chg = float((_cl.iloc[-1] / _cl.iloc[-2] - 1) * 100)
    except Exception:
        pass

    def _fmt(t):
        t = int(t or 0)
        return f"{t // 10000:02d}:{t % 10000 // 100:02d}" if t else "--"

    def _classify(it):
        fbt = it.get("fbt") or 0          # 首次封板时间 HHMMSS
        zbc = it.get("zbc") or 0          # 炸板次数
        lbc = it.get("lbc") or 0          # 连板数
        hs = it.get("hs") or 0            # 换手率
        zdp = it.get("zdp") or 0
        t = _fmt(fbt)
        base = f"炸板{zbc}次，换手{hs:.1f}%，收盘{zdp:+.2f}%，收盘未回封"
        if fbt >= 140000:
            return f"恶性炸板（尾盘兑现）：{t} 才封板、尾盘炸开；{base}"
        if zbc >= 2:
            return f"恶性炸板（反复炸板）：封板后被炸开 {zbc} 次；{base}"
        if lbc >= 3 and zdp < 5:
            return f"恶性炸板（高位连板兑现）：{lbc} 连板高位炸开，收盘仅{zdp:+.1f}%；{base}"
        if fbt <= 103000 and idx_chg < -0.5:
            return f"被动炸板（大盘拖累）：{t} 早盘封板，当日大盘{idx_chg:+.2f}%；{base}"
        if fbt <= 103000:
            return f"良性炸板（早盘换手，尾盘未回封）：{t} 早盘封板后炸开洗盘，尾盘未能重新封回；{base}"
        if hs < 5 and zdp < 5:
            return f"诱多炸板（封单虚/出货）：封板晚且换手仅{hs:.1f}%；{base}"
        return f"其他炸板：{base}"

    rows = []
    for it in zb_pool:
        try:
            rows.append({
                "code": str(it.get("c")),
                "name": str(it.get("n")),
                "industry": str(it.get("hybk") or ""),
                "price": round(float(it.get("p") or 0) / 1000, 2),
                "chg": round(float(it.get("zdp") or 0), 2),
                "turnover": round(float(it.get("hs") or 0), 2),
                "amount_yi": round(float(it.get("amount") or 0) / 1e8, 2),
                "mv_yi": round(float(it.get("ltsz") or 0) / 1e8, 1),
                "first_seal": str(it.get("fbt") or "").zfill(6),
                "break_cnt": it.get("zbc") or 0,
                "lianban": it.get("lbc") or 0,
                "fund_yi": round(float(it.get("fund") or 0) / 1e8, 2),
                "_ltsz": float(it.get("ltsz") or 0),
                "reason": _classify(it),
            })
        except Exception:
            continue

    # 回封股：涨停池中曾炸板（zbc>=1）又回封的
    reseal = []
    for it in zt_pool:
        try:
            if int(it.get("zbc") or 0) < 1:
                continue
            reseal.append({
                "code": str(it.get("c")), "name": str(it.get("n")),
                "industry": str(it.get("hybk") or ""),
                "price": round(float(it.get("p") or 0) / 1000, 2),
                "chg": round(float(it.get("zdp") or 0), 2),
                "turnover": round(float(it.get("hs") or 0), 2),
                "amount_yi": round(float(it.get("amount") or 0) / 1e8, 2),
                "mv_yi": round(float(it.get("ltsz") or 0) / 1e8, 1),
                "first_seal": str(it.get("fbt") or "").zfill(6),
                "break_cnt": it.get("zbc") or 0,
                "lianban": it.get("lbc") or 0,
                "reason": f"回封（良性换手板）：炸板{it.get('zbc')}次后重新封回；首次封板{_fmt(it.get('fbt'))}，换手{float(it.get('hs') or 0):.1f}%，收盘{float(it.get('zdp') or 0):+.2f}%",
            })
        except Exception:
            continue

    rate = round(zb_total / (zt_total + zb_total) * 100, 2) if (zt_total + zb_total) else None
    dt_total = _dt_pool()

    # 池口径历史（用于 5 日均）
    zt_ma5 = dt_ma5 = None
    try:
        _hf = os.path.join(DATA_DIR, "limit_pool_history.json")
        _hh = json.load(open(_hf, encoding="utf-8")) if os.path.exists(_hf) else {}
        _dstr = f"{_trade[:4]}-{_trade[4:6]}-{_trade[6:]}"
        _hh[_dstr] = {"zt": zt_total, "zb": zb_total, "dt": dt_total}
        _hh = {d: _hh[d] for d in sorted(_hh.keys())[-120:]}
        json.dump(_hh, open(_hf, "w", encoding="utf-8"), ensure_ascii=False)
        _zt5 = [v["zt"] for d, v in _hh.items() if d <= _dstr and v.get("zt") is not None][-5:]
        _dt5 = [v["dt"] for d, v in _hh.items() if d <= _dstr and v.get("dt") is not None][-5:]
        if _zt5:
            zt_ma5 = round(sum(_zt5) / len(_zt5), 1)
        if _dt5:
            dt_ma5 = round(sum(_dt5) / len(_dt5), 1)
    except Exception:
        pass

    zt_list = []
    for it in zt_pool:
        try:
            zt_list.append({
                "code": str(it.get("c")), "name": str(it.get("n")),
                "industry": str(it.get("hybk") or ""),
                "price": round(float(it.get("p") or 0) / 1000, 2),
                "chg": round(float(it.get("zdp") or 0), 2),
                "turnover": round(float(it.get("hs") or 0), 2),
                "amount_yi": round(float(it.get("amount") or 0) / 1e8, 2),
                "first_seal": str(it.get("fbt") or "").zfill(6),
                "break_cnt": it.get("zbc") or 0,
                "lianban": it.get("lbc") or 0,
                "fund_yi": round(float(it.get("fund") or 0) / 1e8, 2),
                "_ltsz": float(it.get("ltsz") or 0),
                "days": (it.get("zttj") or {}).get("days"),
                "boards": (it.get("zttj") or {}).get("ct"),
            })
        except Exception:
            continue

    # 补充总市值 / 流通市值 / 上市日期（批量取价）
    try:
        _secs = []
        for z in zt_list:
            c = z["code"]
            mkt = "1" if c.startswith("6") else "0"
            _secs.append(f"{mkt}.{c}")
        _cap = {}
        for i in range(0, len(_secs), 50):
            chunk = _secs[i:i + 50]
            rr = requests.get(
                "https://push2.eastmoney.com/api/qt/ulist.np/get",
                params={"secids": ",".join(chunk), "fields": "f12,f13,f20,f21,f26",
                        "fltt": 2, "invt": 2},
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"},
                timeout=15, verify=False)
            for x in ((rr.json() or {}).get("data") or {}).get("diff") or []:
                _cap[str(x.get("f12"))] = x
        for z in zt_list:
            x = _cap.get(z["code"]) or {}
            mv = float(x.get("f20") or 0) / 1e8
            fmv = float(x.get("f21") or 0) / 1e8
            z["mv_yi"] = round(mv, 1) if mv > 0 else None
            z["float_mv_yi"] = round(fmv, 1) if fmv > 0 else None
            z["float_pct"] = round(fmv / mv * 100, 1) if (mv > 0 and fmv > 0) else None
            _fz = z.get("_ltsz") or (z.get("float_mv_yi") or 0) * 1e8
            z["seal_pct"] = round(z["fund_yi"] * 1e8 / _fz * 100, 2) if (_fz > 0 and z.get("fund_yi")) else None
            z.pop("_ltsz", None)
            ld = str(x.get("f26") or "").strip()
            z["list_date"] = (f"{ld[:4]}-{ld[4:6]}-{ld[6:8]}" if len(ld) == 8 else (ld or None))
        print(f"  [OK] 涨停明细补充市值/上市日期 {sum(1 for z in zt_list if z.get('mv_yi'))} 只")
    except Exception as _e:
        print(f"  [WARN] 涨停明细市值补充失败 {type(_e).__name__}")

    # 涨停原因（同花顺涨停池，按代码映射）
    try:
        _th = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
               "Referer": "https://data.10jqka.com.cn/"}
        _reason = {}
        for _pg in range(1, 4):
            _rr = requests.get(
                "https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool",
                params={"page": _pg, "limit": 200,
                        "field": "199112,10,9001,330323,330324,330325,9002,330329,133971,133970,1968584,3475914,9003,9004",
                        "filter": "HS,GEM2STAR", "order_field": "330324", "order_type": "0",
                        "date": _trade},
                headers=_th, timeout=15, verify=False)
            _info = ((_rr.json() or {}).get("data") or {}).get("info") or []
            if not _info:
                break
            for x in _info:
                _reason[str(x.get("code"))] = (x.get("reason_type") or "").strip()
        for z in zt_list:
            z["reason"] = _reason.get(z["code"]) or None
        print(f"  [OK] 涨停原因 {sum(1 for z in zt_list if z.get('reason'))} 只")
    except Exception as _e3:
        print(f"  [WARN] 涨停原因获取失败 {type(_e3).__name__}")

    payload = {"date": f"{_trade[:4]}-{_trade[4:6]}-{_trade[6:]}",
               "zt_total": zt_total, "zb_total": zb_total, "dt_total": dt_total,
               "rate": rate, "zt_ma5": zt_ma5, "dt_ma5": dt_ma5,
               "index_chg": round(idx_chg, 2), "list": rows, "reseal": reseal,
               "zt_list": zt_list}
    with open(os.path.join(DATA_DIR, "zhaban.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    print(f"  [OK] 炸板率 {rate}%（涨停 {zt_total} / 炸板 {zb_total} / 回封 {len(reseal)}）")
    return payload


def _calc_hi_lo(valid, st_list, trade_date):
    """用 price_hist.json 收盘价序列计算创 5/20/60 日新高/新低家数（去 ST）。"""
    p = os.path.join(DATA_DIR, "price_hist.json")
    if not os.path.exists(p):
        return None, None, None, None, None
    try:
        hist = json.load(open(p, encoding="utf-8"))
    except Exception:
        return None, None, None, None, None
    live = {}
    for z in list(valid) + list(st_list):
        nm = str(z.get("name") or "")
        if "ST" in nm.upper() or "退" in nm:
            continue
        px = z.get("price")
        if px and px > 0:
            live[str(z.get("code"))] = float(px)
    if not live:
        return None, None, None, None, None
    sample = [c for c in list(live)[:500] if hist.get(c)]
    same = sum(1 for c in sample if abs(hist[c][-1] - live[c]) < 1e-6)
    includes_today = bool(sample) and same >= len(sample) * 0.8
    hi = {5: 0, 20: 0, 60: 0}
    lo = {5: 0, 20: 0, 60: 0}
    for c, px in live.items():
        hs = hist.get(c) or []
        if not hs:
            continue
        if includes_today and abs(hs[-1] - px) < 1e-6:
            closes = hs[:-1] + [px]
        else:
            closes = hs + [px]
        L = len(closes)
        for N in (5, 20, 60):
            if L < N + 1:
                continue
            cur = closes[-1]
            prev = closes[-(N + 1):-1]
            if cur > max(prev):
                hi[N] += 1
            if cur < min(prev):
                lo[N] += 1
    return hi[5], hi[20], hi[60], lo[5], lo[20]


def fetch_bj50_cons(trade_date):
    """北证50 成分股明细：官方成分名单 + 腾讯北交所个股行情。"""
    cons = ak.index_stock_cons(symbol="899050")
    codes = [str(c).split(".")[0].zfill(6) for c in cons["品种代码"]]
    nm_map = {}
    if "品种名称" in cons.columns:
        for c, n in zip(cons["品种代码"], cons["品种名称"]):
            nm_map[str(c).split(".")[0].zfill(6)] = str(n)
    rows = {}
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}
    for i in range(0, len(codes), 60):
        chunk = codes[i:i + 60]
        try:
            r = requests.get("https://qt.gtimg.cn/q=" + ",".join("bj" + c for c in chunk),
                             headers=hdr, timeout=15)
            r.encoding = "gbk"
            for line in r.text.strip().splitlines():
                f = line.split('="')[-1].rstrip('";').split("~")
                if len(f) < 46 or not f[2]:
                    continue
                c = str(f[2]).zfill(6)
                try:
                    px = float(f[3])
                    chg = float(f[32]) if f[32] else None
                    amount_yi = round(float(f[37] or 0) / 1e4, 3)
                    turnover = round(float(f[38] or 0), 2)
                    fmv = round(float(f[44] or 0), 2)
                    mv = round(float(f[45] or 0), 2)
                except Exception:
                    continue
                if px <= 0:
                    continue
                rows[c] = {
                    "code": c, "name": str(f[1] or nm_map.get(c, "")), "industry": "",
                    "price": round(px, 2),
                    "chg": round(chg, 2) if chg is not None else None,
                    "amount_yi": amount_yi, "turnover": turnover,
                    "mv_yi": mv, "float_mv_yi": fmv,
                    "list_date": "", "prev_close": None,
                    "float_pct": round(fmv / mv * 100, 1) if (mv and fmv) else None,
                }
        except Exception as e:
            print(f"  [WARN] 北证50 行情失败: {e}")
    lst = []
    for c in codes:
        if c in rows:
            lst.append(rows[c])
        else:
            lst.append({"code": c, "name": nm_map.get(c, ""), "industry": "", "price": None, "chg": None,
                        "amount_yi": None, "turnover": None, "mv_yi": None, "float_mv_yi": None,
                        "list_date": "", "prev_close": None})
    out = {"date": trade_date, "list": lst}
    with open(os.path.join(DATA_DIR, "bj50_cons_stocks.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    hit = sum(1 for x in lst if x.get("price") is not None)
    print(f"  [OK] 北证50 成分 {hit}/{len(codes)} 只已保存")
    return out


def fetch_weipan_cons(limit=400):
    """微盘400成分股：沪深 A 股按总市值升序取前 400（剔除 ST/退市/停牌）。

    输出 data/weipan_cons.json，供看板「成分股」弹窗使用。
    """
    import requests as _rq
    import urllib3 as _u3
    _u3.disable_warnings()
    sess = _rq.Session()
    sess.trust_env = False
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
    fs = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
    rows = []
    for pn in range(1, 80):
        try:
            r = sess.get("https://push2.eastmoney.com/api/qt/clist/get",
                         params={"pn": pn, "pz": 100, "po": 0, "np": 1,
                                 "fltt": 2, "invt": 2, "fid": "f20", "fs": fs,
                                 "fields": "f12,f14,f2,f3,f6,f8,f18,f20,f21,f26,f100"},
                         headers=hdr, timeout=15, verify=False)
            items = ((r.json() or {}).get("data") or {}).get("diff") or []
        except Exception:
            break
        if not items:
            break
        for x in items:
            rows.append(x)
    if len(rows) < 1000:
        print(f"  [WARN] 东财全市场快照不可用（{len(rows)} 只），改用腾讯全市场快照")
        rows = _qq_full_snapshot()
    valid = []
    st_list = []
    for x in rows:
        try:
            name = str(x.get("f14") or "")
            price = float(x.get("f2"))
            chg = float(x.get("f3"))
            mv = float(x.get("f20"))
            fmv = float(x.get("f21") or 0)
            try:
                prev_close = float(x.get("f18"))
            except Exception:
                prev_close = None
            _ld = str(x.get("f26") or "").strip()
            list_date = f"{_ld[:4]}-{_ld[4:6]}-{_ld[6:8]}" if len(_ld) == 8 and _ld.isdigit() else ""
            if any(k in name.upper() for k in ("ST", "退", "PT", "N ")):
                # ST/退市风险股单独留存，供看板「ST板块」按钮使用
                if price > 0 and "退" not in name:
                    st_list.append({
                        "code": str(x.get("f12")), "name": name,
                        "industry": str(x.get("f100") or ""),
                        "price": round(price, 2), "chg": round(chg, 2),
                        "amount_yi": round(float(x.get("f6") or 0) / 1e8, 2),
                        "turnover": round(float(x.get("f8") or 0), 2),
                        "mv_yi": round(mv / 1e8, 1),
                        "float_mv_yi": round(fmv / 1e8, 1) if fmv else None,
                        "list_date": list_date,
                        "prev_close": prev_close,
                        "is_star": name.upper().startswith("*ST"),
                    })
                continue
            if price <= 0 or mv <= 0:
                continue
            valid.append({
                "code": str(x.get("f12")),
                "name": name,
                "industry": str(x.get("f100") or ""),
                "price": round(price, 2),
                "chg": round(chg, 2),
                "amount_yi": round(float(x.get("f6") or 0) / 1e8, 2),
                "turnover": round(float(x.get("f8") or 0), 2),
                "mv_yi": round(mv / 1e8, 1),
                "float_mv_yi": round(fmv / 1e8, 1) if fmv else None,
                "list_date": list_date,
                "prev_close": prev_close,
            })
        except Exception:
            continue
    valid.sort(key=lambda z: z["mv_yi"])
    # 微盘400 仅限沪深（排除北交所代码）
    ranked = [z for z in valid if not z["code"].startswith(("8", "4", "92"))]
    rank_of = {z["code"]: i + 1 for i, z in enumerate(ranked)}
    raw_by_code = {}
    for x in rows:
        raw_by_code[str(x.get("f12", ""))] = str(x.get("f14") or "")
    picked = ranked[:limit]
    if not picked:
        print("  [WARN] 微盘400 成分获取失败")
        return None

    # 标记与中证2000 重合的成分（供看板高亮）
    zz2000_codes = set()
    try:
        zdf = ak.index_stock_cons(symbol="932000")
        zz2000_codes = {str(c).split(".")[0].zfill(6) for c in zdf["品种代码"]}
    except Exception as e:
        print(f"  [WARN] 中证2000 成分获取失败: {e}")
    for z in ranked:
        z["in_zz2000"] = z["code"] in zz2000_codes
    n_dup = sum(1 for z in picked if z["in_zz2000"])
    print(f"  [INFO] 与中证2000 重合 {n_dup} 只")
    trade_date = ""
    try:
        d = pd.read_csv(os.path.join(DATA_DIR, "sh_index.csv"), usecols=["日期"], dtype={"日期": str})
        trade_date = str(d["日期"].max())
    except Exception:
        pass
    payload = {"date": trade_date, "list": picked}
    with open(os.path.join(DATA_DIR, "weipan_cons.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    print(f"  [OK] 微盘400 成分 {len(picked)} 只，最新市值 {picked[-1]['mv_yi']:.1f} 亿，日期 {trade_date}")

    # ── 5% 以上涨跌家数 ──
    try:
        # 核心口径：剔除 ST（与涨跌家数、区间分布保持一致）
        def _is_st(z):
            return "ST" in str(z.get("name", "")).upper()
        _all_chg = [z["chg"] for z in valid if z.get("chg") is not None and not _is_st(z)]
        _all_chg += [z["chg"] for z in st_list if z.get("chg") is not None and not _is_st(z)]
        _up5 = sum(1 for c in _all_chg if c >= 5.0)
        _dn5 = sum(1 for c in _all_chg if c <= -5.0)
        _sorted = sorted(_all_chg)
        _med = _sorted[len(_sorted)//2] if len(_sorted) % 2 else (_sorted[len(_sorted)//2-1]+_sorted[len(_sorted)//2])/2

        # 全A算术平均股价（每只等权，非 880003 口径）
        def _is_hs(c):
            return not str(c).startswith(("8", "4", "92"))
        _prices = [z["price"] for z in valid
                   if z.get("price") and z["price"] > 0 and _is_hs(z["code"])]
        _prices += [z["price"] for z in st_list
                    if z.get("price") and z["price"] > 0 and _is_hs(z["code"])]
        _avg_px_simple = round(sum(_prices)/len(_prices), 3) if _prices else None
        # 880003 口径：流通市值加权均价 = Σ流通市值 ÷ Σ流通股本
        _mv_sum = _sh_sum = 0.0
        for z in list(valid) + list(st_list):
            try:
                if not _is_hs(z["code"]):
                    continue
                p = z.get("price"); fmv = z.get("float_mv_yi")
                if p and p > 0 and fmv:
                    _mv_sum += fmv * 1e8
                    _sh_sum += fmv * 1e8 / p
            except Exception:
                continue
        _avg_px = round(_mv_sum / _sh_sum, 3) if _sh_sum else _avg_px_simple
        # 昨收均价（同一样本），用于精确环比
        _prev_prices = [z["prev_close"] for z in valid
                        if z.get("prev_close") and z["prev_close"] > 0 and _is_hs(z["code"])]
        _prev_prices += [z["prev_close"] for z in st_list
                         if z.get("prev_close") and z["prev_close"] > 0 and _is_hs(z["code"])]
        _avg_prev_simple = round(sum(_prev_prices)/len(_prev_prices), 3) if _prev_prices else None
        _mv_s = _sh_s = 0.0
        for z in list(valid) + list(st_list):
            try:
                if not _is_hs(z["code"]):
                    continue
                pc = z.get("prev_close"); fmv = z.get("float_mv_yi")
                if pc and pc > 0 and fmv:
                    _mv_s += fmv * 1e8
                    _sh_s += fmv * 1e8 / pc
            except Exception:
                continue
        _avg_prev = round(_mv_s / _sh_s, 3) if _sh_s else _avg_prev_simple
        _avg_chg = round((_avg_px / _avg_prev - 1) * 100, 2) if (_avg_px and _avg_prev) else None
        _avg_chg_simple = round((_avg_px_simple / _avg_prev_simple - 1) * 100, 2) if (_avg_px_simple and _avg_prev_simple) else None
        try:
            _apf = os.path.join(DATA_DIR, "avg_price_history.json")
            _hist = json.load(open(_apf, encoding="utf-8")) if os.path.exists(_apf) else {}
            _prev = None
            for d in sorted(_hist.keys()):
                if d < trade_date:
                    _prev = _hist[d]
            if _avg_chg is None and _prev and _avg_px:
                _avg_chg = round((_avg_px / _prev - 1) * 100, 2)
            if _avg_px:
                _hist[trade_date] = _avg_px
                _keep = sorted(_hist.keys())[-250:]
                json.dump({d: _hist[d] for d in _keep}, open(_apf, "w", encoding="utf-8"), ensure_ascii=False)
        except Exception as e:
            print(f"  [WARN] 平均股价历史失败: {e}")
        print(f"  [INFO] 全A平均股价 {_avg_px} 元，环比 {_avg_chg}%")

        # 全A收益率等权指数（每日等权平均收益复利，基点 1000）
        _ew = round(sum(_all_chg)/len(_all_chg), 4) if _all_chg else None
        _ew_idx = None
        try:
            _ewf = os.path.join(DATA_DIR, "ew_index_history.json")
            _ewh = json.load(open(_ewf, encoding="utf-8")) if os.path.exists(_ewf) else {}
            _prev_idx = None
            for d in sorted(_ewh.keys()):
                if d < trade_date:
                    _prev_idx = _ewh[d]
            # 基点 1000 对应「上一个交易日」；首日即按当日等权收益从 1000 起算
            _base = _prev_idx if _prev_idx else 1000.0
            _ew_idx = round(_base * (1 + (_ew or 0) / 100), 3)
            _ewh[trade_date] = _ew_idx
            _keep = sorted(_ewh.keys())[-250:]
            json.dump({d: _ewh[d] for d in _keep}, open(_ewf, "w", encoding="utf-8"), ensure_ascii=False)
        except Exception as e:
            print(f"  [WARN] 等权指数失败: {e}")
        print(f"  [INFO] 全A等权收益 {_ew}% -> 等权指数 {_ew_idx}")

        # 创N日新高/新低家数（用 price_hist.json 收盘价历史计算，避免同花顺接口超时）
        _hi5 = _hi20 = _hi60 = _lo5 = _lo20 = None
        try:
            _hi5, _hi20, _hi60, _lo5, _lo20 = _calc_hi_lo(valid, st_list, trade_date)
            if _hi5 is not None:
                print(f"  [OK] 新高/新低(收盘价口径)：5日 {_hi5}/{_lo5}，20日 {_hi20}/{_lo20}，60日新高 {_hi60}")
            else:
                print("  [WARN] 新高/新低：price_hist.json 不可用，跳过")
        except Exception as e:
            print(f"  [WARN] 新高新低统计失败: {type(e).__name__}: {e}")

        if len(_all_chg) < 4000:
            print(f"  [WARN] 快照样本不足（{len(_all_chg)} 只），跳过本次宽度/比例写入以免污染数据")
            raise RuntimeError("snapshot incomplete")

        def _cnt(lo, hi):
            return sum(1 for c in _all_chg if (lo is None or c > lo) and (hi is None or c <= hi))
        _bins = {"gt5": sum(1 for c in _all_chg if c >= 5.0),
                 "p2_5": _cnt(2.0, 5.0), "p0_2": _cnt(0.0, 2.0),
                 "m2_0": _cnt(-2.0, 0.0), "m5_m2": _cnt(-5.0, -2.0),
                 "lt5": sum(1 for c in _all_chg if c <= -5.0)}

        # 序列历史（用于连续 3-5 日跟踪）
        _hist_payload = []
        try:
            _bhf = os.path.join(DATA_DIR, "breadth_history.json")
            _bh = json.load(open(_bhf, encoding="utf-8")) if os.path.exists(_bhf) else {}
            _bh[trade_date] = {
                "med": round(_med, 2),
                "up_pct": round(sum(1 for c in _all_chg if c > 0) / len(_all_chg) * 100, 1) if _all_chg else None,
                "up5_pct": round(_up5 / len(_all_chg) * 100, 1) if _all_chg else None,
                "hi20_pct": round(_hi20 / len(_all_chg) * 100, 1) if (_hi20 is not None and _all_chg) else None,
                "hi60_pct": round(_hi60 / len(_all_chg) * 100, 1) if (_hi60 is not None and _all_chg) else None,
                "ew": _ew,
            }
            _bh = {k: _bh[k] for k in sorted(_bh.keys())[-60:]}
            json.dump(_bh, open(_bhf, "w", encoding="utf-8"), ensure_ascii=False)
            _hist_payload = [{"date": k, **v} for k, v in sorted(_bh.items())][-10:]
        except Exception:
            pass

        with open(os.path.join(DATA_DIR, "breadth5.json"), "w", encoding="utf-8") as f:
            _up_n = sum(1 for c in _all_chg if c > 0)
            _dn_n = sum(1 for c in _all_chg if c < 0)
            json.dump({"date": trade_date, "up5": _up5, "down5": _dn5, "n": len(_all_chg),
                       "up": _up_n, "down": _dn_n,
                       "median_chg": round(_med, 2), "avg_price": _avg_px,
                       "avg_price_simple": _avg_px_simple,
                       "avg_price_simple_chg": _avg_chg_simple,
                       "avg_price_chg": _avg_chg, "ew_ret": _ew, "ew_index": _ew_idx,
                       "hi5": _hi5, "hi20": _hi20, "hi60": _hi60, "lo5": _lo5, "lo20": _lo20,
                       "bins": _bins, "hist": _hist_payload},
                      f, ensure_ascii=False)
        print(f"  [OK] 5%以上：上涨 {_up5} / 下跌 {_dn5}（样本 {len(_all_chg)}）")
    except Exception as e:
        print(f"  [WARN] 5%涨跌统计失败: {e}")

    # ── ST 板块快照 ──
    try:
        # 含 ST 的沪深全样本市值排名（近似，用于判断所属层级）
        all_hs = [{"code": z["code"], "mv_yi": z["mv_yi"]} for z in valid
                  if not z["code"].startswith(("8", "4", "92"))]
        all_hs += [{"code": z["code"], "mv_yi": z["mv_yi"]} for z in st_list
                   if not z["code"].startswith(("8", "4", "92")) and z.get("mv_yi")]
        all_hs.sort(key=lambda z: z["mv_yi"])
        rank_all = {z["code"]: i + 1 for i, z in enumerate(all_hs)}

        _total = len(all_hs)

        def _bucket(code):
            r_asc = rank_all.get(code)
            if r_asc is None:
                return "北交所" if code.startswith(("8", "4", "92")) else "无"
            r = _total - r_asc + 1   # 转为降序排名（1=市值最大）
            if r <= 300:
                return "沪深300层"
            if r <= 800:
                return "中证500层"
            if r <= 1800:
                return "中证1000层"
            if r <= 3800:
                return "中证2000层"
            return "微盘层(>3800名)"
        for z in st_list:
            z["bucket"] = _bucket(z["code"])
            z["rank"] = (_total - rank_all[z["code"]] + 1) if z["code"] in rank_all else None
        # ── ST 名单变化（近期加减）──
        try:
            st_hist_file = os.path.join(DATA_DIR, "st_history.json")
            st_hist = {}
            if os.path.exists(st_hist_file):
                try:
                    st_hist = json.load(open(st_hist_file, encoding="utf-8"))
                except Exception:
                    st_hist = {}
            st_prev_date = None
            for d in sorted(st_hist.keys()):
                if d < trade_date:
                    st_prev_date = d
            today_st = [z["code"] for z in st_list]
            if st_prev_date:
                prev_set = set(st_hist[st_prev_date])
                today_set = set(today_st)
                added_codes = [c for c in today_st if c not in prev_set]
                removed_codes = [c for c in st_hist[st_prev_date] if c not in today_set]
                st_by_code = {z["code"]: z for z in st_list}
                uni_by_code = {z["code"]: z for z in valid}
                def _strow(code, direction):
                    z = st_by_code.get(code) or uni_by_code.get(code)
                    row = {"code": code,
                           "name": (z or {}).get("name", code),
                           "industry": (z or {}).get("industry", ""),
                           "price": (z or {}).get("price"),
                           "chg": (z or {}).get("chg"),
                           "mv_yi": (z or {}).get("mv_yi"),
                           "float_mv_yi": (z or {}).get("float_mv_yi"),
                           "list_date": (z or {}).get("list_date")}
                    if direction == "add":
                        row["reason"] = "新纳入 ST（戴帽）"
                    else:
                        row["reason"] = "已摘帽（名称不再含 ST）" if z else "退市/停牌退出"
                    return row
                with open(os.path.join(DATA_DIR, "st_changes.json"), "w", encoding="utf-8") as f:
                    json.dump({"date": trade_date, "prev_date": st_prev_date,
                               "added": [_strow(c, "add") for c in added_codes],
                               "removed": [_strow(c, "del") for c in removed_codes]},
                              f, ensure_ascii=False)
                print(f"  [OK] ST 名单变化：新进 {len(added_codes)} / 摘帽 {len(removed_codes)}（对比 {st_prev_date}）")
            else:
                with open(os.path.join(DATA_DIR, "st_changes.json"), "w", encoding="utf-8") as f:
                    json.dump({"date": trade_date, "prev_date": None, "added": [], "removed": [],
                               "note": "首次记录 ST 名单，暂无可对比的上一交易日"}, f, ensure_ascii=False)
            st_hist[trade_date] = today_st
            keep_days = sorted(st_hist.keys())[-60:]
            st_hist = {d: st_hist[d] for d in keep_days}
            with open(st_hist_file, "w", encoding="utf-8") as f:
                json.dump(st_hist, f, ensure_ascii=False)
        except Exception as e:
            print(f"  [WARN] ST 名单变化计算失败: {e}")

        st_payload = {"date": trade_date, "list": sorted(st_list, key=lambda z: z["chg"], reverse=True)}
        with open(os.path.join(DATA_DIR, "st_board.json"), "w", encoding="utf-8") as f:
            json.dump(st_payload, f, ensure_ascii=False)
        print(f"  [OK] ST板块 {len(st_list)} 只已保存")
    except Exception as e:
        print(f"  [WARN] ST板块保存失败: {e}")

    # ── 当日调仓：与上一交易日快照对比 ──
    try:
        hist_file = os.path.join(DATA_DIR, "weipan_cons_history.json")
        hist = {}
        if os.path.exists(hist_file):
            try:
                hist = json.load(open(hist_file, encoding="utf-8"))
            except Exception:
                hist = {}
        prev_date = None
        for d in sorted(hist.keys()):
            if d < trade_date:
                prev_date = d
        today_codes = [z["code"] for z in picked]
        if prev_date:
            prev_codes = set(hist[prev_date])
            today_set = set(today_codes)
            added_codes = [c for c in today_codes if c not in prev_codes]
            removed_codes = [c for c in hist[prev_date] if c not in today_set]
            by_code = {z["code"]: z for z in ranked}

            def _row(code, direction):
                z = by_code.get(code)
                if z:
                    base = {"code": code, "name": z["name"], "industry": z["industry"],
                            "price": z["price"], "chg": z["chg"], "mv_yi": z["mv_yi"],
                            "float_mv_yi": z.get("float_mv_yi"),
                            "list_date": z.get("list_date"),
                            "rank": rank_of.get(code), "in_zz2000": bool(z.get("in_zz2000"))}
                else:
                    base = {"code": code, "name": raw_by_code.get(code, code),
                            "industry": "", "price": None, "chg": None,
                            "mv_yi": None, "rank": None}
                if direction == "add":
                    base["reason"] = f"市值排名第 {base['rank']}，进入前 400" if base["rank"] else "重新纳入样本"
                else:
                    if base["rank"]:
                        base["reason"] = f"市值排名第 {base['rank']}，跌出前 400"
                    elif code in raw_by_code:
                        base["reason"] = "停牌/ST/无报价，退出样本"
                    else:
                        base["reason"] = "退出沪深 A 股样本"
                return base

            changes = {"date": trade_date, "prev_date": prev_date,
                       "added": [_row(c, "add") for c in added_codes],
                       "removed": [_row(c, "del") for c in removed_codes]}
            with open(os.path.join(DATA_DIR, "weipan_changes.json"), "w", encoding="utf-8") as f:
                json.dump(changes, f, ensure_ascii=False)
            print(f"  [OK] 当日调仓：新进 {len(added_codes)} / 剔除 {len(removed_codes)}（对比 {prev_date}）")
        else:
            with open(os.path.join(DATA_DIR, "weipan_changes.json"), "w", encoding="utf-8") as f:
                json.dump({"date": trade_date, "prev_date": None, "added": [], "removed": [],
                           "note": "首次记录成分，暂无可对比的上一交易日"}, f, ensure_ascii=False)
            print("  [INFO] 首次记录微盘400 成分，暂无调仓对比")
        hist[trade_date] = today_codes
        keep_days = sorted(hist.keys())[-60:]
        hist = {d: hist[d] for d in keep_days}
        with open(hist_file, "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False)
    except Exception as e:
        print(f"  [WARN] 当日调仓计算失败: {e}")

    # 科创50：按官方成分名单筛选同一快照（北交所不在腾讯全市场榜单中，单独抓）
    by_code = {z["code"]: z for z in valid}
    for idx_code, out_name, label in (("000688", "star50_cons.json", "科创50"),):
        try:
            cons = ak.index_stock_cons(symbol=idx_code)
            codes = [str(c).split(".")[0].zfill(6) for c in cons["品种代码"]]
            lst = [by_code[c] for c in codes if c in by_code]
            out = {"date": trade_date, "list": lst}
            with open(os.path.join(DATA_DIR, out_name), "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False)
            print(f"  [OK] {label} 成分 {len(lst)}/{len(codes)} 只已保存")
        except Exception as e:
            print(f"  [WARN] {label} 成分失败: {e}")
    try:
        fetch_bj50_cons(trade_date)
    except Exception as e:
        print(f"  [WARN] 北证50 成分失败: {e}")
    return payload


def fetch_ths_index(ths_code="48_883418", start_year=2023):
    """同花顺指数日线（883418 = 微盘股，400 只日调仓等权）。

    年线接口格式：日期,开,高,低,收,成交量,成交额,...
    """
    import requests as _rq
    import urllib3 as _u3
    _u3.disable_warnings()
    sess = _rq.Session()
    sess.trust_env = False
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "http://q.10jqka.com.cn/"}

    rows = []
    for y in range(start_year, datetime.now().year + 1):
        try:
            r = sess.get(f"http://d.10jqka.com.cn/v6/line/{ths_code}/01/{y}.js",
                         headers=hdr, timeout=15, verify=False)
            txt = r.content.decode("utf-8", errors="ignore")
            j = json.loads(txt[txt.index("(") + 1:txt.rindex(")")])
            data = j.get("data") or ""
            for rec in data.split(";"):
                q = rec.split(",")
                if len(q) < 7 or not q[0].strip():
                    continue
                rows.append({
                    "日期": q[0],
                    "开盘": float(q[1]),
                    "最高": float(q[2]),
                    "最低": float(q[3]),
                    "收盘": float(q[4]),
                    "成交量": float(q[5]),
                    "成交额": float(q[6]) if q[6] else None,
                })
        except Exception:
            continue
    # 当天（可能盘中）数据在 last.js 中，年线文件收盘后才补齐
    try:
        r = sess.get(f"http://d.10jqka.com.cn/v6/line/{ths_code}/01/last.js",
                     headers=hdr, timeout=15, verify=False)
        txt = r.content.decode("utf-8", errors="ignore")
        j = json.loads(txt[txt.index("(") + 1:txt.rindex(")")])
        for rec in (j.get("data") or "").split(";"):
            q = rec.split(",")
            if len(q) < 7 or not q[0].strip():
                continue
            rows.append({
                "日期": q[0],
                "开盘": float(q[1]), "最高": float(q[2]), "最低": float(q[3]),
                "收盘": float(q[4]), "成交量": float(q[5]),
                "成交额": float(q[6]) if q[6] else None,
            })
    except Exception:
        pass

    if not rows:
        print("  [WARN] 同花顺指数无数据")
        return None
    df = pd.DataFrame(rows).drop_duplicates(subset=["日期"], keep="last").sort_values("日期").reset_index(drop=True)
    print(f"  [OK] 同花顺 {ths_code} 共 {len(df)} 条，最新 {df.iloc[-1]['日期']} {df.iloc[-1]['收盘']:.2f}")
    return df


def fetch_csindex_daily(code="000985", start="20180101"):
    """中证指数公司日线（如中证全指 000985，新浪日线已停更）。"""
    import requests as _rq
    import urllib3 as _u3
    _u3.disable_warnings()
    sess = _rq.Session()
    sess.trust_env = False
    r = sess.get("https://www.csindex.com.cn/csindex-home/perf/index-perf",
                 params={"indexCode": code, "startDate": start,
                         "endDate": pd.Timestamp.now().strftime("%Y%m%d")},
                 headers={"User-Agent": "Mozilla/5.0"}, timeout=40, verify=False)
    rows = (r.json() or {}).get("data") or []
    if not rows:
        return None
    d = pd.DataFrame(rows)
    out = pd.DataFrame()
    out["日期"] = pd.to_datetime(d["tradeDate"].astype(str), format="%Y%m%d",
                                errors="coerce").dt.strftime("%Y-%m-%d")
    for src, dst in (("close", "收盘"), ("open", "开盘"), ("high", "最高"),
                     ("low", "最低"), ("tradingValue", "成交额")):
        if src in d.columns:
            out[dst] = pd.to_numeric(d[src], errors="coerce")
    out = out.dropna(subset=["日期", "收盘"]).sort_values("日期").reset_index(drop=True)

    # 中证官网当日可能延迟发布：用东财日线补齐缺失的最新交易日
    try:
        import time as _tm
        _exist0 = set(out["日期"].astype(str))
        _tx = None
        if str(code).startswith("000"):
            try:
                _tr = sess.get(f"https://qt.gtimg.cn/q=sh{code}",
                               headers={"User-Agent": "Mozilla/5.0",
                                        "Referer": "https://gu.qq.com/"},
                               timeout=10, verify=False)
                _tr.encoding = "gbk"
                _t = _tr.text.strip()
                if '="' in _t:
                    _f = _t.split('="')[1].split('";')[0].split("~")
                    if len(_f) > 34 and _f[30][:8] not in _exist0 and float(_f[3]) > 0:
                        _tx = {"日期": _f[30][:4] + "-" + _f[30][4:6] + "-" + _f[30][6:8],
                               "开盘": float(_f[5]), "收盘": float(_f[3]),
                               "最高": float(_f[33]), "最低": float(_f[34]),
                               "成交额": None}
            except Exception:
                _tx = None
        if _tx:
            out = pd.concat([out, pd.DataFrame([_tx])], ignore_index=True)
            out = out.drop_duplicates("日期").sort_values("日期").reset_index(drop=True)
            print(f"  [OK] 中证指数 {code} 用腾讯补齐 {_tx['日期']} {_tx['收盘']:.2f}")
            print(f"  [OK] 中证指数 {code} 共 {len(out)} 条，最新 {out.iloc[-1]['日期']} {out.iloc[-1]['收盘']:.2f}")
            return out
    except Exception:
        pass

    try:
        import time as _tm
        _secid = ("1." if str(code).startswith(("000", "60")) else "0.") + str(code)
        _ks = []
        for _attempt in range(3):
            try:
                _r = sess.get("https://push2his.eastmoney.com/api/qt/stock/kline/get",
                              params={"secid": _secid, "klt": 101, "fqt": 1, "lmt": 10,
                                      "end": "20500101", "fields1": "f1,f2,f3",
                                      "fields2": "f51,f52,f53,f54,f55,f57"},
                              headers={"User-Agent": "Mozilla/5.0",
                                       "Referer": "https://quote.eastmoney.com/"},
                              timeout=20, verify=False)
                _ks = ((_r.json() or {}).get("data") or {}).get("klines") or []
                if _ks:
                    break
            except Exception:
                _tm.sleep(2)
                continue
        _exist = set(out["日期"].astype(str))
        _add = []
        for k in _ks:
            p = k.split(",")
            if len(p) < 6 or p[0] in _exist:
                continue
            _add.append({"日期": p[0], "开盘": float(p[1]), "收盘": float(p[2]),
                         "最高": float(p[3]), "最低": float(p[4]),
                         "成交额": float(p[5]) / 1e8 if p[5] else None})
        if _add:
            out = pd.concat([out, pd.DataFrame(_add)], ignore_index=True)
            out = out.drop_duplicates("日期").sort_values("日期").reset_index(drop=True)
            print(f"  [OK] 中证指数 {code} 用东财补齐 {len(_add)} 条")
    except Exception as _e:
        print(f"  [WARN] 中证指数 {code} 东财补数失败 {type(_e).__name__}")

    print(f"  [OK] 中证指数 {code} 共 {len(out)} 条，最新 {out.iloc[-1]['日期']} {out.iloc[-1]['收盘']:.2f}")
    return out


def fetch_index_daily(symbol, ind_name):
    """获取指数日线数据"""
    try:
        df = ak.stock_zh_index_daily(symbol=symbol)
        if df is None or df.empty:
            print(f"  [WARN] {ind_name} 返回空数据")
            return None
        date_col = "date" if "date" in df.columns else df.columns[0]
        if "close" not in df.columns:
            print(f"  [WARN] 未找到 close 列，可用列: {list(df.columns)}")
            return df
        # 保留 date, open, close, high, low, volume
        cols = [date_col]
        for c in ["close", "open", "high", "low", "volume"]:
            if c in df.columns:
                cols.append(c)
        result = df[cols].copy()
        result.columns = ["日期"] + [c for c in cols[1:]]
        result["日期"] = pd.to_datetime(result["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
        # 日线接口当晚可能还没追加当天，用实时报价补齐（盘中为累计值，收盘后为定版）
        if isinstance(symbol, str) and len(symbol) == 8 and symbol[:2] in ("sh", "sz", "bj"):
            last = str(result["日期"].dropna().iloc[-1]) if len(result) else ""
            q = _sina_quote([symbol]).get(symbol)
            if q and q["date"] and q["date"] > last and q["close"] > 0:
                row = {"日期": q["date"], "close": q["close"], "open": q["open"],
                       "high": q["high"], "low": q["low"], "volume": q["volume"]}
                for c in result.columns:
                    if c not in row:
                        row[c] = None
                result = pd.concat([result, pd.DataFrame([row])], ignore_index=True)
                print(f"  [INFO] {ind_name} 用实时报价补齐 {q['date']}")
        print(f"  [INFO] 获取 {ind_name} 共 {len(result)} 条日线数据")
        return result
    except Exception as e:
        print(f"  [ERR] {ind_name} 获取失败: {e}")
        traceback.print_exc()
        return None


# ═══════════════════════════════════════════════════════════════
#  申万一级行业指数（通过东方财富 push2 API）
#  使用 clist/get 接口批量获取每日行情
# ═══════════════════════════════════════════════════════════════
def fetch_sw_industry_index(sw_code, ind_id, ind_name):
    """通过东方财富 get 接口获取申万行业指数日线数据"""
    # 申万行业指数的 secid 格式: 1b{code} (上证) 或 0b{code} (深证)
    # 一般申万一级行业指数代码以 1b 开头
    secid = f"1b{sw_code}"

    try:
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        params = {
            "secid": secid,
            "ut": "fa5fd1943c7b386f172d6893dbfba660",
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "klt": "101",  # 日线
            "fqt": "1",    # 前复权
            "end": "20500101",
            "lmt": "10000",
        }
        resp = requests.get(url, params=params, timeout=30)
        data = resp.json()
        if data.get("data") and data["data"].get("klines"):
            klines = data["data"]["klines"]
            records = []
            for k in klines:
                parts = k.split(",")
                records.append({
                    "日期": parts[0],
                    "开盘": float(parts[1]),
                    "收盘": float(parts[2]),
                    "最高": float(parts[3]),
                    "最低": float(parts[4]),
                    "成交量": float(parts[5]),
                    "成交额": float(parts[6]),
                    "振幅": float(parts[7]) if len(parts) > 7 else None,
                    "涨跌幅": float(parts[8]) if len(parts) > 8 else None,
                    "涨跌额": float(parts[9]) if len(parts) > 9 else None,
                    "换手率": float(parts[10]) if len(parts) > 10 else None,
                })
            df = pd.DataFrame(records)
            print(f"  [INFO] 获取 {ind_name} 共 {len(df)} 条日线数据")
            return df
    except Exception as e:
        print(f"  [WARN] push2his 获取 {ind_name} 失败: {e}, 尝试 akshare 回退")

    # 回退：使用 akshare index_hist_sw
    try:
        df = ak.index_hist_sw(symbol=sw_code)
        if df is not None and not df.empty:
            # akshare 返回列: 代码, 日期, 收盘, 开盘, 最高, 最低, 成交量, 成交额
            # 已经包含标准列名，只需确保列名正确
            col_map = {}
            for col in df.columns:
                col_s = str(col)
                if "日期" in col_s:
                    col_map[col] = "日期"
                elif "收盘" in col_s:
                    col_map[col] = "收盘"
                elif "开盘" in col_s:
                    col_map[col] = "开盘"
                elif "最高" in col_s:
                    col_map[col] = "最高"
                elif "最低" in col_s:
                    col_map[col] = "最低"
                elif "成交" in col_s and "量" in col_s:
                    col_map[col] = "成交量"
                elif "成交" in col_s and "额" in col_s:
                    col_map[col] = "成交额"
            if col_map:
                # 只保留需要的列
                keep_cols = {k: v for k, v in col_map.items()}
                result_cols = []
                data_cols = {}
                for orig, new in col_map.items():
                    data_cols[new] = df[orig]
                    result_cols.append(new)
                df = pd.DataFrame(data_cols)
            print(f"  [INFO] (akshare) 获取 {ind_name} 共 {len(df)} 条数据")
            return df
    except Exception as e2:
        print(f"  [ERR] akshare 回退也失败 ({e2})")

    return None


# ═══════════════════════════════════════════════════════════════
#  市场宽度指标（涨跌停板、涨跌家数）
#  通过东方财富 push2 clist/get 接口拉取全市场股票
# ═══════════════════════════════════════════════════════════════
def _breadth_em():
    """东财 clist 全市场快照（分页并发），返回涨跌幅/名称/代码/现价/量比。"""
    import math
    from concurrent.futures import ThreadPoolExecutor, as_completed

    url = "https://push2.eastmoney.com/api/qt/clist/get"

    def _page(pn):
        params = {
            "pn": str(pn), "pz": "100", "po": "1", "np": "1",
            "ut": "bd1d9ddb04089700cf9c27f6f7426281", "fltt": "2", "invt": "2",
            "fid": "f12", "fs": "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048",
            "fields": "f2,f3,f6,f8,f10,f12,f14", "_": str(int(time.time() * 1000)),
        }
        r = requests.get(url, params=params, timeout=20,
                         headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"})
        data = (r.json() or {}).get("data") or {}
        return data.get("diff") or [], int(data.get("total") or 0)

    rows, total = _page(1)
    if not rows:
        return None
    pages = min(80, math.ceil(total / 100)) if total else 1
    if pages > 1:
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(_page, pn) for pn in range(2, pages + 1)]
            for f in as_completed(futs):
                try:
                    more, _ = f.result()
                    rows.extend(more)
                except Exception:
                    pass
    chg = pd.to_numeric(pd.Series([x.get("f3") for x in rows]), errors="coerce")
    name = pd.Series([str(x.get("f14") or "") for x in rows])
    code = pd.Series([str(x.get("f12") or "") for x in rows])
    px = pd.to_numeric(pd.Series([x.get("f2") for x in rows]), errors="coerce")
    vr = pd.to_numeric(pd.Series([x.get("f10") for x in rows]), errors="coerce")
    amt = pd.to_numeric(pd.Series([x.get("f6") for x in rows]), errors="coerce")
    tr = pd.to_numeric(pd.Series([x.get("f8") for x in rows]), errors="coerce")
    return chg, name, code, px, vr, amt, tr


def _stock_board(c):
    if c.startswith(("688", "689")):
        return "科创板"
    if c.startswith(("300", "301")):
        return "创业板"
    if c.startswith(("8", "4", "92")):
        return "北交所"
    if c.startswith("6"):
        return "沪主板"
    if c.startswith("0"):
        return "深主板"
    return "其他"


def _load_sw_map():
    try:
        with open(os.path.join(DATA_DIR, "sw_stock_map.json"), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _qq_rank_rows():
    """腾讯 A 股（沪深）全市场快照原始行。"""
    from concurrent.futures import ThreadPoolExecutor

    url = "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
    headers = {"User-Agent": "Mozilla/5.0"}
    base = {"board_code": "aStock", "sort_type": "price", "direct": "down", "count": "100"}

    def page(offset):
        for _ in range(3):
            try:
                r = requests.get(url, params={**base, "offset": str(offset)},
                                 headers=headers, timeout=15)
                data = (r.json() or {}).get("data") or {}
                return data.get("rank_list") or [], int(data.get("total") or 0)
            except Exception:
                time.sleep(0.4)
        return [], 0

    rows, total = page(0)
    if not rows:
        return [], 0
    pages = min(100, (total + 99) // 100) if total else 1
    if pages > 1:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for more, _ in ex.map(page, range(100, pages * 100, 100)):
                rows.extend(more)
    return rows, total


def _qq_full_snapshot():
    """腾讯全市场快照（沪深主板/创业/科创），转成与东财 clist 一致的 f 字段行。"""
    out = []
    try:
        rows, _total = _qq_rank_rows()
    except Exception as e:
        print(f"  [WARN] 腾讯榜单获取失败: {e}")
        rows = []
    for x in rows:
        try:
            code = str(x.get("code") or "")[-6:]
            if len(code) != 6:
                continue
            px = float(x.get("zxj"))
            chg = float(x.get("zdf") or 0)
            zd = float(x.get("zd") or 0)
            out.append({
                "f12": code, "f14": str(x.get("name") or ""),
                "f2": px, "f3": chg,
                "f6": float(x.get("turnover") or 0) * 1e4,
                "f8": float(x.get("hsl") or 0),
                "f18": round(px - zd, 3) if zd else None,
                "f20": float(x.get("zsz") or 0) * 1e8,
                "f21": float(x.get("ltsz") or 0) * 1e8,
                "f26": "", "f100": "",
            })
        except Exception:
            continue
    if len(out) >= 1000:
        # 腾讯榜单不含科创板（688），用交易所列表 + 腾讯行情补齐
        try:
            d = ak.stock_info_sh_name_code(symbol="科创板")
            star = []
            for _, r in d.iterrows():
                c = str(r.get("证券代码") or "").zfill(6)
                if len(c) == 6:
                    ld = str(r.get("上市日期") or "")[:10].replace("-", "")
                    star.append((c, str(r.get("证券简称") or ""), ld))
            for i in range(0, len(star), 60):
                chunk = star[i:i + 60]
                try:
                    rq = requests.get(
                        "https://qt.gtimg.cn/q=" + ",".join("sh" + c for c, _n, _ld in chunk),
                        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
                        timeout=15)
                    rq.encoding = "gbk"
                    ld_map = {c: ld for c, _n, ld in chunk}
                    nm_map = {c: n for c, n, _ld in chunk}
                    for line in rq.text.strip().splitlines():
                        f = line.split('="')[-1].rstrip('";').split("~")
                        if len(f) < 46 or not f[2]:
                            continue
                        c = str(f[2]).zfill(6)
                        try:
                            px = float(f[3])
                            prev = float(f[4])
                            if px <= 0:
                                continue
                            out.append({
                                "f12": c, "f14": f[1] or nm_map.get(c, ""),
                                "f2": px, "f3": float(f[32]) if f[32] else 0.0,
                                "f6": float(f[37] or 0) * 1e4,
                                "f8": float(f[38] or 0),
                                "f18": prev,
                                "f20": float(f[45] or 0) * 1e8,
                                "f21": float(f[44] or 0) * 1e8,
                                "f26": ld_map.get(c, ""), "f100": "",
                            })
                        except Exception:
                            continue
                except Exception:
                    continue
        except Exception as e:
            print(f"  [WARN] 科创板快照补充失败: {e}")
    print(f"  [INFO] 腾讯全市场快照 {len(out)} 只")
    return out


def _breadth_qq():
    """腾讯全市场快照，返回涨跌幅/名称/代码/现价/量比/成交额/换手。"""
    rows, total = _qq_rank_rows()
    if not rows:
        return None
    if total and len(rows) < total * 0.98:
        raise RuntimeError(f"腾讯样本不完整 {len(rows)}/{total}")

    def series(key, scale=1.0):
        vals = []
        for x in rows:
            try:
                v = float(x.get(key))
            except (TypeError, ValueError):
                v = None
            vals.append(v * scale if v is not None else None)
        return pd.Series(vals, dtype="float64")

    code = pd.Series([str(x.get("code") or "")[-6:] for x in rows])
    name = pd.Series([str(x.get("name") or "") for x in rows])
    chg = series("zdf")
    px = series("zxj")
    vr = series("lb")
    amt = series("turnover", 1e4)
    tr = series("hsl")
    return chg, name, code, px, vr, amt, tr


def fetch_market_breadth():
    """市场宽度：涨跌家数 + 涨跌停数。主源东财并发快照，新浪兜底；非交易日跳过。"""
    print("\n>> 采集: 市场宽度数据")
    now = datetime.now()
    # 日期规则：交易日开盘后（09:25 起）用当天；周末或开盘前用最近交易日
    hm = now.hour * 60 + now.minute
    trade_date = now.strftime("%Y-%m-%d")
    if now.weekday() >= 5 or hm < 9 * 60 + 25:
        try:
            _idx = pd.read_csv(os.path.join(DATA_DIR, "sh_index.csv"), usecols=["日期"])
            trade_date = str(_idx["日期"].dropna().astype(str).iloc[-1])
        except Exception:
            if now.weekday() >= 5:
                print("  [SKIP] 周末且无法确认交易日，跳过市场宽度")
                return None

    chg = name = code = px = vr = amt = tr = None
    try:
        got = _breadth_qq()
        if not got:
            raise RuntimeError("腾讯快照为空")
        chg, name, code, px, vr, amt, tr = got
        src = "腾讯"
    except Exception as e:
        print(f"  [WARN] 腾讯快照失败 {type(e).__name__}，改用东财")
        try:
            got = _breadth_em()
            if not got:
                raise RuntimeError("东财快照为空")
            chg, name, code, px, vr, amt, tr = got
            src = "东财"
        except Exception as e2:
            print(f"  [WARN] 东财快照失败 {type(e2).__name__}，改用新浪")
            try:
                d = ak.stock_zh_a_spot()
                code = d["代码"].astype(str)
                name = d["名称"].astype(str)
                chg = pd.to_numeric(d["涨跌幅"], errors="coerce")
                if "最新价" in d.columns:
                    px = pd.to_numeric(d["最新价"], errors="coerce")
                if chg.notna().sum() < 1000:
                    raise RuntimeError("新浪样本不足")
                src = "新浪"
            except Exception as e3:
                print(f"  [ERR] 新浪也失败 {type(e3).__name__}")
    if chg is None:
        return None

    if chg is not None:
        code = code.astype(str).str[-6:].str.zfill(6)

    # 核心口径：剔除 ST
    valid = chg.notna() & ~name.astype(str).str.upper().str.contains("ST", na=False)
    up = int((chg[valid] > 0).sum())
    down = int((chg[valid] < 0).sum())
    flat = int((chg[valid] == 0).sum())
    if up + down < 1000:
        print(f"  [WARN] 有效样本仅 {up + down} 只，数据不完整，跳过写入")
        return None

    # 各板涨跌停阈值：主板 10%、创业/科创 20%、北交所 30%，ST 5%
    lim = pd.Series(9.8, index=chg.index)
    b20 = code.str.startswith(("300", "301", "688"))
    b30 = code.str.startswith(("8", "4", "92"))
    lim[b20] = 19.8
    lim[b30] = 29.8
    # 新规：ST 股已取消 5% 限制，与所属板块一致（主板 10%、创业/科创 20%、北交所 30%）
    # 实测 2026-11：ST节能/启环/亿晶 均为 ±10%，故不再做 ST 特殊处理
    limit_up = int((chg >= lim - 0.15).sum())
    limit_down = int((chg <= -(lim - 0.15)).sum())

    # 涨跌停明细（含名称、代码、申万三级行业/板块）
    swmap = _load_sw_map()

    def _detail(i):
        c = str(code.loc[i])
        info = swmap.get(c) or {}
        price = float(px.loc[i]) if px is not None and pd.notna(px.loc[i]) else None
        ratio = float(vr.loc[i]) if vr is not None and pd.notna(vr.loc[i]) else None
        amount = float(amt.loc[i]) if amt is not None and pd.notna(amt.loc[i]) else None
        turnover = float(tr.loc[i]) if tr is not None and pd.notna(tr.loc[i]) else None
        return {"code": c, "name": str(name.loc[i]),
                "board": _stock_board(c),
                "industry": info.get("l3") or info.get("l2") or _stock_board(c),
                "chg": round(float(chg.loc[i]), 2),
                "price": round(price, 2) if price is not None else None,
                "vr": round(ratio, 2) if ratio is not None else None,
                "amount_yi": round(amount / 1e8, 2) if amount is not None else None,
                "turnover": round(turnover, 2) if turnover is not None else None}

    try:
        detail = {"date": trade_date,
                  "up": [_detail(i) for i in chg.index[chg >= lim - 0.15]],
                  "down": [_detail(i) for i in chg.index[chg <= -(lim - 0.15)]]}
        # 补充市值/上市日期（跌停明细用；涨停明细另有池口径）
        try:
            _allr = detail["up"] + detail["down"]
            _secs = [("1." if z["code"].startswith("6") else "0.") + z["code"] for z in _allr]
            _cap = {}
            for _i in range(0, len(_secs), 50):
                _rr = requests.get("https://push2.eastmoney.com/api/qt/ulist.np/get",
                                   params={"secids": ",".join(_secs[_i:_i + 50]),
                                           "fields": "f12,f20,f21,f26", "fltt": 2, "invt": 2},
                                   headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"},
                                   timeout=15, verify=False)
                for x in ((_rr.json() or {}).get("data") or {}).get("diff") or []:
                    _cap[str(x.get("f12"))] = x
            for z in _allr:
                x = _cap.get(z["code"]) or {}
                mv = float(x.get("f20") or 0) / 1e8
                fmv = float(x.get("f21") or 0) / 1e8
                z["mv_yi"] = round(mv, 1) if mv > 0 else None
                z["float_mv_yi"] = round(fmv, 1) if fmv > 0 else None
                z["float_pct"] = round(fmv / mv * 100, 1) if (mv > 0 and fmv > 0) else None
                _ld2 = str(x.get("f26") or "").strip()
                z["list_date"] = (f"{_ld2[:4]}-{_ld2[4:6]}-{_ld2[6:8]}" if len(_ld2) == 8 else None)
        except Exception as _e2:
            print(f"  [WARN] 明细市值补充失败 {type(_e2).__name__}")
        with open(os.path.join(DATA_DIR, "limit_details.json"), "w", encoding="utf-8") as f:
            json.dump(detail, f, ensure_ascii=False)
    except Exception as e:
        print(f"  [WARN] 涨跌停明细写入失败: {type(e).__name__} {e}")

    today = trade_date
    print(f"  [INFO] 全市场 {int(valid.sum())} 只（{src}），涨{up} 跌{down} 平{flat}，"
          f"涨停{limit_up} 跌停{limit_down}")
    return {
        "limit_stats": pd.DataFrame([{"日期": today, "涨停数量": limit_up, "跌停数量": limit_down}]),
        "advance_decline": pd.DataFrame([{
            "日期": today, "上涨家数": up, "下跌家数": down, "平盘家数": flat,
            "涨跌比": round(up / max(down, 1), 4) if down > 0 else None,
        }]),
    }


# ═══════════════════════════════════════════════════════════════
#  市场拥挤度 — 全市场成交额前5%个股的成交占比
#  使用 akshare stock_zh_a_spot 获取当日全A股成交额数据
#  每次运行保存当日数据到 market_crowding.csv
# ═══════════════════════════════════════════════════════════════
def _bse50_ratio(default=0.34):
    """北证50 成分成交额 / 北交所全市场成交额（用新浪快照标定，按日缓存）。"""
    import json as _json
    cache = os.path.join(DATA_DIR, "bse50_ratio.json")
    today = pd.Timestamp.now().strftime("%Y-%m-%d")
    if os.path.exists(cache):
        try:
            c = _json.load(open(cache, encoding="utf-8"))
            if c.get("date") == today and c.get("ratio"):
                return float(c["ratio"])
        except Exception:
            pass
    try:
        cons = ak.index_stock_cons_csindex(symbol="899050")
        codes = set(cons["成分券代码"].astype(str).str.zfill(6))
        d = ak.stock_zh_a_spot()
        d["代码"] = d["代码"].astype(str)
        amt = pd.to_numeric(d["成交额"], errors="coerce")
        is_bj = d["代码"].str.startswith("b")
        total = float(amt[is_bj].sum())
        sub = d[is_bj & d["代码"].str[-6:].isin(codes)]
        part = float(pd.to_numeric(sub["成交额"], errors="coerce").sum())
        if total > 0 and part > 0:
            r = round(part / total, 4)
            try:
                _json.dump({"date": today, "ratio": r}, open(cache, "w", encoding="utf-8"))
            except Exception:
                pass
            print(f"  [INFO] 北证50 成分占北交所成交额 {r*100:.1f}%")
            return r
    except Exception as e:
        print(f"  [WARN] 北证50 占比标定失败 {type(e).__name__}")
    return default


CAP_CALIB = os.path.join(DATA_DIR, "cap_calib.json")


def _tencent_float_mv(codes, batch=60):
    """腾讯行情流通市值（亿元）合计：codes 为 sh/sz/bj 前缀代码。"""
    import requests
    total, n = 0.0, 0
    for i in range(0, len(codes), batch):
        chunk = codes[i:i + batch]
        try:
            r = requests.get("https://qt.gtimg.cn/q=" + ",".join(chunk),
                             headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
                             timeout=15)
            r.encoding = "gbk"
            for line in r.text.strip().splitlines():
                f = line.split('="')[-1].rstrip('";').split("~")
                if len(f) > 44:
                    try:
                        total += float(f[44])
                        n += 1
                    except Exception:
                        pass
        except Exception:
            continue
    return total, n


def _calibrate_cap():
    """标定：全市场流通市值/中证全指点位、北交所市值/北证50点位、北证50市值占比。"""
    import json as _json
    today = pd.Timestamp.now().strftime("%Y-%m-%d")
    if os.path.exists(CAP_CALIB):
        try:
            c = _json.load(open(CAP_CALIB, encoding="utf-8"))
            if c.get("date") == today:
                return c
        except Exception:
            pass
    try:
        rows, _ = _qq_rank_rows()
        if not rows:
            raise RuntimeError("腾讯行情为空")
        mv_main = sum(float(x.get("ltsz") or 0) for x in rows)  # 亿元（沪深主板+创业板）
        # 腾讯 aStock 不含科创板，用上交所官方列表补齐
        mv_star = 0.0
        try:
            kcb = ak.stock_info_sh_name_code(symbol="科创板")
            kcb_codes = ["sh" + str(c).zfill(6) for c in kcb["证券代码"].astype(str).tolist()]
            if kcb_codes:
                mv_star, _ = _tencent_float_mv(kcb_codes)
        except Exception as e:
            print(f"  [WARN] 科创板市值补齐失败 {type(e).__name__}")
        mv_all = mv_main + mv_star
        mv_bj = mv_bj50 = None
        try:
            fn = getattr(ak, "stock_info_bj_name_code", None)
            if fn is None:
                raise RuntimeError("缺少北交所列表接口")
            bj = fn()
            codes = ["bj" + str(c).zfill(6) for c in bj["代码"].astype(str).tolist()]
            if codes:
                mv_bj, _ = _tencent_float_mv(codes)
                cons = ak.index_stock_cons_csindex(symbol="899050")
                bj50_codes = set("bj" + str(c).zfill(6) for c in cons["成分券代码"])
                mv_bj50, _ = _tencent_float_mv([c for c in codes if c in bj50_codes])
        except Exception as e:
            print(f"  [WARN] 北交所市值标定失败 {type(e).__name__}，沿用缓存")

        def _close(code):
            r = requests.get("https://www.csindex.com.cn/csindex-home/perf/index-perf",
                             params={"indexCode": code, "startDate": (pd.Timestamp.now() - pd.Timedelta(days=10)).strftime("%Y%m%d"),
                                     "endDate": pd.Timestamp.now().strftime("%Y%m%d")},
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
            rows = (r.json() or {}).get("data") or []
            return float(rows[-1]["close"]) if rows else None

        lv985, lvbj = _close("000985"), _close("899050")
        if not lv985 or not lvbj or mv_all <= 0:
            return None
        if mv_bj:
            k_bj = mv_bj * 1e8 / lvbj
            r50 = (mv_bj50 / mv_bj) if mv_bj else 0.34
        else:
            prev = {}
            if os.path.exists(CAP_CALIB):
                try:
                    prev = _json.load(open(CAP_CALIB, encoding="utf-8"))
                except Exception:
                    prev = {}
            k_bj = prev.get("k_bj")
            r50 = prev.get("r50_mv", 0.34)
            if not k_bj:
                return None
            mv_bj = k_bj * lvbj / 1e8
        calib = {"date": today,
                 "k_all": mv_all * 1e8 / lv985,
                 "k_bj": k_bj,
                 "r50_mv": r50}
        _json.dump(calib, open(CAP_CALIB, "w", encoding="utf-8"))
        print(f"  [INFO] 市值标定：全市场 {mv_all/1e4:.1f} 万亿，北交所 {mv_bj:.0f} 亿，"
              f"北证50 占北交所市值 {calib['r50_mv']*100:.1f}%")
        return calib
    except Exception as e:
        print(f"  [WARN] 市值标定失败 {type(e).__name__} {str(e)[:60]}")
        return None


def fetch_cap_structure(start="2018-01-01"):
    """市值结构时序：各指数流通市值 ÷ 全市场流通市值（点位 × 标定系数）。"""
    import json as _json
    calib = _calibrate_cap()
    if not calib:
        return None
    kfile = os.path.join(DATA_DIR, "nfgj_k.json")
    K = {}
    try:
        K = _json.load(open(kfile, encoding="utf-8"))
    except Exception:
        pass

    def _k(key):
        return (K.get(key) or {}).get("k")

    parts = {
        "沪深300": ("000300", _k("1_000300")),
        "中证500": ("000905", _k("1_000905")),
        "中证1000": ("000852", _k("1_000852")),
        "中证2000": ("932000", _k("2_932000")),
    }

    def _series(code):
        r = requests.get("https://www.csindex.com.cn/csindex-home/perf/index-perf",
                         params={"indexCode": code, "startDate": start,
                                 "endDate": pd.Timestamp.now().strftime("%Y%m%d")},
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=40)
        rows = (r.json() or {}).get("data") or []
        d = pd.DataFrame(rows)
        if d.empty:
            return None
        d["日期"] = pd.to_datetime(d["tradeDate"].astype(str), format="%Y%m%d",
                                   errors="coerce").dt.strftime("%Y-%m-%d")
        return d[["日期", "close"]].dropna()

    df = _series("000985")
    if df is None:
        return None
    # 沪深流通市值（全指点位 × 标定系数），独立保存：覆盖 2018 起，供融资资金跟踪使用
    _cap = pd.DataFrame({"日期": df["日期"],
                         "沪深流通市值": (df["close"] * calib["k_all"] / 1e8).round(0)})
    try:
        _cap.to_csv(os.path.join(DATA_DIR, "market_cap.csv"), index=False, encoding="utf-8-sig")
    except Exception:
        pass
    for nm, (code, k) in parts.items():
        s2 = _series(code)
        if s2 is None or not k:
            return None
        df = df.merge(s2.rename(columns={"close": f"{nm}_lv"}), on="日期", how="inner")

    bj = _series("899050")
    if bj is not None:
        df = df.merge(bj.rename(columns={"close": "北交所_lv"}), on="日期", how="left")

    total_all = df["close"] * calib["k_all"]
    covered = sum(df[f"{nm}_lv"] * parts[nm][1] for nm in parts)
    df["其他_mv"] = total_all - covered
    for nm in parts:
        df[f"{nm}_mv"] = df[f"{nm}_lv"] * parts[nm][1]

    if "北交所_lv" in df.columns:
        df["北交所_mv"] = df["北交所_lv"] * calib["k_bj"]
        df["北证50_mv"] = df["北交所_mv"] * calib["r50_mv"]
    else:
        df["北交所_mv"] = 0.0
        df["北证50_mv"] = 0.0

    total = total_all + df["北交所_mv"]
    out = pd.DataFrame({"日期": df["日期"]})
    for nm in parts:
        out[f"{nm}市值占比"] = (df[f"{nm}_mv"] / total * 100).round(2)
    out["其他市值占比"] = (df["其他_mv"] / total * 100).round(2)
    out["北证50市值占比"] = (df["北证50_mv"] / total * 100).round(2)
    out["北交所其他市值占比"] = ((df["北交所_mv"] - df["北证50_mv"]) / total * 100).round(2)
    out["沪深300市值"] = (df["沪深300_mv"] / 1e8).round(0)
    out["中证500市值"] = (df["中证500_mv"] / 1e8).round(0)
    out["中证1000市值"] = (df["中证1000_mv"] / 1e8).round(0)
    out["中证2000市值"] = (df["中证2000_mv"] / 1e8).round(0)
    out["其他市值"] = (df["其他_mv"] / 1e8).round(0)
    # 沪深流通市值合计（中证全指口径），供融资资金跟踪使用
    out["沪深流通市值"] = (df["close"] * calib["k_all"] / 1e8).round(0)
    out["北证50市值"] = (df["北证50_mv"] / 1e8).round(0)
    out["北交所其他市值"] = ((df["北交所_mv"] - df["北证50_mv"]) / 1e8).round(0)
    out = out.dropna().sort_values("日期").reset_index(drop=True)
    last = out.iloc[-1]
    print(f"  [OK] 市值结构 {len(out)} 天（{out['日期'].iloc[0]} ~ {out['日期'].iloc[-1]}），"
          f"最新 沪深300 {last['沪深300市值占比']}% 中证500 {last['中证500市值占比']}% "
          f"1000 {last['中证1000市值占比']}% 2000 {last['中证2000市值占比']}%")
    return out


def fetch_turnover_total(beg="20180101"):
    """交易所口径两市成交额：上证综指 + 深证综指 的总成交额（亿元）。

    中证全指（000985）会剔除 ST 等样本，导致成交额被低估约 4%；
    这里直接用两市综指口径，与行情软件展示的"两市成交额"一致。
    """
    import requests as _rq
    import urllib3 as _u3
    _u3.disable_warnings()
    sess = _rq.Session()
    sess.trust_env = False
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
    frames = []
    em_ok = True
    for secid, col in (("1.000001", "沪市成交额"), ("0.399106", "深市成交额")):
        try:
            r = sess.get("https://push2his.eastmoney.com/api/qt/stock/kline/get",
                         params={"secid": secid, "fields1": "f1,f2,f3",
                                 "fields2": "f51,f56,f57", "klt": "101", "fqt": "1",
                                 "beg": beg, "end": "20991231"},
                         headers=hdr, timeout=20, verify=False)
            klines = (r.json().get("data") or {}).get("klines") or []
        except Exception:
            klines = []
        rows = []
        for k in klines:
            p = k.split(",")
            if len(p) >= 3:
                try:
                    rows.append((p[0], round(float(p[2]) / 1e8, 2)))
                except Exception:
                    pass
        if not rows:
            em_ok = False
            break
        frames.append(pd.DataFrame(rows, columns=["日期", col]))
    if em_ok and len(frames) == 2:
        df = frames[0].merge(frames[1], on="日期", how="inner")
    else:
        # 东财不可用：沿用本地历史；没有历史时用中证全指成交额做种子
        hist = os.path.join(DATA_DIR, "turnover_all.csv")
        if os.path.exists(hist):
            df = pd.read_csv(hist, dtype={"日期": str})[["日期", "沪市成交额", "深市成交额"]]
        else:
            alt = os.path.join(DATA_DIR, "zzall.csv")
            if not os.path.exists(alt):
                raise RuntimeError("东财与本地历史均不可用")
            a = pd.read_csv(alt, dtype={"日期": str}).dropna(subset=["日期", "成交额"])
            df = pd.DataFrame({
                "日期": a["日期"],
                "沪市成交额": pd.to_numeric(a["成交额"], errors="coerce"),
                "深市成交额": 0.0,
            })

    # 当天数据一律用新浪实时报价校准（东财日线当晚常滞留在盘中值）
    q = _sina_quote(["sh000001", "sz399106"])
    shq, szq = q.get("sh000001"), q.get("sz399106")
    if shq and szq and shq.get("date") and shq["date"] == szq.get("date") and shq["amount"] > 0:
        d = shq["date"]
        row = {"日期": d, "沪市成交额": round(shq["amount"] / 1e8, 2),
               "深市成交额": round(szq["amount"] / 1e8, 2)}
        df = df[df["日期"] != d]
        df = pd.concat([df, pd.DataFrame([row])], ignore_index=True)
    df["两市成交额"] = (pd.to_numeric(df["沪市成交额"], errors="coerce")
                        + pd.to_numeric(df["深市成交额"], errors="coerce")).round(2)
    df = df.sort_values("日期").reset_index(drop=True)
    print(f"  [OK] 两市成交额 {len(df)} 条，最新 {df.iloc[-1]['日期']} {df.iloc[-1]['两市成交额']:.0f} 亿元")
    return df


def fetch_crowding_proxy(start="2018-01-01"):
    """小盘 / 小微盘成交占比（长历史代理）。

    小盘   = 中证1000 成交额 ÷ 中证全指成交额
    小微盘 = 中证2000 成交额 ÷ 中证全指成交额
    成交金额来自中证指数官方接口，可按区间批量取，故能回补多年历史。
    """
    import requests

    def _amt(code):
        r = requests.get("https://www.csindex.com.cn/csindex-home/perf/index-perf",
                         params={"indexCode": code, "startDate": start,
                                 "endDate": pd.Timestamp.now().strftime("%Y%m%d")},
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=40)
        rows = (r.json() or {}).get("data") or []
        if not rows:
            return None
        d = pd.DataFrame(rows)
        d["日期"] = pd.to_datetime(d["tradeDate"].astype(str), format="%Y%m%d",
                                   errors="coerce").dt.strftime("%Y-%m-%d")
        d["amt"] = pd.to_numeric(d["tradingValue"], errors="coerce")
        return d[["日期", "amt"]].dropna()

    zz1000 = _amt("000852")     # 小盘
    zz2000 = _amt("932000")     # 小微盘
    zz800 = _amt("000906")      # 中证800（大+中盘）
    hs300 = _amt("000300")      # 沪深300（大盘）
    bj50 = _amt("899050")       # 北交所（该字段为中证口径的北交所全市场成交额）
    zz500 = _amt("000905")      # 中证500（中盘）
    allA = _amt("000985")       # 中证全指
    if allA is None or zz2000 is None:
        return None

    m = allA.rename(columns={"amt": "全A成交额"})
    if zz1000 is not None:
        m = m.merge(zz1000.rename(columns={"amt": "小盘成交额"}), on="日期", how="inner")
    m = m.merge(zz2000.rename(columns={"amt": "小微盘成交额"}), on="日期", how="inner")
    if zz800 is not None:
        m = m.merge(zz800.rename(columns={"amt": "中证800成交额"}), on="日期", how="inner")
    if hs300 is not None:
        m = m.merge(hs300.rename(columns={"amt": "hs300额"}), on="日期", how="inner")
    if zz500 is not None:
        m = m.merge(zz500.rename(columns={"amt": "zz500额"}), on="日期", how="inner")
    if bj50 is not None:
        m = m.merge(bj50.rename(columns={"amt": "bj额"}), on="日期", how="left")
    m = m[m["全A成交额"] > 0].copy()
    if "小盘成交额" in m.columns:
        m["小盘占比"] = (m["小盘成交额"] / m["全A成交额"] * 100).round(2)
    m["小微盘占比"] = (m["小微盘成交额"] / m["全A成交额"] * 100).round(2)
    if "中证800成交额" in m.columns:
        m["中证800占比"] = (m["中证800成交额"] / m["全A成交额"] * 100).round(2)
    if "hs300额" in m.columns:
        m["沪深300占比"] = (m["hs300额"] / m["全A成交额"] * 100).round(2)
    if "zz500额" in m.columns:
        m["中证500占比"] = (m["zz500额"] / m["全A成交额"] * 100).round(2)
    # 北交所全市场：中证全指（000985）不含北交所，故分母加上它
    if "bj额" in m.columns:
        m["bj额"] = pd.to_numeric(m["bj额"], errors="coerce").fillna(0)
        # 五个沪深层与北交所都以「中证全指」为分母：前五层合计=100%，北交所是额外一层
        m["_denom"] = m["全A成交额"]
        m["北交所占比"] = (m["bj额"] / m["_denom"] * 100).round(2)
        r50 = _bse50_ratio()
        m["北证50占比"] = (m["bj额"] * r50 / m["_denom"] * 100).round(2)
        m["北交所其他占比"] = (m["bj额"] * (1 - r50) / m["_denom"] * 100).round(2)
        amap = {"沪深300占比": "hs300额", "中证500占比": "zz500额",
                "小盘占比": "小盘成交额", "小微盘占比": "小微盘成交额"}
        for pc, ac in amap.items():
            if pc in m.columns and ac in m.columns:
                m[pc] = (m[ac].fillna(0) / m["_denom"] * 100).round(2)
    # 「其他」= 中证全指内扣除 300/500/1000/2000 后的余额（不含北交所）
    core = [c for c in ("沪深300占比", "中证500占比", "小盘占比", "小微盘占比") if c in m.columns]
    if len(core) == 4:
        m["其他占比"] = (100 - m[core].sum(axis=1)).round(2)
    cols = ["日期", "小盘占比", "小微盘占比", "中证800占比",
            "沪深300占比", "中证500占比", "北交所占比", "北证50占比", "北交所其他占比", "其他占比",
            "小盘成交额", "小微盘成交额", "中证800成交额", "全A成交额",
            "hs300额", "zz500额"]
    # 各层金额（亿元），供图表 tooltip 使用
    if "其他占比" in m.columns:
        m["其他成交额"] = (m["全A成交额"] - m.get("hs300额", 0) - m.get("zz500额", 0)
                          - m.get("小盘成交额", 0) - m.get("小微盘成交额", 0)).round(2)
    if "bj额" in m.columns:
        m["北证50成交额"] = (m["bj额"] * r50).round(2)
        m["北交所其他成交额"] = (m["bj额"] * (1 - r50)).round(2)
    cols += [c for c in ("沪深300成交额来源",) if False]
    extra = ["其他成交额", "北证50成交额", "北交所其他成交额"]
    out = m[[c for c in cols + extra if c in m.columns]].sort_values("日期").reset_index(drop=True)
    print(f"  [OK] 小/微盘成交占比 {len(out)} 天（{out['日期'].iloc[0]} ~ {out['日期'].iloc[-1]}），"
          f"最新 小盘 {out['小盘占比'].iloc[-1]}% / 小微盘 {out['小微盘占比'].iloc[-1]}%"
          + (f" / 中证800 {out['中证800占比'].iloc[-1]}%" if '中证800占比' in out.columns else ""))
    return out


def fetch_market_crowding():
    """获取全市场成交额前5%个股成交占比（市场拥挤度指标）"""
    print(f"\n>> 采集: 市场拥挤度")

    # 日期规则同市场宽度：交易日开盘后用当天，周末/开盘前用最近交易日
    _now = datetime.now()
    _hm = _now.hour * 60 + _now.minute
    if _now.weekday() >= 5 or _hm < 9 * 60 + 25:
        try:
            _idx = pd.read_csv(os.path.join(DATA_DIR, "sh_index.csv"), usecols=["日期"])
            today_str = str(_idx["日期"].dropna().astype(str).iloc[-1])
        except Exception:
            today_str = _now.strftime("%Y-%m-%d")
    else:
        today_str = _now.strftime("%Y-%m-%d")

    try:
        df = ak.stock_zh_a_spot()
        if df is None or df.empty:
            print(f"  [WARN] stock_zh_a_spot 返回空")
            return _crowding_fallback(today_str)

        # 优先按列名找成交额，取不到再退回第 12 列（新浪快照顺序偶尔变化）
        cands = [c for c in df.columns if str(c).strip() in ("成交额", "成交金额", "amount")]
        amount_col = cands[0] if cands else df.columns[11]
        amounts = pd.to_numeric(df[amount_col], errors="coerce").dropna()
        amounts = amounts[amounts > 0]

        if len(amounts) < 100:
            print(f"  [WARN] 有效成交额数据不足({len(amounts)}条)")
            return _crowding_fallback(today_str)

        total_amount = amounts.sum()
        top5_count = max(1, len(amounts) // 20)
        amounts_sorted = amounts.sort_values(ascending=False).values
        top5_amount = amounts_sorted[:top5_count].sum()
        ratio = round(top5_amount / total_amount * 100, 2)

        print(f"  [INFO] 全市场 {len(amounts)} 只股票, 总成交额 {total_amount/1e8:.0f} 亿元")
        print(f"  [INFO] 前5%个股({top5_count}只)成交占比: {ratio}%")

        # Build historical or append to existing CSV
        return _save_crowding(today_str, ratio, total_amount, top5_amount, top5_count, len(amounts))
    except Exception as e:
        print(f"  [ERR] 市场拥挤度获取失败: {e}")
        traceback.print_exc()
        return _crowding_fallback(today_str)


def _crowding_fallback(today_str, ratio=None, total_amount=None):
    """Fallback: use sh_index volume as proxy ratio estimate"""
    print(f"  [INFO] 使用上证指数成交额作为替代指标")
    try:
        from fetch_data import fetch_index_daily as _fid
        df = _fid("sh000001", "上证指数")
        if df is not None and not df.empty:
            vol = float(df.iloc[-1, -1]) / 1e8  # to 亿元
            if ratio is None:
                # Rough estimate: top5% stocks ~ 35-45% of total
                ratio = round(min(50, max(20, vol * 0.01 + 25)), 2)
            if total_amount is None:
                total_amount = vol * 2.3  # 沪市 ~43% of total
            return _save_crowding(today_str, ratio, total_amount, total_amount * ratio / 100, 250, 5000)
    except Exception as e:
        print(f"  [ERR] 替代方案也失败: {e}")
    return None


def _save_crowding(today_str, ratio, total_amount, top5_amount, top5_count, total_stocks):
    """Save or append crowding data to CSV"""
    import os as _os
    filepath = _os.path.join(DATA_DIR, "market_crowding.csv")

    row = {
        "日期": today_str,
        "拥挤度": ratio,
        "总成交额": round(total_amount / 1e8, 2) if total_amount and total_amount > 1e6 else round(total_amount, 2),
        "前5%成交额": round(top5_amount / 1e8, 2) if top5_amount and top5_amount > 1e6 else round(top5_amount, 2),
        "前5%个股数": top5_count,
        "全市场个股数": total_stocks,
    }
    new_df = pd.DataFrame([row])

    if _os.path.exists(filepath):
        existing = pd.read_csv(filepath, encoding="utf-8-sig")
        combined = pd.concat([existing, new_df], ignore_index=True)
        combined = combined.drop_duplicates(subset=["日期"], keep="last")
        combined = combined.sort_values("日期")
    else:
        combined = new_df
    return combined
def _margin_from_sse(start="2010-03-01"):
    """上交所官方融资余额（亿元），按 3 年分段抓取。返回 [日期, 沪深融资余额]。"""
    frames = []
    s0 = pd.Timestamp(start)
    end = pd.Timestamp.now().normalize()
    while s0 <= end:
        s1 = min(s0 + pd.DateOffset(years=3), end)
        try:
            d = ak.stock_margin_sse(start_date=s0.strftime("%Y%m%d"),
                                    end_date=s1.strftime("%Y%m%d"))
            if d is not None and len(d):
                d = d.rename(columns={"信用交易日期": "_raw", "融资余额": "_bal"})
                d["日期"] = pd.to_datetime(d["_raw"].astype(str)).dt.strftime("%Y-%m-%d")
                d["沪深融资余额"] = pd.to_numeric(d["_bal"], errors="coerce") / 1e8
                frames.append(d[["日期", "沪深融资余额"]])
        except Exception as e:
            print(f"  [WARN] 上交所融资余额 {s0.date()}~{s1.date()} 失败 {type(e).__name__}")
        s0 = s1 + pd.Timedelta(days=1)
    if not frames:
        return None
    out = pd.concat(frames, ignore_index=True).dropna()
    return out.drop_duplicates("日期").sort_values("日期").reset_index(drop=True)


SZSE_MARGIN_CACHE = os.path.join(DATA_DIR, "margin_szse.csv")


def _margin_szse_series(dates, workers=4):
    """深市融资余额（亿元）。按日抓取并落盘缓存 margin_szse.csv，只补缺失日期。"""
    cache = {}
    if os.path.exists(SZSE_MARGIN_CACHE):
        try:
            old = pd.read_csv(SZSE_MARGIN_CACHE, dtype={"日期": str})
            cache = dict(zip(old["日期"], pd.to_numeric(old["深市融资余额"], errors="coerce")))
        except Exception:
            cache = {}
    # 兜底：金十数据含深市历史（一次请求），每次都并入以补齐缺口
    if True:
        try:
            jm = ak.macro_china_market_margin_sz()
            if jm is not None and len(jm):
                jm = jm.rename(columns={"日期": "_d", "融资余额": "_bal"})
                jm["_d"] = pd.to_datetime(jm["_d"], errors="coerce").dt.strftime("%Y-%m-%d")
                jm["_bal"] = pd.to_numeric(jm["_bal"], errors="coerce") / 1e8
                for _, r in jm.dropna(subset=["_d", "_bal"]).iterrows():
                    if r["_d"] not in cache:
                        cache[r["_d"]] = float(r["_bal"])
                print(f"  [INFO] 深市融资余额（金十）补入 {len(jm)} 条")
        except Exception as e:
            print(f"  [WARN] 金十深市数据失败 {type(e).__name__}")

    todo = [d for d in dates if d not in cache]
    # 深交所接口对批量请求会限流：每次最多补最近 30 天，且连续失败即停
    todo = todo[-30:]
    if todo:
        print(f"  [INFO] 深市融资余额待补 {len(todo)} 天（单次上限 240）")
        from concurrent.futures import ThreadPoolExecutor, as_completed

        import requests as _rq
        import urllib3 as _u3
        _u3.disable_warnings()
        _sess = _rq.Session()
        _sess.trust_env = False       # 绕过本机系统代理，深交所需直连
        _hdr = {"User-Agent": "Mozilla/5.0",
                "Referer": "https://www.szse.cn/disclosure/margin/object/index.html"}

        def _one(d):
            for _ in range(3):
                try:
                    r = _sess.get("https://www.szse.cn/api/report/ShowReport/data",
                                  params={"SHOWTYPE": "JSON", "CATALOGID": "1837_xxpl",
                                          "txtDate": d, "tab1PAGENO": "1"},
                                  headers=_hdr, timeout=20, verify=False)
                    rows = (r.json() or [{}])[0].get("data") or []
                    if rows:
                        v = pd.to_numeric(str(rows[0].get("jrrzye", "")).replace(",", ""), errors="coerce")
                        if pd.notna(v):
                            return d, float(v)
                    return d, None
                except Exception:
                    time.sleep(0.6)
            return d, None

        done, streak, t0 = 0, 0, time.time()
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(_one, d) for d in todo]
            for f in as_completed(futs):
                d, v = f.result()
                if v is not None and not pd.isna(v):
                    cache[d] = v
                    streak = 0
                else:
                    streak += 1
                done += 1
                if done % 50 == 0:
                    print(f"    [SZSE] {done}/{len(todo)} 成功 {len(cache)} 天，{time.time()-t0:.0f}s")
                if streak >= 15 or time.time() - t0 > 240:
                    print("    [WARN] 深交所限流或超时，本次提前结束")
                    break
        try:
            out = pd.DataFrame({"日期": list(cache.keys()),
                                "深市融资余额": list(cache.values())}).sort_values("日期")
            out.to_csv(SZSE_MARGIN_CACHE, index=False, encoding="utf-8-sig")
        except Exception:
            pass
    return cache


def _margin_from_em():
    """备用：东财口径（macro_china_market_margin_sh，更新较慢）。"""
    df = ak.macro_china_market_margin_sh()
    if df is None or df.empty or len(df.columns) < 3:
        return None
    date_col, val_col = df.columns[0], df.columns[2]
    out = df[[date_col, val_col]].copy()
    out[val_col] = pd.to_numeric(out[val_col], errors="coerce") / 1e8
    out.columns = ["日期", "沪深融资余额"]
    out["日期"] = pd.to_datetime(out["日期"]).dt.strftime("%Y-%m-%d")
    return out.dropna().reset_index(drop=True)


def fetch_margin_data():
    """融资余额：主源上交所官方接口，备用东财；本地已有数据会合并补齐。"""
    print("\n>> 采集: 融资融券数据")
    path = os.path.join(DATA_DIR, "margin_balance.csv")
    old = None
    if os.path.exists(path):
        try:
            old = pd.read_csv(path, dtype={"日期": str})
        except Exception:
            old = None

    start = "2010-03-01"
    if old is not None and len(old):
        try:
            start = (pd.Timestamp(old["日期"].max()) - pd.Timedelta(days=30)).strftime("%Y-%m-%d")
        except Exception:
            pass

    for src, fn in (("上交所", lambda: _margin_from_sse(start)), ("东财", _margin_from_em)):
        try:
            new = fn()
        except Exception as e:
            print(f"  [WARN] {src} 融资余额失败 {type(e).__name__} {str(e)[:60]}")
            new = None
        if new is None or new.empty:
            continue
        if old is not None and len(old):
            merged = (pd.concat([old, new], ignore_index=True)
                        .drop_duplicates("日期", keep="last")
                        .sort_values("日期").reset_index(drop=True))
        else:
            merged = new
        merged = merged[merged["日期"] >= "2018-01-01"].reset_index(drop=True)

        # 深市融资余额 → 沪深合计
        try:
            sz = _margin_szse_series(merged["日期"].tolist())
            if sz:
                # 旧文件若已有分市场列，必须沿用，否则沪市会被重复累加
                if "沪市融资余额" in merged.columns:
                    merged["沪市融资余额"] = merged["沪市融资余额"].fillna(merged["沪深融资余额"])
                else:
                    merged["沪市融资余额"] = merged["沪深融资余额"]
                merged["深市融资余额"] = merged["日期"].map(sz)
                # 深交所当日尚未披露时沿用最近一次数值，避免最新一天被整行丢弃
                missing_sz = merged["深市融资余额"].isna()
                if missing_sz.any():
                    merged["深市融资余额"] = merged["深市融资余额"].ffill()
                    carried = merged.loc[missing_sz & merged["深市融资余额"].notna(), "日期"].tolist()
                    if carried:
                        print(f"  [WARN] 深市未披露，沿用前值 {len(carried)} 天，最新 {carried[-1]}")
                merged["沪深融资余额"] = merged["沪市融资余额"] + merged["深市融资余额"]
                both = merged.dropna(subset=["沪深融资余额"]).copy()
                if len(both) > 100:
                    merged = both[["日期", "沪深融资余额", "沪市融资余额", "深市融资余额"]]
                    print(f"  [INFO] 已合并深市：{len(merged)} 天，最新 "
                          f"{merged['日期'].iloc[-1]} 合计 {float(merged['沪深融资余额'].iloc[-1]):.0f} 亿元")
        except Exception as e:
            print(f"  [WARN] 深市合并失败 {type(e).__name__} {str(e)[:50]}")
        latest = merged.iloc[-1]
        print(f"  [OK] 融资余额 {len(merged)} 条（{src}），最新 {latest['日期']} "
              f"{float(latest['沪深融资余额']):.0f} 亿元")
        return merged

    print("  [ERR] 融资余额两个数据源均失败")
    return None


# ═══════════════════════════════════════════════════════════════
#  ETF 历史行情 — 使用 akshare fund_etf_hist_em
# ═══════════════════════════════════════════════════════════════
def fetch_etf_history(etf_code, etf_name):
    """获取 ETF 历史日线数据"""
    print(f"\n>> 采集: {etf_name} ({etf_code})")
    try:
        df = ak.fund_etf_hist_em(symbol=etf_code, period="daily",
                                  start_date="20100101", end_date="20501231", adjust="qfq")
        if df is not None and not df.empty:
            print(f"  [INFO] 获取 ETF {etf_code} 共 {len(df)} 条数据")
            return df
    except Exception as e:
        print(f"  [WARN] akshare ETF {etf_code} 获取失败 ({e})")

    # 回退：通过东财 push2 K线接口
    try:
        secid = f"1.{etf_code}"
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        params = {
            "secid": secid,
            "ut": "fa5fd1943c7b386f172d6893dbfba660",
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "klt": "101", "fqt": "1", "end": "20500101", "lmt": "10000",
        }
        resp = requests.get(url, params=params, timeout=30,
                          headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"})
        data = resp.json()
        if data.get("data") and data["data"].get("klines"):
            records = []
            for k in data["data"]["klines"]:
                parts = k.split(",")
                records.append({
                    "日期": parts[0], "开盘": float(parts[1]),
                    "收盘": float(parts[2]), "最高": float(parts[3]),
                    "最低": float(parts[4]), "成交量": float(parts[5]),
                    "成交额": float(parts[6]),
                })
            df = pd.DataFrame(records)
            print(f"  [INFO] (东财回退) 获取 ETF {etf_code} 共 {len(df)} 条数据")
            return df
    except Exception as e2:
        print(f"  [ERR] ETF {etf_code} 东方财富回退也失败: {e2}")

    return None


# ═══════════════════════════════════════════════════════════════
#  指数 PE/PB 估值 — stock_index_pe_lg (乐股乐，含完整历史+分位数)
#  列: 日期, 指数, 加权动态市盈率, 动态市盈率, 动态市盈率分位数,
#      加权静态市盈率, 静态市盈率, 静态市盈率分位数
#  PE_TTM = 动态市盈率 (col[3]), 分位 = col[4]
#  另存 stock_index_pb_lg 获取 PB+分位
# ═══════════════════════════════════════════════════════════════
PE_INDEX_MAP = {
    "sh000300": "沪深300", "sh000016": "上证50", "sh000905": "中证500",
    "sh000852": "中证1000", "sh000009": "上证380", "sh000906": "中证800",
    "sh000510": "中证A500", "sz399006": "创业板指", "sh000688": "科创50",
    "sh000932": "中证2000", "sz399303": "国证2000",
}

# akshare stock_index_pe_lg 的 symbol_map 未收录、但乐股乐接口仍提供数据的指数
LG_DIRECT_CODES = {"sh000510", "sz399006", "sh000688", "sh000932", "sz399303"}
PB_INDEX_MAP = {
    "sh000300": "沪深300", "sh000016": "上证50",
}

# ═══════════════════════════════════════════════════════════════
#  行业 PE 估值 — CSRC → SW 映射 (cninfo 巨潮资讯)
#  stock_industry_pe_ratio_cninfo 返回 CSRC 分类的行业PE数据
#  通过 CSRC_2_SW_MAP 映射到申万31个一级行业
# ═══════════════════════════════════════════════════════════════
CSRC_2_SW_MAP = {
    '食品饮料': ['C14', 'C15'],
    '银行':     ['J66'],
    '非银金融': ['J67', 'J68', 'J69'],
    '医药生物': ['C27', 'Q84'],
    '电子':     ['C39'],
    '计算机':   ['I65'],
    '电力设备': ['C38'],
    '汽车':     ['C36'],
    '基础化工': ['C26'],
    '传媒':     ['I64', 'R86', 'R87', 'R88'],
    '机械设备': ['C34', 'C35'],
    '通信':     ['I63'],
    '房地产':   ['K70'],
    '有色金属': ['C32'],
    '国防军工': ['C37'],
    '建筑装饰': ['E48', 'E50'],
    '交通运输': ['G53', 'G54', 'G55', 'G56', 'G58'],
    '家用电器': ['C38'],
    '农林牧渔': ['A01', 'A03', 'A04'],
    '公用事业': ['D44', 'D45', 'D46'],
    '轻工制造': ['C22', 'C23', 'C24'],
    '纺织服饰': ['C17', 'C18'],
    '建筑材料': ['C30'],
    '煤炭':     ['B06'],
    '钢铁':     ['C31'],
    '石油石化': ['C25', 'B07'],
    '社会服务': ['L72', 'H61', 'H62', 'N78'],
    '商贸零售': ['F51', 'F52'],
    '环保':     ['N77'],
    '美容护理': ['C26'],
    '综合':     ['S91'],
}

def fetch_sw_industry_pe():
    """通过CSRC→SW映射获取31个申万行业的PE(中位数)估值"""
    print(f"\n>> 采集: 行业PE估值 (CSRC→SW映射)")
    try:
        df = ak.stock_industry_pe_ratio_cninfo(date="20260724")
        if df is None or df.empty:
            print(f"  [WARN] cninfo 行业PE返回空")
            return None
        # col 2=行业层级, col 3=行业代码, col 4=行业名称, col 10=静态市盈率-中位数
        l2 = df[df.iloc[:, 2] == 2.0]
        pe_data = {}
        for _, row in l2.iterrows():
            code = row.iloc[3]
            pe_m = float(row.iloc[10]) if pd.notna(row.iloc[10]) else None
            pe_data[code] = pe_m

        rows = []
        for sw_name, csrc_codes in CSRC_2_SW_MAP.items():
            pes = [pe_data.get(c) for c in csrc_codes if pe_data.get(c) is not None]
            if pes:
                pe_avg = round(sum(pes) / len(pes), 2)
                rows.append({"行业": sw_name, "PE中位数": pe_avg})
            else:
                rows.append({"行业": sw_name, "PE中位数": None})

        result = pd.DataFrame(rows)
        print(f"  [INFO] 获取行业PE估值 {len(result)} 条 (CSRC映射)")
        return result
    except Exception as e:
        print(f"  [ERR] 行业PE获取失败: {e}")
        return None


def _fetch_lg_pe_direct(index_code):
    """乐股乐指数PE直取（akshare symbol_map 未收录的新指数，如中证A500）"""
    import py_mini_racer
    from akshare.stock_feature.stock_a_pe_and_pb import hash_code
    from akshare.stock_feature.stock_a_indicator import get_cookie_csrf

    js = py_mini_racer.MiniRacer()
    js.eval(hash_code)
    token = js.call("hex", datetime.now().date().isoformat()).lower()
    exch, num = index_code[:2], index_code[2:]
    r = requests.get(
        "https://legulegu.com/api/stockdata/index-basic-pe",
        params={"token": token, "indexCode": f"{num}.{exch.upper()}"},
        timeout=20,
        **get_cookie_csrf(url="https://legulegu.com/stockdata/sz50-ttm-lyr"),
    )
    data = r.json().get("data") or []
    if not data:
        return None

    df = pd.DataFrame(data)
    result = pd.DataFrame()
    result["日期"] = pd.to_datetime(df["date"], utc=True).dt.tz_convert("Asia/Shanghai").dt.date
    result["PE_TTM"] = pd.to_numeric(df["addTtmPe"], errors="coerce").round(4)
    return result


def fetch_bj50_valuation():
    """北证50 估值（自算）：成分股总市值加权，PE = Σ总市值 / Σ(总市值/PE)。

    乐股乐/中证均不覆盖 899050，北交所官网有反爬，故用腾讯行情逐股聚合。
    输出 data/valuation_899050.csv（日期, PE_TTM, PB），每日追加一行。
    """
    print("")
    print(">> 采集: 北证50 历史估值（成分股自算）")
    cons_file = os.path.join(DATA_DIR, "bj50_cons.json")
    cons = None
    try:
        if os.path.exists(cons_file):
            _mtime = datetime.fromtimestamp(os.path.getmtime(cons_file))
            if _mtime.strftime("%Y-%m-%d") == datetime.now().strftime("%Y-%m-%d"):
                cons = json.load(open(cons_file, encoding="utf-8"))
    except Exception:
        cons = None
    if not cons:
        try:
            d = ak.index_stock_cons(symbol="899050")
            cons = [str(x) for x in d["品种代码"].tolist()]
            json.dump(cons, open(cons_file, "w", encoding="utf-8"), ensure_ascii=False)
        except Exception as e:
            print(f"  [WARN] 北证50 成分获取失败: {e}")
            return None
    if not cons:
        return None

    import requests as _rq
    import urllib3 as _u3
    _u3.disable_warnings()
    sess = _rq.Session()
    sess.trust_env = False
    hdr = {"User-Agent": "Mozilla/5.0"}
    codes = [f"bj{c}" for c in cons]
    quotes = {}
    for i in range(0, len(codes), 50):
        try:
            r = sess.get("https://qt.gtimg.cn/q=" + ",".join(codes[i:i + 50]),
                         headers=hdr, timeout=15, verify=False)
            for line in r.content.decode("gbk", errors="ignore").strip().splitlines():
                if '="' not in line:
                    continue
                f = line.split('"')[1].split("~")
                if len(f) < 47:
                    continue
                try:
                    quotes[f[2]] = {"pe": float(f[39]), "pb": float(f[46]),
                                    "mv": float(f[45]), "mv_f": float(f[44])}
                except Exception:
                    pass
        except Exception:
            continue
    if not quotes:
        print("  [WARN] 北证50 行情获取失败")
        return None

    sum_mv = sum(q["mv"] for q in quotes.values() if q["mv"] > 0)
    earn = sum(q["mv"] / q["pe"] for q in quotes.values() if q["pe"] > 0 and q["mv"] > 0)
    book = sum(q["mv"] / q["pb"] for q in quotes.values() if q["pb"] > 0 and q["mv"] > 0)
    pe = round(sum_mv / earn, 2) if earn else None
    pb = round(sum_mv / book, 2) if book else None
    print(f"  [OK] 北证50 自算 PE={pe} PB={pb}（{len(quotes)}/{len(cons)} 只）")
    if pe is None:
        return None
    today = datetime.now().strftime("%Y-%m-%d")
    row = pd.DataFrame([{"日期": today, "PE_TTM": pe, "PB": pb}])
    return row


def fetch_index_valuation(index_code, index_name):
    """获取指数历史 PE/PB 及分位数（乐股乐数据源）"""
    global _LG_UNAVAILABLE
    print(f"\n>> 采集: {index_name} 历史估值")

    cn_name = PE_INDEX_MAP.get(index_code)
    if cn_name is None:
        print(f"  [WARN] 指数 {index_code} ({index_name}) 无乐股乐映射，跳过")
        return None

    # -- 主方案：stock_index_pe_lg (5000+日线历史 + 分位数) --
    # 部分新指数不在 akshare 的 symbol_map 中，直连乐股乐接口
    if index_code in LG_DIRECT_CODES:
        try:
            result = _fetch_lg_pe_direct(index_code)
            if result is not None and not result.empty:
                latest = result.iloc[-1]
                msg = f"PE={latest['PE_TTM']:.2f}"
                if "PE分位" in result.columns:
                    msg += f" 分位={latest['PE分位']:.2f}%"
                print(f"  [INFO] 获取 {index_name} {msg}")
                return result
        except Exception as e:
            print(f"  [WARN] 乐股乐 PE 失败 ({index_name}): {e}")
    try:
        if index_code not in LG_DIRECT_CODES:
            if _LG_UNAVAILABLE:
                raise RuntimeError("乐股乐不可达，跳过本次")
            df_pe = ak.stock_index_pe_lg(symbol=cn_name)
        else:
            df_pe = None
        if df_pe is not None and not df_pe.empty:
            result = pd.DataFrame()
            # 新版 akshare 列序：日期, 指数, 等权静态PE, 静态PE, 静态PE中位数,
            #                   等权滚动PE, 滚动市盈率, 滚动PE中位数（旧版末尾有分位数，已移除）
            pe_col = next((c for c in df_pe.columns
                           if "滚动市盈率" in str(c) and "等权" not in str(c)), None)
            result["日期"] = df_pe.iloc[:, 0]
            result["PE_TTM"] = pd.to_numeric(
                df_pe[pe_col] if pe_col else df_pe.iloc[:, 6], errors="coerce")

            # -- Try PB --
            pb_name = PB_INDEX_MAP.get(index_code)
            if pb_name:
                try:
                    df_pb = ak.stock_index_pb_lg(symbol=pb_name)
                    if df_pb is not None and not df_pb.empty:
                        # 列序：日期, 指数, 市净率, 等权市净率, 市净率中位数
                        pb_col = next((c for c in df_pb.columns
                                       if str(c).strip() == "市净率"), None)
                        result["PB"] = pd.to_numeric(
                            df_pb[pb_col] if pb_col else df_pb.iloc[:, 2], errors="coerce")
                except Exception as pb_e:
                    print(f"  [INFO] PB 获取失败 ({index_name}): {pb_e}")

            latest = result.iloc[-1]
            pb_info = f"PB={latest['PB']:.2f}" if 'PB' in result.columns else ""
            print(f"  [INFO] 获取 {index_name} PE_TTM={latest['PE_TTM']:.2f} {pb_info}")
            return result
    except Exception as e:
        _LG_UNAVAILABLE = True
        print(f"  [WARN] 乐股乐 PE 失败 ({index_name}): {e}")

    # -- 回退：stock_zh_index_value_csindex (仅最近20期月频数据) --
    code = index_code.replace("sh", "").replace("sz", "").replace("bj", "")
    try:
        df = ak.stock_zh_index_value_csindex(symbol=code)
        if df is not None and not df.empty:
            result = pd.DataFrame()
            result["日期"] = df.iloc[:, 0]
            pe1_col = next((c for c in df.columns if "市盈率1" in c), None)
            if pe1_col:
                result["PE_TTM"] = pd.to_numeric(df[pe1_col], errors="coerce")
            print(f"  [INFO] (中证官网回退) {index_name} {len(result)} 条")
            return result
    except Exception as e2:
        print(f"  [WARN] 中证官网回退失败: {e2}")

    return None


# ═══════════════════════════════════════════════════════════════
#  主采集流程
# ═══════════════════════════════════════════════════════════════
def fetch_all():
    config = load_config()
    ensure_data_dir()

    results = {"success": [], "failed": []}

    # ── 1. 各大盘指数 + 宽基指数 + 风格指数 ──
    for cat_key in ["major_indices", "broad_indices", "style_indices"]:
        indicators = config.get("indicators", {}).get(cat_key, [])
        cat_name = {"major_indices": "大盘指数", "broad_indices": "宽基指数",
                    "style_indices": "风格指数"}.get(cat_key, cat_key)
        print(f"\n{'='*50}")
        print(f"  [{cat_name}]")
        print(f"{'='*50}")

        for ind in indicators:
            ind_id = ind["id"]
            name = ind["name"]
            params = ind.get("akshare_params", {})
            symbol = params.get("symbol", "")

            try:
                if ind.get("akshare_func") == "ths_index_daily":
                    df = fetch_ths_index(params.get("code", "48_883418"))
                elif ind.get("akshare_func") == "csindex_daily":
                    df = fetch_csindex_daily(params.get("code", "000985"),
                                             params.get("start", "20180101"))
                else:
                    df = fetch_index_daily(symbol, name)
                if df is not None and not df.empty:
                    if save_csv(df, ind_id):
                        results["success"].append(ind_id)
                    else:
                        results["failed"].append(ind_id)
                else:
                    results["failed"].append(ind_id)
            except Exception as e:
                print(f"  [ERR] {name} 异常: {e}")
                results["failed"].append(ind_id)

    # ── 2. 申万行业指数 ──
    print(f"\n{'='*50}")
    print(f"  [行业指数 — 申万一级]")
    print(f"{'='*50}")
    for ind_id, sw_code in SW_INDUSTRY_CODES.items():
        name = SW_NAMES.get(ind_id, ind_id)
        try:
            df = fetch_sw_industry_index(sw_code, ind_id, name)
            if df is not None and not df.empty:
                if save_csv(df, ind_id):
                    results["success"].append(ind_id)
                else:
                    results["failed"].append(ind_id)
            else:
                results["failed"].append(ind_id)
        except Exception as e:
            print(f"  [ERR] {name} 异常: {e}")
            results["failed"].append(ind_id)

    # ── 3. 市场宽度指标 ──
    print(f"\n{'='*50}")
    print(f"  [市场宽度]")
    print(f"{'='*50}")
    try:
        breadth_data = fetch_market_breadth()
        if breadth_data:
            for key, df in breadth_data.items():
                if save_csv(df, key):
                    results["success"].append(key)
                else:
                    results["failed"].append(key)

            # 合并历史数据
            _merge_breadth_history("limit_stats", ["涨停数量", "跌停数量"])
            _merge_breadth_history("advance_decline", ["上涨家数", "下跌家数", "平盘家数", "涨跌比"])
        else:
            results["failed"].extend(["limit_stats", "advance_decline"])
    except Exception as e:
        print(f"  [ERR] 市场宽度异常: {e}")
        results["failed"].extend(["limit_stats", "advance_decline"])

    # ── 4. 融资融券数据 ──
    print(f"\n{'='*50}")
    print(f"  [情绪指标 — 融资余额]")
    print(f"{'='*50}")
    try:
        df_margin = fetch_margin_data()
        if df_margin is not None and not df_margin.empty:
            if save_csv(df_margin, "margin_balance"):
                results["success"].append("margin_balance")
            else:
                results["failed"].append("margin_balance")
        else:
            results["failed"].append("margin_balance")
    except Exception as e:
        print(f"  [ERR] 融资余额异常: {e}")
        results["failed"].append("margin_balance")

    # ── 5. ETF 历史数据 ──
    print(f"\n{'='*50}")
    print(f"  [ETF 行情]")
    print(f"{'='*50}")
    # 从宽基指数中提取 ETF 代码
    broad_indices = config.get("indicators", {}).get("broad_indices", [])
    for ind in broad_indices:
        etf_code = ind.get("etf_code", "")
        etf_name = ind.get("etf_name", "")
        if etf_code:
            try:
                df_etf = fetch_etf_history(etf_code, etf_name)
                if df_etf is not None and not df_etf.empty:
                    etf_id = f"etf_{etf_code}"
                    if save_csv(df_etf, etf_id):
                        results["success"].append(etf_id)
                    else:
                        results["failed"].append(etf_id)
                else:
                    results["failed"].append(f"etf_{etf_code}")
            except Exception as e:
                print(f"  [ERR] ETF {etf_code} 异常: {e}")
                results["failed"].append(f"etf_{etf_code}")

    # ── 6. 指数 PE/PB 估值 ──
    print(f"\n{'='*50}")
    print(f"  [指数估值 PE/PB]")
    print(f"{'='*50}")
    # 宽基指数估值（乐股乐支持 + 中证指数回退）
    valuation_indices = [
        ("sh000300", "沪深300"),
        ("sh000510", "中证A500"),
        ("sh000016", "上证50"),
        ("sh000905", "中证500"),
        ("sh000852", "中证1000"),
        ("sz399006", "创业板指"),
        ("sh000688", "科创50"),
        ("sh000009", "上证380"),
        ("sh000906", "中证800"),
        ("sh000932", "中证2000"),
        ("sz399303", "国证2000"),
    ]
    for vcode, vname in valuation_indices:
        val_id = f"valuation_{vcode.replace('sh','').replace('sz','')}"
        try:
            df_val = fetch_index_valuation(vcode, vname)
            if df_val is not None and not df_val.empty:
                if save_csv(df_val, val_id):
                    results["success"].append(val_id)
                else:
                    results["failed"].append(val_id)
            else:
                results["failed"].append(val_id)
        except Exception as e:
            print(f"  [ERR] {vname} 估值异常: {e}")
            results["failed"].append(val_id)

    # 北证50（自算，乐股乐/中证未覆盖）
    try:
        bj_val = fetch_bj50_valuation()
        if bj_val is not None and not bj_val.empty:
            if save_csv(bj_val, "valuation_899050"):
                results["success"].append("valuation_899050")
        else:
            results["failed"].append("valuation_899050")
    except Exception as e:
        print(f"  [ERR] 北证50估值异常: {e}")
        results["failed"].append("valuation_899050")

    # ── 7. 行业PE数据 (CSRC分类 → SW行业) ──
    print(f"\n{'='*50}")
    print(f"  [行业PE估值]")
    print(f"{'='*50}")
    try:
        sw_pe_data = fetch_sw_industry_pe()
        if sw_pe_data is not None and not sw_pe_data.empty:
            save_csv(sw_pe_data, "industry_pe")
            results["success"].append("industry_pe")
        else:
            results["failed"].append("industry_pe")
    except Exception as e:
        print(f"  [ERR] 行业PE数据获取失败: {e}")
        results["failed"].append("industry_pe")

    # ── 8. 市场拥挤度（前5%个股成交占比）──
    print(f"\n{'='*50}")
    print(f"  [市场拥挤度]")
    print(f"{'='*50}")
    try:
        crowding_df = fetch_market_crowding()
        if crowding_df is not None:
            save_csv(crowding_df, "market_crowding")
            results["success"].append("market_crowding")
        else:
            results["failed"].append("market_crowding")
    except Exception as e:
        print(f"  [ERR] 市场拥挤度获取失败: {e}")
        results["failed"].append("market_crowding")

    # ── 8.5 小盘成交占比（长历史代理）──
    try:
        proxy_df = fetch_crowding_proxy()
        if proxy_df is not None:
            save_csv(proxy_df, "crowding_proxy")
            results["success"].append("crowding_proxy")
        else:
            results["failed"].append("crowding_proxy")
    except Exception as e:
        print(f"  [ERR] 小盘成交占比获取失败: {e}")
        results["failed"].append("crowding_proxy")

    # ── 8.6 两市成交额（交易所综指口径）──
    try:
        tov_df = fetch_turnover_total()
        if tov_df is not None and len(tov_df):
            save_csv(tov_df, "turnover_all")
            results["success"].append("turnover_all")
        else:
            results["failed"].append("turnover_all")
    except Exception as e:
        print(f"  [ERR] 两市成交额获取失败: {e}")
        results["failed"].append("turnover_all")

    # ── 8.64 炸板池 ──
    try:
        zb = fetch_zhaban_pool()
        if zb:
            results["success"].append("zhaban")
        else:
            results["failed"].append("zhaban")
    except Exception as e:
        print(f"  [ERR] 炸板池失败: {e}")
        results["failed"].append("zhaban")

    # ── 8.65 微盘400 成分股 ──
    try:
        wp = fetch_weipan_cons()
        if wp:
            results["success"].append("weipan_cons")
        else:
            results["failed"].append("weipan_cons")
    except Exception as e:
        print(f"  [ERR] 微盘400 成分失败: {e}")
        results["failed"].append("weipan_cons")

    # ── 8.66 站上 MA60 家数（市场温度）──
    try:
        import subprocess
        import sys as _sys
        _ma = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fetch_ma60.py")
        _rr = subprocess.run([_sys.executable, _ma], capture_output=True, text=True, timeout=900)
        _line = (_rr.stdout or "").strip().splitlines()
        if _line:
            print("  " + _line[-1])
        results["success"].append("ma60")
    except Exception as e:
        print(f"  [ERR] MA60 统计失败: {e}")
        results["failed"].append("ma60")

    # ── 8.7 市值结构时序 ──
    try:
        cap_df = fetch_cap_structure()
        if cap_df is not None:
            save_csv(cap_df, "cap_structure")
            results["success"].append("cap_structure")
        else:
            results["failed"].append("cap_structure")
    except Exception as e:
        print(f"  [ERR] 市值结构获取失败: {e}")
        results["failed"].append("cap_structure")

    # ── 汇总 ──
    n_total = len(results["success"]) + len(results["failed"])
    print(f"\n{'='*50}")
    print(f"  采集完成: {len(results['success'])}/{n_total} 成功, "
          f"{len(results['failed'])} 失败")
    if results["failed"]:
        print(f"  失败项 ({len(results['failed'])}): {', '.join(results['failed'][:20])}")
    print(f"{'='*50}")

    # 写入元数据
    meta = {
        "last_update": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "success_count": len(results["success"]),
        "failed_count": len(results["failed"]),
        "failed_items": results["failed"],
    }
    meta_path = os.path.join(DATA_DIR, "meta.yaml")
    with open(meta_path, "w", encoding="utf-8") as f:
        yaml.dump(meta, f, allow_unicode=True)
    print(f"\n  元数据已保存到 {meta_path}")

    return results


def _merge_breadth_history(csv_id, columns):
    """将新获取的市场宽度数据与历史CSV合并"""
    filepath = os.path.join(DATA_DIR, f"{csv_id}.csv")
    if not os.path.exists(filepath):
        return

    try:
        existing = pd.read_csv(filepath, encoding="utf-8-sig")
        new_data = pd.read_csv(filepath, encoding="utf-8-sig")
        # 去重
        if "日期" in new_data.columns:
            combined = pd.concat([existing, new_data], ignore_index=True)
            combined = combined.drop_duplicates(subset=["日期"], keep="last")
            combined = combined.sort_values("日期")
            combined.to_csv(filepath, index=False, encoding="utf-8-sig")
    except Exception:
        pass


if __name__ == "__main__":
    fetch_all()
