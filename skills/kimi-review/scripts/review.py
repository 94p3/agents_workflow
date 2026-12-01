"""Run an independent Kimi Code review (full read-only repo or packet-only) after checking model and quota."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import _review_common as common
from kimi_usage import kimi_binary, read_quota


KNOWN_MONTHLY_WINDOWS = ("monthTotal", "monthCode")
# CLI --prompt transport cap to stay comfortably below Linux MAX_ARG_STRLEN (128 KB).
KIMI_MAX_PACKET_BYTES = 64_000


def run_kimi(cmd, cwd, stderr_stream, timeout):
    return common.run_isolated(cmd, None, cwd, stderr_stream, timeout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    common.add_common_review_args(parser, include_quota_stops=True, allow_unlimited_timeout=True)
    parser.add_argument(
        "--packet-only",
        action="store_true",
        help="Disable all tools (uses reviewer.md in an empty temporary cwd even if --repo is omitted).",
    )
    args = parser.parse_args(argv)
    timeout, report, log, resolved_repo = common.resolve_common_review_args(
        parser, args, include_quota_stops=True, allow_unlimited_timeout=True,
    )
    repo_root = None if args.packet_only else resolved_repo

    home = Path(os.environ.get("KIMI_CODE_HOME", str(Path.home() / ".kimi-code")))
    config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    model = "kimi-code/k3.1-pro"
    entry = config.get("models", {}).get(model, {})
    if entry.get("model") != "k3.1-pro" or entry.get("provider") != "managed:kimi-code":
        raise SystemExit("The verified Kimi model is unavailable; do not silently substitute another model.")
    thinking = config.get("thinking", {})
    effort = thinking.get("effort") or entry.get("default_effort")
    if thinking.get("enabled") is not True or effort not in ("high", "max"):
        raise SystemExit("Kimi thinking must be enabled at high or max; shared configuration was not changed.")

    packet = common.load_packet(args.packet.expanduser(), max_bytes=KIMI_MAX_PACKET_BYTES)

    try:
        binary = kimi_binary()
    except FileNotFoundError as error:
        raise SystemExit(str(error)) from None

    skill_root = Path(__file__).resolve().parents[1]
    use_repo_mode = repo_root is not None
    agent = skill_root / ("reviewer-repo.md" if use_repo_mode else "reviewer.md")
    preamble = (
        "Inspect the target repository freely using Read, Grep, and Glob so you never review changes in isolation.\n"
        if use_repo_mode
        else "Work strictly from the supplied packet below; all tools are disabled.\n"
    ) + common.AUDIT_CALIBRATION_RULES
    acc_text, acc_sha = common.load_acceptance(args.acceptance)
    snapshot = common.prepare_repo_snapshot(
        repo_root, report, log, packet,
        stage=args.stage, acceptance_sha256=acc_sha, session=args.session,
        model=model, tier=args.tier, arbitration=args.arbitration,
    )
    if acc_text is not None and len(packet.encode("utf-8")) + len(acc_text.encode("utf-8")) > KIMI_MAX_PACKET_BYTES:
        raise SystemExit("Combined packet + acceptance JSON exceeds 64 KB for Kimi CLI argument transport.")
    wrapped = common.wrap_packet(preamble, packet, acceptance_text=acc_text, arbitration=args.arbitration)
    cmd = [binary, "--agent-file", str(agent), "--model", model, f"--prompt={wrapped}"]
    if use_repo_mode:
        cmd.extend(["--add-dir", str(repo_root)])

    report.parent.mkdir(parents=True, exist_ok=True)
    run_started = time.time()
    ctx_dir = None if use_repo_mode else tempfile.TemporaryDirectory(prefix="kimi-review-cwd-")
    try:
        work_cwd = repo_root if use_repo_mode else Path(ctx_dir.name)
        # Register in-flight BEFORE waiting for the Moonshot slot so finish/Stop always see queued reviewers,
        # while checking live quota INSIDE the acquired slot and releasing the slot BEFORE post-fingerprint/receipt I/O.
        with common.register_inflight_review(snapshot, report_path=report, session=args.session):
            with common.acquire_provider_slot(common.model_family(model), timeout=timeout):
                quota_repo = Path(snapshot["repo_root"]) if snapshot else resolved_repo
                five_hour_stop, week_stop, monthly_stop = common.resolve_quota_thresholds(
                    quota_repo, args.five_hour_stop, args.week_stop, args.monthly_stop,
                    confirmed_git_root=bool(snapshot),
                )
                limits = read_quota()
                for key, window in limits.items():
                    if key == "limit5h":
                        threshold = five_hour_stop
                    elif key == "limit7d":
                        threshold = week_stop
                    elif key in KNOWN_MONTHLY_WINDOWS:
                        threshold = monthly_stop
                    else:
                        raise SystemExit(f"Unknown Kimi quota window '{key}'; refusing to apply an assumed threshold.")
                    print(f"Kimi {key}: used {window['used_percent']:.1f}%, resets {window['resets_at']}", flush=True)
                    if window["used_percent"] >= threshold:
                        raise SystemExit(f"Kimi {key} reached the configured stop threshold ({threshold:g}%).")

                try:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    with os.fdopen(os.open(log, flags, 0o600), "w", encoding="utf-8") as errors:
                        returncode, stdout = run_kimi(cmd, work_cwd, errors, timeout)
                except subprocess.TimeoutExpired:
                    raise SystemExit(f"Kimi review timed out after {timeout} seconds. See the private log.") from None

            if returncode:
                common.append_debug_stdout(log, stdout)
                raise SystemExit(f"Kimi review failed (exit {returncode}). See the private log.")
            if not isinstance(stdout, str) or not stdout.strip():
                common.append_debug_stdout(log, stdout)
                raise SystemExit("Kimi returned an empty report; the review did not complete.")

            receipt = common.publish_review_result(
                snapshot,
                wrapper="kimi-review",
                model=model,
                tier=args.tier,
                report_path=report,
                log_path=log,
                report_text=stdout,
                started_at=run_started,
                arbitration=args.arbitration,
                stage=args.stage,
                mode=("repo-readonly" if use_repo_mode else "packet-only"),
                session=args.session,
                repo_path=(repo_root if use_repo_mode else None),
            )
    finally:
        if ctx_dir is not None:
            ctx_dir.cleanup()

    mode = "repo-readonly" if use_repo_mode else "packet-only"
    receipt_note = f", receipt={receipt.name}" if receipt else ""
    print(f"Kimi review completed with {model}, thinking {effort} ({args.tier}, {mode}{receipt_note}): {report}")


if __name__ == "__main__":
    main()
