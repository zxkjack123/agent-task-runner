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
