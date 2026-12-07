"""T-6311: expected_output must express a lower bound, not a string equality."""

from __future__ import annotations

from loop_kit import orchestrator

_exec = orchestrator._execute_verification_check


class TestExpectedOutputLowerBound:
    """The regression that made a correct round red (T-6311, 2026-12-06)."""

    def test_more_tests_than_predicted_passes(self) -> None:
        # The exact T-6311 shape: card said 52, run produced 54.
        r = _exec({"command": "python3 -c 'print(\"54 passed in 0.95s\")'",
                   "expected_output": ">=52 passed", "timeout_sec": 10})
        assert r["passed"] is True, r.get("expected_mismatch")
        assert r["expected_mismatch"] == ""

    def test_exactly_threshold_passes(self) -> None:
        r = _exec({"command": "python3 -c 'print(\"52 passed\")'",
                   "expected_output": ">=52 passed", "timeout_sec": 10})
        assert r["passed"] is True

    def test_fewer_than_threshold_fails_with_reason(self) -> None:
        r = _exec({"command": "python3 -c 'print(\"51 passed\")'",
                   "expected_output": ">=52 passed", "timeout_sec": 10})
        assert r["passed"] is False
        assert "at least 52" in r["expected_mismatch"]
        assert "found 51" in r["expected_mismatch"]

    def test_label_absent_fails_with_distinct_reason(self) -> None:
        r = _exec({"command": "python3 -c 'print(\"all good\")'",
                   "expected_output": ">=52 passed", "timeout_sec": 10})
        assert r["passed"] is False
        assert "found none" in r["expected_mismatch"]

    def test_threshold_tolerates_spacing(self) -> None:
        r = _exec({"command": "python3 -c 'print(\"7 passed\")'",
                   "expected_output": ">= 5 passed", "timeout_sec": 10})
        assert r["passed"] is True


class TestExpectedOutputForms:
    def test_bare_literal_still_works(self) -> None:
        # Backwards compatibility: existing cards must not change meaning.
        r = _exec({"command": "python3 -c 'print(42)'",
                   "expected_output": "42", "timeout_sec": 10})
        assert r["passed"] is True

    def test_bare_literal_miss_fails(self) -> None:
        r = _exec({"command": "python3 -c 'print(42)'",
                   "expected_output": "WRONG", "timeout_sec": 10})
        assert r["passed"] is False
        assert "not found in output" in r["expected_mismatch"]

    def test_regex_form(self) -> None:
        r = _exec({"command": "python3 -c 'print(\"54 passed in 0.9s\")'",
                   "expected_output": r"re:\d+ passed", "timeout_sec": 10})
        assert r["passed"] is True

    def test_regex_can_pin_exact_count(self) -> None:
        r = _exec({"command": "python3 -c 'print(\"54 passed\")'",
                   "expected_output": r"re:^54 passed$", "timeout_sec": 10})
        assert r["passed"] is True
        r2 = _exec({"command": "python3 -c 'print(\"52 passed\")'",
                    "expected_output": r"re:^54 passed$", "timeout_sec": 10})
        assert r2["passed"] is False

    def test_invalid_regex_fails_closed_naming_the_card_defect(self) -> None:
        r = _exec({"command": "python3 -c 'print(1)'",
                   "expected_output": "re:[unclosed", "timeout_sec": 10})
        assert r["passed"] is False
        assert "invalid expected_output regex" in r["expected_mismatch"]

    def test_empty_expected_ignores_output(self) -> None:
        r = _exec({"command": "python3 -c 'print(\"anything\")'",
                   "expected_output": "", "timeout_sec": 10})
        assert r["passed"] is True

    def test_nonzero_exit_still_fails_even_if_pattern_present(self) -> None:
        # The lower-bound change must not let a failing command through.
        r = _exec({"command": "python3 -c 'print(\"52 passed\"); raise SystemExit(3)'",
                   "expected_output": ">=52 passed", "timeout_sec": 10})
        assert r["passed"] is False
        assert r["exit_code"] == 3
        assert r["expected_mismatch"] == ""


class TestFailureMessageCarriesTheReason:
    def test_message_names_spec_mismatch_not_just_exit_code(self) -> None:
        r = _exec({"command": "python3 -c 'print(\"51 passed\")'",
                   "expected_output": ">=52 passed", "timeout_sec": 10})
        msg = orchestrator._verification_failure_message(r)
        assert "exit=0" in msg
        assert "expected_output not satisfied" in msg
        assert "at least 52" in msg

    def test_message_stays_quiet_when_command_itself_failed(self) -> None:
        r = _exec({"command": "python3 -c 'raise SystemExit(2)'",
                   "expected_output": ">=1 passed", "timeout_sec": 10})
        msg = orchestrator._verification_failure_message(r)
        assert "exit=2" in msg
        assert "expected_output not satisfied" not in msg


class TestExpectedOutputPicksTheRelevantNumber:
    """A log can carry several '<N> <label>' fragments; the largest decides."""

    def test_largest_count_wins_over_earlier_small_one(self) -> None:
        # e.g. a skipped run reported first, the full run after it
        out = '3 passed\\n54 passed in 0.9s'
        r = _exec({"command": f"python3 -c 'print(\"{out}\")'",
                   "expected_output": ">=52 passed", "timeout_sec": 10})
        assert r["passed"] is True

    def test_thousands_separator_is_parsed(self) -> None:
        r = _exec({"command": "python3 -c 'print(\"1,254 passed\")'",
                   "expected_output": ">=1200 passed", "timeout_sec": 10})
        assert r["passed"] is True
