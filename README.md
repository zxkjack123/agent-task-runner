# Loop Kit — Let AI Write Code, Then Review Itself

[![ci](../../actions/workflows/loop-ci.yml/badge.svg)](../../actions/workflows/loop-ci.yml)

**You describe the task. AI writes the code. AI reviews the code. Repeat until it's right.**

Most AI coding tools stop after generating code. Loop Kit closes the loop — a PM agent coordinates a Worker AI that writes code and a Reviewer AI that validates it, iterating automatically until the code passes or you step in.

## The Problem

AI coding assistants are great at writing code, but someone still has to review the output, catch edge cases, and iterate on feedback. That "someone" is usually **you** — which defeats the point.

## The Solution

```
You describe the goal → PM agent creates the task card → Worker writes → Reviewer validates → ... → ✅ Approved
```

| What | Before | With Loop Kit |
|------|--------|---------------|
| Writing | Manual or AI-assisted | Worker AI, scoped to your task |
| Reviewing | You or a teammate | Reviewer AI, against your criteria |
| Iterating | Back-and-forth PR comments | Automatic, until approved or max rounds |
| Tracking | Scattered across PRs & chats | Structured state, full audit trail |

## ✨ Why Teams Use Loop Kit

- **Ship faster** — Eliminate the manual review bottleneck
- **Consistent quality** — Your standards enforced every time, no fatigue
- **Full audit trail** — Every round, every decision, every diff logged
- **Works with your tools** — Codex, Claude, or OpenCode. Git-native
- **Scales with complexity** — Multi-lane execution, dependency-aware task graphs
- **Zero lock-in** — Open source, extensible backend registry, your data stays in your repo

## Quick Start

```bash
# 1. Initialize
loop init

# 2. (optional) Pre-index for faster context
loop index

# 3. Create a task card, then run
loop run --task .loop/task_card.json --auto-dispatch --worker-backend codex --reviewer-backend codex
```

**Prerequisites:** Python >= 3.11, Git repo, at least one AI backend ([codex](https://github.com/openai/codex), [claude](https://docs.anthropic.com/en/docs/claude-code), or [opencode](https://opencode.ai)).

**Your only job is to define the goal — the PM agent generates the task card for you:**

```json
{
  "task_id": "T-001",
  "goal": "Add input validation to user registration endpoint",
  "in_scope": ["src/api/auth.py", "tests/test_auth.py"],
  "out_of_scope": ["UI changes"],
  "acceptance_criteria": [
    "Email format validated",
    "Password strength enforced",
    "Tests cover edge cases"
  ]
}
```

That's it. Loop Kit handles the rest. Run `loop status --tree` anytime to see where things stand.

## Deep Dive

<details>
<summary><strong>How It Works</strong></summary>

Each round:

1. **Worker AI** reads the task card and writes code
2. **Reviewer AI** checks the output against acceptance criteria
3. If changes are needed, the loop repeats (up to `--max-rounds`)
4. When approved, you get a clean diff and full audit trail

```
Round 1: Worker → Reviewer → changes_required
Round 2: Worker → Reviewer → approve ✅
```

All state is tracked in `.loop/`:

| File | What it tells you |
|------|-------------------|
| `state.json` | Current round, status, decisions, and active `run_id` |
| `logs/feed.jsonl` | Full event log |
| `archive/{task_id}/` | Artifacts from every round |

</details>

<details>
<summary><strong>Architecture</strong></summary>

### Components

```
                         ┌──────────────────────┐
                         │   orchestrator.py     │  facade (re-exports)
                         │   (public API)        │
                         └──────────┬───────────┘
              ┌─────────────────────┼─────────────────────┐
              ▼                     ▼                     ▼
     ┌────────────────┐   ┌────────────────┐   ┌────────────────┐
     │ exceptions.py  │   │   paths.py     │   │   state.py     │
     │ (leaf)         │   │   (leaf)       │   │ → exceptions,  │
     │                │   │                │   │   paths        │
     └────────────────┘   └────────────────┘   └────────────────┘
     ┌────────────────┐   ┌────────────────┐   ┌────────────────┐
     │ file_bus.py    │   │ dispatch.py    │   │ session.py     │
     │ → exceptions,  │   │ → exceptions,  │   │ → exceptions,  │
     │   paths        │   │   paths,       │   │   paths, state │
     │                │   │   session      │   │                │
     └────────────────┘   └────────────────┘   └────────────────┘
     ┌────────────────┐   ┌────────────────┐   ┌────────────────┐
     │ config.py      │   │ prompts.py     │   │ knowledge.py   │
     │ → exceptions,  │   │ → paths,       │   │ → paths        │
     │   paths        │   │   config       │   │                │
     └────────────────┘   └────────────────┘   └────────────────┘
     ┌────────────────┐   ┌────────────────┐
     │ git_helpers.py │   │   _core.py     │
     │ → exceptions,  │   │ (full impl,    │
     │   paths        │   │  internal)     │
     └────────────────┘   └────────────────┘

                     ┌──────────┐
                     │   PM     │  orchestrator (facade)
                     │(outer)   │
                     └────┬─────┘
               ┌──────────┼──────────┐
               ▼          ▼          ▼
        ┌──────────┐ ┌──────────┐
        │  Worker  │ │ Reviewer │   (codex/claude/opencode subprocess)
        │(codex/   │ │(codex/   │
        │claude/   │ │claude/   │
        │opencode) │ │opencode) │
        └──────────┘ └──────────┘
```

**Module dependency DAG** (no circular imports):

```
exceptions (leaf) ──┐
paths (leaf) ───────┤
                    ├──→ state ──→ session ──→ dispatch
                    ├──→ file_bus
                    ├──→ config ──→ prompts
                    ├──→ git_helpers
                    └──→ knowledge ──→ prompts
```

`_core.py` contains the full implementation; each focused module re-exports its section's symbols from `_core`. The `orchestrator.py` facade re-exports from all modules and aliases `_core` via `sys.modules` to preserve test monkeypatching compatibility.

### File Bus Protocol

```
PM → Worker:   task_card.json / fix_list.json
Worker → PM:   work_report.json
PM → Reviewer: review_request.json
Reviewer → PM: review_report.json
```

`work_report.json` and `review_report.json` are identity-bound by `task_id` + `round` + `run_id`.  
`run_id` is generated once per loop run and persisted in `state.json`.

### State Machine

| State | Meaning |
|-------|---------|
| `idle` | No active contract |
| `awaiting_work` | Worker phase |
| `awaiting_review` | Reviewer phase |
| `done` | Terminal (approved, timeout, or blocked) |

Worker no-change (`head_sha == base_sha` after immutable OID resolution) is explicit:
- default: terminal `validation_failure` (`worker_noop_as_error=true`) — unless evidence gating is enabled (default) and cross-run historical evidence exists, in which case the round is accepted as `no_change_success` and the reviewer is skipped
- optional: terminal `no_change_success` and reviewer is skipped (`--worker-noop-as-success`)

### Worker no-change evidence gating

On the default failure path, a no-change round is only accepted as terminal success when **historical evidence from a previous run** exists. Evidence is evaluated in priority order, first hit wins:

| Priority | Source | Condition |
|----------|--------|-----------|
| P1 | `archive/<task_id>/r{N}_work_report.json` | `files_changed` non-empty |
| P2 | `archive/<task_id>/r{N}_state.json` | `outcome` is a terminal success, or any `round_details` entry has `review_decision == "approve"` |
| P3 | `state.round_details` (carry-forward) | an entry from a different round with `review_decision == "approve"` |
| P4 | bridge artifact evidence (PM side) | git commits/dirty files/output files/loop archive (consumed for `partial_success` rescue, not the done path) |

Exclusion rules:

- **Cross-run only**: artifacts and round details whose `run_id` equals the current run's `run_id` never count. A prior round of the *same* run is anti-correlated with "task already done" (the reviewer may have requested changes), so same-run evidence is always ignored.
- **Notes are not self-certifying**: a `notes`-only work report (e.g. "already done" from a previous noop) does not count by itself — it requires corroboration by a strong hit (P1/P2/P3), in which case the strong source decides.
- **Corrupt archives are skipped, never fatal**: reading archived artifacts is best-effort; malformed files are ignored without raising.

The verdict is recorded in `summary.json` as `round_details[].no_change_evidence` (`{source, round, run_id, detail}`).

Configuration:

- `--worker-noop-evidence-gating` — enable (default)
- `--worker-noop-no-evidence-gating` — disable; no-change without `--worker-noop-as-success` always fails
- `LOOP_WORKER_NOOP_EVIDENCE_GATING=false` — env kill-switch (same effect)

The two flags are mutually exclusive; the outer loop propagates the effective setting to inner single-round subprocesses. Note that the kill-switch flags only take effect for direct `loop_kit run` invocations — the ATR bridge dispatches a fixed command line and cannot inject them; to disable gating for ATR-managed tasks, revert the gating commit or change the bridge dispatch.

### ATR 可靠性机制

ATR 桥接（`python -m loop_kit run`）与 PM 队列之间由以下可靠性机制兜底：

- **preflight 门**：派发前确定性登记质量门，拦截跨仓库/缺 `workspace:` 指令等不满足派发条件的任务（[`docs/atr-intake-spec.md`](docs/atr-intake-spec.md) §1 逐门带 `文件:行号` 出处；摘要见下节）
- **dsh 构建 pin + 启动自检**：`loop_kit.dispatch.DSH_TARGET_BUILD` 显式钉住 dsh 构建（只读探针 `/home/gw/bin/dsh`），进程启动即打印实际版本与 profile；漂移时 stderr 输出 `dsh version mismatch` 并中止 dsh 通道（`python3 src/loop_kit/dispatch.py --dsh-selfcheck [--expect <ver>]`，矩阵见 [`docs/dsh-build-compatibility.md`](docs/dsh-build-compatibility.md)）
- **no-change 证据门控**：worker 无改动时仅凭跨 run 历史证据才判定为成功（见上节）
- **失败三分类**：outcome 按 transient / deterministic / infrastructure 三分类，transient 重试优先、deterministic/infrastructure 证据优先
- **孤儿终态感知**：孤儿守护进程感知已死的 worker PID，有终态信号即完成写回，真空孤儿才走重试/failed
- **队列→PM 双向状态回写**：loop 终态写回 `auto_task_queue`，再同步 PM 任务状态与飞书通知

Transition stale-key policy is explicit and validated before `state.json` persistence:

| Transition | Stale keys cleared | Required carry-forward | Forbidden residue |
|-------|---------|---------|---------|
| `bootstrap` | `outcome`, `failed_at`, `error`, `head_sha`, `round_details` | none | none |
| `prepare_round` | `outcome`, `failed_at`, `error`, `head_sha`, `round_details` | `round_details` (and optional `head_sha` carry-forward when resuming an in-flight round) | `outcome`, `failed_at`, `error` |
| `reviewer_changes_required` (retry) | `outcome`, `failed_at`, `error`, `head_sha`, `round_details` | `round_details` (and explicit `head_sha` carry-forward for next-round contract continuity) | `outcome`, `failed_at`, `error` |

If a transition tries to persist forbidden residue (for example stale `error` on a retry), the transition is rejected with a state error before any write.

#### preflight 门：六道硬门摘要

完整规范见 [`docs/atr-intake-spec.md`](docs/atr-intake-spec.md) §1「闸门表（规范核心）」。该节共 12 门
（G1–G12），其中**由代码确定性执行的 preflight 硬门是 6 道（源码记作 R1/R3/R4/R5/R6，R3 覆盖 G4 与 G5）**，
即 G3–G8；其余 6 门是入队资格、卡契约、仓根可解析、workspace 互斥、并发上限与 task_id 单飞，
判据在 bridge 与队列侧。实际判定顺序为 **G3→G4→G5→G7→G8→G6**，不是编号顺序；第一次返回的拒因不等于全部问题。

| 门 | 治什么 | 一步修法 |
|---|---|---|
| **G3** workspace 声明（R1） | notes 含跨仓库信号或项目外路径，却没有 workspace 声明 → 拦截 | 把任务仓根的绝对路径填进 `tasks.workspace`（不是往 notes 里补一句） |
| **G4** 卡生成失败（R3） | constraints 里带「卡生成失败/fallback 卡未从 notes 解析」→ 拦截 | 按真实任务重写 AC 并重新建卡，而不是只删告警 |
| **G5** scope 非空（R3） | 已加载卡的 `in_scope` 为空 → 拦截 | 列明产出文件与实现/测试文件 |
| **G7** 测试/替代核验（R5） | 有代码改动目标，但 scope 不含 tests、又没写「不得新建测试」、也没有可执行的替代核验 → 拦截 | 补对应 `tests/` 路径；确有理由时明写禁令或仓内已存在的核验命令 |
| **G8** glob 体积（R6） | `in_scope` 里含 `*` 的模式展开超过 1500 个命中 → 拦截 | 收窄为具体文件或目录，改逐文件列举 |
| **G6** AC 路径（R4） | AC 里正则提取到的路径没被 `in_scope` 覆盖 → 拦截 | 把确需改动/核验的路径补进 scope，或删掉无关 AC |

判据优先级：**代码实现 > 规范文档 > README**。三者冲突时以代码为准，并须同步修规范；
本表只是摘要，不构成判据来源。

规范里的 `文件:行号` 引用会随代码腐烂，所以有一条只读核验：

```bash
python3 scripts/check_intake_spec_drift.py --check                   # 默认核全部引用（含 G1/G2/G9–G12 与正文取证）；一致 exit 0，漂移 exit 1
python3 scripts/check_intake_spec_drift.py --check --preflight-only  # 只核六道 preflight 硬门 G3–G8；不覆盖 G1/G2/G9–G12
python3 scripts/check_intake_spec_drift.py --check --gate G7         # 只核一门（门 ID 拼错给 exit 2，不会打绿）
```

`--all-gates` 仍可用，是默认行为的兼容别名。

它解析规范 §1 门表的「权威实现（文件:行号）」列，逐条核对区间是否仍含该门的特征符号；
代码插入/删除行而规范行号没跟着改时会报 `规范 <门> 条 → 代码 <文件>:<起>–<止> 行已不含该符号 <符号>`。
规范变更流程是先改实现与测试、再逐条更新规范行号与真实反例，README 最后同步。

### Session Management

- **Quickstart**: Fresh context for cold starts (round 1)
- **Handoff**: Structured bridge every round for both roles
- **Warm resume**: Reuse backend sessions for low-latency continuation
- **Session rotation**: Set `--max-session-rounds` to intentionally rotate
- **Explicit invalidation contract**: both worker and reviewer sessions are cleared from one shared policy whenever task/round/run contracts drift or git base/head contract is no longer safe (including history rewrites/rewinds)
- **Strict rotation contract**: when `--max-session-rounds > 0`, only sessions with valid `started_round` are resumable; rotated/legacy entries are cleared before dispatch and persistence
- **Deterministic retry budget**: dispatch attempts are always bounded to `--dispatch-retries + 1` (invalid resume fallback consumes that same budget)

### Internal Dependency Diagnostics

`loop status --dependency-map` prints a lightweight internal dependency map for critical orchestrator sections:

- `dispatch` → `src/loop_kit/dispatch.py`
- `session` → `src/loop_kit/session.py`
- `file-bus` → `src/loop_kit/file_bus.py`
- `state` → `src/loop_kit/state.py`

The `_SECTION_OWNERSHIP_MAP` and `_SECTION_MODULE_PATHS` in `orchestrator.py` map section names to their owning module files. The diagnostic includes owner symbols, upstream dependencies, and core contracts, plus an integrity line that flags missing symbols after refactors.

### Integration Lane (Deterministic Merge V1)

When `lanes` run in parallel, Loop Kit adds an explicit internal integration lane before reviewer handoff:

- Lanes are merged in deterministic `lane_execution_order` (stage order, then task-card declaration order).
- Merge policy: ordered replay of each lane commit chain (`base..lane_head`) via `git cherry-pick` onto the integration head (rebase-style replay).
- Deterministic preflight runs before replay and reports likely lane conflicts (overlapping commit ancestry and touched paths) in `merge_provenance.preflight`.
- Configure conflict handling via task-card `lane_merge_conflict_policy`:
  - `fail_fast` (default): abort replay on first conflict, reset integration head back to base, fail the round.
  - `skip_lane`: abort the conflicting cherry-pick, mark that lane as `skipped_conflict`, continue replay for remaining lanes.
  - `defer_lane`: defer conflicting lanes, replay remaining lanes first, then retry deferred lanes once in deterministic defer order. If any deferred lane still conflicts on retry, integration fails (`lane_merge_failed`) instead of silently dropping lane commits.
- Configure worktree retention with task-card `lane_preserve_worktrees_on_failure` (default `true`): when enabled, failed lane rounds keep worktrees for debugging; when disabled, lane worktrees are cleaned up.
- Optional lane reviewer fan-out: set `lane_review_parallel: true` in the task card to dispatch a reviewer for each completed lane before integration.
- Lane reviewer gate is deterministic: every enabled lane review must return `approve` before integration can proceed.
- The merged `work_report.json` includes `merge_provenance` (`base_sha`, merged head, lane order, per-lane commit replay, and integration acceptance checks).
- Lane worker reports (`.loop/work_reports/{lane_id}.json`) include runtime telemetry: `lane_id`, `backend`, `status`, `duration_ms`, and optional token/cost fields (`input_tokens`, `output_tokens`, `total_tokens`, `cost_cents`).
- Lane reviewer reports are stored at `.loop/review_reports/{lane_id}.json` when `lane_review_parallel` is enabled.

### Knowledge System

Loop Kit retrieves **relevant context** rather than injecting raw code:

- **Facts** — Project conventions | **Pitfalls** — Known issues
- **Patterns** — Coding patterns | **Module Map** — Offline codebase index
- Optional local index: `.loop/context/knowledge.sqlite3` with SQLite FTS5 (`MATCH` + `bm25`) when available.
- Deterministic fallback stays file-based (`project_facts.md`, `pitfalls.md`, `patterns.jsonl`) when FTS5/SQLite is unavailable.
- If runtime `MATCH` fails (for example local sqlite build/runtime mismatch), retrieval automatically degrades to SQLite `LIKE` ranking without breaking prompt rendering.
- Latency diagnostics are built in via `loop knowledge benchmark --query "<text>"`.

</details>

<details>
<summary><strong>CLI Reference</strong></summary>

### Commands

```
loop init                  Create .loop/ directory and templates
loop index                 Build offline module map
loop run                   Run the full review loop
loop knowledge             Manage built-in knowledge
loop status                Show current state (--tree for DAG view, --dependency-map for internals)
loop health                Show worker/reviewer heartbeat
loop dispatch-metrics      Summarize latency metrics
loop diff                  Compare artifacts between rounds
loop report                Summarize task progress
```

### `loop run` flags

| Flag | Default | Description |
|------|---------|-------------|
| `--task PATH` | `.loop/task_card.json` | Task card path |
| `--max-rounds N` | 3 | Max review rounds |
| `--auto-dispatch` | off | Auto-invoke backends each round |
| `--worker-backend` | codex | `codex`, `claude`, or `opencode` |
| `--reviewer-backend` | codex | `codex`, `claude`, or `opencode` |
| `--dispatch-timeout N` | 0 | Per-dispatch timeout (0=unlimited) |
| `--dispatch-retries N` | 2 | Retries on non-zero exit |
| `--worker-noop-as-success` | off | Accept worker no-change (`head==base`) as terminal success |
| `--max-session-rounds N` | 0 | Session reuse before rotation |
| `--resume` | off | Resume from state.json |
| `--verbose` | off | Stream backend stdout |

Full flag list: `loop run --help`

### `loop knowledge` subcommands

- `list [--category <name>]`: list default knowledge rows.
- `add --pattern ... --category ... --confidence ... --source ...`: append a default pattern row.
- `prune --older-than <days>`: prune default rows by `source_version`.
- `dedupe`: deduplicate default knowledge rows.
- `benchmark --query "<text>" [--iterations N]`: run local retrieval benchmark and print `avg_ms`/`p50_ms`/`p95_ms`, corpus composition, and millisecond-class threshold verdict.

### Configuration

`loop run` reads from `.loop/config.yaml` (preferred) or `.loop/config.json`.

Env var overrides: `LOOP_MAX_ROUNDS`, `LOOP_DISPATCH_TIMEOUT`, `LOOP_BACKEND_PREFERENCE`, `LOOP_WORKER_NOOP_AS_ERROR`.

Resolution order: `CLI args > env vars > config file > built-in defaults`

</details>

<details>
<summary><strong>Performance & Optimization</strong></summary>

### Metrics

`loop dispatch-metrics` reports phase latencies (`startup_ms`, `context_to_work_ms`, `work_to_artifact_ms`, `total_ms`) and work subphases (`read/search/edit/test/unknown`).

`loop report` now includes `lane_runtime` summaries per round with lane statuses and timing/cost telemetry:

- `lane_id`: lane identifier (`__serial__` for serial worker runs)
- `backend`: backend that executed the lane (`codex`/`claude`/`opencode`)
- `status`: lane status from state/runtime (`completed`, `blocked`, `failed`, etc.)
- `duration_ms`: end-to-end lane execution latency
- Optional lane review fields: `review_decision`, `review_status`, `review_backend`, `review_duration_ms`, `review_blocking_issues`
- Optional usage/cost fields: `input_tokens`, `output_tokens`, `total_tokens`, `cost_cents`

Cost telemetry is deterministic and estimate-only:

- `codex` and `claude`: computed from token counts and fixed per-backend rates
- `opencode` (non-billed local backend): always `cost_cents=0`

### Optimization

| Symptom | Fix |
|---------|-----|
| Slow startup | `--max-session-rounds N`, pre-index with `loop index` |
| Slow work phase | Narrow `in_scope`, sharpen `acceptance_criteria`, split into lanes |
| High retry count | Improve criteria clarity, add project facts, tune templates |

### Backend Choice

| Backend | Best for |
|---------|----------|
| `codex` | Fast, good for boilerplate |
| `claude` | Strong reasoning, complex refactors |
| `opencode` | Local, no API costs |

</details>

<details>
<summary><strong>Troubleshooting</strong></summary>

| Problem | Fix |
|---------|-----|
| Backend not found | Ensure CLI is in PATH, or use `--dispatch-backend native` |
| Timeouts | Increase `--dispatch-timeout` or `--artifact-timeout` |
| Not responding | Use `loop health`, add `--require-heartbeat` |
| State stuck | Inspect `state.json`, use `--reset` |
| Permission errors | Ensure `.loop/` is writable |

</details>

<details>
<summary><strong>Development</strong></summary>

```bash
git clone <repo-url> && cd <repo-dir> && uv sync
uv run --group dev pytest
uv run python -m loop_kit init
```

CI runs on push/PR: tests, coverage, ruff, optional mypy — plus a cross-platform
`compat` matrix (`windows-latest` · py3.11 and `ubuntu-latest` · py3.12/3.13), all three
legs gating.

> **Note**: `uv run --group dev pytest` excludes e2e tests by default (`addopts = -m "not e2e"`). Run the e2e smoke suite separately with `uv run --group dev pytest -m e2e` — it executes the loop inside a temporary git repo (`tmp_path`), so it never touches this repository's history.

</details>

## License

MIT
