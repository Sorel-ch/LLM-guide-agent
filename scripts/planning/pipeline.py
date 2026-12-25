"""统一编排入口：阶段 A 澄清/抽取 → B1 wiki → B2 取数 → curated（默认）或 legacy（对照）。

CLI 与 webapp 共用这一份 run_plan，调用方不要再复制流程。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from .context import build_context
from .external import gather_external, plan_wave1
from .llm import NEEDS_DEFAULTS, clarify, extract_needs, resolve_start_date
from .runtime import REPO_ROOT
from .requirements import preserve_core_preferences
from .wikilib import wiki_bundle


def run_plan(question: str, *, date: str | None = None, needs: dict | None = None,
             thinking: str = "off", max_external: int = 0, max_extra: int = -1,
             facts: list[str] | None = None, json_mode: bool = False,
             skip_llm: bool = False, dry_run: bool = False, quiet: bool = False,
             turns: list[str] | None = None, clarify_first: bool = True,
             on_stage=None, pipeline: str | None = None) -> dict:
    """阶段 A→F 的编排。CLI 与 webapp 共用这一份，调用方不要再复制一遍流程。

    needs 传入即跳过阶段 A（省 1 次 LLM，用于分段计时与调试）。
    skip_llm=True 只跑到阶段 B，把注入 prompt 的上下文带回来，一次模型都不调。
    dry_run=True 到"取数清单"为止：跑阶段 A（1 次 LLM 抽需求）与本地 wiki，
    然后原样返回将要发出的高德/网页搜索请求列表，**一条外部请求都不发**（web 的离线预演）。
    curated 是默认且完整的规划路径：不需要 json_mode，直接返回 plan（final_plan dict）。
    json_mode 只影响 legacy 对照路径的阶段 C 用哪套 prompt。
    on_stage(一行进度文本) 给 web 的轮询用，每个阶段结束时回调一次。
    """
    pipeline = pipeline or os.getenv("TRAVEL_PIPELINE", "curated")
    if pipeline not in ("curated", "legacy"):
        raise ValueError(f"未知规划管线：{pipeline}")
    t_start = time.perf_counter()
    trace: list[str] = []
    llm_calls = 0
    facts = list(facts or [])

    def say(line: str) -> None:
        if not quiet:
            print(line, file=sys.stderr)

    def mark(line: str) -> None:
        trace.append(line)
        say("   " + line)
        if on_stage:
            try:
                on_stage({"sequence": len(trace), "stage": line.split(maxsplit=1)[0],
                          "state": "completed", "message": line})
            except TypeError:
                on_stage(line)
            except Exception as exc:   # 进度回调是附加信息，挂了不能把规划带崩
                say(f"   [on_stage 异常 {type(exc).__name__}: {exc}]")

    if needs is not None:
        # 调用方（web 的澄清会话）给的 needs 可能整块漏字段，先补齐再往下走。
        needs = {**NEEDS_DEFAULTS, **needs}
        mark("A 需求抽取   由调用方提供，省掉 1 次 LLM")
    elif clarify_first:
        # 澄清与抽取是同一次 LLM：题目写全了就直接往下走，不多花时间。
        clr = clarify([question, *(turns or [])], date, thinking)
        llm_calls += 1
        mark(f"A 澄清+抽取  LLM {clr['seconds']:.1f}s  in={clr['in_tokens']} "
             f"out={clr['out_tokens']} reasoning={clr['reasoning_chars']}字  "
             f"缺 {len(clr['missing'])} 项{'' if clr['ready'] else '：' + '、'.join(clr['missing'])}")
        if not clr["ready"]:
            return {"stage": "clarify", "question": question, "turns": list(turns or []),
                    "missing": clr["missing"], "questions": clr["questions"],
                    "filled": clr["filled"], "needs": {**NEEDS_DEFAULTS, **clr["needs"]},
                    "llm_calls": llm_calls,
                    "seconds": time.perf_counter() - t_start, "trace": trace}
        needs = {**NEEDS_DEFAULTS, **clr["needs"]}
    else:
        needs = extract_needs(question, date, thinking)
        llm1 = needs.pop("_llm")
        llm_calls += 1
        mark(f"A 需求抽取   LLM {llm1['seconds']:.1f}s  in={llm1['in_tokens']} "
             f"out={llm1['out_tokens']} reasoning={llm1['reasoning_chars']}字")
    start_date = resolve_start_date(date, needs)
    needs = preserve_core_preferences(needs, "\n".join([question, *(turns or [])]))
    needs["start_date"] = start_date
    say(f"   需求：{json.dumps(needs, ensure_ascii=False)}")

    wiki_text, pages = wiki_bundle(needs)
    mark(f"B1 知识库     本地读 {len(pages)} 页，0 次外部调用")

    if dry_run:
        # 到清单为止：天气与路段要等 POI 坐标回来才能拼，这里按口径写清"之后还会发什么"。
        calls = plan_wave1(needs, wiki_text, max_external)
        poi_n = sum(1 for t, _ in calls if t == "get_amap_poi_search")
        mark(f"B2 离线预演   将发 {len(calls)} 次外部调用（POI {poi_n} + 网页搜索 {len(calls) - poi_n}），"
             f"之后按坐标再发 1 次天气 + 多日题 1 次住宿周边搜 + 路段若干；本次一条都没发")
        return {"needs": needs, "start_date": start_date, "wiki_pages": pages,
                "wiki_text": wiki_text, "ext": None, "context": "", "draft": "",
                "final": "", "gap": None, "trace": trace, "llm_calls": llm_calls,
                "external_calls": 0, "planned_calls": [{"tool": t, "args": a} for t, a in calls],
                "seconds": time.perf_counter() - t_start}

    # curated 的核价（至多 3×天数 个景点 + 天数−1 家酒店）与餐宿就近补查（每天至多 2 次）
    # 排在 B2 之后、跟它共用 max_external：先从 B2 的主干路段预算里留出位置。
    reserve = 6 * max(1, int(needs.get("days") or 1)) - 1 if pipeline == "curated" else 0
    ext = gather_external(needs, wiki_text, max_external, quiet=quiet, facts=facts, reserve=reserve)
    mark(f"B2 外部取数   {ext['external_count']} 次（并行两波）+ 路段 {len(ext['legs'])} 条")
    context = build_context(needs, wiki_text, ext, facts)

    if skip_llm:
        return {"needs": needs, "start_date": start_date, "wiki_pages": pages,
                "wiki_text": wiki_text, "ext": ext, "context": context, "draft": "",
                "final": "", "gap": None, "trace": trace, "llm_calls": llm_calls,
                "external_calls": ext["external_count"],
                "seconds": time.perf_counter() - t_start}

    if pipeline == "curated":
        from .orchestrator import run_curated_plan
        plan = run_curated_plan(needs=needs, question=question, ext=ext, pages=pages,
                                start_date=start_date, thinking=thinking, quiet=quiet,
                                max_external=max_external, mark=mark)
        # A（澄清/抽取）+ C（策展）+ 景点介绍 + 酒店 LLM 兜底的真实合计；后两者无原文/无候选时不调用。
        total_llm = (llm_calls + 1
                     + plan["sources"].get("introductions", {}).get("llm_calls", 0)
                     + plan["sources"].get("hotel_price_llm", {}).get("llm_calls", 0))
        plan["sources"]["llm_calls"] = total_llm
        plan["sources"]["seconds"] = round(time.perf_counter() - t_start, 1)
        return {"needs": needs, "start_date": start_date, "wiki_pages": pages,
                "wiki_text": wiki_text, "ext": ext, "context": context, "draft": "",
                "final": json.dumps({"days": plan.get("days", [])}, ensure_ascii=False),
                "gap": None, "trace": trace, "llm_calls": total_llm,
                "external_calls": ext["external_count"],
                "seconds": time.perf_counter() - t_start, "plan": plan}

    from .legacy.pipeline import run_legacy
    out = run_legacy(question, needs=needs, wiki_text=wiki_text, ext=ext, pages=pages,
                     start_date=start_date, thinking=thinking, max_external=max_external,
                     max_extra=max_extra, facts=facts, json_mode=json_mode, quiet=quiet,
                     llm_calls=llm_calls, t_start=t_start, mark=mark)
    out["trace"] = trace
    return out


def save_plan(plan: dict, out_dir: str = ".cache/plans") -> Path:
    """每次成功的 final_plan 落一份 JSON，历史页读的就是这个目录。"""
    target = REPO_ROOT / out_dir
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"{plan['plan_id']}.json"
    path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def render_markdown(res: dict) -> str:
    """CLI 的 .cache/plan_run.md：与 JSON 模式共用同一份 run_plan 结果。"""
    gap_info = res["gap"]
    gap_block = []
    if gap_info:
        gap_block = ["", "## 补查轮要的数据",
                     "```json", json.dumps(gap_info["asks"], ensure_ascii=False, indent=2), "```"]
        if gap_info["notes"]:
            gap_block += ["", "丢弃说明：", *[f"- {n}" for n in gap_info["notes"]]]
    ext = res["ext"]
    return "\n".join([
        f"# 管线规划结果（{res['seconds']:.0f} s）",
        "",
        "## 耗时与用量",
        *[f"- {t}" for t in res["trace"]],
        f"- 合计 LLM 调用 {res['llm_calls']} 次，外部 API {ext['external_count']} 次，"
        f"总 {res['seconds']:.1f} s",
        "",
        "## 抽取到的需求",
        "```json",
        json.dumps(res["needs"], ensure_ascii=False, indent=2),
        "```",
        "",
        "## 方案",
        res["final"],
    ] + gap_block + ([
        "",
        "## 初稿（补查前）",
        res["draft"],
    ] if res["final"] != res["draft"] else []) + [
        "",
        "## 注入模型的上下文",
        "```",
        res["context"],
        "```",
        "",
        "## 知识库命中页",
        *[f"- {p}" for p in res["wiki_pages"]],
    ]) + "\n"
