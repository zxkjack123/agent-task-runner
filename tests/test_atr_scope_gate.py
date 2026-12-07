"""T-6349: the ATR scope gate must be fed from the card, and must fail closed.

The defect this file pins (2026-12-07):

* ``task_packet.json`` only carried ``target_files`` — a *filesystem expansion* of
  ``in_scope`` that can legitimately be empty (glob matched nothing yet, prose
  entries dropped, an absolute path the builder declines to expand). The worker
  therefore never saw a whitelist, and
* ``_card_scope_violations`` answers "no path-shaped claim, no violation". With an
  empty whitelist the whole scope check ran and passed on an empty pattern list,
  so an out-of-scope commit could reach the reviewer.

Two answers are pinned here, and they are deliberately different layers:

* ``_build_task_packet`` derives ``allowed_files`` from the same card ``in_scope``
  that produces ``target_files`` (same source, no hand-filling);
* ``_enforce_card_scope`` — the only place the gate is actually driven — rejects
  the round when that whitelist is empty *and* the round changed something.

``_card_scope_violations`` keeps its documented "absence is not a licence to
block every card" contract for direct unit callers; the fail-closed decision
belongs to the entry point, and the tests below show the difference on purpose.
"""

from __future__ import annotations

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


def _commit_round(repo: Path, *, stray: bool) -> tuple[str, str]:
    """Commit one round on top of HEAD; return (base_sha, head_sha)."""
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "mod.py").write_text("x = 2\n", encoding="utf-8")
    if stray:
        (repo / "docs" / "stray.md").write_text("stray\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "round")
    return base, _git(repo, "rev-parse", "HEAD").strip()


def _record_failures(monkeypatch) -> list[dict[str, object]]:
    recorded: list[dict[str, object]] = []
    monkeypatch.setattr(
        orchestrator,
        "_fail_with_state",
        lambda state, **kwargs: recorded.append(kwargs),
    )
    return recorded


# ── allowed_files is generated from the card, same source as target_files ──


def test_allowed_files_comes_from_in_scope_not_from_target_files(tmp_path: Path, monkeypatch) -> None:
    """A declared path that the filesystem expansion cannot see is still allowed.

    ``src/future.py`` does not exist yet (the worker is supposed to create it) and
    ``docs/**`` expands to nothing in this fixture. ``target_files`` only lists what
    exists; ``allowed_files`` must still carry the card's own declaration.
    """
    repo = _make_repo(tmp_path)
    (repo / "src" / "future.py").unlink(missing_ok=True)
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    monkeypatch.setattr(orchestrator, "_load_pitfalls", lambda **kwargs: [])

    packet = orchestrator._build_task_packet(
        {"in_scope": ["src/mod.py", "src/future.py", "prose 不是路径"]}, 1
    )

    assert packet["allowed_files"] == ["src/mod.py", "src/future.py"]
    assert "src/future.py" not in packet["target_files"], (
        "fixture must exercise the case where the expansion cannot see the path"
    )


# ── empty whitelist: fail closed ───────────────────────────────────────────


def test_allowed_files_empty_fail_closed(tmp_path: Path, monkeypatch) -> None:
    """Empty whitelist + a changed path ⇒ the round is failed, not reviewed.

    The card declares nothing usable (`[]`, and prose is not a path), so the
    previous behaviour was: `_card_scope_violations` sees no claim, returns [],
    and the round sails on. That is the fail-open path.
    """
    repo = _make_repo(tmp_path)
    base, head = _commit_round(repo, stray=True)

    # The unit-level function keeps its own contract ("absence is not a claim")…
    assert orchestrator._card_scope_violations({"in_scope": []}, ["src/mod.py"]) == []

    # …but the gate entry point must not let that empty answer pass a round.
    recorded = _record_failures(monkeypatch)
    orchestrator._enforce_card_scope(
        state={"task_id": "T-X"},
        task_card={"in_scope": []},
        base_sha=base,
        head_sha=head,
        repo_root=repo,
    )

    assert len(recorded) == 1
    call = recorded[0]
    assert call["outcome"] == "scope_violation"
    assert call["exit_code"] == orchestrator.EXIT_SCOPE_VIOLATION
    assert "src/mod.py" in str(call["message"])

    # The packet carries the same empty whitelist (no hand-filled escape hatch).
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    monkeypatch.setattr(orchestrator, "_load_pitfalls", lambda **kwargs: [])
    assert orchestrator._build_task_packet({"in_scope": []}, 1)["allowed_files"] == []


def test_allowed_files_prose_only_is_also_empty_and_fails_closed(tmp_path: Path, monkeypatch) -> None:
    """Prose in ``in_scope`` cannot be matched, so it must not license a round."""
    repo = _make_repo(tmp_path)
    base, head = _commit_round(repo, stray=False)

    monkeypatch.setattr(orchestrator, "ROOT", repo)
    card = {"in_scope": ["除 NOTES.md 之外的任何文件"]}
    assert orchestrator._build_task_packet(card, 1)["allowed_files"] == []

    recorded = _record_failures(monkeypatch)
    orchestrator._enforce_card_scope(
        state={"task_id": "T-X"}, task_card=card, base_sha=base, head_sha=head, repo_root=repo
    )

    assert len(recorded) == 1
    assert recorded[0]["outcome"] == "scope_violation"


def test_empty_whitelist_noop_round_is_not_failed(tmp_path: Path, monkeypatch) -> None:
    """Fail-closed is about changes, not about cards: no diff, no failure.

    Without this, "reject empty allowed_files" could be implemented as a blanket
    abort that breaks no-change rounds for legacy cards.
    """
    repo = _make_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD").strip()

    recorded = _record_failures(monkeypatch)
    orchestrator._enforce_card_scope(
        state={"task_id": "T-X"},
        task_card={"in_scope": []},
        base_sha=head,
        head_sha=head,
        repo_root=repo,
    )

    assert recorded == []


# ── non-empty whitelist: out-of-scope changes are rejected ─────────────────


def test_in_scope_out_of_scope_rejected(tmp_path: Path, monkeypatch) -> None:
    """The whitelist the packet hands the worker is the one the gate enforces."""
    repo = _make_repo(tmp_path)
    base, head = _commit_round(repo, stray=True)

    card = {"in_scope": ["src/mod.py"]}
    recorded = _record_failures(monkeypatch)
    orchestrator._enforce_card_scope(
        state={"task_id": "T-X"}, task_card=card, base_sha=base, head_sha=head, repo_root=repo
    )

    assert len(recorded) == 1
    call = recorded[0]
    assert call["outcome"] == "scope_violation"
    message = str(call["message"])
    assert "docs/stray.md" in message
    assert "src/mod.py" not in message, "the in-scope file must not be blamed"

    # The whitelist the packet hands the worker is the one the gate enforced.
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    monkeypatch.setattr(orchestrator, "_load_pitfalls", lambda **kwargs: [])
    assert orchestrator._build_task_packet(card, 1)["allowed_files"] == ["src/mod.py"]


def test_in_scope_only_round_passes(tmp_path: Path, monkeypatch) -> None:
    repo = _make_repo(tmp_path)
    base, head = _commit_round(repo, stray=False)

    recorded = _record_failures(monkeypatch)
    orchestrator._enforce_card_scope(
        state={"task_id": "T-X"},
        task_card={"in_scope": ["src/mod.py"]},
        base_sha=base,
        head_sha=head,
        repo_root=repo,
    )

    assert recorded == []


@pytest.mark.parametrize("in_scope", [["src/mod.py"], ["src/"]])
def test_whitelist_matches_card_declaration(tmp_path: Path, monkeypatch, in_scope: list[str]) -> None:
    """Both file and directory declarations reach the packet unchanged."""
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    monkeypatch.setattr(orchestrator, "_load_pitfalls", lambda **kwargs: [])

    packet = orchestrator._build_task_packet({"in_scope": in_scope}, 1)

    assert packet["allowed_files"] == in_scope


# ── the worker actually reads the whitelist ────────────────────────────────


def _render_packet(tmp_path: Path, packet: dict[str, object]) -> str:
    paths = orchestrator._build_loop_paths(tmp_path / ".loop")
    paths.task_packet.parent.mkdir(parents=True, exist_ok=True)
    paths.task_packet.write_text(json.dumps(packet, ensure_ascii=False), encoding="utf-8")
    return orchestrator._render_task_packet_section(paths=paths)


def test_packet_section_shows_the_whitelist(tmp_path: Path) -> None:
    section = _render_packet(tmp_path, {"allowed_files": ["src/mod.py"], "target_files": []})

    assert "allowed_files (whitelist):" in section
    assert "- src/mod.py" in section
    assert "Do not change any file" not in section


def test_packet_section_warns_when_the_whitelist_is_empty(tmp_path: Path) -> None:
    section = _render_packet(tmp_path, {"allowed_files": [], "target_files": []})

    assert "allowed_files (whitelist):" in section
    assert "- <none>" in section
    assert "Do not change any file" in section, "the worker must be told the round fails closed"
