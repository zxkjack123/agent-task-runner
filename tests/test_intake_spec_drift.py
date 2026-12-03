"""`scripts/check_intake_spec_drift.py` 的验收测试。

覆盖三条契约，缺一条这个门就会退化成空转：

1. 一致时 exit 0（不是"看着像对"，而是真跑过真实规范 + 真实代码）；
2. 故意把门引用的行号改错 → exit 1，且输出含 `规范 X 条 → 代码 Y 行已不含该符号`；
3. 脚本只读：跑完前后工作区文件字节不变（除 tmp_path 里的临时规范）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_intake_spec_drift.py"
SPEC_PATH = REPO_ROOT / "docs" / "atr-intake-spec.md"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_intake_spec_drift", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_intake_spec_drift"] = module
    spec.loader.exec_module(module)
    return module


checker = _load_module()


def _copy_spec(tmp_path: Path, text: str | None = None) -> Path:
    """把真实规范复制到 tmp_path，并按需替换文本（不动仓内规范）。"""
    body = SPEC_PATH.read_text(encoding="utf-8") if text is None else text
    target = tmp_path / "atr-intake-spec.md"
    target.write_text(body, encoding="utf-8")
    return target


def test_real_spec_passes_check():
    """真实规范 + 真实代码：六道 preflight 硬门引用一致，exit 0。"""
    assert checker.main(["--check", "--spec", str(SPEC_PATH)]) == checker.EXIT_OK


def test_wrong_line_number_reports_contract_message(tmp_path, capsys):
    """把 G3 的第二处引用改错（D:463→D:913），必须报「规范 G3 条 → 代码 D:913 行」。

    D:913 落在文件内、行号合法，只有符号校验能抓到它——这正是这条门存在的理由。
    """
    text = SPEC_PATH.read_text(encoding="utf-8")
    assert "D:47–93、463–500" in text
    # 第二段必须带文件简称：`B:403、415–478` 这种续写形态的 `415–478` 只是
    # 区间校验的对象，本脚本不替它猜归属文件（见模块 docstring 的「不做的事」）。
    spec = _copy_spec(tmp_path, text.replace("D:47–93、463–500", "D:47–93、D:913–950"))

    rc = checker.main(["--check", "--spec", str(spec)])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_DRIFT
    assert "规范 G3 条 → 代码 D:913–950 行已不含该符号 _task_workspace_column" in out


def test_symbol_removed_from_file_is_reported(tmp_path, capsys):
    """符号整段消失（改名/删除）也必须报，而不是静默通过。"""
    spec = _copy_spec(tmp_path)
    # 先确认这份规范本身是干净的，否则下面的断言可能被无关漂移"顺便"满足
    assert checker.check(spec, gates=checker.PREFLIGHT_GATES).findings == []

    # 把 G4 的特征符号临时换成文件里不存在的名字，模拟「判据被改名/删除」
    original = checker.GATE_SYMBOLS
    checker.GATE_SYMBOLS = tuple(
        (gate, code, "_definitely_not_in_any_file") if gate == "G4" else (gate, code, symbol)
        for gate, code, symbol in original
    )
    try:
        rc = checker.main(["--check", "--spec", str(spec), "--gate", "G4"])
    finally:
        checker.GATE_SYMBOLS = original
    out = capsys.readouterr().out
    assert rc == checker.EXIT_DRIFT
    assert "规范 G4 条 → 代码 D:502–508 行已不含该符号 _definitely_not_in_any_file" in out


def test_missing_spec_file_is_unusable_exit_2(tmp_path, capsys):
    rc = checker.main(["--check", "--spec", str(tmp_path / "nope.md")])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_UNUSABLE
    assert "规范文件不存在" in out


def test_parse_citations_keeps_gate_attribution():
    """门表行的引用归属该门；正文散文里的引用 gate 为 None（不冒充门引用）。"""
    citations = checker.parse_citations(SPEC_PATH.read_text(encoding="utf-8"))
    assert citations, "规范里应当解析出引用"
    by_gate = {}
    for citation in citations:
        by_gate.setdefault(citation.gate, []).append(citation)
    assert {"G1", "G12"} <= set(by_gate)
    assert None in by_gate, "正文里的取证引用应当被解析出来（gate=None）"
    g3 = by_gate["G3"]
    assert (g3[0].code, g3[0].start, g3[0].end) == ("D", 47, 93)


def test_script_is_read_only(tmp_path):
    """脚本不得改工作区文件：跑一遍前后，规范与目标代码的字节完全一致。"""
    checked = checker.check(SPEC_PATH, gates=checker.PREFLIGHT_GATES)
    watched = [SPEC_PATH, Path(checked.files_checked["D"]), Path(checked.files_checked["B"])]
    before = {p: p.read_bytes() for p in watched}

    spec = _copy_spec(tmp_path)
    checker.main(["--check", "--spec", str(spec)])
    checker.main(["--check", "--spec", str(spec), "--all-gates"])

    after = {p: p.read_bytes() for p in watched}
    assert before == after


def test_all_gates_mode_also_runs():
    """--all-gates 覆盖全量引用时，返回值只允许 0/1（不因多查而崩）。"""
    rc = checker.main(["--check", "--all-gates"])
    assert rc in (checker.EXIT_OK, checker.EXIT_DRIFT)


def test_cli_without_check_prints_help(capsys):
    assert checker.main([]) == checker.EXIT_OK
    assert "只读核对" in capsys.readouterr().out


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
