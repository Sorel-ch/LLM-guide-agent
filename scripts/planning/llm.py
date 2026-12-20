"""LLM 调用与需求澄清（阶段 A）。

关思考由 llm() 统一控制：第三方 OpenAI-compatible 客户端不保证透传
thinking/reasoning_effort 字段，不能指望调用方各自带。
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta

import httpx

from .assemble import extract_json

EXTRACTION_SCHEMA = """{"origin":"","origin_city":"","destination_city":"","intercity":true,
"day_trip":true,"days":3,"budget_yuan":300,"party_size":1,"themes":["美食"],"must_visit":["校区参观"],
"need_intercity_ticket":true,"date":"YYYY-MM-DD"}"""

# 下游是按键名直接取值的（plan_wave1 要 needs["destination_city"]），
# 模型整块漏给某个字段时靠这份默认值兜住。
NEEDS_DEFAULTS = {"origin": "", "origin_city": "", "destination_city": "", "intercity": False,
                  "day_trip": True, "days": 1, "budget_yuan": 0, "party_size": 1, "themes": [], "must_visit": [],
                  "need_intercity_ticket": False, "date": ""}

SYSTEM_EXTRACT = (
    "你只做需求抽取，不要规划、不要解释。读用户题目，只输出一个 JSON 对象，字段与含义：\n"
    + EXTRACTION_SCHEMA
    + "\n规则：origin 是出发地原名，origin_city 是它所在的城市；destination_city 只写城市名；"
      "days 是题目要求的总天数（含首尾日），一日游填 1，题目没说清填 1；"
      "budget_yuan 没有就填 0；party_size 是同行人数（含自己），题目没提就填 1；"
      "need_intercity_ticket 只要 intercity 为 true 就置 true"
      "（不要等题目明说票价）。"
      "themes 必须保留用户点名的具体饮食原词，例如火锅不能只概括成美食。"
      "不要输出 JSON 以外的任何字符。"
)


def llm(messages, *, max_tokens: int, temperature: float = 0.0, thinking: str = "off"):
    base = (os.getenv("LLM_BASE_URL") or "").rstrip("/")
    key = os.getenv("LLM_API_KEY")
    model = os.getenv("LLM_MODEL")
    if not (base and key and model):
        raise SystemExit(
            "缺少 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL。请在仓库根 .env 补这三行"
            "（OpenAI Compatible 模型配置，变量名见 .env.example）。"
        )
    body = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    # DeepSeek 系思考模型：thinking.type=disabled 才会真的不产 reasoning_content；
    # 部分网关认 reasoning_effort，两个都带上，不认的会忽略。
    if thinking == "off":
        body["thinking"] = {"type": "disabled"}
        body["reasoning_effort"] = "minimal"
    elif thinking == "low":
        body["thinking"] = {"type": "enabled"}
        body["reasoning_effort"] = "low"

    t0 = time.perf_counter()
    resp = httpx.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json=body,
        timeout=float(os.getenv("LLM_HTTP_TIMEOUT", "90")),
    )
    resp.raise_for_status()
    data = resp.json()
    choice = data["choices"][0]["message"]
    usage = data.get("usage") or {}
    reasoning = choice.get("reasoning_content") or ""
    return {
        "text": choice.get("content") or "",
        "reasoning_chars": len(reasoning),
        "in_tokens": usage.get("prompt_tokens", 0),
        "out_tokens": usage.get("completion_tokens", 0),
        "seconds": time.perf_counter() - t0,
    }


def extract_needs(question: str, date: str | None, thinking: str) -> dict:
    res = llm(
        [
            {"role": "system", "content": SYSTEM_EXTRACT},
            {"role": "user", "content": f"日期提示：{date or '未给出，按明天'}\n题目：{question}"},
        ],
        max_tokens=320,
        thinking=thinking,
    )
    m = re.search(r"\{.*\}", res["text"], re.S)
    if not m:
        raise SystemExit(f"需求抽取没拿到 JSON：{res['text'][:200]}")
    needs = json.loads(m.group(0))
    needs["_llm"] = res
    return needs


# --------------------------------------------------------------------------
# 阶段 A2：多轮澄清 —— 信息不足时不开始规划，先追问
# --------------------------------------------------------------------------

# 顺序就是追问优先级：没有目的地整趟都无从谈起，起点与预算往后排。
CLARIFY_SLOTS = ("目的地", "起点", "时间", "预算", "偏好")

# 模型没问到某一项时的兜底问句。都给了"没说清就回 X"的出口，
# 因为规则是"缺项才追问，明确说不限算通过"。
CLARIFY_ASK = {
    "起点": "你从哪儿出发？只想在本地玩就回\"本地\"。",
    "目的地": "想去哪个城市或景区？",
    "时间": "哪天出发、玩几天？让我定就回\"你看着安排\"。",
    "预算": "总预算大概多少元？没有上限就回\"不限\"。",
    "偏好": "有什么必去的地方或偏好？（美食、博物馆、亲子、避开人流…）没有就回\"都行\"。",
}

SYSTEM_CLARIFY = (
    "你在帮人规划行程。信息不全时**不许开始规划**，先追问。读【对话】，只输出一个 JSON 对象：\n"
    '{"needs":{...见下...},"filled":{"起点":"stated|waived|unknown","目的地":"...","时间":"...",'
    '"预算":"...","偏好":"..."},'
    '"questions":[{"slot":"预算","text":"一句中文追问","options":["300","800","不限"]}]}\n'
    "needs 的字段与含义：\n" + EXTRACTION_SCHEMA + "\n"
    "规则：\n"
    "1. filled 五项都要给状态：题目或回答里明确说过 = stated；"
    "用户明确表态\"不限 / 都行 / 你看着安排 / 就在本地\" = waived；压根没说 = unknown；\n"
    "1b. 时间这一项：说了哪天出发、或说了玩几天，都算 stated（没给具体日期时系统按明天推算，"
    "不要为了追问日期而反复问）；只有既没说日期也没说时长才算 unknown；\n"
    "2. 目的地只能是 stated 或 unknown，**不许 waived**（不知道去哪就没法规划）；\n"
    "3. 只为 unknown 的槽提问，顺序 目的地→起点→时间→预算→偏好，一次最多 3 条；"
    "已经答过的槽不要再问；\n"
    "4. 五项全是 stated/waived 时 questions 给空数组 []；\n"
    "5. needs 里没说的字段照默认填（预算不限填 0、日期没给按日期提示、人数没提 party_size 填 1），"
    "但缺口以 filled 为准，别用默认值冒充 stated；【日期提示】给了具体日期时，"
    "时间就算 stated（那是用户在表单/参数里选过的）；\n"
    "6. options 给 2~4 个可直接点短答案，不确定就别给；"
    "目的地的选项里不要放\"就在本地/你推荐\"这种没有具体地名的答案；\n"
    "7. 不要输出 JSON 以外的任何字符。"
)


def clarify(turns: list[str], date: str | None, thinking: str) -> dict:
    """把整段对话喂给模型，拿回合并后的 needs 与五项状态。

    这**取代**了 extract_needs（同一次 LLM 调用，只是多输出一个状态块），
    所以题目本来就写全时不会多花时间。missing 由代码算，不信模型自己说"齐了"：
    模型漏问的槽用 CLARIFY_ASK 兜底，多问的槽（已明确的）直接丢掉。
    """
    dialogue = "\n".join(f"用户：{t}" for t in turns if str(t).strip())
    res = llm(
        [{"role": "system", "content": SYSTEM_CLARIFY},
         {"role": "user", "content": f"日期提示：{date or '未给出，按明天'}\n【对话】\n{dialogue}"}],
        max_tokens=560,
        thinking=thinking,
    )
    got = extract_json(res["text"]) or {}
    if os.getenv("TRAVEL_DEBUG_CLARIFY"):
        from pathlib import Path
        Path(".cache").mkdir(exist_ok=True)
        Path(".cache/clarify_raw.txt").write_text(res.get("text") or "", encoding="utf-8")
    needs = got.get("needs") if isinstance(got.get("needs"), dict) else {}
    filled = got.get("filled") if isinstance(got.get("filled"), dict) else {}
    missing = [s for s in CLARIFY_SLOTS if str(filled.get(s) or "unknown").lower() not in ("stated", "waived")]
    # 目的地不接受"不限/你推荐"：没有地名，路线与 POI 都无从查起，只能继续问。
    if "目的地" not in missing and str(filled.get("目的地") or "").lower() == "waived":
        missing.insert(0, "目的地")

    questions = [q for q in (got.get("questions") or [])
                 if isinstance(q, dict) and q.get("slot") in missing]
    asked = {q["slot"] for q in questions}
    questions += [{"slot": s, "text": CLARIFY_ASK[s], "options": []}
                  for s in missing if s not in asked]
    order = {s: i for i, s in enumerate(CLARIFY_SLOTS)}
    questions.sort(key=lambda q: order.get(q["slot"], len(order)))   # 别按模型给的顺序问
    res["missing"] = missing
    res["questions"] = questions[:3]
    res["ready"] = not missing
    res["needs"] = needs
    res["filled"] = {s: str(filled.get(s) or "unknown") for s in CLARIFY_SLOTS}
    return res


def resolve_start_date(question_date: str | None, needs: dict) -> str:
    """天气与"班次待核实"只对当天有效，所以 start_date 必须由请求给出或按明天推算，
    绝不从缓存或 needs 里的怪值沿用。"""
    for cand in (question_date, needs.get("date")):
        if cand and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(cand)):
            try:
                datetime.strptime(str(cand), "%Y-%m-%d")
                return str(cand)
            except ValueError:
                continue
    return (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
