# Project Context, Boundaries, and Quota Thresholds (Template)

Copy this file to `workflow/PROJECTS.md` (gitignored) to document local project-specific boundaries, build/test commands, hardware safety rules, and stricter provider quota thresholds.

Always read the target working copy's own `AGENTS.md` / `CLAUDE.md` first; authorizations never carry over across repositories, branches, servers, or hardware boards.

## Example Project (`my_project`)

- **Instructions:** `~/projects/my_project/AGENTS.md`
- **Build & tests:** `pytest -q` (plus hardware/stand checks when authorized)
- **Boundaries:** Never push or touch production without explicit owner confirmation.
- **Quota thresholds (optional stricter override):** e.g., 5-hour ≥ 90%, weekly ≥ 70%, monthly ≥ 90% (also configurable per repository via `"quota_stop"` in `.quality-harness.json`).
