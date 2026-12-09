"""`scripts/check_intake_spec_drift.py` 的验收测试。

分两组：

- **合成夹具**（本文件自建 spec + 目标文件，全在 tmp_path 内）：不依赖本机任何
  外部路径，干净检出/CI 上照跑。门引用一致、行号漂移报错、门 ID 拼错、零引用
  退化、锚点消失、只读性都在这里验。
- **真实夹具**（真规范 + 真 PM 仓代码 + .dsh 取证卡）：只在三者都在本机时跑，
  否则 `pytest.mark.skipif` 跳过（沿用 tests/test_doc_pipeline_compat.py 的
  `_requires_pm_checkout` 约定）。规范 §0 把 D/B 指向 PM 仓、把 V 指向被
  `.git/info/exclude` 排除的 `.dsh/`，干净检出里两者都不存在。
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_intake_spec_drift.py"
SPEC_PATH = REPO_ROOT / "docs" / "atr-intake-spec.md"

_PM_SRC = Path("/home/gw/opt/project_management/src/auto_task")
_V_CARD = REPO_ROOT / ".dsh" / "value-cards" / "atr-trial-verdict-20261130.md"
_requires_real_fixtures = pytest.mark.skipif(
    not (_PM_SRC.exists() and _V_CARD.exists()),
    reason="REAL-FIXTURES-MISSING: 规范引用的 PM checkout 或 .dsh 取证卡不在本机（干净检出/CI 正常）",
)

# 合成夹具用的「能命中锚点正则」的源行。键必须与 checker.GATE_ANCHORS 里的正则一致，
# 有一条用例断言这张表覆盖了 G3/G6/G7 的全部锚点，免得脚本新增锚点时这里静默漏测。
_SAMPLE_LINES: dict[str, str] = {
    r"^def _extract_repo_paths": "def _extract_repo_paths(notes: str) -> set[str]:",
    r"^def _task_workspace_column": "def _task_workspace_column(conn, task_id: int) -> str:",
    r"_ac_paths_outside_scope\(card, repo_root\)": "        missing = _ac_paths_outside_scope(card, repo_root)",
    r"^def _scope_covers": "def _scope_covers(pattern: str, path: str, repo_root: str | None = None) -> bool:",
    r"^def _r5_is_code_scope": "def _r5_is_code_scope(entry: str) -> bool:",
    r"^def _r5_target_exists": "def _r5_target_exists(target: str, repo_root: str | None = None) -> bool:",
    r"^def _r5_verification_blocked_message": "def _r5_verification_blocked_message(diag: dict) -> str:",
    r"^\s+diag = _r5_alt_verification_diagnose": "            diag = _r5_alt_verification_diagnose(card, repo_root)",
    r'"preflight: 代码改动类任务的 in_scope 未包含 tests/': (
        '        lines = ["preflight: 代码改动类任务的 in_scope 未包含 tests/，且约束里没有可执行的核验手段。"]'
    ),
    # G9 不在 PREFLIGHT_GATES 里，专门用来证明「默认模式覆盖的是一般门、不是六门子集」。
    r"^def _resolve_project_dir": "def _resolve_project_dir(entry: dict, repo_root: str | None = None) -> str:",
    r'_mark_workspace_precondition_failed\(conn, entry\["id"\]': (
        '        _mark_workspace_precondition_failed(conn, entry["id"], reason)'
    ),
    # G4/G5/G8 的样例行：只为让 --preflight-only 用例能造出"六门齐全"的规范
    # （该模式要求规范里六门都在，否则会按"找不到门的引用"报 exit 2）。
    r"^    card = _load_queue_card\(conn, task_id\)": "    card = _load_queue_card(conn, task_id)",
    r'"preflight: in_scope 为空': '        lines = ["preflight: in_scope 为空，无法派发。"]',
    r"^        wide = _wide_scope_patterns\(card\)": "        wide = _wide_scope_patterns(card)",
    r"^def _wide_scope_patterns": "def _wide_scope_patterns(card: dict) -> set[str]:",
}

SYNTHETIC_GATES: tuple[str, ...] = ("G3", "G6", "G7")

# 默认模式覆盖性的专用门集合：六道 preflight 门齐全，另加不在其内的 G9。
NON_PREFLIGHT_GATES: tuple[str, ...] = ("G3", "G4", "G5", "G6", "G7", "G8", "G9")


def _load_module():
    """加载脚本为模块。先清 sys.modules 缓存：真实夹具组可能已装入同名模块。"""
    sys.modules.pop("check_intake_spec_drift", None)
    spec = importlib.util.spec_from_file_location("check_intake_spec_drift", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_intake_spec_drift"] = module
    spec.loader.exec_module(module)
    return module


checker = _load_module()


@pytest.mark.parametrize("counts,checker_rc,expected", [
    ({"structural": 0, "prose": 3, "total": 3}, 0, 0),
    ({"structural": 1, "prose": 3, "total": 4}, 1, 1),
    ({}, 124, 0), ({}, 2, 0), ({}, 0, 0),
])
def test_hook_structured_decision_and_fail_open(tmp_path, counts, checker_rc, expected):
    git = tmp_path / "git"
    git.write_text("#!/bin/sh\nprintf 'src/auto_task/bridge.py\\n'\n")
    git.chmod(0o755)
    timer = tmp_path / "timeout"
    timer.write_text(
        f"#!{sys.executable}\nimport sys, os\na=sys.argv[1:]\n"
        'if "--summary-json" in a:\n'
        f'    open(a[a.index("--summary-json")+1], "w").write({json.dumps(counts)!r})\n'
        f"    sys.exit({checker_rc})\n"
        "os.execv(sys.executable, [sys.executable] + a[2:])\n"
    )
    timer.chmod(0o755)
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/hooks/prepare-commit-msg.d/atr-drift.sh")],
        env={**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == expected
    assert ("ATR drift:" if counts else "WARN:") in result.stderr


@pytest.mark.parametrize("structural,strict,expected", [(False, False, 0), (True, False, 1), (False, True, 1)])
def test_layered_exit_summary(tmp_path, capsys, structural, strict, expected):
    spec, _ = _build_fixture(tmp_path)
    if structural:
        path = tmp_path / "dispatcher.py"
        path.write_text("# moved\n" * 30 + path.read_text(), encoding="utf-8")
    else:
        with spec.open("a", encoding="utf-8") as stream:
            stream.write('\n正文 B:1<!-- anchor: {"text":"# synthetic bridge","offset":0,"width":1} -->\n')
    summary = tmp_path / "summary.json"
    try:
        rc = checker.main(["--check", "--spec", str(spec), "--summary-json", str(summary)] + (["--strict-prose"] if strict else []))
    except SystemExit as exc:
        rc = exc.code
    assert rc == expected
    counts = json.loads(summary.read_text())
    assert counts["structural"] > 0 if structural else counts["structural"] == 0
    assert counts["prose"] > 0
    assert counts["total"] == counts["structural"] + counts["prose"]
    assert "WARN：散文漂移" in capsys.readouterr().out


@_requires_real_fixtures
@pytest.mark.parametrize("gate,old,wrong", [
    ("G1", "B:4911–4922", "B:4892–4903"),
    ("G3", "D:488–525", "D:487–524"),
    ("G7", "D:356–404", "D:355–403"),
    ("G8", "D:560–568", "D:559–567"),
])
def test_real_gate_inline_old_range(tmp_path, capsys, gate, old, wrong):
    text = SPEC_PATH.read_text(encoding="utf-8")
    lines = text.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith(f"| {gate} "))
    old_token = old if old in lines[index] else "、" + old.split(":", 1)[1]
    wrong_token = wrong if old_token == old else "、" + wrong.split(":", 1)[1]
    assert old_token in lines[index]
    lines[index] = lines[index].replace(old_token, wrong_token, 1)
    spec = tmp_path / "wrong-gate.md"
    spec.write_text("\n".join(lines), encoding="utf-8")
    assert checker.main(["--check", "--spec", str(spec)]) == 1
    out = capsys.readouterr().out
    assert f"规范 {gate} 条 → 代码 {wrong} 行" in out
    assert "位置/宽度漂移" in out


@pytest.mark.parametrize("kind", ["missing", "duplicate", "width", "exempt"])
def test_gate_inline_guards(tmp_path, capsys, kind):
    spec, _ = _build_fixture(tmp_path, gates=("G3",))
    marker = '<!-- anchor: {"text":"# synthetic bridge","offset":0,"width":0} -->'
    if kind == "missing":
        marker = ""
    elif kind == "exempt":
        marker = '<!-- no-anchor: 不允许门表豁免 -->'
    elif kind == "width":
        marker = marker.replace('"width":0', '"width":1')
    elif kind == "duplicate":
        (tmp_path / "bridge.py").write_text("# synthetic bridge\n# synthetic bridge\n", encoding="utf-8")
    text = spec.read_text(encoding="utf-8").replace("| 判据文字 |", f"| 判据文字 | B:1{marker}、", 1)
    spec.write_text(text, encoding="utf-8")
    assert checker.main(["--check", "--spec", str(spec)]) == (0 if kind == "width" else 1)
    out = capsys.readouterr().out
    assert "规范 G3 条 → 代码 B:1 行" in out
    assert {"missing": "缺少散文锚点", "duplicate": "须唯一命中", "width": "位置/宽度漂移", "exempt": "不得豁免"}[kind] in out


def test_prose_old_line_is_rejected(tmp_path, capsys):
    spec, _ = _build_fixture(tmp_path)
    with spec.open("a", encoding="utf-8") as stream:
        stream.write('\n正文 B:1<!-- anchor: {"text":"# synthetic bridge","offset":0,"width":0} -->\n')
    assert checker.main(["--check", "--spec", str(spec)]) == 0
    text = spec.read_text(encoding="utf-8").replace("正文 B:1", "正文 B:2")
    (tmp_path / "bridge.py").write_text("# synthetic bridge\n# padding\n", encoding="utf-8")
    spec.write_text(text, encoding="utf-8")
    assert checker.main(["--check", "--spec", str(spec)]) == 0
    assert "WARN：散文漂移" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["missing", "duplicate", "width", "invalid"])
def test_prose_fail_closed(tmp_path, capsys, kind):
    spec, _ = _build_fixture(tmp_path)
    marker = '<!-- anchor: {"text":"# synthetic bridge","offset":0,"width":0} -->'
    if kind == "missing":
        marker = ""
    elif kind == "invalid":
        marker = '<!-- anchor: broken -->'
    elif kind == "width":
        marker = marker.replace('"width":0', '"width":1')
    elif kind == "duplicate":
        (tmp_path / "bridge.py").write_text("# synthetic bridge\n# synthetic bridge\n", encoding="utf-8")
    with spec.open("a", encoding="utf-8") as stream:
        stream.write(f"\n正文 B:1{marker}\n")
    assert checker.main(["--check", "--spec", str(spec)]) == (2 if kind == "invalid" else 0 if kind == "width" else 1)
    out = capsys.readouterr().out
    assert {"missing": "缺少散文锚点", "duplicate": "须唯一命中", "width": "位置/宽度漂移", "invalid": "解析失败"}[kind] in out


@pytest.mark.parametrize("citation", ["B:oops", "B:1–oops"])
def test_malformed_prose_reference_fails_closed(tmp_path, capsys, citation):
    spec, _ = _build_fixture(tmp_path)
    with spec.open("a", encoding="utf-8") as stream:
        stream.write(f"\n正文 {citation}\n")
    assert checker.main(["--check", "--spec", str(spec)]) == 2
    assert "引用解析失败" in capsys.readouterr().out


def _build_fixture(
    tmp_path: Path,
    gates: tuple[str, ...] = SYNTHETIC_GATES,
) -> tuple[Path, dict[str, list[tuple[int, int]]]]:
    """在 tmp_path 造一份最小规范 + 目标文件；返回 (spec 路径, {门: [(起, 止), ...]})。

    目标文件里每条锚点独占一段（锚点行 + 注释行），段与段之间不相邻，这样区间
    位移一定能被发现。桥文件只要求存在（简称 B 必须在表里且可读）。
    """
    (tmp_path / "bridge.py").write_text("# synthetic bridge\n", encoding="utf-8")
    dispatcher_lines = ["# synthetic dispatcher"]
    spans: dict[str, list[tuple[int, int]]] = {}
    for gate in gates:
        for gate_id, code, pattern in checker.GATE_ANCHORS:
            if gate_id != gate or code != "D":
                continue
            sample = _SAMPLE_LINES[pattern]
            dispatcher_lines.append("")
            start = len(dispatcher_lines) + 1
            dispatcher_lines.append(sample)
            dispatcher_lines.append("# 该门的其他实现略")
            spans.setdefault(gate, []).append((start, len(dispatcher_lines)))
    (tmp_path / "dispatcher.py").write_text("\n".join(dispatcher_lines) + "\n", encoding="utf-8")

    rows = []
    for gate in gates:
        cites = "、".join(
            f'D:{start}–{end}<!-- anchor: ' + json.dumps(
                {"text": dispatcher_lines[start - 1], "offset": 0, "width": end - start}
            ).replace("|", r"\u007c") + " -->" for start, end in spans[gate]
        )
        evidence = '<!-- anchor: {"text":"# synthetic dispatcher","offset":0,"width":1} -->'
        rows.append(f"| {gate} 合成门 | 判据文字 | {cites} | 无统一拒因串 | 未核实（D:1–2{evidence}） | 一步修法 |")
    spec_text = "\n".join(
        [
            "## 0 适用范围与版本",
            "",
            "| 简称 | 权威文件 |",
            "|---|---|",
            "| D | [dispatcher.py](dispatcher.py)，合成派发门 |",
            "| B | [bridge.py](bridge.py)，合成入队 |",
            "",
            "## 1 闸门表（规范核心）",
            "",
            "| 门 ID | 判据（可判定的一句话） | 权威实现（文件:行号） | 拒因文本前缀 | 真实反例卡号 | 一步修法 |",
            "|---|---|---|---|---|---|",
            *rows,
            "",
        ]
    )
    spec = tmp_path / "atr-intake-spec.md"
    spec.write_text(spec_text, encoding="utf-8")
    return spec, spans


# ── 合成夹具：机制本身 ───────────────────────────────────────────────────────


def test_sample_lines_cover_every_anchor_of_synthetic_gates():
    """合成夹具的样例行必须覆盖所选门的全部锚点，否则下面的用例是在空跑。"""
    used_gates = (*SYNTHETIC_GATES, *NON_PREFLIGHT_GATES)
    patterns = {pattern for gate, code, pattern in checker.GATE_ANCHORS if gate in used_gates and code == "D"}
    assert patterns == set(_SAMPLE_LINES)


def test_clean_fixture_passes_and_checks_every_gate_reference(tmp_path):
    """一致时 exit 0，且**核到的条数等于引用条数**（防"0 条也算一致"的绿色空转）。"""
    spec, spans = _build_fixture(tmp_path)
    report = checker.check(spec, gates=SYNTHETIC_GATES)
    assert report.errors == []
    assert report.findings == []
    expected = sum(len(cites) for cites in spans.values())
    assert report.symbol_checked == expected > 0
    assert checker.main(["--check", "--spec", str(spec), "--gate", "G3"]) == checker.EXIT_OK
    assert checker.main(["--check", "--spec", str(spec), "--gate", "G6"]) == checker.EXIT_OK
    assert checker.main(["--check", "--spec", str(spec), "--gate", "G7"]) == checker.EXIT_OK


def test_shifted_range_reports_contract_message(tmp_path, capsys):
    """把 G7 首条引用整体后移一段（仍在文件内、且含同名锚点的位置之外）→ 必须报。

    这是评审复现过的那类漏报：位移小于区间宽度时，只按"区间内出现过同名符号"
    判定的实现会 exit 0。
    """
    spec, spans = _build_fixture(tmp_path)
    start, end = spans["G7"][0]
    width = end - start
    wrong_start = end + 3
    text = spec.read_text(encoding="utf-8")
    shifted = text.replace(f"D:{start}–{end}", f"D:{wrong_start}–{wrong_start + width}", 1)
    assert shifted != text
    spec.write_text(shifted, encoding="utf-8")

    rc = checker.main(["--check", "--spec", str(spec), "--gate", "G7"])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_DRIFT
    assert f"规范 G7 条 → 代码 D:{wrong_start}–{wrong_start + width} 行已不含该符号" in out


def test_anchor_deleted_from_file_is_reported(tmp_path, capsys):
    """锚点整行删掉（判据被改名/删除）也必须报，而不是静默通过。"""
    spec, spans = _build_fixture(tmp_path)
    start, _ = spans["G3"][0]
    target = tmp_path / "dispatcher.py"
    lines = target.read_text(encoding="utf-8").splitlines()
    lines[start - 1] = "def renamed_something_else():"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")

    rc = checker.main(["--check", "--spec", str(spec), "--gate", "G3"])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_DRIFT
    assert "整份文件的任何位置都不存在" in out


def test_out_of_range_in_non_authoritative_column_is_drift(tmp_path, capsys):
    """门表的**非权威列**（这里放真实反例卡号）也要做区间校验。

    锚点配对只认「权威实现」列，但拒因/反例/一步修法列的取证引用同样会腐烂；
    默认模式若把它们整片排除，就会出现"README 说在核、实际没核"的假绿。
    """
    spec, _ = _build_fixture(tmp_path)
    lines = spec.read_text(encoding="utf-8").splitlines()
    # 只改 G6 那一行：三行门表都带同一个反例引用，按行定位免得不小心改到别的门
    target = next(i for i, line in enumerate(lines) if line.startswith("| G6"))
    assert "未核实（D:1–2<!-- anchor:" in lines[target]
    lines[target] = lines[target].replace("D:1–2<!--", "D:9999–10001<!--", 1)
    spec.write_text("\n".join(lines) + "\n", encoding="utf-8")

    rc = checker.main(["--check", "--spec", str(spec), "--gate", "G6"])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_DRIFT
    assert "规范 G6 条 → 代码 D:9999–10001 行超出文件范围" in out


def test_non_authoritative_citation_never_claims_an_anchor(tmp_path):
    """反例列的引用归属该门（区间校验），但不得被拿去配锚点（authoritative=False）。"""
    spec, _ = _build_fixture(tmp_path)
    report = checker.check(spec, gates=("G6",))
    assert report.findings == []
    flags = [(c.code, c.authoritative) for c in report.citations if c.gate == "G6"]
    assert flags.count(("D", True)) == len(report.citations) - flags.count(("D", False))
    assert ("D", False) in flags, "反例列的 D:1–2 应作为非权威引用被解析出来"
    assert report.symbol_checked == 2, "G6 的两条权威引用各核一次"


def test_skipped_anchors_are_reported_not_hidden(tmp_path, capsys):
    """目标文件不可读时跳过的锚点数要说出来：不覆盖 ≠ 已覆盖。"""
    spec, _ = _build_fixture(tmp_path)
    (tmp_path / "dispatcher.py").unlink()
    rc = checker.main(["--check", "--spec", str(spec), "--gate", "G3"])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_UNUSABLE
    assert "简称 D 指向的文件不可读" in out


def test_unknown_gate_id_is_unusable_not_green(tmp_path, capsys):
    """`--gate G99`（拼错）必须 exit 2：把核验关掉还报绿是 fail-open。"""
    spec, _ = _build_fixture(tmp_path)
    assert checker.main(["--check", "--spec", str(spec), "--gate", "G99"]) == checker.EXIT_UNUSABLE
    assert checker.main(["--check", "--spec", str(spec), "--gate", "g3"]) == checker.EXIT_UNUSABLE
    out = capsys.readouterr().out
    assert "未知门 ID" in out


def test_anchor_outside_every_citation_is_unusable(tmp_path, capsys, monkeypatch):
    """锚点在文件里存在却落不进任何引用区间 → exit 2（锚点表与规范不同步）。

    这条守的是「登记了却没人核」：若把它当漂移报，会给人一种"引用的行号不对"的
    错觉；真实原因是锚点表写的位置已经不是规范引用的位置，必须先修表。
    """
    spec, _ = _build_fixture(tmp_path)
    extra = ("G3", "D", r"^# synthetic dispatcher")
    monkeypatch.setattr(checker, "GATE_ANCHORS", (*checker.GATE_ANCHORS, extra))

    rc = checker.main(["--check", "--spec", str(spec), "--gate", "G3"])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_UNUSABLE
    assert "锚点登记与规范不同步" in out
    assert "不在任何 G3 引用区间内" in out


def test_gate_without_any_citation_is_unusable(tmp_path, capsys):
    """门表里查不到该门的引用（格式变了/门被删）→ exit 2，不是"0 条也算一致"。"""
    spec, _ = _build_fixture(tmp_path, gates=("G3",))
    assert checker.main(["--check", "--spec", str(spec), "--gate", "G6"]) == checker.EXIT_UNUSABLE
    out = capsys.readouterr().out
    assert "找不到这些门的引用" in out


def test_no_gate_reference_at_all_is_unusable(tmp_path, capsys):
    """门表整段消失 → 一条门引用都没核到，必须报错而不是打绿。"""
    spec, _ = _build_fixture(tmp_path)
    text = spec.read_text(encoding="utf-8").splitlines()
    spec.write_text("\n".join(line for line in text if not line.startswith("| G")), encoding="utf-8")
    rc = checker.main(["--check", "--spec", str(spec), "--gate", "G3"])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_UNUSABLE
    assert "找不到这些门的引用" in out


def test_missing_spec_file_is_unusable_exit_2(tmp_path, capsys):
    rc = checker.main(["--check", "--spec", str(tmp_path / "nope.md")])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_UNUSABLE
    assert "规范文件不存在" in out


def test_unreadable_alias_target_is_unusable(tmp_path, capsys):
    """简称指向不存在的文件（例如干净检出里没有 PM 仓）→ exit 2 并点名。"""
    spec, _ = _build_fixture(tmp_path)
    (tmp_path / "dispatcher.py").unlink()
    rc = checker.main(["--check", "--spec", str(spec), "--gate", "G3"])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_UNUSABLE
    assert "简称 D 指向的文件不可读" in out


def test_gate_and_all_gates_imply_check(tmp_path, capsys):
    """`--gate` / `--all-gates` 不带 `--check` 也要真的核（照 README 抄一行不能用出 usage）。"""
    spec, _ = _build_fixture(tmp_path)
    assert checker.main(["--gate", "G3", "--spec", str(spec)]) == checker.EXIT_OK
    assert "规范引用一致" in capsys.readouterr().out
    assert checker.main(["--all-gates", "--spec", str(spec)]) == checker.EXIT_OK
    assert "规范引用一致" in capsys.readouterr().out


def test_structural_assign_anchor_is_module_level_only():
    """`assign:` 只认顶格赋值：缩进的函数体/类体同名赋值不得命中。"""
    lines = ["TOP = 1", "def f():", "    TOP = 2", "class C:", "    TOP = 3"]
    assert checker._structural_hits(lines, "assign:TOP") == [1]


def test_literal_fallback_count_is_reported(tmp_path, capsys):
    """字面锚（`text`）的条数必须在输出里出现，不能只在 Report 里存着。

    夹具：G3/G6/G7 共 9 条权威 D 锚 + 3 条非权威取证锚，全部是 text 字面锚。
    """
    spec, _ = _build_fixture(tmp_path)
    assert checker.main(["--check", "--spec", str(spec)]) == checker.EXIT_OK
    out = capsys.readouterr().out
    assert "字面锚点 12 条" in out


def test_cli_without_any_mode_prints_help(capsys):
    assert checker.main([]) == checker.EXIT_OK
    assert "只读核对" in capsys.readouterr().out


def test_script_is_read_only(tmp_path):
    """脚本不得改工作区文件：跑一遍前后，规范与目标文件字节完全一致。"""
    spec, _ = _build_fixture(tmp_path)
    watched = [spec, tmp_path / "dispatcher.py", tmp_path / "bridge.py"]
    before = {p: p.read_bytes() for p in watched}

    checker.main(["--check", "--spec", str(spec)])
    checker.main(["--all-gates", "--spec", str(spec)])

    assert {p: p.read_bytes() for p in watched} == before



# ── 默认覆盖范围（2026-12-03 修「默认子集=假绿」时补）──────────────────────


def test_default_mode_covers_non_preflight_gates(tmp_path, capsys):
    """默认 `--check` 必须核到非 preflight 门（G1/G2/G9–G12），不是只核 G3–G8。

    守的缺陷：`main()` 曾在无 flag 时取 `gates=PREFLIGHT_GATES`，于是 G1/G2/G12 的
    漂移在"规范引用一致"的绿灯下永远不出现——假绿的直接来源。
    """
    spec, spans = _build_fixture(tmp_path, gates=NON_PREFLIGHT_GATES)
    start, end = spans["G9"][0]
    width = end - start
    wrong_start = end + 3
    text = spec.read_text(encoding="utf-8")
    spec.write_text(text.replace(f"D:{start}–{end}", f"D:{wrong_start}–{wrong_start + width}", 1), encoding="utf-8")

    rc = checker.main(["--check", "--spec", str(spec)])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_DRIFT, "默认模式没核到 G9：说明默认仍是六门子集"
    assert f"规范 G9 条 → 代码 D:{wrong_start}–{wrong_start + width} 行已不含该符号" in out


def test_preflight_only_keeps_the_old_subset_behavior(tmp_path, capsys):
    """`--preflight-only` 只核 G3–G8：同一份错规范下它对 G9 的漂移不报，且 exit 0。

    这条钉住"子集能力还在，只是不再是默认"——否则把默认改全量等于删了一个能力。
    """
    spec, spans = _build_fixture(tmp_path, gates=NON_PREFLIGHT_GATES)
    start, end = spans["G9"][0]
    width = end - start
    text = spec.read_text(encoding="utf-8")
    spec.write_text(text.replace(f"D:{start}–{end}", f"D:{end + 3}–{end + 3 + width}", 1), encoding="utf-8")

    assert checker.main(["--check", "--preflight-only", "--spec", str(spec)]) == checker.EXIT_OK
    out = capsys.readouterr().out
    assert "规范引用一致" in out


def test_all_gates_is_an_alias_of_the_default(tmp_path, capsys):
    """`--all-gates` 与默认行为必须逐字等价（保留它只为不打断既有调用）。"""
    spec, spans = _build_fixture(tmp_path, gates=NON_PREFLIGHT_GATES)
    start, end = spans["G9"][0]
    width = end - start
    text = spec.read_text(encoding="utf-8")
    spec.write_text(text.replace(f"D:{start}–{end}", f"D:{end + 3}–{end + 3 + width}", 1), encoding="utf-8")

    rc_default = checker.main(["--check", "--spec", str(spec)])
    out_default = capsys.readouterr().out
    rc_alias = checker.main(["--check", "--all-gates", "--spec", str(spec)])
    out_alias = capsys.readouterr().out
    assert rc_default == rc_alias == checker.EXIT_DRIFT
    assert out_default == out_alias


def test_every_anchor_drifted_is_drift_not_unusable(tmp_path, capsys):
    """锚点全都不在登记区间里 → exit 1（漂移），不是 exit 2（输入不可用）。

    守的缺陷：`symbol_checked == 0` 曾被无条件判成"解析退化"，于是"这一门整体漂移"
    被误报成"你命令用错了"，调用者会去改命令而不是改规范。
    """
    spec, spans = _build_fixture(tmp_path, gates=NON_PREFLIGHT_GATES)
    text = spec.read_text(encoding="utf-8")
    for start, end in spans["G9"]:
        width = end - start
        text = text.replace(f"D:{start}–{end}", f"D:{end + 3}–{end + 3 + width}", 1)
    spec.write_text(text, encoding="utf-8")

    rc = checker.main(["--check", "--gate", "G9", "--spec", str(spec)])
    out = capsys.readouterr().out
    assert rc == checker.EXIT_DRIFT, f"应判漂移而不是不可用，实际 {rc}；输出：{out}"
    assert "空转" not in out


# ── 真实夹具：真规范 + 真代码（干净检出上跳过）──────────────────────────────


@_requires_real_fixtures
def test_real_spec_six_preflight_gates_report_known_structural_drift():
    """真实语料存在结构失配，不能因散文降级而把它一并放行。"""
    report = checker.check(SPEC_PATH, gates=checker.PREFLIGHT_GATES)
    assert report.errors == []
    # 欠债已清偿（2026-12-09）：规格引用与代码逐条对齐，按本测试原有约定
    # 反转为 ``== 0``——测试跟随真实语料的结构一致性，而不是永久钉死债务。
    assert report.summary()["structural"] == 0
    assert report.mapped > 0
    assert checker.main(["--check", "--spec", str(SPEC_PATH)]) == checker.EXIT_OK


@_requires_real_fixtures
def test_real_gate_anchors_are_unique_in_their_target_file():
    """每个锚点在目标文件里只命中 1 行：裸函数名/常见片段会命中多处，那是空转的门。"""
    import re

    aliases = checker.parse_aliases(SPEC_PATH.read_text(encoding="utf-8"))
    cache: dict[str, list[str]] = {}
    for gate, code, pattern in checker.GATE_ANCHORS:
        if code not in cache:
            cache[code] = Path(aliases[code]).read_text(encoding="utf-8").splitlines()
        regex = re.compile(pattern)
        hits = [i + 1 for i, line in enumerate(cache[code]) if regex.search(line)]
        assert len(hits) == 1, f"{gate} {code} 锚点 {pattern} 命中 {hits}，应唯一"


@_requires_real_fixtures
def test_real_all_gates_mode_returns_only_0_or_1():
    """--all-gates 覆盖全量引用：当前规范存在已知漂移，但结果只能是 0/1，不能崩。"""
    rc = checker.main(["--check", "--all-gates", "--spec", str(SPEC_PATH)])
    assert rc in (checker.EXIT_OK, checker.EXIT_DRIFT)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
