"""城际排程：让 12306 的真实车次时刻驱动首日与返程（2026-12-19 起）。

此前的固定值——首日一律 09:00 起排再加"到达 + 30 分钟出站接驳"，返程按草稿时间挑"末站 + 60 分钟"
之后的班次，去程固定取 07:00–10:00 首班。现在：
- 去程：拿城市级候选，把到站换算成台账坐标，实测"到站 → 离它最近的景点"的接驳，
  按"最早能开始游览"挑车次。首日换成离到站最近的那一片，到得晚排不下的景点挪到后面几天。
- 返程：先按实测腿把末日预排一遍，再按"最后一项真实结束 + 赴站实测 + 进站余量"挑班次。
- 接驳腿作为普通交通段进时间线（带折线），不再是时间线里凭空多出来的 30/60 分钟。

城市级查询会把整个地级市范围的车站都列出来（"苏州"含常熟、张家港、太仓），
所以到哪个站必须按坐标比，不能按发车先后挑首班。本模块不直接调外部工具：
执行器由调用方注入（零网络回归用替身）。
"""

from __future__ import annotations

import json
from typing import Any, Callable

from .audit import minutes
from .external import POI_SHOW_FIELDS, collect_pois
from .geo import (BALANCE_MAX_KM, SIGHTS_MAX_PER_DAY, SIGHTS_MIN_PER_DAY, km_between,
                  open_path, path_km)
from .legs import leg_index
from .schedule import (DAY_START_MIN, DINNER_LAST_MIN, HUB_FALLBACK_MIN, LUNCH_LAST_MIN,
                       LUNCH_OPEN_MIN, MEAL_MIN, RAIL_BOARD_BUFFER_MIN, SIGHT_MIN, hhmm,
                       hub_leg_requests, is_rail, measured_leg)

RAIL_HUB_CANDIDATES = 3        # 最多实测几个到站/上车站的接驳
RAIL_STATION_SEARCHES = 3      # 台账里没有的车站最多补检索几次
RAIL_STATION_TYPECODE = "150200"   # 高德分类：火车站（含高铁站）。150100 是机场——实测拿它搜"苏州南站"回的是太仓航站楼
# 到达日过了这个时刻才开始游览，就不再排这一餐；与 experts 选餐的餐次时段是同一组边界
LUNCH_SKIP_MIN = LUNCH_LAST_MIN
DINNER_SKIP_MIN = DINNER_LAST_MIN
SIGHT_DEADLINE_MIN = 18 * 60   # 到达日的景点必须在这个时刻前游完
TRAIN_KEYS = ("train", "depart", "arrive", "duration", "board_station", "alight_station")


def origin_of(needs: dict[str, Any]) -> str:
    return needs.get("origin_city") or needs.get("origin") or ""


def station_in_ledger(station: str, pois: dict[str, dict]) -> str | None:
    """12306 站名（"苏州南"）→ 台账里的火车站条目名（"苏州南站"）。

    只认站名加"站/火车站"的精确名：停车场、进出站口离车站只有几十米，地铁站还与它同名，
    任何一条被当成车站，接驳腿的起点就落到别处。台账里没有的由调用方补一次火车站类检索。
    """
    stem = str(station or "").rstrip("站")
    for name in (stem + "站", stem + "火车站", stem):
        if stem and name in pois and pois[name].get("coord"):
            return name
    return None


def est_minutes(km: float) -> int:
    """到达日预裁用的腿时长估计（直线距离 → 分钟）。只用来决定排得下几个景点，
    正式排程一律用实测腿。按 .cache/plans 四城 226 条实测腿校准：
    步行约 15 分/km，公交 2.5~7 km 约 25~70 分。"""
    return 2 + round(15 * km) if km <= 2.5 else min(75, round(20 + 5 * km))


def arrival_shape(start: int) -> dict[str, bool]:
    """到达日什么时候能开始游览，决定当天的餐宿形态：11:30 前到按常规（首站之后午餐）；
    11:30–14:00 到先吃饭再游览；14:00 之后不再排午餐，20:00 之后连晚餐也不排。"""
    return {"lunch": start < LUNCH_SKIP_MIN,
            "lunch_first": LUNCH_OPEN_MIN <= start < LUNCH_SKIP_MIN,
            "dinner": start < DINNER_SKIP_MIN}


def arrival_day_fit(names: list[str], pois: dict[str, dict], start: int,
                    must_visit: list[str] | None = None) -> tuple[list[str], list[str]]:
    """到达日排得下哪几个景点：(留下的, 排不下的)。

    与 schedule_day 同一套规则在草稿上估排——餐位钳制、每站 90 分钟、18:00 收口，
    腿时长用直线距离估。排不下的从路径末端去掉；必去点再晚也留着。"""
    shape = arrival_shape(start)
    clock = start + MEAL_MIN if shape["lunch_first"] else start
    kept: list[str] = []
    for index, name in enumerate(names):
        if index:
            clock += est_minutes(km_between(pois[kept[-1]], pois[name]))
        if index == 1 and shape["lunch"] and not shape["lunch_first"]:
            clock = max(clock, LUNCH_OPEN_MIN) + MEAL_MIN      # 首站之后的那顿午餐
        clock += SIGHT_MIN
        if clock > SIGHT_DEADLINE_MIN and name not in (must_visit or []):
            return kept, names[index:]
        kept.append(name)
    return kept, []


def _relocate(dropped: list[str], days: list[dict[str, Any]],
              pois: dict[str, dict]) -> tuple[list[dict[str, Any]], list[str]]:
    """到达日裁下的景点挪到后面还有空位、且离那一片不超过 BALANCE_MAX_KM 的一天；挪不动的进备选。"""
    def gap(day: dict[str, Any], name: str) -> float:
        center = {"lon": sum(float(pois[n]["lon"]) for n in day["names"]) / len(day["names"]),
                  "lat": sum(float(pois[n]["lat"]) for n in day["names"]) / len(day["names"])}
        return km_between(pois[name], center)

    moved: list[dict[str, Any]] = []
    left: list[str] = []
    for name in dropped:
        room = [d for d in days[1:] if len(d["names"]) < SIGHTS_MAX_PER_DAY]
        if room and name in pois:
            target = min(room, key=lambda d: (gap(d, name), d["day"]))
            if gap(target, name) <= BALANCE_MAX_KM:
                target["names"] = open_path(target["names"] + [name], pois)
                moved.append({"name": name, "day": target["day"]})
                continue
        left.append(name)
    return moved, left


def _refresh_days(days: list[dict[str, Any]], suggestion: dict[str, Any], pois: dict[str, dict]) -> None:
    """分片被改过（换首日、裁到达日）之后，重算每天的公里数与"景点不足"的记录。"""
    thin = []
    for d in days:
        d["km"] = round(path_km(d["names"], pois), 1)
        if len(d["names"]) < SIGHTS_MIN_PER_DAY:
            thin.append({"day": d["day"], "available": len(d["names"]), "minimum": SIGHTS_MIN_PER_DAY,
                         "reason": "late_arrival" if d is days[0] else "insufficient_curated_candidates"})
    suggestion["thin_days"] = sorted(x["day"] for x in thin)
    suggestion["insufficient_days"] = thin


def _train(data: dict[str, Any]) -> dict[str, Any]:
    return {"train": data.get("train") or data.get("code"), **{k: data.get(k) for k in TRAIN_KEYS[1:]}}


def _payload(results: list | None, args: dict) -> dict[str, Any] | None:
    """run_calls 按清单顺序返回 (tool, args, payload)；按参数对上的那次才算数（替身可能少给）。"""
    for tool, sent, payload in results or []:
        if tool == "get_train_ticket" and sent == args and payload.get("ok"):
            return payload.get("data") or {}
    return None


def _station_only(args: dict, payload: dict, wanted: set[str]) -> tuple[str, dict, dict]:
    """只把火车站本体收进台账。同一批返回里还有进站口、出站口、站台（实测搜"苏州南站"带回 7 条，
    含苏州站与苏州北站的进站口），离车站只有几十米，混进台账就是"宁波站南广场地下停车场"
    那类粘连腿的来源。"""
    if not payload.get("ok"):
        return "get_amap_poi_search", args, payload
    data = dict(payload.get("data") or {})
    data["pois"] = [p for p in data.get("pois") or [] if p.get("name") in wanted]
    return "get_amap_poi_search", args, {**payload, "data": data}


def _resolve_stations(stations: list[str], pois: dict[str, dict], city: str, ext: dict,
                      run: Callable) -> dict[str, str]:
    """12306 站名 → 台账条目名，只留换算得出坐标的。台账里没有的补火车站类检索：
    市区站（站名以城市名开头）优先，合计不足三个要实测的站时才轮到县级站。"""
    hubs = {s: station_in_ledger(s, pois) for s in stations}

    def named(station: str) -> bool:     # 站名以城市名开头：苏州/苏州北/苏州园区
        return station.startswith(city.rstrip("市"))

    missing = [s for s in stations if not hubs[s]]
    # 市区的站优先换算。县级站（常熟、张家港、盛泽）离景点几十公里，实测接驳轮不到它们，
    # 先查它们只会把名额占掉（苏州实测：查了常熟、盛泽、张家港、太仓，苏州园区反而没查到）。
    # 已知坐标的市区站够三个要实测的，就不再查县级站；台账里早先检索回来的火车站本体也算数。
    local = [s for s in missing if named(s)]
    known = sum(1 for s, hub in hubs.items() if hub and named(s)) + sum(
        1 for name, p in pois.items()
        if named(name) and "(" not in name and p.get("typecode") == RAIL_STATION_TYPECODE)
    rest = [] if len(local) + known >= RAIL_HUB_CANDIDATES else [s for s in missing if not named(s)]
    missing = (local + rest)[:RAIL_STATION_SEARCHES]
    if missing:
        results = run([("get_amap_poi_search", {"keywords": f"{s}站", "city": city,
                                                 "types": RAIL_STATION_TYPECODE, "offset": 3,
                                                 "show_fields": POI_SHOW_FIELDS}) for s in missing]) or []
        names = {name for s in missing for name in (f"{s}站", f"{s}火车站", s)}
        results = [_station_only(sent, payload, names) for _tool, sent, payload in results]
        ext["results"] += results
        collect_pois(results, pois, city)
        for s in missing:
            hubs[s] = station_in_ledger(s, pois)
    return {s: hub for s, hub in hubs.items() if hub}


def _measure(pairs: list[tuple[str, str]], ext: dict, city: str, run: Callable) -> list[dict[str, Any]]:
    """实测"条目 → 车站"或"车站 → 条目"的接驳，返回更新后的路段清单。已测过的不再发请求。"""
    legs = leg_index(ext)
    calls = hub_leg_requests(pairs, ext["pois"], ext.get("adcode"), city, legs)
    if calls:
        results = run(calls) or []
        ext["results"] += results
        legs = leg_index(ext)
    return legs


def _transfer(legs: list[dict[str, Any]], pois: dict[str, dict], a: str, b: str) -> int | None:
    leg = measured_leg(legs, pois[a]["coord"], pois[b]["coord"])
    return int(leg["minutes"]) if leg else None


def hub_leg(day: int, a: str, b: str, pois: dict[str, dict]) -> dict[str, Any]:
    """交给 fill_transit 的接驳描述：按坐标找实测腿，按名字核对行程里的条目。"""
    return {"day": day, "from": a, "to": b, "from_coord": pois[a]["coord"], "to_coord": pois[b]["coord"]}


def plan_outbound(suggestion: dict[str, Any], ext: dict[str, Any], needs: dict[str, Any],
                  date: str, run: Callable) -> dict[str, Any]:
    """去程：按"最早能开始游览"从真实候选里挑车次，并据此调整首日分片。

    返回的字典原样进 sources.rail.outbound：车次、到站、接驳分钟数、可开始游览的时刻、
    比较过的候选、首日裁掉并挪走的景点——判断"为什么选这班"直接看它，不靠重跑。"""
    pois = ext["pois"]
    origin, city = origin_of(needs), needs["destination_city"]
    report: dict[str, Any] = {"from": origin, "to": city, "date": date}
    args = {"from_city": origin, "to_city": city, "date": date, "options_only": True}
    data = _payload(run([("get_train_ticket", args)]), args)
    options = [o for o in (data or {}).get("options") or []
               if o.get("code") and o.get("depart") and o.get("arrive")]
    if not options:
        return {**report, "status": "unverified"}

    def settle(c: dict[str, Any], status: str) -> dict[str, Any]:
        public = [{k: v for k, v in x.items() if k != "start_min"} for x in cands]
        return {**report, **{k: v for k, v in c.items() if k != "start_min"},
                "start": hhmm(c["start_min"]), "status": status, "candidates": public}

    days = suggestion["days"]
    targets = [n for d in days for n in d["names"] if n in pois]
    hubs = _resolve_stations(list(dict.fromkeys(o["alight_station"] for o in options)),
                             pois, city, ext, run)
    near: dict[str, tuple[str, str]] = {}      # 12306 站名 → (离它最近的已选景点, 台账条目名)
    for station, hub in hubs.items():
        if targets:
            name = min(targets, key=lambda n: (km_between(pois[hub], pois[n]), n))
            near[station] = (name, hub)
    # 只实测离已选景点最近的几个到站：县级站（常熟、张家港）离市区几十公里，量了也不会选。
    ranked = sorted(near.items(), key=lambda kv: (km_between(pois[kv[1][1]], pois[kv[1][0]]), kv[0]))
    ranked = ranked[:RAIL_HUB_CANDIDATES]
    legs = _measure([(hub, name) for _, (name, hub) in ranked], ext, city, run)
    transfer = {station: _transfer(legs, pois, hub, name) for station, (name, hub) in ranked}
    measured_any = any(transfer.values())
    cands = []
    for option in options:
        station, arrive = option["alight_station"], minutes(option["arrive"])
        if station not in near or arrive is None:
            continue
        leg_minutes = transfer.get(station)
        # 只在实测过接驳的几个到站之间比。别的到站没轮到实测是因为离景点更远，按固定余量硬估
        # 反而可能排到前面；一班都没测到时才全体按固定余量估。
        if measured_any and not leg_minutes:
            continue
        begin = max(DAY_START_MIN, arrive + (leg_minutes or HUB_FALLBACK_MIN))
        cands.append({**_train(option), "transfer_minutes": leg_minutes, "start_min": begin})
    cands.sort(key=lambda c: (c["start_min"], not c["transfer_minutes"],
                              -(minutes(c["depart"]) or 0)))
    if not cands:
        # 到站一个都没换算出坐标：退回工具给的默认班次，接驳按固定余量估，首日分片不动。
        arrive = minutes(data.get("arrive")) if data.get("train") else None
        if arrive is None:
            return {**report, "status": "unverified"}
        return settle({**_train(data), "transfer_minutes": None,
                       "start_min": max(DAY_START_MIN, arrive + HUB_FALLBACK_MIN)}, "estimated")

    best = cands[0]
    first_stop, hub = near[best["alight_station"]]
    out = settle(best, "measured" if best["transfer_minutes"] else "estimated")
    out.update(hub=hub, first_stop=first_stop, moved=[], spare=[])
    # 首日换成离到站最近的那一片，路径从离到站最近的景点起步；被换走的那天重新找自由起点。
    index = next((i for i, d in enumerate(days) if first_stop in d["names"]), 0)
    if index:
        days[0], days[index] = days[index], days[0]
        days[index]["names"] = open_path(days[index]["names"], pois)
        for number, d in enumerate(days, 1):
            d["day"] = number
        out["day_swapped"] = index + 1
    days[0]["names"] = open_path(days[0]["names"], pois, first_stop)
    # 到得晚就排不下原来的站数：按与正式排程同一套规则估一遍，排不下的挪走。
    kept, dropped = arrival_day_fit(days[0]["names"], pois, best["start_min"],
                                    needs.get("must_visit") or [])
    days[0]["names"] = kept
    out["kept"], out["dropped"] = kept, dropped
    if dropped:
        out["moved"], out["spare"] = _relocate(dropped, days, pois)
        suggestion["spare"] = list(suggestion.get("spare") or []) + out["spare"]
    if dropped or index:
        _refresh_days(days, suggestion, pois)
    return out


def choose_return(end_min: int, last_stop: str, ext: dict[str, Any], needs: dict[str, Any],
                  date: str, run: Callable) -> dict[str, Any]:
    """返程：按末日的真实结束时刻挑班次。

    end_min 是末日按实测腿预排后"最后一项的结束时刻"。候选先按"结束 + 最短赴站 + 进站余量"过滤，
    再逐个换算上车站坐标、实测"末站 → 上车站"，只有发车不早于"结束 + 赴站实测 + 进站余量"的
    班次才算赶得上；一班都赶不上时取余量最大的那班并标 feasible=false，由审计记 return_transfer_tight。"""
    pois = ext["pois"]
    city, origin = needs["destination_city"], origin_of(needs)
    after = hhmm(end_min + HUB_FALLBACK_MIN + RAIL_BOARD_BUFFER_MIN)
    report: dict[str, Any] = {"from": city, "to": origin, "date": date, "depart_after": after,
                              "from_stop": last_stop, "activity_end": hhmm(end_min)}
    args = {"from_city": city, "to_city": origin, "date": date, "depart_after": after,
            "options_only": True}
    data = _payload(run([("get_train_ticket", args)]), args)
    options = [o for o in (data or {}).get("options") or [] if o.get("code") and o.get("depart")]
    if not options or last_stop not in pois:
        return {**report, "status": "unverified"}
    hubs = _resolve_stations(list(dict.fromkeys(o["board_station"] for o in options)),
                             pois, city, ext, run)
    ranked = sorted(hubs.items(), key=lambda kv: (km_between(pois[last_stop], pois[kv[1]]), kv[0]))
    ranked = ranked[:RAIL_HUB_CANDIDATES]
    legs = _measure([(last_stop, hub) for _, hub in ranked], ext, city, run)
    transfer = {station: _transfer(legs, pois, last_stop, hub) for station, hub in ranked}
    measured_any = any(transfer.values())
    cands = []
    for option in options:
        station, depart = option["board_station"], minutes(option["depart"])
        # 只在实测过赴站的几个车站之间比；没轮到实测的站离末站更远。一班都没测到时才按固定余量估。
        if station not in transfer or depart is None or (measured_any and not transfer[station]):
            continue
        leg_minutes = transfer[station]
        cands.append({**_train(option), "hub": hubs[station],
                      "transfer_minutes": leg_minutes,
                      "reach_min": end_min + (leg_minutes or HUB_FALLBACK_MIN)})

    def finish(best: dict[str, Any], ok: bool | None, status: str) -> dict[str, Any]:
        reach = best["reach_min"]
        slack = minutes(best["depart"]) - reach
        public = [{k: v for k, v in c.items() if k != "reach_min"} for c in cands]
        return {**report, **{k: v for k, v in best.items() if k != "reach_min"},
                "reach": hhmm(reach), "slack": slack, "status": status,
                "feasible": ok, "candidates": public}

    if not cands:
        # 上车站一个都没换算出坐标：取工具给的默认班次，赴站按固定余量估。
        if not data.get("train") or minutes(data.get("depart")) is None:
            return {**report, "status": "unverified"}
        return finish({**_train(data), "transfer_minutes": None}, None, "estimated")

    def slack_of(c: dict[str, Any]) -> int:
        return minutes(c["depart"]) - c["reach_min"]

    on_time = [c for c in cands if slack_of(c) >= RAIL_BOARD_BUFFER_MIN]
    if on_time:
        # 赶得上的班里发车最早的；同一时刻发车时取余量大的
        best, ok = min(on_time, key=lambda c: (c["depart"], -slack_of(c))), True
    else:
        # 一班都赶不上：取余量最大的那班写上去，feasible=false 交给审计与前端说明
        best, ok = max(cands, key=slack_of), False
    return finish(best, ok, "measured" if best["transfer_minutes"] else "estimated")


def apply_rail(item: dict[str, Any], info: dict[str, Any], data: dict[str, Any] | None = None) -> None:
    """把 12306 实测写进城际行。info 是选班结果（车次与发到时刻）；data 是定价查询的返回，
    给了且拿到票价才入账——查询失败时时刻仍然真实，票价保持待核实。"""
    priced = data if data and data.get("value") is not None else None
    if not info or not (info.get("train") or info.get("code")):
        return      # 没选上班次（12306 不可用）：保持"班次、时刻与票价待核实"的占位行
    train = _train(priced or info)
    item.update(start_time=train["depart"], end_time=train["arrive"], source="rail_12306")
    depart_min, arrive_min = minutes(train["depart"]), minutes(train["arrive"])
    if depart_min is not None and arrive_min is not None and arrive_min <= depart_min:
        # 夜行车次跨午夜到达（2026-12-19 武汉实测 D7 汉口 22:00 → 成都东 07:54，等于多出一晚）。
        # 时刻本身是对的，但方案里不说清楚就会被当成"当天晚上就到了"。
        item["tip"] = ((item.get("tip") or "") + "；夜行车次，次日到达，到达后需自行安排当晚休息").lstrip("；")
    item["transport"] = (f"{train['train']} {train['board_station']}→{train['alight_station']} "
                         f"{train['depart']}–{train['arrive']}（{train['duration']}）"
                         + (f" {priced.get('seat_label')}" if priced else ""))
    if not priced:
        return
    item.update(cost=priced["value"], price_source="12306", requires_budget_check=False)
    item["price_evidence"] = {
        "query": f"12306 {priced.get('from')}→{priced.get('to')} {priced.get('date')}",
        "title": f"{priced['train']} {priced.get('depart')}–{priced.get('arrive')}",
        "snippet": (f"{priced.get('presale_note', '')}；{priced.get('seat_label')} {priced['value']} 元，"
                    f"全部席别 {json.dumps(priced.get('prices') or {}, ensure_ascii=False)}；"
                    f"{priced.get('board_station')}→{priced.get('alight_station')}"),
        "scope": "person", "value": priced["value"], "match_status": "matched",
        "url": "https://kyfw.12306.cn/otn/leftTicket/init",
        "date": priced.get("date"),
    }


def rail_items(groups: list[dict[str, Any]]) -> list[tuple[str, int, dict[str, Any]]]:
    """时间线首尾的城际行：("outbound"/"return", 天号, 条目)。分组为空时返回空，不崩。"""
    if not groups:
        return []
    out = []
    first_day, last_day = groups[0], groups[-1]
    if first_day["items"] and is_rail(first_day["items"][0]):
        out.append(("outbound", first_day["day"], first_day["items"][0]))
    tail = last_day["items"][-1] if last_day["items"] else None
    if tail is not None and is_rail(tail) and not any(row[2] is tail for row in out):
        out.append(("return", last_day["day"], tail))
    return out


def notes(outbound: dict[str, Any] | None) -> list[str]:
    """写进 curation_warnings 的人话：去程为什么选这班、首日为什么换了片区或少了景点。"""
    if not outbound or not outbound.get("train"):
        return ["未取得去程的 12306 实测班次，首日按默认 09:00 起排，到达时刻请自行核对"]
    out = []
    if outbound.get("day_swapped"):
        out.append(f"去程到 {outbound['alight_station']}，首日改排离到站最近的"
                   f"{outbound['first_stop']} 一片（原第 {outbound['day_swapped']} 天）")
    if outbound.get("dropped"):
        moved, spare = outbound.get("moved") or [], outbound.get("spare") or []
        text = (f"去程 {outbound['arrive']} 到达，{outbound['start']} 才能开始游览："
                f"首日只排得下 {len(outbound['kept'])} 个景点")
        moved_text = "、".join(f"{m['name']}挪到第 {m['day']} 天" for m in moved)
        out.append(text + (f"；{moved_text}" if moved else "") + (f"；{'、'.join(spare)}列为备选" if spare else ""))
    if outbound.get("status") == "estimated":
        out.append(f"到站接驳未取得实测路线，按 {HUB_FALLBACK_MIN} 分钟估算")
    return out
