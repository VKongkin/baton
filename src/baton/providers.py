"""Provider adapters for external coding-agent CLIs.

Adapters deliberately build argv arrays (never shell strings) so prompts and paths
are passed safely. Baton remains responsible for role policy and repository guards.
"""
from __future__ import annotations

import shlex
from pathlib import Path

SUPPORTED_PROVIDERS = ("codex", "claude", "junie", "antigravity", "custom")
DEFAULT_PROVIDER_COMMANDS = {
    "codex": "codex",
    "claude": "claude",
    "junie": "junie",
    "antigravity": "agy",
}


def provider_for(cfg, role):
    roles = cfg.get("roles") or {}
    value = roles.get(role) or {}
    return value.get("provider") or {"director": "codex", "implementer": "junie", "reviewer": "antigravity"}[role]


def provider_command(cfg, provider):
    spec = (cfg.get("providers") or {}).get(provider) or {}
    return spec.get("command") or DEFAULT_PROVIDER_COMMANDS.get(provider, provider)


def provider_label(cfg, role):
    return provider_for(cfg, role)


def streams_json(cfg, provider):
    """Claude Code can emit structured progress events; disable with providers.claude.stream=false."""
    spec = (cfg.get("providers") or {}).get(provider) or {}
    return provider == "claude" and spec.get("stream", True) is not False


def output_format(cfg, role):
    """How Baton should read this role's live output: 'claude-stream-json' or plain 'text'."""
    return "claude-stream-json" if streams_json(cfg, provider_for(cfg, role)) else "text"


def build_command(cfg, role, prompt, out_file=None, repo=None):
    """Build a CLI invocation for a role. `role` is director/implementer/reviewer."""
    provider = provider_for(cfg, role)
    role_cfg = (cfg.get("roles") or {}).get(role) or {}
    provider_cfg = (cfg.get("providers") or {}).get(provider) or {}
    command = provider_command(cfg, provider)
    model = role_cfg.get("model")
    effort = role_cfg.get("effort") or cfg.get("codex_effort", "medium")
    mode = role_cfg.get("mode") or (cfg.get("agy_mode") if provider == "antigravity" else None)
    repo = str(repo or Path.cwd())
    access = role_cfg.get("access") or ("read-only" if role in ("director", "reviewer") else "read-write")

    if provider == "codex":
        sandbox = "read-only" if access == "read-only" else "workspace-write"
        args = [command, "exec", "-C", repo, "-s", sandbox]
        if model:
            args += ["-m", str(model)]
        args += ["-c", 'approval_policy="never"', "-c", f'model_reasoning_effort="{effort}"']
        if out_file is not None:
            args += ["-o", str(out_file)]
        return args + [prompt]
    if provider == "claude":
        permission = "plan" if access == "read-only" else "acceptEdits"
        # stream-json shows each tool call while the agent works; it requires --verbose in print mode.
        fmt = ["--output-format", "stream-json", "--verbose"] if streams_json(cfg, provider) else ["--output-format", "text"]
        args = [command, "-p", prompt, *fmt, "--permission-mode", permission]
        if model:
            args += ["--model", str(model)]
        return args
    if provider == "junie":
        args = ["script", "-q", "/dev/null", command]
        if model:
            args += ["--model", str(model)]
        return args + [prompt]
    if provider == "antigravity":
        args = [command, "-p", prompt, "--add-dir", repo]
        if mode:
            args += ["--mode", str(mode)]
        return args
    if provider == "custom":
        template = provider_cfg.get("command")
        if not isinstance(template, str) or not template.strip():
            raise ValueError("custom provider requires providers.<name>.command")
        args = shlex.split(template)
        replacements = {"{prompt}": prompt, "{repo}": repo,
                        "{output}": str(out_file) if out_file is not None else ""}
        had_prompt = any("{prompt}" in part for part in args)
        result = []
        for part in args:
            for key, value in replacements.items():
                part = part.replace(key, value)
            if part:
                result.append(part)
        if not had_prompt:
            result.append(prompt)
        return result
    raise ValueError(f"Unsupported provider {provider!r}; supported: {', '.join(SUPPORTED_PROVIDERS)}")
