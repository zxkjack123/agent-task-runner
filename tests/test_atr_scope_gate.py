"""T-6349: the ATR scope gate must be fed from the card, and must fail closed.

The defect this file pins (2026-12-07):

* ``task_packet.json`` only carried ``target_files`` — a *filesystem expansion* of
  ``in_scope`` that can legitimately be empty (glob matched nothing yet, prose
  entries dropped, an absolute path the builder declines to expand). The worker
  therefore never saw a whitelist, and
* ``_card_scope_violations`` answers "no path-shaped claim, no violation". With an
  empty whitelist the whole scope check ran and passed on an empty pattern list,
  so an out-of-scope commit could reach the reviewer.

Three answers are pinned here, deliberately at different layers:

* ``_build_task_packet`` derives ``allowed_files`` from the same card ``in_scope``
  that produces ``target_files`` (same source, no hand-filling) and normalizes it
  with the *same* helper the matcher uses, so "told you may edit" and "accepted by
  the gate" cannot drift apart;
* ``_enforce_card_scope`` — the only place the gate is actually driven — rejects
  the round whenever that whitelist is empty, whether or not the round produced a
  diff (an unusable card is a card defect, not a successful no-op);
* ``_render_task_packet_section`` distinguishes "packet predates allowed_files"
  from "card declares nothing", so a live card never gets a stale warning.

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


def _make_loop(tmp_path: Path, card: dict[str, object] | None = None):
    """Build a LoopPaths in tmp_path and (optionally) a synced task card."""
    paths = orchestrator._build_loop_paths(tmp_path / ".loop")
    paths.dir.mkdir(parents=True, exist_ok=True)
    if card is not None:
        paths.task_card.write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
    return paths


# ── allowed_files is generated from the card, same source as target_files ──


def test_allowed_files_comes_from_in_scope_not_from_target_files(tmp_path: Path, monkeypatch) -> None:
    """A declared path that the filesystem expansion cannot see is still allowed.

    ``src/future.py`` does not exist yet (the worker is supposed to create it).
    ``target_files`` only lists what exists; ``allowed_files`` must still carry the
    card's own declaration.
    """
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    monkeypatch.setattr(orchestrator, "_load_pitfalls", lambda **kwargs: [])

    packet = orchestrator._build_task_packet(
        {"in_scope": ["src/mod.py", "src/future.py", "prose 不是路径"]}, 1
    )

    assert packet["allowed_files"] == ["src/mod.py", "src/future.py"]
    assert "src/future.py" not in packet["target_files"], (
        "fixture must exercise the case where the expansion cannot see the path"
    )


def test_allowed_files_is_a_superset_of_target_files(tmp_path: Path, monkeypatch) -> None:
    """The two fields are fed by one card field: the expansion may not escape it.

    If a future change makes ``target_files`` carry a path the whitelist does not,
    the worker would be pointed at a file the gate then rejects. Asserting the
    containment here catches that divergence in the suite instead of in a wasted
    round.
    """
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    monkeypatch.setattr(orchestrator, "_load_pitfalls", lambda **kwargs: [])

    card = {"in_scope": ["src/*.py", "docs/**/*.md"]}
    packet = orchestrator._build_task_packet(card, 1)

    assert packet["target_files"], "fixture must produce a non-empty expansion"
    allowed = packet["allowed_files"]
    leaked = [p for p in packet["target_files"] if not orchestrator._scope_path_matches(p, allowed)]
    assert leaked == [], f"expanded paths the whitelist does not cover: {leaked}"


@pytest.mark.parametrize(
    "declared,expected",
    [
        ("./src/mod.py", "src/mod.py"),
        ("src/../src/mod.py", "src/mod.py"),
        ("`src/mod.py`", "src/mod.py"),
        ("src/", "src/"),
    ],
)
def test_whitelist_is_normalized_to_the_matched_form(
    tmp_path: Path, monkeypatch, declared: str, expected: str
) -> None:
    """Round-1 review: ``./docs`` / ``src/../lib/y.py`` were advertised verbatim…

    …while the matcher compares literal repo-relative paths, so a worker that
    edited exactly the advertised path was rejected. Both sides now normalize.
    """
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    monkeypatch.setattr(orchestrator, "_load_pitfalls", lambda **kwargs: [])

    packet = orchestrator._build_task_packet({"in_scope": [declared]}, 1)

    assert packet["allowed_files"] == [expected]
    assert orchestrator._card_scope_violations({"in_scope": [declared]}, [expected]) == []


def test_absolute_in_scope_under_repo_becomes_repo_relative(tmp_path: Path, monkeypatch) -> None:
    """Cards in the wild carry absolute in_scope entries (T-3112/T-4027/…)."""
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    monkeypatch.setattr(orchestrator, "_load_pitfalls", lambda **kwargs: [])

    declared = str(repo / "src" / "mod.py")
    packet = orchestrator._build_task_packet({"in_scope": [declared]}, 1)

    assert packet["allowed_files"] == ["src/mod.py"]
    assert orchestrator._card_scope_violations({"in_scope": [declared]}, ["src/mod.py"]) == []


def test_absolute_in_scope_outside_repo_is_dropped_not_advertised(tmp_path: Path, monkeypatch) -> None:
    """A path no repo diff can name must not be advertised as editable (round 2).

    Keeping it in ``allowed_files`` would tell the worker "this is allowed" for a
    path the gate can never match. Dropping it means a card that declares only such
    entries has an empty whitelist and fails closed instead of looking scoped.
    """
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    monkeypatch.setattr(orchestrator, "_load_pitfalls", lambda **kwargs: [])

    outside = str(tmp_path / "elsewhere" / "x.py")
    enclosing = str(repo / ".." / "sibling" / "y.py")
    packet = orchestrator._build_task_packet({"in_scope": [outside, enclosing, "../escape.py"]}, 1)

    assert packet["allowed_files"] == []
    base, head = _commit_round(repo, stray=False)
    recorded = _record_failures(monkeypatch)
    orchestrator._enforce_card_scope(
        state={"task_id": "T-X"},
        task_card={"in_scope": [outside]},
        base_sha=base,
        head_sha=head,
        repo_root=repo,
    )
    assert len(recorded) == 1, "a card whose only scope path is unusable must fail closed"


# ── empty whitelist: fail closed ───────────────────────────────────────────


def test_allowed_files_empty_fail_closed(tmp_path: Path, monkeypatch) -> None:
    """Empty whitelist + a changed path ⇒ the round is failed, not reviewed.

    The card declares nothing usable (`[]`), so the previous behaviour was:
    `_card_scope_violations` sees no claim, returns [], and the round sails on.
    That is the fail-open path.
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


def test_empty_whitelist_noop_round_is_not_a_diff_failure(tmp_path: Path, monkeypatch) -> None:
    """No diff ⇒ this gate has nothing to judge (documented residual, round 2).

    The no-change path is where an unusable-whitelist card can still be released as
    success; closing that is outside this card's file scope (it changes the noop
    terminal semantics pinned by seven orchestrator tests) and is tracked
    separately. What this gate must not do is *invent* a diff violation for a round
    that produced nothing.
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


def test_empty_whitelist_message_names_the_card_not_the_worker(tmp_path: Path, monkeypatch) -> None:
    """Round-1 review: "changed N paths outside in_scope" is a lie when there is no in_scope."""
    repo = _make_repo(tmp_path)
    base, head = _commit_round(repo, stray=False)

    recorded = _record_failures(monkeypatch)
    orchestrator._enforce_card_scope(
        state={"task_id": "T-X"},
        task_card={"in_scope": []},
        base_sha=base,
        head_sha=head,
        repo_root=repo,
    )

    message = str(recorded[0]["message"])
    assert "declares no usable in_scope path" in message
    assert "allowed_files is empty" in message
    assert "outside the card's in_scope" not in message

def test_empty_whitelist_reaches_a_real_terminal_failure(tmp_path: Path, monkeypatch) -> None:
    """End-to-end through the *real* ``_fail_with_state`` (no monkeypatch of it).

    The other gate tests stub the failure sink, so nothing pinned that this branch
    actually terminates the round instead of returning quietly. Review ran it by
    hand; this keeps it correct.
    """
    repo = _make_repo(tmp_path)
    base, head = _commit_round(repo, stray=False)
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    paths = _make_loop(tmp_path, {"task_id": "T-X", "status": "doing"})

    state = orchestrator._default_state("T-X", 1)
    state["state"] = "awaiting_review"

    with pytest.raises(SystemExit) as excinfo:
        orchestrator._enforce_card_scope(
            state=state,
            task_card={"task_id": "T-X", "in_scope": []},
            base_sha=base,
            head_sha=head,
            repo_root=repo,
            task_path=str(paths.task_card),
            paths=paths,
        )

    assert excinfo.value.code == orchestrator.EXIT_SCOPE_VIOLATION
    saved = json.loads(paths.state.read_text(encoding="utf-8"))
    assert saved["outcome"] == "scope_violation"
    assert saved["state"] == "done"
    card = json.loads(paths.task_card.read_text(encoding="utf-8"))
    assert card["status"] == "blocked"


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


# ── the worker actually reads the whitelist ────────────────────────────────


def _render_packet(
    tmp_path: Path,
    packet: dict[str, object],
    *,
    card: dict[str, object] | None = None,
) -> str:
    paths = _make_loop(tmp_path, card)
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


def test_stale_packet_does_not_false_warn_about_a_live_card(tmp_path: Path) -> None:
    """Round-1 review: ``.get('allowed_files', [])`` cannot tell "old packet" from
    "card declares nothing", so a packet written before the fix printed the
    fail-closed warning for a perfectly scoped card.
    """
    section = _render_packet(
        tmp_path,
        {"target_files": ["src/mod.py"]},
        card={"in_scope": ["src/mod.py"], "goal": "live card"},
    )

    assert "- src/mod.py" in section
    assert "predates allowed_files" in section
    assert "Do not change any file" not in section
    whitelist_block = section.split("target_files:")[0]
    assert "<none>" not in whitelist_block


def test_stale_packet_with_empty_card_still_warns(tmp_path: Path) -> None:
    section = _render_packet(
        tmp_path,
        {"target_files": []},
        card={"in_scope": [], "goal": "unusable card"},
    )

    assert "Do not change any file" in section


def test_packet_without_card_is_reported_as_unknown_not_as_empty(tmp_path: Path) -> None:
    section = _render_packet(tmp_path, {"target_files": []})

    assert "<unknown" in section
    assert "Do not change any file" not in section
