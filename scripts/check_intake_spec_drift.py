#!/usr/bin/env python3
"""只读核对 `docs/atr-intake-spec.md` 里 `文件:行号` 引用是否仍指同一处代码。

规范把每个门的权威实现写成 `D:476` 这种形式（`D` 是 §0 证据索引表里的文件简称，
`476` 是该文件的真实行号，不是估算位置）。代码一改，这些行号就开始腐烂，规范
本身于是变成第二个误导源。本脚本把这个失效模式变成一条可执行的核验。

判据（fail-closed：不猜、不模糊匹配、不允许"0 条也算一致"）：

1. **引用可解析**：简称必须在规范 §0 的表格里登记，且目标文件可读。
2. **行号在文件内**：`start >= 1`、`end >= start`、`end <= 文件行数`。
3. **锚点仍在区间内**：门表「权威实现」一列给出的区间里，必须仍有一行匹配该门
   登记的锚点（`GATE_ANCHORS`）。锚点尽量写成定义行（`^def _scope_covers`）而不是
   裸函数名，否则代码平移小于区间宽度时区间里仍能"命中"同名调用，门就空转了。

分工写在这里当反例：

- 只做区间校验抓不到「位移」——这是最常见的腐烂形态，也是本门存在的理由；
- 「这一行该有什么」无法从规范正文机器推导，只能在本文件里按门登记锚点。规范
  行号是唯一真源（从规范里解析），锚点表只记「谁应该在这个区间里」，不重复
  粘贴行号，否则同一事实存两处，改一处就静默失效。

默认核对**全部引用**：G1–G12 的权威实现区间，以及门表之外正文散文里的取证引用；
且**把门表那几行上的每一条 `文件:行号` 都做区间校验**（含拒因、真实反例卡号、
一步修法列里的取证引用——它们同样会腐烂）。锚点配对只认「权威实现」列。

为什么要这个默认（2026-12-03 修）：默认曾是"只核 README 摘要覆盖的六道
preflight 硬门 G3–G8"，于是 G1/G2/G9–G12 的漂移在「规范引用一致」的绿灯下
永远看不到——`--all-gates` 才报。这不是省时间，是把假绿当成了通过。

`--preflight-only` 保留原子集能力（只核六道 preflight 硬门），供想要快速反馈
的场合；`--all-gates` 仍可用，是默认行为的兼容别名。

散文引用紧跟 `<!-- anchor: JSON -->`，锚点二选一：`id` 是结构锚（`def:名称` /
`class:名称` / `assign:名称`，其中 `assign:` 只认模块级顶格赋值），`text` 是唯一
整行字面锚点（兼容旧规范，命中记入 `literal_fallbacks`）；offset 是锚点相对引用
起点的偏移，width 是原始 end-start。独立于门表配对，精确检查位置
与宽度，避免宽区间内锚点仍在导致假绿。锚点本身不证明句子语义正确；区间内部
非锚点内容变化也不能全量识别。无法加锚点须显式 `<!-- no-anchor: 理由 -->`，
输出 WARN；无标记不是豁免。三字段不是另一套绝对行号，平移后只更新引用区间。

不做的事（写清楚，免得被当成已覆盖）：
- 续写形态继承前一个简称，每个区间均须有独立 inline 锚点，包括门表权威列；
- 只校验「行号还在范围内 / 该行的锚点还在」，不校验引用与判据的语义是否匹配。

核对全程只读；仅 --summary-json 显式写汇总，不改规范、不碰网络、不启常驻进程。

用法：

    python3 scripts/check_intake_spec_drift.py --check
    python3 scripts/check_intake_spec_drift.py --check --preflight-only
    python3 scripts/check_intake_spec_drift.py --check --gate G7

`--gate` / `--all-gates` / `--preflight-only` 会隐含 `--check`（照 README 抄一行
命令就该真的核，而不是打印 usage 后 exit 0）。

退出码：0 = 无结构失配（散文位置/宽度漂移仅告警），1 = 结构失配或
--strict-prose 下的散文漂移，2 = 输入不可用（规范/目标文件/简称缺失、
门 ID 拼错、请求的门在规范里查不到引用、或一条门引用都没核对到）。注意
「某个门整体漂移」是 1 不是 2：解析链是通的，只是锚点全不在登记区间里。
"""

from __future__ import annotations

import argparse
import json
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

# 门引用应当含有的锚点：(门 ID, 文件简称, 行内正则)。
#
# **配对规则**：锚点落在哪条引用的行区间里，就核对该条引用；一条引用可以登记
# 多个锚点（多行门本体只登记最关键的那几行）。不做"第 N 条配对第 N 条"的隐式
# 顺序假设——顺序错一位会得到看起来合理的误报/漏报。若某锚点在解析出的引用里
# 一条都落不进去，报「锚点登记与规范不同步」而不是静默跳过。
#
# **锚点选择**：取定义行（`^def xxx`）或唯一字面串，且**在目标文件里唯一**；
# 裸函数名在该门的区间里往往既有定义又有调用，代码平移几十行仍能命中，等于空转。
# `tests/test_intake_spec_drift.py` 有一条用例断言这些正则在目标文件里唯一命中。
GATE_ANCHORS: tuple[tuple[str, str, str], ...] = (
    # G1 入队资格：排除标签集合 + tag 解析
    ("G1", "B", r"^_AUTO_EXCLUSION_TAGS = "),
    ("G1", "B", r"^def _parse_tags"),
    # G2 卡契约：512 字符上限、路径形态判定、入队即 fail-closed
    ("G2", "B", r"^_MAX_IN_SCOPE_PATTERN_LENGTH = 512"),
    ("G2", "B", r"^def _is_path_shaped"),
    ("G2", "B", r'"enqueue_task: refusing T-%s'),
    # G3 workspace 声明：外部路径识别 + workspace 列口径
    ("G3", "D", r"^def _extract_repo_paths"),
    ("G3", "D", r"^def _task_workspace_column"),
    # G4 卡生成失败 / G5 scope 非空：同一个加载点与空卡拒因
    ("G4", "D", r"^    card = _load_queue_card\(conn, task_id\)"),
    ("G5", "D", r'"preflight: in_scope 为空'),
    # G6 AC 路径：拒因点 + 覆盖判定本体
    ("G6", "D", r"_ac_paths_outside_scope\(card, repo_root\)"),
    ("G6", "D", r"^def _scope_covers"),
    # G7 测试/替代核验：目标判定、存在性、拒因、诊断、真实拒因串
    ("G7", "D", r"^def _r5_is_code_scope"),
    ("G7", "D", r"^def _r5_target_exists"),
    ("G7", "D", r"^def _r5_verification_blocked_message"),
    ("G7", "D", r"^\s+diag = _r5_alt_verification_diagnose"),
    ("G7", "D", r'"preflight: 代码改动类任务的 in_scope 未包含 tests/'),
    # G8 glob 体积：门本体调用点 + 预算实现
    ("G8", "D", r"^        wide = _wide_scope_patterns\(card\)"),
    ("G8", "D", r"^def _wide_scope_patterns"),
    # G9 仓根可解析
    ("G9", "D", r"^def _resolve_project_dir"),
    ("G9", "D", r'_mark_workspace_precondition_failed\(conn, entry\["id"\]'),
    # G10 workspace 互斥：路径规范化 + 回 queued
    ("G10", "D", r"^def _normalize_ws"),
    ("G10", "D", r'"blocked_workspace=\{blocker\}"'),
    # G11 并发上限
    ("G11", "B", r"^_MAX_CONCURRENT = "),
    ("G11", "D", r"while run_count\(conn\) < _MAX_CONCURRENT"),
    # G12 task_id 单飞
    ("G12", "B", r'^    task_uuid = f"T-\{task_id\}'),
    # G13 验收计数可观测性：门本体 + 三处解析实现
    ("G13", "D", r"^def _count_bound_unobservable"),
    ("G13", "D", r"^def _read_pytest_addopts"),
    ("G13", "D", r"^def _pytest_verbosity"),
    ("G13", "D", r"_count_bound_unobservable\(card, repo_root\)"),
)

KNOWN_GATES: frozenset[str] = frozenset(gate for gate, _, _ in GATE_ANCHORS)


@dataclass(frozen=True)
class Citation:
    """规范里的一处 `简称:起行–止行` 引用。

    `authoritative` 表示这条引用是否位于门表**「权威实现（文件:行号）」列**：
    区间校验对门表行上的每条引用都做（拒因/反例/一步修法列里的取证引用同样会
    腐烂），而锚点配对只认权威实现列——反例列里的 `D:513–530` 不是门的实现位置，
    拿它配锚点只会得到"看起来合理"的误报。
    """

    gate: str | None
    code: str
    start: int
    end: int
    spec_line: int
    authoritative: bool = False
    anchor: str | None = None
    exemption: str | None = None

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
    prose_checked: int = 0
    gate_inline_checked: int = 0
    warnings: list[str] = field(default_factory=list)
    anchors_skipped: int = 0
    files_checked: dict[str, str] = field(default_factory=dict)
    file_sizes: dict[str, int] = field(default_factory=dict)
    literal_fallbacks: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, int]:
        """位置/宽度偏移是散文告警；缺失、歧义、区间或门锚失配仍阻断。"""
        prose = sum(f.reason == "prose" for f in self.findings)
        return {"structural": len(self.findings) - prose, "prose": prose, "total": len(self.findings)}


def parse_aliases(spec_text: str) -> dict[str, str]:
    """从规范 §0 的证据索引表解析 `简称 → 路径`（保持规范里写的形态）。"""
    aliases: dict[str, str] = {}
    for line in spec_text.splitlines():
        m = _ALIAS_ROW_RE.match(line)
        if m:
            aliases[m.group(1)] = m.group("path").strip()
    return aliases


def parse_citations(spec_text: str) -> list[Citation]:
    """解析规范里全部引用。

    门表行上的**每条**引用都归属该门（`gate` = 行首门 ID），因为拒因/真实反例/
    一步修法列里的取证引用同样会腐烂，默认模式必须做区间校验；其中只有
    「权威实现（文件:行号）」列（第 3 格）标 `authoritative=True`，锚点配对只用它。
    否则反例卡号列里的 `D:513–530` 会被当成门的实现位置去配锚点，得到误报。

    续写形态（`B:403、415–478` 的 `415–478`）继承同一格内前一个简称，这样它至少
    能做区间校验，不会被当成散落数字忽略掉。
    """
    out: list[Citation] = []
    for lineno, line in enumerate(spec_text.splitlines(), 1):
        gate = _GATE_ROW_RE.match(line)
        if gate:
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            # [0] 门 ID+名称、[1] 判据、[2] 权威实现、[3..] 拒因/反例/一步修法
            for index, cell in enumerate(cells):
                out.extend(_citations_in(cell, gate.group("gate"), lineno, authoritative=(index == 2)))
        else:
            out.extend(_citations_in(line, None, lineno, authoritative=False))
    return out


def _citations_in(text: str, gate_id: str | None, lineno: int, *, authoritative: bool) -> list[Citation]:
    """从一段文本里取出引用；续写形态沿用本段前一个简称。"""
    out: list[Citation] = []
    last_code: str | None = None
    visible = re.sub(r"<!--.*?-->", lambda m: " " * len(m[0]), text)
    for m in _CITATION_RE.finditer(visible):
        code = m.group("code") or last_code
        if code is None:
            continue
        start = int(m.group("start") or m.group("cstart"))
        end = int(m.group("end") or m.group("cend") or start)
        last_code = code
        out.append(
            Citation(
                gate=gate_id,
                code=code,
                start=start,
                end=end,
                spec_line=lineno,
                authoritative=authoritative,
                anchor=(a.group(1) if (a := re.match(r"<!-- anchor: (.*?) -->", text[m.end():])) else None),
                exemption=(e.group(1) if (e := re.match(r"<!-- no-anchor: (.+?) -->", text[m.end():])) else None),
            )
        )
    return out


def _load_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _resolve_path(raw: str, spec_path: Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (spec_path.parent / p)


def _pattern_hits(lines: list[str], pattern: str) -> list[int]:
    """锚点正则在该文件里命中的行号（1-based）。"""
    regex = re.compile(pattern)
    return [i + 1 for i, line in enumerate(lines) if regex.search(line)]


def _structural_hits(lines: list[str], anchor_id: str) -> list[int]:
    """Resolve a stable structural anchor (rather than prose text).

    Supported IDs deliberately describe syntax, not line wording: ``def:name``,
    ``class:name`` and ``assign:name``.  ``token:value`` is an explicit
    identifier for a stable token appearing on a line.
    """
    kind, sep, value = anchor_id.partition(":")
    if not sep or not value:
        return []
    if kind == "def":
        pattern = rf"^\s*(?:async\s+)?def\s+{re.escape(value)}\s*\("
    elif kind == "class":
        pattern = rf"^\s*class\s+{re.escape(value)}\b"
    elif kind == "assign":
        # 只认模块级赋值（顶格）：函数体里的同名局部变量会命中多处，
        # 让 `assign:` 失去唯一性，退化成"随便一行都能满足"。
        pattern = rf"^{re.escape(value)}\s*(?::[^=]|=(?!=))"
    elif kind == "token":
        pattern = rf"\b{re.escape(value)}\b"
    else:
        return []
    return _pattern_hits(lines, pattern)


def _anchor_gap(citation: Citation, hits: list[int]) -> tuple[int, int]:
    """排序键：整份文件都找不到的锚点排最前（"判据没了"的强信号），
    其余按离这条引用的行距排序。"""
    if not hits:
        return (0, 0)
    distance = min(
        0 if citation.start <= h <= citation.end else min(abs(h - citation.start), abs(h - citation.end))
        for h in hits
    )
    return (1, distance)


def check(spec_path: Path = DEFAULT_SPEC, *, gates: tuple[str, ...] | None = None) -> Report:
    """核对规范引用与代码实际。只读，不改任何文件。"""
    report = Report()
    spec_path = Path(spec_path)
    if not spec_path.is_file():
        report.errors.append(f"规范文件不存在：{spec_path}")
        return report
    try:
        spec_text = spec_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        report.errors.append(f"规范不可读：{exc}")
        return report
    aliases = parse_aliases(spec_text)
    if not aliases:
        report.errors.append("规范 §0 证据索引表未解析到任何文件简称（D/B/V/X/R/W）")
        return report

    if gates is not None:
        unknown = sorted(set(gates) - KNOWN_GATES)
        if unknown:
            report.errors.append(
                "未知门 ID：" + "、".join(unknown) + "（可用：" + "、".join(sorted(KNOWN_GATES)) + "）"
            )

    report.citations = [c for c in parse_citations(spec_text) if gates is None or c.gate in gates]
    # A marker is parsed only when it immediately follows one citation.  Keep
    # this invariant explicit: a line containing one marker after multiple
    # citations is malformed and must not silently share that marker.
    for lineno, line in enumerate(spec_text.splitlines(), 1):
        markers = list(re.finditer(r"<!--\s*(?:anchor|no-anchor):", line))
        if len(markers) > 1:
            before = re.sub(r"<!--.*?-->", "", line)
            if len(list(_CITATION_RE.finditer(before))) < len(markers):
                report.errors.append(f"锚点一一性违规：规范第 {lineno} 行存在未唯一跟随引用的锚点注释")
    for lineno, line in enumerate(spec_text.splitlines(), 1):
        row = _GATE_ROW_RE.match(line)
        if gates is not None and (not row or row.group("gate") not in gates):
            continue
        visible = re.sub(r"<!--.*?-->", lambda m: " " * len(m[0]), line)
        for token in re.finditer(r"(?<![A-Za-z_])[DVBXRW]:", visible):
            citation_match = _CITATION_RE.match(visible, token.start())
            if (citation_match is None or
                    re.match(r"\s*[–-]", visible[citation_match.end():])):
                report.errors.append(f"规范第 {lineno} 行引用解析失败：{visible[token.start():token.start()+30]}")

    if gates is not None:
        # 请求了某门却在规范里一条引用都解析不到，说明门表格式变了或门 ID 拼错：
        # 这是 fail-open，必须报，不能"0 条也算一致"。
        missing = sorted(set(gates) - {c.gate for c in report.citations if c.gate})
        if missing:
            report.errors.append("规范门表里找不到这些门的引用：" + "、".join(missing))

    cache: dict[str, list[str] | None] = {}
    for code, raw in aliases.items():
        target = _resolve_path(raw, spec_path)
        try:
            cache[code] = _load_lines(target)
        except (OSError, UnicodeError):
            cache[code] = None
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
        if citation.exemption:
            if citation.gate:
                report.findings.append(Finding(citation, "anchor", detail="门表引用不得豁免 inline 锚点"))
                continue
            report.warnings.append(f"规范第 {citation.spec_line} 行 {citation.where} 豁免：{citation.exemption}")
            continue
        if citation.anchor is None:
            report.findings.append(Finding(citation, "anchor", detail="缺少散文锚点；须补 anchor 或显式 no-anchor 理由"))
            continue
        try:
            anchor = json.loads(citation.anchor)
            keys = set(anchor)
            if (keys not in ({"text", "offset", "width"}, {"id", "offset", "width"})
                    or ("text" in anchor and (not isinstance(anchor["text"], str) or not anchor["text"]))
                    or ("id" in anchor and (not isinstance(anchor["id"], str) or not anchor["id"]))
                    or type(anchor["offset"]) is not int
                    or type(anchor["width"]) is not int or anchor["width"] < 0):
                raise ValueError("非法锚点字段")
        except (ValueError, TypeError) as exc:
            report.errors.append(f"规范第 {citation.spec_line} 行散文锚点解析失败：{exc}")
            continue
        if "id" in anchor:
            hits = _structural_hits(lines, anchor["id"])
        else:
            hits = _pattern_hits(lines, "^" + re.escape(anchor["text"]) + "$")
            report.literal_fallbacks.append(
                f"第 {citation.spec_line} 行 {citation.where} | 字面锚无法结构化（保留 text，措辞变更仍会告警）"
            )
        if len(hits) != 1:
            report.findings.append(Finding(citation, "anchor", detail=f"散文锚点须唯一命中，实际 {len(hits)} 处"))
            continue
        if hits[0] != citation.start + anchor["offset"]:
            # 权威实现栏的行号位移是结构失配：本门存在的理由就是抓「代码平移了、
            # 规范数字没跟着动」。正文散文引用照旧降级为告警。
            reason = "anchor" if citation.authoritative else "prose"
            detail = f"锚点位置/宽度漂移；实际锚点行 {hits[0]}，偏移 {anchor['offset']}"
            report.findings.append(Finding(citation, reason, detail=detail))
            continue
        if citation.end - citation.start != anchor["width"]:
            # 仅锚点宽度字段不符：行号区间仍是读者实际会去的那一段，属元数据不整洁，
            # 不阻断（--strict-prose 可拦）。
            detail = f"锚点位置/宽度漂移；实际锚点行 {hits[0]}，原宽度 {anchor['width']}"
            report.findings.append(Finding(citation, "prose", detail=detail))
            continue
        if not citation.authoritative:
            report.prose_checked += 1
        if citation.gate:
            report.gate_inline_checked += 1

    # 锚点核对：每个锚点落到哪条引用里，就核对哪条引用（行号全部来自规范本身）。
    #
    # 按 (门, 简称) 分组处理，因为一条引用可能登记多个锚点（多行门本体只登记
    # 最关键的那几行）：
    #   · 某条引用一个锚点都没落进去 → 这条引用漂移（Finding，exit 1）；
    #   · 某个锚点落不进任何引用，且该 (门, 简称) 下没有"无线可落"的引用可归咎
    #     → 锚点表与规范不同步（error，exit 2），不静默跳过。
    # 锚点配对只认权威实现列；区间校验用的是上面全部 report.citations。
    by_gate: dict[str, list[Citation]] = {}
    for citation in report.citations:
        if citation.gate and citation.authoritative:
            by_gate.setdefault(citation.gate, []).append(citation)

    groups: dict[tuple[str, str], list[str]] = {}
    for gate, code, pattern in GATE_ANCHORS:
        if gates is not None and gate not in gates:
            continue
        groups.setdefault((gate, code), []).append(pattern)

    selected = [
        (gate, code) for gate, code, _ in GATE_ANCHORS if gates is None or gate in gates
    ]
    report.anchors_skipped = sum(1 for gate, code in set(selected) if cache.get(code) is None)

    for (gate, code), patterns in sorted(groups.items()):
        lines = cache.get(code)
        if lines is None:
            continue
        citations = [c for c in by_gate.get(gate, []) if c.code == code]
        if not citations:
            if gate in {c.gate for c in report.citations if c.gate}:
                # 门在规范里存在，却没有这个简称的引用：锚点表与规范不同步
                report.errors.append(f"锚点登记与规范不同步：{gate} 在规范门表里没有 {code} 引用")
            # 该门在规范里整行都没有时，交给上面的"请求的门查不到引用"报错；
            # --all-gates 模式按"规范里出现的门"为准，不替规范补门
            continue

        located = {pattern: _pattern_hits(lines, pattern) for pattern in patterns}
        covered: set[tuple[int, int]] = set()
        leftovers: list[str] = []
        for pattern, hits in located.items():
            if len(hits) > 1:
                report.errors.append(f"{gate} 锚点不唯一：{pattern} 命中 {len(hits)} 处")
                continue
            owners = [c for c in citations if any(c.start <= h <= c.end for h in hits)]
            if owners:
                covered.update((c.start, c.end) for c in owners)
            else:
                leftovers.append(pattern)

        uncovered = [c for c in citations if (c.start, c.end) not in covered]
        report.symbol_checked += len(covered)
        for citation in uncovered:
            # 报「离这条引用最近」的那个锚点，而不是永远报第一条：否则两条引用
            # 同时漂移时，后一条会被安上前一条的符号，输出看起来合理但是错的。
            gaps = {pattern: _anchor_gap(citation, located[pattern]) for pattern in patterns}
            symbol = min(patterns, key=gaps.__getitem__)
            hits = located[symbol]
            here = "、".join(f"{code}:{h}" for h in hits[:3]) if hits else "整份文件的任何位置都不存在"
            report.findings.append(
                Finding(
                    citation,
                    "symbol",
                    symbol=symbol,
                    detail=f"该区间已不含登记锚点；{code} 里该锚点出现在 {here}",
                )
            )
        if leftovers and not uncovered:
            for pattern in leftovers:
                hits = located[pattern]
                where = "、".join(f"{code}:{h}" for h in hits[:3]) or "整份文件里都不存在"
                report.errors.append(
                    f"锚点登记与规范不同步：{gate} 的锚点 {pattern} 不在任何 {gate} 引用区间内（实际在 {where}）"
                )

    # 「空转」= 一条都没核对到、且也没报出任何漂移（门 ID 拼错、规范里查不到该门）。
    # 若已经报出漂移，说明解析链是通的，只是锚点全都不在登记区间里——那是 EXIT_DRIFT，
    # 不是 EXIT_UNUSABLE；把它判成"输入不可用"会让调用者以为命令用错了。
    if not report.errors and report.symbol_checked == 0 and not report.findings:
        report.errors.append("一条门引用都没核对到（解析退化）：不把这种「空转」报成一致")
    return report


def format_report(report: Report) -> str:
    """把核对结果渲染成给人看的多行文本（首行是汇总）。"""
    lines: list[str] = [f"错误：{e}" for e in report.errors]
    counts = report.summary()
    lines.append(f"分类计数：structural={counts['structural']} prose={counts['prose']} total={counts['total']}")
    if counts["prose"]:
        lines.append(f"WARN：散文漂移 {counts['prose']} 处（默认不阻断；--strict-prose 可阻断）。")
    if report.findings:
        lines.append(
            f"规范引用漂移 {len(report.findings)} 处"
            f"（已核对门引用 {report.symbol_checked} 条、行号区间 {report.mapped} 条）："
        )
        for finding in report.findings:
            lines.append(f"  {finding.message()}")
            if finding.detail:
                lines.append(f"      {finding.detail}")
        lines.append("  → 优先修复结构失配；散文位置漂移默认告警，可用 --strict-prose 严格核对。")
    elif not report.errors:
        sizes = "、".join(f"{code} {size} 行" for code, size in sorted(report.file_sizes.items()))
        skipped = (
            f"，另有 {report.anchors_skipped} 条登记锚点因目标文件不可读跳过"
            if report.anchors_skipped
            else ""
        )
        lines.append(
            f"规范引用一致：门引用 {report.symbol_checked} 条、行号区间 {report.mapped} 条（{sizes}{skipped}）。"
        )
    lines.extend(f"WARN：{warning}" for warning in report.warnings)
    lines.append(f"散文锚点核对 {report.prose_checked} 条；显式豁免 {len(report.warnings)} 条。")
    lines.append(f"门表锚点核对 {report.gate_inline_checked} 条（与散文计数中的门表非权威列重叠，不可相加）。")
    lines.append(f"字面锚点 {len(report.literal_fallbacks)} 条（checker 无法结构化，措辞变更仍会告警）。")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="只读核对 docs/atr-intake-spec.md 的 `文件:行号` 引用与代码是否一致"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="核对全量：结构失配 exit 1，散文仅告警，输入不可用 exit 2",
    )
    parser.add_argument("--spec", default=str(DEFAULT_SPEC), help="规范文件路径（默认 docs/atr-intake-spec.md）")
    parser.add_argument("--strict-prose", action="store_true", help="散文漂移也阻断")
    parser.add_argument("--summary-json", type=Path, help="写出 structural/prose/total 计数")
    parser.add_argument("--gate", action="append", default=None, help="只核对指定门（可重复，例如 --gate G7）")
    parser.add_argument(
        "--all-gates",
        action="store_true",
        help="兼容别名，等价于默认行为（核对全部引用）；保留是为了不打断既有调用",
    )
    parser.add_argument(
        "--preflight-only",
        action="store_true",
        help="只核对六道 preflight 硬门（G3–G8），跳过 G1/G2/G9–G12 与正文散文的取证引用",
    )
    args = parser.parse_args(argv)

    if not (args.check or args.gate or args.all_gates or args.preflight_only or args.strict_prose or args.summary_json):
        parser.print_help()
        return EXIT_OK

    if args.gate:
        gates: tuple[str, ...] | None = tuple(args.gate)
    elif args.preflight_only:
        gates = PREFLIGHT_GATES
    else:
        # 默认全量：README 与 --help 都把「加 --check」当作完整核对，
        # 默认子集会让 G1/G2/G9–G12 的漂移在"一致"的绿灯下永远不被发现。
        gates = None

    report = check(Path(args.spec), gates=gates)
    print(format_report(report))
    counts = report.summary()
    if args.summary_json:
        try:
            args.summary_json.write_text(json.dumps(counts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"错误：无法写出汇总：{exc}", file=sys.stderr)
            return EXIT_UNUSABLE
    if report.errors:
        return EXIT_UNUSABLE
    return EXIT_DRIFT if counts["structural"] > 0 or (args.strict_prose and counts["prose"] > 0) else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
