---
name: codex-review
description: Obtain an independent Codex review of plans, code, or verification results via `codex exec -s read-only`. Use for T1/T2 code reviews from any agent; not for mechanical searches.
---

# Codex Independent Reviewer

Runs `codex exec --skip-git-repo-check -s read-only` from a neutral temporary directory (or target Git root in `--repo` mode) with `features.multi_agent=false`, `QUALITY_HARNESS_REVIEWER=1` (so global hooks never hijack headless reviewers), parent session IDs stripped, and the review packet piped over `stdin`.

## Model Selection by Task Tier (see `~/.agents/AGENTS.md`)

- **T2 (default for any non-trivial work):** `gpt-6.2-astra` at `max` (or `xhigh`), default timeout `7200s` (up to `14400s`, or `0` = no timeout).
- **T1 (trivial local code only):** `gpt-6.2-sol` at `low` or `medium` (default timeout `1800s`).
- Never silently downgrade model or effort on T2.

## Invocation

For T1/T2 code reviews, **always pass `--repo <git_root>`** (and `--session <conversationId>` in Antigravity so the receipt binds strictly to the active session; Codex CLI auto-detects `CODEX_THREAD_ID`) and place `--report` **outside** the target Git repository so writing the report/log never mutates the reviewed `worktree` snapshot. Pass `--stage plan` for plan reviews, `--stage code` (default) for implementation reviews, or `--stage results --acceptance /path/to/acceptance.json` for stand/hardware/UI results reviews (which embeds the exact acceptance JSON into the prompt and binds its SHA-256 to the receipt):

```bash
python3 ~/.agents/skills/codex-review/scripts/review.py \
  --tier t2 \
  --stage code \
  --session <conversationId> \
  --repo /path/to/git-repo-root \
  --packet /tmp/codex-packet.md \
  --report /tmp/codex-report.md
```

Omit `--repo` for standalone plan/text reviews outside a repository (runs from an empty temporary cwd under `-s read-only` with prompt-level tool prohibition; `codex exec` has no CLI flag to disable filesystem read tools). For T1 trivial code reviews, pass `--tier t1` (`gpt-6.2-sol:low`). Up to **2 concurrent Codex runs** in the OpenAI quota bucket (independent from Claude/Gemini/Kimi slots).

## Review Receipts, Quotas & Safety

The helper validates a non-empty packet (≤ 256 KB), wraps it in a random nonce XML delimiter, enforces allowed `(model, effort)` pairs per tier, automatically enforces active non-expired Codex quota windows from `~/.codex/sessions/*.jsonl` (Codex defaults: `98%` weekly — `≤ 2%` remaining — and `90%` for 5-hour/monthly/unknown windows, automatically tightened by optional `PROJECT_DEFAULT_QUOTA_STOPS` and `.quality-harness.json` `"quota_stop"`, with CLI `--five-hour-stop`/`--week-stop`/`--monthly-stop` only able to tighten further), terminates the process group on timeout, writes stderr (plus stdout on error) to a private `.log` (`0600`), and atomically links the report.
When `--repo` equals a Git repository root (`git rev-parse --show-toplevel`), the helper verifies `--report`, `.log`, and the harness state directory are all outside `<git_root>`, acquires the per-repo harness lock, confirms `harness.fingerprint(repo)` is identical before and after the run, and writes an integrity-checked `0600` receipt under `~/.local/state/quality-harness-pilot/reviews/<repo_sha>/<worktree>/` recording `stage`, `provider_family="openai"`, normalized `base_model`, `tier`, parsed verdict (trailing `VERDICT: BLOCK|CONCERNS|CLEAN` with backward-compatible opening-line support, fail-closed on contradictions), `report_path`, `report_sha256`, `log_path`, and `timestamp`. Pass `--stage plan --arbitration --repo <git_root>` (with `--tier t2`) for 1-round cross-family arbitration passes. Every completed run appends a best-effort `0600` JSONL telemetry line to `${XDG_STATE_HOME:-~/.local/state}/agent-review-log.jsonl`. Verify every material finding yourself in source code or reproduction.
