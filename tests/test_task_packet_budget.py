"""任务包体积预算测试 (2026-11-26, T-5894 实测).

故障现场: 一张卡把 7496 个文件当 target_files, 逐文件抽函数索引得到 89591 条
符号, task_packet.json 长到 6.3 MB, 越过 5 MB 上限 ->
Error: config error: task_packet.json exceeds maximum size, worker 根本没起来.

断言的是上限存在且生效, 不是"刚好某个数" -- 上限值可变, 但"必须有界"是判据.
"""

from __future__ import annotations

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
