"""窄职责策展：LLM 只选择真实候选，代码负责餐宿与时间。"""

from __future__ import annotations

import re
from typing import Any, Callable

from .requirements import food_preference_match
from .schedule import DINNER_OPEN_MIN, LUNCH_OPEN_MIN


CURATOR_PROMPT = """你是景点策展专家，不是行程写手。只从给出的候选 ID 中选择地点。
输出 JSON：{"selected":[{"candidate_id":"台账原ID","reason":"不超过20字","preferences":["对应偏好"]}],"excluded":[{"candidate_id":"ID","reason":"不超过15字"}]}
规则：
1. 必须保留用户必去点；不要创造 ID、坐标、费用、营业时间或完整日程。
2. 按偏好选择，普通公园/广场不能仅因评分高挤掉主题地点；无偏好才优先代表性。
3. 同一天可游的邻近点无需你分组，程序会计算。输出不超过 1000 字，只输出 JSON。
"""


def curator_view(needs: dict[str, Any], pois: dict[str, dict], limit: int = 48) -> str:
    rows = []
    for name, poi in pois.items():
        kind = str(poi.get("type") or "").split(";")[0]
        if kind in ("餐饮服务", "住宿服务", "交通设施服务"):
            continue
        rows.append({"candidate_id": name, "type": kind,
                     "rating": poi.get("rating"), "query": poi.get("q"),
                     "open_time": poi.get("opentime")})
        if len(rows) >= limit:
            break
    import json
    return json.dumps({"needs": needs, "candidates": rows}, ensure_ascii=False)


def parse_curation(raw: Any, pois: dict[str, dict], needs: dict[str, Any],
                   max_count: int) -> tuple[list[str], list[str]]:
    """未注册 ID、餐宿和交通枢纽不进入景点集合；必去点由代码兜底。"""
    selected: list[str] = []
    warnings: list[str] = []
    rows = raw.get("selected", []) if isinstance(raw, dict) else []
    for row in rows:
        name = row.get("candidate_id") if isinstance(row, dict) else None
        if name not in pois:
            warnings.append(f"策展引用未注册候选：{name}")
            continue
        kind = str(pois[name].get("type") or "")
        if kind.startswith(("餐饮服务", "住宿服务", "交通设施服务")):
            warnings.append(f"策展类别不符，已排除：{name}")
            continue
        if name not in selected:
            selected.append(name)
    for wanted in needs.get("must_visit") or []:
        match = next((n for n in pois if wanted == n or wanted in n or n in wanted), None)
        if match and match not in selected:
            selected.insert(0, match)
        elif not match:
            warnings.append(f"必去点没有匹配到台账：{wanted}")
    if len(selected) > max_count:
        selected = selected[:max_count]
    return selected, warnings


def kind_of(poi: dict[str, Any]) -> str:
    return str(poi.get("type") or "").split(";")[0]


def brand_of(name: str) -> str:
    return re.split(r"[（(]", name, maxsplit=1)[0]


def hospitality_for_day(day_names: list[str], pois: dict[str, dict],
                        distance: Callable[[dict, dict], float], *, next_day: list[str] | None = None,
                        used_brands: set[str] | None = None,
                        core_food_preferences: list[str] | None = None,
                        price_limits: dict[str, float] | None = None,
                        entry: str | None = None) -> dict[str, str | None]:
    """按增量绕行选择餐宿；明确偏好优先于没有证据的泛餐饮。

    高德 POI 人均只能作参考；选择阶段不把未知价当免费。
    entry 是当天的进入点（到达车站）：当天没有景点时它就是挑晚餐与住宿的锚点；
    午餐排在它与首站之间（到站后先吃饭）时，按到站后的动线挑。
    """
    entry = entry if entry in pois else None
    if not day_names and not entry:
        return {"lunch": None, "dinner": None, "hotel": None}
    preferences = core_food_preferences or []
    limits = price_limits or {}
    used_brands = used_brands if used_brands is not None else set()
    end = pois[day_names[-1]] if day_names else pois[entry]
    lunch_before = pois[entry] if entry else pois[day_names[0]]
    lunch_after = (pois[day_names[0]] if entry else
                   pois[day_names[min(1, len(day_names) - 1)]]) if day_names else pois[entry]

    def ranked(category: str, slot: str) -> list[tuple[tuple, str]]:
        candidates = []
        for name, poi in pois.items():
            if kind_of(poi) != category or brand_of(name) in used_brands:
                continue
            price = poi.get("price") or poi.get("cost")
            limit = limits.get(slot)
            over_known_limit = (price is not None and limit is not None and float(price) > limit)
            if slot == "lunch":
                detour = (distance(lunch_before, poi) + distance(poi, lunch_after)
                          - distance(lunch_before, lunch_after))
            else:
                detour = distance(end, poi)
                if slot == "hotel" and next_day:
                    detour += distance(poi, pois[next_day[0]])
            preferred = bool(food_preference_match(name, preferences)) if category == "餐饮服务" else False
            # 无法证明符合明确品类的候选排在可见名称命中的候选后；未知价不作零成本优势。
            score = (over_known_limit, category == "餐饮服务" and bool(preferences) and not preferred,
                     price is None, round(detour, 6), name)
            candidates.append((score, name))
        return sorted(candidates)

    lunch_rows = ranked("餐饮服务", "lunch")
    lunch = lunch_rows[0][1] if lunch_rows else None
    if lunch:
        used_brands.add(brand_of(lunch))
    dinner_rows = ranked("餐饮服务", "dinner")
    dinner = dinner_rows[0][1] if dinner_rows else None
    if dinner:
        used_brands.add(brand_of(dinner))
    hotel_rows = ranked("住宿服务", "hotel")
    return {"lunch": lunch, "dinner": dinner, "hotel": hotel_rows[0][1] if hotel_rows else None}


def repair_day_hospitality(groups: list[dict[str, Any]], pois: dict[str, dict],
                           core_food_preferences: list[str] | None = None) -> list[str]:
    """营业替换后移除同一餐次的重复地点，保持最终相邻对最小且真实。"""
    repairs = []
    for day in groups:
        seen = set()
        items = []
        for item in day["items"]:
            if item.get("type") == "meal" and item["name"] in seen:
                repairs.append(f"day{day['day']} 删除重复餐次：{item['name']}")
                continue
            items.append(item)
            if item.get("type") == "meal":
                seen.add(item["name"])
        day["items"] = items
    return repairs


def preference_coverage(groups: list[dict[str, Any]], preferences: list[str]) -> dict[str, Any]:
    coverage = {}
    for preference in preferences:
        hits = [{"day": day["day"], "name": item["name"]}
                for day in groups for item in day["items"] if item.get("type") == "meal"
                and food_preference_match(item["name"], [preference])]
        coverage[preference] = {"status": "satisfied" if hits else "unsatisfied", "matches": hits,
                                "reason": "" if hits else "最终餐饮中没有可证明匹配该品类的真实候选"}
    return coverage


def deterministic_day_items(day: dict[str, Any], names: list[str], pois: dict[str, dict],
                            hospitality: dict[str, str | None], intercity: bool,
                            first: bool, last: bool, origin: str = "", city: str = "",
                            arrival: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """生成可被校验的草稿；时间为排程初值，未知费用不填。

    arrival 是到达日的实测起点（`{"start": 分钟, "lunch_first": 是否先用餐}`）：草稿从这个时刻
    排起，营业冲突的替换才按真实到达判断；不给时沿用 09:00。"""
    items: list[dict[str, Any]] = []
    clock = arrival["start"] if arrival else 9 * 60

    def add(kind: str, name: str, duration: int, tip: str = "", slot: str = "") -> None:
        nonlocal clock
        if name not in pois:
            return
        poi = pois[name]
        start = clock
        if kind == "meal":
            # 餐次钳制与 schedule_day 同一套规则。草稿时间只用来判营业冲突，不钳的话晚餐落在
            # 午休段（15:30–16:30），附近"午休到 17:00"的正餐店全被判冲突，最后换成全城
            # 唯一全天营业又没用过的一家（2026-12-19 苏州实测：晚餐被换到 44 公里外的农家乐）。
            start = max(start, DINNER_OPEN_MIN if slot == "dinner" else LUNCH_OPEN_MIN)
        end = start + duration
        items.append({"name": name, "type": kind, "start_time": f"{start // 60:02d}:{start % 60:02d}",
                      "end_time": f"{end // 60:02d}:{end % 60:02d}", "transport": "",
                      "cost": (poi.get("price") or poi.get("cost")) if kind in ("meal", "hotel") else None,
                      "tip": tip, "source": "amap", **({"slot": slot} if slot else {})})
        clock = end

    if first and intercity:
        items.insert(0, {"name": f"{origin or '出发地'}→{city or '目的地'}", "type": "transit",
                         "start_time": None, "end_time": None,
                         "transport": "城际交通，班次、时刻与票价待核实",
                         "cost": None, "tip": "", "source": "none", "path_status": "cross_city"})
    lunch_first = bool(arrival and arrival.get("lunch_first"))
    if lunch_first and hospitality.get("lunch"):
        add("meal", hospitality["lunch"], 60, "到达后先用餐", "lunch")
    for idx, name in enumerate(names):
        add("attraction", name, 90)
        if idx == 0 and not lunch_first and hospitality.get("lunch"):
            add("meal", hospitality["lunch"], 60, "按当天动线选择", "lunch")
    if hospitality.get("dinner"):
        add("meal", hospitality["dinner"], 60, "", "dinner")
    if not last and hospitality.get("hotel"):
        add("hotel", hospitality["hotel"], 0)
    if last and intercity:
        items.append({"name": f"{city or '目的地'}→{origin or '出发地'}", "type": "transit",
                      "start_time": None, "end_time": None,
                      "transport": "城际返程，班次、时刻与票价待核实",
                      "cost": None, "tip": "", "source": "none", "path_status": "cross_city"})
    return items
