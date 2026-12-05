# 任务：data-agent Wave2 后续升级（分多个 PR）+ herdr-flow 验到干净

你在可见 Herdr 空间「data-agent 升级」里，工作目录是：
`/Users/penglei/developer/self-test-grounding/data-agent-wave2`
当前 HEAD 必须保持基于 `origin/main` = `70ed8d8d46c13ec9557ab2a91f640218c4f80cbd`（#44/#45/#46 已合入）。本 worktree 分支名 `feat/wave2-upgrades` 只是底座，不要把它当成一个 mega-PR 推上去。

## 先分析仓库，再自己调度 herdr-flow
1. 先读计划：`reports/hflow-13.1/wave2-design.md`（本地未跟踪副本，只读参考，**禁止把 reports/ 或 .venv 提交进任何 PR**）、以及同目录 `pilot-findings.md` / `deploy-runtime.md`。
2. 再核对代码现状（P0-A/P0-B 已在 main）。
3. **必须**用 herdr-flow（`hflow`）来实施与反复审计，直到 herdr-flow 无阻断项。不要跳过 herdr-flow。Skill：`~/.agents/skills/herdr-flow/SKILL.md`。`GIT_PAGER=cat`。

## 要做的升级（已批准；按计划拆成多个独立 PR，禁止一个大 PR）
对照 `wave2-design.md` §3：

### PR1 — P1-A 洞察升级（insight upgrades）
- `InsightDiscoverRequest.outlier_method` 含 mad；`outliers.py` mad 分支；`insight_engine` evidence_v2 + next_actions 请求模板；`discover_report` metric/time candidates + 排除疑似 id；契约/MCP/Skill/docs 同步。
- 硬验收：`tests/test_insight_discovery_v2.py` + `scripts/ci_gates.sh merge`。

### PR2 — P2 时间序列 / 岭回归 / 质量规则（可再拆成 2a/2b/2c 多个 PR，若更干净）
- P2-a timeseries：`order` fixed|auto、`gap_policy`、周频、MAPE None；测试 `test_timeseries_order_gap.py`
- P2-b ridge：`model_type=ridge`、RidgeCV、无 p 值；测试 `test_spss_ridge.py`
- P2-c quality：`in_set` / `regex`；测试 `test_quality_in_set_regex.py`
- 各自 merge 门禁。

### PR3 — P1-B 鉴权后把分析工具（MCP）挂到同一进程
- 前置：§2 策略 A 已在 main（#44 等）；`MCP_MOUNT_ENABLED` 默认 False；挂到 `/mcp`；ASGI Key 中间件；同会话共享；测试 `test_mcp_mount_shared_session.py`。
- 不碰 8001；不部署 Ubuntu2。

## 硬约束
- 从 `70ed8d8d` 起新分支（可用 git worktree / hflow 自建分支），不要混入主 checkout 上那 6 个未推送的 report-only commits。
- **不要** force-push main；**不要**自己 merge 进 main；**不要**部署 Ubuntu2；**不要**碰 we-mp-rss :8001 / Ubuntu1；**不要**碰 ppeng / #577 / ain。
- 开 GitHub PR 到 `magele758/data_analysis`，目标分支 main。
- herdr-flow audit 必须干净；有阻断就修到干净。
- 可见终端里跑；不要偷偷在隐藏 shell 里起 hflow。

## 成功时回报
每个 PR：分支名、完整 SHA、PR URL、herdr-flow run id 与 verdict、你实际跑过的测试命令与结果。还有剩余阻塞。

现在开始：先分析，再调度 herdr-flow 按 PR 推进到完成。
