"""Exercise the real suite fixture across files in a fresh pytest process."""

from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("initial", [(None, 0, None), ("reviewer", 7, "/outer/loop")])
def test_dispatch_context_restored_across_files(tmp_path, initial):
    # Copy the actual fixture, not a replica: deleting its restoration must fail.
    conftest = Path(__file__).with_name("conftest.py").read_text(encoding="utf-8")
    conftest += f'''

@pytest.fixture(scope="session", autouse=True)
def _seed_outer_context():
    orchestrator._DISPATCH_ROLE.set({initial[0]!r})
    orchestrator._DISPATCH_ATTEMPT.set({initial[1]!r})
    orchestrator._DISPATCH_LOOP_DIR.set({initial[2]!r})
'''
    (tmp_path / "conftest.py").write_text(conftest, encoding="utf-8")
    (tmp_path / "test_polluter.py").write_text('''
from loop_kit import orchestrator

def test_pollute():
    orchestrator._DISPATCH_ROLE.set("worker")
    orchestrator._DISPATCH_ATTEMPT.set(99)
    orchestrator._DISPATCH_LOOP_DIR.set("/poison/loop")
''', encoding="utf-8")
    (tmp_path / "test_observer.py").write_text(f'''
from loop_kit import orchestrator

def test_outer_context_survives():
    assert orchestrator._DISPATCH_ROLE.get() == {initial[0]!r}
    assert orchestrator._DISPATCH_ATTEMPT.get() == {initial[1]!r}
    assert orchestrator._DISPATCH_LOOP_DIR.get() == {initial[2]!r}
''', encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "test_polluter.py", "test_observer.py", "-q"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout
