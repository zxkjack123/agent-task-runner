# ATR ↔ DSH 当前集成事实源

核查日期：2026-12-08（round 2 增补真实 dispatch 四要素）。本文取代 `docs/dsh-*.md` 历史文档作为当前入口事实源；旧文档降级为历史证据，保留正文，不再把其试点结论当作当前状态。代码仍是派发行为的依据；本文不改变代码中的构建 pin 或权限策略。

## 选型结论（D2，2026-12-08）

原始卡 T-5483 要求先由用户裁决 D2（方案① `dsh headless` 子进程/ACP vs 方案② in-process SDK 升级），卡内不得自选。裁决结果记录在 PM #5483 notes「关闭依据（2026-12-08）」：本卡按「子进程路线可用」达成关闭，SDK 路径实测另需新卡。本文只复述该记录，不新增选择。

- **选定：方案① —— `dsh --profile headless` 子进程路线。** 理由：①本机 `.venv` 不可导入 `deepseek_harness`（`find_spec` → None），CLI 子进程是当前唯一真实跑通的路径；②该路径在 2026-12-08 的两张真实卡上完成 worker → reviewer → 终局回写（见下节），并自带工作区 `.env` 守卫与项目 profile（presets/skills/MCP 挂载）；③不需要把平台绑定的 SDK runtime binary 装进 `.venv`。
- **未采用（本轮不选）：方案② —— in-process SDK 升级。** 理由：①本机 SDK 未安装，SDK 路径从未真实运行，没有可用性证据；②SDK 路径绕过项目 profile 与工作区 `.env` 守卫，与 ATR 使用 dsh 的目的相悖；③成本更高（平台 runtime binary + 版本对齐）。该方案未被永久否决——`pyproject.toml` 的 `[project.optional-dependencies].dsh` 保留为将来另立卡验证的入口；「已声明可选依赖」不等于「已验证」。
- **明确未验证项**：CLI 与 SDK 两条路线能力是否等价，无证据；按 PM #5483 关闭依据，SDK 路径实测另需新卡，不并入本项「已完成」。

## 事件解析与 resume 对齐（2026-12-08）

- 事件解析：`_dsh_parse_event()` 解析 `dsh --json` 的 0.2.x NDJSON 事件（`session` / `text` / `thinking` / `final` / `status` / `error`），不再把整行 JSON 当作 `Message`；非 JSON 的启动器噪声保留纯文本回退。
- resume：首轮从 NDJSON 的 `session` / `final` 行回读 session id（`_extract_dsh_session_id`），下一轮以 `--session-id <id>` 重放；不预分配 id，因为 headless 拒绝未持久化的 id（`session "<id>" does not exist`）。

## 当前派发通道

- SDK 可用性门是 [`_dsh_sdk_available()`](../src/loop_kit/_core.py#L3531-L3549)：用 `importlib.util.find_spec("deepseek_harness")` 判断 SDK 能否导入，不以 CLI 是否安装代替 SDK 判定。
- 派发分流在 [`_core.py:5320–5336`](../src/loop_kit/_core.py#L5320-L5336)：只有 `run_fn` 存在且 SDK 门通过才激活 DSH SDK 路径；SDK 不可导入时记录 CLI 回退信息。
- CLI 命令由 [`_build_dsh_command()`](../src/loop_kit/_core.py#L3362-L3411) 构造，其中 [`_core.py:3401`](../src/loop_kit/_core.py#L3401) 明确为 `cmd = [exe, "--profile", "headless"]`，即 `dsh --profile headless`，不是 SDK-only 通道。
- 本次在 ATR 仓运行 `.venv/bin/python -c 'import importlib.util; print("deepseek_harness_available=", importlib.util.find_spec("deepseek_harness") is not None)'`，输出 `deepseek_harness_available= False`。因此本机该解释器没有可导入的 SDK，但不能据此断言 DSH 通道不可用；CLI 回退与下述真实闭环记录是相反证据。这是本机快照，不代表其他环境，也未证明 SDK 与 CLI 的所有能力等价。

## 当前真实闭环证据

### 沙箱外真实 dispatch 探针（2026-12-08，PM 队列）

以下四项要素取自 PM 自动队列在宿主上实际跑过的两张卡（非本次补写、非模拟），两条命令都来自 `_build_dsh_command` 的生产 CLI 路线。ATR 把命令、exit code、session 与完整 NDJSON 输出写进同一份 dispatch 日志，该日志就是可读 transcript。

| 要素 | Worker（T-6371） | Reviewer（T-6371） |
|---|---|---|
| 完整命令 | `/home/gw/.local/bin/dsh --profile headless --patch /home/gw/.dsh/atr/worker.patch.yml --json --add-dir /home/gw/opt/project_management/data/loop_runs/T-6371-b6c11f7a -`，prompt（31,549 字符）走 stdin | 同形命令，`--patch /home/gw/.dsh/atr/reviewer.patch.yml` |
| exit code | 0 | 0 |
| 输出形态 | 114 行 NDJSON（调度日志共 135 行）/ 65,562 B：`session`×1、`status`×44、`thinking`×19、`tool_call`×24、`tool_result`×24、`text`×1、`final`×1；首行 `session` 带 id `session-62fcc450-f1be-4a4c-a65c-1dd28b23104a`；`final.reason.kind=completed`，`final.text` 以“T-6371 完成…”开头 | 45 行 NDJSON / 30,935 B：`session`×1、`status`×22、`text`×3、`tool_call`×9、`tool_result`×9、`final`×1；同样以 `session` 起、`final` 止；`session-95a9b083-a9fa-461a-b8e8-c88a26465f97` |
| 耗时 | 99 s（04:50:00Z → 04:51:39Z） | 63 s（04:51:40Z → 04:52:43Z） |
| transcript | `/home/gw/opt/project_management/data/loop_runs/T-6371-b6c11f7a/logs/worker_dispatch.log` | `/home/gw/opt/project_management/data/loop_runs/T-6371-b6c11f7a/logs/reviewer_dispatch.log` |

同一 run 的 `logs/feed.jsonl` 另存 `dispatch_complete` 事件，可交叉核对上述 `returncode=0`、`stdout_len`、`session_id`，以及 `dispatch_start`→`dispatch_complete` 的时间戳。

### 生产命令实时探针（2026-12-08，rc=0）

为确认生产构造函数本身可跑，直接调用 `_build_dsh_command("/home/gw/bin/dsh", prompt)` 并执行其返回值。注意：本机 coding sandbox 内 `~/.dsh` 只读，dsh 的 profile boot 会因 EROFS 失败；本次把 `DSH_HOME` 指到可写副本、仍从真实工作区读取 provider 凭据完成。该重定向不等同宿主默认环境，因此不作为“沙箱外验收”的替代，只作为生产 argv 与解析链的实时证据。

- 命令：`['/home/gw/bin/dsh', '--profile', 'headless', '--json', '-']`，prompt 经 stdin。
- exit code：0；耗时 2,520 ms；stdout 642 B。
- 输出形态：8 行 NDJSON，依次为 `session` / `status(turn_start)` / `status(step_start)` / `thinking` / `text="pong"` / `status(step_end, usage)` / `status(turn_end, completed)` / `final(text="pong")`；`_extract_dsh_session_id()` 读回 `session-309520b6-b9d8-4a1b-864d-05bd0488732d`。
- transcript：`/home/gw/opt/project_management/data/loop_runs/T-5483-f71d5414/probe3.out`（随本轮 run 保留，未入库）；原文见下。

```json
{"type":"session","sessionId":"session-309520b6-b9d8-4a1b-864d-05bd0488732d","cwd":"/home/gw/opt/project_management"}
{"type":"status","phase":"turn_start","turn":1}
{"type":"status","phase":"step_start","turn":1,"step":1}
{"type":"thinking","text":""}
{"type":"text","text":"pong"}
{"type":"status","phase":"step_end","turn":1,"step":1,"usage":{"inputTokens":223,"outputTokens":3,"cacheReadTokens":9344,"cacheWriteTokens":0,"totalTokens":9570}}
{"type":"status","phase":"turn_end","turn":1,"reason":{"kind":"completed"}}
{"type":"final","sessionId":"session-309520b6-b9d8-4a1b-864d-05bd0488732d","reason":{"kind":"completed"},"text":"pong"}
```

总体结论来自两张真实卡（T-6135、T-6371）：均由自动队列进入 ATR，完成 worker → reviewer → 终局回写，`outcome=approved`。出处是 PM `pm_task_get(task_id=6135)` 与 `pm_task_get(task_id=6371)` 的原始 notes（含 ATR-START、ATR-DONE 以及当日端到端验收记录），不是本次重新执行任务。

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
