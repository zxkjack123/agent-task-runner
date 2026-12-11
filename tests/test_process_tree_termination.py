"""Terminal-state termination of a dispatched CLI family (PM #5485).

Incident shape (#4479a): a round reached a terminal state while the
codex/claude/opencode process family was still running. ``Popen.terminate()``
signals only the direct child, so grandchildren (shell wrappers, MCP shims,
sub-agents) survived — and, because they inherit the stdout/stderr write ends,
the pipe-reader threads never saw EOF.

These tests use real local processes only: no network, no external binaries
beyond ``sys.executable``, and each test finishes well inside 300 s.
`

The three properties asserted here are independent, so a partial regression
fails a specific case rather than the whole file:

1. a dispatched CLI is spawned as its own group leader (``popen_tree_kwargs``);
2. SIGTERM+SIGKILL reaches grandchildren, including one that escaped the group
   with ``setsid()`` and one left in the group after its leader was reaped;
3. the family is gone inside the 5 s terminal budget.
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

from loop_kit import _core as loop_core
from loop_kit._process_tree import (
    iter_descendant_pids,
    popen_tree_kwargs,
    terminate_process_tree,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX process-group assertions")

# Upper bound from the task contract: no survivor 5 s after the terminal state.
TERMINAL_BUDGET_SEC = 5.0


# ── fixtures: a real three-generation tree ───────────────────────────────────
def _write_tree_scripts(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Write launcher -> child -> grandchild scripts; each records its pid."""
    grandchild = tmp_path / "grandchild.py"
    grandchild.write_text(
        "import os, sys, time\n"
        "if sys.argv[1] == '1':\n"
        "    os.setsid()\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    child = tmp_path / "child.py"
    child.write_text(
        "import json, os, subprocess, sys, time\n"
        "pids_path, grand_path, escape = sys.argv[1:4]\n"
        "pids = json.load(open(pids_path))\n"
        "pids.append(os.getpid())\n"
        "json.dump(pids, open(pids_path, 'w'))\n"
        "g = subprocess.Popen([sys.executable, grand_path, escape])\n"
        "pids = json.load(open(pids_path))\n"
        "pids.append(g.pid)\n"
        "json.dump(pids, open(pids_path, 'w'))\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    launcher = tmp_path / "launcher.py"
    launcher.write_text(
        "import json, os, subprocess, sys, time\n"
        "pids_path, child_path, grand_path, escape, linger = sys.argv[1:6]\n"
        "json.dump([os.getpid()], open(pids_path, 'w'))\n"
        "subprocess.Popen([sys.executable, child_path, pids_path, grand_path, escape])\n"
        "if linger == '1':\n"
        "    time.sleep(120)\n",
        encoding="utf-8",
    )
    return launcher, child, grandchild


def _read_pids(path: Path, expected: int, *, timeout: float = 20.0) -> list[int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, list) and len(data) >= expected:
            return [int(pid) for pid in data]
        time.sleep(0.02)
    raise AssertionError(f"{path} never reported {expected} pids within {timeout:.0f}s")


def _wait_for_group_leader(pid: int, *, timeout: float = 20.0) -> int:
    """Wait until ``pid`` leads its own process group, then return that group id.

    ``child.py`` records a grandchild's pid right after ``Popen`` returns, but the
    grandchild only calls ``setsid()`` once the fresh interpreter has started
    running it. ``_read_pids`` waits for the pid to *appear*, not for ``setsid``
    to *finish*, so asserting ``getpgid(pid) == pid`` straight away is a race: on
    a loaded machine the child is still in its parent's group and the assertion
    fails with a mismatched pair (T-6510). Waiting here makes "the fixture has
    escaped" a precondition of the test rather than an assertion inside it.

    Returns the group id so the caller can also assert the escape is real.
    """
    deadline = time.monotonic() + timeout
    last_seen = "unknown (process gone)"
    while time.monotonic() < deadline:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            pgid = os.getpgid(pid)
            last_seen = str(pgid)
            if pgid == pid:
                return pgid
        time.sleep(0.02)
    # Distinguish "still in its parent's group" from "died before breaking away".
    raise AssertionError(
        f"pid {pid} never became a process-group leader within {timeout:.0f}s "
        f"(last observed pgid: {last_seen})"
    )


def _spawn_tree(
    tmp_path: Path,
    *,
    escape_setsid: bool = False,
    leader_lingers: bool = True,
) -> tuple[subprocess.Popen[str], list[int]]:
    """Spawn launcher -> child -> grandchild and return the leader plus all pids.

    Returns once the tree has *reported* its pids and, when ``escape_setsid`` is
    set, once the grandchild is confirmed to lead its own group — otherwise the
    caller would race the grandchild's ``setsid()`` (T-6510).
    """
    launcher, child, grandchild = _write_tree_scripts(tmp_path)
    pids_path = tmp_path / "pids.json"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(launcher),
            str(pids_path),
            str(child),
            str(grandchild),
            "1" if escape_setsid else "0",
            "1" if leader_lingers else "0",
        ],
        # Production spawn contract under test.
        **popen_tree_kwargs(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    pids = _read_pids(pids_path, 2 if not leader_lingers else 3)
    if escape_setsid:
        # Block until setsid() has actually taken effect, so no caller can race it.
        _wait_for_group_leader(pids[-1])
    return proc, pids


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":  # pragma: no cover - file is POSIX-only
        return False
    stat = Path(f"/proc/{pid}/stat")
    with contextlib.suppress(OSError):
        text = stat.read_text(encoding="utf-8", errors="replace")
        close = text.rfind(")")
        if close >= 0:
            fields = text[close + 2 :].split()
            if fields and fields[0] in {"Z", "X", "x"}:
                return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _assert_family_gone(pids: list[int], *, budget_sec: float = TERMINAL_BUDGET_SEC) -> float:
    started = time.monotonic()
    deadline = started + budget_sec
    while time.monotonic() < deadline:
        survivors = [pid for pid in pids if _pid_alive(pid)]
        if not survivors:
            return time.monotonic() - started
        time.sleep(0.02)
    survivors = [pid for pid in pids if _pid_alive(pid)]
    raise AssertionError(f"family survived {budget_sec}s terminal budget: pids={survivors}")


def _cleanup(pids: list[int]) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, 9)


# ── 1. spawn contract ────────────────────────────────────────────────────────
def test_popen_tree_kwargs_makes_the_child_a_group_leader() -> None:
    kwargs = popen_tree_kwargs()
    assert kwargs.get("start_new_session") is True, "dispatched CLI must lead its own session/group"

    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
    try:
        assert os.getpgid(proc.pid) == proc.pid, "child pid must equal its process-group id"
        assert os.getpgid(proc.pid) != os.getpgrp(), "child must not share the orchestrator's group"
    finally:
        terminate_process_tree(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=TERMINAL_BUDGET_SEC)


# ── 2. the whole tree dies, including settled-away grandchildren ─────────────
def test_terminate_process_tree_kills_three_generations(tmp_path: Path) -> None:
    proc, pids = _spawn_tree(tmp_path)
    try:
        assert len(pids) == 3
        for pid in pids:
            assert _pid_alive(pid), f"expected pid {pid} alive before termination"
        # Without the escape flag the grandchild stays in the leader's group — the
        # mirror of the escapee test, so a fixture that ignores the flag is caught
        # instead of silently making the escapee test vacuous.
        assert os.getpgid(pids[-1]) == os.getpgid(proc.pid)
        # The middle generation is reachable from the leader before any kill.
        assert set(pids[1:]) <= set(iter_descendant_pids(proc.pid))

        signalled = terminate_process_tree(proc)
        assert set(pids) <= set(signalled), f"signalled={signalled} pids={pids}"
        proc.wait(timeout=TERMINAL_BUDGET_SEC)

        elapsed = _assert_family_gone(pids)
        assert elapsed < TERMINAL_BUDGET_SEC
    finally:
        _cleanup(pids)


def test_terminate_process_tree_reaps_setsid_escapee(tmp_path: Path) -> None:
    """A grandchild that called setsid() leaves the group but not the tree."""
    proc, pids = _spawn_tree(tmp_path, escape_setsid=True)
    try:
        grandchild_pid = pids[-1]
        # _spawn_tree already waited out the setsid() race (T-6510), so this is a
        # property of the tree, not a race: the escapee leads its own group.
        assert os.getpgid(grandchild_pid) == grandchild_pid, "fixture must have escaped the group"
        assert os.getpgid(grandchild_pid) != os.getpgid(proc.pid)

        terminate_process_tree(proc)
        proc.wait(timeout=TERMINAL_BUDGET_SEC)

        _assert_family_gone(pids)
    finally:
        _cleanup(pids)


def test_terminate_process_tree_reaps_group_after_leader_was_reaped(tmp_path: Path) -> None:
    """Terminal paths can arrive after the leader is gone; the group outlives it."""
    proc, pids = _spawn_tree(tmp_path, leader_lingers=False)
    leader_pid = proc.pid
    try:
        proc.wait(timeout=TERMINAL_BUDGET_SEC)  # reaped: pid no longer resolvable
        assert not Path(f"/proc/{leader_pid}").exists()

        terminate_process_tree(leader_pid)

        _assert_family_gone(pids)
    finally:
        _cleanup(pids)


# ── 2b. orphaned group: middle generation daemonizes, then dies ─────────────
def test_daemonized_grandchild_found_after_its_parent_exits(tmp_path: Path) -> None:
    """A sub-agent that setsid()s and exits leaves a reparented orphan.

    Its PPID link is gone (reparented to init) and its group id is its dead
    parent's pid, so only the remembered-group edge can reach it.
    """
    pidfile = tmp_path / "orphan.json"
    grandchild = tmp_path / "orphan_grandchild.py"
    grandchild.write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
    middle = tmp_path / "orphan_middle.py"
    middle.write_text(
        "import json, os, subprocess, sys, time\n"
        "pidfile, grand_path = sys.argv[1:3]\n"
        "os.setsid()\n"
        "g = subprocess.Popen([sys.executable, grand_path])\n"
        "json.dump([os.getpid(), g.pid], open(pidfile, 'w'))\n",
        encoding="utf-8",
    )
    leader = tmp_path / "orphan_leader.py"
    leader.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2], sys.argv[3]])\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [sys.executable, str(leader), str(middle), str(pidfile), str(grandchild)],
        **popen_tree_kwargs(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    middle_pid, orphan_pid = _read_pids(pidfile, 2)
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and middle_pid and _pid_alive(middle_pid):
            time.sleep(0.02)
        assert _pid_alive(orphan_pid), "orphan must still be running in this fixture"
        assert os.getpgid(orphan_pid) == middle_pid, "orphan must sit in its dead parent's group"

        signalled = terminate_process_tree(proc)
        proc.wait(timeout=TERMINAL_BUDGET_SEC)

        # The orphan must be reported as part of the family — otherwise the
        # "5s后无存活" claim cannot be audited from the return value.
        assert orphan_pid in signalled, f"orphan {orphan_pid} not reported in family: {signalled}"
        _assert_family_gone([orphan_pid])
    finally:
        _cleanup([middle_pid, orphan_pid])


# ── 2c. escalation: a family that ignores SIGTERM must still die ────────────
def test_terminate_process_tree_escalates_to_sigkill(tmp_path: Path) -> None:
    """SIGTERM alone is not enough for wrappers that trap it."""
    script = tmp_path / "stubborn.py"
    script.write_text(
        "import os, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "base, depth = sys.argv[1], int(sys.argv[2])\n"
        "open(f'{base}.{depth}', 'w').write(str(os.getpid()))\n"
        "if depth < 2:\n"
        "    subprocess.Popen([sys.executable, sys.argv[0], base, str(depth + 1)])\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    base = tmp_path / "stubborn"
    proc = subprocess.Popen(
        [sys.executable, str(script), str(base), "0"],
        **popen_tree_kwargs(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    pids: list[int] = []
    try:
        deadline = time.monotonic() + 20.0
        while len(pids) < 3 and time.monotonic() < deadline:
            pids = []
            for depth in range(3):
                with contextlib.suppress(OSError, ValueError):
                    pids.append(int(Path(f"{base}.{depth}").read_text(encoding="utf-8")))
            time.sleep(0.02)
        assert len(pids) == 3, f"fixture only produced {pids}"

        started = time.monotonic()
        terminate_process_tree(proc)
        proc.wait(timeout=TERMINAL_BUDGET_SEC)
        elapsed = time.monotonic() - started

        _assert_family_gone(pids)
        assert elapsed < TERMINAL_BUDGET_SEC, f"escalation took {elapsed:.1f}s"
    finally:
        _cleanup(pids)


# ── 3. terminal-path helper used by _core ────────────────────────────────────
def test_finalize_process_tree_from_terminal_path_reaps_family(tmp_path: Path) -> None:
    proc, pids = _spawn_tree(tmp_path)
    try:
        loop_core._finalize_process_tree(proc, context="test terminal path")
        assert proc.poll() is not None, "direct child must be reaped by the terminal helper"
        _assert_family_gone(pids)
    finally:
        _cleanup(pids)


# ── 4. the reader thread that a survivor used to pin ─────────────────────────
_PIPE_HOLDER_SCRIPT = (
    "import json, os, subprocess, sys, time\n"
    "pids_path = sys.argv[1]\n"
    "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "json.dump([os.getpid(), g.pid], open(pids_path, 'w'))\n"
)


def test_blocked_stdout_reader_is_abandoned_and_family_reaped(tmp_path: Path, monkeypatch) -> None:
    """A pipe-holding grandchild must not pin the collector, and must still die."""
    pids_path = tmp_path / "pids.json"
    messages: list[str] = []
    monkeypatch.setattr(loop_core, "_log", lambda msg, paths=None: messages.append(msg))

    proc = subprocess.Popen(
        [sys.executable, "-c", _PIPE_HOLDER_SCRIPT, str(pids_path)],
        **popen_tree_kwargs(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    pids = _read_pids(pids_path, 2)
    grandchild_pid = pids[-1]
    try:
        start = time.monotonic()
        stdout, _stderr, returncode, timed_out = loop_core._collect_streamed_process_output(
            proc,
            role="worker",
            backend="codex",
            parse_event_fn=loop_core._require_registered_parse_event("codex"),
            stdin_text=None,
            timeout_sec=0,
            verbose=False,
        )
        elapsed = time.monotonic() - start
        assert isinstance(stdout, str)
        assert returncode == 0
        assert timed_out is False
        # The collector must return instead of blocking on the reader join...
        assert elapsed < 10.0, f"collector blocked {elapsed:.1f}s"
        # ...and say so, so operators can see the orphan was reclaimed later.
        assert any("abandoning blocked stdout reader" in message for message in messages), messages
        assert _pid_alive(grandchild_pid), "grandchild must outlive the leader in this fixture"

        # Terminal path reaps it even though the leader was already reaped.
        terminate_process_tree(proc.pid)
        _assert_family_gone([grandchild_pid])
    finally:
        _cleanup(pids)


# ── 5. terminal timeout path inside the collector ───────────────────────────
def test_collector_timeout_kills_the_family_not_only_the_child(tmp_path: Path, monkeypatch) -> None:
    """The dispatch timeout branch is a terminal path: the family must die."""
    messages: list[str] = []
    monkeypatch.setattr(loop_core, "_log", lambda msg, paths=None: messages.append(msg))

    proc, pids = _spawn_tree(tmp_path)
    try:
        start = time.monotonic()
        _stdout, _stderr, _returncode, timed_out = loop_core._collect_streamed_process_output(
            proc,
            role="worker",
            backend="codex",
            parse_event_fn=loop_core._require_registered_parse_event("codex"),
            stdin_text=None,
            timeout_sec=1,
            verbose=False,
        )
        elapsed = time.monotonic() - start
        assert timed_out is True
        assert elapsed < 20.0
        _assert_family_gone(pids)
    finally:
        _cleanup(pids)
