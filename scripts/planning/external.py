"""阶段 B2：确定性取数装配（POI 与网页搜索同波并发，天气与路段等坐标就绪后发出）。

票价口径：v5 的 POI 只有 business.opentime_week 与 business.rating 可靠，
biz_ext.price/cost 对景点是空的，business.cost 是人均消费（餐饮可当人均参考，
住宿实测全空、景点票价必须现查网页）。开放时间/评分要带 show_fields=business,photos。

网页现查走百度千帆 AI 搜索（`qianfan_web_search`，2026-12 起替换额度用尽的秘塔）。
工具层已把 references[] 归一成 data.webpages[]，这里只读那一种形状；
旧快照/旧测试里的秘塔三层嵌套（data.content[0].text 是 JSON 字符串）仍兼容解析。
"""

from __future__ import annotations

import json
import re

from .geo import km_between, lodging_center, merge_same_place, same_place, is_transit_stop, tour_stops, _num
from .tools import run_calls
from .wikilib import wiki_sights

WEB_SEARCH_TOOL = "qianfan_web_search"
# 秘塔已停用；保留在识别集合里只为读历史产物与 raw/ 快照（raw/ 只读，不重跑）。
LEGACY_SEARCH_TOOLS = ("metaso_web_search",)
SEARCH_TOOLS = (WEB_SEARCH_TOOL, *LEGACY_SEARCH_TOOLS)

POI_SHOW_FIELDS = "business,photos"   # 前端卡片要 rating/opentime/photo
LODGING_TYPECODE = "100000"           # 高德分类编码：住宿服务
LODGING_RADIUS_M = 4000               # 住宿周边搜半径：一天走到的范围
LODGING_KEEP = 5                      # 台账里最多留几条住宿行（按离游览区最近排）
# 餐宿就近补查的半径：围绕当天景点的中心点找 2 km 内的餐饮/住宿（B2 的全城检索拿不到这一片）
NEARBY_RADIUS_M = 2000
# 高德把停业状态直接写进名字里（上海实测 `老城隍庙小吃广场(豫园路店)(暂停营业)`）。
# 这种条目进了台账就会被排进午餐——而且那次还 day1、day3 各排了一次。
# 在 collect_pois 就拦掉：台账是候选池，池子里不该有关门的店。
POI_CLOSED_RE = re.compile(r"暂停营业|暂停开放|暂停服务|已?歇业|停业|已关闭|关闭中|停止营业|搬迁|拆迁")


def web_search_pages(payload: dict) -> list[dict]:
    """网页搜索返回 → 统一的 webpages[]。

    千帆工具层已归一成 `data.webpages[]`。旧秘塔返回套了三层
    （`data.content[0].text` 是一段 JSON 字符串，解开才是 `{webpages[]}`），
    历史产物与回归夹具仍走这条兜底，避免旧快照读不出来。
    """
    d = payload.get("data") or {}
    for key in ("webpages", "result"):
        if isinstance(d.get(key), list):
            return d[key]
    text = None
    for part in d.get("content") or []:
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text")
            break
    if not isinstance(text, str):
        return []
    try:
        inner = json.loads(text)
    except json.JSONDecodeError:
        return []
    return inner.get("webpages") or inner.get("result") or []


# 旧名保留给历史调用点（docs/refactor-v2.md 与 raw 快照按这个名字描述返回结构）。
metaso_webpages = web_search_pages


def poi_call(keywords: str, city: str | None = None, offset: int = 5) -> tuple[str, dict]:
    # show_fields 因前端渲染依赖带回：网页卡片要照片与开放时间。
    # 票价照样指望不上（v5 的 biz_ext.cost 实测为空）。
    args: dict = {"keywords": keywords, "offset": offset, "show_fields": POI_SHOW_FIELDS}
    if city:
        args["city"] = city
    return "get_amap_poi_search", args


def first_photo(poi: dict) -> str | None:
    """v5 show_fields=...,photos 才有 poi["photos"]；老返回体没这个键就是 None，前端自行降级。
    高德给的是 http 链接，实测在本机 http 直接超时、同 URL 换 https 就 200——统一升级成 https。"""
    for ph in poi.get("photos") or []:
        url = (ph or {}).get("url")
        if url:
            return url.replace("http://", "https://", 1) if url.startswith("http://") else url
    return None


def collect_pois(results: list, pois: dict[str, dict], city: str) -> str | None:
    """把 POI 检索返回摊进台账（同名保留第一次出现的坐标）。返回本市 adcode。"""
    adcode = None
    for tool_name, args, payload in results:
        if tool_name != "get_amap_poi_search":
            continue
        for p in (payload.get("data") or {}).get("pois") or []:
            if not p.get("location"):
                continue
            if POI_CLOSED_RE.search(str(p.get("name") or "")):
                continue
            lon, lat = p["location"].split(",")
            if args.get("city") == city and p.get("adcode"):
                adcode = adcode or p["adcode"]
            biz = p.get("business") or {}
            pois.setdefault(p["name"], {"coord": f"{lon},{lat}", "lon": lon, "lat": lat,
                                        "adcode": p.get("adcode"),
                                        "type": p.get("type"), "typecode": p.get("typecode"),
                                        # 记住这条是哪一次检索带回来的：渲染台账时按检索词配额，
                                        # 否则先回来的那一批（车站的十几条地铁站）会把后面的酒店餐厅整批挤掉。
                                        "q": args.get("keywords"),
                                        "price": (p.get("biz_ext") or {}).get("price"),
                                        "cost": (p.get("biz_ext") or {}).get("cost") or biz.get("cost"),
                                        "rating": biz.get("rating"),
                                        "photo": first_photo(p),
                                        "opentime": p.get("opentime") or biz.get("opentime_week")})
    return adcode


def clean_snippet(text: str) -> str:
    """网页摘要里常混着 markdown 图片、链接和换行，直接进上下文等于给模型一屏噪音。
    实测（成都那次秘塔返回）票价那条摘要前半段全是 `![](https://inews.gtimg.com/...)`；
    千帆的 content 正文同理由此清洗后才进摘要。"""
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", str(text or ""))
    t = re.sub(r"\[[^\]]*\]\([^)]*\)", " ", t)
    t = re.sub(r"https?://\S+", " ", t)
    # 软文为躲审查把词拆开（"免-费""门-票"）：汉字之间的连字符去掉，否则"绑定免费"认不出它
    # （2026-12-19 苏州：页内写着"苏州博物馆免-费"，免费没认出来，倒是把后面的餐饮费当成了门票）。
    t = re.sub(r"(?<=[\u4e00-\u9fff])[-\u2010\u2011\u2012\u2013\u2014]+(?=[\u4e00-\u9fff])", "", t)
    return re.sub(r"\s+", " ", t).strip()


def price_signal(text: str) -> int:
    """给摘要排序用：一条里"数字+元/¥/小时"越密，越可能是真给了价。"""
    t = clean_snippet(text)
    return len(re.findall(r"\d+(?:\.\d+)?\s*(?:元|¥)", t)) * 2 + len(re.findall(r"\d+\s*(?:分钟|小时|分)", t))


def page_text(page: dict) -> str:
    """一条网页结果用于判断/取价的文本。

    优先标题 + snippet/summary（短、通常就是摘要）；两者都没有时才退到正文。
    千帆有时不给 snippet，只给整页 content——那时不带上正文就等于什么都没读到。
    """
    text = " ".join(str(page.get(k) or "") for k in ("title", "snippet", "summary")).strip()
    if text:
        return text
    return " ".join(str(page.get(k) or "") for k in ("title", "content")).strip()


def web_summaries(payload: dict, limit: int = 3) -> list[str]:
    """挑最有料的几条摘要：先按含价密度排，再按原序补齐。

    千帆的 snippet 通常比秘塔短，summary 可能为空；正文 content 不进摘要，
    只在这条结果既无 snippet 也无 summary 时才退而用它的开头。
    """
    rows = []
    for w in web_search_pages(payload):
        text = clean_snippet(page_text(w))
        if not text:
            continue
        title = clean_snippet(w.get("title") or w.get("name") or "（无标题）")
        date = w.get("date") or "日期未给"
        rows.append((price_signal(text), f"  · {title}（{date}）：{text[:300]}"))
    rows.sort(key=lambda x: -x[0])
    return [t for _, t in rows[:limit]]


def resolve_ref(ref: str, pois: dict) -> str | None:
    """把地名解析成坐标：先精确，再取"名字互相包含"里最短的那个。"""
    if not isinstance(ref, str):
        return None
    if re.fullmatch(r"\d{2,3}\.\d+,\d{2,3}\.\d+", ref.strip()):
        return ref.strip()
    hits = [n for n in pois if n == ref] or [n for n in pois if ref and (ref in n or n in ref)]
    return pois[min(hits, key=len)]["coord"] if hits else None


def plan_wave1(needs: dict, wiki_text: str, max_external: int) -> list[tuple[str, dict]]:
    """第一波取数清单（POI + 网页搜索）。天气与路段要等 POI 坐标回来才能拼，所以不在这里。
    单独拆出来是为了 web 的"离线预演"：把清单原样给用户看，一条外部请求都不发。

    排列只是为了 --max-external 截断时先砍谁：必去点 → 车站 → 高铁站
    → wiki 点名的景点 → 住宿 → 主题词 → 餐厅 → 泛景点。
    """
    city = needs["destination_city"]
    origin_city = needs.get("origin_city") or ""

    need_ticket = bool(needs.get("intercity") or needs.get("need_intercity_ticket"))

    calls: list[tuple[str, dict]] = []

    def add_poi(keywords: str, offset: int) -> None:
        # 同一个检索词只发一次：核心饮食原词会同时进 themes（"火锅"既是偏好又是主题），
        # 成都实测发了两次"成都火锅"，白占一格额度。
        if any(t == "get_amap_poi_search" and a["keywords"] == keywords for t, a in calls):
            return
        calls.append(poi_call(keywords, city, offset))

    # 必去点与主题各放宽到 3 个：只检索前两个时，用户写"想看 A、B、C"里的 C
    # 从来没进过台账，卡片上就没有坐标、照片和开放时间。
    for kw in (needs.get("must_visit") or [])[:3]:
        add_poi(kw if city in kw else f"{city}{kw}", 3)
    add_poi(f"{city}站", 4)
    # 只搜 `{city}站` 拿到的是普速站（成都那次连"成都站(建设中)"都进来了），
    # 高铁到达站基本都叫 `{city}东站/南站/北站`，单独补一次检索。
    add_poi(f"{city}高铁站", 4)
    # 出发地**不再检索坐标**：城际段降级成纯信息条（下面那条网页搜索给车次与票价），
    # 地图上不含起点；跨城 direction 腿只给得出"地铁1号线>5号线…169 分"这种
    # 数值真但不能当城际用的方案（模型照它编过高铁车次）。
    # 多日题要给更多候选点：只取 3 个时第二天往往一个坐标都没有（宁波两日实测）。
    sight_limit = min(7, 3 + 2 * max(0, int(_num(needs.get("days")) or 1) - 1))
    for name in wiki_sights(wiki_text, needs, limit=sight_limit):
        if not any(name in c[1]["keywords"] or c[1]["keywords"] in name for c in calls):
            add_poi(name, 3)
    # 住宿要排在主题词之前：台账渲染有行数上限，`{city}美食` 一次就吃掉 8 行，
    # 排在它后面的酒店检索就整批进不了模型视野（成都实测：上下文里 0 条住宿服务）。
    if (_num(needs.get("days")) or 1) >= 2:
        add_poi(f"{city}酒店", 5)
    # 核心饮食原词有独立检索位，不能被泛化的“美食/景点”查询挤掉。
    for preference in (needs.get("core_food_preferences") or [])[:3]:
        add_poi(f"{city}{preference}", 8)
    for th in (needs.get("themes") or [])[:3]:
        add_poi(f"{city}{th}", 5)
    # 题目没点"美食"也得有餐厅可写：prompt 要求餐饮这一类必须出现，没有台账条目撑着，
    # 模型就凭空编一个名字，回查不到坐标与人均（成都那次两天都写"成都美食汇"）。
    if not any(re.search(r"[食餐吃菜味]", str(th)) for th in (needs.get("themes") or [])):
        add_poi(f"{city}餐厅", 5)
    add_poi(f"{city}景点", 10)
    search_calls = ([("qianfan_web_search",
                      {"q": f"{origin_city or city}到{city} {needs.get('date') or ''} 高铁 二等座 票价", "size": 5}),
                     ("qianfan_web_search",
                      {"q": f"{city}到{origin_city or city} {needs.get('date') or ''} 高铁 二等座 票价", "size": 5})]
                    if need_ticket else [])
    if max_external and max_external > 0:
        calls = calls[:max(4, max_external - len(search_calls))]
    return calls + search_calls


def gather_external(needs: dict, wiki_text: str, max_external: int, quiet: bool,
                    facts: list[str] | None = None, reserve: int = 0) -> dict:
    """POI 与网页搜索同一波并发，网页摘要也参与选枢纽。
    天气与路段仍排在 POI 之后，那是坐标依赖，不是顺序约束。
    max_external<=0 表示不限；>0 时只按截断顺序砍 POI。
    reserve 是给后面阶段留出的额度（从路段预算里扣）：curated 的核价与餐宿就近补查
    跟 B2 共用 max_external 这一份。

    取数面按 themes 与 must_visit 全量铺开：只搜 `{city}景点` 时，题目里的"美食"根本没进检索，
    模型最后那句"绍兴菜午餐"就是凭空写的（成都那次实测：9 次调用里 0 次查过餐厅）。
    """
    city = needs["destination_city"]
    calls = plan_wave1(needs, wiki_text, max_external)

    wave1 = run_calls(calls, quiet)

    pois: dict[str, dict] = {}
    adcode = collect_pois(wave1, pois, city)

    # hints：--fact 与网页摘要都参与选枢纽
    hints = " ".join(facts or [])
    for t_name, _args, payload in wave1:
        if t_name in SEARCH_TOOLS and payload.get("ok"):
            hints += "\n" + "\n".join(web_summaries(payload))

    wave2: list[tuple[str, dict]] = []
    if adcode:
        wave2.append(("get_amap_weather", {"city": adcode, "extensions": "all"}))
    # 住宿按半径周边搜：`{city}酒店` 是全城检索，宁波连着两次捞回 30 km 外的宾馆，
    # 于是"当天末站→住宿"这条腿的直线距离就成了 30 km，地图视野也被拽走。
    # 周边搜给的是真走得到的那几家；关键词那次照旧留着，周边搜空了就还有条目可抄。
    if (_num(needs.get("days")) or 1) >= 2 and pois:
        center = lodging_center(pois, tour_stops(needs, pois, adcode))
        if center:
            wave2.append(("get_amap_poi_search",
                          {"types": LODGING_TYPECODE, "location": center,
                           "radius": LODGING_RADIUS_M, "offset": 4,
                           "show_fields": POI_SHOW_FIELDS}))
    # web 入口传的 max_external 得真的兜住总量：
    # 绍兴一日游实测，只截 POI 的话路段会铺到 15 条，23+7=30 次把软上限穿过去。
    # wiki 取词恢复后 wave1 多了 2~7 次 POI 检索：不留 reserve 的话，三日题的主干路段
    # 会把后面的核价挤到只剩三四次（成都 wave1 15 次 + 天气住宿 2 次 + 路段 10 次）。
    # 额度用尽就是 0 条——pick_legs 把 budget<=0 当"不限"，0 不能直接传给它。
    capped = bool(max_external and max_external > 0)
    leg_budget = max(0, max_external - len(wave1) - len(wave2) - reserve) if capped else 0
    legs = (pick_legs(needs, pois, leg_budget, adcode, hints)
            if not capped or leg_budget > 0 else [])
    for a_name, b_name, mode in legs:
        a, b = pois[a_name], pois[b_name]
        # city1/city2 只认 adcode（传城市名 INVALID_PARAMS，实测），端点没有就退回本市 adcode。
        wave2.append(("get_amap_direction",
                      {"origin": a["coord"], "destination": b["coord"], "mode": mode,
                       "city1": a.get("adcode") or adcode or city,
                       "city2": b.get("adcode") or adcode or city}))

    wave2_results = run_calls(wave2, quiet)
    # 周边搜回来的住宿要并进台账，否则模型没有条目可抄，只能编名字。
    collect_pois(wave2_results, pois, city)

    return {
        "pois": pois,
        "adcode": adcode,
        "results": wave1 + wave2_results,
        "legs": legs,
        "external_count": len(wave1) + len(wave2_results),
    }


def pick_legs(needs: dict, pois: dict, budget: int, adcode: str | None = None,
              hints: str = "") -> list:
    """主干路段确定性选取：到达枢纽→最近景点→依次最近→回枢纽。不算两两矩阵。

    用 adcode 前 4 位只在本市范围内铺链：同名的本市分校区（如"杭州电子科技大学绍兴校区"）
    应当作景点，不能被当成出发地吃掉。
    这条链**不含出发地→枢纽的跨城腿**——高德给这种 OD 只给得出
    "地铁 1 号线 > 5 号线 > 轨道交通 1 号线，169 分"，数值真但不能当城际用，
    模型照着它编高铁车次与票价（实测两轮都栽在这条腿上）。
    2026-10-18 城际段降级为纯信息条（车次/票价走网页搜索，地图上不含起点），这条腿彻底不再请求。
    budget<=0 表示不限路段条数。
    """
    dest_city = needs.get("destination_city") or ""
    prefix = (adcode or "")[:4]

    def city_of(name: str) -> str:
        return (pois[name].get("adcode") or "")[:4]

    def in_target(name: str) -> bool:
        return not prefix or city_of(name) == prefix

    def dist(a, b):
        ax, ay = float(pois[a]["lon"]), float(pois[a]["lat"])
        bx, by = float(pois[b]["lon"]), float(pois[b]["lat"])
        return ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5 * 111_000  # 度→米粗算

    station_junk = re.compile(r"[(（][^()（）]{0,6}(建设中|在建|进站|出站|检票|售票|停车|进出口|入口|出口)")
    stations = [n for n in pois
                if (n.endswith("站") or "火车站" in n) and in_target(n)
                and not station_junk.search(n)]
    # 车站/停车场类条目不能当景点：`成都站(建设中)` 从 stations 里被剔掉后，会作为"景点"
    # 混进链条，于是行程里出现"成都南站→成都站(建设中)"这种腿（实测）；地铁站同理。
    # 判据统一走 is_transit_stop（含 typecode 15 与停车场/售票处这类设施名），
    # 别再在这里维护第二套名字规则。
    def is_station_like(n: str) -> bool:
        return is_transit_stop(n, pois[n])

    # 住宿不进景点链：typecode 100xxx 是高德的"住宿服务"，检索回来的酒店散在全城，
    # 让它们进链条既白吃路段配额，又会把地图视野拽到几十公里外。
    lodging_name = re.compile(r"酒店|宾馆|旅馆|民宿|客栈|招待所|青年旅舍")

    def is_lodging_like(n: str) -> bool:
        return str(pois[n].get("typecode") or "").startswith("100") or bool(lodging_name.search(n))

    sights = [n for n in pois if in_target(n)
              and not is_station_like(n) and not is_lodging_like(n)]
    # 同地点细分要合并（"鲁迅故里-鲁迅故居"相距 72 m、园内"4号别墅"与母点同园区）：
    # 让它们进链条只会白吃路段配额，真实景点之间反而测不到通勤。判据 same_place 见
    # geo 模块——路段链和聚类分天要合的是同一批点，不能各留一套标准。
    must = needs.get("must_visit") or []

    def hit_must(n: str) -> bool:
        return any(m and (m in n or n in m) for m in must)

    def merge_sights(names: list[str]) -> list[str]:
        return merge_same_place(names, pois)

    sights = merge_sights(sights)
    if not sights:
        return []

    seed = next((s for s in sights if hit_must(s)), sights[0])
    # hints 里除了 --fact 还混有网页摘要：摘要里"绍兴东站/绍兴站"混着出现，
    # 子串命中会把枢纽选成上虞方向的绍兴东（实测烧掉一条 156 分废腿）——这个风险照旧存在。
    def hinted(s: str) -> str | None:
        cands = [s] + ([s[:-1]] if s.endswith("站") else [])
        hits = [c for c in cands if len(c) >= 3 and c in hints]
        return max(hits, key=len) if hits else None

    scored = sorted(((hinted(s), s) for s in stations), key=lambda x: len(x[0] or ""), reverse=True)
    if stations and scored[0][0]:
        hub = scored[0][1]
    elif stations:
        # 跨城题里"市名+方位+站"基本就是高铁站（绍兴北、杭州东），光秃秃的"绍兴站"多是普速站：
        # 先按这个筛一轮，同组内再取离主景点最近的；没有方位站就退回全部站点取最近。
        intercity = (needs.get("origin_city") or "") != (needs.get("destination_city") or "")
        pool = [s for s in stations
                if intercity and re.fullmatch(re.escape(dest_city) + r"[东南西北]站", s)] or stations
        hub = min(pool, key=lambda s: dist(s, seed))
    else:
        hub = seed
    chain = [seed]
    remaining = [s for s in sights if s != seed and s != hub]
    # budget<=0 时链条覆盖全部合并后的景点，不再限 3~6 个。
    # 上限从 6 提到 10：终稿每天有 5~6 站、多日题两三天，6 个点的链覆盖不住，
    # 宁波实测请求 7 条路段而方案里有 11 条交通段——4 条只能显示"路线待实测"。
    chain_cap = max(3, min(10, int(budget))) if budget and budget > 0 else len(sights)
    while remaining and len(chain) < chain_cap:
        nxt = min(remaining, key=lambda c: dist(chain[-1], c))
        chain.append(nxt)
        remaining.remove(nxt)

    legs = []
    if hub != chain[0]:
        legs.append((hub, chain[0], "walking" if dist(hub, chain[0]) < 2500 else "transit"))
    for a, b in zip(chain, chain[1:]):
        legs.append((a, b, "walking" if dist(a, b) < 2500 else "transit"))
    if len(chain) > 1 and hub != chain[-1]:
        legs.append((chain[-1], hub, "transit"))
    return legs[: int(budget)] if budget and budget > 0 else legs
