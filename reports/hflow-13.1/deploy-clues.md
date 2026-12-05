# data-agent 部署位置：仓内证据

调查快照：`8fd35a7ca2dca0e0e54d76fcdbe7ec528eb92b09`（分支 `hf-deploy-clues-2155e7168781`）。只读仓库文件，没有登录或改动 Ubuntu1 / Ubuntu2 上的服务，也没有读取或抄录密钥。

## 结论

**未独立核到。** 本仓库不能独立证实 data-agent（本仓服务名 Data Analysis Service，镜像 `ghcr.io/magele758/data_analysis`）部署在 Ubuntu1 还是 Ubuntu2。全文检索没有 `Ubuntu1`、`Ubuntu2`、Tailscale、`ts.net`，也没有指向这两台机器的主机名、IP、SSH 目标或 kubeconfig。

仓外笔记、技能说明和 Tailscale 地址不在本次证据里，不能写成已部署事实。

## 读过的材料

| 来源 | 实际写了什么 | 能否定位到某台机器 |
|---|---|---|
| `DEPLOY.md` | 进程模型、端口 8000、Docker `docker run` 示例、GHCR 发版、Helm 用法 | 不能。示例地址只有 `localhost:8000` |
| `helm/values.yaml` | 镜像 `ghcr.io/magele758/data_analysis:latest`，`replicaCount: 3`，Service `ClusterIP` 8000/8001，nginx Ingress cookie 亲和，`rayCluster.enabled: false` | 不能。没有 host、namespace、nodeSelector、集群名 |
| `helm/templates/service.yaml` | 名为 `{{ .Release.Name }}-data-analysis-service` 的 Service，targetPort 8000 / 8001 | 不能 |
| `helm/templates/ray-cluster.yaml` | 可选 RayCluster，`dashboard-host: 0.0.0.0`，镜像取 values | 不能。且默认关闭 |
| `scripts/ci_gates.sh` | 本地 `fast` / `merge` / `full` 三档测试 | 不能。没有部署目标 |
| `.github/workflows/release-image.yml` | 语义化 tag 时构建多架构镜像并推到 GHCR | 不能。任务停在推镜像，没有 ssh、kubectl 或 helm upgrade |
| `.github/workflows/{fast-commit,merge,functional}.yml` | CI 测试 | 不能 |
| `.env.example` | `DATA_AGENT_HOST=0.0.0.0`，CORS 默认 `localhost` / `127.0.0.1`，Ray 示例 `ray://127.0.0.1:10001` | 不能。注释里的 `https://analytics.example.com` 是占位，不是现网源 |
| `Dockerfile` | `python:3.13-slim`，监听 `0.0.0.0:8000`，健康检查打 `127.0.0.1:8000/health` | 不能 |
| `README.md`、`docs/architecture.md`、`docs/mcp_and_api_guide.md`、`llms.txt`、`skills/data-analysis-service/` | 本地启动、单进程内存 DuckDB、MCP 路径占位 `/path/to/data-analysis-service` | 不能。「单机」指一个进程里的 DuckDB，不是某台 Ubuntu 主机 |
| `AGENTS.md` | MCP 配置示例同样是 `/path/to/data-analysis-service` | 不能 |
| `.cursor/environment.json` | 安装命令用 `apt-get`，终端跑 `uvicorn ... --host 0.0.0.0 --port 8000` | 不能。这是 Cursor 环境配方，没有主机名 |
| `.claude/launch.json` | 配置名 `data-agent`，URL `http://localhost:8010` | 不能。本机预览端口，且与文档中的 8000 不一致 |

`helm/` 没有 `Chart.yaml`，也没有 Deployment 或 Ingress 模板。`values.yaml` 虽写了 Ingress 注解，仓库里没有对应模板，更没有绑定到某集群或某节点。

仓库里没有 docker compose、ansible inventory、systemd unit、kubeconfig。`.gitignore` 忽略 `.env`，工作区里也没有已填写的 `.env`。

## 容易误读成「Ubuntu 机器」的字符串

这些都是 GitHub Actions 或上游包名，不是 Ubuntu1 / Ubuntu2：

- `DEPLOY.md` 与 `release-image.yml`：`ubuntu-latest`（amd64）、`ubuntu-24.04-arm`（arm64）。
- `functional.yml`：`runs-on: ubuntu-24.04` / `ubuntu-latest`，以及 MongoDB 压缩包名 `mongodb-linux-x86_64-ubuntu2404-8.0.12.tgz`。

`DEPLOY.md` 仍指向 `.github/workflows/ci.yml`。当前快照没有这个文件；CI 已拆成 `fast-commit.yml`、`merge.yml`、`functional.yml`，发版是 `release-image.yml`。这只说明文档和 workflow 文件名不一致，不能推断运行机器。

## 仓内能够证实的部署形态

下面只说明「打算怎么发布」，不说明「现在跑在哪台机器」：

1. 发布物是 GHCR 镜像 `ghcr.io/magele758/data_analysis`，tag 由 `v*.*.*` 推出（`DEPLOY.md`、`README.md`、`helm/values.yaml`、`release-image.yml`）。
2. 运行方式文档写了两种：本机或任意主机上的 `docker run -p 8000:8000`，以及一份不完整的 Helm（Service + 可选 Ray；Ingress 只在 values 里）。
3. 会话在进程内存里，多副本需要 `DATA_SESSION_ID` cookie 亲和（`DEPLOY.md`、`helm/values.yaml`）。这是部署约束，不是主机清单。
4. 生产要求设置 `DATA_AGENT_API_KEYS`（`DEPLOY.md`、`.env.example`）。样例文件只有占位，本次不抄录该字段。

## 未做的事

没有 SSH、没有查远端进程、没有读 Tailscale 状态、没有把仓外「Ubuntu2 上的 data-agent」一类说法当作本仓证据。
