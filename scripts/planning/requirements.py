"""用户需求快照与保守的核心偏好保留。

这里不做自由文本意图理解；只保护模型容易泛化掉的明确饮食原词。
"""

from __future__ import annotations

import re
from typing import Any


CORE_FOOD_TERMS = ("火锅", "烧烤", "海鲜", "素食", "小吃", "早茶", "面食", "咖啡", "甜品")
CORE_FOOD_DISHES = ("烤鸭", "生煎", "小笼包", "担担面", "热干面", "东坡肉", "松鼠桂鱼")

# "当地/本地/特色 + 美食/小吃/菜"：用户要的是本地菜，不是随便一家馆子。
# 确定性记一个标记（不靠模型抽取）：成都实测"当地美食"的题目里排进了咖喱之家与日咖夜酒。
LOCAL_CUISINE_RE = re.compile(r"(?:当地|本地|特色|地道)(?:的)?(?:美食|小吃|菜|风味|餐厅|餐馆)")
# 高德餐饮类目里的非本地菜：只用于"用户点了本地菜"时排到后面，平时不影响选择。
FOREIGN_CUISINE_RE = re.compile(r"外国餐厅|西餐|日本菜|韩国料理|东南亚菜|意大利菜|法国菜|酒吧|咖啡厅|茶艺馆")


def has_local_cuisine(question: str, themes: list[str] | None = None) -> bool:
    """题目或主题里点了"当地美食"就算。不确定时不猜，只认这几个明确措辞。"""
    text = str(question or "") + " " + " ".join(str(t) for t in (themes or []))
    return bool(LOCAL_CUISINE_RE.search(text))


def preserve_core_preferences(needs: dict[str, Any], question: str = "") -> dict[str, Any]:
    """保留明确品类，不把用户所有菜名都当成全网检索关键词。"""
    found = [term for term in (*CORE_FOOD_TERMS, *CORE_FOOD_DISHES)
             if term and term in str(question or "")]
    needs["core_food_preferences"] = list(dict.fromkeys(
        [str(x) for x in (needs.get("core_food_preferences") or []) if str(x)] + found))
    themes = [str(x) for x in (needs.get("themes") or []) if str(x)]
    # 菜系标记在加核心词进 themes 之前判断：它只按用户自己的措辞认，不认代码追加进去的"小吃"。
    local = has_local_cuisine(question, themes)
    for term in needs["core_food_preferences"]:
        if term not in themes:
            themes.append(term)
    needs["themes"] = themes[:6]
    if local:
        needs["prefer_local_cuisine"] = True
    # 必去点里不许混进饮食词：模型澄清偶尔把"想体验当地火锅"写成 must_visit=["火锅"]，
    # 而 parse_curation 会把每个必去点按名字包含去台账里硬匹配一个候选插到最前——
    # "火锅"命中一家火锅店，策展真正的景点反而被挤掉（2026-12-20 成都真跑：策展只返回 1 个候选，
    # 还是那家火锅店）。饮食原词有 core_food_preferences 与检索位，不该占必去点。
    if needs.get("must_visit"):
        needs["must_visit"] = [m for m in needs["must_visit"]
                               if str(m) not in needs["core_food_preferences"]]
    return needs


def requirements_snapshot(needs: dict[str, Any]) -> dict[str, Any]:
    keys = ("days", "intercity", "party_size", "budget_yuan", "themes", "must_visit",
            "origin", "origin_city", "destination_city", "start_date", "core_food_preferences",
            "prefer_local_cuisine")
    return {key: needs.get(key) for key in keys if needs.get(key) not in (None, "", [])}


def food_preference_match(name: str, preferences: list[str]) -> list[str]:
    """只认可见名称中的明确品类；无法证明时返回空，不编造菜系标签。"""
    return [p for p in preferences if re.search(re.escape(p), str(name or ""), re.I)]
