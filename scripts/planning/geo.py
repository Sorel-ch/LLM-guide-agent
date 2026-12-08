"""地理内核：直线距离、同地点合并、确定性 k-means 分天、天内开放路径。

游览顺序由代码算（0 次外部调用、同输入必同输出），curated 直接采用分天结果，
legacy 则把它作为【建议顺序】注入 prompt。距离一律用球面直线：
"顺序排错"的瓶颈不在距离精度，真实路网不是必要条件。
"""

from __future__ import annotations

import math
import re

EARTH_R_KM = 6371.0088
BALANCE_MAX_KM = 10.0     # 分天平衡时允许挪动的最远距离，超过就当离群点不挪
SAME_PLACE_MAX_KM = 0.4   # 仅同名设施的近距重复，可合并；不是任意近邻景点的合并距离
SAME_FACILITY_MAX_KM = 0.8
FACILITY_SUFFIX_RE = re.compile(
    r"(?:[-—·(（【\s]+(?:游客中心|游客服务中心|售票处|检票口|入口|出口|"
    r"东入口|西入口|南入口|北入口|东出口|西出口|南出口|北出口|停车场|牌楼|牌坊|"
    r"导览图|景区大门|码头|游船码头|[A-ZＡ-Ｚ０-９0-9]+区|景区内部|内部))[)）】]?$")
# 建议链每天景点条数的上下限（不含餐饮/住宿/交通段），条数按天数分摊：
# 两天 4~6 站、五天 10~15 站，不为几天题写特例。
# 上限：放宽到 5 实测会把海曙与东部新城混进同一天（day1 折返比 1.0 → 1.58），这条不能松；
# 下限：宁波两日实测 day2 只排了博物馆+南塘就返程，模型不会自己把空档填上，
#       只能由代码保证每一天本来就有 2~3 站。
SIGHTS_MIN_PER_DAY = 2
SIGHTS_MAX_PER_DAY = 3
# 泛检索词带回来的东西不能算"这道题点名的"：`{city}景点` 捞回的是儿童公园/文化广场/五一广场，
# 高德评分 4.5+ 一堆，按评分排会把真景点挤掉（放宽到每天 5 站那次实测，day2 整条变成逛广场，
# 宁波博物院反而出局）。带回来的那次检索是 targeted 的，这个判据不受名字变体影响
# （ledger 叫"宁波博物院"、wiki 写"宁波博物馆"，`n in wiki_text` 判不中）。
GENERIC_QUERY_RE = re.compile(r"景点|美食|餐厅|酒店|购物|娱乐|高铁站|站$|市区|城区")
POI_JUNK_RE = re.compile(
    r"[(（][^()（）]{0,8}(建设中|在建|进站|出站|检票|售票|停车|进出口|入口|出口|装修)"
    r"|站(北|南|东|西)?广场")
LODGING_NAME_RE = re.compile(r"酒店|宾馆|旅馆|民宿|客栈|招待所|青年旅舍")
# 不带括号也认的设施名：高德的"停车场/售票处/候车室"名字里往往没有括号，
# POI_JUNK_RE 那套要括号的规则罩不住它们。
POI_FACILITY_RE = re.compile(r"停车场|售票处|检票口|候车|出站|进出站|地下广场|旅游码头")


def _num(v):
    """高德给的是字符串（"55.00"），模型给的是数字或 null；统一成 int/float/None。"""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return v
    m = re.search(r"-?\d+(?:\.\d+)?", str(v))
    return float(m.group(0)) if m else None


def km_between(a: dict, b: dict) -> float:
    lat1, lat2 = math.radians(float(a["lat"])), math.radians(float(b["lat"]))
    dlat = lat2 - lat1
    dlon = math.radians(float(b["lon"]) - float(a["lon"]))
    h = (math.sin(dlat / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2)
    return 2 * EARTH_R_KM * math.asin(math.sqrt(h))


def path_km(seq: list[str], pois: dict) -> float:
    return sum(km_between(pois[x], pois[y]) for x, y in zip(seq, seq[1:]))


def is_transit_stop(name: str, poi: dict) -> bool:
    """车站、停车场、售票处这类"交通/设施"条目：既不能当游览点排进链，也不能当住宿挑。
    `宁波站南广场地下停车场` 是实测踩到的：它 typecode 属交通设施、名字又不以"站"结尾，
    于是混进路段链，成了枢纽的最近邻，白吃一条 300 m 的步行腿。"""
    tc = str(poi.get("typecode") or "")
    return (tc[:2] == "15" or name.endswith("站") or "火车站" in name or "地铁站" in name
            or "汽车站" in name or "客运中心" in name or bool(POI_JUNK_RE.search(name))
            or bool(POI_FACILITY_RE.search(name)))


def is_lodging_or_meal(name: str, poi: dict) -> bool:
    tc = str(poi.get("typecode") or "")
    return tc[:2] in ("10", "05") or bool(LODGING_NAME_RE.search(name))


def _centroid(members: list[str], pois: dict) -> dict:
    return {"lon": sum(float(pois[n]["lon"]) for n in members) / len(members),
            "lat": sum(float(pois[n]["lat"]) for n in members) / len(members)}


def same_place(a: str, b: str) -> bool:
    """只合并可证明的同一设施/重复条目，不合并独立命名的母子景点。

    名称共享三字或距离相近都不足以证明同地点：西湖与西湖风景名胜区、
    拙政园与拙政园问雅都可能需要独立安排。显式设施后缀、括号分店编号或
    同前缀的园区字母/数字分区才是可重复利用的设施证据。
    """
    if not a or not b:
        return False
    if a == b:
        return True
    clean_a = re.sub(r"[（(][^)）]*(?:分店|门店|店|号店)[^)）]*[)）]", "", a).strip()
    clean_b = re.sub(r"[（(][^)）]*(?:分店|门店|店|号店)[^)）]*[)）]", "", b).strip()
    if clean_a == clean_b:
        return True
    stem_a = FACILITY_SUFFIX_RE.sub("", clean_a).strip(" -—·()（）")
    stem_b = FACILITY_SUFFIX_RE.sub("", clean_b).strip(" -—·()（）")
    if stem_a != clean_a and stem_b != clean_b:
        return stem_a == stem_b
    return ((stem_a == clean_b and len(clean_b) >= 2)
            or (stem_b == clean_a and len(clean_a) >= 2))


def merge_same_place(names: list[str], pois: dict) -> list[str]:
    """保留策展选择，只对同名设施或非常近的完全同名词干去重。

    不能用距离单独合并近邻景点；真实同地点有多个高德别名时，仅接受近距且
    名字归一后完全一致的情况。西湖与西湖风景名胜区这类独立长短名不合并。
    """
    def rank(n: str) -> tuple:
        return (-(_num(pois[n].get("rating")) or 0.0), len(n))

    def same_alias(a: str, b: str) -> bool:
        left = FACILITY_SUFFIX_RE.sub("", a).strip()
        right = FACILITY_SUFFIX_RE.sub("", b).strip()
        return bool(left and left == right
                    and km_between(pois[a], pois[b]) <= SAME_PLACE_MAX_KM)

    reps: list[str] = []
    for n in sorted(names, key=rank):
        if any(same_place(n, r) or same_alias(n, r) for r in reps):
            continue
        reps.append(n)
    return reps


def merge_with_audit(names: list[str], pois: dict) -> tuple[list[str], list[dict]]:
    kept = merge_same_place(names, pois)
    merges = []
    for name in names:
        if name in kept:
            continue
        representative = next((n for n in kept
                               if same_place(name, n)
                               or (FACILITY_SUFFIX_RE.sub("", name).strip()
                                   == FACILITY_SUFFIX_RE.sub("", n).strip())), None)
        if representative:
            merges.append({"from": name, "to": representative, "reason": "same_facility_or_exact_alias"})
    return kept, merges


def _kmeans_seeds(srt: list[str], pois: dict, k: int) -> list[str]:
    """确定性 k-means++ 播种：首点取经度最西的，之后每颗种子取"到已选种子最远"的那个点。
    旧的"按经度等距取点"只会沿东西切：成都实测 9 个点里老城 5 个、南部新区 4 个，
    等距取种子时三颗全落在老城（经度确实拉开了，纬度差 7 km 它看不见），
    分完就成了 1+4+4。farthest-point 只认距离，南北向的片区也分得开。"""
    seeds = [srt[0]]
    while len(seeds) < k:
        nxt = max(srt, key=lambda n: (min(km_between(pois[n], pois[s]) for s in seeds), n))
        seeds.append(nxt)
    return seeds


def cluster_by_days(names: list[str], pois: dict, k: int) -> list[list[str]]:
    """确定性 k-means（k=天数）：farthest-point 播种（`_kmeans_seeds`），迭代到不再变动，上限 12 轮。
    分天这件事交给代码，同一片区的点才会真的落在同一天。

    条数上下限由这一步兜住：候选总数已经被 suggest_order 截进 [lo*天数, hi*天数]，
    所以"组间条数差不超过 1"一成立，每天就自动落在 2~3 站里（下界 = total//k ≥ lo，
    上界 = ceil(total/k) ≤ hi）。两个会悄悄破坏这件事的分支：
    - 点数不够一天一个时旧代码把它们全塞进**一个**组（三天题三个点 → 建议只有 day1），
      现在改成一个点一天，剩下的天数由 suggest_order 报 thin_days；
    - 平衡只认"最满那一组里最近的点"，它一超 BALANCE_MAX_KM 就整批放弃，
      实测留下 4+3+1；现在最空的组先补、donor 挨个试，别的地方搬得动就别让这天空着。
    """
    if not names:
        return []
    k = max(1, k)
    srt = sorted(names, key=lambda n: float(pois[n]["lon"]))
    if k <= 1:
        return [list(names)]
    if len(srt) <= k:
        return [[n] for n in srt] + [[] for _ in range(k - len(srt))]
    centroids = [_centroid([n], pois) for n in _kmeans_seeds(srt, pois, k)]
    groups: list[list[str]] = []
    for _ in range(12):
        groups = [[] for _ in range(k)]
        for n in srt:
            j = min(range(k), key=lambda i: km_between(pois[n], centroids[i]))
            groups[j].append(n)
        moved = False
        for i, g in enumerate(groups):
            if not g:
                continue
            c = _centroid(g, pois)
            moved = moved or abs(c["lon"] - centroids[i]["lon"]) > 1e-6
            centroids[i] = c
        if not moved:
            break
    # 空组不能丢：需求天数与每个少景点日的缺口要能被上层审计。
    while len(groups) < k:
        groups.append([])
    for _ in range(2 * len(names)):
        if not any(groups):
            break
        lo_n = min(len(g) for g in groups)
        if max(len(g) for g in groups) - lo_n <= 1:
            break
        moved = False
        # 最空的组先补，donor 从最满的组开始试：只看"最满那一组里最近的点"时，
        # 它一超 BALANCE_MAX_KM 就整批放弃平衡，实测留下 4+3+1（那天只剩一个点）。
        for small in sorted(groups, key=len):
            c = _centroid(small, pois) if small else _centroid(groups[0], pois)
            for big in sorted(groups, key=len, reverse=True):
                if len(big) - len(small) < 2:
                    continue
                ordered = sorted(big, key=lambda n: km_between(pois[n], c))
                # 只搬 BALANCE_MAX_KM 以内的：溪口那种 30 km 的点挪进哪一组都是当天白跑几十公里，
                # "相邻两点过远"比"某天只有一个点"更伤方案质量。
                # 试过再加一层"搬过去必须比待在原组更近"：8000 组随机题里只改动 0.2% 的分组，
                # 且那几组反而更长——真正的问题在播种（见 `_kmeans_seeds`），不在这里。
                mover = next((n for n in ordered
                              if km_between(pois[n], c) <= BALANCE_MAX_KM), None)
                if mover is None:
                    continue
                big.remove(mover)
                small.append(mover)
                moved = True
                break
            if moved:
                break
        if not moved:
            break
    return sorted(groups, key=lambda g: (_centroid(g, pois)["lon"] if g else float("inf")))


def open_path(names: list[str], pois: dict, start: str | None = None) -> list[str]:
    """开放路径（终点不折回起点）：最近邻构造 + 2-opt 反转段消交叉。
    start 给了就当第一站（day1 从落脚点起步），没给就逐个试起点取最短——
    只按经度硬选首点会把南北向的点集钉成一条来回的线
    （宁波实测 5 个点：首点选南塘老街 11.3 km，选宁波博物院 8.2 km）。
    点数就是台账里本市景点那十来个，每次全量重算总长，不用局部增量。"""
    if not names:
        return []
    seeds = [start] if (start and start in names) else list(names)
    best: list[str] | None = None
    best_len = math.inf
    for s in seeds:
        rest = [n for n in names if n != s]
        seq = [s]
        while rest:
            nxt = min(rest, key=lambda n: km_between(pois[seq[-1]], pois[n]))
            rest.remove(nxt)
            seq.append(nxt)
        length = path_km(seq, pois)
        improved = True
        while improved and len(seq) > 3:
            improved = False
            for i in range(1, len(seq) - 1):
                for j in range(i + 1, len(seq)):
                    cand = seq[:i] + seq[i:j + 1][::-1] + seq[j + 1:]
                    d = path_km(cand, pois)
                    if d < length - 1e-9:
                        seq, length, improved = cand, d, True
        if length < best_len:
            best, best_len = seq, length
    return best or []


def arrival_hub(needs: dict, pois: dict, prefix: str) -> str | None:
    """day1 的落脚点：本市的火车站/汽车站，`{市}[东南西北]?站` 优先，地铁与进出站口不要。"""
    city = needs.get("destination_city") or ""
    cands = [n for n, p in pois.items()
             if is_transit_stop(n, p) and not POI_JUNK_RE.search(n) and "地铁站" not in n
             and (not prefix or str(p.get("adcode") or "")[:4] == prefix)]
    if not cands:
        return None
    pref = [h for h in cands if city and re.fullmatch(re.escape(city) + r"(高铁)?[东南西北]?站", h)]
    return (pref or cands)[0]


def tour_stops(needs: dict, pois: dict, adcode: str | None) -> list[str]:
    """本市、非车站非住宿非餐饮、同地点已合并的台账条目——能排进游览链的那一批。"""
    prefix = (adcode or "")[:4]
    names = [n for n, p in pois.items()
             if (not prefix or str(p.get("adcode") or "")[:4] == prefix)
             and not POI_JUNK_RE.search(n)
             and not is_transit_stop(n, p) and not is_lodging_or_meal(n, p)]
    return merge_same_place(names, pois)


def lodging_center(pois: dict, names: list[str]) -> str | None:
    """住宿周边搜的检索中心：取"到其它景点总距离最短"的那个真实坐标（medoid）。
    几何中心会被 30 km 外的溪口一把拽走，medoid 不随离群点漂。"""
    if not names:
        return None
    return pois[min(names, key=lambda a: sum(km_between(pois[a], pois[b])
                                             for b in names if b != a))]["coord"]


def suggest_order(needs: dict, pois: dict, adcode: str | None, hints: str = "") -> dict:
    """本市景点分到天、每天给一条不走回头路的开放路径，条数落在 SIGHTS_MIN/MAX_PER_DAY 里。
    车站/餐饮/住宿不进链：前者是锚点，后两者按"离哪一站最近"来挑，排进几何链会把顺序带歪。
    只有一个点、又离其它组 >BALANCE_MAX_KM 的（溪口那种）不当成一天：
    硬凑条数会让当天白跑几十公里，单独占一天又排成"一个点的半天"——
    它另列成 outliers，交回模型判断要不要专门跑一趟。
    候选先摘离群点、再按 hi*天数截断（必去点 → 这道题点名的检索 → 高德评分），
    顺序反过来的话离群点会白占一个名额，摘掉之后总数掉到下限以下却没得补。
    截断或摘除之后不足 lo*天数时按名次把剩下的候选补回来——
    "每天至少两站"是下限，不能因为一次 `{city}景点` 带回的排名低就整天空掉。
    补完仍然给不出两站的那些天记进 `thin_days`，由上下文那句话直接告诉模型去补，
    因为候选本来就是死的（宁波实测 day2 三条全是泛检索的广场，模型自己丢了两个）。"""
    prefix = (adcode or "")[:4]
    stops = tour_stops(needs, pois, adcode)
    if len(stops) < 2:
        return {"days": [], "outliers": [], "spare": [], "thin_days": list(range(1, max(2, int(
            _num(needs.get("days")) or 1) + 1)))}
    days = max(1, min(7, int(_num(needs.get("days")) or 1)))
    must = needs.get("must_visit") or []

    def rank(n: str) -> tuple:
        named = not GENERIC_QUERY_RE.search(str(pois[n].get("q") or "")) or (
            len(n) >= 4 and n in hints)
        return (not any(m and (m in n or n in m) for m in must),
                not named,
                -(_num(pois[n].get("rating")) or 0.0))

    ranked = sorted(stops, key=rank)
    lone = [n for n in ranked
            if all(km_between(pois[n], pois[m]) > BALANCE_MAX_KM for m in ranked if m != n)]
    keep = [n for n in ranked if n not in lone]
    pool = keep[:SIGHTS_MAX_PER_DAY * days]
    if len(pool) < 2:
        return {"days": [], "outliers": lone, "spare": [], "thin_days": list(range(1, days + 1))}
    hub = arrival_hub(needs, pois, prefix)
    groups = cluster_by_days(pool, pois, days)
    out = []
    extra: list[str] = []
    for i, g in enumerate(groups, 1):
        seed = None
        if i == 1 and hub:
            seed = min(g, key=lambda n: km_between(pois[n], pois[hub]))
        seq = open_path(g, pois, seed)
        # 上限要落在每一天上：平衡只搬 BALANCE_MAX_KM 以内的点，两片各 7/5 个的台账
        # （市区 + 溪口那种）搬不动，就会留出一个 7 站的日子。这时按建议链砍到 3 站、
        # 多出来的另列备选让模型自己换着排，既不超上限也不硬把点拖到对岸。
        if len(seq) > SIGHTS_MAX_PER_DAY:
            extra += seq[SIGHTS_MAX_PER_DAY:]
            seq = seq[:SIGHTS_MAX_PER_DAY]
        out.append({"day": i, "names": seq, "km": round(path_km(seq, pois), 1)})
    thin = [d["day"] for d in out if len(d["names"]) < SIGHTS_MIN_PER_DAY]
    thin += list(range(len(out) + 1, days + 1))   # 候选连一天一个都排不满
    return {"days": out, "outliers": lone, "spare": extra, "thin_days": sorted(set(thin))}
