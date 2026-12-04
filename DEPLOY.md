# 部署指南 (Deployment)

本服务是一个 **FastAPI + DuckDB 内存分析引擎**（外加可选的 FastMCP server）。运行时无状态、内存密集、单进程即可对外服务；会话数据在内存中、按 TTL 回收。

## 部署要求

| 项 | 要求 |
|---|---|
| 运行时 | Python 3.10+（镜像用 `python:3.13-slim`） |
| 对外端口 | **8000**（HTTP / REST / 看板 / OpenAPI） |
| 进程 | `uvicorn app.main:app --host 0.0.0.0 --port 8000` |
| CPU/内存 | 内存密集（DuckDB 全内存 + Arrow）。建议起步 **2 vCPU / 4–8 GiB**，按数据规模上调；`DATA_AGENT_DUCKDB_MEMORY_LIMIT` 控制单实例内存上限 |
| 持久化 | 默认无需持久卷（会话内存态、TTL 回收）。如需保留全局 Catalog/上传文件，可挂载卷到 `/app/data` |
| 依赖服务 | 无强制外部依赖（不需要 Ray/Postgres 才能启动）；Reverse ETL / trace 导入按需连外部库 |
| MCP | 同进程 Streamable HTTP 挂载默认关闭。独立入口 `python -m app.mcp_server` 默认使用 **stdio**。同进程挂载只复用 8000 端口的 `/mcp`，**不监听也不占用 8001 端口**，且必须配置 `DATA_AGENT_API_KEYS`（`REQUIRE_AUTH=false` 也不允许空 Key 挂载） |

### 关键环境变量（前缀 `DATA_AGENT_`）

| 变量 | 说明 | 默认 |
|---|---|---|
| `DATA_AGENT_API_KEYS` | 逗号分隔的 API Key；**生产必须设置** | 空 |
| `DATA_AGENT_REQUIRE_AUTH` | 是否强制鉴权。未配 Key 且为 `true` 时**拒绝启动**；本地开发可设 `false` | `true` |
| `DATA_AGENT_CORS_ALLOW_ORIGINS` | 允许的前端源（逗号分隔，禁止 `*`+credentials） | `http://localhost:8000,http://127.0.0.1:8000` |
| `DATA_AGENT_DUCKDB_MEMORY_LIMIT` | DuckDB 内存上限 | `16GB` |
| `DATA_AGENT_SESSION_TTL_SECONDS` | 会话空闲回收时间 | `1800` |
| `DATA_AGENT_MAX_MEMORY_PER_SESSION_MB` | REST 与同进程 MCP 共用的每会话内存预算 | `4096` |
| `DATA_AGENT_MCP_MOUNT_ENABLED` | 在 FastAPI 进程启用 Streamable HTTP MCP | `false` |
| `DATA_AGENT_MCP_MOUNT_PATH` | 启用后的 MCP 路径 | `/mcp` |
| `DATA_AGENT_LOG_LEVEL` | 日志级别 | `INFO` |

> 会话是**每实例内存态**：多副本部署时需**会话亲和**（helm 已配置 `DATA_SESSION_ID` cookie 亲和），否则同一 `session_id` 的后续请求可能落到没有该会话的副本。

开启 `DATA_AGENT_API_KEYS` 后，打开 `/dashboard` 需在顶栏输入 API Key。Key 只存在当前浏览器标签页的 sessionStorage 中，通过 `X-API-Key` 请求头发送，不写入 URL。

### 同进程 MCP（可选）

在现有 FastAPI 服务设置 `DATA_AGENT_MCP_MOUNT_ENABLED=true` 和 `DATA_AGENT_MCP_MOUNT_PATH=/mcp`。MCP 客户端使用 Streamable HTTP 连接 `http://<服务地址>:8000/mcp`，每个请求发送与 REST 相同的 `X-API-Key`。

同一 worker 内，REST 和 MCP 共享内存中的 `session_id`、每会话默认 4096 MB 预算与 1800 秒空闲 TTL。多个 worker 的内存各自独立。使用跨协议会话时，请确保两边的请求都到达同一个 worker。MCP 的 `ontology_execute_action` 默认 `dry_run=true`，对应 REST 动作默认 `dry_run=false`。

独立 Streamable HTTP / SSE 实例使用自己的监听端口，非回环接口要求配置并发送 API Key。请先确认独立端口可用，8001 可能已占用。Helm 的 `mcp-sse` 配置沿用现状。

### 健康检查

- `GET /health` → `{"status":"ok"}`（公开，不受鉴权影响；镜像内置 `HEALTHCHECK`）。

## 用 Docker 运行

```bash
docker run -d --name data-analysis -p 8000:8000 \
  -e DATA_AGENT_API_KEYS="prod-key-1,prod-key-2" \
  ghcr.io/magele758/data_analysis:latest

# 本地快速体验（关闭鉴权，仅限可信环境）
docker run --rm -p 8000:8000 -e DATA_AGENT_REQUIRE_AUTH=false \
  ghcr.io/magele758/data_analysis:latest
# 看板: http://localhost:8000/dashboard  · OpenAPI: /docs
```

## 镜像构建与发布（tag 打镜像）

两个 workflow：

- **`.github/workflows/ci.yml`** — push `main` 时跑测试并构建 `latest`（多架构，QEMU）。
- **`.github/workflows/release-image.yml`（tag 驱动，推荐用于发版）** — 推送 **语义化 tag** 时构建多架构镜像并按语义版本发布到 GHCR：

```bash
git tag v1.2.3
git push origin v1.2.3
# → ghcr.io/magele758/data_analysis:1.2.3, :1.2, :1, :latest
```

要点（参考 ppeng-agent-core / hyper-vibekanban 的 tag→GHCR 模式）：
- 触发：`push` 语义 tag `v*.*.*`，或手动 `workflow_dispatch`（指定 ref + 自定义 tag，如 `edge`）。
- 多架构：**amd64（ubuntu-latest）+ arm64（ubuntu-24.04-arm）原生构建**，各自 push-by-digest，再用 `buildx imagetools` 合并成一个 manifest —— 避免 QEMU 慢速模拟。
- 认证：内置 `GITHUB_TOKEN`，无需额外 secret。
- 版本 tag 由 `docker/metadata-action` 从 git tag 自动派生（`1.2.3` / `1.2` / `1` / `latest`）。

## Kubernetes / Helm

`helm/` 提供 Service + Ingress（含会话亲和）。设置 `image.repository=ghcr.io/magele758/data_analysis`、`image.tag=<版本>`，并通过 Secret 注入 `DATA_AGENT_API_KEYS`。

> 默认路径是单机 DuckDB，`rayCluster.enabled` 保持关闭。应用侧 `DATA_AGENT_RAY_ENABLED=true` 时，大表 Pearson 相关会把数值列落到临时 Parquet，再按第一列哈希分片、合并充分统计量。安装可选依赖 `ray`（`pip install 'data-analysis-service[distributed]'`）后分片走 Ray 任务；没安装就在本进程跑同一份函数。远程 `DATA_AGENT_RAY_ADDRESS` 要求 worker 能读到这份临时文件。沙箱关掉外部访问后，同一条连接不能再写出文件，分片留在会话里，`backend=session`。会话表本身仍然只在当前进程里。
