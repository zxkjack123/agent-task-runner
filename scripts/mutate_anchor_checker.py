#!/usr/bin/env python3
"""对 check_intake_spec_drift.py 做语义变异，验证测试是否真的抓得住缺陷。

用法：
    python3 scripts/mutate_anchor_checker.py            # 全部变异
    python3 scripts/mutate_anchor_checker.py --list      # 只列变异

判据（AGENTS.md 规则 22③）：新增门禁时须做 ≥3 个语义变异并逐条记 KILLED/
SURVIVED；幸存者只有两种合法处置——证明是等价变异，或补一条会杀死它的测试。
本脚本把「等价变异」显式列在 EQUIVALENT 里，未登记的幸存者一律判失败。

安全：变异体写到 scripts/_mut_anchor_checker_tmp.py（必须与检查器同目录，否则
检查器内部按相对路径解析规范文件会 rc=2，变异结果无意义），跑完立即删除；
临时把测试文件的 CHECKER 指向变异体，无论成败都会还原。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CHECKER = REPO / "scripts" / "check_intake_spec_drift.py"
MUTANT = REPO / "scripts" / "_mut_anchor_checker_tmp.py"
TESTFILE = REPO / "tests" / "test_anchor_semantics.py"
PYTEST = REPO / ".venv" / "bin" / "pytest"
CHECKER_LINE_COMMITTED = 'CHECKER = REPO / "scripts" / "check_intake_spec_drift.py"'
CHECKER_LINE_MUTANT = 'CHECKER = REPO / "scripts" / "_mut_anchor_checker_tmp.py"'

# (名称, 原文, 替换)
MUTATIONS: list[tuple[str, str, str]] = [
    (
        "M1 放松唯一性（len!=1 → len==0）",
        "        if len(hits) != 1:",
        "        if len(hits) == 0:",
    ),
    (
        "M2 有 id 时跳过 width 校验",
        "or citation.end - citation.start != anchor[\"width\"]):",
        "or (\"id\" not in anchor and citation.end - citation.start != anchor[\"width\"])):",
    ),
    (
        "M3 assign 退回任意缩进",
        'pattern = rf"^{re.escape(value)}\\s*(?::[^=]|=(?!=))"',
        'pattern = rf"^\\s*{re.escape(value)}\\s*="',
    ),
    (
        "M4 结构锚未命中时回退全命中",
        '        hits = _structural_hits(lines, anchor["id"])',
        '        hits = _structural_hits(lines, anchor["id"]) or [i + 1 for i, _ in enumerate(lines)]',
    ),
    (
        "M5 有 id 时跳过 offset 校验",
        '        if (hits[0] != citation.start + anchor["offset"]',
        '        if ("id" not in anchor and hits[0] != citation.start + anchor["offset"]',
    ),
    (
        "M6 未知 id 种类退化为第 1 行",
        "    else:\n        return []\n    return _pattern_hits(lines, pattern)",
        "    else:\n        return [1]\n    return _pattern_hits(lines, pattern)",
    ),
    (
        "M7 字面锚不再要求整行匹配",
        'hits = _pattern_hits(lines, "^" + re.escape(anchor["text"]) + "$")',
        'hits = _pattern_hits(lines, re.escape(anchor["text"]))',
    ),
]

# 已证明的等价变异：或运算符注入的全量列表必然使 len(hits) > 1，随即被 M1 的
# 唯一性判红，所以该分支不可达、行为不可能改变。证明写在 tests/ 的注释与
# commit message 里；此处只登记，不当作"待办"。
EQUIVALENT = {"M4 结构锚未命中时回退全命中"}


def _clear_pyc(module_path: Path) -> None:
    """Clear __pycache__/<mod>*.pyc for module_path to avoid stale bytecode reuse."""
    cache_dir = module_path.parent / "__pycache__"
    if not cache_dir.is_dir():
        return
    for stale in cache_dir.glob(f"{module_path.stem}*.pyc"):
        stale.unlink(missing_ok=True)


def _write_mutant(original: str, old: str, new: str) -> None:
    """Write mutant and clear its stale .pyc (same-second, equal-length rewrite hits old cache)."""
    MUTANT.write_text(original.replace(old, new, 1), encoding="utf-8")
    _clear_pyc(MUTANT)


def _restore(test_src: str) -> None:
    """Restore test file, remove mutant, and clear matching .pyc again."""
    TESTFILE.write_text(test_src, encoding="utf-8")
    MUTANT.unlink(missing_ok=True)
    _clear_pyc(MUTANT)


def _suite() -> int:
    proc = subprocess.run(
        [str(PYTEST), str(TESTFILE.relative_to(REPO)), "-q", "-p", "no:cacheprovider"],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    return proc.returncode


def _run_switch(original: str, mutations: list[tuple[str, str, str]]) -> int:
    """逐条应用变异，返回未处置的幸存者个数。"""
    failed = 0
    for name, old, new in mutations:
        if old not in original:
            print(f"{name:38s} SKIP（原文未匹配，检查器可能已改动）")
            failed += 1
            continue
        _write_mutant(original, old, new)
        test_src = TESTFILE.read_text(encoding="utf-8")
        TESTFILE.write_text(test_src.replace(CHECKER_LINE_COMMITTED, CHECKER_LINE_MUTANT), encoding="utf-8")
        try:
            got = _suite()
        finally:
            _restore(test_src)
        if got != 0:
            print(f"{name:38s} KILLED")
            continue
        if name in EQUIVALENT:
            print(f"{name:38s} SURVIVED（已登记为等价变异）")
            continue
        print(f"{name:38s} SURVIVED ← 未处置，需补测试或登记为等价")
        failed += 1
    return failed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="只列出变异，不执行")
    args = ap.parse_args()

    if args.list:
        for name, _, _ in MUTATIONS:
            print(name)
        return 0

    for needed in (CHECKER, TESTFILE, PYTEST):
        if not needed.exists():
            print(f"缺少 {needed}", file=sys.stderr)
            return 2
    if CHECKER_LINE_COMMITTED not in TESTFILE.read_text(encoding="utf-8"):
        print("测试文件里的 CHECKER 行已被改写，无法切换变异体", file=sys.stderr)
        return 2

    base = _suite()
    if base != 0:
        print(f"基线测试未通过（rc={base}），变异结果无意义", file=sys.stderr)
        return 2

    original = CHECKER.read_text(encoding="utf-8")
    survived = _run_switch(original, MUTATIONS)
    MUTANT.unlink(missing_ok=True)
    _clear_pyc(MUTANT)
    print(f"\n合计 {len(MUTATIONS)} 个变异，{len(MUTATIONS) - survived} 已处置。")
    return 0 if survived == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
