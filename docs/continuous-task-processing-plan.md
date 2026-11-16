# 后台持续处理 PM 任务的方案（草案 v0.1）

- 状态：草案。待用户裁决 §6 的 4 项，尚未登记 PM 卡。
- 日期：2026-11-15（CST）。
- 上游依据：`docs/atr-dsh-boundary.md`（PM #5484 定稿，七项归属）、`docs/dsh-compat.md`（PM #5503，构建 pin）。
- 目标：PM 里已有 1000 条以上任务，还会继续产生，并且需要支持多层子任务拆分。后台要有常驻会话持续处理这些任务。

---

## 1. 现状实测

以下每条都给了复现命令，没有一条来自印象。

| 环节 | 实测现状 | 证据 |
|---|---|---|
| 触发器 | 用户级 timer `auto-dispatcher.timer` 每 5 分钟一次，在跑 | `systemctl --user list-timers` |
| ATR 常驻单元 | `agent-task-runner.timer` 每 5 分钟拉起 service，每次都空转退出 | `journalctl --user -u agent-task-runner.service -n 5` 输出 `Idle: no task card at .../.loop/task_card.json` |
| 真实派发通道 | PM 侧 `bridge.dispatch_atr` 写卡到 `~/opt/project_management/data/loop_runs/<task_uuid>/`，再拉起 ATR 子进程 | `src/auto_task/bridge.py:1364`；`_LOOP_RUNS_DIR` 见 `bridge.py:41` |
| 最后一次真实派发 | 2026-10-16，已静默 30 天 | `ls -lat ~/opt/project_management/data/loop_runs` 最新目录为 T-4495 |
| 队列历史成败 | done 54 条、failed 26 条、partial_success 22 条、cancelled 21 条，成功率约 53% | `sqlite3 data/pm.sqlite "select status,count(*) from auto_task_queue group by 1"` |
| 最近 36 条 | done 4 条、partial 9 条、failed 19 条、cancelled 4 条，扣除 cancelled 后成功率约 16% | 同上，加 `where id>200` |
| 失败主因 | `PRECONDITION-FAILED`（未指定 workspace 且项目无 git 工作位置）、`single_round_failed`、`orphan after 3 retries` | `auto_task_queue.error` 最近 12 行 |
| 并发度 | 代码默认 1（`src/auto_task/bridge.py:117`），但**生产实际是 4**：`auto-dispatcher.service` 里 `Environment="ATR_MAX_CONCURRENT=4"` | `systemctl --user cat auto-dispatcher.service`。2026-11-16 复核更正，初稿按代码默认写成 1 是错的 |
| 默认执行引擎 | worker 与 reviewer 都是 codex，不是 dsh | `RunConfig().worker_backend` 返回 `codex` |
| dsh 通道成熟度 | `check-dsh` 报 MATCH，但 pin 在 rc.1。真实 dispatch 证据只有 2026-09-05 一次。rc.2 行标 ❌ 未验证。仓内 `.venv` 未装 `deepseek-harness-sdk` | `docs/dsh-compat.md` §2，`.venv/bin/python -m loop_kit check-dsh` |

## 2. 五个硬缺口

排序依据是"是否直接挡住你的目标"。

### G1 队列里没有真实工作量

按状态 todo 与 doing、排除已删除计数，在办任务 **1258** 条。其中带 `auto` 标签的 **73** 条。通过 `should_enqueue_task` 谓词的只有 **4** 条。

原因不是策略太严，而是 `auto` 这个标签已被邮件与微信同步占用。73 条里 69 条命中 `_AUTO_EXCLUSION_TAGS`。含 `email` 的 67 条，含 `wechat` 的 2 条，其中 29 条同时带 `duplicate-of-*`，命中 `blocked` 的 0 条。

结论：今天的 PM 到 ATR 契约里，没有任何字段表达"这条请自动做"。

### G2 没有子任务树

`tasks.parent_heading_line` 全为 NULL。`tasks.level` 全为空。这两个字段由旧 md 迁移留下，从未被使用。

`auto_task_queue.parent_queue_id` 只用于重试记账，不表达任务父子关系。

结论：你要的多层细分，目前**在数据模型里无处落地**。

### G3 无人值守的 dsh 通道打不通

三条阻塞并存。

1. `dsh headless` 在 `~/opt/project_management` 目录下直接启动失败。该仓 `.env` 第 62 行（改动前第 60 行）设了 `DEEPSEEK_BASE_URL`，launcher 拒绝 boot，报 `only the launching environment may set ...`。而 ATR 派发正是把 cwd 设成任务工作目录（`_core.py:4337` 传入 `cwd=str(actual_cwd)`）。现状下 dsh 后端在任何 PM 项目里都必然崩溃。
2. 14 个 profile（含 `headless`）的 `cordis.patch.yml` 里都搜不到 answerer 或 auto-approve 配置，命令 `grep -rin "answerer\|approveAll" ~/.dsh/profiles/*/cordis.patch.yml` 无命中。网页会话的审批依赖 UI 应答器，headless 没有 UI。**此条为推断**，依据是运行时口径"无应答器则 fail-closed"，需要在 L0 用探针实测确认。
3. 本机 GUI 跑 rc.2-local，PATH 上的 `dsh` 是 rc.1，ATR pin 在 rc.1。三条版本线并存，而 `docs/dsh-compat.md` 只有一行 ✅。

### G4 失败率高（瓶颈不是并发）

生产并发是 4（systemd 单元设定），同一 workspace 仍互斥。1258 条在办任务按约 53% 的成功率推进，近期样本只有约 16%，仍是追不上增长速度的量级。真正的问题不是槽位不够，而是**队列里没有可派的卡**（见 G1），以及失败后不留痕（`PRECONDITION-FAILED` 直接失败，不生成补料任务）。

### G5 没有分解者

`planner_plan_runs` 表只有 3 行，形同未用。没有任何组件把一条大任务拆成带验收标准的叶子任务。

## 3. 方案

设计原则：沿用 PM #5484 的三道门。DSH 管执行安全，ATR 管交付质量，PM 管状态真相。只在缺口处加组件，不推翻既有裁决，除非 §6 明确要改。

施工分四层，另有一层明确不做。

### L0 地基（已执行完毕 2026-11-16）

执行结果与设计时的差异一并记在这里，避免半年后重读时以为方案说的是另一回事。

| 动作 | 实际做法 | 验收证据 |
|---|---|---|
| 派发信号 | 计划写的是"`autonomous` 取代 `auto`"，**执行时改为别名**：`_AUTO_SIGNAL_TAGS = {"autonomous", "auto"}`。理由：`auto` 是 MCP 工具文档写明的契约（`mcp_server` 帮助文本 `添加 tags=["auto"] 可交给 agent-task-runner 自动执行`），且有 3 处调用点按它入队；直接取代会打断既有契约。渠道区分本来就由 `_AUTO_EXCLUSION_TAGS` 负责 | PM 仓 `tests/test_auto_task_eligibility.py`（新增 `autonomous` 允许 + `email,autonomous` 拒绝）、`test_atr_inv2_gate.py`（改用 `autonomous`），`109 passed` |
| `.env` 阻塞 | 计划写的是"派发时用干净 env"，**实际做法是源头修**：PM 仓 `.env` 第 62 行（改动前第 60 行）的 `DEEPSEEK_BASE_URL` 注释掉（取值等于平台默认 `https://api.deepseek.com/v1`，行为无损），备份 `.env.bak-l0-20261115-233355`。同时 ATR 侧加**事前守卫** `_assert_dsh_env_layer`，遇到同类项目 `.env` 直接 `PermanentDispatchError` 并给出解法 | 修前 `dsh headless` 在 PM 仓报 `sets "DEEPSEEK_BASE_URL"`；修后同一命令越过 .env 层（仅剩本会话沙箱的 EROFS）。守卫单测 8 条 |
| 真实 dispatch | **发现新的死代码**：`dsh` backend 把 SDK 路径注册为 `run_fn`，CLI 分支实际不可达；本机装的是 CLI、没装 SDK，所以每轮都以 `deepseek-harness-sdk not installed` 失败。加 `_dsh_sdk_available()` 门，SDK 不在时回退 CLI `--profile headless` | 首次真实 CLI dispatch：worker 1 轮改文件 → 外层 commit → reviewer `approve` → `APPROVED at round 1`，`exit_code: 0`。证据 `~/opt/agent-task-runner/.dsh/l0-dispatch-evidence/loop-final/`，已写入 `docs/dsh-compat.md` §2 第 5 行（**仅 CLI 回退路径**） |
| 空转 timer | 已停：`systemctl --user disable --now agent-task-runner.timer` | `is-enabled` → `disabled`，`is-active` → `inactive`，`list-timers` 里已无该单元。回滚：`systemctl --user enable --now agent-task-runner.timer` |

L0 验收时另发现并已修复的缺口（卡 5621）：`l0-verifier` 的对抗性变异显示，两个新助手函数有单测，但**调用点没被钉住**——删掉回退门或删掉派发点守卫，843 条测试全绿。`tests/test_dsh_dispatch_wiring.py` 补了 4 条派发级测试；复跑同一变异，M3 由"全绿"变为 3 条红、M4 由"全绿"变为 1 条红。

L0 仍未做、需在 L1 之前补的一条：**PM 侧把 `autonomous` 真正打到你关心的任务上**。谓词已就位，但库里目前 0 条任务带该标签，队列仍为空。这是产品动作，不是代码动作。

### L1 任务树（2 到 3 天）

给 `tasks` 加两个可空列：`parent_task_id` 与 `depth`。加列不重建表。动手前先跑 `scripts/auto_backup.py`，把备份路径记进交付证据。

加视图 `v_task_tree`。派生规则是：只有叶子任务可派发，父任务只能被展开。防环与深度上限（建议不超过 4 层）写进数据库层校验，不靠 agent 自觉。

验收三条：`select count(*) from v_task_tree where depth>3` 返回 0。构造自环时插入报错。父任务被入队时被拒绝并记账。

这一步是不可逆迁移，前置条件是备份证据已经存在。

### L2 分解者（3 到 5 天）

形态是一次性会话，不是常驻：`dsh headless "<packet>"`。preset 用 `project`，该 preset 挂 `mcp-project-management` 并带 fs 与 bash。cwd 设为 PM 仓。权限只到"写任务与子任务"，不执行代码改动。

输入是一张带 `autonomous` 标签的父任务，加上约束（预算、in_scope、验收标准模板）。输出是 3 到 7 条叶子子任务，每条带验收标准、workspace、依赖、effort。

硬门有三条。planner 输出必须过 schema，缺验收标准或缺 workspace 的子任务直接丢弃并记账。父任务不得被自动置 done。父任务完成与否只能由子任务状态派生。

预算：每次 tick 最多展开 N 张，每天最多 M 次 run，超限即停。这是 G4 的保险丝。

验收：喂 1 张真实卡，应产出 3 到 7 条全部过 schema 的子任务。再喂 1 张无 workspace 的卡，必须被拒绝，而不是静默回退——现在 12 条失败里有 5 条走的正是那条静默回退路径。

### L3 扇出执行与常驻监督（3 到 5 天）

并发**维持现状 4**（不要再往上加，无人复核是瓶颈）。同一 workspace 互斥保留。优先做幂等键与失败分流，而不是加槽位。

派发需要幂等键，即 PM #5511：按 `task_id` 单飞，不依赖随机 `task_uuid`。重复投递只告警，不双跑。

失败分流：`PRECONDITION-FAILED` 这一类不再重试，直接落 `blocked`，并生成一张"补 workspace 或补验收标准"的任务，交给人或 planner。

可选最后一环：常驻监督会话。用 dsh web 会话加 `dsh-schedule` 的 rrule，每 30 分钟投一段固定 prompt。只读队列健康度、发飞书卡片、提建议，不派发。这样不触发 PM #5484 §4 的否决条件。

### L4 明确不做

- 不让 DSH schedule 直接派发 PM 卡。投递语义是 at-least-once，配合随机 `task_uuid` 会开出两条并行 run。PM #5484 已否，结论未变。
- 不把并发拉到 4 以上。workspace 互斥、provider 限流、缺独立复核三者叠加，风险不可控。
- 不改 reviewer 的独立性设计。现在 worker 与 reviewer 同为 codex，流程独立但模型不独立，这是已知短板，另开卡处理。

## 4. 数字自检

| 数值 | 来源 | 量纲 | 自检 |
|---|---|---|---|
| 1258 条在办任务 | `select count(*) from tasks where status in ('todo','doing') and deleted_at is null` | 条 | 与 done 的 3467 条同阶，比值 0.36，合理 |
| 73 条到 4 条的漏斗 | `tags like '%auto%'` 加 `should_enqueue_task` 谓词逐条复算 | 条 | 69 条被排除，其中 67 条含 `email`，原因单一，可逐条核对 |
| 53% 与 16% 两个成功率 | `auto_task_queue` 全史 123 行，`id>200` 的 36 行 | 比率 | 16% 的分母扣掉 cancelled 后只有 32，**只能支撑"近期很差"，不能支撑趋势判断** |
| 918 条有 git 位置的卡 | join `project_locations` | 条 | **未校验 `.git` 是否存在**，是上限值，实值不超过 918 |
| 静默 30 天 | `ls -lat data/loop_runs`，最新目录为 2026-10-16 | 天 | 与 timer 每 5 分钟在跑并列，说明是"在跑但不干活"，不是"停了" |

退化检查：若 `autonomous` 标签一条都不打，L2 与 L3 应完全退化为今天的空转。这是预期行为，不是故障。

最敏感量：可派发卡数量，现在是 4。它变 10 倍时，L3 的并发与预算成为瓶颈。它保持个位数时，L1 与 L2 属于过度工程。

证伪方式：任何人跑 §1 的两条 sqlite 命令。若得到"通过谓词的 auto 卡远多于 4"，本诊断即被推翻。

## 5. 推进顺序与止损

P0 全部完成再动 L1。否则是在给一条打不通的管道扩口径。

每层结束必须有真实 dispatch 的终局证据，不接受"跑起来了"。

任一层两周内拿不出终局证据，回退该层，不往上叠。

## 6. 需要你裁决的 4 件事

1. 自动化的写入边界。哪些任务允许无人值守改仓库。建议先只放文档、测试、配置三类，源码类仍走人工 approve。
2. 成本上限。每天多少张卡、多少次 dsh run。这决定 `ATR_MAX_CONCURRENT` 与 planner tick 频率。
3. PM 生产库迁移授权。`parent_task_id` 与 `depth` 加列属不可逆操作，是否现在做。
4. 是否重开 PM #5484 的派发裁决。建议维持"DSH 不接管派发"。若要以 PM #5511 落地为前置重新评估，需另行裁决。