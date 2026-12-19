# 旅行助手 v2：受控策展与可编辑行程

> 本文是 v2 当前行为与 Web/API 契约。`docs/frontend-plan.md` 保留 v1 建设过程与旧实测，
> 其中“只展示、不编辑”、旧 C/D/E 全文生成、模拟进度等描述不再是当前默认行为。

## 核心变化

默认 `run_plan()` 使用 `curated`：保留 A 澄清、B1 只读 wiki、B2 共享工具取数，
随后由一次小输出 LLM 做景点语义策展；代码完成分天、餐宿选择、相邻路段实测、时间排程、
营业冲突修复、预算与最终结构化。景点介绍再由一次批量 LLM 调用依据 wiki 原文压缩生成，
没有足够原文时跳过。正常规划在带 `needs` 时为 2 次 LLM，有澄清则再加 1 次；不再让模型反复重写整份方案。

```bash
.venv/Scripts/python.exe scripts/plan_agent.py "从杭州去南京玩两天，预算1500，无特殊偏好" \
  --date 2026-11-20 --max-external 32 --no-prompt
```

`--pipeline legacy` 保留旧管线供对照（`--json` 只在这条路径上决定阶段 C 是否结构化）。
`TRAVEL_PIPELINE` 可指定 web/CLI 默认值。
curated 是完整默认路径：CLI 不带 `--json` 也直接出 final_plan 并落 `.cache/plans/`。
2026-11-23 起 `scripts/plan_agent.py` 只是 CLI 入口，实现全部拆进 `scripts/planning/`：
`runtime`（.env/MCP）、`llm`（模型+澄清）、`wikilib`（B1）、`external`+`tools`（B2）、
`geo`（距离/分天/开放路径）、`context`（上下文装配）、`orchestrator`（curated 编排）、
`legs`（折线/补腿）、`assemble`（final_plan 适配）、`legacy/`（旧 C/D/E 对照）。
webapp 从 `planning.pipeline` / `planning.llm` 导入，不再 import plan_agent。

## 数据与质量

`scripts/planning/` 中：

- `models.py`：需求、候选、草稿、时间线、预算与质量报告；旧交付字段保持兼容。
- `experts.py` / `orchestrator.py`：候选策展和共享状态编排；LLM 只能引用真实候选 ID。
- `routing.py` / `schedule.py`：策展后纯几何分天（geo 内核）、保守排程与实际相邻路段。
- `quality.py` / `audit.py`：类别、重复、营业窗口、时间等语义检查，不以 `degraded=false` 当合格。
- `budget.py`：已知至少金额 + 待询价条目；unknown 不等于免费。
  **口径（2026-11-23 起）**：单条 cost 是单价（门票/车票每人一份、餐饮人均、住宿每间每晚）；
  `known_total` 按 `party_size` 放大成全程总费用——门票、餐饮、市内/城际交通乘人数，
  住宿按间不乘人数。`target` 是用户报的全程总预算，`over_budget` 拿总费用跟它比。
  人数来自需求抽取/澄清（对话里提了才改，没提默认 1），`budget_summary.party_size` 与
  `scope="party"` 透出，前端预算卡标注"N 人合计"。旧产物无 party_size 时按 1 人，行为不变。
- `itinerary.py`：移动、删除、改时间/备注、真实候选替换；编辑 0 LLM、0 外部调用。
  时间/备注目前只在 API 提供，网页仅移动/删除/替换。
- `introductions.py`：按已选景点只读 wiki，POI 页优先、城市页 see/do 简介其次。
  名称只做有限归一（动态城市前缀、有限类别后缀、已确认的少量异名），唯一命中才接受；
  不通用拆 `-`/`·`，防止“天一阁·月湖”错配成天一阁。一次批量 LLM 调用生成 50~100 字介绍。
  原文不足或模型失败时 `tip` 留空，
  绝不用网页摘要兜底；介绍中的模型输出只作为数据，不提取价格或营业信息。
  `tip` 与核价彻底分离：景点正文只放 wiki 生成介绍，`intro_source` 记录来源页，
  `price_source="qianfan"` 单独记录网络核价；网页摘要不再写入景点卡片。
- `evidence.py`：网页价格归属。解析走 `external.web_search_pages()`：千帆工具层已把
  `references[]` 归一成 `data.webpages[]`，旧秘塔三层嵌套（`data.content[0].text` 是 JSON
  字符串）仍兼容，读历史产物不必改解析。带"约/参考/起/均价"的模糊报价仍采用，但按参考价处理，
  不作为精确官方价；"预约/条约"的"约"不误判。实体匹配允许剥通用类别后缀（"明孝陵景区"→"明孝陵"）、
  "城市+类别+专名"取尾部专名（"南京城墙台城景区"→"台城"），但不同馆不互配、酒店分店严格。
  价格归属用"实体名紧邻价格"定向匹配（多实体摘要里"免费/XX元"不串到隔壁景点）；
  **免费让位给有价**——限时免费活动与常态票价并存时取价格，免费只在整段无价格数字时兜底；
  "降为/下调至 X"取现价 X。实体对不上或完全无价格数字时保持待核实。

`audit_plans.py` 只读审计 `.cache/plans/`，报告写 `.cache/audits/`；缺失的旧字段记为 unknown，不能当成缺陷。

## Web 修订与导出

- `GET /api/plans/<plan_id>`：有 `latest.json` 时返回最新修订；否则返回原方案的内存适配版。
  旧历史在内存中补预算、质量报告和 item ID，不回写旧文件。
- `PUT /api/plans/<plan_id>/revisions`：`base_revision + operations` 保存新版本；版本冲突 409，非法操作 422。
- `GET /api/plans/<plan_id>/revisions/<revision>`：回看修订；`0` 为原方案的内存适配版，
  正整数修订为保存时的原文，字段丰富度可能不同；原始 plan 不覆盖。
- 新修订写 `.cache/revisions/<plan_id>/<revision>.json`，`latest.json` 记录当前版本，不使用数据库。
- 移动、删除、改时间/备注均为本地操作；移动/替换后旧实测折线标 missing。
  **删除条目尚不会使相关旧腿失效**，编辑也不自动重排时间或补测新腿。
- 替换候选由前端从本次方案 `edit_candidates` 提供；后端目前只校验结构，**没有快照白名单强校验**。
  无快照的旧历史无前端替换项，可以移动/删除/通过 API 改时间；没有自由文本新增地点功能。
  新城市、天数、日期与核心偏好应重新规划。
- PDF 使用浏览器打印（多页）；PNG 仅文字行程，不含动态地图/跨域照片；JSON 下载当前 revision。
- 规划进度事件包含 `sequence/stage/state/message`，旧 `stages` 文本仍保留。

## 当前 API 与交付字段

### 规划、任务和历史

- `POST /api/plan`：阻塞返回 final_plan（含 `job_id`）；`offline:true` 0 外部调用，
  不带 `needs` 时仍会花 1 次 LLM 澄清/抽取。240 秒 HTTP 超时不会终止后台线程。
- `GET /api/plan/<job_id>/status` 与 `GET /api/job/running`：保留 `stages` 文本，
  新增 `events[{sequence,stage,state,message}]`；仍是轮询，不是 SSE/WebSocket、增量事件或取消接口。
- `GET /api/plan/<job_id>`：读内存中的已完成任务结果；进程重启后任务丢失。
- `GET /api/plans`：按原始文件时间列最近 20 份摘要，不是修订历史列表。
- `PUT /api/plans/<plan_id>/revisions`：请求 `{"base_revision":0,"operations":[...]}`；
  支持 `move_item/remove_item/set_time/set_note/replace_item`，409 为版本冲突，422 为操作无效。

### final_plan 扩展

在原有 `days[].timeline`、天气和 `sources` 之外新增：

- `schema_version` / `revision` / `item_id`：版本与条目标识。2026-11-23 起新方案由
  `budget.enrich_plan` 显式打 `schema_version=2`；旧历史读取时内存适配，版本靠字段推断，不回写。
- `party_size`：同行人数（默认 1），来自需求抽取/澄清；`budget_summary.scope="party"`、
  `budget_summary.party_size` 与之对应，预算按人数放大（见 budget.py 口径）。
- `budget_summary`：`categories`、`known_total`、`unknown_item_ids`、`target`、`over_budget`；
  每类有 `known_subtotal/unknown_item_ids`，未知不等于 0。
- `quality`：`schema_valid/feasible/issues[{code,severity,message,day,item_id}]`。
- `requested_days` / `requirements` / `quality_basis`：新方案保留原始需求天数与精简需求快照；
  `days_count` 只表示实际天数。历史无快照时按 `actual_plan_only` 审计，不宣称满足未知需求。
- `requirement_coverage`：明确核心饮食偏好按真实最终餐饮名称匹配，未满足会产生 error。
- `price_evidence`：核价查询、有限摘要、URL、价格口径和 `matched/no_price/no_successful_response/ambiguous`；
  关联项目价或歧义证据保留但不进已知总价。`requires_budget_check` 标记需预留的未知费用。
  摘要统一放 `snippet` 键（≤240 字）；assemble 落盘前把命中路径的 `text` 归一成 `snippet`，
  历史产物里两条键并存属旧 bug，读取时不回写。
  归属判定（2026-12-13 千帆四城回放校准）：歧义只看价格前 24 字/后 12 字的服务词
  （游船/套票/联票等）与紧邻"起"字，不再整页一票否决；命中歧义价不提前返回，
  扫完相关页后 matched 优先于 ambiguous；"门票 免费"词条写法与实体绑定免费名单
  （"甲、乙、丙:全免费"/"不花钱的几处:…"）可直接给 0；旅行社软文/跟团页与
  设施主题页（游泳池月票等）的数字不当门票；多价汇总页不走整页兜底，只认实体紧邻价。
  核价查询 `size=8`：千帆前 3 条常被软文占满，免费词条页常排在第 4 位开外。
- 城际段实测（2026-12-13 起；2026-12-19 改为真实时刻驱动排程，实现在 `planning/rail.py`）：
  `get_train_ticket`（12306 网页端接口，非官方开放 API，自用低频）给车次/发到时刻/席别票价，
  `source="rail_12306"`、`price_source="12306"`，证据含预售期口径与全部席别价。
  城市级查询会列出全地级市范围的车站，同一班车按乘车区间拆成多行（行内 f[6]/f[7] 是本段的
  上/下车站）：工具的默认班次只在"站名以到达城市名开头"的行里挑——按发车先后挑首班会把
  07:05 发、09:18 到常熟的 G3272 当成去苏州——`data.options` 按"上车站→下车站"各留 4 班、
  上限 24，由规划端按坐标挑；挑好后用具体车站 + `train=` 再查一次，只取那一段的价
  （杭州东→苏州 查 G7372：到苏州园区 ¥124，到苏州站 ¥128）。
  - **去程**：`options_only` 拿候选，到站换算成台账坐标（台账没有的补火车站类检索 `types=150200`，
    只收车站本体，市区站优先），实测"到站 → 离它最近的已选景点"的接驳，按"最早能开始游览"
    挑车次。首日换成离到站最近的那一片并以该景点为路径起点；到达日用与正式排程同一套规则预裁
    （11:30–14:00 到先吃饭，14:00 后不排午餐，20:00 后连晚餐也不排，景点须 18:00 前游完，
    必去点保留），裁下的挪到有空位且 `BALANCE_MAX_KM` 内的其他日，否则进 `spare`。
  - **返程**：末日先按实测腿预排，拿"最后一项的真实结束时刻"查候选（`depart_after` = 结束 + 60 分钟），
    逐个实测"末站 → 上车站"；发车不早于"结束 + 赴站实测 + 30 分钟进站余量"才算赶得上。
    一班都赶不上时取余量最大的并标 `feasible=false`。
  - 车站接驳是时间线里的普通交通段（带实测折线）：到站行之后、首条本地条目之前，以及返程行之前。
    首日本地从"实测到达 + 接驳实测"起排，09:00 只是下限。接驳从到站时刻起算，下车出站的几分钟没有另加。
  - 选班依据落 `sources.rail.{outbound,return}`：候选、接驳分钟数、可开始游览时刻、
    `kept/dropped/moved/spare`、`feasible/slack`。没排上 12306 班次的城际行记
    `intercity_schedule_unverified`（只在带 `sources.rail` 的方案上要求；legacy 的城际段只是信息条）；
    返程余量不足记 `return_transfer_tight`（余量 <30 分钟 warning、发车早于抵达 error）。
    修订保存后审计照常执行，把赴站时刻改晚会重新报出来。
  - 粘连名（"杭州→苏州→留园"）拆成城际 + 本地首段两条，本地段交给补腿；`fill_transit` 不拿城际段当上一站。
    超预售期（15 天）/风控/无车次时降级保留网页证据与待核实状态，不入账。
  **Referer 必须带匹配的 linktypeid/站点/日期参数**，否则换日期返回 HTML 错误页
  （实测那不是风控是参数校验）；查询路径从 init 页 JS 现读，不写死。
  实测四城 8 OD 串行 17 请求 2.8s 零风控；同参数走 15 分钟去重缓存。
- 草稿的餐次钳制（2026-12-19）：`deterministic_day_items` 里午餐 11:30 起、晚餐 17:00 起，
  与 `schedule_day` 同一套规则。营业冲突是按草稿时间判的，不钳的话晚餐落在午休段，
  附近"午休到 17:00"的正餐店全被判冲突（苏州实测被换成 44 公里外的农家乐）。
- `degraded`：不可解析或存在质量 error；此时是结构化降级草案，不宜原样执行。
- 天气按实际行程日期过滤；不覆盖时 `weather_forecast=[]`，预报参考范围与说明仍保留。
- `edit_candidates`：本次策展台账中可用于前端替换的真实候选，不是服务端白名单。
- `days[]`：保留 `sights/route_km/detour_ratio/route_note`；折返比是诊断指标，不是否决门。
- `sources`：可含 `agent_runs/repairs/curation_warnings/gap_asks/sight_trim` 与原有 failures/用量。
  curated 的 `llm_calls` 为 A（澄清/抽取）+ C（策展）+ wiki 景点介绍的真实合计，
  澄清那次也计入；介绍调用另有 `sources.introductions` 记录请求数、有原文数、生成数、
  原文不足名单 `insufficient`、有条目但无正文名单 `entry_without_body` 与警告。
  时间线条目增加 `intro_source` / `price_source`，分别追溯介绍与价格来源。

## 已验收与边界

- 离线契约、策展、营业冲突、预算、修订测试通过；离线 CLI 不调用外部接口或模型。
- 南京两日真实对照：每天 3 景点、1 次 LLM、34 次外部调用（含终稿补腿），第二次修复后无质量警告；
  该次 10.8 秒包含同参数缓存命中，末次为 16.3 秒；均为单样本观察，不是性能基线或普遍质量承诺。
- 景点介绍只依据 wiki 背景原文，不代表现场核实；wiki 缺原文或介绍不足时宁可留空。
  票价与酒店房价仍可能查不到，不自动猜测；旧网页摘要中的数字也不等于当前有效价格。
- 天气仍按高德返回展示，超出预报期不能推断；目前只把明确营业冲突交给代码修复，
  不是完整的法定节假日/每周闭馆日约束求解器。
- 只读 `wiki/`、`raw/`，工具并发 2、web 主取数软上限 32、终稿补腿独立额度、只监听本机的约束不变。

## 长期待办（暂不实施，2026-11-23 记录）

以下是已识别、但当前自用场景下**不打算近期做**的项，留作以后需要时的清单。
不要在文档其它地方把它们写成"已实现"或"必修 bug"。

- **替换候选的服务端白名单强校验**：后端目前只校验候选结构，不校验其确属本次快照。
  自用、本机无鉴权，风险可接受；若日后对外提供 API 再补 `edit_candidates` 索引校验。
- **前端路线自定义**：跨天自由拖点、自由文本新增地点、网页端 `set_time`/`set_note` 控件、
  编辑后自动重排时间轴/补测新腿。编辑能力目前停留在移动/删除/替换（+API 的 set_time/set_note），
  更自由的自定义与自动重排留作长期方向。
- **完整的日期感知约束**：法定节假日/每周闭馆日/天气成为真正的求解约束，目前只修复明确营业冲突。
- **营业修复的替换没有距离上限**：`repair_opening` 在"没用过且当时营业"的候选里取绕行最小的一家，
  附近没有这样的候选时会选到全城唯一开着门的那家。草稿餐次钳制后误判少了，但真正闭店时
  仍可能换到很远的店；补一次末站周边的餐厅检索，或给替换加距离上限，留作以后。
- **到站后的出站时间**：车站接驳腿从到站时刻起算（高德方案从车站 POI 起步），没有另加
  下车、出站的几分钟；需要时再按站型补余量，目前没有实测数据。
- **折返比与餐宿动线的多城对照优化**：单城（南京）结果不是普遍质量保证。
