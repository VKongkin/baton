import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import stream  # noqa: E402


class RunStreamingTests(unittest.TestCase):
    def test_lines_arrive_in_order_and_full_output_is_kept(self):
        seen = []
        code = ("import sys, time\n"
                "for i in range(3):\n"
                "    print(f'step {i}', flush=True); time.sleep(0.05)\n"
                "print('oops', file=sys.stderr, flush=True)\n"
                "sys.exit(3)\n")
        res = stream.run_streaming([sys.executable, "-c", code], ".", 30, lambda name, line: seen.append((name, line)))
        self.assertEqual(res.returncode, 3)
        self.assertEqual([l for n, l in seen if n == "stdout"], ["step 0", "step 1", "step 2"])
        self.assertIn(("stderr", "oops"), seen)
        self.assertIn("step 2", res.stdout)
        self.assertFalse(res.timed_out)

    def test_carriage_return_progress_updates_are_separate_lines(self):
        seen = []
        code = "import sys; sys.stdout.write('10%\\r50%\\r100%\\n'); sys.stdout.flush()"
        stream.run_streaming([sys.executable, "-c", code], ".", 30, lambda name, line: seen.append(line))
        self.assertEqual(seen, ["10%", "50%", "100%"])

    def test_timeout_kills_the_process(self):
        res = stream.run_streaming([sys.executable, "-c", "import time; time.sleep(30)"], ".", 0.5)
        self.assertTrue(res.timed_out)
        self.assertLess(res.seconds, 10)

    def test_agents_get_no_stdin(self):
        # codex exec reads "additional input" from a non-terminal stdin; an inherited open pipe would hang it.
        code = "import sys; print('stdin=%r' % sys.stdin.read())"
        res = stream.run_streaming([sys.executable, "-c", code], ".", 10)
        self.assertFalse(res.timed_out)
        self.assertIn("stdin=''", res.stdout)

    def test_missing_executable_raises(self):
        with self.assertRaises(FileNotFoundError):
            stream.run_streaming(["baton-no-such-cli-xyz"], ".", 5)


class ParserTests(unittest.TestCase):
    def test_text_parser_cleans_ansi_codex_stamps_noise_and_repeats(self):
        p = stream.TextParser()
        self.assertEqual(p.feed("stdout", "\x1b[32m[2026-12-07T14:00:00] exec git status\x1b[0m"), "exec git status")
        self.assertIsNone(p.feed("stdout", "exec git status"))
        self.assertIsNone(p.feed("stdout", "\u2500\u2500\u2500\u2500"))
        self.assertIsNone(p.feed("stdout", "   "))

    def test_claude_stream_events_become_activity_and_final_text(self):
        p = stream.ClaudeStreamParser("/repo")
        events = [
            {"type": "system", "subtype": "init", "model": "claude-sonnet"},
            {"type": "assistant", "message": {"content": [
                {"type": "thinking", "thinking": "Need to look at the app first"},
                {"type": "tool_use", "name": "Read", "input": {"file_path": "/repo/src/app.py"}}]}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}}]}},
            {"type": "result", "subtype": "success", "is_error": False, "result": "All done. VERDICT: PASS",
             "num_turns": 4, "total_cost_usd": 0.1234},
        ]
        out = [p.feed("stdout", json.dumps(e)) for e in events]
        self.assertEqual(out[0], "session started (model claude-sonnet)")
        self.assertEqual(out[1].splitlines(), ["thinking: Need to look at the app first", "Read src/app.py"])
        self.assertEqual(out[2], "$ pytest -q")
        self.assertEqual(out[3], "finished: success, 4 turns, $0.12")
        self.assertEqual(p.final("raw json"), "All done. VERDICT: PASS")
        self.assertFalse(p.is_error)

    def test_claude_error_result_is_reported(self):
        p = stream.ClaudeStreamParser()
        p.feed("stdout", json.dumps({"type": "result", "subtype": "success", "is_error": True,
                                     "result": "Claude AI usage limit reached|1796655600"}))
        self.assertTrue(p.is_error)
        self.assertIn("usage limit", p.error_text)

    def test_claude_parser_falls_back_to_plain_text(self):
        p = stream.ClaudeStreamParser()
        self.assertEqual(p.feed("stdout", "error: unknown option --verbose"), "error: unknown option --verbose")
        self.assertEqual(p.final("error: unknown option --verbose"), "error: unknown option --verbose")


class TranscriptTests(unittest.TestCase):
    def test_lines_are_timestamped_and_size_capped(self):
        path = Path(tempfile.mkdtemp()) / "sub" / "t.log"
        t = stream.Transcript(path, "start", max_bytes=200)
        for i in range(50):
            t.write(f"line {i}")
        t.close()
        text = path.read_text()
        self.assertRegex(text.splitlines()[0], r"^\d\d:\d\d:\d\d ===== start =====$")
        self.assertIn("transcript truncated", text)
        self.assertLess(len(text), 400)

    def test_none_path_is_a_no_op(self):
        t = stream.Transcript(None)
        t.write("x")
        t.close()


if __name__ == "__main__":
    unittest.main()
