"""Pins for the dsh headless command shape and session-id round-trip (PM #6355).

Why this file exists
--------------------
Before 2026-12-07 ``_build_dsh_command`` shipped the prompt as a positional
argument and dropped ``resume_session_id`` on the floor. Nothing noticed, because
every dispatch test monkeypatched ``_agent_command`` — so the real command builder
was never executed by any test. The two defects this file pins down are:

1. **Prompt on argv** — the kernel caps a *single* argument at
   ``MAX_ARG_STRLEN = 32 * PAGE_SIZE = 131072`` bytes. The real T-6349
   ``task_packet.json`` alone is 52154 bytes (39.8% of the cap); a richer card
   would die inside ``exec()`` with ``OSError errno=7 Argument list too long``,
   which reads like a broken environment rather than an oversized prompt.
2. **Resume dropped** — ``dsh --profile headless`` refuses a ``--session-id`` it
   has not persisted, so the id cannot be chosen up front (unlike claude's). It
   must be read back from the round's NDJSON and replayed. Without that, round 2
   of a multi-round worker starts a fresh session and silently loses what it did
   in round 1. opencode resumes in exactly that situation
   (``dispatch_resume status=resume_hit``, T-6349 rounds 1→2), so dropping it is
   a behaviour regression.

The assertions below are written so that reverting either fix turns them red.
"""

from __future__ import annotations

import json

import pytest

from loop_kit import orchestrator

# ── command shape ───────────────────────────────────────────────────────────


def test_dsh_prompt_travels_on_stdin_not_argv() -> None:
    """The prompt must never appear in the argv — that is the ARG_MAX fix.

    Reverting to ``cmd.append(prompt)`` makes this fail on the ``not in cmd``
    assertion *and* on the ``stdin_text`` assertion.
    """
    prompt = "X" * 200_000  # far past MAX_ARG_STRLEN (131072)

    cmd, sid, stdin_text = orchestrator._build_dsh_command("/usr/bin/dsh", prompt)

    assert prompt not in cmd, "the prompt leaked back onto argv — >131072 B would fail in exec()"
    assert "-" in cmd, "the stdin marker `-` is missing"
    assert stdin_text == prompt, "the prompt must be handed over as stdin_text"
    assert sid is None


def test_dsh_argv_keeps_prompt_length_independent() -> None:
    """argv size must not grow with the prompt — the whole point of the fix."""
    short, _, _ = orchestrator._build_dsh_command("/usr/bin/dsh", "hi")
    long, _, _ = orchestrator._build_dsh_command("/usr/bin/dsh", "Y" * 500_000)

    assert short == long, "argv differs by prompt length; the prompt is still on argv"
    assert max(len(a) for a in long) < 4096


def test_dsh_command_requests_json_output() -> None:
    """``--json`` is what makes the session id observable at all."""
    cmd, _, _ = orchestrator._build_dsh_command("/usr/bin/dsh", "task")

    assert "--json" in cmd
    assert cmd.count("--json") == 1


def test_dsh_without_resume_omits_session_flag() -> None:
    """A first round has no session yet, so no flag may be emitted."""
    cmd, sid, _ = orchestrator._build_dsh_command("/usr/bin/dsh", "task", None)

    assert "--session-id" not in cmd, "a fresh round must not pass --session-id"
    assert sid is None


def test_dsh_with_resume_passes_session_id() -> None:
    """Round 2+ must replay the id, otherwise the worker loses its context."""
    cmd, sid, _ = orchestrator._build_dsh_command(
        "/usr/bin/dsh", "task", "session-abc-123"
    )

    assert "--session-id" in cmd
    idx = cmd.index("--session-id")
    assert cmd[idx + 1] == "session-abc-123"
    assert sid == "session-abc-123"


def test_dsh_resume_flag_precedes_stdin_marker() -> None:
    """``-`` must stay last: it is consumed as the task positional argument."""
    cmd, _, _ = orchestrator._build_dsh_command("/usr/bin/dsh", "task", "session-abc")

    assert cmd[-1] == "-", f"stdin marker is not last: {cmd}"


def test_dsh_blank_resume_id_is_treated_as_absent() -> None:
    """Whitespace-only ids must not produce ``--session-id ''``."""
    for blank in ("", "   ", "\n"):
        cmd, sid, _ = orchestrator._build_dsh_command("/usr/bin/dsh", "task", blank)
        assert "--session-id" not in cmd, f"blank id {blank!r} produced a flag"
        assert sid is None


# ── session id extraction ───────────────────────────────────────────────────


def _ndjson(*objects: dict) -> str:
    return "\n".join(json.dumps(o) for o in objects)


def test_extracts_session_id_from_first_line() -> None:
    """dsh emits the id on the ``session`` line before any work happens."""
    start = json.dumps({"type": "session", "sessionId": "session-start", "cwd": "/tmp"})
    done = json.dumps({"type": "final", "sessionId": "session-final", "text": "OK"})

    assert orchestrator._extract_dsh_session_id(start + "\n" + done) == "session-start"


def test_extracts_session_id_when_only_final_line_has_it() -> None:
    """If the session line is lost (e.g. truncated tail), final still carries it."""
    body = _ndjson(
        {"type": "thinking", "text": ""},
        {"type": "final", "sessionId": "session-only-final", "text": "OK"},
    )

    assert orchestrator._extract_dsh_session_id(body) == "session-only-final"


def test_session_extraction_ignores_unrelated_events() -> None:
    """``status``/``text`` events carry no id and must not be mistaken for one."""
    body = _ndjson(
        {"type": "status", "phase": "turn_start", "turn": 1},
        {"type": "status", "sessionId": "wrong-type-shape"},
        {"type": "text", "text": "OK"},
    )

    assert orchestrator._extract_dsh_session_id(body) is None


def test_session_extraction_survives_non_json_noise() -> None:
    """dsh prints preset-pending lines on stderr AND interleaved non-JSON."""
    body = "\n".join(
        [
            "preset-vision (@deepseek-ai/dsh-agent-preset): pending",
            "",
            json.dumps({"type": "session", "sessionId": "session-after-noise"}),
            "plain trailing text",
        ]
    )

    assert orchestrator._extract_dsh_session_id(body) == "session-after-noise"


def test_session_extraction_rejects_blank_and_empty() -> None:
    """Empty/blank ids are not ids; returning them would poison state.json."""
    assert orchestrator._extract_dsh_session_id("") is None
    assert orchestrator._extract_dsh_session_id('{"type":"session","sessionId":"   "}') is None
    assert orchestrator._extract_dsh_session_id('{"type":"session"}') is None
    assert orchestrator._extract_dsh_session_id('{"type":"session","sessionId":42}') is None


def test_session_extraction_handles_empty_stdout() -> None:
    assert orchestrator._extract_dsh_session_id("") is None


# ── real call, not a mock ───────────────────────────────────────────────────


@pytest.mark.parametrize("resume", [None, "session-replayed-1"])
def test_built_command_is_executable_shape(resume: str | None) -> None:
    """Guards against assembling a flag soup dsh would reject.

    This asserts the *contract dsh documents* (``dsh --profile headless
    [--session-id ID] [--json] [task...]``): executable first, profile pair,
    the stdin marker last, and no stray empty tokens.
    """
    cmd, _, stdin_text = orchestrator._build_dsh_command("/usr/bin/dsh", "task", resume)

    assert cmd[0] == "/usr/bin/dsh"
    assert cmd[1:3] == ["--profile", "headless"]
    assert "" not in cmd, f"empty token in argv: {cmd}"
    assert all(isinstance(token, str) for token in cmd)
    assert stdin_text == "task"
    if resume:
        assert "--session-id" in cmd
    else:
        assert "--session-id" not in cmd


# ── the dispatch chain must actually hand the id over ───────────────────────


def test_agent_command_forwards_session_id_to_dsh(monkeypatch) -> None:
    """Regression: ``_agent_command`` used to drop the id before the builder ran.

    ``_build_dsh_command`` learned to emit ``--session-id`` while
    ``_agent_command`` still gated the third argument on a hard-coded backend
    set ``{codex, claude, opencode}``. dsh fell through to the two-argument call,
    so every round started a fresh session and the feed reported
    ``dispatch_resume status=resume_miss sid=None`` — while the direct
    ``_build_dsh_command`` tests stayed green because they bypassed this chain.

    This test goes through ``_agent_command``, which is the path dispatch
    actually uses.
    """
    monkeypatch.setattr(orchestrator, "_resolve_backend_exe", lambda backend: "/usr/bin/dsh")

    cmd, sid, stdin_text = orchestrator._agent_command("dsh", "task", "session-keep-me")

    assert sid == "session-keep-me", "_agent_command dropped the session id for dsh"
    assert "--session-id" in cmd, f"argv has no --session-id: {cmd}"
    assert cmd[cmd.index("--session-id") + 1] == "session-keep-me"
    assert stdin_text == "task"


def test_agent_command_without_session_still_builds_dsh(monkeypatch) -> None:
    """Round 1 has no id; the chain must still produce a valid first-round argv."""
    monkeypatch.setattr(orchestrator, "_resolve_backend_exe", lambda backend: "/usr/bin/dsh")

    cmd, sid, stdin_text = orchestrator._agent_command("dsh", "task", None)

    assert sid is None
    assert "--session-id" not in cmd
    assert cmd[-1] == "-"
    assert stdin_text == "task"
