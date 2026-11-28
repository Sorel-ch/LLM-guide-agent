"""运行时环境：仓库根路径、.env 加载、MCP 工具导入。

导入本模块即完成 .env 加载（只 setdefault，不覆盖已有环境变量）。
CLI、webapp、测试都从这里拿同一份 travel_mcp/wiki_mcp 实例。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "mcp"))


def _load_env() -> None:
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env()

import travel_mcp  # noqa: E402,F401
import wiki_mcp  # noqa: E402,F401


def unwrap(res):
    """工具层返回 CallToolResult（单份紧凑正文），这里取回 dict。"""
    text = res.content[0].text if hasattr(res, "content") else res
    import json
    return json.loads(text) if isinstance(text, str) else text
