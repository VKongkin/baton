"""Run an agent CLI while streaming its output, so users can see what it is doing right now.

`run_streaming` replaces a blocking `subprocess.run(capture_output=True)`: it keeps the full
stdout/stderr for the final result and failure classification, and hands every output line to
a callback as it arrives. Parsers turn raw lines into short, human-readable activity lines
("Edit src/app.py", "$ pytest -q", "thinking: ...") for the terminal, `baton watch` and the
per-step transcript under agents/transcripts/.
"""
import dataclasses
import json
import os
import re
import subprocess
import threading
import time

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Z0-9]|\x1b[=>]")
NOISE = re.compile(r"^[\s\W_]*$")                       # spinners, box drawing, separators only
CODEX_STAMP = re.compile(r"^\[\d{4}-\d{2}-\d{2}T[\d:.]+Z?\]\s*")
SPLIT = re.compile(rb"\r\n|\r|\n")


@dataclasses.dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    seconds: float = 0.0


def clean(line):
    return " ".join(ANSI.sub("", line).split())


def clip(text, n):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


class TextParser:
    """Plain CLI output: every meaningful, non-repeated line is an activity line."""
    name = "text"

    def __init__(self):
        self.last = None
        self.is_error, self.error_text = False, None

    def feed(self, stream, line):
        text = CODEX_STAMP.sub("", clean(line))
        if not text or NOISE.match(text) or text == self.last:
            return None
        self.last = text
        return text

    def final(self, stdout):
        return stdout


class ClaudeStreamParser(TextParser):
    """Claude Code `--output-format stream-json --verbose`: JSON events, one per line."""
    name = "claude-stream-json"

    def __init__(self, repo=None):
        super().__init__()
        self.repo = str(repo or "")
        self.result, self.texts = None, []

    def short_path(self, path):
        path = str(path or "")
        if self.repo and path.startswith(self.repo.rstrip("/") + "/"):
            return path[len(self.repo.rstrip("/")) + 1:]
        return path

    def tool(self, name, inp):
        inp = inp if isinstance(inp, dict) else {}
        path = inp.get("file_path") or inp.get("notebook_path") or inp.get("path")
        if name in ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit") and path:
            return f"{name} {self.short_path(path)}"
        if name == "Bash":
            return f"$ {clip(inp.get('command', ''), 100)}"
        if name == "Grep":
            where = self.short_path(inp.get("path", ""))
            return f"Grep {inp.get('pattern', '')!r}" + (f" in {where}" if where else "")
        if name == "Glob":
            return f"Glob {inp.get('pattern', '')}"
        if name in ("WebFetch", "WebSearch"):
            return f"{name} {inp.get('url') or inp.get('query') or ''}".strip()
        if name in ("Task", "Agent"):
            return f"{name}: {inp.get('description') or clip(inp.get('prompt', ''), 60)}"
        if name == "TodoWrite":
            return "updating its todo list"
        return f"{name} {clip(json.dumps(inp, ensure_ascii=False), 60)}" if inp else name

    def feed(self, stream, line):
        if stream != "stdout":
            return super().feed(stream, line)
        try:
            event = json.loads(line)
        except ValueError:
            return super().feed(stream, line)
        if not isinstance(event, dict):
            return None
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            return f"session started (model {event.get('model') or 'default'})"
        if kind == "assistant":
            out = []
            for block in (event.get("message") or {}).get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text", "").strip():
                    self.texts.append(block["text"])
                    out.append("says: " + clip(block["text"], 160))
                elif block.get("type") == "thinking" and block.get("thinking", "").strip():
                    out.append("thinking: " + clip(block["thinking"], 160))
                elif block.get("type") == "tool_use":
                    out.append(self.tool(block.get("name", "tool"), block.get("input")))
            return "\n".join(out) or None
        if kind == "user":
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
                    content = block.get("content")
                    if isinstance(content, list):
                        content = " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
                    return "tool error: " + clip(content or "", 160)
            return None
        if kind == "result":
            self.result = event.get("result")
            subtype = event.get("subtype") or "success"
            if event.get("is_error") or subtype != "success":
                self.is_error = True
                self.error_text = str(self.result or subtype)
            cost = event.get("total_cost_usd")
            extra = f", {event.get('num_turns')} turns" if event.get("num_turns") else ""
            extra += f", ${cost:.2f}" if isinstance(cost, (int, float)) else ""
            return f"finished: {subtype}{extra}"
        return None

    def final(self, stdout):
        if isinstance(self.result, str) and self.result.strip():
            return self.result
        if self.texts:
            return "\n\n".join(self.texts)
        return "" if self.result is not None or stdout.lstrip().startswith("{") else stdout


def make_parser(fmt, repo=None):
    return ClaudeStreamParser(repo) if fmt == "claude-stream-json" else TextParser()


class Transcript:
    """Timestamped, human-readable record of one agent run (size-capped)."""

    def __init__(self, path, header="", max_bytes=5_000_000):
        self.path, self.max_bytes, self.size, self.lock, self.f = path, max_bytes, 0, threading.Lock(), None
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.f = path.open("a", encoding="utf-8")
            if header:
                self.write(f"===== {header} =====")
        except OSError:
            self.f = None

    def write(self, line):
        if not self.f:
            return
        with self.lock:
            if self.size > self.max_bytes:
                return
            text = f"{time.strftime('%H:%M:%S')} {line}\n"
            self.size += len(text)
            if self.size > self.max_bytes:
                text = f"{time.strftime('%H:%M:%S')} [transcript truncated at {self.max_bytes // 1_000_000} MB]\n"
            try:
                self.f.write(text)
                self.f.flush()
            except OSError:
                pass

    def close(self):
        if self.f:
            try:
                self.f.close()
            except OSError:
                pass
            self.f = None


def _pump(pipe, name, chunks, on_line):
    buf = b""
    read = getattr(pipe, "read1", pipe.read)
    while True:
        try:
            chunk = read(65536)
        except (OSError, ValueError):
            break
        if not chunk:
            break
        chunks.append(chunk)
        buf += chunk
        parts = SPLIT.split(buf)
        buf = parts.pop()
        for part in parts:
            if part.strip() and on_line:
                try:
                    on_line(name, part.decode("utf-8", "replace"))
                except Exception:  # a display problem must never break the agent run
                    pass
        if len(buf) > 65536:  # a huge line without newline: emit what we have
            if on_line:
                try:
                    on_line(name, buf.decode("utf-8", "replace"))
                except Exception:
                    pass
            buf = b""
    if buf.strip() and on_line:
        try:
            on_line(name, buf.decode("utf-8", "replace"))
        except Exception:
            pass


def run_streaming(cmd, cwd, timeout=None, on_line=None):
    """Run argv `cmd`, calling on_line(stream_name, line) for each output line as it arrives.

    Raises FileNotFoundError/PermissionError when the executable cannot be started.
    On timeout the process is killed and Result.timed_out is True. Ctrl+C kills the child too.
    """
    t0 = time.time()
    # Agents run headless: never hand them Baton's stdin. An inherited pipe that stays open makes
    # `codex exec` wait for "additional input" until the step times out; a terminal lets them steal keys.
    proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = [], []
    threads = [threading.Thread(target=_pump, args=(proc.stdout, "stdout", out, on_line), daemon=True),
               threading.Thread(target=_pump, args=(proc.stderr, "stderr", err, on_line), daemon=True)]
    for t in threads:
        t.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        proc.wait()
    except KeyboardInterrupt:
        _stop(proc)
        raise
    # A background process started by the agent may keep the pipes open; do not wait forever.
    for t, pipe in zip(threads, (proc.stdout, proc.stderr)):
        t.join(timeout=5)
        if not t.is_alive():  # never close a pipe another thread is still reading
            try:
                pipe.close()
            except OSError:
                pass
    decode = lambda parts: b"".join(parts).decode("utf-8", "replace")  # noqa: E731
    return Result(proc.returncode, decode(out), decode(err), timed_out, time.time() - t0)


def _stop(proc):
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
            proc.wait(timeout=3)
        except (subprocess.TimeoutExpired, OSError):
            pass
