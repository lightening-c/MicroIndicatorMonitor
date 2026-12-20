"""
微观指标跟踪 — 页面数据注入器
生成 trimmed JSON 和 JS 文件（不修改 HTML）
"""
import os, json, csv

from paths import DATA_DIR

ANALYSIS_FILE = os.path.join(DATA_DIR, "analysis_result.json")
TRIM_FILE = os.path.join(DATA_DIR, "analysis_trimmed.json")
JS_FILE = os.path.join(DATA_DIR, "analysis_data.js")

# 首屏（市场总览）不需要的数据按 tab 拆成小文件，由 server.py 的
# GET /data/analysis_trimmed.json?part=<name> 按需返回
EXT_PARTS = {
    "broad": ("broad_indices",),
    "style": ("style_indices",),
    "industry": ("industry_indices", "sw_tree"),
    "sentiment": ("sentiment", "market_crowding", "ma60"),
    "etfval": ("etf_valuation",),
    "nfgj": ("nfgj", "etf_flow", "etf_minute"),
}
EXT_KEYS = {k for keys in EXT_PARTS.values() for k in keys}


def _ma60_compact(m):
    """MA60 历史 dict 列表 -> 全局日期数组 + 每序列数值数组（约省 44% gzip）。"""
    if not isinstance(m, dict) or not isinstance(m.get("mas"), dict):
        return m
    series = list(m["mas"].values())
    for u in (m.get("unis") or {}).values():
        series.extend(((u or {}).get("mas") or {}).values())
    dates = None
    for s in series:
        if not isinstance(s, dict) or not isinstance(s.get("hist"), list) or not s["hist"]:
            return m
        ds = [x.get("date") for x in s["hist"]]
        if dates is None:
            dates = ds
        elif ds != dates:
            return m

    def comp(s):
        out = {k: v for k, v in s.items() if k != "hist"}
        out["h"] = [[x.get("above"), x.get("total"), x.get("pct")] for x in (s.get("hist") or [])]
        return out

    return {
        "date": m.get("date"), "above": m.get("above"), "total": m.get("total"), "pct": m.get("pct"),
        "_dates": dates,
        "mas": {k: comp(v) for k, v in m["mas"].items()},
        "unis": {u: {"name": x.get("name"),
                     "mas": {k: comp(v) for k, v in ((x.get("mas") or {}).items())}}
                 for u, x in (m.get("unis") or {}).items()},
    }


def _build_etf_minute(data):
    """构建每只池内 ETF 最近数据日的 1 分钟分时序列（价、成交额）。"""
    flow = data.get("etf_flow") or {}
    asof = flow.get("asof")
    codes = {e.get("code") for e in (flow.get("etfs") or [])}
    if not asof or not codes:
        return None
    path = os.path.join(DATA_DIR, "etf_flow_1m.csv")
    if not os.path.exists(path):
        return None
    per, times = {}, set()
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("date") != str(asof) or r.get("code") not in codes:
                continue
            t = r.get("time") or ""
            if not (("09:30" <= t <= "11:30") or ("13:00" <= t <= "15:00")):
                continue
            try:
                px = float(r.get("price"))
                amt = float(r.get("amount")) / 1e8
            except Exception:
                continue
            per.setdefault(r["code"], {})[t] = (round(px, 3), round(amt, 4))
            times.add(t)
    ts = sorted(times)
    if not ts:
        return None
    etfs = {}
    for code, mp in per.items():
        etfs[code] = {
            "p": [mp[t][0] if t in mp else None for t in ts],
            "a": [mp[t][1] if t in mp else 0 for t in ts],
        }
    return {"date": str(asof), "times": ts, "etfs": etfs}

_LIMIT_FIELDS = ("code", "name", "board", "industry", "chg", "price", "amount_yi", "turnover",
                 "mv_yi", "float_mv_yi", "float_pct", "list_date")


def _sample_rows(rows, limit):
    """Uniformly sample a list to `limit` points, keeping the full time span."""
    if not isinstance(rows, list) or len(rows) <= limit:
        return rows if isinstance(rows, list) else []
    if limit <= 1:
        return rows[-1:]
    last = len(rows) - 1
    return [rows[round(i * last / (limit - 1))] for i in range(limit)]


def _enrich_sw_tree(data):
    """把涨停/跌停明细按申万三级行业注入行业树，并用涨停池口径重算各级家数。

    行业树原有 limit_up/limit_down 按快照涨跌幅阈值估算（含临界个股），
    与涨停池家数不一致；改为以东财收盘涨停池为准，保证按钮数字与明细列表一致。
    """
    tree = data.get("sw_tree")
    if not tree:
        return
    p = os.path.join(DATA_DIR, "limit_details.json")
    if not os.path.exists(p):
        return
    with open(p, "r", encoding="utf-8") as f:
        ld = json.load(f)
    td, ld_date = tree.get("trade_date"), ld.get("date")
    if td and ld_date and td != ld_date:
        print(f"[WARN] 涨停明细日期 {ld_date} 与行业树 {td} 不一致，跳过明细注入")
        return

    l1 = {x["name"]: x for x in tree.get("l1", [])}
    l2 = {x["name"]: x for x in tree.get("l2", [])}
    l3 = {x["name"]: x for x in tree.get("l3", [])}
    nodes = tree.get("l1", []) + tree.get("l2", []) + tree.get("l3", [])
    stock_map = {}
    psm = os.path.join(DATA_DIR, "sw_stock_map.json")
    if os.path.exists(psm):
        try:
            with open(psm, "r", encoding="utf-8") as f:
                stock_map = json.load(f)
        except Exception:
            stock_map = {}
    for n in nodes:
        n["limit_up_raw"] = n.get("limit_up")
        n["limit_down_raw"] = n.get("limit_down")
        n["limit_list_up"] = []
        n["limit_list_down"] = []
    unmatched = 0
    for kind, key in (("up", "limit_list_up"), ("down", "limit_list_down")):
        for it in ld.get(kind, []) or []:
            code = str(it.get("code") or "").zfill(6)
            sm = stock_map.get(code) or {}
            n3 = l3.get(it.get("industry"))
            if not n3:
                n3 = l3.get(sm.get("l3"))
            if not n3:
                unmatched += 1
                continue
            n2 = l2.get(n3.get("parent"))
            n1 = l1.get(n2.get("parent")) if n2 else None
            slim = {k: it.get(k) for k in _LIMIT_FIELDS}
            if sm:
                slim["industry"] = sm.get("l3") or slim.get("industry")
                for k in ("price", "chg", "amount_yi", "turnover", "mv_yi", "float_mv_yi", "float_pct"):
                    if slim.get(k) is None and sm.get(k) is not None:
                        slim[k] = sm.get(k)
                if not slim.get("name"):
                    slim["name"] = sm.get("name")
            for n in (n3, n2, n1):
                if n:
                    n[key].append(slim)
    pool_up = sum(len(x["limit_list_up"]) for x in tree.get("l3", []))
    pool_down = sum(len(x["limit_list_down"]) for x in tree.get("l3", []))
    if pool_up or pool_down:
        for n in nodes:
            n["limit_up"] = len(n["limit_list_up"])
            n["limit_down"] = len(n["limit_list_down"])
    print(f"[OK] 行业树注入涨停明细：涨停 {pool_up} / 跌停 {pool_down}（未匹配 {unmatched}）"
          + ("" if (pool_up or pool_down) else "，保留成分股快照口径涨停统计"))


def _enrich_sw_etf(data):
    """把行业 ETF 映射挂到行业树节点，供分类树 ETF 按钮与明细弹窗使用。"""
    tree = data.get("sw_tree")
    if not tree:
        return
    p = os.path.join(DATA_DIR, "etf_industry.json")
    if not os.path.exists(p):
        return
    with open(p, "r", encoding="utf-8") as f:
        ei = json.load(f)
    nodes = {}
    for lv in ("l1", "l2", "l3"):
        for n in tree.get(lv, []):
            nodes[n["code"]] = n
    hit = 0
    for code, v in (ei.get("nodes") or {}).items():
        n = nodes.get(code)
        if n is None:
            continue
        lst = v.get("list") or []
        n["etf_n"] = len(lst)
        n["etf_list"] = lst
        hit += 1
    for n in nodes.values():
        n.setdefault("etf_n", 0)
        n.setdefault("etf_list", [])
    print(f"[OK] 行业树注入 ETF 映射：{hit} 个节点，匹配 {ei.get('matched', '?')} 只 ETF")


def _clean_payload(data):
    """清理前端未使用的字段，减小公网快照体积。"""
    # ETF 资金跟踪（nfgj）：去掉未用字段
    nfgj = data.get("nfgj")
    if isinstance(nfgj, dict):
        nfgj.pop("ranges", None)
        for it in nfgj.get("items", []) or []:
            if not isinstance(it, dict):
                continue
            for k in ("max_amt", "min_amt", "peak"):
                it.pop(k, None)
            if isinstance(it.get("latest"), dict):
                it["latest"].pop("pct_std", None)

    # ETF 雷达：net.items 只保留 code/net_yi；etfs 去掉未用字段
    ef = data.get("etf_flow")
    if isinstance(ef, dict):
        net = ef.get("net")
        if isinstance(net, dict) and isinstance(net.get("items"), list):
            net["items"] = [{"code": x.get("code"), "net_yi": x.get("net_yi")}
                            for x in net["items"] if isinstance(x, dict)]
        for e in ef.get("etfs") or []:
            if isinstance(e, dict):
                e.pop("net_date", None)

    # 市场拥挤度 / 市值结构：ts_data 只保留图表实际用到的字段
    mc = data.get("market_crowding")
    if isinstance(mc, dict):
        for k in ("total_amount", "top5_amount"):
            mc.pop(k, None)
        cap = mc.get("cap")
        if isinstance(cap, dict) and isinstance(cap.get("ts_data"), list):
            keep = ("date", "hs300", "zz500", "small", "micro", "other", "bj",
                    "hs300_mv", "zz500_mv", "small_mv", "micro_mv", "other_mv", "bj_mv", "d_total_mv")
            cap["ts_data"] = [{k: p[k] for k in keep if k in p}
                              for p in cap["ts_data"] if isinstance(p, dict)]
        proxy = mc.get("proxy")
        if isinstance(proxy, dict) and isinstance(proxy.get("ts_data"), list):
            keep = ("date", "hs300", "zz500", "small", "micro", "other", "bj", "csi800",
                    "hs300_amt", "zz500_amt", "small_amt", "micro_amt", "other_amt", "bj_amt", "d_total_amt")
            proxy["ts_data"] = [{k: p[k] for k in keep if k in p}
                                for p in proxy["ts_data"] if isinstance(p, dict)]

    # 情绪与资金：margin_tracking 去掉未用的 mv；margin_cost 去掉未用说明
    sen = data.get("sentiment")
    if isinstance(sen, dict):
        mt = sen.get("margin_tracking")
        if isinstance(mt, dict) and isinstance(mt.get("ts_data"), list):
            keep = ("date", "ratio", "bal", "idx", "d_bal", "d20", "d60")
            mt["ts_data"] = [{k: p[k] for k in keep if k in p}
                             for p in mt["ts_data"] if isinstance(p, dict)]
        mcst = sen.get("margin_cost")
        if isinstance(mcst, dict):
            mcst.pop("liq_note", None)

    # 个股明细类：去掉未用的 prev_close
    for nm in ("weipan_cons", "st_board"):
        obj = data.get(nm)
        if isinstance(obj, dict) and isinstance(obj.get("list"), list):
            for r in obj["list"]:
                if isinstance(r, dict):
                    r.pop("prev_close", None)

    # 炸板/涨停池：去掉内部字段 _ltsz
    zb = data.get("zhaban")
    if isinstance(zb, dict):
        for k in ("list", "zt_list", "reseal"):
            for r in zb.get(k) or []:
                if isinstance(r, dict):
                    r.pop("_ltsz", None)


def build():
    if not os.path.exists(ANALYSIS_FILE):
        print(f"[WARN] analysis_result.json 不存在，跳过构建")
        return

    with open(ANALYSIS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    flow_file = os.path.join(DATA_DIR, "etf_flow_panels.json")
    if os.path.exists(flow_file):
        try:
            with open(flow_file, "r", encoding="utf-8") as f:
                data["etf_flow"] = json.load(f)
        except Exception as e:
            print(f"[WARN] 读取 etf_flow_panels.json 失败: {e}")

    try:
        _em = _build_etf_minute(data)
        if _em:
            data["etf_minute"] = _em
            print(f"[OK] ETF 分时数据: {len(_em['etfs'])} 只 × {len(_em['times'])} 分钟")
    except Exception as e:
        print(f"[WARN] 构建 etf_minute 失败: {e}")

    # 公网 nginx 只放行 analysis_trimmed.json：把前端原先单独 fetch 的静态 JSON 一并打包
    for fname, key in (
        ("st_board.json", "st_board"),
        ("zhaban.json", "zhaban"),
        ("breadth5.json", "breadth5"),
        ("ma60.json", "ma60"),
        ("weipan_changes.json", "weipan_changes"),
        ("st_changes.json", "st_changes"),
        ("limit_details.json", "limit_details"),
        ("weipan_cons.json", "weipan_cons"),
        ("star50_cons.json", "star50_cons"),
        ("bj50_cons_stocks.json", "bj50_cons_stocks"),
    ):
        fp = os.path.join(DATA_DIR, fname)
        if os.path.exists(fp):
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data[key] = json.load(f)
            except Exception as e:
                print(f"[WARN] 读取 {fname} 失败: {e}")

    # ma60 历史很长（6 口径 × 4 均线 × 3000+ 天），前端最多看 5 年（1210 点）：裁剪后再打包
    if isinstance(data.get("ma60"), dict):
        _m = data["ma60"]
        _m.pop("hist", None)
        _ma60_series = list((_m.get("mas") or {}).values())
        for _u in (_m.get("unis") or {}).values():
            _ma60_series.extend(((_u or {}).get("mas") or {}).values())
        _keep60 = 1220
        for _s in _ma60_series:
            if isinstance(_s, dict) and isinstance(_s.get("hist"), list) and len(_s["hist"]) > _keep60:
                _s["hist"] = _s["hist"][-_keep60:]

    _enrich_sw_tree(data)
    _enrich_sw_etf(data)

    # Trim time series
    for key in ["major_indices", "broad_indices", "style_indices", "industry_indices"]:
        for ind in data.get(key, []):
            ts = ind.get("ts_data", [])
            keep = 500 if key in ("major_indices", "broad_indices") else 60
            if len(ts) > keep:
                ind["ts_data"] = ts[-keep:]
    for entry in data.get("etf_valuation", []):
        ts = entry.get("ts_data", [])
        if len(ts) > 120:
            entry["ts_data"] = ts[-120:]

    # ETF 资金跟踪长序列：全部按日保留（不抽样）；剔除图表未用字段并轻度取整以控制体积
    _nfgj_keys = ("date", "pct", "idx_level", "amt_diff", "etf_mv_yi", "d20", "d60")
    _nfgj_dec = {"pct": 3, "idx_level": 2, "amt_diff": 2, "etf_mv_yi": 2, "d20": 4, "d60": 4}
    for item in (data.get("nfgj") or {}).get("items", []):
        ts = item.get("ts")
        if isinstance(ts, list) and ts:
            new_ts = []
            for p in ts:
                if not isinstance(p, dict):
                    continue
                q = {}
                for k in _nfgj_keys:
                    if k not in p:
                        continue
                    v = p[k]
                    if isinstance(v, float):
                        v = round(v, _nfgj_dec.get(k, 3))
                    q[k] = v
                new_ts.append(q)
            item["ts"] = new_ts
    proxy = (data.get("market_crowding") or {}).get("proxy")
    if isinstance(proxy, dict) and isinstance(proxy.get("ts_data"), list):
        proxy["ts_data"] = _sample_rows(proxy["ts_data"], 300)
    for item in (data.get("sentiment") or {}).values():
        if isinstance(item, dict) and isinstance(item.get("ts_data"), list):
            item["ts_data"] = _sample_rows(item["ts_data"], 300)

    _clean_payload(data)
    core_data = {k: v for k, v in data.items() if k not in EXT_KEYS}
    _mc = data.get("market_crowding")
    if isinstance(_mc, dict):
        core_data["market_crowding"] = {"latest_crowding": _mc.get("latest_crowding")}

    with open(TRIM_FILE, "w", encoding="utf-8") as f:
        json.dump(core_data, f, ensure_ascii=False)
    print(f"[OK] 精简版(首屏)已保存: {TRIM_FILE} ({os.path.getsize(TRIM_FILE)} bytes)")

    for part, keys in EXT_PARTS.items():
        part_data = {}
        for k in keys:
            if k not in data:
                continue
            part_data[k] = _ma60_compact(data[k]) if k == "ma60" else data[k]
        fp = os.path.join(DATA_DIR, f"analysis_trimmed_{part}.json")
        with open(fp, "w", encoding="utf-8") as f:
            json.dump(part_data, f, ensure_ascii=False)
        print(f"[OK] 扩展分片 {part}: {fp} ({os.path.getsize(fp)} bytes)")

    # 行业个股映射单独分片（公网按需 ?part=swmap 加载，供行业成分股弹窗使用）
    _swm = os.path.join(DATA_DIR, "sw_stock_map.json")
    if os.path.exists(_swm):
        try:
            _sd = json.load(open(_swm, encoding="utf-8"))
            if isinstance(_sd, dict) and _sd:
                with open(os.path.join(DATA_DIR, "analysis_trimmed_swmap.json"), "w", encoding="utf-8") as f:
                    json.dump(_sd, f, ensure_ascii=False)
                print(f"[OK] 行业个股映射分片: {len(_sd)} 只")
        except Exception as e:
            print(f"[WARN] 读取 sw_stock_map.json 失败: {e}")

    js_str = json.dumps(data, ensure_ascii=False)
    with open(JS_FILE, "w", encoding="utf-8") as f:
        f.write("window.__ANALYSIS_DATA__ = ")
        f.write(js_str)
        f.write(";\n")
    print(f"[OK] JS数据已保存: {JS_FILE}")


if __name__ == "__main__":
    build()
