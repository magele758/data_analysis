# MCP 与 RESTful API 接入与编排指南 (Integration Guide)

## 1. 挂载至 Claude Desktop / Cursor (MCP 模式)

### 配置文件路径：
* **macOS (Claude Desktop)**: `~/Library/Application Support/Claude/claude_desktop_config.json`
* **macOS (Cursor)**: `~/.cursor/mcp.json`

### 配置内容：
```json
{
  "mcpServers": {
    "data-analysis-service": {
      "command": "/path/to/data-analysis-service/.venv/bin/python",
      "args": ["-m", "app.mcp_server"],
      "env": {
        "PYTHONPATH": "/path/to/data-analysis-service"
      }
    }
  }
}
```

### FastAPI 同进程挂载（Streamable HTTP）

在 FastAPI 进程配置 `DATA_AGENT_MCP_MOUNT_ENABLED=true`、`DATA_AGENT_MCP_MOUNT_PATH=/mcp` 和 `DATA_AGENT_API_KEYS`。挂载默认关闭。启用后，客户端直接连接 `http://localhost:8000/mcp`，使用 REST 的同一组 `X-API-Key`。HTTP 客户端每次请求都应带上 Key。同进程挂载只复用 8000 端口的 `/mcp`，**不监听也不占用 8001 端口**（适合 8001 已被其他服务占用的宿主机）。挂载必须配置 `DATA_AGENT_API_KEYS`，即使 `REQUIRE_AUTH=false` 也不允许空 Key 挂载，否则启动失败。

例如先通过 REST `POST /api/v1/import/file` 上传 CSV，再将响应中的 `session_id` 传给 MCP 的 `list_session_datasets` 或 `duckdb_sql_sandbox`。两侧在同一 worker 共享会话及默认 4096 MB 预算、1800 秒空闲 TTL。多个 worker 之间各自持有会话。

独立 HTTP / SSE 模式对非回环接口要求配置并发送 Key。启用独立监听前请检查端口占用，8001 可能已在使用中。Helm 的 `mcp-sse` 配置沿用现状。

---

## 2. 挂载至 Dify / LangChain / AutoGen (RESTful API 模式)

### 启动服务：
```bash
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### OpenAPI 文档地址：
* Swagger UI: `http://localhost:8000/docs`
* OpenAPI JSON: `http://localhost:8000/openapi.json`

---

## 3. 输出契约（与当前实现一致）

HTTP 分析端点使用 `AnalysisResponse`：`summary_text`、`statistics`、`chart_spec`、`data_preview`。MCP 把同一段叙述放在 `summary`，统计结果用各自的键（`statistics`、`model_report`、`forecast`、`funnel` 等）。

已挂上的 `chart_spec`：

| 结果 | 规格 |
| :--- | :--- |
| 归因 | Vega-Lite v5 瀑布，`$schema` 指向 v5，`y`/`y2` 为累计起止 |
| 预测 | Vega-Lite 折线，预测段带 95% `errorband`。数据来自 `historical_preview` 与 `forecasts` |
| 漏斗 | Vega-Lite 柱，步骤名 × `user_count`。REST 与漏斗字段同层；MCP 在 `funnel` 旁 |
| 留存 | Vega-Lite 热力，把 `day_N.rate` 展成行。REST 与矩阵同层；MCP 在 `retention` 旁 |
| 用户流 | ECharts sankey（`series.type=sankey`）。REST 与 `nodes`/`links` 同层；MCP 在 `user_flow` 旁 |

回归结果没有观测点行，所以不会附上 `build_scatter_regression_chart`。页面指标没有跳出率，也没有图表 spec。

叙述：EDA 会带上 `type_inference_sample_rows` 以及列上的 `distinct_count_method` / `quantile_method`。归因会带上 `method`，并在 `sun_shapley` 为空时直接说空。假设检验按返回的 `significant` 叙述，不把「不显著」写成 `p >= 0.05`。Logistic 用 Pseudo R² 与 LLR p，不用 OLS 的 R² / VIF 模板。

`POST /api/v1/insights/outliers`、`/trends`、`/dominance` 调用与 MCP `detect_automated_insights` 相同的算子，响应是 `AnalysisResponse`（`statistics` 为完整结果，`data_preview` 为异常点、序列预览或头部贡献者）。MCP 仍把三项包在 `insights` 里。

`POST /api/v1/tools/variance_decomposition` 与 MCP `variance_decomposition` 调用 `run_variance_decomposition`。HTTP 把算子字典放在 `statistics`。MCP 把同一字典放在 `variance_decomposition`，含 `evidence`。归因 MCP 另外返回 `evidence`；Laspeyres 仍只拆第一个维度。

省略 Excel `sheet_name` 时读第一张工作表。工作表名不在文件里时，HTTP 返回 400。上传文件名只取 basename，路径里有 `..` 或绝对路径时拒绝。`connect`、文件导入、本体下钻和动作的 `ValueError` / `FileNotFoundError` 也是 400。

`GET /api/v1/ontology/entity_graph` 与 MCP `ontology_entity_graph` 返回实体图。下钻请求带 `link_path` 和 `max_hops`。查询结果的 `matched_count` 是过滤后全量；下钻的 `truncated` 表示某一跳被 `limit` 截断。Webhook 失败即使带 `simulated_payload` 也是 `FAILED`。

`POST /api/v1/transform/wide` 与 MCP `create_wide_table` 调用已有的 `Materializer.create_wide_table`。`reverse_sync` 接受 `chunk_size`。受众导出带 `exported_count` 和 `truncated`。DAG 同一阶段顺序执行，不是并发。

质量规则实现 `not_null`、`unique`、`between`、`row_count`、`in_set`、`regex`，同一次请求单遍聚合。`in_set` 的 `values` 最多 200 项，`regex` 的 `pattern` 最长 500 字符（DuckDB RE2）。`values` 不允许含 `null`，空值请用 `allow_null`；引用不存在的列只让该条失败。失败只返回计数和百分比，不回传不合格样本，错误信息不含单元格原值。REST 响应模型为 `QualitySuiteResponse`。其余 type 记为失败的 `unsupported_rule`。

本体查询：MCP 是 `{status, data}`，`instances` 在 `data` 里。REST 直接返回引擎对象。同进程挂载时，MCP 的 `ontology_execute_action` 仍默认 `dry_run=true`，对应的 REST 动作仍默认 `dry_run=false`。跨协议调用时请显式传入所需值。
