"""用户需求快照与保守的核心偏好保留。

这里不做自由文本意图理解；只保护模型容易泛化掉的明确饮食原词。
"""

from __future__ import annotations

import re
from typing import Any


CORE_FOOD_TERMS = ("火锅", "烧烤", "海鲜", "素食", "小吃", "早茶", "面食", "咖啡", "甜品")
CORE_FOOD_DISHES = ("烤鸭", "生煎", "小笼包", "担担面", "热干面", "东坡肉", "松鼠桂鱼")


def preserve_core_preferences(needs: dict[str, Any], question: str = "") -> dict[str, Any]:
    """保留明确品类，不把用户所有菜名都当成全网检索关键词。"""
    found = [term for term in (*CORE_FOOD_TERMS, *CORE_FOOD_DISHES)
             if term and term in str(question or "")]
    needs["core_food_preferences"] = list(dict.fromkeys(
        [str(x) for x in (needs.get("core_food_preferences") or []) if str(x)] + found))
    themes = [str(x) for x in (needs.get("themes") or []) if str(x)]
    for term in needs["core_food_preferences"]:
        if term not in themes:
            themes.append(term)
    needs["themes"] = themes[:6]
    return needs


def requirements_snapshot(needs: dict[str, Any]) -> dict[str, Any]:
    keys = ("days", "intercity", "party_size", "budget_yuan", "themes", "must_visit",
            "origin", "origin_city", "destination_city", "start_date", "core_food_preferences")
    return {key: needs.get(key) for key in keys if needs.get(key) not in (None, "", [])}


def food_preference_match(name: str, preferences: list[str]) -> list[str]:
    """只认可见名称中的明确品类；无法证明时返回空，不编造菜系标签。"""
    return [p for p in preferences if re.search(re.escape(p), str(name or ""), re.I)]
