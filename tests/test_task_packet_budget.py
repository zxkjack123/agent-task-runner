"""任务包体积预算测试 (2026-11-26, T-5894 实测).

故障现场: 一张卡把 7496 个文件当 target_files, 逐文件抽函数索引得到 89591 条
符号, task_packet.json 长到 6.3 MB, 越过 5 MB 上限 ->
Error: config error: task_packet.json exceeds maximum size, worker 根本没起来.

断言的是上限存在且生效, 不是"刚好某个数" -- 上限值可变, 但"必须有界"是判据.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from loop_kit import _core


@pytest.fixture()
def fake_repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    files = []
    for i in range(600):
        rel = f"pkg/mod_{i:03d}.py"
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        # 每个文件 10 个"函数", 索引文本由 monkeypatch 提供, 避免真跑解析
        target.write_text("\n".join(f"def f_{i}_{j}():" for j in range(10)) + "\n", encoding="utf-8")
        files.append(rel)
    monkeypatch.setattr(_core, "ROOT", tmp_path, raising=False)
    monkeypatch.setattr(
        _core,
        "_function_index",
        lambda path: "\n".join(f"- L{j}: def f_{j}():" for j in range(10)) if path.exists() else "- <none>",
        raising=False,
    )
    return tmp_path, files


def test_symbol_and_file_budget_caps_packet_size(fake_repo):
    _repo, files = fake_repo
    card = {"in_scope": files[:600], "constraints": [], "acceptance_criteria": []}
    packet = _core._build_task_packet(card, 1)
    symbols = packet["target_symbols"]
    targets = packet["target_files"]
    assert len(targets) <= 401, "target_files 必须有界 (末项是省略说明)"
    assert len(symbols) <= 1201, "target_symbols 必须有界 (末项是省略说明)"
    assert any("符号预算" in x for x in symbols), "预算触发时必须显式标注, 不能静默截断"
    assert any("未展开" in t for t in targets), "文件预算触发时必须标注省略数"


def test_symbol_budget_alone_is_enforced(tmp_path, monkeypatch):
    """文件数在预算内, 单文件符号很多 -> 仍必须被符号预算截住.

    隔离变量: 只测符号上限, 否则文件预算会先把问题遮住 (变异 M1 曾因此幸存).
    """
    (tmp_path / ".git").mkdir()
    (tmp_path / "big.py").write_text("def f():\n", encoding="utf-8")
    monkeypatch.setattr(_core, "ROOT", tmp_path, raising=False)
    monkeypatch.setattr(
        _core,
        "_function_index",
        lambda path: "\n".join(f"- L{j}: def f_{j}():" for j in range(5000)),
        raising=False,
    )
    packet = _core._build_task_packet({"in_scope": ["big.py"], "constraints": [], "acceptance_criteria": []}, 1)
    assert len(packet["target_symbols"]) <= 1201
    assert any("符号预算" in x for x in packet["target_symbols"])


def test_small_scope_is_not_truncated(fake_repo):
    _repo, files = fake_repo
    card = {"in_scope": files[:3], "constraints": [], "acceptance_criteria": []}
    packet = _core._build_task_packet(card, 1)
    assert not any("预算" in s for s in packet["target_symbols"])
    assert not any("未展开" in t for t in packet["target_files"])


def test_exact_symbol_budget_does_not_claim_omission(tmp_path, monkeypatch):
    """恰好 1200 条符号 = 没有省略, 不许谎报"其余省略".

    2026-11-26 独立 review 的 B3: 原实现用 `>=` 判断, 恰好够上限时也会追加
    "符号预算已满, 其余省略", 等于向 worker 谎报信息缺失. 这里钉住"真截断才标注".
    """
    (tmp_path / ".git").mkdir()
    (tmp_path / "exact.py").write_text("x=1\n", encoding="utf-8")
    monkeypatch.setattr(_core, "ROOT", tmp_path, raising=False)
    monkeypatch.setattr(
        _core,
        "_function_index",
        lambda path: "\n".join(f"- L{j}: def f_{j}():" for j in range(1200)),
        raising=False,
    )
    packet = _core._build_task_packet({"in_scope": ["exact.py"], "constraints": [], "acceptance_criteria": []}, 1)
    symbols = packet["target_symbols"]
    assert len(symbols) == 1200, f"恰好 1200 条不该多出标注行, 实际 {len(symbols)}"
    assert not any("省略" in x for x in symbols), "恰好够预算时不许声称省略"


def test_one_over_symbol_budget_reports_exact_omission(tmp_path, monkeypatch):
    """1201 条 = 真截断, 必须标注 (边界另一侧)."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "over.py").write_text("x=1\n", encoding="utf-8")
    monkeypatch.setattr(_core, "ROOT", tmp_path, raising=False)
    monkeypatch.setattr(
        _core,
        "_function_index",
        lambda path: "\n".join(f"- L{j}: def f_{j}():" for j in range(1201)),
        raising=False,
    )
    packet = _core._build_task_packet({"in_scope": ["over.py"], "constraints": [], "acceptance_criteria": []}, 1)
    symbols = packet["target_symbols"]
    assert len(symbols) == 1201, "1200 条符号 + 1 行标注"
    assert any("省略" in x for x in symbols)


def test_file_budget_omission_count_is_accurate(tmp_path, monkeypatch):
    """省略数必须是真实差值, 不能写死.

    2026-11-26 独立 review 的 M6: 原测试只查"未展开"字样存在, 从不校验数字,
    把计数写死成任意值也能通过.
    """
    (tmp_path / ".git").mkdir()
    files = []
    for i in range(450):
        rel = f"pkg/m{i:03d}.py"
        (tmp_path / "pkg").mkdir(exist_ok=True)
        (tmp_path / rel).write_text("x=1\n", encoding="utf-8")
        files.append(rel)
    monkeypatch.setattr(_core, "ROOT", tmp_path, raising=False)
    monkeypatch.setattr(_core, "_function_index", lambda path: "- L1: def f():", raising=False)
    packet = _core._build_task_packet({"in_scope": files, "constraints": [], "acceptance_criteria": []}, 1)
    tail = packet["target_files"][-1]
    assert "50" in tail, f"450 个文件 - 400 预算 = 50, 标注应含 50: {tail}"


# 字节兜底 (2026-11-26 R1): 条数预算管不住体积. 1200 条各 8 KB 的符号索引
# 约 9.6 MB, 仍会撞 5 MB 上限 -> worker 起不来. 这里造那个极端场景.
_LONG_SYMBOL_LINE = "- L1: def f():" + "x" * 8000


def _long_index(_path):
    return "\n".join(_LONG_SYMBOL_LINE for _ in range(1200))


def test_long_symbol_lines_are_trimmed_by_bytes(tmp_path, monkeypatch):
    """期望值来自外部规格字面量, 不引用被测常量 (规则 22②, 2026-11-26 review B2)."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "wide.py").write_text("x=1\n", encoding="utf-8")
    monkeypatch.setattr(_core, "ROOT", tmp_path, raising=False)
    monkeypatch.setattr(_core, "_function_index", _long_index, raising=False)

    packet = _core._build_task_packet({"in_scope": ["wide.py"], "constraints": [], "acceptance_criteria": []}, 1)

    size = len(json.dumps(packet, ensure_ascii=False).encode("utf-8"))
    hard_limit = 5 * 1024 * 1024  # 外部规格: task_packet.json 上限
    soft_target = 3 * 1024 * 1024  # 外部规格: 兜底目标, 必须留余量
    assert size <= hard_limit, f"仍超过 5MB 上限: {size}"
    assert size <= soft_target, f"应压到 {soft_target}, 实际 {size}"
    # 钉住"目标必须留余量": 把常量改成 5MB 等于取消余量, 这条会红
    assert hard_limit > _core._PACKET_BYTES_TARGET, "目标不得等于或超过硬上限"
    assert any("字节预算收紧" in x for x in packet["target_symbols"]), "字节兜底触发时必须标注"


def test_untouched_when_within_byte_target(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "small.py").write_text("x=1\n", encoding="utf-8")
    monkeypatch.setattr(_core, "ROOT", tmp_path, raising=False)
    monkeypatch.setattr(_core, "_function_index", lambda path: "- L1: def f():", raising=False)

    packet = _core._build_task_packet({"in_scope": ["small.py"], "constraints": [], "acceptance_criteria": []}, 1)
    assert not any("字节预算收紧" in x for x in packet["target_symbols"])
    assert not any("字节预算收紧" in x for x in packet["target_files"])


def test_byte_backstop_reports_real_dropped_counts():
    """标注里的丢弃数必须是真实差值, 不许写死 (M6 的同类教训)."""
    symbols = [_LONG_SYMBOL_LINE for _ in range(1200)]
    packet = {
        "target_files": ["a.py"],
        "target_symbols": list(symbols),
        "invariants": [],
        "acceptance_checks": [],
        "known_risks": [],
        "commands_to_run": [],
    }
    trimmed = _core._trim_packet_to_bytes(packet, target=1_000_000)
    kept = [x for x in trimmed["target_symbols"] if "字节预算收紧" not in x]
    marker = next(x for x in trimmed["target_symbols"] if "字节预算收紧" in x)
    assert str(len(symbols) - len(kept)) in marker, f"标注应含真实丢弃数 {len(symbols) - len(kept)}: {marker}"
    assert len(json.dumps(trimmed, ensure_ascii=False).encode("utf-8")) <= 1_000_000 + len(marker)


def test_other_fields_cannot_push_packet_over_limit():
    """B1 封闭性 (2026-11-26 review): 折半符号/文件之外, 别的字段变大也必须被剪.

    上一版只剪两个列表, 卡里的 acceptance_criteria 被重复装载时包仍可到 5MB 以上
    -> 与 T-5894 原始故障一字不差. 这里直接构造"符号很小、检查项巨大"的包.
    """
    huge_checks = ["check " + "y" * 20000 for _ in range(300)]  # ~6 MB
    packet = {
        "target_files": ["a.py"],
        "target_symbols": ["- L1: def f():"],
        "invariants": [],
        "acceptance_checks": list(huge_checks),
        "known_risks": [],
        "commands_to_run": [],
    }
    trimmed = _core._trim_packet_to_bytes(packet, target=512 * 1024)
    size = len(json.dumps(trimmed, ensure_ascii=False).encode("utf-8"))
    assert size <= 512 * 1024 + 4096, f"含标注行后仍应贴近目标, 实际 {size}"
    assert any("字节预算收紧" in x for x in trimmed["acceptance_checks"])


def test_untrimmable_oversize_raises_instead_of_writing():
    """砍无可砍时明确失败, 不写出一个必被下游拒收的超限包."""
    packet = {
        "target_files": [],
        "target_symbols": [],
        "invariants": [],
        "acceptance_checks": [],
        "known_risks": [],
        "commands_to_run": ["cmd " + "z" * 100000],
    }
    with pytest.raises(Exception) as exc:
        _core._trim_packet_to_bytes(packet, target=1024)
    assert "cannot fit byte budget" in str(exc.value)


def test_trim_converges_fast_enough(tmp_path, monkeypatch):
    """B3 退化防护 (2026-11-26 review): 折半不能在长输入上退化成逐条删.

    keep=len-1 时 1200x20KB 要 55 s、1200x200KB 跑不完; 折半应在 1 s 量级.
    """
    import time as _time

    (tmp_path / ".git").mkdir()
    (tmp_path / "wide.py").write_text("x=1\n", encoding="utf-8")
    monkeypatch.setattr(_core, "ROOT", tmp_path, raising=False)
    line = "- L1: def f():" + "w" * 20000
    monkeypatch.setattr(_core, "_function_index", lambda _p: "\n".join(line for _ in range(1200)), raising=False)

    started = _time.monotonic()
    packet = _core._build_task_packet({"in_scope": ["wide.py"], "constraints": [], "acceptance_criteria": []}, 1)
    elapsed = _time.monotonic() - started
    assert elapsed < 20.0, f"折半应收敛很快, 实际 {elapsed:.1f}s"
    assert len(json.dumps(packet, ensure_ascii=False).encode("utf-8")) <= 3 * 1024 * 1024


def test_byte_budget_uses_on_disk_serialization():
    """B4 判别性测试 (2026-11-26 第三轮 review): 预算必须按落盘口径算.

    上一版 `_packet_bytes` 量紧凑 dumps, 落盘却是 `indent=2 + 尾换行`. 缩进对
    短视频条目放大最多 (L=1 时 4.00x), 于是"紧凑 <=目标 未剪枝 / 落盘 >5MB 被拒"
    这条失败带存在. 这里用**大量极短条目**构造该比例, 断言落盘字节不越界.
    """
    # 600000 条 1 字符条目: 紧凑 2.86 MiB (不触发剪枝) / 落盘 5.15 MiB (越 5MB)
    # 这是实测出来的失败带中点; 262144 条时落盘只 2.25 MiB, 进不了带 (构造会空转).
    tiny = ["-"] * 600000
    packet = {
        "target_files": ["a.py"],
        "target_symbols": list(tiny),
        "invariants": [],
        "acceptance_checks": [],
        "known_risks": [],
        "commands_to_run": [],
    }
    trimmed = _core._trim_packet_to_bytes(packet)
    on_disk = len((json.dumps(trimmed, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    assert on_disk <= 5 * 1024 * 1024, f"按落盘口径仍越 5MB 上限: {on_disk}"
    assert on_disk <= 3 * 1024 * 1024, f"应压到落盘目标 3 MiB, 实际 {on_disk}"


def test_build_task_packet_on_disk_size_within_limit(tmp_path, monkeypatch):
    """端到端: 真实 call path 产出的包, 按落盘口径也不越界."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "t.py").write_text("x=1\n", encoding="utf-8")
    monkeypatch.setattr(_core, "ROOT", tmp_path, raising=False)
    short = "\n".join("-" for _ in range(200000))
    monkeypatch.setattr(_core, "_function_index", lambda _p: short, raising=False)
    packet = _core._build_task_packet({"in_scope": ["t.py"], "constraints": [], "acceptance_criteria": []}, 1)
    on_disk = len((json.dumps(packet, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    assert on_disk <= 5 * 1024 * 1024, f"落盘口径越界: {on_disk}"
