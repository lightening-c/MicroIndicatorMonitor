# -*- coding: utf-8 -*-
"""申万行业分类树：一/二/三级名称、成分股统计与涨跌幅。

输出 data/sw_tree.json：
  {"updated","trade_date","totals",
   "l1":[{code,name,chg,chg_stock,n_children,n_stocks,limit_up,limit_down}],
   "l2":[{...,parent}], "l3":[{...,parent}]}

成分股统计口径：申万指数成分股 + 东财全市场快照；
chg_stock 为成分股按总市值加权的涨跌幅；涨跌停按主板 10%、创业/科创 20%、
北交所 30%、ST 5% 判定。
用法：python src/fetch_sw_tree.py
"""
import json
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import akshare as ak
import pandas as pd
from paths import DATA_DIR

import subprocess
from bs4 import BeautifulSoup

# 绕过系统代理（akshare 部分接口会读取环境代理导致 ProxyError）
for _pk in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
    os.environ.pop(_pk, None)
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"

OUT = os.path.join(DATA_DIR, "sw_tree.json")
WORKERS = 5

_LG_BASE = "https://legulegu.com/stockdata/sw-industry-overview"


def _lg_html(level):
    url = _LG_BASE if level == 1 else f"{_LG_BASE}/items?level={level}"
    raw = subprocess.check_output(
        ["curl", "-s", "-k", "-m", "15", "-A", "Mozilla/5.0",
         "-H", "X-Requested-With: XMLHttpRequest", url],
        timeout=20,
    )
    return raw.decode("utf-8", "ignore")


def _conv_html(html, need_parent):
    soup = BeautifulSoup(html, "lxml")
    codes = [x.get_text().strip() for x in soup.find_all("div", attrs={"class": "lg-industries-item-chinese-title"})]
    nums = [x.get_text().strip() for x in soup.find_all("div", attrs={"class": "lg-industries-item-number"})]
    out = []
    for c, nm in zip(codes, nums):
        code = str(c).split(".")[0].strip()
        if not code:
            continue
        item = {"code": code, "name": nm.split("(")[0].strip()}
        if need_parent:
            item["parent"] = nm.split("[", 1)[1].split("]", 1)[0].strip() if "[" in nm and "]" in nm else ""
        out.append(item)
    return out


def _log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def _conv(df, need_parent):
    out = []
    if df is None or df.empty:
        return out
    for _, r in df.iterrows():
        code = str(r["行业代码"]).split(".")[0]
        item = {"code": code, "name": str(r["行业名称"])}
        if need_parent:
            item["parent"] = str(r["上级行业"])
        out.append(item)
    return out


def _hierarchy():
    """返回 (l1, l2, l3)；乐咕乐股（含懒加载二三级）→ akshare → 旧文件。"""
    l1 = l2 = l3 = None
    try:
        l1 = _conv_html(_lg_html(1), False)
        l2 = _conv_html(_lg_html(2), True)
        l3 = _conv_html(_lg_html(3), True)
        if not (l1 and l2 and l3):
            raise RuntimeError(f"层级不完整 {len(l1 or [])}/{len(l2 or [])}/{len(l3 or [])}")
        _log(f"层级接口(乐咕): 一级 {len(l1)} / 二级 {len(l2)} / 三级 {len(l3)}")
        return l1, l2, l3
    except Exception as e:
        _log(f"[WARN] 乐咕层级失败 {type(e).__name__}: {str(e)[:80]}，尝试 akshare")
        l1 = l2 = l3 = None
    try:
        l1 = _conv(ak.sw_index_first_info(), False)
        l2 = _conv(ak.sw_index_second_info(), True)
        l3 = _conv(ak.sw_index_third_info(), True)
        if l1 and l2 and l3:
            _log(f"层级接口(akshare): 一级 {len(l1)} / 二级 {len(l2)} / 三级 {len(l3)}")
            return l1, l2, l3
        raise RuntimeError(f"层级不完整 {len(l1 or [])}/{len(l2 or [])}/{len(l3 or [])}")
    except Exception as e:
        _log(f"[WARN] akshare 层级失败 {type(e).__name__}: {str(e)[:80]}，沿用旧文件")

    if os.path.exists(OUT):
        old = json.load(open(OUT, encoding="utf-8"))
        l1 = [{"code": x["code"], "name": x["name"]} for x in old.get("l1", [])]
        l2 = [{"code": x["code"], "name": x["name"], "parent": x.get("parent")}
              for x in old.get("l2", [])]
        l3 = [{"code": x["code"], "name": x["name"], "parent": x.get("parent")}
              for x in old.get("l3", [])]
        if l1 and l2 and l3:
            _log(f"沿用旧层级: 一级 {len(l1)} / 二级 {len(l2)} / 三级 {len(l3)}")
            return l1, l2, l3
    raise RuntimeError("申万层级接口不可用，且无完整旧文件可沿用")


def _realtime(level):
    try:
        df = ak.index_realtime_sw(symbol=level)
    except Exception:
        return {}
    out = {}
    if df is None or df.empty:
        return out
    for _, r in df.iterrows():
        try:
            prev = float(r["昨收盘"])
            cur = float(r["最新价"])
            chg = (cur - prev) / prev * 100 if prev else None
        except Exception:
            chg = None
        out[str(r["指数代码"])] = round(chg, 2) if chg is not None else None
    return out


def _constituents(code):
    import time as _t
    for attempt in range(4):
        try:
            d = ak.index_component_sw(symbol=code)
            codes = [str(x).split(".")[0].zfill(6) for x in d["证券代码"]]
            return code, codes
        except Exception:
            _t.sleep(0.3 * (attempt + 1))
    return code, None


def _spot():
    """全市场快照：{6位代码: {name,chg,mv,price,amount_yi,turnover,float_mv_yi}}；东财失败回退腾讯。"""
    try:
        d = ak.stock_zh_a_spot_em()
    except Exception as e:
        _log(f"[WARN] 东财快照失败 {type(e).__name__}，改用腾讯全市场快照")
        try:
            from fetch_data import _qq_full_snapshot
            out = {}
            for x in _qq_full_snapshot():
                code = str(x.get("f12") or "")
                if len(code) != 6:
                    continue
                out[code] = {
                    "name": str(x.get("f14") or ""),
                    "chg": x.get("f3"),
                    "mv": x.get("f20"),
                    "price": x.get("f2"),
                    "amount_yi": (x.get("f6") or 0) / 1e8,
                    "turnover": x.get("f8"),
                    "float_mv_yi": (x.get("f21") or 0) / 1e8,
                }
            _log(f"腾讯全市场快照: {len(out)} 只")
            return out
        except Exception as e2:
            _log(f"[WARN] 腾讯快照也失败 {type(e2).__name__}，成分股统计跳过")
            return {}

    def _num(r, k, scale=1.0):
        try:
            v = float(r[k]) / scale
            return None if math.isnan(v) else v
        except Exception:
            return None

    out = {}
    for _, r in d.iterrows():
        code = str(r["代码"]).split(".")[0].zfill(6)
        out[code] = {
            "name": str(r["名称"]),
            "chg": _num(r, "涨跌幅"),
            "mv": _num(r, "总市值"),
            "price": _num(r, "最新价"),
            "amount_yi": _num(r, "成交额", 1e8),
            "turnover": _num(r, "换手率"),
            "float_mv_yi": _num(r, "流通市值", 1e8),
        }
    return out


def _limit_threshold(code, name):
    if "ST" in name.upper():
        return 4.8
    if code.startswith(("300", "301", "688")):
        return 19.8
    if code.startswith(("8", "4", "92")):
        return 29.8
    return 9.8


def _stats(codes, spot):
    if codes is None:
        return {"n_stocks": None, "limit_up": None, "limit_down": None, "chg_stock": None,
                "n_up": None, "n_down": None, "n_flat": None}
    up = down = 0
    n_up = n_down = n_flat = 0
    wsum = chg_wsum = chg_sum = 0.0
    n_valid = 0
    for c in codes:
        info = spot.get(c)
        if not info:
            continue
        name, chg, mv = info.get("name"), info.get("chg"), info.get("mv")
        if chg is None or (isinstance(chg, float) and math.isnan(chg)):
            continue
        n_valid += 1
        if chg > 0:
            n_up += 1
        elif chg < 0:
            n_down += 1
        else:
            n_flat += 1
        lim = _limit_threshold(c, name)
        if chg >= lim - 0.15:
            up += 1
        elif chg <= -(lim - 0.15):
            down += 1
        chg_sum += chg
        if mv and mv > 0:
            wsum += mv
            chg_wsum += chg * mv
    if not n_valid:
        return {"n_stocks": len(codes), "limit_up": None, "limit_down": None, "chg_stock": None,
                "n_up": None, "n_down": None, "n_flat": None}
    chg_stock = chg_wsum / wsum if wsum else chg_sum / n_valid
    return {"n_stocks": len(codes), "limit_up": up, "limit_down": down,
            "chg_stock": round(chg_stock, 2),
            "n_up": n_up, "n_down": n_down, "n_flat": n_flat}


def _trade_date():
    try:
        d = pd.read_csv(os.path.join(DATA_DIR, "sh_index.csv"), usecols=["日期"], dtype={"日期": str})
        if len(d):
            return str(d["日期"].max())
    except Exception:
        pass
    return datetime.now().strftime("%Y-%m-%d")


def main():
    l1, l2, l3 = _hierarchy()
    l1_rt = _realtime("一级行业")
    l2_rt = _realtime("二级行业")

    nodes = l1 + l2 + l3
    _log(f"成分股: 共 {len(nodes)} 个行业节点，开始拉取")
    cons = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = [ex.submit(_constituents, x["code"]) for x in nodes]
        done = 0
        for f in as_completed(futs):
            code, codes = f.result()
            cons[code] = codes
            done += 1
            if done % 80 == 0:
                _log(f"  成分股进度 {done}/{len(nodes)}")
    failed_codes = [c for c, v in cons.items() if v is None]
    for attempt in range(3):
        if not failed_codes:
            break
        _log(f"失败成分股 {len(failed_codes)} 个，串行补拉第 {attempt + 1} 轮")
        for code in failed_codes:
            _c, _codes = _constituents(code)
            if _codes is not None:
                cons[code] = _codes
            time.sleep(0.25)
        failed_codes = [c for c in failed_codes if cons.get(c) is None]
    failed = sum(1 for v in cons.values() if v is None)
    _log(f"成分股完成: 失败 {failed} 个")

    spot = _spot()
    _log(f"全市场快照: {len(spot)} 只")

    l2_children = {}
    for x in l2:
        l2_children[x.get("parent")] = l2_children.get(x.get("parent"), 0) + 1
    l3_children = {}
    for x in l3:
        l3_children[x.get("parent")] = l3_children.get(x.get("parent"), 0) + 1

    for x in l1:
        x["chg"] = l1_rt.get(x["code"])
        x.update(_stats(cons.get(x["code"]), spot))
        x["n_children"] = l2_children.get(x["name"], 0)
    for x in l2:
        x["chg"] = l2_rt.get(x["code"])
        x.update(_stats(cons.get(x["code"]), spot))
        x["n_children"] = l3_children.get(x["name"], 0)
    for x in l3:
        x["chg"] = None
        x.update(_stats(cons.get(x["code"]), spot))
        x["n_children"] = 0

    total_stocks = sum(x["n_stocks"] or 0 for x in l3)
    l2_by_name = {x["name"]: x for x in l2}
    stock_map = {}
    for x in l3:
        codes = cons.get(x["code"]) or []
        l2_name = x.get("parent")
        l1_name = (l2_by_name.get(l2_name) or {}).get("parent")
        for c in codes:
            info = spot.get(c) or {}
            mv = info.get("mv")
            fmv = info.get("float_mv_yi")
            stock_map.setdefault(c, {
                "l3": x["name"], "l2": l2_name, "l1": l1_name,
                "name": info.get("name"),
                "price": info.get("price"),
                "chg": info.get("chg"),
                "amount_yi": round(info["amount_yi"], 3) if info.get("amount_yi") is not None else None,
                "turnover": info.get("turnover"),
                "mv_yi": round(mv / 1e8, 2) if mv is not None else None,
                "float_mv_yi": round(fmv, 2) if fmv is not None else None,
                "float_pct": round(fmv / (mv / 1e8) * 100, 1) if (mv and fmv) else None,
            })
    with open(os.path.join(DATA_DIR, "sw_stock_map.json"), "w", encoding="utf-8") as f:
        json.dump(stock_map, f, ensure_ascii=False)
    _log(f"个股行业映射: {len(stock_map)} 只")

    payload = {
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "trade_date": _trade_date(),
        "totals": {"l1": len(l1), "l2": len(l2), "l3": len(l3), "stocks": total_stocks},
        "l1": l1, "l2": l2, "l3": l3,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    _log(f"已保存 {OUT}（一级 {len(l1)} / 二级 {len(l2)} / 三级 {len(l3)}，成分股 {total_stocks} 家）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
