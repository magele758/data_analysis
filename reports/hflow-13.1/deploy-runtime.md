# data-agent 运行态部署核验（Ubuntu1 / Ubuntu2，公开仓脱敏版）

核验时间：2026-12-04 20:52 +08（主机 `date -Is` 与本机 `curl` 的 `Date` 头同一次探测）。

- 核验基线 clean HEAD / `base_sha`：`032134537a7d1955bba05639dd6077e796089120`（短 SHA `0321345`，PR #43）。
- 上一轮仓内线索：本地 hflow 调研产物 `deploy-clues.md`（未入库，快照 `8fd35a7`，结论为未独立核到主机）。
- 访问方式：通过本机 SSH 别名 `ubuntu1` 与 `ubuntu2`（对应各自 Tailscale 地址，具体 IP 略）执行 `ssh -o BatchMode=yes -o ConnectTimeout=5`，远端为普通运行用户（用户名略）。两台均在超时内连上。
- 范围与脱敏：只读探测。没有重启服务，没有改远端仓库、unit 或环境文件。环境文件只取变量名；`.env` 等号右侧、API Key、密码、token 均未读取，也未写入本报告。公开仓版本已移除真实 IP、主机用户名、绝对家目录路径及无关同机服务细节，保留核验结论与时间线。
- 探针副作用：为确认 Ubuntu1 上 `systemctl --user` 的退出码，曾在该机写入并随即删除临时空错误文件；服务与仓库未动。

两台机器的操作系统 `hostname` 相同，下文统一用 SSH 别名 `ubuntu1` / `ubuntu2` 与 Tailscale 地址概念区分。

## 1. 部署结论总览

### 仓内证据

来自 `deploy-clues.md` 与本仓 `0321345` 的文件，只说明「文档打算怎么发布」，不能单独指出现网机器：

- 发布物写成 GHCR 镜像 `ghcr.io/magele758/data_analysis`；运行文档是 `docker run` 监听 `8000`，以及一份没有 `Chart.yaml` / `Deployment` 模板的 Helm。
- `helm/values.yaml` 的 Service 端口是 `8000`，`mcpPort: 8001`。`helm/templates/service.yaml` 把 MCP 的 `targetPort` 写成 `8001`。
- `.env.example` 有 `DATA_AGENT_MCP_SSE_PORT=8001`。`app/config.py` 中 `MCP_SSE_PORT` 默认 `8001`。
- 仓库正文没有 Ubuntu1、Ubuntu2、Tailscale 地址或 SSH 目标。`deploy-clues.md` 因此写成「未独立核到」。

### 运行证据

2026-12-04 20:52 +08 的只读结果：

- **现网 data-agent 在 Ubuntu2**（Ubuntu2 Tailscale 地址 / 内网地址略）。形式是用户级 systemd 单元 `data-agent.service`（active / running），工作目录 `<deploy-root>/data-agent`，用该目录的 `.venv` 启动 `uvicorn app.main:app`。
- 进程只绑定 `Ubuntu2 Tailscale 地址:8000`（不绑定 `127.0.0.1`）。从本机访问 `http://<ubuntu2-tailscale-ip>:8000/health` 返回 HTTP 200，`server: uvicorn`，正文 `{"status":"ok","version":"0.1.0"}`。
- 该检出 `git` 分支 `main`，`HEAD` 与当时仓内 clean HEAD 相同：`032134537a7d1955bba05639dd6077e796089120`。工作区当时有两个已跟踪修改：`app/cluster/session_manager.py`、`app/web/static/dashboard.js`。
- **Ubuntu1**（Ubuntu1 Tailscale 地址 / 内网地址略）上，对应部署目录 `<deploy-root>/data-agent`、`data-agent-run.sh`、`data-agent.env` 都不存在；`8000` 与 `8001` 没有监听；没有 `data-agent.service`。
- **Ubuntu2 的 `0.0.0.0:8001` 已被其他非 data-agent 进程占用**。访问 `http://<ubuntu2-tailscale-ip>:8001/health` 返回 HTML（非 data-agent JSON 响应），确认 8001 不属于 data-agent。
- 两台 `docker ps` 都成功，容器名和镜像里没有 `data-agent`、`data_analysis` 或 `ghcr.io/magele758/data_analysis`。现网进程不是这份 GHCR 镜像。

### 仍未核实项

- 两台的系统级 systemd（不带 `--user`）有没有同名单元：未核实。
- `systemctl --user is-enabled data-agent.service` 与 `loginctl enable-linger`：未核实。单元文件里有 `WantedBy=default.target`，当前状态是 active/running；开机是否仍会拉起，未核实。
- Ubuntu1 上指定部署目录之外是否还有别的 data-agent 检出：未核实。已核实的是该路径不存在，且 `8000`/`8001` 无监听、进程命令行无 `data-agent` 路径。
- Ubuntu2 上 `git status --short` 当时看到两个已跟踪修改。被忽略的未跟踪文件（`git status --ignored`）未核实。这两个文件相对 `0321345` 的 diff 内容未读，因此行为是否偏离该提交：未核实。
- `data-agent.env` 的取值未读。`DATA_AGENT_REQUIRE_AUTH` 只确认名字存在。除 `/health` 返回 200 以外，其它路由是否要认证：未核实。
- 没有在这两台机器上执行 `kubectl` 或 `helm list`。集群里是否另有一份部署：未核实。
- 没有读 systemd 运行日志内容。
- data-agent 进程的启动时长（etime）当时未采集：未核实。
- MCP SSE 是否被打进同一个 `app.main:app`：端口上只看到 data-agent 的 `8000`。环境变量名清单里没有 `DATA_AGENT_MCP_SSE_PORT`。SSE 是否在进程内关闭，未再读代码路径，记为未核实；可以核实的是它没有占住 `8001`。

## 2. Ubuntu1 实测只读核验记录

| 项 | 结果 |
|---|---|
| SSH | 通过别名 `ubuntu1` 连接成功（非 root 运行用户，具备 docker 组） |
| 地址 | 存在 `tailscale0` 地址与内网网卡地址（具体 IP 略），与本机 SSH 配置一致 |
| 时间 | `2026-12-04T20:52:01+08:00` |
| `docker ps -a` | 成功。没有名称或镜像匹配 `data-agent` / `data_analysis` / `ghcr.io/magele758/data_analysis`。其它容器不展开 |
| 进程 | `ps` 过滤未发现命令行包含 `data-agent` 路径的进程；其它无关端口进程不在 `8000`/`8001`，未展开 |
| `ss -tlnp` 的 `:8000\|:8001` | 空。没有可核对的监听进程 |
| 本机回环健康检查 | `curl http://127.0.0.1:8000/health`：连接被拒绝 |
| `systemctl --user list-units` | 退出码 0。按 `data[-_]\|analys\|mcp` 过滤后无行 |
| `systemctl --user cat data-agent.service` | `No files found for data-agent.service.` |
| 路径 | 上级工作目录存在；`data-agent`、`data-agent-run.sh`、`data-agent.env` 均不存在 |
| 启动脚本 / 变量名 | 文件不存在，记为缺失，不是未核实 |
| `git -C <deploy-root>/data-agent` | 目录不存在（log 与 status 相同） |

Ubuntu1 上这次指定检查没有 data-agent 运行实例。

## 3. Ubuntu2 实测只读核验记录

| 项 | 结果 |
|---|---|
| SSH | 通过别名 `ubuntu2` 连接成功（非 root 运行用户，具备 docker 组） |
| 地址 | 存在 `tailscale0` 地址与内网网卡地址（具体 IP 略），与 SSH 别名及健康检查目标一致 |
| 时间 | `2026-12-04T20:52:01+08:00` |

### 进程

`ps` 命中与 data-agent 直接相关的运行进程：

- `<deploy-root>/data-agent/.venv/bin/python3 <deploy-root>/data-agent/.venv/bin/uvicorn app.main:app --host <ubuntu2-tailscale-ip> --port 8000`，工作目录为 `<deploy-root>/data-agent`。
- 另见历史启动命令痕迹包含 `data-agent-run.sh`（同条命令中的无关项目片段不收录）。
- 同机另有独立的用户级其他 MCP 服务进程复用该 `.venv` 解释器，但它不是 `app.main:app`。

### 端口归属

`ss -tlnp`：

- `<ubuntu2-tailscale-ip>:8000` LISTEN：`uvicorn`，cwd 与命令行均属于 `<deploy-root>/data-agent`。
- `0.0.0.0:8001` LISTEN：其他非 data-agent Python 服务（工作目录不在 data-agent 目录下，非本服务）。

由于监听地址是 Tailscale 地址而非回环地址，在 Ubuntu2 同机执行 `curl http://127.0.0.1:8000/health` 会返回连接被拒绝，这与 `ss` 观察一致。

### /health

在发起 SSH 的本机上探测：

- `curl -sS --max-time 5 -D - http://<ubuntu2-tailscale-ip>:8000/health`：`HTTP/1.1 200 OK`，`server: uvicorn`，`content-type: application/json`，`content-length: 33`，正文 `{"status":"ok","version":"0.1.0"}`。时间 `Fri, 04 Dec 2026 12:52:00 GMT`。
- 同一次对 `http://<ubuntu2-tailscale-ip>:8001/health`：`HTTP/1.1 200 OK`，`content-type: text/html`，正文为 HTML，确认不是 data-agent 的 JSON 接口。

### systemd user unit

`systemctl --user list-units --type=service --all --no-pager` 中与本服务相关的单元：

- `data-agent.service`：loaded，active，running，描述 `Data Agent REST service`
- 同机还存在其他独立用户级服务及日志轮转单元（与 data-agent REST 主进程区分）。

`systemctl --user cat data-agent.service`（已脱敏路径，原文不含 `Environment=` / `EnvironmentFile=` 取值）：

```ini
# ~/.config/systemd/user/data-agent.service
[Unit]
Description=Data Agent REST service
After=network-online.target

[Service]
WorkingDirectory=<deploy-root>/data-agent
ExecStart=<deploy-root>/data-agent-run.sh
Restart=always
RestartSec=3
UMask=0077
StandardOutput=append:<deploy-root>/logs/data-agent-systemd.log
StandardError=inherit

[Install]
WantedBy=default.target
```

### 启动脚本与环境变量名

部署路径、启动脚本与环境文件均存在；`data-agent.env` 权限 `600`，`data-agent-run.sh` 权限 `755`。

启动脚本不含任何密钥或 token（路径已脱敏为占位符）：

```bash
#!/bin/bash
set -euo pipefail
cd <deploy-root>/data-agent
set -a
. <deploy-root>/data-agent.env
set +a
exec .venv/bin/uvicorn app.main:app --host "$DATA_AGENT_HOST" --port "$DATA_AGENT_PORT"
```

实际监听地址来自进程参数 `--host <ubuntu2-tailscale-ip> --port 8000`，未直接读取 `.env` 等号右侧取值。

环境文件中以行首 `NAME=` 声明的变量名清单（不含值）：

- `DATA_AGENT_HOST`
- `DATA_AGENT_PORT`
- `DATA_AGENT_REQUIRE_AUTH`
- `DATA_AGENT_DUCKDB_MEMORY_LIMIT`
- `DATA_AGENT_CORS_ALLOW_ORIGINS`
- `DATA_AGENT_LOG_LEVEL`

上述正则仅覆盖行首 `NAME=`，注释、`export ` 前缀和续行未纳入。名单里没有 `DATA_AGENT_MCP_SSE_PORT`，也没有 `DATA_AGENT_API_KEYS`。

### git HEAD 与未提交改动（2026-12-04 探测快照）

```text
main
032134537a7d1955bba05639dd6077e796089120
0321345 Merge pull request #43 from magele758/docs/gtm-readme-llms
2b7ee7d docs(gtm): upgrade README conversion first-screen and add llms.txt
b763c26 Merge pull request #42 from magele758/codex/kinetic-ontology
```

当时 `git status --short`：

- `M app/cluster/session_manager.py`
- `M app/web/static/dashboard.js`

### docker

`docker ps -a` 成功。没有容器名或镜像是 `data-agent`、`data_analysis` 或 `ghcr.io/magele758/data_analysis`。现网 data-agent 是上面的 user systemd + `.venv` 进程，不是容器。

## 4. 与 clean HEAD、deploy-clues.md 的差异，以及对 13.1 Wave 2 的直接约束

### 和 `0321345` 的关系

当时 Ubuntu2 检出的 `HEAD` 等于仓内 clean HEAD `032134537a7d1955bba05639dd6077e796089120`，分支是 `main`，工作区存在上述两处未提交修改（diff 未读）。

`deploy-clues.md` 写的是「未独立核到」主机，因为它只读了仓库、没有 SSH。这一轮补上了运行证据：服务在 Ubuntu2，不在 Ubuntu1 的对应路径和 `8000`/`8001` 上。仓内「文档没有主机名」仍然成立，并没有被改写。

文档形态和现网形态并列如下：

| 主题 | 仓内 `0321345` / deploy-clues | 2026-12-04 运行态 |
|---|---|---|
| 跑在哪 | 不能定位到 Ubuntu1 或 Ubuntu2 | `ubuntu2`（Tailscale 地址略）；`ubuntu1` 对应路径无此服务 |
| 发布物 | GHCR `ghcr.io/magele758/data_analysis`，`docker run -p 8000:8000` | 用户级 systemd + 检出内 `.venv` 的 uvicorn。两台 docker 列表都没有该镜像 |
| 监听 | Dockerfile / 文档为 `0.0.0.0:8000`，健康检查打 `127.0.0.1:8000/health` | 只绑定 Ubuntu2 Tailscale 地址 `:8000`。同机 `127.0.0.1:8000` 连接被拒绝；Tailscale 地址上的 `/health` 为 200 |
| 8001 | Helm `mcpPort` 与 `DATA_AGENT_MCP_SSE_PORT` 默认 8001 | data-agent 未占用 8001。Ubuntu2 的 `0.0.0.0:8001` 已被其他非 data-agent 服务占用 |
| 副本 | Helm `replicaCount` 一类多副本 + `DATA_SESSION_ID` cookie | 看到 1 个 `app.main:app` uvicorn。内存会话是否跨进程，未在这台单进程上出现第二副本 |
| 预览端口 | `.claude/launch.json` 写过 `localhost:8010` | 这次端口过滤只查了 8000/8001，8010 未核实 |

最近提交说明也与当时现网一致到 `0321345`：`Merge pull request #43 ... docs/gtm-readme-llms`。

### Wave 2 部署 / 端口规划的直接约束

1. **不要把 Ubuntu2 的 8001 规划成 data-agent 的 MCP SSE 端口。** 该端口已由其他非 data-agent 进程监听（返回 HTML）。Helm 与 `.env.example` 里的 8001 不能原样落到这台机器。Wave 2 要给 MCP SSE 换一个未被占用的端口，或继续复用已经在服务的 `8000`（如挂载到同进程 `/mcp`）。
2. **健康检查和客户端地址使用 Ubuntu2 Tailscale 地址 `:8000/health`，而不是 `127.0.0.1:8000`。** 进程绑定在 Tailscale 地址上，同机 `127.0.0.1:8000` 连不上。文档里的 `0.0.0.0:8000` / `localhost:8000` 与现网不一致。
3. **现网不是 GHCR 容器。** Wave 2 若要改成 `docker run` 或 Helm，需先处理已经占用 `:8000` 的 user unit，避免两个进程抢同一地址（单元配置了 `Restart=always`）。
4. **替换或拉取代码前，先核对并妥善处理当时工作区的两处未提交文件：** `app/cluster/session_manager.py`、`app/web/static/dashboard.js`。
5. **Ubuntu1 不是当前 data-agent 的落点。** 把服务迁到 Ubuntu1 属于新增落点而非原地升级。Ubuntu1 的 `8000`/`8001` 在本次 `ss` 中空闲；全盘是否另有检出未核实。
6. **不要用操作系统 hostname 做调度键。** 两台机器 hostname 相同，须使用 SSH 别名（`ubuntu1` / `ubuntu2`）或各自 Tailscale 地址区分。
7. **多副本和 cookie 亲和还停留在文档。** 现网是单进程。在没有共享会话存储的情况下，按 Helm 把 `replicaCount` 提到大于 1，会和「会话在进程内存里」的仓内约束冲突。
8. **环境文件行首只检出 6 个变量名，且没有 MCP 端口名。** Wave 2 若依赖 `DATA_AGENT_MCP_SSE_PORT` 或 API key 变量，需在部署时单独确认文件内容；本次按只读脱敏原则未读取取值。`/health` 未携带认证材料时返回 200，仅说明健康检查路径可访问。
