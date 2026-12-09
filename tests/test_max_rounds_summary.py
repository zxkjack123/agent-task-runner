"""T-6480: exhausted outer loops must publish their terminal outcome."""

import json
from unittest.mock import Mock

import pytest

from loop_kit import orchestrator as loop


@pytest.mark.parametrize("stale_reports", [False, True])
def test_exhausted_outer_loop_publishes_failure(tmp_path, monkeypatch, stale_reports):
    monkeypatch.setattr(loop, "ROOT", tmp_path)
    paths = loop._build_loop_paths(tmp_path / ".loop")
    paths.dir.mkdir(parents=True)
    task = tmp_path / "task.json"
    task.write_text(json.dumps({"task_id": "T-6480", "goal": "human acceptance"}), encoding="utf-8")
    monkeypatch.setattr(loop, "_git_at", lambda *a, **kw: "base-sha")
    monkeypatch.setattr(loop, "_new_run_id", lambda: "run-6480")
    monkeypatch.setattr(loop, "_is_git_repo_root", lambda root: False)
    monkeypatch.setattr(loop, "_write_task_card_status", lambda *a, **kw: None)
    monkeypatch.setattr(loop, "_prepare_bus_file", lambda *a, **kw: None)
    monkeypatch.setattr(loop, "_archive_bus_file", lambda *a, **kw: None)
    monkeypatch.setattr(loop, "_feed_event", lambda *a, **kw: None)
    rounds = []

    def child(*args, **kwargs):
        round_num = len(rounds) + 1
        rounds.append(round_num)
        state = loop._load_state(paths=paths)
        state.update(state="awaiting_work", round=round_num + 1, head_sha="head-sha")
        state["round_details"] = [{"round": n, "decision": "changes_required"} for n in rounds]
        loop._save_state(state, paths=paths)
        report_id = "other-task" if stale_reports else "T-6480"
        common = {"task_id": report_id, "run_id": "run-6480", "round": round_num}
        paths.work_report.write_text(json.dumps({**common, "files_changed": ["result.txt"]}), encoding="utf-8")
        paths.review_report.write_text(
            json.dumps({**common, "decision": "changes_required", "blocking_issues": ["human signoff"],
                        "non_blocking_suggestions": ["clarify"]}), encoding="utf-8"
        )
        return Mock(poll=lambda: 0)

    popen = Mock(side_effect=child)
    monkeypatch.setattr(loop.subprocess, "Popen", popen)
    monkeypatch.setattr(loop, "_collect_streamed_text_output", lambda *a, **kw: ("", "", 0))
    monkeypatch.setattr(
        loop, "_dispatch_post_round", lambda *a: loop._post_round_handle_awaiting_next_round
    )
    outcome = tmp_path / "external-outcome.json"
    with pytest.raises(loop.DispatchError, match="Max rounds exhausted"):
        loop._run_multi_round_via_subprocess(
            config=loop.RunConfig(task_path=str(task), max_rounds=3, outcome_file=str(outcome)),
            worktree_checked=True, paths=paths,
        )
    assert popen.call_count == 3
    assert paths.summary.exists(), "exhausted terminal outcome must be persisted"
    summary = json.loads(paths.summary.read_text(encoding="utf-8"))
    assert summary["outcome"] == "max_rounds_exhausted"
    assert summary["exit_code"] == 3
    assert summary["rounds"] == 3
    assert summary["base_sha"] == "base-sha"
    assert summary["head_sha"] == "head-sha"
    assert summary["run_id"] == "run-6480"
    assert len(summary["round_details"]) == 3
    assert summary["files_changed"] == ([] if stale_reports else ["result.txt"])
    if stale_reports:
        assert "review_origin" not in summary
        assert "decision" not in summary
    else:
        assert summary["decision"] == "changes_required"
        assert summary["review_origin"] == "review_report"
        assert summary["review_blocking"] == ["human signoff"]
        assert summary["review_non_blocking"] == ["clarify"]
    assert json.loads(outcome.read_text(encoding="utf-8")) == summary
    assert loop._load_state(paths=paths)["outcome"] == "max_rounds_exhausted"
    assert "max_rounds_exhausted" not in loop._TERMINAL_SUCCESS_OUTCOMES
    # The exhausted outcome must also land in the per-task archive, so a later
    # run (or a human) can still read what happened after .loop/summary.json is
    # overwritten by the next claim.
    archived = paths.archive / "T-6480" / "summary.json"
    assert archived.exists(), "exhausted summary must be copied into the task archive"
    assert json.loads(archived.read_text(encoding="utf-8")) == summary
