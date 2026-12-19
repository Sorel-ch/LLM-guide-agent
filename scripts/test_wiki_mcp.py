"""wiki MCP 的只读契约回归：不联网、不写 wiki/。"""

import asyncio
import inspect
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from planning.runtime import unwrap, wiki_mcp

INDEX = Path(__file__).resolve().parent.parent / "wiki" / "index.md"


def compact(res) -> int:
    return len(json.dumps(res, ensure_ascii=False, separators=(",", ":")))


def test_read_index_has_no_scope():
    # scope 一去掉，入参表里就再没有 "seeds"/"all" 可选：文档写"慎用"拦不住，
    # 实测有外部 agent 照样调了 read_index("seeds")，拿回被截断的十几万字符。
    assert list(inspect.signature(wiki_mcp.read_index).parameters) == []
    tools = asyncio.run(wiki_mcp.mcp.list_tools())
    tool = next(t for t in tools if t.name == "read_index")
    schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", {})
    assert schema.get("properties") == {}, schema
    try:
        wiki_mcp.read_index(scope="seeds")
    except TypeError:
        pass
    else:
        raise AssertionError("read_index 不应再接受 scope")


def scan(text: str) -> tuple[dict[str, int], list[str]]:
    """独立扫一遍索引：每一节多少条目、种子节有哪些行。"""
    coverage: dict[str, int] = {}
    seeds: list[str] = []
    heading = None
    for line in text.splitlines():
        if line.startswith("## "):
            heading = line[3:].split("（")[0].strip()
            coverage[heading] = 0
        elif line.startswith("- [") and heading is not None:
            coverage[heading] += 1
            if heading == "种子页":
                seeds.append(line)
    return coverage, seeds


def test_read_index_live():
    text = INDEX.read_text(encoding="utf-8")
    expected, seed_lines = scan(text)
    res = unwrap(wiki_mcp.read_index())
    assert res["ok"] and res["query"] == {}
    data = res["data"]
    content = data["content"].splitlines()
    assert data["coverage"] == expected
    # 种子页一条都不能进清单：一次调用就是十几万字符。返回规模远小于整份索引。
    assert not set(seed_lines) & set(content)
    assert compact(res) < max(4000, len(text) // 20)
    assert data["entry_count"] == sum(1 for ln in content if ln.startswith("- ["))
    if expected.get("种子页"):
        assert f"{expected['种子页']} 个批量导入的种子页" in data["hint"]
        assert "search_pages" in data["hint"]


def test_read_index_sections():
    """导航区与种子区并存时：只回导航区的行，coverage 把每一节都数出来。"""
    saved = wiki_mcp.INDEX
    cases = [
        ("\n".join([
            "# Wiki 索引", "最后更新：某日", "",
            "## 城市", "- [杭州](cities/杭州.md) — 省会", "- [宁波](cities/宁波.md) — 港口城市", "",
            "## 待建页面（规划中）", "- [绍兴](cities/绍兴.md) — 待补门票", "",
            "## 种子页（Wikivoyage 批量导入）",
            "- [丁青](cities/丁青.md) — 种子", "- [七美](cities/七美.md) — 种子", "- [万宁](cities/万宁.md) — 种子", "",
            "## 其他", "- [杂项](others/x.md) — 不在导航区"]),
         ["## 城市", "- [杭州](cities/杭州.md) — 省会", "- [宁波](cities/宁波.md) — 港口城市",
          "## 待建页面（规划中）", "- [绍兴](cities/绍兴.md) — 待补门票"],
         {"城市": 2, "待建页面": 1, "种子页": 3, "其他": 1}),
        # 没有种子节：提示语回到通用的一句，不提种子页。
        ("# Wiki 索引\n\n## 城市\n- [杭州](cities/杭州.md) — 省会\n",
         ["## 城市", "- [杭州](cities/杭州.md) — 省会"], {"城市": 1}),
    ]
    try:
        for text, content, coverage in cases:
            with tempfile.TemporaryDirectory() as tmp:
                wiki_mcp.INDEX = Path(tmp) / "index.md"
                wiki_mcp.INDEX.write_text(text, encoding="utf-8")
                data = unwrap(wiki_mcp.read_index())["data"]
            assert data["content"].splitlines() == content, data["content"]
            assert data["entry_count"] == coverage.get("城市", 0) + coverage.get("待建页面", 0)
            assert data["coverage"] == coverage
            if coverage.get("种子页"):
                assert "3 个批量导入的种子页" in data["hint"] and "search_pages" in data["hint"]
                assert "丁青" not in data["content"]
            else:
                assert data["hint"] == "命中具体页面后用 read_page 取正文；找不到就用 search_pages"
    finally:
        wiki_mcp.INDEX = saved


if __name__ == "__main__":
    test_read_index_has_no_scope()
    test_read_index_live()
    test_read_index_sections()
    print("3 组 wiki MCP 测试通过")
