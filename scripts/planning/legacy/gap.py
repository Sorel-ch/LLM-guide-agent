"""legacy 阶段 D：补查轮（代码算必查缺口 + 模型递清单，合并后执行）。

POI/天气 → 路段 → 网页搜索 的分批只是坐标解析依赖，不是校验。
"""

from __future__ import annotations

import json
import re
from datetime import datetime

from ..assemble import extract_json, ledger_lookup, normalize_groups
from ..external import POI_SHOW_FIELDS, collect_pois, resolve_ref
from ..llm import llm
from ..runtime import travel_mcp
from ..tools import run_calls

# 补查轮里模型爱加引号的数字参数，按工具列出只修类型（不做范围夹取）。
NUMERIC_ARGS = {"get_amap_poi_search": ("offset", "page", "radius"),
                "get_amap_direction": ("strategy", "cartype", "nightflag", "alternative_route"),
                "qianfan_web_search": ("size",)}

SYSTEM_GAP = (
    "你只做缺口清单，不要改方案、不要解释。给你【题目】【已有数据】【初稿】，"
    "找出初稿里明显单薄或缺数据的地方，按 JSON 输出：\n"
    '{"asks":[{"tool":"get_amap_poi_search|get_amap_direction|get_amap_weather|'
    'qianfan_web_search","args":{...},"why":"缺什么"}]}\n'
    "args 的键名必须照抄工具签名，写错就整条作废：\n"
    "  get_amap_poi_search: keywords, city, offset, show_fields\n"
    "  get_amap_direction: origin, destination, mode(walking|transit|driving), city1, city2"
    "（city1/city2 只认 adcode 如 510100，写城市名会整条失败；不知道就别写，管线会补）\n"
    "  get_amap_weather: city(adcode), extensions\n"
    "  qianfan_web_search: q, size, recency（问题放 q，不要写 query；recency 可选 week/month/semiyear/year）\n"
    "优先补金额最大的那几笔缺口（城际车票、门票、当日住宿）。"
    "如果下面给了【代码已经排进队列的缺口】，那些我们已经在查了，不要重复列，"
    "你只补自己判断出来的其它缺口。"
    "没有值得补的就输出 {\"asks\":[]}。只输出 JSON。"
)


def gap_calls(asks: list) -> tuple[list, list[str]]:
    """原样接收清单：tool 与 args 不做校验、不夹取，只剔掉结构坏掉和重复的条目。
    坐标不核对台账：模型给什么坐标就往高德发什么，地名端点留给下面的批次解析。"""
    out: list[tuple[str, dict]] = []
    notes: list[str] = []
    for item in asks or []:
        if not isinstance(item, dict) or not item.get("tool"):
            continue
        tool = str(item["tool"])
        # 只做"函数存在"的防御（防整跑崩溃），不是白名单：四个之外的工具照样执行。
        if not callable(getattr(travel_mcp, tool, None)):
            notes.append(f"工具不存在，丢弃：{tool!r}")
            continue
        args = item.get("args")
        if not isinstance(args, dict):
            args = {}
        # 网页搜索的参数名是 q，模型按直觉写 query（秘塔时期实测一轮 4 条全因此作废）。
        if tool in ("qianfan_web_search", "metaso_web_search") and "q" not in args and args.get("query"):
            args = {**args, "q": args.pop("query")}
        # 数字参数模型常写成字符串（"size":"5"），工具内部拿它跟 int 比大小就 TypeError，
        # 一条本来有效的补查就这么丢了。这里只修类型，不做白名单与夹取。
        for key in NUMERIC_ARGS.get(tool, ()):
            v = args.get(key)
            if isinstance(v, str) and v.strip().lstrip("-").isdigit():
                args = {**args, key: int(v.strip())}
        key = json.dumps(args, sort_keys=True, ensure_ascii=False)
        if any(json.dumps(a, sort_keys=True, ensure_ascii=False) == key for _, a in out):
            continue
        out.append((tool, args))
    return out, notes


def draft_items(draft: str) -> list[dict]:
    """把初稿拆成条目。JSON 模式直接解析；Markdown 模式按"HH:MM-HH:MM 名称 | 交通 | 花费"切行。
    只用来算缺口，解析不出来就返回空，补查轮退回原来的纯模型判断。"""
    got = extract_json(draft)
    if isinstance(got, dict) or isinstance(got, list):
        items = []
        for g in normalize_groups(got):
            for seg in g["items"]:
                items.append({"type": str(seg.get("type") or "attraction"),
                              "name": str(seg.get("name") or "")})
        return items
    items = []
    for line in draft.splitlines():
        m = re.match(r"^\s*\d{1,2}:\d{2}\s*[-–~]\s*\d{1,2}:\d{2}\s+(.+)$", line)
        if not m:
            continue
        parts = [p.strip() for p in m.group(1).split("|")]
        if not parts or not parts[0]:
            continue
        name = parts[0]
        kind = "transit" if "→" in name else "attraction"
        items.append({"type": kind, "name": name})
    return items


def forced_gap_asks(draft: str, pois: dict, city: str, year: str, cap: int = 8) -> list[dict]:
    """代码算出"初稿里哪些条目没坐标、哪些没价格"，直接排进补查队列。

    补查轮原先完全由模型自由发挥，它看不到"哪几条 cost 是 null"，
    于是宁波那题的宁波罗城（票价）与望江宾馆（房价）双双留成待核实——**是没查，不是查不到**。
    景点票价与住宿房价高德都不给（v5 无票价字段、住宿 business.cost 实测全空），只能走网页。
    """
    asks: list[dict] = []
    seen: set[str] = set()
    for it in draft_items(draft):
        name, kind = it["name"], it["type"]
        if kind == "transit" or not name or name in seen:
            continue
        seen.add(name)
        poi, _exact = ledger_lookup(name, pois)
        if poi is None:
            asks.append({"tool": "get_amap_poi_search", "why": f"初稿用到「{name}」但台账里没有，缺坐标",
                         "args": {"keywords": name, "city": city, "offset": 3,
                                  "show_fields": POI_SHOW_FIELDS}})
            continue
        has_price = poi.get("price") or poi.get("cost")
        if kind == "attraction" and not has_price:
            asks.append({"tool": "qianfan_web_search", "why": f"「{name}」门票价高德不给，要现查网页",
                         "args": {"q": f"{name} 门票 价格 {year}", "size": 5}})
        elif kind == "hotel" and not has_price:
            asks.append({"tool": "qianfan_web_search", "why": f"「{name}」房价高德 business.cost 为空，要现查",
                         "args": {"q": f"{city} {name} 一晚 房价 {year}", "size": 5}})
        elif kind == "meal" and not has_price:
            asks.append({"tool": "qianfan_web_search", "why": f"「{name}」人均没给，补一次网页",
                         "args": {"q": f"{name} 人均 消费 {city}", "size": 5}})
        if len(asks) >= cap:
            break
    return asks


def gap_round(context: str, question: str, pois: dict, city: str, adcode: str | None,
              limit: int, thinking: str, quiet: bool, draft: str = "") -> dict:
    """一轮补查：代码先算出必查缺口，LLM 再补它自己的判断，合并后原样执行，
    按 POI/天气 → 路段 → 网页搜索 分三小批，让路段能用上同批里刚补查到的坐标（成都实测：一起发就解析不到坐标）。
    limit<=0 表示不限条数，>0 只截清单长度（代码算出的缺口优先占额度）。
    asks 为空时一次外部调用都不发。
    """
    forced = forced_gap_asks(draft, pois, city, str(datetime.now().year)) if draft else []
    gap_note = ("\n\n【代码已经排进队列的缺口，不要再重复列】\n"
                + "\n".join(f"  - {a['why']}" for a in forced) if forced else "")
    res = llm(
        [{"role": "system", "content": SYSTEM_GAP},
         {"role": "user", "content": f"【题目】{question}\n\n{context}\n\n"
                                     f"【已有数据（地名 | 坐标）】direction 可引用这些地名：\n"
                                     + "\n".join(f"  {n} | {p['coord']}" for n, p in list(pois.items())[:40])
                                     + gap_note}],
        max_tokens=700,
        thinking=thinking,
    )
    m = re.search(r"\{.*\}", res["text"], re.S)
    try:
        asks = json.loads(m.group(0)).get("asks") if m else None
    except json.JSONDecodeError:
        asks = None
    if not isinstance(asks, list):
        asks = []
    if limit and limit > 0:
        asks = asks[:max(0, limit - len(forced))]
    calls, notes = gap_calls(forced + asks)

    results: list = []
    first = [c for c in calls if c[0] in ("get_amap_poi_search", "get_amap_weather")]
    results += run_calls(first, quiet)
    collect_pois(results, pois, city)          # 新补查到的 POI 进台账，供下面的路段解析

    second = []
    by_coord = {p["coord"]: p for p in pois.values()}
    for tool, args in calls:
        if tool != "get_amap_direction":
            continue
        a = dict(args)
        o = resolve_ref(str(a.get("origin") or ""), pois)
        d = resolve_ref(str(a.get("destination") or ""), pois)
        if not o or not d:
            miss = a.get("origin") if not o else a.get("destination")
            notes.append(f"路段端点“{miss}”补查后仍解析不到坐标，丢弃这条路段")
            continue
        a["origin"], a["destination"] = o, d
        # transit 的 city1/city2 要的是**城市编码**（传"成都"会被高德判 INVALID_PARAMS，实测），
        # 端点坐标能回查到台账就用自己的 adcode，否则用本次已经探到的城市 adcode。
        if str(a.get("mode") or "") == "transit":
            for k, ref in (("city1", o), ("city2", d)):
                if not a.get(k):
                    a[k] = (by_coord.get(ref) or {}).get("adcode") or adcode or city
        second.append((tool, a))
    results += run_calls(second, quiet)

    third = [c for c in calls if c[0] in ("qianfan_web_search", "metaso_web_search")]
    results += run_calls(third, quiet)

    return {"llm": res, "asks": asks, "forced": len(forced),
            "calls": calls, "notes": notes, "results": results}
