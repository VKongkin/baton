"""baton: provider-independent, role-based AI agent orchestration CLI."""
import json
import os
import pathlib
import shutil
import shlex
import subprocess
import sys
import tempfile
import time
from importlib import resources

from . import __version__

HELP = f"""baton {__version__} - configure a Director, Implementer and Reviewer team.

Run it inside any git repository (any subfolder works):
  baton init                      create project files (inherits global role/provider choices; never overwrites)
  baton setup [--global]          configure the three required agent roles interactively
  baton config show|validate      inspect or validate effective configuration
  baton providers list            list built-in provider adapters
  baton run "goal"                start a new job (or: -f goal.txt, or -)
  baton run --dry-run "goal"      preview all role providers/commands without executing
  baton continue "instruction"    keep the ledger and carry on / answer a waiting question
  baton status                    one-shot status (use from a second terminal tab)
  baton watch                     live status, refreshes every 3s, stops when the run ends
  baton log [-f]                  show (or follow) agents/RUN.log
  baton doctor [--probe]          check tools, logins and config (--probe sends one tiny prompt to each agent)
  baton --version

Run options:  --no-wait (save + exit instead of waiting at a question)  --quiet  --verbose
Personal defaults (model names, etc.): ~/.config/baton/config.json. Per project: agents/config.json.
baton never stages or commits anything.
"""

RUN_FLAGS = {"--no-wait", "--quiet", "--verbose", "--dry-run"}
GENERATED = ["agents/handoff/", "agents/backups/", "agents/archive/", "agents/STATUS.json", "agents/STATUS.json.tmp",
             "agents/STATUS.txt", "agents/RUN.log", "agents/LEDGER.md", "agents/FINAL_REPORT.md",
             "agents/ESCALATION.md"]


def die(msg, code=1):
    print(f"baton: {msg}", file=sys.stderr)
    sys.exit(code)


def repo_root():
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return pathlib.Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def require_root():
    root = repo_root()
    if not root:
        die("not inside a git repository (run it from your project folder)")
    os.chdir(root)
    return root


def template(name):
    return resources.files("baton").joinpath("templates", name).read_text(encoding="utf-8")


def add_git_excludes(root):
    """Keep generated run files out of `git status` without touching .gitignore."""
    r = subprocess.run(["git", "rev-parse", "--git-path", "info/exclude"], capture_output=True, text=True, cwd=root)
    if r.returncode != 0:
        return
    path = (root / r.stdout.strip()) if not os.path.isabs(r.stdout.strip()) else pathlib.Path(r.stdout.strip())
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text().splitlines() if path.exists() else []
    missing = [g for g in GENERATED if g not in existing]
    if missing:
        with path.open("a") as f:
            f.write(("\n" if existing and existing[-1] else "") + "# baton generated files\n" + "\n".join(missing) + "\n")


def ensure_init(root, force=False, say=print):
    ag = root / "agents"
    ag.mkdir(exist_ok=True)
    created = []
    targets = [("PROTOCOL.md", ag / "PROTOCOL.md"), ("config.json", ag / "config.json")]
    targets.extend((f"roles/{role}.md", ag / "roles" / f"{role}.md")
                   for role in ("director", "implementer", "reviewer"))
    for name, target in targets:
        if force or not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            if name == "config.json":
                # Seed a new project with global provider/role choices rather than hardcoded vendor defaults.
                from . import autopilot
                effective_global = autopilot.load_cfg(include_project=False)
                project_seed = {
                    "config_version": 2,
                    "roles": effective_global["roles"],
                    "providers": effective_global["providers"],
                }
                content = json.dumps(project_seed, indent=2) + "\n"
            else:
                content = template(name)
            target.write_text(content, encoding="utf-8")
            created.append(f"agents/{name}")
    add_git_excludes(root)
    if created:
        say("baton: created " + ", ".join(created))
    return created


def read_goal(args):
    """Return (goal, flags). Accepts words, -f FILE, or - for stdin."""
    flags, words, goal_file, i = [], [], None, 0
    while i < len(args):
        a = args[i]
        if a in RUN_FLAGS:
            flags.append(a)
        elif a in ("-f", "--file"):
            i += 1
            if i >= len(args):
                die("-f needs a file name")
            goal_file = args[i]
        elif a == "-":
            words.append(sys.stdin.read())
        elif a.startswith("-") and len(a) > 1:
            die(f"unknown option {a!r} (see: baton --help)")
        else:
            words.append(a)
        i += 1
    if goal_file:
        try:
            goal = pathlib.Path(goal_file).expanduser().read_text(encoding="utf-8")
        except OSError as e:
            die(f"cannot read {goal_file}: {e}")
    else:
        goal = " ".join(words)
    goal = goal.strip()
    if not goal:
        die('no goal given. Example: baton run "Add a /health endpoint with a test"')
    return goal, flags


def _display_role_preview(cfg, role, goal, repo, autopilot, providers):
    role_cfg = cfg["roles"][role]
    provider = providers.provider_for(cfg, role)
    access = role_cfg.get("access") or ("read-write" if role == "implementer" else "read-only")
    model = role_cfg.get("model")
    marker = f"[BATON DRY-RUN: {role} prompt omitted]"
    output = repo / "agents" / "handoff" / f"000-{role}-result.md"
    try:
        command = providers.build_command(cfg, role, marker, output, repo)
        # Resolve the provider executable, not wrapper utilities such as `script`.
        configured_command = providers.provider_command(cfg, provider)
        executable = shlex.split(configured_command)[0]
    except (ValueError, TypeError, IndexError) as exc:
        print(f"\n[{role.upper()}]")
        print(f"  Provider:          {provider}")
        print(f"  Configuration:     ERROR — {exc}")
        return None
    executable_path = shutil.which(executable) if executable else None

    if provider == "codex":
        cli_mode = "sandbox=read-only" if access == "read-only" else "sandbox=workspace-write"
        model = model or cfg.get("codex_model")
        if role_cfg.get("effort") or cfg.get("codex_effort"):
            cli_mode += f", reasoning-effort={role_cfg.get('effort') or cfg.get('codex_effort')}"
    elif provider == "claude":
        cli_mode = "--permission-mode plan" if access == "read-only" else "--permission-mode acceptEdits"
    elif provider == "antigravity":
        mode = role_cfg.get("mode") or cfg.get("agy_mode")
        cli_mode = f"--mode {mode}" if mode else "provider mode not explicitly configured"
    elif provider == "junie":
        cli_mode = "no explicit access-mode flag in Baton adapter"
        model = model or cfg.get("junie_model")
    else:
        cli_mode = "custom command; access enforcement depends on the configured CLI"

    safe_command = [part.replace(marker, f"<{role} prompt omitted>") for part in command]
    print(f"\n[{role.upper()}]")
    print(f"  Provider:          {provider}")
    print(f"  Executable:        {executable} ({executable_path or 'NOT FOUND on PATH'})")
    print(f"  Model:             {model or 'CLI default'}")
    print(f"  Configured access: {access}")
    print(f"  CLI mode:          {cli_mode}")
    print(f"  Command:           {shlex.join(safe_command)}")
    if access == "read-only" and provider in {"junie", "custom", "antigravity"}:
        print("  Note:              read-only is configured in Baton; this adapter does not declare a native read-only flag.")
    return executable


def cmd_dry_run(goal, root):
    """Show the resolved three-role execution plan without writing or launching agents."""
    from . import autopilot, providers
    cfg = autopilot.load_cfg()
    print(f"Baton {__version__} — dry-run execution preview")
    print(f"Repository: {root}")
    print(f"Goal:       {goal}")
    print("No agents will be launched. No project files will be created or changed.")
    resolved = {}
    for role in ("director", "implementer", "reviewer"):
        resolved[role] = _display_role_preview(cfg, role, goal, root, autopilot, providers)

    invalid = [role for role, executable in resolved.items() if executable is None]
    missing = []
    for role, executable in resolved.items():
        if executable and not shutil.which(executable):
            provider = providers.provider_for(cfg, role)
            missing.append(f"{role}: {provider} executable {executable!r} not found")
    print("\nPreflight:")
    if invalid:
        print("  ERROR — one or more role configurations could not produce a command:")
        for role in invalid:
            print(f"    - {role}: inspect the configuration error above")
    if missing:
        print("  WARNING — one or more configured executables are unavailable:")
        for item in missing:
            print(f"    - {item}")
        print("  Install the missing CLI or correct its providers.<name>.command setting.")
    if invalid or missing:
        return 1
    print("  All configured provider executables were found on PATH.")
    print("  Authentication was not tested; use `baton doctor --probe` for live probes.")
    return 0


def cmd_run(args, cont=False):
    goal, flags = read_goal(args)
    root = require_root()
    if "--dry-run" in flags:
        return cmd_dry_run(goal, root)
    ensure_init(root)
    from . import autopilot
    sys.argv = ["baton", *(["--continue"] if cont else []),
                *[flag for flag in flags if flag != "--dry-run"], goal]
    autopilot.entry()
    return 0


def cmd_status(watch):
    require_root()
    from . import autopilot
    autopilot.show_status(watch=watch)
    return 0


def cmd_log(args):
    root = require_root()
    log = root / "agents" / "RUN.log"
    if not log.exists():
        die("no agents/RUN.log yet (nothing has run in this repository)")
    lines = log.read_text(errors="replace").splitlines()
    print("\n".join(lines[-30:]))
    if "-f" in args:
        pos = log.stat().st_size
        try:
            while True:
                time.sleep(1)
                size = log.stat().st_size
                if size > pos:
                    with log.open(errors="replace") as f:
                        f.seek(pos)
                        print(f.read(), end="", flush=True)
                    pos = size
        except KeyboardInterrupt:
            pass
    return 0


# ---------------------------------------------------------------- doctor
def tool_info(name):
    path = shutil.which(name)
    if not path:
        return None, None
    try:
        r = subprocess.run([name, "--version"], capture_output=True, text=True, timeout=20)
        text = (r.stdout or r.stderr).strip()
        return path, (text.splitlines()[0] if text else "version unknown")
    except (subprocess.TimeoutExpired, OSError):
        return path, "version unknown"


def cmd_doctor(args):
    root = require_root()
    from . import autopilot
    problems = 0
    mark = {True: "\u2713", False: "\u2717", None: "!"}

    def line(ok, text, hint=""):
        nonlocal problems
        if ok is False:
            problems += 1
        print(f" {mark[ok]} {text}" + (f"\n     -> {hint}" if hint and ok is not True else ""))

    print(f"baton {__version__} doctor - repository: {root}")
    line(sys.version_info >= (3, 9), f"python {sys.version.split()[0]}", "baton needs Python 3.9 or newer")
    line(shutil.which("git") is not None, "git", "install git")
    # Provider availability is based on the providers actually selected for roles.
    try:
        from . import providers
        preliminary = autopilot.load_cfg()
        selected = sorted({providers.provider_for(preliminary, role) for role in ("director", "implementer", "reviewer")})
        for name in selected:
            executable = providers.provider_command(preliminary, name).split()[0]
            path, ver = tool_info(executable)
            line(bool(path), f"{name}: {ver} ({path})" if path else f"{name} not found",
                 f"install and authenticate the {name} CLI, or change its provider in `baton setup`")
        if "junie" in selected:
            line(shutil.which("script") is not None, "script (required for Junie CLI login)",
                 "macOS includes it; on Linux install util-linux")
    except SystemExit:
        selected = []


    cfg = None
    try:
        cfg = autopilot.load_cfg()
        line(True, "config valid (defaults < ~/.config/baton/config.json < agents/config.json)")
    except SystemExit as e:
        line(False, f"config problem: {e}", "fix the JSON file named above")
    line((root / "agents" / "PROTOCOL.md").exists(), "agents/PROTOCOL.md present", "run: baton init")
    if cfg:
        line(None if cfg["test_cmd"] else True, f"test_cmd: {cfg['test_cmd'] or 'not set (tests are not run by baton)'}",
             "set test_cmd in agents/config.json if you want baton to run tests itself")
        n = len(subprocess.run("git ls-files -z -co --exclude-standard", shell=True, capture_output=True,
                               text=True).stdout.split("\0"))
        line(n < 20000, f"{n} files are backed up before each agent step",
             "very large; add build output folders to .gitignore or .git/info/exclude")

    if "--probe" in args and cfg:
        from . import providers
        print("\nProbe: one tiny prompt per configured role (uses a little of each plan's allowance)")
        cfg = dict(cfg, agent_timeout_min=3)
        tmp = pathlib.Path(tempfile.mkdtemp())
        for role in ("director", "implementer", "reviewer"):
            name = providers.provider_for(cfg, role)
            out = tmp / f"{role}.txt"
            try:
                command = providers.build_command(cfg, role, "Reply with the single word PONG", out, root)
                text = autopilot.run_agent(cfg, f"{name} ({role})", command, out,
                                           check_denied=(name == "antigravity" and role == "reviewer"))
                line("PONG" in text.upper(), f"{name} ({role}) answered", f"unexpected reply: {text[:120]!r}")
            except (SystemExit, ValueError) as e:
                line(False, f"{name} ({role}) failed: {str(e)[:160]}", "check installation, command and login")
            except autopilot.AgentError as e:
                line(False, f"{name} ({role}) failed: {str(e)[:160]}", "check the model / CLI login")
        shutil.rmtree(tmp, ignore_errors=True)
    elif "--probe" not in args:
        print("\n(add --probe to send one tiny test prompt to each agent)")
    print("\nAll checks passed." if not problems else f"\n{problems} problem(s) found.")
    return 1 if problems else 0



# --------------------------------------------------------- configuration UX
def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def cmd_setup(args):
    """Interactive role-to-provider wizard. Defaults to project configuration."""
    global_mode = "--global" in args
    root = None if global_mode else require_root()
    from . import autopilot, providers
    path = autopilot.user_config_path() if global_mode else root / "agents" / "config.json"
    cfg = autopilot.load_cfg(include_project=not global_mode)
    print("Baton agent team setup\nConfigure each required role. Reusing one provider is supported.\n")
    choices = list(providers.SUPPORTED_PROVIDERS)
    for role in ("director", "implementer", "reviewer"):
        current = cfg["roles"][role]["provider"]
        print(f"{role.title()} (current: {current})")
        for i, name in enumerate(choices, 1):
            print(f"  {i}. {name}")
        answer = input(f"Select provider [1-{len(choices)}] (Enter keeps {current}): ").strip()
        selected = current
        if answer:
            if answer.isdigit() and 1 <= int(answer) <= len(choices):
                selected = choices[int(answer) - 1]
            elif answer in choices:
                selected = answer
            else:
                die(f"invalid provider selection: {answer}")
        if selected != current:
            cfg["roles"][role]["provider"] = selected
            # Model IDs and provider-specific flags are not portable across CLIs.
            cfg["roles"][role]["model"] = None
            cfg["roles"][role].pop("effort", None)
            cfg["roles"][role].pop("mode", None)
    if any(r["provider"] == "custom" for r in cfg["roles"].values()):
        current = (cfg.get("providers", {}).get("custom", {}) or {}).get("command", "")
        value = input(f"Custom CLI command (supports {{prompt}}, {{repo}}, {{output}}) [{current}]: ").strip()
        if value:
            cfg.setdefault("providers", {}).setdefault("custom", {})["command"] = value
        if not cfg.get("providers", {}).get("custom", {}).get("command"):
            die("custom provider requires a command")
    autopilot.validate_cfg(cfg)
    # Preserve existing local settings without copying all inherited defaults down a layer.
    try:
        saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except json.JSONDecodeError as exc:
        die(f"cannot update invalid configuration {path}: {exc}")
    saved = {k: v for k, v in saved.items() if not k.startswith("_")}
    saved.update({"config_version": 2, "roles": cfg["roles"], "providers": cfg["providers"]})
    _write_json(path, saved)
    print(f"\nSaved configuration: {path}")
    print("Run `baton doctor` to check the selected CLI tools and authentication.")
    return 0


def cmd_config(args):
    require_root()
    from . import autopilot
    if not args or args[0] == "show":
        print(json.dumps(autopilot.load_cfg(), indent=2))
        return 0
    if args[0] == "validate":
        autopilot.load_cfg()
        print("Baton configuration is valid.")
        return 0
    die("usage: baton config show|validate", 2)


def cmd_providers(args):
    from . import providers
    if args and args[0] != "list":
        die("usage: baton providers list", 2)
    print("Built-in provider adapters:")
    for name in providers.SUPPORTED_PROVIDERS:
        print(f"  {name}")
    print("\nCustom providers use an argv-safe command template with {prompt}, {repo}, and {output} placeholders.")
    return 0

def main(argv=None):
    try:  # let `baton ... | head` end quietly instead of printing a traceback
        import signal
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    except (AttributeError, ValueError, ImportError):
        pass
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(HELP)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd in ("--version", "-V", "version"):
        print(f"baton {__version__}")
        return 0
    if cmd == "init":
        root = require_root()
        created = ensure_init(root, force="--force" in rest)
        print("baton: ready. Next: `baton doctor`, then `baton run \"your goal\"`." if created
              else "baton: already initialised (use --force to overwrite the templates).")
        return 0
    if cmd == "run":
        return cmd_run(rest)
    if cmd == "continue":
        return cmd_run(rest, cont=True)
    if cmd == "status":
        return cmd_status(False)
    if cmd == "watch":
        return cmd_status(True)
    if cmd == "log":
        return cmd_log(rest)
    if cmd == "doctor":
        return cmd_doctor(rest)
    if cmd == "setup":
        return cmd_setup(rest)
    if cmd == "config":
        return cmd_config(rest)
    if cmd == "providers":
        return cmd_providers(rest)
    die(f"unknown command {cmd!r}. See: baton --help", 2)


if __name__ == "__main__":
    sys.exit(main())
