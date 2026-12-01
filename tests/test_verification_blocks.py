"""Acceptance gate: a FAILed ``verification`` check must block the round.

The defect this file pins (T-6162): ``_run_single_round`` executed the card's
``verification.command``, printed ``Verification: FAIL`` and then went on to
build ``review_request`` and dispatch the reviewer. The declared acceptance
gate was therefore decorative -- a round that failed its own check could still
be handed to review.

The tests drive the real ``_run_single_round`` down to the verification hook.
Only git plumbing, the bus card loader and the verification *executor* are
stubbed, so the block/no-block decision is the production code path.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from loop_kit import orchestrator

TASK_ID = "T-VB7"
LONG_COMMAND = "false " + "y" * 200
LONG_OUTPUT = "x" * 2000 + "TAIL-MARKER"


class _StopRound(Exception):
    """Sentinel: the round reached reviewer dispatch (i.e. it was not blocked)."""


def _init_repo(repo: Path) -> None:
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "f").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)


def _configure(monkeypatch: pytest.MonkeyPatch, repo: Path) -> None:
    """Minimal loop-path wiring (same shape as ``tests/test_orchestrator.py``)."""
    monkeypatch.setattr(orchestrator, "ROOT", repo)
    orchestrator._configure_loop_paths(".loop")
    loop_dir = repo / ".loop"
    (loop_dir / "logs").mkdir(parents=True, exist_ok=True)
    (loop_dir / "runtime").mkdir(parents=True, exist_ok=True)
    orchestrator._set_feed_task_id(None)
    (repo / "AGENTS.md").write_text("AGENTS_CONTENT", encoding="utf-8")
    role_dir = repo / "docs" / "roles"
    role_dir.mkdir(parents=True, exist_ok=True)
    (role_dir / "code-writer.md").write_text("CODE_WRITER_CONTENT", encoding="utf-8")
    (role_dir / "reviewer.md").write_text("REVIEWER_CONTENT", encoding="utf-8")
    templates_dir = loop_dir / "templates"
    templates_dir.mkdir(parents=True, exist_ok=True)
    (templates_dir / "worker_prompt.txt").write_text(
        orchestrator.DEFAULT_WORKER_PROMPT_TEMPLATE, encoding="utf-8"
    )
    (templates_dir / "reviewer_prompt.txt").write_text(
        orchestrator.DEFAULT_REVIEWER_PROMPT_TEMPLATE, encoding="utf-8"
    )


def _write_card(repo: Path, card: dict[str, object]) -> Path:
    task_path = repo / "task.json"
    task_path.write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
    return task_path


def _fake_verification(passed: bool, *, output: str = ""):
    def _run(verification):
        return {
            "passed": passed,
            "output": output,
            "exit_code": 0 if passed else 1,
            "command": str(verification.get("command", "")),
            "expected_output": str(verification.get("expected_output", "")),
        }

    return _run


def _drive_round(
    monkeypatch: pytest.MonkeyPatch,
    card: dict[str, object],
    *,
    reviewer_calls: list[str],
) -> None:
    """Wire the round so it walks from the state contract check to verification.

    ``reviewer_calls`` collects a marker the first time reviewer dispatch is
    reached; a blocked round leaves it empty. Reviewer dispatch is the last
    thing a round does, and reaching it raises ``_StopRound`` so the assertions
    do not depend on review parsing further downstream.
    """
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda p: False)
    monkeypatch.setattr(
        orchestrator, "_sync_task_card_to_bus", lambda tp, round_num=1, paths=None: (card, TASK_ID)
    )
    monkeypatch.setattr(
        orchestrator,
        "_load_state",
        lambda paths=None: {
            "state": "idle",
            "round": 1,
            "task_id": TASK_ID,
            "base_sha": "base-sha",
            "run_id": "run-vb7",
        },
    )
    monkeypatch.setattr(orchestrator, "_write_task_card_status", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_archive_state_for_round", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: "diff-content")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: "base..head")
    monkeypatch.setattr(orchestrator, "_feed_event", lambda event, level="info", data=None, paths=None: None)
    fake_work = {
        "task_id": TASK_ID,
        "head_sha": "head-sha",
        "round": 1,
        "run_id": "run-vb7",
        "notes": "",
        "tests": [],
        "files_changed": [],
    }

    def _dispatch(**kwargs):
        if kwargs.get("role") == "reviewer":
            reviewer_calls.append(str(kwargs.get("artifact_path")))
            raise _StopRound
        return dict(fake_work)

    monkeypatch.setattr(orchestrator, "_auto_dispatch_role", _dispatch)


def _run(monkeypatch: pytest.MonkeyPatch, task_path: Path, card: dict[str, object]):
    _ = (monkeypatch, card)
    with pytest.raises((SystemExit, _StopRound)) as exc:
        orchestrator._run_single_round(
            config=orchestrator.RunConfig(task_path=str(task_path), auto_dispatch=True),
            round_num=1,
            single_round=True,
        )
    return exc


def _state(repo: Path) -> dict:
    return json.loads((repo / ".loop" / "state.json").read_text(encoding="utf-8"))


def test_failed_verification_blocks_before_review_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing ``verification.command`` must fail the round, not reach review."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    _configure(monkeypatch, repo)
    card: dict[str, object] = {
        "task_id": TASK_ID,
        "goal": "verification gate",
        "in_scope": ["src/**"],
        "verification": {"command": LONG_COMMAND},
    }
    task_path = _write_card(repo, card)
    monkeypatch.setattr(
        orchestrator, "_execute_verification_check", _fake_verification(False, output=LONG_OUTPUT)
    )
    reviewer_calls: list[str] = []
    _drive_round(monkeypatch, card, reviewer_calls=reviewer_calls)

    exc = _run(monkeypatch, task_path, card)

    # 1. The reviewer was never handed the round -- this is the defect itself:
    #    on HEAD the round printed "Verification: FAIL" and dispatched anyway.
    assert reviewer_calls == [], "reviewer must not be dispatched on a failed verification"
    assert not (repo / ".loop" / "review_request.json").exists()

    # 2. The round terminates, and it terminates as a validation failure (exit 3).
    assert isinstance(exc.value, SystemExit), "a failing verification must end the round"
    assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR

    # 3. state.json records the reason so the outer loop can route it.
    state = _state(repo)
    assert state["outcome"] == "validation_failure"

    # 4. The message must be diagnosable without pasting the whole output.
    message = str(state["error"])
    assert "verification" in message
    assert "exit=1" in message
    assert "false" in message
    assert LONG_COMMAND not in message, "the command must be truncated"
    assert "TAIL-MARKER" in message, "the tail of the verification output must survive"
    assert "x" * 600 not in message, "the full output must not be pasted into the message"


def test_passing_verification_still_reviews(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PASS must be untouched: the round still reaches review and carries the result."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    _configure(monkeypatch, repo)
    card: dict[str, object] = {
        "task_id": TASK_ID,
        "goal": "verification gate",
        "in_scope": ["src/**"],
        "verification": {"command": "true"},
    }
    task_path = _write_card(repo, card)
    monkeypatch.setattr(orchestrator, "_execute_verification_check", _fake_verification(True))
    reviewer_calls: list[str] = []
    _drive_round(monkeypatch, card, reviewer_calls=reviewer_calls)

    _run(monkeypatch, task_path, card)

    assert reviewer_calls, "a passing verification must still hand the round to the reviewer"
    review_request = json.loads((repo / ".loop" / "review_request.json").read_text(encoding="utf-8"))
    assert review_request["verification_result"]["passed"] is True
    assert _state(repo).get("outcome") != "validation_failure"


def test_absent_verification_keeps_old_behaviour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card that declares no verification must behave exactly as before."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    _configure(monkeypatch, repo)
    card: dict[str, object] = {
        "task_id": TASK_ID,
        "goal": "no verification declared",
        "in_scope": ["src/**"],
    }
    task_path = _write_card(repo, card)
    monkeypatch.setattr(orchestrator, "_execute_verification_check", _fake_verification(False))
    reviewer_calls: list[str] = []
    _drive_round(monkeypatch, card, reviewer_calls=reviewer_calls)

    _run(monkeypatch, task_path, card)

    assert reviewer_calls, "no verification declared means there is no gate to enforce"
    review_request = json.loads((repo / ".loop" / "review_request.json").read_text(encoding="utf-8"))
    assert "verification_result" not in review_request
    assert _state(repo).get("outcome") != "validation_failure"
