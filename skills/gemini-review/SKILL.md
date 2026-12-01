---
name: gemini-review
description: Obtain an independent Gemini or Claude Opus review of plans, code, or verification results via the official Antigravity CLI (agy). Use for T1/T2 code reviews; not for mechanical searches.
---

# Gemini & Claude Independent Reviewer (Antigravity CLI)

Official CLI path: `~/.gemini/bin/agy` (symlinked at `~/.local/bin/agy`, overridable via `AGY_BIN`).
The review packet is piped via `stdin` (`stream-json`, avoiding `ps` leaks and `ARG_MAX` limits) with `--disable-slash-commands --sandbox`, `QUALITY_HARNESS_REVIEWER=1` (so global hooks never hijack headless reviewers), and official Antigravity `action(target)` permissions (`Deny > Ask > Allow`):
- In `--repo <git_root>` mode (mandatory for T1/T2 code reviews): runs with `cwd=<repo>` and `--add-dir <repo>`, setting `allow: ["read_file(<repo>)"]` and `deny: ["command(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)", "unsandboxed(*)"]`. Reading outside `<repo>` is auto-denied in headless mode—inline any external config files needed in the packet. Note: `agy` v1.5.20 headless mode exposes `read_file` (not directory-listing/grep tools), so always list exact changed/new file paths in the review packet.
- In packet-only mode (no `--repo`): runs in an empty temporary directory with `read_file(*)` also denied.
- As defense-in-depth, `review.py` inspects `stream-json` `step_update` events and aborts if any disallowed tool ever completes (`state == "DONE"`).

## Model Selection by Task Tier (see `~/.agents/AGENTS.md`)

Check live slugs with `agy models`:
- **T2 (default for non-trivial work):** strict allowlist —
  - `gemini-4-neon-xhigh` (default) or `gemini-4-neon-high` (fast cross-file consistency & coding audit),
  - `gemini-4-carbon-high` (deep long-horizon architecture, security auditing & complex multi-file debugging),
  - `claude-opus-5-5-high` (independent Anthropic family; never Sonnet on T2, never Haiku; **capped to at most 1 in 10 review rounds** by owner policy 2026-11-30).
  *(Note: `gemini-4-neon-*` and `gemini-4-carbon-high` both belong to `provider_family="google"`.)*
- **T1 (trivial local code only):** `gemini-3.8-flash-low`/`medium`, `gemini-4-neon-low`/`medium`, or `claude-sonnet-5-5-low`/`medium` (never Haiku).
- **Claude 1-in-10 cadence gate (deterministic):** To conserve Claude limits, `review.py` reads `${XDG_STATE_HOME:-~/.local/state}/agent-review-log.jsonl` before invoking any `anthropic` model and refuses unless at least **9 distinct non-Claude review rounds** (distinct `(repo, worktree, stage, session)` or packet-only runs) have completed since the last Claude review (and serializes Claude to `max_slots=1`). Pass `--allow-claude` only when explicitly authorized by the owner.
- **Pre-exhaustion `/usage` quota gate (deterministic):** Inside the provider slot and strictly before recording any Claude cadence launch, `review.py` calls `agy_quota.py` (`agy --sandbox --settings DENY_ALL_TOOLS_SETTINGS --output-format json -p /usage`, zero tokens / zero turns) to check the target model family's required `5h` and `weekly` buckets in exact `Decimal` arithmetic (`--five-hour-stop 90 --week-stop 90 --monthly-stop 90` defaults plus optional `PROJECT_DEFAULT_QUOTA_STOPS`/`.quality-harness.json` `"quota_stop"` overrides; accepts live `1970-01-01T00:00:00Z` + `remaining_fraction == 1` idle-full windows as fresh `0%` used; shares one bounded retry across transient errors and any stale bucket, failing closed on missing, stale, contradictory, or non-transient auth/429/turn errors). Standalone check: `python3 ~/.agents/skills/gemini-review/scripts/agy_quota.py` *(note: in Antigravity, standalone invocation requires a confirmed T1/T2 tier until `agy_quota.py` is added to `harness/qh/constants.py` read-only allowlists; automatic checks inside `review.py` work normally)*.
- Never silently downgrade a strong model on T2. On a **pre-exhaustion quota stop** or real rate-limit exhaustion, **pause the task until reset** (`harness.py wait --revision <rev> --reason "..."`) and notify the owner per `~/.agents/AGENTS.md` (switch to another authorized provider only for service unavailability/outages when global quota thresholds remain healthy).

## Scope, Concurrency, and Invocation

- Respect current task/project permissions; never include secrets, `.env`, tokens, cookies, or unrelated files.
- Build a short self-contained neutral packet: goal, confirmed mini-TZ/criteria, invariants, deterministic static-check output, exact diff/changed files, and one review lens.
- Place `--report` **outside** the target Git repository so writing the report/log never mutates the reviewed `worktree` snapshot.
- Up to **2 concurrent agents per independent quota bucket** (Gemini ≤2; Claude serialized to ≤1 and gated to at most 1 in 10 review rounds, independent from Codex and Kimi slots); subagents are always forbidden.
- Default timeouts: **`7200s` (2h) for T2**, `1800s` for T1 (configurable `10..14400s`) so deep reviews like `gemini-4-carbon-high` never time out mid-audit.

For T1/T2 code reviews, **always pass `--repo <git_root>`**, `--stage plan|code|results` (default `code`; for `--stage results` with manual criteria, also pass `--acceptance /path/to/acceptance.json` so the exact JSON bytes are embedded in the prompt and SHA-256-bound to the receipt), and `--session <conversationId>` in Antigravity so the receipt binds strictly to the active session (Codex CLI auto-detects `CODEX_THREAD_ID`):

```bash
python3 ~/.agents/skills/gemini-review/scripts/review.py \
  --tier t2 \
  --stage code \
  --session <conversationId> \
  --repo /path/to/git-repo-root \
  --model gemini-4-carbon-high \
  --packet /tmp/gemini-packet.md \
  --report /tmp/gemini-report.md
```

Pass `--model claude-opus-5-5-high` or `--model gemini-4-neon-xhigh` to select other T2 flagships. For standalone plans/texts outside a repo, omit `--repo`. For T1 trivial code reviews, pass `--tier t1` (defaults to `gemini-3.8-flash-low`).

## Review Receipts & Safety

The helper wraps the packet in a random nonce XML delimiter, enforces strict per-tier model allowlists and requires exact `init.model == requested` on `SUCCESS` (no silent substitution), terminates the process group cleanly on timeout, requires `status == "SUCCESS"`, clean `finished_reason`, and a non-empty response (aborting if `denied_actions` prevented a response, while preserving completed non-empty reports—such as `BLOCK`—and logging a note when the sandbox cleanly denied an accidental out-of-repo read), saves logs with `0600`, and atomically links the report.
When `--repo` equals a Git repository root, the helper acquires the per-repo harness lock, verifies `harness.fingerprint(repo)` is unchanged before/after the run, and writes an integrity-checked `0600` receipt under `~/.local/state/quality-harness-pilot/reviews/<repo_sha>/<worktree>/` with `stage`, `provider_family` derived strictly from `init.model` (`google` or `anthropic`), effort-normalized `base_model`, `tier`, parsed verdict (trailing `VERDICT: BLOCK|CONCERNS|CLEAN` with opening-line fallback), and file hashes. Pass `--stage plan --arbitration --repo <git_root>` (with `--tier t2`) for 1-round cross-family arbitration passes. Every completed run appends a best-effort `0600` JSONL telemetry line to `${XDG_STATE_HOME:-~/.local/state}/agent-review-log.jsonl`.

Verify every material finding yourself in source code or reproduction; model critique never replaces tests.
