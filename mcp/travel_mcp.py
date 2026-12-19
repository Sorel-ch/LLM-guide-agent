import functools
import inspect
import json
import os
import re
import time
from typing import Any
import httpx
from mcp import types
from mcp.server.fastmcp import FastMCP
from pathlib import Path


def _load_local_env() -> None:
    """从仓库根 .env 补全缺失的环境变量，使 Key 不依赖启动方式。"""
    for env_file in (
        Path(__file__).resolve().parent.parent / ".env",
        Path(__file__).resolve().parent / ".env",
    ):
        if not env_file.exists():
            continue
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_local_env()

APP_NAME = "travel"
DEFAULT_TIMEOUT = float(os.getenv("AMAP_HTTP_TIMEOUT", "10"))
# cost 必带：v5 只有请求了 cost 才返回 paths[].time 与 transits[].cost.duration
DEFAULT_SHOW_FIELDS = "cost,polyline,navi,tmc"
LOG_LEVEL = os.getenv("MCP_LOG_LEVEL", "ERROR")
# 百度千帆 AI 搜索（web_search）：秘塔额度用完后替换为它。
# 接口按"中文/全角字符算 2 个单位、ASCII 算 1"限长 72，超长直接拒绝而不是截断；
# 单次最多 50 条（top_k）。响应 references[] 的 title/url/snippet/content/date/website
# 在工具层归一成 data.webpages，下游只认这一种形状。
QIANFAN_SEARCH_URL = os.getenv("QIANFAN_SEARCH_URL", "https://qianfan.baidubce.com/v2/ai_search/web_search")
QIANFAN_API_KEY = os.getenv("QIANFAN_API_KEY") or os.getenv("BAIDU_API_KEY")
QIANFAN_TIMEOUT = float(os.getenv("QIANFAN_HTTP_TIMEOUT", "30"))
QIANFAN_CONTENT_CHARS = int(os.getenv("QIANFAN_CONTENT_CHARS", "1200"))
QIANFAN_QUERY_UNITS = 72
QIANFAN_TOP_K_MAX = 50
QIANFAN_SUCCESS_CODES = (None, 0, "0", 200, "200")
QIANFAN_RECENCY = ("week", "month", "semiyear", "year")

# 12306 网页端接口（非官方开放 API，自用低频查询）：城际车次/时刻/席别票价唯一可靠来源。
# 2026-12-13 实测：匿名可走通 init→query→queryTicketPrice 全链，四城 8 OD 串行 0 风控；
# **Referer 必须带与查询匹配的 linktypeid/站点/日期参数**，否则换日期一律返回 HTML 错误页
# （"网络可能存在问题"）——那不是风控，是参数校验，别误判成被封。
# 查询路径会变（query/queryZ/queryG…），每次会话从 init 页 JS 读 CLeftTicketUrl，不许写死。
RAIL_BASE = "https://kyfw.12306.cn"
RAIL_TIMEOUT = float(os.getenv("RAIL_HTTP_TIMEOUT", "20"))
RAIL_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
RAIL_PRESALE_DAYS = 15          # 实测 12-27（第15天）有数据、12-28 返回错误页
# 2026-12-19 实测（杭州 HZH→苏州 SZH）：城市级查询把**地级市范围内所有车站的两两组合**都列出来，
# 同一班车按乘车区间拆成多行——G3272 既是"杭州西→盛泽 07:42"又是"杭州西→常熟 09:18"。
# 行内 f[6]/f[7] 是乘客这一段的上/下车站，f[4]/f[5] 才是列车始发/终到。上一轮按发车先后挑首班，
# 挑中的 G3272 下车站是常熟（离苏州老城几十公里），所以默认班次优先城市名开头的市区站，
# 并把各组合的候选留给规划端按坐标挑。
RAIL_OUTBOUND_WINDOW = ("07:00", "10:00")   # 去程默认挑这一时段：再早赶不上，再晚半天没了
RAIL_OPTIONS_PER_PAIR = 4                    # 每个"上车站→下车站"组合留几班候选
RAIL_OPTIONS_MAX = 24
RAIL_SEAT_LABELS = {"O": "二等座", "M": "一等座", "A9": "商务座", "P": "特等座",
                    "A1": "硬座", "A2": "软座", "A3": "硬卧", "A4": "软卧",
                    "A6": "高级软卧", "F": "动卧", "WZ": "无座"}
# 站码表与查询路径进程内缓存（站码表 137KB，基本不变；路径每次会话核对一次即可）
_RAIL_STATE: dict[str, Any] = {"stations": None, "path": None, "client_cookies": None}

mcp = FastMCP(APP_NAME, log_level=LOG_LEVEL)


_KEY_IN_TEXT = re.compile(r"(?i)(key=)[^&\s'\"]+")


def mask_secrets(text: str) -> str:
    """抹掉错误信息里可能出现的明文 Key（httpx 异常会把完整 URL 带进来）。"""
    return _KEY_IN_TEXT.sub(r"\1***", text)


def ok(data: Any, query: dict[str, Any] | None = None) -> dict[str, Any]:
	return {
		"ok": True,
		"error_code": None,
		"error_msg": None,
		"query": query or {},
		"data": data,
		"meta": {"source": "AMap API"},
	}


def fail(code: str, msg: str, raw: Any = None) -> dict[str, Any]:
	payload = {
		"ok": False,
		"error_code": code,
		"error_msg": mask_secrets(msg),
		"data": None,
		"meta": {"source": "AMap API"},
	}
	if raw is not None:
		payload["raw"] = raw
	return payload


def get_api_key(api_key: str | None) -> str | None:
	return api_key or os.getenv("AMAP_API_KEY")


def websearch_ok(data: Any, query: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "ok": True,
        "error_code": None,
        "error_msg": None,
        "query": query or {},
        "data": data,
        "meta": {"source": "Baidu Qianfan AI Search"},
    }


def websearch_fail(code: str, msg: str, raw: Any = None,
                   query: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = {
        "ok": False,
        "error_code": code,
        "error_msg": mask_secrets(msg),
        "data": None,
        "query": query or {},
        "meta": {"source": "Baidu Qianfan AI Search"},
    }
    if raw is not None:
        payload["raw"] = raw
    return payload


# ---------------------------------------------------------------------------
# 对外返回层：紧凑序列化 + 会话内去重
#
# 实测一次规划 140 秒里有 123 秒花在模型往返上，而往返耗时基本由上下文长度决定；
# FastMCP 对 dict 返回值一律按 indent=2 序列化，白白多占约四成体积。同参数再打一次
# 外部接口则纯烧配额（上一轮就为"拿耗时"整条重发过 4 次）。两件事都在这一层解决，
# 所以七个工具函数本体保持返回 dict，只在注册时包一层。
# ---------------------------------------------------------------------------

DEDUP_TTL = float(os.getenv("TRAVEL_DEDUP_TTL", "900"))
_CALL_CACHE: dict[str, tuple[float, int, dict[str, Any]]] = {}  # 参数指纹 -> (时间, 第几次, 返回体)
_POI_SEEN: dict[str, int] = {}  # POI/tip 的 id -> 首次出现在第几次调用
_STATE = {"seq": 0}


def _compact(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _text_result(payload: dict[str, Any]) -> types.CallToolResult:
    """只留一份正文。

    工具函数直接返回 dict 时，FastMCP 会同时给出 indent=2 的 text 正文和一份
    structuredContent；实测一次天气调用 3637 B 里有 1281 B 是同一份数据的重复。
    显式构造 CallToolResult 并注解为它，才会完全不走结构化那条路。
    """
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=_compact(payload))],
        structuredContent=None,
    )


def _fingerprint(name: str, args: dict[str, Any]) -> str:
    kept = {k: v for k, v in args.items() if k != "api_key" and v not in (None, "", [], {})}
    return f"{name}|{json.dumps(kept, sort_keys=True, ensure_ascii=False, separators=(',', ':'))}"


def _mark_seen_entities(payload: dict[str, Any]) -> None:
    """换关键词搜到同一个 POI 时（"杭州东站" / "火车东站"），标出来让模型看得见。"""
    data = payload.get("data") or {}
    rows = data.get("pois") or data.get("tips") or []
    if not isinstance(rows, list):
        return
    with_id = [r for r in rows if isinstance(r, dict) and r.get("id")]
    dupes = 0
    for row in with_id:
        seen = _POI_SEEN.get(row["id"])
        if seen:
            row["seen_in_call"] = seen
            dupes += 1
        else:
            _POI_SEEN[row["id"]] = _STATE["seq"]
    if with_id and dupes == len(with_id):
        payload.setdefault("meta", {})["note"] = (
            "这些 POI 之前的调用已全部返回过（seen_in_call 标明是第几次），"
            "坐标等信息在上文里，不必再换关键词重复检索"
        )


def travel_tool(fn):
    sig = inspect.signature(fn)

    def finish(args: dict[str, Any], payload: dict[str, Any]) -> types.CallToolResult:
        key = _fingerprint(fn.__name__, args)
        hit = _CALL_CACHE.get(key)
        if hit and time.time() - hit[0] < DEDUP_TTL:
            _ts, seq, cached = hit
            # 只改顶层 meta，浅拷贝即可，不动缓存里的对象
            meta = {**(cached.get("meta") or {}), "reused_call": seq}
            meta["note"] = f"参数与第 {seq} 次调用完全相同，已复用其结果，本次未请求外部接口"
            return _text_result({**cached, "meta": meta})

        _STATE["seq"] += 1
        payload.setdefault("meta", {})["call_seq"] = _STATE["seq"]
        _mark_seen_entities(payload)
        if payload.get("ok"):  # 失败不缓存，否则瞬时错误会把后续重试一起挡掉
            _CALL_CACHE[key] = (time.time(), _STATE["seq"], payload)
        return _text_result(payload)

    def args_of(call_args, call_kwargs):
        return dict(sig.bind(*call_args, **call_kwargs).arguments)

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def wrapper(*call_args, **call_kwargs):
            return finish(args_of(call_args, call_kwargs), await fn(*call_args, **call_kwargs))
    else:

        @functools.wraps(fn)
        def wrapper(*call_args, **call_kwargs):
            return finish(args_of(call_args, call_kwargs), fn(*call_args, **call_kwargs))

    # 注解成 CallToolResult 才能让 FastMCP 不再生成 output schema（否则返回 dict 会被双份序列化）
    wrapper.__signature__ = sig.replace(return_annotation=types.CallToolResult)
    return mcp.tool()(wrapper)


def query_units(text: str) -> int:
    """千帆按"全角/非 ASCII 字符算 2 个单位、ASCII 算 1"限长 72，超了整条拒绝。
    中文题面（"上海 豫园 门票 官方 价格"）很容易顶到，按单位截断而不是按字数。"""
    return sum(1 if ord(ch) <= 0x7F else 2 for ch in text)


def fit_query(text: str, limit: int = QIANFAN_QUERY_UNITS) -> str:
    text = " ".join(str(text or "").split())
    if query_units(text) <= limit:
        return text
    kept, used = [], 0
    for ch in text:
        w = 1 if ord(ch) <= 0x7F else 2
        if used + w > limit:
            break
        kept.append(ch)
        used += w
    return "".join(kept).strip()


def _clip(text: Any, limit: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[:limit] + "…"


def normalize_references(rows: Any, content_chars: int = QIANFAN_CONTENT_CHARS) -> list[dict[str, Any]]:
    """references[] → 下游统一的 webpages[]。

    content 是整页正文，一条几千字；进模型上下文等于拿几万字符换三行摘要，
    所以截到 content_chars 并保留原长，需要全文时调用方能看出被截过。
    """
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        content = str(row.get("content") or "")
        out.append({
            "title": row.get("title") or "",
            "url": row.get("url") or "",
            "snippet": row.get("snippet") or "",
            "summary": row.get("summary") or "",
            "date": row.get("date") or "",
            "website": row.get("website") or "",
            "web_anchor": row.get("web_anchor") or "",
            "content": _clip(content, content_chars),
            "content_chars": len(content),
        })
    return out


@travel_tool
async def qianfan_web_search(
    q: str,
    size: int = 10,
    recency: str | None = None,
    include_content: bool = False,
) -> dict[str, Any]:
    """百度千帆 AI 搜索（web_search）：替代秘塔网页搜索的现查入口。

    Args:
        q: 查询词。按千帆的 72 单位口径自动截断（中文算 2）。
        size: 返回条数 1-50（映射 resource_type_filter[].top_k）。
        recency: 时间范围，week/month/semiyear/year；不传不限。
        include_content: 为 True 时 data.webpages[].content 保留截断后的正文，
            否则该字段置空——模型只需要标题与摘要时别白占上下文。
    """
    if size < 1 or size > QIANFAN_TOP_K_MAX:
        return websearch_fail("INVALID_ARGUMENT", f"size 必须在 1-{QIANFAN_TOP_K_MAX} 之间。", query={"q": q})
    if recency and recency not in QIANFAN_RECENCY:
        return websearch_fail("INVALID_ARGUMENT",
                              f"recency 只能是 {'/'.join(QIANFAN_RECENCY)}。", query={"q": q})
    if not QIANFAN_API_KEY:
        return websearch_fail("MISSING_QIANFAN_API_KEY",
                              "缺少千帆 API Key，请设置 QIANFAN_API_KEY（或 BAIDU_API_KEY）。", query={"q": q})

    query_text = fit_query(q)
    if not query_text:
        return websearch_fail("INVALID_ARGUMENT", "q 不能为空。", query={"q": q})

    payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": query_text}],
        "search_source": "baidu_search_v2",
        "resource_type_filter": [{"type": "web", "top_k": size}],
        "edition": "standard",
    }
    if recency:
        payload["search_recency_filter"] = recency

    query = {"q": q, "sent_q": query_text, "size": size, "recency": recency}
    headers = {"Authorization": f"Bearer {QIANFAN_API_KEY}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=QIANFAN_TIMEOUT) as client:
            resp = await client.post(QIANFAN_SEARCH_URL, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        return websearch_fail("UPSTREAM_HTTP_ERROR", f"请求千帆 AI 搜索失败: {exc}", query=query)

    if resp.status_code != 200:
        return websearch_fail("UPSTREAM_HTTP_ERROR",
                              f"千帆 AI 搜索返回 HTTP {resp.status_code}: {resp.text[:300]}",
                              query=query)
    try:
        body = resp.json()
    except ValueError:
        return websearch_fail("UPSTREAM_BAD_JSON", "千帆 AI 搜索返回的不是 JSON。", query=query)

    # 千帆把错误也放在 200 里：code 非成功值且没有 references 时才是真失败；
    # 有 references 就当成功（code 字段文档称只在出错时出现，但不能据此假设出现即失败）。
    refs = body.get("references") or []
    if body.get("code") not in QIANFAN_SUCCESS_CODES and not refs:
        return websearch_fail("UPSTREAM_BUSINESS_ERROR",
                              f"千帆 AI 搜索失败：{body.get('code')} {body.get('message') or ''}".strip(),
                              raw=body, query=query)

    pages = normalize_references(refs)
    if not include_content:
        for p in pages:
            p["content"] = ""
    if not pages:
        # 空结果不是故障，但调用方要能区分"没查到"与"接口挂了"。
        return {**websearch_ok({"webpages": [], "request_id": body.get("request_id")}, query=query),
                "error_code": "UPSTREAM_NO_RESULT"}
    return websearch_ok({"webpages": pages, "request_id": body.get("request_id")}, query=query)


def rail_ok(data: Any, query: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": True, "error_code": None, "error_msg": None,
            "query": query or {}, "data": data, "meta": {"source": "12306 web"}}


def rail_fail(code: str, msg: str, query: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": False, "error_code": code, "error_msg": mask_secrets(msg),
            "data": None, "query": query or {}, "meta": {"source": "12306 web"}}


def _rail_station_code(client: httpx.Client, name: str) -> tuple[str, str] | None:
    """站名→(电报码, 官方站名)。城市名有城市级码（杭州=HZH），具体车站优先精确命中。
    站码表 station_name.js 匿名可拉、进程内缓存；格式 @bjb|北京北|VAP|beijingbei|bjb|0。"""
    if _RAIL_STATE["stations"] is None:
        resp = client.get(f"{RAIL_BASE}/otn/resources/js/framework/station_name.js")
        resp.raise_for_status()
        table: dict[str, tuple[str, str]] = {}
        for row in resp.text.split("@"):
            parts = row.split("|")
            if len(parts) >= 3 and parts[1] and re.fullmatch(r"[A-Z]+", parts[2]):
                table.setdefault(parts[1], (parts[2], parts[1]))
        _RAIL_STATE["stations"] = table
    table = _RAIL_STATE["stations"]
    for key in (name, name.rstrip("站"), name + "站"):
        if key in table:
            return table[key]
    # "杭州东"没建索引时兜底前缀唯一命中；多候选不猜（"苏州"命中苏州/苏州北/苏州园区…时城市码已优先）。
    hits = [(code, official) for station, (code, official) in table.items() if station.startswith(name)]
    return hits[0] if len(hits) == 1 else None


def _rail_query_path(client: httpx.Client) -> str:
    """init 页拿 Cookie，并从 JS 读当前查询路径（query/queryZ/queryG…会变）。"""
    resp = client.get(f"{RAIL_BASE}/otn/leftTicket/init")
    resp.raise_for_status()
    m = re.search(r"var CLeftTicketUrl = '([^']+)'", resp.text)
    _RAIL_STATE["path"] = m.group(1) if m else "leftTicket/query"
    return _RAIL_STATE["path"]


def _rail_referer(from_name: str, from_code: str, to_name: str, to_code: str, date: str) -> str:
    from urllib.parse import quote
    return (f"{RAIL_BASE}/otn/leftTicket/init?linktypeid=dc"
            f"&fs={quote(from_name)},{from_code}&ts={quote(to_name)},{to_code}"
            f"&date={date}&flag=N,N,Y")


def _rail_price_value(raw: Any) -> int | None:
    """票价字段是 '¥133.0' 字符串；空数组/'*'/'--' 表示无该席别。"""
    if not isinstance(raw, str):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)", raw)
    return int(float(m.group(1))) if m else None


def _rail_parse_rows(rows: list, code_map: dict) -> list[dict]:
    """leftTicket 行 → 车次字典。f[6]/f[7] 是**本行乘客的上车站/下车站**（乘车区间两端），
    不是列车始发/终到（那在 f[4]/f[5]，且常不在 map 里解不出名字）。"""
    trains = []
    for row in rows:
        f = str(row).split("|")
        if len(f) < 36 or not f[3].startswith(("G", "D", "C", "Z", "T", "K")):
            continue
        trains.append({"train_no": f[2], "code": f[3],
                       "board_station": code_map.get(f[6], f[6]),
                       "alight_station": code_map.get(f[7], f[7]),
                       "depart": f[8], "arrive": f[9], "duration": f[10],
                       "from_station_no": f[16], "to_station_no": f[17], "seat_types": f[35]})
    return trains


def _rail_pick(trains: list[dict], *, depart_after: str | None = None, train: str | None = None,
               alight_city: str = "", board_city: str = "") -> tuple[list[dict], dict, list[dict]]:
    """选默认班次并整理候选清单。纯函数，零网络回归直接测。

    - 指定 train：只在该车里取（规划端挑好车次后定价用），不再看时段；给了车站名就只认
      "这个上车站 → 这个下车站"的那一段——城市级 OD 的同一班车按乘车区间拆成多行，头一行
      未必是问的那段（2026-12-19 实测：杭州东→苏州 查 G7372，头一行 09:50 到苏州园区 ¥124，
      到苏州站是 10:03）。
    - depart_after：取它之后最早的班次；没有更晚的就返回当天末班，来不来得及由调用方按时刻判断。
    - 都不给：去程默认 07:00-10:00 最早一班。
    城市级查询到的站遍布全地级市：默认班次只在"站名以到达城市名开头"的行里挑（县级站如
    常熟/盛泽离市区几十公里），一个都没有才放开。options 按"上车站→下车站"组合各留几班。
    """
    fast = sorted((t for t in trains if t["code"][:1] in "GDC"), key=lambda t: t["depart"])
    fast = fast or sorted(trains, key=lambda t: t["depart"])
    if train:
        cand = [t for t in trains if t["code"] == train.upper()]
        segment = [t for t in cand if (not alight_city or t["alight_station"] == alight_city)
                   and (not board_city or t["board_station"] == board_city)]
        cand = segment or cand
    elif depart_after and re.fullmatch(r"\d{1,2}:\d{2}", depart_after):
        cand = [t for t in fast if t["depart"] >= depart_after] or [fast[-1]]
    else:
        cand = ([t for t in fast if RAIL_OUTBOUND_WINDOW[0] <= t["depart"] <= RAIL_OUTBOUND_WINDOW[1]]
                or fast)
    pick = cand[0] if cand else {}
    key = alight_city.rstrip("市")
    if not train and key:
        pick = next((t for t in cand if t["alight_station"].startswith(key)), pick)
    options, per_pair, seen = [], {}, set()
    for t in cand:
        pair = (t["board_station"], t["alight_station"])
        if (t["code"], *pair) in seen or per_pair.get(pair, 0) >= RAIL_OPTIONS_PER_PAIR:
            continue
        seen.add((t["code"], *pair))
        per_pair[pair] = per_pair.get(pair, 0) + 1
        options.append({k: t[k] for k in ("code", "depart", "arrive", "duration",
                                          "board_station", "alight_station")})
        if len(options) >= RAIL_OPTIONS_MAX:
            break
    return cand, pick, options


@travel_tool
def get_train_ticket(
    from_city: str,
    to_city: str,
    date: str,
    seat: str = "O",
    depart_after: str | None = None,
    options_only: bool = False,
    train: str | None = None,
) -> dict[str, Any]:
    """12306 城际火车票查询：车次、发到时刻与席别票价（网页端接口，非官方开放 API）。

    自用低频查询（一次规划 2~4 次调用），不做购票/抢票/批量补数。
    行程日期超出预售期（15 天）时返回 UPSTREAM_OUT_OF_PRESALE，调用方应降级网页搜索。

    城市级查询（"杭州"→"苏州"）会列出两地范围内所有车站的组合，同一班车按乘车区间拆成多行。
    data.options 按组合各留几班候选（code/depart/arrive/duration/board_station/alight_station）；
    默认班次只保证时刻真实，到哪个站离景点近要由调用方按坐标挑——
    挑好后用 from_city/to_city 传具体车站、train 传车次再查一次拿票价。

    Args:
        from_city: 出发城市或车站名，例如 "杭州" 或 "杭州东"。城市名用城市级电报码，覆盖全城车站。
        to_city: 到达城市或车站名。
        date: 乘车日期 YYYY-MM-DD，须在预售期内（今天起 15 天）。
        seat: 席别代码，O=二等座（默认）、M=一等座、A9=商务座、A1=硬座、A3=硬卧、A4=软卧。
        depart_after: 最早发车时刻 HH:MM；返程用它选"当天活动结束+赴站"之后的班次。
            没有更晚班次时返回当天末班，调用方按时刻判断来不来得及。
        options_only: 只返回候选清单 data.options，不查票价（规划端先挑车次再定价，省一次请求）。
        train: 指定车次号（如 "G1866"），配合具体车站查询，只取"这个上车站 → 这个下车站"那一行的价。
    """
    from datetime import date as _date, timedelta
    query = {"from_city": from_city, "to_city": to_city, "date": date, "seat": seat,
             "depart_after": depart_after, "train": train}
    if seat not in RAIL_SEAT_LABELS:
        return rail_fail("INVALID_ARGUMENT", f"seat 只能是 {'/'.join(RAIL_SEAT_LABELS)}。", query)
    try:
        travel_date = _date.fromisoformat(date)
    except ValueError:
        return rail_fail("INVALID_ARGUMENT", "date 须为 YYYY-MM-DD。", query)
    today = _date.today()
    if travel_date < today:
        return rail_fail("INVALID_ARGUMENT", "乘车日期不能早于今天。", query)
    if travel_date > today + timedelta(days=RAIL_PRESALE_DAYS - 1):
        return rail_fail("UPSTREAM_OUT_OF_PRESALE",
                         f"{date} 超出预售期（{RAIL_PRESALE_DAYS} 天），无当日车次与票价。", query)
    try:
        with httpx.Client(timeout=RAIL_TIMEOUT, follow_redirects=True,
                          headers={"User-Agent": RAIL_UA}) as client:
            path = _rail_query_path(client)
            src = _rail_station_code(client, from_city)
            dst = _rail_station_code(client, to_city)
            if not src or not dst:
                missing = from_city if not src else to_city
                return rail_fail("STATION_NOT_FOUND", f"站名没有唯一电报码：{missing}", query)
            from_code, from_name = src
            to_code, to_name = dst
            referer = _rail_referer(from_name, from_code, to_name, to_code, date)
            resp = client.get(f"{RAIL_BASE}/otn/{path}",
                              params={"leftTicketDTO.train_date": date,
                                      "leftTicketDTO.from_station": from_code,
                                      "leftTicketDTO.to_station": to_code,
                                      "purpose_codes": "ADULT"},
                              headers={"Referer": referer})
            if "json" not in resp.headers.get("content-type", ""):
                # HTML 错误页多为 Referer/路径不匹配，重试一次（重读路径）再判失败。
                path = _rail_query_path(client)
                resp = client.get(f"{RAIL_BASE}/otn/{path}",
                                  params={"leftTicketDTO.train_date": date,
                                          "leftTicketDTO.from_station": from_code,
                                          "leftTicketDTO.to_station": to_code,
                                          "purpose_codes": "ADULT"},
                                  headers={"Referer": referer})
                if "json" not in resp.headers.get("content-type", ""):
                    return rail_fail("UPSTREAM_BLOCKED",
                                     "12306 返回非 JSON（错误页/风控），本次查询失败。", query)
            body = resp.json()
            data = body.get("data") or {}
            trains = _rail_parse_rows(data.get("result") or [], data.get("map") or {})
            if not trains:
                return {**rail_ok({"trains": [], "date": date}, query),
                        "error_code": "UPSTREAM_NO_RESULT"}
            cand, pick, options = _rail_pick(trains, depart_after=depart_after, train=train,
                                             alight_city=to_name, board_city=from_name)
            if not pick:
                return rail_fail("UPSTREAM_NO_RESULT",
                                 f"{from_name}→{to_name} 当天没有车次 {train}", query)
            prices: dict[str, int] = {}
            if not options_only:
                prices = _rail_prices(client, pick, date, referer)
            value = prices.get(seat)
            return rail_ok({
                "date": date, "from": from_name, "to": to_name,
                "train": pick["code"], "depart": pick["depart"], "arrive": pick["arrive"],
                "duration": pick["duration"],
                "board_station": pick["board_station"], "alight_station": pick["alight_station"],
                "seat": seat, "seat_label": RAIL_SEAT_LABELS[seat], "value": value,
                "prices": {RAIL_SEAT_LABELS[k]: v for k, v in prices.items()},
                "train_count": len(trains), "options": options,
                "presale_note": f"预售期内实测（{today.isoformat()} 查询）",
            }, query)
    except httpx.HTTPError as exc:
        return rail_fail("UPSTREAM_HTTP_ERROR", f"请求 12306 失败: {exc}", query)


def _rail_prices(client: httpx.Client, pick: dict, date: str, referer: str) -> dict[str, int]:
    """该车次该乘车区间的席别价：键是席别代码，值是整数元；接口没给的席别不出现。"""
    resp = client.get(f"{RAIL_BASE}/otn/leftTicket/queryTicketPrice",
                      params={"train_no": pick["train_no"],
                              "from_station_no": pick["from_station_no"],
                              "to_station_no": pick["to_station_no"],
                              "seat_types": pick["seat_types"],
                              "train_date": date},
                      headers={"Referer": referer})
    if "json" not in resp.headers.get("content-type", ""):
        return {}
    data = resp.json().get("data") or {}
    return {k: v for k, v in ((k, _rail_price_value(data.get(k)))
                              for k in RAIL_SEAT_LABELS) if v is not None}


@travel_tool
def get_amap_input_tips(
    keywords: str,
    city: str | None = None,
    type: str | None = None,
    location: str | None = None, # 格式 lon,lat
    datatype: str = "all", # 返回数据类型，all / poi / bus / admin
    api_key: str | None = None,
) -> dict[str, Any]:
    """
    高德地图输入提示 (Auto-complete/Input Tips)。
    
    用于根据用户输入的关键词，提供地点、商圈、公交线路等的补全建议。
    
    Args:
        keywords: 用户输入的关键词，例如 "天安门"。
        city: 城市编码 (adcode) 或中文城市名，用于限制搜索范围。
        type: 限制返回结果的类型，例如 "汽车站" 或 "美食"。
        location: 用于周边推荐的中心点，格式 `lon,lat`。如果设置了 keywords，该参数作为中心点影响排序。
        datatype: 返回数据的种类，可选：
                  - all: 返回所有类型 (默认)
                  - poi: 返回兴趣点
                  - bus: 返回公交线路/站点
                  - admin: 返回行政区划
        api_key: 可选，未传时使用环境变量 AMAP_API_KEY。
        
    Returns:
        高德输入提示接口返回的 JSON。
    """
    key = get_api_key(api_key)
    if not key:
        return fail("MISSING_API_KEY", "缺少高德 API Key，请设置 AMAP_API_KEY 或传入 api_key。")
    
    if datatype not in {"all", "poi", "bus", "admin"}:
        return fail("INVALID_ARGUMENT", "datatype 只能是 all, poi, bus 或 admin。")
    
    url = "https://restapi.amap.com/v3/assistant/inputtips"
    params = {
        "key": key,
        "keywords": keywords,
        "output": "JSON"
    }
    
    # 添加可选参数
    if city:
        params["city"] = city
    if type:
        params["type"] = type
    if location:
        params["location"] = location
    params["datatype"] = datatype

    try:
        with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
            resp = client.get(url, params=params)
            resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPError as exc:
        return fail("UPSTREAM_HTTP_ERROR", f"请求高德输入提示接口失败: {exc}")

    # 注意：InputTips 的状态码逻辑与路径规划略有不同
    # status 为 1 表示请求成功，info 字段可能包含更详细的业务信息
    if data.get("status") != "1":
        return fail(
            "UPSTREAM_BUSINESS_ERROR", 
            data.get("info", "高德接口返回失败"), 
            raw=data
        )

    return ok(
        data=data,
        query={
            "keywords": keywords,
            "city": city,
            "type": type,
            "location": location,
            "datatype": datatype
        }
    )

@travel_tool
def get_amap_weather(
	city: str,
	extensions: str = "base",
	api_key: str | None = None,
) -> dict[str, Any]:
	"""查询高德天气。
    - 当需要获取当前实时天气状况时，使用 extensions="base"
    - 当需要获取未来天气预报时，使用 extensions="all"
    - 如果不确定需要哪种数据，默认使用"base"获取实时天气

	Args:
		city: 城市 adcode 或 citycode，例如 110000。
		extensions: base(实况) 或 all(预报)。
		api_key: 可选，未传时使用环境变量 AMAP_API_KEY。

	Returns:
		高德天气接口返回的 JSON。
	"""
	key = get_api_key(api_key)
	if not key:
		return fail("MISSING_API_KEY", "缺少高德 API Key，请设置 AMAP_API_KEY 或传入 api_key。")

	if extensions not in {"base", "all"}:
		return fail("INVALID_ARGUMENT", "extensions 只能是 base 或 all。")

	url = "https://restapi.amap.com/v3/weather/weatherInfo"
	params = {
		"city": city,
		"key": key,
		"extensions": extensions,
		"output": "JSON",
	}

	try:
		with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
			resp = client.get(url, params=params)
			resp.raise_for_status()
			data = resp.json()
	except httpx.HTTPError as exc:
		return fail("UPSTREAM_HTTP_ERROR", f"请求高德天气接口失败: {exc}")

	if data.get("status") != "1":
		return fail("UPSTREAM_BUSINESS_ERROR", data.get("info", "高德接口返回失败"), raw=data)

	return ok(data=data, query={"city": city, "extensions": extensions})


@travel_tool
def get_amap_direction(
    origin: str,
    destination: str,
    mode: str = "driving",
    # --- 驾车 (driving) 专用参数 ---
    strategy: int | None = None,
    waypoints: str | None = None, # 途经点
    avoidpolygons: str | None = None, # 避让区域
    plate: str | None = None, # 车牌号
    cartype: int = 0, # 车辆类型 (0-7座, 1-8-19座, 2-20-40座)
    # --- 公交 (transit) 专用参数 ---
    city1: str | None = None,
    city2: str | None = None,
    nightflag: int | None = None,
    # --- 骑行 (bicycling) 专用参数 ---
    alternative_route: int | None = None,
    # --- 通用参数 ---
    show_fields: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    """
    查询高德路径规划 (新版 v5 API)，统一支持多种出行方式。
    
    Args:
        origin: 起点经纬度，格式 `lon,lat`。
        destination: 终点经纬度，格式 `lon,lat`。
        mode: 出行方式。支持：
              - driving: 驾车
              - walking: 步行
              - bicycling: 骑行 (新增)
              - transit: 公交
              - electrobike: 电动车
        strategy: 驾车策略 (0-速度优先, 32-费用优先等)。
        waypoints: 驾车途经点，格式 "lon,lat;lon,lat"。
        alternative_route: 骑行备选路线数量 (1-3)。
        city1/city2: 公交起终点城市编码。
        show_fields: 返回的详细字段，默认 "cost,polyline,navi,tmc"；
              不显式传参即可拿到耗时（v5 只有带 cost 才返回 paths[].time）。
    """
    key = get_api_key(api_key)
    if not key:
        return fail("MISSING_API_KEY", "缺少高德 API Key，请设置 AMAP_API_KEY")

    # --- 1. 模式映射与 URL 定义 (V5 版本) ---
    mode_map = {
        "driving": "https://restapi.amap.com/v5/direction/driving",
        "walking": "https://restapi.amap.com/v5/direction/walking",
        "bicycling": "https://restapi.amap.com/v5/direction/bicycling",
        "transit": "https://restapi.amap.com/v5/direction/transit/integrated",
        "electrobike": "https://restapi.amap.com/v5/direction/electrobike",
    }
    
    if mode not in mode_map:
        return fail("INVALID_ARGUMENT", f"不支持的 mode。请选择: {list(mode_map.keys())}")

    url = mode_map[mode]
    params = {
        "key": key,
        "origin": origin,
        "destination": destination,
        "output": "JSON"
    }

    # --- 2. 根据不同模式动态处理参数 ---
    try:
        if mode == "driving":
            params["show_fields"] = show_fields or DEFAULT_SHOW_FIELDS
            if strategy is not None: params["strategy"] = strategy
            if waypoints: params["waypoints"] = waypoints
            if avoidpolygons: params["avoidpolygons"] = avoidpolygons
            if plate: params["plate"] = plate
            if cartype in [0, 1, 2]: params["cartype"] = cartype

        elif mode == "walking":
            params["show_fields"] = show_fields or DEFAULT_SHOW_FIELDS

        elif mode == "bicycling":
            # 骑行参数
            params["show_fields"] = show_fields or DEFAULT_SHOW_FIELDS
            if alternative_route is not None:
                if 1 <= alternative_route <= 3:
                    params["alternative_route"] = alternative_route
                else:
                    return fail("INVALID_ARGUMENT", "骑行 alternative_route 必须在 1-3 之间")

        elif mode == "transit":
            # 公交强制校验
            if not city1 or not city2:
                return fail("INVALID_ARGUMENT", "公交模式必须提供 city1 和 city2")
            params["city1"] = city1
            params["city2"] = city2
            if nightflag in [0, 1]: params["nightflag"] = nightflag
            params["show_fields"] = show_fields or DEFAULT_SHOW_FIELDS

        elif mode == "electrobike":
            params["show_fields"] = show_fields or DEFAULT_SHOW_FIELDS

    except Exception as e:
        return fail("INVALID_ARGUMENT", f"参数处理异常: {str(e)}")

    # --- 3. 发送请求 ---
    try:
        with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
            resp = client.get(url, params=params)
            resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPError as exc:
        return fail("UPSTREAM_HTTP_ERROR", f"请求失败 ({mode}): {exc}")

    # --- 4. 结果处理 ---
    if data.get("status") != "1":
        return fail("UPSTREAM_BUSINESS_ERROR", data.get("info", "接口返回失败"), raw=data)

    return ok(
        data=data,
        query={
            "mode": mode,
            "origin": origin,
            "destination": destination,
            "strategy": strategy if mode == "driving" else None,
            "alternative_route": alternative_route if mode == "bicycling" else None,
        },
    )

@travel_tool
def get_amap_poi_search(
    keywords: str | None = None,
    types: str | None = None,
    city: str | None = None,
    location: str | None = None,  # 格式 lon,lat
    radius: int | None = None,    # 单位：米
    offset: int = 20,             # 每页结果数量，默认20，最大50
    page: int = 1,                # 页码
    show_fields: str | None = None,  # v5 附加字段，如 "business"（营业时间/评分/电话）
    api_key: str | None = None,
) -> dict[str, Any]:
    """
    高德地图POI搜索工具，支持关键字搜索和周边搜索。
    
    根据参数自动选择搜索模式：
    - 如果提供 location 参数，则进行周边搜索（在指定点周围搜索POI）
    - 否则进行关键字搜索（根据关键字和城市搜索POI）
    
    Args:
        keywords: 搜索关键字，例如 "咖啡厅"、"医院"。周边搜索时可选，关键字搜索时必填。
        types: POI类型，例如 "010000"（美食）、"020000"（酒店）。多个类型用|分隔。
        city: 城市编码 (adcode) 或中文城市名，例如 "110000" 或 "北京"。关键字搜索时建议提供。
        location: 中心点坐标，格式 `lon,lat`，例如 "116.481499,39.990475"。提供时进行周边搜索。
        radius: 搜索半径，单位米，范围0-50000。周边搜索时有效，默认3000米。
        offset: 每页返回结果数量，1-50，默认20。
        page: 页码，从1开始。
        show_fields: v5 附加字段，逗号分隔，例如 "business" 返回营业时间、评分、电话。
            不传时高德只给基础字段，POI 里将没有 opentime/biz_ext，票价与开放时间一律拿不到。
        api_key: 可选，未传时使用环境变量 AMAP_API_KEY。
        
    Returns:
        高德POI搜索接口返回的JSON数据，包含搜索结果列表。
    """
    key = get_api_key(api_key)
    if not key:
        return fail("MISSING_API_KEY", "缺少高德 API Key，请设置 AMAP_API_KEY 或传入 api_key。")
    
    # 参数校验
    if offset < 1 or offset > 50:
        return fail("INVALID_ARGUMENT", "offset 必须在 1-50 之间")
    if page < 1:
        return fail("INVALID_ARGUMENT", "page 必须大于等于 1")
    
    if location:
        # 周边搜索模式
        if not radius:
            radius = 3000  # 默认3000米
        if radius < 0 or radius > 50000:
            return fail("INVALID_ARGUMENT", "radius 必须在 0-50000 米之间")
        
        url = "https://restapi.amap.com/v5/place/around"
        params = {
            "key": key,
            "location": location,
            "radius": radius,
            "offset": offset,
            "page": page,
            "output": "JSON"
        }
        
        # 周边搜索的关键字是可选的
        if keywords:
            params["keywords"] = keywords
        if types:
            params["types"] = types
        if city:
            params["city"] = city
        if show_fields:
            params["show_fields"] = show_fields
            
        mode = "around"
        
    else:
        # 关键字搜索模式
        if not keywords:
            return fail("INVALID_ARGUMENT", "关键字搜索时 keywords 参数不能为空")
        
        url = "https://restapi.amap.com/v5/place/text"
        params = {
            "key": key,
            "keywords": keywords,
            "offset": offset,
            "page": page,
            "output": "JSON"
        }
        
        if types:
            params["types"] = types
        if city:
            params["city"] = city
        if show_fields:
            params["show_fields"] = show_fields
            
        mode = "text"
    
    # 发送请求
    try:
        with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
            resp = client.get(url, params=params)
            resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPError as exc:
        return fail("UPSTREAM_HTTP_ERROR", f"请求高德POI搜索接口失败: {exc}")
    
    # 处理响应
    if data.get("status") != "1":
        return fail(
            "UPSTREAM_BUSINESS_ERROR", 
            data.get("info", "高德接口返回失败"), 
            raw=data
        )
    
    return ok(
        data=data,
        query={
            "mode": mode,
            "keywords": keywords,
            "types": types,
            "city": city,
            "location": location,
            "radius": radius,
            "offset": offset,
            "page": page,
            "show_fields": show_fields,
        }
    )

def main() -> None:
	mcp.run()


if __name__ == "__main__":
	main()