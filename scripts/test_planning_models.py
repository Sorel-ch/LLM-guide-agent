"""规划契约、历史兼容与语义审计的零网络回归。"""

from planning.audit import audit_plan, visit_fits_open
from planning.budget import enrich_plan
from pydantic import ValidationError

from planning.models import BudgetSummary, Candidate, PlanDraft, TravelNeeds, adapt_legacy_plan


def test_models():
    needs = TravelNeeds.model_validate({"destination_city": "南京", "days": 2, "intercity": True})
    assert needs.day_trip is False and needs.need_intercity_ticket and needs.party_size == 1
    poi = Candidate.model_validate({"candidate_id": "p1", "name": "博物馆", "kind": "attraction",
                                   "location": {"lng": 118.7, "lat": 32.0}})
    assert poi.candidate_id == "p1"
    try:
        Candidate.model_validate({"candidate_id": "bad", "name": "虚构点", "kind": "attraction",
                                  "unexpected": "不允许"})
    except ValidationError:
        pass
    else:
        raise AssertionError("内部候选必须拒绝未声明字段")
    draft = PlanDraft.model_validate({"days": [{"day": 1, "items": [{"candidate_id": "p1", "kind": "attraction"}]}]})
    assert draft.days[0].items[0].candidate_id == "p1"
    old = adapt_legacy_plan({"plan_id": "old", "degraded": True, "markdown": "原文"})
    assert old.schema_version == 1 and old.revision == 0 and old.degraded
    assert BudgetSummary(known_total=20, unknown_item_ids=["x"]).unknown_item_ids == ["x"]


def test_opening():
    assert visit_fits_open({"start_time": "11:40", "end_time": "12:30",
                            "open_time": "周一至周日 16:00-24:00"}) is False
    assert visit_fits_open({"start_time": "16:00", "end_time": "17:00",
                            "open_time": "16:00-24:00"}) is True
    assert visit_fits_open({"start_time": "23:00", "end_time": "23:30",
                            "open_time": "16:00-02:00"}) is True
    assert visit_fits_open({"start_time": "11:00", "open_time": None}) is None


def test_audit():
    raw = {"plan_id": "fixture", "days_count": 1, "start_date": "2026-01-01",
           "days": [{"day": 1, "date": "2026-01-01", "sights": 2,
                     "timeline": [
                         {"type": "meal", "name": "晚间餐厅", "start_time": "11:40",
                          "end_time": "12:30", "cost": 40, "open_time": "16:00-24:00"},
                         {"type": "attraction", "name": "博物馆", "start_time": "12:00",
                          "end_time": "13:00", "cost": None},
                         {"type": "attraction", "name": "博物馆", "start_time": "14:00",
                          "end_time": "15:00", "cost": 20}]}]}
    report = audit_plan(raw)
    assert report["issue_counts"] == {"opening_conflict": 1, "time_overlap": 1, "duplicate_place": 1}
    assert report["unknown_cost_non_transit"] == 1
    enriched = enrich_plan(raw)
    assert enriched["quality"]["issues"][0]["code"] == "opening_conflict"
    assert enriched["budget_summary"]["known_total"] == 60
    assert len(enriched["budget_summary"]["unknown_item_ids"]) == 1
    raw["days"][0]["timeline"][2]["cost"] = None
    assert len(enrich_plan(raw)["budget_summary"]["unknown_item_ids"]) == 2
    legacy = audit_plan({"plan_id": "old", "days_count": 1, "days": [{"day": 1, "timeline": []}]})
    assert legacy["unknown"]["sights"] == 1 and "sights_count" not in legacy["issue_counts"]
    complete = {"plan_id": "full", "days_count": 1, "requested_days": 1,
                "days": [{"day": 1, "sights": 2, "timeline": [
                    {"type": "attraction", "name": "A", "cost": 0},
                    {"type": "attraction", "name": "B", "cost": 0}]}]}
    assert "empty_day" not in audit_plan(complete)["issue_counts"]


def test_party_size():
    # 4 人：门票/餐饮/城际车票乘 4，住宿按间不乘；over_budget 拿总费用比总预算。
    raw = {"plan_id": "p4", "days_count": 1, "start_date": "2026-01-01", "party_size": 4,
           "budget_yuan": 1000,
           "days": [{"day": 1, "date": "2026-01-01",
                     "timeline": [
                         {"type": "attraction", "name": "门票", "cost": 50},
                         {"type": "meal", "name": "午餐", "cost": 30},
                         {"type": "hotel", "name": "酒店", "cost": 200},
                         {"type": "transit", "name": "杭州→南京", "cost": 100,
                          "path_status": "cross_city"}]}]}
    b = enrich_plan(raw)["budget_summary"]
    # 门票 50*4 + 餐 30*4 + 宿 200*1 + 城际 100*4 = 200+120+200+400 = 920
    assert b["known_total"] == 920 and b["party_size"] == 4 and b["scope"] == "party"
    assert b["categories"]["lodging"]["known_subtotal"] == 200
    assert b["categories"]["attractions"]["known_subtotal"] == 200
    assert not b["over_budget"]
    raw["budget_yuan"] = 800
    assert enrich_plan(raw)["budget_summary"]["over_budget"]
    # 默认 1 人：与旧口径一致
    solo = dict(raw, party_size=1)
    assert enrich_plan(solo)["budget_summary"]["known_total"] == 50 + 30 + 200 + 100


def test_extract_price():
    import json as _json
    from planning.evidence import extract_price
    # 真实秘塔返回是三层嵌套：webpages 藏在 data.content[0].text 的 JSON 字符串里。
    inner = {"webpages": [{"title": "总统府门票", "snippet": "南京总统府门票 35 元/人，需预约"}]}
    nested = {"ok": True, "data": {"content": [{"type": "text", "text": _json.dumps(inner, ensure_ascii=False)}]}}
    r = extract_price("总统府", "attraction", [("metaso_web_search", {"q": "南京 总统府 门票 官方 价格"}, nested)])
    assert r and r["value"] == 35, f"嵌套结构应解出 35，实际 {r}"
    # "需预约"里的"约"不是模糊报价，不该加参考价前缀。
    assert not r["text"].startswith("参考价："), f"预约不应误标参考价：{r['text'][:20]}"
    # 模糊报价（约/参考/起/均价）仍采用，但标注"参考价："。
    vague = {"ok": True, "data": {"content": [{"type": "text", "text": _json.dumps(
        {"webpages": [{"title": "明孝陵", "snippet": "明孝陵景区门票约 70 元"}], "total": 1}, ensure_ascii=False)}]}}
    r2 = extract_price("明孝陵景区", "attraction", [("metaso_web_search", {"q": "明孝陵景区 门票"}, vague)])
    assert r2 and r2["value"] == 70 and r2["text"].startswith("参考价："), f"模糊报价应带参考价前缀，实际 {r2}"
    # 扁平结构（data.webpages）仍兼容。
    flat = {"ok": True, "data": {"webpages": [{"title": "总统府", "snippet": "总统府门票 35 元"}]}}
    assert extract_price("总统府", "attraction", [("metaso_web_search", {"q": "总统府 门票"}, flat)])["value"] == 35
    # 酒店要"每晚/房价"口径；无价格数字返回 None。
    assert extract_price("某酒店", "hotel", [("metaso_web_search", {"q": "某酒店 每晚 房价"}, flat)]) is None
    free = {"ok": True, "data": {"webpages": [{"title": "玄武湖", "snippet": "玄武湖景区免费开放"}]}}
    assert extract_price("玄武湖景区", "attraction", [("metaso_web_search", {"q": "玄武湖景区 门票"}, free)])["value"] == 0
    # 多实体汇总摘要：价格/免费必须绑定到该实体，不能串到隔壁景点。
    multi = {"ok": True, "data": {"webpages": [{"title": "南京景点门票汇总", "snippet":
        "玄武湖：免费。南京城墙：分段收费，如台城段30元。明孝陵60元+美龄宫30元。南京博物院：免费需预约。"}]}}
    # 台城：应拿到 30 元，不能被玄武湖/南京博物院的"免费"误判成 0。
    r_taicheng = extract_price("南京城墙台城景区", "attraction", [("metaso_web_search", {"q": "南京城墙台城景区 门票"}, multi)])
    assert r_taicheng and r_taicheng["value"] == 30, f"台城应得 30 而非免费/缺失，实际 {r_taicheng}"
    # 明孝陵：应拿到 60，不能拿到美龄宫的 30 或误判免费。
    r_mxl = extract_price("明孝陵景区", "attraction", [("metaso_web_search", {"q": "明孝陵景区 门票"}, multi)])
    assert r_mxl and r_mxl["value"] == 60, f"明孝陵应得 60，实际 {r_mxl}"
    # 南京市博物馆 vs 南京博物院是不同馆，不能互配。
    assert not entity_matches_public("南京市博物馆", "南京博物院：免费需预约")
    assert not entity_matches_public("南京博物院", "南京市博物馆 门票5元")
    # 酒店别分店不匹配。
    assert not entity_matches_public("汉庭酒店(南京北京东路九华山地铁站店)", "汉庭宁波火车站店198元")
    # 限时免费活动 + 常态票价并存：应取常态价，不判免费。
    promo = {"ok": True, "data": {"webpages": [{"title": "南京大报恩寺、红山动物园12月免费开放",
        "snippet": "大报恩寺遗址公园是4A级景区。目前大报恩寺遗址公园门票约90元，学生及儿童票30元。"}]}}
    r_promo = extract_price("大报恩寺遗址景区", "attraction", [("metaso_web_search", {"q": "大报恩寺遗址景区 门票"}, promo)])
    assert r_promo and r_promo["value"] == 90, f"限时免费活动不应盖过常态 90 元，实际 {r_promo}"
    # 同条有历史价与"降为/下调至"现价：取现价。
    cut = {"ok": True, "data": {"webpages": [{"title": "南京总统府",
        "snippet": "成人票门40元，网络价37元。2020年5月1日起，南京总统府景区门票价格将由40元/人次降为35元/人次。"}]}}
    r_cut = extract_price("总统府", "attraction", [("metaso_web_search", {"q": "总统府 门票"}, cut)])
    assert r_cut and r_cut["value"] == 35, f"应取降价后的 35 元，实际 {r_cut}"
    # 反向 OD、区间价与第三方套餐不能成为可靠城际单价。
    from planning.evidence import extract_intercity_evidence
    reverse = {"ok": True, "data": {"webpages": [{"title": "成都到重庆", "snippet": "成都到重庆高铁二等座154元"}]}}
    assert extract_intercity_evidence("重庆", "成都", [("metaso_web_search", {"q": "重庆到成都 高铁"}, reverse)])["value"] is None
    ranged = {"ok": True, "data": {"webpages": [{"title": "重庆到成都", "snippet": "重庆到成都高铁二等座51-829元"}]}}
    assert extract_intercity_evidence("重庆", "成都", [("metaso_web_search", {"q": "重庆到成都 高铁"}, ranged)])["value"] is None
    direct = {"ok": True, "data": {"webpages": [{"title": "重庆到成都", "snippet": "重庆到成都高铁二等座154元"}]}}
    assert extract_intercity_evidence("重庆", "成都", [("metaso_web_search", {"q": "重庆到成都 高铁"}, direct)])["value"] == 154


def test_price_evidence_and_budget_choice():
    from planning.evidence import extract_price_evidence
    from planning.assemble import planning_budget_limits
    from planning.experts import hospitality_for_day
    from planning.geo import km_between
    results = [("metaso_web_search", {"q": "山塘街 门票"}, {"ok": True, "data": {"webpages": [
        {"title": "山塘街游船", "snippet": "山塘街游船门票45元", "url": "https://example.invalid/x"}]}})]
    fact = extract_price_evidence("山塘街", "attraction", results)
    assert fact["match_status"] == "ambiguous" and fact["url"]
    needs = {"days": 3, "party_size": 2, "budget_yuan": 2000}
    limits = planning_budget_limits(needs, {}, [], 3)
    pois = {
        "景点A": {"type": "风景名胜", "lon": 120, "lat": 30},
        "景点B": {"type": "风景名胜", "lon": 120.01, "lat": 30.01},
        "如院餐厅": {"type": "餐饮服务", "lon": 120.001, "lat": 30.001, "price": 1100},
        "平价餐厅": {"type": "餐饮服务", "lon": 120.002, "lat": 30.002, "price": 60},
        "另一平价餐厅": {"type": "餐饮服务", "lon": 120.003, "lat": 30.003, "price": 70},
    }
    limits = {"lunch": 100, "dinner": 100, "hotel": 300}
    chosen, _ = hospitality_for_day(["景点A", "景点B"], pois, km_between, price_limits=limits)
    assert chosen["lunch"] != "如院餐厅" and chosen["dinner"] != "如院餐厅"


def test_qianfan_price_attribution():
    """千帆四城实测回放的零网络夹具：价格归属与歧义判定。

    全部来自 2026-12-08 千帆真实返回（.cache/plans 的 price_evidence 原文）：
    整页"套餐/停车"不再一票否决、软文团费不当门票、免费名单绑定实体、
    首条歧义不挡后面的干净页、设施价（游泳池月票）不当门票。
    """
    from planning.evidence import extract_price_evidence

    def pages(q, *rows):
        return [("qianfan_web_search", {"q": q},
                 {"ok": True, "data": {"webpages": [dict(r) for r in rows]}})]

    # 雷峰塔 40 元公示价：同页标题带"套餐"，旧逻辑整页否决 → 现在按价格上下文判 matched。
    r = extract_price_evidence("雷峰塔景区", "attraction", pages("杭州 雷峰塔景区 门票 官方 价格",
        {"title": "苏杭旅行社前十认证,真实出游行情与旺季套餐",
         "snippet": "西湖主景区免大门票,灵隐飞来峰景区大门票45元/人(景区公示价),雷峰塔40元/人(景区公示价),拙政园旺季80元/人。"}))
    assert r["match_status"] == "matched" and r["value"] == 40, r
    # 熊猫基地：汇总页"门票5元起"是起步价不是票价（ambiguous），后面实测页 55 元优先。
    r = extract_price_evidence("成都大熊猫繁育研究基地", "attraction", pages("成都 成都大熊猫繁育研究基地 门票 官方 价格",
        {"title": "全国5大熊猫馆实测", "snippet": "成都基地200+只领先 重庆性价比最高 门票5元起"},
        {"title": "2026实测5大场馆横评", "snippet": "成都大熊猫繁育研究基地200+只花花、和叶55元数量最多,可看幼崽"}))
    assert r["match_status"] == "matched" and r["value"] == 55, r
    # 宽窄巷子：90 元是青城山的（多价汇总页不整页兜底），"不花钱的几处"名单绑定免费。
    r = extract_price_evidence("宽窄巷子景区", "attraction", pages("成都 宽窄巷子景区 门票 官方 价格",
        {"title": "冬季成都2日游含宽窄巷子跟团游人均预算多少?",
         "snippet": "最贵的三处:青城山90 元;都江堰80 元;三星堆72 元。不花钱的几处:锦里、宽窄巷子、春熙路。"}))
    assert r["match_status"] == "matched" and r["value"] == 0, r
    # 咸安坊：70 元是黄鹤楼的，"昙华林、黎黄陂路、咸安坊:全免费"并列名单每个都免费。
    r = extract_price_evidence("咸安坊", "attraction", pages("武汉 咸安坊 门票 官方 价格",
        {"title": "武汉冬天旅游避坑指南",
         "snippet": "黄鹤楼:门票70元。古德寺:门票13元。昙华林、黎黄陂路、咸安坊:全免费,适合慢逛拍照。"}))
    assert r["match_status"] == "matched" and r["value"] == 0, r
    # 西湖：45 元是灵隐飞来峰的；"西湖景区大门票免费"直接绑定。
    r = extract_price_evidence("杭州西湖风景名胜区", "attraction", pages("杭州 杭州西湖风景名胜区 门票 官方 价格",
        {"title": "杭州西湖风景名胜区攻略",
         "snippet": "西湖景区大门票免费(西湖风景名胜区公示),收费的是部分园中园。灵隐飞来峰45元/人,雷峰塔40元/人。"}))
    assert r["match_status"] == "matched" and r["value"] == 0, r
    # 七里山塘：前 3 条软文（"99元苏杭4日游"是团费引流价），第 4 条词条"门票 免费"要赢。
    r = extract_price_evidence("七里山塘景区", "attraction", pages("苏州 七里山塘景区 门票 官方 价格",
        {"title": "杭州本地导游夜游七里山塘", "snippet": "旅行社小团 门票含拙政园、寒山寺、七里山塘古镇联票 常以99元苏杭4日游引流 人均80–120元工本费"},
        {"title": "七里山塘景区", "snippet": "七里山塘景区 交通 地铁2号线至山塘街站 门票 免费 开放时间 全天"}))
    assert r["match_status"] == "matched" and r["value"] == 0, r
    # 武汉大学：游泳池月票 200 元不是门票（设施主题页跳过），"不收门票"页给 0。
    r = extract_price_evidence("武汉大学", "attraction", pages("武汉 武汉大学 门票 官方 价格",
        {"title": "武汉大学竹园游泳池开放通知", "snippet": "武汉大学竹园游泳池实行有偿服务对外开放 票价 早场月票 本校学生200元/人/月"},
        {"title": "武汉大学门票多少钱可以进去参观吗", "snippet": "武汉大学不收门票,网上和现场均为黄牛。武大官微是唯一官方预约平台。"}))
    assert r["match_status"] == "matched" and r["value"] == 0, r
    # 游船价仍是歧义：价格紧邻服务词，不能因为放宽整页否决就入账。
    r = extract_price_evidence("山塘街", "attraction", pages("苏州 山塘街 门票",
        {"title": "山塘街游船", "snippet": "山塘街游船门票45元"}))
    assert r["match_status"] == "ambiguous" and r["value"] == 45, r
    # 酒店红包 10 元不是房价。
    r = extract_price_evidence("某青年旅舍", "hotel", pages("某青年旅舍 成都 每晚 房价",
        {"title": "某青年旅舍", "snippet": "某青年旅舍 恭喜您获得 10 元红包 入住 1晚 退房"}))
    assert r.get("value") is None or r["match_status"] == "ambiguous", r
    # 2026-12-19 苏州实测（.cache/plans/2026-12-19T15-39-50_苏州.json 的证据原文）：旅行社软文里
    # "…留园45元、苏州博物馆免-费)、餐饮约240元"。连接段跨过右括号，240 元的餐饮费被当成
    # 苏州博物馆(本馆)的门票，两人多算 480 元；"免-费"是软文拆字，免费没认出来。
    soft = {"title": "苏州旅游攻略三日游最佳路线,拙政园与平江路之外,仅有这些景点是玩不尽兴的?",
            "snippet": "参考价：苏州旅游攻略三日游最佳路线,拙政园与平江路之外,仅有这些景点是玩不尽兴的? ——人均860元玩透姑苏的省心路线 十二月去苏州,三天两晚人均花费860元,这笔账我算得明明白白:住宿两晚共340元(平江路附近民宿,提前订有折扣)、门票约200元(拙政园70元、虎丘60元、留园45元、苏州博物馆免-费)、餐饮约240元(含两顿正餐和若干小吃)、市内交通加往返高铁接驳约80元。"}
    r = extract_price_evidence("苏州博物馆(本馆)", "attraction",
                               pages("苏州 苏州博物馆(本馆) 门票 官方 价格", soft))
    assert r["match_status"] == "matched" and r["value"] == 0, r
    # 同一页上各紧邻各的价，不受影响。
    priced = [extract_price_evidence(n, "attraction", pages(f"苏州 {n} 门票 官方 价格", soft))["value"]
              for n in ("拙政园", "虎丘", "留园")]
    assert priced == [70, 60, 45], priced
    # 类别词剥完只剩城市名时不当别名："苏州博物馆"不能拿"苏州"去认"苏州,…人均860元"。
    from planning.evidence import _entity_aliases
    assert "苏州" not in _entity_aliases("苏州博物馆(本馆)")
    # 2026-12-19 武汉实测：房产挂牌页"滨湖大厦|…133.91平方米 房源信息 产权性质"被当成房价，
    # 一间房 17183 元，两人全程 19811 元。挂牌页整页跳过；高过可信上限的价保留证据但不入账。
    r = extract_price_evidence("滨湖大厦", "hotel", pages("滨湖大厦 武汉 每晚 房价",
        {"title": "滨湖大厦|环湖北道1号3室2厅1卫133.91平方米",
         "snippet": "滨湖大厦|环湖北道1号3室2厅1卫133.91平方米 足不出户 专家讲解 房源信息 交易信息 "
                    "产权性质 商住两用 物业类型 普通住宅 参考均价17183元/平米"}))
    assert r.get("value") is None or r["match_status"] != "matched", r
    r = extract_price_evidence("某大酒店", "hotel", pages("某大酒店 武汉 每晚 房价",
        {"title": "某大酒店", "snippet": "某大酒店 豪华套房每晚8888元"}))
    assert r["value"] == 8888 and r["match_status"] == "ambiguous", r


def test_evidence_snippet_key():
    """证据落盘键归一：fact 的 text 必须映射成契约/前端读的 snippet。"""
    from planning.assemble import _evidence_row
    row = _evidence_row({"query": "q", "value": 40, "text": "雷峰塔40元/人", "match_status": "matched"})
    assert row["snippet"] == "雷峰塔40元/人" and "text" not in row
    keep = _evidence_row({"query": "q", "snippet": "已有摘要", "text": "别的"})
    assert keep["snippet"] == "已有摘要"
    assert _evidence_row(None) is None


def entity_matches_public(name, text):
    from planning.evidence import entity_matches
    return entity_matches(name, text)


def test_hotel_klook_and_llm_fallback():
    """Klook 同分店参考价提取 + LLM 批量兜底（含代码侧防串店/防附加费复核）。"""
    import json as _json
    from planning.evidence import (extract_hotel_prices_llm, extract_price_evidence,
                                   hotel_klook_query, hotel_same_branch, query_units)

    def pages(q, *rows):
        return [("qianfan_web_search", {"q": q},
                 {"ok": True, "data": {"webpages": [dict(r) for r in rows]}})]

    # Klook 摘要格式：店名 地址 ¥ xxx 每晚（货币符号在前，PRICE_RE 原先认不到）。
    q_kl = hotel_klook_query("全季酒店(杭州文二西路店)", "杭州")
    assert query_units(q_kl) <= 72 and "site:klook.com" in q_kl
    kl_hit = {"title": "全季酒店(杭州文二西路店)",
              "snippet": "全季酒店(杭州文二西路店) (JI Hotel) 文二西路100号 ¥ 268.5 每晚 此为近30天内最便宜的价格",
              "url": "https://www.klook.cn/zh-CN/hotels/detail/12345/"}
    r = extract_price_evidence("全季酒店(杭州文二西路店)", "hotel", pages(q_kl, kl_hit), "杭州")
    assert r["match_status"] == "matched" and r["value"] == 268 and r["scope"] == "night", r
    assert r["price_source"] == "klook_ref" and r["snippet"].startswith("参考价："), r

    # 异分店、港币/台币、¥ -- 占位一律不认。
    wrong_branch = {"title": "全季酒店(杭州西溪海港城店)",
                    "snippet": "全季酒店(杭州西溪海港城店) 荆长大道658号 ¥ 261.2 每晚",
                    "url": "https://www.klook.cn/hotels/detail/623208/"}
    hk_price = {"title": "全季酒店(杭州文二西路店)",
                "snippet": "全季酒店(杭州文二西路店) 文二西路100号 HK$ 339.7 每晚",
                "url": "https://www.klook.com/zh-HK/hotels/detail/12345/"}
    dash_price = {**kl_hit, "snippet": "全季酒店(杭州文二西路店) 文二西路100号 ¥ -- 每晚"}
    for bad in (wrong_branch, hk_price, dash_price):
        r = extract_price_evidence("全季酒店(杭州文二西路店)", "hotel", pages(q_kl, bad), "杭州")
        assert r["match_status"] != "matched", (bad, r)
    # 繁体同店名（Klook 港站）可以归一命中人民币 ¥ 页面。
    trad = {"title": "蘇州全季酒店(蘇州觀前街店)",
            "snippet": "蘇州全季酒店(蘇州觀前街店) 觀前街57號 ¥ 259.4 每晚",
            "url": "https://www.klook.com/zh-CN/hotels/detail/1/"}
    r = extract_price_evidence("全季酒店(苏州观前街店)", "hotel", pages("苏州 全季 观前街", trad), "苏州")
    assert r["match_status"] == "matched" and r["value"] == 259, r

    # 房型面积含"平方米"不再整页误杀；房产挂牌（产权/元/平米）仍拒绝。
    r = extract_price_evidence("望山塘酒店(苏州山塘街店)", "hotel", pages("望山塘 房价",
        {"title": "望山塘酒店(苏州山塘街店)",
         "snippet": "望山塘酒店(苏州山塘街店) 大床 28平方米 无餐食 每晚 388元"}), "苏州")
    assert r["match_status"] == "matched" and r["value"] == 388, r
    r = extract_price_evidence("滨湖大厦", "hotel", pages("滨湖大厦 武汉 每晚 房价",
        {"title": "滨湖大厦|133.91平方米", "snippet": "滨湖大厦 房源信息 产权性质 参考均价17183元/平米"}), "武汉")
    assert r["match_status"] != "matched", r

    # LLM 兜底：合法同店房价可入账；红包、早餐/人、外币、异分店、编造 quote、编造 value 全被代码拦下。
    good_page = {"title": "泊悦酒店(苏州平江路店) 预订",
                 "snippet": "泊悦酒店(苏州平江路店) 姑苏区平江路88号 豪华大床房 32平方米 无餐食 每晚¥458 免费取消",
                 "url": "https://example.invalid/h1"}
    red_page = {"title": "泊悦酒店(苏州平江路店)",
                "snippet": "泊悦酒店(苏州平江路店) 恭喜您获得 20 元红包 入住 12月25日 1晚 退房",
                "url": "https://example.invalid/h2"}
    bf_page = {"title": "泊悦酒店(苏州平江路店)",
               "snippet": "泊悦酒店(苏州平江路店) 成人早餐 ¥68/人 儿童早餐 ¥38/人",
               "url": "https://example.invalid/h3"}
    hk_llm_page = {"title": "泊悦酒店(苏州平江路店)",
                   "snippet": "泊悦酒店(苏州平江路店) 大床房 HK$ 450 每晚",
                   "url": "https://example.invalid/h4"}
    other_branch_page = {"title": "泊悦酒店(苏州观前街店)",
                         "snippet": "泊悦酒店(苏州观前街店) 观前街10号 每晚¥399",
                         "url": "https://example.invalid/h5"}
    res = pages("泊悦酒店(苏州平江路店) 苏州 每晚 房价",
                good_page, red_page, bf_page, hk_llm_page, other_branch_page)

    def fake_llm_ok(messages, **kwargs):
        return {"text": _json.dumps({"prices": [
            {"name": "泊悦酒店(苏州平江路店)", "value": 458, "page_index": 0, "quote": "每晚¥458", "reference": False},
            {"name": "泊悦酒店(苏州平江路店)", "value": 20, "page_index": 1, "quote": "20 元红包", "reference": False},
        ]}, ensure_ascii=False), "seconds": 0.1}

    facts, rep = extract_hotel_prices_llm(["泊悦酒店(苏州平江路店)"], res, "苏州", llm_call=fake_llm_ok)
    assert rep["llm_calls"] == 1 and facts["泊悦酒店(苏州平江路店)"]["value"] == 458, (facts, rep)
    f = facts["泊悦酒店(苏州平江路店)"]
    assert f["price_source"] == "qianfan_llm" and f["scope"] == "night" and f["url"] == good_page["url"]

    bad_rows = [
        {"name": "泊悦酒店(苏州平江路店)", "value": 20, "page_index": 1, "quote": "20 元红包"},
        {"name": "泊悦酒店(苏州平江路店)", "value": 68, "page_index": 2, "quote": "¥68/人"},
        {"name": "泊悦酒店(苏州平江路店)", "value": 450, "page_index": 3, "quote": "HK$ 450 每晚"},
        {"name": "泊悦酒店(苏州平江路店)", "value": 399, "page_index": 4, "quote": "每晚¥399"},
        {"name": "泊悦酒店(苏州平江路店)", "value": 458, "page_index": 0, "quote": "每晚¥999  hallucinated"},
        {"name": "泊悦酒店(苏州平江路店)", "value": 459, "page_index": 0, "quote": "每晚¥458"},
        {"name": "泊悦酒店(苏州平江路店)", "value": 458, "page_index": 99, "quote": "每晚¥458"},
    ]
    for bad_row in bad_rows:
        facts, _ = extract_hotel_prices_llm(
            ["泊悦酒店(苏州平江路店)"], res, "苏州",
            llm_call=lambda *a, _r=bad_row, **k: {"text": _json.dumps({"prices": [_r]})})
        assert not facts, (bad_row, facts)

    # 没有候选页时不调用 LLM；LLM 抛错时记 warning 不崩。
    called = []
    facts, rep = extract_hotel_prices_llm(
        ["完全不存在的旅舍(火星店)"], res, "苏州",
        llm_call=lambda *a, **k: called.append(1) or {})
    assert not facts and rep["llm_calls"] == 0 and not called
    facts, rep = extract_hotel_prices_llm(
        ["泊悦酒店(苏州平江路店)"], res, "苏州",
        llm_call=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert not facts and rep["llm_calls"] == 1 and "warning" in rep
    assert hotel_same_branch("泊悦酒店(苏州平江路店)", good_page["snippet"], "苏州")

    # 标题显式核对分店：同品牌邻近/泛地名分店不得串价。
    assert not hotel_same_branch(
        "如家酒店(杭州西湖店)", "如家酒店(杭州西湖解放路佑圣观路店) 解放路133号 ¥176 起", "杭州",
        title="如家酒店(杭州西湖解放路佑圣观路店)")
    assert not hotel_same_branch(
        "LBED精选酒店(苏州山塘街石路地铁站店)", "布丁精选酒店(苏州山塘街石路地铁站店) 姑苏区石路太平坊22号",
        "苏州", title="布丁精选酒店(苏州山塘街石路地铁站店)")
    assert hotel_same_branch(
        "全季酒店(苏州观前商业街店)", "苏州全季酒店(苏州观前商业街店) 观前街57-69号 ¥ 259.4 每晚", "苏州",
        title="苏州全季酒店(苏州观前商业街店) | 2026年最新优惠价格 - Klook客路")

    # 陈旧页面（超过 180 天）不进 LLM 候选，也不触发 LLM 调用。
    old_page = {**good_page, "date": "2016-08-17 03:09:48"}
    old_called = []
    facts, rep = extract_hotel_prices_llm(
        ["泊悦酒店(苏州平江路店)"], pages("泊悦酒店(苏州平江路店) 房价", old_page), "苏州",
        llm_call=lambda *a, **k: old_called.append(1) or {})
    assert not facts and rep["llm_calls"] == 0 and not old_called


if __name__ == "__main__":
    test_models()
    test_opening()
    test_audit()
    test_party_size()
    test_extract_price()
    test_price_evidence_and_budget_choice()
    test_qianfan_price_attribution()
    test_evidence_snippet_key()
    test_hotel_klook_and_llm_fallback()
    print("8 组契约与审计测试通过")
