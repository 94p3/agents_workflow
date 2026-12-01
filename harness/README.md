# Quality Harness

Vendor-neutral verification and independent-review gate for Git repositories across all authorized coding agents (Antigravity, Codex CLI, Claude, Kimi Code, etc.).

The harness proves that agreed automated checks and independent full-`--repo` reviews passed on the exact final Git `worktree` snapshot. It detects post-test edits, index changes, untracked files, submodule drift, deleted/modified manifests, and new task revisions. When manual criteria are declared, it requires structured snapshot-bound acceptance evidence.

Requirements on Linux: Python 3.9+ and system Git (`/usr/bin/git`).

## Architecture

- Canonical entry point: `~/.agents/harness/harness.py` (thin CLI & public facade).
- Modular implementation: `~/.agents/harness/qh/` (`constants.py`, `git_state.py`, `session_store.py`, `tier_parser.py`, `shell_lex.py`, `shell_paths.py`, `shell_guard.py`, `_verify_guardian.py`, `verification.py`, `watch.py`, `stop_gate.py`, `hooks.py`).
- Repository bootstrapper: `~/.agents/harness/init_repo.py` (symlinked as `harness-init`).
- Strict unittest helper: `~/.agents/harness/required_unittest.py` (rejects skipped tests, expected failures, and empty test collections).
- Private state root: `~/.local/state/quality-harness-pilot` (or external `XDG_STATE_HOME` outside any target Git repo), storing `0600` session bindings, failure/timeout logs (`logs/`), and lock-synchronized review receipts (`reviews/`).

## Quick Start in a Repository

1. Initialize or edit `.quality-harness.json` in the target Git repository root (`python3 ~/.agents/harness/init_repo.py --repo <path>`):

   ```json
   {
     "task": "T2 baseline v1",
     "checks": [
       {"id": "regression", "argv": ["/usr/bin/python3", "/home/<user>/.agents/harness/required_unittest.py", "tests.test_example"], "timeout": 120}
     ],
     "manual": ["real-ui"],
     "require_results_review": true
   }
   ```

   - Bump `task` whenever acceptance criteria change even if code has not changed yet.
   - Set `"require_results_review": true` **only** when the task touches a stand/staging target, hardware measurements, or real UI—`finish` and `Stop` then require at least 1 cross-family `--stage results` receipt (bound by SHA-256 to `--acceptance <json>` when `manual` is non-empty).
   - Optional `"quota_stop": {"five_hour": 90, "week": 70, "monthly": 90}` tightens per-repository provider quota stop thresholds automatically inside `codex-review` and `kimi-review` (values in `(0, 100]`).

2. Inspect and verify the manifest:

   ```bash
   python3 ~/.agents/harness/harness.py describe --repo <path>
   python3 ~/.agents/harness/harness.py arm --repo <path> --manifest-sha <sha> --session <session_id> --tier t2
   python3 ~/.agents/harness/harness.py verify --repo <path> --manifest-sha <sha> --session <session_id>
   ```

   - In Codex CLI, `CODEX_THREAD_ID` is detected automatically; in Antigravity, pass `--session <conversationId>` explicitly.
   - All check commands must run synchronously and return a non-zero exit code on failure. Git environment overrides (`GIT_*`) and `PYTHONOPTIMIZE` are stripped during checks. Failed or timed-out checks print the path to their private `0600` log.

3. For non-empty `manual`, collect factual observations in a JSON file **outside** the working tree (no secrets). Every criterion requires `criterion`, `version` (containing the 12-char snapshot ID from `verify`), `action`, `observation`, and `outcome == "passed"`:

   ```json
   {
     "real-ui": {
       "criterion": "Legacy profile imports cleanly in the desktop UI",
       "version": "Build 54, snapshot a4d61d9c12ab",
       "action": "Imported reference profile via File -> Import",
       "observation": "All 12 entries rendered with zero errors",
       "outcome": "passed"
     }
   }
   ```

4. Complete independent full-`--repo` reviews on the exact final snapshot (≥3 T2 flagships across ≥2 families and ≥2 cross-family for T2; ≥1 cross-family for T1; zero `BLOCK`/`UNKNOWN` verdicts), inspect status directly (avoid `$(...)` command substitution or ad-hoc Python imports), and close the revision:

   ```bash
   python3 ~/.agents/harness/harness.py status --session <session_id>
   python3 ~/.agents/harness/harness.py status --json --session <session_id>
   python3 ~/.agents/harness/harness.py finish --session <session_id> --revision <rev> [--acceptance /tmp/acceptance.json] [--repo <path>]
   ```

   - `status --json` is strictly read-only and lock-free (safe even when `~/.local/state` is read-only under a client sandbox), returning `{"active": bool, "revision": str|null, "tier": str|null, "waiting": bool, "wait_reason": str, "repos": list[str]}` for valid sessions while still failing closed on missing/invalid session IDs or unreadable/corrupt bindings.

5. On a genuine blocker (e.g., provider quota exhaustion, missing hardware access, or awaiting owner approval on a plan), pause explicitly with a non-empty reason:

   ```bash
   python3 ~/.agents/harness/harness.py wait --session <session_id> --revision <rev> --reason "Detailed blocker reason"
   ```

   - If a client sandbox blocks writes to `~/.local/state/quality-harness-pilot` (`EROFS`/`EACCES`/`EPERM`), mutating commands (`arm`/`verify`/`wait`/`finish`) print a diagnostic naming the errno and warning that switching `XDG_STATE_HOME` or `/tmp` does not affect the active host-hooked task; check actual task state via `harness.py status --json` in the same session.

## Lifecycle Hooks

- Example client hook wiring:
  - `~/.gemini/config/hooks.json` (`PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop`)
  - `~/.codex/hooks.json` (`UserPromptSubmit`, `PostToolUse`, `Stop`; reference template in [hooks.example.json](hooks.example.json))
- Each new user turn refreshes the revision (prompt text is never persisted—only its SHA-256 hash).
- Multi-repository sessions are supported; `Stop` re-checks all bound repositories under canonical lock order (`binding -> sorted(verify) -> sorted(reviews.lock)`) in a single bounded pass and caps repeated stop blocks at `MAX_STOP_BLOCKS = 4` (setting `needs_owner` on exhaustion).
- `PreToolUse` (Antigravity) blocks edits and mutating shell commands in `.quality-harness.json` repositories until the owner locks a task tier (`T2`/`T1`/`T0`), restricting `T0` strictly to plain doc files outside `~/.agents`.

## Honest Scope & Limits

- **Same-UID guardrail, not OS-root isolation:** protects against accidental skipped checks, snapshot drift, and premature closure—not against a malicious local process with the same UID.
- **Snapshot coverage:** tracks all Git-tracked files, index state, visible untracked files, and registered submodules recursively up to depth 4 (uninitialized submodules and unregistered nested repos are rejected). Ignored files, external environment state, and physical hardware require separate verification/manual criteria.
- **Process cleanup:** checks execute in a new process group terminated via `SIGKILL` on exit/timeout; detached daemons that start a new session (`setsid`) are outside the process group.
