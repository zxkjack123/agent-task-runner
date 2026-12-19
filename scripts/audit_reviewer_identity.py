#!/usr/bin/env python3
"""Read-only audit of worker/reviewer model identity and family separation.

The audit reads:
  * ``<loop_dir>/logs/worker_dispatch.log``   (session id)
  * ``<loop_dir>/logs/reviewer_dispatch.log`` (session id)
  * ``<sessions_root>/<encoded-cwd>/<session_id>/session.v4.jsonl[.zstd]``

and reports, for each role, ``{session_id, provider, model}`` plus whether the
two sessions belong to the same model family. Compression is handled through
``zstd -dc``; plain ``.jsonl`` fixtures are also accepted.

The script never writes to the loop directory or the session store. Missing or
unparseable inputs produce ``verdict="unknown"`` (never a silent
``cross_family``). ``--self-test`` exercises synthetic fixtures in a temporary
directory and exits 0 on success.

CLI:
    python3 scripts/audit_reviewer_identity.py <loop_dir> \
        [--sessions-root DIR] [--json]
    python3 scripts/audit_reviewer_identity.py --self-test
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_SESSIONS_ROOT = Path.home() / ".dsh" / "sessions"
UNKNOWN = "unknown"
ROLE_LOG_NAMES = {
    "worker": "worker_dispatch.log",
    "reviewer": "reviewer_dispatch.log",
}
_SESSION_LOG_NAMES = (
    "session.v4.jsonl.zstd",
    "session.v4.jsonl",
    "session.jsonl.zstd",
    "session.jsonl",
)
_MODEL_FAMILY_PREFIXES = (
    ("deepseek", "deepseek"),
    ("chatgpt", "gpt"),
    ("gpt", "gpt"),
    ("o1", "gpt"),
    ("o3", "gpt"),
    ("o4", "gpt"),
    ("claude", "claude"),
    ("gemini", "gemini"),
    ("glm", "glm"),
    ("qwen", "qwen"),
    ("kimi", "kimi"),
    ("moonshot", "kimi"),
)


# ── family classification ────────────────────────────────────────────────────


def family_of(model: str | None) -> str:
    """Classify a model name into a family without inventing unknown ones."""
    if not isinstance(model, str):
        return UNKNOWN
    raw = model.strip().lower()
    if not raw:
        return UNKNOWN
    candidates = [raw]
    if "/" in raw:
        candidates.append(raw.rsplit("/", 1)[1])
    for candidate in candidates:
        for prefix, family in _MODEL_FAMILY_PREFIXES:
            if candidate.startswith(prefix):
                return family
    if "deepseek" in raw:
        return "deepseek"
    if "gpt" in raw:
        return "gpt"
    if "claude" in raw:
        return "claude"
    if "gemini" in raw:
        return "gemini"
    if "qwen" in raw:
        return "qwen"
    if "glm" in raw:
        return "glm"
    if "kimi" in raw or "moonshot" in raw:
        return "kimi"
    return UNKNOWN


# ── dispatch logs ────────────────────────────────────────────────────────────


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def extract_session_id(log_path: Path) -> str | None:
    """Return the last session id recorded in a dispatch log, if any."""
    text = _read_text(log_path)
    if not text:
        return None
    session_id: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lowered = line.lower()
        # Canonical format written by _write_dispatch_log: ``session_id=<id>``.
        if lowered.startswith("session_id=") or lowered.startswith("session_id:"):
            value = line.split("=", 1)[1] if "=" in line else line.split(":", 1)[1]
            value = value.strip().strip('"').strip("'")
            if value:
                session_id = value
            continue
        # Structured stdout NDJSON fallback: {"type": "session", "sessionId": ...}
        if '"sessionId"' in line:
            try:
                obj = json.loads(line)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                value = obj.get("sessionId")
                if isinstance(value, str) and value.strip():
                    session_id = value.strip()
            continue
        # Legacy human output: ``[worker] Session: <id>``
        if "session:" in lowered:
            value = line.split("Session:", 1)[-1].strip()
            value = value.split()[0] if value else ""
            if value:
                session_id = value.strip('"').strip("'")
    return session_id


# ── session logs ─────────────────────────────────────────────────────────────


def _decode_session_log(path: Path) -> str | None:
    if path.name.endswith(".zstd") or path.suffix == ".zstd":
        try:
            done = subprocess.run(
                ["zstd", "-dc", str(path)],
                capture_output=True,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        return done.stdout.decode("utf-8", "replace")
    return _read_text(path)


def _find_session_logs(session_dir: Path) -> list[Path]:
    found = [session_dir / name for name in _SESSION_LOG_NAMES if (session_dir / name).is_file()]
    if found:
        return found
    extras: list[Path] = []
    for pattern in ("*.jsonl.zstd", "*.jsonl"):
        extras.extend(p for p in sorted(session_dir.glob(pattern)) if p.is_file())
    return extras


def _resolve_session_dir(target: str, sessions_root: Path | None) -> Path | None:
    if not target:
        return None
    direct = Path(target).expanduser()
    if direct.is_dir():
        return direct
    if direct.is_file():
        return direct.parent
    if sessions_root is None or not sessions_root.is_dir():
        return None
    sid = target.strip()
    candidates = [sessions_root / sid]
    patterns = [f"*/{sid}"]
    if not sid.startswith("session-"):
        patterns.append(f"*/session-{sid}")
    for pattern in patterns:
        candidates.extend(sorted(sessions_root.glob(pattern)))
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def _known_pair(record: dict) -> tuple[str | None, str | None]:
    provider = None
    model = None
    for source in (record.get("data"), record):
        if not isinstance(source, dict):
            continue
        if provider is None:
            raw_provider = source.get("agentProvider")
            if not isinstance(raw_provider, str) or not raw_provider.strip():
                raw_provider = source.get("provider")
            if isinstance(raw_provider, str) and raw_provider.strip():
                provider = raw_provider.strip()
        if model is None:
            raw_model = source.get("agentModel")
            if not isinstance(raw_model, str) or not raw_model.strip():
                raw_model = source.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                model = raw_model.strip()
    return provider, model


def _read_identity_from_log(path: Path) -> tuple[str | None, str | None] | None:
    text = _decode_session_log(path)
    if text is None:
        return None
    descriptor: tuple[str | None, str | None] | None = None
    header: tuple[str | None, str | None] | None = None
    session_info: tuple[str | None, str | None] | None = None
    generic: tuple[str | None, str | None] | None = None
    parsed_any = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        parsed_any = True
        kind = event.get("type")
        data = event.get("data")
        if kind == "subagent/descriptor":
            pair = _known_pair(event)
            if pair != (None, None):
                descriptor = pair
        elif kind == "request/header":
            header_block = data.get("header") if isinstance(data, dict) else None
            config = header_block.get("config") if isinstance(header_block, dict) else None
            pair = (None, None)
            if isinstance(config, dict):
                pair = _known_pair(config)
            if pair == (None, None) and isinstance(data, dict):
                pair = _known_pair(data)
            if pair != (None, None):
                header = pair
        elif kind == "session":
            pair = _known_pair(event)
            if pair != (None, None):
                session_info = pair
        else:
            pair = _known_pair(event)
            if pair != (None, None):
                generic = pair
    if not parsed_any:
        return None
    chosen = descriptor or header or session_info or generic
    if chosen is None:
        return None
    provider, model = chosen
    # Fill a missing half from other records if available.
    if provider is None or model is None:
        for fallback in (header, session_info, generic, descriptor):
            if not fallback:
                continue
            if provider is None:
                provider = fallback[0]
            if model is None:
                model = fallback[1]
    return provider, model


def read_session_identity(session_id: str | None, sessions_root: Path) -> tuple[str | None, str | None]:
    """Return (provider, model) for the session, or (None, None) if unreadable."""
    if not session_id:
        return None, None
    session_dir = _resolve_session_dir(session_id, sessions_root)
    if session_dir is None:
        return None, None
    logs = _find_session_logs(session_dir)
    for log in logs:
        identity = _read_identity_from_log(log)
        if identity is not None:
            return identity
    return None, None


# ── audit core ───────────────────────────────────────────────────────────────


def audit(loop_dir: Path, sessions_root: Path) -> dict:
    """Build the audit payload. Read-only; never raises on missing data."""
    roles: dict[str, dict] = {}
    for role, filename in ROLE_LOG_NAMES.items():
        log_path = loop_dir / "logs" / filename
        session_id = extract_session_id(log_path) if log_path.is_file() else None
        provider, model = read_session_identity(session_id, sessions_root)
        roles[role] = {
            "session_id": session_id,
            "provider": provider,
            "model": model,
        }
    worker_family = family_of(roles["worker"]["model"])
    reviewer_family = family_of(roles["reviewer"]["model"])
    if UNKNOWN in (worker_family, reviewer_family):
        same_family: bool | None = None
        verdict = UNKNOWN
    elif worker_family == reviewer_family:
        same_family = True
        verdict = "same_family"
    else:
        same_family = False
        verdict = "cross_family"
    return {
        "worker": roles["worker"],
        "reviewer": roles["reviewer"],
        "same_family": same_family,
        "verdict": verdict,
    }


def _format_human(payload: dict) -> str:
    lines = []
    for role in ("worker", "reviewer"):
        info = payload[role]
        lines.append(
            f"{role}: session_id={info['session_id']} provider={info['provider']} "
            f"model={info['model']} family={family_of(info['model'])}"
        )
    same = payload["same_family"]
    lines.append(f"same_family: {same if same is not None else UNKNOWN}")
    lines.append(f"verdict: {payload['verdict']}")
    return "\n".join(lines)


# ── self-test ────────────────────────────────────────────────────────────────


def _write_session_fixture(
    root: Path,
    session_id: str,
    *,
    provider: str,
    model: str,
    compress: bool,
) -> None:
    session_dir = root / "encoded-cwd" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "type": "session",
                "id": session_id,
                "origin": "subagent",
                "parentSession": "parent-fixture",
            }
        ),
        json.dumps(
            {
                "type": "subagent/descriptor",
                "data": {"agentProvider": provider, "agentModel": model},
            }
        ),
        json.dumps(
            {
                "type": "request/header",
                "data": {"header": {"config": {"provider": provider, "model": model}}},
            }
        ),
    ]
    raw = "\n".join(lines) + "\n"
    if compress:
        plain_path = session_dir / "_fixture.jsonl"
        plain_path.write_text(raw, encoding="utf-8")
        done = subprocess.run(
            ["zstd", "-q", "-f", str(plain_path), "-o", str(session_dir / "session.v4.jsonl.zstd")],
            capture_output=True,
            check=False,
        )
        plain_path.unlink(missing_ok=True)
        if done.returncode != 0:
            raise RuntimeError("zstd compression failed while building self-test fixture")
    else:
        (session_dir / "session.v4.jsonl").write_text(raw, encoding="utf-8")


def _make_loop_fixture(loop_dir: Path, worker_sid: str, reviewer_sid: str) -> None:
    logs = loop_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "worker_dispatch.log").write_text(
        "[2026-01-01T00:00:00+00:00] role=worker returncode=0\n"
        f"session_id={worker_sid}\n"
        "cmd=dsh --profile headless --json -\n"
        + "-" * 60
        + "\n",
        encoding="utf-8",
    )
    (logs / "reviewer_dispatch.log").write_text(
        "[2026-01-01T00:00:00+00:00] role=reviewer returncode=0\n"
        f"session_id={reviewer_sid}\n"
        "cmd=dsh --profile headless --json -\n"
        + "-" * 60
        + "\n",
        encoding="utf-8",
    )


def _self_test() -> int:
    checks = 0
    try:
        with tempfile.TemporaryDirectory(prefix="audit-reviewer-identity-") as tmp:
            base = Path(tmp)
            # cross_family: deepseek vs gpt (provider=auto on the deepseek side)
            cross_root = base / "cross"
            cross_loop = cross_root / "loop"
            _make_loop_fixture(cross_loop, "sess-w-cross", "sess-r-cross")
            _write_session_fixture(
                cross_root / "sessions", "sess-w-cross",
                provider="auto", model="deepseek-v4-flash", compress=False,
            )
            _write_session_fixture(
                cross_root / "sessions", "sess-r-cross",
                provider="smaragents", model="gpt-5.1-codex", compress=False,
            )
            payload = audit(cross_loop, cross_root / "sessions")
            assert payload["verdict"] == "cross_family", payload
            assert payload["same_family"] is False, payload
            assert payload["worker"] == {
                "session_id": "sess-w-cross", "provider": "auto", "model": "deepseek-v4-flash",
            }, payload
            assert payload["reviewer"] == {
                "session_id": "sess-r-cross", "provider": "smaragents", "model": "gpt-5.1-codex",
            }, payload
            assert "verdict: cross_family" in _format_human(payload)
            checks += 4

            # same_family
            same_root = base / "same"
            same_loop = same_root / "loop"
            _make_loop_fixture(same_loop, "sess-w-same", "sess-r-same")
            _write_session_fixture(
                same_root / "sessions", "sess-w-same",
                provider="auto", model="deepseek-v4-flash", compress=False,
            )
            _write_session_fixture(
                same_root / "sessions", "sess-r-same",
                provider="auto", model="deepseek-v4-flash", compress=False,
            )
            payload = audit(same_loop, same_root / "sessions")
            assert payload["verdict"] == "same_family", payload
            assert payload["same_family"] is True, payload
            checks += 2

            # unknown: missing logs / missing sessions / malformed log
            unknown_root = base / "unknown"
            unknown_loop = unknown_root / "loop"
            unknown_loop.mkdir(parents=True, exist_ok=True)
            payload = audit(unknown_loop, unknown_root / "sessions")
            assert payload["verdict"] == "unknown", payload
            assert payload["same_family"] is None, payload
            malformed_loop = unknown_root / "malformed-loop"
            _make_loop_fixture(malformed_loop, "sess-bad", "sess-bad-2")
            bad_dir = unknown_root / "sessions" / "encoded-cwd" / "sess-bad"
            bad_dir.mkdir(parents=True, exist_ok=True)
            (bad_dir / "session.v4.jsonl").write_text("not json\n{bad\n", encoding="utf-8")
            payload = audit(malformed_loop, unknown_root / "sessions")
            assert payload["verdict"] == "unknown", payload
            checks += 4

            # plain .jsonl fixture
            plain_root = base / "plain"
            plain_loop = plain_root / "loop"
            _make_loop_fixture(plain_loop, "sess-w-plain", "sess-r-plain")
            _write_session_fixture(
                plain_root / "sessions", "sess-w-plain",
                provider="auto", model="deepseek-chat", compress=False,
            )
            _write_session_fixture(
                plain_root / "sessions", "sess-r-plain",
                provider="deepseek-official", model="deepseek-reasoner",
                compress=False,
            )
            payload = audit(plain_loop, plain_root / "sessions")
            assert payload["verdict"] == "same_family", payload
            checks += 1

            # zstd fixture when zstd is available
            if _zstd_available():
                zstd_root = base / "zstd"
                zstd_loop = zstd_root / "loop"
                _make_loop_fixture(zstd_loop, "sess-w-zstd", "sess-r-zstd")
                _write_session_fixture(
                    zstd_root / "sessions", "sess-w-zstd",
                    provider="auto", model="deepseek-v4-flash", compress=True,
                )
                _write_session_fixture(
                    zstd_root / "sessions", "sess-r-zstd",
                    provider="smaragents", model="gpt-5.1-codex", compress=True,
                )
                payload = audit(zstd_loop, zstd_root / "sessions")
                assert payload["verdict"] == "cross_family", payload
                checks += 1
            # Unknown family must stay unknown, not cross_family.
            unknown_model_root = base / "unknown-model"
            unknown_model_loop = unknown_model_root / "loop"
            _make_loop_fixture(unknown_model_loop, "sess-w-u", "sess-r-u")
            _write_session_fixture(
                unknown_model_root / "sessions", "sess-w-u",
                provider="auto", model="mystery-model-x", compress=False,
            )
            _write_session_fixture(
                unknown_model_root / "sessions", "sess-r-u",
                provider="smaragents", model="gpt-5.1-codex", compress=False,
            )
            payload = audit(unknown_model_loop, unknown_model_root / "sessions")
            assert payload["verdict"] == "unknown", payload
            checks += 1
    except Exception as exc:  # noqa: BLE001 — self-test must fail closed
        print(f"self-test FAILED: {exc!r}", file=sys.stderr)
        return 1
    print(f"self-test OK ({checks} checks)")
    return 0


def _zstd_available() -> bool:
    try:
        done = subprocess.run(
            ["zstd", "--version"], capture_output=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


# ── CLI ──────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only audit of worker/reviewer model family separation."
    )
    parser.add_argument("loop_dir", nargs="?", help="Loop directory containing logs/")
    parser.add_argument(
        "--sessions-root",
        default=str(DEFAULT_SESSIONS_ROOT),
        help="Root containing dsh session directories (default: ~/.dsh/sessions)",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument(
        "--self-test", action="store_true", help="Run synthetic self-test and exit"
    )
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()
    if not args.loop_dir:
        parser.error("loop_dir is required unless --self-test is given")

    loop_dir = Path(args.loop_dir).expanduser()
    sessions_root = Path(args.sessions_root).expanduser()
    payload = audit(loop_dir, sessions_root)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_human(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
