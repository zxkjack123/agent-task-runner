"""T-6501: configured cwd survives both dispatch and verification."""

import json
import shlex
import subprocess
import sys

import pytest
from test_verification_blocks import (
    TASK_ID,
    _configure,
    _drive_round,
    _init_repo,
    _StopRound,
    _write_card,
)

from loop_kit import orchestrator as loop


@pytest.fixture(autouse=True)
def _clear_inherited_git_env(monkeypatch):
    """Keep tmp git repos independent of an inherited worktree git context."""
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR"):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.parametrize("cwd", [None, "", "/target/repo"])
def test_single_round_argv_cwd(cwd):
    cmd = loop._single_round_subprocess_cmd(config=loop.RunConfig(task_path="x.json", cwd=cwd), round_num=1)
    if cwd:
        assert "--cwd" in cmd
        assert cmd[cmd.index("--cwd") + 1] == cwd
    else:
        assert "--cwd" not in cmd


@pytest.mark.parametrize("source", ["config", "explicit", "root"])
def test_verification_cwd_priority(tmp_path, monkeypatch, source):
    repo = tmp_path / "dispatcher"
    _init_repo(repo)
    _configure(monkeypatch, repo)
    target = tmp_path / "target"
    explicit = tmp_path / "explicit"
    target.mkdir()
    explicit.mkdir()
    expected = {"config": target, "explicit": explicit, "root": repo}[source]
    verification = {
        "command": shlex.join([sys.executable, "-c", "import os; print(os.getcwd())"]),
        "expected_output": str(expected),
    }
    if source == "explicit":
        verification["cwd"] = str(explicit)
    card = {"task_id": TASK_ID, "goal": "cwd routing", "in_scope": ["src/**"], "verification": verification}
    task_path = _write_card(repo, card)
    reviewers = []
    _drive_round(monkeypatch, card, reviewer_calls=reviewers)
    with pytest.raises((SystemExit, _StopRound)):
        loop._run_single_round(
            config=loop.RunConfig(task_path=str(task_path), auto_dispatch=True,
                                  cwd=None if source == "root" else str(target)),
            round_num=1, single_round=True,
        )
    assert reviewers, "verification must execute in the expected cwd and reach review"
    review = json.loads((repo / ".loop" / "review_request.json").read_text(encoding="utf-8"))
    assert review["verification_result"]["output"].strip() == str(expected)
    if source != "explicit":
        assert "cwd" not in card["verification"], "default cwd must not mutate the original card"


@pytest.mark.parametrize("configured", [False, True])
def test_outer_popen_cwd(tmp_path, monkeypatch, configured):
    monkeypatch.setattr(loop, "ROOT", tmp_path)
    paths = loop._build_loop_paths(tmp_path / ".loop")
    paths.dir.mkdir(parents=True)
    task = tmp_path / "task.json"
    task.write_text(json.dumps({"task_id": "T-6501", "goal": "cwd"}), encoding="utf-8")
    monkeypatch.setattr(loop, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(loop, "_git_at", lambda *a, **kw: "base-sha")
    monkeypatch.setattr(loop, "_is_git_repo_root", lambda root: False)
    for name in ("_write_task_card_status", "_prepare_bus_file", "_archive_bus_file", "_feed_event"):
        monkeypatch.setattr(loop, name, lambda *a, **kw: None)
    captured = []

    def child(*args, **kwargs):
        captured.append(kwargs["cwd"])
        raise _StopRound

    monkeypatch.setattr(loop.subprocess, "Popen", child)
    target = tmp_path / "target"
    target.mkdir()
    with pytest.raises(_StopRound):
        loop._run_multi_round_via_subprocess(
            config=loop.RunConfig(task_path=str(task), cwd=str(target) if configured else None),
            worktree_checked=True, paths=paths,
        )
    assert captured == [str(target if configured else tmp_path)]


@pytest.mark.parametrize("configured", ["target", None, ""])
def test_outer_base_sha_comes_from_task_repo(tmp_path, monkeypatch, configured):
    dispatcher = tmp_path / "dispatcher"
    target = tmp_path / "target"
    _init_repo(dispatcher)
    _init_repo(target)
    # Different trees guarantee different commit identities, regardless of timestamp.
    (target / "f").write_text("target content\n", encoding="utf-8")
    subprocess.run(["git", "add", "f"], cwd=target, check=True)
    subprocess.run(["git", "commit", "-qm", "target commit"], cwd=target, check=True)
    heads = {
        repo: subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        for repo in (dispatcher, target)
    }
    assert heads[dispatcher] != heads[target]
    monkeypatch.chdir(dispatcher)
    monkeypatch.setattr(loop, "ROOT", dispatcher)
    paths = loop._build_loop_paths(dispatcher / ".loop")
    paths.dir.mkdir(parents=True)
    task = dispatcher / "task.json"
    task.write_text(json.dumps({"task_id": "T-6501", "goal": "base sha routing"}), encoding="utf-8")
    for name in ("_write_task_card_status", "_prepare_bus_file", "_archive_bus_file", "_feed_event"):
        monkeypatch.setattr(loop, name, lambda *a, **kw: None)

    def child(*args, **kwargs):
        raise _StopRound

    monkeypatch.setattr(loop, "_single_round_subprocess_cmd", child)
    with pytest.raises(_StopRound):
        loop._run_multi_round_via_subprocess(
            config=loop.RunConfig(task_path=str(task), cwd=str(target) if configured else configured),
            worktree_checked=True, paths=paths,
        )
    expected = heads[target if configured else dispatcher]
    assert loop._load_state(paths=paths)["base_sha"] == expected


def test_session_contract_uses_task_repo(tmp_path, monkeypatch):
    dispatcher = tmp_path / "dispatcher"
    target = tmp_path / "target"
    for repo in (dispatcher, target):
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
             "commit", "--allow-empty", "-qm", repo.name], cwd=repo, check=True,
        )
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=target, text=True).strip()
    dispatcher_head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=dispatcher, text=True,
    ).strip()
    assert base != dispatcher_head
    monkeypatch.setattr(loop, "ROOT", dispatcher)
    state = {"task_id": "T-6534", "round": 2, "base_sha": base}
    assert loop._session_contract_invalidation_reason(
        state, task_id="T-6534", round_num=2, task_cwd=str(target),
    ) is None
    state["sessions"] = {"worker": {"backend": "dsh", "session_id": "session-6534", "started_round": 1}}
    policy = loop._resolve_session_resume_policy(
        state, role="worker", backend="dsh", task_id="T-6534", round_num=2,
        max_session_rounds=0, task_cwd=str(target),
    )
    assert policy.resume_session_id == "session-6534"
    assert policy.resume_status == "resume_hit"
    assert policy.state_updated is False
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
         "commit", "--allow-empty", "-qm", "advance"], cwd=target, check=True,
    )
    reason = loop._session_contract_invalidation_reason(
        state, task_id="T-6534", round_num=2, task_cwd=str(target),
    )
    assert reason.startswith("git contract drift (advanced_outside_contract):")
    assert "ancestry_check_error" not in reason


@pytest.mark.parametrize("configured", [None, ""])
def test_session_contract_single_repo_default(tmp_path, monkeypatch, configured):
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setattr(loop, "ROOT", repo)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    state = {"task_id": "T-6534", "round": 2, "base_sha": base}
    kwargs = {} if configured is None else {"task_cwd": configured}
    assert loop._session_contract_invalidation_reason(
        state, task_id="T-6534", round_num=2, **kwargs,
    ) is None
    subprocess.run(
        ["git", "commit", "--allow-empty", "-qm", "advance"], cwd=repo, check=True,
    )
    reason = loop._session_contract_invalidation_reason(
        state, task_id="T-6534", round_num=2, **kwargs,
    )
    assert reason.startswith("git contract drift (advanced_outside_contract):")
    state["head_sha"] = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True,
    ).strip()
    assert loop._session_contract_invalidation_reason(
        state, task_id="T-6534", round_num=2, **kwargs,
    ) is None
    state["base_sha"] = ""
    assert loop._session_contract_invalidation_reason(
        state, task_id="T-6534", round_num=2, **kwargs,
    ) == "missing base_sha in state contract (base_sha='')"


@pytest.mark.parametrize("configured", [None, ""])
def test_session_contract_default_preserves_current_sha_mock(monkeypatch, configured):
    monkeypatch.setattr(loop, "_current_sha", lambda: "mock-head")
    state = {"task_id": "T-6534", "round": 2, "base_sha": "mock-head"}
    kwargs = {} if configured is None else {"task_cwd": configured}
    assert loop._session_contract_invalidation_reason(
        state, task_id="T-6534", round_num=2, **kwargs,
    ) is None


def test_auto_dispatch_passes_task_cwd(monkeypatch, tmp_path):
    captured = []

    def policy(state, **kwargs):
        captured.append(kwargs.get("task_cwd"))
        raise _StopRound

    monkeypatch.setattr(loop, "_resolve_session_resume_policy", policy)
    with pytest.raises(_StopRound):
        loop._auto_dispatch_role(
            "worker", "prompt", loop.RunConfig(task_path="x.json", auto_dispatch=True, cwd="/target/repo"),
            "T-6534", 2, tmp_path / "report.json", state={},
        )
    assert captured == ["/target/repo"]


def _commit_file(repo, name):
    (repo / name).write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "add", name], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", f"add {name}"], cwd=repo, check=True)


def _stage_repos(tmp_path, monkeypatch, *, dispatcher_dirty, target_dirty):
    dispatcher = tmp_path / "dispatcher"
    target = tmp_path / "target"
    _init_repo(dispatcher)
    _init_repo(target)
    _commit_file(dispatcher, "dispatcher.txt")
    _commit_file(target, "target.txt")
    if dispatcher_dirty:
        (dispatcher / "dispatcher.txt").write_text("dirty dispatcher\n", encoding="utf-8")
    if target_dirty:
        (target / "target.txt").write_text("dirty target\n", encoding="utf-8")
    monkeypatch.chdir(dispatcher)
    _configure(monkeypatch, dispatcher)
    task_path = _write_card(
        dispatcher,
        {"task_id": TASK_ID, "goal": "directional clean worktree gate", "in_scope": ["src/**"]},
    )
    return dispatcher, target, task_path


def _invoke_admission(entry, monkeypatch, task_path, target, reached, *, allow_dirty=False):
    config = loop.RunConfig(task_path=str(task_path), cwd=str(target), allow_dirty=allow_dirty)
    if entry == "cmd_run":
        class _NoopLock:
            def release(self):
                return None

        monkeypatch.setattr(loop, "_acquire_repo_lock", lambda paths=None, **kwargs: _NoopLock())
        monkeypatch.setattr(loop, "_acquire_run_lock", lambda paths=None, **kwargs: _NoopLock())

        def main_loop(**kwargs):
            reached.append(str(kwargs["config"].cwd))
            raise _StopRound

        monkeypatch.setattr(loop, "_main_loop", main_loop)
        loop.cmd_run(config, single_round=False, round_num=None)
        return

    for name in ("_write_task_card_status", "_prepare_bus_file", "_archive_bus_file", "_feed_event"):
        monkeypatch.setattr(loop, name, lambda *a, **kw: None)
    monkeypatch.setattr(loop, "_prune_stale_worktrees", lambda paths=None: 0)

    def child(**kwargs):
        reached.append(str(kwargs["config"].cwd))
        raise _StopRound

    monkeypatch.setattr(loop, "_single_round_subprocess_cmd", child)
    loop._run_multi_round_via_subprocess(config=config, worktree_checked=False)


@pytest.mark.parametrize("entry", ["outer_gate", "cmd_run"])
def test_outer_gate_target_repo_clean_dispatcher_dirty(tmp_path, monkeypatch, entry):
    _dispatcher, target, task_path = _stage_repos(
        tmp_path, monkeypatch, dispatcher_dirty=True, target_dirty=False,
    )
    reached = []
    with pytest.raises(_StopRound):
        _invoke_admission(entry, monkeypatch, task_path, target, reached)
    assert reached == [str(target)]


@pytest.mark.parametrize("entry", ["outer_gate", "cmd_run"])
def test_outer_gate_target_repo_dirty_blocked(tmp_path, monkeypatch, capsys, entry):
    _dispatcher, target, task_path = _stage_repos(
        tmp_path, monkeypatch, dispatcher_dirty=False, target_dirty=True,
    )
    reached = []
    with pytest.raises(SystemExit) as exc:
        _invoke_admission(entry, monkeypatch, task_path, target, reached)
    assert exc.value.code == loop.EXIT_DIRTY_WORKTREE
    err = capsys.readouterr().err
    assert "dirty git working tree" in err
    assert "target.txt" in err
    assert "dispatcher.txt" not in err
    assert reached == []

    reached_allow = []
    with pytest.raises(_StopRound):
        _invoke_admission(entry, monkeypatch, task_path, target, reached_allow, allow_dirty=True)
    assert reached_allow == [str(target)]


def test_repo_mutex_root_follows_target_cwd(tmp_path, monkeypatch, capsys):
    dispatcher, target, task_path = _stage_repos(
        tmp_path, monkeypatch, dispatcher_dirty=False, target_dirty=False,
    )
    target_lock_path = loop._repo_lock_path(root=target)
    assert target_lock_path != loop._repo_lock_path(root=dispatcher)

    reached = []

    def main_loop(**kwargs):
        reached.append(str(kwargs["config"].cwd))
        raise _StopRound

    monkeypatch.setattr(loop, "_main_loop", main_loop)
    config = loop.RunConfig(task_path=str(task_path), cwd=str(target))

    # A held dispatcher lock must not block a run whose task repo is target.
    dispatcher_lock = loop._LoopLock(loop._repo_lock_path(root=dispatcher))
    dispatcher_lock.acquire()
    try:
        with pytest.raises(_StopRound):
            loop.cmd_run(config, single_round=False, round_num=None)
    finally:
        dispatcher_lock.release()
    assert reached == [str(target)]

    # Conversely, a held target lock must block the run.
    target_lock = loop._LoopLock(target_lock_path)
    target_lock.acquire()
    try:
        with pytest.raises(SystemExit) as exc:
            loop.cmd_run(config, single_round=False, round_num=None)
    finally:
        target_lock.release()
    assert exc.value.code == loop.EXIT_LOCK_FAILURE
    assert str(target_lock_path) in capsys.readouterr().err
