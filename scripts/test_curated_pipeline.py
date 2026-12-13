"""受控策展管线的零网络回归：模型只选 ID，代码负责可执行性。"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from planning.experts import hospitality_for_day, parse_curation
from planning.geo import km_between, same_place
from planning.requirements import preserve_core_preferences
from planning.routing import order_selected
from planning.schedule import adjacent_leg_requests, fill_transit
from planning.quality import correct_item_types, repair_opening
from planning.orchestrator import run_curated_plan
from planning.schedule import schedule_day


def poi(kind, lon, lat, price=None, hours=None):
    return {"type": kind, "typecode": "", "lon": lon, "lat": lat,
            "coord": f"{lon},{lat}", "price": price, "opentime": hours}


POIS = {
    "动漫馆": poi("科教文化", 121.0, 31.0),
    "老街": poi("风景名胜", 121.01, 31.01),
    "普通公园": poi("风景名胜", 121.02, 31.02),
    "晚间餐厅": poi("餐饮服务", 121.011, 31.011, 60, "16:00-24:00"),
    "午间餐厅": poi("餐饮服务", 121.012, 31.012, 50, "09:00-21:00"),
    "酒店": poi("住宿服务", 121.013, 31.013, 200),
}


def test_selection():
    selected, warnings = parse_curation({"selected": [{"candidate_id": "动漫馆"},
        {"candidate_id": "虚构点"}, {"candidate_id": "午间餐厅"}]}, POIS, {"must_visit": ["老街"]}, 4)
    assert selected == ["老街", "动漫馆"] and len(warnings) == 2
    selected = hospitality_for_day(["动漫馆", "老街"], POIS, km_between)
    assert selected["hotel"] == "酒店" and selected["lunch"] != selected["dinner"]
    groups = [{"day": 1, "items": [{"name": "老街", "type": "meal", "start_time": "10:00", "end_time": "11:00"},
        {"name": "晚间餐厅", "type": "attraction", "start_time": "11:40", "end_time": "12:30"}]}]
    assert correct_item_types(groups, POIS)
    assert repair_opening(groups, POIS)
    assert groups[0]["items"][0]["type"] == "meal"  # 特色街区可以是合理餐点，不能一刀切。
    assert groups[0]["items"][1]["name"] == "午间餐厅"


def test_orchestrator_with_introductions():
    import planning.orchestrator as orch
    saved = (orch.llm, orch.run_calls, orch.collect_wiki_sources)
    calls = []
    page = {"webpages": [{"title": "动漫馆攻略", "snippet": "动漫馆门票 20 元"}]}
    payload = {"ok": True, "data": {"content": [{"type": "text", "text": json.dumps(page)}]}}
    # 秘塔形状的旧夹具：解析层仍要兼容历史产物（新请求走 qianfan_web_search）。
    ext = {"pois": POIS, "adcode": "310100", "legs": [], "external_count": 0,
           "results": [("metaso_web_search", {"q": "上海 动漫馆 门票"}, payload)]}

    def fake_llm(messages, **kwargs):
        calls.append(messages)
        if "introductions" in messages[0]["content"]:
            return {"text": json.dumps({"introductions": [
                {"name": "动漫馆", "text": "一段 wiki 景点介绍。"},
                {"name": "老街", "text": "另一段 wiki 景点介绍。"}]}),
                    "seconds": 0.1}
        return {"text": json.dumps({"selected": [{"candidate_id": "动漫馆"},
            {"candidate_id": "老街"}]}), "seconds": 0.1}

    try:
        orch.llm = fake_llm
        from planning import introductions
        original_intro_llm = introductions.llm
        introductions.llm = fake_llm
        orch.run_calls = lambda *a, **k: []
        orch.collect_wiki_sources = lambda *a, **k: {
            "动漫馆": {"path": "wiki/pois/动漫馆.md", "title": "动漫馆", "content": "动漫馆的 wiki 原始介绍，展品丰富。"},
            "老街": {"path": "wiki/pois/老街.md", "title": "老街", "content": "老街的 wiki 原始介绍，保留传统建筑。"}}
        plan = run_curated_plan(needs={"destination_city": "上海", "days": 1, "themes": ["动漫"],
                                      "budget_yuan": 500}, question="测试", ext=ext, pages=[],
                                start_date="2026-11-20", thinking="off", quiet=True,
                                max_external=32, mark=lambda _: None)
        assert "days" in plan, plan
        item = next(i for i in plan["days"][0]["timeline"] if i["name"] == "动漫馆")
        assert item["tip"] == "一段 wiki 景点介绍。", item
        # 核价一律走千帆，price_source 记数据源而不是页面形状；旧秘塔夹具仍能解析出价。
        assert item["cost"] == 20 and item["price_source"] == "qianfan"
        assert item["source"] == "wiki" and item["intro_source"] == "wiki/pois/动漫馆.md"
        assert plan["sources"]["introductions"]["generated"] == 2
        assert len(calls) == 2
    finally:
        orch.llm, orch.run_calls, orch.collect_wiki_sources = saved
        introductions.llm = original_intro_llm


def test_cross_city_matching():
    from planning.introductions import match_entry, collect_wiki_sources, generate_introductions
    positives = [
        ("宽窄巷子·宽厂", "成都", {"宽窄巷子": "宽窄巷子是由三条老街和宅院组成的历史文化区。"}, "宽窄巷子"),
        ("杜甫草堂-茅屋故居", "成都", {"杜甫草堂": "杜甫草堂是纪念杜甫的古典园林。"}, "杜甫草堂"),
        ("成都武侯祠博物馆", "成都", {"武侯祠": "武侯祠是三国遗迹博物馆。"}, "武侯祠"),
        ("春熙路步行街", "成都", {"春熙路": "春熙路是成都繁华的商业街。"}, "春熙路"),
        ("上海豫园", "上海", {"豫园": "豫园是明朝时期的私人花园。"}, "豫园"),
        ("东方明珠广播电视塔", "上海", {"东方明珠电视塔": "东方明珠电视塔位于浦东陆家嘴。"}, "东方明珠电视塔"),
        ("陆家嘴中心", "上海", {"陆家嘴": "陆家嘴是上海金融中心。"}, "陆家嘴"),
        ("宁波博物院", "宁波", {"宁波博物馆": "宁波博物馆是一座综合性博物馆。"}, "宁波博物馆"),
    ]
    for name, city, entries, expected in positives + [
        ("七里山塘景区", "苏州", {"山塘历史街区": "山塘历史街区保留传统水乡风貌。"}, "山塘历史街区"),
        ("平江路", "苏州", {"平江历史街区": "平江历史街区沿河而建。"}, "平江历史街区")]:
        assert match_entry(name, entries, city)[0] == expected, name
    # 防错配：主景点/子景点歧义、不同分馆、整座城墙与复合名都不能硬配。
    assert match_entry("南京城墙台城景区", {"南京城墙": "整座城墙。"}, "南京") is None
    assert match_entry("南京市博物馆", {"朝天宫": "历史建筑群。"}, "南京") is None
    assert match_entry("宁波博物院", {"宁波": "宁波城市介绍。"}, "宁波") is None
    assert match_entry("汉庭酒店(北京站店)", {"汉庭酒店(上海站店)": "别家分店。"}, "北京") is None
    assert match_entry("武侯祠锦里中心", {"武侯祠": "祠堂。", "锦里古街": "街巷。"}, "成都") is None
    assert match_entry("天一阁·月湖", {"天一阁": "藏书楼。", "月湖": "月湖公园。"}, "宁波") is None
    assert match_entry("宽窄巷子·其它街区", {"宽窄巷子": "历史街区。"}, "成都") is None
    assert match_entry("沈氏园", {"沈园": "浙江省文物保护单位。"}, "绍兴")[0] == "沈园"
    city = "| see | 南京博物院 | 1 | 2 | 3 | 4 | - |\n| see | 秋瑾故居 | 1 | 2 | 3 | 4 | 全国重点文物保护单位 |\n"
    src = collect_wiki_sources(["南京博物院", "秋瑾故居"], ["wiki/cities/南京.md"],
        search=lambda *a, **k: {"data": {"results": []}},
        read_pages=lambda paths: {"data": {"pages": [{"meta": {"path": paths[0]}, "content": city}]}})
    assert src["南京博物院"]["content"] == "" and not src["南京博物院"]["sufficient"]
    assert not src["秋瑾故居"]["sufficient"]
    _, report = generate_introductions(["南京博物院", "秋瑾故居"], [], thinking="off", sources=src)
    assert report["entry_without_body"] == ["南京博物院"]
    assert report["insufficient"] == ["南京博物院", "秋瑾故居"]
    assert report["llm_calls"] == 0 and report["generated"] == 0


def test_orchestrator():
    import planning.orchestrator as orch
    ext = {"pois": POIS, "adcode": "310100", "results": [], "legs": [], "external_count": 0}
    orch.llm = lambda *a, **k: {"text": json.dumps({"selected": [{"candidate_id": "动漫馆"},
        {"candidate_id": "老街"}]}), "seconds": 0.1}
    # 零网络：周边搜、核价与补腿一律不落外部。补腿若真发请求，相邻路段会标 missing，
    # 质量检查据此记 local_leg_unmeasured(error) → degraded=true，这是预期的失败信号。
    orch.run_calls = lambda *a, **k: []
    orch.collect_wiki_sources = lambda *a, **k: {}
    marks = []
    plan = run_curated_plan(needs={"destination_city": "上海", "days": 1, "themes": ["动漫"],
                                  "budget_yuan": 500}, question="测试", ext=ext, pages=[],
                            start_date="2026-11-20", thinking="off", quiet=True,
                            max_external=32, mark=marks.append)
    assert plan["days_count"] == 1
    # 零网络时补腿必然缺测，产物要如实报 degraded，而不是假装可执行。
    assert plan["degraded"]
    assert any(i["code"] == "local_leg_unmeasured" for i in plan["quality"]["issues"])
    assert plan["schema_version"] == 2
    assert plan["sources"]["llm_calls"] == 1
    assert all(i["name"] != "虚构点" for i in plan["days"][0]["timeline"])
    assert plan["budget_summary"]["known_total"] > 0


def test_rail_intercity_pricing():
    """城际段 12306 实测：票价/车次/时刻入账，失败降级保留待核实；零网络（run_calls 替身）。"""
    import planning.orchestrator as orch
    from datetime import date, timedelta
    travel = (date.today() + timedelta(days=2)).isoformat()
    ext = {"pois": POIS, "adcode": "310100", "results": [], "legs": [], "external_count": 0}
    saved = (orch.llm, orch.run_calls, orch.collect_wiki_sources)
    rail_payload = {"ok": True, "data": {
        "date": travel, "from": "杭州", "to": "上海", "train": "G7501",
        "depart": "07:15", "arrive": "08:12", "duration": "00:57",
        "from_station": "杭州东", "to_station": "上海虹桥",
        "seat": "O", "seat_label": "二等座", "value": 73,
        "prices": {"二等座": 73, "一等座": 117}, "train_count": 120,
        "presale_note": "预售期内实测"}}
    calls_seen = []

    def fake_calls(calls, quiet):
        calls_seen.extend(calls)
        return [(t, a, rail_payload if t == "get_train_ticket" else {"ok": False, "data": {}})
                for t, a in calls]

    try:
        orch.llm = lambda *a, **k: {"text": json.dumps({"selected": [{"candidate_id": "动漫馆"},
            {"candidate_id": "老街"}]}), "seconds": 0.1}
        orch.run_calls = fake_calls
        orch.collect_wiki_sources = lambda *a, **k: {}
        plan = run_curated_plan(needs={"destination_city": "上海", "origin_city": "杭州",
                                      "days": 1, "intercity": True, "themes": ["动漫"],
                                      "budget_yuan": 500}, question="测试", ext=ext, pages=[],
                                start_date=travel, thinking="off", quiet=True,
                                max_external=32, mark=lambda _: None)
        legs = [i for i in plan["days"][0]["timeline"]
                if i["type"] == "transit" and i.get("path_status") == "cross_city"]
        assert legs, "缺城际段"
        out = next(i for i in legs if i["name"] == "杭州→上海")
        assert out["cost"] == 73 and out["price_source"] == "12306"
        assert out["source"] == "rail_12306" and not out["requires_budget_check"]
        # 排程后真实发到时刻必须保留（旧逻辑把 cross_city 一律抹成 null）。
        assert out["start_time"] == "07:15" and out["end_time"] == "08:12"
        assert "G7501" in out["transport"]
        assert out["price_evidence"]["match_status"] == "matched"
        assert out["price_evidence"]["snippet"] and "二等座" in out["price_evidence"]["snippet"]
        # 返程也发了查询（同日往返），且预算按已知计。
        assert any(t == "get_train_ticket" and a["from_city"] == "上海" for t, a in calls_seen)
        assert "unknown_intercity_price" not in [i["code"] for i in plan["quality"]["issues"]]
        # 失败降级：工具返回 ok=False 时保留待核实，不入账。
        rail_payload["ok"] = False
        rail_payload["error_code"] = "UPSTREAM_OUT_OF_PRESALE"
        plan2 = run_curated_plan(needs={"destination_city": "上海", "origin_city": "杭州",
                                       "days": 1, "intercity": True, "themes": ["动漫"],
                                       "budget_yuan": 500}, question="测试",
                                 ext={**ext, "results": [], "external_count": 0}, pages=[],
                                 start_date=travel, thinking="off", quiet=True,
                                 max_external=32, mark=lambda _: None)
        out2 = next(i for i in plan2["days"][0]["timeline"] if i["name"] == "杭州→上海")
        # model_dump(exclude_none=True)：cost=None 不落键，取 get 判缺省。
        assert out2.get("cost") is None and out2["requires_budget_check"]
        assert out2.get("start_time") is None
    finally:
        orch.llm, orch.run_calls, orch.collect_wiki_sources = saved


def test_requirement_structure_and_preferences():
    points = {
        "西湖": poi("风景名胜", 120.14, 30.25),
        "西湖风景名胜区": poi("风景名胜", 120.141, 30.251),
        "雷峰塔": poi("风景名胜", 120.15, 30.24),
        "北山街": poi("风景名胜", 120.16, 30.26),
    }
    assert not same_place("西湖", "西湖风景名胜区")
    assert same_place("西湖-游客中心", "西湖")
    assert not same_place("西湖-停车场", "雷峰塔-停车场")
    assert len(order_selected(list(points), points, 3, None)["days"]) == 3
    insufficient = order_selected(["西湖", "雷峰塔"], points, 3, None)
    assert len(insufficient["days"]) == 3 and insufficient["thin_days"]
    assert preserve_core_preferences({"themes": ["美食", "景点"]}, "成都三日游，想吃火锅")["themes"][-1] == "火锅"
    restaurants = {
        **points, "普通餐厅": poi("餐饮服务", 120.14, 30.25, 30),
        "近火锅": poi("餐饮服务", 120.15, 30.25, 60),
        "远火锅": poi("餐饮服务", 121.0, 31.0, 60),
    }
    chosen = hospitality_for_day(["西湖", "雷峰塔"], restaurants, km_between,
                                 core_food_preferences=["火锅"])
    assert "火锅" in chosen["lunch"] and "火锅" in chosen["dinner"]
    groups = [{"day": 1, "items": [
        {"name": "西湖", "type": "attraction", "start_time": "09:00", "end_time": "10:30"},
        {"name": "晚间餐厅", "type": "meal", "start_time": "11:40", "end_time": "12:30"},
        {"name": "雷峰塔", "type": "attraction", "start_time": "12:30", "end_time": "14:00"}]}]
    local = {**points, **{k: v for k, v in POIS.items() if k in ("晚间餐厅", "午间餐厅")}}
    repair_opening(groups, local)
    assert groups[0]["items"][1]["name"] == "午间餐厅"
    cap_groups = [{"day": 1, "items": [{"name": f"P{i}", "type": "attraction"} for i in range(13)]}]
    cap_pois = {f"P{i}": poi("风景名胜", 120 + i / 100, 30) for i in range(13)}
    calls, truncated = adjacent_leg_requests(cap_groups, cap_pois, None, "杭州")
    assert len(calls) == 10 and len(truncated) == 2
    fill_transit(cap_groups, [], truncated)
    # fill_transit 把交通段插在停留点之间，所以最后一条是 P12 本身；被截断的相邻对
    # 是末尾两条腿（P10→P11、P11→P12），它们要显式标 missing 而不是被直接拼掉。
    exhausted = [it for it in cap_groups[0]["items"] if it.get("tip") == "leg_budget_exhausted"]
    assert [it["name"] for it in exhausted] == ["P10→P11", "P11→P12"]
    assert all(it["path_status"] == "missing" for it in exhausted)
    from planning.assemble import weather_rows
    ext = {"results": [("get_amap_weather", {}, {"ok": True, "data": {"forecasts": [
        {"reporttime": "2026-12-08", "casts": [{"date": "2026-12-08", "dayweather": "晴",
        "nightweather": "晴", "nighttemp": 1, "daytemp": 8, "daypower": "1", "nightpower": "1"}]}]}})]}
    forecast, note = weather_rows(ext, "2026-12-12", "2026-12-14")
    assert forecast == [] and "未覆盖行程" in note and ext["weather_reference"]["dates"] == ["2026-12-08"]
    from planning.assemble import build_plan_json
    assembled = build_plan_json({"destination_city": "上海", "days": 1}, "测试",
        '{"days":[{"day":1,"items":[{"name":"动漫馆","type":"attraction","source":"amap"}]}]}',
        {"pois": POIS, "results": [], "external_count": 0}, [], "2026-12-12", 0, 0, "off", True)
    assert assembled["requested_days"] == 1 and assembled["quality_basis"] == "stored_requirements"
    missing = build_plan_json({"destination_city": "上海", "days": 1}, "测试",
        '{"days":[{"day":1,"items":[{"name":"动漫馆","type":"attraction","source":"amap"},{"name":"动漫馆→老街","type":"transit","path_status":"missing"},{"name":"老街","type":"attraction","source":"amap"}]}]}',
        {"pois": POIS, "results": [], "external_count": 0}, [], "2026-12-12", 0, 0, "off", True)
    assert missing["days"][0]["timeline"][1]["path_status"] == "missing"


def test_introductions_and_schedule():
    from planning.introductions import collect_wiki_sources, generate_introductions, match_entry
    city = "| see | 台城 | 1 | 2 | 3 | 4 | 台城位于玄武湖南岸，是南京古城墙保存较完整的一段，可以登城观赏湖光山色。 |\n"
    assert match_entry("南京城墙台城景区", {"台城": "台城位于玄武湖南岸。"})
    assert match_entry("南京城墙台城景区", {"南京城墙": "整座城墙。"}) is None
    assert match_entry("南京市博物馆", {"朝天宫": "历史建筑群。"}) is None
    def search(name, limit=5):
        return {"data": {"results": []}}
    def read(paths):
        return {"data": {"pages": [{"meta": {"path": paths[0]}, "content": city}]}}
    src = collect_wiki_sources(["台城"], ["wiki/cities/南京.md"], search=search, read_pages=read)
    assert src["台城"]["path"] == "wiki/cities/南京.md"
    intro, report = generate_introductions(["台城"], [], thinking="off", sources=src,
        llm_call=lambda *a, **k: {"text": '{"introductions":[{"name":"台城","text":"看城墙与湖景。"}]}'})
    assert intro == {"台城": "看城墙与湖景。"} and report["llm_calls"] == 1
    empty, report = generate_introductions(["未知景点"], [], thinking="off", sources={})
    assert not empty and report["llm_calls"] == 0
    failed, report = generate_introductions(["台城"], [], thinking="off", sources=src,
        llm_call=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("模型不可用")))
    assert not failed and report["llm_calls"] == 1 and "warning" in report
    # 城际段（path_status=cross_city）不排时刻，留 None；本地首段按 09:00 起排。
    day = {"day": 1, "items": [{"name": "杭州→南京", "type": "transit", "path_status": "cross_city"},
           {"name": "景点", "type": "attraction"}, {"name": "午餐", "type": "meal"},
           {"name": "晚餐", "type": "meal"}]}
    schedule_day(day, [])
    assert day["items"][0].get("start_time") is None and day["items"][0].get("end_time") is None
    assert day["items"][1]["start_time"] == "09:00"
    assert day["items"][2]["start_time"] == "11:30" and day["items"][3]["start_time"] == "17:00"


if __name__ == "__main__":
    test_selection()
    test_orchestrator()
    test_orchestrator_with_introductions()
    test_cross_city_matching()
    test_requirement_structure_and_preferences()
    test_introductions_and_schedule()
    test_rail_intercity_pricing()
    print("7 组策展与景点介绍测试通过")
