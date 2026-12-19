# AGENTS.md — 维护本仓库的 AI 的操作规范

本文件的读者是**维护这个仓库的编码 agent**。运行时不读它：规划 agent 的行为由
`scripts/plan_agent.py` 里的 prompt 与代码实现，要改行为就改代码，改这里不生效。
下面「Query（规划）流程」「快速管线」等节既是产品行为规格，也是改动时的约束清单。

`wiki/` 是可追溯的背景知识库，`raw/` 是它的证据快照，两者对 agent 都是**只读**的，
由人工维护并提交。维护代码的 agent 同样不写库——你负责查库、补实时数据、给出有来源的
路线方案，以及维护实现这一切的代码，不负责维护知识库内容。

## 维护流程（动手前先读这节）

**文档地图与权威顺序**（冲突时按这个判）：

| 文件 | 管什么 | 备注 |
|---|---|---|
| 本文件 | 只读边界、管线内部约束与实测结论 | 维护约束的权威 |
| `README.md` | 项目形态、快速开始、人工维护脚本用法 | 面向人 |
| `docs/refactor-v2.md` | v2 策展、预算、质量、修订与导出契约 | 当前 Web/API 行为以此为准 |
| `docs/frontend-plan.md` | v1 网页建设记录与旧实测校准 | 历史文档；现行契约见上条，视觉以 `webapp/static/style.css` 为准 |
| `schema/schema.md` | wiki 页面格式、快照命名、互链 | **人工**维护 wiki 时的契约 |
| `session-notes/` | 逐轮交接纪要 | 已 gitignore，不入库 |

**接手与收尾**：先读 `session-notes/` 最新一份再动手，用户要求后写本轮交接；本地留存不提交。
本文件里的实测数字（2 并发、住宿 `business.cost` 全空、farthest-point 种子、折返比阈值…）
是**已验证的结论**，不是待复核的假设；要推翻先给出新的实测证据，别凭直觉"优化"掉。

**验证阶梯**——先跑 `scripts/test_planning_models.py`、`test_curated_pipeline.py`、`test_itinerary.py`
的零网络回归，再按下述管线看产物。现有脚本只覆盖契约、策展和修订，不代替真实多城验收：

1. `--offline`：0 次外部调用、0 次 LLM，只看将发出的调用清单。改取数面先跑这个。
   **它不抽题**：不带 `--needs` 时用固定夹具（绍兴 1 天），要看某一题的取数面必须配
   `--needs '<JSON>'`，否则题目写什么都只看得到绍兴那份清单。网页版的"离线预演"不同——
   请求没带 `needs` 时它仍会花 1 次 LLM 抽需求。
2. `--skip-llm`：跑到阶段 B，把注入模型的上下文写 `.cache/plan_run.md`。
   台账渲染配额、住宿有没有被提到前面、【建议顺序】分天是否合理，都在这里看。
   v2 这一阶段尚未单独输出策展输入/分天结果；需要时应补可观测产物，别靠真实 LLM 反复试。
3. 真跑：curated 默认路径直接出 `final_plan` 并落 `.cache/plans/<plan_id>.json`，不需要 `--json`；
   `--json` 只在 `--pipeline legacy` 对照时决定阶段 C 是否走结构化 prompt。
   **跑之前先翻 `.cache/plans/` 里的既有方案能不能复用**，别为同一题重复烧额度。

CLI 汇总行给的是 `total_seconds / llm_calls / external_calls / degraded / 条目 /
photo/location/path / 景点=x/x/x / 折返比`。逐条验收口径：

- 折线数 **`md5(path)` 去重后的条数**并看 `path_status`（`measured`/`missing`/`cross_city`），
  不能数"有 path 的条目"——一条实测腿会被多个交通段认领。
- 补查有没有真发：legacy 看 `plan.sources.gap_asks`，v2 看工具执行记录；不要靠重跑判断"没查 / 查不到"。
- v2 还要看 `quality.issues`、`budget_summary.known_total/unknown_item_ids`、`sources.repairs`；
  `degraded=false` 只表示结构可解析，不表示时间、餐宿与费用语义都正确。
- `external_calls` 大于 `max_external`（web 入口 32）是正常的：终稿补腿走独立额度。
- `detour_ratio > 1.25` 会写 `route_note`，它是指标不是否决门。
- 城际题另看 `sources.rail.outbound/return`（选班依据：候选、接驳分钟数、可开始游览时刻、余量），
  以及到站/赴站两条接驳段是否 `measured`；`return_transfer_tight`、`intercity_schedule_unverified` 是新增提示码。
- 前端改动要起服务在浏览器里真走一遍：澄清 → 规划 → 方案页 → 编辑 → 保存修订 → 导出 → 历史页。
  改完静态资源 bump `index.html` 里 `style.css`/`app.js` 的 `?v=`，否则浏览器继续吃缓存。

**落盘与提交**：可写 `scripts/`、`webapp/`、`mcp/`、`docs/`、`schema/` 与两份根文档；
草稿和产物写 `.cache/`，交接写 `session-notes/`；`wiki/`、`raw/` 一律不碰。
`.claude/` 是当前未跟踪的本机代理/预览配置，默认不提交；如需入库，先单独审阅并纳入本文件文档地图。
按既有约定**一批改动验收通过就单独提交**，不要把多批混进一个 commit；
提交信息用中文、说清为什么（照 `git log` 的风格）。
**双远端推送规则**：`origin` 推 `main`；`compass-nav` 只推 `llm-guide-agent` 分支，
**不推、不覆盖它的 `main`**（该远端 main 是另一个项目 CompassNAV 的独立初始提交）。
推送前先看 `git ls-remote --heads compass-nav` 确认分支存在且快进，
不要强推覆盖远端任何分支。

**额度与本机安全**：

- 高德/百度千帆是个人免费额度。调试优先用 `--offline`、`--skip-llm` 和 15 分钟同参数缓存
  （`TRAVEL_DEDUP_TTL`，设 0 关闭），不为"把数据补全"扫库。
- `.env` 里是真实 Key（已 gitignore）：不提交、不贴进对话、文档或快照。
- 服务只监听 `127.0.0.1:8300`、无鉴权：不要挂公网，不要改成 `--host 0.0.0.0`。
  重启前先查 8300 的占用 PID——停掉的任务可能留下孤儿进程仍占着端口，
  新进程 bind 失败却看着"服务正常"。

**环境**：`.venv` 是 **Python 3.10**，一切脚本用 `.venv/Scripts/python.exe`（系统 Python 无 `mcp`/`httpx`）。
**不要往 `.venv` 装 `pyvrp`**：它的 Windows wheel 只覆盖 3.11+。约束求解的实跑在独立工作区
`E:\code\pyvrp-trip-demo`（自带 3.12 venv），产物不回写本仓库。
搭建步骤与中文输出注意见下面「工具脚本」「Windows 控制台注意」两节。

## 子代理委派（flash-worker）

`.claude/agents/flash-worker.md` 是**执行单元**。
按任务是否需要判断来委派，目标明确、证据可复核的工作优先交给它：

- 按明确问题清单跨文件搜集证据，回报"路径 + 关键行 + 结论"，不独立决定修复方案。
- 验证阶梯里的机械步骤：跑 `--offline` / `--skip-llm` / 测试脚本，把 CLI 汇总行与报错原样贴回。
- 已经拆好的改代码步骤：文件、改法、验收命令都明确，不需要再权衡。
- 大段产物整理：`.cache/` 日志、命令输出压成关键行清单。

每次委派写清允许修改的文件、禁止事项、验收命令、预期输出与失败回报方式；只并行真正独立的工作，
不让子代理与主会话同时改同一批文件。主会话保留需求取舍、跨模块排错、方案与文档撰写。

## 只读边界（硬约束）

1. 不新建、修改、删除 `wiki/` 下任何文件，包括 `index.md` 与 `log.md`。
2. 不新增、覆盖、删除 `raw/` 快照。`raw/` 的"只增不改不删"是人工维护契约，agent 不参与写入。
3. **不做 Ingest / 收录**：用户要求"把这条路线收录进 wiki"时，说明当前 agent 没有写库权限；
   如确有价值，把建议内容写到 `.cache/` 供人工审核，不要动 `wiki/`、`raw/`。
4. 不运行会写库的脚本：`scripts/raw_snapshot.py`、`scripts/wikivoyage_import.py`、
   `scripts/refresh_wikivoyage.py --apply/--re-render`、`scripts/refresh_wikipedia.py --apply`
   仅供人工维护；
   `scripts/lint_wiki.py`、`scripts/snapshot_digest.py` 只读，可以运行；
   `refresh_wikivoyage.py` 不带 `--apply` 时是纯 dry-run，允许运行；
   `refresh_wikipedia.py` 默认 dry-run，`--preview-dir` 也只写 `.cache/`，允许运行。
5. 规划时只查不改。网页版与 CLI 都走 Query 路径，没有任何写库分支。
6. 时效性敏感信息（门票、营业时间、交通管制、天气结论）一律以本次现查为准；
   `wiki/` 只提供背景与线索，不要把过期页面包装成"已核实"。
7. 高德/百度千帆是个人免费额度：按剩余额度分配调用，不做批量补数，不为"把数据补全"扫库。
8. 网页版只跑在本机 `127.0.0.1:8300`，无鉴权，不要建议挂公网。

知识页格式、快照命名与互链规则见 `schema/schema.md`——那是**人工维护** wiki 时遵守的契约。

## Query（规划）流程

顺序固定为 **先查 wiki → 再用高德/千帆搜索补数 → 最后综合**：

1. 先读导航区（`wiki/index.md` 的"城市/POI/路线"三节，或 `read_index()`）定位相关
   页面，再用 `read_page` / `read_pages` 加载需要的页，不要全库扫读。
2. 库里没有的、以及 `meta.warnings` 点出的（过 `valid_until`、`coord_status: unverified`），
   现场调用 `get_amap_*` / `qianfan_web_search` 补齐，再据此修正结论。
3. 给出规划时区分信息来源：哪些出自 wiki（可追溯、有快照）、哪些是本次现查（只对当场有效），
   不要把现查结果包装成库里的既有事实。
4. 实时决策（今天去哪、带不带伞）永远以 `get_amap_weather`、`get_amap_direction`
   的即时结果为准，wiki 只提供背景知识。

Query **没有写库分支**：不建页、不改页、不动 `index.md`/`log.md`，也不落 `raw/` 快照。
即使用户说"收录/沉淀这条路线"，也只给建议或写 `.cache/` 草稿，由人工维护知识库。

## 维基百科正文（混合来源页）

部分城市页的 `## 背景` / `## 交通` 由 `scripts/refresh_wikipedia.py` 从中文维基百科
（CC BY-SA 4.0）刷新，frontmatter 带 `prose_upstream: wikipedia`、`wikipedia_title`、
`wikipedia_revid`、`prose_hash`；其余章节仍来自 Wikivoyage。Query 读取方式不变。

- 两类正文都只作背景；页面内可能同时存在 Wikivoyage 与维基百科两段署名，不要删。
- `prose_upstream: manual` 的页面不要建议脚本覆盖；人工改写后应显式改成该值。
- 维基百科正文的时效性同样以页面 `valid_until` 为准；过期时仍按 Query 流程现查。

## 只读 wiki MCP（可选集成）

`mcp/wiki_mcp.py` 把 `wiki/` 的读取能力暴露给兼容 MCP 的客户端，**不含任何写操作**，
路径被限制在 `wiki/` 内（`../` 与绝对路径一律 `PATH_OUT_OF_WIKI`）。这是可选集成面，
网页版与 CLI 不使用它，也不依赖任何外部 agent 客户端。四个工具：

| 工具 | 返回量 | 用法 |
|---|---|---|
| `read_index()` | 导航区很小（目前为空，约 300 字符） | 每次规划的第一步，无参数 |
| `search_pages(keyword)` | 15 条内 | 靠索引行定位，别扫全库正文 |
| `read_page(path)` / `read_pages([...])` | 单页 2–5 KB | 后者的批量读用来省调用次数 |

`read_index()` **没有参数**（2026-12-19 起）：只回人工导航区的页面行，`coverage` 给出每一节的页数。
原来的 `scope="seeds"` / `"all"` 已删——这两档返回 **16 万字符**（实测 163,340），文档写了"慎用"，
10 月仍有外部 agent 照样调 `read_index("seeds")`，返回被截断、烧掉一轮零产出；而默认那档在
2026-10-26 回退人工页后返回空内容（实测 0 条），等于白调。现在导航区为空时 `coverage` 与 `hint`
会说明库里有多少种子页、该用 `search_pages`（全索引检索）去命中——规划管线 B1 本来也只依赖
`search_pages` / `read_pages`。回归在 `scripts/test_wiki_mcp.py`（零网络、只读）。
返回的 `meta.warnings` 会把"已过期""坐标未核验"直接说给调用方，调用方据此决定转调高德/千帆搜索。

## v2 受控策展（当前默认，2026-11-19；2026-11-23 模块化）

默认 `run_plan()` 走 `scripts/planning/pipeline.py` → `orchestrator.py`：
A 澄清/B1 wiki/B2 共享取数保持不变，随后只让 LLM 从真实候选 ID 做景点语义策展，
代码负责分天、餐宿、相邻路段、排程、营业冲突、预算与校验。
景点卡片文字由 `introductions.py` 按已选景点读取 wiki 原文，再由 1 次批量 LLM 生成短介绍；
名称归一只允许有限别名且必须唯一命中；不通用拆 `-`/`·`（天一阁·月湖不能拆成天一阁）。
原文不足或调用失败时留空，**不得用网页核价摘要回填**。介绍与价格分别记录
`intro_source` / `price_source`，网页搜索只负责核价。带 `needs` 时正常为 2 次 LLM
（另有澄清则再加 1 次）；`--pipeline legacy` 只作旧行为对照。
**curated 是完整默认路径**：CLI 不带 `--json` 也直接出 final_plan 并落盘；
`--offline` 会按所选管线打印各自的文案（curated 说明"澄清+策展+wiki 介绍，其余代码执行"）。
`sources.llm_calls` 是 A+C+wiki 介绍的真实合计（澄清那次也计入），可用于成本验收；
新方案统一 `schema_version=2`（`budget.enrich_plan` 显式打标），历史文件读取时内存适配不回写。

**模块地图**（2026-11-23 把 2408 行的 plan_agent.py 拆完）：
`plan_agent.py` 只剩 CLI 参数与主循环；实现全在 `scripts/planning/`——
`runtime`（.env/MCP 导入）、`llm`（模型调用+澄清）、`wikilib`（B1）、
`external`+`tools`（B2 取数与执行）、`geo`（距离/分天/开放路径）、
`context`（台账与【建议顺序】装配）、`orchestrator`（curated 编排）、
`introductions`（wiki 景点介绍）、`legs`（折线回查/补腿）、`rail`（12306 去返程选班）、
`schedule`（相邻腿/交通段/逐日排程）、`assemble`（final_plan 适配）、
`legacy/`（旧 C/D/E 对照）。
webapp 从 `planning.pipeline` 导入 `run_plan`/`save_plan`，从 `planning.llm` 导入
`clarify`/`NEEDS_DEFAULTS`，不再 import plan_agent。
新模块职责、编辑/导出与验收记录见 `docs/refactor-v2.md`。

编辑修订写 `.cache/revisions/`，原始 `.cache/plans/` 历史不覆盖；编辑默认 0 LLM/0 外部调用，
新顺序不得冒用旧实测折线。预算只合计有证据的金额，unknown 不等于免费；
策展不能创建候选 ID，网页金额归属有歧义时仍保持待核实。
**人数口径（2026-11-23 起）**：需求带 `party_size`（默认 1，澄清/抽取从对话识别，没提不追问）；
`known_total` 按人数放大成全程总费用——门票/餐饮/市内/城际交通乘人数、住宿按间不乘；
`target` 是全程总预算，`over_budget` 拿总费用比；`budget_summary.scope="party"` + `party_size` 透出，
前端预算卡标"N 人合计"。旧产物无 party_size 按 1 人。

**城际排程（2026-12-19 起，`rail.py`）**：城际题的首日与返程由 12306 的真实车次时刻驱动，
不再是固定值。城际取数（候选、车站检索、定价）走独立额度，与补腿一样不计进 `max_external`。
- **去程**：先拿城市级候选（`options_only`，不查价），把到站换算成台账坐标（台账没有的补火车站类
  检索 `types=150200`，只收车站本体，市区站优先），实测"到站 → 离它最近的已选景点"的接驳，
  按"最早能开始游览"挑车次（并列取晚发车的）。首日换成离到站最近的那一片，以该景点为路径起点。
  只在实测过接驳的几个到站之间比（`RAIL_HUB_CANDIDATES=3`），一班都没测到才按 `HUB_FALLBACK_MIN=30` 估。
- **返程**：末日先按实测腿预排一遍，拿"最后一项的真实结束时刻"再查候选，实测"末站 → 上车站"；
  发车不早于"结束 + 赴站实测 + `RAIL_BOARD_BUFFER_MIN=30`"才算赶得上。一班都赶不上时取余量最大的
  并标 `feasible=false`，审计记 `return_transfer_tight`（余量 <30 分钟 warning、发车早于抵达 error）。
- **车站接驳是时间线里的普通交通段**（带实测折线）：到站行之后、首条本地条目之前，以及返程行之前。
  首日本地行程从"实测到达 + 接驳实测"起排，`DAY_START_MIN=09:00` 从此只是下限。
- **到达日预裁**：11:30–14:00 到先吃饭，14:00 后不排午餐，20:00 后连晚餐也不排；景点须 18:00 前
  游完（必去点保留），排不下的挪到有空位且 `BALANCE_MAX_KM` 内的其他日，否则进 `spare`。
- **选班依据落 `sources.rail.{outbound,return}`**：候选、接驳分钟数、可开始游览时刻、
  `kept/dropped/moved/spare`、`feasible/slack`。判断"为什么选这班"看它，不靠重跑。
  没排上班次的城际行记 `intercity_schedule_unverified`——只在带 `sources.rail` 的 curated 方案上要求，
  legacy 的城际段只是信息条。
- **实测**（2026-12-19 杭州→苏州两日，`degraded=false`，2 次 LLM、64 次外部调用、17.1 s）：
  去程选 G1866 07:27–09:02 到苏州北，接驳 54 分钟，09:56 开始游览；C3062 08:02 就到苏州南，
  但接驳要 137 分钟，G7372 10:03 到苏州站、接驳 34 分钟，都排在其后。返程末日 18:00 结束、
  赴站 41 分钟，选 19:47 的 G8301。折返比 1.02/1.03。
- **草稿的餐次同样钳制**（同日修）：营业冲突原先按未钳制的草稿时间判，晚餐落在 15:30–16:30 的
  午休段，附近"午休到 17:00"的正餐店全被判冲突，换成全城唯一全天营业又没用过的一家——
  苏州实测换到 44 公里外的农家乐，首日折返比 1.9、22:13 才到酒店。钳制后同一题折返比 1.02。
- **四城复盘后的修正（2026-12-19 第一批）**——12-08 四城基线暴露、此前一直没动的短板：
  - **wiki 取词读城市页全文**（`wiki_sights`）：景点表排在页面末尾，11-03 背景/交通换成维基百科长文后
    起点到了 4800 字以后（苏州 4913、成都 5214、武汉 4794，此前 1550~1805），而首屏页只注入约 4200 字。
    照着注入块解析，四城取词**全是空**——武侯祠、杜甫草堂、黄鹤楼从没进过台账，景点候选只剩
    `{city}景点` 那 10 条加主题词，这才是"代表性不足"的来源。现在取词时本地读城市页全文，注入模型的块照旧截断；
    车站、机场行不取（站名有专门检索）。同一个检索词只发一次（"火锅"既是核心词又是主题，成都实测发了两次）。
  - **补腿上限随天数走**（`leg_topup_cap` = 5×天数 + 2，下限 10）：每天 2 个景点加两餐、非末日再住一晚，
    相邻对至少 11 条，固定上限 10 必截末日——12-08 武汉截 1 条、杭州截 2 条，三日题不可能 `degraded=false`。
    legacy 对照路径仍是 10。
  - **B2 给后面留额度**（`gather_external(reserve=…)`，curated 传 `6×天数−1`）：核价与就近补查排在 B2 之后、
    跟它共用 `max_external`。wiki 取词恢复后 wave1 多了 2~7 次 POI，不留的话三日题的主干路段会把核价挤到
    只剩三四次（成都 wave1 15 + 天气住宿 2 + 路段 10）。额度用尽是 0 条——`pick_legs` 把 `budget<=0` 当"不限"，
    不能把 0 传给它。
  - **餐宿就近补查**：选出的午餐/晚餐离当天景点超过 `NEARBY_MEAL_KM=2`（或没有候选）时，以当天景点中心
    做一次 2 km 餐饮周边搜再重选；住宿按"末站→酒店→次日首站"绕行超过 `NEARBY_HOTEL_KM=4` 触发，围绕次日首站搜。
    每天至多 2 次，计入 `max_external`，且只能用核价预留之后的额度；发了哪些落 `sources.nearby_searches`
    （只记真正发出去的）。依据：四城台账里餐饮只有 10 家左右且扎堆，餐宿离当天景点 1.5 km 内的日子折返比
    多在 1.0~1.2，4 km 以上 1.9 以上。
  - **选餐三条**：① 先看这个时段营不营业（`SLOT_WINDOW`，与钳制、到达日预裁同一组边界），一家都不营业才放开；
    ② 冷饮店、咖啡厅、茶艺馆、糕饼店、甜品店不当正餐（`NOT_A_MEAL_RE`），营业替换同样不换成它们——
    就近补查把这一片的店都捞进台账后，蜜雪冰城（人均 8 元）成了午餐、咖啡厅成了晚餐（武汉实测）；
    小吃快餐不在其列；③ 先分远近两档、同一档里有价的在前——已知价的候选此前一律排在未知价前面，
    凌波门旁搜到了馆子，晚餐却排到江对岸 5.4 km 外一家人均 8 元的烧饼铺。
  - **营业替换有距离上限**（`REPAIR_MAX_KM=3`）：附近没有营业的同类候选时保留原安排并写进 `curation_warnings`，
    冲突照旧由审计报出来，不再换到全城唯一开着门的那家。
  - **核价的几处假阳性**：实体与价格的连接段不许跨右括号、末尾不能是别的费用类别（"…苏州博物馆免-费)、
    餐饮约240元"的 240 是餐饮费，被当成本馆门票，两人多算 480 元）；类别词剥完只剩城市名的不当别名
    （苏州博物馆→"苏州"）；汉字之间的连字符去掉（"免-费"是软文拆字，否则"绑定免费"认不出）；
    房产挂牌页不是酒店（"滨湖大厦|…133.91平方米 产权性质"的挂牌价被当成房价，一间 17183 元）；
    单价有可信上限（门票 1000、每晚 5000），超出只留证据不入账。
  - **策展 prompt 写明数量**：每天选 3 个、至少 2 个。成都实测只选了 4 个（上限 9），分完就是 1/2/1。
  - **实测**（2026-12-19 成都→武汉三日，12-26 出发，2 人，三次各跑一次）：策展选 8~9 个，景点 2/3/2~3
    （12-08 是 3/2/1）；补腿 13~14 条零截断，`degraded=false`（12-08 末日缺 1 条）；六顿饭离当天景点
    0.1~1.9 km（12-08 第二天两餐 8.4 km、末日 11.5 km）；折返比 1.0/1.21~1.47/1.02~1.31（12-08 1.42/1.85/1.0）；
    黄鹤楼、湖北省博物馆进了台账并被选中，各得一段 wiki 介绍。前两次各暴露并修掉一处：饮品店当正餐、
    房产挂牌价当房价（17183 元直接把方案打成超预算）。
- **四城复盘后的修正（2026-12-19 第二批，预算与语义正确性）**——清单与依据见 `session-notes/2026-12-19.md`
  第八节；每条都有零网络夹具（`test_curated_pipeline.py` 的 `test_batch2_*` 七组）：
  - **预算限额做实**：景点核价提到选餐宿之前（景点集合在分天/去程选班后已定），去程选定车次后立刻
    按"具体车站+车次"定价一次、后面复用不重查；`planning_budget_limits(tickets=, outbound_fare=)`
    用真实门票小计与去程车票算限额，删掉全仓库没人写入的 `ticket_price` 读取（小计恒为 0，
    12-13 杭州人均上限 166.67、349 元的馆子照样被选）。超限候选按价格从低到高选最便宜的并写进
    `curation_warnings`（软约束，不是过滤）；无证据的景点记 `ticket_unknown`，不当 0 元。
    `hospitality_for_day` 因此改返回 `(选择, 提示)` 二元组。
  - **菜系偏好**：题目里"当地/本地/特色/地道 + 美食/小吃/菜/风味"确定性记 `prefer_local_cuisine`
    （`requirements.has_local_cuisine`，在核心词追加进 themes 之前判断，不追加检索词）；
    选餐时外国餐厅/西餐/日料/韩料/东南亚菜/酒吧/咖啡厅/茶艺馆排在本地菜后面（`FOREIGN_CUISINE_RE`）。
    核心词降频：同一核心词每天最多优先一顿（`preferred_cores`，成都实测六顿全是火锅）。
    评分 <4.0 的馆子降权不剔除（`LOW_RATING`，治"夜上黄鹤楼"被标成中餐厅 3.9 分当晚餐）。
  - **酒店连续性与选址**：选址先看离次日首站近，绕行只是次级判据；优先沿用前一晚的酒店，
    除非它离次日首站比最佳新候选远 `HOTEL_KEEP_SLACK_KM=2` 以上；沿用写进 `curation_warnings`。
    12-08 四城三道多日题都是两晚换两家；12-19 武汉按绕行最小挑到中间的店（离当天 6.4 km、离次日 5.1 km）。
  - **步行腿记 0 元**：`leg_index` 里 walking 且有实测时长的腿 `fee=0`，不再进 `unknown_item_ids`
    （12-19 苏州 4 条步行腿顶出 4 个假未知项）。没测到时长的仍是未知——缺数据不等于免费。
  - **介绍别名**：`_aliases` 剥完城市前缀只剩纯类别词（"博物馆"）或"单字+类别词"（宁波博物院→波博物馆）
    的不当别名；`match_entry` 多命中时优先去括号后的精确名——`苏州博物馆(本馆)` 对上 wiki 的"苏州博物馆"，
    不再与"苏州博物馆西馆"一起被判歧义。`test_cross_city_matching` 那组防错配断言照旧全过。
  - **餐前空档**：餐次被钳到开饭时刻产生的等待，先补给紧邻的前一个景点（至多 `PRE_MEAL_EXTEND_MAX=60`
    分钟），剩下的写进餐次 tip；前一站与餐次之间的腿没实测（`path_status=missing`）就不延长——
    那条腿没有自己的时刻，补一个等于编。被拉长的景点后面那条实测腿的起止跟着后移。
    12-19 苏州末日曾空等 108 分钟、武汉第一次空 152 分钟。
  - **千帆 QPS 429 重发**：`tools.run_one` 对 `RATE_LIMIT_SEARCH_QPS` 按高德 CUQPS 同样退避重发
    （0.6s、1.2s，至多第 3 次）。日配额用尽（`QUOTA_USER_DAILY_FREE`）不是限流，不重发。
  - **返程次日到达提示**：跨午夜到达时行内 tip 写"夜行车次，次日到达"，审计记 `overnight_arrival`
    （warning）。12-19 武汉实测 D7 汉口 22:00–成都东 07:54，等于多出一晚。
  - **薄日补位（安全网）**：分天后仍不足 2 个景点的那天，`routing.backfill_thin_days` 从当天备选与
    台账未选的本市景点（风景名胜/科教文化）里取最近的补上（`BALANCE_MAX_KM` 以内），落
    `sources.routing.backfilled`。第一批三次真跑都没有薄日，这条只由零网络夹具覆盖。
  - **验证**：零网络回归 34 组（`test_planning_models` 7 / `test_curated_pipeline` 19 /
    `test_itinerary` 1 / `test_web_search` 4 / `test_wiki_mcp` 3）；四城 `--offline --needs` 清单不变。
    **真跑被千帆日配额挡住**：2026-12-19 探测返回 `QUOTA_USER_DAILY_FREE`（Daily free quota exceeded），
    核价拿不到价，真跑成都一题与四城完整复验顺延到额度恢复后。本批的排序/连续性/空档/别名/重发/
    次日到达都由零网络夹具覆盖，真跑尚未验证。
- **已知边界**：接驳腿从到站时刻起算（高德方案从车站 POI 起步），下车出站的几分钟没有另加；
  住宿取价仍是检索面问题（千帆对酒店房价基本不给可归属数字）；返程赶不上改次日返程尚未设计
  （要改天数结构，等有真实案例再说）。千帆 `RATE_LIMIT_SEARCH_QPS` 已按 CUQPS 同样退避重发；
  夜行车次已给"次日到达"提示（见上）。
修订写 `.cache/revisions/<plan_id>/<n>.json` 与 `latest.json`；过期 `base_revision` 必须 409，
详情默认读最新修订，`/revisions/0` 永远保留原方案。替换候选项由前端从 `edit_candidates` 提供；
**后端目前只校验候选结构，没有校验其确属该快照**（自用本机，列入 `docs/refactor-v2.md` 长期待办）。
移动/替换会把旧实测腿标 missing，删除条目尚不会；编辑不会自动重排时间或补测新腿
（前端路线自定义与自动重排同属长期待办）。文档不得写成已实现这些未完成能力。

## 快速管线（scripts/plan_agent.py，legacy 对照）

自由形式的 agent 多轮工具调用，大头时间花在"想下一步调哪个工具"上；而这类题目的取数顺序
基本固定。所以本仓库自带一条固定顺序的管线：模型只在澄清、初稿、补查、终稿四处出场，
取数与排版交给代码。网页版直接复用同一条管线，不另写流程。

```
.venv/Scripts/python.exe scripts/plan_agent.py "题目原文" --pipeline legacy [--json] [--date 2026-10-08]
    # A 澄清+抽取 → B1 本地读 wiki → B2 取数（POI+千帆搜索同波，天气+路段排其后）
    # → C 初稿 → D 补查清单 → E 终稿 →（--json 时）F 转 final_plan
    # 默认 4 次 LLM（澄清+抽取/初稿/补查/终稿）；多日题分块失败会再加 1 次按天整理
    # --offline 看调用清单；--skip-llm 只跑到 B；--needs '<JSON>' 跳过抽取；--json 出结构化方案
    # 信息不全时不规划：终端里交互式追问；脚本里 --no-prompt 打印问题清单并以退出码 3 结束，
    # 带 --answer '你的回答'（可重复）续答；--no-clarify 关掉闸门回到旧的一次出方案
```

要点（改动前请先读这段）：

- **A 阶段是"澄清 + 抽取"的一次调用**（`clarify()`）：五项（目的地/起点/时间/预算/偏好）只要还有
  `unknown` 就不进 B，直接返回 `{"stage":"clarify", "missing":[…], "questions":[…]}`。
  状态定义：明确说过 = `stated`，用户表态"不限/都行/你看着安排" = `waived`，没说 = `unknown`；
  **目的地不许 waived**（没有地名规划无从谈起）。`missing` 由代码算，不信模型自称"齐了"：
  模型漏问的槽用 `CLARIFY_SLOTS`/`CLARIFY_ASK` 兜底，追问已明确的槽丢掉，一次最多 3 问、按固定优先级排。
  题目本来就写全时它取代原来的抽取，**不多花一次 LLM 也不多花时间**。
- **关思考**：请求体带 `thinking={"type":"disabled"}` 与 `reasoning_effort="minimal"`。
  第三方 OpenAI-compatible 客户端不保证透传这个字段，所以由仓库内的 `llm()` 统一控制。
- **弱化版不再内置配额**（③已删）：`--max-external 0` 表示不限，路段也不限条数。
  **但外部调用要按剩余额度分配**：`webapp` 入口传 `max_external=32`，`gather_external` 把剩余额度
  当 `pick_legs` 的预算、`run_plan` 再按剩余额度限补查轮——早先只截 POI 时，一题绍兴跑出过 30 次。
  curated 另给后面的核价与就近补查预留 `6×天数−1` 格（`reserve`，从路段预算里扣），见 v2 节。
- **并发只能是 2**：`run_calls()` 用 `min(2, len(calls))`。高德个人 key 的并发上限是 3，
  实测 6 并发一波挂 5 条、3 并发挂 2 条（`CUQPS_HAS_EXCEEDED_THE_LIMIT`，是限流不是没数据），
  2 并发才 0 挂；`run_one` 另对 CUQPS 重发一次兜底。
- **票价拿不到**：v5 的 POI 只有 `business.opentime_week` 与 `business.rating` 可靠，
  `biz_ext.price/cost` 对景点是空的，`business.cost` 是**人均消费**（沈园实测给 163 元，真门票 40 元）——
  **餐饮**可以当人均参考（成都实测 6 条餐 19~133 元），**住宿拿不到**（成都 `{city}酒店` 检索回来
  8 家酒店 `business.cost` 全空，只能留待核实），景点票价必须现查网页。开放时间/评分要带
  `show_fields=business,photos`。
- **取数面按"类别"铺**：必去点/车站/高铁站/wiki 景点/主题词之外，多日题补一次 `{city}酒店`、
  没有美食主题时补一次 `{city}餐厅`——否则 prompt 要求的"餐饮、住宿"根本没有台账条目可抄，
  模型会编一个名字（成都实测两天都写"成都美食汇"，坐标与照片全丢）。
  台账注入模型时是**按检索词配额**渲染的（每个检索词 6 条、交通类 4 条、总 44 行），
  不是全局前 30 行：先到先得会被 `{city}站` 捞回的十几条地铁站占满名额。
  34 行顶到过（宁波实测正好渲染 34 行、后面还有内容被砍），行数是输入侧、
  多几百字符不影响耗时——**瓶颈在最后一轮的解码，`PLAN_CHAR_LIMIT` 别跟着放宽**。
  同样放宽的：路段链 `chain_cap` 6 → 10（终稿每天 5~6 站，6 个点的链盖不住，
  实测请求 7 条路段却有 11 条交通段）、web 软上限 24 → 32、
  `forced_gap_asks` 6 → 8、必去点与主题词的检索 `[:2]` → `[:3]`。
- **住宿还要一次按半径的周边搜**（`types=100000`，中心取 `lodging_center()` 的 medoid，
  半径 4 km）：`{city}酒店` 是全城检索，宁波连着两次捞回**溪口（30 km 外）**的宾馆，
  模型把它排进当晚，第二天等于从溪口出发。周边搜回来的市区住宿在台账里排在**最后**
  （第二波才回来），台账名额轮不到它——所以渲染前要把"离游览区最近的至多 5 家"提到前面，
  并且半径卡空时要退回"只按最近几家"，宁可留远的也不一条都不给。
- **游览顺序由代码算，模型照抄**（`suggest_order()`）：直线距离（`km_between`，0 次外部调用）
  → 同地点有限合并（`merge_same_place`：仅明确设施后缀/完全同名别名；不能凭任意名称包含、共享三字或
  近距 400 m 单独合并独立命名景点，must_visit 和策展点保留）
  → 离群点先摘掉（到其它点都 >10 km 的另列 `outliers`，不占一天也不硬挪进某天）
  → k-means 分天（k=天数，确定性；**种子用 farthest-point**，别改回"按经度等距取点"：
  成都实测 9 个候选点里老城 5 个、南部新区 4 个，等距取种三颗全落进老城，分出 1+4+4，
  平衡又把 7 km 外的金融城双子塔搬进老城那天 → day1 成 11.6 km 的折返链。
  换 farthest-point 后同一题变成 4.5/4.1/9.3 km，且 7178 组管线真实输入里再没出现"某天分空"）
  + 条数平衡（最空的组先补、donor 挨个试；只搬 `BALANCE_MAX_KM` 以内的点，
  溪口那种不为凑条数搬家）→ 每天开放路径
  （`open_path`：最近邻 + 2-opt，**试遍起点**，只按经度钉首点实测多出 3 km）。
- **每天景点 2~3 个是上下限，两个都由代码兜**（`SIGHTS_MIN/MAX_PER_DAY`，不含餐饮住宿交通段）：
  候选先摘离群点、再按"必去 → 这道题点名的检索 → 评分"截到 `3×天数`（不截的话一次
  `{city}景点` 带回的儿童公园/文化广场会把建议链铺到 21 km，模型只抄其中一段）；
  几何挡住平衡、某天仍超 3 站时，多出来的另列 `spare`（"当天排不下的备选"），不塞进某天。
  下限给不出两天各 2 站时记进 `thin_days`，【建议顺序】里那句"从【POI】另挑 类=风景名胜
  /科教文化 补上，别把当天留给一顿午饭"是**明说给模型的**——day2 排得薄原先是靠用户目视发现的。
  模型自己往某天塞第 4、5 个景点时由 `cap_day_sights()` 裁（prompt 规则 2e 拦不住，
  上海实测 day2 写了 5 个、当天折返比 1.94）：留哪几个按**当天这几个点走一遍的最短开放路径**选，
  不是按评分——第一版按"在建议链里 → 评分"留，三天折返比反而从 1.63/1.94/1.40 顶到 1.89/2.04/1.92，
  因为模型多写的往往是同一片区的近邻，删掉它们等于留下散落全城的高分锚点。
  **这一步必须排在 F 补腿之前**（`run_plan` 里那道 pre-pass）：裁掉景点要把它两侧的腿缝回相邻
  两个留存点，排在后面的话等于删条目顺便删折线（上海实测同一天裁之前 4 条线、裁完只剩 2 条）。
  每天的 `sights`（同地点先合并后计数）进 JSON，CLI 汇总行跟着报 `景点=3/3/3`。
  验收仍看 `detour_ratio`（实走 ÷ 最短可达，>1.25 写 `route_note`）——它是指标不是否决门。
- **台账不收关门的店**（`POI_CLOSED_RE`，在 `collect_pois` 就拦）：高德把停业状态写进名字里，
  上海实测 `老城隍庙小吃广场(豫园路店)(暂停营业)` 进了台账、于是被 day1 与 day3 各排了一次午餐。
  台账是候选池，池子里不该有关门条目。
- **缺口由代码算，不靠模型自觉**（`forced_gap_asks()`）：扫初稿，台账里没有的点必发一次
  `get_amap_poi_search`，景点/住宿/餐饮在台账里没价格就必发一次千帆搜索（v5 无票价字段、
  住宿 `business.cost` 实测全空，只能现查网页）。宁波实测：**模型自己给的清单 0 条、代码算出 6 条**，
  之前"罗城免费与否、宾馆房价"全是"没查"而不是"查不到"。
  补查轮真正发出去的清单现在落在 `plan.sources.gap_asks` 里（工具 + 参数截 160 字），
  下次判断"没查 / 查不到"直接看这份产物，别重跑：宁波实测 `汉庭酒店(儿童公园地铁站店)`
  这条**发了两条查询**（这一家的具体名 + 海曙经济型酒店均价），网页搜索只给到别的分店的价
  （"汉庭宁波火车站店 198 元/晚"）——那是另一家店，不能搬进 `cost`，卡片就照实写"房价未实测"。
- **餐宿 tip 里那句"人均"必须带数字**（`normalize_people_tip()`）：`cost` 有值时把
  "人均参考未实测"改口、把只剩"人均参考"四个字的补成"人均参考 100 元"——
  金额本来就在（多数来自台账人均），只写在展开的详情里看上去就像数据缺失。
  `cost` 为 null 时那句"未实测"是真话，必须留着。
- **`wiki_sights` 只认目的地城市的页**：知识块里混着出发地城市与邻市页（`search_pages` 整行匹配），
  照单全收会拿"乌镇/西栅/南湖"去宁波检索，而 `wiki/pois/宁波博物馆.md` 这类真候选反倒没被拿去换坐标，
  结果第二天条目全没坐标、地图上只剩第一天。POI 页的标题优先于城市页 see 表，多日题取词随天数放大。
  **取词读城市页全文**（2026-12-19 起）：景点表在页面末尾，注入块只给首屏约 4200 字，看不到表
  （11-03 换维基百科长文后四城取词全空，详见上面 v2 节"四城复盘后的修正"）。
  配套：`wiki_bundle` 的首屏页预算固定给 4000 字（旧算法在 8 页时算出负预算、被兜成 600 字，
  城市页连带票价的 see 表都被截没）——这份预算只管注入模型的块，不再影响取词。
- **折线回查：坐标是终审**（`match_leg` + `leg_index` 的 `a_coord/b_coord`）：模型写
  "宁波站→天一阁博物院"，路段链上却叫"宁波火车站/天一阁"，所以先按台账坐标比；
  **两端都解析得出坐标却没这条腿 = 没测过，返回 None**，不许再按名字猜。
  名字兜底只服务解析不出坐标的简称，且要求两段各自在正确方向命中（反方向不给，方向箭头会画反）。
  一条实测折线不能分给两段（`claimed`）——宁波栽过：`宁波站→宁波站南广场地下停车场` 这条 300 m 步行腿
  同时命中了四段带"宁波站"的交通段（"宁波站"既是起点又是另一端的子串），
  于是"9/10 有折线"实际只有 2 条线。**验收数折线要用 `md5(path)` 去重后的条数和 `path_status`，
  不能数"有 path 的条目"。**
  `path_status` 三值：`measured` / `missing` / `cross_city`，城际段本来就测不到，前端要分开写。
- **终稿成形后还要补腿**（`planning/legs.py` 的 `adjacent_leg_calls()`，legacy 的阶段 F）：`pick_legs` 那条链是在方案成形
  **之前**按台账最近邻铺的，模型自己插进来的餐饮/住宿与"从到达枢纽出发的那一段"从来不在里面——
  宁波实测 11 条交通段有 5 条根本没发过请求，**加外部额度治不了这个**。
  做法：读交通段自己写的"甲→乙"，两端都能 `resolve_ref` 出台账坐标、又没测过的才发
  （legacy 上限 10 条；curated 的上限随天数走，见 v2 节。2.5 km 内 walking 否则 transit 带 adcode）。
  **配对必须用 `match_leg` 同一套解析**：改成按"非交通条目顺序推相邻对"实测会漏——
  模型声明 `宁波站→天一阁·月湖`，而那个序列里中间夹了餐厅，两边都测不到。
  补腿走自己那份独立额度、不计进 `max_external`（direction 是日配额 5000 的便宜接口），
  所以一次方案的 `external_calls` 会看到 32 → 37 这种数，不是 bug。
- **城际段只是信息，不是路径**（2026-10-19）：不检索出发地坐标、不请求"出发地→枢纽"的跨城
  direction 腿（高德给这种 OD 只给得出"地铁1号线>5号线…169 分"，模型照它编过高铁车次），
  车次与票价一律走那条千帆搜索查询。`origin_point` 字段与前端的"起"标记已删——地图只画目的城市；
  对应的交通段用 `path_status:"cross_city"` 显示成"城际段不实测折线"，而不是"路线待实测"。
- 阶段 C 的 system prompt 强制紧凑格式（每段一行、禁止复述工具返回、总长 ≤1000 字），
  最后一轮输出是主要耗时来源，别把它改成自由长文。
- **结构化输出走 `--json`**：让模型直接给 `{"days":[{"day","theme","items":[…]}]}`，
  照片/坐标/评分由 `ledger_lookup()` 按条目名回查高德台账（**精确优先，模糊只在唯一候选时认**，
  否则"沈园"会命中 4 家沈园堂酒店），折线由 `leg_index()` 从 direction 的 polyline 拼出来。
  解析失败回退 `degraded:true` + Markdown 原文。
- 需要模型凭据：仓库根 `.env` 的 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`（见 `.env.example`）。

## 网页版（webapp/）

`webapp/server.py` 是薄后端（FastAPI，只跑在 `127.0.0.1:8300`，**无鉴权，不要挂公网**），
只做四件事：跑管线出 JSON、保存/读取本地修订、下发地图 JS key、托管 `webapp/static/`。
规划逻辑一律从 `planning.pipeline` 导入 `run_plan()` 复用（不要在 webapp 里另写一份流程）；
澄清用 `planning.llm.clarify` 与 `NEEDS_DEFAULTS`，落盘用 `planning.pipeline.save_plan`。

```
E:\code\LLM-guide-agent\.venv\Scripts\python.exe -m uvicorn webapp.server:app --port 8300
```

- 端点：`POST /api/chat`（多轮澄清：`{sid?, message, date?}` → `{sid, ready, missing, questions, needs}`，
  会话落 `.cache/chats/<sid>.json`，`GET /api/chat/<sid>` 刷新后接着问）、
  `POST /api/plan`（**阻塞**返回 final_plan，`offline:true` 返回调用清单且 0 次外部调用；
  澄清齐了要带 `needs`+`turns` 回来，否则阶段 A 会又抽一遍）、
  `GET /api/job/running`（等待期间看阶段）、`GET /api/plan/<job_id>/status`、
  `GET /api/config`（`AMAP_JS_KEY`/`AMAP_JS_SECURITY_CODE`，缺失返回空串让前端隐藏地图块）、
  `GET /api/plans`（读 `.cache/plans/` 最近 20 条原始方案）、
  `GET /api/plans/<plan_id>`（内存适配预算/质量；有修订时返回最新）、
  `GET /api/plan/<job_id>`（已完成任务结果，进程重启后不保留）、
  `PUT /api/plans/<plan_id>/revisions`（`base_revision + operations` 新增修订，冲突 409）、
  `GET /api/plans/<plan_id>/revisions/<n>`（指定修订，`0` 是原始版本）。
- 前端首页是**行程海报 + 对话卡**的双栏：左栏讲清规划依据，右栏是气泡流与输入区；
  顶部槽位条实时显示五项需求（目的地/起点/时间/预算/偏好）的已填、待确认、不限状态。
  `ready=false` 期间"开始规划"按钮一直禁用，追问的可点短答案来自 `questions[].options`。
- 方案页是"行程单"：封面、地图、逐日时间线、分类预算、质量提示、可展开详情与来源清单；
  支持本地修订编辑和 JSON/文字 PNG/打印 PDF；历史页平铺最近 20 条原始方案。
- `POST /api/plan` 仍阻塞返回，进度轮询新增 `events`（`sequence/stage/state/message`），
  不是 SSE/WebSocket、游标增量事件或取消任务；240 秒超时不会取消后台线程。
- 结构化修改 bump `index.html` 的 `style.css`/`app.js`/`export.js` 三个 `?v=`，避免吃旧缓存。
- 每次跑成功的方案落 `.cache/plans/<plan_id>.json`（gitignore 内）。
- **web 走的是 Query 路径，没有写库分支**：不动 `wiki/`、`raw/`、`index.md`、`log.md`。
- API 契约以 `docs/refactor-v2.md` 为准；`docs/frontend-plan.md` 是 v1 建设记录与旧实测，
  其中 MAX_EXTERNAL_WEB=24、只展示不编辑、A~F 全文生成与 M1~M5 验收均为历史，不作为现行约定。
  2026-10-20 的视觉重构已替换该文档第 4 节的旧配色与布局，以 `webapp/static/style.css` 为准。

## Lint（只读核查）

触发：用户要求"检查知识库"，或某页面被 Query 使用时发现存疑字段。

1. 跑 `.venv/Scripts/python.exe scripts/lint_wiki.py`，检查过期 `valid_until`、frontmatter、
   断链、脚注与孤立页面。
2. 把问题清单整理给用户；**不要更新页面、不要改 `log.md`**。修复由人工维护并提交。
3. 被 Query 用到的存疑字段，在本次方案里现查现用，并把"这是现查结果"标清楚；
   不要顺手把新结论写回 `wiki/`。

## MCP 工具约定

- `.mcp.json` 中的 `travel` server 即本仓库的 `mcp/travel_mcp.py`（FastMCP stdio，
  用项目自己的 `.venv`），工具统一返回 `{ok, error_code, error_msg, query, data, meta}`；
  `ok=false` 时读 `error_msg` 并向用户说明，不要盲试参数。
- 依赖环境变量 `AMAP_API_KEY`、`QIANFAN_API_KEY`（兼容别名 `BAIDU_API_KEY`）；两个 Key 统一放在
  仓库根 `.env`（已被 `.gitignore` 排除，且 `travel_mcp.py`
  启动时会自行加载，因此 `.mcp.json` 里不需要再写 Key）。
- `get_amap_direction` 默认已带 `show_fields=cost,polyline,navi,tmc`：v5 只有请求 cost
  才返回 `paths[].time` 与 `transits[].cost.duration`，**不要再为拿耗时重发一遍**。
  **transit 的 `city1`/`city2` 只认 adcode**：传"成都"直接 `INVALID_PARAMS`（0 条方案），
  传 `510100` 才给 5 条——同一对坐标实测。
  polyline 的实际位置随 mode 变（`paths[].steps[].polyline`、transit 的
  `segments[].walking.steps[]` 与 `segments[].bus.buslines[]`），要按出现顺序递归收集，别认死路径。
- `get_amap_poi_search` 可选 `show_fields`（默认 None 保持旧行为）。要评分/开放时间/照片就传
  `business,photos`——**键名是复数 `photos`，传 `photo` 不报错但静默不给**；
  拿到的 `photos[].url` 是 `http://`，本机实测 http 超时、同 URL 换 https 才 200，落地时记得升级。
- `qianfan_web_search` 是网页现查入口（2026-12 起替换额度用尽的秘塔）：
  `POST https://qianfan.baidubce.com/v2/ai_search/web_search`，`Authorization: Bearer <Key>`，
  请求体 `messages/search_source=baidu_search_v2/resource_type_filter[].top_k`。
  **查询按 72 单位限长**（中文/全角算 2、ASCII 算 1），超长整条拒绝，工具层自动截断，
  响应里 `query.sent_q` 是实际发出的查询。返回 `references[]` 由工具层归一成
  `data.webpages[]`（title/url/snippet/summary/date/website/content），
  默认不把整页 `content` 带进上下文（`include_content` 才带，截到 `QIANFAN_CONTENT_CHARS`）。
  错误分档：HTTP 非 200 → `UPSTREAM_HTTP_ERROR`；200 里带错误码且无 references →
  `UPSTREAM_BUSINESS_ERROR`；空结果 → `ok=true` + `UPSTREAM_NO_RESULT`。
- `get_train_ticket` 是城际车次/时刻/席别票价入口（2026-12-13 起）：12306 网页端接口
  （init→leftTicket/query→queryTicketPrice），**非官方开放 API，自用低频，不做购票/抢票/批量补数**。
  实测结论：匿名可走通；四城 8 OD 串行 17 请求 2.8s 零风控；**Referer 必须带与查询匹配的
  `linktypeid=dc&fs=站名,码&ts=站名,码&date=日期`**，否则换日期一律返回 HTML 错误页
  （"网络可能存在问题"）——那是参数校验不是风控，别误判成被封；查询路径会变
  （query/queryZ/queryG…），每次从 init 页 JS 读 `CLeftTicketUrl`，不许写死。
  城市名有城市级电报码（杭州=HZH、苏州=SZH），站码表进程内缓存。预售期 15 天，
  超期返回 `UPSTREAM_OUT_OF_PRESALE`，调用方降级网页搜索。座席代码 O=二等座、M=一等座、A9=商务座，
  值是 `¥133.0` 字符串要清洗。
  **城市级查询会列出全地级市范围的车站**（2026-12-19 实测杭州→苏州 158 行）：同一班车按乘车区间
  拆成多行，行内 f[6]/f[7] 是本段的上/下车站，f[4]/f[5] 才是列车始发/终到。按发车先后挑首班
  会挑到 G3272——07:05 发、09:18 到**常熟**（离苏州老城几十公里），上一轮验收把它当成了"去苏州"。
  所以默认班次只在"站名以到达城市名开头"的行里挑；`data.options` 按"上车站→下车站"各留 4 班、
  上限 24，到哪个站离景点近由规划端按坐标挑。
  规划端先 `options_only=true` 拿候选（不查价），挑好后用 `from_city`/`to_city` 传**具体车站** +
  `train` 再查一次拿价，只取"这个上车站 → 这个下车站"那一行（实测杭州东→苏州 查 G7372：
  到苏州园区 09:50 是 ¥124，到苏州站 10:03 是 ¥128）。`depart_after` 取它之后最早的班次，
  没有更晚的返回当天末班，来不来得及由调用方按时刻判断。
  网页搜索对"X到Y 高铁 二等座 票价"基本只回
  巴士新闻与票价政策（四城 8 条城际段 0 可靠取价），这条工具是城际定价主来源。
- 若 `QIANFAN_API_KEY` 缺失导致 `ok=false`（`MISSING_QIANFAN_API_KEY`），可退回使用 agent
  内置的 WebSearch/WebFetch 补当次信息，但要在回答里注明"本次用内置网页检索代替千帆"，
  且不要落 `raw/` 或写 `wiki/`。
- 两个 server 的工具返回都是**单份紧凑 JSON**（无缩进，且不带 `structuredContent` 重复体）。
  直接返回 dict 会让 FastMCP 同时吐两份，实测一次规划 24 次工具返回 827 KB → 310 KB；
  上下文长度就是模型往返耗时，所以别把工具改回返回 dict。
- **同参数 15 分钟内复用缓存**（`TRAVEL_DEDUP_TTL` 秒，设 0 关闭）：命中时不请求外部接口，
  返回体 `meta.reused_call` 说明复用自第几次调用。只有成功结果才缓存，失败一律真发重试。
  POI 检索换了关键词但命中同一地点时，条目带 `seen_in_call`、全重复时 `meta.note` 会明说，
  据此停止重复检索。

## Windows 控制台注意

脚本输出中文时先 `sys.stdout.reconfigure(encoding="utf-8")`；Git Bash 里一般可直接读。
从 cmd 或重定向到文件仍可能乱码，需要人工阅读的报告一律写 UTF-8 文件再用 Read 查看。

## 工具脚本

跑脚本一律用项目自己的虚拟环境解释器（系统 Python 无 mcp/httpx）：

```
# 只读，agent 可用
.venv/Scripts/python.exe scripts/snapshot_digest.py <快照或目录>... -o .cache/digest.md
.venv/Scripts/python.exe scripts/lint_wiki.py
.venv/Scripts/python.exe scripts/refresh_wikivoyage.py            # 月度刷新 dry-run（自动下载 latest 转储）
.venv/Scripts/python.exe scripts/refresh_wikipedia.py             # 维基百科正文 dry-run（API 增量）
.venv/Scripts/python.exe scripts/refresh_wikipedia.py --only 宁波 --preview-dir .cache/wp-preview
```

`snapshot_digest.py` 是读快照的唯一正确方式：它把网页搜索返回（含旧秘塔嵌套 JSON）摊平、
把高德的 `paths[].cost.duration` / `transits[].cost` 摊平成一行一条，写出 UTF-8 文件。
**不要临时手写解析代码**——返回结构有四种且键名不直观（搜索结果是 lowercase `webpages`），
现写必然踩两三次空跑。

`scripts/raw_snapshot.py`、`scripts/wikivoyage_import.py` 与
`scripts/refresh_wikipedia.py --apply` 会写 `raw/` / `wiki/`，**只供人工维护，agent 不执行**。
它们的用法写在 README 的"知识库维护（人工执行）"。

首次搭建：`uv venv .venv` 然后 `uv pip install --python .venv/Scripts/python.exe -r requirements.txt`
（`requirements.txt` 里 `mcp` 锁 `<2`，因为 v2 把 `FastMCP` 改名成了 `MCPServer`）。
