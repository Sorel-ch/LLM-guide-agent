"""规划 CLI 入口。管线实现已全部拆进 scripts/planning/ 包：

- runtime / llm      环境与模型调用、需求澄清
- wikilib            阶段 B1 本地读 wiki
- external / tools   阶段 B2 取数与工具执行（并发 2、CUQPS 重试）
- geo                直线距离、同地点合并、k-means 分天、开放路径
- context            注入模型的上下文装配（legacy 与 --skip-llm 用）
- orchestrator       curated 受控策展（默认）：C 策展 → E 餐宿 → F 排程/核价/补腿
- legs / assemble    折线回查与 final_plan 适配
- legacy/            旧全文管线（C 初稿 → D 补查 → E 终稿），仅 --pipeline legacy 对照

用法:
    .venv/Scripts/python.exe scripts/plan_agent.py "题目原文" [--date 2026-10-08]
        # 默认 curated：2~4 次 LLM（澄清+策展+可选的酒店房价兜底+wiki 景点介绍），直接出 final_plan 并落盘
    .venv/Scripts/python.exe scripts/plan_agent.py "题目" --pipeline legacy --json
        # 旧全文管线对照：4~5 次 LLM，--json 时才出 final_plan
    .venv/Scripts/python.exe scripts/plan_agent.py "题目" --offline
        # 0 外部调用 0 LLM，只打印将发出的取数清单（不带 --needs 时用固定夹具）
    .venv/Scripts/python.exe scripts/plan_agent.py "题目" --skip-llm
        # 跑到阶段 B，把注入模型的上下文写 .cache/plan_run.md
    可选：--thinking off|low|on  --max-external 0（0=不限）
          --max-extra -1（仅 legacy：-1=补查不限，0=关补查轮，N=最多 N 次）
          --needs '<JSON>'  --fact '杭州东→绍兴北 二等座 24 元'（可重复）
          --answer '你的回答'（可重复，续答澄清）  --no-clarify  --no-prompt
          --out .cache/plan_run.md
"""

import argparse
import json
import sys

from planning.external import POI_SHOW_FIELDS, plan_wave1
from planning.legacy.draft import PLAN_CHAR_LIMIT
from planning.llm import NEEDS_DEFAULTS
from planning.pipeline import render_markdown, run_plan, save_plan
from planning.runtime import REPO_ROOT
from planning.wikilib import WIKI_MAX_PAGES, wiki_bundle

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="旅行规划 CLI（curated 默认 / legacy 对照）")
    ap.add_argument("question")
    ap.add_argument("--date")
    ap.add_argument("--pipeline", choices=["legacy", "curated"], default=None,
                    help="规划内核：curated（默认）为候选策展 + 确定性排程；legacy 为旧全文管线对照")
    ap.add_argument("--thinking", default="off", choices=["off", "low", "on"])
    ap.add_argument("--needs", help="跳过抽取，直接给需求 JSON（用于分段计时与调试）")
    ap.add_argument("--skip-llm", action="store_true", help="只做阶段 A/B，把注入 prompt 的上下文写出来")
    ap.add_argument("--max-external", type=int, default=0,
                    help="0（默认）= 不限外部调用；>0 才按该值截断 POI 检索")
    ap.add_argument("--max-extra", type=int, default=-1,
                    help="仅 legacy 补查轮：-1（默认）不限条数，0 关补查轮，N>0 最多 N 条")
    ap.add_argument("--offline", action="store_true", help="不联网、不调模型，只打印计划")
    ap.add_argument("--json", action="store_true",
                    help="legacy 对照用：阶段 C 走 JSON 模式出 final_plan；curated 不需要本参数")
    ap.add_argument("--fact", action="append", default=[],
                    help="补充事实（可重复），用于网页搜索不可用时把现查到的城际票价喂给阶段 C")
    ap.add_argument("--out", default=".cache/plan_run.md")
    ap.add_argument("--answer", action="append", default=[],
                    help="对上一轮追问的回答（可重复）。终端里直接跑会交互式追问，脚本里用这个续答")
    ap.add_argument("--no-clarify", action="store_true",
                    help="关掉追问闸门：信息不全也按默认值直接规划（旧行为）")
    ap.add_argument("--no-prompt", action="store_true",
                    help="缺信息时不交互式提问，打印问题清单后以退出码 3 结束")
    args = ap.parse_args()

    if args.offline:
        # 不调模型，所以题目里的城市/天数抽不出来：默认用这份夹具，
        # 要看某一题的取数面就配 --needs 一起用。
        needs = json.loads(args.needs) if args.needs else {
            "origin": "出发地", "destination_city": "绍兴", "intercity": True,
            "days": 1, "budget_yuan": 300, "must_visit": [], "themes": ["美食"],
            "need_intercity_ticket": True}
        wiki_text, pages = wiki_bundle(needs)
        calls = plan_wave1(needs, wiki_text, args.max_external)
        print(
            f"[offline] 需求夹具：{json.dumps(needs, ensure_ascii=False)}\n"
            f"[offline] 知识库命中 {len(pages)} 页（上限 {WIKI_MAX_PAGES}）：{pages}\n"
            f"[offline] 取数顺序：全部 POI 检索 + 网页搜索（千帆）"
            f"（跨城且 wiki 没写高铁票价时）同波并发 → 1 次天气 + 多日题 1 次住宿周边搜 + 路段若干"
            f"（网页摘要参与选枢纽）"
            + (f"；--max-external={args.max_external} 截断 POI" if args.max_external
               else "（--max-external 0=不限）") + "\n"
            f"[offline] POI 检索统一带 show_fields={POI_SHOW_FIELDS}"
            f"（前端卡片要照片与开放时间）\n"
            + (f"[offline] legacy 补查清单原样执行："
               + ("已关闭" if args.max_extra == 0
                  else "不限条数" if args.max_extra < 0 else f"最多 {args.max_extra} 条") + "\n"
               f"[offline] 方案上限 {PLAN_CHAR_LIMIT} 字；"
               f"模型调用 {'4 次' if args.max_extra != 0 else '2 次'}"
               f"（抽取 + 初稿 [+ 缺口 + 终稿]）"
               + ("，JSON 模式再加 0~1 次分块补轮" if args.json else "")
               if args.pipeline == "legacy" else
               "[offline] curated 默认路径：澄清/抽取 1 次 + 景点策展 1 次 + "
               "酒店房价兜底 0~1 次（规则未命中且有候选页才调）+ wiki 景点介绍 0~1 次（无原文则跳过），"
               "分天/餐宿/排程/核价规则/补腿由代码执行\n") +
            f"注入上下文字符 {len(wiki_text)}")
        print("[offline] 第一波清单（POI 与网页搜索同波并发；天气与路段要等 POI 坐标回来，不列在这里）：")
        for i, (t_name, t_args) in enumerate(calls, 1):
            print(f"    {i:2d}. {t_name} {json.dumps(t_args, ensure_ascii=False)}")
        return 0

    res = None
    turns: list[str] = list(args.answer)
    while True:
        res = run_plan(
            args.question,
            date=args.date,
            needs=json.loads(args.needs) if args.needs else None,
            thinking=args.thinking,
            max_external=args.max_external,
            max_extra=args.max_extra,
            facts=args.fact,
            json_mode=args.json,
            skip_llm=args.skip_llm,
            turns=turns,
            clarify_first=not args.no_clarify,
            pipeline=args.pipeline,
        )
        if res.get("stage") != "clarify":
            break

        def ask_list() -> None:
            print("[clarify] 信息不足，没有开始规划。缺：" + "、".join(res["missing"]))
            for q in res["questions"]:
                opt = f"（可答：{' / '.join(str(o) for o in q['options'])}）" if q.get("options") else ""
                print(f"  · {q['slot']}：{q['text']}{opt}")

        if args.no_prompt or not sys.stdin.isatty():
            # 非交互（脚本、CI、agent 调用）就把问题原样吐出去，让调用方带 --answer 重来。
            ask_list()
            print("[clarify] 补齐后重跑同一条命令并加 --answer '你的回答'（或直接在终端里跑，会交互式追问）")
            return 3
        print("[clarify] 信息不足，先回答这几项：")
        answered = 0
        try:
            for q in res["questions"]:
                opt = f" 可答 {' / '.join(str(o) for o in q['options'])}" if q.get("options") else ""
                reply = input(f"  {q['text']}{opt}\n  > ").strip()
                if reply:
                    turns.append(reply)
                    answered += 1
        except EOFError:
            # 终端里 stdin 被关闭（管道、后台跑）时别抛栈，退回打印问题清单。
            if not answered:
                ask_list()
                print("[clarify] （读不到输入，改用清单）带 --answer 重跑即可续答")
                return 3
        if not answered:
            print("[clarify] 一条都没答，停在这里。", file=sys.stderr)
            return 3

    out_path = REPO_ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.skip_llm:
        out_path.write_text("\n".join([f"# 注入模型的上下文（{res['seconds']:.1f} s）", "",
                                       *[f"- {t}" for t in res["trace"]], "", "```",
                                       res["context"], "```"]) + "\n", encoding="utf-8")
        print(f"skip_llm total={res['seconds']:.1f}s external={res['external_calls']} "
              f"context_chars={len(res['context'])} -> {args.out}")
        return 0

    out_path.write_text(render_markdown(res), encoding="utf-8")
    line = (f"total_seconds={res['seconds']:.1f} llm_calls={res['llm_calls']} "
            f"external_calls={res['external_calls']} -> {args.out}")
    if res.get("plan"):
        plan = res["plan"]
        saved = save_plan(plan)
        items = [it for d in plan.get("days", []) for it in d["timeline"]]
        line += (f" | plan_id={plan['plan_id']} degraded={plan['degraded']} "
                 f"days={plan.get('days_count')} 条目={len(items)} "
                 f"photo/location/path={sum(1 for i in items if i.get('photo'))}/"
                 f"{sum(1 for i in items if i.get('location'))}/"
                 f"{sum(1 for i in items if i.get('path'))}"
                 " 景点=" + "/".join(str(d.get("sights", "-"))
                                   for d in plan.get("days", [])) +
                 " 折返比=" + "/".join(str(d.get("detour_ratio") or "-")
                                    for d in plan.get("days", [])) + f" -> {saved}")
    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
