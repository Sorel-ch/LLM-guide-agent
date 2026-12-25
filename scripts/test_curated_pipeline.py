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
    selected, _notes = hospitality_for_day(["动漫馆", "老街"], POIS, km_between)
    assert selected["hotel"] == "酒店" and selected["lunch"] != selected["dinner"]
    groups = [{"day": 1, "items": [{"name": "老街", "type": "meal", "start_time": "10:00", "end_time": "11:00"},
        {"name": "晚间餐厅", "type": "attraction", "start_time": "11:40", "end_time": "12:30"}]}]
    assert correct_item_types(groups, POIS)
    assert repair_opening(groups, POIS)
    assert groups[0]["items"][0]["type"] == "meal"  # 特色街区可以是合理餐点，不能一刀切。
    assert groups[0]["items"][1]["name"] == "午间餐厅"
    # 草稿里的餐次同样钳制（午餐 11:30 起、晚餐 17:00 起）：不钳的话晚餐排在午休段，
    # "午休到 17:00"的正餐店会被判营业冲突，被换成全城唯一全天营业又没用过的一家。
    from planning.experts import deterministic_day_items
    table = {**POIS, "正餐馆": poi("餐饮服务", 121.012, 31.012, 80, "11:00-14:00,16:30-20:30")}
    draft = deterministic_day_items({"day": 1}, ["动漫馆", "老街"], table,
                                    {"lunch": "午间餐厅", "dinner": "正餐馆", "hotel": None},
                                    False, True, True, arrival={"start": 9 * 60 + 56, "lunch_first": False})
    assert [(i["name"], i["start_time"], i["end_time"]) for i in draft] == [
        ("动漫馆", "09:56", "11:26"), ("午间餐厅", "11:30", "12:30"), ("老街", "12:30", "14:00"),
        ("正餐馆", "17:00", "18:00")]
    assert repair_opening([{"day": 1, "items": draft}], table) == []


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


STATION = {"上海站": {"type": "交通设施服务;火车站;火车站", "typecode": "150100", "lon": "121.002",
                     "lat": "30.996", "coord": "121.002,30.996", "adcode": "310100"}}


def station(lon, lat):
    return {**STATION["上海站"], "typecode": "150200", "lon": str(lon), "lat": str(lat),
            "coord": f"{lon},{lat}"}

RAIL_NEEDS = {"destination_city": "上海", "origin_city": "杭州", "days": 1,
              "intercity": True, "themes": ["动漫"], "budget_yuan": 500}


def _option(code, depart, arrive, board="杭州东", alight="上海"):
    return {"code": code, "depart": depart, "arrive": arrive, "duration": "01:00",
            "board_station": board, "alight_station": alight}


def _ticket(train, depart, arrive, board, alight, value):
    return {"ok": True, "data": {
        "date": "2026-12-25", "from": board, "to": alight, "train": train,
        "depart": depart, "arrive": arrive, "duration": "01:00",
        "board_station": board, "alight_station": alight, "seat": "O",
        "seat_label": "二等座", "value": value, "prices": {"二等座": value, "一等座": value + 40},
        "train_count": 37, "options": [], "presale_note": "预售期内实测"}}


def _leg(seconds):
    return {"ok": True, "data": {"route": {"paths": [{"cost": {"duration": seconds}}]}}}


def _rail_fakes(options, priced, calls_seen, legs):
    """外部执行替身：12306 候选查询按 from_city 取、定价查询按 train 取；接驳腿按两端坐标给秒数，
    其余本地腿一律 12 分钟，别的工具一律失败。"""
    def run(calls, quiet=None):
        calls_seen.extend(calls)
        out = []
        for tool, args in calls:
            if tool == "get_train_ticket":
                payload = ({"ok": True, "data": options[args["from_city"]]}
                           if args.get("options_only") else priced[args["train"]])
                out.append((tool, args, payload))
            elif tool == "get_amap_direction":
                out.append((tool, args, _leg(legs.get((args["origin"], args["destination"]), 720))))
            else:
                out.append((tool, args, {"ok": False, "data": {}}))
        return out
    return run


def _run_intercity(needs, ledger, run):
    import planning.orchestrator as orch
    from datetime import date, timedelta
    saved = (orch.llm, orch.run_calls, orch.collect_wiki_sources)
    try:
        orch.llm = lambda *a, **k: {"text": json.dumps({"selected": [
            {"candidate_id": "动漫馆"}, {"candidate_id": "老街"}]}), "seconds": 0.1}
        orch.run_calls = run
        orch.collect_wiki_sources = lambda *a, **k: {}
        ext = {"pois": dict(ledger), "adcode": "310100", "results": [], "legs": [], "external_count": 0}
        return run_curated_plan(needs=needs, question="测试", ext=ext, pages=[],
                                start_date=(date.today() + timedelta(days=2)).isoformat(),
                                thinking="off", quiet=True, max_external=32, mark=lambda _: None)
    finally:
        orch.llm, orch.run_calls, orch.collect_wiki_sources = saved


def test_rail_intercity_pricing():
    """城际段由 12306 真实时刻驱动：去程按"最早能开始游览"选班并锚定首日，返程按末日真实排程选班；
    票价/车次/时刻入账，车站接驳是实测腿。零网络（run_calls 替身）。"""
    # 两家餐厅都按全天营业算：这组测的是城际排程，不掺营业替换（晚间餐厅 16:00 才开门）。
    ledger = {**POIS, "晚间餐厅": {**POIS["晚间餐厅"], "opentime": "09:00-24:00"}, **STATION}
    calls = []
    options = {"杭州": {"options": [
        _option("G7503", "08:40", "09:30", "杭州西", "上海"),      # 到得晚：09:54 才能开始
        _option("G7502", "06:30", "07:20", "杭州东", "上海虹桥"),  # 下车站换不出坐标，不参与比较
        _option("G7501", "07:15", "08:12", "杭州东", "上海")]},    # 接驳 24 分钟，09:00 开始
        "上海": {"options": [_option("G7510", "19:10", "20:05", "上海", "杭州东"),
                             _option("G7509", "18:20", "19:15", "上海", "杭州东")]}}
    priced = {"G7501": _ticket("G7501", "07:15", "08:12", "杭州东", "上海", 73),
              "G7510": _ticket("G7510", "19:10", "20:05", "上海", "杭州东", 78)}
    legs = {("121.002,30.996", "121.0,31.0"): 1440,      # 上海站→动漫馆：24 分钟
            ("121.012,31.012", "121.002,30.996"): 900}   # 午间餐厅→上海站：15 分钟
    plan = _run_intercity(RAIL_NEEDS, ledger, _rail_fakes(options, priced, calls, legs))
    rows = plan["days"][0]["timeline"]
    names = [r["name"] for r in rows]
    assert names[:3] == ["杭州→上海", "上海站→动漫馆", "动漫馆"], names
    assert names[-3:] == ["午间餐厅", "午间餐厅→上海站", "上海→杭州"], names
    out, back = rows[0], rows[-1]
    assert out["cost"] == 73 and out["price_source"] == "12306" and not out["requires_budget_check"]
    assert out["start_time"] == "07:15" and out["end_time"] == "08:12" and out["verified"]
    assert out["source"] == "rail_12306" and "G7501 杭州东→上海 07:15–08:12" in out["transport"]
    assert out["price_evidence"]["match_status"] == "matched"
    assert "二等座" in out["price_evidence"]["snippet"]
    # 到站接驳是实测腿：到得早在车站等到 08:36 再走，首个景点仍不早于 09:00。
    assert (rows[1]["start_time"], rows[1]["end_time"], rows[1]["path_status"]) == ("08:36", "09:00", "measured")
    assert rows[2]["start_time"] == "09:00"
    # 返程：末日先按实测腿预排（晚餐 18:00 结束）再查"之后"的班次；赴站 15 分钟实测，
    # 18:20 那班只剩 5 分钟余量被跳过，选 19:10 的 G7510。
    assert (back["start_time"], back["end_time"], back["cost"]) == ("19:10", "20:05", 78)
    assert (rows[-2]["start_time"], rows[-2]["end_time"]) == ("18:00", "18:15")
    info = plan["sources"]["rail"]
    assert info["outbound"]["train"] == "G7501" and info["outbound"]["transfer_minutes"] == 24
    assert info["outbound"]["start"] == "09:00"
    assert [c["train"] for c in info["outbound"]["candidates"]] == ["G7501", "G7503"]
    assert info["return"]["train"] == "G7510" and info["return"]["feasible"]
    assert info["return"]["activity_end"] == "18:00" and info["return"]["depart_after"] == "19:00"
    # 两班都按"具体车站 + 车次"定价；返程候选查询带 depart_after。
    priced_calls = [a for t, a in calls if t == "get_train_ticket" and a.get("train")]
    assert [(a["from_city"], a["to_city"], a["train"]) for a in priced_calls] == [
        ("杭州东", "上海", "G7501"), ("上海", "杭州东", "G7510")]
    assert any(t == "get_train_ticket" and a.get("depart_after") == "19:00" for t, a in calls)
    codes = {i["code"] for i in plan["quality"]["issues"]}
    assert not codes & {"return_transfer_tight", "intercity_schedule_unverified",
                        "local_leg_unmeasured", "unknown_intercity_price"}
    assert not plan["degraded"]
    assert plan["budget_summary"]["categories"]["intercity_transport"]["known_subtotal"] == 151
    # 到得晚：13:54 才能开始游览，先吃饭；第二站要游到 18:11 以后，排不下就挪走。
    late = {"杭州": {"options": [_option("G7666", "12:30", "13:30")]}, "上海": options["上海"]}
    plan = _run_intercity(RAIL_NEEDS, ledger, _rail_fakes(
        late, {**priced, "G7666": _ticket("G7666", "12:30", "13:30", "杭州东", "上海", 73)}, calls, legs))
    rows = plan["days"][0]["timeline"]
    names = [r["name"] for r in rows]
    out = plan["sources"]["rail"]["outbound"]
    assert out["start"] == "13:54" and out["kept"] == ["动漫馆"] and out["dropped"] == ["老街"]
    assert out["spare"] == ["老街"] and plan["sources"]["routing"]["spare"] == ["老街"]
    assert plan["sources"]["routing"]["thin_days"] == [1] and plan["days"][0]["sights"] == 1
    assert names[:4] == ["杭州→上海", "上海站→晚间餐厅", "晚间餐厅", "晚间餐厅→动漫馆"], names
    assert (rows[1]["start_time"], rows[1]["end_time"]) == ("13:30", "13:42")
    assert (rows[2]["start_time"], rows[2]["end_time"]) == ("13:42", "14:42")
    assert (rows[4]["name"], rows[4]["start_time"], rows[4]["end_time"]) == ("动漫馆", "14:54", "16:48")
    # 晚餐 17:00 才开饭：等餐的空档先补给前一个景点（至多 60 分钟），这里动漫馆多游 24 分钟，
    # 它后面的交通段起点跟着后移，不留"腿比景点先出发"的倒挂。
    dinner = next(r for r in rows if r["type"] == "meal" and r["start_time"] == "17:00")
    assert "前一站延长游览 24 分钟" in dinner["tip"]
    leg_after = rows[rows.index(rows[4]) + 1]
    assert leg_after["start_time"] == rows[4]["end_time"]
    assert not any(i["code"] == "time_overlap" for i in plan["quality"]["issues"])
    assert any("13:54 才能开始游览：首日只排得下 1 个景点" in w for w in plan["sources"]["curation_warnings"])
    assert any("首日到达较晚" in w for w in plan["sources"]["curation_warnings"])
    # 一班都赶不上：赴站 15 分钟 18:15 到，18:20 发车只剩 5 分钟进站，记 warning 并如实选它；
    # 赴站要 30 分钟时班次早于抵达车站，记 error、行内提示，方案降级。
    tight = {"杭州": options["杭州"], "上海": {"options": [_option("G7509", "18:20", "19:15", "上海", "杭州东")]}}
    priced["G7509"] = _ticket("G7509", "18:20", "19:15", "上海", "杭州东", 78)
    plan = _run_intercity(RAIL_NEEDS, ledger, _rail_fakes(tight, priced, calls, legs))
    tight_issues = [i for i in plan["quality"]["issues"] if i["code"] == "return_transfer_tight"]
    assert plan["sources"]["rail"]["return"]["feasible"] is False and plan["sources"]["rail"]["return"]["slack"] == 5
    assert len(tight_issues) == 1 and tight_issues[0]["severity"] == "warning" and not plan["degraded"]
    far = {**legs, ("121.012,31.012", "121.002,30.996"): 1800}
    plan = _run_intercity(RAIL_NEEDS, ledger, _rail_fakes(tight, priced, calls, far))
    assert plan["sources"]["rail"]["return"]["slack"] == -10 and plan["degraded"]
    assert "早于可赴站时刻" in plan["days"][0]["timeline"][-1]["tip"]
    # 失败降级：12306 不可用时班次与时刻保持待核实，首日照旧 09:00 起排，两条城际行都报出来。
    def down(sent, quiet):
        calls.extend(sent)
        return [(t, a, {"ok": False, "data": {}}) for t, a in sent]
    plan = _run_intercity(RAIL_NEEDS, ledger, down)
    rows = plan["days"][0]["timeline"]
    rail_rows = [r for r in rows if r.get("path_status") == "cross_city"]
    # model_dump(exclude_none=True)：cost=None 不落键，取 get 判缺省。
    assert [r["name"] for r in rail_rows] == ["杭州→上海", "上海→杭州"]
    assert all(r.get("start_time") is None and r.get("cost") is None and r["requires_budget_check"]
               for r in rail_rows)
    assert rail_rows[0]["source"] == "none"      # 没选上班次就不冒充 12306
    assert next(r for r in rows if r["type"] == "attraction")["start_time"] == "09:00"
    assert not any(r["type"] == "transit" and r["name"].endswith("→上海站") for r in rows)
    codes = [i["code"] for i in plan["quality"]["issues"]]
    assert codes.count("intercity_schedule_unverified") == 2
    assert plan["sources"]["rail"]["outbound"]["status"] == plan["sources"]["rail"]["return"]["status"] == "unverified"
    assert any("未取得去程的 12306 实测班次" in w for w in plan["sources"]["curation_warnings"])


def test_rail_selection_rules():
    """选班用到的纯函数，零网络：12306 行解析（上/下车站是乘车区间两端）、默认班次不挑到县级站的、
    到站判定与到达日裁剪。"""
    from planning import rail
    from planning.runtime import travel_mcp
    code_map = {"HGH": "杭州西", "SHZ": "盛泽", "CSH": "常熟", "OHH": "苏州南", "OZH": "苏州北"}

    def row(code, board, alight, depart, arrive, segment):
        # f[4]/f[5] 是列车始发/终到，f[6]/f[7] 才是这一段的上/下车站。
        f = [""] * 40
        f[2], f[3], f[4], f[5] = "24000" + code + "00", code, "AOH", "SHH"
        f[6], f[7], f[8], f[9], f[10] = board, alight, depart, arrive, "02:13"
        f[16], f[17], f[35] = segment[0], segment[1], "OM9"
        return "|".join(f)

    # 2026-12-19 实测（杭州→苏州）：同一班 G3272 按乘车区间拆成两行，07:42 到盛泽、09:18 到常熟。
    trains = travel_mcp._rail_parse_rows([
        row("G3272", "HGH", "SHZ", "07:05", "07:42", ("01", "05")),
        row("G3272", "HGH", "CSH", "07:05", "09:18", ("01", "11")),
        row("C3672", "HGH", "OHH", "06:55", "07:38", ("01", "07")),
        row("C3062", "HGH", "OHH", "07:18", "08:02", ("01", "07")),
        row("G1866", "HGH", "OZH", "07:27", "09:02", ("01", "09"))], code_map)
    assert len(trains) == 5
    assert (trains[1]["board_station"], trains[1]["alight_station"]) == ("杭州西", "常熟")
    assert (trains[1]["from_station_no"], trains[1]["to_station_no"]) == ("01", "11")  # 定价跟着乘车区间走
    cand, pick, options = travel_mcp._rail_pick(trains, alight_city="苏州")
    # 按发车先后挑首班会挑到 G3272（下车站是常熟，离市区几十公里）；默认班次只认城市名开头的站。
    assert pick["code"] == "C3062" and pick["alight_station"] == "苏州南"
    assert "C3672" not in [t["code"] for t in cand]    # 06:55 早于默认的 07:00–10:00 窗口
    assert [(o["board_station"], o["alight_station"]) for o in options] == [
        ("杭州西", "盛泽"), ("杭州西", "常熟"), ("杭州西", "苏州南"), ("杭州西", "苏州北")]
    _, pick, options = travel_mcp._rail_pick(trains, depart_after="07:10", alight_city="苏州")
    assert pick["code"] == "C3062" and len(options) == 2
    _, pick, options = travel_mcp._rail_pick(trains, depart_after="12:00", alight_city="苏州")
    assert pick["code"] == "G1866" and len(options) == 1       # 没有更晚的班次：当天末班
    _, pick, options = travel_mcp._rail_pick(trains, train="g3272", alight_city="苏州")
    assert pick["alight_station"] == "盛泽" and len(options) == 2    # 指定车次：只在该车里取
    many = [{"code": f"G{i:04d}", "depart": f"07:{i:02d}", "arrive": "09:00", "duration": "02:00",
             "board_station": "杭州西", "alight_station": "苏州"} for i in range(6)]
    assert len(travel_mcp._rail_pick(many)[2]) == travel_mcp.RAIL_OPTIONS_PER_PAIR
    # 指定车次定价只认"这个上车站 → 这个下车站"那一段：2026-12-19 实测杭州东→苏州 查 G7372，
    # 头一行 09:50 到苏州园区（¥124），到苏州站是 10:03；对不上车站才退回头一行。
    pair = [{"code": "G7372", "depart": "08:09", "arrive": "09:50", "duration": "01:41",
             "board_station": "杭州东", "alight_station": "苏州园区"},
            {"code": "G7372", "depart": "08:09", "arrive": "10:03", "duration": "01:54",
             "board_station": "杭州东", "alight_station": "苏州"}]
    exact = lambda to, frm="杭州东": travel_mcp._rail_pick(pair, train="G7372", alight_city=to,
                                                         board_city=frm)[1]["arrive"]
    assert exact("苏州") == "10:03" and exact("苏州园区") == "09:50"
    assert exact("苏州", "杭州西") == "09:50" and exact("杭州北") == "09:50"
    assert rail.station_in_ledger("苏州南", {"苏州南站": {"coord": "1,1"}}) == "苏州南站"
    assert rail.station_in_ledger("苏州", {"苏州火车站": {"coord": "1,1"}}) == "苏州火车站"
    # 停车场、进出站口不能当车站；站名条目没有坐标也不认。
    assert rail.station_in_ledger("苏州南", {"苏州南站-停车场": {"coord": "1,1"}, "苏州南": {}}) is None
    assert rail.est_minutes(1.0) == 17 and rail.est_minutes(1.47) == 24 and rail.est_minutes(6.0) == 50
    assert rail.arrival_shape(9 * 60) == {"lunch": True, "lunch_first": False, "dinner": True}
    assert rail.arrival_shape(13 * 60 + 54) == {"lunch": True, "lunch_first": True, "dinner": True}
    assert rail.arrival_shape(14 * 60) == {"lunch": False, "lunch_first": False, "dinner": True}
    assert rail.arrival_shape(20 * 60) == {"lunch": False, "lunch_first": False, "dinner": False}
    line = {"A": poi("风景名胜", 121.0, 31.0), "B": poi("风景名胜", 121.01, 31.0),
            "C": poi("风景名胜", 121.02, 31.0)}
    assert rail.arrival_day_fit(["A", "B", "C"], line, 9 * 60) == (["A", "B", "C"], [])
    # 13:54 到：先吃饭，14:54 才开始，第二站要游到 18:00 之后——排不下；必去点例外。
    assert rail.arrival_day_fit(["A", "B", "C"], line, 13 * 60 + 54) == (["A"], ["B", "C"])
    assert rail.arrival_day_fit(["A", "B", "C"], line, 13 * 60 + 54, ["B"]) == (["A", "B"], ["C"])


def test_rail_day_shaping():
    """去程换首日、裁到达日并挪位；接驳腿进时间线的排程；返程余量的审计口径。零网络。"""
    from planning import rail
    from planning.audit import audit_plan
    from planning.schedule import hhmm, schedule_day
    ledger = {**POIS, "西湖": poi("风景名胜", 120.13, 30.25), "雷峰塔": poi("风景名胜", 120.15, 30.24),
              "东方明珠": poi("风景名胜", 121.0, 31.0), "豫园": poi("风景名胜", 121.02, 31.02),
              **STATION}
    seen = []
    # 分天自西向东：第 1 天原是西湖一片；到站离东方明珠最近，首日换成第 2 天那一片。
    suggestion = order_selected(["西湖", "雷峰塔", "东方明珠", "豫园"], ledger, 2, "310100")
    assert "西湖" in suggestion["days"][0]["names"]
    # 按"最早能开始游览"选班：07:00 那班到得最早，但下车站的接驳没测到，别的站测到了就不拿它硬估；
    # 07:30 那班到虹桥，赴景点要 120 分钟；08:00 那班 09:30 到上海站，接驳 12 分钟，反而最先开始。
    far = {**ledger, "上海虹桥站": station(121.2, 31.2), "上海南站": station(121.0, 30.9)}
    races = {"杭州": {"options": [
        _option("G7", "07:00", "07:40", "杭州东", "上海南"),
        _option("G9", "07:30", "08:10", "杭州东", "上海虹桥"),
        _option("G1", "08:00", "09:30", "杭州东", "上海")]}}

    def race_run(sent, quiet=None, fail_all=False):
        seen.extend(sent)
        out = []
        for t, a in sent:
            if t == "get_train_ticket":
                out.append((t, a, {"ok": True, "data": races[a["from_city"]]}))
            elif fail_all or a["origin"] == "121.0,30.9":        # 到上海南站的接驳测不到
                out.append((t, a, {"ok": False, "data": {}}))
            else:
                out.append((t, a, _leg(7200 if a["origin"] == "121.2,31.2" else 720)))
        return out
    ext = {"pois": far, "results": [], "adcode": "310100", "legs": [], "external_count": 0}
    out = rail.plan_outbound(suggestion, ext, RAIL_NEEDS, "2026-12-25", race_run)
    assert out["train"] == "G1" and out["day_swapped"] == 2
    assert out["hub"] == "上海站" and out["first_stop"] == "东方明珠"
    assert out["status"] == "measured" and out["transfer_minutes"] == 12 and out["start"] == "09:42"
    assert [(c["train"], c["transfer_minutes"]) for c in out["candidates"]] == [("G1", 12), ("G9", 120)]
    assert suggestion["days"][0]["names"] == ["东方明珠", "豫园"] and suggestion["days"][0]["day"] == 1
    assert set(suggestion["days"][1]["names"]) == {"西湖", "雷峰塔"} and suggestion["days"][1]["day"] == 2
    assert [t for t, a in seen][:2] == ["get_train_ticket", "get_amap_direction"]
    assert rail.notes(out) == ["去程到 上海，首日改排离到站最近的东方明珠 一片（原第 2 天）"]
    # 接驳一班都没测到：全体按固定余量估，并列取晚发车的，状态如实写 estimated。
    suggestion = order_selected(["西湖", "雷峰塔", "东方明珠", "豫园"], ledger, 2, "310100")
    out = rail.plan_outbound(suggestion, {**ext, "results": []}, RAIL_NEEDS, "2026-12-25",
                             lambda sent: race_run(sent, fail_all=True))
    assert out["train"] == "G9" and out["status"] == "estimated" and out["transfer_minutes"] is None
    assert out["start"] == "09:00" and any("按 30 分钟估算" in w for w in rail.notes(out))
    # 台账里没有的车站补火车站类检索（150200 是火车站，150100 是机场）；只收车站本体。
    seen.clear()
    pois = {}
    def station_search(sent, quiet=None):
        seen.extend(sent)
        return [("get_amap_poi_search", a, {"ok": True, "data": {"pois": [
            {"name": a["keywords"], "location": "120.711549,31.341215", "typecode": "150200", "adcode": "320500"},
            {"name": a["keywords"] + "(进站口)", "location": "120.710567,31.341312",
             "typecode": "150202", "adcode": "320500"}]}}) for _t, a in sent]
    assert rail._resolve_stations(["苏州园区"], pois, "苏州", {"results": []}, station_search) == {
        "苏州园区": "苏州园区站"}
    assert list(pois) == ["苏州园区站"]
    assert seen == [("get_amap_poi_search", {"keywords": "苏州园区站", "city": "苏州", "types": "150200",
                                            "offset": 3, "show_fields": "business,photos"})]
    # 市区站优先：候选里的苏州站、苏州北站台账已有，就不再把检索名额花在常熟、盛泽上（县级站离景点
    # 几十公里，实测接驳轮不到）。市区站凑不够三个要实测的站时才轮到它们。
    seen.clear()
    pois = {"苏州站": station(120.611, 31.330), "苏州北站": station(120.644, 31.422)}
    resolved = rail._resolve_stations(["常熟", "盛泽", "苏州南", "苏州北", "苏州园区", "苏州"], pois, "苏州",
                                      {"results": []}, station_search)
    assert resolved == {"苏州南": "苏州南站", "苏州北": "苏州北站", "苏州园区": "苏州园区站", "苏州": "苏州站"}
    assert [a["keywords"] for _t, a in seen] == ["苏州南站", "苏州园区站"]
    seen.clear()
    assert rail._resolve_stations(["常熟", "苏州南"], {}, "苏州", {"results": []}, station_search) == {
        "常熟": "常熟站", "苏州南": "苏州南站"}
    assert [a["keywords"] for _t, a in seen] == ["苏州南站", "常熟站"]
    # 返程那一步：台账里已经有四个市区的火车站，候选里的太仓南、张家港、盛泽就不再查了。
    seen.clear()
    pois = {name: station(120.6, 31.3) for name in ("苏州站", "苏州北站", "苏州园区站", "苏州南站")}
    assert rail._resolve_stations(["太仓南", "张家港", "苏州", "盛泽", "苏州南"], pois, "苏州",
                                  {"results": []}, station_search) == {"苏州": "苏州站", "苏州南": "苏州南站"}
    assert seen == []
    # 到得晚：首日只留得下 1 个；路径从东方明珠起步是"外滩→豫园"，裁下的外滩挪进还有空位的第 2 天，
    # 第 2 天满了，再裁下的豫园进备选。
    near = {**ledger, "外滩": poi("风景名胜", 121.02, 31.01), "南京路": poi("风景名胜", 121.0, 31.02),
            "人民广场": poi("风景名胜", 121.0, 31.03)}
    suggestion = {"days": [{"day": 1, "names": ["东方明珠", "豫园", "外滩"], "km": 0},
                           {"day": 2, "names": ["南京路", "人民广场"], "km": 0}], "spare": []}
    ext = {"pois": near, "results": [], "adcode": "310100", "legs": [], "external_count": 0}
    out = rail.plan_outbound(suggestion, ext, RAIL_NEEDS, "2026-12-25",
                             _rail_fakes({"杭州": {"options": [_option("G2", "12:30", "13:30")]}}, {}, seen, {}))
    assert out["start"] == "13:42" and out["kept"] == ["东方明珠"] and out["dropped"] == ["外滩", "豫园"]
    assert out["moved"] == [{"name": "外滩", "day": 2}] and out["spare"] == ["豫园"]
    assert suggestion["days"][0]["names"] == ["东方明珠"]
    assert len(suggestion["days"][1]["names"]) == 3 and "外滩" in suggestion["days"][1]["names"]
    assert suggestion["spare"] == ["豫园"] and suggestion["thin_days"] == [1]
    assert suggestion["insufficient_days"] == [
        {"day": 1, "available": 1, "minimum": 2, "reason": "late_arrival"}]
    assert any("外滩挪到第 2 天" in w and "豫园列为备选" in w for w in rail.notes(out))
    # 接驳腿是普通交通段：到站行之后、首条本地条目之前；末站→上车站在返程行之前。
    legs = [{"a": "上海站", "b": "动漫馆", "a_coord": "121.002,30.996", "b_coord": "121.0,31.0",
             "minutes": 24, "mode": "transit", "fee": None},
            {"a": "晚间餐厅", "b": "上海站", "a_coord": "121.011,31.011", "b_coord": "121.002,30.996",
             "minutes": 15, "mode": "walking", "fee": None}]
    day = {"day": 1, "items": [
        {"name": "杭州→上海", "type": "transit", "path_status": "cross_city",
         "start_time": "07:15", "end_time": "08:12"},
        {"name": "动漫馆", "type": "attraction"}, {"name": "晚间餐厅", "type": "meal", "slot": "dinner"},
        {"name": "上海→杭州", "type": "transit", "path_status": "cross_city",
         "start_time": "17:30", "end_time": "18:20"}]}
    fill_transit([day], legs, [], hub_in=rail.hub_leg(1, "上海站", "动漫馆", ledger),
                 hub_out=rail.hub_leg(1, "晚间餐厅", "上海站", ledger))
    schedule_day(day, legs)
    items = day["items"]
    assert [i["name"] for i in items] == ["杭州→上海", "上海站→动漫馆", "动漫馆", "动漫馆→晚间餐厅",
                                         "晚间餐厅", "晚间餐厅→上海站", "上海→杭州"]
    # 到得早在车站等到 08:36 再走（接驳 24 分钟），首个景点仍是 09:00。
    assert (items[1]["start_time"], items[1]["end_time"]) == ("08:36", "09:00")
    assert (items[2]["start_time"], items[2]["end_time"]) == ("09:00", "10:30")
    assert (items[4]["start_time"], items[4]["end_time"]) == ("17:00", "18:00")
    assert (items[5]["start_time"], items[5]["end_time"]) == ("18:00", "18:15")
    # 17:30 的班次早于 18:15 抵达车站：行内明说赶不上。
    assert "早于可赴站时刻" in items[6]["tip"]
    # 接驳没测到时才退回固定余量，并在到达行上说明这是估算。
    late = {"day": 1, "items": [
        {"name": "杭州→上海", "type": "transit", "path_status": "cross_city",
         "start_time": "12:30", "end_time": "13:30"},
        {"name": "晚间餐厅", "type": "meal", "slot": "lunch"}, {"name": "动漫馆", "type": "attraction"}]}
    schedule_day(late, [])
    assert (late["items"][1]["start_time"], late["items"][1]["end_time"]) == ("14:00", "15:00")
    assert "按 30 分钟估算" in late["items"][0]["tip"]

    def return_issues(depart, rail_scheduled=True):
        """depart=None 表示返程行没有时刻。赴站腿 18:15 结束，进站余量 30 分钟。"""
        reach = 18 * 60 + 15
        raw = {"plan_id": "p", "destination": "上海", "days_count": 1,
               "days": [{"day": 1, "sights": 2, "timeline": [
                   {"type": "meal", "name": "晚间餐厅", "start_time": "17:00", "end_time": "18:00"},
                   {"type": "transit", "name": "晚间餐厅→上海站", "path_status": "measured",
                    "start_time": "18:00", "end_time": "18:15"},
                   {"type": "transit", "name": "上海→杭州", "path_status": "cross_city",
                    "start_time": None if depart is None else hhmm(reach + depart), "end_time": "20:00"}]}],
               "sources": {"rail": {"outbound": {}}} if rail_scheduled else {}}
        return {i["code"]: i["severity"] for i in audit_plan(raw)["issues"] if i["code"] in (
            "return_transfer_tight", "intercity_schedule_unverified")}
    assert return_issues(30) == {}
    assert return_issues(5) == {"return_transfer_tight": "warning"}
    assert return_issues(-10) == {"return_transfer_tight": "error"}
    # 没排上班次的城际行：curated（留有 sources.rail）要报出来；legacy 的城际段只是信息条。
    assert return_issues(None) == {"intercity_schedule_unverified": "warning"}
    assert return_issues(None, rail_scheduled=False) == {}
    assert return_issues(5, rail_scheduled=False) == {"return_transfer_tight": "warning"}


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
    chosen, _ = hospitality_for_day(["西湖", "雷峰塔"], restaurants, km_between,
                                    core_food_preferences=["火锅"])
    # 同一个核心词每天最多优先一顿（成都实测六顿全是火锅）：午餐优先了火锅，
    # 晚餐不再拿它当排序依据，选离动线近的普通餐厅。
    assert "火锅" in chosen["lunch"] and chosen["dinner"] == "普通餐厅"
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
    # 三日题（2/3/2 个景点，每天两餐，非末日再住一晚）有 12 对相邻路段：固定上限 10 必截两条
    # （12-08 杭州实测截的就是末日的两条）；上限随天数走之后一条不截。
    names3 = ["景A", "午1", "景B", "晚1", "住1", "景C", "午2", "景D", "景E", "晚2", "住2", "景F", "午3", "景G", "晚3"]
    table3 = {n: poi("风景名胜", 121.0 + i / 100, 31.0) for i, n in enumerate(names3)}
    three = [{"day": day_no, "items": [{"name": n, "type": "attraction"} for n in names3[lo:hi]]}
             for day_no, lo, hi in ((1, 0, 5), (2, 5, 11), (3, 11, 15))]
    calls, truncated = adjacent_leg_requests(three, table3, None, "杭州")
    assert len(calls) == 12 and truncated == []
    assert len(adjacent_leg_requests(three, table3, None, "杭州", cap=10)[1]) == 2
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


def test_wiki_sights_read_full_city_page():
    """取词读城市页全文：景点表排在维基百科长文后面，注入块里看不到（2026-12-19 四城取词全空）。"""
    import planning.external as ext_mod
    from planning.external import gather_external, plan_wave1
    from planning.wikilib import wiki_sights
    prose = "## 背景\n" + "苏州市位于江苏省东南部。" * 400      # 远超首屏注入的约 4200 字
    table = ("| see | 苏州北站 | 缺 | - | - | - | 苏州北站是京沪高速铁路上的车站。 |\n"
             "| see | 虎丘 | - | - | - | - | 虎丘有斜塔。 |\n"
             "| buy | 观前街 | 缺 | - | - | - | - |\n"
             "| do | 苏州博物馆 | 缺 | - | - | - | 该馆位于拙政园西侧。 |\n")
    bundle = f"### wiki/cities/苏州.md（city，valid_until=2027-01-01）\n{prose[:4200]}\n"
    full = lambda paths: {"data": {"pages": [{"meta": {"path": paths[0]}, "content": prose + table}]}}
    missing = lambda paths: {"data": {"pages": [
        {"meta": {"path": paths[0], "error": "NOT_FOUND"}, "content": ""}]}}
    needs = {"destination_city": "苏州"}
    # 车站行不取词（站名有专门检索）；注入块里一行表都看不到，照样从全文取到。
    assert wiki_sights(bundle, needs, 5, read_pages=full) == ["虎丘", "苏州博物馆"]
    # 库里没有这一页才退回注入块：块被截断，取不到；块里有表就能取到。
    assert wiki_sights(bundle, needs, 5, read_pages=missing) == []
    short = f"### wiki/cities/苏州.md（city）\n{table}"
    assert wiki_sights(short, needs, 5, read_pages=missing) == ["虎丘", "苏州博物馆"]

    saved_sights, saved_run = ext_mod.wiki_sights, ext_mod.run_calls
    try:
        ext_mod.wiki_sights = lambda *a, **k: []
        # 同一个检索词只发一次："火锅"既是核心饮食词又是主题，成都实测发了两次"成都火锅"。
        calls = plan_wave1({"destination_city": "成都", "days": 3, "themes": ["火锅", "美食"],
                            "core_food_preferences": ["火锅"]}, "", 32)
        keywords = [a["keywords"] for tool, a in calls if tool == "get_amap_poi_search"]
        assert keywords.count("成都火锅") == 1 and len(keywords) == len(set(keywords))

        def fake_run(sent, quiet):
            out = []
            for tool, args in sent:
                if tool == "get_amap_poi_search":
                    out.append((tool, args, {"ok": True, "data": {"pois": [
                        {"name": f'{args.get("keywords") or args.get("types")}{i}', "location": f"121.{i},31.0",
                         "adcode": "510100", "type": "风景名胜", "typecode": "110101"} for i in range(3)]}}))
                else:
                    out.append((tool, args, {"ok": False}))
            return out

        ext_mod.run_calls = fake_run
        needs = {"destination_city": "成都", "days": 3, "themes": ["美食"]}
        plain = gather_external(needs, "", 32, True)
        # 主干路段给后面的核价与就近补查让路；额度用尽是 0 条，不是 pick_legs 的"不限"；不限额度照旧全铺。
        assert len(gather_external(needs, "", 32, True, reserve=17)["legs"]) < len(plain["legs"])
        assert gather_external(needs, "", 32, True, reserve=40)["legs"] == []
        assert gather_external(needs, "", 0, True)["legs"]
    finally:
        ext_mod.wiki_sights, ext_mod.run_calls = saved_sights, saved_run


def test_hospitality_slot_and_repair_cap():
    """选餐先看这个时段营不营业；营业替换有距离上限，换不到就保留并如实提示。"""
    table = {
        "景点": poi("风景名胜", 121.0, 31.0),
        "只做晚饭": poi("餐饮服务", 121.0005, 31.0, 80, "16:30-22:00"),   # 离景点最近，但中午不开门
        "只做午饭": poi("餐饮服务", 121.002, 31.0, 40, "11:00-14:00"),
        "全天营业": poi("餐饮服务", 121.01, 31.0, 60),
    }
    chosen, _ = hospitality_for_day(["景点"], table, km_between)
    assert chosen["lunch"] == "只做午饭" and chosen["dinner"] == "只做晚饭"
    # 没有营业信息的照旧可选；这个时段营业的一家都没有时才放开营业时间。
    only = {k: v for k, v in table.items() if k in ("景点", "只做晚饭", "全天营业")}
    assert hospitality_for_day(["景点"], only, km_between)[0]["lunch"] == "全天营业"
    assert hospitality_for_day(["景点"], {k: table[k] for k in ("景点", "只做晚饭")}, km_between)[0]["lunch"] == "只做晚饭"
    # 冷饮店、咖啡厅不当正餐（2026-12-19 武汉实测：蜜雪冰城成了午餐、咖啡厅成了晚餐）：
    # 离景点再近、人均再低也不选，正餐馆远一点也选它；正餐类一家不剩时这一餐宁可直接空着。
    drinks = {**{k: table[k] for k in ("景点",)},
              "奶茶店": poi("餐饮服务;冷饮店;冷饮店", 121.0001, 31.0, 8, "09:00-24:00"),
              "咖啡厅": poi("餐饮服务;咖啡厅;咖啡厅", 121.0002, 31.0, 42, "10:00-18:00"),
              "热干面店": poi("餐饮服务;小吃快餐店;小吃快餐店", 121.02, 31.0, 12, None)}
    picked, _ = hospitality_for_day(["景点"], drinks, km_between)
    assert picked["lunch"] == "热干面店" and picked["dinner"] is None      # 只有一家正餐：晚餐不重复排同一家，也不拿饮品店凑
    none, _ = hospitality_for_day(["景点"], {k: drinks[k] for k in ("景点", "奶茶店", "咖啡厅")}, km_between)
    assert none == {"lunch": None, "dinner": None, "hotel": None}
    # 先分远近、再比有没有价：旁边的馆子还没核到人均，也该排在 5.7 公里外一家人均 8 元的店前面
    # （12-19 武汉实测：凌波门旁搜到了馆子，晚餐却排到江对岸）。
    mixed = {"景点": table["景点"],
             "远处有价": poi("餐饮服务;中餐厅;综合酒楼", 121.06, 31.0, 8, "09:00-21:00"),
             "近处无价甲": poi("餐饮服务;中餐厅;综合酒楼", 121.004, 31.0, None, "10:00-22:00"),
             "近处无价乙": poi("餐饮服务;中餐厅;综合酒楼", 121.0045, 31.0, None, "10:00-22:00")}
    ranked, _ = hospitality_for_day(["景点"], mixed, km_between)
    assert ranked["lunch"] == "近处无价甲" and ranked["dinner"] == "近处无价乙"
    same_side = {**mixed, "近处有价": poi("餐饮服务;中餐厅;综合酒楼", 121.006, 31.0, 30, "10:00-22:00")}
    assert hospitality_for_day(["景点"], same_side, km_between)[0]["lunch"] == "近处有价"      # 同一档里有价的在前
    # 营业替换同样不换成饮品店。
    late = [{"day": 1, "items": [
        {"name": "景点", "type": "attraction", "start_time": "09:00", "end_time": "10:30"},
        {"name": "只做晚饭", "type": "meal", "start_time": "11:30", "end_time": "12:30"}]}]
    late_notes: list[str] = []
    assert repair_opening(late, {**{k: drinks[k] for k in ("景点", "奶茶店")}, "只做晚饭": table["只做晚饭"]},
                          notes=late_notes) == []
    assert late[0]["items"][1]["name"] == "只做晚饭" and late_notes
    conflict = [{"day": 1, "items": [
        {"name": "景点", "type": "attraction", "start_time": "14:00", "end_time": "15:30"},
        {"name": "只做午饭", "type": "meal", "start_time": "17:00", "end_time": "18:00"}]}]
    base = {k: table[k] for k in ("景点", "只做午饭")}
    notes: list[str] = []
    assert repair_opening(conflict, {**base, "远处全天": poi("餐饮服务", 121.12, 31.0, 50, "00:00-24:00")}, notes=notes) == []
    assert conflict[0]["items"][1]["name"] == "只做午饭" and len(notes) == 1 and "保留原安排" in notes[0]
    assert repair_opening(conflict, {**base, "近处全天": poi("餐饮服务", 121.004, 31.0, 50, "00:00-24:00")})
    assert conflict[0]["items"][1]["name"] == "近处全天"


def test_orchestrator_nearby_search():
    """餐宿离当天景点太远时，围绕当天片区补一次餐饮周边搜；够近、或额度被核价占满时不发。"""
    import planning.orchestrator as orch
    from planning.experts import CURATOR_PROMPT
    assert "每天选 3 个" in CURATOR_PROMPT      # 策展 prompt 写明数量：成都实测只选了 4 个，上限是 9
    sights = {"动漫馆": poi("科教文化", 121.0, 31.0), "老街": poi("风景名胜", 121.01, 31.01)}
    far = {**sights, "远处的餐厅": poi("餐饮服务", 121.08, 31.08, 60)}
    near = {**sights, "近处餐厅": poi("餐饮服务", 121.011, 31.011, 60),
            "近处小馆": poi("餐饮服务", 121.012, 31.012, 60)}
    sent = []

    def run(needs_pois, external_count=0):
        sent.clear()
        ext = {"pois": needs_pois, "adcode": "310100", "results": [], "legs": [],
               "external_count": external_count}
        return run_curated_plan(needs={"destination_city": "上海", "days": 1, "themes": ["动漫"],
                                       "budget_yuan": 500}, question="测试", ext=ext, pages=[],
                                start_date="2026-11-20", thinking="off", quiet=True,
                                max_external=32, mark=lambda _: None)

    saved = (orch.llm, orch.run_calls, orch.collect_wiki_sources)
    try:
        orch.llm = lambda *a, **k: {"text": json.dumps({"selected": [
            {"candidate_id": "动漫馆"}, {"candidate_id": "老街"}]}), "seconds": 0.1}
        orch.run_calls = lambda calls, quiet: (sent.extend(calls) or [])
        orch.collect_wiki_sources = lambda *a, **k: {}
        log = run(far)["sources"]["nearby_searches"]
        # 午餐选不到近处、晚餐没有候选，同一天同一个中心点：只搜一次，中心是当天两个景点里的中心点。
        assert [(x["day"], x["types"]) for x in log] == [(1, "050000")]
        assert log[0]["location"] in ("121.0,31.0", "121.01,31.01")
        assert len([c for c in sent if c[1].get("types") == "050000"]) == 1
        assert run(near)["sources"]["nearby_searches"] == []
        # 额度要先留给核价（2 个景点）：32 只剩 1 格时，再远也不发周边搜。
        assert run(far, external_count=31)["sources"]["nearby_searches"] == []
    finally:
        orch.llm, orch.run_calls, orch.collect_wiki_sources = saved


def test_batch2_budget_limits():
    """预算限额用真实门票小计与去程车票：ticket_price 全仓库没人写入，删掉它之后限额才生效。"""
    from planning.assemble import planning_budget_limits
    needs = {"days": 2, "party_size": 2, "budget_yuan": 1000, "intercity": True}
    limits = planning_budget_limits(needs, {}, ["A", "B"], 2, tickets=120, outbound_fare=150)
    # 已知费用 = 门票 120*2 + 去程 150*2 = 540；剩 460 → 4 餐 2 人 → 人均 57.5；住宿 1 晚 65% → 299
    assert limits["known_ticket_subtotal"] == 240 and limits["known_outbound_fare"] == 300
    assert limits["meal_per_person_limit"] == 57.5 and limits["hotel_per_night_limit"] == 299.0
    assert limits["ticket_unknown"] == []
    zero = planning_budget_limits(needs, {}, [], 2)
    assert zero["known_ticket_subtotal"] == 0 and zero["meal_per_person_limit"] == 125.0
    # 超限候选按价格从低到高选最便宜的，并写进提示（以前是"落在最后按距离"，等于随机挑一家贵的）。
    table = {
        "景点A": poi("风景名胜", 121.0, 31.0), "景点B": poi("风景名胜", 121.01, 31.0),
        "贵餐厅": poi("餐饮服务", 121.001, 31.0, 300, "09:00-21:00"),
        "便宜餐厅": poi("餐饮服务", 121.002, 31.0, 80, "09:00-21:00"),
        "中档餐厅": poi("餐饮服务", 121.003, 31.0, 120, "09:00-21:00"),
    }
    chosen, notes = hospitality_for_day(["景点A", "景点B"], table, km_between,
                                        price_limits={"lunch": 50, "dinner": 50})
    assert chosen["lunch"] == "便宜餐厅" and chosen["dinner"] == "中档餐厅"
    assert any("超" in n and "最便宜" in n for n in notes)


def test_batch2_local_cuisine():
    """"当地美食"记标记；外国餐厅/酒吧排在本地菜后面；同一个核心词每天最多优先一顿。"""
    from planning.requirements import preserve_core_preferences, has_local_cuisine
    assert has_local_cuisine("成都三日游，想吃当地美食")
    assert has_local_cuisine("", ["特色小吃"])
    assert not has_local_cuisine("成都三日游，想吃火锅")
    needs = preserve_core_preferences({"themes": ["美食"]}, "成都三日游，想吃当地美食")
    assert needs["prefer_local_cuisine"] is True
    assert not preserve_core_preferences({"themes": ["美食"]}, "成都三日游，想吃火锅").get("prefer_local_cuisine")
    table = {
        "景点": poi("风景名胜", 121.0, 31.0),
        "本地川菜": poi("餐饮服务;中餐厅;川菜", 121.004, 31.0, 70, "09:00-21:00"),
        "咖喱之家": poi("餐饮服务;外国餐厅;东南亚菜", 121.001, 31.0, 45, "09:00-21:00"),
        "日咖夜酒": poi("餐饮服务;酒吧;酒吧", 121.002, 31.0, 60, "09:00-24:00"),
        "本地小馆": poi("餐饮服务;中餐厅;川菜", 121.005, 31.0, 50, "09:00-21:00"),
    }
    chosen, _ = hospitality_for_day(["景点"], table, km_between, prefer_local_cuisine=True)
    assert chosen["lunch"] == "本地川菜" and chosen["dinner"] == "本地小馆"
    # 不点本地菜时仍按原来的动线选：外国餐厅近就选它。
    plain, _ = hospitality_for_day(["景点"], table, km_between)
    assert plain["lunch"] == "咖喱之家"
    # 低分馆子降权（不剔除）："夜上黄鹤楼"被标成中餐厅、评分 3.9，排在有分的候选后面。
    low = {**table, "夜上黄鹤楼": {**poi("餐饮服务;中餐厅", 121.0005, 31.0, 30, "09:00-21:00"), "rating": "3.9"}}
    picked, _ = hospitality_for_day(["景点"], low, km_between)
    assert picked["lunch"] != "夜上黄鹤楼"
    # 核心词降频：午餐优先过"火锅"之后，晚餐不再拿它当依据。
    hot = {"景点": table["景点"],
           "近火锅": poi("餐饮服务", 121.001, 31.0, 60, "09:00-21:00"),
           "远火锅": poi("餐饮服务", 121.09, 31.0, 60, "09:00-21:00"),
           "普通餐厅": poi("餐饮服务", 121.002, 31.0, 40, "09:00-21:00")}
    first, _ = hospitality_for_day(["景点"], hot, km_between, core_food_preferences=["火锅"])
    assert first["lunch"] == "近火锅" and first["dinner"] == "普通餐厅"


def test_batch2_hotel_continuity():
    """酒店连续性：沿用前一晚那家，除非它离次日首站比最佳新候选远 2 km 以上；选址先看次日首站。"""
    table = {
        "景点A": poi("风景名胜", 121.0, 31.0), "景点B": poi("风景名胜", 121.01, 31.0),
        "次日首站": poi("风景名胜", 121.02, 31.0),
        "前一晚酒店": poi("住宿服务", 121.021, 31.0, 200),
        "新酒店": poi("住宿服务", 121.02, 31.001, 220),
        "远处酒店": poi("住宿服务", 121.09, 31.0, 180),
    }
    chosen, notes = hospitality_for_day(["景点A", "景点B"], table, km_between,
                                        next_day=["次日首站"], previous_hotel="前一晚酒店")
    assert chosen["hotel"] == "前一晚酒店" and any("沿用" in n for n in notes)
    # 前一晚的离次日首站远 2 km 以上才换。
    far = {**table, "前一晚酒店": poi("住宿服务", 121.06, 31.0, 200)}
    chosen, _ = hospitality_for_day(["景点A", "景点B"], far, km_between,
                                    next_day=["次日首站"], previous_hotel="前一晚酒店")
    assert chosen["hotel"] == "新酒店"
    # 没有前一晚记录时照旧选；候选为空时沿用前一晚那家。
    empty = {k: v for k, v in table.items() if k != "新酒店"}
    chosen, _ = hospitality_for_day(["景点A", "景点B"], empty, km_between,
                                    next_day=["次日首站"], previous_hotel="前一晚酒店")
    assert chosen["hotel"] == "前一晚酒店"


def test_batch2_walking_fee_and_aliases():
    """步行腿记 0 元（不是未知）；介绍别名认去括号后的精确名，不只剩类别词。"""
    from planning.legs import leg_index
    ext = {"pois": {"甲": {"coord": "1,1"}, "乙": {"coord": "2,2"}},
           "results": [("get_amap_direction", {"origin": "1,1", "destination": "2,2", "mode": "walking"},
                        {"ok": True, "data": {"route": {"paths": [{"cost": {"duration": 600}}]}}})]}
    legs = leg_index(ext)
    assert legs[0]["fee"] == 0
    # 没测到时长的步行腿不补 0：那是缺数据，不是免费。
    ext2 = {"pois": {"甲": {"coord": "1,1"}, "乙": {"coord": "2,2"}},
            "results": [("get_amap_direction", {"origin": "1,1", "destination": "2,2", "mode": "walking"},
                         {"ok": True, "data": {"route": {"paths": [{}]}}})]}
    assert leg_index(ext2)[0]["fee"] is None
    from planning.introductions import match_entry, _aliases
    assert match_entry("苏州博物馆(本馆)", {"苏州博物馆": "本馆", "苏州博物馆西馆": "西馆"}, "苏州")[0] == "苏州博物馆"
    assert "博物馆" not in _aliases("苏州博物馆(本馆)", "苏州")
    # 防错配那组不受影响。
    assert match_entry("宁波博物院", {"宁波": "宁波城市介绍"}, "宁波") is None
    assert match_entry("汉庭酒店(北京站店)", {"汉庭酒店(上海站店)": "别家分店"}, "北京") is None
    assert match_entry("天一阁·月湖", {"天一阁": "藏书楼", "月湖": "公园"}, "宁波") is None


def test_batch2_pre_meal_gap():
    """餐前空档：补给紧邻的前一个景点（至多 60 分钟），剩下的写进 tip；没测过的腿不补时间。"""
    legs = [{"a": "景点", "b": "餐厅", "a_coord": "1", "b_coord": "2", "minutes": 12, "mode": "transit", "fee": 2}]
    day = {"day": 1, "items": [
        {"name": "景点", "type": "attraction"},
        {"name": "景点→餐厅", "type": "transit"},
        {"name": "餐厅", "type": "meal", "slot": "dinner"}]}
    schedule_day(day, legs, start=14 * 60)
    # 14:00 游 90 分钟到 15:30，腿 12 分钟到 15:42，晚餐 17:00：等 78 分钟，补 60 给景点，剩 18 自由活动。
    assert day["items"][0]["end_time"] == "16:30"
    assert day["items"][1]["start_time"] == "16:30" and day["items"][1]["end_time"] == "16:42"
    assert day["items"][2]["start_time"] == "17:00"
    assert "前一站延长游览 60 分钟" in day["items"][2]["tip"] and "18 分钟" in day["items"][2]["tip"]
    from planning.audit import audit_plan
    raw = {"plan_id": "gap", "days_count": 1, "days": [{"day": 1, "sights": 1, "timeline": [
        {**i, "name": i["name"]} for i in day["items"]]}]}
    assert "time_overlap" not in audit_plan(raw)["issue_counts"]
    # 没测过的腿不延长前一站，等待全写进 tip。
    missing = {"day": 1, "items": [
        {"name": "景点", "type": "attraction"},
        {"name": "景点→餐厅", "type": "transit", "path_status": "missing"},
        {"name": "餐厅", "type": "meal", "slot": "dinner"}]}
    schedule_day(missing, [], start=14 * 60)
    assert missing["items"][0]["end_time"] == "15:30"
    assert "距开饭还有" in missing["items"][2]["tip"]


def test_batch2_qianfan_retry_and_overnight():
    """千帆 RATE_LIMIT_SEARCH_QPS 按高德 CUQPS 同样退避重发；夜行车次给次日到达提示。"""
    import planning.tools as tools
    attempts = []

    def flaky(tool, args):
        attempts.append(tool)
        if len(attempts) < 3:
            return {"ok": False, "error_code": "UPSTREAM_HTTP_ERROR",
                    "error_msg": "HTTP 429 RATE_LIMIT_SEARCH_QPS", "data": {}}
        return {"ok": True, "data": {"webpages": []}}

    saved = tools._run_once
    tools._run_once = flaky
    try:
        import time as _time
        sleeps = []
        orig_sleep = _time.sleep
        _time.sleep = sleeps.append
        tool, args, payload = tools.run_one("qianfan_web_search", {"q": "x"}, True)
        _time.sleep = orig_sleep
    finally:
        tools._run_once = saved
    assert payload["ok"] and len(attempts) == 3 and sleeps == [0.6, 1.2]
    from planning import rail
    item = {"name": "武汉→成都", "type": "transit", "path_status": "cross_city"}
    rail.apply_rail(item, {"train": "D7", "depart": "22:00", "arrive": "07:54",
                           "board_station": "汉口", "alight_station": "成都东", "duration": "09:54"},
                    {"train": "D7", "depart": "22:00", "arrive": "07:54", "value": 226,
                     "board_station": "汉口", "alight_station": "成都东", "seat_label": "二等座",
                     "from": "汉口", "to": "成都东", "date": "2026-12-26", "prices": {"二等座": 226}})
    assert "次日到达" in item["tip"] and item["cost"] == 226
    from planning.audit import audit_plan
    raw = {"plan_id": "night", "days_count": 1, "days": [{"day": 1, "sights": 0, "timeline": [
        {"type": "transit", "name": "武汉→成都", "path_status": "cross_city",
         "start_time": "22:00", "end_time": "07:54"}]}]}
    assert audit_plan(raw)["issue_counts"].get("overnight_arrival") == 1


def test_batch2_thin_day_backfill():
    """薄日补位（安全网）：分天后不足 2 个景点的那天，从未选的本市候选里取最近的补上并标注。"""
    table = {"景A": poi("风景名胜", 121.0, 31.0), "景B": poi("风景名胜", 121.001, 31.0),
             "景C": poi("风景名胜", 121.09, 31.0),
             "未选近": poi("风景名胜", 121.002, 31.0), "未选远": poi("风景名胜", 121.5, 31.5),
             "餐厅": poi("餐饮服务", 121.001, 31.0)}
    out = order_selected(["景A", "景B", "景C"], table, 2, None)
    assert out["backfilled"], "分天后有薄日就该补位"
    assert all(x["source"] in ("spare", "ledger") for x in out["backfilled"])
    # 补进来的点离那天不超过 BALANCE_MAX_KM，且不是餐饮。
    for x in out["backfilled"]:
        assert x["name"] in table and x["km"] <= 10.0
    assert not any("餐厅" in d["names"] for d in out["days"])


def test_batch2_must_visit_food_and_empty_groups():
    """必去点混进饮食词不能挤掉景点；分天空了要如实降级，不 IndexError（2026-12-20 成都真跑）。"""
    from planning.requirements import preserve_core_preferences
    needs = preserve_core_preferences({"destination_city": "成都", "must_visit": ["火锅"]},
                                      "想体验当地火锅并游览有代表性的景点")
    assert needs["must_visit"] == [] and needs["core_food_preferences"] == ["火锅"]
    # 即使调用方直接给了 must_visit=["火锅"]，策展也不能把火锅店插进景点集合。
    table = {"火锅店": poi("餐饮服务", 104.0, 30.0), "武侯祠": poi("风景名胜", 104.01, 30.01)}
    selected, warnings = parse_curation({"selected": [{"candidate_id": "武侯祠"}]}, table,
                                        {"must_visit": ["火锅"]}, 6)
    assert selected == ["武侯祠"] and any("非景点" in w for w in warnings)
    from planning import rail
    assert rail.rail_items([]) == []
    # 编排层：策展只返回一个候选、被去程预裁裁光时，整天为空——如实降级，不崩。
    import planning.orchestrator as orch
    saved = (orch.llm, orch.run_calls, orch.collect_wiki_sources)
    try:
        orch.llm = lambda *a, **k: {"text": json.dumps({"selected": [
            {"candidate_id": "动漫馆"}]}), "seconds": 0.1}
        orch.run_calls = lambda *a, **k: []
        orch.collect_wiki_sources = lambda *a, **k: {}
        ext = {"pois": {"动漫馆": poi("科教文化", 121.0, 31.0)}, "adcode": "310100",
               "results": [], "legs": [], "external_count": 0}
        plan = run_curated_plan(needs={"destination_city": "上海", "days": 3, "themes": ["动漫"],
                                       "budget_yuan": 500}, question="测试", ext=ext, pages=[],
                                start_date="2026-11-20", thinking="off", quiet=True,
                                max_external=32, mark=lambda _: None)
        assert plan["degraded"] and "days" not in plan
    finally:
        orch.llm, orch.run_calls, orch.collect_wiki_sources = saved


def test_batch2_truncated_curation_json():
    """策展输出被 max_tokens 截断时仍能解出 selected（2026-12-20 成都真跑：8 个 selected + 40 条
    excluded，末尾切在 excluded 中间；旧 extract_json 配出内层单条对象，parse_curation 拿到丢弃）。"""
    from planning.assemble import extract_json, extract_curation
    from planning.experts import parse_curation
    rows = [{"candidate_id": n, "reason": "r", "preferences": ["景点"]}
            for n in ("熊猫基地", "武侯祠", "杜甫草堂", "宽窄巷子")]
    excluded = [{"candidate_id": f"排除{i}", "reason": "重复"} for i in range(30)]
    text = json.dumps({"selected": rows, "excluded": excluded}, ensure_ascii=False)
    # 完整输出：正常解析。
    got = extract_curation(text)
    assert [r["candidate_id"] for r in got["selected"]] == [r["candidate_id"] for r in rows]
    # 截断：切在 excluded 数组中间，外层对象配对不上；extract_curation 把内层 selected 数组包回 dict。
    cut = text.index('"excluded"') + 200
    truncated = text[:cut]
    got = extract_curation(truncated)
    assert isinstance(got, dict) and len(got["selected"]) == 4, got
    pois = {r["candidate_id"]: {"type": "风景名胜"} for r in rows}
    selected, _ = parse_curation(got, pois, {}, 9)
    assert selected == [r["candidate_id"] for r in rows]


def test_orchestrator_hotel_klook_and_llm_fallback():
    """编排层：每家酒店优先查 Klook；Klook 未命中时 LLM 兜底一次批量提取并计入 llm_calls。"""
    import planning.orchestrator as orch
    hotel_name = "湖景酒店(杭州西湖店)"
    ledger = {**{k: v for k, v in POIS.items() if k in ("动漫馆", "老街")},
              hotel_name: poi("住宿服务;宾馆酒店", 121.011, 31.011, None)}
    saved = (orch.llm, orch.run_calls, orch.collect_wiki_sources)

    def run(mode):
        llm_seen = []

        def fake_llm(messages, **kwargs):
            sys_prompt = messages[0]["content"]
            if "酒店房价证据提取员" in sys_prompt:
                llm_seen.append(messages)
                payload = json.loads(messages[1]["content"])
                rows = []
                for item in payload:
                    for pg in item["pages"]:
                        if "428" in pg["snippet"]:
                            rows.append({"name": item["name"], "value": 428,
                                         "page_index": pg["page_index"],
                                         "quote": "每晚¥428", "reference": False})
                return {"text": json.dumps({"prices": rows}, ensure_ascii=False), "seconds": 0.1}
            return {"text": json.dumps({"selected": [{"candidate_id": "动漫馆"},
                                                   {"candidate_id": "老街"}]}), "seconds": 0.1}

        def fake_run(calls, quiet):
            out = []
            for tool, args in calls:
                q = str(args.get("q") or "")
                pages = []
                if tool == "qianfan_web_search" and ("klook" in q or "房价" in q):
                    if mode == "klook" and "klook" in q:
                        pages = [{"title": hotel_name,
                                  "snippet": f"{hotel_name} 西湖区北山街10号 ¥ 320 每晚 此为近30天内最便宜的价格",
                                  "url": "https://www.klook.cn/zh-CN/hotels/detail/888/"}]
                    elif mode == "llm":
                        pages = [{"title": hotel_name,
                                  "snippet": f"{hotel_name} 北山街10号 湖景大床房 每晚¥428 不含早",
                                  "url": "https://example.invalid/h"}]
                out.append((tool, args, {"ok": True, "data": {"webpages": pages}}))
            return out

        orch.llm = fake_llm
        orch.run_calls = fake_run
        orch.collect_wiki_sources = lambda *a, **k: {}
        ext = {"pois": ledger, "adcode": "330100", "results": [], "legs": [], "external_count": 0}
        plan = run_curated_plan(needs={"destination_city": "杭州", "days": 2, "party_size": 2,
                                      "budget_yuan": 2000, "themes": []},
                                question="杭州两日游", ext=ext, pages=[],
                                start_date="2026-12-26", thinking="off", quiet=True,
                                max_external=32, mark=lambda _: None)
        return plan, llm_seen, ext

    try:
        plan, llm_seen, ext = run("klook")
        h = next(i for d in plan["days"] for i in d["timeline"] if i["type"] == "hotel")
        assert h["cost"] == 320 and h["price_source"] == "klook_ref", h
        assert not h["requires_budget_check"] and h["price_evidence"]["snippet"].startswith("参考价：")
        assert plan["sources"]["hotel_price_llm"]["llm_calls"] == 0 and not llm_seen
        assert plan["sources"]["llm_calls"] == 1
        queries = [row["args"] for row in plan["sources"]["gap_asks"] if "site:klook.com" in row["args"]]
        assert len(queries) == 1 and hotel_name.split("(")[0][:2] in queries[0]

        plan, llm_seen, _ = run("llm")
        h = next(i for d in plan["days"] for i in d["timeline"] if i["type"] == "hotel")
        assert h["cost"] == 428 and h["price_source"] == "qianfan_llm", h
        assert plan["sources"]["hotel_price_llm"]["matched"] == [hotel_name]
        assert plan["sources"]["llm_calls"] == 2 and len(llm_seen) == 1
        # 住宿按间不乘人数：party_size=2 时 lodging 小计仍是 428。
        assert plan["budget_summary"]["categories"]["lodging"]["known_subtotal"] == 428
    finally:
        orch.llm, orch.run_calls, orch.collect_wiki_sources = saved


if __name__ == "__main__":
    test_selection()
    test_orchestrator()
    test_orchestrator_with_introductions()
    test_cross_city_matching()
    test_requirement_structure_and_preferences()
    test_introductions_and_schedule()
    test_wiki_sights_read_full_city_page()
    test_hospitality_slot_and_repair_cap()
    test_orchestrator_nearby_search()
    test_rail_intercity_pricing()
    test_rail_selection_rules()
    test_rail_day_shaping()
    test_batch2_budget_limits()
    test_batch2_local_cuisine()
    test_batch2_hotel_continuity()
    test_batch2_walking_fee_and_aliases()
    test_batch2_pre_meal_gap()
    test_batch2_qianfan_retry_and_overnight()
    test_batch2_thin_day_backfill()
    test_batch2_must_visit_food_and_empty_groups()
    test_batch2_truncated_curation_json()
    test_orchestrator_hotel_klook_and_llm_fallback()
    print("22 组策展、城际排程与景点介绍测试通过")
