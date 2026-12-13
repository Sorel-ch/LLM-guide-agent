"""v2 受控专家编排：一次小策展 LLM + 确定性分天/餐宿/排程/核价/补腿。

复用 planning 包内的共享内核（geo/external/legs/assemble），不启动额外线程或 MCP。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Any

from .assemble import build_plan_json, extract_json, planning_budget_limits
from .evidence import extract_intercity_evidence, extract_price_evidence
from .experts import (CURATOR_PROMPT, curator_view, deterministic_day_items,
                      hospitality_for_day, parse_curation, preference_coverage, repair_day_hospitality)
from .external import POI_SHOW_FIELDS, collect_pois, resolve_ref
from .geo import km_between
from .legs import leg_index
from .llm import llm
from .introductions import collect_wiki_sources, generate_introductions
from .quality import correct_item_types, repair_opening
from .requirements import preserve_core_preferences
from .routing import order_selected
from .schedule import adjacent_leg_requests, fill_transit, schedule_day
from .tools import run_calls


def run_curated_plan(*, needs: dict[str, Any], question: str, ext: dict[str, Any],
                     pages: list[str], start_date: str, thinking: str,
                     quiet: bool, max_external: int, mark) -> dict[str, Any]:
    """一次小策展 LLM + 确定性餐宿/排程；最终仍走统一 final_plan 适配器。"""
    started = time.perf_counter()
    needs = preserve_core_preferences(needs, question)
    needs["start_date"] = start_date
    view = curator_view(needs, ext["pois"])
    llm_result = llm([{"role": "system", "content": CURATOR_PROMPT},
                      {"role": "user", "content": view}],
                     max_tokens=1000, thinking=thinking)
    selected, warnings = parse_curation(extract_json(llm_result["text"]), ext["pois"], needs,
                                        max_count=max(3 * int(needs.get("days") or 1), 1))
    mark(f"C 景点策展    LLM {llm_result['seconds']:.1f}s，有效候选 {len(selected)} 个")
    if not selected:
        raise ValueError("景点策展没有返回任何有效候选；不使用虚构地点兜底")

    suggestion = order_selected(selected, ext["pois"], int(needs.get("days") or 1),
                                ext.get("adcode"))
    groups = []
    extra_calls = []
    for index, day in enumerate(suggestion["days"]):
        names = day["names"]
        hospitality = hospitality_for_day(names, ext["pois"], km_between)
        # 全程只有全城候选时，围绕当日末站补一次有限周边搜；不重复全城扫店。
        if names and (not hospitality["lunch"] or not hospitality["dinner"]
                      or (index < len(suggestion["days"]) - 1 and not hospitality["hotel"])):
            anchor = ext["pois"][names[-1]]
            extra_calls.append(("get_amap_poi_search", {
                "types": "050000|100000", "location": anchor["coord"], "radius": 2000,
                "offset": 8, "show_fields": POI_SHOW_FIELDS}))
    remaining = max(0, max_external - ext["external_count"]) if max_external else len(extra_calls)
    if extra_calls and remaining:
        results = run_calls(extra_calls[:remaining], quiet)
        ext["results"] += results
        ext["external_count"] += len(results)
        collect_pois(results, ext["pois"], needs["destination_city"])
        mark(f"E 动线餐宿    周边补查 {len(results)} 次")
    used_hospitality: set[str] = set()
    planning_budget = planning_budget_limits(needs, ext["pois"], selected, int(needs.get("days") or 1))
    for index, day in enumerate(suggestion["days"]):
        names = day["names"]
        hospitality = hospitality_for_day(
            names, ext["pois"], km_between,
            next_day=suggestion["days"][index + 1]["names"] if index + 1 < len(suggestion["days"]) else None,
            used_brands=used_hospitality, core_food_preferences=needs.get("core_food_preferences") or [],
            price_limits={"lunch": planning_budget["meal_per_person_limit"],
                          "dinner": planning_budget["meal_per_person_limit"],
                          "hotel": planning_budget["hotel_per_night_limit"]})
        groups.append({"day": day["day"], "theme": "、".join(needs.get("themes") or []) or "城市游览",
                       "items": deterministic_day_items(day, names, ext["pois"], hospitality,
                                                       bool(needs.get("intercity")), index == 0,
                                                       index == len(suggestion["days"]) - 1,
                                                       needs.get("origin_city") or needs.get("origin") or "",
                                                       needs["destination_city"])})
    groups = [g for g in groups if g["items"]]
    warnings += correct_item_types(groups, ext["pois"])
    repairs = repair_opening(groups, ext["pois"], core_food_preferences=needs.get("core_food_preferences") or [])
    repairs += repair_day_hospitality(groups, ext["pois"], needs.get("core_food_preferences") or [])
    for x in suggestion.get("insufficient_days", []):
        warnings.append(f"day{x['day']} 仅 {x['available']} 个真实景点，未达到每日 {x['minimum']} 个的目标")
    # 已选点才有核价必要：景点票价与酒店房价不能用 POI 人均消费推断。
    # size=8：千帆前 3 条常被旅行社软文占满，百科/官网的"门票 免费"页排在第 4 位开外
    # （七里山塘实测 size=3 全软文、size=8 第 4 条就是免费词条）；top_k 只改返回条数，不多花调用。
    pricing = []
    for name in list(dict.fromkeys(item["name"] for day in groups for item in day["items"]
                                   if item["type"] == "attraction")):
        pricing.append(("qianfan_web_search", {"q": f"{needs['destination_city']} {name} 门票 官方 价格", "size": 8}))
    for day in groups:
        for item in day["items"]:
            if item["type"] == "hotel":
                pricing.append(("qianfan_web_search", {"q": f"{item['name']} {needs['destination_city']} 每晚 房价", "size": 8}))
    remaining = max(0, max_external - ext["external_count"]) if max_external else len(pricing)
    if pricing and remaining:
        results = run_calls(pricing[:remaining], quiet)
        ext["results"] += results
        ext["external_count"] += len(results)
        ext["gap_asks"] = [{"tool": t, "args": a} for t, a in pricing[:remaining]]
    for day in groups:
        for item in day["items"]:
            if item["type"] in ("attraction", "hotel") and item.get("cost") is None:
                fact = extract_price_evidence(item["name"], item["type"], ext["results"])
                item["price_evidence"] = fact
                item["requires_budget_check"] = True
                if fact.get("value") is not None and fact.get("match_status") == "matched":
                    item["cost"] = fact["value"]
                    item["source"] = "web_search"
                    item["price_source"] = "qianfan"
                    item["requires_budget_check"] = False
            if item["type"] == "transit" and item.get("path_status") == "cross_city":
                origin = needs.get("origin_city") or needs.get("origin") or ""
                city = needs["destination_city"]
                left, right = item["name"].split("→", 1)
                fact = extract_intercity_evidence(left, right, ext["results"])
                item["price_evidence"] = fact
                item["requires_budget_check"] = True
                if fact.get("value") is not None and fact.get("match_status") == "matched":
                    item["cost"] = fact["value"]
                    item["price_source"] = "qianfan"
                    item["requires_budget_check"] = False
    # 城际段实测：12306 网页端接口给车次/发到时刻/席别票价（2026-12-13 起）。
    # 网页搜索对"X到Y 高铁 二等座"基本只回巴士新闻与票价政策，四城 8 条城际段 0 可靠取价；
    # 12306 一次链路同时补上车次、时刻与价格。走独立额度（同补腿），失败降级保留网页证据。
    rail_calls = []
    rail_items = []
    for day in groups:
        day_date = (datetime.strptime(start_date, "%Y-%m-%d")
                    + timedelta(days=day["day"] - 1)).strftime("%Y-%m-%d")
        rebuilt = []
        for item in day["items"]:
            if item["type"] == "transit" and item.get("path_status") == "cross_city" and "→" in item["name"]:
                parts = item["name"].split("→")
                # 粘连名（"杭州→苏州→留园"）：城际只覆盖前两段，余下是本地首段，
                # 拆成独立条目交给补腿——否则本地段挂着 cross_city 永远测不到、价也入不了账。
                # 不能边遍历边 insert：新条目会被同一轮 for 再处理一次。
                if len(parts) > 2:
                    item["name"] = "→".join(parts[:2])
                    rebuilt.append(item)
                    local_name = "→".join(parts[1:])
                    if resolve_ref(parts[1], ext["pois"]) and resolve_ref(parts[-1], ext["pois"]):
                        rebuilt.append({"name": local_name, "type": "transit",
                                        "start_time": None, "end_time": None,
                                        "transport": "", "cost": None, "tip": "",
                                        "source": "none", "path_status": "missing"})
                    left, right = parts[0], parts[1]
                    rail_calls.append(("get_train_ticket",
                                       {"from_city": left, "to_city": right, "date": day_date}))
                    rail_items.append(item)
                    continue
                left, right = item["name"].split("→", 1)
                args = {"from_city": left, "to_city": right, "date": day_date}
                if item is not day["items"][0]:
                    # 返程：当天最后一个非交通条目的结束时刻 + 60 分钟赴站缓冲之后发车。
                    # 草稿时间是排程初值：晚餐被排程钳到 17:00 起（schedule_day 同口径），
                    # 这里不钳的话返程会按草稿 15:30 选班次，真实晚饭 18:25 结束就赶不上了。
                    ends = []
                    dinner_seen = False
                    for x in day["items"]:
                        if x["type"] == "transit" or not x.get("end_time"):
                            continue
                        h, _, m = str(x["end_time"]).partition(":")
                        if not (h.isdigit() and m.isdigit()):
                            continue
                        t = int(h) * 60 + int(m)
                        if x["type"] == "meal":
                            t = max(t, (18 * 60 if dinner_seen else 12 * 60 + 30))
                            dinner_seen = True
                        ends.append(t)
                    if ends:
                        buf = max(ends) + 60
                        args["depart_after"] = f"{buf // 60:02d}:{buf % 60:02d}"
                rail_calls.append(("get_train_ticket", args))
                rail_items.append(item)
            rebuilt.append(item)
        day["items"] = rebuilt
    if rail_calls:
        rail_results = run_calls(rail_calls, quiet)
        ext["results"] += rail_results
        ext["external_count"] += len(rail_results)
        ext["gap_asks"] = (ext.get("gap_asks") or []) + [{"tool": t, "args": a} for t, a in rail_calls]
        for item, (_t, _a, payload) in zip(rail_items, rail_results):
            data = payload.get("data") or {}
            if not payload.get("ok") or data.get("value") is None:
                continue    # 超预售期/风控/无车次：保留原有网页证据与待核实状态
            item["cost"] = data["value"]
            item["start_time"] = data.get("depart")
            item["end_time"] = data.get("arrive")
            item["transport"] = (f"{data['train']} {data.get('from_station','')}→{data.get('to_station','')} "
                                 f"{data.get('depart')}–{data.get('arrive')}（{data.get('duration')}）"
                                 f" {data.get('seat_label','二等座')}")
            item["source"] = "rail_12306"
            item["price_source"] = "12306"
            item["requires_budget_check"] = False
            item["price_evidence"] = {
                "query": f"12306 {data.get('from')}→{data.get('to')} {data.get('date')}",
                "title": f"{data['train']} {data.get('depart')}–{data.get('arrive')}",
                "snippet": (f"{data.get('presale_note','')}；{data.get('seat_label')} {data['value']} 元，"
                            f"全部席别 {json.dumps(data.get('prices') or {}, ensure_ascii=False)}；"
                            f"当日同向车次 {data.get('train_count')} 班"),
                "scope": "person", "value": data["value"], "match_status": "matched",
                "url": "https://kyfw.12306.cn/otn/leftTicket/init",
                "date": data.get("date"),
            }
    topup, truncated_legs = adjacent_leg_requests(groups, ext["pois"], ext.get("adcode"), needs["destination_city"])
    if topup:
        results = run_calls(topup, quiet)
        ext["results"] += results
        ext["external_count"] += len(topup)
    legs = leg_index(ext)
    fill_transit(groups, legs, truncated_legs)
    for day in groups:
        schedule_day(day, legs)
    coverage = preference_coverage(groups, needs.get("core_food_preferences") or [])
    final = json.dumps({"days": groups}, ensure_ascii=False)
    mark(f"F 路线与校验  补腿 {len(topup)} 条，时间修复 {len(repairs)} 处")
    plan = build_plan_json(needs, question, final, ext, pages, start_date,
                           1, time.perf_counter() - started,
                           thinking, quiet)
    plan["sources"]["agent_runs"] = [{"agent": "AttractionCurator", "selected": len(selected),
                                      "seconds": llm_result["seconds"]}]
    plan["requirement_coverage"] = coverage
    plan["sources"]["routing"] = {k: v for k, v in suggestion.items() if k != "days"}
    plan["sources"]["planning_budget"] = planning_budget
    plan["sources"]["leg_topup"] = {"requested": len(topup), "truncated": truncated_legs}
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
    if ext.get("gap_asks"):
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
