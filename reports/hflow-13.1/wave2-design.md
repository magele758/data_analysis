# 13.1 Wave 2：非模态数据分析可落地提升方案

- 核对基线：本 worktree，`git HEAD = 0321345`（clean，base_sha `032134537a…`）。以下"代码事实"均来自该 HEAD 的只读核对。
- 输入：Wave 1 两份摸底（`capability.md`，snapshot `8fd35a7`；`surface.md`，snapshot `e7d7919`）。两个 snapshot 都不是 HEAD 的祖先（`git merge-base --is-ancestor` 为否），见 §2。
- 约定：「非模态」沿用 Wave 1 读法：输入是表/文件/trace，分析走同一套会话算子，不依赖某个弹窗或画布。仅出方案，不改业务代码。

## 1. 提升方向：为什么聚焦「通用表」深度与调用闭环

1. **ERP 专项已经够深，边际收益低。** 订单核查、金额对账、折扣驱动、折扣订单审计、折扣情景五个工具（`app/main.py` `/tools/investigate_orders` 等）都要求 SUM 利润 + 商品/数量/标价/折扣/销售额/成本/订单七字段映射（`app/schemas/requests.py` `OrderInvestigationRequest.order_mapping`），换一张宽表就用不了。继续往里加只服务一种表形。
2. **通用路径的缺口集中在「最后一公里」，而不是缺算子。** 实测 HEAD：
   - `decompose_change` 的 `mode='dimension'` 只允许 `kind=='sum'`（`DecompositionRequest.compatible_method`），`mode='ratio'` 只给整体分子/分母中点效应（`analytical_tools.py` 约 L167-L176），**没有任意维度的"组内率效应 + 结构效应"**；非 SUM 的按维度拆解只存在于 ERP 折扣工具与 `dist_driver` 的 `rate_col+volume_col`（只用第一个维度）。
   - `discover_insights` 的 z-score 写死（`insight_engine.py` L109 `method="z_score"`），证据是各算子原始 dict，不是 evidence v2；建议动作写死成一句 `driver_attribution_analysis`（L230）。
   - `discover_report` 在没有别名命中时 `metric` 回落到 `numeric[0]`（`business_report.py` L49-L63），通用表上可能选中自增 id。
   - 看板分析页签 13 个（`analyze.js` `TABS`），缺 SQL、相关、透视、聚类、RFM、`insights/discover`；开启 API Key 后看板 `api()` 不带 `X-API-Key`（`dashboard.js` L90-L103），`ingest.js` L376 的裸 `fetch` 同样不带，页面可开但所有 `/api/v1` 调用 401。
   - MCP 与 REST 分属两个进程，会话不共享；MCP 网络面无鉴权（HEAD 的 `mcp_server.py` 末尾仅 `mcp.run()`）。
3. **所以 13.1 的主轴是"让任意表走得通、走得深、走得进来"**：通用比率拆解（深度）、自动发现→契约工具的衔接（闭环）、看板/MCP/REST 同会话 + 鉴权（可调用）。ERP 能力保持现状，不扩写，也不回退。
4. 决策边界：不引入因果识别、不接新数据源、不做多模态；evidence v2 `causal_claim=false` 继续成立。

## 2. 基线对齐提醒（施工前必读）

Wave 1 两份报告看到的是带未提交改动的 `hflow snapshot`，**不等于 clean HEAD**。`git diff HEAD 8fd35a7 --stat` 显示 10 个文件差异（`8fd35a7` 与 `e7d7919` 之间无差异）。逐项实测：

| 项 | 摸底报告所见 | clean HEAD 0321345 实测 | 对 Wave 2 的影响 |
| --- | --- | --- | --- |
| `app/mcp_server.py` | 有 `register_dag_model`、`run_mcp_server`（stdio / streamable-http / sse）；64 个工具 | **都没有**；`rg '^@mcp.tool'` 为 63；末尾 `if __name__=="__main__": mcp.run()`；未 import `settings` | P1-B 依赖的"可配置 transport"在 HEAD 不存在；"64 个工具"与 `skills/.../mcp_tools.md` 标题可能在 HEAD 对不上，需重核 |
| `app/config.py` | `MCP_HOST`、`MCP_PATH` | 只有 `MCP_TRANSPORT`、`MCP_SSE_PORT=8001` | 同上 |
| `app/web/static/dashboard.js` | `restoreSession` 解析 URL `?session_id=`（`[A-Za-z0-9_-]{1,64}`）与 `?dataset=` | **无 `URLSearchParams`**；只读 `localStorage["das.session_id"]` | P0-A 会改同一文件，hunk 相邻，必冲突 |
| `app/cluster/session_manager.py` | `_evict_session_aux_stores`，会话关闭时清 trail/meta/context/lineage/semantic/DAG/ontology 的 per-session 单例 | **无**；`close()` 只关连接、清 `datasets`、删临时目录（L166-L173） | 会话回收后辅助存储常驻；P1-B 把 MCP 并入同进程后泄漏面更大 |
| 配套测试/文档 | `tests/test_dashboard_session_url.py`、`test_mcp_transport_and_dag.py`、`test_session_eviction_cleanup.py`；`SKILL.md`、`mcp_tools.md`、`operators_guide.md` 有相应改动 | 三个测试文件不存在；文档为旧口径 | 若 Wave 2 在 HEAD 上施工并把 snapshot 改动当"已有"，测试与文档会不一致 |
| 本地环境 | — | worktree 无 `.venv`，而 `scripts/ci_gates.sh` 写死 `.venv/bin/pytest`；脚本头注释仍写 `ci.yml`，实际 workflow 是 `fast-commit.yml` / `merge.yml` / `functional.yml` | 施工者须先用 conda 建环境并链接/建立 `.venv`，否则 `fast|merge` 跑不起来 |
| 端口 | "8001 现网是否有进程未证实" | 本机采样：8000 有外部 python 进程监听，8001 空闲 | Wave 2 测试一律用 `TestClient`/临时端口，不绑 8000/8001 |

**施工前必须由主控裁决"脏工作树处理策略"（三选一，不选就别动 P0-A、P1-B）：**
- A. 先把 snapshot 的 10 个文件改动作为独立前置 PR 落进 `main`（含三份测试），Wave 2 在其上施工。推荐，P1-B 无需重做。
- B. 只在 clean HEAD 上施工，P1-B 里自带 `run_mcp_server`/`MCP_HOST`/`MCP_PATH`，并明确会与 snapshot 改动冲突、后续人工合并。
- C. 丢弃 snapshot 改动。需确认没人依赖，且 P1-B 同 B。

## 3. 五个提升包（先小后大）

共用约定：
- 代码与 Skill 同步（`AGENTS.md` 强制规则）：凡改 `app/operators/*`、`app/copilot/*` 对应的算子契约，必须同步 `app/schemas/requests.py`、`app/schemas/responses.py`、`app/mcp_server.py`（Tool Description 与入参）、`skills/data-analysis-service/SKILL.md`、`skills/data-analysis-service/references/`、`docs/operators_guide.md`。输出协议（NLG/图表）变动同步 `app/nlg/narrative_builder.py` 与 `tests/`。
- 提交前：`.venv/bin/pytest tests/ -v` 全绿；门禁本地对应 `scripts/ci_gates.sh fast|merge|full`。`merge.yml` 钉 `duckdb==1.5.5` 并注入 `DATA_AGENT_API_KEYS=test-key-12345`，而 `ci_gates.sh` 不注入，本地跑 `merge` 需同样 export。
- 新增测试默认不打 `full` 标记（`pyproject.toml` 中 `full` 被 merge 门排除），否则不挡合并。

### P0-A　看板非模态调用面补齐 + 生产 X-API-Key 接入（小，纯前端为主）

**痛点（已核实）**
- 鉴权开启时看板不可用：`dashboard.js` `api()` 的 headers 只有 `Content-Type`；`ingest.js` L376 `postFile` 裸 `fetch("/api/v1/import/file")`。`tests/test_auth_and_logging.py` 只断言 `/dashboard`、`/static/dashboard.js` 在开 Key 时仍 200，没有断言后续调用可用。`app/security.py` 无 Key 返回 401、Key 错返回 403；CORS 已放行 `X-API-Key`（`app/main.py` L106 附近），后端无需改。
- `analyze.js` `TABS` 缺：`/tools/sql`、`/tools/correlation`、`/tools/pivot`、`/tools/clustering`、`/tools/rfm`、`/insights/discover`，这些后端路由已存在（`app/main.py` L368-L420、L478）。

**改动范围**
- `app/web/static/dashboard.js`：顶栏加 API Key 输入，存 `sessionStorage`（不用 `localStorage`，不进 URL）；`api()` 仅在非空时附 `X-API-Key`；401/403 给出"需要/无效 API Key"提示。导出共用头部函数供 `ingest.js` 使用（`FormData` 不设 `Content-Type`）。
- `app/web/static/sections/ingest.js`：`postFile` 改用共用头。
- `app/web/static/sections/analyze.js`：`TABS` 增加 `sql`、`correlation`、`pivot`、`clustering`、`rfm`、`discover` 六项；字段类型沿用已有 `text/list/number/select/checkbox`。`discover` 返回不是 `AnalysisResponse`（无 `statistics`/`summary_text`，有 `insights/insight_graph/narrative`），需在 `paintResult` 加一个适配分支。页签在分区内的页签栏，不新增侧栏按钮，避免触发 `tests/test_dashboard_nav.py` 的 `ordered == expected` 断言；若要加侧栏项，须同步改该测试 `GROUPS` 与 `dashboard.js` 的 `PAGE_HEADINGS`。
- 契约变化：无 REST/MCP 契约变化，故无需改 requests/responses/mcp_server/SKILL。`README.md` / `DEPLOY.md` 补一句"看板需手填 Key"。

**硬验收**
- `scripts/ci_gates.sh fast`（含 `node --check` 全部静态 JS 与 `test_dashboard_nav.py`）。
- 新增 `tests/test_dashboard_auth_surface.py`（merge 档）：① `DATA_AGENT_API_KEYS` 开启，`TestClient` 无头访问 `/api/v1/tools/sql` → 401，错 Key → 403，对 Key → 200；② 静态契约：`dashboard.js` 含 `X-API-Key`、`sessionStorage`，`ingest.js` 不再含裸 `fetch("/api/v1/import/file"`；③ `analyze.js` 含六个新 `path`。
- `scripts/ci_gates.sh merge` 全绿。
- 手工：开 Key 启动，输入 Key 后导入文件→SQL→相关→discover 各走一遍。

**风险/约束/依赖**
- `dashboard.js` 与 snapshot 里"URL session_id 解析"同文件相邻改动，需先决策 §2 策略再改。
- Key 放浏览器 `sessionStorage` 受 XSS 影响；核对 `app/web/templates/dashboard.html` 无内联脚本拼接用户输入。正式方案（服务端会话 cookie）列入后续，不在本包。
- 不得把真实 Key 写入仓库/测试夹具（沿用 `test-key-12345` 这类占位）。
- 8001：不涉及。

### P0-B　通用比率指标按维度拆解（小到中，纯算子）

**痛点（已核实）**
- `DecompositionRequest.compatible_method`：`dimension` 模式要求 `metric.kind=='sum'`，提示"ratios … cannot be summed across groups"；`ratio` 模式只返回整体 `numerator_effect + denominator_effect`（`analytical_tools.py` `decompose_change`）。转化率、毛利率、客单价等任意比率没有"哪个维度成员、率变了还是结构变了"的答案。
- `dist_driver._laspeyres` 只做路径第一维、且是 `rate_col×volume_col` 口径，不闭合到任意 ratio 契约。

**改动范围**
- `app/schemas/requests.py`：`DecompositionRequest.mode` 增加 `'ratio_dimension'`（新值，不改旧值语义）；校验：`metric.kind=='ratio'` 且 `dimension` 必填。
- `app/operators/analytical_tools.py`：新增分支，复用 `Context`（时间、过滤、背书、无效行策略、evidence v2）。数学（精确闭合）：令成员 i 的分母份额 `s_i=D_i/D`、率 `r_i=N_i/D_i`，整体率 `R=Σ s_i r_i`。
  - 率效应 `rate_i = (s_i0+s_i1)/2 · (r_i1−r_i0)`
  - 结构效应 `mix_i = (s_i1−s_i0) · ((r_i0+r_i1)/2 − (R0+R1)/2)`（因 `Σ Δs_i=0`，减去中点整体率不破坏闭合，且可读性更好）
  - 恒等式 `Σ(rate_i+mix_i) = R1−R0`，输出 `reconciliation_error`。
  - 只出现在一期的成员：率效应记 0，`status='entered'|'exited'`，其整体贡献进结构项；两期分母均为 0 的成员剔除并计数。分母出现负值 → 拒绝（"分母须为非负量"）。
  - `top_k` 截断沿用 `dimension` 模式的 `omitted_contributions`，保证截断后仍可对账。
- `app/schemas/responses.py`：沿用 `AnalyticalToolResponse`，`result` 增 `members[]`（`member, base_rate, current_rate, base_share, current_share, rate_effect, mix_effect, total_effect, status`）与 `reconciliation`；`evidence.method='ratio_dimension_midpoint'`，`warnings` 写明"会计分摊，非因果；各维度分别拆解不可跨维度相加"。
- `app/nlg/narrative_builder.py`：`generate_tool_evidence_narrative` 增加 `ratio_dimension` 文案。
- `app/mcp_server.py`：`decompose_change` 工具描述与入参说明加新 mode；`SKILL.md` 5d 节、`references/analytical_contracts.md`、`docs/operators_guide.md` 同步。

**硬验收**
- 新增 `tests/test_ratio_dimension_decomposition.py`，含手算金标：成员 A（基期 N=20/D=100，当期 N=60/D=200）、成员 B（N=30/D=100 → N=30/D=100）。整体率 0.25→0.30，Δ=0.05；A 率效应 0.058333、结构效应 −0.004167；B 率效应 0、结构效应 −0.004167；Σ 闭合 0.05（误差 <1e-9）。
- 其余场景：成员新进/退出；分母全零；负分母拒绝；`top_k<成员数` 时截断项可对账；`filters` 与 `invalid_rows=reject|exclude`；非 ratio 指标 + 新 mode 返回 422/400；evidence `schema_version=="2.0"` 且 `causal_claim==False`；REST 与 MCP 同请求同结果；旧 `dimension`/`ratio`/`profit` 三模式回归。
- `scripts/ci_gates.sh merge`。

**风险/约束/依赖**
- 与 snapshot 无文件冲突；`mcp_server.py` 只改一处工具描述。
- 率效应/结构项是中点会计分摊，选择不同基准（基期/当期/中点）数值不同，需在 `references/analytical_contracts.md` 写明选择中点的理由，避免被读成因果。
- 大基数维度（成员数极大）用 SQL 在 DuckDB 内聚合，禁止拉全量到 pandas；沿用 `Context` 的 2500 行 `_query` 上限与 `top_k≤500`。

### P1-A　通用洞察与自动发现升级（中）

**痛点（已核实）**
- `insight_engine.discover_insights`：异常固定 `detect_outliers(..., method="z_score")`；严重度 `cnt/total*5` 的启发式；每条洞察的 `evidence` 是算子原始 dict，不是 evidence v2；`recommendation` 写死指向 `driver_attribution_analysis`，不接 Wave 1 已有的 `compare_metric`/`decompose_change`/`analyze_sensitivity`。
- `app/operators/insights/outliers.py` 只有 `z_score`、`iqr`、`isolation_forest`，没有对重尾稳健的 MAD；`analyze_sensitivity` 默认 MAD，两边口径不一致。
- `business_report.discover_report`：无别名命中时 `metric=numeric[0]`；`aliases` 偏订单；`notice` 只说 SUM。通用表上建议字段不可靠，且不提示表的背书状态。

**改动范围**
- `app/schemas/requests.py` `InsightDiscoverRequest`：新增 `outlier_method: Literal['z_score','iqr','mad']='z_score'`（默认不变，向后兼容）。
- `app/operators/insights/outliers.py`：增加 `mad` 分支（`0.6745·|x−median|/MAD`，MAD=0 时返回"不可评估"而不是 0 个异常）。
- `app/copilot/insight_engine.py`：每条洞察增 `evidence_v2`（用 `structured_evidence`，保留旧 `evidence` 字段）；新增 `next_actions[]`，内容是**请求模板**（`tool`、`request_template`、`caller_must_fill`），如 `compare_metric` 的 `time.base_*/current_*` 与 `complete_until`——引擎**不得代填完整性水位**（`TimeContract` 在 strict 模式要求调用方声明，见 `requests.py`）。
- `app/operators/business_report.py` `discover_report`：返回按候选排序的 `metric_candidates`/`time_candidates`，排除疑似 id 列（唯一值≈行数的整数列）；附 `endorsement`（复用 `analytical_tools.Context` 里取 `get_meta_registry(...).get_table` 的方式）与 Context Studio 已登记的 guide/metric 作为推荐来源。`generate_business_report` 仍只做 SUM，`notice` 改为引导非可加指标走 `compare_metric`。
- `app/schemas/responses.py`、`app/mcp_server.py`（`discover_insights`/`discover_business_report` 描述与入参）、`SKILL.md`、`references/operators.md`、`references/business_reports.md`、`docs/operators_guide.md` 同步；若 `narrative` 字段结构变化同步 `narrative_builder.py` 与测试。
- 看板：P0-A 的 `discover` 页签展示 `next_actions`，一键填入 `compare_metric` 表单（可选，不阻塞）。

**硬验收**
- 新增 `tests/test_insight_discovery_v2.py`：① 含重尾数据，`outlier_method=mad` 比 `z_score` 检出更多真实离群点（造数据固定种子）；② MAD=0 的常数列返回"不可评估"caveat；③ 每条洞察含 `evidence_v2.schema_version=="2.0"`、`causal_claim==False`；④ `next_actions[].request_template` 能通过 `MetricCompareRequest` / `DecompositionRequest` 的 pydantic 校验（填入占位窗口后），且 `complete_until` 在 `caller_must_fill`；⑤ 含自增 `id` 的通用表，`discover_report` 的首选 `metric` 不是 `id`；⑥ 旧字段 `insights/insight_graph/narrative/caveats/ranking_method` 保持存在（回归，`tests/test_copilot.py` 不改即可通过）。
- `scripts/ci_gates.sh merge`。

**风险/约束/依赖**
- 若 LLM 排序开启（`DATA_AGENT_LLM_BASE_URL`），`rank_insights` 只能看到 id/标题/严重度/证据字段；新增 `evidence_v2` 可能增大外发体量，需确认不外发（或在 `llm_ranker.py` 白名单字段）。该点属于外发数据面，施工前复核 `app/copilot/llm_ranker.py`。
- 依赖 P0-B 的 mode 名，若先做 P1-A，`next_actions` 里的 `ratio_dimension` 模板需延后。
- `_roles` 依赖 `schema_infer` 的样本推断；id 排除规则是启发式，必须在测试里写明阈值，避免误杀真实高基数度量。

### P1-B　MCP 与 REST 同进程挂载 / 会话共享（中到大，先决策 §2）

**痛点（已核实）**
- HTTP 8000（`uvicorn app.main:app`）与 MCP（stdio 子进程，或 8001）是不同进程；`SessionManager` 是进程内单例（`session_manager.py` `__new__`），两边 `session_id` 互不可见。Wave 1 `surface.md` §3 已写明"仓库没有把两边会话打通的代码"。
- MCP 网络面无鉴权。`app/security.py` 的 `require_api_key` 以 `PROTECTED_PATH_PREFIX="/api/v1"` 前缀做 FastAPI 依赖，**挂载的子 ASGI 应用不会经过它**，直接 `app.mount("/mcp", …)` 会裸奔。
- Helm Service 声明 8001（`helm/templates/service.yaml` 的 `mcp-sse`），镜像却只 `EXPOSE 8000` 并只起 uvicorn；本机 8000 已被外部进程占用，8001 现网状态未证实，不能假设它空闲。

**改动范围**
- 前置：§2 策略 A（snapshot 的 `run_mcp_server`/`MCP_HOST`/`MCP_PATH`、会话辅助存储清理已落地）。
- `app/config.py`：`MCP_MOUNT_ENABLED: bool=False`（默认关，行为不变）、`MCP_MOUNT_PATH: str="/mcp"`。
- `app/main.py`：开关打开时把 fastmcp 的 streamable-http ASGI 应用挂到 `/mcp`；`lifespan` 需合并 MCP 应用自身的 lifespan（具体 API 以锁定的 fastmcp 版本为准，Spike 先验证）；`app/mcp_server.py` 导入时会 `configure_logging()`，需确认不改变 uvicorn 进程日志出口。
- `app/security.py`：把 `_matches_any` 抽成公开函数；新增 ASGI 中间件，对 `MCP_MOUNT_PATH` 前缀复用同一套 Key 校验（缺 Key 401、错 Key 403，不记录 Key）。独立 `run_mcp_server` 在 `host` 非回环且无 Key 时拒绝启动（与 `validate_auth_config` 同一原则）。stdio 保持"本机信任"，不校验。
- 不新增监听端口，不碰 8001；Helm `mcp-sse` 保持原样，另在 `DEPLOY.md` 说明"挂载模式下 MCP 走 8000 的 `/mcp`"。
- `app/mcp_server.py` 与 `SKILL.md`（接入配置）、`references/mcp_tools.md`、`docs/mcp_and_api_guide.md`、`AGENTS.md`（接入速查）同步。

**硬验收**
- 新增 `tests/test_mcp_mount_shared_session.py`（merge 档，进程内）：① 挂载开启，REST `POST /import/file` 建表后，通过 MCP（`fastmcp.Client` 走 ASGI）`list_session_datasets` 看见同一 `session_id` 的表；② 无 Key 访问 `/mcp` → 401，错 Key → 403，对 Key → 通；③ 开关关闭时 `/mcp` 为 404，旧行为不变；④ 非回环 host 且无 Key，`run_mcp_server` 抛错；⑤ 会话关闭后辅助存储被清理（沿用 snapshot 的 eviction 测试）。
- `scripts/ci_gates.sh merge`；`full` 档由 `functional.yml` 覆盖真实 MCP stdio/HTTP 集成。
- 测试禁止绑定 8000/8001，用 ASGI 内存传输或端口 0。

**风险/约束/依赖**
- 最大风险是 §2 的脏文件冲突：`mcp_server.py`、`config.py`、`session_manager.py` 三个文件与 snapshot 同时改动。
- 同进程后，MCP 与 REST 共享 4096MB 会话预算与 TTL 1800s；多 worker 仍不共享（`DEPLOY.md` 已写）。本包不解决多副本问题。
- fastmcp 版本区间宽（`fastmcp>=0.1.0`），挂载 API 不稳定；先出 Spike 结论再定接口。
- MCP `ontology_execute_action` 默认 `dry_run=true` 而 REST 默认 `false`（`mcp_and_api_guide.md`），挂载后同进程两种默认并存，文档需明示。

### P2　通用统计与质量深度补齐（三个独立小件，可并行）

**P2-a 时间序列：自动选阶 + 缺口策略**
- 痛点：`timeseries.py` ARIMA 阶固定 `(1,1,1)`，非 arima 一律 `ExponentialSmoothing(trend="add")`；缺口用 `reindex(full, fill_value=0.0)` 补零，与 `analytical_tools` 的 `missing_bucket:'null'` 原则不一致；仅识别日/月，周与季走 `irregular`；`_mape` 在全部实际值为 0 时返回 0.0（看起来是"完美"）。
- 改动：`TimeSeriesRequest` 增 `order: Literal['fixed','auto']='fixed'`、`gap_policy: Literal['zero','interpolate','error']='zero'`（默认保持旧行为）；`auto` 在小网格（`p,q∈0..2`，`d∈0..1`）按 AIC 选阶并在 `evidence` 写出候选与入选；`_mape` 无可评估点时返回 `None`；增加周频识别。同步 `requests.py`、`responses.py`、`mcp_server.py`（`timeseries_forecast` 描述）、`SKILL.md`、`references/operators.md`、`docs/operators_guide.md`、`analyze.js` 预测页签字段。
- 验收：`tests/test_timeseries_order_gap.py`：自动选阶在合成 AR(1)/随机游走上选出预期阶；`gap_policy=error` 在有缺口时报错、`interpolate` 不引入 0；默认参数下 `tests/test_engine_upgrades.py` 现有预测断言不变；`scripts/ci_gates.sh merge`。
- 风险：拟合次数增加，设网格上限与超时；`statsmodels` 收敛告警需转为 `caveats`。

**P2-b 回归：补齐 NLG 已提及的岭回归**
- 痛点：`narrative_builder.py` L146 在 VIF>10 时建议"岭回归"，而 `run_spss_regression` 只有 `ols`/`logistic`，建议无法落地。
- 改动：`RegressionRequest` 增 `alpha: Optional[float]`；`model_type='ridge'` 用标准化自变量 + `sklearn` `RidgeCV`（`alpha` 为空时网格选择）；返回原尺度与标准化系数、`alpha`、训练 R²，**不输出 p 值/置信区间**（`inference: 'not_provided'`，不编造）；继续受 40 自变量、500 万单元格限制。OLS 结果在 VIF 预警时附 `suggested_next:{model_type:'ridge'}`。`generate_regression_narrative` 增 ridge 分支（现有逻辑依赖 `significant`/`f_p_value`，ridge 没有）。同步 `requests.py`、`mcp_server.py`（`spss_regression_analysis` 描述）、`SKILL.md`、`references/operators.md`、`docs/operators_guide.md`、`analyze.js` 回归页签选项。
- 验收：`tests/test_spss_ridge.py`：强共线性合成数据上 ridge 系数方差小于 OLS；`alpha` 指定与自动选择都可复现；叙述不含"显著"措辞；OLS/Logit 路径与 `tests/test_spss_precision.py` 回归；`scripts/ci_gates.sh merge`。
- 风险：不要把 ridge 系数当可推断结果；文档需写明。

**P2-c 质量断言：`in_set` / `regex`**
- 痛点：`assertions.py` 仅四种规则，其他类型记 `unsupported_rule` 并计入健康分分母；`docs/mcp_and_api_guide.md` L67、`docs/operators_guide.md` L157 与 `tests/test_output_protocol.py` L136 均钉死该口径。
- 改动：`run_suite` 增 `in_set`（`column`、`values`≤200、`allow_null=False`，参数绑定 `IN (?,…)`）与 `regex`（`column`、`pattern`≤500 字符，`regexp_matches(CAST(col AS VARCHAR), ?)`，DuckDB 用 RE2，无回溯型 ReDoS；`allow_null=False`），沿用单遍聚合并保持参数顺序与规则顺序一致；失败只返回计数与百分比，**不回传不合格样本值**（避免敏感值外泄）。更新 `unsupported_rule` 的 `message`。同步 `QualitySuiteRequest`（`requests.py` L201）、`mcp_server.py`（`assert_data_quality` 描述）、`SKILL.md`、`references/operators.md`、两处文档，并更新 `govern.js` 断言表单（若有规则选择器）。
- 验收：`tests/test_quality_in_set_regex.py`：命中/未命中/空值/空集合/非法正则（返回单条失败而不是整个 suite 抛错）；多规则混合时 `?` 参数顺序正确；`test_output_protocol.py` 的 `unsupported_rule` 用例改用一个仍不支持的 type（如 `foreign_key`）；`scripts/ci_gates.sh merge`。
- 风险：非法正则要在编译期捕获，别让一条坏规则拖垮整次扫描。

## 4. 推荐首战：Pilot-2A 最小闭环

**范围：P0-A + P0-B 并行。** 理由：两者写边界不重叠、都不依赖 §2 的 MCP 部分；P0-A 补"可调用"，P0-B 补"可拆解"，合起来形成最小可演示链路：开 Key 的看板 → 导入通用表 → discover/SQL → 对任意比率指标按维度拆解。P1-B 因依赖脏文件策略、P1-A 因依赖 P0-B 的 mode 名，放到 Pilot-2B。

**前置（主控 0 步）**：先定 §2 策略；用 conda 建环境并准备 `.venv`；记录 `scripts/ci_gates.sh fast` 与 `merge` 在 HEAD 上的基线结果（用来区分既有失败与新增失败）。

**herdr-flow 队形建议**
1. **契约桩（串行，先出）**：一个 stub worker 只写：`DecompositionRequest.mode='ratio_dimension'` 的校验与 `result.members/reconciliation` 的响应字段形状（`requests.py`/`responses.py`），P0-B 金标用例（本文 §3 的 A/B 手算数据）与测试骨架（`xfail`/skip 占位）；P0-A 的 `TABS` 新条目 id/path 清单与鉴权静态断言骨架。目的是让两个 shard 与盲审对同一份契约工作。
2. **分片并行（写边界互斥）**
   - shard-FE：`app/web/static/dashboard.js`、`sections/ingest.js`、`sections/analyze.js`、`tests/test_dashboard_auth_surface.py`，文档仅 `README.md`/`DEPLOY.md` 的 Key 说明。
   - shard-BE：`app/schemas/requests.py`、`app/schemas/responses.py`、`app/operators/analytical_tools.py`、`app/nlg/narrative_builder.py`、`app/mcp_server.py`（仅 `decompose_change` 描述）、`skills/data-analysis-service/SKILL.md` 与 `references/`、`docs/operators_guide.md`、`tests/test_ratio_dimension_decomposition.py`。
   - 两个 shard 不得互相触碰对方文件；`app/web/static/dashboard.js`（FE）与 `app/mcp_server.py`（BE）是 §2 脏文件，各自只有一个 owner。
3. **集成（串行）**：合并两个分支后跑 `scripts/ci_gates.sh fast` → `merge` → `full`（有 MongoDB 时）。
4. **盲审要点**（审查者不看实现者说明，只对照契约桩与金标）：
   - P0-B：金标数值与闭合误差；一侧缺失成员的处理；负分母/全零分母；是否改动了旧三模式的输出；`omitted_contributions` 是否可对账；文案是否出现因果措辞；`AGENTS.md` 同步清单（requests/responses/mcp_server/SKILL/references/operators_guide/narrative）逐项在 diff 中可见。
   - P0-A：`sessionStorage` 而非 `localStorage`；Key 不进 URL/日志/测试夹具；`FormData` 上传不被强制设置 `Content-Type`；401/403 提示；`test_dashboard_nav.py` 未被放宽；无新增外部 CDN 依赖。
   - 通用：未碰 §2 之外的脏文件；测试未绑 8000/8001；新增测试未打 `full`。
5. **退出条件**：`fast`、`merge` 全绿，且主控在同一台机器上做一次开 Key 的人工走查。

## 5. 开放问题（交主控）
1. §2 脏工作树策略 A/B/C 选哪个？
2. 看板 Key 存放：接受 `sessionStorage` 手填的过渡方案，还是 Wave 2 直接做服务端会话 cookie？
3. P1-B 是否允许默认关闭的 `MCP_MOUNT_ENABLED` 落进主线（建议允许，默认关即零行为变化）？
4. 现网 8001 是否有进程、生产 Key 存放位置，仍属未证实项，Wave 2 不假设。
