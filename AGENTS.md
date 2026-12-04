# AGENTS.md - Agent Integration & Maintenance Protocol

本文档定义了 AI Agent 与本数据分析服务的集成规范、架构契约及**代码与 Skill 同步维护钩子（Synchronization Hook Rule）**。

---

## 📌 Agent 核心交互规范 (Interaction Guidelines)

1. **计算与推理职责分离**：
   * **确定性计算下沉**：所有大 Excel/CSV 流式解析、数据聚合、偏度/分位数计算、方差分解、加法贡献 / Laspeyres / Sun-Shapley、t/F 统计检验、ETL 建模、Ontology 实体图谱遍历必须调用本服务算子，严禁由 LLM 直接做大数心算或经验推测。洞察排序可以调用已配置的模型，失败时退回严重度。
   * **高层次编排与业务洞察**：Agent 负责理解用户业务意图，拆解为分析步骤（如：`大文件/库接入 -> 业务本体建模 -> 图谱遍历 -> 归因下钻 -> 假设检验 -> 闭环动作执行/告警激活`），并基于算子返回的结构化统计量和结论组装最终业务汇报。

2. **会话生命周期管理**：
   * 首次操作调用 `connect_and_load_db` 或 `import_excel_or_csv` 获取 `session_id`。
   * 后续所有分析、建模、本体动作、逆向同步算子均复用该 `session_id`，利用 DuckDB 内存空间实现秒级零拷贝交互。
   * 会话空闲 30 分钟后自动由后台异步守护线程回收。

---

## 🔄 核心同步钩子规范 (Maintenance Hook & Synchronization Rule)

> [!IMPORTANT]
> **【强制代码与 Skill 联动规则】 (Code-to-Skill Sync Rule)**
> 每当开发者或 Agent 对本代码库进行以下改动时，**必须同步更新相关 Skill 与规范文档**：
>
> 1. **算子新增/修改 (Operator Changes)**：
>    - 若修改或新增 `app/ontology/*`、`app/operators/*`、`app/distributed_ops/*`、`app/catalog/*`、`app/transform/*`、`app/retl/*`、`app/observability/*`，必须同步更新：
>      - `app/schemas/requests.py` 与 `app/schemas/responses.py`
>      - `app/mcp_server.py`（更新 Tool Description 与入参）
>      - `skills/data-analysis-service/SKILL.md` 与 `skills/data-analysis-service/references/`
>      - `docs/operators_guide.md`
> 2. **数据源连接器更新 (Connector Changes)**：
>    - 若新增数据源支持（如 Excel、ClickHouse、Snowflake），必须同步更新：
>      - `app/connectors/factory.py` 与 `app/connectors/local.py`
>      - `skills/data-analysis-service/SKILL.md` (Description 触发词与支持数据源列表)
> 3. **输出协议与可视化演进 (Protocol Changes)**：
>    - 若调整 Vega-Lite/ECharts 图表 Spec 格式或 NLG 叙述字段，必须同步更新 `app/nlg/narrative_builder.py` 与 `tests/` 测试用例。
> 4. **提交前自检流水线**：
>    - 每次提交前必须在虚拟环境中执行 `.venv/bin/pytest tests/ -v`，确保所有端到端测试 100% 通过。
>    - CI 分三档：
>      - `fast-commit.yml` 的 `commit`：浅模块。编译、前端脚本语法、导航契约。不装科学计算栈，不挡合并。
>      - `merge.yml` 的 `contracts`：深模块接口。钉死 DuckDB 1.5.5，`pytest -m "not full"`。这是合并必须通过的检查。
>      - `functional.yml`：全量套件（含真实 MongoDB 的 HTTP 和 MCP stdio 集成测试）、DuckDB 1.5.5/2.0.0 矩阵、镜像 `/health`。不发布镜像，发布仍走 `release-image.yml`。不挡 PR。
>    - 本地对应 `scripts/ci_gates.sh fast|merge|full`。默认依赖是 `duckdb>=1.5.5,<2`。

---

## 🛠️ MCP 接入配置速查

FastAPI 默认关闭 MCP 挂载。设置 `DATA_AGENT_MCP_MOUNT_ENABLED=true` 和 `DATA_AGENT_MCP_MOUNT_PATH=/mcp` 后，Streamable HTTP 复用 REST 的 8000 端口和同一套 `X-API-Key` 鉴权。两侧可复用同一 `session_id`，共享每会话默认 4096 MB 预算与 1800 秒空闲 TTL。会话仅在同一 worker 内共享。同进程挂载只复用 8000 端口的 `/mcp`，**不监听也不占用 8001 端口**（适合 8001 已被其他服务占用的宿主机）。挂载必须配置 `DATA_AGENT_API_KEYS`，即使 `REQUIRE_AUTH=false` 也不允许空 Key 挂载，否则启动失败。

同进程模式下，`ontology_execute_action` 的 MCP 默认值为 `dry_run=true`，对应 REST 动作的默认值为 `dry_run=false`。请显式传入所需值。独立 MCP 监听非回环接口时必须配置 Key。独立模式使用前请确认端口可用，8001 可能已占用，Helm 的 `mcp-sse` 配置沿用现状。

在 Claude Desktop 或 Cursor 中配置：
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
