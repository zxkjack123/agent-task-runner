"""Scope baseline failure, bus exclusion boundaries, and residual contracts."""

import subprocess

import pytest

from loop_kit import orchestrator


def test_baseline_requires_snapshot_after_git_disappears(tmp_path, monkeypatch):
    calls = []

    def broken_snapshot(root, paths):
        calls.append(root)
        raise RuntimeError("git metadata disappeared")

    monkeypatch.setattr(orchestrator, "_own_round_paths", lambda *a, **kw: [])
    monkeypatch.setattr(orchestrator, "_scope_workspace_snapshot", broken_snapshot)
    assert not (tmp_path / ".git").exists()
    with pytest.raises(RuntimeError, match="git metadata disappeared"):
        orchestrator._enforce_card_scope(
            state={"scope_workspace_baseline": {}},
            task_card={"in_scope": ["src/allowed.py"]},
            base_sha="base", head_sha="base", repo_root=tmp_path,
        )
    assert calls == [tmp_path]


def test_no_baseline_and_no_git_warns_without_snapshot(tmp_path, monkeypatch):
    calls = []
    failures = []
    monkeypatch.setattr(orchestrator, "_own_round_paths", lambda *a, **kw: [])
    monkeypatch.setattr(orchestrator, "_scope_workspace_snapshot", lambda *a: calls.append(a))
    monkeypatch.setattr(orchestrator, "_fail_with_state", lambda *a, **kw: failures.append(kw))
    state = {}
    orchestrator._enforce_card_scope(
        state=state, task_card={"in_scope": ["src/allowed.py"]},
        base_sha="base", head_sha="base", repo_root=tmp_path,
    )
    assert "non-git ROOT" in state["scope_workspace_warning"]
    assert calls == []
    assert failures == []


def _fake_dirty_git(monkeypatch, names):
    def git_at(root, *args):
        return "\0".join(names) + "\0" if "--others" in args else ""

    monkeypatch.setattr(orchestrator, "_git_at", git_at)


@pytest.mark.parametrize("bus", ["root", "ancestor"])
@pytest.mark.parametrize("baseline", [True, False])
def test_invalid_bus_cannot_silently_disable_scope(tmp_path, monkeypatch, bus, baseline):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "OUT_OF_SCOPE.txt").write_text("worker", encoding="utf-8")
    bus_dir = {"root": repo, "ancestor": repo / ".."}[bus]
    paths = orchestrator._build_loop_paths(bus_dir)
    _fake_dirty_git(monkeypatch, ["OUT_OF_SCOPE.txt"])
    monkeypatch.setattr(orchestrator, "_own_round_paths", lambda *a, **kw: [])
    monkeypatch.setattr(orchestrator, "_save_state", lambda *a, **kw: None)
    monkeypatch.setattr(orchestrator, "_fail_with_state", lambda *a, **kw: None)
    state = {"scope_workspace_baseline": {}} if baseline else {}
    with pytest.raises(RuntimeError, match="scope bus directory must not equal or contain repo_root"):
        orchestrator._enforce_card_scope(
            state=state, task_card={"in_scope": ["src/allowed.py"]},
            base_sha="base", head_sha="base", repo_root=repo, paths=paths,
        )


def test_external_sibling_bus_keeps_repository_dirty_paths(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "OUT_OF_SCOPE.txt").write_text("worker", encoding="utf-8")
    paths = orchestrator._build_loop_paths(tmp_path / "external-loop")
    _fake_dirty_git(monkeypatch, ["OUT_OF_SCOPE.txt"])
    assert set(orchestrator._scope_workspace_snapshot(repo, paths)) == {"OUT_OF_SCOPE.txt"}


def test_nested_bus_excludes_only_descendants_not_prefix_siblings(tmp_path, monkeypatch):
    paths = orchestrator._build_loop_paths(tmp_path / "sub" / ".loop")
    names = ["sub/.loop/state.json", "sub/.loopback/worker.txt", "OUT_OF_SCOPE.txt"]
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("dirty", encoding="utf-8")
    _fake_dirty_git(monkeypatch, names)
    snapshot = orchestrator._scope_workspace_snapshot(tmp_path, paths)
    assert set(snapshot) == {"sub/.loopback/worker.txt", "OUT_OF_SCOPE.txt"}


def test_snapshot_documents_gitignored_untracked_blind_spot():
    doc = orchestrator._scope_workspace_snapshot.__doc__
    assert "Gitignored untracked files are not collected" in doc
    assert "writes to them can escape scope detection" in doc


def test_enforcement_documents_deleted_untracked_blind_spot():
    doc = orchestrator._enforce_card_scope.__doc__
    assert "Deleting a pre-existing untracked path" in doc
    assert "absent from the current dirty set" in doc
    assert "deletion is not detected" in doc


def test_symlink_repository_identity_rejects_equal_bus(tmp_path, monkeypatch):
    real = tmp_path / "real"
    (real / ".loop").mkdir(parents=True)
    (real / ".git").mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(orchestrator, "_own_round_paths", lambda *a, **kw: [])
    _fake_dirty_git(monkeypatch, [])

    def enforce(bus_dir):
        orchestrator._enforce_card_scope(
            state={}, task_card={"in_scope": ["src/allowed.py"]},
            base_sha="base", head_sha="base", repo_root=link,
            paths=orchestrator._build_loop_paths(bus_dir),
        )

    # A distinct bus is legal even when the repository is reached by a symlink.
    other_bus = tmp_path / "other" / ".loop"
    other_bus.mkdir(parents=True)
    enforce(other_bus)
    with pytest.raises(RuntimeError, match="scope bus directory must not equal or contain repo_root"):
        enforce(real)


@pytest.mark.parametrize("explicit_paths", [False, True])
def test_symlink_repo_snapshot_excludes_dirty_bus(tmp_path, explicit_paths):
    real = tmp_path / "real"
    (real / ".loop").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(real)], check=True)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    # Real Git reports these untracked files as dirty; no worker writes the bus.
    (real / ".loop" / "state.json").write_text('{"round": 1}\n', encoding="utf-8")
    (real / "a.txt").write_text("worker change\n", encoding="utf-8")
    for root in (real, link):
        paths = orchestrator._build_loop_paths(root / ".loop") if explicit_paths else None
        keys = list(orchestrator._scope_workspace_snapshot(root, paths))
        assert not [k for k in keys if k.startswith(".loop/")]
        assert keys == ["a.txt"]


def test_snapshot_keeps_worker_symlink_pointing_into_bus(tmp_path):
    real = tmp_path / "real"
    (real / ".loop").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(real)], check=True)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    (real / ".loop" / "state.json").write_text('{"round": 1}\n', encoding="utf-8")
    (real / "evil").symlink_to(".loop/state.json")
    for root in (real, link):
        keys = list(orchestrator._scope_workspace_snapshot(root))
        print(f"{root.name} keys={keys}")
        assert "evil" in keys
        assert not [k for k in keys if k.startswith(".loop/")]
        assert keys == ["evil"]
