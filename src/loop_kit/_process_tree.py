"""Process-tree termination for the dispatched agent CLI families.

Incident context (PM #4479a / #5485): a round that ended in a terminal state
left the worker family alive — the ``codex`` / ``claude`` / ``opencode`` CLI
spawns its own children (shell wrappers, MCP shims, sub-agents), and killing
only the direct child (``Popen.terminate()``) leaves the grandchildren running
and, worse, holding the inherited stdout/stderr write ends so the reader
threads never see EOF.

Two mechanisms are therefore needed together:

* **Process group** — dispatched children must be spawned as the leader of
  their own session/group (``popen_tree_kwargs``) so a single ``killpg``
  reaches the whole family.
* **Descendant walk** — a grandchild that called ``setsid()`` escapes the
  group but keeps its parent link, so the family is also enumerated by
  walking ``PPID`` (and by group membership) out of ``/proc`` on Linux and
  ``ps`` on other POSIX systems.

Windows degrades to ``taskkill /T /F`` plus ``Popen.terminate()``/``kill()``:
there is no ``killpg`` equivalent and no ``/proc`` to walk.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path

# Bounded reclaim: the contract is "no survivor of the family within 5s after
# the terminal state is entered" (PM #5485), so the hard kill deadline is 5s.
DEFAULT_TERMINATE_TIMEOUT_SEC = 5.0
# SIGTERM -> SIGKILL escalation window. Kept short: a terminal transition must
# not spend its whole 5s budget waiting for a cooperative exit.
DEFAULT_TERMINATE_GRACE_SEC = 1.0

_POLL_INTERVAL_SEC = 0.05
# PIDs at or below this are kernel/init territory; never signal them.
_MIN_SIGNALLABLE_PID = 2


def popen_tree_kwargs() -> dict[str, object]:
    """Popen kwargs that put a dispatched CLI at the root of its own tree.

    ``start_new_session=True`` makes the child a session *and* group leader, so
    ``os.killpg(child.pid, ...)`` reaches every descendant that did not call
    ``setsid()`` itself. On Windows the equivalent isolation is
    ``CREATE_NEW_PROCESS_GROUP``; the tree walk there is handled by
    ``taskkill /T``.
    """
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return {"creationflags": flags} if flags else {}
    return {"start_new_session": True}


def _target_pid(target: subprocess.Popen[object] | int | None) -> int | None:
    if target is None:
        return None
    if isinstance(target, int):
        return target if target > _MIN_SIGNALLABLE_PID else None
    pid = getattr(target, "pid", None)
    if not isinstance(pid, int) or pid <= _MIN_SIGNALLABLE_PID:
        return None
    return pid


def _proc_stat(pid: int) -> tuple[int, int, str] | None:
    """Return ``(ppid, pgid, state)`` for ``pid`` on Linux, else ``None``."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # Field 2 (comm) is parenthesised and may itself contain spaces/parens.
    close = raw.rfind(")")
    if close < 0:
        return None
    fields = raw[close + 2 :].split()
    if len(fields) < 3:
        return None
    try:
        return int(fields[1]), int(fields[2]), fields[0]
    except ValueError:
        return None


def _process_table() -> dict[int, tuple[int, int, str]]:
    """Map pid -> (ppid, pgid, state) for the whole box."""
    table: dict[int, tuple[int, int, str]] = {}
    if os.name == "nt":  # pragma: no cover - Windows uses taskkill
        return table
    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            name = entry.name
            if not name.isdigit():
                continue
            pid = int(name)
            info = _proc_stat(pid)
            if info is not None:
                table[pid] = info
        return table
    return _process_table_via_ps()


def _process_table_via_ps() -> dict[int, tuple[int, int, str]]:  # pragma: no cover - non-Linux POSIX
    """POSIX fallback for hosts without /proc (macOS, BSD)."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        completed = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,pgid=,stat="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        table: dict[int, tuple[int, int, str]] = {}
        for line in completed.stdout.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            try:
                pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
            except ValueError:
                continue
            # ps stat is a compound token ("S+", "Ss"); only the zombie flag matters.
            table[pid] = (ppid, pgid, "Z" if parts[3].startswith("Z") else "S")
        return table
    return {}


def _pid_alive(pid: int) -> bool:
    """True only for a live, non-zombie pid.

    A zombie still answers ``kill(pid, 0)``, so the state field is required —
    otherwise a killed-but-unreaped child would look alive forever and the
    "no survivor within 5s" assertion could never hold.
    """
    if pid <= _MIN_SIGNALLABLE_PID:
        return False
    if os.name == "nt":  # pragma: no cover - Windows degraded path
        with contextlib.suppress(OSError, PermissionError):
            os.kill(pid, 0)
            return True
        return False
    info = _proc_stat(pid)
    if info is not None:
        return info[2] not in {"Z", "X", "x"}
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _group_is_live(pgid: int) -> bool:
    if pgid <= _MIN_SIGNALLABLE_PID or pgid == os.getpgrp():
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _collect_family(seed_pids: Iterable[int]) -> tuple[set[int], set[int]]:
    """Return (member pids, process groups) reachable from ``seed_pids``.

    Two edges are followed, because either one alone is insufficient: parent
    links catch a descendant that escaped its group with ``setsid()``, group
    membership catches a descendant whose parent already died and was
    reparented to init (its group id outlives its leader).

    ``seed_pids`` may include pids that are already gone — a group outlives
    its leader while members remain, so a previously signalled pid is still
    usable as a group id.
    """
    seeds = {pid for pid in seed_pids if isinstance(pid, int) and pid > _MIN_SIGNALLABLE_PID}
    groups: set[int] = set()
    if not seeds or os.name == "nt":  # pragma: no cover - Windows degraded path
        return set(seeds), groups
    own_group = os.getpgrp()
    table = _process_table()
    for seed in seeds:
        info = table.get(seed)
        if info is not None:
            if info[1] > _MIN_SIGNALLABLE_PID and info[1] != own_group:
                groups.add(info[1])
        elif _group_is_live(seed):
            groups.add(seed)
    members: set[int] = set(seeds)
    changed = True
    while changed:
        changed = False
        for pid, (ppid, pgid, _state) in table.items():
            if pid in members:
                continue
            in_group = pgid > _MIN_SIGNALLABLE_PID and pgid != own_group and pgid in groups
            if ppid in members or in_group:
                members.add(pid)
                changed = True
                if pgid > _MIN_SIGNALLABLE_PID and pgid != own_group:
                    groups.add(pgid)
    return members, groups


def _signal(target: int | None, sig: int) -> None:
    if target is None or target <= _MIN_SIGNALLABLE_PID:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.kill(target, sig)


def _signal_group(pgid: int, sig: int) -> None:
    if pgid <= _MIN_SIGNALLABLE_PID or pgid == os.getpgrp():
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pgid, sig)


def _fallback_terminate(target: subprocess.Popen[object] | None) -> None:
    """Degraded path: no pid (fake/exotic process object) -> plain terminate."""
    if target is None:
        return
    terminate = getattr(target, "terminate", None)
    if callable(terminate):
        with contextlib.suppress(OSError, ProcessLookupError):
            terminate()
            return
    kill = getattr(target, "kill", None)
    if callable(kill):
        with contextlib.suppress(OSError, ProcessLookupError):
            kill()


def _terminate_windows(pid: int, target: subprocess.Popen[object] | None) -> list[int]:
    """Windows has no process groups we can signal; taskkill /T walks the tree."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=DEFAULT_TERMINATE_TIMEOUT_SEC,
            check=False,
        )
    _fallback_terminate(target)
    return [pid]


def _sweep(seed_pids: set[int], sig: int) -> set[int]:
    members, groups = _collect_family(seed_pids)
    for pgid in sorted(groups):
        _signal_group(pgid, sig)
    for pid in sorted(members):
        _signal(pid, sig)
    return members


def terminate_process_family(
    pgid: int,
    seed_pids: Iterable[int] = (),
    *,
    grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC,
    timeout_sec: float = DEFAULT_TERMINATE_TIMEOUT_SEC,
) -> list[int]:
    """Terminate a whole process *group* plus any extra seeds.

    This is the terminal-path entry point when the group leader has already
    been reaped: the leader's pid is gone, but ``killpg(leader_pid)`` still
    reaches every survivor whose pgid is that pid — which is exactly the
    pipe-holder shape (``grandchild may hold the pipe``). ``terminate_process_tree``
    also sees the group, but only after walking ``/proc``; a bare pgid keeps
    this path independent of the leader's liveness.

    ``seed_pids`` may include already-dead pids (their group is still usable).
    """
    if os.name == "nt":  # pragma: no cover - Windows degraded path
        return _terminate_windows(pgid, None)

    seeds = {int(pid) for pid in seed_pids if isinstance(pid, int) and pid > _MIN_SIGNALLABLE_PID}
    if pgid > _MIN_SIGNALLABLE_PID and pgid != os.getpgrp():
        seeds.add(pgid)
    if not seeds:
        return []

    timeout = max(float(timeout_sec), 0.0)
    grace = max(min(float(grace_sec), timeout), 0.0)
    deadline = time.monotonic() + timeout

    members = _sweep(seeds, signal.SIGTERM)
    signalled = set(members)
    if pgid > _MIN_SIGNALLABLE_PID and pgid != os.getpgrp():
        _signal_group(pgid, signal.SIGTERM)

    grace_deadline = min(time.monotonic() + grace, deadline)
    while time.monotonic() < grace_deadline:
        if not any(_pid_alive(member) for member in signalled):
            break
        time.sleep(_POLL_INTERVAL_SEC)

    while time.monotonic() < deadline:
        survivors = [member for member in signalled if _pid_alive(member)]
        group_live = pgid > _MIN_SIGNALLABLE_PID and pgid != os.getpgrp() and _group_is_live(pgid)
        if not survivors and not group_live:
            break
        if pgid > _MIN_SIGNALLABLE_PID and pgid != os.getpgrp():
            _signal_group(pgid, signal.SIGKILL)
        signalled |= _sweep(seeds | signalled, signal.SIGKILL)
        time.sleep(_POLL_INTERVAL_SEC)

    return sorted(signalled)


def terminate_process_tree(
    target: subprocess.Popen[object] | int | None,
    *,
    grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC,
    timeout_sec: float = DEFAULT_TERMINATE_TIMEOUT_SEC,
) -> list[int]:
    """Terminate ``target`` and every descendant, bounded by ``timeout_sec``.

    ``target`` is a ``Popen`` (its ``pid`` is used) or a bare pid — including
    the pid of an already-reaped group leader, whose group may still hold
    survivors. SIGTERM is sent to the whole family first, then SIGKILL after
    ``grace_sec``; the function returns as soon as nothing is alive, and never
    blocks past ``timeout_sec``.

    Returns the pids that were signalled (best-effort, for logging/tests).
    """
    pid = _target_pid(target)
    if pid is None:
        _fallback_terminate(target if not isinstance(target, int) else None)
        return []
    if os.name == "nt":  # pragma: no cover - Windows degraded path
        return _terminate_windows(pid, target if not isinstance(target, int) else None)

    timeout = max(float(timeout_sec), 0.0)
    grace = max(min(float(grace_sec), timeout), 0.0)
    started = time.monotonic()
    deadline = started + timeout

    # Previously signalled members stay in the seed set: their groups outlive
    # them while other members (reparented orphans) remain.
    signalled = _sweep({pid}, signal.SIGTERM)

    grace_deadline = min(time.monotonic() + grace, deadline)
    while time.monotonic() < grace_deadline:
        if not any(_pid_alive(member) for member in signalled):
            break
        time.sleep(_POLL_INTERVAL_SEC)

    if any(_pid_alive(member) for member in signalled):
        signalled |= _sweep({pid} | signalled, signal.SIGKILL)

    while time.monotonic() < deadline:
        survivors = [member for member in signalled if _pid_alive(member)]
        if not survivors:
            break
        # A descendant that forked after the last sweep is caught here.
        signalled |= _sweep({pid} | signalled, signal.SIGKILL)
        time.sleep(_POLL_INTERVAL_SEC)

    return sorted(signalled)


def iter_descendant_pids(pid: int) -> list[int]:
    """Public read-only helper: every live descendant of ``pid`` (not ``pid``)."""
    members, _groups = _collect_family({pid})
    return sorted(member for member in members if member != pid and _pid_alive(member))
