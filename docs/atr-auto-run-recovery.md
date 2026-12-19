# ATR auto-run preflight 失败恢复 Runbook

面向运维者。适用对象：PM 任务打了 `auto-run` / `auto` / `autonomous` 标签后进入 `auto_task_queue`，但在 dispatcher 派发前被确定性 preflight 拦截，任务卡停在失败状态。本文档为可复用操作手册，文档自身路径：`docs/atr-auto-run-recovery.md`。

> 只读纪律：本文所有示例命令均为只读查询。不要用 SQL 直接写 PM 数据库或改队列行；第 1、2 步通过 PM 的正常任务编辑通道完成，第 3 步通过既有 auto-dispatcher 入口完成。

**一句话结论**：两条根因是「旧队列行 task_card_json 是旧快照，不会自动刷新」与「失败处理会把 tasks.status 改成 review，而 should_enqueue_task 只接受 todo/doing」；恢复顺序固定为：删除 notes 顶部 ATR-FAILED 块 → 把 status 复位 todo、progress 置 0（保留 tags/workspace）→ 触发 auto-dispatcher 并确认生成新队列行且 preflight 通过。禁止事项：不要直接修改已失败的队列行；不要用事后回填的 dispatch_input_fingerprint 反推当时状态。

## 症状

满足下列任一组合时，按本 runbook 处理：

- PM 任务 `tasks.status` 变成 `review`，而任务本身并没有真正跑完 worker/reviewer。
- `auto_task_queue` 中该任务最新一行状态为 `failed`，`error` 以 `preflight:` 开头（例如缺少 workspace、`in_scope` 为空/路径不存在、AC 路径不在 `in_scope`、递归 glob、验收期望不可观测等）。
- `tasks.notes` 顶部出现失败回写块：

  ```markdown
  <!-- ATR-FAILED-BEGIN -->
  ...
  <!-- ATR-FAILED-END -->
  ```

- 运维已经改过 `tasks.notes`（例如补了 workspace、改了 AC 或 scope），但重新触发后仍然被同一拒因拦住，或根本不再入队。
- 队列里只有旧的失败行，没有新的 `queued` / `running` 行；`task_id` 单飞不会阻止新建行，但失败处理与旧快照会让恢复看起来「什么都没发生」。

### 两条根因（先理解再动手）

1. **旧队列行 `task_card_json` 是旧快照，不会自动刷新。**
   dispatcher 入场时按 `task_id` 取最新队列行的 `task_card_json` 作为建卡结果，preflight 各门（G3–G8、G13 等）检查的也是这份快照里的 `in_scope`、`constraints`、`acceptance_criteria` 等字段。该字段在入队时生成并落盘，之后修改 PM 任务的 `notes` 不会回写历史队列行。因此只改 notes、不改触发条件，preflight 仍会拿旧快照反复拒绝。
2. **失败处理会把 `tasks.status` 改成 `review`，而 `should_enqueue_task` 只接受 `todo`/`doing`。**
   preflight 拦截后 dispatcher 调用失败处理：把队列行置为 `failed`、在 notes 顶部写入 `ATR-FAILED` 块，并把任务状态从 `todo`/`doing` 改成 `review`。之后 dispatcher 的回扫只扫描 `status IN ('todo','doing')` 的任务，而 `should_enqueue_task()` 的判据之一也是 `status in ("todo", "doing")`（同时要求存在执行信号标签 `auto-run`/`auto`/`autonomous`、排除硬排除标签、assignee 合规、notes 去空白长度 ≥30）。所以即使 notes 已经修好，状态停在 `review` 就永远不会再被入队。

## 判据

先只读确认属于本场景，再做恢复。判据缺一不可（尤其要确认最新队列行确实是 preflight 失败，而不是 worker 内部失败或 workspace 互斥）：

| 检查项 | 判据 | 说明 |
|---|---|---|
| 任务状态 | `tasks.status = 'review'`（历史失败后常见） | 失败处理已把状态从 `todo`/`doing` 改走；`should_enqueue_task` 会因此返回 `False` |
| 队列最新行 | 最新队列行 `status = 'failed'` 且 `error` 以 `preflight:` 开头 | 这是 dispatcher 的 preflight 拒因，不是 worker 执行失败 |
| notes 失败块 | notes 顶部存在 `ATR-FAILED` 块（`<!-- ATR-FAILED-BEGIN -->` … `<!-- ATR-FAILED-END -->`） | 失败处理回写；旧块可能与其他 `ATR-*` 块并存 |
| 卡快照 | 最新队列行 `task_card_json` 中的 `acceptance_criteria` / `in_scope` / `constraints` 与当前 notes 不一致或仍是修前内容 | 说明 `task_card_json` 仍是旧快照，需要让 dispatcher 从当前 notes 重建新行 |
| 资格标签 | `tasks.tags` 仍含 `auto-run` / `auto` / `autonomous` 之一，且无 `blocked` / `auto-agent` 等硬排除标签 | 复位状态时不要丢 tags |
| workspace | `tasks.workspace` 或 notes 中的 `workspace:` 指令仍有效 | 若因 workspace 相关 preflight 失败，先在 notes/工作区声明里修正，再恢复派发 |
| 队列活跃性 | 该 `task_id` 没有 `queued` / `running` / `blocked_deps` 活跃行 | 若已有活跃行，先查活跃行为何未推进，不要重复入队 |

**不适用本 runbook 的情形**：

- 最新队列行错误是 `PRECONDITION-FAILED`、workspace 互斥（`blocked_workspace=`）或 out-of-scope/worker 执行失败——按各自故障处理。
- 任务永远无法通过 `should_enqueue_task`（例如缺少执行信号标签或 notes 过短）——先修卡资格，而不是反复重置状态。

## 三步恢复

严格按顺序执行。第 1、2 步在 PM 任务的正常编辑通道里完成（不直接写库、不直接改旧队列行），第 3 步触发既有 auto-dispatcher。

### 第 1 步：删除 notes 顶部的 `ATR-FAILED` 块

- 在 PM 任务编辑界面/授权写通道中打开该任务 notes。
- 找到顶部的整段失败块，从 `<!-- ATR-FAILED-BEGIN -->` 删除到对应的 `<!-- ATR-FAILED-END -->`（包含起止标记行）。保留其余 notes 正文、`in_scope`、`acceptance_criteria` 等槽位。
- 同一次编辑中，按实际拒因修正 notes 里的登记内容（例如补 `workspace:` / workspace 列、修正 `in_scope` 路径与 AC 引用路径、消除递归 glob、修正验收命令与期望输出）。只删 `ATR-FAILED` 块而不修正真正的拒因，下一次 preflight 会以相同原因再次失败。
- 不要删除 `tags` 中的执行信号标签，不要清空 `workspace`。

### 第 2 步：把 `status` 复位 `todo`、`progress` 置 `0`（保留 `tags` / `workspace`）

- 在同一 PM 任务更新通道中，将任务状态改回 `todo`，进度设为 `0`。
- 明确保留原有 `tags`（至少保留 `auto-run`/`auto`/`autonomous` 信号标签）与 `workspace` 列/notes 中的 workspace 声明。
- 不要改变标题、project、assignee 等无关字段；不要通过 SQL 直接更新 `tasks`。
- 完成本步后，只读检查应看到：`tasks.status = 'todo'`、`progress = 0`，且 `should_enqueue_task` 的其余前提仍满足。

### 第 3 步：触发 auto-dispatcher 并确认生成新队列行且 preflight 通过

- 触发方式（二选一，均通过既有派发入口，不要手工往队列插行）：
  - 等待 `auto-dispatcher.timer` 的下一个 tick（默认每 5 分钟回扫一次 `todo`/`doing` 任务并调用 dispatcher）；
  - 由有权运维按既有变更流程触发一次 dispatcher tick（本 runbook 的示例命令全部只读，不提供写库或改服务状态的命令）。
- dispatcher 回扫应识别到该任务（`status` 已复位、无活跃队列行、`should_enqueue_task` 通过、`_should_reenqueue` 判为可重新入队），用**当前 notes** 重新生成 `task_card_json`，并插入一条新的队列行（新的 queue id 与 task_uuid）。
- 验证新队列行已生成且 preflight 通过：最新队列行不再处于 `failed`，`error` 不含 `preflight:`；随后的运行状态由 dispatcher 正常推进（`queued` → `running` → `done`/失败）。新队列行的 `task_card_json` 必须与当前 notes 的 `acceptance_criteria` 一致。
- 旧失败队列行保持原样作为历史记录，不修改、不删除；恢复证据由新行与新写入的 `ATR-START` 等块提供。
- 如果新行仍被 preflight 拒绝：读取新行 `error` 里的拒因，回到第 1 步修 notes（必要时重复复位状态并等待下一次 tick），不要改失败行。

## 不要做什么

- **不要直接修改已失败的队列行**：不要 `UPDATE auto_task_queue SET task_card_json=...`、不要把旧失败行状态改回 `queued` 或手工删除它。旧行是失败时的快照与审计证据；改它只会制造与 `tasks.notes` 脱节的历史记录，并绕过 dispatcher 的建卡与 preflight 流程。正确做法是让 dispatcher 基于当前 notes 生成新队列行。
- **不要用事后回填的 `dispatch_input_fingerprint` 反推当时状态**：该字段只在派发成功启动后写入；preflight 失败行可能为 `NULL`，也可能是后续脚本/人工事后回填的。它不能证明 preflight 失败当时卡里或 notes 里是什么内容。判断失败现场应只看该任务最新队列行的 `status`/`error`/`task_card_json`、时间戳以及 notes 顶部的 `ATR-FAILED` 块。
- 不要通过直接写 PM 数据库、删队列行、手工插入队列行来「绕过」入队与 preflight。
- 不要为了过 preflight 删除 `auto-run`/`auto` 标签、清空 workspace、关闭/修改 dispatcher 校验逻辑，或伪造 `dispatch_input_fingerprint`。
- 不要把状态复位成 `doing` 后不触发 dispatcher；状态必须能被回扫看到，且只有 `todo`/`doing` 才会进入入队判据。
- 不要在仍有 `queued`/`running`/`blocked_deps` 活跃行时重复触发派发（`task_id` 单飞会忽略重复入队，但先确认活跃行状态）。
- 不要用修改历史失败行 `task_card_json` 的方式来「修正快照」；快照只能由新队列行重建。

## 验证命令

以下命令**全部只读**：以 SQLite URI `mode=ro` 打开数据库，不写库、不启动服务、不改队列行。在 PM 仓根目录执行；数据库不在默认 `data/pm.sqlite` 时用 `PM_DB_PATH` 指定。把 `TASK_ID` 换成待核验的 PM 任务号（例如 `TASK_ID=1234`）。

```bash
TASK_ID=1234 python3 - <<'PY'
import json, os, re, sqlite3, sys
from pathlib import Path

task_id = int(os.environ["TASK_ID"])
db = Path(os.environ.get("PM_DB_PATH", "data/pm.sqlite"))
conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row

task = conn.execute(
    "SELECT id, status, progress, tags, workspace, notes FROM tasks WHERE id = ?",
    (task_id,),
).fetchone()
if task is None:
    sys.exit(f"T-{task_id} not found in tasks")

rows = conn.execute(
    "SELECT id, status, error, task_card_json, created_at, finished_at "
    "FROM auto_task_queue WHERE task_id = ? ORDER BY id DESC",
    (task_id,),
).fetchall()
if not rows:
    sys.exit(f"T-{task_id} has no auto_task_queue row")

latest = rows[0]
card = json.loads(latest["task_card_json"] or "{}")
notes = task["notes"] or ""
tags = {t.strip() for t in (task["tags"] or "").split(",") if t.strip()}

def notes_ac_items(text):
    lines = text.splitlines()
    start = None
    inline = ""
    for i, line in enumerate(lines):
        m = re.match(
            r"^\s*(?:#{1,6}\s+)?acceptance_criteria\s*(?:[:：]\s*(.*))?$",
            line, re.I,
        )
        if m:
            start = i
            inline = (m.group(1) or "").strip()
            break
    if start is None:
        return None
    body = [inline] if inline else []
    for line in lines[start + 1:]:
        if re.match(
            r"^\s*(?:#{1,6}\s+)?"
            r"(goal|in_scope|out_of_scope|acceptance_criteria|verification|"
            r"constraints|context_files)\s*(?:[:：]|$)",
            line, re.I,
        ):
            break
        body.append(line)
    items = []
    for raw in body:
        m = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$", raw)
        if m:
            items.append(m.group(1).strip())
        elif raw.strip():
            if items:
                items[-1] += "\n" + raw
            else:
                items.append(raw.strip())
    return [x.strip() for x in items if x.strip()]

checks = []
def check(name, ok, detail=""):
    checks.append((name, bool(ok), detail))

card_ac = card.get("acceptance_criteria") or []
notes_ac = notes_ac_items(notes)
check(
    "notes 已无 ATR-FAILED 块",
    "<!-- ATR-FAILED-BEGIN -->" not in notes
    and "<!-- ATR-FAILED-END -->" not in notes,
)
check(
    "status 在 todo/doing",
    task["status"] in ("todo", "doing"),
    f"status={task['status']} progress={task['progress']}",
)
check(
    "tags 保留执行信号",
    bool(tags & {"auto", "auto-run", "autonomous"}),
    f"tags={sorted(tags)}",
)
check(
    "workspace 保留",
    bool((task["workspace"] or "").strip())
    or bool(re.search(r"^\s*workspace\s*[:：]", notes, re.M)),
    f"workspace={task['workspace']!r}",
)

old_failed = [
    r["id"] for r in rows
    if r["status"] == "failed" and "preflight:" in (r["error"] or "")
]
check(
    "最新队列行不是 preflight 失败行",
    latest["status"] != "failed"
    and "preflight:" not in (latest["error"] or ""),
    f"latest id={latest['id']} status={latest['status']} error={latest['error']!r}",
)
if old_failed:
    check(
        "新队列行 id 大于旧失败行",
        latest["id"] > max(old_failed),
        f"latest={latest['id']} old_failed={old_failed}",
    )
check(
    "task_card_json 有 acceptance_criteria",
    len(card_ac) > 0,
    f"count={len(card_ac)}",
)
if notes_ac is None:
    missing = [a for a in card_ac if str(a) not in notes]
    check(
        "卡片 acceptance_criteria 与当前 notes 一致",
        bool(card_ac) and not missing,
        f"notes 无 acceptance_criteria 槽；missing={missing[:2]}",
    )
else:
    diff = [a for a in card_ac if a not in notes_ac] + [
        b for b in notes_ac if b not in card_ac
    ]
    check(
        "卡片 acceptance_criteria 与当前 notes 一致",
        card_ac == notes_ac,
        f"card={len(card_ac)} notes={len(notes_ac)}" + (f"; diff={diff[:2]}" if diff else ""),
    )
check(
    "task_card_json in_scope 非空",
    bool(card.get("in_scope")),
    f"in_scope={card.get('in_scope')}",
)

for name, ok, detail in checks:
    print(("PASS" if ok else "FAIL"), "-", name, f"({detail})" if detail else "")
if not all(ok for _, ok, _ in checks):
    sys.exit(1)
print(f"OK: T-{task_id} 最新队列行 id={latest['id']} status={latest['status']}")
PY
```

### 检查清单（逐项勾选）

- [ ] 已确认最新队列行 `status='failed'` 且 `error` 以 `preflight:` 开头（属于本 runbook 场景）。
- [ ] 已删除 notes 顶部 `ATR-FAILED` 块（`<!-- ATR-FAILED-BEGIN -->` 至 `<!-- ATR-FAILED-END -->`），并按实际拒因修正 notes。
- [ ] 已把 `tasks.status` 复位为 `todo`、`progress` 置 `0`，且 `tags` 仍含 `auto-run`/`auto`/`autonomous`，`workspace` 保留。
- [ ] 已触发 auto-dispatcher，并确认生成**新**队列行（新 id、新 task_uuid）而不是复用旧失败行。
- [ ] 新队列行 `error` 不含 `preflight:`，且任务已越过 preflight 进入正常生命周期。
- [ ] 新队列行 `task_card_json` 的 `acceptance_criteria` 与当前 `tasks.notes` 的 `acceptance_criteria` 完全一致（上面的只读脚本必须全部 `PASS`）。
- [ ] 旧失败队列行保持原样（仍为 `failed`，原 `task_card_json`/`error` 未改）。
- [ ] 全程未直接写 PM 数据库、未改队列行、未用回填的 `dispatch_input_fingerprint` 推断失败时状态。
