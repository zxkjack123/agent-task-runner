#!/bin/bash
# Install: python3 scripts/hooks/install_atr_drift.py --repo /home/gw/opt/project_management
# Only PM bridge/dispatcher staged changes trigger the cross-repository checker.
# The checker classifies findings; hook failures always warn and allow commits.
paths=$(git diff --cached --name-only 2>&1)
rc=$?
if [ "$rc" -ne 0 ]; then
    echo "WARN: ATR drift staged-path query failed; allowing commit" >&2
    exit 0
fi
case $'\n'"$paths"$'\n' in
    *$'\nsrc/auto_task/bridge.py\n'*|*$'\nscripts/auto_task_dispatcher.py\n'*) ;;
    *) exit 0 ;;
esac
checker=/home/gw/opt/agent-task-runner/scripts/check_intake_spec_drift.py
python=/home/gw/opt/agent-task-runner/.venv/bin/python
# The checker reads the working tree, not the staged blob. When either target file
# differs between index and worktree, the verdict may describe content this commit
# does not contain, so say which version the verdict describes.
for f in src/auto_task/bridge.py scripts/auto_task_dispatcher.py; do
    staged=$(git rev-parse -q --verify ":$f" 2>/dev/null)
    if [ -f "$f" ]; then
        worktree=$(git hash-object -- "$f" 2>/dev/null)
    else
        worktree=
    fi
    # Absent from both index and worktree: nothing this commit could misjudge.
    [ -z "$staged" ] && [ -z "$worktree" ] && continue
    [ "$staged" = "$worktree" ] || echo "WARN: $f index/worktree differ; ATR drift verdict reflects the worktree, not this commit" >&2
done
summary=$(mktemp) || { echo 'WARN: ATR drift temporary file unavailable; allowing commit' >&2; exit 0; }
trap 'rm -f -- "$summary"' EXIT
out=$(timeout 20 "$python" "$checker" --check --summary-json "$summary" 2>&1)
rc=$?
if [ "$rc" -ne 0 ] && [ "$rc" -ne 1 ]; then
    if [ "$rc" -eq 2 ]; then
        echo "WARN: ATR drift checker configuration/input unusable (rc=2); allowing commit" >&2
    else
        echo "WARN: ATR drift checker failed (rc=$rc); allowing commit" >&2
    fi
    exit 0
fi
# Validate the machine-readable result, never infer severity from prose output.
counts=$(timeout 20 "$python" - "$summary" "$rc" <<'PY'
import json
import sys
try:
    c = json.load(open(sys.argv[1]))
    assert set(c) == {'structural', 'prose', 'total'}
    assert all(type(v) is int and v >= 0 for v in c.values())
    assert c['total'] == c['structural'] + c['prose']
    assert int(sys.argv[2]) == int(c['structural'] > 0)
except (OSError, ValueError, TypeError, KeyError, AssertionError):
    sys.exit(2)
print('ATR drift: structural={structural} prose={prose} total={total}'.format(**c))
sys.exit(1 if c['structural'] > 0 else 0)
PY
)
decision=$?
if [ "$decision" -gt 1 ]; then
    echo 'WARN: ATR drift invalid summary; allowing commit' >&2
    exit 0
fi
echo "$counts" >&2
if [ "$decision" -eq 1 ]; then
    echo "ATR drift blocked. Reproduce details with:" >&2
    echo "python3 /home/gw/opt/agent-task-runner/scripts/check_intake_spec_drift.py --check" >&2
fi
exit "$decision"
