"""Reviewer gate helpers (T-4479 AC2).

The invariant this module protects is narrow and mechanical: **a round that
reaches a commit must be reviewed before any autonomous commit is allowed to
stand**. Historically a worker could write ``head_sha="<pending-commit>"`` (it
had not committed yet), the orchestrator failed to resolve that ref, ended the
round as ``validation_failure`` — and the still-live worker committed minutes
later. The result landed with *zero* reviewer rounds while the post-commit hook
marked the PM task ``done``.

This module owns the classification; it must not import ``_core`` so that the
orchestrator can call it without a circular import.
"""

from __future__ import annotations

# Alert code emitted when an unreviewed autonomous commit is detected. It is a
# literal anchor: tests and operators grep for this exact token, so do not
# rename it without updating the contract.
ALERT_REVIEWER_MUST_RUN = "reviewer_must_run"

# A worker that has not committed yet reports this sentinel (the default worker
# template tells it to put the real SHA there once it commits).
_PENDING_COMMIT_SENTINELS = ("<pending-commit>", "<pending>", "pending-commit", "PENDING")

# Outcomes that mean "the round ended before the reviewer ran". Kept as a
# tuple rather than a set so the ordering is stable for humans reading logs.
UNREVIEWED_TERMINAL_OUTCOMES = (
    "validation_failure",
    "invalid_work_report",
    "worker_dispatch_failed",
    "single_round_failed",
    "worker_timeout",
    "scope_violation",
)


def unresolved_head_reason(head_ref: object) -> str | None:
    """Return a reason string when ``head_ref`` cannot name a reviewable commit.

    ``None`` means the ref is a plausible commit-ish value; the caller still has
    to resolve it against git.
    """
    text = str(head_ref or "").strip()
    if not text:
        return "worker reported an empty head_sha"
    lowered = text.lower()
    for sentinel in _PENDING_COMMIT_SENTINELS:
        if sentinel.lower() in lowered:
            return f"worker reported an unresolved head_sha ({text!r}); no commit exists yet"
    return None


def reviewer_skipped_by_outcome(outcome: object, *, review_present: bool) -> bool:
    """Whether a terminal ``outcome`` ended the round without a reviewer verdict."""
    if review_present:
        return False
    return str(outcome or "").strip() in UNREVIEWED_TERMINAL_OUTCOMES


def build_reviewer_must_run_alert(
    *,
    task_id: str,
    round_num: int,
    reason: str,
    head_sha: object = "",
    files_changed: object = None,
) -> dict[str, object]:
    """Payload for the ``reviewer_must_run`` alert.

    ``code`` is the literal anchor; the remaining fields exist so an operator can
    decide whether an unreviewed commit needs to be reverted.
    """
    changed = files_changed if isinstance(files_changed, list) else []
    return {
        "code": ALERT_REVIEWER_MUST_RUN,
        "task_id": task_id,
        "round": round_num,
        "reason": reason,
        "head_sha": str(head_sha or ""),
        "files_changed": [str(item) for item in changed],
        "blocks_autonomous_commit": True,
    }
