"""千帆 AI 搜索适配层的零网络回归：请求体、限长、响应归一化与错误分档。

真实接口按 72 个"单位"限查询长度（中文/全角算 2、ASCII 算 1），超长直接拒绝；
references[] 要归一成 data.webpages[]，下游（evidence/context）只认这一种形状。
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mcp"))

import travel_mcp


class FakeResponse:
    def __init__(self, status_code, body, text=None):
        self.status_code = status_code
        self._body = body
        self.text = text if text is not None else str(body)

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeClient:
    """替身 httpx.AsyncClient：记录请求体，返回预置响应。"""

    last = {}

    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, headers=None):
        FakeClient.last = {"url": url, "json": json, "headers": headers}
        return self.response


# 注册时被 travel_tool 包了一层（返回 CallToolResult、带去重缓存），测试直接调原函数。
qianfan_web_search = travel_mcp.qianfan_web_search.__wrapped__


def run_search(monkeypatch_response, **kwargs):
    original_client = travel_mcp.httpx.AsyncClient
    original_key = travel_mcp.QIANFAN_API_KEY
    travel_mcp.QIANFAN_API_KEY = "test-key"
    travel_mcp.httpx.AsyncClient = lambda **kw: FakeClient(monkeypatch_response)
    try:
        return asyncio.run(qianfan_web_search(**kwargs))
    finally:
        travel_mcp.httpx.AsyncClient = original_client
        travel_mcp.QIANFAN_API_KEY = original_key


def test_request_shape():
    resp = FakeResponse(200, {"code": 0, "request_id": "r1", "references": [
        {"id": 1, "title": "豫园门票", "url": "https://example.invalid/a",
         "snippet": "豫园门票 40 元", "content": "长正文" * 500, "date": "2026-12-01",
         "website": "example.invalid"}]})
    out = run_search(resp, q="上海 豫园 门票", size=3, recency="month")
    assert out["ok"] and out["error_code"] is None
    body = FakeClient.last["json"]
    assert FakeClient.last["url"] == travel_mcp.QIANFAN_SEARCH_URL
    assert body["messages"] == [{"role": "user", "content": "上海 豫园 门票"}]
    assert body["search_source"] == "baidu_search_v2"
    assert body["resource_type_filter"] == [{"type": "web", "top_k": 3}]
    assert body["search_recency_filter"] == "month"
    assert FakeClient.last["headers"]["Authorization"] == "Bearer test-key"
    page = out["data"]["webpages"][0]
    assert page["title"] == "豫园门票" and page["snippet"] == "豫园门票 40 元"
    # 默认不把整页正文塞进上下文，但要留下原长，便于需要时再取。
    assert page["content"] == "" and page["content_chars"] == len("长正文" * 500)
    full = run_search(resp, q="豫园 门票", include_content=True)
    assert len(full["data"]["webpages"][0]["content"]) <= travel_mcp.QIANFAN_CONTENT_CHARS + 1


def test_query_length_limit():
    # 中文按 2 单位算：24 个汉字 = 48 单位，超过 72 要截断且不超限。
    long_q = "上海豫园门票价格官方查询" * 5
    assert travel_mcp.query_units(long_q) > 72
    fitted = travel_mcp.fit_query(long_q)
    assert travel_mcp.query_units(fitted) <= 72 and fitted
    assert travel_mcp.fit_query("上海 豫园 门票") == "上海 豫园 门票"
    # 数字参数与枚举照旧校验。
    bad = run_search(FakeResponse(200, {}), q="x", size=0)
    assert bad["error_code"] == "INVALID_ARGUMENT"
    bad = run_search(FakeResponse(200, {}), q="x", recency="decade")
    assert bad["error_code"] == "INVALID_ARGUMENT"


def test_response_states():
    # 200 里带业务错误码且没有 references：按失败处理。
    err = run_search(FakeResponse(200, {"code": 10001, "message": "配额不足"}), q="上海 豫园 门票")
    assert not err["ok"] and err["error_code"] == "UPSTREAM_BUSINESS_ERROR"
    # 200 里有 references 时，即便 code 字段出现也按成功（文档称 code 只在出错时出现）。
    ok_body = FakeResponse(200, {"code": 0, "references": [{"title": "t", "url": "u", "snippet": "s"}]})
    assert run_search(ok_body, q="上海 豫园 门票")["ok"]
    # 空结果不是故障：ok=True + UPSTREAM_NO_RESULT，让调用方区分"没查到"与"接口挂了"。
    empty = run_search(FakeResponse(200, {"code": 0, "references": []}), q="上海 豫园 门票")
    assert empty["ok"] and empty["error_code"] == "UPSTREAM_NO_RESULT"
    # HTTP 非 200。
    http = run_search(FakeResponse(429, {}, text="too many requests"), q="上海 豫园 门票")
    assert not http["ok"] and http["error_code"] == "UPSTREAM_HTTP_ERROR"
    # 非 JSON。
    bad_json = run_search(FakeResponse(200, ValueError("not json")), q="上海 豫园 门票")
    assert not bad_json["ok"] and bad_json["error_code"] == "UPSTREAM_BAD_JSON"


def test_missing_key():
    original_key = travel_mcp.QIANFAN_API_KEY
    travel_mcp.QIANFAN_API_KEY = None
    try:
        out = asyncio.run(qianfan_web_search(q="上海 豫园"))
    finally:
        travel_mcp.QIANFAN_API_KEY = original_key
    assert out["error_code"] == "MISSING_QIANFAN_API_KEY"


if __name__ == "__main__":
    test_request_shape()
    test_query_length_limit()
    test_response_states()
    test_missing_key()
    print("4 组千帆搜索适配测试通过")
