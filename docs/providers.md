# Provider adapter notes

| Provider | Executable | Baton invocation strategy |
|---|---|---|
| Codex | `codex` | `codex exec`, role-specific sandbox, optional model/effort, output file for Director |
| Claude Code | `claude` | `claude -p --output-format stream-json --verbose`, `plan` for read-only roles and `acceptEdits` for Implementer; tool calls are shown live; `providers.claude.stream: false` uses plain text |
| Junie | `junie` | Uses a pseudo-terminal (`script`) to preserve interactive saved-login behavior |
| Antigravity | `agy` | `agy -p`, repository directory, optional mode |
| Custom | User-defined | `shlex` argv parsing; `{prompt}`, `{repo}`, `{output}` placeholders; no shell evaluation |

Every CLI's stdout and stderr are streamed line by line: the latest meaningful line is the "Doing:" activity, and all lines go to `agents/transcripts/`. Failure messages are classified by `failures.py`; when a CLI changes its limit or sign-in wording, add the phrase to `failures.PATTERNS` with a test in `tests/test_failures.py`.

CLI flags change between releases. Run `baton doctor` after installing or upgrading an agent CLI. Baton does not install or authenticate third-party agent CLIs.

A custom provider command should be a single executable plus arguments. Avoid shell pipelines, redirections, command substitutions, and credentials in the command string. For stronger isolation, wrap the command in an OS/container sandbox with an explicit filesystem and network policy.
