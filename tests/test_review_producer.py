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
    assert identity["independence"] == expected
    assert identity["patch"] == patch
    evidence = identity["evidence"]
    assert evidence["timestamp"] in paths.logs.joinpath("reviewer_dispatch.log").read_text(encoding="utf-8")
    assert evidence["log_path"] == str(paths.logs / "reviewer_dispatch.log")


def test_last_success_not_last_attempt_or_worker_sets_identity(paths):
    _dispatch(paths, "/x/reviewer.patch.yml", rc=1)
    _dispatch(paths, "/x/fallback.patch.yml")
    _dispatch(paths, "/x/reviewer.patch.yml", rc=1)
    _dispatch(paths, "/x/reviewer.patch.yml", role="worker")
    assert _summary(paths)["reviewer_identity"]["independence"] == "fallback-same-family"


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
    assert "disagrees with patch" in identity["warning"]


def test_same_round_last_success_overwrites_previous_success(paths):
    _dispatch(paths, "/x/reviewer.patch.yml")
    _dispatch(paths, "/x/fallback.patch.yml")
    assert _summary(paths)["reviewer_identity"]["independence"] == "fallback-same-family"
    _dispatch(paths, "/x/reviewer.patch.yml")
    assert _summary(paths)["reviewer_identity"]["independence"] == "cross-family"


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
    assert report["reviewer_identity"]["independence"] == "fallback-same-family"
