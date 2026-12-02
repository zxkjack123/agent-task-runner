"""T-4479 AC3 — post-terminal reconciliation must notice a moved workspace.

Incident shape: the round ended ``single_round_failed`` / ``exit_code=3`` /
``files_changed=[]`` with ``base_sha == head_sha == 46cb142``. Fourteen minutes
later the workspace HEAD was ``1fac3a7`` and the PM task had been set to
``done/100``. Nothing reconciled those three views, so the contradiction sat in
the logs until a human read them.

The reconciler is pure (:func:`loop_kit.reconcile.reconcile_terminal`); the
orchestrator wiring is exercised through ``_fail_single_round`` with a fake PM
snapshot written to ``<repo>/.loop/pm_state.json`` — never the real PM database.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from loop_kit import orchestrator
from loop_kit.reconcile import ALERT_RECONCILE_MISMATCH, reconcile_terminal


def test_consistent_terminal_state_is_not_a_mismatch() -> None:
    result = reconcile_terminal(
        task_id="T-4479",
        round_num=1,
        outcome="validation_failure",
        exit_code=3,
        round_head_sha="46cb142",
        base_sha="46cb142",
        files_changed=[],
        workspace_head_sha="46cb142",
        pm_status="doing",
        pm_progress=40,
        expected_task_id="T-4479",
    )
    assert result["mismatched"] is False
    assert result["mismatches"] == []
    assert result["code"] is None


def test_workspace_advance_after_terminal_failure_is_a_mismatch() -> None:
    result = reconcile_terminal(
        task_id="T-4479",
        round_num=1,
        outcome="single_round_failed",
        exit_code=3,
        round_head_sha="46cb142",
        base_sha="46cb142",
        files_changed=[],
        workspace_head_sha="1fac3a7",
    )
    assert result["mismatched"] is True
    assert result["code"] == ALERT_RECONCILE_MISMATCH
    assert "workspace_advanced_after_terminal_failure" in result["mismatches"]


def test_pm_done_after_terminal_failure_is_a_mismatch() -> None:
    result = reconcile_terminal(
        task_id="T-4479",
        round_num=1,
        outcome="single_round_failed",
        exit_code=3,
        base_sha="46cb142",
        workspace_head_sha="46cb142",
        pm_status="done",
        pm_progress=100,
    )
    assert result["mismatched"] is True
    assert "pm_status_ahead_of_round_outcome" in result["mismatches"]
    assert "pm_progress_complete_after_terminal_failure" in result["mismatches"]


def test_successful_outcome_is_not_judged_as_failure() -> None:
    result = reconcile_terminal(
        task_id="T-4479",
        round_num=1,
        outcome="reviewer_approved",
        exit_code=0,
        round_head_sha="1fac3a7",
        base_sha="46cb142",
        files_changed=["src/loop_kit/_core.py"],
        workspace_head_sha="1fac3a7",
        pm_status="done",
        pm_progress=100,
    )
    assert result["mismatched"] is False


def test_terminal_failure_emits_reconcile_mismatch(loop_env: Path, monkeypatch, read_feed) -> None:
    """Wiring test: the terminal chokepoint must emit the literal alert code."""
    card_path = loop_env / "task_card.json"
    card_path.write_text(json.dumps({"task_id": "T-4479", "goal": "reconcile"}), encoding="utf-8")
    (loop_env / "state.json").write_text(
        json.dumps(
            {
                "state": "awaiting_work",
                "round": 2,
                "task_id": "T-OTHER",
                "base_sha": "46cb142",
                "run_id": "run-t4479",
            }
        ),
        encoding="utf-8",
    )
    # Fake PM view: the post-commit hook already marked the task done.
    (loop_env / "pm_state.json").write_text(
        json.dumps({"task_id": "T-OTHER", "status": "done", "progress": 100}),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_archive_state_for_round", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_workspace_head_sha", lambda _root: "1fac3a7")

    with pytest.raises(SystemExit) as exc:
        orchestrator._run_single_round(
            config=orchestrator.RunConfig(task_path=str(card_path), allow_dirty=True),
            round_num=2,
            single_round=True,
            paths=orchestrator._resolve_paths(),
        )

    assert exc.value.code == 3
    events = read_feed(loop_env)
    alerts = [event for event in events if event["event"] == ALERT_RECONCILE_MISMATCH]
    assert alerts, "terminal failure did not emit a reconcile_mismatch alert"
    payload = alerts[-1]["data"]
    assert payload["code"] == "reconcile_mismatch"
    assert "workspace_advanced_after_terminal_failure" in payload["mismatches"]
    assert payload["details"]["workspace_transition"] == "46cb142 -> 1fac3a7"
    assert "pm_status_ahead_of_round_outcome" in payload["mismatches"]

    observations = [event for event in events if event["event"] == "reconcile_terminal"]
    assert observations, "reconcile must record the observation even when it matches"


def test_missing_pm_snapshot_skips_only_the_pm_leg(loop_env: Path, monkeypatch, read_feed) -> None:
    """No fake PM file -> PM checks are skipped, workspace checks still run."""
    monkeypatch.setattr(orchestrator, "_workspace_head_sha", lambda _root: "46cb142")
    result = orchestrator._reconcile_terminal_round(
        task_id="T-4479",
        round_num=1,
        outcome="single_round_failed",
        exit_code=3,
        base_sha="46cb142",
        head_sha="46cb142",
        work={"files_changed": []},
        paths=orchestrator._resolve_paths(),
    )
    assert result["mismatched"] is False
    assert result["mismatches"] == []
    assert result["details"] == {}

    # And a *moving* workspace still trips it with no PM snapshot present.
    monkeypatch.setattr(orchestrator, "_workspace_head_sha", lambda _root: "1fac3a7")
    moved = orchestrator._reconcile_terminal_round(
        task_id="T-4479",
        round_num=1,
        outcome="single_round_failed",
        exit_code=3,
        base_sha="46cb142",
        head_sha="46cb142",
        work={"files_changed": []},
        paths=orchestrator._resolve_paths(),
    )
    assert moved["mismatched"] is True
    assert moved["mismatches"] == ["workspace_advanced_after_terminal_failure"]
