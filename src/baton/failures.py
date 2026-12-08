"""Classify agent CLI failures so the user is told what happened and what to do next.

Every agent CLI reports problems differently (exit codes, stderr text, JSON error events).
Baton turns them into a small set of failure kinds with a plain-language title, the most
relevant line from the CLI, a concrete next step and, when the CLI says so, a reset time.
"""
import dataclasses
import datetime
import os
import re
import time
from typing import Optional

TITLES = {
    "usage_limit": "usage limit reached",
    "rate_limit": "rate limited or overloaded",
    "auth": "not signed in",
    "not_installed": "CLI not found",
    "model": "model not available",
    "permission": "a tool permission was denied (headless mode cannot ask)",
    "context": "task too large for the model's context",
    "sandboxed": "blocked by a sandbox (cannot write its own files)",
    "network": "network error",
    "timeout": "timed out",
    "empty": "returned no output",
    "crash": "exited with an error",
}
# Blocking failures pause the job: retrying immediately cannot help and a human must act.
BLOCKING = {"usage_limit", "auth", "not_installed", "model", "permission", "sandboxed"}
# Transient failures may be retried automatically when the worktree is provably untouched.
TRANSIENT = {"rate_limit", "network"}


def _code(n):
    """An HTTP-style status code mentioned next to status/error words (not a stray line number)."""
    return rf"(?:status|code|error|http|api)[^\n]{{0,15}}?\b{n}\b"


# Ordered: the first matching kind wins (per-minute throttling before plan limits, etc.).
PATTERNS = [
    ("rate_limit", r"rate[ _-]?limit(?:ed)? (?:reached|exceeded|hit)|per[ -]minute\b|requests per (?:second|minute)|"
                   r"tokens per (?:second|minute)"),
    ("usage_limit", r"usage[ _-]?limit|quota (?:has been )?(?:exceeded|exhausted)|insufficient[_ ]quota|"
                    r"exceeded your current quota|credit balance is (?:too )?low|out of credits|"
                    r"hit your (?:usage )?limit|(?:plan|weekly|monthly|daily|session|5-hour) limit|"
                    r"(?<!rate )limit reached|billing (?:hard )?limit|payment required|" + _code(402)),
    ("auth", r"not (?:logged|signed) in|please (?:log|sign) ?in|log ?in required|unauthori[sz]ed|"
             r"invalid (?:api[ _-]?key|x-api-key|token|credentials)|authentication (?:failed|required|error)|"
             r"cannot find authorization|authorization failed|(?:token|session|credentials?) (?:has )?expired|"
             r"oauth token|run [`'\"]?\S+ login|" + _code(401)),
    ("model", r"model[^\n]{0,60}(?:not found|does not exist|not available|not supported|unsupported|unknown)|"
              r"(?:unknown|invalid|unsupported) model|model_not_found|no access to model"),
    ("context", r"context (?:length|window)|maximum context|prompt is too long|too many (?:input )?tokens|"
                r"context_length_exceeded|input is too long"),
    ("permission", r"cannot prompt|requires approval|permission (?:request )?denied by (?:policy|user)|"
                   r"approval required|not allowed in (?:non-interactive|headless)"),
    # The CLI could not write its own state (e.g. ~/.codex) because Baton itself runs inside a sandbox.
    # Only lines about the CLI's own setup count: an agent's tool output such as
    # "touch: cannot touch 'x': Operation not permitted" must not pause the job.
    ("sandboxed", r"^(?=.*(?:initiali[sz]e|app-server|aliases|database|keychain|\.codex|\.claude|\.gemini|\.junie))"
                  r".*(?:fail(?:ed)? to|could not|cannot|can't|unable to) "
                  r".*(?:operation not permitted|os error 1\b|read-only file system|os error 30\b)|"
                  r"\b(?:EPERM|EROFS)\b[^\n]{0,80}(?:\.codex|\.claude|\.gemini|\.junie|\.config|\.cache|\.local)"),
    ("rate_limit", r"rate[ _-]?limit|too many requests|overloaded|server (?:is )?busy|temporarily unavailable|"
                   r"(?:at|over|insufficient) capacity|resource[_ ]exhausted|please slow down|"
                   + _code(429) + "|" + _code(529) + "|" + _code(503)),
    ("network", r"ENOTFOUND|ECONNREFUSED|ECONNRESET|ETIMEDOUT|EAI_AGAIN|network (?:error|is unreachable)|"
                r"could not resolve host|connection (?:refused|reset|timed out|error)|getaddrinfo|"
                r"stream (?:disconnected|error)|socket hang up|TLS handshake|ssl error"),
]
COMPILED = [(kind, re.compile(rx, re.I)) for kind, rx in PATTERNS]

# Where each CLI keeps its own state; it must be writable for the CLI to start.
STATE_DIRS = {"codex": "~/.codex", "claude": "~/.claude and ~/.claude.json"}


def sandbox_context(env=None):
    """Describe the agent sandbox or agent shell Baton was started from, or "" when none is detected."""
    env = os.environ if env is None else env
    if env.get("CODEX_SANDBOX"):
        return f"Codex's sandbox (CODEX_SANDBOX={env['CODEX_SANDBOX']})"
    if env.get("CLAUDECODE"):
        return "a shell started by Claude Code (CLAUDECODE=1)"
    return ""


LOGIN = {"codex": "codex login", "claude": "claude   (then type /login)", "junie": "junie   (sign in when asked)",
         "antigravity": "agy   (sign in when asked)"}


@dataclasses.dataclass
class Failure:
    kind: str
    role: str
    provider: str
    detail: str = ""
    hint: str = ""
    exit_code: Optional[int] = None
    resets_at: Optional[float] = None      # epoch seconds, when the CLI reported a reset time
    retry_after: Optional[float] = None    # seconds, for transient failures
    transcript: str = ""

    @property
    def title(self):
        return TITLES.get(self.kind, self.kind)

    @property
    def blocking(self):
        return self.kind in BLOCKING

    @property
    def transient(self):
        return self.kind in TRANSIENT

    def headline(self):
        return f"{self.role} ({self.provider}): {self.title}"

    def reset_text(self, now=None):
        if not self.resets_at:
            return ""
        now = now or time.time()
        when = time.localtime(self.resets_at)
        clock = time.strftime("%H:%M" if self.resets_at - now < 20 * 3600 else "%a %H:%M", when)
        left = self.resets_at - now
        if left <= 0:
            return f"{clock} (already passed)"
        return f"{clock} (in {_human(left)})"

    def to_dict(self):
        d = dataclasses.asdict(self)
        d.update(title=self.title, headline=self.headline(), blocking=self.blocking, reset=self.reset_text())
        return d

    def __str__(self):
        text = self.headline()
        return f"{text}: {self.detail}" if self.detail else text


def _human(sec):
    sec = int(max(sec, 0))
    if sec >= 3600:
        return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"
    if sec >= 60:
        return f"{sec // 60}m"
    return f"{sec}s"


UNITS = {"d": 86400, "day": 86400, "days": 86400, "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
         "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
         "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1}
DURATION = re.compile(r"(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b", re.I)


def parse_duration(text):
    total = sum(float(n) * UNITS[u.lower()] for n, u in DURATION.findall(text or ""))
    return total or None


def parse_reset(text, now=None):
    """Best-effort reset time (epoch seconds) from a CLI's limit message, or None."""
    if not text:
        return None
    now = now or time.time()
    m = re.search(r"limit reached\|(\d{10})", text)          # Claude Code: "...usage limit reached|1733580000"
    if m:
        return float(m.group(1))
    m = re.search(r"(?:reset|retry|try again|available)[^\n]{0,30}?"
                  r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)", text, re.I)
    if m:
        try:
            stamp = m.group(1).replace("Z", "+00:00").replace(" ", "T")
            parsed = datetime.datetime.fromisoformat(stamp)
            return parsed.timestamp()
        except ValueError:
            pass
    m = re.search(r"(?:try again|retry|resets?|available again|wait)\s+(?:after|in|for)\s+"
                  r"((?:\d+(?:\.\d+)?\s*[a-z]+[\s,]*(?:and\s+)?){1,4})", text, re.I)
    if m:
        secs = parse_duration(m.group(1))
        if secs:
            return now + secs
    m = re.search(r"retry[- ]after\W{0,3}(\d+)", text, re.I)
    if m:
        return now + int(m.group(1))
    m = re.search(r"(?:try again|resets?|available again)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?(?![\d:])",
                  text, re.I)
    if m:
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower().replace(".", "")
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if not ampm and not m.group(2):
            return None  # "resets 3" is too ambiguous to act on
        if hour > 23 or minute > 59:
            return None
        base = datetime.datetime.fromtimestamp(now)
        target = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target.timestamp() <= now:
            target += datetime.timedelta(days=1)
        return target.timestamp()
    return None


def relevant_line(text, rx=None):
    """The line that best explains the failure: the matching line, else the last meaningful line."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if rx is not None:
        for ln in reversed(lines):
            if rx.search(ln):
                return ln[:300]
    meaningful = [ln for ln in lines if re.search(r"[A-Za-z]{3}", ln)]
    return (meaningful or lines or [""])[-1][:300]


def detect(*sources):
    """Find the failure kind, scanning each source from its END (errors come last; CLIs such as Codex
    echo the prompt first, which may mention limits). Sources are given in priority order.
    Returns (kind, regex, context) where context is the matching line plus the two lines after it."""
    for text in sources:
        lines = [ln for ln in (text or "").splitlines() if ln.strip()][-300:]
        for i in range(len(lines) - 1, -1, -1):
            for kind, rx in COMPILED:
                if rx.search(lines[i]):
                    return kind, rx, "\n".join(lines[i:i + 3])
    return None, None, ""


def hint_for(kind, role, provider, command="", timeout_min=None, transcript="", resets=""):
    cont = 'baton continue "carry on"'
    if kind == "usage_limit":
        wait = f"Wait until the limit resets at {resets}" if resets else "Wait for the limit to reset"
        return (f"{wait}, then run: {cont}. Or give the {role} role another provider: baton setup "
                f"(or edit roles.{role}.provider in agents/config.json).")
    if kind == "rate_limit":
        return (f"The provider is busy or throttling requests. Baton retries automatically when no files were "
                f"changed; if it keeps happening, wait a few minutes and run: {cont}.")
    if kind == "auth":
        login = LOGIN.get(provider, f"{command or provider}   (sign in when asked)")
        return f"Sign in once in a normal terminal: {login} -- then run: {cont}."
    if kind == "not_installed":
        return (f"Install the {provider} CLI or fix providers.{provider}.command in agents/config.json, "
                f"check with: baton doctor, then run: {cont}.")
    if kind == "model":
        return (f"Check roles.{role}.model in agents/config.json (null uses the CLI's default model), "
                f"then run: {cont}.")
    if kind == "permission":
        extra = (f' For Antigravity set roles.{role}.mode to "auto".' if provider == "antigravity" else "")
        return f"The CLI wanted to ask for permission but runs headless.{extra} Or add an allow rule in that CLI's settings."
    if kind == "sandboxed":
        where = STATE_DIRS.get(provider, "its settings folder in your home directory")
        found = sandbox_context()
        inside = f"inside {found}" if found else "inside a sandbox, for example a shell started by an AI agent"
        return (f"The {provider} CLI may not write its own files ({where}): Baton is running {inside}. "
                f"Run Baton from a normal terminal instead: {cont}. To keep using that shell, allow its "
                f"sandbox to write to {where}.")
    if kind == "context":
        return "Baton tells the Director to split the work into smaller tasks."
    if kind == "network":
        return f"Check your connection, proxy or VPN. Baton retries automatically when it is safe; otherwise run: {cont}."
    if kind == "timeout":
        return (f"The agent ran longer than agent_timeout_min ({timeout_min} min). Inspect `git status`, `git diff` "
                f"and leftover processes, then run: {cont}. Raise agent_timeout_min if the task really needs longer.")
    where = f" Full output: {transcript}." if transcript else ""
    return f"Test the CLI with: baton doctor --probe.{where}"


def classify(role, provider, returncode, stdout="", stderr="", *, ok_output=True, timed_out=False, missing=False,
             reported_error=None, command="", timeout_min=None, transcript="", check_denied=False, now=None):
    """Return a Failure, or None when the run looks successful.

    ok_output: the agent produced usable output. reported_error: an explicit error string from a
    structured stream (e.g. Claude's result event with is_error=true).
    """
    if missing:
        kind, detail = "not_installed", f"cannot execute {command or provider!r}"
        return Failure(kind, role, provider, detail, hint_for(kind, role, provider, command), returncode,
                       transcript=transcript)
    if timed_out:
        kind = "timeout"
        return Failure(kind, role, provider, f"no result after {timeout_min} min",
                       hint_for(kind, role, provider, command, timeout_min), returncode, transcript=transcript)
    stdout, stderr = stdout or "", stderr or ""
    failed = returncode not in (0, None) or reported_error is not None or not ok_output
    sources = [reported_error or "", stderr[-6000:], stdout[-6000:]]
    if not failed:
        # A successful run can still be a disguised failure. Never scan stderr or a long answer here
        # (they contain the agent's real work and, for some CLIs, the echoed prompt): only a denied tool
        # on stderr, or a bare one-to-three line plain-text message that says limit/sign-in.
        if check_denied and "cannot prompt" in stderr:
            sources = [stderr[-6000:]]
        else:
            lines = [ln for ln in stdout.splitlines() if ln.strip()]
            if len(stdout) >= 600 or len(lines) > 3 or "```" in stdout or "{" in stdout:
                return None
            kind, _, _ = detect(stdout)
            if kind not in {"usage_limit", "auth"}:
                return None
            sources = [stdout]
    kind, rx, context = detect(*sources)
    fallback = next((s for s in sources[:2] if s.strip()), sources[-1])
    if kind is None:
        kind = "empty" if returncode in (0, None) and not ok_output else "crash"
    resets = parse_reset(context, now) if kind in {"usage_limit", "rate_limit"} else None
    retry_after = None
    if kind == "rate_limit" and resets:
        retry_after, resets = max(resets - (now or time.time()), 0), None
    detail = relevant_line(context, rx) if rx is not None else relevant_line(fallback)
    failure = Failure(kind, role, provider, detail, "", returncode, resets, retry_after, transcript)
    failure.hint = hint_for(kind, role, provider, command, timeout_min, transcript, failure.reset_text(now))
    return failure
