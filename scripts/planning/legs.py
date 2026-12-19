"""路段折线：direction 结果摊成可回查清单 + 折线抽取 + 终稿补腿。

验收口径：折线数按 md5(path) 去重后的条数并看 path_status
（measured/missing/cross_city），不能数"有 path 的条目"——
一条实测腿会被多个交通段认领的情况由 match_leg 的 claimed 拦住。
"""

from __future__ import annotations

from .external import resolve_ref
from .geo import km_between, _num

MAX_PATH_POINTS = 300   # 一条腿的实测折线抽稀到这个点数，够画且不让 JSON 爆掉
LEG_TOPUP_CAP = 10      # legacy 对照路径的补腿条数上限：direction 是个人 key 日配额 5000 的便宜接口
STOPS_PER_DAY_MAX = 6   # 每天最多的停留点：3 个景点 + 2 餐 + 1 住宿


def leg_topup_cap(days: int) -> int:
    """curated 的补腿上限随天数走。固定 10 条罩不住三日题：每天 2 个景点加两餐、非末日再住一晚，
    相邻对至少 11 条（2/3/2 是 12 条）——12-08 四城武汉截了 1 条、杭州截了 2 条，全落在第三天，
    于是三日题不可能 degraded=false。下限仍是 LEG_TOPUP_CAP，单日两日题的行为不变。"""
    return max(LEG_TOPUP_CAP, (STOPS_PER_DAY_MAX - 1) * max(1, days) + 2)


def leg_index(ext: dict) -> list[dict]:
    """把已请求的路段结果摊成可回查的清单：起终点名、耗时、票价、实测折线。
    transit 只取第一个方案（与注入上下文给模型看的保持一致）。"""
    coord_names = {p["coord"]: n for n, p in ext["pois"].items()}
    out = []
    for tool_name, args, payload in ext["results"]:
        if tool_name != "get_amap_direction" or not payload.get("ok"):
            continue
        route = (payload.get("data") or {}).get("route") or {}
        node = (route.get("transits") or [None])[0] or (route.get("paths") or [None])[0]
        if node is None:
            continue
        cost = node.get("cost") or {}
        duration = cost.get("duration") or node.get("duration")
        fee = _num(cost.get("transit_fee"))
        if args.get("mode") == "walking" and duration and fee is None:
            # 步行实测腿不花钱，记 0 元而不是 None：12-19 苏州 4 条步行腿全进了 unknown_item_ids，
            # "市内交通 4 个未知项"是假缺口（未知 ≠ 免费，但步行就是 0，有实测时长才算数）。
            fee = 0
        out.append({
            "a": coord_names.get(args.get("origin"), args.get("origin")),
            "b": coord_names.get(args.get("destination"), args.get("destination")),
            # 端点坐标也留着：模型写"宁波站→天一阁博物院"，链上却叫"宁波火车站/天一阁"，
            # 纯按名字对就整段丢折线（宁波实测 7 条腿只落 1 条）。
            "a_coord": args.get("origin"), "b_coord": args.get("destination"),
            "mode": args.get("mode"),
            "minutes": max(1, int(float(duration or 0)) // 60) if duration else None,
            "fee": fee,
            "path": polyline_of(node),
        })
    return out


def polyline_of(node: dict) -> list[list[float]]:
    """沿返回体的字段顺序拼出实测折线。v5 把 polyline 放在 paths[].steps[].polyline
    与 transit segments[].walking.steps[] / segments[].bus.buslines[] 里，
    层级随 mode 变，所以按出现顺序递归收集，不认死路径。"""
    chunks: list[str] = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "polyline" and isinstance(v, str) and v:
                    chunks.append(v)
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(node)
    pts: list[list[float]] = []
    for chunk in chunks:
        for pair in chunk.strip().rstrip(";").split(";"):
            x, _, y = pair.partition(",")
            try:
                lon, lat = float(x), float(y)
            except ValueError:
                continue
            if pts and pts[-1] == [lon, lat]:
                continue
            pts.append([lon, lat])
    if len(pts) > MAX_PATH_POINTS:
        stride = -(-len(pts) // MAX_PATH_POINTS)
        pts = pts[::stride] + [pts[-1]]
    return pts


def match_leg(name: str, legs: list[dict], pois: dict | None = None,
              claimed: set | None = None) -> dict | None:
    """交通段回查实测路段。

    两端都能从台账解析出坐标时，**坐标就是终审**：对不上说明这条腿没实测过，不再按名字猜。
    名字兜底只留给解析不出坐标的情况（模型写了简称），且要求两端**各自**在正确方向上命中。
    宁波栽过两次：`宁波站 → 宁波站南广场地下停车场` 这条 300 m 步行腿同时命中了
    "杭州东→宁波站""宁波站→南塘老街""宁波站→杭州东"三段（"宁波站"既是它的起点，
    又是"宁波站南广场…"的子串），三条不同的腿共用一条折线——在地图上就是"线又没了"。
    同一条折线也不能分给两段（`claimed`）。
    """
    parts = [p.strip() for p in str(name or "").split("→")]
    if len(parts) != 2:
        return None
    taken = claimed or set()

    def free(leg: dict) -> bool:
        return (leg.get("a_coord"), leg.get("b_coord")) not in taken

    if pois:
        a, b = resolve_ref(parts[0], pois), resolve_ref(parts[1], pois)
        if a and b:
            for leg in legs:
                if leg.get("a_coord") == a and leg.get("b_coord") == b and free(leg):
                    return leg
            return None        # 坐标都对得上号却没这条腿：就是没测过

    def rel(p: str, leg_name: str) -> bool:
        return bool(p) and bool(leg_name) and (leg_name == p or p in leg_name or leg_name in p)

    for leg in legs:
        if not free(leg) or leg.get("a_coord") == leg.get("b_coord"):
            continue
        if rel(parts[0], leg["a"]) and rel(parts[1], leg["b"]):
            return leg
    return None


def split_leg_names(it: dict) -> list[str]:
    """交通段 name 里的"甲→乙"两端；非交通段返回空。"""
    import re
    if (it.get("type") or "") != "transit":
        return []
    name = str(it.get("name") or "")
    return [s.strip() for s in re.split(r"→|->", name) if s.strip()]


def adjacent_leg_calls(groups: list[dict], pois: dict, adcode: str | None,
                       city: str, legs: list[dict], cap: int = LEG_TOPUP_CAP) -> list[tuple[str, dict]]:
    """终稿成形后，把交通段自己声明、却没测过的端点对补成 direction 请求。

    `pick_legs` 的链是在方案成形之前按台账最近邻挑的，模型自己插进来的餐饮/住宿与
    "从到达枢纽出发的那一段"从来不在那条链里——宁波实测 11 条交通段有 5 条根本没发过请求，
    前端只能显示"路线待实测"。
    配对直接用交通段写的"甲→乙"，走 `match_leg` 同一套 `resolve_ref` 解析——
    测的与回查的必须是一套口径。改成按"非交通条目的相邻对"补实测过一次，
    结果模型声明 `宁波站→天一阁·月湖`、补腿却只测了中间夹着餐厅的两段，照样缺线。
    跨城腿两端都在台账里时照旧会补，对侧没坐标就自然补不到。
    """
    by_coord = {p["coord"]: p for p in pois.values() if p.get("coord")}
    seen = {(l["a_coord"], l["b_coord"]) for l in legs}
    out: list[tuple[str, dict]] = []
    for g in groups:
        for seg in g.get("items") or []:
            if len(out) >= cap:
                return out
            if (seg.get("type") or "attraction") != "transit":
                continue
            parts = split_leg_names(seg)
            if len(parts) != 2:
                continue
            a, b = resolve_ref(parts[0], pois), resolve_ref(parts[1], pois)
            pa_, pb_ = by_coord.get(a), by_coord.get(b)
            if not a or not b or a == b or (a, b) in seen or not pa_ or not pb_:
                continue
            seen.add((a, b))
            # mode 与主波同一口径：2.5 km 内算步行，否则公交（city1/city2 只认 adcode）。
            out.append(("get_amap_direction",
                        {"origin": a, "destination": b,
                         "mode": "walking" if km_between(pa_, pb_) <= 2.5 else "transit",
                         "city1": pa_.get("adcode") or adcode or city,
                         "city2": pb_.get("adcode") or adcode or city}))
    return out
