"""dsh workspace `.env` layer guard (L0 blocker B2).

Why this file exists
--------------------
`dsh` refuses to boot when the directory it is launched from ships a `.env`
declaring a *bootstrap-only* name (`DEEPSEEK_BASE_URL`, `PATH`, `DSH_*`, ...).
The launcher accepts those only from the inherited environment.

ATR dispatches every round with ``cwd=<task workspace>``, so a single such line
in a PM project checkout kills the round at boot. The guard turns that into a
pre-start refusal that names the file, the variable and the cure.

Real anchor: ``/home/gw/opt/project_management/.env`` line 60 declares
``DEEPSEEK_BASE_URL`` (and line 59 a ``DEEPSEEK_API_KEY`` that must NOT be
flagged). Test ``test_real_project_env_shape_flags_only_base_url`` mirrors that
exact shape, so the rule cannot pass vacuously on synthetic input alone.
"""

from __future__ import annotations

import pytest

from loop_kit import orchestrator


def _write_env(tmp_path, body: str):
    env_path = tmp_path / ".env"
    env_path.write_text(body, encoding="utf-8")
    return env_path


def test_flags_deepseek_base_url(tmp_path):
    _write_env(tmp_path, "DEEPSEEK_API_KEY=sk-abc\nDEEPSEEK_BASE_URL=https://api.deepseek.com/v1\n")
    assert orchestrator._dsh_env_layer_conflicts(tmp_path) == ["DEEPSEEK_BASE_URL"]


def test_api_key_alone_is_not_a_conflict(tmp_path):
    """The launcher rejects routing/bootstrap names, not credentials."""
    _write_env(tmp_path, "DEEPSEEK_API_KEY=sk-abc\nFEISHU_APP_ID=cli_x\n")
    assert orchestrator._dsh_env_layer_conflicts(tmp_path) == []


def test_flags_bootstrap_prefixes(tmp_path):
    _write_env(tmp_path, "DSH_HOME=/home/gw/.dsh\nXDG_DATA_HOME=/tmp/x\nDYLD_FOO=1\n")
    assert orchestrator._dsh_env_layer_conflicts(tmp_path) == [
        "DSH_HOME",
        "XDG_DATA_HOME",
        "DYLD_FOO",
    ]


def test_handles_export_quotes_comments_and_blank_lines(tmp_path):
    _write_env(
        tmp_path,
        "# leading comment\n"
        "\n"
        "export DEEPSEEK_BASE_URL='https://example.invalid/v1'\n"
        "  PATH=/usr/bin  \n"
        "NO_EQUALS_SIGN_LINE\n",
    )
    assert orchestrator._dsh_env_layer_conflicts(tmp_path) == ["DEEPSEEK_BASE_URL", "PATH"]


def test_absent_env_file_is_clean(tmp_path):
    assert orchestrator._dsh_env_layer_conflicts(tmp_path) == []


def test_real_project_env_shape_flags_only_base_url(tmp_path):
    """Mirror of the production `.env` shape that blocked the L0 probe."""
    _write_env(
        tmp_path,
        "FEISHU_APP_ID=cli_xxx\n"
        "FEISHU_APP_SECRET=secret\n"
        "DEEPSEEK_API_KEY=sk-0123456789abcdef\n"
        "DEEPSEEK_BASE_URL=https://api.deepseek.com/v1\n",
    )
    assert orchestrator._dsh_env_layer_conflicts(tmp_path) == ["DEEPSEEK_BASE_URL"]


def test_guard_raises_actionable_permanent_error(tmp_path):
    env_path = _write_env(tmp_path, "DEEPSEEK_BASE_URL=https://api.deepseek.com/v1\n")
    with pytest.raises(orchestrator.PermanentDispatchError) as excinfo:
        orchestrator._assert_dsh_env_layer(tmp_path, role="worker")
    message = str(excinfo.value)
    assert "worker" in message
    assert str(env_path) in message
    assert "DEEPSEEK_BASE_URL" in message
    assert "launching environment" in message
    assert "docs/dsh-compat.md" in message


def test_guard_passes_on_clean_workspace(tmp_path):
    _write_env(tmp_path, "FEISHU_APP_ID=cli_x\n")
    assert orchestrator._assert_dsh_env_layer(tmp_path, role="reviewer") is None
