---
name: kimi-review
description: Obtain an independent Kimi Code review of an implementation plan, code change, or verification result. Use when an independent review is required; not for mechanical searches or delegating all implementation.
---

# Kimi Code Independent Reviewer

Kimi (`kimi-code/k3.1-pro`, `thinking` at `high`/`max`) provides a 4th independent model family (`provider_family="moonshot"`) for T2 (and cross-family T1) reviews; the executor verifies every finding against source code or reproduction.
Up to **2 concurrent Kimi runs** in the Moonshot quota bucket (independent from Codex/Claude/Gemini slots); subagents are always disabled.

## Access and Configuration

- Equal agent access (`~/.agents/AGENTS.md`): Kimi Code operates as an equal peer with full access to task repositories, files, and context within the current task's boundaries. Concise packets save tokens rather than restricting permissions.
- Shared CLI + VS Code auth and config live in `~/.kimi-code` (`config.toml`: `default_model = "kimi-code/k3.1-pro"`, `thinking.enabled = true`, `thinking.effort = "high"`).
- Binary resolution order: `KIMI_BIN`, `PATH` (`kimi`), `~/.kimi-code/bin/kimi`, `~/.local/bin/kimi`, `~/.local/share/agent-tools/kimi/bin/kimi`.
- Never mutate shared `config.toml` for a one-off review.

## Invocation

For T1/T2 code reviews, **always pass `--repo <git_root>`** (and `--session <conversationId>` in Antigravity so the receipt binds strictly to the active session; Codex CLI auto-detects `CODEX_THREAD_ID`) and place `--report` **outside** the target Git repository (default timeout `7200s` for `--tier t2`, `1800s` for `--tier t1`, up to `14400s` or `0` = no timeout), passing `--stage plan` for plan reviews, `--stage code` (default) for implementation reviews, or `--stage results --acceptance /path/to/acceptance.json` for stand/hardware/UI results reviews (embedding exact acceptance JSON bytes into the prompt and binding their SHA-256 to the receipt), so Kimi uses `reviewer-repo.md` (`Read`, `Grep`, `Glob` enabled; `Write`, `Edit`, `Bash`, web, and subagents hard-disabled) and mints a lock-synchronized harness review receipt (`--tier t2` default, also accepted for T1, or explicit `--tier t1`):

```bash
python3 ~/.agents/skills/kimi-review/scripts/review.py \
  --stage code \
  --session <conversationId> \
  --repo /path/to/git-repo-root \
  --packet /tmp/review-packet.md \
  --report /tmp/kimi-review.md
```

For standalone plan/text reviews outside a repo, omit `--repo` (or pass `--packet-only`) to use `reviewer.md` (`tools: []`) in an empty temporary directory.
Default stop thresholds match the global policy in `~/.agents/AGENTS.md` for non-Codex-weekly windows/providers (`≤ 10%` remaining / `used ≥ 90%`), automatically tightened by optional `PROJECT_DEFAULT_QUOTA_STOPS` and `.quality-harness.json` `"quota_stop"`; explicit `--five-hour-stop`/`--week-stop`/`--monthly-stop` flags can tighten thresholds further without weakening stricter project limits.
The helper validates `kimi-code/k3.1-pro`, `thinking` (`high`/`max`), sets `QUALITY_HARNESS_REVIEWER=1`, checks live quotas, enforces binary 64 KB CLI-arg packet limit and random nonce `<review_packet_XXXXXX>` delimiters, cleans up process groups via `killpg` on timeout, atomically writes the report, writes an integrity-checked `0600` harness receipt on unchanged Git root `worktree` (parsing trailing `VERDICT: BLOCK|CONCERNS|CLEAN` with opening-line fallback), and appends a best-effort `0600` JSONL telemetry line to `${XDG_STATE_HOME:-~/.local/state}/agent-review-log.jsonl`. Pass `--stage plan --arbitration --repo <git_root>` (with `--tier t2`, without `--packet-only`) for 1-round cross-family arbitration passes.

## Quotas

Standalone check: `python3 ~/.agents/skills/kimi-review/scripts/kimi_usage.py`.
Accounts may return `limit5h`, `limit7d`, `monthTotal`, `monthCode`; never mislabel monthly windows as weekly. Default stop threshold across all windows is `90%` (`≤ 10%` remaining); stricter project-local thresholds take precedence. Quota errors or empty reports mean the review did not complete.
