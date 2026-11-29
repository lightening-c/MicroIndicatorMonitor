# -*- coding: utf-8 -*-
"""行业 ETF 映射：按基金简称关键词归入申万行业。

输出 data/etf_industry.json：
  {"updated","date","total","matched","nodes":{行业代码:{"list":[...]}}}

匹配规则：
- 取基金简称中「ETF」之前的部分，避开「中银证券」等管理人名称造成的误匹配；
- 关键词按长度倒序匹配，先命中者优先（如「绿色电力」先于「电力」）；
- 跟踪港股/海外指数的 ETF 不计入申万行业。
用法：python src/fetch_etf_industry.py
"""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import akshare as ak

from paths import DATA_DIR

OUT = os.path.join(DATA_DIR, "etf_industry.json")
TREE = os.path.join(DATA_DIR, "sw_tree.json")

# 关键词 → 申万行业名（候选按优先级排列，取第一个存在的层级名称）
KEYWORDS = [
    ("半导体材料设备", ["半导体"]),
    ("半导体设备", ["半导体设备"]),
    ("半导体材料", ["半导体材料"]),
    ("半导体", ["半导体"]),
    ("芯片", ["半导体"]),
    ("集成电路", ["半导体"]),
    ("消费电子", ["消费电子"]),
    ("印制电路", ["印制电路板"]),
    ("被动元件", ["被动元件"]),
    ("光学元件", ["光学元件"]),
    ("面板", ["面板"]),
    ("光模块", ["通信设备"]),
    ("光通信", ["通信设备"]),
    ("通信", ["通信"]),
    ("5G", ["通信"]),
    ("软件", ["软件开发"]),
    ("云计算", ["计算机"]),
    ("人工智能", ["计算机"]),
    ("大数据", ["计算机"]),
    ("信创", ["计算机"]),
    ("网络安全", ["计算机"]),
    ("金融科技", ["计算机"]),
    ("计算机", ["计算机"]),
    ("游戏", ["游戏Ⅱ"]),
    ("影视", ["影视院线"]),
    ("传媒", ["传媒"]),
    ("光伏", ["光伏设备"]),
    ("风电", ["风电设备"]),
    ("储能", ["电力设备"]),
    ("锂电池", ["电池"]),
    ("锂电", ["电池"]),
    ("电池", ["电池"]),
    ("新能源汽车", ["电力设备"]),
    ("新能源车", ["电力设备"]),
    ("智能电网", ["电网设备"]),
    ("电网", ["电网设备"]),
    ("新能源", ["电力设备"]),
    ("电力设备", ["电力设备"]),
    ("军工", ["国防军工"]),
    ("国防", ["国防军工"]),
    ("航空航天", ["国防军工"]),
    ("通用航空", ["航空装备Ⅱ"]),
    ("航空", ["航空装备Ⅱ"]),
    ("机器人", ["机器人"]),
    ("工程机械", ["工程机械"]),
    ("机械", ["机械设备"]),
    ("智能汽车", ["汽车"]),
    ("汽车零部件", ["汽车零部件"]),
    ("汽车", ["汽车"]),
    ("创新药", ["医药生物"]),
    ("生物医药", ["医药生物"]),
    ("生物科技", ["医药生物"]),
    ("医疗器械", ["医疗器械"]),
    ("医疗", ["医药生物"]),
    ("医药", ["医药生物"]),
    ("中药", ["中药Ⅱ"]),
    ("疫苗", ["生物制品"]),
    ("食品饮料", ["食品饮料"]),
    ("白酒", ["白酒Ⅱ"]),
    ("酒", ["白酒Ⅱ"]),
    ("食品", ["食品加工"]),
    ("家用电器", ["家用电器"]),
    ("家电", ["家用电器"]),
    ("农业", ["农林牧渔"]),
    ("农牧", ["农林牧渔"]),
    ("养殖", ["养殖业"]),
    ("畜牧", ["养殖业"]),
    ("种业", ["种植业"]),
    ("银行", ["银行"]),
    ("证券保险", ["非银金融"]),
    ("证券", ["证券Ⅱ"]),
    ("券商", ["证券Ⅱ"]),
    ("保险", ["保险Ⅱ"]),
    ("非银", ["非银金融"]),
    ("房地产", ["房地产"]),
    ("地产", ["房地产"]),
    ("基建", ["建筑装饰"]),
    ("建材", ["建筑材料"]),
    ("建筑", ["建筑装饰"]),
    ("工业有色", ["有色金属"]),
    ("有色", ["有色金属"]),
    ("黄金股", ["黄金"]),
    ("稀土", ["稀土"]),
    ("煤炭", ["煤炭"]),
    ("石油", ["石油石化"]),
    ("石化", ["石油石化"]),
    ("化工", ["基础化工"]),
    ("钢铁", ["钢铁"]),
    ("绿色电力", ["电力"]),
    ("电力", ["电力"]),
    ("公用事业", ["公用事业"]),
    ("交通运输", ["交通运输"]),
    ("交运", ["交通运输"]),
    ("物流", ["物流"]),
    ("航运", ["航运港口"]),
    ("港口", ["航运港口"]),
    ("零售", ["商贸零售"]),
    ("电商", ["商贸零售"]),
    ("旅游", ["社会服务"]),
    ("酒店", ["社会服务"]),
    ("教育", ["教育"]),
    ("纺织", ["纺织服饰"]),
    ("服装", ["纺织服饰"]),
    ("轻工", ["轻工制造"]),
    ("造纸", ["轻工制造"]),
    ("美容", ["美容护理"]),
    ("化妆品", ["美容护理"]),
    ("环保", ["环保"]),
    ("电子", ["电子"]),
]
KEYWORDS.sort(key=lambda kv: -len(kv[0]))

# 跨境/QDII 等不归入 A 股申万行业
EXCLUDE = ("港股", "恒生", "纳斯达克", "标普", "日经", "德国", "法国", "美国", "中概", "海外", "亚太")


def _log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def _load_tree():
    with open(TREE, "r", encoding="utf-8") as f:
        t = json.load(f)
    by_level = {k: {x["name"]: x for x in t.get(k, [])} for k in ("l1", "l2", "l3")}
    for x in t.get("l2", []):
        x["_l1"] = x.get("parent")
    for x in t.get("l3", []):
        x["_l2"] = x.get("parent")
        x["_l1"] = by_level["l2"].get(x.get("parent"), {}).get("parent")
    return t, by_level


def _resolve(names, by_level):
    for name in names:
        for lv in ("l3", "l2", "l1"):
            n = by_level[lv].get(name)
            if n:
                return lv, n
    return None, None


def _base_name(name):
    s = str(name)
    i = s.find("ETF")
    return s[:i] if i > 0 else s


def _num(r, k, scale=1.0):
    try:
        v = float(r[k]) / scale
        return None if v != v else v  # NaN check
    except Exception:
        return None


def main():
    if not os.path.exists(TREE):
        _log("[SKIP] 缺少 sw_tree.json，先运行 fetch_sw_tree.py")
        return 1
    tree, by_level = _load_tree()
    try:
        d = ak.fund_etf_spot_em()
    except Exception as e:
        _log(f"[WARN] ETF 快照失败 {type(e).__name__}，保留旧文件")
        return 0
    _log(f"ETF 快照 {len(d)} 只")

    all_nodes = {}
    for lv in ("l1", "l2", "l3"):
        for x in tree.get(lv, []):
            all_nodes[x["code"]] = []

    matched = 0
    for _, r in d.iterrows():
        base = _base_name(r.get("名称"))
        if any(k in base for k in EXCLUDE):
            continue
        hit = None
        for kw, cands in KEYWORDS:
            if kw in base:
                hit = _resolve(cands, by_level)
                break
        if not hit or not hit[1]:
            continue
        lv, node = hit
        item = {
            "code": str(r.get("代码")),
            "name": str(r.get("名称")),
            "price": _num(r, "最新价"),
            "chg": _num(r, "涨跌幅"),
            "amount_yi": _num(r, "成交额", 1e8),
            "mv_yi": _num(r, "总市值", 1e8),
        }
        codes = []
        if lv == "l3":
            codes = [node["code"]]
            l2 = by_level["l2"].get(node.get("parent"))
            if l2:
                codes.append(l2["code"])
                l1 = by_level["l1"].get(l2.get("parent"))
                if l1:
                    codes.append(l1["code"])
        elif lv == "l2":
            codes = [node["code"]]
            l1 = by_level["l1"].get(node.get("parent"))
            if l1:
                codes.append(l1["code"])
        else:
            codes = [node["code"]]
        for c in codes:
            all_nodes.setdefault(c, []).append(item)
        matched += 1

    for lst in all_nodes.values():
        lst.sort(key=lambda x: -(x.get("mv_yi") or 0))

    dates = d["数据日期"].astype(str) if "数据日期" in d.columns else None
    date = dates.max() if dates is not None and len(dates) else tree.get("trade_date", "")
    payload = {
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "date": date,
        "total": int(len(d)),
        "matched": matched,
        "nodes": {k: {"list": v} for k, v in all_nodes.items() if v},
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, allow_nan=False)
    _log(f"已保存 {OUT}（匹配 {matched}/{len(d)} 只，覆盖 {len(payload['nodes'])} 个行业节点）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
