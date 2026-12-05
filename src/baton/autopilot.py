#!/usr/bin/env python3
"""
baton engine: a configured Director plans, an Implementer changes files, and a Reviewer verifies.

The provider for each role is selected independently in configuration. The script (not the AI)
enforces repository guardrails and only interrupts for real escalations.

Use the `baton` command (see `baton --help`). This runner never stages or commits.
Exit codes: 0 done | 2 hard stop (HEAD/branch/index changed) | 3 waiting for human | 4 budget exhausted | 5 invalid decisions
"""
import ast
import collections
import contextlib
import fnmatch
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time

from . import providers

REPO = pathlib.Path.cwd()
AG = REPO / "agents"
HANDOFF, BACKUPS, LEDGER = AG / "handoff", AG / "backups", AG / "LEDGER.md"

DEFAULTS = {
    "config_version": 2,
    "roles": {
        "director": {"provider": "codex", "model": "gpt-6-luna", "effort": "medium", "access": "read-only"},
        "implementer": {"provider": "junie", "model": None, "access": "read-write"},
        "reviewer": {"provider": "antigravity", "model": None, "mode": None, "access": "read-only"},
    },
    "providers": {
        "codex": {"command": "codex", "enabled": True}, "claude": {"command": "claude", "enabled": True},
        "junie": {"command": "junie", "enabled": True}, "antigravity": {"command": "agy", "enabled": True},
    },
    "codex_model": "gpt-6-luna",
    "codex_effort": "medium",
    "junie_model": None,          # e.g. the Junie Lite id from `junie --help`; None = your saved choice
    "agy_mode": None,             # "auto" if Antigravity reports denied file reads
    "test_cmd": None,             # e.g. "mvn -q -pl cjwebui test"; run by the script, not trusted from agents
    "test_timeout_min": 30,
    "protected_paths": [".env*", "*.env", "*secret*", "*credential*", "*migrate_*.sql",
                        ".git/*", ".idea/*", ".junie/*",
                        "agents/autopilot.py", "agents/orchestrate.py", "agents/config.json",
                        "agents/PROTOCOL.md"],
    "max_steps": 12,
    "decision_retries": 2,
    "max_done_rejections": 2,
    "max_minutes": 180,
    "max_files_per_step": 25,
    "max_failures_in_row": 2,
    "agent_timeout_min": 45,
    "keep_backups": 6,
    "on_escalate": "wait",        # "wait" (prompt in terminal) or "stop"
}
ALLOWED_ACTIONS = {"read_only", "edit_code", "edit_docs", "create_files", "run_tests", "run_build"}

RULES = (
    "GLOBAL RULES: Never reset, clean, stash, amend, commit, push, deploy, or touch staging/production. "
    "Preserve all staged, unstaged and untracked changes you did not make. Do not run migration SQL. "
    "Do not edit files under agents/ other than the result file you are asked to write. "
    "If a decision truly needs a human, output a line starting with NEEDS_HUMAN: followed by the question."
)
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


class AgentError(Exception):
    pass


class AgentTimeout(AgentError):
    pass


class DecisionError(AgentError):
    pass


# ---------------------------------------------------------------- helpers
def user_config_path():
    return pathlib.Path(os.environ.get("BATON_USER_CONFIG") or (pathlib.Path.home() / ".config" / "baton" / "config.json"))


def role_instructions(role):
    """Load project-customizable role instructions, falling back to package defaults."""
    path = AG / "roles" / f"{role}.md"
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    from importlib import resources
    return resources.files("baton").joinpath("templates", "roles", f"{role}.md").read_text(encoding="utf-8").strip()


def load_cfg(include_project=True):
    """Layer built-ins < personal config < project config; accept legacy flat configs."""
    cfg = json.loads(json.dumps(DEFAULTS))
    paths = [user_config_path()]
    if include_project:
        paths.append(AG / "config.json")
    for p in paths:
        if not p.exists():
            continue
        try:
            loaded = json.loads(p.read_text())
        except json.JSONDecodeError as e:
            raise SystemExit(f"{p} is not valid JSON: {e}")
        if not isinstance(loaded, dict):
            raise SystemExit(f"{p} must contain a JSON object")
        loaded = {k: v for k, v in loaded.items() if not k.startswith("_")}
        # Migrate legacy provider-specific keys in memory; source files are never rewritten.
        if "roles" not in loaded:
            if "codex_model" in loaded:
                cfg["roles"]["director"]["model"] = loaded["codex_model"]
            if "codex_effort" in loaded:
                cfg["roles"]["director"]["effort"] = loaded["codex_effort"]
            if "junie_model" in loaded:
                cfg["roles"]["implementer"]["model"] = loaded["junie_model"]
            if "agy_mode" in loaded:
                cfg["roles"]["reviewer"]["mode"] = loaded["agy_mode"]
        cfg.update({k: v for k, v in loaded.items() if k not in ("roles", "providers")})
        for role, values in (loaded.get("roles") or {}).items():
            if role in cfg["roles"] and isinstance(values, dict):
                cfg["roles"][role].update(values)
        for name, values in (loaded.get("providers") or {}).items():
            if isinstance(values, dict):
                cfg["providers"].setdefault(name, {}).update(values)
    cfg["codex_model"] = cfg["roles"]["director"].get("model") or cfg["codex_model"]
    cfg["codex_effort"] = cfg["roles"]["director"].get("effort") or cfg["codex_effort"]
    cfg["junie_model"] = cfg["roles"]["implementer"].get("model")
    cfg["agy_mode"] = cfg["roles"]["reviewer"].get("mode")
    validate_cfg(cfg)
    return cfg


def validate_cfg(cfg):
    roles = cfg.get("roles")
    required = {"director", "implementer", "reviewer"}
    if not isinstance(roles, dict) or set(roles) != required:
        raise SystemExit("roles must define exactly director, implementer, and reviewer")
    if not isinstance(cfg.get("providers"), dict):
        raise SystemExit("providers must be an object")
    for role, value in roles.items():
        if not isinstance(value, dict) or not isinstance(value.get("provider"), str) or not value["provider"].strip():
            raise SystemExit(f"roles.{role}.provider must be a non-empty string")
        provider = value["provider"]
        if provider not in providers.SUPPORTED_PROVIDERS:
            raise SystemExit(f"unknown provider {provider!r} in roles.{role}; use a built-in provider or custom")
        if (cfg["providers"].get(provider) or {}).get("enabled") is False:
            raise SystemExit(f"provider {provider!r} is disabled but assigned to roles.{role}")
        if value.get("access", "read-only" if role != "implementer" else "read-write") not in {"read-only", "read-write"}:
            raise SystemExit(f"roles.{role}.access must be read-only or read-write")
    allowed = {
        "codex_effort": {"low", "medium", "high", "xhigh"},
        "on_escalate": {"wait", "stop"},
    }
    for key, values in allowed.items():
        if cfg.get(key) not in values:
            raise SystemExit(f"Invalid {key}={cfg.get(key)!r}; expected one of {sorted(values)}")
    for key in ("max_steps", "max_minutes", "max_files_per_step", "max_failures_in_row",
                "agent_timeout_min", "test_timeout_min", "keep_backups",
                "decision_retries", "max_done_rejections"):
        if not isinstance(cfg.get(key), int) or isinstance(cfg.get(key), bool) or cfg[key] < 1:
            raise SystemExit(f"{key} must be a positive integer")
    if cfg.get("test_cmd") is not None and not isinstance(cfg["test_cmd"], str):
        raise SystemExit("test_cmd must be a string or null")
    if not isinstance(cfg.get("protected_paths"), list) or not all(isinstance(x, str) for x in cfg["protected_paths"]):
        raise SystemExit("protected_paths must be an array of strings")
    if not isinstance(cfg.get("codex_model"), str) or not cfg["codex_model"].strip():
        raise SystemExit("codex_model must be a non-empty string")


def sh(cmd, **kw):
    return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, **kw)


def git(*args):
    return sh(["git", *args]).stdout.strip()


def head_state():
    head = sh(["git", "rev-parse", "HEAD"])
    branch = sh(["git", "branch", "--show-current"])
    if head.returncode or branch.returncode:
        raise SystemExit("Not inside a valid Git worktree; cannot safely run agents")
    return head.stdout.strip(), branch.stdout.strip()


def index_state():
    """Fingerprint staged content and index entries; agents must never stage files."""
    staged = sh(["git", "diff", "--cached", "--binary", "--no-ext-diff"])
    entries = sh(["git", "ls-files", "--stage", "-z"])
    if staged.returncode or entries.returncode:
        raise SystemExit("Unable to inspect Git index; refusing to run")
    payload = staged.stdout.encode() + b"\0" + entries.stdout.encode()
    return hashlib.sha256(payload).hexdigest()


def notify(msg):
    try:
        sh(["osascript", "-e", f'display notification "{msg[:200]}" with title "Autopilot"'])
    except FileNotFoundError:
        pass


def ledger(text):
    with LEDGER.open("a") as f:
        f.write(text.rstrip() + "\n")


def rel(p):
    return str(p.relative_to(REPO))


def open_notes(review_text):
    """Minor findings from the last review, so a PASS does not bury unresolved items."""
    m = re.search(r"minor issues?\W*\n(.*?)(?=\n#{1,6}\s|\nVERDICT|\Z)", review_text or "", re.I | re.S)
    body = m.group(1).strip() if m else ""
    return "" if not body or body.lower().startswith(("none", "- none")) else body[:2500]


def human_question(text):
    found = re.findall(r"^[^\w\n]*NEEDS_HUMAN:\s*(.+)$", text, flags=re.M)
    return found[-1].strip() if found else None


def protected(cfg, path):
    base = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(base, p) for p in cfg["protected_paths"])


# ---------------------------------------------------------------- terminal tracking
STATUS_JSON, STATUS_TXT, RUN_LOG = AG / "STATUS.json", AG / "STATUS.txt", AG / "RUN.log"
FINAL_STATES = {"done", "stopped", "needs-human", "hard-stop", "error", "interrupted"}
ANSI_STRIP = re.compile(r"\x1b\[[0-9;]*m")


def clip(text, n):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "\u2026"


def fmt_dur(sec):
    sec = int(max(sec, 0))
    return f"{sec // 60}m{sec % 60:02d}s" if sec >= 60 else f"{sec}s"


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, TypeError, ValueError):
        return True
    return True


def render_status(d):
    """Plain-text status (also used for agents/STATUS.txt). Computes live clocks from the JSON."""
    now = time.time()
    state = d.get("state", "?")
    running = state in ("running", "waiting-human")
    if running and not pid_alive(d.get("pid")):
        state = "crashed-or-killed (process is gone)"
        running = False
    end = now if running else d.get("updated", now)
    lines = [f"Autopilot: {state.upper()} (pid {d.get('pid')}) - updated {fmt_dur(now - d.get('updated', now))} ago",
             f"Goal:      {d.get('goal', '')[:110]}",
             f"Progress:  step {d.get('run_step', 0)} of max {d.get('max_steps')} - "
             f"elapsed {fmt_dur(end - d.get('t0', now))} of {d.get('max_minutes')}m"]
    cur = d.get("now")
    if cur and running:
        lines.append(f"Now:       {cur['desc']} - {fmt_dur(now - cur['started'])}")
    elif state == "waiting-human":
        lines.append("Now:       waiting for your answer (see agents/ESCALATION.md)")
    lines.append(f"Review:    {d.get('review', '-')}    Tests: {d.get('tests') or 'not run'}"
                 f"    Files changed this run: {d.get('files_changed', 0)}")
    c = d.get("counts", {})
    lines.append(f"Health:    {d.get('health', '?')}  (failures {c.get('failures', 0)}, rejected completions "
                 f"{c.get('rejections', 0)}, reverts {c.get('reverts', 0)}, escalations {c.get('escalations', 0)})")
    if d.get("next_needed") and running:
        lines.append(f"Pending:   {d['next_needed']}")
    if d.get("final_msg"):
        lines.append(f"Result:    {d['final_msg'][:200]}")
    if d.get("recent"):
        lines.append("Recent:")
        lines += [f"  {r}" for r in d["recent"]]
    return "\n".join(lines)


def show_status(watch=False):
    while True:
        try:
            d = json.loads(STATUS_JSON.read_text())
        except (OSError, json.JSONDecodeError):
            d = None
        text = render_status(d) if d else "No autopilot run found (agents/STATUS.json is missing)."
        if watch and sys.stdout.isatty():
            sys.stdout.write("\033[2J\033[H")
        print(text, flush=True)
        if not watch or not d or d.get("state") in FINAL_STATES:
            return
        try:
            time.sleep(3)
        except KeyboardInterrupt:
            return


class Tracker:
    """Short, glanceable terminal output + live status files. Does nothing until start() is called."""

    def __init__(self):
        self.active, self.mode = False, "compact"
        self.tty = sys.stdout.isatty()
        self.color = self.tty and not os.environ.get("NO_COLOR")
        utf = (getattr(sys.stdout, "encoding", "") or "").lower().startswith("utf")
        self.ic = ({"ok": "\u2713", "fail": "\u2717", "warn": "\u26a0", "wait": "\u23f8", "go": "\u25b6"} if utf
                   else {"ok": "OK", "fail": "XX", "warn": "!!", "wait": "..", "go": ">>"})
        self.spin = "\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f" if utf else "|/-\\"
        self.reset()

    def reset(self):
        self.goal, self.t0, self.max_steps, self.max_minutes = "", time.time(), 0, 0
        self.run_i, self.state, self.now, self.cur_reason, self.indent = 0, "idle", None, "", 12
        self.tests, self.tests_n, self.files, self.final_msg = None, None, set(), ""
        self.counts = {"failures": 0, "rejections": 0, "reverts": 0, "escalations": 0}
        self.last_ok, self.problem_at = True, 0
        self.recent = collections.deque(maxlen=6)
        self.st = {"change": 0, "review": 0, "verdict": None}

    # ---- formatting helpers
    def c(self, code, text):
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def out(self, line, level="normal"):
        plain = ANSI_STRIP.sub("", line)
        self.log(plain)
        show = {"quiet": level == "always", "compact": level in ("always", "normal"), "verbose": True}[self.mode]
        if show:
            print(line, flush=True)

    def verbose(self, line):
        self.out(line, "verbose")

    def log(self, line):
        if not self.active:
            return
        try:
            with RUN_LOG.open("a") as f:
                f.write(f"{time.strftime('%H:%M:%S')} {line.strip()}\n")
        except OSError:
            pass

    # ---- derived status
    def review_state(self):
        if self.st["change"] > self.st["review"]:
            return "PENDING"
        return self.st["verdict"] or "-"

    def health(self):
        if self.state == "waiting-human":
            return "WAITING"
        if not any(self.counts.values()):
            return "SMOOTH"
        if not self.last_ok:
            return "TROUBLE"
        return "WATCH" if self.run_i - self.problem_at < 4 else "SMOOTH"

    def needed(self):
        rv = self.review_state()
        if self.tests == "FAIL":
            return "fix the failing tests"
        if rv == "PENDING":
            return "independent review (needs PASS) before completion"
        if rv in ("FAIL", "BLOCKED", "UNKNOWN"):
            return "fix the review findings, then re-review"
        return ""

    def tests_txt(self):
        if not self.tests:
            return ""
        return f"{self.tests}({self.tests_n})" if self.tests_n else self.tests

    def paint_review(self, rv):
        return self.c({"PASS": "32", "PENDING": "33"}.get(rv, "31" if rv not in ("-", "") else "2"), rv)

    def paint_health(self, h):
        return self.c({"SMOOTH": "32", "WATCH": "33", "TROUBLE": "31", "WAITING": "33"}.get(h, "0"), h)

    # ---- status files
    def write_status(self):
        if not self.active:
            return
        data = {"state": self.state, "pid": os.getpid(), "goal": self.goal, "t0": self.t0,
                "updated": time.time(), "run_step": self.run_i, "max_steps": self.max_steps,
                "max_minutes": self.max_minutes, "now": self.now, "review": self.review_state(),
                "tests": self.tests_txt(), "files_changed": len(self.files), "counts": self.counts,
                "health": self.health(), "next_needed": self.needed(), "recent": list(self.recent),
                "final_msg": self.final_msg}
        try:
            tmp = STATUS_JSON.with_name("STATUS.json.tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, STATUS_JSON)
            STATUS_TXT.write_text(render_status(data) + "\n")
        except OSError:
            pass

    # ---- lifecycle
    def start(self, goal, cfg, st, mode):
        self.reset()
        self.active, self.mode, self.st = True, mode, st
        self.goal, self.max_steps, self.max_minutes, self.state = goal.replace("\n", " "), cfg["max_steps"], cfg["max_minutes"], "running"
        RUN_LOG.write_text(f"{time.strftime('%H:%M:%S')} start: {self.goal[:300]}\n")
        print(self.c("1", f"AUTOPILOT \u00b7 {self.goal[:90]}{'...' if len(self.goal) > 90 else ''}"))
        print(self.c("2", f"budget {self.max_steps} steps \u00b7 {self.max_minutes} min \u00b7 live view from another tab: "
                          f"baton watch"), flush=True)
        self.write_status()

    def decision(self, step, d, provider=None):
        self.run_i += 1
        prefix = f"[{self.run_i:02d}/{self.max_steps} {int((time.time() - self.t0) // 60)}m] "
        self.indent = len(prefix)
        txt = (d.get("reason") or d.get("task", "")).strip().replace("\n", " ")
        self.cur_reason = txt
        identity = f"{provider} / {d['next']}" if provider else d["next"]
        self.out(prefix + self.c("36", f"{self.ic['go']} {identity:<22}") + " " + clip(txt, 78)
                 + self.c("2", f"  risk {d['risk']}"))
        self.recent.append(f"step {step}: {identity} - {txt[:70]}")
        self.write_status()

    def set_tests(self, ok, tail):
        if ok is None:
            return
        self.tests = "PASS" if ok else "FAIL"
        n = re.findall(r"Ran (\d+) tests?|Tests run: (\d+)", tail or "")
        self.tests_n = next((a or b for a, b in reversed(n)), None)

    def step_done(self, agent, secs, ok, touched, verdict, note, warns, provider=None):
        self.files.update(p for p in touched if not p.startswith("agents/"))
        if not ok:
            self.counts["failures"] += 1
        for _, kind in warns:
            self.counts[kind] += 1
        self.last_ok = ok and not warns
        if not self.last_ok:
            self.problem_at = self.run_i
        icon = self.c("32", self.ic["ok"]) if ok and not warns else (
            self.c("33", self.ic["warn"]) if ok else self.c("31", self.ic["fail"]))
        parts = [f"{icon} {fmt_dur(secs)}"]
        if agent == "reviewer" and verdict:
            parts.append("verdict " + self.paint_review(verdict))
        elif agent == "implementer":
            parts.append(f"{len(touched)} file(s) changed" if touched else "no file changes")
        if self.tests:
            parts.append("tests " + self.c("32" if self.tests == "PASS" else "31", self.tests_txt()))
        parts.append("review " + self.paint_review(self.review_state()))
        parts.append(self.paint_health(self.health()))
        self.out(" " * self.indent + " \u00b7 ".join(parts))
        identity = f"{provider} / {agent}" if provider else agent
        plain = f"step {self.run_i}: {identity} {'ok' if ok else 'FAILED'} {fmt_dur(secs)}"
        self.recent.append(plain + (f" ({verdict})" if verdict else ""))
        if not ok and note:
            self.out(" " * self.indent + self.c("31", f"{self.ic['fail']} {clip(note, 110)}"), "always")
        for msg, _ in warns:
            self.out(" " * self.indent + self.c("33", f"{self.ic['warn']} {clip(msg, 110)}"), "always")
            self.recent.append(f"warning: {msg[:80]}")
        self.write_status()

    def warn(self, msg, kind=None):
        if kind:
            self.counts[kind] += 1
        self.last_ok, self.problem_at = False, self.run_i
        self.out(" " * self.indent + self.c("33", f"{self.ic['warn']} {clip(msg, 110)}"), "always")
        self.recent.append(f"warning: {msg[:80]}")
        self.write_status()

    def waiting(self, question):
        self.counts["escalations"] += 1
        self.state = "waiting-human"
        self.out(" " * self.indent + self.c("1;33", f"{self.ic['wait']} NEEDS YOU: ") + question[:300]
                 + self.c("2", "  (agents/ESCALATION.md)"), "always")
        self.recent.append(f"waiting for you: {question[:70]}")
        self.write_status()

    def resumed(self):
        self.state = "running"
        self.recent.append("human answered, continuing")
        self.write_status()

    def final(self, status, summary, files, has_notes, steps):
        self.state = "done" if status == "done" else "stopped"
        self.final_msg = summary
        code_files = [f for f in files if not f.startswith("agents/")]
        head = (self.c("1;32", "\u2550\u2550 DONE") if status == "done" else self.c("1;31", "\u2550\u2550 STOPPED"))
        bits = [f"{self.run_i} steps", fmt_dur(time.time() - self.t0), f"{len(code_files)} file(s) changed",
                "review " + self.paint_review(self.review_state())]
        if self.tests:
            bits.append("tests " + self.tests_txt())
        bits.append(self.paint_health(self.health()))
        self.out(head + " \u00b7 " + " \u00b7 ".join(bits), "always")
        self.out("   " + (summary or "").strip().replace("\n", " ")[:220], "always")
        if has_notes:
            self.out("   " + self.c("33", f"{self.ic['warn']} open reviewer notes were NOT fixed - see agents/FINAL_REPORT.md"), "always")
        self.out(self.c("2", "   details: agents/FINAL_REPORT.md \u00b7 agents/LEDGER.md \u00b7 agents/RUN.log"), "always")
        self.write_status()

    def on_exit(self, code):
        """Record how the process ended when it leaves through sys.exit (hard stops, escalations, errors)."""
        if not self.active or self.state in FINAL_STATES:
            return
        mapping = {0: "done", 2: "hard-stop", 3: "needs-human", 4: "stopped", 5: "stopped"}
        self.state = mapping.get(code, "error") if isinstance(code, int) else "error"
        if isinstance(code, str):
            self.final_msg = code.replace("\n", " ")[:200]
        elif code == 3:
            self.final_msg = "waiting for a human answer; see agents/ESCALATION.md, then run: baton continue \"your answer\""
        self.log(f"exit: {self.state} {self.final_msg}")
        self.write_status()

    @contextlib.contextmanager
    def working(self, label):
        """Live one-line ticker while an agent or the test command runs (TTY only)."""
        desc = "director deciding next step" if label == "Codex director" else (
            f"{label}: {self.cur_reason[:50]}" if self.cur_reason and label in ("Junie", "Antigravity") else label)
        self.now = {"desc": desc, "started": time.time()}
        self.write_status()
        stop, th = threading.Event(), None
        if self.active and self.tty and self.mode != "quiet":
            def tick(i=0):
                while not stop.wait(0.5):
                    el = int(time.time() - self.now["started"])
                    sys.stdout.write("\r\033[K" + self.c("2", f"  {self.spin[i % len(self.spin)]} {desc} {el // 60:02d}:{el % 60:02d}"))
                    sys.stdout.flush()
                    i += 1
            th = threading.Thread(target=tick, daemon=True)
            th.start()
        try:
            yield
        finally:
            stop.set()
            if th:
                th.join()
                sys.stdout.write("\r\033[K")
                sys.stdout.flush()
            self.now = None
            self.write_status()


TRK = Tracker()


# ---------------------------------------------------------------- agent commands
def director_cmd(cfg, out_file, prompt):
    return providers.build_command(cfg, "director", prompt, out_file, REPO)


def implementer_cmd(cfg, prompt, out_file=None):
    return providers.build_command(cfg, "implementer", prompt, out_file, REPO)


def reviewer_cmd(cfg, prompt, out_file=None):
    return providers.build_command(cfg, "reviewer", prompt, out_file, REPO)


# Legacy function names retained for existing scripts and integrations.
def codex_cmd(cfg, out_file, prompt):
    if "roles" not in cfg:
        return ["codex", "exec", "-C", str(REPO), "-s", "read-only", "-m", cfg["codex_model"],
                "-c", 'approval_policy="never"', "-c", f'model_reasoning_effort="{cfg["codex_effort"]}"',
                "-o", str(out_file), prompt]
    return director_cmd(cfg, out_file, prompt)


def junie_cmd(cfg, prompt, out_file=None):
    if "roles" not in cfg:
        extra = ["--model", cfg["junie_model"]] if cfg.get("junie_model") else []
        return ["script", "-q", "/dev/null", "junie", *extra, prompt]
    return implementer_cmd(cfg, prompt, out_file)


def agy_cmd(cfg, prompt, out_file=None):
    if "roles" not in cfg:
        extra = ["--mode", cfg["agy_mode"]] if cfg.get("agy_mode") else []
        return ["agy", "-p", prompt, "--add-dir", str(REPO), *extra]
    return reviewer_cmd(cfg, prompt, out_file)


def run_agent(cfg, label, cmd, out_file, check_denied=False):
    TRK.verbose(f"--- {label} ---")
    out_file.unlink(missing_ok=True)
    try:
        with TRK.working(label):
            r = sh(cmd, timeout=cfg["agent_timeout_min"] * 60)
    except subprocess.TimeoutExpired:
        raise AgentTimeout(f"{label}: timed out; child-process state may be uncertain")
    stdout = ANSI.sub("", r.stdout).replace("\r", "").strip()
    if check_denied and "cannot prompt" in r.stderr:
        sys.exit(f"{label}: a tool was denied (headless mode cannot ask permission):\n{r.stderr[-1200:]}\n"
                 "Fix: set agy_mode to \"auto\" in agents/config.json, or add an allow rule.")
    if "Cannot find authorization" in stdout or "Authorization failed" in stdout:
        sys.exit(f"{label}: not authenticated. Run it interactively once and log in.")
    if r.returncode != 0:
        raise AgentError(f"{label}: process exited {r.returncode}. stderr: {r.stderr[-1200:]}")
    text = stdout
    if out_file.exists() and out_file.stat().st_size > 0:
        text = out_file.read_text()
    elif stdout:
        out_file.write_text(stdout)
    if not text.strip():
        raise AgentError(f"{label}: empty output (exit {r.returncode}). stderr: {r.stderr[-600:]}")
    return text


def call(cfg, label, cmd, out_file, check_denied=False):
    # Never auto-retry an agent task: a timeout/non-zero exit may occur after partial edits.
    return run_agent(cfg, label, cmd, out_file, check_denied)


# ---------------------------------------------------------------- measuring, backup, restore
def snapshot(exclude_paths=()):
    """Hash tracked + non-ignored untracked files, excluding runner outputs and one expected report."""
    exclude_paths = set(exclude_paths)
    r = sh("git ls-files -z -co --exclude-standard", shell=True)
    if r.returncode:
        raise SystemExit("Unable to enumerate worktree files; refusing to continue")
    out = r.stdout.split("\0")
    snap = {}
    for f in out:
        if not f or f in exclude_paths or f.startswith(("agents/backups/", "agents/archive/")) \
                or "__pycache__" in f or f == "agents/LEDGER.md" or f.startswith("agents/FINAL_REPORT") \
                or f.startswith(("agents/STATUS", "agents/ESCALATION")) or f == "agents/RUN.log" \
                or f.startswith("agents/handoff/") and f.endswith("-evidence.md"):
            continue
        p = REPO / f
        try:
            snap[f] = hashlib.sha1(p.read_bytes()).hexdigest() if p.is_file() else None
        except OSError:
            snap[f] = None
    return snap


def diff_snap(a, b):
    return (sorted(k for k in b if k not in a),
            sorted(k for k in a if k in b and a[k] != b[k]),
            sorted(k for k in a if k not in b))


def backup(cfg, step):
    # Keep runner-owned backups in a dedicated subdirectory; never prune unrelated backups.
    backup_dir = BACKUPS / "autopilot"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    tgz = backup_dir / f"{step:03d}-{stamp}.tgz"
    patch = backup_dir / f"{step:03d}-{stamp}.patch"
    patch.write_text(git("diff", "HEAD"))
    r = sh(f"git ls-files -z -co --exclude-standard | tar --null -T - -czf '{tgz}'", shell=True)
    if r.returncode != 0 or not tgz.exists() or tgz.stat().st_size == 0:
        raise SystemExit(f"Backup failed; refusing to launch agent: {r.stderr[-1000:]}")
    old = sorted(backup_dir.glob("*.tgz"))[:-cfg["keep_backups"]]
    for f in old:
        f.unlink(missing_ok=True)
        f.with_suffix(".patch").unlink(missing_ok=True)
    return tgz


def restore(tgz, before, paths):
    """Restore only measured reviewer edits; never touch the Git index."""
    for p in paths:
        target = (REPO / p).resolve()
        if REPO.resolve() not in target.parents and target != REPO.resolve():
            raise SystemExit(f"Unsafe restore path rejected: {p}")
        if p in before:
            r = sh(["tar", "xzf", str(tgz), "-C", str(REPO), p])
            if r.returncode:
                raise SystemExit(f"Restore failed for {p}: {r.stderr[-800:]}")
        else:
            (REPO / p).unlink(missing_ok=True)


def run_tests(cfg):
    if not cfg["test_cmd"]:
        return None, ""
    try:
        with TRK.working("running tests"):
            r = subprocess.run(cfg["test_cmd"], shell=True, cwd=REPO, capture_output=True, text=True,
                               timeout=cfg["test_timeout_min"] * 60)
    except subprocess.TimeoutExpired:
        return False, "tests timed out"
    return r.returncode == 0, (r.stdout + r.stderr)[-3000:]


# ---------------------------------------------------------------- director
def parse_decision(text):
    """Parse exactly one fenced JSON decision. Semantic checks happen separately."""
    blocks = re.findall(r"```json\s*(\{.*?\})\s*```", text, flags=re.S)
    if not blocks:
        return None
    try:
        d = json.loads(blocks[-1])
    except json.JSONDecodeError:
        return None
    return d if isinstance(d, dict) else None


def decision_issues(d):
    """Return actionable validation errors; invalid plans are corrected by the Director, not escalated."""
    if not isinstance(d, dict):
        return ["decision must be a JSON object"]
    issues = []
    next_agent = d.get("next")
    risk = d.get("risk")
    actions = d.get("actions")
    task = d.get("task")
    if next_agent not in {"implementer", "reviewer", "junie", "antigravity", "done", "human"}:
        issues.append("next must be implementer, reviewer, done, or human")
    if next_agent == "junie":
        next_agent = "implementer"
    elif next_agent == "antigravity":
        next_agent = "reviewer"
    if risk not in {"low", "medium", "high"}:
        issues.append("risk must be low, medium, or high")
    if not isinstance(actions, list) or not all(isinstance(a, str) for a in actions):
        issues.append("actions must be an array of strings")
        actions = []
    unknown = sorted(set(actions) - ALLOWED_ACTIONS)
    if unknown:
        issues.append(f"actions contain forbidden/unsupported values: {unknown}; never request commit, push, deploy, database migration, deletion, network, or secrets actions")
    if not isinstance(task, str):
        issues.append("task must be a string")
        task = "<invalid>"

    if next_agent in {"implementer", "reviewer"}:
        if not task.strip():
            issues.append(f"{next_agent} requires a non-empty task")
        if risk == "high":
            issues.append("high-risk work must be sent to human review or split into a lower-risk bounded task")
        if next_agent == "implementer" and not ({"edit_code", "edit_docs", "create_files"} & set(actions)):
            issues.append("Implementer must declare at least one of edit_code, edit_docs, or create_files")
        if next_agent == "reviewer" and actions != ["read_only"]:
            issues.append('Reviewer must use actions exactly ["read_only"]')

    if next_agent in {"done", "human"}:
        if task.strip():
            issues.append(f"{next_agent} must have an empty task")
        if actions:
            issues.append(f"{next_agent} must have actions: [] (no work is delegated)")
    if next_agent == "done":
        if risk == "high":
            issues.append("completion cannot be marked high risk; resolve the risk or request human review")
        if not isinstance(d.get("done_summary"), str) or not d["done_summary"].strip():
            issues.append("done requires a non-empty done_summary")
        if d.get("completion_kind") not in {"investigation", "repository_update"}:
            issues.append('done requires completion_kind: "investigation" or "repository_update"')
        deliverables = d.get("deliverables")
        if not isinstance(deliverables, list) or not deliverables or not all(isinstance(x, str) and x.strip() for x in deliverables):
            issues.append("done requires a non-empty deliverables array of repository-relative file paths")
    if next_agent == "human":
        if not isinstance(d.get("human_question"), str) or not d["human_question"].strip():
            issues.append("human requires a non-empty human_question")
    return issues


def decide(cfg, step, goal, notes, sys_note, extra_check=None):
    f = HANDOFF / f"{step:03d}-director.md"
    prompt = (
        f"{RULES}\n{role_instructions('director')}\n"
        f"GOAL: {goal}\nHUMAN NOTES (authoritative): {' | '.join(notes) or 'none'}\n"
        f"SYSTEM NOTES: {sys_note or 'none'}\n"
        "Read agents/PROTOCOL.md, agents/LEDGER.md and the newest handoff files. Use git status/diff as needed.\n"
        f"Team: {providers.provider_label(cfg, 'implementer')} implements one bounded task; "
        f"{providers.provider_label(cfg, 'reviewer')} investigates/reviews read-only.\n"
        "Return exactly one fenced JSON object. Schema: {\"next\":\"implementer|reviewer|done|human\","
        "\"task\":\"...\",\"actions\":[...],\"risk\":\"low|medium|high\","
        "\"reason\":\"...\",\"human_question\":\"...\",\"done_summary\":\"...\","
        "\"completion_kind\":\"investigation|repository_update\",\"deliverables\":[\"repo/relative/path\"]}.\n"
        "For the implementer, task must be non-empty and actions must include an editing action (edit_code, edit_docs, create_files); "
        "optionally include run_tests/run_build. For the reviewer, actions must be exactly [\"read_only\"]. "
        "For done: task=\"\", actions=[], risk=low or medium, non-empty done_summary, completion_kind, and deliverables. "
        "Use completion_kind=investigation when the result exists only as an agents/handoff artifact; use repository_update "
        "only when a requested repository document/file was actually changed by the Implementer in this job (this run or an earlier "
        "step recorded in the handoff evidence files). Deliverables must exist. "
        "Never request another Reviewer review when it already returned PASS after the last Implementer change. "
        "For human: task=\"\", actions=[], and a specific human_question. Never request forbidden actions. "
        "Do not choose done unless the Reviewer returned PASS after the last Implementer change (or after the investigation), "
        "tests configured for this run passed, and the deliverables satisfy the completion_kind."
    )
    last_issues = []
    for attempt in range(cfg["decision_retries"] + 1):
        try:
            if "roles" in cfg:
                director_head, director_index = head_state(), index_state()
                director_before = snapshot({rel(f)})
                director_backup = backup(cfg, step)
                raw = call(cfg, f"{providers.provider_label(cfg, 'director')} director", codex_cmd(cfg, f, prompt), f)
                if head_state() != director_head or index_state() != director_index:
                    raise DecisionError("director changed Git HEAD or index; hard stop for manual inspection")
                added, changed, removed = diff_snap(director_before, snapshot({rel(f)}))
                touched = added + changed + removed
                if touched:
                    restore(director_backup, director_before, touched)
                    raise DecisionError(f"director violated read-only policy; restored changes: {touched}")
            else:
                raw = call(cfg, f"{providers.provider_label(cfg, 'director')} director", codex_cmd(cfg, f, prompt), f)
        except AgentError as e:
            raise DecisionError(f"{providers.provider_label(cfg, 'director')} director failed: {e}") from e
        d = parse_decision(raw)
        # Accept legacy vendor-named decisions, but normalize immediately to logical roles.
        if isinstance(d, dict):
            d["next"] = {"junie": "implementer", "antigravity": "reviewer"}.get(
                d.get("next"), d.get("next")
            )
        issues = decision_issues(d)
        if not issues and extra_check:
            issues = extra_check(d) or []
        if not issues:
            return d
        last_issues = issues
        prompt += (
                "\nYour previous decision was rejected by the orchestration validator for these exact reasons:\n- "
                + "\n- ".join(issues)
                + "\nCorrect the decision. Do not ask the human to approve a malformed JSON decision. "
                  "Return only one corrected fenced JSON object matching the schema exactly."
        )
    raise DecisionError(
        f"{providers.provider_label(cfg, 'director')} produced an invalid decision after {cfg['decision_retries'] + 1} attempts: "
        + "; ".join(last_issues)
    )


def policy(d):
    # Structural/action validation is performed inside decide() and corrected there.
    # Only an explicit human decision reaches the escalation path.
    if d.get("next") == "human":
        return [d.get("human_question", "Human decision requested")]
    return []


# ---------------------------------------------------------------- humans
def escalate(cfg, why, question, goal):
    text = f"Goal: {goal}\nWhy: {'; '.join(why)}\nQuestion: {question}\n"
    (AG / "ESCALATION.md").write_text(text)
    notify(f"Needs you: {question}")
    TRK.waiting(question)
    ledger(f"\n### ESCALATION\n{text}")
    if cfg["on_escalate"] == "stop":
        sys.exit(3)
    ans = input("Your answer (empty = stop and save): ").strip()
    if not ans:
        sys.exit(3)
    (AG / "ESCALATION.md").unlink(missing_ok=True)
    ledger(f"HUMAN ANSWER: {ans}")
    TRK.resumed()
    return f"Q: {question} | A: {ans}"


def finish(cfg, goal, initial, summary, status, steps, review_text="", completion_kind="", deliverables=None):
    added, changed, removed = diff_snap(initial, snapshot())
    files = sorted(set(added + changed + removed))
    earlier = sorted(f for f in job_changed_files() if f not in files and (REPO / f).is_file())
    notes_txt = open_notes(review_text)
    deliverables = deliverables or []
    deliverable_lines = []
    for item in deliverables:
        kind = "handoff evidence only (does not mean project documentation changed)" if item.startswith("agents/handoff/") else "repository artifact"
        deliverable_lines.append(f"- {item} — {kind}")
    (AG / "FINAL_REPORT.md").write_text(
        f"# Final report ({status})\nGoal: {goal}\nSteps run: {steps}\n\n"
        f"Added: {added or 'none'}\nModified: {changed or 'none'}\nRemoved: {removed or 'none'}\n"
        f"Changed earlier in this job (from recorded evidence): {earlier or 'none'}\n\n"
        f"Completion kind: {completion_kind or 'not completed'}\n"
        f"Deliverables:\n{chr(10).join(deliverable_lines) if deliverable_lines else 'none verified'}\n\n"
        f"Director summary:\n{summary or '(none)'}\n\n"
        f"Open reviewer notes (minor, NOT fixed):\n{notes_txt or 'none'}\n\n"
        f"See agents/LEDGER.md for the full history.\n")
    TRK.final(status, summary, files + earlier, bool(notes_txt), steps)
    notify(f"Autopilot {status}")


def reconstruct_state():
    """Recover change/review ordering from script-written evidence when --continue is used."""
    state = {"change": 0, "review": 0, "verdict": None}
    last_review = ""
    for f in sorted(HANDOFF.glob("*-evidence.md")):
        m = re.match(r"(\d+)-evidence\.md$", f.name)
        if not m:
            continue
        step_no = int(m.group(1))
        body = f.read_text(errors="replace")
        header = body.splitlines()[0] if body else ""
        role_m = re.search(r"\brole=(implementer|reviewer)\b", header)
        legacy_m = re.search(r"\((junie|antigravity)\)", header)
        role = role_m.group(1) if role_m else (
            {"junie": "implementer", "antigravity": "reviewer"}.get(legacy_m.group(1))
            if legacy_m else None
        )
        if role not in {"implementer", "reviewer"}:
            continue
        touched = any(re.match(r"^(Added|Modified|Removed): (?!none$).+", line) for line in body.splitlines())
        if role == "implementer" and touched:
            state["change"] = step_no
        if role == "reviewer":
            vm = re.search(r"^Verdict: (PASS|FAIL|BLOCKED|UNKNOWN)$", body, re.M)
            if vm:
                state["review"], state["verdict"] = step_no, vm.group(1)
                result = HANDOFF / f"{step_no:03d}-reviewer-result.md"
                if not result.exists():
                    result = HANDOFF / f"{step_no:03d}-antigravity-result.md"
                if result.exists():
                    last_review = result.read_text(errors="replace")
    return state, last_review


def job_changed_files():
    """Files the Implementer changed in any step of this job, read from script-written evidence.
    Lets a --continue run (or a run that only reviews) finish work built in earlier steps."""
    files = set()
    for f in HANDOFF.glob("*-evidence.md"):
        lines = f.read_text(errors="replace").splitlines()
        if not lines or not ("role=implementer" in lines[0] or "(junie)" in lines[0]):
            continue
        for line in lines:
            m = re.match(r"^(?:Added|Modified): (\[.*\])$", line)
            if m:
                try:
                    files.update(x for x in ast.literal_eval(m.group(1)) if isinstance(x, str))
                except (ValueError, SyntaxError):
                    pass
    return files


def validate_deliverables(d, initial, state):
    """Verify that completion claims point to real artifacts of the declared kind."""
    blockers = []
    deliverables = d.get("deliverables", [])
    resolved = []
    for raw in deliverables:
        rel_path = pathlib.PurePosixPath(raw)
        if rel_path.is_absolute() or ".." in rel_path.parts or not rel_path.parts:
            blockers.append(f"unsafe deliverable path: {raw}")
            continue
        target = (REPO / pathlib.Path(*rel_path.parts)).resolve()
        if REPO.resolve() not in target.parents or not target.is_file() or target.stat().st_size == 0:
            blockers.append(f"deliverable is missing, empty, or outside the repository: {raw}")
            continue
        resolved.append(raw)

    kind = d.get("completion_kind")
    if kind == "investigation":
        if not any(p.startswith("agents/handoff/") for p in resolved):
            blockers.append("investigation completion requires at least one non-empty agents/handoff deliverable")
    elif kind == "repository_update":
        repository_files = [p for p in resolved if not p.startswith("agents/")]
        if not repository_files:
            blockers.append("repository_update requires a deliverable outside agents/")
        if repository_files:
            added, changed, removed = diff_snap(initial, snapshot())
            changed_this_run = set(added + changed) | job_changed_files()
            if not any(p in changed_this_run for p in repository_files):
                blockers.append("repository_update requires at least one declared repository deliverable changed during this run")

    if not state.get("review") or state.get("verdict") != "PASS":
        blockers.append("completion requires a recorded Reviewer PASS")
    if state.get("review", 0) <= state.get("change", 0):
        blockers.append("Reviewer PASS must occur after the latest Implementer change")
    return blockers, resolved


# ---------------------------------------------------------------- main loop
def main():
    argv = sys.argv[1:]
    flags = {a for a in argv if a.startswith("--")}
    unknown_flags = flags - {"--no-wait", "--continue", "--status", "--watch", "--quiet", "--verbose"}
    if unknown_flags:
        sys.exit(f"Unsupported flags: {sorted(unknown_flags)}")
    if flags & {"--status", "--watch"}:
        show_status(watch="--watch" in flags)
        return
    mode = "quiet" if "--quiet" in flags else "verbose" if "--verbose" in flags else "compact"
    args = [a for a in argv if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    goal, cfg = args[0], load_cfg()
    if "--no-wait" in flags:
        cfg["on_escalate"] = "stop"
    HANDOFF.mkdir(parents=True, exist_ok=True)
    if not (REPO / ".git").exists():
        sys.exit("Run this command from the root of a Git worktree.")

    job_goal, first_note = goal, None
    if "--continue" in flags and LEDGER.exists():
        m = re.match(r"# Ledger\nGoal: (.*?)\nStarted:", LEDGER.read_text(errors="replace"), flags=re.S)
        if m and m.group(1).strip():  # keep steering by the ORIGINAL goal; the new text is a human instruction
            job_goal, first_note = m.group(1).strip(), f"Latest human instruction: {goal}"
        ledger(f"\n## Continued {time.ctime()} - instruction: {goal}")
        step = max([int(m.group(1)) for f in HANDOFF.iterdir() if (m := re.match(r"(\d+)-", f.name))] or [0])
    else:
        archive = AG / "archive" / time.strftime("%Y%m%d-%H%M%S")
        old = list(HANDOFF.iterdir())
        if old:
            archive.mkdir(parents=True, exist_ok=True)
            for f in old:
                shutil.move(str(f), str(archive / f.name))
        LEDGER.write_text(f"# Ledger\nGoal: {goal}\nStarted: {time.ctime()}\n")
        step = 0

    initial, t0 = snapshot(), time.time()
    start_index = index_state()
    notes, sys_note, fails, seen = ([first_note] if first_note else []), "", 0, collections.Counter()
    done_rejections = 0
    if "--continue" in flags:
        st, last_review = reconstruct_state()
    else:
        st, last_review = {"change": 0, "review": 0, "verdict": None}, ""
    summary = ""
    TRK.start(goal, cfg, st, mode)
    last_agent = [None]

    def redundant_review(d):
        if (d.get("next") == "reviewer" and st["change"] > 0 and st["verdict"] == "PASS"
                and st["review"] > st["change"] and last_agent[0] == "reviewer"):
            return [f"Reviewer already returned PASS at step {st['review']} and nothing changed since; do not "
                    "review again. Choose done (repository_update with deliverables changed by the Implementer "
                    "in this job, or investigation with the latest handoff result) or assign the Implementer "
                    "a concrete remaining change"]
        return []

    for _ in range(cfg["max_steps"]):
        if time.time() - t0 > cfg["max_minutes"] * 60:
            finish(cfg, job_goal, initial, "time budget exhausted", "stopped", step, last_review)
            sys.exit(4)
        step += 1
        try:
            d = decide(cfg, step, job_goal, notes, sys_note, extra_check=redundant_review)
        except DecisionError as e:
            message = str(e)
            ledger(f"\nDECISION VALIDATION STOP: {message}")
            finish(cfg, job_goal, initial, message, "stopped", step, last_review)
            sys.exit(5)
        sys_note = ""
        ledger(f"\n## Step {step}: director -> {d['next']} (risk {d['risk']}, actions {d['actions']})\n"
               f"{d.get('reason', '')}")
        selected_provider = providers.provider_for(cfg, d["next"]) if d["next"] in {"implementer", "reviewer"} else None
        TRK.decision(step, d, selected_provider)

        if d["next"] == "human":
            q = d.get("human_question") or "Codex requested a human decision"
            notes.append(escalate(cfg, ["director requested a human decision"], q, job_goal))
            continue

        if d["next"] == "done":
            blockers, verified_deliverables = validate_deliverables(d, initial, st)
            ok, tail = run_tests(cfg)
            TRK.set_tests(ok, tail)
            if ok is False:
                blockers.append("configured tests are failing: " + tail[-800:])
            if blockers:
                sys_note = ("Completion evidence was rejected; choose the next bounded task or correct the deliverables: "
                            + "; ".join(blockers)
                            + ". If the work already exists and was reviewed, declare deliverables the Implementer changed earlier in "
                              "this job. Do not request more reviews when a PASS already follows the last change.")
                ledger(f"DONE REJECTED: {sys_note}")
                TRK.warn("completion rejected: " + blockers[0], "rejections")
                done_rejections += 1
                if done_rejections >= cfg["max_done_rejections"]:
                    finish(cfg, job_goal, initial, sys_note, "stopped", step, last_review)
                    sys.exit(5)
                continue
            summary = d.get("done_summary", d.get("reason", ""))
            finish(cfg, job_goal, initial, summary, "done", step, last_review,
                   d.get("completion_kind", ""), verified_deliverables)
            return

        done_rejections = 0
        h = hashlib.sha1(d["task"].encode()).hexdigest()
        seen[h] += 1
        if seen[h] >= 3:
            notes.append(escalate(cfg, ["the same task was issued 3 times (loop?)"],
                                  "The director keeps repeating one task. What should change?", goal))
            seen.clear()
            continue

        tag, role = f"{step:03d}", d["next"]
        provider = providers.provider_for(cfg, role)
        task_f, res_f, ev_f = (HANDOFF / f"{tag}-{role}-task.md", HANDOFF / f"{tag}-{role}-result.md",
                               HANDOFF / f"{tag}-evidence.md")
        task_f.write_text(d["task"])
        head0, index0, before = head_state(), index_state(), snapshot({rel(res_f)})
        if index0 != start_index:
            sys.exit("HARD STOP: Git index changed before agent invocation; refusing to run.")
        tgz = backup(cfg, step)
        if role == "implementer":
            prompt = (f"{RULES}\n{role_instructions('implementer')}\nYou are the Implementer running on provider "
                      f"{provider}. Read agents/PROTOCOL.md and {rel(task_f)}. Do exactly that task and nothing else. "
                      f"When finished, write a report to {rel(res_f)} with sections: Summary, Files changed, "
                      f"Tests run and exact output, What I did NOT do, Risks.")
        else:
            prompt = (f"{RULES}\n{role_instructions('reviewer')}\nYou are the Reviewer running on provider "
                      f"{provider}. DO NOT edit any files. Read agents/PROTOCOL.md and {rel(task_f)}, then inspect "
                      f"git status, git diff and the files involved, and the latest files in agents/handoff/. "
                      f"Report findings by severity (blocker/major/minor) with file paths and evidence. "
                      f"Your final line must be exactly VERDICT: PASS, VERDICT: FAIL or VERDICT: BLOCKED.")
        cmd = providers.build_command(cfg, role, prompt, res_f, REPO)
        check_denied = role == "reviewer" and provider == "antigravity"
        t_step, err_msg = time.time(), None
        try:
            out, ok = call(cfg, f"{provider} ({role})", cmd, res_f, check_denied), True
        except AgentTimeout as e:
            notify("HARD STOP: agent timed out")
            ledger(f"HARD STOP: {e}")
            TRK.out(TRK.c("1;31", f"{TRK.ic['fail']} HARD STOP: {e}. Inspect the worktree and processes before continuing."), "always")
            sys.exit(2)
        except AgentError as e:
            out, ok, err_msg = str(e), False, str(e).replace("\n", " ")

        if head_state() != head0:
            notify("HARD STOP: commit/branch changed")
            TRK.out(TRK.c("1;31", f"{TRK.ic['fail']} HARD STOP: HEAD or branch changed during the step. Backups: agents/backups/autopilot/"), "always")
            ledger("HARD STOP: HEAD or branch changed during the step.")
            sys.exit(2)
        if index_state() != index0:
            notify("HARD STOP: Git index changed")
            TRK.out(TRK.c("1;31", f"{TRK.ic['fail']} HARD STOP: Git index changed during the agent run (nothing was restored automatically)."), "always")
            ledger("HARD STOP: Git index changed during the agent run; manual inspection required.")
            sys.exit(2)

        added, changed, removed = diff_snap(before, snapshot({rel(res_f)}))
        touched, ev, warns = added + changed + removed, [], []
        if role == "reviewer" and touched:
            restore(tgz, before, touched)
            ev.append(f"Reviewer modified files and they were REVERTED: {touched}")
            warns.append((f"reviewer edited {len(touched)} file(s); reverted", "reverts"))
            sys_note += "The reviewer modified files; the script reverted them. Reviewer must stay read-only. "
            touched, ok = [], False
        if role == "implementer":
            viol = [p for p in touched if protected(cfg, p)]
            if viol:
                restore(tgz, before, viol)
                touched = [p for p in touched if p not in viol]
                ev.append(f"PROTECTED paths were touched and REVERTED: {viol}")
                warns.append((f"protected path(s) reverted: {', '.join(viol)[:80]}", "reverts"))
                sys_note += f"Your last task caused edits to protected paths {viol}; they were reverted. "
                ok = False
            if len(touched) > cfg["max_files_per_step"]:
                notes.append(escalate(cfg, [f"{len(touched)} files changed in one step"],
                                      f"The Implementer changed {len(touched)} files (limit {cfg['max_files_per_step']}). "
                                      f"Keep the changes?", goal))
            if touched:
                st["change"] = step
            t_ok, tail = run_tests(cfg)
            TRK.set_tests(t_ok, tail)
            if t_ok is not None:
                ev.append(f"Tests (run by the script): {'PASS' if t_ok else 'FAIL'}\n{tail[-1200:]}")
                if not t_ok:
                    ok = False
                    sys_note += "Configured test command failed; resolve it before proceeding. "
        verdict = None
        if role == "reviewer" and ok:
            v = re.findall(r"VERDICT:\s*(PASS|FAIL|BLOCKED)", out)
            verdict = v[-1] if v else "UNKNOWN"
            st["review"], st["verdict"], last_review = step, verdict, out

        ev_f.write_text(f"# Evidence for step {step} (role={role}, provider={provider}), measured by the script\n"
                        f"Agent run ok: {ok}\nAdded: {added or 'none'}\nModified: {changed or 'none'}\n"
                        f"Removed: {removed or 'none'}\nVerdict: {verdict}\n" + "\n".join(ev) + "\n")
        ledger(f"- {provider} ({role}): ok={ok}, changed={touched or 'none'}, verdict={verdict}, "
               f"{'; '.join(e.splitlines()[0] for e in ev)}\n  result: {out[:300].strip()!r}")

        TRK.step_done(role, time.time() - t_step, ok, touched, verdict, err_msg, warns, provider=provider)
        last_agent[0] = role
        for e in ev:
            TRK.verbose("      " + e.splitlines()[0])
        q = human_question(out) if ok else None
        if q:
            notes.append(escalate(cfg, [f"{provider} ({role}) asked for a decision"], q, job_goal))
        fails = 0 if ok else fails + 1
        if fails >= cfg["max_failures_in_row"]:
            notes.append(escalate(cfg, [f"{fails} failed steps in a row"],
                                  f"Last problem: {out[:300]}. How should I proceed?", goal))
            fails = 0

    finish(cfg, job_goal, initial, f"step budget ({cfg['max_steps']}) exhausted before completion", "stopped",
           step, last_review)
    sys.exit(4)


def entry():
    """Run main() and record how the process ended in agents/STATUS.json."""
    try:
        main()
    except SystemExit as e:
        TRK.on_exit(e.code)
        raise
    except KeyboardInterrupt:
        TRK.state = "interrupted"
        TRK.final_msg = "interrupted by Ctrl+C; run: baton continue \"carry on\""
        TRK.write_status()
        print("\nInterrupted. Status saved in agents/STATUS.txt; resume with: baton continue \"carry on\"")
        sys.exit(130)
    except Exception as e:
        TRK.state, TRK.final_msg = "error", f"crashed: {type(e).__name__}: {e}"[:200]
        TRK.write_status()
        raise


if __name__ == "__main__":
    entry()
