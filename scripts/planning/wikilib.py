"""阶段 B1：本地读 wiki（0 次外部调用）。

顺序固定为先查 wiki 再用高德/网页搜索补数；这里只读，没有任何写库分支。
"""

from __future__ import annotations

import re
from typing import Callable

from .runtime import unwrap, wiki_mcp

WIKI_MAX_PAGES = 8          # 注入上下文的 wiki 页数
WIKI_MAX_CHARS = 14000      # wiki 块总预算


def wiki_bundle(needs: dict, total_chars: int = WIKI_MAX_CHARS) -> tuple[str, list[str]]:
    """本地读，零外部调用。返回注入 prompt 的知识块 + 命中页路径。

    search_pages 是按索引整行匹配的，`绍兴` 会把"北与绍兴市相邻"的台州页也捞进来，
    而标题不等于关键词的页基本只是顺带提到。所以先按"标题即关键词"排序，
    再把字符预算优先给主目录页——否则 6000 字符的整块截断会把城市页砍成半截。
    """
    city = needs.get("destination_city") or ""
    kws = [k for k in filter(None, [city, needs.get("origin"), *(needs.get("must_visit") or [])])]
    ranked: list[tuple[int, int, str]] = []  # (优先级, 首次出现序号, path)
    order = 0
    for kw in kws:
        hits = unwrap(wiki_mcp.search_pages(kw, limit=10))["data"]["results"]
        for h in hits[:8]:
            if not h["exists"]:
                continue
            stem = h["path"].rsplit("/", 1)[-1].removesuffix(".md")
            # 标题正好等于关键词的页（`cities/宁波.md`）要压过"前缀撞上"的页
            # （`pois/宁波博物馆.md`）：宁波那题实测每词只取前 4 条命中时，
            # 城市页被同名前缀的 POI 页挤了出去，see 表里的景点一个都没进检索。
            prio = 0 if stem == kw else (1 if stem.startswith(kw) else 2)
            if any(p[2] == h["path"] for p in ranked):
                continue
            ranked.append((prio, order, h["path"]))
            order += 1
    pages = [p for _, _, p in sorted(ranked, key=lambda x: (x[0], x[1]))][:WIKI_MAX_PAGES]
    if not pages:
        return "（知识库无相关页面）", []
    # 首屏页（一般是目的地城市页）要给够：它的 see 表里带着票价列，截断了等于白命中。
    # 原来的 `total - 2200*(n-1)` 在 8 页时算出负数，被 max(600, …) 兜成 600 字，
    # 宁波那题的城市页就是这么被截没的。
    first_budget = 4000
    per_extra = min(2200, max(600, (total_chars - first_budget) // max(1, len(pages) - 1)))
    texts: list[str] = []
    used = 0
    batch = unwrap(wiki_mcp.read_pages(pages))["data"]["pages"]
    for i, p in enumerate(batch):
        meta = p.get("meta") or {}
        warns = "；".join(meta.get("warnings") or [])
        budget = (total_chars - used - per_extra * (len(batch) - i - 1)
                  if i == 0 else per_extra)
        budget = max(first_budget if i == 0 else 600, budget)
        body = (p.get("content") or "")[:budget]
        used += len(body)
        texts.append(
            f"### {meta.get('path')}（{meta.get('type')}，valid_until={meta.get('valid_until')}）\n"
            f"{body}\n" + (f"[警告] {warns}\n" if warns else "")
        )
    return "\n\n".join(texts) or "（知识库无相关页面）", pages


SIGHT_ROW_RE = re.compile(r"^\|\s*(?:see|do|eat)\s*\|\s*([^|]{2,26}?)\s*\|", re.M)
# 车站在 see 表里也有行（"苏州北站是京沪高速铁路上的车站"）：站名有专门检索，
# 城际排程也会按 12306 的到站自己补查，取词时不占名额。
TRANSIT_ROW_RE = re.compile(r"(?:站|机场)$")


def _row_name(cell: str) -> str:
    """单元格里的地点本体：常见"秋瑾故居，含秋瑾烈士纪念碑"这种带说明的名字（绍兴页实测），
    整串拿去搜高德会搜不到；逗号/顿号/括号之前的部分才是地点本体。"""
    return re.split(r"[，,、；;（(]", cell.strip())[0].strip()


def city_sight_names(content: str) -> list[str]:
    """城市页 see/do/eat 表里的地点名，按表内顺序，去掉车站/机场行。"""
    names: list[str] = []
    for match in SIGHT_ROW_RE.finditer(content or ""):
        name = _row_name(match.group(1))
        if len(name) >= 2 and name not in ("缺", "-") and not TRANSIT_ROW_RE.search(name) \
                and name not in names:
            names.append(name)
    return names


def _city_page_content(city: str, read_pages: Callable | None) -> str:
    """目的地城市页的全文（本地读，0 次外部调用）；库里没有这一页时返回空串。"""
    if not city:
        return ""
    path = f"wiki/cities/{city}.md"
    read_pages = read_pages or wiki_mcp.read_pages
    batch = unwrap(read_pages([path]))["data"]["pages"]
    page = next((p for p in batch if (p.get("meta") or {}).get("path") == path), None)
    return str((page or {}).get("content") or "")


def wiki_sights(wiki_text: str, needs: dict, limit: int = 3, *,
                read_pages: Callable | None = None) -> list[str]:
    """从 wiki 取要去的地点名，交给高德换成坐标。

    这是"先 wiki 再高德"真正该长的样子：`{city}景点` 这种泛检索在高德那边返回的是一堆
    公园绿地（成都实测：9 个结果里 7 个是公园），模型照它排的行程全是免费公园，
    武侯祠、杜甫草堂这些 wiki 里明明有的景点反倒没有坐标、写成一串"交通待核实"。

    **城市页的景点表读全文，不读注入块**（2026-12-19）：表排在页面末尾，11-03 背景/交通
    换成维基百科长文后起点到了 4800 字以后（苏州 4913、成都 5214、武汉 4794，此前 1550~1805），
    而首屏页只注入约 4200 字。照着注入块解析，四城取词全是空，武侯祠、杜甫草堂、黄鹤楼
    从没进过台账，景点候选只剩 `{city}景点` 那 10 条加主题词。注入模型的块照旧截断。

    **只认目的地城市的页**：知识块里还会混进出发地城市与邻市页（`宁波` 那题实测捞进了
    杭州页与嘉兴页），照单全收就会拿"乌镇/西栅/南湖"去宁波检索，三发 POI 白打，
    而块里明明有 `wiki/pois/宁波博物馆.md`、`南塘老街.md` 两页却没被用，
    结果第二天的条目全没坐标、地图上只剩第一天。
    """
    city = needs.get("destination_city") or ""
    # 知识块是按页拼的（`### <路径>（<类型>，valid_until=…）`），先切回一页一段再判归属。
    sections = re.split(r"(?m)^### ", wiki_text)
    poi_names: list[str] = []
    see_names = city_sight_names(_city_page_content(city, read_pages))
    for sec in sections[1:]:
        header, _, body = sec.partition("\n")
        path = header.split("（")[0].strip()
        if not see_names and path.endswith(f"cities/{city}.md"):
            # 城市页读不到全文（库里没有这一页）才退回注入块里看得到的那几行。
            see_names = city_sight_names(body)
        elif "/pois/" in path and city and city in body:
            # POI 页的标题本身就是个地点名，而且它单独成页说明值得去，排在 see 表前面。
            name = _row_name(path.rsplit("/", 1)[-1].removesuffix(".md"))
            if len(name) >= 2 and name not in poi_names:
                poi_names.append(name)
    names = poi_names + see_names
    must = needs.get("must_visit") or []
    themes = needs.get("themes") or []

    def prio(n: str) -> int:
        if any(m and (m in n or n in m) for m in must):
            return 0
        if any(t and (t in n or n in t) for t in themes):
            return 1
        return 2

    ordered = sorted(((prio(n), i, n) for i, n in enumerate(names)), key=lambda x: (x[0], x[1]))
    return [n for _, _, n in ordered[:limit]]
