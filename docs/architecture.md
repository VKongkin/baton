# Architecture

Baton separates orchestration responsibilities from CLI vendors.

- `autopilot.py`: run lifecycle, handoffs, budgets, repository snapshots/backups, validation, and completion evidence.
- `providers.py`: translates a role and prompt into an argv list for the selected CLI.
- `cli.py`: user-facing commands and interactive setup.
- `templates/`: starter project protocol, schema-v2 configuration, and role prompt templates.
- `agents/roles/*.md` in a target project: user-customizable role instructions, loaded on each run.

The mandatory roles are `director`, `implementer`, and `reviewer`. Existing workflow decision values (`junie` and `antigravity`) remain internal compatibility labels for Implementer and Reviewer so prior ledger/evidence parsing remains valid. The provider assigned to each role is independent of those labels.

## Execution flow

1. Load layered configuration and validate the three roles.
2. Ask the Director for a structured decision.
3. Validate the decision in Baton, not in the model.
4. Execute a bounded Implementer task or a read-only Reviewer investigation.
5. Compare repository state, enforce Git HEAD/index invariants, restore unauthorized Reviewer/Director file changes, and record evidence.
6. Run configured tests and verify deliverables before accepting completion.

## Adding a provider

Extend `providers.SUPPORTED_PROVIDERS` and implement its command construction in `providers.build_command`. Use argument arrays rather than shell strings, pass model/permission options only when supported by the CLI, and document output/authentication behavior. Add command-construction tests for every supported role/access combination.
