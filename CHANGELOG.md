# Changelog

## Unreleased

- Recognize an agent CLI that cannot write its own files because Baton runs inside a sandbox (for example `codex exec` failing with "failed to initialize in-process app-server client: Operation not permitted"). The job now pauses with a hint to run Baton from a normal terminal, instead of stopping with a generic crash and a `doctor --probe` suggestion that fails the same way.
- Agent CLIs get an empty standard input instead of Baton's. When stdin is not a terminal, `codex exec` reads it for extra input, so an inherited pipe that stayed open could leave a step waiting until it timed out.
- `baton doctor` warns when it runs inside Codex's sandbox (`CODEX_SANDBOX`).
- A run that stopped on a failure now ends with the label `TROUBLE`, not `SMOOTH`.

## 0.3.0

Failures and limits
- Classify agent failures (usage limit, rate limit, sign-in, missing CLI, model, headless permission, context size, network, timeout, crash) with the CLI's own message, a reset time when reported, and a concrete next step.
- Pause the job (exit code 6, state `paused`) instead of failing when an agent cannot continue; `baton continue "carry on"` resumes it. Optional `wait_on_limit_min` waits for a limit that resets soon.
- Retry rate-limit and network failures automatically (`transient_retries`, `retry_backoff_sec`), only when Git HEAD, the index and all files are provably unchanged.
- Timeouts now record evidence of files changed before the timeout, so a later `continue` still requires a fresh review.
- A missing agent executable no longer crashes with a traceback; Director failures no longer leave unrestored file edits.
- `baton doctor --probe` shows the classified hint.

Visibility
- Stream agent output while it runs: the ticker, `baton status` and `baton watch` show what the agent is doing now and warn when it has been silent for 10+ minutes.
- Per-step timestamped transcripts in `agents/transcripts/`; `baton tail [-f]` follows the current one; `--verbose` streams agent activity into the terminal.
- Claude Code runs with `--output-format stream-json --verbose` so each tool call is visible (`providers.claude.stream: false` restores plain text).
- Wall-clock times on step lines, dates in `agents/RUN.log`, ledger steps and evidence files; a "Next:" hint in status and final output.

Jobs
- Job records (`agents/JOB.json`), `baton history`, and full archiving of a previous job (handoff, transcripts, ledger, report) to `agents/archive/<job-id>/`. Previously the old ledger was overwritten.
- `baton run` asks before archiving an unfinished job (`--new` skips the question); only one run may be active per repository.
- `baton note "..."` steers a running job; `baton continue` pairs an answer with the pending question.
- `RUN.log` is appended on `continue` instead of being overwritten.

Project memory
- `agents/MEMORY.md` is shared with all roles on every step: user notes, Director-learned facts (`memory` field in decisions), human decisions, open reviewer issues, and recent job history. Bounded, user-editable, protected from direct agent edits. `baton memory [add "fact"]`.
- Implementer and Reviewer prompts now include the job goal as context.

Security
- macOS notifications pass agent-provided text as an argument instead of building AppleScript source from it.

## 0.2.2

- Add `baton run --dry-run` to preview all configured role providers, commands, models, access policies, CLI modes, and executable availability without launching agents or initializing project files.
- Keep normal execution behavior unchanged.

## 0.2.1

- Decouple orchestration role identity from CLI provider identity throughout execution.
- Dispatch Implementer and Reviewer through the provider selected for each role.
- Show the selected provider and logical role in run output and evidence records.
- Keep reading legacy Junie/Antigravity handoff evidence and legacy Director decisions.
- Seed newly initialized project configurations from global role/provider preferences.
- Add regression coverage for Antigravity as Implementer and global-config inheritance during `baton init`.

## 0.2.0

- Introduce provider-independent role-based configuration and provider adapters.
