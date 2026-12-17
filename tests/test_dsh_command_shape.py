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


# ── per-role model routing (2026-12-07) ─────────────────────────────────────
#
# The dsh backend has no `--model` flag and the `headless` profile ships no
# provider table, so the only lever on which model a dispatch lands is a
# `--patch` overlay. Worker and reviewer must sit on DIFFERENT families, or the
# review is the author grading itself (AGENTS.md rule 14). These tests pin the
# wiring: role -> env var -> `--patch` position, plus the degrade path.


def _publish_route(role, attempt=None):
    """Publish the routing context the dispatch loop sets before building a command.

    The role travels in a ContextVar rather than as a builder argument: the
    existing suite replaces `_agent_command` with two-arg doubles in 27 places
    (24 in test_orchestrator, 3 in test_dsh_dispatch_wiring), so widening that
    signature breaks tests that have nothing to do with model routing.
    """
    orchestrator._DISPATCH_ROLE.set(role)
    orchestrator._DISPATCH_ATTEMPT.set(attempt)


def test_worker_patch_is_emitted_and_sits_between_profile_and_json(monkeypatch) -> None:
    """`--patch` is a launcher flag, so it must precede the app args.

    `--json` and `-` belong to the headless app. If `--patch` slid after
    `--json`, the app would parse it and abort with `error: unknown option`,
    which is exactly how `--json` fails on a non-headless profile.
    """
    monkeypatch.setenv("LOOP_DSH_WORKER_PATCH", "/x/worker.patch.yml")
    monkeypatch.delenv("LOOP_DSH_REVIEWER_PATCH", raising=False)
    _publish_route("worker")
    cmd, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")

    assert "--patch" in cmd
    assert cmd[cmd.index("--patch") + 1] == "/x/worker.patch.yml"
    assert cmd.index("--patch") < cmd.index("--json"), "patch must precede the app args"
    assert cmd.index("--profile") < cmd.index("--patch")


def test_reviewer_gets_its_own_patch_not_the_worker_one(monkeypatch) -> None:
    """Cross-family review depends on the two roles resolving to different files."""
    monkeypatch.setenv("LOOP_DSH_WORKER_PATCH", "/x/worker.patch.yml")
    monkeypatch.setenv("LOOP_DSH_REVIEWER_PATCH", "/x/reviewer.patch.yml")

    _publish_route("worker")
    worker_cmd, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")
    _publish_route("reviewer")
    reviewer_cmd, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")

    assert worker_cmd[worker_cmd.index("--patch") + 1] == "/x/worker.patch.yml"
    assert reviewer_cmd[reviewer_cmd.index("--patch") + 1] == "/x/reviewer.patch.yml"


def test_no_patch_env_keeps_the_plain_profile_command(monkeypatch) -> None:
    """Unset env must degrade to the pre-patch command, not to a broken one."""
    for name in ("LOOP_DSH_WORKER_PATCH", "LOOP_DSH_REVIEWER_PATCH", "LOOP_DSH_FALLBACK_PATCH"):
        monkeypatch.delenv(name, raising=False)
    _publish_route("worker")
    cmd, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")
    assert "--patch" not in cmd
    assert cmd == ["/bin/dsh", "--profile", "headless", "--json", "-"]


def test_fallback_patch_takes_over_on_the_last_retry_attempt(monkeypatch) -> None:
    """The CLI path has no provider chain, so the official floor is an attempt swap."""
    monkeypatch.setenv("LOOP_DSH_REVIEWER_PATCH", "/x/reviewer.patch.yml")
    monkeypatch.setenv("LOOP_DSH_FALLBACK_PATCH", "/x/fallback.patch.yml")

    _publish_route("reviewer", attempt=1)
    first, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")
    _publish_route("reviewer", attempt=2)
    last, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")

    assert first[first.index("--patch") + 1] == "/x/reviewer.patch.yml"
    assert last[last.index("--patch") + 1] == "/x/fallback.patch.yml"


def test_agent_command_forwards_role_to_the_dsh_builder(monkeypatch) -> None:
    """Guards the same silent-drop class of bug as the session-id gate.

    Calling `_build_dsh_command` directly would bypass `_agent_command`; that is
    how the resume defect stayed invisible. So this goes through the real
    entry point.
    """
    monkeypatch.setattr(orchestrator, "_resolve_backend_exe", lambda _b: "/bin/dsh")
    monkeypatch.setenv("LOOP_DSH_WORKER_PATCH", "/x/worker.patch.yml")
    monkeypatch.setenv("LOOP_DSH_REVIEWER_PATCH", "/x/reviewer.patch.yml")

    _publish_route("reviewer")
    cmd, _, stdin_text = orchestrator._agent_command("dsh", "task")

    assert cmd[cmd.index("--patch") + 1] == "/x/reviewer.patch.yml"
    assert stdin_text == "task"


def test_unknown_role_gets_no_overlay(monkeypatch) -> None:
    """An absent/unknown role must not inherit a channel.

    Both env vars are set here: if the resolver fell through to "reviewer"
    (mutation M5), a dispatch with no role at all would land on the GPT family
    while claiming to be unknown. Absence means "no overlay".
    """
    monkeypatch.setenv("LOOP_DSH_WORKER_PATCH", "/x/worker.patch.yml")
    monkeypatch.setenv("LOOP_DSH_REVIEWER_PATCH", "/x/reviewer.patch.yml")

    for role in (None, "", "supervisor"):
        _publish_route(role)
        cmd, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")
        assert "--patch" not in cmd, f"role={role!r} must not select a channel"


def test_dsh_exe_found_via_local_bin_when_path_is_narrow(monkeypatch, tmp_path) -> None:
    """A systemd unit's PATH often omits the per-user bin dirs.

    ``auto-dispatcher.service`` sets
    ``PATH=~/.nvm/.../bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin``
    while ``dsh`` is installed at ``~/.local/bin/dsh``. ``shutil.which`` therefore
    misses it and the dispatch dies with ``Cannot find executable for backend=dsh``
    — which reads like a broken install rather than an environment gap.
    """
    fake = tmp_path / "dsh"
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o755)

    monkeypatch.delenv("LOOP_DSH_EXE", raising=False)
    monkeypatch.setattr(orchestrator.shutil, "which", lambda _name: None)
    monkeypatch.setattr(orchestrator, "_DSH_EXE_FALLBACK_DIRS", (str(tmp_path),))

    assert orchestrator._resolve_dsh_exe("dsh") == str(fake)


def test_dsh_exe_env_override_wins(monkeypatch, tmp_path) -> None:
    """An explicit ``LOOP_DSH_EXE`` must beat both PATH and the fallback dirs."""
    explicit = tmp_path / "custom-dsh"
    explicit.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    explicit.chmod(0o755)
    decoy = tmp_path / "bin" / "dsh"
    decoy.parent.mkdir()
    decoy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    decoy.chmod(0o755)

    monkeypatch.setenv("LOOP_DSH_EXE", str(explicit))
    monkeypatch.setattr(orchestrator.shutil, "which", lambda _name: None)
    monkeypatch.setattr(orchestrator, "_DSH_EXE_FALLBACK_DIRS", (str(decoy.parent),))

    assert orchestrator._resolve_dsh_exe("dsh") == str(explicit)


def test_dsh_exe_still_raises_when_nothing_exists(monkeypatch, tmp_path) -> None:
    """The fallback must not turn "not installed" into a silent success."""
    monkeypatch.delenv("LOOP_DSH_EXE", raising=False)
    monkeypatch.setattr(orchestrator.shutil, "which", lambda _name: None)
    monkeypatch.setattr(orchestrator, "_DSH_EXE_FALLBACK_DIRS", (str(tmp_path / "nothing"),))

    try:
        orchestrator._resolve_dsh_exe("dsh")
    except RuntimeError as exc:
        assert "backend=dsh" in str(exc)
    else:
        raise AssertionError("expected RuntimeError when no candidate exists")


def test_loop_dir_is_added_as_writable_dir(monkeypatch) -> None:
    """The bus directory lives outside the workspace under the PM bridge.

    ATR dispatches with ``cwd=<task workspace>`` (~/work/...) but keeps the bus
    in ``~/opt/project_management/data/loop_runs/<id>/``. The sandbox grants only
    the workspace, so both the worker's ``work_report.json`` and the reviewer's
    ``review_report.json`` writes were denied; the artifact check then timed out
    at 300s and ATR synthesized an empty ``files_changed: []`` report, discarding
    the real one (T-6365, 2026-12-08).
    """
    _publish_route("worker")
    orchestrator._DISPATCH_LOOP_DIR.set("/bus/T-1")

    cmd, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")

    assert cmd[cmd.index("--add-dir") + 1] == "/bus/T-1"


def test_extra_add_dirs_grant_worktree_git_metadata(monkeypatch) -> None:
    """A linked worktree's Git dir is outside the workspace; the caller grants it.

    PM runs each auto-run card in its own worktree and passes the common Git dir
    + per-worktree admin dir through LOOP_DSH_EXTRA_ADD_DIRS so the sandboxed
    worker can commit (T-6634).
    """
    _publish_route("worker")
    orchestrator._DISPATCH_LOOP_DIR.set("/bus/T-3")
    monkeypatch.setenv("LOOP_DSH_EXTRA_ADD_DIRS", "/repo/.git:/repo/.git/worktrees/t1")

    cmd, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")

    add_dirs = [cmd[i + 1] for i, token in enumerate(cmd) if token == "--add-dir"]
    assert add_dirs == ["/bus/T-3", "/repo/.git", "/repo/.git/worktrees/t1"]


def test_extra_add_dirs_deduplicate_loop_dir(monkeypatch) -> None:
    _publish_route("worker")
    orchestrator._DISPATCH_LOOP_DIR.set("/bus/T-4")
    monkeypatch.setenv("LOOP_DSH_EXTRA_ADD_DIRS", "/bus/T-4:/repo/.git")

    cmd, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")

    add_dirs = [cmd[i + 1] for i, token in enumerate(cmd) if token == "--add-dir"]
    assert add_dirs == ["/bus/T-4", "/repo/.git"]


def test_extra_add_dirs_reject_relative_path(monkeypatch) -> None:
    _publish_route("worker")
    orchestrator._DISPATCH_LOOP_DIR.set(None)
    monkeypatch.setenv("LOOP_DSH_EXTRA_ADD_DIRS", "relative/.git")

    with pytest.raises(RuntimeError, match="absolute path"):
        orchestrator._build_dsh_command("/bin/dsh", "task")


def test_no_extra_add_dir_when_unset(monkeypatch) -> None:
    _publish_route("worker")
    orchestrator._DISPATCH_LOOP_DIR.set(None)
    monkeypatch.delenv("LOOP_DSH_EXTRA_ADD_DIRS", raising=False)

    cmd, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")

    assert "--add-dir" not in cmd


def test_add_dir_follows_json_and_precedes_stdin() -> None:
    """`--add-dir` is an app flag, so it must sit after `--json`.

    Putting it after the trailing ``-`` would hand it to stdin, and putting it
    before ``--json`` would not match the headless app's parser. Same class of
    mistake as placing ``--patch`` after ``--json`` (it is a launcher flag and
    belongs before).
    """
    _publish_route("reviewer")
    orchestrator._DISPATCH_LOOP_DIR.set("/bus/T-2")

    cmd, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")

    assert cmd.index("--json") < cmd.index("--add-dir")
    assert cmd.index("--add-dir") < cmd.index("-")


def test_no_add_dir_when_loop_dir_absent(monkeypatch) -> None:
    """An unset loop dir must not emit a bare `--add-dir` (which would eat `-`)."""
    _publish_route("worker")
    orchestrator._DISPATCH_LOOP_DIR.set(None)

    cmd, _, _ = orchestrator._build_dsh_command("/bin/dsh", "task")

    assert "--add-dir" not in cmd
    assert cmd[-1] == "-"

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
