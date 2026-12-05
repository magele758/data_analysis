# 13.1 Wave 1c 试点总报告（公开仓脱敏版）

## 1. 一页结论总览

| 主控需要判断的问题 | 结论 |
| --- | --- |
| 现在能做多深 | 已进入同一 DuckDB 会话的表、文件和 trace 可以做画像、切片、质量检查、统计检验、有限预测与可对账归因，再输出证据、叙述和图表。订单利润和折扣另有字段映射齐备后的核查、对账和情景工具。通用表当前缺少按维度拆解比率，将组内率变化和分母结构变化逐项对账的能力。 |
| 有哪些调用面 | REST/OpenAPI、FastMCP、同源看板和 Agent Skill 共用算子。上一轮调用面快照记了 87 个 REST 处理函数、64 个 MCP 工具，clean HEAD 实核为 63 个 MCP 工具。clean HEAD 的看板缺少六个已有通用入口，开 Key 时 API 请求缺少鉴权头。独立 REST 与 MCP 进程的会话各自有效。 |
| 部署在哪 | 2026-12-04 20:52 +08 的运行记录确认 Ubuntu2 上的用户级 `data-agent.service` 通过检出内 `.venv` 启动 uvicorn，Ubuntu2 Tailscale 地址 `:8000/health` 返回 200（`127.0.0.1:8000` 拒绝连接）。Ubuntu1 在对应路径、端口和用户单元的检查范围内未发现服务。Ubuntu2 的 8001 已被其他非 data-agent 服务占用。运行鉴权、8000 内是否挂载 MCP、外部调用方仍未核实。 |
| 下一波先做什么 | 批准 **Pilot-2A**。先裁决旧快照的收敛方式，推荐把已盘点的 10 文件改动经独立前置 PR 收敛到主线。再并行做 P0-A 看板鉴权与通用入口、P0-B 比率按维度拆解。用开 Key 的看板导入通用表并完成发现、SQL 和相关检查，用同一 REST 会话完成比率对账，另建 MCP 会话核对同一输入的结果。P1 的洞察与会话挂载、P2 的统计与质量扩展随后推进。 |

「非模态」在本报告中指结构化表、文件或已落地的 trace/事件，经会话算子完成分析。业务语义、多轮追问及行动判断由调用方承担。证据编号见第 6 节。公开仓版本已移除主机 IP、用户名、本机/远端绝对家目录路径及无关同机服务细节。

## 2. 非模态数据分析能力深度与边界

### 通用引擎

| 能力层 | 已核实能力和限制 |
| --- | --- |
| 接入与会话 | 连接器工厂接受 PostgreSQL、MySQL、MSSQL、MongoDB、SQLite、DuckDB 和本地文件，另有独立文件和 trace 导入。CSV、Parquet、JSON/NDJSON/JSONL 由 DuckDB 读入 Arrow，XLSX 流式解析 worksheet XML，省略工作表时读第一张，旧 XLS 拒绝；DuckDB 文件只读连接。关系库默认用 ConnectorX 物化，PostgreSQL/MySQL 支持 DuckDB ATTACH scanner 下推，MSSQL 只有物化。MongoDB 只读 `find`，筛选、顶层投影和 limit 在源端执行，默认 10 万行、32 MB BSON、200 万单元格，不支持 SQL 谓词、聚合管道、scanner 或分区读。导入后以 `session_id` 和表名复用，一会话一条内存 DuckDB 连接，Arrow 登记表，默认空闲 1,800 秒、单会话 4,096 MB，关会话清溢写目录。实例设置另有 `DATA_AGENT_DUCKDB_MEMORY_LIMIT` 默认 16 GB。 |
| 画像与建模 | 三种样本推断角色为度量、类别维、时间维。清洗支持去重、均值/中位数/众数/常数填充和缩尾。EDA 给空值、均值、标准差、分位数、偏度、峰度，超过 10 万行时 distinct 和分位数用近似值，未定义的矩返回 null。OLAP 支持 SUM/AVG/COUNT/MIN/MAX、ROLLUP、CUBE、透视。DAG 使用单条只读 SQL、Kahn 拓扑、同阶段顺序物化与影子表切换，`view`/`ephemeral` 成视图，`incremental` 有 `unique_key` 时按键合并。 |
| 语义、归因与敏感性 | 指标在本表先聚合，外键到主键最多两跳，拒绝一对多扇出。RATIO 用总和之比，支持 dbt MetricFlow YAML 导入导出。`compare_metric` 支持 sum、ratio、distinct_count、closing_balance，窗口左闭右开，按自然日/周/月/季/年。`decompose_change` 支持 SUM 的维度贡献、比率的整体分子/分母中点拆解及通过校验的利润桥。`analyze_sensitivity` 可用 MAD/IQR/Z-score，按组拟合、按行或实体排除后重算，保留源行。传统 driver 对 SUM 做闭合贡献，非 SUM 的 Sun-Shapley 为 null。量率 Laspeyres 只用首个路径维度，分别列量、率、交互。方差分解提供组间/组内闭合，Sun-Shapley 最多 4 维 24 种顺序，交互项只在恰好两维且设计平衡时返回，交叉分组超过 20 万先聚合。 |
| 统计、洞察与预测 | Pearson/Spearman 带 Benjamini-Hochberg q 值，分组可提示 Simpson 悖论，Spearman 并列用 DuckDB `RANK()`。支持独立 t（Levene + Welch）、配对 t、单因素 ANOVA + Tukey、双因素 ANOVA、卡方、Mann-Whitney，显著结论同时过 p 值和效应量门槛。OLS 提供 R²、F、系数置信区间、VIF>10 告警及 Durbin-Watson，另有二元 Logit。检验/回归会取列到 pandas/numpy，超 500 万单元格先聚合，回归最多 40 个自变量。异常支持 z-score、IQR、IsolationForest，趋势用斜率/拐点，集中度用基尼/帕累托，另有 KMeans（至少 10 行，可用轮廓系数选 k）和 RFM。预测至少 10 时点，固定 ARIMA(1,1,1) 或加法趋势指数平滑，缺口补零，输出全序列拟合与留出 MAPE，并对比朴素/季节朴素基线。 |
| Trace、治理与输出 | OTLP JSON、span JSON/NDJSON、CSV/Parquet 规整为固定 span/event 列。导入后可做有序漏斗、页面流向桑基、N 日队列留存、PV/UV/停留、trace span 瀑布及按遥测会话点击回放。目录/血缘、语义、本体都指向会话表。本体包括对象、链接、接口、函数和动作，执行器为 WEBHOOK、SQL_MUTATION、REVERSE_ETL_SYNC、FUNCTION。质量规则为 `not_null`、`unique`、`between`、`row_count`，其他标为 `unsupported_rule` 并失败。Schema 漂移比较字段增减与类型。反向写出支持 PostgreSQL/MySQL、SQLite、Parquet/CSV。模板叙述由本地 Jinja/代码生成；Vega-Lite/ECharts 按算子提供瀑布、散点、预测折线与区间、漏斗柱、桑基和留存热力。 |
| 单机与有限分片 | EDA、OLAP、Driver 主要在当前连接执行。Ray 默认关闭，仅覆盖达阈值（默认 100 万行）的 Pearson 充分统计量和方差分组矩合并。临时 Parquet 分片可由 Ray 或本进程执行，方差分解写不了临时文件则用 session 后端。文件加载可以哈希分桶并行（最多 32 桶，不保证源顺序）。DuckDB 1.5.5 的千万行测量是历史单次记录，未形成性能承诺。 |

### 字段映射驱动的业务专项

通用业务报告当前只接受可加总 SUM，最多 8 个精确匹配过滤条件。校验通过的完整量价成本映射才进入层次中点利润桥。五个只读专项分别做订单调查、金额账式核对、折扣驱动、订单折扣审计和折扣上限情景及多成本销量边界，依赖 SUM 利润与商品、数量、标价、折扣、销售额、成本、订单七项映射。字段缺失时 API 报错或在结果中明确跳过。算子证据记录方法、SQL、扫描行数、耗时与限制，新契约采用 evidence v2，`causal_claim=false`。销量下降由调用方假设，违规判定和需求弹性估计超出这些工具的结论范围。[证据 1、2、5]

### 明确缺口

- 会话表与部分治理状态随进程存在，重启或跨 worker 后会话表不可见。本体目录在进程内全局，无行级数据权限。仓内架构图画了 CDC 消费者和环缓冲，仓内只有可选采集示例的环缓冲，主应用缺 CDC 消费者。页面分析缺跳出率和图表 spec。
- 工厂未注册 ClickHouse、Snowflake、MotherDuck。MotherDuck 只有 ATTACH 字符串生成和字符串测试，文档虽提及支持，主接入路径拒绝其 scheme。JSON 可作为文本保留或由 `json_each` 建模。图像、音频、自由文本嵌入和非结构化文档解析无相应算子。
- 预测缺自动选阶、Prophet 和外生变量，clean HEAD 的频率识别主要覆盖日/月，实际值全零时 MAPE 返回 0.0。NLG 提到岭回归，现有回归只有 OLS/Logit。质量断言缺集合、正则、外键和分布漂移等规则，schema 漂移要调用方给基线。
- 比率维度分解、财务日历、自动同比对齐、滚动窗口、缺失快照结转和周同比均有缺口。预算差异、本量利、因果识别无全自动流程。旧算子的 evidence 尚未全面迁移到 v2，使用严格契约应直接调用新工具。[证据 1、5]

### clean HEAD 与旧快照

| 接缝 | 上一轮脏快照 `8fd35a7` / `e7d7919` | clean HEAD `0321345` |
| --- | --- | --- |
| MCP 工具与传输 | 64 个工具，含 `register_dag_model`；有 `run_mcp_server` 承接 stdio、streamable-http/http、SSE；有 `MCP_HOST`、`MCP_PATH` 配置。 | 63 个工具；上述注册工具和独立启动函数均缺，入口直接 `mcp.run()`。设置类只有 `MCP_TRANSPORT` 和默认 8001 的 `MCP_SSE_PORT`，入口未引入 settings。工具列表与文档标题计数需要以选定施工基线重核。 |
| 看板会话 | `dashboard.js` 读取 `?session_id=`（`[A-Za-z0-9_-]{1,64}`）和 `?dataset=`。 | 恢复会话只读 `localStorage["das.session_id"]`，无 URL 参数解析。看板鉴权改动与旧快照的 URL 恢复改动相邻。 |
| 会话回收 | `_evict_session_aux_stores` 清理 trail、meta、context、lineage、semantic、DAG、ontology 的会话辅助存储。 | `close()` 关闭连接、清 `datasets`、删临时目录，辅助存储清理缺席。同进程挂载 MCP 前应处理。 |
| 配套测试与文档 | 有 `test_dashboard_session_url.py`、`test_mcp_transport_and_dag.py`、`test_session_eviction_cleanup.py`，并调整了 Skill、MCP 工具参考及算子手册。 | 三个测试文件缺席，文档为旧口径。 |

两份旧快照比较无文件差异，均不在 clean HEAD 祖先链上，与 clean HEAD 有 10 文件差异。Ubuntu2 当时处于第三种状态，同一个 `0321345` 提交上有两个已跟踪文件改动，其内容和行为影响仍未核实。[证据 4、5]

## 3. 调用面全景

| 入口 | 已核实的调用方式 | 关键接缝 |
| --- | --- | --- |
| REST / OpenAPI | 文档入口 `uvicorn app.main:app --host 0.0.0.0 --port 8000`，`/docs`、`/openapi.json` 查契约。上一轮快照有 87 个 `/api/v1` 处理函数，77 条不同路径，10 条同时支持 GET/POST。另有 `GET /health` 与 `GET /dashboard`。 | 首次 `POST /api/v1/import/file`、`/connect` 或 `/import/traces` 建表。后续在 `/tools/*`、`/insights/*`、`/analytics/*`、`/reports/*` 等复用会话。`/reports/discover` 给字段和时间窗候选，`/reports/generate` 对应 MCP 的同一报告引擎，`/reports/datasets` 列当前会话的 main 表。 |
| FastMCP | `python -m app.mcp_server` 对应 FastMCP 服务 `data-analysis-service`。旧快照 stdio 默认无端口，streamable-http/http 默认 `127.0.0.1:8001/mcp`，SSE 用同 host/port。clean HEAD 的启动差异见第 2 节。 | MCP 导文件需要服务器可见路径，REST 还接受 multipart。Trace 参数 MCP 为 `fmt`、REST 为 `format`。旧 MCP 工具多返回 JSON 字符串，契约工具返回 dict，MCP 接收 typed `request`，REST body 直接传模型。MCP discover 的叙述键为 `summary`，REST 为 `summary_text`；MCP 报告生成另传 `config`。MCP `list_session_datasets` 可对照 REST 的目录或报告表列表。独立进程之间的 `session_id` 各自有效。 |
| 浏览器看板 | `GET /dashboard` 加载 `/static`，经 `apiUrl()` 拼同源 `/api/v1`，拒绝带 scheme 的地址。侧栏按摄取、清洗、建模、分析、质量、激活和示例组织。 | 分析页有 EDA、OLAP、归因、检验、回归、方差分解、异常、趋势、支配度、漏斗、流向、留存和预测。报告页先 `reports/discover`，人确认后按字段发契约工具和订单专项，下钻复用 `drilldown.request`。报告页不调用 `reports/generate`。clean HEAD 的分析页缺 SQL、相关、透视、聚类、RFM、discover 六项；ERP 示例有独立 SQL 用途（限 800 行）。上轮所查页面还未暴露 Context Studio、trail、语义 YAML 和 context health。 |
| Agent Skill | 唯一仓内技能包是 `skills/data-analysis-service/`，由导入、清洗、指标、检验、漏斗、本体、Reverse ETL 等任务触发，经 MCP 或 REST 调用。 | 建表后可 `resolve_session_context` 取工作区规则、预先登记的 Markdown 指南、语义层和背书警告。外部 Agent 优先组合 `compare_metric`、`decompose_change`、`analyze_sensitivity`，再依字段进入订单专项。严格时间窗由调用方声明 `complete_until`，跨度 ≤10 年、日粒度 ≤2,000 天，非法值按契约处理。订单明细默认 20、上限 500，情景列表每项 ≤12，`cost_share_cases` 为 1–5 个。 |
| 脚本与采集示例 | ERP/Dota2 示例脚本直接用进程内 SessionManager。远程可经 `POST /api/v1/examples/{erp\|dota2}/run` 在会话中写表、返回 Markdown，列表用 `GET /api/v1/examples`。独立采集示例监听 8100 的 `/api/v1/collect`。 | 采集结果再走 `import_traces`。进程内例程绕过 HTTP 鉴权，调用方交互仍由其自身编排。 |

**鉴权与数据访问。** REST 全局依赖按 `/api/v1` 前缀执行 Key 校验，缺 Key 为 401、错 Key 为 403。比较使用 `secrets.compare_digest` 且不提前返回。默认要求鉴权，`REQUIRE_AUTH=true` 且无 Key 时启动拒绝，显式关闭且无 Key 才放开并记录警告。`/health`、`/dashboard`、`/static` 在前缀之外。CORS 默认回环的两个 8000 源，允许 GET/POST/OPTIONS 和 Content-Type、X-API-Key、X-Request-ID。请求日志记录方法、路径、状态、耗时，省略 body 和 Key，仓内无速率限制。看板的统一 `api()` 和文件上传裸 `fetch` 都缺鉴权头，开 Key 时页面可打开，后续请求返回 401。快照的独立网络 MCP 启动路径未做 Key 校验。

**SQL 与治理。** SQL 沙箱只接受一条 SELECT/EXPLAIN，默认 limit 100，限制标识符与谓词，禁止外部扫描函数，并在查询期间关掉外部访问。`endorsed_only` 或会话默认背书规则拒绝非 endorsed 表，REST 映射为 400。REST 上传以 5 MB 块写入 `data/uploads/`，文件名经过 basename 校验，拒绝含 `..` 或绝对路径。清洗、宽表、DAG、目录/血缘、指标与语义 YAML、本体定义与实例遍历、动作/函数/审计、Context Studio、trail/playbook、质量/漂移和激活分别走 `/transform/*`、`/catalog/*`、`/ontology/*`、`/context/*`、`/trail/*`、`/observability/*`、`/retl/*`。本体 `actor_role` 用于 RBAC/脱敏。执行动作时 MCP 默认 `dry_run=true`，REST 默认 false。

常见 REST 分析成功体 `AnalysisResponse` 包含 `summary_text`、`statistics`、`chart_spec`、`data_preview`。五个专项在 REST 的 `/api/v1/tools/` 和 MCP 使用同名操作 `investigate_orders`、`reconcile_order_amounts`、`analyze_discount_drivers`、`audit_discount_orders`、`simulate_discount_scenarios`。通用路径的典型调用为导入 → `POST /tools/eda` → `POST /tools/sql`，字段与时间窗确认后调用 `POST /tools/compare_metric`，这些路径均以 `/api/v1` 为前缀。[证据 2]

**外部 Agent 接缝。** `discover_insights` 用关键词偏置异常、相关、集中、趋势，未命中时四类都跑。上限为 5 个度量、3 个类别维、1 个时间维，`max_insights` 默认 8。设置 `DATA_AGENT_LLM_BASE_URL` 后才调用外部模型重排已有 id，输入限于 id、标题、严重度和证据字段，默认超时 3 秒，失败回退严重度排序。Claude Desktop/Cursor 的文档示例走 stdio，Dify/LangChain/AutoGen 的文档示例走 REST。飞书、钉钉、Slack、企业微信及通用 JSON Webhook 是出站告警，失败返回 `FAILED` 和 `simulated_payload`，仓内无入站回复路由。仓内无经营助手专用客户端、会话协议或 bot token，经营助手等实际外部调用方的部署位置及调用情况仍未核实。多轮请求须命中持有会话的进程，Helm 的 `DATA_SESSION_ID` 是 Ingress 亲和配置，应用本身不发该 cookie。[证据 1、2、5]

## 4. 部署位置核验

| 主题 | 仓内证据 | 运行证据（2026-12-04 20:52 +08） | 仍未核实项 |
| --- | --- | --- | --- |
| 主机 | 仓内无 Ubuntu1/Ubuntu2、Tailscale、`ts.net`、目标 IP/SSH 主机名或 kubeconfig。 | 两台均通过 SSH 别名 `ubuntu1` / `ubuntu2` 连接成功，操作系统 hostname 相同。`ubuntu2`（Tailscale 地址 / 内网地址略）确认运行 data-agent。`ubuntu1`（Tailscale 地址 / 内网地址略）对应部署目录、启动脚本、env 文件和用户级单元均缺失，8000/8001 无监听，回环 8000 拒绝。 | Ubuntu1 对应目录之外的检出、两台的系统级同名单元、是否有其他集群部署仍未核实。 |
| 启动方式 | `DEPLOY.md` 写本地/主机 `docker run -p 8000:8000` 与 Helm。Docker 镜像为 `python:3.13-slim`、仅启 uvicorn，健康检查用回环 8000。语义化 tag 触发多架构 GHCR `ghcr.io/magele758/data_analysis` 发布，workflow 止于推镜像。 | `systemctl --user` 显示 Ubuntu2 的 `data-agent.service` active/running，工作目录 `<deploy-root>/data-agent`，启动脚本 `<deploy-root>/data-agent-run.sh` 加载同级 `data-agent.env` 后 exec 检出内的 `.venv/bin/uvicorn app.main:app`。单元 `Restart=always`、`WantedBy=default.target`。两台 `docker ps -a` 未见匹配容器。 | `is-enabled`、linger、开机拉起、服务启动时长与日志内容仍未核实。 |
| 端口与 MCP | 默认镜像只暴露 8000。Helm values/Service 额外声明 8001 的 `mcp-sse`，`.env.example` 与设置类的 MCP 端口默认为 8001。Cursor 示例为 8000，Claude 本地预览配置写 8010。 | Ubuntu2 仅见一个 data-agent uvicorn，绑定 Ubuntu2 Tailscale 地址 `:8000`，回环 8000 连接拒绝。发起端访问 Ubuntu2 Tailscale 地址的 `/health` 返回 200，`server: uvicorn`，JSON 为 `{"status":"ok","version":"0.1.0"}`。8001 由其他非 data-agent 进程绑定 `0.0.0.0:8001`，HTTP 返回 HTML。同机另有独立的其他用户级 MCP 服务。 | 8000 内是否挂载 data-agent MCP/SSE、其他传输地址、8010、保护路由实际鉴权及外部调用方仍未核实。Wave 2 设计的本机端口采样仅适用于其观察环境。 |
| 代码与环境 | `.env.example` 是占位，文档要求生产设置 API Keys。旧快照的仓内检索未发现填好的 `.env`、Compose、Ansible inventory 或 systemd unit。 | Ubuntu2 当时为 `main`／`032134537a7d1955bba05639dd6077e796089120`，`app/cluster/session_manager.py`、`app/web/static/dashboard.js` 有已跟踪修改。env 文件权限 600，探针仅取六个行首 `NAME=` 名字，即 `DATA_AGENT_HOST`、`DATA_AGENT_PORT`、`DATA_AGENT_REQUIRE_AUTH`、`DATA_AGENT_DUCKDB_MEMORY_LIMIT`、`DATA_AGENT_CORS_ALLOW_ORIGINS`、`DATA_AGENT_LOG_LEVEL`。监听地址来自进程参数。 | 环境取值、Key 是否配置及其位置、`export` 等其他书写形式、两文件 diff 与忽略文件仍未核实。行首名单未出现 `DATA_AGENT_API_KEYS` / `DATA_AGENT_MCP_SSE_PORT`，探针范围仅覆盖该书写形式。 |
| 集群与发布配置 | Helm values 有三副本、ClusterIP、nginx Ingress cookie 亲和与默认关闭的可选 Ray。仓内有 Service 与 Ray 模板，缺 Chart.yaml、Deployment 和 Ingress 模板，没有集群、namespace 或节点绑定。GitHub Actions 的 Ubuntu 字样和 MongoDB Ubuntu 包名属于构建/测试环境。`DEPLOY.md` 仍指向已不存在的 `ci.yml`，现行三档 workflow 与镜像发布分开。 | 已观察到 Ubuntu2 的单进程部署。 | 未执行 `kubectl` 或 `helm list`，集群与多副本亲和是否另有使用仍未核实。 |

运行核验只探测已有进程、单元、端口及公开健康检查，按原记录未读环境取值、未重启服务。Wave 2 以 Ubuntu2 的 Tailscale 健康检查地址作当前验证目标，避开现有 8001。部署前先核明并保全 Ubuntu2 两处未提交修改。若改变部署形式，需提前处理自动重启的既有 8000 用户单元。用 SSH 别名（`ubuntu1`/`ubuntu2`）或 Tailscale 地址区分机器，并将 Ubuntu1 的部署视为新增落点。[证据 2、3、4、5]

## 5. 下一波落地建议与硬验收

### 施工前裁决

推荐策略 A，把旧快照的 10 文件与三份配套测试作为独立前置 PR 复核并入主线。备选 B 从 clean HEAD 施工，在 P1-B 重建启动配置并解决后续冲突。备选 C 在确认使用方无依赖后弃用快照，P1-B 仍要补启动配置。先裁决再改 P0-A 与 P1-B。Ubuntu2 的两处未提交文件需单独核对，上一轮脏快照的合并无法代替该核对。看板首战推荐手填 Key 的 `sessionStorage` 过渡方案，服务端会话 cookie 另行决策。P1-B 默认关闭的同进程挂载也留待主控批准。

在施工基线准备 `.venv`，记录 `scripts/ci_gates.sh fast` 和 `DATA_AGENT_API_KEYS=test-key-12345 scripts/ci_gates.sh merge` 基线，merge 用 DuckDB 1.5.5。下列 `test-key-12345` 为测试占位。新增定向用例进入 merge 档。提交前执行 `.venv/bin/pytest tests/ -v`，full 环境准备隔离 MongoDB。测试用 TestClient、内存 ASGI 或临时端口。下面的命令用于验收拟议实现。

### P0 — 看板闭环与通用比率拆解

**P0-A 看板接入 Key 并补齐六个通用入口。** `dashboard.js` 加输入、`sessionStorage`、同源 `X-API-Key` 及 401/403 的可操作提示，`sections/ingest.js` 的 multipart 上传复用鉴权头并交由浏览器生成 Content-Type。`sections/analyze.js` 加 SQL、相关、透视、聚类、RFM、discover 页签和 discover 结果适配。Key 须留在浏览器会话存储，禁止写进 URL、日志和测试夹具。

- **Sync 清单** 更新 `README.md`、`DEPLOY.md` 的看板启动说明，新增 `tests/test_dashboard_auth_surface.py`，保留 `tests/test_dashboard_nav.py` 的导航契约。P0-A 复用现有接口。
- **硬验收**
  ```sh
  scripts/ci_gates.sh fast
  DATA_AGENT_API_KEYS=test-key-12345 .venv/bin/pytest tests/test_dashboard_auth_surface.py tests/test_dashboard_nav.py -v
  DATA_AGENT_API_KEYS=test-key-12345 scripts/ci_gates.sh merge
  ```
  用例覆盖无 Key 401、错 Key 403、正确 Key 200、上传头以及六条路由。人工用开 Key 的看板完成导入、SQL、相关、discover。

**P0-B 通用 ratio 按维度拆解。** 复用 `analytical_tools.Context` 的窗口、过滤、背书、无效行策略和 evidence v2，新增仅接受 ratio 且要求维度的 `ratio_dimension` mode。DuckDB 内按成员聚合分子、分母，以中点法拆组内率变动和分母份额变动，逐成员返回两项、合计、状态及对账误差。进出成员的贡献归入结构项，两期分母都为零的成员剔除并计数，负分母拒绝。`top_k` 用 `omitted_contributions` 保住对账，沿用 2,500 行查询和 `top_k≤500` 限制。各维度独立拆解，结果为会计分摊。

- **Sync 清单** `requests.py`、`responses.py`、`analytical_tools.py`、`narrative_builder.py`、`mcp_server.py` 的 `decompose_change` 说明与签名契约、`SKILL.md`、`references/analytical_contracts.md`、`docs/operators_guide.md`，以及新增金标测试。
- **硬验收**
  ```sh
  DATA_AGENT_API_KEYS=test-key-12345 .venv/bin/pytest tests/test_ratio_dimension_decomposition.py -v
  DATA_AGENT_API_KEYS=test-key-12345 scripts/ci_gates.sh merge
  ```
  手算金标 A 为 20/100→60/200，B 为 30/100→30/100，整体 0.25→0.30。A 的率效应约 +0.058333，B 的率效应为 0，两者结构效应均约 −0.004167。以未舍入数值计算，闭合误差 <1e-9。验证新进/退出、零/负分母、截断、过滤、无效行、非 ratio 请求拒绝、REST/MCP 结果同口径、evidence 2.0 与 `causal_claim=false`，并回归旧三模式。

### P1 — 洞察接续与会话挂载

**P1-A 洞察与自动发现。** 在 `insight_engine.py`、`outliers.py` 增可选 MAD（MAD=0 报不可评估），默认 z-score。保留旧证据字段，新增 evidence v2 与带待填项的 `next_actions` 请求模板。`business_report.py` 给出有序度量/时间候选、背书与上下文提示，排除疑似 id，SUM 报告之外的指标引导走 `compare_metric`。采用 P0-B 的 mode 名，复核 LLM 排序的外发字段。

- **Sync 清单** 两类 schemas、`mcp_server.py` 的发现工具入参与描述、`SKILL.md`、`references/operators.md`、`references/business_reports.md`、`docs/operators_guide.md`。若叙述协议有变，同步 `narrative_builder.py` 与测试。
- **硬验收** `DATA_AGENT_API_KEYS=test-key-12345 .venv/bin/pytest tests/test_insight_discovery_v2.py tests/test_copilot.py -v` 和 `DATA_AGENT_API_KEYS=test-key-12345 scripts/ci_gates.sh merge`。覆盖重尾、常数列、证据结构、补齐占位后模板通过请求校验、`complete_until` 由调用方填写、候选首选排除 id 和旧字段回归。

**P1-B MCP 与 REST 同进程共享会话。** 依赖前置 transport 配置与辅助存储回收。先在锁定的 fastmcp 版本验证 ASGI 挂载、lifespan 与日志，再在 `config.py`、`main.py`、`security.py`、`mcp_server.py` 加默认关闭的同进程 `/mcp` 与独立的 ASGI Key 校验。独立 MCP 非回环启动需有 Key。本地 stdio 仍由本地进程信任。复用 8000，避开 Ubuntu2 的 8001，TTL 与内存预算继续按进程管理。

- **Sync 清单** `mcp_server.py` 的启动约定、`SKILL.md`、`references/mcp_tools.md`、`docs/mcp_and_api_guide.md`、`AGENTS.md`、`DEPLOY.md`。明示两个动作入口不同的 dry-run 默认值。
- **硬验收** `DATA_AGENT_API_KEYS=test-key-12345 .venv/bin/pytest tests/test_mcp_mount_shared_session.py -v` 和 `DATA_AGENT_API_KEYS=test-key-12345 scripts/ci_gates.sh merge`。覆盖 REST 导入后 MCP 同会话见表、401/403/成功、关闭挂载时 404、非回环无 Key 启动拒绝及回收清理。full 档验证真实 stdio/HTTP 集成。

### P2 — 独立补齐统计与质量

P2 各项均同步 `requests.py`、`responses.py`、对应 MCP 工具说明和入参、`SKILL.md`、`references/operators.md`、`docs/operators_guide.md` 与对应测试。涉及 NLG 或图表协议时同步 `narrative_builder.py` 与测试。每项定向命令跑完再执行 `DATA_AGENT_API_KEYS=test-key-12345 scripts/ci_gates.sh merge`。

| 项 | 改动面与补充 Sync | 定向命令与硬验收 |
| --- | --- | --- |
| P2-a 时间序列 | `timeseries.py` 加可选有界 AIC 自动选阶、zero/interpolate/error 缺口策略及周频识别，记录候选、收敛提示与入选参数。MAPE 无可评估点记 null。固定阶和补零继续作为默认，`timeseries_forecast`、`analyze.js` 同步字段。 | `DATA_AGENT_API_KEYS=test-key-12345 .venv/bin/pytest tests/test_timeseries_order_gap.py tests/test_engine_upgrades.py -v`。查合成序列选阶、缺口报错和插值、默认预测路径回归。 |
| P2-b 岭回归 | `regression.py` 增标准化 Ridge/RidgeCV，返回原尺度及标准化系数、alpha、训练 R²，标记 `inference: not_provided`。OLS 的 VIF 预警给出可调用建议，继续应用现有规模上限。同步 `spss_regression_analysis`、回归 NLG 和 `analyze.js`。 | `DATA_AGENT_API_KEYS=test-key-12345 .venv/bin/pytest tests/test_spss_ridge.py tests/test_spss_precision.py -v`。查共线性数据的系数稳定性、手填和自动 alpha 可复现，岭回归叙述省略显著性，回归 OLS/Logit。 |
| P2-c 质量规则 | `assertions.py` 将 `in_set` 与 `regex` 纳入单遍聚合，参数绑定，上限分别为 200 个值和 500 字符。失败只回计数和比例。同步 `assert_data_quality`、`docs/mcp_and_api_guide.md` 及适用的 `govern.js` 表单。 | `DATA_AGENT_API_KEYS=test-key-12345 .venv/bin/pytest tests/test_quality_in_set_regex.py tests/test_output_protocol.py -v`。查命中、未命中、空值、空集合、非法正则只影响单条规则、多规则参数顺序和仍不支持的规则。 |

### 推荐首战闭环与退出条件

1. 主控先定快照策略、记基线。先定 `ratio_dimension` 请求、响应、金标和六个看板页签 id/path，再以互斥写入范围并行推进。FE 拥有看板与 README/DEPLOY 的 Key 说明，BE 拥有算子、schemas、MCP、NLG、Skill/参考、算子手册与契约测试。前置 PR 与首战对 `dashboard.js`、`mcp_server.py` 的改动按顺序合入。
2. 用开 Key 的本地测试实例和一张通用表演示导入 → SQL/相关/discover → 在同一 REST 会话内做比率变化与维度对账。另用独立 MCP 会话核对相同夹具的输出，REST 与 MCP 的同进程共享属于 P1-B。人工验证成功请求、错误 Key、multipart 和闭合误差。
3. 集成依次执行 `scripts/ci_gates.sh fast`、`DATA_AGENT_API_KEYS=test-key-12345 scripts/ci_gates.sh merge` 及有隔离 MongoDB 的 `DATA_AGENT_API_KEYS=test-key-12345 scripts/ci_gates.sh full`。首战退出条件为 fast、merge 全绿，主控完成一次开 Key 人工走查，并审阅新进/退出、零/负分母、截断、旧契约、Key 流向及 Sync 清单。[证据 4、5]

## 6. 证据来源索引

| 编号 | 报告来源（相对描述） | 对应基线与证据口径 |
| --- | --- | --- |
| 1 | Wave 1 能力摸底产物 `capability.md`（本地 hflow 调研产物，未入库） | 脏快照 `8fd35a7ca2dca0e0e54d76fcdbe7ec528eb92b09`。能力、算子和数据形态的只读源码与文档核对，原轮未运行算子。 |
| 2 | Wave 1 调用面摸底产物 `surface.md`（本地 hflow 调研产物，未入库） | 脏快照 `e7d79190178e94d61b6d5200a0d27893757b8518`。对外入口、请求形状、鉴权、看板及外部 Agent 接缝。 |
| 3 | Wave 1 仓内部署线索产物 `deploy-clues.md`（本地 hflow 调研产物，未入库） | 脏快照 `8fd35a7ca2dca0e0e54d76fcdbe7ec528eb92b09`。仓内发布与启动线索，未独立核到部署主机。 |
| 4 | `reports/hflow-13.1/deploy-runtime.md`（本目录，公开仓脱敏版） | 仓内 clean `032134537a7d1955bba05639dd6077e796089120`。2026-12-04 20:52 +08 双机只读探测，Ubuntu2 当时远端 HEAD 相同但运行树有未提交修改。 |
| 5 | `reports/hflow-13.1/wave2-design.md`（本目录） | 仓内 clean `032134537a7d1955bba05639dd6077e796089120`。基线差异、优先级、改动范围和未来验收方案。 |
