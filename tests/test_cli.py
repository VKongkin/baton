import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import autopilot, cli  # noqa: E402


def make_repo():
    d = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    return d


class InitTests(unittest.TestCase):
    def test_init_creates_files_once_and_never_overwrites(self):
        root = make_repo()
        first = cli.ensure_init(root, say=lambda *_: None)
        self.assertEqual(sorted(first), ["agents/PROTOCOL.md", "agents/config.json",
                                         "agents/roles/director.md", "agents/roles/implementer.md",
                                         "agents/roles/reviewer.md"])
        (root / "agents" / "PROTOCOL.md").write_text("my own rules")
        self.assertEqual(cli.ensure_init(root, say=lambda *_: None), [])
        self.assertEqual((root / "agents" / "PROTOCOL.md").read_text(), "my own rules")
        cli.ensure_init(root, force=True, say=lambda *_: None)
        self.assertIn("Agent Protocol", (root / "agents" / "PROTOCOL.md").read_text())


    def test_init_seeds_project_roles_from_global_config(self):
        root = make_repo()
        global_cfg = root / "global.json"
        global_cfg.write_text(json.dumps({
            "config_version": 2,
            "roles": {
                "director": {"provider": "codex"},
                "implementer": {"provider": "antigravity"},
                "reviewer": {"provider": "claude"}
            }
        }))
        with patch.dict(os.environ, {"BATON_USER_CONFIG": str(global_cfg)}):
            cli.ensure_init(root, say=lambda *_: None)
        project_cfg = json.loads((root / "agents" / "config.json").read_text())
        self.assertEqual(project_cfg["roles"]["implementer"]["provider"], "antigravity")
        self.assertEqual(project_cfg["roles"]["reviewer"]["provider"], "claude")

    def test_template_config_is_valid_json_with_safe_defaults(self):
        cfg = json.loads(cli.template("config.json"))
        self.assertIsNone(cfg["test_cmd"])
        self.assertIn("agents/config.json", cfg["protected_paths"])

    def test_git_excludes_are_added_once_and_keep_protocol_visible(self):
        root = make_repo()
        cli.add_git_excludes(root)
        cli.add_git_excludes(root)
        text = (root / ".git" / "info" / "exclude").read_text()
        self.assertEqual(text.count("agents/handoff/"), 1)
        self.assertNotIn("agents/PROTOCOL.md", text)
        self.assertNotIn("agents/config.json", text)


class GoalParsingTests(unittest.TestCase):
    def test_words_are_joined_and_flags_split_out(self):
        goal, flags = cli.read_goal(["--no-wait", "add", "a", "health", "endpoint", "--quiet"])
        self.assertEqual(goal, "add a health endpoint")
        self.assertEqual(flags, ["--no-wait", "--quiet"])

    def test_goal_can_come_from_a_file(self):
        f = Path(tempfile.mkdtemp()) / "goal.txt"
        f.write_text("  build it\nwith details \n")
        goal, _ = cli.read_goal(["-f", str(f)])
        self.assertEqual(goal, "build it\nwith details")

    def test_empty_goal_and_unknown_option_exit(self):
        with self.assertRaises(SystemExit):
            cli.read_goal([])
        with self.assertRaises(SystemExit):
            cli.read_goal(["--bogus", "x"])


class ConfigLayerTests(unittest.TestCase):
    def test_project_overrides_personal_overrides_defaults(self):
        root = make_repo()
        (root / "agents").mkdir()
        user = root / "user.json"
        user.write_text(json.dumps({"codex_model": "personal-model", "max_steps": 7}))
        (root / "agents" / "config.json").write_text(json.dumps({"max_steps": 5, "_note": "ignored"}))
        with patch.object(autopilot, "AG", root / "agents"), patch.dict(os.environ, {"BATON_USER_CONFIG": str(user)}):
            cfg = autopilot.load_cfg()
        self.assertEqual(cfg["codex_model"], "personal-model")
        self.assertEqual(cfg["max_steps"], 5)

    def test_invalid_json_gives_a_clear_error(self):
        root = make_repo()
        (root / "agents").mkdir()
        (root / "agents" / "config.json").write_text("{broken")
        with patch.object(autopilot, "AG", root / "agents"), \
                patch.dict(os.environ, {"BATON_USER_CONFIG": str(root / "none.json")}):
            with self.assertRaises(SystemExit) as caught:
                autopilot.load_cfg()
        self.assertIn("not valid JSON", str(caught.exception))


if __name__ == "__main__":
    unittest.main()


class ContinueKeepsOriginalGoalTests(unittest.TestCase):
    def test_continue_steers_by_ledger_goal_and_adds_the_instruction_as_a_note(self):
        root = make_repo()
        subprocess.run(["git", "-C", str(root), "commit", "-q", "--allow-empty", "-m", "init"], check=True,
                       env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="a@b",
                                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="a@b"))
        ag = root / "agents"
        (ag / "handoff").mkdir(parents=True)
        (ag / "LEDGER.md").write_text("# Ledger\nGoal: Build the thing\nwith two lines\nStarted: now\n")
        seen = {}

        def fake_decide(cfg, step, goal, notes, sys_note, extra_check=None):
            seen.update(goal=goal, notes=list(notes))
            raise SystemExit(0)

        patches = [patch.object(autopilot, "REPO", root), patch.object(autopilot, "AG", ag),
                   patch.object(autopilot, "HANDOFF", ag / "handoff"), patch.object(autopilot, "LEDGER", ag / "LEDGER.md"),
                   patch.object(autopilot, "BACKUPS", ag / "backups"), patch.object(autopilot, "decide", fake_decide),
                   patch.object(autopilot, "TRK", autopilot.Tracker()),
                   patch.object(autopilot, "RUN_LOG", ag / "RUN.log"),
                   patch.object(autopilot, "STATUS_JSON", ag / "STATUS.json"),
                   patch.object(autopilot, "STATUS_TXT", ag / "STATUS.txt"),
                   patch.dict(os.environ, {"BATON_USER_CONFIG": str(root / "none.json")}),
                   patch.object(sys, "argv", ["baton", "--continue", "Use MIT"])]
        for p in patches:
            p.start()
        try:
            with self.assertRaises(SystemExit):
                autopilot.main()
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(seen["goal"], "Build the thing\nwith two lines")
        self.assertEqual(seen["notes"], ["Latest human instruction: Use MIT"])


class FinishReportTests(unittest.TestCase):
    def test_finish_writes_report_with_goal_and_calls_tracker(self):
        root = make_repo()
        ag = root / "agents"
        (ag / "handoff").mkdir(parents=True)
        trk = autopilot.Tracker()
        patches = [patch.object(autopilot, "REPO", root), patch.object(autopilot, "AG", ag),
                   patch.object(autopilot, "HANDOFF", ag / "handoff"), patch.object(autopilot, "TRK", trk),
                   patch.object(autopilot, "RUN_LOG", ag / "RUN.log"),
                   patch.object(autopilot, "STATUS_JSON", ag / "STATUS.json"),
                   patch.object(autopilot, "STATUS_TXT", ag / "STATUS.txt"),
                   patch.object(autopilot, "notify")]
        for p in patches:
            p.start()
        try:
            (root / "new.txt").write_text("x")
            autopilot.finish({}, "Build the thing", {}, "All built", "done", 3)
        finally:
            for p in reversed(patches):
                p.stop()
        report = (ag / "FINAL_REPORT.md").read_text()
        self.assertIn("Goal: Build the thing", report)
        self.assertEqual(trk.state, "done")


class DryRunTests(unittest.TestCase):
    def test_dry_run_previews_configured_roles_without_initializing_or_launching_agents(self):
        root = make_repo()
        (root / "agents").mkdir()
        (root / "agents" / "config.json").write_text(json.dumps({
            "config_version": 2,
            "roles": {
                "director": {"provider": "codex", "model": "o3-mini", "access": "read-only"},
                "implementer": {"provider": "antigravity", "model": None, "access": "read-write"},
                "reviewer": {"provider": "claude", "model": "sonnet", "access": "read-only"}
            }
        }))
        output = []
        with patch.object(cli, "require_root", return_value=root), \
             patch.object(autopilot, "AG", root / "agents"), \
             patch.object(cli, "ensure_init", side_effect=AssertionError("dry-run must not init")), \
             patch("builtins.print", side_effect=lambda *a, **k: output.append(" ".join(map(str, a)))), \
             patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"), \
             patch.object(sys, "argv", ["baton"]):
            result = cli.cmd_run(["--dry-run", "build a page"])
        rendered = "\n".join(output)
        self.assertEqual(result, 0)
        self.assertIn("DIRECTOR", rendered)
        self.assertIn("IMPLEMENTER", rendered)
        self.assertIn("REVIEWER", rendered)
        self.assertIn("antigravity", rendered)
        self.assertIn("agy", rendered)
        self.assertIn("claude", rendered)
        self.assertIn("sonnet", rendered)
        self.assertIn("No agents will be launched", rendered)
        self.assertFalse((root / "agents" / "PROTOCOL.md").exists())

    def test_dry_run_reports_missing_provider_executable(self):
        root = make_repo()
        (root / "agents").mkdir()
        (root / "agents" / "config.json").write_text(json.dumps({
            "roles": {
                "director": {"provider": "codex"},
                "implementer": {"provider": "junie"},
                "reviewer": {"provider": "antigravity"}
            }
        }))
        output = []
        with patch.object(cli, "require_root", return_value=root), \
             patch.object(autopilot, "AG", root / "agents"), \
             patch("builtins.print", side_effect=lambda *a, **k: output.append(" ".join(map(str, a)))), \
             patch("shutil.which", return_value=None):
            result = cli.cmd_run(["--dry-run", "check"])
        self.assertEqual(result, 1)
        self.assertIn("NOT FOUND", "\n".join(output))

    def test_dry_run_reports_custom_provider_without_command_as_configuration_error(self):
        root = make_repo()
        (root / "agents").mkdir()
        (root / "agents" / "config.json").write_text(json.dumps({
            "roles": {
                "director": {"provider": "codex"},
                "implementer": {"provider": "custom"},
                "reviewer": {"provider": "claude"}
            },
            "providers": {"custom": {"enabled": True}}
        }))
        output = []
        with patch.object(cli, "require_root", return_value=root), \
             patch.object(autopilot, "AG", root / "agents"), \
             patch("builtins.print", side_effect=lambda *a, **k: output.append(" ".join(map(str, a)))), \
             patch("shutil.which", return_value="/usr/bin/fake"):
            result = cli.cmd_run(["--dry-run", "check custom provider"])
        rendered = "\n".join(output)
        self.assertEqual(result, 1)
        self.assertIn("Configuration:     ERROR", rendered)
        self.assertIn("custom provider requires", rendered)

    def test_read_goal_accepts_new_flag(self):
        goal, flags = cli.read_goal(["--new", "fresh", "start"])
        self.assertEqual(goal, "fresh start")
        self.assertIn("--new", flags)

    def test_read_goal_accepts_dry_run_flag(self):
        goal, flags = cli.read_goal(["--dry-run", "show", "plan"])
        self.assertEqual(goal, "show plan")
        self.assertIn("--dry-run", flags)


class JobCommandTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo()
        (self.root / "agents").mkdir()
        self.patches = [patch.object(cli, "require_root", return_value=self.root),
                        patch.object(autopilot, "AG", self.root / "agents"),
                        patch.object(autopilot, "REPO", self.root),
                        patch.object(autopilot, "STATUS_JSON", self.root / "agents" / "STATUS.json")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def test_note_is_queued_for_the_director(self):
        out = []
        with patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            self.assertEqual(cli.main(["note", "use", "PostgreSQL"]), 0)
        self.assertEqual([n["text"] for n in autopilot.take_inbox()], ["use PostgreSQL"])
        self.assertIn("No run is active", out[0])

    def test_unfinished_job_question_only_when_interactive(self):
        autopilot.write_job({"id": "j1", "goal": "Old goal", "state": "blocked", "last_step": 3})
        with patch.object(sys.stdin, "isatty", return_value=False), patch("builtins.print"):
            self.assertFalse(cli.unfinished_job_choice(autopilot, "new"))
        for answer, expected in (("c", True), ("n", False), ("q", None)):
            with patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.print"), \
                    patch("builtins.input", return_value=answer):
                self.assertIs(cli.unfinished_job_choice(autopilot, "new"), expected)
        autopilot.write_job({"id": "j2", "goal": "Done goal", "state": "done"})
        self.assertFalse(cli.unfinished_job_choice(autopilot, "new"))

    def test_history_and_memory_commands(self):
        autopilot.write_job({"id": "20261207-140000", "goal": "Add health endpoint", "state": "done",
                             "created": 1796650000, "last_step": 5})
        out = []
        with patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            cli.main(["history"])
            cli.main(["memory", "add", "API", "lives", "in", "src/api"])
            cli.main(["memory"])
        text = "\n".join(out)
        self.assertIn("* 20261207-140000   done", text)
        self.assertIn("Add health endpoint", text)
        self.assertIn("- API lives in src/api", text)

    def test_help_lists_new_commands(self):
        for word in ("baton note", "baton history", "baton tail", "baton memory", "--new"):
            self.assertIn(word, cli.HELP)
