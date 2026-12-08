"""运行中的语义校验与局部修复，不把问题重新丢给长文生成。"""

from __future__ import annotations

import re
from typing import Any

from .audit import minutes, visit_fits_open
from .experts import brand_of, kind_of
from .geo import km_between
from .requirements import food_preference_match


KIND_BY_CATEGORY = {"餐饮服务": "meal", "住宿服务": "hotel", "交通设施服务": "transit"}


def correct_item_types(groups: list[dict[str, Any]], pois: dict[str, dict]) -> list[str]:
    warnings = []
    for day in groups:
        for item in day["items"]:
            poi = pois.get(item.get("name"))
            if not poi or item.get("type") == "transit":
                continue
            actual = KIND_BY_CATEGORY.get(kind_of(poi))
            if actual == "transit" and item.get("type") != "transit":
                # 不能仅改标签把车站变成移动段：必须替换为真实的同类型候选。
                warnings.append(f"day{day['day']} 交通设施不能作为{item['type']}：{item['name']}")
                continue
            if actual and item["type"] != actual:
                warnings.append(f"day{day['day']} 按台账将 {item['name']} 从 {item['type']} 改为 {actual}")
                item["type"] = actual
    return warnings


def opening_conflicts(groups: list[dict[str, Any]], pois: dict[str, dict]) -> list[dict[str, Any]]:
    conflicts = []
    for day in groups:
        for item in day["items"]:
            poi = pois.get(item.get("name"), {})
            probe = {**item, "open_time": poi.get("opentime")}
            if visit_fits_open(probe) is False:
                conflicts.append({"day": day["day"], "item": item,
                                  "open_time": poi.get("opentime")})
    return conflicts


def repair_opening(groups: list[dict[str, Any]], pois: dict[str, dict],
                   used_names: set[str] | None = None,
                   core_food_preferences: list[str] | None = None) -> list[str]:
    """在最终停留点确定前，按偏好和当日增量绕行替换营业冲突。"""
    repairs = []
    used = used_names if used_names is not None else {i["name"] for d in groups for i in d["items"]}
    for conflict in opening_conflicts(groups, pois):
        item = conflict["item"]
        day = next(d for d in groups if d["day"] == conflict["day"])
        category = kind_of(pois.get(item["name"], {}))
        index = day["items"].index(item)
        previous = next((pois[i["name"]] for i in reversed(day["items"][:index]) if i["name"] in pois), None)
        following = next((pois[i["name"]] for i in day["items"][index + 1:] if i["name"] in pois), None)
        candidates = []
        for name, poi in pois.items():
            if name in used or kind_of(poi) != category:
                continue
            probe = {**item, "open_time": poi.get("opentime")}
            if visit_fits_open(probe) is False:
                continue
            detour = (km_between(previous, poi) if previous else 0) + (km_between(poi, following) if following else 0)
            preference_miss = bool(category == "餐饮服务" and core_food_preferences
                                   and not food_preference_match(name, core_food_preferences))
            candidates.append(((preference_miss, round(detour, 6), name), name))
        if candidates:
            replacement = min(candidates)[1]
            repairs.append(f"day{conflict['day']} {item['name']} → {replacement}（营业时间冲突）")
            used.discard(item["name"])
            used.add(replacement)
            poi = pois[replacement]
            item.update(name=replacement, cost=poi.get("price") or poi.get("cost"), source="amap",
                        intro_source=None, price_source=None, price_evidence=None)
    return repairs


def validate_groups(groups: list[dict[str, Any]], pois: dict[str, dict],
                    needs: dict[str, Any]) -> list[dict[str, Any]]:
    """生成前端可展示的 issue；跨日同酒店不是重复。"""
    from .audit import audit_plan
    raw = {"plan_id": "draft", "days_count": int(needs.get("days") or len(groups)),
           "days": [{**d, "sights": sum(i["type"] == "attraction" for i in d["items"])} for d in groups]}
    return audit_plan(raw)["issues"]


def transport_duration(item: dict[str, Any]) -> int | None:
    match = re.search(r"(\d+)\s*分", item.get("transport") or "")
    return int(match[1]) if match else None
