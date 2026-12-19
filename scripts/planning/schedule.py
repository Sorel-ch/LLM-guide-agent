"""已选地点之间的实际相邻路段与保守时间排程。"""

from __future__ import annotations

from typing import Any

from .audit import minutes
from .geo import km_between
from .legs import leg_topup_cap

DAY_START_MIN = 9 * 60        # 约定的游览开始时刻：没有实测到达时从这里起排，有实测到达时只作下限
RAIL_BOARD_BUFFER_MIN = 30    # 到站后的进站安检+检票：返程班次至少给这么多余量
HUB_FALLBACK_MIN = 30         # 接驳腿没测到时的固定余量，只兜底——正常路径用实测腿
LUNCH_OPEN_MIN = 11 * 60 + 30
DINNER_OPEN_MIN = 17 * 60
LUNCH_LAST_MIN = 14 * 60      # 午餐最晚的开饭时刻，过了它就当错过这顿（到达日 14:00 后到不排午餐）
DINNER_LAST_MIN = 20 * 60     # 晚餐同理
SIGHT_MIN = 90
MEAL_MIN = 60
PRE_MEAL_EXTEND_MAX = 60   # 餐次被钳到 17:00 之后时，等餐的空档先补给前一个景点，至多这么多分钟


def hhmm(value: int) -> str:
    return f"{value // 60:02d}:{value % 60:02d}"


def direction_call(a: dict, b: dict, adcode: str | None, city: str) -> tuple[str, dict]:
    """台账里两点之间的 direction 请求。mode 与主波同一口径：2.5 km 内算步行，否则公交
    （city1/city2 只认 adcode，所以带不上城市名）。"""
    return ("get_amap_direction", {
        "origin": a["coord"], "destination": b["coord"],
        "mode": "walking" if km_between(a, b) <= 2.5 else "transit",
        "city1": a.get("adcode") or adcode or city,
        "city2": b.get("adcode") or adcode or city})


def adjacent_leg_requests(groups: list[dict[str, Any]], pois: dict[str, dict],
                          adcode: str | None, city: str,
                          cap: int | None = None) -> tuple[list[tuple[str, dict]], list[dict]]:
    """返回可补测的唯一相邻对与被上限截断的相邻对，调用方都要落产物。
    上限随天数走（`leg_topup_cap`）：固定 10 条会把三日题末日的腿截掉。"""
    cap = leg_topup_cap(len(groups)) if cap is None else cap
    pairs = []
    for day in groups:
        previous = None
        for item in day["items"]:
            if item["type"] == "transit":
                continue
            if previous and previous["name"] in pois and item["name"] in pois:
                a, b = pois[previous["name"]], pois[item["name"]]
                pairs.append({"day": day["day"], "a": previous["name"], "b": item["name"],
                              "call": direction_call(a, b, adcode, city)})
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
        if len(unique) < cap:
            unique.append(pair)
        else:
            truncated.append({k: v for k, v in pair.items() if k != "call"})
    return [(p["call"][0], p["call"][1]) for p in unique], truncated


def adjacent_legs(groups: list[dict[str, Any]], pois: dict[str, dict],
                  adcode: str | None, city: str) -> list[tuple[str, dict]]:
    return adjacent_leg_requests(groups, pois, adcode, city)[0]


def hub_leg_requests(pairs: list[tuple[str, str]], pois: dict[str, dict], adcode: str | None,
                     city: str, legs: list[dict[str, Any]]) -> list[tuple[str, dict]]:
    """车站与行程首尾条目之间的接驳（"到站→首条本地条目""末站→上车站"），还没实测过的才发。

    不占补腿上限：接驳是首日起排与返程选班的依据，被补腿上限挤掉的话
    这两处时刻就都得退回估算。"""
    seen = {(l.get("a_coord"), l.get("b_coord"), l.get("mode"))
            for l in legs if l.get("minutes")}
    out = []
    for a_name, b_name in pairs:
        a, b = pois.get(a_name), pois.get(b_name)
        if not a or not b or a["coord"] == b["coord"]:
            continue
        call = direction_call(a, b, adcode, city)
        key = (call[1]["origin"], call[1]["destination"], call[1]["mode"])
        if key in seen:
            continue
        seen.add(key)
        out.append(call)
    return out


def measured_leg(legs: list[dict[str, Any]], a_coord: str, b_coord: str) -> dict[str, Any] | None:
    """按两端坐标找一条有时长的实测腿（补腿请求与回查都用它，坐标是终审）。"""
    return next((l for l in legs if l.get("minutes") and l.get("a_coord") == a_coord
                 and l.get("b_coord") == b_coord), None)


def _leg_row(leg: dict[str, Any], start: str | None, end: str | None) -> dict[str, Any]:
    return {"name": f"{leg['a']}→{leg['b']}", "type": "transit", "start_time": start, "end_time": end,
            "transport": f"{leg['mode']} {leg['minutes']}分", "cost": leg.get("fee"),
            "tip": "", "source": "amap_direction"}


def is_rail(item: dict[str, Any]) -> bool:
    return item.get("type") == "transit" and item.get("path_status") == "cross_city"


def fill_transit(groups: list[dict[str, Any]], legs: list[dict[str, Any]],
                 truncated: list[dict] | None = None, *, hub_in: dict | None = None,
                 hub_out: dict | None = None) -> None:
    """每个本地相邻对都有交通段；缺测显式保留 missing，不把两站直接拼起来。

    hub_in / hub_out 是车站接驳（`{"day", "from", "to", "from_coord", "to_coord"}`）：实测到的
    就作为一条普通交通段插进行程——到站行之后、首条本地条目之前，以及返程行之前。
    **同一份分组只调一次**：再调一次会把上次插进去的交通段当"上一站"拼出粘连腿。
    """
    capped = {(x["day"], x["a"], x["b"]) for x in (truncated or [])}
    for day in groups:
        expanded = []
        previous = None
        first = day["items"][0] if day["items"] else None
        arrival = hub_in if (hub_in and hub_in["day"] == day["day"] and first is not None
                             and is_rail(first) and first.get("end_time")) else None
        held: list[dict[str, Any]] = []
        for item in day["items"]:
            if is_rail(item):
                # 城际段不是本地地点：拿它当"上一站"会拼出"杭州→上海→老街"这种粘连腿
                # （四城实测），本地首段永远测不到。到站→首站的接驳由 hub_in 显式给出。
                if (hub_out and hub_out["day"] == day["day"] and previous is not None
                        and previous["name"] == hub_out["from"] and item.get("start_time")):
                    leg = measured_leg(legs, hub_out["from_coord"], hub_out["to_coord"])
                    if leg:
                        expanded.append(_leg_row(leg, previous.get("end_time"), None))
                expanded.append(item)
                previous = None
                continue
            if arrival and item["type"] == "transit":
                # 到达行与首条本地条目之间的占位交通段（粘连名拆出来的那条）先攒着：
                # 接驳测得到就由实测腿取代，测不到才原样放回。
                held.append(item)
                continue
            if arrival and item["type"] != "transit":
                # 接驳只认"到达行之后、名字与请求时一致"的那一条：营业修复换掉了首条条目就不硬插。
                leg = (measured_leg(legs, arrival["from_coord"], arrival["to_coord"])
                       if item["name"] == arrival["to"] else None)
                expanded.extend([] if leg else held)
                held.clear()
                if leg:
                    expanded.append(_leg_row(leg, None, None))
                arrival = None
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
        expanded.extend(held)
        day["items"] = expanded


def schedule_day(day: dict[str, Any], legs: list[dict[str, Any]], start: int = DAY_START_MIN) -> None:
    # 首日有实测城际到达时，本地行程从到达时刻起排：出站接驳是 fill_transit 插进来的那条实测腿，
    # 不再是"到达 + 30 分钟"。start 从此只是下限——到得早也不安排 9 点前入园。
    first = day["items"][0] if day["items"] else None
    arrived = minutes(first.get("end_time")) if first is not None and is_rail(first) else None
    clock = start if arrived is None else arrived
    hub_pending = arrived is not None
    meals: set[str] = set()

    def unmeasured_hub() -> None:
        # 接驳腿没测到：退回固定余量（正常路径走不到这里），并在到达行上说明这是估算
        nonlocal clock, hub_pending
        clock, hub_pending = max(clock + HUB_FALLBACK_MIN, start), False
        if first is not None:
            first["tip"] = f"出站接驳未取得实测路线，按 {HUB_FALLBACK_MIN} 分钟估算"

    for item in day["items"]:
        if is_rail(item):
            # 12306 实测过的城际段带真实发到时刻（transport 里有车次），保留不抹；
            # 只有仍是占位文案的才清空时间——那是"班次待核实"的诚实表达。
            if not item.get("start_time"):
                item["end_time"] = None
                item["transport"] = item.get("transport") or "城际交通，班次、时刻与票价待核实"
            elif item is not first and minutes(item["start_time"]) < clock:
                # 返程班次早于抵达车站的时刻（clock 是前一项的结束）：赶不上。余量多少由审计记 return_transfer_tight。
                item["tip"] = ((item.get("tip") or "") +
                               "当天班次早于可赴站时刻，请压缩末日行程或改次日返程").strip()
            continue
        if item["type"] == "transit":
            leg = next((l for l in legs if l["a"] + "→" + l["b"] == item["name"]), None)
            duration = int(leg["minutes"] or 0) if leg else 0
            if hub_pending and not leg:
                unmeasured_hub()
            begin = clock
            if hub_pending:
                # 到站接驳腿：到得早就在车站稍作停留再走，首个条目不早于 start
                begin = max(begin, start - duration)
                hub_pending = False
            item["start_time"] = hhmm(begin)
            item["end_time"] = hhmm(begin + duration)
            clock = begin + duration
            if item.get("path_status") == "missing":
                item["transport"] = item.get("transport") or "相邻路段未取得实测路线"
            continue
        if hub_pending:
            unmeasured_hub()
        if item["type"] == "hotel":
            item["start_time"] = hhmm(clock)
            item["end_time"] = None
            continue
        duration = MEAL_MIN if item["type"] == "meal" else SIGHT_MIN
        if item["type"] == "meal":
            # 餐次由 slot 决定；旧草稿没写 slot 时按先后认（第一顿午餐、第二顿晚餐）
            slot = item.get("slot") or ("dinner" if "lunch" in meals else "lunch")
            opening = DINNER_OPEN_MIN if slot == "dinner" else LUNCH_OPEN_MIN
            if clock < opening:
                # 餐次被钳到开饭时刻，前面的空档别干等：先补给前一个景点（至多 60 分钟），
                # 剩下的写进餐次 tip，明说是自由活动时间。12-19 苏州末日在餐厅外空等 108 分钟，
                # 武汉第一次空 152 分钟——那不是"行程"，是排程把等待藏了起来。
                wait = opening - clock
                used = 0
                # 只补给**紧邻的前一站**，而且那一站与这一餐之间的腿必须是实测过的：
                # 没测到的腿（path_status=missing）没有自己的时刻，给它补时间就是编。
                idx = next(i for i, x in enumerate(day["items"]) if x is item)
                previous = day["items"][idx - 1] if idx else None
                following = None
                if previous is not None and previous["type"] == "transit":
                    following, previous = previous, (day["items"][idx - 2] if idx >= 2 else None)
                    if following.get("path_status") == "missing":
                        previous = None
                if previous is not None and previous["type"] == "attraction":
                    end = minutes(previous.get("end_time"))
                    if end is not None:
                        used = min(PRE_MEAL_EXTEND_MAX, wait)
                        previous["end_time"] = hhmm(end + used)
                        clock += used
                        # 它后面那条腿是"从这一站出发"的：起止都按实测分钟数后移，
                        # 不留"腿比景点先走"的倒挂，也不留被旧 end_time 拽短的负时长。
                        if following is not None and following.get("start_time"):
                            begin_leg = minutes(following["start_time"])
                            if begin_leg is not None:
                                following["start_time"] = hhmm(begin_leg + used)
                                following["end_time"] = hhmm(begin_leg + used + int(
                                    next((l["minutes"] or 0 for l in legs
                                          if l["a"] + "→" + l["b"] == following["name"]), 0)))
                left = opening - clock
                item["tip"] = ((item.get("tip") or "") + "；"
                               + (f"前一站延长游览 {used} 分钟；" if used else "")
                               + (f"距开饭还有 {left} 分钟，可自由活动" if left > 0 else "")).strip("；")
                clock = max(clock, opening)
            else:
                clock = max(clock, opening)
            meals.add(slot)
        item["start_time"] = hhmm(clock)
        clock += duration
        item["end_time"] = hhmm(clock)
