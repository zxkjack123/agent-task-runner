# ATR ↔ DSH 当前集成事实源

核查日期：2026-12-08。本文取代 `docs/dsh-*.md` 历史文档作为当前入口事实源；旧文档降级为历史证据，保留正文，不再把其试点结论当作当前状态。代码仍是派发行为的依据；本文不改变代码中的构建 pin 或权限策略。

## 当前派发通道

- SDK 可用性门是 [`_dsh_sdk_available()`](../src/loop_kit/_core.py#L3531-L3549)：用 `importlib.util.find_spec("deepseek_harness")` 判断 SDK 能否导入，不以 CLI 是否安装代替 SDK 判定。
- 派发分流在 [`_core.py:5320–5336`](../src/loop_kit/_core.py#L5320-L5336)：只有 `run_fn` 存在且 SDK 门通过才激活 DSH SDK 路径；SDK 不可导入时记录 CLI 回退信息。
- CLI 命令由 [`_build_dsh_command()`](../src/loop_kit/_core.py#L3362-L3411) 构造，其中 [`_core.py:3401`](../src/loop_kit/_core.py#L3401) 明确为 `cmd = [exe, "--profile", "headless"]`，即 `dsh --profile headless`，不是 SDK-only 通道。
- 本次在 ATR 仓运行 `.venv/bin/python -c 'import importlib.util; print("deepseek_harness_available=", importlib.util.find_spec("deepseek_harness") is not None)'`，输出 `deepseek_harness_available= False`。因此本机该解释器没有可导入的 SDK，但不能据此断言 DSH 通道不可用；CLI 回退与下述真实闭环记录是相反证据。这是本机快照，不代表其他环境，也未证明 SDK 与 CLI 的所有能力等价。

## 当前真实闭环证据

2026-12-08 的两张真实卡均由自动队列进入 ATR，完成 worker → reviewer → 终局回写，`outcome=approved`。出处是 PM `pm_task_get(task_id=6135)` 与 `pm_task_get(task_id=6371)` 的原始 notes（含 ATR-START、ATR-DONE 以及当日端到端验收记录），不是本次重新执行任务。

| 任务 | 原始记录中的可核验锚点 | 状态 |
|---|---|---|
| T-6135：修复测试硬编码 PID | queue_id=287；worker commit `cd4818f7a22e940f33fff775b0e2dad6738e51a9`；工作区 `/home/gw/opt/project_management`；审查决策 approve | PM done；闭环 approved |
| T-6371：收敛 `_dead_pid` 文档字符串承诺 | queue_id=288；worker commit `6fa0c8ecfa64b397e61c2aaab3801fc39561408a`；同一工作区；审查决策 approve；loop rounds=1、exit_code=0 | PM done；闭环 approved |

范围说明：实证样本数为 2 张任务（来源为上述两个独立 PM 记录；量纲为任务数，数量级为个位数），只支持“通道已在真实任务中跑通”，不推出所有任务成功或生产成功率。SDK 缺失与 CLI 通道可用并不矛盾。

## 历史文档索引

以下说明来自各文件标题与结论段。按活引用分级保留 7 份、迁移 5 份，总数 12 份（量纲为文件数；7+5=12）。原地保留不表示历史结论仍有效，仅避免破坏源码、测试或其他文档的既有引用。

### 原地保留：`docs/`

| 文档 | 历史记录内容 |
|---|---|
| [`docs/dsh-build-compatibility.md`](dsh-build-compatibility.md) | 构建 pin、启动自检语义与历次兼容矩阵；保留既有报错和测试引用。 |
| [`docs/dsh-compat.md`](dsh-compat.md) | 早期构建兼容叙述及后续复验记录；保留环境检查报错路径。 |
| [`docs/dsh-pilot-probe.md`](dsh-pilot-probe.md) | SDK 试点环境、API 漂移与安装探针记录。 |
| [`docs/dsh-pilot-report.md`](dsh-pilot-report.md) | Headless Backend 早期试点指标及条件性失败结论。 |
| [`docs/dsh-backend-permission-mapping.md`](dsh-backend-permission-mapping.md) | SDK backend 权限差距与映射记录；归档的 guard 计划仍提及它。 |
| [`docs/dsh-full-chain-verification.md`](dsh-full-chain-verification.md) | SDK、沙箱与外层 commit 回退首次全链路收敛证据。 |
| [`docs/dsh-sandbox-assessment.md`](dsh-sandbox-assessment.md) | landlock 本机可用性与 sandbox 插件启用方式评估。 |

### 已迁移：`docs/archive/`

| 文档 | 历史记录内容 |
|---|---|
| [`docs/archive/dsh-guard-approval-plan.md`](archive/dsh-guard-approval-plan.md) | guard/approval 最小实现备选方案及权限差距处置计划。 |
| [`docs/archive/dsh-loop-run-verification.md`](archive/dsh-loop-run-verification.md) | 完整 loop run 执行通道通过、lane git 集成受阻的复验。 |
| [`docs/archive/dsh-multi-round-lane-verification.md`](archive/dsh-multi-round-lane-verification.md) | 并行 lane 收敛及未实际触发多轮循环的真机记录。 |
| [`docs/archive/dsh-sandbox-verification.md`](archive/dsh-sandbox-verification.md) | sandbox patches、宿主 userns 与沙箱负向验证记录。 |
| [`docs/archive/dsh-vs-opencode-latency-benchmark.md`](archive/dsh-vs-opencode-latency-benchmark.md) | 同任务 DSH 与 opencode 时延对照及其不可直接横比的限制。 |

横幅中的归档日期沿用 PM #5484 的验收口径；本次整理发生在核查日期。归档不追写历史正文、不重新解释历史观测。索引覆盖的历史文件名可以继续出现在新路径中，验收禁止的是迁移文件的旧路径活链接。
