"""Tests for the dsh build pin (PM #5503).

Covers the three acceptance surfaces:

* AC1 — ``RunConfig.dsh_target_build`` is declared, known to the config layer
  and rejects blank values.
* AC2 — ``check-dsh`` prints the *actual* build + profile and warns loudly
  (stderr + non-zero exit) on drift; an unprobeable build never passes.
* AC4 — the startup self-check prints the actual build + profile on **every**
  process start, and `--dsh-selfcheck [--expect VERSION]` is the machine
  checkable gate the card requires (``--expect`` asserts the pin, not the host).
* AC5 — the compat matrix lives in ``docs/dsh-build-compatibility.md`` and is
  documentation-only; the probe helpers it relies on (``dsh --version`` /
  install-tree manifest) are unit-tested here.

No test shells out to a real ``dsh`` binary: probes are either monkeypatched or
pointed at throwaway stub executables created under ``tmp_path``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from loop_kit import dispatch as dispatch_module
from loop_kit import orchestrator

_ENV_VARS = (
    "ATR_DSH_EXPECTED_BUILD",
    "ATR_DSH_CLI_PATH",
    "ATR_DSH_ALLOW_BUILD_DRIFT",
    "ATR_DSH_SKIP_STARTUP_BANNER",
    "LOOP_DSH_TARGET_BUILD",
    "ATR_DSH_PROFILE",
    "DSH_PROFILE",
    "DSH_PROFILE_DIR",
)


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch):
    """Keep the real machine's dsh env/config from leaking into these assertions."""
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
    monkeypatch.setattr(orchestrator, "_stored_paths", None)


def _build_info(
    version: str | None = "0.2.2-rc.1",
    exe: str | None = "/opt/fake/bin/dsh",
    source: str = "cli",
    detail: str = "fake probe",
) -> orchestrator.DshBuildInfo:
    return orchestrator.DshBuildInfo(exe=exe, version=version, source=source, detail=detail)


def _patch_probe(monkeypatch, info: orchestrator.DshBuildInfo) -> None:
    monkeypatch.setattr(orchestrator, "_probe_dsh_build", lambda: info)


def _make_fake_install(root: Path, *, version: str, exit_code: int = 1, stdout: str = "") -> Path:
    """Create a fake ``@deepseek-ai/dsh`` install tree and return its exe."""
    package_dir = root / "node_modules" / "@deepseek-ai" / "dsh"
    (package_dir / "lib").mkdir(parents=True)
    (package_dir / "package.json").write_text(
        json.dumps({"name": "@deepseek-ai/dsh", "version": version}),
        encoding="utf-8",
    )
    exe = package_dir / "lib" / "bin.js"
    body = "#!/bin/sh\n"
    if stdout:
        body += f"printf '%s\\n' {stdout!r}\n"
    body += f"exit {exit_code}\n"
    exe.write_text(body, encoding="utf-8")
    exe.chmod(0o755)
    return exe


# ── AC1: declared target build ───────────────────────────────────────


def test_run_config_declares_non_empty_target_build_and_rejects_blank() -> None:
    config = orchestrator.RunConfig()

    assert config.dsh_target_build == orchestrator.DEFAULT_DSH_TARGET_BUILD
    assert config.dsh_target_build.strip() != ""
    assert "dsh_target_build" in orchestrator._KNOWN_CONFIG_KEYS

    with pytest.raises(orchestrator.ValidationError):
        orchestrator._validate_run_config(orchestrator.RunConfig(dsh_target_build="   "))


def test_target_build_resolution_precedence(monkeypatch) -> None:
    default_build = orchestrator.DEFAULT_DSH_TARGET_BUILD
    assert orchestrator._resolve_dsh_target_build() == (default_build, "default")

    monkeypatch.setenv("LOOP_DSH_TARGET_BUILD", "0.2.2-rc.2-local.fe53a98")
    assert orchestrator._load_env_config()["dsh_target_build"] == "0.2.2-rc.2-local.fe53a98"
    assert orchestrator._resolve_dsh_target_build(env_cfg=orchestrator._load_env_config()) == (
        "0.2.2-rc.2-local.fe53a98",
        "env LOOP_DSH_TARGET_BUILD",
    )

    monkeypatch.setenv("ATR_DSH_EXPECTED_BUILD", "9.9.9")
    assert orchestrator._resolve_dsh_target_build(env_cfg=orchestrator._load_env_config()) == (
        "9.9.9",
        "env ATR_DSH_EXPECTED_BUILD",
    )

    monkeypatch.delenv("ATR_DSH_EXPECTED_BUILD")
    monkeypatch.delenv("LOOP_DSH_TARGET_BUILD")
    assert orchestrator._resolve_dsh_target_build(file_cfg={"dsh_target_build": "0.2.2-rc.1"}) == (
        "0.2.2-rc.1",
        "file",
    )
    with pytest.raises(orchestrator.ValidationError):
        orchestrator._resolve_dsh_target_build(file_cfg={"dsh_target_build": "  "})


# ── AC2: check-dsh prints actual/target/profile, warns on drift ──────


def test_check_dsh_match_prints_build_and_profile_then_exits_zero(monkeypatch, capsys) -> None:
    _patch_probe(monkeypatch, _build_info())

    assert orchestrator.cmd_check_dsh() == orchestrator.EXIT_OK

    captured = capsys.readouterr()
    assert "target_build:  0.2.2-rc.1 [default]" in captured.out
    assert "actual_build:  0.2.2-rc.1 [cli via /opt/fake/bin/dsh]" in captured.out
    assert f"profile:       {orchestrator.DEFAULT_DSH_CLI_PROFILE} [default]" in captured.out
    assert "status:        MATCH" in captured.out
    assert captured.err == ""


def test_check_dsh_mismatch_warns_on_stderr_and_exits_non_zero(monkeypatch, capsys) -> None:
    monkeypatch.setenv("ATR_DSH_EXPECTED_BUILD", "0.2.2-rc.2-local.fe53a98")
    _patch_probe(monkeypatch, _build_info(version="0.2.2-rc.1"))

    code = orchestrator.cmd_check_dsh()

    captured = capsys.readouterr()
    assert code == orchestrator.EXIT_DSH_BUILD_MISMATCH
    assert code != orchestrator.EXIT_OK
    # Still reported on stdout ...
    assert "target_build:  0.2.2-rc.2-local.fe53a98 [env ATR_DSH_EXPECTED_BUILD]" in captured.out
    assert "actual_build:  0.2.2-rc.1 [cli via /opt/fake/bin/dsh]" in captured.out
    assert "status:        MISMATCH" in captured.out
    # ... but the alert lives on stderr, so "printed" and "warned" stay distinct.
    assert "WARNING: dsh build mismatch" in captured.err
    assert "0.2.2-rc.2-local.fe53a98" in captured.err
    assert "WARNING" not in captured.out


def test_check_dsh_unprobeable_build_never_passes(monkeypatch, capsys) -> None:
    _patch_probe(
        monkeypatch,
        orchestrator.DshBuildInfo(
            exe=None,
            version=None,
            source="unavailable",
            detail="dsh CLI not found on PATH",
        ),
    )

    code = orchestrator.cmd_check_dsh()

    captured = capsys.readouterr()
    assert code == orchestrator.EXIT_DSH_BUILD_UNKNOWN
    assert code != orchestrator.EXIT_OK
    assert "actual_build:  <unavailable> [unavailable]" in captured.out
    assert "status:        UNKNOWN" in captured.out
    assert "WARNING: cannot determine the actual dsh build" in captured.err


def test_check_dsh_reports_profile_from_dsh_env(monkeypatch, capsys) -> None:
    monkeypatch.setenv("DSH_PROFILE", "dsh-web-tui-test")
    monkeypatch.setenv("DSH_PROFILE_DIR", "/tmp/dsh-profile-test")
    _patch_probe(monkeypatch, _build_info())

    assert orchestrator.cmd_check_dsh() == orchestrator.EXIT_OK

    out = capsys.readouterr().out
    assert "profile:       dsh-web-tui-test [env DSH_PROFILE]" in out
    assert "profile_dir:   /tmp/dsh-profile-test" in out


def test_atr_dsh_profile_overrides_dsh_profile(monkeypatch, capsys) -> None:
    monkeypatch.setenv("DSH_PROFILE", "from-dsh")
    monkeypatch.setenv("ATR_DSH_PROFILE", "from-atr")
    _patch_probe(monkeypatch, _build_info())

    assert orchestrator.cmd_check_dsh() == orchestrator.EXIT_OK

    assert "profile:       from-atr [env ATR_DSH_PROFILE]" in capsys.readouterr().out


def test_main_check_dsh_wires_command_exit_codes(monkeypatch, capsys) -> None:
    _patch_probe(monkeypatch, _build_info())
    monkeypatch.setattr(sys, "argv", ["loop_kit", "check-dsh"])
    with pytest.raises(SystemExit) as clean_exit:
        orchestrator.main()
    assert clean_exit.value.code == orchestrator.EXIT_OK

    monkeypatch.setenv("ATR_DSH_EXPECTED_BUILD", "0.0.0-other")
    with pytest.raises(SystemExit) as drift_exit:
        orchestrator.main()
    assert drift_exit.value.code == orchestrator.EXIT_DSH_BUILD_MISMATCH
    assert "WARNING: dsh build mismatch" in capsys.readouterr().err


# ── AC3 support: real probe sources (CLI output / install tree) ──────


def test_probe_reads_version_from_cli_stdout(tmp_path: Path) -> None:
    exe = _make_fake_install(tmp_path, version="0.2.2-rc.2-local.fe53a98", exit_code=0, stdout="9.9.9")

    info = orchestrator._probe_dsh_build(exe=str(exe))

    assert info.version == "9.9.9"
    assert info.source == "cli"


def test_probe_falls_back_to_install_tree_when_cli_fails(tmp_path: Path) -> None:
    exe = _make_fake_install(tmp_path, version="0.2.2-rc.2-local.fe53a98", exit_code=1)

    info = orchestrator._probe_dsh_build(exe=str(exe))

    assert info.version == "0.2.2-rc.2-local.fe53a98"
    assert info.source == "install-tree"
    assert "package.json" in info.detail


def test_probe_reports_unavailable_for_missing_exe(tmp_path: Path) -> None:
    info = orchestrator._probe_dsh_build(exe=str(tmp_path / "missing-dsh"))

    assert info.version is None
    assert info.source == "unavailable"
    assert "no @deepseek-ai/dsh package.json" in info.detail


def test_path_target_matches_install_tree_root(tmp_path: Path) -> None:
    exe = _make_fake_install(tmp_path, version="0.2.2-rc.2-local.fe53a98", exit_code=0, stdout="x")
    info = _build_info(version="0.2.2-rc.2-local.fe53a98", exe=str(exe), source="install-tree")

    matched, detail = orchestrator._dsh_build_matches(str(tmp_path), info)
    assert matched, detail
    assert "under target dir" in detail

    assert orchestrator._dsh_build_matches(str(exe), info)[0]
    assert not orchestrator._dsh_build_matches(str(tmp_path / "nope"), info)[0]


def test_version_target_requires_exact_match() -> None:
    info = _build_info(version="0.2.2-rc.2-local.fe53a98")

    assert orchestrator._dsh_build_matches("0.2.2-rc.2-local.fe53a98", info)[0]
    assert orchestrator._dsh_build_matches("v0.2.2-rc.2-local.fe53a98", info)[0]
    # No prefix/substring fuzz: a near-match is exactly the silent drift this
    # pin exists to catch.
    assert not orchestrator._dsh_build_matches("0.2.2-rc.2-local", info)[0]
    assert not orchestrator._dsh_build_matches("", info)[0]


# ── AC4: module-level pin declaration on the dispatch module ─────────


def test_dispatch_module_declares_the_pin() -> None:
    """The pin must be importable from the dispatch module, not only _core."""

    assert dispatch_module.DSH_TARGET_BUILD == orchestrator.DEFAULT_DSH_TARGET_BUILD
    assert dispatch_module.DSH_PROBE_PATH == orchestrator.DEFAULT_DSH_PROBE_PATH
    assert dispatch_module.DSH_PINNED_PROFILE == orchestrator.DEFAULT_DSH_CLI_PROFILE
    assert dispatch_module.DSH_TARGET_BUILD.strip() != ""
    assert dispatch_module.DSH_PROBE_PATH.startswith("/")

    summary = dispatch_module.dsh_pin_summary()
    assert orchestrator.DSH_VERSION_MISMATCH_MARKER in summary
    assert dispatch_module.DSH_TARGET_BUILD in summary


# ── AC4: startup self-check is unconditional, drift is loud ──────────


def _args(**overrides) -> SimpleNamespace:
    base = {
        "cmd": "status",
        "json": False,
        "outcome_only": False,
        "worker_backend": None,
        "reviewer_backend": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_startup_gate_prints_build_and_profile_even_when_matching(monkeypatch, capsys) -> None:
    _patch_probe(monkeypatch, _build_info())

    assert orchestrator._startup_dsh_gate(_args()) is None

    captured = capsys.readouterr()
    assert "dsh_version:   0.2.2-rc.1" in captured.out
    assert f"dsh_profile:   {orchestrator.DEFAULT_DSH_CLI_PROFILE}" in captured.out
    assert "status:        MATCH" in captured.out
    assert captured.err == ""


def test_startup_gate_warns_with_marker_and_keeps_unrelated_commands_alive(
    monkeypatch, capsys
) -> None:
    _patch_probe(monkeypatch, _build_info(version="0.2.2-rc.3"))

    # A non-dsh command must still run: warn, but do not block.
    assert orchestrator._startup_dsh_gate(_args(cmd="status")) is None

    captured = capsys.readouterr()
    assert "actual_build" not in captured.out  # selfcheck banner uses dsh_version
    assert "dsh_version:   0.2.2-rc.3" in captured.out
    assert "status:        MISMATCH" in captured.out
    assert orchestrator.DSH_VERSION_MISMATCH_MARKER in captured.err


def test_startup_gate_blocks_the_dsh_channel_with_non_zero_exit(monkeypatch, capsys) -> None:
    _patch_probe(monkeypatch, _build_info(version="0.2.2-rc.3"))

    code = orchestrator._startup_dsh_gate(_args(cmd="run", worker_backend="dsh"))

    assert code == orchestrator.EXIT_DSH_BUILD_MISMATCH
    captured = capsys.readouterr()
    assert orchestrator.DSH_VERSION_MISMATCH_MARKER in captured.err
    assert "refusing to run the dsh channel" in captured.err


def test_startup_gate_does_not_block_run_on_a_different_backend(monkeypatch, capsys) -> None:
    _patch_probe(monkeypatch, _build_info(version="0.2.2-rc.3"))

    assert orchestrator._startup_dsh_gate(_args(cmd="run", worker_backend="codex")) is None

    assert orchestrator.DSH_VERSION_MISMATCH_MARKER in capsys.readouterr().err


def test_startup_gate_unknown_build_blocks_with_unknown_exit(monkeypatch, capsys) -> None:
    _patch_probe(monkeypatch, orchestrator.DshBuildInfo(None, None, "unavailable", "no dsh"))

    code = orchestrator._startup_dsh_gate(_args(cmd="run", reviewer_backend="dsh"))

    assert code == orchestrator.EXIT_DSH_BUILD_UNKNOWN
    assert "cannot determine the actual dsh build" in capsys.readouterr().err


def test_drift_override_env_still_warns_but_continues(monkeypatch, capsys) -> None:
    monkeypatch.setenv("ATR_DSH_ALLOW_BUILD_DRIFT", "1")
    _patch_probe(monkeypatch, _build_info(version="0.2.2-rc.3"))

    assert orchestrator._startup_dsh_gate(_args(cmd="run", worker_backend="dsh")) is None

    captured = capsys.readouterr()
    assert orchestrator.DSH_VERSION_MISMATCH_MARKER in captured.err
    assert "continuing despite dsh build drift" in captured.err


# ── AC4: --dsh-selfcheck / --expect gate ─────────────────────────────


def test_dsh_selfcheck_expect_matching_pin_exits_zero(monkeypatch, capsys) -> None:
    _patch_probe(monkeypatch, _build_info(version="0.2.2-rc.3"))

    code = orchestrator.cmd_dsh_selfcheck(expect=orchestrator.DEFAULT_DSH_TARGET_BUILD)

    assert code == orchestrator.EXIT_OK
    captured = capsys.readouterr()
    assert "expectation matches the pin" in captured.out
    # Host drift is still reported: silence is what the card forbids.
    assert orchestrator.DSH_VERSION_MISMATCH_MARKER in captured.err


def test_dsh_selfcheck_expect_not_matching_pin_exits_non_zero(monkeypatch, capsys) -> None:
    _patch_probe(monkeypatch, _build_info())

    code = orchestrator.cmd_dsh_selfcheck(expect="0.0.0-not-the-pin")

    assert code == orchestrator.EXIT_DSH_BUILD_MISMATCH
    assert orchestrator.DSH_VERSION_MISMATCH_MARKER in capsys.readouterr().err


def test_dsh_selfcheck_without_expect_compares_host(monkeypatch, capsys) -> None:
    _patch_probe(monkeypatch, _build_info())

    assert orchestrator.cmd_dsh_selfcheck() == orchestrator.EXIT_OK
    assert "status:        MATCH" in capsys.readouterr().out

    _patch_probe(monkeypatch, _build_info(version="0.2.2-rc.3"))
    assert orchestrator.cmd_dsh_selfcheck() == orchestrator.EXIT_DSH_BUILD_MISMATCH


def test_main_routes_dsh_selfcheck_with_expect(monkeypatch, capsys) -> None:
    _patch_probe(monkeypatch, _build_info(version="0.2.2-rc.3"))
    monkeypatch.setattr(
        sys,
        "argv",
        ["loop_kit", "--dsh-selfcheck", "--expect", orchestrator.DEFAULT_DSH_TARGET_BUILD],
    )

    with pytest.raises(SystemExit) as exit_info:
        orchestrator.main()

    assert exit_info.value.code == orchestrator.EXIT_OK
    assert "dsh selfcheck (PM #5503)" in capsys.readouterr().out


# ── AC5: compat matrix doc is machine-checkable ──────────────────────


_REPO_ROOT = Path(__file__).resolve().parents[1]
_COMPAT_DOC = _REPO_ROOT / "docs" / "dsh-build-compatibility.md"


def test_compat_matrix_doc_exists_and_has_the_matrix_section() -> None:
    assert _COMPAT_DOC.is_file()
    text = _COMPAT_DOC.read_text(encoding="utf-8")
    assert "## 兼容矩阵" in text

    matrix = text.split("## 兼容矩阵", 1)[1]
    # Only the matrix body counts: stop at the next level-2 heading.
    matrix_body = matrix.split("\n## ", 1)[0]
    assert "ATR 版本" in matrix_body
    assert "dsh 构建" in matrix_body
    assert "是否真实做过 dispatch 验证" in matrix_body
    assert "0.2.2-rc.1" in matrix_body
    assert "0.2.2-rc.2-local" in matrix_body
    assert "未验证" in matrix_body


def test_compat_matrix_marks_probe_only_rows_as_unverified() -> None:
    text = _COMPAT_DOC.read_text(encoding="utf-8")
    rows = [line for line in text.splitlines() if line.startswith("| ") and "|" in line[2:]]

    # Any row that never ran a real dispatch must say 未验证.
    for row in rows:
        if "仅探测" in row:
            assert "✅ 已验证" not in row, row


def test_standalone_script_selfcheck_expect_exits_zero() -> None:
    """AC: `python3 src/loop_kit/dispatch.py --dsh-selfcheck --expect <pin>` -> 0.

    This is the exact command the card puts in its acceptance list, so it is
    run here rather than reimplemented through an import.
    """

    import subprocess

    completed = subprocess.run(
        [
            sys.executable,
            str(_REPO_ROOT / "src" / "loop_kit" / "dispatch.py"),
            "--dsh-selfcheck",
            "--expect",
            orchestrator.DEFAULT_DSH_TARGET_BUILD,
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr
    assert "dsh selfcheck (PM #5503)" in completed.stdout
    assert "expectation matches the pin" in completed.stdout


def test_banner_opt_out_does_not_disable_explicit_checks(monkeypatch, capsys) -> None:
    """The suite opt-out must not become a way to hide drift from a gate."""

    monkeypatch.setenv(orchestrator.DSH_SKIP_STARTUP_BANNER_ENV, "1")
    _patch_probe(monkeypatch, _build_info(version="0.2.2-rc.3"))

    assert orchestrator._startup_dsh_gate(_args(cmd="run", worker_backend="dsh")) is None
    assert capsys.readouterr().out == ""

    # ... while the explicit entries still report and still fail.
    assert orchestrator.cmd_dsh_selfcheck() == orchestrator.EXIT_DSH_BUILD_MISMATCH
    assert orchestrator.DSH_VERSION_MISMATCH_MARKER in capsys.readouterr().err


# ── AC literals: the card's grep checks, pinned as assertions ─────────
# These are deliberately literal. The card accepts/rejects on the exact text
# `dsh version mismatch` and on a `--expect` exit of 0, so a test that only
# compares against `orchestrator.DSH_VERSION_MISMATCH_MARKER` would pass even
# if the marker itself were reworded (a surviving mutation). Asserting the
# literal is the point.


def test_mismatch_marker_is_the_contract_literal() -> None:
    assert orchestrator.DSH_VERSION_MISMATCH_MARKER == "dsh version mismatch"


def test_dispatch_module_source_satisfies_the_card_greps() -> None:
    source = (_REPO_ROOT / "src" / "loop_kit" / "dispatch.py").read_text(encoding="utf-8")
    assert source.count("dsh") >= 3
    assert source.count("version") >= 1
    assert source.count("dsh version mismatch") >= 1


def test_drift_warning_contains_the_contract_literal(monkeypatch, capsys) -> None:
    _patch_probe(monkeypatch, _build_info(version="0.2.2-rc.3"))

    orchestrator.cmd_dsh_selfcheck()

    assert "dsh version mismatch" in capsys.readouterr().err


def test_profile_drift_alone_is_a_mismatch(monkeypatch, capsys) -> None:
    """Build can match while the profile does not; that is still drift."""

    monkeypatch.setenv("ATR_DSH_PROFILE", "dsh-web-tui-something-else")
    _patch_probe(monkeypatch, _build_info())

    assert orchestrator.cmd_dsh_selfcheck() == orchestrator.EXIT_DSH_BUILD_MISMATCH

    captured = capsys.readouterr()
    assert "status:        MISMATCH" in captured.out
    assert "dsh version mismatch" in captured.err
    assert "dsh-web-tui-something-else" in captured.err

    # The dsh channel is blocked on profile drift too, not just build drift.
    assert orchestrator._startup_dsh_gate(_args(cmd="run", worker_backend="dsh")) == (
        orchestrator.EXIT_DSH_BUILD_MISMATCH
    )


def test_probe_path_prefers_the_pin_over_path_lookup(monkeypatch, tmp_path: Path) -> None:
    """The declared probe path must win over whatever `dsh` resolves to."""

    pinned = tmp_path / "pinned-dsh"
    pinned.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(orchestrator, "DEFAULT_DSH_PROBE_PATH", str(pinned))
    monkeypatch.setattr(orchestrator.shutil, "which", lambda _name: "/somewhere/else/dsh")

    assert orchestrator._resolve_dsh_probe_path() == (str(pinned), "pinned ATR_DSH_PROBE_PATH")


def test_probe_path_env_override_wins_over_the_pin(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(orchestrator, "DEFAULT_DSH_PROBE_PATH", str(tmp_path / "pinned-dsh"))
    monkeypatch.setenv("ATR_DSH_CLI_PATH", "/explicit/dsh")

    assert orchestrator._resolve_dsh_probe_path() == ("/explicit/dsh", "env ATR_DSH_CLI_PATH")


def test_probe_path_falls_back_to_path_then_reports_unresolved(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(orchestrator, "DEFAULT_DSH_PROBE_PATH", str(tmp_path / "absent-dsh"))
    monkeypatch.setattr(orchestrator.shutil, "which", lambda _name: "/usr/local/bin/dsh")
    assert orchestrator._resolve_dsh_probe_path() == ("/usr/local/bin/dsh", "PATH lookup")

    monkeypatch.setattr(orchestrator.shutil, "which", lambda _name: None)
    assert orchestrator._resolve_dsh_probe_path() == (None, "unresolved")
