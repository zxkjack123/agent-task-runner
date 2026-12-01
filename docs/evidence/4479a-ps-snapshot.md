# #4479a — ps snapshot: terminal-state termination of the dispatched worker family

- Task: PM **#5485**（`在 loop_kit 中实现并按 backend 家族收敛「终局终止 worker 子树」能力`）
- Incident: **#4479a**（round 进入终局后 codex/claude/opencode 子进程族仍存活，孙进程继续持有 stdout/stderr 管道）
- Code under evidence: `src/loop_kit/_process_tree.py`（`terminate_process_tree` / `popen_tree_kwargs` / `iter_descendant_pids`），`src/loop_kit/_core.py`（`_finalize_process_tree` + 终局路径调用点）
- Host: Linux（`/proc` + `ps` 可用），Python 3.12.3，`.venv`

## 0. 家族覆盖裁定

| backend 家族 | 终局终止机制 | 本卡状态 |
|---|---|---|
| `codex` / `claude` / `opencode`（子进程族） | `start_new_session` + 进程组/PPID 子树 SIGTERM→SIGKILL | **已实现并验证**（本文档第 1–3 节） |
| `dsh-SDK`（in-process） | `DeepSeekHarness.close()`（`_core.py` 既有逻辑，本卡只加断言） | **已覆盖**：`tests/test_backend_family_termination.py` 两条断言（`harness.close` 被调用；`close()` 抛错不吞掉终局结果） |
| `dsh-CLI`（子进程形式的 dsh） | 独立通道 | **未覆盖，并入 #5483** |

> 上表最后一行是硬性记录：dsh-CLI 族不在本卡交付范围内，其进程回收由 **#5483** 验收；
> `tests/test_backend_family_termination.py::test_dsh_cli_family_is_documented_as_not_covered`
> 会在该标记被删除时变红。

## 1. 为什么只 kill 直接子进程不够

`Popen.terminate()` 只给直接子进程发 SIGTERM。实际派发的 CLI 会继续派生：

- shell 包装脚本、MCP shim 子进程、CLI 内部的 sub-agent 进程；
- 这些孙进程继承 stdout/stderr 的写端，直接子进程被杀后管道仍无 EOF，
  reader 线程在 `for raw_line in pipe` 上永久阻塞（PM #3346 已用 2s 上限兜住读取，
  但进程本身仍在跑）。

因此需要两种机制并用：

1. **进程组**：派发时 `start_new_session=True`，子进程成为 session/group leader，
   一次 `killpg` 覆盖未 `setsid()` 的全体后代；
2. **子树枚举**：`/proc` 走 PPID + 同组两条边，覆盖 `setsid()` 逃逸的孙进程，
   以及 leader 已被 reap、但同组仍有成员的场景。

## 2. ps 快照（父 / 子 / 孙）

复现脚本（自包含，仅用 `sys.executable`）：
`terminate_process_tree` 前打印 `ps -o pid=,ppid=,pgid=,stat=,etime=,args=`，
随后调用一次 `terminate_process_tree(proc)`，再按 20 ms 轮询 3 个 PID 的消失时间点。

### 2.1 终局前（家族存活）

```text
# before terminate @ 2026-12-01T23:24:34.556Z (launcher/child/grandchild)
$ ps -o pid=,ppid=,pgid=,stat=,etime=,args= -p 106102,106103,106104
 106102  106101  106102 Ss         00:00 /home/gw/opt/agent-task-runner/.venv/bin/python /tmp/pt-evidence/launcher.py /tmp/pt-evidence/pids.json /tmp/pt-evidence/child.py /tmp/pt-evidence/grandchild.py
 106103  106102  106102 S          00:00 /home/gw/opt/agent-task-runner/.venv/bin/python /tmp/pt-evidence/child.py /tmp/pt-evidence/pids.json /tmp/pt-evidence/grandchild.py 1
 106104  106103  106104 Ss         00:00 /home/gw/opt/agent-task-runner/.venv/bin/python /tmp/pt-evidence/grandchild.py 1
```

读法：

- `106102` 是派发出去的 leader，`PGID=106102=PID`，`stat=Ss`（session leader）——
  即 `popen_tree_kwargs()` 建立的独立进程组；
- `106103` 是直接子进程，仍在 leader 的组里（`PGID=106102`）；
- `106104` 是孙进程，`PGID=106104`，`PPID=106103`：它自己调用了 `setsid()`，
  **单靠 `killpg(106102)` 打不到它**，只能靠 PPID 子树枚举命中——
  这正是本卡要求「覆盖孙进程」的判别点。

### 2.2 终局调用

```text
$ python -c 'terminate_process_tree(proc)'  # grace=1.0s timeout=5.0s

returned pids signalled = [106102, 106103, 106104] at 2026-12-01T23:24:34.731Z (elapsed 96 ms)
```

### 2.3 消失时间点（5 s 预算内）

| pid | 角色 | `terminate_process_tree()` 返回后的状态 |
|---|---|---|
| 106102 | launcher（父） | <= 0.096 s（函数返回时已不存在） |
| 106103 | child（子） | <= 0.096 s（函数返回时已不存在） |
| 106104 | grandchild（孙，`setsid` 逃逸） | <= 0.096 s（函数返回时已不存在） |

### 2.4 终局后（ps 同一组 PID 为空）

```text
# after terminate @ 2026-12-01T23:24:34.731Z
$ ps -o pid=,ppid=,pgid=,stat=,etime=,args= -p 106102,106103,106104

```

`ps` 无输出 = 三个 PID 都不存在；`kill` 调用耗时 **0.096 s**，远低于 **5 s** 终局预算。

## 3. 单测命令与结果摘录

```text
$ cd /home/gw/opt/agent-task-runner
$ .venv/bin/python -m pytest tests/test_process_tree_termination.py -q
.........                                                                [100%]
9 passed in 7.44s

$ .venv/bin/python -m pytest tests/test_backend_family_termination.py -q
.........                                                                [100%]
9 passed in 6.51s
```

判别性用例（任一实现回退即该家族变红）：

| 用例 | 断言的能力 |
|---|---|
| `test_process_tree_termination.py::test_popen_tree_kwargs_makes_the_child_a_group_leader` | 派发子进程 `PGID == PID` 且不等于 orchestrator 自身组 |
| `test_process_tree_termination.py::test_terminate_process_tree_kills_three_generations` | 父/子/孙 3 个 PID 全部消失 |
| `test_process_tree_termination.py::test_terminate_process_tree_reaps_setsid_escapee` | `setsid()` 逃逸到独立组的孙进程仍被杀 |
| `test_process_tree_termination.py::test_terminate_process_tree_reaps_group_after_leader_was_reaped` | leader 已 reap、组内仍有成员时由 `killpg(leader_pid)` 收尾 |
| `test_process_tree_termination.py::test_daemonized_grandchild_found_after_its_parent_exits` | 中间层 `setsid()` 后立即退出 → 孙进程被 reparent 到 init，仅靠「记住的组」边仍能命中并在返回值中报告 |
| `test_process_tree_termination.py::test_terminate_process_tree_escalates_to_sigkill` | 父/子/孙全部忽略 SIGTERM 时，1 s grace 后 SIGKILL 仍清空 |
| `test_process_tree_termination.py::test_finalize_process_tree_from_terminal_path_reaps_family` | `_core._finalize_process_tree` 终局助手确实清空家族 |
| `test_process_tree_termination.py::test_blocked_stdout_reader_is_abandoned_and_family_reaped` | 孙进程持有管道时 collector 不阻塞（日志含 `abandoning blocked stdout reader`），且随后家族被杀 |
| `test_backend_family_termination.py::test_subprocess_family_spawns_dispatch_in_its_own_tree[codex|claude|opencode]` | `_run_auto_dispatch` 对三家族都传 `start_new_session=True` |
| `test_backend_family_termination.py::test_subprocess_family_terminal_helper_reaps_whole_tree[codex|claude|opencode]` | 三家族的终局助手清空父/子/孙 |
| `test_backend_family_termination.py::test_dsh_sdk_family_closes_harness_on_success` | `harness.close()` 在终局被调用一次 |
| `test_backend_family_termination.py::test_dsh_sdk_family_close_error_does_not_replace_terminal_outcome` | `harness.close()` 抛错时终局 timeout 结果不被替换/吞掉 |
| `test_backend_family_termination.py::test_dsh_cli_family_is_documented_as_not_covered` | 本文档保留 `dsh-CLI` + `未覆盖` + `#5483` 标记 |

### 3.1 充分性抽样（语义变异，逐条实跑）

| 变异 | 结果 |
|---|---|
| 去掉组内成员边（只留 PPID 边） | KILLED — `test_daemonized_grandchild_found_after_its_parent_exits` 红 |
| 去掉 SIGKILL 升级（只发 SIGTERM） | KILLED — `test_terminate_process_tree_escalates_to_sigkill` 红 |
| 派发 spawn 去掉 `**popen_tree_kwargs()` | KILLED — 三家族 `test_subprocess_family_spawns_dispatch_in_its_own_tree` 全红 |
| dsh 成功路径不再调用 `harness.close()` | KILLED — `test_dsh_sdk_family_closes_harness_on_success` 红 |
| 证据文档删除 `dsh-CLI` 标记 | KILLED — `test_dsh_cli_family_is_documented_as_not_covered` 红 |
| `_finalize_process_tree` 退化为 `proc.terminate()` | KILLED — `test_finalize_process_tree_from_terminal_path_reaps_family` 红 |

## 4. 终局调用点（`src/loop_kit/_core.py`）

| 位置 | 场景 |
|---|---|
| `_collect_streamed_process_output` timeout 分支 | 派发超时：家族级 kill，顺带解除管道占用 |
| `_terminate_subprocess_on_interrupt` | 派发中 Ctrl-C |
| `_outer_interrupt_handler` | 外层 loop 收到 SIGINT/SIGTERM |
| `_run_multi_round_via_subprocess`：轮次启动前的陈旧进程清理、每轮 `finally`、整体 `finally` | 轮次终局 / 中断 / 异常退出 |

`_finalize_process_tree(proc, context=...)` 是这些终局路径的统一入口：
先 `terminate_process_tree`（组 + 子树，SIGTERM → 1 s 后 SIGKILL，硬上限 5 s），
再 `proc.wait()` 收尸，避免僵尸留在调用方进程表里。

### 4.1 分层边界（为什么只给「派发出去的 worker CLI」开新 session）

- `_run_auto_dispatch` 里 spawn 的 worker/reviewer CLI 用 `start_new_session=True`（`popen_tree_kwargs()`）：
  它们是真正会派生孙进程的一层，独立成组后 `killpg(worker_pid)` 一击覆盖整族，也不会误伤终端的进程组。
- 外层 `--single-round` 子进程**不**新开 session，继续留在 orchestrator 的组里：
  这样终端/编排器对整组发信号时仍能先打到它，再由它的 `finally` 走 `_finalize_process_tree`
  收掉 worker 家族（worker 自己的组会被 PPID 子树枚举发现并 `killpg`）。
  `test_orchestrator.py` 里 5 条依赖「`killpg(orchestrator 组)` 能覆盖 single-round 子进程」的
  历史用例据此保持绿色。

## 5. 局限与降级

- **Windows**：无 `killpg`/`/proc`，降级为 `taskkill /PID <pid> /T /F` + `Popen.terminate()`；
  Windows 分支未被本机实测覆盖（此主机为 Linux）。
- **非 Linux POSIX**：无 `/proc` 时用 `ps -A -o pid=,ppid=,pgid=,stat=` 枚举。
- **`dsh-CLI` 族**：**未覆盖，并入 #5483**（见第 0 节）。
