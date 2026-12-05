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
pipx install 'git+https://github.com/<OWNER>/<REPOSITORY>.git'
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
baton run "goal"             Start an orchestration run
baton run --dry-run "goal"   Preview providers, commands, models and access modes without running agents
baton continue "instruction" Continue a waiting or existing run
baton status                 Show current status
baton watch                  Live status view
baton log [-f]               Show/follow the run log
```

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
