"""Dispatch-owned identity contract for PM #6466 (not model self-report)."""

import json
import subprocess

import pytest

from loop_kit import orchestrator as o


def _summary(paths, **overrides):
    args = dict(task_id="T-6466", run_id="run", outcome="approved", round_num=1,
                base_sha="base", head_sha="head", files_changed=[],
                review_non_blocking=[], round_details=[], decision="approve", paths=paths)
    args.update(overrides)
    o._write_round_summary(**args)
    return json.loads(paths.summary.read_text(encoding="utf-8"))


@pytest.fixture
def paths(tmp_path):
    paths = o._build_loop_paths(tmp_path / ".loop")
    paths.dir.mkdir()
    paths.state.write_text(json.dumps({"task_id": "T-6466", "run_id": "run", "round": 1}), encoding="utf-8")
    return paths


def _dispatch(paths, patch, rc=0, role="reviewer"):
    cmd = ["dsh", "--profile", "headless"]
    if patch is not None:
        cmd += ["--patch", patch]
    o._write_dispatch_log(role, cmd, subprocess.CompletedProcess(cmd, rc, "", ""), None, paths=paths)


@pytest.mark.parametrize("patch, expected", [
    ("/home/gw/.dsh/atr/reviewer.patch.yml", "cross-family"),
    ("/home/gw/.dsh/atr/fallback.patch.yml", "fallback-same-family"),
    ("/custom/other.yml", "unknown"),
    (None, "unknown"),
])
def test_summary_records_successful_dispatch_identity(paths, patch, expected):
    _dispatch(paths, patch)
    summary = _summary(paths)
    assert "reviewer_identity" in summary
    identity = summary["reviewer_identity"]
    assert identity["independence"] == "unknown"
    assert identity["patch"] == patch
    evidence = identity["evidence"]
    assert evidence["timestamp"] in paths.logs.joinpath("reviewer_dispatch.log").read_text(encoding="utf-8")
    assert evidence["log_path"] == str(paths.logs / "reviewer_dispatch.log")


def test_last_success_not_last_attempt_or_worker_sets_identity(paths):
    _dispatch(paths, "/x/reviewer.patch.yml", rc=1)
    _dispatch(paths, "/x/fallback.patch.yml")
    _dispatch(paths, "/x/reviewer.patch.yml", rc=1)
    _dispatch(paths, "/x/reviewer.patch.yml", role="worker")
    assert _summary(paths)["reviewer_identity"]["independence"] == "unknown"


@pytest.mark.parametrize("overrides", [{}, {"run_id": "other"}, {"round_num": 2}, {"task_id": "other"}])
def test_missing_or_stale_identity_is_unknown(paths, overrides):
    if overrides:
        _dispatch(paths, "/x/reviewer.patch.yml")
    paths.review_report.write_text(
        json.dumps({"reviewer_identity": {"independence": "cross-family"}}), encoding="utf-8"
    )
    assert _summary(paths, **overrides)["reviewer_identity"]["independence"] == "unknown"


def test_failed_dispatch_cannot_supply_identity(paths):
    _dispatch(paths, "/x/reviewer.patch.yml", rc=1)
    assert _summary(paths)["reviewer_identity"]["independence"] == "unknown"


def test_conflicting_stored_label_is_recomputed_with_warning(paths):
    _dispatch(paths, "/x/reviewer.patch.yml")
    sidecar = paths.logs / "reviewer_identity.json"
    record = json.loads(sidecar.read_text(encoding="utf-8"))
    record["identity"]["patch"] = "/custom/other.yml"
    sidecar.write_text(json.dumps(record), encoding="utf-8")
    identity = _summary(paths)["reviewer_identity"]
    assert identity["independence"] == "unknown"
    assert identity["independence"] == "unknown"


def test_same_round_last_success_overwrites_previous_success(paths):
    _dispatch(paths, "/x/reviewer.patch.yml")
    _dispatch(paths, "/x/fallback.patch.yml")
    assert _summary(paths)["reviewer_identity"]["independence"] == "unknown"
    _dispatch(paths, "/x/reviewer.patch.yml")
    assert _summary(paths)["reviewer_identity"]["independence"] == "unknown"



def _session_fixture(root, sid, provider, model):
    sdir = root / "ws" / sid
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "session.v4.jsonl").write_text(
        json.dumps({"type": "session", "data": {"agentProvider": provider, "agentModel": model}}) + "\n",
        encoding="utf-8",
    )


def _dispatch_with_sid(paths, patch, sid, rc=0, role="reviewer"):
    cmd = ["dsh", "--profile", "headless"]
    if patch is not None:
        cmd += ["--patch", patch]
    o._write_dispatch_log(role, cmd, subprocess.CompletedProcess(cmd, rc, "", ""), sid, paths=paths)


def test_real_session_identity_is_written_and_cross_family(paths, tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    _session_fixture(root, "r1", "smaragents", "gpt-6-astra")
    _session_fixture(root, "w1", "jbxt", "deepseek-flash-jbxt")
    monkeypatch.setenv("DSH_SESSIONS_ROOT", str(root))
    _dispatch_with_sid(paths, "/x/worker.patch.yml", "w1", role="worker")
    _dispatch_with_sid(paths, "/x/reviewer.patch.yml", "r1", role="reviewer")
    identity = _summary(paths)["reviewer_identity"]
    assert identity["independence"] == "cross-family"
    assert identity["provider"] == "smaragents"
    assert identity["model"] == "gpt-6-astra"
    assert identity["session_id"] == "r1"
    assert identity["worker_provider"] == "jbxt"
    assert identity["worker_model"] == "deepseek-flash-jbxt"
    assert identity["worker_session_id"] == "w1"
    assert identity["family"] == "gpt" and identity["worker_family"] == "deepseek"
    assert identity["evidence"]["reviewer_session_log"].endswith("session.v4.jsonl")


def test_real_worker_auto_route_with_known_model_is_cross_family(paths, tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    _session_fixture(root, "r1", "smaragents", "gpt-6-astra")
    _session_fixture(root, "w1", "auto", "deepseek-flash-jbxt")
    monkeypatch.setenv("DSH_SESSIONS_ROOT", str(root))
    _dispatch_with_sid(paths, "/x/worker.patch.yml", "w1", role="worker")
    _dispatch_with_sid(paths, "/x/reviewer.patch.yml", "r1", role="reviewer")
    identity = _summary(paths)["reviewer_identity"]
    assert identity["independence"] == "cross-family"
    assert identity["worker_provider"] == "auto"
    assert identity["worker_family"] == "deepseek"
    assert identity["family"] == "gpt"


def test_missing_session_log_fails_closed(paths, tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    _session_fixture(root, "w1", "jbxt", "deepseek-flash-jbxt")
    monkeypatch.setenv("DSH_SESSIONS_ROOT", str(root))
    _dispatch_with_sid(paths, "/x/worker.patch.yml", "w1", role="worker")
    _dispatch_with_sid(paths, "/x/reviewer.patch.yml", "missing-r", role="reviewer")
    identity = _summary(paths)["reviewer_identity"]
    assert identity["independence"] == "unknown"
    assert "session log" in identity["reason"]


def test_auto_provider_fails_closed(paths, tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    _session_fixture(root, "r1", "auto", "gpt-6-astra")
    _session_fixture(root, "w1", "auto", "deepseek-flash-jbxt")
    monkeypatch.setenv("DSH_SESSIONS_ROOT", str(root))
    _dispatch_with_sid(paths, "/x/worker.patch.yml", "w1", role="worker")
    _dispatch_with_sid(paths, "/x/reviewer.patch.yml", "r1", role="reviewer")
    identity = _summary(paths)["reviewer_identity"]
    assert identity["independence"] == "unknown"
    assert "auto/unknown" in identity["reason"]


def test_same_family_fails_closed_as_fallback(paths, tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    _session_fixture(root, "r1", "smaragents", "deepseek-chat")
    _session_fixture(root, "w1", "jbxt", "deepseek-flash-jbxt")
    monkeypatch.setenv("DSH_SESSIONS_ROOT", str(root))
    _dispatch_with_sid(paths, "/x/worker.patch.yml", "w1", role="worker")
    _dispatch_with_sid(paths, "/x/reviewer.patch.yml", "r1", role="reviewer")
    identity = _summary(paths)["reviewer_identity"]
    assert identity["independence"] == "fallback-same-family"
    assert "same model family" in identity["reason"]


def test_worker_session_is_round_scoped(paths, tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    _session_fixture(root, "w1", "jbxt", "deepseek-flash-jbxt")
    monkeypatch.setenv("DSH_SESSIONS_ROOT", str(root))
    _dispatch_with_sid(paths, "/x/worker.patch.yml", "w1", role="worker")
    assert o._last_success_session(paths.logs / "worker_dispatch.log", 1) == "w1"
    assert o._last_success_session(paths.logs / "worker_dispatch.log", 2) is None


def test_round_persists_dispatch_identity_in_review_report(tmp_path, monkeypatch):
    from test_orchestrator import _configure_loop_paths, _run_config

    _configure_loop_paths(monkeypatch, tmp_path)
    paths = o._resolve_paths()
    task = tmp_path / "task.json"
    task.write_text(json.dumps({"task_id": "T-6466", "goal": "identity"}), encoding="utf-8")
    paths.state.write_text(json.dumps({
        "state": o.STATE_AWAITING_WORK, "task_id": "T-6466", "round": 1,
        "base_sha": "base", "run_id": "run",
    }), encoding="utf-8")

    def fake_wait(path, description, **kwargs):
        if path == paths.work_report:
            return {"task_id": "T-6466", "round": 1, "head_sha": "head",
                    "files_changed": ["src/example.py"], "tests": [], "notes": "changed"}
        if path == paths.review_report:
            _dispatch(paths, "/x/fallback.patch.yml")
            return {"task_id": "T-6466", "round": 1, "decision": "approve",
                    "blocking_issues": [], "non_blocking_suggestions": [],
                    "reviewer_identity": {"independence": "cross-family"}}

    monkeypatch.setattr(o, "_wait_for_file", fake_wait)
    monkeypatch.setattr(o, "_diff", lambda base, head: "diff")
    monkeypatch.setattr(o, "_log_oneline", lambda base, head: "log")
    o.cmd_run(_run_config(str(task)), single_round=True, round_num=1)
    report = json.loads(paths.review_report.read_text(encoding="utf-8"))
    summary = json.loads(paths.summary.read_text(encoding="utf-8"))
    assert report["reviewer_identity"] == summary["reviewer_identity"]
    assert report["reviewer_identity"]["independence"] == "unknown"
