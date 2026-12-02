"""T-4479 AC1 — a terminal round must not leave the worker family alive.

Incident shape (#4479 / #4304): the round subprocess decided ``rc=3`` at
07:12:40 while the worker kept running, committed at 07:27:39, and the
post-commit hook marked the PM task done at 07:30:03. The outer loop's
``finally`` only reaps its direct child *while it is still alive*, so a
terminated round subprocess left the worker group behind — the log line
"abandoning blocked stdout reader ... grandchild may hold the pipe" is that
survivor holding the pipe.

The fix terminates the family **by pgid**, which still works after the group
leader has been reaped. These tests use real local processes only; nothing
touches the network, the real PM database, or ``h2iso``.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from loop_kit import orchestrator
from loop_kit._process_tree import popen_tree_kwargs, terminate_process_family

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX process-group assertions")

# Contract: the terminal path must be done within the 5 s reap budget.
TERMINAL_BUDGET_SEC = 5.0


def _spawn_sleeper() -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **popen_tree_kwargs(),
    )


def _wait_dead(proc: subprocess.Popen[str], timeout: float = TERMINAL_BUDGET_SEC) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return True
        time.sleep(0.05)
    return proc.poll() is not None


def test_terminate_process_family_kills_pipe_holder_after_leader_reaped() -> None:
    """A survivor outlives its group leader; a pgid sweep still reaches it.

    This is the discriminating case for the incident: the round subprocess is
    gone (so ``Popen.terminate()`` and ``poll()-guarded`` cleanup are no-ops),
    but its group still holds the process that keeps the pipe open.
    """
    leader = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
            "time.sleep(120)",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **popen_tree_kwargs(),
    )
    grandchild = None
    try:
        # Let the grandchild exist before the leader is killed.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            out = subprocess.run(
                ["ps", "-eo", "pid=,ppid="],
                capture_output=True,
                text=True,
                check=False,
            ).stdout
            children = [int(line.split()[0]) for line in out.splitlines() if int(line.split()[1]) == leader.pid]
            if children:
                grandchild = children[0]
                break
            time.sleep(0.05)
        assert grandchild is not None, "grandchild was never spawned"
        os.kill(leader.pid, 9)
        leader.wait(timeout=5)
        assert leader.poll() is not None

        signalled = terminate_process_family(leader.pid, timeout_sec=TERMINAL_BUDGET_SEC)

        assert grandchild in signalled
        deadline = time.monotonic() + TERMINAL_BUDGET_SEC
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with pytest.raises(ProcessLookupError):
            os.kill(grandchild, 0)
    finally:
        if leader.poll() is None:  # pragma: no cover - defensive
            leader.kill()
        if grandchild is not None:  # pragma: no cover - defensive
            with contextlib.suppress(ProcessLookupError):
                os.kill(grandchild, 9)


def test_terminal_failure_terminates_registered_worker_family(loop_env: Path, monkeypatch, read_feed) -> None:
    """``_fail_single_round`` is the chokepoint every terminal failure crosses."""
    card_path = loop_env / "task_card.json"
    card_path.write_text(json.dumps({"task_id": "T-4479", "goal": "terminal semantics"}), encoding="utf-8")
    (loop_env / "state.json").write_text(
        json.dumps(
            {
                "state": "awaiting_work",
                "round": 2,
                "task_id": "T-OTHER",
                "base_sha": "deadbeef",
                "run_id": "run-t4479",
            }
        ),
        encoding="utf-8",
    )
    # Archiving requires bus identity to match; the mismatch is the point here.
    monkeypatch.setattr(orchestrator, "_archive_state_for_round", lambda *a, **k: None)

    worker = _spawn_sleeper()
    try:
        orchestrator._ACTIVE_FAMILIES["worker"] = worker.pid

        with pytest.raises(SystemExit) as exc:
            orchestrator._run_single_round(
                config=orchestrator.RunConfig(task_path=str(card_path), allow_dirty=True),
                round_num=2,
                single_round=True,
                paths=orchestrator._resolve_paths(),
            )

        assert exc.value.code == 3
        assert _wait_dead(worker), "worker family survived the terminal failure"
    finally:
        if worker.poll() is None:  # pragma: no cover - defensive
            worker.kill()

    events = [event for event in read_feed(loop_env) if event["event"] == "worker_subtree_terminated"]
    assert events, "terminal path emitted no worker_subtree_terminated event"
    payload = events[-1]["data"]
    assert payload["code"] == "worker_subtree_terminated"
    assert payload["pgid"] == worker.pid
    assert worker.pid in payload["signalled_pids"]


def test_terminal_termination_is_observable_when_nothing_was_running(loop_env: Path, read_feed) -> None:
    """No registry entry -> still emit the anchor, so silence is not the default."""
    signalled = orchestrator._terminate_worker_subtree_on_terminal(
        context="unit-test",
        paths=orchestrator._resolve_paths(),
    )
    assert signalled == []
    events = [event for event in read_feed(loop_env) if event["event"] == "worker_subtree_terminated"]
    assert events, "the terminal anchor must be emitted even with no live family"
    assert events[-1]["data"]["code"] == "worker_subtree_terminated"
