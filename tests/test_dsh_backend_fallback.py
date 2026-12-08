"""dsh backend SDK→CLI fallback (L0 blocker B3).

The ``dsh`` backend registers ``_run_dsh_sdk_dispatch`` as its ``run_fn``, which
makes the CLI branch unreachable. On this machine the ``dsh`` CLI is installed
(``0.2.2-rc.1``) while ``deepseek-harness-sdk`` is not, so before the fallback
every dsh round died with "deepseek-harness-sdk not installed" and never touched
the profile the user actually maintains.

These tests pin the two halves of the fix:
* the CLI command shape the fallback depends on, and
* the availability probe that decides which branch runs.
"""

from __future__ import annotations

import pytest

import importlib.util

from loop_kit import orchestrator


def test_cli_command_shape_is_profile_headless_with_prompt_on_stdin():
    """The CLI branch must keep working, but the prompt no longer rides on argv.

    This originally asserted ``["dsh", "--profile", "headless", "do the thing"]``
    — a positional prompt. That shape is exactly the defect fixed on 2026-12-07
    (PM #6355): a single argv entry is capped by the kernel at
    ``MAX_ARG_STRLEN = 32 * PAGE_SIZE = 131072`` bytes, and the real T-6349
    ``task_packet.json`` alone is 52154 bytes (39.8% of the cap). A richer card
    would have died inside ``exec()`` with ``OSError errno=7 Argument list too
    long`` — an error that reads like a broken environment, not an oversized
    prompt. Measured on this host: 131KB passes, 140KB fails, 420047 bytes via
    stdin succeeds.

    The fallback still lands on the same executable, profile and headless app;
    only the prompt transport changed, so the reason this test exists (the CLI
    branch is reachable and correctly shaped) is preserved rather than dropped.
    """
    cmd, sid, stdin_text = orchestrator._build_dsh_command("dsh", "do the thing")

    assert cmd == ["dsh", "--profile", "headless", "--json", "-"]
    assert "do the thing" not in cmd, "prompt is back on argv — ARG_MAX defect returned"
    assert sid is None
    assert stdin_text == "do the thing"


def test_sdk_available_false_when_module_missing(monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: None)
    assert orchestrator._dsh_sdk_available() is False


def test_sdk_available_true_when_module_resolves(monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: object())
    assert orchestrator._dsh_sdk_available() is True


def test_probe_targets_the_sdk_module_name(monkeypatch):
    seen: list[str] = []

    def fake_find_spec(name, *a, **k):
        seen.append(name)
        return None

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    orchestrator._dsh_sdk_available()
    assert seen == ["deepseek_harness"]

@pytest.fixture(autouse=True)
def _reset_dispatch_context():
    """Isolate the dispatch ContextVars between tests.

    `_DISPATCH_ROLE` / `_DISPATCH_ATTEMPT` / `_DISPATCH_LOOP_DIR` are published by
    the real dispatch loop and read by `_build_dsh_command`. A test that sets them
    without restoring them leaks into the next test — which is exactly how the
    `--add-dir` flag ended up in an assertion that predates it.
    """
    saved = (
        orchestrator._DISPATCH_ROLE.get(),
        orchestrator._DISPATCH_ATTEMPT.get(),
        orchestrator._DISPATCH_LOOP_DIR.get(),
    )
    try:
        yield
    finally:
        orchestrator._DISPATCH_ROLE.set(saved[0])
        orchestrator._DISPATCH_ATTEMPT.set(saved[1])
        orchestrator._DISPATCH_LOOP_DIR.set(saved[2])
