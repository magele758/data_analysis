# 数据分析与业务本体算子指南 (25 Registered Operators)

本服务为 Agent 提供了 25 个高度抽象、高信噪比的 IQuery 语义算子，覆盖 Palantir Ontology 业务本体与现代数据栈全生命周期。

---

## 一、 Palantir 风格 Agentic Ontology 业务本体层

### 1. 本体元数据模式查询算子 (`ontology_list_schema`)
* **作用**：获取系统内已注册的所有多态接口（Interface Types）、业务对象模型（Object Types）、关系链路（Link Types）、可执行动作（Action Types）以及对象挂载函数（Function Types）。

### 2. 实体对象与多态接口检索算子 (`ontology_query_objects` / `ontology_query_interfaces`)
* **作用**：从底层 DuckDB 数据表中检索具体业务实体（如 `Customer`、`Order`）或跨多个实现实体多态检索接口（如 `SchedulableAsset`），支持属性投影（含 `property_mappings` 属性映射与 `formula` 虚拟派生属性）、写回层自动合并覆盖（`include_writeback=True`）、角色权限校验（`allowed_roles`）与敏感字段脱敏（`sensitive=True` 时无权限角色返回 `***REDACTED***`）。

### 3. 实体关系多跳、对称与传递闭包遍历算子 (`ontology_traverse_links`)
* **作用**：沿着实体拓扑关系链执行图遍历（如从客户 `C01` 出发，通过 `customer_orders` 遍历出所有关联订单）。支持对称关系（`is_symmetric=True` 双向匹配）、传递关系闭包（`is_transitive=True` 且 `include_transitive=True` 时自动展开多跳传递闭包并附带 `_hop_distance`）与写回层覆盖读取。返回 `path`、`hops`、`hop_counts`、`hop_details`。某一跳碰到 `limit` 时 `truncated` 为真。对象查询的 `matched_count` 是过滤后的全量，`total_instances` 仍是本页行数。REST `POST /api/v1/ontology/instances/traverse` 把 `link_path`、`max_hops`、`include_transitive`、`include_writeback` 传给引擎。`GET /api/v1/ontology/entity_graph` 与 MCP `ontology_entity_graph` 返回 `nodes`、`edges`、`broken_edges`、`interfaces`。$N:M$ 经关联表连接，关联表字段会写入目录库。

### 4. 业务动作闭环执行、前置校验、对象函数与形式化承诺校验算子 (`ontology_execute_action` / `ontology_evaluate_function` / `ontology_validate_commitment`)
* **作用**：执行业务实体或多态接口上的原子动作（支持 `WEBHOOK`、`SQL_MUTATION`、`REVERSE_ETL_SYNC`、`FUNCTION` 四类执行器）。支持参数范围/枚举/正则校验、RBAC 角色鉴权（`allowed_roles`）与闭世界状态机前置条件（`ActionPrecondition` 的 `sql_predicate` 在执行前针对目标实例校验，不满足则拦截并记入审计 `status="FAILED", reason="PRECONDITION_FAILED"`）。审计结果带 `precondition_results`、执行前、执行后和 `statement_hash`。Webhook 推送返回 `FAILED` 时审计也是 `FAILED`，即使结果里仍有 `simulated_payload`。`REVERSE_ETL_SYNC` 在 `handler_config` 提供 `dest_conn_str`、`dest_table_name`、`source_table` 时调用 `DestinationSync`；缺配置时返回失败，不假装同步成功。MCP `ontology_execute_action` 默认 `dry_run=true`。REST `POST /api/v1/ontology/actions/execute` 默认 `dry_run=false`。`ontology_evaluate_function` 执行挂载在对象或接口上的确定性计算函数（Functions on Objects）；`ontology_validate_commitment` 对照主键唯一/非空、SHACL 属性约束、互斥类公理（`disjoint_with`）与关系基数执行闭世界一致性审计。

---

## 二、 数据接入与沙箱层

### 5. 数据库连接与加载算子 (`connect_and_load_db`)
* **作用**：连接外部 PostgreSQL / MySQL / SQL Server / SQLite / Parquet 文件，按需抽取并加载至当前 Session 内存空间，并自动登记至 Data Catalog。

#### MongoDB

HTTP 使用 `POST /api/v1/connect`，MCP 使用 `connect_and_load_db`。下面的参数从 `shop.orders` 导入最多 1000 条已支付订单。用返回的 `session_id` 和 `paid_orders` 继续执行分析。

```json
{
  "conn_str": "mongodb://localhost:27017/shop",
  "query_or_table": "orders",
  "dataset_name": "paid_orders",
  "mongo_filter": {"status": "paid", "amount": {"$gte": {"$numberDecimal": "10.00"}}},
  "select_cols": ["_id", "paid_at", "amount"],
  "limit": 1000
}
```

- 连接串支持 `mongodb://` 和 `mongodb+srv://`，路径须指定数据库。请使用源库的 `read` 角色。支持密码认证、`authSource`、副本集、TLS 与读取偏好。集合导入只发起 `find` 读取。
- 筛选、顶层字段投影和行数限制均在 MongoDB 执行。筛选支持点路径、比较、`$in/$nin`、`$exists`、`$elemMatch` 和逻辑组合。日期、ObjectId 和金额筛选可用 `$date`、`$oid` 和 `$numberDecimal`。指定投影时，只有显式选取的字段进入结果。SQL 条件、聚合管道、scanner 和分区读取会报错。
- ObjectId 转字符串，日期转 UTC 毫秒时间戳，Decimal128 保留为十进制数。嵌套对象和数组保留为 Extended JSON 文本。按全部返回文档合并字段，缺失值补 NULL。同列出现冲突类型或金额超出 DuckDB 的 38 位精度时，错误指出字段。零匹配及 `limit=0` 返回空表，列取自投影，省略投影时使用 `_id`。
- 默认每次最多 100,000 行、32 MiB 投影后 BSON 和 2,000,000 个单元格（行数乘输出列数）。分别通过 `DATA_AGENT_MONGO_MAX_ROWS`、`DATA_AGENT_MONGO_MAX_BSON_MB` 和 `DATA_AGENT_MONGO_MAX_CELLS` 配置。超过预算时整次失败，已有同名表保留。大集合可按索引字段或时间窗分次导入。

每次推送到 `main` 后，Functional CI 的全量套件会启动 MongoDB 8.0.12，运行 `test_readonly_mongo_http_and_stdio`。本地复验时，将 `MONGOD_TEST_BINARY` 设为本机 `mongod` 可执行文件的绝对路径，然后运行 `.venv/bin/pytest tests/test_mongodb_live.py -v`。测试会在临时目录启动启用认证的 MongoDB，创建只读账号，分别通过 HTTP 和 MCP stdio 核对按日汇总，并在结束时关闭实例、移除数据。

### 6. DuckDB 安全 SQL 沙箱 (`duckdb_sql_sandbox`)
* **作用**：允许 Agent 直接下发原生 DuckDB SQL 表达复杂分析意图。只允许单条 SELECT/EXPLAIN，拒绝 `read_csv`、`read_parquet`、`postgres_scan` 等外部表函数，并在该条语句执行期间关闭 `enable_external_access`。指标编译出的 SQL 标记 `governed=true`；自由 SQL 标记 `ungoverned_sql=true`。

---

## 三、 资产目录与统一指标语义层

### 7. 统一指标语义查询算子 (`query_semantic_metric`)
* **作用**：根据 Semantic Metric Store 中标准化的指标公式与维度定义，自动编译为标准 DuckDB 执行 SQL 并返回结果。注册了语义模型时，指标先在自己的表上聚合，再沿外键指向主键做最多两跳多对一连接；一对多扇出会被拒绝。`CUMULATIVE` 指标沿模型的时间脊做累计。`RATIO` 先聚合分子指标、再聚合分母指标，然后相除，不会先对行比率取平均。查询响应带 `metric_versions`（公式、表、聚合方式的短哈希）和编译后的 SQL。配套工具：`register_semantic_metric`、`list_semantic_metrics`、`register_semantic_model`、`list_session_datasets`。未登记维度白名单时，编译仍接受调用方传入的维度。

---

## 四、 ETL / ELT 数据清洗与建模层

### 8. 自动化数据清洗算子 (`execute_data_cleaning`)
* **作用**：对指定数据表执行自动去重、空值填充（均值/中位数/众数/常数）、极值缩尾截断（Winsorization）。

### 9. dbt 风格 SQL DAG 建模调度算子（`register_dag_model`、`run_dag_pipeline`）

通过 `connect_and_load_db` 返回的 `session_id` 调用 `register_dag_model`。传入模型名和单条只读 SQL，`materialization` 默认是 `table`。省略 `depends_on` 或传空数组时由引擎推断依赖。MCP 与 REST `POST /api/v1/transform/dag/models?session_id=…` 复用同一个会话级 DAG 注册表。注册成功返回 `status: "success"` 和 `model`，非法模型名或 SQL 返回 `status: "error"` 和 `message`。

例如，源表 `raw_rankings` 的 `payload` 列包含 `items` 数组，可以将下列 SQL 注册为 `ranked_items`。随后用同一个 `session_id` 调用 `run_dag_pipeline`，再用 `duckdb_sql_sandbox` 查询 `ranked_items`。

```sql
SELECT raw.region,
       CAST(item.value->>'rank' AS INTEGER) AS rank,
       item.value->>'product' AS product
FROM raw_rankings AS raw,
     json_each(raw.payload, '$.items') AS item
```

* **作用**：基于 Kahn 拓扑排序算法，按模型依赖顺序依次物化 DAG 管道中的所有模型，支持影子表原子替换与回滚。`view` 与 `ephemeral` 建成视图；`incremental` 在提供 `unique_key` 且目标表已存在时按键合并，否则整表刷新。同一阶段的模型在同一条 DuckDB 连接上顺序执行，不是并发。`unique_key` 写入 `dag_models_meta`，重启后仍在。`depends_on` 留空时，用 SQL 血缘解析补上来源表；调用方显式传入的依赖不会被覆盖。宽表是 `POST /api/v1/transform/wide` 与 MCP `create_wide_table`，返回 `columns`。成功的清洗表、DAG 模型和宽表会写入会话清单（`sync_materialized_table` / `list_tables_inventory`）。

### 9a. 多表工作区与整本工作簿导入
* **列出数据源**：`POST /api/v1/sources/tables`，入参 `SourceTablesRequest.conn_str`。Excel 返回工作表名，数据库返回用户表，单个 CSV/Parquet/JSON 返回文件名。MCP：`list_source_tables`。
* **整本导入**：`POST /api/v1/import/file` 在 `sheet_name="*"` 且文件为 `.xlsx` 时，把每个非空 Sheet 注册进同一个 `session_id`。表名是 `slugify_sheet_name(dataset_name, sheet)`，并写入该会话的 MetaRegistry。返回 `status`、`session_id`、`imported_tables`、`row_count`（总行数）。省略 `sheet_name` 或指定单个 Sheet 时，仍返回原来的 `dataset_name`、`column_count`、`columns`、`memory_bytes`、`summary`。MCP：`import_excel_or_csv`。
* **会话清单**：`GET /api/v1/session/{session_id}/tables` 返回 Arrow 内存表、物化宽表/清洗表/DAG 表或视图，以及零拷贝 Parquet 视图。会话不存在返回 404。MCP `list_session_datasets` 使用同一份清单；`name` 等同 `dataset_name`，`source` 等同已脱敏的 `source_info`。

### 9b. 表粒度画像 (`profile_table_grain`)
* **作用**：扫描全表，给出候选主键、组合键、表角色（事实、维度、周期快照、事件流、汇总）、域名列和时间列。周期快照的 `additivity_hints` 要求不要把快照度量跨周期直接 SUM。
* **入口**：`POST /api/v1/tools/table-grain`（`TableGrainRequest`）。MCP 工具名 `profile_table_grain`。响应模型 `TableGrainResponse`。

### 9c. 跨表关系、Fan-out 防护与宽表
* **关系发现**：`POST /api/v1/tools/discover-relations`。按列名和取值重合给连接键打分，返回基数（1:1 / N:1 / 1:N / M:N）、覆盖率、孤儿率和 `fanout_risk`（`safe` 或 `high_inflation_risk`）。没有共享键时 `status=no_direct_key`，建议 `keyword_alignment`。MCP：`discover_table_relations`。
* **连接安全**：`POST /api/v1/tools/join-safety`。比较连接前后的行数，以及可选 `metric_col` 的 SUM 是否被放大。`verdict` 为 `safe` 或 `fanout_detected`。MCP：`check_join_safety`。
* **宽表**：`POST /api/v1/transform/wide` 透传 `allow_fanout` 与 `metric_col`。默认拒绝 1:N 行膨胀；`allow_fanout=true` 才强制物化。成功后以 `derived_from` / `kind=wide_table` 同步进会话清单。建宽表前先做关系发现和安全检查。

### 9d. 双表对账 (`reconcile_tables`)
* **作用**：按 `exact`、`lower_trim` 或 `domain` 归一化键对账。右侧重复键（例如同一注册域多行，域名碰撞）先按键折叠，因此 `materialize_matched_as` 保持左表粒度，`fanout_ratio` 为 1。可同时比较金额容差。
* **入口**：`POST /api/v1/tools/reconcile-tables`。MCP：`reconcile_tables`。响应模型 `TableReconcileResponse`。

### 9e. 抗膨胀跨表 OLAP (`cross_table_join_olap`)
* **key_join**：右表按键去重后再聚合，指标留在左表粒度，`fanout_ratio` 保持 1。维度可用 `left.` / `right.` 前缀。
* **keyword_alignment**：两表没有公共键时，按主题关键词比较需求与供给，行内给出 `opportunity_gap_index`。
* **入口**：`POST /api/v1/tools/cross-table-olap`（`CrossTableOlapRequest`）。MCP：`cross_table_join_olap`。响应模型 `CrossTableOlapResponse`。
* **跨表洞察**：`POST /api/v1/insights/discover` 透传 `dimension_joins`。MCP `discover_insights` 增加同名可选参数。连接要么使用宽表的 `dim_table`+`on`，要么使用会先去重的 `right_table`+`left_key`+`right_key`。1:N 膨胀直接拒绝。

### 9f. 共享目录零拷贝挂载
* **列出**：`GET /api/v1/catalog/shared` 读取服务端配置的 Parquet 目录，返回行数、列和 `available`，不返回文件绝对路径。MCP：`list_shared_catalog`。
* **挂载**：`POST /api/v1/catalog/shared/mount`，入参 `session_id` 与 `dataset_names`（空或 `["*"]` 挂载全部可用表）。结果是 DuckDB 视图，`storage_kind=parquet_view`，`memory_bytes=0`。MCP：`mount_shared_catalog`。

#### 启动 Streamable HTTP MCP

```sh
DATA_AGENT_MCP_TRANSPORT=streamable-http .venv/bin/python -m app.mcp_server
```

将客户端的 Streamable HTTP URL 设为 `http://127.0.0.1:8001/mcp`。使用 `DATA_AGENT_MCP_HOST`、`DATA_AGENT_MCP_SSE_PORT`、`DATA_AGENT_MCP_PATH` 可修改该地址。`http` 是 `streamable-http` 的别名，`sse` 使用同一 host 和端口。省略 transport 时使用 stdio。独立 MCP 监听默认绑定回环地址，REST API Key 配置由 REST 服务处理。

---

## 五、 核心数理统计、归因与自动洞察

### 10. EDA 探索性数据画像算子 (`eda_profile`)
* **作用**：一次聚合扫描输出空值、均值、标准差、分位数、偏度和峰度。语义类型仍来自前 5000 行样本，结果里写着 `type_inference_sample_rows`。表不超过 10 万行时 distinct 是精确计数，分位数是 `quantile_cont`；超过之后 distinct 用 `approx_count_distinct`，分位数用 `approx_quantile`，列上分别标明 `distinct_count_method` 和 `quantile_method`。`quantile_method` 为 `quantile_cont` 时，p50 也来自 `quantile_cont`。度量列的 `skewness`、`kurtosis`、`std` 在矩未定义时为 null，不再写成 0。

### 11. 多维异动下钻与归因算子 (`driver_attribution_analysis`)
* **作用**：针对指标波动，沿维度层级路径逐层下钻。第一层分支会生成 Vega-Lite v5 瀑布（`$schema`，`y`/`y2` 为累计起止）。`SUM` 使用加法贡献，每一层子项差值之和等于总差值，并在结果里记录 `closes`。`AVG`/`COUNT`/`MIN`/`MAX` 只做水平对比，不声称闭合，`sun_shapley` 为 null。同时传入 `rate_col` 与 `volume_col` 时，只按路径里的第一个维度做 Laspeyres 恒等式，拆成量效应、率效应和交互项（`structure_effect` 与交互项是同一个交叉项）；后面的维度不进入这一拆分。加法层级的 `orderings_used` 是 1，按调用方给出的维度顺序。`sun_shapley` 另外给出两种因子顺序的平均：量效应 `((p0+p1)/2)·Δq`，率效应 `((q0+q1)/2)·Δp`，两者相加等于差值，那里的 `orderings_used` 是 2。`SUM` 的 `sun_shapley` 对维度排列取平均；加法成员的差值不随顺序变化，所以平均值等于单独聚合，`order_invariant` 为真。最多枚举 4 个维度、24 种顺序。

### 12. SPSS 级数理假设检验算子 (`spss_hypothesis_test`)
* **支持类型**：独立样本 t 检验（含 Levene 方差齐性与 Welch 校正）、配对样本 t 检验（`paired_t_test`，两个数值列）、单因素 ANOVA（含事后 Tukey HSD 与 eta^2）、双因素 ANOVA（`two_way_anova`，需要 `factor_b`，含交互项）、卡方独立性检验（含 Cramér's V）、Mann-Whitney U 检验。`one_way_anova` 与 `two_way_anova` 的 `statistics.variance_decomposition` 带同一套组间/组内分解；显著性判定仍是原来的 F 与效应量门槛。`mann_whitney` 在组数不是 2 时返回错误，不再取前两组。扫描单元格超过 5,000,000 时错误文案为「请先聚合再检验」。`significant` 同时要求 p 值过线，以及效应量过线：|Cohen's d| ≥ 0.2、η² ≥ 0.01、Cramér's V ≥ 0.1、|rank-biserial r| ≥ 0.1。

### 方差分解算子 (`variance_decomposition`)
* **作用**：对一个数值指标按类别维度做总方差分解。组间与组内平方和闭合。`sun_shapley` 是维度排列上的顺序增量平均，最多 4 维、24 种顺序。恰好两个维度且设计平衡时才返回交互项；不平衡时 `ss_interaction` 为 null。多于两个维度时 `interaction` 为 null。交叉分组超过 200000 时要求先聚合。
* **入口**：MCP `variance_decomposition` 把算子字典原样放在 `variance_decomposition` 下，含 `evidence`。REST `POST /api/v1/tools/variance_decomposition` 把同一字典放进 `AnalysisResponse.statistics`。入参是 `session_id`、`dataset_name`、`metric`、`dimensions`、`filters`。

### 13. 多元回归与计量经济学诊断算子 (`spss_regression_analysis`)
* 支持 OLS 多元线性回归、二元 Logistic 回归和岭回归。OLS 保留 $R^2$、F 检验、系数表、VIF 多重共线性诊断和 Durbin-Watson 残差自相关检验，VIF 基于含截距列的设计矩阵计算（居中 VIF，变量加常数偏移不改变结果）。任一 VIF > 10 时，`suggested_next` 给出使用相同变量拟合 Ridge 的建议，并同时标注 MCP 工具 `spss_regression_analysis` 与 REST 端点 `/api/v1/tools/spss_regression`。完全共线时 `vif` 为 `null`，同时 `multicollinearity_warning=true`、`vif_infinite=true`；回归报告是严格 JSON，非有限数一律为 `null`。自变量超过 40 列或扫描单元格超过 500 万时返回「请先聚合再回归」，行数由 `SELECT COUNT(*)` 先查，超限时不会把数据读入内存。`alpha` 若传入，对所有 `model_type` 都必须是有限且大于零的数：MCP 返回错误，REST 返回 422（`1e999`、`NaN`、`Infinity` 同样是 422）。
* `model_type="ridge"` 使用至少一列自变量和两行完整样本。传入有限且大于零的 `alpha` 时，`alpha_selection="fixed"`。`alpha` 按完整精度返回（`1e-7` 不会被舍入为 0）。常数目标直接返回精确解（截距等于目标、斜率为零、`r_squared=1`）；`1e308` 级常数列或大偏移特征不会产生 NaN，数值上无法表示时返回明确错误。留空时，RidgeCV 在 0.001 至 1000 之间的 25 个对数间隔值中选择，`alpha_selection="ridge_cv"`。`alpha_selection` 取值为 `'fixed' | 'ridge_cv' | 'not_applicable'`：因变量为常数且未指定 `alpha` 时，`alpha` 为 `null`、`alpha_selection` 为 `'not_applicable'`，不运行交叉验证。
* Ridge 将自变量标准化，保留因变量原单位。用 `const` 截距和 `unstandardized_B` 可在原始特征上重建预测，`standardized_beta` 给出标准化自变量的系数，常数列两种系数均为零。报告中的 `r_squared` 是训练 R²。L2 收缩使系数存在偏置，系数不可作显著性推断。报告标记 `inference="not_provided"`，不返回系数 p 值或置信区间。
* REST `POST /api/v1/tools/spss_regression` 的 `statistics` 与 MCP `spss_regression_analysis` 的 `model_report` 使用同一报告结构。分析页选择「岭回归 Ridge」后可填写 L2 正则化强度。

### 14. 自动化洞察挖掘算子 (`detect_automated_insights`)
* **异常点 (Outliers)**：3-Sigma、IQR、MAD、孤立森林。REST：`POST /api/v1/insights/outliers`。`method=mad` 用修正 z 分数 `0.6745*|x-median|/MAD`，对重尾数据更稳；**所有方法**（`z_score`/`iqr`/`mad`/`isolation_forest`）在列内全为非有限值（NaN/Inf）或无非空行时均返回 `evaluable=false`、`outlier_count=0`（过滤非有限值时 `evidence.caveats` 记录 `non_finite_dropped`）；另外 `mad` 在 MAD=0（常数列或≥50% 取值相同）时同样返回 `evaluable=false`、`outlier_count=0` 并在 `evidence.caveats` 写明“MAD=0 / not evaluable / 不可评估”，不会当作“无异常”。缩放按方法区分：`z_score`/`iqr` 在 |x|∈[1e-100,1e100] 直接计算，超出该范围按精确 2 的幂缩放（无尾数舍入）；`mad` 用未缩放中位数，|median|≤1e150 时直接作差（对次正规数 `5e-324` 同样精确），|median|>1e150 时用四分之一差值防溢出，极小非零统计量保留完整浮点精度、不被抹成 0；`isolation_forest` 在超出 [1e-30,1e30] 时按精确 2 的幂缩放以适配 float32 边界。全部输出严格 JSON（无 NaN/Inf）。
* **趋势与拐点 (Trends)**：线性回归斜率显著性检验 + 滑动窗口斜率突变拐点识别。REST：`POST /api/v1/insights/trends`。
* **支配度 (Dominance)**：基尼系数（Gini）与帕累托 80/20 集中度。REST：`POST /api/v1/insights/dominance`。
* MCP 仍是一个 `detect_automated_insights`。三条 REST 用 `AnalysisResponse`：完整结果在 `statistics`，样本行在 `data_preview`（异常点、序列预览、头部贡献者）。

### 15. 内存多维 OLAP 聚合算子 (`memory_olap_aggregation`)
* **作用**：多维切片切块（Slice & Dice）、Rollup 与 Cube 聚合。

### 时序预测算子 (`timeseries_forecast`)
* **入口**：MCP `timeseries_forecast`；REST `POST /api/v1/tools/timeseries`。默认 `order=fixed`、`gap_policy=zero`，旧调用不传这两个字段时行为与以前一致。`evidence.method` 在固定阶 ARIMA 下仍是 `arima`。
* **阶数**：`fixed` 拟合 ARIMA(1,1,1)，`selected_order` 为 `[1,1,1]`。`auto` 在 `p∈{0,1,2}`、`d∈{0,1}`、`q∈{0,1,2}` 且排除 `(0,0,0)` 的 17 个候选上按 AIC 选阶，优先已收敛且 AIC 有限的模型。搜索受 5 秒预算约束；超时后停止探索剩余候选并选用已评估的最优有效阶，若尚无有效候选则回退 `(1,1,1)`。每个候选拟合完成之后（包括最后一个）立即检查 `time.monotonic() >= deadline`：即便该候选在截止前开始、截止后才结束，也记 `order_selection.budget_exhausted=true` 并写入 `evidence.caveats`。caveat 按剩余候选数如实表述：剩余候选数大于 0 时写明「停止探索剩余 N 个候选」；若 17 个候选均已评估、仅最后一个候选的拟合跨越了 5 秒预算，则写明全部候选均已评估、只有最终候选耗时超出预算，不声称提前停止或跳过候选。单次拟合限 `maxiter=50`。已超时且尚无有效候选时，若 `(1,1,1)` 已经评估过就复用该结果，避免无界二次拟合；若必须回退，只做一次有界拟合，并在 `candidates`（`fallback: true`，以及 `budget_exhausted: true`）和 caveats 中同时注明预算耗尽与固定阶回退。`selected_order` 始终出现在 `candidates` 中；连回退也失败则抛 ValueError。收敛状态取自每次拟合结果自身的 `mle_retvals`，不依赖全局 `warnings`，多线程并发不会串扰；未收敛与拟合失败写入候选的 `converged` 和 caveats，不静默丢弃。返回 `selected_order` 与 `order_selection`（`mode`、`selected_order`、`selected_aic`、`candidates`）。非 ARIMA（指数平滑）的 `selected_order` 为 null。
* **日历**：按相邻时间中位数识别日（0.8–1.5 天，季节周期 7）、周（6–8 天，季节周期 52）和月（27–32 天，季节周期 12）。周频用首个观测日的星期做 `7D` 网格，避免周一/周日锚点错位。任一观测不在网格上（如周三的点挪到周四）时不丢点、不改写，`calendar.status=irregular`，附 `off_grid_points` 与 `off_grid_examples`，序列按原始观测建模；对齐网格时 `missing_periods` 恒 ≥ 0。任一时间键为 NULL 或无法解析（`unparseable_time_rows > 0`）时，不得在校验网格前丢弃这些行再报 `calendar.status=ok`：保留全部原始观测（包括时间为空、值为 999 的那一行），`calendar.status=irregular`，并带 `unparseable_time_rows`，caveats 说明因此没有构建规则日历脊。数值型时间列含 NULL 同样按 `irregular` 处理；纯数值且无 NULL 才是 `not_a_date`。`unparseable_time_rows` 按原始行数计（SQL 同时取 `COUNT(*) AS "__ts_row_count"`），多条 NULL 或相同非法字符串不会被 `GROUP BY` 合并；此时改按未分组的原始非空观测建模（`ORDER BY 1 ASC NULLS LAST`，按位置排序，不受源列名与别名冲突影响），`rows_used` 等于全部原始观测数，`historical_preview` 与图表历史点同样返回全部未分组原始观测，不在 200 行处截断。混合 ISO 日期与时间戳（如 `2024-01-01` 与 `2024-01-10T00:00:00`）按逐元素 `format='mixed'` 解析，不会被误判为不可解析。无无效时间键时仍按时间键 `GROUP BY` 汇总。
* **缺口**：`zero` 对缺失桶补 0。`interpolate` 线性插值，不把缺失写成 0，并在 caveats 说明。`error` 在缺失期数大于 0 时抛 ValueError，REST 返回 400，不返回 500。`calendar.status=ok` 时报告带 `gap_policy`。
* **留出评估（无泄漏）**：先在带缺口的原始序列上切分训练/留出，再填补训练段：`interpolate` 只在训练段内部插值，留出期 MAPE 仅在真实观测点上计算（无观测点则为 null）；`zero` 训练段缺口补 0。`order=auto` 时留出评估只在训练段上重新选阶，结果写入 `holdout.holdout_selected_order`，不复用全序列选出的阶数。留出拟合实例的 `mle_retvals['converged']` 写入 `holdout.converged`，训练段自动选阶的 `selection_notes` 一并返回。无论 `order=fixed`、`order=auto` 还是非 ARIMA，只要留出拟合未收敛，或训练段选阶产生未收敛/超时告警，该告警同时追加到 `holdout.caveat` 和顶层 `evidence.caveats`。留出训练段选阶已产生告警后，固定阶 `(1,1,1)` 回退也拟合失败时，`holdout.status=failed`，但仍返回 `selection_notes`、`converged=false`、`holdout_budget_exhausted`，并把这些告警写入 `holdout.caveat` 和顶层 `evidence.caveats`，不丢弃。
* **MAPE**：留出期实际值没有非零元素时 MAPE 为 null，不再返回 0。此时 `beats_naive` 与 `beats_seasonal_naive` 为 null，caveat 说明 MAPE 不可定义。

### 实测：1000 万行上的 EDA 与相关

2026-10-09，在 Darwin 24.6.0 arm64、Python 3.13.2、DuckDB 1.5.5 上测了一次。会话 `bench_slice` 用 `range(10000000)` 建表 `bench10m`，列是 `id`、`x = i % 1000`、`y = i % 50`、`z = sin(i)`。EDA 和相关各起一个新进程。macOS 的 `ru_maxrss` 单位是字节，峰值包含这张表。建表约 0.21 秒，不在下表的算子耗时里。这是这一次测量，不是性能承诺。

| 算子 | 行数 | 耗时 | 进程峰值 RSS |
| --- | ---: | ---: | ---: |
| `DistributedEDA.profile_table` | 10,000,000 | 0.354 秒（evidence `duration_ms` 354.16） | 592,691,200 字节（565.2 MiB） |
| `run_correlation_analysis`（`x`,`y`,`z`，Pearson） | 10,000,000 | 0.011 秒（evidence `duration_ms` 10.73） | 569,966,592 字节（543.6 MiB） |

`x`、`y`、`z` 的 `quantile_method` 是 `approx_quantile`，四列 `distinct_count_method` 都是 `approx_count_distinct`，`rows_scanned` 为 10000000。相关的 `sample_size` 也是 10000000，`high_correlation_pairs` 为 0。同一张表在 2026-10-08 用精确 `quantile_cont` 时，EDA 是 1.930 秒、峰值 3,229,220,864 字节（3079.6 MiB）。

`DATA_AGENT_RAY_ENABLED=true` 时，行数达到 `DATA_AGENT_RAY_MIN_ROWS`（默认 100 万）的 Pearson 相关会把数值列写成临时 Parquet，按第一列的哈希把行切成多片，合并充分统计量。方差分解用同一开关合并分片分组矩，`backend` 写在 caveat 里。装了 `ray` 就用 Ray 任务，没装就在本进程跑同一份分片函数，结果与单次扫描一致。默认关闭。远程 `DATA_AGENT_RAY_ADDRESS` 要求 worker 能读到这台机器的临时文件。沙箱关掉外部访问后，这条连接不能再写出文件，分片就留在会话连接上，`backend=session`。

`discover_insights` 在配置了 `DATA_AGENT_LLM_BASE_URL` 时，把洞察的 id、标题、严重度和证据字段发给兼容 OpenAI 的接口，只接受一组 id 作为新顺序。接口缺失或失败时按 `severity` 排，并在 `ranking_caveat` 里说明。统计量不由模型重算。外发的只有 id/type/title/severity 和精简 evidence（operator/method/rows_scanned/rows_used/caveats 前 3 条），不含 `evidence_v2`、`next_actions` 或明细样本行。

`discover_insights` 新增 `outlier_method`（`z_score` 默认、`iqr`、`mad`，非法值 REST 返回 4xx），MAD 不可评估时记入 `caveats`。每条洞察保留 `evidence` 并新增 `evidence_v2`（`schema_version=2.0`，`causal_claim=false`）。顶层新增 `next_actions`：`compare_metric`、`decompose_change`（`mode=dimension`，存在多度量或率语义时另给 `mode=ratio_dimension`）、`analyze_sensitivity`（`method=mad`）的请求模板。模板固定 `time.completeness='strict'`、`time.complete_until=null`；窗口起止日期与 `time.complete_until` 水位列在 `caller_must_fill`，引擎不会代填，调用方补齐后才能通过 `MetricCompareRequest` / `DecompositionRequest` / `SensitivityRequest` 校验。

`discover_report`（`/api/v1/reports/discover`、`discover_business_report`）新增 `metric_candidates`、`time_candidates`、`endorsement`、`context_hints`；疑似 ID 列（列名 `id`/`*_id`/`id_*`/`*_no`/`*_code`/编号/序号/主键，或整型且非空≥10 行、不同值占比≥0.95）不会成为首选指标，连续浮点指标不受基数规则影响。列名别名只加分，不能覆盖 `excluded_as_id`。时间列按 `COUNT(TRY_CAST(col AS DATE))` 的可解析行数排序，`suggestions.time_column` 只选 `parseable_dates` > 0 的最高分候选（原生 DATE/TIMESTAMP 高于可解析文本；不可解析的文本列 `date` 不会盖过有效 DATE 列）。数值列和时间列先筛选再统计，不因总列数超过 200 漏掉后面的度量。余额（`closing_balance`）与去重人数（`distinct_count`）应走 `compare_metric`，不可相加分解，不要指向 `decompose_change`。比率（`ratio`）可走 `compare_metric` 或 `decompose_change`（`mode=ratio` 或 `mode=ratio_dimension`）。可加流量（`sum`）可走 `decompose_change`（`mode=dimension`）。

---

## 六、 Trace / 用户行为分析（运行于会话内导入的 trace 表）

> 这些算子不再连独立的采集库；它们对**导入到分析会话的 trace 数据源**（经 `import_traces` 载入）运行，
> 因此与 DB 连接器路径共用同一分析引擎。每个算子入参含 `session_id` 与 `dataset_name`。
> trace 数据源经 `import_traces` 接入（OTLP JSON / span JSON/NDJSON / CSV / Parquet）。

### 16. 转化漏斗算子 (`analyze_conversion_funnel`)
* **入参**：`session_id`, `dataset_name`, `steps`, `date_from?`, `date_to?`
* **作用**：计算多步骤有序转化漏斗、各步骤留存人数、步进流失率与总转化率。`chart_spec` 是 Vega-Lite 柱状图，x 为步骤名，y 为 `user_count`。MCP 把它放在 `funnel` 旁边；REST 与漏斗字段同层。

### 17. 用户流动与桑基图算子 (`analyze_user_flow`)
* **作用**：基于会话内页面访问时序生成转移矩阵。`nodes` / `links` 是桑基拓扑。MCP 在 `user_flow` 旁附 `chart_spec`（ECharts `series.type=sankey`）。REST 把 `nodes`、`links` 与 `chart_spec` 放在同一层。

### 18. 留存队列分析算子 (`analyze_cohort_retention`)
* **作用**：按首次活跃日期划分群组，计算 N 天活跃用户数与留存率。`retention_matrix` 里 `day_N` 是 `{count, rate}`。`chart_spec` 把 rate 展成 Vega-Lite 热力矩形。MCP 放在 `retention` 旁边；REST 与矩阵同层。

### 19. 页面深度分析算子 (`analyze_page_performance`)
* **作用**：计算页面 PV、UV、会话数与平均停留时长，以及全表事件、UV、会话、错误数。结果里没有跳出率字段，也没有图表 spec。

### 20. 链路追踪与操作路径复现 (`inspect_trace_and_replay`)
* **入参**：`session_id`, `dataset_name`, `trace_id?`, `telemetry_session_id?`
* **作用**：从会话内 trace 表构建 OpenTelemetry Span 瀑布流，按遥测 Session 还原用户点击与页面流转时间轴。

---

## 七、 反向 ETL 与数据激活层

### 21. 目标库反向同步算子 (`reverse_sync_destination`)
* **作用**：流式分块将分析结果或 RFM 分群标签反写回外部 PostgreSQL、MySQL、SQLite 或 Parquet/CSV。`chunk_size` 是数据库目的地的 Arrow 批大小，默认 50000。

### 22. 受众分群导出算子 (`export_audience_cohort`)
* **作用**：提取特定受众分群导出为 CSV/JSON 对接业务 CRM。`total_audience_count` 是过滤后的全量，`exported_count` 是本次返回的行数，`truncated` 表示被 `limit` 截断。

### 23. 智能告警推送算子 (`send_operational_webhook_alert`)
* **作用**：`platform=feishu` 发飞书 post 卡片，`dingtalk` 发钉钉 markdown，`slack` 发 `{"text": ...}`。`wecom`、`wechat`、`weixin`、`qywx`、`wxwork`、`wechat_work` 发企业微信 markdown。其他值发通用 JSON：`title`、`message`、`metrics`。推送失败时 `status` 为 `FAILED`，响应里仍会带 `simulated_payload`。

---

## 八、 数据可观测性与质量断言层

### 24. 声明式数据质量断言算子 (`assert_data_quality`)
* **作用**：单遍扫描运行声明式断言，输出健康分。`rules[].type` 实现六种：`not_null`（`column`）、`unique`（`column`）、`between`（`column`、`min_val`、`max_val`）、`row_count`（`min_rows`、`max_rows`）、`in_set`（`column`、最多 200 个标量的 `values`、`allow_null`）、`regex`（`column`、最长 500 字符的 DuckDB RE2 `pattern`、`allow_null`）。失败只返回 `unexpected_count` 与 `unexpected_percent`，不回传不合格样本。其他 type 记为 `unsupported_rule` 且该条失败，会计入健康分分母。非法 `in_set` / `regex` 只让该条失败，不拖垮同一次 suite。`in_set` 的 `values` 不允许含 `null`（SQL 三值逻辑会漏计），空值请用 `allow_null`；`values` 按列类型安全比较（字符串列按文本，数值/布尔列按类型，不可转换的值永不命中，不会触发类型转换异常或泄露单元格值）。数值精度边界：**整数**——服务端 Python JSON 解析器支持任意精度整数，REST 与 MCP 均能精确匹配未加引号的原始 JSON 整数（如 `9007199254740993`）；但 JavaScript 等 IEEE-754 客户端在发送前就会舍入大于 `2^53` 的整数，这类客户端需传字符串字面量。**浮点/高精小数**——超过 binary64 精度或范围的小数/科学计数法（如 `DECIMAL(38,20)`、会下溢成 `0.0` 的 `1e-500`）若以未加引号的 JSON 浮点数传入，会被客户端与服务端的 JSON 浮点解析器舍入或下溢，必须写成字符串字面量（如 `"1e-500"`、`"9999...999"`）；算子在精确 `Decimal` 上下文中校验（极端指数、超出列类型范围的值只是不命中，不会中断 suite；`FLOAT` 列按 32 位比较）。`ENUM` 等标量按文本比较，`LIST`/`ARRAY`/`STRUCT`/`MAP`/`UNION` 列该条失败。引用不存在的列只让该条规则失败（`Column ... does not exist`），同 suite 其他规则照常。表不存在返回 400。

### 25. Schema 漂移检测算子 (`detect_table_schema_drift`)
* **作用**：自动比对字段增减与类型漂移，提供下游熔断保护。

## 通用业务分析报告

新增 `discover_business_report` 与 `generate_business_report` MCP 工具，以及 `/api/v1/reports/discover`、`/api/v1/reports/generate` REST 接口，上传/连接数据后复用同一 session_id。字段识别是候选，用户可改选指标、时间字段、两个业务维度、日/周/月/季/年粒度及明确比较窗口。指标当前只支持可加总 SUM。`filters` 支持最多8项累积精确过滤，用于 Agent 逐层下钻。

通用结果包含时间图数据、维度贡献、异常候选、证据 SQL、核查建议和未执行原因。完整量价成本映射通过正数量、折扣比例、有限数值和利润账式验证后，才启用中点利润桥与金额异常敏感性；缺字段仍返回基础报告。同比仅在窗口内有上一年同期时返回；周同比不计算。成本必须为行总销售成本，折扣必须为减免比例。尚未实现预算差异、本量利或因果识别的全自动流程，不得宣称已运行。详细契约见 `skills/data-analysis-service/references/business_reports.md`。

## 独立指标比较、分解与敏感性工具

新增 REST `POST /api/v1/tools/compare_metric`、`/decompose_change`、`/analyze_sensitivity`，以及同名 MCP 工具。共同指标契约支持 sum、ratio（总分子/总分母）、distinct_count、closing_balance（窗口内每实体末次快照）；共同时间契约规定自然日历粒度、时区、左闭右开窗口、边界对齐、等桶数及调用方声明的完整性水位。严格模式不接受以最大日期代替完整性证据。

分解提供 SUM 维度贡献、比例中点分解、`mode=ratio_dimension` 及共享利润桥。`ratio_dimension` 支持任意 ratio 指标（须提供 `dimension`）按单一维度做精确闭合的对称中点拆解：成员组内率效应 `(s0+s1)/2×(r1−r0)` + 分母份额结构效应 `(s1−s0)×(成员平均率−中点整体率)`，Σ(率效应+结构效应)=整体率变化（误差<1e-9）；新进/退出成员率效应记0；要求分母非负、总分母及有分子的成员分母非零，双零成员剔除并计数；Top-K 保留 `omitted_*` 对账。结果为会计分摊而非因果证明，各维度分别拆解同一整体率变化，不可跨维度相加；异常敏感性提供 MAD/IQR/Z-score、基期或合并参考集、分组阈值、按行/实体排除后重算。所有运算只读，由外部 Agent 编排。新工具和通用报告统一 evidence v2（参数、样本、口径、假设、警告、截断、SQL/指纹），其他旧算子保留兼容输出。旧报告仍为 SUM 模式，完整性未知，不能替代严格新契约。

完整请求示例、数学定义、空值/零分母/期末余额规则和 REST/MCP 差异见 [分析契约](../skills/data-analysis-service/references/analytical_contracts.md)。回归覆盖在 `tests/test_analytical_contracts.py`，包含真实 MCP 内存传输、REST 鉴权、接口一致性及数学边界。

订单核查新增 `investigate_orders`（REST POST `/api/v1/tools/investigate_orders`，MCP 参数 `request`）。基于共同时间/指标契约、完整订单映射，提供逐行金额与账式校验、同商品基期折扣围栏、大单规模检查、互斥分类贡献对账和保留参考集的 order_ids 明细下钻。输出 evidence v2；检查通过不代表业务已批准。详见技能 references/analytical_contracts.md 的订单核查契约。

金额深查新增 `reconcile_order_amounts`（REST POST `/api/v1/tools/reconcile_order_amounts`，MCP typed request）。共享指标/时间契约，自动全量选取账式差额订单或显式指定订单；核查重复业务行/行号、候选倍率、折扣含义和映射的逐行税费附加额，并复用利润桥返回原始/精确整单排除分解及各因素差值。没有税费字段时保持未知；输出 evidence v2、截断和不可比分解原因。完整参数见技能 references/analytical_contracts.md。

折扣驱动新增 `analyze_discount_drivers`（REST POST `/api/v1/tools/analyze_discount_drivers`，MCP typed request）。复用共同指标/时间及利润桥口径，整单排除金额异常或明确订单后，按商品及最多4个额外维度拆解同品折扣率变化/标价销售额结构变化。每个维度独立对账同一折扣贡献，保留Top-K遗漏项。focus_dimension/member下钻只筛证据，保留原始分解系数，并返回商品与订单明细。新旧成员缺失率使用明确的分摊约定，非因果结论。详细公式与边界见技能 references/analytical_contracts.md。

折扣订单专项新增 `audit_discount_orders`（REST POST `/api/v1/tools/audit_discount_orders`，MCP typed request）：指定商品、客户/渠道字段及区域filters，复用时间和指标口径，返回当前业务量下超基准折扣额、参考层级/覆盖、目标商品与范围整单毛利、盈亏平衡折扣、可配置核查优先级及稳定基准的订单下钻。基期不同订单数不足则回退或标未知；超基准金额不是同比贡献。完整规则见技能 references/analytical_contracts.md。


### 折扣保本与情景压力工具 `simulate_discount_scenarios`
REST `POST /api/v1/tools/simulate_discount_scenarios` 与同名 MCP 共用 DiscountScenarioRequest、SQL 计算和 v2 evidence；只读，无 Agent 循环。继承 audit_discount_orders 的指标、时间、映射、过滤、排除与三级基期参考。`order_ids` 仅筛明细，不改变总体情景；focus 字段不参与情景计算。

输入 `discount_caps` 减免比例列表（默认 .1/.2/.3/.35），`volume_reductions` 假设销量下降列表（默认 0/.05/.1/.2，始终含零），`variable_cost_share` 成本可变比例（默认 1，业务需确认），均为有限 0–1 值；每列表最多12项。负数量不适用，账式不兼容需修复或排除。

对每行 G=数量×标价，d=实际减免，c=上限，v=降量，C=映射成本，a=可变成本比例：新减免=min(d,c)，情景毛利=G×(1−min(d,c))×(1−v)−C×(1−a×v)。其余商品不变。uplift 相比原公式毛利 G×(1−d)−C；versus_actual 相比实际毛利，另含账式舍入差。保持原公式毛利的容忍降量=固定销量改善/Σ[G×(1−min(d,c))−aC]，分母非正返回 null，超过100%保持原值解释，不能当作需求预测。

订单目标商品统一折扣保本线=1−ΣC/ΣG；范围整单线=1−(ΣC−其他商品实际毛利)/ΣG。零标价分母返回 null，负阈值表示零折扣也亏损。实际执行应向下取整。恢复基期按每行三级参考率执行，参考缺失则整单 restore_uplift/restored_whole_profit 为 null；不是保证收益。成本未含未映射税费/期间费用。

输出 scenario_selection（排除、覆盖、账式差），全量 scenarios、product_scenarios，scenario_orders（保本、恢复、audit 下钻），scenario_lines（参考层级、订单数、原始字段），next_checks；图表区分固定销量与销量压力。商品明细最多2500项、订单/行最多100项，truncation 明示，不影响总体聚合。销量压力是假设而非弹性估计；核查合同、折扣授权、可比基期、成本可变比例与客户流失风险后再评估实施。


#### 多成本销量风险边界（simulate_discount_scenarios 扩展）
REST 路径及 MCP 工具名不变，保留 variable_cost_share 单情景字段兼容旧调用。新增 cost_share_cases（默认 [0,.5,1]，1–5项有限0–1比例）和 robustness_volume_drop（默认 .2）。全量 SQL 按组合及每个商品计算，order_ids 仍只筛订单证据。返回 risk_frontiers、robustness、成本案例及压力参数；图表将维持原毛利与保本明确分开。

令新收入 R=ΣG(1−min(d,cap))，成本 C=Σ成本，原公式毛利 B，成本可变比例 a；降量v下 P(v)=R−C−v(R−aC)。零降量毛利 P0=R−C，斜率 L=R−aC。
- 维持原毛利代数根 (P0−B)/L（L>0）；可行最大降量限制在[0,1]，L<=0时因收紧折扣不降低初始毛利，全区间可保持。
- 零毛利代数根 P0/L（L不为0），原值保留，不将域外根伪装为可实现临界点。
- nonloss_max_drop 仅在P0>=0时定义：L>0为min(1,P0/L)，否则为1。P0<0返回null和initial_loss，不能当作可容忍降量；亏损业务可能在100%停销量后归零，但这不是从盈利转亏的边界。L=0且P0=0为全区间零毛利，代数根null。
- robustness 根据配置压力v，检查全部成本案例以及每个商品。passes_all_cases 要求毛利和较B改善均非负（浮点容差1e-8）；total_only 表示仅组合通过；profit_erodes 表示组合仍盈利但改善被吃掉；loss_risk表示组合有亏损案例。商品×成本退化/亏损计数不可当作不同商品数。

边界是目标商品映射成本口径，非企业净利润。短期固定成本、最低采购承诺、库存与运费应由业务核查。不同上限会有不同需求反应，工具不估计弹性；相同降量压力下数学更优不等于最严格上限应实施。总量稳健性全量计算，风险明细最多2500项且truncation标记。报告使用金色维持毛利线/绿色保本带、统一0–100%横轴和逐商品展开对照。

---

## 九、 Hex 风格 Context Studio 上下文治理、轨迹剧本与上下文可观测性

### P0. Context Studio 四层上下文与认证护栏 (`set_workspace_context_rules` / `register_context_guide` / `endorse_context_asset` / `resolve_session_context`)
* **四层上下文遍历**：
  1. `1_workspace_context`：全局或会话级系统规则、命名规范及默认认证模式开关（`endorsed_only_default`）。
  2. `2_guides`：绑定至工作区、数据表、指标或语义模型的结构化 Markdown 业务口径指南（`ContextGuide`）。
  3. `3_semantic_layer`：受控语义模型与指标定义。
  4. `4_endorsements`：为表、指标、语义模型和指南标记 `endorsed`、`draft`、`deprecated`、`warning` 四档信任等级。
* **Endorsed Mode 护栏**：在 `query_semantic_metric`、`duckdb_sql_sandbox` 及契约分析算子中支持 `endorsed_only=True`（或继承会话规则），自动拦截 `deprecated` 或非 `endorsed` 资产并在非严格模式下注入 `endorsement_warnings`。

### P1. Threads 风格分析轨迹与参数化剧本 (`list_analysis_trail` / `export_analysis_playbook` / `replay_analysis_playbook`)
* **自动轨迹账本**：会话内执行的算子（`compare_metric`、`decompose_change`、`analyze_sensitivity`、`investigate_orders`、`reconcile_order_amounts`、`analyze_discount_drivers`、`audit_discount_orders`、`simulate_discount_scenarios`、`eda_profile`、`memory_olap_aggregation`、`query_semantic_metric`、`duckdb_sql_sandbox` 等）自动记录有序的 `AnalysisStep`。
* **剧本固化与重放**：支持通过 `export_analysis_playbook` 将多步探索固化为 `AnalysisPlaybook`，并通过 `replay_analysis_playbook` 传入 `parameter_overrides`（如替换时间窗口、过滤条件或数据集）全链路确定性重跑。

### P2. dbt Semantic Layer (MetricFlow) YAML 生态互通与连接器扩展 (`import_dbt_semantic_yaml` / `export_dbt_semantic_yaml`)
* **dbt 语义 YAML 导入/导出**：直接解析 dbt `semantic_models`（含 `ref()`/`source()`、`entities`、`dimensions`、`measures`）和 `metrics`（支持 `simple`、`ratio`、`derived`/`custom`、`cumulative`），自动注册为 `SemanticModel` 与 `MetricDefinition`，并支持反向导出标准 YAML。
* **DuckDB / JSON 本地与 Scanner 扩展**：`LocalFileConnector` 与 `duckdb_scanner` 原生支持 `duckdb://`（`.duckdb` 文件只读挂载下推）、`motherduck://` 以及 `.json`/`.ndjson`/`.jsonl` 文件直接内省与 Arrow 抽取。

### P3. Context Observability 上下文健康度自检 (`audit_agent_context_health`)
* **主动预警与评分**：综合评估当前会话的数据资产认证率、语义指标覆盖度、业务指南完备度、裸 SQL（`ungoverned_sql`）调用占比、高空值/非法行丢弃步数及高频警告，输出 0–100 的 `context_health_score`、`proactive_warnings` 和治理改进建议 `recommendations`。
