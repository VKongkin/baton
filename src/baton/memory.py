"""Project memory that survives between jobs and between providers: agents/MEMORY.md.

Every agent CLI call starts with no memory of earlier calls. Inside one job the Director
reconstructs context from the ledger and handoff files; across jobs nothing carried over.
MEMORY.md fixes that with one plain Markdown file that people can read, edit and commit:

* "Notes" (top of the file) belong to the user. Baton only appends to it via `baton memory add`.
* Below the managed marker Baton keeps four bounded sections: facts the Director learned,
  human decisions (answers to escalations), open issues (unfixed reviewer notes) and a short
  history of recent jobs. Lines a user deletes stay deleted: the file is the source of truth.

The memory is given to the Director in full (size-capped) and to the Implementer and Reviewer
without the job history, on every step.
"""
import collections
import os
import re
import time

MARKER = "<!-- baton:managed"
SECTIONS = ("Learned facts", "Decisions", "Open issues", "Recent jobs")
LIMITS = {"Learned facts": 40, "Decisions": 30, "Open issues": 15, "Recent jobs": 20}
TRIM_ORDER = ("Recent jobs", "Open issues", "Decisions", "Learned facts")  # dropped first when over budget
INTRO = ("Baton gives this file to every agent on every step, so project knowledge survives between jobs\n"
         "and between providers. Edit \"Notes\" freely; commit this file to share it with your team.")
TEMPLATE = f"""# Project memory

{INTRO}

## Notes
<!-- Yours: architecture, commands, conventions, things agents must know. Baton never rewrites this part. -->

{MARKER} - Baton maintains the sections below. Delete wrong lines freely; deletions are kept. -->
""" + "".join(f"\n## {name}\n" for name in SECTIONS)

SECRET = re.compile(r"(?:sk|pk|rk|ghp|gho|xox[abp]|AKIA)[-_][A-Za-z0-9]{8,}|-----BEGIN|"
                    r"(?:api[_-]?key|secret|password|passwd|token)\s*[:=]\s*\S{6,}", re.I)
COMMENT = re.compile(r"<!--.*?-->", re.S)


class Memory:
    def __init__(self, user, sections):
        self.user, self.sections = user, sections

    def bullets(self, name):
        return [ln for ln in self.sections.get(name, []) if ln.startswith("- ")]


def load(path):
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = TEMPLATE
    head, sep, tail = text.partition(MARKER)
    sections = collections.OrderedDict((name, []) for name in SECTIONS)
    if not sep:
        return Memory(text.rstrip() + "\n", sections)
    current = None
    for line in tail.splitlines()[1:]:  # first line is the rest of the marker comment
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            current = m.group(1)
            sections.setdefault(current, [])
            continue
        if current and line.strip():
            sections[current].append(line.rstrip())
    return Memory(head.rstrip() + "\n", sections)


def render(mem):
    parts = [mem.user.rstrip(), "", f"{MARKER} - Baton maintains the sections below. "
                                     "Delete wrong lines freely; deletions are kept. -->"]
    for name, lines in mem.sections.items():
        parts += ["", f"## {name}", *lines]
    return "\n".join(parts).rstrip() + "\n"


def save(path, mem):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(render(mem), encoding="utf-8")
    os.replace(tmp, path)


def ensure(path):
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(TEMPLATE, encoding="utf-8")


def _norm(text):
    return " ".join(re.sub(r"_\(.*?\)_", "", text).lower().split())


def add(path, section, entry, key=None):
    """Append (or, with key, replace the bullet containing key). Returns True when the file changed."""
    entry = " ".join(str(entry).split())
    if not entry:
        return False
    ensure(path)
    mem = load(path)
    lines = mem.sections.setdefault(section, [])
    line = f"- {entry}"
    if key:
        for i, existing in enumerate(lines):
            if key in existing:
                if existing == line:
                    return False
                lines[i] = line
                save(path, mem)
                return True
    elif any(_norm(existing[2:]) == _norm(entry) for existing in lines if existing.startswith("- ")):
        return False
    lines.append(line)
    limit = LIMITS.get(section)
    positions = [i for i, ln in enumerate(lines) if ln.startswith("- ")]
    if limit and len(positions) > limit:
        drop = set(positions[:len(positions) - limit])  # oldest bullets go first
        lines[:] = [ln for i, ln in enumerate(lines) if i not in drop]
    save(path, mem)
    return True


def add_note(path, text):
    """Append a bullet to the user's Notes section (used by `baton memory add`)."""
    text = " ".join(str(text).split())
    if not text:
        return False
    ensure(path)
    mem = load(path)
    mem.user = mem.user.rstrip() + f"\n- {text}\n"
    save(path, mem)
    return True


def sanitize_facts(items, max_items=3, max_len=300):
    """Keep only short, plain, non-secret strings proposed by an agent."""
    if not isinstance(items, list):
        return []
    facts = []
    for item in items:
        if not isinstance(item, str):
            continue
        text = " ".join(item.split())
        if not text or SECRET.search(text):
            continue
        facts.append(text[:max_len])
        if len(facts) >= max_items:
            break
    return facts


def notes_text(mem):
    text = COMMENT.sub("", mem.user)
    text = text.replace(INTRO, "")
    text = re.sub(r"^#\s+Project memory\s*$", "", text, flags=re.M)
    lines = [ln.rstrip() for ln in text.splitlines()]
    body = "\n".join(lines).strip()
    return "" if re.fullmatch(r"(?:##\s*Notes\s*)?", body) else body


def prompt_text(path, max_chars=6000, history=True):
    """Memory for an agent prompt, newest-first trimming of low-priority sections to fit max_chars."""
    if not path.exists():
        return ""
    mem = load(path)
    keep = {name: mem.bullets(name) for name in mem.sections if history or name != "Recent jobs"}

    def build():
        out = []
        notes = notes_text(mem)
        if notes:
            out.append(notes)
        for name, bullets in keep.items():
            if bullets:
                out.append(f"## {name}\n" + "\n".join(bullets))
        return "\n\n".join(out).strip()

    text = build()
    while len(text) > max_chars:
        victim = next((n for n in TRIM_ORDER if keep.get(n)), None)
        if victim is None:
            return text[:max_chars - 20].rstrip() + "\n(memory truncated)"
        keep[victim].pop(0)
        text = build()
    return text


def stamp(ts=None):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts or time.time()))
