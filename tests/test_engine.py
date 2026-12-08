"""Engine behaviour added in 0.3: failure handling, live activity, jobs, notes and project memory."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import autopilot, failures, memory  # noqa: E402

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="a@b", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="a@b")


def make_repo():
    root = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "--allow-empty", "-m", "init"], check=True, env=GIT_ENV)
    (root / "agents" / "handoff").mkdir(parents=True)
    return root


class Sandbox(unittest.TestCase):
    """Point every module-level path at a fresh repository and use a fresh tracker."""

    def setUp(self):
        self.root = make_repo()
        ag = self.root / "agents"
        self.ag = ag
        self.trk = autopilot.Tracker()
        self.patches = [patch.object(autopilot, "REPO", self.root), patch.object(autopilot, "AG", ag),
                        patch.object(autopilot, "HANDOFF", ag / "handoff"),
                        patch.object(autopilot, "LEDGER", ag / "LEDGER.md"),
                        patch.object(autopilot, "BACKUPS", ag / "backups"),
                        patch.object(autopilot, "RUN_LOG", ag / "RUN.log"),
                        patch.object(autopilot, "STATUS_JSON", ag / "STATUS.json"),
                        patch.object(autopilot, "STATUS_TXT", ag / "STATUS.txt"),
                        patch.object(autopilot, "TRK", self.trk),
                        patch.object(autopilot, "notify"),
                        patch.dict(os.environ, {"BATON_USER_CONFIG": str(self.root / "none.json")})]
        for p in self.patches:
            p.start()
        autopilot.JOB.clear()
        autopilot.RUN_CFG.clear()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        autopilot.JOB.clear()
        autopilot.RUN_CFG.clear()


def failure(kind, **kw):
    return failures.Failure(kind, "implementer", "codex", detail=f"{kind} detail", hint="do x", **kw)


class RetryTests(Sandbox):
    def cfg(self, **kw):
        cfg = {"transient_retries": 2, "retry_backoff_sec": 1, "wait_on_limit_min": 0, "max_minutes": 60}
        cfg.update(kw)
        return cfg

    def test_transient_failure_is_retried_when_nothing_changed(self):
        err = autopilot.AgentError("busy", failure("rate_limit"))
        with patch.object(autopilot, "run_agent", side_effect=[err, "ok"]) as run, \
                patch.object(self.trk, "pause") as pause:
            out = autopilot.call(self.cfg(), "codex (implementer)", ["x"], self.root / "o.md",
                                 retry_guard=lambda: True)
        self.assertEqual(out, "ok")
        self.assertEqual(run.call_count, 2)
        pause.assert_called_once()
        self.assertEqual(self.trk.counts["retries"], 1)

    def test_transient_failure_after_file_changes_is_not_retried(self):
        err = autopilot.AgentError("busy", failure("rate_limit"))
        with patch.object(autopilot, "run_agent", side_effect=[err, "ok"]) as run, \
                patch.object(self.trk, "pause"):
            with self.assertRaises(autopilot.AgentError):
                autopilot.call(self.cfg(), "codex (implementer)", ["x"], self.root / "o.md",
                               retry_guard=lambda: False)
        self.assertEqual(run.call_count, 1)

    def test_retries_are_bounded(self):
        err = autopilot.AgentError("busy", failure("network"))
        with patch.object(autopilot, "run_agent", side_effect=[err, err, err, "ok"]) as run, \
                patch.object(self.trk, "pause"):
            with self.assertRaises(autopilot.AgentError):
                autopilot.call(self.cfg(), "l", ["x"], self.root / "o.md", retry_guard=lambda: True)
        self.assertEqual(run.call_count, 3)

    def test_usage_limit_is_not_retried_unless_waiting_is_enabled(self):
        f = failure("usage_limit", resets_at=time.time() + 120)
        err = autopilot.AgentUnavailable("limit", f)
        with patch.object(autopilot, "run_agent", side_effect=[err, "ok"]), patch.object(self.trk, "pause"):
            with self.assertRaises(autopilot.AgentUnavailable):
                autopilot.call(self.cfg(), "l", ["x"], self.root / "o.md", retry_guard=lambda: True)
        with patch.object(autopilot, "run_agent", side_effect=[err, "ok"]), \
                patch.object(self.trk, "pause") as pause:
            out = autopilot.call(self.cfg(wait_on_limit_min=5), "l", ["x"], self.root / "o.md",
                                 retry_guard=lambda: True)
        self.assertEqual(out, "ok")
        self.assertGreater(pause.call_args.args[0], 120)

    def test_timeouts_are_never_retried(self):
        err = autopilot.AgentTimeout("slow", failure("timeout"))
        with patch.object(autopilot, "run_agent", side_effect=[err, "ok"]) as run:
            with self.assertRaises(autopilot.AgentTimeout):
                autopilot.call(self.cfg(), "l", ["x"], self.root / "o.md", retry_guard=lambda: True)
        self.assertEqual(run.call_count, 1)


class RunAgentTests(Sandbox):
    """run_agent against a real (fake) CLI configured as the custom provider."""

    def cfg(self, script):
        fake = self.root / "fake_agent.py"
        fake.write_text(script)
        cfg = json.loads(json.dumps(autopilot.DEFAULTS))
        for role in cfg["roles"].values():
            role.update(provider="custom", model=None)
        cfg["providers"]["custom"] = {"command": f"{sys.executable} {fake} {{prompt}}", "enabled": True}
        return cfg

    def test_activity_is_streamed_to_tracker_and_transcript(self):
        cfg = self.cfg("import time\nfor s in ('reading src/app.py', 'editing src/app.py', 'All done'):\n"
                       "    print(s, flush=True); time.sleep(0.05)\n")
        seen = []
        transcript = self.ag / "transcripts" / "001-implementer-custom.log"
        with patch.object(self.trk, "activity", side_effect=seen.append):
            out = autopilot.run_agent(cfg, "custom (implementer)", autopilot.implementer_cmd(cfg, "go"),
                                      self.ag / "handoff" / "001-implementer-result.md", role="implementer",
                                      provider="custom", transcript=transcript)
        self.assertEqual(seen, ["reading src/app.py", "editing src/app.py", "All done"])
        self.assertIn("All done", out)
        log = transcript.read_text()
        self.assertRegex(log, r"\d\d:\d\d:\d\d editing src/app\.py")
        self.assertIn("exit 0", log)

    def test_usage_limit_raises_agent_unavailable_with_hint(self):
        cfg = self.cfg("import sys\nprint('ERROR: You have hit your usage limit. Try again in 45 minutes.', "
                       "file=sys.stderr)\nsys.exit(1)\n")
        with self.assertRaises(autopilot.AgentUnavailable) as caught:
            autopilot.run_agent(cfg, "custom (implementer)", autopilot.implementer_cmd(cfg, "go"),
                                self.ag / "handoff" / "r.md", role="implementer", provider="custom")
        f = caught.exception.failure
        self.assertEqual(f.kind, "usage_limit")
        self.assertAlmostEqual(f.resets_at, time.time() + 45 * 60, delta=30)

    def test_missing_cli_is_reported_as_not_installed(self):
        cfg = self.cfg("")
        cfg["providers"]["custom"]["command"] = "baton-no-such-cli-xyz {prompt}"
        with self.assertRaises(autopilot.AgentUnavailable) as caught:
            autopilot.run_agent(cfg, "custom (director)", autopilot.director_cmd(cfg, self.root / "o", "go"),
                                self.ag / "handoff" / "d.md", role="director", provider="custom")
        self.assertEqual(caught.exception.failure.kind, "not_installed")


    def test_cli_blocked_by_a_sandbox_raises_agent_unavailable(self):
        cfg = self.cfg("import sys\nprint('Error: failed to initialize in-process app-server client: "
                       "Operation not permitted (os error 1)', file=sys.stderr)\nsys.exit(1)\n")
        with self.assertRaises(autopilot.AgentUnavailable) as caught:
            autopilot.run_agent(cfg, "custom (director)", autopilot.director_cmd(cfg, self.root / "o", "go"),
                                self.ag / "handoff" / "d.md", role="director", provider="custom")
        self.assertEqual(caught.exception.failure.kind, "sandboxed")

    def test_a_stopped_run_is_never_reported_as_smooth(self):
        self.trk.failure_box(failure("crash"), (), "STOPPED")
        self.assertEqual(self.trk.health(), "TROUBLE")


class JobTests(Sandbox):
    def test_archive_moves_the_whole_previous_job_and_history_lists_it(self):
        (self.ag / "handoff" / "001-implementer-task.md").write_text("task")
        (self.ag / "transcripts").mkdir()
        (self.ag / "transcripts" / "001-implementer-junie.log").write_text("log")
        (self.ag / "LEDGER.md").write_text("# Ledger\nGoal: Old goal\nStarted: x\n")
        autopilot.write_job({"id": "20261201-100000", "goal": "Old goal", "state": "blocked", "created": 1.0})
        legacy = self.ag / "archive" / "20250101-000000"
        legacy.mkdir(parents=True)
        (legacy / "001-director.md").write_text("old")
        dest = autopilot.archive_job(autopilot.read_job())
        self.assertEqual(dest.name, "20261201-100000")
        self.assertTrue((dest / "handoff" / "001-implementer-task.md").exists())
        self.assertTrue((dest / "transcripts" / "001-implementer-junie.log").exists())
        self.assertTrue((dest / "LEDGER.md").exists())
        self.assertFalse((self.ag / "JOB.json").exists())
        self.assertEqual(list((self.ag / "handoff").iterdir()), [])
        jobs = autopilot.list_jobs()
        self.assertEqual([j["id"] for j in jobs], ["20261201-100000", "20250101-000000"])
        self.assertEqual(jobs[0]["state"], "blocked")
        self.assertEqual(jobs[1]["state"], "archived")

    def test_notes_round_trip_once(self):
        autopilot.queue_note("use PostgreSQL")
        autopilot.queue_note("keep the API stable")
        self.assertEqual([n["text"] for n in autopilot.take_inbox()], ["use PostgreSQL", "keep the API stable"])
        self.assertEqual(autopilot.take_inbox(), [])

    def test_active_run_ignores_own_and_dead_processes(self):
        status = self.ag / "STATUS.json"
        status.write_text(json.dumps({"state": "running", "pid": os.getpid()}))
        self.assertIsNone(autopilot.active_run())
        status.write_text(json.dumps({"state": "running", "pid": os.getppid(), "goal": "g"}))
        self.assertEqual(autopilot.active_run()["goal"], "g")
        status.write_text(json.dumps({"state": "done", "pid": os.getppid()}))
        self.assertIsNone(autopilot.active_run())


class StatusRenderTests(unittest.TestCase):
    def test_running_status_shows_activity_transcript_and_stall_warning(self):
        now = time.time()
        text = autopilot.render_status({
            "state": "running", "pid": os.getpid(), "goal": "Build it", "t0": now - 600, "updated": now,
            "job_id": "20261207-140000", "now": {"desc": "junie (implementer): add endpoint", "role": "implementer",
                                               "started": now - 900, "activity": "Edit src/app.py",
                                               "activity_at": now - 700,
                                               "transcript": "agents/transcripts/003-implementer-junie.log"}})
        self.assertIn("Doing:     Edit src/app.py", text)
        self.assertIn("baton tail -f", text)
        self.assertIn("no output for 11m", text)
        self.assertIn("[job 20261207-140000]", text)

    def test_paused_status_explains_reset_and_next_step(self):
        now = time.time()
        f = failures.Failure("usage_limit", "implementer", "junie", "You've hit your limit", "wait, then continue",
                             resets_at=now + 1800)
        text = autopilot.render_status({"state": "blocked", "pid": 999999, "goal": "g", "t0": now, "updated": now,
                                        "blocked": f.to_dict()})
        self.assertIn("Paused:    implementer (junie): usage limit reached", text)
        self.assertRegex(text, r"\(in (29m5\ds|30m00s)\)")
        self.assertIn("Baton:     PAUSED", text)
        self.assertIn("Next:      wait, then continue", text)

    def test_finished_status_suggests_how_to_continue(self):
        text = autopilot.render_status({"state": "done", "pid": 1, "goal": "g"})
        self.assertIn('baton continue "..."', text)


class MainFlowTests(Sandbox):
    def run_main(self, argv, decide):
        with patch.object(autopilot, "decide", decide), patch.object(sys, "argv", ["baton", *argv]), \
                patch.object(autopilot, "run_tests", return_value=(None, "")):
            with self.assertRaises(SystemExit) as caught:
                autopilot.main()
        autopilot.close_job()
        return caught.exception.code

    def test_continue_pairs_the_answer_with_the_pending_question_and_remembers_it(self):
        (self.ag / "LEDGER.md").write_text("# Ledger\nGoal: Pick a license\nStarted: now\n")
        (self.ag / "ESCALATION.md").write_text("Goal: Pick a license\nWhy: x\nQuestion: MIT or Apache?\n")
        seen = {}

        def decide(cfg, step, goal, notes, sys_note, extra_check=None):
            seen["notes"] = list(notes)
            raise SystemExit(0)

        self.run_main(["--continue", "MIT"], decide)
        self.assertEqual(seen["notes"], ["Answer to your pending question. Q: MIT or Apache? | A: MIT"])
        self.assertFalse((self.ag / "ESCALATION.md").exists())
        self.assertIn("Q: MIT or Apache? \u2192 A: MIT", (self.ag / "MEMORY.md").read_text())

    def test_director_memory_facts_are_saved_without_secrets_and_job_is_recorded(self):
        decision = {"next": "done", "task": "", "actions": [], "risk": "low", "done_summary": "s",
                    "completion_kind": "investigation", "deliverables": ["agents/handoff/none.md"],
                    "memory": ["Tests run with `make test`", "password = hunter2hunter2"]}
        code = self.run_main(["Investigate"], lambda *a, **k: dict(decision))
        self.assertEqual(code, 5)  # completion rejected twice: no review, no deliverable
        text = (self.ag / "MEMORY.md").read_text()
        self.assertIn("Tests run with `make test`", text)
        self.assertNotIn("hunter2", text)
        self.assertRegex(text, r"\[\d{8}-\d{6}\] .* STOPPED .* goal: Investigate")
        job = json.loads((self.ag / "JOB.json").read_text())
        self.assertEqual(job["state"], "stopped")
        self.assertEqual(job["goal"], "Investigate")

    def test_queued_notes_reach_the_director(self):
        autopilot.queue_note("prefer small commits")
        seen = {}

        def decide(cfg, step, goal, notes, sys_note, extra_check=None):
            seen["notes"] = list(notes)
            raise SystemExit(0)

        self.run_main(["Build"], decide)
        self.assertEqual(len(seen["notes"]), 1)
        self.assertRegex(seen["notes"][0], r"^Human note \(\d\d:\d\d:\d\d\): prefer small commits$")

    def test_a_second_run_is_refused_while_one_is_active(self):
        (self.ag / "STATUS.json").write_text(json.dumps({"state": "running", "pid": os.getppid(), "goal": "g"}))
        code = self.run_main(["Build"], lambda *a, **k: self.fail("must not decide"))
        self.assertIn("Another baton run is active", code)

    def test_director_usage_limit_pauses_the_job_with_exit_6(self):
        f = failures.Failure("usage_limit", "director", "codex", "usage limit", "wait")

        def decide(*a, **k):
            raise autopilot.AgentUnavailable(str(f), f)

        code = self.run_main(["Build"], decide)
        self.assertEqual(code, 6)
        status = json.loads((self.ag / "STATUS.json").read_text())
        self.assertEqual(status["state"], "blocked")
        self.assertEqual(status["blocked"]["kind"], "usage_limit")
        self.assertIn("PAUSED", (self.ag / "MEMORY.md").read_text())

    def test_new_run_archives_the_previous_job(self):
        (self.ag / "LEDGER.md").write_text("# Ledger\nGoal: Old\nStarted: x\n")
        (self.ag / "handoff" / "001-director.md").write_text("x")
        autopilot.write_job({"id": "20200101-000000", "goal": "Old", "state": "stopped"})
        self.run_main(["New goal"], lambda *a, **k: (_ for _ in ()).throw(SystemExit(0)))
        self.assertTrue((self.ag / "archive" / "20200101-000000" / "handoff" / "001-director.md").exists())
        self.assertIn("Goal: New goal", (self.ag / "LEDGER.md").read_text())


class MemoryGuardTests(Sandbox):
    def test_agent_edits_to_memory_are_restored(self):
        path = self.ag / "MEMORY.md"
        memory.add(path, "Decisions", "keep me")
        before = autopilot.memory_bytes()
        path.write_text("vandalised")
        self.assertTrue(autopilot.restore_memory(before, "implementer"))
        self.assertIn("keep me", path.read_text())
        self.assertEqual(self.trk.counts["reverts"], 1)

    def test_snapshot_ignores_runner_files(self):
        for name in ("MEMORY.md", "JOB.json", "INBOX.jsonl"):
            (self.ag / name).write_text("x")
        (self.ag / "transcripts").mkdir()
        (self.ag / "transcripts" / "a.log").write_text("x")
        (self.root / "app.py").write_text("x")
        snap = autopilot.snapshot()
        self.assertIn("app.py", snap)
        self.assertFalse([k for k in snap if k.startswith("agents/")])


if __name__ == "__main__":
    unittest.main()
