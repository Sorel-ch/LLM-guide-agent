"""费用按证据汇总；未知价格绝不按免费计入。

口径（2026-11-23 起）：
- 单条 cost 是**单价**：门票/城际车票是每人一份，餐饮是人均，住宿是每间每晚。
- `known_total` 按 party_size 放大成**全程总费用**：门票、餐饮、市内/城际交通乘人数，
  住宿按间不乘人数（一间房住多人，间数不由人数线性决定，保持每晚一份）。
- `target` 是用户报的全程总预算，`over_budget` 拿总费用跟它比才有意义。
  旧产物没有 party_size 时按 1 人，行为与从前一致。
"""

from __future__ import annotations

from typing import Any

from .models import BudgetCategory, BudgetSummary, PlanDocument, adapt_legacy_plan


CATEGORY_BY_KIND = {"attraction": "attractions", "meal": "meals", "hotel": "lodging"}
# 随人数线性放大的类别：每人一张票、每人一顿饭、每人一张车票。
# 住宿（hotel）不在内——按间计，一间可住多人。
PER_PERSON_KINDS = {"attraction", "meal", "transit"}


def calculate_budget(plan: PlanDocument, party_size: int = 1) -> BudgetSummary:
    categories = {key: BudgetCategory() for key in
                  ("attractions", "meals", "lodging", "local_transport", "intercity_transport")}
    for day in plan.days:
        for idx, item in enumerate(day.timeline):
            item_id = item.item_id or f"d{day.day}-i{idx}"
            if item.item_id is None:
                item.item_id = item_id
            if item.type == "transit":
                category = "intercity_transport" if item.path_status == "cross_city" else "local_transport"
            else:
                category = CATEGORY_BY_KIND[item.type]
            bucket = categories[category]
            if item.cost is None:
                if item_id not in bucket.unknown_item_ids:
                    bucket.unknown_item_ids.append(item_id)
                continue
            # 门票/餐饮/交通乘人数；住宿按间不乘。
            multiplier = party_size if item.type in PER_PERSON_KINDS else 1
            bucket.known_subtotal += item.cost * multiplier
    unknown = list(dict.fromkeys(x for b in categories.values() for x in b.unknown_item_ids))
    total = sum(b.known_subtotal for b in categories.values())
    return BudgetSummary(categories=categories, known_total=total, unknown_item_ids=unknown,
                         party_size=party_size,
                         target=plan.budget_yuan,
                         over_budget=bool(plan.budget_yuan and total > plan.budget_yuan))


def enrich_plan(raw: dict[str, Any]) -> dict[str, Any]:
    """输出新质量与预算字段；历史方案不补造已校验的结论。

    只有本函数产出的才是新方案：显式打 schema_version=2。
    历史文件走 adapt_legacy_plan 内存适配，版本由 setdefault 推断，不回写。
    """
    from .audit import audit_plan
    from .models import SCHEMA_VERSION, QualityReport, ValidationIssue

    plan = adapt_legacy_plan(raw)
    plan.schema_version = SCHEMA_VERSION
    plan.budget_summary = calculate_budget(plan, party_size=plan.party_size)
    report = audit_plan(plan.model_dump(exclude_none=True))
    issues = [ValidationIssue.model_validate(i) for i in report["issues"]]
    plan.quality = QualityReport(schema_valid=True,
                                 feasible=not any(i.severity == "error" for i in issues),
                                 issues=issues)
    plan.degraded = plan.degraded or not plan.quality.feasible
    plan.budget_summary.requires_budget_check = bool(plan.budget_summary.unknown_item_ids)
    # 同时把审计的临时 ID 固定到条目，供编辑与费用待核实项对齐。
    for day in plan.days:
        for idx, item in enumerate(day.timeline):
            item.item_id = item.item_id or f"d{day.day}-i{idx}"
    return plan.model_dump(exclude_none=True)
