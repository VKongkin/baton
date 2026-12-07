# Architecture

Baton separates orchestration responsibilities from CLI vendors.

- `autopilot.py`: run lifecycle, jobs (new/continue/archive/notes), handoffs, budgets, repository snapshots/backups, validation, completion evidence, and terminal/status display.
- `providers.py`: translates a role and prompt into an argv list for the selected CLI, and says how to read its live output.
- `stream.py`: runs an agent CLI while streaming its output; parsers turn raw lines (or Claude's stream-json events) into short activity lines; writes per-step transcripts.
- `failures.py`: classifies a failed agent run (usage limit, rate limit, auth, missing CLI, model, permission, context, network, timeout, crash), parses reset times, and writes the user-facing hint.
- `memory.py`: reads and bounds `agents/MEMORY.md` and builds the memory text placed in prompts.
- `cli.py`: user-facing commands and interactive setup.
- `templates/`: starter project protocol, schema-v2 configuration, and role prompt templates.
- `agents/roles/*.md` in a target project: user-customizable role instructions, loaded on each run.

The mandatory roles are `director`, `implementer`, and `reviewer`. The orchestration uses role names (`implementer` and `reviewer`) internally. Legacy Director decisions using `junie` or `antigravity` are normalized at the decision boundary. Evidence files record both the logical role and the selected provider, while older evidence remains readable.

## Execution flow

1. Load layered configuration and validate the three roles.
2. Ask the Director for a structured decision.
3. Validate the decision in Baton, not in the model.
4. Execute a bounded Implementer task or a read-only Reviewer investigation.
5. Compare repository state, enforce Git HEAD/index invariants, restore unauthorized Reviewer/Director file changes, and record evidence.
6. Run configured tests and verify deliverables before accepting completion.

Before each Director decision Baton delivers queued `baton note` instructions. Agent failures are classified in `failures.py`: blocking kinds pause the job (exit 6) after the step's repository checks and evidence are recorded; transient kinds are retried only when a guard proves HEAD, index, files and memory are unchanged; timeouts hard-stop. When the process ends by any path, `close_job()` records the state in `agents/JOB.json` and the job line in `agents/MEMORY.md`.

## Files Baton writes in a target project

| Path | Purpose | Lifetime |
|---|---|---|
| `agents/JOB.json` | current job id, goal, state, runs | archived on the next new job |
| `agents/LEDGER.md`, `agents/handoff/`, `agents/transcripts/`, `agents/FINAL_REPORT.md`, `agents/RUN.log` | per-job history | archived to `agents/archive/<job-id>/` |
| `agents/STATUS.json` / `STATUS.txt` | live status for `baton status/watch/tail` | overwritten |
| `agents/INBOX.jsonl` | queued `baton note` instructions | consumed by the next decision |
| `agents/MEMORY.md` | project memory across jobs | persistent; meant to be committed |

All of these except `MEMORY.md` (and the templates) are added to `.git/info/exclude` and ignored by repository snapshots.

## Adding a provider

Extend `providers.SUPPORTED_PROVIDERS` and implement its command construction in `providers.build_command`. Use argument arrays rather than shell strings, pass model/permission options only when supported by the CLI, and document output/authentication behavior. Add command-construction tests for every supported role/access combination.
