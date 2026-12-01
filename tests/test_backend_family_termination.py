"""Per-backend-family convergence of terminal-state termination (PM #5485).

The terminal-state contract has to hold for every backend family, but the
families terminate through different machinery:

* **subprocess families** — ``codex`` / ``claude`` / ``opencode`` are spawned
  by ``_run_auto_dispatch`` and must lead their own process group so the
  terminal path can reap the whole tree (``_finalize_process_tree``);
* **dsh-SDK family** — in-process ``DeepSeekHarness.run``; termination is
  ``harness.close()``, and a ``close()`` failure must not replace the terminal
  outcome (the timeout/error tuple the caller acts on);
* **dsh-CLI family** — explicitly *not covered* here, folded into #5483; the
  evidence document must keep saying so, otherwise this suite goes red.

Each family has its own case so a regression in one does not hide behind the
others. Everything is local and offline: real ``sys.executable`` processes for
the subprocess family, a stub harness for the SDK family.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from loop_kit import _core as loop_core

SUBPROCESS_FAMILIES = ("codex", "claude", "opencode")
TERMINAL_BUDGET_SEC = 5.0
REPO_ROOT = Path(__file__).resolve().parents[1]
EVIDENCE_DOC = REPO_ROOT / "docs" / "evidence" / "4479a-ps-snapshot.md"


# ── shared fakes ────────────────────────────────────────────────────────────
class _FakeStdin:
    def write(self, text: str) -> int:
        return len(text)

    def close(self) -> None:
        return None


class _FakePipe:
    def __iter__(self):
        return iter(())

    def close(self) -> None:
        return None


class _FakeStreamProc:
    """Just enough Popen surface for ``_collect_streamed_process_output``."""

    def __init__(self) -> None:
        self.stdin = _FakeStdin()
        self.stdout = _FakePipe()
        self.stderr = _FakePipe()
        self.returncode: int | None = None
        self.wait_timeouts: list[float | None] = []

    def poll(self) -> int | None:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        self.returncode = 0
        return 0

    def terminate(self) -> None:
        self.returncode = -15

    def kill(self) -> None:
        self.returncode = -9


def _family_script(tmp_path: Path, *, escape_setsid: bool = False) -> Path:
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
        "pids_path, child_path, grand_path, escape = sys.argv[1:5]\n"
        "json.dump([os.getpid()], open(pids_path, 'w'))\n"
        "subprocess.Popen([sys.executable, child_path, pids_path, grand_path, escape])\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    return launcher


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


def _pid_alive(pid: int) -> bool:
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


def _wait_gone(pids: list[int], *, budget_sec: float = TERMINAL_BUDGET_SEC) -> None:
    deadline = time.monotonic() + budget_sec
    while time.monotonic() < deadline:
        if not any(_pid_alive(pid) for pid in pids):
            return
        time.sleep(0.02)
    raise AssertionError(f"family survived {budget_sec}s: {[pid for pid in pids if _pid_alive(pid)]}")


def _cleanup(pids: list[int]) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, 9)


# ── family 1: codex / claude / opencode (subprocess) ────────────────────────
@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group assertions")
@pytest.mark.parametrize("backend", SUBPROCESS_FAMILIES)
def test_subprocess_family_spawns_dispatch_in_its_own_tree(backend: str, monkeypatch) -> None:
    """``_run_auto_dispatch`` must spawn every subprocess family in its own group."""
    recorded: list[dict[str, object]] = []
    fake_proc = _FakeStreamProc()
    real_popen = subprocess.Popen

    def spy_popen(cmd, **kwargs):
        recorded.append(kwargs)
        return fake_proc

    monkeypatch.setattr(loop_core.subprocess, "Popen", spy_popen)
    monkeypatch.setattr(
        loop_core,
        "_agent_command",
        lambda name, prompt, resume_session_id=None: (["fake-cli"], None, "payload"),
    )
    monkeypatch.setattr(loop_core, "_log", lambda msg, paths=None: None)
    monkeypatch.setattr(loop_core, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(loop_core, "_write_dispatch_log", lambda *args, **kwargs: None)
    try:
        loop_core._run_auto_dispatch("worker", backend, "prompt", 0, dispatch_retries=0)
    finally:
        monkeypatch.setattr(loop_core.subprocess, "Popen", real_popen)

    assert recorded, f"dispatch for backend={backend} never spawned a process"
    kwargs = recorded[0]
    assert kwargs.get("start_new_session") is True, (
        f"backend={backend} dispatched without its own session: terminal kill cannot reach grandchildren"
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group assertions")
@pytest.mark.parametrize("backend", SUBPROCESS_FAMILIES)
def test_subprocess_family_terminal_helper_reaps_whole_tree(backend: str, tmp_path: Path) -> None:
    launcher = _family_script(tmp_path)
    pids_path = tmp_path / "pids.json"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(launcher),
            str(pids_path),
            str(tmp_path / "child.py"),
            str(tmp_path / "grandchild.py"),
            "1" if backend == "claude" else "0",
        ],
        **loop_core.popen_tree_kwargs(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    pids = _read_pids(pids_path, 3)
    try:
        assert proc.pid == pids[0]
        loop_core._finalize_process_tree(proc, context=f"test {backend} family")
        assert proc.poll() is not None
        _wait_gone(pids)
    finally:
        _cleanup(pids)


# ── family 2: dsh-SDK (in-process, harness.close) ────────────────────────────
class _DshResult:
    def __init__(self, finish_reason: str = "completed") -> None:
        self.session_id = "ses-test"
        self.final_response = "ok"
        self.finish_reason = finish_reason
        self.events: list[object] = []


def _install_fake_dsh_sdk(monkeypatch, harness_cls) -> None:
    package = types.ModuleType("deepseek_harness")
    errors = types.ModuleType("deepseek_harness.errors")

    class HarnessError(Exception):
        pass

    errors.HarnessError = HarnessError
    package.DeepSeekHarness = harness_cls
    package.errors = errors
    monkeypatch.setitem(sys.modules, "deepseek_harness", package)
    monkeypatch.setitem(sys.modules, "deepseek_harness.errors", errors)
    monkeypatch.setattr(loop_core, "_resolve_dsh_channels", lambda: [("stub", "http://stub", "key")])


def test_dsh_sdk_family_closes_harness_on_success(monkeypatch, tmp_path: Path) -> None:
    """The SDK family's terminal step is harness.close(); it must actually run."""
    instances: list[object] = []

    class StubHarness:
        def __init__(self, **kwargs) -> None:
            self.close_count = 0
            instances.append(self)

        def run(self, prompt: str, session_id: str | None = None):
            return _DshResult("completed")

        def close(self) -> None:
            self.close_count += 1

    _install_fake_dsh_sdk(monkeypatch, StubHarness)
    monkeypatch.setattr(loop_core, "ROOT", tmp_path)

    stdout, stderr, returncode, timed_out, _sid = loop_core._run_dsh_sdk_dispatch(
        "prompt",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=tmp_path,
    )

    assert (stderr, returncode, timed_out) == ("", 0, False)
    assert stdout == "ok"
    assert len(instances) == 1
    assert instances[0].close_count == 1, "harness.close() must be called exactly once on the terminal path"


def test_dsh_sdk_family_close_error_does_not_replace_terminal_outcome(monkeypatch, tmp_path: Path) -> None:
    """harness.close() raising must not swallow/replace the terminal outcome."""
    instances: list[object] = []

    class HangingHarness:
        def __init__(self, **kwargs) -> None:
            self.close_count = 0
            instances.append(self)

        def run(self, prompt: str, session_id: str | None = None):
            time.sleep(30)
            return _DshResult("completed")

        def close(self) -> None:
            self.close_count += 1
            raise RuntimeError("transport already dead")

    _install_fake_dsh_sdk(monkeypatch, HangingHarness)
    monkeypatch.setattr(loop_core, "ROOT", tmp_path)

    start = time.monotonic()
    stdout, stderr, returncode, timed_out, _sid = loop_core._run_dsh_sdk_dispatch(
        "prompt",
        role="worker",
        timeout_sec=1,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=tmp_path,
    )
    elapsed = time.monotonic() - start

    # A bare propagation of the close() RuntimeError would surface as an
    # exception here and lose the terminal timeout result entirely.
    assert timed_out is True, "terminal timeout outcome lost behind harness.close() error"
    assert returncode == -9
    assert "timeout" in stderr.lower()
    assert stdout == ""
    assert instances[0].close_count == 1, "harness.close() must still be attempted when timing out"
    assert elapsed < 15.0


# ── family 3: dsh-CLI (explicitly deferred to #5483) ────────────────────────
def test_dsh_cli_family_is_documented_as_not_covered() -> None:
    """The evidence doc is the only record that dsh-CLI is out of this card."""
    assert EVIDENCE_DOC.is_file(), f"missing evidence doc: {EVIDENCE_DOC}"
    text = EVIDENCE_DOC.read_text(encoding="utf-8")
    assert "dsh-CLI" in text, "evidence doc must name the dsh-CLI family"
    assert "未覆盖" in text, "dsh-CLI must be marked as not covered"
    assert "#5483" in text, "dsh-CLI must be traced to the #5483 follow-up"
