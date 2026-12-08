# Baton

Baton is a provider-independent, role-based AI agent orchestration CLI. It coordinates three required roles — **Director**, **Implementer**, and **Reviewer** — while keeping repository safety, evidence collection, and completion validation in the Baton engine.

The default team preserves the original workflow:

| Role | Default provider | Responsibility | Access intent |
|---|---|---|---|
| Director | Codex | Plans work and chooses the next bounded task | Read-only |
| Implementer | Junie (default) | Makes the requested repository changes | Read/write |
| Reviewer | Antigravity (`agy`, default) | Independently investigates and reviews | Read-only |

All roles can use the same provider. Supported built-in providers are Codex, Claude Code, Junie, Antigravity, and a configurable custom CLI command.

## Install for development

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

For a global isolated installation, publish the package to PyPI and install with `pipx install baton-agents`. Until a public release is published, install from a Git repository URL:

```bash
pipx install 'git+https://github.com/VKongkin/baton.git'
```

Baton requires Python 3.9+ and Git. Agent CLIs must be installed and authenticated separately.

## Quick start

```bash
cd your-project
baton init
baton setup                 # choose a provider for each role
baton config validate
baton doctor
baton run --dry-run "Build a REST API"  # preview providers and CLI commands
baton run "Build a REST API"
baton status
baton log -f
```

## Working with jobs

A **job** is one goal worked on by the team, with its own ledger, handoff files and transcripts.

| You want to… | Command |
|---|---|
| Start something new | `baton run "goal"`. If the current job is unfinished, Baton asks whether to continue it or archive it (`--new` skips the question). Nothing is deleted: old jobs move to `agents/archive/<job-id>/`. |
| Answer a question, resume after a pause/limit/stop, or add a follow-up to the same job | `baton continue "instruction"`. The original goal stays; your text becomes an authoritative note. An answer is paired with the pending question. Each continue gets a fresh step/time budget. |
| Steer a job while it runs | `baton note "use PostgreSQL"` from another tab. The Director reads it before its next decision; the running step is not interrupted. |
| See past jobs | `baton history` |

Only one run can be active per repository; a second `baton run` is refused with a pointer to `baton watch` / `baton note`.

## Watching a run

Every terminal line starts with a wall-clock time and the step counter, e.g. `14:03:12 [02/12 3m] ▶ claude / implementer …`. Files use full dates (`agents/RUN.log`, evidence files, ledger steps).

| Question | Where to look |
|---|---|
| What is the agent doing *right now*? | The live ticker under the current step shows the latest thing the agent printed (`Edit src/app.py`, `$ pytest -q`, `thinking: …`). `baton watch` shows it too, with a warning when an agent has been silent for 10+ minutes. |
| Everything the agent printed | `baton tail -f` follows the current agent's timestamped transcript in `agents/transcripts/<step>-<role>-<provider>.log` (kept per step, archived with the job). `--verbose` streams it into the run terminal. |
| Baton's own decisions | `baton log -f` (`agents/RUN.log`) and `agents/LEDGER.md` |

Claude Code runs with `--output-format stream-json`, so each tool call is shown as it happens; other CLIs show their own progress lines. Set `"providers": {"claude": {"stream": false}}` to go back to plain text output.

## When an agent fails or runs out of its limit

Baton classifies every agent failure and says what happened, what the CLI said, whether any files changed, and what to do next:

```text
14:03:12 [02/12 3m] ▶ junie / implementer    add the /health endpoint  risk low
                    ⏸ PAUSED · implementer (junie): usage limit reached
                      CLI said:  You've hit your usage limit. Try again in 45 minutes.
                      Resets:    14:48 (in 44m)
                      Files:     no project files were changed in this step
                      Next:      Wait until the limit resets at 14:48 (in 44m), then run: baton continue "carry on".
                                 Or give the implementer role another provider: baton setup …
```

| Kind | What Baton does |
|---|---|
| Usage/plan limit, not signed in, CLI missing, unknown model, headless permission denied | **Pauses** the job (exit code 6) with the reset time when the CLI reports one. Resume with `baton continue "carry on"`. Set `wait_on_limit_min` (e.g. `60`) to wait for a limit that resets soon instead of pausing. |
| CLI blocked by a sandbox (it cannot write its own files, e.g. `~/.codex`) | **Pauses** the job (exit code 6). This happens when Baton is started from a sandboxed shell, such as one run by an AI agent. Run Baton from a normal terminal, or allow that sandbox to write to the CLI's folder. `baton doctor` warns when it runs inside Codex's sandbox. |
| Rate limit / overloaded / network | **Retries automatically** (`transient_retries`, backoff from `retry_backoff_sec` or the CLI's Retry-After), but only when Git HEAD, the index and every file are provably unchanged. |
| Context too large | Counts as a failed step; the Director is told to split the task. |
| Timeout | Hard stop (exit 2); files changed before the timeout are listed and recorded as evidence so a later `continue` still requires a fresh review. |
| Crash / empty output | Failed step with the most relevant output line and the transcript path; repeated failures escalate to you. |

`baton doctor --probe` uses the same classification, so a login or limit problem is reported with the same hint. Agent CLIs never receive Baton's standard input, so a run started from a script or pipe cannot leave an agent waiting for input.

## Project memory

Agent CLIs keep no memory between calls, and within a job the Director only rebuilds context from the ledger and handoff files. Across jobs, earlier versions remembered nothing. Baton now keeps **`agents/MEMORY.md`**, one plain Markdown file every role receives on every step:

- **Notes** (top): yours. Add conventions and rules by hand or with `baton memory add "API lives in src/api"`.
- **Learned facts**: durable facts the Director proposes in its decision (`"memory": [...]`, at most 3 per decision; secrets are filtered out).
- **Decisions**: your answers to escalations, with the question.
- **Open issues**: reviewer notes that were not fixed.
- **Recent jobs**: one line per job (state, steps, files changed, result).

Sections are size-bounded and the prompt copy is capped by `memory_max_chars` (oldest job history is dropped first). Lines you delete stay deleted. Agents cannot edit the file directly: Baton restores it and warns. Commit it to share project knowledge with your team; set `"memory": false` to turn it off. The Director is told memory may be stale and must be checked against the code.

Use `baton setup --global` to configure personal defaults in `~/.config/baton/config.json`. Project settings live in `agents/config.json` and override global settings. When a new project config is created, it inherits global role/provider choices. Existing files are not overwritten by `baton init` unless `--force` is explicitly supplied.

## Configuration

The three roles are mandatory. Providers may be reused, and each role can specify a model, effort/mode, and access intent. `baton init` also creates `agents/roles/director.md`, `agents/roles/implementer.md`, and `agents/roles/reviewer.md`; edit these files to customize role instructions without changing Baton source code.

```json
{
  "config_version": 2,
  "roles": {
    "director": {"provider": "claude", "model": "sonnet", "access": "read-only"},
    "implementer": {"provider": "codex", "model": "o3", "access": "read-write"},
    "reviewer": {"provider": "claude", "model": "sonnet", "access": "read-only"}
  },
  "providers": {
    "codex": {"command": "codex", "enabled": true},
    "claude": {"command": "claude", "enabled": true}
  }
}
```

Custom CLI example:

```json
{
  "roles": {
    "director": {"provider": "custom", "access": "read-only"},
    "implementer": {"provider": "custom", "access": "read-write"},
    "reviewer": {"provider": "custom", "access": "read-only"}
  },
  "providers": {
    "custom": {
      "command": "my-agent --non-interactive --prompt {prompt} --cwd {repo}",
      "enabled": true
    }
  }
}
```

Custom commands are tokenized without a shell. Supported placeholders are `{prompt}`, `{repo}`, and `{output}`. If `{prompt}` is omitted, Baton appends the prompt as the final argument. Configure the command so it uses non-interactive mode and respects the role's access intent.

### Backward compatibility

Version 1 flat settings (`codex_model`, `codex_effort`, `junie_model`, and `agy_mode`) remain accepted and are mapped to the original Director/Implementer/Reviewer defaults in memory. Baton does not rewrite old configuration files automatically. New `baton init` projects receive schema version 2 and inherit role/provider choices from `~/.config/baton/config.json` when present.

Configuration precedence is:

1. Built-in defaults
2. `~/.config/baton/config.json`
3. `agents/config.json`

### Commands

```text
baton setup [--global]       Interactive role/provider setup
baton config show            Show effective configuration
baton config validate        Validate effective configuration
baton providers list         List built-in adapters
baton doctor [--probe]       Check selected CLIs; --probe invokes each role
baton init [--force]         Initialize project files
baton run [--new] "goal"     Start a new job (asks before archiving an unfinished one)
baton run --dry-run "goal"   Preview providers, commands, models and access modes without running agents
baton continue "instruction" Answer, resume or add a follow-up to the current job
baton note "instruction"     Steer the running job from another terminal
baton history                List the current and archived jobs
baton status                 Show current status, what the agent is doing, and the next step
baton watch                  Live status view
baton tail [-f]              Show/follow what the current agent is printing
baton log [-f]               Show/follow Baton's run log
baton memory [add "fact"]    Show or add to the project memory
```

Exit codes: `0` done · `2` hard stop · `3` waiting for you · `4` budget exhausted · `5` invalid decisions or Director failure · `6` paused (agent unavailable: limit, sign-in, missing CLI) · `130` interrupted.

Failure and memory settings (with defaults): `transient_retries: 2`, `retry_backoff_sec: 30`, `wait_on_limit_min: 0`, `memory: true`, `memory_max_chars: 6000`.

## Safety model

Baton, not the model, validates the Director's decision schema, allowed actions, risk, deliverables, and completion evidence. The Director is checked for repository mutations and such changes are restored; Reviewer changes are also detected and restored. Git HEAD and index changes trigger a hard stop. Baton never stages, commits, pushes, or deploys.

Provider access modes are adapter-specific. Codex and Claude receive explicit read-only/read-write modes where supported. Some CLIs and arbitrary custom commands do not expose a reliable OS-level read-only sandbox; prompts and post-run repository checks are defense-in-depth, not a security boundary. Use trusted CLI binaries and OS/container sandboxing for untrusted agents. Ignored files and external side effects cannot be fully controlled by repository snapshot checks.

Never put API keys, passwords, or tokens in project configuration. Use each CLI's own login flow or a secure environment/credential store.

## Development and tests

```bash
python -m unittest discover -s tests -v
python -m compileall -q src
```

See `docs/architecture.md` and `docs/providers.md` for extension guidance.

## Publishing checklist

Before creating a public release, choose and verify the repository license, replace the GitHub URL placeholders above, register the `baton-agents` project on PyPI, configure PyPI Trusted Publishing for this repository's `pypi` environment and `publish.yml` workflow, and test a tagged release in a separate test project. The publish workflow runs only after a GitHub Release is published; this source archive has not been pushed to GitHub or published to PyPI.
