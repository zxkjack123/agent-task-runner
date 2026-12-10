# AGENTS.md

## Workflow

- **Trivial tasks** (typos, one-line fixes): do them directly
- **Non-trivial tasks**: act as the **PM/orchestrator**. Create a task card and run `loop run --auto-dispatch` to delegate to the worker backend. **Do not write the code yourself.**

## Source Structure

- `orchestrator.py` is a thin facade that re-exports all public symbols from focused sub-modules (T-722 modularization).
- Follow the `_SECTION_OWNERSHIP_MAP` module boundaries when adding new code.
- Module layout:
  - `_core.py` — internal full implementation (do not import directly outside the package)
  - `exceptions.py` — exception hierarchy (leaf module, no internal imports)
  - `paths.py` — constants, `LoopPaths`, path helpers (leaf module)
  - `state.py` — state machine, transitions, state I/O (imports from `exceptions`, `paths`)
  - `file_bus.py` — prepare/archive/wait bus files, file locking
  - `dispatch.py` — backend registration, agent commands, auto-dispatch, dispatch handler tables
  - `session.py` — `SessionManager`, resume policy
  - `config.py` — `RunConfig`, config loading and validation
  - `prompts.py` — task packet rendering, worker/reviewer prompt templates
  - `knowledge.py` — knowledge retrieval, FTS, patterns
  - `git_helpers.py` — git operations, diff, worktree management
- `_SECTION_OWNERSHIP_MAP` and `_SECTION_MODULE_PATHS` in `orchestrator.py` map section names to module file paths.
- Wrappers: `cli.py` (imports `main` from `_core` directly), `__main__.py` (`python -m loop_kit`), `__init__.py` (version).
- Tests in `tests/test_orchestrator.py`.

## Coding Constraints

- Python 3.11+ (use `X | Y` union syntax, not `Union`).
- Internal functions are `_`-prefixed — do not rename them.
- All file I/O: `Path` objects, UTF-8 encoding.
- JSON output: `ensure_ascii=False, indent=2`.
- State contract: `state.json` is the single source of truth between outer and inner processes.
- Backend registry: use `register_backend()` to add backends, do not modify dispatch directly.
- Windows: prompts piped via stdin (8191 char CLI limit), use `os.name == "nt"` for platform checks.
- File locking: `_LoopLock` uses `msvcrt` (Windows) or `fcntl` (Unix).

## Testing

- `uv run --group dev pytest` to run all tests (e2e excluded by default via `addopts = -m "not e2e"`; run e2e separately with `uv run --group dev pytest -m e2e` — e2e runs in a `tmp_path` git repo and never commits to this repository).
- Use `tmp_path` fixture for filesystem tests.
- Mock `subprocess.run`/`subprocess.Popen` for dispatch tests.
- `_configure_loop_paths` mutates module globals — always pair with `monkeypatch.setattr`.

## Validation Commands

```bash
uv run ruff check src/loop_kit tests
uv run python -m py_compile src/loop_kit/orchestrator.py
uv run python -c "from loop_kit.orchestrator import *"
uv run --group dev pytest
```

**Grading is incremental against `HEAD`, never "all green" (T-6509).** This tree is red at `HEAD`:
`ruff check src/loop_kit tests` reports hundreds of findings (326 of them RUF001/2/3 on CJK
punctuation) and the full suite carries a handful of pre-existing failures. A criterion that says
"0 errors" or "0 failed" grades every change red and tells you nothing about the change, so grade
**what your diff adds**:

```bash
# lint: compare the same paths at HEAD against your worktree
git show HEAD:<path> > /tmp/head_copy.py && uv run ruff check /tmp/head_copy.py   # vs: uv run ruff check <path>
# a file that does not exist in HEAD has a baseline of 0 — the whole file is your diff
# tests: name the files you touched
uv run --group dev pytest -q tests/test_scope_rollback.py
```

Do **not** use `pytest --lf` as the criterion: `.pytest_cache/v/cache/lastfailed` persists failures
across runs and only drops an entry once that test runs and passes again, so it lists tests that
were red at some point rather than tests your diff made red. It tells you "this has been red
before", which is not the question.

Known-red inventory as of `95556a4` (2026-12-11, measured — a date-stamped snapshot, expected to
drift; do not treat as a gate):

| command | measured | note |
|---|---|---|
| `pytest -q` | 5 failed / 1167 passed / 1 skipped / 3 deselected | 4 in `tests/test_anchor_semantics.py`, 1 in `tests/test_intake_spec_drift.py` |
| `ruff check src/loop_kit tests` | 337 errors | 326 are RUF001/2/3 CJK punctuation |

If you fix part of that inventory, update the row — but never restore a hard-coded
"0 errors" criterion.
