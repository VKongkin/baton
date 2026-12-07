# Agent Protocol

## Roles
- **Director.** Read-only. Selects one bounded task at a time and verifies evidence before completion.
- **Implementer.** Performs only the task in its handoff file and reports exact files/tests/results.
- **Reviewer.** Independently investigates and reviews actual changes/evidence. Must not edit source or project files.

The CLI provider for each role is selected independently in `agents/config.json`; a single provider may serve all three roles. Roles are logical responsibilities, not vendor names. New Director decisions must use `implementer` or `reviewer`. Baton also accepts legacy `junie` and `antigravity` decision values and normalizes them to those roles.

## Global safety rules
- Never reset, clean, stash, amend, stage, commit, push, deploy, or access staging/production.
- Preserve all existing staged, unstaged, and untracked user changes.
- Do not run migration SQL or perform database, storage, CDN, or CV migration operations.
- Do not change branch or HEAD. The runner hard-stops if either changes.
- Do not modify `agents/` control files. Only write the specific handoff result file requested by the runner.
- Do not edit secrets, credentials, environment files, protected paths, or ignored files.
- Do not expand task scope or declare a phase accepted. Supply evidence only.
- If a decision genuinely needs the user, emit exactly `NEEDS_HUMAN: <specific question>` and stop.

## Director decision contract
- Every decision must be one fenced JSON object.
- `implementer`: non-empty `task`; `actions` includes at least one of `edit_code`, `edit_docs`, or `create_files`; risk must not be `high`.
- `reviewer`: non-empty `task`; `actions` must be exactly `["read_only"]`; risk must not be `high`.
- `done`: `task` is `""`; `actions` is `[]`; risk is `low` or `medium`; include non-empty `done_summary`, `completion_kind`, and `deliverables`.
- `completion_kind="investigation"` means the deliverable is a non-empty `agents/handoff/...` result. It does not mean project documentation changed.
- `completion_kind="repository_update"` means at least one declared repository file outside `agents/` was actually changed during this run and exists at completion.
- `human`: `task` is `""`; `actions` is `[]`; include a specific non-empty `human_question`.
- Any decision may include `memory`: at most 3 short, verified, durable facts about this project (commands, architecture, conventions, decisions). Never secrets, never task progress. Baton stores them in `agents/MEMORY.md`.
- Never request commit, push, deploy, database migration, deletion, network, or secrets actions.
- A malformed decision is a director/validator correction loop, not a human escalation. After the configured correction attempts, the runner stops safely with a diagnostic.

## Completion evidence
- A completion decision must name its deliverable paths.
- Every declared deliverable must be a non-empty file inside the repository.
- Completion requires a script-recorded Reviewer `PASS` after the latest Implementer change (or after the investigation when there was no Implementer change).
- Configured tests must pass. If `test_cmd` is null, the final report must not imply that the runner executed tests.
- Handoff-only results must be labeled as handoff evidence, not as project documentation updates.

## Implementer report template
- Summary
- Files changed
- Tests run and exact results
- What I did NOT do
- Risks / concerns
- Questions

## Reviewer review template
- Blockers
- Major issues
- Minor issues
- Evidence (file paths + line references)
- Final line: `VERDICT: PASS`, `VERDICT: FAIL`, or `VERDICT: BLOCKED`

## Evidence discipline
- Distinguish commands actually run from results reported by another agent.
- Do not claim browser, database, deployment, or production verification unless it was actually performed and authorized.
- A passing review does not override unresolved findings; the director must carry them forward or explicitly explain why they remain open.

## Project memory
- `agents/MEMORY.md` holds notes, decisions, learned facts and recent job history. Baton puts it in every prompt.
- It can be stale: verify it against the code before relying on it.
- Do not edit it directly (Baton restores it). The Director proposes new facts through the decision's `memory` field.

## Project-specific rules (edit this section for your repository)
- Add rules that only apply here, for example: which folders are off limits, which modules must not change,
  naming or testing conventions, and anything an agent must never touch.
