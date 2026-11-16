"""Wiring-level pins for the dsh backend (T-5621).

Why this file exists
--------------------
Independent review of T-5616 (session ``l0-verifier``) killed two mutants and
found two survivors:

* M1 remove ``DEEPSEEK_BASE_URL`` from ``_DSH_BOOTSTRAP_ONLY_NAMES`` → red
* M2 make ``_dsh_sdk_available()`` always true → red
* **M3 remove the ``sdk_path_active`` gate → 843 passed, nothing red**
* **M4 remove the ``_assert_dsh_env_layer`` call at the dispatch site → same**

Both helpers were unit-tested; their *call sites* were not. A future edit could
delete either line and the suite would stay green while the channel the T-5616
work opened silently closed again.

These tests drive ``_run_auto_dispatch`` (the real dispatch entry point) with the
subprocess layer faked, and assert on what the dispatcher does — not on what the
helpers compute.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from test_orchestrator import _FakeProc

from loop_kit import orchestrator


def _quiet(monkeypatch: pytest.MonkeyPatch, logs: list[str] | None = None) -> None:
    """Silence the noisy side channels, optionally capturing ``_log`` lines."""
    if logs is None:
        monkeypatch.setattr(orchestrator, "_log", lambda msg, paths=None: None)
    else:
        monkeypatch.setattr(orchestrator, "_log", lambda msg, paths=None: logs.append(msg))
    monkeypatch.setattr(orchestrator, "_feed_event", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_write_dispatch_log", lambda *a, **k: None)


def test_dsh_without_sdk_dispatches_via_cli_and_logs_fallback(monkeypatch) -> None:
    """M3 pin: the SDK gate must route the round onto the CLI path."""
    logs: list[str] = []
    _quiet(monkeypatch, logs)

    agent_command_calls: list[str] = []

    def fake_agent_command(backend, prompt, resume_session_id=None):
        agent_command_calls.append(backend)
        return (["dsh", "--profile", "headless", "prompt"], None, None)

    monkeypatch.setattr(orchestrator, "_agent_command", fake_agent_command)
    # The SDK binary is absent on this machine; pin the probe rather than the host.
    monkeypatch.setattr(orchestrator, "_dsh_sdk_available", lambda: False)

    captured: dict[str, object] = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["cwd"] = kwargs.get("cwd")
        return _FakeProc(stdout_lines=[])

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)

    orchestrator._run_auto_dispatch("worker", "dsh", "ignored", 30, dispatch_retries=0)

    assert agent_command_calls == ["dsh"], "CLI branch was not taken"
    assert captured["cmd"][0] == "dsh"
    assert captured["cmd"][1:3] == ["--profile", "headless"]
    assert any("falling back to the dsh CLI" in line for line in logs), logs


def test_dsh_with_sdk_keeps_in_process_path(monkeypatch) -> None:
    """The gate must not hijack the SDK path where the SDK is installed."""
    _quiet(monkeypatch)

    def exploding_agent_command(*a, **k):
        raise AssertionError("CLI branch taken although the SDK is available")

    monkeypatch.setattr(orchestrator, "_agent_command", exploding_agent_command)
    monkeypatch.setattr(orchestrator, "_dsh_sdk_available", lambda: True)

    calls: list[str] = []

    def fake_run_fn(prompt, **kwargs):
        calls.append(prompt)
        return ("", "", 0, False, None)

    monkeypatch.setattr(
        orchestrator,
        "_require_registered_backend",
        lambda backend: (None, None, orchestrator._dsh_parse_event, fake_run_fn),
    )

    orchestrator._run_auto_dispatch("worker", "dsh", "ignored", 30, dispatch_retries=0)

    assert calls == ["ignored"]


def test_dsh_workspace_env_conflict_raises_before_spawn(monkeypatch, tmp_path: Path) -> None:
    """M4 pin: a bootstrap-only workspace `.env` must stop the dispatch pre-spawn."""
    _quiet(monkeypatch)
    (tmp_path / ".env").write_text(
        "DEEPSEEK_API_KEY=sk-not-a-real-key\nDEEPSEEK_BASE_URL=https://api.deepseek.com/v1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "_dsh_sdk_available", lambda: False)
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt, resume_session_id=None: (
            ["dsh", "--profile", "headless", prompt],
            None,
            None,
        ),
    )

    spawned: list[object] = []

    def fake_popen(cmd, **kwargs):
        spawned.append(cmd)
        return _FakeProc(stdout_lines=[])

    monkeypatch.setattr(orchestrator.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(orchestrator.subprocess, "PIPE", subprocess.PIPE)

    with pytest.raises(orchestrator.PermanentDispatchError) as excinfo:
        orchestrator._run_auto_dispatch(
            "worker",
            "dsh",
            "ignored",
            30,
            cwd=tmp_path,
            dispatch_retries=0,
        )

    assert spawned == [], "the guard must fire before the child process starts"
    assert "DEEPSEEK_BASE_URL" in str(excinfo.value)


def test_dsh_clean_workspace_still_spawns(monkeypatch, tmp_path: Path) -> None:
    """Control for the M4 pin: a clean workspace must not be blocked."""
    _quiet(monkeypatch)
    (tmp_path / ".env").write_text("FEISHU_APP_ID=cli_x\n", encoding="utf-8")
    monkeypatch.setattr(orchestrator, "_dsh_sdk_available", lambda: False)
    monkeypatch.setattr(
        orchestrator,
        "_agent_command",
        lambda backend, prompt, resume_session_id=None: (
            ["dsh", "--profile", "headless", prompt],
            None,
            None,
        ),
    )

    spawned: list[object] = []
    monkeypatch.setattr(
        orchestrator.subprocess,
        "Popen",
        lambda cmd, **kwargs: (spawned.append(cmd) or _FakeProc(stdout_lines=[])),
    )

    orchestrator._run_auto_dispatch(
        "worker",
        "dsh",
        "ignored",
        30,
        cwd=tmp_path,
        dispatch_retries=0,
    )

    assert len(spawned) == 1
