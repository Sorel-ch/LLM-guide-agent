"""策展后的纯几何分天，不再按检索词二次筛选。"""

from __future__ import annotations

from typing import Any

from .geo import (BALANCE_MAX_KM, SIGHTS_MAX_PER_DAY, SIGHTS_MIN_PER_DAY,
                  cluster_by_days, km_between, merge_with_audit, open_path, path_km)


def backfill_thin_days(result: list[dict[str, Any]], pool: list[str], pois: dict[str, dict],
                       spare: list[str]) -> list[dict[str, Any]]:
    """薄日补位（安全网）：分天后仍不足每日下限的那天，从"没被选上"的本市候选里取最近的补上。

    策展模型偶尔少选（12-08 四城成都只选 4 个，上限 9），那天就只剩一顿饭。
    补位优先用分天裁下来的备选（spare，本来就是已选点），再用台账里没入选的景点；
    只在 BALANCE_MAX_KM 以内补，离群点不为凑数搬过来。补了谁写进返回值，由调用方落
    sources.routing——用户要能看出"这几个是代码补的，不是策展选的"。
    """
    added: list[dict[str, Any]] = []
    placed = {n for d in result for n in d["names"]}
    for day in result:
        while len(day["names"]) < SIGHTS_MIN_PER_DAY:
            # 先吃当天自己裁下来的备选，再吃别的天的；最后才用没入选的候选。
            extras = [n for n in spare if n not in placed] + [n for n in pool if n not in placed]
            if not day["names"]:
                break       # 一个点都没有的那天没有"最近"可言，交给 thin_days 如实报
            near = min(extras,
                       key=lambda n: (min(km_between(pois[n], pois[x]) for x in day["names"]), n),
                       default=None)
            if near is None:
                break
            gap = min(km_between(pois[near], pois[x]) for x in day["names"])
            if gap > BALANCE_MAX_KM:
                break
            day["names"] = open_path(day["names"] + [near], pois)
            placed.add(near)
            if near in spare:
                spare.remove(near)
            day["km"] = round(path_km(day["names"], pois), 1)
            added.append({"day": day["day"], "name": near, "reason": "backfill",
                          "source": "spare" if near not in pool else "ledger", "km": round(gap, 2)})
    return added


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
    # 补位池：本市、能当景点、没被策展选上的真实候选。餐饮/住宿/交通枢纽不算数。
    unused = [n for n, p in pois.items()
              if n not in names and str(p.get("type") or "").split(";")[0] in ("风景名胜", "科教文化")
              and (not adcode or str(p.get("adcode") or "")[:4] == str(adcode)[:4])]
    backfilled = backfill_thin_days(result, unused, pois, spare)
    thin = [d["day"] for d in result if len(d["names"]) < SIGHTS_MIN_PER_DAY]
    insufficient = [{"day": d["day"], "available": len(d["names"]),
                     "minimum": SIGHTS_MIN_PER_DAY, "reason": "insufficient_curated_candidates"}
                    for d in result if len(d["names"]) < SIGHTS_MIN_PER_DAY]
    return {"days": result, "outliers": outliers, "thin_days": sorted(thin),
            "insufficient_days": insufficient, "sight_merges": merges, "backfilled": backfilled,
            "selected": list(selected), "merged": names, "spare": spare}
