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

import importlib.util

from loop_kit import orchestrator


def test_cli_command_shape_is_profile_headless_with_positional_prompt():
    cmd, sid, stdin_text = orchestrator._build_dsh_command("dsh", "do the thing")
    assert cmd == ["dsh", "--profile", "headless", "do the thing"]
    assert sid is None
    assert stdin_text is None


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
