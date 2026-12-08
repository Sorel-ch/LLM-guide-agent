"""注入模型的上下文装配（legacy 的 C/D/E 与 --skip-llm 调试用）。

curated 不走这里：它只把候选视图发给策展模型。保留本模块是为了
--skip-llm 阶段能检查台账渲染配额、住宿前置与【建议顺序】分天。
"""

from __future__ import annotations

import json

from .external import SEARCH_TOOLS, web_summaries
from .geo import (LODGING_NAME_RE, SIGHTS_MAX_PER_DAY, SIGHTS_MIN_PER_DAY,
                  km_between, lodging_center, suggest_order, tour_stops)
from .external import LODGING_KEEP, LODGING_RADIUS_M
from .wikilib import WIKI_MAX_CHARS

# 台账里不渲染这几类：放宽到 44 行后多出来的 11 行全是它们（售票处/公司/商务住宅/地名地址/购物），
# 既不能当景点也不能当餐宿，白占模型视野。景点/餐/宿/交通四类留着。
LEDGER_SKIP_KINDS = ("公司企业", "商务住宅", "地名地址信息", "生活服务",
                     "购物服务", "公共设施")


def build_context(needs: dict, wiki_text: str, ext: dict, facts: list[str] | None = None) -> str:
    lines = [f"【需求】{json.dumps({k: v for k, v in needs.items() if not k.startswith('_')}, ensure_ascii=False)}"]
    lines.append(f"【知识库】\n{wiki_text[:WIKI_MAX_CHARS]}")
    if ext["pois"]:
        # business.cost 是人均消费，对餐饮/住宿有用，对景点是游客综合消费——别当门票用（沈园实测 163）。
        lines.append("【POI（坐标/开放时间/评分，来自高德 v5；v5 不返回门票价格，人均≠票价；"
                     "开放= 里的 00:00-24:00 是景区大门口径，不是馆内开放时间）】")
        # 按检索词给配额：全局 30 行先到先得时，`{city}站` 带回的一堆地铁站会把后面的
        # 酒店、餐厅整批挤出去（实测两种排法各挤掉一类，被挤掉的那一类模型只能凭空编名字）。
        shown: list[tuple[str, dict, str]] = []
        per_q: dict[str, int] = {}
        n_trans = 0
        # 住宿行只留"离游览区最近的几家里再卡一个半径"：`{city}酒店` 是全城检索，
        # 34 行名额又是先到先得的——上一轮实测模型把"宁波望江宾馆"(溪口, 30 km) 排进当晚，
        # 第二天等于从溪口出发。半径卡死会整批落空（市区一家都没进半径时模型就没住宿可抄了），
        # 所以落空时退回"只按最近几家"，宁可留远的也不能一条都不给。
        center = lodging_center(ext["pois"], tour_stops(needs, ext["pois"], ext.get("adcode")))
        keep_lodging: set[str] = set()
        if center:
            clon, clat = center.split(",")
            here = {"lon": clon, "lat": clat}
            ranked = sorted(((km_between(p, here), n) for n, p in ext["pois"].items()
                             if (p.get("type") or "").startswith("住宿服务")))[:LODGING_KEEP]
            near = {n for d, n in ranked if d <= LODGING_RADIUS_M / 1000.0 * 1.5}
            keep_lodging = near or {n for _d, n in ranked}
        for n, p in sorted(ext["pois"].items(),
                           key=lambda kv: 0 if kv[0] in keep_lodging else 1):
            # 稳定排序：只把"离游览区最近的那几家住宿"提到前面。它们本来排在台账末尾
            # （周边搜是第二波才回来的），34 行名额轮不到它，模型就只能看见溪口那几家。
            kind = (p.get("type") or "").split(";")[0] or "未给"
            if kind in LEDGER_SKIP_KINDS:
                continue
            if keep_lodging and kind == "住宿服务" and n not in keep_lodging:
                continue
            if kind == "交通设施服务":
                if n_trans >= 4:
                    continue
                n_trans += 1
            q = p.get("q")
            if q and per_q.get(str(q), 0) >= 6:
                continue
            if q:
                per_q[str(q)] = per_q.get(str(q), 0) + 1
            shown.append((n, p, kind))
            # 34 行顶到过：宁波实测台账正好渲染 34 行（后面还有内容被砍），
            # 而模型要在"必去点/餐/宿/交通"四类之间挑，砍掉的那类它就凭空编名字。
            # 行数是输入侧，多几百字符不影响耗时（瓶颈在最后一轮的解码）。
            if len(shown) >= 44:
                break
        for n, p, kind in shown:
            price = p.get("price") or p.get("cost") or "未给"
            # 类别直接给出来，模型才知道这条人均能不能当花费：餐饮服务=餐费、住宿服务=住宿费。
            lines.append(f"  {n} | 类={kind} | {p['lon']},{p['lat']} | 人均={price} "
                         f"评分={p.get('rating') or '未给'} | 开放={str(p.get('opentime'))[:70]}")
    sugg = suggest_order(needs, ext["pois"], ext.get("adcode"), wiki_text)
    if sugg["days"]:
        lines.append("【建议顺序】管线按坐标聚类 + 最近邻 + 2-opt 算的（0 次外部调用），"
                     f"非交通条目照它给的先后排，每天 {SIGHTS_MIN_PER_DAY}~{SIGHTS_MAX_PER_DAY} 站都排上：")
        for s in sugg["days"]:
            lines.append(f"  day{s['day']}（{len(s['names'])} 站，直线 {s['km']} km）: "
                         + " → ".join(s["names"]))
        if sugg["outliers"]:
            lines.append("  离群候选（离其它点 >10 km，专门跑一趟还是跳过你定）: "
                         + "、".join(sugg["outliers"]))
        if sugg.get("spare"):
            lines.append("  当天排不下的备选（同片区，替换掉某天某一站用它）: "
                         + "、".join(sugg["spare"]))
        if sugg["thin_days"]:
            lines.append("  本市台账只够排出这些天，" + "、".join(f"day{d}" for d in sugg["thin_days"])
                         + f" 不足 {SIGHTS_MIN_PER_DAY} 站：从【POI】里另挑 类=风景名胜/科教文化 的条目补上，"
                           "别把当天留给一顿午饭。")
        lines.append("  餐饮与住宿不在这条链里：按离当天哪一站最近来挑。")
    for tool_name, args, payload in ext["results"]:
        d = payload.get("data") or {}
        if payload.get("ok") and d.get("lives"):
            live = d["lives"][0]
            lines.append(f"【天气】{live.get('city')} {live.get('weather')} {live.get('temperature')}℃")
        if payload.get("ok") and d.get("forecasts"):
            fc = d["forecasts"][0]
            casts = []
            for c in (fc.get("casts") or [])[:3]:
                casts.append(f"{c.get('date')} {c.get('dayweather')}/{c.get('nightweather')} "
                             f"{c.get('nighttemp')}~{c.get('daytemp')}℃ {c.get('daypower')}级")
            lines.append(f"【天气预报 {fc.get('city')}（发布 {fc.get('reporttime')}）】" + "；".join(casts))
        if payload.get("ok") and d.get("route"):
            r = d["route"]
            summ = []
            for t in (r.get("transits") or [])[:2]:
                c = t.get("cost") or {}
                dur = c.get("duration") or t.get("duration")
                walk = c.get("walking_distance") or t.get("walking_distance") or 0
                fee = c.get("transit_fee") or t.get("cost_desc")
                fee_txt = f" 票{fee}元" if fee not in (None, "", "0") else ""
                seq = " > ".join(bl.get("name", "") for s in (t.get("segments") or [])
                                 for bl in ((s.get("bus") or {}).get("buslines") or []))
                summ.append(f"{int(float(dur or 0)) // 60}分 步行{walk}m{fee_txt} {seq[:60]}")
            for pth in (r.get("paths") or [])[:1]:
                cost = pth.get("cost") or {}
                dur = pth.get("time") or cost.get("duration")
                summ.append(f"{int(float(dur or 0)) // 60}分 {pth.get('distance')}m")
            coord_names = {v["coord"]: k for k, v in ext["pois"].items()}
            a_name = coord_names.get(args["origin"], args["origin"])
            b_name = coord_names.get(args["destination"], args["destination"])
            lines.append(f"【路段 {a_name}→{b_name}（{args.get('mode')}）】" + "；".join(summ))
        if tool_name in SEARCH_TOOLS:
            if payload.get("ok"):
                lines.append("【网页摘要（本次现查，仅当场有效）】")
                lines += web_summaries(payload)
            else:
                lines.append(f"【网页摘要取数失败】{str(payload.get('error_msg'))[:80]}")
    if facts:
        lines.append("【补充事实（外部检索或人工核实，只对当场有效）】")
        lines += [f"  - {f}" for f in facts]
    return "\n".join(lines)
