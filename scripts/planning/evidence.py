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
    return len(stem) >= 5 and stem in text and ("店" not in name or "店" in text)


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
            if kind == "attraction" and re.search(r"免费|免票|不收门票", text):
                return {"value": 0, "scope": "person", "text": text[:200]}
            for match in PRICE_RE.finditer(text):
                if kind == "hotel" and not re.search(r"每晚|/晚|元/晚|房价", text):
                    continue
                if kind == "attraction" and not re.search(r"门票|票价|免费|免票", text):
                    continue
                vague = bool(VAGUE_RE.search(text))
                body = text[:200]
                return {"value": int(float(match.group("value"))),
                        "scope": "night" if kind == "hotel" else "person",
                        "text": ("参考价：" + body) if vague else body}
    return None
