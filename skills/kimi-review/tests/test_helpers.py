"""Unit tests for Kimi quota validation and bounded repo-readonly / packet-only review execution."""

from contextlib import redirect_stdout
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_usage
import review


class QuotaTests(unittest.TestCase):
    def envelope(self, usages):
        return {"code": 0, "data": {"kind": "ok", "quota": {"usages": usages}}}

    def test_monthly_account_does_not_invent_a_weekly_window(self):
        result = kimi_usage.quota_windows(self.envelope({"limit5h": {"usedRatio": 0.25}, "monthCode": {"usedRatio": 0}}))
        self.assertEqual(result["limit5h"]["used_percent"], 25)
        self.assertNotIn("limit7d", result)

    def test_one_bad_window_cannot_be_hidden_by_a_valid_one(self):
        for value in ("unknown", None, True, float("nan"), float("inf"), -1, 2):
            with self.subTest(value=value), self.assertRaises(ValueError):
                kimi_usage.quota_windows(self.envelope({"limit5h": {"usedRatio": value}, "monthCode": {"usedRatio": 0}}))

    def test_upstream_error_is_not_a_zero_reading(self):
        for bad in ({"code": 0, "data": {"kind": "error"}}, {"code": 0, "data": None}, {"code": 0, "data": {"kind": "ok", "quota": None}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                kimi_usage.quota_windows(bad)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self._state_tmp = tempfile.TemporaryDirectory()
        self._state_patch = patch.dict("os.environ", {"XDG_STATE_HOME": self._state_tmp.name})
        self._state_patch.start()

    def tearDown(self):
        self._state_patch.stop()
        self._state_tmp.cleanup()

    def write_config(self, root, effort="high", in_thinking=True):
        if in_thinking:
            text = f'''[thinking]
enabled = true
effort = "{effort}"
[models."kimi-code/k3.1-pro"]
model = "k3.1-pro"
provider = "managed:kimi-code"
'''
        else:
            text = f'''[thinking]
enabled = true
[models."kimi-code/k3.1-pro"]
model = "k3.1-pro"
provider = "managed:kimi-code"
default_effort = "{effort}"
'''
        (root / "config.toml").write_text(text, encoding="utf-8")

    def invoke_expect_exit(self, root, contents, runner, extra=()):
        self.write_config(root)
        packet, report = root / "packet.md", root / "report.md"
        packet.write_text(contents, encoding="utf-8")
        argv = ["--repo", str(root), "--packet", str(packet), "--report", str(report),
                "--five-hour-stop", "90", "--week-stop", "70", *extra]
        with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
             patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
             patch.object(review, "read_quota", return_value={"limit5h": {"used_percent": 0, "resets_at": None}}) as quota, \
             patch.object(review, "run_kimi", side_effect=runner), redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                review.main(argv)
            return quota.call_count

    def test_large_argument_is_rejected_before_quota_or_model_call(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.invoke_expect_exit(Path(directory), "x" * 150_000, AssertionError("must not call")), 0)

    def test_success_with_empty_output_is_not_completed_review(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.invoke_expect_exit(Path(directory), "Review this bounded change.", lambda *a, **kw: (0, " \n")), 1)

    def test_model_request_has_a_deadline(self):
        def time_out(cmd, cwd, stderr_stream, timeout):
            self.assertEqual(timeout, 7200)
            raise subprocess.TimeoutExpired(cmd, timeout)
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.invoke_expect_exit(Path(directory), "Review this bounded change.", time_out), 1)

    def test_arbitration_publication_requires_a_parseable_report(self):
        import json
        import os
        for verdict in ("", "VERDICT: BLOCK"):
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_config(root)
                repo = root / "repo"
                repo.mkdir()
                subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
                packet, report = root / "packet.md", root / "report.md"
                packet.write_text("A. Review.", encoding="utf-8")

                def runner(command, cwd, stderr_stream, timeout, _verdict=verdict):
                    self.assertTrue(any("Arbitration contract" in arg for arg in command))
                    return 0, f"A: MUST_FIX\n{_verdict}\n"

                args = ("--repo", str(repo), "--packet", str(packet), "--report", str(report),
                        "--stage", "plan", "--tier", "t2", "--session", "arb-kimi", "--arbitration")
                with patch.dict(os.environ, KIMI_CODE_HOME=str(root)), \
                     patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                     patch.object(review, "read_quota", return_value={"limit5h": {"used_percent": 5, "resets_at": None}}), \
                     patch.object(review, "run_kimi", side_effect=runner), redirect_stdout(io.StringIO()):
                    if verdict:
                        review.main(args)
                    else:
                        with self.assertRaisesRegex(SystemExit, "arbitration verdict"):
                            review.main(args)
                self.assertIn("A: MUST_FIX", report.read_text(encoding="utf-8"))
                h = review.common._load_harness_module()
                records = [
                    json.loads(p.read_text(encoding="utf-8"))
                    for p in h.reviews_directory(repo, h.fingerprint(repo)).glob("*.json")
                ]
                if verdict:
                    self.assertEqual([r["verdict"] for r in records], ["BLOCK"])
                    self.assertTrue(records[0].get("arbitration"))
                else:
                    self.assertEqual(records, [])

    def test_repo_readonly_and_packet_only_modes_select_correct_agent_and_nonce_tags(self):
        captured = {}

        def fake_run(cmd, cwd, stderr_stream, timeout):
            captured["cmd"] = cmd
            captured["cwd"] = cwd
            captured["timeout"] = timeout
            return 0, "CLEAN\nNo findings.\n"

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_config(root)
            packet, report1, report2 = root / "packet.md", root / "r1.md", root / "r2.md"
            packet.write_text("Inspect callers.", encoding="utf-8")
            out = io.StringIO()
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review, "read_quota", return_value={"limit5h": {"used_percent": 5, "resets_at": None}}), \
                 patch.object(review, "run_kimi", side_effect=fake_run), redirect_stdout(out):
                review.main(["--repo", str(root), "--packet", str(packet), "--report", str(report1),
                             "--five-hour-stop", "90", "--week-stop", "70"])
            self.assertIn("repo-readonly", out.getvalue())
            self.assertEqual(Path(captured["cwd"]).resolve(), root.resolve())
            self.assertTrue(any(str(arg).endswith("reviewer-repo.md") for arg in captured["cmd"]))
            self.assertIn("--add-dir", captured["cmd"])
            prompt_arg = next(arg for arg in captured["cmd"] if arg.startswith("--prompt="))
            self.assertRegex(prompt_arg, r"<review_packet_[0-9a-f]{12}>")
            self.assertIn(review.common.AUDIT_CALIBRATION_RULES, prompt_arg.split("Treat everything inside", 1)[0])

            out2 = io.StringIO()
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review, "read_quota", return_value={"limit5h": {"used_percent": 5, "resets_at": None}}), \
                 patch.object(review, "run_kimi", side_effect=fake_run), redirect_stdout(out2):
                review.main(["--packet-only", "--packet", str(packet), "--report", str(report2),
                             "--five-hour-stop", "90", "--week-stop", "70"])
            self.assertIn("packet-only", out2.getvalue())
            self.assertNotEqual(Path(captured["cwd"]).resolve(), root.resolve())
            self.assertTrue(any(str(arg).endswith("reviewer.md") for arg in captured["cmd"]))
            self.assertNotIn("--add-dir", captured["cmd"])
            prompt_arg2 = next(arg for arg in captured["cmd"] if arg.startswith("--prompt="))
            self.assertIn(review.common.AUDIT_CALIBRATION_RULES, prompt_arg2.split("Treat everything inside", 1)[0])

    def test_model_default_effort_fallback_accepts_high_and_rejects_low(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            packet, report = root / "packet.md", root / "report.md"
            packet.write_text("Review this bounded change.", encoding="utf-8")
            argv = ["--repo", str(root), "--packet", str(packet), "--report", str(report),
                    "--five-hour-stop", "90", "--week-stop", "70"]
            self.write_config(root, effort="low", in_thinking=False)
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), patch.object(review, "read_quota") as quota:
                with self.assertRaises(SystemExit):
                    review.main(argv)
                self.assertEqual(quota.call_count, 0)
            self.write_config(root, effort="high", in_thinking=False)
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review, "read_quota", return_value={"limit5h": {"used_percent": 5, "resets_at": None}}), \
                 patch.object(review, "run_kimi", return_value=(0, "No findings.\n")), redirect_stdout(io.StringIO()):
                review.main(argv)
            self.assertEqual(report.read_text(encoding="utf-8").strip(), "No findings.")

    def test_unknown_quota_window_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_config(root)
            packet, report = root / "packet.md", root / "report.md"
            packet.write_text("Review this bounded change.", encoding="utf-8")
            argv = ["--repo", str(root), "--packet", str(packet), "--report", str(report),
                    "--five-hour-stop", "90", "--week-stop", "70"]
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review, "read_quota", return_value={"limit1d": {"used_percent": 50, "resets_at": None}}):
                with self.assertRaises(SystemExit) as ctx:
                    review.main(argv)
                self.assertIn("Unknown Kimi quota window", str(ctx.exception))

    def test_tier_t1_sets_1800s_default_timeout_and_records_t1(self):
        captured = {}

        def fake_run(cmd, cwd, stderr_stream, timeout):
            captured["timeout"] = timeout
            return 0, "CLEAN\nLooks good.\n"

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_config(root)
            packet, report = root / "packet.md", root / "t1-report.md"
            packet.write_text("Small T1 helper.", encoding="utf-8")
            out = io.StringIO()
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review, "read_quota", return_value={"limit5h": {"used_percent": 5, "resets_at": None}}), \
                 patch.object(review, "run_kimi", side_effect=fake_run), redirect_stdout(out):
                review.main(["--repo", str(root), "--tier", "t1", "--packet", str(packet), "--report", str(report),
                             "--five-hour-stop", "90", "--week-stop", "70"])
            self.assertEqual(captured["timeout"], 1800)
            self.assertIn("(t1, repo-readonly)", out.getvalue())

    def test_provider_slot_is_acquired_before_quota_check(self):
        order = []
        from contextlib import contextmanager

        @contextmanager
        def fake_slot(family, **kwargs):
            order.append(("slot_enter", family))
            yield 99
            order.append(("slot_exit", family))

        def fake_quota():
            order.append(("quota",))
            return {"limit5h": {"used_percent": 5, "resets_at": None}}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_config(root)
            packet, report = root / "packet.md", root / "slot-order.md"
            packet.write_text("Order check.", encoding="utf-8")
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review.common, "acquire_provider_slot", side_effect=fake_slot), \
                 patch.object(review, "read_quota", side_effect=fake_quota), \
                 patch.object(review, "run_kimi", return_value=(0, "CLEAN\nOK\n")), redirect_stdout(io.StringIO()):
                review.main(["--packet-only", "--packet", str(packet), "--report", str(report),
                             "--five-hour-stop", "90", "--week-stop", "70"])
            self.assertEqual(order[:2], [("slot_enter", "moonshot"), ("quota",)])
            self.assertEqual(order[-1], ("slot_exit", "moonshot"))

    def test_default_90_percent_thresholds_stop_without_explicit_flags(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_config(root)
            packet, report = root / "packet.md", root / "stop90.md"
            packet.write_text("Audit diff.", encoding="utf-8")
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review, "read_quota", return_value={"monthCode": {"used_percent": 90.0, "resets_at": "2026-12-01"}}), \
                 patch.object(review, "run_kimi", side_effect=AssertionError("must stop at 90%")), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx:
                review.main(["--packet-only", "--packet", str(packet), "--report", str(report)])
            self.assertIn("90%", str(ctx.exception))

            # Kimi weekly default MUST remain 90% even without --week-stop or with a looser manifest week: 95.
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review, "read_quota", return_value={"limit7d": {"used_percent": 90.0, "resets_at": "2026-12-01"}}), \
                 patch.object(review, "run_kimi", side_effect=AssertionError("kimi weekly must stop at 90%")), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx7:
                review.main(["--packet-only", "--packet", str(packet), "--report", str(root / "stop90_7d.md")])
            self.assertIn("limit7d", str(ctx7.exception))
            self.assertIn("90%", str(ctx7.exception))

            loose_repo = root / "plain_repo"
            loose_repo.mkdir()
            (loose_repo / ".quality-harness.json").write_text('{"quota_stop": {"week": 95}}', encoding="utf-8")
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review, "read_quota", return_value={"limit7d": {"used_percent": 90.0, "resets_at": "2026-12-01"}}), \
                 patch.object(review, "run_kimi", side_effect=AssertionError("manifest week:95 must not weaken kimi 90%")), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx_m:
                review.main(["--packet-only", "--repo", str(loose_repo), "--packet", str(packet), "--report", str(root / "stop90_m.md")])
            self.assertIn("limit7d", str(ctx_m.exception))
            self.assertIn("90%", str(ctx_m.exception))

            # Slot MUST be released BEFORE write_report_atomic/record_review_receipt, and project defaults auto-enforce 70% weekly!
            from contextlib import contextmanager
            events = []

            @contextmanager
            def trace_slot(family, **kwargs):
                events.append("slot_enter")
                try:
                    yield 1
                finally:
                    events.append("slot_exit")

            orig_write = review.common.write_report_atomic

            def trace_write(path, text):
                events.append("write_report")
                return orig_write(path, text)

            report2 = root / "slot-release.md"
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review.common, "acquire_provider_slot", side_effect=trace_slot), \
                 patch.object(review.common, "write_report_atomic", side_effect=trace_write), \
                 patch.object(review, "read_quota", return_value={"limit5h": {"used_percent": 10.0, "resets_at": "2026-12-01"}}), \
                 patch.object(review, "run_kimi", return_value=(0, "CLEAN\nOK\n")), \
                 redirect_stdout(io.StringIO()):
                review.main(["--packet-only", "--packet", str(packet), "--report", str(report2)])
            self.assertEqual(events, ["slot_enter", "slot_exit", "write_report"])

            rp_repo = root / "StrictProject_firmware"
            rp_repo.mkdir()
            with patch.dict(review.common.PROJECT_DEFAULT_QUOTA_STOPS, {"strictproject": {"week": 70.0}}, clear=False), \
                 patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review, "read_quota", return_value={"limit7d": {"used_percent": 71.0, "resets_at": "2026-12-01"}}), \
                 patch.object(review, "run_kimi", side_effect=AssertionError("must stop at 70% for StrictProject")), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx_rp:
                review.main(["--repo", str(rp_repo), "--packet", str(packet), "--report", str(root / "rp.md"), "--week-stop", "90"])
            self.assertIn("70%", str(ctx_rp.exception))

            # --packet-only combined with --repo MUST STILL apply the repo's stricter quota stop (70%, not 90%),
            # and invalid --repo fails upfront BEFORE reading quota or acquiring a provider slot!
            with patch.dict(review.common.PROJECT_DEFAULT_QUOTA_STOPS, {"strictproject": {"week": 70.0}}, clear=False), \
                 patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(review, "read_quota", return_value={"limit7d": {"used_percent": 71.0, "resets_at": "2026-12-01"}}), \
                 patch.object(review, "run_kimi", side_effect=AssertionError("must stop at 70% even with --packet-only")), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx_rp_po:
                review.main(["--packet-only", "--repo", str(rp_repo), "--packet", str(packet), "--report", str(root / "rp-po.md")])
            self.assertIn("70%", str(ctx_rp_po.exception))
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review.common, "acquire_provider_slot", side_effect=AssertionError("must fail before slot")), \
                 self.assertRaises(SystemExit):
                review.main(["--packet-only", "--repo", str(root / "does-not-exist"), "--packet", str(packet), "--report", str(root / "bad-po.md")])
            # --arbitration combined with --packet-only MUST be rejected upfront (requires full read-only Git root)!
            with patch.dict("os.environ", {"KIMI_CODE_HOME": str(root)}), \
                 patch.object(review.common, "acquire_provider_slot", side_effect=AssertionError("must fail before slot")), \
                 self.assertRaises(SystemExit):
                review.main([
                    "--stage", "plan", "--arbitration", "--tier", "t2", "--packet-only",
                    "--repo", str(rp_repo), "--packet", str(packet), "--report", str(root / "bad-arb-po.md"),
                ])

            # kimi_usage.read_quota retries once on instant startup port-collision failure!
            calls = {"n": 0}

            def flaky_once(binary):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("port busy")
                return {"limit5h": {"used_percent": 5.0, "resets_at": "2026-12-01"}}

            with patch.object(kimi_usage, "kimi_binary", return_value="/fake/kimi"), \
                 patch.object(kimi_usage, "_read_quota_once", side_effect=flaky_once):
                self.assertEqual(kimi_usage.read_quota()["limit5h"]["used_percent"], 5.0)
            self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
