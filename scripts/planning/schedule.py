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
            # 城际段不是本地地点：拿它当"上一站"会拼出"杭州→上海→老街"这种粘连腿
            # （四城实测），本地首段永远测不到。到达枢纽→首站的接驳由模型/建议顺序负责。
            if item["type"] == "transit" and item.get("path_status") == "cross_city":
                expanded.append(item)
                previous = None
                continue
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
    # 首日有实测城际到达时刻时，本地行程从"到达 + 30 分钟出站接驳"起排：
    # 09:18 到站却 09:00 进留园是时间旅行（12306 接入后实测出现）。
    arrive_leg = next((i for i in day["items"]
                       if i["type"] == "transit" and i.get("path_status") == "cross_city"
                       and i.get("end_time")), None)
    if arrive_leg and day["items"] and day["items"][0] is arrive_leg:
        h, _, m = str(arrive_leg["end_time"]).partition(":")
        if h.isdigit() and m.isdigit():
            start = max(start, int(h) * 60 + int(m) + 30)
    clock = start
    lunch_done = False
    for item in day["items"]:
        if item.get("path_status") == "cross_city":
            # 12306 实测过的城际段带真实发到时刻（transport 里有车次），保留不抹；
            # 只有仍是占位文案的才清空时间——那是"班次待核实"的诚实表达。
            if not item.get("start_time"):
                item["end_time"] = None
                item["transport"] = item.get("transport") or "城际交通，班次、时刻与票价待核实"
            elif item is not day["items"][0]:
                # 返程：查询时已按"末站结束+60分钟赴站"选班次（depart_after），时刻真实可执行。
                # 极端情况（当天末班早于活动结束）才提示改选；正常班次原样保留。
                last_end = clock
                h, _, m = str(item.get("start_time") or "").partition(":")
                if h.isdigit() and m.isdigit() and int(h) * 60 + int(m) < last_end:
                    item["tip"] = ((item.get("tip") or "") +
                                   "当天末班早于行程结束，请压缩末日行程或改次日返程").strip()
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
