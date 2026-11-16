"""Tests for the dsh build pin (PM #5503).

Covers the three acceptance surfaces:

* AC1 — ``RunConfig.dsh_target_build`` is declared, known to the config layer
  and rejects blank values.
* AC2 — ``check-dsh`` prints the *actual* build + profile and warns loudly
  (stderr + non-zero exit) on drift; an unprobeable build never passes.
* AC3 — the compat matrix (``docs/dsh-compat.md``) is documentation-only; the
  probe helpers it relies on (``dsh --version`` / install-tree manifest) are
  unit-tested here.

No test shells out to a real ``dsh`` binary: probes are either monkeypatched or
pointed at throwaway stub executables created under ``tmp_path``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from loop_kit import orchestrator

_ENV_VARS = (
    "ATR_DSH_EXPECTED_BUILD",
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
