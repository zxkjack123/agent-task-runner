> **⚠️ pilot 期结论已过期（2026-11-12 归档）**：本文记录的是 ATR ↔ DSH 迁移试点期间的观测，不代表当前状态。当前唯一事实源见 [`docs/dsh-integration-current.md`](dsh-integration-current.md)。

# ATR ↔ dsh 构建兼容矩阵（PM #5503）

- 日期：2026-11-13
- **现行口径**：本文件保留为首版叙述；pin 声明面、启动自检语义与**现行兼容矩阵**以 [`docs/dsh-build-compatibility.md`](dsh-build-compatibility.md) 为准（2026-11-26 起两者若冲突，以该文件为准）。
- 目的：ATR 的 dsh 通道（`--worker-backend dsh` / `--reviewer-backend dsh`）按**某个** dsh 构建的行为实现，而 profile boot、事件流形态、session 存储路径在构建之间会**静默**不同。本文件记录「哪个 ATR 版本对哪个 dsh 构建做过真实验证」，以及 ATR 侧的 pin 与自检入口。
- 相关：`docs/atr-dsh-boundary.md`（边界定稿）、`docs/dsh-full-chain-verification.md`（2026-09-05 全链路证据）、`docs/dsh-pilot-report.md`（试点报告）

## 1. ATR 侧的两条声明面

| 面 | 位置 | 取值 |
|---|---|---|
| target dsh build | `RunConfig.dsh_target_build`（`src/loop_kit/_core.py`）。配置键 `dsh_target_build`。env `LOOP_DSH_TARGET_BUILD`。覆盖 env `ATR_DSH_EXPECTED_BUILD`（优先级最高，供验收/CI 故意制造不一致） | 版本字符串（必须是 `dsh --version` 的**完整原样**输出，允许前缀 `v`）**或** install-tree 路径（该目录下必须包含实际 dsh 可执行文件） |
| profile | 自检打印，env `ATR_DSH_PROFILE` > `DSH_PROFILE` > 默认 `headless`（即 `_build_dsh_command` 的 `--profile headless`） | 字符串 |

- 默认值：`0.2.2-rc.1`，理由见 `DEFAULT_DSH_TARGET_BUILD` 注释：它是参考机上 `dsh` CLI 当前实际解析到的发布构建（2026-11-13 实测），不是"最新构建"。
- 版本比较是**精确匹配**，不做前缀/子串模糊匹配：近似命中正是本 pin 要防的静默漂移。写 `0.2.2-rc.2-local` 而实际是 `0.2.2-rc.2-local.fe53a98` 会判 MISMATCH，需写全。
- 检查入口：

```bash
.venv/bin/python -m loop_kit check-dsh          # 打印实际构建 / target / profile
ATR_DSH_EXPECTED_BUILD=0.0.0-other .venv/bin/python -m loop_kit check-dsh   # 制造不一致
```

| 结果 | stdout `status:` | stderr | 退出码 |
|---|---|---|---|
| 一致 | `MATCH` | （空） | `0` |
| 不一致 | `MISMATCH` | `WARNING: dsh build mismatch — ...` | `8`（`EXIT_DSH_BUILD_MISMATCH`） |
| 无法探测实际构建 | `UNKNOWN` | `WARNING: cannot determine the actual dsh build — ...` | `9`（`EXIT_DSH_BUILD_UNKNOWN`） |

"无法探测"不当作匹配：拿不到实际构建时同样非零退出，不允许"静默通过"。

> 注意：`check-dsh` 打印的 `sdk:` 行是 in-process 派发路径实际用的 Python SDK（`deepseek-harness-sdk`）版本，**仅作关联诊断**，不参与 target 比较：它与 dsh CLI 产品分开版本号。是否把 SDK 也纳入 pin，见 §5 遗留。

## 2. 兼容矩阵

判定口径（本表唯一口径）：

- **✅ 已验证** = 有一次真实 dispatch（worker + reviewer 至少各 1 次真实 API 调用，且轮次有终局），证据可指到 log / state / summary 原文。
- **⚠️ 仅探测** = 只跑过 `dsh --version` / 安装树读取等**探测**，没有真实 dispatch。
- **❌ 未验证** = 既无 dispatch 证据也无探测记录。

| ATR 版本 | dsh 构建 | profile | 验证方式 | 日期 | 结论 |
|---|---|---|---|---|---|
| 0.6.1 | Python SDK 0.1.2rc1（PyPI）+ runtime-bin 0.1.2rc1（in-process，**未安装 dsh CLI**） | 未传 profile（SDK 路径） | 真实 dispatch：worker + reviewer 各 1 次，`Reviewer decision: approve` → `APPROVED at round 1`。证据链见 `docs/dsh-full-chain-verification.md`（含 `Auto-dispatch done: role=worker backend=dsh attempts=1`、外层 commit 回退 `committed -> a6d8264f`、`Verification: PASS (exit=0)`） | 2026-09-05 | ✅ 已验证（本表唯一有真实 dispatch 证据的行） |
| 0.8.1（工作树，PM #5503） | CLI `0.2.2-rc.1`（`/home/gw/.nvm/versions/node/v24.18.0/bin/dsh` → `lib/node_modules/@deepseek-ai/dsh/lib/bin.js`） | `headless`（默认）/ 实测机为 `dsh-web-tui-022rc2local-fe53a98`（`DSH_PROFILE`） | ⚠️ 仅探测：`python -m loop_kit check-dsh` → `actual_build: 0.2.2-rc.1 [cli ...]`、`status: MATCH`。**没有**真实 dispatch | 2026-11-13 | ⚠️ 仅探测（pin 基线，不是"已验证可用"） |
| 0.8.1（工作树，PM #5503） | `0.2.2-rc.2-local.*`（源码构建，本机 `/home/gw/opt/dsh/versions/` 下 8 个。`fe53a98` 安装树的 `@deepseek-ai/dsh` 版本为 `0.2.2-rc.2-local.fe53a98`） | 本机 GUI 会话跑 `dsh-web-tui-022rc2local-fe53a98` | ❌ 未验证：ATR 未在该构建上做过 dispatch，也没做过 CLI 探测（本机 PATH 上的 `dsh` 仍解析到 rc.1）。该版本字符串取自安装树 manifest，非 `dsh --version` 实测输出 | 2026-11-13 | ❌ 未验证 |
| 0.8.1（工作树，L0 取证） | CLI `0.2.2-rc.1`（PATH 上的 `dsh`），**SDK 路径不可用**（`deepseek_harness` 未安装 → 走新增的 CLI 回退 `_dsh_sdk_available()`） | `headless`（`_build_dsh_command` 硬编码） | 真实 dispatch（scratch 仓 `/tmp/l0-dsh-dispatch`，任务 T-L0-DISPATCH）：worker 1 轮改 `NOTES.md` → 外层 commit 回退 `committed -> ea3b318d` → reviewer 1 轮 `decision: approve` → `APPROVED at round 1`、`summary.json exit_code: 0`、`files_changed: ["NOTES.md"]`。证据副本：`/home/gw/opt/agent-task-runner/.dsh/l0-dispatch-evidence/loop-final/{state,summary,review_report}.json` | 2026-11-16 | ✅ 已验证（**仅 CLI 回退路径**。SDK 路径在本机仍不可跑） |

> 2026-11-16 补记（L0 取证时发现）：`dsh` backend 一直把 `_run_dsh_sdk_dispatch` 注册为 `run_fn`，因此 CLI 分支在机上是**死代码**：SDK 未安装时每一轮都以 `deepseek-harness-sdk not installed` 失败，而装好的 `dsh` CLI 从未被调用。同时 SDK 路径**绕过 profile**（不带 preset / skills / MCP），与本项目的 dsh 用法相悖。L0 增加 `_dsh_sdk_available()` 门：SDK 可导入时行为不变，不可导入时回退 CLI `--profile headless`，并在回退时打一行日志。上表第 5 行即该回退路径的首次真实取证。

本机现状补充（2026-11-13 实测，供复核）：

- `shutil.which("dsh")` → `/home/gw/.nvm/versions/node/v24.18.0/bin/dsh`（`dsh --version` → `0.2.2-rc.1`）。
- `/home/gw/bin/dsh` 是一个 shim（强制 `DEEPSEEK_BASE_URL` 走 Anthropic 端点），当前 shell 的 PATH 中**不**优先。它被调坏时 `check-dsh` 会退到读取安装树 manifest，而不是报"未知"。
- 仓内 `.venv` **未安装** `deepseek-harness-sdk`（`check-dsh` 的 `sdk:` 行打印 `not installed`），所以当前工作树**不可能**跑 in-process dsh dispatch。2026-09-05 的证据来自当时试点 venv 里装的 `0.1.2rc1`。

## 3. 怎么新增一行（判定纪律）

1. 先在目标构建上真跑一次 `check-dsh`，把 `target_build` / `actual_build` / `profile` 三行原文贴进证据。
2. 再做**真实 dispatch**（至少 worker + reviewer 各 1 次，轮次有终局），保存 `.loop/logs/` 相关行 + `state.json` 终局 + `summary.json`。
3. 只有拿到第 2 步证据，才能把该行写成 ✅。只有探测证据写 ⚠️。两者都没有不许出现在表里（宁可不写）。
4. 只填真实做过的日期，不写"计划验证"。

**不要把试点报告里没验证的构建写成已验证**：这正是本卡要修的病。

## 4. 已知不覆盖范围

- 本矩阵**不**覆盖 dsh 的 profile 内部插件组合（`cordis.patch.yml` / persona / skills）差异。同一构建不同 profile 仍可能行为不同。
- 不覆盖 session 存储路径迁移（`DSH_SESSION_ROOT` 注入 vs CLI 默认）。
- 不覆盖多轮 / lane 并行模式的 dsh 真机验证（2026-09-05 那次是 serial 单轮）。

## 5. 遗留（本卡未做，需另开卡）

1. **dispatch 启动时是否强制自检**：本卡只提供可运行入口 `check-dsh`，没有把它接进 `run` 的启动链。理由见 `result.md`：in-process SDK 派发并不调用 `dsh` CLI，把 CLI 版本检查塞进每次 dispatch 会在 SDK-only 环境里制造误报。是否按 `--worker-backend dsh` 条件触发，待裁决。
   - **2026-11-26 已落地**：启动自检已实现（banner 无条件打印；漂移时按 `run` 是否选择 dsh 通道决定是否中止），入口为 `--dsh-selfcheck` / `--expect`，语义与退出码见 [`docs/dsh-build-compatibility.md`](dsh-build-compatibility.md) §2。
2. **SDK 版本是否单独 pin**：`deepseek-harness-sdk` 与 dsh CLI 版本号独立演进。当前只打印不比较。
3. **rc.2-local 的真实 dispatch 验证**：需要一个装了 `deepseek-harness-sdk` 的 venv / 一个切到该构建的 CLI，再做一次全链路，才能把第 3 行从 ❌ 变 ⚠️/✅。
4. **`tool_guard` / approval 插件面**：dsh 构建差异对沙箱、审批行为的影响未纳入本矩阵（见 `docs/dsh-sandbox-assessment.md`）。
