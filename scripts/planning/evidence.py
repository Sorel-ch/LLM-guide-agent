"""从网页摘要提取可归属的价格证据；歧义时返回 unknown。

解析一律走 `external.web_search_pages()`：千帆工具层已把 references[] 归一成
`data.webpages[]`；旧秘塔返回的三层嵌套（webpages 藏在 data.content[0].text 的
JSON 字符串里）仍兼容，读历史产物时不必改解析。

价格口径：摘要里带"约/参考/起/均价"的报价仍可采用（很多真实票价就是这么写的），
但在 text 前加"参考价："前缀标明它是模糊报价，让卡片如实呈现而不是当成精确价。
只有完全没有价格数字、或实体/费用类型对不上时才返回 None。

歧义判定只看价格自己的上下文（前 24 字/后 12 字），不整页一票否决：
千帆返回的多是旅行社软文，同页提到"套餐/夜游/停车"不等于这个价是服务价
（雷峰塔 40 元公示价、熊猫基地 55 元实测都被整页否决挡在预算外）。
命中歧义价也不提前返回——扫完所有相关页，干净页的 matched 优先于软文页的 ambiguous。
"""

from __future__ import annotations

import re
from typing import Any

from .external import SEARCH_TOOLS, clean_snippet, page_text, web_search_pages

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
    # 高德子点"大景区-子点"（杭州西湖风景名胜区-白堤）：网页只写子点名。
    # 取末段（≥2 字、非纯类别词）作为别名；酒店不走这条（分店后缀不是独立实体）。
    tail = re.split(r"[-–—]", stem)[-1].strip()
    if (tail != stem and len(tail) >= 2 and "店" not in name
            and not GENERIC_SUFFIX_RE.fullmatch(tail) and tail in text):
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
# 校内/园内收费设施：它们的价格不是景点门票（武汉大学竹园游泳池 200 元实测被当成门票）。
FACILITY_RE = re.compile(r"游泳池|健身房|停车|寄存|租赁|押金|观光车|索道|缆车|电梯|摆渡")
# 房产挂牌页不是酒店：数字是每平米单价或总价（2026-12-19 武汉实测："滨湖大厦|…133.91平方米
# 房源信息 产权性质 商住两用"的挂牌页被当成房价，一间房 17183 元，两人全程 19811 元）。
PROPERTY_RE = re.compile(r"平方米|平米|产权|房源|楼盘|首付|二手房")
# 单价的可信上限：门票、每晚房价高过它就不是这个口径的价（挂牌单价、团费、年卡……）。
# 证据照留，match_status 记 ambiguous，不进 known_total。
PLAUSIBLE_MAX = {"attraction": 1000, "hotel": 5000}


def _fact_ambiguous(kind: str, text: str, alias: str, value: int) -> bool:
    """歧义只看价格自己的上下文，不再整页一票否决。

    四城实测：雷峰塔"40元/人(景区公示价)"被同页的"旺季套餐"标题否决、
    大熊猫基地 55 元被 FAQ 里的"停车"否决——正确价格全被挡在 known_total 外。
    规则：
    - 免费(0)是景区口径，游船/讲解等附加服务词不影响它；
    - 价格前 24 字 / 后 12 字内出现游船/套票/联票等服务词 → 这是服务价不是门票，歧义；
    - 价格紧邻"起"（"门票5元起"）→ 起步价不是该景点票价，歧义（实测熊猫基地被
      全国汇总页的"门票5元起"抢走，真价 55 元在另一页）；
    - 住宿的"体验/研学/演出"与房价无关，不计入。
    """
    if value == 0:
        return False
    words = HOTEL_AMBIGUOUS_RE if kind == "hotel" else AMBIGUOUS_PRICE_RE
    pos = None
    if alias:
        m = re.search(re.escape(alias) + r"[^。；\n]{0,12}?" + re.escape(str(value)) + r"\s*(?:元|¥)", text)
        if m:
            pos = m.end() - len(str(value))
    if pos is None:
        m = re.search(re.escape(str(value)) + r"\s*(?:元|¥)", text)
        pos = m.start() if m else 0
    if re.match(r"\s*起", text[pos + len(str(value)):pos + len(str(value)) + 4]):
        return True
    window = text[max(0, pos - 24):pos + len(str(value)) + 12]
    return bool(words.search(window))


HOTEL_AMBIGUOUS_RE = re.compile(r"游船|船票|讲解|观光车|索道|套餐|套票|联票|夜游|导览|停车|红包|优惠券|代金券|押金")


def _free_fact(name: str, kind: str, text: str) -> dict[str, Any] | None:
    """实体绑定"免费"的定向提取，两类写法：
    ① 甲、乙、丙:全免费——并列名单里的每个实体都免费（咸安坊实测）；
    ② 不花钱的几处:…宽窄巷子…——名单在前、实体在后（宽窄巷子实测）。
    只认 30 字内的紧邻，防止把隔壁景点的免费串过来。"""
    if kind != "attraction":
        return None
    for alias in _entity_aliases(name):
        esc = re.escape(alias)
        if re.search(esc + r"(?:[、,，和与][^。；\n]{1,12}){0,4}[:：]?\s*(?:全都|均|全|都)?免费", text):
            return {"value": 0, "scope": "person", "text": text[:200]}
        if re.search(r"免费[^。；\n]{0,20}" + esc, text):
            return {"value": 0, "scope": "person", "text": text[:200]}
        if re.search(r"(?:不花钱|不要钱|不收门票|免门票)[^。；\n]{0,30}" + esc, text):
            return {"value": 0, "scope": "person", "text": text[:200]}
    return None


def _status(kind: str, text: str, alias: str, fact: dict[str, Any]) -> str:
    """证据能不能入账：超出可信上限、或价格自己的上下文带服务词，都只算 ambiguous。"""
    if fact["value"] > PLAUSIBLE_MAX.get(kind, float("inf")):
        return "ambiguous"
    return "ambiguous" if _fact_ambiguous(kind, text, alias, fact["value"]) else "matched"


def _page_fact(name: str, kind: str, page: dict) -> dict[str, Any] | None:
    """单页取价：返回 fact（含 match_status），没有可归属价格返回 None。

    优先级：① 实体紧邻价格（含"降为/下调至"现价）；② 实体绑定免费；
    ③ 整页兜底——页面聚焦该实体（标题命中或短文）且带对应费用口径词时才认。
    页面主题是校内/园内收费设施（游泳池月票等）时整页跳过：那不是景点门票
    （武汉大学实测：游泳池"本校学生200元/人/月"隔着标点被当成门票价）。
    房产挂牌页同理，不是酒店房价。
    """
    text = clean_snippet(page_text(page))
    if not entity_matches(name, text):
        return None
    title = str(page.get("title") or "")
    if kind == "attraction" and FACILITY_RE.search(title):
        return None
    if kind == "hotel" and PROPERTY_RE.search(text):
        return None
    aliases = _entity_aliases(name)
    fact = _price_near_entity(name, kind, text)
    if fact:
        alias = next((a for a in aliases if a in text), "")
        fact["match_status"] = _status(kind, text, alias, fact)
        return fact
    free = _free_fact(name, kind, text)
    if free:
        free["match_status"] = "matched"
        return free
    focused = any(a in title for a in aliases) or len(text) < 120
    if not focused:
        return None
    if kind == "hotel" and not re.search(r"每晚|/晚|元/晚|房价", text):
        return None
    if kind == "attraction" and not re.search(r"门票|票价|免费|免票", text):
        return None
    # "门票 免费"是词条/官网的标准写法：页面明说免费就直接认，
    # 不能被同页无关数字（公交线路号、优惠广告）挡成 no_price（七里山塘实测）。
    if kind == "attraction" and re.search(r"(?:门票|票价)\s*[:：]?\s*(?:免费|免票|0\s*元)", text):
        return {"value": 0, "scope": "person", "text": text[:200], "match_status": "matched"}
    # 旅行社软文/跟团页里的数字是团费不是门票："99元苏杭4日游"引流价实测被
    # 标题命中兜底当成七里山塘门票。这类页面只认实体紧邻价与绑定免费，不走整页兜底。
    if re.search(r"旅行社|跟团|纯玩|低价团|购物团|日游|人均预算|报团|地接", text):
        return None
    cut = re.search(r"(?:降为|下调至|降至|调整为)\s*(\d+(?:\.\d+)?)\s*(?:元|¥)", text)
    if cut:
        fact = _mk(cut.group("value"), kind, text)
    else:
        # 整页兜底只在"页面只谈到这一个价"时可信；多实体汇总页里第一个数字
        # 往往是别的景点（青城山90元被当成宽窄巷子门票），宁缺毋错。
        values = {m.group("value") for m in PRICE_RE.finditer(text)}
        if len(values) == 1:
            fact = _mk(next(iter(values)), kind, text)
        elif kind == "attraction" and re.search(r"免费|免票|不收门票", text):
            fact = {"value": 0, "scope": "person", "text": text[:200]}
        else:
            return None
    fact["match_status"] = _status(kind, text, "", fact)
    return fact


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
        if tool not in SEARCH_TOOLS or not payload.get("ok"):
            continue
        query = str(args.get("q") or "")
        if origin not in query or destination not in query:
            continue
        for page in web_search_pages(payload):
            text = page_text(page)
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
        if tool not in SEARCH_TOOLS or not payload.get("ok"):
            continue
        query = str(args.get("q") or "")
        if name not in query and not entity_matches(name, query):
            continue
        for page in web_search_pages(payload):
            text = page_text(page)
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
               if tool in SEARCH_TOOLS and (name in str(args.get("q") or "")
                                                  or entity_matches(name, str(args.get("q") or "")))]
    relevant = [(tool, args, payload) for tool, args, payload in results
                if str(args.get("q") or "") in queries]
    if not queries:
        return price_evidence(None, status="no_successful_response")
    if not any(payload.get("ok") and web_search_pages(payload) for _t, _a, payload in relevant):
        return price_evidence(None, query=queries[0], status="no_successful_response")
    # 扫完所有相关页再定：首个命中若是歧义价（旅行社软文/服务价），后面的干净页
    # 仍可能给出可归属价。四城实测：七里山塘第 3 页就是"门票 免费"的百科页，
    # 旧逻辑在第 1 页的 99 元联票处提前返回，把它判成 ambiguous 挡在预算外。
    fallback: dict[str, Any] | None = None
    for tool, args, payload in relevant:
        if not payload.get("ok"):
            continue
        for page in web_search_pages(payload):
            fact = _page_fact(name, kind, page)
            if not fact:
                continue
            fact.update(query=args.get("q"), title=page.get("title"), url=page.get("url"),
                        date=page.get("date"))
            if fact.get("match_status") == "matched":
                return fact
            if fallback is None:
                fallback = fact
    if fallback is not None:
        return fallback
    return price_evidence(None, query=queries[0], status="no_price")


def extract_intercity_evidence(origin: str, destination: str,
                               results: list[tuple[str, dict, dict]]) -> dict[str, Any]:
    fact = extract_intercity_fact(origin, destination, results)
    if fact:
        return fact
    queries = [args.get("q") for tool, args, _payload in results
               if tool in SEARCH_TOOLS and origin in str(args.get("q") or "")
               and destination in str(args.get("q") or "")]
    return price_evidence(None, query=queries[0] if queries else "",
                          status="ambiguous" if queries else "no_successful_response")


def _price_near_entity(name: str, kind: str, text: str) -> dict[str, Any] | None:
    """实体名紧邻价格的定向提取。优先级：①"降为/下调至 X"的现价；②紧邻的价格数字。
    不在这里判免费——免费由调用方在"全程无价格数字"时才兜底，
    避免"限时免费活动"盖过正文里的常态票价（大报恩寺：标题写12月免费、正文门票90元）。
    数字前不能是区间连接符（"51-829元"里的 829 不是单价）或更大数字的尾巴。"""
    for alias in _entity_aliases(name):
        # ① 降价表述优先："由40元降为35元"、"下调至25元"——取降价后的现价。
        cut = re.search(r"(?:降为|下调至|降至|调整为)\s*(?P<value>\d+(?:\.\d+)?)\s*(?:元|¥)", text)
        if cut and alias in text:
            return _mk(cut.group("value"), kind, text)
        # ② 实体名 + 至多 12 字连接 + 价格数字（"明孝陵：70元"、"台城段30元"）。
        #    连接段里出现收费设施词（游泳池/停车…）说明这是设施价不是门票，跳过该命中继续找。
        #    数字前不能是区间连接符（"51-829元"里的 829 不是单价）或更大数字的尾巴。
        #    连接段跨过右括号，价就属于括号后面的另一项：软文"…苏州博物馆免-费)、餐饮约240元"
        #    里的 240 是餐饮费，被当成本馆门票，两人多算 480 元（2026-12-19 苏州实测）。
        #    连接段末尾是别的费用类别（"餐饮约""住宿共"）同理。
        pat = re.compile(re.escape(alias) + r"(?P<gap>[^。；\n]{0,12}?)"
                         r"(?<![\d.．\-~—至到])(?P<value>\d+(?:\.\d+)?)\s*(?:元|¥)")
        pos = 0
        while True:
            m = pat.search(text, pos)
            if not m:
                break
            gap = m.group("gap")
            if (not FACILITY_RE.search(gap) and not OTHER_COST_RE[kind].search(gap)
                    and not re.search(r"[)）]", gap)):
                return _mk(m.group("value"), kind, text)
            pos = m.end()
    return None


# 连接段末尾的费用类别词：这个价是那一项的费用，不是本实体这类费用。
OTHER_COST_RE = {
    "attraction": re.compile(r"(?:餐饮|住宿|交通|车费|导游|保险|购物|团费|机票)[约共大概]*$"),
    "hotel": re.compile(r"(?:餐饮|交通|门票|车费|导游|保险|购物|团费)[约共大概]*$"),
}


def _mk(value: str, kind: str, text: str) -> dict[str, Any]:
    vague = bool(VAGUE_RE.search(text))
    return {"value": int(float(value)),
            "scope": "night" if kind == "hotel" else "person",
            "text": ("参考价：" + text[:200]) if vague else text[:200]}


def _entity_aliases(name: str) -> list[str]:
    """该实体在摘要里可能出现的写法：全名、去括号词干、去通用类别后缀的核心名、尾部专名、
    "大景区-子点"的末段子点名（白堤/曲院风荷——网页只写子点）。"""
    stem = re.sub(r"[(（].*?[)）]", "", name).strip()
    aliases = {name, stem}
    tail = re.split(r"[-–—]", stem)[-1].strip()
    if tail != stem and len(tail) >= 2 and "店" not in name and not GENERIC_SUFFIX_RE.fullmatch(tail):
        aliases.add(tail)
    core = GENERIC_SUFFIX_RE.sub("", stem).strip()
    if len(core) >= 3:
        aliases.add(core)
    proper = PROPER_PREFIX_RE.sub("", core).strip()
    if len(proper) >= 2 and proper != core:
        aliases.add(proper)
    return sorted((a for a in aliases if len(a) >= 2), key=len, reverse=True)
