"""从网页摘要提取可归属的价格证据；歧义时返回 unknown。

解析一律走 `external.metaso_webpages()`：秘塔返回是三层嵌套
（webpages 藏在 data.content[0].text 的 JSON 字符串里），不能直接读
payload["data"]["webpages"]——那是扁平结构，真实返回里通常是空的。

价格口径：摘要里带"约/参考/起/均价"的报价仍可采用（很多真实票价就是这么写的），
但在 text 前加"参考价："前缀标明它是模糊报价，让卡片如实呈现而不是当成精确价。
只有完全没有价格数字、或实体/费用类型对不上时才返回 None。
"""

from __future__ import annotations

import re
from typing import Any

from .external import metaso_webpages

PRICE_RE = re.compile(r"(?P<value>\d+(?:\.\d+)?)\s*(?:元|¥)\s*(?P<scope>每人|人均|/人|每晚|/晚|元/晚)?")
# 模糊报价标记：不否决，只标注。
# "约"只认紧贴数字的（"约 70 元"），避免"预约/条约"误标；参考/均价/起价同理是报价语气。
VAGUE_RE = re.compile(r"约\s*\d|参考|均价|\d+\s*元起|起价")


def entity_matches(name: str, text: str) -> bool:
    if name in text:
        return True
    # 只在主体名称较长时允许去掉城市前缀/分店后缀，避免"汉庭"匹配别的分店。
    stem = re.sub(r"[(（].*?[)）]", "", name).strip()
    if len(stem) >= 5 and stem in text and ("店" not in name or "店" in text):
        return True
    # 网页摘要惯用简称：条目名带通用类别后缀（"明孝陵景区"→"明孝陵"、"玄武湖景区"→"玄武湖"），
    # 剥掉多字类别词后匹配。只剥多字类别词——单字"湖/山/陵/寺"常是专名一部分，不能剥。
    # 剥后核心名要够长、不能是纯地名（避免"南京市博物馆"与"南京博物院"互配）。酒店不走这条。
    core = GENERIC_SUFFIX_RE.sub("", stem).strip()
    if core != stem and len(core) >= 3 and not core.endswith(("市", "县", "区")) and core in text:
        return True
    # "城市+类别+专名"结构（"南京城墙台城景区"）：辨识它的是尾部专名"台城"（摘要写"台城段"）。
    # 剥掉通用后缀后再去"城市+类别"前缀，取尾部专名匹配；太短或提取不到就不认。
    proper = PROPER_PREFIX_RE.sub("", core).strip()
    if proper and proper != core and len(proper) >= 2 and proper in text:
        return True
    return False


# 只列多字通用类别词（不含单字"湖/山/陵/寺"，那些常是专名一部分）。
GENERIC_SUFFIX_RE = re.compile(
    r"(风景名胜区|风景区|度假区|旅游区|景区|公园|博物馆|博物院|纪念馆|"
    r"遗址公园|遗址|陵园|古城|古镇|老街|步行街|广场)+$")
# "城市+类别"前缀：城市名（2~3字）+ 类别词，用于剥出尾部专名（南京城墙台城→台城）。
PROPER_PREFIX_RE = re.compile(
    r"^[一-龥]{2,3}?(?:城墙|古城|山|湖|河|江|寺|塔|陵|园|城|镇|街|桥)")


AMBIGUOUS_PRICE_RE = re.compile(r"游船|船票|讲解|观光车|索道|套餐|套票|体验|研学|联票|夜游|演出|导览|停车")
PRICE_RANGE_RE = re.compile(r"\d+(?:\.\d+)?\s*[-~—至到]\s*\d+(?:\.\d+)?\s*元")


def price_evidence(fact: dict[str, Any] | None, query: str = "",
                   status: str = "no_price") -> dict[str, Any]:
    if not fact:
        return {"query": query, "match_status": status, "value": None}
    return {"query": query, "title": fact.get("title"), "url": fact.get("url"),
            "date": fact.get("date"), "snippet": str(fact.get("text") or "")[:240],
            "scope": fact.get("scope"), "value": fact.get("value"),
            "match_status": fact.get("match_status", "matched")}


def extract_intercity_fact(origin: str, destination: str,
                           results: list[tuple[str, dict, dict]]) -> dict[str, Any] | None:
    """只接受 OD、方向和方式都匹配的单一票价；区间和第三方套餐保留但不入库。"""
    for tool, args, payload in results:
        if tool != "metaso_web_search" or not payload.get("ok"):
            continue
        query = str(args.get("q") or "")
        if origin not in query or destination not in query:
            continue
        for page in metaso_webpages(payload):
            text = " ".join(str(page.get(k) or "") for k in ("title", "snippet", "summary"))
            if origin not in text or destination not in text:
                continue
            if not re.search(r"高铁|火车|动车|列车|二等座|一等座", text):
                continue
            if PRICE_RANGE_RE.search(text) or re.search(r"机票|酒店|旅游套餐|跟团|第三方", text):
                continue
            if re.search(re.escape(destination) + r"(?:到|至|→|—|-)" + re.escape(origin), text):
                continue
            match = re.search(r"(?:二等座|硬座|硬卧|一等座)[^。；\n]{0,12}?(\d+(?:\.\d+)?)\s*元", text)
            if not match:
                continue
            return {"value": int(float(match.group(1))), "scope": "person",
                    "text": text[:240], "title": page.get("title"), "url": page.get("url"),
                    "date": page.get("date"), "match_status": "matched"}
    return None


def extract_price(name: str, kind: str, results: list[tuple[str, dict, dict]]) -> dict[str, Any] | None:
    for tool, args, payload in results:
        if tool != "metaso_web_search" or not payload.get("ok"):
            continue
        query = str(args.get("q") or "")
        if name not in query and not entity_matches(name, query):
            continue
        for page in metaso_webpages(payload):
            text = " ".join(str(page.get(k) or "") for k in ("title", "snippet", "summary"))
            if not entity_matches(name, text):
                continue
            # 优先级：① 实体名紧邻的价格（含"降为/下调至"现价）；② 整段价格（该实体是主角时）；
            # ③ 免费——只在整段没有任何价格数字时才兜底，避免限时免费活动盖过常态票价。
            fact = _price_near_entity(name, kind, text)
            if fact:
                return fact
            title = str(page.get("title") or "")
            focused = any(a in title for a in _entity_aliases(name)) or len(text) < 120
            if not focused:
                continue
            if kind == "hotel" and not re.search(r"每晚|/晚|元/晚|房价", text):
                continue
            if kind == "attraction" and not re.search(r"门票|票价|免费|免票", text):
                continue
            # 有价格数字就先给价（含"降为/下调至"现价），不判免费。
            cut = re.search(r"(?:降为|下调至|降至|调整为)\s*(\d+(?:\.\d+)?)\s*(?:元|¥)", text)
            if cut:
                return _mk(cut.group(1), kind, text)
            priced = PRICE_RE.search(text)
            if priced:
                return _mk(priced.group("value"), kind, text)
            # 全程无价格数字，才接受"免费"。
            if kind == "attraction" and re.search(r"免费|免票|不收门票", text):
                return {"value": 0, "scope": "person", "text": text[:200]}
    return None


def extract_price_evidence(name: str, kind: str,
                           results: list[tuple[str, dict, dict]]) -> dict[str, Any]:
    queries = [str(args.get("q") or "") for tool, args, payload in results
               if tool == "metaso_web_search" and (name in str(args.get("q") or "")
                                                  or entity_matches(name, str(args.get("q") or "")))]
    relevant = [(tool, args, payload) for tool, args, payload in results
                if str(args.get("q") or "") in queries]
    if not queries:
        return price_evidence(None, status="no_successful_response")
    if not any(payload.get("ok") and metaso_webpages(payload) for _t, _a, payload in relevant):
        return price_evidence(None, query=queries[0], status="no_successful_response")
    for tool, args, payload in relevant:
        if not payload.get("ok"):
            continue
        for page in metaso_webpages(payload):
            text = " ".join(str(page.get(k) or "") for k in ("title", "snippet", "summary"))
            if not entity_matches(name, text):
                continue
            fact = _price_near_entity(name, kind, text)
            if not fact:
                if kind == "hotel" and not re.search(r"每晚|/晚|元/晚|房价", text):
                    continue
                if kind == "attraction" and not re.search(r"门票|票价|免费|免票", text):
                    continue
                priced = PRICE_RE.search(text)
                if priced:
                    fact = _mk(priced.group("value"), kind, text)
                elif kind == "attraction" and re.search(r"免费|免票|不收门票", text):
                    fact = {"value": 0, "scope": "person", "text": text[:200]}
            if fact:
                fact.update(query=args.get("q"), title=page.get("title"), url=page.get("url"),
                            date=page.get("date"),
                            match_status="ambiguous" if AMBIGUOUS_PRICE_RE.search(text) else "matched")
                return fact
    return price_evidence(None, query=queries[0], status="no_price")


def extract_intercity_evidence(origin: str, destination: str,
                               results: list[tuple[str, dict, dict]]) -> dict[str, Any]:
    fact = extract_intercity_fact(origin, destination, results)
    if fact:
        return fact
    queries = [args.get("q") for tool, args, _payload in results
               if tool == "metaso_web_search" and origin in str(args.get("q") or "")
               and destination in str(args.get("q") or "")]
    return price_evidence(None, query=queries[0] if queries else "",
                          status="ambiguous" if queries else "no_successful_response")


def _price_near_entity(name: str, kind: str, text: str) -> dict[str, Any] | None:
    """实体名紧邻价格的定向提取。优先级：①"降为/下调至 X"的现价；②紧邻的价格数字。
    不在这里判免费——免费由调用方在"全程无价格数字"时才兜底，
    避免"限时免费活动"盖过正文里的常态票价（大报恩寺：标题写12月免费、正文门票90元）。"""
    for alias in _entity_aliases(name):
        # ① 降价表述优先："由40元降为35元"、"下调至25元"——取降价后的现价。
        cut = re.search(r"(?:降为|下调至|降至|调整为)\s*(?P<value>\d+(?:\.\d+)?)\s*(?:元|¥)", text)
        if cut and alias in text:
            return _mk(cut.group("value"), kind, text)
        # ② 实体名 + 至多 12 字连接 + 价格数字（"明孝陵：70元"、"台城段30元"）。
        pat = re.compile(re.escape(alias) + r"[^。；\n]{0,12}?"
                         r"(?P<value>\d+(?:\.\d+)?)\s*(?:元|¥)")
        m = pat.search(text)
        if m:
            return _mk(m.group("value"), kind, text)
    return None


def _mk(value: str, kind: str, text: str) -> dict[str, Any]:
    vague = bool(VAGUE_RE.search(text))
    return {"value": int(float(value)),
            "scope": "night" if kind == "hotel" else "person",
            "text": ("参考价：" + text[:200]) if vague else text[:200]}


def _entity_aliases(name: str) -> list[str]:
    """该实体在摘要里可能出现的写法：全名、去括号词干、去通用类别后缀的核心名、尾部专名。"""
    stem = re.sub(r"[(（].*?[)）]", "", name).strip()
    aliases = {name, stem}
    core = GENERIC_SUFFIX_RE.sub("", stem).strip()
    if len(core) >= 3:
        aliases.add(core)
    proper = PROPER_PREFIX_RE.sub("", core).strip()
    if len(proper) >= 2:
        aliases.add(proper)
    return sorted((a for a in aliases if len(a) >= 2), key=len, reverse=True)
