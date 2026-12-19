"""自包含验证 scripts/mutate_anchor_checker.py 的字节码缓存清理契约。"""

from __future__ import annotations

import importlib.util
import os
import py_compile
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "mutate_anchor_checker.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("mutate_anchor_checker_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _import_version(directory: Path, module_name: str) -> str:
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module_name}; print({module_name}.version())"],
        cwd=directory,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_clear_pyc_removes_all_matching_bytecode(tmp_path: Path) -> None:
    script = _load_script()
    module = tmp_path / "sample_mod.py"
    module.write_text("def version():\n    return 'A'\n", encoding="utf-8")

    cache_dir = tmp_path / "__pycache__"
    cache_dir.mkdir()
    pyc_one = cache_dir / "sample_mod.cpython-312.pyc"
    pyc_two = cache_dir / "sample_mod.opt-1.pyc"
    unrelated = cache_dir / "other_mod.cpython-312.pyc"
    for path in (pyc_one, pyc_two, unrelated):
        path.write_bytes(b"x")

    script._clear_pyc(module)

    assert not pyc_one.exists()
    assert not pyc_two.exists()
    assert unrelated.exists()


def test_same_second_equal_length_switch_does_not_reuse_stale_pyc(tmp_path: Path) -> None:
    script = _load_script()
    module = tmp_path / "equal_len_mod.py"
    source_a = "def version():\n    return 'AAAA'\n"
    source_b = "def version():\n    return 'BBBB'\n"
    assert len(source_a) == len(source_b)

    fixed_time = 1_700_000_000
    module.write_text(source_a, encoding="utf-8")
    os.utime(module, (fixed_time, fixed_time))
    pyc = Path(importlib.util.cache_from_source(str(module)))
    py_compile.compile(str(module), doraise=True)
    assert pyc.exists()

    # Same-second equal-length rewrite: import reuses old pyc without cleanup.
    module.write_text(source_b, encoding="utf-8")
    os.utime(module, (fixed_time, fixed_time))
    assert _import_version(tmp_path, "equal_len_mod") == "AAAA"

    script._clear_pyc(module)
    assert not pyc.exists()
    assert _import_version(tmp_path, "equal_len_mod") == "BBBB"


def test_run_switch_clears_pyc_after_mutant_write_and_after_restore(tmp_path: Path, monkeypatch) -> None:
    script = _load_script()
    mutant = tmp_path / "mutant_mod.py"
    testfile = tmp_path / "test_anchor_semantics.py"
    testfile.write_text(script.CHECKER_LINE_COMMITTED + "\n", encoding="utf-8")

    monkeypatch.setattr(script, "MUTANT", mutant)
    monkeypatch.setattr(script, "TESTFILE", testfile)

    original = "old_token\n"
    mutation = ("M-test", "old_token", "new_token")

    cache_dir = tmp_path / "__pycache__"
    cache_dir.mkdir()
    stale_pyc = cache_dir / "mutant_mod.cpython-312.pyc"
    stale_pyc.write_bytes(b"stale")

    calls: list[dict[str, object]] = []
    real_clear = script._clear_pyc

    def counting_clear(module_path: Path) -> None:
        calls.append(
            {
                "path": module_path,
                "mutant_exists": mutant.exists(),
                "mutant_text": mutant.read_text(encoding="utf-8") if mutant.exists() else None,
            }
        )
        real_clear(module_path)

    monkeypatch.setattr(script, "_clear_pyc", counting_clear)

    def fake_suite() -> int:
        assert mutant.read_text(encoding="utf-8") == "new_token\n"
        assert script.CHECKER_LINE_MUTANT in testfile.read_text(encoding="utf-8")
        assert not stale_pyc.exists()
        # Simulate bytecode produced by running/importing mutant; restore must clear it.
        stale_pyc.write_bytes(b"fresh")
        return 1

    monkeypatch.setattr(script, "_suite", fake_suite)

    failed = script._run_switch(original, [mutation])

    assert failed == 0
    assert len(calls) == 2
    assert calls[0]["path"] == mutant
    assert calls[0]["mutant_exists"] is True
    assert calls[0]["mutant_text"] == "new_token\n"
    assert calls[1]["path"] == mutant
    assert calls[1]["mutant_exists"] is False
    assert testfile.read_text(encoding="utf-8") == script.CHECKER_LINE_COMMITTED + "\n"
    assert not list(cache_dir.glob("mutant_mod*.pyc"))
