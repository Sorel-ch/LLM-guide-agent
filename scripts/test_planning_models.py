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


if __name__ == "__main__":
    test_models()
    test_opening()
    test_audit()
    test_party_size()
    test_extract_price()
    print("5 组契约与审计测试通过")
