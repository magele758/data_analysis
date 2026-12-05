# 13.1 Wave 1：data-agent 非模态数据分析能力摸底

- 调研基线：`8fd35a7ca2dca0e0e54d76fcdbe7ec528eb92b09`（分支 `hf-capability-8cbff83d19ba`）
- 范围：只读 `app/`、`docs/`、`skills/data-analysis-service/`、`README.md`、`DEPLOY.md`、`tests/` 中与引擎和算子直接相关的实现与契约。未改业务代码，未运行算子。
- 读法：仓库正文没有「非模态」这个词。下文把「非模态数据分析」读成两件事：输入是表、文件或已落地的 trace/事件，而不是图像、语音、视频；分析不依赖某一种弹窗或画布，而是同一套会话算子。绑定订单、折扣、利润字段的工具单独标成「业务模态专项」，不算通用引擎的深度。

## 深度判断

已经落进当前进程内存 DuckDB 会话的结构化表，可以走到：接入 → 清洗与只读 SQL DAG → 语义指标 → EDA / OLAP / 相关 → 假设检验与回归 → 加法、Laspeyres、Sun-Shapley 归因 → 异常、趋势、集中度、KMeans、RFM → 固定设定的时间序列预测 → 模板叙述和 Vega-Lite / ECharts → 四种质量规则 → 反向写出 PostgreSQL、MySQL、SQLite、Parquet 或 CSV。

这是单机会话里的确定性计算。默认没有 Ray 集群。统计结论带 evidence，调用方负责业务含义和是否采取动作。它还不是多人共享数仓，不是流式 CDC 平台，也不是因果识别或多模态理解。

订单利润和折扣工具比通用算子更深：金额账式、层次中点利润桥、折扣驱动、订单审计和情景压力都有显式公式和 evidence v2。这些能力要求完整字段映射，换一张任意宽表不能直接套用。

## 已有能力

每条都是代码或文档里写明、并且能在对应文件里对上的行为。

### 会话与计算底座

| 结论 | 路径 |
| --- | --- |
| 一个会话一条内存 DuckDB 连接；Arrow 登记表；Scipy / Statsmodels / scikit-learn 吃聚合或抽出的行 | `docs/architecture.md`；`app/cluster/session_manager.py` |
| 默认会话空闲 1800 秒回收，单会话内存上限 4096 MB，关闭时删溢写目录 | `app/config.py`；`docs/architecture.md` |
| 自由 SQL 只允许单条 SELECT / EXPLAIN；谓词拒绝 DROP/DELETE/UPDATE/INSERT/ALTER 等关键字和多语句 | `app/engine/sql_guard.py`；`docs/operators_guide.md`（`duckdb_sql_sandbox`） |
| 语义类型只有三类：MEASURE、DIMENSION_CATEGORICAL、DIMENSION_TEMPORAL，由样本推断 | `app/engine/schema_infer.py` |
| 算子结果带 evidence（算子、方法、SQL、扫描行、耗时、caveats）。新契约工具用 evidence v2，`causal_claim=false` | `docs/architecture.md`；`skills/data-analysis-service/references/analytical_contracts.md` |

### 通用表分析算子

| 结论 | 路径 |
| --- | --- |
| EDA 一次聚合给出空值、均值、标准差、分位数、偏度、峰度。超过 10 万行时 distinct 与分位数改为近似；矩未定义时 skewness/kurtosis/std 为 null | `docs/operators_guide.md`；`app/distributed_ops/dist_eda.py` |
| OLAP 只允许 SUM/AVG/COUNT/MIN/MAX，支持 GROUP BY、ROLLUP、CUBE 和透视。类名是 DistributedOLAP，SQL 在当前连接上执行 | `app/distributed_ops/dist_olap.py`；`app/operators/olap.py` |
| 相关：Pearson / Spearman，Benjamini-Hochberg q 值；`group_col` 可提示 Simpson 悖论。Spearman 用 DuckDB RANK()，并列不取平均秩 | `app/operators/correlation.py`；`skills/data-analysis-service/SKILL.md` |
| 假设检验：独立 t（Levene + Welch）、配对 t、单因素 ANOVA + Tukey、双因素 ANOVA、卡方、Mann-Whitney。显著同时要求 p 值与效应量门槛。扫描单元格超过 500 万要求先聚合 | `app/operators/spss/hypothesis.py`；`docs/operators_guide.md` |
| 回归：OLS（R²、F、系数置信区间、VIF>10 预警、Durbin-Watson）和二元 Logit。自变量超过 40 列或单元格超过 500 万则拒绝，明细不拉进进程 | `app/operators/spss/regression.py` |
| 方差分解：组间/组内平方和闭合；Sun-Shapley 最多 4 维、24 种顺序；交互项只在恰好两维且设计平衡时返回；交叉分组超过 20 万要求先聚合 | `app/distributed_ops/variance_decomp.py`；`docs/operators_guide.md` |
| 驱动归因：SUM 用可闭合加法贡献；非 SUM 的 sun_shapley 为 null。`rate_col`+`volume_col` 只对路径第一个维度做 Laspeyres（量、率、交互） | `app/distributed_ops/dist_driver.py`；`app/distributed_ops/sun_shapley.py` |
| 异常：z-score、IQR、IsolationForest。趋势：斜率与拐点。支配度：基尼与帕累托 | `app/operators/insights/outliers.py`；`app/operators/insights/trends.py`；`app/operators/insights/dominance.py` |
| KMeans（可选轮廓系数选 k，至少 10 行）和 RFM | `app/operators/mining/clustering.py` |
| 预测：`model_type=arima` 固定 ARIMA(1,1,1)；其他取值走 ExponentialSmoothing(trend="add")。至少 10 个时点。全序列拟合，另给留出 MAPE 与朴素/季节朴素对比。日历缺口填 0 | `app/operators/mining/timeseries.py`；`docs/architecture.md` |
| 洞察编排跑 anomaly / correlation / dominance / trend，最多 5 个度量、3 个分类维、1 个时间维。`intent` 只做关键词偏置。默认按严重度排序 | `app/copilot/insight_engine.py` |
| 配置 `DATA_AGENT_LLM_BASE_URL` 后，模型只收到洞察 id、标题、严重度和证据字段，返回 id 顺序；失败退回严重度。统计量不由模型重算 | `docs/operators_guide.md`；`app/copilot/llm_ranker.py` |

### 清洗、语义层、本体、质量、激活

| 结论 | 路径 |
| --- | --- |
| 清洗：去重、均值/中位数/众数/常数填充、缩尾 | `README.md`；MCP `execute_data_cleaning` 于 `app/mcp_server.py` |
| DAG：单条只读 SQL，Kahn 拓扑，同阶段顺序物化，影子表切换。`view`/`ephemeral` 成视图；`incremental` 在有 `unique_key` 时按键合并 | `docs/operators_guide.md`；`app/transform/` |
| 语义指标编译成 DuckDB SQL。有语义模型时先在本表聚合，再沿外键到主键最多两跳；一对多扇出拒绝。RATIO 先聚合再相除。支持 dbt MetricFlow YAML 导入导出 | `docs/operators_guide.md`；`skills/data-analysis-service/SKILL.md` |
| 本体：对象、链接、接口、函数、动作。动作执行器为 WEBHOOK、SQL_MUTATION、REVERSE_ETL_SYNC、FUNCTION。MCP `ontology_execute_action` 默认 `dry_run=true` | `docs/operators_guide.md`；`app/ontology/`；`app/mcp_server.py` |
| 质量规则只实现 `not_null`、`unique`、`between`、`row_count`；其他 type 记 `unsupported_rule` 并失败 | `app/observability/assertions.py`；`docs/operators_guide.md` |
| Schema 漂移比对字段增减和类型 | `app/observability/schema_drift.py` |
| 反向同步目的地：postgres/mysql、sqlite、以及 `.parquet`/`.csv` 文件。其他 scheme 报不支持 | `app/retl/destination_sync.py` |
| 告警：飞书 post、钉钉 markdown、Slack text、企业微信 markdown；其他平台发通用 JSON。失败仍带 `simulated_payload` | `docs/operators_guide.md` |
| 叙述是本地 Jinja/模板，不调用外部 LLM：EDA、归因、SPSS、回归、业务报告、工具证据 | `app/nlg/narrative_builder.py` |
| 图表：瀑布、回归散点、预测折线+区间、漏斗柱、桑基、留存热力 | `app/schemas/charts.py` |

### 可组合指标契约与订单专项

| 结论 | 路径 |
| --- | --- |
| `compare_metric` 支持 sum、ratio（总和之比）、distinct_count、closing_balance。窗口左闭右开，自然日历日/周/月/季/年。严格模式要调用方声明完整性水位 | `skills/data-analysis-service/references/analytical_contracts.md` |
| `decompose_change`：SUM 维度贡献、比例中点分解、校验通过后的层次中点利润桥。贡献不是因果 | 同上；`app/operators/analytical_tools.py` |
| `analyze_sensitivity`：MAD/IQR/Z-score，可按组拟合，按行或实体排除后重算，不删源行 | `skills/data-analysis-service/references/analytical_contracts.md` |
| 通用业务报告指标目前只支持可加总 SUM；过滤最多 8 项精确匹配。完整量价成本映射验证通过后才做利润桥。文档写明尚未实现预算差异、本量利、因果识别全自动流程 | `docs/operators_guide.md`；`skills/data-analysis-service/references/business_reports.md` |
| 订单核查、金额对账、折扣驱动、折扣订单审计、折扣上限情景与多成本销量边界，都是只读 SQL，输出 evidence v2，并声明不是违规结论或需求弹性估计 | `docs/operators_guide.md`；`skills/data-analysis-service/references/analytical_contracts.md`；`app/operators/order_investigation.py`；`app/operators/order_reconciliation.py`；`app/operators/discount_drivers.py`；`app/operators/discount_order_audit.py`；`app/operators/discount_scenarios.py` |

### Trace / 行为表

导入后与普通表共用会话。算子包括有序漏斗、页面转移桑基、N 日队列留存、页面 PV/UV/停留、按 trace_id 的 span 瀑布和按遥测 session 的点击回放。页面分析没有跳出率字段。

路径：`app/connectors/trace_importer.py`；`app/operators/web_analytics/`；`docs/operators_guide.md`。

### 分布式实际做到哪一步

| 结论 | 路径 |
| --- | --- |
| `DATA_AGENT_RAY_ENABLED` 默认 false。打开后，行数达到 `DATA_AGENT_RAY_MIN_ROWS`（默认 100 万）的 Pearson 把数值列写成临时 Parquet，按第一列哈希分片，合并充分统计量。装了 `ray` 才交给 Ray 任务，否则本进程跑同一函数 | `app/config.py`；`app/distributed_ops/ray_exec.py`；`DEPLOY.md` |
| 方差分解用同一开关合并分片分组矩。沙箱不能写临时文件时 `backend=session` | `app/distributed_ops/variance_decomp.py`；`docs/operators_guide.md` |
| 文档记录过一次 1000 万行 EDA/相关测量（DuckDB 1.5.5），并写明那不是性能承诺 | `docs/operators_guide.md` |
| Helm 有可选 Ray chart，默认不要求启用 | `helm/templates/ray-cluster.yaml`；`DEPLOY.md` |
| 本地文件可按哈希桶并行读再拼接，最多 32 桶，不保持源顺序。这是加载并行，不是分析集群 | `app/connectors/partitioned_loader.py` |

## 数据形态

### 表（会话内）

接入成功后登记为会话表，后续算子用 `session_id` + `dataset_name`。目录、血缘、语义模型和本体对象都指向这些表，不是直接扫外部库做分析。

路径：`README.md`；`app/mcp_server.py`（`connect_and_load_db` 注册 `TableAsset`）；`app/catalog/`。

### 文件

| 形态 | 行为 | 路径 |
| --- | --- | --- |
| 无 scheme 的本地路径，以及 `sqlite` / `duckdb` / `file` | `LocalFileConnector` | `app/connectors/factory.py`；`app/connectors/local.py` |
| `.parquet`、`.csv`、`.json` / `.ndjson` / `.jsonl` | DuckDB `read_parquet` / `read_csv_auto` / `read_json_auto` 抽成 Arrow | `app/connectors/local.py` |
| `.xlsx` | 流式解析 worksheet XML；旧 `.xls`（BIFF）拒绝 | `app/connectors/excel_reader.py`；MCP `import_excel_or_csv` |
| `.duckdb` 只读连接 | `duckdb.connect(path, read_only=True)` | `app/connectors/local.py` |
| trace 文件 | OTLP JSON、span JSON/NDJSON、CSV/Parquet，规整成固定 span/event 列 | `app/connectors/trace_importer.py` |

`import_excel_or_csv` 与 `import_traces` 是独立入口；`connect_and_load_db` 走连接器工厂。

### API / 外部库

| 入口 | 能接什么 | 路径 |
| --- | --- | --- |
| HTTP `POST /api/v1/connect` 与 MCP `connect_and_load_db` | 工厂注册的 scheme：`postgresql`/`postgres`、`mysql`、`mssql`/`sqlserver`、`mongodb`/`mongodb+srv`、`sqlite`、`duckdb`、`file` | `app/connectors/factory.py`；`app/main.py` |
| `mode=materialize` | ConnectorX 物化，默认 | `app/connectors/postgres.py`；`app/connectors/duckdb_scanner.py` 文件头 |
| `mode=scanner` | PostgreSQL、MySQL 走 DuckDB ATTACH 下推。MSSQL 注释写明没有 scanner，始终 ConnectorX | `app/connectors/postgres.py`；`app/connectors/mysql.py`；`app/connectors/mssql.py` |
| MongoDB | 只读 `find`。筛选、顶层投影、limit 在源端执行。不接受 SQL 条件、聚合管道、scanner、分区读。默认行数、BSON 和单元格预算 | `docs/operators_guide.md`；`app/connectors/mongodb.py` |
| 分析 API | FastAPI `/api/v1/tools/*`、`/insights/*`、`/analytics/*`、`/reports/*`、`/ontology/*`、`/transform/*`、`/retl/*`、`/observability/*`，以及 FastMCP stdio / SSE / streamable-http | `app/main.py`；`app/mcp_server.py`；`docs/operators_guide.md` |
| 看板 | `GET /dashboard` 调用上述 API，不另算一套聚合 | `app/main.py`；`docs/frontend_design.md` |

未注册的 scheme（测试里出现的 `clickhouse://`）会在工厂抛出不支持。路径：`tests/test_ingest_slice.py`；`app/connectors/factory.py`。

`app/connectors/duckdb_scanner.py` 能生成 MotherDuck 的 ATTACH 字符串，`tests/test_hex_capabilities.py` 只检查这句字符串。`ConnectorFactory._registry` 没有 `motherduck`。因此 `motherduck://` 走 `connect_and_load_db` 时会在工厂被拒绝。文档 `docs/operators_guide.md` 写了 MotherDuck 支持；主接入路径并没有注册该 scheme。不能把它算成已经接通的数据源。

## 明显缺口

这些缺口来自实现限制、文档自己写的「尚未」、或架构图与代码不一致。没有把「仓库没提到的算法」当成已经计划的缺口。

| 缺口 | 依据 |
| --- | --- |
| 会话表只在当前进程。多 worker、重启或多进程之后表不在。没有行级权限，本体目录是进程内全局 | `README.md`；`docs/architecture.md` |
| 名字像分布式的 OLAP/EDA/Driver 仍是这一条 DuckDB 连接上的 SQL。Ray 只覆盖大表 Pearson 充分统计量和方差分组矩，且默认关闭 | `app/distributed_ops/dist_olap.py`；`app/distributed_ops/ray_exec.py`；`DEPLOY.md` |
| 架构图写了 CDC Streaming Consumer 与内存环缓冲。`app/` 里没有 CDC 消费者。环缓冲在可选示例 `examples/telemetry-collector-demo/ring_buffer.py`。README 写明本服务不适合当埋点采集器 | `docs/architecture.md`；`README.md`；`app/connectors/trace_importer.py` |
| 没有 ClickHouse、Snowflake 连接器。Snowflake 只出现在反向同步被拒绝的测试连接串里 | `app/connectors/factory.py`；`app/retl/destination_sync.py`；`tests/test_sql_guard.py` |
| 预测不是自动选阶。ARIMA 阶固定 (1,1,1)；非 arima 只有加法趋势指数平滑。没有 Prophet，也没有在代码里做外生变量 | `app/operators/mining/timeseries.py` |
| 回归叙述提到 VIF 过高时可考虑岭回归，但 `run_spss_regression` 只实现 OLS 与 Logit，没有岭回归分支 | `app/nlg/narrative_builder.py`；`app/operators/spss/regression.py` |
| 通用报告只做 SUM。契约写明不支持财务日历、自动同比对齐、滚动窗口、缺失快照结转。周同比不计算。预算差异、本量利、因果识别没有全自动流程 | `skills/data-analysis-service/references/analytical_contracts.md`；`docs/operators_guide.md`；`skills/data-analysis-service/references/business_reports.md` |
| 质量断言没有正则、集合隶属、外键、分布漂移以外的自定义期望。漂移检测要调用方传入 baseline schema | `app/observability/assertions.py`；`app/observability/schema_drift.py` |
| 假设检验和回归把用到的列拉进 pandas/numpy。大表必须先聚合，服务不会在 DuckDB 里完成这些推断 | `app/operators/spss/hypothesis.py`；`app/operators/spss/regression.py` |
| NLG 不理解业务，只把已经算好的数字填进中文模板。洞察排序的模型不能改统计量 | `app/nlg/narrative_builder.py`；`app/copilot/insight_engine.py` |
| 页面分析没有跳出率，也没有图表 spec | `docs/operators_guide.md` |
| 没有图像、音频、自由文本嵌入或非结构化文档解析算子。JSON 嵌套在导入时保留为文本或交给 DuckDB `json_each` 建模，不是文档理解 | `app/connectors/local.py`；`docs/operators_guide.md` 的 DAG 示例 |
| 折扣情景里的销量下降是调用方假设，工具不估计价格弹性 | `docs/operators_guide.md`；`skills/data-analysis-service/references/analytical_contracts.md` |
| 旧算子的 evidence 没有全部迁到 v2。文档要求调用方不要把旧 SUM 报告当成严格新契约 | `skills/data-analysis-service/references/analytical_contracts.md` |

## 现在能做多深（收束）

1. 任意已入库的数值/类别/时间表：可以做画像、切片、检验、闭合的加法归因、有限的预测和模板叙述。深度停在「单机会话 + 调用方先聚合」。
2. 已导入的 trace 表：可以做漏斗、流向、留存和 span 回放，不做采集。
3. 字段映射完整的订单利润表：账式核查和折扣情景明显深于通用算子，仍然是观察贡献和假设情景，不是因果或审批结论。
4. 集群、CDC、云数仓、多模态、自动模型选择、预算和财务日历：当前代码与文档都没有把它们做成可用能力。
