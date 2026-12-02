"""Fixtures shared by the T-4479 terminal-semantics suites.

These tests must never touch the real ``.loop``, the real PM database, or the
``h2iso`` checkout. Every fixture here builds a throw-away workspace under
``tmp_path`` and points the orchestrator's module globals at it, mirroring what
``tests/test_orchestrator.py::_configure_loop_paths`` does.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from loop_kit import orchestrator


@pytest.fixture(autouse=True)
def _clear_active_families() -> Iterator[None]:
    """The dispatched-family registry is process-global; never leak across tests."""
    orchestrator._ACTIVE_FAMILIES.clear()
    yield
    orchestrator._ACTIVE_FAMILIES.clear()


@pytest.fixture
def loop_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A minimal, isolated loop workspace; returns the ``.loop`` directory."""
    loop_dir = tmp_path / ".loop"
    for sub in ("logs", "runtime", "templates"):
        (loop_dir / sub).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
    orchestrator._configure_loop_paths(".loop")
    orchestrator._set_feed_task_id(None)
    orchestrator._set_feed_round(None)
    orchestrator._set_feed_run_id(None)

    (tmp_path / "AGENTS.md").write_text("AGENTS_CONTENT", encoding="utf-8")
    role_dir = tmp_path / "docs" / "roles"
    role_dir.mkdir(parents=True, exist_ok=True)
    (role_dir / "code-writer.md").write_text("CODE_WRITER_CONTENT", encoding="utf-8")
    (role_dir / "reviewer.md").write_text("REVIEWER_CONTENT", encoding="utf-8")
    (loop_dir / "templates" / "worker_prompt.txt").write_text(
        orchestrator.DEFAULT_WORKER_PROMPT_TEMPLATE, encoding="utf-8"
    )
    (loop_dir / "templates" / "reviewer_prompt.txt").write_text(
        orchestrator.DEFAULT_REVIEWER_PROMPT_TEMPLATE, encoding="utf-8"
    )
    return loop_dir


@pytest.fixture
def read_feed() -> Callable[[Path], list[dict]]:
    """Read ``logs/feed.jsonl`` into a list of parsed events (missing -> [])."""

    def _read_feed(loop_dir: Path) -> list[dict]:
        path = loop_dir / "logs" / "feed.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    return _read_feed


@pytest.fixture
def write_task_card() -> Callable[[Path, dict], Path]:
    """Write ``<loop>/.loop/task_card.json`` and return its path."""

    def _write(loop_dir: Path, card: dict) -> Path:
        path = loop_dir / "task_card.json"
        path.write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
        return path

    return _write
