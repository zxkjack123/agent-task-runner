"""Unit tests for the dsh SDK backend (PM #2665, T1.1).

The unit tests below inject a fake ``deepseek_harness`` module via sys.modules —
zero real SDK imports, zero API calls. Lazy-import semantics (D3) are asserted
by testing the ImportError path.

One case is different on purpose: ``test_dsh_real_runtime_smoke`` (PM #5502)
drives the real runtime — the real SDK when installed, otherwise the real
``dsh headless`` one-shot CLI — and skips with a ``DSH-RUNTIME-MISSING`` reason
when neither exists, so a dead channel can never look like a green pass.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from loop_kit import orchestrator
from test_orchestrator import _FakeProc


@dataclass
class FakeRunResult:
    session_id: str
    final_response: str
    finish_reason: str | None
    events: list[dict[str, Any]]
    notifications: list[Any]


class FakeHarness:
    instances: list[FakeHarness] = []  # noqa: RUF012 (test registry, reset per test)

    def __init__(self, result: FakeRunResult, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.result = result
        self.closed = False
        self.run_input: str | None = None
        self.run_session_id: str | None = None
        FakeHarness.instances.append(self)

    def run(self, input: str, *, session_id: str | None = None, on_notification: Any = None) -> FakeRunResult:
        self.run_input = input
        self.run_session_id = session_id
        return self.result

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> FakeHarness:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class FakeHarnessError(Exception):
    pass


class _ChannelAwareHarness(FakeHarness):
    """Fake harness whose run() raises FakeHarnessError when its base_url
    kwarg is in fault_urls (fault-driven fallback tests, PM #3379 T1.2)."""

    def __init__(self, fault_urls: set[str], results: dict[str, FakeRunResult], **kwargs: Any) -> None:
        default_result = next(iter(results.values())) if results else _ok_result()
        super().__init__(results.get(kwargs.get("base_url", ""), default_result), **kwargs)
        self._fault_urls = fault_urls

    def run(self, input: str, *, session_id: str | None = None, on_notification: Any = None) -> FakeRunResult:
        if self.kwargs.get("base_url") in self._fault_urls:
            raise FakeHarnessError("channel fault")
        return super().run(input, session_id=session_id, on_notification=on_notification)


class _CrashingHarness(FakeHarness):
    """Fake harness whose run() raises a non-HarnessError (unexpected bug)."""

    def run(self, input: str, *, session_id: str | None = None, on_notification: Any = None) -> FakeRunResult:
        raise RuntimeError("unexpected internal error")


def _install_channel_factory(
    monkeypatch: pytest.MonkeyPatch,
    fault_urls: set[str],
    results: dict[str, FakeRunResult] | None = None,
) -> None:
    """Install a fake deepseek_harness whose constructor routes by base_url:
    channels whose base_url is in fault_urls fault on run(); the rest return
    their mapped FakeRunResult (default _ok_result())."""
    module = types.ModuleType("deepseek_harness")
    errors_module = types.ModuleType("deepseek_harness.errors")
    errors_module.HarnessError = FakeHarnessError  # type: ignore[attr-defined]
    module.errors = errors_module  # type: ignore[attr-defined]
    results = results or {}

    def _factory(**kwargs: Any) -> FakeHarness:
        return _ChannelAwareHarness(fault_urls, results, **kwargs)

    module.DeepSeekHarness = _factory  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "deepseek_harness", module)
    monkeypatch.setitem(sys.modules, "deepseek_harness.errors", errors_module)


@pytest.fixture(autouse=True)
def _reset_fake_harness_instances() -> None:
    FakeHarness.instances = []


@pytest.fixture(autouse=True)
def _isolate_dispatch_routing_context() -> None:
    """Keep the out-of-band routing ContextVars from leaking between modules.

    ``_run_auto_dispatch`` publishes role/attempt/loop-dir on ContextVars, and
    ContextVars are not reset by pytest teardown. Other modules call it before
    this one, so a stale ``_DISPATCH_LOOP_DIR`` would add a stray ``--add-dir``
    to command-shape tests here and in later modules (observed as
    order-dependent failures in test_dsh_backend_fallback.py and
    test_dsh_command_shape.py). Clear the slots per test and leave them clean
    afterwards; no test in this module relies on an inherited context.
    """
    names = ("_DISPATCH_ROLE", "_DISPATCH_ATTEMPT", "_DISPATCH_LOOP_DIR")
    for name in names:
        getattr(orchestrator, name).set(None)
    yield
    for name in names:
        getattr(orchestrator, name).set(None)


def _install_fake_module(monkeypatch: pytest.MonkeyPatch, result: FakeRunResult) -> None:
    module = types.ModuleType("deepseek_harness")
    module.DeepSeekHarness = lambda **kwargs: FakeHarness(result, **kwargs)  # type: ignore[attr-defined]
    errors_module = types.ModuleType("deepseek_harness.errors")
    errors_module.HarnessError = FakeHarnessError  # type: ignore[attr-defined]
    module.errors = errors_module  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "deepseek_harness", module)
    monkeypatch.setitem(sys.modules, "deepseek_harness.errors", errors_module)


def _ok_result() -> FakeRunResult:
    return FakeRunResult(
        session_id="sess-1",
        final_response="OK",
        finish_reason="completed",
        events=[
            {"type": "assistant/message", "data": {"message": {"content": [{"text": "hello world"}]}}},
            {"type": "turn/end", "data": {"reason": {"kind": "completed"}}},
        ],
        notifications=[],
    )


def test_dsh_registered_after_register_backend() -> None:
    assert "dsh" in orchestrator._available_backends()
    assert "codex" in orchestrator._available_backends()
    assert "claude" in orchestrator._available_backends()
    assert "opencode" in orchestrator._available_backends()


def test_dsh_run_fn_returns_stdout_and_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_module(monkeypatch, _ok_result())
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    summaries: list[str] = []

    _stdout, _stderr, returncode, timed_out, session_id = orchestrator._run_dsh_sdk_dispatch(
        "build fib",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=summaries.append,
        actual_cwd=Path("/tmp"),
    )

    assert _stdout == "OK"
    assert _stderr == ""
    assert returncode == 0
    assert timed_out is False
    assert session_id == "sess-1"
    # Event summaries flowed through the callback.
    assert any("Message: hello" in s for s in summaries)
    assert any("Turn ended: completed" in s for s in summaries)
    # Harness closed after use.
    assert FakeHarness.instances[0].closed is True


def test_dsh_run_fn_error_finish_reason_returns_rc1(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_module(
        monkeypatch,
        FakeRunResult("sess-2", "", "error", [], []),
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)

    _stdout, _stderr, returncode, timed_out, session_id = orchestrator._run_dsh_sdk_dispatch(
        "build fib",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )

    assert returncode == 1
    assert timed_out is False
    assert session_id == "sess-2"


def test_dsh_run_fn_passes_resume_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_module(monkeypatch, _ok_result())
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)

    orchestrator._run_dsh_sdk_dispatch(
        "continue",
        role="worker",
        timeout_sec=30,
        resume_session_id="resume-42",
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )

    assert FakeHarness.instances[0].run_session_id == "resume-42"


def test_dsh_run_fn_env_patches_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    # PM #3364: LOOP_DSH_PATCHES (colon-separated) -> patches kwarg; absent -> empty tuple.
    _install_fake_module(monkeypatch, _ok_result())
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setenv(
        "LOOP_DSH_PATCHES",
        os.pathsep.join(["/tmp/a.patch.yml", "/tmp/b.patch.yml"]),
    )

    orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )
    assert FakeHarness.instances[0].kwargs.get("patches") == ("/tmp/a.patch.yml", "/tmp/b.patch.yml")

    monkeypatch.delenv("LOOP_DSH_PATCHES")
    orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )
    assert FakeHarness.instances[1].kwargs.get("patches") == ()


def test_dsh_run_fn_import_error_fails_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulate SDK not installed even though it IS in this venv: a None entry
    # in sys.modules makes import raise ImportError (Python semantics).
    monkeypatch.setitem(sys.modules, "deepseek_harness", None)
    monkeypatch.setitem(sys.modules, "deepseek_harness.errors", None)
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)

    _stdout, _stderr, returncode, timed_out, session_id = orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )

    assert returncode == 1
    assert timed_out is False
    assert session_id is None
    assert "not installed" in _stderr


def test_dsh_run_fn_harness_error_returns_rc1(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("deepseek_harness")
    errors_module = types.ModuleType("deepseek_harness.errors")
    errors_module.HarnessError = FakeHarnessError  # type: ignore[attr-defined]
    module.errors = errors_module  # type: ignore[attr-defined]

    def _raising_harness(**kwargs: Any) -> FakeHarness:
        raise FakeHarnessError("boom")

    module.DeepSeekHarness = _raising_harness  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "deepseek_harness", module)
    monkeypatch.setitem(sys.modules, "deepseek_harness.errors", errors_module)
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)

    _stdout, _stderr, returncode, timed_out, _session_id = orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )

    assert returncode == 1
    # PM #3379 T1.2: single-channel HarnessError now exhausts the fallback
    # loop → "all channels failed" (fault-driven loop, not the legacy branch).
    assert "dsh all channels failed (last: FakeHarnessError: boom)" in _stderr
    assert timed_out is False


def test_dsh_parse_event_cli_shape() -> None:
    summary = orchestrator._dsh_parse_event("worker", "dsh", "final answer text\n")
    assert summary is not None and "final answer text" in summary
    assert orchestrator._dsh_parse_event("worker", "dsh", "   \n") is None


# ── real 0.2.x NDJSON event parsing (T-5483) ──────────────────────────────
# `dsh --profile headless --json` writes one JSON object per line. These pin the
# parser against the documented shapes so the raw envelope never leaks into the
# feed again (the pre-0.2.x behaviour was `Message: {"type": ...}` per line).


def test_dsh_parse_event_ndjson_session_reports_id() -> None:
    line = json.dumps({"type": "session", "sessionId": "session-abc", "cwd": "/tmp"})
    assert orchestrator._dsh_parse_event("worker", "dsh", line) == "[worker] Session: session-abc"


def test_dsh_parse_event_ndjson_text_is_the_message_body() -> None:
    line = json.dumps({"type": "text", "text": "hello from dsh"})
    summary = orchestrator._dsh_parse_event("worker", "dsh", line)
    assert summary == "[worker] Message: hello from dsh"
    assert '"type"' not in (summary or "")


def test_dsh_parse_event_ndjson_final_carries_text() -> None:
    line = json.dumps({"type": "final", "sessionId": "s", "text": "all done"})
    assert orchestrator._dsh_parse_event("worker", "dsh", line) == "[worker] Message: all done"


def test_dsh_parse_event_ndjson_final_without_text_reports_completion() -> None:
    line = json.dumps({"type": "final", "sessionId": "s"})
    assert orchestrator._dsh_parse_event("worker", "dsh", line) == "[worker] Session completed"


def test_dsh_parse_event_ndjson_thinking_is_skipped() -> None:
    line = json.dumps({"type": "thinking", "text": "internal reasoning"})
    assert orchestrator._dsh_parse_event("worker", "dsh", line) is None


def test_dsh_parse_event_ndjson_status_maps_turn_start() -> None:
    line = json.dumps({"type": "status", "phase": "turn_start", "turn": 1})
    assert orchestrator._dsh_parse_event("worker", "dsh", line) == "[worker] Turn started"


def test_dsh_parse_event_ndjson_error_is_named() -> None:
    line = json.dumps({"type": "error", "message": "provider rejected the request"})
    assert orchestrator._dsh_parse_event("worker", "dsh", line) == (
        "[worker] Error: provider rejected the request"
    )


def test_dsh_parse_event_unknown_type_names_the_event_not_the_raw_json() -> None:
    line = json.dumps({"type": "tool_use", "name": "bash"})
    summary = orchestrator._dsh_parse_event("worker", "dsh", line)
    assert summary == "[worker] Event: tool_use"
    assert "{" not in (summary or "")


def test_dsh_parse_event_malformed_json_falls_back_to_plain_text() -> None:
    line = 'not json {"type": "text"}'
    assert orchestrator._dsh_parse_event("worker", "dsh", line) == (
        "[worker] Message: not json {\"type\": \"text\"}"
    )


# ── usage payload extraction (PM #3371 T1.1) ─────────────────────────────


def test_extract_dsh_usage_payload_real_shape() -> None:
    events = [
        {
            "type": "assistant/chunk",
            "data": {
                "chunk": {
                    "type": "usage",
                    "usage": {
                        "inputTokens": 189,
                        "outputTokens": 149,
                        "totalTokens": 8146,
                        "cacheReadTokens": 7808,
                        "reasoningTokens": 67,
                    },
                }
            },
        }
    ]
    payload = orchestrator._extract_dsh_usage_payload(events)
    assert payload == {"input_tokens": 189, "output_tokens": 149, "total_tokens": 8146}


def test_extract_dsh_usage_payload_empty() -> None:
    assert orchestrator._extract_dsh_usage_payload([]) == {}
    assert orchestrator._extract_dsh_usage_payload(None) == {}
    assert orchestrator._extract_dsh_usage_payload([{"type": "assistant/message"}]) == {}
    assert (
        orchestrator._extract_dsh_usage_payload([{"type": "assistant/chunk", "data": {"chunk": {"type": "text"}}}])
        == {}
    )


def test_extract_dsh_usage_payload_multi_chunk_max_total() -> None:
    def chunk(total: int | None, i: int, o: int) -> dict:
        usage: dict[str, object] = {"inputTokens": i, "outputTokens": o}
        if total is not None:
            usage["totalTokens"] = total
        return {"type": "assistant/chunk", "data": {"chunk": {"type": "usage", "usage": usage}}}

    events = [chunk(100, 1, 2), chunk(500, 50, 60), chunk(None, 7, 8)]
    payload = orchestrator._extract_dsh_usage_payload(events)
    assert payload == {"input_tokens": 50, "output_tokens": 60, "total_tokens": 500}


# ── CLI NDJSON usage parsing + --json fallback (RES-1 / RES-2) ────────────


def test_dsh_usage_ndjson_parse(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """CLI ``--json`` NDJSON usage must land in dispatch runtime fields."""
    ndjson_lines = [
        json.dumps({"type": "session", "sessionId": "usage-session", "cwd": "/tmp"}),
        json.dumps(
            {
                "type": "status",
                "phase": "step_end",
                "turn": 1,
                "step": 1,
                "usage": {
                    "inputTokens": 223,
                    "outputTokens": 3,
                    "cacheReadTokens": 9344,
                    "cacheWriteTokens": 0,
                    "totalTokens": 9570,
                },
            }
        ),
        json.dumps({"type": "final", "sessionId": "usage-session", "text": "OK"}),
    ]
    stdout = "\n".join(ndjson_lines)
    assert orchestrator._extract_dsh_cli_usage_payload(stdout) == {
        "input_tokens": 223,
        "output_tokens": 3,
        "total_tokens": 9570,
        "cache_read_tokens": 9344,
    }
    assert orchestrator._extract_dsh_cli_usage_payload("plain legacy output\n") == {}

    monkeypatch.delenv("LOOP_DSH_EXTRA_ADD_DIRS", raising=False)
    monkeypatch.setattr(orchestrator, "_dsh_sdk_available", lambda: False)
    monkeypatch.setattr(orchestrator, "_log", lambda msg, paths=None: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        orchestrator,
        "_feed_event",
        lambda event, *, level="info", data=None, paths=None: events.append((event, dict(data or {}))),
    )
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt, resume_session_id=None: (
            ["dsh", "--profile", "headless", "--json", "-"],
            None,
            prompt,
        ),
    )
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakeProc(
            stdout_lines=[line + "\n" for line in ndjson_lines],
            returncode=0,
        ),
    )

    orchestrator._run_auto_dispatch(
        "worker",
        "dsh",
        "hi",
        timeout_sec=30,
        cwd=tmp_path,
        dispatch_retries=0,
    )

    complete = [d for e, d in events if e == orchestrator.FEED_DISPATCH_COMPLETE]
    assert complete, "no dispatch_complete event"
    data = complete[0]
    assert data["input_tokens"] == 223
    assert data["output_tokens"] == 3
    assert data["total_tokens"] == 9570
    assert data["cache_read_tokens"] == 9344
    # ceil((223*43 + 3*129) / 1e6) = ceil(9976 / 1e6) = 1
    assert data["cost_cents"] == 1


def test_dsh_json_flag_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Legacy dsh rejecting ``--json`` retries the same round without it."""
    monkeypatch.delenv("LOOP_DSH_EXTRA_ADD_DIRS", raising=False)
    monkeypatch.setattr(orchestrator, "_dsh_sdk_available", lambda: False)
    monkeypatch.setattr(orchestrator, "_log", lambda msg, paths=None: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *args, **kwargs: None)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        orchestrator,
        "_feed_event",
        lambda event, *, level="info", data=None, paths=None: events.append((event, dict(data or {}))),
    )
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt, resume_session_id=None: (
            ["dsh", "--profile", "headless", "--json", "-"],
            None,
            prompt,
        ),
    )
    seen_cmds: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        seen_cmds.append(list(cmd))
        if len(seen_cmds) == 1:
            return _FakeProc(
                stdout_lines=[],
                stderr_lines=["error: unknown option '--json'\n"],
                returncode=1,
            )
        return _FakeProc(
            stdout_lines=[
                json.dumps({"type": "session", "sessionId": "legacy-session"}) + "\n",
                json.dumps({"type": "text", "text": "OK"}) + "\n",
                json.dumps({"type": "final", "sessionId": "legacy-session", "text": "OK"}) + "\n",
            ],
            returncode=0,
        )

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)

    session_id = orchestrator._run_auto_dispatch(
        "worker",
        "dsh",
        "hi",
        timeout_sec=30,
        cwd=tmp_path,
        dispatch_retries=0,
    )

    assert len(seen_cmds) == 2, f"expected --json attempt + legacy retry, got {seen_cmds}"
    assert "--json" in seen_cmds[0], "default invocation must keep requesting --json"
    assert "--json" not in seen_cmds[1], "legacy retry must drop --json"
    assert seen_cmds[0][:3] == seen_cmds[1][:3] == ["dsh", "--profile", "headless"]
    assert seen_cmds[0][-1] == seen_cmds[1][-1] == "-"
    assert session_id == "legacy-session"
    complete = [d for e, d in events if e == orchestrator.FEED_DISPATCH_COMPLETE]
    assert complete, "legacy retry must complete instead of failing the round"


# ── usage callback (PM #3371 T1.2) ────────────────────────────────────────


def test_dsh_run_fn_usage_callback_receives_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = _ok_result()
    ok.events.append(
        {
            "type": "assistant/chunk",
            "data": {
                "chunk": {
                    "type": "usage",
                    "usage": {
                        "inputTokens": 189,
                        "outputTokens": 149,
                        "totalTokens": 8146,
                        "cacheReadTokens": 7808,
                        "reasoningTokens": 67,
                    },
                }
            },
        }
    )
    _install_fake_module(monkeypatch, ok)
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    received: list[dict] = []

    stdout, _stderr, returncode, _timed_out, session_id = orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
        usage_callback=received.append,
    )
    # 5-tuple contract unchanged
    assert stdout == "OK"
    assert returncode == 0
    assert session_id == "sess-1"
    assert received == [{"input_tokens": 189, "output_tokens": 149, "total_tokens": 8146}]


def test_dsh_run_fn_usage_callback_not_called_without_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_module(monkeypatch, _ok_result())
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    called: list[dict] = []

    orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
        usage_callback=called.append,
    )
    assert called == []


# ── loop-level cost event wiring (PM #3371 T1.3) ─────────────────────────


def _fake_inprocess_run_fn(
    stdout: str = "OK",
    returncode: int = 0,
    timed_out: bool = False,
    usage: dict[str, int] | None = None,
    session_id: str | None = "sess-cost",
) -> Any:
    def run_fn(
        prompt: str,
        *,
        role: str,
        timeout_sec: int,
        resume_session_id: str | None,
        summary_callback: Any,
        actual_cwd: Path,
        usage_callback: Any = None,
    ) -> tuple[str, str, int, bool, str | None]:
        if usage_callback is not None and usage:
            usage_callback(usage)
        return (stdout, "", returncode, timed_out, session_id)

    return run_fn


def test_run_auto_dispatch_dsh_complete_carries_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        orchestrator,
        "_require_registered_backend",
        lambda backend: (
            None,
            None,
            None,
            _fake_inprocess_run_fn(usage={"input_tokens": 189, "output_tokens": 149, "total_tokens": 8146}),
        ),
    )
    # L0: the SDK path is gated on the SDK actually being importable.
    monkeypatch.setattr(orchestrator, "_dsh_sdk_available", lambda: True)
    monkeypatch.setattr(
        orchestrator,
        "_require_registered_parse_event",
        lambda backend: orchestrator._dsh_parse_event,
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(
        orchestrator,
        "_write_dispatch_log",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        orchestrator,
        "_feed_event",
        lambda event, *, level="info", data=None, paths=None: events.append((event, dict(data or {}))),
    )

    orchestrator._run_auto_dispatch(
        "worker",
        "dsh",
        "hi",
        30,
        dispatch_retries=0,
    )

    complete = [d for e, d in events if e == orchestrator.FEED_DISPATCH_COMPLETE]
    assert complete, "no dispatch_complete event"
    data = complete[0]
    assert data["backend"] == "dsh"
    assert data["input_tokens"] == 189
    assert data["total_tokens"] == 8146
    # ceil((189*43 + 149*129)/1e6) = ceil((8127 + 19221)/1e6) = ceil(0.027348) = 1
    assert data["cost_cents"] == 1


def test_run_auto_dispatch_dsh_fail_cost_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        orchestrator,
        "_require_registered_backend",
        lambda backend: (
            None,
            None,
            None,
            _fake_inprocess_run_fn(stdout="", returncode=1, timed_out=True, session_id=None),
        ),
    )
    # L0: the SDK path is gated on the SDK actually being importable.
    monkeypatch.setattr(orchestrator, "_dsh_sdk_available", lambda: True)
    monkeypatch.setattr(
        orchestrator,
        "_require_registered_parse_event",
        lambda backend: orchestrator._dsh_parse_event,
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setattr(
        orchestrator,
        "_write_dispatch_log",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        orchestrator,
        "_feed_event",
        lambda event, *, level="info", data=None, paths=None: events.append((event, dict(data or {}))),
    )

    with pytest.raises(RuntimeError):
        orchestrator._run_auto_dispatch(
            "worker",
            "dsh",
            "hi",
            30,
            dispatch_retries=0,
        )

    fail = [d for e, d in events if e == orchestrator.FEED_DISPATCH_FAIL]
    assert fail, "no dispatch_fail event"
    assert fail[0].get("cost_cents") == 0


# ── provider fallback chain: resolver (PM #3379 T1.1) ────────────────────


def test_resolve_dsh_channels_default_single_deepseek(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOP_DSH_PROVIDER_CHAIN", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dk-123")
    channels = orchestrator._resolve_dsh_channels()
    assert channels == [("deepseek", "https://api.deepseek.com/v1", "dk-123")]


def test_resolve_dsh_channels_comma_separated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "deepseek,360ai")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dk-1")
    monkeypatch.setenv("AI360_API_KEY", "ai360-1")
    channels = orchestrator._resolve_dsh_channels()
    assert channels == [
        ("deepseek", "https://api.deepseek.com/v1", "dk-1"),
        ("360ai", "https://api.360.cn/v1", "ai360-1"),
    ]


def test_resolve_dsh_channels_base_url_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "deepseek")
    monkeypatch.setenv("LOOP_DSH_BASE_URL_DEEPSEEK", "https://custom.deepseek/v1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dk-2")
    channels = orchestrator._resolve_dsh_channels()
    assert channels[0][1] == "https://custom.deepseek/v1"


def test_resolve_dsh_channels_unknown_id_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "mystery")
    with pytest.raises(ValueError, match="unknown dsh channel"):
        orchestrator._resolve_dsh_channels()


def test_resolve_dsh_channels_empty_string_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "  ")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dk-3")
    channels = orchestrator._resolve_dsh_channels()
    assert len(channels) == 1
    assert channels[0][0] == "deepseek"


def test_dsh_run_fn_passes_base_url_and_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_module(monkeypatch, _ok_result())
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dk-wired")
    monkeypatch.delenv("LOOP_DSH_PROVIDER_CHAIN", raising=False)

    orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )
    kw = FakeHarness.instances[0].kwargs
    assert kw.get("base_url") == "https://api.deepseek.com/v1"
    assert kw.get("api_key") == "dk-wired"


# ── provider fallback chain: fault-driven loop (PM #3379 T1.2) ────────────


def test_dsh_fallback_fault_then_success(monkeypatch: pytest.MonkeyPatch) -> None:
    second = FakeRunResult("sess-360", "OK360", "completed", [], [])
    _install_channel_factory(
        monkeypatch,
        fault_urls={"https://api.deepseek.com/v1"},
        results={"https://api.360.cn/v1": second},
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "deepseek,360ai")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dk-1")
    monkeypatch.setenv("AI360_API_KEY", "ai360-1")

    stdout, _stderr, returncode, timed_out, session_id = orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )

    assert stdout == "OK360"
    assert returncode == 0
    assert timed_out is False
    assert session_id == "sess-360"
    assert len(FakeHarness.instances) == 2
    assert FakeHarness.instances[0].kwargs["base_url"] == "https://api.deepseek.com/v1"
    assert FakeHarness.instances[1].kwargs["base_url"] == "https://api.360.cn/v1"
    # Faulted channel closed on fallback; winner closed on the success path.
    assert FakeHarness.instances[0].closed is True
    assert FakeHarness.instances[1].closed is True


def test_dsh_fallback_all_channels_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_channel_factory(
        monkeypatch,
        fault_urls={"https://api.deepseek.com/v1", "https://api.360.cn/v1"},
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "deepseek,360ai")

    stdout, stderr, returncode, timed_out, _session_id = orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )

    assert stdout == ""
    assert returncode == 1
    assert timed_out is False
    assert "dsh all channels failed" in stderr
    assert "FakeHarnessError" in stderr
    assert len(FakeHarness.instances) == 2
    # Both faulted harnesses were closed during the loop.
    assert all(h.closed for h in FakeHarness.instances)


def test_dsh_fallback_non_harness_error_no_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # RuntimeError is an unexpected internal bug, not a fault-class error →
    # fail loud immediately, no fallback to the second channel.
    module = types.ModuleType("deepseek_harness")
    errors_module = types.ModuleType("deepseek_harness.errors")
    errors_module.HarnessError = FakeHarnessError  # type: ignore[attr-defined]
    module.errors = errors_module  # type: ignore[attr-defined]
    module.DeepSeekHarness = lambda **kwargs: _CrashingHarness(_ok_result(), **kwargs)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "deepseek_harness", module)
    monkeypatch.setitem(sys.modules, "deepseek_harness.errors", errors_module)
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "deepseek,360ai")

    stdout, stderr, returncode, timed_out, _session_id = orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )

    assert stdout == ""
    assert returncode == 1
    assert timed_out is False
    assert "dsh-sdk error: RuntimeError" in stderr
    assert "all channels failed" not in stderr
    assert len(FakeHarness.instances) == 1  # no fallback attempted


# ── provider fallback chain: business-failure semantics (PM #3379 T2.1) ───


def test_dsh_fallback_business_failure_no_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # Business failure (finish_reason="error") is a normal return, not a
    # fault-class error → no fallback even with a multi-channel chain.
    biz_fail = FakeRunResult("sess-biz", "", "error", [], [])
    _install_channel_factory(
        monkeypatch,
        fault_urls=set(),
        results={"https://api.deepseek.com/v1": biz_fail},
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "deepseek,360ai")

    _stdout, _stderr, returncode, timed_out, session_id = orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )

    assert returncode == 1
    assert timed_out is False
    assert session_id == "sess-biz"
    assert len(FakeHarness.instances) == 1  # no fallback attempted


def test_dsh_fallback_usage_callback_once_for_winner(monkeypatch: pytest.MonkeyPatch) -> None:
    second = FakeRunResult(
        "sess-360",
        "OK360",
        "completed",
        [
            {
                "type": "assistant/chunk",
                "data": {
                    "chunk": {
                        "type": "usage",
                        "usage": {"inputTokens": 100, "outputTokens": 50, "totalTokens": 150},
                    }
                },
            }
        ],
        [],
    )
    _install_channel_factory(
        monkeypatch,
        fault_urls={"https://api.deepseek.com/v1"},
        results={"https://api.360.cn/v1": second},
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "deepseek,360ai")
    received: list[dict] = []

    stdout, _stderr, returncode, _timed_out, session_id = orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
        usage_callback=received.append,
    )

    assert stdout == "OK360"
    assert returncode == 0
    assert session_id == "sess-360"
    # usage callback fired exactly once, from the winning (2nd) channel.
    assert received == [{"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}]


# ── provider fallback chain: config parsing matrix (PM #3379 T2.2) ─────────


def test_resolve_dsh_channels_whitespace_tolerant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "deepseek, 360ai")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dk-1")
    monkeypatch.setenv("AI360_API_KEY", "ai360-1")
    channels = orchestrator._resolve_dsh_channels()
    assert channels == [
        ("deepseek", "https://api.deepseek.com/v1", "dk-1"),
        ("360ai", "https://api.360.cn/v1", "ai360-1"),
    ]


def test_resolve_dsh_channels_trailing_comma_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "deepseek,")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dk-1")
    channels = orchestrator._resolve_dsh_channels()
    assert channels == [("deepseek", "https://api.deepseek.com/v1", "dk-1")]


def test_dsh_fallback_chain_order_reversal(monkeypatch: pytest.MonkeyPatch) -> None:
    # "360ai,deepseek" reverses priority: the first harness must use the 360
    # base_url; config change only, no code change (D2).
    second = FakeRunResult("sess-ds", "OKDS", "completed", [], [])
    _install_channel_factory(
        monkeypatch,
        fault_urls={"https://api.360.cn/v1"},
        results={"https://api.deepseek.com/v1": second},
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "360ai,deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dk-1")
    monkeypatch.setenv("AI360_API_KEY", "ai360-1")

    stdout, _stderr, returncode, _timed_out, session_id = orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )

    assert stdout == "OKDS"
    assert returncode == 0
    assert session_id == "sess-ds"
    assert len(FakeHarness.instances) == 2
    assert FakeHarness.instances[0].kwargs["base_url"] == "https://api.360.cn/v1"
    assert FakeHarness.instances[1].kwargs["base_url"] == "https://api.deepseek.com/v1"
    # D5: provider kwarg carries the channel id (identity marker).
    assert FakeHarness.instances[0].kwargs["provider"] == "360ai"
    assert FakeHarness.instances[1].kwargs["provider"] == "deepseek"


def test_dsh_fallback_model_global_transparent(monkeypatch: pytest.MonkeyPatch) -> None:
    # LOOP_DSH_MODEL is channel-agnostic: every harness in the chain gets the
    # same model kwarg.
    second = FakeRunResult("sess-360", "OK360", "completed", [], [])
    _install_channel_factory(
        monkeypatch,
        fault_urls={"https://api.deepseek.com/v1"},
        results={"https://api.360.cn/v1": second},
    )
    monkeypatch.setattr(orchestrator, "_log", lambda msg: None)
    monkeypatch.setenv("LOOP_DSH_PROVIDER_CHAIN", "deepseek,360ai")
    monkeypatch.setenv("LOOP_DSH_MODEL", "deepseek-v4-custom")

    orchestrator._run_dsh_sdk_dispatch(
        "hi",
        role="worker",
        timeout_sec=30,
        resume_session_id=None,
        summary_callback=None,
        actual_cwd=Path("/tmp"),
    )

    assert len(FakeHarness.instances) == 2
    assert FakeHarness.instances[0].kwargs["model"] == "deepseek-v4-custom"
    assert FakeHarness.instances[1].kwargs["model"] == "deepseek-v4-custom"


# ── real runtime smoke (PM #5502) ─────────────────────────────────────────
# Everything above fakes the SDK on purpose (fast, hermetic). This case is the
# counterweight: it must reach a *real* runtime — the real SDK when installed,
# otherwise the real ``dsh headless`` one-shot CLI — so that "the channel is
# dead" can never again hide behind an all-green suite. When neither runtime
# exists it skips with a ``DSH-RUNTIME-MISSING`` reason instead of passing.

_DSH_SMOKE_PROMPT = "Reply with the single word: pong"
_DSH_SMOKE_TIMEOUT_SEC = 40
_DSH_RUNTIME_MISSING_TOKEN = "DSH-RUNTIME-MISSING"


def _dsh_assistant_text(stdout: str) -> str:
    """Collect assistant text from real ``dsh --json`` NDJSON output.

    A zero exit code alone does not prove a turn produced an answer: a launcher
    that boots and exits cleanly without a ``text``/``final`` body would pass a
    return-code-only assertion. Callers assert this is non-empty.
    """
    bodies: list[str] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") not in {"text", "final"}:
            continue
        body = event.get("text")
        if isinstance(body, str) and body.strip():
            bodies.append(body.strip())
    return "\n".join(bodies)


def _run_dsh_cli(cmd: list[str], stdin_text: str, actual_cwd: Path) -> str:
    """Run one dsh CLI command over a real subprocess; return its stdout."""
    assert cmd[-1] == "-", f"prompt must travel over stdin, got {cmd!r}"
    assert "--profile" in cmd and "headless" in cmd, f"wrong profile route: {cmd!r}"
    assert "--json" in cmd, f"NDJSON/resume route requires --json: {cmd!r}"
    try:
        completed = subprocess.run(
            cmd,
            input=stdin_text,
            cwd=str(actual_cwd),
            capture_output=True,
            text=True,
            timeout=_DSH_SMOKE_TIMEOUT_SEC,
            check=False,
        )
    except FileNotFoundError as exc:  # DSH_BACKEND_CMD pointing nowhere
        pytest.fail(f"dsh real smoke could not start {cmd!r}: {exc}")
    assert completed.returncode == 0, (
        f"dsh real smoke failed: cmd={cmd!r} rc={completed.returncode} "
        f"stdout={completed.stdout[-400:]!r} stderr={completed.stderr[-400:]!r}"
    )
    return completed.stdout


def _run_dsh_cli_smoke(exe: str, prompt: str, actual_cwd: Path) -> str:
    """Build the production CLI argv and run it against the real executable."""
    cmd, _sid, stdin_text = orchestrator._build_dsh_command(exe, prompt)
    assert stdin_text == prompt
    return _run_dsh_cli(cmd, stdin_text, actual_cwd)


def _assert_dsh_smoke_response(stdout: str) -> None:
    assistant = _dsh_assistant_text(stdout)
    assert "pong" in assistant.lower(), (
        f"dsh exited 0 but produced no assistant response (stdout={stdout[-600:]!r})"
    )
    assert orchestrator._extract_dsh_session_id(stdout), (
        f"dsh produced no resumable session id (stdout={stdout[-600:]!r})"
    )


def test_dsh_real_runtime_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """REAL dsh run: real SDK first, real ``dsh headless`` subprocess second.

    No fake harness and no monkeypatched success value is involved — the pass
    condition is what the real runtime returned. ``DSH_BACKEND_CMD`` overrides
    the CLI command and forces the subprocess path, which is the discriminative
    switch: ``DSH_BACKEND_CMD=false python3 -m pytest tests/test_dsh_backend.py``
    must turn this case red.
    """
    override = os.environ.get("DSH_BACKEND_CMD", "").strip()
    reasons: list[str] = []

    if not override:
        sdk_installed = orchestrator._dsh_sdk_available()
        if sdk_installed and not os.environ.get("DEEPSEEK_API_KEY"):
            reasons.append("deepseek_harness is installed but DEEPSEEK_API_KEY is unset; an SDK turn cannot complete")
        elif sdk_installed:
            # Real in-process dispatch through the production run_fn: the real
            # SDK, the real channel resolver, the real harness lifecycle. ROOT
            # is redirected so the run's session/home dirs land in tmp_path.
            monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
            monkeypatch.setattr(orchestrator, "_log", lambda _msg: None)
            stdout, stderr, returncode, timed_out, _session_id = orchestrator._run_dsh_sdk_dispatch(
                _DSH_SMOKE_PROMPT,
                role="worker",
                timeout_sec=_DSH_SMOKE_TIMEOUT_SEC,
                resume_session_id=None,
                summary_callback=None,
                actual_cwd=tmp_path,
            )
            assert timed_out is False, f"dsh SDK smoke timed out after {_DSH_SMOKE_TIMEOUT_SEC}s"
            assert returncode == 0, (
                f"dsh SDK smoke failed: rc={returncode} "
                f"stdout={stdout[-400:]!r} stderr={stderr[-400:]!r}"
            )
            assert stdout.strip(), "dsh SDK exited 0 without a final response"
            return
        else:
            reasons.append('deepseek_harness not installed (install with: uv pip install -e ".[dsh]")')

    if override:
        # `DSH_BACKEND_CMD` names the executable (e.g. `false` to force a red
        # run); the argv itself still comes from the production builder.
        exe = shlex.split(override)[0]
    else:
        dsh_exe = shutil.which("dsh")
        if dsh_exe is None:
            reasons.append("dsh executable not on PATH (run `dsh --version` to confirm)")
            pytest.skip(f"{_DSH_RUNTIME_MISSING_TOKEN}: " + "; ".join(reasons))
        exe = dsh_exe

    stdout = _run_dsh_cli_smoke(exe, _DSH_SMOKE_PROMPT, tmp_path)
    _assert_dsh_smoke_response(stdout)


def test_dsh_cli_route_end_to_end_with_stub_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Production CLI route over a real subprocess, deterministic and offline.

    The real-runtime smoke below skips when no dsh is reachable. This case keeps
    the *selected route* covered in every environment: through the real
    ``_agent_command`` (registry → ``LOOP_DSH_EXE`` resolution → production
    builder) and a real subprocess it exercises argv shape, stdin transport,
    NDJSON parsing, noise filtering and session read-back. Only the binary is a
    stub; no production function or ``subprocess.run`` is mocked.
    """
    stub = tmp_path / "dsh"
    stub.write_text(
        f"#!{sys.executable}\n"
        + r'''import json
import sys

argv = sys.argv[1:]
if argv[:2] != ["--profile", "headless"] or argv[-1] != "-" or "--json" not in argv:
    sys.stderr.write("unexpected argv: %r\n" % (argv,))
    raise SystemExit(7)

prompt = sys.stdin.read()
if "pong" not in prompt:
    raise SystemExit(8)

print("launcher: composing headless profile", file=sys.stderr)
print(json.dumps({"type": "session", "sessionId": "session-stub-1", "cwd": "/tmp"}))
print(json.dumps({"type": "status", "phase": "turn_start", "turn": 1}))
print(json.dumps({"type": "thinking", "text": "internal reasoning must stay out of the feed"}))
print(json.dumps({"type": "text", "text": "pong"}))
print(json.dumps({"type": "final", "sessionId": "session-stub-1", "reason": {"kind": "completed"}, "text": "pong"}))
''',
        encoding="utf-8",
    )
    stub.chmod(0o755)

    monkeypatch.delenv("LOOP_DSH_EXTRA_ADD_DIRS", raising=False)
    monkeypatch.setenv("LOOP_DSH_EXE", str(stub))
    cmd, sid, stdin_text = orchestrator._agent_command("dsh", "Reply with the single word: pong")
    assert sid is None
    assert cmd == [str(stub), "--profile", "headless", "--json", "-"]
    assert stdin_text == "Reply with the single word: pong"
    stdout = _run_dsh_cli(cmd, stdin_text, tmp_path)

    summaries = [
        summary
        for raw in stdout.splitlines()
        if (summary := orchestrator._dsh_parse_event("worker", "dsh", raw)) is not None
    ]
    assert "[worker] Session: session-stub-1" in summaries
    assert "[worker] Turn started" in summaries
    assert "[worker] Message: pong" in summaries
    assert not any('"type"' in summary for summary in summaries), "raw JSON envelope leaked into the feed"
    assert not any("internal reasoning" in summary for summary in summaries), "thinking leaked into the feed"
    assert orchestrator._extract_dsh_session_id(stdout) == "session-stub-1"
    _assert_dsh_smoke_response(stdout)
