"""T-4479 AC3 — post-terminal reconciliation must notice a moved workspace.

Incident shape: the round ended ``single_round_failed`` / ``exit_code=3`` /
``files_changed=[]`` with ``base_sha == head_sha == 46cb142``. Fourteen minutes
later the workspace HEAD was ``1fac3a7`` and the PM task had been set to
``done/100``. Nothing reconciled those three views, so the contradiction sat in
the logs until a human read them.

The reconciler is pure (:func:`loop_kit.reconcile.reconcile_terminal`); the
orchestrator wiring is exercised through ``_fail_single_round``. The PM view is
read from a temp SQLite file pointed at by ``PM_DB_PATH`` (the production
source, since the service unit already exports that path); the legacy
``<repo>/.loop/pm_state.json`` snapshot is kept only as a fallback and is what
the degraded-path tests write. Never the real PM database.
"""

from __future__ import annotations

import json
import sqlite3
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


def test_pm_database_view_drives_reconcile(loop_env: Path, monkeypatch, read_feed, tmp_path: Path) -> None:
    db_path = tmp_path / "pm.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY, status TEXT, progress INTEGER)")
        conn.executemany(
            "INSERT INTO tasks(id, status, progress) VALUES (?, ?, ?)",
            [(4479, "done", 100), (4542, "doing", 40)],
        )
    monkeypatch.setenv("PM_DB_PATH", str(db_path))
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
    assert result["mismatched"] is True
    assert "pm_status_ahead_of_round_outcome" in result["mismatches"]
    assert "pm_progress_complete_after_terminal_failure" in result["mismatches"]
    events = read_feed(loop_env)
    # PM #6546 criterion: the alert must exist as a feed event, not only as a
    # return value the caller happens to inspect.
    alerts = [event for event in events if event["event"] == "reconcile_mismatch"]
    assert alerts
    assert alerts[-1]["level"] == "error"
    assert "pm_status_ahead_of_round_outcome" in alerts[-1]["data"]["mismatches"]
    assert not [event for event in events if event["event"] == "reconcile_pm_view_unavailable"]


def test_missing_pm_database_emits_unavailable_warning(loop_env: Path, monkeypatch, read_feed) -> None:
    monkeypatch.setenv("PM_DB_PATH", str(loop_env / "missing.sqlite"))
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
    events = read_feed(loop_env)
    assert [event for event in events if event["event"] == "reconcile_terminal"]
    unavailable = [event for event in events if event["event"] == "reconcile_pm_view_unavailable"]
    assert unavailable
    assert unavailable[-1]["level"] == "warning"
    assert unavailable[-1]["data"]["reason"]


def test_null_progress_keeps_the_status_leg(loop_env: Path, monkeypatch, read_feed, tmp_path: Path) -> None:
    """A NULL progress must not take the whole PM view down with it.

    ``tasks.progress`` is a nullable column; dropping the view over one NULL
    would silently re-create the dead-code situation this card exists to fix.
    """
    db_path = tmp_path / "pm.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY, status TEXT, progress INTEGER)")
        conn.execute("INSERT INTO tasks(id, status, progress) VALUES (4479, 'done', NULL)")
    monkeypatch.setenv("PM_DB_PATH", str(db_path))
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
    assert "pm_status_ahead_of_round_outcome" in result["mismatches"]
    events = read_feed(loop_env)
    assert not [event for event in events if event["event"] == "reconcile_pm_view_unavailable"]


def test_pm_view_is_looked_up_by_task_id(loop_env: Path, monkeypatch, read_feed, tmp_path: Path) -> None:
    """The PM row must be the one for THIS task, not whichever row comes first.

    Guarded separately from the positive case on purpose: a query without the
    ``WHERE id = ?`` filter still satisfies the "done/100 is a mismatch" test.
    """
    db_path = tmp_path / "pm.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY, status TEXT, progress INTEGER)")
        conn.executemany(
            "INSERT INTO tasks(id, status, progress) VALUES (?, ?, ?)",
            [(4479, "done", 100), (4542, "doing", 40)],
        )
    monkeypatch.setenv("PM_DB_PATH", str(db_path))
    monkeypatch.setattr(orchestrator, "_workspace_head_sha", lambda _root: "46cb142")

    result = orchestrator._reconcile_terminal_round(
        task_id="T-4542",
        round_num=1,
        outcome="single_round_failed",
        exit_code=3,
        base_sha="46cb142",
        head_sha="46cb142",
        work={"files_changed": []},
        paths=orchestrator._resolve_paths(),
    )
    assert "pm_status_ahead_of_round_outcome" not in result["mismatches"]


def test_corrupt_database_degrades_instead_of_raising(
    loop_env: Path, monkeypatch, read_feed, tmp_path: Path
) -> None:
    """A corrupt PM file must not mask the terminal outcome (fail-open contract)."""
    db_path = tmp_path / "pm.sqlite"
    db_path.write_bytes(b"not a sqlite database at all")
    monkeypatch.setenv("PM_DB_PATH", str(db_path))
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
    events = read_feed(loop_env)
    assert [event for event in events if event["event"] == "reconcile_terminal"]
    unavailable = [event for event in events if event["event"] == "reconcile_pm_view_unavailable"]
    assert unavailable
    assert "sqlite" in str(unavailable[-1]["data"]["reason"]).lower()


def test_snapshot_fallback_outside_the_loop_env_is_reported_as_degraded(
    loop_env: Path, monkeypatch, read_feed, tmp_path: Path
) -> None:
    """A stale operator snapshot must not masquerade as a live PM view.

    ``PM_DB_PATH`` is set but unusable, and a snapshot exists: the data is real
    but old, so the event must say *degraded*, not stay silent and not claim
    the view is simply unavailable.
    """
    (loop_env / "pm_state.json").write_text(
        json.dumps({"task_id": "T-4479", "status": "done", "progress": 100}),
        encoding="utf-8",
    )
    monkeypatch.setenv("PM_DB_PATH", str(tmp_path / "missing.sqlite"))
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
    assert "pm_status_ahead_of_round_outcome" in result["mismatches"]
    events = read_feed(loop_env)
    degraded = [event for event in events if event["event"] == "reconcile_pm_view_degraded"]
    assert degraded
    assert "PM_DB_PATH" in str(degraded[-1]["data"]["reason"])
    assert not [event for event in events if event["event"] == "reconcile_pm_view_unavailable"]


@pytest.mark.parametrize(
    ("row", "expect_status", "expect_progress"),
    [
        ((4479, "done", None), "done", None),
        ((4479, "done", "100"), "done", None),
        ((4479, 7, 100), None, None),
    ],
    ids=["null-progress", "text-progress", "non-text-status"],
)
def test_malformed_pm_column_types_degrade_only_what_is_unusable(
    row: tuple[object, ...],
    expect_status: str | None,
    expect_progress: int | None,
    loop_env: Path,
    monkeypatch,
    tmp_path: Path,
) -> None:
    """PM column types are not guaranteed; only the unusable leg may drop.

    A NULL or TEXT ``progress`` is survivable data and must not cost us the
    ``status`` leg; a non-text ``status`` costs the whole view because the
    comparison is string-based.
    """
    db_path = tmp_path / "pm.sqlite"
    with sqlite3.connect(db_path) as conn:
        # No declared affinity on purpose: a TEXT column would coerce the int
        # status to '7' and make the non-text branch unreachable.
        conn.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY, status, progress)")
        conn.execute("INSERT INTO tasks(id, status, progress) VALUES (?, ?, ?)", row)
    monkeypatch.setenv("PM_DB_PATH", str(db_path))

    status, progress, task_id, reason = orchestrator._read_pm_state_for_reconcile(
        orchestrator._resolve_paths().root, "T-4479"
    )
    assert status == expect_status
    assert progress == expect_progress
    if expect_status is None:
        assert task_id is None
        assert reason is not None
    else:
        assert task_id == "T-4479"
        assert reason is None


def test_oversized_snapshot_does_not_raise_out_of_reconcile(
    loop_env: Path, monkeypatch, read_feed
) -> None:
    """A snapshot past the JSON size cap must degrade, never abort the round.

    ``_read_json_if_exists`` deliberately raises ``ConfigError`` for oversized
    payloads. Post-terminal reconciliation must not inherit that: an exception
    here would swallow the failure being reported and drop every feed event.
    """
    (loop_env / "pm_state.json").write_text(
        json.dumps({"task_id": "T-4479", "status": "done", "progress": 100}) + " " * (6 * 1024 * 1024),
        encoding="utf-8",
    )
    monkeypatch.delenv("PM_DB_PATH", raising=False)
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
    events = read_feed(loop_env)
    assert [event for event in events if event["event"] == "reconcile_terminal"]
    unavailable = [event for event in events if event["event"] == "reconcile_pm_view_unavailable"]
    assert unavailable
    assert "maximum size" in str(unavailable[-1]["data"]["reason"])
