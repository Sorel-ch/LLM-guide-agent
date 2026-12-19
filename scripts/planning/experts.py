"""窄职责策展：LLM 只选择真实候选，代码负责餐宿与时间。"""

from __future__ import annotations

import re
from typing import Any, Callable

from .audit import visit_fits_open
from .requirements import food_preference_match
from .schedule import (DINNER_LAST_MIN, DINNER_OPEN_MIN, LUNCH_LAST_MIN, LUNCH_OPEN_MIN, hhmm)


CURATOR_PROMPT = """你是景点策展专家，不是行程写手。只从给出的候选 ID 中选择地点。
输出 JSON：{"selected":[{"candidate_id":"台账原ID","reason":"不超过20字","preferences":["对应偏好"]}],"excluded":[{"candidate_id":"ID","reason":"不超过15字"}]}
规则：
1. 必须保留用户必去点；不要创造 ID、坐标、费用、营业时间或完整日程。
2. 按偏好选择，普通公园/广场不能仅因评分高挤掉主题地点；无偏好才优先代表性。
3. 同一天可游的邻近点无需你分组，程序会计算。输出不超过 1000 字，只输出 JSON。
4. 数量：按 needs 里 days 的天数，每天选 3 个、至少 2 个（三天就是 6~9 个）。值得去的候选不够时才少选；
   同一地点的入口、码头、游客中心不要各占一个名额。选少了，那天就只剩吃饭。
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


# 餐次的时段：与 schedule_day 的钳制、到达日预裁（14:00 后到不吃午饭、20:00 后到不吃晚饭）是同一组边界。
SLOT_WINDOW = {"lunch": (LUNCH_OPEN_MIN, LUNCH_LAST_MIN), "dinner": (DINNER_OPEN_MIN, DINNER_LAST_MIN)}

# 就近补查的触发线（直线距离）。依据是 12-08 四城与 12-13/12-19 的产物：餐宿离当天景点 1.5 km 内的
# 日子折返比多在 1.0~1.2，杭州 2.0~2.6 km 那天 1.48，4 km 以上 1.9 以上（苏州 4.2/5.0 km → 1.93，
# 杭州 12-13 六顿里五顿在 6 km 外的钱江新城 → 1.95/2.99/1.79）。住宿看的是"末站 → 酒店 → 次日首站"的绕行。
NEARBY_MEAL_KM = 2.0
NEARBY_HOTEL_KM = 4.0
# 高德餐饮类目里不当正餐的：冷饮店、咖啡厅、茶艺馆、糕饼店、甜品店。
# 午餐晚餐不排它们——就近补查把这一片的店都捞进台账之后，蜜雪冰城（人均 8 元）被排成了午餐、
# 咖啡厅成了晚餐（2026-12-19 武汉实测）。小吃快餐不在其列：热干面、豆皮这类就是当地的一顿饭。
NOT_A_MEAL_RE = re.compile(r"冷饮店|咖啡厅|茶艺馆|糕饼店|甜品店")


def is_meal_venue(poi: dict[str, Any]) -> bool:
    return not NOT_A_MEAL_RE.search(str(poi.get("type") or ""))


def serves_slot(poi: dict[str, Any], slot: str) -> bool | None:
    """这个餐次的时段里营不营业。没有可解析的营业时间时返回 None：照旧可选，
    冲突留给事后的营业修复。"""
    lo, hi = SLOT_WINDOW[slot]
    return visit_fits_open({"start_time": hhmm(lo), "end_time": hhmm(hi),
                            "open_time": poi.get("opentime")})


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
    选餐先看这个时段营不营业：12-08 四城实测，选餐不看营业时间，午休到 17:00 的店被排了午餐，
    再靠事后的营业修复换掉，一换就换到别的片区。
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

    def ranked(category: str, slot: str, strict: bool = True) -> list[tuple[tuple, str]]:
        candidates = []
        for name, poi in pois.items():
            if kind_of(poi) != category or brand_of(name) in used_brands:
                continue
            # 冷饮店、咖啡厅这类不当正餐，离景点再近、人均再低也不选：宁可这一餐空着
            # （调用方会据此再搜一次周边），也不拿一杯奶茶当午餐。
            if category == "餐饮服务" and not is_meal_venue(poi):
                continue
            # 这个时段不营业的先不选；一家都不营业时才放开（由调用方再排一次）
            if strict and category == "餐饮服务" and serves_slot(poi, slot) is False:
                continue
            price = poi.get("price") or poi.get("cost")
            limit = limits.get(slot)
            over_known_limit = (price is not None and limit is not None and float(price) > limit)
            if slot == "lunch":
                detour = (distance(lunch_before, poi) + distance(poi, lunch_after)
                          - distance(lunch_before, lunch_after))
                nearest = min(distance(poi, lunch_before), distance(poi, lunch_after))
            else:
                detour = distance(end, poi)
                nearest = detour
                if slot == "hotel" and next_day:
                    detour += distance(poi, pois[next_day[0]])
            preferred = bool(food_preference_match(name, preferences)) if category == "餐饮服务" else False
            # 先分远近两档，同一档里有价的在前：有价只说明预算好估，不该压过"就在旁边"。
            # 12-19 武汉实测，凌波门旁边搜到了馆子，晚餐却排到江对岸 5.4 公里外一家人均 8 元的
            # 烧饼铺——已知价的候选一律排在未知价前面，隔多远都照排。住宿那档看的是绕行。
            far = (detour if slot == "hotel" else nearest) > (NEARBY_HOTEL_KM if slot == "hotel" else NEARBY_MEAL_KM)
            # 无法证明符合明确品类的候选排在可见名称命中的候选后；未知价不作零成本优势。
            score = (over_known_limit, category == "餐饮服务" and bool(preferences) and not preferred,
                     far, price is None, round(detour, 6), name)
            candidates.append((score, name))
        return sorted(candidates)

    def pick(category: str, slot: str) -> str | None:
        rows = ranked(category, slot)
        if not rows and category == "餐饮服务":
            rows = ranked(category, slot, strict=False)
        return rows[0][1] if rows else None

    lunch = pick("餐饮服务", "lunch")
    if lunch:
        used_brands.add(brand_of(lunch))
    dinner = pick("餐饮服务", "dinner")
    if dinner:
        used_brands.add(brand_of(dinner))
    return {"lunch": lunch, "dinner": dinner, "hotel": pick("住宿服务", "hotel")}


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
