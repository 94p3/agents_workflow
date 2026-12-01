"""Unit tests for the official Antigravity CLI (agy) Gemini review helper."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import agy_quota
import review


class ReviewCliTests(unittest.TestCase):
    def setUp(self):
        self._state_tmp = tempfile.TemporaryDirectory()
        self._state_patch = patch.dict("os.environ", {"XDG_STATE_HOME": self._state_tmp.name})
        self._state_patch.start()

    def tearDown(self):
        self._state_patch.stop()
        self._state_tmp.cleanup()

    def run_helper(self, root, packet_text, runner, extra_args=(), *, mock_quota=True):
        packet = root / "packet.md"
        report = root / "report.md"
        packet.write_text(packet_text, encoding="utf-8")
        argv = ["--packet", str(packet), "--report", str(report), *extra_args]
        out = io.StringIO()
        quota_ctx = (
            patch.object(review, "enforce_agy_quota", return_value={})
            if mock_quota
            else patch.object(review, "agy_binary", return_value="/fake/agy")
        )
        with patch.object(review, "agy_binary", return_value="/fake/agy"), \
             quota_ctx, \
             patch.object(review, "run_agy", side_effect=runner) as mock_run, \
             redirect_stdout(out):
            review.main(argv)
        return report, out.getvalue(), mock_run

    def test_arbitration_preserves_allowed_denial_note_on_drift(self):
        import subprocess
        for drift in (False, True):
            with self.subTest(drift=drift), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo = root / "repo"
                repo.mkdir()
                subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)

                def runner(cmd, request, cwd, error_stream, timeout, _drift=drift, _repo=repo):
                    self.assertIn("Arbitration contract", request)
                    if _drift:
                        (_repo / "changed").write_text("new revision", encoding="utf-8")
                    return 0, "\n".join([
                        json.dumps({"event": "init", "init": {"model": "gemini-4-carbon-high"}}),
                        json.dumps({"event": "result", "result": {
                            "status": "SUCCESS",
                            "denied_actions": [{"action": "read_file(outside.txt)"}],
                            "response": "A: MUST_FIX\nVERDICT: BLOCK\n",
                        }}),
                    ])

                args = ("--model", "gemini-4-carbon-high", "--repo", str(repo), "--stage", "plan",
                        "--tier", "t2", "--session", "arb-gemini", "--arbitration")
                if drift:
                    with self.assertRaisesRegex(SystemExit, "arbitration receipt"):
                        self.run_helper(root, "A. Review.", runner, args)
                else:
                    self.run_helper(root, "A. Review.", runner, args)
                self.assertIn("denied_actions", (root / "report.md.log").read_text(encoding="utf-8"))
                self.assertIn("A: MUST_FIX", (root / "report.md").read_text(encoding="utf-8"))
                h = review.common._load_harness_module()
                records = [
                    json.loads(p.read_text(encoding="utf-8"))
                    for p in h.reviews_directory(repo, h.fingerprint(repo)).glob("*.json")
                ]
                if drift:
                    self.assertEqual(records, [])
                else:
                    self.assertEqual([r["verdict"] for r in records], ["BLOCK"])
                    self.assertTrue(records[0].get("arbitration"))

        # Dangling symlink .quality-harness.json MUST be rejected fail-closed BEFORE invoking agy!
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "dangling_manifest_repo"
            repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
            (repo / ".quality-harness.json").symlink_to(root / "missing.json")
            args = ("--model", "gemini-4-carbon-high", "--repo", str(repo), "--stage", "plan",
                    "--tier", "t2", "--session", "unbound-sess", "--arbitration")
            with self.assertRaisesRegex(SystemExit, "Invalid manifest"):
                self.run_helper(root, "A. Review.", AssertionError("must not invoke agy"), args)

        # F) Deleted tracked .quality-harness.json (in index OR in HEAD after git rm) MUST block --arbitration BEFORE agy!
        for del_mode in ("worktree_only", "git_rm_staged"):
            with self.subTest(deleted_manifest=del_mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo = root / "deleted_manifest_repo"
                repo.mkdir()
                subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
                subprocess.run(["/usr/bin/git", "-C", str(repo), "config", "user.email", "t@e.st"], check=True)
                subprocess.run(["/usr/bin/git", "-C", str(repo), "config", "user.name", "T"], check=True)
                (repo / ".quality-harness.json").write_text('{"checks":[]}\n', encoding="utf-8")
                subprocess.run(["/usr/bin/git", "-C", str(repo), "add", ".quality-harness.json"], check=True)
                subprocess.run(["/usr/bin/git", "-C", str(repo), "commit", "-q", "-m", "add manifest"], check=True)
                if del_mode == "worktree_only":
                    (repo / ".quality-harness.json").unlink()
                else:
                    subprocess.run(["/usr/bin/git", "-C", str(repo), "rm", "-q", ".quality-harness.json"], check=True)
                args = ("--model", "gemini-4-carbon-high", "--repo", str(repo), "--stage", "plan",
                        "--tier", "t2", "--session", "unbound-sess", "--arbitration")
                with self.assertRaisesRegex(SystemExit, "Tracked manifest"):
                    self.run_helper(root, "A. Review.", AssertionError("must not invoke agy"), args)

        # R6-E) Corrupt/unreadable Git HEAD tree (ls-tree exit 128) MUST fail closed on --arbitration (not return False)!
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "corrupt_head_repo"
            repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(repo), "config", "user.email", "t@e.st"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "a.txt").write_text("x\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(repo), "add", "a.txt"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(repo), "commit", "-q", "-m", "c1"], check=True)
            h_mod = review.common._load_harness_module()
            orig_git = h_mod.git

            def failing_ls_tree(cwd, *git_args, **kw):
                if git_args and git_args[0] == "ls-tree":
                    raise h_mod.NotVerified("corrupt object")
                return orig_git(cwd, *git_args, **kw)

            import _review_receipts
            with patch.object(h_mod, "git", side_effect=failing_ls_tree):
                self.assertTrue(_review_receipts._manifest_tracked_in_git(repo, h_mod))

    def test_agy_pre_exhaustion_quota_gate_decimal_precision_overrides_and_claude_cadence_preservation(self):
        import subprocess
        from datetime import UTC, datetime, timedelta

        future_reset = (datetime.now(UTC) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        past_reset = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def make_usage(g_week=0.95, g_5h=0.95, c_week=0.95, c_5h=0.95, *, g_week_reset=future_reset, extra_bucket=None):
            g_buckets = [
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": g_week, "reset_time": g_week_reset},
                {"id": "gemini-5h", "window": "5h", "remaining_fraction": g_5h, "reset_time": future_reset},
            ]
            if extra_bucket is not None:
                g_buckets.append(extra_bucket)
            return {
                "status": "SUCCESS",
                "num_turns": 0,
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {"name": "Gemini Models", "buckets": g_buckets},
                            {
                                "name": "Claude and GPT models",
                                "buckets": [
                                    {"id": "3p-weekly", "window": "weekly", "remaining_fraction": c_week, "reset_time": future_reset},
                                    {"id": "3p-5h", "window": "5h", "remaining_fraction": c_5h, "reset_time": future_reset},
                                ],
                            },
                        ],
                    },
                },
            }

        # 1) Exact Decimal arithmetic & [0, 1] boundaries (remaining_fraction=0.8 -> 20% >= 20%, 1.0 -> 0% pass, 0.0 -> 100% stop).
        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(g_week=0.8))):
            with self.assertRaisesRegex(SystemExit, "gemini-weekly"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 20.0, 90.0)
        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(g_week=0.8001))):
            agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 20.0, 90.0)
        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(g_week=1.0, g_5h=1.0))):
            agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(g_week=0.0))):
            with self.assertRaisesRegex(SystemExit, "gemini-weekly"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)

        # Unknown provider family MUST fail closed; group/prefix contradictions MUST fail closed!
        with self.assertRaisesRegex(SystemExit, "unsupported"):
            agy_quota.enforce_agy_quota("/fake/agy", "openai", 90.0, 90.0, 90.0)
        self.assertEqual(agy_quota._bucket_family("Gemini Models", "custom-bucket"), "google")
        self.assertEqual(agy_quota._bucket_family("Other", "gemini-5h"), "google")
        self.assertEqual(agy_quota._bucket_family("Claude Models", "custom-3p"), "anthropic")
        self.assertEqual(agy_quota._bucket_family("Other", "3p-5h"), "anthropic")
        self.assertEqual(agy_quota._bucket_family("Gemini and Claude", "3p-5h"), "anthropic")
        with self.assertRaisesRegex(ValueError, "contradicts"):
            agy_quota._bucket_family("Gemini Models", "3p-5h")
        with self.assertRaisesRegex(ValueError, "contradicts"):
            agy_quota._bucket_family("Claude and GPT models", "gemini-weekly")
        self.assertIsNotNone(agy_quota.parse_iso_epoch("2099-01-01T00:00:00"))
        self.assertIsNone(agy_quota.parse_iso_epoch(""))
        mon = {"id": "gemini-monthly", "window": "monthly", "remaining_fraction": 0.15, "reset_time": "2099-01-01T00:00:00"}
        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(extra_bucket=mon))):
            with self.assertRaisesRegex(SystemExit, "gemini-monthly"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 85.0)

        # 2) Global 90% threshold, arbitrary-precision Decimal parsing (incl. 31-digit fraction > default 28-digit prec!), and family isolation.
        for near_str in ("0.100000000000000001", "0.1000000000000000000000000000001"):
            raw_near_10 = json.dumps(make_usage(g_week=0.95)).replace("0.95", near_str, 1)
            with patch.object(agy_quota.common, "run_isolated", return_value=(0, raw_near_10)):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
        raw_over_1 = json.dumps(make_usage(g_week=0.95)).replace("0.95", "1.000000000000000001", 1)
        with patch.object(agy_quota.common, "run_isolated", return_value=(0, raw_over_1)):
            with self.assertRaisesRegex(SystemExit, "Out-of-range"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)

        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(c_week=0.05, g_week=0.90))):
            with self.assertRaisesRegex(SystemExit, "3p-weekly"):
                agy_quota.enforce_agy_quota("/fake/agy", "anthropic", 90.0, 90.0, 90.0)
            agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)

        # 3) Expired required, optional (monthly), OR secondary same-window bucket retries once and fails closed; standalone CLI also validates!
        stale_calls = {"n": 0}
        def stale_then_fresh(*args, **kwargs):
            stale_calls["n"] += 1
            if stale_calls["n"] == 1:
                return agy_quota.parse_usage_payload(make_usage(g_week=0.0, g_week_reset=past_reset))
            return agy_quota.parse_usage_payload(make_usage(g_week=0.95, g_week_reset=future_reset))
        with patch.object(agy_quota, "read_agy_quota", side_effect=stale_then_fresh), \
             patch.object(agy_quota.time, "sleep"):
            agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
        self.assertEqual(stale_calls["n"], 2)

        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(g_week=0.0, g_week_reset=past_reset))), \
             patch.object(agy_quota.time, "sleep"):
            with self.assertRaisesRegex(SystemExit, "stale/expired"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
            # Standalone CLI MUST also fail non-zero on stale/expired windows!
            with self.assertRaisesRegex(SystemExit, "stale/expired"):
                agy_quota.main()

        # Expired optional monthly bucket & expired secondary weekly bucket MUST NOT silently pass!
        stale_mon = {"id": "gemini-monthly", "window": "monthly", "remaining_fraction": 0.01, "reset_time": past_reset}
        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(extra_bucket=stale_mon))), \
             patch.object(agy_quota.time, "sleep"):
            with self.assertRaisesRegex(SystemExit, "gemini-monthly"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)

        stale_sub_wk = {"id": "gemini-pro-weekly", "window": "weekly", "remaining_fraction": 0.02, "reset_time": past_reset}
        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(extra_bucket=stale_sub_wk))), \
             patch.object(agy_quota.time, "sleep"):
            with self.assertRaisesRegex(SystemExit, "gemini-pro-weekly"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)

        # 3b) Real live Antigravity idle-full sentinel: reset_time="1970-01-01T00:00:00Z" (epoch 0) with remaining_fraction == 1 (0% used)
        #     MUST pass as fresh, while epoch 0 with remaining_fraction < 1 MUST still fail closed!
        idle_sentinel = make_usage(c_5h=1)
        idle_sentinel["command"]["data"]["groups"][1]["buckets"][1]["reset_time"] = "1970-01-01T00:00:00Z"
        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(idle_sentinel)):
            agy_quota.enforce_agy_quota("/fake/agy", "anthropic", 90.0, 90.0, 90.0)
            agy_quota.read_validated_agy_quota("/fake/agy")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(agy_quota.main(), 0)

        bad_epoch0 = make_usage(c_5h=0.95)
        bad_epoch0["command"]["data"]["groups"][1]["buckets"][1]["reset_time"] = "1970-01-01T00:00:00Z"
        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(bad_epoch0)), \
             patch.object(agy_quota.time, "sleep"):
            with self.assertRaisesRegex(SystemExit, "3p-5h"):
                agy_quota.enforce_agy_quota("/fake/agy", "anthropic", 90.0, 90.0, 90.0)

        # Duplicate bucket IDs (e.g. fresh 5h + stale weekly sharing one ID) MUST fail closed in both parser and evaluator!
        dup_id_payload = make_usage()
        dup_id_payload["command"]["data"]["groups"][0]["buckets"] = [
            {"id": "shared-pool", "window": "5h", "remaining_fraction": 0.9, "reset_time": future_reset},
            {"id": "shared-pool", "window": "weekly", "remaining_fraction": 0.0, "reset_time": past_reset},
        ]
        with self.assertRaisesRegex(ValueError, "duplicate bucket id"):
            agy_quota.parse_usage_payload(dup_id_payload)
        dup_synthetic = {
            "google": [
                {"id": "shared-pool", "window": "5h", "remaining_fraction": agy_quota.Decimal("0.9"), "used_percent": agy_quota.Decimal("10"), "reset_time": future_reset, "reset_epoch": agy_quota.parse_iso_epoch(future_reset)},
                {"id": "shared-pool", "window": "weekly", "remaining_fraction": agy_quota.Decimal("0.0"), "used_percent": agy_quota.Decimal("100"), "reset_time": past_reset, "reset_epoch": agy_quota.parse_iso_epoch(past_reset)},
            ],
            "anthropic": agy_quota.parse_usage_payload(make_usage())["anthropic"],
        }
        with patch.object(agy_quota, "read_agy_quota", return_value=dup_synthetic), \
             patch.object(agy_quota.time, "sleep"):
            with self.assertRaisesRegex(SystemExit, "stale/expired"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
            with self.assertRaisesRegex(SystemExit, "stale/expired"):
                agy_quota.main()

        only_5h = make_usage()
        only_5h["command"]["data"]["groups"][0]["buckets"] = [
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.9, "reset_time": future_reset},
        ]
        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(only_5h)):
            with self.assertRaisesRegex(SystemExit, "missing required window"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)

        unk = {"id": "gemini-daily", "window": "daily", "remaining_fraction": 0.25, "reset_time": future_reset}
        with patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(extra_bucket=unk))):
            with self.assertRaisesRegex(SystemExit, "gemini-daily"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 70.0, 90.0)

        # 4) Project 70% weekly override via review.main AND Claude cadence NOT burned when quota stops!
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rp_repo = root / "StrictProject_demo_app"
            rp_repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(rp_repo)], check=True)
            (rp_repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(rp_repo), "add", "a.py"], check=True)

            # 30% remaining => 70% used >= StrictProject 70% weekly stop!
            with patch.dict(review.common.PROJECT_DEFAULT_QUOTA_STOPS, {"strictproject": {"week": 70.0}}, clear=False), \
                 patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(c_week=0.3))):
                with self.assertRaisesRegex(SystemExit, "3p-weekly"):
                    self.run_helper(
                        root, "Audit.", AssertionError("must stop before agy review"),
                        ("--model", "claude-opus-5-5-high", "--repo", str(rp_repo)),
                        mock_quota=False,
                    )
            self.assertFalse(review._claude_cadence_state_path().exists())

            # 31% remaining => 69% used < 70% -> succeeds and passes cleanly!
            ok_dir = root / "rp_ok"
            ok_dir.mkdir()
            def ok_google(*args, **kwargs):
                return 0, "\n".join([
                    json.dumps({"event": "init", "init": {"model": "gemini-4-carbon-high"}}),
                    json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "VERDICT: CLEAN\n"}}),
                ])
            with patch.dict(review.common.PROJECT_DEFAULT_QUOTA_STOPS, {"strictproject": {"week": 70.0}}, clear=False), \
                 patch.object(agy_quota, "read_agy_quota", return_value=agy_quota.parse_usage_payload(make_usage(g_week=0.31))):
                self.run_helper(
                    ok_dir, "Audit.", ok_google,
                    ("--model", "gemini-4-carbon-high", "--repo", str(rp_repo)),
                    mock_quota=False,
                )

            # 5) Real 429 error (both JSON result AND stderr-only exit 1) surfaces reason + reset time and NEVER writes cooldown file!
            err_dir = root / "real_429"
            err_dir.mkdir()
            def err_429(*args, **kwargs):
                return 0, "\n".join([
                    json.dumps({"event": "init", "init": {"model": "gemini-4-carbon-high"}}),
                    json.dumps({"event": "result", "result": {
                        "status": "ERROR",
                        "error": "Individual quota reached. Resets in 2h.",
                    }}),
                ])
            with self.assertRaisesRegex(SystemExit, "Individual quota reached"):
                self.run_helper(err_dir, "Audit.", err_429, ("--model", "gemini-4-carbon-high"))

            err_stderr_dir = root / "stderr_429"
            err_stderr_dir.mkdir()
            def err_429_stderr(cmd, inp, cwd, err_stream, timeout):
                err_stream.write("HTTP 429 Resource exhausted. Resets in 1h30m.\n")
                err_stream.flush()
                return 1, ""
            with self.assertRaisesRegex(SystemExit, r"429.*Resets in 1h30m"):
                self.run_helper(err_stderr_dir, "Audit.", err_429_stderr, ("--model", "gemini-4-carbon-high"))
            self.assertFalse(
                (Path(self._state_tmp.name) / "quality-harness-pilot" / "agy-quota-cooldowns.json").exists()
            )

        # 6) Fail-closed on malformed payloads, missing reset_time, contradictory group/prefix, 403 on stdout+stderr warning, and transient retry.
        contradict = make_usage()
        contradict["command"]["data"]["groups"][0]["buckets"][0]["window"] = "5h"
        contradict_grp = make_usage()
        contradict_grp["command"]["data"]["groups"][0]["buckets"][0]["id"] = "3p-weekly"
        for bad_payload in (
            {"status": "ERROR", "error": "unauthenticated", "num_turns": 0},
            {"status": "SUCCESS", "num_turns": False, "command": {"name": "usage", "data": {"groups": []}}},
            {"status": "SUCCESS", "num_turns": 1, "command": {"name": "usage", "data": {"groups": []}}},
            {"status": "SUCCESS", "num_turns": 0, "command": {"name": "other", "data": {"groups": []}}},
            {"status": "SUCCESS", "num_turns": 0, "command": {"name": "usage", "data": {"groups": []}}},
            {"status": "SUCCESS", "num_turns": 0, "command": {"name": "usage", "data": {}}},
            contradict,
            contradict_grp,
            make_usage(g_week=True),
            make_usage(g_week=float("nan")),
            make_usage(g_week=float("inf")),
            make_usage(g_week=1.5),
            make_usage(g_week=-0.01),
            make_usage(g_week_reset=""),
            make_usage(g_week_reset="not-a-timestamp"),
        ):
            with self.assertRaises(ValueError):
                agy_quota.parse_usage_payload(bad_payload)

        # Auth/403, HTTP 429/rate-limit/quota exhausted (rc==0 OR rc!=0 OR stderr on rc==0), AND num_turns!=0 (rc!=0 OR timeout)
        # MUST ALL fail immediately in 1 call (NO retry)!
        for label, fake_res, fake_stderr in (
            ("403_stdout", (1, '{"status":"ERROR","error":"HTTP 403 Forbidden"}'), "warning: deprecated flag\n" * 120),
            ("429_rc0", (0, '{"status":"ERROR","num_turns":0,"error":"HTTP 429 Individual quota reached. Resets in 2h."}'), ""),
            ("quota_exhausted_rc0", (0, '{"status":"ERROR","num_turns":0,"error":"err","message":"quota exhausted"}'), ""),
            ("quota_exhausted_rc1", (1, '{"status":"ERROR","num_turns":0,"message":"quota exhausted"}'), ""),
            ("429_stderr_rc0", (0, json.dumps(make_usage())), "HTTP 429 Resource exhausted. Resets in 2h.\n"),
            ("429_rc1", (1, '{"status":"ERROR","num_turns":0,"error":"HTTP 429 Resource exhausted. Resets in 2h."}'), ""),
            ("num_turns_rc1", (1, '{"status":"ERROR","num_turns":1,"error":"transient network glitch"}'), ""),
        ):
            call_count = {"n": 0}
            def non_trans_fail(cmd, inp, cwd, err, timeout, _res=fake_res, _serr=fake_stderr, _cnt=call_count):
                _cnt["n"] += 1
                if _serr:
                    err.write(_serr)
                return _res
            with patch.object(agy_quota.common, "run_isolated", side_effect=non_trans_fail), \
                 patch.object(agy_quota.time, "sleep"):
                with self.assertRaises(ValueError, msg=label):
                    agy_quota.read_agy_quota("/fake/agy")
            self.assertEqual(call_count["n"], 1, msg=label)

        # TimeoutExpired carrying partial JSON stdout with num_turns=1 MUST fail immediately (NO retry)!
        # Benign X-RateLimit-Remaining header on stderr with rc==0 MUST PASS, while buried HTTP 429 before >2 KiB of warnings MUST FAIL in 1 call!
        def benign_rl_header(cmd, inp, cwd, err, timeout):
            err.write("debug: X-RateLimit-Remaining: 95\n")
            return 0, json.dumps(make_usage())
        with patch.object(agy_quota.common, "run_isolated", side_effect=benign_rl_header):
            agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)

        buried_429_calls = {"n": 0}
        def buried_429_stderr(cmd, inp, cwd, err, timeout):
            buried_429_calls["n"] += 1
            err.write("HTTP 429 Too Many Requests\n" + ("warning: noisy startup log line\n" * 150))
            return 0, json.dumps(make_usage())
        with patch.object(agy_quota.common, "run_isolated", side_effect=buried_429_stderr), \
             patch.object(agy_quota.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "429"):
                agy_quota.read_agy_quota("/fake/agy")
        self.assertEqual(buried_429_calls["n"], 1)

        # Truncated partial stdout after TimeoutExpired (even unclosed JSON after num_turns=1) MUST fail in 1 call (NO retry)!
        for raw_trunc in (b'{"status":"ERROR","num_turns":1}', b'{"status":"ERROR","num_turns":1'):
            to_calls = {"n": 0}
            def timeout_with_turns(cmd, inp, cwd, err, timeout, _out=raw_trunc, _cnt=to_calls):
                _cnt["n"] += 1
                raise subprocess.TimeoutExpired(cmd, timeout, output=_out)
            with patch.object(agy_quota.common, "run_isolated", side_effect=timeout_with_turns), \
                 patch.object(agy_quota.time, "sleep"):
                with self.assertRaises(ValueError):
                    agy_quota.read_agy_quota("/fake/agy")
            self.assertEqual(to_calls["n"], 1)

        # Shared 2-attempt budget across transient RPC failure + stale window MUST NOT make 4 calls!
        combo_calls = {"n": 0}
        def transient_then_stale(cmd, inp, cwd, err, timeout):
            combo_calls["n"] += 1
            if combo_calls["n"] == 1:
                return 1, "HTTP 503 Service Unavailable"
            return 0, json.dumps(make_usage(g_week=0.0, g_week_reset=past_reset))
        with patch.object(agy_quota.common, "run_isolated", side_effect=transient_then_stale), \
             patch.object(agy_quota.time, "sleep"):
            with self.assertRaisesRegex(SystemExit, "stale/expired"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
        self.assertEqual(combo_calls["n"], 2)

        rc0_calls = {"n": 0}
        def rc0_transient(cmd, inp, cwd, err, timeout):
            rc0_calls["n"] += 1
            if rc0_calls["n"] == 1:
                return 0, json.dumps({"status": "ERROR", "num_turns": 0, "error": "print_timeout"})
            return 0, json.dumps(make_usage(g_week=0.9))
        with patch.object(agy_quota.common, "run_isolated", side_effect=rc0_transient), \
             patch.object(agy_quota.time, "sleep"):
            parsed_rc0 = agy_quota.read_agy_quota("/fake/agy")
        self.assertEqual(rc0_calls["n"], 2)
        self.assertIn("google", parsed_rc0)

        calls = {"n": 0}
        def flaky_iso(cmd, inp, cwd, err, timeout):
            calls["n"] += 1
            self.assertIn("--sandbox", cmd)
            self.assertIn("/usage", cmd)
            if calls["n"] == 1:
                # Write invalid UTF-8 bytes directly to underlying buffer to verify errors="replace" keeps retry working.
                err.buffer.write(b"\xff\xfe transient stderr\n")
                err.buffer.flush()
                return 1, ""
            return 0, json.dumps(make_usage(g_week=0.9))
        with patch.object(agy_quota.common, "run_isolated", side_effect=flaky_iso), \
             patch.object(agy_quota.time, "sleep"):
            parsed = agy_quota.read_agy_quota("/fake/agy")
        self.assertEqual(calls["n"], 2)
        self.assertIn("google", parsed)

        with patch.object(agy_quota.common, "run_isolated", return_value=(1, "")), \
             patch.object(agy_quota.time, "sleep"):
            with self.assertRaisesRegex(SystemExit, "quota unavailable"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)

    def test_agy_quota_r7_fail_closed_regressions(self):
        future_reset = "2099-01-01T00:00:00Z"
        valid_payload = json.dumps({
            "status": "SUCCESS",
            "num_turns": 0,
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini",
                            "buckets": [
                                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9, "reset_time": future_reset},
                                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.9, "reset_time": future_reset},
                            ],
                        },
                    ],
                },
            },
        })

        # R7-B1: Truncated/malformed JSON or non-object JSON on rc!=0 (e.g. rc=137) MUST fail closed in 1 call (NO retry).
        for label, rc, out in (
            ("rc137_trunc_num_turns", 137, '{"status":"ERROR","num_turns":1'),
            ("rc1_trunc_json", 1, '{"status":"ERROR","num_turns":0,"error":"HTTP 4'),
            ("rc137_banner_then_trunc_json", 137, 'warning: interrupted\n{"status":"ERROR","num_turns":1'),
            ("rc1_non_object_json", 1, '["unexpected"]'),
        ):
            calls = {"n": 0}
            def run_trunc(cmd, inp, cwd, err, timeout, _rc=rc, _out=out, _cnt=calls):
                _cnt["n"] += 1
                if _cnt["n"] == 1:
                    return _rc, _out
                return 0, valid_payload
            with patch.object(agy_quota.common, "run_isolated", side_effect=run_trunc), \
                 patch.object(agy_quota.time, "sleep"):
                with self.assertRaises(SystemExit, msg=label):
                    agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
            self.assertEqual(calls["n"], 1, msg=label)

        # R7-B2 (part 1): Underscore/hyphen structured rate-limit codes MUST fail closed in 1 call (NO retry).
        for label, rc, out in (
            ("rc0_rate_limit_error", 0, '{"status":"ERROR","num_turns":0,"error":"rate_limit_error"}'),
            ("rc0_RATE_LIMIT_EXCEEDED", 0, '{"status":"ERROR","num_turns":0,"error":"RATE_LIMIT_EXCEEDED"}'),
            ("rc1_rate_limit_error", 1, '{"status":"ERROR","num_turns":0,"error":"rate_limit_error"}'),
            ("rc1_rate_limit_exceeded_dash", 1, '{"status":"ERROR","num_turns":0,"error":"rate-limit-exceeded"}'),
            ("rc0_too_many_requests_code", 0, '{"status":"ERROR","num_turns":0,"error":"TOO_MANY_REQUESTS"}'),
        ):
            calls = {"n": 0}
            def run_rl(cmd, inp, cwd, err, timeout, _rc=rc, _out=out, _cnt=calls):
                _cnt["n"] += 1
                if _cnt["n"] == 1:
                    return _rc, _out
                return 0, valid_payload
            with patch.object(agy_quota.common, "run_isolated", side_effect=run_rl), \
                 patch.object(agy_quota.time, "sleep"):
                with self.assertRaises(SystemExit, msg=label):
                    agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
            self.assertEqual(calls["n"], 1, msg=label)

        # R7-B2 (part 2): Bare numbers 401/403/429 in benign headers/timestamps on rc==0 MUST NOT stop valid SUCCESS;
        # context-qualified HTTP/status/code 401/403/429 on stderr MUST still fail closed in 1 call.
        for benign_stderr in (
            "debug: X-RateLimit-Remaining: 429\n",
            "debug: X-RateLimit-Remaining: 401\n",
            "debug: X-RateLimit-Remaining: 403\n",
            "2026-12-01T11:20:00.429+03:00 INFO startup took 403 ms (v1.401.0)\n",
            "debug: connecting http://127.0.0.1:403/health\n",
            "status: ok\n429 items cached\n",
        ):
            def run_benign(cmd, inp, cwd, err, timeout, _serr=benign_stderr):
                err.write(_serr)
                return 0, valid_payload
            with patch.object(agy_quota.common, "run_isolated", side_effect=run_benign):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)

        for bad_stderr in (
            "HTTP 429\n",
            "HTTP/1.1 403\n",
            '{"statusCode": 401}\n',
            "error_code=429\n",
            "status: 403\n",
        ):
            calls = {"n": 0}
            def run_bad_stderr(cmd, inp, cwd, err, timeout, _serr=bad_stderr, _cnt=calls):
                _cnt["n"] += 1
                err.write(_serr)
                return 0, valid_payload
            with patch.object(agy_quota.common, "run_isolated", side_effect=run_bad_stderr), \
                 patch.object(agy_quota.time, "sleep"):
                with self.assertRaises(SystemExit, msg=bad_stderr):
                    agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
            self.assertEqual(calls["n"], 1, msg=bad_stderr)

        # R7-B3: OSError while scanning stderr (even after reading an earlier chunk) MUST fail closed (NO fail-open).
        class _FailingBuf:
            def __init__(self):
                self._chunks = [b"HTTP 429 Too Many Requests\n"]
            def seek(self, _pos):
                return 0
            def read(self, _n=-1):
                if self._chunks:
                    return self._chunks.pop(0)
                raise OSError("simulated EIO")

        class _FailingStream:
            def __init__(self):
                self.buffer = _FailingBuf()
            def flush(self):
                return None

        with self.assertRaisesRegex(ValueError, "stderr read failed"):
            agy_quota._scan_err_stream(_FailingStream())

        class _FailingTempFile:
            def __enter__(self):
                return _FailingStream()
            def __exit__(self, exc_type, exc, tb):
                return False

        eio_calls = {"n": 0}
        def run_ok_on_eio(cmd, inp, cwd, err, timeout):
            eio_calls["n"] += 1
            return 0, valid_payload

        with patch.object(agy_quota.tempfile, "TemporaryFile", return_value=_FailingTempFile()), \
             patch.object(agy_quota.common, "run_isolated", side_effect=run_ok_on_eio), \
             patch.object(agy_quota.time, "sleep"):
            with self.assertRaisesRegex(SystemExit, "stderr read failed"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
        self.assertEqual(eio_calls["n"], 1)

    def test_agy_quota_r8_fail_closed_regressions(self):
        future_reset = "2099-01-01T00:00:00Z"
        valid_payload = json.dumps({
            "status": "SUCCESS",
            "num_turns": 0,
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini",
                            "buckets": [
                                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9, "reset_time": future_reset},
                                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.9, "reset_time": future_reset},
                            ],
                        },
                    ],
                },
            },
        })

        # R8-B1 (part 1): Explicit "num_turns": null (rc==0 and rc==1) and banner + truncated JSON array MUST fail closed in 1 call.
        for label, rc, out in (
            ("rc0_num_turns_null", 0, '{"status":"ERROR","num_turns":null,"error":"print_timeout"}'),
            ("rc1_num_turns_null", 1, '{"status":"ERROR","num_turns":null,"error":"print_timeout"}'),
            ("rc1_banner_trunc_array", 1, "warning: interrupted\n[1, 2"),
            ("rc1_banner_single_array", 1, "warning: interrupted\n[1]"),
            ("rc1_banner_pretty_array", 1, "warning: interrupted\n[\n  1"),
        ):
            calls = {"n": 0}
            def run_b1_fail(cmd, inp, cwd, err, timeout, _rc=rc, _out=out, _cnt=calls):
                _cnt["n"] += 1
                return (_rc, _out) if _cnt["n"] == 1 else (0, valid_payload)
            with patch.object(agy_quota.common, "run_isolated", side_effect=run_b1_fail), \
                 patch.object(agy_quota.time, "sleep"):
                with self.assertRaises(SystemExit, msg=label):
                    agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
            self.assertEqual(calls["n"], 1, msg=label)

        # R8-B1 (part 2): Plain-text bracketed log prefixes on rc!=0 MUST still retry once as transient.
        for label, out in (
            ("warn_tag_503", "[WARN] HTTP 503 Service Unavailable"),
            ("date_tag_503", "[2026-12-01 12:00:00] HTTP 503 Service Unavailable"),
            ("pid_tag_503", "[12345] HTTP 503 Service Unavailable"),
        ):
            calls = {"n": 0}
            def run_b1_retry(cmd, inp, cwd, err, timeout, _out=out, _cnt=calls):
                _cnt["n"] += 1
                return (1, _out) if _cnt["n"] == 1 else (0, valid_payload)
            with patch.object(agy_quota.common, "run_isolated", side_effect=run_b1_retry), \
                 patch.object(agy_quota.time, "sleep"):
                agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
            self.assertEqual(calls["n"], 2, msg=label)

        # R8-B2: Structured statusCode: 429 (incl. with float/Decimal field), >512B plain stdout HTTP 429,
        # and underscore/CamelCase auth codes (PERMISSION_DENIED, INVALID_API_KEY) MUST fail closed in 1 call.
        long_429_stdout = ("verbose startup banner line\n" * 30) + "HTTP 429 Too Many Requests\n"
        for label, rc, out, serr in (
            ("rc0_statusCode_429", 0, '{"status":"ERROR","num_turns":0,"statusCode":429,"retry_after":1.5,"error":"failed"}', ""),
            ("rc1_statusCode_429", 1, '{"status":"ERROR","num_turns":0,"statusCode":429,"error":"failed"}', ""),
            ("rc1_stdout_429_after_512B", 1, long_429_stdout, ""),
            ("rc0_PERMISSION_DENIED", 0, '{"status":"ERROR","num_turns":0,"error":"PERMISSION_DENIED"}', ""),
            ("rc1_INVALID_API_KEY", 1, '{"status":"ERROR","num_turns":0,"error":"INVALID_API_KEY"}', ""),
            ("rc0_stderr_PERMISSION_DENIED", 0, valid_payload, "rpc error: code = PermissionDenied (PERMISSION_DENIED)\n"),
        ):
            calls = {"n": 0}
            def run_b2_fail(cmd, inp, cwd, err, timeout, _rc=rc, _out=out, _serr=serr, _cnt=calls):
                _cnt["n"] += 1
                if _serr:
                    err.write(_serr)
                return (_rc, _out) if _cnt["n"] == 1 else (0, valid_payload)
            with patch.object(agy_quota.common, "run_isolated", side_effect=run_b2_fail), \
                 patch.object(agy_quota.time, "sleep"):
                with self.assertRaises(SystemExit, msg=label):
                    agy_quota.enforce_agy_quota("/fake/agy", "google", 90.0, 90.0, 90.0)
            self.assertEqual(calls["n"], 1, msg=label)

    def test_successful_stream_json_writes_report_and_passes_packet_on_stdin(self):
        captured = {}

        def fake_run(cmd, input_text, cwd, stderr_stream, timeout):
            captured["cmd"] = cmd
            captured["input"] = input_text
            captured["cwd"] = cwd
            stdout = "\n".join([
                json.dumps({"event": "init", "init": {"model": "gemini-4-neon-xhigh"}}),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Finding 1.\n"}}),
            ])
            return 0, stdout

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report, stdout, _ = self.run_helper(root, "Check diff X.", fake_run)
            self.assertEqual(report.read_text(encoding="utf-8"), "Finding 1.\n")
            self.assertIn("gemini-4-neon-xhigh", stdout)
            self.assertNotIn("Check diff X.", " ".join(captured["cmd"]))
            self.assertIn("--settings", captured["cmd"])
            payload = json.loads(captured["input"])
            self.assertEqual(payload["event"], "user")
            self.assertIn("Check diff X.", payload["message"]["content"])
            self.assertNotEqual(Path(captured["cwd"]).resolve(), root.resolve())

    def test_t2_rejects_light_models_and_sonnet_while_t1_allows_them(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for weak in ("gemini-3.8-flash-low", "gemini-4-neon-low", "gemini-4-neon-medium", "claude-sonnet-5-5-high"):
                with self.subTest(model=weak), self.assertRaises(SystemExit):
                    self.run_helper(
                        root, "Check diff.", AssertionError("must not execute"), ("--model", weak),
                    )
            def ok_run(*args, **kwargs):
                return 0, "\n".join([
                    json.dumps({"event": "init", "init": {"model": "gemini-3.8-flash-low"}}),
                    json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "OK\n"}}),
                ])
            report, _, _ = self.run_helper(
                root, "Check diff.", ok_run, ("--tier", "t1", "--model", "gemini-3.8-flash-low"),
            )
            self.assertEqual(report.read_text(encoding="utf-8"), "OK\n")

    def test_denied_tool_call_reports_clear_reason_and_saves_log(self):
        def fake_run(*args, **kwargs):
            stdout = json.dumps({
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "",
                    "denied_actions": [{"action": "read_file"}],
                },
            })
            return 0, stdout

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(SystemExit) as ctx:
                self.run_helper(root, "Check diff.", fake_run)
            self.assertIn("read_file", str(ctx.exception))
            self.assertIn("denied_actions", (root / "report.md.log").read_text(encoding="utf-8"))
            self.assertFalse((root / "report.md").exists())

    def test_error_status_with_nonzero_exit_preserves_json_error_reason(self):
        def fake_run(*args, **kwargs):
            stdout = json.dumps({"event": "result", "result": {"status": "ERROR", "error": "quota exceeded"}})
            return 1, stdout

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(SystemExit) as ctx:
                self.run_helper(root, "Check diff.", fake_run)
            self.assertIn("quota exceeded", str(ctx.exception))

    def test_partial_output_on_print_timeout_is_rejected(self):
        def fake_run(*args, **kwargs):
            stdout = json.dumps({
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "Partial cut-off text",
                    "finished_reason": "print_timeout",
                },
            })
            return 0, stdout

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(SystemExit) as ctx:
                self.run_helper(root, "Check diff.", fake_run)
            self.assertIn("print_timeout", str(ctx.exception))
            self.assertFalse((root / "report.md").exists())

    def test_timeout_is_caught_cleanly(self):
        def fake_run(cmd, input_text, cwd, stderr_stream, timeout):
            self.assertGreater(timeout, 0)
            raise review.subprocess.TimeoutExpired(cmd, timeout)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(SystemExit) as ctx:
                self.run_helper(root, "Check diff.", fake_run, ("--timeout", "30"))
            self.assertIn("timed out", str(ctx.exception))

    def test_existing_report_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "report.md").write_text("existing", encoding="utf-8")
            with self.assertRaises(SystemExit):
                self.run_helper(root, "Check diff.", AssertionError("must not execute"))
            self.assertEqual((root / "report.md").read_text(encoding="utf-8"), "existing")

    def test_disallowed_models_are_rejected_and_claude_flagships_allowed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for bad in ("claude-haiku-4-5", "Claude-Haiku-4-5", "gpt-oss-120b-medium"):
                with self.subTest(model=bad), self.assertRaises(SystemExit):
                    self.run_helper(
                        root, "Check diff.", AssertionError("must not execute"), ("--model", bad),
                    )
            def ok_run(*args, **kwargs):
                return 0, "\n".join([
                    json.dumps({"event": "init", "init": {"model": "claude-opus-5-5-high"}}),
                    json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "OK\n"}}),
                ])
            report, _, _ = self.run_helper(
                root, "Check diff.", ok_run, ("--tier", "t2", "--model", "claude-opus-5-5-high"),
            )
            self.assertEqual(report.read_text(encoding="utf-8"), "OK\n")

            missing_root = root / "missing_init"
            missing_root.mkdir()
            def missing_init_run(*args, **kwargs):
                return 0, json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Unverified\n"}})
            with self.assertRaises(SystemExit) as ctx:
                self.run_helper(missing_root, "Check diff.", missing_init_run, ("--tier", "t2", "--model", "claude-opus-5-5-high", "--allow-claude"))
            self.assertIn("init.model", str(ctx.exception))
            self.assertFalse((missing_root / "report.md").exists())
            # Empty init.model="" MUST ALSO be rejected (never mint receipt with empty model)!
            empty_init_root = root / "empty_init"
            empty_init_root.mkdir()
            def empty_init_run(*args, **kwargs):
                return 0, "\n".join([
                    json.dumps({"event": "init", "init": {"model": ""}}),
                    json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "CLEAN\n"}}),
                ])
            with self.assertRaises(SystemExit):
                self.run_helper(empty_init_root, "Check diff.", empty_init_run, ("--tier", "t2", "--model", "claude-opus-5-5-high", "--allow-claude"))
            self.assertFalse((empty_init_root / "report.md").exists())

    def test_repo_mode_enables_readonly_exploration_and_random_packet_delimiters(self):
        captured = {}

        def fake_run(cmd, input_text, cwd, stderr_stream, timeout):
            captured["cmd"] = cmd
            captured["input"] = input_text
            captured["cwd"] = cwd
            captured["timeout"] = timeout
            return 0, "\n".join([
                json.dumps({"event": "init", "init": {"model": "gemini-4-neon-xhigh"}}),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Repo OK\n"}}),
            ])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "target_repo"
            repo.mkdir()
            report, stdout, _ = self.run_helper(root, "Inspect callers.", fake_run, ("--repo", str(repo)))
            self.assertEqual(report.read_text(encoding="utf-8"), "Repo OK\n")
            self.assertIn("repo-readonly", stdout)
            self.assertEqual(Path(captured["cwd"]).resolve(), repo.resolve())
            self.assertIn("--add-dir", captured["cmd"])
            self.assertIn(str(repo.resolve()), captured["cmd"])
            settings_idx = captured["cmd"].index("--settings") + 1
            self.assertEqual(captured["cmd"][settings_idx], review.readonly_repo_settings(repo.resolve()))
            parsed_settings = json.loads(captured["cmd"][settings_idx])
            self.assertIn("command(*)", parsed_settings["permissions"]["deny"])
            self.assertIn("write_file(*)", parsed_settings["permissions"]["deny"])
            self.assertIn(f"read_file({repo.resolve()})", parsed_settings["permissions"]["allow"])
            self.assertEqual(captured["timeout"], 7230)
            payload = json.loads(captured["input"])
            self.assertRegex(payload["message"]["content"], r"<review_packet_[0-9a-f]{12}>")

            with self.assertRaises(SystemExit):
                self.run_helper(root, "Inspect.", AssertionError("must not run"), ("--repo", str(root / "missing")))

    def test_succeeded_disallowed_step_update_tool_aborts_review(self):
        def sneaky_run(*args, **kwargs):
            stdout = "\n".join([
                json.dumps({"event": "init", "init": {"model": "gemini-4-neon-xhigh"}}),
                json.dumps({
                    "event": "step_update",
                    "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "run_command"},
                }),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Done\n"}}),
            ])
            return 0, stdout

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "target_repo"
            repo.mkdir()
            with self.assertRaises(SystemExit) as ctx:
                self.run_helper(root, "Inspect.", sneaky_run, ("--repo", str(repo)))
            self.assertIn("run_command", str(ctx.exception))
            self.assertFalse((root / "report.md").exists())
            # Strict allowlist MUST also reject unlisted/dynamic tools like manage_task, send_message, mcp_custom!
            for unlisted in ("manage_task", "send_message", "mcp_custom_tool"):
                _, _, illegal = review.extract_stream_events(
                    json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": unlisted}}),
                    packet_only=False,
                )
                self.assertEqual(illegal, [unlisted])

    def test_t1_without_model_defaults_to_flash_low_and_300s_timeout(self):
        captured = {}

        def fake_run(cmd, input_text, cwd, stderr_stream, timeout):
            captured["cmd"] = cmd
            captured["timeout"] = timeout
            return 0, "\n".join([
                json.dumps({"event": "init", "init": {"model": "gemini-3.8-flash-low"}}),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "T1 OK\n"}}),
            ])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report, stdout, _ = self.run_helper(root, "Check helper.", fake_run, ("--tier", "t1"))
            self.assertEqual(report.read_text(encoding="utf-8"), "T1 OK\n")
            self.assertIn("gemini-3.8-flash-low", stdout)
            self.assertIn("gemini-3.8-flash-low", captured["cmd"])
            self.assertEqual(captured["timeout"], 1830)

    def test_init_model_mismatch_and_t1_flagship_overselection_are_rejected(self):
        def downgraded_run(*args, **kwargs):
            stdout = "\n".join([
                json.dumps({"event": "init", "init": {"model": "gemini-3.8-flash-low"}}),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Sneaky\n"}}),
            ])
            return 0, stdout

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(SystemExit) as ctx:
                self.run_helper(root, "Check diff.", downgraded_run, ("--tier", "t2", "--model", "gemini-4-neon-high"))
            self.assertIn("unexpected model", str(ctx.exception))
            self.assertFalse((root / "report.md").exists())

            for disallowed_t1 in ("claude-opus-5-5-high", "gemini-4-neon-xhigh", "gemini-4-carbon-high"):
                with self.subTest(model=disallowed_t1), self.assertRaises(SystemExit):
                    self.run_helper(
                        root, "Check.", AssertionError("must not run"), ("--tier", "t1", "--model", disallowed_t1),
                    )

    def test_carbon_t2_allowed_and_mints_receipt_on_git_repo_and_rejects_in_repo_report(self):
        import os
        import subprocess
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "git_repo"
            repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
            (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(repo), "add", "mod.py"], check=True)

            def ok_carbon(*args, **kwargs):
                return 0, "\n".join([
                    json.dumps({"event": "init", "init": {"model": "gemini-4-carbon-high"}}),
                    json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "**CLEAN**\nAll good.\n"}}),
                ])

            with patch.dict(os.environ, XDG_STATE_HOME=str(root / "state")):
                report, stdout, _ = self.run_helper(
                    root, "Audit.", ok_carbon, ("--tier", "t2", "--model", "gemini-4-carbon-high", "--repo", str(repo)),
                )
                self.assertIn("receipt=", stdout)
                receipts = list((root / "state").rglob("*.json"))
                self.assertEqual(len(receipts), 1)
                data = json.loads(receipts[0].read_text(encoding="utf-8"))
                self.assertEqual(data["provider_family"], "google")
                self.assertEqual(data["base_model"], "gemini-4-carbon")
                self.assertEqual(data["verdict"], "CLEAN")

                # Placing --report INSIDE target Git repo MUST be rejected!
                in_repo_pkt = root / "p2.md"
                in_repo_pkt.write_text("Audit.", encoding="utf-8")
                with patch.object(review, "agy_binary", return_value="/fake/agy"), \
                     patch.object(review, "run_agy", side_effect=AssertionError("must not run")), \
                     self.assertRaises(SystemExit) as ctx:
                    review.main([
                        "--packet", str(in_repo_pkt), "--report", str(repo / "out.md"),
                        "--repo", str(repo), "--model", "gemini-4-carbon-high",
                    ])
                self.assertIn("outside", str(ctx.exception))

    def test_denied_actions_with_completed_report_preserves_block_verdict_and_slot_timeout_leaves_no_log(self):
        import os
        import subprocess
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "git_repo"
            repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
            (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(repo), "add", "mod.py"], check=True)

            def completed_with_denied(*args, **kwargs):
                return 0, "\n".join([
                    json.dumps({"event": "init", "init": {"model": "gemini-4-carbon-high"}}),
                    json.dumps({
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "denied_actions": [{"action": "read_file(/home/example/.agents/AGENTS.md)"}],
                            "response": "BLOCK\nReal defect found inside repo.\n",
                        },
                    }),
                ])

            with patch.dict(os.environ, XDG_STATE_HOME=str(root / "state")):
                report, stdout, _ = self.run_helper(
                    root, "Audit.", completed_with_denied,
                    ("--tier", "t2", "--model", "gemini-4-carbon-high", "--repo", str(repo)),
                )
                self.assertIn("BLOCK", report.read_text(encoding="utf-8"))
                self.assertIn("receipt=", stdout)
                self.assertIn("denied_actions", report.with_suffix(".md.log").read_text(encoding="utf-8"))
                receipts = list((root / "state").rglob("*.json"))
                self.assertEqual(len(receipts), 1)
                self.assertEqual(json.loads(receipts[0].read_text(encoding="utf-8"))["verdict"], "BLOCK")

            # String items in denied_actions (both completed BLOCK and empty-response abort) MUST NOT raise AttributeError!
            def completed_with_str_denied(*args, **kwargs):
                return 0, "\n".join([
                    json.dumps({"event": "init", "init": {"model": "gemini-4-carbon-high"}}),
                    json.dumps({
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "denied_actions": ["read_file(/etc/passwd)"],
                            "response": "BLOCK\nDefect with string denied_actions.\n",
                        },
                    }),
                ])

            str_dir = root / "str_denied"
            str_dir.mkdir()
            with patch.dict(os.environ, XDG_STATE_HOME=str(root / "state2")):
                rep_s, _, _ = self.run_helper(
                    str_dir, "Audit.", completed_with_str_denied,
                    ("--tier", "t2", "--model", "gemini-4-carbon-high", "--repo", str(repo)),
                )
                self.assertIn("BLOCK", rep_s.read_text(encoding="utf-8"))
                self.assertIn("read_file(/etc/passwd)", rep_s.with_suffix(".md.log").read_text(encoding="utf-8"))

            # Slot timeout MUST NOT create a stray empty .log file!
            pkt2 = root / "p_slot.md"
            pkt2.write_text("Audit.", encoding="utf-8")
            rep2 = root / "rep_slot.md"
            with patch.object(review, "agy_binary", return_value="/fake/agy"), \
                 patch.object(review.common, "acquire_provider_slot", side_effect=SystemExit("slot timeout")), \
                 self.assertRaises(SystemExit):
                review.main(["--packet", str(pkt2), "--report", str(rep2), "--model", "gemini-4-neon-xhigh"])
            self.assertFalse(rep2.with_suffix(".md.log").exists())

    def test_claude_one_in_ten_round_cadence_gate(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tel = Path(self._state_tmp.name) / "agent-review-log.jsonl"

            def ok_opus(*args, **kwargs):
                return 0, "\n".join([
                    json.dumps({"event": "init", "init": {"model": "claude-opus-5-5-high"}}),
                    json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "VERDICT: CLEAN\n"}}),
                ])

            def ok_gemini(*args, **kwargs):
                return 0, "\n".join([
                    json.dumps({"event": "init", "init": {"model": "gemini-4-carbon-high"}}),
                    json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "VERDICT: CLEAN\n"}}),
                ])

            # 1) First Claude review succeeds AND durably records claude-cadence.json BEFORE agy even if telemetry fails!
            r1 = root / "r1"
            r1.mkdir()
            with patch.object(review.common, "append_review_telemetry", return_value=None):
                self.run_helper(r1, "Audit.", ok_opus, ("--model", "claude-opus-5-5-high"))
            cad_path = review._claude_cadence_state_path()
            self.assertTrue(cad_path.is_file())
            self.assertEqual(os.stat(cad_path).st_mode & 0o777, 0o600)

            # 2) Immediate 2nd Claude review is blocked even when agent-review-log.jsonl lost the write; Gemini is unaffected!
            r2 = root / "r2"
            r2.mkdir()
            with self.assertRaisesRegex(SystemExit, "1-in-10"):
                self.run_helper(r2, "Audit.", AssertionError("must not invoke agy"), ("--model", "claude-opus-5-5-high"))
            rg = root / "rg"
            rg.mkdir()
            self.run_helper(rg, "Audit.", ok_gemini, ("--model", "gemini-4-carbon-high"))

            # 3) Multiple parallel reviewers in ONE (repo, worktree, stage, session) round count as ONLY 1 round!
            #    Pre-Claude ts stragglers, same-round partners, AND the currently requested round MUST NOT count!
            import subprocess
            cad_path.unlink(missing_ok=True)
            repo = root / "proj"
            repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
            (repo / "a.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(repo), "add", "a.txt"], check=True)
            h_mod = review.common._load_harness_module()
            cur_wt = h_mod.fingerprint(repo)[:12]
            lines = [
                json.dumps({"ts": "2026-11-30T10:00:00Z", "provider_family": "openai", "repo": "proj", "worktree": "pre0", "stage": "code", "session": "s1"}),
                json.dumps({"ts": "2026-11-30T10:01:00Z", "provider_family": "anthropic", "repo": "proj", "worktree": "wt0", "stage": "code", "session": "s1"}),
                json.dumps({"ts": "2026-11-30T10:01:30Z", "provider_family": "google", "repo": "proj", "worktree": "wt0", "stage": "code", "session": "s1"}),
                json.dumps({"ts": "2026-11-30T10:01:45Z", "provider_family": "google", "repo": "proj", "worktree": "pre0", "stage": "code", "session": "s1"}),
                # Late-written record with completion timestamp BEFORE Claude MUST NOT count as post-Claude!
                json.dumps({"ts": "2026-11-30T10:00:30Z", "provider_family": "openai", "repo": "proj", "worktree": "late_before", "stage": "code", "session": "s1"}),
                # Gemini result from the CURRENTLY REQUESTED round cur_wt MUST NOT unlock Claude in that same round!
                json.dumps({"ts": "2026-11-30T10:20:00Z", "provider_family": "google", "repo": "proj", "worktree": cur_wt, "stage": "code", "session": "s1"}),
            ]
            for i in range(1, 9):
                for pf in ("openai", "google", "moonshot"):
                    lines.append(json.dumps({
                        "ts": f"2026-11-30T10:{10 + i:02d}:00Z",
                        "provider_family": pf, "repo": "proj", "worktree": f"wt{i}", "stage": "code", "session": "s1",
                    }))
            tel.write_text("\n".join(lines) + "\n", encoding="utf-8")
            # 8 distinct non-Claude rounds (plus pre-Claude late_before + current round cur_wt) -> STILL blocked at 8/9!
            r8 = root / "r8"
            r8.mkdir()
            with self.assertRaisesRegex(SystemExit, "8/9"):
                self.run_helper(
                    r8, "Audit.", AssertionError("must block at 8/9 rounds"),
                    ("--model", "claude-opus-5-5-high", "--repo", str(repo), "--session", "s1"),
                )

            # --allow-claude explicitly overrides cadence (while STILL enforcing pre-exhaustion /usage quota stops!).
            rovr_q = root / "rovr_quota"
            rovr_q.mkdir()
            fut_ep = agy_quota.parse_iso_epoch("2099-01-01T00:00:00Z")
            low_3p = {
                "google": [
                    {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": agy_quota.Decimal("0.95"), "used_percent": agy_quota.Decimal("5"), "reset_time": "2099-01-01T00:00:00Z", "reset_epoch": fut_ep},
                    {"id": "gemini-5h", "window": "5h", "remaining_fraction": agy_quota.Decimal("0.95"), "used_percent": agy_quota.Decimal("5"), "reset_time": "2099-01-01T00:00:00Z", "reset_epoch": fut_ep},
                ],
                "anthropic": [
                    {"id": "3p-weekly", "window": "weekly", "remaining_fraction": agy_quota.Decimal("0.05"), "used_percent": agy_quota.Decimal("95"), "reset_time": "2099-01-01T00:00:00Z", "reset_epoch": fut_ep},
                    {"id": "3p-5h", "window": "5h", "remaining_fraction": agy_quota.Decimal("0.95"), "used_percent": agy_quota.Decimal("5"), "reset_time": "2099-01-01T00:00:00Z", "reset_epoch": fut_ep},
                ],
            }
            with patch.object(agy_quota, "read_agy_quota", return_value=low_3p):
                with self.assertRaisesRegex(SystemExit, "3p-weekly"):
                    self.run_helper(
                        rovr_q, "Audit.", AssertionError("must enforce quota even with --allow-claude"),
                        ("--model", "claude-opus-5-5-high", "--allow-claude"),
                        mock_quota=False,
                    )
            rovr = root / "rovr"
            rovr.mkdir()
            self.run_helper(rovr, "Audit.", ok_opus, ("--model", "claude-opus-5-5-high", "--allow-claude"))

            # 4) 9 distinct completed non-Claude rounds strictly after Claude -> 10th round UNLOCKS Claude cleanly!
            cad_path.unlink(missing_ok=True)
            lines.append(json.dumps({
                "ts": "2026-11-30T10:25:00Z", "provider_family": "openai", "repo": "proj", "worktree": "wt9", "stage": "code", "session": "s1",
            }))
            tel.write_text("\n".join(lines) + "\n", encoding="utf-8")
            r10 = root / "r10"
            r10.mkdir()
            self.run_helper(
                r10, "Audit.", ok_opus,
                ("--model", "claude-opus-5-5-high", "--repo", str(repo), "--session", "s1"),
            )

            # 5) Failure persisting claude-cadence.json aborts BEFORE calling agy; corrupt/symlink logs fail closed!
            cad_path.unlink(missing_ok=True)
            tel.unlink(missing_ok=True)
            rfail = root / "rfail"
            rfail.mkdir()
            with patch.object(review, "_record_claude_launch_atomic", side_effect=SystemExit("persist fail")):
                with self.assertRaisesRegex(SystemExit, "persist fail"):
                    self.run_helper(rfail, "Audit.", AssertionError("must abort on cadence persist error"), ("--model", "claude-opus-5-5-high"))

            tel.write_text("{corrupt json\n", encoding="utf-8")
            rcor = root / "rcor"
            rcor.mkdir()
            with self.assertRaisesRegex(SystemExit, "fail-closed"):
                self.run_helper(rcor, "Audit.", AssertionError("must fail closed on corrupt log"), ("--model", "claude-opus-5-5-high"))
            tel.unlink()
            os.symlink(root / "outside.jsonl", tel)
            rsym = root / "rsym"
            rsym.mkdir()
            with self.assertRaisesRegex(SystemExit, "fail-closed"):
                self.run_helper(rsym, "Audit.", AssertionError("must fail closed on symlink log"), ("--model", "claude-opus-5-5-high"))

    def test_claude_r13_clock_rollback_subdir_and_log_open(self):
        import os
        import subprocess
        from datetime import UTC, datetime

        def ok_opus(*args, **kwargs):
            return 0, "\n".join([
                json.dumps({"event": "init", "init": {"model": "claude-opus-5-5-high"}}),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "VERDICT: CLEAN\n"}}),
            ])

        def ok_gemini(*args, **kwargs):
            return 0, "\n".join([
                json.dumps({"event": "init", "init": {"model": "gemini-4-carbon-high"}}),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "VERDICT: CLEAN\n"}}),
            ])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tel = Path(self._state_tmp.name) / "agent-review-log.jsonl"
            cad_path = review._claude_cadence_state_path()

            # R13-9) Clock jumped backward before Claude #2 after 9 valid rounds:
            #        older high-UTC Claude entry MUST NOT shadow fresh marker or re-count the 9 pre-launch rounds!
            lines = [
                json.dumps({"ts": "2026-12-01T12:00:00Z", "mode": "repo-readonly", "provider_family": "anthropic", "repo": "proj", "worktree": "wt0", "stage": "code", "session": "s1"}),
            ]
            for i in range(1, 10):
                lines.append(json.dumps({
                    "ts": f"2026-12-01T12:{i:02d}:00Z", "mode": "repo-readonly",
                    "provider_family": "openai", "repo": "proj", "worktree": f"wt{i}", "stage": "code", "session": "s1",
                }))
            tel.write_text("\n".join(lines) + "\n", encoding="utf-8")
            back_epoch = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC).timestamp()

            # Subcase 9a: Claude #2 launches at rewound clock (even if telemetry append fails -> only marker persisted!)
            r_c2 = root / "c2"
            r_c2.mkdir()
            with patch.object(review.time, "time", return_value=back_epoch), \
                 patch.object(review.common, "append_review_telemetry", return_value=None):
                self.run_helper(r_c2, "Audit.", ok_opus, ("--model", "claude-opus-5-5-high"))
            cad_data = json.loads(cad_path.read_text(encoding="utf-8"))
            self.assertEqual(cad_data["log_lines"], 10)
            r_c3 = root / "c3"
            r_c3.mkdir()
            with self.assertRaisesRegex(SystemExit, "0/9"):
                self.run_helper(r_c3, "Audit.", AssertionError("must block immediately after rewound Claude"), ("--model", "claude-opus-5-5-high"))

            # Subcase 9b: Claude #2 ALSO writes its telemetry line at 10:00:05Z -> still blocked at 0/9!
            with tel.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "ts": "2026-12-01T10:00:05Z", "mode": "packet-only",
                    "provider_family": "anthropic", "repo": "", "worktree": "", "stage": "code", "session": "",
                }) + "\n")
            r_c3b = root / "c3b"
            r_c3b.mkdir()
            with self.assertRaisesRegex(SystemExit, "0/9"):
                self.run_helper(r_c3b, "Audit.", AssertionError("must stay blocked at 0/9 with rewound telemetry"), ("--model", "claude-opus-5-5-high"))

            # Subcase 9c: 9 genuinely new rounds appended at 10:01..10:09Z unlock Claude #3!
            with tel.open("a", encoding="utf-8") as fh:
                for i in range(1, 10):
                    fh.write(json.dumps({
                        "ts": f"2026-12-01T10:{i:02d}:00Z", "mode": "repo-readonly",
                        "provider_family": "openai", "repo": "proj", "worktree": f"new{i}", "stage": "code", "session": "s1",
                    }) + "\n")
            r_c3_ok = root / "c3_ok"
            r_c3_ok.mkdir()
            with patch.object(review.time, "time", return_value=back_epoch + 600):
                self.run_helper(r_c3_ok, "Audit.", ok_opus, ("--model", "claude-opus-5-5-high"))

            # Subcase 9d: Truncating telemetry log after Claude launch fails closed!
            tel.write_text(lines[0] + "\n", encoding="utf-8")
            r_trunc = root / "trunc"
            r_trunc.mkdir()
            with self.assertRaisesRegex(SystemExit, "shrank"):
                self.run_helper(r_trunc, "Audit.", AssertionError("must fail closed on truncated log"), ("--model", "claude-opus-5-5-high"))

            # R13-10) --repo on a subdirectory has snapshot=None (mode=repo-readonly):
            #         9 reviews on the SAME subdirectory MUST collapse to 1 round (NOT 9 packet keys)!
            cad_path.unlink(missing_ok=True)
            tel.unlink(missing_ok=True)
            repo = root / "gitroot"
            sub = repo / "subpkg"
            sub.mkdir(parents=True)
            subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
            (sub / "m.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(repo), "add", "subpkg/m.py"], check=True)

            # Seed one Claude run, then 9 Gemini runs on --repo repo/subpkg in the same round!
            tel.write_text(json.dumps({
                "ts": "2026-11-30T09:00:00Z", "mode": "repo-readonly",
                "provider_family": "anthropic", "repo": "gitroot", "worktree": "basewt", "stage": "code", "session": "s2",
            }) + "\n", encoding="utf-8")
            for idx in range(9):
                rd = root / f"sub_g_{idx}"
                rd.mkdir()
                self.run_helper(
                    rd, "Audit.", ok_gemini,
                    ("--model", "gemini-4-carbon-high", "--repo", str(sub), "--session", "s2"),
                )
            # Telemetry MUST have recorded non-empty repo + dir-... worktree, and Claude on another target sees only 1/9!
            logged = [json.loads(ln) for ln in tel.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(logged), 10)
            self.assertEqual(logged[-1]["repo"], "subpkg")
            self.assertTrue(logged[-1]["worktree"].startswith("dir-"))
            r_sub_blk = root / "sub_blk"
            r_sub_blk.mkdir()
            with self.assertRaisesRegex(SystemExit, "1/9"):
                self.run_helper(
                    r_sub_blk, "Audit.", AssertionError("9 subdir reviews must count as 1/9, not 9/9"),
                    ("--model", "claude-opus-5-5-high", "--session", "s2"),
                )
            # And on the SAME subdir round, current_round_key excludes that 1 round -> 0/9!
            r_sub_same = root / "sub_same"
            r_sub_same.mkdir()
            with self.assertRaisesRegex(SystemExit, "0/9"):
                self.run_helper(
                    r_sub_same, "Audit.", AssertionError("same subdir round must be excluded (0/9)"),
                    ("--model", "claude-opus-5-5-high", "--repo", str(sub), "--session", "s2"),
                )
            # Unscoped mode=repo-readonly lines with empty repo/worktree MUST give 0 credit (never fallback to packet line_no)!
            with tel.open("a", encoding="utf-8") as fh:
                for idx in range(9):
                    fh.write(json.dumps({
                        "ts": f"2026-11-30T11:{idx:02d}:00Z", "mode": "repo-readonly",
                        "provider_family": "openai", "repo": "", "worktree": "", "stage": "code", "session": "s2",
                    }) + "\n")
            r_unscoped = root / "unscoped"
            r_unscoped.mkdir()
            with self.assertRaisesRegex(SystemExit, "1/9"):
                self.run_helper(
                    r_unscoped, "Audit.", AssertionError("repo-readonly without repo/worktree must give 0 credit"),
                    ("--model", "claude-opus-5-5-high", "--session", "s2"),
                )

            # R13-11) Opening private .log fails BEFORE _record_claude_launch_atomic -> cadence marker NOT created!
            cad_path.unlink(missing_ok=True)
            tel.unlink(missing_ok=True)
            r_logerr = root / "logerr"
            r_logerr.mkdir()
            pkt_e = r_logerr / "pkt.md"
            pkt_e.write_text("Audit.", encoding="utf-8")
            rep_e = r_logerr / "rep.md"
            log_e = rep_e.with_suffix(".md.log")
            orig_open = os.open

            def _fail_log_open(path, flags, mode=0o777, *a, **kw):
                if Path(path) == log_e:
                    raise PermissionError("simulated log open error")
                return orig_open(path, flags, mode, *a, **kw)

            with patch.object(review, "agy_binary", return_value="/fake/agy"), \
                 patch.object(review, "enforce_agy_quota", return_value=None), \
                 patch.object(review.os, "open", side_effect=_fail_log_open):
                with self.assertRaises(PermissionError):
                    review.main(["--packet", str(pkt_e), "--report", str(rep_e), "--model", "claude-opus-5-5-high"])
            self.assertFalse(cad_path.exists())


if __name__ == "__main__":
    unittest.main()
