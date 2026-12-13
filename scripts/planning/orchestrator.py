"""v2 受控专家编排：一次小策展 LLM + 确定性分天/餐宿/排程/核价/补腿。

复用 planning 包内的共享内核（geo/external/legs/assemble），不启动额外线程或 MCP。
"""

from __future__ import annotations

import json
import time
from typing import Any

from .assemble import build_plan_json, extract_json, planning_budget_limits
from .evidence import extract_intercity_evidence, extract_price_evidence
from .experts import (CURATOR_PROMPT, curator_view, deterministic_day_items,
                      hospitality_for_day, parse_curation, preference_coverage, repair_day_hospitality)
from .external import POI_SHOW_FIELDS, collect_pois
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
