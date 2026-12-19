"""Internal core module — contains all orchestrator implementation.

This module holds the full implementation that was split into focused
modules per T-722. Each public module (exceptions.py, paths.py, etc.)
re-exports its section from here via ``from ._core import *``.

Do not import from this module directly — use the focused modules or
the orchestrator.py facade instead.
"""

import argparse
import ast
import concurrent.futures
import contextlib
import contextvars
import difflib
import fnmatch
import hashlib
import importlib.metadata
import importlib.resources
import json
import math
import os
import stat
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Literal, NoReturn, NotRequired, Required, TypedDict, cast

# T-4479: terminal-semantics helpers live in leaf modules so they can import
# ``_process_tree`` without depending on this module (no circular import).
from . import reconcile as _terminal_reconcile
from . import reviewer as _reviewer_gate
from ._process_tree import (
    DEFAULT_TERMINATE_GRACE_SEC,
    DEFAULT_TERMINATE_TIMEOUT_SEC,
    popen_tree_kwargs,
    terminate_process_family,
    terminate_process_tree,
)

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class WorkReportTest(TypedDict):
    name: str
    result: str
    output: NotRequired[str]


class LaneMergeRecord(TypedDict):
    lane_id: str
    lane_head_sha: str
    status: str
    source_commits: list[str]
    applied_commits: list[str]


class LaneMergePreflightConflict(TypedDict):
    left_lane_id: str
    right_lane_id: str
    overlapping_commits: list[str]
    overlapping_paths: list[str]


class LaneMergePreflight(TypedDict):
    policy: str
    lane_execution_order: list[str]
    conflicts: list[LaneMergePreflightConflict]


class LaneMergeProvenance(TypedDict):
    integration_lane_id: str
    strategy: str
    base_sha: str
    merged_head_sha: str
    lane_execution_order: list[str]
    lanes: list[LaneMergeRecord]
    acceptance_checks: list[WorkReportTest]
    preflight: NotRequired[LaneMergePreflight]
    lane_reviews: NotRequired[list["LaneReviewVerdict"]]


class LaneReviewVerdict(TypedDict):
    lane_id: str
    decision: str
    blocking_issues: int


class ReviewIssue(TypedDict):
    severity: str
    file: str
    reason: str
    id: NotRequired[str]
    required_change: NotRequired[str]
    category: NotRequired[str]
    confidence: NotRequired[int | float | str]


class ExceptionDiagnostics(TypedDict):
    type: str
    message: str
    traceback: str


class LaneRuntimeMetrics(TypedDict, total=False):
    lane_id: str
    status: str
    backend: str
    duration_ms: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cost_cents: int
    review_decision: str
    review_status: str
    review_backend: str
    review_duration_ms: int
    review_blocking_issues: int


class WorkReport(TypedDict):
    task_id: str
    run_id: str
    head_sha: str
    round: int
    files_changed: NotRequired[list[str]]
    output_files: NotRequired[list[str]]
    tests: NotRequired[list[WorkReportTest]]
    notes: NotRequired[str]
    lane_id: NotRequired[str]
    status: NotRequired[str]
    backend: NotRequired[str]
    duration_ms: NotRequired[int]
    input_tokens: NotRequired[int]
    output_tokens: NotRequired[int]
    total_tokens: NotRequired[int]
    cost_cents: NotRequired[int]
    lane_metrics: NotRequired[list[LaneRuntimeMetrics]]
    merge_provenance: NotRequired[LaneMergeProvenance]


class ReviewReport(TypedDict):
    task_id: str
    run_id: str
    decision: str
    round: int
    blocking_issues: NotRequired[list[ReviewIssue]]
    non_blocking_suggestions: NotRequired[list[str]]


class VerificationResult(TypedDict):
    passed: bool
    output: str
    exit_code: int
    command: str
    expected_output: str
    # Why an `expected_output` spec was not satisfied even though the command
    # exited 0. Empty when the spec matched. Optional so every existing
    # construction site keeps type-checking.
    expected_mismatch: NotRequired[str]


class PreflightPolicy(TypedDict, total=False):
    allowed_roots: NotRequired[list[str]]
    forbidden_patterns: NotRequired[list[str]]
    require_git_clean: NotRequired[bool]
    max_file_size_mb: NotRequired[int]
    require_tests: NotRequired[bool]


class KnowledgeUpdates(TypedDict, total=False):
    patterns: NotRequired[list[str]]
    pitfalls: NotRequired[list[str]]
    facts: NotRequired[list[str]]


class ReviewRequest(TypedDict):
    task_id: str
    run_id: str
    base_sha: str
    head_sha: str
    commits: str
    diff: str
    diff_truncated: bool
    acceptance_criteria: list[str]
    constraints: list[str]
    round: int
    worker_notes: str
    worker_tests: list[WorkReportTest]
    verification_result: NotRequired[VerificationResult]


class TaskPacket(TypedDict):
    target_files: list[str]
    # T-6349: the whitelist the round diff is finally judged against. It is
    # derived from the same card ``in_scope`` that produces ``target_files`` —
    # never hand-filled — so an empty list can only mean "this card declares no
    # path", which the scope gate treats as fail-closed (see
    # ``_enforce_card_scope``).
    allowed_files: list[str]
    target_symbols: list[str]
    invariants: list[str]
    acceptance_checks: list[str]
    known_risks: list[str]
    commands_to_run: list[str]


class FixList(TypedDict, total=False):
    task_id: Required[str]
    run_id: Required[str]
    round: Required[int]
    base_sha: Required[str]
    head_sha: Required[str]
    fixes: Required[list[ReviewIssue]]
    prior_round_notes: NotRequired[str]
    prior_review_non_blocking: NotRequired[list[str]]


class TaskLane(TypedDict, total=False):
    lane_id: Required[str]
    owner_paths: Required[list[str]]
    depends_on: NotRequired[list[str]]
    backend_preference: NotRequired[str]
    acceptance_checks: NotRequired[list[str]]


class VerificationSpec(TypedDict):
    command: str
    expected_output: NotRequired[str]
    timeout_sec: NotRequired[int]
    cwd: NotRequired[str]


class TaskCard(TypedDict, total=False):
    task_id: Required[str]
    goal: Required[str]
    in_scope: Required[list[str]]
    out_of_scope: Required[list[str]]
    acceptance_criteria: Required[list[str]]
    constraints: Required[list[str]]
    context_files: NotRequired[list[str]]
    depends_on: NotRequired[list[str]]
    dependencies: NotRequired[list[str]]
    lanes: NotRequired[list[TaskLane]]
    lane_review_parallel: NotRequired[bool]
    lane_merge_conflict_policy: NotRequired[str]
    lane_preserve_worktrees_on_failure: NotRequired[bool]
    verification: NotRequired[VerificationSpec]
    mode: NotRequired[str]
    plan_patch: NotRequired[dict[str, object]]


# ── PM #3263: task-mode enum. mode=patch activates the plan-patch contract
# (allowed_files/allowed_anchors whitelist + post-verification); revise/
# rebuild are reserved observability slots (behavior same as generate).
_TASK_MODES = ("generate", "patch", "revise", "rebuild")


class CriticalDependencySection(TypedDict):
    owners: tuple[str, ...]
    depends_on: tuple[str, ...]
    contracts: tuple[str, ...]


class CriticalDependencyDiagnostics(TypedDict):
    sections: dict[str, CriticalDependencySection]
    missing_symbols: dict[str, list[str]]


# ── single-file architecture boundaries (T-722) ────────────────────────────
# The orchestrator intentionally remains single-file. Keep changes within these
# section boundaries so ownership is explicit even without a physical split.
_SECTION_OWNERSHIP_MAP: dict[str, tuple[str, ...]] = {
    "exceptions": ("LoopKitError", "StateError", "DispatchError", "ValidationError", "ConfigError"),
    "paths": ("LoopPaths", "_path", "_configure_loop_paths", "_resolve_paths"),
    "state": ("_default_state", "_load_state", "_save_state", "_apply_state_transition"),
    "file_bus": ("_prepare_bus_file", "_archive_bus_file", "_wait_for_file", "_sync_task_card_to_bus"),
    "lock": ("_lock_file", "_unlock_file", "_LoopLock", "_acquire_run_lock"),
    "dispatch": ("register_backend", "_agent_command", "_run_auto_dispatch", "_dispatch_with_artifact_fallback"),
    "session": ("SessionManager", "_session_resume_id", "_resolve_session_resume_policy", "_store_session"),
    "git_helpers": ("_git", "_git_at", "_verify_plan_patch_scope"),
    "config": ("RunConfig", "_load_config", "_load_env_config", "_validate_run_config", "_warn_unknown_config_keys"),
    "prompts": ("_render_task_packet_section", "_worker_prompt", "_reviewer_prompt"),
}

_CRITICAL_DEPENDENCY_SECTION_ORDER = ("dispatch", "session", "file-bus", "state")
_CRITICAL_DEPENDENCY_MAP: dict[str, CriticalDependencySection] = {
    "dispatch": {
        "owners": ("_run_auto_dispatch", "_dispatch_with_artifact_fallback"),
        "depends_on": (
            "_agent_command",
            "_require_registered_backend",
            "_resolve_session_resume_policy",
            "_store_session",
            "_report_dispatch_result",
        ),
        "contracts": ("WORK_REPORT", "REVIEW_REPORT", "_feed_event"),
    },
    "session": {
        "owners": ("SessionManager", "_session_resume_id", "_resolve_session_resume_policy", "_store_session"),
        "depends_on": ("_normalize_sessions_map", "_session_contract_invalidation_reason", "_current_sha"),
        "contracts": ("state['sessions']", "state['run_id']", "state['base_sha']"),
    },
    "file-bus": {
        "owners": ("_prepare_bus_file", "_archive_bus_file", "_wait_for_file", "_sync_task_card_to_bus"),
        "depends_on": ("_resolve_paths", "_enforce_artifact_identity", "_task_archive_dir", "_task_handoff_dir"),
        "contracts": ("TASK_CARD", "FIX_LIST", "WORK_REPORT", "REVIEW_REQ", "REVIEW_REPORT"),
    },
    "state": {
        "owners": ("_default_state", "_load_state", "_save_state", "_apply_state_transition"),
        "depends_on": ("_migrate_state_schema", "_atomic_write_json", "_validate_state_transition_residue"),
        "contracts": ("STATE_FILE", "_STATE_BACKUP", "state['version']"),
    },
}


# ── exception hierarchy ─────────────────────────────────────────────────────
class LoopKitError(Exception):
    """Base exception for all loop-kit errors."""

    pass


class StateError(LoopKitError):
    """Errors related to state management or state corruption."""

    pass


class DispatchError(LoopKitError):
    """Errors related to subprocess dispatch, timeouts, or backend failures."""

    pass


class ValidationError(LoopKitError):
    """Errors related to input validation, git state, or business rule violations."""

    pass


class ConfigError(LoopKitError):
    """Errors related to configuration loading or invalid config values."""

    pass


class DirtyWorktreeError(ValidationError):
    """Specific error for dirty git worktree."""

    pass


ROOT = Path.cwd()
_LOOP_DIR = ROOT / ".loop"

# Absolute-path whitelist roots for task_card `context_files`. Empty tuple = deny
# all absolute paths (allow repo-relative paths only) — the safest default. Extend
# with absolute repo roots to permit cross-repo context references; coordination
# with _is_safe_scope_pattern is required if such roots are introduced (M15).
_CONTEXT_FILES_ALLOWED_ROOTS: tuple[str, ...] = ()

DEFAULT_MAX_ROUNDS = 3
POLL_INTERVAL_SEC = 1
DEFAULT_HEARTBEAT_TTL_SEC = 120
DEFAULT_HEARTBEAT_INTERVAL_SEC = 30
DEFAULT_DISPATCH_TIMEOUT_SEC = 0
DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC = 90
DEFAULT_DISPATCH_RETRIES = 2
DEFAULT_DISPATCH_RETRY_BASE_SEC = 5
_DISPATCH_RETRY_WAIT_SEC = 30

# Output kinds needing long analysis/report windows for artifact (work_report) production.
# Keep in sync with project_management/src/auto_task/bridge.py _LONG_ARTIFACT_FORMATS/_LONG_ARTIFACT_TIMEOUT_SEC.
_LONG_ARTIFACT_FORMATS = ("analysis", "report", "summary", "slides", "doc")
_LONG_ARTIFACT_TIMEOUT_SEC = 600  # 10 min


def _artifact_timeout_for_format(output_format: str, base_timeout: int) -> int:
    """Adapt artifact timeout by task kind. Long formats get a raised floor; else base."""
    if output_format in _LONG_ARTIFACT_FORMATS:
        return max(base_timeout, _LONG_ARTIFACT_TIMEOUT_SEC)
    return base_timeout


DEFAULT_MAX_SESSION_ROUNDS = 0
DEFAULT_MAX_PARALLEL_WORKERS = 2
DEFAULT_MAX_PARALLEL_WORKERS_CAP = 4
DEFAULT_WORKER_NOOP_AS_ERROR = True
# Evidence gating for the default no-change failure path (PM #2911): a worker
# noop is accepted as terminal success only when cross-run historical evidence
# exists (archive artifacts / round details). Same-run evidence never counts
# (CT review 2026-08-20). Disabled via --worker-noop-no-evidence-gating or
# LOOP_WORKER_NOOP_EVIDENCE_GATING=false.
DEFAULT_WORKER_NOOP_EVIDENCE_GATING = True
MAX_DISPATCH_RETRY_DELAY_SEC = 60
DEFAULT_GIT_TIMEOUT_SEC = 30
MAX_JSON_PAYLOAD_BYTES = 5 * 1024 * 1024
_STALE_STATE_ERROR_KEYS = ("outcome", "failed_at", "error")
_STALE_STATE_ROUND_CONTEXT_KEYS = ("head_sha", "round_details")
_STALE_STATE_RESET_KEYS = _STALE_STATE_ERROR_KEYS + _STALE_STATE_ROUND_CONTEXT_KEYS
_TRANSITION_PREPARE_ROUND_CLEAR_KEYS = _STALE_STATE_RESET_KEYS
_TRANSITION_RETRY_TO_WORK_CLEAR_KEYS = _STALE_STATE_RESET_KEYS
_TRANSITION_PREPARE_ROUND_REQUIRED_KEYS = ("round_details",)
_TRANSITION_RETRY_TO_WORK_REQUIRED_KEYS = ("round_details",)
_TRANSITION_PREPARE_ROUND_FORBIDDEN_KEYS = _STALE_STATE_ERROR_KEYS
_TRANSITION_RETRY_TO_WORK_FORBIDDEN_KEYS = _STALE_STATE_ERROR_KEYS
_LANE_WORKTREES_DIRNAME = "worktrees"
_LANE_WORKTREE_BRANCH_PREFIX = "loop"
_INTEGRATION_LANE_ID = "__integration__"
_LANE_MERGE_STRATEGY_V1 = "deterministic_v1_ordered_cherry_pick_rebase"
_LANE_MERGE_CONFLICT_POLICY_CHOICES = ("fail_fast", "skip_lane", "defer_lane")
_DEFAULT_LANE_MERGE_CONFLICT_POLICY = "fail_fast"
_DEFAULT_LANE_PRESERVE_WORKTREES_ON_FAILURE = True
FEED_DISPATCH_START = "dispatch_start"
FEED_DISPATCH_COMPLETE = "dispatch_complete"
FEED_DISPATCH_FAIL = "dispatch_fail"
FEED_DISPATCH_FIRST_ACTION = "dispatch_first_meaningful_action"
FEED_DISPATCH_FIRST_STDOUT = "dispatch_first_stdout"
FEED_DISPATCH_FIRST_WORK_ACTION = "dispatch_first_work_action"
FEED_DISPATCH_ARTIFACT_WRITTEN = "dispatch_artifact_written"
FEED_DISPATCH_PHASE_METRICS = "dispatch_phase_metrics"
FEED_DISPATCH_RESUME = "dispatch_resume"
FEED_ROUND_START = "round_start"
FEED_ROUND_COMPLETE = "round_complete"
FEED_REVIEW_VERDICT = "review_verdict"
FEED_HEARTBEAT = "heartbeat"
FEED_STATE_TRANSITION = "state_transition"
FEED_SESSION_BUDGET = "session_budget"
FEED_SESSION_TIMEOUT = "session_timeout"
FEED_CONTEXT_BUDGET = "context_budget"
FEED_CONTEXT_BUDGET_EXCEEDED = "context_budget_exceeded"
FEED_PLAN_PATCH_VERIFY = "plan_patch_verify"
FEED_PLAN_PATCH_VIOLATION = "plan_patch_violation"
FEED_LANE_PLAN_STAGE = "lane_plan_stage"
FEED_LOG = "log"
FEED_TASK_ROUTE_POLICY_RETAIN = "retain"
FEED_TASK_ROUTE_POLICY_TAG = "tag"
FEED_TASK_ROUTE_POLICY_QUARANTINE = "quarantine"
_FEED_TASK_ROUTE_POLICY_CHOICES = (
    FEED_TASK_ROUTE_POLICY_RETAIN,
    FEED_TASK_ROUTE_POLICY_TAG,
    FEED_TASK_ROUTE_POLICY_QUARANTINE,
)
_DEFAULT_FEED_TASK_ROUTE_POLICY = FEED_TASK_ROUTE_POLICY_TAG
BACKEND_CODEX = "codex"
BACKEND_CLAUDE = "claude"
BACKEND_OPENCODE = "opencode"
BACKEND_DSH = "dsh"
_SERIAL_LANE_ID = "__serial__"
# Estimated pricing table in cents per 1M tokens. These values provide deterministic
# cost telemetry for runtime comparisons, not billing-grade accounting.
_BACKEND_TOKEN_COST_CENTS_PER_MILLION: dict[str, tuple[int, int]] = {
    BACKEND_CODEX: (150, 600),
    BACKEND_CLAUDE: (300, 1500),
    BACKEND_OPENCODE: (0, 0),
    # PM #3358: deepseek-v4-flash peak-rate RMB pricing converted at ~7.0
    # CNY/USD (official page api-docs.deepseek.com, 2026-09-05):
    # input uncached 3.0 RMB/M -> ~43 cents; output 9.0 RMB/M -> ~129 cents.
    # Peak rates chosen as the conservative ceiling; off-peak is half.
    BACKEND_DSH: (43, 129),
}
DISPATCH_BACKEND_NATIVE = "native"
DEFAULT_WORKER_BACKEND = BACKEND_CODEX
DEFAULT_REVIEWER_BACKEND = BACKEND_CODEX
DEFAULT_DISPATCH_BACKEND = DISPATCH_BACKEND_NATIVE
# ── dsh build pin (PM #5503) ─────────────────────────────────────────
# dsh product builds differ in profile boot, event-stream shape and session
# storage layout, so the dsh channel declares the build it is written against
# instead of discovering it silently at runtime. Default = the release build
# the ATR dsh channel was written and verified against
# (`dsh --version` -> 0.2.2-rc.1, probed 2026-11-13, real dispatch 2026-11-16);
# local `0.2.2-rc.2-local.*` source builds are NOT covered by that probe and
# are recorded as unverified in docs/dsh-build-compatibility.md. The value is
# either a version string exactly as `dsh --version` prints it, or an
# install-tree path that must contain the actual dsh executable.
#
# This is the single source of truth for the pin: the public, dispatch-owned
# surface is `loop_kit.dispatch.DSH_TARGET_BUILD` / `DSH_PROBE_PATH`
# (re-exported below at module level), never a second literal.
DEFAULT_DSH_TARGET_BUILD = "0.2.2-rc.1"
# Read-only probe target: the reference host's dsh shim (`/home/gw/bin/dsh`,
# which forwards to the versioned thin shell). ATR only ever executes
# `<DSH_PROBE_PATH> --version`; it never writes into that tree. Overridable
# through ATR_DSH_CLI_PATH, and the probe falls back to PATH lookup when the
# pinned path is absent (other hosts / CI).
DEFAULT_DSH_PROBE_PATH = "/home/gw/bin/dsh"
# Profile the dsh CLI fallback boots (`_build_dsh_command`: `--profile headless`).
DEFAULT_DSH_CLI_PROFILE = "headless"
# Startup self-check exit path opt-out: when set, drift is still printed and
# warned about, but the process does not abort. Default (unset) = fail loud.
DSH_DRIFT_OVERRIDE_ENV = "ATR_DSH_ALLOW_BUILD_DRIFT"
# Suite kill-switch for the *startup banner only* (PM #5503). Turning it on
# suppresses the per-process banner and probe; it deliberately does NOT affect
# `--dsh-selfcheck` / `check-dsh` / the dsh-channel gate, so the pin can still
# be verified. Needed because the banner's hard-stop path is evaluated in
# `main()`, and a drifted host would otherwise turn every `main()` assertion in
# the suite into an environment-dependent failure (the "tests red because the
# machine changed" trap this pin exists to avoid). A single probe per process
# is also cached, so callers do not pay one subprocess each.
DSH_SKIP_STARTUP_BANNER_ENV = "ATR_DSH_SKIP_STARTUP_BANNER"
# Exact text every drift warning must carry, on both the startup gate and
# `check-dsh`, so a machine check can grep for it.
DSH_VERSION_MISMATCH_MARKER = "dsh version mismatch"
_DSH_VERSION_PROBE_TIMEOUT_SEC = 15.0
_TERMINAL_SUCCESS_OUTCOMES = frozenset({"approved", "no_change_success"})


class _RoundOutcome(Enum):
    APPROVED = "approved"
    CHANGES_REQUIRED = "changes_required"
    NO_CHANGE_SUCCESS = "no_change_success"
    WORKER_TIMEOUT = "worker_timeout"
    REVIEWER_TIMEOUT = "reviewer_timeout"
    MAX_ROUNDS_EXHAUSTED = "max_rounds_exhausted"
    TERMINAL_ERROR = "terminal_error"
    INVALID_TRANSITION = "invalid_transition"


_TERMINAL_OUTCOME_VALUES = frozenset(member.value for member in _RoundOutcome)
DISPATCH_STREAM_POLL_SEC = 0.1
# PM #3346: bounded reclaim for pipe-reader threads. When a grandchild of the
# dispatched process inherits the pipe write ends (opencode CLI spawning agent
# descendants), EOF never arrives and the reader thread blocks forever inside
# 'for raw_line in pipe'. After proc.wait() we join each reader with this cap
# and abandon any still-blocked reader (daemon thread) instead of hanging.
_PIPE_READER_JOIN_TIMEOUT_SEC = 2.0
# PM #3346 plan D1: retained (not parameterized) — absolute fallback for manual-mode waits.
_WAIT_SAFETY_CAP_SEC = 86400  # 24h absolute cap in _wait_for_file
_SESSION_ROLES = ("worker", "reviewer")
_DISPATCH_PHASE_ROLE_CHOICES = ("all", "worker", "reviewer")
_DISPATCH_PHASE_METRIC_NAMES = ("startup_ms", "context_to_work_ms", "work_to_artifact_ms", "total_ms")
_DISPATCH_SUBPHASE_NAMES = ("read", "search", "edit", "test", "unknown")
_DISPATCH_SUBPHASE_METRIC_NAMES = tuple(f"{name}_ms" for name in _DISPATCH_SUBPHASE_NAMES)
_ROUND_ARTIFACT_NAMES = ("state", "work_report", "review_report")
_MAX_IN_SCOPE_PATTERN_LENGTH = 512
EXIT_OK = 0
EXIT_GENERAL_ERROR = 1
EXIT_TIMEOUT = 2
EXIT_VALIDATION_ERROR = 3
EXIT_DIRTY_WORKTREE = 4
EXIT_LOCK_FAILURE = 5
# PM #3263: plan-patch contract violation (fail-closed, no retry). Asserted
# ONLY at the single-round subprocess layer; the parent normalizes any
# non-zero child rc through the existing EXIT_VALIDATION_ERROR (3) path.
EXIT_PLAN_PATCH_VIOLATION = 6
# PM #3346: parent process died (PPID reparented to init/systemd on POSIX)
# while we were blocked in a long wait — child exits on its own instead of
# lingering as an orphan (18.6h orphan incident of 2026-09-04).
EXIT_PARENT_DEAD = 7
# PM #5503: dsh build pin failures are never silent — drift and an unprobeable
# build both exit non-zero, with distinct codes so callers can tell them apart.
EXIT_DSH_BUILD_MISMATCH = 8
EXIT_DSH_BUILD_UNKNOWN = 9
# T-5645: the card's in_scope is an acceptance item; a round that changed paths
# outside it fails deterministically, before the reviewer is dispatched.
EXIT_SCOPE_VIOLATION = 10
EXIT_INTERRUPTED = 130
PARENT_DEATH_POLL_SEC = 5.0
PATTERN_STALE_DAYS = 30
PATTERN_HIGH_CONFIDENCE = 0.7
_KNOWLEDGE_MAX_PATTERNS = 200
_KNOWLEDGE_MAX_PITFALL_LINES = 50
_KNOWLEDGE_WRITE_LOCK_TIMEOUT_SEC = 5.0
_KNOWLEDGE_WRITE_LOCK_RETRY_SEC = 0.05
_KNOWLEDGE_RETRIEVAL_FACT_CAP = 4
_KNOWLEDGE_RETRIEVAL_PITFALL_CAP = 4
_KNOWLEDGE_RETRIEVAL_PATTERN_CAP = 4
_KNOWLEDGE_RETRIEVAL_MIN_SCORE = 1
_KNOWLEDGE_RETRIEVAL_FALLBACK_CAP = 1
_KNOWLEDGE_MAX_PROMPT_TOKENS = 500
_KNOWLEDGE_SQLITE_SCHEMA_VERSION = 1
_KNOWLEDGE_SQLITE_QUERY_BUFFER_MULTIPLIER = 6
_KNOWLEDGE_BENCHMARK_MS_CLASS_THRESHOLD = 10.0
_KNOWLEDGE_STALE_PRUNE_DAYS = 90
_FEED_QUARANTINE_LOG_FILENAME = "feed.quarantine.jsonl"
_KNOWLEDGE_STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "that",
    "the",
    "to",
    "with",
}
_FEED_TASK_ID: str | None = None
_FEED_ROUND: int | None = None
_FEED_RUN_ID: str | None = None
_FEED_TASK_ROUTE_POLICY = _DEFAULT_FEED_TASK_ROUTE_POLICY
_KNOWLEDGE_FTS_AVAILABLE_BY_PATH: dict[str, bool] = {}
_LOGS_DIR_ENSURED = False
_LOGS_DIR_ENSURED_PATH: str | None = None
_stream_local = threading.local()
_AUTO_DISPATCH_HEARTBEATS: dict[str, tuple[threading.Event, threading.Thread]] = {}
_AUTO_DISPATCH_HEARTBEAT_LOCK = threading.Lock()
_AUTO_DISPATCH_HEARTBEAT_JOIN_TIMEOUT_SEC = 2.0
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{6,}")
_KEY_VALUE_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|pwd|secret)\b(\s*[:=]\s*)([^\s\"']+)"
)
_JSON_SECRET_RE = re.compile(
    r"(?i)(\"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|pwd|secret)\"\s*:\s*\")([^\"]+)(\")"
)
_OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9]{10,}\b")
_LANE_FAILURE_SUMMARY_MAX_LEN = 160
_LANE_EXCEPTION_TYPE_MAX_LEN = 120
_LANE_EXCEPTION_MESSAGE_MAX_LEN = 300
_LANE_EXCEPTION_TRACEBACK_MAX_LEN = 4000
_TRACEBACK_TRUNCATION_MARKER = "\n...[truncated]...\n"
_MAX_DIFF_CHARS = 50000
_KNOWN_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "task_path",
        "max_rounds",
        "timeout",
        "require_heartbeat",
        "heartbeat_ttl",
        "auto_dispatch",
        "dispatch_backend",
        "worker_backend",
        "reviewer_backend",
        "backend_preference",
        "dispatch_timeout",
        "dispatch_retries",
        "dispatch_retry_base_sec",
        "max_session_rounds",
        "max_parallel_workers",
        "aggressive_parallelism",
        "artifact_timeout",
        "worker_noop_as_error",
        "worker_noop_evidence_gating",
        "allow_dirty",
        "clean_stale",
        "session_timeout_sec",
        "context_token_budget",
        "context_token_warn_pct",
        "task_mode",
        "cwd",
        "outcome_file",
        "verbose",
        # PM #5503: target dsh build pin (version string or install-tree path).
        "dsh_target_build",
    }
)
_VALID_REVIEW_DECISIONS: frozenset[str] = frozenset({"approve", "changes_required", "skipped_no_change"})


class DispatchTimeoutError(RuntimeError):
    """Dispatch command timed out before process exit."""


class PermanentDispatchError(RuntimeError):
    """Dispatch failed with a non-retriable error."""


@dataclass(frozen=True, slots=True)
class LoopPaths:
    root: Path
    dir: Path
    state: Path
    task_card: Path
    review_request: Path
    review_report: Path
    work_report: Path
    fix_list: Path
    summary: Path
    logs: Path
    archive: Path
    lock: Path = Path()
    config: Path = Path()
    tasks_dir: Path = Path()
    task_packet: Path = Path()
    handoff_dir: Path = Path()
    context_dir: Path = Path()
    module_map_file: Path = Path()
    project_facts: Path = Path()
    pitfalls: Path = Path()
    patterns: Path = Path()
    knowledge_db: Path = Path()
    knowledge_lock: Path = Path()
    state_backup: Path = Path()
    runtime_dir: Path = Path()


@dataclass(frozen=True, slots=True)
class LaneWorktreeHandle:
    task_id: str
    round_num: int
    lane_id: str
    path: Path
    branch: str


# ── file paths ──────────────────────────────────────────────────────


@dataclass(slots=True)
class RunConfig:
    task_path: str = field(default_factory=lambda: str(_resolve_paths().task_card))
    max_rounds: int = DEFAULT_MAX_ROUNDS
    timeout: int = 0
    # When True, enforces liveness observation: a role whose heartbeat is missing
    # or older than heartbeat_ttl is treated as gone on the _wait_for_file path.
    # It does NOT auto-kill, and it does NOT cover dispatch paths that return an
    # artifact directly (_dispatch_with_artifact_fallback bypasses _wait_for_file).
    require_heartbeat: bool = False
    heartbeat_ttl: int = DEFAULT_HEARTBEAT_TTL_SEC
    auto_dispatch: bool = False
    dispatch_backend: str = DEFAULT_DISPATCH_BACKEND
    worker_backend: str = DEFAULT_WORKER_BACKEND
    reviewer_backend: str = DEFAULT_REVIEWER_BACKEND
    backend_preference: list[str] = field(default_factory=list)
    dispatch_timeout: int = DEFAULT_DISPATCH_TIMEOUT_SEC
    dispatch_retries: int = DEFAULT_DISPATCH_RETRIES
    dispatch_retry_base_sec: int = DEFAULT_DISPATCH_RETRY_BASE_SEC
    max_session_rounds: int = DEFAULT_MAX_SESSION_ROUNDS
    max_parallel_workers: int = DEFAULT_MAX_PARALLEL_WORKERS
    aggressive_parallelism: bool = False
    artifact_timeout: int = DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC
    worker_noop_as_error: bool = DEFAULT_WORKER_NOOP_AS_ERROR
    worker_noop_evidence_gating: bool = DEFAULT_WORKER_NOOP_EVIDENCE_GATING
    allow_dirty: bool = False
    clean_stale: bool = False
    cwd: str | None = None
    outcome_file: str | None = None
    verbose: bool = False
    # ── PM #3263: session context budget & timeout watchdog ──
    # All defaults are "disabled" (0 / None): zero behavior drift for
    # existing sessions. The authoritative task-mode value lives on the task
    # card `mode` key; RunConfig.task_mode is a debug override only.
    session_timeout_sec: int = 0
    context_token_budget: int = 0
    context_token_warn_pct: int = 80
    task_mode: str | None = None
    # ── PM #5503: explicit dsh build pin ──
    # Version string exactly as `dsh --version` prints it, or an install-tree
    # path that must contain the actual dsh executable. Non-empty by
    # construction: the default names the release build the dsh channel
    # targets. Checked by `python -m loop_kit check-dsh` (see docs/dsh-compat.md).
    dsh_target_build: str = DEFAULT_DSH_TARGET_BUILD


def _adapt_artifact_timeout_to_output_format(config: RunConfig, task_card: TaskCard) -> None:
    """Raise config.artifact_timeout when the task's output_format needs a long window.

    `RunConfig` is a mutable dataclass (`slots=True`), so adapting in place after the
    task_card is synchronized is safe. Falls back to no-op when output_format is missing.
    """
    fmt = str(task_card.get("output_format", "code"))
    new_to = _artifact_timeout_for_format(fmt, config.artifact_timeout)
    if new_to != config.artifact_timeout:
        config.artifact_timeout = new_to
        _log(f"artifact_timeout adapted: {new_to}s (output_format={fmt})")


@dataclass(frozen=True, slots=True)
class FeedEvent:
    ts: str
    level: str
    event: str
    data: dict[str, object]

    def as_payload(self) -> dict[str, object]:
        return {
            "ts": self.ts,
            "level": self.level,
            "event": self.event,
            "data": self.data,
        }


def _resolve_loop_dir(loop_dir: str | Path) -> Path:
    candidate = Path(loop_dir)
    if not candidate.is_absolute():
        candidate = ROOT / candidate
    return candidate.resolve()


def _build_loop_paths(loop_dir: Path) -> LoopPaths:
    resolved_dir = _resolve_loop_dir(loop_dir)
    context_dir = resolved_dir / "context"
    return LoopPaths(
        root=ROOT,
        dir=resolved_dir,
        state=resolved_dir / "state.json",
        task_card=resolved_dir / "task_card.json",
        review_request=resolved_dir / "review_request.json",
        review_report=resolved_dir / "review_report.json",
        work_report=resolved_dir / "work_report.json",
        fix_list=resolved_dir / "fix_list.json",
        summary=resolved_dir / "summary.json",
        logs=resolved_dir / "logs",
        archive=resolved_dir / "archive",
        lock=resolved_dir / "lock",
        config=resolved_dir / "config.json",
        tasks_dir=resolved_dir / "tasks",
        task_packet=resolved_dir / "task_packet.json",
        handoff_dir=resolved_dir / "handoff",
        context_dir=context_dir,
        module_map_file=context_dir / "module_map.json",
        project_facts=context_dir / "project_facts.md",
        pitfalls=context_dir / "pitfalls.md",
        patterns=context_dir / "patterns.jsonl",
        knowledge_db=context_dir / "knowledge.sqlite3",
        knowledge_lock=context_dir / "knowledge.lock",
        state_backup=resolved_dir / ".state.json.bak",
        runtime_dir=resolved_dir / "runtime",
    )


_stored_paths: LoopPaths | None = None


def _resolve_paths(paths: LoopPaths | None = None) -> LoopPaths:
    if paths is not None:
        return paths
    if _stored_paths is not None:
        return _stored_paths
    return _build_loop_paths(_LOOP_DIR)


def _configure_loop_paths(loop_dir: str | Path = ".loop") -> LoopPaths:
    global _stored_paths, _LOGS_DIR_ENSURED, _LOGS_DIR_ENSURED_PATH
    paths = _build_loop_paths(Path(loop_dir))
    _stored_paths = paths
    _LOGS_DIR_ENSURED = False
    _LOGS_DIR_ENSURED_PATH = None
    return paths


# Module-level path constants retained as initial defaults for LoopPaths construction.
# They are NOT referenced in any function body — all runtime access goes through _resolve_paths().
# Backward-compatible aliases for tests/external callers that access path globals directly.
# These are resolved lazily via __getattr__ below.
_DEFAULTS_DIR = Path(__file__).resolve().parent / "defaults"
_DEFAULT_FACTS_JSONL = _DEFAULTS_DIR / "facts.jsonl"
_DEFAULT_PITFALLS_JSONL = _DEFAULTS_DIR / "pitfalls.jsonl"
_DEFAULT_PATTERNS_JSONL = _DEFAULTS_DIR / "patterns.jsonl"

# Map of old global name -> LoopPaths attribute name for backward-compatible access.
_PATH_GLOBAL_ALIASES: dict[str, str] = {
    "LOOP_DIR": "dir",
    "LOGS_DIR": "logs",
    "RUNTIME_DIR": "runtime_dir",
    "ARCHIVE_DIR": "archive",
    "STATE_FILE": "state",
    "_STATE_BACKUP": "state_backup",
    "TASK_CARD": "task_card",
    "FIX_LIST": "fix_list",
    "WORK_REPORT": "work_report",
    "REVIEW_REQ": "review_request",
    "REVIEW_REPORT": "review_report",
    "LOCK_FILE": "lock",
    "_SUMMARY_FILE": "summary",
    "_CONFIG_FILE": "config",
    "_TASKS_DIR": "tasks_dir",
    "TASK_PACKET": "task_packet",
    "_HANDOFF_DIR": "handoff_dir",
    "_CONTEXT_DIR": "context_dir",
    "_MODULE_MAP_FILE": "module_map_file",
    "_PROJECT_FACTS_FILE": "project_facts",
    "_PITFALLS_FILE": "pitfalls",
    "_PATTERNS_FILE": "patterns",
    "_KNOWLEDGE_DB_FILE": "knowledge_db",
    "_KNOWLEDGE_WRITE_LOCK_FILE": "knowledge_lock",
}


def __getattr__(name: str) -> object:
    """Provide backward-compatible access to removed path globals via _resolve_paths()."""
    attr = _PATH_GLOBAL_ALIASES.get(name)
    if attr is not None:
        return getattr(_resolve_paths(), attr)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _resettable_files(paths: LoopPaths | None = None) -> list[Path]:
    resolved = _resolve_paths(paths)
    return [
        resolved.lock,
        resolved.state,
        resolved.state_backup,
        resolved.summary,
        resolved.work_report,
        resolved.review_report,
        resolved.review_request,
        resolved.fix_list,
        resolved.task_card,
        resolved.task_packet,
    ]


_RESETTABLE_FILES = _resettable_files()


def _loop_templates_dir(paths: LoopPaths | None = None) -> Path:
    resolved_paths = _resolve_paths(paths)
    return resolved_paths.dir / "templates"


def _worker_prompt_template_path(paths: LoopPaths | None = None) -> Path:
    return _loop_templates_dir(paths=paths) / "worker_prompt.txt"


def _reviewer_prompt_template_path(paths: LoopPaths | None = None) -> Path:
    return _loop_templates_dir(paths=paths) / "reviewer_prompt.txt"


def _display_path(path: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(ROOT).as_posix()
    except ValueError:
        return resolved.as_posix()


def _task_archive_dir(task_id: str, paths: LoopPaths | None = None) -> Path:
    resolved_paths = _resolve_paths(paths)
    return resolved_paths.archive / task_id


def _task_handoff_dir(task_id: str, paths: LoopPaths | None = None) -> Path:
    resolved_paths = _resolve_paths(paths)
    return resolved_paths.dir / "handoff" / task_id


def _critical_dependency_map_diagnostics() -> CriticalDependencyDiagnostics:
    sections: dict[str, CriticalDependencySection] = {
        section: {
            "owners": tuple(spec["owners"]),
            "depends_on": tuple(spec["depends_on"]),
            "contracts": tuple(spec["contracts"]),
        }
        for section, spec in _CRITICAL_DEPENDENCY_MAP.items()
    }
    known_symbols = globals()
    known_symbols = {**known_symbols, **dict.fromkeys(_PATH_GLOBAL_ALIASES)}
    missing_symbols: dict[str, list[str]] = {}
    for section in _CRITICAL_DEPENDENCY_SECTION_ORDER:
        spec = sections[section]
        unresolved = [
            symbol
            for symbol in (*spec["owners"], *spec["depends_on"], *spec["contracts"])
            if "[" not in symbol and symbol not in known_symbols
        ]
        if unresolved:
            missing_symbols[section] = unresolved
    return {
        "sections": sections,
        "missing_symbols": missing_symbols,
    }


def _render_critical_dependency_map_lines() -> list[str]:
    diagnostics = _critical_dependency_map_diagnostics()
    sections = diagnostics["sections"]
    lines: list[str] = []
    for section in _CRITICAL_DEPENDENCY_SECTION_ORDER:
        info = sections[section]
        lines.append(f"  {section}:")
        lines.append(f"    owners: {', '.join(info['owners'])}")
        lines.append(f"    depends_on: {', '.join(info['depends_on'])}")
        lines.append(f"    contracts: {', '.join(info['contracts'])}")
    missing_symbols = diagnostics["missing_symbols"]
    if not missing_symbols:
        lines.append("  integrity: OK")
    else:
        lines.append("  integrity: drift detected")
        for section in _CRITICAL_DEPENDENCY_SECTION_ORDER:
            missing = missing_symbols.get(section)
            if missing:
                lines.append(f"    {section}: {', '.join(missing)}")
    return lines


def _normalize_run_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _new_run_id() -> str:
    return f"run-{uuid.uuid4().hex}"


def _ensure_state_run_id(state: dict) -> str:
    run_id = _normalize_run_id(state.get("run_id"))
    if run_id is not None:
        state["run_id"] = run_id
        return run_id
    generated = _new_run_id()
    state["run_id"] = generated
    return generated


def _parse_artifact_identity(
    payload: object,
    *,
    artifact_label: str,
    require_run_id: bool = False,
) -> tuple[str, int, str | None]:
    if not isinstance(payload, dict):
        raise ValidationError(f"{artifact_label} must be a JSON object")
    raw_task_id = payload.get("task_id")
    if not isinstance(raw_task_id, str) or not raw_task_id.strip():
        raise ValidationError(f"{artifact_label} missing required non-empty field 'task_id'")
    raw_round = payload.get("round")
    if type(raw_round) is not int:
        raise ValidationError(f"{artifact_label} field 'round' must be int, got {type(raw_round).__name__}")
    run_id = _normalize_run_id(payload.get("run_id"))
    if require_run_id and run_id is None:
        raise ValidationError(f"{artifact_label} missing required non-empty field 'run_id'")
    return raw_task_id, raw_round, run_id


def _enforce_artifact_identity(
    payload: object,
    *,
    artifact_label: str,
    expected_task_id: str,
    expected_round: int,
    expected_run_id: str | None = None,
) -> dict[str, object]:
    actual_task_id, actual_round, actual_run_id = _parse_artifact_identity(
        payload,
        artifact_label=artifact_label,
        require_run_id=expected_run_id is not None,
    )
    if actual_task_id != expected_task_id:
        raise ValidationError(
            f"{artifact_label} field 'task_id' mismatch: expected {expected_task_id!r}, got {actual_task_id!r}"
        )
    if actual_round != expected_round:
        raise ValidationError(
            f"{artifact_label} field 'round' mismatch: expected {expected_round}, got {actual_round!r}"
        )
    if expected_run_id is not None and actual_run_id != expected_run_id:
        raise ValidationError(
            f"{artifact_label} field 'run_id' mismatch: expected {expected_run_id!r}, got {actual_run_id!r}"
        )
    return cast(dict[str, object], payload)


def _artifact_task_id(path: Path) -> str | None:
    """Return the task_id stored in a run artifact, or None when unreadable.

    Never raises, for the same reason as :func:`_artifact_run_id`: the caller
    needs "I cannot tell whose artifact this is", not an exception.
    """
    payload = _artifact_payload(path)
    if payload is None:
        return None
    task_id = payload.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        return None
    return task_id.strip()


def _artifact_payload(path: Path) -> dict[str, object] | None:
    """Load a run artifact as a dict, or None when unreadable/not a mapping."""
    try:
        payload = _load_json_with_limit(path, label=path.name)
    except (ConfigError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(payload, dict):
        return None
    return cast(dict[str, object], payload)


def _artifact_run_id(path: Path) -> str | None:
    """Return the run_id stored in a run artifact, or None when unreadable.

    Never raises: unreadable/corrupt/oversized artifacts are treated as having
    no identifiable run_id so the caller can decide how to handle them.
    """
    payload = _artifact_payload(path)
    if payload is None:
        return None
    return _normalize_run_id(payload.get("run_id"))


def _stale_run_artifact_paths(state: dict, *, paths: LoopPaths | None = None) -> list[tuple[str, Path, str]]:
    """Return ``(name, path, run_id)`` for each stale run artifact in the loop dir."""
    resolved = _resolve_paths(paths)
    state_run_id = _normalize_run_id(state.get("run_id"))
    stale: list[tuple[str, Path, str]] = []
    for name, path in (
        ("summary.json", resolved.summary),
        ("work_report.json", resolved.work_report),
        ("review_report.json", resolved.review_report),
    ):
        if not path.exists():
            continue
        artifact_run_id = _artifact_run_id(path)
        if artifact_run_id is None:
            continue
        if state_run_id is not None and artifact_run_id == state_run_id:
            continue
        stale.append((name, path, artifact_run_id))
    return stale


def _detect_stale_run_artifacts(state: dict, *, paths: LoopPaths | None = None) -> list[str]:
    """Return descriptions of stale run artifacts left in the loop dir.

    A run artifact (summary/work_report/review_report) is stale when it carries
    a ``run_id`` that does not match the current run (``state['run_id']``). A
    fresh run — no run_id in state yet — treats any run_id-bearing artifact as
    stale, since the loop dir should be clean before a new run starts.
    """
    return [f"{name} (run_id={run_id!r})" for name, _path, run_id in _stale_run_artifact_paths(state, paths=paths)]


def _archive_stale_run_artifacts(state: dict, *, paths: LoopPaths | None = None) -> list[Path]:
    """Move stale run artifacts to the task archive without replacing older files."""
    resolved = _resolve_paths(paths)
    moved: list[Path] = []
    for name, path, _run_id in _stale_run_artifact_paths(state, paths=resolved):
        task_id = state.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            payload = _load_json_with_limit(path, label=name)
            task_id = payload.get("task_id") if isinstance(payload, dict) else None
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValidationError(f"Unable to archive {name}: missing task_id")
        archive_dir = _task_archive_dir(task_id, paths=resolved)
        archive_dir.mkdir(parents=True, exist_ok=True)
        dest = archive_dir / name
        if dest.exists():
            timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            dest = archive_dir / f"{name}.{timestamp}"
            counter = 1
            while dest.exists():
                dest = archive_dir / f"{name}.{timestamp}.{counter}"
                counter += 1
        shutil.move(str(path), str(dest))
        moved.append(dest)
    return moved


def _fail_on_stale_run_artifacts(state: dict, *, paths: LoopPaths | None = None) -> None:
    """Fail fast when the loop dir contains stale run artifacts.

    Raises :class:`ValidationError` (no bare OSError/traceback) with a message
    naming the stale artifacts and suggesting how to clean them.
    """
    stale = _detect_stale_run_artifacts(state, paths=paths)
    if not stale:
        return
    raise ValidationError(
        "stale run artifacts detected in loop dir: "
        + ", ".join(stale)
        + ". Clean them before starting a new run — run `loop run --reset`, "
        + "or delete the stale files and re-run."
    )


def _partition_stale_run_artifacts(
    state: dict, *, paths: LoopPaths | None = None
) -> tuple[list[str], list[str]]:
    """Split stale artifacts into (archivable, foreign).

    An artifact is **archivable** when it belongs to the task this run is for:
    it is the residue of an earlier attempt at the same work, and archiving it
    lets the retry proceed (T-5487: an interrupted round left a summary behind
    and every retry died with rc=3, so the run could never be resumed).

    An artifact is **foreign** when it names a different task, or when its owner
    cannot be determined at all — we must not silently archive somebody else's
    evidence, and a directory we cannot attribute is a real error.
    """
    resolved = _resolve_paths(paths)
    state_task_id = state.get("task_id")
    own_task_id = state_task_id.strip() if isinstance(state_task_id, str) and state_task_id.strip() else None
    archivable: list[str] = []
    foreign: list[str] = []
    for name, path, run_id in _stale_run_artifact_paths(state, paths=resolved):
        artifact_task_id = _artifact_task_id(path)
        if own_task_id is not None and artifact_task_id == own_task_id:
            archivable.append(f"{name} (run_id={run_id!r})")
        else:
            foreign.append(f"{name} (run_id={run_id!r})")
    return archivable, foreign


def _reconcile_stale_run_artifacts(
    state: dict, *, task_id_fallback: str | None = None, paths: LoopPaths | None = None
) -> list[Path]:
    """Archive this task's own stale artifacts, abort on anybody else's.

    Replaces the old either/or dispatch that only archived on a fresh run and
    hard-failed otherwise (T-5487 never finished that half).
    """
    resolved = _resolve_paths(paths)
    effective_state = state
    if (
        _normalize_run_id(state.get("run_id")) is not None
        and not state.get("task_id")
        and isinstance(task_id_fallback, str)
        and task_id_fallback.strip()
    ):
        effective_state = {**state, "task_id": task_id_fallback.strip()}
    archivable, foreign = _partition_stale_run_artifacts(effective_state, paths=resolved)
    if foreign:
        raise ValidationError(
            "stale run artifacts detected in loop dir: "
            + ", ".join(foreign)
            + ". Clean them before starting a new run — run `loop run --reset`, "
            + "or delete the stale files and re-run."
        )
    if not archivable:
        return []
    return _archive_stale_run_artifacts(effective_state, paths=resolved)


def _archive_bus_file(
    path: Path,
    task_id: str,
    round_num: int,
    suffix: str,
    *,
    run_id: str | None = None,
) -> Path | None:
    if not path.exists():
        return None
    archive_round = round_num
    if suffix in _ROUND_ARTIFACT_NAMES:
        try:
            payload = _load_json_with_limit(path, label=path.name)
        except (ConfigError, json.JSONDecodeError, OSError) as e:
            raise ValidationError(f"Unable to archive {path.name}: {e}") from e
        artifact_label = f"{path.name} for archive suffix={suffix!r}"
        artifact_task_id, artifact_round, artifact_run_id = _parse_artifact_identity(
            payload,
            artifact_label=artifact_label,
            require_run_id=False,
        )
        if artifact_task_id != task_id:
            raise ValidationError(
                f"{artifact_label} field 'task_id' mismatch: expected {task_id!r}, got {artifact_task_id!r}"
            )
        if run_id is not None and artifact_run_id is not None and artifact_run_id != run_id:
            raise ValidationError(
                f"{artifact_label} field 'run_id' mismatch: expected {run_id!r}, got {artifact_run_id!r}"
            )
        if suffix in {"work_report", "review_report"}:
            if artifact_round > round_num:
                raise ValidationError(
                    f"{artifact_label} has future round {artifact_round}; current archive round is {round_num}"
                )
            archive_round = artifact_round
        elif artifact_round != round_num:
            raise ValidationError(
                f"{artifact_label} field 'round' mismatch: expected {round_num}, got {artifact_round!r}"
            )
    archive_dir = _task_archive_dir(task_id)
    archive_dir.mkdir(parents=True, exist_ok=True)
    dest = archive_dir / f"r{archive_round}_{suffix}.json"
    shutil.copy2(path, dest)
    return dest


def _prepare_bus_file(path: Path, task_id: str, round_num: int, suffix: str, *, run_id: str | None = None) -> None:
    _archive_bus_file(path, task_id, round_num, suffix, run_id=run_id)
    path.unlink(missing_ok=True)


def _clean_stale_state(state: dict, *keys: str) -> None:
    for key in keys:
        state.pop(key, None)


def _close_pipe(pipe: object | None) -> None:
    if pipe is None:
        return
    close = getattr(pipe, "close", None)
    if callable(close):
        with contextlib.suppress(OSError):
            close()


def _completed_proc(
    cmd: list[str],
    returncode: int | None,
    stdout: str,
    stderr: str,
    *,
    default_returncode: int = 1,
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        cmd,
        returncode if returncode is not None else default_returncode,
        stdout,
        stderr,
    )


def _archive_task_summary(task_id: str, paths: LoopPaths | None = None) -> Path | None:
    resolved_paths = _resolve_paths(paths)
    summary_path = resolved_paths.summary
    if not summary_path.exists():
        return None
    archive_dir = _task_archive_dir(task_id, paths=resolved_paths)
    archive_dir.mkdir(parents=True, exist_ok=True)
    dest = archive_dir / "summary.json"
    shutil.copy2(summary_path, dest)
    return dest


def _task_mode_from_card(task_card: object) -> str:
    """PM #3263 D6: card `mode` is authoritative; missing key defaults to
    ``generate`` (value validity is enforced upstream by
    ``_validate_task_card_contract``)."""
    if isinstance(task_card, dict):
        raw_mode = task_card.get("mode")
        if isinstance(raw_mode, str) and raw_mode.strip():
            return raw_mode.strip()
    return "generate"


def _summary_budget_block(
    *,
    config: RunConfig,
    state: dict,
    work: WorkReport | None,
    task_mode: str,
    timeout_counts: dict[str, int] | None = None,
    permanent_failures: int = 0,
    retries_total: int = 0,
) -> dict[str, object] | None:
    """PM #3263 T3.1: observation-only summary budget block (D3 fields).

    Returns ``None`` when every budget is disabled *and* the task card
    carries no explicit mode, preserving the legacy summary contract.
    Otherwise returns the D3 field set; single-round subprocesses report
    round-local token observations (the parent loop holds the cumulative
    ledger).
    """
    session_timeout_sec = int(config.session_timeout_sec or 0)
    context_budget = int(config.context_token_budget or 0)
    if session_timeout_sec <= 0 and context_budget <= 0 and task_mode == "generate":
        return None
    deadline_at = _session_deadline_from_state(state)
    session_fields = _session_budget_fields(
        deadline_at=deadline_at,
        budget_sec=float(session_timeout_sec),
    )
    observed_input: int | None = None
    observed_total: int | None = None
    if isinstance(work, dict):
        runtime_fields = _runtime_cost_and_token_fields(cast(dict[str, object], work), backend=config.worker_backend)
        observed_input = runtime_fields.get("input_tokens")
        observed_total = runtime_fields.get("total_tokens")
    context_report: dict[str, object] = {}
    if context_budget > 0:
        context_report = _context_budget_report(
            observed_input=observed_input,
            observed_total=observed_total,
            prompt_chars=None,
            budget=context_budget,
            warn_pct=config.context_token_warn_pct,
        )
    block: dict[str, object] = {
        "session_timeout_sec": session_timeout_sec,
        "session_elapsed_sec": session_fields.get("session_elapsed_sec"),
        "session_timed_out": bool(session_fields.get("session_timed_out")),
        "context_budget": context_budget,
        "context_budget_exceeded": bool(context_report.get("context_budget_exceeded", False)),
        "timeout_counts": dict(timeout_counts or {}),
        "permanent_failures": permanent_failures,
        "retries_total": retries_total,
        "task_mode": task_mode,
    }
    if context_report:
        block["context_input_tokens_observed"] = context_report.get("context_input_tokens_observed")
        block["context_total_tokens_observed"] = context_report.get("context_total_tokens_observed")
    return block


def _state_scope_workspace_unattributed(state: dict | None) -> list[str]:
    """Return the worker-unattributed workspace paths recorded on state, if any."""
    if not isinstance(state, dict):
        return []
    raw = state.get("scope_workspace_unattributed")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw]


def _write_round_summary(
    *,
    task_id: str,
    run_id: str,
    outcome: str,
    round_num: int,
    base_sha: str,
    head_sha: str,
    files_changed: list[str],
    review_non_blocking: list[str],
    round_details: list[dict],
    paths: LoopPaths | None = None,
    exit_code: int = 0,
    decision: str = "",
    review_origin: str = "",
    review_blocking: list[str] | None = None,
    worker_notes: str = "",
    duration_ms: int = 0,
    knowledge_updates: KnowledgeUpdates | None = None,
    budget: dict[str, object] | None = None,
    state: dict | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    resolved_paths.summary.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "task_id": task_id,
        "run_id": run_id,
        "outcome": outcome,
        "rounds": round_num,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "files_changed": files_changed,
        "review_non_blocking": review_non_blocking,
        "round_details": round_details,
        "exit_code": exit_code,
        "reviewer_identity": _reviewer_dispatch_identity(
            resolved_paths, task_id=task_id, run_id=run_id, round_num=round_num
        ),
    }
    if decision:
        payload["decision"] = decision
    # 决策来源, 供下游 (PM/ATR bridge) 区分"独立评审裁决"与"worker 自评".
    # 只标注 review_report 通道--self_report / 空值一律不写, 下游见到缺失即按
    # 不可信处理 (fail-closed), 不要在这里给默认值.
    if review_origin:
        payload["review_origin"] = review_origin
    if review_blocking:
        payload["review_blocking"] = review_blocking
    if worker_notes:
        payload["worker_notes"] = worker_notes
    if duration_ms:
        payload["duration_ms"] = duration_ms
    if knowledge_updates:
        payload["knowledge_updates"] = knowledge_updates
    # PM #3263 T3.1: optional budget block — written only when explicitly
    # provided by the caller (default None keeps the legacy summary contract).
    if budget is not None:
        payload["budget"] = budget
    # Visibility-only warning: paths that changed in the shared workspace but are
    # not part of this worker's commit. Never affects outcome/verdict/rollback.
    unattributed = _state_scope_workspace_unattributed(state)
    if unattributed:
        payload["scope_workspace_unattributed"] = unattributed
    resolved_paths.summary.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    # Terminal event for observability
    _emit_event(
        "terminal",
        {
            "outcome": outcome,
            "rounds": round_num,
            "decision": decision,
            "task_id": task_id,
            "run_id": run_id,
            "files_changed": files_changed,
            "exit_code": exit_code,
        },
        paths=resolved_paths,
    )


def _emit_event(
    event_type: str,
    payload: dict[str, object] | None = None,
    *,
    paths: LoopPaths | None = None,
) -> None:
    """Append a JSON event line to the events.jsonl stream."""
    resolved_paths = _resolve_paths(paths)
    event_file = resolved_paths.dir / "events.jsonl"
    data: dict[str, object] = {"event": event_type, "ts": _ts()}
    if payload:
        data.update(payload)
    try:
        with event_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError:
        pass  # best-effort, never block on event I/O


def _archive_state_for_round(
    task_id: str,
    round_num: int,
    run_id: str | None = None,
    paths: LoopPaths | None = None,
) -> Path | None:
    """Capture the pre-round state snapshot once for this round."""
    resolved_paths = _resolve_paths(paths)
    dest = _task_archive_dir(task_id, paths=resolved_paths) / f"r{round_num}_state.json"
    if dest.exists():
        return dest
    return _archive_bus_file(resolved_paths.state, task_id, round_num, "state", run_id=run_id)


def _copy_outcome_file(outcome_file: str | None, paths: LoopPaths | None = None) -> None:
    """Copy summary.json to the specified outcome_file path."""
    if not outcome_file:
        return
    resolved_paths = _resolve_paths(paths)
    summary_path = resolved_paths.summary
    if not summary_path.exists():
        _log(f"Warning: summary.json not found, cannot copy to outcome-file: {outcome_file}")
        return
    try:
        dest = Path(outcome_file)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(summary_path, dest)
    except OSError as e:
        _log(f"Warning: failed to copy outcome file to {outcome_file}: {e}")


_VERIFICATION_MAX_OUTPUT_BYTES = 4096
_VERIFICATION_DEFAULT_TIMEOUT_SEC = 30

# `expected_output` semantics (2026-12-07, T-6311).
#
# The original rule was a bare substring test: `expected in output`. That reads
# a *count* as a *string*, so a card that wrote `52 passed` failed a run whose
# worker had actually produced `54 passed` -- exit 0, every selected test green,
# round still marked failed. Measured on the real queue: 42 failed rows, and
# this class is the one that turns correct work into a red row (T-6311 itself,
# plus any card whose expected count was stale by the time it ran).
#
# Four forms are recognised, in this order:
#   ""              -> no output check, exit code alone decides (unchanged)
#   ">=N <label>"   -> output must contain a "<M> <label>" fragment with M >= N
#                      e.g. ">=52 passed" is satisfied by "54 passed in 0.9s"
#   "re:<regex>"    -> regex search, JSON-escaped backslashes allowed
#   "<literal>"     -> literal substring (unchanged, so old cards keep working)
#
# `>=N` is deliberately a *lower* bound, not `==N`: the failure mode we are
# removing is "more tests ran than the card predicted". Over-running tests is
# evidence the work is done, never a reason to fail the round. A card that must
# pin an exact count can write `re:^54 passed`.
#
# The bound compares the *number found in the output*, not the number of times
# the label appears -- `54 passed` contains the label once, and a card that
# means "at least 52 tests passed" must be satisfied by it.
_VERIFICATION_MIN_COUNT_RE = re.compile(r"^>=\s*(\d+)\s+(\S.*)$")
_VERIFICATION_REGEX_PREFIX = "re:"


def _verification_expected_matches(expected: str, output: str) -> tuple[bool, str]:
    """Satisfy an ``expected_output`` spec against command output.

    Returns ``(ok, note)`` where ``note`` explains the decision in the words
    used by the failing round message, so an operator reading ``state.json``
    sees why the check failed rather than guessing.
    """
    if not expected or expected.isspace():
        return True, ""
    min_count = _VERIFICATION_MIN_COUNT_RE.match(expected)
    if min_count:
        threshold = int(min_count.group(1))
        label = min_count.group(2)
        found = re.findall(r"(\d[\d,]*)\s+" + re.escape(label), output)
        numbers = [int(raw.replace(",", "")) for raw in found]
        best = max(numbers) if numbers else None
        if best is not None and best >= threshold:
            return True, ""
        if best is None:
            return False, f"expected a '<number> {label}' fragment, found none"
        return False, f"expected at least {threshold} {label!r}, found {best}"
    if expected.startswith(_VERIFICATION_REGEX_PREFIX):
        raw = expected[len(_VERIFICATION_REGEX_PREFIX) :]
        try:
            compiled = re.compile(raw)
        except re.error as exc:
            # A malformed pattern is a card defect. Fail closed with the reason
            # named, so it is not mistaken for the command itself failing.
            return False, f"invalid expected_output regex {raw!r}: {exc}"
        if compiled.search(output):
            return True, ""
        return False, f"expected pattern /{raw}/ not found in output"
    if expected in output:
        return True, ""
    return False, f"expected substring {expected[:80]!r} not found in output"


def _execute_verification_check(verification: VerificationSpec) -> VerificationResult:
    """Execute a verification command safely and return its result.

    The command is run in a subprocess with timeout and output truncation.
    This function is called by the orchestrator, NOT exposed to the LLM.
    """
    cmd = verification.get("command", "").strip()
    if not cmd:
        return {"passed": False, "output": "(no command)", "exit_code": -1, "command": "", "expected_output": ""}
    expected = str(verification.get("expected_output", "")).strip()
    timeout_sec = int(
        verification.get("timeout_sec", _VERIFICATION_DEFAULT_TIMEOUT_SEC) or _VERIFICATION_DEFAULT_TIMEOUT_SEC
    )
    cwd_raw = verification.get("cwd")
    cwd = str(ROOT) if not cwd_raw else str(cwd_raw)
    import shlex

    try:
        cmd_list = shlex.split(cmd, posix=(os.name != "nt"))
        if os.name == "nt":
            # shlex(posix=False) keeps surrounding quotes inside the token,
            # unlike the Windows CRT which strips them when the child parses its
            # command line. Without this, `python -c "print(42)"` would reach
            # Python as the *string literal* '"print(42)"'. Strip matching outer
            # quotes per token; subprocess.list2cmdline re-quotes as needed, so
            # `"C:\Program Files\py.exe"` still normalises to a usable path.
            cmd_list = [
                t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t
                for t in cmd_list
            ]
    except ValueError:
        return {
            "passed": False,
            "output": f"(invalid command: {cmd[:100]})",
            "exit_code": -1,
            "command": cmd,
            "expected_output": expected,
        }
    try:
        result = subprocess.run(
            cmd_list,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            cwd=cwd,
        )
        output = result.stdout + result.stderr
        if len(output) > _VERIFICATION_MAX_OUTPUT_BYTES:
            output = output[:_VERIFICATION_MAX_OUTPUT_BYTES] + "\n...[truncated]"
        passed = result.returncode == 0
        combined = result.stdout + result.stderr
        mismatch = ""
        if passed:
            matched, mismatch = _verification_expected_matches(expected, combined)
            passed = matched
        return {
            "passed": passed,
            "output": output,
            "exit_code": result.returncode,
            "command": cmd,
            "expected_output": expected,
            "expected_mismatch": mismatch,
        }
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "output": f"(timed out after {timeout_sec}s)",
            "exit_code": -1,
            "command": cmd,
            "expected_output": expected,
        }
    except OSError as e:
        return {
            "passed": False,
            "output": f"(execution error: {e})",
            "exit_code": -1,
            "command": cmd,
            "expected_output": expected,
        }


_VERIFICATION_MESSAGE_COMMAND_CHARS = 120
_VERIFICATION_MESSAGE_OUTPUT_TAIL_CHARS = 500


def _verification_failure_message(verification_result: VerificationResult) -> str:
    """Render a diagnosable, bounded message for a FAILed verification check.

    The message must name the gate (``verification``), carry the failing exit
    code, and show enough of the command and output to tell the operator which
    check broke -- without pasting a multi-kilobyte command or log into
    ``state.json``, the round summary and the task card.
    """
    command = str(verification_result.get("command", "")).strip()
    exit_code = verification_result.get("exit_code", -1)
    if len(command) > _VERIFICATION_MESSAGE_COMMAND_CHARS:
        shown_command = command[:_VERIFICATION_MESSAGE_COMMAND_CHARS] + "..."
    else:
        shown_command = command
    message = f"verification command failed: `{shown_command}` (exit={exit_code})"
    mismatch = str(verification_result.get("expected_mismatch", "")).strip()
    if mismatch:
        # exit=0 + red round is the confusing case; say which side disagreed.
        message += f"\n  expected_output not satisfied: {mismatch}"
    output = str(verification_result.get("output", ""))
    if output.strip():
        message += "\n  output (tail): " + output[-_VERIFICATION_MESSAGE_OUTPUT_TAIL_CHARS:]
    return message


def _verification_failed(verification_result: VerificationResult) -> bool:
    """Whether an executed verification check must stop the round before review."""
    return not verification_result.get("passed", False)


# Windows note: msvcrt byte-range locks are MANDATORY — the locked bytes become
# unreadable to every other handle, unlike POSIX flock which is purely advisory.
# Lock byte 0 (inside EOF, so two processes genuinely conflict on it). The cost
# is that on Windows the `pid:` record is not readable while the lock is held,
# so `_repo_lock_diagnostic` degrades to "holder unknown" there. Do NOT relocate
# the lock past EOF to dodge that: an off-EOF range does not reliably serialise
# two processes (observed: a conflicting `loop run` proceeded as if unlocked).
def _lock_file(handle) -> None:
    if os.name == "nt":
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(handle) -> None:
    if os.name == "nt":
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class _LoopLock:
    def __init__(self, path: Path):
        self.path = path
        self._handle = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = open(self.path, "a+b")  # noqa: SIM115
        except OSError as e:
            # Windows byte-range locks can make opening the held lock file fail
            # with PermissionError before any lock attempt — that is a conflict
            # (another holder), not a generic IO error.
            raise RuntimeError(f"another orchestrator instance is already running ({self.path})") from e
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(f"pid:{os.getpid()}\n".encode())
                handle.flush()
            handle.seek(0)
        except OSError as e:
            # close() may itself fail with OSError (it flushes buffered data
            # that targets the mandatory-locked byte on Windows). Letting that
            # escape would MASK this RuntimeError and downgrade a lock conflict
            # into a generic "repo lock unavailable" report.
            with contextlib.suppress(OSError):
                handle.close()
            raise RuntimeError(f"another orchestrator instance is already running ({self.path})") from e
        try:
            _lock_file(handle)
            self._handle = handle
        except OSError as e:
            with contextlib.suppress(OSError):
                handle.close()  # must not mask the conflict RuntimeError (see above)
            raise RuntimeError(f"another orchestrator instance is already running ({self.path})") from e

    def write_pid_record(self) -> None:
        """Best-effort (re)write of the ``pid:`` record for diagnostics.

        Must go through the lock-holding handle: on Windows the mandatory
        byte-range lock denies access to *any other handle*, so the previous
        ``lock_path.write_text(...)`` opened with mode "w" truncated the file
        and then failed, leaving the record EMPTY. Same-handle access to our
        own locked range is allowed. No-op when the record already matches.
        """
        handle = self._handle
        if handle is None:
            return
        record = f"pid:{os.getpid()}\n"
        try:
            handle.seek(0)
            if handle.read().decode("utf-8", errors="replace") == record:
                return
        except OSError:
            return
        try:
            handle.seek(0)
            handle.truncate(0)
            handle.write(record.encode())
            handle.flush()
        except OSError:
            pass  # diagnostics only; never gate locking on the record

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        try:
            handle.seek(0)
            _unlock_file(handle)
        finally:
            handle.close()

    def __enter__(self) -> "_LoopLock":
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        self.release()


def _acquire_run_lock(paths: LoopPaths | None = None) -> _LoopLock:
    resolved_paths = _resolve_paths(paths)
    _cleanup_stale_lock(resolved_paths.lock)
    lock = _LoopLock(resolved_paths.lock)
    lock.acquire()
    return lock


def _cleanup_stale_lock(lock_path: Path) -> None:
    """Remove the lock file if the PID it contains is no longer alive."""
    if not lock_path.exists():
        return
    try:
        first_line = lock_path.read_text(encoding="utf-8").split("\n")[0]
        if not first_line.startswith("pid:"):
            return
        pid_str = first_line[4:].strip()
        lock_pid = int(pid_str)
    except (OSError, ValueError, IndexError):
        return
    if lock_pid == os.getpid():
        return
    try:
        os.kill(lock_pid, 0)
    except OSError:
        with contextlib.suppress(OSError):
            lock_path.unlink()
        _log(f"Cleaned up orphan lock file from PID {lock_pid}: {lock_path}")


_REPO_LOCK_DIR_NAME = "loop-kit-repo-locks"


def _repo_lock_root_for(root: Path) -> Path:
    """Resolve the canonical repo root used for lock hashing."""
    if _is_git_repo_root(root):
        try:
            toplevel = _git_at(root, "rev-parse", "--show-toplevel")
        except RuntimeError:
            pass
        else:
            if toplevel.strip():
                return Path(toplevel.strip()).resolve()
    return root.resolve()


def _repo_lock_path(root: Path | None = None) -> Path:
    """Repo-level mutex lock path: /tmp/loop-kit-repo-locks/<sha256(root)>.lock."""
    resolved = _repo_lock_root_for(root if root is not None else ROOT)
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()
    lock_dir = Path(tempfile.gettempdir()) / _REPO_LOCK_DIR_NAME
    return lock_dir / f"{digest}.lock"


def _repo_lock_diagnostic(lock_path: Path) -> str:
    """Best-effort holder description; never raises, content never executed."""
    try:
        first = lock_path.read_text(encoding="utf-8", errors="replace")[:64].split("\n")[0]
        if first.startswith("pid:"):
            pid = int(first[4:].strip())
            if pid != os.getpid() and _pid_is_live(pid):
                return f"held by pid {pid}"
            return f"stale or reused pid record ({pid})"
    except (OSError, ValueError, IndexError):
        pass
    return "holder unknown"


def _pid_is_live(pid: int) -> bool:
    """PID liveness probe: kill(pid, 0). Diagnostics only; never gates locking.

    REFINE-2 simplification: the /proc/<pid>/stat start-time comparison was
    removed as dead code — the lock file records only ``pid:`` (no recorded
    start-ticks side to compare against), so that check was a tautology.
    """
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _acquire_repo_lock(paths: LoopPaths | None = None, root: Path | None = None) -> _LoopLock:
    """Acquire the repo-level mutex. flock is the sole authority.

    Never unlinks the lock file (avoids the unlink->recreate inode race present
    in the legacy loop-dir cleanup path). PID record is overwritten after a
    successful acquisition; on conflict it is read for diagnostics only.
    """
    _ = paths  # interface symmetry with _acquire_run_lock
    lock_path = _repo_lock_path(root=root)
    try:
        lock = _LoopLock(lock_path)
        lock.acquire()
    except RuntimeError as e:
        holder = _repo_lock_diagnostic(lock_path)
        raise RuntimeError(f"another loop run is already using this working tree ({holder}) (lock: {lock_path})") from e
    except OSError as e:
        raise RuntimeError(f"repo lock unavailable ({lock_path}): {e}") from e
    lock.write_pid_record()
    return lock


def _heartbeat_path(role: str, paths: LoopPaths | None = None) -> Path:
    resolved_paths = _resolve_paths(paths)
    return resolved_paths.runtime_dir / f"{role}.heartbeat.json"


def _dispatch_log_path(role: str, paths: LoopPaths | None = None) -> Path:
    resolved_paths = _resolve_paths(paths)
    return resolved_paths.logs / f"{role}_dispatch.log"


def _feed_log_path(paths: LoopPaths | None = None) -> Path:
    resolved_paths = _resolve_paths(paths)
    return resolved_paths.logs / "feed.jsonl"


DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 3


# ── logging ─────────────────────────────────────────────────────────
def _ts() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rotate_log_file(
    path: Path, max_bytes: int = DEFAULT_LOG_MAX_BYTES, backup_count: int = DEFAULT_LOG_BACKUP_COUNT
) -> None:
    if not path.exists():
        return
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size < max_bytes:
        return
    for i in range(backup_count, 1, -1):
        src = path.with_suffix(f"{path.suffix}.{i - 1}")
        dest = path.with_suffix(f"{path.suffix}.{i}")
        if src.exists():
            if dest.exists() and i == backup_count:
                dest.unlink(missing_ok=True)
            src.replace(dest)
    path.replace(path.with_suffix(f"{path.suffix}.1"))


_HEARTBEAT_IDENTITY_READY = threading.Event()


def _set_feed_task_id(task_id: str | None) -> None:
    global _FEED_TASK_ID
    _FEED_TASK_ID = task_id
    if task_id is None:
        _HEARTBEAT_IDENTITY_READY.clear()
        _set_feed_round(None)
        _set_feed_run_id(None)


def _normalize_feed_task_route_policy(policy: object) -> str:
    if isinstance(policy, str):
        normalized = policy.strip().lower()
        if normalized in _FEED_TASK_ROUTE_POLICY_CHOICES:
            return normalized
    return _DEFAULT_FEED_TASK_ROUTE_POLICY


def _set_feed_task_route_policy(policy: str | None) -> None:
    global _FEED_TASK_ROUTE_POLICY
    if policy is None:
        _FEED_TASK_ROUTE_POLICY = _DEFAULT_FEED_TASK_ROUTE_POLICY
        return
    _FEED_TASK_ROUTE_POLICY = _normalize_feed_task_route_policy(policy)


def _set_feed_round(round_num: int | None) -> None:
    global _FEED_ROUND
    _FEED_ROUND = round_num


def _set_feed_run_id(run_id: str | None) -> None:
    global _FEED_RUN_ID
    _FEED_RUN_ID = _normalize_run_id(run_id)
    if _FEED_TASK_ID and _FEED_RUN_ID:
        _HEARTBEAT_IDENTITY_READY.set()
    else:
        _HEARTBEAT_IDENTITY_READY.clear()


def _current_feed_run_id() -> str | None:
    return _FEED_RUN_ID


def _feed_data(
    *,
    task_id: str | None = None,
    round_num: int | None = None,
    role: str | None = None,
    **extra: object,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "task_id": task_id if task_id is not None else _FEED_TASK_ID,
        "round": round_num if round_num is not None else _FEED_ROUND,
    }
    if role is not None:
        payload["role"] = role
    payload.update(extra)
    return payload


def _feed_quarantine_log_path(paths: LoopPaths | None = None) -> Path:
    resolved_paths = _resolve_paths(paths)
    return resolved_paths.logs / _FEED_QUARANTINE_LOG_FILENAME


def _normalize_payload_task_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _route_feed_event(
    payload_data: dict[str, object],
    *,
    paths: LoopPaths | None = None,
) -> tuple[Path, dict[str, object]]:
    resolved_task_id = _FEED_TASK_ID
    main_path = _feed_log_path(paths=paths)
    if resolved_task_id is None:
        return main_path, payload_data

    observed_task_id = _normalize_payload_task_id(payload_data.get("task_id"))
    if observed_task_id is None:
        payload_data["task_id"] = resolved_task_id
        return main_path, payload_data
    if observed_task_id == resolved_task_id:
        return main_path, payload_data

    route_policy = _normalize_feed_task_route_policy(_FEED_TASK_ROUTE_POLICY)
    payload_data["_feed_route"] = "task_mismatch"
    payload_data["_feed_route_policy"] = route_policy
    payload_data["_feed_expected_task_id"] = resolved_task_id
    payload_data["_feed_observed_task_id"] = observed_task_id
    if route_policy == FEED_TASK_ROUTE_POLICY_QUARANTINE:
        payload_data["_feed_route_target"] = "quarantine"
        return _feed_quarantine_log_path(paths=paths), payload_data
    payload_data["_feed_route_target"] = "main"
    payload_data["_feed_route_action"] = "retained" if route_policy == FEED_TASK_ROUTE_POLICY_RETAIN else "tagged"
    return main_path, payload_data


def _ensure_logs_dir(paths: LoopPaths | None = None) -> None:
    global _LOGS_DIR_ENSURED
    global _LOGS_DIR_ENSURED_PATH
    resolved_paths = _resolve_paths(paths)
    logs_dir = resolved_paths.logs
    current_logs_dir = _normalized_abs(logs_dir)
    if _LOGS_DIR_ENSURED and current_logs_dir == _LOGS_DIR_ENSURED_PATH and logs_dir.is_dir():
        return
    logs_dir.mkdir(parents=True, exist_ok=True)
    _LOGS_DIR_ENSURED = True
    _LOGS_DIR_ENSURED_PATH = current_logs_dir


def _feed_event(
    event: str,
    *,
    level: str = "info",
    data: dict[str, object] | None = None,
    paths: LoopPaths | None = None,
) -> None:
    payload_data: dict[str, object] = dict(data or {})
    feed_path, payload_data = _route_feed_event(payload_data, paths=paths)
    _ensure_logs_dir(paths=paths)
    _rotate_log_file(feed_path)
    payload = FeedEvent(ts=_ts(), level=level, event=event, data=payload_data)
    with open(feed_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(payload.as_payload(), ensure_ascii=False) + "\n")


def _log(msg: str, paths: LoopPaths | None = None) -> None:
    ts = _ts()
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    resolved_paths = _resolve_paths(paths)
    _ensure_logs_dir(paths=resolved_paths)
    log_path = resolved_paths.logs / "orchestrator.log"
    _rotate_log_file(log_path)
    entry: dict[str, object] = {"ts": ts, "msg": msg}
    if _FEED_TASK_ID:
        entry["task_id"] = _FEED_TASK_ID
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    _feed_event(FEED_LOG, data=_feed_data(role="orchestrator", message=msg), paths=resolved_paths)


def _normalized_abs(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _enforce_payload_size(path: Path, *, label: str, max_bytes: int | None = None) -> None:
    effective_max_bytes = MAX_JSON_PAYLOAD_BYTES if max_bytes is None else max_bytes
    try:
        size = path.stat().st_size
    except OSError:
        raise
    if size > effective_max_bytes:
        raise ConfigError(f"{label} exceeds maximum size ({size} bytes > {effective_max_bytes} bytes)")


def _load_json_with_limit(path: Path, *, label: str) -> object:
    _enforce_payload_size(path, label=label)
    return json.loads(path.read_text(encoding="utf-8"))


def _redact_sensitive_log_text(text: str) -> str:
    redacted = _BEARER_TOKEN_RE.sub(r"\1 [REDACTED]", text)
    redacted = _KEY_VALUE_SECRET_RE.sub(r"\1\2[REDACTED]", redacted)
    redacted = _JSON_SECRET_RE.sub(r"\1[REDACTED]\3", redacted)
    redacted = _OPENAI_KEY_RE.sub("sk-[REDACTED]", redacted)
    return redacted


def _read_json_if_exists(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return cast(dict, _load_json_with_limit(path, label=path.name))
    except ConfigError as e:
        _log(f"Error: {e}")
        raise
    except json.JSONDecodeError as e:
        _log(f"Warning: {path.name} has invalid JSON: {e}")
        return None
    except OSError:
        return None


def _heartbeat_age_sec(path: Path, now: float | None = None) -> float | None:
    if not path.exists():
        return None
    if now is None:
        now = time.time()
    return max(0.0, now - path.stat().st_mtime)


def _role_is_alive(role: str, ttl_sec: int) -> tuple[bool, str]:
    hb = _heartbeat_path(role)
    age = _heartbeat_age_sec(hb)
    if age is None:
        return False, f"{role} heartbeat missing ({hb})"
    if age > ttl_sec:
        return False, f"{role} heartbeat stale: age={age:.1f}s > ttl={ttl_sec}s ({hb})"
    data = _read_json_if_exists(hb)
    pid = data.get("pid") if isinstance(data, dict) else "?"
    return True, f"{role} alive (pid={pid}, age={age:.1f}s)"


def _auto_dispatch_heartbeat_payload(
    role: str,
    task_id: str | None,
    round_num: int | None,
) -> dict[str, object]:
    identity: dict[str, object] = {"identity_available": False}
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        # comm may contain spaces and parentheses; field 22 follows the final ')'.
        start_ticks = int(Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])
        if boot_id:
            identity = {"identity_available": True, "boot_id": boot_id, "start_ticks": start_ticks}
    except (OSError, ValueError, IndexError):
        pass
    return {
        "task_id": task_id if task_id is not None else _FEED_TASK_ID,
        "run_id": _current_feed_run_id(),
        "round": round_num if round_num is not None else _FEED_ROUND,
        "role": role,
        "pid": os.getpid(),
        **identity,
        "monotonic_ns": time.monotonic_ns(),
        "wall_utc": _ts(),
        "source": "loop" if role == "orchestrator" else "auto_dispatch",
    }


_HEARTBEAT_SEQUENCES: dict[str, int] = {}
_HEARTBEAT_WRITE_LOCK = threading.Lock()


def _write_heartbeat(role: str, task_id: str | None, round_num: int | None) -> None:
    """30 s 拍 / 120 s TTL = 容许丢 3 拍; sequence is per producer/role.

    Snapshots are atomic; the shared journal is locked across round processes.
    Never mirror orchestrator liveness into a dispatch role's snapshot.
    """
    with _HEARTBEAT_WRITE_LOCK:
        payload = _auto_dispatch_heartbeat_payload(role, task_id, round_num)
        _HEARTBEAT_SEQUENCES[role] = _HEARTBEAT_SEQUENCES.get(role, 0) + 1
        payload["seq"] = _HEARTBEAT_SEQUENCES[role]
        hb = _heartbeat_path(role)
        hb.parent.mkdir(parents=True, exist_ok=True)
        temporary = hb.with_name(f".{hb.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(temporary, hb)
        journal = _resolve_paths().logs / "liveness.jsonl"
        journal.parent.mkdir(parents=True, exist_ok=True)
        with journal.open("a+", encoding="utf-8") as handle:
            if os.name != "nt":
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
                handle.flush()
                handle.seek(0)
                lines = handle.readlines()
                if len(lines) > 200:
                    handle.seek(0)
                    handle.truncate()
                    handle.writelines(lines[-100:])
                    handle.flush()
            finally:
                if os.name != "nt":
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        _feed_event(FEED_HEARTBEAT, data=payload)


def _run_auto_dispatch_heartbeat_writer(
    role: str,
    stop_event: threading.Event,
    interval_sec: float,
    task_id: str | None,
    round_num: int | None,
) -> None:
    sleep_sec = max(1.0, float(interval_sec))
    while not stop_event.is_set():
        if role == "orchestrator" and not _HEARTBEAT_IDENTITY_READY.wait(timeout=0.1):
            continue
        if stop_event.is_set():
            break
        try:
            _write_heartbeat(role, task_id, round_num)
        except OSError as exc:
            _log(f"Heartbeat write failed for {role}: {exc}")
        stop_event.wait(sleep_sec)


def _stop_auto_dispatch_heartbeat(role: str) -> None:
    with _AUTO_DISPATCH_HEARTBEAT_LOCK:
        active = _AUTO_DISPATCH_HEARTBEATS.pop(role, None)
    if active is None:
        return
    stop_event, thread = active
    stop_event.set()
    thread.join(timeout=_AUTO_DISPATCH_HEARTBEAT_JOIN_TIMEOUT_SEC)


def _start_auto_dispatch_heartbeat(
    role: str,
    *,
    heartbeat_ttl_sec: int,
    task_id: str | None,
    round_num: int | None,
) -> None:
    _stop_auto_dispatch_heartbeat(role)
    interval_sec = float(DEFAULT_HEARTBEAT_INTERVAL_SEC)
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_run_auto_dispatch_heartbeat_writer,
        args=(role, stop_event, interval_sec, task_id, round_num),
        daemon=True,
        name=f"loop-kit-{role}-heartbeat",
    )
    with _AUTO_DISPATCH_HEARTBEAT_LOCK:
        _AUTO_DISPATCH_HEARTBEATS[role] = (stop_event, thread)
    try:
        thread.start()
    except Exception:
        with _AUTO_DISPATCH_HEARTBEAT_LOCK:
            current = _AUTO_DISPATCH_HEARTBEATS.get(role)
            if current is not None and current[0] is stop_event:
                _AUTO_DISPATCH_HEARTBEATS.pop(role, None)
        raise


def _extract_codex_thread_id(stdout: str) -> str | None:
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "thread.started":
            tid = obj.get("thread_id")
            if isinstance(tid, str) and tid:
                return tid
    return None


def _extract_opencode_session_id(stdout: str) -> str | None:
    """Extract the session ID from step_start JSON events in opencode output."""
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "step_start":
            part = obj.get("part")
            if isinstance(part, dict):
                session_id = part.get("sessionID")
                if isinstance(session_id, str) and session_id.strip():
                    return session_id.strip()
    return None


def _extract_dsh_session_id(stdout: str) -> str | None:
    """Extract the session ID from dsh headless NDJSON output.

    ``dsh --profile headless --json`` emits one JSON object per line. The
    session id appears on the first line (``{"type": "session", "sessionId":
    …}``) and again on the final line (``{"type": "final", "sessionId": …}``).
    Reading it back is the ONLY way to resume: the headless app refuses
    ``--session-id`` for an id it has not persisted (``session "<id>" does not
    exist; omit --session-id to start a new Session``), so the id cannot be
    chosen up front the way claude's can. Without this the backend would start a
    fresh session every round and a multi-round worker would silently lose its
    own previous round.
    """
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") in ("session", "final"):
            session_id = obj.get("sessionId")
            if isinstance(session_id, str) and session_id.strip():
                return session_id.strip()
    return None


def _flatten_text_payload(value: object, max_depth: int = 10) -> str:
    def _flatten(value: object, depth: int) -> str:
        if depth <= 0:
            return ""
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, list):
            parts = [_flatten(item, depth - 1) for item in value]
            return " ".join(part for part in parts if part).strip()
        if isinstance(value, dict):
            for key in ("text", "message", "content", "output_text", "value"):
                if key in value:
                    text = _flatten(value.get(key), depth - 1)
                    if text:
                        return text
        return ""

    return _flatten(value, max_depth)


def _truncate_summary_text(text: str, max_len: int = 120) -> str:
    normalized = " ".join(text.split())
    if len(normalized) <= max_len:
        return normalized
    return normalized[: max_len - 3].rstrip() + "..."


def _truncate_text_tail(text: str, max_len: int, *, marker: str = _TRACEBACK_TRUNCATION_MARKER) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= len(marker):
        return marker[-max_len:]
    keep_len = max_len - len(marker)
    return marker + text[-keep_len:]


def _build_exception_diagnostics(exc: BaseException) -> ExceptionDiagnostics:
    exception_type_raw = type(exc).__name__.strip() or "Exception"
    exception_type = _truncate_summary_text(exception_type_raw, max_len=_LANE_EXCEPTION_TYPE_MAX_LEN)
    raw_message = str(exc).strip()
    if not raw_message:
        raw_message = repr(exc)
    redacted_message = _redact_sensitive_log_text(raw_message)
    message = _truncate_summary_text(redacted_message, max_len=_LANE_EXCEPTION_MESSAGE_MAX_LEN)
    traceback_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    traceback_text = _redact_sensitive_log_text(traceback_text)
    traceback_text = _truncate_text_tail(traceback_text, _LANE_EXCEPTION_TRACEBACK_MAX_LEN)
    return {
        "type": exception_type,
        "message": message,
        "traceback": traceback_text,
    }


def _exception_summary_text(diagnostics: ExceptionDiagnostics, *, max_len: int = _LANE_FAILURE_SUMMARY_MAX_LEN) -> str:
    exception_type = diagnostics["type"].strip() or "Exception"
    message = diagnostics["message"].strip()
    summary = f"{exception_type}: {message}" if message else exception_type
    return _truncate_summary_text(summary, max_len=max_len)


def _extract_command_summary(item: dict) -> str:
    command = item.get("command")
    if isinstance(command, str) and command.strip():
        return command.strip()
    if isinstance(command, list):
        rendered = " ".join(str(part) for part in command if isinstance(part, (str, int, float)))
        if rendered.strip():
            return rendered.strip()
    call = item.get("call")
    if isinstance(call, dict):
        return _extract_command_summary(call)
    return ""


def _extract_file_paths(item: dict) -> list[str]:
    found: list[str] = []

    def _append_path(value: object) -> None:
        if not isinstance(value, str):
            return
        normalized = value.strip()
        if not normalized:
            return
        if normalized not in found:
            found.append(normalized)

    def _walk(value: object) -> None:
        if isinstance(value, dict):
            for key in (
                "path",
                "file",
                "filepath",
                "file_path",
                "relative_path",
                "absolute_path",
                "target_path",
            ):
                _append_path(value.get(key))
            for key in (
                "paths",
                "files",
                "file_paths",
                "changes",
                "edits",
                "items",
                "entries",
            ):
                nested = value.get(key)
                if isinstance(nested, (dict, list)):
                    _walk(nested)
            return
        if isinstance(value, list):
            for item_value in value:
                _walk(item_value)

    _walk(item)
    return found


def _summarize_paths(paths: list[str], max_items: int = 3) -> str:
    if not paths:
        return ""
    if len(paths) <= max_items:
        return ", ".join(paths)
    head = ", ".join(paths[:max_items])
    remaining = len(paths) - max_items
    return f"{head} (+{remaining} more)"


def _strip_outer_quotes(text: str) -> str:
    stripped = text.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in ("'", '"'):
        return stripped[1:-1].strip()
    return stripped


def _strip_powershell_wrapper(command_text: str) -> str:
    stripped = command_text.strip()
    lowered = stripped.lower()
    marker = " -command "
    marker_index = lowered.find(marker)
    if marker_index <= 0:
        return _strip_outer_quotes(stripped)
    launcher = _strip_outer_quotes(stripped[:marker_index].strip())
    launcher_name = launcher.replace("\\", "/").split("/")[-1].lower()
    if launcher_name not in {"pwsh", "pwsh.exe", "powershell", "powershell.exe"}:
        return _strip_outer_quotes(stripped)
    inner = _strip_outer_quotes(stripped[marker_index + len(marker) :].strip())
    return inner or _strip_outer_quotes(stripped)


def _clean_path_text(path_text: str) -> str:
    cleaned = path_text.strip().strip("\"'")
    if "|" in cleaned:
        cleaned = cleaned.split("|", 1)[0].strip()
    return cleaned.rstrip(";,")


def _path_parts(path_text: str) -> list[str]:
    cleaned = _clean_path_text(path_text)
    if not cleaned:
        return []
    normalized = cleaned.replace("\\", "/").strip()
    return [part for part in normalized.split("/") if part and part != "."]


def _short_filename(path_text: str) -> str:
    cleaned = _clean_path_text(path_text)
    if not cleaned:
        return ""
    parts = _path_parts(cleaned)
    name = parts[-1] if parts else Path(cleaned).name
    return name or cleaned


def _shorten_paths(paths: list[str]) -> list[str]:
    path_parts: list[list[str]] = []
    shortened: list[str] = []
    indexes_by_name: dict[str, list[int]] = {}

    for path_text in paths:
        parts = _path_parts(path_text)
        name = parts[-1] if parts else _short_filename(path_text)
        if not name:
            continue
        index = len(shortened)
        shortened.append(name)
        path_parts.append(parts)
        indexes_by_name.setdefault(name, []).append(index)

    for indexes in indexes_by_name.values():
        if len(indexes) < 2:
            continue
        depth = 2
        while True:
            seen: set[str] = set()
            has_collision = False
            for index in indexes:
                parts = path_parts[index]
                if not parts:  # noqa: SIM108
                    candidate = shortened[index]
                else:
                    candidate = "/".join(parts[-min(depth, len(parts)) :])
                if candidate in seen:
                    has_collision = True
                    break
                seen.add(candidate)
            if not has_collision:
                break
            if all(len(path_parts[index]) <= depth for index in indexes):
                break
            depth += 1
        for index in indexes:
            parts = path_parts[index]
            if not parts:
                continue
            shortened[index] = "/".join(parts[-min(depth, len(parts)) :])
    return shortened


def _codex_event_summary(role: str, backend: str, line: str) -> str | None:
    if backend != BACKEND_CODEX:
        return None

    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    payload_type = payload.get("type")
    if payload_type == "thread.started":
        thread_id = payload.get("thread_id")
        if isinstance(thread_id, str) and thread_id.strip():
            return f"[{role}] Session: {thread_id.strip()}"
        return f"[{role}] Session started"
    if payload_type == "turn.started":
        return f"[{role}] Turn started"
    if payload_type == "turn.completed":
        return f"[{role}] Turn completed"
    if payload_type == "file_change":
        paths = _shorten_paths(_extract_file_paths(payload))
        return f"[{role}] Editing: {_summarize_paths(paths)}" if paths else f"[{role}] Editing files"
    if payload_type not in ("item.started", "item.completed"):
        return None
    item = payload.get("item")
    if not isinstance(item, dict):
        return None
    item_type = item.get("type")
    if payload_type == "item.started":
        return None
    if item_type == "command_execution":
        command = _extract_command_summary(item)
        if command:
            command = _truncate_summary_text(_strip_powershell_wrapper(command))
        return f"[{role}] Running: {command}" if command else f"[{role}] Running command"
    if item_type == "agent_message":
        message = _flatten_text_payload(item)
        return f"[{role}] Message: {_truncate_summary_text(message)}" if message else f"[{role}] Message"
    if item_type == "file_change":
        paths = _shorten_paths(_extract_file_paths(item))
        return f"[{role}] Editing: {_summarize_paths(paths)}" if paths else f"[{role}] Editing files"
    return None


def _extract_read_filename(command_text: str) -> str | None:
    command = _strip_powershell_wrapper(command_text)
    if not command:
        return None
    try:
        import shlex

        tokens = shlex.split(command, posix=False)
    except ValueError:
        tokens = command.split()
    if not tokens:
        return None
    if tokens[0] == "&" and len(tokens) > 1:
        tokens = tokens[1:]
    if not tokens:
        return None
    first = _strip_outer_quotes(tokens[0]).replace("\\", "/").split("/")[-1].lower()
    if first not in {"get-content", "cat"}:
        return None

    path_token = ""
    idx = 1
    while idx < len(tokens):
        token = tokens[idx]
        lowered = token.lower()
        if first == "get-content" and lowered in {"-path", "-literalpath"}:
            if idx + 1 < len(tokens):
                path_token = tokens[idx + 1]
            break
        if lowered.startswith("-"):
            idx += 1
            continue
        path_token = token
        break
    if not path_token:
        return None
    cleaned = _strip_outer_quotes(path_token).strip().strip("\"'").rstrip(";,")
    if "|" in cleaned:
        cleaned = cleaned.split("|", 1)[0].strip()
    if not cleaned:
        return None
    normalized = cleaned.replace("\\", "/").rstrip("/")
    name = normalized.split("/")[-1] if normalized else ""
    return name or cleaned


DispatchActionCategory = Literal["read", "search", "edit", "test", "unknown"]


def _split_command_tokens(command_text: str) -> list[str]:
    command = _strip_powershell_wrapper(command_text)
    if not command:
        return []
    try:
        import shlex

        tokens = shlex.split(command, posix=False)
    except ValueError:
        tokens = command.split()
    normalized = [_strip_outer_quotes(token).strip() for token in tokens]
    normalized = [token for token in normalized if token]
    if normalized and normalized[0] == "&":
        normalized = normalized[1:]
    return [token.lower() for token in normalized]


def _command_looks_like_test(tokens: list[str]) -> bool:
    if not tokens:
        return False
    token_set = set(tokens)
    if token_set.intersection(
        {
            "pytest",
            "unittest",
            "nosetests",
            "tox",
            "nox",
            "jest",
            "vitest",
            "ctest",
            "rspec",
            "phpunit",
        }
    ):
        return True
    if tokens[0] in {"go", "cargo", "gradle", "gradlew", "mvn"} and "test" in token_set:
        return True
    return tokens[0] in {"npm", "pnpm", "yarn", "bun"} and "test" in tokens[1:]


def _command_looks_like_search(tokens: list[str]) -> bool:
    if not tokens:
        return False
    first = tokens[0]
    if first in {"rg", "ripgrep", "grep", "ag", "ack", "findstr", "select-string", "fd"}:
        return True
    return first == "git" and len(tokens) > 1 and tokens[1] == "grep"


def _command_looks_like_read(tokens: list[str]) -> bool:
    if not tokens:
        return False
    first = tokens[0]
    return first in {"cat", "type", "get-content", "more", "less", "head", "tail", "bat"}


def _command_looks_like_edit(tokens: list[str]) -> bool:
    if not tokens:
        return False
    first = tokens[0]
    if first in {
        "apply_patch",
        "cp",
        "copy-item",
        "mv",
        "move-item",
        "rm",
        "remove-item",
        "del",
        "touch",
        "new-item",
        "set-content",
        "add-content",
        "tee",
    }:
        return True
    if first == "sed" and any(token in {"-i", "--in-place"} for token in tokens[1:]):
        return True
    return any(token in {">", ">>", "1>", "1>>", "2>", "2>>"} for token in tokens)


def _classify_command_execution_category(command_text: str) -> DispatchActionCategory:
    tokens = _split_command_tokens(command_text)
    if _command_looks_like_test(tokens):
        return "test"
    if _command_looks_like_search(tokens):
        return "search"
    if _command_looks_like_read(tokens):
        return "read"
    if _command_looks_like_edit(tokens):
        return "edit"
    return "unknown"


def _classify_tool_use_category(tool_name: str, tool_input: object) -> DispatchActionCategory:
    if tool_name in _TOOL_READ_NAMES:
        return "read"
    if tool_name in _TOOL_SEARCH_NAMES or tool_name in _TOOL_FETCH_NAMES:
        return "search"
    if tool_name in _TOOL_EDIT_NAMES or tool_name in _TOOL_WRITE_NAMES:
        return "edit"
    if tool_name in _TOOL_BASH_NAMES:
        command_text = ""
        if isinstance(tool_input, dict):
            command_text_raw = tool_input.get("command")
            if isinstance(command_text_raw, str):
                command_text = command_text_raw
        return _classify_command_execution_category(command_text)
    return "unknown"


def _classify_dispatch_action(backend: str, line: str) -> dict[str, object] | None:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None

    backend_key = backend.strip().lower()
    if backend_key == BACKEND_CODEX:
        payload_type = str(payload.get("type", "")).strip()
        if payload_type == "file_change":
            return {"category": "edit", "signal": "file_change"}
        if payload_type != "item.started":
            return None
        item = payload.get("item")
        if not isinstance(item, dict):
            return None
        item_type = str(item.get("type", "")).strip()
        if item_type == "file_change":
            return {"category": "edit", "signal": "item.started", "item_type": item_type}
        if item_type != "command_execution":
            return None
        command = _extract_command_summary(item)
        return {
            "category": _classify_command_execution_category(command),
            "signal": "item.started",
            "item_type": item_type,
        }

    if backend_key == BACKEND_CLAUDE:
        if payload.get("type") != "assistant":
            return None
        message = payload.get("message")
        if not isinstance(message, dict):
            return None
        for block in message.get("content", []):
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            tool_name = str(block.get("name", "")).strip()
            return {
                "category": _classify_tool_use_category(tool_name, block.get("input")),
                "signal": "assistant.tool_use",
                "tool_name": tool_name,
            }
        return None

    if backend_key == BACKEND_OPENCODE:
        if payload.get("type") != "tool_use":
            return None
        part = payload.get("part")
        if not isinstance(part, dict):
            return None
        state = part.get("state")
        if not isinstance(state, dict) or state.get("status") == "error":
            return None
        tool_name = str(part.get("tool", "")).strip()
        return {
            "category": _classify_tool_use_category(tool_name, state.get("input")),
            "signal": "tool_use",
            "tool_name": tool_name,
        }

    return None


def _stream_dispatch_stdout_line(
    role: str,
    backend: str,
    raw_line: str,
    parse_event_fn: "BackendParseEventFn",
    *,
    verbose: bool,
    on_summary: Callable[[str], None] | None = None,
) -> None:
    read_state = getattr(_stream_local, "read_state", None)
    if read_state is None:
        read_state = {}
        _stream_local.read_state = read_state

    session_state = getattr(_stream_local, "session_state", None)
    if session_state is None:
        session_state = {}
        _stream_local.session_state = session_state

    state_key = f"{role}:{backend}"
    line = raw_line.rstrip("\r\n")
    summary = parse_event_fn(role, backend, line)
    if not summary:
        read_state.pop(state_key, None)
        return

    if summary in (
        f"[{role}] Step completed",
        f"[{role}] Turn completed",
        f"[{role}] Turn started",
    ):
        read_state.pop(state_key, None)
        return

    if summary.startswith(f"[{role}] Session:"):
        session_id = summary.split("Session:", 1)[1].strip()
        if session_state.get(role) == session_id:
            read_state.pop(state_key, None)
            return
        session_state[role] = session_id

    read_summary: str | None = None
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict) and payload.get("type") == "item.completed":
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") == "command_execution":
            command_text = _extract_command_summary(item)
            read_name = _extract_read_filename(command_text) if command_text else None
            if read_name:
                read_summary = f"[{role}] Reading: {read_name}"

    if read_summary is not None:
        if read_state.get(state_key) == read_summary:
            return
        print(read_summary, flush=True)
        if on_summary is not None:
            on_summary(read_summary)
        read_state[state_key] = read_summary
        return

    is_tool_use = summary.startswith((f"[{role}] Running:", f"[{role}] Editing:", f"[{role}] Reading:"))
    if is_tool_use and read_state.get(state_key) == summary:
        return

    print(summary, flush=True)
    if on_summary is not None:
        on_summary(summary)
    if is_tool_use:
        read_state[state_key] = summary
    else:
        read_state.pop(state_key, None)


BackendBuildFn = Callable[..., tuple[list[str], str | None, str | None]]
BackendResolveFn = Callable[[str], str]
BackendParseEventFn = Callable[[str, str, str], str | None]
# PM #2665: optional in-process dispatch hook (4th registry slot). Defaults to
# None for the three subprocess backends; dsh uses it for SDK-based dispatch.
# Signature: (prompt, *, role, timeout_sec, resume_session_id, summary_callback,
# actual_cwd) -> (stdout_text, stderr_text, returncode, timed_out, session_id).
BackendRunFn = Callable[..., tuple[str, str, int, bool, str | None]]
_BACKEND_REGISTRY: dict[str, tuple[BackendBuildFn, BackendResolveFn, BackendParseEventFn, BackendRunFn | None]] = {}


def _available_backends() -> list[str]:
    return sorted(_BACKEND_REGISTRY.keys())


def register_backend(
    name: str,
    build_cmd_fn: BackendBuildFn,
    resolve_exe_fn: BackendResolveFn,
    parse_event_fn: BackendParseEventFn,
    run_fn: BackendRunFn | None = None,
) -> None:
    backend = name.strip().lower()
    if not backend:
        raise ValueError("backend name must not be empty")
    _BACKEND_REGISTRY[backend] = (build_cmd_fn, resolve_exe_fn, parse_event_fn, run_fn)


def _require_registered_backend(
    backend: str,
) -> tuple[BackendBuildFn, BackendResolveFn, BackendParseEventFn, BackendRunFn | None]:
    key = backend.strip().lower()
    spec = _BACKEND_REGISTRY.get(key)
    if spec is None:
        raise ValueError(
            f"Unsupported backend: {backend}. Registered backends: {', '.join(_available_backends()) or '<none>'}"
        )
    return spec


def _resolve_exe_from_candidates(*, backend: str, candidates: list[str | None]) -> str:
    for exe in candidates:
        if exe and Path(exe).exists():
            return exe
    raise RuntimeError(f"Cannot find executable for backend={backend}")


_TOOL_READ_NAMES = frozenset({"read", "Read", "read_file"})
_TOOL_EDIT_NAMES = frozenset({"write", "Edit", "edit_file"})
_TOOL_WRITE_NAMES = frozenset({"Write", "write_file"})
_TOOL_BASH_NAMES = frozenset({"bash", "shell", "Bash"})
_TOOL_SEARCH_NAMES = frozenset({"Glob", "Grep"})
_TOOL_FETCH_NAMES = frozenset({"WebFetch", "WebSearch"})


def _tool_action_summary(role: str, tool_name: str, tool_input: dict | None) -> str | None:
    """Map a tool invocation to a human-readable stream summary.

    Shared by backends that expose tool-use events (claude, opencode).
    Returns ``None`` for unrecognized tools.
    """
    inp = tool_input if isinstance(tool_input, dict) else {}
    if tool_name in _TOOL_READ_NAMES:
        fp = inp.get("filePath", "") or inp.get("file_path", "")
        return f"[{role}] Reading: {_short_filename(str(fp))}" if fp else f"[{role}] Reading file"
    if tool_name in _TOOL_EDIT_NAMES:
        fp = inp.get("filePath", "") or inp.get("file_path", "")
        return f"[{role}] Editing: {_short_filename(str(fp))}" if fp else f"[{role}] Editing files"
    if tool_name in _TOOL_WRITE_NAMES:
        fp = inp.get("filePath", "") or inp.get("file_path", "")
        return f"[{role}] Writing: {_short_filename(str(fp))}" if fp else f"[{role}] Writing file"
    if tool_name in _TOOL_BASH_NAMES:
        cmd_text = inp.get("command", "")
        return f"[{role}] Running: {_truncate_summary_text(str(cmd_text))}" if cmd_text else f"[{role}] Running command"
    if tool_name in _TOOL_SEARCH_NAMES:
        pattern = inp.get("pattern", "")
        return f"[{role}] Searching: {pattern}" if pattern else f"[{role}] Searching files"
    if tool_name in _TOOL_FETCH_NAMES:
        detail = inp.get("url", "") or inp.get("query", "")
        return f"[{role}] Fetching: {detail[:80]}" if detail else f"[{role}] Fetching"
    if tool_name:
        return f"[{role}] Tool: {tool_name}"
    return None


def _claude_parse_event(role: str, backend: str, line: str) -> str | None:
    _ = backend
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    event_type = payload.get("type")
    if event_type == "system":
        if payload.get("subtype") == "init":
            session_id = payload.get("session_id", "")
            return f"[{role}] Session: {session_id}" if session_id else f"[{role}] Session started"
        return None
    if event_type == "assistant":
        message = payload.get("message")
        if not isinstance(message, dict):
            return None
        for block in message.get("content", []):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text = block.get("text", "")
                if isinstance(text, str) and text.strip():
                    return f"[{role}] Message: {_truncate_summary_text(text)}"
            if block.get("type") == "tool_use":
                summary = _tool_action_summary(role, block.get("name", ""), block.get("input"))
                if summary:
                    return summary
        return None
    if event_type == "result":
        return f"[{role}] Session completed"
    return None


def _resolve_codex_exe(backend: str) -> str:
    home = Path.home()
    return _resolve_exe_from_candidates(
        backend=backend,
        candidates=[
            shutil.which(BACKEND_CODEX),
            shutil.which(f"{BACKEND_CODEX}.cmd"),
            # Windows npm global
            str(home / "AppData" / "Roaming" / "npm" / f"{BACKEND_CODEX}.cmd"),
            str(home / "AppData" / "Roaming" / "npm" / BACKEND_CODEX),
            # Unix npm global
            str(home / ".npm-global" / "bin" / BACKEND_CODEX),
            str(home / ".local" / "bin" / BACKEND_CODEX),
            f"/usr/local/bin/{BACKEND_CODEX}",
        ],
    )


def _resolve_claude_exe(backend: str) -> str:
    home = Path.home()
    return _resolve_exe_from_candidates(
        backend=backend,
        candidates=[
            shutil.which(BACKEND_CLAUDE),
            shutil.which(f"{BACKEND_CLAUDE}.exe"),
            # Windows
            str(home / "AppData" / "Local" / "Programs" / BACKEND_CLAUDE / f"{BACKEND_CLAUDE}.exe"),
            str(home / ".local" / "bin" / f"{BACKEND_CLAUDE}.exe"),
            # Unix
            str(home / ".local" / "bin" / BACKEND_CLAUDE),
            f"/usr/local/bin/{BACKEND_CLAUDE}",
        ],
    )


def _build_codex_command(
    exe: str,
    prompt: str,
    resume_session_id: str | None = None,
) -> tuple[list[str], str | None, str | None]:
    cmd = [
        exe,
        "exec",
        "--json",
        "--dangerously-bypass-approvals-and-sandbox",
        "-C",
        str(ROOT),
    ]
    sid = SessionManager.normalize_session_id(resume_session_id)
    if sid:
        cmd.extend(["resume", sid])
    cmd.append(
        "Execute the context provided via stdin. Follow the instructions"
        " embedded in it and only finish after the required output artifact"
        " is written."
    )
    return (
        [
            *cmd,
        ],
        sid,
        prompt,
    )


def _build_claude_command(
    exe: str,
    prompt: str,
    resume_session_id: str | None = None,
) -> tuple[list[str], str | None, str | None]:
    sid = SessionManager.normalize_session_id(resume_session_id) or ""
    if sid:
        # Resume existing session with --resume flag
        cmd = [
            exe,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
            "--resume",
            sid,
        ]
    else:
        # New session: generate fresh UUID
        sid = str(uuid.uuid4())
        cmd = [
            exe,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
            "--session-id",
            sid,
        ]
    return (cmd, sid, prompt)


def _resolve_backend_exe(backend: str) -> str:
    _, resolve_exe_fn, _, _ = _require_registered_backend(backend)
    return resolve_exe_fn(backend.strip().lower())


def _agent_command(
    backend: str,
    prompt: str,
    resume_session_id: str | None = None,
) -> tuple[list[str], str | None, str | None]:
    """Return (cmd, session_id, stdin_text).

    For codex >= 0.118.0 the prompt context is piped via stdin so the
    command line stays short.  The short CLI arg is a one-line instruction.
    """
    build_cmd_fn, _, _, _ = _require_registered_backend(backend)
    exe = _resolve_backend_exe(backend)
    backend_key = backend.strip().lower()
    sid = SessionManager.normalize_session_id(resume_session_id)
    # Every backend whose builder accepts a session id must be listed here, or
    # the id is silently dropped on the way in. dsh was missing: its builder
    # learned to emit --session-id while this gate still called it with two
    # arguments, so the worker started a fresh session each round and the feed
    # reported `dispatch_resume status=resume_miss sid=None` with no error.
    if sid is not None and backend_key in {
        BACKEND_CODEX,
        BACKEND_CLAUDE,
        BACKEND_OPENCODE,
        BACKEND_DSH,
    }:
        return build_cmd_fn(exe, prompt, sid)
    return build_cmd_fn(exe, prompt)


def _codex_command_with_repo_root(cmd: list[str], *, repo_root: Path) -> list[str]:
    updated = list(cmd)
    for idx, token in enumerate(updated):
        if token == "-C" and idx + 1 < len(updated):
            updated[idx + 1] = str(repo_root)
            return updated
    return updated


def _git_is_ancestor(
    ancestor_ref: str,
    descendant_ref: str,
    *,
    timeout: float | None = DEFAULT_GIT_TIMEOUT_SEC,
    cwd: str | Path | None = None,
) -> bool:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd or ROOT), "merge-base", "--is-ancestor", ancestor_ref, descendant_ref],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        timeout_value = exc.timeout if exc.timeout is not None else timeout
        raise RuntimeError(
            f"git merge-base --is-ancestor {ancestor_ref} {descendant_ref} timed out after {timeout_value}s"
        ) from exc
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise RuntimeError(f"git merge-base --is-ancestor {ancestor_ref} {descendant_ref} failed: {result.stderr.strip()}")


def _require_registered_parse_event(backend: str) -> BackendParseEventFn:
    _, _, parse_event_fn, _ = _require_registered_backend(backend)
    return parse_event_fn


def _resolve_opencode_exe(backend: str) -> str:
    home = Path.home()
    return _resolve_exe_from_candidates(
        backend=backend,
        candidates=[
            shutil.which(BACKEND_OPENCODE),
            shutil.which(f"{BACKEND_OPENCODE}.cmd"),
            # Windows npm global
            str(home / "AppData" / "Roaming" / "npm" / f"{BACKEND_OPENCODE}.cmd"),
            str(home / "AppData" / "Roaming" / "npm" / BACKEND_OPENCODE),
            # Unix npm global
            str(home / ".npm-global" / "bin" / BACKEND_OPENCODE),
            str(home / ".local" / "bin" / BACKEND_OPENCODE),
            f"/usr/local/bin/{BACKEND_OPENCODE}",
        ],
    )


def _build_opencode_command(
    exe: str,
    prompt: str,
    resume_session_id: str | None = None,
) -> tuple[list[str], str | None, str | None]:
    sid = SessionManager.normalize_session_id(resume_session_id) or ""
    cmd = [
        exe,
        "run",
        "--format",
        "json",
        "--auto",
    ]
    if sid:
        cmd.extend(["-s", sid])
    cmd.append(
        (
            "Execute the context provided via stdin.  Follow the instructions"
            " embedded in it and only finish after the required output artifact"
            " is written."
        ),
    )
    return (cmd, sid or None, prompt)


def _opencode_parse_event(role: str, backend: str, line: str) -> str | None:
    _ = backend
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    event_type = payload.get("type")
    part = payload.get("part")
    if not isinstance(part, dict):
        return None
    if event_type == "step_start":
        session_id = part.get("sessionID", "")
        if isinstance(session_id, str) and session_id.strip():
            return f"[{role}] Session: {session_id.strip()}"
        return f"[{role}] Session started"
    if event_type == "text":
        text = part.get("text", "")
        if isinstance(text, str) and text.strip():
            return f"[{role}] Message: {_truncate_summary_text(text)}"
        return None
    if event_type == "tool_use":
        state = part.get("state")
        tool_name = part.get("tool", "")
        if not isinstance(state, dict) or state.get("status") == "error":
            return None
        summary = _tool_action_summary(role, tool_name, state.get("input"))
        return summary
    if event_type == "step_finish":
        return f"[{role}] Step completed"
    return None


# ── dsh backend (PM #2665) ────────────────────────────────────────────
# Two dispatch paths share this backend. `_run_dsh_sdk_dispatch` is registered
# as the 4th registry slot (`run_fn`) and handles hosts where the
# `deepseek_harness` package is importable; `_build_dsh_command` builds the
# `dsh --profile headless` subprocess command and is the ACTIVE path when the
# SDK is absent (`_dsh_sdk_available` gates the choice). The CLI path is the
# one verified end-to-end on the reference host (2026-12-03, PM #5503) and it
# also enforces the workspace `.env` guard; the SDK path is retained for hosts
# that ship the package.

# PM #3379: provider fallback chain. Built-in channel table maps a channel id
# to its base_url and the env var name holding its api key. The chain order
# (and thus fallback priority) is configured via LOOP_DSH_PROVIDER_CHAIN.
_DSH_DEFAULT_CHANNELS: dict[str, dict[str, str]] = {
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
    },
    "360ai": {
        "base_url": "https://api.360.cn/v1",
        "api_key_env": "AI360_API_KEY",
    },
}


def _resolve_dsh_channels() -> list[tuple[str, str, str]]:
    """Resolve the dsh provider channel chain to [(channel_id, base_url, api_key)].

    PM #3379. Order = fallback priority. LOOP_DSH_PROVIDER_CHAIN is a
    comma-separated channel-id list (default ``deepseek`` for back-compat).
    Each channel's base_url may be overridden via LOOP_DSH_BASE_URL_<CH_UPPER>;
    api key value is read from the channel's api_key_env var. Unknown ids
    raise ValueError (caller fails loud) rather than being silently skipped.
    """
    raw = os.environ.get("LOOP_DSH_PROVIDER_CHAIN", "")
    ids = [c.strip() for c in raw.split(",") if c.strip()] or ["deepseek"]
    channels: list[tuple[str, str, str]] = []
    for cid in ids:
        spec = _DSH_DEFAULT_CHANNELS.get(cid)
        if spec is None:
            raise ValueError(f"unknown dsh channel: {cid!r}")
        base_url = os.environ.get(f"LOOP_DSH_BASE_URL_{cid.upper()}", spec["base_url"])
        api_key = os.environ.get(spec["api_key_env"], "")
        channels.append((cid, base_url, api_key))
    return channels


# ── per-role model routing for the dsh backend (2026-12-07) ─────────────────
# The dsh CLI has no `--model` flag and the `headless` profile ships no provider
# table, so the only lever on which model a dispatch lands is a `--patch`
# overlay. Worker and reviewer must sit on DIFFERENT model families, or the
# review is the author grading itself (AGENTS.md rule 14).
#
# Why a ContextVar instead of function arguments: `_agent_command` is called
# with `(backend, prompt)` / `(backend, prompt, sid)` by the dispatch loop and
# is replaced by two-arg doubles across the existing test suite (24 in
# test_orchestrator, 3 in test_dsh_dispatch_wiring). Widening either signature
# breaks those doubles with `TypeError: unexpected keyword argument`. A
# ContextVar carries (role, attempt) out-of-band, so every existing caller and
# test double keeps working untouched.
_DISPATCH_ROLE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "loop_dispatch_role", default=None
)
_DISPATCH_ATTEMPT: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "loop_dispatch_attempt", default=None
)
# The bus directory (`--loop-dir`) lives OUTSIDE the task workspace whenever the
# round is started by the PM bridge: workspaces are project repos under
# ~/work/..., while loop_dir is ~/opt/project_management/data/loop_runs/<id>/.
# The dsh sandbox only grants the workspace, so the worker's write of
# work_report.json and the reviewer's write of review_report.json were both
# denied — the artifact check then timed out at 300s and ATR synthesized an
# empty partial report ("no tool activity captured"), losing the real one.
# Carried out-of-band for the same reason as role/attempt: widening
# _build_dsh_command's signature breaks the test doubles.
_DISPATCH_LOOP_DIR: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "loop_dispatch_loop_dir", default=None
)


def _dsh_role_patch(role: str | None, attempt: int | None = None) -> str | None:
    """Return the `dsh --patch` overlay path for this dispatch role.

    `LOOP_DSH_WORKER_PATCH` for the worker, `LOOP_DSH_REVIEWER_PATCH` for the
    reviewer, and `LOOP_DSH_FALLBACK_PATCH` once the primary channel has burned
    its retry budget. The CLI path has no provider-level fallback chain (only
    same-backend retries), so the degrade-to-official step is expressed as
    "the last attempt swaps patch".

    An absent/unknown role returns None rather than defaulting to the reviewer
    channel: a dropped role must not silently land on the other family's model.
    """
    role_key = (role or "").strip().lower()
    if role_key == "worker":
        name = "LOOP_DSH_WORKER_PATCH"
    elif role_key == "reviewer":
        name = "LOOP_DSH_REVIEWER_PATCH"
    else:
        return None
    primary = (os.environ.get(name) or "").strip()
    if not primary:
        return None
    fallback = (os.environ.get("LOOP_DSH_FALLBACK_PATCH") or "").strip()
    if fallback and attempt is not None and attempt >= 2:
        return fallback
    return primary


def _build_dsh_command(
    exe: str,
    prompt: str,
    resume_session_id: str | None = None,
) -> tuple[list[str], str | None, str | None]:
    # This is the ACTIVE path on hosts without the deepseek_harness Python
    # package, which is the case on this workstation (2026-12-03: rc.3 install
    # tree ships node_modules only; the module is not importable in system
    # python3 nor in the ATR venv). `_dsh_sdk_available` returns False there and
    # dispatch falls through to here — verified end-to-end by task card
    # T-RCD3-1, worker+reviewer each dispatched once, APPROVED at round 1.
    #
    # Prompt transport (2026-12-07, PM #6355): the prompt travels over stdin
    # (`-`), not as a positional argument. A positional prompt is bounded by the
    # kernel's single-argument limit — MAX_ARG_STRLEN = 32 * PAGE_SIZE = 131072
    # bytes — while the real T-6349 task_packet.json alone is 52154 bytes (39.8%
    # of the cap). A richer card would have died inside exec() with `OSError
    # errno=7 Argument list too long`, which reads like a broken environment
    # rather than an oversized prompt. Measured: 131KB passes, 140KB fails; a
    # 420047-byte prompt via stdin succeeds. This also matches the other three
    # backends, which all ship the prompt on stdin.
    #
    # `--json` is what makes resume possible at all. The headless app has no way
    # to pre-assign a session id (`--session-id` only adopts an *existing*
    # session, and errors on an unknown one), so the id is read back from the
    # run's NDJSON output (`_extract_dsh_session_id`) and replayed on the next
    # round. Without it every round would start a fresh session and a multi-round
    # worker would silently lose what it did in the previous round — opencode
    # does resume (`dispatch_resume status=resume_hit`, T-6349 rounds 1→2), so
    # dropping it is a behaviour regression, not a neutral simplification.
    #
    # Model routing (2026-12-07): `--patch <file>` is a *launcher* flag, so it
    # must sit between `--profile` and the app args (`--json`, `-`). Verified
    # against the real CLI: `dsh --profile headless --patch ./x.yml --json -`
    # composes the overlay, and `--dump-config` shows the patched provider.
    # Placing it after `--json` would hand it to the headless app, which does
    # not know `--patch` (same failure mode as `--json` on a non-headless
    # profile: `error: unknown option`).
    sid = SessionManager.normalize_session_id(resume_session_id)
    cmd = [exe, "--profile", "headless"]
    patch = _dsh_role_patch(_DISPATCH_ROLE.get(), _DISPATCH_ATTEMPT.get())
    if patch:
        cmd.extend(["--patch", patch])
    cmd.append("--json")
    add_dir = (_DISPATCH_LOOP_DIR.get() or "").strip()
    if add_dir:
        # `--add-dir` is an app flag (it appears in `dsh --profile headless
        # --help`), so it belongs after `--json`, alongside `--session-id`.
        cmd.extend(["--add-dir", add_dir])
    # PM worktree isolation: a linked worktree's Git metadata lives outside the
    # session workspace, so the worker needs the repository's Git directory
    # granted explicitly before `git commit` can write refs/objects. The caller
    # supplies absolute physical directories (colon-separated).
    extra_add_dirs = (os.environ.get("LOOP_DSH_EXTRA_ADD_DIRS") or "").strip()
    if extra_add_dirs:
        seen = {add_dir} if add_dir else set()
        for raw_dir in extra_add_dirs.split(os.pathsep):
            extra_dir = raw_dir.strip()
            if not extra_dir or extra_dir in seen:
                continue
            if not os.path.isabs(extra_dir):
                raise RuntimeError(
                    f"LOOP_DSH_EXTRA_ADD_DIRS entry must be an absolute path: {extra_dir!r}"
                )
            seen.add(extra_dir)
            cmd.extend(["--add-dir", extra_dir])
    if sid:
        cmd.extend(["--session-id", sid])
    cmd.append("-")
    return (cmd, sid or None, prompt)


# ── dsh `.env` layer guard ──────────────────────────────────────────────────
# `dsh` refuses to boot when the *working directory* it is launched from ships a
# `.env` that declares a bootstrap-only name. Those names decide how the process
# starts, where its code and instructions load from, or how it reaches the
# network, so the launcher accepts them only from the inherited environment
# (source: `@deepseek-ai/dsh-app-boot` — `readEnvLayer`, `BOOTSTRAP_NAMES`,
# `BOOTSTRAP_PREFIXES`).
#
# ATR always dispatches with ``cwd=<task workspace>``, and PM project repos are
# ordinary git checkouts carrying their own ``.env``. One line of
# ``DEEPSEEK_BASE_URL=...`` in such a file therefore kills every dsh round at
# boot, with a message that names the variable but not the cure. Refuse before
# the round starts, with the cure in the message.
_DSH_BOOTSTRAP_ONLY_NAMES: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "SHELL",
        "NODE_OPTIONS",
        "NODE_PATH",
        "NODE_EXTRA_CA_CERTS",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "BASH_ENV",
        "ENV",
        "SHELLOPTS",
        "BASHOPTS",
        "PERL5OPT",
        "PERL5LIB",
        "PYTHONSTARTUP",
        "PYTHONPATH",
        "RUBYOPT",
        "RUBYLIB",
        "JAVA_TOOL_OPTIONS",
        "_JAVA_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "PYTHONHOME",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_EXTERNAL_DIFF",
        "GIT_PAGER",
        "GIT_EDITOR",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_COUNT",
        "EDITOR",
        "VISUAL",
        "PAGER",
        "BROWSER",
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_SEARCH_BASE_URL",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_TLS_REJECT_UNAUTHORIZED",
    }
)
_DSH_BOOTSTRAP_ONLY_PREFIXES: tuple[str, ...] = ("DSH_", "XDG_", "DYLD_", "BASH_FUNC_")


def _dsh_env_layer_conflicts(workspace: Path) -> list[str]:
    """Return the bootstrap-only names that ``<workspace>/.env`` declares.

    Order follows the file so the reported list is stable and the first entry is
    the one the launcher would have complained about.
    """
    env_path = Path(workspace) / ".env"
    try:
        content = env_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    conflicts: list[str] = []
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        name = line.split("=", 1)[0].strip()
        if not name:
            continue
        upper = name.upper()
        if upper in _DSH_BOOTSTRAP_ONLY_NAMES or upper.startswith(_DSH_BOOTSTRAP_ONLY_PREFIXES):
            conflicts.append(name)
    return conflicts


def _assert_dsh_env_layer(workspace: Path, *, role: str) -> None:
    """Fail fast when the dsh workspace would be rejected at boot."""
    conflicts = _dsh_env_layer_conflicts(workspace)
    if not conflicts:
        return
    env_path = Path(workspace) / ".env"
    raise PermanentDispatchError(
        f"{role} dispatch refused before start: {env_path} declares "
        f"{', '.join(conflicts)} — dsh accepts bootstrap-only names only from the "
        "launching environment, never from a project .env, so the round would die "
        "at boot. Cure: export the variable (or set it in the unit's "
        "Environment=) and delete the line from the project .env. "
        "See docs/dsh-compat.md."
    )


def _dsh_sdk_available() -> bool:
    """Whether the in-process dsh SDK (``deepseek_harness``) can be imported.

    The ``dsh`` backend registers ``_run_dsh_sdk_dispatch`` as its ``run_fn``, so
    the CLI path (``_build_dsh_command`` → ``dsh --profile headless``) is
    unreachable whenever ``run_fn`` is set. That made a machine with the ``dsh``
    CLI installed but the SDK absent fail every round with
    "deepseek-harness-sdk not installed", even though the CLI was right there —
    and it bypasses the project profile entirely (presets, skills, MCP mounts),
    which is the reason to run dsh at all.

    Falling back to the CLI keeps the SDK's verified behaviour where it is
    installed and unblocks machines where it is not. The CLI path also enforces
    the workspace ``.env`` guard (``_assert_dsh_env_layer``), which the SDK path
    never did.
    """
    import importlib.util

    return importlib.util.find_spec("deepseek_harness") is not None


_DSH_EXE_FALLBACK_DIRS = (
    # `shutil.which` only sees the caller's PATH. Under systemd the unit's PATH
    # is often narrower than the login shell's (no ~/.local/bin, no ~/bin), so a
    # perfectly good dsh install becomes "Cannot find executable for backend=dsh".
    # Look in the per-user install locations before giving up.
    "~/.local/bin",
    "~/bin",
)


def _resolve_dsh_exe(backend: str) -> str:
    candidates: list[str | None] = [os.environ.get("LOOP_DSH_EXE") or None, shutil.which(BACKEND_DSH)]
    for rel in _DSH_EXE_FALLBACK_DIRS:
        candidates.append(str(Path(rel).expanduser() / BACKEND_DSH))
    return _resolve_exe_from_candidates(backend=backend, candidates=candidates)


def _dsh_parse_event(role: str, backend: str, line: str) -> str | None:
    """Summarize one dsh `--json` line into a human-readable stream entry.

    ``dsh --profile headless --json`` emits one JSON object per line. Before
    this parser the dispatcher treated every raw line as a message, so the feed
    showed the whole envelope (``Message: {"type": "session", ...}``) and the
    assistant text was buried inside it. Parse the documented 0.2.x shapes
    (``session``/``text``/``thinking``/``final``/``status``/``error``) and keep
    the plain-text fallback for interleaved launcher noise, which is not JSON.
    """
    _ = backend
    text = line.strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return f"[{role}] Message: {_truncate_summary_text(text)}"
    if not isinstance(payload, dict):
        return f"[{role}] Message: {_truncate_summary_text(text)}"
    event_type = payload.get("type")
    if event_type == "session":
        session_id = payload.get("sessionId")
        if isinstance(session_id, str) and session_id.strip():
            return f"[{role}] Session: {session_id.strip()}"
        return f"[{role}] Session started"
    if event_type == "text":
        body = payload.get("text")
        if isinstance(body, str) and body.strip():
            return f"[{role}] Message: {_truncate_summary_text(body)}"
        return None
    if event_type == "thinking":
        # Reasoning is not transcript; echoing it would flood the feed.
        return None
    if event_type == "final":
        body = payload.get("text")
        if isinstance(body, str) and body.strip():
            return f"[{role}] Message: {_truncate_summary_text(body)}"
        return f"[{role}] Session completed"
    if event_type == "status":
        phase = payload.get("phase")
        if isinstance(phase, str) and phase.strip():
            phase = phase.strip()
            if phase == "turn_start":
                return f"[{role}] Turn started"
            return f"[{role}] Status: {phase}"
        return None
    if event_type == "error":
        detail = payload.get("message") or payload.get("error") or payload.get("text")
        if isinstance(detail, str) and detail.strip():
            return f"[{role}] Error: {_truncate_summary_text(detail)}"
        return f"[{role}] Error"
    if isinstance(event_type, str) and event_type.strip():
        return f"[{role}] Event: {event_type.strip()}"
    return None


def _extract_dsh_usage_payload(events: object) -> dict[str, object]:
    """Extract token usage from dsh SDK RunResult.events (PM #3371).

    The SDK's RunResult carries no usage field; usage chunks arrive embedded
    in assistant/chunk events: data.chunk.type == "usage" with camelCase keys
    in data.chunk.usage. Pick the chunk with the largest totalTokens
    (cumulative-monotonic snapshot semantics — deterministic for both
    cumulative-snapshot and per-delta streaming); map the three keys to snake
    case. cacheReadTokens / reasoningTokens are intentionally dropped.
    """
    if not isinstance(events, list):
        return {}
    best: dict[str, object] | None = None
    best_total: int = -1
    for event in events:
        if not isinstance(event, dict):
            continue
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        chunk = data.get("chunk")
        if not isinstance(chunk, dict):
            continue
        if chunk.get("type") != "usage":
            continue
        usage = chunk.get("usage")
        if not isinstance(usage, dict):
            continue
        total = _coerce_non_negative_int(usage.get("totalTokens"))
        total_key = total if total is not None else -1
        if best is None or total_key >= best_total:
            best = usage
            best_total = total_key
    if best is None:
        return {}
    payload: dict[str, object] = {}
    for camel, snake in (
        ("inputTokens", "input_tokens"),
        ("outputTokens", "output_tokens"),
        ("totalTokens", "total_tokens"),
    ):
        value = _coerce_non_negative_int(best.get(camel))
        if value is not None:
            payload[snake] = value
    return payload


def _is_dsh_unknown_json_option_error(stderr: str, stdout: str = "") -> bool:
    """Return True when a dsh CLI run failed because it does not know ``--json``.

    Older dsh builds predate the headless app's ``--json`` flag and abort with
    an option-parser message such as ``error: unknown option '--json'`` (or the
    equivalent ``unrecognized``/``invalid option`` wording). Only that specific
    failure triggers the legacy retry; every other dispatch error keeps its
    existing retry/permanent-error handling.
    """
    text = f"{stderr}\n{stdout}".lower()
    if "--json" not in text:
        return False
    for line in text.splitlines():
        if "--json" not in line:
            continue
        if any(
            marker in line
            for marker in (
                "unknown option",
                "unrecognized option",
                "invalid option",
                "unknown flag",
                "unrecognized flag",
                "unsupported option",
                "unknown argument",
                "unrecognized argument",
            )
        ):
            return True
    return False


def _extract_dsh_cli_usage_payload(stdout: str) -> dict[str, object]:
    """Extract token usage from ``dsh --json`` NDJSON stdout.

    The headless CLI reports usage on ``status``/``step_end`` lines:

    ``{"type":"status","phase":"step_end","usage":{"inputTokens":...,
    "outputTokens":...,"cacheReadTokens":...,"totalTokens":...}}``

    Pick the snapshot with the largest ``totalTokens`` (same cumulative-snapshot
    semantics as ``_extract_dsh_usage_payload``), map camelCase to snake_case,
    and keep ``cacheReadTokens`` when the CLI provides it. Non-JSON output and
    malformed lines are skipped so plain-text legacy output yields ``{}``.
    """
    best: dict[str, object] | None = None
    best_total: int = -1
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        usage = event.get("usage")
        if not isinstance(usage, dict):
            data = event.get("data")
            chunk = data.get("chunk") if isinstance(data, dict) else None
            usage = chunk.get("usage") if isinstance(chunk, dict) else None
        if not isinstance(usage, dict):
            continue
        total = _coerce_non_negative_int(usage.get("totalTokens"))
        total_key = total if total is not None else -1
        if best is None or total_key >= best_total:
            best = usage
            best_total = total_key
    if best is None:
        return {}
    payload: dict[str, object] = {}
    for camel, snake in (
        ("inputTokens", "input_tokens"),
        ("outputTokens", "output_tokens"),
        ("totalTokens", "total_tokens"),
        ("cacheReadTokens", "cache_read_tokens"),
    ):
        value = _coerce_non_negative_int(best.get(camel))
        if value is not None:
            payload[snake] = value
    if "total_tokens" not in payload:
        input_tokens = payload.get("input_tokens")
        output_tokens = payload.get("output_tokens")
        if isinstance(input_tokens, int) and isinstance(output_tokens, int):
            payload["total_tokens"] = input_tokens + output_tokens
    return payload


def _dsh_event_summary(role: str, event: object) -> str | None:
    """Map one SDK RunResult event to a stream summary; None = skip."""
    if not isinstance(event, dict):
        return None
    event_type = event.get("type")
    if event_type == "assistant/message":
        data = event.get("data") or {}
        message = data.get("message") if isinstance(data, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        parts: list[str] = []
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
        text = "".join(parts).strip()
        return f"[{role}] Message: {_truncate_summary_text(text)}" if text else None
    if event_type == "turn/end":
        data = event.get("data") or {}
        reason = data.get("reason") if isinstance(data, dict) else None
        kind = reason.get("kind") if isinstance(reason, dict) else None
        return f"[{role}] Turn ended: {kind}" if isinstance(kind, str) else f"[{role}] Turn ended"
    if event_type == "agent/inbox/spliced":
        return None
    # Unknown type: generic branch, never fabricate tool event names.
    return f"[{role}] Event: {event_type}"


def _run_dsh_sdk_dispatch(
    prompt: str,
    *,
    role: str,
    timeout_sec: int,
    resume_session_id: str | None,
    summary_callback: Callable[[str], None] | None,
    actual_cwd: Path,
    usage_callback: Callable[[dict[str, object]], None] | None = None,
) -> tuple[str, str, int, bool, str | None]:
    """In-process dsh dispatch via the DeepSeek Harness Python SDK.

    Lazy import keeps CI green without the SDK installed (D3); a missing SDK
    fails loud with returncode 1. Adapted to SDK 0.1.2rc1 API: dsh_home is
    mandatory and the session root is injected via the DSH_SESSION_ROOT env
    var (no session_root param). Multi-channel fallback (PM #3379): the
    channel chain comes from LOOP_DSH_PROVIDER_CHAIN (default ``deepseek``);
    a fault-class HarnessError (connection/auth/transport) closes the current
    harness and falls back to the next channel, while business failures
    (finish_reason != "completed") are a normal return and never fall back.
    usage_callback and summary_callback fire exactly once, for the winning
    channel only.
    """
    try:
        from deepseek_harness import DeepSeekHarness
        from deepseek_harness.errors import HarnessError
    except ImportError:
        return (
            "",
            "deepseek-harness-sdk not installed; run: uv pip install deepseek-harness-sdk",
            1,
            False,
            None,
        )

    model = os.environ.get("LOOP_DSH_MODEL", "deepseek-v4-flash")
    try:
        max_tokens = int(os.environ.get("LOOP_DSH_MAX_TOKENS", "49152"))
    except ValueError:
        max_tokens = 49152
    session_root = (ROOT / ".loop" / "dsh-sessions").resolve()
    dsh_home = (ROOT / ".loop" / "dsh-home").resolve()
    session_root.mkdir(parents=True, exist_ok=True)
    dsh_home.mkdir(parents=True, exist_ok=True)
    normalized_sid = SessionManager.normalize_session_id(resume_session_id)
    # PM #3364: optional cordis patch files via LOOP_DSH_PATCHES (colon-separated
    # paths, like PATH). Absent -> empty tuple -> SDK built-in cordis (back-compat).
    raw_patches = os.environ.get("LOOP_DSH_PATCHES", "")
    dsh_patches: tuple[str, ...] = tuple(p for p in (part.strip() for part in raw_patches.split(os.pathsep)) if p)
    # PM #3379: provider fallback chain (deepseek 官网 → 360ai). Unknown
    # channel ids fail loud via ValueError (config error, no silent skip).
    try:
        channels = _resolve_dsh_channels()
    except ValueError as exc:
        return ("", f"dsh config error: {exc}", 1, False, normalized_sid)

    harness: DeepSeekHarness | None = None
    result_holder: dict[str, object] = {}

    def _run_in_worker() -> None:
        # PM #3379: fault-driven fallback loop. Each channel gets its own
        # harness; a fault-class error (HarnessError) closes the harness and
        # falls back to the next channel. Business failures (finish_reason !=
        # completed) are a normal return and never enter this exception path.
        # Non-HarnessError BaseException is an unexpected internal bug -> fail
        # loud, no fallback.
        last_error: BaseException | None = None
        for cid, base_url, api_key in channels:
            h: DeepSeekHarness | None = None
            try:
                h = DeepSeekHarness(
                    provider=cid,
                    model=model,
                    max_tokens=max_tokens,
                    cwd=str(actual_cwd),
                    dsh_home=str(dsh_home),
                    env={"DSH_SESSION_ROOT": str(session_root)},
                    patches=dsh_patches,
                    base_url=base_url,
                    api_key=api_key,
                )
                result_holder["harness"] = h
                result_holder["result"] = h.run(prompt, session_id=normalized_sid)
                result_holder["channel"] = cid
                return
            except HarnessError as exc:
                last_error = exc
                if h is not None:
                    with contextlib.suppress(Exception):
                        h.close()
                _log(f"[dsh] channel {cid} fault ({type(exc).__name__}): {exc}; falling back")
                continue
            except BaseException as exc:
                result_holder["error"] = exc
                return
        result_holder["error"] = last_error or RuntimeError("no dsh channels")
        result_holder["exhausted"] = True

    worker = threading.Thread(target=_run_in_worker, daemon=True, name="dsh-sdk-dispatch")
    worker.start()
    # Wall-clock guard: join with the caller timeout; on timeout close the
    # harness (terminates the runtime subprocess, unblocking h.run via
    # TransportClosedError) and report timed_out. request_timeout_seconds is
    # deliberately not set — its semantics cover a single inner request while
    # the wall-clock guard mirrors the subprocess dispatch timeout contract.
    worker.join(timeout=timeout_sec if timeout_sec > 0 else None)
    harness = result_holder.get("harness")  # type: ignore[assignment]
    if worker.is_alive():
        if harness is not None:
            with contextlib.suppress(Exception):
                harness.close()
        worker.join(timeout=5.0)
        return ("", f"dsh dispatch timeout after {timeout_sec}s", -9, True, normalized_sid)

    error = result_holder.get("error")
    if error is not None:
        if harness is not None:
            with contextlib.suppress(Exception):
                harness.close()
        exc = error if isinstance(error, BaseException) else RuntimeError(str(error))
        if result_holder.get("exhausted"):
            return ("", f"dsh all channels failed (last: {type(exc).__name__}: {exc})", 1, False, normalized_sid)
        if isinstance(exc, HarnessError):
            return ("", f"dsh HarnessError: {type(exc).__name__}: {exc}", 1, False, normalized_sid)
        return ("", f"dsh-sdk error: {type(exc).__name__}: {exc}", 1, False, normalized_sid)

    try:
        result = result_holder["result"]
    except KeyError:
        return ("", "dsh-sdk error: run() returned no result", 1, False, normalized_sid)
    finally:
        if harness is not None:
            with contextlib.suppress(Exception):
                harness.close()

    session_id = result.session_id
    stdout_text = result.final_response or ""
    finish_reason = result.finish_reason
    returncode = 0 if finish_reason == "completed" else 1
    # PM #3379 T2.1: this block only runs for the winning channel — the
    # fallback loop returns the first successful result, faulted channels
    # never reach here. usage/summary callbacks fire exactly once.
    if usage_callback is not None:
        usage_payload = _extract_dsh_usage_payload(result.events)
        if usage_payload:
            usage_callback(usage_payload)
    for event in result.events:
        summary = _dsh_event_summary(role, event)
        if summary is not None and summary_callback is not None:
            summary_callback(summary)
    return stdout_text, "", returncode, False, session_id


register_backend(BACKEND_CODEX, _build_codex_command, _resolve_codex_exe, _codex_event_summary)
register_backend(BACKEND_CLAUDE, _build_claude_command, _resolve_claude_exe, _claude_parse_event)
register_backend(BACKEND_OPENCODE, _build_opencode_command, _resolve_opencode_exe, _opencode_parse_event)
register_backend(BACKEND_DSH, _build_dsh_command, _resolve_dsh_exe, _dsh_parse_event, run_fn=_run_dsh_sdk_dispatch)


# ── dsh build consistency check (PM #5503) ────────────────────────────
# The pin above is only useful if it is checked against the build that is
# actually installed. `check-dsh` prints the actual build, the configured
# target and the profile, then fails loud on drift: a mismatch exits
# EXIT_DSH_BUILD_MISMATCH, an unprobeable build exits EXIT_DSH_BUILD_UNKNOWN.
# Neither case is allowed to print-and-pass silently.


@dataclass(frozen=True, slots=True)
class DshBuildInfo:
    """Facts probed about the dsh build actually installed on this host."""

    exe: str | None
    version: str | None
    source: str
    detail: str


def _dsh_sdk_version() -> str | None:
    """Installed DeepSeek Harness Python SDK version (diagnostic only).

    The in-process dispatch path (`_run_dsh_sdk_dispatch`) goes through this
    package, which is versioned independently of the dsh CLI product. It is
    printed for correlation but is not compared against `dsh_target_build`.
    """
    try:
        return importlib.metadata.version("deepseek-harness-sdk")
    except importlib.metadata.PackageNotFoundError:
        return None


def _read_dsh_version_from_install_tree(exe_path: str) -> tuple[str | None, str]:
    """Read the dsh version from the `@deepseek-ai/dsh` package.json above exe."""
    try:
        resolved = Path(exe_path).resolve()
    except OSError as exc:
        return None, f"cannot resolve {exe_path}: {exc}"
    for candidate_dir in list(resolved.parents)[:5]:
        manifest = candidate_dir / "package.json"
        if not manifest.is_file():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("name") != "@deepseek-ai/dsh":
            continue
        version = data.get("version")
        if isinstance(version, str) and version.strip():
            return version.strip(), f"install tree manifest {manifest}"
    return None, f"no @deepseek-ai/dsh package.json found above {resolved}"


def _resolve_dsh_probe_path() -> tuple[str | None, str]:
    """Resolve the read-only dsh probe target: ATR_DSH_CLI_PATH > pin > PATH.

    The pinned path is the reference host's shim; other hosts (and CI) either
    override it explicitly or fall back to `dsh` on PATH. Never raises: the
    caller turns an unresolved path into an explicit "unavailable" probe result
    instead of a silent skip.
    """
    override = os.environ.get("ATR_DSH_CLI_PATH")
    if override is not None and override.strip():
        return override.strip(), "env ATR_DSH_CLI_PATH"
    if Path(DEFAULT_DSH_PROBE_PATH).exists():
        return DEFAULT_DSH_PROBE_PATH, "pinned ATR_DSH_PROBE_PATH"
    on_path = shutil.which(BACKEND_DSH)
    if on_path:
        return on_path, "PATH lookup"
    return None, "unresolved"


def _probe_dsh_build(exe: str | None = None) -> DshBuildInfo:
    """Probe the actual dsh build: `dsh --version` first, install tree as fallback.

    The CLI probe is authoritative because it is what boots a profile; the
    install-tree read is a fallback for a broken shim/wrapper (the local
    `/home/gw/bin/dsh` shim can fail before reaching node), so a damaged shim
    yields a build instead of a silent "unknown". Read-only: only
    `<exe> --version` is executed.
    """
    resolved_exe = exe or _resolve_dsh_probe_path()[0]
    if not resolved_exe:
        return DshBuildInfo(None, None, "unavailable", "dsh CLI not found on PATH")
    probe_error = ""
    try:
        proc = subprocess.run(
            [resolved_exe, "--version"],
            capture_output=True,
            text=True,
            timeout=_DSH_VERSION_PROBE_TIMEOUT_SEC,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        probe_error = f"`{resolved_exe} --version` failed: {type(exc).__name__}: {exc}"
    else:
        lines = (proc.stdout or "").strip().splitlines()
        first_line = lines[0].strip() if lines else ""
        if proc.returncode == 0 and first_line:
            return DshBuildInfo(resolved_exe, first_line, "cli", f"`{resolved_exe} --version`")
        stderr_lines = (proc.stderr or "").strip().splitlines()
        stderr_tail = stderr_lines[-1].strip()[:200] if stderr_lines else ""
        probe_error = f"`{resolved_exe} --version` exited {proc.returncode}"
        if stderr_tail:
            probe_error = f"{probe_error}: {stderr_tail}"
    tree_version, tree_detail = _read_dsh_version_from_install_tree(resolved_exe)
    if tree_version is not None:
        return DshBuildInfo(resolved_exe, tree_version, "install-tree", tree_detail)
    return DshBuildInfo(resolved_exe, None, "unavailable", f"{probe_error}; {tree_detail}")


def _normalize_dsh_version(value: str) -> str:
    normalized = value.strip()
    if normalized[:1] in ("v", "V"):
        normalized = normalized[1:].strip()
    return normalized


def _dsh_target_is_path(target: str) -> bool:
    return os.sep in target or target.startswith("~")


def _dsh_build_matches(target: str, info: DshBuildInfo) -> tuple[bool, str]:
    """Compare the target build with the probed build (exact; never fuzzy).

    A version target must equal `dsh --version`'s first line (a leading `v` is
    tolerated); an install-tree path must exist and contain the probed exe.
    Substring/prefix matching is deliberately not supported: a silently accepted
    near-match is exactly the failure mode this pin exists to prevent.
    """
    if info.version is None or info.exe is None:
        return False, f"actual dsh build could not be determined ({info.detail})"
    if _dsh_target_is_path(target):
        wanted = Path(target).expanduser()
        try:
            wanted_resolved = wanted.resolve(strict=True)
        except OSError as exc:
            return False, f"target path is not usable ({type(exc).__name__}): {target}"
        try:
            actual = Path(info.exe).resolve()
        except OSError as exc:
            return False, f"cannot resolve actual dsh exe {info.exe}: {exc}"
        if wanted_resolved.is_dir():
            if wanted_resolved == actual or wanted_resolved in actual.parents:
                return True, f"actual exe {actual} is under target dir {wanted_resolved}"
            return False, f"actual exe {actual} is not under target dir {wanted_resolved}"
        if wanted_resolved == actual:
            return True, f"actual exe == target path {wanted_resolved}"
        return False, f"actual exe {actual} != target path {wanted_resolved}"
    if _normalize_dsh_version(target) == _normalize_dsh_version(info.version):
        return True, f"actual version {info.version!r} matches target"
    return False, f"target {target!r} != actual {info.version!r}"


def _resolve_dsh_target_build(
    file_cfg: dict[str, object] | None = None,
    env_cfg: dict[str, object] | None = None,
) -> tuple[str, str]:
    """Resolve the target dsh build: ATR_DSH_EXPECTED_BUILD > env > file > default.

    `ATR_DSH_EXPECTED_BUILD` is the acceptance/CI override: it wins over the
    config layer so a verifier can force a mismatch without editing `.loop/`.
    """
    override = os.environ.get("ATR_DSH_EXPECTED_BUILD")
    if override is not None and override.strip():
        return override.strip(), "env ATR_DSH_EXPECTED_BUILD"
    env_value = (env_cfg or {}).get("dsh_target_build")
    if isinstance(env_value, str) and env_value.strip():
        return env_value.strip(), "env LOOP_DSH_TARGET_BUILD"
    file_value = (file_cfg or {}).get("dsh_target_build")
    if file_value is None:
        return DEFAULT_DSH_TARGET_BUILD, "default"
    # Present but unusable must fail loud instead of silently falling back to
    # the default (that fallback would hide a broken pin declaration).
    return _coerce_str_config(file_value, field_name="dsh_target_build"), "file"


def _resolve_dsh_profile() -> tuple[str, str]:
    """Resolve the dsh profile: ATR_DSH_PROFILE > DSH_PROFILE > CLI default."""
    for env_name in ("ATR_DSH_PROFILE", "DSH_PROFILE"):
        raw = os.environ.get(env_name)
        if raw is not None and raw.strip():
            return raw.strip(), f"env {env_name}"
    return DEFAULT_DSH_CLI_PROFILE, "default"


def cmd_check_dsh(paths: LoopPaths | None = None) -> int:
    """Print actual vs target dsh build + profile; return a non-zero code on drift."""
    resolved_paths = _resolve_paths(paths)
    file_cfg = _load_config(paths=resolved_paths)
    env_cfg = _load_env_config()
    target_build, target_source = _resolve_dsh_target_build(file_cfg=file_cfg, env_cfg=env_cfg)
    info = _probe_dsh_build()
    profile, profile_source = _resolve_dsh_profile()
    matched, match_detail = _dsh_build_matches(target_build, info)
    if matched:
        status = "MATCH"
    elif info.version is None:
        status = "UNKNOWN"
    else:
        status = "MISMATCH"

    print("dsh build check (PM #5503)")
    print(f"  profile:       {profile} [{profile_source}]")
    profile_dir = os.environ.get("DSH_PROFILE_DIR", "").strip()
    if profile_dir:
        print(f"  profile_dir:   {profile_dir}")
    print(f"  target_build:  {target_build} [{target_source}]")
    actual_label = info.version if info.version is not None else "<unavailable>"
    exe_label = f" via {info.exe}" if info.exe else ""
    print(f"  actual_build:  {actual_label} [{info.source}{exe_label}]")
    sdk_version = _dsh_sdk_version()
    sdk_label = sdk_version if sdk_version else "not installed"
    print(f"  sdk:           deepseek-harness-sdk {sdk_label} (in-process dispatch path; tracked separately)")
    print(f"  status:        {status}")
    print(f"  detail:        {match_detail}")

    if matched:
        return EXIT_OK
    if info.version is None:
        print(
            f"WARNING: cannot determine the actual dsh build — target={target_build!r}, "
            f"profile={profile!r}, reason={info.detail}",
            file=sys.stderr,
        )
        print(
            "WARNING: an unprobed dsh build is not a match; "
            "see docs/dsh-build-compatibility.md before dispatching.",
            file=sys.stderr,
        )
        return EXIT_DSH_BUILD_UNKNOWN
    print(
        f"WARNING: dsh build mismatch — {DSH_VERSION_MISMATCH_MARKER}: target={target_build!r}, "
        f"actual={info.version!r}, profile={profile!r}. Profile boot / event-stream shape / "
        "session storage may differ from the target build "
        "(see docs/dsh-build-compatibility.md).",
        file=sys.stderr,
    )
    return EXIT_DSH_BUILD_MISMATCH


# ── dsh startup self-check (PM #5503) ─────────────────────────────────
# `check-dsh` is on-demand; this block makes the pin loud at *process start*.
# Every invocation prints the actual build + profile to stdout (never only on
# failure), drift additionally goes to stderr with DSH_VERSION_MISMATCH_MARKER,
# and a process that is about to run the dsh channel aborts with
# EXIT_DSH_BUILD_MISMATCH instead of continuing on an unverified build.
#
# Scope decision (documented in docs/dsh-build-compatibility.md §3): the abort
# is scoped to (a) `--dsh-selfcheck`, (b) `run` when the dsh backend is selected.
# Aborting every command would break unrelated backends (`codex`/`opencode`)
# and every `main()` call in the suite on a drifted host, which contradicts this
# card's own backward-compatibility constraint. Print + stderr warning remains
# unconditional; silence is what is forbidden, not "process survives".
_DSH_SELFCHECK_HEADER = "dsh selfcheck (PM #5503)"


@dataclass(frozen=True, slots=True)
class DshSelfCheckResult:
    """Outcome of comparing the pinned dsh build/profile with the actual host."""

    target_build: str
    target_source: str
    actual_build: str | None
    actual_source: str
    exe: str | None
    profile: str
    profile_source: str
    pinned_profile: str
    build_matched: bool
    profile_matched: bool
    detail: str

    @property
    def drift(self) -> bool:
        return not (self.build_matched and self.profile_matched)

    @property
    def unprobeable(self) -> bool:
        return self.actual_build is None


def _run_dsh_selfcheck(
    *,
    target_override: str | None = None,
    probe: DshBuildInfo | None = None,
    paths: LoopPaths | None = None,
) -> DshSelfCheckResult:
    """Compare pin vs actual build/profile. Pure read; never raises on drift.

    ``target_override`` is the `--expect <version>` value: it replaces the
    configured target for the comparison, so `--dsh-selfcheck --expect X`
    asserts "this checkout pins X" and is machine-checkable.
    """
    resolved_paths = _resolve_paths(paths)
    if target_override is not None and target_override.strip():
        target_build, target_source = target_override.strip(), "cli --expect"
    else:
        target_build, target_source = _resolve_dsh_target_build(
            file_cfg=_load_config(paths=resolved_paths),
            env_cfg=_load_env_config(),
        )
    info = probe if probe is not None else _probe_dsh_build()
    profile, profile_source = _resolve_dsh_profile()
    build_matched, match_detail = _dsh_build_matches(target_build, info)
    profile_matched = profile == DEFAULT_DSH_CLI_PROFILE
    if not profile_matched:
        match_detail = (
            f"{match_detail}; profile {profile!r} != pinned profile {DEFAULT_DSH_CLI_PROFILE!r}"
        )
    return DshSelfCheckResult(
        target_build=target_build,
        target_source=target_source,
        actual_build=info.version,
        actual_source=info.source,
        exe=info.exe,
        profile=profile,
        profile_source=profile_source,
        pinned_profile=DEFAULT_DSH_CLI_PROFILE,
        build_matched=build_matched,
        profile_matched=profile_matched,
        detail=match_detail,
    )


def _dsh_selfcheck_lines(result: DshSelfCheckResult) -> list[str]:
    """Render the startup banner. Always emitted, match or drift."""
    actual_label = result.actual_build if result.actual_build is not None else "<unavailable>"
    exe_label = f" via {result.exe}" if result.exe else ""
    status = "MATCH" if not result.drift else ("UNKNOWN" if result.unprobeable else "MISMATCH")
    return [
        _DSH_SELFCHECK_HEADER,
        f"  dsh_version:   {actual_label} [{result.actual_source}{exe_label}]",
        f"  dsh_profile:   {result.profile} [{result.profile_source}]",
        f"  target_build:  {result.target_build} [{result.target_source}]",
        f"  pinned_profile: {result.pinned_profile}",
        f"  status:        {status}",
        f"  detail:        {result.detail}",
    ]


def _dsh_selfcheck_stream(args: object) -> str:
    """Banner goes to stderr only when this command's stdout is machine-readable."""
    if getattr(args, "json", False) or getattr(args, "outcome_only", False):
        return "stderr"
    return "stdout"


def _warn_dsh_drift(result: DshSelfCheckResult, *, context: str) -> None:
    """stderr warning for drift; the marker text is the machine-checkable contract."""
    if result.unprobeable:
        print(
            f"WARNING: cannot determine the actual dsh build — {context}: "
            f"target={result.target_build!r}, profile={result.profile!r}, detail={result.detail}",
            file=sys.stderr,
        )
        return
    print(
        f"WARNING: {DSH_VERSION_MISMATCH_MARKER} — {context}: target={result.target_build!r}, "
        f"actual={result.actual_build!r}, profile={result.profile!r} "
        f"(pinned {result.pinned_profile!r}). See docs/dsh-build-compatibility.md.",
        file=sys.stderr,
    )


def _dsh_drift_override_enabled() -> bool:
    raw = os.environ.get(DSH_DRIFT_OVERRIDE_ENV, "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _dsh_backend_requested(
    *,
    worker_backend: object = None,
    reviewer_backend: object = None,
    file_cfg: dict[str, object] | None = None,
    env_cfg: dict[str, object] | None = None,
) -> bool:
    """True when this invocation would run the dsh channel.

    CLI value > env var > config file > built-in default, matching the
    `_cfg_val` chain used when the run config is built.
    """
    candidates: list[object] = [worker_backend, reviewer_backend]
    for key in ("worker_backend", "reviewer_backend"):
        candidates.append((env_cfg or {}).get(key))
        candidates.append((file_cfg or {}).get(key))
    return any(
        isinstance(value, str) and value.strip().lower() == BACKEND_DSH for value in candidates
    )


def cmd_dsh_selfcheck(
    *,
    expect: str | None = None,
    paths: LoopPaths | None = None,
) -> int:
    """`--dsh-selfcheck [--expect VERSION]`: machine-checkable pin gate.

    Two modes, deliberately distinct:

    * ``--expect X`` — **pin assertion**. Exit 0 iff the checkout pins ``X``
      (CLI > env > file > default chain resolved). Host drift is still printed
      with status MISMATCH and warned on stderr with
      DSH_VERSION_MISMATCH_MARKER, but does not fail this mode: the question
      asked is "what is the pin?", which a verifier needs decoupled from the
      host it happens to run on.
    * no ``--expect`` — **host comparison**. Exit 0 only when the actual build
      and profile match the pin; drift exits EXIT_DSH_BUILD_MISMATCH and an
      unprobeable build exits EXIT_DSH_BUILD_UNKNOWN.
    """
    resolved_paths = _resolve_paths(paths)
    result = _run_dsh_selfcheck(target_override=None, paths=resolved_paths)
    assertion_mode = expect is not None and bool(expect.strip())
    lines = _dsh_selfcheck_lines(result)
    if assertion_mode:
        lines.append(f"  expected:      {expect.strip()} [cli --expect]")
    print("\n".join(lines))

    if assertion_mode:
        if _normalize_dsh_version(expect) != _normalize_dsh_version(result.target_build):
            print(
                f"WARNING: {DSH_VERSION_MISMATCH_MARKER} — --expect {expect.strip()!r} != "
                f"pinned target {result.target_build!r} [{result.target_source}]; "
                "the pin declaration and the expectation disagree",
                file=sys.stderr,
            )
            return EXIT_DSH_BUILD_MISMATCH
        if result.drift:
            # Pin assertion holds; host drift is still reported loudly (below).
            _warn_dsh_drift(result, context="--dsh-selfcheck --expect (pin matched, host drift)")
        print(
            f"  exit_reason:   expectation matches the pin [{result.target_source}]"
            + (" (host drift reported, not fatal in --expect mode)" if result.drift else "")
        )
        return EXIT_OK

    if not result.drift:
        return EXIT_OK
    _warn_dsh_drift(result, context="--dsh-selfcheck")
    if result.unprobeable:
        return EXIT_DSH_BUILD_UNKNOWN
    if _dsh_drift_override_enabled():
        print(
            f"NOTE: {DSH_DRIFT_OVERRIDE_ENV} is set — reporting drift without failing",
            file=sys.stderr,
        )
        return EXIT_OK
    return EXIT_DSH_BUILD_MISMATCH


def _startup_dsh_gate(args: object, paths: LoopPaths | None = None) -> int | None:
    """Unconditional startup banner + scoped hard gate. Returns exit code or None.

    Called once from `main()` before any command runs. Never raises: a probe
    failure is reported, not swallowed, and never turns a non-dsh command into
    a crash.

    ``ATR_DSH_SKIP_STARTUP_BANNER`` is the suite/embedding opt-out for the
    banner itself: it skips the probe *and* the gate. Every explicit entry
    (`--dsh-selfcheck`, `check-dsh`, and the dsh-channel refusal) keeps working,
    so opting out of the banner cannot be used to hide drift from a check.
    """
    if os.environ.get(DSH_SKIP_STARTUP_BANNER_ENV, "").strip().lower() in {"1", "true", "yes", "on"}:
        return None
    try:
        result = _run_dsh_selfcheck(paths=paths)
    except (ConfigError, ValidationError) as exc:
        # A broken pin declaration must not be silent either.
        print(f"WARNING: {DSH_VERSION_MISMATCH_MARKER} — dsh pin config is unusable: {exc}", file=sys.stderr)
        return None
    stream = sys.stderr if _dsh_selfcheck_stream(args) == "stderr" else sys.stdout
    print("\n".join(_dsh_selfcheck_lines(result)), file=stream)
    if not result.drift:
        return None

    context = "startup self-check"
    _warn_dsh_drift(result, context=context)
    if _dsh_drift_override_enabled():
        print(
            f"NOTE: {DSH_DRIFT_OVERRIDE_ENV} is set — continuing despite dsh build drift",
            file=sys.stderr,
        )
        return None
    cmd = getattr(args, "cmd", None)
    if cmd != "run":
        return None
    env_cfg = _load_env_config()
    file_cfg = _load_config(paths=_resolve_paths(paths))
    if not _dsh_backend_requested(
        worker_backend=getattr(args, "worker_backend", None),
        reviewer_backend=getattr(args, "reviewer_backend", None),
        file_cfg=file_cfg,
        env_cfg=env_cfg,
    ):
        return None
    print(
        "ERROR: refusing to run the dsh channel on a build/profile that does not match the pin "
        f"(target={result.target_build!r}, actual={result.actual_build!r}, profile={result.profile!r}). "
        f"Set {DSH_DRIFT_OVERRIDE_ENV}=1 only after reading docs/dsh-build-compatibility.md.",
        file=sys.stderr,
    )
    return EXIT_DSH_BUILD_UNKNOWN if result.unprobeable else EXIT_DSH_BUILD_MISMATCH


def _reviewer_patch_independence(patch: object) -> str:
    """Classify the configured route; unknown or relative paths fail closed."""
    if isinstance(patch, str) and Path(patch).is_absolute():
        if Path(patch).name == "fallback.patch.yml":
            return "fallback-same-family"
        if Path(patch).name == "reviewer.patch.yml":
            return "cross-family"
    return "unknown"


_MODEL_FAMILY_PREFIXES = (
    ("deepseek", "deepseek"), ("chatgpt", "gpt"), ("gpt", "gpt"),
    ("o1", "gpt"), ("o3", "gpt"), ("o4", "gpt"), ("claude", "claude"),
    ("gemini", "gemini"), ("glm", "glm"), ("qwen", "qwen"),
    ("kimi", "kimi"), ("moonshot", "kimi"),
)


def _identity_family(model: object) -> str:
    if not isinstance(model, str) or not model.strip():
        return "unknown"
    raw = model.strip().lower()
    for candidate in (raw, raw.rsplit("/", 1)[-1]):
        for prefix, family in _MODEL_FAMILY_PREFIXES:
            if candidate.startswith(prefix):
                return family
    return "unknown"


def _session_identity(session_id: object) -> tuple[str | None, str | None, str | None]:
    """Read provider/model from the actual session log; never trust model output."""
    if not isinstance(session_id, str) or not session_id.strip():
        return None, None, None
    root = Path(os.environ.get("DSH_SESSIONS_ROOT", str(Path.home() / ".dsh" / "sessions"))).expanduser()
    candidates = [root / session_id, *sorted(root.glob(f"*/{session_id}"))]
    session_dir = next((p for p in candidates if p.is_dir()), None)
    if session_dir is None:
        return None, None, None
    for path in (session_dir / "session.v4.jsonl", session_dir / "session.v4.jsonl.zstd"):
        if not path.is_file():
            continue
        try:
            if path.suffix == ".zstd":
                proc = subprocess.run(["zstd", "-dc", str(path)], capture_output=True, timeout=10, check=False)
                if proc.returncode != 0:
                    continue
                text = proc.stdout.decode("utf-8", "replace")
            else:
                text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError):
            continue
        provider = model = None
        parsed = False
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            parsed = True
            sources = [event, event.get("data")]
            for source in sources:
                if not isinstance(source, dict):
                    continue
                provider = provider or source.get("agentProvider") or source.get("provider")
                model = model or source.get("agentModel") or source.get("model")
                header = source.get("header")
                config = header.get("config") if isinstance(header, dict) else None
                if isinstance(config, dict):
                    provider = provider or config.get("provider")
                    model = model or config.get("model")
        if parsed and isinstance(provider, str) and isinstance(model, str):
            return provider.strip(), model.strip(), str(path.resolve())
    return None, None, None


def _last_success_session(log: Path, round_num: int | None = None) -> str | None:
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    sid = None
    successful = False
    entry_round: int | None = None
    for line in lines:
        if line.startswith("[") and "returncode=" in line:
            successful = "returncode=0" in line
            sid = None
            entry_round = None
        elif line.startswith("round="):
            try:
                entry_round = int(line.split("=", 1)[1].strip())
            except ValueError:
                entry_round = None
        elif successful and line.startswith("session_id="):
            value = line.split("=", 1)[1].strip()
            if value:
                sid = value
        elif line.startswith("-" * 10) and successful and sid and (round_num is None or entry_round == round_num):
            return sid
    return sid if successful and (round_num is None or entry_round == round_num) else None


def _reviewer_dispatch_identity(
    paths: LoopPaths, *, task_id: str, run_id: str, round_num: int
) -> dict[str, object]:
    """Read dispatcher-owned provenance, never fields supplied by the model.

    Family labels describe the configured patch route, not verified weights.
    Bind to the run and round so a previous success cannot certify a new review.
    Within one round, later successful dispatches overwrite earlier successes;
    failed attempts leave the last success intact (not per-dispatch binding).
    """
    unknown: dict[str, object] = {"patch": None, "independence": "unknown", "reason": "missing identity", "evidence": None}
    try:
        record = json.loads((paths.logs / "reviewer_identity.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return unknown
    if not isinstance(record, dict) or any(
        record.get(key) != value or value in (None, "")
        for key, value in (("task_id", task_id), ("run_id", run_id), ("round", round_num))
    ):
        return unknown
    identity = record.get("identity")
    if not isinstance(identity, dict):
        return unknown
    reviewer_sid = identity.get("session_id")
    worker_sid = identity.get("worker_session_id") or _last_success_session(paths.logs / "worker_dispatch.log", round_num)
    rp, rm, rlog = _session_identity(reviewer_sid)
    wp, wm, wlog = _session_identity(worker_sid)
    identity.update({"session_id": reviewer_sid, "provider": rp, "model": rm,
                     "family": _identity_family(rm), "worker_session_id": worker_sid,
                     "worker_provider": wp, "worker_model": wm,
                     "worker_family": _identity_family(wm)})
    reason = None
    if not reviewer_sid or not worker_sid:
        reason = "missing reviewer or worker session_id"
    elif not rlog or not wlog:
        reason = "session log missing or unreadable"
    elif not rp or not rm or not wp or not wm or rp.lower() in {"auto", "unknown"} or wp.lower() == "unknown" or _identity_family(rm) == "unknown" or _identity_family(wm) == "unknown":
        reason = "provider/model unresolved or auto/unknown"
    elif _identity_family(rm) == _identity_family(wm):
        reason = "reviewer and worker are same model family"
    identity["independence"] = "cross-family" if reason is None else ("fallback-same-family" if "same model family" in reason else "unknown")
    identity["reason"] = reason
    prior_evidence = identity.get("evidence") if isinstance(identity.get("evidence"), dict) else {}
    identity["evidence"] = {"log_path": prior_evidence.get("log_path"), "timestamp": prior_evidence.get("timestamp"),
                             "reviewer_session_log": rlog, "worker_dispatch_log": str((paths.logs / "worker_dispatch.log").resolve()),
                             "worker_session_log": wlog}
    patch = identity.get("patch")
    identity["patch_basename"] = Path(patch).name if isinstance(patch, str) and patch else None
    return identity


def _write_dispatch_log(
    role: str,
    cmd: list[str],
    result: subprocess.CompletedProcess[str],
    session_id: str | None,
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    _ensure_logs_dir(paths=resolved_paths)
    log = _dispatch_log_path(role, paths=resolved_paths)
    timestamp = _ts()
    with open(log, "a", encoding="utf-8") as f:
        f.write(f"[{timestamp}] role={role} returncode={result.returncode}\n")
        try:
            current_state = json.loads(resolved_paths.state.read_text(encoding="utf-8"))
            if isinstance(current_state, dict) and current_state.get("round") is not None:
                f.write(f"round={current_state['round']}\n")
        except (OSError, ValueError):
            pass
        if session_id:
            f.write(f"session_id={session_id}\n")
        f.write(f"cmd={' '.join(cmd)}\n")
        if result.stdout:
            f.write("stdout:\n")
            redacted_stdout = _redact_sensitive_log_text(result.stdout)
            f.write(redacted_stdout)
            if not redacted_stdout.endswith("\n"):
                f.write("\n")
        if result.stderr:
            f.write("stderr:\n")
            redacted_stderr = _redact_sensitive_log_text(result.stderr)
            f.write(redacted_stderr)
            if not redacted_stderr.endswith("\n"):
                f.write("\n")
        f.write("-" * 60 + "\n")
    if role == "reviewer" and result.returncode == 0:
        # Capture the actual successful argv, not the requested route or the
        # reviewer's self-report. Failed retries must not replace this record.
        patch = None
        if "--patch" in cmd:
            index = cmd.index("--patch") + 1
            if index < len(cmd):
                patch = cmd[index]
        basename = Path(patch).name if patch else None
        independence = "unknown"
        try:
            state = json.loads(resolved_paths.state.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        worker_sid = _last_success_session(resolved_paths.logs / "worker_dispatch.log", state.get("round"))
        reviewer_provider, reviewer_model, reviewer_log = _session_identity(session_id)
        worker_provider, worker_model, worker_log = _session_identity(worker_sid)
        _atomic_write_json(resolved_paths.logs / "reviewer_identity.json", {
            "task_id": state.get("task_id"),
            "run_id": state.get("run_id"),
            "round": state.get("round"),
            "identity": {
                "patch": patch,
                "patch_basename": basename,
                "independence": independence,
                "session_id": session_id,
                "provider": reviewer_provider,
                "model": reviewer_model,
                "family": _identity_family(reviewer_model),
                "worker_session_id": worker_sid,
                "worker_provider": worker_provider,
                "worker_model": worker_model,
                "worker_family": _identity_family(worker_model),
                "evidence": {"log_path": str(log.resolve()), "timestamp": timestamp},
            },
        })


def _dispatch_failure_hint(
    *,
    backend: str,
    stderr: str,
    timeout: bool = False,
    timeout_sec: int | None = None,
) -> str:
    hints: list[str] = []
    lowered = stderr.lower()
    effective_timeout_sec = DEFAULT_DISPATCH_TIMEOUT_SEC if timeout_sec is None else timeout_sec
    if any(token in lowered for token in ("command not found", "not recognized")):
        hints.append(f"Backend {backend} not found. Run `{backend} --version` to verify installation.")
    if any(
        token in lowered
        for token in (
            "authentication",
            "auth token",
            "token expired",
            "auth failed",
            "api key",
            "unauthorized",
            "401",
            "403",
        )
    ):
        hints.append(f"Authentication failed for {backend}. Check your API key / token configuration.")
    if any(token in lowered for token in ("rate limit", "429", "quota")):
        hints.append(f"{backend} rate limit hit. Wait a moment or increase --dispatch-timeout.")
    if timeout or any(token in lowered for token in ("timeout", "timed out")):
        hints.append(
            f"Backend {backend} timed out. Try increasing --dispatch-timeout (current: {effective_timeout_sec}s)."
        )
    if not hints:
        hints.append("check backend auth/network and retry.")
    return " Remediation: " + " ".join(hints)


def _retry_budget_fields(
    *,
    attempt: int,
    max_attempts: int,
    phase: Literal["before_attempt", "after_attempt"] = "after_attempt",
) -> dict[str, int]:
    total = max(1, int(max_attempts))
    bounded_attempt = max(1, int(attempt))
    consumed_raw = bounded_attempt if phase == "after_attempt" else bounded_attempt - 1
    consumed = min(total, max(0, consumed_raw))
    return {
        "retry_budget_total": total,
        "retry_budget_consumed": consumed,
        "retry_budget_remaining": max(0, total - consumed),
    }


def _session_deadline_from_state(state: dict) -> float | None:
    """Extract the session wallclock deadline from persisted state, if armed.

    Missing / non-numeric values mean the watchdog is not armed and callers
    simply proceed (zero behavior drift for sessions without a budget).
    """
    raw = state.get("session_deadline_at")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def _session_budget_fields(
    *,
    deadline_at: float | None,
    now: float | None = None,
    budget_sec: float = 0.0,
) -> dict[str, object]:
    """Pure session-wallclock budget arithmetic (PM #3263).

    ``deadline_at=None`` means the watchdog is disabled; the result then
    reports ``session_timed_out=False`` with ``session_remaining_sec=None``.
    ``now`` is injectable so tests need no time monkeypatching.
    ``budget_sec`` (the original session_timeout_sec) enables elapsed-time
    reconstruction; when <= 0 the elapsed field is ``None``.
    """
    if deadline_at is None:
        return {
            "session_elapsed_sec": None,
            "session_remaining_sec": None,
            "session_timed_out": False,
        }
    resolved_now = time.time() if now is None else now
    remaining = round(deadline_at - resolved_now, 3)
    elapsed = None
    if budget_sec > 0:
        elapsed = max(0.0, round(resolved_now - (deadline_at - budget_sec), 3))
    return {
        "session_elapsed_sec": elapsed,
        "session_remaining_sec": remaining,
        "session_timed_out": remaining <= 0,
    }


def _context_budget_report(
    *,
    observed_input: int | None,
    observed_total: int | None,
    prompt_chars: int | None,
    budget: int,
    warn_pct: int,
) -> dict[str, object]:
    """Pure context-token budget accounting (PM #3263, observation-only).

    Compares cumulative observations against ``budget``; ``budget <= 0`` means
    the ledger is disabled (exceeded/warned are always False). When real token
    counts are unavailable the ledger falls back to ``prompt_chars`` as a
    proxy and marks ``token_source="proxy"`` so upstream can distinguish
    proxy vs report accounting.
    """
    exceeded = False
    warned = False
    token_source = "report"
    comparator: int | None = observed_input
    if comparator is None and prompt_chars is not None:
        comparator = prompt_chars
        token_source = "proxy"
    if comparator is None:
        token_source = "none"
    elif budget > 0:
        warn_threshold = budget * max(0, min(100, warn_pct)) / 100
        exceeded = comparator > budget
        warned = (not exceeded) and comparator >= warn_threshold
    return {
        "context_input_tokens_observed": observed_input,
        "context_total_tokens_observed": observed_total,
        "context_prompt_chars_observed": prompt_chars,
        "context_budget": budget,
        "context_budget_exceeded": exceeded,
        "context_budget_warned": warned,
        "token_source": token_source,
    }


def _report_dispatch_result(
    *,
    role: str,
    backend: str,
    cmd: list[str],
    result: subprocess.CompletedProcess[str],
    attempt: int,
    max_attempts: int,
    session_id: str | None = None,
    stdout_len: int | None = None,
    timeout_sec: int | None = None,
    interrupted: bool = False,
    timeout_class: str | None = None,
    task_id: str | None = None,
    round_num: int | None = None,
    lane_id: str | None = None,
    task_mode: str | None = None,
    paths: LoopPaths | None = None,
    runtime_fields: dict[str, object] | None = None,
) -> None:
    _write_dispatch_log(role, cmd, result, session_id, paths=paths)
    event_type = (
        FEED_DISPATCH_COMPLETE
        if timeout_sec is None and result.returncode == 0 and not interrupted
        else FEED_DISPATCH_FAIL
    )
    data = _feed_data(
        task_id=task_id,
        round_num=round_num,
        role=role,
        lane_id=lane_id,
        mode=DISPATCH_BACKEND_NATIVE,
        backend=backend,
        returncode=result.returncode,
        attempt=attempt,
        max_attempts=max_attempts,
    )
    data.update(_retry_budget_fields(attempt=attempt, max_attempts=max_attempts, phase="after_attempt"))
    if timeout_sec is not None:
        data["timeout_sec"] = timeout_sec
    if timeout_class is not None:
        data["timeout_class"] = timeout_class
    if session_id is not None:
        data["session_id"] = session_id
    if stdout_len is not None:
        data["stdout_len"] = stdout_len
    if interrupted:
        data["interrupted"] = True
    # PM #3263 T3.1: task_mode observability — lives alongside the existing
    # mode=DISPATCH_BACKEND_NATIVE key (dispatch mode), distinct semantics.
    if task_mode is not None:
        data["task_mode"] = task_mode
    if runtime_fields:
        data.update(runtime_fields)
    _feed_event(
        event_type,
        level=("info" if timeout_sec is None and result.returncode == 0 else "error"),
        data=data,
    )


# PM #5485: hard bound between entering a terminal state (approved / failed /
# interrupted / max-rounds) and having no live member of the dispatched CLI
# family left. Mirrors DEFAULT_TERMINATE_TIMEOUT_SEC; asserted by
# tests/test_process_tree_termination.py::test_terminate_process_tree_kills_three_generations.
_TERMINAL_PROCESS_TREE_TIMEOUT_SEC = DEFAULT_TERMINATE_TIMEOUT_SEC
# Historical bound for reaping the direct child once the family has been
# signalled; the 5 s terminal budget belongs to the tree kill, not to this.
_PROC_REAP_TIMEOUT_SEC = 2.0


def _finalize_process_tree(
    proc: subprocess.Popen[str] | None,
    *,
    context: str,
    grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC,
    timeout_sec: float = _TERMINAL_PROCESS_TREE_TIMEOUT_SEC,
) -> None:
    """Reap a dispatched CLI family on a terminal path (PM #5485).

    ``Popen.terminate()`` only signals the direct child; the codex/claude/
    opencode CLIs leave grandchildren (shell wrappers, MCP shims, sub-agents)
    behind, which is the #4479a shape. This walks the family (group + PPID
    descendants), escalates to SIGKILL, then reaps the direct child so no
    zombie is left in the caller's table.
    """
    if proc is None:
        return
    signalled = terminate_process_tree(proc, grace_sec=grace_sec, timeout_sec=timeout_sec)
    with contextlib.suppress(subprocess.TimeoutExpired, OSError, AttributeError):
        proc.wait(timeout=_PROC_REAP_TIMEOUT_SEC)
    if len(signalled) > 1:
        _log(f"Terminated process family ({len(signalled)} pids) for {context}")


# T-4479 AC1: dispatched CLI families, keyed by role ("worker",
# "worker_lane_<id>", "reviewer"). The value is the group-leader pid, which
# remains a usable pgid after the leader itself has been reaped — that is the
# only handle left when the round subprocess exits before its worker does.
_ACTIVE_FAMILIES: dict[str, int] = {}


def _register_active_family(role: str, pgid: object) -> None:
    if isinstance(pgid, int) and pgid > 0:
        _ACTIVE_FAMILIES[str(role)] = pgid


def _unregister_active_family(role: str) -> None:
    _ACTIVE_FAMILIES.pop(str(role), None)


def _active_worker_families() -> dict[str, int]:
    return {role: pgid for role, pgid in _ACTIVE_FAMILIES.items() if role.startswith("worker")}


def _terminate_worker_subtree_on_terminal(
    *,
    context: str,
    only_roles: Iterable[str] | None = None,
    paths: LoopPaths | None = None,
) -> list[int]:
    """Terminate live worker families when the round reaches a terminal state.

    T-4479 AC1, option A: the round's terminal state must mean *the worker is
    gone*. The historical failure was subtler than a missing ``kill()`` — the
    round subprocess exited rc=3 while the worker kept running, so the outer
    loop's ``finally`` (which only acts while its direct child is alive) did
    nothing. Terminating **by group id** works in that case; the leader is
    reaped but its process group still holds the descendants.

    Every call emits the literal ``worker_subtree_terminated`` anchor, including
    the "nothing alive" case, so the terminal path is observable rather than
    silent.
    """
    allowed = {str(role) for role in only_roles} if only_roles is not None else None
    candidates = {
        role: pgid for role, pgid in _active_worker_families().items() if allowed is None or role in allowed
    }
    if not candidates:
        # Nothing registered is a *result*, not silence: the terminal path must
        # be observable in the feed either way.
        _feed_event(
            "worker_subtree_terminated",
            level="info",
            data=_feed_data(
                code="worker_subtree_terminated",
                context=context,
                pgid=None,
                signalled_pids=[],
                survivors=[],
                note="no live worker family registered",
            ),
            paths=paths,
        )
        _log(f"worker_subtree_terminated: no live worker family ({context})")
        return []
    signalled: list[int] = []
    for role, pgid in sorted(candidates.items()):
        role_signalled = terminate_process_family(
            pgid,
            grace_sec=DEFAULT_TERMINATE_GRACE_SEC,
            timeout_sec=_TERMINAL_PROCESS_TREE_TIMEOUT_SEC,
        )
        _unregister_active_family(role)
        signalled.extend(role_signalled)
        _feed_event(
            "worker_subtree_terminated",
            level="warning" if role_signalled else "info",
            data=_feed_data(
                role=role,
                code="worker_subtree_terminated",
                context=context,
                pgid=pgid,
                signalled_pids=sorted(set(role_signalled)),
                survivors=[],
            ),
            paths=paths,
        )
        _log(
            f"worker_subtree_terminated: role={role} pgid={pgid} "
            f"signalled={len(set(role_signalled))} pids ({context})"
        )
    return sorted(set(signalled))


def _emit_reviewer_must_run_alert(
    *,
    task_id: str,
    round_num: int,
    reason: str,
    head_sha: object = "",
    files_changed: object = None,
    paths: LoopPaths | None = None,
) -> dict[str, object]:
    """Emit the literal ``reviewer_must_run`` alert (T-4479 AC2).

    Returns the payload so callers/tests can assert on it without re-reading
    the feed. Alert level is ``error``: an unreviewed autonomous commit is a
    process failure even when the underlying change turns out to be correct.
    """
    payload = _reviewer_gate.build_reviewer_must_run_alert(
        task_id=task_id,
        round_num=round_num,
        reason=reason,
        head_sha=head_sha,
        files_changed=files_changed,
    )
    _feed_event(
        _reviewer_gate.ALERT_REVIEWER_MUST_RUN,
        level="error",
        data=_feed_data(**payload),
        paths=paths,
    )
    _log(
        f"{_reviewer_gate.ALERT_REVIEWER_MUST_RUN}: round={round_num} "
        f"head_sha={payload['head_sha']!r} reason={reason}",
        paths=paths,
    )
    return payload


def _read_pm_state_for_reconcile(
    repo_root: Path, task_id: str
) -> tuple[str | None, int | None, str | None, str | None]:
    """Best-effort PM-side view for reconciliation (T-4479 AC3).

    Prefer the PM SQLite database exposed through ``PM_DB_PATH``.  The database
    is opened read-only and failures are deliberately fail-open; the final
    element reports why the PM view was unavailable.  When no usable database
    path is configured, retain the operator-provided snapshot fallback.
    """
    db_path = os.environ.get("PM_DB_PATH")
    numeric_id = task_id.removeprefix("T-")
    if db_path:
        try:
            if Path(db_path).is_file():
                task_num = int(numeric_id)
                with sqlite3.connect(
                    f"file:{db_path}?mode=ro", uri=True, timeout=2.0
                ) as conn:
                    row = conn.execute(
                        "SELECT id, status, progress FROM tasks WHERE id = ?",
                        (task_num,),
                    ).fetchone()
                if row is None:
                    return None, None, None, f"task {task_num} not found"
                status = row[1]
                progress = row[2]
                if not isinstance(status, str):
                    return None, None, None, "sqlite: invalid task status type"
                # A NULL progress is legitimate PM data (6280 live rows: 0 NULL
                # today, but the column is nullable). Dropping the whole view
                # over it would also kill the status leg, so degrade narrowly.
                if progress is not None and not isinstance(progress, int):
                    progress = None
                return status, progress, f"T-{row[0]}", None
            db_reason = "PM_DB_PATH not readable"
        except Exception as exc:
            db_reason = f"sqlite: {exc}"
    else:
        db_reason = "PM_DB_PATH unset"

    snapshot = repo_root / ".loop" / "pm_state.json"
    try:
        data = _read_json_if_exists(snapshot)
    except ConfigError as exc:
        # An oversized snapshot is operator data we cannot read. This helper
        # feeds post-terminal reconciliation, which must never raise: a broken
        # snapshot may not mask the terminal outcome of a failed round.
        return None, None, None, f"{db_reason}; snapshot: {exc}"
    if not isinstance(data, dict):
        return None, None, None, db_reason
    status = data.get("status")
    progress = data.get("progress")
    snapshot_task_id = data.get("task_id")
    return (
        str(status) if status is not None else None,
        progress if isinstance(progress, int) else None,
        str(snapshot_task_id) if snapshot_task_id is not None else None,
        # The snapshot answered, but not from the preferred source: carry the
        # reason so the caller can mark the view *degraded* rather than live.
        db_reason,
    )


def _workspace_head_sha(repo_root: Path) -> str:
    try:
        return _git_at(repo_root, "rev-parse", "HEAD").strip()
    except (RuntimeError, OSError):
        return ""


def _reconcile_terminal_round(
    *,
    task_id: str,
    round_num: int,
    outcome: str,
    exit_code: int | None,
    base_sha: str,
    head_sha: str,
    work: dict | None,
    paths: LoopPaths,
) -> dict[str, object]:
    """Run post-terminal reconciliation and emit ``reconcile_mismatch`` (AC3).

    Always emits one ``reconcile_terminal`` event (the observation), and a
    second ``reconcile_mismatch`` error-level event when the views disagree.
    Never raises: reconciliation must not mask the terminal outcome.
    """
    repo_root = paths.root
    workspace_head = _workspace_head_sha(repo_root)
    pm_status, pm_progress, pm_task_id, pm_unavailable_reason = _read_pm_state_for_reconcile(
        repo_root, task_id
    )
    files_changed = work.get("files_changed", []) if isinstance(work, dict) else []
    round_head = head_sha
    if isinstance(work, dict):
        round_head = str(work.get("head_sha") or head_sha)
    result = _terminal_reconcile.reconcile_terminal(
        task_id=task_id,
        round_num=round_num,
        outcome=outcome,
        exit_code=exit_code,
        round_head_sha=round_head,
        base_sha=base_sha,
        files_changed=files_changed,
        workspace_head_sha=workspace_head,
        pm_status=pm_status,
        pm_progress=pm_progress,
        expected_task_id=pm_task_id,
    )
    _feed_event(
        "reconcile_terminal",
        level="info",
        data=_feed_data(**result),
        paths=paths,
    )
    if pm_unavailable_reason is not None:
        # Two distinguishable shapes: no PM view at all (data came from
        # nowhere) versus a *degraded* view served by the operator snapshot
        # because the preferred database was unusable. Collapsing them would
        # let an operator believe stale snapshot data is live PM data.
        degraded = pm_status is not None
        _feed_event(
            "reconcile_pm_view_degraded" if degraded else "reconcile_pm_view_unavailable",
            level="warning",
            data=_feed_data(reason=pm_unavailable_reason),
            paths=paths,
        )
    if result.get("mismatched"):
        _feed_event(
            _terminal_reconcile.ALERT_RECONCILE_MISMATCH,
            level="error",
            data=_feed_data(**result),
            paths=paths,
        )
        _log(
            f"{_terminal_reconcile.ALERT_RECONCILE_MISMATCH}: round={round_num} "
            f"mismatches={','.join(cast(list[str], result['mismatches']))}",
            paths=paths,
        )
    return result


def _collect_streamed_process_output(
    proc: subprocess.Popen[str],
    *,
    role: str,
    backend: str,
    parse_event_fn: BackendParseEventFn,
    stdin_text: str | None,
    timeout_sec: int,
    verbose: bool,
    summary_callback: Callable[[str], None] | None = None,
    stdout_line_callback: Callable[[str], None] | None = None,
) -> tuple[str, str, int, bool]:
    _ensure_parent_death_monitor()
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    stdin_thread: threading.Thread | None = None

    def _write_stdin() -> None:
        if stdin_text is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(stdin_text)
        except OSError:
            pass
        finally:
            _close_pipe(proc.stdin)

    def _read_pipe(pipe, sink: list[str], line_callback=None) -> None:
        if pipe is None:
            return
        try:
            try:
                for raw_line in pipe:
                    sink.append(raw_line)
                    if line_callback is not None:
                        line_callback(raw_line)
            except (OSError, ValueError):
                # PM #3346: defensive — if the pipe is ever closed underneath
                # a blocked read (bounded reclaim abandons the reader, and any
                # external close of the process's pipe raises here), treat it
                # as EOF and exit quietly.
                pass
        finally:
            _close_pipe(pipe)

    if stdin_text is not None and proc.stdin is not None:
        stdin_thread = threading.Thread(target=_write_stdin, daemon=True)
        stdin_thread.start()

    def _on_stdout_line(raw_line: str) -> None:
        if stdout_line_callback is not None:
            stdout_line_callback(raw_line)
        _stream_dispatch_stdout_line(
            role,
            backend,
            raw_line,
            parse_event_fn,
            verbose=verbose,
            on_summary=summary_callback,
        )

    stdout_thread = threading.Thread(
        target=_read_pipe,
        args=(
            proc.stdout,
            stdout_chunks,
            _on_stdout_line,
        ),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_read_pipe,
        args=(proc.stderr, stderr_chunks, None),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()

    deadline = None if timeout_sec <= 0 else (time.monotonic() + timeout_sec)
    timed_out = False
    while proc.poll() is None:
        if deadline is not None and time.monotonic() > deadline:
            timed_out = True
            _close_pipe(proc.stdin)
            # PM #5485: the whole family, not just the direct child — a
            # timed-out CLI leaves grandchildren holding both pipes.
            terminate_process_tree(proc)
            break
        time.sleep(DISPATCH_STREAM_POLL_SEC)

    returncode = proc.wait()

    # PM #3346: bounded reclaim of pipe-reader threads. A grandchild holding
    # the pipe write ends (opencode CLI spawning agent descendants) keeps the
    # reader blocked in 'for raw_line in pipe' forever — unbounded join()
    # would hang the main thread with no path to retry exhaustion.
    # Note: we deliberately do NOT close the pipe from here — CPython io
    # objects hold an internal lock while blocked in readline(), so close()
    # from the main thread would itself block until the grandchild exits.
    # The abandoned reader is a daemon thread: it finishes on its own when
    # the grandchild eventually closes the write ends (EOF), or dies at
    # process exit.
    def _join_reader(thread: threading.Thread, stream_name: str) -> None:
        thread.join(timeout=_PIPE_READER_JOIN_TIMEOUT_SEC)
        if thread.is_alive():
            _log(
                f"abandoning blocked {stream_name} reader after "
                f"{_PIPE_READER_JOIN_TIMEOUT_SEC:.1f}s; grandchild may hold the pipe"
            )

    _join_reader(stdout_thread, "stdout")
    _join_reader(stderr_thread, "stderr")
    if stdin_thread is not None:
        stdin_thread.join(timeout=5.0)
    return "".join(stdout_chunks), "".join(stderr_chunks), returncode, timed_out


def _collect_streamed_text_output(
    proc: subprocess.Popen[str],
    *,
    stdout_line_callback: Callable[[str], None] | None = None,
) -> tuple[str, str, int]:
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    # PM #3351: reader exceptions are stashed here instead of swallowed so the
    # legacy propagation contract (callback errors raised after a bounded
    # proc.wait(timeout=1)) is preserved — see tests:837.
    stream_error: list[BaseException] = []

    def _read_pipe(pipe, sink: list[str], line_callback=None) -> None:
        if pipe is None:
            return
        try:
            for raw_line in pipe:
                sink.append(raw_line)
                if line_callback is not None:
                    line_callback(raw_line)
        except Exception as exc:
            stream_error.append(exc)
        finally:
            _close_pipe(pipe)

    stdout_thread = threading.Thread(
        target=_read_pipe,
        args=(proc.stdout, stdout_chunks, stdout_line_callback),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_read_pipe,
        args=(proc.stderr, stderr_chunks, None),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()

    # PM #3351: bounded reclaim of pipe-reader threads (mirrors
    # _collect_streamed_process_output, #3346). A grandchild holding the pipe
    # write ends keeps a reader blocked forever; unbounded join() would hang
    # the main thread. We do NOT close the pipe from here — CPython io objects
    # hold an internal lock while blocked in readline(), so close() from the
    # main thread would itself block until the grandchild exits. The abandoned
    # reader is a daemon thread and exits on its own at EOF or process exit.
    def _join_reader(thread: threading.Thread, stream_name: str) -> None:
        thread.join(timeout=_PIPE_READER_JOIN_TIMEOUT_SEC)
        if thread.is_alive():
            _log(
                f"abandoning blocked {stream_name} reader after "
                f"{_PIPE_READER_JOIN_TIMEOUT_SEC:.1f}s; grandchild may hold the pipe"
            )

    _join_reader(stdout_thread, "stdout")
    _join_reader(stderr_thread, "stderr")
    if stream_error:
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=1)
        raise stream_error[0]

    returncode = proc.wait()
    return "".join(stdout_chunks), "".join(stderr_chunks), returncode


def _terminate_subprocess_on_interrupt(proc: subprocess.Popen[str], *, context: str) -> None:
    _close_pipe(getattr(proc, "stdin", None))

    is_running = False
    try:
        is_running = proc.poll() is None
    except OSError:
        is_running = False

    # PM #5485: interrupting a dispatch must clear the CLI family too — a
    # grandchild surviving Ctrl-C keeps the pipe (and the round) alive.
    # Guarded by `is_running` so a reaped pid cannot be recycled underneath us.
    if is_running:
        terminate_process_tree(proc, grace_sec=DEFAULT_TERMINATE_GRACE_SEC)
    with contextlib.suppress(OSError):
        proc.wait()
    status = "terminated" if is_running else "already exited"
    _log(f"Interrupted by SIGINT; subprocess {status} ({context})")


_PERMANENT_DISPATCH_PATTERNS: tuple[str, ...] = (
    "not found",
    "authentication",
    "unauthorized",
    "invalid api key",
    "permission denied",
)


def _is_permanent_dispatch_error(stderr: str) -> bool:
    lowered = stderr.lower()
    return any(pattern in lowered for pattern in _PERMANENT_DISPATCH_PATTERNS)


def _is_invalid_resume_session_error(text: str) -> bool:
    lowered = text.lower()
    if "session" not in lowered and "thread" not in lowered:
        return False
    return any(
        token in lowered
        for token in (
            "invalid",
            "not found",
            "no rollout found",
            "unknown",
            "expired",
            "does not exist",
            "no such",
        )
    )


def _is_meaningful_dispatch_summary(role: str, summary: str) -> bool:
    prefixes = (
        f"[{role}] Running:",
        f"[{role}] Editing:",
        f"[{role}] Writing:",
        f"[{role}] Reading:",
        f"[{role}] Searching:",
        f"[{role}] Fetching:",
        f"[{role}] Message:",
        f"[{role}] Tool:",
    )
    return summary.startswith(prefixes)


def _extract_dispatch_work_signal(role: str, backend: str, line: str) -> dict[str, object] | None:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None

    backend_key = backend.strip().lower()
    if backend_key == BACKEND_CODEX:
        if payload.get("type") != "item.started":
            return None
        item = payload.get("item")
        if not isinstance(item, dict):
            return None
        item_type = str(item.get("type", "")).strip()
        if item_type not in {"command_execution", "file_change"}:
            return None
        signal: dict[str, object] = {"signal": "item.started", "item_type": item_type}
        if item_type == "command_execution":
            command = _extract_command_summary(item)
            if command:
                signal["summary"] = f"[{role}] Running: {_truncate_summary_text(_strip_powershell_wrapper(command))}"
        elif item_type == "file_change":
            paths = _shorten_paths(_extract_file_paths(item))
            if paths:
                signal["summary"] = f"[{role}] Editing: {_summarize_paths(paths)}"
        return signal

    if backend_key == BACKEND_CLAUDE:
        if payload.get("type") != "assistant":
            return None
        message = payload.get("message")
        if not isinstance(message, dict):
            return None
        for block in message.get("content", []):
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            tool_name = str(block.get("name", "")).strip()
            summary = _tool_action_summary(role, tool_name, block.get("input"))
            signal = {"signal": "assistant.tool_use"}
            if tool_name:
                signal["tool_name"] = tool_name
            if summary:
                signal["summary"] = summary
            return signal
        return None

    if backend_key == BACKEND_OPENCODE:
        if payload.get("type") != "tool_use":
            return None
        part = payload.get("part")
        if not isinstance(part, dict):
            return None
        state = part.get("state")
        if not isinstance(state, dict) or state.get("status") == "error":
            return None
        tool_name = str(part.get("tool", "")).strip()
        summary = _tool_action_summary(role, tool_name, state.get("input"))
        signal = {"signal": "tool_use"}
        if tool_name:
            signal["tool_name"] = tool_name
        if summary:
            signal["summary"] = summary
        return signal

    return None


def _segment_ms(start_ms: int | None, end_ms: int | None) -> int | None:
    if start_ms is None or end_ms is None:
        return None
    return max(0, end_ms - start_ms)


def _run_auto_dispatch(
    role: str,
    backend: str,
    prompt: str,
    timeout_sec: int,
    *,
    verbose: bool = False,
    dispatch_retries: int = DEFAULT_DISPATCH_RETRIES,
    dispatch_retry_base_sec: int = DEFAULT_DISPATCH_RETRY_BASE_SEC,
    heartbeat_enabled: bool = False,
    heartbeat_ttl_sec: int = DEFAULT_HEARTBEAT_TTL_SEC,
    task_id: str | None = None,
    round_num: int | None = None,
    lane_id: str | None = None,
    resume_session_id: str | None = None,
    dispatch_started_at: float | None = None,
    session_deadline_at: float | None = None,
    telemetry: dict[str, object] | None = None,
    cwd: Path | None = None,
    task_mode: str | None = None,
    paths: LoopPaths | None = None,
) -> str | None:
    parse_event_fn = _require_registered_parse_event(backend)
    retry_count = max(0, int(dispatch_retries))
    retry_base_sec = max(1, int(dispatch_retry_base_sec))
    max_attempts = retry_count + 1
    active_resume_session_id = SessionManager.normalize_session_id(resume_session_id)
    dispatch_anchor_perf: float | None = None
    first_stdout_ms: int | None = None
    first_work_action_ms: int | None = None
    first_meaningful_summary_ms: int | None = None
    subphase_ms: dict[DispatchActionCategory, int] = {
        "read": 0,
        "search": 0,
        "edit": 0,
        "test": 0,
        "unknown": 0,
    }
    subphase_counts: dict[DispatchActionCategory, int] = {
        "read": 0,
        "search": 0,
        "edit": 0,
        "test": 0,
        "unknown": 0,
    }
    active_subphase: DispatchActionCategory | None = None
    active_subphase_started_ms: int | None = None
    _log(f"Auto-dispatch start: role={role} backend={backend} retries={retry_count} retry_base_sec={retry_base_sec}")
    if heartbeat_enabled:
        _start_auto_dispatch_heartbeat(
            role,
            heartbeat_ttl_sec=heartbeat_ttl_sec,
            task_id=task_id,
            round_num=round_num,
        )
    attempt = 0
    try:
        while attempt < max_attempts:
            attempt += 1
            current_attempt = attempt
            current_max_attempts = max_attempts
            # Publish the routing context for this attempt. The dsh builder
            # reads it to pick the `--patch` overlay; the other three backends
            # ignore it. Set per attempt (not once per dispatch) so the
            # fallback overlay can take over on the last retry.
            _DISPATCH_ROLE.set(role)
            _DISPATCH_ATTEMPT.set(attempt)
            # Same lifetime as role/attempt. Published per attempt so a later
            # retry that re-resolved the loop dir (a resumed round) is not stuck
            # on the first attempt's value.
            try:
                _DISPATCH_LOOP_DIR.set(str(_resolve_paths().dir.resolve()))
            except Exception:  # noqa: BLE001 — never fail a dispatch over this
                _DISPATCH_LOOP_DIR.set(None)
            # PM #3263 W-4: session wallclock budget checkpoint before every
            # attempt. Exhausted -> fail fast without spawning a subprocess,
            # reusing the existing DispatchTimeoutError chain.
            if session_deadline_at is not None:
                session_attempt_budget = _session_budget_fields(deadline_at=session_deadline_at)
                if session_attempt_budget["session_timed_out"]:
                    _feed_event(
                        FEED_SESSION_TIMEOUT,
                        level="error",
                        data=_feed_data(
                            task_id=task_id,
                            round_num=round_num,
                            role=role,
                            lane_id=lane_id,
                            backend=backend,
                            attempt=attempt,
                            max_attempts=max_attempts,
                            timeout_class="session",
                            **session_attempt_budget,
                        ),
                        paths=paths,
                    )
                    raise DispatchTimeoutError(
                        f"{role} dispatch skipped: session wallclock budget exhausted "
                        f"before attempt {attempt}/{max_attempts} (no subprocess spawned)."
                    )
            attempt_budget_before = _retry_budget_fields(
                attempt=current_attempt,
                max_attempts=current_max_attempts,
                phase="before_attempt",
            )

            def _elapsed_ms_now() -> int:
                nonlocal dispatch_anchor_perf
                now = time.perf_counter()
                if dispatch_anchor_perf is None:
                    dispatch_anchor_perf = now
                return max(0, int((now - dispatch_anchor_perf) * 1000))

            def _on_summary(
                summary: str,
                *,
                _attempt: int = current_attempt,
                _max_attempts: int = current_max_attempts,
            ) -> None:
                nonlocal first_meaningful_summary_ms
                if first_meaningful_summary_ms is not None:
                    return
                if not _is_meaningful_dispatch_summary(role, summary):
                    return
                first_meaningful_summary_ms = _elapsed_ms_now()
                _feed_event(
                    FEED_DISPATCH_FIRST_ACTION,
                    data=_feed_data(
                        task_id=task_id,
                        round_num=round_num,
                        role=role,
                        lane_id=lane_id,
                        backend=backend,
                        attempt=_attempt,
                        max_attempts=_max_attempts,
                        latency_ms=first_meaningful_summary_ms,
                        signal_type="summary_signal",
                        summary=summary,
                    ),
                )

            def _on_stdout_line(
                raw_line: str,
                *,
                _attempt: int = current_attempt,
                _max_attempts: int = current_max_attempts,
            ) -> None:
                nonlocal first_stdout_ms
                nonlocal first_work_action_ms
                nonlocal active_subphase
                nonlocal active_subphase_started_ms

                if first_stdout_ms is None:
                    first_stdout_ms = _elapsed_ms_now()
                    _feed_event(
                        FEED_DISPATCH_FIRST_STDOUT,
                        data=_feed_data(
                            task_id=task_id,
                            round_num=round_num,
                            role=role,
                            lane_id=lane_id,
                            backend=backend,
                            attempt=_attempt,
                            max_attempts=_max_attempts,
                            latency_ms=first_stdout_ms,
                        ),
                    )
                line = raw_line.rstrip("\r\n")
                action = _classify_dispatch_action(backend, line)
                if action is not None:
                    category_raw = action.get("category")
                    if isinstance(category_raw, str) and category_raw in _DISPATCH_SUBPHASE_NAMES:
                        category = cast(DispatchActionCategory, category_raw)
                        action_ms = _elapsed_ms_now()
                        if active_subphase is not None and active_subphase_started_ms is not None:
                            subphase_ms[active_subphase] += max(0, action_ms - active_subphase_started_ms)
                        active_subphase = category
                        active_subphase_started_ms = action_ms
                        subphase_counts[category] += 1
                if first_work_action_ms is not None:
                    return
                signal_data = _extract_dispatch_work_signal(role, backend, line)
                if signal_data is None:
                    return
                first_work_action_ms = _elapsed_ms_now()
                payload = _feed_data(
                    task_id=task_id,
                    round_num=round_num,
                    role=role,
                    lane_id=lane_id,
                    backend=backend,
                    attempt=_attempt,
                    max_attempts=_max_attempts,
                    latency_ms=first_work_action_ms,
                )
                payload.update(signal_data)
                if action is not None:
                    action_category = action.get("category")
                    if isinstance(action_category, str) and action_category in _DISPATCH_SUBPHASE_NAMES:
                        payload["action_category"] = action_category
                _feed_event(
                    FEED_DISPATCH_FIRST_WORK_ACTION,
                    data=payload,
                )

            run_fn = _require_registered_backend(backend)[3]
            # PM #3371: usage payload captured from the dsh SDK events, then
            # merged into dispatch_complete/fail via _report_dispatch_result.
            dsh_usage_payload: dict[str, object] = {}
            # L0 (2026-11-16): the dsh SDK is optional. When it is absent, fall
            # back to the `dsh` CLI so the round runs on the real profile instead
            # of failing every attempt with "deepseek-harness-sdk not installed".
            sdk_path_active = run_fn is not None and (
                backend.strip().lower() != BACKEND_DSH or _dsh_sdk_available()
            )
            if run_fn is not None and not sdk_path_active:
                _log(
                    f"dsh SDK (deepseek_harness) not importable; falling back to the "
                    f"dsh CLI (--profile {DEFAULT_DSH_CLI_PROFILE}) for role={role}",
                    paths,
                )
            if sdk_path_active:
                # PM #2665: in-process dispatch (dsh SDK). Bypasses
                # _agent_command/Popen/_collect_streamed_process_output and
                # reuses the shared result handling below. cmd is synthetic —
                # _report_dispatch_result only consumes it for the log line.
                cmd = ["<dsh>", "run"]
                if dispatch_anchor_perf is None:
                    dispatch_anchor_perf = time.perf_counter()
                _feed_event(
                    FEED_DISPATCH_START,
                    data=_feed_data(
                        task_id=task_id,
                        round_num=round_num,
                        role=role,
                        lane_id=lane_id,
                        mode=DISPATCH_BACKEND_NATIVE,
                        backend=backend,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        timeout_sec=timeout_sec,
                        resume_requested=active_resume_session_id is not None,
                        prompt_chars=len(prompt),
                        **attempt_budget_before,
                    ),
                )
                actual_cwd = Path(cwd) if cwd is not None else ROOT
                stdout, stderr, returncode, timed_out, dsh_sid = run_fn(
                    prompt,
                    role=role,
                    timeout_sec=timeout_sec,
                    resume_session_id=active_resume_session_id,
                    summary_callback=_on_summary,
                    actual_cwd=actual_cwd,
                    usage_callback=lambda payload, holder=dsh_usage_payload: holder.update(payload),
                )
                cmd_sid = dsh_sid or active_resume_session_id
                # Note: active_resume_session_id is intentionally NOT updated
                # from dsh_sid here. The subprocess path has the same
                # semantics — the resume session is only invalidated
                # (set to None) on resume errors, never re-derived between
                # attempts. Aligning dsh with the three subprocess backends
                # keeps attempt-to-attempt resume behaviour symmetric.
            else:
                if active_resume_session_id is None:
                    cmd, cmd_sid, stdin_text = _agent_command(backend, prompt)
                else:
                    cmd, cmd_sid, stdin_text = _agent_command(
                        backend,
                        prompt,
                        resume_session_id=active_resume_session_id,
                    )
                if cwd is not None and backend.strip().lower() == BACKEND_CODEX:
                    cmd = _codex_command_with_repo_root(cmd, repo_root=cwd)
                if dispatch_anchor_perf is None:
                    dispatch_anchor_perf = time.perf_counter()
                _feed_event(
                    FEED_DISPATCH_START,
                    data=_feed_data(
                        task_id=task_id,
                        round_num=round_num,
                        role=role,
                        lane_id=lane_id,
                        mode=DISPATCH_BACKEND_NATIVE,
                        backend=backend,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        timeout_sec=timeout_sec,
                        resume_requested=active_resume_session_id is not None,
                        prompt_chars=len(prompt),
                        **attempt_budget_before,
                    ),
                )
                proc_env = os.environ.copy()
                actual_cwd = Path(cwd) if cwd is not None else ROOT
                if backend.strip().lower() == BACKEND_DSH:
                    _assert_dsh_env_layer(actual_cwd, role=role)
                # Do not export GIT_DIR/GIT_WORK_TREE to dispatched agents.  A
                # linked worktree's .git file is already resolved by git when
                # the child runs with cwd=actual_cwd; exporting GIT_DIR leaks
                # the parent repo's metadata path into test subprocesses, where
                # an unrelated `git init` can write core.worktree back into the
                # main checkout (.git/config) and redirect all later git calls
                # (T-6640).  Scrub inherited values too: the child's cwd is the
                # authoritative repo location.
                proc_env.pop("GIT_DIR", None)
                proc_env.pop("GIT_WORK_TREE", None)
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(actual_cwd),
                    env=proc_env,
                    stdin=(subprocess.PIPE if stdin_text is not None else None),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    # PM #5485: dispatched CLI leads its own tree so the
                    # terminal path can reap the whole family at once.
                    **popen_tree_kwargs(),
                )
                # T-4479: remember the family so a later terminal transition can
                # reap it even after this Popen has been reaped. ``proc.pid`` is
                # the session/group leader id (popen_tree_kwargs), which stays
                # usable as a pgid after the leader itself is gone. Fake process
                # doubles in tests have no pid -> no registration (no-op).
                _register_active_family(role, getattr(proc, "pid", None))
                try:
                    stdout, stderr, returncode, timed_out = _collect_streamed_process_output(
                        proc,
                        role=role,
                        backend=backend,
                        parse_event_fn=parse_event_fn,
                        stdin_text=stdin_text,
                        timeout_sec=timeout_sec,
                        verbose=verbose,
                        summary_callback=_on_summary,
                        stdout_line_callback=_on_stdout_line,
                    )
                    if (
                        returncode != 0
                        and not timed_out
                        and backend.strip().lower() == BACKEND_DSH
                        and "--json" in cmd
                        and _is_dsh_unknown_json_option_error(stderr, stdout)
                    ):
                        fallback_cmd = [token for token in cmd if token != "--json"]
                        _log(
                            f"dsh CLI does not support --json (legacy build); "
                            f"retrying role={role} without --json"
                        )
                        _unregister_active_family(role)
                        cmd = fallback_cmd
                        proc = subprocess.Popen(
                            cmd,
                            cwd=str(actual_cwd),
                            env=proc_env,
                            stdin=(subprocess.PIPE if stdin_text is not None else None),
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            encoding="utf-8",
                            **popen_tree_kwargs(),
                        )
                        _register_active_family(role, getattr(proc, "pid", None))
                        stdout, stderr, returncode, timed_out = _collect_streamed_process_output(
                            proc,
                            role=role,
                            backend=backend,
                            parse_event_fn=parse_event_fn,
                            stdin_text=stdin_text,
                            timeout_sec=timeout_sec,
                            verbose=verbose,
                            summary_callback=_on_summary,
                            stdout_line_callback=_on_stdout_line,
                        )
                except KeyboardInterrupt:
                    _terminate_subprocess_on_interrupt(
                        proc,
                        context=f"auto-dispatch role={role} backend={backend} attempt={attempt}",
                    )
                    _report_dispatch_result(
                        role=role,
                        backend=backend,
                        cmd=cmd,
                        result=_completed_proc(
                            cmd,
                            proc.returncode,
                            "",
                            "",
                            default_returncode=130,
                        ),
                        attempt=attempt,
                        max_attempts=max_attempts,
                        session_id=cmd_sid,
                        interrupted=True,
                        task_id=task_id,
                        round_num=round_num,
                        lane_id=lane_id,
                        task_mode=task_mode,
                        paths=paths,
                    )
                    raise
                finally:
                    # T-4479: the family is only "active" while an attempt is
                    # in flight. The terminal reaper reads this registry, so a
                    # completed attempt must not leave a stale pgid behind.
                    _unregister_active_family(role)
                if backend.strip().lower() == BACKEND_DSH:
                    dsh_usage_payload.update(_extract_dsh_cli_usage_payload(stdout))
            # PM #3371: cost/token runtime fields for in-process (dsh)
            # dispatch and the dsh CLI route. Other subprocess backends pass
            # None (zero change).
            report_runtime_fields: dict[str, object] | None = None
            if sdk_path_active or backend.strip().lower() == BACKEND_DSH:
                report_runtime_fields = {
                    key: value
                    for key, value in _runtime_cost_and_token_fields(dsh_usage_payload, backend=backend).items()
                }
            if first_meaningful_summary_ms is None:
                _feed_event(
                    FEED_DISPATCH_FIRST_ACTION,
                    level="warning",
                    data=_feed_data(
                        task_id=task_id,
                        round_num=round_num,
                        role=role,
                        lane_id=lane_id,
                        backend=backend,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        latency_ms=None,
                        signal_type="summary_signal",
                        status="not_observed",
                    ),
                )
            if timed_out:
                result = _completed_proc(
                    cmd,
                    returncode,
                    stdout,
                    stderr,
                    default_returncode=-9,
                )
                _report_dispatch_result(
                    role=role,
                    backend=backend,
                    cmd=cmd,
                    result=result,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    session_id=cmd_sid,
                    timeout_sec=timeout_sec,
                    timeout_class="dispatch",
                    task_id=task_id,
                    round_num=round_num,
                    lane_id=lane_id,
                    task_mode=task_mode,
                    paths=paths,
                    runtime_fields=report_runtime_fields,
                )
                raise DispatchTimeoutError(
                    f"{role} dispatch timeout after {timeout_sec}s (backend={backend})."
                    + _dispatch_failure_hint(
                        backend=backend,
                        stderr=stderr or "",
                        timeout=True,
                        timeout_sec=timeout_sec,
                    )
                )
            result = _completed_proc(
                cmd,
                returncode,
                stdout,
                stderr,
            )

            session_id = cmd_sid
            if backend == BACKEND_CODEX:
                parsed = _extract_codex_thread_id(result.stdout or "")
                if parsed:
                    session_id = parsed
            elif backend == BACKEND_OPENCODE:
                parsed = _extract_opencode_session_id(result.stdout or "")
                if parsed:
                    session_id = parsed
            elif backend == BACKEND_DSH:
                # The headless app cannot be handed a session id up front (it
                # only adopts ids it has already persisted), so the id is read
                # back from this round's NDJSON and stored for the next one.
                parsed = _extract_dsh_session_id(result.stdout or "")
                if parsed:
                    session_id = parsed
            _report_dispatch_result(
                role=role,
                backend=backend,
                cmd=cmd,
                result=result,
                attempt=attempt,
                max_attempts=max_attempts,
                session_id=session_id,
                stdout_len=len(result.stdout or ""),
                task_id=task_id,
                round_num=round_num,
                lane_id=lane_id,
                task_mode=task_mode,
                paths=paths,
                runtime_fields=report_runtime_fields,
            )

            if result.returncode == 0:
                if first_stdout_ms is None:
                    _feed_event(
                        FEED_DISPATCH_FIRST_STDOUT,
                        level="warning",
                        data=_feed_data(
                            task_id=task_id,
                            round_num=round_num,
                            role=role,
                            lane_id=lane_id,
                            backend=backend,
                            attempt=attempt,
                            max_attempts=max_attempts,
                            latency_ms=None,
                            status="not_observed",
                        ),
                    )
                if first_work_action_ms is None:
                    _feed_event(
                        FEED_DISPATCH_FIRST_WORK_ACTION,
                        level="warning",
                        data=_feed_data(
                            task_id=task_id,
                            round_num=round_num,
                            role=role,
                            lane_id=lane_id,
                            backend=backend,
                            attempt=attempt,
                            max_attempts=max_attempts,
                            latency_ms=None,
                            status="not_observed",
                        ),
                    )
                if telemetry is not None:
                    telemetry["first_stdout_ms"] = first_stdout_ms
                    telemetry["first_work_action_ms"] = first_work_action_ms
                    telemetry["first_meaningful_action_ms"] = first_meaningful_summary_ms
                    telemetry["dispatch_started_at"] = dispatch_started_at
                    telemetry["subphase_ms"] = dict(subphase_ms)
                    telemetry["subphase_counts"] = dict(subphase_counts)
                    telemetry["active_subphase"] = active_subphase
                    telemetry["active_subphase_started_ms"] = active_subphase_started_ms
                _log(f"Auto-dispatch done: role={role} backend={backend} attempts={attempt}")
                return session_id

            stdout_text = (result.stdout or "").strip()
            stderr_text = (result.stderr or "").strip()
            if active_resume_session_id and (
                _is_invalid_resume_session_error(stderr_text) or _is_invalid_resume_session_error(stdout_text)
            ):
                budget_after_attempt = _retry_budget_fields(
                    attempt=attempt,
                    max_attempts=max_attempts,
                    phase="after_attempt",
                )
                _log(
                    f"{role} resume session is invalid for backend={backend}; "
                    "falling back to a new session. "
                    f"retry_budget_consumed={budget_after_attempt['retry_budget_consumed']}/"
                    f"{budget_after_attempt['retry_budget_total']} "
                    f"retry_budget_remaining={budget_after_attempt['retry_budget_remaining']}"
                )
                _feed_event(
                    FEED_DISPATCH_RESUME,
                    level="warning",
                    data=_feed_data(
                        task_id=task_id,
                        round_num=round_num,
                        role=role,
                        lane_id=lane_id,
                        backend=backend,
                        status="fallback_invalid_resume",
                        attempt=attempt,
                        max_attempts=max_attempts,
                        session_id=active_resume_session_id,
                        **budget_after_attempt,
                    ),
                )
                active_resume_session_id = None
                if budget_after_attempt["retry_budget_remaining"] <= 0:
                    raise RuntimeError(
                        f"{role} dispatch failed (backend={backend}, rc={result.returncode}) "
                        f"after {attempt} attempts: {stderr_text}"
                        + _dispatch_failure_hint(
                            backend=backend,
                            stderr=stderr_text,
                            timeout_sec=timeout_sec,
                        )
                    )
                continue
            if _is_permanent_dispatch_error(stderr_text):
                raise PermanentDispatchError(
                    f"{role} dispatch failed with permanent error (backend={backend}, rc={result.returncode}): "
                    f"{stderr_text} — permanent error, not retrying."
                    + _dispatch_failure_hint(
                        backend=backend,
                        stderr=stderr_text,
                        timeout_sec=timeout_sec,
                    )
                )
            if attempt >= max_attempts:
                raise RuntimeError(
                    f"{role} dispatch failed (backend={backend}, rc={result.returncode}) "
                    f"after {attempt} attempts: {stderr_text}"
                    + _dispatch_failure_hint(
                        backend=backend,
                        stderr=stderr_text,
                        timeout_sec=timeout_sec,
                    )
                )
            retry_delay = min(MAX_DISPATCH_RETRY_DELAY_SEC, retry_base_sec * (2 ** (attempt - 1)))
            budget_after_attempt = _retry_budget_fields(
                attempt=attempt,
                max_attempts=max_attempts,
                phase="after_attempt",
            )
            _log(
                f"{role} dispatch failed (backend={backend}, rc={result.returncode}) on attempt "
                f"{attempt}/{max_attempts}; retrying in {retry_delay}s "
                f"(retry_budget_remaining={budget_after_attempt['retry_budget_remaining']})"
            )
            time.sleep(retry_delay)
    finally:
        if heartbeat_enabled:
            _stop_auto_dispatch_heartbeat(role)


def _synthesize_partial_work_report(
    *,
    role: str,
    artifact_path: Path,
    task_id: str,
    round_num: int,
    run_id: str | None = None,
    cwd: Path | None = None,
    paths: LoopPaths | None = None,
) -> dict:
    git_cwd = Path(cwd) if cwd is not None else ROOT
    try:
        head_sha = _git_at(git_cwd, "rev-parse", "HEAD").strip()
    except Exception:
        head_sha = "unknown"
    try:
        diff_output = _git_at(git_cwd, "diff", "--name-only")
        files_changed = [line.strip() for line in diff_output.splitlines() if line.strip()]
    except Exception:
        files_changed = []
    notes = "partial report synthesized; no tool activity captured"
    log_path = _dispatch_log_path(role, paths)
    tail_text = ""
    if log_path.exists():
        try:
            tail_text = log_path.read_text(encoding="utf-8", errors="replace")[-8000:]
        except OSError:
            tail_text = ""
    if tail_text:
        tool_lines = [line.strip() for line in tail_text.splitlines() if "tool_use" in line]
        if tool_lines:
            summaries = [line[:240] for line in tool_lines[-5:]]
            notes = (
                "partial report synthesized: dispatch succeeded but work_report.json missing. "
                "Last tool activity:\n" + "\n".join(summaries)
            )
    data: dict[str, object] = {
        "task_id": task_id,
        "round": round_num,
        "head_sha": head_sha,
        "files_changed": files_changed,
        "status": "partial",
        "notes": notes,
    }
    if run_id is not None:
        data["run_id"] = run_id
    artifact_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _log(f"{role} synthesized partial {artifact_path.name} (dispatch succeeded but report missing)")
    return data


def _require_dispatch_artifact(
    role: str,
    path: Path,
    task_id: str,
    round_num: int,
    timeout_sec: int = DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
    run_id: str | None = None,
) -> dict:
    data = _wait_for_file(
        path=path,
        description=f"{role} post-dispatch artifact check",
        timeout_sec=timeout_sec,
        expected_task_id=task_id,
        expected_round=round_num,
        expected_run_id=run_id,
        show_manual_hint=False,
    )
    if data is None:
        raise RuntimeError(
            f"{role} dispatch returned success but {path.name} was not produced "
            f"for task_id={task_id} round={round_num} within {timeout_sec}s"
        )
    return data


def _dispatch_with_artifact_fallback(
    *,
    role: str,
    dispatch_call,
    artifact_path: Path,
    task_id: str,
    round_num: int,
    timeout_sec: int = DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC,
    run_id: str | None = None,
    synthesize_on_missing: bool = False,
    synthesize_cwd: Path | None = None,
) -> dict:
    expected_run_id = run_id if run_id is not None else _current_feed_run_id()
    try:
        dispatch_call()
    except DispatchTimeoutError as e:
        _log(f"{role} dispatch timed out; waiting {_DISPATCH_RETRY_WAIT_SEC}s then retrying")
        time.sleep(_DISPATCH_RETRY_WAIT_SEC)
        try:
            dispatch_call()
            _log(f"{role} dispatch retry succeeded")
        except DispatchTimeoutError:
            data = _wait_for_file(
                path=artifact_path,
                description=f"{role} post-timeout artifact check",
                timeout_sec=timeout_sec,
                expected_task_id=task_id,
                expected_round=round_num,
                expected_run_id=expected_run_id,
                show_manual_hint=False,
            )
            if data is not None:
                _log(f"{role} dispatch timed out but {artifact_path.name} is present; continuing")
                return data
            raise RuntimeError(str(e)) from e
    if artifact_path.exists():
        data = _read_json_if_exists(artifact_path)
        if isinstance(data, dict):
            artifact_label = f"{artifact_path.name} direct dispatch artifact"
            try:
                _enforce_artifact_identity(
                    data,
                    artifact_label=artifact_label,
                    expected_task_id=task_id,
                    expected_round=round_num,
                    expected_run_id=expected_run_id,
                )
            except ValidationError as e:
                _log(f"{role} ignoring direct artifact with mismatched identity: {e}")
            else:
                _log(f"{role} dispatch produced {artifact_path.name} directly; validating via wait contract")
    try:
        return _require_dispatch_artifact(
            role=role,
            path=artifact_path,
            task_id=task_id,
            round_num=round_num,
            timeout_sec=timeout_sec,
            run_id=expected_run_id,
        )
    except RuntimeError:
        if not synthesize_on_missing:
            raise
        _log(
            f"{role} dispatch succeeded but {artifact_path.name} is missing; "
            "synthesizing partial work report to preserve finished work"
        )
        return _synthesize_partial_work_report(
            role=role,
            artifact_path=artifact_path,
            task_id=task_id,
            round_num=round_num,
            run_id=expected_run_id,
            cwd=synthesize_cwd,
            paths=None,
        )


def _read_text_optional(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _as_prompt_list(items: object) -> str:
    if not isinstance(items, list) or not items:
        return "- <none>"
    return "\n".join(f"- {item}" for item in items)


def _strip_list_prefix(line: str) -> str:
    stripped = line.strip()
    if stripped.startswith("- "):
        return stripped[2:].strip()
    if stripped.startswith("* "):
        return stripped[2:].strip()
    return stripped


def _source_version_from_file(path: Path) -> str:
    try:
        digest = hashlib.sha1(path.read_bytes()).hexdigest()
        return digest[:8]
    except OSError:
        try:
            fallback = str(path.stat().st_mtime_ns)
        except OSError:
            fallback = str(time.time_ns())
        return hashlib.sha1(fallback.encode("utf-8")).hexdigest()[:8]


def _load_markdown_knowledge_entries(path: Path, *, field_name: str) -> list[dict[str, str]]:
    text = _read_text_optional(path)
    if not text:
        return []
    source_version = _source_version_from_file(path)
    entries: list[dict[str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("<!--"):
            continue
        normalized = _strip_list_prefix(line)
        if normalized:
            entries.append({field_name: normalized, "source_version": source_version})
    return entries


def _load_project_facts(paths: LoopPaths | None = None) -> list[dict[str, str]]:
    resolved_paths = _resolve_paths(paths)
    return _load_markdown_knowledge_entries(resolved_paths.project_facts, field_name="fact")


def _load_pitfalls(paths: LoopPaths | None = None) -> list[dict[str, str]]:
    resolved_paths = _resolve_paths(paths)
    return _load_markdown_knowledge_entries(resolved_paths.pitfalls, field_name="pitfall")


def _read_markdown_knowledge_lines(path: Path) -> list[str]:
    entries = _load_markdown_knowledge_entries(path, field_name="text")
    return [entry["text"] for entry in entries]


def _knowledge_index_rows(
    *,
    project_fact_entries: list[dict[str, str]],
    pitfall_entries: list[dict[str, str]],
    pattern_entries: list[dict],
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    entry_id = 1
    for ordinal, entry in enumerate(project_fact_entries, start=1):
        text = str(entry.get("fact", "")).strip()
        if not text:
            continue
        rows.append(
            {
                "id": entry_id,
                "entry_type": "fact",
                "text": text,
                "category": "facts",
                "confidence": 0.0,
                "last_verified": "",
                "source_version": str(entry.get("source_version", "")).strip(),
                "ordinal": ordinal,
            }
        )
        entry_id += 1
    for ordinal, entry in enumerate(pitfall_entries, start=1):
        text = str(entry.get("pitfall", "")).strip()
        if not text:
            continue
        rows.append(
            {
                "id": entry_id,
                "entry_type": "pitfall",
                "text": text,
                "category": "pitfalls",
                "confidence": 0.0,
                "last_verified": "",
                "source_version": str(entry.get("source_version", "")).strip(),
                "ordinal": ordinal,
            }
        )
        entry_id += 1
    for ordinal, entry in enumerate(pattern_entries, start=1):
        text = str(entry.get("pattern", "")).strip()
        if not text:
            continue
        rows.append(
            {
                "id": entry_id,
                "entry_type": "pattern",
                "text": text,
                "category": str(entry.get("category", "")).strip(),
                "confidence": _coerce_confidence(entry.get("confidence"), default=0.0),
                "last_verified": str(entry.get("last_verified", "")).strip(),
                "source_version": str(entry.get("source_version", "")).strip(),
                "ordinal": ordinal,
            }
        )
        entry_id += 1
    return rows


def _knowledge_rows_version(rows: list[dict[str, object]]) -> str:
    payload = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _knowledge_table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _knowledge_meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM knowledge_meta WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    return str(row["value"])


def _knowledge_meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO knowledge_meta (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )


def _knowledge_db_cache_key(paths: LoopPaths | None = None) -> str:
    db_path = _resolve_paths(paths).knowledge_db
    try:
        return str(db_path.resolve())
    except OSError:
        return str(db_path)


def _set_knowledge_fts_cache(fts_available: bool, paths: LoopPaths | None = None) -> None:
    _KNOWLEDGE_FTS_AVAILABLE_BY_PATH[_knowledge_db_cache_key(paths)] = bool(fts_available)


def _get_knowledge_fts_cache(paths: LoopPaths | None = None) -> bool | None:
    return _KNOWLEDGE_FTS_AVAILABLE_BY_PATH.get(_knowledge_db_cache_key(paths))


def _connect_knowledge_db(paths: LoopPaths | None = None) -> sqlite3.Connection:
    db_path = _resolve_paths(paths).knowledge_db
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _ensure_knowledge_fts_table(conn: sqlite3.Connection, *, recreate: bool) -> bool:
    if recreate:
        conn.execute("DROP TABLE IF EXISTS knowledge_entries_fts")
    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_entries_fts
            USING fts5(text, category, tokenize='unicode61')
            """
        )
        return True
    except sqlite3.OperationalError:
        conn.execute("DROP TABLE IF EXISTS knowledge_entries_fts")
        return False


def _ensure_knowledge_index_schema(conn: sqlite3.Connection) -> bool:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    recreate = _knowledge_meta_get(conn, "schema_version") != str(_KNOWLEDGE_SQLITE_SCHEMA_VERSION)
    if recreate:
        conn.execute("DROP TABLE IF EXISTS knowledge_entries")
        conn.execute("DROP TABLE IF EXISTS knowledge_entries_fts")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge_entries (
            id INTEGER PRIMARY KEY,
            entry_type TEXT NOT NULL,
            text TEXT NOT NULL,
            category TEXT NOT NULL,
            confidence REAL NOT NULL DEFAULT 0,
            last_verified TEXT NOT NULL DEFAULT '',
            source_version TEXT NOT NULL DEFAULT '',
            ordinal INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_knowledge_entries_type_ordinal
        ON knowledge_entries(entry_type, ordinal)
        """
    )
    fts_available = _ensure_knowledge_fts_table(conn, recreate=recreate)
    _knowledge_meta_set(conn, "schema_version", str(_KNOWLEDGE_SQLITE_SCHEMA_VERSION))
    _knowledge_meta_set(conn, "fts_available", "1" if fts_available else "0")
    _set_knowledge_fts_cache(fts_available)
    return fts_available


def _sync_knowledge_sqlite_index(
    *,
    project_fact_entries: list[dict[str, str]],
    pitfall_entries: list[dict[str, str]],
    pattern_entries: list[dict],
) -> dict[str, object]:
    pruned_total = 0
    for _, path, _ in _knowledge_default_specs():
        if path.exists():
            removed, _ = _prune_jsonl_by_source_version(path, _KNOWLEDGE_STALE_PRUNE_DAYS)
            pruned_total += removed
    if pruned_total > 0:
        _feed_event(
            FEED_LOG,
            level="debug",
            data=_feed_data(
                role="orchestrator",
                message=(
                    f"Knowledge auto-prune: removed {pruned_total} entries older than "
                    f"{_KNOWLEDGE_STALE_PRUNE_DAYS} days"
                ),
            ),
        )

    deduped_facts, facts_dupes = _dedupe_text_knowledge_entries(
        project_fact_entries,
        text_field="fact",
        default_category="facts",
    )
    deduped_pitfalls, pitfalls_dupes = _dedupe_text_knowledge_entries(
        pitfall_entries,
        text_field="pitfall",
        default_category="pitfalls",
    )
    deduped_patterns, patterns_dupes = _dedupe_pattern_entries(pattern_entries)
    dedup_total = facts_dupes + pitfalls_dupes + patterns_dupes

    rows = _knowledge_index_rows(
        project_fact_entries=deduped_facts,
        pitfall_entries=deduped_pitfalls,
        pattern_entries=deduped_patterns,
    )
    rows_version = _knowledge_rows_version(rows)
    conn = _connect_knowledge_db()
    try:
        with conn:
            fts_available = _ensure_knowledge_index_schema(conn)
            current_version = _knowledge_meta_get(conn, "dataset_version")
            current_count_raw = _knowledge_meta_get(conn, "row_count")
            current_count = int(current_count_raw) if isinstance(current_count_raw, str) and current_count_raw else -1
            if current_version == rows_version and current_count == len(rows):
                return {
                    "ready": True,
                    "fts_available": fts_available,
                    "row_count": len(rows),
                    "updated": False,
                    "pruned": pruned_total,
                    "deduped": dedup_total,
                }

            conn.execute("DELETE FROM knowledge_entries")
            if _knowledge_table_exists(conn, "knowledge_entries_fts"):
                conn.execute("DELETE FROM knowledge_entries_fts")
            if rows:
                conn.executemany(
                    """
                    INSERT INTO knowledge_entries (
                        id,
                        entry_type,
                        text,
                        category,
                        confidence,
                        last_verified,
                        source_version,
                        ordinal
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            int(row["id"]),
                            str(row["entry_type"]),
                            str(row["text"]),
                            str(row["category"]),
                            float(row["confidence"]),
                            str(row["last_verified"]),
                            str(row["source_version"]),
                            int(row["ordinal"]),
                        )
                        for row in rows
                    ],
                )
                if fts_available:
                    conn.executemany(
                        """
                        INSERT INTO knowledge_entries_fts (rowid, text, category)
                        VALUES (?, ?, ?)
                        """,
                        [(int(row["id"]), str(row["text"]), str(row["category"])) for row in rows],
                    )
            _knowledge_meta_set(conn, "dataset_version", rows_version)
            _knowledge_meta_set(conn, "row_count", str(len(rows)))
            _knowledge_meta_set(conn, "updated_at", _ts())
        return {
            "ready": True,
            "fts_available": fts_available,
            "row_count": len(rows),
            "updated": True,
            "pruned": pruned_total,
            "deduped": dedup_total,
        }
    finally:
        conn.close()


def _build_knowledge_fts_query(query_tokens: set[str]) -> str | None:
    if not query_tokens:
        return None
    terms: list[str] = []
    for token in sorted(query_tokens):
        escaped = token.replace('"', '""')
        if token.isascii():
            terms.append(f'"{escaped}"*')
        else:
            terms.append(f'"{escaped}"')
    if not terms:
        return None
    return " AND ".join(terms)


def _escape_sql_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_knowledge_like_params(query_text: str, limit: int) -> tuple[object, ...]:
    normalized = query_text.strip().lower()
    escaped = _escape_sql_like(normalized)
    contains = f"%{escaped}%"
    prefix = f"{escaped}%"
    return (contains, contains, normalized, prefix, prefix, limit)


def _query_knowledge_sqlite(
    *,
    query_tokens: set[str],
    query_text: str,
    fact_cap: int,
    pitfall_cap: int,
    pattern_cap: int,
) -> tuple[list[str], list[str], list[str], str]:
    total_cap = max(0, fact_cap) + max(0, pitfall_cap) + max(0, pattern_cap)
    if total_cap < 1:
        return [], [], [], "sqlite_like"
    conn = _connect_knowledge_db()
    try:
        cached_fts_available = _get_knowledge_fts_cache()
        if cached_fts_available is None:
            fts_available = _knowledge_meta_get(conn, "fts_available") == "1"
        else:
            fts_available = cached_fts_available
        fts_available = fts_available and _knowledge_table_exists(conn, "knowledge_entries_fts")
        _set_knowledge_fts_cache(fts_available)
        query_limit = max(total_cap, total_cap * _KNOWLEDGE_SQLITE_QUERY_BUFFER_MULTIPLIER)
        collected: list[sqlite3.Row] = []
        seen_ids: set[int] = set()
        used_fts = False

        fts_query = _build_knowledge_fts_query(query_tokens) if fts_available else None
        if fts_query:
            try:
                used_fts = True
                for row in conn.execute(
                    """
                    SELECT
                        ke.id,
                        ke.entry_type,
                        ke.text,
                        ke.category,
                        ke.confidence,
                        ke.last_verified,
                        ke.ordinal
                    FROM knowledge_entries_fts
                    JOIN knowledge_entries ke ON ke.id = knowledge_entries_fts.rowid
                    WHERE knowledge_entries_fts MATCH ?
                    ORDER BY
                        bm25(knowledge_entries_fts),
                        ke.confidence DESC,
                        ke.ordinal ASC,
                        ke.text ASC
                    LIMIT ?
                    """,
                    (fts_query, query_limit),
                ):
                    row_id = int(row["id"])
                    if row_id in seen_ids:
                        continue
                    seen_ids.add(row_id)
                    collected.append(row)
            except sqlite3.OperationalError:
                # Deterministic LIKE fallback when runtime FTS5 support is unavailable.
                used_fts = False
                _set_knowledge_fts_cache(False)
                with contextlib.suppress(sqlite3.Error):
                    _knowledge_meta_set(conn, "fts_available", "0")
                    conn.commit()

        if query_text.strip():
            for row in conn.execute(
                """
                SELECT
                    id,
                    entry_type,
                    text,
                    category,
                    confidence,
                    last_verified,
                    ordinal
                FROM knowledge_entries
                WHERE lower(text) LIKE ? ESCAPE '\\'
                   OR lower(category) LIKE ? ESCAPE '\\'
                ORDER BY
                    CASE
                        WHEN lower(text) = ? THEN 0
                        WHEN lower(text) LIKE ? ESCAPE '\\' THEN 1
                        WHEN lower(category) LIKE ? ESCAPE '\\' THEN 2
                        ELSE 3
                    END,
                    confidence DESC,
                    ordinal ASC,
                    text ASC
                LIMIT ?
                """,
                _build_knowledge_like_params(query_text, query_limit),
            ):
                row_id = int(row["id"])
                if row_id in seen_ids:
                    continue
                seen_ids.add(row_id)
                collected.append(row)

        selected_facts: list[str] = []
        selected_pitfalls: list[str] = []
        selected_patterns: list[str] = []
        seen_facts: set[str] = set()
        seen_pitfalls: set[str] = set()
        seen_patterns: set[str] = set()

        for row in collected:
            entry_type = str(row["entry_type"])
            text = str(row["text"]).strip()
            if not text:
                continue
            if entry_type == "fact":
                if len(selected_facts) >= fact_cap or text in seen_facts:
                    continue
                seen_facts.add(text)
                selected_facts.append(text)
            elif entry_type == "pitfall":
                if len(selected_pitfalls) >= pitfall_cap or text in seen_pitfalls:
                    continue
                seen_pitfalls.add(text)
                selected_pitfalls.append(text)
            elif entry_type == "pattern":
                if len(selected_patterns) >= pattern_cap:
                    continue
                confidence = _coerce_confidence(row["confidence"], default=0.0)
                if confidence < PATTERN_HIGH_CONFIDENCE:
                    continue
                line = _format_pattern_prompt_line(
                    {
                        "pattern": text,
                        "category": str(row["category"]),
                        "confidence": confidence,
                        "last_verified": str(row["last_verified"]),
                    }
                )
                if line in seen_patterns:
                    continue
                seen_patterns.add(line)
                selected_patterns.append(line)
            if (
                len(selected_facts) >= fact_cap
                and len(selected_pitfalls) >= pitfall_cap
                and len(selected_patterns) >= pattern_cap
            ):
                break
        return (
            selected_facts,
            selected_pitfalls,
            selected_patterns,
            "sqlite_fts5" if used_fts else "sqlite_like",
        )
    finally:
        conn.close()


def _fallback_ranked_knowledge(
    *,
    query_token_weights: dict[str, float],
    project_facts: list[str],
    active_pitfalls: list[str],
    patterns: list[dict],
) -> tuple[list[str], list[str], list[str]]:
    selected_facts = _select_ranked_text_knowledge(
        project_facts,
        query_token_weights=query_token_weights,
        cap=_KNOWLEDGE_RETRIEVAL_FACT_CAP,
    )
    selected_pitfalls = _select_ranked_text_knowledge(
        active_pitfalls,
        query_token_weights=query_token_weights,
        cap=_KNOWLEDGE_RETRIEVAL_PITFALL_CAP,
    )
    selected_patterns = _select_ranked_patterns(
        patterns,
        query_token_weights=query_token_weights,
        cap=_KNOWLEDGE_RETRIEVAL_PATTERN_CAP,
    )
    return selected_facts, selected_pitfalls, selected_patterns


def _retrieve_ranked_knowledge(
    *,
    query_token_weights: dict[str, float],
    query_text: str,
    project_fact_entries: list[dict[str, str]],
    pitfall_entries: list[dict[str, str]],
    patterns: list[dict],
    sync_index: bool = True,
) -> tuple[list[str], list[str], list[str], dict[str, object]]:
    project_facts = [entry["fact"] for entry in project_fact_entries]
    active_pitfalls = [entry["pitfall"] for entry in pitfall_entries]
    fallback_facts, fallback_pitfalls, fallback_patterns = _fallback_ranked_knowledge(
        query_token_weights=query_token_weights,
        project_facts=project_facts,
        active_pitfalls=active_pitfalls,
        patterns=patterns,
    )
    selected_facts = fallback_facts
    selected_pitfalls = fallback_pitfalls
    selected_patterns = fallback_patterns
    diagnostics: dict[str, object] = {
        "backend": "file_keyword",
        "row_count": 0,
        "fts_available": False,
    }
    if not query_token_weights:
        return selected_facts, selected_pitfalls, selected_patterns, diagnostics
    query_tokens_set = set(query_token_weights.keys())
    try:
        if sync_index:
            sync_result = _sync_knowledge_sqlite_index(
                project_fact_entries=project_fact_entries,
                pitfall_entries=pitfall_entries,
                pattern_entries=patterns,
            )
            diagnostics["row_count"] = int(sync_result.get("row_count", 0))
            diagnostics["fts_available"] = bool(sync_result.get("fts_available"))
        indexed_facts, indexed_pitfalls, indexed_patterns, sqlite_backend = _query_knowledge_sqlite(
            query_tokens=query_tokens_set,
            query_text=query_text,
            fact_cap=_KNOWLEDGE_RETRIEVAL_FACT_CAP,
            pitfall_cap=_KNOWLEDGE_RETRIEVAL_PITFALL_CAP,
            pattern_cap=_KNOWLEDGE_RETRIEVAL_PATTERN_CAP,
        )
        if indexed_facts:
            selected_facts = indexed_facts
        if indexed_pitfalls:
            selected_pitfalls = indexed_pitfalls
        if indexed_patterns:
            selected_patterns = indexed_patterns
        if indexed_facts or indexed_pitfalls or indexed_patterns:
            diagnostics["backend"] = sqlite_backend
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        diagnostics["backend"] = "file_keyword"
    return selected_facts, selected_pitfalls, selected_patterns, diagnostics


def _knowledge_tokens(text: object) -> set[str]:
    if not isinstance(text, str):
        return set()
    normalized = re.sub(r"[^a-z0-9]+", " ", text.lower())
    return {token for token in normalized.split() if len(token) > 1 and token not in _KNOWLEDGE_STOPWORDS}


def _knowledge_score(text: object, query_token_weights: dict[str, float]) -> float:
    if not query_token_weights:
        return 0.0
    text_tokens = _knowledge_tokens(text)
    if not text_tokens:
        return 0.0
    total_weight = sum(query_token_weights.values())
    if total_weight <= 0:
        return 0.0
    matched_weight = sum(query_token_weights[token] for token in text_tokens if token in query_token_weights)
    return matched_weight / total_weight


def _iter_task_card_query_fragments(task_card: TaskCard | None) -> list[str]:
    if not isinstance(task_card, dict):
        return []
    fragments: list[str] = []
    for key in ("title", "goal", "in_scope", "out_of_scope", "acceptance_criteria", "constraints"):
        value = task_card.get(key)
        if isinstance(value, str) and value.strip():
            fragments.append(value.strip())
            continue
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    fragments.append(item.strip())
    for dep_key in _DEPENDENCY_FIELDS:
        deps = task_card.get(dep_key)
        if not isinstance(deps, list):
            continue
        for item in deps:
            if isinstance(item, str) and item.strip():
                fragments.append(item.strip())
    in_scope = task_card.get("in_scope")
    if isinstance(in_scope, list):
        for item in in_scope:
            if isinstance(item, str) and item.strip():
                fragments.extend(_path_tokens(item))
    lanes = task_card.get("lanes")
    if isinstance(lanes, list):
        for lane in lanes:
            if not isinstance(lane, dict):
                continue
            lane_id = lane.get("lane_id")
            if isinstance(lane_id, str) and lane_id.strip():
                fragments.append(lane_id.strip())
            owner_paths = lane.get("owner_paths")
            if isinstance(owner_paths, list):
                for op in owner_paths:
                    if isinstance(op, str) and op.strip():
                        fragments.extend(_path_tokens(op))
    return fragments


def _iter_fix_list_query_fragments(round_num: int, paths: LoopPaths | None = None) -> list[str]:
    if round_num <= 1:
        return []
    fix_data = _read_json_if_exists(_resolve_paths(paths).fix_list)
    if not isinstance(fix_data, dict):
        return []
    fixes = fix_data.get("fixes")
    if not isinstance(fixes, list):
        return []
    fragments: list[str] = []
    for issue in fixes:
        if not isinstance(issue, dict):
            continue
        for key in ("severity", "file", "reason", "required_change", "category", "id"):
            value = issue.get(key)
            if isinstance(value, str) and value.strip():
                fragments.append(value.strip())
    return fragments


def _path_tokens(path_str: str) -> list[str]:
    parts = re.split(r"[\\/]+", path_str)
    components = parts[-2:] if len(parts) >= 2 else parts
    tokens: list[str] = []
    for comp in components:
        if not comp:
            continue
        for token in _knowledge_tokens(comp):
            if token not in tokens:
                tokens.append(token)
    return tokens


def _iter_prior_round_feedback_fragments(round_num: int, paths: LoopPaths | None = None) -> list[str]:
    if round_num <= 1:
        return []
    resolved = _resolve_paths(paths)
    fragments: list[str] = []
    work_report_data = _read_json_if_exists(resolved.work_report)
    if isinstance(work_report_data, dict):
        for key in ("notes",):
            value = work_report_data.get(key)
            if isinstance(value, str) and value.strip():
                fragments.append(value.strip())
    review_report_data = _read_json_if_exists(resolved.review_report)
    if isinstance(review_report_data, dict):
        for key in ("reviewer_notes",):
            value = review_report_data.get(key)
            if isinstance(value, str) and value.strip():
                fragments.append(value.strip())
        for issues_key in ("fixes", "blocking_issues"):
            issues = review_report_data.get(issues_key)
            if isinstance(issues, list):
                for issue in issues:
                    if not isinstance(issue, dict):
                        continue
                    for key in ("reason", "required_change", "file", "category"):
                        value = issue.get(key)
                        if isinstance(value, str) and value.strip():
                            fragments.append(value.strip())
        non_blocking = review_report_data.get("non_blocking_suggestions")
        if isinstance(non_blocking, list):
            for item in non_blocking:
                if isinstance(item, str) and item.strip():
                    fragments.append(item.strip())
    fix_list_data = _read_json_if_exists(resolved.fix_list)
    if isinstance(fix_list_data, dict):
        prior_notes = fix_list_data.get("prior_round_notes")
        if isinstance(prior_notes, str) and prior_notes.strip():
            fragments.append(prior_notes.strip())
        prior_non_blocking = fix_list_data.get("prior_review_non_blocking")
        if isinstance(prior_non_blocking, list):
            for item in prior_non_blocking:
                if isinstance(item, str) and item.strip():
                    fragments.append(item.strip())
    return fragments


def _knowledge_query_fragments(task_id: str, round_num: int, task_card: TaskCard | None) -> list[str]:
    query_fragments = [task_id]
    query_fragments.extend(_iter_task_card_query_fragments(task_card))
    query_fragments.extend(_iter_fix_list_query_fragments(round_num))
    query_fragments.extend(_iter_prior_round_feedback_fragments(round_num))
    return query_fragments


def _knowledge_query_tokens(task_id: str, round_num: int, task_card: TaskCard | None) -> dict[str, float]:
    fragments = _knowledge_query_fragments(task_id, round_num, task_card)
    freq_map: dict[str, int] = {}
    for fragment in fragments:
        for token in _knowledge_tokens(fragment):
            freq_map[token] = freq_map.get(token, 0) + 1
    if not freq_map:
        return {}
    max_freq = max(freq_map.values())
    if max_freq <= 0:
        return {}
    return {token: min(1.0, freq / max_freq) for token, freq in freq_map.items()}


def _parse_utc_iso8601_sort_key(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        return "0"
    return value.strip()


def _select_ranked_text_knowledge(
    entries: list[str | dict[str, str]],
    *,
    query_token_weights: dict[str, float],
    cap: int,
) -> list[str]:
    if cap < 1:
        return []
    ranked: list[tuple[float, int, str, str]] = []
    for index, value in enumerate(entries):
        if isinstance(value, dict):
            line = str(value.get("fact", value.get("pitfall", ""))).strip()
            last_verified = str(value.get("last_verified", ""))
        else:
            line = str(value).strip()
            last_verified = ""
        if not line:
            continue
        ranked.append((_knowledge_score(line, query_token_weights), index, line, last_verified))
    if not ranked:
        return []
    matches = [item for item in ranked if item[0] > 0.0]
    if matches:
        matches.sort(key=lambda item: (-item[0], item[1], item[2]))
        return [line for _, _, line, _ in matches[:cap]]
    fallback_cap = min(cap, max(1, _KNOWLEDGE_RETRIEVAL_FALLBACK_CAP))
    ranked.sort(key=lambda item: item[1])
    ranked.sort(key=lambda item: _parse_utc_iso8601_sort_key(item[3]), reverse=True)
    return [line for _, _, line, _ in ranked[:fallback_cap]]


def _select_ranked_patterns(
    entries: list[dict],
    *,
    query_token_weights: dict[str, float],
    cap: int,
) -> list[str]:
    if cap < 1:
        return []
    ranked: list[tuple[float, float, int, str, str]] = []
    for index, entry in enumerate(entries):
        confidence = _coerce_confidence(entry.get("confidence"), default=0.0)
        if confidence < PATTERN_HIGH_CONFIDENCE:
            continue
        line = _format_pattern_prompt_line(entry)
        searchable_text = f"{entry.get('category', '')} {entry.get('pattern', '')}"
        last_verified = str(entry.get("last_verified", ""))
        ranked.append((_knowledge_score(searchable_text, query_token_weights), confidence, index, line, last_verified))
    if not ranked:
        return []
    matches = [item for item in ranked if item[0] > 0.0]
    if matches:
        matches.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))
        return [line for _, _, _, line, _ in matches[:cap]]
    fallback_cap = min(cap, max(1, _KNOWLEDGE_RETRIEVAL_FALLBACK_CAP))
    ranked.sort(key=lambda item: (-item[1], item[2], item[3]))
    ranked.sort(key=lambda item: _parse_utc_iso8601_sort_key(item[4]), reverse=True)
    return [line for _, _, _, line, _ in ranked[:fallback_cap]]


def _parse_utc_iso8601(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _to_utc_iso8601(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _coerce_confidence(value: object, *, default: float = 0.0) -> float:
    raw: float
    if isinstance(value, bool):
        raw = 1.0 if value else 0.0
    elif isinstance(value, int | float):
        raw = float(value)
    elif isinstance(value, str):
        try:
            raw = float(value.strip())
        except ValueError:
            raw = default
    else:
        raw = default
    return max(0.0, min(1.0, raw))


def _normalize_pattern_entry(
    entry: object,
    *,
    now_utc: datetime,
    source_version: str,
) -> tuple[dict | None, bool, bool]:
    if not isinstance(entry, dict):
        return None, False, False
    pattern = entry.get("pattern")
    category = entry.get("category")
    if not isinstance(pattern, str) or not pattern.strip():
        return None, False, False
    if not isinstance(category, str) or not category.strip():
        return None, False, False

    parsed_verified = _parse_utc_iso8601(entry.get("last_verified"))
    if parsed_verified is None:
        last_verified = "1970-01-01T00:00:00Z"
        stale = True
    else:
        last_verified = _to_utc_iso8601(parsed_verified)
        stale = now_utc - parsed_verified > timedelta(days=PATTERN_STALE_DAYS)

    confidence = _coerce_confidence(entry.get("confidence"), default=0.0)
    if stale:
        confidence = 0.0

    normalized = {
        "pattern": pattern.strip(),
        "category": category.strip(),
        "confidence": confidence,
        "last_verified": last_verified,
        "source_version": source_version,
    }
    changed = any(
        (
            entry.get("pattern") != normalized["pattern"],
            entry.get("category") != normalized["category"],
            entry.get("confidence") != normalized["confidence"],
            entry.get("last_verified") != normalized["last_verified"],
        )
    )
    return normalized, changed, stale


def _write_patterns_jsonl(entries: list[dict], paths: LoopPaths | None = None) -> None:
    resolved_paths = _resolve_paths(paths)
    seen: set[tuple[str, str]] = set()
    duplicates: list[tuple[str, str]] = []
    for item in entries:
        dedup_key = (str(item.get("pattern", "")), str(item.get("category", "")))
        if dedup_key in seen:
            duplicates.append(dedup_key)
        else:
            seen.add(dedup_key)
    if duplicates:
        _log(
            f"Warning: duplicate pattern signatures detected before write: "
            f"{len(duplicates)} duplicate(s). Dedup key: (pattern, category)"
        )
    normalized_entries = [{k: v for k, v in item.items() if k != "source_version"} for item in entries]
    _atomic_write_jsonl(resolved_paths.patterns, normalized_entries)


def _read_jsonl_entries(path: Path) -> list[dict]:
    text = _read_text_optional(path)
    if not text:
        return []
    entries: list[dict] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            entries.append(payload)
    return entries


def _coerce_non_negative_ms(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        return None
    return parsed


def _coerce_non_negative_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def _normalized_backend_name(value: object) -> str:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized:
            return normalized
    return ""


def _normalize_token_usage(payload: dict[str, object]) -> tuple[int | None, int | None, int | None]:
    input_tokens = _coerce_non_negative_int(payload.get("input_tokens"))
    output_tokens = _coerce_non_negative_int(payload.get("output_tokens"))
    total_tokens = _coerce_non_negative_int(payload.get("total_tokens"))
    usage_raw = payload.get("token_usage")
    if isinstance(usage_raw, dict):
        if input_tokens is None:
            input_tokens = _coerce_non_negative_int(usage_raw.get("input_tokens"))
        if input_tokens is None:
            input_tokens = _coerce_non_negative_int(usage_raw.get("prompt_tokens"))
        if output_tokens is None:
            output_tokens = _coerce_non_negative_int(usage_raw.get("output_tokens"))
        if output_tokens is None:
            output_tokens = _coerce_non_negative_int(usage_raw.get("completion_tokens"))
        if total_tokens is None:
            total_tokens = _coerce_non_negative_int(usage_raw.get("total_tokens"))
        if total_tokens is None:
            total_tokens = _coerce_non_negative_int(usage_raw.get("tokens_total"))
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    return input_tokens, output_tokens, total_tokens


def _estimate_backend_cost_cents(
    *,
    backend: str,
    input_tokens: int | None,
    output_tokens: int | None,
    total_tokens: int | None,
) -> int:
    input_rate_cents, output_rate_cents = _BACKEND_TOKEN_COST_CENTS_PER_MILLION.get(backend, (0, 0))
    if input_rate_cents == 0 and output_rate_cents == 0:
        return 0
    if input_tokens is None and output_tokens is None:
        if total_tokens is None:
            return 0
        input_tokens = total_tokens
        output_tokens = 0
    elif input_tokens is None:
        if total_tokens is not None and output_tokens is not None:
            input_tokens = max(0, total_tokens - output_tokens)
        else:
            input_tokens = 0
    elif output_tokens is None:
        output_tokens = max(0, total_tokens - input_tokens) if total_tokens is not None else 0
    weighted_token_cost = (input_tokens * input_rate_cents) + (output_tokens * output_rate_cents)
    if weighted_token_cost <= 0:
        return 0
    return math.ceil(weighted_token_cost / 1_000_000)


def _runtime_cost_and_token_fields(payload: dict[str, object], *, backend: str) -> dict[str, int]:
    input_tokens, output_tokens, total_tokens = _normalize_token_usage(payload)
    normalized_backend = _normalized_backend_name(backend)
    fields: dict[str, int] = {}
    if input_tokens is not None:
        fields["input_tokens"] = input_tokens
    if output_tokens is not None:
        fields["output_tokens"] = output_tokens
    if total_tokens is not None:
        fields["total_tokens"] = total_tokens
    existing_cost = _coerce_non_negative_int(payload.get("cost_cents"))
    fields["cost_cents"] = (
        existing_cost
        if existing_cost is not None
        else _estimate_backend_cost_cents(
            backend=normalized_backend,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
        )
    )
    cache_read_tokens = _coerce_non_negative_int(payload.get("cache_read_tokens"))
    if cache_read_tokens is not None:
        fields["cache_read_tokens"] = cache_read_tokens
    return fields


def _enrich_work_report_runtime_fields(
    report: WorkReport,
    *,
    backend: str,
    duration_ms: int,
    lane_id: str | None = None,
    status: str | None = None,
) -> None:
    normalized_backend = _normalized_backend_name(report.get("backend")) or _normalized_backend_name(backend)
    if normalized_backend:
        report["backend"] = normalized_backend
    normalized_duration = _coerce_non_negative_int(report.get("duration_ms"))
    report["duration_ms"] = normalized_duration if normalized_duration is not None else max(0, int(duration_ms))
    if lane_id is not None:
        report["lane_id"] = lane_id
    if status is not None and report.get("status") != "partial":
        report["status"] = status
    for field_name, field_value in _runtime_cost_and_token_fields(report, backend=normalized_backend).items():
        report[field_name] = field_value


def _normalize_lane_runtime_metrics(
    payload: dict[str, object],
    *,
    default_lane_id: str | None,
    default_status: str = "completed",
    default_backend: str = "",
) -> LaneRuntimeMetrics | None:
    lane_id_raw = payload.get("lane_id")
    lane_id = lane_id_raw.strip() if isinstance(lane_id_raw, str) and lane_id_raw.strip() else default_lane_id
    if lane_id is None:
        return None
    status_raw = payload.get("status")
    status = status_raw.strip() if isinstance(status_raw, str) and status_raw.strip() else default_status
    backend = _normalized_backend_name(payload.get("backend")) or _normalized_backend_name(default_backend)
    duration_ms = _coerce_non_negative_int(payload.get("duration_ms"))
    runtime: LaneRuntimeMetrics = {
        "lane_id": lane_id,
        "status": status,
        "backend": backend,
        "duration_ms": duration_ms if duration_ms is not None else 0,
    }
    runtime.update(_runtime_cost_and_token_fields(payload, backend=backend))
    review_decision_raw = payload.get("review_decision")
    if isinstance(review_decision_raw, str) and review_decision_raw.strip():
        runtime["review_decision"] = review_decision_raw.strip()
    review_status_raw = payload.get("review_status")
    if isinstance(review_status_raw, str) and review_status_raw.strip():
        runtime["review_status"] = review_status_raw.strip()
    review_backend_raw = payload.get("review_backend")
    if isinstance(review_backend_raw, str):
        runtime["review_backend"] = _normalized_backend_name(review_backend_raw) or review_backend_raw.strip()
    review_duration_raw = _coerce_non_negative_int(payload.get("review_duration_ms"))
    if review_duration_raw is not None:
        runtime["review_duration_ms"] = review_duration_raw
    review_blocking_raw = _coerce_non_negative_int(payload.get("review_blocking_issues"))
    if review_blocking_raw is not None:
        runtime["review_blocking_issues"] = review_blocking_raw
    return runtime


def _nearest_rank_percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(percentile * len(ordered)))
    return ordered[min(len(ordered) - 1, rank - 1)]


def _dispatch_subphase_metrics_from_telemetry(
    telemetry: dict[str, object],
    *,
    artifact_written_latency_ms: int,
) -> dict[str, int | None]:
    phase_ms: dict[str, int] = {name: 0 for name in _DISPATCH_SUBPHASE_NAMES}
    phase_counts: dict[str, int] = {name: 0 for name in _DISPATCH_SUBPHASE_NAMES}

    raw_phase_ms = telemetry.get("subphase_ms")
    if isinstance(raw_phase_ms, dict):
        for phase_name in _DISPATCH_SUBPHASE_NAMES:
            value = _coerce_non_negative_int(raw_phase_ms.get(phase_name))
            if value is not None:
                phase_ms[phase_name] = value

    raw_phase_counts = telemetry.get("subphase_counts")
    if isinstance(raw_phase_counts, dict):
        for phase_name in _DISPATCH_SUBPHASE_NAMES:
            value = _coerce_non_negative_int(raw_phase_counts.get(phase_name))
            if value is not None:
                phase_counts[phase_name] = value

    active_phase = telemetry.get("active_subphase")
    active_phase_started_ms = _coerce_non_negative_int(telemetry.get("active_subphase_started_ms"))
    if (
        isinstance(active_phase, str)
        and active_phase in _DISPATCH_SUBPHASE_NAMES
        and active_phase_started_ms is not None
    ):
        phase_ms[active_phase] += max(0, artifact_written_latency_ms - active_phase_started_ms)

    metrics: dict[str, int | None] = {}
    for phase_name in _DISPATCH_SUBPHASE_NAMES:
        count_value = phase_counts[phase_name]
        metrics[f"{phase_name}_count"] = count_value
        metrics[f"{phase_name}_ms"] = phase_ms[phase_name] if count_value > 0 else None
    return metrics


def _collect_dispatch_phase_metrics_events(
    feed_path: Path,
    *,
    task_id: str | None = None,
    role: Literal["all", "worker", "reviewer"] = "all",
) -> list[dict[str, object]]:
    text = _read_text_optional(feed_path)
    if not text:
        return []
    normalized_task_id = task_id.strip() if isinstance(task_id, str) and task_id.strip() else None
    normalized_role = role.strip().lower()
    rows: list[dict[str, object]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("event") != FEED_DISPATCH_PHASE_METRICS:
            continue
        data = payload.get("data")
        if not isinstance(data, dict):
            continue
        if normalized_task_id is not None and data.get("task_id") != normalized_task_id:
            continue
        row_role_raw = data.get("role")
        row_role = row_role_raw.strip().lower() if isinstance(row_role_raw, str) else ""
        if normalized_role != "all" and row_role != normalized_role:
            continue
        rows.append(dict(data))
    return rows


def _summarize_named_dispatch_metrics(
    rows: list[dict[str, object]],
    metric_names: tuple[str, ...],
) -> dict[str, dict[str, int | float | None]]:
    summary: dict[str, dict[str, int | float | None]] = {}
    for metric_name in metric_names:
        values: list[float] = []
        missing = 0
        for row in rows:
            value = _coerce_non_negative_ms(row.get(metric_name))
            if value is None:
                missing += 1
                continue
            values.append(value)
        avg = (sum(values) / len(values)) if values else None
        summary[metric_name] = {
            "count": len(values),
            "missing": missing,
            "avg": avg,
            "p50": _nearest_rank_percentile(values, 0.50),
            "p95": _nearest_rank_percentile(values, 0.95),
        }
    return summary


def _summarize_dispatch_phase_metrics(
    rows: list[dict[str, object]],
) -> dict[str, dict[str, int | float | None]]:
    return _summarize_named_dispatch_metrics(rows, _DISPATCH_PHASE_METRIC_NAMES)


def _summarize_dispatch_subphase_metrics(
    rows: list[dict[str, object]],
) -> dict[str, dict[str, int | float | None]]:
    return _summarize_named_dispatch_metrics(rows, _DISPATCH_SUBPHASE_METRIC_NAMES)


def _format_metric_ms(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.1f}"


def _atomic_write_text(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(payload, encoding="utf-8")
        with tmp.open("r+b") as _f:
            os.fsync(_f.fileno())
        try:
            tmp.replace(path)
        except PermissionError:
            if os.name == "nt":
                time.sleep(0.05)
                tmp.replace(path)
            else:
                raise
    except (OSError, ValueError):
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_jsonl(path: Path, entries: list[dict]) -> None:
    payload = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in entries)
    _atomic_write_text(path, payload)


def _knowledge_default_specs() -> list[tuple[str, Path, str]]:
    return [
        ("facts", _DEFAULT_FACTS_JSONL, "fact"),
        ("pitfalls", _DEFAULT_PITFALLS_JSONL, "pitfall"),
        ("patterns", _DEFAULT_PATTERNS_JSONL, "pattern"),
    ]


def _render_table(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return ""
    widths = [len(header) for header in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def _fmt(cells: list[str]) -> str:
        return " | ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells))

    divider = "-+-".join("-" * width for width in widths)
    lines = [_fmt(headers), divider]
    lines.extend(_fmt(row) for row in rows)
    return "\n".join(lines)


def _collect_default_knowledge_rows(*, category: str | None = None) -> list[list[str]]:
    rows: list[list[str]] = []
    for kind, path, text_field in _knowledge_default_specs():
        entries = _read_jsonl_entries(path)
        for entry in entries:
            text_value = entry.get(text_field)
            if not isinstance(text_value, str) or not text_value.strip():
                continue
            row_category_raw = entry.get("category", kind)
            row_category = str(row_category_raw).strip() if row_category_raw is not None else kind
            if not row_category:
                row_category = kind
            if category is not None and row_category != category:
                continue
            confidence = ""
            if kind == "patterns":
                confidence = f"{_coerce_confidence(entry.get('confidence'), default=0.0):.2f}"
            source = str(entry.get("source", "")).strip()
            source_version = str(entry.get("source_version", "")).strip()
            rows.append(
                [
                    kind,
                    row_category,
                    text_value.strip(),
                    confidence,
                    source,
                    source_version,
                ]
            )
    rows.sort(key=lambda item: (item[0], item[1], item[2]))
    return rows


def _prune_jsonl_by_source_version(path: Path, older_than_days: int) -> tuple[int, int]:
    entries = _read_jsonl_entries(path)
    if not entries:
        return 0, 0
    cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
    kept: list[dict] = []
    removed = 0
    for entry in entries:
        parsed = _parse_utc_iso8601(entry.get("source_version"))
        if parsed is not None and parsed < cutoff:
            removed += 1
            continue
        kept.append(entry)
    if removed > 0:
        _atomic_write_jsonl(path, kept)
    return removed, len(kept)


def _count_stale_jsonl_entries(path: Path, older_than_days: int) -> int:
    entries = _read_jsonl_entries(path)
    if not entries:
        return 0
    cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
    stale = 0
    for entry in entries:
        parsed = _parse_utc_iso8601(entry.get("source_version"))
        if parsed is not None and parsed < cutoff:
            stale += 1
    return stale


def _dedupe_text_knowledge_entries(
    entries: list[dict], *, text_field: str, default_category: str
) -> tuple[list[dict], int]:
    deduped: dict[tuple[str, str], dict] = {}
    duplicates = 0
    for entry in entries:
        text_value = entry.get(text_field)
        if not isinstance(text_value, str) or not text_value.strip():
            continue
        category_value = entry.get("category", default_category)
        category = str(category_value).strip() if category_value is not None else default_category
        if not category:
            category = default_category
        normalized: dict[str, object] = {
            text_field: text_value.strip(),
            "category": category,
        }
        source = entry.get("source")
        if isinstance(source, str) and source.strip():
            normalized["source"] = source.strip()
        source_version = entry.get("source_version")
        if isinstance(source_version, str) and source_version.strip():
            normalized["source_version"] = source_version.strip()
        key = (category, normalized[text_field])
        if key in deduped:
            duplicates += 1
            continue
        deduped[key] = normalized
    return list(deduped.values()), duplicates


def _dedupe_pattern_entries(entries: list[dict]) -> tuple[list[dict], int]:
    deduped: dict[tuple[str, str], dict] = {}
    duplicates = 0
    for entry in entries:
        pattern_value = entry.get("pattern")
        category_value = entry.get("category")
        if not isinstance(pattern_value, str) or not pattern_value.strip():
            continue
        if not isinstance(category_value, str) or not category_value.strip():
            continue
        normalized: dict[str, object] = {
            "pattern": pattern_value.strip(),
            "category": category_value.strip(),
            "confidence": _coerce_confidence(entry.get("confidence"), default=0.0),
        }
        source = entry.get("source")
        if isinstance(source, str) and source.strip():
            normalized["source"] = source.strip()
        source_version = entry.get("source_version")
        if isinstance(source_version, str) and source_version.strip():
            normalized["source_version"] = source_version.strip()
        last_verified = entry.get("last_verified")
        if isinstance(last_verified, str) and last_verified.strip():
            normalized["last_verified"] = last_verified.strip()
        key = (normalized["category"], normalized["pattern"])
        existing = deduped.get(key)
        if existing is None:
            deduped[key] = normalized
            continue
        duplicates += 1
        if _coerce_confidence(normalized.get("confidence"), default=0.0) > _coerce_confidence(
            existing.get("confidence"), default=0.0
        ):
            deduped[key] = normalized
    return list(deduped.values()), duplicates


def _parse_confidence_arg(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("confidence must be a number between 0 and 1") from exc
    if parsed < 0.0 or parsed > 1.0:
        raise argparse.ArgumentTypeError("confidence must be between 0 and 1")
    return parsed


def _parse_non_negative_int_arg(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("value must be a non-negative integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("value must be a non-negative integer")
    return parsed


def _parse_positive_int_arg(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("value must be a positive integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("value must be a positive integer")
    return parsed


def cmd_knowledge_list(category: str | None = None) -> None:
    rows = _collect_default_knowledge_rows(category=category)
    if not rows:
        if category is not None:
            print(f"No knowledge entries found for category='{category}'.")
        else:
            print("No knowledge entries found.")
        return
    table = _render_table(
        ["type", "category", "text", "confidence", "source", "source_version"],
        rows,
    )
    print(table)
    print()
    print(f"Total entries: {len(rows)}")


def cmd_knowledge_add(pattern: str, category: str, confidence: float, source: str) -> None:
    normalized_pattern = pattern.strip()
    normalized_category = category.strip()
    normalized_source = source.strip()
    if not normalized_pattern:
        raise ValidationError("pattern must be non-empty")
    if not normalized_category:
        raise ValidationError("category must be non-empty")
    if not normalized_source:
        raise ValidationError("source must be non-empty")
    now_iso = _ts()
    entries = _read_jsonl_entries(_DEFAULT_PATTERNS_JSONL)
    entries.append(
        {
            "pattern": normalized_pattern,
            "category": normalized_category,
            "confidence": _coerce_confidence(confidence, default=0.0),
            "source": normalized_source,
            "source_version": now_iso,
            "last_verified": now_iso,
        }
    )
    _atomic_write_jsonl(_DEFAULT_PATTERNS_JSONL, entries)
    print(
        f"Added pattern: category='{normalized_category}' confidence={_coerce_confidence(confidence, default=0.0):.2f} "
        f"source='{normalized_source}'"
    )
    print(f"Updated: {_display_path(_DEFAULT_PATTERNS_JSONL)} (entries={len(entries)})")


def cmd_knowledge_prune(older_than: int) -> None:
    removed_total = 0
    for _, path, _ in _knowledge_default_specs():
        removed, kept = _prune_jsonl_by_source_version(path, older_than)
        removed_total += removed
        print(f"{path.name}: removed={removed} kept={kept}")
    print(f"Pruned entries older than {older_than} day(s): removed_total={removed_total}")


def cmd_knowledge_dedupe() -> None:
    facts_entries = _read_jsonl_entries(_DEFAULT_FACTS_JSONL)
    deduped_facts, facts_removed = _dedupe_text_knowledge_entries(
        facts_entries,
        text_field="fact",
        default_category="facts",
    )
    if facts_removed > 0:
        _atomic_write_jsonl(_DEFAULT_FACTS_JSONL, deduped_facts)

    pitfalls_entries = _read_jsonl_entries(_DEFAULT_PITFALLS_JSONL)
    deduped_pitfalls, pitfalls_removed = _dedupe_text_knowledge_entries(
        pitfalls_entries,
        text_field="pitfall",
        default_category="pitfalls",
    )
    if pitfalls_removed > 0:
        _atomic_write_jsonl(_DEFAULT_PITFALLS_JSONL, deduped_pitfalls)

    pattern_entries = _read_jsonl_entries(_DEFAULT_PATTERNS_JSONL)
    deduped_patterns, patterns_removed = _dedupe_pattern_entries(pattern_entries)
    if patterns_removed > 0:
        _atomic_write_jsonl(_DEFAULT_PATTERNS_JSONL, deduped_patterns)

    print(
        "Deduplicated defaults knowledge: "
        f"facts_removed={facts_removed}, pitfalls_removed={pitfalls_removed}, patterns_removed={patterns_removed}"
    )


def cmd_knowledge_benchmark(query: str, iterations: int) -> None:
    normalized_query = query.strip()
    if not normalized_query:
        raise ValidationError("query must be non-empty")
    query_tokens = _knowledge_tokens(normalized_query)
    query_token_weights = {token: 1.0 for token in query_tokens}
    project_fact_entries = _load_project_facts()
    pitfall_entries = _load_pitfalls()
    patterns, _ = _load_patterns_with_governance(persist=False)

    _, _, _, warmup = _retrieve_ranked_knowledge(
        query_token_weights=query_token_weights,
        query_text=normalized_query,
        project_fact_entries=project_fact_entries,
        pitfall_entries=pitfall_entries,
        patterns=patterns,
        sync_index=True,
    )
    timings_ms: list[float] = []
    result_count = 0
    backend = str(warmup.get("backend", "file_keyword"))
    row_count = int(warmup.get("row_count", 0))
    fts_available = bool(warmup.get("fts_available"))
    for _ in range(iterations):
        start = time.perf_counter()
        facts, pitfalls, selected_patterns, diag = _retrieve_ranked_knowledge(
            query_token_weights=query_token_weights,
            query_text=normalized_query,
            project_fact_entries=project_fact_entries,
            pitfall_entries=pitfall_entries,
            patterns=patterns,
            sync_index=False,
        )
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        timings_ms.append(elapsed_ms)
        result_count = max(result_count, len(facts) + len(pitfalls) + len(selected_patterns))
        backend = str(diag.get("backend", backend))
        row_count = max(row_count, int(diag.get("row_count", 0)))
        fts_available = fts_available or bool(diag.get("fts_available"))
    avg_ms = (sum(timings_ms) / len(timings_ms)) if timings_ms else 0.0
    p50_ms = _nearest_rank_percentile(timings_ms, 0.50) or 0.0
    p95_ms = _nearest_rank_percentile(timings_ms, 0.95) or 0.0
    high_confidence_pattern_count = sum(
        1 for entry in patterns if _coerce_confidence(entry.get("confidence"), default=0.0) >= PATTERN_HIGH_CONFIDENCE
    )
    millisecond_class = p95_ms <= _KNOWLEDGE_BENCHMARK_MS_CLASS_THRESHOLD
    print("Knowledge benchmark:")
    print(f"  backend={backend}")
    print(f"  fts_available={fts_available}")
    print(f"  query={normalized_query}")
    print(f"  iterations={iterations}")
    print(f"  corpus_facts={len(project_fact_entries)}")
    print(f"  corpus_pitfalls={len(pitfall_entries)}")
    print(f"  corpus_patterns={len(patterns)}")
    print(f"  corpus_patterns_high_confidence={high_confidence_pattern_count}")
    print(f"  corpus_rows={row_count}")
    print(f"  max_results={result_count}")
    print(f"  avg_ms={avg_ms:.3f}")
    print(f"  p50_ms={p50_ms:.3f}")
    print(f"  p95_ms={p95_ms:.3f}")
    print(f"  ms_class_threshold={_KNOWLEDGE_BENCHMARK_MS_CLASS_THRESHOLD:.3f}")
    print(f"  millisecond_class={millisecond_class}")


def cmd_knowledge_search(query: str, limit: int, min_score: int) -> None:
    normalized_query = query.strip()
    if not normalized_query:
        raise ValidationError("query must be non-empty")
    query_tokens = _knowledge_tokens(normalized_query)
    query_token_weights = {token: 1.0 for token in query_tokens}
    project_fact_entries = _load_project_facts()
    pitfall_entries = _load_pitfalls()
    patterns, _ = _load_patterns_with_governance(persist=False)
    facts, pitfalls, selected_patterns, diag = _retrieve_ranked_knowledge(
        query_token_weights=query_token_weights,
        query_text=normalized_query,
        project_fact_entries=project_fact_entries,
        pitfall_entries=pitfall_entries,
        patterns=patterns,
        sync_index=True,
    )
    backend = diag.get("backend", "file_keyword")
    fts = " (FTS)" if diag.get("fts_available") else ""
    print(f"Knowledge search: backend={backend}{fts}")
    print(f"  query={normalized_query}")
    rank = 0
    for entry in facts:
        rank += 1
        score = _knowledge_score(entry, query_tokens)
        if score < min_score:
            continue
        print(f"  {rank}. [fact] (score={score}) {entry}")
        if rank >= limit:
            break
    shown = rank
    for entry in pitfalls:
        rank += 1
        score = _knowledge_score(entry, query_tokens)
        if score < min_score:
            continue
        print(f"  {rank}. [pitfall] (score={score}) {entry}")
        if rank >= limit:
            break
    shown = min(rank, limit) if rank > shown else shown
    for entry in selected_patterns:
        rank += 1
        score = _knowledge_score(entry, query_tokens)
        if score < min_score:
            continue
        print(f"  {rank}. [pattern] (score={score}) {entry}")
        if rank >= limit:
            break
    if rank == 0:
        print("  (no results)")


def cmd_knowledge_stats() -> None:
    fact_entries = _load_project_facts()
    pitfall_entries = _load_pitfalls()
    patterns, stale_patterns = _load_patterns_with_governance(persist=False)
    fact_stale = sum(
        1
        for f in fact_entries
        if isinstance(f.get("source_version"), str)
        and isinstance(f.get("last_verified"), str)
        and f.get("source_version", "") != f.get("last_verified", "")
    )
    pitfall_stale = sum(
        1
        for p in pitfall_entries
        if isinstance(p.get("source_version"), str)
        and isinstance(p.get("last_verified"), str)
        and p.get("source_version", "") != p.get("last_verified", "")
    )
    high_confidence = sum(
        1 for e in patterns if _coerce_confidence(e.get("confidence"), default=0.0) >= PATTERN_HIGH_CONFIDENCE
    )
    conn = _connect_knowledge_db()
    try:
        row_count = conn.execute("SELECT COUNT(*) FROM knowledge_entries").fetchone()[0]
        fts_available = _knowledge_table_exists(conn, "knowledge_entries_fts")
    except sqlite3.Error:
        row_count = 0
        fts_available = False
    finally:
        conn.close()
    print("Knowledge stats:")
    print(f"  facts: {len(fact_entries)} (stale={fact_stale})")
    print(f"  pitfalls: {len(pitfall_entries)} (stale={pitfall_stale})")
    print(f"  patterns: {len(patterns)} (stale={stale_patterns}, high_confidence={high_confidence})")
    print(f"  sqlite_rows: {row_count}")
    print(f"  fts_available: {fts_available}")


def cmd_knowledge_reindex() -> None:
    fact_entries = _load_project_facts()
    pitfall_entries = _load_pitfalls()
    patterns, _ = _load_patterns_with_governance(persist=False)
    print("Rebuilding knowledge index...")
    conn = _connect_knowledge_db()
    try:
        conn.execute("DROP TABLE IF EXISTS knowledge_entries_fts")
        conn.execute("DROP TABLE IF EXISTS knowledge_entries")
        conn.commit()
    finally:
        conn.close()
    result = _sync_knowledge_sqlite_index(
        project_fact_entries=fact_entries,
        pitfall_entries=pitfall_entries,
        pattern_entries=patterns,
    )
    row_count = result.get("row_count", 0)
    deduped = result.get("deduped", 0)
    fts = result.get("fts_available", False)
    print(f"  rows: {row_count}")
    print(f"  deduped: {deduped}")
    print(f"  fts: {fts}")
    print("Reindex complete.")


def _load_patterns_with_governance(*, persist: bool = False, paths: LoopPaths | None = None) -> tuple[list[dict], int]:
    resolved_paths = _resolve_paths(paths)
    text = _read_text_optional(resolved_paths.patterns)
    if not text:
        return [], 0
    source_version = _source_version_from_file(resolved_paths.patterns)
    now_utc = datetime.now(UTC)
    deduped: dict[tuple[str, str], tuple[dict, bool]] = {}
    duplicate_count = 0
    changed = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            raw_entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        normalized, entry_changed, stale = _normalize_pattern_entry(
            raw_entry,
            now_utc=now_utc,
            source_version=source_version,
        )
        if normalized is None:
            continue
        changed = changed or entry_changed
        key = (normalized["category"], normalized["pattern"])
        existing = deduped.get(key)
        if existing is None:
            deduped[key] = (normalized, stale)
            continue
        duplicate_count += 1
        existing_entry, existing_stale = existing
        if _coerce_confidence(normalized.get("confidence"), default=0.0) > _coerce_confidence(
            existing_entry.get("confidence"), default=0.0
        ):
            deduped[key] = (normalized, stale)
        else:
            deduped[key] = (existing_entry, existing_stale)

    entries = [entry for entry, _ in deduped.values()]
    stale_count = sum(1 for _, stale in deduped.values() if stale)
    if duplicate_count > 0:
        changed = True
    _feed_event(
        FEED_LOG,
        level="debug",
        data=_feed_data(
            role="orchestrator",
            message=f"Pattern deduplication: {duplicate_count} duplicates removed, {len(entries)} unique kept",
        ),
    )

    if persist and changed:
        _write_patterns_jsonl(entries, paths=resolved_paths)
        persisted_source_version = _source_version_from_file(resolved_paths.patterns)
        for entry in entries:
            entry["source_version"] = persisted_source_version
    return entries, stale_count


def _format_pattern_prompt_line(entry: dict) -> str:
    confidence = _coerce_confidence(entry.get("confidence"), default=0.0)
    category = entry.get("category", "")
    pattern = entry.get("pattern", "")
    last_verified = entry.get("last_verified", "")
    return f"[{confidence:.2f}] ({category}) {pattern} (verified {last_verified})"


def _render_knowledge_section(
    task_id: str,
    round_num: int,
    task_card: TaskCard | None,
    paths: LoopPaths | None = None,
    *,
    max_tokens: int = _KNOWLEDGE_MAX_PROMPT_TOKENS,
) -> str:
    project_fact_entries = _load_project_facts(paths=paths)
    pitfall_entries = _load_pitfalls(paths=paths)
    patterns, _ = _load_patterns_with_governance(persist=False, paths=paths)
    query_fragments = _knowledge_query_fragments(task_id, round_num, task_card)
    query_token_weights = _knowledge_query_tokens(task_id, round_num, task_card)
    selected_facts, selected_pitfalls, selected_patterns, _ = _retrieve_ranked_knowledge(
        query_token_weights=query_token_weights,
        query_text=" ".join(fragment for fragment in query_fragments if fragment).strip(),
        project_fact_entries=project_fact_entries,
        pitfall_entries=pitfall_entries,
        patterns=patterns,
    )
    if not selected_facts and not selected_pitfalls and not selected_patterns:
        return "- <none>"
    all_entries = list(selected_facts) + list(selected_pitfalls) + list(selected_patterns)
    section = (
        "project_facts:\n"
        f"{_as_prompt_list(selected_facts)}\n\n"
        "active_pitfalls:\n"
        f"{_as_prompt_list(selected_pitfalls)}\n\n"
        "high_confidence_patterns:\n"
        f"{_as_prompt_list(selected_patterns)}"
    )
    token_count = len(section.split())
    if token_count <= max_tokens:
        return section
    omitted = 0
    while all_entries and len(section.split()) > max_tokens:
        all_entries.pop()
        omitted += 1
        facts_end = len(selected_facts)
        pitfalls_end = facts_end + len(selected_pitfalls)
        remaining_facts = all_entries[:facts_end] if facts_end > 0 else []
        remaining_pitfalls = all_entries[facts_end:pitfalls_end] if pitfalls_end > facts_end else []
        remaining_patterns = all_entries[pitfalls_end:] if len(all_entries) > pitfalls_end else []
        if not remaining_facts and not remaining_pitfalls and not remaining_patterns:
            return "- <none>"
        section = (
            "project_facts:\n"
            f"{_as_prompt_list(remaining_facts)}\n\n"
            "active_pitfalls:\n"
            f"{_as_prompt_list(remaining_pitfalls)}\n\n"
            "high_confidence_patterns:\n"
            f"{_as_prompt_list(remaining_patterns)}"
        )
    if omitted > 0:
        section += f"\n(truncated: {omitted} entries omitted)"
    return section


_function_index_cache: tuple[tuple[int, float], str] | None = None


def _is_safe_scope_pattern(pattern: str) -> bool:
    candidate = Path(pattern)
    if candidate.is_absolute():
        # Absolute paths are safe only when the target itself exists and is
        # writable by the current user, or when the target does not yet exist
        # and its nearest existing ancestor directory is writable. If no
        # ancestor directory exists, the path is rejected.
        try:
            if candidate.exists():
                # Existing target: must itself be writable.
                return os.access(candidate, os.W_OK)
            # Non-existent target: walk up to the nearest existing ancestor,
            # which must be a directory (never a file) and be writable.
            ancestor = candidate.parent
            while not ancestor.exists() and ancestor != ancestor.parent:
                ancestor = ancestor.parent
            return ancestor.exists() and ancestor.is_dir() and os.access(ancestor, os.W_OK)
        except OSError:
            return False
    return all(part != ".." for part in candidate.parts)


def _is_path_under_root(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def _resolve_context_files_safe(context_files: list[str], root: Path) -> list[Path]:
    """Resolve a task's `context_files` list into existing file paths usable by a Worker.

    Rules:
    - Relative paths are resolved against `root` and MUST remain under `root`
      after resolution (rejects '..' escape / symlink escape).
    - Absolute paths are allowed ONLY under _CONTEXT_FILES_ALLOWED_ROOTS
      (empty tuple = deny all absolute paths).
    - Non-existent / non-file / unsafe entries are silently skipped (best-effort).
    - Unsafe entries never raise; they are logged and skipped.
    """
    root_resolved = root.resolve()
    out: list[Path] = []
    for raw in context_files:
        if not isinstance(raw, str) or not raw.strip():
            continue
        p = Path(raw.strip())
        try:
            if p.is_absolute():
                resolved = p.resolve()
                allowed = any(resolved.is_relative_to(Path(r).resolve()) for r in _CONTEXT_FILES_ALLOWED_ROOTS)
                if not allowed:
                    _log(f"Ignoring unsafe context_files absolute path: {raw!r}")
                    continue
            else:
                resolved = (root_resolved / p).resolve()
                if not _is_path_under_root(resolved, root_resolved):
                    _log(f"Ignoring context_files escaping root: {raw!r}")
                    continue
            if resolved.is_file():
                out.append(resolved)
        except (OSError, RuntimeError, ValueError):
            _log(f"Ignoring invalid context_files entry: {raw!r}")
            continue
    return out


def _normalize_scope_pattern(pattern: str) -> str:
    """Normalize one ``in_scope`` entry into the form the scope gate matches.

    T-6349 review: the whitelist advertised to the worker and the whitelist the
    gate enforces must be the *same strings*, otherwise a worker that edits
    exactly what it was told to edit gets rejected as out of scope. The card
    generator's own rules allow ``./docs`` and cards in the wild carry absolute
    paths, while ``_scope_path_matches`` compares against repository-relative
    ``git diff --name-only`` output. So:

    * ``./src/a.py`` / ``src/../lib/y.py`` → ``src/a.py`` / ``lib/y.py``;
    * a trailing ``/`` is preserved (``docs/`` means "the directory");
    * an absolute path under the repo root → its repo-relative form.

    Returns ``""`` for an entry that carries no path *or* cannot name a path in a
    repository diff (absolute paths outside the repo root, ``../x`` escapes). Those
    are dropped rather than advertised: a whitelist entry no diff can match is a
    trap, and dropping it means a card that declares only such entries ends up with
    an empty whitelist and fails closed instead of looking scoped.
    """
    text = pattern.strip().strip("`").strip()
    if not text:
        return ""
    candidate = Path(text)
    if candidate.is_absolute():
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            return ""
        try:
            return resolved.relative_to(ROOT.resolve()).as_posix()
        except ValueError:
            return ""
    trailing_slash = text.endswith("/")
    parts: list[str] = []
    for part in candidate.parts:
        if part in ("", "."):
            continue
        if part == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            else:
                # Escapes the repo root: no repo diff can name this path.
                return ""
            continue
        parts.append(part)
    normalized = "/".join(parts)
    if not normalized:
        return ""
    return normalized + "/" if trailing_slash else normalized


def _allowed_files_from_in_scope(in_scope: object) -> list[str]:
    """The card's declared writable paths, normalized for the scope gate.

    T-6349: ``target_files`` *expands* globs against the filesystem, so it can be
    empty for a card that does declare scope (glob matching nothing yet, path the
    builder declines to expand, prose entries dropped). The whitelist must not
    inherit that filesystem dependency: it is the card's own declaration, so it is
    copied one-to-one with only non-path entries (e.g. "除 NOTES.md 之外的任何文件")
    removed — the same filter ``_scope_path_matches`` applies when matching.

    Every entry goes through :func:`_normalize_scope_pattern`, which is the same
    normalizer ``_scope_path_matches`` applies, so "what the worker is told is
    allowed" and "what the gate accepts" cannot drift apart.

    An empty result is meaningful: the card declares no usable path, and
    ``_enforce_card_scope`` then rejects the round instead of letting the scope
    check spin on an empty pattern list.
    """
    if not isinstance(in_scope, list):
        return []
    allowed: list[str] = []
    seen: set[str] = set()
    for item in in_scope:
        if not isinstance(item, str):
            continue
        raw = item.strip().strip("`")
        if not raw or not _looks_path_shaped(raw):
            continue
        pattern = _normalize_scope_pattern(raw)
        if not pattern or pattern in seen:
            continue
        seen.add(pattern)
        allowed.append(pattern)
    return allowed


def _build_task_packet(task_card: TaskCard, round_num: int, paths: LoopPaths | None = None) -> TaskPacket:
    in_scope = task_card.get("in_scope", [])
    target_files: list[str] = []
    seen_target_files: set[str] = set()
    root_resolved = ROOT.resolve()
    for item in in_scope:
        if not isinstance(item, str):
            continue
        pattern = item.strip()
        if not pattern:
            continue
        if not _is_safe_scope_pattern(pattern):
            _log(f"Ignoring unsafe in_scope pattern: {item!r}")
            continue

        # Absolute path patterns resolve directly (no glob). Writability was
        # already verified by _is_safe_scope_pattern.
        if Path(pattern).is_absolute():
            try:
                resolved = Path(pattern).resolve()
            except (OSError, RuntimeError):
                _log(f"Ignoring unreadable in_scope path: {item!r}")
                continue
            # A not-yet-existing file is admitted when its nearest existing
            # ancestor directory is writable (already verified by
            # _is_safe_scope_pattern), so the worker can create it. Existing
            # directories are still skipped.
            if resolved.exists() and not resolved.is_file():
                continue
            try:
                matched_path = resolved.relative_to(root_resolved).as_posix()
            except ValueError:
                matched_path = resolved.as_posix()
            if matched_path not in seen_target_files:
                target_files.append(matched_path)
                seen_target_files.add(matched_path)
            continue

        try:
            glob_matched = [p for p in ROOT.glob(pattern) if p.is_file() and _is_path_under_root(p, root_resolved)]
        except (RuntimeError, OSError, ValueError):
            _log(f"Ignoring invalid in_scope pattern: {item!r}")
            continue

        # Process each matched file with symlink target check.
        # Fall back to direct path resolution only when glob returns no matches.
        if glob_matched:
            for p in glob_matched:
                try:
                    resolved = p.resolve()
                except OSError:
                    continue  # Skip unreadable symlink target

                # Ensure resolved path is still under repo root
                if not resolved.is_relative_to(root_resolved):
                    continue

                # For symlinks, require that the resolved (target) path also matches the pattern scope
                if p.is_symlink():
                    try:
                        target_rel = resolved.relative_to(ROOT).as_posix()
                    except ValueError:
                        continue
                    # Check if target relative path matches the pattern (e.g., "src/*.py")
                    if not fnmatch.fnmatch(target_rel, pattern):
                        continue
                    matched_path = target_rel
                else:
                    matched_path = p.relative_to(ROOT).as_posix()

                if matched_path not in seen_target_files:
                    target_files.append(matched_path)
                    seen_target_files.add(matched_path)
        else:
            try:
                resolved = (ROOT / pattern).resolve()
                if not resolved.is_file():
                    continue
            except (OSError, ValueError):
                _log(f"Ignoring invalid in_scope pattern: {item!r}")
                continue
            if not resolved.is_relative_to(root_resolved):
                _log(f"Ignoring in_scope path outside repo root: {item!r}")
                continue
            rel_path = resolved.relative_to(ROOT).as_posix()
            if rel_path not in seen_target_files:
                target_files.append(rel_path)
                seen_target_files.add(rel_path)

    # 2026-11-26 实测 (T-5894): 一张卡把 7496 个文件当 target_files, 逐文件抽符号
    # 得到 89591 条, 任务包 6.3 MB, 撞上 5 MB 上限让 worker 起不来
    # (Error: task_packet.json exceeds maximum size). 符号表是提示不是清单,
    # 所以加硬预算: 最多 400 个文件, 最多 1200 条符号.
    # 标注只在真的截断时追加: 恰好够预算时不能说"其余省略" (谎报, 2026-11-26 review 指出).
    _TARGET_FILE_BUDGET = 400
    _SYMBOL_BUDGET = 1200
    omitted_files = 0
    if len(target_files) > _TARGET_FILE_BUDGET:
        omitted_files = len(target_files) - _TARGET_FILE_BUDGET
        target_files = target_files[:_TARGET_FILE_BUDGET]

    target_symbols: list[str] = []
    symbols_omitted = False
    for filepath in target_files:
        if symbols_omitted:
            break
        index_text = _function_index(ROOT / filepath)
        if index_text and index_text != "- <none>" and index_text != "- <unavailable>":
            for line in index_text.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                if len(target_symbols) >= _SYMBOL_BUDGET:
                    symbols_omitted = True
                    break
                target_symbols.append(stripped)
    if symbols_omitted:
        target_symbols.append(f"- ...(符号预算 {_SYMBOL_BUDGET} 条已满, 其余省略)")
    if omitted_files:
        target_files = [*target_files, f"- ...(另有 {omitted_files} 个 in_scope 文件未展开)"]

    constraints = task_card.get("constraints", [])
    invariants: list[str] = [c for c in constraints if isinstance(c, str)]

    acceptance_criteria = task_card.get("acceptance_criteria", [])
    acceptance_checks: list[str] = [c for c in acceptance_criteria if isinstance(c, str)]

    known_risks: list[str] = [entry["pitfall"] for entry in _load_pitfalls(paths=paths)]

    if round_num > 1:
        fix_list_data = _read_json_if_exists(_resolve_paths(paths).fix_list)
        if isinstance(fix_list_data, dict):
            fix_list = cast(FixList, fix_list_data)
            fixes = fix_list.get("fixes", [])
            if isinstance(fixes, list):
                for issue in fixes:
                    if isinstance(issue, dict):
                        severity = issue.get("severity", "?")
                        file = issue.get("file", "")
                        reason = issue.get("reason", "")
                        known_risks.append(f"[{severity}] {file}: {reason}")

    commands_to_run = [
        "uv run --group dev pytest",
        "uv run python -m py_compile src/loop_kit/orchestrator.py",
    ]

    packet: TaskPacket = {
        # T-6349: allowed_files and target_files are fed by the same card field
        # in the same function, so the whitelist the worker sees cannot drift
        # from the scope the gate enforces. Never fill this by hand.
        "allowed_files": _allowed_files_from_in_scope(in_scope),
        "target_files": target_files,
        "target_symbols": target_symbols,
        "invariants": invariants,
        "acceptance_checks": acceptance_checks,
        "known_risks": known_risks,
        "commands_to_run": commands_to_run,
    }
    return _trim_packet_to_bytes(packet)


# 条数预算保证不了体积: 1200 条符号若每条都很长, 仍可能越过 5 MB 上限
# (2026-11-26 独立验收的 R1). 这里按序列化后的真实字节再压一次, 目标取上限的
# 60%, 给 constraints/invariants 的后续增长与 prompt 渲染留余量.
_PACKET_BYTES_TARGET = 3 * 1024 * 1024


def _packet_bytes(packet: TaskPacket) -> int:
    """按**落盘口径**量体积: 必须与 `task_packet_path.write_text` 那行完全一致.

    2026-11-26 第三轮独立验收 (B4): 上一版量的是紧凑 dumps, 而落盘用
    `indent=2` + 尾换行. 缩进对短视频条目的放大幅度最大 (L=1 时 4.00x),
    于是存在"紧凑 <=3 MiB 未剪枝 / 落盘 >5 MB 被拒"的失败带, 形态与 T-5894
    原始故障一字不差. 量同口径即闭合.
    """
    return len((json.dumps(packet, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


# 可剪字段, 按"信息价值/体积"从低到高收敛: 符号索引最冗余, 文件清单次之,
# 然后是验收检查与风险提示, 不变量最后. target_files 为空会让 worker 失去落点,
# 所以它排在 acceptance_checks 之前但不会先于符号被砍光.
_TRIM_ORDER = ("target_symbols", "target_files", "acceptance_checks", "known_risks", "invariants")


def _trim_packet_to_bytes(packet: TaskPacket, target: int | None = None) -> TaskPacket:
    """字节级兜底: 保证返回包的序列化字节 <= target.

    约定 (2026-11-26 独立验收 B1): 这个函数**必须封闭** -- 任何字段变大都不能
    让包越界. 上一版只折半 target_symbols/target_files, 卡里的 acceptance_criteria
    被重复装载时可把包顶到 5 MB 以上, 与 T-5894 原始故障一字不差.

    收敛策略: 按 _TRIM_ORDER 逐字段折半 (每轮至少少一半, 故轮数 <= log2(n)+1),
    每次都累计真实丢弃数; 全部字段砍空仍超限则抛 ConfigError -- 明确失败而不是
    写出一个会被下游拒收的超限文件.
    """
    limit = _PACKET_BYTES_TARGET if target is None else target
    if _packet_bytes(packet) <= limit:
        return packet

    dropped: dict[str, int] = {}
    for key in _TRIM_ORDER:
        if _packet_bytes(packet) <= limit:
            break
        values = packet[key]  # type: ignore[literal-required]
        while _packet_bytes(packet) > limit and values:
            keep = len(values) // 2
            dropped[key] = dropped.get(key, 0) + (len(values) - keep)
            values = values[:keep]
            packet[key] = values  # type: ignore[literal-required]
        if dropped.get(key):
            packet[key] = [  # type: ignore[literal-required]
                *values,
                f"- ...(字节预算收紧, 另略去 {dropped[key]} 条 {key})",
            ]

    size = _packet_bytes(packet)
    if size > limit:
        raise ConfigError(
            f"task_packet cannot fit byte budget ({size} bytes > {limit} bytes) "
            "even after trimming every trimmable field"
        )
    return packet


def _function_index(path: Path) -> str:
    global _function_index_cache
    try:
        stat = path.stat()
    except OSError:
        return "- <unavailable>"

    key = (stat.st_mtime_ns, stat.st_size)
    if _function_index_cache is not None and _function_index_cache[0] == key:
        return _function_index_cache[1]

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return "- <unavailable>"

    entries: list[str] = []
    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.lstrip()
        if stripped.startswith(("def ", "async def ", "class ")):
            entries.append(f"- L{line_no}: {stripped}")

    result = "- <none>" if not entries else "\n".join(entries)
    _function_index_cache = (key, result)
    return result


def _render_plan_patch_contract(task_card: TaskCard) -> str:
    """Render the plan-patch whitelist contract (PM #3263 D4).

    Active only for ``mode == "patch"``. Pure string concatenation — no
    ``.format()`` — so whitelist content can never be interpreted as template
    syntax. This section is a behavior guide for the worker; the deterministic
    hard gate is ``_verify_plan_patch_scope`` (fail-closed, D5).
    """
    if task_card.get("mode") != "patch":
        return ""
    plan_patch = task_card.get("plan_patch")
    if not isinstance(plan_patch, dict):
        return ""
    allowed_files = plan_patch.get("allowed_files")
    if not isinstance(allowed_files, list):
        return ""
    lines = ["=== PLAN PATCH CONTRACT ==="]
    lines.append("allowed_files (whitelist):")
    for item in allowed_files:
        if isinstance(item, str) and item.strip():
            lines.append("- " + item)
    allowed_anchors = plan_patch.get("allowed_anchors")
    if isinstance(allowed_anchors, list) and allowed_anchors:
        lines.append("allowed_anchors:")
        for anchor in allowed_anchors:
            if not isinstance(anchor, dict):
                continue
            anchor_file = anchor.get("file")
            if not isinstance(anchor_file, str) or not anchor_file.strip():
                continue
            if isinstance(anchor.get("line"), int) and not isinstance(anchor.get("line"), bool):
                lines.append("- " + anchor_file + ":" + str(anchor["line"]))
            elif isinstance(anchor.get("heading"), str) and anchor["heading"].strip():
                lines.append("- " + anchor_file + ":heading=" + anchor["heading"].strip())
    forbid_new_files = plan_patch.get("forbid_new_files", True)
    lines.append("forbid_new_files: " + str(bool(forbid_new_files)).lower())
    lines.append("You MUST NOT modify any file outside the allowed_files whitelist.")
    lines.append("You MUST NOT modify sections of the plan file beyond the allowed_anchors.")
    if forbid_new_files is not False:
        lines.append("You MUST NOT create new files outside the whitelist.")
    lines.append("Violations are rejected by post-verification and are NOT retried (fail-closed).")
    return "\n".join(lines) + "\n"


def _render_task_card_section(task_card: TaskCard) -> str:
    lanes_raw = task_card.get("lanes")
    lanes_lines: list[str] = []
    if isinstance(lanes_raw, list):
        for lane in lanes_raw:
            if isinstance(lane, dict):
                lanes_lines.append(json.dumps(lane, ensure_ascii=False))
    ctx_files = _resolve_context_files_safe(task_card.get("context_files", []), ROOT)
    ctx_file_lines = _as_prompt_list([_display_path(p) for p in ctx_files])
    section = (
        "=== TASK CARD ===\n"
        f"goal: {task_card.get('goal', '<none>')}\n"
        "in_scope:\n"
        f"{_as_prompt_list(task_card.get('in_scope'))}\n"
        "out_of_scope:\n"
        f"{_as_prompt_list(task_card.get('out_of_scope'))}\n"
        "acceptance_criteria:\n"
        f"{_as_prompt_list(task_card.get('acceptance_criteria'))}\n"
        "depends_on:\n"
        f"{_as_prompt_list(task_card.get('depends_on'))}\n"
        "lanes:\n"
        f"{_as_prompt_list(lanes_lines)}\n"
        "constraints:\n"
        f"{_as_prompt_list(task_card.get('constraints'))}\n"
        "context_files:\n"
        f"{ctx_file_lines}\n"
    )
    # PM #3263 D4: the plan-patch contract rides the task-card section as a
    # dynamic append — DEFAULT_WORKER_PROMPT_TEMPLATE and the materialized
    # template file stay untouched (#3135 byte-level acceptance preserved).
    contract = _render_plan_patch_contract(task_card)
    if contract:
        section += "\n" + contract
    # T-5645: an AC the worker cannot execute must be visible, not silently scored.
    unexec_warning = _unexecutable_acceptance_warning(_unexecutable_acceptance(task_card))
    if unexec_warning:
        section += "\n" + unexec_warning + "\n"
    return section


def _render_context_files_section(task_card: TaskCard) -> str:
    """Render the resolved `context_files` contents as a post-appended prompt section.

    MUST NOT be placed into the template context dict: file contents may contain
    '{'/'}' which would break str.format() in _render_prompt_template. Instead callers
    append this section to the fully-rendered prompt string AFTER .format() runs.
    """
    cf = task_card.get("context_files", [])
    if not isinstance(cf, list) or not cf:
        return ""
    paths = _resolve_context_files_safe(cf, ROOT)
    if not paths:
        return ""
    blocks: list[str] = []
    for p in paths:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            _log(f"context_files: cannot read {p}")
            continue
        if len(text) > 20000:
            text = text[:20000] + "\n...[truncated]..."
        blocks.append(f"--- context_file: {_display_path(p)} ---\n{text}\n--- end context_file ---")
    return "\n\n=== CONTEXT FILES ===" + "\n\n".join(blocks)


def _render_quickstart_context_section(task_card: TaskCard) -> str:
    return (
        "project_baseline:\n"
        "- Core owner: src/loop_kit/orchestrator.py (single-file orchestrator architecture)\n"
        "- Wrappers: src/loop_kit/cli.py, src/loop_kit/__main__.py, src/loop_kit/__init__.py\n"
        "- Primary tests: tests/test_orchestrator.py, tests/test_integration.py\n"
        "execution_constraints:\n"
        "- state.json is the single source of truth between outer and inner processes\n"
        "- JSON writes use UTF-8 with ensure_ascii=False and indent=2\n"
        "- Extend backends through register_backend() instead of dispatch rewrites\n"
        f"task_goal: {task_card.get('goal', '<none>')}\n"
        "task_constraints:\n"
        f"{_as_prompt_list(task_card.get('constraints'))}\n"
    )


def _handoff_round_from_filename(path: Path, role: str) -> int | None:
    prefix = f"{role}_r"
    suffix = ".json"
    name = path.name
    if not name.startswith(prefix) or not name.endswith(suffix):
        return None
    token = name[len(prefix) : -len(suffix)]
    if not token.isdigit():
        return None
    return int(token)


def _latest_handoff_entry(
    task_id: str,
    role: str,
    *,
    before_round: int,
    paths: LoopPaths | None = None,
) -> dict | None:
    if before_round <= 1:
        return None
    handoff_dir = _task_handoff_dir(task_id, paths=paths)
    if not handoff_dir.is_dir():
        return None
    latest_round: int | None = None
    latest_data: dict | None = None
    for path in sorted(handoff_dir.glob(f"{role}_r*.json")):
        round_num = _handoff_round_from_filename(path, role)
        if round_num is None or round_num >= before_round:
            continue
        data = _read_json_if_exists(path)
        if not isinstance(data, dict):
            continue
        if data.get("task_id") != task_id:
            continue
        if data.get("role") != role:
            continue
        if latest_round is None or round_num > latest_round:
            latest_round = round_num
            latest_data = data
    return latest_data


def _render_handoff_context_section(task_id: str, round_num: int, paths: LoopPaths | None = None) -> str:
    records: list[tuple[str, dict]] = []
    for role in _SESSION_ROLES:
        data = _latest_handoff_entry(task_id, role, before_round=round_num, paths=paths)
        if isinstance(data, dict):
            records.append((role, data))
    if not records:
        return "- <none>"

    rendered: list[str] = []
    for role, data in records:
        rendered.extend(
            [
                f"role: {role}",
                f"round: {data.get('round', '<none>')}",
                "done:",
                _as_prompt_list(data.get("done")),
                "open_questions:",
                _as_prompt_list(data.get("open_questions")),
                "next_actions:",
                _as_prompt_list(data.get("next_actions")),
                "evidence:",
                _as_prompt_list(data.get("evidence")),
                "must_read_files:",
                _as_prompt_list(data.get("must_read_files")),
                "",
            ]
        )
    if rendered and rendered[-1] == "":
        rendered.pop()
    return "\n".join(rendered)


def _string_list(items: object) -> list[str]:
    if not isinstance(items, list):
        return []
    result: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text:
            result.append(text)
    return result


def _issue_file_list(items: object) -> list[str]:
    if not isinstance(items, list):
        return []
    result: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        file_path = str(item.get("file", "")).strip()
        if file_path and file_path not in result:
            result.append(file_path)
    return result


def _write_handoff_artifact(
    *,
    task_id: str,
    role: str,
    round_num: int,
    done: list[str],
    open_questions: list[str],
    next_actions: list[str],
    evidence: list[str],
    must_read_files: list[str],
    paths: LoopPaths | None = None,
) -> Path:
    handoff_dir = _task_handoff_dir(task_id, paths=paths)
    handoff_dir.mkdir(parents=True, exist_ok=True)
    target = handoff_dir / f"{role}_r{round_num}.json"
    payload = {
        "task_id": task_id,
        "role": role,
        "round": round_num,
        "created_at": _ts(),
        "done": done,
        "open_questions": open_questions,
        "next_actions": next_actions,
        "evidence": evidence,
        "must_read_files": must_read_files,
    }
    _atomic_write_json(target, payload)
    return target


def _persist_worker_handoff(
    *,
    task_id: str,
    round_num: int,
    work: WorkReport,
    paths: LoopPaths | None = None,
) -> None:
    tests_summary = _tests_summary(work.get("tests", []))
    notes = str(work.get("notes", "")).strip()
    head_sha = str(work.get("head_sha", "")).strip()
    files_changed = _string_list(work.get("files_changed"))
    done = [f"Worker produced work_report.json for round {round_num}."]
    if head_sha:
        done.append(f"Head commit: {head_sha}")
    if notes:
        done.append(f"Worker notes: {notes}")
    evidence = [
        (
            f"tests_total={tests_summary['total']} pass={tests_summary['pass']} "
            f"fail={tests_summary['fail']} other={tests_summary['other']}"
        ),
        f"files_changed_count={len(files_changed)}",
    ]
    if files_changed:
        evidence.append("files_changed=" + ", ".join(files_changed))
    _write_handoff_artifact(
        task_id=task_id,
        role="worker",
        round_num=round_num,
        done=done,
        open_questions=[],
        next_actions=["Reviewer validates review_request.json against acceptance criteria and constraints."],
        evidence=evidence,
        must_read_files=files_changed,
        paths=paths,
    )


def _persist_reviewer_handoff(
    *,
    task_id: str,
    round_num: int,
    review: ReviewReport,
    paths: LoopPaths | None = None,
) -> None:
    decision = str(review.get("decision", "")).strip() or "changes_required"
    blocking = review.get("blocking_issues", [])
    non_blocking = _string_list(review.get("non_blocking_suggestions"))
    done = [f"Reviewer decision for round {round_num}: {decision}."]
    evidence = [f"blocking_issues={len(blocking) if isinstance(blocking, list) else 0}"]
    if decision == "approve":
        next_actions = ["No further implementation changes required for this task."]
    else:
        next_actions = ["Worker must address all blocking issues in fix_list.json in the next round."]
    must_read_files = _issue_file_list(blocking)
    _write_handoff_artifact(
        task_id=task_id,
        role="reviewer",
        round_num=round_num,
        done=done,
        open_questions=non_blocking,
        next_actions=next_actions,
        evidence=evidence,
        must_read_files=must_read_files,
        paths=paths,
    )


def _render_prior_round_context_section(round_num: int, paths: LoopPaths | None = None) -> str | None:
    if round_num <= 1:
        return None
    resolved_paths = _resolve_paths(paths)
    work_data = _read_json_if_exists(resolved_paths.work_report)
    review_data = _read_json_if_exists(resolved_paths.review_report)
    if not isinstance(work_data, dict) or not isinstance(review_data, dict):
        return None
    work = cast(WorkReport, work_data)
    review = cast(ReviewReport, review_data)

    blocking = review.get("blocking_issues", [])
    if isinstance(blocking, list) and blocking:
        blocking_summary = "\n".join(
            f"- [{issue.get('severity', '?')}] {issue.get('file', '')}: {issue.get('reason', '')}"
            for issue in blocking
            if isinstance(issue, dict)
        )
        if not blocking_summary:
            blocking_summary = "- <none>"
    else:
        blocking_summary = "- <none>"

    return (
        "=== PRIOR ROUND CONTEXT ===\n"
        f"prior_round_notes: {work.get('notes', '')}\n"
        "prior_round_files_changed:\n"
        f"{_as_prompt_list(work.get('files_changed'))}\n"
        "prior_review_blocking_issues:\n"
        f"{blocking_summary}\n"
        "prior_review_non_blocking:\n"
        f"{_as_prompt_list(review.get('non_blocking_suggestions'))}\n"
    )


DEFAULT_WORKER_PROMPT_TEMPLATE = (
    "Role: code-writer worker for PM loop.\n"
    "Current task_id: {task_id}, round: {round_num}, run_id: {run_id}.\n"
    "Execute the contract below and only finish after writing {work_report_path}.\n\n"
    "=== BEGIN AGENTS.md ===\n"
    "{agents_md}\n"
    "=== END AGENTS.md ===\n\n"
    "=== BEGIN docs/roles/code-writer.md ===\n"
    "{role_md}\n"
    "=== END docs/roles/code-writer.md ===\n\n"
    "=== BEGIN FUNCTION INDEX: {orchestrator_path} ===\n"
    "{function_index}\n"
    "=== END FUNCTION INDEX ===\n\n"
    "=== QUICKSTART CONTEXT ===\n{quickstart_section}\n\n"
    "=== HANDOFF CONTEXT ===\n{handoff_section}\n\n"
    "=== KNOWLEDGE ===\n{knowledge_section}\n\n"
    "=== SKILL LOADING ===\n"
    "Skill tools are available in this session. Before executing the task:\n"
    "1. Open the runtime skill index: /home/gw/opt/copilot-agents/skills/index.md\n"
    "2. Match the task against the index 'When to use' descriptions.\n"
    "3. On a match, load the skill with the skill tool, e.g. skill(name='mcnp6-modeling')\n"
    "   for MCNP input work, or skill(name='fusion-statistics') for statistical reporting.\n"
    "4. No match -> skip this section; do not invent or force a skill.\n"
    "5. Skill loading permission is pre-granted (permission.skill['*']='allow'); no approval prompt is expected.\n"
    "6. Do not copy the index content into the work report; loading the skill is enough.\n\n"
    "=== TASK PACKET ===\n{task_packet_section}\n\n"
    "{task_card_section}{prior_context_section}"
    "\n\n=== POST-EXECUTION PHYSICAL QUANTITY VERIFICATION ===\n"
    "After writing the work report but before delivering, run:\n"
    "  python3 /home/gw/opt/copilot-agents/scripts/benchmark_physical_quantities.py \\\n"
    "    --extract-from-text <your-work-report-content>\n"
    "\n"
    "If FAIL for any quantity → STOP. Do not deliver. Fix the value.\n"
    "If PASS for all → proceed to delivery.\n"
    "If script not available → note [PHYSICAL VERIFICATION SKIPPED] in work report.\n"
)


DEFAULT_REVIEWER_PROMPT_TEMPLATE = (
    "Role: reviewer for PM loop.\n"
    "Current task_id: {task_id}, round: {round_num}, run_id: {run_id}.\n"
    "Execute the contract below and only finish after writing {review_report_path}.\n\n"
    "=== HANDOFF CONTEXT ===\n{handoff_section}\n\n"
    "=== BEGIN docs/roles/reviewer.md ===\n"
    "{role_md}\n"
    "=== END docs/roles/reviewer.md ===\n"
)


def _render_prompt_template(
    *,
    template_path: Path,
    context: dict[str, str],
) -> str:
    template_text = _read_text_optional(template_path)
    if template_text is None:
        raise RuntimeError(
            f"Missing required prompt template: {_display_path(template_path)}. Run 'loop init' to create it."
        )
    try:
        return template_text.format(**context)
    except (KeyError, ValueError) as e:
        raise RuntimeError(f"Invalid prompt template at {_display_path(template_path)}: {e}") from e


def _read_required_text(path: Path, *, label: str) -> str:
    text = _read_text_optional(path)
    if text:
        return text
    raise RuntimeError(f"Missing required {label}: {_display_path(path)}. Create this file and re-run.")


def _read_text_with_default(project_path: Path, default_filename: str) -> str:
    project_text = _read_text_optional(project_path)
    if project_text:
        return project_text

    fallback_path = Path(__file__).resolve().parent / "defaults" / default_filename
    default_text: str | None = None

    try:
        default_resource = importlib.resources.files("loop_kit.defaults").joinpath(default_filename)
        default_text = default_resource.read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, OSError):
        default_text = _read_text_optional(fallback_path)

    if default_text:
        return default_text

    raise RuntimeError(
        "Missing default prompt context content: "
        f"{default_filename} (project override missing at {_display_path(project_path)})."
    )


def _render_fix_list_section(round_num: int, paths: LoopPaths | None = None) -> str:
    _ = round_num
    fix_list_data = _read_json_if_exists(_resolve_paths(paths).fix_list)
    if not isinstance(fix_list_data, dict):
        return "- <none>"
    fix_list = cast(FixList, fix_list_data)
    fixes = fix_list.get("fixes", [])
    if not isinstance(fixes, list) or not fixes:
        return "- <none>"
    lines = []
    for issue in fixes:
        if not isinstance(issue, dict):
            continue
        severity = issue.get("severity", "?")
        file = issue.get("file", "")
        reason = issue.get("reason", "")
        lines.append(f"- [{severity}] {file}: {reason}")
    return "\n".join(lines) if lines else "- <none>"


def _render_task_packet_section(paths: LoopPaths | None = None) -> str:
    packet_data = _read_json_if_exists(_resolve_paths(paths).task_packet)
    if not isinstance(packet_data, dict):
        return "- <none>"
    packet = cast(TaskPacket, packet_data)
    resolved_paths = _resolve_paths(paths)
    task_card_data = _read_json_if_exists(resolved_paths.task_card)
    task_card = task_card_data if isinstance(task_card_data, dict) else None
    lines = []
    # T-6349: allowed_files is the whitelist the gate enforces (card in_scope,
    # same source as target_files). It leads the section so the worker reads it
    # before the expansion.
    #
    # Three states, deliberately distinguished (round-1 review): a packet written
    # before allowed_files existed must not be rendered as "this card declares
    # nothing" — that would print a fail-closed warning about a perfectly live
    # card. When the packet has no key, derive the list from the task card; if
    # even that is unreadable, say "unknown" instead of guessing a verdict.
    card_patterns = (
        _allowed_files_from_in_scope(task_card.get("in_scope")) if task_card is not None else None
    )
    if "allowed_files" in packet:
        allowed_files = list(packet.get("allowed_files") or [])
        allowed_note = ""
        allowed_known = True
    elif card_patterns is not None:
        allowed_files = list(card_patterns)
        allowed_note = " (from the task card; this packet predates allowed_files)"
        allowed_known = True
    else:
        allowed_files = []
        allowed_note = ""
        allowed_known = False
    if not allowed_known:
        lines.append(
            "allowed_files (whitelist):\n"
            "- <unknown: this packet predates allowed_files and no task card was readable>"
        )
    elif allowed_files:
        lines.append(f"allowed_files (whitelist){allowed_note}:\n{_as_prompt_list(allowed_files)}")
    else:
        lines.append(
            "allowed_files (whitelist):\n- <none>\n"
            "WARNING: this card declares no usable in_scope path. Do not change any "
            "file: the scope gate fails this round (fail-closed)."
        )
    target_files = packet.get("target_files", [])
    lines.append(f"target_files:\n{_as_prompt_list(target_files)}")
    target_symbols = packet.get("target_symbols", [])
    lines.append(f"target_symbols:\n{_as_prompt_list(target_symbols)}")
    invariants = packet.get("invariants", [])
    lines.append(f"invariants:\n{_as_prompt_list(invariants)}")
    acceptance_checks = packet.get("acceptance_checks", [])
    lines.append(f"acceptance_checks:\n{_as_prompt_list(acceptance_checks)}")
    known_risks = packet.get("known_risks", [])
    lines.append(f"known_risks:\n{_as_prompt_list(known_risks)}")
    commands_to_run = packet.get("commands_to_run", [])
    lines.append(f"commands_to_run:\n{_as_prompt_list(commands_to_run)}")
    return "\n\n".join(lines)


def _build_prompt(header: str, sections: list[tuple[str, str]]) -> str:
    parts = [header]
    for title, content in sections:
        if title:
            parts.append(f"{title}\n{content}")
        else:
            parts.append(content)
    return "\n\n".join(parts)


def _join_prompt_sections(sections: list[tuple[str, str]]) -> str:
    parts = []
    for title, content in sections:
        parts.append(f"{title}\n{content}")
    return "\n\n".join(parts)


def _build_prompt_sections(task_id: str, round_num: int, paths: LoopPaths | None = None) -> list[tuple[str, str]]:
    resolved_paths = _resolve_paths(paths)
    role_text = _read_text_with_default(
        ROOT / "docs" / "roles" / "code-writer.md",
        "code_writer_md_default.txt",
    )
    task_packet_section = _render_task_packet_section(paths=resolved_paths)
    task_card_data = _read_json_if_exists(resolved_paths.task_card)
    task_card = cast(TaskCard, task_card_data) if isinstance(task_card_data, dict) else cast(TaskCard, {})
    knowledge_section = _render_knowledge_section(task_id, round_num, task_card, paths=resolved_paths)
    handoff_section = _render_handoff_context_section(task_id, round_num, paths=resolved_paths)

    sections: list[tuple[str, str]] = []

    if round_num == 1:
        agents_text = _read_text_with_default(
            ROOT / "AGENTS.md",
            "agents_md_default.txt",
        )
        orchestrator_path = ROOT / "src" / "loop_kit" / "orchestrator.py"
        task_card_section = _render_task_card_section(task_card)
        quickstart_section = _render_quickstart_context_section(task_card)
        prior_context_section = _render_prior_round_context_section(round_num, paths=resolved_paths)

        sections = [
            ("=== BEGIN AGENTS.md ===", f"{agents_text}\n=== END AGENTS.md ==="),
            ("=== BEGIN docs/roles/code-writer.md ===", f"{role_text}\n=== END docs/roles/code-writer.md ==="),
            (
                "=== BEGIN FUNCTION INDEX: " + _display_path(orchestrator_path) + " ===",
                f"{_function_index(orchestrator_path)}\n=== END FUNCTION INDEX ===",
            ),
            ("=== QUICKSTART CONTEXT ===", quickstart_section),
            ("=== HANDOFF CONTEXT ===", handoff_section),
            ("=== KNOWLEDGE ===", knowledge_section),
            ("=== TASK PACKET ===", task_packet_section),
        ]
        if task_card_section and task_card_section != "- <none>":
            sections.append(("=== TASK CARD ===", task_card_section))
        if prior_context_section:
            lines = prior_context_section.split("\n", 1)
            sections.append((lines[0], lines[1] if len(lines) > 1 else ""))
    else:
        fix_list_section = _render_fix_list_section(round_num, paths=resolved_paths)
        prior_context_section = _render_prior_round_context_section(round_num, paths=resolved_paths)

        sections = [
            ("=== BEGIN docs/roles/code-writer.md ===", f"{role_text}\n=== END docs/roles/code-writer.md ==="),
            ("=== HANDOFF CONTEXT ===", handoff_section),
            ("=== KNOWLEDGE ===", knowledge_section),
            ("=== TASK PACKET ===", task_packet_section),
            (f"=== FIX LIST (round {round_num}) ===", f"fixes:\n{fix_list_section}"),
        ]
    preflight_policy_parts = _load_preflight_policy(paths=resolved_paths)
    preflight_text = _apply_preflight_to_prompt(preflight_policy_parts)
    if preflight_text:
        sections.append(("=== PREFLIGHT ===", preflight_text))
    if prior_context_section:
        lines = prior_context_section.split("\n", 1)
        sections.append((lines[0], lines[1] if len(lines) > 1 else ""))

    return sections


def _worker_prompt(
    task_id: str,
    round_num: int,
    run_id: str | None = None,
    paths: LoopPaths | None = None,
) -> str:
    resolved_paths = _resolve_paths(paths)
    effective_run_id = _normalize_run_id(run_id) or _current_feed_run_id() or "<missing-run-id>"
    template_path = _worker_prompt_template_path(paths=resolved_paths)
    template_text = _read_text_optional(template_path)
    if template_text is not None:
        include_cold_start_context = round_num == 1
        agents_text = (
            _read_text_with_default(
                ROOT / "AGENTS.md",
                "agents_md_default.txt",
            )
            if include_cold_start_context
            else "<warm session: AGENTS.md omitted>"
        )
        role_text = _read_text_with_default(
            ROOT / "docs" / "roles" / "code-writer.md",
            "code_writer_md_default.txt",
        )
        orchestrator_path = ROOT / "src" / "loop_kit" / "orchestrator.py"
        task_card_data = _read_json_if_exists(resolved_paths.task_card)
        task_card = cast(TaskCard, task_card_data) if isinstance(task_card_data, dict) else cast(TaskCard, {})
        task_card_section = _render_task_card_section(task_card) if include_cold_start_context else ""
        prior_context_section = _render_prior_round_context_section(round_num, paths=resolved_paths)
        quickstart_section = (
            _render_quickstart_context_section(task_card)
            if include_cold_start_context
            else "- warm session path; quickstart context is intentionally omitted"
        )
        handoff_section = _render_handoff_context_section(task_id, round_num, paths=resolved_paths)
        knowledge_section = _render_knowledge_section(task_id, round_num, task_card, paths=resolved_paths)
        task_packet_section = _render_task_packet_section(paths=resolved_paths)
        preflight_policy = _load_preflight_policy(paths=resolved_paths)
        preflight_section = _apply_preflight_to_prompt(preflight_policy)
        context = {
            "task_id": task_id,
            "round_num": str(round_num),
            "run_id": effective_run_id,
            "work_report_path": _display_path(resolved_paths.work_report),
            "agents_md": agents_text,
            "role_md": role_text,
            "orchestrator_path": _display_path(orchestrator_path),
            "function_index": (
                _function_index(orchestrator_path)
                if include_cold_start_context
                else "<warm session: function index omitted>"
            ),
            "quickstart_section": quickstart_section,
            "handoff_section": handoff_section,
            "knowledge_section": knowledge_section,
            "task_packet_section": task_packet_section,
            "preflight_section": preflight_section,
            "task_card_section": task_card_section,
            "prior_context_section": prior_context_section or "",
        }
        rendered = _render_prompt_template(template_path=template_path, context=context)
        # context_files content must be appended AFTER str.format() (it may contain {/}).
        rendered = rendered + _render_context_files_section(task_card)
        if f"run_id: {effective_run_id}" in rendered:
            return rendered
        return rendered.rstrip() + f"\n\n=== RUN CONTEXT ===\nrun_id: {effective_run_id}\n"

    header = (
        f"Role: code-writer worker for PM loop.\n"
        f"Current task_id: {task_id}, round: {round_num}, run_id: {effective_run_id}.\n"
        f"Execute the contract below and only finish after writing {_display_path(resolved_paths.work_report)}."
    )
    sections = _build_prompt_sections(task_id, round_num, paths=resolved_paths)
    result = header + "\n\n" + _join_prompt_sections(sections)
    _task_card_data = _read_json_if_exists(resolved_paths.task_card)
    _task_card = cast(TaskCard, _task_card_data) if isinstance(_task_card_data, dict) else cast(TaskCard, {})
    result = result + _render_context_files_section(_task_card)
    if round_num > 1 and not _render_prior_round_context_section(round_num, paths=resolved_paths):
        result += "\n\n"
    return result


def _reviewer_prompt_with_report_path(
    task_id: str,
    round_num: int,
    *,
    run_id: str | None = None,
    review_report_path: Path,
    paths: LoopPaths | None = None,
) -> str:
    resolved_paths = _resolve_paths(paths)
    effective_run_id = _normalize_run_id(run_id) or _current_feed_run_id() or "<missing-run-id>"
    role_text = _read_text_with_default(
        ROOT / "docs" / "roles" / "reviewer.md",
        "reviewer_md_default.txt",
    )
    context = {
        "task_id": task_id,
        "round_num": str(round_num),
        "run_id": effective_run_id,
        "agents_md": "",
        "role_md": role_text,
        "task_card_section": "",
        "prior_context_section": "",
        "handoff_section": _render_handoff_context_section(task_id, round_num, paths=resolved_paths),
        "review_report_path": _display_path(review_report_path),
    }
    rendered = _render_prompt_template(
        template_path=_reviewer_prompt_template_path(paths=resolved_paths),
        context=context,
    )
    if f"run_id: {effective_run_id}" in rendered:
        return rendered
    return rendered.rstrip() + f"\n\n=== RUN CONTEXT ===\nrun_id: {effective_run_id}\n"


def _reviewer_prompt(
    task_id: str,
    round_num: int,
    run_id: str | None = None,
    paths: LoopPaths | None = None,
) -> str:
    resolved_paths = _resolve_paths(paths)
    return _reviewer_prompt_with_report_path(
        task_id,
        round_num,
        run_id=run_id,
        review_report_path=resolved_paths.review_report,
        paths=resolved_paths,
    )


def _lane_reviewer_dispatch_role_name(lane_id: str) -> str:
    lane_component = _safe_git_component(lane_id, fallback_prefix="lane")
    return f"reviewer_lane_{lane_component}"


def _lane_reviewer_prompt(
    *,
    task_id: str,
    round_num: int,
    run_id: str,
    lane_id: str,
    lane_cwd: Path,
    lane_review_request_path: Path,
    lane_review_report_path: Path,
    paths: LoopPaths | None = None,
) -> str:
    resolved_paths = _resolve_paths(paths)
    base_prompt = _reviewer_prompt_with_report_path(
        task_id,
        round_num,
        run_id=run_id,
        review_report_path=lane_review_report_path,
        paths=resolved_paths,
    )
    lane_context = (
        "=== LANE REVIEW CONTEXT ===\n"
        f"lane_id: {lane_id}\n"
        f"lane_review_cwd: {_display_path(lane_cwd)}\n"
        f"lane_review_request_path: {_display_path(lane_review_request_path)}\n"
        f"lane_review_report_path: {_display_path(lane_review_report_path)}\n"
        "lane_review_input_source: Read lane_review_request_path as the authoritative request for this lane.\n"
        "lane_review_scope: pre-integration reviewer gate for this lane only\n"
    )
    return f"{base_prompt}\n\n{lane_context}"


# ── state ───────────────────────────────────────────────────────────
STATE_SCHEMA_VERSION = 1
STATE_IDLE = "idle"
STATE_AWAITING_WORK = "awaiting_work"
STATE_AWAITING_REVIEW = "awaiting_review"
STATE_DONE = "done"
TASK_STATUS_IN_PROGRESS = "in_progress"
TASK_STATUS_DONE = "done"
TASK_STATUS_BLOCKED = "blocked"
_DEPENDENCY_FIELDS = ("depends_on", "dependencies")
_LANE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_WINDOWS_ABSOLUTE_PATH_PATTERN = re.compile(r"^[A-Za-z]:")
_PATH_SEPARATOR_PATTERN = re.compile(r"[\\/]+")
_OWNER_PATH_GLOB_CHARS = frozenset("*?[]")
TRANSITION_KIND_NORMAL = "normal"
TRANSITION_KIND_RETRY = "retry"
TRANSITION_KIND_TIMEOUT = "timeout"
TRANSITION_KIND_ERROR = "error"
STATE_TRIGGER_BOOTSTRAP = "bootstrap"
STATE_TRIGGER_PREPARE_ROUND = "prepare_round"
STATE_TRIGGER_WORKER_COMPLETED = "worker_completed"
STATE_TRIGGER_WORKER_NO_CHANGE_SUCCESS = "worker_no_change_success"
STATE_TRIGGER_WORKER_TIMEOUT = "worker_timeout"
STATE_TRIGGER_REVIEWER_APPROVED = "reviewer_approved"
STATE_TRIGGER_REVIEWER_CHANGES_REQUIRED = "reviewer_changes_required"
STATE_TRIGGER_REVIEWER_TIMEOUT = "reviewer_timeout"
STATE_TRIGGER_MAX_ROUNDS_EXHAUSTED = "max_rounds_exhausted"
STATE_TRIGGER_TERMINAL_ERROR = "terminal_error"

TransitionKind = Literal[
    "normal",
    "retry",
    "timeout",
    "error",
]


@dataclass(frozen=True, slots=True)
class _StateDescriptor:
    name: str
    handler: str
    handler_fn: Callable[..., None] | None
    terminal: bool
    description: str


@dataclass(frozen=True, slots=True)
class _StateTransitionRule:
    trigger: str
    source_states: tuple[str, ...]
    target_state: str
    transition_kind: TransitionKind = TRANSITION_KIND_NORMAL
    round_delta: int = 0
    default_updates: tuple[tuple[str, object], ...] = ()
    clear_keys: tuple[str, ...] = ()
    required_post_keys: tuple[str, ...] = ()
    forbidden_post_keys: tuple[str, ...] = ()


STATE_DESCRIPTORS: dict[str, _StateDescriptor] = {
    STATE_IDLE: _StateDescriptor(
        name=STATE_IDLE,
        handler="_run_multi_round_via_subprocess",
        handler_fn=None,
        terminal=False,
        description="Loop has no active task contract.",
    ),
    STATE_AWAITING_WORK: _StateDescriptor(
        name=STATE_AWAITING_WORK,
        handler="_run_single_round(worker)",
        handler_fn=None,
        terminal=False,
        description="Worker action required for the current round.",
    ),
    STATE_AWAITING_REVIEW: _StateDescriptor(
        name=STATE_AWAITING_REVIEW,
        handler="_run_single_round(reviewer)",
        handler_fn=None,
        terminal=False,
        description="Reviewer action required for the current round.",
    ),
    STATE_DONE: _StateDescriptor(
        name=STATE_DONE,
        handler="_run_multi_round_via_subprocess(exit)",
        handler_fn=None,
        terminal=True,
        description="Terminal state for approved/blocked/error outcomes.",
    ),
}

STATE_ALIASES: dict[str, str] = {
    "task_ready": STATE_AWAITING_WORK,
    "work_done": STATE_AWAITING_REVIEW,
    "review_done": STATE_DONE,
}


def _normalize_state_for_transition(value: object) -> str:
    if isinstance(value, str):
        if value in STATE_DESCRIPTORS:
            return value
        alias = STATE_ALIASES.get(value)
        if alias is not None:
            return alias
    return STATE_IDLE


def _normalized_state_name_from_persisted(state: dict) -> str:
    return _normalize_state_for_transition(state.get("state"))


STATE_TRANSITIONS: dict[str, _StateTransitionRule] = {
    STATE_TRIGGER_BOOTSTRAP: _StateTransitionRule(
        trigger=STATE_TRIGGER_BOOTSTRAP,
        source_states=(STATE_IDLE, STATE_DONE, STATE_AWAITING_WORK, STATE_AWAITING_REVIEW),
        target_state=STATE_AWAITING_WORK,
        clear_keys=tuple(_STALE_STATE_RESET_KEYS),
    ),
    STATE_TRIGGER_PREPARE_ROUND: _StateTransitionRule(
        trigger=STATE_TRIGGER_PREPARE_ROUND,
        source_states=(STATE_AWAITING_WORK, STATE_AWAITING_REVIEW, STATE_DONE, STATE_IDLE),
        target_state=STATE_AWAITING_WORK,
        clear_keys=_TRANSITION_PREPARE_ROUND_CLEAR_KEYS,
        required_post_keys=_TRANSITION_PREPARE_ROUND_REQUIRED_KEYS,
        forbidden_post_keys=_TRANSITION_PREPARE_ROUND_FORBIDDEN_KEYS,
    ),
    STATE_TRIGGER_WORKER_COMPLETED: _StateTransitionRule(
        trigger=STATE_TRIGGER_WORKER_COMPLETED,
        source_states=(STATE_AWAITING_WORK,),
        target_state=STATE_AWAITING_REVIEW,
    ),
    STATE_TRIGGER_WORKER_NO_CHANGE_SUCCESS: _StateTransitionRule(
        trigger=STATE_TRIGGER_WORKER_NO_CHANGE_SUCCESS,
        source_states=(STATE_AWAITING_WORK,),
        target_state=STATE_DONE,
        default_updates=(("outcome", "no_change_success"),),
    ),
    STATE_TRIGGER_WORKER_TIMEOUT: _StateTransitionRule(
        trigger=STATE_TRIGGER_WORKER_TIMEOUT,
        source_states=(STATE_AWAITING_WORK,),
        target_state=STATE_DONE,
        transition_kind=TRANSITION_KIND_TIMEOUT,
        default_updates=(("outcome", "worker_timeout"), ("error", "Worker timed out")),
    ),
    STATE_TRIGGER_REVIEWER_APPROVED: _StateTransitionRule(
        trigger=STATE_TRIGGER_REVIEWER_APPROVED,
        source_states=(STATE_AWAITING_REVIEW,),
        target_state=STATE_DONE,
        default_updates=(("outcome", "approved"),),
    ),
    STATE_TRIGGER_REVIEWER_CHANGES_REQUIRED: _StateTransitionRule(
        trigger=STATE_TRIGGER_REVIEWER_CHANGES_REQUIRED,
        source_states=(STATE_AWAITING_REVIEW,),
        target_state=STATE_AWAITING_WORK,
        transition_kind=TRANSITION_KIND_RETRY,
        round_delta=1,
        clear_keys=_TRANSITION_RETRY_TO_WORK_CLEAR_KEYS,
        required_post_keys=_TRANSITION_RETRY_TO_WORK_REQUIRED_KEYS,
        forbidden_post_keys=_TRANSITION_RETRY_TO_WORK_FORBIDDEN_KEYS,
    ),
    STATE_TRIGGER_REVIEWER_TIMEOUT: _StateTransitionRule(
        trigger=STATE_TRIGGER_REVIEWER_TIMEOUT,
        source_states=(STATE_AWAITING_REVIEW,),
        target_state=STATE_DONE,
        transition_kind=TRANSITION_KIND_TIMEOUT,
        default_updates=(("outcome", "reviewer_timeout"), ("error", "Reviewer timed out")),
    ),
    STATE_TRIGGER_MAX_ROUNDS_EXHAUSTED: _StateTransitionRule(
        trigger=STATE_TRIGGER_MAX_ROUNDS_EXHAUSTED,
        source_states=(STATE_AWAITING_WORK, STATE_AWAITING_REVIEW),
        target_state=STATE_DONE,
        transition_kind=TRANSITION_KIND_RETRY,
        default_updates=(("outcome", "max_rounds_exhausted"),),
    ),
    STATE_TRIGGER_TERMINAL_ERROR: _StateTransitionRule(
        trigger=STATE_TRIGGER_TERMINAL_ERROR,
        source_states=(STATE_IDLE, STATE_AWAITING_WORK, STATE_AWAITING_REVIEW, STATE_DONE),
        target_state=STATE_DONE,
        transition_kind=TRANSITION_KIND_ERROR,
    ),
}

# ── table-driven dispatch infrastructure ──────────────────────────
# Forward-declared dispatch tables; populated after handler functions are defined.
_STATE_HANDLERS: dict[str, Callable[..., None]] = {}
_POST_ROUND_DISPATCH: dict[tuple[str, Callable[[dict, int], bool]], Callable[..., None]] = {}
_TERMINAL_OUTCOME_HANDLERS: dict[str, Callable[..., None]] = {}
_SINGLE_ROUND_PHASE_HANDLERS: dict[tuple[str, str], Callable[..., None]] = {}


def _default_state(task_id: str | None = None, round_num: int = 0) -> dict:
    """Return a fresh state dict with current schema version."""
    return {
        "version": STATE_SCHEMA_VERSION,
        "state": STATE_IDLE,
        "round": round_num,
        "task_id": task_id,
    }


def _migrate_state_schema(state: dict) -> dict:
    """Return a schema-normalized copy of state data."""
    migrated = dict(state)
    version_raw = migrated.get("version", 0)
    version = version_raw if isinstance(version_raw, int) and not isinstance(version_raw, bool) else 0
    if version == 0:
        migrated["version"] = STATE_SCHEMA_VERSION
        migrated.setdefault("state", STATE_IDLE)
        migrated.setdefault("round", 0)
        migrated.setdefault("task_id", None)
        return migrated
    if "run_id" in migrated:
        migrated["run_id"] = _normalize_run_id(migrated.get("run_id"))
    return migrated


def _load_state(paths: LoopPaths | None = None) -> dict:
    resolved_paths = _resolve_paths(paths)
    state_file = resolved_paths.state
    state_backup = resolved_paths.dir / ".state.json.bak"
    default_state = _default_state()
    if not state_file.exists():
        return default_state.copy()

    def _load_backup_state() -> dict | None:
        if not state_backup.exists():
            return None
        try:
            backup_data = _load_json_with_limit(state_backup, label=state_backup.name)
        except ConfigError as backup_err:
            _log(f"Warning: backup state file rejected: {backup_err}.")
            return None
        except json.JSONDecodeError as backup_err:
            _log(f"Warning: backup state file is corrupted: {backup_err}.")
            return None
        except OSError as backup_err:
            _log(f"Warning: unable to read backup state file: {backup_err}.")
            return None
        if not isinstance(backup_data, dict):
            _log("Warning: backup state file root must be a JSON object. Ignoring backup.")
            return None
        return _migrate_state_schema(backup_data)

    try:
        data = _load_json_with_limit(state_file, label=state_file.name)
    except ConfigError as e:
        raise ConfigError(f"state.json rejected: {e}") from e
    except json.JSONDecodeError as e:
        backup_state = _load_backup_state()
        if backup_state is not None:
            print("state.json corrupted, recovered from backup", file=sys.stderr)
            _atomic_write_json(state_file, backup_state)
            state_backup.unlink(missing_ok=True)
            return backup_state
        _log(f"Warning: state.json is corrupted: {e}. Using fresh default state.")
        return default_state.copy()
    except OSError as e:
        backup_state = _load_backup_state()
        if backup_state is not None:
            print("state.json corrupted, recovered from backup", file=sys.stderr)
            _atomic_write_json(state_file, backup_state)
            state_backup.unlink(missing_ok=True)
            return backup_state
        _log(f"Warning: unable to read state.json: {e}. Using fresh default state.")
        return default_state.copy()
    if not isinstance(data, dict):
        _log("Warning: state.json root must be a JSON object. Using fresh default state.")
        return default_state.copy()

    migrated = _migrate_state_schema(data)
    if migrated.get("version", 0) == STATE_SCHEMA_VERSION and data.get("version", 0) != STATE_SCHEMA_VERSION:
        _log(f"State schema migrated from version {data.get('version', 0)} to {STATE_SCHEMA_VERSION}.")
    return migrated


def _atomic_write_json(path: Path, data: object) -> None:
    """Write *data* as JSON to *path* atomically (write-then-rename)."""
    _atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _save_state(state: dict, paths: LoopPaths | None = None) -> None:
    resolved_paths = _resolve_paths(paths)
    state_file = resolved_paths.state
    state_backup = resolved_paths.dir / ".state.json.bak"
    state_to_save = _migrate_state_schema(state)
    state_to_save["version"] = STATE_SCHEMA_VERSION
    previous_state: dict | None = None
    if state_file.exists():
        previous = _read_json_if_exists(state_file)
        if isinstance(previous, dict):
            previous_state = previous
        state_backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(state_file, state_backup)
        _STATE_CMP_KEYS = (
            "state",
            "round",
            "outcome",
            "task_id",
            "run_id",
            "base_sha",
            "head_sha",
            "sessions",
            "lane_state",
            "head_sha_history",
            "session_deadline_at",
            "scope_workspace_baseline",
            "scope_workspace_warning",
        )
        if previous_state is not None and all(previous_state.get(k) == state_to_save.get(k) for k in _STATE_CMP_KEYS):
            return
    _atomic_write_json(state_file, state_to_save)


def _emit_state_transition_event(
    *,
    state: dict,
    trigger: str,
    transition_kind: TransitionKind,
    from_state: str | None,
    to_state: str,
    from_round: int | None,
    to_round: int | None,
) -> None:
    task_id_raw = state.get("task_id")
    task_id = task_id_raw if isinstance(task_id_raw, str) and task_id_raw else None
    round_num = to_round if isinstance(to_round, int) else None
    _feed_event(
        FEED_STATE_TRANSITION,
        data=_feed_data(
            task_id=task_id,
            round_num=round_num,
            role="orchestrator",
            trigger=trigger,
            transition_kind=transition_kind,
            from_state=from_state,
            to_state=to_state,
            from_round=from_round,
            to_round=to_round,
        ),
    )


def _validate_state_transition_residue(
    *,
    state: dict,
    trigger: str,
    required_post_keys: tuple[str, ...],
    forbidden_post_keys: tuple[str, ...],
) -> None:
    for key in required_post_keys:
        if key not in state:
            raise StateError(f"State transition residue violation: trigger={trigger!r} missing required key {key!r}")
    for key in forbidden_post_keys:
        if key in state:
            raise StateError(
                f"State transition residue violation: trigger={trigger!r} forbidden residue key {key!r} persisted"
            )


def _apply_state_transition(
    state: dict,
    *,
    trigger: str,
    paths: LoopPaths | None = None,
    round_num: int | None = None,
    updates: dict[str, object] | None = None,
    archive_before_save: Callable[[], None] | None = None,
) -> None:
    rule = STATE_TRANSITIONS.get(trigger)
    if rule is None:
        raise StateError(f"Unknown state transition trigger: {trigger}")

    from_state_raw = state.get("state")
    from_state = from_state_raw if isinstance(from_state_raw, str) else None
    normalized_from_state = _normalize_state_for_transition(from_state)
    if normalized_from_state not in rule.source_states:
        raise StateError(
            "Invalid state transition: "
            f"trigger={trigger!r} from_state={from_state!r} normalized={normalized_from_state!r} "
            f"allowed={rule.source_states!r}"
        )

    from_round_raw = state.get("round")
    from_round = from_round_raw if isinstance(from_round_raw, int) else None
    to_round = from_round
    if round_num is not None:
        to_round = round_num
    elif rule.round_delta:
        base_round = from_round if isinstance(from_round, int) else 0
        to_round = base_round + rule.round_delta

    _clean_stale_state(state, *rule.clear_keys)
    if round_num is not None or rule.round_delta:
        state["round"] = to_round

    state["state"] = rule.target_state
    for key, value in rule.default_updates:
        state[key] = value
    if updates:
        for key, value in updates.items():
            state[key] = value
    _validate_state_transition_residue(
        state=state,
        trigger=trigger,
        required_post_keys=rule.required_post_keys,
        forbidden_post_keys=rule.forbidden_post_keys,
    )

    if archive_before_save is not None:
        archive_before_save()
    _save_state(state, paths=paths)
    _emit_event(
        "state_change",
        {
            "state": rule.target_state,
            "round": state.get("round"),
            "task_id": state.get("task_id"),
            "run_id": state.get("run_id"),
        },
        paths=paths,
    )
    event_from_state = from_state if isinstance(from_state, str) else normalized_from_state
    if event_from_state != rule.target_state or from_round != to_round:
        _emit_state_transition_event(
            state=state,
            trigger=trigger,
            transition_kind=rule.transition_kind,
            from_state=event_from_state,
            to_state=rule.target_state,
            from_round=from_round,
            to_round=to_round,
        )


# ── git helpers ─────────────────────────────────────────────────────
def _safe_git_component(value: str, *, fallback_prefix: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip())
    normalized = normalized.strip("./-_")
    if normalized:
        return normalized
    digest = hashlib.sha1(value.encode("utf-8")).hexdigest()[:8]
    return f"{fallback_prefix}-{digest}"


def _lane_task_component(task_id: str) -> str:
    try:
        return _validate_task_id_arg(task_id)
    except ValidationError:
        normalized = _safe_git_component(task_id, fallback_prefix="task")
        _log(f"Lane worktree task path normalized for invalid task_id {task_id!r}: {normalized!r}")
        return normalized


def _lane_worktrees_task_dir(task_id: str, *, paths: LoopPaths | None = None) -> Path:
    """Return the worktrees directory for a task.

    @deprecated: worktree management belongs in AOM. This function is retained
    for backward compatibility with existing worktree-aware code paths.
    New code should use --cwd to specify the worktree directory directly.
    """
    resolved_paths = _resolve_paths(paths)
    return resolved_paths.dir / _LANE_WORKTREES_DIRNAME / _lane_task_component(task_id)


def _lane_worktrees_round_dir(task_id: str, round_num: int, *, paths: LoopPaths | None = None) -> Path:
    if not isinstance(round_num, int) or round_num < 1:
        raise ValidationError(f"round_num must be int >= 1, got {round_num!r}")
    return _lane_worktrees_task_dir(task_id, paths=paths) / str(round_num)


def _lane_reports_dir(*, paths: LoopPaths | None = None) -> Path:
    resolved_paths = _resolve_paths(paths)
    return resolved_paths.dir / "work_reports"


def _lane_report_path(lane_id: str, *, paths: LoopPaths | None = None) -> Path:
    if not lane_id:
        raise ValidationError("lane_id must be non-empty")
    lane_component = _safe_git_component(lane_id, fallback_prefix="lane")
    return _lane_reports_dir(paths=paths) / f"{lane_component}.json"


def _lane_review_requests_dir(*, paths: LoopPaths | None = None) -> Path:
    resolved_paths = _resolve_paths(paths)
    return resolved_paths.dir / "review_requests"


def _lane_review_request_path(lane_id: str, *, paths: LoopPaths | None = None) -> Path:
    if not lane_id:
        raise ValidationError("lane_id must be non-empty")
    lane_component = _safe_git_component(lane_id, fallback_prefix="lane")
    return _lane_review_requests_dir(paths=paths) / f"{lane_component}.json"


def _lane_review_reports_dir(*, paths: LoopPaths | None = None) -> Path:
    resolved_paths = _resolve_paths(paths)
    return resolved_paths.dir / "review_reports"


def _lane_review_report_path(lane_id: str, *, paths: LoopPaths | None = None) -> Path:
    if not lane_id:
        raise ValidationError("lane_id must be non-empty")
    lane_component = _safe_git_component(lane_id, fallback_prefix="lane")
    return _lane_review_reports_dir(paths=paths) / f"{lane_component}.json"


def _lane_worktree_branch_name(task_id: str, round_num: int, lane_id: str) -> str:
    if not isinstance(round_num, int) or round_num < 1:
        raise ValidationError(f"round_num must be int >= 1, got {round_num!r}")
    task_component = _safe_git_component(task_id, fallback_prefix="task")
    lane_component = _safe_git_component(lane_id, fallback_prefix="lane")
    return f"{_LANE_WORKTREE_BRANCH_PREFIX}/{task_component}/r{round_num}/{lane_component}"


def _task_lane_ids(task_card: TaskCard) -> list[str]:
    lanes_raw = task_card.get("lanes")
    if not isinstance(lanes_raw, list):
        return []
    lane_ids: list[str] = []
    for lane in lanes_raw:
        if not isinstance(lane, dict):
            continue
        lane_id_raw = lane.get("lane_id")
        if isinstance(lane_id_raw, str):
            lane_id = lane_id_raw.strip()
            if lane_id:
                lane_ids.append(lane_id)
    return lane_ids


def _serial_outer_commit_whitelist(task_card: TaskCard) -> list[str]:
    """Serial-mode owner whitelist for the outer-commit fallback (PM #3369).

    Prefers the union of per-lane owner_paths (literal paths, enforced by
    _OWNER_PATH_GLOB_CHARS at task-card validation). Falls back to in_scope
    entries that are literal paths — glob-style entries (e.g. ``src/loop_kit/**``)
    are filtered out because _owner_paths_overlap only matches literal prefixes,
    and silently never-triggering on glob entries would hide the fallback gap
    (CT caution #3369-1).
    """
    lanes = task_card.get("lanes")
    if isinstance(lanes, list) and lanes:
        whitelist: list[str] = []
        for lane in lanes:
            if not isinstance(lane, dict):
                continue
            owner_paths = lane.get("owner_paths")
            if isinstance(owner_paths, list):
                for p in owner_paths:
                    if isinstance(p, str) and p:
                        whitelist.append(p)
        return whitelist
    in_scope = task_card.get("in_scope")
    if not isinstance(in_scope, list):
        return []
    return [p for p in in_scope if isinstance(p, str) and p and not any(c in _OWNER_PATH_GLOB_CHARS for c in p)]


def _outer_commit_fallback_enabled() -> bool:
    """PM #3369 D3: env escape valve, default on. Popen inherits env → the
    parent's setting propagates into single-round subprocesses automatically."""
    return os.environ.get("LOOP_OUTER_COMMIT_FALLBACK", "1").strip() != "0"


def _normalize_declared_path(p: str) -> str:
    """Normalize a worker-declared path to the same form _parse_porcelain_path
    yields (CT caution #3369-2: strict string equality otherwise silently
    never-triggers on ``./`` prefixes, trailing slashes, backslashes)."""
    text = p.strip()
    if text.endswith("/"):
        text = text.rstrip("/")
    if text.startswith("./"):
        text = text[2:]
    return text.replace("\\", "/")


def _worktree_dirty_split(worktree: Path, whitelist: list[str]) -> tuple[list[str], list[str]]:
    """Split a worktree's porcelain status into (in_scope, out_of_scope_tracked).

    Untracked out-of-scope files are silently ignored (legacy tolerance);
    tracked out-of-scope dirt is reported (overreach blocker). A single
    `git -C <worktree> status --porcelain` call.
    """
    wl = sorted({_normalize_declared_path(w) for w in whitelist if w and w.strip()})
    in_scope: list[str] = []
    out_tracked: list[str] = []
    # `-c core.quotepath=false`: same escaping defect as `_changed_paths_since`
    # (T-4542, 2026-12-12). An escaped non-ASCII name cannot overlap the whitelist,
    # so a whitelisted Chinese file lands in `out_tracked`, and that non-empty
    # "out-of-scope tracked dirt" blocks the outer-commit fallback outright.
    status = _git_at(worktree, "-c", "core.quotepath=false", "status", "--porcelain")
    for raw in status.splitlines():
        if len(raw) < 3:
            continue
        xy = raw[:2]
        path = _parse_porcelain_path(raw[3:])
        if not path or path.startswith(".loop/"):
            continue
        if any(_owner_paths_overlap(path, w) for w in wl):
            in_scope.append(path)
        elif xy != "??":
            out_tracked.append(path)
    return sorted(set(in_scope)), sorted(set(out_tracked))


def _try_outer_commit_fallback(
    *,
    worktree: Path,
    whitelist: list[str],
    files_changed: list[str],
    task_id: str,
    round_num: int,
    lane_id: str,
    paths: LoopPaths | None = None,
) -> str | None:
    """Outer commit fallback (PM #3369, path A).

    When a sandboxed worker performs all dev actions (file writes, tests) but
    cannot git-commit (sandbox denies writes to the shared .git object store),
    the outer orchestrator — unsandboxed, inside the parent's repo-lock critical
    section — commits the worker's in-scope dirty files on its behalf and
    returns the new head sha.

    Trigger requires ALL of (D2):
      1. env escape valve open (LOOP_OUTER_COMMIT_FALLBACK != "0");
      2. whitelist non-empty;
      3. worktree is a git repo root;
      4. files_changed non-empty after normalization;
      5. files_changed ⊆ whitelist (prefix overlap per entry);
      6. in-scope dirty non-empty (measured, incl. untracked);
      7. in-scope dirty ⊆ files_changed (measured-vs-declared is the sole
         anti-forgery check — phantom declarations with no dirt return None);
      8. no out-of-scope TRACKED dirt (overreach blocker).
    Any unmet → None → the original no-change path runs unchanged.

    SEMANTIC CHANGE (D6): a worker that deliberately declines to commit while
    declaring files_changed (previously → blocked via #2911 evidence gating)
    is now auto-committed when the worktree dirt matches its declaration.
    """
    _ = paths
    if not _outer_commit_fallback_enabled():
        _log("outer commit fallback: disabled via LOOP_OUTER_COMMIT_FALLBACK=0")
        return None
    if not whitelist:
        _log("outer commit fallback: no owner whitelist; skipping")
        return None
    wl = sorted({_normalize_declared_path(w) for w in whitelist if w and w.strip()})
    if not wl:
        _log("outer commit fallback: no owner whitelist after normalization; skipping")
        return None
    if not _is_git_repo_root(worktree):
        _log(f"outer commit fallback: {worktree} is not a git repo root; skipping")
        return None
    fc = sorted({_normalize_declared_path(p) for p in files_changed if p and p.strip()})
    if not fc:
        _log("outer commit fallback: files_changed empty after normalization; skipping")
        return None
    if not all(any(_owner_paths_overlap(p, w) for w in wl) for p in fc):
        _log("outer commit fallback: files_changed outside owner whitelist; skipping")
        return None
    dirty_in, out_tracked = _worktree_dirty_split(worktree, wl)
    if not dirty_in:
        _log("outer commit fallback: no in-scope dirty files; skipping (phantom declaration)")
        return None
    if not set(dirty_in) <= set(fc):
        _log("outer commit fallback: measured dirty not fully declared; skipping")
        return None
    if out_tracked:
        _log(f"outer commit fallback: out-of-scope tracked dirt {out_tracked}; blocking")
        return None
    _log(f"outer commit fallback: committing {dirty_in} on behalf of worker")
    try:
        _git_at(worktree, "add", "--", *sorted(dirty_in))
        _git_at(
            worktree,
            "commit",
            "-m",
            f"[loop] task {task_id} round {round_num} lane {lane_id}: "
            "outer commit fallback (worker could not commit) [outer-commit]",
        )
        new_head = _git_at(worktree, "rev-parse", "HEAD").strip()
        _log(f"outer commit fallback: committed -> {new_head[:8]}")
        return new_head
    except RuntimeError as exc:
        _log(f"outer commit fallback: commit failed, degrading to no-change path: {exc}")
        return None


def _serial_outer_commit_fallback(
    work: dict,
    task_card: TaskCard,
    *,
    base_sha: str,
    task_id: str,
    round_num: int,
    paths: LoopPaths | None = None,
) -> str | None:
    """Serial-mode outer-commit fallback wrapper (PM #3369).

    Runs on ROOT (the single shared worktree). Returns the new head sha on
    success (work["head_sha"] backfilled and the report rewritten), else None.
    """
    if str(work.get("head_sha", "")).strip() != base_sha:
        return None
    whitelist = _serial_outer_commit_whitelist(task_card)
    declared = work.get("files_changed")
    files_changed = cast(list[str], declared) if isinstance(declared, list) else []
    new_head = _try_outer_commit_fallback(
        worktree=ROOT,
        whitelist=whitelist,
        files_changed=files_changed,
        task_id=task_id,
        round_num=round_num,
        lane_id=str(work.get("lane_id") or _SERIAL_LANE_ID),
        paths=paths,
    )
    if new_head is None:
        return None
    work["head_sha"] = new_head
    if paths is not None:
        _atomic_write_json(paths.work_report, work)
    return new_head


def _lane_outer_commit_fallback(
    lane_work: dict,
    lane: TaskLane,
    handle: LaneWorktreeHandle,
    *,
    base_sha: str,
    task_id: str,
    round_num: int,
    paths: LoopPaths | None = None,
) -> str | None:
    """Per-lane outer-commit fallback wrapper (PM #3369).

    Pure query: returns the new head sha when the fallback committed, else None.
    Only considered when the lane's reported head equals (or is missing vs) the
    round base — a lane whose worker already committed (head advanced) never
    triggers the fallback.
    """
    lane_head = str(lane_work.get("head_sha", "")).strip()
    if lane_head and lane_head != base_sha:
        return None
    owner_paths = lane.get("owner_paths")
    whitelist = cast(list[str], owner_paths) if isinstance(owner_paths, list) else []
    declared = lane_work.get("files_changed")
    files_changed = cast(list[str], declared) if isinstance(declared, list) else []
    return _try_outer_commit_fallback(
        worktree=handle.path,
        whitelist=whitelist,
        files_changed=files_changed,
        task_id=task_id,
        round_num=round_num,
        lane_id=str(lane.get("lane_id", "")),
        paths=paths,
    )


def _git_at(cwd: Path, *args: str, timeout: float | None = DEFAULT_GIT_TIMEOUT_SEC) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        timeout_value = exc.timeout if exc.timeout is not None else timeout
        raise RuntimeError(f"git {' '.join(args)} timed out after {timeout_value}s") from exc
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.rstrip()


def _git(*args: str, timeout: float | None = DEFAULT_GIT_TIMEOUT_SEC) -> str:
    return _git_at(ROOT, *args, timeout=timeout)


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_ANCHOR_HEADING_WINDOW_LINES = 200  # PM #3263 v1 simplified heading window


def _looks_like_plan_file(path: str) -> bool:
    """Heuristic: plan-document paths carry the patch contract anchors."""
    return path.endswith(".md") or "/.github/plans/" in path or path.startswith(".github/plans/")


def _heading_line_number(path: Path, heading: str) -> int | None:
    """Return the 1-based line of the first heading matching ``heading``."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for idx, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("#") and stripped.lstrip("#").strip() == heading:
            return idx
    return None


def _verify_plan_patch_scope(
    spec: dict[str, object],
    *,
    base_sha: str,
    head_sha: str,
    paths: LoopPaths | None = None,
) -> dict[str, object]:
    """Deterministic post-verification of a plan-patch task (PM #3263 D5).

    Read-only: git diff between **base_sha..head_sha** is the primary fact
    source (the worker is required to commit its changes).  ``git status
    --porcelain`` is a supplementary check for uncommitted residue; untracked
    files are filtered against an optional ``untracked_baseline`` set so that
    pre-existing untracked files (e.g. ``data/``, historical plan files) do
    not trigger false ``new_file_out_of_scope`` violations.

    Returns ``{ok, matched_files, violations, diff_range}``. Fail-closed:
    any git failure yields ``ok=False`` with a ``git_unavailable``
    violation, and a changed plan file with no declared anchors is always a
    violation.
    """
    _ = paths  # resolved via module ROOT for git commands (repo worktree)
    violations: list[dict[str, object]] = []
    allowed_files_raw = spec.get("allowed_files")
    allowed_files = (
        [str(item).strip() for item in allowed_files_raw if isinstance(item, str) and str(item).strip()]
        if isinstance(allowed_files_raw, list)
        else []
    )
    allowed_anchors_raw = spec.get("allowed_anchors")
    allowed_anchors = (
        [anchor for anchor in allowed_anchors_raw if isinstance(anchor, dict)]
        if isinstance(allowed_anchors_raw, list)
        else []
    )
    forbid_new_files = spec.get("forbid_new_files", True)
    if not isinstance(forbid_new_files, bool):
        forbid_new_files = True

    try:
        diff_names_output = _git_at(ROOT, "diff", "--name-only", base_sha, head_sha)
        status_output = _git_at(ROOT, "status", "--porcelain")
    except RuntimeError as e:
        return {
            "ok": False,
            "matched_files": [],
            "violations": [{"type": "git_unavailable", "detail": str(e)}],
            "diff_range": "unavailable",
        }

    changed: set[str] = set()
    untracked: list[str] = []
    for raw_line in status_output.splitlines():
        if not raw_line:
            continue
        code = raw_line[:2]
        path_raw = raw_line[3:].strip().strip('"')
        if not path_raw:
            continue
        if code.strip():
            changed.add(path_raw)
        if raw_line.startswith("??"):
            untracked.append(path_raw)
    for name in diff_names_output.splitlines():
        name = name.strip()
        if name:
            changed.add(name)

    matched_files = sorted(changed)
    allowed_set = set(allowed_files)

    # New files outside the whitelist.
    if forbid_new_files:
        for path in untracked:
            if path not in allowed_set:
                violations.append({"type": "new_file_out_of_scope", "path": path})

    # Modified files outside the whitelist.
    for path in matched_files:
        if path not in allowed_set:
            violations.append({"type": "file_out_of_scope", "path": path})

    # Anchor checks against the plan file hunks.
    diff_range = "ok"
    anchor_specs_by_file: dict[str, list[dict[str, object]]] = {}
    for anchor in allowed_anchors:
        anchor_file = anchor.get("file")
        if isinstance(anchor_file, str) and anchor_file.strip():
            anchor_specs_by_file.setdefault(anchor_file.strip(), []).append(anchor)
    for plan_file, anchors in anchor_specs_by_file.items():
        if plan_file not in changed:
            continue
        plan_path = (ROOT / plan_file).resolve()
        if not _is_path_under_root(plan_path, ROOT.resolve()):
            violations.append(
                {
                    "type": "anchor_out_of_scope",
                    "path": plan_file,
                    "detail": "plan file path escapes repo root",
                }
            )
            continue
        try:
            hunk_text = _git_at(ROOT, "diff", "--unified=0", base_sha, head_sha, "--", plan_file)
        except RuntimeError as e:
            violations.append({"type": "git_unavailable", "detail": str(e)})
            continue
        if len(hunk_text) > _MAX_DIFF_CHARS:
            hunk_text = hunk_text[:_MAX_DIFF_CHARS]
            diff_range = "truncated"
        hunk_new_lines: list[tuple[int, int]] = []
        for raw in hunk_text.splitlines():
            m = _HUNK_HEADER_RE.match(raw)
            if m:
                new_start = int(m.group(2))
                new_count = int(m.group(3)) if m.group(3) else 1
                hunk_new_lines.append((new_start, new_start + new_count - 1))
        for anchor in anchors:
            anchor_line = anchor.get("line")
            anchor_heading = anchor.get("heading")
            if isinstance(anchor_line, int) and not isinstance(anchor_line, bool):
                if not any(lo <= anchor_line <= hi for lo, hi in hunk_new_lines):
                    violations.append(
                        {
                            "type": "anchor_out_of_scope",
                            "path": plan_file,
                            "detail": f"line {anchor_line} not touched by any hunk",
                        }
                    )
            elif isinstance(anchor_heading, str) and anchor_heading.strip():
                heading_line = _heading_line_number(plan_path, anchor_heading.strip())
                if heading_line is None:
                    violations.append(
                        {
                            "type": "anchor_out_of_scope",
                            "path": plan_file,
                            "detail": f"heading {anchor_heading!r} not found in plan file",
                        }
                    )
                    continue
                window_lo = max(1, heading_line - _ANCHOR_HEADING_WINDOW_LINES)
                window_hi = heading_line + _ANCHOR_HEADING_WINDOW_LINES
                if not any(lo <= window_hi and hi >= window_lo for lo, hi in hunk_new_lines):
                    violations.append(
                        {
                            "type": "anchor_out_of_scope",
                            "path": plan_file,
                            "detail": (
                                f"no hunk within ±{_ANCHOR_HEADING_WINDOW_LINES} lines of heading {anchor_heading!r}"
                            ),
                        }
                    )

    # Fail-closed core: plan-file changes with no declared anchors.
    if not allowed_anchors:
        for path in matched_files:
            if path in allowed_set and _looks_like_plan_file(path):
                violations.append(
                    {
                        "type": "anchor_out_of_scope",
                        "path": path,
                        "detail": "plan file changed but no allowed_anchors declared (fail-closed)",
                    }
                )

    return {
        "ok": not violations,
        "matched_files": matched_files,
        "violations": violations,
        "diff_range": diff_range,
    }


def _raise_plan_patch_violation(
    result: dict[str, object],
    *,
    paths: LoopPaths | None = None,
) -> NoReturn:
    """Emit the violation event and raise the permanent (non-retriable) error."""
    violations = result.get("violations", [])
    _feed_event(
        FEED_PLAN_PATCH_VIOLATION,
        level="error",
        data=_feed_data(
            role="orchestrator",
            plan_patch_violations=violations,
            diff_range=result.get("diff_range"),
        ),
        paths=paths,
    )
    raise PermanentDispatchError(
        "plan patch contract violated (fail-closed, not retried): "
        + "; ".join(
            (f"{item.get('type')}={item.get('path') or item.get('detail')}" if isinstance(item, dict) else str(item))
            for item in (violations if isinstance(violations, list) else [])
        )
    )


def _git_worktree_paths() -> set[Path]:
    output = _git("worktree", "list", "--porcelain")
    paths: set[Path] = set()
    for raw_line in output.splitlines():
        if not raw_line.startswith("worktree "):
            continue
        path_text = raw_line[len("worktree ") :].strip()
        if not path_text:
            continue
        path_obj = Path(path_text)
        try:
            paths.add(path_obj.resolve(strict=False))
        except OSError:
            continue
    return paths


def _prune_stale_worktrees(paths: LoopPaths | None = None) -> int:
    """Prune stale git worktrees and orphan loop worktree directories."""
    resolved_paths = _resolve_paths(paths)
    worktrees_root = resolved_paths.dir / "worktrees"
    removed = 0
    with contextlib.suppress(RuntimeError):
        _git("worktree", "prune")
    if not worktrees_root.is_dir():
        return 0
    registered = _git_worktree_paths()
    for entry in worktrees_root.iterdir():
        if not entry.is_dir():
            continue
        resolved = entry.resolve(strict=False)
        if resolved in registered:
            continue
        with contextlib.suppress(OSError):
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
            _log(f"Pruned orphan worktree directory: {entry}")
    return removed


def _clean_stale_loop_state(paths: LoopPaths | None = None) -> None:
    """Remove stale state.json and bus files from a crashed/interrupted run."""
    resolved_paths = _resolve_paths(paths)
    for p in [
        resolved_paths.state,
        resolved_paths.work_report,
        resolved_paths.review_request,
        resolved_paths.review_report,
        resolved_paths.fix_list,
        resolved_paths.summary,
    ]:
        with contextlib.suppress(OSError):
            p.unlink(missing_ok=True)
    state_backup = resolved_paths.dir / ".state.json.bak"
    with contextlib.suppress(OSError):
        state_backup.unlink(missing_ok=True)
    _log("Cleaned stale loop state files")


def _cleanup_lane_worktrees_for_round(
    *,
    task_id: str,
    round_num: int,
    lane_ids: list[str] | None = None,
    paths: LoopPaths | None = None,
) -> None:
    round_dir = _lane_worktrees_round_dir(task_id, round_num, paths=paths)
    if not round_dir.exists() and not lane_ids:
        return

    if lane_ids is None:
        candidate_paths = sorted(path for path in round_dir.iterdir() if path.is_dir()) if round_dir.is_dir() else []
    else:
        candidate_paths = [round_dir / lane_id for lane_id in lane_ids if lane_id]
    if not candidate_paths:
        return

    registered_worktrees: set[Path] = set()
    try:
        registered_worktrees = _git_worktree_paths()
    except RuntimeError as e:
        _log(f"Warning: unable to list git worktrees before lane cleanup: {e}")

    for candidate in candidate_paths:
        if not _is_path_under_root(candidate, round_dir):
            _log(f"Skipping lane cleanup outside expected round root: {candidate}")
            continue
        try:
            resolved_candidate = candidate.resolve(strict=False)
        except OSError:
            resolved_candidate = candidate
        if resolved_candidate in registered_worktrees:
            try:
                _git("worktree", "remove", "--force", str(candidate))
                _log(f"Lane worktree removed: {candidate}")
            except RuntimeError as e:
                _log(f"Warning: failed to remove lane worktree {candidate}: {e}")
        if candidate.is_file():
            with contextlib.suppress(OSError):
                candidate.unlink()
        elif candidate.exists():
            with contextlib.suppress(OSError):
                shutil.rmtree(candidate)

    for parent in (round_dir, round_dir.parent):
        with contextlib.suppress(OSError):
            if parent.exists() and not any(parent.iterdir()):
                parent.rmdir()


def _create_lane_worktree(
    *,
    task_id: str,
    round_num: int,
    lane_id: str,
    base_sha: str,
    paths: LoopPaths | None = None,
) -> LaneWorktreeHandle:
    round_dir = _lane_worktrees_round_dir(task_id, round_num, paths=paths)
    lane_path = round_dir / lane_id
    branch_name = _lane_worktree_branch_name(task_id, round_num, lane_id)
    _cleanup_lane_worktrees_for_round(task_id=task_id, round_num=round_num, lane_ids=[lane_id], paths=paths)
    round_dir.mkdir(parents=True, exist_ok=True)
    _log(
        "Lane worktree create: "
        f"task_id={task_id} round={round_num} lane={lane_id} "
        f"path={_display_path(lane_path)} branch={branch_name}"
    )
    _git("worktree", "add", "--detach", str(lane_path), base_sha)
    _git_at(lane_path, "checkout", "-B", branch_name, base_sha)
    return LaneWorktreeHandle(
        task_id=task_id,
        round_num=round_num,
        lane_id=lane_id,
        path=lane_path,
        branch=branch_name,
    )


def _prepare_lane_worktrees(
    *,
    task_id: str,
    round_num: int,
    base_sha: str,
    lanes: list[TaskLane],
    paths: LoopPaths | None = None,
) -> list[LaneWorktreeHandle]:
    if not lanes:
        return []
    prepared: list[LaneWorktreeHandle] = []
    prepared_lane_ids: list[str] = []
    current_lane_id: str | None = None
    try:
        for lane in lanes:
            lane_id = str(lane["lane_id"]).strip()
            if not lane_id:
                raise ValidationError(f"Lane worktree setup failed: lane_id is empty for task_id={task_id}")
            current_lane_id = lane_id
            handle = _create_lane_worktree(
                task_id=task_id,
                round_num=round_num,
                lane_id=lane_id,
                base_sha=base_sha,
                paths=paths,
            )
            prepared.append(handle)
            prepared_lane_ids.append(lane_id)
    except (RuntimeError, ValidationError):
        cleanup_lane_ids = list(prepared_lane_ids)
        if current_lane_id and current_lane_id not in cleanup_lane_ids:
            cleanup_lane_ids.append(current_lane_id)
        _cleanup_lane_worktrees_for_round(
            task_id=task_id,
            round_num=round_num,
            lane_ids=cleanup_lane_ids,
            paths=paths,
        )
        raise
    return prepared


def _lane_local_loop_dir(handle: LaneWorktreeHandle) -> Path:
    return handle.path / ".loop"


def _lane_local_work_report_path(handle: LaneWorktreeHandle) -> Path:
    return _lane_local_loop_dir(handle) / "work_report.json"


def _lane_dispatch_role_name(lane_id: str) -> str:
    lane_component = _safe_git_component(lane_id, fallback_prefix="lane")
    return f"worker_lane_{lane_component}"


def _lane_backend_for_dispatch(lane: TaskLane, config: RunConfig) -> str:
    preferred_backend_raw = lane.get("backend_preference")
    if isinstance(preferred_backend_raw, str):
        preferred_backend = preferred_backend_raw.strip().lower()
        if preferred_backend:
            if preferred_backend in _BACKEND_REGISTRY:
                return preferred_backend
            _log(
                f"Lane backend_preference {preferred_backend!r} is not registered; "
                f"falling back to worker_backend={config.worker_backend!r}"
            )
    return config.worker_backend.strip().lower()


def _prepare_lane_loop_inputs(
    *,
    handle: LaneWorktreeHandle,
    source_task_card: Path,
    source_fix_list: Path,
    round_num: int,
) -> None:
    lane_loop_dir = _lane_local_loop_dir(handle)
    lane_loop_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_task_card, lane_loop_dir / "task_card.json")
    lane_fix_list_path = lane_loop_dir / "fix_list.json"
    if round_num > 1 and source_fix_list.exists():
        shutil.copy2(source_fix_list, lane_fix_list_path)
    else:
        lane_fix_list_path.unlink(missing_ok=True)
    _lane_local_work_report_path(handle).unlink(missing_ok=True)


def _build_lane_worker_prompt(
    *,
    base_prompt: str,
    lane: TaskLane,
    lane_report_path: Path,
) -> str:
    lane_id = str(lane["lane_id"])
    owner_paths = cast(list[str], lane.get("owner_paths", []))
    depends_on = cast(list[str], lane.get("depends_on", []))
    acceptance_checks = cast(list[str], lane.get("acceptance_checks", []))
    lane_context = (
        "=== LANE CONTEXT ===\n"
        f"lane_id: {lane_id}\n"
        "owner_paths:\n"
        f"{_as_prompt_list(owner_paths)}\n"
        "depends_on:\n"
        f"{_as_prompt_list(depends_on)}\n"
        "lane_acceptance_checks:\n"
        f"{_as_prompt_list(acceptance_checks)}\n"
        f"lane_work_report_path: {lane_report_path}\n"
    )
    return f"{base_prompt}\n\n{lane_context}"


def _initialize_lane_state(
    task_lanes: list[TaskLane], *, paths: LoopPaths | None = None
) -> dict[str, dict[str, object]]:
    lane_state: dict[str, dict[str, object]] = {}
    for lane in task_lanes:
        lane_id = str(lane["lane_id"]).strip()
        if not lane_id:
            continue
        lane_state[lane_id] = {
            "status": "pending",
            "owner_paths": list(cast(list[str], lane.get("owner_paths", []))),
            "depends_on": list(cast(list[str], lane.get("depends_on", []))),
            "report_path": _display_path(_lane_report_path(lane_id, paths=paths)),
        }
    return lane_state


def _save_lane_state_snapshot(
    state: dict,
    lane_state: dict[str, dict[str, object]],
    *,
    paths: LoopPaths | None = None,
) -> None:
    state["lanes"] = lane_state
    _save_state(state, paths=paths)


def _lane_dependency_blockers(
    lane_state: dict[str, dict[str, object]],
    *,
    lane: TaskLane,
) -> list[str]:
    blockers: list[str] = []
    for dep_id in cast(list[str], lane.get("depends_on", [])):
        dep_state = lane_state.get(dep_id)
        if not isinstance(dep_state, dict):
            blockers.append(f"depends_on missing lane '{dep_id}'")
            continue
        dep_status = dep_state.get("status")
        if dep_status != "completed":
            blockers.append(f"{dep_id}:{dep_status}")
    return blockers


def _integration_lane_state_entry(*, lane_execution_order: list[str]) -> dict[str, object]:
    return {
        "status": "pending",
        "depends_on": list(lane_execution_order),
        "strategy": _LANE_MERGE_STRATEGY_V1,
    }


def _lane_review_verdict_from_report(lane_id: str, review: ReviewReport) -> LaneReviewVerdict:
    raw_blocking = review.get("blocking_issues", [])
    blocking_count = len(raw_blocking) if isinstance(raw_blocking, list) else 0
    return {
        "lane_id": lane_id,
        "decision": str(review.get("decision", "")).strip(),
        "blocking_issues": blocking_count,
    }


def _merge_lane_work_reports(
    *,
    task_id: str,
    run_id: str,
    round_num: int,
    lane_execution_order: list[str],
    lane_reports: dict[str, WorkReport],
    merged_head_sha: str,
    integration_tests: list[WorkReportTest] | None = None,
    merge_provenance: LaneMergeProvenance | None = None,
    lane_reviews: dict[str, ReviewReport] | None = None,
) -> WorkReport:
    merged_files: list[str] = []
    seen_files: set[str] = set()
    merged_tests: list[WorkReportTest] = []
    notes_chunks: list[str] = []
    lane_metrics: list[LaneRuntimeMetrics] = []
    total_duration_ms = 0
    total_cost_cents = 0
    total_input_tokens = 0
    total_output_tokens = 0
    total_tokens = 0
    has_any_input_tokens = False
    has_any_output_tokens = False
    has_any_total_tokens = False
    for lane_id in lane_execution_order:
        report = lane_reports.get(lane_id)
        if report is None:
            continue
        files_changed = report.get("files_changed", [])
        if isinstance(files_changed, list):
            for file_path in files_changed:
                if isinstance(file_path, str) and file_path and file_path not in seen_files:
                    merged_files.append(file_path)
                    seen_files.add(file_path)
        tests = report.get("tests", [])
        if isinstance(tests, list):
            merged_tests.extend(cast(list[WorkReportTest], tests))
        notes = str(report.get("notes", "")).strip()
        if notes:
            notes_chunks.append(f"{lane_id}: {notes}")
        lane_metric = _normalize_lane_runtime_metrics(
            report,
            default_lane_id=lane_id,
            default_status="completed",
            default_backend="",
        )
        if lane_metric is not None:
            lane_review = lane_reviews.get(lane_id) if isinstance(lane_reviews, dict) else None
            if isinstance(lane_review, dict):
                decision = str(lane_review.get("decision", "")).strip()
                if decision:
                    lane_metric["review_decision"] = decision
                lane_metric["review_status"] = "completed"
                raw_blocking = lane_review.get("blocking_issues", [])
                lane_metric["review_blocking_issues"] = len(raw_blocking) if isinstance(raw_blocking, list) else 0
            lane_metrics.append(lane_metric)
            duration_ms = cast(int, lane_metric.get("duration_ms", 0))
            total_duration_ms += duration_ms
            total_cost_cents += cast(int, lane_metric.get("cost_cents", 0))
            lane_input_tokens = lane_metric.get("input_tokens")
            if isinstance(lane_input_tokens, int):
                has_any_input_tokens = True
                total_input_tokens += lane_input_tokens
            lane_output_tokens = lane_metric.get("output_tokens")
            if isinstance(lane_output_tokens, int):
                has_any_output_tokens = True
                total_output_tokens += lane_output_tokens
            lane_total_tokens = lane_metric.get("total_tokens")
            if isinstance(lane_total_tokens, int):
                has_any_total_tokens = True
                total_tokens += lane_total_tokens
    if integration_tests:
        merged_tests.extend(integration_tests)
    merged: WorkReport = {
        "task_id": task_id,
        "run_id": run_id,
        "head_sha": merged_head_sha,
        "round": round_num,
        "lane_metrics": lane_metrics,
        "duration_ms": total_duration_ms,
        "cost_cents": total_cost_cents,
    }
    if has_any_input_tokens:
        merged["input_tokens"] = total_input_tokens
    if has_any_output_tokens:
        merged["output_tokens"] = total_output_tokens
    if has_any_total_tokens:
        merged["total_tokens"] = total_tokens
    if merged_files:
        merged["files_changed"] = merged_files
    if merged_tests:
        merged["tests"] = merged_tests
    if notes_chunks:
        merged["notes"] = "; ".join(notes_chunks)
    if merge_provenance is not None:
        if isinstance(lane_reviews, dict) and lane_reviews:
            merge_provenance["lane_reviews"] = [
                _lane_review_verdict_from_report(lane_id, lane_reviews[lane_id])
                for lane_id in lane_execution_order
                if lane_id in lane_reviews
            ]
        merged["merge_provenance"] = merge_provenance
    return merged


def _lane_merge_conflict_policy(task_card: TaskCard) -> str:
    raw_policy = task_card.get("lane_merge_conflict_policy")
    if isinstance(raw_policy, str):
        policy = raw_policy.strip()
        if policy in _LANE_MERGE_CONFLICT_POLICY_CHOICES:
            return policy
    return _DEFAULT_LANE_MERGE_CONFLICT_POLICY


def _lane_preserve_worktrees_on_failure(task_card: TaskCard) -> bool:
    raw_value = task_card.get("lane_preserve_worktrees_on_failure")
    if isinstance(raw_value, bool):
        return raw_value
    return _DEFAULT_LANE_PRESERVE_WORKTREES_ON_FAILURE


def _lane_source_commit_chain(base_sha: str, lane_head: str) -> list[str]:
    commit_text = _git("rev-list", "--reverse", f"{base_sha}..{lane_head}")
    return [item.strip() for item in commit_text.splitlines() if item.strip()]


def _commit_touched_paths(commit_sha: str) -> list[str]:
    output = _git("show", "--pretty=format:", "--name-only", commit_sha)
    touched: set[str] = set()
    for raw_line in output.splitlines():
        path = raw_line.strip()
        if path:
            touched.add(path)
    return sorted(touched)


def _preflight_lane_merge_conflicts(
    *,
    base_sha: str,
    lane_execution_order: list[str],
    lane_reports: dict[str, WorkReport],
    conflict_policy: str,
) -> LaneMergePreflight:
    lane_commits: dict[str, set[str]] = {}
    lane_paths: dict[str, set[str]] = {}
    for lane_id in lane_execution_order:
        report = lane_reports.get(lane_id)
        if report is None:
            continue
        lane_head = str(report.get("head_sha", "")).strip()
        if not lane_head or lane_head == base_sha:
            continue
        try:
            commit_chain = _lane_source_commit_chain(base_sha, lane_head)
        except RuntimeError:
            continue
        if not commit_chain:
            continue
        commit_set = set(commit_chain)
        touched_paths: set[str] = set()
        for commit_sha in commit_chain:
            try:
                touched_paths.update(_commit_touched_paths(commit_sha))
            except RuntimeError:
                continue
        lane_commits[lane_id] = commit_set
        lane_paths[lane_id] = touched_paths

    conflicts: list[LaneMergePreflightConflict] = []
    for left_index, left_lane_id in enumerate(lane_execution_order):
        for right_lane_id in lane_execution_order[left_index + 1 :]:
            left_commits = lane_commits.get(left_lane_id, set())
            right_commits = lane_commits.get(right_lane_id, set())
            left_paths = lane_paths.get(left_lane_id, set())
            right_paths = lane_paths.get(right_lane_id, set())
            overlapping_commits = sorted(left_commits & right_commits)
            overlapping_paths = sorted(left_paths & right_paths)
            if not overlapping_commits and not overlapping_paths:
                continue
            conflicts.append(
                {
                    "left_lane_id": left_lane_id,
                    "right_lane_id": right_lane_id,
                    "overlapping_commits": overlapping_commits,
                    "overlapping_paths": overlapping_paths,
                }
            )

    return {
        "policy": conflict_policy,
        "lane_execution_order": list(lane_execution_order),
        "conflicts": conflicts,
    }


def _lane_preflight_conflict_summary(*, lane_id: str, preflight: LaneMergePreflight | None) -> str:
    if not isinstance(preflight, dict):
        return "preflight=none"
    raw_conflicts = preflight.get("conflicts", [])
    if not isinstance(raw_conflicts, list):
        return "preflight=none"
    related_parts: list[str] = []
    for item in raw_conflicts:
        if not isinstance(item, dict):
            continue
        left_lane_id = str(item.get("left_lane_id", "")).strip()
        right_lane_id = str(item.get("right_lane_id", "")).strip()
        if lane_id not in {left_lane_id, right_lane_id}:
            continue
        other_lane_id = right_lane_id if lane_id == left_lane_id else left_lane_id
        raw_paths = item.get("overlapping_paths", [])
        raw_commits = item.get("overlapping_commits", [])
        overlap_paths = (
            [str(path).strip() for path in raw_paths if str(path).strip()] if isinstance(raw_paths, list) else []
        )
        overlap_commits = (
            [str(commit).strip() for commit in raw_commits if str(commit).strip()]
            if isinstance(raw_commits, list)
            else []
        )
        details = [f"lane={other_lane_id}"]
        if overlap_paths:
            details.append("paths=" + ",".join(overlap_paths))
        if overlap_commits:
            details.append("commits=" + ",".join(overlap_commits))
        related_parts.append("{" + " ".join(details) + "}")
    if not related_parts:
        return "preflight=none"
    return "preflight=" + "; ".join(related_parts)


def _restore_merge_head_after_failure(base_sha: str) -> None:
    _git("reset", "--hard", base_sha)
    status_output = _git("status", "--porcelain", "--untracked-files=no")
    if status_output.strip():
        raise RuntimeError(
            "Lane merge fail-fast cleanup left tracked changes after reset: "
            + status_output.strip().replace("\n", "; ")
        )


def _cherry_pick_lane_reports(
    *,
    base_sha: str,
    lane_execution_order: list[str],
    lane_reports: dict[str, WorkReport],
    conflict_policy: str = _DEFAULT_LANE_MERGE_CONFLICT_POLICY,
    preflight: LaneMergePreflight | None = None,
) -> tuple[str, list[LaneMergeRecord]]:
    current_head = _current_sha()
    if current_head != base_sha:
        all_already_integrated = True
        for lane_id in lane_execution_order:
            report = lane_reports.get(lane_id)
            if report is None:
                continue
            lane_head = str(report.get("head_sha", "")).strip()
            if lane_head and lane_head != base_sha and not _git_is_ancestor(lane_head, "HEAD"):
                all_already_integrated = False
                break
        if all_already_integrated:
            _log(f"Lane merge: all lane commits already integrated (base={base_sha[:8]}, head={current_head[:8]})")
        elif preflight is not None and preflight.get("allow_head_mismatch"):
            _log(f"Lane merge: HEAD moved during lane execution (base={base_sha[:8]}, head={current_head[:8]})")
        else:
            raise ValidationError(
                f"Lane merge requires clean base head before cherry-pick: expected {base_sha}, got {current_head}"
            )
    if conflict_policy not in _LANE_MERGE_CONFLICT_POLICY_CHOICES:
        raise ValidationError(
            "Invalid lane merge conflict policy: "
            f"{conflict_policy!r}. Expected one of {', '.join(_LANE_MERGE_CONFLICT_POLICY_CHOICES)}."
        )

    merge_records: list[LaneMergeRecord] = []
    merge_record_by_lane: dict[str, LaneMergeRecord] = {}
    deferred_lanes: list[str] = []

    for lane_id in lane_execution_order:
        lane_record: LaneMergeRecord = {
            "lane_id": lane_id,
            "lane_head_sha": "",
            "status": "pending",
            "source_commits": [],
            "applied_commits": [],
        }
        merge_record_by_lane[lane_id] = lane_record
        report = lane_reports.get(lane_id)
        if report is None:
            lane_record["status"] = "missing_report"
            merge_records.append(lane_record)
            continue

        lane_head = str(report.get("head_sha", "")).strip()
        lane_record["lane_head_sha"] = lane_head
        if not lane_head or lane_head == base_sha:
            lane_record["status"] = "noop"
            merge_records.append(lane_record)
            continue
        if _git_is_ancestor(lane_head, "HEAD"):
            lane_record["status"] = "already_integrated"
            merge_records.append(lane_record)
            continue

        commit_chain = _lane_source_commit_chain(base_sha, lane_head)
        lane_record["source_commits"] = commit_chain
        if not commit_chain:
            lane_record["status"] = "no_commits"
            merge_records.append(lane_record)
            continue

        lane_conflict = False
        for commit_sha in commit_chain:
            if _git_is_ancestor(commit_sha, "HEAD"):
                continue
            try:
                _git("cherry-pick", commit_sha)
            except RuntimeError as e:
                lane_conflict = True
                with contextlib.suppress(RuntimeError):
                    _git("cherry-pick", "--abort")
                preflight_summary = _lane_preflight_conflict_summary(lane_id=lane_id, preflight=preflight)
                conflict_message = (
                    f"Lane merge conflict for lane '{lane_id}' on commit {commit_sha} "
                    f"(policy={conflict_policy}; {preflight_summary}): {e}"
                )
                if conflict_policy == "skip_lane":
                    lane_record["status"] = "skipped_conflict"
                    _log(conflict_message)
                    break
                if conflict_policy == "defer_lane":
                    lane_record["status"] = "deferred_pending_retry"
                    deferred_lanes.append(lane_id)
                    _log(conflict_message)
                    break
                try:
                    _restore_merge_head_after_failure(base_sha)
                except RuntimeError as restore_error:
                    raise RuntimeError(f"{conflict_message}; fail-fast cleanup failed: {restore_error}") from e
                raise RuntimeError(
                    "Lane merge failed for lane "
                    f"'{lane_id}' on commit {commit_sha} (policy={conflict_policy}; {preflight_summary}): {e}"
                ) from e
            lane_record["applied_commits"].append(_current_sha())

        if lane_conflict:
            merge_records.append(lane_record)
            continue
        lane_record["status"] = "applied" if lane_record["applied_commits"] else "already_integrated"
        merge_records.append(lane_record)
        current_head = _current_sha()

    if deferred_lanes:
        deferred_failures: list[str] = []
        for lane_id in deferred_lanes:
            lane_record = merge_record_by_lane.get(lane_id)
            if lane_record is None:
                continue
            lane_record["status"] = "deferred_retry"
            lane_conflict = False
            for commit_sha in lane_record["source_commits"]:
                if _git_is_ancestor(commit_sha, "HEAD"):
                    continue
                try:
                    _git("cherry-pick", commit_sha)
                except RuntimeError as e:
                    lane_conflict = True
                    with contextlib.suppress(RuntimeError):
                        _git("cherry-pick", "--abort")
                    preflight_summary = _lane_preflight_conflict_summary(lane_id=lane_id, preflight=preflight)
                    deferred_failures.append(f"lane '{lane_id}' commit {commit_sha} ({preflight_summary}): {e}")
                    _log(
                        f"Lane deferred replay conflict for lane '{lane_id}' on commit {commit_sha} "
                        f"(policy={conflict_policy}; {preflight_summary}): {e}"
                    )
                    break
                lane_record["applied_commits"].append(_current_sha())
            if lane_conflict:
                lane_record["status"] = "deferred_conflict"
            else:
                lane_record["status"] = (
                    "applied_after_defer" if lane_record["applied_commits"] else "already_integrated"
                )
            current_head = _current_sha()
        if deferred_failures:
            raise RuntimeError("Lane merge failed after deferred replay conflicts: " + "; ".join(deferred_failures))

    return current_head, merge_records


def _run_integration_acceptance_checks(
    *,
    base_sha: str,
    merged_head_sha: str,
    lane_execution_order: list[str],
    lane_merge_records: list[LaneMergeRecord],
) -> list[WorkReportTest]:
    checks: list[WorkReportTest] = []

    def _record(name: str, *, passed: bool, output: str) -> None:
        checks.append({"name": name, "result": "pass" if passed else "fail", "output": output})

    current_head = _current_sha()
    _record(
        "integration/head_matches_merged_sha",
        passed=current_head == merged_head_sha,
        output=f"current={current_head} merged={merged_head_sha}",
    )

    try:
        merged_descends_from_base = _git_is_ancestor(base_sha, merged_head_sha)
        merge_base_output = f"base={base_sha} merged={merged_head_sha}"
    except RuntimeError as e:
        merged_descends_from_base = False
        merge_base_output = f"base={base_sha} merged={merged_head_sha} error={e}"
    _record(
        "integration/merged_head_descends_from_base",
        passed=merged_descends_from_base,
        output=merge_base_output,
    )

    recorded_order = [record["lane_id"] for record in lane_merge_records]
    _record(
        "integration/provenance_order_matches_execution",
        passed=recorded_order == lane_execution_order,
        output=f"recorded={recorded_order} expected={lane_execution_order}",
    )

    try:
        status_output = _git("status", "--porcelain", "--untracked-files=no")
    except RuntimeError as e:
        status_output = f"error={e}"
        worktree_clean = False
    else:
        worktree_clean = not bool(status_output.strip())
    _record(
        "integration/worktree_clean_after_merge",
        passed=worktree_clean,
        output=status_output if status_output else "clean",
    )

    failures = [test["name"] for test in checks if test.get("result") != "pass"]
    if failures:
        raise ValidationError("Integration acceptance checks failed on merged head: " + ", ".join(failures))
    return checks


def _is_valid_ref(ref: str) -> bool:
    """Check that *ref* is a valid git rev (no argument injection)."""
    try:
        _resolve_commit_oid(ref)
        return True
    except (RuntimeError, ValidationError):
        return False


def _resolve_commit_oid(ref: str) -> str:
    normalized_ref = ref.strip()
    if not normalized_ref:
        raise ValidationError("git ref must be non-empty")
    return _git("rev-parse", "--verify", f"{normalized_ref}^{{commit}}")


def _current_sha() -> str:
    return _git("rev-parse", "HEAD")


def _diff(base: str, head: str) -> str:
    return _git("diff", f"{base}..{head}")


def _truncate_diff(diff: str, max_chars: int = _MAX_DIFF_CHARS) -> tuple[str, bool]:
    if len(diff) <= max_chars:
        return diff, False
    original_len = len(diff)
    marker = f"\n... [diff truncated: {original_len} -> {max_chars} chars]\n"
    truncated = diff[:max_chars] + marker
    return truncated, True


def _log_oneline(base: str, head: str) -> str:
    return _git("log", "--oneline", f"{base}..{head}")


def _is_git_repo_root(path: Path) -> bool:
    return (path / ".git").exists() or (path / ".git").is_file()


def _parse_porcelain_path(raw: str) -> str:
    text = raw.strip()
    if " -> " in text:
        text = text.split(" -> ", 1)[1]
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        text = text[1:-1]
    return text.replace("\\", "/")


def _dirty_tracked_paths(root: Path | None = None) -> list[str]:
    repo_root = root if root is not None else ROOT
    if not _is_git_repo_root(repo_root):
        return []
    if root is not None:
        status = _git_at(repo_root, "status", "--porcelain")
    else:
        status = _git("status", "--porcelain")
    dirty: list[str] = []
    for raw in status.splitlines():
        if len(raw) < 3:
            continue
        xy = raw[:2]
        if xy == "??":
            # Known local scratch files are usually untracked; ignore them.
            continue
        path = _parse_porcelain_path(raw[3:])
        if not path or path.startswith(".loop/"):
            continue
        dirty.append(path)
    return sorted(set(dirty))


def _reset_bus() -> None:
    """Remove stale bus files from a previous run."""
    removed = 0
    for f in _RESETTABLE_FILES:
        if f.is_file():
            f.unlink()
            removed += 1
    if removed:
        _log(f"Reset: removed {removed} stale bus file(s)")


def _sync_task_card(task_path: str, paths: LoopPaths | None = None) -> None:
    """Copy external task card to .loop/task_card.json if it lives elsewhere."""
    resolved_paths = _resolve_paths(paths)
    task_card_path = resolved_paths.task_card
    src = Path(task_path)
    if not src.is_file():
        return
    try:
        if src.resolve() == task_card_path.resolve():
            return
    except OSError:
        pass
    task_card_path.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    _log(f"Synced task card: {src} -> {task_card_path}")


def _task_card_status_targets(task_path: str, paths: LoopPaths | None = None) -> list[Path]:
    resolved_paths = _resolve_paths(paths)
    targets = [resolved_paths.task_card]
    source = Path(task_path)
    try:
        if _normalized_abs(source) == _normalized_abs(resolved_paths.task_card):
            return targets
    except OSError:
        pass
    targets.append(source)
    return targets


def _write_task_card_status(task_path: str, status: str, paths: LoopPaths | None = None) -> None:
    updated_targets: list[str] = []
    for target in _task_card_status_targets(task_path, paths=paths):
        payload = _read_json_if_exists(target)
        if not isinstance(payload, dict):
            continue
        current_status = payload.get("status")
        if current_status == status:
            continue
        payload["status"] = status
        _atomic_write_json(target, payload)
        updated_targets.append(_display_path(target))
    if updated_targets:
        _log(f"Task card status -> {status}: {', '.join(updated_targets)}")


def _resolve_task_path(task_ref: str | None) -> str | None:
    """Resolve a task ID or path to an absolute task card path.

    Accepts:
      - Full path to a JSON file
      - A task ID like 'T-601' -> finds .loop/tasks/T-601-*.json
      - None -> returns None (caller falls back to default)
    """
    if task_ref is None:
        return None
    p = Path(task_ref)
    if p.is_file():
        return str(p)
    try:
        normalized = _validate_task_id_arg(task_ref)
    except ValidationError:
        return task_ref
    try:
        resolved = _resolve_task_card_path_by_id(normalized)
    except ConfigError:
        return task_ref
    if resolved is not None:
        return str(resolved)
    return task_ref


def _normalize_task_dependencies(task_card: dict, *, source: Path, task_id: str) -> list[str]:
    dependencies: list[str] = []
    seen: dict[str, str] = {}
    for field_name in _DEPENDENCY_FIELDS:
        if field_name not in task_card:
            continue
        raw = task_card.get(field_name)
        if raw is None:
            continue
        if not isinstance(raw, list):
            raise ConfigError(f"task card {source}: field '{field_name}' must be a list of task IDs")
        for index, item in enumerate(raw):
            location = f"{field_name}[{index}]"
            if not isinstance(item, str) or not item.strip():
                raise ConfigError(f"task card {source}: field '{location}' must be a non-empty task ID string")
            dependency_id = item.strip()
            try:
                _validate_task_id_arg(dependency_id)
            except ValidationError as e:
                raise ConfigError(f"task card {source}: field '{location}' must be a valid task ID: {e}") from e
            if task_id and dependency_id == task_id:
                raise ConfigError(f"task card {source}: task_id '{task_id}' must not depend on itself")
            first_seen = seen.get(dependency_id)
            if first_seen is not None:
                msg = (
                    f"task card {source}: duplicate dependency '{dependency_id}' "
                    f"at '{location}' (first seen at '{first_seen}')"
                )
                raise ConfigError(msg)
            seen[dependency_id] = location
            dependencies.append(dependency_id)
    return dependencies


def _normalize_lane_owner_path(*, source: Path, lane_id: str, location: str, raw_value: object) -> str:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ConfigError(
            f"task card {source}: field '{location}' in lane '{lane_id}' must be a non-empty repo-relative path"
        )
    owner_path = raw_value.strip()
    if owner_path.startswith(("/", "\\")) or _WINDOWS_ABSOLUTE_PATH_PATTERN.match(owner_path):
        raise ConfigError(f"task card {source}: field '{location}' in lane '{lane_id}' must not be absolute")
    normalized_parts: list[str] = []
    for part in _PATH_SEPARATOR_PATTERN.split(owner_path):
        if part in {"", "."}:
            continue
        if part == "..":
            raise ConfigError(
                f"task card {source}: field '{location}' in lane '{lane_id}' must not contain traversal segments"
            )
        normalized_parts.append(part)
    normalized = "/".join(normalized_parts)
    if not normalized:
        raise ConfigError(
            f"task card {source}: field '{location}' in lane '{lane_id}' must be a non-empty repo-relative path"
        )
    if any(char in _OWNER_PATH_GLOB_CHARS for char in normalized):
        raise ConfigError(
            f"task card {source}: field '{location}' in lane '{lane_id}' must use literal paths without glob patterns"
        )
    return normalized


def _owner_paths_overlap(path_a: str, path_b: str) -> bool:
    a_parts = path_a.split("/")
    b_parts = path_b.split("/")
    if len(a_parts) <= len(b_parts):
        return b_parts[: len(a_parts)] == a_parts
    return a_parts[: len(b_parts)] == b_parts


def _normalize_task_lanes(task_card: dict, *, source: Path) -> list[TaskLane]:
    if "lanes" not in task_card:
        return []
    raw_lanes = task_card.get("lanes")
    if raw_lanes is None:
        return []
    if not isinstance(raw_lanes, list):
        raise ConfigError(f"task card {source}: field 'lanes' must be a list of lane definitions")

    normalized_lanes: list[TaskLane] = []
    lanes_by_id: dict[str, TaskLane] = {}
    lane_ids_in_order: list[str] = []
    owner_claims: list[tuple[str, str, str]] = []

    for lane_index, lane_raw in enumerate(raw_lanes):
        lane_location = f"lanes[{lane_index}]"
        if not isinstance(lane_raw, dict):
            raise ConfigError(f"task card {source}: field '{lane_location}' must be a JSON object")

        lane_id_raw = lane_raw.get("lane_id")
        if not isinstance(lane_id_raw, str) or not lane_id_raw.strip():
            raise ConfigError(f"task card {source}: field '{lane_location}.lane_id' must be a non-empty string")
        lane_id = lane_id_raw.strip()
        if not _LANE_ID_PATTERN.fullmatch(lane_id):
            raise ConfigError(
                f"task card {source}: field '{lane_location}.lane_id' must match pattern "
                r"'^[A-Za-z0-9][A-Za-z0-9_-]*$'"
            )
        if lane_id in lanes_by_id:
            raise ConfigError(f"task card {source}: duplicate lane_id '{lane_id}'")

        owner_paths_raw = lane_raw.get("owner_paths")
        if not isinstance(owner_paths_raw, list) or not owner_paths_raw:
            raise ConfigError(
                f"task card {source}: field '{lane_location}.owner_paths' must be a non-empty list of paths"
            )
        owner_paths: list[str] = []
        seen_owner_paths: set[str] = set()
        for owner_index, raw_owner in enumerate(owner_paths_raw):
            owner_location = f"{lane_location}.owner_paths[{owner_index}]"
            owner_path = _normalize_lane_owner_path(
                source=source,
                lane_id=lane_id,
                location=owner_location,
                raw_value=raw_owner,
            )
            if owner_path in seen_owner_paths:
                raise ConfigError(f"task card {source}: duplicate owner_paths entry '{owner_path}' in lane '{lane_id}'")
            seen_owner_paths.add(owner_path)
            owner_paths.append(owner_path)
            owner_claims.append((owner_path, lane_id, owner_location))

        depends_on: list[str] = []
        depends_on_raw = lane_raw.get("depends_on")
        if depends_on_raw is not None:
            if not isinstance(depends_on_raw, list):
                raise ConfigError(f"task card {source}: field '{lane_location}.depends_on' must be a list of lane IDs")
            seen_depends_on: dict[str, str] = {}
            for dep_index, dep_raw in enumerate(depends_on_raw):
                dep_location = f"{lane_location}.depends_on[{dep_index}]"
                if not isinstance(dep_raw, str) or not dep_raw.strip():
                    raise ConfigError(f"task card {source}: field '{dep_location}' must be a non-empty lane ID string")
                dep_id = dep_raw.strip()
                if dep_id == lane_id:
                    raise ConfigError(f"task card {source}: lane '{lane_id}' must not depend on itself")
                first_seen = seen_depends_on.get(dep_id)
                if first_seen is not None:
                    raise ConfigError(
                        f"task card {source}: duplicate lane dependency '{dep_id}' at '{dep_location}' "
                        f"(first seen at '{first_seen}')"
                    )
                seen_depends_on[dep_id] = dep_location
                depends_on.append(dep_id)

        lane: TaskLane = {
            "lane_id": lane_id,
            "owner_paths": owner_paths,
        }
        if "depends_on" in lane_raw:
            lane["depends_on"] = depends_on

        backend_preference_raw = lane_raw.get("backend_preference")
        if backend_preference_raw is not None:
            if not isinstance(backend_preference_raw, str) or not backend_preference_raw.strip():
                raise ConfigError(
                    f"task card {source}: field '{lane_location}.backend_preference' must be a non-empty string"
                )
            lane["backend_preference"] = backend_preference_raw.strip()

        acceptance_checks_raw = lane_raw.get("acceptance_checks")
        if acceptance_checks_raw is not None:
            if not isinstance(acceptance_checks_raw, list):
                raise ConfigError(
                    f"task card {source}: field '{lane_location}.acceptance_checks' must be a list of strings"
                )
            acceptance_checks: list[str] = []
            for check_index, check_raw in enumerate(acceptance_checks_raw):
                check_location = f"{lane_location}.acceptance_checks[{check_index}]"
                if not isinstance(check_raw, str) or not check_raw.strip():
                    raise ConfigError(f"task card {source}: field '{check_location}' must be a non-empty string")
                acceptance_checks.append(check_raw.strip())
            lane["acceptance_checks"] = acceptance_checks

        lanes_by_id[lane_id] = lane
        lane_ids_in_order.append(lane_id)
        normalized_lanes.append(lane)

    for lane_id in lane_ids_in_order:
        lane = lanes_by_id[lane_id]
        for dep_id in lane.get("depends_on", []):
            if dep_id not in lanes_by_id:
                raise ConfigError(f"task card {source}: lane '{lane_id}' depends_on unknown lane_id '{dep_id}'")

    claim_count = len(owner_claims)
    for first_index in range(claim_count):
        first_path, first_lane_id, first_location = owner_claims[first_index]
        for second_index in range(first_index + 1, claim_count):
            second_path, second_lane_id, second_location = owner_claims[second_index]
            if first_lane_id == second_lane_id:
                continue
            if _owner_paths_overlap(first_path, second_path):
                raise ConfigError(
                    f"task card {source}: owner_paths overlap across lanes: "
                    f"'{first_path}' ({first_location}, lane '{first_lane_id}') conflicts with "
                    f"'{second_path}' ({second_location}, lane '{second_lane_id}')"
                )

    return normalized_lanes


def _detect_graph_cycle(graph: dict[str, list[str]], *, first_node: str | None = None) -> list[str] | None:
    visited: set[str] = set()
    in_stack: set[str] = set()
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        visited.add(node)
        in_stack.add(node)
        stack.append(node)
        for dep in graph.get(node, []):
            if dep not in graph:
                continue
            if dep in in_stack:
                start_index = stack.index(dep)
                return [*stack[start_index:], dep]
            if dep not in visited:
                cycle = visit(dep)
                if cycle is not None:
                    return cycle
        stack.pop()
        in_stack.remove(node)
        return None

    ordered_nodes: list[str] = []
    if first_node and first_node in graph:
        ordered_nodes.append(first_node)
    for node in sorted(graph):
        if not ordered_nodes or node != ordered_nodes[0]:
            ordered_nodes.append(node)

    for node in ordered_nodes:
        if node in visited:
            continue
        cycle = visit(node)
        if cycle is not None:
            return cycle
    return None


def _plan_lane_execution_stages(lanes: list[TaskLane], *, source: Path) -> list[list[str]]:
    if not lanes:
        return []

    lane_order: list[str] = []
    dependencies_by_lane: dict[str, list[str]] = {}
    dependents_by_lane: dict[str, list[str]] = {}

    for lane in lanes:
        lane_id = str(lane["lane_id"])
        lane_order.append(lane_id)
        dependencies = [str(dep).strip() for dep in cast(list[str], lane.get("depends_on", [])) if str(dep).strip()]
        dependencies_by_lane[lane_id] = dependencies
        dependents_by_lane[lane_id] = []

    lane_order_index = {lane_id: idx for idx, lane_id in enumerate(lane_order)}
    for lane_id in lane_order:
        for dep_id in dependencies_by_lane[lane_id]:
            if dep_id not in dependencies_by_lane:
                raise ConfigError(
                    f"task card {source}: lane '{lane_id}' depends_on missing lane '{dep_id}'. "
                    "Add the missing lane definition or remove the dependency."
                )
            dependents_by_lane[dep_id].append(lane_id)

    indegree_by_lane = {lane_id: len(dependencies_by_lane[lane_id]) for lane_id in lane_order}
    current_stage = [lane_id for lane_id in lane_order if indegree_by_lane[lane_id] == 0]
    stages: list[list[str]] = []
    visited_count = 0
    while current_stage:
        stages.append(list(current_stage))
        next_stage: list[str] = []
        for lane_id in current_stage:
            visited_count += 1
            for dependent_id in dependents_by_lane[lane_id]:
                indegree_by_lane[dependent_id] -= 1
                if indegree_by_lane[dependent_id] == 0:
                    next_stage.append(dependent_id)
        next_stage.sort(key=lambda lane_id: lane_order_index[lane_id])
        current_stage = next_stage

    if visited_count != len(lane_order):
        cycle = _detect_graph_cycle(
            dependencies_by_lane,
            first_node=(lane_order[0] if lane_order else None),
        )
        cycle_text = " -> ".join(cycle) if cycle else "<unresolved cycle>"
        raise ConfigError(
            f"task card {source}: lane dependency cycle detected: {cycle_text}. "
            "Update lanes.depends_on so lane dependencies form a DAG."
        )

    return stages


def _task_lane_execution_stages(task_card: TaskCard, *, source: Path) -> list[list[str]]:
    lanes_raw = task_card.get("lanes")
    if not isinstance(lanes_raw, list) or not lanes_raw:
        return []
    return _plan_lane_execution_stages(cast(list[TaskLane], lanes_raw), source=source)


def _task_card_candidate_paths(task_id: str, *, paths: LoopPaths | None = None) -> list[Path]:
    resolved_paths = _resolve_paths(paths)
    tasks_dir = resolved_paths.dir / "tasks"
    if not tasks_dir.is_dir():
        return []
    candidates: list[Path] = []
    for pattern in (f"{task_id}_*.json", f"{task_id}-*.json", f"{task_id}.json"):
        candidates.extend(sorted(tasks_dir.glob(pattern)))
    return candidates


def _resolve_task_card_path_by_id(task_id: str, *, paths: LoopPaths | None = None) -> Path | None:
    candidates = _task_card_candidate_paths(task_id, paths=paths)
    if len(candidates) > 1:
        names = ", ".join(path.name for path in candidates)
        raise ConfigError(f"multiple task cards found for task_id {task_id!r}: {names}")
    if len(candidates) == 1:
        return candidates[0]

    resolved_paths = _resolve_paths(paths)
    tasks_dir = resolved_paths.dir / "tasks"
    if not tasks_dir.is_dir():
        return None

    scanned_matches: list[Path] = []
    for path in sorted(tasks_dir.glob("*.json")):
        payload = _read_json_if_exists(path)
        if not isinstance(payload, dict):
            continue
        payload_task_id = payload.get("task_id")
        if isinstance(payload_task_id, str) and payload_task_id.strip() == task_id:
            scanned_matches.append(path)
    if len(scanned_matches) > 1:
        names = ", ".join(path.name for path in scanned_matches)
        raise ConfigError(f"multiple task cards found for task_id {task_id!r}: {names}")
    if scanned_matches:
        return scanned_matches[0]
    return None


def _is_path_shaped(pattern: str) -> bool:
    """Return True when a string looks like a filesystem path or glob pattern.

    A path-shaped pattern either contains a path separator (``/`` or ``\\``),
    contains a glob metacharacter (``*``, ``?``, ``[``), or is a whitespace-free
    token (bare filename or directory). Free-text prose — whitespace with no
    path separator and no glob metacharacter — is rejected.
    """
    if not pattern.strip():
        return False
    if "/" in pattern or "\\" in pattern:
        return True
    if any(ch in pattern for ch in "*?["):
        return True
    return not any(ch.isspace() for ch in pattern)


_TASK_REF_RE = re.compile(r"#(t-\d+)", re.IGNORECASE)


def _foreign_commit_paths(
    base_sha: str,
    head_sha: str,
    task_id: str,
    *,
    repo_root: Path | None = None,
) -> set[str]:
    """``base..head`` 里**不属于本任务**的提交所触达的路径（T-4479/T-5356 实测）。

    现场（2026-12-02）：T-5356 的 scope 违规报了 8 条，其中
    - 6 条 `releases/dsh-web-tui-023rc3-20261202/*` 来自 `7baa573`（**T-6173**），
    - 1 条 `scripts/compaction_canonical.json` 来自 `8f08079`（**T-6166**），
    - 只有 `scripts/validate.py` 真是它自己改的。

    原因是 `base..head` 覆盖了**同时段其它 agent 在本仓的提交**——`git diff` 分不清
    谁改的。多 agent 共用工作区时这会把别人的产出算到本 worker 头上，给出一个
    谁也修不动的失败。

    这里按提交信息里的 `#T-<id>` 归属判定：**只要某路径被任一「非本任务」的提交
    碰过，就把它从越界判定里剔除**。这是**单向放宽**——worker 自己越界的文件仍会被
    抓（它只出现在自己的提交里）；不在范围里的改动照旧按原逻辑处理。
    """
    if not base_sha or not head_sha or base_sha == head_sha or not task_id:
        return set()
    root = repo_root if repo_root is not None else ROOT
    marker = task_id.lower()  # 与 _TASK_REF_RE 的捕获组同形（不含 '#'）
    try:
        log = subprocess.run(
            ["git", "-C", str(root), "log", "--format=%H%x09%s", f"{base_sha}..{head_sha}"],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if log.returncode != 0:
        return set()

    foreign: set[str] = set()
    for line in log.stdout.splitlines():
        if "\t" not in line:
            continue
        sha, subject = line.split("\t", 1)
        # 归属判据：**只有明确声明了别的任务号**才算他人提交。
        # 刻意不用「不含本任务号即他人」——那会 fail-open：worker 提交时忘了写
        # `#T-<id>`，它自己的越界文件就会被当成本他人产出而放行。
        claimed = {m.lower() for m in _TASK_REF_RE.findall(subject)}
        if not claimed or marker in claimed:
            continue
        try:
            show = subprocess.run(
                [
                    "git",
                    "-C",
                    str(root),
                    # Same escaping rule as `_changed_paths_since`: this set is
                    # subtracted from that one in `_own_round_paths`, so a non-ASCII
                    # path must be spelled identically on both sides — otherwise the
                    # foreign path stays in the round's own paths *and* the round's
                    # real path looks foreign (T-4542, 2026-12-12).
                    "-c",
                    "core.quotepath=false",
                    "show",
                    "--name-only",
                    "--no-renames",
                    "--format=",
                    sha.strip(),
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if show.returncode != 0:
            continue
        foreign.update(p.strip() for p in show.stdout.splitlines() if p.strip())
    return foreign


def _changed_paths_since(
    base_sha: str,
    head_sha: str,
    *,
    repo_root: Path | None = None,
) -> list[str]:
    """Paths a round touched, as ``git diff --name-only`` reports them (T-5645).

    Renames are reported as both sides so a move cannot smuggle an out-of-scope
    file past the gate. Any git failure is treated as "no evidence": the caller
    then falls back to the reviewer rather than silently passing.

    ``-c core.quotepath=false`` is load-bearing for non-ASCII names (T-4542
    2026-12-12): git's default quotes any path outside ASCII as
    ``"plans/4542-\\346\\212\\245..."`` — literal quotes plus octal escapes — which
    can never equal the card's ``in_scope`` entry, so a worker that edited exactly
    the file it was told to edit was failed as out-of-scope (rc=10). ``-c`` must sit
    before the subcommand or git reads it as a pathspec.
    """
    if not base_sha or not head_sha or base_sha == head_sha:
        return []
    root = repo_root if repo_root is not None else ROOT
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "core.quotepath=false",
            "diff",
            "--name-only",
            "--no-renames",
            "--diff-filter=ACMRDT",
            f"{base_sha}..{head_sha}",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


_PATH_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")


def _looks_path_shaped(value: str) -> bool:
    """Whether an ``in_scope`` entry can be used as a path pattern.

    Cards legitimately carry prose in ``in_scope`` ("除 NOTES.md 之外的任何文件").
    Treating prose as a pattern would either match everything or nothing, so it is
    skipped instead of guessed at.

    T-4542 (2026-12-12): the discriminator used to be "contains CJK → prose", which
    threw away *legitimate Chinese filenames*: a card declaring
    ``.github/plans/4542-报告…清单-2026-12-03.md`` lost that entry — it was neither
    matched nor counted by ``_card_scope_violations``' early return — and the round
    was failed for editing exactly that file. Skip on **shape**, not on script:
    prose has whitespace, or has neither a separator nor an extension, so
    ``报告.md`` / ``docs/中文/报告.md`` are paths and ``说明：只改这一个文件`` is not.

    Widening this only widens "may be used as a pattern": ``_scope_path_matches``
    still has to match a real diff path, so a newly accepted CJK string that names
    nothing matches nothing (no wildcard behaviour — pinned by
    ``test_cjk_patterns_do_not_behave_like_wildcards``).
    """
    text = value.strip().strip("`")
    if not text or any(ch.isspace() for ch in text):
        return False
    return "/" in text or _PATH_EXT_RE.search(text) is not None


def _scope_path_matches(path: str, patterns: list[str]) -> bool:
    for raw in patterns:
        if not _looks_path_shaped(raw):
            continue
        # T-6349: normalize through the same helper the whitelist renderer uses,
        # so ``./src/a.py``, ``src/../lib/y.py`` and repo-root absolute paths
        # mean the same thing on both sides of the gate.
        pattern = _normalize_scope_pattern(raw)
        if not pattern:
            continue
        for candidate in _scope_pattern_variants(pattern):
            if candidate.endswith("/"):
                if path == candidate.rstrip("/") or path.startswith(candidate):
                    return True
                continue
            if fnmatch.fnmatch(path, candidate):
                return True
            if fnmatch.fnmatch(path, candidate.rstrip("/") + "/**"):
                return True
            if fnmatch.fnmatch(path, candidate.rstrip("/") + "/*"):
                return True
    return False


def _scope_pattern_variants(pattern: str) -> list[str]:
    """The pattern plus its zero-directory form (``docs/**/*.md`` → ``docs/*.md``).

    ``fnmatch`` has no concept of ``**``: it treats it as a single ``*`` that does
    not cross ``/``, so ``docs/**/*.md`` does *not* match ``docs/a.md``. A card that
    declares a recursive glob would therefore advertise a path the gate rejects —
    the exact advised-but-rejected failure this card exists to kill. Collapsing the
    ``**/`` segment restores the intended "any depth" meaning for the zero-depth
    case; deeper paths are already matched by ``_normalize_scope_pattern``'s
    trailing ``/**`` expansion.
    """
    variants = [pattern]
    if "**/" in pattern:
        collapsed = pattern.replace("**/", "")
        if collapsed and collapsed != pattern:
            variants.append(collapsed)
    return variants


_MANIFEST_LOCK_PAIRS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # 声明依赖变更的清单文件 → 必须同步重写的锁文件（机械后果）。
    # T-5502 实测：卡里 in_scope 有 pyproject.toml 无 uv.lock，worker 加依赖后
    # 锁文件必须跟着改，却被判 scope violation → blocked、rc=10，白跑一轮；
    # 而它的改动本身是对的（commit f5940a0，主仓复跑验收 31 passed）。
    # 与 tests/ 同类：**声明的改动的机械后果必须视为在 scope 内**。
    ("pyproject.toml", ("uv.lock", "poetry.lock", "Pipfile.lock")),
    ("requirements.txt", ("uv.lock", "requirements.lock")),
    ("Pipfile", ("Pipfile.lock",)),
    ("package.json", ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "npm-shrinkwrap.json")),
    ("Cargo.toml", ("Cargo.lock",)),
    ("go.mod", ("go.sum",)),
    ("Gemfile", ("Gemfile.lock",)),
    ("composer.json", ("composer.lock",)),
    ("pubspec.yaml", ("pubspec.lock",)),
)


def _implied_lock_patterns(patterns: list[str]) -> list[str]:
    """清单文件在 scope 内时，其锁文件一并视为在 scope 内。

    只做**单向放宽**：清单不在 scope 内时不会凭空放行锁文件，所以越界仍然拦得住。
    """
    implied: list[str] = []
    for manifest, locks in _MANIFEST_LOCK_PAIRS:
        if _scope_path_matches(manifest, patterns):
            implied.extend(locks)
    return implied


def _card_scope_violations(card: dict, changed_paths: list[str]) -> list[dict[str, str]]:
    """Changed paths that fall outside the card's own ``in_scope`` (T-5645).

    A card that declares no path-shaped ``in_scope`` makes no scope claim, so it
    cannot violate one; the gate stays out of the way of pre-existing cards.

    锁文件按 ``_implied_lock_patterns`` 放宽：清单文件（pyproject.toml 等）在
    in_scope 内时，其锁文件是依赖变更的机械后果，不算越界（T-5502 实测）。
    """
    patterns = [str(x) for x in (card.get("in_scope") or [])]
    if not any(_looks_path_shaped(p) for p in patterns):
        return []
    effective = patterns + _implied_lock_patterns(patterns)
    return [
        {"path": path, "reason": "out_of_scope"}
        for path in changed_paths
        if not _scope_path_matches(path, effective)
    ]


def _scope_violation_message(violations: list[dict[str, str]]) -> str:
    listed = ", ".join(v.get("path", "?") for v in violations)
    return (
        f"scope violation: this round changed {len(violations)} path(s) outside the card's "
        f"in_scope — {listed}. The card's in_scope is an acceptance item, not a hint; "
        "revert the extra paths or widen in_scope on the card first."
    )


def _scope_whitelist_empty_message(changed_paths: list[str]) -> str:
    """Distinct reason for the empty-whitelist branch (round-1 review).

    "changed N paths outside in_scope" is a lie when the card declares *no*
    in_scope at all: the worker cannot tell whether it overstepped or the card is
    unusable, and the two need opposite fixes. This message names the card as the
    defect, and lists the paths so the round stays diagnosable.
    """
    listed = ", ".join(changed_paths) if changed_paths else "<none>"
    return (
        "scope violation: the task card declares no usable in_scope path "
        "(allowed_files is empty), so no change can be in scope — the round is failed "
        "closed instead of being reviewed. Paths this round produced: "
        f"{listed}. Fix the card (list the real files under in_scope) or revert the "
        "changes; do not treat an empty whitelist as permission."
    )


_PM_SIDE_AC_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"notes?\s*追加", "worker_cannot_write_pm"),
    (r"追加.*(notes?|备注)", "worker_cannot_write_pm"),
    (r"回写\s*(到\s*)?PM", "worker_cannot_write_pm"),
    (r"更新\s*PM", "worker_cannot_write_pm"),
    (r"登记(到)?\s*PM", "worker_cannot_write_pm"),
    (r"PM\s*(状态|里|中)", "worker_cannot_write_pm"),
    (r"状态\s*(改|置|回|更新)", "worker_cannot_write_pm"),
)


def _unexecutable_acceptance(card: dict) -> list[dict[str, object]]:
    """Acceptance criteria that ask for actions the worker has no tool for (T-5645).

    The worker holds file and shell tools; it cannot write PM. An AC that says
    "在 notes 追加一行" or "把 PM 状态改回 done" can therefore never be met, yet it
    used to count as a pass condition (T-5331 AC6).
    """
    flagged: list[dict[str, object]] = []
    for index, raw in enumerate(card.get("acceptance_criteria") or []):
        text = str(raw)
        for pattern, reason in _PM_SIDE_AC_PATTERNS:
            if re.search(pattern, text, flags=re.IGNORECASE):
                flagged.append({"index": index, "text": text, "reason": reason})
                break
    return flagged


def _unexecutable_acceptance_warning(flagged: list[dict[str, object]]) -> str:
    if not flagged:
        return ""
    lines = [
        "不可执行验收 (worker 无权执行; 不得据此判定通过, 请改写为文件级可验证条件):",
    ]
    for item in flagged:
        lines.append(f"- AC#{int(item['index']) + 1}: {item['text']}")
    return "\n".join(lines)


def _own_round_paths(
    task_card: dict,
    base_sha: str,
    head_sha: str,
    *,
    repo_root: Path | None = None,
) -> list[str]:
    """本轮改动路径，剔除**其它任务提交**碰过的那些（并发 agent 共用仓时必需）。

    见 `_foreign_commit_paths` 的事故说明。没有任务号或拿不到提交信息时，
    退化成原行为（`_changed_paths_since`），绝不因为"算不出归属"就放过越界。
    """
    changed = _changed_paths_since(base_sha, head_sha, repo_root=repo_root)
    if not changed:
        return changed
    task_id = str(task_card.get("task_id") or "").strip()
    # 任务号缺失时 `_foreign_commit_paths` 自己会返回空集，这里无需重复判断。
    foreign = _foreign_commit_paths(base_sha, head_sha, task_id, repo_root=repo_root)
    if not foreign:
        return changed
    return [p for p in changed if p not in foreign]


_SCOPE_SNAPSHOT_UNTRACKED_LIMIT = 5000


def _scope_workspace_snapshot(repo_root: Path, paths: LoopPaths | None = None) -> dict[str, str]:
    """Fingerprint dirty paths, including untracked files, before dispatch.

    Git/I/O failures are errors, never an empty baseline. Index and worktree
    content both count for tracked paths: a pre-existing dirty path edited again
    is this round's change. Symlinks are hashed as links, not followed outside
    the repository. Untracked paths use filesystem metadata (mode/size/mtime)
    instead of reading every file — a build cache can hold 10^5 untracked files,
    and the old per-path ``git ls-files --stage`` call made the snapshot hang.
    Directory entries (for example an untracked nested repository) are fingerprinted
    by kind — and by HEAD when nested — instead of failing dispatch.
    Gitignored untracked files are not collected, so writes to them can escape scope detection.
    """
    bus_dir = (paths.dir if paths is not None else repo_root / ".loop").resolve()
    resolved_root = repo_root.resolve()
    # Otherwise --loop-dir . excludes the entire repository and silently disables
    # the gate; observed with and without a baseline, neither emitting a warning.
    if resolved_root.is_relative_to(bus_dir):
        raise RuntimeError(f"scope bus directory must not equal or contain repo_root: {bus_dir}")

    def git_output(*args: str) -> str:
        return _git(*args) if repo_root == ROOT else _git_at(repo_root, *args)

    def git_paths(*args: str) -> set[str]:
        return set(filter(None, git_output(*args).split("\0")))

    tracked_names = git_paths("diff", "--name-only", "--no-renames", "-z")
    tracked_names |= git_paths("diff", "--cached", "--name-only", "--no-renames", "-z")
    untracked_names = git_paths("ls-files", "--others", "--exclude-standard", "-z")
    untracked_only = untracked_names - tracked_names
    # A 190k-file checkout blew the 5 MB state budget (T-5361: 41 MB state.json
    # made the next run fail before worker start). Untracked paths are diagnostic
    # only now; cap them so the snapshot stays bounded on build caches.
    if len(untracked_only) > _SCOPE_SNAPSHOT_UNTRACKED_LIMIT:
        _log(
            "scope workspace snapshot: untracked entries ({}) exceed cap {}; "
            "omitting untracked paths from the diagnostic snapshot".format(
                len(untracked_only), _SCOPE_SNAPSHOT_UNTRACKED_LIMIT
            ),
            paths=paths,
        )
        untracked_names = set()
        untracked_only = set()

    # One index query for the whole snapshot. The previous implementation ran
    # `git ls-files --stage -- <name>` once per dirty path; on a checkout with
    # ~190k untracked files that kept the worker from starting for minutes.
    staged_by_path: dict[str, list[str]] = {}
    if tracked_names:
        for entry in git_output("ls-files", "--stage", "-z").split("\0"):
            if not entry or "\t" not in entry:
                continue
            meta, path_name = entry.split("\t", 1)
            staged_by_path.setdefault(path_name, []).append(meta)

    def dir_fingerprint(path: Path) -> bytes:
        nested_git = (path / ".git").exists()
        if nested_git:
            try:
                nested_head = _git_at(path, "rev-parse", "HEAD").strip()
            except RuntimeError:
                nested_head = "unborn"
            return b"nested-git:" + nested_head.encode("utf-8")
        return b"dir:"

    parent_cache: dict[Path, Path] = {}

    def in_bus(path: Path) -> bool:
        parent = parent_cache.get(path.parent)
        if parent is None:
            parent = path.parent.resolve()
            parent_cache[path.parent] = parent
        return (parent / path.name).is_relative_to(bus_dir)

    snapshot: dict[str, str] = {}
    for name in sorted(tracked_names | untracked_names):
        path = repo_root / name
        # ATR's own bus/log writes are not worker changes (including custom
        # loop directories). Do not rely on the repository ignoring .loop.
        if in_bus(path):
            continue
        if name in untracked_only:
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                snapshot[name] = hashlib.sha256(b"missing:").hexdigest()
                continue
            except OSError:
                snapshot[name] = hashlib.sha256(b"stat-error:").hexdigest()
                continue
            mode = st.st_mode
            if stat.S_ISLNK(mode):
                content = b"link:" + os.fsencode(os.readlink(path))
            elif stat.S_ISDIR(mode):
                content = dir_fingerprint(path)
            elif stat.S_ISREG(mode):
                content = b"untracked-meta:" + f"{mode}:{st.st_size}:{st.st_mtime_ns}".encode("ascii")
            else:
                content = b"other:" + str(mode).encode("ascii")
            snapshot[name] = hashlib.sha256(content).hexdigest()
            continue
        if path.is_symlink():
            content = b"link:" + os.fsencode(os.readlink(path))
        elif path.is_file():
            content = b"file:" + path.read_bytes()
        elif not path.exists():
            content = b"missing:"
        elif path.is_dir():
            content = dir_fingerprint(path)
        else:
            # A filesystem entry outside the file/dir/link cases still gets a
            # stable type marker instead of disabling dispatch (e.g. a FIFO).
            content = b"other:" + str(path.lstat().st_mode).encode("ascii")
        staged = "\0".join(staged_by_path.get(name, []))
        snapshot[name] = hashlib.sha256(content + b"\0index:" + staged.encode("utf-8")).hexdigest()
    return snapshot

def _preserve_before_rollback(
    *, repo_root: Path, names: list[str], paths: LoopPaths | None = None,
) -> str:
    """Copy the current bytes of ``names`` into the bus dir before rewriting them.

    T-6351 review (F1): uncommitted and untracked content has no git object, so a
    rollback that overwrites a path destroys it irrecoverably — the round commit and
    ORIG_HEAD do not hold it, and no dangling object does either. Production runs this
    gate on a shared ROOT, where a human may have edited a path the round also
    committed. Copy first, then rewrite.

    Best effort by design: a backup failure must never block the rollback (leaving the
    violation in place is worse), but it is named in the returned string and the feed
    so the loss is legible instead of silent. The bus dir is excluded from
    ``_scope_workspace_snapshot``, so these copies cannot leak into the next round's
    attributed paths.

    T-6351 review B1: the directory name carries a random suffix, not just a timestamp.
    Two rollbacks inside the same wall-clock second would otherwise share one directory
    and ``copy2`` would overwrite the first round's copy, so both rounds would report
    ``saved=['own.txt']`` while only the second round's bytes survived.
    """
    stamp = f"{_ts().replace(':', '')}-{uuid.uuid4().hex[:12]}"
    dest = _resolve_paths(paths).dir / "scope-rollback-backup" / stamp
    saved: list[str] = []
    failed: list[str] = []
    for name in names:
        src = repo_root / name
        if not (src.is_file() or src.is_symlink()):
            continue  # directories and absent paths hold no content of their own
        out = dest / name
        if not out.resolve().is_relative_to(dest.resolve()):
            failed.append(name)  # a traversal in the name must not escape the bus dir
            continue
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                # Record the link itself; reading through it would copy the target.
                out.write_text("link:" + os.readlink(src), encoding="utf-8")
            else:
                shutil.copy2(src, out)
            saved.append(name)
        except (OSError, shutil.Error):
            failed.append(name)
    if not saved and not failed:
        return "pre_rollback_backup=absent"
    report = f"pre_rollback_backup={dest} saved={sorted(saved)!r}"
    if failed:
        report += f" backup_failed={sorted(failed)!r}"
    return report


def _rollback_scope_paths(
    *, base_sha: str, head_sha: str, own_round_paths: list[str],
    repo_root: Path, paths: LoopPaths | None = None,
) -> str:
    """Undo only attributed paths; never reset a shared worktree or index.

    The old HEAD in the feed and ORIG_HEAD provide recovery information. Ref
    updates use compare-and-swap as an additional guard against concurrent commits.

    T-6351 review residuals, both deliberate and reported rather than silent:

    F1 (fixed): uncommitted content on an attributed path is copied to the bus dir
    before being overwritten — it is in no git object, so the round commit, ORIG_HEAD
    and the reflog cannot recover it.
    F2 (accepted limit): when ``base..head`` also contains commits attributed to
    another task, the whole rollback is skipped and the offending commit stays in
    history. Rewinding across another agent's commits would erase their work, so the
    gate reports ``rollback skipped: foreign committed paths present`` with base/head/
    paths in the feed and fails the round anyway. This is the known case where the
    round is failed but history is not rewritten; it needs a human to unwind.
    """
    detail = f"base_sha={base_sha} head_sha={head_sha} paths={own_round_paths!r}"
    try:
        pre_head = _git_at(repo_root, "rev-parse", "HEAD")
        if head_sha != pre_head:
            result = f"rollback skipped: HEAD changed to {pre_head}; {detail}"
        elif set(_changed_paths_since(base_sha, head_sha, repo_root=repo_root)) - set(own_round_paths):
            # Rewinding across another task's commits would silently erase work.
            # F2: the violated round commit then stays in history; see the docstring.
            result = f"rollback skipped: foreign committed paths present; {detail}"
        else:
            _log(f"rollback starting; recovery_head={pre_head}; {detail}", paths=paths)
            _git_at(repo_root, "update-ref", "ORIG_HEAD", pre_head)
            backup = _preserve_before_rollback(
                repo_root=repo_root, names=list(own_round_paths), paths=paths,
            )
            _log(f"rollback backup; {backup}; {detail}", paths=paths)
            for name in own_round_paths:
                # Literal pathspecs prevent a filename containing glob syntax
                # from restoring unrelated files. restore also removes additions.
                literal = f":(literal){name}"
                tracked = _git_at(repo_root, "ls-files", "--", literal)
                existed = _git_at(repo_root, "ls-tree", "--name-only", base_sha, "--", literal)
                if tracked or existed:
                    _git_at(repo_root, "restore", f"--source={base_sha}",
                            "--staged", "--worktree", "--", literal)
                else:
                    target = repo_root / name
                    # Untracked round additions are files (snapshot contract).
                    target.unlink(missing_ok=True)
            _git_at(repo_root, "update-ref", "-m", "scope rollback", "HEAD", base_sha, pre_head)
            result = f"rollback completed; ORIG_HEAD={pre_head}; {backup}; {detail}"
    except (RuntimeError, OSError) as exc:
        result = f"撤销失败 (rollback failed): {exc}; {detail}"
    _log(result, paths=paths)
    # The failure message blames only violations; the feed holds all restored paths.
    return result.split(";", 1)[0]


def _enforce_card_scope(
    *,
    state: dict,
    task_card: dict,
    base_sha: str,
    head_sha: str,
    repo_root: Path | None = None,
    task_path: str | None = None,
    paths: LoopPaths | None = None,
) -> None:
    """Fail the round deterministically when the diff leaves the card's in_scope.

    Kept as a separate entry point so the wiring is testable: deleting the call
    site would leave ``_card_scope_violations`` green and the gate dead (the same
    gap the T-5616 review found in the dsh fallback).

    T-6349: a declared-but-unusable whitelist (``in_scope`` present, no usable
    path) is fail-closed: a round that produced changes is failed instead of being
    reviewed. ``_card_scope_violations`` still answers "no claim, no violation"
    for such cards (that is its unit contract and what legacy behaviour expects),
    but this entry point is the only place the gate is driven, so the empty answer
    must not be allowed to pass a round.

    Known residual (review round 1, deliberately not closed here): if the worker
    obeys the rendered warning and produces *no* commit, the round falls through to
    the no-change path, which can be terminal success. Closing that requires
    changing the no-change terminal semantics (``_single_round_handle_worker_noop``
    + the PM outcome mapping), which reaches outside this card's file scope and
    would flip seven existing orchestrator tests that pin "no change ⇒ not a scope
    failure". It needs its own card; the message text below is what makes the
    situation legible in the meantime.

    Deleting a pre-existing untracked path leaves it absent from the current dirty set;
    that deletion is not detected by the baseline comparison below.

    Shared-workspace attribution: uncommitted snapshot deltas cannot be attributed to
    this worker (another session may have written them), so they are recorded in
    ``scope_workspace_unattributed`` as a warning only. Scope violations and rollback
    are driven by the worker's own commit range; a violation here never rewrites or
    deletes unrelated dirty paths.
    """
    own_round_paths = _own_round_paths(task_card, base_sha, head_sha, repo_root=repo_root)
    workspace_root = repo_root if repo_root is not None else ROOT
    baseline = state.get("scope_workspace_baseline")
    workspace = (_scope_workspace_snapshot(workspace_root, paths)
                 if isinstance(baseline, dict) or (workspace_root / ".git").exists() else {})
    if isinstance(baseline, dict):
        unattributed = sorted(
            name for name, digest in workspace.items() if baseline.get(name) != digest
        )
        if unattributed:
            warning = (
                "scope_workspace_unattributed: workspace changes not present in this worker's "
                "commit; excluded from scope violation and rollback: " + ", ".join(unattributed)
            )
            state["scope_workspace_unattributed"] = unattributed
            state["scope_workspace_warning"] = warning
            _log(warning, paths=paths)
    elif workspace or not (workspace_root / ".git").exists():
        # Legacy/direct callers have no pre-dispatch snapshot. Do not attribute
        # their existing dirt to this worker; committed scope checks still run.
        warning = "scope workspace baseline absent; uncommitted paths not attributed: " + (", ".join(workspace) or "non-git ROOT")
        state["scope_workspace_warning"] = warning
        _log(warning)
        if paths is not None:
            _save_state(state, paths=paths)
    allowed_files = _allowed_files_from_in_scope(task_card.get("in_scope"))
    if not allowed_files and own_round_paths:
        rollback = _rollback_scope_paths(base_sha=base_sha, head_sha=head_sha,
                                         own_round_paths=own_round_paths,
                                         repo_root=workspace_root, paths=paths)
        _fail_with_state(
            state,
            outcome="scope_violation",
            message=_scope_whitelist_empty_message(own_round_paths) + "\n" + rollback,
            exit_code=EXIT_SCOPE_VIOLATION,
            task_path=task_path,
            paths=paths,
        )
        return
    violations = _card_scope_violations(task_card, own_round_paths)
    if not violations:
        return
    rollback = _rollback_scope_paths(base_sha=base_sha, head_sha=head_sha,
                                     own_round_paths=own_round_paths,
                                     repo_root=workspace_root, paths=paths)
    _fail_with_state(
        state,
        outcome="scope_violation",
        message=_scope_violation_message(violations) + "\n" + rollback,
        exit_code=EXIT_SCOPE_VIOLATION,
        task_path=task_path,
        paths=paths,
    )


def _in_scope_pattern_violation(item: str) -> str | None:
    """Return a reason string when an in_scope item violates the path contract."""
    if "\n" in item or "\r" in item:
        return "contains a newline character"
    if len(item) > _MAX_IN_SCOPE_PATTERN_LENGTH:
        return f"length {len(item)} exceeds maximum {_MAX_IN_SCOPE_PATTERN_LENGTH}"
    if not _is_path_shaped(item):
        return "is not a path-shaped pattern (expected a path or glob, not free text)"
    return None


def _validate_plan_patch_contract_shape(plan_patch: object) -> list[str]:
    """Structural validation for a task card `plan_patch` section (PM #3263).

    Returns a list of human-readable problems (empty = valid).
    """
    problems: list[str] = []
    if not isinstance(plan_patch, dict):
        problems.append(f"field 'plan_patch' must be an object, got {type(plan_patch).__name__}")
        return problems
    allowed_files = plan_patch.get("allowed_files")
    if allowed_files is None:
        problems.append("plan_patch: missing required key 'allowed_files'")
    elif not isinstance(allowed_files, list) or not allowed_files:
        problems.append("plan_patch: 'allowed_files' must be a non-empty list of repo-relative paths")
    else:
        for item in allowed_files:
            if not isinstance(item, str) or not item.strip():
                problems.append(f"plan_patch: allowed_files item {item!r} must be a non-empty string")
    allowed_anchors = plan_patch.get("allowed_anchors")
    if allowed_anchors is not None:
        if not isinstance(allowed_anchors, list):
            problems.append("plan_patch: 'allowed_anchors' must be a list of anchor objects")
        else:
            for anchor in allowed_anchors:
                if not isinstance(anchor, dict):
                    problems.append(f"plan_patch: anchor {anchor!r} must be an object")
                    continue
                anchor_file = anchor.get("file")
                if not isinstance(anchor_file, str) or not anchor_file.strip():
                    problems.append("plan_patch: anchor 'file' must be a non-empty string")
                has_line = "line" in anchor and isinstance(anchor["line"], int) and not isinstance(anchor["line"], bool)
                has_heading = isinstance(anchor.get("heading"), str) and bool(anchor["heading"].strip())
                if not (has_line ^ has_heading):
                    problems.append(
                        "plan_patch: anchor must have exactly one of 'line' (int) or 'heading' (non-empty str)"
                    )
    forbid_new_files = plan_patch.get("forbid_new_files")
    if forbid_new_files is not None and not isinstance(forbid_new_files, bool):
        problems.append("plan_patch: 'forbid_new_files' must be a boolean")
    return problems


def _validate_task_card_contract(task_card: TaskCard) -> None:
    """Validate the task card contract at load time.

    Raises :class:`ConfigError` with a combined message listing every
    violating item and its reason when the card is malformed. A valid card
    leaves this function as a no-op (zero behavior change).
    """
    problems: list[str] = []
    task_id = task_card.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        problems.append("missing required field 'task_id'")
    goal = task_card.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        problems.append("missing required field 'goal'")
    in_scope_raw = task_card.get("in_scope")
    if in_scope_raw is not None:
        if not isinstance(in_scope_raw, list):
            problems.append("field 'in_scope' must be a list of path patterns")
        else:
            for item in in_scope_raw:
                if not isinstance(item, str):
                    problems.append(f"in_scope item {item!r} must be a string")
                    continue
                if not item.strip():
                    continue
                violation = _in_scope_pattern_violation(item)
                if violation is not None:
                    problems.append(f"in_scope item {item!r}: {violation}")
    # PM #3263: task mode + plan patch contract (fail-closed; missing keys =
    # valid, so legacy cards are unaffected).
    mode = task_card.get("mode")
    if mode is not None:
        if not isinstance(mode, str) or mode.strip() not in _TASK_MODES:
            problems.append(f"field 'mode' must be one of {', '.join(_TASK_MODES)}, got {mode!r}")
        else:
            mode = mode.strip()
    plan_patch = task_card.get("plan_patch")
    if plan_patch is not None:
        problems.extend(_validate_plan_patch_contract_shape(plan_patch))
    if mode == "patch" and plan_patch is None:
        problems.append("mode 'patch' requires a 'plan_patch' contract (fail-closed)")
    if isinstance(mode, str) and mode != "patch" and plan_patch is not None and not problems:
        _log(f"plan_patch contract present but inactive (mode={mode!r})")
    if problems:
        raise ConfigError("task card contract violation: " + "; ".join(problems))


def _load_task_card_or_raise(task_path: str | Path) -> tuple[Path, TaskCard, str]:
    tp = Path(task_path)
    if not tp.exists():
        raise ConfigError(f"task card not found: {tp}")
    try:
        task_card_raw = _load_json_with_limit(tp, label=f"task card {tp}")
    except ConfigError:
        raise
    except json.JSONDecodeError as e:
        raise ConfigError(f"task card at {tp} contains invalid JSON: {e}") from e
    except OSError as e:
        raise ConfigError(f"unable to read task card at {tp}: {e}") from e
    if not isinstance(task_card_raw, dict):
        raise ConfigError(f"task card must be a JSON object: {tp}")

    task_card_typed = cast(TaskCard, task_card_raw)
    _validate_task_card_contract(task_card_typed)
    task_id_raw = task_card_typed.get("task_id", "UNKNOWN")
    task_id = str(task_id_raw).strip() if isinstance(task_id_raw, str) else str(task_id_raw)
    dependencies = _normalize_task_dependencies(task_card_typed, source=tp, task_id=task_id)
    lanes = _normalize_task_lanes(task_card_typed, source=tp)
    lane_review_parallel_raw = task_card_typed.get("lane_review_parallel")
    if lane_review_parallel_raw is not None:
        if not isinstance(lane_review_parallel_raw, bool):
            raise ConfigError(f"task card {tp}: field 'lane_review_parallel' must be a boolean")
        task_card_typed["lane_review_parallel"] = lane_review_parallel_raw
    lane_merge_conflict_policy_raw = task_card_typed.get("lane_merge_conflict_policy")
    if lane_merge_conflict_policy_raw is not None:
        if not isinstance(lane_merge_conflict_policy_raw, str) or not lane_merge_conflict_policy_raw.strip():
            raise ConfigError(
                f"task card {tp}: field 'lane_merge_conflict_policy' must be one of "
                f"{', '.join(_LANE_MERGE_CONFLICT_POLICY_CHOICES)}"
            )
        lane_merge_conflict_policy = lane_merge_conflict_policy_raw.strip()
        if lane_merge_conflict_policy not in _LANE_MERGE_CONFLICT_POLICY_CHOICES:
            raise ConfigError(
                f"task card {tp}: field 'lane_merge_conflict_policy' must be one of "
                f"{', '.join(_LANE_MERGE_CONFLICT_POLICY_CHOICES)}"
            )
        task_card_typed["lane_merge_conflict_policy"] = lane_merge_conflict_policy
    lane_preserve_worktrees_raw = task_card_typed.get("lane_preserve_worktrees_on_failure")
    if lane_preserve_worktrees_raw is not None:
        if not isinstance(lane_preserve_worktrees_raw, bool):
            raise ConfigError(f"task card {tp}: field 'lane_preserve_worktrees_on_failure' must be a boolean")
        task_card_typed["lane_preserve_worktrees_on_failure"] = lane_preserve_worktrees_raw
    # PM #3263: normalize task mode (validation already enforced the enum;
    # strip so downstream == "patch" comparisons never miss whitespace).
    mode_raw = task_card_typed.get("mode")
    if isinstance(mode_raw, str):
        task_card_typed["mode"] = mode_raw.strip()
    if dependencies:
        task_card_typed["depends_on"] = dependencies
    elif "depends_on" in task_card_typed:
        task_card_typed["depends_on"] = []
    if lanes:
        task_card_typed["lanes"] = lanes
    elif "lanes" in task_card_typed:
        task_card_typed["lanes"] = []
    _task_lane_execution_stages(task_card_typed, source=tp)
    return tp, task_card_typed, task_id or "UNKNOWN"


@dataclass(slots=True)
class _TaskDependencySnapshot:
    root_task_id: str
    graph: dict[str, list[str]]
    status_by_task: dict[str, str]
    path_by_task: dict[str, Path]
    missing_reason_by_task: dict[str, str]


def _task_card_status(task_card: TaskCard) -> str:
    raw = task_card.get("status")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return "unknown"


def _detect_dependency_cycle(graph: dict[str, list[str]], root_task_id: str) -> list[str] | None:
    return _detect_graph_cycle(graph, first_node=root_task_id)


def _build_task_dependency_snapshot(task_path: str, *, paths: LoopPaths | None = None) -> _TaskDependencySnapshot:
    root_path, root_task_card, root_task_id = _load_task_card_or_raise(task_path)
    graph: dict[str, list[str]] = {
        root_task_id: list(cast(list[str], root_task_card.get("depends_on", []))),
    }
    status_by_task = {root_task_id: _task_card_status(root_task_card)}
    path_by_task = {root_task_id: root_path}
    missing_reason_by_task: dict[str, str] = {}
    queue: list[str] = [root_task_id]
    while queue:
        current_task_id = queue.pop(0)
        for dep_task_id in graph.get(current_task_id, []):
            if dep_task_id in graph or dep_task_id in missing_reason_by_task:
                continue
            dep_path = _resolve_task_card_path_by_id(dep_task_id, paths=paths)
            if dep_path is None:
                missing_reason_by_task[dep_task_id] = f"task card not found for dependency '{dep_task_id}'"
                graph[dep_task_id] = []
                continue
            loaded_path, dep_task_card, dep_card_task_id = _load_task_card_or_raise(dep_path)
            if dep_card_task_id != dep_task_id:
                raise ConfigError(
                    f"dependency task card mismatch: expected task_id {dep_task_id!r}, "
                    f"found {dep_card_task_id!r} in {loaded_path}"
                )
            graph[dep_task_id] = list(cast(list[str], dep_task_card.get("depends_on", [])))
            status_by_task[dep_task_id] = _task_card_status(dep_task_card)
            path_by_task[dep_task_id] = loaded_path
            queue.append(dep_task_id)
    cycle = _detect_dependency_cycle(graph, root_task_id)
    if cycle is not None:
        raise ValidationError(f"Circular task dependencies detected: {' -> '.join(cycle)}")
    return _TaskDependencySnapshot(
        root_task_id=root_task_id,
        graph=graph,
        status_by_task=status_by_task,
        path_by_task=path_by_task,
        missing_reason_by_task=missing_reason_by_task,
    )


def _dependency_blocked_reasons(snapshot: _TaskDependencySnapshot, *, task_id: str | None = None) -> list[str]:
    target_task_id = task_id or snapshot.root_task_id
    reasons: list[str] = []
    for dep_task_id in snapshot.graph.get(target_task_id, []):
        missing_reason = snapshot.missing_reason_by_task.get(dep_task_id)
        if missing_reason is not None:
            reasons.append(f"{dep_task_id}: {missing_reason}")
            continue
        dep_status = snapshot.status_by_task.get(dep_task_id, "unknown")
        if dep_status != TASK_STATUS_DONE:
            reasons.append(f"{dep_task_id}: status={dep_status!r} (expected {TASK_STATUS_DONE!r})")
    return reasons


def _emit_lane_execution_plan(
    *,
    task_id: str,
    round_num: int,
    lane_stages: list[list[str]],
    paths: LoopPaths | None = None,
) -> None:
    if not lane_stages:
        return
    _log(f"Lane execution plan computed: {len(lane_stages)} stage(s)", paths=paths)
    stage_count = len(lane_stages)
    for stage_index, lane_ids in enumerate(lane_stages):
        lane_set_text = ", ".join(lane_ids)
        _log(f"Lane stage {stage_index}: {lane_set_text}", paths=paths)
        _feed_event(
            FEED_LANE_PLAN_STAGE,
            data=_feed_data(
                task_id=task_id,
                round_num=round_num,
                role="orchestrator",
                stage_index=stage_index,
                stage_count=stage_count,
                lanes=list(lane_ids),
            ),
            paths=paths,
        )


def _render_dependency_tree(snapshot: _TaskDependencySnapshot) -> list[str]:
    lines: list[str] = []

    def format_node(task_id: str) -> str:
        if task_id in snapshot.missing_reason_by_task:
            return f"{task_id} [missing]"
        return f"{task_id} [{snapshot.status_by_task.get(task_id, 'unknown')}]"

    def emit_node(task_id: str, prefix: str, is_last: bool, seen: set[str]) -> None:
        connector = "- " if not prefix else ("`- " if is_last else "|- ")
        lines.append(f"{prefix}{connector}{format_node(task_id)}")
        blockers = _dependency_blocked_reasons(snapshot, task_id=task_id)
        detail_prefix = prefix + ("   " if is_last else "|  ")
        for reason in blockers:
            lines.append(f"{detail_prefix}! blocked by {reason}")
        if task_id in seen:
            return
        next_seen = set(seen)
        next_seen.add(task_id)
        children = snapshot.graph.get(task_id, [])
        for index, child_task_id in enumerate(children):
            child_is_last = index == len(children) - 1
            emit_node(child_task_id, detail_prefix, child_is_last, next_seen)

    emit_node(snapshot.root_task_id, "", True, set())
    return lines


def _render_dependency_dag_mermaid(snapshot: _TaskDependencySnapshot) -> list[str]:
    lines: list[str] = ["```mermaid", "graph TD"]
    seen: set[str] = set()
    queue: list[str] = [snapshot.root_task_id]
    while queue:
        task_id = queue.pop(0)
        if task_id in seen:
            continue
        seen.add(task_id)
        status = snapshot.status_by_task.get(task_id, "unknown")
        style = (
            "Done"
            if status == "done"
            else "InProgress"
            if status in ("in_progress", "awaiting_work", "awaiting_review")
            else "Blocked"
            if status == "blocked"
            else "Unknown"
        )
        lines.append(f'    {task_id}("{task_id} [{status}]")')
        class_text = f"class {task_id} task{style}"
        lines.append(f"    {class_text}")
        for dep_id in snapshot.graph.get(task_id, []):
            edge_text = f"    {task_id} --> {dep_id}"
            lines.append(edge_text)
            if dep_id not in seen and dep_id not in queue:
                queue.append(dep_id)
    for missing_id in snapshot.missing_reason_by_task:
        if missing_id not in seen:
            lines.append(f'    {missing_id}("{missing_id} [missing]")')
            lines.append(f"    class {missing_id} taskMissing")
    lines.append("```")
    return lines


def cmd_dep_graph(task_ref: str | None = None) -> None:
    resolved_paths = _resolve_paths()
    task_path = _resolve_task_path(task_ref) if task_ref else str(resolved_paths.task_card)
    if not task_path or not Path(task_path).exists():
        raise ValidationError(f"task card not found: {task_ref or task_path}")
    snapshot = _build_task_dependency_snapshot(task_path)
    print("Dependency DAG (Mermaid):")
    for line in _render_dependency_dag_mermaid(snapshot):
        print(line)
    root_blockers = _dependency_blocked_reasons(snapshot)
    if root_blockers:
        print()
        print("Blocked by:")
        for reason in root_blockers:
            print(f"  - {reason}")
    else:
        print()
        print("Status: unblocked")


def cmd_dep_blocked() -> None:
    resolved_paths = _resolve_paths()
    task_card_data = _read_json_if_exists(resolved_paths.task_card)
    if not isinstance(task_card_data, dict):
        print("No active task card.")
        return
    task_card = cast(TaskCard, task_card_data)
    deps = list(cast(list[str], task_card.get("depends_on", [])))
    if not deps:
        print("No dependencies declared.")
        return
    print(f"Task {task_card.get('task_id', 'UNKNOWN')} depends on:")
    all_satisfied = True
    for dep_id in deps:
        dep_path = _resolve_task_card_path_by_id(dep_id)
        if dep_path is None:
            print(f"  {dep_id}: MISSING (task card not found)")
            all_satisfied = False
            continue
        _, dep_card, _ = _load_task_card(str(dep_path))
        dep_status = _task_card_status(dep_card)
        if dep_status in ("done",):
            print(f"  {dep_id}: SATISFIED ({dep_status})")
        else:
            print(f"  {dep_id}: BLOCKING ({dep_status})")
            all_satisfied = False
    if all_satisfied:
        print("All dependencies satisfied.")


def _load_config(paths: LoopPaths | None = None) -> dict:
    """Load .loop/config defaults (config.yaml first, then config.json)."""
    config_file = _resolve_paths(paths).config
    config_yaml = config_file.with_name("config.yaml")
    if config_yaml.is_file():
        yaml_data = _load_config_from_yaml(config_yaml)
        if yaml_data:
            _warn_unknown_config_keys(yaml_data)
            return yaml_data
    if not config_file.is_file():
        return {}
    try:
        data = _load_json_with_limit(config_file, label=config_file.name)
        if isinstance(data, dict):
            _warn_unknown_config_keys(data)
            return data
        return {}
    except ConfigError:
        raise
    except (json.JSONDecodeError, OSError):
        return {}


def _warn_unknown_config_keys(data: dict) -> None:
    unknown_keys = set(data.keys()) - _KNOWN_CONFIG_KEYS
    if unknown_keys:
        _log(
            f"Warning: config contains unknown key(s): "
            f"{', '.join(sorted(unknown_keys))}. "
            f"Known config keys: {', '.join(sorted(_KNOWN_CONFIG_KEYS))}"
        )


_PREFLIGHT_PATH = _DEFAULTS_DIR / "preflight.yaml"


def _load_preflight_policy(paths: LoopPaths | None = None) -> PreflightPolicy:
    """Load preflight policy from .loop/preflight.yaml or .loop/preflight.json."""
    resolved_paths = _resolve_paths(paths)
    for ext in (".yaml", ".json"):
        preflight_path = resolved_paths.dir / f"preflight{ext}"
        if preflight_path.exists():
            break
    else:
        return {}
    try:
        data = json.loads(preflight_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        try:
            data = _load_config_from_yaml(preflight_path)
        except ConfigError:
            _log("Warning: preflight config invalid, using empty policy")
            return {}
    if isinstance(data, dict):
        return cast(PreflightPolicy, data)
    return {}


def _apply_preflight_to_prompt(policy: PreflightPolicy) -> str:
    """Convert a preflight policy to prompt constraint text for the worker."""
    lines: list[str] = []
    forbidden = policy.get("forbidden_patterns")
    if isinstance(forbidden, list) and forbidden:
        lines.append("SAFETY: NEVER use the following patterns:")
        for p in forbidden:
            lines.append(f"  - {p}")
    require_clean = policy.get("require_git_clean")
    if require_clean:
        lines.append("SAFETY: Do NOT commit changes to files outside the in_scope list.")
    max_mb = policy.get("max_file_size_mb")
    if isinstance(max_mb, (int, float)) and max_mb > 0:
        lines.append(f"CONSTRAINT: Maximum file size is {int(max_mb)} MB for new or modified files.")
    require_tests = policy.get("require_tests")
    if require_tests:
        lines.append("CONSTRAINT: Must include tests for any new code (run pytest before reporting done).")
    if not lines:
        return ""
    return "=== PREFLIGHT ===\n" + "\n".join(lines)


def _extract_knowledge_from_round(
    work: WorkReport,
    review: ReviewReport | None = None,
) -> KnowledgeUpdates:
    """Extract patterns, pitfalls, and facts from a completed round."""
    result: KnowledgeUpdates = {}
    notes = str(work.get("notes", "")).strip()
    # Extract patterns from worker notes (techniques mentioned with action verbs)
    patterns: list[str] = []
    for line in notes.split(". "):
        line = line.strip()
        if not line:
            continue
        if any(
            kw in line.lower() for kw in ("created", "implemented", "used", "added", "wrote", "fixed", "refactored")
        ):
            clean = line.rstrip(".").strip()
            if len(clean) > 10 and len(clean) < 200:
                patterns.append(clean)
    if patterns:
        result["patterns"] = patterns
    # Extract pitfalls from review
    if review is not None and isinstance(review, dict):
        blocking = review.get("blocking_issues", [])
        if isinstance(blocking, list) and blocking:
            pitfalls: list[str] = []
            for issue in blocking:
                if isinstance(issue, dict):
                    desc = str(issue.get("description", "") or issue.get("detail", "")).strip()
                    if desc and len(desc) > 10:
                        pitfalls.append(desc)
                elif isinstance(issue, str) and issue.strip():
                    pitfalls.append(issue.strip())
            if pitfalls:
                result["pitfalls"] = pitfalls
        suggestions = review.get("non_blocking_suggestions", [])
        if isinstance(suggestions, list) and suggestions:
            existing = result.get("pitfalls", [])
            for s in suggestions:
                if isinstance(s, str) and s.strip() and len(s.strip()) > 10:
                    existing.append("[suggestion] " + s.strip())
            if existing:
                result["pitfalls"] = existing
    # Extract facts from worker notes (contextual statements)
    if notes:
        facts: list[str] = []
        if len(notes) < 300:
            facts.append(notes)
        files = work.get("files_changed", [])
        if files:
            facts.append(f"Changed files: {', '.join(files)}")
        if facts:
            result["facts"] = facts
    return result


def _persist_knowledge_updates(updates: KnowledgeUpdates, paths: LoopPaths | None = None) -> None:
    """Write extracted knowledge to local knowledge files."""
    resolved_paths = _resolve_paths(paths)
    pitfalls = updates.get("pitfalls")
    if isinstance(pitfalls, list) and pitfalls:
        try:
            _append_pitfalls(pitfalls, paths=resolved_paths)
        except OSError as e:
            _log(f"Warning: failed to persist pitfalls: {e}")
    patterns = updates.get("patterns")
    if isinstance(patterns, list) and patterns:
        source_version = _source_version_from_file(resolved_paths.patterns)
        now_utc = datetime.now(UTC)
        normalized_entries: list[dict] = []
        for p in patterns:
            entry, _entry_changed, _stale = _normalize_pattern_entry(
                {"pattern": p, "category": "auto"},
                now_utc=now_utc,
                source_version=source_version,
            )
            if entry is not None:
                normalized_entries.append(entry)
        if normalized_entries:
            try:
                _write_patterns_jsonl(normalized_entries, paths=resolved_paths)
            except OSError as e:
                _log(f"Warning: failed to persist patterns: {e}")


def _load_config_from_yaml(path: Path) -> dict:
    try:
        import yaml
    except ImportError:
        _log(f"Warning: {path.name} found but PyYAML is not installed; skipping YAML config.")
        return {}
    try:
        _enforce_payload_size(path, label=path.name)
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except ConfigError:
        raise
    except OSError:
        return {}
    except yaml.YAMLError as e:
        _log(f"Warning: {path.name} has invalid YAML: {e}")
        return {}
    return data if isinstance(data, dict) else {}


def _normalize_backend_preference(value: object) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, list):
        normalized: list[str] = []
        for item in value:
            text = str(item).strip()
            if text:
                normalized.append(text)
        return normalized
    return []


def _coerce_bool_config(value: object, *, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise ValidationError(f"{field_name} must be a boolean, got {value!r}")


def _coerce_int_config(value: object, *, field_name: str, minimum: int) -> int:
    parsed: int
    if isinstance(value, bool):
        raise ValidationError(f"{field_name} must be an integer >= {minimum}, got {value!r}")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValidationError(f"{field_name} must be an integer >= {minimum}, got empty string")
        try:
            parsed = int(text)
        except ValueError as e:
            raise ValidationError(f"{field_name} must be an integer >= {minimum}, got {value!r}") from e
    else:
        raise ValidationError(f"{field_name} must be an integer >= {minimum}, got {value!r}")
    if parsed < minimum:
        raise ValidationError(f"{field_name} must be >= {minimum}, got {parsed}")
    return parsed


def _coerce_str_config(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a non-empty string, got {value!r}")
    normalized = value.strip()
    if not normalized:
        raise ValidationError(f"{field_name} must be a non-empty string, got {value!r}")
    return normalized


def _coerce_backend_preference_config(value: object, *, field_name: str) -> list[str]:
    if isinstance(value, str):
        entries = [part.strip() for part in value.split(",") if part.strip()]
        if entries:
            return entries
        raise ValidationError(f"{field_name} must include at least one backend name")
    if not isinstance(value, list):
        raise ValidationError(
            f"{field_name} must be a comma-separated string or list of non-empty strings, got {value!r}"
        )
    if not value:
        return []
    normalized: list[str] = []
    for item in value:
        normalized.append(_coerce_str_config(item, field_name=f"{field_name} item"))
    return normalized


def _validate_registered_backend_name(value: str, *, field_name: str) -> None:
    normalized = value.strip().lower()
    if not normalized:
        raise ValidationError(f"{field_name} must be a non-empty string")
    if normalized not in _BACKEND_REGISTRY:
        registered = ", ".join(_available_backends()) or "<none>"
        raise ValidationError(f"{field_name} must be one of: {registered}; got {value!r}")


def _validate_run_config(config: RunConfig) -> None:
    int_rules = (
        ("max_rounds", config.max_rounds, 1),
        ("timeout", config.timeout, 0),
        ("heartbeat_ttl", config.heartbeat_ttl, 0),
        ("dispatch_timeout", config.dispatch_timeout, 0),
        ("dispatch_retries", config.dispatch_retries, 0),
        ("dispatch_retry_base_sec", config.dispatch_retry_base_sec, 0),
        ("max_session_rounds", config.max_session_rounds, 0),
        ("max_parallel_workers", config.max_parallel_workers, 1),
        ("artifact_timeout", config.artifact_timeout, 0),
        ("session_timeout_sec", config.session_timeout_sec, 0),
        ("context_token_budget", config.context_token_budget, 0),
    )
    for field_name, value, minimum in int_rules:
        _coerce_int_config(value, field_name=field_name, minimum=minimum)
    # PM #3263: the warn threshold is clamped into [0, 100] instead of
    # raising, so legacy config files / env values cannot break startup
    # (the budget fields above still hard-fail on negatives).
    warn_pct_raw = config.context_token_warn_pct
    if isinstance(warn_pct_raw, bool):
        raise ValidationError(f"context_token_warn_pct must be an integer, got {warn_pct_raw!r}")
    if isinstance(warn_pct_raw, str):
        try:
            warn_pct = int(warn_pct_raw.strip())
        except ValueError as e:
            raise ValidationError(f"context_token_warn_pct must be an integer, got {warn_pct_raw!r}") from e
    elif isinstance(warn_pct_raw, int):
        warn_pct = warn_pct_raw
    else:
        raise ValidationError(f"context_token_warn_pct must be an integer, got {warn_pct_raw!r}")
    if warn_pct < 0 or warn_pct > 100:
        original = warn_pct
        warn_pct = max(0, min(100, warn_pct))
        _log(f"context_token_warn_pct out of range [0, 100] ({original}); clamped to {warn_pct}")
    if config.context_token_warn_pct != warn_pct:
        config.context_token_warn_pct = warn_pct
    for bool_name, value in (
        ("require_heartbeat", config.require_heartbeat),
        ("auto_dispatch", config.auto_dispatch),
        ("worker_noop_as_error", config.worker_noop_as_error),
        ("worker_noop_evidence_gating", config.worker_noop_evidence_gating),
        ("allow_dirty", config.allow_dirty),
        ("verbose", config.verbose),
        ("aggressive_parallelism", config.aggressive_parallelism),
    ):
        _coerce_bool_config(value, field_name=bool_name)
    if not config.aggressive_parallelism and config.max_parallel_workers > DEFAULT_MAX_PARALLEL_WORKERS_CAP:
        raise ValidationError(
            "max_parallel_workers exceeds safe cap: "
            f"{config.max_parallel_workers} > {DEFAULT_MAX_PARALLEL_WORKERS_CAP}. "
            "Use --aggressive-parallelism to override."
        )
    _coerce_str_config(config.task_path, field_name="task_path")
    dispatch_backend = _coerce_str_config(config.dispatch_backend, field_name="dispatch_backend")
    if dispatch_backend.strip().lower() != DISPATCH_BACKEND_NATIVE:
        raise ValidationError(f"dispatch_backend must be {DISPATCH_BACKEND_NATIVE!r}, got {dispatch_backend!r}")
    _validate_registered_backend_name(
        _coerce_str_config(config.worker_backend, field_name="worker_backend"),
        field_name="worker_backend",
    )
    _validate_registered_backend_name(
        _coerce_str_config(config.reviewer_backend, field_name="reviewer_backend"),
        field_name="reviewer_backend",
    )
    if not isinstance(config.backend_preference, list):
        raise ValidationError("backend_preference must be a list of backend names")
    for item in config.backend_preference:
        _validate_registered_backend_name(
            _coerce_str_config(item, field_name="backend_preference item"),
            field_name="backend_preference item",
        )
    # PM #5503: the dsh build pin must never be blank — a blank target would
    # turn `check-dsh` into a no-op by making everything "match nothing" or,
    # worse, be treated as unset and silently defaulted.
    _coerce_str_config(config.dsh_target_build, field_name="dsh_target_build")


def _load_env_config() -> dict:
    env_cfg: dict[str, object] = {}

    max_rounds_raw = os.getenv("LOOP_MAX_ROUNDS")
    if max_rounds_raw is not None and max_rounds_raw.strip():
        env_cfg["max_rounds"] = max_rounds_raw

    dispatch_timeout_raw = os.getenv("LOOP_DISPATCH_TIMEOUT")
    if dispatch_timeout_raw is not None and dispatch_timeout_raw.strip():
        env_cfg["dispatch_timeout"] = dispatch_timeout_raw

    max_parallel_workers_raw = os.getenv("LOOP_MAX_PARALLEL_WORKERS")
    if max_parallel_workers_raw is not None and max_parallel_workers_raw.strip():
        env_cfg["max_parallel_workers"] = max_parallel_workers_raw

    aggressive_parallelism_raw = os.getenv("LOOP_AGGRESSIVE_PARALLELISM")
    if aggressive_parallelism_raw is not None and aggressive_parallelism_raw.strip():
        env_cfg["aggressive_parallelism"] = aggressive_parallelism_raw

    worker_noop_as_error_raw = os.getenv("LOOP_WORKER_NOOP_AS_ERROR")
    if worker_noop_as_error_raw is not None and worker_noop_as_error_raw.strip():
        env_cfg["worker_noop_as_error"] = worker_noop_as_error_raw

    worker_noop_evidence_gating_raw = os.getenv("LOOP_WORKER_NOOP_EVIDENCE_GATING")
    if worker_noop_evidence_gating_raw is not None and worker_noop_evidence_gating_raw.strip():
        env_cfg["worker_noop_evidence_gating"] = worker_noop_evidence_gating_raw

    backend_pref_raw = os.getenv("LOOP_BACKEND_PREFERENCE")
    if backend_pref_raw is not None:
        env_cfg["backend_preference"] = _normalize_backend_preference(backend_pref_raw)

    for env_var, config_key in (
        ("LOOP_TIMEOUT", "timeout"),
        ("LOOP_HEARTBEAT_TTL", "heartbeat_ttl"),
        ("LOOP_DISPATCH_RETRIES", "dispatch_retries"),
        ("LOOP_DISPATCH_RETRY_BASE_SEC", "dispatch_retry_base_sec"),
        ("LOOP_MAX_SESSION_ROUNDS", "max_session_rounds"),
        ("LOOP_ARTIFACT_TIMEOUT", "artifact_timeout"),
        ("LOOP_WORKER_BACKEND", "worker_backend"),
        ("LOOP_REVIEWER_BACKEND", "reviewer_backend"),
        ("LOOP_DISPATCH_BACKEND", "dispatch_backend"),
        ("LOOP_ALLOW_DIRTY", "allow_dirty"),
        ("LOOP_VERBOSE", "verbose"),
        ("LOOP_REQUIRE_HEARTBEAT", "require_heartbeat"),
        ("LOOP_SESSION_TIMEOUT", "session_timeout_sec"),
        ("LOOP_CONTEXT_TOKEN_BUDGET", "context_token_budget"),
        ("LOOP_CONTEXT_TOKEN_WARN_PCT", "context_token_warn_pct"),
        # PM #5503: dsh build pin override (check-dsh also honours
        # ATR_DSH_EXPECTED_BUILD, which wins over this one).
        ("LOOP_DSH_TARGET_BUILD", "dsh_target_build"),
    ):
        raw = os.getenv(env_var)
        if raw is not None and raw.strip():
            env_cfg[config_key] = raw

    return env_cfg


def _enforce_clean_worktree_or_exit(
    *,
    allow_dirty: bool,
    warn_only: bool = False,
    task_scope: Iterable[str] = (),
    repo_root: Path | None = None,
) -> None:
    # `warn_only` is used ONLY for daemon idle tolerance (PM #2747): a daemon
    # with a task card on a dirty tree proceeds after warning instead of hard
    # failing. Explicit-mode invocations keep the hard-fail semantics.
    try:
        dirty = _dirty_tracked_paths(repo_root) if repo_root is not None else _dirty_tracked_paths()
        if not dirty:
            return
        _log(f"Dirty working tree detected ({len(dirty)} tracked files)")
        print("Warning: dirty git working tree detected:", file=sys.stderr)
        for path in dirty:
            print(f"  - {path}", file=sys.stderr)
        if allow_dirty:
            print("Proceeding because --allow-dirty is set.", file=sys.stderr)
            return
        if warn_only:
            # CT #2 (PM #2747): refuse when dirty tracked paths overlap the
            # task's declared in-scope files. A lane-merge fail-fast would run
            # `git reset --hard` on the main worktree (_restore_merge_head_
            # after_failure) and could wipe unrelated uncommitted changes.
            scope_set = {str(p).strip() for p in task_scope if str(p).strip()}
            overlap = sorted(scope_set.intersection(str(p) for p in dirty))
            if overlap:
                print(
                    "Warning: dirty git working tree overlaps task in-scope files"
                    f" ({', '.join(overlap)}); refusing to start.",
                    file=sys.stderr,
                )
                raise DirtyWorktreeError("Dirty worktree overlaps task scope")
            print(
                "Warning: dirty git working tree detected (daemon mode); proceeding.",
                file=sys.stderr,
            )
            return
        print("Refusing to start. Re-run with --allow-dirty to bypass.", file=sys.stderr)
        raise DirtyWorktreeError("Dirty worktree")
    except DirtyWorktreeError:
        sys.exit(EXIT_DIRTY_WORKTREE)
    except LoopKitError:
        sys.exit(EXIT_GENERAL_ERROR)


def _validate_report(
    report: WorkReport | ReviewReport,
    *,
    expected_task_id: str,
    expected_round: int,
    expected_run_id: str | None = None,
    schema: Literal["work_report", "review_report"],
) -> str | None:
    if schema == "work_report":
        required_types: dict[str, type] = {
            "task_id": str,
            "head_sha": str,
            "round": int,
        }
        prefix = "work_report"
        known_keys: frozenset[str] = frozenset(
            {
                "task_id",
                "run_id",
                "head_sha",
                "round",
                "files_changed",
                "output_files",
                "tests",
                "notes",
                "lane_id",
                "status",
                "backend",
                "duration_ms",
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "cost_cents",
                "lane_metrics",
                "merge_provenance",
            }
        )
    elif schema == "review_report":
        required_types = {
            "task_id": str,
            "round": int,
            "decision": str,
        }
        prefix = "review_report"
        known_keys = frozenset(
            {
                "task_id",
                "run_id",
                "decision",
                "round",
                "blocking_issues",
                "non_blocking_suggestions",
            }
        )
    else:
        raise ValueError(f"Unknown schema: {schema}")

    unknown_keys = set(report.keys()) - known_keys
    if unknown_keys:
        _log(
            f"Warning: {prefix} contains unknown top-level key(s): "
            f"{', '.join(sorted(unknown_keys))}. Known keys: {', '.join(sorted(known_keys))}"
        )

    for field_name, typ in required_types.items():
        if field_name not in report:
            return f"{prefix} missing required field '{field_name}'"
        value = report[field_name]
        if typ is int:
            if type(value) is not int:
                return f"{prefix} field '{field_name}' must be int, got {type(value).__name__}"
        elif not isinstance(value, typ):
            return f"{prefix} field '{field_name}' must be {typ.__name__}, got {type(value).__name__}"
        if typ is str and not value.strip():
            return f"{prefix} field '{field_name}' must be non-empty"

    if schema == "work_report":
        for list_field in ("files_changed", "output_files", "tests", "lane_metrics"):
            if list_field in report and not isinstance(report[list_field], list):
                return f"{prefix} field '{list_field}' must be a list, got {type(report[list_field]).__name__}"
        for text_field in ("lane_id", "status", "backend"):
            if text_field not in report:
                continue
            value = report[text_field]
            if not isinstance(value, str) or not value.strip():
                return f"{prefix} field '{text_field}' must be a non-empty string"
        for int_field in ("duration_ms", "input_tokens", "output_tokens", "total_tokens", "cost_cents"):
            if int_field not in report:
                continue
            value = report[int_field]
            if type(value) is not int or value < 0:
                return f"{prefix} field '{int_field}' must be non-negative int, got {value!r}"
        if "lane_metrics" in report:
            lane_metrics = report["lane_metrics"]
            if isinstance(lane_metrics, list):
                for index, lane_metric in enumerate(lane_metrics):
                    if not isinstance(lane_metric, dict):
                        return (
                            f"{prefix} field 'lane_metrics[{index}]' must be an object, "
                            f"got {type(lane_metric).__name__}"
                        )
                    lane_id = lane_metric.get("lane_id")
                    if not isinstance(lane_id, str) or not lane_id.strip():
                        return f"{prefix} lane_metrics[{index}] missing non-empty lane_id"
                    lane_status = lane_metric.get("status")
                    if not isinstance(lane_status, str) or not lane_status.strip():
                        return f"{prefix} lane_metrics[{index}] missing non-empty status"
                    lane_backend = lane_metric.get("backend")
                    if not isinstance(lane_backend, str):
                        return f"{prefix} lane_metrics[{index}] field 'backend' must be a string"
                    lane_review_decision = lane_metric.get("review_decision")
                    if lane_review_decision is not None and (
                        not isinstance(lane_review_decision, str) or not lane_review_decision.strip()
                    ):
                        return f"{prefix} lane_metrics[{index}] field 'review_decision' must be a non-empty string"
                    lane_review_status = lane_metric.get("review_status")
                    if lane_review_status is not None and (
                        not isinstance(lane_review_status, str) or not lane_review_status.strip()
                    ):
                        return f"{prefix} lane_metrics[{index}] field 'review_status' must be a non-empty string"
                    lane_review_backend = lane_metric.get("review_backend")
                    if lane_review_backend is not None and not isinstance(lane_review_backend, str):
                        return f"{prefix} lane_metrics[{index}] field 'review_backend' must be a string"
                    for lane_int_field in (
                        "duration_ms",
                        "input_tokens",
                        "output_tokens",
                        "total_tokens",
                        "cost_cents",
                    ):
                        if lane_int_field not in lane_metric:
                            continue
                        lane_int_value = lane_metric[lane_int_field]
                        if type(lane_int_value) is not int or lane_int_value < 0:
                            return f"{prefix} lane_metrics[{index}] field '{lane_int_field}' must be non-negative int"
                    for lane_int_field in ("review_duration_ms", "review_blocking_issues"):
                        if lane_int_field not in lane_metric:
                            continue
                        lane_int_value = lane_metric[lane_int_field]
                        if type(lane_int_value) is not int or lane_int_value < 0:
                            return f"{prefix} lane_metrics[{index}] field '{lane_int_field}' must be non-negative int"
    elif schema == "review_report" and report["decision"] not in _VALID_REVIEW_DECISIONS:
        return f"{prefix} field 'decision' must be one of {sorted(_VALID_REVIEW_DECISIONS)}, got {report['decision']!r}"

    if report["task_id"] != expected_task_id:
        return f"{prefix} field 'task_id' mismatch: expected {expected_task_id!r}, got {report['task_id']!r}"
    if report["round"] != expected_round:
        return f"{prefix} field 'round' mismatch: expected {expected_round}, got {report['round']!r}"
    if expected_run_id is not None and report.get("run_id") not in (None, expected_run_id):
        return f"{prefix} field 'run_id' mismatch: expected {expected_run_id!r}, got {report.get('run_id')!r}"
    return None


def _tests_summary(tests: object) -> dict:
    if not isinstance(tests, list):
        return {"total": 0, "pass": 0, "fail": 0, "other": 0}
    summary = {"total": len(tests), "pass": 0, "fail": 0, "other": 0}
    for item in tests:
        result = item.get("result") if isinstance(item, dict) else None
        if result == "pass":
            summary["pass"] += 1
        elif result in {"fail", "failed", "error"}:
            summary["fail"] += 1
        else:
            summary["other"] += 1
    return summary


# ── polling ─────────────────────────────────────────────────────────
# PM #3346 parent-death detection: a single-round child that blocks in a long
# wait must not linger as an orphan after its parent dies. POSIX semantics:
# when the parent exits, the child's PPID is reparented to 1 (init/systemd).
# Windows has no equivalent signal — monitor is disabled there (os.name != "nt").
_parent_death_monitor_started: bool = False
_parent_death_monitor_lock = threading.Lock()
# PM #3351: PPID observed when the monitor starts. A process born with PPID=1
# (systemd services / daemons launched detached) must NOT be judged orphaned —
# only a genuine reparenting transition (initial != 1, later == 1) triggers.
_parent_death_initial_ppid: int | None = None


def _parent_process_died() -> bool:
    if _parent_death_initial_ppid is None or _parent_death_initial_ppid == 1:
        return False
    # POSIX: reparented-to-init after the parent exited is the orphan signal.
    return os.getppid() == 1


def _ensure_parent_death_monitor() -> None:
    global _parent_death_monitor_started, _parent_death_initial_ppid
    if os.name == "nt":
        return
    with _parent_death_monitor_lock:
        if _parent_death_monitor_started:
            return
        _parent_death_initial_ppid = os.getppid()
        _parent_death_monitor_started = True

        def _monitor_loop() -> None:
            while True:
                time.sleep(PARENT_DEATH_POLL_SEC)
                if _parent_process_died():
                    _log("parent process died; exiting with EXIT_PARENT_DEAD")
                    # os._exit: no state writes, no lock release — the parent is
                    # gone and clean exit is preferred over wounded teardown.
                    os._exit(EXIT_PARENT_DEAD)

        threading.Thread(target=_monitor_loop, daemon=True, name="parent-death-monitor").start()


def _wait_for_file(
    path: Path,
    description: str,
    timeout_sec: int = 0,
    expected_task_id: str | None = None,
    expected_round: int | None = None,
    expected_run_id: str | None = None,
    expected_role: str | None = None,
    heartbeat_ttl_sec: int = DEFAULT_HEARTBEAT_TTL_SEC,
    show_manual_hint: bool = True,
) -> dict | None:
    """Poll until *path* appears. Returns parsed JSON or None on timeout."""
    _ensure_parent_death_monitor()
    _log(f"Waiting for {path.name} ({description}) ...")
    if show_manual_hint:
        print(f"\n  >>> Tell the {'Worker' if 'work' in path.name else 'Reviewer'} to process their input file. <<<\n")
    start_time = time.monotonic()
    last_identity_mismatch: str | None = None
    last_logged_mismatch: str | None = None
    effective_expected_run_id = expected_run_id if expected_run_id is not None else _current_feed_run_id()

    def _candidate_if_matching_identity(data: dict, *, artifact_label: str) -> dict | None:
        nonlocal last_identity_mismatch
        require_run_id = effective_expected_run_id is not None
        if expected_task_id is None and expected_round is None and not require_run_id:
            return data
        artifact_task_id, artifact_round, artifact_run_id = _parse_artifact_identity(
            data,
            artifact_label=artifact_label,
            require_run_id=require_run_id,
        )
        expected_task = expected_task_id if expected_task_id is not None else artifact_task_id
        expected_round_num = expected_round if expected_round is not None else artifact_round
        expected_run = effective_expected_run_id if effective_expected_run_id is not None else artifact_run_id
        mismatches: list[str] = []
        if artifact_task_id != expected_task:
            mismatches.append(f"task_id expected {expected_task!r}, got {artifact_task_id!r}")
        if artifact_round != expected_round_num:
            mismatches.append(f"round expected {expected_round_num}, got {artifact_round!r}")
        if expected_run is not None and artifact_run_id != expected_run:
            mismatches.append(f"run_id expected {expected_run!r}, got {artifact_run_id!r}")
        if mismatches:
            last_identity_mismatch = f"{artifact_label}: " + "; ".join(mismatches)
            return None
        last_identity_mismatch = None
        return data

    while True:
        if expected_role is not None:
            alive, reason = _role_is_alive(expected_role, heartbeat_ttl_sec)
            if not alive:
                _log(f"Stopping wait: {reason}")
                return None
        if path.exists():
            data = _read_json_if_exists(path)
            if isinstance(data, dict):
                artifact_label = f"{path.name} while waiting for {description}"
                try:
                    candidate = _candidate_if_matching_identity(data, artifact_label=artifact_label)
                except ValidationError as e:
                    mismatch_text = str(e)
                    if mismatch_text != last_logged_mismatch:
                        _log(f"Ignoring invalid artifact identity in {path.name}: {mismatch_text}")
                        last_logged_mismatch = mismatch_text
                    candidate = None
                if candidate is not None:
                    _log(f"Found {path.name}")
                    return candidate
                if last_identity_mismatch and last_identity_mismatch != last_logged_mismatch:
                    _log(f"Ignoring stale artifact in {path.name}: {last_identity_mismatch}")
                    last_logged_mismatch = last_identity_mismatch
        elapsed = time.monotonic() - start_time
        if timeout_sec and elapsed >= timeout_sec:
            # Final probe to resolve write-vs-timeout races deterministically.
            final_data = _read_json_if_exists(path) if path.exists() else None
            if isinstance(final_data, dict):
                artifact_label = f"{path.name} final timeout probe for {description}"
                try:
                    candidate = _candidate_if_matching_identity(final_data, artifact_label=artifact_label)
                except ValidationError:
                    candidate = None
                if candidate is not None:
                    _log(f"Found {path.name} during final timeout probe")
                    return candidate
            _log(f"Timeout ({timeout_sec}s) waiting for {path.name}")
            return None
        if elapsed >= _WAIT_SAFETY_CAP_SEC:
            _log(f"Safety cap (24h) reached waiting for {path.name}")
            return None
        time.sleep(POLL_INTERVAL_SEC)


def _fail_with_state(
    state: dict,
    outcome: str,
    message: str,
    exit_code: int = EXIT_GENERAL_ERROR,
    task_path: str | None = None,
    paths: LoopPaths | None = None,
) -> None:
    _log(message)
    print(f"  Error: {message}", file=sys.stderr)
    resolved_paths = _resolve_paths(paths)
    _apply_state_transition(
        state,
        trigger=STATE_TRIGGER_TERMINAL_ERROR,
        paths=paths,
        updates={
            "outcome": outcome,
            "failed_at": _ts(),
            "error": message,
        },
    )
    _write_task_card_status(task_path or str(resolved_paths.task_card), TASK_STATUS_BLOCKED, paths=paths)
    # Write outcome summary before raising exception (best-effort)
    with contextlib.suppress(OSError):
        _write_round_summary(
            task_id=state.get("task_id", "UNKNOWN"),
            run_id=state.get("run_id", ""),
            outcome=outcome,
            round_num=state.get("round", 0),
            base_sha=state.get("base_sha", ""),
            head_sha=state.get("head_sha", state.get("base_sha", "")),
            files_changed=[],
            review_non_blocking=[],
            round_details=cast(list[dict], state.get("round_details", [])),
            review_blocking=[message],
            exit_code=exit_code,
            paths=resolved_paths,
            state=state,
        )
    try:
        # Map exit code to appropriate exception type
        if exit_code == EXIT_VALIDATION_ERROR:
            raise ValidationError(message)
        elif exit_code == EXIT_TIMEOUT:
            raise DispatchError(message)
        elif exit_code == EXIT_DIRTY_WORKTREE:
            raise DirtyWorktreeError(message)
        elif exit_code == EXIT_LOCK_FAILURE:
            raise StateError(message)
        elif exit_code == EXIT_INTERRUPTED:
            # Should not happen in normal flow, but map to base
            raise LoopKitError(message)
        else:
            # EXIT_GENERAL_ERROR or unknown -> ConfigError or LoopKitError?
            # Use ConfigError for config-related failures, LoopKitError for others
            raise ConfigError(message) if "config" in outcome.lower() else LoopKitError(message)
    except LoopKitError:
        # This function is an exit point; directly exit with the original exit_code
        sys.exit(exit_code)


def _write_template_if_missing(path: Path, content: str) -> bool:
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def _empty_module_map() -> dict:
    return {
        "files": [],
        "generated_at": _ts(),
        "total_files": 0,
    }


def _default_project_facts_content() -> str:
    return (
        "# Stable project facts\n"
        "- single-file rule: all production logic lives in src/loop_kit/orchestrator.py\n"
        "- subprocess-per-round: each review round runs in a dedicated subprocess\n"
    )


def _default_pitfalls_content() -> str:
    return (
        "# Known pitfalls\n"
        "- lock stale after crash can be misleading; confirm no live orchestrator PID before manual cleanup\n"
        "- Windows replace needs retry when antivirus/indexers hold short file locks\n"
    )


def _default_patterns_content() -> str:
    example = {
        "pattern": "Example: run uv tests after meaningful orchestrator edits",
        "category": "example",
        "confidence": 0.0,
        "last_verified": _ts(),
    }
    return json.dumps(example, ensure_ascii=False) + "\n"


def _parse_module_exports_and_docstring(text: str, rel_path: str) -> tuple[list[str], str]:
    try:
        tree = ast.parse(text, filename=rel_path)
    except SyntaxError:
        return [], ""

    exports: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            exports.append(f"def {node.name}:L{node.lineno}")
        elif isinstance(node, ast.AsyncFunctionDef):
            exports.append(f"async def {node.name}:L{node.lineno}")
        elif isinstance(node, ast.ClassDef):
            exports.append(f"class {node.name}:L{node.lineno}")

    module_docstring = ast.get_docstring(tree) or ""
    first_line = module_docstring.splitlines()[0].strip() if module_docstring else ""
    return exports, first_line


def _index_module_file(path: Path, rel_path: str, stat_result: os.stat_result) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = ""

    exports, docstring = _parse_module_exports_and_docstring(text, rel_path)
    return {
        "path": rel_path,
        "exports": exports,
        "docstring": docstring,
        "loc": len(text.splitlines()),
        "size_bytes": stat_result.st_size,
        "last_modified": stat_result.st_mtime_ns,
    }


def _load_existing_module_map_entries(paths: LoopPaths | None = None) -> dict[str, dict]:
    data = _read_json_if_exists(_resolve_paths(paths).module_map_file)
    if not isinstance(data, dict):
        return {}
    raw_files = data.get("files")
    if not isinstance(raw_files, list):
        return {}

    entries: dict[str, dict] = {}
    for item in raw_files:
        if not isinstance(item, dict):
            continue
        rel_path = item.get("path")
        if not isinstance(rel_path, str) or not rel_path:
            continue
        entries[rel_path] = item
    return entries


def _can_reuse_module_entry(entry: object, rel_path: str, *, size_bytes: int, last_modified: int) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("path") != rel_path:
        return False
    if entry.get("size_bytes") != size_bytes or entry.get("last_modified") != last_modified:
        return False
    exports = entry.get("exports")
    if not isinstance(exports, list) or not all(isinstance(name, str) for name in exports):
        return False
    if not isinstance(entry.get("docstring"), str):
        return False
    return isinstance(entry.get("loc"), int)


def _build_module_entry(path: Path, existing_entries: dict[str, dict]) -> dict | None:
    try:
        stat_result = path.stat()
    except OSError:
        return None

    rel_path = path.relative_to(ROOT).as_posix()
    existing = existing_entries.get(rel_path)
    if _can_reuse_module_entry(
        existing,
        rel_path,
        size_bytes=stat_result.st_size,
        last_modified=stat_result.st_mtime_ns,
    ):
        return dict(existing)
    return _index_module_file(path, rel_path, stat_result)


def cmd_index(paths: LoopPaths | None = None) -> None:
    resolved_paths = _resolve_paths(paths)
    resolved_paths.context_dir.mkdir(parents=True, exist_ok=True)
    source_dir = ROOT / "src" / "loop_kit"
    existing_entries = _load_existing_module_map_entries(paths=resolved_paths)

    files: list[dict] = []
    for module_path in sorted(source_dir.rglob("*.py")):
        if not module_path.is_file():
            continue
        entry = _build_module_entry(module_path, existing_entries)
        if entry is not None:
            files.append(entry)

    payload = {
        "files": files,
        "generated_at": _ts(),
        "total_files": len(files),
    }
    _atomic_write_json(resolved_paths.module_map_file, payload)
    _log(f"Module index updated: {_display_path(resolved_paths.module_map_file)} ({len(files)} files)")
    print(f"  Indexed: {len(files)} files -> {_display_path(resolved_paths.module_map_file)}")


# ── init ────────────────────────────────────────────────────────────
def cmd_init(paths: LoopPaths | None = None) -> None:
    resolved_paths = _resolve_paths(paths)
    if _is_git_repo_root(resolved_paths.root):
        _prune_stale_worktrees(paths=resolved_paths)
    loop_dir = resolved_paths.dir
    logs_dir = resolved_paths.logs
    runtime_dir = loop_dir / "runtime"
    archive_dir = resolved_paths.archive
    handoff_dir = loop_dir / "handoff"
    context_dir = loop_dir / "context"
    loop_dir.mkdir(exist_ok=True)
    (loop_dir / "examples").mkdir(exist_ok=True)
    logs_dir.mkdir(exist_ok=True)
    runtime_dir.mkdir(exist_ok=True)
    archive_dir.mkdir(exist_ok=True)
    handoff_dir.mkdir(exist_ok=True)
    context_dir.mkdir(exist_ok=True)
    templates_dir = _loop_templates_dir(paths=resolved_paths)
    templates_dir.mkdir(exist_ok=True)
    _log(f"Initialized loop directory: {loop_dir}")
    print(f"  Created: {loop_dir}")
    print(f"  Created: {logs_dir}")
    print(f"  Created: {runtime_dir}")
    print(f"  Created: {archive_dir}")
    print(f"  Created: {handoff_dir}")
    print(f"  Created: {context_dir}")
    print(f"  Created: {templates_dir}")
    if not resolved_paths.module_map_file.exists():
        _atomic_write_json(resolved_paths.module_map_file, _empty_module_map())
        print(f"  Created: {resolved_paths.module_map_file}")
    if _write_template_if_missing(resolved_paths.project_facts, _default_project_facts_content()):
        print(f"  Created: {resolved_paths.project_facts}")
    if _write_template_if_missing(resolved_paths.pitfalls, _default_pitfalls_content()):
        print(f"  Created: {resolved_paths.pitfalls}")
    if _write_template_if_missing(resolved_paths.patterns, _default_patterns_content()):
        print(f"  Created: {resolved_paths.patterns}")
    # copy example task card if not present
    example = loop_dir / "examples" / "task_card.json"
    if not example.exists():
        example.write_text(
            json.dumps(
                {
                    "task_id": "T-001",
                    "goal": "<one-sentence goal>",
                    "in_scope": ["<file or module>"],
                    "out_of_scope": [],
                    "acceptance_criteria": ["<measurable criterion>"],
                    "depends_on": [],
                    "lanes": [
                        {
                            "lane_id": "lane_core",
                            "owner_paths": ["src/loop_kit/orchestrator.py"],
                            "depends_on": [],
                            "backend_preference": "codex",
                            "acceptance_checks": ["<lane-specific check>"],
                        }
                    ],
                    "constraints": [],
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"  Created: {example}")
    worker_template = _worker_prompt_template_path(paths=resolved_paths)
    if _write_template_if_missing(worker_template, DEFAULT_WORKER_PROMPT_TEMPLATE + "\n"):
        print(f"  Created: {worker_template}")
    reviewer_template = _reviewer_prompt_template_path(paths=resolved_paths)
    if _write_template_if_missing(reviewer_template, DEFAULT_REVIEWER_PROMPT_TEMPLATE + "\n"):
        print(f"  Created: {reviewer_template}")


# ── status ──────────────────────────────────────────────────────────
def cmd_status(
    *,
    tree: bool = False,
    dependency_map: bool = False,
    paths: LoopPaths | None = None,
    json_output: bool = False,
    outcome_only: bool = False,
) -> None:
    resolved_paths = _resolve_paths(paths)
    state = _load_state(paths=resolved_paths)

    if json_output:
        if outcome_only and state.get("outcome") in _TERMINAL_SUCCESS_OUTCOMES:
            print(json.dumps({"outcome": state["outcome"]}, ensure_ascii=False))
            return
        payload: dict[str, object] = {
            "state": state.get("state", "unknown"),
            "round": state.get("round", 0),
            "task_id": state.get("task_id"),
            "run_id": state.get("run_id"),
            "outcome": state.get("outcome"),
            "base_sha": state.get("base_sha"),
            "head_sha": state.get("head_sha"),
            "sessions": _normalize_sessions_map(state.get("sessions")),
            "started_at": state.get("started_at"),
            "lane_state": state.get("lane_state"),
        }
        # Include bus file status
        bus_files: dict[str, str] = {}
        for p in [
            resolved_paths.task_card,
            resolved_paths.work_report,
            resolved_paths.review_request,
            resolved_paths.review_report,
            resolved_paths.fix_list,
        ]:
            bus_files[p.name] = "exists" if p.exists() else "missing"
        payload["bus_files"] = bus_files
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    print(f"State: {state.get('state', 'unknown')}")
    print(f"Round: {state.get('round', 0)}")
    task_id = state.get("task_id")
    if task_id:
        print(f"Task ID: {task_id}")
    outcome = state.get("outcome")
    if outcome:
        print(f"Outcome: {outcome}")
    print()
    print("Bus files:")
    for p in [
        resolved_paths.task_card,
        resolved_paths.work_report,
        resolved_paths.review_request,
        resolved_paths.review_report,
        resolved_paths.fix_list,
    ]:
        marker = "EXISTS" if p.exists() else "missing"
        print(f"  {p.name}: {marker}")
    print()
    project_facts = _load_project_facts(paths=resolved_paths)
    pitfalls = _load_pitfalls(paths=resolved_paths)
    patterns, stale_count = _load_patterns_with_governance(persist=False, paths=resolved_paths)
    high_conf_count = sum(
        1 for entry in patterns if _coerce_confidence(entry.get("confidence"), default=0.0) >= PATTERN_HIGH_CONFIDENCE
    )
    facts_stale = _count_stale_jsonl_entries(_DEFAULT_FACTS_JSONL, _KNOWLEDGE_STALE_PRUNE_DAYS)
    pitfalls_stale = _count_stale_jsonl_entries(_DEFAULT_PITFALLS_JSONL, _KNOWLEDGE_STALE_PRUNE_DAYS)
    print("Context files:")
    print(
        "  "
        f"{resolved_paths.project_facts.name}: "
        f"{'EXISTS' if resolved_paths.project_facts.exists() else 'missing'} "
        f"(facts={len(project_facts)}, stale={facts_stale})"
    )
    print(
        f"  {resolved_paths.pitfalls.name}: "
        f"{'EXISTS' if resolved_paths.pitfalls.exists() else 'missing'} "
        f"(pitfalls={len(pitfalls)}, stale={pitfalls_stale})"
    )
    print(
        "  "
        f"{resolved_paths.patterns.name}: "
        f"{'EXISTS' if resolved_paths.patterns.exists() else 'missing'} "
        f"(entries={len(patterns)}, high_confidence={high_conf_count}, stale={stale_count})"
    )
    print()
    print("Heartbeats:")
    for role in ("worker", "reviewer"):
        hb = _heartbeat_path(role, paths=resolved_paths)
        marker = "EXISTS" if hb.exists() else "missing"
        print(f"  {hb.name}: {marker}")
    if tree:
        print()
        print("Dependency tree:")
        if not resolved_paths.task_card.exists():
            print("  task_card.json missing; cannot render dependency tree.")
        else:
            snapshot = _build_task_dependency_snapshot(str(resolved_paths.task_card), paths=resolved_paths)
            for line in _render_dependency_tree(snapshot):
                print(f"  {line}")
            root_blockers = _dependency_blocked_reasons(snapshot)
            if root_blockers:
                print("  Root blockers:")
                for reason in root_blockers:
                    print(f"    - {reason}")
            else:
                print("  Root blockers: none")
    if dependency_map:
        print()
        print("Critical dependency map:")
        for line in _render_critical_dependency_map_lines():
            print(line)


def _restore_target_name_from_archive(stem: str) -> str:
    if stem == "summary":
        return "summary.json"
    prefix, sep, suffix = stem.partition("_")
    if sep and prefix.startswith("r") and prefix[1:].isdigit() and suffix:
        return f"{suffix}.json"
    return f"{stem}.json"


def _resolve_archive_restore_source(archive_dir: Path, restore_name: str) -> Path:
    archive_root = archive_dir.resolve()
    try:
        source = (archive_dir / restore_name).resolve(strict=False)
    except OSError as e:
        raise LoopKitError(f"Cannot resolve restore path: {e}") from e
    if not source.is_relative_to(archive_root):
        raise LoopKitError("Restore path escapes archive")
    if not source.exists():
        raise LoopKitError("Archive file not found")
    try:
        resolved_source = source.resolve(strict=True)
    except OSError as e:
        raise LoopKitError(f"Cannot resolve restore path: {e}") from e
    if not resolved_source.is_relative_to(archive_root):
        raise LoopKitError("Restore path escapes archive (symlink)")
    return source


def _validate_task_id_arg(task_id: str) -> str:
    normalized = task_id.strip()
    if not normalized:
        raise ValidationError("task_id must not be empty")
    if ".." in normalized or "/" in normalized or "\\" in normalized:
        raise ValidationError("invalid task_id (path traversal not allowed)")
    return normalized


def cmd_archive(task_id: str, restore: str | None = None, paths: LoopPaths | None = None) -> None:
    resolved_paths = _resolve_paths(paths)
    try:
        task_id = _validate_task_id_arg(task_id)
        archive_dir = _task_archive_dir(task_id, paths=resolved_paths)
        if restore is None:
            if not archive_dir.exists():
                print(f"No archive directory for task_id={task_id}: {archive_dir}")
                return
            files = sorted(path.name for path in archive_dir.glob("*.json") if path.is_file())
            if not files:
                print(f"No archived files for task_id={task_id}: {archive_dir}")
                return
            print(f"Archive directory: {archive_dir}")
            for name in files:
                print(f"  {name}")
            return

        restore_name = restore if restore.endswith(".json") else f"{restore}.json"
        try:
            src = _resolve_archive_restore_source(archive_dir, restore_name)
        except LoopKitError as e:
            if "not found" in str(e).lower():
                print(
                    f"Error: archive file not found for task_id={task_id}: {archive_dir / restore_name}",
                    file=sys.stderr,
                )
            else:
                print("Error: restore path escapes archive directory", file=sys.stderr)
            raise
        target_name = _restore_target_name_from_archive(src.stem)
        dest = resolved_paths.dir / target_name
        shutil.copy2(src, dest)
        print(f"Restored {src.name} -> {dest}")
    except ValidationError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(EXIT_GENERAL_ERROR)
    except LoopKitError:
        sys.exit(EXIT_GENERAL_ERROR)


# ── extract-diff ────────────────────────────────────────────────────
def cmd_extract_diff(base: str, head: str) -> None:
    try:
        for ref in (base, head):
            if not _is_valid_ref(ref):
                print(f"Error: invalid git ref: {ref!r}", file=sys.stderr)
                raise LoopKitError(f"Invalid git ref: {ref}")
        print(_diff(base, head))
    except ValidationError:
        sys.exit(EXIT_VALIDATION_ERROR)
    except LoopKitError:
        sys.exit(EXIT_GENERAL_ERROR)


def _archive_round_artifact_path(
    task_id: str,
    round_num: int,
    artifact_name: str,
    *,
    paths: LoopPaths | None = None,
) -> Path:
    return _task_archive_dir(task_id, paths=paths) / f"r{round_num}_{artifact_name}.json"


def _archive_has_round_artifacts(archive_dir: Path, round_num: int) -> bool:
    return any(path.is_file() for path in archive_dir.glob(f"r{round_num}_*.json"))


def _load_archived_round_artifact(
    task_id: str,
    round_num: int,
    artifact_name: str,
    *,
    paths: LoopPaths | None = None,
) -> object:
    path = _archive_round_artifact_path(task_id, round_num, artifact_name, paths=paths)
    if not path.exists():
        raise ValidationError(f"Missing archived artifact for task_id={task_id} round={round_num}: {path.name}")
    try:
        payload = _load_json_with_limit(path, label=path.name)
    except (ConfigError, json.JSONDecodeError, OSError) as e:
        raise ValidationError(
            f"Unable to load archived artifact for task_id={task_id} round={round_num}: {path.name} ({e})"
        ) from e
    _enforce_artifact_identity(
        payload,
        artifact_label=f"archived artifact {path.name}",
        expected_task_id=task_id,
        expected_round=round_num,
    )
    return payload


def _json_for_diff(payload: object) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def cmd_diff(
    task_id: str,
    base_round: int,
    head_round: int,
    *,
    artifact: str = "all",
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    try:
        task_id = _validate_task_id_arg(task_id)
        base_round = _coerce_int_config(base_round, field_name="base_round", minimum=1)
        head_round = _coerce_int_config(head_round, field_name="head_round", minimum=1)
        if base_round == head_round:
            raise ValidationError("base_round and head_round must differ")
        if artifact != "all" and artifact not in _ROUND_ARTIFACT_NAMES:
            raise ValidationError(f"artifact must be one of: all, {', '.join(_ROUND_ARTIFACT_NAMES)}; got {artifact!r}")

        archive_dir = _task_archive_dir(task_id, paths=resolved_paths)
        if not archive_dir.exists():
            raise ValidationError(f"No archive directory for task_id={task_id}: {archive_dir}")
        for round_num in (base_round, head_round):
            if not _archive_has_round_artifacts(archive_dir, round_num):
                raise ValidationError(f"No archived artifacts found for task_id={task_id} round={round_num}")

        selected_artifacts = _ROUND_ARTIFACT_NAMES if artifact == "all" else (artifact,)
        for i, artifact_name in enumerate(selected_artifacts):
            base_payload = _load_archived_round_artifact(
                task_id,
                base_round,
                artifact_name,
                paths=resolved_paths,
            )
            head_payload = _load_archived_round_artifact(
                task_id,
                head_round,
                artifact_name,
                paths=resolved_paths,
            )
            base_text = _json_for_diff(base_payload)
            head_text = _json_for_diff(head_payload)
            diff_lines = list(
                difflib.unified_diff(
                    base_text.splitlines(),
                    head_text.splitlines(),
                    fromfile=f"r{base_round}_{artifact_name}.json",
                    tofile=f"r{head_round}_{artifact_name}.json",
                    lineterm="",
                )
            )
            if artifact == "all":
                print(f"## {artifact_name}")
            if diff_lines:
                print("\n".join(diff_lines))
            else:
                print("(no changes)")
            if i != len(selected_artifacts) - 1:
                print()
    except ValidationError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(EXIT_VALIDATION_ERROR)
    except LoopKitError:
        sys.exit(EXIT_GENERAL_ERROR)


def _archive_rounds_for_task(task_id: str, *, paths: LoopPaths | None = None) -> list[int]:
    archive_dir = _task_archive_dir(task_id, paths=paths)
    if not archive_dir.exists():
        return []
    pattern = re.compile(r"^r(\d+)_(state|work_report|review_report)\.json$")
    rounds: set[int] = set()
    for path in archive_dir.glob("r*_*.json"):
        match = pattern.match(path.name)
        if match is None:
            continue
        rounds.add(int(match.group(1)))
    return sorted(rounds)


def _task_run_id_from_state(task_id: str, *, paths: LoopPaths | None = None) -> str | None:
    state = _load_state(paths=paths)
    state_task_id = state.get("task_id")
    if not isinstance(state_task_id, str) or state_task_id != task_id:
        return None
    return _normalize_run_id(state.get("run_id"))


def _round_artifact_payload_for_report(
    task_id: str,
    round_num: int,
    artifact_name: str,
    *,
    paths: LoopPaths | None = None,
) -> dict[str, object] | None:
    resolved_paths = _resolve_paths(paths)
    expected_run_id = _task_run_id_from_state(task_id, paths=resolved_paths)
    archive_path = _archive_round_artifact_path(task_id, round_num, artifact_name, paths=resolved_paths)
    if archive_path.exists():
        archive_data = _load_archived_round_artifact(
            task_id,
            round_num,
            artifact_name,
            paths=resolved_paths,
        )
        return cast(dict[str, object], archive_data)
    live_path: Path | None = None
    if artifact_name == "state":
        live_path = resolved_paths.state
    elif artifact_name == "work_report":
        live_path = resolved_paths.work_report
    elif artifact_name == "review_report":
        live_path = resolved_paths.review_report
    if live_path is None:
        return None
    live_data = _read_json_if_exists(live_path)
    if not isinstance(live_data, dict):
        return None
    live_task_id = live_data.get("task_id")
    live_round = live_data.get("round")
    if live_task_id != task_id or live_round != round_num:
        return None
    live_run_id = _normalize_run_id(live_data.get("run_id"))
    if expected_run_id is not None and live_run_id not in (None, expected_run_id):
        return None
    return cast(dict[str, object], live_data)


def _lane_state_map_from_state_payload(state_payload: dict[str, object] | None) -> dict[str, dict[str, object]]:
    if not isinstance(state_payload, dict):
        return {}
    lanes_raw = state_payload.get("lanes")
    if not isinstance(lanes_raw, dict):
        return {}
    lane_state: dict[str, dict[str, object]] = {}
    for lane_id_raw, lane_payload in lanes_raw.items():
        if not isinstance(lane_id_raw, str):
            continue
        lane_id = lane_id_raw.strip()
        if not lane_id:
            continue
        if isinstance(lane_payload, dict):
            lane_state[lane_id] = dict(lane_payload)
        else:
            lane_state[lane_id] = {}
    return lane_state


def _lane_status_map_from_state_payload(state_payload: dict[str, object] | None) -> dict[str, str]:
    lane_state = _lane_state_map_from_state_payload(state_payload)
    statuses: dict[str, str] = {}
    for lane_id, lane_payload in lane_state.items():
        lane_status = "unknown"
        status_raw = lane_payload.get("status")
        if isinstance(status_raw, str) and status_raw.strip():
            lane_status = status_raw.strip()
        statuses[lane_id] = lane_status
    return statuses


def _apply_lane_review_fields_to_runtime_metric(
    metric: LaneRuntimeMetrics,
    *,
    lane_state_entry: dict[str, object] | None,
) -> None:
    if not isinstance(lane_state_entry, dict):
        return
    decision_raw = lane_state_entry.get("review_decision")
    if isinstance(decision_raw, str) and decision_raw.strip():
        metric["review_decision"] = decision_raw.strip()
    review_status_raw = lane_state_entry.get("review_status")
    if isinstance(review_status_raw, str) and review_status_raw.strip():
        metric["review_status"] = review_status_raw.strip()
    review_backend_raw = lane_state_entry.get("review_backend")
    if isinstance(review_backend_raw, str) and review_backend_raw.strip():
        metric["review_backend"] = review_backend_raw.strip()
    review_duration_raw = _coerce_non_negative_int(lane_state_entry.get("review_duration_ms"))
    if review_duration_raw is not None:
        metric["review_duration_ms"] = review_duration_raw
    review_blocking_raw = _coerce_non_negative_int(lane_state_entry.get("review_blocking_issues"))
    if review_blocking_raw is not None:
        metric["review_blocking_issues"] = review_blocking_raw


def _lane_runtime_summary_for_round(
    *,
    work_payload: dict[str, object] | None,
    state_payload: dict[str, object] | None,
) -> dict[str, object] | None:
    lane_state_map = _lane_state_map_from_state_payload(state_payload)
    lane_statuses = _lane_status_map_from_state_payload(state_payload)
    runtime_rows: list[LaneRuntimeMetrics] = []
    if isinstance(work_payload, dict):
        lane_metrics_raw = work_payload.get("lane_metrics")
        if isinstance(lane_metrics_raw, list):
            for item in lane_metrics_raw:
                if not isinstance(item, dict):
                    continue
                lane_id_raw = item.get("lane_id")
                default_lane_id = lane_id_raw.strip() if isinstance(lane_id_raw, str) and lane_id_raw.strip() else None
                default_status = lane_statuses.get(default_lane_id or "", "completed")
                metric = _normalize_lane_runtime_metrics(
                    item,
                    default_lane_id=default_lane_id,
                    default_status=default_status,
                    default_backend="",
                )
                if metric is not None:
                    _apply_lane_review_fields_to_runtime_metric(
                        metric,
                        lane_state_entry=lane_state_map.get(cast(str, metric["lane_id"])),
                    )
                    runtime_rows.append(metric)
        if not runtime_rows:
            default_lane_id = (
                cast(str, work_payload["lane_id"])
                if isinstance(work_payload.get("lane_id"), str) and cast(str, work_payload["lane_id"]).strip()
                else _SERIAL_LANE_ID
            )
            default_status = lane_statuses.get(default_lane_id, "completed")
            default_backend = _normalized_backend_name(work_payload.get("backend"))
            serial_metric = _normalize_lane_runtime_metrics(
                work_payload,
                default_lane_id=default_lane_id,
                default_status=default_status,
                default_backend=default_backend,
            )
            if serial_metric is not None:
                _apply_lane_review_fields_to_runtime_metric(
                    serial_metric,
                    lane_state_entry=lane_state_map.get(cast(str, serial_metric["lane_id"])),
                )
                runtime_rows.append(serial_metric)

    existing_lane_ids = {str(metric.get("lane_id", "")) for metric in runtime_rows}
    for lane_id in sorted(lane_statuses):
        if lane_id in existing_lane_ids:
            continue
        row: LaneRuntimeMetrics = {
            "lane_id": lane_id,
            "status": lane_statuses[lane_id],
            "backend": "",
            "duration_ms": 0,
            "cost_cents": 0,
        }
        _apply_lane_review_fields_to_runtime_metric(
            row,
            lane_state_entry=lane_state_map.get(lane_id),
        )
        runtime_rows.append(row)
    if not runtime_rows:
        return None

    total_duration_ms = 0
    total_cost_cents = 0
    total_input_tokens = 0
    total_output_tokens = 0
    total_tokens = 0
    has_any_input_tokens = False
    has_any_output_tokens = False
    has_any_total_tokens = False
    for metric in runtime_rows:
        total_duration_ms += cast(int, metric.get("duration_ms", 0))
        total_cost_cents += cast(int, metric.get("cost_cents", 0))
        input_tokens = metric.get("input_tokens")
        if isinstance(input_tokens, int):
            has_any_input_tokens = True
            total_input_tokens += input_tokens
        output_tokens = metric.get("output_tokens")
        if isinstance(output_tokens, int):
            has_any_output_tokens = True
            total_output_tokens += output_tokens
        row_total_tokens = metric.get("total_tokens")
        if isinstance(row_total_tokens, int):
            has_any_total_tokens = True
            total_tokens += row_total_tokens
    summary: dict[str, object] = {
        "lane_count": len(runtime_rows),
        "total_duration_ms": total_duration_ms,
        "total_cost_cents": total_cost_cents,
        "lanes": runtime_rows,
    }
    if has_any_input_tokens:
        summary["input_tokens"] = total_input_tokens
    if has_any_output_tokens:
        summary["output_tokens"] = total_output_tokens
    if has_any_total_tokens:
        summary["total_tokens"] = total_tokens
    return summary


def _build_task_report(task_id: str, *, paths: LoopPaths | None = None) -> dict[str, object]:
    resolved_paths = _resolve_paths(paths)
    state = _load_state(paths=resolved_paths)
    task_card_data = _read_json_if_exists(resolved_paths.task_card)
    goal = ""
    if isinstance(task_card_data, dict):
        task_card_task_id = task_card_data.get("task_id")
        task_card_goal = task_card_data.get("goal")
        if task_card_task_id == task_id and isinstance(task_card_goal, str):
            goal = task_card_goal.strip()

    state_task_id = state.get("task_id")
    state_status = "unknown"
    state_outcome: str | None = None
    state_round = 0
    if state_task_id == task_id:
        status = state.get("state")
        if isinstance(status, str) and status.strip():
            state_status = status.strip()
        outcome = state.get("outcome")
        if isinstance(outcome, str) and outcome.strip():
            state_outcome = outcome.strip()
        round_value = state.get("round")
        if isinstance(round_value, int) and round_value > 0:
            state_round = round_value

    archived_rounds = _archive_rounds_for_task(task_id, paths=resolved_paths)
    rounds = sorted(set(archived_rounds + ([state_round] if state_round > 0 else [])))

    decisions: list[dict[str, object]] = []
    changed_files: list[dict[str, object]] = []
    lane_runtime: list[dict[str, object]] = []
    for round_num in rounds:
        review = _round_artifact_payload_for_report(
            task_id,
            round_num,
            "review_report",
            paths=resolved_paths,
        )
        if isinstance(review, dict):
            decision = review.get("decision")
            if isinstance(decision, str) and decision.strip():
                decisions.append({"round": round_num, "decision": decision.strip()})

        work = _round_artifact_payload_for_report(
            task_id,
            round_num,
            "work_report",
            paths=resolved_paths,
        )
        if isinstance(work, dict):
            raw_files = work.get("files_changed")
            files: list[str] = []
            if isinstance(raw_files, list):
                files = sorted({item.strip() for item in raw_files if isinstance(item, str) and item.strip()})
            if files:
                changed_files.append({"round": round_num, "files": files})
        state_payload = _round_artifact_payload_for_report(
            task_id,
            round_num,
            "state",
            paths=resolved_paths,
        )
        lane_summary = _lane_runtime_summary_for_round(work_payload=work, state_payload=state_payload)
        if lane_summary is not None:
            lane_summary["round"] = round_num
            lane_runtime.append(lane_summary)

    return {
        "task_id": task_id,
        "goal": goal,
        "status": state_status,
        "outcome": state_outcome,
        "current_round": state_round,
        "rounds": rounds,
        "decisions": decisions,
        "changed_files": changed_files,
        "lane_runtime": lane_runtime,
    }


def _render_task_report_markdown(report: dict[str, object]) -> str:
    rounds = report.get("rounds")
    round_text = ", ".join(str(item) for item in rounds) if isinstance(rounds, list) and rounds else "none"
    lines = [
        f"# Task Report: {report.get('task_id', '')}",
        "",
        f"- Goal: {report.get('goal') or '<unknown>'}",
        f"- Status: {report.get('status') or 'unknown'}",
        f"- Outcome: {report.get('outcome') or 'n/a'}",
        f"- Current round: {report.get('current_round') or 0}",
        f"- Rounds: {round_text}",
        "",
        "## Decisions",
    ]
    decisions = report.get("decisions")
    if isinstance(decisions, list) and decisions:
        for item in decisions:
            if not isinstance(item, dict):
                continue
            lines.append(f"- r{item.get('round')}: {item.get('decision')}")
    else:
        lines.append("- none")

    lines.extend(
        [
            "",
            "## Changed Files",
        ]
    )
    changed_files = report.get("changed_files")
    if isinstance(changed_files, list) and changed_files:
        for item in changed_files:
            if not isinstance(item, dict):
                continue
            files = item.get("files")
            if isinstance(files, list) and files:
                lines.append(f"- r{item.get('round')}: {', '.join(str(name) for name in files)}")
    else:
        lines.append("- none")

    lines.extend(
        [
            "",
            "## Lane Runtime",
        ]
    )
    lane_runtime = report.get("lane_runtime")
    if isinstance(lane_runtime, list) and lane_runtime:
        for round_item in lane_runtime:
            if not isinstance(round_item, dict):
                continue
            lines.append(
                "- "
                f"r{round_item.get('round')}: "
                f"lane_count={round_item.get('lane_count', 0)} "
                f"total_duration_ms={round_item.get('total_duration_ms', 0)} "
                f"total_cost_cents={round_item.get('total_cost_cents', 0)}"
            )
            lanes = round_item.get("lanes")
            if not isinstance(lanes, list):
                continue
            for lane in lanes:
                if not isinstance(lane, dict):
                    continue
                lane_id = lane.get("lane_id", "<unknown>")
                lane_status = lane.get("status", "unknown")
                lane_backend = lane.get("backend") or "<unknown>"
                lane_duration = lane.get("duration_ms", 0)
                lane_cost = lane.get("cost_cents", 0)
                lane_total_tokens = lane.get("total_tokens")
                token_text = lane_total_tokens if isinstance(lane_total_tokens, int) else "n/a"
                review_decision = lane.get("review_decision")
                review_suffix = (
                    f" review_decision={review_decision}"
                    if isinstance(review_decision, str) and review_decision.strip()
                    else ""
                )
                lines.append(
                    "  - "
                    f"{lane_id}: status={lane_status} backend={lane_backend} "
                    f"duration_ms={lane_duration} cost_cents={lane_cost} total_tokens={token_text}{review_suffix}"
                )
    else:
        lines.append("- none")
    return "\n".join(lines)


def cmd_report(
    task_id: str | None,
    *,
    output_format: Literal["json", "markdown"] = "json",
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    try:
        resolved_task_id = task_id
        if resolved_task_id is None:
            state = _load_state(paths=resolved_paths)
            raw_task_id = state.get("task_id")
            resolved_task_id = raw_task_id if isinstance(raw_task_id, str) else None
        if resolved_task_id is None:
            raise ValidationError("task_id is required (provide --task-id or ensure state.json has task_id)")
        resolved_task_id = _validate_task_id_arg(resolved_task_id)

        report = _build_task_report(resolved_task_id, paths=resolved_paths)
        if output_format == "markdown":
            print(_render_task_report_markdown(report))
            return
        if output_format != "json":
            raise ValidationError(f"unsupported report format: {output_format}")
        print(json.dumps(report, indent=2, ensure_ascii=False))
    except ValidationError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(EXIT_VALIDATION_ERROR)
    except LoopKitError:
        sys.exit(EXIT_GENERAL_ERROR)


def cmd_heartbeat(role: str, interval: int, paths: LoopPaths | None = None) -> None:
    role = role.lower().strip()
    if role not in {"worker", "reviewer"}:
        print(f"Error: invalid role: {role}", file=sys.stderr)
        raise ValidationError(f"Invalid role: {role}")
    resolved_paths = _resolve_paths(paths)
    resolved_paths.dir.mkdir(exist_ok=True)
    resolved_paths.runtime_dir.mkdir(exist_ok=True)
    hb = _heartbeat_path(role, paths=resolved_paths)
    _log(f"Heartbeat started for role={role} interval={interval}s")
    print(f"  Writing heartbeat: {hb}")
    print("  Press Ctrl+C to stop.")
    try:
        while True:
            payload = {
                "role": role,
                "pid": os.getpid(),
                "updated_at": _ts(),
                "cwd": str(ROOT),
            }
            hb.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            _feed_event(
                FEED_HEARTBEAT,
                data=_feed_data(
                    role=role,
                    source="manual",
                    pid=payload["pid"],
                    updated_at=payload["updated_at"],
                ),
            )
            time.sleep(max(1, interval))
    except KeyboardInterrupt:
        _log(f"Heartbeat stopped for role={role}")
        print("\n  Heartbeat stopped.")
        sys.exit(EXIT_OK)


def cmd_config() -> None:
    resolved_paths = _resolve_paths()
    file_cfg = _load_config(paths=resolved_paths)
    env_cfg = _load_env_config()
    print("Effective configuration (CLI > env > file > default):")
    print(f"  config_root={resolved_paths.dir}")
    for key, default in (
        ("max_rounds", 3),
        ("timeout", 0),
        ("heartbeat_ttl", 0),
        ("dispatch_timeout", 0),
        ("dispatch_retries", 2),
        ("dispatch_retry_base_sec", 5),
        ("max_session_rounds", 0),
        ("max_parallel_workers", DEFAULT_MAX_PARALLEL_WORKERS),
        ("artifact_timeout", 90),
        ("worker_backend", "opencode"),
        ("reviewer_backend", "opencode"),
        ("dispatch_backend", "native"),
        ("auto_dispatch", False),
        ("worker_noop_as_error", True),
        ("worker_noop_evidence_gating", True),
        ("allow_dirty", False),
        ("verbose", False),
        ("aggressive_parallelism", False),
        ("require_heartbeat", False),
        # PM #5503: declared target dsh build (checked by `check-dsh`).
        ("dsh_target_build", DEFAULT_DSH_TARGET_BUILD),
    ):
        env_val = env_cfg.get(key)
        file_val = file_cfg.get(key)
        effective = env_val if env_val is not None else (file_val if file_val is not None else default)
        source = "env" if env_val is not None else ("file" if file_val is not None else "default")
        env_str = f" (env={env_val!r})" if env_val is not None else ""
        file_str = f" (file={file_val!r})" if file_val is not None and env_val is None else ""
        print(f"  {key}={effective!r} [{source}]{env_str}{file_str}")

    policy = _load_preflight_policy(paths=resolved_paths)
    if policy:
        print(f"  preflight: loaded ({len(policy)} rules)")
        for k in sorted(policy.keys()):
            print(f"    {k}={policy[k]!r}")
    else:
        print("  preflight: (none — create .loop/preflight.yaml to enable)")


def cmd_session() -> None:
    resolved_paths = _resolve_paths()
    state = _load_state(paths=resolved_paths)
    run_id = _ensure_state_run_id(state)
    sessions = _normalize_sessions_map(state.get("sessions"))
    print("Session state:")
    print(f"  run_id={run_id}")
    print(f"  task_id={state.get('task_id')}")
    print(f"  round={state.get('round')}")
    if not sessions:
        print("  sessions: (none)")
    else:
        print("  sessions:")
        for role in _SESSION_ROLES:
            entry = sessions.get(role)
            if not entry:
                print(f"    {role}: (none)")
                continue
            sid = entry.get("session_id", "?")
            backend = entry.get("backend", "?")
            started = entry.get("started_round", "?")
            print(f"    {role}: backend={backend} session={sid} started_round={started}")


def cmd_health(ttl: int) -> None:
    for role in ("worker", "reviewer"):
        alive, reason = _role_is_alive(role, ttl)
        status = "alive" if alive else "dead"
        print(f"  {role}: {status}  ({reason})")


def cmd_dispatch_metrics(
    *,
    task_id: str | None = None,
    role: Literal["all", "worker", "reviewer"] = "all",
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    normalized_task_id = task_id.strip() if isinstance(task_id, str) and task_id.strip() else None
    normalized_role = role.strip().lower()
    feed_path = _feed_log_path(paths=resolved_paths)
    rows = _collect_dispatch_phase_metrics_events(
        feed_path,
        task_id=normalized_task_id,
        role=cast(Literal["all", "worker", "reviewer"], normalized_role),
    )
    summary = _summarize_dispatch_phase_metrics(rows)
    subphase_summary = _summarize_dispatch_subphase_metrics(rows)
    print("Dispatch phase metrics report")
    print(f"Feed file: {feed_path}")
    print(f"Filters: task_id={normalized_task_id or '<all>'} role={normalized_role}")
    print(f"Matched dispatch_phase_metrics events: {len(rows)}")
    print()
    table_rows = [
        [
            metric_name,
            str(cast(int, summary[metric_name]["count"])),
            str(cast(int, summary[metric_name]["missing"])),
            _format_metric_ms(cast(float | None, summary[metric_name]["avg"])),
            _format_metric_ms(cast(float | None, summary[metric_name]["p50"])),
            _format_metric_ms(cast(float | None, summary[metric_name]["p95"])),
        ]
        for metric_name in _DISPATCH_PHASE_METRIC_NAMES
    ]
    print(_render_table(["metric", "count", "missing", "avg_ms", "p50_ms", "p95_ms"], table_rows))
    print()
    print("Work subphase breakdown (within work_to_artifact)")
    subphase_rows = [
        [
            metric_name,
            str(cast(int, subphase_summary[metric_name]["count"])),
            str(cast(int, subphase_summary[metric_name]["missing"])),
            _format_metric_ms(cast(float | None, subphase_summary[metric_name]["avg"])),
            _format_metric_ms(cast(float | None, subphase_summary[metric_name]["p50"])),
            _format_metric_ms(cast(float | None, subphase_summary[metric_name]["p95"])),
        ]
        for metric_name in _DISPATCH_SUBPHASE_METRIC_NAMES
    ]
    print(_render_table(["metric", "count", "missing", "avg_ms", "p50_ms", "p95_ms"], subphase_rows))
    if not rows:
        print()
        print("No matching dispatch_phase_metrics events.")


# ── main run loop ───────────────────────────────────────────────────
def _load_task_card(task_path: str) -> tuple[Path, TaskCard, str]:
    try:
        return _load_task_card_or_raise(task_path)
    except ConfigError as e:
        print(f"Error: config error: {e}", file=sys.stderr)
        sys.exit(EXIT_GENERAL_ERROR)
    except LoopKitError:
        sys.exit(EXIT_GENERAL_ERROR)


def _sync_task_card_to_bus(task_path: str, round_num: int = 1, paths: LoopPaths | None = None) -> tuple[TaskCard, str]:
    resolved_paths = _resolve_paths(paths)
    tp, task_card, task_id = _load_task_card(task_path)
    if _normalized_abs(tp) != _normalized_abs(resolved_paths.task_card):
        _archive_bus_file(resolved_paths.task_card, task_id, round_num, "task_card")
        shutil.copy2(tp, resolved_paths.task_card)
    return task_card, task_id


def _single_round_subprocess_cmd(
    *,
    config: RunConfig,
    round_num: int,
    paths: LoopPaths | None = None,
) -> list[str]:
    resolved_paths = _resolve_paths(paths)
    cmd = [
        sys.executable,
        "-m",
        "loop_kit",
        "run",
        "--single-round",
        "--round",
        str(round_num),
        "--loop-dir",
        _display_path(resolved_paths.dir),
        "--task",
        str(resolved_paths.task_card),
        "--timeout",
        str(config.timeout),
        "--heartbeat-ttl",
        str(config.heartbeat_ttl),
        "--dispatch-backend",
        config.dispatch_backend,
        "--worker-backend",
        config.worker_backend,
        "--reviewer-backend",
        config.reviewer_backend,
        "--dispatch-timeout",
        str(config.dispatch_timeout),
        "--dispatch-retries",
        str(config.dispatch_retries),
        "--dispatch-retry-base-sec",
        str(config.dispatch_retry_base_sec),
        "--max-session-rounds",
        str(config.max_session_rounds),
        "--max-parallel-workers",
        str(config.max_parallel_workers),
        "--artifact-timeout",
        str(config.artifact_timeout),
    ]
    if config.cwd:
        cmd.extend(["--cwd", str(config.cwd)])
    if config.require_heartbeat:
        cmd.append("--require-heartbeat")
    if config.auto_dispatch:
        cmd.append("--auto-dispatch")
    if config.allow_dirty:
        cmd.append("--allow-dirty")
    if config.aggressive_parallelism:
        cmd.append("--aggressive-parallelism")
    if config.worker_noop_as_error:
        cmd.append("--worker-noop-as-error")
    else:
        cmd.append("--worker-noop-as-success")
    if config.worker_noop_evidence_gating:
        cmd.append("--worker-noop-evidence-gating")
    else:
        cmd.append("--worker-noop-no-evidence-gating")
    if config.verbose:
        cmd.append("--verbose")
    if config.outcome_file:
        cmd.append("--outcome-file")
        cmd.append(str(config.outcome_file))
    return cmd


def _print_round_header(round_num: int, role: str, paths: LoopPaths | None = None) -> None:
    resolved_paths = _resolve_paths(paths)
    title = role.capitalize()
    print(f"\n{'=' * 60}")
    print(f"  ROUND {round_num}  —  Awaiting {title}")
    print(f"{'=' * 60}")
    if role == "worker":
        print(f"  Task card: {resolved_paths.task_card}")
        if round_num == 1:
            print("  Send task_card.json to Worker.")
        else:
            print("  Send fix_list.json to Worker.")
    elif role == "reviewer":
        print(f"  Review request: {resolved_paths.review_request}")


class SessionManager:
    def __init__(self, *, role: str) -> None:
        self.role = role

    @staticmethod
    def normalize_session_id(sid: str | None) -> str | None:
        if not isinstance(sid, str):
            return None
        normalized = sid.strip()
        return normalized or None

    @staticmethod
    def _normalize_backend(backend: str) -> str:
        return backend.strip().lower()

    @staticmethod
    def normalize_sessions_map(value: object) -> dict[str, dict[str, str | int]]:
        normalized: dict[str, dict[str, str | int]] = {}
        if not isinstance(value, dict):
            return normalized
        for role in _SESSION_ROLES:
            raw_entry = value.get(role)
            if not isinstance(raw_entry, dict):
                continue
            session_id = SessionManager.normalize_session_id(raw_entry.get("session_id"))
            backend_raw = raw_entry.get("backend")
            if session_id is None:
                continue
            if not isinstance(backend_raw, str) or not backend_raw.strip():
                continue
            entry: dict[str, str | int] = {
                "session_id": session_id,
                "backend": SessionManager._normalize_backend(backend_raw),
            }
            started_round_raw = raw_entry.get("started_round")
            if isinstance(started_round_raw, int) and started_round_raw >= 1:
                entry["started_round"] = started_round_raw
            normalized[role] = entry
        return normalized

    def _normalized_sessions(self, state: dict) -> dict[str, dict[str, str | int]]:
        sessions = SessionManager.normalize_sessions_map(state.get("sessions"))
        state["sessions"] = sessions
        return sessions

    def _entry_for_backend(self, state: dict, backend: str) -> dict[str, str | int] | None:
        sessions = self._normalized_sessions(state)
        entry = sessions.get(self.role)
        if not isinstance(entry, dict):
            return None
        if entry.get("backend") != SessionManager._normalize_backend(backend):
            return None
        session_id = SessionManager.normalize_session_id(entry.get("session_id"))
        if session_id is None:
            return None
        return entry

    def get_session(self, state: dict, backend: str) -> str | None:
        entry = self._entry_for_backend(state, backend)
        if not isinstance(entry, dict):
            return None
        return SessionManager.normalize_session_id(entry.get("session_id"))

    def build_resume_context(self, state: dict, backend: str) -> str | None:
        return self.get_session(state, backend)

    def store_session(
        self,
        state: dict,
        backend: str,
        session_id: str,
        *,
        round_num: int = 1,
    ) -> bool:
        normalized_session_id = SessionManager.normalize_session_id(session_id)
        if normalized_session_id is None:
            return False
        sessions = self._normalized_sessions(state)
        existing = sessions.get(self.role)
        started_round = round_num
        if isinstance(existing, dict):
            existing_session_id = SessionManager.normalize_session_id(existing.get("session_id"))
            if existing_session_id == normalized_session_id:
                existing_started_round = _session_started_round(existing)
                if existing_started_round is not None:
                    started_round = existing_started_round
        next_entry: dict[str, str | int] = {
            "session_id": normalized_session_id,
            "backend": SessionManager._normalize_backend(backend),
            "started_round": started_round,
        }
        if sessions.get(self.role) == next_entry:
            state["sessions"] = sessions
            return False
        sessions[self.role] = next_entry
        state["sessions"] = sessions
        return True

    def invalidate_session(self, state: dict, backend: str) -> bool:
        sessions = self._normalized_sessions(state)
        entry = sessions.get(self.role)
        if not isinstance(entry, dict):
            return False
        if entry.get("backend") != SessionManager._normalize_backend(backend):
            return False
        sessions.pop(self.role, None)
        state["sessions"] = sessions
        return True


def _session_manager(role: str) -> SessionManager:
    return SessionManager(role=role)


def _normalize_sessions_map(value: object) -> dict[str, dict[str, str | int]]:
    return SessionManager.normalize_sessions_map(value)


def _clear_sessions(state: dict) -> bool:
    normalized = _normalize_sessions_map(state.get("sessions"))
    had_meaningful_data = bool(normalized) or (state.get("sessions") is not None and state.get("sessions") != {})
    state["sessions"] = {}
    return had_meaningful_data


def _session_resume_id(state: dict, *, role: str, backend: str) -> str | None:
    return _session_manager(role).build_resume_context(state, backend)


def _session_entry(state: dict, *, role: str, backend: str) -> dict[str, str | int] | None:
    return _session_manager(role)._entry_for_backend(state, backend)


def _session_started_round(entry: dict[str, str | int]) -> int | None:
    started_round_raw = entry.get("started_round")
    if isinstance(started_round_raw, int) and started_round_raw >= 1:
        return started_round_raw
    return None


def _session_contract_invalidation_reason(
    state: dict,
    *,
    task_id: str,
    round_num: int,
    task_cwd: str | None = None,
) -> str | None:
    state_task_id = state.get("task_id")
    if isinstance(state_task_id, str) and state_task_id and state_task_id != task_id:
        return f"task_id changed (state={state_task_id!r}, current={task_id!r})"

    state_round = state.get("round")
    if round_num == 1:
        if not isinstance(state_round, int) or state_round != 1:
            return f"round reset to 1 (state_round={state_round!r})"
        state_round = 1
    if isinstance(state_round, int) and state_round >= 1 and state_round != round_num:
        return f"round changed unexpectedly (state={state_round}, current={round_num})"

    expected_run_id = _current_feed_run_id()
    state_run_id = _normalize_run_id(state.get("run_id"))
    if expected_run_id is not None and state_run_id is not None and state_run_id != expected_run_id:
        return f"run_id changed (state={state_run_id!r}, current={expected_run_id!r})"

    state_base_sha_raw = state.get("base_sha")
    if not isinstance(state_base_sha_raw, str) or not state_base_sha_raw.strip():
        return f"missing base_sha in state contract (base_sha={state_base_sha_raw!r})"
    state_base_sha = state_base_sha_raw.strip()

    state_head_sha: str | None = None
    state_head_sha_raw = state.get("head_sha")
    if isinstance(state_head_sha_raw, str) and state_head_sha_raw.strip():
        state_head_sha = state_head_sha_raw.strip()
    expected_head = state_head_sha if state_head_sha is not None else state_base_sha

    try:
        if task_cwd:
            current_head = _git_at(Path(task_cwd), "rev-parse", "HEAD")
        else:
            current_head = _current_sha()
    except RuntimeError as e:
        return f"unable to compare git contract to current HEAD: {e}"

    if current_head == expected_head:
        return None

    drift_kind = "diverged_or_rewritten"
    ancestry_error: str | None = None
    try:
        if task_cwd:
            expected_ancestor = _git_is_ancestor(expected_head, current_head, cwd=task_cwd)
            current_ancestor = _git_is_ancestor(current_head, expected_head, cwd=task_cwd)
        else:
            expected_ancestor = _git_is_ancestor(expected_head, current_head)
            current_ancestor = _git_is_ancestor(current_head, expected_head)
        if expected_ancestor and not current_ancestor:
            drift_kind = "advanced_outside_contract"
        elif current_ancestor and not expected_ancestor:
            drift_kind = "rewound_or_rewritten"
    except RuntimeError as e:
        ancestry_error = str(e)

    detail = (
        f"git contract drift ({drift_kind}): "
        f"base_sha={state_base_sha} expected_head={expected_head} current_head={current_head}"
    )
    if ancestry_error is not None:
        detail += f" ancestry_check_error={ancestry_error}"
    return detail


@dataclass(frozen=True, slots=True)
class _SessionResumePolicyResult:
    resume_session_id: str | None
    candidate_session_id: str | None
    resume_status: str
    session_started_round: int | None
    state_updated: bool


def _resolve_session_resume_policy(
    state: dict,
    *,
    role: str,
    backend: str,
    task_id: str,
    round_num: int,
    max_session_rounds: int,
    task_cwd: str | None = None,
) -> _SessionResumePolicyResult:
    state["sessions"] = _normalize_sessions_map(state.get("sessions"))
    sessions = cast(dict[str, dict[str, str | int]], state.get("sessions"))
    state_updated = False
    if sessions:
        invalidation_reason = _session_contract_invalidation_reason(
            state, task_id=task_id, round_num=round_num, task_cwd=task_cwd,
        )
        if invalidation_reason is not None:
            _log(f"Clearing dispatch sessions: {invalidation_reason}")
            if _clear_sessions(state):
                state_updated = True
    session_manager = _session_manager(role)
    resume_session_id = session_manager.build_resume_context(state, backend)
    candidate_session_id = resume_session_id
    resume_status = "resume_miss"
    session_started_round: int | None = None
    if resume_session_id:
        entry = _session_entry(state, role=role, backend=backend)
        if isinstance(entry, dict):
            session_started_round = _session_started_round(entry)
        if max_session_rounds > 0:
            if session_started_round is None:
                resume_status = "resume_rotated_missing_started_round"
                _log(
                    f"{role} session rotation triggered: missing/invalid started_round, "
                    f"round={round_num}, max_session_rounds={max_session_rounds}"
                )
                if session_manager.invalidate_session(state, backend):
                    state_updated = True
                resume_session_id = None
            elif round_num - session_started_round >= max_session_rounds:
                resume_status = "resume_rotated"
                _log(
                    f"{role} session rotation triggered: started_round={session_started_round}, "
                    f"round={round_num}, max_session_rounds={max_session_rounds}"
                )
                if session_manager.invalidate_session(state, backend):
                    state_updated = True
                resume_session_id = None
            else:
                resume_status = "resume_hit"
        else:
            resume_status = "resume_hit"
    return _SessionResumePolicyResult(
        resume_session_id=resume_session_id,
        candidate_session_id=candidate_session_id,
        resume_status=resume_status,
        session_started_round=session_started_round,
        state_updated=state_updated,
    )


def _store_session(state: dict, *, role: str, backend: str, session_id: str | None, round_num: int) -> bool:
    normalized_session_id = SessionManager.normalize_session_id(session_id)
    if normalized_session_id is None:
        return False
    return _session_manager(role).store_session(
        state,
        backend,
        normalized_session_id,
        round_num=round_num,
    )


def _auto_dispatch_role(
    role: str,
    prompt: str,
    config: RunConfig,
    task_id: str,
    round_num: int,
    artifact_path: Path,
    run_id: str | None = None,
    state: dict | None = None,
    lane_id: str | None = None,
    task_mode: str | None = None,
    paths: LoopPaths | None = None,
) -> dict | None:
    if not config.auto_dispatch:
        return None
    backend = (config.worker_backend if role == "worker" else config.reviewer_backend).strip().lower()
    normalized_lane_id = (
        lane_id.strip()
        if isinstance(lane_id, str) and lane_id.strip()
        else (_SERIAL_LANE_ID if role == "worker" else None)
    )
    current_state = state if isinstance(state, dict) else _load_state(paths=paths)
    session_policy = _resolve_session_resume_policy(
        current_state,
        role=role,
        backend=backend,
        task_id=task_id,
        round_num=round_num,
        max_session_rounds=config.max_session_rounds,
        task_cwd=config.cwd,
    )
    if session_policy.state_updated:
        _save_state(current_state)
    session_manager = _session_manager(role)
    resume_session_id = session_policy.resume_session_id
    candidate_session_id = session_policy.candidate_session_id
    resume_status = session_policy.resume_status
    session_started_round = session_policy.session_started_round
    _feed_event(
        FEED_DISPATCH_RESUME,
        data=_feed_data(
            task_id=task_id,
            round_num=round_num,
            role=role,
            lane_id=normalized_lane_id,
            backend=backend,
            status=resume_status,
            session_id=candidate_session_id,
            session_started_round=session_started_round,
            max_session_rounds=config.max_session_rounds,
        ),
    )
    dispatch_session_id: str | None = None
    dispatch_started_at = time.monotonic()
    dispatch_metrics: dict[str, object] = {}

    def _dispatch_call() -> None:
        nonlocal dispatch_session_id
        dispatch_session_id = _run_auto_dispatch(
            role=role,
            backend=backend,
            prompt=prompt,
            timeout_sec=config.dispatch_timeout,
            verbose=config.verbose,
            dispatch_retries=config.dispatch_retries,
            dispatch_retry_base_sec=config.dispatch_retry_base_sec,
            heartbeat_enabled=config.require_heartbeat,
            heartbeat_ttl_sec=config.heartbeat_ttl,
            task_id=task_id,
            round_num=round_num,
            lane_id=normalized_lane_id,
            resume_session_id=resume_session_id,
            dispatch_started_at=dispatch_started_at,
            session_deadline_at=_session_deadline_from_state(current_state),
            telemetry=dispatch_metrics,
            task_mode=task_mode,
            paths=paths,
        )

    try:
        dispatch_artifact_kwargs: dict[str, object] = {
            "role": role,
            "dispatch_call": _dispatch_call,
            "artifact_path": artifact_path,
            "task_id": task_id,
            "round_num": round_num,
            "timeout_sec": config.artifact_timeout,
            "synthesize_on_missing": role == "worker",
            "synthesize_cwd": None,
        }
        if run_id is not None:
            dispatch_artifact_kwargs["run_id"] = run_id
        artifact = _dispatch_with_artifact_fallback(
            **dispatch_artifact_kwargs,
        )
        artifact_written_latency_ms = max(0, int((time.monotonic() - dispatch_started_at) * 1000))
        runtime_feed_fields: dict[str, object] = {}
        if role == "worker" and isinstance(artifact, dict):
            work_artifact = cast(WorkReport, artifact)
            _enrich_work_report_runtime_fields(
                work_artifact,
                backend=backend,
                duration_ms=artifact_written_latency_ms,
                lane_id=normalized_lane_id,
                status="completed",
            )
            for field_name in ("input_tokens", "output_tokens", "total_tokens", "cost_cents"):
                field_value = work_artifact.get(field_name)
                if isinstance(field_value, int) and field_value >= 0:
                    runtime_feed_fields[field_name] = field_value
        _feed_event(
            FEED_DISPATCH_ARTIFACT_WRITTEN,
            data=_feed_data(
                task_id=task_id,
                round_num=round_num,
                role=role,
                lane_id=normalized_lane_id,
                backend=backend,
                artifact_path=artifact_path.name,
                latency_ms=artifact_written_latency_ms,
                duration_ms=artifact_written_latency_ms,
                status="written",
                **runtime_feed_fields,
            ),
        )
        first_stdout_ms = dispatch_metrics.get("first_stdout_ms")
        startup_ms = first_stdout_ms if isinstance(first_stdout_ms, int) else None
        first_work_action_ms = dispatch_metrics.get("first_work_action_ms")
        work_ms = first_work_action_ms if isinstance(first_work_action_ms, int) else None
        subphase_metrics = _dispatch_subphase_metrics_from_telemetry(
            dispatch_metrics,
            artifact_written_latency_ms=artifact_written_latency_ms,
        )
        _feed_event(
            FEED_DISPATCH_PHASE_METRICS,
            data=_feed_data(
                task_id=task_id,
                round_num=round_num,
                role=role,
                lane_id=normalized_lane_id,
                backend=backend,
                session_id=SessionManager.normalize_session_id(dispatch_session_id),
                startup_ms=startup_ms,
                context_to_work_ms=_segment_ms(startup_ms, work_ms),
                work_to_artifact_ms=_segment_ms(work_ms, artifact_written_latency_ms),
                total_ms=artifact_written_latency_ms,
                duration_ms=artifact_written_latency_ms,
                **runtime_feed_fields,
                **subphase_metrics,
            ),
        )
    except PermanentDispatchError:
        if _clear_sessions(current_state):
            _save_state(current_state)
        raise

    normalized_dispatch_session_id = SessionManager.normalize_session_id(dispatch_session_id)
    if normalized_dispatch_session_id is not None and session_manager.store_session(
        current_state,
        backend,
        normalized_dispatch_session_id,
        round_num=round_num,
    ):
        _save_state(current_state)
    return artifact


def _wait_for_role_result(
    role: str,
    artifact_path: Path,
    config: RunConfig,
    task_id: str,
    round_num: int,
    run_id: str | None = None,
) -> WorkReport | ReviewReport | None:
    return _wait_for_file(
        artifact_path,
        f"{role.capitalize()} result",
        timeout_sec=config.timeout,
        expected_task_id=task_id,
        expected_round=round_num,
        expected_run_id=run_id,
        expected_role=role if config.require_heartbeat else None,
        heartbeat_ttl_sec=config.heartbeat_ttl,
        show_manual_hint=not config.auto_dispatch,
    )


def _print_blocking_issues(items: list[ReviewIssue]) -> None:
    print(f"  Blocking issues: {len(items)}")
    for issue in items:
        print(f"    - [{issue.get('severity', '?')}] {issue.get('file', '')}: {issue.get('reason', '')}")


def _issue_to_pitfall_line(issue: ReviewIssue) -> str | None:
    severity = str(issue.get("severity", "?")).strip() or "?"
    file_path = str(issue.get("file", "")).strip()
    reason = str(issue.get("reason", "")).strip()
    if not reason and not file_path:
        return None
    if file_path:
        return f"[{severity}] {file_path}: {reason}".strip()
    return f"[{severity}] {reason}".strip()


def _append_pitfalls(lines: list[str], paths: LoopPaths | None = None) -> int:
    if not lines:
        return 0
    resolved_paths = _resolve_paths(paths)
    existing = _read_markdown_knowledge_lines(resolved_paths.pitfalls)
    seen = set(existing)
    to_append: list[str] = []
    for line in lines:
        normalized = line.strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        to_append.append(normalized)
    if not to_append:
        return 0

    current = _read_text_optional(resolved_paths.pitfalls) or ""
    merged_lines = current.splitlines() + [f"- {line}" for line in to_append]
    non_pitfall_lines = [line for line in merged_lines if not line.startswith("- ")]
    pitfall_lines = [line for line in merged_lines if line.startswith("- ")]
    if _KNOWLEDGE_MAX_PITFALL_LINES <= 0:
        pitfall_lines = []
    elif len(pitfall_lines) > _KNOWLEDGE_MAX_PITFALL_LINES:
        pitfall_lines = pitfall_lines[-_KNOWLEDGE_MAX_PITFALL_LINES:]
    current = "\n".join(non_pitfall_lines + pitfall_lines)
    if current:
        current += "\n"
    _atomic_write_text(resolved_paths.pitfalls, current)
    return len(to_append)


@contextlib.contextmanager
def _knowledge_write_lock(paths: LoopPaths | None = None):
    lock_path = _resolve_paths(paths).knowledge_lock
    lock = _LoopLock(lock_path)
    deadline = time.monotonic() + max(0.0, _KNOWLEDGE_WRITE_LOCK_TIMEOUT_SEC)
    while True:
        try:
            lock.acquire()
            break
        except RuntimeError as e:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"knowledge context lock is unavailable ({lock_path})") from e
            time.sleep(max(0.01, _KNOWLEDGE_WRITE_LOCK_RETRY_SEC))
    try:
        yield
    finally:
        lock.release()


def _update_knowledge_on_approval(
    task_id: str,
    round_num: int,
    *,
    run_id: str | None = None,
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    sources: list[ReviewReport] = []
    effective_run_id = _normalize_run_id(run_id)

    current_review_data = _read_json_if_exists(resolved_paths.review_report)
    if (
        isinstance(current_review_data, dict)
        and current_review_data.get("task_id") == task_id
        and current_review_data.get("round") == round_num
        and (effective_run_id is None or current_review_data.get("run_id") == effective_run_id)
    ):
        current_review = cast(ReviewReport, current_review_data)
        sources.append(current_review)

    archived_review_path = _task_archive_dir(task_id) / f"r{round_num}_review_report.json"
    archived_review_data = _read_json_if_exists(archived_review_path)
    if (
        isinstance(archived_review_data, dict)
        and archived_review_data.get("task_id") == task_id
        and (effective_run_id is None or archived_review_data.get("run_id") == effective_run_id)
    ):
        archived_review = cast(ReviewReport, archived_review_data)
        sources.append(archived_review)

    blocking_issues: list[ReviewIssue] = []
    for review in sources:
        raw_blocking = review.get("blocking_issues", [])
        items = [item for item in raw_blocking if isinstance(item, dict)] if isinstance(raw_blocking, list) else []
        if items:
            blocking_issues = cast(list[ReviewIssue], items)
            break
    if not blocking_issues:
        return

    with _knowledge_write_lock(paths=resolved_paths):
        pitfall_lines = [line for issue in blocking_issues if (line := _issue_to_pitfall_line(issue))]
        appended_pitfalls = _append_pitfalls(pitfall_lines, paths=resolved_paths)

        existing_patterns, _ = _load_patterns_with_governance(persist=False, paths=resolved_paths)
        now_iso = _to_utc_iso8601(datetime.now(UTC))
        appended_patterns = 0
        for issue in blocking_issues:
            pattern_text = str(issue.get("reason", "")).strip()
            if not pattern_text:
                continue
            category = str(issue.get("category", "review_blocking_issue")).strip() or "review_blocking_issue"
            confidence = _coerce_confidence(issue.get("confidence"), default=1.0)
            existing_patterns.append(
                {
                    "pattern": pattern_text,
                    "category": category,
                    "confidence": confidence,
                    "last_verified": now_iso,
                }
            )
            appended_patterns += 1
        if _KNOWLEDGE_MAX_PATTERNS <= 0:
            existing_patterns = []
        elif len(existing_patterns) > _KNOWLEDGE_MAX_PATTERNS:
            existing_patterns = existing_patterns[-_KNOWLEDGE_MAX_PATTERNS:]
        _write_patterns_jsonl(existing_patterns, paths=resolved_paths)
        refreshed_patterns, _ = _load_patterns_with_governance(persist=False, paths=resolved_paths)
        _sync_knowledge_sqlite_index(
            project_fact_entries=_load_project_facts(paths=resolved_paths),
            pitfall_entries=_load_pitfalls(paths=resolved_paths),
            pattern_entries=refreshed_patterns,
        )
    _log(
        "Knowledge updated on approval: "
        f"pitfalls+={appended_pitfalls}, patterns+={appended_patterns}, source=review_report.blocking_issues"
    )


def _enforce_dependencies_or_fail(
    *,
    state: dict,
    task_path: str,
    round_num: int,
    paths: LoopPaths | None = None,
) -> None:
    try:
        snapshot = _build_task_dependency_snapshot(task_path, paths=paths)
    except (ConfigError, ValidationError) as e:
        if not isinstance(state.get("round"), int) or cast(int, state.get("round")) < 1:
            state["round"] = round_num
        _fail_with_state(
            state,
            outcome="dependency_cycle" if "Circular task dependencies" in str(e) else "invalid_task_dependencies",
            message=str(e),
            exit_code=EXIT_VALIDATION_ERROR,
            task_path=task_path,
            paths=paths,
        )
        return
    blockers = _dependency_blocked_reasons(snapshot)
    if not blockers:
        return
    if not isinstance(state.get("round"), int) or cast(int, state.get("round")) < 1:
        state["round"] = round_num
    if not isinstance(state.get("task_id"), str) or not cast(str, state.get("task_id")).strip():
        state["task_id"] = snapshot.root_task_id
    blocker_summary = "; ".join(blockers)
    _fail_with_state(
        state,
        outcome="blocked_dependencies",
        message=f"task {snapshot.root_task_id} is blocked by unsatisfied dependencies: {blocker_summary}",
        exit_code=EXIT_VALIDATION_ERROR,
        task_path=task_path,
        paths=paths,
    )


def _run_single_round(
    *,
    config: RunConfig,
    round_num: int,
    single_round: bool,
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    task_packet_path = resolved_paths.dir / "task_packet.json"
    _ = single_round
    task_card, task_id_from_card = _sync_task_card_to_bus(config.task_path, round_num=round_num, paths=resolved_paths)
    _adapt_artifact_timeout_to_output_format(config, task_card)

    state = _load_state(paths=resolved_paths)
    archived = _reconcile_stale_run_artifacts(
        state, task_id_fallback=task_id_from_card, paths=resolved_paths
    )
    if archived:
        _log(
            f"[run] archived {len(archived)} stale run artifact(s) from previous run: "
            + ", ".join(path.name for path in archived)
        )
    run_id = _ensure_state_run_id(state)
    if round_num == 1:
        if not isinstance(state.get("task_id"), str) or not cast(str, state.get("task_id")).strip():
            state["task_id"] = task_id_from_card
        _enforce_dependencies_or_fail(
            state=state,
            task_path=config.task_path,
            round_num=round_num,
            paths=resolved_paths,
        )
    _write_task_card_status(config.task_path, TASK_STATUS_IN_PROGRESS, paths=resolved_paths)
    state_task_id = state.get("task_id")
    state_base_sha = state.get("base_sha")
    state_run_id = _normalize_run_id(state.get("run_id"))
    lane_cleanup_task_id: str | None = None
    lane_cleanup_ids: list[str] = []
    lane_cleanup_done = False
    preserve_lane_worktrees = _lane_preserve_worktrees_on_failure(task_card)
    # PM #3263 T3.1: task-mode observability. Card `mode` is authoritative;
    # missing key defaults to "generate" (validated upstream by
    # _validate_task_card_contract, so the value here is always a legal mode).
    task_mode = _task_mode_from_card(task_card)

    def _cleanup_lane_worktrees() -> None:
        nonlocal lane_cleanup_done
        if lane_cleanup_done or lane_cleanup_task_id is None or not lane_cleanup_ids:
            return
        if preserve_lane_worktrees:
            _log("Preserving lane worktrees for debugging after lane failure.")
            lane_cleanup_done = True
            return
        lane_cleanup_done = True
        _cleanup_lane_worktrees_for_round(
            task_id=lane_cleanup_task_id,
            round_num=round_num,
            lane_ids=lane_cleanup_ids,
            paths=resolved_paths,
        )

    def _archive_single_round_state() -> None:
        _archive_state_for_round(task_id_from_card, round_num, run_id=run_id, paths=resolved_paths)

    def _fail_single_round(
        outcome: str,
        message: str,
        exit_code: int = EXIT_VALIDATION_ERROR,
        *,
        cleanup_lane_worktrees: bool = True,
    ) -> None:
        # T-4479 AC1: a terminal failure must mean no live worker family. This
        # single chokepoint covers every `_fail_single_round` path; the round
        # subprocess may have already exited, so the family is reaped by pgid.
        _terminate_worker_subtree_on_terminal(
            context=f"single_round_failed round={round_num} outcome={outcome}",
            paths=resolved_paths,
        )
        if cleanup_lane_worktrees:
            _cleanup_lane_worktrees()
        # T-4479 AC3: compare the terminal outcome against the workspace/PM view
        # before the process exits. Runs after the worker family is gone so the
        # workspace head it reads is stable, and before archiving — a mismatch
        # in the archived state must not be able to swallow the alert.
        _reconcile_terminal_round(
            task_id=str(state.get("task_id") or ""),
            round_num=round_num,
            outcome=outcome,
            exit_code=exit_code,
            base_sha=str(state.get("base_sha") or ""),
            head_sha=str(state.get("head_sha") or ""),
            work=_read_json_if_exists(resolved_paths.work_report),
            paths=resolved_paths,
        )
        _archive_single_round_state()
        _fail_with_state(
            state,
            outcome=outcome,
            message=message,
            exit_code=exit_code,
            task_path=config.task_path,
            paths=resolved_paths,
        )

    # PM #3263 W-3: single-round fast-path self-limit. The parent loop also
    # enforces the deadline before launching each round (W-2), so a missing
    # key here simply means the watchdog is not armed — proceed unchanged.
    session_deadline_at = _session_deadline_from_state(state)
    if (
        session_deadline_at is not None
        and _session_budget_fields(
            deadline_at=session_deadline_at,
            budget_sec=float(config.session_timeout_sec or 0),
        )["session_timed_out"]
    ):
        _fail_single_round(
            outcome="session_timeout",
            message="session wallclock budget exhausted before single-round start",
            exit_code=EXIT_TIMEOUT,
            cleanup_lane_worktrees=False,
        )
        return

    if not state_task_id or not state_base_sha:
        if round_num != 1:
            _fail_single_round(
                outcome="state_contract_missing",
                message=(
                    "single-round requires existing state contract for round>1: "
                    f"task_id={state_task_id!r} base_sha={state_base_sha!r}"
                ),
                exit_code=EXIT_VALIDATION_ERROR,
            )
            return
        state_task_id = task_id_from_card
        state_base_sha = _current_sha()
        state_run_id = _new_run_id()
        run_id = state_run_id
        _apply_state_transition(
            state,
            trigger=STATE_TRIGGER_BOOTSTRAP,
            paths=resolved_paths,
            round_num=1,
            updates={
                "task_id": state_task_id,
                "base_sha": state_base_sha,
                "run_id": run_id,
                "started_at": _ts(),
                "round_details": [],
                "sessions": {},
            },
            archive_before_save=_archive_single_round_state,
        )
    else:
        run_id = state_run_id if state_run_id is not None else run_id
        state["run_id"] = run_id

    if state_task_id != task_id_from_card:
        _fail_single_round(
            outcome="state_task_mismatch",
            message=(
                f"task_id mismatch between state.json and task card: state={state_task_id!r} task={task_id_from_card!r}"
            ),
            exit_code=EXIT_VALIDATION_ERROR,
        )
        return

    task_id = str(state_task_id)
    base_sha = str(state_base_sha)
    run_id = _normalize_run_id(run_id) or _new_run_id()
    state["run_id"] = run_id
    lane_stages = _task_lane_execution_stages(task_card, source=resolved_paths.task_card)
    _set_feed_task_id(task_id)
    _set_feed_round(round_num)
    _set_feed_run_id(run_id)

    _log(f"Loaded task card: {task_id}")
    _log(f"Goal: {task_card.get('goal', '<no goal>')}")
    _log(f"Single-round state contract: task_id={task_id} base_sha={base_sha} run_id={run_id}")
    _emit_lane_execution_plan(
        task_id=task_id,
        round_num=round_num,
        lane_stages=lane_stages,
        paths=resolved_paths,
    )
    task_lanes_raw = task_card.get("lanes")
    task_lanes = cast(list[TaskLane], task_lanes_raw) if isinstance(task_lanes_raw, list) else []
    lane_worktrees: list[LaneWorktreeHandle] = []
    if task_lanes:
        try:
            lane_worktrees = _prepare_lane_worktrees(
                task_id=task_id,
                round_num=round_num,
                base_sha=base_sha,
                lanes=task_lanes,
                paths=resolved_paths,
            )
        except (RuntimeError, ValidationError) as e:
            _fail_single_round(
                outcome="lane_worktree_setup_failed",
                message=f"Failed to prepare lane worktrees: {e}",
                exit_code=EXIT_VALIDATION_ERROR,
            )
            return
    lane_cleanup_task_id = task_id
    lane_cleanup_ids = [handle.lane_id for handle in lane_worktrees]
    lane_cleanup_done = False

    if not isinstance(state.get("round_details"), list):
        state["round_details"] = []
    round_details = cast(list[dict], state.get("round_details", []))
    state_head_sha = str(state.get("head_sha", "")).strip()
    sessions = _normalize_sessions_map(state.get("sessions"))
    if round_num == 1:
        sessions = {}
    prepare_updates: dict[str, object] = {
        "started_at": _ts(),
        "run_id": run_id,
        "sessions": sessions,
        "round_details": round_details,
    }
    # Snapshot before any worker dispatch, persisted with the round state. An
    # attempted snapshot that fails is a loud setup error, unlike legacy absence.
    try:
        if (ROOT / ".git").exists():
            prepare_updates["scope_workspace_baseline"] = _scope_workspace_snapshot(ROOT, resolved_paths)
        else:
            prepare_updates["scope_workspace_baseline"] = None
            warning = "scope workspace baseline absent: ROOT is not a git repository"
            prepare_updates["scope_workspace_warning"] = warning
            _log(warning)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        _fail_single_round(
            outcome="scope_baseline_failure",
            message=f"Cannot record pre-dispatch scope baseline: {exc}",
            exit_code=EXIT_VALIDATION_ERROR,
        )
        return
    if state_head_sha:
        prepare_updates["head_sha"] = state_head_sha
    _apply_state_transition(
        state,
        trigger=STATE_TRIGGER_PREPARE_ROUND,
        paths=resolved_paths,
        round_num=round_num,
        updates=prepare_updates,
        archive_before_save=_archive_single_round_state,
    )
    lane_state = _initialize_lane_state(task_lanes, paths=resolved_paths)
    if lane_state:
        _save_lane_state_snapshot(state, lane_state, paths=resolved_paths)
    _feed_event(
        FEED_ROUND_START,
        data=_feed_data(
            task_id=task_id,
            round_num=round_num,
            role="orchestrator",
            mode="single_round",
        ),
    )

    task_packet: TaskPacket = _build_task_packet(task_card, round_num, paths=resolved_paths)
    task_packet_path.write_text(
        json.dumps(task_packet, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    worker_prompt = _worker_prompt(task_id, round_num, run_id=run_id, paths=resolved_paths)
    _prepare_bus_file(resolved_paths.work_report, task_id, round_num, "work_report", run_id=run_id)
    _prepare_bus_file(resolved_paths.review_report, task_id, round_num, "review_report", run_id=run_id)

    _print_round_header(round_num, "worker", paths=resolved_paths)

    resolve_git_refs = _is_git_repo_root(ROOT)
    work: WorkReport | None = None
    lane_dispatch_enabled = bool(task_lanes) and config.auto_dispatch and config.max_parallel_workers > 1
    if lane_dispatch_enabled:
        if resolve_git_refs:
            try:
                resolved_base_sha = _resolve_commit_oid(base_sha)
            except (RuntimeError, ValidationError) as e:
                _fail_single_round(
                    outcome="validation_failure",
                    message=f"Failed to resolve base ref to immutable commit for round {round_num}: {e}",
                    exit_code=EXIT_VALIDATION_ERROR,
                )
                return
            if resolved_base_sha != base_sha:
                _log(f"Resolved base ref to commit OID for deterministic compare: {base_sha} -> {resolved_base_sha}")
                base_sha = resolved_base_sha
        lane_by_id = {str(lane["lane_id"]): lane for lane in task_lanes}
        lane_handle_by_id = {handle.lane_id: handle for handle in lane_worktrees}
        lane_reports: dict[str, WorkReport] = {}
        lane_reviews: dict[str, ReviewReport] = {}
        lane_execution_order: list[str] = []
        lane_failures: list[str] = []
        lane_review_parallel_enabled = bool(task_card.get("lane_review_parallel"))
        lane_merge_conflict_policy = _lane_merge_conflict_policy(task_card)
        lane_report_root = _lane_reports_dir(paths=resolved_paths)
        lane_report_root.mkdir(parents=True, exist_ok=True)

        def _dispatch_lane(lane: TaskLane, handle: LaneWorktreeHandle) -> WorkReport:
            lane_id = str(lane["lane_id"])
            _prepare_lane_loop_inputs(
                handle=handle,
                source_task_card=resolved_paths.task_card,
                source_fix_list=resolved_paths.fix_list,
                round_num=round_num,
            )
            lane_local_report = _lane_local_work_report_path(handle)
            lane_prompt = _build_lane_worker_prompt(
                base_prompt=worker_prompt,
                lane=lane,
                lane_report_path=lane_local_report,
            )
            lane_backend = _lane_backend_for_dispatch(lane, config)
            dispatch_role = _lane_dispatch_role_name(lane_id)
            dispatch_started_at = time.monotonic()
            dispatch_metrics: dict[str, object] = {}
            dispatch_session_id: str | None = None

            def _dispatch_call() -> None:
                nonlocal dispatch_session_id
                dispatch_session_id = _run_auto_dispatch(
                    role=dispatch_role,
                    backend=lane_backend,
                    prompt=lane_prompt,
                    timeout_sec=config.dispatch_timeout,
                    verbose=config.verbose,
                    dispatch_retries=config.dispatch_retries,
                    dispatch_retry_base_sec=config.dispatch_retry_base_sec,
                    heartbeat_enabled=config.require_heartbeat,
                    heartbeat_ttl_sec=config.heartbeat_ttl,
                    task_id=task_id,
                    round_num=round_num,
                    lane_id=lane_id,
                    dispatch_started_at=dispatch_started_at,
                    session_deadline_at=session_deadline_at,
                    telemetry=dispatch_metrics,
                    cwd=handle.path,
                    task_mode=task_mode,
                    paths=resolved_paths,
                )

            artifact = _dispatch_with_artifact_fallback(
                role=dispatch_role,
                dispatch_call=_dispatch_call,
                artifact_path=lane_local_report,
                task_id=task_id,
                round_num=round_num,
                timeout_sec=config.artifact_timeout,
                run_id=run_id,
                synthesize_on_missing=True,
                synthesize_cwd=handle.path,
            )
            lane_work = cast(WorkReport, artifact)
            # PM #3369: outer-commit fallback (path A). A sandboxed worker (dsh)
            # may write files and run tests but be unable to git-commit (sandbox
            # denies writes to the shared .git object store). The unsandboxed
            # outer orchestrator commits the lane's in-scope dirty files here,
            # per-lane and BEFORE the merge — the merged report carries no
            # lane_id, so the per-lane owner whitelist is only reachable now.
            fallback_head = _lane_outer_commit_fallback(
                lane_work,
                lane,
                handle,
                base_sha=base_sha,
                task_id=task_id,
                round_num=round_num,
                paths=resolved_paths,
            )
            if fallback_head is not None:
                lane_work["head_sha"] = fallback_head
                _atomic_write_json(lane_local_report, lane_work)
                _log(f"Lane {lane_id}: outer commit fallback committed worker changes -> {fallback_head[:8]}")
            artifact_written_latency_ms = max(0, int((time.monotonic() - dispatch_started_at) * 1000))
            _enrich_work_report_runtime_fields(
                lane_work,
                backend=lane_backend,
                duration_ms=artifact_written_latency_ms,
                lane_id=lane_id,
                status="completed",
            )
            runtime_feed_fields: dict[str, object] = {}
            for field_name in ("input_tokens", "output_tokens", "total_tokens", "cost_cents"):
                field_value = lane_work.get(field_name)
                if isinstance(field_value, int) and field_value >= 0:
                    runtime_feed_fields[field_name] = field_value
            _feed_event(
                FEED_DISPATCH_ARTIFACT_WRITTEN,
                data=_feed_data(
                    task_id=task_id,
                    round_num=round_num,
                    role=dispatch_role,
                    lane_id=lane_id,
                    backend=lane_backend,
                    artifact_path=lane_local_report.name,
                    latency_ms=artifact_written_latency_ms,
                    duration_ms=artifact_written_latency_ms,
                    status="written",
                    **runtime_feed_fields,
                ),
                paths=resolved_paths,
            )
            first_stdout_ms = dispatch_metrics.get("first_stdout_ms")
            startup_ms = first_stdout_ms if isinstance(first_stdout_ms, int) else None
            first_work_action_ms = dispatch_metrics.get("first_work_action_ms")
            work_ms = first_work_action_ms if isinstance(first_work_action_ms, int) else None
            subphase_metrics = _dispatch_subphase_metrics_from_telemetry(
                dispatch_metrics,
                artifact_written_latency_ms=artifact_written_latency_ms,
            )
            _feed_event(
                FEED_DISPATCH_PHASE_METRICS,
                data=_feed_data(
                    task_id=task_id,
                    round_num=round_num,
                    role=dispatch_role,
                    lane_id=lane_id,
                    backend=lane_backend,
                    session_id=SessionManager.normalize_session_id(dispatch_session_id),
                    startup_ms=startup_ms,
                    context_to_work_ms=_segment_ms(startup_ms, work_ms),
                    work_to_artifact_ms=_segment_ms(work_ms, artifact_written_latency_ms),
                    total_ms=artifact_written_latency_ms,
                    duration_ms=artifact_written_latency_ms,
                    **runtime_feed_fields,
                    **subphase_metrics,
                ),
                paths=resolved_paths,
            )
            lane_error = _validate_report(
                lane_work,
                expected_task_id=task_id,
                expected_round=round_num,
                expected_run_id=run_id,
                schema="work_report",
            )
            if lane_error:
                raise ValidationError(f"lane '{lane_id}' produced invalid work_report: {lane_error}")
            if resolve_git_refs:
                lane_head_ref = str(lane_work["head_sha"]).strip()
                try:
                    lane_head_sha = _resolve_commit_oid(lane_head_ref)
                except (RuntimeError, ValidationError) as e:
                    raise ValidationError(
                        f"lane '{lane_id}' produced unresolvable head_sha={lane_head_ref!r}: {e}"
                    ) from e
                lane_work["head_sha"] = lane_head_sha

            lane_report_target = _lane_report_path(lane_id, paths=resolved_paths)
            lane_report_target.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(lane_report_target, lane_work)
            return lane_work

        def _dispatch_lane_review(lane_id: str, lane_work: WorkReport) -> tuple[ReviewReport, int, str]:
            lane = lane_by_id.get(lane_id)
            if lane is None:
                raise ValidationError(f"Lane review dispatch missing lane config for lane_id={lane_id!r}")
            lane_handle = lane_handle_by_id.get(lane_id)
            if lane_handle is None:
                raise ValidationError(f"Lane review dispatch missing lane worktree handle for lane_id={lane_id!r}")
            lane_head_sha = str(lane_work["head_sha"]).strip()
            if not lane_head_sha:
                raise ValidationError(f"Lane review dispatch missing lane head_sha for lane_id={lane_id!r}")
            try:
                lane_diff = _diff(base_sha, lane_head_sha)
                lane_commits = _log_oneline(base_sha, lane_head_sha)
            except RuntimeError as e:
                raise RuntimeError(f"Lane review diff generation failed for lane '{lane_id}': {e}") from e

            lane_loop_dir = _lane_local_loop_dir(lane_handle)
            lane_loop_dir.mkdir(parents=True, exist_ok=True)
            lane_review_request_path = lane_loop_dir / "review_request.json"
            lane_review_request_snapshot_path = _lane_review_request_path(lane_id, paths=resolved_paths)
            lane_review_request_snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            lane_acceptance_checks = [
                str(item).strip() for item in lane.get("acceptance_checks", []) if str(item).strip()
            ]
            lane_acceptance_criteria = [
                item for item in task_card.get("acceptance_criteria", []) if isinstance(item, str)
            ]
            lane_acceptance_criteria.extend([f"[lane:{lane_id}] {item}" for item in lane_acceptance_checks])
            lane_review_request: ReviewRequest = {
                "task_id": task_id,
                "run_id": run_id,
                "base_sha": base_sha,
                "head_sha": lane_head_sha,
                "commits": lane_commits,
                "diff": lane_diff,
                "acceptance_criteria": lane_acceptance_criteria,
                "constraints": [item for item in task_card.get("constraints", []) if isinstance(item, str)],
                "round": round_num,
                "worker_notes": str(lane_work.get("notes", "")),
                "worker_tests": cast(list[WorkReportTest], lane_work.get("tests", []))
                if isinstance(lane_work.get("tests"), list)
                else [],
            }
            lane_review_request["lane_id"] = lane_id
            lane_review_request["lane_owner_paths"] = list(cast(list[str], lane.get("owner_paths", [])))
            lane_review_request["lane_acceptance_checks"] = lane_acceptance_checks
            _atomic_write_json(lane_review_request_path, lane_review_request)
            _atomic_write_json(lane_review_request_snapshot_path, lane_review_request)

            lane_review_report_path = lane_loop_dir / "review_report.json"
            lane_review_report_path.unlink(missing_ok=True)
            lane_review_report_snapshot_path = _lane_review_report_path(lane_id, paths=resolved_paths)
            lane_review_report_snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            lane_review_report_snapshot_path.unlink(missing_ok=True)
            lane_review_prompt = _lane_reviewer_prompt(
                task_id=task_id,
                round_num=round_num,
                run_id=run_id,
                lane_id=lane_id,
                lane_cwd=lane_handle.path,
                lane_review_request_path=Path(".loop/review_request.json"),
                lane_review_report_path=Path(".loop/review_report.json"),
                paths=resolved_paths,
            )
            lane_reviewer_backend = config.reviewer_backend.strip().lower()
            dispatch_role = _lane_reviewer_dispatch_role_name(lane_id)
            dispatch_started_at = time.monotonic()
            dispatch_metrics: dict[str, object] = {}
            dispatch_session_id: str | None = None

            def _dispatch_call() -> None:
                nonlocal dispatch_session_id
                dispatch_session_id = _run_auto_dispatch(
                    role=dispatch_role,
                    backend=lane_reviewer_backend,
                    prompt=lane_review_prompt,
                    timeout_sec=config.dispatch_timeout,
                    verbose=config.verbose,
                    dispatch_retries=config.dispatch_retries,
                    dispatch_retry_base_sec=config.dispatch_retry_base_sec,
                    heartbeat_enabled=config.require_heartbeat,
                    heartbeat_ttl_sec=config.heartbeat_ttl,
                    task_id=task_id,
                    round_num=round_num,
                    lane_id=lane_id,
                    dispatch_started_at=dispatch_started_at,
                    session_deadline_at=session_deadline_at,
                    telemetry=dispatch_metrics,
                    cwd=lane_handle.path,
                    task_mode=task_mode,
                    paths=resolved_paths,
                )

            artifact = _dispatch_with_artifact_fallback(
                role=dispatch_role,
                dispatch_call=_dispatch_call,
                artifact_path=lane_review_report_path,
                task_id=task_id,
                round_num=round_num,
                timeout_sec=config.artifact_timeout,
                run_id=run_id,
            )
            lane_review = cast(ReviewReport, artifact)
            lane_review_error = _validate_report(
                lane_review,
                expected_task_id=task_id,
                expected_round=round_num,
                expected_run_id=run_id,
                schema="review_report",
            )
            if lane_review_error:
                raise ValidationError(f"lane '{lane_id}' produced invalid review_report: {lane_review_error}")

            artifact_written_latency_ms = max(0, int((time.monotonic() - dispatch_started_at) * 1000))
            _feed_event(
                FEED_DISPATCH_ARTIFACT_WRITTEN,
                data=_feed_data(
                    task_id=task_id,
                    round_num=round_num,
                    role=dispatch_role,
                    lane_id=lane_id,
                    backend=lane_reviewer_backend,
                    artifact_path=_display_path(lane_review_report_path),
                    latency_ms=artifact_written_latency_ms,
                    duration_ms=artifact_written_latency_ms,
                    status="written",
                ),
                paths=resolved_paths,
            )
            first_stdout_ms = dispatch_metrics.get("first_stdout_ms")
            startup_ms = first_stdout_ms if isinstance(first_stdout_ms, int) else None
            first_work_action_ms = dispatch_metrics.get("first_work_action_ms")
            work_ms = first_work_action_ms if isinstance(first_work_action_ms, int) else None
            subphase_metrics = _dispatch_subphase_metrics_from_telemetry(
                dispatch_metrics,
                artifact_written_latency_ms=artifact_written_latency_ms,
            )
            _feed_event(
                FEED_DISPATCH_PHASE_METRICS,
                data=_feed_data(
                    task_id=task_id,
                    round_num=round_num,
                    role=dispatch_role,
                    lane_id=lane_id,
                    backend=lane_reviewer_backend,
                    session_id=SessionManager.normalize_session_id(dispatch_session_id),
                    startup_ms=startup_ms,
                    context_to_work_ms=_segment_ms(startup_ms, work_ms),
                    work_to_artifact_ms=_segment_ms(work_ms, artifact_written_latency_ms),
                    total_ms=artifact_written_latency_ms,
                    duration_ms=artifact_written_latency_ms,
                    **subphase_metrics,
                ),
                paths=resolved_paths,
            )
            _feed_event(
                FEED_REVIEW_VERDICT,
                data=_feed_data(
                    task_id=task_id,
                    round_num=round_num,
                    role=dispatch_role,
                    lane_id=lane_id,
                    decision=str(lane_review["decision"]),
                ),
                paths=resolved_paths,
            )
            _atomic_write_json(lane_review_report_snapshot_path, lane_review)
            return lane_review, artifact_written_latency_ms, lane_reviewer_backend

        for stage_index, stage_lane_ids in enumerate(lane_stages):
            ready_lanes: list[str] = []
            for lane_id in stage_lane_ids:
                lane = lane_by_id.get(lane_id)
                lane_entry = lane_state.get(lane_id)
                if lane is None or lane_entry is None:
                    continue
                blockers = _lane_dependency_blockers(lane_state, lane=lane)
                if blockers:
                    lane_entry["status"] = "blocked"
                    lane_entry["blocked_by"] = blockers
                    continue
                lane_entry["status"] = "ready"
                lane_entry["stage_index"] = stage_index
                ready_lanes.append(lane_id)

            if not ready_lanes:
                _save_lane_state_snapshot(state, lane_state, paths=resolved_paths)
                continue

            max_workers = min(config.max_parallel_workers, len(ready_lanes))
            _log(
                f"Lane dispatch stage {stage_index}: ready={ready_lanes} max_workers={max_workers}",
                paths=resolved_paths,
            )
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_by_lane: dict[str, concurrent.futures.Future[WorkReport]] = {}
                for lane_id in ready_lanes:
                    lane = lane_by_id[lane_id]
                    lane_handle = lane_handle_by_id.get(lane_id)
                    lane_entry = lane_state[lane_id]
                    if lane_handle is None:
                        lane_entry["status"] = "failed"
                        lane_entry["error"] = "lane worktree handle missing"
                        lane_failures.append(f"{lane_id}: lane worktree handle missing")
                        continue
                    lane_entry["status"] = "running"
                    lane_entry["worktree"] = _display_path(lane_handle.path)
                    future_by_lane[lane_id] = executor.submit(_dispatch_lane, lane, lane_handle)

                for lane_id in ready_lanes:
                    future = future_by_lane.get(lane_id)
                    if future is None:
                        continue
                    lane_entry = lane_state[lane_id]
                    try:
                        lane_work = future.result()
                    except Exception as e:
                        diagnostics = _build_exception_diagnostics(e)
                        summary = _exception_summary_text(diagnostics)
                        lane_config = lane_by_id.get(lane_id)
                        lane_backend = (
                            _lane_backend_for_dispatch(lane_config, config)
                            if lane_config is not None
                            else config.worker_backend.strip().lower()
                        )
                        lane_entry["status"] = "failed"
                        lane_entry["error"] = summary
                        lane_entry["error_detail"] = diagnostics
                        lane_failures.append(f"{lane_id}: {summary}")
                        _feed_event(
                            FEED_DISPATCH_FAIL,
                            level="error",
                            data=_feed_data(
                                task_id=task_id,
                                round_num=round_num,
                                role=_lane_dispatch_role_name(lane_id),
                                lane_id=lane_id,
                                backend=lane_backend,
                                phase="lane_dispatch_future",
                                error=summary,
                                exception=diagnostics,
                            ),
                            paths=resolved_paths,
                        )
                        _log(
                            "Lane dispatch future failed for lane "
                            f"'{lane_id}': {summary} diagnostics={json.dumps(diagnostics, ensure_ascii=False)}",
                            paths=resolved_paths,
                        )
                        continue
                    lane_reports[lane_id] = lane_work
                    lane_execution_order.append(lane_id)
                    lane_entry["status"] = "completed"
                    lane_entry["head_sha"] = str(lane_work["head_sha"])
                    lane_entry["backend"] = lane_work.get("backend", "")
                    lane_entry["duration_ms"] = lane_work.get("duration_ms", 0)
                    lane_entry["cost_cents"] = lane_work.get("cost_cents", 0)
                    print(f"  Lane completed: {lane_id} -> {str(lane_work['head_sha'])[:8]}")

            _save_lane_state_snapshot(state, lane_state, paths=resolved_paths)

        if lane_failures:
            _save_lane_state_snapshot(state, lane_state, paths=resolved_paths)
            _fail_single_round(
                outcome="lane_dispatch_failed",
                message="Lane dispatch failed: " + "; ".join(lane_failures),
                exit_code=EXIT_VALIDATION_ERROR,
            )
            return

        if lane_review_parallel_enabled and lane_execution_order:
            lane_review_failures: list[str] = []
            lane_review_request_root = _lane_review_requests_dir(paths=resolved_paths)
            lane_review_report_root = _lane_review_reports_dir(paths=resolved_paths)
            lane_review_request_root.mkdir(parents=True, exist_ok=True)
            lane_review_report_root.mkdir(parents=True, exist_ok=True)
            for lane_id in lane_execution_order:
                lane_entry = lane_state.get(lane_id)
                if lane_entry is None:
                    continue
                lane_handle = lane_handle_by_id.get(lane_id)
                lane_entry["review_status"] = "pending"
                lane_entry["review_request_path"] = _display_path(
                    _lane_review_request_path(lane_id, paths=resolved_paths)
                )
                lane_entry["review_report_path"] = _display_path(
                    _lane_review_report_path(lane_id, paths=resolved_paths)
                )
                if lane_handle is not None:
                    lane_entry["review_request_local_path"] = _display_path(
                        _lane_local_loop_dir(lane_handle) / "review_request.json"
                    )
                    lane_entry["review_report_local_path"] = _display_path(
                        _lane_local_loop_dir(lane_handle) / "review_report.json"
                    )
            _save_lane_state_snapshot(state, lane_state, paths=resolved_paths)

            review_workers = min(config.max_parallel_workers, len(lane_execution_order))
            _log(
                f"Lane reviewer fan-out enabled: lanes={lane_execution_order} max_workers={review_workers}",
                paths=resolved_paths,
            )
            with concurrent.futures.ThreadPoolExecutor(max_workers=review_workers) as executor:
                review_futures: dict[str, concurrent.futures.Future[tuple[ReviewReport, int, str]]] = {}
                for lane_id in lane_execution_order:
                    lane_entry = lane_state.get(lane_id)
                    lane_work = lane_reports.get(lane_id)
                    if lane_entry is None or lane_work is None:
                        lane_review_failures.append(f"{lane_id}: missing lane state or work report")
                        continue
                    lane_entry["review_status"] = "running"
                    review_futures[lane_id] = executor.submit(_dispatch_lane_review, lane_id, lane_work)
                for lane_id in lane_execution_order:
                    future = review_futures.get(lane_id)
                    if future is None:
                        continue
                    lane_entry = lane_state.get(lane_id)
                    if lane_entry is None:
                        continue
                    try:
                        lane_review, lane_review_duration_ms, lane_review_backend = future.result()
                    except Exception as e:
                        diagnostics = _build_exception_diagnostics(e)
                        summary = _exception_summary_text(diagnostics)
                        lane_entry["review_status"] = "failed"
                        lane_entry["review_error"] = summary
                        lane_entry["review_error_detail"] = diagnostics
                        lane_review_failures.append(f"{lane_id}: {summary}")
                        _feed_event(
                            FEED_DISPATCH_FAIL,
                            level="error",
                            data=_feed_data(
                                task_id=task_id,
                                round_num=round_num,
                                role=_lane_reviewer_dispatch_role_name(lane_id),
                                lane_id=lane_id,
                                backend=config.reviewer_backend.strip().lower(),
                                phase="lane_review_future",
                                error=summary,
                                exception=diagnostics,
                            ),
                            paths=resolved_paths,
                        )
                        _log(
                            "Lane review future failed for lane "
                            f"'{lane_id}': {summary} diagnostics={json.dumps(diagnostics, ensure_ascii=False)}",
                            paths=resolved_paths,
                        )
                        continue
                    lane_reviews[lane_id] = lane_review
                    decision = str(lane_review["decision"])
                    raw_blocking = lane_review.get("blocking_issues", [])
                    blocking_count = len(raw_blocking) if isinstance(raw_blocking, list) else 0
                    lane_entry["review_status"] = "completed"
                    lane_entry["review_decision"] = decision
                    lane_entry["review_backend"] = lane_review_backend
                    lane_entry["review_duration_ms"] = lane_review_duration_ms
                    lane_entry["review_blocking_issues"] = blocking_count
                    print(f"  Lane review: {lane_id} -> {decision}")
                    if decision != "approve":
                        lane_review_failures.append(f"{lane_id}: decision={decision}")
            _save_lane_state_snapshot(state, lane_state, paths=resolved_paths)
            if lane_review_failures:
                _fail_single_round(
                    outcome="lane_review_rejected",
                    message=("Lane review gate rejected integration: " + "; ".join(lane_review_failures)),
                    exit_code=EXIT_VALIDATION_ERROR,
                )
                return

        integration_entry: dict[str, object] | None = None
        lane_merge_preflight = _preflight_lane_merge_conflicts(
            base_sha=base_sha,
            lane_execution_order=lane_execution_order,
            lane_reports=lane_reports,
            conflict_policy=lane_merge_conflict_policy,
        )
        if lane_state:
            integration_entry = _integration_lane_state_entry(lane_execution_order=lane_execution_order)
            lane_state[_INTEGRATION_LANE_ID] = integration_entry
            integration_entry["status"] = "running"
            integration_entry["conflict_policy"] = lane_merge_conflict_policy
            integration_entry["preflight"] = lane_merge_preflight
            _save_lane_state_snapshot(state, lane_state, paths=resolved_paths)

        try:
            merged_head_sha, lane_merge_records = _cherry_pick_lane_reports(
                base_sha=base_sha,
                lane_execution_order=lane_execution_order,
                lane_reports=lane_reports,
                conflict_policy=lane_merge_conflict_policy,
                preflight=lane_merge_preflight,
            )
        except (RuntimeError, ValidationError) as e:
            if integration_entry is not None:
                integration_entry["status"] = "failed"
                integration_entry["error"] = str(e)
                _save_lane_state_snapshot(state, lane_state, paths=resolved_paths)
            _fail_single_round(
                outcome="lane_merge_failed",
                message=str(e),
                exit_code=EXIT_VALIDATION_ERROR,
            )
            return

        try:
            integration_tests = _run_integration_acceptance_checks(
                base_sha=base_sha,
                merged_head_sha=merged_head_sha,
                lane_execution_order=lane_execution_order,
                lane_merge_records=lane_merge_records,
            )
        except ValidationError as e:
            if integration_entry is not None:
                integration_entry["status"] = "failed"
                integration_entry["head_sha"] = merged_head_sha
                integration_entry["error"] = str(e)
                _save_lane_state_snapshot(state, lane_state, paths=resolved_paths)
            _fail_single_round(
                outcome="integration_checks_failed",
                message=str(e),
                exit_code=EXIT_VALIDATION_ERROR,
            )
            return

        if integration_entry is not None:
            integration_entry["status"] = "completed"
            integration_entry["head_sha"] = merged_head_sha
            integration_entry["checks"] = [test["name"] for test in integration_tests]
            _save_lane_state_snapshot(state, lane_state, paths=resolved_paths)

        merge_provenance: LaneMergeProvenance = {
            "integration_lane_id": _INTEGRATION_LANE_ID,
            "strategy": _LANE_MERGE_STRATEGY_V1,
            "base_sha": base_sha,
            "merged_head_sha": merged_head_sha,
            "lane_execution_order": list(lane_execution_order),
            "lanes": lane_merge_records,
            "acceptance_checks": integration_tests,
            "preflight": lane_merge_preflight,
        }

        work = _merge_lane_work_reports(
            task_id=task_id,
            run_id=run_id,
            round_num=round_num,
            lane_execution_order=lane_execution_order,
            lane_reports=lane_reports,
            merged_head_sha=merged_head_sha,
            integration_tests=integration_tests,
            merge_provenance=merge_provenance,
            lane_reviews=lane_reviews,
        )
        _atomic_write_json(resolved_paths.work_report, work)
    else:
        try:
            work = _auto_dispatch_role(
                role="worker",
                prompt=worker_prompt,
                config=config,
                task_id=task_id,
                round_num=round_num,
                artifact_path=resolved_paths.work_report,
                run_id=run_id,
                state=state,
                task_mode=task_mode,
                paths=resolved_paths,
            )
        except RuntimeError as e:
            _fail_single_round(
                outcome="worker_dispatch_failed",
                message=str(e),
                exit_code=EXIT_VALIDATION_ERROR,
            )
            return

        if work is None:
            work = _wait_for_role_result(
                role="worker",
                artifact_path=resolved_paths.work_report,
                config=config,
                task_id=task_id,
                round_num=round_num,
            )
        if work is None:
            if config.require_heartbeat:
                _log("Worker unavailable or timed out. Aborting.")
                print("\n  Worker unavailable or timed out. Check .loop/runtime and logs.")
            else:
                _log("Worker timed out. Aborting.")
                print("\n  Worker did not respond in time. Check .loop/logs/ for details.")
            # T-4479 AC1: the dispatch returned "no artifact", not "no process".
            _terminate_worker_subtree_on_terminal(
                context=f"worker_timeout round={round_num}",
                paths=resolved_paths,
            )
            _apply_state_transition(
                state,
                trigger=STATE_TRIGGER_WORKER_TIMEOUT,
                paths=resolved_paths,
                archive_before_save=_archive_single_round_state,
            )
            _write_task_card_status(config.task_path, TASK_STATUS_BLOCKED, paths=resolved_paths)
            _cleanup_lane_worktrees()
            raise DispatchError("Worker timed out")

    if work is None:
        _fail_single_round(
            outcome="worker_dispatch_failed",
            message="Worker dispatch produced no work report.",
            exit_code=EXIT_VALIDATION_ERROR,
            cleanup_lane_worktrees=not preserve_lane_worktrees,
        )
        return

    if not lane_dispatch_enabled:
        work_lane_id = (
            cast(str, work["lane_id"])
            if isinstance(work.get("lane_id"), str) and cast(str, work["lane_id"]).strip()
            else _SERIAL_LANE_ID
        )
        work_duration = _coerce_non_negative_int(work.get("duration_ms")) or 0
        _enrich_work_report_runtime_fields(
            work,
            backend=config.worker_backend,
            duration_ms=work_duration,
            lane_id=work_lane_id,
            status="completed",
        )
    _atomic_write_json(resolved_paths.work_report, work)

    report_error = _validate_report(
        work,
        expected_task_id=task_id,
        expected_round=round_num,
        expected_run_id=run_id,
        schema="work_report",
    )
    if report_error:
        _fail_single_round(
            outcome="invalid_work_report",
            message=report_error,
            exit_code=EXIT_VALIDATION_ERROR,
        )
        return

    head_ref = str(work["head_sha"]).strip()
    head_sha = head_ref
    if resolve_git_refs:
        # T-4479 AC2: a worker that reports "<pending-commit>" has not committed
        # yet. Resolving it throws, the round ends as validation_failure, and the
        # still-live worker used to commit minutes later — landing unreviewed.
        # Alert first (literal `reviewer_must_run`), then fail closed.
        pending_reason = _reviewer_gate.unresolved_head_reason(head_ref)
        if pending_reason is not None:
            _emit_reviewer_must_run_alert(
                task_id=task_id,
                round_num=round_num,
                reason=pending_reason,
                head_sha=head_ref,
                files_changed=work.get("files_changed", []),
                paths=resolved_paths,
            )
        try:
            resolved_base_sha = _resolve_commit_oid(base_sha)
        except (RuntimeError, ValidationError) as e:
            _fail_single_round(
                outcome="validation_failure",
                message=f"Failed to resolve base ref to immutable commit for compare: {e}",
                exit_code=EXIT_VALIDATION_ERROR,
            )
            return
        if resolved_base_sha != base_sha:
            _log(f"Resolved base ref to commit OID for deterministic compare: {base_sha} -> {resolved_base_sha}")
            base_sha = resolved_base_sha
        try:
            head_sha = _resolve_commit_oid(head_ref)
        except (RuntimeError, ValidationError) as e:
            if pending_reason is None:
                _emit_reviewer_must_run_alert(
                    task_id=task_id,
                    round_num=round_num,
                    reason=f"worker head_sha {head_ref!r} does not resolve to a commit: {e}",
                    head_sha=head_ref,
                    files_changed=work.get("files_changed", []),
                    paths=resolved_paths,
                )
            _fail_single_round(
                outcome="validation_failure",
                message=(
                    f"{_reviewer_gate.ALERT_REVIEWER_MUST_RUN}: failed to resolve worker head ref "
                    f"to immutable commit (head_sha={head_ref!r}): {e}"
                ),
                exit_code=EXIT_VALIDATION_ERROR,
            )
            return
        work["head_sha"] = head_sha
        _atomic_write_json(resolved_paths.work_report, work)
    # PM #3369: serial-mode outer-commit fallback (path A). A sandboxed worker
    # (dsh) may write files and run tests but be unable to git-commit. The
    # unsandboxed orchestrator commits the declared in-scope dirt on ROOT here,
    # strictly before the no-change gate — so a successful fallback lands in
    # the normal diff → reviewer flow instead of #2911 evidence gating.
    if head_sha == base_sha and not lane_dispatch_enabled:
        fallback_head = _serial_outer_commit_fallback(
            work,
            task_card,
            base_sha=base_sha,
            task_id=task_id,
            round_num=round_num,
            paths=resolved_paths,
        )
        if fallback_head is not None:
            _log(f"Serial worker: outer commit fallback committed changes -> {fallback_head[:8]}")
            head_sha = fallback_head
    # T-5645: deterministic scope gate. The card's in_scope is an acceptance item,
    # so a changed/new path outside it must fail the round instead of reaching a
    # reviewer that may wave it through (T-5331: a stray notes/ file was committed
    # and still approved).
    #
    # This runs on EVERY round that produced a commit — whether the worker
    # committed by itself (head_sha != base_sha already) or the outer-commit
    # fallback did. The first cut of this gate sat inside the no-change branch
    # above, which meant a worker that commits its own out-of-scope file was never
    # checked (caught in review, 2026-11-17). Lane mode is included on purpose: its
    # diff is base..head too, and silently skipping it was the same defect class.
    # Unconditional on purpose: `_changed_paths_since` already returns [] when
    # base == head, so guarding this call would only create a place to hide a
    # kill-switch. The T-5645 review found two semantically-dead variants
    # (`... and False`, `... and os.environ.get(...)`) that passed every test the
    # guarded form allowed; with no guard there is nothing to hide behind.
    _enforce_card_scope(
        state=state,
        task_card=task_card,
        base_sha=base_sha,
        head_sha=head_sha,
        repo_root=ROOT,
        task_path=config.task_path,
        paths=resolved_paths,
    )
    if head_sha == base_sha:
        _noop_handler = _dispatch_single_round_phase("worker", "no_change_success")
        if _noop_handler is not None:
            try:
                _noop_handler(
                    state,
                    work,
                    task_id,
                    round_num,
                    run_id,
                    base_sha,
                    head_sha,
                    config,
                    paths=resolved_paths,
                    cleanup_fn=_cleanup_lane_worktrees,
                    archive_fn=_archive_single_round_state,
                    task_card=task_card,
                )
            except ValidationError as _noop_err:
                if config.worker_noop_as_error:
                    _fail_single_round(
                        outcome="validation_failure",
                        message=str(_noop_err),
                        exit_code=EXIT_VALIDATION_ERROR,
                    )
                    return
                raise
            return

    try:
        raw_diff = _diff(base_sha, head_sha)
        commits = _log_oneline(base_sha, head_sha)
    except RuntimeError as e:
        _fail_single_round(
            outcome="git_compare_failed",
            message=f"Failed to compare commits for base={base_sha} head={head_sha}: {e}",
        )
        return

    if not raw_diff.strip():
        _log(
            f"Warning: empty diff after worker dispatch for task_id={task_id} "
            f"round={round_num} — worker may not have committed changes"
        )

    diff, diff_truncated = _truncate_diff(raw_diff)

    _log(f"Worker done. head_sha={head_sha}")
    _persist_worker_handoff(
        task_id=task_id,
        round_num=round_num,
        work=work,
        paths=resolved_paths,
    )
    print(f"  Worker completed: {head_sha[:8]}")
    print(f"  Files changed: {', '.join(work.get('files_changed', []))}")

    # PM #3263 D5: plan-patch post-verification — the deterministic hard gate
    # between worker completion and reviewer dispatch. Fail-closed and
    # non-retriable; the single-round subprocess layer exits 6 so the parent
    # can recognize the violation class (parent normalizes to exit 3).
    if task_card.get("mode") == "patch":
        patch_spec_raw = task_card.get("plan_patch")
        patch_spec = cast(dict[str, object], patch_spec_raw) if isinstance(patch_spec_raw, dict) else {}
        patch_verify = _verify_plan_patch_scope(patch_spec, base_sha=base_sha, head_sha=head_sha, paths=resolved_paths)
        if patch_verify["ok"]:
            _feed_event(
                FEED_PLAN_PATCH_VERIFY,
                data=_feed_data(
                    task_id=task_id,
                    round_num=round_num,
                    role="orchestrator",
                    matched_files=patch_verify.get("matched_files", []),
                    diff_range=patch_verify.get("diff_range"),
                ),
                paths=resolved_paths,
            )
        else:
            try:
                _raise_plan_patch_violation(patch_verify, paths=resolved_paths)
            except PermanentDispatchError:
                # Single-round subprocess layer asserts exit 6 only; the
                # parent normalizes it through the existing exit-3 path.
                sys.exit(EXIT_PLAN_PATCH_VIOLATION)

    # Execute verification check (if defined) before building review request
    verification_raw = task_card.get("verification")
    verification_result: VerificationResult | None = None
    if isinstance(verification_raw, dict) and verification_raw.get("command"):
        verification = cast(VerificationSpec, dict(verification_raw))
        verification["cwd"] = str(verification.get("cwd") or config.cwd or ROOT)
        verification_result = _execute_verification_check(verification)
        vstatus = "PASS" if verification_result["passed"] else "FAIL"
        print(f"  Verification: {vstatus} (exit={verification_result['exit_code']})")

    # A card's verification command is its own acceptance gate: a FAIL must end
    # the round here, before review_request is built and the reviewer is
    # dispatched. Printing the status and carrying on handed failed rounds to
    # review, so the gate was decorative.
    if verification_result is not None and _verification_failed(verification_result):
        _fail_single_round(
            outcome="validation_failure",
            message=_verification_failure_message(verification_result),
            exit_code=EXIT_VALIDATION_ERROR,
        )
        return

    review_request: ReviewRequest = {
        "task_id": task_id,
        "run_id": run_id,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "commits": commits,
        "diff": diff,
        "diff_truncated": diff_truncated,
        "acceptance_criteria": task_card.get("acceptance_criteria", []),
        "constraints": task_card.get("constraints", []),
        "round": round_num,
        "worker_notes": work.get("notes", ""),
        "worker_tests": work.get("tests", []),
    }
    if verification_result is not None:
        cast(dict[str, object], review_request)["verification_result"] = verification_result
    _archive_bus_file(resolved_paths.review_request, task_id, round_num, "review_request")
    resolved_paths.review_request.write_text(
        json.dumps(review_request, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _prepare_bus_file(resolved_paths.review_report, task_id, round_num, "review_report", run_id=run_id)

    _apply_state_transition(
        state,
        trigger=STATE_TRIGGER_WORKER_COMPLETED,
        paths=resolved_paths,
        updates={"head_sha": head_sha},
        archive_before_save=_archive_single_round_state,
    )

    _print_round_header(round_num, "reviewer", paths=resolved_paths)

    review: ReviewReport | None = None
    try:
        review = _auto_dispatch_role(
            role="reviewer",
            prompt=_reviewer_prompt(task_id, round_num, run_id=run_id, paths=resolved_paths),
            config=config,
            task_id=task_id,
            round_num=round_num,
            artifact_path=resolved_paths.review_report,
            run_id=run_id,
            state=state,
            task_mode=task_mode,
            paths=resolved_paths,
        )
    except RuntimeError as e:
        _fail_single_round(
            outcome="reviewer_dispatch_failed",
            message=str(e),
            exit_code=EXIT_VALIDATION_ERROR,
        )
        return

    if review is None:
        review = _wait_for_role_result(
            role="reviewer",
            artifact_path=resolved_paths.review_report,
            config=config,
            task_id=task_id,
            round_num=round_num,
        )
    if review is None:
        if config.require_heartbeat:
            _log("Reviewer unavailable or timed out. Aborting.")
        else:
            _log("Reviewer timed out. Aborting.")
        _apply_state_transition(
            state,
            trigger=STATE_TRIGGER_REVIEWER_TIMEOUT,
            paths=resolved_paths,
            archive_before_save=_archive_single_round_state,
        )
        _write_task_card_status(config.task_path, TASK_STATUS_BLOCKED, paths=resolved_paths)
        _cleanup_lane_worktrees()
        raise DispatchError("Reviewer timed out")

    review_error = _validate_report(
        review,
        expected_task_id=task_id,
        expected_round=round_num,
        expected_run_id=run_id,
        schema="review_report",
    )
    if review_error:
        _fail_single_round(
            outcome="invalid_review_report",
            message=review_error,
            exit_code=EXIT_VALIDATION_ERROR,
        )
        return

    _persist_reviewer_handoff(
        task_id=task_id,
        round_num=round_num,
        review=review,
        paths=resolved_paths,
    )
    decision = str(review["decision"])
    _log(f"Reviewer decision: {decision}")
    _feed_event(
        FEED_REVIEW_VERDICT,
        data=_feed_data(
            task_id=task_id,
            round_num=round_num,
            role="reviewer",
            decision=decision,
        ),
    )
    print(f"\n  Reviewer: {decision}")

    round_detail = {
        "round": round_num,
        "started_at": state.get("started_at"),
        "run_id": run_id,
        "worker_notes": work.get("notes", ""),
        "tests_summary": _tests_summary(work.get("tests", [])),
        "review_decision": decision,
    }
    unattributed = _state_scope_workspace_unattributed(state)
    if unattributed:
        round_detail["scope_workspace_unattributed"] = unattributed
    round_details = [
        item
        for item in state.get("round_details", [])
        if not (isinstance(item, dict) and item.get("round") == round_num)
    ]
    round_details.append(round_detail)
    state["round_details"] = round_details
    _atomic_write_json(resolved_paths.work_report, work)
    review["reviewer_identity"] = _reviewer_dispatch_identity(
        resolved_paths, task_id=task_id, run_id=run_id, round_num=round_num
    )
    _atomic_write_json(resolved_paths.review_report, review)

    _phase_handler = _dispatch_single_round_phase("reviewer", decision)
    if _phase_handler is not None:
        _phase_handler(
            state,
            work,
            review,
            task_id,
            round_num,
            run_id,
            base_sha,
            head_sha,
            config,
            paths=resolved_paths,
            cleanup_fn=_cleanup_lane_worktrees,
            archive_fn=_archive_single_round_state,
        )
        if _phase_handler is _single_round_handle_review_approved:
            return
        return
    _single_round_handle_changes_required(
        state,
        work,
        review,
        task_id,
        round_num,
        run_id,
        base_sha,
        head_sha,
        config,
        paths=resolved_paths,
        cleanup_fn=_cleanup_lane_worktrees,
        archive_fn=_archive_single_round_state,
    )


def _run_multi_round_via_subprocess(
    *,
    config: RunConfig,
    worktree_checked: bool = False,
    resume_from_state: dict | None = None,
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    if not worktree_checked:
        if config.cwd:
            _enforce_clean_worktree_or_exit(
                allow_dirty=config.allow_dirty,
                repo_root=Path(config.cwd),
            )
        else:
            _enforce_clean_worktree_or_exit(allow_dirty=config.allow_dirty)

    # PM #3263 W-2: snapshot the session wallclock deadline up front. The
    # stale-state cleanup below may reset state.json, so the value must be
    # held in memory before any cleanup path can wipe it. cmd_run (W-1) arms
    # the deadline; absent -> watchdog disabled.
    session_deadline_at = _session_deadline_from_state(_load_state(paths=resolved_paths))

    # PM #3263 context-token ledger: parent-process cumulative counters
    # (observation-only, decision is left to upstream).
    context_input_tokens_observed = 0
    context_total_tokens_observed = 0
    context_prompt_chars_observed = 0

    if resume_from_state is None:
        stale = _load_state(paths=resolved_paths)
        stale_state = stale.get("state")
        stale_round = stale.get("round", 0)
        if stale_state not in (None, STATE_IDLE, STATE_DONE):
            if config.clean_stale:
                _log(f"Stale state detected ({stale_state}), cleaning per --clean-stale")
                _clean_stale_loop_state(paths=resolved_paths)
            elif stale_state == STATE_AWAITING_REVIEW:
                _log(f"Stale state: {stale_state} at round {stale_round} — auto-resuming from reviewer")
                resume_from_state = stale
            elif stale_state == STATE_AWAITING_WORK and isinstance(stale_round, int) and stale_round > 1:
                _log(f"Stale state: {stale_state} at round {stale_round} — auto-resuming from worker")
                resume_from_state = stale
            else:
                _log(f"Stale state: {stale_state} at round {stale_round} — cleaning and restarting")
                _clean_stale_loop_state(paths=resolved_paths)

    start_round = 1
    task_id = ""
    base_sha = ""
    run_id = ""
    if resume_from_state is None:
        task_card, task_id = _sync_task_card_to_bus(config.task_path, round_num=1, paths=resolved_paths)
        _adapt_artifact_timeout_to_output_format(config, task_card)
        preflight_state = _load_state(paths=resolved_paths)
        if not isinstance(preflight_state.get("task_id"), str) or not cast(str, preflight_state.get("task_id")).strip():
            preflight_state["task_id"] = task_id
        _enforce_dependencies_or_fail(
            state=preflight_state,
            task_path=config.task_path,
            round_num=1,
            paths=resolved_paths,
        )
        _set_feed_task_id(task_id)
        _set_feed_round(1)

        _log(f"Loaded task card: {task_id}")
        _log(f"Goal: {task_card.get('goal', '<no goal>')}")

        base_sha = _git_at(Path(config.cwd or ROOT), "rev-parse", "HEAD")
        _log(f"Base SHA: {base_sha}")
        run_id = _new_run_id()
        _set_feed_run_id(run_id)

        state = _load_state(paths=resolved_paths)
        _apply_state_transition(
            state,
            trigger=STATE_TRIGGER_BOOTSTRAP,
            paths=resolved_paths,
            round_num=1,
            updates={
                "task_id": task_id,
                "base_sha": base_sha,
                "run_id": run_id,
                "started_at": _ts(),
                "sessions": {},
            },
        )
    else:
        state = dict(resume_from_state)
        state_task_id = state.get("task_id")
        state_base_sha = state.get("base_sha")
        state_round = state.get("round")
        if (
            not isinstance(state_task_id, str)
            or not state_task_id
            or not isinstance(state_base_sha, str)
            or not state_base_sha
            or not isinstance(state_round, int)
            or state_round < 1
        ):
            _fail_with_state(
                state,
                outcome="invalid_resume_state",
                message=(
                    "state.json is missing required resume contract (task_id/base_sha/round). Re-run without --resume."
                ),
                exit_code=EXIT_VALIDATION_ERROR,
                task_path=config.task_path,
            )
            return
        _, task_card, task_id_from_card = _load_task_card(str(resolved_paths.task_card))
        if task_id_from_card != state_task_id:
            _fail_with_state(
                state,
                outcome="state_task_mismatch",
                message=(
                    "task_id mismatch between state.json and task card during resume: "
                    f"state={state_task_id!r} task={task_id_from_card!r}"
                ),
                exit_code=EXIT_VALIDATION_ERROR,
                task_path=config.task_path,
            )
            return
        task_id = state_task_id
        base_sha = state_base_sha
        run_id = _ensure_state_run_id(state)
        start_round = state_round
        _set_feed_task_id(task_id)
        _set_feed_round(start_round)
        _set_feed_run_id(run_id)
        _log(f"Resuming task: {task_id}")
        _log(f"Resume contract: base_sha={base_sha} round={start_round} run_id={run_id}")
        if not isinstance(state.get("round_details"), list):
            state["round_details"] = []
        round_details = cast(list[dict], state.get("round_details", []))
        state_head_sha = str(state.get("head_sha", "")).strip()
        sessions = _normalize_sessions_map(state.get("sessions"))
        if start_round == 1:
            sessions = {}
        prepare_updates: dict[str, object] = {
            "started_at": _ts(),
            "run_id": run_id,
            "sessions": sessions,
            "round_details": round_details,
        }
        if state_head_sha:
            prepare_updates["head_sha"] = state_head_sha
        _apply_state_transition(
            state,
            trigger=STATE_TRIGGER_PREPARE_ROUND,
            paths=resolved_paths,
            round_num=start_round,
            updates=prepare_updates,
        )

    _write_task_card_status(config.task_path, TASK_STATUS_IN_PROGRESS, paths=resolved_paths)

    _prepare_bus_file(resolved_paths.work_report, task_id, start_round, "work_report", run_id=run_id)
    _prepare_bus_file(resolved_paths.review_report, task_id, start_round, "review_report", run_id=run_id)
    for role in ("worker", "reviewer"):
        _dispatch_log_path(role, paths=resolved_paths).unlink(missing_ok=True)

    last_decision = "changes_required"
    interrupted = False
    _interrupted_event = threading.Event()
    current_proc: subprocess.Popen[str] | None = None
    current_round: int | None = None
    interrupt_signal = "SIGINT"

    def _outer_interrupt_handler(signum: int, frame: object) -> None:
        nonlocal interrupt_signal
        _ = frame
        with contextlib.suppress(ValueError):
            interrupt_signal = signal.Signals(signum).name
        _interrupted_event.set()
        if current_proc is not None and current_proc.poll() is None:
            round_text = "unknown" if current_round is None else str(current_round)
            _log(f"{interrupt_signal} received during round {round_text}; terminating subprocess family")
            # PM #5485: the round subprocess has its own family; SIGTERM alone
            # leaves the codex/claude/opencode grandchildren behind.
            _finalize_process_tree(current_proc, context=f"signal {interrupt_signal}")

    old_sigint = signal.signal(signal.SIGINT, _outer_interrupt_handler)
    old_sigterm = None
    if hasattr(signal, "SIGTERM"):
        old_sigterm = signal.signal(signal.SIGTERM, _outer_interrupt_handler)

    if _is_git_repo_root(resolved_paths.root):
        _prune_stale_worktrees(paths=resolved_paths)

    try:
        for round_num in range(start_round, config.max_rounds + 1):
            current_round = round_num
            _set_feed_round(round_num)
            _set_feed_run_id(run_id)
            if _interrupted_event.is_set():
                interrupted = True
                break

            # PM #3263 W-2: per-round checkpoint. The finally block below
            # terminates any live child process; the state contract records
            # the session_timeout outcome and the parent exits EXIT_TIMEOUT.
            session_budget = _session_budget_fields(
                deadline_at=session_deadline_at,
                budget_sec=float(config.session_timeout_sec or 0),
            )
            if session_budget["session_timed_out"]:
                _log(
                    f"Session wallclock budget exhausted before round {round_num}; "
                    f"stopping ({config.session_timeout_sec}s budget)"
                )
                _feed_event(
                    FEED_SESSION_TIMEOUT,
                    level="error",
                    data=_feed_data(
                        task_id=task_id,
                        round_num=round_num,
                        role="orchestrator",
                        timeout_class="session",
                        **session_budget,
                    ),
                    paths=resolved_paths,
                )
                _fail_with_state(
                    state,
                    outcome="session_timeout",
                    message=(
                        "session wallclock budget exhausted "
                        f"(timeout={config.session_timeout_sec}s) before round {round_num}"
                    ),
                    exit_code=EXIT_TIMEOUT,
                    task_path=config.task_path,
                    paths=resolved_paths,
                )
                return

            print(f"\n{'=' * 60}")
            print(f"  ROUND {round_num}/{config.max_rounds}  —  Single-Round Subprocess")
            print(f"{'=' * 60}")
            _archive_bus_file(resolved_paths.state, task_id, round_num, "state", run_id=run_id)

            cmd = _single_round_subprocess_cmd(
                config=config,
                round_num=round_num,
                paths=resolved_paths,
            )
            _log(f"Launching single-round subprocess: {' '.join(cmd)}")
            if current_proc is not None and current_proc.poll() is None:
                _finalize_process_tree(current_proc, context=f"stale round {round_num} subprocess")
                current_proc = None

            proc: subprocess.Popen[str] | None = None
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(config.cwd or ROOT),
                    env={**os.environ, "_LOOP_HEARTBEAT_OWNER": str(os.getpid())},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                )
                current_proc = proc
                stdout, stderr, returncode = _collect_streamed_text_output(
                    proc,
                    stdout_line_callback=lambda raw_line: print(raw_line, end="", flush=True),
                )
            finally:
                if proc is not None and proc.poll() is None:
                    _finalize_process_tree(proc, context=f"round {round_num} exit")
                if current_proc is proc:
                    current_proc = None

            if _interrupted_event.is_set():
                interrupted = True
                _log(f"Round {round_num} subprocess terminated by {interrupt_signal}")
                break

            result = _completed_proc(
                cmd,
                returncode,
                stdout,
                stderr,
            )
            if result.returncode != 0:
                # PM #3263: plan-patch violation review record (info-only).
                # The child already emitted the error-level violation event
                # and exited 6; the parent only annotates the round, then
                # normalizes through the existing single_round_failed path
                # (exit 3) — never re-raising or re-emitting the violation.
                if result.returncode == EXIT_PLAN_PATCH_VIOLATION:
                    _feed_event(
                        FEED_PLAN_PATCH_VERIFY,
                        level="info",
                        data=_feed_data(
                            task_id=task_id,
                            round_num=round_num,
                            role="orchestrator",
                            plan_patch_review="child_exit_6_violation_confirmed",
                        ),
                        paths=resolved_paths,
                    )
                if result.stdout:
                    _log(f"single-round stdout:\n{result.stdout.rstrip()}")
                if result.stderr:
                    _log(f"single-round stderr:\n{result.stderr.rstrip()}")
                _fail_with_state(
                    state,
                    outcome="single_round_failed",
                    message=f"single-round subprocess failed for round={round_num} rc={result.returncode}",
                    exit_code=EXIT_VALIDATION_ERROR,
                    task_path=config.task_path,
                )
                return

            _ = _load_task_card(str(resolved_paths.task_card))
            review_data = _read_json_if_exists(resolved_paths.review_report)
            review = cast(ReviewReport, review_data) if isinstance(review_data, dict) else None
            fix_list_data = _read_json_if_exists(resolved_paths.fix_list)
            fix_list = cast(FixList, fix_list_data) if isinstance(fix_list_data, dict) else None

            # PM #3263 context-token ledger: accumulate from the work report
            # written by the single-round child (token fields were normalized
            # into it via _enrich_work_report_runtime_fields). Missing tokens
            # fall back to a prompt-chars proxy so the ledger stays continuous.
            if config.context_token_budget > 0:
                work_report_data = _read_json_if_exists(resolved_paths.work_report)
                round_input: int | None = None
                round_total: int | None = None
                if isinstance(work_report_data, dict):
                    runtime_fields = _runtime_cost_and_token_fields(work_report_data, backend=config.worker_backend)
                    round_input = runtime_fields.get("input_tokens")
                    round_total = runtime_fields.get("total_tokens")
                if round_input is not None:
                    context_input_tokens_observed += round_input
                if round_total is not None:
                    context_total_tokens_observed += round_total
                if round_total is None:
                    context_prompt_chars_observed += len(stdout or "")
                budget_report = _context_budget_report(
                    observed_input=(context_input_tokens_observed or None),
                    observed_total=(context_total_tokens_observed or None),
                    prompt_chars=(context_prompt_chars_observed or None),
                    budget=config.context_token_budget,
                    warn_pct=config.context_token_warn_pct,
                )
                _feed_event(
                    FEED_CONTEXT_BUDGET,
                    data=_feed_data(
                        task_id=task_id,
                        round_num=round_num,
                        role="orchestrator",
                        **budget_report,
                    ),
                    paths=resolved_paths,
                )
                if budget_report["context_budget_exceeded"]:
                    _feed_event(
                        FEED_CONTEXT_BUDGET_EXCEEDED,
                        level="error",
                        data=_feed_data(
                            task_id=task_id,
                            round_num=round_num,
                            role="orchestrator",
                            **budget_report,
                        ),
                        paths=resolved_paths,
                    )

            state = _load_state(paths=resolved_paths)
            normalized_state_name = _normalized_state_name_from_persisted(state)

            if state.get("task_id") != task_id or state.get("base_sha") != base_sha or state.get("run_id") != run_id:
                _fail_with_state(
                    state,
                    outcome="state_contract_mismatch",
                    message=(
                        "state.json contract mismatch after single-round subprocess: "
                        f"expected task_id={task_id} base_sha={base_sha} run_id={run_id}, "
                        f"got task_id={state.get('task_id')} base_sha={state.get('base_sha')} "
                        f"run_id={state.get('run_id')}"
                    ),
                    exit_code=EXIT_VALIDATION_ERROR,
                    task_path=config.task_path,
                )
                return

            _post_round_handler = _dispatch_post_round(state, round_num, normalized_state_name)
            if _post_round_handler is _post_round_handle_terminal_success:
                _post_round_handler(state, round_num, task_id, config, paths=resolved_paths)
                return
            if _post_round_handler is _post_round_handle_awaiting_next_round:
                _should_continue = _post_round_handler(
                    state,
                    round_num,
                    task_id,
                    config,
                    paths=resolved_paths,
                    fix_list=fix_list,
                    review=review,
                    run_id=run_id,
                )
                if _should_continue:
                    continue
            _post_round_handle_fail(state, round_num, task_id, config, paths=resolved_paths)
            return
    finally:
        if current_proc is not None and current_proc.poll() is None:
            _finalize_process_tree(current_proc, context="outer loop finalization")
        signal.signal(signal.SIGINT, old_sigint)
        if hasattr(signal, "SIGTERM") and old_sigterm is not None:
            signal.signal(signal.SIGTERM, old_sigterm)

    # Copy outcome to external path if requested
    _copy_outcome_file(config.outcome_file, paths=resolved_paths)

    if interrupted:
        if current_round is not None and task_id:
            task_card_data = _read_json_if_exists(resolved_paths.task_card)
            if isinstance(task_card_data, dict):
                lane_ids = _task_lane_ids(cast(TaskCard, task_card_data))
                if lane_ids:
                    try:
                        _cleanup_lane_worktrees_for_round(
                            task_id=task_id,
                            round_num=current_round,
                            lane_ids=lane_ids,
                            paths=resolved_paths,
                        )
                    except (RuntimeError, ValidationError) as e:
                        _log(f"Warning: failed to cleanup lane worktrees after interruption: {e}")
        _fail_with_state(
            _load_state(paths=resolved_paths),
            outcome="interrupted",
            message=f"User interrupted ({interrupt_signal})",
            exit_code=EXIT_INTERRUPTED,
            task_path=config.task_path,
            paths=resolved_paths,
        )

    state = _load_state(paths=resolved_paths)
    _apply_state_transition(
        state,
        trigger=STATE_TRIGGER_MAX_ROUNDS_EXHAUSTED,
        paths=resolved_paths,
    )
    _write_task_card_status(config.task_path, TASK_STATUS_BLOCKED, paths=resolved_paths)
    # The outer loop owns exhaustion: no single-round child can publish it.
    # Only use reports belonging to this run's last executed round; stale bus
    # files must not be attributed to the terminal summary.
    terminal_reports: list[dict] = []
    for report_path in (resolved_paths.work_report, resolved_paths.review_report):
        report = _read_json_if_exists(report_path)
        if not (
            isinstance(report, dict)
            and report.get("task_id") == task_id
            and report.get("run_id") == run_id
            and report.get("round") == current_round
        ):
            report = {}
        terminal_reports.append(report)
    terminal_work, terminal_review = terminal_reports
    _write_round_summary(
        task_id=task_id,
        run_id=run_id,
        outcome=_RoundOutcome.MAX_ROUNDS_EXHAUSTED.value,
        round_num=current_round or 0,
        base_sha=base_sha,
        head_sha=str(state.get("head_sha", "")),
        files_changed=cast(list[str], terminal_work.get("files_changed", [])),
        review_non_blocking=cast(list[str], terminal_review.get("non_blocking_suggestions", [])),
        round_details=cast(list[dict], state.get("round_details", [])),
        exit_code=EXIT_VALIDATION_ERROR,
        decision=str(terminal_review.get("decision", "")),
        review_origin="review_report" if terminal_review else "",
        review_blocking=cast(list[str], terminal_review.get("blocking_issues", [])),
        paths=resolved_paths,
        state=state,
    )
    _archive_task_summary(task_id, paths=resolved_paths)
    _copy_outcome_file(config.outcome_file, paths=resolved_paths)
    print(f"\n  MAX ROUNDS ({config.max_rounds}) reached without approval.")
    print(f"  Last review decision: {last_decision}")
    print("  PM should re-evaluate task scope or split the task.")
    raise DispatchError("Max rounds exhausted")


def _main_loop(
    *,
    config: RunConfig,
    worktree_checked: bool = False,
    resume_from_state: dict | None = None,
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    global _stored_paths
    _stored_paths = resolved_paths
    _run_multi_round_via_subprocess(
        config=config,
        worktree_checked=worktree_checked,
        resume_from_state=resume_from_state,
        paths=resolved_paths,
    )


def _arm_session_budget_deadline(
    config: RunConfig,
    paths: LoopPaths | None = None,
) -> float | None:
    """Arm the session wallclock budget deadline (PM #3263 W-1).

    Persists ``session_deadline_at`` (epoch float, 3 decimals) into state.json
    so --single-round subprocesses can self-limit without new CLI surface.
    Returns the armed deadline, or None when the watchdog is disabled
    (session_timeout_sec <= 0).
    """
    if config.session_timeout_sec <= 0:
        return None
    resolved_paths = _resolve_paths(paths)
    budget_state = _load_state(paths=resolved_paths)
    session_deadline_at = round(time.time() + config.session_timeout_sec, 3)
    budget_state["session_deadline_at"] = session_deadline_at
    _save_state(budget_state, paths=resolved_paths)
    _feed_event(
        FEED_SESSION_BUDGET,
        data=_feed_data(
            role="orchestrator",
            session_timeout_sec=config.session_timeout_sec,
            session_deadline_at=session_deadline_at,
        ),
        paths=resolved_paths,
    )
    _log(f"Session wallclock budget armed: {config.session_timeout_sec}s (deadline={session_deadline_at})")
    return session_deadline_at


def cmd_run(
    config: RunConfig,
    single_round: bool,
    round_num: int | None,
    resume: bool = False,
    reset: bool = False,
    paths: LoopPaths | None = None,
    *,
    daemon_mode: bool = False,
) -> None:
    resolved_paths = _resolve_paths(paths)
    global _stored_paths
    _stored_paths = resolved_paths
    task_repo_root = Path(config.cwd) if config.cwd else None
    try:
        _validate_run_config(config)
        lock: _LoopLock | None = None
        repo_lock: _LoopLock | None = None
        owns_heartbeat = False
        try:
            # Lock order is fixed repo-level → loop-dir to prevent ABBA deadlock.
            # Single-round subprocesses are spawned by the parent loop which already
            # holds both locks, skip lock acquisition to avoid self-deadlock.
            # Acquisition lives inside this try so the finally below always runs:
            # a partial acquisition (repo lock held, loop-dir lock failed) must
            # still release the repo lock (B7).
            if not single_round:
                try:
                    if task_repo_root is not None:
                        repo_lock = _acquire_repo_lock(paths=resolved_paths, root=task_repo_root)
                    else:
                        repo_lock = _acquire_repo_lock(paths=resolved_paths)
                except RuntimeError as e:
                    print(f"Error: {e}", file=sys.stderr)
                    raise StateError(str(e)) from e
                try:
                    lock = _acquire_run_lock(paths=resolved_paths)
                except RuntimeError as e:
                    print(f"Error: {e}", file=sys.stderr)
                    raise StateError(str(e)) from e
            # Daemon idle: no task card and not an explicit task invocation →
            # exit cleanly BEFORE the dirty-worktree check so an idle daemon
            # never crash-loops on unrelated dirty files (PM #2747).
            if daemon_mode and not single_round and not Path(config.task_path).exists():
                _log(f"Idle: no task card at {config.task_path}; exiting cleanly (daemon mode)")
                print(
                    f"Idle: no task card found ({config.task_path}); exiting cleanly.",
                    file=sys.stderr,
                )
                return

            if reset and not single_round:
                _reset_bus()
                _sync_task_card(config.task_path, paths=resolved_paths)
            elif not single_round:
                # Still sync task card even without full reset
                _sync_task_card(config.task_path, paths=resolved_paths)

            # Single-round subprocesses are spawned by the parent loop which already
            # validated the worktree — skip redundant check to avoid duplicate warnings.
            if not single_round:
                task_scope: Iterable[str] = ()
                if daemon_mode:
                    try:
                        _, task_card, _ = _load_task_card_or_raise(str(config.task_path))
                    except (ConfigError, LoopKitError):
                        task_card = {}
                    task_scope = task_card.get("in_scope", [])
                if task_repo_root is not None:
                    _enforce_clean_worktree_or_exit(
                        allow_dirty=config.allow_dirty,
                        warn_only=daemon_mode,
                        task_scope=task_scope,
                        repo_root=task_repo_root,
                    )
                else:
                    _enforce_clean_worktree_or_exit(
                        allow_dirty=config.allow_dirty,
                        warn_only=daemon_mode,
                        task_scope=task_scope,
                    )

            if resume and single_round:
                print("Error: --resume cannot be combined with --single-round", file=sys.stderr)
                raise ValidationError("--resume cannot be combined with --single-round")

            if single_round:
                if round_num is None or round_num < 1:
                    print("Error: --single-round requires --round N (N >= 1)", file=sys.stderr)
                    raise ValidationError("--single-round requires --round N (N >= 1)")
                if config.require_heartbeat and os.environ.get("_LOOP_HEARTBEAT_OWNER") != str(os.getppid()):
                    _start_auto_dispatch_heartbeat(
                        "orchestrator", heartbeat_ttl_sec=config.heartbeat_ttl,
                        task_id=None, round_num=None,
                    )
                    owns_heartbeat = True
                _run_single_round(
                    config=config,
                    round_num=round_num,
                    single_round=single_round,
                    paths=resolved_paths,
                )
                return

            if round_num is not None:
                print("Error: --round is only valid together with --single-round", file=sys.stderr)
                raise ValidationError("--round is only valid together with --single-round")

            resume_state: dict | None = None
            if resume:
                resume_state = _load_state(paths=resolved_paths)
                _resume_handler = _dispatch_terminal_outcome(resume_state)
                if _resume_handler is _terminal_outcome_handle_resume_success:
                    _resume_handler(resume_state, config, paths=resolved_paths)
                    return
                if _resume_handler is _terminal_outcome_handle_resume_failure:
                    _resume_handler(resume_state, config, paths=resolved_paths)

            # PM #3263 W-1: arm the session wallclock budget deadline and
            # persist it through state.json so --single-round subprocesses can
            # self-limit (fast path) without any new CLI surface.
            _arm_session_budget_deadline(config, paths=resolved_paths)

            if config.require_heartbeat:
                _start_auto_dispatch_heartbeat(
                    "orchestrator", heartbeat_ttl_sec=config.heartbeat_ttl,
                    task_id=None, round_num=None,
                )
                owns_heartbeat = True
            _main_loop(
                config=config,
                worktree_checked=True,
                resume_from_state=resume_state,
                paths=resolved_paths,
            )
        finally:
            if owns_heartbeat:
                _stop_auto_dispatch_heartbeat("orchestrator")
            if lock is not None:
                lock.release()
            if repo_lock is not None:
                repo_lock.release()
    except DirtyWorktreeError:
        sys.exit(EXIT_DIRTY_WORKTREE)
    except StateError as e:
        print(f"Error: state error: {e}", file=sys.stderr)
        sys.exit(EXIT_LOCK_FAILURE)
    except DispatchError:
        sys.exit(EXIT_TIMEOUT)
    except ValidationError as e:
        print(f"Error: validation error: {e}", file=sys.stderr)
        sys.exit(EXIT_VALIDATION_ERROR)
    except ConfigError as e:
        print(f"Error: config error: {e}", file=sys.stderr)
        sys.exit(EXIT_GENERAL_ERROR)
    except LoopKitError:
        sys.exit(EXIT_GENERAL_ERROR)


# ── table-driven dispatch handler functions ────────────────────────


def _post_round_handle_terminal_success(
    state: dict,
    round_num: int,
    task_id: str,
    config: RunConfig,
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    outcome = state.get("outcome")
    _write_task_card_status(config.task_path, TASK_STATUS_DONE, paths=resolved_paths)
    _archive_task_summary(task_id, paths=resolved_paths)
    _log(f"Task terminal success via state contract at round={round_num} outcome={outcome!r}")


def _post_round_handle_awaiting_next_round(
    state: dict,
    round_num: int,
    task_id: str,
    config: RunConfig,
    paths: LoopPaths | None = None,
    *,
    fix_list: FixList | None = None,
    review: ReviewReport | None = None,
    run_id: str = "",
) -> bool:
    if (
        fix_list is not None
        and fix_list.get("task_id") == task_id
        and fix_list.get("run_id") == run_id
        and fix_list.get("round") == round_num + 1
    ):
        blocking = fix_list.get("fixes", [])
        _print_blocking_issues(blocking)
    else:
        _log(
            "State indicates changes_required, but fix_list.json is missing/stale; "
            "continuing based on state.json contract."
        )
    if review is not None:
        decision = review.get("decision")
        if decision not in (None, "changes_required"):
            _log(f"Ignoring stale review_report decision={decision!r}; state.json is authoritative.")
    return True


def _post_round_handle_fail(
    state: dict,
    round_num: int,
    task_id: str,
    config: RunConfig,
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    _fail_with_state(
        state,
        outcome="invalid_state_transition",
        message=(
            "single-round subprocess exited 0 but did not produce a valid state transition: "
            f"state={state.get('state')!r} outcome={state.get('outcome')!r} round={state.get('round')!r}"
        ),
        exit_code=EXIT_VALIDATION_ERROR,
        task_path=config.task_path,
        paths=resolved_paths,
    )


def _terminal_outcome_handle_resume_success(
    state: dict,
    config: RunConfig,
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    outcome = state.get("outcome")
    _write_task_card_status(config.task_path, TASK_STATUS_DONE, paths=resolved_paths)
    print(
        "Resume not needed: state.json already marked terminal success "
        f"(outcome={outcome!r}) for task_id={state.get('task_id')!r}."
    )


def _terminal_outcome_handle_resume_failure(
    state: dict,
    config: RunConfig,
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    outcome = state.get("outcome")
    _write_task_card_status(config.task_path, TASK_STATUS_BLOCKED, paths=resolved_paths)
    error_text = state.get("error") or "<no error details in state.json>"
    print(
        f"Error: cannot resume because state.json indicates a failed run: outcome={outcome!r} error={error_text}",
        file=sys.stderr,
    )
    print("Re-run without --resume to start a fresh run.", file=sys.stderr)
    raise ValidationError(f"Cannot resume from failed state: {outcome}")


def _terminal_outcome_handle_error(
    state: dict,
    config: RunConfig,
    paths: LoopPaths | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    outcome = state.get("outcome", "unknown")
    _write_task_card_status(config.task_path, TASK_STATUS_BLOCKED, paths=resolved_paths)
    error_text = state.get("error") or "<no error details in state.json>"
    print(
        f"Error: cannot resume from terminal error state: outcome={outcome!r} error={error_text}",
        file=sys.stderr,
    )
    raise ValidationError(f"Cannot resume from terminal error state: {outcome}")


def _noop_evidence_from_archive(
    task_id: str,
    round_num: int,
    run_id: str,
    paths: LoopPaths | None = None,
) -> dict | None:
    """P1/P2 evidence from archived round artifacts (best-effort, never raises).

    Cross-run only (CT review 2026-08-20): artifacts whose ``run_id`` equals
    the current run's ``run_id`` are excluded — same-run evidence is
    anti-correlated with "task already done" (a prior round in the same run
    got changes_required; trusting it would dodge the reviewer).

    Strength order: ``files_changed`` (STRONG) > state outcome / approved
    round_details (STRONG) > notes (MEDIUM, NOT self-certifying — see below).
    """
    resolved_paths = _resolve_paths(paths)
    rounds = _archive_rounds_for_task(task_id, paths=resolved_paths)
    for r in rounds:
        for artifact_name in ("work_report", "state"):
            try:
                payload = _load_archived_round_artifact(task_id, r, artifact_name, paths=resolved_paths)
            except Exception:
                # Best-effort (CT review): malformed/corrupt archives must never
                # introduce a new failure mode; skip the artifact.
                continue
            if not isinstance(payload, dict):
                continue
            artifact_run_id = _normalize_run_id(payload.get("run_id"))
            if run_id is not None and artifact_run_id == run_id:
                # Same-run artifacts (any round) never count as evidence.
                continue
            if artifact_name == "work_report":
                files_changed = payload.get("files_changed")
                if isinstance(files_changed, list) and any(isinstance(entry, str) and entry for entry in files_changed):
                    return {
                        "source": "archive_work_report",
                        "round": r,
                        "run_id": artifact_run_id,
                        "detail": "files_changed non-empty",
                    }
                continue
            # artifact_name == "state"
            outcome = payload.get("outcome")
            if outcome in _TERMINAL_SUCCESS_OUTCOMES:
                return {
                    "source": "archive_state",
                    "round": r,
                    "run_id": artifact_run_id,
                    "detail": f"outcome={outcome}",
                }
            round_details = payload.get("round_details")
            if isinstance(round_details, list):
                for item in round_details:
                    if not isinstance(item, dict):
                        continue
                    if item.get("review_decision") == "approve":
                        return {
                            "source": "archive_state",
                            "round": r,
                            "run_id": artifact_run_id,
                            "detail": "round_details review_decision=approve",
                        }
    # Notes-only evidence never self-certifies (CT review): a cross-run noop
    # report (notes="already done") must not become evidence in a later run,
    # otherwise a zero-work task reaches done via repeated noops. Notes
    # therefore require corroboration by a STRONG hit — and since strong hits
    # return above, any notes-only archive yields no verdict here.
    return None


def _noop_evidence_from_round_details(state: dict, round_num: int, run_id: str) -> dict | None:
    """P3 evidence from in-memory round_details (cross-run carry-forward).

    Only entries from a *different round* whose recorded ``run_id`` differs
    from the current run count. Entries without a ``run_id`` field cannot be
    proven cross-run and are excluded (safe side). Only an explicit
    ``review_decision == "approve"`` is decisive — worker_notes alone is not
    (same self-certification concern as P1 notes).
    """
    for item in state.get("round_details", []):
        if not isinstance(item, dict):
            continue
        if item.get("round") == round_num:
            continue
        item_run_id = _normalize_run_id(item.get("run_id"))
        if run_id is not None and item_run_id == run_id:
            continue
        if item.get("review_decision") == "approve":
            return {
                "source": "round_details",
                "round": item.get("round"),
                "run_id": item_run_id,
                "detail": "review_decision=approve",
            }
    return None


def _resolve_noop_evidence(
    state: dict,
    task_id: str,
    round_num: int,
    run_id: str,
    paths: LoopPaths | None = None,
) -> dict | None:
    """Resolve no-change evidence: archive first, then in-memory round details."""
    evidence = _noop_evidence_from_archive(task_id, round_num, run_id, paths=paths)
    if evidence is not None:
        return evidence
    return _noop_evidence_from_round_details(state, round_num, run_id)


# Keep in sync with project_management/src/auto_task/bridge.py
# _LONG_ARTIFACT_FORMATS (bridge.py:37). Doc-type formats whose workers may
# deliver non-repo artifacts (PM DB records, reports, ...). Used ONLY as the
# eligibility gate for work-report tests readback evidence — NOT for timeout
# classification (that is the PM-side semantics).
_DOC_EVIDENCE_OUTPUT_FORMATS: tuple[str, ...] = ("doc", "report", "slides", "analysis", "summary")


def _resolve_work_tests_evidence(
    work: WorkReport,
    output_format: str,
) -> dict | None:
    """Resolve work-report tests as verification-readback evidence (PM #3409).

    Eligibility is fail-closed (#2911 red line: notes never count):
      * ``output_format`` (case-insensitive) must be a doc-type format;
      * ``work["tests"]`` must be a non-empty list;
      * every entry must be a dict with non-empty ``name``, non-empty
        ``output`` and ``result == "pass"`` — a bare {"result": "pass"}
        carries no readback anchor and is NOT evidence (Red-Team F-1).
    Returns {"source": "work_tests", "detail": ..., "tests": [names]} with
    test *names only* persisted (free-text output stays out of state/summary,
    Red-Team F-8). Returns None for any ineligible shape.
    """
    fmt = str(output_format or "code").lower()
    if fmt not in _DOC_EVIDENCE_OUTPUT_FORMATS:
        return None
    tests = work.get("tests")
    if not isinstance(tests, list) or not tests:
        return None
    names: list[str] = []
    for item in tests:
        if not isinstance(item, dict):
            return None
        name = item.get("name")
        output = item.get("output")
        if not isinstance(name, str) or not name.strip():
            return None
        if not isinstance(output, str) or not output.strip():
            return None
        if item.get("result") != "pass":
            return None
        names.append(name.strip())
    return {
        "source": "work_tests",
        "detail": f"verification readback evidence: {len(names)}/{len(names)} tests passed",
        "tests": names,
    }


def _git_toplevel() -> Path:
    """Best-effort git repository root; falls back to ``ROOT`` when unavailable."""
    try:
        toplevel = _git("rev-parse", "--show-toplevel")
    except (RuntimeError, ValidationError):
        return ROOT
    try:
        return Path(toplevel).resolve(strict=False)
    except OSError:
        return Path(toplevel)


def _resolve_external_output_evidence(
    work: WorkReport,
    paths: LoopPaths | None = None,
) -> dict | None:
    """Verify out-of-repo ``output_files`` as current-round change evidence.

    A worker may produce artifacts outside the repository (reports, generated
    data, etc.) that ``git diff`` cannot see. Such files still represent real
    work, so a round that otherwise looks like a noop must not be judged as one
    when declared output files actually exist on disk.

    In-repo entries are ignored here — they are already accounted for through
    ``files_changed`` / git diff. Declared-but-missing entries are skipped with
    a warning and never count as evidence.
    """
    resolved_paths = _resolve_paths(paths)
    raw_output_files = work.get("output_files")
    if not isinstance(raw_output_files, list):
        return None
    entries = [entry for entry in raw_output_files if isinstance(entry, str) and entry.strip()]
    if not entries:
        return None
    repo_root = _git_toplevel()
    verified: list[str] = []
    for raw in entries:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = ROOT / candidate
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            resolved = candidate
        try:
            resolved.relative_to(repo_root)
        except ValueError:
            pass
        else:
            # In-repo file: handled by git diff accounting, not external evidence.
            continue
        if resolved.is_file():
            verified.append(str(resolved))
        else:
            _log(
                f"Warning: declared output_files entry does not exist; ignored (not evidence): {raw}",
                paths=resolved_paths,
            )
    if not verified:
        return None
    return {
        "source": "external_output_files",
        "detail": "verified out-of-repo output files: " + ", ".join(verified),
        "files": verified,
    }


def _single_round_handle_worker_noop(
    state: dict,
    work: WorkReport,
    task_id: str,
    round_num: int,
    run_id: str,
    base_sha: str,
    head_sha: str,
    config: RunConfig,
    paths: LoopPaths | None = None,
    cleanup_fn: Callable[[], None] | None = None,
    archive_fn: Callable[[], None] | None = None,
    task_card: dict | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    noop_message = (
        "Worker reported no code changes after immutable ref resolution: "
        f"head_sha == base_sha ({head_sha}). task_id={task_id} round={round_num}"
    )
    external_evidence = _resolve_external_output_evidence(work, resolved_paths)
    tests_evidence = _resolve_work_tests_evidence(work, str((task_card or {}).get("output_format", "code")))
    historical_evidence = (
        _resolve_noop_evidence(state, task_id, round_num, run_id, resolved_paths)
        if (config.worker_noop_as_error and config.worker_noop_evidence_gating)
        else None
    )
    evidence = external_evidence or tests_evidence or historical_evidence
    take_success = (not config.worker_noop_as_error) or evidence is not None
    round_detail = {
        "round": round_num,
        "started_at": state.get("started_at"),
        "run_id": run_id,
        "worker_notes": work.get("notes", ""),
        "tests_summary": _tests_summary(work.get("tests", [])),
        "review_decision": "skipped_no_change_evidence" if evidence is not None else "skipped_no_change",
        "round_outcome": "no_change_success" if take_success else "validation_failure",
    }
    unattributed = _state_scope_workspace_unattributed(state)
    if unattributed:
        round_detail["scope_workspace_unattributed"] = unattributed
    if evidence is not None:
        round_detail["no_change_evidence"] = evidence
    round_details = [
        item
        for item in state.get("round_details", [])
        if not (isinstance(item, dict) and item.get("round") == round_num)
    ]
    round_details.append(round_detail)
    state["round_details"] = round_details
    if config.worker_noop_as_error and evidence is None:
        _write_round_summary(
            task_id=task_id,
            run_id=run_id,
            outcome="validation_failure",
            round_num=round_num,
            base_sha=base_sha,
            head_sha=head_sha,
            files_changed=cast(list[str], work.get("files_changed", [])),
            review_non_blocking=[],
            round_details=cast(list[dict], state.get("round_details", [])),
            review_blocking=[noop_message],
            exit_code=EXIT_VALIDATION_ERROR,
            worker_notes=str(work.get("notes", "")),
            paths=resolved_paths,
            state=state,
        )
        raise ValidationError(noop_message + " (evidence gating enabled but no historical evidence found)")

    _apply_state_transition(
        state,
        trigger=STATE_TRIGGER_WORKER_NO_CHANGE_SUCCESS,
        paths=resolved_paths,
        updates={"head_sha": head_sha},
        archive_before_save=archive_fn,
    )
    _write_task_card_status(config.task_path, TASK_STATUS_DONE, paths=resolved_paths)
    knowledge_noop = _extract_knowledge_from_round(work, None)
    _write_round_summary(
        task_id=task_id,
        run_id=run_id,
        outcome="no_change_success",
        round_num=round_num,
        base_sha=base_sha,
        head_sha=head_sha,
        files_changed=cast(list[str], work.get("files_changed", [])),
        review_non_blocking=[],
        round_details=cast(list[dict], state.get("round_details", [])),
        decision="skipped_no_change",
        worker_notes=str(work.get("notes", "")),
        knowledge_updates=knowledge_noop,
        paths=resolved_paths,
        state=state,
    )
    _persist_knowledge_updates(knowledge_noop, paths=resolved_paths)
    _archive_task_summary(task_id, paths=resolved_paths)
    feed_payload = _feed_data(
        task_id=task_id,
        round_num=round_num,
        role="orchestrator",
        decision="skipped_no_change",
        outcome="no_change_success",
    )
    if evidence is not None:
        feed_payload["no_change_evidence"] = evidence
    _feed_event(
        FEED_ROUND_COMPLETE,
        data=feed_payload,
    )
    _log(f"No-change success accepted. head_sha={head_sha}")
    print(f"  Worker no-change success: {head_sha[:8]}")
    if cleanup_fn is not None:
        cleanup_fn()


def _single_round_handle_review_approved(
    state: dict,
    work: WorkReport,
    review: ReviewReport,
    task_id: str,
    round_num: int,
    run_id: str,
    base_sha: str,
    head_sha: str,
    config: RunConfig,
    paths: LoopPaths | None = None,
    cleanup_fn: Callable[[], None] | None = None,
    archive_fn: Callable[[], None] | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    decision = str(review["decision"])
    try:
        _update_knowledge_on_approval(task_id, round_num, run_id=run_id, paths=resolved_paths)
    except OSError as e:
        _log(f"Warning: failed to update knowledge context on approval: {e}")
    _apply_state_transition(
        state,
        trigger=STATE_TRIGGER_REVIEWER_APPROVED,
        paths=resolved_paths,
        archive_before_save=archive_fn,
    )
    _write_task_card_status(config.task_path, TASK_STATUS_DONE, paths=resolved_paths)
    knowledge = _extract_knowledge_from_round(work, review)
    # PM #3263 T3.1: budget block is observation-only and written only when
    # budgets are enabled or the card carries an explicit mode.
    terminal_card = _load_task_card(str(resolved_paths.task_card))
    terminal_task_mode = _task_mode_from_card(terminal_card)
    terminal_budget = _summary_budget_block(
        config=config,
        state=state,
        work=work,
        task_mode=terminal_task_mode,
    )
    print(f"\n{'=' * 60}")
    print(f"  APPROVED at round {round_num}")
    print(f"  base: {base_sha[:8]}  head: {head_sha[:8]}")
    print(f"{'=' * 60}")
    _write_round_summary(
        task_id=task_id,
        run_id=run_id,
        outcome="approved",
        round_num=round_num,
        base_sha=base_sha,
        head_sha=head_sha,
        files_changed=cast(list[str], work.get("files_changed", [])),
        review_non_blocking=cast(list[str], review.get("non_blocking_suggestions", [])),
        round_details=cast(list[dict], state.get("round_details", [])),
        decision=decision,
        review_origin="review_report",
        worker_notes=str(work.get("notes", "")),
        duration_ms=int(work.get("duration_ms", 0)),
        knowledge_updates=knowledge,
        budget=terminal_budget,
        paths=resolved_paths,
        state=state,
    )
    _archive_task_summary(task_id, paths=resolved_paths)
    _persist_knowledge_updates(knowledge, paths=resolved_paths)
    _log("Task approved. Summary written to .loop/summary.json")
    _feed_event(
        FEED_ROUND_COMPLETE,
        data=_feed_data(
            task_id=task_id,
            round_num=round_num,
            role="orchestrator",
            decision=decision,
            outcome="approved",
        ),
    )
    if cleanup_fn is not None:
        cleanup_fn()


def _single_round_handle_changes_required(
    state: dict,
    work: WorkReport,
    review: ReviewReport,
    task_id: str,
    round_num: int,
    run_id: str,
    base_sha: str,
    head_sha: str,
    config: RunConfig,
    paths: LoopPaths | None = None,
    cleanup_fn: Callable[[], None] | None = None,
    archive_fn: Callable[[], None] | None = None,
) -> None:
    resolved_paths = _resolve_paths(paths)
    decision = str(review["decision"])
    raw_blocking = review.get("blocking_issues", [])
    blocking = raw_blocking if isinstance(raw_blocking, list) else []
    blocking_items = cast(list[ReviewIssue], [item for item in blocking if isinstance(item, dict)])
    fix_list: FixList = {
        "task_id": task_id,
        "run_id": run_id,
        "round": round_num + 1,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "fixes": blocking_items,
        "prior_round_notes": work.get("notes", ""),
        "prior_review_non_blocking": review.get("non_blocking_suggestions", []),
    }
    _archive_bus_file(resolved_paths.fix_list, task_id, round_num, "fix_list")
    resolved_paths.fix_list.write_text(
        json.dumps(fix_list, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _prepare_bus_file(resolved_paths.work_report, task_id, round_num, "work_report", run_id=run_id)
    _print_blocking_issues(blocking_items)
    print(f"  Fix list written to {resolved_paths.fix_list}")
    _feed_event(
        FEED_ROUND_COMPLETE,
        data=_feed_data(
            task_id=task_id,
            round_num=round_num,
            role="orchestrator",
            decision=decision,
            outcome="changes_required",
            next_round=round_num + 1,
        ),
    )
    retry_updates: dict[str, object] = {"round_details": cast(list[dict], state.get("round_details", []))}
    retry_head_sha = str(state.get("head_sha", "")).strip()
    if retry_head_sha:
        retry_updates["head_sha"] = retry_head_sha
    _apply_state_transition(
        state,
        trigger=STATE_TRIGGER_REVIEWER_CHANGES_REQUIRED,
        paths=resolved_paths,
        updates=retry_updates,
        archive_before_save=archive_fn,
    )
    if cleanup_fn is not None:
        cleanup_fn()


# ── dispatch table population ─────────────────────────────────────


def _dispatch_post_round(
    state: dict,
    round_num: int,
    normalized_state_name: str,
) -> Callable[..., None]:
    for (state_name, condition_fn), handler_fn in _POST_ROUND_DISPATCH.items():
        if state_name == normalized_state_name and condition_fn(state, round_num):
            return handler_fn
    return _post_round_handle_fail


def _dispatch_terminal_outcome(state: dict) -> Callable[..., None]:
    outcome = state.get("outcome")
    if outcome is not None:
        handler = _TERMINAL_OUTCOME_HANDLERS.get(outcome)
        if handler is not None:
            return handler
    normalized = _normalized_state_name_from_persisted(state)
    if normalized == STATE_DONE and outcome in _TERMINAL_SUCCESS_OUTCOMES:
        return _terminal_outcome_handle_resume_success
    if normalized == STATE_DONE and outcome not in _TERMINAL_SUCCESS_OUTCOMES:
        return _terminal_outcome_handle_resume_failure
    return _terminal_outcome_handle_error


def _dispatch_single_round_phase(
    phase: str,
    decision: str,
) -> Callable[..., None] | None:
    return _SINGLE_ROUND_PHASE_HANDLERS.get((phase, decision))


def _is_post_round_terminal_success(state: dict, round_num: int) -> bool:
    normalized = _normalized_state_name_from_persisted(state)
    return normalized == STATE_DONE and state.get("outcome") in _TERMINAL_SUCCESS_OUTCOMES


def _is_post_round_awaiting_next(state: dict, round_num: int) -> bool:
    normalized = _normalized_state_name_from_persisted(state)
    return normalized == STATE_AWAITING_WORK and state.get("round") == round_num + 1


def _is_terminal_resume_success(state: dict, round_num: int) -> bool:
    normalized = _normalized_state_name_from_persisted(state)
    return normalized == STATE_DONE and state.get("outcome") in _TERMINAL_SUCCESS_OUTCOMES


def _is_terminal_resume_failure(state: dict, round_num: int) -> bool:
    normalized = _normalized_state_name_from_persisted(state)
    return normalized == STATE_DONE and state.get("outcome") not in _TERMINAL_SUCCESS_OUTCOMES


_STATE_HANDLERS.update(
    {
        STATE_IDLE: _run_multi_round_via_subprocess,
        STATE_AWAITING_WORK: _run_single_round,
        STATE_AWAITING_REVIEW: _run_single_round,
        STATE_DONE: _run_multi_round_via_subprocess,
    }
)

_POST_ROUND_DISPATCH.update(
    {
        (STATE_DONE, _is_post_round_terminal_success): _post_round_handle_terminal_success,
        (STATE_AWAITING_WORK, _is_post_round_awaiting_next): _post_round_handle_awaiting_next_round,
    }
)

_TERMINAL_OUTCOME_HANDLERS.update(
    {
        "approved": _terminal_outcome_handle_resume_success,
        "no_change_success": _terminal_outcome_handle_resume_success,
        "terminal_error": _terminal_outcome_handle_error,
    }
)

_SINGLE_ROUND_PHASE_HANDLERS.update(
    {
        ("reviewer", "approve"): _single_round_handle_review_approved,
        ("reviewer", "changes_required"): _single_round_handle_changes_required,
        ("worker", "no_change_success"): _single_round_handle_worker_noop,
    }
)


def _package_version() -> str:
    """Installed distribution version, with a source-tree fallback.

    ATR acceptance gates execute modules straight from ``src/`` (no installed
    metadata), where ``importlib.metadata.version`` raises. Delegating to
    ``loop_kit.__version__`` keeps a single version source: it already reads
    ``pyproject.toml`` in that case. Import is local because ``loop_kit``
    imports this module.
    """
    try:
        return importlib.metadata.version("agent-task-runner")
    except importlib.metadata.PackageNotFoundError:
        from loop_kit import __version__ as package_version

        return package_version


# ── CLI ─────────────────────────────────────────────────────────────
def main() -> None:
    parser = argparse.ArgumentParser(
        description="PM-driven review loop orchestrator",
    )
    parser.add_argument(
        "--version",
        action="version",
        # One source of truth: `loop_kit.__version__` already falls back to
        # pyproject.toml when running from `src/` without installed metadata.
        version=f"%(prog)s {_package_version()}",
    )
    parser.add_argument(
        "--dsh-selfcheck",
        action="store_true",
        help=(
            "Print the pinned/actual dsh build + profile and exit: 0 on match, "
            "non-zero on drift (PM #5503). Combine with --expect to assert the pin."
        ),
    )
    parser.add_argument(
        "--expect",
        default=None,
        metavar="VERSION",
        help=(
            "With --dsh-selfcheck: assert that this checkout pins VERSION "
            "(exit 0 only when the pin declaration matches)"
        ),
    )
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument(
        "--loop-dir",
        default=".loop",
        help="Loop bus directory (relative values resolve from repo root)",
    )
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("init", parents=[shared], help="Create loop directory structure")
    sub.add_parser("index", parents=[shared], help="Generate offline module map for src/loop_kit")

    status_p = sub.add_parser("status", parents=[shared], help="Show current loop state")
    status_p.add_argument(
        "--tree",
        action="store_true",
        help="Render task dependency tree and blocked reasons from task_card.json",
    )
    status_p.add_argument(
        "--dependency-map",
        action="store_true",
        help="Show internal dependency map diagnostics for dispatch/session/file-bus/state",
    )
    status_p.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON (for AOM/PM polling)",
    )
    status_p.add_argument(
        "--outcome-only",
        action="store_true",
        help="With --json: if task is terminal, output only {outcome} for quick AOM checks",
    )

    health_p = sub.add_parser("health", parents=[shared], help="Show worker/reviewer heartbeat health")
    health_p.add_argument(
        "--ttl", type=int, default=DEFAULT_HEARTBEAT_TTL_SEC, help="Heartbeat freshness threshold in seconds"
    )
    metrics_p = sub.add_parser(
        "dispatch-metrics",
        parents=[shared],
        help="Summarize dispatch phase latency metrics from .loop/logs/feed.jsonl",
    )
    metrics_p.add_argument("--task-id", default=None, help="Filter by task_id")
    metrics_p.add_argument("--role", choices=_DISPATCH_PHASE_ROLE_CHOICES, default="all", help="Filter by role")

    hb_p = sub.add_parser("heartbeat", parents=[shared], help="Write role heartbeat continuously")
    hb_p.add_argument("--role", choices=["worker", "reviewer"], required=True)
    hb_p.add_argument("--interval", type=int, default=5, help="Heartbeat write interval in seconds")

    diff_p = sub.add_parser("extract-diff", parents=[shared], help="Print git diff between two commits")
    diff_p.add_argument("base")
    diff_p.add_argument("head")

    rounds_diff_p = sub.add_parser("diff", parents=[shared], help="Diff archived round artifacts")
    rounds_diff_p.add_argument("--task-id", required=True, help="Task ID archive key (e.g. T-604)")
    rounds_diff_p.add_argument(
        "--base-round",
        required=True,
        type=_parse_positive_int_arg,
        help="Base archive round number (>=1)",
    )
    rounds_diff_p.add_argument(
        "--head-round",
        required=True,
        type=_parse_positive_int_arg,
        help="Head archive round number (>=1)",
    )
    rounds_diff_p.add_argument(
        "--artifact",
        choices=["all", *_ROUND_ARTIFACT_NAMES],
        default="all",
        help="Artifact to diff (default: all)",
    )

    report_p = sub.add_parser("report", parents=[shared], help="Summarize task state and archived round outcomes")
    report_p.add_argument("--task-id", default=None, help="Task ID (defaults to state.json task_id)")
    report_p.add_argument(
        "--format",
        dest="report_format",
        choices=["json", "markdown"],
        default="json",
        help="Output format (default: json)",
    )

    archive_p = sub.add_parser("archive", parents=[shared], help="List or restore archived bus files")
    archive_p.add_argument("--task-id", required=True, help="Task ID archive key (e.g. T-604)")
    archive_p.add_argument(
        "--restore",
        help="Archive file stem/name to restore into current loop dir (e.g. r1_work_report)",
    )

    knowledge_p = sub.add_parser("knowledge", parents=[shared], help="Manage built-in defaults knowledge JSONL files")
    knowledge_sub = knowledge_p.add_subparsers(dest="knowledge_cmd")
    knowledge_list_p = knowledge_sub.add_parser("list", help="List facts/pitfalls/patterns from defaults JSONL files")
    knowledge_list_p.add_argument("--category", help="Filter rows by category value")
    knowledge_add_p = knowledge_sub.add_parser("add", help="Append a pattern entry to defaults/patterns.jsonl")
    knowledge_add_p.add_argument("--pattern", required=True, help="Pattern text")
    knowledge_add_p.add_argument("--category", required=True, help="Pattern category")
    knowledge_add_p.add_argument(
        "--confidence",
        required=True,
        type=_parse_confidence_arg,
        help="Confidence score between 0 and 1",
    )
    knowledge_add_p.add_argument("--source", required=True, help="Source/origin label")
    knowledge_prune_p = knowledge_sub.add_parser(
        "prune",
        help="Remove defaults entries with source_version older than N days",
    )
    knowledge_prune_p.add_argument(
        "--older-than",
        required=True,
        type=_parse_non_negative_int_arg,
        help="Remove entries older than this many days",
    )
    knowledge_sub.add_parser("dedupe", help="Deduplicate defaults knowledge files and report removals")
    knowledge_benchmark_p = knowledge_sub.add_parser(
        "benchmark",
        help="Run local retrieval latency benchmark for knowledge lookup",
    )
    knowledge_benchmark_p.add_argument("--query", required=True, help="Benchmark query text")
    knowledge_benchmark_p.add_argument(
        "--iterations",
        type=_parse_positive_int_arg,
        default=30,
        help="Number of measured retrieval iterations (default: 30)",
    )
    knowledge_search_p = knowledge_sub.add_parser("search", help="Search knowledge base by keyword query")
    knowledge_search_p.add_argument("query", help="Search query text")
    knowledge_search_p.add_argument(
        "--limit",
        type=_parse_positive_int_arg,
        default=10,
        help="Maximum results to return (default: 10)",
    )
    knowledge_search_p.add_argument(
        "--min-score",
        type=int,
        default=0,
        help="Minimum keyword score to include (default: 0)",
    )
    knowledge_sub.add_parser("stats", help="Print knowledge base summary counts")
    knowledge_sub.add_parser("reindex", help="Drop and rebuild knowledge SQLite FTS index")

    dep_p = sub.add_parser("dep", parents=[shared], help="Show task dependency graph and blocked tasks")
    dep_sub = dep_p.add_subparsers(dest="dep_cmd")
    dep_graph_p = dep_sub.add_parser("graph", help="Show Mermaid dependency DAG")
    dep_graph_p.add_argument("task_ref", nargs="?", default=None, help="Task ID (default: active task)")
    dep_sub.add_parser("blocked", help="List blocked dependencies for active task")

    sub.add_parser("config", parents=[shared], help="Show current effective configuration")
    sub.add_parser(
        "check-dsh",
        parents=[shared],
        help="Verify the actual dsh build + profile against the configured target (PM #5503)",
    )
    sub.add_parser("session", parents=[shared], help="Show session state and resume policy")

    run_p = sub.add_parser("run", parents=[shared], help="Run the full PM-controlled review loop")
    run_p.add_argument("task_ref", nargs="?", default=None, help="Task ID (e.g. T-601) or path to task card JSON")
    run_p.add_argument("--task", default=None, help="Path to task card JSON (overrides positional task_ref)")
    run_p.add_argument("--max-rounds", type=int, default=None, help="Maximum review rounds (default: 3)")
    run_p.add_argument("--timeout", type=int, default=None, help="Per-phase timeout in seconds (0=unlimited)")
    run_p.add_argument(
        "--require-heartbeat", action=argparse.BooleanOptionalAction, default=None,
        help="Require fresh worker/reviewer heartbeat while waiting (default: disabled)"
    )
    run_p.add_argument("--heartbeat-ttl", type=int, default=None, help="Heartbeat freshness threshold in seconds")
    run_p.add_argument(
        "--auto-dispatch",
        action="store_true",
        default=None,
        help="Automatically invoke worker/reviewer backends each round",
    )
    run_p.add_argument(
        "--dispatch-backend",
        choices=[DISPATCH_BACKEND_NATIVE],
        default=None,
        help="Dispatch transport: native subprocess calls",
    )
    run_p.add_argument("--worker-backend", default=None, help="Backend used for auto worker dispatch (native mode)")
    run_p.add_argument(
        "--reviewer-backend",
        default=None,
        help="Backend used for auto reviewer dispatch (native mode)",
    )
    run_p.add_argument(
        "--dispatch-timeout",
        type=int,
        default=None,
        help="Per-dispatch timeout in seconds (default: 0, 0=unlimited)",
    )
    run_p.add_argument(
        "--dispatch-retries",
        type=int,
        default=None,
        help="Retry count for non-zero dispatch exits (default: 2)",
    )
    run_p.add_argument(
        "--dispatch-retry-base-sec",
        type=int,
        default=None,
        help="Base retry backoff seconds (default: 5, max delay: 60)",
    )
    run_p.add_argument(
        "--max-session-rounds",
        type=int,
        default=None,
        help="Max rounds to reuse one backend session before rotating (0 disables rotation)",
    )
    run_p.add_argument(
        "--max-parallel-workers",
        type=int,
        default=None,
        help=(
            "Maximum concurrent lane workers per ready stage "
            f"(default: {DEFAULT_MAX_PARALLEL_WORKERS}, safe cap: {DEFAULT_MAX_PARALLEL_WORKERS_CAP})"
        ),
    )
    run_p.add_argument(
        "--aggressive-parallelism",
        action="store_true",
        default=None,
        help=f"Allow --max-parallel-workers above safe cap ({DEFAULT_MAX_PARALLEL_WORKERS_CAP})",
    )
    run_p.add_argument(
        "--artifact-timeout",
        type=int,
        default=None,
        help="Post-dispatch artifact timeout in seconds (default: 90)",
    )
    run_p.add_argument(
        "--worker-noop-as-error",
        action="store_true",
        default=None,
        help="Treat worker no-change submissions (head==base) as validation failures (default)",
    )
    run_p.add_argument(
        "--worker-noop-as-success",
        action="store_true",
        default=None,
        help="Treat worker no-change submissions (head==base) as terminal success and skip reviewer",
    )
    run_p.add_argument(
        "--worker-noop-evidence-gating",
        action="store_true",
        default=None,
        help="Enable evidence gating on the default no-change failure path (default)",
    )
    run_p.add_argument(
        "--worker-noop-no-evidence-gating",
        action="store_true",
        default=None,
        help="Disable evidence gating; no-change without --worker-noop-as-success always fails",
    )
    run_p.add_argument("--single-round", action="store_true", help="Run exactly one round and exit")
    run_p.add_argument("--round", type=int, help="Round number for --single-round mode")
    run_p.add_argument("--allow-dirty", action="store_true", help="Allow run to start with dirty tracked git files")
    run_p.add_argument(
        "--clean-stale",
        action="store_true",
        help="Force-clean stale state.json and bus files from crashed runs",
    )
    run_p.add_argument(
        "--cwd",
        default=None,
        help="Working directory for task execution (default: repo root). AOM sets this to the provisioned worktree.",
    )
    run_p.add_argument(
        "--outcome-file",
        default=None,
        help="Copy summary.json to this path after completion (for machine consumption by AOM/PM)",
    )
    run_p.add_argument("--resume", action="store_true", help="Resume from .loop/state.json contract")
    run_p.add_argument("--reset", action="store_true", help="Reset stale bus files before running (default: off)")
    run_p.add_argument("--verbose", action="store_true", help="Stream full backend stdout lines during auto-dispatch")

    args = parser.parse_args()
    if args.dsh_selfcheck or (args.expect is not None and args.expect.strip()):
        # `--dsh-selfcheck` / `--expect` are standalone gates: no subcommand, no
        # bus-file side effects, readable from a plain `python3 src/loop_kit/dispatch.py`.
        sys.exit(cmd_dsh_selfcheck(expect=args.expect, paths=_resolve_paths()))
    # PM #5503: unconditional startup banner (actual build + profile) and, when
    # this invocation would run the dsh channel, a hard stop on drift.
    gate_exit = _startup_dsh_gate(args, paths=_resolve_paths())
    if gate_exit is not None:
        sys.exit(gate_exit)
    if args.cmd is None:
        parser.print_help()
        return
    try:
        resolved_paths = _configure_loop_paths(args.loop_dir)
        if args.cmd == "init":
            cmd_init(paths=resolved_paths)
        elif args.cmd == "index":
            cmd_index(paths=resolved_paths)
        elif args.cmd == "status":
            cmd_status(
                tree=bool(args.tree),
                dependency_map=bool(args.dependency_map),
                paths=resolved_paths,
                json_output=bool(args.json),
                outcome_only=bool(args.outcome_only),
            )
        elif args.cmd == "config":
            cmd_config()
        elif args.cmd == "check-dsh":
            sys.exit(cmd_check_dsh(paths=resolved_paths))
        elif args.cmd == "session":
            cmd_session()
        elif args.cmd == "health":
            cmd_health(args.ttl)
        elif args.cmd == "dispatch-metrics":
            cmd_dispatch_metrics(task_id=args.task_id, role=args.role)
        elif args.cmd == "heartbeat":
            cmd_heartbeat(args.role, args.interval, paths=resolved_paths)
        elif args.cmd == "extract-diff":
            cmd_extract_diff(args.base, args.head)
        elif args.cmd == "diff":
            cmd_diff(
                args.task_id,
                args.base_round,
                args.head_round,
                artifact=args.artifact,
            )
        elif args.cmd == "report":
            cmd_report(args.task_id, output_format=args.report_format)
        elif args.cmd == "archive":
            cmd_archive(args.task_id, args.restore)
        elif args.cmd == "knowledge":
            if args.knowledge_cmd == "list":
                cmd_knowledge_list(args.category)
            elif args.knowledge_cmd == "add":
                cmd_knowledge_add(args.pattern, args.category, args.confidence, args.source)
            elif args.knowledge_cmd == "prune":
                cmd_knowledge_prune(args.older_than)
            elif args.knowledge_cmd == "dedupe":
                cmd_knowledge_dedupe()
            elif args.knowledge_cmd == "benchmark":
                cmd_knowledge_benchmark(args.query, args.iterations)
            elif args.knowledge_cmd == "search":
                cmd_knowledge_search(args.query, args.limit, args.min_score)
            elif args.knowledge_cmd == "stats":
                cmd_knowledge_stats()
            elif args.knowledge_cmd == "reindex":
                cmd_knowledge_reindex()
            else:
                knowledge_p.print_help()
                raise ValidationError("knowledge subcommand required")
        elif args.cmd == "dep":
            if args.dep_cmd == "graph":
                cmd_dep_graph(args.task_ref if hasattr(args, "task_ref") else None)
            elif args.dep_cmd == "blocked":
                cmd_dep_blocked()
            else:
                dep_p.print_help()
                raise ValidationError("dep subcommand required")
        elif args.cmd == "run":
            resolved_paths = _resolve_paths()
            file_cfg = _load_config(paths=resolved_paths)
            env_cfg = _load_env_config()
            # Resolve task path: --task > positional task_ref > config > default
            raw_ref = args.task if args.task is not None else args.task_ref
            daemon_mode = raw_ref is None
            task_path = _resolve_task_path(raw_ref) or str(resolved_paths.task_card)

            def _cfg_val(cli_val, config_key, builtin_default):
                """CLI arg > env var > config file > builtin default."""
                if cli_val is not None:
                    return cli_val
                env_value = env_cfg.get(config_key)
                if env_value is not None:
                    return env_value
                file_value = file_cfg.get(config_key)
                return file_value if file_value is not None else builtin_default

            auto_dispatch_cli = True if args.auto_dispatch else None
            worker_noop_as_error_cli: bool | None = None
            if args.worker_noop_as_error and args.worker_noop_as_success:
                raise ValidationError("--worker-noop-as-error and --worker-noop-as-success are mutually exclusive")
            if args.worker_noop_as_error:
                worker_noop_as_error_cli = True
            elif args.worker_noop_as_success:
                worker_noop_as_error_cli = False
            worker_noop_evidence_gating_cli: bool | None = None
            if args.worker_noop_evidence_gating and args.worker_noop_no_evidence_gating:
                raise ValidationError(
                    "--worker-noop-evidence-gating and --worker-noop-no-evidence-gating are mutually exclusive"
                )
            if args.worker_noop_evidence_gating:
                worker_noop_evidence_gating_cli = True
            elif args.worker_noop_no_evidence_gating:
                worker_noop_evidence_gating_cli = False
            config = RunConfig(
                task_path=_coerce_str_config(task_path, field_name="task_path"),
                max_rounds=_coerce_int_config(
                    _cfg_val(args.max_rounds, "max_rounds", DEFAULT_MAX_ROUNDS),
                    field_name="max_rounds",
                    minimum=1,
                ),
                timeout=_coerce_int_config(_cfg_val(args.timeout, "timeout", 0), field_name="timeout", minimum=0),
                require_heartbeat=_coerce_bool_config(
                    _cfg_val(args.require_heartbeat, "require_heartbeat", False), field_name="require_heartbeat"
                ),
                heartbeat_ttl=_coerce_int_config(
                    _cfg_val(args.heartbeat_ttl, "heartbeat_ttl", DEFAULT_HEARTBEAT_TTL_SEC),
                    field_name="heartbeat_ttl",
                    minimum=0,
                ),
                auto_dispatch=_coerce_bool_config(
                    _cfg_val(auto_dispatch_cli, "auto_dispatch", False),
                    field_name="auto_dispatch",
                ),
                dispatch_backend=_coerce_str_config(
                    _cfg_val(args.dispatch_backend, "dispatch_backend", DEFAULT_DISPATCH_BACKEND),
                    field_name="dispatch_backend",
                ),
                worker_backend=_coerce_str_config(
                    _cfg_val(args.worker_backend, "worker_backend", DEFAULT_WORKER_BACKEND),
                    field_name="worker_backend",
                ),
                reviewer_backend=_coerce_str_config(
                    _cfg_val(args.reviewer_backend, "reviewer_backend", DEFAULT_REVIEWER_BACKEND),
                    field_name="reviewer_backend",
                ),
                backend_preference=_coerce_backend_preference_config(
                    _cfg_val(None, "backend_preference", []),
                    field_name="backend_preference",
                ),
                dispatch_timeout=_coerce_int_config(
                    _cfg_val(args.dispatch_timeout, "dispatch_timeout", DEFAULT_DISPATCH_TIMEOUT_SEC),
                    field_name="dispatch_timeout",
                    minimum=0,
                ),
                dispatch_retries=_coerce_int_config(
                    _cfg_val(args.dispatch_retries, "dispatch_retries", DEFAULT_DISPATCH_RETRIES),
                    field_name="dispatch_retries",
                    minimum=0,
                ),
                dispatch_retry_base_sec=_coerce_int_config(
                    _cfg_val(args.dispatch_retry_base_sec, "dispatch_retry_base_sec", DEFAULT_DISPATCH_RETRY_BASE_SEC),
                    field_name="dispatch_retry_base_sec",
                    minimum=0,
                ),
                max_session_rounds=_coerce_int_config(
                    _cfg_val(args.max_session_rounds, "max_session_rounds", DEFAULT_MAX_SESSION_ROUNDS),
                    field_name="max_session_rounds",
                    minimum=0,
                ),
                max_parallel_workers=_coerce_int_config(
                    _cfg_val(args.max_parallel_workers, "max_parallel_workers", DEFAULT_MAX_PARALLEL_WORKERS),
                    field_name="max_parallel_workers",
                    minimum=1,
                ),
                aggressive_parallelism=_coerce_bool_config(
                    _cfg_val(args.aggressive_parallelism, "aggressive_parallelism", False),
                    field_name="aggressive_parallelism",
                ),
                artifact_timeout=_coerce_int_config(
                    _cfg_val(args.artifact_timeout, "artifact_timeout", DEFAULT_DISPATCH_ARTIFACT_TIMEOUT_SEC),
                    field_name="artifact_timeout",
                    minimum=0,
                ),
                worker_noop_as_error=_coerce_bool_config(
                    _cfg_val(
                        worker_noop_as_error_cli,
                        "worker_noop_as_error",
                        DEFAULT_WORKER_NOOP_AS_ERROR,
                    ),
                    field_name="worker_noop_as_error",
                ),
                worker_noop_evidence_gating=_coerce_bool_config(
                    _cfg_val(
                        worker_noop_evidence_gating_cli,
                        "worker_noop_evidence_gating",
                        DEFAULT_WORKER_NOOP_EVIDENCE_GATING,
                    ),
                    field_name="worker_noop_evidence_gating",
                ),
                allow_dirty=args.allow_dirty,
                clean_stale=args.clean_stale,
                cwd=args.cwd,
                outcome_file=args.outcome_file,
                verbose=args.verbose,
                # PM #3263: budget fields follow the existing CLI > env > file
                # > default chain (no CLI flags; env via LOOP_SESSION_TIMEOUT /
                # LOOP_CONTEXT_TOKEN_BUDGET / LOOP_CONTEXT_TOKEN_WARN_PCT).
                session_timeout_sec=_coerce_int_config(
                    _cfg_val(None, "session_timeout_sec", 0),
                    field_name="session_timeout_sec",
                    minimum=0,
                ),
                context_token_budget=_coerce_int_config(
                    _cfg_val(None, "context_token_budget", 0),
                    field_name="context_token_budget",
                    minimum=0,
                ),
                context_token_warn_pct=_coerce_int_config(
                    _cfg_val(None, "context_token_warn_pct", 80),
                    field_name="context_token_warn_pct",
                    minimum=-(10**9),  # range clamp happens in _validate_run_config
                ),
                # PM #5503: dsh build pin follows the same CLI > env > file >
                # default chain (no dedicated CLI flag — `check-dsh` is the
                # interface; ATR_DSH_EXPECTED_BUILD overrides at check time).
                dsh_target_build=_coerce_str_config(
                    _cfg_val(None, "dsh_target_build", DEFAULT_DSH_TARGET_BUILD),
                    field_name="dsh_target_build",
                ),
            )
            _validate_run_config(config)
            cmd_run(
                config,
                single_round=args.single_round,
                round_num=args.round,
                resume=args.resume,
                reset=args.reset,
                paths=resolved_paths,
                daemon_mode=daemon_mode,
            )
    except KeyboardInterrupt:
        sys.exit(EXIT_INTERRUPTED)
    except DirtyWorktreeError:
        sys.exit(EXIT_DIRTY_WORKTREE)
    except StateError as e:
        print(f"Error: state error: {e}", file=sys.stderr)
        sys.exit(EXIT_LOCK_FAILURE)
    except DispatchError:
        sys.exit(EXIT_TIMEOUT)
    except ValidationError as e:
        print(f"Error: validation error: {e}", file=sys.stderr)
        sys.exit(EXIT_VALIDATION_ERROR)
    except ConfigError as e:
        print(f"Error: config error: {e}", file=sys.stderr)
        sys.exit(EXIT_GENERAL_ERROR)
    except LoopKitError:
        sys.exit(EXIT_GENERAL_ERROR)


if __name__ == "__main__":
    main()
