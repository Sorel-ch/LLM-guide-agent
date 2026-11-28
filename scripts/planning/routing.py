"""策展后的纯几何分天，不再按检索词二次筛选。"""

from __future__ import annotations

from typing import Any

from .geo import (BALANCE_MAX_KM, SIGHTS_MAX_PER_DAY, SIGHTS_MIN_PER_DAY,
                  cluster_by_days, km_between, merge_same_place, open_path, path_km)


def order_selected(selected: list[str], pois: dict[str, dict], days: int,
                   adcode: str | None) -> dict[str, Any]:
    names = merge_same_place(selected, pois)
    outliers = [n for n in names if all(km_between(pois[n], pois[m]) > BALANCE_MAX_KM
                                       for m in names if m != n)]
    pool = [n for n in names if n not in outliers]
    groups = cluster_by_days(pool, pois, days)
    result = []
    for i, group in enumerate(groups, 1):
        sequence = open_path(group, pois)
        result.append({"day": i, "names": sequence[:SIGHTS_MAX_PER_DAY],
                       "km": round(path_km(sequence, pois), 1)})
    thin = [d["day"] for d in result if len(d["names"]) < SIGHTS_MIN_PER_DAY]
    thin += list(range(len(result) + 1, days + 1))
    return {"days": result, "outliers": outliers, "thin_days": thin,
            "spare": [n for d in groups for n in d[SIGHTS_MAX_PER_DAY:]]}
