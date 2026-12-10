"""Suite-wide isolation for loop-kit module-global path state.

The production function ``loop_kit.orchestrator._configure_loop_paths()``
mutates module-level globals (``_stored_paths``, ``_LOGS_DIR_ENSURED``,
``_LOGS_DIR_ENSURED_PATH``) and several test files call it directly without
restoring afterwards (tests/test_integration.py, tests/test_pm_integration.py).
Without a suite-level autouse fixture that state leaks across test files within
the same pytest session (files run in alphabetical order), so later files
observe polluted paths — the pre-existing failure tracked in PM #2748.

This fixture generalizes the file-scoped ``_isolate_orchestrator_path_globals``
fixture in tests/test_orchestrator.py to the whole suite: it snapshots the same
set of mutable module globals before every test and restores them afterwards.
Restoring is idempotent with the file-scoped fixture (both restore their own
snapshots, which are equal when the suite state is clean).
"""

from __future__ import annotations

import pytest

from loop_kit import orchestrator


@pytest.fixture(autouse=True)
def _isolate_dispatch_context():
    """Restore the caller's routing context, including non-default values."""
    variables = (
        orchestrator._DISPATCH_ROLE,
        orchestrator._DISPATCH_ATTEMPT,
        orchestrator._DISPATCH_LOOP_DIR,
    )
    tokens = [(variable, variable.set(variable.get())) for variable in variables]
    try:
        yield
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


@pytest.fixture(autouse=True)
def _suppress_dsh_startup_banner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite independent of the host's installed dsh build.

    ``main()`` prints a dsh startup banner on every process start (PM #5503)
    and hard-stops the dsh channel on build drift. Before that was wired,
    ``main()`` never probed the host; afterwards a drifted machine (a normal
    state — see ``docs/dsh-build-compatibility.md``) would make unrelated
    assertions observe warnings they never asked for. This fixture opts the
    suite out of the *banner* only: ``--dsh-selfcheck`` / ``check-dsh`` and the
    dsh-channel refusal still behave as documented, and
    ``tests/test_dsh_build_pin.py`` deletes this override to test the banner.
    """

    monkeypatch.setenv(orchestrator.DSH_SKIP_STARTUP_BANNER_ENV, "1")


@pytest.fixture(autouse=True)
def _isolate_orchestrator_module_globals() -> None:
    original_root = orchestrator.ROOT
    original_stored_paths = orchestrator._stored_paths
    original_feed_task_id = orchestrator._FEED_TASK_ID
    original_feed_round = orchestrator._FEED_ROUND
    original_feed_run_id = orchestrator._FEED_RUN_ID
    original_feed_route_policy = orchestrator._FEED_TASK_ROUTE_POLICY
    original_logs_ensured = orchestrator._LOGS_DIR_ENSURED
    original_logs_ensured_path = orchestrator._LOGS_DIR_ENSURED_PATH
    yield
    orchestrator.ROOT = original_root
    orchestrator._stored_paths = original_stored_paths
    orchestrator._set_feed_task_id(original_feed_task_id)
    orchestrator._set_feed_round(original_feed_round)
    orchestrator._set_feed_run_id(original_feed_run_id)
    orchestrator._set_feed_task_route_policy(original_feed_route_policy)
    orchestrator._LOGS_DIR_ENSURED = original_logs_ensured
    orchestrator._LOGS_DIR_ENSURED_PATH = original_logs_ensured_path
