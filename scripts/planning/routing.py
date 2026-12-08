"""策展后的纯几何分天，不再按检索词二次筛选。"""

from __future__ import annotations

from typing import Any

from .geo import (BALANCE_MAX_KM, SIGHTS_MAX_PER_DAY, SIGHTS_MIN_PER_DAY,
                  cluster_by_days, km_between, merge_with_audit, open_path, path_km)


def order_selected(selected: list[str], pois: dict[str, dict], days: int,
                   adcode: str | None) -> dict[str, Any]:
    days = max(1, days)
    names, merges = merge_with_audit(selected, pois)
    outliers = [n for n in names if all(km_between(pois[n], pois[m]) > BALANCE_MAX_KM
                                       for m in names if m != n)]
    pool = [n for n in names if n not in outliers]
    groups = cluster_by_days(pool, pois, days)
    result = []
    spare = []
    for i, group in enumerate(groups, 1):
        sequence = open_path(group, pois)
        result.append({"day": i, "names": sequence[:SIGHTS_MAX_PER_DAY],
                       "km": round(path_km(sequence, pois), 1)})
        spare.extend(sequence[SIGHTS_MAX_PER_DAY:])
    thin = [d["day"] for d in result if len(d["names"]) < SIGHTS_MIN_PER_DAY]
    insufficient = [{"day": d["day"], "available": len(d["names"]),
                     "minimum": SIGHTS_MIN_PER_DAY, "reason": "insufficient_curated_candidates"}
                    for d in result if len(d["names"]) < SIGHTS_MIN_PER_DAY]
    return {"days": result, "outliers": outliers, "thin_days": sorted(thin),
            "insufficient_days": insufficient, "sight_merges": merges,
            "selected": list(selected), "merged": names, "spare": spare}
