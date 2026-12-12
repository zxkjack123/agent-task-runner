"""并发 agent 共用仓时，别人的提交不得算成本 worker 的越界（2026-12-02 实测）。

现场（T-5356）
--------------
scope 门报 7 条越界，逐条溯源后只有 1 条是 worker 自己改的：

* 5 条 `releases/dsh-web-tui-023rc3-20261202/*` → 提交 `7baa573`（**T-6173**）
* 1 条 `scripts/compaction_canonical.json`        → 提交 `8f08079`（**T-6166**）
* 1 条 `scripts/validate.py`                      → 提交 `e41e283`（**T-5356 自己**）

根因：`base..head` 覆盖了同一时段其它 agent 在本仓的提交，`git diff` 分不清谁改的。
谁也无法照着「7 条里 6 条不是我改的」去修卡。

归属判据只用**明确声明了别的任务号**的提交来剔除。刻意不用「不含本任务号即他人」——
那会 fail-open：worker 忘写 `#T-<id>` 时，它自己的越界文件会被当成别人的产出放行。
"""

from __future__ import annotations

import subprocess

from loop_kit import _core as orchestrator


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _commit(repo, subject, files: dict[str, str]) -> str:
    for rel, body in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", subject)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _commit(repo, "chore: base #T-1", {"README.md": "x"})
    return repo


def _base(repo) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


# ── RED：别人的提交被算到自己头上 ──────────────────────────────────────────


def test_foreign_commit_paths_are_excluded(tmp_path):
    repo = _repo(tmp_path)
    base = _base(repo)
    _commit(repo, "chore(release): 别人的发布 #T-9999", {"releases/x/AUDIT.md": "x"})
    head = _commit(repo, "feat: 我的活 #T-5356", {"pack.yaml": "x", "scripts/mine.py": "y"})
    card = {"task_id": "T-5356", "in_scope": ["pack.yaml"]}

    own = orchestrator._own_round_paths(card, base, head, repo_root=repo)

    assert "releases/x/AUDIT.md" not in own, "别人的提交被算成了本轮改动"
    assert "scripts/mine.py" in own, "自己的改动被误删"
    got = [v["path"] for v in orchestrator._card_scope_violations(card, own)]
    assert got == ["scripts/mine.py"], f"越界集应只剩自己的文件，实得 {got}"


def test_worker_out_of_scope_file_still_caught(tmp_path):
    """放宽只覆盖「别人碰过的路径」，worker 自己越界仍要拦住。"""
    repo = _repo(tmp_path)
    base = _base(repo)
    _commit(repo, "chore: 别人 #T-9999", {"other/a.md": "x"})
    head = _commit(repo, "feat: 我动了不该动的 #T-5356", {"src/evil.py": "x"})
    card = {"task_id": "T-5356", "in_scope": ["pack.yaml"]}
    own = orchestrator._own_round_paths(card, base, head, repo_root=repo)
    assert own == ["src/evil.py"]


# ── 不许 fail-open ─────────────────────────────────────────────────────────


def test_unmarked_commit_is_not_treated_as_foreign(tmp_path):
    """worker 忘写 #T-<id> 时，它的提交不得被当成他人而放行。"""
    repo = _repo(tmp_path)
    base = _base(repo)
    head = _commit(repo, "feat: 我忘了写任务号", {"src/evil.py": "x"})
    card = {"task_id": "T-5356", "in_scope": ["pack.yaml"]}
    own = orchestrator._own_round_paths(card, base, head, repo_root=repo)
    assert own == ["src/evil.py"], "无任务号的提交被误判为他人 → 越界被放行"


def test_card_without_task_id_falls_back(tmp_path):
    repo = _repo(tmp_path)
    base = _base(repo)
    _commit(repo, "chore: 别人 #T-9999", {"other/a.md": "x"})
    head = _commit(repo, "feat: 我 #T-5356", {"pack.yaml": "x"})
    card = {"in_scope": ["pack.yaml"]}
    own = orchestrator._own_round_paths(card, base, head, repo_root=repo)
    assert "other/a.md" in own, "无任务号时必须退回全量 diff（不猜归属）"


def test_no_foreign_commit_changes_nothing(tmp_path):
    repo = _repo(tmp_path)
    base = _base(repo)
    head = _commit(repo, "feat: 只有我 #T-5356", {"pack.yaml": "x"})
    card = {"task_id": "T-5356", "in_scope": ["pack.yaml"]}
    own = orchestrator._own_round_paths(card, base, head, repo_root=repo)
    assert own == ["pack.yaml"]


def test_foreign_paths_helper_returns_only_others(tmp_path):
    repo = _repo(tmp_path)
    base = _base(repo)
    _commit(repo, "chore: 别人 #T-9999", {"other/a.md": "x"})
    head = _commit(repo, "feat: 我 #T-5356", {"pack.yaml": "x"})
    foreign = orchestrator._foreign_commit_paths(base, head, "T-5356", repo_root=repo)
    assert foreign == {"other/a.md"}


def test_foreign_paths_are_real_utf8_names(tmp_path):
    """中文名也要按真名剔除（T-4542 2026-12-12）。

    `git show --name-only` 同样受 `core.quotepath` 影响：不关转义时别人碰过的
    `plans/…中文.md` 以八进制串形式返回，`_own_round_paths` 拿它做集合减法就减不掉，
    于是别人的中文文件留进本轮改动，被记成本 worker 越界。
    """
    repo = _repo(tmp_path)
    base = _base(repo)
    foreign_name = "plans/4542-报告外发内容分层与质量门禁改进清单-2026-12-03.md"
    _commit(repo, "chore: 别人的清单 #T-9999", {foreign_name: "x"})
    head = _commit(repo, "feat: 我的活 #T-5356", {"pack.yaml": "x"})

    foreign = orchestrator._foreign_commit_paths(base, head, "T-5356", repo_root=repo)
    assert foreign == {foreign_name}, f"git show 返回的不是真 UTF-8 路径: {foreign!r}"
    own = orchestrator._own_round_paths({"task_id": "T-5356"}, base, head, repo_root=repo)
    assert own == ["pack.yaml"]
