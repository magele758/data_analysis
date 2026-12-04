# 13.1 Wave 1b：data-agent 对外调用面

- 范围：本 worktree，基线 `e7d79190178e94d61b6d5200a0d27893757b8518`。只读代码与文档，不改业务文件。
- 读法：仓库正文没有「非模态」「经营助手」这两个词。下文把「非模态分析」读成：数据先落进进程内 DuckDB 会话表，再由调用方点名算子；服务自己不跑对话循环、也不绑死某一种弹窗。订单、折扣、利润桥是字段映射齐了才启用的经营向工具，和通用算子分开写。
- 计数：`app/main.py` 有 87 个 `/api/v1` 处理函数（77 条互异路径，其中 10 条同时有 GET 与 POST），另有公开的 `GET /health`、`GET /dashboard`。`app/mcp_server.py` 注册 64 个 MCP 工具，与 `skills/data-analysis-service/references/mcp_tools.md` 标题一致。

## 1. 入口总览

| 入口 | 怎么起来 | 谁在听 | 鉴权 |
| --- | --- | --- | --- |
| REST + OpenAPI + 看板 | `uvicorn app.main:app --host 0.0.0.0 --port 8000`（`README.md`、`DEPLOY.md`、`Dockerfile` CMD） | 8000。文档：`/docs`、`/openapi.json`（`docs/mcp_and_api_guide.md`） | `/api/v1/**` 要 `X-API-Key`。`/health`、`/dashboard`、`/static` 不在该前缀下 |
| MCP | `python -m app.mcp_server` | 默认 stdio，不占端口。`streamable-http`/`http` 默认 `127.0.0.1:8001/mcp`；`sse` 用同一 host/port（`app/config.py`、`app/mcp_server.py` `run_mcp_server`） | 这段启动代码没有 API Key 校验 |
| 看板 | 浏览器打开 `GET /dashboard`，静态资源在 `/static` | 同源 `fetch` `/api/v1/...` | 页面本身公开。`dashboard.js` 的 `api()` 只设 `Content-Type`，不带头 `X-API-Key` |
| Agent Skill | `skills/data-analysis-service/SKILL.md` 及 `references/` | 没有独立端口。给 Claude / Cursor 等按描述触发后去调 MCP 或 REST | 技能文件不鉴权；真正调用仍走上面两条 |
| 进程内脚本 | `examples/erp-analysis/analyze_erp.py`、`examples/dota2-analysis/analyze_dota2.py` | 直接 `SessionManager().get_or_create_session`，不经 HTTP | 不经过 `require_api_key` |
| 采集示例（不是主服务） | `examples/telemetry-collector-demo`，`uvicorn demo_server:app --port 8100` | 自己的 `/api/v1/collect` | 文档写明采集不在主服务里，分析要再 `import_traces` |

镜像只 `EXPOSE 8000` 并只启动 uvicorn（`Dockerfile`）。Helm Service 另外声明了名为 `mcp-sse` 的 8001（`helm/templates/service.yaml`、`helm/values.yaml` 的 `mcpPort: 8001`）。默认镜像进程不会听 8001，除非另外以 SSE / streamable-http 启动 MCP。

## 2. REST：路径与典型调用

应用在 `app/main.py` 用 `dependencies=[Depends(require_api_key)]` 一次罩住全部路由。`app/security.py` 里前缀是 `/api/v1`：没有 Key 返回 401，Key 不对返回 403，日志不记录提交的 Key。`REQUIRE_AUTH=true` 且 `DATA_AGENT_API_KEYS` 为空时，启动直接拒绝；两者都空且 `REQUIRE_AUTH=false` 时全开，并打警告。

CORS 只允许显式源（默认 `http://localhost:8000,http://127.0.0.1:8000`），方法只有 `GET`、`POST`、`OPTIONS`，请求头只有 `Content-Type`、`X-API-Key`、`X-Request-ID`。没有速率限制中间件，只有 CORS 和请求号日志。

会话约定：先拿到 `session_id`，后续分析都带它。空闲 `DATA_AGENT_SESSION_TTL_SECONDS` 默认 1800 秒回收（`app/config.py`、`app/cluster/session_manager.py`）。表只在当前进程内存里。Helm Ingress 用 cookie `DATA_SESSION_ID` 做亲和（`helm/values.yaml`）；`DEPLOY.md` 写明多副本不亲和时，同一个 `session_id` 可能打到没有这张表的副本。

### 2.1 把数据放进会话

- `POST /api/v1/import/file`：multipart，字段 `file` 或 `file_path`、`dataset_name`、`session_id`、`sheet_name`、`limit`。上传按 5MB 块写入 `data/uploads/`，文件名只留 basename，含 `..` 或绝对路径则 400。
- `POST /api/v1/connect`：JSON `ConnectDBRequest`。PostgreSQL / MySQL / MSSQL / SQLite / File / MongoDB。Mongo 与 MCP 同一套参数：`mongo_filter`、`select_cols`、`limit`。行数、BSON、单元格上限默认 100_000 行、32MB、2_000_000 格（`DATA_AGENT_MONGO_*`）。
- `POST /api/v1/import/traces`：OTLP JSON、span JSON/NDJSON、CSV/Parquet，落成普通会话表。
- `GET /api/v1/examples`、`POST /api/v1/examples/{example_id}/run`：`example_id` 为 `erp` 或 `dota2`，body 可带 `session_id`。数据写进该会话，响应里有 Markdown 报告。

### 2.2 通用分析（非模态主路径）

这些接口不要求订单或利润字段。HTTP 成功体多是 `AnalysisResponse`：`summary_text`、`statistics`、`chart_spec`、`data_preview`（`docs/mcp_and_api_guide.md`）。

| 作用 | 方法与路径 |
| --- | --- |
| 自由只读 SQL | `POST /api/v1/tools/sql` |
| 画像 / 多维聚合 / 透视 | `/tools/eda`、`/tools/olap`、`/tools/pivot` |
| 相关、聚类、RFM、预测 | `/tools/correlation`、`/tools/clustering`、`/tools/rfm`、`/tools/timeseries` |
| 归因、假设检验、回归、方差分解 | `/tools/driver_analysis`、`/tools/spss_test`、`/tools/spss_regression`、`/tools/variance_decomposition` |
| 单点洞察 | `POST /api/v1/insights/outliers`、`/trends`、`/dominance` |
| 轻量编排 | `POST /api/v1/insights/discover` |
| 已导入 trace 上的漏斗、流、留存、页面、瀑布 | `POST /analytics/funnel`；`GET /analytics/flow|retention|pages|sessions`；`GET /analytics/trace/{trace_id}`、`/analytics/replay/{telemetry_session_id}` |

`InsightDiscoverRequest`（`app/schemas/requests.py`）字段：`session_id`、`dataset_name`、可选 `intent`、`target_metric`、`category_col`、`time_col`、`max_insights` 默认 8。`app/copilot/insight_engine.py` 的 `_intent_actions` 只按「异常 / 相关 / 集中 / 趋势」等关键词挑选 anomaly、correlation、dominance、trend；对不上就四类都跑。排序默认严重度；设了 `DATA_AGENT_LLM_BASE_URL` 才让外部兼容端点重排 id，失败退回严重度（`app/config.py`、`README.md`）。技能写明更深层的语义理解留在调用方 Agent。

`SQLSandboxRequest`：`sql_query`，`limit` 默认 100，可选 `endorsed_only`。`app/operators/sandbox.py` 只允许一条 `SELECT` 或 `EXPLAIN`，禁止 `read_csv` / `read_parquet` / `postgres_scan` 等外部表函数，查询期间关掉 `enable_external_access`。标识符必须匹配 `^[A-Za-z_][A-Za-z0-9_]*$`（`app/engine/sql_guard.py`）。`endorsed_only` 或会话规则 `endorsed_only_default` 为真时，非 `endorsed` 表直接 `PermissionError`，HTTP 变成 400。

给外部 Agent 拼装的三件套（`app/main.py` 注释：Independent tools for external Agent composition; no orchestration loop here）：

- `POST /api/v1/tools/compare_metric`
- `POST /api/v1/tools/decompose_change`
- `POST /api/v1/tools/analyze_sensitivity`

REST 的 body 就是请求模型本身。证据版本 `evidence.schema_version="2.0"`（`skills/data-analysis-service/references/analytical_contracts.md`）。契约里写明：严格模式要调用方自己声明 `complete_until`；跨度最多十年，日粒度最多 2000 天；服务不把非法值悄悄变成 0。

报告入口：

- `POST /api/v1/reports/discover`：按真实列给字段映射和时间窗候选。
- `POST /api/v1/reports/generate`：与 MCP `generate_business_report` 同一引擎。
- `GET /api/v1/reports/datasets?session_id=`：列出当前会话 `main` 里的表。

订单与折扣专项同样是 REST，但要 SUM 利润和完整的商品 / 数量 / 标价 / 折扣 / 销售额 / 成本 / 订单映射，缺了就 400 或在结果里写明跳过：

`/tools/investigate_orders`、`/tools/reconcile_order_amounts`、`/tools/analyze_discount_drivers`、`/tools/audit_discount_orders`、`/tools/simulate_discount_scenarios`。

### 2.3 会话旁边的治理面

清洗与建模：`POST /transform/clean`、`/transform/wide`，`GET|POST /transform/dag/models`，`POST /transform/dag/run`。DAG 同一阶段顺序执行，不是并发。

目录与指标：`GET|POST /catalog/tables`，`GET /catalog/lineage`，`GET|POST /catalog/metrics`，`POST /catalog/metrics/query`，`POST /catalog/semantic/import_yaml`，`GET /catalog/semantic/export_yaml`。

本体：schema / objects / links / actions / functions / interfaces 的 GET 与 POST，加上 `POST /ontology/instances/query`、`/interfaces/query`、`/instances/traverse`、`/actions/execute`、`/functions/evaluate`、`/validate`，`GET /ontology/entity_graph`、`GET /ontology/audit`。动作上的 `actor_role` 是本体侧 RBAC 与脱敏，不是 HTTP 登录。`README.md` 写明没有行级权限。MCP 动作 `dry_run` 默认 true，REST 默认 false（`docs/mcp_and_api_guide.md`）。

上下文与回放：`GET|POST /context/rules`、`GET|POST /context/guides`、`POST /context/endorse`、`POST /context/resolve`，`GET /trail/steps`、`GET /trail/playbooks`、`POST /trail/playbooks/export`、`POST /trail/playbooks/replay`，`GET /observability/context_health`。质量与激活：`POST /observability/assert`、`/observability/drift`，`POST /retl/sync`、`/retl/audience`、`/retl/alert`。

`POST /api/v1/retl/alert` 是出站 Webhook。平台值 `feishu`、`dingtalk`、`slack`，以及 `wecom` / `wechat` / `weixin` / `qywx` / `wxwork` / `wechat_work`（`app/retl/webhook_pusher.py`）。这是服务去推告警，不是别人来跟服务对话。

### 2.4 一条可照着打的通用调用

本地关闭鉴权时（生产应换成 `X-API-Key`，这里不写任何真实密钥）：

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/import/file \
  -F session_id=s1 -F dataset_name=orders -F file=@orders.csv
curl -s -X POST http://127.0.0.1:8000/api/v1/tools/eda \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"s1","dataset_name":"orders"}'
curl -s -X POST http://127.0.0.1:8000/api/v1/insights/discover \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"s1","dataset_name":"orders","intent":"只看趋势","max_insights":8}'
curl -s -X POST http://127.0.0.1:8000/api/v1/tools/sql \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"s1","sql_query":"SELECT * FROM orders","limit":100}'
```

字段和窗口由调用方填好之后，再打 `POST /api/v1/tools/compare_metric`。技能把这一步标成外部 Agent 的首选，而不是先打 `/insights/discover`。

算子侧硬限制（调用会被 400 或错误字符串挡住，不是静默截断）：假设检验与回归扫描单元格超过 5_000_000 返回「请先聚合再检验 / 再回归」；回归自变量超过 40 列同样拒绝（`app/operators/spss/hypothesis.py`、`regression.py`）。单会话内存预算默认 4096MB，DuckDB `memory_limit` 按该值设置；实例还有 `DATA_AGENT_DUCKDB_MEMORY_LIMIT` 默认 `16GB`（`app/config.py`）。

## 3. MCP

`mcp = FastMCP("data-analysis-service")`（`app/mcp_server.py`）。传输由 `DATA_AGENT_MCP_TRANSPORT` 决定，默认 `stdio`。Streamable HTTP：

```bash
DATA_AGENT_MCP_TRANSPORT=streamable-http python -m app.mcp_server
```

默认 `DATA_AGENT_MCP_HOST=127.0.0.1`、`DATA_AGENT_MCP_SSE_PORT=8001`、`DATA_AGENT_MCP_PATH=/mcp`（`skills/data-analysis-service/SKILL.md`、`app/config.py`）。Claude Desktop / Cursor 的配置示例是 stdio：`python -m app.mcp_server`，环境变量只设 `PYTHONPATH`（`README.md`、`AGENTS.md`、`docs/mcp_and_api_guide.md`）。

64 个工具与 REST 共用算子，名字不完全相同：

| MCP | REST |
| --- | --- |
| `import_excel_or_csv` | `POST /api/v1/import/file`（MCP 吃服务器上的 `file_path`，REST 还可以 multipart 上传） |
| `connect_and_load_db` | `POST /api/v1/connect` |
| `import_traces`（字段 `fmt`） | `POST /api/v1/import/traces`（字段 `format`） |
| `eda_profile` | `POST /api/v1/tools/eda` |
| `memory_olap_aggregation` | `POST /api/v1/tools/olap` |
| `duckdb_sql_sandbox` | `POST /api/v1/tools/sql` |
| `driver_attribution_analysis` | `POST /api/v1/tools/driver_analysis` |
| `spss_hypothesis_test` / `spss_regression_analysis` | `/tools/spss_test`、`/tools/spss_regression` |
| `detect_automated_insights` | 拆成 `/insights/outliers`、`/trends`、`/dominance`。MCP 把三项包在 `insights` 里 |
| `discover_insights` | `POST /api/v1/insights/discover`。MCP 叙述在 `summary`，HTTP 在 `summary_text` |
| `discover_business_report` / `generate_business_report` | `/reports/discover`、`/reports/generate`。MCP 的 generate 要 `session_id`、`dataset_name` 再加 `config` 字典 |
| `compare_metric`、`decompose_change`、`analyze_sensitivity` 及五个订单/折扣工具 | 同名路径 `POST /api/v1/tools/<name>`。MCP 参数是一个 typed `request` 对象；REST body 不再包一层 |
| `list_session_datasets` | 没有同名路由。相近的是 `GET /catalog/tables` 与 `GET /reports/datasets` |
| `send_operational_webhook_alert` | `POST /api/v1/retl/alert` |
| `set_workspace_context_rules`、`register_context_guide`、`endorse_context_asset`、`resolve_session_context` | `/context/rules|guides|endorse|resolve` |
| `list_analysis_trail`、`export_analysis_playbook`、`replay_analysis_playbook` | `/trail/steps`、`/trail/playbooks/export`、`/trail/playbooks/replay` |
| `audit_agent_context_health` | `GET /api/v1/observability/context_health` |

多数旧工具返回 JSON 字符串。`compare_metric` 起的契约工具直接 `return` dict（`compare_metric_tool` 等）。`ontology_execute_action` 的描述写明 `dry_run` 默认 true。

MCP 进程与 HTTP 进程不共享内存。stdio 子进程里的 `session_id` 只在那个进程里有效；HTTP 8000 上的看板会话看不到它，反过来也一样。仓库没有把两边会话打通的代码。

## 4. 看板实际打了哪些接口

`GET /dashboard` 读 `app/web/templates/dashboard.html`。侧栏按摄取 → 清洗 → 建模 → 分析 → 质量 → 激活，外加示例（`dashboard.html` 导航按钮）。`dashboard.js` 把 `session_id` 放在输入框、`localStorage` 键 `das.session_id`，也接受 URL `?session_id=`（字符集 `[A-Za-z0-9_-]{1,64}`）。`apiUrl()` 拒绝带 scheme 的地址，只拼同源 `/api/v1`。

| 区块 | 文件 | 实际请求 |
| --- | --- | --- |
| 导入文件 / 连库 / Trace | `sections/ingest.js` | `POST /import/file`（这段用裸 `fetch`，同样不带 API Key）、`POST /connect`、`POST /import/traces` |
| 清洗 / 宽表 / DAG | `sections/transform.js` | `/transform/clean`、`/wide`、`/dag/models`、`/dag/run` |
| 本体与指标 | `sections/model.js`、`ontology-playground.js` | objects、links、actions、schema、entity_graph、instances/query、instances/traverse、actions/execute、audit、catalog tables/lineage/metrics、metrics/query |
| 分析页签 | `sections/analyze.js` | eda、olap、driver_analysis、spss_test、spss_regression、variance_decomposition、insights/outliers、trends、dominance、analytics/funnel、flow、retention、tools/timeseries |
| 智能分析报告 | `sections/report.js` | `GET /reports/datasets`，`POST /reports/discover`，然后按字段是否齐调用 compare_metric、decompose_change、analyze_sensitivity、investigate_orders、reconcile_order_amounts、analyze_discount_drivers、audit_discount_orders、simulate_discount_scenarios。下钻再打 `investigate_orders`，body 用响应里的 `drilldown.request` |
| 质量 / 激活 | `sections/govern.js` | assert、drift、retl/sync、audience、alert |
| 示例按钮 | `dashboard.js` `runExample` | `POST /examples/erp/run` 或 `/examples/dota2/run`。ERP 跑完若存在 `window.ERPProfitReport`，再用同一 `api` 去打 `POST /tools/sql`（`erp-profit-report.js`，SQL 文本在 `erp-profit-queries.js`，限 800 行）。这是示例利润页，不是任意表的入口 |

看板分析导航没有这些按钮，尽管 REST/MCP 已有：`/tools/sql`（除 ERP 示例利润页）、`/tools/correlation`、`/pivot`、`/clustering`、`/rfm`、`/insights/discover`、`/reports/generate`，以及全部 `/context/*`、`/trail/*`、语义 YAML、`context_health`。`report.js` 不调用 `/reports/generate`，它自己把 discover 的建议拆成多次工具 POST。

因此：人在看板里做「任意表」分析，走的是报告页的字段表单加上分析页的固定算子；自由 SQL、相关、透视、聚类、RFM、intent 编排主要留给 REST/MCP 调用方。

`tests/test_auth_and_logging.py` 断言 `GET /dashboard` 与 `GET /static/dashboard.js` 为 200，即使 API Key 开着。开着 Key 时，看板后续 `fetch` 会 401，因为前端没有地方填 Key。README 的本地启动示例用 `DATA_AGENT_REQUIRE_AUTH=false`。

## 5. Skill 怎么把调用面交给 Agent

唯一技能包是 `skills/data-analysis-service/`。`SKILL.md` 的 description 用导入、清洗、指标、检验、漏斗、本体、Reverse ETL 等触发词，不包含「经营助手」。

它把调用顺序写成：

1. `connect_and_load_db` 或 `import_excel_or_csv` 或 `import_traces`，记住返回的 `session_id`。
2. 分析前可以 `resolve_session_context`，拿到四层上下文和背书警告。
3. 通用算子用各自工具名。`discover_insights` 的 `intent` 只是轻偏置。
4. 外部 Agent 组合优先 `compare_metric`、`decompose_change`、`analyze_sensitivity`。原文：No Agent loop is added。
5. 订单调查放在敏感性之后，用 `investigate_orders(request)`。后面三节是金额深查、折扣驱动、折扣专项和情景压力，都声明只读、无 Agent 循环。
6. 告警用 `send_operational_webhook_alert`，失败也返回 `simulated_payload`，状态仍是 `FAILED`。

`references/mcp_tools.md` 有参数表。`references/analytical_contracts.md` 规定时间窗、完整性水位和 evidence v2。`references/operators.md`、`business_reports.md` 是算子与报告字段说明。`AGENTS.md` 要求改算子时同步这些文件和 `app/mcp_server.py`，说明技能文本就是对外契约的一部分，不是运行时插件目录。

## 6. 限制与鉴权（只列仓库里写明的）

| 项 | 证据 | 行为 |
| --- | --- | --- |
| API Key | `app/security.py`、`DEPLOY.md` | 仅 `/api/v1`。Header 名 `X-API-Key`。比较用 `secrets.compare_digest`，不提前返回 |
| 未配置 Key | `validate_auth_config` | `REQUIRE_AUTH` 默认 true，拒绝启动。显式 false 才裸奔 |
| MCP 网络面 | `run_mcp_server` | 无 Key。streamable-http 默认绑 127.0.0.1。若改成 0.0.0.0，仓库里没有第二道认证 |
| 看板 | `dashboard.js` `api()`、`ingest.js` 的 `fetch` | 不发送 `X-API-Key` |
| SQL | `sandbox.py`、`sql_guard.py` | 单条只读；禁外部扫描函数；谓词禁 `;`、注释和 DROP/INSERT 等词 |
| 背书模式 | `sandbox.py`、技能 Context Studio 节 | `endorsed_only` 拦住非 endorsed / deprecated 表 |
| 会话 | `session_manager.py`、`DEPLOY.md` | 单进程、TTL 1800s、每会话 4096MB。本体目录进程内全局，无行级权限 |
| Mongo | `app/config.py` | 默认 10 万行、32MB BSON、200 万格 |
| 检验 / 回归 | `app/operators/spss/` | 500 万单元格、40 个自变量 |
| 契约工具 | `analytical_contracts.md`、技能 5c–5h | 日粒度 ≤2000 天、跨度 ≤10 年；订单明细默认 20、limit ≤500；情景列表每项 ≤12；`cost_share_cases` 1–5 个 |
| 质量规则 | `docs/mcp_and_api_guide.md` | 只实现 `not_null`、`unique`、`between`、`row_count`，其余记 `unsupported_rule` |
| 上传 | `app/main.py` `_upload_basename` | 拒绝路径穿越。省略 `sheet_name` 读第一张表；`.xls` 拒绝 |
| 速率 | `app/main.py` 中间件只有 CORS 与请求日志 | 没有令牌桶或配额 |
| 日志 | `request_context_middleware` | 只记方法、路径、状态、耗时，不记 body 和 Key |

## 7. 和经营助手 / bot 流可能的接缝

仓库里没有名为经营助手的客户端、路由、会话协议或 bot token。下面只是现有入口能接上的位置。

1. **技能已经指了外部 Agent 该调哪三个工具。** `SKILL.md` 第 5d 节写 Prefer `compare_metric`、`decompose_change`、`analyze_sensitivity`，并写 No Agent loop。bot 若要多轮追问，循环在 bot 自己那边；每轮 body 自带 `session_id`、指标种类、左闭右开窗口和调用方声明的完整性水位。MCP 要把这些放进 `request`，REST 不要多包一层。
2. **文档点名的调用方是别的框架，不是经营助手。** `docs/mcp_and_api_guide.md` 第 1 节是 Claude Desktop / Cursor 的 stdio MCP；第 2 节是 Dify / LangChain / AutoGen 走 REST。这是接缝说明，不是已实现的适配器。
3. **自然语言只到关键词。** `POST /insights/discover` 和 MCP `discover_insights` 的 `intent` 不能代替经营问答。对不上四类关键词时四类全跑。`DATA_AGENT_LLM_*` 只重排已有洞察 id，超时默认 3 秒，失败退回严重度。
4. **分析前可取的「业务说法」在 Context Studio，不在聊天记录。** `POST /context/resolve` 或 MCP `resolve_session_context` 返回工作区规则、Markdown 指南、语义层和背书警告。指南靠 `register_context_guide` 事先写入，不会从 bot 对话自动生长。
5. **经营向页面是浏览器表单，不是 bot。** `sections/report.js` 先 `reports/discover` 填表，人确认窗口和维度后再发契约工具；映射字段全齐才发订单和折扣工具。bot 可以复用同一串 URL，但要自己做「缺字段就停」的判断。`/reports/generate` 仍可用，看板当前没调它。
6. **出站通知可以接到飞书 / 企业微信 / 钉钉 / Slack，方向相反。** `send_operational_webhook_alert` 与 `POST /retl/alert` 把标题和正文推到调用方给的 `webhook_url`。没有入站消息回调，也没有把用户回复再送回分析的路由。
7. **多轮必须粘住同一个进程里的同一个 `session_id`。** TTL 30 分钟无访问会丢表。MCP stdio 与 HTTP 8000 是两个进程时会话不共享。Helm 的亲和 cookie 叫 `DATA_SESSION_ID`，应用代码本身不发这个 cookie，它是 Ingress 注解。bot 若直连 Pod，要自己保证后续请求落到持有该会话的进程。
8. **开了 API Key 之后，看板不能当 bot 的浏览器替身。** bot 走 REST 必须自己带 `X-API-Key`。MCP stdio 由本机启动命令继承环境，不读这个 Header。本体 `actor_role` 是另一套，只影响对象查询脱敏和动作是否允许执行。
9. **示例脚本不是远程接口。** `analyze_erp.py` 在进程里调用 `app.examples.erp`。远程 bot 要看同样的 ERP 演示，应打 `POST /api/v1/examples/erp/run`，而不是去执行该脚本。

未在本仓库证实、因此不写成事实的：经营助手部署在哪台机器、它现在是否已经在调这些 URL、生产 Key 的存放位置、8001 在现网是否真的有进程。Helm 只声明了端口；默认镜像命令只起 8000。
