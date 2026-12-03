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
}

SYNTHETIC_GATES: tuple[str, ...] = ("G3", "G6", "G7")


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
        cites = "、".join(f"D:{start}–{end}" for start, end in spans[gate])
        rows.append(f"| {gate} 合成门 | 判据文字 | {cites} | 无统一拒因串 | 未核实（D:1–2） | 一步修法 |")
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
    patterns = {pattern for gate, code, pattern in checker.GATE_ANCHORS if gate in SYNTHETIC_GATES and code == "D"}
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
    assert "未核实（D:1–2）" in lines[target]
    lines[target] = lines[target].replace("未核实（D:1–2）", "未核实（D:9999–10001）", 1)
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


# ── 真实夹具：真规范 + 真代码（干净检出上跳过）──────────────────────────────


@_requires_real_fixtures
def test_real_spec_six_preflight_gates_are_consistent():
    """真规范 + 真代码：六道硬门引用一致，且核到的条数为正（不是空转）。"""
    report = checker.check(SPEC_PATH, gates=checker.PREFLIGHT_GATES)
    assert report.errors == []
    assert report.findings == []
    assert report.symbol_checked >= len(checker.PREFLIGHT_GATES)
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
