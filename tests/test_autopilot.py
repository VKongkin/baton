import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import autopilot  # noqa: E402


class DecisionValidationTests(unittest.TestCase):
    def valid_done(self, **overrides):
        value = {
            "next": "done",
            "task": "",
            "actions": [],
            "risk": "low",
            "done_summary": "Coverage matrix prepared.",
            "completion_kind": "investigation",
            "deliverables": ["agents/handoff/005-antigravity-result.md"],
        }
        value.update(overrides)
        return value

    def test_accepts_v2_role_decision_names(self):
        implementer = {"next": "implementer", "task": "Update docs", "actions": ["edit_docs"], "risk": "low"}
        reviewer = {"next": "reviewer", "task": "Review changes", "actions": ["read_only"], "risk": "low"}
        self.assertEqual(autopilot.decision_issues(implementer), [])
        self.assertEqual(autopilot.decision_issues(reviewer), [])

    def test_accepts_valid_junie_decision(self):
        decision = {"next": "junie", "task": "Update docs", "actions": ["edit_docs"], "risk": "low"}
        self.assertEqual(autopilot.decision_issues(decision), [])

    def test_accepts_valid_read_only_reviewer(self):
        decision = {"next": "antigravity", "task": "Audit", "actions": ["read_only"], "risk": "low"}
        self.assertEqual(autopilot.decision_issues(decision), [])

    def test_accepts_done_only_with_empty_task_and_actions(self):
        self.assertEqual(autopilot.decision_issues(self.valid_done()), [])

    def test_rejects_done_with_read_only_action(self):
        issues = autopilot.decision_issues(self.valid_done(actions=["read_only"]))
        self.assertTrue(any("actions: []" in issue for issue in issues))

    def test_rejects_done_with_nonempty_task(self):
        issues = autopilot.decision_issues(self.valid_done(task="do another task"))
        self.assertTrue(any("empty task" in issue for issue in issues))

    def test_rejects_done_without_explicit_deliverable(self):
        issues = autopilot.decision_issues(self.valid_done(deliverables=[]))
        self.assertTrue(any("deliverables" in issue for issue in issues))

    def test_rejects_done_without_completion_kind(self):
        issues = autopilot.decision_issues(self.valid_done(completion_kind=None))
        self.assertTrue(any("completion_kind" in issue for issue in issues))

    def test_rejects_unknown_action_instead_of_escalating(self):
        decision = {"next": "junie", "task": "Commit", "actions": ["git_commit", "edit_docs"], "risk": "low"}
        self.assertTrue(any("forbidden/unsupported" in issue for issue in autopilot.decision_issues(decision)))

    def test_rejects_high_risk_agent_task_for_replanning(self):
        decision = {"next": "junie", "task": "Large migration", "actions": ["edit_code"], "risk": "high"}
        self.assertTrue(any("high-risk" in issue for issue in autopilot.decision_issues(decision)))

    def test_parse_decision_reads_fenced_json(self):
        parsed = autopilot.parse_decision('''```json\n{"next":"done","task":"","actions":[],"risk":"low"}\n```''')
        self.assertEqual(parsed["next"], "done")

    def test_parse_decision_rejects_unfenced_output(self):
        self.assertIsNone(autopilot.parse_decision('{"next":"done"}'))


    def test_decide_reprompts_codex_for_invalid_done_actions_then_accepts_correction(self):
        invalid = """```json
{"next":"done","task":"","actions":["read_only"],"risk":"low","done_summary":"Finished","completion_kind":"investigation","deliverables":["agents/handoff/result.md"]}
```"""
        valid = """```json
{"next":"done","task":"","actions":[],"risk":"low","done_summary":"Finished","completion_kind":"investigation","deliverables":["agents/handoff/result.md"]}
```"""
        cfg = {"decision_retries": 2}
        with patch.object(autopilot, "HANDOFF", Path(tempfile.mkdtemp())), \
                patch.object(autopilot, "codex_cmd", side_effect=lambda _cfg, _out, prompt: ["codex", prompt]), \
                patch.object(autopilot, "call", side_effect=[invalid, valid]) as mocked_call:
            result = autopilot.decide(cfg, 1, "goal", [], "")
        self.assertEqual(result["actions"], [])
        self.assertEqual(mocked_call.call_count, 2)
        self.assertIn("Correct the decision", mocked_call.call_args_list[1].args[2][1])

    def test_decide_stops_after_bounded_corrections_without_human_escalation(self):
        invalid = """```json
{"next":"done","task":"","actions":["read_only"],"risk":"low","done_summary":"Finished","completion_kind":"investigation","deliverables":["agents/handoff/result.md"]}
```"""
        cfg = {"decision_retries": 1}
        with patch.object(autopilot, "HANDOFF", Path(tempfile.mkdtemp())), \
                patch.object(autopilot, "codex_cmd", side_effect=lambda _cfg, _out, prompt: ["codex", prompt]), \
                patch.object(autopilot, "call", side_effect=[invalid, invalid]) as mocked_call:
            with self.assertRaises(autopilot.DecisionError) as caught:
                autopilot.decide(cfg, 1, "goal", [], "")
        self.assertIn("after 2 attempts", str(caught.exception))
        self.assertEqual(mocked_call.call_count, 2)


class CompletionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.handoff = self.root / "agents" / "handoff"
        self.handoff.mkdir(parents=True)
        self.artifact = self.handoff / "005-antigravity-result.md"
        self.artifact.write_text("VERDICT: PASS\nCoverage matrix")
        self.repo_patcher = patch.object(autopilot, "REPO", self.root)
        self.repo_patcher.start()

    def tearDown(self):
        self.repo_patcher.stop()
        self.tmp.cleanup()

    def test_investigation_accepts_existing_handoff_with_review_pass(self):
        decision = {
            "completion_kind": "investigation",
            "deliverables": ["agents/handoff/005-antigravity-result.md"],
        }
        state = {"change": 0, "review": 5, "verdict": "PASS"}
        blockers, verified = autopilot.validate_deliverables(decision, {}, state)
        self.assertEqual(blockers, [])
        self.assertEqual(verified, decision["deliverables"])

    def test_investigation_rejects_missing_handoff(self):
        decision = {"completion_kind": "investigation", "deliverables": ["agents/handoff/missing.md"]}
        state = {"change": 0, "review": 5, "verdict": "PASS"}
        blockers, _ = autopilot.validate_deliverables(decision, {}, state)
        self.assertTrue(any("missing" in issue for issue in blockers))

    def test_investigation_requires_antigravity_pass(self):
        decision = {"completion_kind": "investigation", "deliverables": ["agents/handoff/005-antigravity-result.md"]}
        state = {"change": 0, "review": 5, "verdict": "FAIL"}
        blockers, _ = autopilot.validate_deliverables(decision, {}, state)
        self.assertTrue(any("Reviewer PASS" in issue for issue in blockers))

    def test_repository_update_requires_changed_repo_artifact(self):
        docs = self.root / "docs"
        docs.mkdir()
        doc = docs / "plan.md"
        doc.write_text("updated")
        decision = {"completion_kind": "repository_update", "deliverables": ["docs/plan.md"]}
        state = {"change": 2, "review": 3, "verdict": "PASS"}
        with patch.object(autopilot, "snapshot", return_value={"docs/plan.md": "new-hash"}):
            blockers, _ = autopilot.validate_deliverables(decision, {"docs/plan.md": "old-hash"}, state)
        self.assertEqual(blockers, [])

    def test_repository_update_rejects_handoff_only_deliverable(self):
        decision = {"completion_kind": "repository_update", "deliverables": ["agents/handoff/005-antigravity-result.md"]}
        state = {"change": 0, "review": 5, "verdict": "PASS"}
        blockers, _ = autopilot.validate_deliverables(decision, {}, state)
        self.assertTrue(any("outside agents/" in issue for issue in blockers))

    def test_rejects_path_traversal(self):
        decision = {"completion_kind": "investigation", "deliverables": ["agents/handoff/../../outside.md"]}
        state = {"change": 0, "review": 5, "verdict": "PASS"}
        blockers, _ = autopilot.validate_deliverables(decision, {}, state)
        self.assertTrue(any("unsafe deliverable path" in issue for issue in blockers))

    def test_requires_review_after_latest_change(self):
        decision = {"completion_kind": "investigation", "deliverables": ["agents/handoff/005-antigravity-result.md"]}
        state = {"change": 6, "review": 5, "verdict": "PASS"}
        blockers, _ = autopilot.validate_deliverables(decision, {}, state)
        self.assertTrue(any("after the latest Implementer change" in issue for issue in blockers))


class JobEvidenceTests(unittest.TestCase):
    """Work built in earlier steps of the same job must count when a later run only reviews/finishes it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.handoff = self.root / "agents" / "handoff"
        self.handoff.mkdir(parents=True)
        (self.root / "docs").mkdir()
        (self.root / "docs" / "plan.md").write_text("plan")
        self.patchers = [patch.object(autopilot, "REPO", self.root), patch.object(autopilot, "HANDOFF", self.handoff)]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        self.tmp.cleanup()

    def evidence(self, name, agent, modified):
        (self.handoff / name).write_text(
            f"# Evidence for step 3 ({agent}), measured by the script\nAgent run ok: True\n"
            f"Added: none\nModified: {modified}\nRemoved: none\nVerdict: None\n")

    def decision(self):
        return {"completion_kind": "repository_update", "deliverables": ["docs/plan.md"]}

    def test_accepts_deliverable_changed_by_junie_in_an_earlier_step(self):
        self.evidence("003-evidence.md", "junie", "['docs/plan.md']")
        state = {"change": 3, "review": 4, "verdict": "PASS"}
        with patch.object(autopilot, "snapshot", return_value={"docs/plan.md": "same"}):
            blockers, _ = autopilot.validate_deliverables(self.decision(), {"docs/plan.md": "same"}, state)
        self.assertEqual(blockers, [])

    def test_reviewer_evidence_does_not_count_as_a_repository_change(self):
        self.evidence("003-evidence.md", "antigravity", "['docs/plan.md']")
        state = {"change": 0, "review": 4, "verdict": "PASS"}
        with patch.object(autopilot, "snapshot", return_value={"docs/plan.md": "same"}):
            blockers, _ = autopilot.validate_deliverables(self.decision(), {"docs/plan.md": "same"}, state)
        self.assertTrue(any("changed during this run" in b for b in blockers))

    def test_unrelated_earlier_change_does_not_satisfy_the_declared_deliverable(self):
        self.evidence("003-evidence.md", "junie", "['other.py']")
        state = {"change": 3, "review": 4, "verdict": "PASS"}
        with patch.object(autopilot, "snapshot", return_value={"docs/plan.md": "same"}):
            blockers, _ = autopilot.validate_deliverables(self.decision(), {"docs/plan.md": "same"}, state)
        self.assertTrue(any("changed during this run" in b for b in blockers))

    def test_decide_applies_extra_check_inside_the_correction_loop(self):
        review = """```json
{"next":"antigravity","task":"Review again","actions":["read_only"],"risk":"low","reason":"again"}
```"""
        done = """```json
{"next":"done","task":"","actions":[],"risk":"low","done_summary":"ok","completion_kind":"investigation","deliverables":["agents/handoff/x.md"]}
```"""
        cfg = {"decision_retries": 2}
        check = lambda d: ["already reviewed"] if d["next"] == "reviewer" else []
        with patch.object(autopilot, "codex_cmd", side_effect=lambda _c, _o, prompt: ["codex", prompt]), \
                patch.object(autopilot, "call", side_effect=[review, done]) as mocked_call:
            result = autopilot.decide(cfg, 1, "goal", [], "", extra_check=check)
        self.assertEqual(result["next"], "done")
        self.assertIn("already reviewed", mocked_call.call_args_list[1].args[2][1])

    def test_clip_adds_an_ellipsis_only_when_needed(self):
        self.assertEqual(autopilot.clip("short text", 20), "short text")
        self.assertTrue(autopilot.clip("a" * 50, 10).endswith("\u2026"))
        self.assertEqual(len(autopilot.clip("a" * 50, 10)), 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
