"""Backend registration, agent commands, and auto-dispatch.

This module re-exports symbols from :mod:`loop_kit._core` that belong to the
``dispatch`` section of the ``_SECTION_OWNERSHIP_MAP``.

It also owns the **dsh build pin** (PM #5503). The pinned target build and the
read-only probe path are declared here as module-level constants so the dsh
channel has exactly one declaration surface; the literals themselves live in
:mod:`loop_kit._core` (``DEFAULT_DSH_TARGET_BUILD`` / ``DEFAULT_DSH_PROBE_PATH``)
because ``_core`` may not import back from this facade. Override chain, highest
first: ``ATR_DSH_EXPECTED_BUILD``, ``LOOP_DSH_TARGET_BUILD``,
``.loop/config.{yaml,json}`` ``dsh_target_build``, then the pin below.
Executing this file directly
(``python3 src/loop_kit/dispatch.py --dsh-selfcheck --expect 0.2.2-rc.1``)
bootstraps ``src/`` onto ``sys.path`` and runs the same CLI entry point.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):  # executed as a script, not imported as a module
    _SRC_ROOT = str(Path(__file__).resolve().parents[1])
    if _SRC_ROOT not in sys.path:
        sys.path.insert(0, _SRC_ROOT)

from loop_kit._core import *  # noqa: F403
from loop_kit._core import (
    _POST_ROUND_DISPATCH,
    _SINGLE_ROUND_PHASE_HANDLERS,
    _STATE_HANDLERS,
    _TERMINAL_OUTCOME_HANDLERS,
    DEFAULT_DSH_CLI_PROFILE,
    DEFAULT_DSH_PROBE_PATH,
    DEFAULT_DSH_TARGET_BUILD,
    DSH_DRIFT_OVERRIDE_ENV,
    DSH_VERSION_MISMATCH_MARKER,
    DshBuildInfo,
    DshSelfCheckResult,
    _dispatch_post_round,
    _dispatch_single_round_phase,
    _dispatch_terminal_outcome,
    _is_post_round_awaiting_next,
    _is_post_round_terminal_success,
    _is_terminal_resume_failure,
    _is_terminal_resume_success,
    _post_round_handle_awaiting_next_round,
    _post_round_handle_fail,
    _post_round_handle_terminal_success,
    _probe_dsh_build,
    _run_dsh_selfcheck,
    _single_round_handle_changes_required,
    _single_round_handle_review_approved,
    _single_round_handle_worker_noop,
    _startup_dsh_gate,
    _terminal_outcome_handle_error,
    _terminal_outcome_handle_resume_failure,
    _terminal_outcome_handle_resume_success,
    cmd_check_dsh,
    cmd_dsh_selfcheck,
    main,
)

# ── dsh build pin (PM #5503) ─────────────────────────────────────────
# The dsh build this ATR checkout is written against. `dsh version mismatch`
# (DSH_VERSION_MISMATCH_MARKER) is the exact stderr text emitted when the
# installed build/profile drifts from this pin.
DSH_TARGET_BUILD: str = DEFAULT_DSH_TARGET_BUILD
# Read-only probe target; only `<DSH_PROBE_PATH> --version` is ever executed.
# Overridable through ATR_DSH_CLI_PATH (PATH lookup is the last resort).
DSH_PROBE_PATH: str = DEFAULT_DSH_PROBE_PATH
# Profile this pin covers: the CLI fallback's `--profile headless`
# (`DEFAULT_DSH_CLI_PROFILE`), never a second literal.
DSH_PINNED_PROFILE: str = DEFAULT_DSH_CLI_PROFILE


def dsh_pin_summary() -> str:
    """One-line, greppable statement of the pin (diagnostics / acceptance)."""
    return (
        f"dsh pin: target_build={DSH_TARGET_BUILD!r} profile={DSH_PINNED_PROFILE!r} "
        f"probe={DSH_PROBE_PATH!r} drift_override={DSH_DRIFT_OVERRIDE_ENV} "
        f"mismatch_marker={DSH_VERSION_MISMATCH_MARKER!r}"
    )


__all__ = [
    'DSH_PINNED_PROFILE',
    'DSH_PROBE_PATH',
    'DSH_TARGET_BUILD',
    '_POST_ROUND_DISPATCH',
    '_SINGLE_ROUND_PHASE_HANDLERS',
    '_STATE_HANDLERS',
    '_TERMINAL_OUTCOME_HANDLERS',
    'DshBuildInfo',
    'DshSelfCheckResult',
    '_dispatch_post_round',
    '_dispatch_single_round_phase',
    '_dispatch_terminal_outcome',
    '_is_post_round_awaiting_next',
    '_is_post_round_terminal_success',
    '_is_terminal_resume_failure',
    '_is_terminal_resume_success',
    '_post_round_handle_awaiting_next_round',
    '_post_round_handle_fail',
    '_post_round_handle_terminal_success',
    '_probe_dsh_build',
    '_run_dsh_selfcheck',
    '_single_round_handle_changes_required',
    '_single_round_handle_review_approved',
    '_single_round_handle_worker_noop',
    '_startup_dsh_gate',
    '_terminal_outcome_handle_error',
    '_terminal_outcome_handle_resume_failure',
    '_terminal_outcome_handle_resume_success',
    'cmd_check_dsh',
    'cmd_dsh_selfcheck',
    'dsh_pin_summary',
    'main',
]


if __name__ == "__main__":
    main()
