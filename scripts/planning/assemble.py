"""结构化输出适配：groups JSON → final_plan（台账回查、折线配对、质量与预算）。

新方案统一由 enrich_plan 打 schema_version=2；历史文件只在读取时内存适配，不回写。
"""

from __future__ import annotations

import itertools
import json
import re
import sys
from datetime import datetime, timedelta

from .external import resolve_ref
from .geo import (SAME_PLACE_MAX_KM, SIGHTS_MAX_PER_DAY, km_between, open_path,
                  path_km, same_place, _num)
from .legs import leg_index, match_leg, split_leg_names
from .requirements import requirements_snapshot

# 时间线条目 source 的合法值。`metaso` 是旧产物/旧 prompt 的写法，读历史方案时照样认；
# 新核价写 `web_search`，避免把数据源写死成某一家服务商；`rail_12306` 是城际车次/票价实测。
SOURCE_LABELS = ("wiki", "amap", "metaso", "web_search", "rail_12306")

ALL_DAY_RE = re.compile(r"00:00\s*[-–~]\s*24:00")


def extract_json(text: str):
    """模型偶尔包 ```json 或前后带一句话：从第一个 { 或 [ 起做括号配对扫描。

    正常输出（含 clarify 的 needs/filled、策展的 selected/excluded、分天的 days）取
    **最早起点的那个完整 JSON 值**——与改动前行为一致，不能换成"扫描中第一个配对的"，
    否则外层被截断时 clarify 会先配出内层 needs 对象、丢掉 filled。
    输出被 max_tokens 截断时（成都真跑：策展 8 个 selected 加 40 条 excluded，末尾切在
    excluded 中间），外层对象配对不上：退回内层 selected 数组，或把能各自配对的
    {"candidate_id":...} 条目拼回 selected——那是模型真实做出的选择，别当解析失败丢掉。"""
    for start, open_ch in [(i, c) for i, c in enumerate(text or "") if c in "[{"]:
        close_ch = "]" if open_ch == "[" else "}"
        depth, in_str, esc = 0, False, False
        for j in range(start, len(text)):
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:j + 1])
                    except json.JSONDecodeError:
                        break
    # 外层一个都配对不上：截断输出的兜底。
    rows = re.findall(r'\{[^{}]*"candidate_id"\s*:\s*"[^"]+"[^{}]*\}', text or "")
    parsed = []
    for row in rows:
        try:
            parsed.append(json.loads(row))
        except json.JSONDecodeError:
            continue
    if parsed:
        return {"selected": parsed}
    return None


def extract_curation(text: str):
    """策展输出 → {"selected":[...]}。正常走 extract_json；被 max_tokens 截断时它可能配出
    内层的 selected 数组（外层对象配对不上），包回 dict——parse_curation 只认 dict。"""
    got = extract_json(text)
    if isinstance(got, list) and any(isinstance(r, dict) and "candidate_id" in r for r in got):
        return {"selected": [r for r in got if isinstance(r, dict)]}
    return got


def useful_hours(kind: str, value) -> str | None:
    """高德的 `business.opentime_week` 对景区给的是**大门口径**：天一阁实测是
    "周一至周日 00:00-24:00"，而 wiki 里记的馆内时间是 8:30 起（还带着"两说并存"的矛盾）。
    这种全天值摆在卡片上比不摆更容易骗人，所以景点/住宿一律当"没给"；
    街区、广场这类真全天开放的，模型会在 tip 里自己说清楚，不靠这个字段。"""
    text = str(value or "").strip()
    if not text:
        return None
    if kind in ("attraction", "hotel") and ALL_DAY_RE.search(text):
        return None
    return text


# 人均与"未实测"不能同时出现在一条卡片上：cost 里的数字要么就是从台账人均回填的、
# 要么就是模型照抄【POI】人均的，两种都是取到了的数据。宁波实测 3 条餐（阿娇 100、
# 意卡菲 85、南塘 100）都写着"人均参考未实测"，钱明明在场——那是 prompt 里"tip 写明
# 人均参考"被模型自行补的后半句。cost 为 null 时这句是真话，必须留着。
PEOPLE_UNVERIFIED_RE = re.compile(r"(人均[^，。；]{0,6}?)未实测")
PEOPLE_LABEL_RE = re.compile(r"(人均参考|人均)")
# "带数字"只认紧跟在"人均"后面那几个字里的数字，否则"人均参考，10:30 后好坐"
# 会因为句中有时间数字而被当成已经写全。
PEOPLE_WITH_NUM_RE = re.compile(r"(?:人均参考|人均)[^，。；]{0,4}?\d")


def normalize_people_tip(row: dict) -> None:
    """餐宿卡片上"人均"这句话必须带数字：模型要么写成"人均参考未实测"（钱明明在场），
    要么被规则逼成只剩"人均参考"四个字（宁波实测两家餐厅的正文就只剩标签，
    100 元与 80 元只藏在展开的详情里，看上去像数据缺失）。两种都由代码按 cost 归一。"""
    if row["cost"] is None or row["type"] not in ("meal", "hotel"):
        return
    money = f"人均参考 {int(round(row['cost']))} 元"
    tip = PEOPLE_UNVERIFIED_RE.sub(r"\1", str(row.get("tip") or "")).strip().strip("，。； ")
    if not tip:
        row["tip"] = money
    elif PEOPLE_WITH_NUM_RE.search(tip):
        row["tip"] = tip
    else:
        row["tip"] = PEOPLE_LABEL_RE.sub(money, tip, count=1)


def ledger_lookup(name: str, pois: dict) -> tuple[dict | None, bool]:
    """模型写的条目名回查高德台账，返回 (条目, 是否精确)。

    模糊匹配只在"唯一候选"时才认：绍兴那次实测，模型写"沈园"，台账里含"沈园"的有
    4 家"沈园堂"酒店加一个公交站，而真景点那条叫"沈氏园"（字面不含"沈园"）——
    按最长匹配就给了酒店的照片、坐标和 163 元人均。歧义时宁可让卡片空着，
    前端按 null 降级，也比渲染出一个错的地方强。
    """
    if not isinstance(name, str) or not name:
        return None, False
    if name in pois:
        return pois[name], True
    hits = [n for n in pois if name in n or n in name]
    return (pois[hits[0]], False) if len(hits) == 1 else (None, False)


def normalize_groups(got) -> list[dict]:
    """把模型输出归一成 [{day, theme, items[]}]。两种形态都要认：
    新 prompt 的 {"days":[{day,theme,items}]}，以及旧/偷懒的平铺数组。"""
    if isinstance(got, dict) and isinstance(got.get("days"), list):
        groups = []
        for i, d in enumerate(got["days"], start=1):
            if not isinstance(d, dict):
                continue
            day_no = d["day"] if isinstance(d.get("day"), int) else i
            items = [s for s in (d.get("items") or []) if isinstance(s, dict) and s.get("name")]
            for s in items:
                s.setdefault("day", day_no)
            if items:
                groups.append({"day": day_no, "theme": d.get("theme"), "items": items})
        return groups
    if isinstance(got, list):
        segs = [s for s in got if isinstance(s, dict) and s.get("name")]
        if not segs:
            return []
        days = sorted({s["day"] if isinstance(s.get("day"), int) else 1 for s in segs})
        return [{"day": d, "theme": None,
                 "items": [s for s in segs
                           if (s["day"] if isinstance(s.get("day"), int) else 1) == d]}
                for d in days]
    return []


def call_failures(ext: dict) -> list[dict]:
    """失败语义：哪条外部调用没成、为什么，原样带进 final_plan 给前端标出来，
    不静默吞。补查轮的结果也在 ext["results"] 里，所以这里天然是全量。"""
    return [{"tool": tool,
             # 紧凑分隔符 + 200 字上限：按 90 字硬切会把 args 的 JSON 字符串截成半截（实测），
             # 前端拿到的是坏 JSON，读不出参数。
             "args": json.dumps(args, ensure_ascii=False, separators=(",", ":"))[:200],
             "error_code": payload.get("error_code"),
             "error_msg": str(payload.get("error_msg") or "")[:140]}
            for tool, args, payload in ext["results"] if not payload.get("ok")]


def _evidence_row(ev: dict | None) -> dict | None:
    """price_evidence 落盘前归一成契约键：摘要统一放 snippet（≤240 字）。
    fact 命中路径用 text、空证据路径用 snippet，两条路必须出同一种形状，
    否则前端 `it.price_evidence.snippet` 对一半证据永远读到空。历史产物不回写。"""
    if not isinstance(ev, dict):
        return ev
    out = dict(ev)
    text = out.pop("text", None)
    if text and not out.get("snippet"):
        out["snippet"] = str(text)[:240]
    return out


def route_quality(rows: list[dict]) -> dict:
    """当天这一串点实走的直线距离，和它到最短开放路径的比值（折返比）。
    比值 >1.25 就写一句 route_note——它是验收指标，不做否决：纯按最短距离排会牺牲
    用餐与开放时间那几笔账。
    同地点先合并（相距 ≤200 m）：南塘老街在同一天里既是午餐又是一站，
    两条 0 km 边会把比值算虚。"""
    kept: list[dict] = []
    for r in rows:
        loc = r.get("location")
        if not loc:
            continue
        p = {"lon": loc.get("lng"), "lat": loc.get("lat")}
        if any(km_between(p, q) <= 0.2 for q in kept):
            continue
        kept.append(p)
    if len(kept) < 3:
        return {"route_km": round(sum(km_between(kept[i], kept[i + 1])
                                      for i in range(len(kept) - 1)), 1),
                "detour_ratio": None, "stops": len(kept)}
    idx = {str(i): p for i, p in enumerate(kept)}
    walked = path_km(list(idx), idx)
    # 分母取"端点自由的最短开放路径"（open_path 不给 start 时会试遍起点）。
    # 它仍是启发式下界，不是精确解——折返比只用来当验收指标，不当否决门。
    best = path_km(open_path(list(idx), idx), idx)
    ratio = round(walked / best, 2) if best > 0.05 else None
    note = (f"有折返：实走 {walked:.1f} km，最短可达 {best:.1f} km"
            if ratio and ratio > 1.25 else None)
    return {"route_km": round(walked, 1), "detour_ratio": ratio,
            "route_note": note, "stops": len(kept)}


def cap_day_sights(groups: list[dict], pois: dict) -> tuple[list[dict], list[tuple[int, str]]]:
    """终稿成形后把每天的景点数压回 SIGHTS_MAX_PER_DAY（餐饮、住宿、交通段不计）。
    prompt 里写了"每天 2~3 个景点"，上海实测模型仍在 day2 写了 5 个 attraction、
    当天折返比 1.94——代码给的【建议顺序】本来就 3 站，多出来的是模型自己加的，
    这条上限得由代码兜，不能只交给模型自觉。

    留哪几个按**当天这一串点的最短开放路径**选（组合数最多 C(9,3)=84，0 次外部调用）：
    第一版按"在建议链里 → 高德评分"留，实测反而把三天的折返比从 1.63/1.94/1.40 顶到
    1.89/2.04/1.92——模型多写的那几个往往是同一片区里的近邻，按评分删掉它们，
    留下的就是散落全城的高分锚点。路径等长时才比评分。
    解析不出坐标的条目不参与比距离（无从比起），但照样占名额。
    删掉的景点要把它两侧的交通段缝回相邻的两个留存点，
    并且这一步必须排在补腿之前：不这么做的话，删条目等于删折线
    （上海实测同一天在裁之前 4 条线、裁完只剩 2 条）。
    下限不在这里管：台账里根本没有的景点代码变不出来，只能由【建议顺序】那句提示交给模型。
    """
    dropped: list[tuple[int, str]] = []
    for g in groups:
        items = g["items"]
        sights = [it for it in items if (it.get("type") or "attraction") == "attraction"]
        if len(sights) <= SIGHTS_MAX_PER_DAY:
            continue
        named: dict[str, dict] = {}
        for it in sights:
            n = str(it.get("name") or "")
            coord = resolve_ref(n, pois)
            if not n or n in named or not coord:
                continue        # 解析不出坐标的条目留在候选里，不参与比距离（下面补回来）
            lon, lat = coord.split(",")
            named[n] = {"lon": lon, "lat": lat}
        unknown = [str(it.get("name") or "") for it in sights
                   if str(it.get("name") or "") not in named]

        def rating(n: str) -> float:
            poi, _exact = ledger_lookup(n, pois)
            return _num((poi or {}).get("rating")) or 0.0

        pool = list(named) + unknown
        best = None
        for combo in itertools.combinations(pool, SIGHTS_MAX_PER_DAY):
            known = [n for n in combo if n in named]
            # 比的是"这几个点走一遍要多少公里"，所以顺序由 open_path 现算：
            # 直接按模型写的先后累加会把同一组点算出不同的长度
            km = path_km(open_path(known, named), named) if len(known) > 1 else 0.0
            score = (len(combo) - len(known), round(km, 2), -sum(rating(n) for n in combo))
            if best is None or score < best[0]:
                best = (score, set(combo))
        keep = best[1] if best else {str(it.get("name") or "") for it in sights}
        gone = {str(it.get("name") or "") for it in sights if str(it.get("name") or "") not in keep}
        dropped += [(g["day"], n) for n in gone]

        def kept(it: dict) -> bool:
            name = str(it.get("name") or "")
            if (it.get("type") or "attraction") == "attraction":
                return name in keep
            # 交通段：两端之一是被删景点的，这条腿就没有落点，一起删
            if (it.get("type") or "") == "transit":
                return not any(same_place(e, n) for e in split_leg_names(it) for n in gone)
            return True

        # 删掉一个景点等于在它前后各断一条腿，中间就出现"甲 与 丙 相邻却没有腿"的空档。
        # 这里把相邻两个留下来的地点重新缝上一条 "甲→丙"：新缝的腿此刻还没测过，
        # 正因为这一步排在补腿之前，它马上会被补上 direction 请求。
        new_items: list[dict] = []
        prev: str | None = None
        leg_after_prev = True
        for it in items:
            if (it.get("type") or "") == "transit":
                if kept(it):
                    new_items.append(it)
                    leg_after_prev = True
                else:
                    leg_after_prev = False
                continue
            name = str(it.get("name") or "")
            if not kept(it):
                continue
            if prev is not None and not leg_after_prev:
                new_items.append({"type": "transit", "name": f"{prev}→{name}",
                                  "transport": "", "cost": None, "source": "none"})
            new_items.append(it)
            prev, leg_after_prev = name, True
        g["items"] = new_items
    return groups, dropped


def day_sights(rows: list[dict]) -> int:
    """当天真正排了几个景点：餐饮/住宿/交通不计，同一地点只算一个。
    验收"每天 2~3 站"必须按这个数，不能数条目：宁波实测 day1 六条里天一阁与月湖、
    老外滩各写了两遍，条数虚胖而真正走到的只有三站。"""
    kept: list[tuple[str, dict | None]] = []
    for r in rows:
        if r.get("type") != "attraction":
            continue
        name = str(r.get("name") or "")
        loc = r.get("location")
        p = {"lon": loc.get("lng"), "lat": loc.get("lat")} if loc else None
        if any(same_place(name, k) for k, _kp in kept):
            continue
        kept.append((name, p))
    return len(kept)


def weather_rows(ext: dict, start: str | None = None, end: str | None = None) -> tuple[list[dict], str]:
    for _tool, _args, payload in ext["results"]:
        if not payload.get("ok"):
            continue
        for fc in (payload.get("data") or {}).get("forecasts") or []:
            rows = [{"date": c.get("date"), "day": c.get("dayweather"),
                     "night": c.get("nightweather"),
                     "temp_range": f"{c.get('nighttemp')}~{c.get('daytemp')}℃",
                     # daypower 本身就是 "1-3" 这种区间，再拼 nightpower 会变成 "1-3-1-3级"。
                     "wind": (c.get("daypower") if c.get("daypower") == c.get("nightpower")
                              else f"{c.get('daypower')}-{c.get('nightpower')}") + "级"}
                    for c in fc.get("casts") or []]
            if rows:
                report_time = fc.get("reporttime")
                covered = [r for r in rows if (not start or r["date"] >= start) and (not end or r["date"] <= end)]
                dates = [r["date"] for r in rows]
                ext["weather_reference"] = {"dates": dates, "reporttime": report_time}
                if start and end and not covered:
                    return [], f"预报范围为 {dates[0]} 至 {dates[-1]}，未覆盖行程 {start} 至 {end}"
                if start and end and len(covered) < len(rows):
                    return covered, f"高德天气发布 {report_time}；只覆盖行程中的 {len(covered)} 天，其余日期未覆盖"
                return covered, f"高德天气预报，发布 {report_time}；按预报日期对应行程"
    return [], "未取得天气预报"


def planning_budget_limits(needs: dict[str, Any], pois: dict[str, dict],
                           selected: list[str], days: int,
                           tickets: float | None = None,
                           outbound_fare: float | None = None) -> dict[str, Any]:
    """只按已知费用预留；0 表示预算未知，不把未知住宿/返程当零元。

    门票小计与去程车票是**核价之后的真实金额**（tickets 由调用方按已选景点的实测票价汇总，
    无证据的景点不算 0 元，记进 ticket_unknown；去程票价来自 12306 的定价查询）。
    此前这里读台账的 ticket_price——那个键全仓库没有任何地方写入，小计恒为 0，
    限额形同虚设（2026-12-13 杭州实测人均上限 166.67，349 元的馆子照样被选）。"""
    budget = int(needs.get("budget_yuan") or 0)
    party = int(needs.get("party_size") or 1)
    ticket_unknown = [n for n in selected if n not in pois] if tickets is None else []
    tickets = 0.0 if tickets is None else float(tickets)
    fare = float(outbound_fare or 0)
    known = round(tickets * party + fare * party, 2)
    nights = max(0, days - 1)
    meals = max(0, days * 2)
    remainder = max(0, budget - known) if budget else 0
    meal_limit = remainder / max(1, meals * party) if budget else None
    hotel_limit = remainder / max(1, nights) * 0.65 if budget and nights else None
    return {"known_ticket_subtotal": round(tickets * party, 2),
            "known_outbound_fare": round(fare * party, 2),
            "party_size": party,
            "ticket_unknown": ticket_unknown,
            "meal_per_person_limit": round(meal_limit, 2) if meal_limit is not None else None,
            "hotel_per_night_limit": round(hotel_limit, 2) if hotel_limit is not None else None,
            "unknown_reservations_required": nights > 0 or bool(needs.get("intercity"))}


def build_plan_json(needs: dict, question: str, text: str, ext: dict, pages: list,
                    date_used: str, llm_calls: int, seconds: float,
                    thinking: str, quiet: bool, pre_trimmed: list | None = None,
                    rail: dict | None = None) -> dict:
    """pre_trimmed 是此前裁掉的景点；rail 是城际题的选班记录（sources.rail），审计据此要求
    城际行有 12306 实测班次——不传（legacy）时城际段只是信息条。"""
    plan_id = f"{datetime.now().strftime('%Y-%m-%dT%H-%M-%S')}_{needs.get('destination_city') or 'plan'}"
    got = extract_json(text)
    groups = normalize_groups(got)
    if not groups:
        return {"plan_id": plan_id, "question": question, "degraded": True,
                "markdown": text,
                "reason": "没给出可解析的 JSON，前端按 Markdown 原文渲染",
                "sources": {"wiki_pages": pages, "external_calls": ext["external_count"],
                            "llm_calls": llm_calls, "seconds": round(seconds, 1),
                            "failures": call_failures(ext)}}
    legs = leg_index(ext)
    claimed: set[tuple[str, str]] = set()   # 一条实测折线只能分给一段交通
    extra_llm = 0
    expected = int(needs.get("days") or 0)
    flat = [s for g in groups for s in g["items"]]
    if expected > 1 and len(groups) == 1 and len(flat) >= 8:
        # 题目要 N 天，模型却全塞进一天：补一轮 LLM 整理，而不是降级成单 day。
        from .legacy.draft import chunk_days
        try:
            groups, extra_llm = chunk_days(flat, needs, thinking, quiet)
        except Exception as exc:   # 补轮挂了不影响出方案，退回原分组
            groups, extra_llm = [{"day": 1, "theme": None, "items": flat}], 0
            print(f"    · 分块补轮失败，沿用原分组：{type(exc).__name__}: {exc}", file=sys.stderr)

    start = date_used
    # 每天景点数压回上限。正常路径这步在 run_plan 里、补腿之前就做了
    # （被删景点两侧新缝的腿要赶得上补测），这里再跑一遍是幂等的兜底：
    # 模型把 N 天全塞进一天时要先等 chunk_days 分完才知道每天几条，还有直接调用本函数的用法。
    groups, trimmed_local = cap_day_sights(groups, ext["pois"])
    trimmed = (pre_trimmed or []) + trimmed_local
    origin_token = ((needs.get("origin_city") or needs.get("origin") or "")
                    if needs.get("intercity") else "")[:2]
    out_days = []
    for d in groups:
        items = []
        for seg in d["items"]:
            src = str(seg.get("source") or "none")
            cost = _num(seg.get("cost"))
            row = {"type": seg.get("type") or "attraction", "name": seg["name"],
                   "start_time": seg.get("start_time"), "end_time": seg.get("end_time"),
                   "transport": seg.get("transport"), "cost": cost,
                   "tip": seg.get("tip"), "photo": None, "path": None,
                   "path_status": seg.get("path_status"),
                   # 证据键归一：extract_price_evidence 命中路径产出的 fact 用 text，
                   # 契约与前端读的是 snippet——不映射的话所有"查到价但歧义/待核实"的
                   # 证据文字都静默丢失（四城 15 条 ambiguous 证据在前端全空白）。
                   "price_evidence": _evidence_row(seg.get("price_evidence")),
                   "price_source": seg.get("price_source"),
                   "requires_budget_check": bool(seg.get("requires_budget_check")),
                   "location": None, "rating": None, "open_time": None,
                   # 12306 给出车次、时刻与票价的城际行同样是实测数据；只拿到班次没拿到价时仍待核实。
                   "verified": src in ("wiki", "amap") or (src == "rail_12306" and cost is not None),
                   "source": src if src in SOURCE_LABELS else "none"}
            # 交通段不做 POI 台账回查：它的 name 是"甲→乙"，模糊匹配会命中终点，
            # 于是给一张交通卡片贴上终点的照片与开放时间。地理信息由 path 承担。
            if row["type"] == "transit":
                poi, exact = None, False
            else:
                poi, exact = ledger_lookup(row["name"], ext["pois"])
            if poi:
                row["location"] = {"lng": float(poi["lon"]), "lat": float(poi["lat"])}
                row["rating"] = _num(poi.get("rating"))
                row["open_time"] = useful_hours(row["type"], poi.get("opentime"))
                # 照片只在精确命中时给：卡片上贴错地方的图比空白更糟（前端按 null 降级）。
                row["photo"] = poi.get("photo") if exact else None
                # business.cost 对餐饮/住宿是人均消费（能用），对景点是游客综合消费（不能用）；
                # 沈园那次就是被这条回填塞进过 163 元，票价一律只认模型从摘要里取到的。
                if (exact and row["cost"] is None and row["type"] in ("meal", "hotel")
                        and _num(poi.get("price") or poi.get("cost")) is not None):
                    row["cost"] = _num(poi.get("price") or poi.get("cost"))
                    row["source"], row["verified"] = "amap_poi", True
                elif src == "wiki":
                    row["source"], row["verified"] = "wiki+amap", True
            leg = match_leg(row["name"], legs, ext["pois"], claimed) if row["type"] == "transit" else None
            if leg:
                claimed.add((leg["a_coord"], leg["b_coord"]))
                row["path"] = leg["path"]
                row["verified"] = True
                row["source"] = "amap_direction"
                if row["cost"] is None and leg["fee"] is not None:
                    row["cost"] = leg["fee"]
            if row["type"] == "transit":
                # 前端要分得开"这条没测到"和"城际段本来就不实测折线"，
                # 否则用户看到的都是"路线待实测"，以为又是连线丢了。
                row["path_status"] = (seg.get("path_status") or
                                      "measured" if leg else
                                      "cross_city" if origin_token and origin_token in row["name"]
                                      else "missing")
            normalize_people_tip(row)
            items.append(row)
        date = (datetime.strptime(start, "%Y-%m-%d") + timedelta(days=d["day"] - 1)).strftime("%Y-%m-%d")
        out_days.append({"day": d["day"], "date": date, "theme": d.get("theme"),
                         "timeline": items, "sights": day_sights(items),
                         **route_quality(items)})

    # 天气按实际行程日期过滤：要等 out_days 落定才知道最后一天是哪天，
    # 放在建 out_days 之前会读到未赋值变量。
    forecast, weather_note = weather_rows(ext, date_used,
                                          out_days[-1]["date"] if out_days else date_used)
    raw_plan = {
        "plan_id": plan_id,
        "question": question,
        "destination": needs.get("destination_city"),
        "origin": needs.get("origin"),
        "days_count": len(out_days),
        "requested_days": int(needs.get("days") or len(out_days)),
        "requirements": requirements_snapshot({**needs, "start_date": start}),
        "quality_basis": "stored_requirements",
        "start_date": start,
        "end_date": out_days[-1]["date"],
        "budget_yuan": needs.get("budget_yuan") or 0,
        "party_size": int(needs.get("party_size") or 1),
        "weather_forecast": forecast,
        "weather_note": weather_note,
        "sources": {"wiki_pages": pages, "external_calls": ext["external_count"],
                    "llm_calls": llm_calls + extra_llm, "seconds": round(seconds, 1),
                    "failures": call_failures(ext),
                    "weather_reference": ext.get("weather_reference") or {},
                    # 裁掉的景点要留在产物里：前端与复盘都要能看出"模型写了 5 个、按每天 3 个的上限删了 2 个"，
                    # 而不是以为方案本来就只有 3 个。
                    "sight_trim": [{"day": d, "name": n} for d, n in trimmed]},
        "days": out_days,
        "degraded": False,
    }
    if rail:
        # 城际题的选班记录：审计看到它才要求城际行有实测班次（没排上就报 intercity_schedule_unverified）。
        raw_plan["sources"]["rail"] = rail
    from .budget import enrich_plan
    # 新契约只扩展交付字段，旧 timeline/地图契约不变；历史文件不被回写。
    return enrich_plan(raw_plan)
