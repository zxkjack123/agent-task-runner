#!/usr/bin/env python3
"""只读核对 `docs/atr-intake-spec.md` 里 `文件:行号` 引用是否仍指同一处代码。

规范把每个门的权威实现写成 `D:476` 这种形式（`D` 是 §0 证据索引表里的文件简称，
`476` 是该文件的真实行号，不是估算位置）。代码一改，这些行号就开始腐烂，规范
本身于是变成第二个误导源。本脚本把这个失效模式变成一条可执行的核验。

判据（fail-closed：不猜、不模糊匹配）：

1. **引用可解析**：简称必须在规范 §0 的表格里登记，且目标文件可读。
2. **行号在文件内**：`start >= 1`、`end >= start`、`end <= 文件行数`。
3. **符号仍在区间内**（覆盖 `GATE_SYMBOLS` 登记过的门引用）：门表「权威实现」
   一列给出的区间，必须仍含该门绑定的特征符号。代码插入/删除若干行而规范行号
   没跟着改时，区间整体位移，这一条就会报。

分工写在这里当反例：

- 只做区间校验抓不到「位移」——这是最常见的腐烂形态，也是本门存在的理由；
- 「这一行该有什么」无法从规范正文机器推导，只能在本文件里按门登记符号。规范
  行号是唯一真源（从规范里解析），符号表只记「谁应该在这个区间里」，不重复
  粘贴行号，否则同一事实存两处，改一处就静默失效。

默认只核对 README 摘要所覆盖的六道 preflight 硬门（§1 的 R1–R6 = G3–G8）。
`--all-gates` 才把 G1/G2/G9–G12 与正文散文里的取证引用一并算进来：`V:xxx`
这类引用随试点卡追加而移动，塞进默认门禁会让它天天报红，红久了就没人看。

不做的事（写清楚，免得被当成已覆盖）：句子里 `B:403、415–478` 这种**续写**
形态只继承前一个简称做区间校验，不参与符号配对；测试文件自身不做行号校验。

脚本全程只读：不写工作区、不改规范、不碰网络、不启常驻进程。

用法：

    python3 scripts/check_intake_spec_drift.py --check
    python3 scripts/check_intake_spec_drift.py --check --all-gates
    python3 scripts/check_intake_spec_drift.py --check --gate G7

退出码：0 = 一致，1 = 有漂移，2 = 输入不可用（规范/目标文件/简称缺失）。
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SPEC = REPO_ROOT / "docs" / "atr-intake-spec.md"

EXIT_OK = 0
EXIT_DRIFT = 1
EXIT_UNUSABLE = 2

# README「preflight 门」节摘要的就是这六道（规范 §1 的 R1–R6，判定顺序
# G3→G4→G5→G7→G8→G6）。默认只核对它们，原因见模块 docstring。
PREFLIGHT_GATES: tuple[str, ...] = ("G3", "G4", "G5", "G6", "G7", "G8")

# §0「证据索引与规范层级」里的文件身份表：`| D | [xxx](绝对路径)，说明 |`
_ALIAS_ROW_RE = re.compile(r"^\|\s*([DVBXRW])\s*\|\s*\[[^\]]*\]\((?P<path>[^)]+)\)")

# `B:3481–3514`（全角连字符）、`B:3481-3514`、单行 `B:403`，以及表格里的
# 续写形态 `、3574–3585`（沿用同一行前一个简称）。
_CITATION_RE = re.compile(
    r"(?:(?P<code>[DVBXRW]):(?P<start>\d+)(?:\s*[–-]\s*(?P<end>\d+))?)"
    r"|(?:、(?P<cstart>\d+)(?:\s*[–-]\s*(?P<cend>\d+))?)"
)

# 门表行：`| G3 workspace 声明（R1） | ... |`
_GATE_ROW_RE = re.compile(r"^\|\s*(?P<gate>G\d+)\s")

# 门引用应当含有的特征符号：(门 ID, 文件简称, 符号)。
#
# 顺序即配对依据：门表「权威实现」列里第 N 个该简称的引用，对应这里第 N 条。
# 取符号的标准是「与这门判据绑定的函数名/常量名」，且不要取 `return`、`)` 这类
# 到处都有的碎片——错位区间里它照样命中，那等于空转。
GATE_SYMBOLS: tuple[tuple[str, str, str], ...] = (
    ("G1", "B", "_AUTO_EXCLUSION_TAGS"),  # B:3481–3514 tags/负责人/notes 资格
    ("G1", "B", "_parse_tags"),  # B:3574–3585 tag 解析
    ("G2", "B", "_MAX_IN_SCOPE_PATTERN_LENGTH"),  # B:403 512 字符上限
    ("G2", "B", "validate_task_card_contract"),  # B:415–478 卡契约
    ("G2", "B", "enqueue_task: refusing"),  # B:3537–3546 入队即 fail-closed
    ("G3", "D", "_extract_repo_paths"),  # D:47–93 外部路径识别
    ("G3", "D", "_task_workspace_column"),  # D:463–500 workspace 列口径
    ("G4", "D", "_load_queue_card"),  # D:502–508 卡生成失败门
    ("G5", "D", "_load_queue_card"),  # D:504–510 in_scope 非空门
    ("G6", "D", "_ac_paths_outside_scope"),  # D:545–551 AC 路径越界门
    ("G6", "D", "_scope_covers"),  # D:590–688 路径覆盖判定
    ("G7", "D", "_r5_code_edit_targets"),  # D:191–319 代码改动目标判定
    ("G7", "D", "_r5_target_exists"),  # D:331–379 目标存在性
    ("G7", "D", "_r5_verification_blocked_message"),  # D:438–460 拒因文本
    ("G7", "D", "_r5_alt_verification_diagnose"),  # D:515–533 替代核验诊断
    ("G7", "D", "代码改动类任务的 in_scope 未包含 tests/"),  # D:447 真实拒因串
    ("G8", "D", "_wide_scope_patterns"),  # D:535–543 门本体
    ("G8", "D", "PM_DISPATCH_ROOT"),  # D:555–573 glob 展开预算
    ("G9", "D", "_resolve_project_dir"),  # D:911–964 仓根解析
    ("G9", "D", "_mark_workspace_precondition_failed"),  # D:719–725 前置失败
    ("G10", "D", "_find_workspace_conflict"),  # D:971–1033 互斥判定
    ("G10", "D", "blocked_workspace"),  # D:727–740 回 queued
    ("G11", "B", "ATR_MAX_CONCURRENT"),  # B:117 并发上限默认值
    ("G11", "D", "run_count"),  # D:713–717 选卡循环
    ("G12", "B", "task_uuid"),  # B:3548–3570 task_id 级单飞
)


@dataclass(frozen=True)
class Citation:
    """规范里的一处 `简称:起行–止行` 引用。"""

    gate: str | None
    code: str
    start: int
    end: int
    spec_line: int

    @property
    def label(self) -> str:
        return self.gate or "正文"

    @property
    def where(self) -> str:
        if self.end == self.start:
            return f"{self.code}:{self.start}"
        return f"{self.code}:{self.start}–{self.end}"


@dataclass(frozen=True)
class Finding:
    """一处漂移。`message()` 的首行是契约格式，其余行是定位提示。"""

    citation: Citation
    reason: str
    symbol: str | None = None
    detail: str = ""

    def message(self) -> str:
        head = f"规范 {self.citation.label} 条 → 代码 {self.citation.where} 行"
        if self.reason == "symbol":
            return f"{head}已不含该符号 {self.symbol}"
        if self.reason == "range":
            return f"{head}超出文件范围"
        if self.reason == "file":
            return f"{head}的文件不可读"
        return f"{head}无法核实"


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    citations: list[Citation] = field(default_factory=list)
    mapped: int = 0
    symbol_checked: int = 0
    files_checked: dict[str, str] = field(default_factory=dict)
    file_sizes: dict[str, int] = field(default_factory=dict)


def parse_aliases(spec_text: str) -> dict[str, str]:
    """从规范 §0 的证据索引表解析 `简称 → 路径`（保持规范里写的形态）。"""
    aliases: dict[str, str] = {}
    for line in spec_text.splitlines():
        m = _ALIAS_ROW_RE.match(line)
        if m:
            aliases[m.group(1)] = m.group("path").strip()
    return aliases


def parse_citations(spec_text: str) -> list[Citation]:
    """解析规范里全部引用；门表行标上门 ID，正文行 gate=None。

    续写形态（`B:403、415–478` 的 `415–478`）继承同一行前一个简称，这样它至少
    能做区间校验，不会被当成散落数字忽略掉。
    """
    out: list[Citation] = []
    for lineno, line in enumerate(spec_text.splitlines(), 1):
        gate = _GATE_ROW_RE.match(line)
        gate_id = gate.group("gate") if gate else None
        last_code: str | None = None
        for m in _CITATION_RE.finditer(line):
            code = m.group("code") or last_code
            if code is None:
                continue
            start = int(m.group("start") or m.group("cstart"))
            end = int(m.group("end") or m.group("cend") or start)
            last_code = code
            out.append(Citation(gate=gate_id, code=code, start=start, end=end, spec_line=lineno))
    return out


def _load_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _resolve_path(raw: str, spec_path: Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (spec_path.parent / p)


def check(spec_path: Path = DEFAULT_SPEC, *, gates: tuple[str, ...] | None = None) -> Report:
    """核对规范引用与代码实际。只读，不改任何文件。"""
    report = Report()
    spec_path = Path(spec_path)
    if not spec_path.is_file():
        report.errors.append(f"规范文件不存在：{spec_path}")
        return report
    spec_text = spec_path.read_text(encoding="utf-8")
    aliases = parse_aliases(spec_text)
    if not aliases:
        report.errors.append("规范 §0 证据索引表未解析到任何文件简称（D/B/V/X/R/W）")
        return report

    report.citations = [c for c in parse_citations(spec_text) if gates is None or c.gate in gates]

    cache: dict[str, list[str] | None] = {}
    for code, raw in aliases.items():
        target = _resolve_path(raw, spec_path)
        cache[code] = _load_lines(target) if target.is_file() else None
        if cache[code] is None:
            report.errors.append(f"简称 {code} 指向的文件不可读：{raw}")
        else:
            report.files_checked[code] = str(target)
            report.file_sizes[code] = len(cache[code] or [])

    for citation in report.citations:
        lines = cache.get(citation.code)
        if lines is None:
            report.findings.append(Finding(citation, "file"))
            continue
        if citation.start < 1 or citation.end < citation.start or citation.end > len(lines):
            report.findings.append(Finding(citation, "range", detail=f"该文件共 {len(lines)} 行"))
            continue
        report.mapped += 1

    # 按「门 → 该门该简称的第 N 个引用」配对符号，行号全部来自规范本身。
    by_gate: dict[str, list[Citation]] = {}
    for citation in report.citations:
        if citation.gate:
            by_gate.setdefault(citation.gate, []).append(citation)

    consumed: dict[tuple[str, str], int] = {}
    for gate, code, symbol in GATE_SYMBOLS:
        if gates is not None and gate not in gates:
            continue
        key = (gate, code)
        ordinal = consumed.get(key, 0)
        candidates = [c for c in by_gate.get(gate, []) if c.code == code]
        if ordinal >= len(candidates):
            report.errors.append(f"符号登记与规范不同步：{gate} 的 {code} 引用不足（第 {ordinal + 1} 条缺失）")
            continue
        citation = candidates[ordinal]
        consumed[key] = ordinal + 1
        lines = cache.get(code)
        if lines is None:
            continue
        span = lines[citation.start - 1 : citation.end] if citation.end <= len(lines) else []
        report.symbol_checked += 1
        if any(symbol in line for line in span):
            continue
        hits = [i + 1 for i, line in enumerate(lines) if symbol in line]
        if hits:
            detail = "该符号仅在 " + "、".join(f"{code}:{h}" for h in hits[:3]) + " 出现：代码位移后规范行号未同步"
        else:
            detail = "该符号在整个文件里都不存在：门的判据可能被改名或删除"
        report.findings.append(Finding(citation, "symbol", symbol=symbol, detail=detail))

    return report


def format_report(report: Report) -> str:
    """把核对结果渲染成给人看的多行文本（首行是汇总）。"""
    lines: list[str] = [f"错误：{e}" for e in report.errors]
    if report.findings:
        lines.append(
            f"规范引用漂移 {len(report.findings)} 处"
            f"（已核对门引用 {report.symbol_checked} 条、行号区间 {report.mapped} 条）："
        )
        for finding in report.findings:
            lines.append(f"  {finding.message()}")
            if finding.detail:
                lines.append(f"      {finding.detail}")
        lines.append("  → 以代码为准，逐条更新 docs/atr-intake-spec.md 的行号后再让 `--check` 归零。")
    else:
        sizes = "、".join(f"{code} {size} 行" for code, size in sorted(report.file_sizes.items()))
        lines.append(
            f"规范引用一致：门引用 {report.symbol_checked} 条、行号区间 {report.mapped} 条（{sizes}）。"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="只读核对 docs/atr-intake-spec.md 的 `文件:行号` 引用与代码是否一致"
    )
    parser.add_argument("--check", action="store_true", help="核对模式：一致 exit 0，漂移 exit 1")
    parser.add_argument("--spec", default=str(DEFAULT_SPEC), help="规范文件路径（默认 docs/atr-intake-spec.md）")
    parser.add_argument("--gate", action="append", default=None, help="只核对指定门（可重复，例如 --gate G7）")
    parser.add_argument(
        "--all-gates",
        action="store_true",
        help="核对规范里全部引用（含 G1/G2/G9–G12 与正文散文的取证引用），默认只核对六道 preflight 硬门",
    )
    args = parser.parse_args(argv)

    if not args.check:
        parser.print_help()
        return EXIT_OK

    if args.gate:
        gates: tuple[str, ...] | None = tuple(args.gate)
    elif args.all_gates:
        gates = None
    else:
        gates = PREFLIGHT_GATES

    report = check(Path(args.spec), gates=gates)
    print(format_report(report))
    if report.errors:
        return EXIT_UNUSABLE
    return EXIT_DRIFT if report.findings else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
