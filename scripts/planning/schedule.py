"""已选地点之间的实际相邻路段与保守时间排程。"""

from __future__ import annotations

from typing import Any

from .geo import km_between
from .legs import LEG_TOPUP_CAP


def adjacent_leg_requests(groups: list[dict[str, Any]], pois: dict[str, dict],
                          adcode: str | None, city: str) -> tuple[list[tuple[str, dict]], list[dict]]:
    """返回可补测的唯一相邻对与被上限截断的相邻对，调用方都要落产物。"""
    pairs = []
    for day in groups:
        previous = None
        for item in day["items"]:
            if item["type"] == "transit":
                continue
            if previous and previous["name"] in pois and item["name"] in pois:
                a, b = pois[previous["name"]], pois[item["name"]]
                distance = km_between(a, b)
                pairs.append({"day": day["day"], "a": previous["name"], "b": item["name"],
                              "call": ("get_amap_direction", {
                                  "origin": a["coord"], "destination": b["coord"],
                                  "mode": "walking" if distance <= 2.5 else "transit",
                                  "city1": a.get("adcode") or adcode or city,
                                  "city2": b.get("adcode") or adcode or city})})
            previous = item
    unique = []
    truncated = []
    seen = set()
    for pair in pairs:
        tool, args = pair["call"]
        key = (args["origin"], args["destination"], args["mode"])
        if key in seen:
            continue
        seen.add(key)
        if len(unique) < LEG_TOPUP_CAP:
            unique.append(pair)
        else:
            truncated.append({k: v for k, v in pair.items() if k != "call"})
    return [(p["call"][0], p["call"][1]) for p in unique], truncated


def adjacent_legs(groups: list[dict[str, Any]], pois: dict[str, dict],
                  adcode: str | None, city: str) -> list[tuple[str, dict]]:
    return adjacent_leg_requests(groups, pois, adcode, city)[0]


def fill_transit(groups: list[dict[str, Any]], legs: list[dict[str, Any]],
                 truncated: list[dict] | None = None) -> None:
    """每个本地相邻对都有交通段；缺测显式保留 missing，不把两站直接拼起来。"""
    capped = {(x["day"], x["a"], x["b"]) for x in (truncated or [])}
    for day in groups:
        expanded = []
        previous = None
        for item in day["items"]:
            if previous and item["type"] != "transit" and previous["type"] != "hotel":
                name = f"{previous['name']}→{item['name']}"
                leg = next((l for l in legs if l["a"] == previous["name"] and l["b"] == item["name"]), None)
                if leg:
                    expanded.append({"name": name, "type": "transit",
                                     "start_time": previous.get("end_time"), "end_time": item.get("start_time"),
                                     "transport": f"{leg['mode']} {leg['minutes']}分", "cost": leg.get("fee"),
                                     "tip": "", "source": "amap_direction"})
                else:
                    exhausted = (day["day"], previous["name"], item["name"]) in capped
                    expanded.append({"name": name, "type": "transit", "transport":
                                     "相邻路段未取得实测路线" + ("：补腿额度已用尽" if exhausted else ""),
                                     "cost": None, "tip": "leg_budget_exhausted" if exhausted else "",
                                     "source": "none", "path_status": "missing"})
            expanded.append(item)
            previous = item
        day["items"] = expanded


def schedule_day(day: dict[str, Any], legs: list[dict[str, Any]], start: int = 540) -> None:
    clock = start
    lunch_done = False
    for item in day["items"]:
        if item.get("path_status") == "cross_city":
            item["start_time"] = None
            item["end_time"] = None
            item["transport"] = item.get("transport") or "城际交通，班次、时刻与票价待核实"
            continue
        if item["type"] == "transit":
            leg = next((l for l in legs if l["a"] + "→" + l["b"] == item["name"]), None)
            duration = int(leg["minutes"] or 0) if leg else 0
            item["start_time"] = f"{clock // 60:02d}:{clock % 60:02d}"
            clock += duration
            item["end_time"] = f"{clock // 60:02d}:{clock % 60:02d}"
            if item.get("path_status") == "missing":
                item["transport"] = item.get("transport") or "相邻路段未取得实测路线"
            continue
        if item["type"] == "hotel":
            item["start_time"] = f"{clock // 60:02d}:{clock % 60:02d}"
            item["end_time"] = None
            continue
        duration = 60 if item["type"] == "meal" else 90
        if item["type"] == "meal":
            clock = max(clock, 690 if not lunch_done else 1020)
            lunch_done = True
        item["start_time"] = f"{clock // 60:02d}:{clock % 60:02d}"
        clock += duration
        item["end_time"] = f"{clock // 60:02d}:{clock % 60:02d}"
