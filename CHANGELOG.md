# Changelog\n\n## 0.2.2\n- Add `baton run --dry-run` to preview all configured role providers, commands, models, access policies, CLI modes, and executable availability without launching agents or initializing project files.\n- Keep normal execution behavior unchanged.\n\n## 0.2.1

- Decouple orchestration role identity from CLI provider identity throughout execution.
- Dispatch Implementer and Reviewer through the provider selected for each role.
- Show the selected provider and logical role in run output and evidence records.
- Keep reading legacy Junie/Antigravity handoff evidence and legacy Director decisions.
- Seed newly initialized project configurations from global role/provider preferences.
- Add regression coverage for Antigravity as Implementer and global-config inheritance during `baton init`.

## 0.2.0

- Introduce provider-independent role-based configuration and provider adapters.
