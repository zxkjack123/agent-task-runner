# ATR ↔ dsh 构建兼容矩阵（PM #5503）

- 日期：2026-11-26（首版 2026-11-13，本次补启动自检与真实现状复核）
- 权威口径：[`docs/dsh-compat.md`](dsh-compat.md) 是同一 pin 的历史叙述版；**本文件是 pin 的可机检说明 + 兼容矩阵**。两份若冲突，以本文件的矩阵列与判定口径为准。pin 声明在代码里只有一处字面量（`loop_kit._core.DEFAULT_DSH_TARGET_BUILD` / `DEFAULT_DSH_PROBE_PATH`），本文件只解释、不另立取值。
- 目的：ATR 的 dsh 通道（`--worker-backend dsh` / `--reviewer-backend dsh`）按**某个** dsh 构建的行为实现，而 profile boot、事件流形态、session 存储路径在构建之间会**静默**不同。本文件记录「哪个 ATR 版本对哪个 dsh 构建**真实做过** dispatch 验证」，以及 ATR 侧的 pin 声明面与自检入口。

## pin 声明面（单一真源）

| 面 | 位置 | 取值 |
|---|---|---|
| target dsh build | `loop_kit.dispatch.DSH_TARGET_BUILD`（字面量在 `loop_kit._core.DEFAULT_DSH_TARGET_BUILD`，dispatch 只导出，不复制） | `0.2.2-rc.1` |
| 只读探针路径 | `loop_kit.dispatch.DSH_PROBE_PATH`（字面量在 `DEFAULT_DSH_PROBE_PATH`） | `/home/gw/bin/dsh` |
| pinned profile | `loop_kit.dispatch.DSH_PINNED_PROFILE`（= `DEFAULT_DSH_CLI_PROFILE`，即 CLI 回退的 `--profile headless`） | `headless` |
| 漂移告警文本 | `DSH_VERSION_MISMATCH_MARKER` | `dsh version mismatch` |

- 覆盖链（高→低）：`ATR_DSH_EXPECTED_BUILD` > `LOOP_DSH_TARGET_BUILD` > `.loop/config.{yaml,json}` 的 `dsh_target_build` > 常量。
- 探针覆盖：`ATR_DSH_CLI_PATH` 指定其它可执行文件；未设置且 `/home/gw/bin/dsh` 不存在时回退 PATH 查找（CI / 其它主机）。
- 紧急降级：`ATR_DSH_ALLOW_BUILD_DRIFT=1` 保留打印与告警，但不中止进程。仅用于「已知漂移且愿意承担」的临时场景，默认**不**设置。
- 套件/嵌入开关：`ATR_DSH_SKIP_STARTUP_BANNER=1` 只关掉「进程启动 banner + 它的硬门」，不改 `--dsh-selfcheck` / `check-dsh` / dsh 通道拒绝的行为。`tests/conftest.py` 用它让套件不受本机 dsh 版本影响（否则漂移机器上任何 `main()` 断言都会变红）；`tests/test_dsh_build_pin.py` 反过来删掉它来测 banner，并有一条测试确认「关 banner 不能关掉显式检查」。
- 版本比较是**精确匹配**（允许 `v` 前缀），不做前缀/子串模糊匹配：近似命中正是这个 pin 要防的静默漂移。写 `0.2.2-rc.2-local` 而实际是 `0.2.2-rc.2-local.fe53a98` 会判 MISMATCH，必须写全。

## 启动自检与退出码

进程启动即打印（**无条件**，不是只在失败时打印），`stream` 见下表：

```
dsh selfcheck (PM #5503)
  dsh_version:   0.2.2-rc.3 [cli via /home/gw/bin/dsh]
  dsh_profile:   headless [default]
  target_build:  0.2.2-rc.1 [default]
  pinned_profile: headless
  status:        MISMATCH          # MATCH / MISMATCH / UNKNOWN
  detail:        target '0.2.2-rc.1' != actual '0.2.2-rc.3'
```

| 入口 | 行为 | 退出码 |
|---|---|---|
| 任意子命令启动 | 打印上面的 banner；漂移时 stderr 追加含 `dsh version mismatch` 的 `WARNING:` | 不改变该子命令自身的退出码（例外见下行） |
| `run` 且 worker/reviewer backend 为 `dsh` | banner + stderr 告警 + `ERROR: refusing to run the dsh channel ...`，**不进入派发** | `8`（构建漂移）/ `9`（实际构建不可探测） |
| `--dsh-selfcheck`（无 `--expect`） | 打印 banner；host 构建/profile 与本 pin 比对 | `0` 一致 / `8` 漂移 / `9` 不可探测 |
| `--dsh-selfcheck --expect <ver>` | **pin 断言**：核对本 checkout 的 pin 声明是否等于 `<ver>`；host 漂移仍打印 MISMATCH 并在 stderr 告警，但**不改退出码** | `0` 断言成立 / `8` 断言不成立 |
| `loop check-dsh`（旧入口，保留） | 与 `--dsh-selfcheck` 无 `--expect` 同义（含 `sdk:` 诊断行） | `0/8/9` |

机检例（AC 用）：

```bash
python3 src/loop_kit/dispatch.py --dsh-selfcheck --expect 0.2.2-rc.1   # -> 0：pin 断言成立
python3 src/loop_kit/dispatch.py --dsh-selfcheck                      # -> 8：本机实际构建已漂移
python3 src/loop_kit/dispatch.py --dsh-selfcheck --expect 0.2.2-rc.9   # -> 8：断言与 pin 不符
```

**为什么 `--expect` 断言 pin 而不是断言 host**：同一句命令行要在「本机（已漂移到 rc.3）」和「回滚到 rc.1 的机器」上都能作机检。若 `--expect` 直接比 host，本机会永远红，检查器就只能被写成 `|| true`（等于没有门）。因此两个问题拆开：`--expect` 问「pin 是多少」，无 `--expect` 问「本机能不能用」。

**为什么硬中止只限定在 dsh 通道**：卡同时要求「不一致必须非 0 退出」与「保持向后兼容」。若对**所有**命令无条件硬退出，本机会连 `loop status` / `loop health` / codex 后端一起不可用，破坏后者。故取最小侵入：打印与告警无条件，硬中止限定在「即将使用 dsh 通道」的路径与显式自检入口。

- banner 在 `status --json` / `--outcome-only` 这类机器可读输出时改走 stderr，避免污染 JSON。

## 兼容矩阵

判定口径（本表唯一口径）：

- **✅ 已验证** = 有一次**真实** dispatch（worker + reviewer 至少各 1 次真实 API 调用，且轮次有终局），证据可指到 log / state / summary 原文。
- **⚠️ 仅探测** = 只跑过 `dsh --version` / 安装树读取等探测，没有真实 dispatch。
- **❌ 未验证** = 既无 dispatch 证据也无探测记录。

| ATR 版本 | dsh 构建 | 是否真实做过 dispatch 验证 | 证据 | 日期 |
|---|---|---|---|---|
| 0.6.1 | Python SDK 0.1.2rc1（PyPI）+ runtime-bin 0.1.2rc1（in-process，未安装 dsh CLI） | ✅ 已验证 | worker + reviewer 各 1 次真实调用，`Reviewer decision: approve` → `APPROVED at round 1`；证据链见 [`docs/dsh-full-chain-verification.md`](dsh-full-chain-verification.md) | 2026-09-05 |
| 0.8.1 | CLI `0.2.2-rc.1`（当时 PATH 解析到 nvm 下的 `dsh`） | ✅ 已验证（仅 CLI 回退路径） | L0 取证：scratch 仓 worker 1 轮改 `NOTES.md` → 外层 commit 回退 → reviewer `approve` → `APPROVED at round 1`、`exit_code: 0`；证据副本 `.dsh/l0-dispatch-evidence/loop-final/` | 2026-11-16 |
| 0.8.1（工作树） | `0.2.2-rc.1` | ⚠️ 仅探测 | `check-dsh` → `actual_build: 0.2.2-rc.1`、`status: MATCH`（上是同一 build 的一次 dispatch，但那次是 0.6.1 树） | 2026-11-13 |
| 0.8.1（工作树） | `0.2.2-rc.2-local.fe53a98`（源码构建 `0.2.2-rc.2-local.*`） | ❌ 未验证 | 仅从安装树 manifest 读到版本串，**没有**用该构建跑过 dispatch，也没有作为 CLI 探测过 | 2026-11-13 |
| 0.8.1（工作树，当前） | CLI `0.2.2-rc.3`（`/home/gw/bin/dsh` → `~/.local/bin/dsh` 薄壳） | ❌ 未验证 | 只跑过 `--dsh-selfcheck` 探测：`actual_build: 0.2.2-rc.3`、`status: MISMATCH`。**未**做过 dispatch | 2026-11-26 |

本机现状（2026-11-26 实测，供复核）：

- 本机 CLI（pin 时的参考构建）为 **0.2.2-rc.1**；仓内 checkout 与 GUI 用的是 **0.2.2-rc.2-local**（`0.2.2-rc.2-local.fe53a98`）。两者不是同一构建，pin 只覆盖前者。
- 2026-11-26 复核时 `/home/gw/bin/dsh --version` 已返回 **0.2.2-rc.3**（shim 在 2026-11-22 改造为转发 `~/.local/bin/dsh` 版本薄壳），即 pin 与现场**已漂移**；上表最后一行因此是 ❌ 未验证，而非「支持 rc.3」。
- 因此在本机直接跑 `run --worker-backend dsh` 会按上文「启动自检与退出码」被门拦下（exit 8）；这是**预期行为**，不是故障。要放行须先补一次 rc.3 的真实 dispatch 并把上表对应行升级，或显式设置 `ATR_DSH_ALLOW_BUILD_DRIFT=1`（临时、留痕）。

## 怎么新增一行（判定纪律）

1. 先在目标构建上跑 `--dsh-selfcheck`，把 `dsh_version` / `dsh_profile` / `target_build` / `status` 四行原文贴进证据。
2. 再做**真实 dispatch**（worker + reviewer 各 1 次，轮次有终局），保存 `.loop/logs/` 关键行 + `state.json` 终局 + `summary.json`。
3. 只有拿到第 2 步证据，该行才能写 ✅；只有第 1 步证据写 ⚠️；两者皆无写 ❌ 未验证或干脆不写。
4. 只填真实做过的日期，不写「计划验证」。

**不要把只探测过、或只跑过别的 tree 的构建写成已验证** —— 这正是本卡要修的病。

## 已知不覆盖范围

- 不覆盖 dsh profile 内部插件组合（`cordis.patch.yml` / persona / skills）差异：同一构建不同 profile 仍可能行为不同，本表只钉 `headless`。
- 不覆盖 session 存储路径迁移（`DSH_SESSION_ROOT` 注入 vs CLI 默认）。
- 不覆盖多轮 / lane 并行模式的 dsh 真机验证（2026-09-05 与 2026-11-16 两次都是 serial 单轮）。
- `sdk:` 行（`deepseek-harness-sdk`）仅作关联诊断，不参与 pin 比较：它与 dsh CLI 产品独立版本号。

## 遗留（本卡未做）

1. **rc.3 与 rc.2-local 的真实 dispatch 验证**：需各做一次全链路才能把上表对应行从 ❌ 升级。
2. **SDK 版本是否单独 pin**：当前只打印不比较；if in-process 路径重新启用，需要独立 pin。
3. **`tool_guard` / approval 插件面**：dsh 构建差异对沙箱、审批行为的影响未纳入本矩阵（见 [`docs/dsh-sandbox-assessment.md`](dsh-sandbox-assessment.md)）。
