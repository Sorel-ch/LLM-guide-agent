"""只读历史行程审计。这里只报告可证明的问题，不猜缺失事实。"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from typing import Any

from .models import PlanDocument, ValidationIssue, adapt_legacy_plan


TIME_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)")
WINDOW_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)\s*[-–~]\s*([01]?\d|2[0-4]):([0-5]\d)")


def minutes(value: str | None) -> int | None:
    match = TIME_RE.search(value or "")
    return int(match[1]) * 60 + int(match[2]) if match else None


def opening_windows(value: str | None) -> list[tuple[int, int]]:
    """返回当天可解析的时间窗；跨午夜保留结束小于开始的语义。"""
    return [(int(a) * 60 + int(b), int(c) * 60 + int(d))
            for a, b, c, d in WINDOW_RE.findall(value or "")]


def overlaps_open(start: int, end: int, window: tuple[int, int]) -> bool:
    lo, hi = window
    if hi == 1440:
        hi = 1439
    if hi < lo:  # 16:00-02:00：营业跨到次日。
        return end > lo or start < hi
    return start < hi and end > lo


def visit_fits_open(item: dict[str, Any]) -> bool | None:
    start, end = minutes(item.get("start_time")), minutes(item.get("end_time"))
    windows = opening_windows(item.get("open_time"))
    if start is None or not windows:
        return None
    if end is None or end <= start:
        end = start + 1
    return any(overlaps_open(start, end, w) for w in windows)


def issue(code: str, message: str, *, day: int | None = None,
          item_id: str | None = None, severity: str = "warning") -> ValidationIssue:
    return ValidationIssue(code=code, message=message, day=day, item_id=item_id,
                           severity=severity)  # type: ignore[arg-type]


def audit_plan(raw: dict[str, Any]) -> dict[str, Any]:
    from .schedule import RAIL_BOARD_BUFFER_MIN, hhmm
    plan = adapt_legacy_plan(raw)
    issues: list[ValidationIssue] = []
    seen: dict[str, int] = {}
    path_hashes: set[str] = set()
    path_counts: Counter[str] = Counter()
    item_count = unknown_cost = 0
    unknown: Counter[str] = Counter()
    per_day: list[dict[str, Any]] = []
    # curated 管线承诺城际段有 12306 实测班次（sources.rail 留有选班记录）；legacy 的城际段只是信息条，不要求。
    rail_scheduled = bool((raw.get("sources") or {}).get("rail"))

    if not plan.degraded:
        expected = plan.requested_days or plan.days_count
        actual = [d.day for d in plan.days]
        if actual != list(range(1, len(actual) + 1)) or (expected and expected != len(actual)):
            issues.append(issue("day_count", f"需求 {expected} 天，实际分组为 {actual}", severity="error"))
        if not actual:
            issues.append(issue("no_itinerary", "没有可交付的真实行程", severity="error"))

    if plan.budget_summary and plan.budget_summary.over_budget:
        issues.append(issue("over_budget", f"已知全程费用 {plan.budget_summary.known_total} 元超过预算 {plan.budget_yuan} 元",
                            severity="error"))
    if plan.budget_summary:
        lodging = plan.budget_summary.categories.get("lodging")
        intercity = plan.budget_summary.categories.get("intercity_transport")
        if lodging and lodging.unknown_item_ids:
            issues.append(issue("unknown_lodging_price", "住宿未取得可靠房价，预算需另行预留"))
        if intercity and intercity.unknown_item_ids:
            issues.append(issue("unknown_intercity_price", "城际交通未取得可靠票价，预算需另行预留"))
    if plan.requirements and plan.requirements.get("intercity"):
        origin = str(plan.requirements.get("origin_city") or plan.requirements.get("origin") or "")
        expected_legs = {f"{origin}→{plan.destination}", f"{plan.destination}→{origin}"}
        actual_legs = {item.name for day in plan.days for item in day.timeline
                       if item.type == "transit" and item.path_status == "cross_city"}
        for missing in expected_legs - actual_legs:
            issues.append(issue("intercity_missing", f"缺少跨城行程：{missing}", severity="error"))
    for day in plan.days:
        previous_end: int | None = None
        previous_stop = None
        missing_local_leg = False
        raw_day = next((d for d in raw.get("days", []) if d.get("day") == day.day), {})
        if not plan.degraded and not raw_day.get("timeline") and not raw_day.get("items"):
            issues.append(issue("empty_day", f"第 {day.day} 天没有足够的真实候选，未生成空白行程",
                                day=day.day, severity="error"))
        for idx, item in enumerate(day.timeline):
            item_id = item.item_id or f"d{day.day}-i{idx}"
            item_count += 1
            if item.cost is None and item.type != "transit":
                unknown_cost += 1
            if item.type != "hotel":
                key = item.name.strip().lower()
                if key in seen:
                    issues.append(issue("duplicate_place", f"与第 {seen[key]} 天重复：{item.name}",
                                        day=day.day, item_id=item_id))
                else:
                    seen[key] = day.day
            fits = visit_fits_open(item.model_dump())
            if fits is False:
                issues.append(issue("opening_conflict",
                                    f"{item.name} 的安排不在已记录营业时间内：{item.open_time}",
                                    day=day.day, item_id=item_id))
            start, end = minutes(item.start_time), minutes(item.end_time)
            if item.type == "transit" and item.path_status == "cross_city":
                if start is not None and end is not None and end <= start:
                    # 夜行车次跨午夜到达：提醒"次日到达"，别让读者以为当天晚上就到了。
                    issues.append(issue("overnight_arrival",
                                        f"{item.name} 是夜行车次，{item.end_time} 为次日到达时刻",
                                        day=day.day, item_id=item_id))
                if start is None and rail_scheduled:
                    issues.append(issue("intercity_schedule_unverified",
                                        f"城际段 {item.name} 未取得 12306 实测班次，时刻待核实",
                                        day=day.day, item_id=item_id))
                elif start is not None and idx > 0 and previous_end is not None:
                    # 返程：发车时刻要晚于"抵达车站"（前一项的结束，含赴站实测腿）+ 进站余量
                    slack = start - previous_end
                    if slack < RAIL_BOARD_BUFFER_MIN:
                        issues.append(issue(
                            "return_transfer_tight",
                            (f"返程班次 {item.start_time} 发车，早于抵达车站的 {hhmm(previous_end)}"
                             if slack < 0 else
                             f"返程班次 {item.start_time} 发车，距抵达车站只有 {slack} 分钟，"
                             f"不足 {RAIL_BOARD_BUFFER_MIN} 分钟进站余量")
                            + "：需压缩末日行程或改次日返程",
                            day=day.day, item_id=item_id,
                            severity="error" if slack < 0 else "warning"))
            if start is not None and end is not None and end <= start and item.type != "transit":
                issues.append(issue("time_order", f"{item.name} 的结束时间不晚于开始时间",
                                    day=day.day, item_id=item_id))
            if start is not None and previous_end is not None and start < previous_end:
                issues.append(issue("time_overlap", f"{item.name} 与前一项时间重叠",
                                    day=day.day, item_id=item_id))
            if end is not None:
                previous_end = end
            if item.path:
                digest = hashlib.md5(json.dumps(item.path, separators=(",", ":")).encode()).hexdigest()
                path_hashes.add(digest)
            if item.path_status:
                path_counts[item.path_status] += 1
            if item.type == "transit":
                from .legs import split_leg_names
                parts = split_leg_names(item.model_dump())
                if previous_stop and len(parts) == 2 and item.path_status != "cross_city":
                    if parts[0] != previous_stop.name:
                        issues.append(issue("leg_endpoint_mismatch",
                                            f"交通段起点 {parts[0]} 与前一停留点 {previous_stop.name} 不一致",
                                            day=day.day, item_id=item_id, severity="error"))
                    if item.path_status == "missing":
                        missing_local_leg = True
                previous_stop = None
            elif item.location:
                if previous_stop and previous_stop.location:
                    issues.append(issue("adjacent_leg_missing",
                                        f"{previous_stop.name}→{item.name} 没有本地交通段",
                                        day=day.day, item_id=item_id, severity="error"))
                previous_stop = item
            else:
                previous_stop = item
        if not plan.degraded:
            preferences = (plan.requirements or {}).get("core_food_preferences") or []
            for preference, coverage in plan.requirement_coverage.items():
                if preference in preferences and coverage.get("status") == "unsatisfied":
                    issues.append(issue("core_preference_unsatisfied",
                                        f"核心偏好未满足：{preference}", severity="error"))
        if missing_local_leg:
            issues.append(issue("local_leg_unmeasured", "当天有相邻路段未取得实测路线",
                                day=day.day, severity="error"))
        if not plan.degraded:
            if "sights" not in raw_day:
                unknown["sights"] += 1
            elif not 2 <= day.sights <= 3:
                issues.append(issue("sights_count", f"当天记录为 {day.sights} 个景点，目标为 2~3 个",
                                    day=day.day))
        day_issues = sum(1 for x in issues if x.day == day.day)
        per_day.append({"day": day.day, "sights": day.sights, "route_km": day.route_km,
                        "detour_ratio": day.detour_ratio, "issues": day_issues})

    return {
        "plan_id": plan.plan_id,
        "degraded": plan.degraded,
        "days": per_day,
        "items": item_count,
        "unknown_cost_non_transit": unknown_cost,
        "unknown": dict(unknown),
        "unique_paths": len(path_hashes),
        "path_status": dict(path_counts),
        "issues": [x.model_dump(exclude_none=True) for x in issues],
        "issue_counts": dict(Counter(x.code for x in issues)),
    }
