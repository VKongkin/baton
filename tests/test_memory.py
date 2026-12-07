import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import memory  # noqa: E402


class MemoryFileTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "agents" / "MEMORY.md"

    def test_add_creates_file_dedupes_and_keeps_user_notes(self):
        self.assertTrue(memory.add(self.path, "Learned facts", "Tests run with `make test`  _(job a, step 1)_"))
        self.assertFalse(memory.add(self.path, "Learned facts", "tests run with `make test`  _(job b, step 4)_"))
        memory.add_note(self.path, "Never touch the billing module")
        text = self.path.read_text()
        self.assertEqual(text.count("make test"), 1)
        self.assertIn("- Never touch the billing module", text.split(memory.MARKER)[0])

    def test_key_updates_one_job_line_in_place(self):
        memory.add(self.path, "Recent jobs", "[job1] RUNNING", key="[job1]")
        memory.add(self.path, "Recent jobs", "[job2] DONE", key="[job2]")
        memory.add(self.path, "Recent jobs", "[job1] DONE", key="[job1]")
        bullets = memory.load(self.path).bullets("Recent jobs")
        self.assertEqual(bullets, ["- [job1] DONE", "- [job2] DONE"])

    def test_sections_are_bounded_oldest_first(self):
        for i in range(memory.LIMITS["Decisions"] + 5):
            memory.add(self.path, "Decisions", f"decision {i}")
        bullets = memory.load(self.path).bullets("Decisions")
        self.assertEqual(len(bullets), memory.LIMITS["Decisions"])
        self.assertEqual(bullets[0], "- decision 5")

    def test_user_deletions_are_kept(self):
        memory.add(self.path, "Learned facts", "wrong fact")
        memory.add(self.path, "Learned facts", "right fact")
        self.path.write_text(self.path.read_text().replace("- wrong fact\n", ""))
        memory.add(self.path, "Learned facts", "another fact")
        text = self.path.read_text()
        self.assertNotIn("wrong fact", text)
        self.assertIn("right fact", text)

    def test_file_without_marker_is_treated_as_user_notes(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("# My notes\n- use pnpm\n")
        memory.add(self.path, "Decisions", "Q: db? A: postgres")
        text = self.path.read_text()
        self.assertTrue(text.startswith("# My notes\n- use pnpm\n"))
        self.assertIn("- Q: db? A: postgres", text)


class PromptTextTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "MEMORY.md"

    def test_missing_or_empty_memory_gives_no_prompt_text(self):
        self.assertEqual(memory.prompt_text(self.path), "")
        memory.ensure(self.path)
        self.assertEqual(memory.prompt_text(self.path), "")

    def test_template_boilerplate_is_not_sent_but_notes_and_sections_are(self):
        memory.add_note(self.path, "API lives in src/api")
        memory.add(self.path, "Decisions", "Q: license? A: MIT")
        memory.add(self.path, "Recent jobs", "[j1] DONE add health endpoint", key="[j1]")
        text = memory.prompt_text(self.path)
        self.assertIn("API lives in src/api", text)
        self.assertIn("## Decisions\n- Q: license? A: MIT", text)
        self.assertIn("[j1] DONE", text)
        self.assertNotIn("<!--", text)
        self.assertNotIn("Baton gives this file", text)
        self.assertNotIn("Recent jobs", memory.prompt_text(self.path, history=False))

    def test_budget_drops_old_job_history_before_facts(self):
        memory.add(self.path, "Learned facts", "important fact")
        for i in range(15):
            memory.add(self.path, "Recent jobs", f"[j{i}] " + "x" * 80, key=f"[j{i}]")
        text = memory.prompt_text(self.path, max_chars=400)
        self.assertLessEqual(len(text), 400)
        self.assertIn("important fact", text)
        self.assertIn("[j14]", text)
        self.assertNotIn("[j0]", text)


class SanitizeTests(unittest.TestCase):
    def test_keeps_short_plain_facts_only(self):
        facts = memory.sanitize_facts(["Run tests with `pytest -q`", 42, "", "api_key = sk-abcdefghijklmnop",
                                       "a" * 500, "fourth", "fifth"])
        self.assertEqual(facts[0], "Run tests with `pytest -q`")
        self.assertEqual(len(facts[1]), 300)
        self.assertEqual(len(facts), 3)
        self.assertFalse(any("sk-" in f for f in facts))
        self.assertEqual(memory.sanitize_facts("not a list"), [])


if __name__ == "__main__":
    unittest.main()
