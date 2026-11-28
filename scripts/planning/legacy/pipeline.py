"""legacy 全文管线的 C→D→E→F 编排，仅作行为对照。

默认 run_plan 走 curated；这里由 planning.run_plan 在 pipeline="legacy" 时调用。
"""

from __future__ import annotations

import json
import time

from ..assemble import build_plan_json, cap_day_sights, extract_json, normalize_groups
from ..context import build_context
from ..external import collect_pois
from ..legs import LEG_TOPUP_CAP, adjacent_leg_calls, leg_index
from ..llm import llm
from ..tools import run_calls
from .draft import SYSTEM_PLAN, SYSTEM_PLAN_JSON
from .gap import gap_round


def run_legacy(question: str, *, needs: dict, wiki_text: str, ext: dict, pages: list,
               start_date: str, thinking: str, max_external: int, max_extra: int,
               facts: list[str], json_mode: bool, quiet: bool, llm_calls: int,
               t_start: float, mark) -> dict:
    context = build_context(needs, wiki_text, ext, facts)
    system = SYSTEM_PLAN_JSON if json_mode else SYSTEM_PLAN
    llm2 = llm([{"role": "system", "content": system},
                {"role": "user", "content": context + f"\n\n【题目】{question}"}],
               max_tokens=2400, thinking=thinking)
    llm_calls += 1
    mark(f"C 初稿        LLM {llm2['seconds']:.1f}s  in={llm2['in_tokens']} "
         f"out={llm2['out_tokens']} reasoning={llm2['reasoning_chars']}字")
    draft, final = llm2["text"], llm2["text"]
    gap_info: dict | None = None

    if max_extra != 0:
        # 补查轮也要在软上限内：剩多少额度就最多补多少条，额度见底就不补。
        gap_limit = max_extra
        if max_external and max_external > 0:
            left = max_external - ext["external_count"]
            if left <= 0:
                mark("D 补查清单     外部调用已达软上限 "
                     f"{max_external} 次，跳过补查轮（省 1 次 LLM）")
                gap_limit = 0
            else:
                gap_limit = left if max_extra < 0 else min(max_extra, left)
        if gap_limit:
            gap_info = gap_round(context, question, ext["pois"], needs["destination_city"],
                                 ext.get("adcode"), gap_limit, thinking, quiet=quiet, draft=draft)
            g = gap_info["llm"]
            llm_calls += 1
            mark(f"D 补查清单     LLM {g['seconds']:.1f}s 发 {len(gap_info['calls'])} 次调用"
                 f"（清单 {len(gap_info['asks'])} 条 + 代码必查 {gap_info['forced']} 条，上限 {gap_limit}） "
                 f"reasoning={g['reasoning_chars']}字")
            if gap_info["calls"]:
                collect_pois(gap_info["results"], ext["pois"], needs["destination_city"])
                ext["results"] = ext["results"] + gap_info["results"]
                ext["external_count"] += len(gap_info["results"])
                context = build_context(needs, wiki_text, ext, facts)
                llm3 = llm([{"role": "system", "content": system},
                            {"role": "user", "content": context + f"\n\n【题目】{question}"
                             + f"\n\n【初稿，按补查到的数据改写它，别重写结构】\n{draft}"}],
                           max_tokens=2400, thinking=thinking)
                llm_calls += 1
                mark(f"E 终稿        LLM {llm3['seconds']:.1f}s  in={llm3['in_tokens']} "
                     f"out={llm3['out_tokens']} reasoning={llm3['reasoning_chars']}字")
                final = llm3["text"]
            else:
                mark("E 终稿        补查清单为空或无可执行项，直接采用初稿")

    total = time.perf_counter() - t_start
    out = {"needs": needs, "start_date": start_date, "wiki_pages": pages, "wiki_text": wiki_text,
           "ext": ext, "context": context, "draft": draft, "final": final,
           "gap": gap_info, "trace": [], "llm_calls": llm_calls,
           "external_calls": ext["external_count"], "seconds": total}
    if json_mode:
        # 先把每天的景点数压回上限，再补腿：cap 删掉景点时会连它当端点的交通段一起删，
        # 排在 F 之后的话就把已经测好的腿删掉了（上海实测折线 4 条 → 2 条），
        # 而新缝上的相邻对也再没机会补测。
        # build_plan_json 里还有幂等的一遍：模型把 N 天全塞进一天时，要等 chunk_days 分完才裁得准。
        pre = normalize_groups(extract_json(final))
        pre_trim: list[tuple[int, str]] = []
        if pre:
            pre, pre_trim = cap_day_sights(pre, ext["pois"])
            if pre_trim:
                final = json.dumps({"days": pre}, ensure_ascii=False)
                mark("   裁景点      " + "、".join(f"day{d} 删「{n}」" for d, n in pre_trim))
        # F 补腿：终稿的相邻关系此时才确定，主波那条按台账铺的链盖不住模型自己插进去的
        # 餐宿与次日首站。放在 build_plan_json 之前，折线才回查得到。
        topup = adjacent_leg_calls(normalize_groups(extract_json(final)) or [], ext["pois"],
                                   ext.get("adcode"), needs["destination_city"], leg_index(ext))
        if topup:
            results = run_calls(topup, quiet)
            ext["results"] = ext["results"] + results
            ext["external_count"] += len(topup)
            out["external_calls"] = ext["external_count"]
        mark(f"F 补腿         发 {len(topup)} 条 direction"
             f"（上限 {LEG_TOPUP_CAP}，跨城腿不补）")
        out["plan"] = build_plan_json(needs, question, final, ext, pages, start_date,
                                      llm_calls, total, thinking, quiet, pre_trim)
        if gap_info:
            # 补查轮真正发出去的清单要留在产物里：它发的是**初稿**上的名字，
            # 终稿换了条目就查错对象（实测有一条去查"宁波站 一晚 房价"），
            # 不留痕就没法回答"这家酒店是没查还是查不到"，只能重跑一遍。
            out["plan"]["sources"]["gap_asks"] = [
                {"tool": t, "args": json.dumps(a, ensure_ascii=False)[:160]}
                for t, a in gap_info["calls"]]
    return out
