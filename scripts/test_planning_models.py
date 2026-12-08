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
    chosen = hospitality_for_day(["景点A", "景点B"], pois, km_between, price_limits=limits)
    assert chosen["lunch"] != "如院餐厅" and chosen["dinner"] != "如院餐厅"


    from planning.evidence import entity_matches
    return entity_matches(name, text)


def entity_matches_public(name, text):
    from planning.evidence import entity_matches
    return entity_matches(name, text)


    test_models()
    test_opening()
    test_audit()
    test_party_size()
    test_extract_price()
    test_price_evidence_and_budget_choice()
    print("5 组契约与审计测试通过")
