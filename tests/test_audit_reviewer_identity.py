"""Tests for scripts/audit_reviewer_identity.py (T-6688).

Covers cross_family, same_family, unknown, plain .jsonl and .jsonl.zstd
fixtures. zstd tests fall back to a plain .jsonl fixture when the zstd binary
is absent; they never skip.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "audit_reviewer_identity.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("audit_reviewer_identity", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


audit_mod = _load_module()


def _write_dispatch_log(loop_dir: Path, role: str, session_id: str) -> None:
    logs = loop_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"{role}_dispatch.log").write_text(
        "[2026-12-19T00:00:00+00:00] role={role} returncode=0\n"
        "session_id={sid}\n"
        "cmd=dsh --profile headless --json -\n"
        "{dash}\n".format(role=role, sid=session_id, dash="-" * 60),
        encoding="utf-8",
    )


def _write_session(
    sessions_root: Path,
    session_id: str,
    *,
    provider: str,
    model: str,
    zstd: bool,
) -> None:
    session_dir = sessions_root / "--tmp-fixture--" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "type": "session",
                "id": session_id,
                "origin": "subagent",
                "parentSession": "parent-fixture",
            }
        ),
        json.dumps(
            {
                "type": "subagent/descriptor",
                "data": {"agentProvider": provider, "agentModel": model},
            }
        ),
        json.dumps(
            {
                "type": "request/header",
                "data": {"header": {"config": {"provider": provider, "model": model}}},
            }
        ),
    ]
    raw = "\n".join(lines) + "\n"
    if zstd:
        plain_path = session_dir / "_fixture.jsonl"
        plain_path.write_text(raw, encoding="utf-8")
        done = subprocess.run(
            ["zstd", "-q", "-f", str(plain_path), "-o", str(session_dir / "session.v4.jsonl.zstd")],
            capture_output=True,
            check=False,
        )
        plain_path.unlink(missing_ok=True)
        assert done.returncode == 0, done.stderr
    else:
        (session_dir / "session.v4.jsonl").write_text(raw, encoding="utf-8")


def _build_fixture(
    tmp_path: Path,
    *,
    worker_provider: str,
    worker_model: str,
    reviewer_provider: str,
    reviewer_model: str,
    zstd: bool = False,
) -> tuple[Path, Path]:
    loop_dir = tmp_path / "loop"
    sessions_root = tmp_path / "sessions"
    _write_dispatch_log(loop_dir, "worker", "sess-worker-1")
    _write_dispatch_log(loop_dir, "reviewer", "sess-reviewer-1")
    _write_session(
        sessions_root, "sess-worker-1",
        provider=worker_provider, model=worker_model, zstd=zstd,
    )
    _write_session(
        sessions_root, "sess-reviewer-1",
        provider=reviewer_provider, model=reviewer_model, zstd=zstd,
    )
    return loop_dir, sessions_root


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_cross_family_json_output(tmp_path: Path) -> None:
    loop_dir, sessions_root = _build_fixture(
        tmp_path,
        worker_provider="auto",
        worker_model="deepseek-v4-flash",
        reviewer_provider="smaragents",
        reviewer_model="gpt-5.1-codex",
    )
    done = _run_cli(str(loop_dir), "--sessions-root", str(sessions_root), "--json")
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload["worker"] == {
        "session_id": "sess-worker-1",
        "provider": "auto",
        "model": "deepseek-v4-flash",
    }
    assert payload["reviewer"] == {
        "session_id": "sess-reviewer-1",
        "provider": "smaragents",
        "model": "gpt-5.1-codex",
    }
    assert payload["verdict"] == "cross_family"
    assert payload["same_family"] is False


def test_same_family_json_output(tmp_path: Path) -> None:
    loop_dir, sessions_root = _build_fixture(
        tmp_path,
        worker_provider="auto",
        worker_model="deepseek-v4-flash",
        reviewer_provider="auto",
        reviewer_model="deepseek-v4-flash",
    )
    done = _run_cli(str(loop_dir), "--sessions-root", str(sessions_root), "--json")
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload["verdict"] == "same_family"
    assert payload["same_family"] is True


def test_unknown_when_logs_missing(tmp_path: Path) -> None:
    loop_dir = tmp_path / "empty-loop"
    loop_dir.mkdir()
    sessions_root = tmp_path / "sessions"
    done = _run_cli(str(loop_dir), "--sessions-root", str(sessions_root), "--json")
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload["verdict"] == "unknown"
    assert payload["same_family"] is None
    assert payload["worker"] == {"session_id": None, "provider": None, "model": None}
    assert payload["reviewer"] == {"session_id": None, "provider": None, "model": None}


def test_unknown_when_session_expected_root_mismatched(tmp_path: Path) -> None:
    loop_dir = tmp_path / "loop"
    _write_dispatch_log(loop_dir, "worker", "sess-missing")
    _write_dispatch_log(loop_dir, "reviewer", "sess-missing-2")
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir()
    done = _run_cli(str(loop_dir), "--sessions-root", str(sessions_root), "--json")
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload["verdict"] == "unknown"
    assert payload["same_family"] is None
    assert payload["worker"]["session_id"] == "sess-missing"
    assert payload["reviewer"]["session_id"] == "sess-missing-2"


def test_unknown_when_session_log_malformed(tmp_path: Path) -> None:
    loop_dir = tmp_path / "loop"
    sessions_root = tmp_path / "sessions"
    _write_dispatch_log(loop_dir, "worker", "sess-bad-w")
    _write_dispatch_log(loop_dir, "reviewer", "sess-bad-r")
    for sid in ("sess-bad-w", "sess-bad-r"):
        sdir = sessions_root / "encoded-cwd" / sid
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "session.v4.jsonl").write_text("not json\n{\"broken\":\n", encoding="utf-8")
    done = _run_cli(str(loop_dir), "--sessions-root", str(sessions_root), "--json")
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload["verdict"] == "unknown"
    assert payload["same_family"] is None


def test_unknown_family_is_not_cross_family(tmp_path: Path) -> None:
    loop_dir, sessions_root = _build_fixture(
        tmp_path,
        worker_provider="auto",
        worker_model="mystery-model-x",
        reviewer_provider="smaragents",
        reviewer_model="gpt-5.1-codex",
    )
    done = _run_cli(str(loop_dir), "--sessions-root", str(sessions_root), "--json")
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload["verdict"] == "unknown"
    assert payload["same_family"] is None


def test_plain_jsonl_fixture(tmp_path: Path) -> None:
    loop_dir, sessions_root = _build_fixture(
        tmp_path,
        worker_provider="auto",
        worker_model="deepseek-chat",
        reviewer_provider="deepseek-official",
        reviewer_model="deepseek-reasoner",
        zstd=False,
    )
    assert (sessions_root / "--tmp-fixture--" / "sess-worker-1" / "session.v4.jsonl").is_file()
    done = _run_cli(str(loop_dir), "--sessions-root", str(sessions_root), "--json")
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload["verdict"] == "same_family"
    assert payload["same_family"] is True


def test_zstd_session_fixture(tmp_path: Path) -> None:
    use_zstd = shutil.which("zstd") is not None
    loop_dir, sessions_root = _build_fixture(
        tmp_path,
        worker_provider="auto",
        worker_model="deepseek-v4-flash",
        reviewer_provider="smaragents",
        reviewer_model="gpt-5.1-codex",
        zstd=use_zstd,
    )
    if use_zstd:
        assert (
            sessions_root / "--tmp-fixture--" / "sess-worker-1" / "session.v4.jsonl.zstd"
        ).is_file()
    else:
        # No zstd binary: plain .jsonl fixture still covers the same audit path.
        assert (
            sessions_root / "--tmp-fixture--" / "sess-worker-1" / "session.v4.jsonl"
        ).is_file()
    done = _run_cli(str(loop_dir), "--sessions-root", str(sessions_root), "--json")
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload["verdict"] == "cross_family"
    assert payload["same_family"] is False
    assert payload["reviewer"]["model"] == "gpt-5.1-codex"


def test_human_readable_output_without_json_flag(tmp_path: Path) -> None:
    loop_dir, sessions_root = _build_fixture(
        tmp_path,
        worker_provider="auto",
        worker_model="deepseek-v4-flash",
        reviewer_provider="smaragents",
        reviewer_model="gpt-5.1-codex",
    )
    done = _run_cli(str(loop_dir), "--sessions-root", str(sessions_root))
    assert done.returncode == 0, done.stderr
    assert "worker:" in done.stdout
    assert "reviewer:" in done.stdout
    assert "deepseek-v4-flash" in done.stdout
    assert "gpt-5.1-codex" in done.stdout
    assert "verdict: cross_family" in done.stdout
    # Without --json the output is not JSON.
    try:
        json.loads(done.stdout)
    except ValueError:
        pass
    else:
        raise AssertionError("expected human-readable output, got JSON")


def test_dispatch_log_session_id_uses_latest_entry(tmp_path: Path) -> None:
    loop_dir = tmp_path / "loop"
    sessions_root = tmp_path / "sessions"
    logs = loop_dir / "logs"
    logs.mkdir(parents=True)
    (logs / "worker_dispatch.log").write_text(
        "[t1] role=worker returncode=1\nsession_id=sess-old\ncmd=x\n" + "-" * 60 + "\n"
        "[t2] role=worker returncode=0\nsession_id=sess-new\ncmd=x\n" + "-" * 60 + "\n",
        encoding="utf-8",
    )
    (logs / "reviewer_dispatch.log").write_text(
        "[t1] role=reviewer returncode=0\nsession_id=sess-rev\ncmd=x\n" + "-" * 60 + "\n",
        encoding="utf-8",
    )
    _write_session(
        sessions_root, "sess-new",
        provider="auto", model="deepseek-v4-flash", zstd=False,
    )
    _write_session(
        sessions_root, "sess-rev",
        provider="smaragents", model="gpt-5.1-codex", zstd=False,
    )
    done = _run_cli(str(loop_dir), "--sessions-root", str(sessions_root), "--json")
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload["worker"]["session_id"] == "sess-new"
    assert payload["verdict"] == "cross_family"


def test_self_test_option_exits_zero() -> None:
    done = _run_cli("--self-test")
    assert done.returncode == 0, done.stderr
    assert "self-test OK" in done.stdout


def test_audit_is_read_only(tmp_path: Path) -> None:
    loop_dir, sessions_root = _build_fixture(
        tmp_path,
        worker_provider="auto",
        worker_model="deepseek-v4-flash",
        reviewer_provider="smaragents",
        reviewer_model="gpt-5.1-codex",
    )
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    done = _run_cli(str(loop_dir), "--sessions-root", str(sessions_root), "--json")
    assert done.returncode == 0, done.stderr
    after = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    assert before == after


def test_family_classification_helpers() -> None:
    assert audit_mod.family_of("deepseek-v4-flash") == "deepseek"
    assert audit_mod.family_of("gpt-5.1-codex") == "gpt"
    assert audit_mod.family_of("mystery-model") == "unknown"
    assert audit_mod.family_of(None) == "unknown"
    assert audit_mod.family_of("") == "unknown"
