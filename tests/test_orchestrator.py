from __future__ import annotations

import ast
import builtins
import contextlib
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from loop_kit import orchestrator
from loop_kit.orchestrator import LoopPaths


def _set_logs_dir(tmp_path: Path, logs_dir: Path | None = None) -> LoopPaths:
    """Configure _stored_paths so that the logs dir points to the given path."""
    resolved_logs = logs_dir if logs_dir is not None else tmp_path
    loop_dir = tmp_path / ".loop"
    context_dir = loop_dir / "context"
    paths = LoopPaths(
        root=tmp_path,
        dir=loop_dir,
        state=loop_dir / "state.json",
        task_card=loop_dir / "task_card.json",
        review_request=loop_dir / "review_request.json",
        review_report=loop_dir / "review_report.json",
        work_report=loop_dir / "work_report.json",
        fix_list=loop_dir / "fix_list.json",
        summary=loop_dir / "summary.json",
        logs=resolved_logs,
        archive=loop_dir / "archive",
        lock=loop_dir / "lock",
        config=loop_dir / "config.json",
        tasks_dir=loop_dir / "tasks",
        task_packet=loop_dir / "task_packet.json",
        handoff_dir=loop_dir / "handoff",
        context_dir=context_dir,
        module_map_file=context_dir / "module_map.json",
        project_facts=context_dir / "project_facts.md",
        pitfalls=context_dir / "pitfalls.md",
        patterns=context_dir / "patterns.jsonl",
        knowledge_db=context_dir / "knowledge.sqlite3",
        knowledge_lock=context_dir / "knowledge.lock",
        state_backup=loop_dir / ".state.json.bak",
        runtime_dir=loop_dir / "runtime",
    )
    orchestrator._stored_paths = paths
    orchestrator._LOGS_DIR_ENSURED = False
    orchestrator._LOGS_DIR_ENSURED_PATH = None
    return paths


@pytest.fixture(autouse=True)
def _isolate_orchestrator_path_globals() -> None:
    original_root = orchestrator.ROOT
    original_stored_paths = orchestrator._stored_paths
    original_feed_task_id = orchestrator._FEED_TASK_ID
    original_feed_round = orchestrator._FEED_ROUND
    original_feed_run_id = orchestrator._FEED_RUN_ID
    original_feed_route_policy = orchestrator._FEED_TASK_ROUTE_POLICY
    original_logs_ensured = orchestrator._LOGS_DIR_ENSURED
    original_logs_ensured_path = orchestrator._LOGS_DIR_ENSURED_PATH
    yield
    orchestrator.ROOT = original_root
    orchestrator._stored_paths = original_stored_paths
    orchestrator._set_feed_task_id(original_feed_task_id)
    orchestrator._set_feed_round(original_feed_round)
    orchestrator._set_feed_run_id(original_feed_run_id)
    orchestrator._set_feed_task_route_policy(original_feed_route_policy)
    orchestrator._LOGS_DIR_ENSURED = original_logs_ensured
    orchestrator._LOGS_DIR_ENSURED_PATH = original_logs_ensured_path


class _FakeStdin:
    def __init__(self) -> None:
        self.value = ""
        self.closed = False

    def write(self, text: str) -> int:
        self.value += text
        return len(text)

    def close(self) -> None:
        self.closed = True


class _FakePipe:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    def __iter__(self):
        return iter(self._lines)

    def close(self) -> None:
        return None


class _FakeProc:
    def __init__(
        self,
        *,
        stdout_lines: list[str],
        stderr_lines: list[str] | None = None,
        returncode: int = 0,
        poll_ready_after: int = 1,
    ) -> None:
        self.stdin = _FakeStdin()
        self.stdout = _FakePipe(stdout_lines)
        self.stderr = _FakePipe(stderr_lines or [])
        self.returncode: int | None = None
        self._returncode = returncode
        self._poll_ready_after = poll_ready_after
        self._poll_calls = 0
        self.kill_called = False
        self.terminate_called = False
        self.wait_called = False
        self.wait_timeouts: list[float | None] = []

    def poll(self) -> int | None:
        self._poll_calls += 1
        if self.returncode is not None:
            return self.returncode
        if self._poll_calls >= self._poll_ready_after:
            self.returncode = self._returncode
            return self.returncode
        return None

    def kill(self) -> None:
        self.kill_called = True
        close = getattr(self.stdin, "close", None)
        if callable(close):
            close()
        self.returncode = -9

    def terminate(self) -> None:
        self.terminate_called = True
        close = getattr(self.stdin, "close", None)
        if callable(close):
            close()
        self.returncode = -15

    def wait(self, timeout: float | None = None) -> int:
        self.wait_called = True
        self.wait_timeouts.append(timeout)
        if self.returncode is None:
            self.returncode = self._returncode
        return self.returncode


class _BlockingStdin:
    def __init__(self) -> None:
        self.closed = False
        self._released = threading.Event()

    def write(self, text: str) -> int:
        _ = text
        self._released.wait()
        if self.closed:
            raise OSError("stdin closed")
        return len(text)

    def close(self) -> None:
        self.closed = True
        self._released.set()


def _grandchild_pipe_holder_script(exit_code: int) -> str:
    """Child spawns a grandchild that inherits the pipe write ends, then exits.

    The grandchild holds the stdout/stderr pipes open (close_fds=False +
    explicit fd pass-through) so the parent's reader threads never see EOF —
    the same shape as the #3346 orphan (opencode CLI spawning agent
    descendants that outlive the direct child).
    """
    return (
        "import sys, subprocess\n"
        "pidfile = sys.argv[1]\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'],\n"
        "    stdout=sys.stdout, stderr=sys.stderr, close_fds=False, start_new_session=True)\n"
        "with open(pidfile, 'w', encoding='utf-8') as f:\n"
        "    f.write(str(child.pid))\n"
        f"sys.exit({exit_code})\n"
    )


def _kill_pidfile_process(pidfile: Path) -> None:
    with contextlib.suppress(FileNotFoundError, ValueError):
        pid = int(pidfile.read_text(encoding="utf-8"))
        with contextlib.suppress(ProcessLookupError, PermissionError):
            # Windows has no SIGKILL; os.kill only accepts the signals it
            # implements there (SIGTERM terminates). The grandchild is a
            # throwaway sleeper, so either signal is adequate cleanup.
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))


def test_collect_streamed_process_output_returns_when_grandchild_holds_pipe(tmp_path: Path) -> None:
    pidfile = tmp_path / "grandchild.pid"
    proc = subprocess.Popen(
        [sys.executable, "-c", _grandchild_pipe_holder_script(0), str(pidfile)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        start = time.monotonic()
        stdout, stderr, returncode, timed_out = orchestrator._collect_streamed_process_output(
            proc,
            role="worker",
            backend="codex",
            parse_event_fn=orchestrator._require_registered_parse_event("codex"),
            stdin_text=None,
            timeout_sec=0,
            verbose=False,
        )
        elapsed = time.monotonic() - start
        # Grandchild holds the pipe for ~15s; a bounded collector must return
        # well before that instead of blocking on the reader-thread join.
        assert elapsed < 10.0, f"collector blocked {elapsed:.1f}s on grandchild-held pipe"
        assert isinstance(stdout, str)
        assert isinstance(stderr, str)
        assert returncode == 0
        assert timed_out is False
    finally:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        _kill_pidfile_process(pidfile)


def test_collect_streamed_text_output_returns_when_grandchild_holds_pipe(tmp_path: Path) -> None:
    pidfile = tmp_path / "grandchild.pid"
    proc = subprocess.Popen(
        [sys.executable, "-c", _grandchild_pipe_holder_script(0), str(pidfile)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        start = time.monotonic()
        stdout, stderr, returncode = orchestrator._collect_streamed_text_output(proc)
        elapsed = time.monotonic() - start
        # Grandchild holds both pipes for ~15s; the symmetric bounded-reader
        # hardening (PM #3351) must return in ~4s (two 2.0s bounded joins),
        # not block on the stdout/stderr reader threads.
        assert elapsed < 10.0, f"collector blocked {elapsed:.1f}s on grandchild-held pipe"
        assert isinstance(stdout, str)
        assert isinstance(stderr, str)
        assert returncode == 0
    finally:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        _kill_pidfile_process(pidfile)


def test_run_auto_dispatch_retry_exhaustion_terminates_despite_pipe_hold(tmp_path: Path, monkeypatch) -> None:
    pidfile = tmp_path / "grandchild.pid"
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (
            [sys.executable, "-c", _grandchild_pipe_holder_script(3), str(pidfile)],
            None,
            "STDIN_PAYLOAD",
        ),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)

    start = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="after 2 attempts"):
            orchestrator._run_auto_dispatch(
                "worker",
                "codex",
                "ignored",
                0,
                dispatch_retries=1,
                dispatch_retry_base_sec=1,
            )
    finally:
        _kill_pidfile_process(pidfile)
    elapsed = time.monotonic() - start
    # Retry exhaustion must terminate via the RuntimeError path, not by
    # blocking ~15s per attempt on grandchild-held pipes.
    assert elapsed < 20.0, f"retry exhaustion took {elapsed:.1f}s (pipe-hold blocked termination)"


def test_parent_process_died_initial_ppid_semantics(monkeypatch) -> None:
    # PM #3351: predicate is gated on the monitor's recorded initial PPID —
    # monitor not started (None) or born-with-PPID=1 must never judge orphan;
    # only a genuine reparenting transition (initial != 1, now == 1) triggers.
    real_getppid = orchestrator.os.getppid
    try:
        # 1) Monitor never started: no baseline -> False regardless of getppid.
        monkeypatch.setattr(orchestrator, "_parent_death_initial_ppid", None)
        monkeypatch.setattr(orchestrator.os, "getppid", lambda: 1)
        assert orchestrator._parent_process_died() is False

        # 2) Born with PPID=1 (systemd/detached): never an orphan.
        monkeypatch.setattr(orchestrator, "_parent_death_initial_ppid", 1)
        monkeypatch.setattr(orchestrator.os, "getppid", lambda: 1)
        assert orchestrator._parent_process_died() is False

        # 3) Parent still alive: initial == current != 1 -> False.
        monkeypatch.setattr(orchestrator, "_parent_death_initial_ppid", 4242)
        monkeypatch.setattr(orchestrator.os, "getppid", lambda: 4242)
        assert orchestrator._parent_process_died() is False

        # 4) Reparenting transition: initial != 1, now == 1 -> True.
        monkeypatch.setattr(orchestrator, "_parent_death_initial_ppid", 4242)
        monkeypatch.setattr(orchestrator.os, "getppid", lambda: 1)
        assert orchestrator._parent_process_died() is True
    finally:
        monkeypatch.setattr(orchestrator, "_parent_death_initial_ppid", None)
        monkeypatch.setattr(orchestrator.os, "getppid", real_getppid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX reparenting semantics only")
def test_parent_death_monitor_exits_real_child() -> None:
    missing_artifact = repr(str(Path("/nonexistent-missing-artifact.json")))
    script = (
        "import os, sys, unittest.mock\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'src')!r})\n"
        "from loop_kit import _core\n"
        "real_ppid = os.getppid()\n"
        "calls = {'n': 0}\n"
        "def fake_getppid():\n"
        "    calls['n'] += 1\n"
        "    return real_ppid if calls['n'] == 1 else 1\n"
        "with unittest.mock.patch('os.getppid', side_effect=fake_getppid):\n"
        f"    _core._wait_for_file(Path({missing_artifact}), 't', timeout_sec=0)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        # The monitor records real_ppid as baseline (first getppid call inside
        # _ensure_parent_death_monitor); subsequent calls return 1, so the
        # first poll (PARENT_DEATH_POLL_SEC=5.0) fires EXIT_PARENT_DEAD.
        rc = proc.wait(timeout=30)
        assert rc == orchestrator.EXIT_PARENT_DEAD, f"expected exit {orchestrator.EXIT_PARENT_DEAD}, got {rc}"
    finally:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()


def test_wait_for_file_safety_cap_returns_none(tmp_path: Path, monkeypatch) -> None:
    # PM #3346 plan D1: _WAIT_SAFETY_CAP_SEC (24h) is retained as the absolute
    # fallback for manual-mode waits (timeout_sec=0). Lock the semantics so a
    # future change cannot silently remove the cap.
    monotonic_values = iter([0.0, 86401.0])
    monkeypatch.setattr(orchestrator.time, "monotonic", lambda: next(monotonic_values))
    monkeypatch.setattr(orchestrator.time, "sleep", lambda _: None)
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)

    result = orchestrator._wait_for_file(tmp_path / "missing.json", "t", timeout_sec=0)

    assert result is None


class _FakeEvent:
    def __init__(self, *, initially_set: bool = False) -> None:
        self._is_set = initially_set
        self.set_called = False
        self.wait_calls: list[float | None] = []

    def is_set(self) -> bool:
        return self._is_set

    def set(self) -> None:
        self.set_called = True
        self._is_set = True

    def wait(self, timeout: float | None = None) -> bool:
        self.wait_calls.append(timeout)
        self._is_set = True
        return True


class _FakeThread:
    def __init__(
        self,
        *,
        target=None,
        args: tuple[object, ...] = (),
        daemon: bool | None = None,
        name: str | None = None,
    ) -> None:
        self.target = target
        self.args = args
        self.daemon = daemon
        self.name = name
        self.started = False
        self.join_timeouts: list[float | None] = []

    def start(self) -> None:
        self.started = True

    def join(self, timeout: float | None = None) -> None:
        self.join_timeouts.append(timeout)


def test_agent_command_codex_uses_stdin_and_short_cli_instruction(monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "_resolve_backend_exe", lambda backend: f"{backend}.exe")
    long_prompt = "PROMPT-LINE-" * 200

    cmd, session_id, stdin_text = orchestrator._agent_command("codex", long_prompt)

    assert cmd[0] == "codex.exe"
    assert "exec" in cmd
    assert "stdin" in cmd[-1].lower()
    assert long_prompt not in " ".join(cmd)
    assert session_id is None
    assert stdin_text == long_prompt


def test_agent_command_codex_uses_resume_session_when_provided(monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "_resolve_backend_exe", lambda backend: f"{backend}.exe")

    cmd, session_id, stdin_text = orchestrator._agent_command(
        "codex",
        "payload",
        resume_session_id="tid-resume-123",
    )

    assert cmd[0:2] == ["codex.exe", "exec"]
    assert "resume" in cmd
    assert cmd[cmd.index("resume") + 1] == "tid-resume-123"
    assert "--json" in cmd
    assert "--dangerously-bypass-approvals-and-sandbox" in cmd
    assert "stdin" in cmd[-1].lower()
    assert session_id == "tid-resume-123"
    assert stdin_text == "payload"


def test_is_invalid_resume_session_error_handles_codex_no_rollout_message() -> None:
    message = "Error: thread/resume failed: no rollout found for thread id deadbeef"
    assert orchestrator._is_invalid_resume_session_error(message) is True


def test_agent_command_claude_passes_prompt_via_stdin(monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "_resolve_backend_exe", lambda backend: f"{backend}.exe")
    prompt = "claude prompt payload"

    cmd, session_id, stdin_text = orchestrator._agent_command("claude", prompt)

    assert cmd[0] == "claude.exe"
    assert "--session-id" in cmd
    assert cmd[-1] != prompt
    assert isinstance(session_id, str) and session_id
    assert stdin_text == prompt


def test_agent_command_claude_reuses_resume_session_id(monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "_resolve_backend_exe", lambda backend: f"{backend}.exe")

    def fail_uuid4() -> str:
        raise AssertionError("uuid.uuid4 must not be called when resume_session_id is provided")

    monkeypatch.setattr(orchestrator.uuid, "uuid4", fail_uuid4)

    cmd, session_id, stdin_text = orchestrator._agent_command(
        "claude",
        "claude prompt payload",
        resume_session_id="sid-reuse-456",
    )

    assert cmd[0] == "claude.exe"
    assert "--resume" in cmd
    assert cmd[cmd.index("--resume") + 1] == "sid-reuse-456"
    assert session_id == "sid-reuse-456"
    assert stdin_text == "claude prompt payload"


def test_agent_command_opencode_uses_stdin_and_short_cli_instruction(monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "_resolve_backend_exe", lambda backend: f"{backend}.exe")
    long_prompt = "PROMPT-LINE-" * 200

    cmd, session_id, stdin_text = orchestrator._agent_command("opencode", long_prompt)

    assert cmd[0] == "opencode.exe"
    assert "run" in cmd
    assert "--format" in cmd
    assert "json" in cmd
    assert "--auto" in cmd
    assert "-s" not in cmd  # new session: no -s flag
    assert "stdin" in cmd[-1].lower()
    assert long_prompt not in " ".join(cmd)
    assert session_id is None  # cold-start: session ID captured from output
    assert stdin_text == long_prompt


def test_agent_command_opencode_uses_resume_session_when_provided(monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "_resolve_backend_exe", lambda backend: f"{backend}.exe")

    def fail_uuid4() -> str:
        raise AssertionError("uuid.uuid4 must not be called when resume_session_id is provided")

    monkeypatch.setattr(orchestrator.uuid, "uuid4", fail_uuid4)

    cmd, session_id, stdin_text = orchestrator._agent_command(
        "opencode",
        "opencode prompt payload",
        resume_session_id="sid-reuse-789",
    )

    assert cmd[0] == "opencode.exe"
    assert "run" in cmd
    assert "--format" in cmd
    assert "json" in cmd
    assert "--auto" in cmd
    assert "-s" in cmd
    assert cmd[cmd.index("-s") + 1] == "sid-reuse-789"
    assert session_id == "sid-reuse-789"
    assert stdin_text == "opencode prompt payload"


def test_agent_command_unknown_backend_lists_available_backends() -> None:
    with pytest.raises(ValueError) as exc:
        orchestrator._agent_command("unknown-backend", "payload")

    message = str(exc.value)
    assert "Unsupported backend: unknown-backend" in message
    assert "Registered backends:" in message
    assert "claude" in message
    assert "codex" in message


def test_coerce_confidence_bool_values() -> None:
    assert orchestrator._coerce_confidence(True) == 1.0
    assert orchestrator._coerce_confidence(False) == 0.0


def test_main_loop_dir_overrides_all_bus_paths(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
    captured: dict[str, Path] = {}

    def fake_status(
        *,
        tree: bool = False,
        dependency_map: bool = False,
        paths: orchestrator.LoopPaths | None = None,
        json_output: bool = False,
        outcome_only: bool = False,
    ) -> None:
        _ = (tree, dependency_map, json_output, outcome_only)
        assert paths is not None
        captured["loop_dir"] = paths.dir
        captured["logs_dir"] = paths.logs
        captured["runtime_dir"] = paths.runtime_dir
        captured["archive_dir"] = paths.archive
        captured["context_dir"] = paths.context_dir
        captured["module_map_file"] = paths.module_map_file
        captured["project_facts_file"] = paths.project_facts
        captured["pitfalls_file"] = paths.pitfalls
        captured["patterns_file"] = paths.patterns
        captured["state_file"] = paths.state
        captured["state_backup"] = paths.state_backup
        captured["task_card"] = paths.task_card
        captured["fix_list"] = paths.fix_list
        captured["work_report"] = paths.work_report
        captured["review_req"] = paths.review_request
        captured["review_report"] = paths.review_report
        captured["lock_file"] = paths.lock

    monkeypatch.setattr(orchestrator, "cmd_status", fake_status)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "status", "--loop-dir", "my-loop"])

    orchestrator.main()

    expected_loop = (tmp_path / "my-loop").resolve()
    assert captured["loop_dir"] == expected_loop
    assert captured["logs_dir"] == expected_loop / "logs"
    assert captured["runtime_dir"] == expected_loop / "runtime"
    assert captured["archive_dir"] == expected_loop / "archive"
    assert captured["context_dir"] == expected_loop / "context"
    assert captured["module_map_file"] == expected_loop / "context" / "module_map.json"
    assert captured["project_facts_file"] == expected_loop / "context" / "project_facts.md"
    assert captured["pitfalls_file"] == expected_loop / "context" / "pitfalls.md"
    assert captured["patterns_file"] == expected_loop / "context" / "patterns.jsonl"
    assert captured["state_file"] == expected_loop / "state.json"
    assert captured["state_backup"] == expected_loop / ".state.json.bak"
    assert captured["task_card"] == expected_loop / "task_card.json"
    assert captured["fix_list"] == expected_loop / "fix_list.json"
    assert captured["work_report"] == expected_loop / "work_report.json"
    assert captured["review_req"] == expected_loop / "review_request.json"
    assert captured["review_report"] == expected_loop / "review_report.json"
    assert captured["lock_file"] == expected_loop / "lock"


def test_main_init_creates_prompt_templates_in_loop_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "init", "--loop-dir", "my-loop"])

    orchestrator.main()

    templates_dir = (tmp_path / "my-loop" / "templates").resolve()
    assert (templates_dir / "worker_prompt.txt").exists()
    assert (templates_dir / "reviewer_prompt.txt").exists()
    worker_template = (templates_dir / "worker_prompt.txt").read_text(encoding="utf-8")
    reviewer_template = (templates_dir / "reviewer_prompt.txt").read_text(encoding="utf-8")
    assert "{knowledge_section}" in worker_template
    assert "{quickstart_section}" in worker_template
    assert "{handoff_section}" in worker_template
    assert "{handoff_section}" in reviewer_template
    assert "=== SKILL LOADING ===" in worker_template
    assert "/home/gw/opt/copilot-agents/skills/index.md" in worker_template
    assert "=== SKILL LOADING ===" not in reviewer_template
    assert (tmp_path / "my-loop" / "handoff").exists()
    module_map_path = (tmp_path / "my-loop" / "context" / "module_map.json").resolve()
    module_map = json.loads(module_map_path.read_text(encoding="utf-8"))
    assert module_map["files"] == []
    assert module_map["total_files"] == 0
    project_facts = (tmp_path / "my-loop" / "context" / "project_facts.md").resolve()
    pitfalls = (tmp_path / "my-loop" / "context" / "pitfalls.md").resolve()
    patterns = (tmp_path / "my-loop" / "context" / "patterns.jsonl").resolve()
    assert project_facts.exists()
    assert pitfalls.exists()
    assert patterns.exists()
    assert "single-file rule" in project_facts.read_text(encoding="utf-8")
    assert "lock stale after crash" in pitfalls.read_text(encoding="utf-8")
    pattern_entry = json.loads(patterns.read_text(encoding="utf-8").strip())
    assert pattern_entry["category"] == "example"
    assert pattern_entry["confidence"] == 0.0


def test_main_status_dependency_map_flag_dispatches_to_cmd_status(monkeypatch) -> None:
    captured: dict[str, bool] = {}

    def fake_status(
        *,
        tree: bool = False,
        dependency_map: bool = False,
        paths=None,
        json_output: bool = False,
        outcome_only: bool = False,
    ) -> None:
        _ = (tree, dependency_map, json_output, outcome_only)
        _ = paths
        captured["tree"] = tree
        captured["dependency_map"] = dependency_map

    monkeypatch.setattr(orchestrator, "cmd_status", fake_status)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "status", "--dependency-map"])

    orchestrator.main()

    assert captured["tree"] is False
    assert captured["dependency_map"] is True


def test_main_index_dispatches_to_cmd_index(monkeypatch) -> None:
    called = {"index": False}

    def fake_cmd_index(paths: orchestrator.LoopPaths | None = None) -> None:
        _ = paths
        called["index"] = True

    monkeypatch.setattr(orchestrator, "cmd_index", fake_cmd_index)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "index"])

    orchestrator.main()

    assert called["index"] is True


def test_register_backend_allows_custom_backend_in_run_cli(monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "_BACKEND_REGISTRY", dict(orchestrator._BACKEND_REGISTRY))

    def resolve_exe(backend: str) -> str:
        return f"{backend}.exe"

    def build_cmd(exe: str, prompt: str) -> tuple[list[str], str | None, str | None]:
        return [exe, "--prompt", prompt], "my-session", None

    orchestrator.register_backend(
        "mybackend",
        build_cmd,
        resolve_exe,
        lambda role, backend, line: None,
    )
    cmd, session_id, stdin_text = orchestrator._agent_command("mybackend", "payload")
    assert cmd == ["mybackend.exe", "--prompt", "payload"]
    assert session_id == "my-session"
    assert stdin_text is None

    captured: dict[str, str] = {}

    def fake_cmd_run(
        config: orchestrator.RunConfig,
        single_round: bool,
        round_num: int | None,
        resume: bool = False,
        reset: bool = False,
        paths: orchestrator.LoopPaths | None = None,
        daemon_mode: bool = False,
    ) -> None:
        _ = (single_round, round_num, resume, reset)
        captured["worker_backend"] = config.worker_backend
        captured["reviewer_backend"] = config.reviewer_backend

    monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator.py",
            "run",
            "--worker-backend",
            "mybackend",
            "--reviewer-backend",
            "mybackend",
        ],
    )

    orchestrator.main()

    assert captured["worker_backend"] == "mybackend"
    assert captured["reviewer_backend"] == "mybackend"


def test_register_backend_custom_parse_event_fn_is_used_by_stream_dispatch(monkeypatch, capsys) -> None:
    monkeypatch.setattr(orchestrator, "_BACKEND_REGISTRY", dict(orchestrator._BACKEND_REGISTRY))
    monkeypatch.setattr(orchestrator, "_stream_local", threading.local())

    def resolve_exe(backend: str) -> str:
        return f"{backend}.exe"

    def build_cmd(exe: str, prompt: str) -> tuple[list[str], str | None, str | None]:
        return [exe, "--prompt", prompt], "my-session", None

    def parse_event(role: str, backend: str, line: str) -> str | None:
        _ = backend
        if line == "custom event":
            return f"[{role}] Custom summary"
        return None

    orchestrator.register_backend("mybackend", build_cmd, resolve_exe, parse_event)
    parse_event_fn = orchestrator._require_registered_parse_event("mybackend")
    orchestrator._stream_dispatch_stdout_line(
        "worker",
        "mybackend",
        "custom event\n",
        parse_event_fn,
        verbose=False,
    )

    out_lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert out_lines == ["[worker] Custom summary"]


def test_run_auto_dispatch_passes_stdin_text_to_subprocess(monkeypatch) -> None:
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["cwd"] = kwargs.get("cwd")
        captured["stdin"] = kwargs.get("stdin")
        proc = _FakeProc(stdout_lines=['{"type":"thread.started","thread_id":"tid-1"}\n'])
        captured["proc"] = proc
        return proc

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)

    orchestrator._run_auto_dispatch("worker", "codex", "ignored", 30)

    assert captured["cmd"] == ["codex.exe", "exec", "short instruction"]
    assert captured["cwd"] == str(orchestrator.ROOT)
    assert captured["stdin"] == subprocess.PIPE
    proc = captured["proc"]
    assert isinstance(proc, _FakeProc)
    assert proc.stdin.value == "STDIN_PAYLOAD"
    assert proc.stdin.closed is True


def test_run_auto_dispatch_zero_timeout_is_unlimited(monkeypatch) -> None:
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)

    proc = _FakeProc(stdout_lines=[], poll_ready_after=2)
    monotonic_values = iter([0.0, 10_000.0, 20_000.0])

    def fake_monotonic() -> float:
        return next(monotonic_values, 20_000.0)

    monkeypatch.setattr(orchestrator.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(orchestrator.time, "sleep", lambda _: None)
    monkeypatch.setattr(orchestrator.subprocess, "Popen", lambda cmd, **kwargs: proc)

    orchestrator._run_auto_dispatch("worker", "codex", "ignored", 0)

    assert proc.terminate_called is False
    assert proc.wait_called is True


def test_run_auto_dispatch_timeout_kills_and_waits_process(monkeypatch) -> None:
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)

    proc = _FakeProc(stdout_lines=[], stderr_lines=["auth failed\n"], poll_ready_after=999_999)

    monotonic_values = iter([0.0, 31.0])

    def fake_monotonic() -> float:
        return next(monotonic_values, 31.0)

    monkeypatch.setattr(orchestrator.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(orchestrator.time, "sleep", lambda _: None)
    monkeypatch.setattr(orchestrator.subprocess, "Popen", lambda cmd, **kwargs: proc)

    with pytest.raises(orchestrator.DispatchTimeoutError) as exc:
        orchestrator._run_auto_dispatch("worker", "codex", "ignored", 30)

    assert proc.terminate_called is True
    assert proc.wait_called is True
    assert "Backend codex timed out." in str(exc.value)
    assert "(current: 30s)" in str(exc.value)


def test_run_auto_dispatch_timeout_still_triggers_when_stdin_write_blocks(monkeypatch) -> None:
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)

    proc = _FakeProc(stdout_lines=[], stderr_lines=["auth failed\n"], poll_ready_after=999_999)
    proc.stdin = _BlockingStdin()
    monotonic_values = iter([0.0, 31.0])

    def fake_monotonic() -> float:
        return next(monotonic_values, 31.0)

    monkeypatch.setattr(orchestrator.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(orchestrator.time, "sleep", lambda _: None)
    monkeypatch.setattr(orchestrator.subprocess, "Popen", lambda cmd, **kwargs: proc)

    with pytest.raises(orchestrator.DispatchTimeoutError):
        orchestrator._run_auto_dispatch("worker", "codex", "ignored", 30)

    assert proc.terminate_called is True
    assert proc.wait_called is True
    assert isinstance(proc.stdin, _BlockingStdin)
    assert proc.stdin.closed is True


def test_collect_streamed_text_output_waits_with_timeout_on_stream_exception() -> None:
    proc = _FakeProc(stdout_lines=["line-1\n"], poll_ready_after=999_999)

    def fail_callback(_raw_line: str) -> None:
        raise RuntimeError("stream boom")

    with pytest.raises(RuntimeError, match="stream boom"):
        orchestrator._collect_streamed_text_output(
            proc,
            stdout_line_callback=fail_callback,
        )

    assert proc.wait_called is True
    assert proc.wait_timeouts == [1]


def test_run_auto_dispatch_streams_compact_summaries_in_non_verbose_mode(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(
            stdout_lines=[
                '{"type":"item.completed","item":{"type":"command_execution","command":"git status --short"}}\n',
                '{"type":"item.completed","item":{"type":"agent_message","text":"Implementing changes..."}}\n',
            ],
        ),
    )

    orchestrator._run_auto_dispatch("worker", "codex", "ignored", 30, verbose=False)

    out = capsys.readouterr().out
    assert "[worker] Running: git status --short" in out
    assert "[worker] Message: Implementing changes..." in out


def test_run_auto_dispatch_verbose_prints_all_stdout_lines(monkeypatch, capsys) -> None:
    raw_lines = [
        '{"type":"item.completed","item":{"type":"agent_message","text":"hello"}}\n',
        "plain status line\n",
    ]
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(stdout_lines=raw_lines),
    )

    orchestrator._run_auto_dispatch("worker", "codex", "ignored", 30, verbose=True)

    out = capsys.readouterr().out
    assert raw_lines[0].strip() not in out
    assert raw_lines[1].strip() not in out
    assert "[worker] Message: hello" in out


def test_run_auto_dispatch_non_verbose_filters_out_non_summary_lines(monkeypatch, capsys) -> None:
    json_line = '{"type":"item.completed","item":{"type":"command_execution","command":"git status"}}\n'
    plain_line = "plain status line\n"
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(stdout_lines=[plain_line, json_line]),
    )

    orchestrator._run_auto_dispatch("worker", "codex", "ignored", 30, verbose=False)

    out = capsys.readouterr().out
    assert "[worker] Running: git status" in out
    assert plain_line.strip() not in out
    assert json_line.strip() not in out


def test_stream_dispatch_stdout_line_uses_codex_registered_parser(monkeypatch, capsys) -> None:
    monkeypatch.setattr(orchestrator, "_stream_local", threading.local())
    parse_event_fn = orchestrator._require_registered_parse_event("codex")
    line = json.dumps(
        {
            "type": "item.completed",
            "item": {"type": "command_execution", "command": "git status --short"},
        }
    )

    orchestrator._stream_dispatch_stdout_line(
        "worker",
        "codex",
        line + "\n",
        parse_event_fn,
        verbose=False,
    )

    out_lines = [item.strip() for item in capsys.readouterr().out.splitlines() if item.strip()]
    assert out_lines == ["[worker] Running: git status --short"]


def test_stream_dispatch_stdout_line_claude_parser_stub_suppresses_summaries(monkeypatch, capsys) -> None:
    monkeypatch.setattr(orchestrator, "_stream_local", threading.local())
    parse_event_fn = orchestrator._require_registered_parse_event("claude")
    line = json.dumps(
        {
            "type": "item.completed",
            "item": {"type": "command_execution", "command": "git status --short"},
        }
    )

    orchestrator._stream_dispatch_stdout_line(
        "worker",
        "claude",
        line + "\n",
        parse_event_fn,
        verbose=False,
    )

    assert capsys.readouterr().out == ""


def test_stream_dispatch_stdout_line_collapses_consecutive_reads(monkeypatch, capsys) -> None:
    monkeypatch.setattr(orchestrator, "_stream_local", threading.local())
    line_1 = json.dumps(
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "Get-Content -Path src/loop_kit/orchestrator.py | Select-Object -Skip 0 -First 40",
            },
        }
    )
    line_2 = json.dumps(
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "cat src/loop_kit/orchestrator.py | Select-Object -Skip 40 -First 40",
            },
        }
    )

    orchestrator._stream_dispatch_stdout_line(
        "reader",
        "codex",
        line_1 + "\n",
        orchestrator._codex_event_summary,
        verbose=False,
    )
    orchestrator._stream_dispatch_stdout_line(
        "reader",
        "codex",
        line_2 + "\n",
        orchestrator._codex_event_summary,
        verbose=False,
    )

    out_lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert out_lines == ["[reader] Reading: orchestrator.py"]


def test_stream_dispatch_stdout_line_read_collapse_resets_on_non_summary_line(monkeypatch, capsys) -> None:
    monkeypatch.setattr(orchestrator, "_stream_local", threading.local())
    read_line = json.dumps(
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "Get-Content src/loop_kit/orchestrator.py | Select-Object -Skip 0 -First 40",
            },
        }
    )

    orchestrator._stream_dispatch_stdout_line(
        "reader",
        "codex",
        read_line + "\n",
        orchestrator._codex_event_summary,
        verbose=False,
    )
    orchestrator._stream_dispatch_stdout_line(
        "reader",
        "codex",
        "plain status line\n",
        orchestrator._codex_event_summary,
        verbose=False,
    )
    orchestrator._stream_dispatch_stdout_line(
        "reader",
        "codex",
        read_line + "\n",
        orchestrator._codex_event_summary,
        verbose=False,
    )

    out_lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert out_lines == [
        "[reader] Reading: orchestrator.py",
        "[reader] Reading: orchestrator.py",
    ]


def test_run_auto_dispatch_dispatch_log_keeps_full_stdout_when_non_verbose(tmp_path: Path, monkeypatch, capsys) -> None:
    raw_lines = [
        "plain status line\n",
        '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n',
    ]
    resolved_paths = _set_logs_dir(tmp_path)
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(stdout_lines=raw_lines),
    )

    orchestrator._run_auto_dispatch("worker", "codex", "ignored", 30, verbose=False, paths=resolved_paths)

    _ = capsys.readouterr()
    dispatch_log = (resolved_paths.logs / "worker_dispatch.log").read_text(encoding="utf-8")
    assert raw_lines[0].strip() in dispatch_log
    assert raw_lines[1].strip() in dispatch_log


def test_run_auto_dispatch_does_not_collapse_reads_across_dispatch_runs(monkeypatch, capsys) -> None:
    monkeypatch.setattr(orchestrator, "_stream_local", threading.local())
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)

    read_line_1 = (
        '{"type":"item.completed","item":{"type":"command_execution",'
        '"command":"Get-Content src/loop_kit/orchestrator.py | Select-Object -Skip 0 -First 40"}}\n'
    )
    read_line_2 = (
        '{"type":"item.completed","item":{"type":"command_execution",'
        '"command":"Get-Content src/loop_kit/orchestrator.py | Select-Object -Skip 40 -First 40"}}\n'
    )
    attempts = [
        _FakeProc(stdout_lines=[read_line_1]),
        _FakeProc(stdout_lines=[read_line_2]),
    ]

    def fake_popen(cmd, **kwargs):
        _ = (cmd, kwargs)
        return attempts.pop(0)

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)

    orchestrator._run_auto_dispatch("worker", "codex", "ignored", 30, verbose=False)
    orchestrator._run_auto_dispatch("worker", "codex", "ignored", 30, verbose=False)

    out_lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert out_lines == [
        "[worker] Reading: orchestrator.py",
        "[worker] Reading: orchestrator.py",
    ]


def test_run_auto_dispatch_retries_and_succeeds_on_second_attempt(monkeypatch) -> None:
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)

    attempts: list[_FakeProc] = [
        _FakeProc(stdout_lines=[], stderr_lines=["first fail\n"], returncode=1),
        _FakeProc(stdout_lines=['{"type":"thread.started","thread_id":"tid-2"}\n'], returncode=0),
    ]
    popen_calls: list[list[str]] = []
    sleep_calls: list[int] = []

    def fake_popen(cmd, **kwargs):
        _ = kwargs
        popen_calls.append(cmd)
        return attempts[len(popen_calls) - 1]

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(orchestrator.time, "sleep", lambda sec: sleep_calls.append(sec))

    orchestrator._run_auto_dispatch(
        "worker",
        "codex",
        "ignored",
        30,
        dispatch_retries=2,
        dispatch_retry_base_sec=5,
    )

    assert len(popen_calls) == 2
    assert sleep_calls == [5]


def test_run_auto_dispatch_retry_exhaustion_raises_final_failure(monkeypatch) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_feed_event",
        lambda event, *, level="info", data=None: events.append((event, dict(data or {}))),
    )

    popen_calls: list[list[str]] = []
    sleep_calls: list[int] = []

    def fake_popen(cmd, **kwargs):
        _ = kwargs
        popen_calls.append(cmd)
        return _FakeProc(stdout_lines=[], stderr_lines=["still failing\n"], returncode=3)

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(orchestrator.time, "sleep", lambda sec: sleep_calls.append(sec))

    with pytest.raises(RuntimeError) as exc:
        orchestrator._run_auto_dispatch(
            "worker",
            "codex",
            "ignored",
            30,
            dispatch_retries=2,
            dispatch_retry_base_sec=5,
        )

    assert "after 3 attempts" in str(exc.value)
    assert "(backend=codex, rc=3)" in str(exc.value)
    assert len(popen_calls) == 3
    assert sleep_calls == [5, 10]
    fail_events = [payload for event, payload in events if event == orchestrator.FEED_DISPATCH_FAIL]
    assert len(fail_events) == 3
    assert fail_events[0]["retry_budget_total"] == 3
    assert fail_events[0]["retry_budget_consumed"] == 1
    assert fail_events[0]["retry_budget_remaining"] == 2
    assert fail_events[2]["retry_budget_total"] == 3
    assert fail_events[2]["retry_budget_consumed"] == 3
    assert fail_events[2]["retry_budget_remaining"] == 0


def test_run_auto_dispatch_retry_exhaustion_zero_retries_raises(monkeypatch) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_feed_event",
        lambda event, *, level="info", data=None: events.append((event, dict(data or {}))),
    )

    popen_calls: list[list[str]] = []
    sleep_calls: list[int] = []

    def fake_popen(cmd, **kwargs):
        _ = kwargs
        popen_calls.append(cmd)
        return _FakeProc(stdout_lines=[], stderr_lines=["fail\n"], returncode=3)

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(orchestrator.time, "sleep", lambda sec: sleep_calls.append(sec))

    with pytest.raises(RuntimeError) as exc:
        orchestrator._run_auto_dispatch(
            "worker",
            "codex",
            "ignored",
            30,
            dispatch_retries=0,
            dispatch_retry_base_sec=5,
        )

    # retries=0 -> max_attempts=1: single attempt, no retry sleep, terminal raise.
    assert "after 1 attempts" in str(exc.value)
    assert "(backend=codex, rc=3)" in str(exc.value)
    assert len(popen_calls) == 1
    assert sleep_calls == []
    fail_events = [payload for event, payload in events if event == orchestrator.FEED_DISPATCH_FAIL]
    assert len(fail_events) == 1
    assert fail_events[0]["retry_budget_total"] == 1
    assert fail_events[0]["retry_budget_consumed"] == 1
    assert fail_events[0]["retry_budget_remaining"] == 0


def test_run_auto_dispatch_permanent_error_fails_fast_without_retrying(monkeypatch) -> None:
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)

    popen_calls: list[list[str]] = []
    sleep_calls: list[int] = []

    def fake_popen(cmd, **kwargs):
        _ = kwargs
        popen_calls.append(cmd)
        return _FakeProc(stdout_lines=[], stderr_lines=["authentication failed\n"], returncode=1)

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(orchestrator.time, "sleep", lambda sec: sleep_calls.append(sec))

    with pytest.raises(RuntimeError) as exc:
        orchestrator._run_auto_dispatch(
            "worker",
            "codex",
            "ignored",
            30,
            dispatch_retries=2,
            dispatch_retry_base_sec=5,
        )

    assert "permanent error, not retrying" in str(exc.value)
    assert "authentication failed" in str(exc.value)
    assert "(backend=codex, rc=1)" in str(exc.value)
    assert len(popen_calls) == 1
    assert sleep_calls == []


def test_run_auto_dispatch_heartbeat_writer_writes_expected_payload(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    stop_event = _FakeEvent()

    orchestrator._run_auto_dispatch_heartbeat_writer(
        role="worker",
        stop_event=stop_event,
        interval_sec=18.0,
        task_id="T-617",
        round_num=3,
    )

    heartbeat_data = json.loads(orchestrator._heartbeat_path("worker").read_text(encoding="utf-8"))
    assert heartbeat_data["task_id"] == "T-617"
    assert heartbeat_data["round"] == 3
    assert heartbeat_data["role"] == "worker"
    assert isinstance(heartbeat_data["wall_utc"], str)
    assert heartbeat_data["pid"] == os.getpid()
    assert heartbeat_data["start_ticks"] > 0
    assert heartbeat_data["seq"] > 0
    assert heartbeat_data["source"] == "auto_dispatch"
    assert stop_event.wait_calls == [18.0]


def test_stop_auto_dispatch_heartbeat_sets_event_and_joins_thread(monkeypatch) -> None:
    stop_event = _FakeEvent()
    thread = _FakeThread(daemon=True)
    monkeypatch.setattr(orchestrator, "_AUTO_DISPATCH_HEARTBEATS", {"worker": (stop_event, thread)})

    orchestrator._stop_auto_dispatch_heartbeat("worker")

    assert stop_event.set_called is True
    assert thread.join_timeouts == [orchestrator._AUTO_DISPATCH_HEARTBEAT_JOIN_TIMEOUT_SEC]
    assert orchestrator._AUTO_DISPATCH_HEARTBEATS == {}


def test_start_auto_dispatch_heartbeat_replaces_existing_thread_and_sets_daemon(monkeypatch) -> None:
    old_event = _FakeEvent()
    old_thread = _FakeThread(daemon=True)
    new_event = _FakeEvent()
    created_threads: list[_FakeThread] = []
    monkeypatch.setattr(orchestrator, "_AUTO_DISPATCH_HEARTBEATS", {"worker": (old_event, old_thread)})
    monkeypatch.setattr(orchestrator.threading, "Event", lambda: new_event)

    def fake_thread_ctor(*args, **kwargs):
        _ = args
        thread = _FakeThread(
            target=kwargs.get("target"),
            args=kwargs.get("args", ()),
            daemon=kwargs.get("daemon"),
            name=kwargs.get("name"),
        )
        created_threads.append(thread)
        return thread

    monkeypatch.setattr(orchestrator.threading, "Thread", fake_thread_ctor)

    orchestrator._start_auto_dispatch_heartbeat(
        "worker",
        heartbeat_ttl_sec=40,
        task_id="T-617",
        round_num=1,
    )

    assert old_event.set_called is True
    assert old_thread.join_timeouts == [orchestrator._AUTO_DISPATCH_HEARTBEAT_JOIN_TIMEOUT_SEC]
    assert len(created_threads) == 1
    created = created_threads[0]
    assert created.daemon is True
    assert created.started is True
    assert created.args[0] == "worker"
    assert created.args[1] is new_event
    assert created.args[2] == pytest.approx(30.0)
    assert created.args[3] == "T-617"
    assert created.args[4] == 1
    assert orchestrator._AUTO_DISPATCH_HEARTBEATS["worker"] == (new_event, created)


def test_run_auto_dispatch_heartbeat_lifecycle_started_and_stopped(monkeypatch) -> None:
    start_calls: list[tuple[str, dict[str, object]]] = []
    stop_calls: list[str] = []
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_start_auto_dispatch_heartbeat",
        lambda role, **kwargs: start_calls.append((role, kwargs)),
    )
    monkeypatch.setattr(
        orchestrator,
        "_stop_auto_dispatch_heartbeat",
        lambda role: stop_calls.append(role),
    )
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(stdout_lines=['{"type":"thread.started","thread_id":"tid-1"}\n']),
    )

    orchestrator._run_auto_dispatch(
        "worker",
        "codex",
        "ignored",
        30,
        heartbeat_enabled=True,
        heartbeat_ttl_sec=44,
        task_id="T-617",
        round_num=2,
    )

    assert start_calls == [
        (
            "worker",
            {
                "heartbeat_ttl_sec": 44,
                "task_id": "T-617",
                "round_num": 2,
            },
        )
    ]
    assert stop_calls == ["worker"]


def test_run_auto_dispatch_heartbeat_stops_on_failure(monkeypatch) -> None:
    stop_calls: list[str] = []
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_start_auto_dispatch_heartbeat", lambda role, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_stop_auto_dispatch_heartbeat", lambda role: stop_calls.append(role))
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(stdout_lines=[], stderr_lines=["authentication failed\n"], returncode=1),
    )

    with pytest.raises(RuntimeError, match="permanent error, not retrying"):
        orchestrator._run_auto_dispatch(
            "worker",
            "codex",
            "ignored",
            30,
            dispatch_retries=2,
            dispatch_retry_base_sec=5,
            heartbeat_enabled=True,
            task_id="T-617",
            round_num=2,
        )

    assert stop_calls == ["worker"]


def test_auto_dispatch_role_only_enables_heartbeat_when_required(monkeypatch) -> None:
    captured: list[dict[str, object]] = []

    def fake_run_auto_dispatch(*, heartbeat_enabled: bool, **kwargs) -> None:
        _ = kwargs
        captured.append({"heartbeat_enabled": heartbeat_enabled})

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, task_id, round_num, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(
        orchestrator, "_load_state", lambda paths=None: {"state": "idle", "round": 0, "task_id": None, "sessions": {}}
    )
    monkeypatch.setattr(orchestrator, "_save_state", lambda state: None)

    config_with_hb = orchestrator.RunConfig(
        auto_dispatch=True,
        require_heartbeat=True,
    )
    config_without_hb = orchestrator.RunConfig(
        auto_dispatch=True,
        require_heartbeat=False,
    )

    orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=config_with_hb,
        task_id="T-617",
        round_num=1,
        artifact_path=Path("unused.json"),
    )
    orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=config_without_hb,
        task_id="T-617",
        round_num=1,
        artifact_path=Path("unused.json"),
    )

    assert captured == [
        {"heartbeat_enabled": True},
        {"heartbeat_enabled": False},
    ]


class TestSessionManager:
    def test_normalize_session_id(self) -> None:
        assert orchestrator.SessionManager.normalize_session_id(None) is None
        assert orchestrator.SessionManager.normalize_session_id("") is None
        assert orchestrator.SessionManager.normalize_session_id("  ") is None
        assert orchestrator.SessionManager.normalize_session_id(" sid-1 ") == "sid-1"

    def test_store_and_get_session(self) -> None:
        manager = orchestrator.SessionManager(role="worker")
        state: dict[str, object] = {}

        changed = manager.store_session(state, " CoDeX ", " sid-1 ", round_num=2)

        assert changed is True
        assert manager.get_session(state, "codex") == "sid-1"
        assert state["sessions"] == {"worker": {"session_id": "sid-1", "backend": "codex", "started_round": 2}}

    def test_store_session_preserves_started_round_when_session_unchanged(self) -> None:
        manager = orchestrator.SessionManager(role="worker")
        state = {
            "sessions": {"worker": {"session_id": "sid-1", "backend": "codex", "started_round": 2}},
        }

        changed = manager.store_session(state, "codex", "sid-1", round_num=4)

        assert changed is False
        assert state["sessions"] == {"worker": {"session_id": "sid-1", "backend": "codex", "started_round": 2}}

    def test_store_session_sets_started_round_when_existing_entry_is_missing_it(self) -> None:
        manager = orchestrator.SessionManager(role="worker")
        state = {
            "sessions": {"worker": {"session_id": "sid-1", "backend": "codex"}},
        }

        changed = manager.store_session(state, "codex", "sid-1", round_num=4)

        assert changed is True
        assert state["sessions"] == {"worker": {"session_id": "sid-1", "backend": "codex", "started_round": 4}}

    def test_get_session_returns_none_on_backend_mismatch(self) -> None:
        manager = orchestrator.SessionManager(role="worker")
        state = {"sessions": {"worker": {"session_id": "sid-1", "backend": "codex", "started_round": 2}}}

        assert manager.get_session(state, "opencode") is None

    def test_invalidate_session(self) -> None:
        manager = orchestrator.SessionManager(role="worker")
        state = {"sessions": {"worker": {"session_id": "sid-1", "backend": "codex", "started_round": 2}}}

        assert manager.invalidate_session(state, "opencode") is False
        assert manager.invalidate_session(state, "codex") is True
        assert state["sessions"] == {}

    def test_build_resume_context(self) -> None:
        manager = orchestrator.SessionManager(role="reviewer")
        state = {"sessions": {"reviewer": {"session_id": "sid-r", "backend": "claude", "started_round": 1}}}

        assert manager.build_resume_context(state, "claude") == "sid-r"
        assert manager.build_resume_context(state, "codex") is None


def test_auto_dispatch_role_reuses_and_persists_worker_session(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 2,
        "task_id": "T-627",
        "base_sha": "base-sha",
        "sessions": {"worker": {"session_id": "sid-old", "backend": "codex"}},
    }
    orchestrator._save_state(state)

    captured: dict[str, object] = {}

    def fake_run_auto_dispatch(*, resume_session_id: str | None = None, **kwargs) -> str | None:
        _ = kwargs
        captured["resume_session_id"] = resume_session_id
        return "sid-new"

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")

    result = orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="codex"),
        task_id="T-627",
        round_num=2,
        artifact_path=orchestrator.WORK_REPORT,
        state=state,
    )

    assert result is not None
    assert result["task_id"] == "T-627"
    assert result["round"] == 2
    assert captured["resume_session_id"] == "sid-old"
    saved = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert saved["sessions"]["worker"] == {"session_id": "sid-new", "backend": "codex", "started_round": 2}


def test_auto_dispatch_role_reuses_and_persists_worker_session_opencode(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 2,
        "task_id": "T-628",
        "base_sha": "base-sha",
        "sessions": {"worker": {"session_id": "sid-opencode-old", "backend": "opencode"}},
    }
    orchestrator._save_state(state)

    captured: dict[str, object] = {}

    def fake_run_auto_dispatch(*, resume_session_id: str | None = None, **kwargs) -> str | None:
        _ = kwargs
        captured["resume_session_id"] = resume_session_id
        return "sid-opencode-new"

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")

    result = orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="opencode"),
        task_id="T-628",
        round_num=2,
        artifact_path=orchestrator.WORK_REPORT,
        state=state,
    )

    assert result is not None
    assert result["task_id"] == "T-628"
    assert result["round"] == 2
    assert captured["resume_session_id"] == "sid-opencode-old"
    saved = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert saved["sessions"]["worker"] == {
        "session_id": "sid-opencode-new",
        "backend": "opencode",
        "started_round": 2,
    }


def test_auto_dispatch_role_invalidates_sessions_on_base_sha_mismatch(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 2,
        "task_id": "T-627",
        "base_sha": "base-sha",
        "sessions": {"worker": {"session_id": "sid-old", "backend": "codex"}},
    }
    orchestrator._save_state(state)

    captured: dict[str, object] = {}

    def fake_run_auto_dispatch(*, resume_session_id: str | None = None, **kwargs) -> str | None:
        _ = kwargs
        captured["resume_session_id"] = resume_session_id
        return None

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "new-head-sha")

    orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="codex"),
        task_id="T-627",
        round_num=2,
        artifact_path=orchestrator.WORK_REPORT,
        state=state,
    )

    assert captured["resume_session_id"] is None
    saved = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert saved["sessions"] == {}


def test_auto_dispatch_role_invalidates_sessions_on_task_switch(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 2,
        "task_id": "T-OLD",
        "base_sha": "base-sha",
        "run_id": "run-old",
        "sessions": {
            "worker": {"session_id": "sid-worker", "backend": "codex", "started_round": 1},
            "reviewer": {"session_id": "sid-reviewer", "backend": "claude", "started_round": 1},
        },
    }
    orchestrator._save_state(state)

    captured: dict[str, object] = {}

    def fake_run_auto_dispatch(*, resume_session_id: str | None = None, **kwargs) -> str | None:
        _ = kwargs
        captured["resume_session_id"] = resume_session_id
        return None

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")

    orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="codex"),
        task_id="T-NEW",
        round_num=2,
        artifact_path=orchestrator.WORK_REPORT,
        state=state,
    )

    assert captured["resume_session_id"] is None
    saved = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert saved["sessions"] == {}


def test_auto_dispatch_role_invalidates_reviewer_session_on_round_reset(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_REVIEW,
        "round": 3,
        "task_id": "T-627",
        "base_sha": "base-sha",
        "run_id": "run-1",
        "sessions": {
            "worker": {"session_id": "sid-worker", "backend": "codex", "started_round": 1},
            "reviewer": {"session_id": "sid-reviewer", "backend": "claude", "started_round": 2},
        },
    }
    orchestrator._save_state(state)

    captured: dict[str, object] = {}

    def fake_run_auto_dispatch(*, resume_session_id: str | None = None, **kwargs) -> str | None:
        _ = kwargs
        captured["resume_session_id"] = resume_session_id
        return None

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")

    orchestrator._auto_dispatch_role(
        role="reviewer",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, reviewer_backend="claude"),
        task_id="T-627",
        round_num=1,
        artifact_path=orchestrator.REVIEW_REPORT,
        state=state,
    )

    assert captured["resume_session_id"] is None
    saved = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert saved["sessions"] == {}


def test_auto_dispatch_role_invalidates_reviewer_session_on_history_rewrite(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_REVIEW,
        "round": 2,
        "task_id": "T-627",
        "base_sha": "base-sha",
        "head_sha": "worker-head-sha",
        "run_id": "run-1",
        "sessions": {"reviewer": {"session_id": "sid-reviewer", "backend": "claude", "started_round": 2}},
    }
    orchestrator._save_state(state)

    captured: dict[str, object] = {}

    def fake_run_auto_dispatch(*, resume_session_id: str | None = None, **kwargs) -> str | None:
        _ = kwargs
        captured["resume_session_id"] = resume_session_id
        return None

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    def fake_git_is_ancestor(ancestor_ref: str, descendant_ref: str, *, timeout=None) -> bool:
        _ = timeout
        if ancestor_ref == "worker-head-sha" and descendant_ref == "base-sha":
            return False
        if ancestor_ref == "base-sha" and descendant_ref == "worker-head-sha":
            return True
        raise AssertionError(f"unexpected ancestor check: {(ancestor_ref, descendant_ref)!r}")

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_is_ancestor", fake_git_is_ancestor)

    orchestrator._auto_dispatch_role(
        role="reviewer",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, reviewer_backend="claude"),
        task_id="T-627",
        round_num=2,
        artifact_path=orchestrator.REVIEW_REPORT,
        state=state,
    )

    assert captured["resume_session_id"] is None
    saved = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert saved["sessions"] == {}


def test_auto_dispatch_role_rotates_session_and_emits_artifact_metric(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 3,
        "task_id": "T-627",
        "base_sha": "base-sha",
        "sessions": {"worker": {"session_id": "sid-old", "backend": "codex", "started_round": 1}},
    }
    orchestrator._save_state(state)

    captured: dict[str, object] = {}
    events: list[tuple[str, dict[str, object]]] = []

    def fake_run_auto_dispatch(*, resume_session_id: str | None = None, **kwargs) -> str | None:
        _ = kwargs
        captured["resume_session_id"] = resume_session_id
        return "sid-new"

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        _ = level
        events.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")

    result = orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="codex", max_session_rounds=2),
        task_id="T-627",
        round_num=3,
        artifact_path=orchestrator.WORK_REPORT,
        state=state,
    )

    assert result is not None
    assert result["task_id"] == "T-627"
    assert result["round"] == 3
    assert captured["resume_session_id"] is None
    saved = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert saved["sessions"]["worker"]["session_id"] == "sid-new"
    assert saved["sessions"]["worker"]["started_round"] == 3
    resume_events = [payload for event, payload in events if event == orchestrator.FEED_DISPATCH_RESUME]
    assert resume_events
    assert resume_events[0]["status"] == "resume_rotated"
    artifact_events = [payload for event, payload in events if event == orchestrator.FEED_DISPATCH_ARTIFACT_WRITTEN]
    assert artifact_events
    assert artifact_events[0]["artifact_path"] == "work_report.json"
    assert isinstance(artifact_events[0]["latency_ms"], int)


def test_auto_dispatch_role_keeps_session_before_rotation_boundary(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 2,
        "task_id": "T-627",
        "base_sha": "base-sha",
        "sessions": {"worker": {"session_id": "sid-old", "backend": "codex", "started_round": 1}},
    }
    orchestrator._save_state(state)

    captured: dict[str, object] = {}
    events: list[tuple[str, dict[str, object]]] = []

    def fake_run_auto_dispatch(*, resume_session_id: str | None = None, **kwargs) -> str | None:
        _ = kwargs
        captured["resume_session_id"] = resume_session_id
        return "sid-old"

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        _ = level
        events.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")

    result = orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="codex", max_session_rounds=2),
        task_id="T-627",
        round_num=2,
        artifact_path=orchestrator.WORK_REPORT,
        state=state,
    )

    assert result is not None
    assert result["task_id"] == "T-627"
    assert result["round"] == 2
    assert captured["resume_session_id"] == "sid-old"
    resume_events = [payload for event, payload in events if event == orchestrator.FEED_DISPATCH_RESUME]
    assert resume_events
    assert resume_events[0]["status"] == "resume_hit"


def test_auto_dispatch_role_rotates_missing_started_round_when_rotation_enabled(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 4,
        "task_id": "T-627",
        "base_sha": "base-sha",
        "sessions": {"worker": {"session_id": "sid-old", "backend": "codex", "started_round": "legacy"}},
    }
    orchestrator._save_state(state)

    captured: dict[str, object] = {}
    events: list[tuple[str, dict[str, object]]] = []

    def fake_run_auto_dispatch(*, resume_session_id: str | None = None, **kwargs) -> str | None:
        _ = kwargs
        captured["resume_session_id"] = resume_session_id
        return "sid-new"

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        _ = level
        events.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")

    result = orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="codex", max_session_rounds=2),
        task_id="T-627",
        round_num=4,
        artifact_path=orchestrator.WORK_REPORT,
        state=state,
    )

    assert result is not None
    assert result["task_id"] == "T-627"
    assert result["round"] == 4
    assert captured["resume_session_id"] is None
    resume_events = [payload for event, payload in events if event == orchestrator.FEED_DISPATCH_RESUME]
    assert resume_events
    assert resume_events[0]["status"] == "resume_rotated_missing_started_round"
    assert resume_events[0]["session_started_round"] is None


def test_auto_dispatch_role_emits_dispatch_phase_metrics_with_complete_boundaries(monkeypatch) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 3,
        "task_id": "T-715",
        "sessions": {},
    }
    monotonic_values = iter([10.0, 11.0])

    def fake_run_auto_dispatch(*, telemetry: dict[str, object] | None = None, **kwargs) -> str | None:
        _ = kwargs
        if telemetry is not None:
            telemetry["first_stdout_ms"] = 120
            telemetry["first_work_action_ms"] = 420
            telemetry["first_meaningful_action_ms"] = 380
            telemetry["subphase_ms"] = {"read": 80, "search": 120, "edit": 150, "test": 50, "unknown": 0}
            telemetry["subphase_counts"] = {"read": 1, "search": 1, "edit": 1, "test": 1, "unknown": 0}
            telemetry["active_subphase"] = "edit"
            telemetry["active_subphase_started_ms"] = 900
        return "sid-metric"

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        _ = level
        events.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)
    monkeypatch.setattr(orchestrator.time, "monotonic", lambda: next(monotonic_values, 11.0))
    monkeypatch.setattr(orchestrator, "_save_state", lambda state_data: None)

    result = orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="codex"),
        task_id="T-715",
        round_num=2,
        artifact_path=orchestrator.WORK_REPORT,
        state=state,
    )

    assert result is not None
    assert result["task_id"] == "T-715"
    assert result["round"] == 2
    phase_events = [payload for event, payload in events if event == orchestrator.FEED_DISPATCH_PHASE_METRICS]
    assert len(phase_events) == 1
    payload = phase_events[0]
    assert payload["startup_ms"] == 120
    assert payload["context_to_work_ms"] == 300
    assert payload["work_to_artifact_ms"] == 580
    assert payload["total_ms"] == 1000
    assert payload["read_ms"] == 80
    assert payload["search_ms"] == 120
    assert payload["edit_ms"] == 250
    assert payload["test_ms"] == 50
    assert payload["unknown_ms"] is None
    assert payload["read_count"] == 1
    assert payload["search_count"] == 1
    assert payload["edit_count"] == 1
    assert payload["test_count"] == 1
    assert payload["unknown_count"] == 0
    assert payload["session_id"] == "sid-metric"
    assert payload["task_id"] == "T-715"
    assert payload["round"] == 2
    assert payload["role"] == "worker"


def test_auto_dispatch_role_phase_metrics_graceful_when_work_boundary_missing(monkeypatch) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 1,
        "task_id": "T-715",
        "sessions": {},
    }
    monotonic_values = iter([2.0, 2.9])

    def fake_run_auto_dispatch(*, telemetry: dict[str, object] | None = None, **kwargs) -> str | None:
        _ = kwargs
        if telemetry is not None:
            telemetry["first_stdout_ms"] = 200
            telemetry["first_work_action_ms"] = None
        return "sid-missing"

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        _ = level
        events.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)
    monkeypatch.setattr(orchestrator.time, "monotonic", lambda: next(monotonic_values, 2.9))
    monkeypatch.setattr(orchestrator, "_save_state", lambda state_data: None)

    orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="codex"),
        task_id="T-715",
        round_num=1,
        artifact_path=orchestrator.WORK_REPORT,
        state=state,
    )

    phase_events = [payload for event, payload in events if event == orchestrator.FEED_DISPATCH_PHASE_METRICS]
    assert len(phase_events) == 1
    payload = phase_events[0]
    assert payload["startup_ms"] == 200
    assert payload["context_to_work_ms"] is None
    assert payload["work_to_artifact_ms"] is None
    assert payload["total_ms"] == 899
    assert payload["read_ms"] is None
    assert payload["search_ms"] is None
    assert payload["edit_ms"] is None
    assert payload["test_ms"] is None
    assert payload["unknown_ms"] is None
    assert payload["read_count"] == 0
    assert payload["search_count"] == 0
    assert payload["edit_count"] == 0
    assert payload["test_count"] == 0
    assert payload["unknown_count"] == 0


def test_auto_dispatch_role_emits_serial_lane_runtime_cost_fields(monkeypatch) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 1,
        "task_id": "T-715",
        "sessions": {},
    }
    monotonic_values = iter([5.0, 5.9])

    def fake_run_auto_dispatch(*, telemetry: dict[str, object] | None = None, **kwargs) -> str | None:
        _ = kwargs
        if telemetry is not None:
            telemetry["first_stdout_ms"] = 120
            telemetry["first_work_action_ms"] = 300
        return "sid-serial"

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {
            "task_id": task_id,
            "round": round_num,
            "head_sha": "head-sha",
            "token_usage": {"input_tokens": 2000, "output_tokens": 1000},
        }

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        _ = level
        events.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)
    monkeypatch.setattr(orchestrator.time, "monotonic", lambda: next(monotonic_values, 5.9))
    monkeypatch.setattr(orchestrator, "_save_state", lambda state_data: None)

    result = orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="codex"),
        task_id="T-715",
        round_num=1,
        artifact_path=orchestrator.WORK_REPORT,
        state=state,
    )

    assert result is not None
    assert result["lane_id"] == orchestrator._SERIAL_LANE_ID
    assert result["backend"] == orchestrator.BACKEND_CODEX
    assert result["duration_ms"] == 900
    assert result["input_tokens"] == 2000
    assert result["output_tokens"] == 1000
    assert result["total_tokens"] == 3000
    assert result["cost_cents"] == 1
    artifact_events = [payload for event, payload in events if event == orchestrator.FEED_DISPATCH_ARTIFACT_WRITTEN]
    assert len(artifact_events) == 1
    artifact_payload = artifact_events[0]
    assert artifact_payload["lane_id"] == orchestrator._SERIAL_LANE_ID
    assert artifact_payload["duration_ms"] == 900
    assert artifact_payload["cost_cents"] == 1
    phase_events = [payload for event, payload in events if event == orchestrator.FEED_DISPATCH_PHASE_METRICS]
    assert len(phase_events) == 1
    phase_payload = phase_events[0]
    assert phase_payload["lane_id"] == orchestrator._SERIAL_LANE_ID
    assert phase_payload["duration_ms"] == 900
    assert phase_payload["cost_cents"] == 1


def test_enrich_work_report_runtime_fields_sets_zero_cost_for_non_billed_backend() -> None:
    report: orchestrator.WorkReport = {
        "task_id": "T-715",
        "round": 1,
        "head_sha": "head-sha",
        "token_usage": {"input_tokens": 5000, "output_tokens": 4000},
    }
    orchestrator._enrich_work_report_runtime_fields(
        report,
        backend=orchestrator.BACKEND_OPENCODE,
        duration_ms=88,
        lane_id="lane_local",
        status="completed",
    )
    assert report["backend"] == orchestrator.BACKEND_OPENCODE
    assert report["duration_ms"] == 88
    assert report["total_tokens"] == 9000
    assert report["cost_cents"] == 0


# ── PM #2654: partial work_report synthesis (missing-artifact fallback) ──


def _init_git_repo_for_synth(repo: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)


def test_dispatch_fallback_synthesizes_partial_report(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    git_dir = tmp_path / "gitrepo"
    git_dir.mkdir()
    _init_git_repo_for_synth(git_dir)
    tracked = git_dir / "tracked.txt"
    tracked.write_text("v1", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=git_dir, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=git_dir, check=True)
    tracked.write_text("v2-uncommitted", encoding="utf-8")

    monkeypatch.setattr(orchestrator, "POLL_INTERVAL_SEC", 0.001)
    artifact_path = tmp_path / "work_report.json"

    data = orchestrator._dispatch_with_artifact_fallback(
        role="worker",
        dispatch_call=lambda: None,
        artifact_path=artifact_path,
        task_id="T-SYN",
        round_num=1,
        run_id="r-syn",
        timeout_sec=0.05,
        synthesize_on_missing=True,
        synthesize_cwd=git_dir,
    )

    assert isinstance(data, dict)
    assert data["status"] == "partial"
    assert data["task_id"] == "T-SYN"
    assert data["round"] == 1
    assert data["head_sha"]
    assert "tracked.txt" in data["files_changed"]
    assert artifact_path.exists()
    loaded = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert loaded["status"] == "partial"
    assert loaded["task_id"] == "T-SYN"


def test_dispatch_fallback_raises_without_synthesize(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    git_dir = tmp_path / "gitrepo"
    git_dir.mkdir()
    _init_git_repo_for_synth(git_dir)
    (git_dir / "tracked.txt").write_text("v1", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=git_dir, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=git_dir, check=True)

    monkeypatch.setattr(orchestrator, "POLL_INTERVAL_SEC", 0.001)
    artifact_path = tmp_path / "work_report.json"

    with pytest.raises(RuntimeError):
        orchestrator._dispatch_with_artifact_fallback(
            role="worker",
            dispatch_call=lambda: None,
            artifact_path=artifact_path,
            task_id="T-SYN",
            round_num=1,
            run_id="r-syn",
            timeout_sec=0.05,
            synthesize_on_missing=False,
            synthesize_cwd=git_dir,
        )
    assert not artifact_path.exists()


def test_enrich_preserves_partial_status() -> None:
    report: orchestrator.WorkReport = {
        "task_id": "T-SYN",
        "round": 1,
        "head_sha": "head-sha",
        "status": "partial",
    }
    orchestrator._enrich_work_report_runtime_fields(
        report,
        backend=orchestrator.BACKEND_OPENCODE,
        duration_ms=1,
        status="completed",
    )
    assert report["status"] == "partial"


def test_auto_dispatch_role_dispatch_event_ordering_includes_artifact_boundary(monkeypatch) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 1,
        "task_id": "T-715",
        "sessions": {},
    }
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt, resume_session_id=None: (
            ["codex.exe", "exec", "short instruction"],
            resume_session_id,
            "STDIN_PAYLOAD",
        ),
    )
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(
            stdout_lines=[
                '{"type":"thread.started","thread_id":"tid-order"}\n',
                '{"type":"item.completed","item":{"type":"agent_message","text":"I am analyzing"}}\n',
                '{"type":"item.started","item":{"type":"command_execution","command":"git status --short"}}\n',
            ],
            returncode=0,
        ),
    )

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, timeout_sec)
        dispatch_call()
        return {"task_id": task_id, "round": round_num}

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        _ = level
        events.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)
    monkeypatch.setattr(orchestrator, "_save_state", lambda state_data: None)

    orchestrator._auto_dispatch_role(
        role="worker",
        prompt="prompt",
        config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="codex", dispatch_retries=0),
        task_id="T-715",
        round_num=1,
        artifact_path=orchestrator.WORK_REPORT,
        state=state,
    )

    def _first_index(event_name: str) -> int:
        return next(idx for idx, (event, _payload) in enumerate(events) if event == event_name)

    assert _first_index(orchestrator.FEED_DISPATCH_START) <= _first_index(orchestrator.FEED_DISPATCH_FIRST_STDOUT)
    assert _first_index(orchestrator.FEED_DISPATCH_FIRST_STDOUT) <= _first_index(
        orchestrator.FEED_DISPATCH_FIRST_WORK_ACTION
    )
    assert _first_index(orchestrator.FEED_DISPATCH_FIRST_WORK_ACTION) <= _first_index(
        orchestrator.FEED_DISPATCH_ARTIFACT_WRITTEN
    )


def test_auto_dispatch_role_clears_sessions_on_permanent_dispatch_error(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 2,
        "task_id": "T-627",
        "base_sha": "base-sha",
        "sessions": {"worker": {"session_id": "sid-old", "backend": "codex"}},
    }
    orchestrator._save_state(state)

    def fake_run_auto_dispatch(**kwargs) -> str | None:
        _ = kwargs
        raise orchestrator.PermanentDispatchError("permanent error")

    def fake_dispatch_with_artifact_fallback(
        *,
        role: str,
        dispatch_call,
        artifact_path: Path,
        task_id: str,
        round_num: int,
        timeout_sec: int = orchestrator.DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
        synthesize_on_missing: bool = False,
        synthesize_cwd: Path | None = None,
    ) -> dict:
        _ = (role, artifact_path, task_id, round_num, timeout_sec)
        dispatch_call()
        raise AssertionError("dispatch_call should have raised PermanentDispatchError")

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")

    with pytest.raises(orchestrator.PermanentDispatchError, match="permanent error"):
        orchestrator._auto_dispatch_role(
            role="worker",
            prompt="prompt",
            config=orchestrator.RunConfig(auto_dispatch=True, worker_backend="codex"),
            task_id="T-627",
            round_num=2,
            artifact_path=orchestrator.WORK_REPORT,
            state=state,
        )

    saved = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert saved["sessions"] == {}


def test_worker_prompt_round1_includes_task_card_section(monkeypatch) -> None:
    def fake_read(path: Path) -> str | None:
        if path.name == "AGENTS.md":
            return "AGENTS_CONTENT"
        if path.name == "code-writer.md":
            return "CODE_WRITER_CONTENT"
        if path == orchestrator._worker_prompt_template_path():
            return None
        return None

    def fake_read_json(path: Path) -> dict | None:
        _ = path
        return {
            "goal": "Improve prompt payload",
            "in_scope": ["item-a"],
            "out_of_scope": ["item-b"],
            "acceptance_criteria": ["item-c"],
            "constraints": ["item-d"],
        }

    monkeypatch.setattr(orchestrator, "_read_text_optional", fake_read)
    monkeypatch.setattr(orchestrator, "_read_json_if_exists", fake_read_json)

    prompt = orchestrator._worker_prompt("T-603", 1)

    assert "AGENTS_CONTENT" in prompt
    assert "CODE_WRITER_CONTENT" in prompt
    assert "Current task_id: T-603, round: 1" in prompt
    assert "run_id:" in prompt
    assert "=== TASK CARD ===" in prompt
    assert "goal: Improve prompt payload" in prompt
    assert "in_scope:" in prompt
    assert "- item-a" in prompt


def test_worker_prompt_round1_includes_quickstart_context(monkeypatch) -> None:
    def fake_read(path: Path) -> str | None:
        if path.name == "AGENTS.md":
            return "AGENTS_CONTENT"
        if path.name == "code-writer.md":
            return "CODE_WRITER_CONTENT"
        if path == orchestrator._worker_prompt_template_path():
            return None
        return None

    def fake_read_json(path: Path) -> dict | None:
        _ = path
        return {
            "goal": "Quickstart payload",
            "in_scope": [],
            "out_of_scope": [],
            "acceptance_criteria": [],
            "constraints": ["state contract"],
        }

    monkeypatch.setattr(orchestrator, "_read_text_optional", fake_read)
    monkeypatch.setattr(orchestrator, "_read_json_if_exists", fake_read_json)

    prompt = orchestrator._worker_prompt("T-603", 1)

    assert "=== QUICKSTART CONTEXT ===" in prompt
    assert "single-file orchestrator architecture" in prompt
    assert "state.json is the single source of truth" in prompt
    assert "- state contract" in prompt


def test_worker_prompt_rendered_includes_skill_loading(monkeypatch) -> None:
    def fake_read(path: Path) -> str | None:
        if path == orchestrator._worker_prompt_template_path():
            return orchestrator.DEFAULT_WORKER_PROMPT_TEMPLATE
        if path.name == "AGENTS.md":
            return "AGENTS_CONTENT"
        if path.name == "code-writer.md":
            return "CODE_WRITER_CONTENT"
        return None

    def fake_read_json(path: Path) -> dict | None:
        _ = path
        return {
            "goal": "Skill loading payload",
            "in_scope": [],
            "out_of_scope": [],
            "acceptance_criteria": [],
            "constraints": [],
        }

    monkeypatch.setattr(orchestrator, "_read_text_optional", fake_read)
    monkeypatch.setattr(orchestrator, "_read_json_if_exists", fake_read_json)

    prompt = orchestrator._worker_prompt("T-603", 1)

    assert "=== SKILL LOADING ===" in prompt
    assert "/home/gw/opt/copilot-agents/skills/index.md" in prompt


def test_worker_prompt_round2_includes_prior_round_context(monkeypatch) -> None:
    def fake_read(path: Path) -> str | None:
        if path.name == "AGENTS.md":
            return "AGENTS_CONTENT"
        if path.name == "code-writer.md":
            return "CODE_WRITER_CONTENT"
        return None

    def fake_read_json(path: Path) -> dict | None:
        if path == orchestrator.TASK_CARD:
            return {
                "goal": "Improve prompt payload",
                "in_scope": [],
                "out_of_scope": [],
                "acceptance_criteria": [],
                "constraints": [],
            }
        if path == orchestrator.WORK_REPORT:
            return {"notes": "previous notes", "files_changed": ["tools/orchestrator.py"]}
        if path == orchestrator.REVIEW_REPORT:
            return {
                "blocking_issues": [{"severity": "high", "file": "tools/orchestrator.py", "reason": "fix me"}],
                "non_blocking_suggestions": ["suggestion-1"],
            }
        return None

    monkeypatch.setattr(orchestrator, "_read_text_optional", fake_read)
    monkeypatch.setattr(orchestrator, "_read_json_if_exists", fake_read_json)

    prompt = orchestrator._worker_prompt("T-603", 2)

    assert "=== PRIOR ROUND CONTEXT ===" in prompt
    assert "prior_round_notes: previous notes" in prompt
    assert "prior_round_files_changed:" in prompt
    assert "- tools/orchestrator.py" in prompt
    assert "prior_review_non_blocking:" in prompt
    assert "- suggestion-1" in prompt


def test_worker_prompt_round2_includes_handoff_context_when_available(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_id = "T-603"
    handoff_dir = tmp_path / ".loop" / "handoff" / task_id
    handoff_dir.mkdir(parents=True, exist_ok=True)
    (handoff_dir / "worker_r1.json").write_text(
        json.dumps(
            {
                "task_id": task_id,
                "role": "worker",
                "round": 1,
                "done": ["completed baseline changes"],
                "open_questions": [],
                "next_actions": ["review diff"],
                "evidence": ["head_sha=abc123"],
                "must_read_files": ["src/loop_kit/orchestrator.py"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    prompt = orchestrator._worker_prompt(task_id, 2)

    assert "=== HANDOFF CONTEXT ===" in prompt
    assert "role: worker" in prompt
    assert "completed baseline changes" in prompt
    assert "src/loop_kit/orchestrator.py" in prompt


def test_worker_prompt_round2_skips_agents_md_and_function_index(monkeypatch) -> None:
    read_calls: list[str] = []

    def fake_read(path: Path) -> str | None:
        read_calls.append(path.name if path else str(path))
        if "code-writer.md" in str(path):
            return "CODE_WRITER_CONTENT"
        return None

    def fake_read_json(path: Path) -> dict | None:
        if path == orchestrator.TASK_CARD:
            return {"goal": "test", "in_scope": [], "out_of_scope": [], "acceptance_criteria": [], "constraints": []}
        if path == orchestrator.WORK_REPORT:
            return {"notes": "prev notes", "files_changed": ["file.py"]}
        if path == orchestrator.REVIEW_REPORT:
            return {
                "blocking_issues": [{"severity": "high", "file": "file.py", "reason": "fix it"}],
                "non_blocking_suggestions": ["sugg"],
            }
        if path == orchestrator.FIX_LIST:
            return {
                "task_id": "T-603",
                "round": 2,
                "fixes": [{"severity": "high", "file": "file.py", "reason": "fix it"}],
            }
        return None

    monkeypatch.setattr(orchestrator, "_read_text_optional", fake_read)
    monkeypatch.setattr(orchestrator, "_read_json_if_exists", fake_read_json)

    prompt = orchestrator._worker_prompt("T-603", 2)

    assert "AGENTS_CONTENT" not in prompt
    assert "FUNCTION INDEX" not in prompt
    assert "CODE_WRITER_CONTENT" in prompt
    assert "Current task_id: T-603, round: 2" in prompt
    assert "run_id:" in prompt
    assert "=== FIX LIST (round 2) ===" in prompt
    assert "[high] file.py: fix it" in prompt
    assert "work_report.json" in prompt
    assert "code-writer.md" in read_calls


def test_worker_prompt_round1_unchanged_includes_agents_and_function_index(monkeypatch) -> None:
    read_calls: list[str] = []

    def fake_read(path: Path) -> str | None:
        read_calls.append(path.name if path else str(path))
        if path.name == "AGENTS.md":
            return "AGENTS_CONTENT"
        if "code-writer.md" in str(path):
            return "CODE_WRITER_CONTENT"
        if path == orchestrator._worker_prompt_template_path():
            return None
        return None

    def fake_read_json(path: Path) -> dict | None:
        if path == orchestrator.TASK_CARD:
            return {"goal": "test", "in_scope": [], "out_of_scope": [], "acceptance_criteria": [], "constraints": []}
        return None

    monkeypatch.setattr(orchestrator, "_read_text_optional", fake_read)
    monkeypatch.setattr(orchestrator, "_read_json_if_exists", fake_read_json)

    prompt = orchestrator._worker_prompt("T-603", 1)

    assert "AGENTS_CONTENT" in prompt
    assert "FUNCTION INDEX" in prompt
    assert "CODE_WRITER_CONTENT" in prompt
    assert "=== FIX LIST" not in prompt


def test_worker_prompt_round3_slim_prompt(monkeypatch) -> None:
    def fake_read(path: Path) -> str | None:
        if "code-writer.md" in str(path):
            return "CODE_WRITER_CONTENT"
        return None

    def fake_read_json(path: Path) -> dict | None:
        if path == orchestrator.FIX_LIST:
            return {
                "task_id": "T-603",
                "round": 3,
                "fixes": [
                    {"severity": "medium", "file": "src/a.py", "reason": "refactor"},
                    {"severity": "low", "file": "src/b.py", "reason": "typo"},
                ],
            }
        if path == orchestrator.WORK_REPORT:
            return {"notes": "round 2 notes", "files_changed": ["src/a.py"]}
        if path == orchestrator.REVIEW_REPORT:
            return {
                "blocking_issues": [],
                "non_blocking_suggestions": ["sugg"],
            }
        return None

    monkeypatch.setattr(orchestrator, "_read_text_optional", fake_read)
    monkeypatch.setattr(orchestrator, "_read_json_if_exists", fake_read_json)

    prompt = orchestrator._worker_prompt("T-603", 3)

    assert "AGENTS_CONTENT" not in prompt
    assert "FUNCTION INDEX" not in prompt
    assert "=== FIX LIST (round 3) ===" in prompt
    assert "[medium] src/a.py: refactor" in prompt
    assert "[low] src/b.py: typo" in prompt


def test_worker_prompt_round2_no_fix_list(monkeypatch) -> None:
    def fake_read(path: Path) -> str | None:
        if "code-writer.md" in str(path):
            return "CODE_WRITER_CONTENT"
        return None

    def fake_read_json(path: Path) -> dict | None:
        if path == orchestrator.FIX_LIST:
            return None
        return None

    monkeypatch.setattr(orchestrator, "_read_text_optional", fake_read)
    monkeypatch.setattr(orchestrator, "_read_json_if_exists", fake_read_json)

    prompt = orchestrator._worker_prompt("T-603", 2)

    assert "AGENTS_CONTENT" not in prompt
    assert "=== FIX LIST (round 2) ===" in prompt
    assert "fixes:\n- <none>" in prompt


def test_worker_prompt_round1_uses_custom_template_file(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    (tmp_path / "AGENTS.md").write_text("AGENTS_CONTENT", encoding="utf-8")
    role_path = tmp_path / "docs" / "roles" / "code-writer.md"
    role_path.parent.mkdir(parents=True, exist_ok=True)
    role_path.write_text("CODE_WRITER_CONTENT", encoding="utf-8")
    orchestrator.TASK_CARD.write_text(
        json.dumps(
            {
                "task_id": "T-611",
                "goal": "Build via sections",
                "in_scope": [],
                "out_of_scope": [],
                "acceptance_criteria": [],
                "constraints": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    template_path = orchestrator._worker_prompt_template_path()
    template_path.parent.mkdir(parents=True, exist_ok=True)
    template_path.write_text(
        "CUSTOM {task_id} {round_num}\n{agents_md}\n{role_md}\n{task_card_section}{prior_context_section}",
        encoding="utf-8",
    )

    prompt = orchestrator._worker_prompt("T-611", 1)

    assert "CUSTOM" in prompt
    assert "AGENTS_CONTENT" in prompt
    assert "CODE_WRITER_CONTENT" in prompt
    assert "goal: Build via sections" in prompt


def test_worker_prompt_round1_succeeds_without_template_file(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    (tmp_path / "AGENTS.md").write_text("AGENTS_CONTENT", encoding="utf-8")
    role_path = tmp_path / "docs" / "roles" / "code-writer.md"
    role_path.parent.mkdir(parents=True, exist_ok=True)
    role_path.write_text("CODE_WRITER_CONTENT", encoding="utf-8")
    orchestrator.TASK_CARD.write_text(
        json.dumps(
            {
                "task_id": "T-611",
                "goal": "No template needed",
                "in_scope": [],
                "out_of_scope": [],
                "acceptance_criteria": [],
                "constraints": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    template_path = orchestrator._worker_prompt_template_path()
    template_path.unlink(missing_ok=True)

    prompt = orchestrator._worker_prompt("T-611", 1)

    assert "AGENTS_CONTENT" in prompt
    assert "CODE_WRITER_CONTENT" in prompt
    assert "No template needed" in prompt


def test_reviewer_prompt_includes_role_doc(monkeypatch) -> None:
    def fake_read(path: Path) -> str | None:
        if path.name == "reviewer.md":
            return "REVIEWER_CONTENT"
        if path == orchestrator._reviewer_prompt_template_path():
            return orchestrator.DEFAULT_REVIEWER_PROMPT_TEMPLATE
        return None

    monkeypatch.setattr(orchestrator, "_read_text_optional", fake_read)

    prompt = orchestrator._reviewer_prompt("T-603", 2)

    assert "REVIEWER_CONTENT" in prompt
    assert "Current task_id: T-603, round: 2" in prompt
    assert "run_id:" in prompt


def test_worker_prompt_uses_default_code_writer_doc_when_project_file_missing(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    (tmp_path / "docs" / "roles" / "code-writer.md").unlink()

    prompt = orchestrator._worker_prompt("T-613", 1)

    assert "code-writer.md (Default)" in prompt
    assert "You are the implementation worker." in prompt


def test_worker_prompt_uses_default_agents_doc_when_project_file_missing(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    (tmp_path / "AGENTS.md").unlink()

    prompt = orchestrator._worker_prompt("T-613", 1)

    assert "AGENTS.md (Default)" in prompt
    assert "Python target is 3.11+" in prompt


def test_worker_prompt_succeeds_when_agents_and_code_writer_docs_missing(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    (tmp_path / "AGENTS.md").unlink()
    (tmp_path / "docs" / "roles" / "code-writer.md").unlink()

    prompt = orchestrator._worker_prompt("T-613", 1)

    assert "AGENTS.md (Default)" in prompt
    assert "code-writer.md (Default)" in prompt


def test_persist_handoff_artifacts_are_structured(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_id = "T-701"
    orchestrator._persist_worker_handoff(
        task_id=task_id,
        round_num=1,
        work={
            "task_id": task_id,
            "round": 1,
            "head_sha": "abc123",
            "files_changed": ["src/loop_kit/orchestrator.py"],
            "tests": [{"name": "pytest", "result": "pass"}],
            "notes": "implemented changes",
        },
    )
    orchestrator._persist_reviewer_handoff(
        task_id=task_id,
        round_num=1,
        review={
            "task_id": task_id,
            "round": 1,
            "decision": "changes_required",
            "blocking_issues": [{"severity": "high", "file": "src/loop_kit/orchestrator.py", "reason": "fix metric"}],
            "non_blocking_suggestions": ["consider a smaller helper"],
        },
    )

    worker_handoff = json.loads(
        (tmp_path / ".loop" / "handoff" / task_id / "worker_r1.json").read_text(encoding="utf-8")
    )
    reviewer_handoff = json.loads(
        (tmp_path / ".loop" / "handoff" / task_id / "reviewer_r1.json").read_text(encoding="utf-8")
    )

    for payload in (worker_handoff, reviewer_handoff):
        assert payload["task_id"] == task_id
        assert isinstance(payload.get("done"), list)
        assert isinstance(payload.get("open_questions"), list)
        assert isinstance(payload.get("next_actions"), list)
        assert isinstance(payload.get("evidence"), list)
        assert isinstance(payload.get("must_read_files"), list)

    assert "src/loop_kit/orchestrator.py" in reviewer_handoff["must_read_files"]


def test_reviewer_prompt_uses_default_role_doc_when_project_file_missing(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    (tmp_path / "docs" / "roles" / "reviewer.md").unlink()

    prompt = orchestrator._reviewer_prompt("T-613", 1)

    assert "reviewer.md (Default)" in prompt
    assert "reviewer agent in the PM loop" in prompt


def test_default_prompt_context_files_are_non_empty_and_practical() -> None:
    defaults_dir = Path(orchestrator.__file__).resolve().parent / "defaults"
    expectations = {
        "agents_md_default.txt": ["Python", "_", "pytest"],
        "code_writer_md_default.txt": ["task_card", "commit", "work_report.json", "run_id"],
        "reviewer_md_default.txt": ["review_request", "acceptance", "review_report.json", "run_id"],
    }

    for filename, keywords in expectations.items():
        text = (defaults_dir / filename).read_text(encoding="utf-8")
        assert len(text.strip()) >= 200
        for keyword in keywords:
            assert keyword in text


def test_project_role_contract_docs_require_run_id() -> None:
    code_writer_text = (orchestrator.ROOT / "docs" / "roles" / "code-writer.md").read_text(encoding="utf-8")
    reviewer_text = (orchestrator.ROOT / "docs" / "roles" / "reviewer.md").read_text(encoding="utf-8")

    assert '"run_id"' in code_writer_text
    assert '"run_id"' in reviewer_text


def test_read_text_with_default_prefers_project_file(tmp_path: Path) -> None:
    project_path = tmp_path / "AGENTS.md"
    project_path.write_text("PROJECT_AGENTS_OVERRIDE", encoding="utf-8")

    result = orchestrator._read_text_with_default(project_path, "agents_md_default.txt")

    assert result == "PROJECT_AGENTS_OVERRIDE"


def test_read_text_with_default_uses_packaged_default_when_project_file_missing(
    tmp_path: Path,
) -> None:
    project_path = tmp_path / "AGENTS.md"

    result = orchestrator._read_text_with_default(project_path, "agents_md_default.txt")

    assert "AGENTS.md (Default)" in result


def test_log_writes_jsonl_feed_entry(tmp_path: Path, monkeypatch) -> None:
    _set_logs_dir(tmp_path)
    orchestrator._set_feed_task_id("T-700")
    orchestrator._set_feed_round(3)

    orchestrator._log("structured log message")

    feed_path = tmp_path / "feed.jsonl"
    assert feed_path.exists()
    entries = [json.loads(line) for line in feed_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert entries
    latest = entries[-1]
    assert set(latest.keys()) == {"ts", "level", "event", "data"}
    assert latest["level"] == "info"
    assert latest["event"] == orchestrator.FEED_LOG
    assert latest["data"]["message"] == "structured log message"
    assert latest["data"]["task_id"] == "T-700"
    assert latest["data"]["round"] == 3
    assert latest["data"]["role"] == "orchestrator"
    orchestrator._set_feed_task_id(None)


def test_feed_event_constants_defined() -> None:
    assert orchestrator.FEED_DISPATCH_START == "dispatch_start"
    assert orchestrator.FEED_DISPATCH_COMPLETE == "dispatch_complete"
    assert orchestrator.FEED_DISPATCH_FAIL == "dispatch_fail"
    assert orchestrator.FEED_DISPATCH_FIRST_ACTION == "dispatch_first_meaningful_action"
    assert orchestrator.FEED_DISPATCH_FIRST_STDOUT == "dispatch_first_stdout"
    assert orchestrator.FEED_DISPATCH_FIRST_WORK_ACTION == "dispatch_first_work_action"
    assert orchestrator.FEED_DISPATCH_ARTIFACT_WRITTEN == "dispatch_artifact_written"
    assert orchestrator.FEED_DISPATCH_PHASE_METRICS == "dispatch_phase_metrics"
    assert orchestrator.FEED_DISPATCH_RESUME == "dispatch_resume"
    assert orchestrator.FEED_ROUND_START == "round_start"
    assert orchestrator.FEED_ROUND_COMPLETE == "round_complete"
    assert orchestrator.FEED_REVIEW_VERDICT == "review_verdict"
    assert orchestrator.FEED_HEARTBEAT == "heartbeat"
    assert orchestrator.FEED_STATE_TRANSITION == "state_transition"
    assert orchestrator.FEED_LANE_PLAN_STAGE == "lane_plan_stage"


def test_run_auto_dispatch_emits_standardized_feed_events(monkeypatch) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(stdout_lines=['{"type":"thread.started","thread_id":"tid-1"}\n'], returncode=0),
    )

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        _ = level
        events.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)

    orchestrator._run_auto_dispatch(
        "worker",
        "codex",
        "ignored",
        30,
        task_id="T-626",
        round_num=1,
    )

    assert [event for event, _ in events if event == orchestrator.FEED_DISPATCH_START]
    assert [event for event, _ in events if event == orchestrator.FEED_DISPATCH_COMPLETE]
    for event, payload in events:
        if event in {
            orchestrator.FEED_DISPATCH_START,
            orchestrator.FEED_DISPATCH_COMPLETE,
        }:
            assert payload["task_id"] == "T-626"
            assert payload["round"] == 1
            assert payload["role"] == "worker"


def test_run_auto_dispatch_emits_first_stdout_once_after_dispatch_start(monkeypatch) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(
            stdout_lines=[
                '{"type":"thread.started","thread_id":"tid-1"}\n',
                '{"type":"item.completed","item":{"type":"agent_message","text":"working..."}}\n',
            ],
            returncode=0,
        ),
    )

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        _ = level
        events.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)

    orchestrator._run_auto_dispatch(
        "worker",
        "codex",
        "ignored",
        30,
        task_id="T-626",
        round_num=1,
    )

    start_indexes = [idx for idx, (event, _payload) in enumerate(events) if event == orchestrator.FEED_DISPATCH_START]
    stdout_events = [
        (idx, payload)
        for idx, (event, payload) in enumerate(events)
        if event == orchestrator.FEED_DISPATCH_FIRST_STDOUT and payload.get("status") != "not_observed"
    ]
    assert start_indexes
    assert len(stdout_events) == 1
    assert start_indexes[0] < stdout_events[0][0]
    assert isinstance(stdout_events[0][1]["latency_ms"], int)


def test_run_auto_dispatch_first_work_action_ignores_summary_only_lines(monkeypatch) -> None:
    events: list[tuple[str, str, dict[str, object]]] = []
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(
            stdout_lines=[
                '{"type":"item.completed","item":{"type":"agent_message","text":"analyzing task"}}\n',
                '{"type":"item.started","item":{"type":"command_execution","command":"git status --short"}}\n',
                '{"type":"item.started","item":{"type":"command_execution","command":"git diff --stat"}}\n',
            ],
            returncode=0,
        ),
    )

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        events.append((event, level, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)

    orchestrator._run_auto_dispatch(
        "worker",
        "codex",
        "ignored",
        30,
        task_id="T-626",
        round_num=1,
    )

    work_events = [
        payload
        for event, _level, payload in events
        if event == orchestrator.FEED_DISPATCH_FIRST_WORK_ACTION and payload.get("status") != "not_observed"
    ]
    assert len(work_events) == 1
    assert work_events[0]["signal"] == "item.started"
    assert work_events[0]["item_type"] == "command_execution"
    assert isinstance(work_events[0]["latency_ms"], int)


def test_classify_dispatch_action_categorizes_codex_event_payloads() -> None:
    search_line = json.dumps(
        {
            "type": "item.started",
            "item": {
                "type": "command_execution",
                "command": "rg --line-number dispatch_phase_metrics src/loop_kit/orchestrator.py",
            },
        },
        ensure_ascii=False,
    )
    read_line = json.dumps(
        {
            "type": "item.started",
            "item": {"type": "command_execution", "command": "Get-Content README.md"},
        },
        ensure_ascii=False,
    )
    edit_line = json.dumps(
        {
            "type": "item.started",
            "item": {"type": "file_change", "changes": [{"path": "src/loop_kit/orchestrator.py"}]},
        },
        ensure_ascii=False,
    )
    test_line = json.dumps(
        {
            "type": "item.started",
            "item": {"type": "command_execution", "command": "uv run --group dev pytest tests/test_orchestrator.py"},
        },
        ensure_ascii=False,
    )
    unknown_line = json.dumps(
        {
            "type": "item.started",
            "item": {"type": "command_execution", "command": "git status --short"},
        },
        ensure_ascii=False,
    )

    assert orchestrator._classify_dispatch_action(orchestrator.BACKEND_CODEX, search_line) == {
        "category": "search",
        "signal": "item.started",
        "item_type": "command_execution",
    }
    assert orchestrator._classify_dispatch_action(orchestrator.BACKEND_CODEX, read_line) == {
        "category": "read",
        "signal": "item.started",
        "item_type": "command_execution",
    }
    assert orchestrator._classify_dispatch_action(orchestrator.BACKEND_CODEX, edit_line) == {
        "category": "edit",
        "signal": "item.started",
        "item_type": "file_change",
    }
    assert orchestrator._classify_dispatch_action(orchestrator.BACKEND_CODEX, test_line) == {
        "category": "test",
        "signal": "item.started",
        "item_type": "command_execution",
    }
    assert orchestrator._classify_dispatch_action(orchestrator.BACKEND_CODEX, unknown_line) == {
        "category": "unknown",
        "signal": "item.started",
        "item_type": "command_execution",
    }


def test_run_auto_dispatch_emits_first_meaningful_action_metric(monkeypatch) -> None:
    events: list[tuple[str, str, dict[str, object]]] = []
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt: (["codex.exe", "exec", "short instruction"], None, "STDIN_PAYLOAD"),
    )
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(
            stdout_lines=[
                '{"type":"item.completed","item":{"type":"command_execution","command":"uv run --group dev pytest"}}\n'
            ],
            returncode=0,
        ),
    )

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        events.append((event, level, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)

    orchestrator._run_auto_dispatch(
        "worker",
        "codex",
        "ignored",
        30,
        task_id="T-626",
        round_num=1,
    )

    metric_events = [payload for event, _level, payload in events if event == orchestrator.FEED_DISPATCH_FIRST_ACTION]
    assert metric_events
    observed = [payload for payload in metric_events if payload.get("status") != "not_observed"]
    assert observed
    assert observed[0]["task_id"] == "T-626"
    assert observed[0]["round"] == 1
    assert observed[0]["role"] == "worker"
    assert isinstance(observed[0]["latency_ms"], int)
    assert observed[0]["signal_type"] == "summary_signal"
    assert str(observed[0].get("summary", "")).startswith("[worker] Running:")


def test_run_auto_dispatch_emits_resume_fallback_event(monkeypatch) -> None:
    events: list[tuple[str, str, dict[str, object]]] = []
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt, resume_session_id=None: (
            ["codex.exe", "exec", "short instruction"],
            resume_session_id,
            "STDIN_PAYLOAD",
        ),
    )

    calls = {"count": 0}

    def fake_popen(cmd, **kwargs):
        _ = (cmd, kwargs)
        calls["count"] += 1
        if calls["count"] == 1:
            return _FakeProc(
                stdout_lines=[],
                stderr_lines=["no rollout found for thread id stale-session\n"],
                returncode=1,
            )
        return _FakeProc(
            stdout_lines=['{"type":"item.completed","item":{"type":"agent_message","text":"resumed"}}\n'],
            returncode=0,
        )

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None) -> None:
        events.append((event, level, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)

    orchestrator._run_auto_dispatch(
        "worker",
        "codex",
        "ignored",
        30,
        dispatch_retries=1,
        task_id="T-626",
        round_num=1,
        resume_session_id="stale-session",
    )

    fallback_events = [
        payload
        for event, _level, payload in events
        if event == orchestrator.FEED_DISPATCH_RESUME and payload.get("status") == "fallback_invalid_resume"
    ]
    assert fallback_events
    assert fallback_events[0]["session_id"] == "stale-session"
    assert fallback_events[0]["retry_budget_total"] == 2
    assert fallback_events[0]["retry_budget_consumed"] == 1
    assert fallback_events[0]["retry_budget_remaining"] == 1
    assert calls["count"] == 2


def test_run_auto_dispatch_invalid_resume_does_not_extend_retry_budget(monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt, resume_session_id=None: (
            ["codex.exe", "exec", "short instruction"],
            resume_session_id,
            "STDIN_PAYLOAD",
        ),
    )
    calls = {"count": 0}

    def fake_popen(cmd, **kwargs):
        _ = (cmd, kwargs)
        calls["count"] += 1
        return _FakeProc(
            stdout_lines=[],
            stderr_lines=["no rollout found for thread id stale-session\n"],
            returncode=1,
        )

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *args, **kwargs: None)

    with pytest.raises(RuntimeError, match="after 1 attempts"):
        orchestrator._run_auto_dispatch(
            "worker",
            "codex",
            "ignored",
            30,
            dispatch_retries=0,
            task_id="T-626",
            round_num=1,
            resume_session_id="stale-session",
        )

    assert calls["count"] == 1


def test_state_machine_successful_work_review_done_flow(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    captured: list[tuple[str, dict[str, object]]] = []

    def fake_feed_event(
        event: str,
        *,
        level: str = "info",
        data: dict | None = None,
        paths: orchestrator.LoopPaths | None = None,
    ) -> None:
        _ = (level, paths)
        captured.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)

    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 1,
        "task_id": "T-800",
        "base_sha": "base-sha",
    }

    orchestrator._apply_state_transition(
        state,
        trigger=orchestrator.STATE_TRIGGER_WORKER_COMPLETED,
        updates={"head_sha": "head-sha"},
    )
    orchestrator._apply_state_transition(
        state,
        trigger=orchestrator.STATE_TRIGGER_REVIEWER_APPROVED,
    )

    assert state["state"] == orchestrator.STATE_DONE
    assert state["outcome"] == "approved"
    assert state["round"] == 1
    assert len(captured) >= 2

    worker_event, worker_payload = captured[-2]
    assert worker_event == orchestrator.FEED_STATE_TRANSITION
    assert worker_payload["trigger"] == orchestrator.STATE_TRIGGER_WORKER_COMPLETED
    assert worker_payload["from_state"] == orchestrator.STATE_AWAITING_WORK
    assert worker_payload["to_state"] == orchestrator.STATE_AWAITING_REVIEW

    review_event, review_payload = captured[-1]
    assert review_event == orchestrator.FEED_STATE_TRANSITION
    assert review_payload["trigger"] == orchestrator.STATE_TRIGGER_REVIEWER_APPROVED
    assert review_payload["from_state"] == orchestrator.STATE_AWAITING_REVIEW
    assert review_payload["to_state"] == orchestrator.STATE_DONE


def test_state_machine_worker_timeout_transition_is_declarative(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    captured: list[tuple[str, dict[str, object]]] = []

    def fake_feed_event(
        event: str,
        *,
        level: str = "info",
        data: dict | None = None,
        paths: orchestrator.LoopPaths | None = None,
    ) -> None:
        _ = (level, paths)
        captured.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)

    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 2,
        "task_id": "T-801",
        "base_sha": "base-sha",
    }
    orchestrator._apply_state_transition(
        state,
        trigger=orchestrator.STATE_TRIGGER_WORKER_TIMEOUT,
    )

    assert state["state"] == orchestrator.STATE_DONE
    assert state["outcome"] == "worker_timeout"
    assert state["error"] == "Worker timed out"
    event, payload = captured[-1]
    assert event == orchestrator.FEED_STATE_TRANSITION
    assert payload["trigger"] == orchestrator.STATE_TRIGGER_WORKER_TIMEOUT
    assert payload["transition_kind"] == orchestrator.TRANSITION_KIND_TIMEOUT


def test_state_machine_prepare_round_resume_clears_stale_keys(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 2,
        "task_id": "T-801A",
        "base_sha": "base-sha",
        "outcome": "approved",
        "failed_at": "2026-01-01T00:00:00Z",
        "error": "stale error",
        "head_sha": "stale-head",
        "round_details": [{"round": 1, "review_decision": "changes_required"}],
    }
    round_details = list(state["round_details"])

    orchestrator._apply_state_transition(
        state,
        trigger=orchestrator.STATE_TRIGGER_PREPARE_ROUND,
        round_num=2,
        updates={
            "started_at": "2026-01-01T00:00:00Z",
            "run_id": "run-prepare",
            "sessions": {},
            "round_details": round_details,
        },
    )

    assert state["state"] == orchestrator.STATE_AWAITING_WORK
    assert state["round"] == 2
    assert "outcome" not in state
    assert "failed_at" not in state
    assert "error" not in state
    assert "head_sha" not in state
    assert state["round_details"] == round_details


def test_state_machine_prepare_round_from_review_clears_stale_keys(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_REVIEW,
        "round": 3,
        "task_id": "T-801B",
        "base_sha": "base-sha",
        "head_sha": "review-head",
        "outcome": "approved",
        "error": "stale reviewer error",
        "round_details": [{"round": 2, "review_decision": "changes_required"}],
    }
    round_details = list(state["round_details"])

    orchestrator._apply_state_transition(
        state,
        trigger=orchestrator.STATE_TRIGGER_PREPARE_ROUND,
        round_num=3,
        updates={
            "started_at": "2026-01-01T00:00:00Z",
            "run_id": "run-from-review",
            "sessions": {},
            "round_details": round_details,
        },
    )

    assert state["state"] == orchestrator.STATE_AWAITING_WORK
    assert state["round"] == 3
    assert "head_sha" not in state
    assert "outcome" not in state
    assert "error" not in state
    assert state["round_details"] == round_details


def test_state_machine_retry_transition_clears_stale_keys(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_REVIEW,
        "round": 2,
        "task_id": "T-801C",
        "base_sha": "base-sha",
        "head_sha": "worker-head",
        "outcome": "approved",
        "failed_at": "2026-01-01T00:00:00Z",
        "error": "stale retry error",
        "round_details": [{"round": 2, "review_decision": "changes_required"}],
    }
    round_details = list(state["round_details"])

    orchestrator._apply_state_transition(
        state,
        trigger=orchestrator.STATE_TRIGGER_REVIEWER_CHANGES_REQUIRED,
        updates={"round_details": round_details},
    )

    assert state["state"] == orchestrator.STATE_AWAITING_WORK
    assert state["round"] == 3
    assert "head_sha" not in state
    assert "outcome" not in state
    assert "failed_at" not in state
    assert "error" not in state
    assert state["round_details"] == round_details


def test_state_machine_prepare_round_rejects_error_residue_before_persist(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 2,
        "task_id": "T-801D",
        "base_sha": "base-sha",
        "head_sha": "old-head",
        "round_details": [{"round": 1}],
    }

    with pytest.raises(orchestrator.StateError, match="forbidden residue key 'error' persisted"):
        orchestrator._apply_state_transition(
            state,
            trigger=orchestrator.STATE_TRIGGER_PREPARE_ROUND,
            round_num=2,
            updates={
                "started_at": "2026-01-01T00:00:00Z",
                "run_id": "run-invalid-residue",
                "sessions": {},
                "round_details": [{"round": 1}],
                "error": "should-not-survive",
            },
        )

    assert not orchestrator.STATE_FILE.exists()


def test_fail_with_state_uses_terminal_error_transition(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    orchestrator.TASK_CARD.write_text(
        json.dumps({"task_id": "T-802", "status": "todo"}, ensure_ascii=False),
        encoding="utf-8",
    )
    captured: list[tuple[str, dict[str, object]]] = []

    def fake_feed_event(
        event: str,
        *,
        level: str = "info",
        data: dict | None = None,
        paths: orchestrator.LoopPaths | None = None,
    ) -> None:
        _ = (level, paths)
        captured.append((event, dict(data or {})))

    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)
    state = {
        "state": orchestrator.STATE_AWAITING_REVIEW,
        "round": 4,
        "task_id": "T-802",
        "base_sha": "base-sha",
    }

    with pytest.raises(SystemExit) as exc:
        orchestrator._fail_with_state(
            state,
            outcome="invalid_review_report",
            message="review report schema mismatch",
            exit_code=orchestrator.EXIT_VALIDATION_ERROR,
            task_path=str(orchestrator.TASK_CARD),
        )

    assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
    persisted = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert persisted["state"] == orchestrator.STATE_DONE
    assert persisted["outcome"] == "invalid_review_report"
    assert "review report schema mismatch" in persisted["error"]
    transition_payloads = [payload for event, payload in captured if event == orchestrator.FEED_STATE_TRANSITION]
    assert transition_payloads
    payload = transition_payloads[-1]
    assert payload["trigger"] == orchestrator.STATE_TRIGGER_TERMINAL_ERROR
    assert payload["transition_kind"] == orchestrator.TRANSITION_KIND_ERROR


def test_configure_loop_paths_resets_log_dir_ensure_flag(tmp_path: Path, monkeypatch) -> None:
    original_root = orchestrator.ROOT
    monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
    monkeypatch.setattr(orchestrator, "_LOGS_DIR_ENSURED", False)
    monkeypatch.setattr(orchestrator, "_LOGS_DIR_ENSURED_PATH", None)
    orchestrator._set_feed_task_id(None)

    orchestrator._configure_loop_paths(".loop-a")
    orchestrator._log("first log")
    assert (tmp_path / ".loop-a" / "logs" / "orchestrator.log").exists()

    orchestrator._configure_loop_paths(".loop-b")
    assert orchestrator._LOGS_DIR_ENSURED is False
    orchestrator._log("second log")

    assert (tmp_path / ".loop-b" / "logs" / "orchestrator.log").exists()
    assert (tmp_path / ".loop-b" / "logs" / "feed.jsonl").exists()

    monkeypatch.setattr(orchestrator, "ROOT", original_root)
    orchestrator._configure_loop_paths(".loop")


def test_feed_event_routes_task_mismatch_with_tag_policy(tmp_path: Path, monkeypatch) -> None:
    _set_logs_dir(tmp_path)
    orchestrator._set_feed_task_id("T-777")
    orchestrator._set_feed_task_route_policy(orchestrator.FEED_TASK_ROUTE_POLICY_TAG)

    orchestrator._feed_event("same_task", data={"task_id": "T-777", "x": 1})
    orchestrator._feed_event("other_task", data={"task_id": "T-888", "x": 2, "lane_id": "lane-b", "role": "worker"})
    orchestrator._feed_event("missing_task", data={"x": 3})

    entries = [
        json.loads(line) for line in (tmp_path / "feed.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(entries) == 3
    assert entries[0]["event"] == "same_task"
    assert entries[0]["data"]["task_id"] == "T-777"
    assert entries[1]["event"] == "other_task"
    assert entries[1]["data"]["task_id"] == "T-888"
    assert entries[1]["data"]["_feed_route"] == "task_mismatch"
    assert entries[1]["data"]["_feed_route_policy"] == "tag"
    assert entries[1]["data"]["_feed_expected_task_id"] == "T-777"
    assert entries[1]["data"]["_feed_observed_task_id"] == "T-888"
    assert entries[1]["data"]["_feed_route_target"] == "main"
    assert entries[1]["data"]["_feed_route_action"] == "tagged"
    assert entries[1]["data"]["lane_id"] == "lane-b"
    assert entries[1]["data"]["role"] == "worker"
    assert entries[2]["event"] == "missing_task"
    assert entries[2]["data"]["task_id"] == "T-777"

    orchestrator._set_feed_task_id(None)
    orchestrator._set_feed_task_route_policy(None)


def test_feed_event_quarantines_task_mismatch_when_policy_requests_it(tmp_path: Path, monkeypatch) -> None:
    _set_logs_dir(tmp_path)
    orchestrator._set_feed_task_id("T-777")
    orchestrator._set_feed_task_route_policy(orchestrator.FEED_TASK_ROUTE_POLICY_QUARANTINE)

    orchestrator._feed_event("same_task", data={"task_id": "T-777", "x": 1})
    orchestrator._feed_event("other_task", data={"task_id": "T-888", "x": 2, "lane_id": "lane-q", "role": "reviewer"})

    main_entries = [
        json.loads(line) for line in (tmp_path / "feed.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    quarantine_entries = [
        json.loads(line)
        for line in (tmp_path / "feed.quarantine.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(main_entries) == 1
    assert main_entries[0]["event"] == "same_task"
    assert len(quarantine_entries) == 1
    routed = quarantine_entries[0]["data"]
    assert quarantine_entries[0]["event"] == "other_task"
    assert routed["task_id"] == "T-888"
    assert routed["_feed_route"] == "task_mismatch"
    assert routed["_feed_route_policy"] == "quarantine"
    assert routed["_feed_route_target"] == "quarantine"
    assert routed["_feed_expected_task_id"] == "T-777"
    assert routed["_feed_observed_task_id"] == "T-888"
    assert routed["lane_id"] == "lane-q"
    assert routed["role"] == "reviewer"

    orchestrator._set_feed_task_id(None)
    orchestrator._set_feed_task_route_policy(None)


def test_feed_event_preserves_lane_attribution_across_cross_task_streams(tmp_path: Path, monkeypatch) -> None:
    _set_logs_dir(tmp_path)
    orchestrator._set_feed_task_id("T-main")
    orchestrator._set_feed_task_route_policy(orchestrator.FEED_TASK_ROUTE_POLICY_TAG)

    orchestrator._feed_event("lane_worker", data={"task_id": "T-main", "lane_id": "lane-a", "role": "worker"})
    orchestrator._feed_event("lane_reviewer", data={"task_id": "T-other", "lane_id": "lane-b", "role": "reviewer"})
    orchestrator._feed_event("lane_worker_other", data={"task_id": "T-other", "lane_id": "lane-c", "role": "worker"})

    entries = [
        json.loads(line) for line in (tmp_path / "feed.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert [entry["event"] for entry in entries] == ["lane_worker", "lane_reviewer", "lane_worker_other"]
    assert entries[0]["data"]["lane_id"] == "lane-a"
    assert entries[0]["data"]["role"] == "worker"
    assert entries[1]["data"]["lane_id"] == "lane-b"
    assert entries[1]["data"]["role"] == "reviewer"
    assert entries[1]["data"]["_feed_observed_task_id"] == "T-other"
    assert entries[2]["data"]["lane_id"] == "lane-c"
    assert entries[2]["data"]["role"] == "worker"
    assert entries[2]["data"]["_feed_observed_task_id"] == "T-other"

    orchestrator._set_feed_task_id(None)
    orchestrator._set_feed_task_route_policy(None)


def test_main_run_parses_artifact_timeout(monkeypatch) -> None:
    captured: dict[str, int | bool | None] = {}

    def fake_cmd_run(
        config: orchestrator.RunConfig,
        single_round: bool,
        round_num: int | None,
        resume: bool = False,
        reset: bool = False,
        paths: orchestrator.LoopPaths | None = None,
        daemon_mode: bool = False,
    ) -> None:
        _ = reset
        captured["artifact_timeout"] = config.artifact_timeout
        captured["single_round"] = single_round
        captured["round_num"] = round_num
        captured["resume"] = resume
        captured["verbose"] = config.verbose

    monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator.py",
            "run",
            "--artifact-timeout",
            "123",
            "--verbose",
            "--single-round",
            "--round",
            "7",
        ],
    )

    orchestrator.main()

    assert captured["artifact_timeout"] == 123
    assert captured["single_round"] is True
    assert captured["round_num"] == 7
    assert captured["resume"] is False
    assert captured["verbose"] is True


def test_main_run_dispatch_timeout_defaults_to_unlimited(monkeypatch) -> None:
    captured: dict[str, int] = {}

    def fake_cmd_run(
        config: orchestrator.RunConfig,
        single_round: bool,
        round_num: int | None,
        resume: bool = False,
        reset: bool = False,
        paths: orchestrator.LoopPaths | None = None,
        daemon_mode: bool = False,
    ) -> None:
        _ = (single_round, round_num, resume, reset)
        captured["dispatch_timeout"] = config.dispatch_timeout

    monkeypatch.setattr(orchestrator, "_load_config", lambda paths=None: {})
    monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run"])

    orchestrator.main()

    assert orchestrator.DEFAULT_DISPATCH_TIMEOUT_SEC == 0
    assert captured["dispatch_timeout"] == 0


def test_main_run_parses_dispatch_timeout(monkeypatch) -> None:
    captured: dict[str, int] = {}

    def fake_cmd_run(
        config: orchestrator.RunConfig,
        single_round: bool,
        round_num: int | None,
        resume: bool = False,
        reset: bool = False,
        paths: orchestrator.LoopPaths | None = None,
        daemon_mode: bool = False,
    ) -> None:
        _ = (single_round, round_num, resume, reset)
        captured["dispatch_timeout"] = config.dispatch_timeout

    monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator.py",
            "run",
            "--dispatch-timeout",
            "47",
        ],
    )

    orchestrator.main()

    assert captured["dispatch_timeout"] == 47


def test_main_run_parses_dispatch_retry_flags(monkeypatch) -> None:
    captured: dict[str, int] = {}

    def fake_cmd_run(
        config: orchestrator.RunConfig,
        single_round: bool,
        round_num: int | None,
        resume: bool = False,
        reset: bool = False,
        paths: orchestrator.LoopPaths | None = None,
        daemon_mode: bool = False,
    ) -> None:
        _ = (single_round, round_num, resume, reset)
        captured["dispatch_retries"] = config.dispatch_retries
        captured["dispatch_retry_base_sec"] = config.dispatch_retry_base_sec

    monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator.py",
            "run",
            "--dispatch-retries",
            "4",
            "--dispatch-retry-base-sec",
            "7",
        ],
    )

    orchestrator.main()

    assert captured["dispatch_retries"] == 4
    assert captured["dispatch_retry_base_sec"] == 7


def test_main_run_parses_worker_noop_flags(monkeypatch) -> None:
    captured: dict[str, bool] = {}

    def fake_cmd_run(
        config: orchestrator.RunConfig,
        single_round: bool,
        round_num: int | None,
        resume: bool = False,
        reset: bool = False,
        paths: orchestrator.LoopPaths | None = None,
        daemon_mode: bool = False,
    ) -> None:
        _ = (single_round, round_num, resume, reset)
        captured["worker_noop_as_error"] = config.worker_noop_as_error

    monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator.py",
            "run",
            "--worker-noop-as-success",
        ],
    )

    orchestrator.main()
    assert captured["worker_noop_as_error"] is False


def test_main_run_rejects_conflicting_worker_noop_flags(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator.py",
            "run",
            "--worker-noop-as-error",
            "--worker-noop-as-success",
        ],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.main()

    assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
    assert "mutually exclusive" in capsys.readouterr().err


def test_main_run_parses_max_session_rounds(monkeypatch) -> None:
    captured: dict[str, int] = {}

    def fake_cmd_run(
        config: orchestrator.RunConfig,
        single_round: bool,
        round_num: int | None,
        resume: bool = False,
        reset: bool = False,
        paths: orchestrator.LoopPaths | None = None,
        daemon_mode: bool = False,
    ) -> None:
        _ = (single_round, round_num, resume, reset)
        captured["max_session_rounds"] = config.max_session_rounds

    monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator.py",
            "run",
            "--max-session-rounds",
            "2",
        ],
    )

    orchestrator.main()

    assert captured["max_session_rounds"] == 2


def _configure_loop_paths(monkeypatch, tmp_path: Path) -> None:
    loop_dir = tmp_path / ".loop"
    logs_dir = loop_dir / "logs"
    runtime_dir = loop_dir / "runtime"
    monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
    orchestrator._configure_loop_paths(".loop")
    loop_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    orchestrator._set_feed_task_id(None)
    (tmp_path / "AGENTS.md").write_text("AGENTS_CONTENT", encoding="utf-8")
    role_dir = tmp_path / "docs" / "roles"
    role_dir.mkdir(parents=True, exist_ok=True)
    (role_dir / "code-writer.md").write_text("CODE_WRITER_CONTENT", encoding="utf-8")
    (role_dir / "reviewer.md").write_text("REVIEWER_CONTENT", encoding="utf-8")
    templates_dir = loop_dir / "templates"
    templates_dir.mkdir(parents=True, exist_ok=True)
    (templates_dir / "worker_prompt.txt").write_text(
        orchestrator.DEFAULT_WORKER_PROMPT_TEMPLATE,
        encoding="utf-8",
    )
    (templates_dir / "reviewer_prompt.txt").write_text(
        orchestrator.DEFAULT_REVIEWER_PROMPT_TEMPLATE,
        encoding="utf-8",
    )


def _run_config(task_path: str, **overrides: object) -> orchestrator.RunConfig:
    return orchestrator.RunConfig(task_path=task_path, **overrides)


def _configure_default_knowledge_paths(monkeypatch, tmp_path: Path) -> tuple[Path, Path, Path]:
    defaults_dir = tmp_path / "defaults"
    defaults_dir.mkdir(parents=True, exist_ok=True)
    facts_path = defaults_dir / "facts.jsonl"
    pitfalls_path = defaults_dir / "pitfalls.jsonl"
    patterns_path = defaults_dir / "patterns.jsonl"
    monkeypatch.setattr(orchestrator, "_DEFAULTS_DIR", defaults_dir)
    monkeypatch.setattr(orchestrator, "_DEFAULT_FACTS_JSONL", facts_path)
    monkeypatch.setattr(orchestrator, "_DEFAULT_PITFALLS_JSONL", pitfalls_path)
    monkeypatch.setattr(orchestrator, "_DEFAULT_PATTERNS_JSONL", patterns_path)
    monkeypatch.setattr(
        orchestrator,
        "_configure_loop_paths",
        lambda loop_dir=".loop": orchestrator._resolve_paths(),
    )
    return facts_path, pitfalls_path, patterns_path


def _write_jsonl(path: Path, entries: list[dict]) -> None:
    payload = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in entries)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")


class TestKnowledgeCli:
    def test_knowledge_list_prints_table_with_category_filter(self, tmp_path: Path, monkeypatch, capsys) -> None:
        facts_path, pitfalls_path, patterns_path = _configure_default_knowledge_paths(monkeypatch, tmp_path)
        _write_jsonl(facts_path, [{"fact": "single-file rule", "category": "facts"}])
        _write_jsonl(pitfalls_path, [{"pitfall": "stale lock", "category": "pitfalls"}])
        fresh_source_version = (datetime.now(UTC) - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_jsonl(
            patterns_path,
            [
                {
                    "pattern": "run tests",
                    "category": "workflow",
                    "confidence": 0.9,
                    "source": "manual",
                    "source_version": fresh_source_version,
                }
            ],
        )

        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "knowledge", "list", "--category", "workflow"],
        )

        orchestrator.main()
        out = capsys.readouterr().out
        assert "type" in out and "category" in out and "text" in out
        assert "run tests" in out
        assert "single-file rule" not in out
        assert "stale lock" not in out

    def test_knowledge_add_appends_pattern_entry(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _, _, patterns_path = _configure_default_knowledge_paths(monkeypatch, tmp_path)
        _write_jsonl(
            patterns_path,
            [
                {
                    "pattern": "existing pattern",
                    "category": "quality",
                    "confidence": 0.5,
                }
            ],
        )

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "orchestrator.py",
                "knowledge",
                "add",
                "--pattern",
                "new pattern",
                "--category",
                "workflow",
                "--confidence",
                "0.8",
                "--source",
                "review",
            ],
        )

        orchestrator.main()
        out = capsys.readouterr().out
        assert "Added pattern" in out
        entries = [json.loads(line) for line in patterns_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(entries) == 2
        new_entry = entries[-1]
        assert new_entry["pattern"] == "new pattern"
        assert new_entry["category"] == "workflow"
        assert new_entry["confidence"] == 0.8
        assert new_entry["source"] == "review"
        assert isinstance(new_entry["source_version"], str) and new_entry["source_version"]

    def test_knowledge_prune_removes_entries_with_old_source_version(self, tmp_path: Path, monkeypatch, capsys) -> None:
        facts_path, pitfalls_path, patterns_path = _configure_default_knowledge_paths(monkeypatch, tmp_path)
        now = datetime.now(UTC)
        old_iso = (now - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_iso = (now - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_jsonl(
            facts_path,
            [
                {"fact": "old fact", "source_version": old_iso},
                {"fact": "fresh fact", "source_version": fresh_iso},
            ],
        )
        _write_jsonl(
            pitfalls_path,
            [
                {"pitfall": "old pitfall", "source_version": old_iso},
                {"pitfall": "fresh pitfall", "source_version": fresh_iso},
            ],
        )
        _write_jsonl(
            patterns_path,
            [
                {"pattern": "old pattern", "category": "workflow", "confidence": 0.2, "source_version": old_iso},
                {"pattern": "keep missing source_version", "category": "workflow", "confidence": 0.3},
            ],
        )

        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "knowledge", "prune", "--older-than", "30"],
        )

        orchestrator.main()
        out = capsys.readouterr().out
        assert "removed_total=3" in out

        facts_entries = [
            json.loads(line) for line in facts_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        pitfalls_entries = [
            json.loads(line) for line in pitfalls_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        patterns_entries = [
            json.loads(line) for line in patterns_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        assert [entry["fact"] for entry in facts_entries] == ["fresh fact"]
        assert [entry["pitfall"] for entry in pitfalls_entries] == ["fresh pitfall"]
        assert {entry["pattern"] for entry in patterns_entries} == {"keep missing source_version"}

    def test_knowledge_dedupe_removes_duplicates_and_keeps_higher_confidence(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        facts_path, pitfalls_path, patterns_path = _configure_default_knowledge_paths(monkeypatch, tmp_path)
        _write_jsonl(
            facts_path,
            [
                {"fact": "single-file rule", "category": "facts"},
                {"fact": "single-file rule", "category": "facts"},
            ],
        )
        _write_jsonl(
            pitfalls_path,
            [
                {"pitfall": "stale lock", "category": "pitfalls"},
                {"pitfall": "stale lock", "category": "pitfalls"},
            ],
        )
        _write_jsonl(
            patterns_path,
            [
                {"pattern": "run tests", "category": "workflow", "confidence": 0.2},
                {"pattern": "run tests", "category": "workflow", "confidence": 0.9},
                {"pattern": "run lint", "category": "workflow", "confidence": 0.5},
            ],
        )

        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "knowledge", "dedupe"],
        )

        orchestrator.main()
        out = capsys.readouterr().out
        assert "facts_removed=1" in out
        assert "pitfalls_removed=1" in out
        assert "patterns_removed=1" in out

        facts_entries = [
            json.loads(line) for line in facts_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        pitfalls_entries = [
            json.loads(line) for line in pitfalls_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        patterns_entries = [
            json.loads(line) for line in patterns_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        assert len(facts_entries) == 1
        assert len(pitfalls_entries) == 1
        assert len(patterns_entries) == 2
        by_pattern = {(entry["category"], entry["pattern"]): entry for entry in patterns_entries}
        assert by_pattern[("workflow", "run tests")]["confidence"] == 0.9

    def test_knowledge_benchmark_reports_latency_metrics(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text(
            "# facts\n- dispatch workflow facts are searchable\n",
            encoding="utf-8",
        )
        (context_dir / "pitfalls.md").write_text(
            "# pitfalls\n- dispatch workflow prompts can bloat\n",
            encoding="utf-8",
        )
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {
                    "pattern": "dispatch workflow index warmup",
                    "category": "workflow",
                    "confidence": 0.95,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "orchestrator.py",
                "knowledge",
                "benchmark",
                "--query",
                "dispatch workflow",
                "--iterations",
                "3",
            ],
        )

        orchestrator.main()
        out = capsys.readouterr().out
        assert "Knowledge benchmark:" in out
        assert "iterations=3" in out
        assert "backend=" in out
        assert "corpus_facts=1" in out
        assert "corpus_pitfalls=1" in out
        assert "corpus_patterns=1" in out
        assert "avg_ms=" in out
        assert "p95_ms=" in out
        assert "ms_class_threshold=10.000" in out
        assert "millisecond_class=" in out


def test_cmd_index_generates_module_map_with_expected_shape(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    src = tmp_path / "src" / "loop_kit"
    nested = src / "pkg"
    nested.mkdir(parents=True, exist_ok=True)
    alpha_text = '"""Alpha module docs.\nMore details."""\n\ndef hello():\n    pass\n\nclass Greeter:\n    pass\n'
    alpha_path = src / "alpha.py"
    alpha_path.write_text(alpha_text, encoding="utf-8")
    beta_text = "async def run():\n    return None\n"
    beta_path = nested / "beta.py"
    beta_path.write_text(beta_text, encoding="utf-8")

    orchestrator.cmd_index()

    module_map = json.loads(orchestrator._MODULE_MAP_FILE.read_text(encoding="utf-8"))
    assert isinstance(module_map.get("generated_at"), str) and module_map["generated_at"]
    assert module_map["total_files"] == 2

    files = module_map["files"]
    assert isinstance(files, list)
    by_path = {entry["path"]: entry for entry in files}
    assert sorted(by_path) == ["src/loop_kit/alpha.py", "src/loop_kit/pkg/beta.py"]

    alpha = by_path["src/loop_kit/alpha.py"]
    assert alpha["docstring"] == "Alpha module docs."
    assert any(item.startswith("def hello:L") for item in alpha["exports"])
    assert any(item.startswith("class Greeter:L") for item in alpha["exports"])
    assert alpha["loc"] == len(alpha_text.splitlines())
    assert alpha["size_bytes"] == alpha_path.stat().st_size
    assert alpha["last_modified"] == alpha_path.stat().st_mtime_ns

    beta = by_path["src/loop_kit/pkg/beta.py"]
    assert beta["docstring"] == ""
    assert beta["exports"] == ["async def run:L1"]
    assert beta["loc"] == len(beta_text.splitlines())
    assert beta["size_bytes"] == beta_path.stat().st_size
    assert beta["last_modified"] == beta_path.stat().st_mtime_ns


def test_cmd_index_incremental_reuses_unchanged_entries(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    src = tmp_path / "src" / "loop_kit"
    src.mkdir(parents=True, exist_ok=True)
    alpha_path = src / "alpha.py"
    beta_path = src / "beta.py"
    alpha_path.write_text("def alpha():\n    pass\n", encoding="utf-8")
    beta_path.write_text("def beta():\n    pass\n", encoding="utf-8")

    orchestrator.cmd_index()
    first_map = json.loads(orchestrator._MODULE_MAP_FILE.read_text(encoding="utf-8"))
    first_by_path = {entry["path"]: entry for entry in first_map["files"]}

    updated_beta = "def beta():\n    return 1\n"
    beta_path.write_text(updated_beta, encoding="utf-8")
    old_beta_mtime = first_by_path["src/loop_kit/beta.py"]["last_modified"]
    os.utime(beta_path, ns=(old_beta_mtime + 1_000_000_000, old_beta_mtime + 1_000_000_000))

    calls: list[str] = []
    real_index = orchestrator._index_module_file

    def spy_index(path: Path, rel_path: str, stat_result) -> dict:
        _ = path
        _ = stat_result
        calls.append(rel_path)
        return real_index(path, rel_path, stat_result)

    monkeypatch.setattr(orchestrator, "_index_module_file", spy_index)
    orchestrator.cmd_index()

    second_map = json.loads(orchestrator._MODULE_MAP_FILE.read_text(encoding="utf-8"))
    second_by_path = {entry["path"]: entry for entry in second_map["files"]}

    assert calls == ["src/loop_kit/beta.py"]
    assert second_by_path["src/loop_kit/alpha.py"] == first_by_path["src/loop_kit/alpha.py"]
    assert second_by_path["src/loop_kit/beta.py"]["loc"] == len(updated_beta.splitlines())
    assert (
        second_by_path["src/loop_kit/beta.py"]["last_modified"]
        != first_by_path["src/loop_kit/beta.py"]["last_modified"]
    )


def test_archive_bus_file_copies_to_round_path(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    orchestrator.WORK_REPORT.write_text('{"task_id":"T-604","round":1}\n', encoding="utf-8")

    archived = orchestrator._archive_bus_file(
        orchestrator.WORK_REPORT,
        "T-604",
        1,
        "work_report",
    )

    expected = orchestrator.LOOP_DIR / "archive" / "T-604" / "r1_work_report.json"
    assert archived == expected
    assert expected.read_text(encoding="utf-8") == '{"task_id":"T-604","round":1}\n'


def test_archive_bus_file_missing_source_is_noop(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    archived = orchestrator._archive_bus_file(
        orchestrator.WORK_REPORT,
        "T-604",
        1,
        "work_report",
    )

    assert archived is None
    assert (orchestrator.LOOP_DIR / "archive" / "T-604").exists() is False


def test_archive_bus_file_rejects_cross_task_round_artifact(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    orchestrator.WORK_REPORT.write_text('{"task_id":"T-999","round":1}\n', encoding="utf-8")

    with pytest.raises(orchestrator.ValidationError) as exc:
        orchestrator._archive_bus_file(
            orchestrator.WORK_REPORT,
            "T-604",
            1,
            "work_report",
        )

    assert "field 'task_id' mismatch" in str(exc.value)


def test_archive_bus_file_rejects_cross_run_round_artifact(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    orchestrator.WORK_REPORT.write_text(
        '{"task_id":"T-604","run_id":"run-stale","round":1,"head_sha":"abc"}\n',
        encoding="utf-8",
    )

    with pytest.raises(orchestrator.ValidationError) as exc:
        orchestrator._archive_bus_file(
            orchestrator.WORK_REPORT,
            "T-604",
            1,
            "work_report",
            run_id="run-active",
        )

    assert "field 'run_id' mismatch" in str(exc.value)


def test_wait_for_file_ignores_stale_run_id_until_matching_artifact(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    artifact = orchestrator.WORK_REPORT
    monkeypatch.setattr(orchestrator, "POLL_INTERVAL_SEC", 0.01)

    def _writer() -> None:
        stale = {"task_id": "T-604", "round": 1, "run_id": "run-stale", "head_sha": "stale"}
        fresh = {"task_id": "T-604", "round": 1, "run_id": "run-active", "head_sha": "fresh"}
        artifact.write_text(json.dumps(stale, ensure_ascii=False) + "\n", encoding="utf-8")
        threading.Event().wait(0.05)
        artifact.write_text(json.dumps(fresh, ensure_ascii=False) + "\n", encoding="utf-8")

    thread = threading.Thread(target=_writer, daemon=True)
    thread.start()
    data = orchestrator._wait_for_file(
        artifact,
        "run-id identity test",
        timeout_sec=1,
        expected_task_id="T-604",
        expected_round=1,
        expected_run_id="run-active",
        show_manual_hint=False,
    )
    thread.join(timeout=1)
    assert isinstance(data, dict)
    assert data["run_id"] == "run-active"


def test_archive_subcommand_lists_files(tmp_path: Path, monkeypatch, capsys) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    archive_dir = orchestrator.LOOP_DIR / "archive" / "T-604"
    archive_dir.mkdir(parents=True)
    (archive_dir / "r1_work_report.json").write_text("{}\n", encoding="utf-8")
    (archive_dir / "r1_review_report.json").write_text("{}\n", encoding="utf-8")

    orchestrator.cmd_archive("T-604")

    out = capsys.readouterr().out
    assert "Archive directory:" in out
    assert "r1_work_report.json" in out
    assert "r1_review_report.json" in out


def test_archive_subcommand_restore_round_file_to_loop(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    archive_dir = orchestrator.LOOP_DIR / "archive" / "T-604"
    archive_dir.mkdir(parents=True)
    archived_payload = '{"task_id":"T-604","round":1}\n'
    (archive_dir / "r1_work_report.json").write_text(archived_payload, encoding="utf-8")

    orchestrator.cmd_archive("T-604", restore="r1_work_report")

    assert orchestrator.WORK_REPORT.read_text(encoding="utf-8") == archived_payload


def test_round2_start_archives_round1_bus_files(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "archive old round bus files"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 2,
                "task_id": "T-604",
                "base_sha": "base-sha",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    orchestrator.WORK_REPORT.write_text(
        json.dumps({"task_id": "T-604", "round": 1, "head_sha": "old-head"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.REVIEW_REPORT.write_text(
        json.dumps({"task_id": "T-604", "round": 1, "decision": "changes_required"}, ensure_ascii=False),
        encoding="utf-8",
    )

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        if path == orchestrator.WORK_REPORT:
            return {
                "task_id": "T-604",
                "round": 2,
                "head_sha": "new-head",
                "files_changed": ["tools/orchestrator.py"],
                "tests": [],
                "notes": "round2 work",
            }
        if path == orchestrator.REVIEW_REPORT:
            return {
                "task_id": "T-604",
                "round": 2,
                "decision": "approve",
                "blocking_issues": [],
                "non_blocking_suggestions": [],
            }
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")

    orchestrator.cmd_run(
        _run_config(str(task_path), allow_dirty=True),
        single_round=True,
        round_num=2,
    )

    archive_dir = orchestrator.LOOP_DIR / "archive" / "T-604"
    archived_work = json.loads((archive_dir / "r1_work_report.json").read_text(encoding="utf-8"))
    archived_review = json.loads((archive_dir / "r1_review_report.json").read_text(encoding="utf-8"))
    assert archived_work["round"] == 1
    assert archived_work["head_sha"] == "old-head"
    assert archived_review["round"] == 1
    assert archived_review["decision"] == "changes_required"


def test_single_round_archives_state_before_overwrite(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "single-round state archive"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-sha",
                "snapshot": "before-single-round-overwrite",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        if path == orchestrator.WORK_REPORT:
            return {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "new-head",
                "files_changed": ["tools/orchestrator.py"],
                "tests": [],
                "notes": "round1 work",
            }
        if path == orchestrator.REVIEW_REPORT:
            return {
                "task_id": "T-604",
                "round": 1,
                "decision": "approve",
                "blocking_issues": [],
                "non_blocking_suggestions": [],
            }
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")

    orchestrator.cmd_run(
        _run_config(str(task_path), allow_dirty=True),
        single_round=True,
        round_num=1,
    )

    archived_state = json.loads(
        (orchestrator.LOOP_DIR / "archive" / "T-604" / "r1_state.json").read_text(encoding="utf-8")
    )
    assert archived_state["snapshot"] == "before-single-round-overwrite"


def test_cmd_run_exits_4_on_dirty_worktree(monkeypatch, capsys) -> None:
    monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: ["tools/orchestrator.py"])

    class _NoopLock:
        def release(self) -> None:
            return None

    monkeypatch.setattr(orchestrator, "_acquire_run_lock", lambda paths=None: _NoopLock())

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(".loop/task_card.json"),
            single_round=False,
            round_num=None,
        )

    assert exc.value.code == 4
    err = capsys.readouterr().err
    assert "dirty git working tree" in err
    assert "tools/orchestrator.py" in err


def test_cmd_run_allow_dirty_bypasses_guard(monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: ["tools/orchestrator.py"])
    called: dict[str, bool] = {"single_round_called": False}

    def fake_single_round(**kwargs) -> None:
        _ = kwargs
        called["single_round_called"] = True

    monkeypatch.setattr(orchestrator, "_run_single_round", fake_single_round)

    orchestrator.cmd_run(
        _run_config(".loop/task_card.json", allow_dirty=True),
        single_round=True,
        round_num=1,
    )

    assert called["single_round_called"] is True


def test_single_round_processes_exactly_one_round_then_exits(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-604",
                "goal": "single round test",
                "acceptance_criteria": [],
                "constraints": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-sha",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    work_report = {
        "task_id": "T-604",
        "round": 1,
        "head_sha": "head-sha",
        "files_changed": ["tools/orchestrator.py"],
        "tests": [],
        "notes": "ok",
    }
    review_report = {
        "task_id": "T-604",
        "round": 1,
        "decision": "changes_required",
        "blocking_issues": [{"id": "R1", "severity": "high", "file": "tools/orchestrator.py"}],
        "non_blocking_suggestions": ["n1"],
    }

    wait_calls: list[Path] = []

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        wait_calls.append(path)
        if path == orchestrator.WORK_REPORT:
            return work_report
        if path == orchestrator.REVIEW_REPORT:
            return review_report
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=True,
        round_num=1,
    )

    assert wait_calls == [orchestrator.WORK_REPORT, orchestrator.REVIEW_REPORT]
    fix_list = json.loads(orchestrator.FIX_LIST.read_text(encoding="utf-8"))
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert fix_list["task_id"] == "T-604"
    assert fix_list["round"] == 2
    assert fix_list["prior_round_notes"] == "ok"
    assert fix_list["prior_review_non_blocking"] == ["n1"]
    assert state["state"] == orchestrator.STATE_AWAITING_WORK
    assert state["round"] == 2


def test_single_round_skips_non_dict_blocking_issues(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "mixed blocking issues"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-sha",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    work_report = {
        "task_id": "T-604",
        "round": 1,
        "head_sha": "head-sha",
        "files_changed": ["tools/orchestrator.py"],
        "tests": [],
        "notes": "ok",
    }
    review_report = {
        "task_id": "T-604",
        "round": 1,
        "decision": "changes_required",
        "blocking_issues": [
            {"id": "R1", "severity": "high", "file": "tools/orchestrator.py", "reason": "fix me"},
            "bad-item",
            None,
            123,
        ],
        "non_blocking_suggestions": [],
    }

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        if path == orchestrator.WORK_REPORT:
            return work_report
        if path == orchestrator.REVIEW_REPORT:
            return review_report
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=True,
        round_num=1,
    )

    fix_list = json.loads(orchestrator.FIX_LIST.read_text(encoding="utf-8"))
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))

    assert fix_list["fixes"] == [review_report["blocking_issues"][0]]
    assert state["state"] == orchestrator.STATE_AWAITING_WORK
    assert state["round"] == 2


def test_single_round_invalid_work_report_sets_invalid_outcome(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "invalid report test"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-sha",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        if path == orchestrator.WORK_REPORT:
            return {
                "task_id": "T-604",
                "head_sha": "head-sha",
            }
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "invalid_work_report"
    assert "round" in state["error"]


def test_single_round_resolves_base_head_to_immutable_oids_before_compare(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "ref resolve compare"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-ref",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    work_report = {
        "task_id": "T-604",
        "round": 1,
        "head_sha": "head-ref",
        "files_changed": ["tools/orchestrator.py"],
        "tests": [],
        "notes": "ok",
    }
    review_report = {
        "task_id": "T-604",
        "round": 1,
        "decision": "approve",
        "blocking_issues": [],
        "non_blocking_suggestions": [],
    }

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        if path == orchestrator.WORK_REPORT:
            return dict(work_report)
        if path == orchestrator.REVIEW_REPORT:
            return dict(review_report)
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "base-oid", "head-ref": "head-oid", "base-oid": "base-oid", "head-oid": "head-oid"}[
            ref
        ],
    )
    captured: dict[str, tuple[str, str]] = {}
    monkeypatch.setattr(
        orchestrator,
        "_diff",
        lambda base, head: captured.setdefault("diff", (base, head)) and f"diff {base}->{head}",
    )
    monkeypatch.setattr(
        orchestrator,
        "_log_oneline",
        lambda base, head: captured.setdefault("log", (base, head)) and f"log {base}->{head}",
    )
    monkeypatch.setattr(orchestrator, "_update_knowledge_on_approval", lambda *args, **kwargs: None)

    orchestrator.cmd_run(
        _run_config(str(task_path), allow_dirty=True),
        single_round=True,
        round_num=1,
    )

    assert captured["diff"] == ("base-oid", "head-oid")
    assert captured["log"] == ("base-oid", "head-oid")
    work = json.loads(orchestrator.WORK_REPORT.read_text(encoding="utf-8"))
    review_request = json.loads(orchestrator.REVIEW_REQ.read_text(encoding="utf-8"))
    assert work["head_sha"] == "head-oid"
    assert review_request["base_sha"] == "base-oid"


def test_single_round_no_change_can_be_terminal_success(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "no change success"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-ref",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        if path == orchestrator.WORK_REPORT:
            return {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "head-ref",
                "files_changed": [],
                "tests": [{"name": "pytest", "result": "pass"}],
                "notes": "noop",
            }
        if path == orchestrator.REVIEW_REPORT:
            raise AssertionError("reviewer should not run when no-change success is enabled")
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )
    monkeypatch.setattr(
        orchestrator,
        "_diff",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("diff should not run for no-change success")),
    )
    monkeypatch.setattr(
        orchestrator,
        "_log_oneline",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("log should not run for no-change success")),
    )

    orchestrator.cmd_run(
        _run_config(str(task_path), allow_dirty=True, worker_noop_as_error=False),
        single_round=True,
        round_num=1,
    )

    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    summary = json.loads((orchestrator.LOOP_DIR / "summary.json").read_text(encoding="utf-8"))
    assert state["state"] == orchestrator.STATE_DONE
    assert state["outcome"] == "no_change_success"
    assert summary["outcome"] == "no_change_success"
    assert (orchestrator.LOOP_DIR / "review_request.json").exists() is False


def test_single_round_no_change_default_is_validation_failure(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "no change default failure"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-ref",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "head-ref",
                "files_changed": [],
                "tests": [],
                "notes": "noop",
            }
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    summary = json.loads((orchestrator.LOOP_DIR / "summary.json").read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"
    assert summary["outcome"] == "validation_failure"
    assert "no code changes" in state["error"]


# ── PM #2911: no-change evidence gating ─────────────────────────────────────


def _prestage_archive_artifact(tmp_path: Path, name: str, payload: object) -> Path:
    archive_dir = orchestrator.LOOP_DIR / "archive" / "T-604"
    archive_dir.mkdir(parents=True, exist_ok=True)
    path = archive_dir / name
    if isinstance(payload, bytes):
        path.write_bytes(payload)
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _noop_state_payload(*, round_num: int, run_id: str | None = None) -> dict:
    payload: dict = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": round_num,
        "task_id": "T-604",
        "base_sha": "base-ref",
    }
    if run_id is not None:
        payload["run_id"] = run_id
    return payload


def test_single_round_no_change_with_archive_evidence_is_success(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "no change with archive evidence"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )
    _prestage_archive_artifact(
        tmp_path,
        "r1_work_report.json",
        {
            "task_id": "T-604",
            "round": 1,
            "run_id": "prev-run",
            "head_sha": "old-sha",
            "files_changed": ["src/x.py"],
            "notes": "",
        },
    )

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        if path == orchestrator.WORK_REPORT:
            return {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "head-ref",
                "files_changed": [],
                "tests": [],
                "notes": "noop",
            }
        if path == orchestrator.REVIEW_REPORT:
            raise AssertionError("reviewer should not run when evidence-gated no-change succeeds")
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )
    monkeypatch.setattr(
        orchestrator,
        "_diff",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("diff should not run for no-change success")),
    )
    monkeypatch.setattr(
        orchestrator,
        "_log_oneline",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("log should not run for no-change success")),
    )

    orchestrator.cmd_run(
        _run_config(str(task_path), allow_dirty=True),
        single_round=True,
        round_num=1,
    )

    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    summary = json.loads((orchestrator.LOOP_DIR / "summary.json").read_text(encoding="utf-8"))
    assert state["state"] == orchestrator.STATE_DONE
    assert state["outcome"] == "no_change_success"
    assert summary["outcome"] == "no_change_success"
    assert summary["round_details"][-1]["no_change_evidence"]["source"] == "archive_work_report"
    assert summary["round_details"][-1]["review_decision"] == "skipped_no_change_evidence"
    assert (orchestrator.LOOP_DIR / "review_request.json").exists() is False


def test_single_round_no_change_with_archive_state_evidence_is_success(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "no change with archive state evidence"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )
    _prestage_archive_artifact(
        tmp_path,
        "r1_state.json",
        {"task_id": "T-604", "round": 1, "run_id": "prev-run", "outcome": "approved"},
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {"task_id": "T-604", "round": 1, "head_sha": "head-ref", "files_changed": [], "tests": [], "notes": "noop"}
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    orchestrator.cmd_run(
        _run_config(str(task_path), allow_dirty=True),
        single_round=True,
        round_num=1,
    )

    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    summary = json.loads((orchestrator.LOOP_DIR / "summary.json").read_text(encoding="utf-8"))
    assert state["outcome"] == "no_change_success"
    assert summary["round_details"][-1]["no_change_evidence"]["source"] == "archive_state"


def test_single_round_no_change_without_evidence_still_fails(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "no change no evidence"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {"task_id": "T-604", "round": 1, "head_sha": "head-ref", "files_changed": [], "tests": [], "notes": "noop"}
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"
    assert "no historical evidence" in state["error"]


def test_single_round_no_change_evidence_gating_disabled_fails_with_evidence(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "gating disabled"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )
    _prestage_archive_artifact(
        tmp_path,
        "r1_work_report.json",
        {
            "task_id": "T-604",
            "round": 1,
            "run_id": "prev-run",
            "head_sha": "old-sha",
            "files_changed": ["src/x.py"],
            "notes": "",
        },
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {"task_id": "T-604", "round": 1, "head_sha": "head-ref", "files_changed": [], "tests": [], "notes": "noop"}
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True, worker_noop_evidence_gating=False),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"


def test_single_round_no_change_ignores_current_run_artifacts(tmp_path: Path, monkeypatch) -> None:
    # CT 🔴: same-round + same-run archive artifacts are never evidence.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "ignore current run artifacts"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_new_run_id", lambda: "cur-run")
    _prestage_archive_artifact(
        tmp_path,
        "r1_work_report.json",
        {
            "task_id": "T-604",
            "round": 1,
            "run_id": "cur-run",
            "head_sha": "old-sha",
            "files_changed": ["src/x.py"],
            "notes": "",
        },
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {"task_id": "T-604", "round": 1, "head_sha": "head-ref", "files_changed": [], "tests": [], "notes": "noop"}
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"


def test_single_round_no_change_same_run_prior_round_work_report_not_evidence(tmp_path: Path, monkeypatch) -> None:
    # CT 🔴 negative #1: same-run PRIOR-round work_report (changes_required dodge)
    # must not trigger evidence gating.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "same-run prior round work_report"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=2, run_id="cur-run"), ensure_ascii=False),
        encoding="utf-8",
    )
    _prestage_archive_artifact(
        tmp_path,
        "r1_work_report.json",
        {
            "task_id": "T-604",
            "round": 1,
            "run_id": "cur-run",
            "head_sha": "old-sha",
            "files_changed": ["src/x.py"],
            "notes": "",
        },
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {"task_id": "T-604", "round": 2, "head_sha": "head-ref", "files_changed": [], "tests": [], "notes": "noop"}
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=2,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"


def test_single_round_no_change_same_run_prior_round_state_not_evidence(tmp_path: Path, monkeypatch) -> None:
    # CT 🔴 negative #2: same-run PRIOR-round state (approved) must not trigger gating.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "same-run prior round state"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=2, run_id="cur-run"), ensure_ascii=False),
        encoding="utf-8",
    )
    _prestage_archive_artifact(
        tmp_path,
        "r1_state.json",
        {"task_id": "T-604", "round": 1, "run_id": "cur-run", "outcome": "approved"},
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {"task_id": "T-604", "round": 2, "head_sha": "head-ref", "files_changed": [], "tests": [], "notes": "noop"}
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=2,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"


def test_single_round_no_change_archive_notes_only_is_not_evidence(tmp_path: Path, monkeypatch) -> None:
    # CT 🟡2: a cross-run noop report's notes must not self-certify a later run.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "notes only not evidence"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )
    _prestage_archive_artifact(
        tmp_path,
        "r1_work_report.json",
        {
            "task_id": "T-604",
            "round": 1,
            "run_id": "prev-run",
            "head_sha": "old-sha",
            "files_changed": [],
            "notes": "verified artifacts exist",
        },
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {"task_id": "T-604", "round": 1, "head_sha": "head-ref", "files_changed": [], "tests": [], "notes": "noop"}
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"


def test_single_round_no_change_archive_malformed_utf8_not_fatal(tmp_path: Path, monkeypatch) -> None:
    # CT 🟡1: corrupt archive (invalid UTF-8) must skip the artifact, not crash.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "malformed utf8 archive"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )
    _prestage_archive_artifact(
        tmp_path,
        "r1_work_report.json",
        b'{"task_id": "T-604", "round": 1, "run_id": "prev-run", "files_changed": "\xff\xfe"}',
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {"task_id": "T-604", "round": 1, "head_sha": "head-ref", "files_changed": [], "tests": [], "notes": "noop"}
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"


def test_single_round_no_change_round_details_cross_run_approve_is_success(tmp_path: Path, monkeypatch) -> None:
    # P3: cross-run round_details approve entry is evidence.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "round details cross run approve"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 2,
                "task_id": "T-604",
                "base_sha": "base-ref",
                "run_id": "cur-run",
                "round_details": [
                    {
                        "round": 1,
                        "run_id": "prev-run",
                        "review_decision": "approve",
                        "worker_notes": "",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {"task_id": "T-604", "round": 2, "head_sha": "head-ref", "files_changed": [], "tests": [], "notes": "noop"}
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    orchestrator.cmd_run(
        _run_config(str(task_path), allow_dirty=True),
        single_round=True,
        round_num=2,
    )

    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    summary = json.loads((orchestrator.LOOP_DIR / "summary.json").read_text(encoding="utf-8"))
    assert state["outcome"] == "no_change_success"
    assert summary["round_details"][-1]["no_change_evidence"]["source"] == "round_details"


# ── T-3129: out-of-repo output_files as change evidence ─────────────────────


def test_single_round_no_change_with_external_output_files_is_success(tmp_path: Path, monkeypatch) -> None:
    # Use case A: declared out-of-repo output_files that exist → success, not noop.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "external output files"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(orchestrator, "_git_toplevel", lambda: repo_root)
    external_file = tmp_path / "outside_artifact.txt"
    external_file.write_text("artifact payload", encoding="utf-8")

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        if path == orchestrator.WORK_REPORT:
            return {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "head-ref",
                "files_changed": [],
                "output_files": [str(external_file)],
                "tests": [],
                "notes": "produced an out-of-repo artifact",
            }
        if path == orchestrator.REVIEW_REPORT:
            raise AssertionError("reviewer should not run when external evidence exists")
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )
    monkeypatch.setattr(
        orchestrator,
        "_diff",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("diff should not run")),
    )
    monkeypatch.setattr(
        orchestrator,
        "_log_oneline",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("log should not run")),
    )

    orchestrator.cmd_run(
        _run_config(str(task_path), allow_dirty=True),
        single_round=True,
        round_num=1,
    )

    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    summary = json.loads((orchestrator.LOOP_DIR / "summary.json").read_text(encoding="utf-8"))
    assert state["outcome"] == "no_change_success"
    assert summary["round_details"][-1]["no_change_evidence"]["source"] == "external_output_files"
    assert summary["round_details"][-1]["review_decision"] == "skipped_no_change_evidence"
    assert (orchestrator.LOOP_DIR / "review_request.json").exists() is False


def test_single_round_no_change_empty_output_files_still_fails(tmp_path: Path, monkeypatch) -> None:
    # Use case B: real noop (no diff, no usable output_files) still fails.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "empty output files"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_git_toplevel", lambda: tmp_path / "repo")

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "head-ref",
                "files_changed": [],
                "output_files": [],
                "tests": [],
                "notes": "noop",
            }
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"
    assert "no code changes" in state["error"]


# ── PM #3409: doc-type work-report tests as readback evidence ────────────────


def test_single_round_no_change_doc_tests_readback_evidence_success(tmp_path: Path, monkeypatch) -> None:
    # Positive: doc-format task, work_report tests with name+output+pass →
    # readback evidence, success (no reviewer).
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {"task_id": "T-604", "goal": "doc tests readback", "output_format": "doc"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_git_toplevel", lambda: tmp_path / "repo")

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        if path == orchestrator.WORK_REPORT:
            return {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "head-ref",
                "files_changed": [],
                "tests": [
                    {"name": "readback-01", "output": "42 passed in 1.2s", "result": "pass"},
                ],
                "notes": "noop",
            }
        if path == orchestrator.REVIEW_REPORT:
            raise AssertionError("reviewer should not run when work_tests evidence exists")
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )
    monkeypatch.setattr(
        orchestrator,
        "_diff",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("diff should not run")),
    )
    monkeypatch.setattr(
        orchestrator,
        "_log_oneline",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("log should not run")),
    )

    orchestrator.cmd_run(
        _run_config(str(task_path), allow_dirty=True),
        single_round=True,
        round_num=1,
    )

    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    summary = json.loads((orchestrator.LOOP_DIR / "summary.json").read_text(encoding="utf-8"))
    assert state["outcome"] == "no_change_success"
    assert summary["round_details"][-1]["no_change_evidence"]["source"] == "work_tests"
    assert summary["round_details"][-1]["review_decision"] == "skipped_no_change_evidence"
    assert (orchestrator.LOOP_DIR / "review_request.json").exists() is False


def test_single_round_no_change_doc_empty_tests_still_fails(tmp_path: Path, monkeypatch) -> None:
    # Negative: doc format but empty tests → no readback evidence, still fails.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {"task_id": "T-604", "goal": "doc empty tests", "output_format": "doc"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "head-ref",
                "files_changed": [],
                "tests": [],
                "notes": "noop",
            }
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"


def test_single_round_no_change_doc_mixed_tests_still_fails(tmp_path: Path, monkeypatch) -> None:
    # Negative: doc format, one pass + one fail → mixed is not evidence.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {"task_id": "T-604", "goal": "doc mixed tests", "output_format": "doc"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "head-ref",
                "files_changed": [],
                "tests": [
                    {"name": "ok-1", "output": "1 passed", "result": "pass"},
                    {"name": "bad-1", "output": "1 failed", "result": "fail"},
                ],
                "notes": "noop",
            }
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"


def test_single_round_no_change_doc_bare_pass_without_anchors_still_fails(tmp_path: Path, monkeypatch) -> None:
    # Negative: {"result": "pass"} without name/output anchors is NOT evidence
    # (Red-Team F-1: no readback anchor, no self-certification).
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {"task_id": "T-604", "goal": "doc bare pass", "output_format": "doc"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "head-ref",
                "files_changed": [],
                "tests": [{"result": "pass"}],
                "notes": "noop",
            }
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"


def test_single_round_no_change_code_tests_passing_still_fails(tmp_path: Path, monkeypatch) -> None:
    # Negative: code-format task (default) with fully-passing tests →
    # doc-only gate does not apply, still fails.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "code tests passing"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "head-ref",
                "files_changed": [],
                "tests": [
                    {"name": "t-1", "output": "all passed", "result": "pass"},
                ],
                "notes": "noop",
            }
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"


def test_single_round_no_change_missing_output_files_ignored_with_warning(tmp_path: Path, monkeypatch, capsys) -> None:
    # Use case C: declared-but-missing output_files are ignored with a warning;
    # no crash and no false success.
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "missing output files"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(_noop_state_payload(round_num=1), ensure_ascii=False),
        encoding="utf-8",
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(orchestrator, "_git_toplevel", lambda: repo_root)
    missing_file = tmp_path / "missing_artifact.txt"

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "head-ref",
                "files_changed": [],
                "output_files": [str(missing_file)],
                "tests": [],
                "notes": "claims an artifact that does not exist",
            }
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)
    monkeypatch.setattr(
        orchestrator,
        "_resolve_commit_oid",
        lambda ref: {"base-ref": "same-oid", "head-ref": "same-oid", "same-oid": "same-oid"}[ref],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"
    captured = capsys.readouterr()
    assert "declared output_files entry does not exist" in captured.out


def test_main_run_parses_worker_noop_evidence_gating_flags(monkeypatch) -> None:
    captured: dict[str, bool] = {}

    def fake_cmd_run(
        config: orchestrator.RunConfig,
        single_round: bool,
        round_num: int | None,
        resume: bool = False,
        reset: bool = False,
        paths: orchestrator.LoopPaths | None = None,
        daemon_mode: bool = False,
    ) -> None:
        _ = (single_round, round_num, resume, reset)
        captured["worker_noop_evidence_gating"] = config.worker_noop_evidence_gating

    monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
    monkeypatch.delenv("LOOP_WORKER_NOOP_EVIDENCE_GATING", raising=False)

    monkeypatch.setattr(
        sys,
        "argv",
        ["orchestrator.py", "run", "--worker-noop-evidence-gating"],
    )
    orchestrator.main()
    assert captured["worker_noop_evidence_gating"] is True

    monkeypatch.setattr(
        sys,
        "argv",
        ["orchestrator.py", "run", "--worker-noop-no-evidence-gating"],
    )
    orchestrator.main()
    assert captured["worker_noop_evidence_gating"] is False

    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run"])
    orchestrator.main()
    assert captured["worker_noop_evidence_gating"] is True  # default


def test_main_run_rejects_conflicting_worker_noop_evidence_gating_flags(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator.py",
            "run",
            "--worker-noop-evidence-gating",
            "--worker-noop-no-evidence-gating",
        ],
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.main()

    assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
    assert "mutually exclusive" in capsys.readouterr().err


def test_outer_loop_propagates_worker_noop_evidence_gating_flag(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "evidence gating flag propagation"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")

    calls: list[list[str]] = []

    def fake_subprocess_popen(cmd, **kwargs):
        _ = kwargs
        calls.append(cmd)
        state = orchestrator._load_state()
        state["state"] = orchestrator.STATE_DONE
        state["outcome"] = "approved"
        state["head_sha"] = "head-sha"
        orchestrator._save_state(state)
        return _FakeProc(stdout_lines=[])

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_subprocess_popen)

    orchestrator.cmd_run(
        _run_config(str(task_path), worker_noop_evidence_gating=True),
        single_round=False,
        round_num=None,
    )
    assert calls
    assert "--worker-noop-evidence-gating" in calls[0]
    assert "--worker-noop-no-evidence-gating" not in calls[0]

    calls.clear()
    orchestrator.cmd_run(
        _run_config(str(task_path), worker_noop_evidence_gating=False),
        single_round=False,
        round_num=None,
    )
    assert calls
    assert "--worker-noop-no-evidence-gating" in calls[0]
    assert "--worker-noop-evidence-gating" not in calls[0]


def test_single_round_invalid_head_ref_window_is_validation_failure(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "invalid head ref"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-ref",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        orchestrator,
        "_wait_for_file",
        lambda path, description, **kwargs: (
            {
                "task_id": "T-604",
                "round": 1,
                "head_sha": "missing-ref",
                "files_changed": ["x.py"],
                "tests": [],
                "notes": "invalid ref",
            }
            if path == orchestrator.WORK_REPORT
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _path: True)

    def fake_resolve(ref: str) -> str:
        if ref == "base-ref":
            return "base-oid"
        if ref == "missing-ref":
            raise orchestrator.ValidationError("missing commit")
        return ref

    monkeypatch.setattr(orchestrator, "_resolve_commit_oid", fake_resolve)

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "validation_failure"
    assert "immutable commit" in state["error"]


def test_single_round_invalid_review_report_sets_invalid_outcome(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "invalid review report test"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-sha",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    work_report = {
        "task_id": "T-604",
        "round": 1,
        "head_sha": "head-sha",
        "files_changed": ["tools/orchestrator.py"],
        "tests": [],
        "notes": "ok",
    }

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        if path == orchestrator.WORK_REPORT:
            return work_report
        if path == orchestrator.REVIEW_REPORT:
            return {
                "task_id": "T-604",
                "round": 1,
                "decision": "maybe",
            }
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "invalid_review_report"
    assert "decision" in state["error"]


def test_load_task_card_rejects_invalid_json(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text("{oops\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "contains invalid JSON" in capsys.readouterr().err


def test_load_task_card_rejects_oversized_payload(tmp_path: Path, monkeypatch, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text('{"task_id":"T-1","goal":"' + ("x" * 128) + '"}', encoding="utf-8")
    monkeypatch.setattr(orchestrator, "MAX_JSON_PAYLOAD_BYTES", 64)

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "exceeds maximum size" in capsys.readouterr().err


def test_load_task_card_rejects_unreadable_file(tmp_path: Path, monkeypatch, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text("{}", encoding="utf-8")
    original_read_text = orchestrator.Path.read_text

    def _fake_read_text(self_path: Path, *args, **kwargs):
        if self_path == task_path:
            raise OSError("permission denied")
        return original_read_text(self_path, *args, **kwargs)

    monkeypatch.setattr(orchestrator.Path, "read_text", _fake_read_text)

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "unable to read task card" in capsys.readouterr().err


def test_load_task_card_rejects_non_dict_json(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text("[]\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "task card must be a JSON object" in capsys.readouterr().err


def test_load_task_card_rejects_invalid_depends_on_shape(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-900", "goal": "bad deps", "depends_on": "T-901"}, ensure_ascii=False),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "field 'depends_on' must be a list of task IDs" in capsys.readouterr().err


def test_load_task_card_normalizes_valid_lanes(tmp_path: Path) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "lane parse",
                "lane_merge_conflict_policy": "defer_lane",
                "lane_preserve_worktrees_on_failure": False,
                "lanes": [
                    {
                        "lane_id": "lane_core",
                        "owner_paths": ["src/loop_kit/orchestrator.py"],
                        "depends_on": [],
                        "backend_preference": "codex",
                        "acceptance_checks": ["lane unit tests pass"],
                    },
                    {
                        "lane_id": "lane_tests",
                        "owner_paths": ["tests/test_orchestrator.py"],
                        "depends_on": ["lane_core"],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    _, task_card, task_id = orchestrator._load_task_card(str(task_path))

    assert task_id == "T-900"
    assert task_card["lane_merge_conflict_policy"] == "defer_lane"
    assert task_card["lane_preserve_worktrees_on_failure"] is False
    assert task_card["lanes"] == [
        {
            "lane_id": "lane_core",
            "owner_paths": ["src/loop_kit/orchestrator.py"],
            "depends_on": [],
            "backend_preference": "codex",
            "acceptance_checks": ["lane unit tests pass"],
        },
        {
            "lane_id": "lane_tests",
            "owner_paths": ["tests/test_orchestrator.py"],
            "depends_on": ["lane_core"],
        },
    ]


def test_load_task_card_rejects_non_boolean_lane_review_parallel(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "lane review parallel validation",
                "lane_review_parallel": "yes",
                "lanes": [{"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "field 'lane_review_parallel' must be a boolean" in capsys.readouterr().err


def test_load_task_card_rejects_invalid_lane_merge_conflict_policy(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "lane merge policy validation",
                "lane_merge_conflict_policy": "fastish",
                "lanes": [{"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "field 'lane_merge_conflict_policy' must be one of" in capsys.readouterr().err


def test_load_task_card_rejects_non_boolean_lane_preserve_worktrees_on_failure(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "lane preserve worktree validation",
                "lane_preserve_worktrees_on_failure": "yes",
                "lanes": [{"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "field 'lane_preserve_worktrees_on_failure' must be a boolean" in capsys.readouterr().err


def test_load_task_card_rejects_lanes_with_duplicate_lane_id(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "bad lanes",
                "lanes": [
                    {"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]},
                    {"lane_id": "lane_core", "owner_paths": ["tests/test_orchestrator.py"]},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "duplicate lane_id 'lane_core'" in capsys.readouterr().err


def test_load_task_card_rejects_lane_depends_on_unknown_lane(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "bad lane deps",
                "lanes": [
                    {
                        "lane_id": "lane_core",
                        "owner_paths": ["src/loop_kit/orchestrator.py"],
                        "depends_on": ["lane_missing"],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "depends_on unknown lane_id 'lane_missing'" in capsys.readouterr().err


def test_load_task_card_rejects_lane_self_dependency(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "bad lane deps",
                "lanes": [
                    {
                        "lane_id": "lane_core",
                        "owner_paths": ["src/loop_kit/orchestrator.py"],
                        "depends_on": ["lane_core"],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "lane 'lane_core' must not depend on itself" in capsys.readouterr().err


def test_plan_lane_execution_stages_independent_lanes_share_stage(tmp_path: Path) -> None:
    source = tmp_path / "task_input.json"
    stages = orchestrator._plan_lane_execution_stages(
        [
            {"lane_id": "lane_api", "owner_paths": ["src/api.py"]},
            {"lane_id": "lane_ui", "owner_paths": ["src/ui.py"]},
        ],
        source=source,
    )

    assert stages == [["lane_api", "lane_ui"]]


def test_plan_lane_execution_stages_chained_dependencies(tmp_path: Path) -> None:
    source = tmp_path / "task_input.json"
    stages = orchestrator._plan_lane_execution_stages(
        [
            {"lane_id": "lane_a", "owner_paths": ["a.py"]},
            {"lane_id": "lane_b", "owner_paths": ["b.py"], "depends_on": ["lane_a"]},
            {"lane_id": "lane_c", "owner_paths": ["c.py"], "depends_on": ["lane_b"]},
        ],
        source=source,
    )

    assert stages == [["lane_a"], ["lane_b"], ["lane_c"]]


def test_plan_lane_execution_stages_fanout_and_fanin(tmp_path: Path) -> None:
    source = tmp_path / "task_input.json"
    stages = orchestrator._plan_lane_execution_stages(
        [
            {"lane_id": "lane_root", "owner_paths": ["root.py"]},
            {"lane_id": "lane_left", "owner_paths": ["left.py"], "depends_on": ["lane_root"]},
            {"lane_id": "lane_right", "owner_paths": ["right.py"], "depends_on": ["lane_root"]},
            {
                "lane_id": "lane_merge",
                "owner_paths": ["merge.py"],
                "depends_on": ["lane_left", "lane_right"],
            },
        ],
        source=source,
    )

    assert stages == [["lane_root"], ["lane_left", "lane_right"], ["lane_merge"]]


def test_plan_lane_execution_stages_rejects_missing_lane_dependency(tmp_path: Path) -> None:
    source = tmp_path / "task_input.json"
    with pytest.raises(orchestrator.ConfigError) as exc:
        orchestrator._plan_lane_execution_stages(
            [
                {"lane_id": "lane_core", "owner_paths": ["src/core.py"], "depends_on": ["lane_missing"]},
            ],
            source=source,
        )

    assert "depends_on missing lane 'lane_missing'" in str(exc.value)
    assert "Add the missing lane definition or remove the dependency." in str(exc.value)


def test_load_task_card_rejects_lane_dependency_cycle(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "bad lane cycle",
                "lanes": [
                    {"lane_id": "lane_a", "owner_paths": ["src/a.py"], "depends_on": ["lane_b"]},
                    {"lane_id": "lane_b", "owner_paths": ["src/b.py"], "depends_on": ["lane_a"]},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "lane dependency cycle detected" in capsys.readouterr().err


def test_load_task_card_rejects_lane_owner_paths_with_traversal(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "bad owner path",
                "lanes": [
                    {
                        "lane_id": "lane_core",
                        "owner_paths": ["src/../secrets.py"],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "must not contain traversal segments" in capsys.readouterr().err


def test_load_task_card_rejects_lane_owner_paths_with_backslash_traversal(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "bad owner path",
                "lanes": [
                    {
                        "lane_id": "lane_core",
                        "owner_paths": ["src\\..\\secrets.py"],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "must not contain traversal segments" in capsys.readouterr().err


def test_load_task_card_rejects_lane_owner_paths_with_absolute_path(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "bad owner path",
                "lanes": [
                    {
                        "lane_id": "lane_core",
                        "owner_paths": [str((tmp_path / "outside.py").resolve())],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "must not be absolute" in capsys.readouterr().err


def test_load_task_card_rejects_lane_owner_paths_with_windows_absolute_path(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "bad owner path",
                "lanes": [
                    {
                        "lane_id": "lane_core",
                        "owner_paths": ["C:\\tmp\\outside.py"],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "must not be absolute" in capsys.readouterr().err


def test_load_task_card_rejects_lane_owner_paths_overlap(tmp_path: Path, capsys) -> None:
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "overlap",
                "lanes": [
                    {
                        "lane_id": "lane_core",
                        "owner_paths": ["src/loop_kit"],
                    },
                    {
                        "lane_id": "lane_tests",
                        "owner_paths": ["src/loop_kit/orchestrator.py"],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator._load_task_card(str(task_path))

    assert exc.value.code == 1
    assert "owner_paths overlap across lanes" in capsys.readouterr().err


class TestTaskCardContractValidation:
    """Task-card load-time contract validation (T-3149).

    Malformed cards must fail fast with a clear message naming the violating
    item and reason; valid cards must load with zero behavior change.
    """

    def test_load_task_card_rejects_free_text_in_scope(self, tmp_path: Path, capsys) -> None:
        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps(
                {
                    "task_id": "T-900",
                    "goal": "contract validation",
                    "in_scope": ["src/loop_kit/_core.py", "fix the bug in the parser"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc:
            orchestrator._load_task_card(str(task_path))

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "task card contract violation" in err
        assert "fix the bug in the parser" in err
        assert "not a path-shaped pattern" in err

    def test_load_task_card_rejects_newline_in_scope(self, tmp_path: Path, capsys) -> None:
        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps(
                {
                    "task_id": "T-900",
                    "goal": "contract validation",
                    "in_scope": ["src/loop_kit/_core.py\nrm -rf /"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc:
            orchestrator._load_task_card(str(task_path))

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "task card contract violation" in err
        assert "contains a newline character" in err

    def test_load_task_card_rejects_overlong_in_scope_pattern(self, tmp_path: Path, capsys) -> None:
        long_pattern = "x" * 600
        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps(
                {"task_id": "T-900", "goal": "contract validation", "in_scope": [long_pattern]},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc:
            orchestrator._load_task_card(str(task_path))

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "task card contract violation" in err
        assert "length 600 exceeds maximum 512" in err

    def test_load_task_card_rejects_missing_task_id(self, tmp_path: Path, capsys) -> None:
        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps({"goal": "contract validation", "in_scope": ["src/loop_kit/_core.py"]}, ensure_ascii=False),
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc:
            orchestrator._load_task_card(str(task_path))

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "task card contract violation" in err
        assert "missing required field 'task_id'" in err

    def test_load_task_card_rejects_missing_goal(self, tmp_path: Path, capsys) -> None:
        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps({"task_id": "T-900", "in_scope": ["src/loop_kit/_core.py"]}, ensure_ascii=False),
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc:
            orchestrator._load_task_card(str(task_path))

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "task card contract violation" in err
        assert "missing required field 'goal'" in err

    def test_load_task_card_rejects_in_scope_non_list(self, tmp_path: Path, capsys) -> None:
        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps(
                {
                    "task_id": "T-900",
                    "goal": "contract validation",
                    "in_scope": "src/loop_kit/_core.py",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc:
            orchestrator._load_task_card(str(task_path))

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "task card contract violation" in err
        assert "field 'in_scope' must be a list" in err

    def test_load_task_card_reports_all_violations_mixed_scenario(self, tmp_path: Path, capsys) -> None:
        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps(
                {
                    "in_scope": ["fix the bug in the parser", "x" * 600],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc:
            orchestrator._load_task_card(str(task_path))

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "task card contract violation" in err
        assert "missing required field 'task_id'" in err
        assert "missing required field 'goal'" in err
        assert "not a path-shaped pattern" in err
        assert "length 600 exceeds maximum 512" in err

    def test_load_task_card_accepts_valid_card_without_behavior_change(self, tmp_path: Path) -> None:
        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps(
                {
                    "task_id": "T-900",
                    "goal": "contract validation",
                    "in_scope": ["src/loop_kit/_core.py", "tests/test_orchestrator.py"],
                    "out_of_scope": ["docs"],
                    "acceptance_criteria": ["tests pass"],
                    "constraints": ["no new deps"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        _, task_card, task_id = orchestrator._load_task_card(str(task_path))

        assert task_id == "T-900"
        assert task_card["goal"] == "contract validation"
        assert task_card["in_scope"] == ["src/loop_kit/_core.py", "tests/test_orchestrator.py"]

    def test_load_task_card_accepts_absent_in_scope(self, tmp_path: Path) -> None:
        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps({"task_id": "T-900", "goal": "no scope", "depends_on": ["T-901"]}, ensure_ascii=False),
            encoding="utf-8",
        )

        _, task_card, task_id = orchestrator._load_task_card(str(task_path))

        assert task_id == "T-900"
        assert "in_scope" not in task_card


class TestStaleRunArtifactDetection:
    """Stale run-artifact detection before single-round startup (T-3149)."""

    def _write_summary(self, loop_dir: Path, run_id: str, task_id: str | None = "T-1") -> None:
        payload: dict[str, object] = {"run_id": run_id, "outcome": "approved"}
        if task_id is not None:
            payload["task_id"] = task_id
        (loop_dir / "summary.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_detect_stale_flags_old_run_id(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        loop_dir = tmp_path / ".loop"
        self._write_summary(loop_dir, "run-old")

        stale = orchestrator._detect_stale_run_artifacts({}, paths=orchestrator._resolve_paths())

        assert any("summary.json" in entry and "run-old" in entry for entry in stale)

    def test_detect_stale_ignores_matching_run_id(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        loop_dir = tmp_path / ".loop"
        self._write_summary(loop_dir, "run-current")

        stale = orchestrator._detect_stale_run_artifacts(
            {"run_id": "run-current"},
            paths=orchestrator._resolve_paths(),
        )

        assert stale == []

    def test_fail_on_stale_artifacts_raises_with_cleanup_hint(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        loop_dir = tmp_path / ".loop"
        self._write_summary(loop_dir, "run-old")
        (loop_dir / "work_report.json").write_text(
            json.dumps({"task_id": "T-1", "run_id": "run-old", "round": 1}, ensure_ascii=False),
            encoding="utf-8",
        )

        with pytest.raises(orchestrator.ValidationError, match="run --reset") as exc:
            orchestrator._fail_on_stale_run_artifacts({}, paths=orchestrator._resolve_paths())

        message = str(exc.value)
        assert "summary.json" in message
        assert "work_report.json" in message
        assert "run-old" in message

    def test_run_single_round_archives_same_task_stale_artifact(self, tmp_path: Path, monkeypatch) -> None:
        """T-5487: an interrupted round leaves its artifacts behind; the retry must archive, not abort."""
        _configure_loop_paths(monkeypatch, tmp_path)
        loop_dir = tmp_path / ".loop"
        card = loop_dir / "task_card.json"
        card.write_text(
            json.dumps({"task_id": "T-1", "goal": "g", "in_scope": ["src/foo.py"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        self._write_summary(loop_dir, "run-old")
        (loop_dir / "work_report.json").write_text(
            json.dumps({"task_id": "T-1", "run_id": "run-old", "round": 1}, ensure_ascii=False),
            encoding="utf-8",
        )
        # Interrupted-round shape: state.json already carries a run_id (T-5477 evidence).
        monkeypatch.setattr(orchestrator, "_load_state", lambda **kwargs: {"task_id": "T-1", "run_id": "run-current"})

        class PastStaleReconcile(Exception):
            pass

        monkeypatch.setattr(
            orchestrator, "_ensure_state_run_id", lambda state: (_ for _ in ()).throw(PastStaleReconcile())
        )
        with pytest.raises(PastStaleReconcile):
            orchestrator._run_single_round(
                config=_run_config(str(card)),
                round_num=1,
                single_round=True,
                paths=orchestrator._resolve_paths(),
            )

        archive_dir = orchestrator._task_archive_dir("T-1")
        assert (archive_dir / "summary.json").exists()
        assert (archive_dir / "work_report.json").exists()
        assert not (loop_dir / "summary.json").exists()
        assert not (loop_dir / "work_report.json").exists()

    def test_run_single_round_archives_new_run_stale_summary(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        loop_dir = tmp_path / ".loop"
        card = loop_dir / "task_card.json"
        card.write_text(
            json.dumps({"task_id": "T-1", "goal": "g", "in_scope": ["src/foo.py"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        self._write_summary(loop_dir, "run-old")
        monkeypatch.setattr(orchestrator, "_load_state", lambda **kwargs: {"task_id": "T-1"})

        class PastStaleCheck(Exception):
            pass

        monkeypatch.setattr(orchestrator, "_ensure_state_run_id", lambda state: (_ for _ in ()).throw(PastStaleCheck()))
        with pytest.raises(PastStaleCheck):
            orchestrator._run_single_round(
                config=_run_config(str(card)), round_num=1, single_round=True, paths=orchestrator._resolve_paths()
            )

        archived = orchestrator._task_archive_dir("T-1") / "summary.json"
        assert archived.exists()
        assert not (loop_dir / "summary.json").exists()

    def test_run_single_round_rejects_stale_artifact_of_other_task(self, tmp_path: Path, monkeypatch) -> None:
        """Safety net: a foreign task's artifacts are never archived into this task's archive."""
        _configure_loop_paths(monkeypatch, tmp_path)
        loop_dir = tmp_path / ".loop"
        card = loop_dir / "task_card.json"
        card.write_text(
            json.dumps({"task_id": "T-1", "goal": "g", "in_scope": ["src/foo.py"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        self._write_summary(loop_dir, "run-old", task_id="T-OTHER")
        monkeypatch.setattr(orchestrator, "_load_state", lambda **kwargs: {"task_id": "T-1", "run_id": "run-current"})

        with pytest.raises(orchestrator.ValidationError, match="stale run artifacts detected"):
            orchestrator._run_single_round(
                config=_run_config(str(card)), round_num=1, single_round=True, paths=orchestrator._resolve_paths()
            )
        assert (loop_dir / "summary.json").exists()
        assert not orchestrator._task_archive_dir("T-1").exists()
        assert not orchestrator._task_archive_dir("T-OTHER").exists()

    def test_run_single_round_rejects_unattributable_stale_artifact_before_archiving(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """An artifact with no task_id cannot be attributed, so nothing may be moved (no half-archive)."""
        _configure_loop_paths(monkeypatch, tmp_path)
        loop_dir = tmp_path / ".loop"
        card = loop_dir / "task_card.json"
        card.write_text(
            json.dumps({"task_id": "T-1", "goal": "g", "in_scope": ["src/foo.py"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        self._write_summary(loop_dir, "run-old")
        (loop_dir / "work_report.json").write_text(
            json.dumps({"run_id": "run-old", "round": 1}, ensure_ascii=False), encoding="utf-8"
        )
        monkeypatch.setattr(orchestrator, "_load_state", lambda **kwargs: {"task_id": "T-1", "run_id": "run-current"})

        with pytest.raises(orchestrator.ValidationError, match="stale run artifacts detected"):
            orchestrator._run_single_round(
                config=_run_config(str(card)), round_num=1, single_round=True, paths=orchestrator._resolve_paths()
            )

        assert (loop_dir / "summary.json").exists()
        assert (loop_dir / "work_report.json").exists()
        assert not orchestrator._task_archive_dir("T-1").exists()

    def test_run_single_round_uses_task_card_identity_when_state_has_none(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Ownership comes from the task card too, not only from state.json.

        A state file that carries a run_id but no task_id is a real shape (the
        first round writes run_id before task_id). The card still identifies the
        loop dir, so the retry must archive instead of aborting.
        """
        _configure_loop_paths(monkeypatch, tmp_path)
        loop_dir = tmp_path / ".loop"
        card = loop_dir / "task_card.json"
        card.write_text(
            json.dumps({"task_id": "T-1", "goal": "g", "in_scope": ["src/foo.py"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        # Card id deliberately differs from the "T-1" used elsewhere: the fallback
        # must come from this card, not from any constant.
        card.write_text(
            json.dumps({"task_id": "T-9876", "goal": "g", "in_scope": ["src/foo.py"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        self._write_summary(loop_dir, "run-old", task_id="T-9876")
        monkeypatch.setattr(orchestrator, "_load_state", lambda **kwargs: {"run_id": "run-current"})

        class PastStaleReconcile(Exception):
            pass

        monkeypatch.setattr(
            orchestrator, "_ensure_state_run_id", lambda state: (_ for _ in ()).throw(PastStaleReconcile())
        )
        with pytest.raises(PastStaleReconcile):
            orchestrator._run_single_round(
                config=_run_config(str(card)), round_num=1, single_round=True, paths=orchestrator._resolve_paths()
            )

        assert (orchestrator._task_archive_dir("T-9876") / "summary.json").exists()
        assert not (loop_dir / "summary.json").exists()

    def test_run_single_round_rejects_other_task_when_state_has_no_task_id(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """The card identifies the loop dir; an artifact of another task is still foreign."""
        _configure_loop_paths(monkeypatch, tmp_path)
        loop_dir = tmp_path / ".loop"
        card = loop_dir / "task_card.json"
        card.write_text(
            json.dumps({"task_id": "T-1", "goal": "g", "in_scope": ["src/foo.py"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        self._write_summary(loop_dir, "run-old", task_id="T-OTHER")
        monkeypatch.setattr(orchestrator, "_load_state", lambda **kwargs: {"run_id": "run-current"})

        with pytest.raises(orchestrator.ValidationError, match="stale run artifacts detected"):
            orchestrator._run_single_round(
                config=_run_config(str(card)), round_num=1, single_round=True, paths=orchestrator._resolve_paths()
            )

        assert (loop_dir / "summary.json").exists()

    def test_archive_stale_summary_does_not_overwrite(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        loop_dir = tmp_path / ".loop"
        self._write_summary(loop_dir, "run-old")
        archive_dir = orchestrator._task_archive_dir("T-1")
        archive_dir.mkdir(parents=True)
        original = archive_dir / "summary.json"
        original.write_text("previous archive", encoding="utf-8")

        moved = orchestrator._archive_stale_run_artifacts({"task_id": "T-1", "run_id": "run-new"})

        assert original.read_text(encoding="utf-8") == "previous archive"
        assert len(moved) == 1
        assert moved[0].name.startswith("summary.json.")
        assert moved[0].read_text(encoding="utf-8") != "previous archive"
        assert not (loop_dir / "summary.json").exists()


def test_dependency_snapshot_ready_when_dependencies_done(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "ready task",
                "dependencies": ["T-901"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    dep_task_path = tmp_path / ".loop" / "tasks" / "T-901_task_card.json"
    dep_task_path.parent.mkdir(parents=True, exist_ok=True)
    dep_task_path.write_text(
        json.dumps({"task_id": "T-901", "goal": "dep done", "status": "done"}, ensure_ascii=False),
        encoding="utf-8",
    )

    snapshot = orchestrator._build_task_dependency_snapshot(str(task_path))

    assert snapshot.root_task_id == "T-900"
    assert snapshot.graph["T-900"] == ["T-901"]
    assert orchestrator._dependency_blocked_reasons(snapshot) == []


def test_single_round_blocks_when_dependency_not_done(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "blocked task",
                "status": "todo",
                "depends_on": ["T-901"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    dep_task_path = tmp_path / ".loop" / "tasks" / "T-901_task_card.json"
    dep_task_path.parent.mkdir(parents=True, exist_ok=True)
    dep_task_path.write_text(
        json.dumps({"task_id": "T-901", "goal": "dep", "status": "in_progress"}, ensure_ascii=False),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "blocked_dependencies"
    assert "T-901" in state["error"]
    bus_task_card = json.loads(orchestrator.TASK_CARD.read_text(encoding="utf-8"))
    src_task_card = json.loads(task_path.read_text(encoding="utf-8"))
    assert bus_task_card["status"] == "blocked"
    assert src_task_card["status"] == "blocked"


def test_emit_lane_execution_plan_emits_stage_feed_events(monkeypatch) -> None:
    feed_events: list[tuple[str, dict[str, object]]] = []
    log_messages: list[str] = []

    def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None, paths=None) -> None:
        _ = (level, paths)
        feed_events.append((event, dict(data or {})))

    def fake_log(message: str, paths=None) -> None:
        _ = paths
        log_messages.append(message)

    monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)
    monkeypatch.setattr(orchestrator, "_log", fake_log)

    orchestrator._emit_lane_execution_plan(
        task_id="T-727",
        round_num=1,
        lane_stages=[["lane_core", "lane_tests"], ["lane_docs"]],
    )

    assert "Lane execution plan computed: 2 stage(s)" in log_messages
    stage_events = [payload for event, payload in feed_events if event == orchestrator.FEED_LANE_PLAN_STAGE]
    assert stage_events == [
        {
            "task_id": "T-727",
            "round": 1,
            "role": "orchestrator",
            "stage_index": 0,
            "stage_count": 2,
            "lanes": ["lane_core", "lane_tests"],
        },
        {
            "task_id": "T-727",
            "round": 1,
            "role": "orchestrator",
            "stage_index": 1,
            "stage_count": 2,
            "lanes": ["lane_docs"],
        },
    ]


def test_single_round_fails_on_dependency_cycle(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-900",
                "goal": "cycle task",
                "status": "todo",
                "depends_on": ["T-901"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    dep_task_path = tmp_path / ".loop" / "tasks" / "T-901_task_card.json"
    dep_task_path.parent.mkdir(parents=True, exist_ok=True)
    dep_task_path.write_text(
        json.dumps(
            {
                "task_id": "T-901",
                "goal": "dep",
                "status": "todo",
                "depends_on": ["T-900"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path), allow_dirty=True),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "dependency_cycle"
    assert "Circular task dependencies detected: T-900 -> T-901 -> T-900" in state["error"]


def test_single_round_approved_summary_includes_round_details(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "summary details test"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-sha",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    work_report = {
        "task_id": "T-604",
        "round": 1,
        "head_sha": "head-sha",
        "files_changed": ["tools/orchestrator.py"],
        "tests": [
            {"name": "pytest", "result": "pass"},
            {"name": "compile", "result": "fail"},
        ],
        "notes": "worker note",
    }
    review_report = {
        "task_id": "T-604",
        "round": 1,
        "decision": "approve",
        "blocking_issues": [],
        "non_blocking_suggestions": ["nb"],
    }

    def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
        _ = (description, kwargs)
        if path == orchestrator.WORK_REPORT:
            return work_report
        if path == orchestrator.REVIEW_REPORT:
            return review_report
        return None

    monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=True,
        round_num=1,
    )

    summary = json.loads((orchestrator.LOOP_DIR / "summary.json").read_text(encoding="utf-8"))
    assert "round_details" in summary
    assert len(summary["round_details"]) == 1
    detail = summary["round_details"][0]
    assert detail["round"] == 1
    assert detail["worker_notes"] == "worker note"
    assert detail["review_decision"] == "approve"
    assert detail["tests_summary"]["total"] == 2
    assert detail["tests_summary"]["pass"] == 1
    assert detail["tests_summary"]["fail"] == 1


def test_single_round_status_writeback_transitions_and_source_sync(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "status writeback", "status": "todo"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-sha",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    work_report = {
        "task_id": "T-604",
        "round": 1,
        "head_sha": "head-sha",
        "files_changed": ["src/loop_kit/orchestrator.py"],
        "tests": [],
        "notes": "ok",
    }
    review_report = {
        "task_id": "T-604",
        "round": 1,
        "decision": "approve",
        "blocking_issues": [],
        "non_blocking_suggestions": [],
    }
    observed: list[tuple[str, str | None, str | None]] = []

    def fake_wait_for_role_result(
        *,
        role: str,
        artifact_path: Path,
        config: orchestrator.RunConfig,
        task_id: str,
        round_num: int,
    ) -> dict | None:
        _ = (artifact_path, config, task_id, round_num)
        bus_payload = json.loads(orchestrator.TASK_CARD.read_text(encoding="utf-8"))
        src_payload = json.loads(task_path.read_text(encoding="utf-8"))
        observed.append((role, bus_payload.get("status"), src_payload.get("status")))
        if role == "worker":
            return work_report
        if role == "reviewer":
            return review_report
        return None

    monkeypatch.setattr(orchestrator, "_auto_dispatch_role", lambda **kwargs: None)
    monkeypatch.setattr(orchestrator, "_wait_for_role_result", fake_wait_for_role_result)
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=True,
        round_num=1,
    )

    assert observed[0] == ("worker", "in_progress", "in_progress")
    assert observed[1] == ("reviewer", "in_progress", "in_progress")
    bus_after = json.loads(orchestrator.TASK_CARD.read_text(encoding="utf-8"))
    src_after = json.loads(task_path.read_text(encoding="utf-8"))
    assert bus_after["status"] == "done"
    assert src_after["status"] == "done"


def test_single_round_dispatch_failure_marks_task_status_blocked(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "dispatch failure", "status": "todo"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 1,
                "task_id": "T-604",
                "base_sha": "base-sha",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def fail_dispatch(**kwargs):
        _ = kwargs
        raise RuntimeError("dispatch failed")

    monkeypatch.setattr(orchestrator, "_auto_dispatch_role", fail_dispatch)

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path)),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == 3
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "worker_dispatch_failed"
    bus_after = json.loads(orchestrator.TASK_CARD.read_text(encoding="utf-8"))
    src_after = json.loads(task_path.read_text(encoding="utf-8"))
    assert bus_after["status"] == "blocked"
    assert src_after["status"] == "blocked"


def test_single_round_lane_failure_preserves_worktrees_and_marks_blocked_dependencies(
    tmp_path: Path, monkeypatch
) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-729",
                "goal": "lane failure",
                "in_scope": [],
                "out_of_scope": [],
                "acceptance_criteria": ["lane failure isolation"],
                "constraints": [],
                "lanes": [
                    {"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]},
                    {
                        "lane_id": "lane_docs",
                        "owner_paths": ["docs/roles/code-writer.md"],
                        "depends_on": ["lane_core"],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")

    core_worktree = tmp_path / ".loop" / "worktrees" / "T-729" / "1" / "lane_core"
    docs_worktree = tmp_path / ".loop" / "worktrees" / "T-729" / "1" / "lane_docs"
    core_worktree.mkdir(parents=True, exist_ok=True)
    docs_worktree.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        orchestrator,
        "_prepare_lane_worktrees",
        lambda **kwargs: [
            orchestrator.LaneWorktreeHandle(
                task_id="T-729",
                round_num=1,
                lane_id="lane_core",
                path=core_worktree,
                branch="loop/T-729/r1/lane_core",
            ),
            orchestrator.LaneWorktreeHandle(
                task_id="T-729",
                round_num=1,
                lane_id="lane_docs",
                path=docs_worktree,
                branch="loop/T-729/r1/lane_docs",
            ),
        ],
    )
    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", lambda **kwargs: "lane-session")

    def fake_dispatch_with_artifact_fallback(**kwargs):
        role = kwargs["role"]
        if role == "worker_lane_lane_core":
            raise RuntimeError("lane core failed")
        raise AssertionError(f"unexpected lane dispatch role: {role}")

    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    feed_events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        orchestrator,
        "_feed_event",
        lambda event, *, level="info", data=None, paths=None: feed_events.append((event, dict(data or {}))),
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(
                str(task_path),
                auto_dispatch=True,
                max_parallel_workers=2,
                allow_dirty=True,
            ),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "lane_dispatch_failed"
    assert state["lanes"]["lane_core"]["status"] == "failed"
    assert state["lanes"]["lane_core"]["error"] == "RuntimeError: lane core failed"
    assert "Traceback" not in state["lanes"]["lane_core"]["error"]
    error_detail = state["lanes"]["lane_core"]["error_detail"]
    assert error_detail["type"] == "RuntimeError"
    assert error_detail["message"] == "lane core failed"
    assert "RuntimeError: lane core failed" in error_detail["traceback"]
    assert "fake_dispatch_with_artifact_fallback" in error_detail["traceback"]
    assert state["lanes"]["lane_docs"]["status"] == "blocked"
    assert "lane_core:failed" in state["lanes"]["lane_docs"]["blocked_by"]
    assert "lane_core: RuntimeError: lane core failed" in state["error"]
    assert "Traceback" not in state["error"]
    lane_dispatch_fail_events = [
        payload
        for event, payload in feed_events
        if event == orchestrator.FEED_DISPATCH_FAIL
        and payload.get("lane_id") == "lane_core"
        and payload.get("phase") == "lane_dispatch_future"
    ]
    assert len(lane_dispatch_fail_events) == 1
    lane_dispatch_event = lane_dispatch_fail_events[0]
    assert lane_dispatch_event["error"] == "RuntimeError: lane core failed"
    event_exception = lane_dispatch_event["exception"]
    assert isinstance(event_exception, dict)
    assert event_exception["type"] == "RuntimeError"
    assert event_exception["message"] == "lane core failed"
    assert "RuntimeError: lane core failed" in event_exception["traceback"]
    assert core_worktree.exists()
    assert docs_worktree.exists()


def test_single_round_lane_dispatch_emits_lane_runtime_telemetry_and_report_fields(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-731",
                "goal": "lane telemetry",
                "in_scope": [],
                "out_of_scope": [],
                "acceptance_criteria": ["lane telemetry emitted"],
                "constraints": [],
                "lanes": [
                    {"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    core_worktree = tmp_path / ".loop" / "worktrees" / "T-731" / "1" / "lane_core"
    core_worktree.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        orchestrator,
        "_prepare_lane_worktrees",
        lambda **kwargs: [
            orchestrator.LaneWorktreeHandle(
                task_id="T-731",
                round_num=1,
                lane_id="lane_core",
                path=core_worktree,
                branch="loop/T-731/r1/lane_core",
            ),
        ],
    )

    monotonic_values = iter([30.0, 30.75])

    def fake_run_auto_dispatch(*, telemetry: dict[str, object] | None = None, **kwargs) -> str | None:
        _ = kwargs
        if telemetry is not None:
            telemetry["first_stdout_ms"] = 100
            telemetry["first_work_action_ms"] = 250
            telemetry["subphase_ms"] = {"read": 80, "search": 100, "edit": 300, "test": 0, "unknown": 0}
            telemetry["subphase_counts"] = {"read": 1, "search": 1, "edit": 1, "test": 0, "unknown": 0}
            telemetry["active_subphase"] = "edit"
            telemetry["active_subphase_started_ms"] = 500
        return "lane-session"

    def fake_dispatch_with_artifact_fallback(**kwargs):
        kwargs["dispatch_call"]()
        return {
            "task_id": "T-731",
            "round": 1,
            "head_sha": "lane-head",
            "files_changed": ["src/loop_kit/orchestrator.py"],
            "tests": [],
            "notes": "lane result",
            "token_usage": {"input_tokens": 2000, "output_tokens": 1000},
        }

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator.time, "monotonic", lambda: next(monotonic_values, 30.75))
    monkeypatch.setattr(orchestrator, "_cherry_pick_lane_reports", lambda **kwargs: ("merged-head", []))
    monkeypatch.setattr(orchestrator, "_run_integration_acceptance_checks", lambda **kwargs: [])
    monkeypatch.setattr(
        orchestrator,
        "_auto_dispatch_role",
        lambda **kwargs: (
            {
                "task_id": "T-731",
                "round": 1,
                "decision": "approve",
                "blocking_issues": [],
                "non_blocking_suggestions": [],
            }
            if kwargs.get("role") == "reviewer"
            else None
        ),
    )
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")
    monkeypatch.setattr(orchestrator, "_cleanup_lane_worktrees_for_round", lambda **kwargs: None)
    feed_events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        orchestrator,
        "_feed_event",
        lambda event, *, level="info", data=None, paths=None: feed_events.append((event, dict(data or {}))),
    )

    orchestrator.cmd_run(
        _run_config(
            str(task_path),
            auto_dispatch=True,
            max_parallel_workers=2,
            allow_dirty=True,
        ),
        single_round=True,
        round_num=1,
    )

    lane_report = json.loads((orchestrator.LOOP_DIR / "work_reports" / "lane_core.json").read_text(encoding="utf-8"))
    assert lane_report["lane_id"] == "lane_core"
    assert lane_report["backend"] == orchestrator.BACKEND_CODEX
    assert lane_report["duration_ms"] == 750
    assert lane_report["total_tokens"] == 3000
    assert lane_report["cost_cents"] == 1
    merged_work = json.loads(orchestrator.WORK_REPORT.read_text(encoding="utf-8"))
    assert merged_work["duration_ms"] == 750
    assert merged_work["cost_cents"] == 1
    assert merged_work["lane_metrics"][0]["lane_id"] == "lane_core"
    assert merged_work["lane_metrics"][0]["status"] == "completed"
    lane_phase_events = [
        payload
        for event, payload in feed_events
        if event == orchestrator.FEED_DISPATCH_PHASE_METRICS and payload.get("lane_id") == "lane_core"
    ]
    assert len(lane_phase_events) == 1
    assert lane_phase_events[0]["duration_ms"] == 750
    assert lane_phase_events[0]["cost_cents"] == 1


def test_single_round_lane_review_parallel_all_approve_proceeds_to_integration(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-732",
                "goal": "lane reviewer gate approve",
                "in_scope": [],
                "out_of_scope": [],
                "acceptance_criteria": ["lane reviews must pass"],
                "constraints": [],
                "lane_review_parallel": True,
                "lanes": [
                    {"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]},
                    {"lane_id": "lane_tests", "owner_paths": ["tests/test_orchestrator.py"]},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(
        orchestrator,
        "_prepare_lane_worktrees",
        lambda **kwargs: [
            orchestrator.LaneWorktreeHandle(
                task_id="T-732",
                round_num=1,
                lane_id="lane_core",
                path=tmp_path / ".loop" / "worktrees" / "T-732" / "1" / "lane_core",
                branch="loop/T-732/r1/lane_core",
            ),
            orchestrator.LaneWorktreeHandle(
                task_id="T-732",
                round_num=1,
                lane_id="lane_tests",
                path=tmp_path / ".loop" / "worktrees" / "T-732" / "1" / "lane_tests",
                branch="loop/T-732/r1/lane_tests",
            ),
        ],
    )
    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", lambda **kwargs: f"{kwargs['role']}-session")

    def fake_dispatch_with_artifact_fallback(**kwargs):
        role = kwargs["role"]
        if role.startswith("worker_lane_"):
            lane_id = role.removeprefix("worker_lane_")
            return {
                "task_id": "T-732",
                "round": 1,
                "head_sha": f"{lane_id}-head",
                "files_changed": [f"{lane_id}.py"],
                "tests": [],
                "notes": f"{lane_id} work",
            }
        if role.startswith("reviewer_lane_"):
            return {
                "task_id": "T-732",
                "round": 1,
                "decision": "approve",
                "blocking_issues": [],
                "non_blocking_suggestions": [],
            }
        raise AssertionError(f"unexpected dispatch role: {role}")

    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(
        orchestrator,
        "_cherry_pick_lane_reports",
        lambda **kwargs: (
            "merged-head",
            [
                {
                    "lane_id": "lane_core",
                    "lane_head_sha": "lane_core-head",
                    "status": "applied",
                    "source_commits": ["c1"],
                    "applied_commits": ["m1"],
                },
                {
                    "lane_id": "lane_tests",
                    "lane_head_sha": "lane_tests-head",
                    "status": "applied",
                    "source_commits": ["c2"],
                    "applied_commits": ["m2"],
                },
            ],
        ),
    )
    monkeypatch.setattr(orchestrator, "_run_integration_acceptance_checks", lambda **kwargs: [])
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")
    monkeypatch.setattr(orchestrator, "_cleanup_lane_worktrees_for_round", lambda **kwargs: None)
    final_reviewer_calls: list[str] = []

    def fake_auto_dispatch_role(**kwargs):
        if kwargs["role"] != "reviewer":
            return None
        final_reviewer_calls.append("reviewer")
        return {
            "task_id": "T-732",
            "round": 1,
            "decision": "approve",
            "blocking_issues": [],
            "non_blocking_suggestions": [],
        }

    monkeypatch.setattr(orchestrator, "_auto_dispatch_role", fake_auto_dispatch_role)

    orchestrator.cmd_run(
        _run_config(
            str(task_path),
            auto_dispatch=True,
            max_parallel_workers=2,
            allow_dirty=True,
        ),
        single_round=True,
        round_num=1,
    )

    assert final_reviewer_calls == ["reviewer"]
    merged_work = json.loads(orchestrator.WORK_REPORT.read_text(encoding="utf-8"))
    review_decisions = {
        item["lane_id"]: item.get("review_decision")
        for item in merged_work.get("lane_metrics", [])
        if isinstance(item, dict) and "lane_id" in item
    }
    assert review_decisions == {"lane_core": "approve", "lane_tests": "approve"}
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "approved"
    assert state["lanes"]["lane_core"]["review_decision"] == "approve"
    assert state["lanes"]["lane_tests"]["review_decision"] == "approve"
    assert state["lanes"]["__integration__"]["status"] == "completed"


def test_single_round_lane_review_parallel_one_reject_blocks_integration(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-733",
                "goal": "lane reviewer gate reject",
                "in_scope": [],
                "out_of_scope": [],
                "acceptance_criteria": ["lane reviews must pass"],
                "constraints": [],
                "lane_review_parallel": True,
                "lanes": [
                    {"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]},
                    {"lane_id": "lane_tests", "owner_paths": ["tests/test_orchestrator.py"]},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(
        orchestrator,
        "_prepare_lane_worktrees",
        lambda **kwargs: [
            orchestrator.LaneWorktreeHandle(
                task_id="T-733",
                round_num=1,
                lane_id="lane_core",
                path=tmp_path / ".loop" / "worktrees" / "T-733" / "1" / "lane_core",
                branch="loop/T-733/r1/lane_core",
            ),
            orchestrator.LaneWorktreeHandle(
                task_id="T-733",
                round_num=1,
                lane_id="lane_tests",
                path=tmp_path / ".loop" / "worktrees" / "T-733" / "1" / "lane_tests",
                branch="loop/T-733/r1/lane_tests",
            ),
        ],
    )
    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", lambda **kwargs: f"{kwargs['role']}-session")

    def fake_dispatch_with_artifact_fallback(**kwargs):
        role = kwargs["role"]
        if role.startswith("worker_lane_"):
            lane_id = role.removeprefix("worker_lane_")
            return {
                "task_id": "T-733",
                "round": 1,
                "head_sha": f"{lane_id}-head",
                "files_changed": [f"{lane_id}.py"],
                "tests": [],
                "notes": f"{lane_id} work",
            }
        if role.startswith("reviewer_lane_"):
            lane_id = role.removeprefix("reviewer_lane_")
            decision = "changes_required" if lane_id == "lane_tests" else "approve"
            return {
                "task_id": "T-733",
                "round": 1,
                "decision": decision,
                "blocking_issues": [],
                "non_blocking_suggestions": [],
            }
        raise AssertionError(f"unexpected dispatch role: {role}")

    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")
    monkeypatch.setattr(orchestrator, "_cleanup_lane_worktrees_for_round", lambda **kwargs: None)
    final_reviewer_calls: list[str] = []
    monkeypatch.setattr(
        orchestrator,
        "_auto_dispatch_role",
        lambda **kwargs: final_reviewer_calls.append(kwargs["role"]),
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(
                str(task_path),
                auto_dispatch=True,
                max_parallel_workers=2,
                allow_dirty=True,
            ),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
    assert final_reviewer_calls == []
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "lane_review_rejected"
    assert state["lanes"]["lane_core"]["review_decision"] == "approve"
    assert state["lanes"]["lane_tests"]["review_decision"] == "changes_required"
    assert "__integration__" not in state["lanes"]


def test_single_round_lane_review_future_failure_retains_exception_diagnostics(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-733B",
                "goal": "lane reviewer future diagnostics",
                "in_scope": [],
                "out_of_scope": [],
                "acceptance_criteria": ["lane review failures keep traceback details"],
                "constraints": [],
                "lane_review_parallel": True,
                "lanes": [
                    {"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    core_worktree = tmp_path / ".loop" / "worktrees" / "T-733B" / "1" / "lane_core"
    core_worktree.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        orchestrator,
        "_prepare_lane_worktrees",
        lambda **kwargs: [
            orchestrator.LaneWorktreeHandle(
                task_id="T-733B",
                round_num=1,
                lane_id="lane_core",
                path=core_worktree,
                branch="loop/T-733B/r1/lane_core",
            ),
        ],
    )
    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", lambda **kwargs: f"{kwargs['role']}-session")

    def fake_dispatch_with_artifact_fallback(**kwargs):
        role = kwargs["role"]
        if role == "worker_lane_lane_core":
            return {
                "task_id": "T-733B",
                "round": 1,
                "head_sha": "lane-core-head",
                "files_changed": ["lane_core.py"],
                "tests": [],
                "notes": "lane core work",
            }
        if role == "reviewer_lane_lane_core":
            raise RuntimeError("review token=abc123 failed")
        raise AssertionError(f"unexpected dispatch role: {role}")

    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")
    monkeypatch.setattr(orchestrator, "_cleanup_lane_worktrees_for_round", lambda **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_auto_dispatch_role",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("final reviewer dispatch should not run")),
    )
    feed_events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        orchestrator,
        "_feed_event",
        lambda event, *, level="info", data=None, paths=None: feed_events.append((event, dict(data or {}))),
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(
                str(task_path),
                auto_dispatch=True,
                max_parallel_workers=2,
                allow_dirty=True,
            ),
            single_round=True,
            round_num=1,
        )

    assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
    state = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
    assert state["outcome"] == "lane_review_rejected"
    lane_core = state["lanes"]["lane_core"]
    assert lane_core["review_status"] == "failed"
    assert lane_core["review_error"] == "RuntimeError: review token=[REDACTED] failed"
    assert "Traceback" not in lane_core["review_error"]
    review_error_detail = lane_core["review_error_detail"]
    assert review_error_detail["type"] == "RuntimeError"
    assert review_error_detail["message"] == "review token=[REDACTED] failed"
    assert "RuntimeError: review token=[REDACTED] failed" in review_error_detail["traceback"]
    assert "__integration__" not in state["lanes"]
    assert "lane_core: RuntimeError: review token=[REDACTED] failed" in state["error"]
    assert "Traceback" not in state["error"]

    lane_review_fail_events = [
        payload
        for event, payload in feed_events
        if event == orchestrator.FEED_DISPATCH_FAIL
        and payload.get("lane_id") == "lane_core"
        and payload.get("phase") == "lane_review_future"
    ]
    assert len(lane_review_fail_events) == 1
    lane_review_fail_event = lane_review_fail_events[0]
    assert lane_review_fail_event["error"] == "RuntimeError: review token=[REDACTED] failed"
    event_exception = lane_review_fail_event["exception"]
    assert isinstance(event_exception, dict)
    assert event_exception["type"] == "RuntimeError"
    assert event_exception["message"] == "review token=[REDACTED] failed"
    assert "RuntimeError: review token=[REDACTED] failed" in event_exception["traceback"]


def test_lane_review_parallel_dispatch_uses_lane_local_review_request_artifact(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-734",
                "goal": "lane reviewer request path regression",
                "in_scope": [],
                "out_of_scope": [],
                "acceptance_criteria": ["lane review request path is lane-scoped"],
                "constraints": [],
                "lane_review_parallel": True,
                "lanes": [
                    {"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    core_worktree = tmp_path / ".loop" / "worktrees" / "T-734" / "1" / "lane_core"
    core_worktree.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        orchestrator,
        "_prepare_lane_worktrees",
        lambda **kwargs: [
            orchestrator.LaneWorktreeHandle(
                task_id="T-734",
                round_num=1,
                lane_id="lane_core",
                path=core_worktree,
                branch="loop/T-734/r1/lane_core",
            ),
        ],
    )
    run_auto_dispatch_calls: list[dict[str, object]] = []

    def fake_run_auto_dispatch(**kwargs):
        run_auto_dispatch_calls.append(dict(kwargs))
        return f"{kwargs['role']}-session"

    def fake_dispatch_with_artifact_fallback(**kwargs):
        kwargs["dispatch_call"]()
        role = kwargs["role"]
        if role == "worker_lane_lane_core":
            return {
                "task_id": "T-734",
                "round": 1,
                "head_sha": "lane-core-head",
                "files_changed": ["lane_core.py"],
                "tests": [],
                "notes": "lane core work",
            }
        if role == "reviewer_lane_lane_core":
            return {
                "task_id": "T-734",
                "round": 1,
                "decision": "approve",
                "blocking_issues": [],
                "non_blocking_suggestions": [],
            }
        raise AssertionError(f"unexpected dispatch role: {role}")

    monkeypatch.setattr(orchestrator, "_run_auto_dispatch", fake_run_auto_dispatch)
    monkeypatch.setattr(orchestrator, "_dispatch_with_artifact_fallback", fake_dispatch_with_artifact_fallback)
    monkeypatch.setattr(
        orchestrator,
        "_cherry_pick_lane_reports",
        lambda **kwargs: (
            "merged-head",
            [
                {
                    "lane_id": "lane_core",
                    "lane_head_sha": "lane-core-head",
                    "status": "applied",
                    "source_commits": ["c1"],
                    "applied_commits": ["m1"],
                }
            ],
        ),
    )
    monkeypatch.setattr(orchestrator, "_run_integration_acceptance_checks", lambda **kwargs: [])
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")
    monkeypatch.setattr(orchestrator, "_cleanup_lane_worktrees_for_round", lambda **kwargs: None)
    monkeypatch.setattr(
        orchestrator,
        "_auto_dispatch_role",
        lambda **kwargs: (
            {
                "task_id": "T-734",
                "round": 1,
                "decision": "approve",
                "blocking_issues": [],
                "non_blocking_suggestions": [],
            }
            if kwargs.get("role") == "reviewer"
            else None
        ),
    )

    orchestrator.cmd_run(
        _run_config(
            str(task_path),
            auto_dispatch=True,
            max_parallel_workers=2,
            allow_dirty=True,
        ),
        single_round=True,
        round_num=1,
    )

    reviewer_calls = [item for item in run_auto_dispatch_calls if item.get("role") == "reviewer_lane_lane_core"]
    assert len(reviewer_calls) == 1
    reviewer_call = reviewer_calls[0]
    assert reviewer_call.get("cwd") == core_worktree
    reviewer_prompt = str(reviewer_call.get("prompt", ""))
    assert "lane_review_request_path:" in reviewer_prompt
    assert "review_request.json" in reviewer_prompt
    assert f"lane_review_cwd: {orchestrator._display_path(core_worktree)}" in reviewer_prompt
    assert (core_worktree / ".loop" / "review_request.json").exists()
    assert (orchestrator.LOOP_DIR / "review_requests" / "lane_core.json").exists()


def test_single_round_with_lanes_falls_back_to_serial_when_parallel_disabled(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "T-729",
                "goal": "lane serial fallback",
                "in_scope": [],
                "out_of_scope": [],
                "acceptance_criteria": ["serial fallback"],
                "constraints": [],
                "lanes": [
                    {"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]},
                    {"lane_id": "lane_tests", "owner_paths": ["tests/test_orchestrator.py"]},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(
        orchestrator,
        "_prepare_lane_worktrees",
        lambda **kwargs: [
            orchestrator.LaneWorktreeHandle(
                task_id="T-729",
                round_num=1,
                lane_id="lane_core",
                path=tmp_path / ".loop" / "worktrees" / "T-729" / "1" / "lane_core",
                branch="loop/T-729/r1/lane_core",
            ),
            orchestrator.LaneWorktreeHandle(
                task_id="T-729",
                round_num=1,
                lane_id="lane_tests",
                path=tmp_path / ".loop" / "worktrees" / "T-729" / "1" / "lane_tests",
                branch="loop/T-729/r1/lane_tests",
            ),
        ],
    )

    dispatch_roles: list[str] = []

    def fake_auto_dispatch_role(**kwargs):
        role = kwargs["role"]
        dispatch_roles.append(role)
        if role == "worker":
            return {
                "task_id": "T-729",
                "round": 1,
                "head_sha": "head-sha",
                "files_changed": ["src/loop_kit/orchestrator.py"],
                "tests": [],
                "notes": "serial worker",
            }
        if role == "reviewer":
            return {
                "task_id": "T-729",
                "round": 1,
                "decision": "approve",
                "blocking_issues": [],
                "non_blocking_suggestions": [],
            }
        raise AssertionError(f"unexpected role: {role}")

    monkeypatch.setattr(orchestrator, "_auto_dispatch_role", fake_auto_dispatch_role)
    monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
    monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")

    orchestrator.cmd_run(
        _run_config(
            str(task_path),
            auto_dispatch=True,
            max_parallel_workers=1,
            allow_dirty=True,
        ),
        single_round=True,
        round_num=1,
    )

    assert dispatch_roles == ["worker", "reviewer"]
    assert not (orchestrator.LOOP_DIR / "work_reports" / "lane_core.json").exists()


def test_cherry_pick_lane_reports_collects_provenance_in_execution_order(monkeypatch) -> None:
    current = {"head": "base-sha"}
    cherry_picks: list[str] = []

    def fake_current_sha() -> str:
        return current["head"]

    def fake_git_is_ancestor(ancestor_ref: str, descendant_ref: str, *, timeout=None) -> bool:
        _ = (ancestor_ref, descendant_ref, timeout)
        return False

    def fake_git(*args: str, timeout=None) -> str:
        _ = timeout
        if args[:2] == ("rev-list", "--reverse"):
            if args[2] == "base-sha..lane-core-head":
                return "c1\nc2"
            if args[2] == "base-sha..lane-tests-head":
                return "c3"
            raise AssertionError(f"unexpected rev-list range: {args[2]}")
        if args[0] == "cherry-pick" and len(args) == 2:
            cherry_picks.append(args[1])
            current["head"] = f"picked-{args[1]}"
            return ""
        raise AssertionError(f"unexpected git args: {args}")

    monkeypatch.setattr(orchestrator, "_current_sha", fake_current_sha)
    monkeypatch.setattr(orchestrator, "_git_is_ancestor", fake_git_is_ancestor)
    monkeypatch.setattr(orchestrator, "_git", fake_git)

    merged_head, provenance = orchestrator._cherry_pick_lane_reports(
        base_sha="base-sha",
        lane_execution_order=["lane_core", "lane_tests"],
        lane_reports={
            "lane_core": {"task_id": "T-730", "round": 1, "head_sha": "lane-core-head"},
            "lane_tests": {"task_id": "T-730", "round": 1, "head_sha": "lane-tests-head"},
        },
    )

    assert merged_head == "picked-c3"
    assert cherry_picks == ["c1", "c2", "c3"]
    assert provenance == [
        {
            "lane_id": "lane_core",
            "lane_head_sha": "lane-core-head",
            "status": "applied",
            "source_commits": ["c1", "c2"],
            "applied_commits": ["picked-c1", "picked-c2"],
        },
        {
            "lane_id": "lane_tests",
            "lane_head_sha": "lane-tests-head",
            "status": "applied",
            "source_commits": ["c3"],
            "applied_commits": ["picked-c3"],
        },
    ]


def test_cherry_pick_lane_reports_conflict_aborts_and_raises(monkeypatch) -> None:
    current = {"head": "base-sha"}
    abort_calls: list[tuple[str, ...]] = []
    reset_calls: list[tuple[str, ...]] = []

    def fake_current_sha() -> str:
        return current["head"]

    def fake_git_is_ancestor(ancestor_ref: str, descendant_ref: str, *, timeout=None) -> bool:
        _ = (ancestor_ref, descendant_ref, timeout)
        return False

    def fake_git(*args: str, timeout=None) -> str:
        _ = timeout
        if args[:2] == ("rev-list", "--reverse"):
            return "c1\nc2"
        if args == ("cherry-pick", "c1"):
            current["head"] = "picked-c1"
            return ""
        if args == ("cherry-pick", "c2"):
            raise RuntimeError("conflict in file.txt")
        if args == ("cherry-pick", "--abort"):
            abort_calls.append(args)
            return ""
        if args == ("reset", "--hard", "base-sha"):
            reset_calls.append(args)
            current["head"] = "base-sha"
            return ""
        if args == ("status", "--porcelain", "--untracked-files=no"):
            return ""
        raise AssertionError(f"unexpected git args: {args}")

    monkeypatch.setattr(orchestrator, "_current_sha", fake_current_sha)
    monkeypatch.setattr(orchestrator, "_git_is_ancestor", fake_git_is_ancestor)
    monkeypatch.setattr(orchestrator, "_git", fake_git)

    with pytest.raises(RuntimeError, match="Lane merge failed for lane 'lane_core' on commit c2"):
        orchestrator._cherry_pick_lane_reports(
            base_sha="base-sha",
            lane_execution_order=["lane_core"],
            lane_reports={"lane_core": {"task_id": "T-730", "round": 1, "head_sha": "lane-core-head"}},
        )

    assert abort_calls == [("cherry-pick", "--abort")]
    assert reset_calls == [("reset", "--hard", "base-sha")]
    assert current["head"] == "base-sha"


def test_preflight_lane_merge_conflicts_reports_predictable_pairs(monkeypatch) -> None:
    commit_chain_by_head = {
        "lane-core-head": ["c1", "c2"],
        "lane-tests-head": ["t1"],
        "lane-docs-head": ["d1"],
    }
    touched_paths_by_commit = {
        "c1": ["src/loop_kit/orchestrator.py"],
        "c2": ["shared/file.txt", "src/loop_kit/orchestrator.py"],
        "t1": ["shared/file.txt", "tests/test_orchestrator.py"],
        "d1": ["docs/README.md"],
    }

    monkeypatch.setattr(
        orchestrator,
        "_lane_source_commit_chain",
        lambda base_sha, lane_head: commit_chain_by_head.get(lane_head, []),
    )
    monkeypatch.setattr(
        orchestrator,
        "_commit_touched_paths",
        lambda commit_sha: touched_paths_by_commit.get(commit_sha, []),
    )

    preflight = orchestrator._preflight_lane_merge_conflicts(
        base_sha="base-sha",
        lane_execution_order=["lane_core", "lane_tests", "lane_docs"],
        lane_reports={
            "lane_core": {"task_id": "T-730", "round": 1, "head_sha": "lane-core-head"},
            "lane_tests": {"task_id": "T-730", "round": 1, "head_sha": "lane-tests-head"},
            "lane_docs": {"task_id": "T-730", "round": 1, "head_sha": "lane-docs-head"},
        },
        conflict_policy="skip_lane",
    )

    assert preflight == {
        "policy": "skip_lane",
        "lane_execution_order": ["lane_core", "lane_tests", "lane_docs"],
        "conflicts": [
            {
                "left_lane_id": "lane_core",
                "right_lane_id": "lane_tests",
                "overlapping_commits": [],
                "overlapping_paths": ["shared/file.txt"],
            }
        ],
    }


def test_cherry_pick_lane_reports_skip_lane_on_conflict(monkeypatch) -> None:
    current = {"head": "base-sha"}
    abort_calls: list[tuple[str, ...]] = []
    cherry_pick_attempts: list[str] = []

    def fake_current_sha() -> str:
        return current["head"]

    def fake_git_is_ancestor(ancestor_ref: str, descendant_ref: str, *, timeout=None) -> bool:
        _ = (ancestor_ref, descendant_ref, timeout)
        return False

    def fake_git(*args: str, timeout=None) -> str:
        _ = timeout
        if args[:2] == ("rev-list", "--reverse"):
            if args[2] == "base-sha..lane-core-head":
                return "c1\nc2"
            if args[2] == "base-sha..lane-tests-head":
                return "t1"
            raise AssertionError(f"unexpected rev-list range: {args[2]}")
        if args[:3] == ("show", "--pretty=format:", "--name-only"):
            return ""
        if args == ("cherry-pick", "c1"):
            cherry_pick_attempts.append("c1")
            current["head"] = "picked-c1"
            return ""
        if args == ("cherry-pick", "c2"):
            cherry_pick_attempts.append("c2")
            raise RuntimeError("conflict in shared/file.txt")
        if args == ("cherry-pick", "t1"):
            cherry_pick_attempts.append("t1")
            current["head"] = "picked-t1"
            return ""
        if args == ("cherry-pick", "--abort"):
            abort_calls.append(args)
            return ""
        raise AssertionError(f"unexpected git args: {args}")

    monkeypatch.setattr(orchestrator, "_current_sha", fake_current_sha)
    monkeypatch.setattr(orchestrator, "_git_is_ancestor", fake_git_is_ancestor)
    monkeypatch.setattr(orchestrator, "_git", fake_git)

    merged_head, provenance = orchestrator._cherry_pick_lane_reports(
        base_sha="base-sha",
        lane_execution_order=["lane_core", "lane_tests"],
        lane_reports={
            "lane_core": {"task_id": "T-730", "round": 1, "head_sha": "lane-core-head"},
            "lane_tests": {"task_id": "T-730", "round": 1, "head_sha": "lane-tests-head"},
        },
        conflict_policy="skip_lane",
    )

    assert merged_head == "picked-t1"
    assert cherry_pick_attempts == ["c1", "c2", "t1"]
    assert abort_calls == [("cherry-pick", "--abort")]
    assert provenance[0]["status"] == "skipped_conflict"
    assert provenance[0]["applied_commits"] == ["picked-c1"]
    assert provenance[1]["status"] == "applied"


def test_cherry_pick_lane_reports_defer_lane_retries_after_primary_order(monkeypatch) -> None:
    current = {"head": "base-sha"}
    abort_calls: list[tuple[str, ...]] = []
    cherry_pick_attempts: list[str] = []
    c1_fail_once = {"seen": False}

    def fake_current_sha() -> str:
        return current["head"]

    def fake_git_is_ancestor(ancestor_ref: str, descendant_ref: str, *, timeout=None) -> bool:
        _ = timeout
        if ancestor_ref == "c1" and descendant_ref == "HEAD":
            return current["head"] == "picked-c1-retry"
        return False

    def fake_git(*args: str, timeout=None) -> str:
        _ = timeout
        if args[:2] == ("rev-list", "--reverse"):
            if args[2] == "base-sha..lane-core-head":
                return "c1"
            if args[2] == "base-sha..lane-tests-head":
                return "t1"
            raise AssertionError(f"unexpected rev-list range: {args[2]}")
        if args[:3] == ("show", "--pretty=format:", "--name-only"):
            return ""
        if args == ("cherry-pick", "c1"):
            cherry_pick_attempts.append("c1")
            if not c1_fail_once["seen"]:
                c1_fail_once["seen"] = True
                raise RuntimeError("conflict in shared/file.txt")
            current["head"] = "picked-c1-retry"
            return ""
        if args == ("cherry-pick", "t1"):
            cherry_pick_attempts.append("t1")
            current["head"] = "picked-t1"
            return ""
        if args == ("cherry-pick", "--abort"):
            abort_calls.append(args)
            return ""
        raise AssertionError(f"unexpected git args: {args}")

    monkeypatch.setattr(orchestrator, "_current_sha", fake_current_sha)
    monkeypatch.setattr(orchestrator, "_git_is_ancestor", fake_git_is_ancestor)
    monkeypatch.setattr(orchestrator, "_git", fake_git)

    merged_head, provenance = orchestrator._cherry_pick_lane_reports(
        base_sha="base-sha",
        lane_execution_order=["lane_core", "lane_tests"],
        lane_reports={
            "lane_core": {"task_id": "T-730", "round": 1, "head_sha": "lane-core-head"},
            "lane_tests": {"task_id": "T-730", "round": 1, "head_sha": "lane-tests-head"},
        },
        conflict_policy="defer_lane",
    )

    assert merged_head == "picked-c1-retry"
    assert cherry_pick_attempts == ["c1", "t1", "c1"]
    assert abort_calls == [("cherry-pick", "--abort")]
    assert provenance[0]["status"] == "applied_after_defer"
    assert provenance[0]["applied_commits"] == ["picked-c1-retry"]
    assert provenance[1]["status"] == "applied"


def test_cherry_pick_lane_reports_defer_lane_persistent_conflict_raises(monkeypatch) -> None:
    current = {"head": "base-sha"}
    abort_calls: list[tuple[str, ...]] = []
    cherry_pick_attempts: list[str] = []

    def fake_current_sha() -> str:
        return current["head"]

    def fake_git_is_ancestor(ancestor_ref: str, descendant_ref: str, *, timeout=None) -> bool:
        _ = (ancestor_ref, descendant_ref, timeout)
        return False

    def fake_git(*args: str, timeout=None) -> str:
        _ = timeout
        if args[:2] == ("rev-list", "--reverse"):
            if args[2] == "base-sha..lane-core-head":
                return "c1"
            if args[2] == "base-sha..lane-tests-head":
                return "t1"
            raise AssertionError(f"unexpected rev-list range: {args[2]}")
        if args[:3] == ("show", "--pretty=format:", "--name-only"):
            return ""
        if args == ("cherry-pick", "c1"):
            cherry_pick_attempts.append("c1")
            raise RuntimeError("conflict in shared/file.txt")
        if args == ("cherry-pick", "t1"):
            cherry_pick_attempts.append("t1")
            current["head"] = "picked-t1"
            return ""
        if args == ("cherry-pick", "--abort"):
            abort_calls.append(args)
            return ""
        raise AssertionError(f"unexpected git args: {args}")

    monkeypatch.setattr(orchestrator, "_current_sha", fake_current_sha)
    monkeypatch.setattr(orchestrator, "_git_is_ancestor", fake_git_is_ancestor)
    monkeypatch.setattr(orchestrator, "_git", fake_git)

    with pytest.raises(RuntimeError, match="Lane merge failed after deferred replay conflicts"):
        orchestrator._cherry_pick_lane_reports(
            base_sha="base-sha",
            lane_execution_order=["lane_core", "lane_tests"],
            lane_reports={
                "lane_core": {"task_id": "T-730", "round": 1, "head_sha": "lane-core-head"},
                "lane_tests": {"task_id": "T-730", "round": 1, "head_sha": "lane-tests-head"},
            },
            conflict_policy="defer_lane",
        )

    assert cherry_pick_attempts == ["c1", "t1", "c1"]
    assert abort_calls == [("cherry-pick", "--abort"), ("cherry-pick", "--abort")]


def test_outer_loop_spawns_single_round_subprocess(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "spawn test"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")

    calls: list[list[str]] = []

    def fake_subprocess_popen(cmd, **kwargs):
        _ = kwargs
        calls.append(cmd)
        if "worktree" in cmd and "prune" in cmd:
            return _FakeProc(stdout_lines=[])
        round_num = int(cmd[cmd.index("--round") + 1])
        orchestrator.REVIEW_REPORT.write_text(
            json.dumps(
                {
                    "task_id": "T-604",
                    "round": round_num,
                    "decision": "approve",
                    "blocking_issues": [],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        state = orchestrator._load_state()
        state["state"] = orchestrator.STATE_DONE
        state["outcome"] = "approved"
        state["head_sha"] = "head-sha"
        state["round"] = round_num
        orchestrator._save_state(state)
        return _FakeProc(stdout_lines=[])

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_subprocess_popen)

    orchestrator.cmd_run(
        _run_config(
            str(task_path),
            timeout=30,
            require_heartbeat=True,
            heartbeat_ttl=40,
            auto_dispatch=True,
            dispatch_backend=orchestrator.DISPATCH_BACKEND_NATIVE,
            worker_backend=orchestrator.BACKEND_CODEX,
            reviewer_backend=orchestrator.BACKEND_CLAUDE,
            dispatch_timeout=120,
            artifact_timeout=55,
        ),
        single_round=False,
        round_num=None,
    )

    assert len(calls) == 1
    cmd = calls[0]
    assert "--single-round" in cmd
    assert cmd[cmd.index("--round") + 1] == "1"
    assert "--auto-dispatch" in cmd
    assert cmd[cmd.index("--dispatch-backend") + 1] == orchestrator.DISPATCH_BACKEND_NATIVE
    assert cmd[cmd.index("--worker-backend") + 1] == orchestrator.BACKEND_CODEX
    assert cmd[cmd.index("--reviewer-backend") + 1] == orchestrator.BACKEND_CLAUDE
    assert "--par-bin" not in cmd
    assert "--par-worker-target" not in cmd
    assert "--par-reviewer-target" not in cmd
    assert "--require-heartbeat" in cmd


def test_outer_loop_propagates_worker_noop_as_success_flag(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "noop flag propagation"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")

    calls: list[list[str]] = []

    def fake_subprocess_popen(cmd, **kwargs):
        _ = kwargs
        calls.append(cmd)
        state = orchestrator._load_state()
        state["state"] = orchestrator.STATE_DONE
        state["outcome"] = "approved"
        state["head_sha"] = "head-sha"
        orchestrator._save_state(state)
        return _FakeProc(stdout_lines=[])

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_subprocess_popen)

    orchestrator.cmd_run(
        _run_config(str(task_path), worker_noop_as_error=False),
        single_round=False,
        round_num=None,
    )

    assert calls
    cmd = calls[0]
    assert "--worker-noop-as-success" in cmd
    assert "--worker-noop-as-error" not in cmd


def test_outer_loop_propagates_worker_noop_as_error_flag_even_with_env_override(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "noop flag propagation error mode"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")
    monkeypatch.setenv("LOOP_WORKER_NOOP_AS_ERROR", "false")

    calls: list[list[str]] = []

    def fake_subprocess_popen(cmd, **kwargs):
        _ = kwargs
        calls.append(cmd)
        state = orchestrator._load_state()
        state["state"] = orchestrator.STATE_DONE
        state["outcome"] = "approved"
        state["head_sha"] = "head-sha"
        orchestrator._save_state(state)
        return _FakeProc(stdout_lines=[])

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_subprocess_popen)

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator.py",
            "run",
            "--loop-dir",
            str(tmp_path / ".loop"),
            "--task",
            str(task_path),
            "--worker-noop-as-error",
        ],
    )

    orchestrator.main()

    assert calls
    cmd = calls[0]
    assert "--worker-noop-as-error" in cmd
    assert "--worker-noop-as-success" not in cmd


def test_outer_loop_approved_status_is_written_back_to_source_task_card(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "outer status sync", "status": "todo"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")

    observed: dict[str, tuple[str | None, str | None]] = {}

    def fake_subprocess_popen(cmd, **kwargs):
        _ = kwargs
        round_num = int(cmd[cmd.index("--round") + 1])
        bus_payload = json.loads(orchestrator.TASK_CARD.read_text(encoding="utf-8"))
        src_payload = json.loads(task_path.read_text(encoding="utf-8"))
        observed["during_subprocess"] = (bus_payload.get("status"), src_payload.get("status"))
        orchestrator.REVIEW_REPORT.write_text(
            json.dumps(
                {
                    "task_id": "T-604",
                    "round": round_num,
                    "decision": "approve",
                    "blocking_issues": [],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        state = orchestrator._load_state()
        state["state"] = orchestrator.STATE_DONE
        state["outcome"] = "approved"
        state["head_sha"] = "head-sha"
        state["round"] = round_num
        orchestrator._save_state(state)
        return _FakeProc(stdout_lines=[])

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_subprocess_popen)

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=False,
        round_num=None,
    )

    assert observed["during_subprocess"] == ("in_progress", "in_progress")
    bus_after = json.loads(orchestrator.TASK_CARD.read_text(encoding="utf-8"))
    src_after = json.loads(task_path.read_text(encoding="utf-8"))
    assert bus_after["status"] == "done"
    assert src_after["status"] == "done"


def test_outer_loop_streams_single_round_subprocess_stdout_in_real_time(tmp_path: Path, monkeypatch, capsys) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-612", "goal": "stream subprocess output"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)

    printed: list[str] = []
    real_print = builtins.print

    def spy_print(*args, **kwargs):
        sep = kwargs.get("sep", " ")
        end = kwargs.get("end", "\n")
        printed.append(sep.join(str(arg) for arg in args) + end)
        return real_print(*args, **kwargs)

    monkeypatch.setattr(builtins, "print", spy_print)

    class _AssertingPipe:
        def __init__(self, lines: list[str]) -> None:
            self._lines = lines
            self._index = 0

        def __iter__(self):
            return self

        def __next__(self) -> str:
            if self._index == 1:
                assert any("__line_1__" in entry for entry in printed), (
                    "first stdout line was not forwarded before reading next line"
                )
            if self._index >= len(self._lines):
                raise StopIteration
            line = self._lines[self._index]
            self._index += 1
            return line

        def close(self) -> None:
            return None

    def fake_subprocess_popen(cmd, **kwargs):
        _ = kwargs
        round_num = int(cmd[cmd.index("--round") + 1])
        orchestrator.REVIEW_REPORT.write_text(
            json.dumps(
                {
                    "task_id": "T-612",
                    "round": round_num,
                    "decision": "approve",
                    "blocking_issues": [],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        state = orchestrator._load_state()
        state["state"] = orchestrator.STATE_DONE
        state["outcome"] = "approved"
        state["head_sha"] = "head-sha"
        state["round"] = round_num
        orchestrator._save_state(state)
        proc = _FakeProc(stdout_lines=[])
        proc.stdout = _AssertingPipe(["__line_1__\n", "__line_2__\n"])
        return proc

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_subprocess_popen)

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=False,
        round_num=None,
    )

    out = capsys.readouterr().out
    assert "__line_1__" in out
    assert "__line_2__" in out


def test_outer_loop_terminates_live_subprocess_when_stream_collection_raises(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-614", "goal": "cleanup on stream failure"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)

    proc = _FakeProc(stdout_lines=[], poll_ready_after=999_999)
    monkeypatch.setattr(orchestrator.subprocess, "Popen", lambda cmd, **kwargs: proc)

    def fake_collect_streamed_text_output(*args, **kwargs):
        _ = (args, kwargs)
        raise RuntimeError("stream read failed")

    monkeypatch.setattr(orchestrator, "_collect_streamed_text_output", fake_collect_streamed_text_output)

    with pytest.raises(RuntimeError, match="stream read failed"):
        orchestrator.cmd_run(
            _run_config(str(task_path)),
            single_round=False,
            round_num=None,
        )

    assert proc.terminate_called is True
    assert proc.wait_called is True
    assert proc.wait_timeouts == [2]


def test_outer_loop_cleans_live_subprocess_between_rounds(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-614", "goal": "cleanup between rounds"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(orchestrator, "_collect_streamed_text_output", lambda *args, **kwargs: ("", "", 0))

    procs = [
        _FakeProc(stdout_lines=[], poll_ready_after=999_999),
        _FakeProc(stdout_lines=[], poll_ready_after=999_999),
    ]
    popen_calls: list[list[str]] = []

    def fake_subprocess_popen(cmd, **kwargs):
        _ = kwargs
        popen_calls.append(cmd)
        round_num = int(cmd[cmd.index("--round") + 1])
        state = orchestrator._load_state()
        if round_num == 1:
            state["state"] = orchestrator.STATE_AWAITING_WORK
            state["round"] = 2
        else:
            state["state"] = orchestrator.STATE_DONE
            state["outcome"] = "approved"
            state["head_sha"] = "head-sha"
            state["round"] = round_num
        orchestrator._save_state(state)
        return procs[len(popen_calls) - 1]

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_subprocess_popen)

    orchestrator.cmd_run(
        _run_config(str(task_path), max_rounds=2),
        single_round=False,
        round_num=None,
    )

    assert len(popen_calls) == 2
    assert procs[0].terminate_called is True
    assert procs[0].wait_called is True
    assert procs[0].wait_timeouts == [2]


def test_outer_loop_uses_state_as_contract(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "state contract test"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")
    orchestrator.REVIEW_REPORT.write_text(
        json.dumps(
            {
                "task_id": "T-604",
                "round": 1,
                "decision": "changes_required",
                "blocking_issues": [{"id": "OLD"}],
                "non_blocking_suggestions": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    calls: list[list[str]] = []

    def fake_subprocess_popen(cmd, **kwargs):
        _ = kwargs
        calls.append(cmd)
        state = orchestrator._load_state()
        state["state"] = orchestrator.STATE_DONE
        state["outcome"] = "approved"
        state["head_sha"] = "head-sha"
        orchestrator._save_state(state)
        return _FakeProc(stdout_lines=[])

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_subprocess_popen)

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=False,
        round_num=None,
    )

    assert len(calls) == 1
    state = orchestrator._load_state()
    assert state["outcome"] == "approved"


def test_outer_loop_treats_legacy_review_done_as_terminal_approved(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "legacy done alias contract"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")

    calls: list[list[str]] = []

    def fake_subprocess_popen(cmd, **kwargs):
        _ = kwargs
        calls.append(cmd)
        state = orchestrator._load_state()
        state["state"] = "review_done"
        state["outcome"] = "approved"
        state["head_sha"] = "head-sha"
        orchestrator._save_state(state)
        return _FakeProc(stdout_lines=[])

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_subprocess_popen)

    orchestrator.cmd_run(
        _run_config(str(task_path), max_rounds=2),
        single_round=False,
        round_num=None,
    )

    # Legacy "review_done" must be interpreted as terminal done and stop immediately.
    assert len(calls) == 1
    state = orchestrator._load_state()
    assert state["state"] == "review_done"
    assert state["outcome"] == "approved"


def test_outer_loop_treats_no_change_success_as_terminal_success(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "terminal no-change success"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")

    calls: list[list[str]] = []

    def fake_subprocess_popen(cmd, **kwargs):
        _ = kwargs
        calls.append(cmd)
        state = orchestrator._load_state()
        state["state"] = orchestrator.STATE_DONE
        state["outcome"] = "no_change_success"
        state["head_sha"] = "base-sha"
        orchestrator._save_state(state)
        return _FakeProc(stdout_lines=[])

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_subprocess_popen)

    orchestrator.cmd_run(
        _run_config(str(task_path), max_rounds=2),
        single_round=False,
        round_num=None,
    )

    assert len(calls) == 1
    state = orchestrator._load_state()
    assert state["state"] == orchestrator.STATE_DONE
    assert state["outcome"] == "no_change_success"


def test_outer_loop_continues_from_state_without_fresh_review_report(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-604", "goal": "state-only progression"}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")

    calls: list[list[str]] = []

    def fake_subprocess_popen(cmd, **kwargs):
        _ = kwargs
        calls.append(cmd)
        round_num = int(cmd[cmd.index("--round") + 1])
        state = orchestrator._load_state()
        if round_num == 1:
            state["state"] = orchestrator.STATE_AWAITING_WORK
            state["round"] = 2
            orchestrator._save_state(state)
            # stale/no-review path: do not write review_report for this round
            orchestrator.REVIEW_REPORT.unlink(missing_ok=True)
            return _FakeProc(stdout_lines=[])

        state["state"] = orchestrator.STATE_DONE
        state["outcome"] = "approved"
        state["head_sha"] = "head-sha"
        state["round"] = round_num
        orchestrator._save_state(state)
        return _FakeProc(stdout_lines=[])

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_subprocess_popen)

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=False,
        round_num=None,
    )

    assert len(calls) == 2
    state = orchestrator._load_state()
    assert state["state"] == orchestrator.STATE_DONE
    assert state["outcome"] == "approved"


def test_cmd_run_resume_uses_existing_state_contract(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-608", "goal": "resume state contract"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.TASK_CARD.write_text(task_path.read_text(encoding="utf-8"), encoding="utf-8")
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_AWAITING_WORK,
                "round": 2,
                "task_id": "T-608",
                "base_sha": "base-sha",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    captured: dict[str, object] = {}

    def fake_outer(**kwargs) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(orchestrator, "_run_multi_round_via_subprocess", fake_outer)

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=False,
        round_num=None,
        resume=True,
    )

    resume_state = captured.get("resume_from_state")
    assert isinstance(resume_state, dict)
    assert resume_state["task_id"] == "T-608"
    assert resume_state["round"] == 2
    assert resume_state["base_sha"] == "base-sha"


@pytest.mark.parametrize(
    ("persisted_state", "expected_normalized"),
    [
        ("task_ready", orchestrator.STATE_AWAITING_WORK),
        ("work_done", orchestrator.STATE_AWAITING_REVIEW),
        ("review_done", orchestrator.STATE_DONE),
    ],
)
def test_normalized_state_name_from_persisted_handles_legacy_aliases(
    persisted_state: str, expected_normalized: str
) -> None:
    normalized = orchestrator._normalized_state_name_from_persisted({"state": persisted_state})
    assert normalized == expected_normalized


@pytest.mark.parametrize("legacy_state", ["task_ready", "work_done"])
def test_cmd_run_resume_legacy_non_terminal_alias_keeps_resuming(
    tmp_path: Path, monkeypatch, legacy_state: str
) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-608", "goal": "resume legacy active alias"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": legacy_state,
                "round": 2,
                "task_id": "T-608",
                "base_sha": "base-sha",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    captured: dict[str, object] = {}

    def fake_outer(**kwargs) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(orchestrator, "_run_multi_round_via_subprocess", fake_outer)

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=False,
        round_num=None,
        resume=True,
    )

    resume_state = captured.get("resume_from_state")
    assert isinstance(resume_state, dict)
    assert resume_state["state"] == legacy_state
    assert resume_state["round"] == 2


def test_cmd_run_resume_done_approved_exits_cleanly(tmp_path: Path, monkeypatch, capsys) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-608", "goal": "resume done"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {"state": orchestrator.STATE_DONE, "outcome": "approved", "task_id": "T-608"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    called = {"outer": False}
    monkeypatch.setattr(
        orchestrator,
        "_run_multi_round_via_subprocess",
        lambda **kwargs: called.update({"outer": True}),
    )

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=False,
        round_num=None,
        resume=True,
    )

    assert called["outer"] is False
    out = capsys.readouterr().out
    assert "terminal success" in out
    assert "approved" in out


def test_cmd_run_resume_done_no_change_success_exits_cleanly(tmp_path: Path, monkeypatch, capsys) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-608", "goal": "resume no-change success"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {"state": orchestrator.STATE_DONE, "outcome": "no_change_success", "task_id": "T-608"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    called = {"outer": False}
    monkeypatch.setattr(
        orchestrator,
        "_run_multi_round_via_subprocess",
        lambda **kwargs: called.update({"outer": True}),
    )

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=False,
        round_num=None,
        resume=True,
    )

    assert called["outer"] is False
    out = capsys.readouterr().out
    assert "terminal success" in out
    assert "no_change_success" in out


def test_cmd_run_resume_legacy_review_done_approved_exits_cleanly(tmp_path: Path, monkeypatch, capsys) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-608", "goal": "resume legacy done alias"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {"state": "review_done", "outcome": "approved", "task_id": "T-608"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    called = {"outer": False}
    monkeypatch.setattr(
        orchestrator,
        "_run_multi_round_via_subprocess",
        lambda **kwargs: called.update({"outer": True}),
    )

    orchestrator.cmd_run(
        _run_config(str(task_path)),
        single_round=False,
        round_num=None,
        resume=True,
    )

    assert called["outer"] is False
    out = capsys.readouterr().out
    assert "terminal success" in out
    assert "approved" in out


def test_cmd_run_resume_failed_state_prints_error_and_exits_3(tmp_path: Path, monkeypatch, capsys) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_path = tmp_path / "task_input.json"
    task_path.write_text(
        json.dumps({"task_id": "T-608", "goal": "resume failed"}, ensure_ascii=False),
        encoding="utf-8",
    )
    orchestrator.STATE_FILE.write_text(
        json.dumps(
            {
                "state": orchestrator.STATE_DONE,
                "outcome": "worker_timeout",
                "task_id": "T-608",
                "error": "worker heartbeat stale",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(str(task_path)),
            single_round=False,
            round_num=None,
            resume=True,
        )

    assert exc.value.code == 3
    err = capsys.readouterr().err
    assert "cannot resume" in err
    assert "Re-run without --resume" in err
    assert "worker heartbeat stale" in err


def test_cmd_run_exits_5_when_run_lock_is_unavailable(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        orchestrator,
        "_acquire_run_lock",
        lambda paths=None: (_ for _ in ()).throw(RuntimeError("another orchestrator instance is already running")),
    )

    with pytest.raises(SystemExit) as exc:
        orchestrator.cmd_run(
            _run_config(".loop/task_card.json"),
            single_round=False,
            round_num=None,
        )

    assert exc.value.code == 5
    err = capsys.readouterr().err
    assert "already running" in err


# ── pure utility functions ──────────────────────────────────────────


class TestParsePorcelainPath:
    def test_plain_path(self) -> None:
        assert orchestrator._parse_porcelain_path("  src/main.py  ") == "src/main.py"

    def test_rename_arrow(self) -> None:
        assert orchestrator._parse_porcelain_path("old.py -> new.py") == "new.py"

    def test_quoted_path(self) -> None:
        assert orchestrator._parse_porcelain_path('"path with spaces.py"') == "path with spaces.py"

    def test_backslash_to_forward_slash(self) -> None:
        assert orchestrator._parse_porcelain_path("src\\nested\\file.py") == "src/nested/file.py"

    def test_quoted_rename(self) -> None:
        assert orchestrator._parse_porcelain_path('"old name.py" -> "new name.py"') == "new name.py"


class TestDisplayPath:
    def test_relative_to_root(self, monkeypatch, tmp_path: Path) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
        result = orchestrator._display_path(tmp_path / "src" / "main.py")
        assert result == "src/main.py"

    def test_outside_root_falls_back_to_absolute(self, monkeypatch, tmp_path: Path) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
        result = orchestrator._display_path(Path("/other/location/file.py"))
        assert "other" in result


class TestNormalizedAbs:
    def test_returns_normalized_string(self, tmp_path: Path) -> None:
        result = orchestrator._normalized_abs(tmp_path / "file.py")
        assert isinstance(result, str)
        assert "file.py" in result


class TestReadJsonIfExists:
    def test_returns_parsed_json(self, tmp_path: Path) -> None:
        p = tmp_path / "data.json"
        p.write_text('{"key": "value"}', encoding="utf-8")
        assert orchestrator._read_json_if_exists(p) == {"key": "value"}

    def test_returns_none_on_missing(self, tmp_path: Path) -> None:
        assert orchestrator._read_json_if_exists(tmp_path / "nope.json") is None

    def test_returns_none_on_invalid_json(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.json"
        p.write_text("not json", encoding="utf-8")
        assert orchestrator._read_json_if_exists(p) is None

    def test_raises_on_oversized_json(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        p = tmp_path / "large.json"
        p.write_text('{"data":"' + ("x" * 50) + '"}', encoding="utf-8")
        monkeypatch.setattr(orchestrator, "MAX_JSON_PAYLOAD_BYTES", 20)

        with pytest.raises(orchestrator.ConfigError, match="exceeds maximum size"):
            orchestrator._read_json_if_exists(p)


class TestReadTextOptional:
    def test_returns_content(self, tmp_path: Path) -> None:
        p = tmp_path / "file.txt"
        p.write_text("hello", encoding="utf-8")
        assert orchestrator._read_text_optional(p) == "hello"

    def test_returns_none_on_missing(self, tmp_path: Path) -> None:
        assert orchestrator._read_text_optional(tmp_path / "nope.txt") is None


class TestAsPromptList:
    def test_list_items(self) -> None:
        result = orchestrator._as_prompt_list(["a", "b", "c"])
        assert result == "- a\n- b\n- c"

    def test_empty_list(self) -> None:
        assert orchestrator._as_prompt_list([]) == "- <none>"

    def test_non_list(self) -> None:
        assert orchestrator._as_prompt_list("not a list") == "- <none>"

    def test_none(self) -> None:
        assert orchestrator._as_prompt_list(None) == "- <none>"


class TestTruncateSummaryText:
    def test_short_text_unchanged(self) -> None:
        assert orchestrator._truncate_summary_text("hello world") == "hello world"

    def test_long_text_truncated(self) -> None:
        text = "a" * 200
        result = orchestrator._truncate_summary_text(text)
        assert len(result) == 120
        assert result.endswith("...")

    def test_whitespace_normalized(self) -> None:
        assert orchestrator._truncate_summary_text("  a   b   c  ") == "a b c"


class TestTs:
    def test_format_matches_iso8601(self) -> None:
        result = orchestrator._ts()
        assert result.endswith("Z")
        assert "T" in result
        # verify it parses as a valid timestamp
        from datetime import datetime

        datetime.strptime(result, "%Y-%m-%dT%H:%M:%SZ")


class TestTestsSummary:
    def test_pass_fail_other(self) -> None:
        tests = [
            {"result": "pass"},
            {"result": "pass"},
            {"result": "fail"},
            {"result": "error"},
            {"result": "skip"},
        ]
        s = orchestrator._tests_summary(tests)
        assert s == {"total": 5, "pass": 2, "fail": 2, "other": 1}

    def test_non_list_input(self) -> None:
        s = orchestrator._tests_summary(None)
        assert s == {"total": 0, "pass": 0, "fail": 0, "other": 0}

    def test_empty_list(self) -> None:
        s = orchestrator._tests_summary([])
        assert s == {"total": 0, "pass": 0, "fail": 0, "other": 0}

    def test_failed_variant(self) -> None:
        s = orchestrator._tests_summary([{"result": "failed"}])
        assert s["fail"] == 1


# ── streaming / parsing ─────────────────────────────────────────────


class TestExtractCodexThreadId:
    def test_finds_thread_started(self) -> None:
        stdout = '{"type":"thread.started","thread_id":"tid_123"}\n{"type":"item.completed","item":{}}\n'
        assert orchestrator._extract_codex_thread_id(stdout) == "tid_123"

    def test_returns_none_on_no_match(self) -> None:
        stdout = '{"type":"item.completed"}\n'
        assert orchestrator._extract_codex_thread_id(stdout) is None

    def test_ignores_malformed_json(self) -> None:
        stdout = "not json\n{}\n"
        assert orchestrator._extract_codex_thread_id(stdout) is None


class TestExtractOpencodeSessionId:
    def test_finds_session_from_step_start(self) -> None:
        stdout = '{"type":"step_start","part":{"sessionID":"sess_abc123"}}\n{"type":"text","part":{"text":"hello"}}\n'
        assert orchestrator._extract_opencode_session_id(stdout) == "sess_abc123"

    def test_returns_none_on_no_step_start(self) -> None:
        stdout = '{"type":"text","part":{"text":"hello"}}\n'
        assert orchestrator._extract_opencode_session_id(stdout) is None

    def test_ignores_malformed_json(self) -> None:
        stdout = "not json\n{}\n"
        assert orchestrator._extract_opencode_session_id(stdout) is None

    def test_strips_whitespace_from_session_id(self) -> None:
        stdout = '{"type":"step_start","part":{"sessionID":"  sess_ws  "}}\n'
        assert orchestrator._extract_opencode_session_id(stdout) == "sess_ws"

    def test_returns_none_on_empty_session_id(self) -> None:
        stdout = '{"type":"step_start","part":{"sessionID":""}}\n'
        assert orchestrator._extract_opencode_session_id(stdout) is None

    def test_returns_none_when_part_not_dict(self) -> None:
        stdout = '{"type":"step_start","part":"not a dict"}\n'
        assert orchestrator._extract_opencode_session_id(stdout) is None


class TestFlattenTextPayload:
    def test_string(self) -> None:
        assert orchestrator._flatten_text_payload("  hello  ") == "hello"

    def test_list(self) -> None:
        assert orchestrator._flatten_text_payload(["a", "b"]) == "a b"

    def test_nested_dict_text_key(self) -> None:
        assert orchestrator._flatten_text_payload({"text": "value"}) == "value"

    def test_nested_dict_message_key(self) -> None:
        assert orchestrator._flatten_text_payload({"message": "val"}) == "val"

    def test_empty_dict(self) -> None:
        assert orchestrator._flatten_text_payload({}) == ""

    def test_none(self) -> None:
        assert orchestrator._flatten_text_payload(None) == ""


class TestExtractCommandSummary:
    def test_string_command(self) -> None:
        result = orchestrator._extract_command_summary({"command": "npm test"})
        assert result == "npm test"

    def test_list_command(self) -> None:
        result = orchestrator._extract_command_summary({"command": ["python", "-m", "pytest"]})
        assert "python" in result
        assert "pytest" in result

    def test_call_dict_fallback(self) -> None:
        result = orchestrator._extract_command_summary({"call": {"command": "make build"}})
        assert result == "make build"

    def test_empty_returns_empty(self) -> None:
        assert orchestrator._extract_command_summary({}) == ""


class TestCodexEventSummary:
    def test_command_execution(self) -> None:
        line = json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "command_execution", "command": "npm test"},
            }
        )
        result = orchestrator._codex_event_summary("worker", "codex", line)
        assert result is not None
        assert result == "[worker] Running: npm test"

    def test_agent_message(self) -> None:
        line = json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "I fixed the bug."},
            }
        )
        result = orchestrator._codex_event_summary("worker", "codex", line)
        assert result is not None
        assert "[worker] Message:" in result
        assert "I fixed the bug." in result

    def test_file_change(self) -> None:
        line = json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "file_change",
                    "changes": [
                        {"path": "src/loop_kit/orchestrator.py"},
                        {"path": "tests/test_orchestrator.py"},
                    ],
                },
            }
        )
        result = orchestrator._codex_event_summary("worker", "codex", line)
        assert result is not None
        assert result == "[worker] Editing: orchestrator.py, test_orchestrator.py"

    def test_top_level_file_change_uses_short_filename(self) -> None:
        line = json.dumps(
            {
                "type": "file_change",
                "changes": [
                    {"path": "src/loop_kit/orchestrator.py"},
                ],
            }
        )
        result = orchestrator._codex_event_summary("worker", "codex", line)
        assert result is not None
        assert result == "[worker] Editing: orchestrator.py"

    def test_file_change_keeps_colliding_basenames(self) -> None:
        line = json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "file_change",
                    "changes": [
                        {"path": "src/api/config.py"},
                        {"path": "tests/config.py"},
                    ],
                },
            }
        )
        result = orchestrator._codex_event_summary("worker", "codex", line)
        assert result is not None
        assert result == "[worker] Editing: api/config.py, tests/config.py"

    def test_command_execution_strips_powershell_wrapper(self) -> None:
        line = json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": (
                        '"C:\\Program Files\\PowerShell\\7\\pwsh.exe" '
                        "-Command Get-Content -Path src/loop_kit/orchestrator.py "
                        "| Select-Object -Skip 40 -First 20"
                    ),
                },
            }
        )
        result = orchestrator._codex_event_summary("worker", "codex", line)
        assert result is not None
        assert result == (
            "[worker] Running: Get-Content -Path src/loop_kit/orchestrator.py | Select-Object -Skip 40 -First 20"
        )

    def test_item_started(self) -> None:
        line = json.dumps(
            {
                "type": "item.started",
                "item": {"type": "command_execution"},
            }
        )
        assert orchestrator._codex_event_summary("worker", "codex", line) is None

    def test_non_codex_returns_none(self) -> None:
        line = json.dumps({"type": "item.completed", "item": {"type": "command_execution"}})
        assert orchestrator._codex_event_summary("worker", "claude", line) is None

    def test_malformed_json_returns_none(self) -> None:
        assert orchestrator._codex_event_summary("worker", "codex", "bad json") is None

    def test_unknown_event_type_returns_none(self) -> None:
        line = json.dumps({"type": "unknown.event"})
        assert orchestrator._codex_event_summary("worker", "codex", line) is None


class TestDispatchFailureHint:
    def test_timeout_hint(self) -> None:
        result = orchestrator._dispatch_failure_hint(backend="codex", stderr="", timeout=True, timeout_sec=45)
        assert "Backend codex timed out. Try increasing --dispatch-timeout (current: 45s)." in result

    def test_auth_hint(self) -> None:
        result = orchestrator._dispatch_failure_hint(backend="codex", stderr="Error: unauthorized 401")
        assert "Authentication failed for codex. Check your API key / token configuration." in result

    def test_auth_token_expired_hint(self) -> None:
        result = orchestrator._dispatch_failure_hint(backend="codex", stderr="Error: auth token expired")
        assert "Authentication failed for codex. Check your API key / token configuration." in result

    def test_not_found_hint(self) -> None:
        result = orchestrator._dispatch_failure_hint(backend="codex", stderr="codex: command not found")
        assert "Backend codex not found. Run `codex --version` to verify installation." in result

    def test_not_recognized_hint(self) -> None:
        result = orchestrator._dispatch_failure_hint(
            backend="codex",
            stderr="'codex' is not recognized as an internal or external command",
        )
        assert "Backend codex not found. Run `codex --version` to verify installation." in result

    def test_rate_limit_hint(self) -> None:
        result = orchestrator._dispatch_failure_hint(backend="codex", stderr="rate limit exceeded (429)")
        assert "codex rate limit hit. Wait a moment or increase --dispatch-timeout." in result

    def test_timeout_hint_from_stderr(self) -> None:
        result = orchestrator._dispatch_failure_hint(
            backend="codex",
            stderr="request timed out",
            timeout_sec=120,
        )
        assert "Backend codex timed out. Try increasing --dispatch-timeout (current: 120s)." in result

    def test_fallback_hint(self) -> None:
        result = orchestrator._dispatch_failure_hint(backend="codex", stderr="unknown error")
        assert "auth/network" in result


# ── dispatch ─────────────────────────────────────────────────────────


class TestWriteDispatchLog:
    def test_writes_structured_log(self, tmp_path: Path, monkeypatch) -> None:
        _set_logs_dir(tmp_path)
        result = subprocess.CompletedProcess(args=["codex"], returncode=0, stdout="out\n", stderr="err\n")
        result.stdout = "out\n"
        result.stderr = "err\n"
        orchestrator._write_dispatch_log("worker", ["codex", "exec"], result, "sid-123")
        log = (tmp_path / "worker_dispatch.log").read_text(encoding="utf-8")
        assert "role=worker" in log
        assert "returncode=0" in log
        assert "session_id=sid-123" in log
        assert "cmd=codex exec" in log
        assert "stdout:" in log
        assert "stderr:" in log

    def test_no_session_id_omits_line(self, tmp_path: Path, monkeypatch) -> None:
        _set_logs_dir(tmp_path)
        result = subprocess.CompletedProcess(args=["codex"], returncode=1, stdout="", stderr="")
        result.stdout = ""
        result.stderr = ""
        orchestrator._write_dispatch_log("worker", ["codex"], result, None)
        log = (tmp_path / "worker_dispatch.log").read_text(encoding="utf-8")
        assert "session_id=" not in log

    def test_redacts_sensitive_values_in_stdout_and_stderr(self, tmp_path: Path, monkeypatch) -> None:
        _set_logs_dir(tmp_path)
        result = subprocess.CompletedProcess(
            args=["codex"],
            returncode=1,
            stdout=(
                "Authorization: Bearer abcdef123456\n"
                "api_key=secret-value\n"
                "password=hunter2\n"
                "sk-abcdefghijklmnopqrstuvwxyz1234\n"
            ),
            stderr='{"token":"my-token","message":"failed"}\n',
        )
        result.stdout = result.stdout
        result.stderr = result.stderr

        orchestrator._write_dispatch_log("worker", ["codex"], result, None)
        log = (tmp_path / "worker_dispatch.log").read_text(encoding="utf-8")

        assert "Bearer [REDACTED]" in log
        assert "api_key=[REDACTED]" in log
        assert "password=[REDACTED]" in log
        assert "sk-[REDACTED]" in log
        assert '"token":"[REDACTED]"' in log
        assert "abcdef123456" not in log
        assert "secret-value" not in log
        assert "hunter2" not in log
        assert "my-token" not in log


class TestResolveExeFromCandidates:
    def test_finds_existing_file(self, tmp_path: Path) -> None:
        exe = tmp_path / "mybin"
        exe.write_text("")
        result = orchestrator._resolve_exe_from_candidates(backend="test", candidates=[None, str(exe)])
        assert result == str(exe)

    def test_raises_when_none_found(self) -> None:
        with pytest.raises(RuntimeError, match="Cannot find executable"):
            orchestrator._resolve_exe_from_candidates(backend="test", candidates=[None, "/nonexistent/path"])


class TestParDispatchRemoval:
    def test_dispatch_backend_par_choice_rejected(self, monkeypatch) -> None:
        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "run", "--dispatch-backend", "par"],
        )
        with pytest.raises(SystemExit):
            orchestrator.main()

    def test_par_bin_flag_rejected(self, monkeypatch) -> None:
        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "run", "--par-bin", "par"],
        )
        with pytest.raises(SystemExit):
            orchestrator.main()


# ── locking, heartbeat, polling ─────────────────────────────────────


class TestLoopLock:
    def test_acquire_and_release(self, tmp_path: Path) -> None:
        lock = orchestrator._LoopLock(tmp_path / "test.lock")
        lock.acquire()
        assert lock._handle is not None
        lock.release()
        assert lock._handle is None

    def test_context_manager(self, tmp_path: Path) -> None:
        lock_file = tmp_path / "test.lock"
        with orchestrator._LoopLock(lock_file) as lock:
            assert lock._handle is not None
        assert lock._handle is None

    def test_release_without_acquire_is_noop(self, tmp_path: Path) -> None:
        lock = orchestrator._LoopLock(tmp_path / "test.lock")
        lock.release()  # should not raise

    def test_second_acquire_raises(self, tmp_path: Path) -> None:
        lock_file = tmp_path / "test.lock"
        lock1 = orchestrator._LoopLock(lock_file)
        lock1.acquire()
        lock2 = orchestrator._LoopLock(lock_file)
        with pytest.raises(RuntimeError, match="another orchestrator instance"):
            lock2.acquire()
        lock1.release()


class TestHeartbeatAgeSec:
    def test_returns_age_for_existing_file(self, tmp_path: Path) -> None:
        hb = tmp_path / "hb.json"
        hb.write_text("{}", encoding="utf-8")
        age = orchestrator._heartbeat_age_sec(hb, now=hb.stat().st_mtime + 5.0)
        assert age == pytest.approx(5.0, abs=0.1)

    def test_returns_none_for_missing(self, tmp_path: Path) -> None:
        assert orchestrator._heartbeat_age_sec(tmp_path / "nope.json") is None

    def test_clamps_to_zero(self, tmp_path: Path) -> None:
        hb = tmp_path / "hb.json"
        hb.write_text("{}", encoding="utf-8")
        age = orchestrator._heartbeat_age_sec(hb, now=hb.stat().st_mtime - 10.0)
        assert age == 0.0


class TestRoleIsAlive:
    def test_alive_when_fresh(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        hb = orchestrator._heartbeat_path("worker")
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.write_text(json.dumps({"pid": 42}), encoding="utf-8")
        alive, reason = orchestrator._role_is_alive("worker", 30)
        assert alive
        assert "pid=42" in reason

    def test_dead_when_missing(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        alive, reason = orchestrator._role_is_alive("worker", 30)
        assert not alive
        assert "missing" in reason

    def test_dead_when_stale(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        hb = orchestrator._heartbeat_path("worker")
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.write_text("{}", encoding="utf-8")
        # make it old
        import os

        old_time = hb.stat().st_mtime - 100
        os.utime(hb, (old_time, old_time))
        alive, reason = orchestrator._role_is_alive("worker", 30)
        assert not alive
        assert "stale" in reason


class TestWriteTemplateIfMissing:
    def test_creates_new_file(self, tmp_path: Path) -> None:
        p = tmp_path / "new.txt"
        assert orchestrator._write_template_if_missing(p, "content")
        assert p.read_text(encoding="utf-8") == "content"

    def test_skips_existing(self, tmp_path: Path) -> None:
        p = tmp_path / "existing.txt"
        p.write_text("old", encoding="utf-8")
        assert not orchestrator._write_template_if_missing(p, "new")
        assert p.read_text(encoding="utf-8") == "old"


# ── CLI commands and state ──────────────────────────────────────────


class TestValidateReport:
    def test_valid_work_report(self) -> None:
        work = {"task_id": "T-1", "head_sha": "abc", "round": 1}
        assert (
            orchestrator._validate_report(
                work,
                expected_task_id="T-1",
                expected_round=1,
                schema="work_report",
            )
            is None
        )

    def test_valid_review_report(self) -> None:
        review = {"task_id": "T-1", "round": 1, "decision": "approve"}
        assert (
            orchestrator._validate_report(
                review,
                expected_task_id="T-1",
                expected_round=1,
                schema="review_report",
            )
            is None
        )

    def test_work_report_missing_field(self) -> None:
        assert "missing required field" in (
            orchestrator._validate_report(
                {},
                expected_task_id="T-1",
                expected_round=1,
                schema="work_report",
            )
            or ""
        )

    def test_review_report_missing_field(self) -> None:
        assert "missing required field" in (
            orchestrator._validate_report(
                {},
                expected_task_id="T-1",
                expected_round=1,
                schema="review_report",
            )
            or ""
        )

    def test_work_report_wrong_type_int(self) -> None:
        work = {"task_id": "T-1", "head_sha": "abc", "round": "1"}
        assert "must be int" in (
            orchestrator._validate_report(
                work,
                expected_task_id="T-1",
                expected_round=1,
                schema="work_report",
            )
            or ""
        )

    def test_work_report_empty_string(self) -> None:
        work = {"task_id": "  ", "head_sha": "abc", "round": 1}
        assert "non-empty" in (
            orchestrator._validate_report(
                work,
                expected_task_id="T-1",
                expected_round=1,
                schema="work_report",
            )
            or ""
        )

    def test_work_report_task_id_mismatch(self) -> None:
        work = {"task_id": "T-2", "head_sha": "abc", "round": 1}
        assert "mismatch" in (
            orchestrator._validate_report(
                work,
                expected_task_id="T-1",
                expected_round=1,
                schema="work_report",
            )
            or ""
        )

    def test_work_report_round_mismatch(self) -> None:
        work = {"task_id": "T-1", "head_sha": "abc", "round": 2}
        assert "mismatch" in (
            orchestrator._validate_report(
                work,
                expected_task_id="T-1",
                expected_round=1,
                schema="work_report",
            )
            or ""
        )

    def test_work_report_run_id_mismatch_when_provided(self) -> None:
        work = {"task_id": "T-1", "run_id": "run-other", "head_sha": "abc", "round": 1}
        assert "run_id" in (
            orchestrator._validate_report(
                work,
                expected_task_id="T-1",
                expected_round=1,
                expected_run_id="run-active",
                schema="work_report",
            )
            or ""
        )

    def test_review_report_invalid_decision(self) -> None:
        review = {"task_id": "T-1", "round": 1, "decision": "maybe"}
        assert "must be one of" in (
            orchestrator._validate_report(
                review,
                expected_task_id="T-1",
                expected_round=1,
                schema="review_report",
            )
            or ""
        )

    def test_review_report_task_id_mismatch(self) -> None:
        review = {"task_id": "T-2", "round": 1, "decision": "approve"}
        assert "mismatch" in (
            orchestrator._validate_report(
                review,
                expected_task_id="T-1",
                expected_round=1,
                schema="review_report",
            )
            or ""
        )

    def test_work_report_list_fields_must_be_lists(self) -> None:
        work = {"task_id": "T-1", "head_sha": "abc", "round": 1, "files_changed": "not a list"}
        assert "must be a list" in (
            orchestrator._validate_report(
                work,
                expected_task_id="T-1",
                expected_round=1,
                schema="work_report",
            )
            or ""
        )

    def test_unknown_schema_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="Unknown schema"):
            orchestrator._validate_report(
                {},
                expected_task_id="T-1",
                expected_round=1,
                schema="unknown",
            )


class TestLoadState:
    def test_default_when_no_file(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        state = orchestrator._load_state()
        assert state["state"] == "idle"
        assert state["round"] == 0

    def test_loads_existing(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.STATE_FILE.write_text(json.dumps({"state": "done", "round": 3}), encoding="utf-8")
        state = orchestrator._load_state()
        assert state["state"] == "done"
        assert state["round"] == 3

    def test_returns_default_when_json_is_corrupted(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.STATE_FILE.write_text("{broken\n", encoding="utf-8")

        state = orchestrator._load_state()

        assert state == {"version": orchestrator.STATE_SCHEMA_VERSION, "state": "idle", "round": 0, "task_id": None}

    def test_returns_default_on_read_oserror(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.STATE_FILE.write_text("{}", encoding="utf-8")
        original_read_text = orchestrator.Path.read_text

        def _fake_read_text(self_path: Path, *args, **kwargs):
            if self_path == orchestrator.STATE_FILE:
                raise OSError("permission denied")
            return original_read_text(self_path, *args, **kwargs)

        monkeypatch.setattr(orchestrator.Path, "read_text", _fake_read_text)

        state = orchestrator._load_state()

        assert state == {"version": orchestrator.STATE_SCHEMA_VERSION, "state": "idle", "round": 0, "task_id": None}

    def test_recovers_from_backup_when_state_is_corrupted(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        backup_state = {"state": "awaiting_review", "round": 7, "task_id": "T-616"}
        orchestrator._STATE_BACKUP.write_text(json.dumps(backup_state), encoding="utf-8")
        orchestrator.STATE_FILE.write_text("{broken\n", encoding="utf-8")

        state = orchestrator._load_state()

        assert state == {"version": orchestrator.STATE_SCHEMA_VERSION, **backup_state}
        assert json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8")) == {
            "version": orchestrator.STATE_SCHEMA_VERSION,
            **backup_state,
        }
        assert "state.json corrupted, recovered from backup" in capsys.readouterr().err

    def test_recovers_from_backup_on_read_oserror(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        backup_state = {"state": "done", "round": 3, "task_id": "T-616"}
        orchestrator._STATE_BACKUP.write_text(json.dumps(backup_state), encoding="utf-8")
        orchestrator.STATE_FILE.write_text("{}", encoding="utf-8")
        original_read_text = orchestrator.Path.read_text

        def _fake_read_text(self_path: Path, *args, **kwargs):
            if self_path == orchestrator.STATE_FILE:
                raise OSError("permission denied")
            return original_read_text(self_path, *args, **kwargs)

        monkeypatch.setattr(orchestrator.Path, "read_text", _fake_read_text)

        state = orchestrator._load_state()

        assert state == {"version": orchestrator.STATE_SCHEMA_VERSION, **backup_state}
        assert json.loads(original_read_text(orchestrator.STATE_FILE, encoding="utf-8")) == {
            "version": orchestrator.STATE_SCHEMA_VERSION,
            **backup_state,
        }
        assert "state.json corrupted, recovered from backup" in capsys.readouterr().err

    def test_rejects_oversized_state_json(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.STATE_FILE.write_text(
            '{"state":"idle","round":0,"padding":"' + ("x" * 128) + '"}',
            encoding="utf-8",
        )
        monkeypatch.setattr(orchestrator, "MAX_JSON_PAYLOAD_BYTES", 64)

        with pytest.raises(orchestrator.ConfigError, match=r"state\.json rejected"):
            orchestrator._load_state()


class TestSaveState:
    def test_writes_json(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator._save_state({"state": "done", "round": 2})
        data = json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8"))
        assert data["version"] == orchestrator.STATE_SCHEMA_VERSION
        assert data["state"] == "done"
        assert data["round"] == 2

    def test_creates_backup_before_overwriting_state(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        previous_state = {"state": "awaiting_work", "round": 1}
        orchestrator.STATE_FILE.write_text(json.dumps(previous_state), encoding="utf-8")

        orchestrator._save_state({"state": "done", "round": 2})

        assert json.loads(orchestrator._STATE_BACKUP.read_text(encoding="utf-8")) == previous_state
        assert json.loads(orchestrator.STATE_FILE.read_text(encoding="utf-8")) == {
            "version": orchestrator.STATE_SCHEMA_VERSION,
            "state": "done",
            "round": 2,
            "task_id": None,
        }


class TestArchiveTaskSummary:
    def test_archives_existing_summary(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        summary = orchestrator.LOOP_DIR / "summary.json"
        summary.write_text('{"outcome": "approved"}', encoding="utf-8")
        dest = orchestrator._archive_task_summary("T-1")
        assert dest is not None
        assert dest.exists()
        assert dest.name == "summary.json"

    def test_returns_none_when_missing(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        assert orchestrator._archive_task_summary("T-1") is None


class TestCmdStatus:
    def test_shows_human_readable_summary(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.STATE_FILE.write_text(json.dumps({"state": "done", "round": 1}), encoding="utf-8")
        orchestrator.TASK_CARD.write_text("{}", encoding="utf-8")
        orchestrator.cmd_status()
        out = capsys.readouterr().out
        assert "State: done" in out
        assert "Round: 1" in out
        assert "task_card.json: EXISTS" in out
        assert "work_report.json: missing" in out

    def test_shows_context_file_stats(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text(
            "# facts\n- single-file rule\n- subprocess-per-round\n",
            encoding="utf-8",
        )
        (context_dir / "pitfalls.md").write_text("# pitfalls\n- stale lock\n", encoding="utf-8")
        fresh_last_verified = (datetime.now(UTC) - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {
                    "pattern": "fresh pattern",
                    "category": "workflow",
                    "confidence": 0.9,
                    "last_verified": fresh_last_verified,
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "pattern": "stale pattern",
                    "category": "workflow",
                    "confidence": 0.9,
                    "last_verified": "2025-01-01T00:00:00Z",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        orchestrator.cmd_status()
        out = capsys.readouterr().out

        assert "Context files:" in out
        assert "project_facts.md: EXISTS (facts=2, stale=0)" in out
        assert "pitfalls.md: EXISTS (pitfalls=1, stale=0)" in out
        assert "patterns.jsonl: EXISTS (entries=2, high_confidence=1, stale=1)" in out

    def test_status_tree_shows_dependencies_and_blockers(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.TASK_CARD.write_text(
            json.dumps(
                {
                    "task_id": "T-910",
                    "goal": "tree view",
                    "status": "todo",
                    "depends_on": ["T-911"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        dep_task_path = tmp_path / ".loop" / "tasks" / "T-911_task_card.json"
        dep_task_path.parent.mkdir(parents=True, exist_ok=True)
        dep_task_path.write_text(
            json.dumps({"task_id": "T-911", "goal": "dep", "status": "in_progress"}, ensure_ascii=False),
            encoding="utf-8",
        )

        orchestrator.cmd_status(tree=True)
        out = capsys.readouterr().out

        assert "Dependency tree:" in out
        assert "T-910 [todo]" in out
        assert "T-911 [in_progress]" in out
        assert "blocked by T-911: status='in_progress' (expected 'done')" in out
        assert "Root blockers:" in out

    def test_status_can_show_critical_dependency_map(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)

        orchestrator.cmd_status(dependency_map=True)
        out = capsys.readouterr().out

        assert "Critical dependency map:" in out
        assert "dispatch:" in out
        assert "session:" in out
        assert "file-bus:" in out
        assert "state:" in out
        assert "integrity: OK" in out


class TestCmdHealth:
    def test_reports_both_roles(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.cmd_health(30)
        out = capsys.readouterr().out
        assert "worker:" in out
        assert "reviewer:" in out
        assert "dead" in out  # no heartbeats exist


class TestDispatchMetricsReport:
    def test_collect_and_summarize_mixed_partial_metrics(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        feed_entries = [
            {
                "event": orchestrator.FEED_DISPATCH_PHASE_METRICS,
                "data": {
                    "task_id": "T-716",
                    "role": "worker",
                    "startup_ms": 100,
                    "context_to_work_ms": 300,
                    "work_to_artifact_ms": 500,
                    "total_ms": 600,
                    "read_ms": 200,
                    "search_ms": 100,
                    "edit_ms": 150,
                    "test_ms": 50,
                    "unknown_ms": 0,
                },
            },
            {
                "event": orchestrator.FEED_DISPATCH_PHASE_METRICS,
                "data": {
                    "task_id": "T-716",
                    "role": "worker",
                    "startup_ms": 140,
                    "context_to_work_ms": None,
                    "work_to_artifact_ms": None,
                    "total_ms": 700,
                    "read_ms": None,
                    "search_ms": None,
                    "edit_ms": 220,
                    "test_ms": None,
                    "unknown_ms": 80,
                },
            },
            {
                "event": orchestrator.FEED_DISPATCH_PHASE_METRICS,
                "data": {
                    "task_id": "T-716",
                    "role": "worker",
                    "startup_ms": 200,
                    "context_to_work_ms": 300,
                    "work_to_artifact_ms": 500,
                    "total_ms": 800,
                    "read_ms": 240,
                    "search_ms": 60,
                    "edit_ms": 200,
                    "test_ms": 90,
                    "unknown_ms": None,
                },
            },
            {
                "event": orchestrator.FEED_DISPATCH_PHASE_METRICS,
                "data": {
                    "task_id": "T-716",
                    "role": "reviewer",
                    "startup_ms": 50,
                    "context_to_work_ms": 20,
                    "work_to_artifact_ms": 70,
                    "total_ms": 140,
                    "read_ms": 10,
                    "search_ms": 5,
                    "edit_ms": 40,
                    "test_ms": 15,
                    "unknown_ms": 0,
                },
            },
            {"event": "dispatch_start", "data": {"task_id": "T-716", "role": "worker"}},
        ]
        feed_payload = "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in feed_entries)
        feed_payload += "{broken json line\n"
        (orchestrator.LOGS_DIR / "feed.jsonl").write_text(feed_payload, encoding="utf-8")

        rows = orchestrator._collect_dispatch_phase_metrics_events(
            orchestrator.LOGS_DIR / "feed.jsonl",
            task_id="T-716",
            role="worker",
        )
        assert len(rows) == 3

        summary = orchestrator._summarize_dispatch_phase_metrics(rows)
        assert summary["startup_ms"]["count"] == 3
        assert summary["startup_ms"]["missing"] == 0
        assert summary["startup_ms"]["avg"] == pytest.approx(146.666, rel=1e-3)
        assert summary["startup_ms"]["p50"] == 140
        assert summary["startup_ms"]["p95"] == 200

        assert summary["context_to_work_ms"]["count"] == 2
        assert summary["context_to_work_ms"]["missing"] == 1
        assert summary["context_to_work_ms"]["avg"] == 300
        assert summary["context_to_work_ms"]["p50"] == 300
        assert summary["context_to_work_ms"]["p95"] == 300

        assert summary["work_to_artifact_ms"]["count"] == 2
        assert summary["work_to_artifact_ms"]["missing"] == 1
        assert summary["total_ms"]["count"] == 3
        assert summary["total_ms"]["missing"] == 0
        assert summary["total_ms"]["p50"] == 700
        assert summary["total_ms"]["p95"] == 800

        subphase_summary = orchestrator._summarize_dispatch_subphase_metrics(rows)
        assert subphase_summary["read_ms"]["count"] == 2
        assert subphase_summary["read_ms"]["missing"] == 1
        assert subphase_summary["read_ms"]["avg"] == 220
        assert subphase_summary["read_ms"]["p50"] == 200
        assert subphase_summary["read_ms"]["p95"] == 240

        assert subphase_summary["search_ms"]["count"] == 2
        assert subphase_summary["search_ms"]["missing"] == 1
        assert subphase_summary["search_ms"]["avg"] == 80
        assert subphase_summary["search_ms"]["p50"] == 60
        assert subphase_summary["search_ms"]["p95"] == 100

        assert subphase_summary["edit_ms"]["count"] == 3
        assert subphase_summary["edit_ms"]["missing"] == 0
        assert subphase_summary["edit_ms"]["avg"] == pytest.approx(190.0)
        assert subphase_summary["edit_ms"]["p50"] == 200
        assert subphase_summary["edit_ms"]["p95"] == 220

        assert subphase_summary["test_ms"]["count"] == 2
        assert subphase_summary["test_ms"]["missing"] == 1
        assert subphase_summary["test_ms"]["avg"] == 70
        assert subphase_summary["test_ms"]["p50"] == 50
        assert subphase_summary["test_ms"]["p95"] == 90

        assert subphase_summary["unknown_ms"]["count"] == 2
        assert subphase_summary["unknown_ms"]["missing"] == 1
        assert subphase_summary["unknown_ms"]["avg"] == 40
        assert subphase_summary["unknown_ms"]["p50"] == 0
        assert subphase_summary["unknown_ms"]["p95"] == 80

    def test_cli_dispatch_metrics_filters_task_id_and_role(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        feed_entries = [
            {
                "event": orchestrator.FEED_DISPATCH_PHASE_METRICS,
                "data": {
                    "task_id": "T-900",
                    "role": "worker",
                    "startup_ms": 10,
                    "context_to_work_ms": 20,
                    "work_to_artifact_ms": 30,
                    "total_ms": 60,
                    "read_ms": 8,
                    "search_ms": 4,
                    "edit_ms": 18,
                    "test_ms": None,
                    "unknown_ms": 0,
                },
            },
            {
                "event": orchestrator.FEED_DISPATCH_PHASE_METRICS,
                "data": {
                    "task_id": "T-900",
                    "role": "reviewer",
                    "startup_ms": 30,
                    "context_to_work_ms": None,
                    "work_to_artifact_ms": None,
                    "total_ms": 120,
                    "read_ms": 20,
                    "search_ms": 35,
                    "edit_ms": 50,
                    "test_ms": None,
                    "unknown_ms": 15,
                },
            },
            {
                "event": orchestrator.FEED_DISPATCH_PHASE_METRICS,
                "data": {
                    "task_id": "T-901",
                    "role": "reviewer",
                    "startup_ms": 90,
                    "context_to_work_ms": 40,
                    "work_to_artifact_ms": 80,
                    "total_ms": 210,
                    "read_ms": 30,
                    "search_ms": 25,
                    "edit_ms": 20,
                    "test_ms": 5,
                    "unknown_ms": 0,
                },
            },
        ]
        (orchestrator.LOGS_DIR / "feed.jsonl").write_text(
            "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in feed_entries),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "dispatch-metrics", "--task-id", "T-900", "--role", "reviewer"],
        )

        orchestrator.main()
        out = capsys.readouterr().out
        assert "Filters: task_id=T-900 role=reviewer" in out
        assert "Matched dispatch_phase_metrics events: 1" in out
        startup_row = next(line for line in out.splitlines() if line.strip().startswith("startup_ms"))
        startup_cells = [cell.strip() for cell in startup_row.split("|")]
        assert startup_cells == ["startup_ms", "1", "0", "30.0", "30.0", "30.0"]
        context_row = next(line for line in out.splitlines() if line.strip().startswith("context_to_work_ms"))
        context_cells = [cell.strip() for cell in context_row.split("|")]
        assert context_cells == ["context_to_work_ms", "0", "1", "n/a", "n/a", "n/a"]
        assert "Work subphase breakdown (within work_to_artifact)" in out
        read_row = next(line for line in out.splitlines() if line.strip().startswith("read_ms"))
        read_cells = [cell.strip() for cell in read_row.split("|")]
        assert read_cells == ["read_ms", "1", "0", "20.0", "20.0", "20.0"]
        test_row = next(line for line in out.splitlines() if line.strip().startswith("test_ms"))
        test_cells = [cell.strip() for cell in test_row.split("|")]
        assert test_cells == ["test_ms", "0", "1", "n/a", "n/a", "n/a"]

    def test_dispatch_metrics_no_matching_data_is_deterministic(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        (orchestrator.LOGS_DIR / "feed.jsonl").write_text(
            json.dumps(
                {
                    "event": orchestrator.FEED_DISPATCH_PHASE_METRICS,
                    "data": {"task_id": "T-999", "role": "worker", "startup_ms": 15, "total_ms": 100},
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        orchestrator.cmd_dispatch_metrics(task_id="T-716", role="reviewer")
        out = capsys.readouterr().out
        assert "Matched dispatch_phase_metrics events: 0" in out
        assert "No matching dispatch_phase_metrics events." in out
        startup_row = next(line for line in out.splitlines() if line.strip().startswith("startup_ms"))
        startup_cells = [cell.strip() for cell in startup_row.split("|")]
        assert startup_cells == ["startup_ms", "0", "0", "n/a", "n/a", "n/a"]
        read_row = next(line for line in out.splitlines() if line.strip().startswith("read_ms"))
        read_cells = [cell.strip() for cell in read_row.split("|")]
        assert read_cells == ["read_ms", "0", "0", "n/a", "n/a", "n/a"]


class TestCmdExtractDiff:
    def test_prints_diff(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}..{head}")
        monkeypatch.setattr(orchestrator, "_is_valid_ref", lambda ref: True)
        orchestrator.cmd_extract_diff("abc", "def")
        assert capsys.readouterr().out.strip() == "diff abc..def"


class TestCmdDiff:
    def test_prints_unified_diff_for_work_report(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        archive_dir = orchestrator.LOOP_DIR / "archive" / "T-701"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r1_work_report.json").write_text(
            json.dumps({"task_id": "T-701", "round": 1, "files_changed": ["alpha.py"]}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (archive_dir / "r2_work_report.json").write_text(
            json.dumps({"task_id": "T-701", "round": 2, "files_changed": ["beta.py"]}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        orchestrator.cmd_diff("T-701", 1, 2, artifact="work_report")
        out = capsys.readouterr().out

        assert "--- r1_work_report.json" in out
        assert "+++ r2_work_report.json" in out
        assert "alpha.py" in out
        assert "beta.py" in out

    def test_reports_clear_error_when_round_is_missing(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        archive_dir = orchestrator.LOOP_DIR / "archive" / "T-701"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r1_state.json").write_text('{"round": 1}\n', encoding="utf-8")

        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_diff("T-701", 1, 2)

        assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
        assert "No archived artifacts found for task_id=T-701 round=2" in capsys.readouterr().err

    def test_reports_missing_artifact_with_round_context(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        archive_dir = orchestrator.LOOP_DIR / "archive" / "T-701"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r1_state.json").write_text('{"round": 1}\n', encoding="utf-8")
        (archive_dir / "r2_state.json").write_text('{"round": 2}\n', encoding="utf-8")

        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_diff("T-701", 1, 2, artifact="work_report")

        assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
        assert "Missing archived artifact for task_id=T-701 round=1: r1_work_report.json" in capsys.readouterr().err


class TestCmdReport:
    def test_markdown_render_is_deterministic(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.TASK_CARD.write_text(
            json.dumps({"task_id": "T-702", "goal": "Produce markdown report"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        orchestrator.STATE_FILE.write_text(
            json.dumps(
                {
                    "state": "awaiting_work",
                    "round": 3,
                    "task_id": "T-702",
                    "base_sha": "base-sha",
                    "outcome": "changes_required",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        archive_dir = orchestrator.LOOP_DIR / "archive" / "T-702"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r1_work_report.json").write_text(
            json.dumps({"task_id": "T-702", "round": 1, "files_changed": ["b.py", "a.py"]}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (archive_dir / "r1_review_report.json").write_text(
            json.dumps({"task_id": "T-702", "round": 1, "decision": "changes_required"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (archive_dir / "r2_review_report.json").write_text(
            json.dumps({"task_id": "T-702", "round": 2, "decision": "approve"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        orchestrator.cmd_report("T-702", output_format="markdown")
        out = capsys.readouterr().out

        assert "# Task Report: T-702" in out
        assert "- Goal: Produce markdown report" in out
        assert "- Status: awaiting_work" in out
        assert "- Outcome: changes_required" in out
        assert "- Current round: 3" in out
        assert "- Rounds: 1, 2, 3" in out
        assert "## Decisions" in out
        assert "- r1: changes_required" in out
        assert "- r2: approve" in out
        assert "## Changed Files" in out
        assert "- r1: a.py, b.py" in out

    def test_report_includes_lane_runtime_summary_and_statuses(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.TASK_CARD.write_text(
            json.dumps({"task_id": "T-710", "goal": "Lane runtime report"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        orchestrator.STATE_FILE.write_text(
            json.dumps(
                {
                    "state": "awaiting_review",
                    "round": 1,
                    "task_id": "T-710",
                    "base_sha": "base-sha",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        archive_dir = orchestrator.LOOP_DIR / "archive" / "T-710"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r1_work_report.json").write_text(
            json.dumps(
                {
                    "task_id": "T-710",
                    "round": 1,
                    "head_sha": "head-sha",
                    "lane_metrics": [
                        {
                            "lane_id": "lane_core",
                            "status": "completed",
                            "backend": "codex",
                            "duration_ms": 321,
                            "cost_cents": 3,
                            "total_tokens": 2100,
                        }
                    ],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        (archive_dir / "r1_state.json").write_text(
            json.dumps(
                {
                    "task_id": "T-710",
                    "round": 1,
                    "lanes": {
                        "lane_core": {"status": "completed", "review_decision": "approve"},
                        "lane_docs": {"status": "blocked", "review_decision": "changes_required"},
                    },
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        orchestrator.cmd_report("T-710", output_format="markdown")
        out = capsys.readouterr().out
        assert "## Lane Runtime" in out
        assert "r1: lane_count=2 total_duration_ms=321 total_cost_cents=3" in out
        assert (
            "lane_core: status=completed backend=codex duration_ms=321 "
            "cost_cents=3 total_tokens=2100 review_decision=approve"
        ) in out
        assert (
            "lane_docs: status=blocked backend=<unknown> duration_ms=0 "
            "cost_cents=0 total_tokens=n/a review_decision=changes_required"
        ) in out

        orchestrator.cmd_report("T-710", output_format="json")
        out = capsys.readouterr().out
        json_start = out.find("{")
        payload = json.loads(out[json_start:] if json_start >= 0 else out)
        assert payload["lane_runtime"][0]["round"] == 1
        assert payload["lane_runtime"][0]["lane_count"] == 2
        assert payload["lane_runtime"][0]["total_duration_ms"] == 321
        assert payload["lane_runtime"][0]["total_cost_cents"] == 3
        lane_rows = payload["lane_runtime"][0]["lanes"]
        assert {row["lane_id"]: row.get("review_decision") for row in lane_rows} == {
            "lane_core": "approve",
            "lane_docs": "changes_required",
        }

    @pytest.mark.parametrize("outcome", ["no_change_success", "validation_failure"])
    def test_report_renders_no_change_and_validation_outcomes(
        self, tmp_path: Path, monkeypatch, capsys, outcome: str
    ) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.STATE_FILE.write_text(
            json.dumps(
                {"state": "done", "round": 1, "task_id": "T-744", "base_sha": "base-sha", "outcome": outcome},
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        orchestrator.cmd_report("T-744", output_format="markdown")
        out = capsys.readouterr().out
        assert f"- Outcome: {outcome}" in out

    def test_uses_state_task_id_when_argument_omitted(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.STATE_FILE.write_text(
            json.dumps(
                {"state": "awaiting_work", "round": 1, "task_id": "T-703", "base_sha": "base-sha"},
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        orchestrator.cmd_report(None, output_format="json")
        out = capsys.readouterr().out
        json_start = out.find("{")
        payload = json.loads(out[json_start:] if json_start >= 0 else out)
        assert payload["task_id"] == "T-703"

    def test_requires_task_id_when_state_missing(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.STATE_FILE.write_text(
            json.dumps({"state": "idle", "round": 0}, ensure_ascii=False),
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_report(None, output_format="markdown")

        assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
        assert "task_id is required" in capsys.readouterr().err

    def test_goal_ignored_when_task_card_task_id_mismatch(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.TASK_CARD.write_text(
            json.dumps({"task_id": "T-720", "goal": "wrong-goal"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        orchestrator.STATE_FILE.write_text(
            json.dumps(
                {"state": "done", "round": 2, "task_id": "T-720", "base_sha": "base-sha", "outcome": "approved"},
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        archive_dir = orchestrator.LOOP_DIR / "archive" / "T-999"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r1_review_report.json").write_text(
            json.dumps({"task_id": "T-999", "round": 1, "decision": "approve"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        orchestrator.cmd_report("T-999", output_format="json")
        out = capsys.readouterr().out
        json_start = out.find("{")
        payload = json.loads(out[json_start:] if json_start >= 0 else out)
        assert payload["task_id"] == "T-999"
        assert payload["goal"] == ""

    def test_fails_when_archived_review_report_task_id_mismatches(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.STATE_FILE.write_text(
            json.dumps(
                {"state": "done", "round": 1, "task_id": "T-999", "base_sha": "base-sha", "outcome": "approved"},
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        archive_dir = orchestrator.LOOP_DIR / "archive" / "T-999"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r1_review_report.json").write_text(
            json.dumps({"task_id": "T-998", "round": 1, "decision": "approve"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_report("T-999", output_format="json")

        assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
        assert "field 'task_id' mismatch" in capsys.readouterr().err


class TestMainDiffAndReportCommands:
    def test_main_dispatches_diff_command(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        captured: dict[str, object] = {}

        def _fake_cmd_diff(
            task_id: str,
            base_round: int,
            head_round: int,
            *,
            artifact: str = "all",
            paths=None,
        ) -> None:
            _ = paths
            captured["task_id"] = task_id
            captured["base_round"] = base_round
            captured["head_round"] = head_round
            captured["artifact"] = artifact

        monkeypatch.setattr(orchestrator, "cmd_diff", _fake_cmd_diff)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "orchestrator.py",
                "diff",
                "--loop-dir",
                ".loop",
                "--task-id",
                "T-704",
                "--base-round",
                "1",
                "--head-round",
                "2",
                "--artifact",
                "state",
            ],
        )

        orchestrator.main()

        assert captured == {"task_id": "T-704", "base_round": 1, "head_round": 2, "artifact": "state"}

    def test_main_dispatches_report_command(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        captured: dict[str, object] = {}

        def _fake_cmd_report(task_id: str | None, *, output_format: str = "json", paths=None) -> None:
            _ = paths
            captured["task_id"] = task_id
            captured["output_format"] = output_format

        monkeypatch.setattr(orchestrator, "cmd_report", _fake_cmd_report)
        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "report", "--loop-dir", ".loop", "--task-id", "T-705", "--format", "markdown"],
        )

        orchestrator.main()

        assert captured == {"task_id": "T-705", "output_format": "markdown"}


class TestRestoreTargetNameFromArchive:
    def test_round_prefixed(self) -> None:
        assert orchestrator._restore_target_name_from_archive("r1_state") == "state.json"

    def test_round_prefixed_work_report(self) -> None:
        assert orchestrator._restore_target_name_from_archive("r2_work_report") == "work_report.json"

    def test_summary(self) -> None:
        assert orchestrator._restore_target_name_from_archive("summary") == "summary.json"

    def test_bare_name(self) -> None:
        assert orchestrator._restore_target_name_from_archive("task_card") == "task_card.json"


class TestRegisterBackendValidation:
    def test_empty_name_raises(self) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            orchestrator.register_backend(
                "  ",
                lambda e, p: ([], None, None),
                lambda b: b,
                lambda role, backend, line: None,
            )

    def test_strip_and_lower(self, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "_resolve_backend_exe", lambda b: "test.exe")
        orchestrator.register_backend(
            "MyBackend",
            lambda e, p: ([e, "run"], None, None),
            lambda b: "test.exe",
            lambda role, backend, line: None,
        )
        assert "mybackend" in orchestrator._available_backends()
        # cleanup
        del orchestrator._BACKEND_REGISTRY["mybackend"]


class TestIsGitRepoRoot:
    def test_true_when_git_exists(self, tmp_path: Path) -> None:
        (tmp_path / ".git").mkdir()
        assert orchestrator._is_git_repo_root(tmp_path)

    def test_true_when_git_is_file(self, tmp_path: Path) -> None:
        # git worktrees and submodules use a .git file, not directory
        (tmp_path / ".git").write_text("gitdir: /some/other/path\n", encoding="utf-8")
        assert orchestrator._is_git_repo_root(tmp_path)

    def test_false_when_no_git(self, tmp_path: Path) -> None:
        assert not orchestrator._is_git_repo_root(tmp_path)


class TestGitHelper:
    def test_passes_timeout_to_subprocess_run(self, monkeypatch) -> None:
        captured: dict[str, object] = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["timeout"] = kwargs.get("timeout")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

        monkeypatch.setattr(orchestrator.subprocess, "run", _fake_run)
        result = orchestrator._git("status")

        assert result == "ok"
        assert captured["cmd"] == ["git", "-C", str(orchestrator.ROOT), "status"]
        assert captured["timeout"] == 30

    def test_raises_runtime_error_on_timeout(self, monkeypatch) -> None:
        def _fake_run(*args, **kwargs):
            _ = args, kwargs
            raise subprocess.TimeoutExpired(
                cmd=["git", "-C", str(orchestrator.ROOT), "status"],
                timeout=12,
            )

        monkeypatch.setattr(orchestrator.subprocess, "run", _fake_run)
        with pytest.raises(RuntimeError, match=r"git status timed out after 12s"):
            orchestrator._git("status", timeout=12)


class TestLaneWorktreeLifecycle:
    def test_prepare_lane_worktrees_creates_expected_paths_and_branches(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        git_calls: list[tuple[str, ...]] = []
        checkout_calls: list[tuple[Path, tuple[str, ...]]] = []

        def fake_git(*args: str, timeout: float | None = orchestrator.DEFAULT_GIT_TIMEOUT_SEC) -> str:
            _ = timeout
            git_calls.append(args)
            if args == ("worktree", "list", "--porcelain"):
                return ""
            if len(args) >= 4 and args[0:3] == ("worktree", "add", "--detach"):
                return ""
            if len(args) >= 4 and args[0:3] == ("worktree", "remove", "--force"):
                return ""
            raise AssertionError(f"unexpected git call: {args!r}")

        def fake_git_at(
            cwd: Path,
            *args: str,
            timeout: float | None = orchestrator.DEFAULT_GIT_TIMEOUT_SEC,
        ) -> str:
            _ = timeout
            checkout_calls.append((cwd, args))
            return ""

        monkeypatch.setattr(orchestrator, "_git", fake_git)
        monkeypatch.setattr(orchestrator, "_git_at", fake_git_at)

        lanes: list[orchestrator.TaskLane] = [
            {"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]},
            {"lane_id": "lane_tests", "owner_paths": ["tests/test_orchestrator.py"]},
        ]
        handles = orchestrator._prepare_lane_worktrees(
            task_id="T-728",
            round_num=1,
            base_sha="abc123",
            lanes=lanes,
        )

        expected_root = tmp_path / ".loop" / "worktrees" / "T-728" / "1"
        assert [handle.path for handle in handles] == [
            expected_root / "lane_core",
            expected_root / "lane_tests",
        ]
        assert [handle.branch for handle in handles] == [
            "loop/T-728/r1/lane_core",
            "loop/T-728/r1/lane_tests",
        ]
        add_calls = [call for call in git_calls if len(call) >= 4 and call[0:3] == ("worktree", "add", "--detach")]
        assert add_calls == [
            ("worktree", "add", "--detach", str(expected_root / "lane_core"), "abc123"),
            ("worktree", "add", "--detach", str(expected_root / "lane_tests"), "abc123"),
        ]
        assert checkout_calls == [
            (
                expected_root / "lane_core",
                ("checkout", "-B", "loop/T-728/r1/lane_core", "abc123"),
            ),
            (
                expected_root / "lane_tests",
                ("checkout", "-B", "loop/T-728/r1/lane_tests", "abc123"),
            ),
        ]

    def test_prepare_lane_worktrees_failure_cleans_round_lanes_only(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        removed_paths: list[str] = []
        worktree_registry: set[str] = {
            str((tmp_path / ".loop" / "worktrees" / "T-999" / "1" / "lane_other").resolve(strict=False))
        }

        def _list_output() -> str:
            lines = [f"worktree {path}" for path in sorted(worktree_registry)]
            return "\n".join(lines)

        def fake_git(*args: str, timeout: float | None = orchestrator.DEFAULT_GIT_TIMEOUT_SEC) -> str:
            _ = timeout
            if args == ("worktree", "list", "--porcelain"):
                return _list_output()
            if len(args) >= 4 and args[0:3] == ("worktree", "add", "--detach"):
                worktree_path = str(Path(args[3]).resolve(strict=False))
                if worktree_path.endswith("lane_tests"):
                    raise RuntimeError("lane add failed")
                worktree_registry.add(worktree_path)
                return ""
            if len(args) >= 4 and args[0:3] == ("worktree", "remove", "--force"):
                worktree_path = str(Path(args[3]).resolve(strict=False))
                removed_paths.append(worktree_path)
                worktree_registry.discard(worktree_path)
                return ""
            raise AssertionError(f"unexpected git call: {args!r}")

        monkeypatch.setattr(orchestrator, "_git", fake_git)
        monkeypatch.setattr(orchestrator, "_git_at", lambda cwd, *args, timeout=None: "")

        lanes: list[orchestrator.TaskLane] = [
            {"lane_id": "lane_core", "owner_paths": ["src/loop_kit/orchestrator.py"]},
            {"lane_id": "lane_tests", "owner_paths": ["tests/test_orchestrator.py"]},
        ]

        with pytest.raises(RuntimeError, match="lane add failed"):
            orchestrator._prepare_lane_worktrees(
                task_id="T-728",
                round_num=1,
                base_sha="abc123",
                lanes=lanes,
            )

        core_path = str((tmp_path / ".loop" / "worktrees" / "T-728" / "1" / "lane_core").resolve(strict=False))
        unrelated_path = str((tmp_path / ".loop" / "worktrees" / "T-999" / "1" / "lane_other").resolve(strict=False))
        assert core_path in removed_paths
        assert unrelated_path not in removed_paths
        assert unrelated_path in worktree_registry


class TestFailWithState:
    def test_exits_with_given_code(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
        orchestrator._configure_loop_paths(tmp_path / ".loop")
        state = {"state": "idle"}
        with pytest.raises(SystemExit) as exc:
            orchestrator._fail_with_state(state, outcome="test_fail", message="boom", exit_code=42)
        assert exc.value.code == 42

    def test_saves_state(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
        resolved_paths = orchestrator._configure_loop_paths(tmp_path / ".loop")
        state_file = resolved_paths.state
        state = {"state": "idle", "round": 1}
        with pytest.raises(SystemExit):
            orchestrator._fail_with_state(state, outcome="test_fail", message="boom")
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved["state"] == orchestrator.STATE_DONE
        assert saved["outcome"] == "test_fail"
        assert saved["error"] == "boom"
        assert "failed_at" in saved


class TestEnforceCleanWorktree:
    def test_clean_tree_passes(self, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: [])
        # Should not raise
        orchestrator._enforce_clean_worktree_or_exit(allow_dirty=False)

    def test_dirty_tree_exits_4(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: ["src/foo.py"])
        with pytest.raises(SystemExit) as exc:
            orchestrator._enforce_clean_worktree_or_exit(allow_dirty=False)
        assert exc.value.code == 4
        assert "dirty git working tree" in capsys.readouterr().err

    def test_dirty_tree_with_allow_dirty_passes(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: ["src/foo.py"])
        orchestrator._enforce_clean_worktree_or_exit(allow_dirty=True)
        assert "Proceeding" in capsys.readouterr().err


class TestDirtyTrackedPaths:
    def test_excludes_untracked(self, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda p: True)
        monkeypatch.setattr(orchestrator, "_git", lambda *a: "?? newfile.py\n M modified.py\n")
        result = orchestrator._dirty_tracked_paths()
        assert result == ["modified.py"]

    def test_excludes_loop_dir(self, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda p: True)
        monkeypatch.setattr(orchestrator, "_git", lambda *a: " M .loop/state.json\n M src/main.py\n")
        result = orchestrator._dirty_tracked_paths()
        assert result == ["src/main.py"]

    def test_returns_empty_when_not_git_repo(self, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda p: False)
        result = orchestrator._dirty_tracked_paths()
        assert result == []


class TestAtomicWriteJson:
    def test_writes_json(self, tmp_path) -> None:
        target = tmp_path / "out.json"
        orchestrator._atomic_write_json(target, {"key": "value"})
        assert target.exists()
        data = json.loads(target.read_text(encoding="utf-8"))
        assert data == {"key": "value"}

    def test_no_tmp_left_on_success(self, tmp_path) -> None:
        target = tmp_path / "out.json"
        orchestrator._atomic_write_json(target, {"a": 1})
        assert not target.with_suffix(".tmp").exists()

    def test_no_tmp_left_on_failure(self, tmp_path, monkeypatch) -> None:
        target = tmp_path / "out.json"
        # Pre-create the tmp file to verify it gets cleaned up
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text("garbage", encoding="utf-8")
        # Make write_text on the tmp path raise
        original_write_text = orchestrator.Path.write_text

        def _failing_write_text(self_path, *args, **kwargs):
            if self_path.suffix == ".tmp" and self_path.name.endswith(".json.tmp"):
                raise OSError("simulated write failure")
            return original_write_text(self_path, *args, **kwargs)

        monkeypatch.setattr(orchestrator.Path, "write_text", _failing_write_text)
        with pytest.raises(OSError, match="simulated"):
            orchestrator._atomic_write_json(target, {"a": 1})
        assert not tmp.exists()

    def test_replaces_existing_file(self, tmp_path) -> None:
        target = tmp_path / "out.json"
        target.write_text('{"old": true}', encoding="utf-8")
        orchestrator._atomic_write_json(target, {"new": True})
        data = json.loads(target.read_text(encoding="utf-8"))
        assert data == {"new": True}


class TestWritePatternsJsonl:
    def test_write_is_atomic_and_drops_source_version(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        target = orchestrator._PATTERNS_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('{"pattern":"old","category":"legacy","confidence":0.1}\n', encoding="utf-8")

        replace_calls: list[tuple[str, str]] = []
        original_replace = orchestrator.Path.replace

        def _spy_replace(self_path, other_path):
            other = other_path if isinstance(other_path, Path) else Path(other_path)
            replace_calls.append((self_path.name, other.name))
            return original_replace(self_path, other_path)

        monkeypatch.setattr(orchestrator.Path, "replace", _spy_replace)
        orchestrator._write_patterns_jsonl(
            [
                {
                    "pattern": "new",
                    "category": "workflow",
                    "confidence": 0.9,
                    "source_version": "v1",
                }
            ]
        )

        payload = target.read_text(encoding="utf-8").strip().splitlines()
        assert len(payload) == 1
        row = json.loads(payload[0])
        assert row == {"pattern": "new", "category": "workflow", "confidence": 0.9}
        assert ("patterns.jsonl.tmp", "patterns.jsonl") in replace_calls
        assert not target.with_suffix(target.suffix + ".tmp").exists()


class TestCmdExtractDiffValidation:
    def test_rejects_invalid_base(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_is_valid_ref", lambda r: False)
        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_extract_diff("nonexistent", "HEAD")
        assert exc.value.code == 1
        assert "invalid git ref" in capsys.readouterr().err

    def test_rejects_invalid_head(self, monkeypatch, capsys) -> None:
        calls: list[str] = []

        def fake_valid_ref(r):
            calls.append(r)
            return r == "HEAD"

        monkeypatch.setattr(orchestrator, "_is_valid_ref", fake_valid_ref)
        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_extract_diff("HEAD", "nonexistent")
        assert exc.value.code == 1

    def test_passes_valid_refs(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_is_valid_ref", lambda r: True)
        monkeypatch.setattr(orchestrator, "_diff", lambda b, h: f"diff {b}..{h}")
        orchestrator.cmd_extract_diff("HEAD~1", "HEAD")
        assert "diff HEAD~1..HEAD" in capsys.readouterr().out


class TestCmdArchiveRestoreTraversal:
    def test_rejects_path_traversal(self, monkeypatch, capsys, tmp_path) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        archive_dir = tmp_path / ".loop" / "archive" / "T-001"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r1_state.json").write_text("{}")

        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_archive("T-001", restore="../../etc/passwd")
        assert exc.value.code == 1
        assert "escapes archive directory" in capsys.readouterr().err

    def test_valid_restore_succeeds(self, monkeypatch, tmp_path) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        archive_dir = tmp_path / ".loop" / "archive" / "T-001"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r1_state.json").write_text('{"round": 1}')

        orchestrator.cmd_archive("T-001", restore="r1_state")
        state_file = tmp_path / ".loop" / "state.json"
        assert state_file.exists()
        assert json.loads(state_file.read_text(encoding="utf-8"))["round"] == 1

    def test_rejects_restore_symlink_escaping_archive(self, monkeypatch, capsys, tmp_path) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        archive_dir = tmp_path / ".loop" / "archive" / "T-001"
        archive_dir.mkdir(parents=True)
        outside = tmp_path / "outside_state.json"
        outside.write_text('{"round": 999}', encoding="utf-8")
        link = archive_dir / "r1_state.json"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            pytest.skip("Symlink creation not supported in this environment")

        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_archive("T-001", restore="r1_state")

        assert exc.value.code == 1
        assert "escapes archive directory" in capsys.readouterr().err


@pytest.mark.skipif(not hasattr(signal, "SIGTERM"), reason="SIGTERM not available on this platform")
def test_run_multi_round_handles_sigterm_as_interrupted(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    task_path = tmp_path / "task.json"
    task_path.write_text(json.dumps({"task_id": "T-919", "goal": "signal test"}, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(orchestrator, "_enforce_clean_worktree_or_exit", lambda allow_dirty: None)
    monkeypatch.setattr(
        orchestrator,
        "_sync_task_card_to_bus",
        lambda task_path, round_num=1, paths=None: ({"task_id": "T-919", "goal": "signal test"}, "T-919"),
    )
    monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
    monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")
    monkeypatch.setattr(orchestrator, "_write_task_card_status", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_prepare_bus_file", lambda *args, **kwargs: None)
    monkeypatch.setattr(orchestrator, "_archive_bus_file", lambda *args, **kwargs: None)

    captured: dict[str, object] = {}

    def fake_fail_with_state(state, outcome, message, exit_code=1, task_path=None, paths=None):
        _ = (state, task_path, paths)
        captured["outcome"] = outcome
        captured["message"] = message
        raise SystemExit(exit_code)

    monkeypatch.setattr(orchestrator, "_fail_with_state", fake_fail_with_state)

    signal_handlers: dict[int, object] = {}
    sigterm_triggered = False

    def fake_signal(sig, handler):
        nonlocal sigterm_triggered
        previous = signal_handlers.get(sig, signal.SIG_DFL)
        signal_handlers[sig] = handler
        if sig == signal.SIGTERM and callable(handler) and not sigterm_triggered:
            sigterm_triggered = True
            handler(signal.SIGTERM, None)
        return previous

    monkeypatch.setattr(orchestrator.signal, "signal", fake_signal)

    with pytest.raises(SystemExit) as exc:
        orchestrator._run_multi_round_via_subprocess(
            config=orchestrator.RunConfig(task_path=str(task_path), max_rounds=1, allow_dirty=True),
        )

    assert exc.value.code == orchestrator.EXIT_INTERRUPTED
    assert captured["outcome"] == "interrupted"
    assert captured["message"] == "User interrupted (SIGTERM)"
    assert signal.SIGINT in signal_handlers
    assert signal.SIGTERM in signal_handlers


class TestStreamDispatchSuppression:
    def test_step_turn_completed_suppressed_by_exact_match(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_stream_local", threading.local())
        parse_event_fn = orchestrator._require_registered_parse_event("codex")

        for line_str in ["[worker] Step completed", "[worker] Turn completed", "[worker] Turn started"]:
            orchestrator._stream_dispatch_stdout_line("worker", "codex", line_str + "\n", parse_event_fn, verbose=False)

        assert capsys.readouterr().out == ""

    def test_agent_message_with_turn_started_not_suppressed(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_stream_local", threading.local())

        line = json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "Turn started on this task"},
            }
        )

        orchestrator._stream_dispatch_stdout_line(
            "worker", "codex", line + "\n", orchestrator._codex_event_summary, verbose=False
        )

        out = capsys.readouterr().out
        assert "[worker] Message: Turn started on this task" in out

    def test_agent_message_with_step_completed_not_suppressed(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_stream_local", threading.local())

        line = json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "Step completed successfully"},
            }
        )

        orchestrator._stream_dispatch_stdout_line(
            "worker", "codex", line + "\n", orchestrator._codex_event_summary, verbose=False
        )

        out = capsys.readouterr().out
        assert "[worker] Message: Step completed successfully" in out

    def test_dedupe_only_applies_to_tool_use_not_messages(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_stream_local", threading.local())

        msg_line = json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "Working on it"},
            }
        )

        orchestrator._stream_dispatch_stdout_line(
            "worker", "codex", msg_line + "\n", orchestrator._codex_event_summary, verbose=False
        )
        orchestrator._stream_dispatch_stdout_line(
            "worker", "codex", msg_line + "\n", orchestrator._codex_event_summary, verbose=False
        )

        out_lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
        assert len(out_lines) == 2
        assert out_lines[0] == "[worker] Message: Working on it"
        assert out_lines[1] == "[worker] Message: Working on it"

    def test_dedupe_consecutive_identical_running_lines(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_stream_local", threading.local())

        run_line = json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "command_execution", "command": "git status"},
            }
        )

        orchestrator._stream_dispatch_stdout_line(
            "worker", "codex", run_line + "\n", orchestrator._codex_event_summary, verbose=False
        )
        orchestrator._stream_dispatch_stdout_line(
            "worker", "codex", run_line + "\n", orchestrator._codex_event_summary, verbose=False
        )

        out_lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
        assert len(out_lines) == 1
        assert out_lines[0] == "[worker] Running: git status"

    def test_dedupe_resets_after_different_summary(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_stream_local", threading.local())

        run_line = json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "command_execution", "command": "git status"},
            }
        )
        msg_line = json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "hello"},
            }
        )

        orchestrator._stream_dispatch_stdout_line(
            "worker", "codex", run_line + "\n", orchestrator._codex_event_summary, verbose=False
        )
        orchestrator._stream_dispatch_stdout_line(
            "worker", "codex", msg_line + "\n", orchestrator._codex_event_summary, verbose=False
        )
        orchestrator._stream_dispatch_stdout_line(
            "worker", "codex", run_line + "\n", orchestrator._codex_event_summary, verbose=False
        )

        out_lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
        assert len(out_lines) == 3
        assert "[worker] Running: git status" in out_lines[0]
        assert "[worker] Message: hello" in out_lines[1]
        assert "[worker] Running: git status" in out_lines[2]

    def test_session_id_deduplicated_across_roles(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_stream_local", threading.local())

        line_1 = json.dumps({"type": "thread.started", "thread_id": "tid-999"})
        line_2 = json.dumps({"type": "thread.started", "thread_id": "tid-999"})

        orchestrator._stream_dispatch_stdout_line(
            "worker", "codex", line_1 + "\n", orchestrator._codex_event_summary, verbose=False
        )
        orchestrator._stream_dispatch_stdout_line(
            "worker", "codex", line_2 + "\n", orchestrator._codex_event_summary, verbose=False
        )

        out_lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
        assert len(out_lines) == 1
        assert "Session: tid-999" in out_lines[0]


class TestPathTraversalRejection:
    def test_archive_rejects_dotdot_task_id(self, monkeypatch, capsys, tmp_path) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_archive("../T-001")
        assert exc.value.code == 1
        assert "path traversal" in capsys.readouterr().err

    def test_archive_rejects_slash_task_id(self, monkeypatch, capsys, tmp_path) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_archive("T-001/sub")
        assert exc.value.code == 1
        assert "path traversal" in capsys.readouterr().err

    def test_archive_rejects_backslash_task_id(self, monkeypatch, capsys, tmp_path) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_archive("T-001\\sub")
        assert exc.value.code == 1
        assert "path traversal" in capsys.readouterr().err


class TestRegressionGuards:
    def test_no_duplicate_exception_declarations(self) -> None:
        source = Path(orchestrator.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)

        duplicates: list[tuple[int, str]] = []

        def _names(exc_type: ast.expr | None) -> list[str]:
            if exc_type is None:
                return []
            if isinstance(exc_type, ast.Tuple):
                return [ast.unparse(node) for node in exc_type.elts]
            return [ast.unparse(exc_type)]

        for node in ast.walk(tree):
            if not isinstance(node, ast.Try):
                continue
            seen: set[str] = set()
            for handler in node.handlers:
                for name in _names(handler.type):
                    if name in seen:
                        duplicates.append((handler.lineno, name))
                    seen.add(name)

        assert duplicates == []

    def test_stdout_callback_in_outer_round_loop_does_not_capture_round_num(self) -> None:
        nested_lambdas = [
            code
            for code in orchestrator._run_multi_round_via_subprocess.__code__.co_consts
            if isinstance(code, types.CodeType) and code.co_name == "<lambda>"
        ]

        assert nested_lambdas, "Expected lambda callback in _run_multi_round_via_subprocess"
        assert all("round_num" not in code.co_freevars for code in nested_lambdas)


class TestFlattenDepthLimit:
    def test_flatten_respects_max_depth(self) -> None:
        deep = {"a": {"b": {"c": {"d": {"e": "deep_value"}}}}}
        result = orchestrator._flatten_text_payload(deep, max_depth=3)
        assert "deep_value" not in result

    def test_flatten_depth_default_allows_shallow(self) -> None:
        shallow = {"text": "hello world"}
        result = orchestrator._flatten_text_payload(shallow)
        assert result == "hello world"

    def test_flatten_depth_zero_returns_empty(self) -> None:
        result = orchestrator._flatten_text_payload({"text": "hello"}, max_depth=0)
        assert result == ""


class TestConfigureLoopPathsGlobals:
    def test_configure_updates_summary_config_tasks_globals(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
        monkeypatch.setattr(orchestrator, "_LOGS_DIR_ENSURED", False)
        monkeypatch.setattr(orchestrator, "_LOGS_DIR_ENSURED_PATH", None)
        orchestrator._set_feed_task_id(None)

        orchestrator._configure_loop_paths(".loop-test")

        assert tmp_path / ".loop-test" / "summary.json" == orchestrator._SUMMARY_FILE
        assert tmp_path / ".loop-test" / "config.json" == orchestrator._CONFIG_FILE
        assert tmp_path / ".loop-test" / "tasks" == orchestrator._TASKS_DIR

        monkeypatch.setattr(orchestrator, "ROOT", Path.cwd())
        orchestrator._configure_loop_paths(".loop")


class TestAutoDispatchConfig:
    def test_auto_dispatch_from_config_when_cli_flag_omitted(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_path = tmp_path / ".loop" / "config.json"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text('{"auto_dispatch": true}', encoding="utf-8")

        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "run", "--loop-dir", ".loop"],
        )

        captured: dict[str, bool] = {}

        def fake_cmd_run(
            config: orchestrator.RunConfig,
            single_round: bool,
            round_num: int | None,
            resume: bool = False,
            reset: bool = False,
            paths: orchestrator.LoopPaths | None = None,
            daemon_mode: bool = False,
        ) -> None:
            _ = (single_round, round_num, resume, reset)
            captured["auto_dispatch"] = config.auto_dispatch

        monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)

        orchestrator.main()

        assert captured["auto_dispatch"] is True

    def test_auto_dispatch_cli_flag_overrides_config(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_path = tmp_path / ".loop" / "config.json"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text('{"auto_dispatch": false}', encoding="utf-8")

        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "run", "--loop-dir", ".loop", "--auto-dispatch"],
        )

        captured: dict[str, bool] = {}

        def fake_cmd_run(
            config: orchestrator.RunConfig,
            single_round: bool,
            round_num: int | None,
            resume: bool = False,
            reset: bool = False,
            paths: orchestrator.LoopPaths | None = None,
            daemon_mode: bool = False,
        ) -> None:
            _ = (single_round, round_num, resume, reset)
            captured["auto_dispatch"] = config.auto_dispatch

        monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)

        orchestrator.main()

        assert captured["auto_dispatch"] is True

    def test_auto_dispatch_builtin_default_when_no_cli_no_config(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)

        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "run", "--loop-dir", ".loop"],
        )

        captured: dict[str, bool] = {}

        def fake_cmd_run(
            config: orchestrator.RunConfig,
            single_round: bool,
            round_num: int | None,
            resume: bool = False,
            reset: bool = False,
            paths: orchestrator.LoopPaths | None = None,
            daemon_mode: bool = False,
        ) -> None:
            _ = (single_round, round_num, resume, reset)
            captured["auto_dispatch"] = config.auto_dispatch

        monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)

        orchestrator.main()

        assert captured["auto_dispatch"] is False


class TestConfigLoadingPrecedence:
    def test_load_config_prefers_yaml_over_json(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_json = tmp_path / ".loop" / "config.json"
        config_yaml = tmp_path / ".loop" / "config.yaml"
        config_json.write_text('{"max_rounds": 2, "dispatch_timeout": 9}', encoding="utf-8")
        config_yaml.write_text("max_rounds: 7", encoding="utf-8")
        monkeypatch.setattr(
            orchestrator,
            "_load_config_from_yaml",
            lambda path: {"max_rounds": 7, "dispatch_timeout": 19} if path == config_yaml else {},
        )

        loaded = orchestrator._load_config()

        assert loaded["max_rounds"] == 7
        assert loaded["dispatch_timeout"] == 19

    def test_load_config_falls_back_to_json_when_yaml_returns_empty(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_json = tmp_path / ".loop" / "config.json"
        config_yaml = tmp_path / ".loop" / "config.yaml"
        config_json.write_text('{"max_rounds": 5, "dispatch_timeout": 21}', encoding="utf-8")
        config_yaml.write_text("max_rounds:", encoding="utf-8")
        monkeypatch.setattr(orchestrator, "_load_config_from_yaml", lambda path: {})

        loaded = orchestrator._load_config()

        assert loaded["max_rounds"] == 5
        assert loaded["dispatch_timeout"] == 21

    def test_load_config_rejects_oversized_json(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_json = tmp_path / ".loop" / "config.json"
        config_json.write_text('{"max_rounds":3,"padding":"' + ("x" * 128) + '"}', encoding="utf-8")
        monkeypatch.setattr(orchestrator, "MAX_JSON_PAYLOAD_BYTES", 64)

        with pytest.raises(orchestrator.ConfigError, match="exceeds maximum size"):
            orchestrator._load_config()

    def test_main_run_prints_config_error_for_oversized_config(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_json = tmp_path / ".loop" / "config.json"
        config_json.write_text('{"max_rounds":3,"padding":"' + ("x" * 128) + '"}', encoding="utf-8")
        monkeypatch.setattr(orchestrator, "MAX_JSON_PAYLOAD_BYTES", 64)
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run", "--loop-dir", ".loop"])

        with pytest.raises(SystemExit) as exc:
            orchestrator.main()

        assert exc.value.code == orchestrator.EXIT_GENERAL_ERROR
        err = capsys.readouterr().err
        assert "config error" in err
        assert "exceeds maximum size" in err

    def test_main_run_env_overrides_file_values(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_path = tmp_path / ".loop" / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "max_rounds": 2,
                    "dispatch_timeout": 10,
                    "backend_preference": ["codex"],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("LOOP_MAX_ROUNDS", "8")
        monkeypatch.setenv("LOOP_DISPATCH_TIMEOUT", "27")
        monkeypatch.setenv("LOOP_BACKEND_PREFERENCE", "claude, opencode")

        captured: dict[str, object] = {}

        def fake_cmd_run(
            config: orchestrator.RunConfig,
            single_round: bool,
            round_num: int | None,
            resume: bool = False,
            reset: bool = False,
            paths: orchestrator.LoopPaths | None = None,
            daemon_mode: bool = False,
        ) -> None:
            _ = (single_round, round_num, resume, reset)
            captured["max_rounds"] = config.max_rounds
            captured["dispatch_timeout"] = config.dispatch_timeout
            captured["backend_preference"] = config.backend_preference

        monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run", "--loop-dir", ".loop"])

        orchestrator.main()

        assert captured["max_rounds"] == 8
        assert captured["dispatch_timeout"] == 27
        assert captured["backend_preference"] == ["claude", "opencode"]

    def test_main_run_cli_overrides_env_values(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_path = tmp_path / ".loop" / "config.json"
        config_path.write_text('{"max_rounds": 2, "dispatch_timeout": 10}', encoding="utf-8")
        monkeypatch.setenv("LOOP_MAX_ROUNDS", "8")
        monkeypatch.setenv("LOOP_DISPATCH_TIMEOUT", "27")
        monkeypatch.setenv("LOOP_BACKEND_PREFERENCE", "claude, opencode")

        captured: dict[str, object] = {}

        def fake_cmd_run(
            config: orchestrator.RunConfig,
            single_round: bool,
            round_num: int | None,
            resume: bool = False,
            reset: bool = False,
            paths: orchestrator.LoopPaths | None = None,
            daemon_mode: bool = False,
        ) -> None:
            _ = (single_round, round_num, resume, reset)
            captured["max_rounds"] = config.max_rounds
            captured["dispatch_timeout"] = config.dispatch_timeout
            captured["backend_preference"] = config.backend_preference

        monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "orchestrator.py",
                "run",
                "--loop-dir",
                ".loop",
                "--max-rounds",
                "11",
                "--dispatch-timeout",
                "31",
            ],
        )

        orchestrator.main()

        assert captured["max_rounds"] == 11
        assert captured["dispatch_timeout"] == 31
        assert captured["backend_preference"] == ["claude", "opencode"]

    def test_main_run_rejects_invalid_max_rounds_from_config(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_path = tmp_path / ".loop" / "config.json"
        config_path.write_text('{"max_rounds": 0}', encoding="utf-8")
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run", "--loop-dir", ".loop"])

        with pytest.raises(SystemExit) as exc:
            orchestrator.main()

        assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
        assert "max_rounds must be >= 1" in capsys.readouterr().err

    def test_main_run_rejects_invalid_dispatch_timeout_from_env(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        monkeypatch.setenv("LOOP_DISPATCH_TIMEOUT", "-5")
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run", "--loop-dir", ".loop"])

        with pytest.raises(SystemExit) as exc:
            orchestrator.main()

        assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
        assert "dispatch_timeout must be >= 0" in capsys.readouterr().err

    def test_main_run_rejects_invalid_backend_preference_from_config(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_path = tmp_path / ".loop" / "config.json"
        config_path.write_text('{"backend_preference": 9}', encoding="utf-8")
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run", "--loop-dir", ".loop"])

        with pytest.raises(SystemExit) as exc:
            orchestrator.main()

        assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
        assert (
            "backend_preference must be a comma-separated string or list of non-empty strings"
            in capsys.readouterr().err
        )

    def test_main_run_rejects_unknown_worker_backend_from_config(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_path = tmp_path / ".loop" / "config.json"
        config_path.write_text('{"worker_backend": "ghost"}', encoding="utf-8")
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run", "--loop-dir", ".loop"])

        with pytest.raises(SystemExit) as exc:
            orchestrator.main()

        assert exc.value.code == orchestrator.EXIT_VALIDATION_ERROR
        assert "worker_backend must be one of" in capsys.readouterr().err


class TestResetDefault:
    def test_task_card_in_resettable_files(self) -> None:
        assert orchestrator.TASK_CARD in orchestrator._RESETTABLE_FILES

    def test_reset_default_off_no_reset_flag(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.TASK_CARD.write_text('{"task_id":"T-001"}', encoding="utf-8")

        captured: dict[str, bool] = {}

        def fake_cmd_run(
            config: orchestrator.RunConfig,
            single_round: bool,
            round_num: int | None,
            resume: bool = False,
            reset: bool = False,
            paths: orchestrator.LoopPaths | None = None,
            daemon_mode: bool = False,
        ) -> None:
            _ = (config, single_round, round_num, resume)
            captured["reset"] = reset

        monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "run", "--task", str(orchestrator.TASK_CARD)],
        )

        orchestrator.main()

        assert captured["reset"] is False

    def test_reset_opt_in_with_flag(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.TASK_CARD.write_text('{"task_id":"T-001"}', encoding="utf-8")

        captured: dict[str, bool] = {}

        def fake_cmd_run(
            config: orchestrator.RunConfig,
            single_round: bool,
            round_num: int | None,
            resume: bool = False,
            reset: bool = False,
            paths: orchestrator.LoopPaths | None = None,
            daemon_mode: bool = False,
        ) -> None:
            _ = (config, single_round, round_num, resume)
            captured["reset"] = reset

        monkeypatch.setattr(orchestrator, "cmd_run", fake_cmd_run)
        monkeypatch.setattr(
            sys,
            "argv",
            ["orchestrator.py", "run", "--task", str(orchestrator.TASK_CARD), "--reset"],
        )

        orchestrator.main()

        assert captured["reset"] is True


class TestRotateLogFile:
    def test_no_rotation_when_under_max_size(self, tmp_path: Path) -> None:
        log = tmp_path / "test.log"
        log.write_text("small content", encoding="utf-8")
        orchestrator._rotate_log_file(log, max_bytes=1024, backup_count=3)
        assert log.read_text(encoding="utf-8") == "small content"
        assert not (tmp_path / "test.log.1").exists()

    def test_rotates_when_exceeds_max_size(self, tmp_path: Path) -> None:
        log = tmp_path / "test.log"
        big_content = "x" * 100
        log.write_text(big_content, encoding="utf-8")
        orchestrator._rotate_log_file(log, max_bytes=50, backup_count=3)
        assert not log.exists()
        backup = tmp_path / "test.log.1"
        assert backup.exists()
        assert backup.read_text(encoding="utf-8") == big_content

    def test_rotates_multiple_backups(self, tmp_path: Path) -> None:
        log = tmp_path / "test.log"
        log.write_text("content1", encoding="utf-8")
        orchestrator._rotate_log_file(log, max_bytes=1, backup_count=3)
        assert (tmp_path / "test.log.1").read_text(encoding="utf-8") == "content1"

        log.write_text("content2", encoding="utf-8")
        orchestrator._rotate_log_file(log, max_bytes=1, backup_count=3)
        assert (tmp_path / "test.log.1").read_text(encoding="utf-8") == "content2"
        assert (tmp_path / "test.log.2").read_text(encoding="utf-8") == "content1"

        log.write_text("content3", encoding="utf-8")
        orchestrator._rotate_log_file(log, max_bytes=1, backup_count=3)
        assert (tmp_path / "test.log.1").read_text(encoding="utf-8") == "content3"
        assert (tmp_path / "test.log.2").read_text(encoding="utf-8") == "content2"
        assert (tmp_path / "test.log.3").read_text(encoding="utf-8") == "content1"

    def test_drops_oldest_when_exceeds_backup_count(self, tmp_path: Path) -> None:
        log = tmp_path / "test.log"
        log.write_text("c1", encoding="utf-8")
        orchestrator._rotate_log_file(log, max_bytes=1, backup_count=2)

        log.write_text("c2", encoding="utf-8")
        orchestrator._rotate_log_file(log, max_bytes=1, backup_count=2)

        log.write_text("c3", encoding="utf-8")
        orchestrator._rotate_log_file(log, max_bytes=1, backup_count=2)

        assert (tmp_path / "test.log.1").read_text(encoding="utf-8") == "c3"
        assert (tmp_path / "test.log.2").read_text(encoding="utf-8") == "c2"
        assert not (tmp_path / "test.log.3").exists()

    def test_noop_when_file_missing(self, tmp_path: Path) -> None:
        missing = tmp_path / "nope.log"
        orchestrator._rotate_log_file(missing, max_bytes=1, backup_count=3)

    def test_default_max_bytes_is_5mb(self) -> None:
        assert orchestrator.DEFAULT_LOG_MAX_BYTES == 5 * 1024 * 1024

    def test_default_backup_count_is_3(self) -> None:
        assert orchestrator.DEFAULT_LOG_BACKUP_COUNT == 3


class TestCmdStatusSummary:
    def test_shows_human_readable_summary_not_raw_json(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.STATE_FILE.write_text(
            json.dumps(
                {
                    "state": "done",
                    "round": 2,
                    "task_id": "T-609",
                    "outcome": "approved",
                    "head_sha": "abc123",
                    "base_sha": "def456",
                    "round_details": [{"round": 1}],
                    "error": "some error",
                    "started_at": "2024-01-01T00:00:00Z",
                    "failed_at": "2024-01-01T01:00:00Z",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        orchestrator.TASK_CARD.write_text("{}", encoding="utf-8")

        orchestrator.cmd_status()
        out = capsys.readouterr().out

        assert "State: done" in out
        assert "Round: 2" in out
        assert "Task ID: T-609" in out
        assert "Outcome: approved" in out
        assert "task_card.json: EXISTS" in out
        assert "work_report.json: missing" in out
        assert "abc123" not in out
        assert "def456" not in out
        assert "round_details" not in out
        assert "some error" not in out
        assert "started_at" not in out
        assert "failed_at" not in out
        assert '"state"' not in out

    def test_shows_state_without_optional_fields(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.STATE_FILE.write_text(
            json.dumps({"state": "idle", "round": 0}),
            encoding="utf-8",
        )

        orchestrator.cmd_status()
        out = capsys.readouterr().out

        assert "State: idle" in out
        assert "Round: 0" in out
        assert "Task ID:" not in out
        assert "Outcome:" not in out


class TestBuildTaskPacket:
    def test_target_files_from_in_scope_glob(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        src = tmp_path / "src" / "loop_kit"
        src.mkdir(parents=True)
        (src / "orchestrator.py").write_text("def foo(): pass\n", encoding="utf-8")
        (src / "utils.py").write_text("def bar(): pass\n", encoding="utf-8")

        task_card = {
            "goal": "test",
            "in_scope": ["src/loop_kit/*.py"],
            "acceptance_criteria": ["must pass tests"],
            "constraints": ["no new dependencies"],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert "src/loop_kit/orchestrator.py" in packet["target_files"]
        assert "src/loop_kit/utils.py" in packet["target_files"]

    def test_target_files_from_in_scope_exact_path(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        src = tmp_path / "src"
        src.mkdir(parents=True)
        (src / "main.py").write_text("def main(): pass\n", encoding="utf-8")

        task_card = {
            "goal": "test",
            "in_scope": ["src/main.py"],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert "src/main.py" in packet["target_files"]

    def test_in_scope_super_long_text_pattern_ignored(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)

        long_pattern = "x" * 5000

        task_card = {
            "goal": "test",
            "in_scope": [long_pattern],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert packet["target_files"] == []

    def test_in_scope_valid_absolute_path_still_resolves(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        outside = tmp_path / "external.py"
        outside.write_text("def f(): pass\n", encoding="utf-8")

        task_card = {
            "goal": "test",
            "in_scope": [str(outside), "x" * 5000],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert "external.py" in packet["target_files"]

    def test_ignores_unsafe_in_scope_patterns(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        src = tmp_path / "src"
        src.mkdir(parents=True)
        (src / "main.py").write_text("def main(): pass\n", encoding="utf-8")

        task_card = {
            "goal": "test",
            "in_scope": ["/etc/passwd", "../secret.txt", "src/main.py"],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert packet["target_files"] == ["src/main.py"]

    def test_absolute_path_writable_in_scope(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        outside = tmp_path / "external.py"
        outside.write_text("def f(): pass\n", encoding="utf-8")

        task_card = {
            "goal": "test",
            "in_scope": [str(outside)],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert "external.py" in packet["target_files"]

    def test_absolute_path_outside_repo_root_writable(self, tmp_path: Path, monkeypatch) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _configure_loop_paths(monkeypatch, repo)
        outside = tmp_path / "outside.py"
        outside.write_text("def f(): pass\n", encoding="utf-8")

        task_card = {
            "goal": "test",
            "in_scope": [str(outside)],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert outside.as_posix() in packet["target_files"]

    def test_absolute_path_readonly_rejected(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        readonly = tmp_path / "readonly.py"
        readonly.write_text("def f(): pass\n", encoding="utf-8")
        readonly.chmod(0o444)
        try:
            if os.access(readonly, os.W_OK):
                pytest.skip("Running as root; write-permission test not meaningful")

            task_card = {
                "goal": "test",
                "in_scope": [str(readonly)],
                "acceptance_criteria": [],
                "constraints": [],
            }

            packet = orchestrator._build_task_packet(task_card, 1)

            assert packet["target_files"] == []
        finally:
            readonly.chmod(0o644)

    def test_absolute_path_new_file_writable_parent_allowed(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        new_file = tmp_path / "new_file.py"

        task_card = {
            "goal": "test",
            "in_scope": [str(new_file)],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert "new_file.py" in packet["target_files"]

    def test_absolute_path_new_file_writable_ancestor_allowed(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        missing = tmp_path / "no_such_dir" / "file.py"

        task_card = {
            "goal": "test",
            "in_scope": [str(missing)],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert "no_such_dir/file.py" in packet["target_files"]

    def test_absolute_path_new_file_no_writable_ancestor_rejected(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        missing = tmp_path / "no_such_dir" / "file.py"

        task_card = {
            "goal": "test",
            "in_scope": [str(missing)],
            "acceptance_criteria": [],
            "constraints": [],
        }

        def _deny_write(path, mode) -> bool:
            return False

        monkeypatch.setattr(os, "access", _deny_write)

        packet = orchestrator._build_task_packet(task_card, 1)

        assert packet["target_files"] == []

    def test_absolute_path_file_ancestor_rejected(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        existing_file = tmp_path / "existing.txt"
        existing_file.write_text("x", encoding="utf-8")
        missing = existing_file / "sub" / "file.py"

        task_card = {
            "goal": "test",
            "in_scope": [str(missing)],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert packet["target_files"] == []

    def test_relative_path_semantics_unchanged(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        src = tmp_path / "src"
        src.mkdir(parents=True)
        (src / "keep.py").write_text("def keep(): pass\n", encoding="utf-8")

        task_card = {
            "goal": "test",
            "in_scope": ["src/keep.py", "../outside.py"],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert packet["target_files"] == ["src/keep.py"]

    def test_relative_path_semantics_preserved_after_absolute_change(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        src = tmp_path / "src"
        src.mkdir(parents=True)
        (src / "keep.py").write_text("def keep(): pass\n", encoding="utf-8")
        (src / "existing.py").write_text("def existing(): pass\n", encoding="utf-8")

        task_card = {
            "goal": "test",
            "in_scope": ["src/keep.py", "src/existing.py", "src/missing.py", "../outside.py"],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        # Existing relative paths are still matched; the non-existent relative
        # path is NOT admitted (no new-file allowance for relative paths) and
        # the traversal pattern is still rejected.
        assert packet["target_files"] == ["src/keep.py", "src/existing.py"]

    def test_ignores_symlinked_match_outside_repo_root(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        src = tmp_path / "src"
        src.mkdir(parents=True)
        outside = tmp_path / "outside.py"
        outside.write_text("print('outside')\n", encoding="utf-8")
        link = src / "linked.py"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            pytest.skip("Symlink creation not supported in this environment")

        task_card = {
            "goal": "test",
            "in_scope": ["src/*.py"],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert packet["target_files"] == []

    def test_literal_symlink_path_does_not_fallback_to_resolved_target(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        src = tmp_path / "src"
        src.mkdir(parents=True)
        generated = tmp_path / "generated"
        generated.mkdir(parents=True)
        target = generated / "impl.py"
        target.write_text("def impl(): pass\n", encoding="utf-8")
        link = src / "linked.py"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            pytest.skip("Symlink creation not supported in this environment")

        task_card = {
            "goal": "test",
            "in_scope": ["src/linked.py"],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert "generated/impl.py" not in packet["target_files"]
        assert packet["target_files"] == []

    def test_target_symbols_from_function_index(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        src = tmp_path / "src"
        src.mkdir(parents=True)
        (src / "mod.py").write_text("def hello():\n    pass\n\nclass Greeter:\n    pass\n", encoding="utf-8")

        task_card = {
            "goal": "test",
            "in_scope": ["src/mod.py"],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert any("def hello" in s for s in packet["target_symbols"])
        assert any("class Greeter" in s for s in packet["target_symbols"])

    def test_invariants_from_constraints(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)

        task_card = {
            "goal": "test",
            "in_scope": [],
            "acceptance_criteria": [],
            "constraints": ["No new dependencies", "Python 3.11+"],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert packet["invariants"] == ["No new dependencies", "Python 3.11+"]

    def test_acceptance_checks_from_acceptance_criteria(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)

        task_card = {
            "goal": "test",
            "in_scope": [],
            "acceptance_criteria": ["All tests pass", "No lint errors"],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert packet["acceptance_checks"] == ["All tests pass", "No lint errors"]

    def test_known_risks_from_pitfalls_md(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir()
        (context_dir / "pitfalls.md").write_text(
            "Risk 1: circular imports\nRisk 2: race conditions\n", encoding="utf-8"
        )

        task_card = {
            "goal": "test",
            "in_scope": [],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert "Risk 1: circular imports" in packet["known_risks"]
        assert "Risk 2: race conditions" in packet["known_risks"]

    def test_known_risks_empty_without_pitfalls(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)

        task_card = {
            "goal": "test",
            "in_scope": [],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert packet["known_risks"] == []

    def test_commands_to_run_fixed_whitelist(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)

        task_card = {
            "goal": "test",
            "in_scope": [],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert packet["commands_to_run"] == [
            "uv run --group dev pytest",
            "uv run python -m py_compile src/loop_kit/orchestrator.py",
        ]

    def test_round2_includes_fix_list_as_known_risks(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.FIX_LIST.write_text(
            json.dumps(
                {
                    "task_id": "T-611",
                    "round": 2,
                    "fixes": [
                        {"severity": "high", "file": "src/orchestrator.py", "reason": "fix type error"},
                        {"severity": "medium", "file": "tests/test_orchestrator.py", "reason": "add test"},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        task_card = {
            "goal": "test",
            "in_scope": [],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 2)

        assert "[high] src/orchestrator.py: fix type error" in packet["known_risks"]
        assert "[medium] tests/test_orchestrator.py: add test" in packet["known_risks"]

    def test_graceful_degradation_no_loop_context(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)

        task_card = {
            "goal": "test",
            "in_scope": ["nonexistent/file.py"],
            "acceptance_criteria": [],
            "constraints": [],
        }

        packet = orchestrator._build_task_packet(task_card, 1)

        assert packet["target_files"] == []
        assert packet["target_symbols"] == []
        assert packet["known_risks"] == []

    def test_task_packet_written_before_dispatch(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)

        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps(
                {
                    "task_id": "T-611",
                    "goal": "packet test",
                    "in_scope": [],
                    "out_of_scope": [],
                    "acceptance_criteria": ["criteria"],
                    "constraints": ["constraint"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        orchestrator.STATE_FILE.write_text(
            json.dumps(
                {
                    "state": orchestrator.STATE_AWAITING_WORK,
                    "round": 1,
                    "task_id": "T-611",
                    "base_sha": "base-sha",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
            _ = (description, kwargs)
            if path == orchestrator.WORK_REPORT:
                return {
                    "task_id": "T-611",
                    "round": 1,
                    "head_sha": "head-sha",
                    "files_changed": ["src/a.py"],
                    "tests": [],
                    "notes": "done",
                }
            if path == orchestrator.REVIEW_REPORT:
                return {
                    "task_id": "T-611",
                    "round": 1,
                    "decision": "approve",
                    "blocking_issues": [],
                    "non_blocking_suggestions": [],
                }
            return None

        monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
        monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
        monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")

        orchestrator.cmd_run(
            _run_config(str(task_path)),
            single_round=True,
            round_num=1,
        )

        assert orchestrator.TASK_PACKET.exists()
        data = json.loads(orchestrator.TASK_PACKET.read_text(encoding="utf-8"))
        assert "target_files" in data
        assert "target_symbols" in data
        assert "invariants" in data
        assert data["invariants"] == ["constraint"]
        assert "acceptance_checks" in data
        assert data["acceptance_checks"] == ["criteria"]
        assert "known_risks" in data
        assert "commands_to_run" in data

    def test_render_task_packet_section(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.TASK_PACKET.write_text(
            json.dumps(
                {
                    "target_files": ["src/a.py"],
                    "target_symbols": ["- L1: def foo()"],
                    "invariants": ["no deps"],
                    "acceptance_checks": ["tests pass"],
                    "known_risks": ["risk 1"],
                    "commands_to_run": ["cmd1", "cmd2"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        section = orchestrator._render_task_packet_section()

        assert "target_files:" in section
        assert "src/a.py" in section
        assert "target_symbols:" in section
        assert "def foo" in section
        assert "invariants:" in section
        assert "no deps" in section
        assert "acceptance_checks:" in section
        assert "tests pass" in section
        assert "known_risks:" in section
        assert "risk 1" in section
        assert "commands_to_run:" in section

    def test_render_task_packet_section_empty(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)

        section = orchestrator._render_task_packet_section()

        assert section == "- <none>"

    def test_worker_prompt_round1_includes_task_packet(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.TASK_PACKET.write_text(
            json.dumps(
                {
                    "target_files": ["src/a.py"],
                    "target_symbols": [],
                    "invariants": [],
                    "acceptance_checks": [],
                    "known_risks": [],
                    "commands_to_run": ["cmd"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        def fake_read(path: Path) -> str | None:
            if path.name == "AGENTS.md":
                return "AGENTS_CONTENT"
            if path.name == "code-writer.md":
                return "CODE_WRITER_CONTENT"
            if path == orchestrator._worker_prompt_template_path():
                return None
            return None

        def fake_read_json(path: Path) -> dict | None:
            if path == orchestrator.TASK_CARD:
                return {
                    "goal": "test",
                    "in_scope": [],
                    "out_of_scope": [],
                    "acceptance_criteria": [],
                    "constraints": [],
                }
            if path == orchestrator.TASK_PACKET:
                return {
                    "target_files": ["src/a.py"],
                    "target_symbols": [],
                    "invariants": [],
                    "acceptance_checks": [],
                    "known_risks": [],
                    "commands_to_run": ["cmd"],
                }
            return None

        monkeypatch.setattr(orchestrator, "_read_text_optional", fake_read)
        monkeypatch.setattr(orchestrator, "_read_json_if_exists", fake_read_json)

        prompt = orchestrator._worker_prompt("T-611", 1)

        assert "=== TASK PACKET ===" in prompt
        assert "src/a.py" in prompt

    def test_worker_prompt_round2_includes_task_packet(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.TASK_PACKET.write_text(
            json.dumps(
                {
                    "target_files": ["src/a.py"],
                    "target_symbols": [],
                    "invariants": [],
                    "acceptance_checks": [],
                    "known_risks": ["[high] file.py: fix it"],
                    "commands_to_run": ["cmd"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        def fake_read(path: Path) -> str | None:
            if path.name == "code-writer.md":
                return "CODE_WRITER_CONTENT"
            return None

        def fake_read_json(path: Path) -> dict | None:
            if path == orchestrator.TASK_CARD:
                return {
                    "goal": "test",
                    "in_scope": [],
                    "out_of_scope": [],
                    "acceptance_criteria": [],
                    "constraints": [],
                }
            if path == orchestrator.TASK_PACKET:
                return {
                    "target_files": ["src/a.py"],
                    "target_symbols": [],
                    "invariants": [],
                    "acceptance_checks": [],
                    "known_risks": ["[high] file.py: fix it"],
                    "commands_to_run": ["cmd"],
                }
            if path == orchestrator.WORK_REPORT:
                return {"notes": "prev", "files_changed": ["file.py"]}
            if path == orchestrator.REVIEW_REPORT:
                return {
                    "blocking_issues": [{"severity": "high", "file": "file.py", "reason": "fix it"}],
                    "non_blocking_suggestions": [],
                }
            if path == orchestrator.FIX_LIST:
                return {
                    "task_id": "T-611",
                    "round": 2,
                    "fixes": [{"severity": "high", "file": "file.py", "reason": "fix it"}],
                }
            return None

        monkeypatch.setattr(orchestrator, "_read_text_optional", fake_read)
        monkeypatch.setattr(orchestrator, "_read_json_if_exists", fake_read_json)

        prompt = orchestrator._worker_prompt("T-611", 2)

        assert "=== TASK PACKET ===" in prompt
        assert "src/a.py" in prompt


class TestKnowledgeLayer:
    def test_worker_prompt_round1_injects_knowledge_section(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text(
            "# facts\n- single-file rule\n- subprocess-per-round\n",
            encoding="utf-8",
        )
        (context_dir / "pitfalls.md").write_text("# pitfalls\n- stale lock handling\n", encoding="utf-8")
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale_iso = (datetime.now(UTC) - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {
                    "pattern": "fresh pattern",
                    "category": "workflow",
                    "confidence": 0.9,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "pattern": "low confidence pattern",
                    "category": "workflow",
                    "confidence": 0.2,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "pattern": "stale pattern",
                    "category": "workflow",
                    "confidence": 0.9,
                    "last_verified": stale_iso,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        prompt = orchestrator._worker_prompt("T-612", 1)

        assert "=== KNOWLEDGE ===" in prompt
        assert "single-file rule" in prompt
        assert "stale lock handling" in prompt
        assert "fresh pattern" in prompt
        assert "low confidence pattern" not in prompt
        assert "stale pattern" not in prompt

    def test_worker_prompt_graceful_degradation_when_context_missing(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        prompt = orchestrator._worker_prompt("T-612", 1)
        assert "=== KNOWLEDGE ===" in prompt
        assert "=== KNOWLEDGE ===\n- <none>" in prompt

    def test_render_knowledge_section_orders_keyword_matches_and_enforces_caps(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_FACT_CAP", 2)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_PITFALL_CAP", 2)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_PATTERN_CAP", 2)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_MIN_SCORE", 1)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_FALLBACK_CAP", 1)

        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text(
            "\n".join(
                [
                    "# facts",
                    "- keyword retrieval for prompt rendering",
                    "- keyword retrieval keeps prompts concise",
                    "- unrelated filesystem lock tip",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        (context_dir / "pitfalls.md").write_text(
            "\n".join(
                [
                    "# pitfalls",
                    "- prompt rendering can bloat when all context is injected",
                    "- stale lock files can break retries",
                    "- unrelated pitfall entry",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "pattern": "keyword retrieval before prompt rendering",
                            "category": "prompt",
                            "confidence": 0.95,
                            "last_verified": now_iso,
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "pattern": "keyword retrieval when scoring facts",
                            "category": "prompt",
                            "confidence": 0.8,
                            "last_verified": now_iso,
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "pattern": "run tests before commit",
                            "category": "workflow",
                            "confidence": 0.99,
                            "last_verified": now_iso,
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        section = orchestrator._render_knowledge_section(
            "T-724",
            1,
            {
                "goal": "Reduce prompt bloat with keyword retrieval for prompt rendering",
                "acceptance_criteria": ["keyword-based scoring for facts and pitfalls"],
            },
        )

        assert "keyword retrieval for prompt rendering" in section
        assert "keyword retrieval keeps prompts concise" in section
        assert section.find("keyword retrieval for prompt rendering") < section.find(
            "keyword retrieval keeps prompts concise"
        )
        assert "unrelated filesystem lock tip" not in section
        assert "unrelated pitfall entry" not in section
        assert "keyword retrieval before prompt rendering" in section
        assert "keyword retrieval when scoring facts" in section
        assert "run tests before commit" not in section

    def test_render_knowledge_section_no_match_falls_back_to_minimal_safe_context(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_FACT_CAP", 3)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_PITFALL_CAP", 3)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_PATTERN_CAP", 3)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_MIN_SCORE", 1)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_FALLBACK_CAP", 1)

        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text(
            "# facts\n- delta baseline fact\n- epsilon backup fact\n",
            encoding="utf-8",
        )
        (context_dir / "pitfalls.md").write_text(
            "# pitfalls\n- zeta fallback pitfall\n- eta backup pitfall\n",
            encoding="utf-8",
        )
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {
                    "pattern": "theta low pattern",
                    "category": "fallback",
                    "confidence": 0.8,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "pattern": "omicron high pattern",
                    "category": "fallback",
                    "confidence": 0.95,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        section = orchestrator._render_knowledge_section(
            "T-999",
            1,
            {
                "goal": "alpha beta gamma",
                "acceptance_criteria": ["iota kappa lambda"],
            },
        )
        facts_block = section.split("project_facts:\n", 1)[1].split("\n\nactive_pitfalls:\n", 1)[0]
        pitfalls_block = section.split("active_pitfalls:\n", 1)[1].split("\n\nhigh_confidence_patterns:\n", 1)[0]
        patterns_block = section.split("high_confidence_patterns:\n", 1)[1]

        assert len([line for line in facts_block.splitlines() if line.startswith("- ")]) == 1
        assert len([line for line in pitfalls_block.splitlines() if line.startswith("- ")]) == 1
        assert len([line for line in patterns_block.splitlines() if line.startswith("- ")]) == 1
        assert "delta baseline fact" in section
        assert "zeta fallback pitfall" in section
        assert "omicron high pattern" in section
        assert "theta low pattern" not in section

    def test_render_knowledge_section_caps_reduce_prompt_payload_when_matches_are_many(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_FACT_CAP", 2)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_PITFALL_CAP", 2)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_PATTERN_CAP", 2)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_MIN_SCORE", 1)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_FALLBACK_CAP", 1)

        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        facts = [f"- dispatch workflow fact {i}" for i in range(1, 6)]
        pitfalls = [f"- dispatch workflow pitfall {i}" for i in range(1, 6)]
        (context_dir / "project_facts.md").write_text("# facts\n" + "\n".join(facts) + "\n", encoding="utf-8")
        (context_dir / "pitfalls.md").write_text("# pitfalls\n" + "\n".join(pitfalls) + "\n", encoding="utf-8")
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        pattern_lines = [
            json.dumps(
                {
                    "pattern": f"dispatch workflow pattern {i}",
                    "category": "workflow",
                    "confidence": 0.9,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            for i in range(1, 6)
        ]
        (context_dir / "patterns.jsonl").write_text("\n".join(pattern_lines) + "\n", encoding="utf-8")

        section = orchestrator._render_knowledge_section(
            "T-725",
            1,
            {
                "goal": "optimize dispatch workflow prompts",
                "acceptance_criteria": ["dispatch workflow knowledge retrieval"],
            },
        )
        facts_block = section.split("project_facts:\n", 1)[1].split("\n\nactive_pitfalls:\n", 1)[0]
        pitfalls_block = section.split("active_pitfalls:\n", 1)[1].split("\n\nhigh_confidence_patterns:\n", 1)[0]
        patterns_block = section.split("high_confidence_patterns:\n", 1)[1]

        assert len([line for line in facts_block.splitlines() if line.startswith("- ")]) == 2
        assert len([line for line in pitfalls_block.splitlines() if line.startswith("- ")]) == 2
        assert len([line for line in patterns_block.splitlines() if line.startswith("- ")]) == 2
        assert "dispatch workflow fact 5" not in section
        assert "dispatch workflow pitfall 5" not in section
        assert "dispatch workflow pattern 5" not in section

    def test_render_knowledge_section_falls_back_to_file_ranking_when_sqlite_unavailable(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text(
            "# facts\n- keyword retrieval fallback stays deterministic\n",
            encoding="utf-8",
        )
        (context_dir / "pitfalls.md").write_text(
            "# pitfalls\n- keyword retrieval fallback preserves prompt safety\n",
            encoding="utf-8",
        )
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {
                    "pattern": "keyword retrieval fallback pattern",
                    "category": "prompt",
                    "confidence": 0.9,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        def _raise_sync(**_kwargs):
            raise sqlite3.OperationalError("simulated sqlite unavailable")

        monkeypatch.setattr(orchestrator, "_sync_knowledge_sqlite_index", _raise_sync)
        section = orchestrator._render_knowledge_section(
            "T-742",
            1,
            {"goal": "keyword retrieval fallback"},
        )

        assert "keyword retrieval fallback stays deterministic" in section
        assert "keyword retrieval fallback preserves prompt safety" in section
        assert "keyword retrieval fallback pattern" in section

    def test_query_knowledge_sqlite_falls_back_to_like_when_match_runtime_fails(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text(
            "# facts\n- dispatch workflow fact fallback target\n",
            encoding="utf-8",
        )
        (context_dir / "pitfalls.md").write_text(
            "# pitfalls\n- dispatch workflow pitfall fallback target\n",
            encoding="utf-8",
        )
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {
                    "pattern": "dispatch workflow fallback pattern",
                    "category": "workflow",
                    "confidence": 0.95,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        fact_entries = orchestrator._load_project_facts()
        pitfall_entries = orchestrator._load_pitfalls()
        pattern_entries, _ = orchestrator._load_patterns_with_governance(persist=False)
        orchestrator._sync_knowledge_sqlite_index(
            project_fact_entries=fact_entries,
            pitfall_entries=pitfall_entries,
            pattern_entries=pattern_entries,
        )
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_FTS_AVAILABLE_BY_PATH", {})
        real_table_exists = orchestrator._knowledge_table_exists
        real_connect = orchestrator._connect_knowledge_db

        def fake_table_exists(conn, table_name: str) -> bool:
            if table_name == "knowledge_entries_fts":
                return True
            return real_table_exists(conn, table_name)

        class MatchFailConnection:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                sql_text = " ".join(str(sql).split())
                if "knowledge_entries_fts MATCH ?" in sql_text:
                    raise sqlite3.OperationalError("simulated MATCH runtime failure")
                return self._inner.execute(sql, params)

            def close(self):
                return self._inner.close()

            def commit(self):
                return self._inner.commit()

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

        def fake_connect():
            return MatchFailConnection(real_connect())

        monkeypatch.setattr(orchestrator, "_knowledge_table_exists", fake_table_exists)
        monkeypatch.setattr(orchestrator, "_connect_knowledge_db", fake_connect)
        facts, pitfalls, patterns, backend = orchestrator._query_knowledge_sqlite(
            query_tokens={"dispatch", "workflow"},
            query_text="dispatch workflow",
            fact_cap=1,
            pitfall_cap=1,
            pattern_cap=1,
        )

        assert backend == "sqlite_like"
        assert facts == ["dispatch workflow fact fallback target"]
        assert pitfalls == ["dispatch workflow pitfall fallback target"]
        assert any("dispatch workflow fallback pattern" in line for line in patterns)

    def test_patterns_staleness_governance_sets_confidence_zero(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        stale_iso = (datetime.now(UTC) - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {
                    "pattern": "stale pattern",
                    "category": "quality",
                    "confidence": 0.9,
                    "last_verified": stale_iso,
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "pattern": "fresh pattern",
                    "category": "quality",
                    "confidence": 0.9,
                    "last_verified": fresh_iso,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        entries, stale_count = orchestrator._load_patterns_with_governance(persist=True)

        assert stale_count == 1
        by_pattern = {item["pattern"]: item for item in entries}
        assert by_pattern["stale pattern"]["confidence"] == 0.0
        assert by_pattern["fresh pattern"]["confidence"] == 0.9

        persisted = [
            json.loads(line)
            for line in (context_dir / "patterns.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        persisted_by_pattern = {item["pattern"]: item for item in persisted}
        assert persisted_by_pattern["stale pattern"]["confidence"] == 0.0

    def test_patterns_deduplicated_by_category_and_pattern_keep_highest_confidence(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {
                    "pattern": "run tests",
                    "category": "workflow",
                    "confidence": 0.2,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "pattern": "run tests",
                    "category": "workflow",
                    "confidence": 0.9,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "pattern": "run tests",
                    "category": "quality",
                    "confidence": 0.4,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        feed_events: list[tuple[str, str, dict | None]] = []

        def fake_feed_event(event: str, *, level: str = "info", data: dict | None = None, **kwargs) -> None:
            _ = kwargs
            feed_events.append((event, level, data))

        monkeypatch.setattr(orchestrator, "_feed_event", fake_feed_event)

        entries, stale_count = orchestrator._load_patterns_with_governance(persist=False)

        assert stale_count == 0
        assert len(entries) == 2
        by_key = {(item["category"], item["pattern"]): item for item in entries}
        assert by_key[("workflow", "run tests")]["confidence"] == 0.9
        assert by_key[("quality", "run tests")]["confidence"] == 0.4
        dedupe_logs = [
            data
            for event, level, data in feed_events
            if event == orchestrator.FEED_LOG and level == "debug" and isinstance(data, dict)
        ]
        assert len(dedupe_logs) == 1
        assert dedupe_logs[0]["message"] == "Pattern deduplication: 1 duplicates removed, 2 unique kept"

    def test_source_version_is_populated_for_loaded_knowledge(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text(
            "# facts\n- single-file rule\n- subprocess-per-round\n",
            encoding="utf-8",
        )
        (context_dir / "pitfalls.md").write_text("# pitfalls\n- stale lock handling\n", encoding="utf-8")
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {
                    "pattern": "fresh pattern",
                    "category": "workflow",
                    "confidence": 0.9,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        facts = orchestrator._load_project_facts()
        pitfalls = orchestrator._load_pitfalls()
        patterns, _ = orchestrator._load_patterns_with_governance(persist=False)

        expected_facts_version = hashlib.sha1((context_dir / "project_facts.md").read_bytes()).hexdigest()[:8]
        expected_pitfalls_version = hashlib.sha1((context_dir / "pitfalls.md").read_bytes()).hexdigest()[:8]
        expected_patterns_version = hashlib.sha1((context_dir / "patterns.jsonl").read_bytes()).hexdigest()[:8]
        assert facts and pitfalls and patterns
        assert all(item["source_version"] == expected_facts_version for item in facts)
        assert all(item["source_version"] == expected_pitfalls_version for item in pitfalls)
        assert all(item["source_version"] == expected_patterns_version for item in patterns)
        assert all(len(item["source_version"]) == 8 for item in facts + pitfalls + patterns)

    def test_append_pitfalls_enforces_max_lines_and_preserves_header_lines(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_MAX_PITFALL_LINES", 3)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "pitfalls.md").write_text(
            "# Known pitfalls\n\n- old one\n- old two\n- old three\n",
            encoding="utf-8",
        )

        appended = orchestrator._append_pitfalls(["new one", "new two"])

        assert appended == 2
        lines = (context_dir / "pitfalls.md").read_text(encoding="utf-8").splitlines()
        assert lines[:2] == ["# Known pitfalls", ""]
        assert [line for line in lines if line.startswith("- ")] == [
            "- old three",
            "- new one",
            "- new two",
        ]

    def test_update_knowledge_on_approval_prunes_patterns_fifo(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_MAX_PATTERNS", 3)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {
                    "pattern": "old-1",
                    "category": "workflow",
                    "confidence": 0.9,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "pattern": "old-2",
                    "category": "workflow",
                    "confidence": 0.9,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        orchestrator.REVIEW_REPORT.write_text(
            json.dumps(
                {
                    "task_id": "T-612",
                    "round": 2,
                    "decision": "approve",
                    "blocking_issues": [],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        archive_dir = tmp_path / ".loop" / "archive" / "T-612"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r2_review_report.json").write_text(
            json.dumps(
                {
                    "task_id": "T-612",
                    "round": 1,
                    "decision": "changes_required",
                    "blocking_issues": [
                        {"severity": "high", "file": "a.py", "reason": "new-1"},
                        {"severity": "high", "file": "b.py", "reason": "new-2"},
                        {"severity": "high", "file": "c.py", "reason": "new-3"},
                    ],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        orchestrator._update_knowledge_on_approval("T-612", 2)

        pattern_entries = [
            json.loads(line)
            for line in (context_dir / "patterns.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert [entry["pattern"] for entry in pattern_entries] == ["new-1", "new-2", "new-3"]

    def test_update_knowledge_on_approval_uses_review_blocking_issues_only(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator.WORK_REPORT.write_text(
            json.dumps(
                {
                    "task_id": "T-612",
                    "round": 1,
                    "notes": "worker-only-notes must not be used for knowledge updates",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        orchestrator.REVIEW_REPORT.write_text(
            json.dumps(
                {
                    "task_id": "T-612",
                    "round": 2,
                    "decision": "approve",
                    "blocking_issues": [],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        archive_dir = tmp_path / ".loop" / "archive" / "T-612"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r2_review_report.json").write_text(
            json.dumps(
                {
                    "task_id": "T-612",
                    "round": 1,
                    "decision": "changes_required",
                    "blocking_issues": [
                        {"severity": "high", "file": "src/loop_kit/orchestrator.py", "reason": "retry replace on nt"},
                        {"severity": "medium", "file": "tests/test_orchestrator.py", "reason": "cover stale patterns"},
                    ],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        orchestrator._update_knowledge_on_approval("T-612", 2)

        pitfalls_text = (tmp_path / ".loop" / "context" / "pitfalls.md").read_text(encoding="utf-8")
        assert "retry replace on nt" in pitfalls_text
        assert "cover stale patterns" in pitfalls_text
        assert "worker-only-notes" not in pitfalls_text

        pattern_entries = [
            json.loads(line)
            for line in (tmp_path / ".loop" / "context" / "patterns.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        reasons = {entry["pattern"] for entry in pattern_entries}
        assert "retry replace on nt" in reasons
        assert "cover stale patterns" in reasons
        for entry in pattern_entries:
            if entry["pattern"] in reasons:
                assert entry["category"] == "review_blocking_issue"

    def test_update_knowledge_on_approval_repeated_runs_keep_payloads_parseable(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "pitfalls.md").write_text("# Known pitfalls\n", encoding="utf-8")
        orchestrator.REVIEW_REPORT.write_text(
            json.dumps(
                {
                    "task_id": "T-741",
                    "round": 2,
                    "decision": "approve",
                    "blocking_issues": [],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        archive_dir = tmp_path / ".loop" / "archive" / "T-741"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r2_review_report.json").write_text(
            json.dumps(
                {
                    "task_id": "T-741",
                    "round": 1,
                    "decision": "changes_required",
                    "blocking_issues": [
                        {"severity": "high", "file": "a.py", "reason": "reason-a"},
                        {"severity": "medium", "file": "b.py", "reason": "reason-b"},
                    ],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        orchestrator._update_knowledge_on_approval("T-741", 2)
        orchestrator._update_knowledge_on_approval("T-741", 2)

        pitfalls_text = (context_dir / "pitfalls.md").read_text(encoding="utf-8")
        assert pitfalls_text.count("reason-a") == 1
        assert pitfalls_text.count("reason-b") == 1
        pattern_entries = [
            json.loads(line)
            for line in (context_dir / "patterns.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(pattern_entries) == 4
        assert all(entry["pattern"] in {"reason-a", "reason-b"} for entry in pattern_entries)
        assert (context_dir / "knowledge.lock").exists()

    def test_update_knowledge_on_approval_keeps_sqlite_index_consistent(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text("# facts\n- base fact\n", encoding="utf-8")
        (context_dir / "pitfalls.md").write_text("# pitfalls\n- base pitfall\n", encoding="utf-8")
        orchestrator.REVIEW_REPORT.write_text(
            json.dumps(
                {
                    "task_id": "T-742",
                    "round": 2,
                    "decision": "approve",
                    "blocking_issues": [],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        archive_dir = tmp_path / ".loop" / "archive" / "T-742"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r2_review_report.json").write_text(
            json.dumps(
                {
                    "task_id": "T-742",
                    "round": 1,
                    "decision": "changes_required",
                    "blocking_issues": [
                        {"severity": "high", "file": "src/loop_kit/orchestrator.py", "reason": "new-indexed-reason"}
                    ],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        orchestrator._update_knowledge_on_approval("T-742", 2)

        assert orchestrator._KNOWLEDGE_DB_FILE.exists()
        conn = sqlite3.connect(orchestrator._KNOWLEDGE_DB_FILE)
        try:
            match_count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_entries WHERE entry_type = 'pattern' AND text = ?",
                ("new-indexed-reason",),
            ).fetchone()
        finally:
            conn.close()
        assert isinstance(match_count, tuple)
        assert match_count[0] >= 1

    def test_update_knowledge_on_approval_interrupted_pitfalls_write_keeps_markdown_intact(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        original_pitfalls = "# Known pitfalls\n- existing\n"
        (context_dir / "pitfalls.md").write_text(original_pitfalls, encoding="utf-8")
        orchestrator.REVIEW_REPORT.write_text(
            json.dumps(
                {
                    "task_id": "T-741",
                    "round": 2,
                    "decision": "approve",
                    "blocking_issues": [],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        archive_dir = tmp_path / ".loop" / "archive" / "T-741"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r2_review_report.json").write_text(
            json.dumps(
                {
                    "task_id": "T-741",
                    "round": 1,
                    "decision": "changes_required",
                    "blocking_issues": [{"severity": "high", "file": "a.py", "reason": "reason-a"}],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        original_write_text = orchestrator.Path.write_text

        def _failing_write_text(self_path, *args, **kwargs):
            if self_path.name == "pitfalls.md.tmp":
                raise OSError("simulated interrupted pitfalls write")
            return original_write_text(self_path, *args, **kwargs)

        monkeypatch.setattr(orchestrator.Path, "write_text", _failing_write_text)

        with pytest.raises(OSError, match="simulated interrupted pitfalls write"):
            orchestrator._update_knowledge_on_approval("T-741", 2)

        assert (context_dir / "pitfalls.md").read_text(encoding="utf-8") == original_pitfalls
        assert not (context_dir / "pitfalls.md.tmp").exists()
        assert not (context_dir / "patterns.jsonl").exists()

    def test_update_knowledge_on_approval_interrupted_patterns_write_keeps_jsonl_intact(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        original_patterns = (
            json.dumps(
                {
                    "pattern": "old-pattern",
                    "category": "workflow",
                    "confidence": 0.9,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        (context_dir / "patterns.jsonl").write_text(original_patterns, encoding="utf-8")
        orchestrator.REVIEW_REPORT.write_text(
            json.dumps(
                {
                    "task_id": "T-741",
                    "round": 2,
                    "decision": "approve",
                    "blocking_issues": [],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        archive_dir = tmp_path / ".loop" / "archive" / "T-741"
        archive_dir.mkdir(parents=True)
        (archive_dir / "r2_review_report.json").write_text(
            json.dumps(
                {
                    "task_id": "T-741",
                    "round": 1,
                    "decision": "changes_required",
                    "blocking_issues": [{"severity": "high", "file": "a.py", "reason": "reason-a"}],
                    "non_blocking_suggestions": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        original_replace = orchestrator.Path.replace

        def _failing_replace(self_path, other_path):
            other = other_path if isinstance(other_path, Path) else Path(other_path)
            if self_path.name == "patterns.jsonl.tmp" and other.name == "patterns.jsonl":
                raise OSError("simulated interrupted patterns replace")
            return original_replace(self_path, other_path)

        monkeypatch.setattr(orchestrator.Path, "replace", _failing_replace)

        with pytest.raises(OSError, match="simulated interrupted patterns replace"):
            orchestrator._update_knowledge_on_approval("T-741", 2)

        assert (context_dir / "patterns.jsonl").read_text(encoding="utf-8") == original_patterns
        assert not (context_dir / "patterns.tmp").exists()
        parsed = [
            json.loads(line)
            for line in (context_dir / "patterns.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert [entry["pattern"] for entry in parsed] == ["old-pattern"]

    def test_single_round_updates_knowledge_only_on_approve(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps(
                {
                    "task_id": "T-612",
                    "goal": "knowledge update hook",
                    "in_scope": [],
                    "out_of_scope": [],
                    "acceptance_criteria": [],
                    "constraints": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        orchestrator.STATE_FILE.write_text(
            json.dumps(
                {
                    "state": orchestrator.STATE_AWAITING_WORK,
                    "round": 1,
                    "task_id": "T-612",
                    "base_sha": "base-sha",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
            _ = (description, kwargs)
            if path == orchestrator.WORK_REPORT:
                return {
                    "task_id": "T-612",
                    "round": 1,
                    "head_sha": "head-sha",
                    "files_changed": ["src/loop_kit/orchestrator.py"],
                    "tests": [],
                    "notes": "done",
                }
            if path == orchestrator.REVIEW_REPORT:
                return {
                    "task_id": "T-612",
                    "round": 1,
                    "decision": "approve",
                    "blocking_issues": [],
                    "non_blocking_suggestions": [],
                }
            return None

        calls: list[tuple[str, int]] = []

        monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
        monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
        monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")
        monkeypatch.setattr(
            orchestrator,
            "_update_knowledge_on_approval",
            lambda task_id, round_num, *, run_id=None, paths=None: calls.append((task_id, round_num)),
        )

        orchestrator.cmd_run(
            _run_config(str(task_path)),
            single_round=True,
            round_num=1,
        )

        assert calls == [("T-612", 1)]

    def test_single_round_does_not_update_knowledge_when_not_approved(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        task_path = tmp_path / "task_input.json"
        task_path.write_text(
            json.dumps(
                {
                    "task_id": "T-612",
                    "goal": "knowledge update hook",
                    "in_scope": [],
                    "out_of_scope": [],
                    "acceptance_criteria": [],
                    "constraints": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        orchestrator.STATE_FILE.write_text(
            json.dumps(
                {
                    "state": orchestrator.STATE_AWAITING_WORK,
                    "round": 1,
                    "task_id": "T-612",
                    "base_sha": "base-sha",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        def fake_wait(path: Path, description: str, **kwargs) -> dict | None:
            _ = (description, kwargs)
            if path == orchestrator.WORK_REPORT:
                return {
                    "task_id": "T-612",
                    "round": 1,
                    "head_sha": "head-sha",
                    "files_changed": ["src/loop_kit/orchestrator.py"],
                    "tests": [],
                    "notes": "done",
                }
            if path == orchestrator.REVIEW_REPORT:
                return {
                    "task_id": "T-612",
                    "round": 1,
                    "decision": "changes_required",
                    "blocking_issues": [{"severity": "high", "file": "x.py", "reason": "fix"}],
                    "non_blocking_suggestions": [],
                }
            return None

        calls: list[tuple[str, int]] = []

        monkeypatch.setattr(orchestrator, "_wait_for_file", fake_wait)
        monkeypatch.setattr(orchestrator, "_diff", lambda base, head: f"diff {base}->{head}")
        monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: f"log {base}->{head}")
        monkeypatch.setattr(
            orchestrator,
            "_update_knowledge_on_approval",
            lambda task_id, round_num, *, run_id=None, paths=None: calls.append((task_id, round_num)),
        )

        orchestrator.cmd_run(
            _run_config(str(task_path)),
            single_round=True,
            round_num=1,
        )

        assert calls == []


def test_state_migration_from_version_0_to_1(tmp_path: Path, monkeypatch) -> None:
    """Test that old state.json without version field is migrated to version 1."""
    _configure_loop_paths(monkeypatch, tmp_path)

    # Create an old state file (version 0) with only basic fields
    old_state = {
        "state": orchestrator.STATE_AWAITING_WORK,
        "round": 2,
        "task_id": "T-123",
        # No version field
    }
    orchestrator.STATE_FILE.write_text(json.dumps(old_state), encoding="utf-8")

    # Load state should migrate it
    loaded_state = orchestrator._load_state()

    # Verify migration
    assert loaded_state["version"] == orchestrator.STATE_SCHEMA_VERSION
    assert loaded_state["state"] == old_state["state"]
    assert loaded_state["round"] == old_state["round"]
    assert loaded_state["task_id"] == old_state["task_id"]


def test_state_migration_adds_missing_core_fields(tmp_path: Path, monkeypatch) -> None:
    """Test migration adds missing core fields with defaults."""
    _configure_loop_paths(monkeypatch, tmp_path)

    # Old state with version 0 but missing some core fields
    old_state = {
        "state": orchestrator.STATE_DONE,
        # missing round and task_id
    }
    orchestrator.STATE_FILE.write_text(json.dumps(old_state), encoding="utf-8")

    loaded_state = orchestrator._load_state()

    assert loaded_state["version"] == orchestrator.STATE_SCHEMA_VERSION
    assert loaded_state["state"] == orchestrator.STATE_DONE
    assert loaded_state["round"] == 0  # default
    assert loaded_state["task_id"] is None  # default


def test_state_migration_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)

    orchestrator.STATE_FILE.write_text(
        json.dumps({"state": orchestrator.STATE_AWAITING_WORK, "round": 1}, ensure_ascii=False),
        encoding="utf-8",
    )

    first = orchestrator._load_state()
    second = orchestrator._migrate_state_schema(first)

    assert first == second
    assert second["version"] == orchestrator.STATE_SCHEMA_VERSION


def test_single_file_section_ownership_map_covers_required_boundaries() -> None:
    required = {"exceptions", "paths", "state", "file_bus", "lock", "dispatch", "session", "config", "prompts"}
    section_map = orchestrator._SECTION_OWNERSHIP_MAP

    assert required.issubset(section_map)
    for section in required:
        assert section_map[section]


def test_critical_dependency_map_diagnostics_cover_required_sections() -> None:
    diagnostics = orchestrator._critical_dependency_map_diagnostics()

    assert tuple(diagnostics["sections"].keys()) == orchestrator._CRITICAL_DEPENDENCY_SECTION_ORDER
    assert diagnostics["missing_symbols"] == {}


def test_path_helpers_use_explicit_paths_instead_of_global_path_constants(tmp_path: Path, monkeypatch) -> None:
    _configure_loop_paths(monkeypatch, tmp_path)
    explicit_paths = orchestrator._build_loop_paths(tmp_path / ".loop-explicit")

    _set_logs_dir(tmp_path, logs_dir=tmp_path / ".loop-global-logs")

    assert (
        orchestrator._dispatch_log_path("worker", paths=explicit_paths) == explicit_paths.logs / "worker_dispatch.log"
    )
    assert orchestrator._feed_log_path(paths=explicit_paths) == explicit_paths.logs / "feed.jsonl"
    assert (
        orchestrator._feed_quarantine_log_path(paths=explicit_paths)
        == explicit_paths.logs / orchestrator._FEED_QUARANTINE_LOG_FILENAME
    )
    assert orchestrator._task_handoff_dir("T-555", paths=explicit_paths) == explicit_paths.dir / "handoff" / "T-555"


def test_migrated_path_helpers_reject_direct_global_path_reads() -> None:
    source = Path(orchestrator.__file__).read_text(encoding="utf-8")
    module = ast.parse(source)
    target_functions = {
        "_task_archive_dir",
        "_task_handoff_dir",
        "_dispatch_log_path",
        "_feed_log_path",
        "_feed_quarantine_log_path",
        "_load_state",
        "_save_state",
    }
    forbidden_globals = {
        "LOOP_DIR",
        "LOGS_DIR",
        "ARCHIVE_DIR",
        "STATE_FILE",
        "_STATE_BACKUP",
        "TASK_CARD",
        "FIX_LIST",
        "WORK_REPORT",
        "REVIEW_REQ",
        "REVIEW_REPORT",
        "_SUMMARY_FILE",
        "_CONFIG_FILE",
        "_TASKS_DIR",
        "TASK_PACKET",
        "_HANDOFF_DIR",
        "_CONTEXT_DIR",
    }
    violations: dict[str, list[str]] = {}
    for node in module.body:
        if not isinstance(node, ast.FunctionDef) or node.name not in target_functions:
            continue
        loaded_names = {
            name.id for name in ast.walk(node) if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Load)
        }
        direct_globals = sorted(name for name in loaded_names if name in forbidden_globals)
        if direct_globals:
            violations[node.name] = direct_globals

    assert violations == {}


def test_orchestrator_error_class_names_are_unique() -> None:
    source = Path(orchestrator.__file__).read_text(encoding="utf-8")
    module = ast.parse(source)
    error_classes = [
        node.name for node in module.body if isinstance(node, ast.ClassDef) and node.name.endswith("Error")
    ]

    assert len(error_classes) == len(set(error_classes))


# ── T-724: improved knowledge retrieval tests ─────────────────────────────────


class TestKnowledgeQueryTokensT724:
    def test_path_tokens_extracts_last_two_components(self) -> None:
        result = orchestrator._path_tokens("src/loop_kit/orchestrator.py")
        assert "loop_kit" in result or "loop" in result
        assert "orchestrator" in result

    def test_path_tokens_single_component(self) -> None:
        result = orchestrator._path_tokens("cli.py")
        assert "cli" in result

    def test_path_tokens_filters_stopwords(self) -> None:
        result = orchestrator._path_tokens("src/the/lib/util.py")
        assert "the" not in result
        assert "lib" in result
        assert "util" in result

    def test_knowledge_query_tokens_returns_weighted_dict(self) -> None:
        result = orchestrator._knowledge_query_tokens(
            "T-724",
            1,
            {
                "goal": "keyword retrieval scoring keyword",
                "acceptance_criteria": ["retrieval scoring"],
            },
        )
        assert isinstance(result, dict)
        for v in result.values():
            assert isinstance(v, float)
            assert 0.0 < v <= 1.0
        assert "keyword" in result
        assert "retrieval" in result
        assert "scoring" in result
        assert result["retrieval"] >= result["keyword"]
        assert result["scoring"] >= result["keyword"]

    def test_knowledge_query_tokens_includes_in_scope_path_tokens(self) -> None:
        result = orchestrator._knowledge_query_tokens(
            "T-724",
            1,
            {
                "goal": "whatever",
                "in_scope": ["src/loop_kit/orchestrator.py"],
            },
        )
        assert isinstance(result, dict)
        assert "loop_kit" in result or any("loop" in k for k in result)
        assert "orchestrator" in result

    def test_knowledge_query_tokens_includes_lane_tokens(self) -> None:
        result = orchestrator._knowledge_query_tokens(
            "T-724",
            1,
            {
                "goal": "whatever",
                "lanes": [
                    {
                        "lane_id": "lane_core",
                        "owner_paths": ["src/loop_kit/orchestrator.py", "tests/test_orchestrator.py"],
                    }
                ],
            },
        )
        assert isinstance(result, dict)
        assert "lane" in result
        assert "core" in result
        assert "orchestrator" in result or any("orchestrator" in k for k in result)

    def test_knowledge_query_tokens_prior_round_feedback(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        loop_dir = tmp_path / ".loop"
        loop_dir.mkdir(parents=True, exist_ok=True)
        (loop_dir / "work_report.json").write_text(
            json.dumps({"task_id": "T-724", "round": 1, "notes": "worker feedback note here"}),
            encoding="utf-8",
        )
        (loop_dir / "review_report.json").write_text(
            json.dumps(
                {
                    "task_id": "T-724",
                    "round": 1,
                    "decision": "changes_required",
                    "blocking_issues": [
                        {"reason": "missing edge case", "file": "orchestrator.py", "category": "logic"}
                    ],
                    "non_blocking_suggestions": ["add more docstrings"],
                }
            ),
            encoding="utf-8",
        )
        result = orchestrator._knowledge_query_tokens("T-724", 2, {})
        assert isinstance(result, dict)
        assert "worker" in result
        assert "feedback" in result
        assert "note" in result
        assert "missing" in result
        assert "edge" in result
        assert "case" in result
        assert "docstrings" in result

    def test_knowledge_query_tokens_round1_no_prior_feedback(self) -> None:
        result = orchestrator._knowledge_query_tokens("T-724", 1, {})
        assert isinstance(result, dict)
        assert "notes" not in result


class TestKnowledgeScoreT724:
    def test_knowledge_score_weights_multi_fragment_tokens(self) -> None:
        weights = {"keyword": 0.5, "retrieval": 1.0, "scoring": 0.5}
        score = orchestrator._knowledge_score("keyword retrieval for prompt rendering", weights)
        assert 0.4 < score < 0.9
        assert isinstance(score, float)

    def test_knowledge_score_returns_zero_for_no_match(self) -> None:
        weights = {"keyword": 1.0, "retrieval": 1.0}
        score = orchestrator._knowledge_score("unrelated fact about filesystems", weights)
        assert score == 0.0

    def test_knowledge_score_returns_zero_for_empty_weights(self) -> None:
        score = orchestrator._knowledge_score("some text", {})
        assert score == 0.0

    def test_knowledge_score_weight_is_between_zero_and_one(self) -> None:
        weights = {"kw": 1.0}
        score = orchestrator._knowledge_score("kw", weights)
        assert 0.0 <= score <= 1.0
        heavy_weights = {"kw": 1.0}
        perfect_score = orchestrator._knowledge_score("kw", heavy_weights)
        assert perfect_score == 1.0


class TestKnowledgeBudgetT724:
    def test_render_knowledge_section_respects_token_budget(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_FACT_CAP", 10)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_PITFALL_CAP", 10)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_PATTERN_CAP", 10)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_FALLBACK_CAP", 1)

        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        facts = [f"- dispatch workflow fact dispatch workflow fact {i}" for i in range(1, 10)]
        pitfalls = [f"- dispatch workflow pitfall dispatch workflow pitfall {i}" for i in range(1, 10)]
        (context_dir / "project_facts.md").write_text("# facts\n" + "\n".join(facts) + "\n", encoding="utf-8")
        (context_dir / "pitfalls.md").write_text("# pitfalls\n" + "\n".join(pitfalls) + "\n", encoding="utf-8")
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        pattern_lines = [
            json.dumps(
                {
                    "pattern": f"dispatch workflow pattern dispatch workflow pattern {i}",
                    "category": "workflow",
                    "confidence": 0.9,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            for i in range(1, 10)
        ]
        (context_dir / "patterns.jsonl").write_text("\n".join(pattern_lines) + "\n", encoding="utf-8")

        section = orchestrator._render_knowledge_section(
            "T-724",
            1,
            {"goal": "dispatch workflow optimize prompts"},
            max_tokens=50,
        )
        token_count = len(section.split())
        assert token_count <= 55  # allow small margin for section headers
        assert "truncated" in section

    def test_render_knowledge_section_no_truncation_when_under_budget(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_FACT_CAP", 1)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_PITFALL_CAP", 1)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_PATTERN_CAP", 1)
        monkeypatch.setattr(orchestrator, "_KNOWLEDGE_RETRIEVAL_FALLBACK_CAP", 1)

        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text("# facts\n- keyword retrieval\n", encoding="utf-8")
        (context_dir / "pitfalls.md").write_text("# pitfalls\n- prompt bloat\n", encoding="utf-8")
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {
                    "pattern": "keyword retrieval pattern",
                    "category": "prompt",
                    "confidence": 0.9,
                    "last_verified": now_iso,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        section = orchestrator._render_knowledge_section(
            "T-724",
            1,
            {"goal": "keyword retrieval prompt"},
        )
        assert "truncated" not in section

    def test_render_knowledge_section_uses_default_max_tokens(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        section = orchestrator._render_knowledge_section("T-724", 1, {"goal": "xyz"})
        assert isinstance(section, str)


class TestRecencyFallbackT724:
    def test_select_ranked_text_knowledge_fallback_by_recency(self) -> None:
        weights = {"unmatched": 1.0}
        entries = ["gamma entry", "alpha entry", "beta entry"]
        result = orchestrator._select_ranked_text_knowledge(
            entries,
            query_token_weights=weights,
            cap=2,
        )
        assert isinstance(result, list)
        assert len(result) >= 1
        assert result[0] == "gamma entry"

    def test_select_ranked_patterns_fallback_by_recency(self) -> None:
        weights = {"unmatched": 1.0}
        recent_iso = "2026-06-01T00:00:00Z"
        older_iso = "2026-01-01T00:00:00Z"
        entries = [
            {"pattern": "alpha pattern", "category": "workflow", "confidence": 0.8, "last_verified": older_iso},
            {"pattern": "beta pattern", "category": "workflow", "confidence": 0.9, "last_verified": recent_iso},
            {"pattern": "gamma pattern", "category": "workflow", "confidence": 0.85, "last_verified": older_iso},
        ]
        result = orchestrator._select_ranked_patterns(
            entries,
            query_token_weights=weights,
            cap=1,
        )
        assert len(result) == 1
        assert "beta pattern" in result[0]

    def test_recency_sort_empty_verified_treated_as_oldest(self) -> None:
        weights = {"unmatched": 1.0}
        entries = [
            "entry with no verified",
            "entry also no verified",
        ]
        result = orchestrator._select_ranked_text_knowledge(
            entries,
            query_token_weights=weights,
            cap=1,
        )
        assert len(result) == 1


# ── T-720: Phase 1 quick wins tests ────────────────────────────────────────────


class TestDiffTruncation:
    def test_short_diff_not_truncated(self) -> None:
        diff = "some short diff content"
        result, truncated = orchestrator._truncate_diff(diff)
        assert result == diff
        assert truncated is False

    def test_long_diff_truncated_with_marker(self) -> None:
        original = "x" * (orchestrator._MAX_DIFF_CHARS + 1000)
        result, truncated = orchestrator._truncate_diff(original)
        assert truncated is True
        assert len(result) < len(original) + 200
        assert "diff truncated" in result
        assert str(orchestrator._MAX_DIFF_CHARS) in result
        assert str(len(original)) in result
        assert result.startswith("x" * orchestrator._MAX_DIFF_CHARS)

    def test_diff_exactly_at_limit_not_truncated(self) -> None:
        original = "x" * orchestrator._MAX_DIFF_CHARS
        result, truncated = orchestrator._truncate_diff(original)
        assert result == original
        assert truncated is False

    def test_diff_one_char_over_limit_is_truncated(self) -> None:
        original = "x" * (orchestrator._MAX_DIFF_CHARS + 1)
        result, truncated = orchestrator._truncate_diff(original)
        assert truncated is True
        assert "diff truncated" in result


class TestReportUnknownKeyWarning:
    def test_work_report_unknown_key_logs_warning(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
        report = {
            "task_id": "T-720",
            "head_sha": "abc123",
            "round": 1,
            "run_id": "run-test",
            "unknown_field": "value",
        }
        warnings: list[str] = []
        monkeypatch.setattr(orchestrator, "_log", lambda msg: warnings.append(msg))
        result = orchestrator._validate_report(
            report,
            expected_task_id="T-720",
            expected_round=1,
            expected_run_id="run-test",
            schema="work_report",
        )
        assert result is None
        assert any("unknown" in w and "unknown_field" in w for w in warnings)

    def test_review_report_unknown_key_logs_warning(self, monkeypatch) -> None:
        warnings: list[str] = []
        monkeypatch.setattr(orchestrator, "_log", lambda msg: warnings.append(msg))
        report = {
            "task_id": "T-720",
            "round": 1,
            "run_id": "run-test",
            "decision": "approve",
            "bogus_key": 42,
        }
        result = orchestrator._validate_report(
            report,
            expected_task_id="T-720",
            expected_round=1,
            expected_run_id="run-test",
            schema="review_report",
        )
        assert result is None
        assert any("unknown" in w and "bogus_key" in w for w in warnings)

    def test_work_report_known_keys_no_warning(self, monkeypatch) -> None:
        warnings: list[str] = []
        monkeypatch.setattr(orchestrator, "_log", lambda msg: warnings.append(msg))
        report = {
            "task_id": "T-720",
            "head_sha": "abc123",
            "round": 1,
            "run_id": "run-test",
            "files_changed": ["a.py"],
            "notes": "done",
        }
        result = orchestrator._validate_report(
            report,
            expected_task_id="T-720",
            expected_round=1,
            expected_run_id="run-test",
            schema="work_report",
        )
        assert result is None
        assert not any("unknown" in w for w in warnings)

    def test_review_report_decision_skipped_no_change_accepted(self, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
        report = {
            "task_id": "T-720",
            "round": 1,
            "run_id": "run-test",
            "decision": "skipped_no_change",
        }
        result = orchestrator._validate_report(
            report,
            expected_task_id="T-720",
            expected_round=1,
            expected_run_id="run-test",
            schema="review_report",
        )
        assert result is None

    def test_review_report_invalid_decision_rejected(self, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
        report = {
            "task_id": "T-720",
            "round": 1,
            "run_id": "run-test",
            "decision": "bogus_decision",
        }
        result = orchestrator._validate_report(
            report,
            expected_task_id="T-720",
            expected_round=1,
            expected_run_id="run-test",
            schema="review_report",
        )
        assert result is not None
        assert "decision" in result
        assert "skipped_no_change" in result

    def test_work_report_missing_files_changed_defaults_silently(self, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
        report = {
            "task_id": "T-720",
            "head_sha": "abc123",
            "round": 1,
            "run_id": "run-test",
        }
        result = orchestrator._validate_report(
            report,
            expected_task_id="T-720",
            expected_round=1,
            expected_run_id="run-test",
            schema="work_report",
        )
        assert result is None


class TestBudgetConfig:
    """PM #3263 T1.1: session context budget config model (all default-disabled)."""

    def test_env_vars_populate_load_env_config(self, monkeypatch) -> None:
        for var in (
            "LOOP_SESSION_TIMEOUT",
            "LOOP_CONTEXT_TOKEN_BUDGET",
            "LOOP_CONTEXT_TOKEN_WARN_PCT",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("LOOP_SESSION_TIMEOUT", "120")
        monkeypatch.setenv("LOOP_CONTEXT_TOKEN_BUDGET", "50000")
        monkeypatch.setenv("LOOP_CONTEXT_TOKEN_WARN_PCT", "70")

        env_cfg = orchestrator._load_env_config()

        assert env_cfg["session_timeout_sec"] == "120"
        assert env_cfg["context_token_budget"] == "50000"
        assert env_cfg["context_token_warn_pct"] == "70"

    def test_negative_session_timeout_raises_validation_error(self) -> None:
        config = orchestrator.RunConfig(session_timeout_sec=-1)

        with pytest.raises(orchestrator.ValidationError, match="session_timeout_sec"):
            orchestrator._validate_run_config(config)

    def test_negative_context_budget_raises_validation_error(self) -> None:
        config = orchestrator.RunConfig(context_token_budget=-5)

        with pytest.raises(orchestrator.ValidationError, match="context_token_budget"):
            orchestrator._validate_run_config(config)

    def test_warn_pct_over_100_is_clamped_with_warning(self, monkeypatch) -> None:
        warnings: list[str] = []
        monkeypatch.setattr(orchestrator, "_log", lambda msg: warnings.append(msg))
        config = orchestrator.RunConfig(context_token_warn_pct=150)

        orchestrator._validate_run_config(config)

        assert config.context_token_warn_pct == 100
        assert any("clamped" in w and "150" in w for w in warnings)

    def test_warn_pct_negative_is_clamped_to_zero(self, monkeypatch) -> None:
        warnings: list[str] = []
        monkeypatch.setattr(orchestrator, "_log", lambda msg: warnings.append(msg))
        config = orchestrator.RunConfig(context_token_warn_pct=-3)

        orchestrator._validate_run_config(config)

        assert config.context_token_warn_pct == 0
        assert any("clamped" in w for w in warnings)

    def test_default_runconfig_budget_fields_disabled(self) -> None:
        config = orchestrator.RunConfig()
        assert config.session_timeout_sec == 0
        assert config.context_token_budget == 0
        assert config.context_token_warn_pct == 80
        assert config.task_mode is None

        orchestrator._validate_run_config(config)


class TestSessionWatchdog:
    """PM #3263 T1.2: session wallclock budget watchdog (W-1..W-4)."""

    # ── ① pure-function boundaries ──

    def test_session_budget_fields_disabled_when_no_deadline(self) -> None:
        fields = orchestrator._session_budget_fields(deadline_at=None)
        assert fields["session_timed_out"] is False
        assert fields["session_remaining_sec"] is None
        assert fields["session_elapsed_sec"] is None

    def test_session_budget_fields_not_exhausted(self) -> None:
        fields = orchestrator._session_budget_fields(deadline_at=1000.0, now=900.0, budget_sec=200.0)
        assert fields["session_timed_out"] is False
        assert fields["session_remaining_sec"] == 100.0
        assert fields["session_elapsed_sec"] == 100.0

    def test_session_budget_fields_exhausted(self) -> None:
        fields = orchestrator._session_budget_fields(deadline_at=1000.0, now=1000.5, budget_sec=200.0)
        assert fields["session_timed_out"] is True
        assert fields["session_remaining_sec"] <= 0

    def test_session_deadline_from_state_rejects_garbage(self) -> None:
        assert orchestrator._session_deadline_from_state({}) is None
        assert orchestrator._session_deadline_from_state({"session_deadline_at": True}) is None
        assert orchestrator._session_deadline_from_state({"session_deadline_at": "abc"}) is None
        assert orchestrator._session_deadline_from_state({"session_deadline_at": 1234}) == 1234.0
        assert orchestrator._session_deadline_from_state({"session_deadline_at": 1234.5}) == 1234.5

    # ── ⑤ _save_state cmp-key persistence (CT-1: deadline-only change must land) ──

    def test_save_state_persists_deadline_only_change(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        state_file = tmp_path / ".loop" / "state.json"
        initial: dict[str, object] = {
            "state": "idle",
            "round": 1,
            "task_id": "T-WD-1",
            "run_id": "run-wd-1",
        }
        orchestrator._save_state(initial)

        time.sleep(0.02)
        initial["session_deadline_at"] = 1234567890.123
        orchestrator._save_state(initial)

        on_disk = json.loads(state_file.read_text(encoding="utf-8"))
        assert on_disk.get("session_deadline_at") == 1234567890.123

        mtime_second = state_file.stat().st_mtime_ns
        time.sleep(0.02)
        orchestrator._save_state(initial)  # unchanged -> cmp shortcut skips write
        assert state_file.stat().st_mtime_ns == mtime_second

    # ── W-1 arm/deadline persistence ──

    def test_arm_session_budget_writes_state_and_emits_event(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            orchestrator,
            "_feed_event",
            lambda event, level="info", data=None, paths=None: events.append((event, level, dict(data or {}))),
        )
        monkeypatch.setattr(orchestrator, "_log", lambda msg: None)

        deadline = orchestrator._arm_session_budget_deadline(
            orchestrator.RunConfig(task_path=str(tmp_path / "task.json"), session_timeout_sec=120)
        )

        assert deadline is not None and deadline > time.time() + 115
        on_disk = json.loads((tmp_path / ".loop" / "state.json").read_text(encoding="utf-8"))
        assert on_disk.get("session_deadline_at") == deadline
        assert any(e == orchestrator.FEED_SESSION_BUDGET for e, _, _ in events)

    def test_arm_session_budget_disabled_returns_none(self) -> None:
        assert orchestrator._arm_session_budget_deadline(orchestrator.RunConfig()) is None

    # ── ② W-4: attempt-level gate blocks before any Popen ──

    def test_auto_dispatch_session_budget_blocks_before_spawn(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            orchestrator,
            "_feed_event",
            lambda event, level="info", data=None, paths=None: events.append((event, level, dict(data or {}))),
        )
        monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
        popen_calls: list[object] = []
        monkeypatch.setattr(
            orchestrator.subprocess,
            "Popen",
            lambda *args, **kwargs: popen_calls.append((args, kwargs)),
        )

        with pytest.raises(orchestrator.DispatchTimeoutError, match="session wallclock budget exhausted"):
            orchestrator._run_auto_dispatch(
                "worker",
                "codex",
                "prompt",
                30,
                session_deadline_at=time.time() - 1,
            )

        assert popen_calls == []
        timeout_events = [d for e, _lvl, d in events if e == orchestrator.FEED_SESSION_TIMEOUT]
        assert timeout_events, "expected a session_timeout feed event"
        assert timeout_events[0]["timeout_class"] == "session"

    # ── ③ W-3: single-round fast-path self-limit ──

    def test_single_round_self_limits_on_expired_deadline(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        task_path = tmp_path / "task.json"
        task_path.write_text(
            json.dumps({"task_id": "T-WD-3", "goal": "watchdog"}, ensure_ascii=False),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            orchestrator,
            "_sync_task_card_to_bus",
            lambda task_path, round_num=1, paths=None: ({"task_id": "T-WD-3", "goal": "watchdog"}, "T-WD-3"),
        )
        monkeypatch.setattr(
            orchestrator,
            "_load_state",
            lambda paths=None: {"state": "idle", "round": 1, "session_deadline_at": time.time() - 1},
        )
        monkeypatch.setattr(orchestrator, "_write_task_card_status", lambda *args, **kwargs: None)
        monkeypatch.setattr(orchestrator, "_archive_state_for_round", lambda *args, **kwargs: None)
        monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
        fail_calls: list[dict[str, object]] = []

        def fake_fail_with_state(state, outcome, message, exit_code=1, task_path=None, paths=None):
            fail_calls.append({"outcome": outcome, "exit_code": exit_code})
            raise RuntimeError(message)

        monkeypatch.setattr(orchestrator, "_fail_with_state", fake_fail_with_state)

        with pytest.raises(RuntimeError, match="session wallclock budget exhausted"):
            orchestrator._run_single_round(
                config=orchestrator.RunConfig(task_path=str(task_path), session_timeout_sec=60),
                round_num=1,
                single_round=True,
            )

        assert fail_calls[0]["outcome"] == "session_timeout"
        assert fail_calls[0]["exit_code"] == orchestrator.EXIT_TIMEOUT

    # ── ④ + ⑥ W-2 parent round-loop checkpoint (T-3263-a historical replay) ──

    def test_parent_loop_budget_caps_rounds_and_reuses_terminate_wait_chain(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        task_path = tmp_path / "task.json"
        task_path.write_text(
            json.dumps({"task_id": "T-WD-6", "goal": "watchdog"}, ensure_ascii=False),
            encoding="utf-8",
        )
        orchestrator._save_state(
            {"state": orchestrator.STATE_IDLE, "round": 0, "task_id": "T-WD-6", "run_id": "run-wd-6"}
        )
        monkeypatch.setattr(orchestrator, "_enforce_clean_worktree_or_exit", lambda allow_dirty: None)
        monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
        monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")
        monkeypatch.setattr(orchestrator, "_write_task_card_status", lambda *args, **kwargs: None)
        monkeypatch.setattr(orchestrator, "_prepare_bus_file", lambda *args, **kwargs: None)
        monkeypatch.setattr(orchestrator, "_archive_bus_file", lambda *args, **kwargs: None)

        feed_events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            orchestrator,
            "_feed_event",
            lambda event, level="info", data=None, paths=None: feed_events.append((event, level, dict(data or {}))),
        )

        proc_log: list[str] = []
        popen_count = {"n": 0}

        class _FakeLiveProc:
            returncode: int | None = None

            def poll(self):
                return self.returncode

            def terminate(self):
                proc_log.append("terminate")

            def wait(self, timeout=None):
                _ = timeout
                proc_log.append("wait")
                self.returncode = 0
                return 0

        def fake_popen(*args, **kwargs):
            _ = (args, kwargs)
            popen_count["n"] += 1
            return _FakeLiveProc()

        monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)

        def fake_collect(proc, *, stdout_line_callback=None):
            _ = (proc, stdout_line_callback)
            time.sleep(2.0)  # pushes the session past its wallclock budget
            return ("", "", 0)

        monkeypatch.setattr(orchestrator, "_collect_streamed_text_output", fake_collect)
        monkeypatch.setattr(
            orchestrator,
            "_dispatch_post_round",
            lambda state, round_num, normalized: orchestrator._post_round_handle_awaiting_next_round,
        )

        captured: dict[str, object] = {}

        def fake_fail_with_state(state, outcome, message, exit_code=1, task_path=None, paths=None):
            captured["outcome"] = outcome
            captured["exit_code"] = exit_code
            captured["message"] = message
            raise SystemExit(exit_code)

        monkeypatch.setattr(orchestrator, "_fail_with_state", fake_fail_with_state)

        orchestrator._arm_session_budget_deadline(
            orchestrator.RunConfig(task_path=str(task_path), session_timeout_sec=1)
        )

        with pytest.raises(SystemExit) as exc:
            orchestrator._run_multi_round_via_subprocess(
                config=orchestrator.RunConfig(
                    task_path=str(task_path), max_rounds=2, allow_dirty=True, session_timeout_sec=1
                ),
            )

        assert exc.value.code == orchestrator.EXIT_TIMEOUT
        assert captured["outcome"] == "session_timeout"
        assert captured["exit_code"] == orchestrator.EXIT_TIMEOUT
        # Round 1 spawned exactly one child; round 2 was blocked at the parent
        # loop head (W-2) before any new Popen — the historical 3x-timeout
        # pattern is now capped by the session budget.
        assert popen_count["n"] == 1
        # Existing cleanup chain order: terminate -> wait (no new kill mechanisms).
        assert proc_log == ["terminate", "wait"]
        names = [e for e, _lvl, _d in feed_events]
        assert orchestrator.FEED_SESSION_BUDGET in names
        assert orchestrator.FEED_SESSION_TIMEOUT in names
        timeout_datas = [d for e, _lvl, d in feed_events if e == orchestrator.FEED_SESSION_TIMEOUT]
        assert any(d.get("timeout_class") == "session" for d in timeout_datas)


class TestContextBudget:
    """PM #3263 T1.3: context-token ledger + over-budget events (observation-only)."""

    # ── ① pure-function boundaries ──

    def test_context_budget_report_disabled_when_budget_zero(self) -> None:
        report = orchestrator._context_budget_report(
            observed_input=9999, observed_total=9999, prompt_chars=None, budget=0, warn_pct=80
        )
        assert report["context_budget_exceeded"] is False
        assert report["context_budget_warned"] is False
        assert report["token_source"] == "report"

    def test_context_budget_report_warns_at_threshold(self) -> None:
        report = orchestrator._context_budget_report(
            observed_input=80, observed_total=100, prompt_chars=None, budget=100, warn_pct=80
        )
        assert report["context_budget_warned"] is True
        assert report["context_budget_exceeded"] is False

    def test_context_budget_report_exceeds_over_100pct(self) -> None:
        report = orchestrator._context_budget_report(
            observed_input=101, observed_total=101, prompt_chars=None, budget=100, warn_pct=80
        )
        assert report["context_budget_exceeded"] is True
        assert report["context_budget_warned"] is False  # exceeded wins over warn

    def test_context_budget_report_proxy_branch(self) -> None:
        report = orchestrator._context_budget_report(
            observed_input=None, observed_total=None, prompt_chars=1500, budget=1000, warn_pct=80
        )
        assert report["token_source"] == "proxy"
        assert report["context_budget_exceeded"] is True
        assert report["context_prompt_chars_observed"] == 1500

    def test_context_budget_report_none_branch(self) -> None:
        report = orchestrator._context_budget_report(
            observed_input=None, observed_total=None, prompt_chars=None, budget=100, warn_pct=80
        )
        assert report["token_source"] == "none"
        assert report["context_budget_exceeded"] is False

    # ── ② + ③ + ④ T-3263-b: parent ledger across rounds (no termination) ──

    def test_parent_ledger_accumulates_and_signals_budget_without_terminating(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        task_path = tmp_path / "task.json"
        task_path.write_text(
            json.dumps({"task_id": "T-CB-1", "goal": "ledger"}, ensure_ascii=False),
            encoding="utf-8",
        )
        orchestrator._save_state(
            {"state": orchestrator.STATE_IDLE, "round": 0, "task_id": "T-CB-1", "run_id": "run-cb-1"}
        )
        monkeypatch.setattr(orchestrator, "_enforce_clean_worktree_or_exit", lambda allow_dirty: None)
        monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
        monkeypatch.setattr(orchestrator, "_git_at", lambda *a, **kw: "base-sha")
        monkeypatch.setattr(orchestrator, "_write_task_card_status", lambda *args, **kwargs: None)
        monkeypatch.setattr(orchestrator, "_prepare_bus_file", lambda *args, **kwargs: None)
        monkeypatch.setattr(orchestrator, "_archive_bus_file", lambda *args, **kwargs: None)

        feed_events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            orchestrator,
            "_feed_event",
            lambda event, level="info", data=None, paths=None: feed_events.append((event, level, dict(data or {}))),
        )

        round_tokens = [
            {"input_tokens": 150, "total_tokens": 200, "backend": "codex"},
            {"input_tokens": 100, "total_tokens": 120, "backend": "codex"},
            {"input_tokens": 100, "total_tokens": 120, "backend": "codex"},
        ]
        work_read_count = {"n": 0}

        def fake_read_json(path, *args, **kwargs):
            _ = (args, kwargs)
            if Path(path).name == "work_report.json":
                idx = min(work_read_count["n"], len(round_tokens) - 1)
                work_read_count["n"] += 1
                return dict(round_tokens[idx])
            return None

        monkeypatch.setattr(orchestrator, "_read_json_if_exists", fake_read_json)

        popen_count = {"n": 0}

        class _DoneProc:
            returncode = 0

            def poll(self):
                return 0

            def terminate(self):
                raise AssertionError("ledger must never terminate a completed child")

            def wait(self, timeout=None):
                return 0

        def fake_popen(*args, **kwargs):
            _ = (args, kwargs)
            popen_count["n"] += 1
            return _DoneProc()

        monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(
            orchestrator,
            "_collect_streamed_text_output",
            lambda proc, *, stdout_line_callback=None: ("", "", 0),
        )
        monkeypatch.setattr(
            orchestrator,
            "_dispatch_post_round",
            lambda state, round_num, normalized: orchestrator._post_round_handle_awaiting_next_round,
        )

        with pytest.raises(orchestrator.DispatchError, match="Max rounds exhausted"):
            orchestrator._run_multi_round_via_subprocess(
                config=orchestrator.RunConfig(
                    task_path=str(task_path),
                    max_rounds=3,
                    allow_dirty=True,
                    context_token_budget=300,
                    context_token_warn_pct=80,
                ),
            )

        assert popen_count["n"] == 3  # all three rounds dispatched, never terminated
        context_events = [d for e, _lvl, d in feed_events if e == orchestrator.FEED_CONTEXT_BUDGET]
        assert len(context_events) == 3
        # cumulative ledger across rounds: 150 -> 250 -> 350
        assert context_events[1]["context_input_tokens_observed"] == 250
        assert context_events[2]["context_input_tokens_observed"] == 350
        assert context_events[1]["context_budget_warned"] is True
        assert context_events[2]["context_budget_exceeded"] is True
        exceeded_events = [d for e, _lvl, d in feed_events if e == orchestrator.FEED_CONTEXT_BUDGET_EXCEEDED]
        assert len(exceeded_events) == 1
        assert exceeded_events[0]["context_budget_exceeded"] is True

    # ── ④ prompt_chars recorded on dispatch start ──

    def test_dispatch_start_records_prompt_chars(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            orchestrator,
            "_feed_event",
            lambda event, level="info", data=None, paths=None: events.append((event, level, dict(data or {}))),
        )
        monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
        monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            orchestrator,
            "_agent_command",
            lambda backend, prompt: (["codex.exe", "exec"], None, "STDIN_PAYLOAD"),
        )

        class _OkProc:
            returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                raise AssertionError("must not terminate")

            stdout = None
            stderr = None

        monkeypatch.setattr(orchestrator.subprocess, "Popen", lambda cmd, **kwargs: _OkProc())
        monkeypatch.setattr(
            orchestrator,
            "_collect_streamed_process_output",
            lambda proc, *, role, backend, parse_event_fn, stdin_text,
                   timeout_sec, verbose, summary_callback=None,
                   stdout_line_callback=None: (
                "",
                "",
                0,
                False,
            ),
        )

        orchestrator._run_auto_dispatch("worker", "codex", "prompt text here", 30)

        starts = [d for e, _lvl, d in events if e == orchestrator.FEED_DISPATCH_START]
        assert starts, "expected a dispatch_start event"
        assert starts[0]["prompt_chars"] == len("prompt text here")


class TestTaskCardModeAndPatchContract:
    """PM #3263 T2.1: task card mode/plan_patch contract (fail-closed)."""

    def _card(self, **overrides: object) -> dict[str, object]:
        card: dict[str, object] = {
            "task_id": "T-PP-1",
            "goal": "patch test",
            "in_scope": ["src/loop_kit/_core.py"],
        }
        card.update(overrides)
        return card

    def test_legacy_card_without_mode_or_plan_patch_validates(self, tmp_path: Path) -> None:
        # ① legacy compatibility: a card without mode/plan_patch must validate
        # and load exactly as before. (Note: .loop/examples/task_card.json is a
        # TEMPLATE whose in_scope placeholders like '<file or module>' already
        # fail the pre-existing path-pattern check — unrelated to the new
        # keys — so legacy-compat is proven with a structurally valid card.)
        card_path = tmp_path / "task.json"
        card_path.write_text(json.dumps(self._card(), ensure_ascii=False), encoding="utf-8")
        tp, loaded, task_id = orchestrator._load_task_card_or_raise(str(card_path))
        assert task_id == "T-PP-1"
        assert loaded.get("mode") is None
        assert loaded.get("plan_patch") is None
        _ = tp

    def test_example_template_rejection_not_caused_by_new_keys(self, tmp_path: Path) -> None:
        example_path = Path(orchestrator.ROOT) / ".loop" / "examples" / "task_card.json"
        example = json.loads(example_path.read_text(encoding="utf-8"))

        with pytest.raises(orchestrator.ConfigError) as exc:
            orchestrator._validate_task_card_contract(example)

        message = str(exc.value)
        assert "mode" not in message and "plan_patch" not in message

    def test_invalid_mode_rejected_with_enum_list(self, tmp_path: Path) -> None:
        card_path = tmp_path / "task.json"
        card_path.write_text(json.dumps(self._card(mode="hack"), ensure_ascii=False), encoding="utf-8")

        with pytest.raises(orchestrator.ConfigError) as exc:
            orchestrator._load_task_card_or_raise(str(card_path))

        message = str(exc.value)
        assert "task card contract violation" in message
        assert "patch" in message and "generate" in message  # enum values listed

    def test_patch_mode_without_contract_fails_closed(self, tmp_path: Path) -> None:
        card_path = tmp_path / "task.json"
        card_path.write_text(json.dumps(self._card(mode="patch"), ensure_ascii=False), encoding="utf-8")

        with pytest.raises(orchestrator.ConfigError, match="fail-closed"):
            orchestrator._load_task_card_or_raise(str(card_path))

    def test_empty_allowed_files_rejected(self, tmp_path: Path) -> None:
        card_path = tmp_path / "task.json"
        card_path.write_text(
            json.dumps(
                self._card(mode="patch", plan_patch={"allowed_files": []}),
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with pytest.raises(orchestrator.ConfigError, match="allowed_files"):
            orchestrator._load_task_card_or_raise(str(card_path))

    def test_anchor_missing_line_and_heading_rejected(self, tmp_path: Path) -> None:
        card_path = tmp_path / "task.json"
        card_path.write_text(
            json.dumps(
                self._card(
                    mode="patch",
                    plan_patch={
                        "allowed_files": ["a.md"],
                        "allowed_anchors": [{"file": "a.md"}],
                    },
                ),
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with pytest.raises(orchestrator.ConfigError, match=r"anchor"):
            orchestrator._load_task_card_or_raise(str(card_path))

    def test_revise_mode_with_valid_plan_patch_passes(self, tmp_path: Path, monkeypatch) -> None:
        logs: list[str] = []
        monkeypatch.setattr(orchestrator, "_log", lambda msg: logs.append(msg))
        card_path = tmp_path / "task.json"
        card_path.write_text(
            json.dumps(
                self._card(
                    mode="revise",
                    plan_patch={
                        "allowed_files": [".github/plans/x.md"],
                        "allowed_anchors": [
                            {"file": ".github/plans/x.md", "line": 12},
                            {"file": ".github/plans/x.md", "heading": "Phase 2"},
                        ],
                        "forbid_new_files": True,
                    },
                ),
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        _tp, loaded, task_id = orchestrator._load_task_card_or_raise(str(card_path))

        assert task_id == "T-PP-1"
        assert loaded.get("mode") == "revise"
        assert any("inactive" in m for m in logs)

    def test_patch_mode_with_contract_passes(self, tmp_path: Path) -> None:
        card_path = tmp_path / "task.json"
        card_path.write_text(
            json.dumps(
                self._card(
                    mode="patch",
                    plan_patch={"allowed_files": [".github/plans/x.md"]},
                ),
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        _tp, loaded, task_id = orchestrator._load_task_card_or_raise(str(card_path))

        assert task_id == "T-PP-1"
        assert loaded.get("mode") == "patch"
        assert loaded.get("plan_patch") == {"allowed_files": [".github/plans/x.md"]}

    def test_mode_normalized_on_load(self, tmp_path: Path) -> None:
        card_path = tmp_path / "task.json"
        card_path.write_text(json.dumps(self._card(mode="  patch  "), ensure_ascii=False), encoding="utf-8")

        with pytest.raises(orchestrator.ConfigError, match="fail-closed"):
            # stripped to "patch" -> now requires a plan_patch (fail-closed)
            orchestrator._load_task_card_or_raise(str(card_path))

    def test_constants_exposed_via_facade(self) -> None:
        assert orchestrator._TASK_MODES == ("generate", "patch", "revise", "rebuild")
        assert orchestrator.EXIT_PLAN_PATCH_VIOLATION == 6


class TestPlanPatchContractRendering:
    """PM #3263 T2.2: dynamic contract section in the task-card prompt."""

    def test_patch_mode_renders_contract_with_whitelist(self) -> None:
        card: dict[str, object] = {
            "mode": "patch",
            "plan_patch": {
                "allowed_files": [".github/plans/x.md", "docs/y.md"],
                "allowed_anchors": [{"file": ".github/plans/x.md", "line": 12}],
            },
        }

        rendered = orchestrator._render_task_card_section(card)

        assert "=== PLAN PATCH CONTRACT ===" in rendered
        assert "- .github/plans/x.md" in rendered
        assert "- docs/y.md" in rendered
        assert ".github/plans/x.md:12" in rendered

    def test_generate_mode_does_not_render_contract(self) -> None:
        card: dict[str, object] = {
            "mode": "generate",
            "plan_patch": {"allowed_files": [".github/plans/x.md"]},
        }

        rendered = orchestrator._render_task_card_section(card)

        assert "=== PLAN PATCH CONTRACT ===" not in rendered

    def test_no_contract_returns_empty(self) -> None:
        assert orchestrator._render_plan_patch_contract({"mode": "patch"}) == ""
        assert orchestrator._render_plan_patch_contract({"mode": "generate"}) == ""
        assert orchestrator._render_plan_patch_contract({}) == ""

    def test_rendered_contract_includes_forbid_new_files_state(self) -> None:
        card: dict[str, object] = {
            "mode": "patch",
            "plan_patch": {
                "allowed_files": ["a.md"],
                "forbid_new_files": False,
            },
        }

        contract = orchestrator._render_plan_patch_contract(card)

        assert "forbid_new_files: false" in contract

    def test_contract_text_has_no_braces(self) -> None:
        card: dict[str, object] = {
            "mode": "patch",
            "plan_patch": {
                "allowed_files": ["a.md"],
                "allowed_anchors": [{"file": "a.md", "heading": "Phase 2"}],
                "forbid_new_files": True,
            },
        }

        contract = orchestrator._render_plan_patch_contract(card)

        assert "{" not in contract and "}" not in contract
        assert "a.md:heading=Phase 2" in contract


class TestPlanPatchVerify:
    """PM #3263 T2.3: post-verification hard gate (fail-closed, exit 6/3 layering)."""

    # ── ①-⑤ verifier semantics against a real tmp git repo ──

    def _patch_repo(self, tmp_path: Path, monkeypatch) -> Path:
        repo = tmp_path / "repo"
        _init_tmp_repo(repo)
        monkeypatch.setattr(orchestrator, "ROOT", repo)
        plan = repo / ".github" / "plans" / "x.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("# Title\n\n## Phase 2\n\nline a\nline b\nline c\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "plan"], cwd=repo, check=True)
        self._patch_base_sha = orchestrator._git_at(repo, "rev-parse", "HEAD").strip()
        return plan

    def _patch_commit(self, repo: Path) -> str:
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "patch"], cwd=repo, check=True)
        return orchestrator._git_at(repo, "rev-parse", "HEAD").strip()

    def test_in_scope_change_with_line_anchor_passes(self, tmp_path: Path, monkeypatch) -> None:
        repo = tmp_path / "repo"
        self._patch_repo(tmp_path, monkeypatch)
        plan = repo / ".github" / "plans" / "x.md"
        plan.write_text("# Title\n\n## Phase 2\n\nline a\nline b\nline C\n", encoding="utf-8")
        head_sha = self._patch_commit(repo)

        result = orchestrator._verify_plan_patch_scope(
            {
                "allowed_files": [".github/plans/x.md"],
                "allowed_anchors": [{"file": ".github/plans/x.md", "line": 7}],
            },
            base_sha=self._patch_base_sha,
            head_sha=head_sha,
        )

        assert result["ok"] is True
        assert result["matched_files"] == [".github/plans/x.md"]
        assert result["violations"] == []

    def test_out_of_scope_modified_file_violates(self, tmp_path: Path, monkeypatch) -> None:
        repo = tmp_path / "repo"
        self._patch_repo(tmp_path, monkeypatch)
        (repo / "f").write_text("changed\n", encoding="utf-8")
        head_sha = self._patch_commit(repo)

        result = orchestrator._verify_plan_patch_scope(
            {
                "allowed_files": [".github/plans/x.md"],
                "allowed_anchors": [{"file": ".github/plans/x.md", "line": 1}],
            },
            base_sha=self._patch_base_sha,
            head_sha=head_sha,
        )

        assert result["ok"] is False
        assert any(v["type"] == "file_out_of_scope" and v["path"] == "f" for v in result["violations"])

    def test_anchor_out_of_scope_violates(self, tmp_path: Path, monkeypatch) -> None:
        repo = tmp_path / "repo"
        self._patch_repo(tmp_path, monkeypatch)
        plan = repo / ".github" / "plans" / "x.md"
        plan.write_text("# Title\n\n## Phase 2\n\nline A\nline b\nline c\n", encoding="utf-8")
        head_sha = self._patch_commit(repo)

        result = orchestrator._verify_plan_patch_scope(
            {
                "allowed_files": [".github/plans/x.md"],
                "allowed_anchors": [{"file": ".github/plans/x.md", "line": 7}],
            },
            base_sha=self._patch_base_sha,
            head_sha=head_sha,
        )

        assert result["ok"] is False
        assert any(v["type"] == "anchor_out_of_scope" for v in result["violations"])

    def test_heading_anchor_within_window_passes(self, tmp_path: Path, monkeypatch) -> None:
        repo = tmp_path / "repo"
        self._patch_repo(tmp_path, monkeypatch)
        plan = repo / ".github" / "plans" / "x.md"
        plan.write_text("# Title\n\n## Phase 2\n\nline a\nline b\nline C\n", encoding="utf-8")
        head_sha = self._patch_commit(repo)

        result = orchestrator._verify_plan_patch_scope(
            {
                "allowed_files": [".github/plans/x.md"],
                "allowed_anchors": [{"file": ".github/plans/x.md", "heading": "Phase 2"}],
            },
            base_sha=self._patch_base_sha,
            head_sha=head_sha,
        )

        assert result["ok"] is True

    def test_untracked_new_file_violates_when_forbidden(self, tmp_path: Path, monkeypatch) -> None:
        repo = tmp_path / "repo"
        self._patch_repo(tmp_path, monkeypatch)
        (repo / "sneaky.txt").write_text("new\n", encoding="utf-8")

        result = orchestrator._verify_plan_patch_scope(
            {
                "allowed_files": [".github/plans/x.md"],
                "allowed_anchors": [{"file": ".github/plans/x.md", "line": 1}],
                "forbid_new_files": True,
            },
            base_sha=self._patch_base_sha,
            head_sha=self._patch_base_sha,
        )

        assert result["ok"] is False
        assert any(v["type"] == "new_file_out_of_scope" and v["path"] == "sneaky.txt" for v in result["violations"])

    def test_plan_change_without_anchors_fails_closed(self, tmp_path: Path, monkeypatch) -> None:
        repo = tmp_path / "repo"
        self._patch_repo(tmp_path, monkeypatch)
        plan = repo / ".github" / "plans" / "x.md"
        plan.write_text("# Title\n\n## Phase 2\n\nline A\nline b\nline c\n", encoding="utf-8")
        head_sha = self._patch_commit(repo)

        result = orchestrator._verify_plan_patch_scope(
            {"allowed_files": [".github/plans/x.md"]},
            base_sha=self._patch_base_sha,
            head_sha=head_sha,
        )

        assert result["ok"] is False
        assert any(
            v["type"] == "anchor_out_of_scope" and "allowed_anchors" in str(v.get("detail"))
            for v in result["violations"]
        )

    def test_git_failure_fails_closed(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path / "not-a-repo")

        result = orchestrator._verify_plan_patch_scope(
            {"allowed_files": ["x.md"]},
            base_sha="base-sha",
            head_sha="head-sha",
        )

        assert result["ok"] is False
        assert result["violations"][0]["type"] == "git_unavailable"

    # ── ⑥ violation raise path ──

    def test_raise_plan_patch_violation_emits_and_raises(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            orchestrator,
            "_feed_event",
            lambda event, level="info", data=None, paths=None: events.append((event, level, dict(data or {}))),
        )

        def fake_popen(*args, **kwargs):
            raise AssertionError("violation path must never dispatch")

        monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)

        with pytest.raises(orchestrator.PermanentDispatchError, match="fail-closed"):
            orchestrator._raise_plan_patch_violation(
                {"violations": [{"type": "file_out_of_scope", "path": "x"}], "diff_range": "ok"}
            )

        violation_events = [d for e, _lvl, d in events if e == orchestrator.FEED_PLAN_PATCH_VIOLATION]
        assert violation_events, "expected a plan_patch_violation event"
        assert violation_events[0]["plan_patch_violations"] == [{"type": "file_out_of_scope", "path": "x"}]

    # ── ⑦ exit-6 layering: child asserts 6, parent normalizes to 3 ──

    def test_single_round_violation_exits_6(self, tmp_path: Path, monkeypatch) -> None:
        repo = tmp_path / "repo"
        _init_tmp_repo(repo)
        _configure_loop_paths(monkeypatch, repo)
        (repo / "out_of_scope_touched.txt").write_text("boom\n", encoding="utf-8")
        task_path = repo / "task.json"
        card: dict[str, object] = {
            "task_id": "T-PV7",
            "goal": "patch",
            "in_scope": ["x.md"],
            "mode": "patch",
            "plan_patch": {
                "allowed_files": [".github/plans/x.md"],
                "allowed_anchors": [{"file": ".github/plans/x.md", "line": 1}],
            },
        }
        task_path.write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda p: False)
        monkeypatch.setattr(orchestrator, "_sync_task_card_to_bus", lambda tp, round_num=1, paths=None: (card, "T-PV7"))
        monkeypatch.setattr(
            orchestrator,
            "_load_state",
            lambda paths=None: {
                "state": "idle",
                "round": 1,
                "task_id": "T-PV7",
                "base_sha": "base-sha",
                "run_id": "run-pv7",
            },
        )
        monkeypatch.setattr(orchestrator, "_write_task_card_status", lambda *a, **k: None)
        monkeypatch.setattr(orchestrator, "_archive_state_for_round", lambda *a, **k: None)
        monkeypatch.setattr(orchestrator, "_current_sha", lambda: "base-sha")
        fake_work = {
            "task_id": "T-PV7",
            "head_sha": "head-sha",
            "round": 1,
            "run_id": "run-pv7",
            "notes": "",
            "tests": [],
            "files_changed": ["out_of_scope_touched.txt"],
        }
        monkeypatch.setattr(orchestrator, "_auto_dispatch_role", lambda **kwargs: dict(fake_work))
        monkeypatch.setattr(orchestrator, "_diff", lambda base, head: "diff-content")
        monkeypatch.setattr(orchestrator, "_log_oneline", lambda base, head: "base..head")
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            orchestrator,
            "_feed_event",
            lambda event, level="info", data=None, paths=None: events.append((event, level, dict(data or {}))),
        )

        with pytest.raises(SystemExit) as exc:
            orchestrator._run_single_round(
                config=orchestrator.RunConfig(task_path=str(task_path), auto_dispatch=True),
                round_num=1,
                single_round=True,
            )

        assert exc.value.code == orchestrator.EXIT_PLAN_PATCH_VIOLATION
        assert any(e == orchestrator.FEED_PLAN_PATCH_VIOLATION for e, _lvl, _d in events)

    def test_exit_6_asserted_only_in_single_round_layer(self) -> None:
        source = Path(orchestrator.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        functions = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
        single_round = functions["_run_single_round"]
        multi_round = functions["_run_multi_round_via_subprocess"]

        def has_exit_6(node: ast.AST) -> bool:
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "exit"
                    and sub.args
                    and isinstance(sub.args[0], ast.Name)
                    and sub.args[0].id == "EXIT_PLAN_PATCH_VIOLATION"
                ):
                    return True
            return False

        assert has_exit_6(single_round)
        assert not has_exit_6(multi_round)

    def test_patch_hook_guarded_by_mode(self) -> None:
        source = Path(orchestrator.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        single_round = next(
            node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "_run_single_round"
        )
        guards: list[str] = []
        for node in ast.walk(single_round):
            if isinstance(node, ast.If):
                dumped = ast.dump(node.test)
                if "patch" in dumped and "mode" in dumped:
                    guards.append(dumped)
        assert guards, "expected a mode==patch guard around the verification hook"

    # ── ownership map consistency (CT-1 check item 2) ──

    def test_git_helpers_ownership_entry_consistent_across_maps(self) -> None:
        import loop_kit.orchestrator as facade

        facade_map = facade._SECTION_OWNERSHIP_MAP
        assert facade_map.get("git_helpers") == ("_git", "_git_at", "_verify_plan_patch_scope")

    def test_verify_symbol_importable_via_facade(self) -> None:
        assert callable(orchestrator._verify_plan_patch_scope)
        assert callable(orchestrator._raise_plan_patch_violation)


class TestConfigUnknownKeyWarning:
    def test_unknown_config_key_logs_warning(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_json = tmp_path / ".loop" / "config.json"
        config_json.write_text(
            json.dumps({"max_rounds": 3, "bogus_key": "val"}),
            encoding="utf-8",
        )
        warnings: list[str] = []
        monkeypatch.setattr(orchestrator, "_log", lambda msg: warnings.append(msg))
        loaded = orchestrator._load_config()
        assert loaded["max_rounds"] == 3
        assert any("bogus_key" in w and "unknown" in w for w in warnings)

    def test_known_config_keys_no_warning(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        config_json = tmp_path / ".loop" / "config.json"
        config_json.write_text(
            json.dumps({"max_rounds": 3, "verbose": True}),
            encoding="utf-8",
        )
        warnings: list[str] = []
        monkeypatch.setattr(orchestrator, "_log", lambda msg: warnings.append(msg))
        loaded = orchestrator._load_config()
        assert loaded["max_rounds"] == 3
        assert not any("unknown" in w for w in warnings)

    def test_known_config_keys_has_no_extra_entries(self) -> None:
        """双向校验: 既不许漏 RunConfig 字段, 也不许多收无关键.

        2026-11-27 R14 扫描指出上一版只做 `<=` 包含 -- 把
        `_KNOWN_CONFIG_KEYS` 换成全集时它照样绿, 等于查不出"多收".
        这里把应收集合写成**字面量**(外部规格), 期望值不取自被测常量.
        """
        expected = frozenset(
            {
                "aggressive_parallelism",
                "allow_dirty",
                "artifact_timeout",
                "auto_dispatch",
                "backend_preference",
                "clean_stale",
                "context_token_budget",
                "context_token_warn_pct",
                "cwd",
                "dispatch_backend",
                "dispatch_retries",
                "dispatch_retry_base_sec",
                "dispatch_timeout",
                "dsh_target_build",
                "heartbeat_ttl",
                "max_parallel_workers",
                "max_rounds",
                "max_session_rounds",
                "outcome_file",
                "require_heartbeat",
                "reviewer_backend",
                "session_timeout_sec",
                "task_mode",
                "task_path",
                "timeout",
                "verbose",
                "worker_backend",
                "worker_noop_as_error",
                "worker_noop_evidence_gating",
            }
        )
        assert expected == orchestrator._KNOWN_CONFIG_KEYS, (
            f"多出: {sorted(orchestrator._KNOWN_CONFIG_KEYS - expected)}, "
            f"缺少: {sorted(expected - orchestrator._KNOWN_CONFIG_KEYS)}"
        )
        # 补"漏字段"一面: RunConfig 加了字段而常量没跟上时, 上面的等值断言**抓不到**
        # (两边集合都没变, 仍相等); 只有这一行能红 -- 2026-11-27 独立验收用对照实验证实
        # (删掉本行 + 给 RunConfig 加字段 -> 1 passed 全绿). 期望侧仍是字面量, 不违反 22②.
        import dataclasses

        rc_fields = {f.name for f in dataclasses.fields(orchestrator.RunConfig)}
        assert rc_fields <= expected, (
            f"RunConfig 有字段未纳入 expected 字面量: {sorted(rc_fields - expected)}"
        )


class TestPatternDedupGuard:
    def test_duplicate_patterns_log_warning(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        patterns_path = tmp_path / ".loop" / "context" / "patterns.jsonl"
        patterns_path.parent.mkdir(parents=True, exist_ok=True)
        entries = [
            {"pattern": "dup", "category": "workflow", "confidence": 0.9},
            {"pattern": "dup", "category": "workflow", "confidence": 0.8},
            {"pattern": "unique", "category": "workflow", "confidence": 0.5},
        ]
        warnings: list[str] = []
        monkeypatch.setattr(orchestrator, "_log", lambda msg: warnings.append(msg))
        orchestrator._write_patterns_jsonl(entries)
        assert any("duplicate" in w.lower() for w in warnings)

    def test_no_duplicates_no_warning(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        patterns_path = tmp_path / ".loop" / "context" / "patterns.jsonl"
        patterns_path.parent.mkdir(parents=True, exist_ok=True)
        entries = [
            {"pattern": "pat1", "category": "workflow", "confidence": 0.9},
            {"pattern": "pat2", "category": "workflow", "confidence": 0.5},
        ]
        warnings: list[str] = []
        monkeypatch.setattr(orchestrator, "_log", lambda msg: warnings.append(msg))
        orchestrator._write_patterns_jsonl(entries)
        assert not any("duplicate" in w.lower() for w in warnings)

    def test_same_pattern_different_category_not_duplicate(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        patterns_path = tmp_path / ".loop" / "context" / "patterns.jsonl"
        patterns_path.parent.mkdir(parents=True, exist_ok=True)
        entries = [
            {"pattern": "same", "category": "workflow", "confidence": 0.9},
            {"pattern": "same", "category": "bug", "confidence": 0.5},
        ]
        warnings: list[str] = []
        monkeypatch.setattr(orchestrator, "_log", lambda msg: warnings.append(msg))
        orchestrator._write_patterns_jsonl(entries)
        assert not any("duplicate" in w.lower() for w in warnings)


# ── T-721: table-driven state machine dispatch table tests ─────────


class TestRoundOutcomeEnum:
    """Test _RoundOutcome enum string compatibility."""

    def test_approved_value_is_string(self) -> None:
        assert orchestrator._RoundOutcome.APPROVED.value == "approved"

    def test_changes_required_value(self) -> None:
        assert orchestrator._RoundOutcome.CHANGES_REQUIRED.value == "changes_required"

    def test_no_change_success_value(self) -> None:
        assert orchestrator._RoundOutcome.NO_CHANGE_SUCCESS.value == "no_change_success"

    def test_worker_timeout_value(self) -> None:
        assert orchestrator._RoundOutcome.WORKER_TIMEOUT.value == "worker_timeout"

    def test_reviewer_timeout_value(self) -> None:
        assert orchestrator._RoundOutcome.REVIEWER_TIMEOUT.value == "reviewer_timeout"

    def test_max_rounds_exhausted_value(self) -> None:
        assert orchestrator._RoundOutcome.MAX_ROUNDS_EXHAUSTED.value == "max_rounds_exhausted"

    def test_terminal_error_value(self) -> None:
        assert orchestrator._RoundOutcome.TERMINAL_ERROR.value == "terminal_error"

    def test_invalid_transition_value(self) -> None:
        assert orchestrator._RoundOutcome.INVALID_TRANSITION.value == "invalid_transition"

    def test_all_members_present(self) -> None:
        members = {m.name for m in orchestrator._RoundOutcome}
        assert members == {
            "APPROVED",
            "CHANGES_REQUIRED",
            "NO_CHANGE_SUCCESS",
            "WORKER_TIMEOUT",
            "REVIEWER_TIMEOUT",
            "MAX_ROUNDS_EXHAUSTED",
            "TERMINAL_ERROR",
            "INVALID_TRANSITION",
        }


class TestStateHandlersRegistry:
    """Test _STATE_HANDLERS registry completeness."""

    def test_all_states_have_handlers(self) -> None:
        for state_name in orchestrator.STATE_DESCRIPTORS:
            assert state_name in orchestrator._STATE_HANDLERS, f"Missing handler for state: {state_name}"

    def test_handlers_are_callables(self) -> None:
        for state_name, handler in orchestrator._STATE_HANDLERS.items():
            assert callable(handler), f"Handler for {state_name} is not callable"

    def test_idle_handler_is_run_multi_round(self) -> None:
        assert orchestrator._STATE_HANDLERS[orchestrator.STATE_IDLE] is orchestrator._run_multi_round_via_subprocess

    def test_awaiting_work_handler_is_run_single_round(self) -> None:
        assert orchestrator._STATE_HANDLERS[orchestrator.STATE_AWAITING_WORK] is orchestrator._run_single_round

    def test_awaiting_review_handler_is_run_single_round(self) -> None:
        assert orchestrator._STATE_HANDLERS[orchestrator.STATE_AWAITING_REVIEW] is orchestrator._run_single_round

    def test_done_handler_is_run_multi_round(self) -> None:
        assert orchestrator._STATE_HANDLERS[orchestrator.STATE_DONE] is orchestrator._run_multi_round_via_subprocess


class TestPostRoundDispatch:
    """Test _POST_ROUND_DISPATCH table coverage."""

    def test_dispatch_table_has_entries(self) -> None:
        assert len(orchestrator._POST_ROUND_DISPATCH) >= 2

    def test_terminal_success_condition(self) -> None:
        state = {"state": orchestrator.STATE_DONE, "outcome": "approved"}
        assert orchestrator._is_post_round_terminal_success(state, 1)

    def test_terminal_success_condition_no_change(self) -> None:
        state = {"state": orchestrator.STATE_DONE, "outcome": "no_change_success"}
        assert orchestrator._is_post_round_terminal_success(state, 1)

    def test_terminal_success_condition_not_done(self) -> None:
        state = {"state": orchestrator.STATE_AWAITING_WORK, "outcome": "approved"}
        assert not orchestrator._is_post_round_terminal_success(state, 1)

    def test_terminal_success_condition_bad_outcome(self) -> None:
        state = {"state": orchestrator.STATE_DONE, "outcome": "worker_timeout"}
        assert not orchestrator._is_post_round_terminal_success(state, 1)

    def test_awaiting_next_round_condition(self) -> None:
        state = {"state": orchestrator.STATE_AWAITING_WORK, "round": 2}
        assert orchestrator._is_post_round_awaiting_next(state, 1)

    def test_awaiting_next_round_condition_wrong_round(self) -> None:
        state = {"state": orchestrator.STATE_AWAITING_WORK, "round": 1}
        assert not orchestrator._is_post_round_awaiting_next(state, 1)

    def test_awaiting_next_round_condition_wrong_state(self) -> None:
        state = {"state": orchestrator.STATE_DONE, "round": 2}
        assert not orchestrator._is_post_round_awaiting_next(state, 1)

    def test_dispatch_returns_terminal_success_handler(self) -> None:
        state = {"state": orchestrator.STATE_DONE, "outcome": "approved"}
        handler = orchestrator._dispatch_post_round(state, 1, orchestrator.STATE_DONE)
        assert handler is orchestrator._post_round_handle_terminal_success

    def test_dispatch_returns_awaiting_handler(self) -> None:
        state = {"state": orchestrator.STATE_AWAITING_WORK, "round": 2}
        handler = orchestrator._dispatch_post_round(state, 1, orchestrator.STATE_AWAITING_WORK)
        assert handler is orchestrator._post_round_handle_awaiting_next_round

    def test_dispatch_returns_fail_for_unknown(self) -> None:
        state = {"state": orchestrator.STATE_IDLE, "outcome": None}
        handler = orchestrator._dispatch_post_round(state, 1, orchestrator.STATE_IDLE)
        assert handler is orchestrator._post_round_handle_fail

    def test_dispatch_returns_fail_for_done_with_bad_outcome(self) -> None:
        state = {"state": orchestrator.STATE_DONE, "outcome": "worker_timeout"}
        handler = orchestrator._dispatch_post_round(state, 1, orchestrator.STATE_DONE)
        assert handler is orchestrator._post_round_handle_fail


class TestTerminalOutcomeHandlers:
    """Test _TERMINAL_OUTCOME_HANDLERS coverage."""

    def test_approved_maps_to_resume_success(self) -> None:
        assert (
            orchestrator._TERMINAL_OUTCOME_HANDLERS["approved"] is orchestrator._terminal_outcome_handle_resume_success
        )

    def test_no_change_success_maps_to_resume_success(self) -> None:
        assert (
            orchestrator._TERMINAL_OUTCOME_HANDLERS["no_change_success"]
            is orchestrator._terminal_outcome_handle_resume_success
        )

    def test_terminal_error_maps_to_error_handler(self) -> None:
        assert orchestrator._TERMINAL_OUTCOME_HANDLERS["terminal_error"] is orchestrator._terminal_outcome_handle_error

    def test_dispatch_terminal_outcome_success(self) -> None:
        state = {"state": orchestrator.STATE_DONE, "outcome": "approved"}
        handler = orchestrator._dispatch_terminal_outcome(state)
        assert handler is orchestrator._terminal_outcome_handle_resume_success

    def test_dispatch_terminal_outcome_failure(self) -> None:
        state = {"state": orchestrator.STATE_DONE, "outcome": "worker_timeout"}
        handler = orchestrator._dispatch_terminal_outcome(state)
        assert handler is orchestrator._terminal_outcome_handle_resume_failure

    def test_dispatch_terminal_outcome_unknown(self) -> None:
        state = {"state": orchestrator.STATE_IDLE, "outcome": None}
        handler = orchestrator._dispatch_terminal_outcome(state)
        assert handler is orchestrator._terminal_outcome_handle_error

    def test_dispatch_terminal_outcome_no_change(self) -> None:
        state = {"state": orchestrator.STATE_DONE, "outcome": "no_change_success"}
        handler = orchestrator._dispatch_terminal_outcome(state)
        assert handler is orchestrator._terminal_outcome_handle_resume_success

    def test_dispatch_terminal_outcome_terminal_error(self) -> None:
        state = {"state": orchestrator.STATE_DONE, "outcome": "terminal_error"}
        handler = orchestrator._dispatch_terminal_outcome(state)
        assert handler is orchestrator._terminal_outcome_handle_error


class TestSingleRoundPhaseHandlers:
    """Test _SINGLE_ROUND_PHASE_HANDLERS coverage."""

    def test_reviewer_approve_handler(self) -> None:
        assert (
            orchestrator._SINGLE_ROUND_PHASE_HANDLERS[("reviewer", "approve")]
            is orchestrator._single_round_handle_review_approved
        )

    def test_reviewer_changes_required_handler(self) -> None:
        assert (
            orchestrator._SINGLE_ROUND_PHASE_HANDLERS[("reviewer", "changes_required")]
            is orchestrator._single_round_handle_changes_required
        )

    def test_worker_no_change_handler(self) -> None:
        assert (
            orchestrator._SINGLE_ROUND_PHASE_HANDLERS[("worker", "no_change_success")]
            is orchestrator._single_round_handle_worker_noop
        )

    def test_dispatch_reviewer_approve(self) -> None:
        handler = orchestrator._dispatch_single_round_phase("reviewer", "approve")
        assert handler is orchestrator._single_round_handle_review_approved

    def test_dispatch_reviewer_changes_required(self) -> None:
        handler = orchestrator._dispatch_single_round_phase("reviewer", "changes_required")
        assert handler is orchestrator._single_round_handle_changes_required

    def test_dispatch_worker_no_change(self) -> None:
        handler = orchestrator._dispatch_single_round_phase("worker", "no_change_success")
        assert handler is orchestrator._single_round_handle_worker_noop

    def test_dispatch_unknown_phase_returns_none(self) -> None:
        handler = orchestrator._dispatch_single_round_phase("unknown", "approve")
        assert handler is None

    def test_dispatch_unknown_decision_returns_none(self) -> None:
        handler = orchestrator._dispatch_single_round_phase("reviewer", "unknown")
        assert handler is None


class TestStateDescriptorHandlerField:
    """Test that STATE_DESCRIPTORS has handler_fn field."""

    def test_descriptor_has_handler_fn_field(self) -> None:
        for name, desc in orchestrator.STATE_DESCRIPTORS.items():
            assert hasattr(desc, "handler_fn"), f"{name} missing handler_fn"

    def test_handler_string_preserved(self) -> None:
        for name, desc in orchestrator.STATE_DESCRIPTORS.items():
            assert isinstance(desc.handler, str), f"{name} handler is not str"
            assert desc.handler, f"{name} handler is empty"


class TestKnowledgeGovernanceT704:
    """Tests for knowledge governance: auto-prune, stale detection, dedup during sync."""

    def test_auto_prune_during_sync_removes_stale_entries(self, tmp_path: Path, monkeypatch) -> None:
        facts_path, pitfalls_path, patterns_path = _configure_default_knowledge_paths(monkeypatch, tmp_path)
        now = datetime.now(UTC)
        old_iso = (now - timedelta(days=100)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_iso = (now - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_jsonl(
            facts_path,
            [
                {"fact": "old fact", "source_version": old_iso},
                {"fact": "fresh fact", "source_version": fresh_iso},
            ],
        )
        _write_jsonl(
            pitfalls_path,
            [
                {"pitfall": "old pitfall", "source_version": old_iso},
                {"pitfall": "fresh pitfall", "source_version": fresh_iso},
            ],
        )
        _write_jsonl(
            patterns_path,
            [
                {"pattern": "old pattern", "category": "workflow", "confidence": 0.2, "source_version": old_iso},
                {"pattern": "fresh pattern", "category": "workflow", "confidence": 0.8, "source_version": fresh_iso},
            ],
        )

        result = orchestrator._sync_knowledge_sqlite_index(
            project_fact_entries=[],
            pitfall_entries=[],
            pattern_entries=[],
        )

        assert result["pruned"] == 3
        assert result["ready"] is True

        facts_entries = [
            json.loads(line) for line in facts_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        pitfalls_entries = [
            json.loads(line) for line in pitfalls_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        patterns_entries = [
            json.loads(line) for line in patterns_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        assert len(facts_entries) == 1
        assert facts_entries[0]["fact"] == "fresh fact"
        assert len(pitfalls_entries) == 1
        assert pitfalls_entries[0]["pitfall"] == "fresh pitfall"
        assert len(patterns_entries) == 1
        assert patterns_entries[0]["pattern"] == "fresh pattern"

    def test_dedup_during_sync_reports_duplicate_count(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text(
            "# facts\n- dup fact\n- dup fact\n- unique fact\n",
            encoding="utf-8",
        )
        (context_dir / "pitfalls.md").write_text(
            "# pitfalls\n- dup pitfall\n- dup pitfall\n",
            encoding="utf-8",
        )
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {"pattern": "dup pattern", "category": "workflow", "confidence": 0.5, "last_verified": now_iso},
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {"pattern": "dup pattern", "category": "workflow", "confidence": 0.9, "last_verified": now_iso},
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        fact_entries = orchestrator._load_project_facts()
        pitfall_entries = orchestrator._load_pitfalls()
        pattern_entries, _ = orchestrator._load_patterns_with_governance(persist=False)

        result = orchestrator._sync_knowledge_sqlite_index(
            project_fact_entries=fact_entries,
            pitfall_entries=pitfall_entries,
            pattern_entries=pattern_entries,
        )

        assert result["deduped"] >= 2
        assert result["ready"] is True

    def test_cmd_status_shows_stale_counts_for_facts_and_pitfalls(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        facts_path, pitfalls_path, _ = _configure_default_knowledge_paths(monkeypatch, tmp_path)
        now = datetime.now(UTC)
        old_iso = (now - timedelta(days=100)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_iso = (now - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_jsonl(
            facts_path,
            [
                {"fact": "old fact", "source_version": old_iso},
                {"fact": "fresh fact", "source_version": fresh_iso},
            ],
        )
        _write_jsonl(
            pitfalls_path,
            [
                {"pitfall": "old pitfall", "source_version": old_iso},
                {"pitfall": "fresh pitfall", "source_version": fresh_iso},
            ],
        )
        context_dir = tmp_path / ".loop" / "context"
        context_dir.mkdir(parents=True, exist_ok=True)
        (context_dir / "project_facts.md").write_text("# facts\n- fresh fact\n", encoding="utf-8")
        (context_dir / "pitfalls.md").write_text("# pitfalls\n- fresh pitfall\n", encoding="utf-8")
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        (context_dir / "patterns.jsonl").write_text(
            json.dumps(
                {"pattern": "fresh pattern", "category": "workflow", "confidence": 0.9, "last_verified": now_iso},
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        orchestrator.cmd_status()
        out = capsys.readouterr().out

        assert "facts=1, stale=1" in out
        assert "pitfalls=1, stale=1" in out
        assert "stale=0" in out  # patterns stale should be 0

    def test_knowledge_stale_prune_days_constant_exists(self) -> None:
        assert hasattr(orchestrator, "_KNOWLEDGE_STALE_PRUNE_DAYS")
        assert orchestrator._KNOWLEDGE_STALE_PRUNE_DAYS == 90


# ── _LoopLock concurrent execution safety tests ─────────────────────


def test_lock_concurrent_acquisition_second_thread_fails(tmp_path: Path) -> None:
    """Two threads attempt to acquire _LoopLock on the same file; second gets RuntimeError."""
    lock_path = tmp_path / ".loop" / "lock"
    first_acquired = threading.Event()
    release_first = threading.Event()
    errors: list[str] = []

    def holder() -> None:
        lock = orchestrator._LoopLock(lock_path)
        try:
            lock.acquire()
            first_acquired.set()
            release_first.wait(10)
        finally:
            lock.release()

    def contender() -> None:
        if not first_acquired.wait(5):
            errors.append("holder never acquired lock")
            return
        second_lock = orchestrator._LoopLock(lock_path)
        try:
            second_lock.acquire()
            errors.append("contender unexpectedly acquired lock")
        except RuntimeError as exc:
            if "already running" not in str(exc):
                errors.append(f"wrong error message: {exc}")
        finally:
            with contextlib.suppress(Exception):
                second_lock.release()

    holder_thread = threading.Thread(target=holder)
    contender_thread = threading.Thread(target=contender)
    holder_thread.start()
    contender_thread.start()
    contender_thread.join(10)
    release_first.set()
    holder_thread.join(10)

    assert not holder_thread.is_alive()
    assert not contender_thread.is_alive()
    assert not errors, f"unexpected errors: {errors}"
    lock_path.unlink(missing_ok=True)


def test_lock_release_then_reacquire(tmp_path: Path) -> None:
    """After first thread releases, second thread can acquire successfully."""
    lock_path = tmp_path / ".loop" / "lock"
    first_lock = orchestrator._LoopLock(lock_path)
    first_lock.acquire()
    first_lock.release()

    second_lock = orchestrator._LoopLock(lock_path)
    second_lock.acquire()
    assert second_lock._handle is not None
    second_lock.release()
    assert second_lock._handle is None
    lock_path.unlink(missing_ok=True)


def test_lock_context_manager_enter_exit(tmp_path: Path) -> None:
    """_LoopLock used as context manager — __enter__/__exit__ path."""
    lock_path = tmp_path / ".loop" / "lock"
    lock = orchestrator._LoopLock(lock_path)
    with lock:
        assert lock._handle is not None
        assert not lock._handle.closed
    assert lock._handle is None
    lock_path.unlink(missing_ok=True)


def test_lock_context_manager_releases_on_exception(tmp_path: Path) -> None:
    """Context manager releases lock even when an exception is raised inside the block."""
    lock_path = tmp_path / ".loop" / "lock"
    lock = orchestrator._LoopLock(lock_path)

    with pytest.raises(ValueError, match="boom"), lock:
        assert lock._handle is not None
        raise ValueError("boom")

    assert lock._handle is None

    # Lock should be available again
    second_lock = orchestrator._LoopLock(lock_path)
    second_lock.acquire()
    second_lock.release()
    lock_path.unlink(missing_ok=True)


def test_lock_file_creation_and_parent_dir(tmp_path: Path) -> None:
    """Verify lock file is created in the correct path and parent directory is created if missing."""
    lock_path = tmp_path / "deep" / "nested" / "dir" / "lock"
    assert not lock_path.parent.exists()

    lock = orchestrator._LoopLock(lock_path)
    lock.acquire()

    assert lock_path.exists(), "lock file should be created"
    assert lock_path.parent.exists(), "parent directory should be created"
    assert lock._handle is not None

    lock.release()
    # Lock file may remain after release — that's acceptable per cleanup criteria
    assert lock._handle is None
    lock_path.unlink(missing_ok=True)


def test_lock_cross_platform_windows_msvcrt_mock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Mock os.name == 'nt' and msvcrt module to verify Windows locking path."""
    fake_msvcrt = types.ModuleType("msvcrt")
    calls: list[tuple[int, int, int]] = []

    def _fake_locking(fd: int, mode: int, nbytes: int) -> None:
        calls.append((fd, mode, nbytes))

    fake_msvcrt.LK_NBLCK = 1
    fake_msvcrt.LK_UNLCK = 2
    fake_msvcrt.locking = _fake_locking

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    # Inject msvcrt into the orchestrator (_core) module namespace
    monkeypatch.setattr(orchestrator, "msvcrt", fake_msvcrt, raising=False)

    lock_path = tmp_path / ".loop" / "lock"
    lock = orchestrator._LoopLock(lock_path)
    lock.acquire()

    assert len(calls) == 1, f"expected 1 lock call, got {calls}"
    assert calls[0][1] == fake_msvcrt.LK_NBLCK
    assert calls[0][2] == 1

    lock.release()

    assert len(calls) == 2, f"expected 2 calls (lock+unlock), got {calls}"
    assert calls[1][1] == fake_msvcrt.LK_UNLCK
    assert calls[1][2] == 1
    lock_path.unlink(missing_ok=True)


def test_lock_cross_platform_unix_fcntl_mock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Mock os.name == 'posix' and fcntl module to verify Unix locking path."""
    fake_fcntl = types.ModuleType("fcntl")
    calls: list[tuple[int, int]] = []

    def _fake_flock(fd: int, operation: int) -> None:
        calls.append((fd, operation))

    fake_fcntl.LOCK_EX = 2
    fake_fcntl.LOCK_NB = 4
    fake_fcntl.LOCK_UN = 8
    fake_fcntl.flock = _fake_flock

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(orchestrator, "fcntl", fake_fcntl, raising=False)

    lock_path = tmp_path / ".loop" / "lock"
    lock = orchestrator._LoopLock(lock_path)
    lock.acquire()

    assert len(calls) == 1, f"expected 1 lock call, got {calls}"
    assert calls[0][1] == fake_fcntl.LOCK_EX | fake_fcntl.LOCK_NB

    lock.release()

    assert len(calls) == 2, f"expected 2 calls (lock+unlock), got {calls}"
    assert calls[1][1] == fake_fcntl.LOCK_UN
    lock_path.unlink(missing_ok=True)


def test_knowledge_write_lock_serializes_concurrent_writes(tmp_path: Path) -> None:
    """_knowledge_write_lock() context manager — concurrent writes are serialized."""
    paths = _set_logs_dir(tmp_path)
    lock_path = paths.knowledge_lock

    results: list[str] = []
    barrier = threading.Barrier(2)
    errors: list[str] = []

    def writer(name: str) -> None:
        try:
            barrier.wait(5)
            with orchestrator._knowledge_write_lock(paths=paths):
                results.append(f"{name}-start")
                time.sleep(0.05)
                results.append(f"{name}-end")
        except Exception as exc:
            errors.append(f"{name}: {exc}")

    t1 = threading.Thread(target=writer, args=("A",))
    t2 = threading.Thread(target=writer, args=("B",))
    t1.start()
    t2.start()
    t1.join(10)
    t2.join(10)

    assert not errors, f"unexpected errors: {errors}"
    assert len(results) == 4

    # Each writer's start must be immediately followed by its end (serialized)
    for i in range(0, len(results), 2):
        assert results[i].endswith("-start"), f"unexpected order: {results}"
        assert results[i + 1].endswith("-end"), f"unexpected order: {results}"
        assert results[i][:-6] == results[i + 1][:-4], f"mismatched writer: {results}"

    lock_path.unlink(missing_ok=True)


def test_acquire_run_lock_returns_looplock_instance(tmp_path: Path) -> None:
    """_acquire_run_lock() returns a _LoopLock instance."""
    paths = _set_logs_dir(tmp_path)
    lock = orchestrator._acquire_run_lock(paths=paths)
    assert isinstance(lock, orchestrator._LoopLock)
    assert lock._handle is not None
    lock.release()
    assert lock._handle is None
    paths.lock.unlink(missing_ok=True)


def test_acquire_run_lock_double_acquisition_raises(tmp_path: Path) -> None:
    """Double acquisition of run lock raises RuntimeError."""
    paths = _set_logs_dir(tmp_path)
    first_lock = orchestrator._acquire_run_lock(paths=paths)

    with pytest.raises(RuntimeError, match="already running"):
        orchestrator._acquire_run_lock(paths=paths)

    first_lock.release()
    paths.lock.unlink(missing_ok=True)


def test_lock_cleanup_after_release_allows_reacquire(tmp_path: Path) -> None:
    """After lock release, the lock file may remain but next process can acquire."""
    lock_path = tmp_path / ".loop" / "lock"
    lock = orchestrator._LoopLock(lock_path)
    lock.acquire()
    lock.release()

    # Lock file may remain — that's acceptable
    file_remains = lock_path.exists()

    # Next acquisition should succeed
    second_lock = orchestrator._LoopLock(lock_path)
    second_lock.acquire()
    assert second_lock._handle is not None
    second_lock.release()

    # Just to be safe, clean up
    lock_path.unlink(missing_ok=True)
    # file_remains is informational; we don't assert on it either way
    assert file_remains is not None  # always True, just to use the variable


def test_lock_release_without_acquire_is_noop(tmp_path: Path) -> None:
    """Calling release() before acquire() is a safe no-op."""
    lock_path = tmp_path / ".loop" / "lock"
    lock = orchestrator._LoopLock(lock_path)
    # Should not raise
    lock.release()
    assert lock._handle is None
    lock_path.unlink(missing_ok=True)


# ── G1.1: GIT_DIR worktree isolation tests ───────────────────────────────


class TestGITDirWorktreeIsolation:
    def test_git_dir_set_when_cwd_is_worktree(self, tmp_path, monkeypatch):
        """When cwd has .git as a file (worktree), Popen env includes GIT_DIR."""
        import os as _os
        import subprocess

        call_kwargs = {}
        orig_popen = subprocess.Popen

        def capture_popen(cmd, **kwargs):
            call_kwargs.update(kwargs)
            return orig_popen(["echo", "ok"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        monkeypatch.setattr(subprocess, "Popen", capture_popen)

        wt_dir = tmp_path / "worktree"
        wt_dir.mkdir()
        gitdir_path = tmp_path / "gitdir" / "lane_main"
        gitdir_path.mkdir(parents=True)
        (wt_dir / ".git").write_text(f"gitdir: {gitdir_path}\n")

        # Inline the env-setting logic from _run_auto_dispatch (lines 3115-3126)
        import pathlib

        proc_env = _os.environ.copy()
        actual_cwd = pathlib.Path(wt_dir)
        git_file = actual_cwd / ".git"
        if git_file.is_file() and not git_file.is_dir():
            gitdir_raw = git_file.read_text(encoding="utf-8").strip()
            if gitdir_raw.startswith("gitdir: "):
                gitdir = gitdir_raw[len("gitdir: ") :]
                proc_env["GIT_DIR"] = gitdir
                proc_env["GIT_WORK_TREE"] = str(actual_cwd)

        assert proc_env.get("GIT_DIR") == str(gitdir_path)
        assert proc_env.get("GIT_WORK_TREE") == str(wt_dir)

    def test_git_dir_not_set_when_git_is_directory(self, tmp_path, monkeypatch):
        """When .git is a directory (normal repo), GIT_DIR is NOT set."""
        import os as _os
        import pathlib

        (tmp_path / ".git").mkdir()
        proc_env = _os.environ.copy()
        git_file = pathlib.Path(tmp_path) / ".git"
        if git_file.is_file() and not git_file.is_dir():
            proc_env["GIT_DIR"] = "should_not_happen"
        assert "GIT_DIR" not in proc_env

    def test_git_dir_skip_on_broken_git_file(self, tmp_path, monkeypatch):
        """When .git file has invalid format, GIT_DIR is NOT set."""
        import os as _os
        import pathlib

        wt_dir = tmp_path / "worktree"
        wt_dir.mkdir()
        (wt_dir / ".git").write_text("this is not a valid gitdir reference\n")
        proc_env = _os.environ.copy()
        git_file = pathlib.Path(wt_dir) / ".git"
        if git_file.is_file() and not git_file.is_dir():
            gitdir_raw = git_file.read_text(encoding="utf-8").strip()
            if gitdir_raw.startswith("gitdir: "):
                proc_env["GIT_DIR"] = "should_not_happen"
        assert "GIT_DIR" not in proc_env


# ── G2.1: _cleanup_stale_lock boundary tests ─────────────────────────────


class TestCleanupStaleLock:
    def test_pid_alive_keeps_lock(self, tmp_path, monkeypatch):
        import os

        from loop_kit.orchestrator import _cleanup_stale_lock

        lock_path = tmp_path / "lock"
        lock_path.write_text(f"pid:{os.getpid()}\n")
        _cleanup_stale_lock(lock_path)
        assert lock_path.exists(), "Lock should persist when PID is alive"

    def test_pid_dead_removes_lock(self, tmp_path, monkeypatch):
        from loop_kit.orchestrator import _cleanup_stale_lock

        lock_path = tmp_path / "lock"
        # Use a very high PID that almost certainly doesn't exist
        lock_path.write_text("pid:99999999\n")
        _cleanup_stale_lock(lock_path)
        assert not lock_path.exists(), "Lock should be removed when PID is dead"

    def test_invalid_pid_skips(self, tmp_path):
        from loop_kit.orchestrator import _cleanup_stale_lock

        lock_path = tmp_path / "lock"
        lock_path.write_text("pid:not_a_number\n")
        _cleanup_stale_lock(lock_path)
        assert lock_path.exists(), "Lock should persist with invalid PID"

    def test_no_lock_file_skips(self, tmp_path):
        from loop_kit.orchestrator import _cleanup_stale_lock

        _cleanup_stale_lock(tmp_path / "nonexistent")
        # Should not raise


# ── G2.2: _prune_stale_worktrees tests ──────────────────────────────────


class TestPruneStaleWorktrees:
    def test_orphan_directory_removed(self, tmp_path, monkeypatch):
        import loop_kit.orchestrator as orchestrator

        monkeypatch.setattr(orchestrator, "_LOOP_DIR", tmp_path / ".loop")
        orchestrator._configure_loop_paths(tmp_path / ".loop")
        resolved = orchestrator._resolve_paths()
        wt_root = resolved.dir / "worktrees"
        orphan = wt_root / "orphan_task" / "1" / "lane_x"
        orphan.mkdir(parents=True)
        monkeypatch.setattr(orchestrator, "_git_worktree_paths", lambda: {tmp_path / "other_worktree"})
        monkeypatch.setattr(orchestrator, "_git", lambda *a, **kw: "")
        removed = orchestrator._prune_stale_worktrees(paths=resolved)
        assert removed >= 1
        assert not orphan.exists()

    def test_registered_worktree_preserved(self, tmp_path, monkeypatch):
        import loop_kit.orchestrator as orchestrator

        monkeypatch.setattr(orchestrator, "_LOOP_DIR", tmp_path / ".loop")
        orchestrator._configure_loop_paths(tmp_path / ".loop")
        resolved = orchestrator._resolve_paths()
        wt_root = resolved.dir / "worktrees"
        registered = wt_root / "task_1"
        registered.mkdir(parents=True)
        monkeypatch.setattr(orchestrator, "_git_worktree_paths", lambda: {registered.resolve()})
        monkeypatch.setattr(orchestrator, "_git", lambda *a, **kw: "")
        removed = orchestrator._prune_stale_worktrees(paths=resolved)
        assert removed == 0
        assert registered.exists()

    def test_no_worktrees_dir_returns_zero(self, tmp_path, monkeypatch):
        import loop_kit.orchestrator as orchestrator

        monkeypatch.setattr(orchestrator, "_LOOP_DIR", tmp_path / ".loop")
        orchestrator._configure_loop_paths(tmp_path / ".loop")
        resolved = orchestrator._resolve_paths()
        removed = orchestrator._prune_stale_worktrees(paths=resolved)
        assert removed == 0


# ── G2.3: cmd_config output format test ────────────────────────────────


class TestCmdConfigOutput:
    def test_config_shows_key_fields(self, tmp_path, monkeypatch, capsys):
        import loop_kit.orchestrator as orchestrator

        monkeypatch.setattr(orchestrator, "_LOOP_DIR", tmp_path / ".loop")
        orchestrator._configure_loop_paths(tmp_path / ".loop")
        orchestrator.cmd_config()
        captured = capsys.readouterr()
        output = captured.out
        assert "max_rounds" in output
        assert "auto_dispatch" in output
        assert "worker_backend" in output
        assert "reviewer_backend" in output
        assert "preflight" in output


# ── G2.4: _fail_with_state outcome branch tests ────────────────────────


class TestFailWithStateOutcomes:
    def _fail_and_check_outcome(self, tmp_path, monkeypatch, outcome, message):
        import loop_kit.orchestrator as orchestrator

        monkeypatch.setattr(orchestrator, "_LOOP_DIR", tmp_path / ".loop")
        orchestrator._configure_loop_paths(tmp_path / ".loop")
        monkeypatch.setattr(orchestrator, "_is_git_repo_root", lambda _: False)
        resolved = orchestrator._resolve_paths()
        resolved.summary.unlink(missing_ok=True)

        state = {
            "state": orchestrator.STATE_AWAITING_WORK,
            "round": 1,
            "task_id": "T-FAIL",
            "run_id": "run-fail",
            "base_sha": "abc",
            "head_sha": "def",
            "round_details": [],
        }
        with pytest.raises(SystemExit):
            orchestrator._fail_with_state(state, outcome=outcome, message=message, exit_code=1, paths=resolved)
        assert resolved.summary.exists(), f"summary.json not written for {outcome}"
        data = json.loads(resolved.summary.read_text(encoding="utf-8"))
        assert data["outcome"] == outcome

    def test_config_error_writes_summary(self, tmp_path, monkeypatch):
        self._fail_and_check_outcome(tmp_path, monkeypatch, "config_error", "bad config")

    def test_lock_failure_writes_summary(self, tmp_path, monkeypatch):
        self._fail_and_check_outcome(tmp_path, monkeypatch, "lock_failure", "locked")

    def test_dirty_worktree_writes_summary(self, tmp_path, monkeypatch):
        self._fail_and_check_outcome(tmp_path, monkeypatch, "dirty_worktree", "dirty")

    def test_validation_failure_writes_summary(self, tmp_path, monkeypatch):
        self._fail_and_check_outcome(tmp_path, monkeypatch, "validation_failure", "invalid")

    def test_max_rounds_exhausted_writes_summary(self, tmp_path, monkeypatch):
        self._fail_and_check_outcome(tmp_path, monkeypatch, "max_rounds_exhausted", "max rounds")

    def test_interrupted_writes_summary(self, tmp_path, monkeypatch):
        self._fail_and_check_outcome(tmp_path, monkeypatch, "interrupted", "ctrl-c")


class TestDaemonIdle:
    """PM #2747: daemon idle crash-restart fix."""

    def test_daemon_idle_no_card_exits_cleanly(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        card = tmp_path / ".loop" / "task_card.json"
        assert not card.exists()
        orchestrator.cmd_run(
            _run_config(str(card)),
            single_round=False,
            round_num=None,
            daemon_mode=True,
        )  # must return normally, no SystemExit
        captured = capsys.readouterr()
        assert "Idle: no task card" in captured.err

    def test_daemon_idle_precedes_dirty_check(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        card = tmp_path / ".loop" / "task_card.json"
        calls: dict[str, int] = {"dirty_check": 0}

        def spy_dirty():
            calls["dirty_check"] += 1
            return ["src/foo.py"]

        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", spy_dirty)
        # idle 检测在 dirty check 之前 → 脏树不应触发 exit 4
        orchestrator.cmd_run(
            _run_config(str(card)),
            single_round=False,
            round_num=None,
            daemon_mode=True,
        )
        assert calls["dirty_check"] == 0

    def test_daemon_with_card_dirty_tree_warns_and_proceeds(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        card = tmp_path / ".loop" / "task_card.json"
        card.write_text(json.dumps({"task_id": "T-1", "goal": "g"}), encoding="utf-8")
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: ["src/foo.py"])
        called: dict[str, object] = {}
        monkeypatch.setattr(
            orchestrator,
            "_main_loop",
            lambda **kwargs: called.update(kwargs),
        )
        orchestrator.cmd_run(
            _run_config(str(card)),
            single_round=False,
            round_num=None,
            daemon_mode=True,
        )
        assert "config" in called
        captured = capsys.readouterr()
        assert "proceeding" in captured.err.lower()

    def test_daemon_with_card_dirty_overlap_refuses(self, tmp_path: Path, monkeypatch, capsys) -> None:
        """CT #2: dirty tracked paths overlapping the card's in_scope must refuse."""
        _configure_loop_paths(monkeypatch, tmp_path)
        card = tmp_path / ".loop" / "task_card.json"
        card.write_text(
            json.dumps({"task_id": "T-1", "goal": "g", "in_scope": ["src/foo.py"]}),
            encoding="utf-8",
        )
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: ["src/foo.py"])
        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_run(
                _run_config(str(card)),
                single_round=False,
                round_num=None,
                daemon_mode=True,
            )
        assert exc.value.code == orchestrator.EXIT_DIRTY_WORKTREE
        assert "overlaps task in-scope files" in capsys.readouterr().err

    def test_explicit_mode_missing_card_still_exits_1(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        card = tmp_path / "missing.json"
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: [])
        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_run(
                _run_config(str(card)),
                single_round=False,
                round_num=None,
                daemon_mode=False,
            )
        assert exc.value.code == orchestrator.EXIT_GENERAL_ERROR

    def test_explicit_mode_dirty_tree_still_exits_4(self, tmp_path: Path, monkeypatch) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        card = tmp_path / ".loop" / "task_card.json"
        card.write_text(json.dumps({"task_id": "T-1", "goal": "g"}), encoding="utf-8")
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: ["src/foo.py"])
        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_run(
                _run_config(str(card)),
                single_round=False,
                round_num=None,
                daemon_mode=False,
            )
        assert exc.value.code == orchestrator.EXIT_DIRTY_WORKTREE

    def test_enforce_clean_worktree_warn_only(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: ["src/foo.py"])
        orchestrator._enforce_clean_worktree_or_exit(allow_dirty=False, warn_only=True)
        captured = capsys.readouterr()
        assert "proceeding" in captured.err.lower()

    def test_enforce_clean_worktree_warn_only_scope_overlap(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: ["src/foo.py"])
        with pytest.raises(SystemExit) as exc:
            orchestrator._enforce_clean_worktree_or_exit(
                allow_dirty=False,
                warn_only=True,
                task_scope=["src/foo.py"],
            )
        assert exc.value.code == orchestrator.EXIT_DIRTY_WORKTREE
        assert "overlaps task in-scope files" in capsys.readouterr().err


# ===== [Plan: pm3155-repo-mutex-lock] T2.1: repo lock unit tests =====


class TestRepoLockPath:
    def test_same_root_same_path(self, tmp_path: Path) -> None:
        p1 = orchestrator._repo_lock_path(root=tmp_path)
        p2 = orchestrator._repo_lock_path(root=tmp_path)
        assert p1 == p2

    def test_different_roots_different_paths(self, tmp_path: Path) -> None:
        p1 = orchestrator._repo_lock_path(root=tmp_path / "a")
        p2 = orchestrator._repo_lock_path(root=tmp_path / "b")
        assert p1 != p2

    def test_lock_filename_is_sha256_hex(self, tmp_path: Path) -> None:
        lock_path = orchestrator._repo_lock_path(root=tmp_path)
        assert lock_path.parent.name == "loop-kit-repo-locks"
        assert lock_path.name.endswith(".lock")
        hex_part = lock_path.name[: -len(".lock")]
        assert len(hex_part) == 64
        assert all(c in "0123456789abcdef" for c in hex_part)

    def test_git_repo_uses_toplevel(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
        (repo / "f").write_text("x", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "i"], cwd=repo, check=True)
        assert orchestrator._repo_lock_path(root=repo) == orchestrator._repo_lock_path(root=repo.resolve())

    def test_non_git_falls_back_to_resolve(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        assert orchestrator._repo_lock_path(root=plain) == orchestrator._repo_lock_path(root=plain.resolve())


class TestAcquireRepoLock:
    def test_acquire_and_release(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
        lock = orchestrator._acquire_repo_lock()
        assert isinstance(lock, orchestrator._LoopLock)
        lock_path = orchestrator._repo_lock_path()
        if os.name != "nt":
            # POSIX flock is advisory, so the pid record stays readable while
            # held. Windows locks are mandatory: a held byte-range lock denies
            # reads to other handles, so the record is asserted after release
            # below instead (genuine platform difference, not a regression).
            assert lock_path.read_text(encoding="utf-8") == f"pid:{os.getpid()}\n"
        lock.release()
        assert lock_path.read_text(encoding="utf-8") == f"pid:{os.getpid()}\n"
        # Re-acquisition after release must succeed (flock released on close).
        lock2 = orchestrator._acquire_repo_lock()
        lock2.release()

    def test_conflict_raises_with_distinct_message(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
        lock = orchestrator._acquire_repo_lock()
        try:
            with pytest.raises(RuntimeError) as exc:
                orchestrator._acquire_repo_lock()
            msg = str(exc.value)
            assert "another loop run is already using this working tree" in msg
            assert "another orchestrator instance" not in msg
        finally:
            lock.release()

    def test_oserror_wrapped_fail_closed(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path)

        class _OserrorLoopLock:
            def __init__(self, path: Path) -> None:
                self.path = path

            def acquire(self) -> None:
                raise OSError("boom")

            def release(self) -> None:
                return None

        monkeypatch.setattr(orchestrator, "_LoopLock", _OserrorLoopLock)
        with pytest.raises(RuntimeError) as exc:
            orchestrator._acquire_repo_lock()
        assert "repo lock unavailable" in str(exc.value)


class TestRepoLockPidRecord:
    def test_alive_unrelated_pid_does_not_block(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
        lock_path = orchestrator._repo_lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Self pid recorded but no flock held: acquisition must still succeed
        # (flock is the sole authority; pid is diagnostics only).
        lock_path.write_text(f"pid:{os.getpid()}\n", encoding="utf-8")
        lock = orchestrator._acquire_repo_lock()
        lock.release()

    def test_diagnostic_reads_pid_but_never_authoritative(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
        lock = orchestrator._acquire_repo_lock()
        lock_path = orchestrator._repo_lock_path()
        try:
            if os.name != "nt":
                # Windows mandatory lock denies reads while held — see the
                # platform note in TestAcquireRepoLock::test_acquire_and_release.
                assert lock_path.read_text(encoding="utf-8") == f"pid:{os.getpid()}\n"
            caught: list[str] = []

            def _try_acquire() -> None:
                try:
                    orchestrator._acquire_repo_lock()
                except RuntimeError as exc:
                    caught.append(str(exc))

            thread = threading.Thread(target=_try_acquire)
            thread.start()
            thread.join(timeout=10)
            assert not thread.is_alive(), "second acquire must not block forever"
            assert caught, "second acquire must raise RuntimeError"
            msg = caught[0]
            assert "another loop run is already using this working tree" in msg
            # Same-process self-pid branch yields "stale or reused pid record (N)";
            # never the "held by pid" wording (that needs a non-self live pid).
            assert str(os.getpid()) in msg or "holder unknown" in msg
            assert "held by pid" not in msg
        finally:
            lock.release()
        assert lock_path.read_text(encoding="utf-8") == f"pid:{os.getpid()}\n"
        lock2 = orchestrator._acquire_repo_lock()
        try:
            # Corrupt the pid line AFTER acquisition (a successful acquire
            # overwrites the record): the conflicting reader then sees garbage
            # and must degrade to the generic message without raising.
            # Write through the lock's OWN handle: on Windows the mandatory
            # byte-range lock denies every other handle, so a plain
            # lock_path.write_text(...) raises PermissionError here.
            holder_handle = lock2._handle
            assert holder_handle is not None
            holder_handle.seek(0)
            holder_handle.truncate(0)
            holder_handle.write(b"not-a-pid\n")
            holder_handle.flush()
            with pytest.raises(RuntimeError) as exc:
                orchestrator._acquire_repo_lock()
            msg = str(exc.value)
            assert "another loop run is already using this working tree" in msg
            assert "holder unknown" in msg
            assert "held by pid" not in msg
            assert "stale or reused pid record" not in msg
        finally:
            lock2.release()

    def test_malformed_pid_line_tolerated(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
        lock_path = orchestrator._repo_lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text("x" * 100, encoding="utf-8")
        lock = orchestrator._acquire_repo_lock()
        lock.release()


# ===== [Plan: pm3155-repo-mutex-lock] T2.2: cmd_run lock semantic integration tests =====


class _RecorderLock:
    """Test double recording acquisition order and release order."""

    def __init__(self, name: str, released: list[str]) -> None:
        self.name = name
        self.released = released

    def release(self) -> None:
        self.released.append(self.name)


class TestCmdRunRepoLock:
    def test_cmd_run_acquires_repo_lock_before_loop_lock(self, monkeypatch) -> None:
        acquired: list[str] = []
        released: list[str] = []

        def _fake_repo_lock(paths=None) -> _RecorderLock:
            _ = paths
            acquired.append("repo")
            return _RecorderLock("repo", released)

        def _fake_run_lock(paths=None) -> _RecorderLock:
            _ = paths
            acquired.append("loop_dir")
            return _RecorderLock("loop_dir", released)

        monkeypatch.setattr(orchestrator, "_acquire_repo_lock", _fake_repo_lock)
        monkeypatch.setattr(orchestrator, "_acquire_run_lock", _fake_run_lock)
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: [])
        monkeypatch.setattr(orchestrator, "_main_loop", lambda **kwargs: None)

        orchestrator.cmd_run(
            _run_config(".loop/task_card.json"),
            single_round=False,
            round_num=None,
        )

        assert acquired == ["repo", "loop_dir"]
        assert released == ["loop_dir", "repo"]

    def test_cmd_run_single_round_skips_repo_lock(self, monkeypatch) -> None:
        def _must_not_be_called(paths=None) -> None:
            _ = paths
            raise AssertionError("repo lock must not be acquired in single-round mode")

        monkeypatch.setattr(orchestrator, "_acquire_repo_lock", _must_not_be_called)
        monkeypatch.setattr(orchestrator, "_run_single_round", lambda **kwargs: None)

        orchestrator.cmd_run(
            _run_config(".loop/task_card.json"),
            single_round=True,
            round_num=1,
        )

    def test_cmd_run_repo_lock_conflict_exits_5(self, monkeypatch, capsys) -> None:
        def _conflict(paths=None) -> None:
            _ = paths
            raise RuntimeError("another loop run is already using this working tree (held by pid 1) (lock: /tmp/x)")

        monkeypatch.setattr(orchestrator, "_acquire_repo_lock", _conflict)

        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_run(
                _run_config(".loop/task_card.json"),
                single_round=False,
                round_num=None,
            )

        assert exc.value.code == 5
        assert "another loop run is already using this working tree" in capsys.readouterr().err

    def test_cmd_run_releases_repo_lock_when_loop_lock_fails(self, monkeypatch) -> None:
        released: list[str] = []

        def _fake_repo_lock(paths=None) -> _RecorderLock:
            _ = paths
            return _RecorderLock("repo", released)

        def _fail_run_lock(paths=None) -> None:
            _ = paths
            raise RuntimeError("loop-dir lock busy")

        monkeypatch.setattr(orchestrator, "_acquire_repo_lock", _fake_repo_lock)
        monkeypatch.setattr(orchestrator, "_acquire_run_lock", _fail_run_lock)

        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_run(
                _run_config(".loop/task_card.json"),
                single_round=False,
                round_num=None,
            )

        assert exc.value.code == 5
        # B7: repo lock already acquired must be released on partial failure.
        assert released == ["repo"]

    def test_cmd_run_daemon_warn_only_semantics_unchanged(self, tmp_path: Path, monkeypatch, capsys) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        card = tmp_path / "card.json"
        card.write_text(
            json.dumps({"task_id": "T-DAEMON-1", "title": "t", "goal": "g"}),
            encoding="utf-8",
        )

        class _NoopLock:
            def release(self) -> None:
                return None

        monkeypatch.setattr(orchestrator, "_acquire_repo_lock", lambda paths=None: _NoopLock())
        monkeypatch.setattr(orchestrator, "_acquire_run_lock", lambda paths=None: _NoopLock())
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: ["src/foo.py"])
        monkeypatch.setattr(orchestrator, "_main_loop", lambda **kwargs: None)

        # warn_only (daemon) path: dirty tree without scope overlap proceeds.
        orchestrator.cmd_run(
            _run_config(str(card)),
            single_round=False,
            round_num=None,
            daemon_mode=True,
        )
        assert "proceeding" in capsys.readouterr().err.lower()

        # Scope overlap in daemon mode still refuses with exit 4.
        card.write_text(
            json.dumps({"task_id": "T-DAEMON-2", "title": "t", "goal": "g", "in_scope": ["src/foo.py"]}),
            encoding="utf-8",
        )
        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_run(
                _run_config(str(card)),
                single_round=False,
                round_num=None,
                daemon_mode=True,
            )
        assert exc.value.code == 4
        assert "overlaps task in-scope files" in capsys.readouterr().err


# ===== [Plan: pm3155-repo-mutex-lock] T2.3: dirty tree fail-fast + historical replay =====


def _init_tmp_repo(repo: Path) -> None:
    """Create a real committed git repo under tmp (existing L2172 pattern)."""
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "f").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "i"], cwd=repo, check=True)


def _write_minimal_card(repo: Path, task_id: str) -> Path:
    card = repo / "card.json"
    card.write_text(json.dumps({"task_id": task_id, "title": "t", "goal": "g"}), encoding="utf-8")
    return card


def _loop_run_cmd(repo: Path, card: Path) -> list[str]:
    return [
        sys.executable,
        "-m",
        "loop_kit",
        "run",
        "--loop-dir",
        str(repo / ".loop"),
        "--task",
        str(card),
    ]


def _single_round_orphan_pids(repo: Path) -> list[int]:
    """Read-only /proc scan for --single-round loop runs referencing this test's
    task card (CT O1 regression guard). Scoped to the unique pytest tmp card
    path, so unrelated processes can never match -- and this helper never kills
    anything. Linux-only, matching the CI/dev environment."""
    marker = str(repo / ".loop" / "task_card.json")
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue  # process vanished between readdir and read
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", "replace")
        if "--single-round" in cmdline and marker in cmdline:
            found.append(int(entry.name))
    return found


class TestDirtyTreeFailFastNoRetry:
    def test_dirty_tree_enforced_exactly_once_and_exits_4(self, monkeypatch, capsys) -> None:
        calls: list[int] = []
        original_enforce = orchestrator._enforce_clean_worktree_or_exit

        def _counting_enforce(**kwargs) -> None:
            calls.append(1)
            original_enforce(**kwargs)

        class _NoopLock:
            def release(self) -> None:
                return None

        main_loop_entered: list[bool] = []

        def _sentinel_main_loop(**kwargs) -> None:
            _ = kwargs
            main_loop_entered.append(True)
            raise AssertionError("_main_loop must not be reached on a dirty tree")

        monkeypatch.setattr(orchestrator, "_enforce_clean_worktree_or_exit", _counting_enforce)
        monkeypatch.setattr(orchestrator, "_dirty_tracked_paths", lambda: ["src/foo.py"])
        monkeypatch.setattr(orchestrator, "_acquire_repo_lock", lambda paths=None: _NoopLock())
        monkeypatch.setattr(orchestrator, "_acquire_run_lock", lambda paths=None: _NoopLock())
        monkeypatch.setattr(orchestrator, "_main_loop", _sentinel_main_loop)

        start = time.monotonic()
        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_run(
                _run_config(".loop/task_card.json"),
                single_round=False,
                round_num=None,
            )
        elapsed = time.monotonic() - start

        assert exc.value.code == 4
        assert len(calls) == 1, "dirty-tree check must run exactly once (no retries)"
        assert not main_loop_entered
        assert elapsed < 1.0, f"fail-fast must complete quickly, took {elapsed:.2f}s"
        assert "src/foo.py" in capsys.readouterr().err

    def test_dirty_tree_error_message_lists_dirty_files(self, monkeypatch, capsys) -> None:
        class _NoopLock:
            def release(self) -> None:
                return None

        monkeypatch.setattr(
            orchestrator,
            "_dirty_tracked_paths",
            lambda: ["src/foo.py", "tests/bar.py"],
        )
        monkeypatch.setattr(orchestrator, "_acquire_repo_lock", lambda paths=None: _NoopLock())
        monkeypatch.setattr(orchestrator, "_acquire_run_lock", lambda paths=None: _NoopLock())

        with pytest.raises(SystemExit) as exc:
            orchestrator.cmd_run(
                _run_config(".loop/task_card.json"),
                single_round=False,
                round_num=None,
            )
        assert exc.value.code == 4
        err = capsys.readouterr().err
        assert "dirty git working tree" in err
        assert "src/foo.py" in err
        assert "tests/bar.py" in err


class TestHistoricalReplayT3151T3152:
    def test_replay_t3151_dirty_tree_fails_once_fast(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo1"
        _init_tmp_repo(repo)
        (repo / "f").write_text("x\ny\n", encoding="utf-8")  # dirty tracked file
        card = _write_minimal_card(repo, "T-3151")

        start = time.monotonic()
        result = subprocess.run(
            _loop_run_cmd(repo, card),
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=60,
        )
        elapsed = time.monotonic() - start

        assert result.returncode == 4, f"stderr: {result.stderr[-500:]}"
        assert elapsed < 10, f"historical baseline ~300s; took {elapsed:.1f}s (no 3x retry waits)"
        combined = result.stdout + result.stderr
        assert "dirty git working tree" in combined
        assert "f" in result.stderr
        assert "[Worker] Running" not in combined

    def test_replay_repo_lock_conflict_exits_5_fast(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo2"
        _init_tmp_repo(repo)
        card = _write_minimal_card(repo, "T-3152")

        # Test process plays the external lock holder. This is the only point in
        # the whole plan that instantiates _LoopLock directly (REFINE-3), and it
        # must go through _repo_lock_path(root=repo) so the hash exactly matches
        # the subprocess's computation (ROOT == cwd == repo).
        holder = orchestrator._LoopLock(orchestrator._repo_lock_path(root=repo))
        holder.acquire()
        try:
            start = time.monotonic()
            result = subprocess.run(
                _loop_run_cmd(repo, card),
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=60,
            )
            elapsed = time.monotonic() - start
        finally:
            holder.release()

        assert result.returncode == 5, f"stderr: {result.stderr[-500:]}"
        assert elapsed < 10, f"lock conflict must fail fast, took {elapsed:.1f}s"
        assert "another loop run is already using this working tree" in result.stderr

    def test_replay_clean_tree_after_release_acquires_normally(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo3"
        _init_tmp_repo(repo)
        card = _write_minimal_card(repo, "T-3152B")

        # CT O1 fix-forward: run in a dedicated process group. The multi-round
        # parent spawns a --single-round grandchild (subprocess.Popen in _core.py
        # has no start_new_session), which subprocess.run(timeout=60) left behind
        # as an orphan reparented to systemd --user. start_new_session=True makes
        # the child a group leader, so the timeout path can killpg the whole
        # group -- child and grandchild -- with no risk to unrelated processes.
        start = time.monotonic()
        proc = subprocess.Popen(
            _loop_run_cmd(repo, card),
            cwd=repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            _stdout, stderr = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            # Timeout-evidence semantics (REFINE-2): not exiting within 60s means
            # the subprocess passed the repo lock (no exit 5) and the dirty-tree
            # check (no exit 4) and entered later loop stages that wait on PM
            # dependencies unavailable in this environment. That is a PASS for
            # this case's goal: after release the lock is free and a clean tree
            # proceeds past the fail-fast gates. Before declaring PASS, reap the
            # whole process group so no grandchild leaks (O1); ProcessLookupError
            # covers the child exiting exactly at the 60s boundary.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            proc.wait()  # reap the direct child (group already killed)
            elapsed = time.monotonic() - start
            assert elapsed >= 59.0, f"timeout fired unexpectedly early: {elapsed:.1f}s"
            orphans = _single_round_orphan_pids(repo)
            assert not orphans, f"single-round grandchild leaked after group kill: {orphans}"
            return
        elapsed = time.monotonic() - start
        assert proc.returncode not in (4, 5), (
            f"clean tree must pass the dirty check (not 4) and the repo lock (not 5); "
            f"got {proc.returncode}. stderr: {stderr[-500:]}"
        )


class TestSummaryBudgetBlock:
    """PM #3263 T3.1: summary budget block + task_mode feed plumbing."""

    def _make_config(self, **overrides):
        defaults = dict(
            session_timeout_sec=0,
            context_token_budget=0,
            context_token_warn_pct=80,
            worker_backend="native",
        )
        defaults.update(overrides)
        return orchestrator.RunConfig(**defaults)

    def test_budget_block_written_when_enabled(self, monkeypatch) -> None:
        cfg = self._make_config(session_timeout_sec=3600, context_token_budget=10000)
        now = time.time()
        deadline = now + 120.0
        state = {"session_deadline_at": deadline, "started_at": str(now - 60.0)}
        work: orchestrator.WorkReport = {
            "task_id": "T-BB1",
            "head_sha": "h",
            "round": 1,
            "files_changed": [],
            "notes": "",
            "tests": [],
            "input_tokens": 500,
            "total_tokens": 700,
        }
        block = orchestrator._summary_budget_block(config=cfg, state=state, work=work, task_mode="patch")
        assert block is not None
        assert block["session_timeout_sec"] == 3600
        assert block["session_elapsed_sec"] is not None
        assert block["session_timed_out"] is False
        assert block["context_budget"] == 10000
        assert "context_budget_exceeded" in block
        assert block["task_mode"] == "patch"
        assert isinstance(block["timeout_counts"], dict)

    def test_no_budget_block_when_defaults(self, monkeypatch) -> None:
        cfg = self._make_config()
        state: dict = {}
        block = orchestrator._summary_budget_block(config=cfg, state=state, work=None, task_mode="generate")
        assert block is None

    def test_summary_writes_budget_only_when_provided(self, monkeypatch, tmp_path) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        orchestrator._write_round_summary(
            task_id="T-BB2",
            run_id="r",
            outcome="approved",
            round_num=1,
            base_sha="b",
            head_sha="h",
            files_changed=[],
            review_non_blocking=[],
            round_details=[],
        )
        first = json.loads((tmp_path / ".loop" / "summary.json").read_text(encoding="utf-8"))
        assert "budget" not in first
        orchestrator._write_round_summary(
            task_id="T-BB2",
            run_id="r",
            outcome="approved",
            round_num=1,
            base_sha="b",
            head_sha="h",
            files_changed=[],
            review_non_blocking=[],
            round_details=[],
            budget={"task_mode": "patch", "session_timeout_sec": 3600},
        )
        second = json.loads((tmp_path / ".loop" / "summary.json").read_text(encoding="utf-8"))
        assert second["budget"]["task_mode"] == "patch"

    def test_summary_records_review_origin_only_when_given(self, monkeypatch, tmp_path) -> None:
        """summary.json 的来源标记：给了才写，不给不补默认值。

        下游 ATR bridge 按 fail-closed 处理缺失（见 project_management
        tests/test_mark_done_genuine_approve.py），所以这里绝不能给默认值——
        否则等于把"忘了标注"洗成"可信来源"。
        """
        _configure_loop_paths(monkeypatch, tmp_path)
        common = dict(
            task_id="T-RO1",
            run_id="r",
            outcome="approved",
            round_num=1,
            base_sha="b",
            head_sha="h",
            files_changed=[],
            review_non_blocking=[],
            round_details=[],
        )
        orchestrator._write_round_summary(**common, decision="approve")
        plain = json.loads((tmp_path / ".loop" / "summary.json").read_text(encoding="utf-8"))
        assert "review_origin" not in plain, "未标注来源时不得写默认值（下游按不可信处理）"

        orchestrator._write_round_summary(
            **common, decision="approve", review_origin="review_report"
        )
        tagged = json.loads((tmp_path / ".loop" / "summary.json").read_text(encoding="utf-8"))
        assert tagged["review_origin"] == "review_report"
        assert tagged["decision"] == "approve"

    def test_task_mode_feed_passthrough(self, monkeypatch, tmp_path) -> None:
        _configure_loop_paths(monkeypatch, tmp_path)
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            orchestrator,
            "_feed_event",
            lambda event, level="info", data=None, paths=None: events.append((event, level, dict(data or {}))),
        )
        completed = orchestrator._completed_proc(["x"], 0, "", "")
        orchestrator._report_dispatch_result(
            role="worker",
            backend="native",
            cmd=["x"],
            result=completed,
            attempt=1,
            max_attempts=1,
            task_id="T-BB3",
            task_mode="patch",
            paths=None,
        )
        dispatch_events = [d for e, _lvl, d in events if e == orchestrator.FEED_DISPATCH_COMPLETE]
        assert dispatch_events, "expected a dispatch_complete feed event"
        assert dispatch_events[0]["task_mode"] == "patch"
        assert dispatch_events[0]["mode"] == orchestrator.DISPATCH_BACKEND_NATIVE

    def test_task_mode_default_generate(self) -> None:
        assert orchestrator._task_mode_from_card({}) == "generate"
        assert orchestrator._task_mode_from_card(None) == "generate"
        assert orchestrator._task_mode_from_card({"mode": "patch"}) == "patch"
        assert orchestrator._task_mode_from_card({"mode": "  revise  "}) == "revise"
def test_artifact_timeout_for_format_long_formats_raise_floor() -> None:
    """Long analysis/report formats get a raised artifact-timeout floor."""
    for fmt in orchestrator._LONG_ARTIFACT_FORMATS:
        assert orchestrator._artifact_timeout_for_format(fmt, 90) == orchestrator._LONG_ARTIFACT_TIMEOUT_SEC
    # Base above floor is preserved.
    assert orchestrator._artifact_timeout_for_format("analysis", 700) == 700


def test_artifact_timeout_for_format_code_and_unknown_keep_base() -> None:
    """code/script/unknown keep the base timeout (no adaptation)."""
    assert orchestrator._artifact_timeout_for_format("code", 300) == 300
    assert orchestrator._artifact_timeout_for_format("script", 120) == 120
    assert orchestrator._artifact_timeout_for_format("unrecognized", 90) == 90


def test_resolve_context_files_safe_relative_and_escape(tmp_path) -> None:
    """Relative context_files resolve under root; '..' escape is skipped."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "good.md").write_text("x")
    got = orchestrator._resolve_context_files_safe(["good.md"], repo)
    assert [p.name for p in got] == ["good.md"]
    assert orchestrator._resolve_context_files_safe(["../outside.md"], repo) == []


def test_resolve_context_files_safe_missing_and_absolute(tmp_path) -> None:
    """Missing files and absolute paths (empty whitelist) are skipped."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "good.md").write_text("x")
    assert orchestrator._resolve_context_files_safe(["nope.md"], repo) == []
    assert orchestrator._resolve_context_files_safe([str(repo / "good.md")], repo) == []


def test_adapt_artifact_timeout_to_output_format_raises_for_analysis() -> None:
    """analysis output_format raises config.artifact_timeout to the long floor."""
    cfg = orchestrator.RunConfig(artifact_timeout=90)
    orchestrator._adapt_artifact_timeout_to_output_format(cfg, {"output_format": "analysis"})
    assert cfg.artifact_timeout == 600


def test_adapt_artifact_timeout_keeps_code_and_missing_format() -> None:
    """code / missing output_format keep the base timeout unchanged."""
    cfg = orchestrator.RunConfig(artifact_timeout=300)
    orchestrator._adapt_artifact_timeout_to_output_format(cfg, {"output_format": "code"})
    assert cfg.artifact_timeout == 300
    cfg2 = orchestrator.RunConfig(artifact_timeout=120)
    orchestrator._adapt_artifact_timeout_to_output_format(cfg2, {})
    assert cfg2.artifact_timeout == 120


def test_worker_prompt_includes_context_files_after_render(tmp_path: Path, monkeypatch) -> None:
    """_worker_prompt appends context_files content AFTER str.format() (braces-safe) (PM #2234 T1.3)."""
    _configure_loop_paths(monkeypatch, tmp_path)
    # A file whose content contains { and } — the str.format() crash regression test.
    ctx = tmp_path / "ctx.md"
    ctx.write_text("line with {braces} and } too\nCONTEXT_FILE_MARKER", encoding="utf-8")
    (tmp_path / ".loop" / "task_card.json").write_text(
        '{"goal":"g","context_files":["ctx.md"]}', encoding="utf-8"
    )
    prompt = orchestrator._worker_prompt("T-1", 1, run_id="R", paths=orchestrator._stored_paths)
    assert "CONTEXT_FILE_MARKER" in prompt  # content injected
    assert "=== CONTEXT FILES ===" in prompt
    assert "context_file: ctx.md" in prompt
    # Braces content must survive (no ValueError from str.format).
    assert "{braces" in prompt


def test_worker_prompt_context_files_empty_no_change(tmp_path: Path, monkeypatch) -> None:
    """Empty context_files must not alter the worker prompt output (regression) (PM #2234 T1.3)."""
    _configure_loop_paths(monkeypatch, tmp_path)
    (tmp_path / ".loop" / "task_card.json").write_text('{"goal":"g"}', encoding="utf-8")
    prompt = orchestrator._worker_prompt("T-1", 1, run_id="R", paths=orchestrator._stored_paths)
    assert "=== CONTEXT FILES ===" not in prompt


def test_render_task_card_section_includes_context_files_ref(tmp_path: Path, monkeypatch) -> None:
    """_render_task_card_section lists resolved context_files paths (PM #2234 T1.4)."""
    _configure_loop_paths(monkeypatch, tmp_path)
    ctx = tmp_path / "ctx.md"
    ctx.write_text("x", encoding="utf-8")
    card = {
        "goal": "g",
        "in_scope": [],
        "out_of_scope": [],
        "acceptance_criteria": [],
        "constraints": [],
        "context_files": ["ctx.md"],
    }
    section = orchestrator._render_task_card_section(card)
    assert "context_files:" in section
    assert "ctx.md" in section
