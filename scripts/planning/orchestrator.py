"""v2 受控专家编排：一次小策展 LLM + 确定性分天/餐宿/排程/核价/补腿。

复用 planning 包内的共享内核（geo/external/legs/assemble），不启动额外线程或 MCP。
城际题的首日与返程由 12306 的真实车次时刻驱动（见 rail 模块），不再用固定时长。
"""

from __future__ import annotations

import copy
import json
import os
import time
from datetime import datetime, timedelta
from typing import Any

from .assemble import build_plan_json, extract_curation, extract_json, planning_budget_limits
from .audit import minutes
from .evidence import (extract_hotel_prices_llm, extract_intercity_evidence,
                       extract_price_evidence, hotel_klook_query, price_evidence)
from .experts import (CURATOR_PROMPT, NEARBY_HOTEL_KM, NEARBY_MEAL_KM, curator_view,
                      deterministic_day_items, hospitality_for_day, parse_curation,
                      preference_coverage, repair_day_hospitality)
from .external import LODGING_TYPECODE, NEARBY_RADIUS_M, POI_SHOW_FIELDS, collect_pois, resolve_ref
from .geo import km_between, lodging_center
from .legs import leg_index
from .llm import llm
from .introductions import collect_wiki_sources, generate_introductions
from .quality import correct_item_types, repair_opening
from .requirements import preserve_core_preferences
from .routing import order_selected
from . import rail
from .schedule import adjacent_leg_requests, fill_transit, hub_leg_requests, is_rail, schedule_day
from .tools import run_calls


def _split_glued(item: dict[str, Any], ext: dict[str, Any]) -> dict[str, Any] | None:
    """粘连名（"杭州→苏州→留园"）：城际只覆盖前两段，余下是本地首段，拆成独立条目交给补腿——
    否则本地段挂着 cross_city 永远测不到、价也入不了账。curated 自己写不出这种名字，
    留着是防手改过的草稿；测得到的到站接驳会取代拆出来的这条占位段。"""
    parts = item["name"].split("→")
    if len(parts) <= 2:
        return None
    item["name"] = "→".join(parts[:2])
    if not (resolve_ref(parts[1], ext["pois"]) and resolve_ref(parts[-1], ext["pois"])):
        return None
    return {"name": "→".join(parts[1:]), "type": "transit",
            "start_time": None, "end_time": None, "transport": "", "cost": None,
            "tip": "", "source": "none", "path_status": "missing"}


def _args_key(args: dict) -> str:
    return json.dumps(args, ensure_ascii=False, sort_keys=True)


def run_curated_plan(*, needs: dict[str, Any], question: str, ext: dict[str, Any],
                     pages: list[str], start_date: str, thinking: str,
                     quiet: bool, max_external: int, mark) -> dict[str, Any]:
    """一次小策展 LLM + 确定性餐宿/排程；最终仍走统一 final_plan 适配器。"""
    started = time.perf_counter()
    needs = preserve_core_preferences(needs, question)
    needs["start_date"] = start_date
    city = needs["destination_city"]
    origin = needs.get("origin_city") or needs.get("origin") or ""
    intercity = bool(needs.get("intercity"))

    def day_date(day: int) -> str:
        return (datetime.strptime(start_date, "%Y-%m-%d")
                + timedelta(days=day - 1)).strftime("%Y-%m-%d")

    # 城际取数（12306 候选与定价、车站检索）走独立额度，同补腿。它们排在核价之前发生，
    # 计进 max_external 的话每查一个车站就少核一家门票——所以结果立刻进台账，数量等核价发完再记。
    rail_log: list[tuple[str, dict]] = []

    def rail_run(calls: list[tuple[str, dict]]) -> list:
        results = run_calls(calls, quiet)
        ext["results"] += results
        rail_log.extend(calls)
        return results

    view = curator_view(needs, ext["pois"])
    llm_result = llm([{"role": "system", "content": CURATOR_PROMPT},
                      {"role": "user", "content": view}],
                     max_tokens=1000, thinking=thinking)
    if os.getenv("TRAVEL_DEBUG_CURATION"):
        # 排障产物：策展的输入与原始输出落 .cache/，真跑出问题时不用重跑就能看模型答了什么。
        from pathlib import Path
        Path(".cache").mkdir(exist_ok=True)
        Path(".cache/curation_view.json").write_text(view, encoding="utf-8")
        Path(".cache/curation_raw.txt").write_text(llm_result.get("text") or "", encoding="utf-8")
    selected, warnings = parse_curation(extract_curation(llm_result["text"]), ext["pois"], needs,
                                        max_count=max(3 * int(needs.get("days") or 1), 1))
    mark(f"C 景点策展    LLM {llm_result['seconds']:.1f}s，有效候选 {len(selected)} 个")
    if not selected:
        raise ValueError("景点策展没有返回任何有效候选；不使用虚构地点兜底")

    suggestion = order_selected(selected, ext["pois"], int(needs.get("days") or 1),
                                ext.get("adcode"))
    # 去程：让真实车次决定首日从哪一片、几点开始游览。拿不到候选时一切照旧（09:00 起排、班次待核实）。
    outbound = rail.plan_outbound(suggestion, ext, needs, start_date, rail_run) if intercity else None
    arrival = None
    if outbound and outbound.get("train"):
        begin = minutes(outbound["start"])
        arrival = {"start": begin, "shape": rail.arrival_shape(begin)}
        line = (f"C 城际排程    去程 {outbound['train']} {outbound['depart']}–{outbound['arrive']}"
                f" 到{outbound['alight_station']}，{outbound['start']} 开始游览")
        if outbound.get("first_stop"):
            line += f"（首站 {outbound['first_stop']}，接驳 {outbound.get('transfer_minutes') or '未实测'} 分钟）"
        mark(line)
    if intercity:
        warnings += rail.notes(outbound)
    # 去程票价立刻查一次（12306 按"具体车站 + 车次"定价）：预算是"已知门票 + 已知去程车票"
    # 的余额，等返程选完再查的话，选餐宿时的限额里就没有这笔钱。
    outbound_price: dict[str, Any] | None = None
    if outbound and outbound.get("train"):
        args = {"from_city": outbound["board_station"], "to_city": outbound["alight_station"],
                "date": start_date, "train": outbound["train"]}
        payload = rail._payload(rail_run([("get_train_ticket", args)]), args)
        outbound_price = payload or None
        if outbound_price and outbound_price.get("value") is not None:
            outbound = {**outbound, "fare": outbound_price["value"],
                        "seat_label": outbound_price.get("seat_label")}
    groups = []
    extra_calls: list[tuple[str, dict]] = []
    wanted: dict[tuple[str, str], dict] = {}
    total_days = len(suggestion["days"])

    def day_entry(index: int, names: list[str]) -> str | None:
        """到达日以下车站为进入点挑餐宿：到得晚先吃饭，或者当天已经排不下景点。"""
        if index == 0 and outbound and outbound.get("hub") and (
                not names or (arrival and arrival["shape"]["lunch_first"])):
            return outbound["hub"]
        return None

    def fit_shape(index: int, hospitality: dict[str, str | None]) -> dict[str, str | None]:
        """到达日排不上的那一餐不排（14:00 后到不吃午饭，20:00 后到连晚饭也不排）。"""
        shape = arrival["shape"] if (arrival and index == 0) else None
        return {k: v for k, v in hospitality.items() if shape is None or shape.get(k, True)}

    # 核价顺序（2026-12-19 第二批）：**景点核价排在选餐宿之前**。景点集合在 order_selected /
    # plan_outbound 之后已经定了，等 groups 建好再核价的话，限额里就没有真实门票小计——
    # 之前 planning_budget_limits 读的是全仓库没人写入的 ticket_price，小计恒为 0。
    # 酒店核价位置不变（每晚一家，要等选完才知道是哪家）；就近补查排在核价之后，
    # 跟它共用 max_external，先给核价留够额度，剩下的才能用于周边搜。
    sights = list(dict.fromkeys(n for d in suggestion["days"] for n in d["names"] if n in ext["pois"]))
    # 每家酒店至多两路检索（Klook 定向 + 全名通用兜底），给就近补查留出核价额度。
    pricing_reserve = len(sights) + 2 * max(0, total_days - 1)
    # 已选点才有核价必要：景点票价不能用 POI 人均消费推断。
    # size=8：千帆前 3 条常被旅行社软文占满，百科/官网的"门票 免费"页排在第 4 位开外
    # （七里山塘实测 size=3 全软文、size=8 第 4 条就是免费词条）；top_k 只改返回条数，不多花调用。
    sight_pricing = [("qianfan_web_search", {"q": f"{city} {name} 门票 官方 价格", "size": 8})
                     for name in sights]
    pricing_calls: list[tuple[str, dict]] = []
    sight_room = (max(0, max_external - ext["external_count"]) if max_external else len(sight_pricing))
    if sight_pricing and sight_room:
        sent = sight_pricing[:sight_room]
        results = run_calls(sent, quiet)
        ext["results"] += results
        ext["external_count"] += len(results)
        pricing_calls += sent
        mark(f"D 景点核价    已选 {len(sent)} 个景点的票价现查")

    def sight_ticket(name: str) -> float | None:
        fact = extract_price_evidence(name, "attraction", ext["results"])
        return fact.get("value") if fact.get("value") is not None and fact.get("match_status") == "matched" else None

    known_tickets = {n: sight_ticket(n) for n in sights}
    planning_budget = planning_budget_limits(needs, ext["pois"], selected, int(needs.get("days") or 1),
                                             tickets=sum(v for v in known_tickets.values() if v is not None),
                                             outbound_fare=(outbound or {}).get("fare"))
    planning_budget["ticket_unknown"] = [n for n, v in known_tickets.items() if v is None]

    def nearby(day_no: int, types: str, center: dict | None) -> None:
        """围绕锚点补一次类型周边搜（至多 8 条）。全城检索的餐饮扎堆在市中心：12-08 四城
        台账里餐饮只有 10 家左右，武汉两餐离当天景点 8.4 km。以前只在"一家都没有"时才搜，
        候选都在几公里外就没人管。同一个中心、同一类型只搜一次。"""
        key = (types, center["coord"] if center else "")
        if center and key not in wanted:
            extra_calls.append(("get_amap_poi_search", {
                "types": types, "location": center["coord"], "radius": NEARBY_RADIUS_M,
                "offset": 8, "show_fields": POI_SHOW_FIELDS}))
            wanted[key] = {"day": day_no, "types": types, "location": center["coord"]}

    def too_far(poi: dict | None, anchors: list[dict], limit_km: float) -> bool:
        return not poi or min(km_between(poi, a) for a in anchors) > limit_km

    for index, day in enumerate(suggestion["days"]):
        names = day["names"]
        entry = day_entry(index, names)
        hospitality, _notes = hospitality_for_day(names, ext["pois"], km_between, entry=entry)
        hospitality = fit_shape(index, hospitality)
        if not names:
            continue
        anchors = [ext["pois"][n] for n in names] + ([ext["pois"][entry]] if entry else [])
        center = {"coord": lodging_center(ext["pois"], names)}      # 当天景点的中心点
        for slot in ("lunch", "dinner"):
            if slot in hospitality and too_far(ext["pois"].get(hospitality[slot] or ""),
                                               anchors, NEARBY_MEAL_KM):
                nearby(day["day"], "050000", center)
        # 住宿按"当天末站 → 酒店 → 次日首站"的绕行判断，围绕次日首站搜（第二天是从酒店出发的）
        if index < total_days - 1:
            hotel = ext["pois"].get(hospitality.get("hotel") or "")
            following = suggestion["days"][index + 1]["names"]
            detour = (km_between(ext["pois"][names[-1]], hotel) + km_between(hotel, ext["pois"][following[0]])
                      if hotel and following else None)
            if detour is None or detour > NEARBY_HOTEL_KM:
                nearby(day["day"], LODGING_TYPECODE,
                       ext["pois"][following[0]] if following else ext["pois"][names[-1]])
    room = (max(0, max_external - ext["external_count"] - pricing_reserve)
            if max_external else len(extra_calls))
    extra_calls = extra_calls[:room]
    # 落产物的是真正发出去的那几条；额度不够没发的不能记成"查过"。
    nearby_log = [row for key, row in wanted.items()
                  if any(a.get("types") == key[0] and a.get("location") == key[1] for _t, a in extra_calls)]
    if extra_calls:
        results = run_calls(extra_calls, quiet)
        ext["results"] += results
        ext["external_count"] += len(results)
        collect_pois(results, ext["pois"], city)
        mark(f"E 动线餐宿    周边补查 {len(results)} 次")
    used_hospitality: set[str] = set()
    last_hotel: str | None = None       # 酒店连续性：优先沿用前一晚那家，除非它离次日首站明显更远
    for index, day in enumerate(suggestion["days"]):
        names = day["names"]
        hospitality, notes = hospitality_for_day(
            names, ext["pois"], km_between,
            next_day=suggestion["days"][index + 1]["names"] if index + 1 < total_days else None,
            used_brands=used_hospitality, core_food_preferences=needs.get("core_food_preferences") or [],
            price_limits={"lunch": planning_budget["meal_per_person_limit"],
                          "dinner": planning_budget["meal_per_person_limit"],
                          "hotel": planning_budget["hotel_per_night_limit"]},
            entry=day_entry(index, names),
            prefer_local_cuisine=bool(needs.get("prefer_local_cuisine")),
            previous_hotel=last_hotel)
        last_hotel = hospitality.get("hotel") or last_hotel
        hospitality = fit_shape(index, hospitality)
        warnings += [f"day{day['day']} {n}" for n in notes]
        groups.append({"day": day["day"], "theme": "、".join(needs.get("themes") or []) or "城市游览",
                       "items": deterministic_day_items(day, names, ext["pois"], hospitality,
                                                       intercity, index == 0, index == total_days - 1,
                                                       origin, city,
                                                       {"start": arrival["start"],
                                                        "lunch_first": arrival["shape"]["lunch_first"]}
                                                       if (arrival and index == 0) else None)})
    groups = [g for g in groups if g["items"]]
    if not groups:
        # 策展只选了一个候选、又被去程预裁裁光时，整天都是空的。不能往下走：
        # rail_items/fill_transit 都需要至少一天有内容，硬拼会 IndexError。
        # 如实降级：没有可执行的真实行程，不用餐饮住宿硬凑。
        return {"plan_id": f"{datetime.now().strftime('%Y-%m-%dT%H-%M-%S')}_{city or 'plan'}",
                "question": question, "degraded": True,
                "markdown": "策展与到达日裁剪之后没有任何可排的真实景点，未生成行程。",
                "reason": "有效候选不足或到达过晚，分天结果为空",
                "sources": {"wiki_pages": pages, "external_calls": ext["external_count"],
                            "llm_calls": 1, "seconds": round(time.perf_counter() - started, 1),
                            "curation_warnings": warnings,
                            "routing": {k: v for k, v in suggestion.items() if k != "days"}}}
    for day in groups:
        rebuilt = []
        for item in day["items"]:
            extra = _split_glued(item, ext)
            rebuilt.append(item)
            if extra:
                rebuilt.append(extra)
        day["items"] = rebuilt
    # 去程的班次与时刻先写到达行（票价稍后与其余核价一起查）：营业冲突的替换要按真实到达时刻判断。
    for direction, _day, item in rail.rail_items(groups):
        if direction == "outbound":
            rail.apply_rail(item, outbound)
    warnings += correct_item_types(groups, ext["pois"])
    repairs = repair_opening(groups, ext["pois"], core_food_preferences=needs.get("core_food_preferences") or [],
                             notes=warnings)
    repairs += repair_day_hospitality(groups, ext["pois"], needs.get("core_food_preferences") or [])
    for x in suggestion.get("insufficient_days", []):
        late = "首日到达较晚，" if x.get("reason") == "late_arrival" else ""
        warnings.append(f"{late}day{x['day']} 仅 {x['available']} 个真实景点，未达到每日 {x['minimum']} 个的目标")
    # 酒店核价位置不变：每晚一家，选完才知道是哪家。景点核价已在选餐宿之前发完（见上）。
    # 同一酒店多晚沿用只查一次；每家发 Klook 定向（索引摘要直接带"¥ xxx 每晚"）与全名通用两路。
    hotel_names = list(dict.fromkeys(item["name"] for day in groups for item in day["items"]
                                     if item["type"] == "hotel"))
    hotel_pricing: list[tuple[str, dict]] = []
    klook_queries = [("qianfan_web_search", {"q": hotel_klook_query(n, city), "size": 8})
                     for n in hotel_names]
    general_queries = [("qianfan_web_search", {"q": f"{n} {city} 每晚 房价", "size": 8})
                       for n in hotel_names]
    # Klook 定向排在前面：max_external 吃紧时优先保证每家酒店都至少查到 Klook 这一路。
    hotel_pricing = klook_queries + general_queries
    remaining = max(0, max_external - ext["external_count"]) if max_external else len(hotel_pricing)
    sent_hotel_pricing = hotel_pricing[:remaining] if remaining else []
    if sent_hotel_pricing:
        results = run_calls(sent_hotel_pricing, quiet)
        ext["results"] += results
        ext["external_count"] += len(results)
    pricing = list(pricing_calls) + sent_hotel_pricing
    if pricing:
        ext["gap_asks"] = [{"tool": t, "args": a} for t, a in pricing]
    ext["external_count"] += len(rail_log)
    for day in groups:
        for item in day["items"]:
            if item["type"] in ("attraction", "hotel") and item.get("cost") is None:
                fact = extract_price_evidence(item["name"], item["type"], ext["results"], city)
                item["price_evidence"] = fact
                item["requires_budget_check"] = True
                if fact.get("value") is not None and fact.get("match_status") == "matched":
                    item["cost"] = fact["value"]
                    item["source"] = "web_search"
                    item["price_source"] = fact.get("price_source") or "qianfan"
                    item["requires_budget_check"] = False
    # 规则与 Klook 都没拿到房价的，批量交给 LLM 从候选页摘要里提取，再由代码逐条复核同店与口径。
    unresolved_hotels = list(dict.fromkeys(
        item["name"] for day in groups for item in day["items"]
        if item["type"] == "hotel" and item.get("cost") is None))
    hotel_llm_report: dict[str, Any] = {"requested": len(unresolved_hotels), "llm_calls": 0,
                                       "matched": [], "unresolved": unresolved_hotels}
    if unresolved_hotels:
        facts, hotel_llm_report = extract_hotel_prices_llm(
            unresolved_hotels, ext["results"], city, thinking=thinking, llm_call=llm)
        for day in groups:
            for item in day["items"]:
                if item["type"] == "hotel" and item.get("cost") is None:
                    fact = facts.get(item["name"])
                    if fact:
                        item["cost"] = fact["value"]
                        item["source"] = "web_search"
                        item["price_source"] = "qianfan_llm"
                        item["requires_budget_check"] = False
                        item["price_evidence"] = price_evidence(fact, query=fact.get("query") or "")
        if hotel_llm_report.get("warning"):
            warnings.append(hotel_llm_report["warning"])
        mark(f"D 住宿核价    LLM 兜底 {hotel_llm_report['llm_calls']} 次，"
             f"命中 {len(hotel_llm_report['matched'])}/{len(unresolved_hotels)} 家")
    for day in groups:
        for item in day["items"]:
            if is_rail(item) and "→" in item["name"]:
                left, right = item["name"].split("→", 1)
                fact = extract_intercity_evidence(left, right, ext["results"])
                item["price_evidence"] = fact
                item["requires_budget_check"] = True
                if fact.get("value") is not None and fact.get("match_status") == "matched":
                    item["cost"] = fact["value"]
                    item["price_source"] = "qianfan"
                    item["requires_budget_check"] = False
    # 城际票价：网页搜索对"X到Y 高铁 二等座"基本只回巴士新闻与票价政策（四城 8 条城际段 0 可靠取价），
    # 12306 一条链路同时给车次、时刻与票价；失败就保留上面的网页证据与待核实状态。
    topup, truncated_legs = adjacent_leg_requests(groups, ext["pois"], ext.get("adcode"), city)
    # 到站 → 首条本地条目的接驳：目标是行程里真正排在那里的条目（到得晚先吃饭时是餐厅），
    # 不一定是选班时量的"离到站最近的景点"。
    hub_in = None
    if outbound and outbound.get("hub"):
        first_local = next((i for i in groups[0]["items"] if i["type"] != "transit"), None)
        if first_local and first_local["name"] in ext["pois"]:
            hub_in = rail.hub_leg(groups[0]["day"], outbound["hub"], first_local["name"], ext["pois"])
    hub_calls = hub_leg_requests([(h["from"], h["to"]) for h in (hub_in,) if h],
                                 ext["pois"], ext.get("adcode"), city, leg_index(ext))
    if topup or hub_calls:
        results = run_calls(topup + hub_calls, quiet)
        ext["results"] += results
        ext["external_count"] += len(results)
    legs = leg_index(ext)
    # 返程：末日先按实测腿预排一遍，拿到"最后一项的真实结束时刻"再选班次。
    # 以前用草稿时间 +60 分钟，而草稿是 09:00 起排的初值，晚饭何时结束它并不知道。
    back, hub_out = None, None
    tail = groups[-1]
    if intercity and tail["items"] and is_rail(tail["items"][-1]):
        probe = copy.deepcopy(tail)    # fill_transit 不幂等，预排只能在副本上做
        fill_transit([probe], legs, truncated_legs, hub_in=hub_in if tail is groups[0] else None)
        schedule_day(probe, legs)
        stops = [i for i in probe["items"] if i["type"] != "transit" and minutes(i.get("end_time")) is not None]
        if stops:
            back = rail.choose_return(minutes(stops[-1]["end_time"]), stops[-1]["name"],
                                      ext, needs, day_date(tail["day"]), rail_run)
    # 返程选班时实测的"末站 → 上车站"接驳要进时间线：leg_index 是快照，得重取。
    legs = leg_index(ext)
    # 选定的两班按"具体车站 + 车次"定价：城市级查询的同一班车会按乘车区间拆成多行，价格要对应到这一段。
    # 去程的价在选餐宿之前就查过了（限额要用它），这里直接复用，不重复烧一次 12306。
    price_calls = []
    wanted: dict[str, tuple[dict, dict, dict | None]] = {}
    for direction, day_no, item in rail.rail_items(groups):
        info = outbound if direction == "outbound" else back
        if not (info and info.get("train")):
            continue
        if direction == "outbound" and outbound_price is not None:
            wanted[direction] = (item, info, None)      # 已查过，直接复用
            continue
        args = {"from_city": info["board_station"], "to_city": info["alight_station"],
                "date": day_date(day_no), "train": info["train"]}
        price_calls.append(("get_train_ticket", args))
        wanted[direction] = (item, info, args)
    priced = {_args_key(a): p for _t, a, p in (rail_run(price_calls) if price_calls else [])}
    for direction, (item, info, args) in wanted.items():
        if direction == "outbound" and outbound_price is not None:
            rail.apply_rail(item, info, outbound_price)
            continue
        payload = priced.get(_args_key(args))
        rail.apply_rail(item, info, payload.get("data") if payload and payload.get("ok") else None)
    if back and back.get("train"):
        mark(f"F 城际排程    返程 {back['train']} {back['depart']} 发车（{back['board_station']}），"
             f"末站 {back['activity_end']} 结束，赴站 "
             f"{back.get('transfer_minutes') or '按固定余量估'} 分钟"
             + ("" if back.get("feasible", True) else "，赶不上"))
        if back.get("hub") and back.get("transfer_minutes"):
            hub_out = rail.hub_leg(tail["day"], back["from_stop"], back["hub"], ext["pois"])
    fill_transit(groups, legs, truncated_legs, hub_in=hub_in, hub_out=hub_out)
    for day in groups:
        schedule_day(day, legs)
    coverage = preference_coverage(groups, needs.get("core_food_preferences") or [])
    final = json.dumps({"days": groups}, ensure_ascii=False)
    mark(f"F 路线与校验  补腿 {len(topup) + len(hub_calls)} 条，时间修复 {len(repairs)} 处")
    # 选班的依据留在产物里：候选、接驳分钟数、首日为什么换片区/裁景点，复盘直接看它，不靠重跑。
    # 它得赶在 build_plan_json 之前交给适配器：那里的统一审计据此要求城际行有实测班次
    # （legacy 的城际段只是信息条，不传也就不要求）。
    rail_info = {"outbound": outbound, "return": back} if intercity else None
    plan = build_plan_json(needs, question, final, ext, pages, start_date,
                           1 + hotel_llm_report.get("llm_calls", 0), time.perf_counter() - started,
                           thinking, quiet, rail=rail_info)
    plan["sources"]["hotel_price_llm"] = hotel_llm_report
    plan["sources"]["agent_runs"] = [{"agent": "AttractionCurator", "selected": len(selected),
                                      "seconds": llm_result["seconds"]}]
    plan["requirement_coverage"] = coverage
    plan["sources"]["routing"] = {k: v for k, v in suggestion.items() if k != "days"}
    plan["sources"]["planning_budget"] = planning_budget
    plan["sources"]["leg_topup"] = {"requested": len(topup) + len(hub_calls), "truncated": truncated_legs}
    # 就近补查发了哪些、围绕哪个点：判断"为什么选了这家店"直接看它，不靠重跑。
    plan["sources"]["nearby_searches"] = nearby_log
    for day in plan.get("days", []):
        for item in day["timeline"]:
            if item["type"] == "attraction":
                item["tip"] = ""
                item["intro_source"] = None
                item["price_source"] = "qianfan" if item.get("source") == "web_search" else None
    final_names = list(dict.fromkeys(item["name"] for day in groups for item in day["items"]
                                     if item["type"] == "attraction"))
    intro_sources = collect_wiki_sources(final_names, pages)
    intros, intro_report = generate_introductions(final_names, pages, thinking=thinking,
                                                  sources=intro_sources)
    for day in plan.get("days", []):
        for item in day["timeline"]:
            if item["type"] != "attraction":
                continue
            item["tip"] = intros.get(item["name"], "")
            item["intro_source"] = intro_sources.get(item["name"], {}).get("path")
            if item["intro_source"]:
                item["source"] = "wiki"
    plan["sources"]["introductions"] = intro_report
    if intro_report.get("warning"):
        warnings.append(intro_report["warning"])
    if intros:
        mark(f"C 景点介绍   参考 wiki 生成 {len(intros)} 段")
    # 核价查询真正发出去的清单要留在产物里：判断"没查 / 查不到"直接看这份，
    # 不靠重跑。与 legacy 的 sources.gap_asks 同一口径（工具 + 参数截 160 字）。
    ext["gap_asks"] = (ext.get("gap_asks") or []) + [{"tool": t, "args": a} for t, a in rail_log]
    if ext["gap_asks"]:
        plan["sources"]["gap_asks"] = [
            {"tool": g["tool"], "args": json.dumps(g["args"], ensure_ascii=False)[:160]}
            for g in ext["gap_asks"]]
    plan["sources"]["repairs"] = repairs
    plan["sources"]["curation_warnings"] = warnings
    plan["edit_candidates"] = [{"candidate_id": name, "name": name,
        "type": ("meal" if str(p.get("type") or "").startswith("餐饮服务") else
                 "hotel" if str(p.get("type") or "").startswith("住宿服务") else "attraction"),
        "location": {"lng": float(p["lon"]), "lat": float(p["lat"])},
        "rating": p.get("rating"), "open_time": p.get("opentime"),
        "photo": p.get("photo"), "cost": p.get("price"), "source": "amap"}
        for name, p in ext["pois"].items()
        if str(p.get("type") or "").split(";")[0] in ("餐饮服务", "住宿服务", "风景名胜", "科教文化")]
    if plan.get("quality") is not None:
        # build_plan_json 已在带上 requirement_coverage 后做统一最终审计。
        plan["quality"]["feasible"] = not any(i["severity"] == "error" for i in plan["quality"]["issues"])
        plan["degraded"] = not plan["quality"]["feasible"]
    return plan
