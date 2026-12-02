"""Post-terminal reconciliation (T-4479 AC3).

A round's terminal state and the workspace/PM state are written by different
processes at different times. When they disagree, nothing used to notice: the
incident card records a round that ended ``single_round_failed`` /
``exit_code=3`` / ``files_changed=[]`` while the workspace HEAD advanced
(``46cb142 -> 1fac3a7``) and the PM task was flipped to ``done/100`` thirty
minutes later.

:func:`reconcile_terminal` compares the three views and returns an alert payload
carrying the literal code ``reconcile_mismatch``. It is deliberately pure: no
git calls, no PM calls — the caller passes what it observed, which also makes
the mismatch cases cheap to test. ``_core.py`` owns the wiring.
"""

from __future__ import annotations

# Alert code emitted when the terminal state, workspace, and PM disagree. This
# is a literal anchor (tests and operators grep for it); renaming it is a
# contract change.
ALERT_RECONCILE_MISMATCH = "reconcile_mismatch"

# Terminal outcomes that mean "this round produced an accepted commit". Anything
# else is treated as a failure: ``reconcile_terminal`` is called from the
# terminal-failure path, and a whitelist of successes is safer than trying to
# enumerate every failure name (a new failure outcome must not silently disable
# reconciliation).
_SUCCESS_OUTCOMES = frozenset({"success", "approved", "done", "no_change_success", "reviewer_approved"})


def _norm_ref(value: object) -> str:
    return str(value or "").strip()


def reconcile_terminal(
    *,
    task_id: str,
    round_num: int,
    outcome: object,
    exit_code: object = None,
    round_head_sha: object = "",
    base_sha: object = "",
    files_changed: object = None,
    workspace_head_sha: object = "",
    pm_status: object = None,
    pm_progress: object = None,
    expected_task_id: object = None,
) -> dict[str, object]:
    """Compare a round's terminal state with workspace and PM state.

    Returns a payload whose ``code`` is ``reconcile_mismatch`` when anything
    disagrees, and ``None`` when all three views are consistent. ``mismatches``
    is always a list of short machine-readable strings.
    """
    mismatches: list[str] = []
    details: dict[str, object] = {}

    outcome_text = _norm_ref(outcome)
    terminal_failure = outcome_text not in _SUCCESS_OUTCOMES
    round_head = _norm_ref(round_head_sha)
    base = _norm_ref(base_sha)
    workspace_head = _norm_ref(workspace_head_sha)
    changed = files_changed if isinstance(files_changed, list) else []

    # 1. Terminal failure vs workspace movement. The incident shape: the round
    #    says "nothing landed", the workspace says a new commit exists.
    if terminal_failure and workspace_head and workspace_head != base:
        mismatches.append("workspace_advanced_after_terminal_failure")
        details["workspace_transition"] = f"{base[:8] or '?'} -> {workspace_head[:8]}"

    # 2. Round-reported head vs the workspace head. Only meaningful when the
    #    round claims a commit (a failure round legitimately reports the base).
    claims_commit = round_head and round_head != "unknown" and not (terminal_failure and round_head == base)
    if claims_commit and round_head != workspace_head:
        mismatches.append("round_head_differs_from_workspace_head")
        details["round_head_sha"] = round_head
        details["workspace_head_sha"] = workspace_head

    # 3. "nothing changed" vs a non-empty file list is an internal contradiction
    #    regardless of who is right.
    if terminal_failure and changed and workspace_head == base:
        mismatches.append("files_changed_without_workspace_advance")

    # 4. PM-side disagreement. ``pm_status`` is optional: reconcile runs in the
    #    consumer, and PM writes belong to the bridge (out of this card's scope).
    pm_text = _norm_ref(pm_status) if pm_status is not None else ""
    if pm_text:
        if terminal_failure and pm_text in {"done", "review"}:
            mismatches.append("pm_status_ahead_of_round_outcome")
            details["pm_status"] = pm_text
        if pm_progress is not None:
            try:
                progress_value = int(pm_progress)
            except (TypeError, ValueError):
                progress_value = -1
            if terminal_failure and progress_value >= 100:
                mismatches.append("pm_progress_complete_after_terminal_failure")
                details["pm_progress"] = progress_value
        expected_text = _norm_ref(expected_task_id)
        if expected_text and expected_text != _norm_ref(task_id):
            mismatches.append("pm_task_id_mismatch")
            details["pm_task_id"] = expected_text

    payload: dict[str, object] = {
        "code": ALERT_RECONCILE_MISMATCH if mismatches else None,
        "task_id": task_id,
        "round": round_num,
        "outcome": outcome_text,
        "exit_code": exit_code,
        "mismatched": bool(mismatches),
        "mismatches": mismatches,
        "details": details,
        "base_sha": base,
        "round_head_sha": round_head,
        "workspace_head_sha": workspace_head,
        "files_changed": [str(item) for item in changed],
    }
    return payload
