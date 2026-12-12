"""Card scope gate + AC executability (T-5645, from the T-5331 seeding run).

What went wrong on 2026-11-16
-----------------------------
T-5331 declared "只改这一个文件、不动其它" in ``out_of_scope``, produced two
files (one compliant, one new stray ``notes/…md``), and the reviewer still
returned ``approve / blocking 0``. The stray file was committed by the outer
commit fallback (``c455e8b``) and had to be removed afterwards (``bdbbf7f``).

Same card also carried AC6 "在 notes 追加一行回流待办" — a PM-side write the worker
has no tool for, i.e. an acceptance criterion that can never be satisfied.

These tests pin the two deterministic answers:

* ``_card_scope_violations`` — changed paths outside ``in_scope`` are violations;
* ``_unexecutable_acceptance`` — ACs that ask for actions the worker cannot perform.

They deliberately do **not** test prompt text: the reviewer prompt is advisory,
these two are the gate.
"""

from __future__ import annotations

import ast
import inspect
import json
import subprocess
from pathlib import Path

import pytest

from loop_kit import orchestrator


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "docs").mkdir()
    (repo / "src").mkdir()
    (repo / "docs" / "a.md").write_text("a\n", encoding="utf-8")
    (repo / "src" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


# ── changed-path collection ────────────────────────────────────────────────


def test_changed_paths_lists_both_sides_of_a_round(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "docs" / "a.md").write_text("a changed\n", encoding="utf-8")
    (repo / "docs" / "stray.md").write_text("stray\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")
    head = _git(repo, "rev-parse", "HEAD").strip()

    paths = orchestrator._changed_paths_since(base, head, repo_root=repo)
    assert sorted(paths) == ["docs/a.md", "docs/stray.md"]


def test_changed_paths_empty_when_head_equals_base(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD").strip()
    assert orchestrator._changed_paths_since(head, head, repo_root=repo) == []


# ── scope gate ─────────────────────────────────────────────────────────────


def test_out_of_scope_change_is_a_violation() -> None:
    card = {"in_scope": ["docs/a.md"], "out_of_scope": ["其它文件"]}
    violations = orchestrator._card_scope_violations(card, ["docs/a.md", "docs/stray.md"])
    assert [v["path"] for v in violations] == ["docs/stray.md"]
    assert violations[0]["reason"] == "out_of_scope"


def test_in_scope_change_passes() -> None:
    card = {"in_scope": ["docs/a.md"]}
    assert orchestrator._card_scope_violations(card, ["docs/a.md"]) == []


def test_directory_and_glob_patterns_are_honoured() -> None:
    card = {"in_scope": ["docs/", "src/**/*.py"]}
    assert orchestrator._card_scope_violations(card, ["docs/new.md", "src/pkg/mod.py"]) == []


def test_no_in_scope_means_no_scope_claim() -> None:
    """A card that declares nothing cannot violate it — absence is not a licence to
    block every card that predates this gate."""
    assert orchestrator._card_scope_violations({"in_scope": []}, ["anything.go"]) == []


def test_prose_in_scope_is_not_treated_as_a_pattern() -> None:
    """`in_scope` may hold prose ("除 NOTES.md 之外的任何文件").

    Treating prose as a glob would make every change a violation, so it is
    skipped. Without this test the prose-skip can be deleted and nothing turns
    red (mutation N1 in the T-5645 review).
    """
    card = {"in_scope": ["除 NOTES.md 之外的任何文件"]}
    assert orchestrator._card_scope_violations(card, ["docs/a.md", "src/b.py"]) == []


def test_scope_violation_message_names_the_paths() -> None:
    message = orchestrator._scope_violation_message(
        [{"path": "docs/stray.md", "reason": "out_of_scope"}]
    )
    assert "docs/stray.md" in message
    assert "in_scope" in message


# ── AC executability ───────────────────────────────────────────────────────


def test_pm_side_acceptance_is_flagged() -> None:
    card = {
        "acceptance_criteria": [
            "NOTES.md 含 'hello'",
            "并在 notes 追加一行『回流待办』",
            "把 PM 状态改回 done",
        ]
    }
    flagged = orchestrator._unexecutable_acceptance(card)
    assert [f["index"] for f in flagged] == [1, 2]
    assert all(f["reason"] == "worker_cannot_write_pm" for f in flagged)


def test_executable_acceptance_is_not_flagged() -> None:
    card = {
        "acceptance_criteria": [
            "grep -c part_byte_delta skills/docx-mcp/SKILL.md >= 1",
            "git status --porcelain 只显示一个改动",
        ]
    }
    assert orchestrator._unexecutable_acceptance(card) == []


def test_unexecutable_warning_renders_into_packet_text() -> None:
    card = {
        "task_id": "T-X",
        "goal": "g",
        "in_scope": ["a.md"],
        "out_of_scope": [],
        "acceptance_criteria": ["在 notes 追加一行结论"],
    }
    text = orchestrator._unexecutable_acceptance_warning(
        orchestrator._unexecutable_acceptance(card)
    )
    assert "在 notes 追加" in text
    assert "不可执行" in text


# ── wiring: the round must actually call the gate ──────────────────────────
# Regression for the gap the T-5616 review found in the dsh fallback: helpers can
# be fully tested while their call site is deleted.


def _round_diff_repo(tmp_path: Path, extra: bool) -> tuple[Path, str, str]:
    repo = _make_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "docs" / "a.md").write_text("a changed\n", encoding="utf-8")
    if extra:
        (repo / "docs" / "stray.md").write_text("stray\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")
    return repo, base, _git(repo, "rev-parse", "HEAD").strip()


def test_enforce_card_scope_fails_the_round(monkeypatch, tmp_path: Path) -> None:
    repo, base, head = _round_diff_repo(tmp_path, extra=True)
    recorded: list[dict[str, object]] = []
    monkeypatch.setattr(
        orchestrator,
        "_fail_with_state",
        lambda state, **kwargs: recorded.append(kwargs),
    )

    orchestrator._enforce_card_scope(
        state={"task_id": "T-X"},
        task_card={"in_scope": ["docs/a.md"]},
        base_sha=base,
        head_sha=head,
        repo_root=repo,
    )

    assert len(recorded) == 1
    call = recorded[0]
    assert call["outcome"] == "scope_violation"
    assert call["exit_code"] == orchestrator.EXIT_SCOPE_VIOLATION
    assert "docs/stray.md" in str(call["message"])


def test_enforce_card_scope_is_silent_on_a_clean_round(monkeypatch, tmp_path: Path) -> None:
    repo, base, head = _round_diff_repo(tmp_path, extra=False)
    recorded: list[dict[str, object]] = []
    monkeypatch.setattr(
        orchestrator,
        "_fail_with_state",
        lambda state, **kwargs: recorded.append(kwargs),
    )

    orchestrator._enforce_card_scope(
        state={"task_id": "T-X"},
        task_card={"in_scope": ["docs/a.md"]},
        base_sha=base,
        head_sha=head,
        repo_root=repo,
    )

    assert recorded == []


def _enforce_call_nodes(tree: ast.AST) -> list[ast.Call]:
    found: list[ast.Call] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name == "_enforce_card_scope":
                found.append(node)
    return found


def _enclosing_if_tests(tree: ast.AST, target: ast.AST) -> list[str]:
    """Source text of every ``if`` test that encloses ``target``."""
    tests: list[str] = []

    def visit(node: ast.AST, stack: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If) and _contains(child.body, target):
                visit(child, [*stack, ast.unparse(child.test)])
                return
            if isinstance(child, (ast.For, ast.While, ast.With, ast.Try)) and _contains(
                getattr(child, "body", []), target
            ):
                visit(child, stack)
                return
            if child is target:
                tests.extend(stack)
                return
            visit(child, stack)

    def _contains(body, node) -> bool:
        for item in body:
            for sub in ast.walk(item):
                if sub is node:
                    return True
        return False

    visit(tree, [])
    return tests


def test_gate_call_is_unconditional() -> None:
    """Control-flow contract instead of source text.

    Two rounds of review found the same class of escape: first the call sat inside
    ``if head_sha == base_sha`` (so a worker committing its own out-of-scope file
    was never checked), then the substring-based contract let
    ``... and False`` / ``... and os.environ.get("KILL_SWITCH")`` through while the
    gate was semantically dead. The call is now unconditional — nothing encloses
    it — so there is no guard to hide behind.
    """
    tree = ast.parse(inspect.getsource(orchestrator._run_single_round))
    calls = _enforce_call_nodes(tree)
    assert len(calls) == 1, f"expected exactly one gate call, found {len(calls)}"
    guards = _enclosing_if_tests(tree, calls[0])
    assert guards == [], f"the gate must run unconditionally, but it sits under {guards!r}"


# ── round-level behaviour: the gate must fire inside a real round ──────────
# The contract tests above pin placement; this one pins that a round whose diff
# leaves in_scope actually fails, which is the thing a kill-switch would break.


class _GateFired(Exception):
    pass


def _drive_round(monkeypatch, tmp_path: Path) -> tuple[list[dict[str, object]], list[object]]:
    loop_dir = tmp_path / ".loop"
    loop_dir.mkdir(parents=True, exist_ok=True)
    card_path = loop_dir / "task_card.json"
    card = {
        "task_id": "T-SCOPE-ROUND",
        "goal": "g",
        "in_scope": ["docs/a.md"],
        "out_of_scope": ["其它"],
        "acceptance_criteria": ["a exists"],
    }
    card_path.write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(orchestrator, "_LOOP_DIR", loop_dir)
    orchestrator._configure_loop_paths(loop_dir)

    monkeypatch.setattr(
        orchestrator, "_sync_task_card_to_bus", lambda task_path, round_num=1, paths=None: (card, "T-SCOPE-ROUND")
    )
    monkeypatch.setattr(
        orchestrator, "_adapt_artifact_timeout_to_output_format", lambda config, task_card: None
    )
    monkeypatch.setattr(
        orchestrator, "_load_state", lambda paths=None: {
            "state": "awaiting_work",
            "round": 1,
            "task_id": "T-SCOPE-ROUND",
            "run_id": "run-scope",
        }
    )
    monkeypatch.setattr(orchestrator, "_ensure_state_run_id", lambda state: "run-scope")
    monkeypatch.setattr(orchestrator, "_new_run_id", lambda: "run-scope")
    monkeypatch.setattr(orchestrator, "_session_deadline_from_state", lambda state: None)
    monkeypatch.setattr(orchestrator, "_enforce_dependencies_or_fail", lambda **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_task_card_status", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_archive_state_for_round", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_log", lambda msg, paths=None: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_atomic_write_json", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_serial_outer_commit_fallback", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_cleanup_lane_worktrees_for_round", lambda **k: None)
    monkeypatch.setattr(orchestrator, "_enrich_work_report_runtime_fields", lambda *a, **k: None)
    repo_root = Path(__file__).resolve().parents[1]
    real_head = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=60
    ).stdout.strip()
    real_prev = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD~1"], capture_output=True, text=True, timeout=60
    ).stdout.strip()
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: real_head)
    monkeypatch.setattr(
        orchestrator,
        "_wait_for_role_result",
        lambda **kwargs: {
            "task_id": "T-SCOPE-ROUND",
            "run_id": "run-scope",
            "round": 1,
            "head_sha": real_prev,
            "files_changed": ["docs/a.md", "docs/stray.md"],
        },
    )
    # The diff this round produced: one in-scope path and one stray path.
    captured_repo_root: dict[str, object] = {"value": None}

    def fake_changed_paths(base, head, *, repo_root=None):
        captured_repo_root["value"] = repo_root
        return ["docs/a.md", "docs/stray.md"]

    monkeypatch.setattr(orchestrator, "_changed_paths_since", fake_changed_paths)

    recorded: list[dict[str, object]] = []

    reviewer_calls: list[object] = []
    monkeypatch.setattr(
        orchestrator,
        "_reviewer_prompt_with_report_path",
        lambda *a, **k: reviewer_calls.append(a) or "",
    )

    def fake_fail(state, outcome, message, exit_code=1, task_path=None, paths=None):
        recorded.append(
            {
                "outcome": outcome,
                "exit_code": exit_code,
                "message": message,
                "repo_root": captured_repo_root["value"],
            }
        )
        raise _GateFired(message)

    monkeypatch.setattr(orchestrator, "_fail_with_state", fake_fail)

    with pytest.raises(_GateFired):
        orchestrator._run_single_round(
            config=orchestrator.RunConfig(task_path=str(card_path)),
            round_num=1,
            single_round=True,
        )
    return recorded, reviewer_calls


def test_round_with_out_of_scope_diff_fails_before_review(monkeypatch, tmp_path: Path) -> None:
    recorded, reviewer_calls = _drive_round(monkeypatch, tmp_path)
    assert recorded, "the gate did not fire on a round with an out-of-scope path"
    assert len(recorded) == 1, f"expected exactly one failure, got {recorded}"
    assert recorded[0]["outcome"] == "scope_violation", recorded[0]
    assert recorded[0]["exit_code"] == orchestrator.EXIT_SCOPE_VIOLATION
    assert "docs/stray.md" in str(recorded[0]["message"])
    # A gate swallowed by `try: ... except: pass` would still produce a failure
    # later; the round must stop *before* the reviewer, never after it.
    assert reviewer_calls == [], f"the reviewer was dispatched despite the gate: {reviewer_calls}"


def test_round_gate_receives_the_repo_root(monkeypatch, tmp_path: Path) -> None:
    """T3: the round test fakes the diff, so assert which repo root the gate got."""
    recorded, _ = _drive_round(monkeypatch, tmp_path)
    assert recorded and recorded[0]["repo_root"] == orchestrator.ROOT, recorded


# ── 锁文件：清单文件在 scope 内时，锁文件是机械后果，不算越界（T-5502）─────
# 2026-12-02 实测：T-5502 的 in_scope 有 pyproject.toml 无 uv.lock，worker 加
# 依赖后锁文件必须跟着重写 → 被判 scope violation → 卡 blocked、rc=10，白跑
# 一轮；而它的改动是对的（commit f594a0，主仓复跑验收 31 passed）。


def test_lockfile_allowed_when_manifest_in_scope() -> None:
    card = {"in_scope": ["tests/test_dsh_backend.py", "pyproject.toml", ".github/workflows/*.yml"]}
    changed = ["tests/test_dsh_backend.py", "pyproject.toml", "uv.lock", ".github/workflows/loop-ci.yml"]
    assert orchestrator._card_scope_violations(card, changed) == []


def test_lockfile_still_violates_when_manifest_absent() -> None:
    """单向放宽：清单不在 scope 内时，锁文件越界仍拦得住。"""
    card = {"in_scope": ["tests/test_dsh_backend.py"]}
    assert orchestrator._card_scope_violations(card, ["uv.lock"])


def test_lockfile_does_not_excuse_unrelated_paths() -> None:
    """放宽只覆盖锁文件本身，不连带放过同轮其它越界文件。"""
    card = {"in_scope": ["pyproject.toml"]}
    got = orchestrator._card_scope_violations(card, ["uv.lock", "src/loop_kit/_core.py"])
    assert [v["path"] for v in got] == ["src/loop_kit/_core.py"]


def test_js_and_rust_lockfiles_follow_their_manifests() -> None:
    assert orchestrator._card_scope_violations({"in_scope": ["package.json"]}, ["package-lock.json"]) == []
    assert orchestrator._card_scope_violations({"in_scope": ["Cargo.toml"]}, ["Cargo.lock"]) == []
    assert orchestrator._card_scope_violations({"in_scope": ["go.mod"]}, ["go.sum"]) == []


# ── 中文文件名（T-4542 事故复发面，2026-12-12）────────────────────────────
# 事故原样：worker 只改了逐字在卡 in_scope 里的
# `.github/plans/4542-报告外发内容分层与质量门禁改进清单-2026-12-03.md`，8 条 AC
# 全 passed、commit 干净（1 file changed, 242 insertions），scope 门仍判越界 →
# rc=10 → 整轮 single_round_failed。两条独立缺陷叠加：
#   A. `git diff --name-only` 默认 core.quotepath=true，非 ASCII 路径输出成
#      `"plans/4542-\346\212\245..."`（带引号 + 八进制），永远匹配不上真名；
#   B. `_looks_path_shaped` 的「含 CJK 即拒绝」把合法中文文件名当散文跳过，
#      于是它既不参与匹配、也不算「卡声明了 scope」，早退判据同样失灵。
# 只修 A 或只修 B 都仍然越界，所以下面每个用例都必须**同时**依赖两条修复。

# 真实中文文件名，取自事故卡（逐字），不 mock git：quotepath 只有真仓能测出来。
_CJK_NAME = "4542-报告外发内容分层与质量门禁改进清单-2026-12-03.md"
_CJK_DIR_PATH = f".github/plans/{_CJK_NAME}"


def _make_cjk_repo(tmp_path: Path) -> Path:
    """A real repo whose tracked files have non-ASCII names (A 的复现面)."""
    repo = tmp_path / "repo"
    (repo / ".github" / "plans").mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / _CJK_DIR_PATH).write_text("# 清单\n", encoding="utf-8")
    (repo / "ascii.md").write_text("ascii\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


def test_changed_paths_returns_real_utf8_names(tmp_path: Path) -> None:
    """A：git 的 quotepath 转义必须关掉，返回真名而不是八进制串。

    断言的是**逐字**的中文路径。若 `-c core.quotepath=false` 丢了，拿到的是
    `'"…\\346\\212\\245…"'`，这里立刻红（真仓真 diff，不 mock）。
    """
    repo = _make_cjk_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / _CJK_DIR_PATH).write_text("# 清单\n\n改一行\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")
    head = _git(repo, "rev-parse", "HEAD").strip()

    paths = orchestrator._changed_paths_since(base, head, repo_root=repo)
    assert paths == [_CJK_DIR_PATH], f"git 返回的不是真 UTF-8 路径: {paths!r}"


@pytest.mark.parametrize(
    "entry",
    [
        "报告.md",
        "docs/中文/报告.md",
        _CJK_DIR_PATH,
        "docs/",  # 目录声明仍被接受
        "src/**/*.py",  # glob 仍被接受
    ],
)
def test_looks_path_shaped_accepts_cjk_paths(entry: str) -> None:
    """B：纯中文文件名与含中文的路径都是路径，不能被当散文跳过。"""
    assert orchestrator._looks_path_shaped(entry) is True


@pytest.mark.parametrize(
    "entry",
    [
        "除 NOTES.md 之外的任何文件",  # 含空白 = 散文
        "说明：只改这一个文件",  # 无空白，但无 "/" 也无扩展名结尾
        "",  # 空串
        "   ",  # 纯空白
        "a b.md",  # 含空白
        "报告",  # 无分隔符、无扩展名
    ],
)
def test_looks_path_shaped_rejects_prose(entry: str) -> None:
    """散文仍被拒（放宽只放到「无空白且像路径」为止）。"""
    assert orchestrator._looks_path_shaped(entry) is False


def test_cjk_in_scope_entry_matches_the_same_cjk_path() -> None:
    """B 的直接后果：卡 in_scope 与真实改动逐字相同 → 零越界。"""
    assert orchestrator._card_scope_violations({"in_scope": [_CJK_DIR_PATH]}, [_CJK_DIR_PATH]) == []


def test_cjk_in_scope_appears_in_the_advertised_whitelist() -> None:
    """B 的第二后果：worker 被**告知**的 allowed_files 里也必须出现这条中文路径。"""
    allowed = orchestrator._allowed_files_from_in_scope(["instructions/", _CJK_DIR_PATH])
    assert allowed == ["instructions/", _CJK_DIR_PATH]


def test_round_with_cjk_file_in_scope_is_clean_end_to_end(tmp_path: Path) -> None:
    """A+B 的联合用例：真 git diff → 真 scope 门，两条都修好才 `[]`。

    这是事故的最小复现：单独修 A（关闭 quotepath）仍会因 B 越界，单独修 B 仍会
    因 A 拿到转义串而越界。
    """
    repo = _make_cjk_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / _CJK_DIR_PATH).write_text("# 清单\n\n第 242 行\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")
    head = _git(repo, "rev-parse", "HEAD").strip()

    changed = orchestrator._changed_paths_since(base, head, repo_root=repo)
    card = {"in_scope": ["instructions/", "skills/", _CJK_DIR_PATH]}
    assert orchestrator._card_scope_violations(card, changed) == []


def test_cjk_in_scope_still_rejects_an_ascii_out_of_scope_path() -> None:
    """镜子断言：上一条能过，不是因为门被改瞎了。"""
    card = {"in_scope": [_CJK_DIR_PATH]}
    got = orchestrator._card_scope_violations(card, [_CJK_DIR_PATH, "src/loop_kit/_core.py"])
    assert [v["path"] for v in got] == ["src/loop_kit/_core.py"]


@pytest.mark.parametrize(
    "pattern",
    ["报告.md", "docs/中文/报告.md", "改A/B两个文件", "说明：只改这一个文件.md"],
)
def test_cjk_patterns_do_not_behave_like_wildcards(pattern: str) -> None:
    """放宽「能否当 pattern」不等于放行越界：新被接受的串匹配不到真路径即无害。

    这里用真实仓里的真实路径做反例（含中文目录名 `docs/中文/`），证明
    `fnmatch` 不会把中文散文串或另一个中文名当通配符。
    """
    # 前置条件：这些串**确实**被新判据接受了（否则本用例只在断言前一种行为）。
    assert orchestrator._looks_path_shaped(pattern) is True, pattern
    card = {"in_scope": [pattern]}
    changed = [
        _CJK_DIR_PATH,
        "docs/a.md",
        "docs/中文/报告.mdx",
        "src/loop_kit/_core.py",
        "报告.md.bak",
    ]
    assert orchestrator._card_scope_violations(card, changed) != []


def test_dirty_split_reports_real_utf8_names(tmp_path: Path) -> None:
    """A 的姊妹面：`status --porcelain` 同样受 quotepath 影响（同族修复）。

    修不好时 in_scope 认不出自己的文件、反而把它记成 out_of_scope tracked，
    外层提交回退的越界判据就对着一个转义串做前缀比较。
    """
    repo = _make_cjk_repo(tmp_path)
    (repo / _CJK_DIR_PATH).write_text("# 清单\n\n脏\n", encoding="utf-8")
    (repo / "ascii.md").write_text("脏\n", encoding="utf-8")

    in_scope, out_tracked = orchestrator._worktree_dirty_split(repo, [_CJK_DIR_PATH])
    assert in_scope == [_CJK_DIR_PATH]
    assert out_tracked == ["ascii.md"]
