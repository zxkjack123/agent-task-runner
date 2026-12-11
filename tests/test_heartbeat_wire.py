"""Heartbeat identity, atomic snapshot, journal and configuration contracts."""
import json
import os
import threading
from pathlib import Path

import pytest
from loop_kit import _core as core


@pytest.fixture(autouse=True)
def restore_context():
    previous = (core._stored_paths, core._FEED_TASK_ID, core._FEED_ROUND, core._FEED_RUN_ID)
    yield
    core._stored_paths, core._FEED_TASK_ID, core._FEED_ROUND, core._FEED_RUN_ID = previous


def test_orchestrator_waits_for_identity(tmp_path, monkeypatch):
    core._configure_loop_paths(tmp_path)
    core._set_feed_task_id(None)
    monkeypatch.setattr(core, "_feed_event", lambda *a, **k: None)
    core._start_auto_dispatch_heartbeat("orchestrator", heartbeat_ttl_sec=120, task_id=None, round_num=None)
    try:
        threading.Event().wait(0.1)
        assert not (tmp_path / "runtime/orchestrator.heartbeat.json").exists()
        core._set_feed_task_id("T-ready")
        core._set_feed_run_id("run-ready")
        threading.Event().wait(0.2)
        payload = json.loads((tmp_path / "runtime/orchestrator.heartbeat.json").read_text())
        assert payload["task_id"] == "T-ready" and payload["run_id"] == "run-ready"
    finally:
        core._stop_auto_dispatch_heartbeat("orchestrator")


def test_proc_unavailable_is_explicit(monkeypatch):
    def denied(*a, **kw):
        raise PermissionError("proc denied")
    monkeypatch.setattr(Path, "read_text", denied)
    payload = core._auto_dispatch_heartbeat_payload("worker", "T-test", 1)
    assert payload["identity_available"] is False
    assert "boot_id" not in payload and "start_ticks" not in payload


def test_wait_requires_only_fresh_role_snapshot(tmp_path, monkeypatch):
    core._configure_loop_paths(tmp_path)
    core._set_feed_run_id(None)
    monkeypatch.setattr(core, "_feed_event", lambda *a, **k: None)
    monkeypatch.setattr(core, "_ensure_parent_death_monitor", lambda: None)
    report = tmp_path / "report.json"
    report.write_text('{"result":"ready"}')
    core._write_heartbeat("worker", "T-heartbeat", 1)
    assert core._wait_for_file(report, "test", expected_role="worker", show_manual_hint=False) == {"result": "ready"}
    hb = tmp_path / "runtime/worker.heartbeat.json"
    os.utime(hb, (1, 1))
    assert core._wait_for_file(report, "test", expected_role="worker", show_manual_hint=False) is None
    hb.unlink()
    assert core._wait_for_file(report, "test", expected_role="worker", show_manual_hint=False) is None
    assert core._wait_for_file(report, "test", show_manual_hint=False) == {"result": "ready"}


def test_heartbeat_identity_sequence_and_rollover(tmp_path, monkeypatch):
    core._configure_loop_paths(tmp_path)
    monkeypatch.setattr(core, "_HEARTBEAT_SEQUENCES", {})
    monkeypatch.setattr(core, "_feed_event", lambda *a, **k: None)
    core._set_feed_run_id("run-heartbeat")
    core._set_feed_round(2)
    for _ in range(201):
        core._write_heartbeat("orchestrator", "T-heartbeat", None)
    snapshot = json.loads((tmp_path / "runtime/orchestrator.heartbeat.json").read_text())
    lines = [json.loads(s) for s in (tmp_path / "logs/liveness.jsonl").read_text().splitlines()]
    assert len(lines) == 100
    assert [v["seq"] for v in lines] == list(range(102, 202))
    assert snapshot == lines[-1]
    assert snapshot["round"] == 2 and snapshot["run_id"] == "run-heartbeat"
    assert snapshot["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    assert snapshot["pid"] == os.getpid()
    assert not (tmp_path / "runtime/worker.heartbeat.json").exists()
    core._set_feed_round(3)
    core._write_heartbeat("orchestrator", "T-heartbeat", None)
    assert json.loads((tmp_path / "runtime/orchestrator.heartbeat.json").read_text())["round"] == 3


def test_failed_replace_does_not_rewind_sequence(tmp_path, monkeypatch):
    core._configure_loop_paths(tmp_path)
    monkeypatch.setattr(core, "_HEARTBEAT_SEQUENCES", {})
    monkeypatch.setattr(core, "_feed_event", lambda *a, **k: None)
    core._write_heartbeat("worker", "T-heartbeat", 1)
    before = (tmp_path / "runtime/worker.heartbeat.json").read_text()
    def fail(*args):
        raise OSError("replace failure")
    monkeypatch.setattr(core.os, "replace", fail)
    with pytest.raises(OSError, match="replace failure"):
        core._write_heartbeat("worker", "T-heartbeat", 1)
    assert core._HEARTBEAT_SEQUENCES["worker"] == 2
    assert (tmp_path / "runtime/worker.heartbeat.json").read_text() == before


@pytest.mark.parametrize("env,argv,expected", [
    ({}, [], (False, 120)),
    ({"LOOP_REQUIRE_HEARTBEAT": "true", "LOOP_HEARTBEAT_TTL": "120"}, [], (True, 120)),
    ({"LOOP_REQUIRE_HEARTBEAT": "true", "LOOP_HEARTBEAT_TTL": "120"},
     ["--no-require-heartbeat", "--heartbeat-ttl", "1"], (False, 1)),
])
def test_cli_environment_precedence(tmp_path, monkeypatch, env, argv, expected):
    for key in ("LOOP_REQUIRE_HEARTBEAT", "LOOP_HEARTBEAT_TTL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(core, "_load_config", lambda **kw: {})
    captured = []
    monkeypatch.setattr(core, "cmd_run", lambda config, **kw: captured.append(config))
    monkeypatch.setattr("sys.argv", ["loop", "run", "--loop-dir", str(tmp_path), *argv])
    core.main()
    actual = (captured[0].require_heartbeat, captured[0].heartbeat_ttl)
    print(f"ARG-1 env={env} argv={argv} effective={actual}")
    assert actual == expected
