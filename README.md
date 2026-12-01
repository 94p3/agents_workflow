# Agents Workflow (`~/.agents`)

A vendor-neutral engineering workflow hub, deterministic quality harness, and multi-provider independent code-review toolkit shared across AI coding agents (**Antigravity / Gemini / Claude Opus**, **Codex CLI**, **Kimi Code**, and **Claude Code**).

Instead of relying on prompt discipline alone, this repository pairs structured operating rules with **mechanical enforcement**: snapshot-bound test verification, read-only static analysis, streaming secret/Unicode hygiene, context-budget linting, AST mutation testing, pre-exhaustion provider quota gates, lifecycle hooks (`PreInvocation`/`UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`), and integrity-checked cross-family review receipts.

---

## Architecture Overview

```mermaid
flowchart LR
    S0["Stage 0<br/>Turn-1 Tier Lock &amp; Spec<br/>(T0 / T1 / T2)"] --> IMPL["Plan &amp; Implementation<br/>(PostToolUse Auto-Arm<br/>&amp; Syntax Hook)"]
    IMPL --> GATE["Deterministic Gates<br/>static_check.py · check_agents_hub.py<br/>mutation_check.py"]
    GATE --> QUOTA["Pre-Exhaustion Quota Gates<br/>codex_quota.py · agy_quota.py · kimi_usage.py<br/>(+ Claude 1-in-10 Cadence)"]
    QUOTA --> REV["Independent Full-Repo Reviews<br/>codex-review · gemini-review · kimi-review<br/>(Cross-Family + Nonce Isolation)"]
    REV --> REC["Lock-Synchronized 0600 Receipts<br/>Bound to (repo, worktree, session)"]
    GATE --> VER["quality-harness verify<br/>Exact Worktree Snapshot SHA"]
    VER --> STOP["harness finish &amp; Stop Gate<br/>(Tests + Receipts + Manual Acceptance)"]
    REC --> STOP
```

---

## Core Components

### 1. Tiered Engineering Policy (`AGENTS.md` & `workflow/`)
- **Stage 0 (Turn-1 Intake):** Locks task tier (`T0` / `T1` / `T2`), **Threat Model** (`local-trusted`, `untrusted-input`, `safety-critical / adversarial`), rough **Complexity Budget**, and acceptance criteria before file edits.
- **Task Tiers:**
  - **`T0`** — Purely mechanical, non-code edits (e.g., plain documentation typos outside `~/.agents`).
  - **`T1`** — Trivial local code changes: deterministic checks + **1 full `--repo` cross-family review** on the final snapshot.
  - **`T2`** — Default for all non-trivial engineering, bug fixes, contracts, security, rules/hooks, or hardware work: plan review, deterministic static & mutation checks, and **≥3 independent full `--repo` flagship reviews** across **≥2 distinct model families** (≥2 cross-family from the author) split into **4 lenses**:
    1. Correctness, contracts, spec alignment & test validity
    2. Failures, security, resources & silent data loss
    3. Architecture, simplicity, modularity & anti-legacy hygiene
    4. Unconstrained first-principles & strategic scope arbitration
- **Balanced Optimality vs Hardening & Arbitration:** Threat-Model `BLOCK` gate (rejecting synthetic out-of-model hardening spirals), mandatory pre-R1 LOC tracking with a `> +40%` growth simplification trigger, anti-infinite-simplification ROI brake (`Plan` / `R1–R3` vs `R4+`), and an order-independent 3-way anonymized cross-family arbitration matrix (`--arbitration`: `MUST_FIX`, `SIMPLIFY_REMOVE`, `OUT_OF_SCOPE_FREEZE`) using 2 primary flagship families upfront plus a 3rd tie-breaker on eligible `1:1` splits.
- **Pre-Exhaustion Quota Policy:** Automatically pauses before provider exhaustion (`≤ 2%` remaining / `≥ 98%` used for Codex weekly `limit7d`; `≤ 10%` remaining / `≥ 90%` used for 5-hour, monthly, and other weekly windows; stricter per-project overrides via `PROJECT_DEFAULT_QUOTA_STOPS` or `.quality-harness.json` `"quota_stop"`).

### 2. Quality Harness (`harness/`)
A modular, multi-repository verification and review gate ([harness/README.md](harness/README.md)):
- **Snapshot Integrity:** Hashes Git-tracked files, index state, visible untracked files, and registered submodules recursively (up to depth 4) so post-test edits or drift immediately invalidate verification.
- **Lifecycle Hooks (`qh/hooks.py`, `qh/shell_guard.py`, `qh/stop_gate.py`):**
  - `PreInvocation` / `UserPromptSubmit`: Turn-1 tier tracking and session revision refresh.
  - `PreToolUse` (Antigravity): Fail-closed block on edits and mutating shell commands in `.quality-harness.json` repos until a tier is confirmed.
  - `PostToolUse`: Automatic multi-repo arming and manifest tracking.
  - `Stop`: Bounded re-verification of checks, manual acceptance evidence (bound to the 12-char snapshot ID), and integrity-checked review receipts.
- **Repository Bootstrapper (`harness/init_repo.py`):** Detects project test suites and generates a validated `.quality-harness.json`.
- **Strict Test Runner (`harness/required_unittest.py`):** Rejects skipped tests, expected failures, and empty collections.

### 3. Cross-Family Independent Review Runners (`skills/`)
Three unified, stdlib-only review wrappers sharing `_review_common.py`, `_review_process.py`, and `_review_receipts.py`:
- **[`codex-review`](skills/codex-review/SKILL.md)** — Wraps `codex exec -s read-only` (OpenAI `gpt-6.2-astra` / `gpt-6.2-sol`) with modular streaming quota enforcement (`codex_quota.py`, `_codex_jsonl.py`) reading `~/.codex/sessions/*.jsonl` (`98%` weekly / `90%` 5h-monthly defaults).
- **[`gemini-review`](skills/gemini-review/SKILL.md)** — Wraps official Antigravity CLI `agy` (`gemini-4-neon`, `gemini-4-carbon`, `claude-opus-5-5`, `claude-sonnet-5-5`) with strict `action(target)` read-only sandbox rules, `stream-json` verification, a fail-closed zero-token pre-exhaustion `/usage` quota gate (`agy_quota.py` in exact `Decimal` arithmetic), and a deterministic **1-in-10 review rounds** Claude quota-conservation cadence gate (`claude-cadence.json`, `--allow-claude` override).
- **[`kimi-review`](skills/kimi-review/SKILL.md)** — Wraps Kimi Code CLI (`kimi-code/k3.1-pro`) with read-only agent specs (`Read`/`Grep`/`Glob` only) and live quota API checks (`kimi_usage.py`).
- **Shared Safeguards:**
  - Random nonce XML delimiters (`<review_packet_XXXXXX>`) for prompt-injection resilience.
  - Per-provider `flock` concurrency slots (≤2 concurrent reviewers per Codex/Gemini/Kimi bucket; ≤1 for Claude) and subagent suppression (`QUALITY_HARNESS_REVIEWER=1`).
  - Evidence-first trailing `VERDICT: BLOCK|CONCERNS|CLEAN` parsing (fail-closed on contradictions).
  - Lock-synchronized `0600` review receipts proving the Git `worktree` stayed untouched during the review.
  - Automatic `0600` JSONL effectiveness telemetry (`${XDG_STATE_HOME:-~/.local/state}/agent-review-log.jsonl`).
- **[`professional-ui`](skills/professional-ui/SKILL.md)** — Principal-level UI engineering & verification skill with on-demand checklists for **Web (WCAG 2.2 AA / INP)**, **Qt 6 / PySide desktop**, and **Industrial HMI / High-Rate Telemetry (ANSI/ISA-101, Okabe-Ito, LTTB)**.

### 4. Deterministic Static Analysis, Hub Integrity & Mutation Testing (`scripts/`)
- **`scripts/static_check.py` + `scripts/_hygiene_patterns.py`** — Truly read-only (`sys.dont_write_bytecode = True`, trusted host binaries outside target repo, `--literal-pathspecs`, `SKIP_DIRS` applied to parent directories only) pre-review gate: `python-ast`, `ruff`, `mypy`, `bandit`, `bash -n`, `shellcheck`, `cppcheck`, `clang-tidy`, strict JSON/TOML/YAML validation (rejecting duplicate YAML keys), O(1)-memory streaming conflict/private-key/API-token/Trojan-Source BiDi & Unicode-Tag hygiene (without echoing secrets or banning emoji), `git diff --check`, and file/function modularity checks.
- **`scripts/check_agents_hub.py`** — Deterministic hub linter enforcing `AGENTS.md` UTF-8 byte budget (`WARN > 20,000B`, `FAIL > 22,500B` under Antigravity's 24,000-byte per-file truncation cap), strict `skills/*/SKILL.md` YAML frontmatter validation, dangling-symlink detection, and `@[...](...)` + literal `~/.agents/...` reference validation without echoing untrusted target strings.
- **`scripts/mutation_check.py`** — Safe, isolated Python AST mutation testing runner that stages an immutable copy outside all Git repos, remaps paths/configs, blocks bytecode pollution, and exposes weak assertions without ever touching the live working tree.
- **`scripts/test_properties.py`** — Property-based tests (`hypothesis`) verifying parser and isolation invariants.

### 5. Lightweight Syntax Hook (`hooks/`)
- **`hooks/post_edit_check.py`** — Silent `PostToolUse` syntax validator for `.py`, `.json`, and `.sh` files without executing repository code.

---

## Repository Layout

```text
.
├── AGENTS.md                        # Canonical multi-agent rules, tiers, and review policies
├── .quality-harness.json            # Self-verification manifest for this repository
├── harness/
│   ├── harness.py                   # CLI entry point & public facade
│   ├── init_repo.py                 # .quality-harness.json generator & validator
│   ├── required_unittest.py         # Strict unittest runner (no skips/empty suites)
│   ├── hooks.example.json           # Reference Codex hooks configuration
│   ├── README.md                    # Detailed harness documentation
│   └── qh/                          # Modular harness implementation
├── hooks/
│   └── post_edit_check.py           # Zero-execution PostToolUse syntax check
├── scripts/
│   ├── static_check.py              # Read-only SAST / lint / modularity gate
│   ├── _hygiene_patterns.py         # O(1) secret/Unicode hygiene, strict YAML & Git blob scanner
│   ├── check_agents_hub.py          # AGENTS.md UTF-8 byte-budget & hub integrity linter
│   ├── mutation_check.py            # Isolated Python AST mutation runner
│   ├── _mutation_isolate.py         # Staging & path-remapping isolation engine
│   └── _mutate_hooks/               # Pytest & sitecustomize isolation plugins
├── skills/
│   ├── _review_common.py            # Shared CLI args, quota thresholds, verdict facade
│   ├── _review_process.py           # Process-group isolation, flock slots, telemetry
│   ├── _review_receipts.py          # Snapshot-bound 0600 review receipt publisher
│   ├── codex-review/                # OpenAI Codex read-only reviewer + codex_quota.py
│   ├── gemini-review/               # Antigravity (Gemini / Claude) reviewer + agy_quota.py
│   ├── kimi-review/                 # Moonshot Kimi Code reviewer + kimi_usage.py
│   └── professional-ui/             # Web, Qt, and HMI/telemetry UI skill + checklists
└── workflow/
    ├── WORKFLOW.md                  # Operational procedures, lens routing & arbitration
    ├── TASK_PROMPT.md               # Executor prompt template
    ├── REVIEW_PROMPT.md             # Independent reviewer prompt template
    ├── TOOLS.md                     # Tooling & CLI hook coverage matrix
    └── PROJECTS.example.md          # Template for local gitignored workflow/PROJECTS.md
```

---

## Quick Start (Linux)

### Requirements
- Linux with **Python 3.11+** (or Python 3.9+ for core harness; `tomllib` in `static_check.py` requires 3.11+) and `/usr/bin/git`
- Optional host linters & test tools in an isolated venv (`~/.local/share/agent-tools/venv/`): `ruff`, `mypy`, `bandit`, `pytest`, `hypothesis`, `pyyaml`, plus `shellcheck`, `cppcheck`, `clang-tidy`, and `rg`
- One or more agent CLIs installed and authenticated (`agy`, `codex`, `kimi`, `claude`)

### 1. Clone to `~/.agents`
```bash
git clone git@github.com:94p3/agents_workflow.git ~/.agents
```

### 2. Wire Your Agent Clients
Link shared rules and skills into your installed CLI directories:
```bash
# Antigravity CLI
mkdir -p ~/.gemini/config/skills
for s in codex-review gemini-review kimi-review professional-ui; do
  ln -sfn ~/.agents/skills/"$s" ~/.gemini/config/skills/"$s"
done

# Codex CLI
mkdir -p ~/.codex/skills ~/.codex/hooks
ln -sfn ~/.agents/AGENTS.md ~/.codex/AGENTS.md
for s in codex-review gemini-review kimi-review professional-ui; do
  ln -sfn ~/.agents/skills/"$s" ~/.codex/skills/"$s"
done
ln -sfn ~/.agents/hooks/post_edit_check.py ~/.codex/hooks/post_edit_check.py

# Claude Code (optional)
mkdir -p ~/.claude
printf '@%s/.agents/AGENTS.md\n' "$HOME" > ~/.claude/CLAUDE.md

# Convenience CLI symlinks
mkdir -p ~/.local/bin
ln -sfn ~/.agents/harness/init_repo.py ~/.local/bin/harness-init
ln -sfn ~/.agents/scripts/static_check.py ~/.local/bin/agent-static-check
ln -sfn ~/.agents/scripts/mutation_check.py ~/.local/bin/agent-mutate
```

Configure lifecycle hooks for Antigravity (`~/.gemini/config/hooks.json`) or Codex (`~/.codex/hooks.json`, using [`harness/hooks.example.json`](harness/hooks.example.json) as a template).

### 3. Optional Local Project Index
Copy the template to keep private project paths and custom quota rules strictly local (gitignored):
```bash
cp ~/.agents/workflow/PROJECTS.example.md ~/.agents/workflow/PROJECTS.md
```

### 4. Bootstrap a Target Repository
```bash
python3 ~/.agents/harness/init_repo.py --repo /path/to/your-repo
python3 ~/.agents/harness/harness.py describe --repo /path/to/your-repo
```

---

## Running the Test Suite

Create an isolated tools venv (if you want `pytest`, `hypothesis`, `pyyaml`, and static linters):
```bash
python3 -m venv ~/.local/share/agent-tools/venv
~/.local/share/agent-tools/venv/bin/pip install pytest hypothesis ruff mypy bandit pyyaml
```

Run all deterministic checks and tests:
```bash
python3 ~/.agents/scripts/static_check.py --repo ~/.agents --strict-partial --enforce-modularity
~/.local/share/agent-tools/venv/bin/python ~/.agents/scripts/check_agents_hub.py --repo ~/.agents
python3 ~/.agents/hooks/test_post_edit_check.py -v
python3 ~/.agents/skills/codex-review/tests/test_review.py -v
python3 ~/.agents/skills/gemini-review/tests/test_review.py -v
python3 ~/.agents/skills/kimi-review/tests/test_helpers.py -v
python3 ~/.agents/harness/test_harness.py -v
python3 ~/.agents/harness/test_init_repo.py -v
~/.local/share/agent-tools/venv/bin/python -m unittest discover -s ~/.agents/scripts -p "test_static_check.py" -v
~/.local/share/agent-tools/venv/bin/python -m unittest discover -s ~/.agents/scripts -p "test_check_agents_hub.py" -v
python3 ~/.agents/scripts/test_mutation_check.py -v
~/.local/share/agent-tools/venv/bin/pytest -v ~/.agents/scripts/test_properties.py
```

---

## Honest Scope & Security Boundaries

- **Same-UID guardrail, not OS-root isolation:** `quality-harness` prevents accidental skipped checks, snapshot drift, silent model downgrades, and premature closure across cooperating agents running under your user account. It does not defend against an adversarial local process with the same UID.
- **Zero telemetry leakage:** Review telemetry (`agent-review-log.jsonl`), failure logs, and receipts are stored locally with `0600` permissions under `${XDG_STATE_HOME:-~/.local/state}` and never uploaded anywhere.
- **No silent pushes:** Local commits follow verified milestones; `git push` always requires an explicit owner instruction.
