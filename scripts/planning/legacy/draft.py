"""legacy 阶段 C/E 的 system prompt 与 F 的分块补轮。"""

from __future__ import annotations

import json
import sys

from ..assemble import extract_json
from ..llm import llm

# 保留：输出篇幅仍是硬上限；最后一轮输出是主要耗时来源，别改成自由长文。
PLAN_CHAR_LIMIT = 1000      # 阶段 C 的字数上限

SYSTEM_PLAN = (
    "你是行程规划器。依据后面给出的【知识库】【实时数据】输出当天方案，要求：\n"
    "1. 只输出紧凑方案本身：每段一行，形如 'HH:MM-HH:MM 地点 | 交通方式与耗时 | 花费'；\n"
    "2. 严禁复述工具返回内容、严禁解释你的推理、严禁逐条标注来源；\n"
    "2b. 【POI】给的人均是消费水平，不是门票价：景点花费没在数据里明确出现过就写待核实；\n"
    "2c. 类=餐饮服务/住宿服务 的条目可以按【POI】人均写花费，并在同行末尾写全那句\"人均参考 100 元\""
    "（带数字；只写\"人均参考\"等于把取到的金额弄丢；这个数字是从数据里取到的，别再补一句\"未实测\"）；"
    "多日题在每个要过夜的晚上末尾要有住宿条目（最后一天返程就不排），name 照抄【POI】里的酒店名，"
    "并挑离当天最后一站最近的那家；同一个景点或餐厅不要重复出现（住宿除外）；\n"
    "2d. 有【建议顺序】就照它给的先后排：那是按坐标聚类算出来的，每天只走属于那一天那一段，"
    "不许把后面某天的点抓到当天再折回去；确有理由偏离就在该行末写一句为什么；\n"
    "2e. 每天 2~3 个景点（餐饮、住宿、往返段不计入）：建议给少了就从【POI】本市条目补、给多了砍掉；"
    "最后一天哪怕要返程也排到发车前，不许留半天空档；\n"
    f"3. 总长不超过 {PLAN_CHAR_LIMIT} 字：每段一行可以短，但题目要求的内容类别（景点、餐饮、住宿、往返）"
    "都要各自出现。\n"
)

SYSTEM_PLAN_JSON = (
    # 前端渲染用的结构化输出。格式约束与 SYSTEM_PLAN 同源，
    # 只是把"每段一行"换成"按天分组的 JSON 对象"——分块由模型直接给结构，
    # 比"平铺数组再让程序猜哪天结束"少一轮补救。
    "你是行程规划器。依据后面给出的【知识库】【实时数据】，只输出一个 JSON 对象，结构：\n"
    '{"days":[{"day":1,"theme":"当天主题","items":[{"start_time":"HH:MM","end_time":"HH:MM",'
    '"type":"attraction|meal|transit|hotel","name":"","transport":"","cost":55,'
    '"tip":"","source":"wiki|amap|web_search|none"}]}]}\n'
    "规则：\n"
    "1. 题目是 N 天就给 N 个 day，day 从 1 连续编号；一日游就一个 day；每天给一个 theme；\n"
    "2. 景点/餐饮/住宿的 name 必须照抄【POI】或【知识库】里出现的名称，不要改写或加简称——"
    "坐标与照片由程序按这个名字回查；\n"
    "2b. 多日题在**每个要过夜的晚上**末尾放一条 type=hotel 的住宿（连续几天写同一家可以），"
    "最后一天要返程就不排住宿；"
    "住宿与餐饮的 name 要取【POI】里 类=住宿服务/餐饮服务 的那条（坐标与人均按这个名字回查），"
    "住宿挑其中离当天最后一站最近的，不要写知识库里顺带提到的连锁名；"
    "同一个 name 在整个方案里不要重复出现（住宿除外）；\n"
    "2d. 有【建议顺序】就照它给的先后排：那是按坐标聚类算出来的，"
    "每天只走属于那一天那一段，不许把后面某天的点抓到当天再折回去；"
    "确有理由偏离（开放时间、预约、用餐时段）就在该条 tip 里写一句为什么；\n"
    "2e. 每天的 type=attraction 要占满 2~3 条（餐饮、住宿、交通段不计入）：【建议顺序】给少了"
    "就从【POI】里 类=风景名胜/科教文化 的条目补齐，最后一天哪怕要返程也排到发车前，"
    "不许留半天空档；\n"
    "3. 交通段 name 写 '甲→乙'，transport 写方式与耗时；没有任何实测数据时 transport 写\"交通待核实\"；\n"
    "4. cost 只填有依据的数字（单位元）：【POI】【路段】或【网页摘要】里给过的才填，免费填 0，"
    "查不到就填 null，不许估算；【POI】里的人均是消费水平不是门票价，"
    "景点没给过明确票价就别把 cost 填成人均；类=餐饮服务/住宿服务 的可以拿人均填 cost，"
    "并在 tip 里把那句写全、带数字（形如\"人均参考 100 元，本地排队王\"），"
    "只写\"人均参考\"四个字等于把已经取到的金额弄丢；"
    "人均取到就说明数字有依据，这条 tip 里不要再出现\"未实测\"，"
    "只有 cost 填 null 时才写\"未实测\"；\n"
    "5. source：这条的依据出自【知识库】写 wiki，出自【POI】【路段】【天气】写 amap，"
    "出自【网页摘要】写 web_search，凭空来的写 none；\n"
    f"6. 严禁解释、严禁 markdown 代码块以外的字符，总长不超过 {PLAN_CHAR_LIMIT} 字，"
    "但题目要求的类别（景点、餐饮、住宿、往返）都要出现。\n"
)


def assign_days(segments: list[dict], needs: dict, thinking: str, quiet: bool) -> tuple[list, int]:
    """分块兜底：再花一轮 LLM 按天整理，而不是降级成单 day。
    只让它搬运条目，不许改字段内容。"""
    res = llm(
        [{"role": "system", "content":
            "你只做按天分组：给你一份行程条目 JSON 数组，把它们分到 1..N 天里，"
            "输出 {\"days\":[{\"day\":1,\"items\":[...]}]}。"
            "条目必须原样搬运，不许增删、不许改字段值，只能改 day。只输出 JSON。"},
         {"role": "user", "content":
             f"题目天数：{needs.get('destination_city') or ''} 共 "
             f"{needs.get('days') or '未给，按行程跨度推算'} 天\n\n"
             + json.dumps(segments, ensure_ascii=False)}],
        max_tokens=2400, thinking=thinking)
    if not quiet:
        print(f"    · 分块补轮 LLM {res['seconds']:.1f}s reasoning={res['reasoning_chars']}字",
              file=sys.stderr)
    got = extract_json(res["text"])
    days = (got or {}).get("days") if isinstance(got, dict) else None
    if not isinstance(days, list) or not days:
        return [{"day": 1, "items": segments}], 1
    moved = sum(len(d.get("items") or []) for d in days if isinstance(d, dict))
    if moved != len(segments):
        # 少搬运就等于丢条目，这种"整理"比不分块更糟，退回原样。
        return [{"day": 1, "items": segments}], 1
    out = []
    for i, d in enumerate(days, start=1):
        items = [it for it in (d.get("items") or []) if isinstance(it, dict)]
        if items:
            out.append({"day": int(d.get("day") or i), "theme": d.get("theme"), "items": items})
    return (out or [{"day": 1, "items": segments}]), 1


def chunk_days(segments: list[dict], needs: dict, thinking: str, quiet: bool) -> tuple[list, int]:
    """按模型给的 day 分块。题目明说 N 天、条目却全挤在 day=1 时判为分块失败，
    补一轮 LLM 按天整理。返回 (days, 额外 LLM 次数)。"""
    days = sorted({s.get("day") for s in segments if isinstance(s.get("day"), int)})
    if len(days) > 1:
        return [{"day": d,
                 "theme": next((s.get("theme") for s in segments
                                if s.get("day") == d and s.get("theme")), None),
                 "items": [s for s in segments if s.get("day") == d]} for d in days], 0
    expected = int(needs.get("days") or 0)
    if expected <= 1 or len(segments) < 8:
        # 单日题本就该是一个 day；条目太少时也值不回一轮 LLM。
        return [{"day": 1, "theme": None, "items": segments}], 0
    return assign_days(segments, needs, thinking, quiet)
