# ATR ↔ DSH 边界（PM #5484 · 定稿 2026-11-12）

- 状态：**APPROVED（2026-11-12）** — 三项裁决均按最佳实践取推荐项，由编排者定稿
- 上游：#5345（opencode → dsh-tui 迁移 EPIC）、#5350（P4 工作体系接线）
- 下游：#5483（dsh backend 对基）、#5485 / #5486 / #5487、#5501（对照指标）、#5502–#5505

## 裁决记录（2026-11-12）

用户原话：**"要我审的3点都按照最佳实践来做"** → 授权编排者按最佳实践取推荐项。

| 编号 | 裁决 | 结论 | 被否方案与被否理由 |
|---|---|---|---|
| ⑤ 规则注入 | **ATR 模板收敛为"只渲染卡字段"**，人格/方法论归 DSH preset | 采纳 | — |
| D2-② 终局形态 | **变体 A：ATR 保留"执行编排 + 验收门"** | 采纳 | 变体 B（收缩为 PM 桥+验收器）被否：会丢掉 reviewer 不可跳过与"未审阅提交阻断"这两条唯一防线，而它们正是 #4479 的事故面 |
| D2-新 派发接管 | **不允许 DSH 自动化接管 ATR 派发**；它只做"无需验收的周期任务" | 采纳 | 允许方案被否：DSH 投递是 at-least-once，而 ATR 队列 `task_uuid` 每次入队随机（`bridge.py:3208`）→ 同卡双跑 |

> 记录原则：先定判据、再取结论；被否方案留档，避免半年后重新讨论同一问题。

---

## 0. 三条判据：什么算"边界定清楚了"

一项归属合格，必须同时满足：

1. **唯一归属**：有且只有一个归属方，不存在"两边都能做"。
2. **负向声明**：明确写出**对端不做什么**（只写"我做什么"不算定边界）。
3. **切换时机**：写明在 P4 / P5 / P6 哪一步生效，避免"永久过渡态"。

---

## 1. 心智模型：三道门，三层

| 层 | 回答的问题 | 归属 | 典型证据 |
|---|---|---|---|
| **执行安全门** | 这条命令/这次写入**能不能做** | DSH（sandbox / approval / guard） | 审批记录、沙箱拒绝日志 |
| **交付质量门** | 这次交付**做得对不对、有没有证据** | ATR（runner/reviewer/AC/no-change 门控） | summary/state/events、测试 exit code |
| **状态真相门** | 这件事**算不算完成** | PM（状态词表 + commit 钩子 + 依赖） | tasks.status、`#T-<id>` 提交、notes |

> 三者不可互相替代：DSH 放行 ≠ 交付合格；ATR 判绿 ≠ PM 已认账；PM 置 done ≠ 过程可控（#4479 即此）。
> **禁止把"PM 已 done"当作"过程已验证"**——这是 #4479 事故的唯一根因形状。

---

## 2. 七项归属表（定稿）

| # | 项 | 归属方 | 对端**不**做什么（负向声明） | 切换时机 |
|---|---|---|---|---|
| ① | **卡生成**（卡契约、依赖、预算/体积信号、AC 渲染） | **PM**（`project_management`） | ATR 不生成卡、不改卡契约字段、不替 PM 判依赖；DSH 不参与卡生成 | 现状即生效 |
| ② | **派发 / 调度** | **PM 队列**为唯一排产真相；触发由**单一调度器**承担（§3） | ATR 不自建第二套排产（不主动拉"未入队"的卡）；DSH 自动化不得与 ATR timer 同管同一批卡 | P4 定触发方式 → P5 验证 → P6 收口 |
| ③ | **执行（worker/reviewer 轮）** | **ATR**（轮次、fix list、重派发） | DSH 不驱动轮次、不判轮次成败；ATR 只通过 preset 借用 DSH 的 agent 能力，不承担 persona/工具面 | P4 起生效 |
| ④ | **门禁 / 验收** | **ATR**=交付质量门（AC、证据门控、reviewer 不可跳过）；**DSH**=执行安全门；**PM**=状态词表 | ATR 不实现权限/沙箱；DSH 不判"是否可交付"；PM 不判技术正确性 | ATR 侧随 P4；DSH 侧已具备 |
| ⑤ | **规则注入**（AGENTS / persona / 角色提示） | **DSH**（`~/.dsh/AGENTS.md`、preset persona、skills） | **ATR 不再承载 persona**：`src/loop_kit/defaults/*_prompt.txt` 收敛为"只渲染卡字段（goal / in_scope / constraints / AC）"，不写角色人格、不写工作方法论 | P4（#5350 步骤 2–3） |
| ⑥ | **PM 状态回写** | **PM**（commit 钩子 + 状态词表；单写者原则） | ATR 不直接写 PM 状态（只产出提交 + 证据供钩子消费）；DSH 不写 PM | 现状即生效；P4 补兜底 #5505 |
| ⑦ | **失败对账** | 分层：**ATR** 对账「run 终局 vs 工作树/产物」；**PM** 对账「任务状态 vs 提交/证据」 | ATR 不改 PM 状态来"修正"对账结果（只告警 + 出证据）；PM 不推断进程级事实 | P4 出 ATR 侧 reconcile；P5 联通 |

### ⑤ 的落地细则（唯一要求 ATR"删东西"的一条）

| 现在在 ATR | 搬迁去向 | ATR 保留 |
|---|---|---|
| `defaults/*_writer.md` 里的角色人格、方法论、工作纪律 | DSH preset persona / `~/.dsh/AGENTS.md` | 无 |
| 卡约束渲染（in_scope / constraints / AC / output_format） | — | **保留**（这是卡数据的投影，不是人格） |
| 模板里的 diff 纪律、commit-first 顺序 | 拆分：**纪律**归 DSH，**卡的 AC/产物契约**留 ATR | 产物契约部分 |

> 判据：**"换个 agent 来干，这段还该一样吗？"** 该一样的 → 卡字段投影（留 ATR）；随 agent 走的 → persona（去 DSH）。

---

## 3. `auto-dispatcher.timer` 去留

### 现状（实测 2026-11-11/12）
- `auto-dispatcher.timer` → `auto-dispatcher.service`，**每 5 分钟**一次；`WorkingDirectory=/home/gw/opt/project_management`；`ExecStart=…/scripts/auto_task_dispatcher.py`。
- 队列空时空转，日志持续 `Cleaned up orphan lock file from PID …`（`.loop/logs/orchestrator.log`）。
- 派发键 `task_uuid = T-<task_id>-<随机8位>`，`loop_dir = _LOOP_RUNS_DIR / task_uuid`（`bridge.py:3208-3209`）→ 每次派发独立 loop_dir。
- 领取点唯一：`UPDATE auto_task_queue SET status='running' WHERE id=? AND status='queued'`（`bridge.py:1206`）。

### 决策
| 阶段 | 做法 |
|---|---|
| **P4（现在）** | **保留** timer，但只做两件事：① 拉 `queued` 且无 `running` 的卡；② 巡检卡死 run 并告警。**不加新功能** |
| **P5 → P6** | 切**事件驱动**（卡入 `queued` 即派发一次），timer 降级为 **30 分钟兜底巡检** |
| **彻底下线条件（三条同时满足）** | ① #5483 dsh 通道可用；② `task_id` 级幂等闸落地（#5511）；③ #5501 双轨数据证明无回归 |

被否方案：**S-移交 DSH**（用 DSH rrule 触发派发）——at-least-once + 随机 `task_uuid` = 同卡双跑，见 §4。

---

## 4. DSH 自动化任务的定位

### 它是什么（据 `@deepseek-ai/dsh-schedule` 0.2.2 随包文档）
- 本质：**定时指令投递**——按 rrule 把一段 prompt 投进 Session 收件箱；`target` ∈ `this_session` / `new_once`（建一次复用）/ `new`（每次新建，带保存的 cwd + preset）。
- 只保证**投递**（有投递回执）；执行结果需去接收对话里看。
- 重启保留；**投递时宿主必须在跑**；停摆后只补最近一次错过的发生时点；崩溃可能重复投递。
- 无验收门、无状态机、无 PM 回写。

### 定位（写死）
| 用它 | 不用它 |
|---|---|
| 提醒类（"每天 9:00 检查部署状态"） | **需要 reviewer 审过**的工程改动 |
| 周期巡检（跑健康检查并汇报） | 需要 AC 逐条判定的任务 |
| 定时重跑固定 prompt（日报、文献监测） | 需要 PM 状态回写/对账的任务 |
| 兜底巡检 ATR 卡死 run（**只告警不派发**） | **直接派发 PM 卡**（已在 §裁决记录 中否掉） |

### 残留风险与对策
DSH 投递 at-least-once + ATR `task_uuid` 每次随机 → 重复投递会开**两条并行 run**。
即便已禁止 DSH 接管派发，该风险仍来自「人工重复点击 / 脚本重试 / 队列重放」→ 由 **#5511（`task_id` 级幂等闸）** 兜住。

---

## 5. 三条不变式

- **I1 单写者**：同一张卡同一时刻只有一侧在执行；PM 队列的 `UPDATE … WHERE status='queued'` 是唯一领取点。
- **I2 单调度**：同一批卡的触发方永远只有一个；主体不同时接管。
- **I3 单真相源**：PM `tasks.status` 是唯一状态真相；ATR/DSH 的结论都是**证据**，不直接改状态。

---

## 6. 后续动作（本卡定稿后）

| 动作 | 归属 | 说明 |
|---|---|---|
| `#5511` 幂等闸 | ATR | `task_id` 级单飞 + 派发幂等键（不依赖随机 `task_uuid`）+ 重复投递检测告警 |
| ⑤ 模板收敛 | ATR（P4） | `defaults/*_prompt.txt` 去人格化，persona 入 preset；需回归模板渲染测试 |
| timer 两件事化 | PM bridge | 现在就可以改（只拉 queued 且无 running） |
| 事件驱动派发 | PM bridge | P5 前置 |
| 本表与 #5345/#5350/#5351 互链 | PM | 定稿后写入 |

---

## 7. 验收对照

- [x] 七项归属表（§2，含负向声明与切换时机）
- [x] timer 去留三方案 + 推荐 + 退役条件（§3）
- [x] DSH 自动化定位与风险（§4）
- [x] 三项 D2 裁决 + 被否方案留档（裁决记录）
- [x] 落 docs 定稿（本文件）
- [x] 互链 #5345 / #5350 / #5351（2026-11-12 由 pm-coordinator 写入）
- [x] 用户确认（2026-11-12「按最佳实践来做」）