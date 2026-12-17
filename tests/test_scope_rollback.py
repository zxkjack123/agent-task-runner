"""Scope rollback oracles use literal content and independent Git observations."""
import subprocess

import pytest

from loop_kit import orchestrator


def git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


@pytest.fixture
def round_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.org")
    git(repo, "config", "user.name", "test")
    for name in ("own.txt", "unrelated.txt", "staged.txt"):
        (repo / name).write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "unrelated.txt").write_text("precious dirty\n")
    (repo / "staged.txt").write_text("precious staged\n")
    git(repo, "add", "staged.txt")
    (repo / "untracked.txt").write_text("precious untracked\n")
    baseline = orchestrator._scope_workspace_snapshot(repo)
    (repo / "own.txt").write_text("bad round\n")
    (repo / "new.txt").write_text("bad new\n")
    git(repo, "add", "own.txt", "new.txt")
    git(repo, "commit", "-qm", "round", "--", "own.txt", "new.txt")
    head = git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    paths = orchestrator._build_loop_paths(tmp_path / "bus")
    paths.dir.mkdir()
    return repo, base, head, {"scope_workspace_baseline": baseline}, paths


def enforce(fixture, scope=None):
    _repo, base, head, state, paths = fixture
    with pytest.raises(SystemExit) as exc:
        orchestrator._enforce_card_scope(state=state, task_card={"in_scope": scope or []},
                                        base_sha=base, head_sha=head, paths=paths)
    return exc.value.code


@pytest.mark.parametrize("scope", [[], ["allowed.txt"]])
def test_scope_rollback_removes_round_commit_from_log(round_repo, scope):
    repo, base, head, _, _ = round_repo
    enforce(round_repo, scope)
    assert git(repo, "rev-parse", "HEAD") == base
    assert head not in git(repo, "log", "--format=%H")


def test_scope_rollback_removes_only_round_worktree_changes(round_repo):
    repo, *_ = round_repo
    enforce(round_repo)
    assert (repo / "own.txt").read_text() == "base\n"
    assert not (repo / "new.txt").exists()
    assert git(repo, "diff", "--cached", "--name-only") == "staged.txt"


def test_scope_rollback_still_exits_ten(round_repo):
    assert enforce(round_repo) == 10


def test_scope_rollback_preserves_unrelated_dirty_staged_and_untracked(round_repo):
    repo, *_ = round_repo
    enforce(round_repo)
    assert (repo / "unrelated.txt").read_text() == "precious dirty\n"
    assert (repo / "untracked.txt").read_text() == "precious untracked\n"
    assert (repo / "staged.txt").read_text() == "precious staged\n"
    assert git(repo, "show", ":staged.txt") == "precious staged"


def test_scope_rollback_skips_when_head_advanced_and_exits_ten(round_repo):
    repo, _, _, _, paths = round_repo
    git(repo, "commit", "--allow-empty", "-qm", "concurrent", "--only")
    advanced = git(repo, "rev-parse", "HEAD")
    assert enforce(round_repo) == 10
    assert git(repo, "rev-parse", "HEAD") == advanced
    assert (repo / "own.txt").read_text() == "bad round\n"
    assert (repo / "new.txt").read_text() == "bad new\n"
    assert "HEAD changed" in (paths.logs / "feed.jsonl").read_text()


def test_scope_rollback_git_failure_is_visible_and_exits_ten(round_repo, monkeypatch):
    real = orchestrator._git_at
    def failing(repo, *args, **kwargs):
        if args[0] == "restore":
            raise RuntimeError("injected git failure")
        return real(repo, *args, **kwargs)
    monkeypatch.setattr(orchestrator, "_git_at", failing)
    assert enforce(round_repo) == 10
    _, _, _, state, paths = round_repo
    assert "撤销失败" in str(state)
    assert "撤销失败" in (paths.logs / "feed.jsonl").read_text()


def test_scope_rollback_logs_recoverable_head_and_paths(round_repo):
    _, base, head, _, paths = round_repo
    enforce(round_repo)
    feed = (paths.logs / "feed.jsonl").read_text()
    assert base in feed and head in feed
    assert "own.txt" in feed and "new.txt" in feed
    assert "rollback completed" in feed


def test_scope_rollback_removes_uncommitted_round_addition(round_repo):
    repo, *_ = round_repo
    (repo / "round-untracked.txt").write_text("round dirt\n", encoding="utf-8")
    enforce(round_repo)
    assert (repo / "round-untracked.txt").read_text() == "round dirt\n"
    assert (repo / "untracked.txt").read_text() == "precious untracked\n"


def test_scope_uncommitted_outside_changes_do_not_violate_or_rollback(round_repo):
    repo, base, head, state, paths = round_repo
    (repo / "outside-wip.txt").write_text("concurrent work\n", encoding="utf-8")
    orchestrator._enforce_card_scope(
        state=state, task_card={"in_scope": ["own.txt", "new.txt"]},
        base_sha=base, head_sha=head, paths=paths,
    )
    assert state.get("outcome") != "scope_violation"
    assert (repo / "outside-wip.txt").read_text() == "concurrent work\n"
    assert state["scope_workspace_unattributed"] == ["outside-wip.txt"]


def test_scope_rollback_restores_round_deleted_file(round_repo):
    repo, *_ = round_repo
    (repo / "own.txt").unlink()
    enforce(round_repo)
    assert (repo / "own.txt").read_text() == "base\n"


def test_scope_rollback_preserves_foreign_committed_paths(round_repo, monkeypatch):
    repo, _, _, _, paths = round_repo
    monkeypatch.setattr(orchestrator, "_own_round_paths", lambda *a, **kw: ["own.txt"])
    assert enforce(round_repo) == 10
    assert (repo / "new.txt").read_text() == "bad new\n"
    assert "foreign committed paths present" in (paths.logs / "feed.jsonl").read_text()


def test_scope_rollback_preserves_human_wip_on_a_shared_path(round_repo):
    """F1 oracle: human edits on an attributed path are copied out before overwrite."""
    repo, _, _, _, paths = round_repo
    (repo / "own.txt").write_text("HUMAN WIP uncommitted\n", encoding="utf-8")
    enforce(round_repo)
    # The worktree still returns to base: the violation must not survive.
    assert (repo / "own.txt").read_text() == "base\n"
    # ...but the overwritten bytes must exist as files, not only as a log line.
    backups = sorted((paths.dir / "scope-rollback-backup").rglob("own.txt"))
    assert [b.read_text() for b in backups] == ["HUMAN WIP uncommitted\n"]
    assert "pre_rollback_backup" in (paths.logs / "feed.jsonl").read_text()


def test_scope_rollback_backs_up_round_untracked_before_unlink(round_repo):
    repo, _, _, _, paths = round_repo
    (repo / "round-untracked.txt").write_text("human draft\n", encoding="utf-8")
    enforce(round_repo)
    assert (repo / "round-untracked.txt").read_text() == "human draft\n"
    assert not list((paths.dir / "scope-rollback-backup").rglob("round-untracked.txt"))


def test_scope_rollback_records_symlink_as_a_link_not_its_target(round_repo, tmp_path):
    repo, _, _, _, paths = round_repo
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE PRECIOUS\n", encoding="utf-8")
    (repo / "round-untracked.txt").symlink_to(outside)
    enforce(round_repo)
    assert (repo / "round-untracked.txt").is_symlink()
    assert not list((paths.dir / "scope-rollback-backup").rglob("round-untracked.txt"))
    assert outside.read_text() == "OUTSIDE PRECIOUS\n"


def test_scope_rollback_backups_do_not_collide_between_rounds(round_repo):
    """B1 oracle: two rounds in the same second must not share a backup directory."""
    repo, _, _, _, paths = round_repo
    (repo / "own.txt").write_text("round one wip\n", encoding="utf-8")
    first = orchestrator._preserve_before_rollback(
        repo_root=repo, names=["own.txt"], paths=paths)
    (repo / "own.txt").write_text("round two wip\n", encoding="utf-8")
    second = orchestrator._preserve_before_rollback(
        repo_root=repo, names=["own.txt"], paths=paths)
    assert first != second
    saved = sorted(p.read_text() for p in (paths.dir / "scope-rollback-backup").rglob("own.txt"))
    assert saved == ["round one wip\n", "round two wip\n"]
