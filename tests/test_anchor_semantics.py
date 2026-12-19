"""锚点机制的语义自检：结构锚是否真的减噪，以及它有没有把门放松。

期望值由规格给定（下面每个用例名后的数字就是规格里写死的预期退出码），
**不由被测实现推出**，因此不构成镜像断言。

背景（PM #6255/#6311）：`docs/atr-intake-spec.md` 的散文锚点原先全部是整行字面
文本。代码行只要改了措辞（改个参数名、补个类型注解），锚点就红，但引用的行号其实
没错——这种假红多了，门就会被关掉。结构锚（`def:` / `class:` / `assign:`）把
"措辞"从判据里剔除，只留语法身份。代价是必须证明它没有顺手把"位置/唯一性"一起
放松，本文件管这一面。

14 个用例覆盖规格要求的全部情形：改签名假红/结构锚放行、插入行致引用失效仍红、
函数改名仍红、同名重复仍红、offset/width 写错仍红、函数体局部同名不干扰、同文本
子串不干扰、未知 id 种类不放行。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CHECKER = REPO / "scripts" / "check_intake_spec_drift.py"

GATE_ANCHOR = '{"id": "assign:_MAX_CONCURRENT", "offset": 0, "width": 0}'
LITERAL_ANCHOR = '{"text": "def _foo(a: int) -> int:", "offset": 0, "width": 1}'
SIG_RENAMED = "def _foo(value: int) -> int:"


def _target(
    signature: str = "def _foo(a: int) -> int:",
    gap_after_gate: int = 0,
    duplicate: bool = False,
    local_shadow: bool = False,
    substring_twin: bool = False,
) -> tuple[str, int, int]:
    """造一份最小目标文件，返回 (源码, 门锚点行号, def 行号)。

    第 3 行固定是 `_MAX_CONCURRENT = 4`，供门表引用挂 G11 锚点——
    检查器在"一条门引用都没核对到"时会以 rc=2 拒绝，视为解析退化。
    """
    pre = ["x1 = 1", "x2 = 2"]
    gate = ["_MAX_CONCURRENT = 4"]
    mid = [f"m{i} = {i}" for i in range(1, gap_after_gate + 1)]
    tail = [signature, "    return a"]
    if duplicate:
        tail += ["", signature, "    return a * 2"]
    if local_shadow:
        # 函数体内的同名局部赋值：模块级结构锚点不应被它干扰
        tail += ["", "def _g():", "    _MAX_CONCURRENT = 8", "    return _MAX_CONCURRENT"]
    if substring_twin:
        # 同一段文本作为**子串**出现在别处：整行匹配的锚点不该被它干扰
        tail += ["", 'note = "def _foo(a: int) -> int:"']
    lines = pre + gate + mid + tail
    return "\n".join(lines) + "\n", 3, 3 + len(mid) + 1


def _check(tmp_path: Path, **kw) -> int:
    signature = kw.get("signature", "def _foo(a: int) -> int:")
    source, gate_line, def_line = _target(
        signature,
        kw.get("gap_after_gate", 0),
        kw.get("duplicate", False),
        kw.get("local_shadow", False),
        kw.get("substring_twin", False),
    )
    target = tmp_path / "target.py"
    target.write_text(source, encoding="utf-8")

    cite_line = kw.get("cite_line", def_line)
    anchor = kw.get("anchor")
    if anchor is None:
        anchor = '{"id": "def:_foo", "offset": %d, "width": %d}' % (
            kw.get("offset", 0),
            kw.get("width", 1),
        )

    spec = tmp_path / "spec.md"
    spec.write_text(
        "| 简称 | 文件 |\n|---|---|\n"
        f"| B | [target.py]({target}) |\n\n"
        f"| G11 并发上限 | 判据 | B:{gate_line}<!-- anchor: {GATE_ANCHOR} --> | — |\n\n"
        f"正文见 B:{cite_line}–{cite_line + 1}<!-- anchor: {anchor} -->\n",
        encoding="utf-8",
    )
    # 散文锚点的位置/宽度漂移默认只告警；本文件的语义断言要求它仍阻断，
    # 故显式以 --strict-prose 运行检查器。
    proc = subprocess.run(
        [sys.executable, str(CHECKER), "--check", "--spec", str(spec), "--strict-prose"],
        capture_output=True,
        text=True,
    )
    return proc.returncode


# ── 门不误报：什么都没变时必须绿 ────────────────────────────────────────────


def test_literal_anchor_unchanged_is_green(tmp_path: Path) -> None:
    """规格预期：字面锚、未改签名 → 0。"""
    assert _check(tmp_path, anchor=LITERAL_ANCHOR) == 0


def test_structural_anchor_unchanged_is_green(tmp_path: Path) -> None:
    """规格预期：结构锚、未改签名 → 0。"""
    assert _check(tmp_path) == 0


# ── 减噪收益：只改措辞、行号不变时，字面锚假红而结构锚放行 ─────────────────


def test_literal_anchor_signature_change_is_false_red(tmp_path: Path) -> None:
    """规格预期：字面锚、只改签名 → 1（字面锚无法区分措辞与位置）。"""
    assert _check(tmp_path, signature=SIG_RENAMED, anchor=LITERAL_ANCHOR) == 1


def test_structural_anchor_signature_change_is_allowed(tmp_path: Path) -> None:
    """规格预期：结构锚、只改签名 → 0（结构锚不该因措辞变化而红）。"""
    assert _check(tmp_path, signature=SIG_RENAMED) == 0


# ── 不变松：引用真的失效时必须红 ────────────────────────────────────────────


def test_structural_anchor_insertion_without_reference_update_is_red(tmp_path: Path) -> None:
    """规格预期：结构锚、插入 5 行但引用没更新 → 1（位置仍须严格核对）。"""
    assert _check(tmp_path, gap_after_gate=5, cite_line=4) == 1


def test_literal_anchor_insertion_without_reference_update_is_red(tmp_path: Path) -> None:
    """规格预期：字面锚、插入 5 行但引用没更新 → 1。"""
    assert _check(tmp_path, gap_after_gate=5, cite_line=4, anchor=LITERAL_ANCHOR) == 1


def test_structural_anchor_function_renamed_is_red(tmp_path: Path) -> None:
    """规格预期：结构锚、函数被改名 → 1（语法身份消失）。"""
    assert _check(tmp_path, signature="def _bar(a: int) -> int:") == 1


def test_structural_anchor_duplicate_name_is_red(tmp_path: Path) -> None:
    """规格预期：结构锚、同名定义重复 → 1（唯一性仍是硬判据）。"""
    assert _check(tmp_path, duplicate=True) == 1


def test_structural_anchor_wrong_offset_is_red(tmp_path: Path) -> None:
    """规格预期：结构锚、offset 写错 → 1。"""
    assert _check(tmp_path, offset=2) == 1


def test_structural_anchor_wrong_width_is_red(tmp_path: Path) -> None:
    """规格预期：结构锚、width 写错 → 1。"""
    assert _check(tmp_path, width=3) == 1


# ── 模块级口径：局部同名变量不得让锚点变成非唯一 ────────────────────────────


def test_structural_anchor_local_shadow_does_not_interfere(tmp_path: Path) -> None:
    """规格预期：函数体有同名局部赋值 → 0（assign 只认模块级）。"""
    assert _check(tmp_path, local_shadow=True) == 0


def test_structural_anchor_signature_change_with_local_shadow_is_allowed(tmp_path: Path) -> None:
    """规格预期：改签名 + 局部同名 → 0。"""
    assert _check(tmp_path, signature=SIG_RENAMED, local_shadow=True) == 0


# ── 整行匹配：同文本作为子串出现在别处，不得让锚点变成非唯一 ────────────────


def test_literal_anchor_substring_twin_does_not_interfere(tmp_path: Path) -> None:
    """规格预期：字面锚、别处有同文本子串 → 0（锚点是整行匹配）。"""
    assert _check(tmp_path, anchor=LITERAL_ANCHOR, substring_twin=True) == 0


# ── 未知 ID 种类不得退化成"任意一行都算命中" ────────────────────────────────


def test_unknown_anchor_id_kind_is_not_green(tmp_path: Path) -> None:
    """规格预期：未知 id 种类、引用在第 1 行 → 1（不得放行）。"""
    assert (
        _check(
            tmp_path,
            anchor='{"id": "nosuch:foo", "offset": 0, "width": 1}',
            cite_line=1,
        )
        == 1
    )
