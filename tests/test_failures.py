import datetime
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import failures  # noqa: E402

NOW = datetime.datetime(2026, 12, 7, 14, 0, 0).timestamp()


def classify(stdout="", stderr="", code=1, **kw):
    kw.setdefault("now", NOW)
    return failures.classify("implementer", "codex", code, stdout, stderr, **kw)


class ClassifyTests(unittest.TestCase):
    def test_successful_long_answer_mentioning_limits_is_not_a_failure(self):
        report = "Summary\n" + "Added usage limit checks and a rate limit middleware.\n" * 30
        self.assertIsNone(classify(report, "", code=0))

    def test_successful_answer_with_json_is_never_scanned(self):
        answer = '```json\n{"next":"done","memory":["Free plan has a 5-hour limit"]}\n```'
        self.assertIsNone(classify(answer, "", code=0))

    def test_claude_usage_limit_reports_reset_epoch(self):
        f = classify("Claude AI usage limit reached|1796655600")
        self.assertEqual(f.kind, "usage_limit")
        self.assertTrue(f.blocking)
        self.assertEqual(f.resets_at, 1796655600.0)
        self.assertIn("baton continue", f.hint)
        self.assertIn("baton setup", f.hint)

    def test_codex_usage_limit_with_relative_reset(self):
        f = classify("", "ERROR: You've hit your usage limit. Upgrade to Pro or try again in 2 hours 5 minutes.")
        self.assertEqual(f.kind, "usage_limit")
        self.assertAlmostEqual(f.resets_at, NOW + 2 * 3600 + 5 * 60, delta=1)
        self.assertIn("usage limit", f.detail)

    def test_disguised_limit_on_successful_exit_is_caught_when_output_is_a_bare_message(self):
        f = classify("Claude AI usage limit reached|1796655600", code=0)
        self.assertEqual(f.kind, "usage_limit")

    def test_per_minute_rate_limit_is_transient_not_a_plan_limit(self):
        f = classify("", "Rate limit reached for requests per minute. Please retry after 20 seconds")
        self.assertEqual(f.kind, "rate_limit")
        self.assertTrue(f.transient)
        self.assertFalse(f.blocking)
        self.assertAlmostEqual(f.retry_after, 20, delta=1)

    def test_api_429_is_rate_limit(self):
        self.assertEqual(classify("", "API Error: 429 {\"type\":\"error\"}").kind, "rate_limit")

    def test_not_signed_in_hint_names_the_login_command(self):
        f = classify("", "Error: not logged in. Please run `codex login`.")
        self.assertEqual(f.kind, "auth")
        self.assertIn("codex login", f.hint)

    def test_stray_line_number_is_not_an_auth_error(self):
        f = classify("", "Traceback (most recent call last):\n  File \"x.py\", line 401, in main\nKeyError: 'a'")
        self.assertEqual(f.kind, "crash")
        self.assertIn("KeyError", f.detail)

    def test_last_error_wins_over_an_echoed_prompt(self):
        stderr = ("User instructions: remember the 5-hour limit of the free plan\n" + "working...\n" * 5
                  + "stream error: connection refused")
        self.assertEqual(classify("", stderr).kind, "network")

    def test_missing_and_timeout_and_empty(self):
        self.assertEqual(classify(missing=True, command="codex").kind, "not_installed")
        timed = classify(timed_out=True, timeout_min=45)
        self.assertEqual(timed.kind, "timeout")
        self.assertIn("45 min", timed.hint)
        self.assertEqual(classify("", "", code=0, ok_output=False).kind, "empty")

    def test_headless_permission_denial_on_successful_exit(self):
        f = failures.classify("reviewer", "antigravity", 0, "partial review", "tool read_file: cannot prompt",
                              check_denied=True)
        self.assertEqual(f.kind, "permission")
        self.assertIn('mode to "auto"', f.hint)

    def test_structured_error_from_claude_stream(self):
        f = classify("", "", code=0, reported_error="error_max_turns")
        self.assertEqual(f.kind, "crash")


class ResetParsingTests(unittest.TestCase):
    def test_clock_time_with_am_pm(self):
        reset = failures.parse_reset("limit reached, resets 3pm (Asia/Phnom_Penh)", NOW)
        self.assertEqual(datetime.datetime.fromtimestamp(reset).strftime("%H:%M"), "15:00")

    def test_clock_time_that_already_passed_means_tomorrow(self):
        reset = failures.parse_reset("try again at 9:30 AM", NOW)
        self.assertGreater(reset, NOW)
        self.assertEqual(datetime.datetime.fromtimestamp(reset).strftime("%H:%M"), "09:30")

    def test_iso_timestamp(self):
        reset = failures.parse_reset("quota resets at 2026-12-07T16:00:00+00:00", NOW)
        self.assertEqual(reset, datetime.datetime(2026, 12, 7, 16, tzinfo=datetime.timezone.utc).timestamp())

    def test_ambiguous_bare_hour_is_ignored(self):
        self.assertIsNone(failures.parse_reset("resets 3", NOW))

    def test_reset_text_is_human_readable(self):
        f = failures.Failure("usage_limit", "director", "codex", resets_at=time.time() + 3700)
        self.assertRegex(f.reset_text(), r"^\d\d:\d\d \(in 1h0[01]m\)$")


if __name__ == "__main__":
    unittest.main()
