import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import autopilot, providers


class ProviderCommandTests(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads(json.dumps(autopilot.DEFAULTS))

    def test_default_team_preserves_codex_junie_antigravity(self):
        self.assertEqual(providers.provider_for(self.cfg, "director"), "codex")
        self.assertEqual(providers.provider_for(self.cfg, "implementer"), "junie")
        self.assertEqual(providers.provider_for(self.cfg, "reviewer"), "antigravity")
        self.assertEqual(providers.build_command(self.cfg, "director", "hello")[:6],
                         ["codex", "exec", "-C", str(autopilot.REPO), "-s", "read-only"])
        self.assertEqual(providers.build_command(self.cfg, "implementer", "hello")[:4],
                         ["script", "-q", "/dev/null", "junie"])
        self.assertEqual(providers.build_command(self.cfg, "reviewer", "hello")[:2], ["agy", "-p"])

    def test_antigravity_can_be_selected_as_implementer_without_junie_dispatch(self):
        self.cfg["roles"]["implementer"]["provider"] = "antigravity"
        command = providers.build_command(self.cfg, "implementer", "do work", repo="/repo")
        self.assertEqual(command[0], "agy")
        self.assertNotIn("junie", command)

    def test_one_provider_can_fill_all_three_roles(self):
        for role in ("director", "implementer", "reviewer"):
            self.cfg["roles"][role]["provider"] = "claude"
            self.cfg["roles"][role]["model"] = None
        autopilot.validate_cfg(self.cfg)
        self.assertEqual({providers.provider_for(self.cfg, r) for r in self.cfg["roles"]}, {"claude"})
        self.assertEqual(providers.build_command(self.cfg, "director", "plan")[0], "claude")
        self.assertNotIn("--model", providers.build_command(self.cfg, "director", "plan"))
        self.assertIn("plan", providers.build_command(self.cfg, "reviewer", "review"))
        self.assertIn("acceptEdits", providers.build_command(self.cfg, "implementer", "build"))

    def test_claude_streams_json_events_by_default_and_can_be_switched_off(self):
        self.cfg["roles"]["implementer"]["provider"] = "claude"
        command = providers.build_command(self.cfg, "implementer", "build")
        self.assertIn("stream-json", command)
        self.assertIn("--verbose", command)  # required by Claude Code for stream-json in print mode
        self.assertEqual(providers.output_format(self.cfg, "implementer"), "claude-stream-json")
        self.assertEqual(providers.output_format(self.cfg, "director"), "text")
        self.cfg["providers"]["claude"]["stream"] = False
        command = providers.build_command(self.cfg, "implementer", "build")
        self.assertEqual(command[command.index("--output-format") + 1], "text")
        self.assertNotIn("--verbose", command)
        self.assertEqual(providers.output_format(self.cfg, "implementer"), "text")

    def test_custom_command_substitutes_arguments_without_shell(self):
        self.cfg["roles"]["director"]["provider"] = "custom"
        self.cfg["providers"]["custom"] = {"command": "my-agent --prompt {prompt} --cwd {repo} --out {output}"}
        result = providers.build_command(self.cfg, "director", "say hello", Path("/tmp/out"), "/repo")
        self.assertEqual(result, ["my-agent", "--prompt", "say hello", "--cwd", "/repo", "--out", "/tmp/out"])

    def test_custom_command_appends_prompt_when_placeholder_missing(self):
        self.cfg["roles"]["director"]["provider"] = "custom"
        self.cfg["providers"]["custom"] = {"command": "my-agent --quiet"}
        self.assertEqual(providers.build_command(self.cfg, "director", "prompt", repo="/repo"),
                         ["my-agent", "--quiet", "prompt"])


class RoleConfigTests(unittest.TestCase):
    def test_legacy_flat_config_maps_to_roles(self):
        root = Path(tempfile.mkdtemp())
        (root / "agents").mkdir()
        user = root / "user.json"
        user.write_text(json.dumps({"codex_model": "legacy-codex", "junie_model": "junie-lite", "agy_mode": "auto"}))
        with patch.object(autopilot, "AG", root / "agents"), patch.dict(os.environ, {"BATON_USER_CONFIG": str(user)}):
            cfg = autopilot.load_cfg()
        self.assertEqual(cfg["roles"]["director"]["model"], "legacy-codex")
        self.assertEqual(cfg["roles"]["implementer"]["model"], "junie-lite")
        self.assertEqual(cfg["roles"]["reviewer"]["mode"], "auto")

    def test_global_config_loading_can_ignore_project_settings(self):
        root = Path(tempfile.mkdtemp())
        (root / "agents").mkdir()
        user = root / "user.json"
        user.write_text(json.dumps({"max_steps": 8}))
        (root / "agents" / "config.json").write_text(json.dumps({"max_steps": 3}))
        with patch.object(autopilot, "AG", root / "agents"), patch.dict(os.environ, {"BATON_USER_CONFIG": str(user)}):
            cfg = autopilot.load_cfg(include_project=False)
        self.assertEqual(cfg["max_steps"], 8)

    def test_all_three_roles_are_required(self):
        cfg = json.loads(json.dumps(autopilot.DEFAULTS))
        del cfg["roles"]["reviewer"]
        with self.assertRaises(SystemExit):
            autopilot.validate_cfg(cfg)

    def test_project_role_prompt_overrides_packaged_default(self):
        root = Path(tempfile.mkdtemp())
        (root / "agents" / "roles").mkdir(parents=True)
        (root / "agents" / "roles" / "reviewer.md").write_text("Project-specific reviewer rules")
        with patch.object(autopilot, "AG", root / "agents"):
            self.assertEqual(autopilot.role_instructions("reviewer"), "Project-specific reviewer rules")
            self.assertIn("read-only", autopilot.role_instructions("director").lower())

    def test_unknown_provider_is_rejected(self):
        cfg = json.loads(json.dumps(autopilot.DEFAULTS))
        cfg["roles"]["director"]["provider"] = "not-a-provider"
        with self.assertRaises(SystemExit):
            autopilot.validate_cfg(cfg)


if __name__ == "__main__":
    unittest.main()
