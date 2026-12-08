#!/usr/bin/env python3
"""
baton engine: a configured Director plans, an Implementer changes files, and a Reviewer verifies.

The provider for each role is selected independently in configuration. The script (not the AI)
enforces repository guardrails and only interrupts for real escalations.

Use the `baton` command (see `baton --help`). This runner never stages or commits.
Exit codes: 0 done | 2 hard stop (HEAD/branch/index changed, or an agent timed out) | 3 waiting for human |
4 budget exhausted | 5 invalid decisions or Director failure | 6 paused: an agent is unavailable (usage limit,
sign-in, missing CLI, model, permission)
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

from . import failures, providers, stream
from . import memory as memmod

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
    "transient_retries": 2,       # rate-limit/network retries, only when the worktree is provably unchanged
    "retry_backoff_sec": 30,      # first retry wait; doubles each time (a reported Retry-After wins)
    "wait_on_limit_min": 0,       # >0: if a usage limit resets within this many minutes, wait and retry
    "memory": True,               # share agents/MEMORY.md with every role and update it after each job
    "memory_max_chars": 6000,     # size cap of the memory text placed in prompts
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
    def __init__(self, message="", failure=None):
        super().__init__(message)
        self.failure = failure


class AgentTimeout(AgentError):
    pass


class AgentUnavailable(AgentError):
    """Blocking failure: usage limit, sign-in, missing CLI, unknown model, or a denied permission."""


class DecisionError(AgentError):
    pass


# ---------------------------------------------------------------- paths (resolved at call time, so tests can patch AG)
def job_file():
    return AG / "JOB.json"


def inbox_file():
    return AG / "INBOX.jsonl"


def memory_file():
    return AG / "MEMORY.md"


def transcripts_dir():
    return AG / "transcripts"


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


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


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
                "decision_retries", "max_done_rejections", "memory_max_chars"):
        if not _is_int(cfg.get(key)) or cfg[key] < 1:
            raise SystemExit(f"{key} must be a positive integer")
    for key in ("transient_retries", "retry_backoff_sec", "wait_on_limit_min"):
        if not _is_int(cfg.get(key)) or cfg[key] < 0:
            raise SystemExit(f"{key} must be a non-negative integer")
    if not isinstance(cfg.get("memory"), bool):
        raise SystemExit("memory must be true or false")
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
    """macOS notification. The text is passed as an argument, never spliced into AppleScript source."""
    if sys.platform != "darwin":
        return
    try:
        sh(["osascript", "-e", "on run argv", "-e", 'display notification (item 1 of argv) with title "Baton"',
            "-e", "end run", "--", str(msg)[:200]])
    except OSError:
        pass


def ledger(text):
    with LEDGER.open("a") as f:
        f.write(text.rstrip() + "\n")


def rel(p):
    return str(p.relative_to(REPO))


def rel_or_str(p):
    if p is None:
        return ""
    try:
        return rel(p)
    except ValueError:
        return str(p)


def clock(ts=None):
    return time.strftime("%H:%M:%S", time.localtime(ts if ts is not None else time.time()))


def stamp(ts=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts if ts is not None else time.time()))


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


def memory_bytes():
    try:
        return memory_file().read_bytes()
    except OSError:
        return None


def restore_memory(before, who):
    """Agents propose memory through the Director's decision; direct edits to MEMORY.md are undone."""
    if memory_bytes() == before:
        return False
    path = memory_file()
    if before is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(before)
    TRK.warn(f"{who} edited agents/MEMORY.md directly; restored it", "reverts")
    return True


# ---------------------------------------------------------------- terminal tracking
STATUS_JSON, STATUS_TXT, RUN_LOG = AG / "STATUS.json", AG / "STATUS.txt", AG / "RUN.log"
FINAL_STATES = {"done", "stopped", "needs-human", "hard-stop", "error", "interrupted", "blocked"}
ANSI_STRIP = re.compile(r"\x1b\[[0-9;]*m")
STALL_SEC = 600          # `baton watch` warns when an agent printed nothing for this long
HEARTBEAT_SEC = 300      # non-terminal output (CI, redirected logs) gets a "still working" line this often
NEXT_STEPS = {
    "done": 'new job: baton run "..."   ·   follow-up on this job: baton continue "..."',
    "stopped": 'carry on with a fresh budget: baton continue "carry on"   (or adjust the goal in your instruction)',
    "needs-human": 'answer with: baton continue "your answer"   (the question is in agents/ESCALATION.md)',
    "hard-stop": 'inspect `git status` / `git diff` and agents/LEDGER.md first, then: baton continue "carry on"',
    "interrupted": 'resume with: baton continue "carry on"',
    "error": 'see agents/RUN.log, then resume with: baton continue "carry on"',
    "crashed": 'resume with: baton continue "carry on"',
}


def clip(text, n):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def fmt_dur(sec):
    sec = int(max(sec, 0))
    if sec >= 3600:
        return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"
    return f"{sec // 60}m{sec % 60:02d}s" if sec >= 60 else f"{sec}s"


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, TypeError, ValueError):
        return True
    return True


def next_hint(state, d):
    paused = d.get("blocked") or {}
    if state == "blocked" and paused.get("hint"):
        return paused["hint"]
    return NEXT_STEPS.get("crashed" if state.startswith("crashed") else state, "")


def render_status(d):
    """Plain-text status (also used for agents/STATUS.txt). Computes live clocks from the JSON."""
    now = time.time()
    state = d.get("state", "?")
    running = state in ("running", "waiting-human")
    if running and not pid_alive(d.get("pid")):
        state = "crashed-or-killed (process is gone)"
        running = False
    updated, t0 = d.get("updated", now), d.get("t0", now)
    end = now if running else updated
    shown = {"blocked": "paused"}.get(state, state)
    lines = [f"Baton:     {shown.upper()} (pid {d.get('pid')}) · started {clock(t0)} · updated {clock(updated)} "
             f"({fmt_dur(now - updated)} ago)",
             f"Goal:      {clip(d.get('goal', ''), 110)}" + (f"   [job {d['job_id']}]" if d.get("job_id") else "")]
    if d.get("instruction"):
        lines.append(f"Latest:    {clip(d['instruction'], 110)}")
    lines.append(f"Progress:  step {d.get('run_step', 0)} of max {d.get('max_steps')} · "
                 f"elapsed {fmt_dur(end - t0)} of {d.get('max_minutes')}m")
    cur = d.get("now")
    if cur and running:
        lines.append(f"Now:       {cur.get('desc')} · since {clock(cur['started'])} ({fmt_dur(now - cur['started'])})")
        if cur.get("activity"):
            lines.append(f"Doing:     {clip(cur['activity'], 100)}  ({fmt_dur(now - cur.get('activity_at', now))} ago)")
        quiet = now - cur.get("activity_at", cur["started"])
        if cur.get("role") and quiet > STALL_SEC:
            lines.append(f"Warning:   no output for {fmt_dur(quiet)}; the agent may be thinking, waiting on a prompt, "
                         f"or stuck")
        if cur.get("transcript"):
            lines.append(f"Output:    {cur['transcript']}   (follow live: baton tail -f)")
    elif state == "waiting-human":
        lines.append("Now:       waiting for your answer (see agents/ESCALATION.md)")
    paused = d.get("blocked")
    if paused:
        reset = ""
        if paused.get("resets_at"):
            left = paused["resets_at"] - now
            reset = (f" · resets {clock(paused['resets_at'])} (in {fmt_dur(left)})" if left > 0
                     else f" · reset time {clock(paused['resets_at'])} has passed")
        lines.append(f"Paused:    {paused.get('headline')}{reset}")
        if paused.get("detail"):
            lines.append(f"CLI said:  {clip(paused['detail'], 110)}")
    lines.append(f"Review:    {d.get('review', '-')}    Tests: {d.get('tests') or 'not run'}"
                 f"    Files changed this run: {d.get('files_changed', 0)}")
    c = d.get("counts", {})
    lines.append(f"Health:    {d.get('health', '?')}  (failures {c.get('failures', 0)}, retries {c.get('retries', 0)}, "
                 f"rejected completions {c.get('rejections', 0)}, reverts {c.get('reverts', 0)}, "
                 f"escalations {c.get('escalations', 0)})")
    if d.get("next_needed") and running:
        lines.append(f"Pending:   {d['next_needed']}")
    if d.get("final_msg"):
        lines.append(f"Result:    {clip(d['final_msg'], 200)}")
    if not running:
        hint = next_hint(state, d)
        if hint:
            lines.append(f"Next:      {hint}")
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
        text = render_status(d) if d else "No baton run found (agents/STATUS.json is missing)."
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
        self.ic = ({"ok": "✓", "fail": "✗", "warn": "⚠", "wait": "⏸", "go": "▶",
                    "note": "✉", "mem": "◆", "bar": "│"} if utf
                   else {"ok": "OK", "fail": "XX", "warn": "!!", "wait": "..", "go": ">>", "note": "@@",
                         "mem": "**", "bar": "|"})
        self.spin = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏" if utf else "|/-\\"
        self.lock = threading.RLock()
        self.ticking = False
        self.reset()

    def reset(self):
        self.goal, self.t0, self.max_steps, self.max_minutes = "", time.time(), 0, 0
        self.run_i, self.state, self.now, self.cur_reason, self.indent = 0, "idle", None, "", 21
        self.tests, self.tests_n, self.files, self.final_msg = None, None, set(), ""
        self.counts = {"failures": 0, "retries": 0, "rejections": 0, "reverts": 0, "escalations": 0}
        self.last_ok, self.problem_at = True, 0
        self.recent = collections.deque(maxlen=6)
        self.st = {"change": 0, "review": 0, "verdict": None}
        self.pause_info, self.job_id, self.instruction, self.status_at = None, "", "", 0.0

    # ---- formatting helpers
    def c(self, code, text):
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def emit(self, line):
        with self.lock:
            if self.ticking:
                sys.stdout.write("\r\033[K")
            print(line, flush=True)

    def out(self, line, level="normal"):
        plain = ANSI_STRIP.sub("", line)
        self.log(plain)
        show = {"quiet": level == "always", "compact": level in ("always", "normal"), "verbose": True}[self.mode]
        if show:
            self.emit(line)

    def verbose(self, line):
        self.out(line, "verbose")

    def log(self, line):
        if not self.active:
            return
        line = re.sub(r"^\d\d:\d\d:\d\d ", "", line.strip())  # the log line already starts with date and time
        try:
            with RUN_LOG.open("a") as f:
                f.write(f"{stamp()} {line}\n")
        except OSError:
            pass

    def remember(self, line):
        self.recent.append(f"{time.strftime('%H:%M')} {line}")

    # ---- derived status
    def review_state(self):
        if self.st["change"] > self.st["review"]:
            return "PENDING"
        return self.st["verdict"] or "-"

    def health(self):
        if self.state == "waiting-human":
            return "WAITING"
        if self.state == "blocked":
            return "PAUSED"
        if not self.last_ok:
            return "TROUBLE"
        if not any(self.counts.values()):
            return "SMOOTH"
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
        return self.c({"SMOOTH": "32", "WATCH": "33", "TROUBLE": "31", "WAITING": "33", "PAUSED": "33"}.get(h, "0"), h)

    # ---- status files
    def write_status(self):
        if not self.active:
            return
        self.status_at = time.time()
        data = {"state": self.state, "pid": os.getpid(), "goal": self.goal, "t0": self.t0,
                "updated": time.time(), "run_step": self.run_i, "max_steps": self.max_steps,
                "max_minutes": self.max_minutes, "now": self.now, "review": self.review_state(),
                "tests": self.tests_txt(), "files_changed": len(self.files), "counts": self.counts,
                "health": self.health(), "next_needed": self.needed(), "recent": list(self.recent),
                "final_msg": self.final_msg, "job_id": self.job_id, "instruction": self.instruction,
                "blocked": self.pause_info}
        try:
            tmp = STATUS_JSON.with_name("STATUS.json.tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, STATUS_JSON)
            STATUS_TXT.write_text(render_status(data) + "\n")
        except (OSError, TypeError, ValueError):
            pass

    # ---- lifecycle
    def start(self, goal, cfg, st, mode, job_id="", instruction="", fresh=True):
        self.reset()
        self.active, self.mode, self.st = True, mode, st
        self.goal, self.max_steps, self.max_minutes, self.state = goal.replace("\n", " "), cfg["max_steps"], cfg["max_minutes"], "running"
        self.job_id, self.instruction = job_id, " ".join(instruction.split())
        kind = "continue" if instruction else "start"
        header = f"{stamp()} {kind} job {job_id}: {self.goal[:300]}" + (f" | instruction: {self.instruction[:300]}" if instruction else "")
        try:
            if fresh or not RUN_LOG.exists():
                RUN_LOG.write_text(header + "\n")
            else:
                with RUN_LOG.open("a") as f:
                    f.write("\n" + header + "\n")
        except OSError:
            pass
        title = f"BATON · {clock()} · {'continuing' if instruction else 'new'} job {job_id}".rstrip()
        print(self.c("1", title))
        print(self.c("1", f"goal: {clip(self.goal, 100)}"))
        if instruction:
            print(self.c("1", f"your instruction: {clip(self.instruction, 90)}"))
        print(self.c("2", f"budget {self.max_steps} steps · {self.max_minutes} min · from another tab: "
                          f"baton watch | baton tail -f | baton note \"...\""), flush=True)
        self.write_status()

    def decision(self, step, d, provider=None):
        self.run_i += 1
        prefix = f"{clock()} [{self.run_i:02d}/{self.max_steps} {int((time.time() - self.t0) // 60)}m] "
        self.indent = len(prefix)
        txt = (d.get("reason") or d.get("task", "")).strip().replace("\n", " ")
        self.cur_reason = txt
        identity = f"{provider} / {d['next']}" if provider else d["next"]
        self.out(prefix + self.c("36", f"{self.ic['go']} {identity:<22}") + " " + clip(txt, 78)
                 + self.c("2", f"  risk {d['risk']}"))
        self.remember(f"step {step}: {identity} - {txt[:70]}")
        self.write_status()

    def note(self, text):
        self.out(f"{clock()} " + self.c("1;36", f"{self.ic['note']} note from you: ") + clip(text, 100), "always")
        self.remember(f"note from you: {text[:70]}")
        self.write_status()

    def remembered(self, facts):
        for fact in facts:
            self.out(" " * self.indent + self.c("2", f"{self.ic['mem']} remembered: {clip(fact, 100)}"))

    def activity(self, text):
        """Latest thing the running agent printed: shown in the ticker, `baton watch` and (verbose) the terminal."""
        if not self.active or not self.now or not text:
            return
        lines = [ln for ln in str(text).splitlines() if ln.strip()]
        if not lines:
            return
        self.now["activity"], self.now["activity_at"] = clip(lines[-1], 200), time.time()
        if self.mode == "verbose":
            for ln in lines:
                self.emit(" " * self.indent + self.c("2", f"{self.ic['bar']} {clip(ln, 150)}"))
        if time.time() - self.status_at >= 2:
            self.write_status()

    def set_tests(self, ok, tail):
        if ok is None:
            return
        self.tests = "PASS" if ok else "FAIL"
        n = re.findall(r"Ran (\d+) tests?|Tests run: (\d+)", tail or "")
        self.tests_n = next((a or b for a, b in reversed(n)), None)

    def step_done(self, agent, secs, ok, touched, verdict, note, warns, provider=None, hint=None):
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
        self.out(" " * self.indent + " · ".join(parts))
        identity = f"{provider} / {agent}" if provider else agent
        plain = f"step {self.run_i}: {identity} {'ok' if ok else 'FAILED'} {fmt_dur(secs)}"
        self.remember(plain + (f" ({verdict})" if verdict else ""))
        if not ok and note:
            self.out(" " * self.indent + self.c("31", f"{self.ic['fail']} {clip(note, 130)}"), "always")
            self.remember(f"failed: {note[:80]}")
        if not ok and hint:
            self.out(" " * self.indent + self.c("2", f"  next: {clip(hint, 150)}"), "always")
        for msg, _ in warns:
            self.out(" " * self.indent + self.c("33", f"{self.ic['warn']} {clip(msg, 110)}"), "always")
            self.remember(f"warning: {msg[:80]}")
        self.write_status()

    def warn(self, msg, kind=None):
        if kind:
            self.counts[kind] = self.counts.get(kind, 0) + 1
        self.last_ok, self.problem_at = False, self.run_i
        self.out(" " * self.indent + self.c("33", f"{self.ic['warn']} {clip(msg, 130)}"), "always")
        self.remember(f"warning: {msg[:80]}")
        self.write_status()

    def failure_box(self, failure, touched=(), heading="FAILED", paused=False):
        """Explain an agent failure: what happened, what the CLI said, what happened to files, what to do."""
        pad = " " * self.indent
        self.last_ok, self.problem_at = False, self.run_i
        color = "1;33" if paused else "1;31"
        icon = self.ic["wait"] if paused else self.ic["fail"]
        self.out(pad + self.c(color, f"{icon} {heading} · {failure.headline()}"), "always")
        if failure.detail:
            self.out(pad + f"  CLI said:  {clip(failure.detail, 140)}", "always")
        if failure.resets_at:
            self.out(pad + f"  Resets:    {failure.reset_text()}", "always")
        changed = [p for p in touched if not p.startswith("agents/")]
        self.out(pad + "  Files:     " + (f"{len(changed)} file(s) changed before it stopped (kept): "
                                         f"{clip(', '.join(changed), 90)}" if changed
                                         else "no project files were changed in this step"), "always")
        self.out(pad + "  " + self.c("1", "Next:") + f"      {failure.hint}", "always")
        if failure.transcript:
            self.out(pad + self.c("2", f"  Output:    {failure.transcript}"), "always")
        self.remember(f"{heading.lower()}: {failure.headline()[:80]}")

    def blocked(self, failure, touched=()):
        self.state, self.pause_info = "blocked", failure.to_dict()
        self.failure_box(failure, touched, "PAUSED", paused=True)
        self.write_status()

    def waiting(self, question):
        self.counts["escalations"] += 1
        self.state = "waiting-human"
        self.out(" " * self.indent + self.c("1;33", f"{self.ic['wait']} NEEDS YOU: ") + question[:300]
                 + self.c("2", "  (agents/ESCALATION.md)"), "always")
        self.remember(f"waiting for you: {question[:70]}")
        self.write_status()

    def resumed(self):
        self.state = "running"
        self.remember("human answered, continuing")
        self.write_status()

    def final(self, status, summary, files, has_notes, steps):
        self.state = {"done": "done", "blocked": "blocked"}.get(status, "stopped")
        self.final_msg = summary
        code_files = [f for f in files if not f.startswith("agents/")]
        head = {"done": self.c("1;32", "══ DONE"), "blocked": self.c("1;33", "══ PAUSED")}.get(
            status, self.c("1;31", "══ STOPPED"))
        bits = [clock(), f"{self.run_i} steps", fmt_dur(time.time() - self.t0), f"{len(code_files)} file(s) changed",
                "review " + self.paint_review(self.review_state())]
        if self.tests:
            bits.append("tests " + self.tests_txt())
        bits.append(self.paint_health(self.health()))
        self.out(head + " · " + " · ".join(bits), "always")
        self.out("   " + (summary or "").strip().replace("\n", " ")[:220], "always")
        if has_notes:
            self.out("   " + self.c("33", f"{self.ic['warn']} open reviewer notes were NOT fixed - see agents/FINAL_REPORT.md"), "always")
        self.out(self.c("2", "   details: agents/FINAL_REPORT.md · agents/LEDGER.md · agents/RUN.log · "
                             "agents/transcripts/"), "always")
        if status != "blocked":  # a paused job already printed its own "Next:" line
            self.out("   " + self.c("1", "next: ") + NEXT_STEPS.get(self.state, ""), "always")
        self.write_status()

    def on_exit(self, code):
        """Record how the process ended when it leaves through sys.exit (hard stops, escalations, errors)."""
        if not self.active or self.state in FINAL_STATES:
            return
        mapping = {0: "done", 2: "hard-stop", 3: "needs-human", 4: "stopped", 5: "stopped", 6: "blocked"}
        self.state = mapping.get(code, "error") if isinstance(code, int) else "error"
        if isinstance(code, str):
            self.final_msg = code.replace("\n", " ")[:200]
        elif code == 3:
            self.final_msg = "waiting for a human answer; see agents/ESCALATION.md, then run: baton continue \"your answer\""
        self.log(f"exit: {self.state} {self.final_msg}")
        self.write_status()

    @contextlib.contextmanager
    def working(self, desc, role=None, provider=None, transcript=None):
        """Live one-line ticker (TTY) or periodic heartbeat (non-TTY) while an agent or the tests run."""
        started = time.time()
        self.now = {"desc": desc, "role": role, "provider": provider, "started": started,
                    "activity": "", "activity_at": started, "transcript": transcript or ""}
        self.write_status()
        stop, th = threading.Event(), None
        if self.active and self.mode != "quiet":
            def tick(i=0):
                last_beat = time.time()
                while not stop.wait(0.5):
                    cur = self.now or {}
                    el = int(time.time() - started)
                    act = cur.get("activity")
                    if self.tty:
                        line = f"{self.spin[i % len(self.spin)]} {desc} {el // 60:02d}:{el % 60:02d}" + (f" · {act}" if act else "")
                        width = shutil.get_terminal_size((100, 24)).columns
                        with self.lock:
                            sys.stdout.write("\r\033[K  " + self.c("2", clip(line, max(width - 3, 20))))
                            sys.stdout.flush()
                            self.ticking = True
                        i += 1
                    elif time.time() - last_beat >= HEARTBEAT_SEC:
                        last_beat = time.time()
                        self.emit(" " * self.indent + f"… {clock()} still working: {desc} {fmt_dur(el)}"
                                  + (f" · last: {clip(act, 80)}" if act else ""))
            th = threading.Thread(target=tick, daemon=True)
            th.start()
        try:
            yield
        finally:
            stop.set()
            if th:
                th.join()
                with self.lock:
                    if self.ticking:
                        sys.stdout.write("\r\033[K")
                        sys.stdout.flush()
                    self.ticking = False
            self.now = None
            self.write_status()

    def pause(self, seconds, why):
        until = time.time() + seconds
        with self.working(f"{why}; retrying at {clock(until)}"):
            while time.time() < until:
                time.sleep(min(1.0, max(until - time.time(), 0.05)))


TRK = Tracker()
JOB = {}          # the current job record (agents/JOB.json), filled by main()
RUN_CFG = {}      # effective configuration of the current process, for close_job()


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


def run_agent(cfg, label, cmd, out_file, check_denied=False, role=None, provider=None, transcript=None):
    """Run one agent CLI, streaming its activity; raise AgentError (with a classified Failure) on problems."""
    role = role or next((r for r in ("director", "implementer", "reviewer") if r in label), "agent")
    provider = provider or (label.split() or ["agent"])[0]
    TRK.verbose(f"--- {label} ---")
    out_file.unlink(missing_ok=True)
    fmt = providers.output_format(cfg, role) if role in ("director", "implementer", "reviewer") else "text"
    parser = stream.make_parser(fmt, REPO)
    shown = rel_or_str(transcript)
    log = stream.Transcript(transcript, f"{stamp()} {label}")

    def on_line(name, line):
        text = parser.feed(name, line)
        if text:
            for ln in text.splitlines():
                log.write(ln if name == "stdout" else f"[stderr] {ln}")
            TRK.activity(text)

    command = cmd[0] if cmd else ""
    timeout_min = cfg.get("agent_timeout_min", 45)
    if role == "director":
        desc = f"{provider} (director): deciding the next step"
    else:
        desc = f"{provider} ({role})" + (f": {clip(TRK.cur_reason, 50)}" if TRK.cur_reason else "")
    try:
        with TRK.working(desc, role, provider, shown):
            res = stream.run_streaming(cmd, REPO, timeout_min * 60, on_line)
    except OSError as e:  # executable missing, not executable, bad working directory
        log.write(f"cannot start: {e}")
        log.close()
        failure = failures.classify(role, provider, None, missing=True, command=command, transcript=shown)
        raise AgentUnavailable(str(failure), failure) from e
    log.write(f"exit {res.returncode} after {fmt_dur(res.seconds)}" + (" (timed out)" if res.timed_out else ""))
    log.close()
    stdout = ANSI.sub("", res.stdout).replace("\r", "").strip()
    stderr = ANSI.sub("", res.stderr).replace("\r", "").strip()
    text = parser.final(stdout).strip()
    if out_file.exists() and out_file.stat().st_size > 0:
        text = out_file.read_text(errors="replace")
    failure = failures.classify(
        role, provider, res.returncode, stdout if parser.name == "text" else text, stderr,
        ok_output=bool(text.strip()), timed_out=res.timed_out,
        reported_error=parser.error_text if parser.is_error else None, command=command,
        timeout_min=timeout_min, transcript=shown, check_denied=check_denied)
    if failure:
        if failure.kind == "timeout":
            raise AgentTimeout(str(failure), failure)
        if failure.blocking:
            raise AgentUnavailable(str(failure), failure)
        raise AgentError(str(failure), failure)
    if not (out_file.exists() and out_file.stat().st_size > 0):
        out_file.write_text(text)
    return text


def within_budget(cfg, wait):
    if not TRK.active:
        return True
    return time.time() + wait - TRK.t0 < cfg.get("max_minutes", 10 ** 6) * 60


def call(cfg, label, cmd, out_file, check_denied=False, role=None, provider=None, transcript=None, retry_guard=None):
    """Run an agent. A failed task is only retried automatically when it is transient (rate limit, network)
    or a usage limit that resets within wait_on_limit_min, AND retry_guard() proves that nothing changed
    (a timeout or a failure after partial edits is never retried)."""
    retries, waited_for_reset = 0, False
    while True:
        try:
            return run_agent(cfg, label, cmd, out_file, check_denied, role=role, provider=provider,
                             transcript=transcript)
        except AgentTimeout:
            raise
        except AgentError as e:
            f = e.failure
            if f is None or retry_guard is None:
                raise
            limit = cfg.get("transient_retries", 0)
            if f.transient and retries < limit:
                wait = f.retry_after or cfg.get("retry_backoff_sec", 30) * (2 ** retries)
                wait = min(max(wait, 1), 900)
                if not within_budget(cfg, wait) or not retry_guard():
                    raise
                retries += 1
                TRK.warn(f"{f.headline()}; nothing changed, retry {retries}/{limit} at {clock(time.time() + wait)}",
                         "retries")
                ledger_safe(f"RETRY {retries}/{limit} after {f.headline()}: {f.detail}")
                TRK.pause(wait, f"{f.provider} ({f.role}) {f.title}")
                continue
            reset_wait = cfg.get("wait_on_limit_min", 0)
            if (f.kind == "usage_limit" and f.resets_at and not waited_for_reset and reset_wait
                    and 0 < f.resets_at - time.time() <= reset_wait * 60):
                wait = f.resets_at - time.time() + 30
                if within_budget(cfg, wait) and retry_guard():
                    waited_for_reset = True
                    TRK.warn(f"{f.headline()}; waiting for the reset at {clock(f.resets_at)} "
                             f"(wait_on_limit_min={reset_wait})", "retries")
                    ledger_safe(f"WAITING FOR LIMIT RESET: {f.headline()}: {f.detail}")
                    TRK.pause(wait, f"{f.provider} usage limit")
                    continue
            raise


def ledger_safe(text):
    try:
        ledger(text)
    except OSError:
        pass


# ---------------------------------------------------------------- measuring, backup, restore
RUNNER_FILES = {"agents/LEDGER.md", "agents/RUN.log", "agents/JOB.json", "agents/INBOX.jsonl", "agents/MEMORY.md",
                "agents/MEMORY.md.tmp", "agents/JOB.json.tmp"}
RUNNER_PREFIXES = ("agents/backups/", "agents/archive/", "agents/transcripts/", "agents/FINAL_REPORT",
                   "agents/STATUS", "agents/ESCALATION")


def snapshot(exclude_paths=()):
    """Hash tracked + non-ignored untracked files, excluding runner outputs and one expected report.
    agents/MEMORY.md is guarded separately (restore_memory) because Baton itself writes it."""
    exclude_paths = set(exclude_paths)
    r = sh("git ls-files -z -co --exclude-standard", shell=True)
    if r.returncode:
        raise SystemExit("Unable to enumerate worktree files; refusing to continue")
    out = r.stdout.split("\0")
    snap = {}
    for f in out:
        if not f or f in exclude_paths or f in RUNNER_FILES or f.startswith(RUNNER_PREFIXES) \
                or "__pycache__" in f or f.startswith("agents/handoff/") and f.endswith("-evidence.md"):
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
    stamp_ = time.strftime("%Y%m%d-%H%M%S")
    tgz = backup_dir / f"{step:03d}-{stamp_}.tgz"
    patch = backup_dir / f"{step:03d}-{stamp_}.patch"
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


# ---------------------------------------------------------------- jobs: new, continue, archive, notes
def read_job():
    try:
        d = json.loads(job_file().read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def write_job(job):
    job["updated"] = time.time()
    path = job_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("JOB.json.tmp")
    tmp.write_text(json.dumps(job, indent=2))
    os.replace(tmp, path)


def new_job_id():
    return time.strftime("%Y%m%d-%H%M%S")


def active_run():
    """Status of another live baton process in this repository, or None."""
    try:
        d = json.loads(STATUS_JSON.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("state") not in ("running", "waiting-human"):
        return None
    pid = d.get("pid")
    if pid == os.getpid() or not pid_alive(pid):
        return None
    return d


def archive_job(prev):
    """Move the previous job's files to agents/archive/<job id>/ so a new job starts clean (nothing is deleted)."""
    name = (prev or {}).get("id") or time.strftime("%Y%m%d-%H%M%S")
    dest = AG / "archive" / name
    if dest.exists():
        dest = AG / "archive" / f"{name}-{time.strftime('%H%M%S')}"
    moves = []
    if HANDOFF.exists():
        moves += [(f, dest / "handoff" / f.name) for f in HANDOFF.iterdir()]
    tdir = transcripts_dir()
    if tdir.exists():
        moves += [(f, dest / "transcripts" / f.name) for f in tdir.iterdir()]
    for f in (LEDGER, AG / "FINAL_REPORT.md", job_file(), AG / "ESCALATION.md", RUN_LOG):
        if f.exists():
            moves.append((f, dest / f.name))
    if not moves:
        return None
    for src, target in moves:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(target))
    return dest


def queue_note(text):
    """Store an instruction for the running job (delivered to the Director before its next decision)."""
    path = inbox_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": time.time(), "text": text}) + "\n")


def take_inbox():
    path = inbox_file()
    if not path.exists():
        return []
    taking = path.with_name("INBOX.taking")
    try:
        os.replace(path, taking)
        raw = taking.read_text(encoding="utf-8", errors="replace")
        taking.unlink()
    except OSError:
        return []
    items = []
    for line in raw.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
            items.append(item)
    return items


def pending_question():
    path = AG / "ESCALATION.md"
    if not path.exists():
        return None
    m = re.search(r"^Question: (.*)", path.read_text(errors="replace"), re.M | re.S)
    return m.group(1).strip() if m else None


def list_jobs():
    """Current job plus archived jobs, newest first."""
    jobs = []
    cur = read_job()
    if cur:
        jobs.append(dict(cur, current=True))
    archive = AG / "archive"
    if archive.exists():
        for d in sorted(archive.iterdir(), reverse=True):
            if not d.is_dir():
                continue
            try:
                j = json.loads((d / "JOB.json").read_text())
            except (OSError, ValueError):
                j = None
            if isinstance(j, dict):
                jobs.append(dict(j, folder=rel_or_str(d)))
                continue
            goal = ""
            try:
                m = re.match(r"# Ledger\nGoal: (.*?)\nStarted:", (d / "LEDGER.md").read_text(errors="replace"), re.S)
                goal = m.group(1).strip() if m else ""
            except OSError:
                pass
            jobs.append({"id": d.name, "state": "archived", "goal": goal or "(older archive: handoff files only)",
                         "folder": rel_or_str(d)})
    return jobs


def current_transcript():
    try:
        d = json.loads(STATUS_JSON.read_text())
        t = (d.get("now") or {}).get("transcript")
        if t and (REPO / t).exists():
            return REPO / t
    except (OSError, ValueError, AttributeError):
        pass
    tdir = transcripts_dir()
    files = sorted(tdir.glob("*.log"), key=lambda p: p.stat().st_mtime) if tdir.exists() else []
    return files[-1] if files else None


def remember_decision(question, answer):
    if not RUN_CFG.get("memory", True):
        return
    try:
        memmod.add(memory_file(), "Decisions",
                   f"{memmod.stamp()} Q: {clip(question, 200)} → A: {clip(answer, 300)}"
                   + (f"  _(job {JOB['id']})_" if JOB.get("id") else ""))
    except OSError:
        pass


def remember_job():
    """One line per job in MEMORY.md 'Recent jobs' (updated in place when the job continues later)."""
    if not RUN_CFG.get("memory", True) or not JOB.get("id"):
        return
    labels = {"done": "DONE", "blocked": "PAUSED", "needs-human": "WAITING FOR YOU", "hard-stop": "HARD STOP",
              "interrupted": "INTERRUPTED", "error": "ERROR", "stopped": "STOPPED"}
    state = JOB.get("state", "?")
    files = JOB.get("files") or []
    shown = ", ".join(files[:5]) + (f" +{len(files) - 5} more" if len(files) > 5 else "")
    entry = (f"[{JOB['id']}] {memmod.stamp(JOB.get('created'))} → {time.strftime('%H:%M')} · "
             f"{labels.get(state, state.upper())} · {JOB.get('last_step', 0)} steps · "
             f"goal: {clip(JOB.get('goal', ''), 120)}"
             + (f" · changed: {shown}" if files else "")
             + (f" · result: {clip(JOB['summary'], 160)}" if JOB.get("summary") else ""))
    try:
        memmod.add(memory_file(), "Recent jobs", entry, key=f"[{JOB['id']}]")
        if JOB.get("open_notes"):
            memmod.add(memory_file(), "Open issues", f"[{JOB['id']}] {clip(JOB['open_notes'], 300)}",
                       key=f"[{JOB['id']}]")
    except OSError:
        pass


def close_job():
    """Persist how this process left the job (any exit path) in JOB.json and the project memory."""
    if not JOB.get("id") or not TRK.active:
        return
    JOB["state"] = TRK.state
    if JOB.get("runs"):
        JOB["runs"][-1].update(ended=time.time(), state=TRK.state)
    if TRK.pause_info:
        JOB["paused"] = TRK.pause_info
    try:
        write_job(JOB)
    except OSError:
        pass
    remember_job()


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
    provider = providers.provider_label(cfg, "director")
    memory_text = (memmod.prompt_text(memory_file(), cfg.get("memory_max_chars", 6000))
                   if cfg.get("memory", True) else "")
    prompt = (
        f"{RULES}\n{role_instructions('director')}\n"
        f"GOAL: {goal}\nHUMAN NOTES (authoritative): {' | '.join(notes) or 'none'}\n"
        f"SYSTEM NOTES: {sys_note or 'none'}\n"
        + (f"PROJECT MEMORY (agents/MEMORY.md: notes, decisions, learned facts and earlier jobs; it can be stale, "
           f"so verify it against the code):\n{memory_text}\nEND OF PROJECT MEMORY\n" if memory_text else "")
        + "Read agents/PROTOCOL.md, agents/LEDGER.md and the newest handoff files. Use git status/diff as needed.\n"
        f"Team: {providers.provider_label(cfg, 'implementer')} implements one bounded task; "
        f"{providers.provider_label(cfg, 'reviewer')} investigates/reviews read-only.\n"
        "Return exactly one fenced JSON object. Schema: {\"next\":\"implementer|reviewer|done|human\","
        "\"task\":\"...\",\"actions\":[...],\"risk\":\"low|medium|high\","
        "\"reason\":\"...\",\"human_question\":\"...\",\"done_summary\":\"...\","
        "\"completion_kind\":\"investigation|repository_update\",\"deliverables\":[\"repo/relative/path\"],"
        "\"memory\":[\"optional durable project fact\"]}.\n"
        "For the implementer, task must be non-empty and actions must include an editing action (edit_code, edit_docs, create_files); "
        "optionally include run_tests/run_build. For the reviewer, actions must be exactly [\"read_only\"]. "
        "For done: task=\"\", actions=[], risk=low or medium, non-empty done_summary, completion_kind, and deliverables. "
        "Use completion_kind=investigation when the result exists only as an agents/handoff artifact; use repository_update "
        "only when a requested repository document/file was actually changed by the Implementer in this job (this run or an earlier "
        "step recorded in the handoff evidence files). Deliverables must exist. "
        "Never request another Reviewer review when it already returned PASS after the last Implementer change. "
        "For human: task=\"\", actions=[], and a specific human_question. Never request forbidden actions. "
        "Do not choose done unless the Reviewer returned PASS after the last Implementer change (or after the investigation), "
        "tests configured for this run passed, and the deliverables satisfy the completion_kind. "
        "Optional memory: at most 3 short facts about THIS project that future jobs should know (build/test commands, "
        "architecture, conventions, decisions). Only facts you verified; never secrets; never task progress or status."
    )
    transcript = transcripts_dir() / f"{step:03d}-director-{provider}.log"
    label = f"{provider} director"
    last_issues = []
    for attempt in range(cfg["decision_retries"] + 1):
        try:
            if "roles" in cfg:
                director_head, director_index = head_state(), index_state()
                director_before = snapshot({rel(f)})
                mem0 = memory_bytes()
                director_backup = backup(cfg, step)
                err = None
                try:
                    raw = call(cfg, label, codex_cmd(cfg, f, prompt), f, role="director", provider=provider,
                               transcript=transcript, retry_guard=lambda: snapshot({rel(f)}) == director_before)
                except AgentError as e:
                    err = e
                if head_state() != director_head or index_state() != director_index:
                    raise DecisionError("director changed Git HEAD or index; hard stop for manual inspection")
                restore_memory(mem0, "director")
                added, changed, removed = diff_snap(director_before, snapshot({rel(f)}))
                touched = added + changed + removed
                if touched:
                    restore(director_backup, director_before, touched)
                    if err is None:
                        raise DecisionError(f"director violated read-only policy; restored changes: {touched}")
                    TRK.warn(f"director edited files before failing; restored: {', '.join(touched)}", "reverts")
                if err is not None:
                    raise err
            else:
                raw = call(cfg, label, codex_cmd(cfg, f, prompt), f, role="director", provider=provider,
                           transcript=transcript)
        except (AgentUnavailable, DecisionError):
            raise
        except AgentError as e:
            raise DecisionError(f"{provider} director failed: {e}", e.failure) from e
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
    ledger(f"\n### ESCALATION ({stamp()})\n{text}")
    if cfg["on_escalate"] == "stop":
        sys.exit(3)
    ans = input("Your answer (empty = stop and save): ").strip()
    if not ans:
        sys.exit(3)
    (AG / "ESCALATION.md").unlink(missing_ok=True)
    ledger(f"HUMAN ANSWER ({stamp()}): {ans}")
    remember_decision(question, ans)
    TRK.resumed()
    return f"Q: {question} | A: {ans}"


def pause_job(cfg, goal, initial, step, failure, touched, last_review):
    """An agent cannot continue (limit, sign-in, missing CLI...): save everything and exit with a clear next step."""
    ledger(f"\nPAUSED ({stamp()}): {failure.headline()}: {failure.detail}\nNext: {failure.hint}")
    notify(f"Baton paused: {failure.headline()}")
    TRK.blocked(failure, touched)
    finish(cfg, goal, initial, f"paused: {failure.headline()}", "blocked", step, last_review)
    sys.exit(6)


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
        f"# Final report ({status})\nGoal: {goal}\nJob: {JOB.get('id', '-')}\nFinished: {stamp()}\n"
        f"Steps run: {steps}\n\n"
        f"Added: {added or 'none'}\nModified: {changed or 'none'}\nRemoved: {removed or 'none'}\n"
        f"Changed earlier in this job (from recorded evidence): {earlier or 'none'}\n\n"
        f"Completion kind: {completion_kind or 'not completed'}\n"
        f"Deliverables:\n{chr(10).join(deliverable_lines) if deliverable_lines else 'none verified'}\n\n"
        f"Director summary:\n{summary or '(none)'}\n\n"
        f"Open reviewer notes (minor, NOT fixed):\n{notes_txt or 'none'}\n\n"
        f"See agents/LEDGER.md for the full history and agents/transcripts/ for what each agent printed.\n")
    JOB.update(summary=summary, files=[f for f in files + earlier if not f.startswith("agents/")],
               open_notes=notes_txt, last_step=steps)
    TRK.final(status, summary, files + earlier, bool(notes_txt), steps)
    notify(f"Baton {status}")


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


def write_evidence(ev_f, step, role, provider, ok, added, changed, removed, verdict, ev, t_start, failure=None):
    ev_f.write_text(f"# Evidence for step {step} (role={role}, provider={provider}), measured by the script\n"
                    f"Started: {stamp(t_start)}\nFinished: {stamp()}\n"
                    f"Agent run ok: {ok}\nAdded: {added or 'none'}\nModified: {changed or 'none'}\n"
                    f"Removed: {removed or 'none'}\nVerdict: {verdict}\n"
                    + (f"Failure: {failure.kind}: {failure.detail}\n" if failure else "")
                    + "\n".join(ev) + "\n")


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
    JOB.clear()
    if not (REPO / ".git").exists():
        sys.exit("Run this command from the root of a Git worktree.")
    other = active_run()
    if other:
        sys.exit(f"Another baton run is active in this repository (pid {other.get('pid')}, {other.get('state')}, "
                 f"goal: {clip(other.get('goal', ''), 60)}).\nWatch it: baton watch · steer it: baton note \"...\" "
                 f"· stop it with Ctrl+C in its terminal. If that process is not baton, delete agents/STATUS.json.")
    HANDOFF.mkdir(parents=True, exist_ok=True)
    RUN_CFG.clear()
    RUN_CFG.update(cfg)

    cont = "--continue" in flags
    prev = read_job()
    job_goal, first_note, answered = goal, None, None
    if cont and LEDGER.exists():
        m = re.match(r"# Ledger\nGoal: (.*?)\nStarted:", LEDGER.read_text(errors="replace"), flags=re.S)
        if m and m.group(1).strip():  # keep steering by the ORIGINAL goal; the new text is a human instruction
            job_goal = m.group(1).strip()
            question = pending_question()
            if question:
                first_note, answered = f"Answer to your pending question. Q: {question} | A: {goal}", question
                (AG / "ESCALATION.md").unlink(missing_ok=True)
            else:
                first_note = f"Latest human instruction: {goal}"
        ledger(f"\n## Continued {time.ctime()} - instruction: {goal}")
        step = max([int(m.group(1)) for f in HANDOFF.iterdir() if (m := re.match(r"(\d+)-", f.name))] or [0])
        job = prev if prev and prev.get("goal") == job_goal else {"id": new_job_id(), "goal": job_goal,
                                                                   "created": time.time(), "runs": []}
    else:
        if cont:
            print("baton: there is no earlier job to continue; starting a new job with your text as its goal.")
        where = archive_job(prev)
        if where is not None:
            state = (prev or {}).get("state", "unknown")
            print(f"baton: previous job ({state}) archived to {rel_or_str(where)}/  (list jobs: baton history)")
        LEDGER.write_text(f"# Ledger\nGoal: {goal}\nStarted: {time.ctime()}\n")
        step = 0
        job = {"id": new_job_id(), "goal": goal, "created": time.time(), "runs": []}
    job.setdefault("runs", []).append({"kind": "continue" if cont else "run", "started": time.time(),
                                       "instruction": goal if cont else ""})
    job.update(state="running", last_step=step)
    JOB.update(job)
    write_job(JOB)
    if answered:
        remember_decision(answered, goal)

    initial, t0 = snapshot(), time.time()
    start_index = index_state()
    notes, sys_note, fails, seen = ([first_note] if first_note else []), "", 0, collections.Counter()
    done_rejections = 0
    if cont:
        st, last_review = reconstruct_state()
    else:
        st, last_review = {"change": 0, "review": 0, "verdict": None}, ""
    summary = ""
    TRK.start(job_goal, cfg, st, mode, job_id=JOB["id"], instruction=goal if job_goal != goal else "",
              fresh=not cont)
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
        for item in take_inbox():
            text = item["text"].strip()
            notes.append(f"Human note ({clock(item.get('at'))}): {text}")
            ledger(f"\nHUMAN NOTE ({stamp(item.get('at'))}): {text}")
            TRK.note(text)
        step += 1
        JOB["last_step"] = step
        try:
            d = decide(cfg, step, job_goal, notes, sys_note, extra_check=redundant_review)
        except AgentUnavailable as e:
            pause_job(cfg, job_goal, initial, step, e.failure, [], last_review)
        except DecisionError as e:
            message = str(e)
            ledger(f"\nDIRECTOR STOP ({stamp()}): {message}")
            if e.failure:
                TRK.failure_box(e.failure, (), "STOPPED")
            finish(cfg, job_goal, initial, message, "stopped", step, last_review)
            sys.exit(5)
        sys_note = ""
        ledger(f"\n## Step {step} · {stamp()}: director -> {d['next']} (risk {d['risk']}, actions {d['actions']})\n"
               f"{d.get('reason', '')}")
        selected_provider = providers.provider_for(cfg, d["next"]) if d["next"] in {"implementer", "reviewer"} else None
        TRK.decision(step, d, selected_provider)
        facts = memmod.sanitize_facts(d.get("memory")) if cfg.get("memory", True) else []
        learned = []
        for fact in facts:
            try:
                if memmod.add(memory_file(), "Learned facts", f"{fact}  _(job {JOB['id']}, step {step})_"):
                    learned.append(fact)
            except OSError:
                break
        if learned:
            ledger("MEMORY: " + " | ".join(learned))
            TRK.remembered(learned)

        if d["next"] == "human":
            q = d.get("human_question") or "The Director requested a human decision"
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
                                  "The director keeps repeating one task. What should change?", job_goal))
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
        mem0 = memory_bytes()
        team_memory = (memmod.prompt_text(memory_file(), min(cfg["memory_max_chars"], 3000), history=False)
                       if cfg["memory"] else "")
        context = (f"Overall job goal (context only; do ONLY your task): {clip(job_goal, 600)}\n"
                   + (f"PROJECT MEMORY (conventions and decisions; may be stale):\n{team_memory}\nEND OF PROJECT MEMORY\n"
                      if team_memory else ""))
        if role == "implementer":
            prompt = (f"{RULES}\n{role_instructions('implementer')}\n{context}You are the Implementer running on provider "
                      f"{provider}. Read agents/PROTOCOL.md and {rel(task_f)}. Do exactly that task and nothing else. "
                      f"When finished, write a report to {rel(res_f)} with sections: Summary, Files changed, "
                      f"Tests run and exact output, What I did NOT do, Risks.")
        else:
            prompt = (f"{RULES}\n{role_instructions('reviewer')}\n{context}You are the Reviewer running on provider "
                      f"{provider}. DO NOT edit any files. Read agents/PROTOCOL.md and {rel(task_f)}, then inspect "
                      f"git status, git diff and the files involved, and the latest files in agents/handoff/. "
                      f"Report findings by severity (blocker/major/minor) with file paths and evidence. "
                      f"Your final line must be exactly VERDICT: PASS, VERDICT: FAIL or VERDICT: BLOCKED.")
        cmd = providers.build_command(cfg, role, prompt, res_f, REPO)
        check_denied = role == "reviewer" and provider == "antigravity"
        transcript = transcripts_dir() / f"{tag}-{role}-{provider}.log"

        def unchanged():
            return (head_state() == head0 and index_state() == index0
                    and snapshot({rel(res_f)}) == before and memory_bytes() == mem0)

        t_step, err_msg, failure = time.time(), None, None
        try:
            out, ok = call(cfg, f"{provider} ({role})", cmd, res_f, check_denied, role=role, provider=provider,
                           transcript=transcript, retry_guard=unchanged), True
        except AgentTimeout as e:
            failure = e.failure
            added, changed, removed = diff_snap(before, snapshot({rel(res_f)}))
            write_evidence(ev_f, step, role, provider, False, added, changed, removed, None,
                           ["Agent TIMED OUT; changes above were left in place for inspection."], t_step, failure)
            notify("Baton HARD STOP: agent timed out")
            ledger(f"HARD STOP ({stamp()}): {e}")
            TRK.failure_box(failure, added + changed + removed, "HARD STOP")
            sys.exit(2)
        except AgentError as e:  # includes AgentUnavailable; measured below before pausing
            out, ok, failure = str(e), False, e.failure
            err_msg = (f"{failure.title}: {failure.detail}" if failure else str(e)).replace("\n", " ")

        if head_state() != head0:
            notify("Baton HARD STOP: commit/branch changed")
            TRK.out(TRK.c("1;31", f"{TRK.ic['fail']} HARD STOP: HEAD or branch changed during the step. Backups: agents/backups/autopilot/"), "always")
            ledger("HARD STOP: HEAD or branch changed during the step.")
            sys.exit(2)
        if index_state() != index0:
            notify("Baton HARD STOP: Git index changed")
            TRK.out(TRK.c("1;31", f"{TRK.ic['fail']} HARD STOP: Git index changed during the agent run (nothing was restored automatically)."), "always")
            ledger("HARD STOP: Git index changed during the agent run; manual inspection required.")
            sys.exit(2)
        restore_memory(mem0, role)

        added, changed, removed = diff_snap(before, snapshot({rel(res_f)}))
        touched, ev, warns = added + changed + removed, [], []
        blocking = failure is not None and failure.blocking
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
            if len(touched) > cfg["max_files_per_step"] and not blocking:
                notes.append(escalate(cfg, [f"{len(touched)} files changed in one step"],
                                      f"The Implementer changed {len(touched)} files (limit {cfg['max_files_per_step']}). "
                                      f"Keep the changes?", job_goal))
            if touched:
                st["change"] = step
            t_ok, tail = run_tests(cfg) if not blocking else (None, "")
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
        if failure is not None:
            ev.append(f"Agent failure ({failure.kind}): {failure.detail}")
            if failure.kind == "context":
                sys_note += (f"The {role} ran out of model context on that task; split it into smaller, "
                             f"more focused tasks. ")
            elif not blocking:
                sys_note += f"The {role} failed ({failure.title}): {clip(failure.detail, 200)}. "

        write_evidence(ev_f, step, role, provider, ok, added, changed, removed, verdict, ev, t_step, failure)
        ledger(f"- {provider} ({role}) {clock(t_step)}-{clock()}: ok={ok}, changed={touched or 'none'}, verdict={verdict}, "
               f"{'; '.join(e.splitlines()[0] for e in ev)}\n  result: {out[:300].strip()!r}")

        if blocking:
            TRK.step_done(role, time.time() - t_step, ok, touched, verdict, None, warns, provider=provider)
            last_agent[0] = role
            pause_job(cfg, job_goal, initial, step, failure, touched, last_review)
        TRK.step_done(role, time.time() - t_step, ok, touched, verdict, err_msg, warns, provider=provider,
                      hint=failure.hint if failure else None)
        last_agent[0] = role
        for e in ev:
            TRK.verbose("      " + e.splitlines()[0])
        q = human_question(out) if ok else None
        if q:
            notes.append(escalate(cfg, [f"{provider} ({role}) asked for a decision"], q, job_goal))
        fails = 0 if ok else fails + 1
        if fails >= cfg["max_failures_in_row"]:
            problem = f"{failure.headline()}: {failure.detail}" if failure else out[:300]
            notes.append(escalate(cfg, [f"{fails} failed steps in a row"],
                                  f"Last problem: {problem}. How should I proceed?", job_goal))
            fails = 0

    finish(cfg, job_goal, initial, f"step budget ({cfg['max_steps']}) exhausted before completion", "stopped",
           step, last_review)
    sys.exit(4)


def entry():
    """Run main() and record how the process ended in agents/STATUS.json, JOB.json and MEMORY.md."""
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
    finally:
        close_job()


if __name__ == "__main__":
    entry()
