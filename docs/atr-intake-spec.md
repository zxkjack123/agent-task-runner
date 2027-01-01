# ATR 派件规范

## 0 适用范围与版本

派件是 PM 任务经队列、确定性 preflight、ATR worker/reviewer 与验收命令，最终由 bridge 回写 PM 的全过程。
本文为内部接口规范，版本 **v1.0**，基准日期 **2026-12-03**。供 PM 历史卡改造、DSH 新任务登记及 ATR 接单交接使用。
本文不改变代码、不授权发送消息、修改生产库或启动任务。
判据优先级：**代码实现 > 本文档 > README**。文档与代码冲突时以代码为准，并须同步修文档。

### 证据索引与规范层级

以下简称均为带行号引用的文件身份。表内 `D:501<!-- anchor: {"text": "    \"\"\"派发前确定性登记质量门（#2919）。返回 None=通过，否则返回拦截原因。", "offset": 1, "width": 0} -->` 表示 D 文件第 476 行，不是估算位置。

| 简称 | 权威文件 |
|---|---|
| D | [auto_task_dispatcher.py](/home/gw/opt/project_management/scripts/auto_task_dispatcher.py)，确定性派发门与 workspace 解析 |
| B | [bridge.py](/home/gw/opt/project_management/src/auto_task/bridge.py)，入队、建卡提示、契约与结果回写 |
| V | [试点立项卡](/home/gw/opt/agent-task-runner/.dsh/value-cards/atr-trial-verdict-20261130.md)，本规范取证固定区间为 527–776（共 250 行），不随该卡后续追加而移动 |
| X | [ATR↔DSH 边界](/home/gw/opt/agent-task-runner/docs/atr-dsh-boundary.md)，七项归属表与不变式 |
| R | [README](/home/gw/opt/agent-task-runner/README.md)，较低优先级示例与说明 |
| W | [pm_write_tools.py](/home/gw/opt/project_management/src/feishu_tools/pm_write_tools.py)，另一条入队调用路径 |

- **硬门**：第 1 节的代码判定。未通过时拒绝、停放或延期，不等于 worker 已失败。
- **卡作者约束**：第 2 节来自 B:249–306<!-- anchor: {"text": "目标仓库真实文件（in_scope 的唯一依据）:", "offset": 0, "width": 57} --> 的建卡提示。并非每条都有确定性解析器，不得声称已全量机检。
- **提案**：接单登记与长期归档等尚未实现的协议显式标“未实现提案”。不得据此推断当前状态。
- 数值自检：30 的单位为 Python 字符数，1500 的单位为 glob 命中数，300 的单位为秒。分别为 10¹、10³、10² 量级，不是字节/文件大小/分钟（B:5062<!-- anchor: {"text": "    if len(notes.strip()) < 30:", "offset": 0, "width": 0} -->。D:635–653<!-- anchor: {"id": "def:_wide_scope_patterns", "offset": 0, "width": 18} -->。B:293<!-- anchor: {"text": "- expected_output **不要写裸计数**（`\"1 passed\"`、`\"52 passed\"` 一律不合格）：任务本身增删测试时数量必然变化，等值判定会把\"干对了\"判成失败。写法三选一——① `\"\"`（只看退出码，最稳）；② `\">=N <label>\"`（如 `\">=52 passed\"`，输出里存在 `<M> <label>` 且 M >= N 即通过，**计数类验收推荐这个**）；③ `\"re:<正则>\"`（需精确钉数时用，如 `\"re:^0 failed$\"`）。另可写与数量无关的不变式字面串，如 `\"OK-4-ANCHORS\"`；**禁止写 `<number> passed` 之类未替换占位符，也不要依赖 pytest 的 `\"0 failed\"`**（pytest 全过只输出 `\"14 passed\"`，不输出 `\"0 failed\"`）。timeout_sec 给整数秒（默认 300）。", "offset": 0, "width": 0} -->）。

## 1 闸门表（规范核心）

下表共 13 门。G1–G13 是本文索引，不替换源码 R1/R3/R4/R5/R6。
没有找到对应真实失败卡的门写“未核实”，不能为填表挪用别的事故。
拒因列区分错误文本、日志、静默 False 和排队状态。

| 门 ID | 判据（可判定的一句话） | 权威实现（文件:行号） | 拒因文本前缀 | 真实反例卡号 | 一步修法 |
|---|---|---|---|---|---|
| G1 入队资格 | tags 含 auto-run/auto/autonomous；blocked/auto-agent 一律排除，email/wechat 仅在有显式 auto-run 时允许。assignee 为空或为张小康/gw/zxkjack123。notes.strip() 长度≥30。status 为 todo/doing，五项同时成立 | B:5018–5066<!-- anchor: {"id": "assign:_AUTO_EXCLUSION_TAGS", "offset": 0, "width": 48} -->、5127<!-- anchor: {"text": "def _parse_tags(tags: Any) -> set[str]:", "offset": 0, "width": 0} --> | should_enqueue_task 返回 False，无统一拒因串 | 未核实资格拒绝的单卡 | 在 PM 校正资格。不可用删排除标签伪装需外发任务 |
| G2 卡契约 | 卡是对象，task_id/goal 为非空字符串。in_scope 若非 null 必须是字符串列表，非空条目须路径形态、无换行且≤512字符 | B:472<!-- anchor: {"id": "assign:_MAX_IN_SCOPE_PATTERN_LENGTH", "offset": 0, "width": 0} -->、484–547<!-- anchor: {"text": "def _is_path_shaped(pattern: str) -> bool:", "offset": 0, "width": 63} -->、5090–5093<!-- anchor: {"text": "    problems = validate_task_card_contract(task_card)", "offset": 0, "width": 3} --> | enqueue_task: refusing T-… — task card contract violation | T-2115（B:5023<!-- anchor: {"text": "# to agent-task-runner) and three call sites enqueue on it, so it stays. `autonomous` is an", "offset": 0, "width": 0} -->） | 将行为句移到 constraints，保留真实路径/glob |
| G3 workspace 声明（R1） | notes 含跨仓库/cross-repo 或项目外路径时，tasks.workspace 非空或 notes 有 workspace 指令 | D:72–118<!-- anchor: {"id": "def:_extract_repo_paths", "offset": 0, "width": 46} -->、488–525<!-- anchor: {"text": "def _task_workspace_column(conn: sqlite3.Connection, task_id: int) -> str:", "offset": 0, "width": 37} --> | preflight: 跨仓库任务缺少 workspace: 指令 | T-5347/T-5871，T-5485 为该修复试点背景（D:516–519<!-- anchor: {"text": "    # 判定口径对齐（2026-12-02，T-5485 试点实测）：`_resolve_project_dir` 把", "offset": 0, "width": 3} -->） | 填任务实际仓根的绝对路径到 tasks.workspace |
| G4 卡生成失败（R3） | constraints 不含“卡生成失败”或“fallback 卡未从 notes 解析” | D:527–533<!-- anchor: {"text": "    # 规则 3（2026-11-26，T-5477 实测）：卡生成失败/回落卡不得派发。", "offset": 0, "width": 6} --> | preflight: 卡生成失败（fallback/无 AC） | T-5477（D:527–528<!-- anchor: {"text": "    # 规则 3（2026-11-26，T-5477 实测）：卡生成失败/回落卡不得派发。", "offset": 0, "width": 1} -->） | 根据真实任务重写 AC 并重新建卡，而非仅删告警 |
| G5 scope 非空（R3） | 已加载卡的 in_scope 为真值，至少有一个实际改动目标 | D:529–535<!-- anchor: {"text": "    card = _load_queue_card(conn, task_id)", "offset": 0, "width": 6} --> | preflight: in_scope 为空 | T-5477 为 R3 背景，未证实单独触发空 scope | 列明产出与实现/测试文件 |
| G6 AC 路径（R4） | 正则提取到的 AC 路径均被 _scope_covers 判覆盖 | D:621–627<!-- anchor: {"text": "        missing = _ac_paths_outside_scope(card, repo_root)", "offset": 0, "width": 6} -->、670–768<!-- anchor: {"text": "_SCOPE_GLOB_RE = re.compile(r\"[*?\\[]\")", "offset": 1, "width": 98} --> | preflight: AC 引用的路径不在 in_scope 内 → | T-5347（V:558<!-- anchor: {"text": "**量化（拿队列里实际用过的卡逐条查磁盘）**：4479 的 in_scope **3/7 是幻觉路径**；5347 有 1 条是待新建测试（合法）；5356 的 **0/5 不存在**，它的失败是 worker 侧副作用。另：我先判「5871 4/4 不存在」是**我的脚本没展开 `~`，已撤回**。", "offset": 4, "width": 0} -->、658<!-- anchor: {"text": "**T-5347**（曾被 preflight 拒两次：先是 workspace，后是「AC 引用的路径不在 in_scope 内」）：", "offset": 0, "width": 0} -->） | 将确需修改/核验的路径补入 scope 或删除无关 AC |
| G7 测试/替代核验（R5） | 有代码改动目标时，scope 含测试，或 constraints 含“不得新建测试”/“不要新建测试”，或 constraints 中存在合格替代核验 | D:216–344<!-- anchor: {"id": "def:_r5_is_code_scope", "offset": 0, "width": 128} -->、356–404<!-- anchor: {"text": "    r\"\"\"核验命令点到的目标是否**落在任务仓里**且真实存在。", "offset": 1, "width": 48} -->、463–485<!-- anchor: {"text": "def _r5_verification_blocked_message(diag: dict) -> str:", "offset": 0, "width": 22} -->、591–609<!-- anchor: {"text": "        # 规则 5（2026-11-26，T-5503 实测）：代码改动类任务的 in_scope 不含 tests。", "offset": 0, "width": 18} -->，拒因 D:472<!-- anchor: {"text": "    lines = [\"preflight: 代码改动类任务的 in_scope 未包含 tests/，且约束里没有可执行的核验手段。\"]", "offset": 0, "width": 0} --> | preflight: 代码改动类任务的 in_scope 未包含 tests/ | T-5503、T-5915（D:589–606<!-- anchor: {"text": "        # T-5503 的 AC 要求写测试，in_scope 却没有 tests/*，worker 建了测试文件", "offset": 0, "width": 17} -->、314<!-- anchor: {"text": "    目标不存在还是死在缺退出判据（T-5915：脚本根本不在任务的仓里）。", "offset": 0, "width": 0} -->） | 补对应 tests 路径。仅确有理由时用禁令或仓内已存在的核验命令 |
| G8 glob 体积（R6） | 含 * 的每条模式在 PM_DISPATCH_ROOT（默认 PM 仓）展开命中数≤1500。代码不只检查 ** | 门本体 D:611–619<!-- anchor: {"text": "        # 规则 6（2026-11-26，T-5894 实测）：递归 glob 会把 in_scope 展开成上千个文件，", "offset": 0, "width": 8} -->。预算实现 D:635–653<!-- anchor: {"id": "def:_wide_scope_patterns", "offset": 0, "width": 18} --> | preflight: in_scope 含递归 glob（ | T-5894（D:611–612<!-- anchor: {"text": "        # 规则 6（2026-11-26，T-5894 实测）：递归 glob 会把 in_scope 展开成上千个文件，", "offset": 0, "width": 1} -->） | 收窄为实际文件。在任务仓另行核对体积，不依赖错误仓根豁免 |
| G9 workspace 可解析 | 按 tasks.workspace→notes 指令→项目 git location 找到目录且有 .git，否则不派 | D:1042–1095<!-- anchor: {"text": "    p = Path(os.path.expanduser(raw))", "offset": 0, "width": 53} -->、800–806<!-- anchor: {"text": "        # Resolve project directory", "offset": 0, "width": 6} --> | PRECONDITION-FAILED（具体正文见 B:4003–4041<!-- anchor: {"text": "    work: dict[str, Any],", "offset": 3, "width": 38} -->） | 未核实独立单卡。跨仓误落点背景 D:505–508<!-- anchor: {"text": "    1. 任务 notes 有跨仓库信号（\"跨仓库\"字样）**或**提及了项目 git 位置", "offset": 0, "width": 3} --> | 修正仓根及项目归属，不能回落当前 cwd |
| G10 workspace 互斥 | 规范化 workspace 与其他 running 行不相同。未知 running workspace 保守视为占用 | D:1102–1164<!-- anchor: {"text": "            return path_str", "offset": 0, "width": 62} -->、811–824<!-- anchor: {"text": "        # PM #3154: non-git projects retain workspace mutex. Git worktrees may run concurrently.", "offset": 0, "width": 13} --> | blocked_workspace= | T-5871 被 T-5356/后续 T-5347 挡住（V:559<!-- anchor: {"text": "**量化（拿队列里实际用过的卡逐条查磁盘）**：4479 的 in_scope **3/7 是幻觉路径**；5347 有 1 条是待新建测试（合法）；5356 的 **0/5 不存在**，它的失败是 worker 侧副作用。另：我先判「5871 4/4 不存在」是**我的脚本没展开 `~`，已撤回**。", "offset": 3, "width": 0} -->、673<!-- anchor: {"text": "**T-5871** 因 workspace 互斥排在 5347 之后，23:03 开始运行，结果待观察。", "offset": 0, "width": 0} -->） | 等占用结束，保持 queued。不另开第二派发器 |
| G11 并发上限 | run_count(conn)<ATR_MAX_CONCURRENT 才选下一卡，环境变量默认值为1 | B:132<!-- anchor: {"id": "assign:_MAX_CONCURRENT", "offset": 0, "width": 0} -->。D:794–798<!-- anchor: {"text": "    while run_count(conn) < _MAX_CONCURRENT:", "offset": 0, "width": 4} --> | 无拒因，当前 tick 不选卡 | 未核实超限单卡。T-5356 的外部并发误归因不是此门失效 | 等槽位。不得把提高上限当作同仓并行许可 |
| G12 task_id 单飞 | 同 task_id 已有 queued/running/blocked_deps 行则不再入队 | B:5101–5123<!-- anchor: {"text": "    # PM #5511: task_id 级单飞。task_uuid 每次随机，所以不能用它当幂等键。", "offset": 0, "width": 22} --> | enqueue_task: T-… 已有活跃队列行 | #5511 实现背景，未核实重复运行卡号 | 复用/排查已有队列行，不通过新 UUID 重投 |
| G13 验收计数可观测性 | `expected_output` 形如 `>=N <计数词>` 时，仓库 addopts 与命令行的**净 verbosity 不得 ≤ -2**（`-qq` 抑制汇总行，计数下界恒不满足）。配置按 pytest 自身语义取首个被识别的文件、命中即停（`pytest.ini` 即使零字节也独占配置），并须认 `-o/--override-ini addopts=` 覆盖。verbosity 按 pytest 逐字符语义累加短选项（`-qq -sv` 为 -1、`-rqq` 因 `-r` 取值不计）；遇到**未登记**选项即止、不猜——长��两套拼写同一标准：短选项按核心注册表 `VWchklmopqrsvx` 逐字走，长选项按 **精确名**查表（不做前缀匹配，`--override-iniX` 这类近似拼写只弃判、绝不进取值分支）；`--quiet`/`--verbose` 是计数不是开关，`--tb`/`--deselect`/`--ignore` 等 43 个长选项要吞值。**取不到合法值同样弃判**：选项缺值、或值位上是选项形 token（argparse 对 `-qq -o`、`--junitxml -v`、`-k -x` 一律报 expected one argument），长���两种拼写同一规则。插件自定义长选项不在表内，按未登记弃判，**不保证覆盖**——这是有意的保守边界，不要求任务卡禁用插件参数。**判不准就不判定**：带管道/重定向/子 shell/变量展开等无法建模的 shell 元字符（`bash -c` 中仅以 `&&`/`;` 串接的段仍按段内 argv 判定）、显式配置的任何拼法（`-c <f>` / `-c<f>` / `-sc<f>` / `--config-file[=]<f>`，仓库配置与实际无关；配置、覆盖与 verbosity 三项共走**同一次** argv 扫描，避免一个 token 只被其中一项看见）、配置不可读、不可解码或表存在但类型非法（pytest 自身会崩）、`--verbosity=N`（绝对值且后写者胜，无法用计数表达）、`PYTEST_*` 环境赋值、pytest 只被提及而非被调用、`--` 之后的参数，一律放行 | D:629<!-- anchor: {"text": "        unobservable = _count_bound_unobservable(card, repo_root)", "offset": 0, "width": 0} -->、1840–1892<!-- anchor: {"id": "def:_count_bound_unobservable", "offset": 0, "width": 52} -->、1548–1607<!-- anchor: {"id": "def:_read_pytest_addopts", "offset": 0, "width": 59} -->、1794–1803<!-- anchor: {"id": "def:_pytest_verbosity", "offset": 0, "width": 9} --> | preflight: 验收期望 … 在当前配置下不可观测 | T-6445 | 命令里去掉 `-q`，或加 `-o addopts=` 清空仓库 addopts，或把 expected_output 改成能直接观测到的证据形态（`re:` 正则或字面量） |

### G1 的静默跳过陷阱：`auto_task` 不是授权信号

G1 是本文唯一**只返回 `False` 而不产出拒因文本**的门。其余各门拒派时都留一句可检索的话，G1 不留，所以「卡没被派发」在日志里永远看不出来。踩在这个静默面上的最常见写法是 `auto_task`：

- **判据**：信号标签集合是 `_AUTO_SIGNAL_TAGS = frozenset({"autonomous", "auto", "auto-run"})`（B:5030<!-- anchor: {"id": "assign:_AUTO_SIGNAL_TAGS", "offset": 0, "width": 0} -->）。`_parse_tags` 按逗号切分后**逐 token 精确匹配**，所以 `auto_task`、`auto-task`、`AUTO` 都不是信号标签——下划线是另一个词。
- **现象**：卡在 PM 里 tags/notes/workspace 全都正常，`should_enqueue_task()` 却返回 `False`，`auto_task_queue` 里永远不出现该 `task_id`，且没有任何错误行、没有 `failed` 记录、没有排队行。看队列只会得出「dispatcher 没干活」，看卡只会得出「卡是好的」，两者都指向错误方向。
- **一步确诊**（不猜，直接问函数）：读 tags 后调用 `should_enqueue_task()` 并打印 `signal_hit` 与 `exclusion_hit`——`signal_hit` 为空即本例。
- **修法**：明确要自动执行时加 `auto-run`，下次回扫检查；`email`/`wechat` 不再排除，但 `blocked`/`auto-agent` 与其余 G1 条件仍有效。非渠道任务也可沿用 `auto`（`auto_task` 留着当检索用，不冲突）。**不要**把 `auto_task` 加进 `_AUTO_SIGNAL_TAGS`：渠道同步卡（email/wechat）若被人手工补过 `auto_task`，一放宽就会开始自动派发。
- **真实反例（2026-12-08 实测，T-6135）**：原 tags 含 `auto_task` 不含 `auto`，G1 静默 `False`；补 `auto` 后同一 tick 内由 dispatcher 自身入队（`id=287`，12:06:24），人为插入 0 行。这说明 G1 本身工作正常，缺陷在**卡的标签写法**与**拒因不可见**两处，不在门的判据。

worker 报 `PRECONDITION-FAILED` 或 dispatcher 找不到 workspace 时，PM 将原任务标为 blocked，并尝试生成 `[补料] T-<id>`；同一原任务只建一条未收口的补料待办。

### 入队触发时机：打 `auto` 标签 = 当场排队（2026-12-12 实测补）

本节回答 G1 之后那个没人写过的问题：**卡是被谁、在什么时候塞进 `auto_task_queue` 的**。此前本文只有「入队资格」（G1）与「task_id 单飞」（G12），没有「入队触发」，于是"做派发前的准备"很容易顺手把生产派发启动掉——2026-12-12 就发生过一次。

**两条入队路径，互补而非竞争**：

| | 写路径即时入队 | dispatcher 回扫 |
|---|---|---|
| 权威实现 | P:`5976–6012`（`pm_task_update` handler） | D:1337<!-- anchor: {"text": "def _scan_and_enqueue_auto_tasks(conn: sqlite3.Connection) -> int:", "offset": 0, "width": 0} -->（`_scan_and_enqueue_auto_tasks`，每 tick） |
| 覆盖场景 | 「旧卡后加 `auto` 标签」 | 有执行信号却未入队的卡，包括只加 `auto-run` 的卡 |
| 时机 | **同步**，不写库完成就排队，不等定时器 | 每 5 分钟（`auto-dispatcher.timer`） |
| 去重 | `enqueue_task` 的 task_id 单飞（B:5101–5112<!-- anchor: {"text": "    # PM #5511: task_id 级单飞。task_uuid 每次随机，所以不能用它当幂等键。", "offset": 0, "width": 11} -->） | 同一把锁 + SQL 排除活跃行 |

**写路径的触发条件只有一个**（P:`5976–5995`）：

```python
if "tags" in updates:
    new_tags = _parse_tags(updates["tags"])
    final_status = updates.get("status", old_status)
    if "auto" in new_tags and "auto" not in old_tags and final_status in ("todo", "doing"):
```

**不触发入队的四种情形**（同一条判据的三个分支 + 另一条路径）：

1. 只改 `notes` / `title` / `due` / `priority` / `progress` / `workspace` / `status` → 不入队（`tags` 不在 `updates` 里）。
2. `auto` 已在 tags 里、再改别的 → 不入队（要求 `"auto" not in old_tags`，即本次调用让它从无到有）。
3. 同一次调用既加 `auto` 又把 status 改成 `done`/`blocked`/`review` → 不入队（`final_status in ("todo","doing")`）。
4. 把 `auto` 摘掉 → 不入队。

**创建路径更宽**：P:`5517–5521` 只判 `"auto" in tags`，**不看 status**。所以「建卡时就带 `auto`」与「建好后再补 `auto`」闸门不同，不得互换。

**风险面：改 `notes` 会让已收口的卡被重新派发。** `_should_reenqueue`（D:1309<!-- anchor: {"text": "def _should_reenqueue(conn: sqlite3.Connection, task_id: int) -> bool:", "offset": 0, "width": 0} -->）比的是输入指纹，而 `_FINGERPRINT_FIELDS`（D:1277–1287<!-- anchor: {"text": "_FINGERPRINT_FIELDS = (", "offset": 0, "width": 10} -->）含 `title`/`notes`/`assignee`/`tags`/`due_local`/`project_id`/`workspace`/`scheduled_local`/`priority`。判据：**一条跑过且已 `failed`/`done`（队列无活跃行）的 `auto` 卡，只要有人改一个字的 notes、改 priority、改 due，下一个 tick 就会重新派发一次。** 补 notes 前先自问「这张卡是不是已经跑过了」。

**一条纪律**：`auto` 不是元数据标签，是扳机。派发准备阶段只补字段、确认要不要跑之后再打标签；不确定就先不打。2026-12-12 实测：一次「只补缺的字段」的批量写里，4 次 tags 写各触发一条即时入队（日志形如 `Auto-task T-5763 enqueued via update (315)`，`logs/mcp_server.log:18159`），10:05 的 tick 随即真派出了一张，而其中一张的卡真实卡点是「交付物已提交、等用户 push/PR 裁决」——跑只会拿到假 PASS。

### 每道门治的是什么病

- **G1**：隔离无授权信号、渠道同步、他人承担与信息不足任务。尚无已核实的具体拒绝卡，不能借 T-5503 充数（B:5045–5066<!-- anchor: {"text": "def should_enqueue_task(task: dict[str, Any]) -> bool:", "offset": 0, "width": 21} -->）。
- **G2**：T-2115 曾因契约错误走 ConfigError→孤儿→重试→failed。现在入队即 fail-closed（B:5077–5099<!-- anchor: {"text": "    Fail-closed task-card contract gate (PM #4438). ``enqueue_task`` is the", "offset": 0, "width": 22} -->）。
- **G3**：T-5347/T-5871 的结构化 workspace 已填却被旧门误拒。现认该列，不能照旧只补 notes（D:516–523<!-- anchor: {"text": "    # 判定口径对齐（2026-12-02，T-5485 试点实测）：`_resolve_project_dir` 把", "offset": 0, "width": 7} -->）。
- **G4**：T-5477 fallback 卡带人工补 AC 告警仍跑三轮、零产出。挡在 worker 前（D:527–533<!-- anchor: {"text": "    # 规则 3（2026-11-26，T-5477 实测）：卡生成失败/回落卡不得派发。", "offset": 0, "width": 6} -->）。
- **G5**：防止无范围可判的空卡派发。T-5477 只能用作同族背景，不能断言其空 scope（D:527–535<!-- anchor: {"text": "    # 规则 3（2026-11-26，T-5477 实测）：卡生成失败/回落卡不得派发。", "offset": 0, "width": 8} -->）。
- **G6**：T-5347 要求 scripts/validate.py 而 scope 没覆盖，直接拒派比 worker 写完再判越界便宜（V:558<!-- anchor: {"text": "**量化（拿队列里实际用过的卡逐条查磁盘）**：4479 的 in_scope **3/7 是幻觉路径**；5347 有 1 条是待新建测试（合法）；5356 的 **0/5 不存在**，它的失败是 worker 侧副作用。另：我先判「5871 4/4 不存在」是**我的脚本没展开 `~`，已撤回**。", "offset": 4, "width": 0} -->。D:621–627<!-- anchor: {"text": "        missing = _ac_paths_outside_scope(card, repo_root)", "offset": 0, "width": 6} -->）。
- **G7**：T-5503 改实现后新增测试越界，白跑两轮。T-5915 则提示必须说明核验命令为何不合格（D:589–606<!-- anchor: {"text": "        # T-5503 的 AC 要求写测试，in_scope 却没有 tests/*，worker 建了测试文件", "offset": 0, "width": 17} -->、314<!-- anchor: {"text": "    目标不存在还是死在缺退出判据（T-5915：脚本根本不在任务的仓里）。", "offset": 0, "width": 0} -->）。
- **G8**：T-5894 递归展开撑爆任务包 5MB，worker 尚未启动便失败（D:611–635<!-- anchor: {"text": "        # 规则 6（2026-11-26，T-5894 实测）：递归 glob 会把 in_scope 展开成上千个文件，", "offset": 0, "width": 24} -->。5MB 为源码事故描述，非本次测量）。
- **G9**：挡住无任务仓根时把工作丢进共享 cwd 的误归因。独立卡号缺证据（D:1053–1055<!-- anchor: {"text": "         exists and is a git repo. Warning logged when path is invalid.", "offset": 0, "width": 2} -->）。
- **G10**：T-5871 在 T-5347 后运行是正常串行，不是自动系统卡死（V:673<!-- anchor: {"text": "**T-5871** 因 workspace 互斥排在 5347 之后，23:03 开始运行，结果待观察。", "offset": 0, "width": 0} -->）。
- **G11**：限制 ATR 槽位，不隔离其他 agent。T-5356 被外部提交污染的病仍需归因机制处理（V:619–637<!-- anchor: {"text": "**T-5356 还暴露了一个全新的、比前几个都阴的缺陷**：它的越界清单里 6 条是", "offset": 0, "width": 18} -->）。
- **G12**：随机 task_uuid 不能当幂等键。同卡单飞按 task_id 判定（B:5101–5112<!-- anchor: {"text": "    # PM #5511: task_id 级单飞。task_uuid 每次随机，所以不能用它当幂等键。", "offset": 0, "width": 11} -->）。

### 判定顺序与边界

preflight 实际顺序为 G3→G4→G5→G7→G8→G6，并非 R 数字顺序。第一次返回的拒因不是全部问题（D:501–577<!-- anchor: {"text": "    \"\"\"派发前确定性登记质量门（#2919）。返回 None=通过，否则返回拦截原因。", "offset": 1, "width": 76} -->）。
G2 不要求 AC 存在、不检查 AC 四槽，也允许空白 scope 条目。G5 只是列表真值检查，`[""]` 不等于真实可派（B:516–547<!-- anchor: {"id": "def:validate_task_card_contract", "offset": 0, "width": 31} -->。D:534<!-- anchor: {"text": "        if not (card.get(\"in_scope\") or []):", "offset": 0, "width": 0} -->）。
G6 只识别 D:670<!-- anchor: {"id": "assign:_SCOPE_GLOB_RE", "offset": 1, "width": 0} --> 的相对多段路径与有限扩展名，不是全文件类型解析器。无匹配不等于 AC 无越界风险。
G7 的替代核验只扫描 constraints，不读取 verification。只填 verification 不能换取 R5 豁免（D:316–344<!-- anchor: {"text": "    constraints = [str(raw) for raw in (card.get(\"constraints\") or [])]", "offset": 0, "width": 28} -->）。
G7 的目标存在校验拒绝绝对路径、`~`、任何 `..` 段，要求仓根绝对且目标 exists。不验证行为正确、可执行性或文件类型（D:356–383<!-- anchor: {"text": "    r\"\"\"核验命令点到的目标是否**落在任务仓里**且真实存在。", "offset": 1, "width": 27} -->）。
G8 对所有含 `*` 的模式计数，1500 恰好放行、1501 拒绝。命中目录也计数，且未按任务 workspace 展开（D:644–652<!-- anchor: {"text": "    root = _os.environ.get(\"PM_DISPATCH_ROOT\", \"/home/gw/opt/project_management\")", "offset": 0, "width": 8} -->）。

## 2 卡的字段规范

以下示例中的文件名是写法示例，不证明目标仓存在这些文件。登记者须先列目标仓文件再替换。
PM 元数据（tags/status/assignee/notes/workspace/dependencies）与 task_card 字段是两个层次。不可把 YAML 示例直接当 PM API 参数。

### task_id 与 goal

- 合格：`task_id: T-5347`。goal 为“在 dsh-pack 落地技能两层投影并补对应测试”，目标与产出唯一。
- 错误：goal 为空，或只写“处理 Issue”。前者违反 G2。后者虽可能过 G2，但无法推出 AC（B:528–533<!-- anchor: {"text": "    if not isinstance(task_id, str) or not task_id.strip():", "offset": 1, "width": 5} -->、299<!-- anchor: {"text": "  \"goal\": \"<一句话，AI应该完成什么具体产出>\",", "offset": 0, "width": 0} -->。V:724<!-- anchor: {"text": "不过 `todo` 且提到真实代码文件的只剩 7 张，其中 2 张是我自己的修复登记卡、3 张是 2025-08 的 Issue 镜像（目标只写「处理 Issue」，不可执行）——**可用的干净候选实际很薄**，这是扩样的真实约束。", "offset": 0, "width": 0} -->）。
- task_id 由 PM 任务编号形成，不自编另一个已有编号。随机后缀属于队列 task_uuid（B:298<!-- anchor: {"text": "  \"task_id\": \"T-{task_id}\",", "offset": 0, "width": 0} -->、5062<!-- anchor: {"text": "    if len(notes.strip()) < 30:", "offset": 0, "width": 0} -->）。

### in_scope

- 合格：`["src/foo.py", "tests/test_foo.py"]`，改动、测试与依赖的机械后果全部覆盖（B:252–256<!-- anchor: {"text": "**in_scope 路径规则（最重要：违反会让 worker 干对活却被判越界、整轮白跑）**：", "offset": 0, "width": 4} -->、278–281<!-- anchor: {"text": "两条下游硬门（不满足会在派发前被 preflight 直接拦下，worker 连启动机会都没有，2026-12-02 T-5485 试点实测占拒绝因 5/6）:", "offset": 0, "width": 3} -->）。
- 错误：`["完善 src/foo.py 并保证质量"]`。行为句不是路径清单，违反卡作者契约，部分句子仍可能漏过 G2 的宽松检查。
- 错误：凭项目名补出 `src/agent_task_runner/loop_kit/*`。T-4479 实际路径是 `src/loop_kit/`（V:556<!-- anchor: {"text": "**实测（新队列行 264–267）**：", "offset": -4, "width": 0} -->、562<!-- anchor: {"text": "**量化（拿队列里实际用过的卡逐条查磁盘）**：4479 的 in_scope **3/7 是幻觉路径**；5347 有 1 条是待新建测试（合法）；5356 的 **0/5 不存在**，它的失败是 worker 侧副作用。另：我先判「5871 4/4 不存在」是**我的脚本没展开 `~`，已撤回**。", "offset": 0, "width": 0} -->）。
- 新建路径必须完整且父目录在仓库视野中。找不到目标时不得猜前缀（B:249–256<!-- anchor: {"text": "目标仓库真实文件（in_scope 的唯一依据）:", "offset": 0, "width": 7} -->）。
- 含依赖清单须含对应锁文件。写完整机械后果，而非靠执行侧例外救卡（B:281<!-- anchor: {"text": "- **声明的改动的机械后果必须一并写进 in_scope**。凡 in_scope 含依赖清单文件（`pyproject.toml`／`requirements.txt`／`package.json`／`Cargo.toml`／`go.mod`／`Pipfile`），就必须同时写对应的锁文件（`uv.lock`／`package-lock.json`／`Cargo.lock`／`go.sum`／`Pipfile.lock`）——改依赖必然重写锁文件，worker 照做却会被判越界（T-5502 实测：in_scope 有 pyproject.toml 无 uv.lock，worker 加依赖改了 `uv.lock` → `scope violation` → 卡 blocked、rc=10，白跑一轮，而其改动本身是对的）。", "offset": 0, "width": 0} -->。G6/G7）。

### out_of_scope

- 合格：`["不修改 UI", "不做部署或对外发送"]`，与 goal 无冲突（B:301<!-- anchor: {"text": "  \"out_of_scope\": [\"<不要做什么，2-5条>\"],", "offset": 0, "width": 0} -->）。
- 错误：把同一必要测试同时列 in_scope 与 out_of_scope。卡本身矛盾，不能靠门通过证明可执行。
- 原因：G6/G7 要求的实际改动不能被另一字段禁止。此冲突尚无 G2 硬门覆盖（B:516–547<!-- anchor: {"id": "def:validate_task_card_contract", "offset": 0, "width": 31} -->）。

### acceptance_criteria

- 每条 AC 写四槽：①唯一目标路径。②确切字面锚（至少6字符，引号/反引号或 token 列表）。③机检关系。④整数阈值（B:272<!-- anchor: {"text": "- acceptance_criteria 必须遵循 AC 四槽：每条同时给出①唯一可追溯目标路径（相对 workspace 或绝对路径）②将出现在目标中的确切字面锚（至少 6 字符，用中文引号或反引号包住，或给出 token 列表）③可机检关系（如 >=N 出现、==0 不出现、exit 0、字段 == 值）④整数阈值（>=1、==0、N 行/N 处）。禁止只写“包含必要内容/完整/正确/合理”等无锚表述。", "offset": 0, "width": 0} -->）。
- 原提示同时允许下述五种形态。“存在且非空”和“命令 exit 0”不能硬凑成字面锚检索，此为提示词内部张力，不伪称统一解析器已实现（B:272–275<!-- anchor: {"text": "- acceptance_criteria 必须遵循 AC 四槽：每条同时给出①唯一可追溯目标路径（相对 workspace 或绝对路径）②将出现在目标中的确切字面锚（至少 6 字符，用中文引号或反引号包住，或给出 token 列表）③可机检关系（如 >=N 出现、==0 不出现、exit 0、字段 == 值）④整数阈值（>=1、==0、N 行/N 处）。禁止只写“包含必要内容/完整/正确/合理”等无锚表述。", "offset": 0, "width": 3} -->）。
- 形态一：`grep -c "literal_anchor" docs/result.md >= 1`，正向计数。
- 形态二：`grep -c "obsolete_anchor" docs/result.md == 0`，禁止残留。
- 形态三：`docs/result.md 存在且非空`，只作辅助。
- 形态四：`python3 -m pytest tests/test_foo.py -q 退出码为 0`，执行语义。中文解释不进入 command 字段。
- 形态五：`docs/result.md 中 验收结果 下含 "literal_anchor"`，标题与内容锚都写出。
- 上述五种为 AC 描述语法，不是五条可直接交给 shell 的命令。特别是 `>=`/`==` 不能照抄进 verification（B:273<!-- anchor: {"text": "- acceptance_criteria 只使用以下五种形态：`grep -c \"<字面锚>\" <路径> >= N`；`grep -c \"<字面锚>\" <路径> == 0`；`<路径> 存在且非空`；`<命令> 退出码为 0`（命令中不得夹中文说明）；`<路径> 中 <节标题> 下含 \"<字面锚>\"`（章节定位与内容锚都必须有）。", "offset": 0, "width": 0} -->、289<!-- anchor: {"text": "- **只读、可安全重跑**：不得 `rm`、不得 `git push`、不得 `pip install`、不得启动长驻服务、不得写库或改动工作区状态。下游以 shlex 逐 token 执行（shell=False），命令必须是单条，不含管道、`&&`、重定向；确需串联多条命令时，必须把整串包进 `bash -c '...'` 成为**单个 token**，不得裸写 `&&`。", "offset": 0, "width": 0} -->）。
- 每卡至少1条端到端：整脚本/整产物跑通或结构化全等。符号存在性最多占总数的一半（B:275<!-- anchor: {"text": "- **每张卡至少 1 条端到端判据**：整脚本/整产物跑通（`<命令> 退出码为 0`，或 pytest/--self-test/--check 通过），或结构化全等（表头逐列一致、JSON 字段 == 值、sha256/diff 一致、总数 == N）。**禁止整卡只有 `grep -c \"<符号>\" >= 1` 这类\"符号存在性\"断言**——存在性只能当辅助，最多占 AC 总数的一半。", "offset": 0, "width": 0} -->）。
- 人工条目格式：`[人工判据] 判什么。判者：评审者角色。通过条件：可复述的一句话`。
- 人工条目不计完成判据，数量不得超过 AC 总数1/3。用整数比较 `3×人工条数≤总条数`，避免取整歧义（B:274<!-- anchor: {"text": "- 确实无法给字面锚时才使用 `[人工判据] <判什么>；判者：<评审者角色>；通过条件：<可复述的一句话>`；此类不计入完成判据，且不得超过 AC 总数的 1/3。", "offset": 0, "width": 0} -->）。
- 合格：T-5347 用 `python3 -m pytest tests/test_skill_layers.py -q` 整体核验。实测33 passed（V:662–665<!-- anchor: {"text": "**T-5347**（曾被 preflight 拒两次：先是 workspace，后是「AC 引用的路径不在 in_scope 内」）：", "offset": -4, "width": 3} -->）。
- 错误：“完整、合理、正确”“测试通过”或全卡仅 grep 符号。无路径/锚/阈值且不能证明行为（B:272–275<!-- anchor: {"text": "- acceptance_criteria 必须遵循 AC 四槽：每条同时给出①唯一可追溯目标路径（相对 workspace 或绝对路径）②将出现在目标中的确切字面锚（至少 6 字符，用中文引号或反引号包住，或给出 token 列表）③可机检关系（如 >=N 出现、==0 不出现、exit 0、字段 == 值）④整数阈值（>=1、==0、N 行/N 处）。禁止只写“包含必要内容/完整/正确/合理”等无锚表述。", "offset": 0, "width": 3} -->）。
- 原因：G6 约束路径覆盖。AC 四槽、比例与端到端要求属于建卡约束，G2 目前不检查这些字段（B:516–547<!-- anchor: {"id": "def:validate_task_card_contract", "offset": 0, "width": 31} -->）。

### constraints

- 合格：`["不得新建测试", "python3 scripts/check_foo.py --check"]`，仅在确实禁止新测且脚本已经存在时使用（D:603<!-- anchor: {"text": "        forbids_tests = (\"不得新建测试\" in constr_txt) or (\"不要新建测试\" in constr_txt)", "offset": 0, "width": 0} -->、316–330<!-- anchor: {"text": "    constraints = [str(raw) for raw in (card.get(\"constraints\") or [])]", "offset": 0, "width": 14} -->）。
- 更常规合格写法：允许新增 scope 内的测试。声明不 push、不安装依赖、不写库。验收只跑本卡目标（B:278–293<!-- anchor: {"text": "两条下游硬门（不满足会在派发前被 preflight 直接拦下，worker 连启动机会都没有，2026-12-02 T-5485 试点实测占拒绝因 5/6）:", "offset": 0, "width": 15} -->）。
- 错误：“需要完善测试”却不给测试 scope。“不要运行 python3 scripts/check_foo.py --check”不能作为豁免。
- 原因：前者违反 G7，后者触发 no_run_marker（D:319–322<!-- anchor: {"text": "        if any(w in text for w in _R5_NO_RUN_MARKERS):", "offset": 0, "width": 3} -->）。禁令不是执行证据。
- 同一份替代命令可出现在 constraints 与 verification：前者供 R5 扫描，后者供下游执行。不得只填后者就宣称 R5 通过（D:316<!-- anchor: {"text": "    constraints = [str(raw) for raw in (card.get(\"constraints\") or [])]", "offset": 0, "width": 0} -->。B:286–287<!-- anchor: {"text": "verification（下游自动验收命令，可为 null）:", "offset": 0, "width": 1} -->）。

### output_files

- 合格：明确产出的仓内文件路径数组，例如 `["src/foo.py", "tests/test_foo.py"]`（B:304<!-- anchor: {"text": "  \"output_files\": [\"<预期产出的文件路径>\"],", "offset": 0, "width": 0} -->）。
- 错误：写“代码和报告”或列出 scope 外的新文件。无法定位产物，且 worker 写出后可能越界。
- 原因：产物路径应与 G5/G6 的范围一致。G2 不校验 output_files，须人工核对，不得虚报门已覆盖（B:516–547<!-- anchor: {"id": "def:validate_task_card_contract", "offset": 0, "width": 31} -->）。

### output_format

- 本文模板固定采用 B:305<!-- anchor: {"text": "  \"output_files\": [\"<预期产出的文件路径>\"],", "offset": -1, "width": 0} --> 的六值：`code`、`doc`、`report`、`slides`、`analysis`、`summary`。
- 合格：代码/脚本/配置选 code。文档选 doc。报告选 report。演示选 slides。分析选 analysis。汇总选 summary。
- 错误：自行造 `other`。路由语义不清。六值来源是提示输出 schema，不是 G2 枚举校验（B:305<!-- anchor: {"text": "  \"output_files\": [\"<预期产出的文件路径>\"],", "offset": -1, "width": 0} -->、516–547<!-- anchor: {"text": "def validate_task_card_contract(card: Any) -> list[str]:", "offset": 0, "width": 31} -->）。
- **源码冲突**：B:260<!-- anchor: {"text": "- \"script\": 需写独立脚本（备份脚本、自动化脚本等），单文件产出", "offset": 0, "width": 0} --> 另列 script，B:75<!-- anchor: {"text": "    if fmt in (\"code\", \"script\"):", "offset": 0, "width": 0} --> 也识别 script。因此不能声称“代码只支持六值”。本规范保守用六值，script 兼容事实保留为缺口。

### verification

- 合格：`{"command":"python3 -m pytest tests/test_foo.py -q","expected_output":"","timeout_sec":300}`，测试须由任务明确定义且路径在 scope。
- 合格：无法由 goal/scope 推出可信命令时填 `null`。不是空字符串，也不是猜一个脚本名（B:286–293<!-- anchor: {"text": "verification（下游自动验收命令，可为 null）:", "offset": 0, "width": 7} -->）。
- 合格替代核验：已存在的 `python3 scripts/check_foo.py --check`，同时写入 constraints。目标必须是本仓相对路径（G7）。
- 错误：`python3 /other/repo/check_foo.py --check`、`python3 ~/opt/foo/check_foo.py --check`、含 `../` 的目标。R5 不认（D:368–383<!-- anchor: {"text": "    target = str(target or \"\").strip()", "offset": 0, "width": 15} -->）。
- 错误：`rm -rf build && pip install -e . && pytest`。有副作用、全量运行；且当前 loop_kit 以 `shlex` + `shell=False` 执行，裸 `&&` 会被拆成子进程参数、不会串联。确需串联时只能把整串放进单 token 的 shell 包装（见下文推荐写法），不得把裸 `&&` 直接写进 command（B:289–292<!-- anchor: {"text": "- **只读、可安全重跑**：不得 `rm`、不得 `git push`、不得 `pip install`、不得启动长驻服务、不得写库或改动工作区状态。下游以 shlex 逐 token 执行（shell=False），命令必须是单条，不含管道、`&&`、重定向；确需串联多条命令时，必须把整串包进 `bash -c '...'` 成为**单个 token**，不得裸写 `&&`。", "offset": 0, "width": 3} -->）。
- expected_output 只填已知确定锚，否则 `""`。timeout_sec 为整数秒，模板默认300，不是整个任务总预算（B:293<!-- anchor: {"text": "- expected_output **不要写裸计数**（`\"1 passed\"`、`\"52 passed\"` 一律不合格）：任务本身增删测试时数量必然变化，等值判定会把\"干对了\"判成失败。写法三选一——① `\"\"`（只看退出码，最稳）；② `\">=N <label>\"`（如 `\">=52 passed\"`，输出里存在 `<M> <label>` 且 M >= N 即通过，**计数类验收推荐这个**）；③ `\"re:<正则>\"`（需精确钉数时用，如 `\"re:^0 failed$\"`）。另可写与数量无关的不变式字面串，如 `\"OK-4-ANCHORS\"`；**禁止写 `<number> passed` 之类未替换占位符，也不要依赖 pytest 的 `\"0 failed\"`**（pytest 全过只输出 `\"14 passed\"`，不输出 `\"0 failed\"`）。timeout_sec 给整数秒（默认 300）。", "offset": 0, "width": 0} -->）。
- **禁令：`expected_output` 不得是裸计数**（`52 passed`、`826 passed`、`N tests`）。**理由（2026-12-06 事故，T-6311）**：卡里钉了 `"expected_output": "52 passed"`，而该任务本身要补两条测试——做完后输出变成 `54 passed`、命令 `exit=0`，却被字面锚判成验收失败。**判据**：只要 `expected_output` 能匹配 `^\s*\d+\s+passed\s*$` 一律视为缺陷卡。字面串只允许用作**与数量无关且成功路径必然打印**的不变式（推荐 `ATR_VERIFY_OK` 哨兵），不得拿它承载计数。
- **`expected_output` 的四种合法写法（判据以 `loop_kit/_core.py` 的 `_verification_expected_matches` 为准）**：
  - `""`——不做输出判定，只看 `exit` 码。最稳，数量无关任务的默认选择。
  - `">=N <label>"`——输出中存在 `<M> <label>` 片段且 `M >= N`，如 `">=52 passed"` 被 `54 passed in 0.9s` 满足。**这是计数类验收的推荐写法**：任务本身会增删测试时，下界不会因"多跑了"而误判。多个候选取最大那个比较。
  - `"re:<正则>"`——正则搜索，需精确钉死数量时用 `"re:^54 passed$"`。**正则非法（如 `re:[unclosed`）按缺陷卡失败**，不会被当成命令失败。
  - 不随数量变化的不变式字面串，如 `"no failures"`、`"OK-4-ANCHORS"`、`"ATR_VERIFY_OK"`——仅当该串确实与数量无关、且命令在成功路径上必然打印时合法。**pytest 的 `"0 failed"` 不在此列：pytest 全绿只打印进度点与 `N passed`（另有 warnings 摘要），零计数不打印，故 `0 failed` 恒不可满足；`"0 errors"` 同理**。只有非 pytest 输出且该工具确实打印零计数时，才可另行评估其字面串。
  - 判定优先级：空 → `>=N` → `re:` → 字面串。`exit != 0` 时一律失败，与 `expected_output` 无关（下界不能救回失败的命令）。
- `py_compile` 在 B:291<!-- anchor: {"text": "- 正例：`\".venv/bin/python -m pytest tests/test_check_x.py -q\"`（in_scope 含 tests/test_check_x.py）、`\"python3 scripts/check_x.py --check\"`（in_scope 含 scripts/check_x.py）、`\".venv/bin/python -m py_compile src/foo/bar.py\"`（in_scope 含该文件）。", "offset": 0, "width": 0} --> 被列为 verification 示例，但 B:282<!-- anchor: {"text": "- **给出可执行的核验手段**。in_scope 含代码改动时，verification 或 constraints 必须给出一个能真正区分「做完」与「没做」的命令。**只有符号存在性的命令不算核验**：`grep -c \"<符号>\" >= N`、`python3 -m json.tool <文件>`、`test -f <路径>`、`py_compile` 这类只能证明「文件在/语法对」，不能证明「行为对」，一律视为无核验手段。", "offset": 0, "width": 0} --> 明确不算行为核验。它不得独立满足代码任务的验收充分性。
- `null` 合法不等于可派：有代码改动且无 tests/禁令/合格 constraints 核验仍会被 G7 拒绝。

#### 两个必然失败的 verification 写法（2026-12-12 首次真实端到端实跑实测）

**① 负向 AC 写成 `grep -c` 串联，通过时必然非零退出。**
`grep -c "<anchor>" <path>` 在**命中 0 次**时退出码是 **1**，而「该串命中 0 次」恰恰是负向 AC 的通过条件。写成 `grep -c A f && grep -c B g` 时，只要 B 是负向 AC，命令在**判据成立的时刻**退出 1，而下游是 `exit != 0` 一律失败、`expected_output` 救不回来。

- **实证（T-5132，2026-12-12）**：`verification.command` = `grep -c "D-1\|D-2" instructions/docx-workflow.instructions.md && grep -c "pandoc / formatforge / quarto" .opencode/agent/format-engineer.md`。worker 4 条 AC 全做到并提交（`f7e2c7ab`，3 files +14/−5），实测 `grep -c "D-1|D-2"` = 7（退出 0）、`grep -c "pandoc / formatforge / quarto"` = 0（退出 **1**）→ 整条命令 `exit=2`，任务被记为 `partial_success`。**判据成立 → 判定失败**。
- **正解**（三选一，都幂等且无副作用）：`! grep -q "<anchor>" <path>`；`test "$(grep -c "<anchor>" <path>)" = 0`；把负向判定写成 `python3 scripts/check_<x>.py --check` 这类自带退出码语义的检查器。
- **判据**：`verification.command` 里出现 `grep -c` 且该串是**禁止残留**类锚（AC 写 `== 0`）→ 判缺陷卡，退回重写。

**② 卡的 `workspace_path` 与产出物该落的仓不一致。**
worker 只认卡给的 workspace，不会去核对「按仓库规则这个文件该落哪」。指错了它照样写、照样可能不提交，worktree 一清产物就没了。

- **实证（T-5377，2026-12-12）**：卡里 `workspace_path` = `~/opt/copilot-agents`，而产出物是 `instructions/*.instructions.md` 与 `skills/*/SKILL.md`——按 DSH 侧规则 11，这类 instruction 只许落 `~/opt/dsh-content`。worker 在错的仓写成未提交状态（`?? external-review-material.instructions.md` + 2 个 `M`），上游按正确仓搬运后才落地（`dsh-content` `b40a273`），copilot-agents 侧残留已回退。
- 同一次事故还有第二层：该卡 `output_format` = `doc`，而 `_COMMIT_DISCIPLINE_FORMATS = {"code","script","other"}`（`bridge.py:727`）**不含 `doc`**，所以「提交是硬要求」那段没注入；worker 于是没提交，又被「no code changes after immutable ref」（`_core.py:17462`）判 `rc=3`——**文件真改了、内容真在盘上、只是没 commit**。

  准确口径（2026-12-12 复核，修正「只看 sha」的简化说法）：该门只在 `head_sha == base_sha` 时才走，通过条件是**三档证据任一存在**——`external`（仓外产物）/ `tests`（无代码改动但有测试证据）/ `historical`（历史上已有 no-change 证据）。三档**故意都不覆盖「仓内文件改了但未提交」**：`_resolve_external_output_evidence`（`_core.py:17391`）明写 "In-repo entries are ignored here — they are already accounted for through"（即假定仓内改动由 sha diff 记账）。**所以 worker 只要不 commit，仓内改动就落进三档的共同盲区，`worker_noop_as_error=True` 时一律 `rc=3`。**
- **判据**：派前自问「这条卡的产出物，按仓库规则该落在哪个仓？卡里的 `workspace_path` 是同一个吗？」两个答案不一致 → 改卡，不改 worker。`doc` 格式卡另需在 `out_of_scope` 或 `constraints` 里**显式写明**「允许且要求 commit 到本仓」，不要指望提示里默认带。

### pytest 期望串的验收口径（2026-12-08，T-6422）

- **根因**：pytest 全绿只打印进度点与 `N passed`（另有 warnings 摘要），零计数不打印——没有 `0 failed`、也没有 `0 errors`。因此对 pytest 命令写 `expected_output: "0 failed"` 或 `"0 errors"` **恒不可满足**：命令 `exit=0`，但期望串在输出里不存在，验收仍判 FAIL。`re:^0 failed$` 同样恒不可满足，因为它锚定一行根本不存在的输出。
- **推荐写法（单一判据，计数无关）**：

  ```yaml
  verification:
    command: "bash -c 'python3 -m pytest tests/test_foo.py -q && echo ATR_VERIFY_OK'"
    expected_output: "ATR_VERIFY_OK"
    timeout_sec: 300
  ```

  命令尾部接 `&& echo ATR_VERIFY_OK`：只有 pytest 全绿（`exit 0`）才会执行 `echo`，哨兵因此同时证明「命令成功」与「链走到了最后」。`expected_output` 取 `ATR_VERIFY_OK`，与测试数量无关。当前 loop_kit 用 `shlex` + `shell=False`，所以整串必须包进 `bash -c '...'` 成为单个 token；直接把 `pytest ... && echo ...` 写进 command 会让 pytest 收到 `&&` 参数而报错。
- **反例（都判缺陷卡）**：

  | 写法 | 为什么错 |
  |---|---|
  | `expected_output: "0 failed"` + pytest | pytest 零计数不打印，恒不可满足 |
  | `expected_output: "0 errors"` + pytest | 同上，恒不可满足 |
  | `expected_output: "re:^0 failed$"` + pytest | 锚定不存在的行，恒不可满足 |
  | `expected_output: "52 passed"` | 裸计数；补测试后变 `54 passed` 即误判（T-6311） |
  | `command: "python3 -m pytest ... && echo ATR_VERIFY_OK"` | 裸 `&&` 被 shlex 拆开，pytest 收到 `&&` 与 `echo` 参数；须用 `bash -c '...'` 包裹 |

- **判定式**：`expected_output` 里出现 `0 failed`/`0 errors` 且命令是 pytest → 判缺陷；要证明测试全绿，用 `exit 0`（`expected_output: ""`）或 `ATR_VERIFY_OK` 哨兵，不要用零计数。

### context_files

- 合格：从 notes 推得的必读参考路径列表，最多10项（B:307<!-- anchor: {"text": "  \"context_files\": [\"<Worker需要先读取的参考文件路径列表，从notes中推断，最多10个>\"]", "offset": 0, "width": 0} -->）。只读资料不是默认改动授权。
- 错误：把目标仓外的绝对参考路径当作一定可访问，或把参考目录全部塞入 scope。
- 原因：dispatch_atr 会相对化 context_files。绝对路径默认白名单为空的说明见 B:2457–2470<!-- anchor: {"text": "    2. An ``ATR-START`` notes section via the existing idempotent", "offset": 0, "width": 13} -->，仍须核对真实任务仓与权限。
- G3/G9 确定工作根，G5/G6 确定改动根。二者不可由 context_files 替代。

## 3 适派与不适派

### 适派类型

| 类型 | 接单前提 | 已有证据/边界 |
|---|---|---|
| 窄代码修复 | 路径真实、行为判据清楚、测试入 scope | T-6167 的 LIKE 下划线修复，V:710–721<!-- anchor: {"text": "**T-6167**（`[已知缺陷] writeoff 选择器 LIKE 下划线未转义`，project_management 仓）：", "offset": 0, "width": 11} --> |
| 配置兼容/测试补齐 | 明确配置项、依赖已完成、核验脚本存在 | T-5871 仅剩测试覆盖，V:681–686<!-- anchor: {"text": "**T-5871**（曾先被 workspace 互斥挡、再被「AC 引用的路径不在 in_scope 内」拒）：", "offset": -4, "width": 5} --> |
| 有限文件重构 | 机械后果与测试一起覆盖 | T-5347 投影任务，V:658–665<!-- anchor: {"text": "**T-5347**（曾被 preflight 拒两次：先是 workspace，后是「AC 引用的路径不在 in_scope 内」）：", "offset": 0, "width": 7} --> |
| 文档定点改写 | 输入齐全、产出路径确定、可核对结构与锚 | B:261–265<!-- anchor: {"text": "- \"doc\": 需写文档/填写模板/生成 DOCX/整理文件（Word模板、考核自评表等）", "offset": 0, "width": 4} --> 提供相应格式。不代表所有文档质量可机判 |
| 只读分析汇总 | 数据已在可访问范围、无外部动作、结论可追溯 | B:264–265<!-- anchor: {"text": "- \"analysis\": 需信息检索/文献搜索/数据收集/汇总分析，产出为 MD 或 DOCX", "offset": 0, "width": 1} -->。需人工判断价值，不以文件存在代替正确 |

### 不应直接派为自动执行卡

| 类型 | 处置 | 理由性质 |
|---|---|---|
| 仅“处理 Issue”、目标未定 | 先澄清需求再建卡 | V:724<!-- anchor: {"text": "不过 `todo` 且提到真实代码文件的只剩 7 张，其中 2 张是我自己的修复登记卡、3 张是 2025-08 的 Issue 镜像（目标只写「处理 Issue」，不可执行）——**可用的干净候选实际很薄**，这是扩样的真实约束。", "offset": 0, "width": 0} --> 的历史候选不能执行。卡作者质量约束 |
| 多仓改动揉成一张 | 按仓拆子任务与依赖 | G3/G9 每次解析单工作根，G10 以该根互斥 |
| 需交互 GUI、未备 GPU 环境 | 先做环境/资源确认，由合适执行者承接 | 本规范接单策略。不是已验证的 ATR 硬禁令 |
| push、对外发送、生产库写入 | 与可逆本地实现拆开，单独授权与验收 | verification 明禁副作用，B:290<!-- anchor: {"text": "- 命令只对本卡自己的 in_scope 文件跑；**禁止跑全量套件**（慢、噪声大，与本卡无关的失败会误判本卡）。", "offset": 0, "width": 0} -->。不等于 worker 全局权限证明 |
| 价值/方法尚不确定的研究 | 先形成探索任务与停止条件，再派确定产物 | 接单策略，避免把开放问题伪装成固定验收 |
| 只能人工判断且无机器判据 | 暂不自动完成，交人工审阅 | B:274<!-- anchor: {"text": "- 确实无法给字面锚时才使用 `[人工判据] <判什么>；判者：<评审者角色>；通过条件：<可复述的一句话>`；此类不计入完成判据，且不得超过 AC 总数的 1/3。", "offset": 0, "width": 0} --> 的人工条目不能计完成判据 |

### 粒度与数值边界

B:300–302<!-- anchor: {"text": "  \"in_scope\": [\"<文件路径或 glob 模式，3-7条；只允许路径/glob，禁止写句子>\"],", "offset": 0, "width": 2} --> 建卡提示建议 in_scope 3–7项、AC 3–7条，out_of_scope 2–5条。这些是**生成指导**，不是实测可承受文件数。
G8 的1500个 glob 命中是拒绝阈值，不是推荐卡尺寸。G11 默认1个槽位是并发设置，不是项目容量。
推荐最小独立单元为“一个可复述目标＋一组可独立运行的验收＋明确仓根”。无需为凑3项 scope 把无关文件加进来。
T-5871 卡含7条 scope、实际只改1文件仍正确，因为前置实现已存在（V:681–684<!-- anchor: {"text": "**T-5871**（曾先被 workspace 互斥挡、再被「AC 引用的路径不在 in_scope 内」拒）：", "offset": -4, "width": 3} -->）。scope 数不等于应该修改数。
T-6167 约10分钟的单例不能推出通用耗时上限（V:719<!-- anchor: {"text": "**修复后累计 3/3**（T-5347 / T-5871 / T-6167）：全部产出真实 commit，且**裁决全部正确**。修复前同口径是 1/4。", "offset": 2, "width": 0} -->）。
[[UNVERIFIED: 安全粒度上限 N 个文件/M 分钟 | 已查 B:298–307<!-- anchor: {"text": "  \"task_id\": \"T-{task_id}\",", "offset": 0, "width": 9} -->、V:656–724<!-- anchor: {"text": "### 2026-12-02 23:05 端到端复跑：T-5347 全链路成功（三处修复首次被真卡验证）", "offset": 0, "width": 68} --> | 无按粒度分组的充分样本，不给经验点估计]]
量级自检：文件/条目数为个位数示例，耗时为分钟示例。不得把样本成功率外推为总体可靠性。

## 4 拆分、依赖与串行

1. 先按 workspace 拆：每张子卡只对应一个实际 Git 仓根（D:1042–1095<!-- anchor: {"text": "    p = Path(os.path.expanduser(raw))", "offset": 0, "width": 53} -->）。
2. 再按可独立验收产物拆：实现与它所必需的测试放同卡，不能为了缩 scope 拆掉质量条件（G7）。
3. 将下游需要的上游产物写成明确路径、版本或行为约定。不要仅写“等上一项完成”。
4. PM dependencies 引用真实任务 ID。bridge 从 PM tasks.dependencies 读，不从卡 goal 的自然语言猜（B:2031–2104<!-- anchor: {"id": "def:_parse_dependencies", "offset": 0, "width": 73} -->）。
5. 未满足依赖的队列行置 blocked_deps，满足后回 queued。与 workspace 等待不是同一状态（B:2106–2153<!-- anchor: {"id": "def:_mark_blocked_deps", "offset": 0, "width": 47} -->）。
6. 已关闭依赖状态 done/outscoped/void/archived 被视为满足。failed/cancelled 被释放，不代表其产物可用（B:2019–2020<!-- anchor: {"text": "_DEP_CLOSED_STATUSES: frozenset[str] = frozenset({\"done\", \"outscoped\", \"void\", \"archived\"})", "offset": 0, "width": 1} -->、2031–2104<!-- anchor: {"text": "def _parse_dependencies(raw: Any) -> list[int]:", "offset": 0, "width": 73} -->）。
7. 错误格式、缺失任务、自依赖等采取容错，不能靠该机制保证依赖图质量。登记者必须人工查图（B:2031–2104<!-- anchor: {"id": "def:_parse_dependencies", "offset": 0, "width": 73} -->）。
8. 同仓卡即使文件不重叠，当前仍按 workspace 串行。不要把“不改同一文件”当解锁依据（D:1141–1164<!-- anchor: {"text": "        if ws:", "offset": 1, "width": 23} -->）。
9. 不同仓仅在全局槽位允许时并发。task_id 单飞、并发上限、workspace 互斥三门互不替代。
10. 外部 DSH agent 不自动成为 ATR 队列占用者。派给 ATR 后不得另起一名执行者同时改该仓（V:619–637<!-- anchor: {"text": "**T-5356 还暴露了一个全新的、比前几个都阴的缺陷**：它的越界清单里 6 条是", "offset": 0, "width": 18} -->）。

拆分示例：配置兼容先完成，依赖测试卡再核对兼容别名并补回归。T-5871 复跑只改测试是正确增量，而非漏做配置（V:681–684<!-- anchor: {"text": "**T-5871**（曾先被 workspace 互斥挡、再被「AC 引用的路径不在 in_scope 内」拒）：", "offset": -4, "width": 3} -->）。
T-5483 blocked_deps 是依赖未解除的样本，不能靠重复入队解决（V:560<!-- anchor: {"text": "**量化（拿队列里实际用过的卡逐条查磁盘）**：4479 的 in_scope **3/7 是幻觉路径**；5347 有 1 条是待新建测试（合法）；5356 的 **0/5 不存在**，它的失败是 worker 侧副作用。另：我先判「5871 4/4 不存在」是**我的脚本没展开 `~`，已撤回**。", "offset": 2, "width": 0} -->。G12）。

## 5 派前清单与模板

### 提交者勾选

- [ ] G1：资格信号、状态、负责人和 notes 长度满足。无排除标签。
- [ ] G2：task_id/goal 非空。scope 只有真实路径，不是行为句。
- [ ] G3：跨仓信号对应明确 workspace，不靠 cwd 推断。
- [ ] G4：没有卡生成失败/fallback 告警。AC 已重建。
- [ ] G5：scope 至少一条真实目标，不是空字符串占位。
- [ ] G6：逐条列 AC 路径与 scope 覆盖关系，含测试与核验脚本。
- [ ] G7：代码有 tests 或明确禁令或合格 constraints 替代核验。verification 不顶替此项——R5 只扫 constraints。
- [ ] G8：已收窄 glob，并在实际任务仓检查，不依赖 PM 仓命中数。
- [ ] G9：workspace 是存在且含 .git 的仓根。结构化值使用绝对路径。
- [ ] G10：该仓没有正在执行的 ATR/外部 agent 冲突。同仓等待而非重复启动。
- [ ] G11：全局并发槽位可用。不可用时接受排队，不宣称执行失败。
- [ ] G12：同 task_id 无活跃重复队列。依赖与现有结果已回读。
- [ ] G14：**宿主的 DSH build pin 与实际引擎一致，或该漂移被显式登记为免检**。判据：`python3 -m loop_kit doctor` 的 `target_build` 行；不一致时 stderr 每轮都会带 `WARNING: dsh version mismatch`（实测出现在 4 个失败样本的 stderr 首行）。处置二选一——① 把 `ATR_DSH_EXPECTED_BUILD` 设为当前 `DSH_VERSION`（rc.3）；② 若刻意为兼容性验证保留旧 pin，写进下面的免检清单并在派件 notes 引用。**为什么进派前清单**：该告警**不改变退出码**（实测 `rc=0` 的成功轮同样带它），所以它不是失败原因；但每个失败的 stderr 都被它顶到第一行，复盘时会把真因挤到很后面——这是"信号被噪声淹没"，不是"信号不存在"。
- [ ] 另见 `### verification` 的**裸计数禁令**：`expected_output` 写成 `"52 passed"` 会让"任务本身补了测试"反被判失败（T-6311）；pytest 任务不要写 `"0 failed"`（零计数不打印，恒不可满足），推荐 `&& echo ATR_VERIFY_OK` + `expected_output: "ATR_VERIFY_OK"`。

### 带注释完整模板

此模板是**编写包**，不是某个 PM 接口的完整参数表。提交时按接口拆 PM 元数据与 task_card。
所有占位必须替换。示例脚本不保证存在，不得直接派发。

```yaml
# PM 元数据：另经 PM 工具登记。不混进 ATR 卡字段
pm:
  task_id: "<PM实际编号>"
  tags: [auto]                 # G1。需确认任务确已准备自动执行
  status: todo                # G1。doing 也可入队
  assignee: ""                # G1。非空须符合允许集合
  workspace: "/absolute/repo" # G3/G9。不填 ~，不填源码子目录
  dependencies: []             # 上游实际 PM ID。注意失败依赖会被释放
  notes: >-
    <背景、目标、约束、验收及产出，至少30字符。不要用空格凑长度>
# task_card：字段来自 B:298–307<!-- anchor: {"text": "  \"task_id\": \"T-{task_id}\",", "offset": 0, "width": 9} -->
card:
  task_id: "T-<PM实际编号>"    # G2/G12。不自造已存在的任务号
  goal: "<唯一可验收目标>"
  in_scope:                   # G5/G6/G7。先读仓目录再填
    - "src/foo.py"
    - "tests/test_foo.py"
    - "docs/foo.md"
  out_of_scope:
    - "不改其他模块"
    - "不部署、不对外发送"
  acceptance_criteria:
    - "python3 -m pytest tests/test_foo.py -q 退出码为 0"
    - "docs/foo.md 中 验收结果 下含 literal_anchor"
    - "grep -c obsolete_anchor docs/foo.md == 0"
  constraints:
    - "只运行该任务的定向测试，不运行全量测试"
    - "不安装依赖、不 push、不写生产库"
  output_files:
    - "src/foo.py"
    - "tests/test_foo.py"
    - "docs/foo.md"
  output_format: code         # 六值见第2节。script 的提示冲突见缺陷表
  verification:
    command: "bash -c 'python3 -m pytest tests/test_foo.py -q && echo ATR_VERIFY_OK'"
    expected_output: "ATR_VERIFY_OK"  # 计数无关哨兵；不得写 "0 failed"（pytest 恒不打印）
    timeout_sec: 300           # 秒。没有可信命令则 verification: null
  context_files: []            # 必读资料最多10项，不能当成改动授权
```

模板只展示字段齐备与语法。行为测试的预言、失败锚和充分性必须来自实际任务，不能用示例字面锚充当证据。

## 6 历史卡改造

先查同 task_id 队列和最新结果，再分四类。改造示例是建议文本，**本次未修改 PM**。
“改后”区分真实已复跑记录与仅拟议改法，避免把编辑建议说成成功派发。

| 类别 | 判断 | 动作 |
|---|---|---|
| A 可直接保留/复用 | 目标、路径、验收均已有成功证据 | 保留证据。已完成卡不要为扩样重新执行 |
| B 补齐后可派 | 目标明确，仅 scope/workspace/AC 存在局部缺口 | 补齐后重新建卡、走门。不是删除错误串 |
| C 拆分或澄清后再派 | 依赖/仓根/目标混杂或缺失 | 拆子卡、明确上游产物，暂不自动执行 |
| D 停放/不派 | 目标已失效、证据不可恢复或依赖外部授权 | 记录停放原因，移交人工，不伪造验收 |

### A 类：T-6167，真实成功样本

- 改前：writeoff 选择器 LIKE 下划线未转义，回归中存在 xfail（V:710–717<!-- anchor: {"text": "**T-6167**（`[已知缺陷] writeoff 选择器 LIKE 下划线未转义`，project_management 仓）：", "offset": 0, "width": 7} -->）。
- 实际准备：补 auto 并由 todo 改 doing。这是当次人工准备，不是 ATR 开始自动改状态的证据（V:714<!-- anchor: {"text": "**T-6167**（`[已知缺陷] writeoff 选择器 LIKE 下划线未转义`，project_management 仓）：", "offset": -4, "width": 0} -->）。
- 改后：真实提交 `72a8301`，定向测试44 passed/0 xfailed，裁决 approved（V:716–718<!-- anchor: {"text": "**修复后累计 3/3**（T-5347 / T-5871 / T-6167）：全部产出真实 commit，且**裁决全部正确**。修复前同口径是 1/4。", "offset": 5, "width": 2} -->）。
- 复用写法：目标保持窄修复，scope 包含实现与定向测试。下一张同类卡重新核对路径，不复制旧基线数字。

### B 类：T-5347，真实补卡后复跑

- 改前：AC 引用 scripts/validate.py，但 scope 不含它，被 preflight 拒绝（V:558<!-- anchor: {"text": "**量化（拿队列里实际用过的卡逐条查磁盘）**：4479 的 in_scope **3/7 是幻觉路径**；5347 有 1 条是待新建测试（合法）；5356 的 **0/5 不存在**，它的失败是 worker 侧副作用。另：我先判「5871 4/4 不存在」是**我的脚本没展开 `~`，已撤回**。", "offset": 4, "width": 0} -->）。
- 改后：scope 包含 pack.yaml、scripts/sync_skill_layers.py、scripts/preset_budget.py、preset 配置及 tests/test_skill_layers.py（V:658<!-- anchor: {"text": "**T-5347**（曾被 preflight 拒两次：先是 workspace，后是「AC 引用的路径不在 in_scope 内」）：", "offset": 0, "width": 0} -->）。
- 改后验收：`python3 -m pytest tests/test_skill_layers.py -q`，33 passed，reviewer 裁决 approved、PM review/100（V:662–665<!-- anchor: {"text": "**T-5347**（曾被 preflight 拒两次：先是 workspace，后是「AC 引用的路径不在 in_scope 内」）：", "offset": -4, "width": 3} -->）。
- 判据：必须用与真实目标匹配的验收替换陈旧路径，不是把任意脚本补进 scope 就算修复。

### C 类：T-5483，依赖停放样本

- 改前事实：被标 blocked_deps，现有证据仅证明依赖阻塞（V:560<!-- anchor: {"text": "**量化（拿队列里实际用过的卡逐条查磁盘）**：4479 的 in_scope **3/7 是幻觉路径**；5347 有 1 条是待新建测试（合法）；5356 的 **0/5 不存在**，它的失败是 worker 侧副作用。另：我先判「5871 4/4 不存在」是**我的脚本没展开 `~`，已撤回**。", "offset": 2, "width": 0} -->）。
- 拟议改后：回读 dependencies 的真实任务 ID，写出每个上游的产物与状态。条件满足后由 bridge 重入 queued（B:2120–2153<!-- anchor: {"id": "def:_release_blocked_deps", "offset": 0, "width": 33} -->）。
- [[UNVERIFIED: T-5483 具体上游内容及改造后成功记录 | 已查 V:560<!-- anchor: {"text": "**量化（拿队列里实际用过的卡逐条查磁盘）**：4479 的 in_scope **3/7 是幻觉路径**；5347 有 1 条是待新建测试（合法）；5356 的 **0/5 不存在**，它的失败是 worker 侧副作用。另：我先判「5871 4/4 不存在」是**我的脚本没展开 `~`，已撤回**。", "offset": 2, "width": 0} --> | 本次未取得对应完整上游卡，不编造前后效果]]
- 若依赖已经 failed/cancelled，代码可能释放队列。人工仍须核对所需产物是否真的存在。

### D 类：T-4479，路径臆造导致暂不派

- 改前：scope 指向不存在的 `src/agent_task_runner/loop_kit/*`，被记录为路径臆造（V:556<!-- anchor: {"text": "**实测（新队列行 264–267）**：", "offset": -4, "width": 0} -->、562<!-- anchor: {"text": "**量化（拿队列里实际用过的卡逐条查磁盘）**：4479 的 in_scope **3/7 是幻觉路径**；5347 有 1 条是待新建测试（合法）；5356 的 **0/5 不存在**，它的失败是 worker 侧副作用。另：我先判「5871 4/4 不存在」是**我的脚本没展开 `~`，已撤回**。", "offset": 0, "width": 0} -->）。
- 拟议改后：先在实际仓读 `src/loop_kit/` 下具体目标，改成有限路径并重新形成行为 AC。未完成前停放。
- 未把“前缀改正”写成任务已完成。无法由现存卡确定具体文件时，保留未核实而不是继续猜。
- 该类是当前证据不足的暂不派，不等同于判定任务永久无价值。

## 7 ATR↔PM↔DSH 交接协议

责任直接引用 [边界文件七项归属表](/home/gw/opt/agent-task-runner/docs/atr-dsh-boundary.md#L44-L55)，本文不另造第二张归属表。
PM 管业务状态，ATR 管执行循环与质量证据，DSH 不复制 ATR 调度。不变式以 [边界文件](/home/gw/opt/agent-task-runner/docs/atr-dsh-boundary.md#L60-L70) 为准。

### 接单前与开始

1. DSH/登记者查 PM 卡、同 task_id 活跃行、workspace 占用及依赖。通过前述清单后交给既有 ATR 入口。
2. 入队产生 task_uuid 与 loop_dir，队列初始 queued。UUID 不是任务身份，也不是完成凭证（B:5111–5123<!-- anchor: {"text": "    task_uuid = f\"T-{task_id}-{uuid.uuid4().hex[:8]}\"", "offset": 0, "width": 12} -->）。
3. dispatch_atr 写卡和 workspace_path、初始化运行文件后启动进程。派发器记录 worker_pid/workspace（B:2447–2556<!-- anchor: {"id": "def:_mark_atr_started", "offset": 0, "width": 109} -->。D:871–877<!-- anchor: {"text": "            proc = dispatch_atr(entry, worktree[\"path\"] if worktree else project_dir)", "offset": 0, "width": 6} -->）。
4. **当前缺口**：该开始路径没有把 PM tasks.status 自动改 doing，也没有 ATR-START notes 块。queue running 不能代称 PM doing。
5. **未实现提案**：开始时由唯一 bridge 写幂等 ATR-START，包含 task_id、task_uuid、workspace、loop_dir、开始时间、PID。仅在任务仍可接单时更新 doing。
6. 提案落地前，人工接管者必须回读队列确认是否已跑，不能因 PM 仍 todo 再派一次。

### 结束与状态回写

| 事实 | 当前回写 | 交接解释 |
|---|---|---|
| 成功完成 | 队列 done，写 worker/reviewer JSON、finished_at、ATR-DONE。tasks 从 todo/doing 改 review/100 | 等人工/业务接受，不自动置 done（B:3600–3659<!-- anchor: {"text": "    Uses PGID to kill the entire process group if available, otherwise", "offset": 0, "width": 59} -->） |
| 最终失败 | 先尝试重试/证据处置。终止后写 ATR-FAILED，todo/doing 转 review | review 不是成功，必须看结果与拒因（B:4440–4507<!-- anchor: {"id": "def:_current_iteration", "offset": 2, "width": 67} -->） |
| 前置失败 | 对应 precondition 处理写 blocked | 修前置而非盲目重跑（B:3923–4005<!-- anchor: {"text": "        \"review_report_json=?, state_json=?, finished_at=datetime('now') \"", "offset": 5, "width": 82} -->） |
| 依赖未满足 | 队列 blocked_deps | 不与任务 blocked、workspace queued 混同（B:2106–2153<!-- anchor: {"id": "def:_mark_blocked_deps", "offset": 0, "width": 47} -->） |
| 同仓被占 | 回 queued，error 记 blocked_workspace | 等待是正常调度结果（D:811–824<!-- anchor: {"text": "        # PM #3154: non-git projects retain workspace mutex. Git worktrees may run concurrently.", "offset": 0, "width": 13} -->） |

部分成功将队列置 partial_success、PM todo/doing 转 review，并使用独立 ATR-PARTIAL_SUCCESS 块。不得将其并入全成功（B:3061–3111<!-- anchor: {"text": "        \"**队列状态**: partial_success\",", "offset": 0, "width": 50} -->、4551–4553<!-- anchor: {"text": "# ── helpers ──────────────────────────────────────────────────────────────────", "offset": 0, "width": 2} -->）。
本文没有改变 PM 的业务关闭权。最终 done 应由有权验收者按项目流程决定。

### 报告、notes 与重试

- loop_dir 根由 PM_LOOP_RUNS_DIR 决定，默认 PM 仓 data/loop_runs。每轮队列保留自身绝对路径（B:42<!-- anchor: {"id": "assign:_LOOP_RUNS_DIR", "offset": 0, "width": 0} -->、5062–5063<!-- anchor: {"text": "    if len(notes.strip()) < 30:", "offset": 0, "width": 1} -->）。
- 交接最小证据：PM ID、task_uuid、队列状态、workspace、loop_dir、提交、实际验收命令/退出码、reviewer 结果。缺项明确报缺。
- 队列结果 JSON 与磁盘报告相互核对。PM notes 是摘要，不替代原始报告和真实 git 变更。
- notes 块边界为 `<!-- ATR-{key}-BEGIN -->` 与 `<!-- ATR-{key}-END -->`，key 包括 DONE、FAILED、PARTIAL_SUCCESS，前置失败另用 PRECONDITION_FAILED（B:4551–4570<!-- anchor: {"text": "# ── helpers ──────────────────────────────────────────────────────────────────", "offset": 0, "width": 19} -->、3951<!-- anchor: {"text": "        _send_feishu_notification(conn, task_id, body)", "offset": 0, "width": 0} -->、4029<!-- anchor: {"text": "    _upsert_notes_section(conn, task_id, \"PRECONDITION_FAILED\", body)", "offset": -2, "width": 0} -->）。
- upsert 仅替换同类型块，异类型块继续并存。当前读者必须结合队列与时间判断最新结果（B:4556–4570<!-- anchor: {"text": "    queue_id: int,", "offset": 0, "width": 14} -->。V:698<!-- anchor: {"text": "**遗留瑕疵（同一类，两张卡都有）**：notes 里 `ATR-DONE` 与历史 `ATR-FAILED` **并存**，读卡人得自己判断哪块最新。状态本身正确，但会误导。留作后续窄项。", "offset": 0, "width": 0} -->）。
- 重试前先读取既有提交与失败类型。T-5356 曾有真实提交却被计入其他任务的越界文件，不能据失败标签宣称零产出（V:619–637<!-- anchor: {"text": "**T-5356 还暴露了一个全新的、比前几个都阴的缺陷**：它的越界清单里 6 条是", "offset": 0, "width": 18} -->）。
- 派发前清旧报告是防止陈旧结果误触发，不等于长期归档。保留项与清理项见 B:2415–2444<!-- anchor: {"text": "# on old output. state.json, task_card.json, events.jsonl and logs/ are", "offset": 0, "width": 29} -->。
- **未实现提案**：每次归档保存卡、命令输出、worker/reviewer 报告、提交/差异与时间索引。保留策略需独立实现和恢复演练。
- [[UNVERIFIED: “11月10次失败仅剩5个 loop_dir” | 已查允许读取的 V:527–776<!-- anchor: {"text": "### 2026-12-02 12:05 缺陷 B 已修（本轮收口）", "offset": 1, "width": 249} --> 及 B:2415–2444<!-- anchor: {"text": "# on old output. state.json, task_card.json, events.jsonl and logs/ are", "offset": 0, "width": 29} --> | 未取得该历史盘点原始清单，不据此断言清理丢失比例]]

### 交接后的禁做项

- DSH 不复制队列轮询、不并行执行同一已派任务、不绕 G10/G12 重开 worker。
- 不把“已入队/已受理”写成“已完成”。不把 exit 0 或提交存在替代 reviewer 与业务验收。
- 不把 permission denied、授权等待或人工中止当成普通失败自动重试。
- PM 写回由持有写权限的 project 会话/bridge 承担。写作会话仅交付规范与待登记缺口。

## 已知缺陷与未覆盖面

| 状态 | 缺陷/边界 | 证据与当前处置 |
|---|---|---|
| 已修复（2026-12-12） | `doc` 格式卡不注入「提交是硬要求」，而 no-change 门的三档证据都不认「仓内改了但未提交」 | T-5377 实证：worker 写了 3 个文件、内容真在盘上，只因未 commit 被判 `rc=3`。`_COMMIT_DISCIPLINE_FORMATS`（`bridge.py:727`）不含 `doc`；门在 `_core.py:17462`。修法是把 `"doc"` 加进该集合，但 doc 路线被 #2622/#4438 冻结，须先裁决。修复证据：`_COMMIT_DISCIPLINE_FORMATS` 现已包含 doc，修复提交为 PM 项目 project_management 的 4871792；冻结路线不受影响——`doc_pipeline` 与 `doc_fix` 两种 output_format 都不是 doc，且在 `build_task_card` 中提前 return，不经过 `apply_card_discipline`。但**注入子句只是必要条件**：T-6585 同日实跑证明，加了子句后 doc 卡仍会死在判决层——完盘检查用裸 `Path(f).exists()` 按 dispatcher 的 CWD 解析相对 `output_files`，跨仓库卡一律判缺；该第二处缺陷由 `bc026bc` 修复（`_output_file_on_disk` 按卡上 `workspace_path` 解析），修复后同一张卡 18:20 取到 `done`。读本节时请注意两处修复缺一不可。 |
已记入撰写规范（2026-12-12） | 负向 AC 写成 `grep -c … && grep -c …`，通过时必然非零退出 | T-5132 实证：4 条 AC 全做到并提交 `f7e2c7ab`，验收命令因第二个 `grep -c` 命中 0（退出 1）整体 `exit=2` 被判失败。正解见 §verification「两个必然失败的 verification 写法」① |
已记入撰写规范（2026-12-12） | 卡的 `workspace_path` 与产出物该落的仓不一致 | T-5377 实证：instruction 类产物被写到 `~/opt/copilot-agents`（应为 `~/opt/dsh-content`），worker 未提交，产物靠上游搬运才没丢。判据见同节 ② |
| 已修复，主调用路径 | 建卡器缺仓库视野导致路径臆造 | V:573–596<!-- anchor: {"text": "2. **新证据（正/负）**：**正**——`_repo_file_listing` 已实现并实测生效：T-4479 的 in_scope 由「3/7 幻觉路径（`src/agent_task_runner/loop_kit/*`）」变为 **0 条不存在**，T-5347/T-5356 的 `AC 越界` 与 `validate.py` 幻觉命令同时消失；7 条新测试通过、语义变异 **4/4 KILLED**、定向回归 773 passed。**负**：中途发现我的端到端测试曾**假通过**（notes 里本就含目标路径），已改成 notes 不含路径并重新用变异杀死；全量 11 failed 需确认全是既有。", "offset": 0, "width": 23} --> 的 bad9ae7。dispatcher 传 repo_root，卡作者仍先查路径 |
| 未修复，另一入口 | PM 写工具调用 build_task_card 不传 repo_root | W:2775<!-- anchor: {"text": "                    \"assignee\": row[1] or \"\",", "offset": 0, "width": 0} -->。不能把主路径修复外推为所有入口已修 |
| 已修复，范围有限 | 外部任务显式标记的提交误算本卡越界 | V:630–637<!-- anchor: {"text": "### 2026-12-02 21:15 缺陷 3（并发误归因）已修（commit `1938611`，PM T-6170）", "offset": 0, "width": 7} --> 的1938611。仅覆盖明确标其他任务的提交 |
| 未修复/未覆盖 | 无任务标记的外部提交、通用附带改动 | V:637–646<!-- anchor: {"text": "**关键设计（防 fail-open）**：刻意**不用**「不含本任务号即他人」——worker 忘写 `#T-<id>` 时，它自己的越界文件会被当成本他人产出而放行。无任务号的提交一律留在判定内；card 无 `task_id` 或拿不到提交信息时退回原全量 diff。", "offset": 0, "width": 9} -->。锁文件例外不等于通用 scope 豁免 |
| 已修复，证据为试点 | workspace 列与旧 notes 门口径不一致 | D:516–523<!-- anchor: {"text": "    # 判定口径对齐（2026-12-02，T-5485 试点实测）：`_resolve_project_dir` 把", "offset": 0, "width": 7} -->。V:696<!-- anchor: {"text": "**结论**：`bad9ae7`（仓库视野）+ workspace 列口径 + `1938611`（并发归因）三处修复**首次被真卡端到端验证通过**，且把裁决准确率从 1/4 拉到 2/2。样本小（n=2），方向明确。", "offset": 0, "width": 0} -->。不意味着隔离外部 agent |
| 未修复 | ATR-DONE 与旧 ATR-FAILED 并存 | B:4556–4570<!-- anchor: {"text": "    queue_id: int,", "offset": 0, "width": 14} -->。V:698<!-- anchor: {"text": "**遗留瑕疵（同一类，两张卡都有）**：notes 里 `ATR-DONE` 与历史 `ATR-FAILED` **并存**，读卡人得自己判断哪块最新。状态本身正确，但会误导。留作后续窄项。", "offset": 0, "width": 0} -->。读最新队列结果，不凭块是否存在判断 |
| 未实现 | 开始时 PM doing/ATR-START 登记 | B:2447–2556<!-- anchor: {"id": "def:_mark_atr_started", "offset": 0, "width": 109} -->、D:871–877<!-- anchor: {"text": "            proc = dispatch_atr(entry, worktree[\"path\"] if worktree else project_dir)", "offset": 0, "width": 6} -->。第7节仅为提案 |
| 未修复 | glob 计数用 PM 根而非任务仓，且含 * 均检查 | D:644–652<!-- anchor: {"text": "    root = _os.environ.get(\"PM_DISPATCH_ROOT\", \"/home/gw/opt/project_management\")", "offset": 0, "width": 8} -->。提交者在任务仓另核，不声称门已正确覆盖跨仓 |
| 未覆盖 | AC 四槽、人工比例、端到端充分性未在卡契约强制 | B:267–293<!-- anchor: {"text": "硬性格式要求（违反会导致下游任务卡契约校验失败）:", "offset": 0, "width": 26} --> 对比447–478。人工清单不能冒充机器保证 |
| 未统一 | output_format 描述含 script，但 schema 六值不含 | B:258–265<!-- anchor: {"text": "请确定 output_format（从以下选择，不要自己编造）：", "offset": 0, "width": 7} -->、305<!-- anchor: {"text": "  \"output_files\": [\"<预期产出的文件路径>\"],", "offset": -1, "width": 0} -->。模板采用六值，不否认兼容分支 |
| 未统一 | py_compile 可填命令却不算行为核验 | B:282<!-- anchor: {"text": "- **给出可执行的核验手段**。in_scope 含代码改动时，verification 或 constraints 必须给出一个能真正区分「做完」与「没做」的命令。**只有符号存在性的命令不算核验**：`grep -c \"<符号>\" >= N`、`python3 -m json.tool <文件>`、`test -f <路径>`、`py_compile` 这类只能证明「文件在/语法对」，不能证明「行为对」，一律视为无核验手段。", "offset": 0, "width": 0} -->、291<!-- anchor: {"text": "- 正例：`\".venv/bin/python -m pytest tests/test_check_x.py -q\"`（in_scope 含 tests/test_check_x.py）、`\"python3 scripts/check_x.py --check\"`（in_scope 含 scripts/check_x.py）、`\".venv/bin/python -m py_compile src/foo/bar.py\"`（in_scope 含该文件）。", "offset": 0, "width": 0} -->。补行为判据，不以编译通过收口 |
| 未覆盖 | AC 路径正则不是完整路径解析器，scope glob 覆盖有宽松回退 | D:670–768<!-- anchor: {"id": "assign:_SCOPE_GLOB_RE", "offset": 1, "width": 98} -->。无拒因不是完整范围证明 |
| **已确认缺陷，两条独立**（2026-12-12 实测） | **中文文件名必然被判 scope 越界**：① `_changed_paths_since`（K:11443）调 `git diff --name-only` 未关 `core.quotepath`，非 ASCII 路径返回成 `"…\346\212\245…"` 转义串；② `_looks_path_shaped`（K:11478）末端 `not any(CJK)` 把中文 in_scope 条目当散文跳过。两条各自都足以让卡判越界 | 真实事故：T-4542（queue id=317，2026-12-12 10:05）。worker 只改了 `.github/plans/4542-报告外发内容分层与质量门禁改进清单-2026-12-03.md`——**该路径逐字在卡的 in_scope 里**，8 条 AC 全 passed、commit 干净（1 file changed, 242 insertions）——仍 `rc=10` 判越界，整轮 `single_round_failed`。用 ATR 自身函数复现：`_card_scope_violations(card, [转义串])` 返回越界；**即使把 git 换成真 UTF-8 路径，中文 in_scope 条目仍匹配不上**（B 缺陷独立成立）。推论：`in_scope` 里写中文文件名 = 该卡必然失败；处**未修**，修复中 |
| 未验证 | 归档保留期、历史目录完整率及恢复能力 | 历史统计缺原清单。B:2415–2444<!-- anchor: {"text": "# on old output. state.json, task_card.json, events.jsonl and logs/ are", "offset": 0, "width": 29} --> 只证明派发前清理逻辑 |
| 未标定 | 可派粒度的文件数/分钟数上限 | 第3节 UNVERIFIED。不以单例耗时制定硬门 |

规范维护：改变门、字段或状态映射时，先改实现和测试，再逐条更新本文行号与真实反例。README 最后同步。
验收本文时须分别判“来源和结构齐备”与“足以指导接单”。不得用 lint 无报错代替独立内容审阅。

### 行号漂移的修法（2026-12-03 实证）

上游在引用区间**之前**插入或删除整段代码时，表内所有区间会整体平移。修法是**按原区间宽度平移**，不是按锚点重新划界。

- 先从一段未漂的引用求出位移量：`新起点 − 旧起点`；用其余各段复核，位移量应全部相等。2026-12-03 的 4 条漂移全部是插入 49 行，四段 delta 全等（`3530−3481`、`3623−3574`、`3586−3537`、`3597−3548`）。
- 再对每段套用同一位移量，保留原始起止宽度。**不要**把区间收窄到“锚点所在的那几行”——锚点只用来验证位移是否可行，不用来重划语义边界。
- 反例（同日）：首版把 G1 从 34 行收窄成 14 行、G12 从 23 行收窄成 11 行，`should_enqueue_task` 的判据执行体与 `IntegrityError` 兜底段被切在区间外。锚点仍在区间内、检查照样报“一致”，但区间已不能覆盖该门判据。这是窄化后的**假绿**，与默认子集绿灯同类。
- 收口：`python3 scripts/check_intake_spec_drift.py --check` 返 0（默认核全量引用），并确认门引用条数未下降。改前把一条区间改回旧值、确认默认模式返 1 并点名该门，可验证检查本身仍有效。

