# Data-Analysis — 在自己的笔记本上，60 秒内把一张订单表跑成洞察报告

依赖装好之后，60 秒内能在自己的笔记本上把示例订单表跑成一份洞察报告：完成清洗、相关性检查和归因，不必先搭建云数仓。

## 90 秒快速体验

示例脚本是 `examples/erp-analysis/analyze_erp.py`。它会在缺数据时自己生成固定种子的订单表，进程内调用本仓库算子，写出 `examples/erp-analysis/report.md`。需要 Python 3.10 或更新版本。首次安装依赖会超过 90 秒，依赖已在当前环境时，报告本身大约 60 秒内写完。

```bash
git clone --depth 1 https://github.com/magele758/data_analysis.git
cd data_analysis
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python examples/erp-analysis/analyze_erp.py
```

## 诚实对比（/vs）

| 维度 | 本项目 | 常见替代方案 / 旧工作流 |
| --- | --- | --- |
| 换一批表还要重写 | 同一套清洗、检验和归因可以再跑 | 手写一次性笔记本脚本，换数据就重写 |
| 业务实体能不能留下来 | 表可以收成客户、订单和它们的关系 | 脚本算完就散，关系留不下来 |
| 多人共享的云数仓 | 会话钉在单个进程的内存里，换进程表就没了 | 云数仓在多人并发、权限和长期存储上仍然更合适 |
| 企业级本体平台 | 没有行级权限，目录是进程内全局的 | 商业本体套件在权限、审计和超大图谱上仍然更合适 |

## 不适用边界（When Not to Use）

- 不适合需要多人同时改同一份数仓，并要长期共享存储的团队。
- 不适合要求行级权限、企业审计和超大规模关系图谱的人。
- 不适合把本服务当成埋点采集器。采集只是可选示例，分析从已经落地的表或日志开始。
- Limitations: 分析表留在当前进程的内存里，多进程或重启后会话表不在。本体目录没有行级权限。
- When not to use: 主任务若是公司级数据平台或现成的云端看板，请继续用云数仓和商业套件。

## 实机演示与验证

仓库已有实机演示，不是新画的示意图。

![演示动图：一键运行 XG 侦察报告](docs/assets/dota2_demo.gif)

静态首屏见 `docs/assets/dota2_analysis_showcase.png`，完整录像见 `docs/assets/dota2_demo.mp4`。60 秒体验：依赖装好后执行 `python examples/erp-analysis/analyze_erp.py`，打开生成的 `examples/erp-analysis/report.md`，核对清洗、相关性和归因是否写进同一份报告。

## 唯一出口

桥接尖刀：`data_analysis`

## 技术架构与使用说明：现代数据栈与业务本体

基于 **DuckDB 向量化计算引擎**、**Apache Arrow 零拷贝内存通信** 与 **Palantir 业务本体 (Ontology) 架构** 打造的单机数据分析服务。分析会话钉在单个进程的内存 DuckDB 上，多 worker 或换进程后会话表不在。本体目录是进程级全局目录，没有行级权限。
提供 **Palantir 风格业务实体 (Objects)、关系拓扑 (Links) 与闭环动作 (Actions)**、**Data Catalog 数据资产与血缘**、**dbt 风格 ELT 数据清洗与 DAG 建模**、**专业统计检验与多维归因**、**Reverse ETL 数据激活与告警** 以及 **全链路交互式治理大盘**。
全套核心算法 **100% 本地自研实现，零外部重型 SaaS 依赖**。

---

## 🎬 示例展示 (Showcase)

内置**行业示例**可在治理大盘里一键跑通完整分析管道并生成报告（`examples/` 亦提供 CLI 版本）。下图为 **Dota 2 战队深度分析（Xtreme Gaming / XG）**，数据来自 **OpenDota API 的真实职业比赛**（抓取脚本见 `examples/dota2-analysis/fetch_opendota.py`）。这是一份以 XG 为主体的**侦察报告**：战绩概览与天辉/夜魇分边、对阵各对手战绩、节奏画像（前期/后期队判定）、选手数据与**签名英雄及其胜率**、英雄偏好、**制胜因子（各项数据与胜负的相关性，剔除 GPM↔XPM 这类恒相关噪声）**，以及可执行的**战术指导（如何打 XG）**。

> 📅 **数据获取日期：2026-09-10 (UTC)**，来源 OpenDota API（获取元数据见 `examples/dota2-analysis/real_data/_meta.json`）。

**▶ 演示：在治理大盘里一键运行，端到端跑通管道并生成侦察报告**

![演示动图：一键运行 XG 侦察报告](docs/assets/dota2_demo.gif)

> 🎬 完整演示视频：[docs/assets/dota2_demo.mp4](docs/assets/dota2_demo.mp4)

静态首屏：

![Dota 2 战队与选手分析示例](docs/assets/dota2_analysis_showcase.png)

> 另有 **ERP 企业数据分析**示例（订单到收款：EDA/OLAP/质量/相关/ANOVA/RFM/归因/Insight Copilot）。打开 `/dashboard` 顶部「🎯 行业示例」卡片即可一键运行。

---

## 🌟 核心功能矩阵 (25 个高信噪比 IQuery 语义算子)

### 1. Palantir 风格业务本体模型 (Agentic Ontology) (`app/ontology/`)
* **业务对象模型 (Object Types)**：将物理表映射为真实实体（`Customer`, `Order`, `Product`, `Device`），包含属性、主键与状态。
* **实体关系图谱 (Link Types)**：定义 $1:1$、$1:N$、$N:M$ 业务拓扑。$N:M$ 走关联表。多跳遍历返回路径和每一跳的行数，并检测环。
* **业务闭环动作 (Action Types)**：定义带参数校验的业务动作（如 `ApplyDiscountAction`, `RerouteOrderAction`）。`SQL_MUTATION` 可以按模板更新，或把改动记到旁路表。审计记录执行前、执行后和语句哈希。`REVERSE_ETL_SYNC` 只有在动作配置里给出目标连接时才调用 `DestinationSync`。MCP 上 `dry_run` 默认为真。

### 2. Data Catalog 与统一指标语义层 (`app/catalog/`)
* **资产目录与字典**：沉淀表/字段业务含义、语义类型与标签。
* **CTE 语法感知数据血缘 (Data Lineage)**：基于 SQL AST 解析，精确过滤内部 CTE 别名，自动构建表级依赖图谱与下游影响面分析。
* **统一指标语义库 (Metric Store)**：声明式定义标准化业务指标，自动编译为标准 DuckDB 执行 SQL。

### 3. ETL / ELT 转换与建模引擎 (`app/transform/`)
* **自动化数据清洗**：去重、空值智能填充（均值/中位数/众数/常数）、极值缩尾截断。
* **事务性 SQL DAG 编排**：基于 Kahn 拓扑排序算法，同一阶段的模型在一条 DuckDB 连接上顺序物化，采用影子表原子切换（Staging Swap）与失败自动回滚。

### 4b. Insight Copilot（自动洞察发现编排层, `app/copilot/`）
* **`discover_insights`**：把 EDA/异常/相关/集中/趋势等确定性算子当作 **Analysis Actions** 编排，产出 ①排序后的结构化洞察 ②**洞察图谱 (Insight Graph)** ——洞察间关系网络 ③**数据叙事 (data story)**。可选 `intent` 轻量偏置要跑的动作。默认按严重度排序。配置 `DATA_AGENT_LLM_BASE_URL` 后，模型只收到 id、标题、严重度和证据字段，并返回一组 id 作为新顺序；失败时退回严重度。语义理解和多智能体推理仍由调用方 Agent 负责。

### 4. 专业数理统计、异动归因与自动化洞察
* **SPSS 级假设检验**：独立/配对 t 检验（Levene 方差齐性与 Welch 校正）、单因素 ANOVA + Tukey HSD、双因素 ANOVA（含交互项）、卡方独立性检验。
* **计量经济学回归**：OLS 多元回归全报告（$R^2$、F检验、VIF 多重共线性预警、Durbin-Watson 残差检验）。
* **波动下钻归因**：差异分解树。SUM 指标用可闭合的加法贡献，并给出维度排列的 Sun-Shapley 平均。比率×数量只拆第一个维度，同时给出 Laspeyres（量、率、交互项）和两种因子顺序的 Sun-Shapley。自动输出瀑布图。
* **数据挖掘与洞察**：3-Sigma/孤立森林异常点检测、时序突变拐点、基尼/帕累托集中度、KMeans 聚类与 RFM 客户价值模型。

### 5. Reverse ETL 与业务数据激活 (`app/retl/`)
* **目标数据库流式反向同步**：基于 Arrow 分块流式同步，将分析结果与分群标签反写回外部 PostgreSQL、MySQL、SQLite 或 Parquet/CSV。
* **受众用户群导出**：提取 VIP 客户、流失预警群体，导出为标准 CSV/JSON 对接业务 CRM。
* **带退避重试的告警推送**：支持向 **飞书机器人（富文本卡片）、企业微信、钉钉或标准 Webhook** 推送指标异动归因告警。

### 6. 数据可观测性与单遍扫描断言 (`app/observability/`)
* **单遍扫描数据质量断言 (Great-Expectations 风格)**：多规则动态合并为单次聚合 SQL，一次扫描完成非空、唯一、取值区间与行数校验。
* **Schema 漂移检测**：自动比对上游表结构变更，提供阻断保护。

### 7. 两条数据入口 → 一个分析引擎
本服务是「**DB 连接器 + trace 两条路的数据分析服务**」，两条路都落进同一个内存 DuckDB 会话，共用全部管道算子：
* **Path A · DB 连接器**：`connect_and_load_db` 接入 PostgreSQL/MySQL/MSSQL/MongoDB/SQLite/File。MongoDB 支持按集合只读导入，HTTP 与 MCP 使用相同参数，见[连接示例与类型说明](docs/operators_guide.md#mongodb)。`import_excel_or_csv` 秒级导入大 Excel/CSV。
  * 两种抽取模式：`mode="materialize"`（默认，ConnectorX 物化）或 `mode="scanner"`（DuckDB 原生 `ATTACH` + 谓词/投影下推，PG/MySQL），后者少一层依赖、可把过滤下推到源库。
* **Path B · trace 导入**：`import_traces` 把 trace/遥测（OTLP JSON、span JSON/NDJSON、CSV/Parquet）作为**数据源**导入会话表，随后可对其运行 EDA/OLAP/SPSS/归因/漏斗/span 瀑布/质量断言/Reverse ETL —— 与 DB 路径同一套算子。
* trace 数据在导入时被规整为统一的 span/event schema。**本服务不自己做埋点采集**，采集是可选示例（见 `examples/telemetry-collector-demo/`），通过 `import_traces` 把数据喂进来。

### 8. 数据处理管道演示看板 (`/dashboard`)
按数据实际流向组织的六阶段管道：**摄取(Ingest) → 清洗(Transform) → 建模(Model) → 分析(Analyze) → 质量(Quality) → 激活(Activate)**，可一键在一个实时会话上跑通全链路。

开启 `DATA_AGENT_API_KEYS` 后，打开 `/dashboard` 需在顶栏输入 API Key。Key 只存在当前浏览器标签页的 sessionStorage 中，通过 `X-API-Key` 请求头发送，不写入 URL。

---

## 🚀 快速启动指南

### 1. 启动后端服务 (FastAPI + 看板)
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 启动服务（本地可信开发关闭鉴权；生产需配置 DATA_AGENT_API_KEYS）
DATA_AGENT_REQUIRE_AUTH=false uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

* **数据处理管道演示看板**：`http://localhost:8000/dashboard`
* **OpenAPI 交互式文档**：`http://localhost:8000/docs`

导入 trace 数据源示例：
```bash
curl -X POST http://localhost:8000/api/v1/import/traces \
  -H 'Content-Type: application/json' \
  -d '{"source":"traces.json","dataset_name":"traces","session_id":"s1"}'
# 之后即可对会话 s1 的 traces 表运行 EDA / 漏斗 / span 瀑布 / 质量断言 等

# 可选：遥测采集示例（独立于主服务）
#   cd examples/telemetry-collector-demo && uvicorn demo_server:app --port 8100

### 2. 启动 FastMCP Server
```bash
python -m app.mcp_server
```

#### 在 Claude Desktop / Cursor 中配置 (`claude_desktop_config.json`):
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

---

## 🐳 部署与镜像

- 完整部署要求、环境变量、Docker/K8s 说明见 **[DEPLOY.md](DEPLOY.md)**。
- 镜像发布到 **GHCR**：
  - `main` 推送 → `ci.yml` 跑测试并构建 `:latest`（多架构）。
  - **打语义化 tag 发版**（tag 驱动，多架构 amd64+arm64 原生构建 → GHCR，参考 tag→GHCR 模式）：
    ```bash
    git tag v1.2.3 && git push origin v1.2.3
    # → ghcr.io/magele758/data_analysis:1.2.3 (+ 1.2, 1, latest)
    ```
- 快速运行：
  ```bash
  docker run --rm -p 8000:8000 -e DATA_AGENT_REQUIRE_AUTH=false ghcr.io/magele758/data_analysis:latest
  ```

## 🧪 运行自动化测试
```bash
pytest tests/ -v
```
