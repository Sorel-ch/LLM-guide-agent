# AGENTS.md — 仓库维护规范

本文件面向**维护本仓库的编码 agent**，只保留维护时必须遵守的边界、验证方式和容易回归的实现约束。运行时不读取本文件；规划行为由 `scripts/planning/` 的代码与 prompt 决定，修改这里不会改变运行行为。

## 文档与职责

冲突时按以下顺序判断，代码现状仍需核实：

| 文件 | 职责 |
|---|---|
| 本文件 | 维护边界、验证流程、跨模块防回归约束 |
| `docs/refactor-v2.md` | 当前 curated、预算、质量、修订、导出与 Web/API 契约 |
| `README.md` | 项目形态、安装运行、CLI/MCP 用法与人工维护入口 |
| `schema/schema.md` | 人工维护 wiki 时的页面、快照与互链格式 |
| `docs/frontend-plan.md` | v1 历史记录；其中的旧流程、配额与界面描述不是现行契约 |
| `session-notes/` | 本地逐轮交接与排障证据，已 gitignore |

先读 `session-notes/` 最新一份再动手；用户要求时写本轮交接。交接记录事实、验证与未完成事项，不把一次性排障过程持续堆进本文件。

## 只读边界（硬约束）

- `wiki/` 与 `raw/` 对 agent **完全只读**：不新建、修改、覆盖或删除任何文件，包括 `wiki/index.md`、`wiki/log.md`。规划、网页与 CLI 均无写库分支。
- 不做 Ingest / 收录。用户要求收录时说明权限边界；有价值的建议写 `.cache/` 供人工审核，不直接写库。
- 禁止执行 `scripts/raw_snapshot.py`、`scripts/wikivoyage_import.py`、`refresh_wikivoyage.py --apply/--re-render`、`refresh_wikipedia.py --apply`。两个 refresh 脚本不带写库开关时允许 dry-run；Wikipedia 的 `--preview-dir` 只能指向 `.cache/`。
- 可写 `scripts/`、`webapp/`、`mcp/`、`docs/`、`schema/`、`AGENTS.md`、`README.md`；产物与草稿写 `.cache/`，交接写 `session-notes/`。
- 门票、营业时间、交通管制、天气等时效信息必须现查；wiki 只提供背景与线索。明确区分库内资料和本次查询，不把旧页面或搜索摘要包装成已核实事实。

知识库检查只运行 `scripts/lint_wiki.py` 并报告问题，不顺手修库。读取快照使用 `scripts/snapshot_digest.py`，不要临时编写面向多种历史返回结构的解析器。

## 环境、安全与额度

- 所有脚本使用仓库根 `.venv/Scripts/python.exe`（Python 3.10），系统 Python 缺少依赖；测试从仓库根运行。
- 不在 `.venv` 安装 `pyvrp`（Windows wheel 不支持 3.10）。求解实验使用独立工作区 `E:\code\pyvrp-trip-demo`，产物不回写本仓库。
- `.env` 含真实 Key：不提交，不贴入对话、文档或快照。密钥配置见 `.env.example`。
- Web 服务只监听 `127.0.0.1:8300`，无鉴权，不挂公网、不改 `--host 0.0.0.0`。重启前检查 8300 的占用 PID，避免旧进程占端口而新进程未真正启动。
- 高德、千帆是个人免费额度：优先离线测试、复用既有 `.cache/plans/` 和 15 分钟同参数缓存（`TRAVEL_DEDUP_TTL=0` 关闭），不为“补全数据”扫库。12306 仅自用低频查询，不用于购票、抢票或批量采集。
- `.claude/` 是本机代理与预览配置，默认不提交；确需入库时先单独审阅并补入文档地图。

## Query 与规划架构

Query 顺序固定：**定位并读取相关 wiki 页面 → 用高德/千帆/12306 补实时数据 → 综合并标明来源**。先索引导航或 `search_pages`，再 `read_page/read_pages`，不要全库扫读；`meta.warnings` 中的过期与坐标未核验项必须现查。实时决策以即时天气、路线结果为准。

默认 curated 管线为 A 澄清/抽取 → B1 只读 wiki → B2 共享取数 → 小输出 LLM 景点策展 → 代码分天、餐宿、路线、排程、预算与审计 → 基于 wiki 的批量景点介绍。`--pipeline legacy` 仅用于旧全文管线对照。CLI、Web 必须复用 `planning.pipeline.run_plan()` 等公共实现，不另写流程。

`plan_agent.py` 只是 CLI 入口。实现按职责位于 `scripts/planning/`：`llm`（模型/澄清）、`wikilib`（B1）、`external`+`tools`（取数/执行）、`geo`+`routing`（分天/路径）、`orchestrator`（编排）、`introductions`、`legs`、`rail`、`schedule`、`assemble`、`legacy/`。完整职责、参数和交付字段见 `docs/refactor-v2.md`。

### 不得破坏的规划约束

- LLM 只能引用真实候选 ID，不能创造地点。`wiki_sights` 只从目的地城市的 POI 页和城市页**全文**取景点词，车站/机场另走专门检索；注入模型的页面摘要截断不能反向限制本地取词。
- 分天保持确定性的 farthest-point 种子、有限同地点合并、离群点处理与开放路径优化；不得凭名称包含或仅凭距离合并独立景点，不得为凑数远距离搬点。每日景点上下限、裁点与补位规则见实现；legacy 的 `cap_day_sights()` 必须在补腿前完成并缝回相邻对。
- 景点介绍只能依据已匹配的唯一 wiki 原文；原文不足或调用失败就留空，禁止用网页核价摘要回填。介绍与价格分别记录 `intro_source`/`price_source`。名称归一不能通用拆 `-`/`·`，也不能产生纯城市名、纯类别词等宽泛别名。
- 价格只归给可核实的同一实体，酒店分店不得串价（须过 `hotel_same_branch` 校验，品牌同而分店异不认），其他费用类别、红包/早餐/押金、房产挂牌价、非人民币报价或异常单价不得入账。酒店核价走 Klook 定向（`klook_ref`，近 30 天最低参考价，标"参考价："）+ 全名通用检索，未命中再做 1 次批量 LLM 兜底（`qianfan_llm`），LLM 结果必须经代码复核 quote/页码/同分店/价格上下文，兜底次数计入 `llm_calls`。预算只合计有证据的金额，unknown 不等于免费；按 `party_size` 计算全程总价，住宿不按人数乘。当前人数、限额与核价细节以 v2 文档和 `budget.py`/`evidence.py` 为准。
- 折线以坐标匹配为终审：两端均有坐标却没有实测腿时返回 missing，不能按名称猜；名称兜底仅用于无法解析坐标的简称且必须方向一致。一条实测折线不能重复认领多个交通段。补腿按交通段声明的端点用同一套解析配对，不能按非交通条目顺序推断。
- 城际段不是本地实测路径，标 `cross_city`；curated 的首日、接驳与返程由 12306 真实车次及实测接驳驱动。选班依据保留在 `sources.rail`，不能用固定到达/返程时刻代替。legacy 城际行仅作信息条。
- 编辑写新修订、不覆盖原方案，默认 0 LLM/0 外部调用。移动/替换后旧腿标 missing；删除尚不会使旧腿失效，编辑也不自动重排或补测。不得把替换候选结构校验描述成服务端快照白名单，或把长期待办写成已实现。
- 澄清 JSON 优先取“最早起点的完整对象”；策展截断时只通过专用兜底恢复 `selected`，不要让内层对象顶掉完整需求。核心饮食词不是必去景点；餐饮、住宿、车站不能因必去点名称匹配被插成景点。策展或到达日预裁后分组为空时必须显式降级，不得索引空分组。
- legacy 的五项澄清由代码计算 missing，目的地不能 waived；`--max-external 0` 表示不限。模型调用统一走 `llm()` 控制思考档位，legacy 初稿保持紧凑长度，避免最后一轮长解码。

## 外部工具与 MCP

MCP 是可选集成面，CLI 与 Web 不依赖外部 agent 客户端。`wiki_mcp.py` 仅提供只读工具，`read_index()` 无参数；详细调用方式见 README。

- 外部调用并发固定为 **2**；高德个人 Key 实测更高并发会触发 CUQPS。Web 主取数软上限为 32，curated 须给核价与就近补查预留额度；额度耗尽不能传给会把 `0` 解释成“不限”的接口。终稿补腿与 curated 城际取数使用独立额度，因此总调用数可以超过主上限。
- 高德 POI 要评分、营业时间与照片时传 `show_fields=business,photos`（复数）；照片 URL 落地时升级 HTTPS。`business.cost` 仅可作餐饮人均参考，不能当景点票价或住宿价格；景点票价与房价查不到就保持待核实。台账在收集阶段排除名称标为停业的 POI。
- `get_amap_direction` 默认已请求耗时与折线，不重复查询。transit 的 `city1/city2` 使用 adcode；polyline 按实际返回结构递归、依出现顺序收集。
- 千帆查询按 72 单位限长，默认不返回整页正文。`RATE_LIMIT_SEARCH_QPS` 按既有退避策略重发，`QUOTA_USER_DAILY_FREE` 是日配额耗尽而非限流，不重发。缺少千帆 Key 时可用 agent 内置网页检索补当次信息，但必须注明替代来源，仍不得写库。
- 12306 查询路径每次从 init 页 JS 的 `CLeftTicketUrl` 读取，Referer 的站点与日期必须与查询匹配。城市级结果按实际上下车站筛选；选定车次后用具体车站与 `train` 定价，不取其他乘车区间的价格。预售期外按既有降级路径处理。
- MCP 工具保持单份紧凑 JSON，不返回会触发 `structuredContent` 重复体的 dict。失败时读 `error_code/error_msg`，不要盲目换参数重试。

## 验证与验收

先运行零网络回归（从仓库根）：

```bash
.venv/Scripts/python.exe scripts/test_planning_models.py
.venv/Scripts/python.exe scripts/test_curated_pipeline.py
.venv/Scripts/python.exe scripts/test_itinerary.py
.venv/Scripts/python.exe scripts/test_web_search.py
.venv/Scripts/python.exe scripts/test_wiki_mcp.py
```

再按改动面逐级验证：

1. **离线**：CLI `--offline` 为 0 外部调用、0 LLM；不带 `--needs` 使用固定绍兴夹具，检查具体题目必须传 `--needs '<JSON>'`。Web 离线预演为 0 外部调用，但未带 `needs` 仍会花 1 次 LLM 抽需求。
2. **取数上下文**：`--skip-llm` 跑到阶段 B，检查 `.cache/plan_run.md` 的台账配额、住宿位置与建议顺序。curated 的策展输入/分天结果尚无独立离线产物；需要时增加可观测输出，不靠反复真跑排错。
3. **真实运行**：先检查既有方案与缓存能否复用。curated 不需要 `--json` 即生成并保存 final_plan；`--json` 只控制 legacy 初稿结构化。

验收不能只看“跑通”或 `degraded=false`：

- 检查 LLM/外部调用数、每日景点数、天气日期、`quality.issues`、预算 `known_total/unknown_item_ids`、`sources.repairs/curation_warnings`。degraded 只说明结构/质量状态，不保证餐宿、时间和费用语义正确。
- 折线按 `md5(path)` 去重并结合 `path_status` 检查，不能数“有 path 的条目”；同时检查 `sources.leg_topup.truncated`。legacy 补查看 `sources.gap_asks`，curated 看工具执行记录，不靠重跑判断“没查/查不到”。
- `detour_ratio` 是诊断指标，不是单独否决门；高于阈值应解释路线与餐宿距离。城际另核 `sources.rail.outbound/return`、接驳 measured、余量和提示码。
- 前端改动必须启动本机服务，在浏览器走通澄清 → 规划 → 方案页 → 编辑 → 保存修订 → 导出 → 历史页。静态资源改动同步 bump `index.html` 中 `style.css`/`app.js`/`export.js` 的 `?v=`。
- 真实样本只证明当次场景，不写成普遍性能或质量承诺。未做的真跑、浏览器走查与已知边界要如实说明。

Windows 下中文脚本先 `sys.stdout.reconfigure(encoding="utf-8")`；供人阅读的报告写 UTF-8 文件再查看，避免控制台或重定向乱码。

## 提交与推送

一批改动验收通过后单独提交，不混入无关改动；提交信息用中文说明原因，风格参照 `git log`。

双远端规则：`origin` 推 `main`；`compass-nav` **只推 `llm-guide-agent`**，不推、不覆盖其属于另一项目的 `main`。推送前先运行 `git ls-remote --heads compass-nav`，确认目标分支存在且可快进；不强推覆盖任何远端分支。
