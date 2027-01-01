#!/usr/bin/env python3
"""Install idempotently with --repo PATH; --uninstall removes only the managed block.

The original hook is backed up byte-for-byte once to .bak-20261209. The block
precedes existing early exits; successful checks continue the original hook.
"""
import argparse
from pathlib import Path
import subprocess

START = b"# >>> atr-drift-gate (managed) >>>\n"
END = b"# <<< atr-drift-gate <<<\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()
    hook = Path(subprocess.check_output(
        ["git", "-C", str(args.repo), "rev-parse", "--path-format=absolute", "--git-path", "hooks/prepare-commit-msg"],
        text=True, timeout=20).strip())
    original = hook.read_bytes() if hook.exists() else b"#!/bin/bash\n"
    data = original
    if START in data:
        first = data.index(START)
        last = data.index(END, first) + len(END)
        data = data[:first] + data[last:]
    if not args.uninstall:
        backup = hook.with_name(hook.name + ".bak-20261209")
        if not backup.exists():
            backup.write_bytes(original)
        script = Path(__file__).resolve().parent / "prepare-commit-msg.d" / "atr-drift.sh"
        import shlex
        block = START + (
            f"if bash {shlex.quote(str(script))}; then\n"
            "    : # Continue the existing PM hook, including its early exits.\n"
            "else\n"
            "    atr_drift_rc=$?\n"
            '    if [ "$atr_drift_rc" -eq 1 ]; then exit 1; fi\n'
            '    echo "WARN: ATR drift hook failed; allowing commit" >&2\n'
            "fi\n"
        ).encode() + END
        if not data.startswith(b"#!"):
            raise SystemExit("Refusing hook without shebang")
        split = data.index(b"\n") + 1
        data = data[:split] + block + data[split:]
    hook.write_bytes(data)
    hook.chmod(hook.stat().st_mode | 0o111)
    print(f"{'Uninstalled' if args.uninstall else 'Installed'}: {hook}")


if __name__ == "__main__":
    main()
