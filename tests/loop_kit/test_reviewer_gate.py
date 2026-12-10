"""T-4479 AC2 — the reviewer must not be skippable.

Incident shape: the worker reported ``head_sha="<pending-commit>"`` (it had not
committed yet). Resolving that ref threw, the round ended as
``validation_failure``, the reviewer round never ran — and the still-live worker
committed 15 minutes later. The change then landed unreviewed and the
post-commit hook flipped the PM task to done.

Two properties are asserted here:

1. ``<pending-commit>`` and friends are classified as "not reviewable yet"
   (:func:`loop_kit.reviewer.unresolved_head_reason`);
2. a round that ends on an unresolvable/absent commit emits the literal
   ``reviewer_must_run`` alert before it fails closed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from loop_kit import orchestrator
from loop_kit.reviewer import ALERT_REVIEWER_MUST_RUN, reviewer_skipped_by_outcome, unresolved_head_reason


@pytest.mark.parametrize(
    "head_ref",
    [
        "<pending-commit>",
        "<PENDING-COMMIT>",
        "pending-commit",
        "<pending>",
        "",
        # ``unresolved_head_reason`` matches by substring on purpose: a worker
        # that has not committed yet may report the sentinel inside a longer
        # string, and the module docstring scopes the check to "cannot name a
        # reviewable commit" rather than "equals one of these literals".
        # Equality matching would let an annotated sentinel reach git, throw on
        # resolve, and skip the reviewer round exactly as in the T-4304 incident.
        "still <pending-commit> — waiting on the suite",
        "<pending-commit> (draft)",
    ],
)
def test_pending_commit_sentinels_are_unreviewable(head_ref: str) -> None:
    reason = unresolved_head_reason(head_ref)
    assert reason is not None
    assert "unresolved" in reason or "empty" in reason


@pytest.mark.parametrize("head_ref", ["1fac3a7", "0" * 40, "deadbeef"])
def test_real_refs_are_not_classified_as_pending(head_ref: str) -> None:
    assert unresolved_head_reason(head_ref) is None


@pytest.mark.parametrize(
    ("outcome", "review_present", "expected"),
    [
        ("validation_failure", False, True),
        ("single_round_failed", False, True),
        ("validation_failure", True, False),
        ("reviewer_approved", False, False),
        ("no_change_success", False, False),
    ],
)
def test_unreviewed_outcomes_are_flagged(outcome: str, review_present: bool, expected: bool) -> None:
    assert reviewer_skipped_by_outcome(outcome, review_present=review_present) is expected


def test_pending_commit_head_ref_emits_reviewer_must_run(loop_env: Path, monkeypatch, read_feed) -> None:
    """The discriminating case: an unresolved head ref must alert, not stay silent."""
    task_path = loop_env / "task_card.json"
    task_path.write_text(
        json.dumps({"task_id": "T-4479", "goal": "reviewer must run"}),
        encoding="utf-8",
    )
    (loop_env / "state.json").write_text(
        json.dumps(
            {
                "state": "awaiting_work",
                "round": 1,
                "task_id": "T-4479",
                "base_sha": "base-ref",
                "run_id": "run-t4479",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {
                "task_id": "T-4479",
                "round": 1,
                "head_sha": "<pending-commit>",
                "files_changed": ["src/loop_kit/_core.py"],
                "tests": [],
                "notes": "DRAFT: waiting on the full suite before committing",
            }
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)

    def fake_resolve(ref: str) -> str:
        if ref == "base-ref":
            return "base-oid"
        raise orchestrator.ValidationError("fatal: Needed a single revision")

    monkeypatch.setattr(orchestrator, "_resolve_commit_oid", fake_resolve)

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            orchestrator.RunConfig(task_path=str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"
    assert ALERT_REVIEWER_MUST_RUN in state["error"]

    alerts = [event for event in read_feed(loop_env) if event["event"] == ALERT_REVIEWER_MUST_RUN]
    assert alerts, "unresolved head_sha did not emit the reviewer_must_run alert"
    payload = alerts[-1]["data"]
    assert payload["code"] == "reviewer_must_run"
    assert payload["head_sha"] == "<pending-commit>"
    assert payload["blocks_autonomous_commit"] is True
    assert payload["files_changed"] == ["src/loop_kit/_core.py"]

    # Fail-closed afterwards: the review_request bus file is only written on the
    # path that reaches the reviewer, so its absence proves no review was skipped
    # silently *after* the alert.
    assert not orchestrator.REVIEW_REQ.exists()
