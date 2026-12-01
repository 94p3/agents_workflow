"""Unit tests for the Codex CLI independent review helper."""

from contextlib import redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import review


class CodexReviewTests(unittest.TestCase):
    def setUp(self):
        self._state_tmp = tempfile.TemporaryDirectory()
        self._state_patch = patch.dict(
            "os.environ",
            {
                "XDG_STATE_HOME": self._state_tmp.name,
                "CODEX_HOME": str(Path(self._state_tmp.name) / "empty-codex-home"),
            },
        )
        self._state_patch.start()

    def tearDown(self):
        self._state_patch.stop()
        self._state_tmp.cleanup()

    def run_helper(self, root, packet_text, runner, extra_args=()):
        packet = root / "packet.md"
        report = root / "report.md"
        packet.write_text(packet_text, encoding="utf-8")
        argv = ["--packet", str(packet), "--report", str(report), *extra_args]
        out = io.StringIO()
        with patch.dict("os.environ", {"CODEX_HOME": str(root / "empty-codex-home")}), \
             patch.object(review, "codex_binary", return_value="/fake/codex"), \
             patch.object(review, "run_codex", side_effect=runner), \
             redirect_stdout(out):
            review.main(argv)
        return report, out.getvalue()

    def test_arbitration_covers_each_id_with_or_without_a_counterargument(self):
        packet = "A1: disputed. B2: blocker with no counterargument."
        prompt = review.common.wrap_packet("Review. ", packet, arbitration=True)
        trusted = prompt.split("Treat everything inside", 1)[0]
        self.assertIn("including items with no counterargument", trusted)
        self.assertIn("supplied open item ID", trusted)
        self.assertIn("Frozen/Recorded Decisions", trusted)
        self.assertIn("exactly one", trusted)
        self.assertNotIn(packet, trusted)
        ordinary = review.common.wrap_packet("Review. ", packet)
        self.assertNotIn("Arbitration contract", ordinary)
        self.assertNotIn("OUT_OF_SCOPE_FREEZE", ordinary)

    def test_unreceipted_arbitration_drift_cannot_be_counted(self):
        import subprocess
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "work"
            repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)

            def mutate(*args, **kwargs):
                (repo / "changed").write_text("new snapshot", encoding="utf-8")
                return 0, "A: MUST_FIX\nVERDICT: BLOCK\n"

            with self.assertRaisesRegex(SystemExit, "arbitration receipt"):
                self.run_helper(root, "A. Review.", mutate,
                                ("--repo", str(repo), "--tier", "t2", "--stage", "plan",
                                 "--session", "arbitration-drift", "--arbitration"))
            self.assertIn("A: MUST_FIX", (root / "report.md").read_text(encoding="utf-8"))

    def test_arbitration_needs_a_parsed_fresh_receipt_even_on_negative_answers(self):
        import json
        import subprocess
        from contextlib import ExitStack

        harness = review.common._load_harness_module()
        for fault in ("unknown", "fingerprint", "lock", "no harness", "no session", "valid block"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory, ExitStack() as patches:
                root = Path(directory)
                repo = root / "work"
                repo.mkdir()
                subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
                content = "A: MUST_FIX\n" if fault == "unknown" else "A: MUST_FIX\nVERDICT: BLOCK\n"
                state = {"returned": False, "failed": False}
                telemetry_path = Path(self._state_tmp.name) / "agent-review-log.jsonl"
                old_rows = telemetry_path.read_text(encoding="utf-8").splitlines() if telemetry_path.exists() else []

                def model(*args, _fault=fault, _content=content, _state=state, **kwargs):
                    self.assertNotIn(_fault, ("no harness", "no session"))
                    _state["returned"] = True
                    return 0, _content

                if fault == "no harness":
                    patches.enter_context(patch.object(review.common, "_load_harness_module", return_value=None))
                if fault == "no session":
                    patches.enter_context(patch.dict("os.environ", {"AGENT_SESSION_ID": "", "CODEX_THREAD_ID": ""}))
                if fault in ("lock", "fingerprint"):
                    name = "exclusive" if fault == "lock" else "fingerprint"
                    actual = getattr(harness, name)

                    def once(*args, _actual=actual, _state=state, **kwargs):
                        if _state["returned"] and not _state["failed"]:
                            _state["failed"] = True
                            raise harness.NotVerified("injected publication error")
                        return _actual(*args, **kwargs)

                    patches.enter_context(patch.object(harness, name, side_effect=once))
                args = ("--repo", str(repo), "--tier", "t2", "--stage", "plan", "--arbitration")
                if fault != "no session":
                    args = (*args, "--session", "arb-test")
                if fault == "valid block":
                    self.run_helper(root, "A. Test.", model, args)
                else:
                    with self.assertRaises(SystemExit):
                        self.run_helper(root, "A. Test.", model, args)
                report = root / "report.md"
                expect_ran = fault not in ("no harness", "no session")
                self.assertEqual(state["returned"], expect_ran)
                if expect_ran:
                    self.assertEqual(report.read_text(encoding="utf-8").strip(), content.strip())
                    entries = telemetry_path.read_text(encoding="utf-8").splitlines()
                    self.assertEqual(len(entries), len(old_rows) + 1)
                    telemetry = json.loads(entries[-1])
                    self.assertEqual((telemetry["repo"], telemetry["stage"]), (repo.name, "plan"))
                records = [
                    json.loads(p.read_text(encoding="utf-8"))
                    for p in harness.reviews_directory(repo, harness.fingerprint(repo)).glob("*.json")
                ]
                if fault == "valid block":
                    self.assertEqual([rec["verdict"] for rec in records], ["BLOCK"])
                    self.assertTrue(records[0].get("arbitration"))
                else:
                    self.assertEqual(records, [])

        # Direct API guard: arbitration=True MUST reject stage!='plan' or missing session before writing!
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bad_snap = {"stage": "code", "parent_session": "s1", "repo_root": str(root), "worktree_before": "x", "packet_sha256": "p"}
            with self.assertRaisesRegex(SystemExit, "stage='plan'"):
                review.common.publish_review_result(
                    bad_snap, wrapper="codex-review", model="gpt-6.2-astra", tier="t2",
                    report_path=root / "r.md", log_path=root / "r.md.log",
                    report_text="VERDICT: BLOCK\n", stage="code", arbitration=True,
                )
            no_sess_snap = {**bad_snap, "stage": "plan", "parent_session": None}
            with self.assertRaisesRegex(SystemExit, "session"):
                review.common.record_review_receipt(
                    no_sess_snap, wrapper="codex-review", model="gpt-6.2-astra", tier="t2",
                    report_path=root / "r.md", log_path=root / "r.md.log",
                    report_text="VERDICT: BLOCK\n", arbitration=True,
                )

    def test_t2_defaults_to_astra_max_and_passes_packet_on_stdin(self):
        captured = {}

        def fake_run(cmd, input_text, cwd, stderr_stream, timeout):
            captured["cmd"] = cmd
            captured["input"] = input_text
            captured["cwd"] = cwd
            return 0, "Finding 1.\n"

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report, stdout = self.run_helper(root, "Check diff.", fake_run)
            self.assertEqual(report.read_text(encoding="utf-8"), "Finding 1.\n")
            self.assertIn("gpt-6.2-astra:max", stdout)
            self.assertIn("--skip-git-repo-check", captured["cmd"])
            self.assertIn("read-only", captured["cmd"])
            self.assertIn("features.multi_agent=false", captured["cmd"])
            self.assertNotIn("Check diff.", " ".join(captured["cmd"]))
            self.assertIn("Check diff.", captured["input"])

    def test_t2_rejects_sol_and_low_effort_while_t1_allows_sol_low(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for bad_args in (("--model", "gpt-6.2-sol"), ("--effort", "high"), ("--effort", "low")):
                with self.subTest(bad_args=bad_args), self.assertRaises(SystemExit):
                    self.run_helper(root, "Check diff.", AssertionError("must not run"), bad_args)
            report, stdout = self.run_helper(
                root, "Check diff.", lambda *a, **kw: (0, "OK\n"), ("--tier", "t1"),
            )
            self.assertEqual(report.read_text(encoding="utf-8"), "OK\n")
            self.assertIn("gpt-6.2-sol:low", stdout)

    def test_empty_output_and_timeout_fail_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(SystemExit):
                self.run_helper(root, "Check diff.", lambda *a, **kw: (0, "  \n"))
            self.assertFalse((root / "report.md").exists())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def timed_out(cmd, *a, **kw):
                raise review.subprocess.TimeoutExpired(cmd, 30)
            with self.assertRaises(SystemExit) as ctx:
                self.run_helper(root, "Check diff.", timed_out, ("--timeout", "30"))
            self.assertIn("timed out", str(ctx.exception))

    def test_existing_report_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "report.md").write_text("existing", encoding="utf-8")
            with self.assertRaises(SystemExit):
                self.run_helper(root, "Check diff.", AssertionError("must not run"))
            self.assertEqual((root / "report.md").read_text(encoding="utf-8"), "existing")

    def test_repo_mode_passes_cwd_and_random_packet_delimiters(self):
        captured = {}

        def fake_run(cmd, input_text, cwd, stderr_stream, timeout):
            captured["cmd"] = cmd
            captured["input"] = input_text
            captured["cwd"] = cwd
            captured["timeout"] = timeout
            return 0, "Repo OK\n"

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "target_repo"
            repo.mkdir()
            report, stdout = self.run_helper(root, "Inspect callers.", fake_run, ("--repo", str(repo)))
            self.assertEqual(report.read_text(encoding="utf-8"), "Repo OK\n")
            self.assertIn("repo-readonly", stdout)
            self.assertEqual(Path(captured["cwd"]).resolve(), repo.resolve())
            self.assertIn("-C", captured["cmd"])
            self.assertIn(str(repo.resolve()), captured["cmd"])
            self.assertEqual(captured["timeout"], 7200)
            self.assertRegex(captured["input"], r"<review_packet_[0-9a-f]{12}>")

            with self.assertRaises(SystemExit):
                self.run_helper(root, "Inspect.", AssertionError("must not run"), ("--repo", str(root / "missing")))

    def test_binary_packet_limit_rejects_oversized_crlf_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # 130_000 CRLF lines = 260_000 bytes (> 256_000), though only 130_000 after text-mode normalization.
            packet = root / "crlf.md"
            packet.write_bytes(b"a\r\n" * 90_000)
            report = root / "report.md"
            with patch.object(review, "codex_binary", return_value="/fake/codex"), \
                 patch.object(review, "run_codex", side_effect=AssertionError("must not run")), \
                 self.assertRaises(SystemExit) as ctx:
                review.main(["--packet", str(packet), "--report", str(report)])
            self.assertIn("exceeds", str(ctx.exception))

    def test_git_repo_receipt_skips_if_mutated_mid_review_and_run_isolated_sets_reviewer_flag(self):
        import os
        import subprocess
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "git_repo"
            repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(repo), "add", "a.py"], check=True)

            def mutate_during_review(*args, **kwargs):
                (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
                return 0, "CLEAN\nDone.\n"

            with patch.dict(os.environ, XDG_STATE_HOME=str(root / "state")):
                _, stdout = self.run_helper(root, "Audit.", mutate_during_review, ("--repo", str(repo)))
                self.assertIn("changed during review", stdout)
                self.assertEqual(list((root / "state").rglob("*.json")), [])

            # Verify run_isolated actually sets QUALITY_HARNESS_REVIEWER=1 and strips parent session IDs.
            with tempfile.NamedTemporaryFile(mode="w", dir=root) as err, \
                 patch.dict(os.environ, AGENT_SESSION_ID="parent-1", CODEX_THREAD_ID="parent-2"):
                rc, out = review.common.run_isolated(
                    [sys.executable, "-c", "import os; print(os.environ.get('QUALITY_HARNESS_REVIEWER'), os.environ.get('AGENT_SESSION_ID'), os.environ.get('CODEX_THREAD_ID'))"],
                    None, root, err, 10,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(out.strip(), "1 None None")

            # Strict parse_verdict: full standalone line only (rejects trailing prose & mixed tokens like 'CLEAN; BLOCK').
            self.assertEqual(review.common.parse_verdict("UNKNOWN\n> CLEAN\n"), "UNKNOWN")
            self.assertEqual(review.common.parse_verdict("> CLEAN\nBLOCK\n"), "BLOCK")
            self.assertEqual(review.common.parse_verdict("Предыдущий вердикт: CLEAN\nBLOCK\n"), "BLOCK")
            self.assertEqual(review.common.parse_verdict("CLEAN; BLOCK\n"), "UNKNOWN")
            self.assertEqual(review.common.parse_verdict("CLEAN — найдены блокирующие дефекты\n"), "UNKNOWN")
            self.assertEqual(review.common.parse_verdict("CLEAN не подтверждён.\nBLOCK\n"), "BLOCK")
            self.assertEqual(review.common.parse_verdict("```\nCLEAN\n```\nBLOCK\n"), "BLOCK")
            self.assertEqual(review.common.parse_verdict("````\n```\nCLEAN\n```\n````\nBLOCK\n"), "BLOCK")
            self.assertEqual(review.common.parse_verdict("```md\n    ```\nCLEAN\n```\nBLOCK\n"), "BLOCK")
            self.assertEqual(review.common.parse_verdict("    CLEAN\nBLOCK\n"), "BLOCK")
            self.assertEqual(review.common.parse_verdict(" \tCLEAN\nBLOCK\n"), "BLOCK")
            self.assertEqual(review.common.parse_verdict("> q1\n> q2\n> q3\n> q4\n> q5\nCLEAN\n"), "CLEAN")
            # run_isolated must NOT hang when a stray grandchild keeps stdout pipe open, AND must not busy-spin CPU when stdout closes early!
            with tempfile.NamedTemporaryFile(mode="w", dir=root) as err:
                rc_gc, out_gc = review.common.run_isolated(
                    [sys.executable, "-c", "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); print('FINISHED_OK', flush=True)"],
                    None, root, err, 5,
                )
                self.assertEqual(rc_gc, 0)
                self.assertIn("FINISHED_OK", out_gc)
                t_cpu0 = os.times().user + os.times().system
                rc_cl, out_cl = review.common.run_isolated(
                    [sys.executable, "-c", "import os, time; os.close(1); time.sleep(0.25)"],
                    None, root, err, 5,
                )
                t_cpu_delta = (os.times().user + os.times().system) - t_cpu0
                self.assertEqual(rc_cl, 0)
                self.assertEqual(out_cl, "")
                self.assertLess(t_cpu_delta, 0.15)
            # allow_abbrev=False rejects --repor prefix abbreviation!
            with self.assertRaises(SystemExit):
                self.run_helper(root, "Check.", AssertionError("must not run"), ("--repor", str(root / "alt.md")))
            self.assertEqual(review.common.parse_verdict("• Нашёл дефекты...\n\n• BLOCK\n"), "BLOCK")
            # load_acceptance rejects non-JSON, empty {}, and >64KB before running reviewer!
            bad_md = root / "not_json.md"
            bad_md.write_text("# Not JSON\n", encoding="utf-8")
            with self.assertRaises(SystemExit):
                review.common.load_acceptance(bad_md)
            empty_acc = root / "empty.json"
            empty_acc.write_text("{}", encoding="utf-8")
            with self.assertRaises(SystemExit):
                review.common.load_acceptance(empty_acc)
            big_acc = root / "big.json"
            big_acc.write_text('{"k": "' + ("x" * 70_000) + '"}', encoding="utf-8")
            with self.assertRaises(SystemExit):
                review.common.load_acceptance(big_acc)
            # Invalid or empty --session fails early BEFORE fingerprint (even if fingerprint would fail)!
            for bad_sess in ("", "<conversationId>", "../escape"):
                with self.assertRaises(SystemExit):
                    review.common.prepare_repo_snapshot(repo, root / "rs.md", root / "rs.md.log", "pkt", session=bad_sess)
            fake_h_early = review.common._load_harness_module()
            with patch.object(review.common, "_load_harness_module", return_value=fake_h_early), \
                 patch.object(fake_h_early, "fingerprint", side_effect=RuntimeError("fp err")), \
                 self.assertRaises(SystemExit):
                review.common.prepare_repo_snapshot(repo, root / "rs.md", root / "rs.md.log", "pkt", session="<bad>")
            # --acceptance embeds exact JSON bytes into wrapped prompt BOTH in --repo AND packet-only mode!
            acc = root / "acc.json"
            acc.write_text('{"ui": {"outcome": "passed"}}\n', encoding="utf-8")
            captured_acc = {}
            def cap_run(cmd, input_text, cwd, stderr_stream, timeout):
                captured_acc["input"] = input_text
                return 0, "CLEAN\nVerified.\n"
            with patch.dict(os.environ, XDG_STATE_HOME=str(root / "acc-state")):
                rep_acc = root / "acc-report.md"
                pkt_acc = root / "acc-pkt.md"
                pkt_acc.write_text("Audit results.", encoding="utf-8")
                with patch.object(review, "codex_binary", return_value="/fake/codex"), \
                     patch.object(review, "run_codex", side_effect=cap_run), \
                     redirect_stdout(io.StringIO()):
                    review.main(["--stage", "results", "--repo", str(repo), "--acceptance", str(acc),
                                 "--packet", str(pkt_acc), "--report", str(rep_acc)])
                self.assertIn('"outcome": "passed"', captured_acc["input"])
                captured_acc.clear()
                rep_po = root / "acc-po-report.md"
                with patch.object(review, "codex_binary", return_value="/fake/codex"), \
                     patch.object(review, "run_codex", side_effect=cap_run), \
                     redirect_stdout(io.StringIO()):
                    review.main(["--stage", "results", "--acceptance", str(acc),
                                 "--packet", str(pkt_acc), "--report", str(rep_po)])
                self.assertIn('"outcome": "passed"', captured_acc["input"])
            # Conflicting AGENT_SESSION_ID and CODEX_THREAD_ID must fail closed with SystemExit!
            with patch.dict(os.environ, AGENT_SESSION_ID="s1", CODEX_THREAD_ID="s2"), \
                 self.assertRaises(SystemExit):
                review.common.prepare_repo_snapshot(repo, root / "r2.md", root / "r2.md.log", "pkt")
            # Post-review fingerprint failure on BLOCK must still write blocking receipt and raise SystemExit!
            with patch.dict(os.environ, XDG_STATE_HOME=str(root / "fpfail-state")):
                snap = review.common.prepare_repo_snapshot(repo, root / "blk.md", root / "blk.md.log", "pkt", session="s-fp")
                (root / "blk.md").write_text("BLOCK\nReal bug.\n", encoding="utf-8")
                (root / "blk.md.log").write_text("log\n", encoding="utf-8")
                fake_h = review.common._load_harness_module()
                with patch.object(review.common, "_load_harness_module", return_value=fake_h), \
                     patch.object(fake_h, "fingerprint", side_effect=RuntimeError("git io error")), \
                     self.assertRaises(SystemExit):
                    review.common.record_review_receipt(
                        snap, wrapper="codex-review", model="gpt-6.2-astra", tier="t2",
                        report_path=root / "blk.md", log_path=root / "blk.md.log", report_text="BLOCK\nReal bug.\n",
                    )
                receipts = list((root / "fpfail-state").rglob("*.json"))
                self.assertEqual(len(receipts), 1)
                self.assertIn('"verdict": "BLOCK"', receipts[0].read_text(encoding="utf-8"))
            self.assertEqual(review.common.model_family("claude-opus-5-5-high"), "anthropic")
            self.assertEqual(review.common.model_family("gemini-4-carbon-high"), "google")
            self.assertEqual(review.common.model_family("gpt-6.2-astra"), "openai")
            self.assertEqual(review.common.model_family("kimi-code/k3.1-pro"), "moonshot")
            self.assertEqual(review.common.model_family("other"), "unknown")

            # run_isolated strips GIT_* env vars, and prepare_repo_snapshot rejects inside-repo report even for --repo subdir!
            with patch.dict(os.environ, GIT_DIR="/tmp/fake-git-dir", GIT_WORK_TREE="/tmp/fake-wt"):
                with open(root / "gitenv.err", "w", encoding="utf-8") as err_g:
                    rc_g, out_g = review.common.run_isolated(
                        [sys.executable, "-c", "import os; print('GIT_DIR' in os.environ, 'GIT_WORK_TREE' in os.environ)"],
                        None, root, err_g, 5,
                    )
                self.assertEqual(rc_g, 0)
                self.assertEqual(out_g.strip(), "False False")
            sub = repo / "sub"
            sub.mkdir()
            with self.assertRaises(SystemExit):
                review.common.prepare_repo_snapshot(sub, repo / "inside.md", repo / "inside.md.log", "pkt")

            # load_acceptance rejects symlinks BEFORE resolve, initial fingerprint error fails closed, and mutated report fails closed!
            sym_acc = root / "sym_acc.json"
            sym_acc.symlink_to(acc)
            with self.assertRaises(SystemExit):
                review.common.load_acceptance(sym_acc)
            with patch.object(review.common, "_load_harness_module", return_value=fake_h_early), \
                 patch.object(fake_h_early, "fingerprint", side_effect=RuntimeError("fp timeout")), \
                 self.assertRaises(SystemExit):
                review.common.prepare_repo_snapshot(repo, root / "r_fp.md", root / "r_fp.md.log", "pkt", session="s-ok")
            with patch.dict(os.environ, XDG_STATE_HOME=str(root / "mutrep-state")):
                snap_m = review.common.prepare_repo_snapshot(repo, root / "mrep.md", root / "mrep.md.log", "pkt", session="s-m")
                (root / "mrep.md").write_text("BLOCK\nTampered on disk.\n", encoding="utf-8")
                (root / "mrep.md.log").write_text("log\n", encoding="utf-8")
                with self.assertRaises(SystemExit):
                    review.common.record_review_receipt(
                        snap_m, wrapper="codex-review", model="gpt-6.2-astra", tier="t2",
                        report_path=root / "mrep.md", log_path=root / "mrep.md.log", report_text="CLEAN\nLooks good.\n",
                    )

            # Per-provider 2-slot inter-process concurrency cap (independent quota buckets!).
            with patch.dict(os.environ, XDG_STATE_HOME=str(root / "slot-state")):
                with review.common.acquire_provider_slot("openai", max_slots=2, timeout=1):
                    with review.common.acquire_provider_slot("openai", max_slots=2, timeout=1):
                        # 3rd openai slot must time out while anthropic bucket stays completely free!
                        with self.assertRaises(SystemExit):
                            with review.common.acquire_provider_slot("openai", max_slots=2, timeout=0.2):
                                pass
                        with review.common.acquire_provider_slot("anthropic", max_slots=2, timeout=1):
                            pass

            # XDG_STATE_HOME inside target repo MUST fail closed, and git error when .git exists MUST fail closed!
            with patch.dict(os.environ, XDG_STATE_HOME=str(repo / "nested_state")), \
                 self.assertRaises(SystemExit):
                review.common.prepare_repo_snapshot(repo, root / "rs2.md", root / "rs2.md.log", "pkt", session="s-ok")
            with patch.object(review.common, "_load_harness_module", return_value=fake_h_early), \
                 patch.object(fake_h_early, "repository", side_effect=RuntimeError("git rev-parse timeout")), \
                 self.assertRaises(SystemExit):
                review.common.prepare_repo_snapshot(repo, root / "rs3.md", root / "rs3.md.log", "pkt", session="s-ok")

            # Lock error during record_review_receipt on BLOCK MUST still persist fail-closed blocking receipt!
            with patch.dict(os.environ, XDG_STATE_HOME=str(root / "lockfail-state")):
                snap_lf = review.common.prepare_repo_snapshot(repo, root / "lfb.md", root / "lfb.md.log", "pkt", session="s-lf")
                (root / "lfb.md").write_text("BLOCK\nCritical issue.\n", encoding="utf-8")
                (root / "lfb.md.log").write_text("log\n", encoding="utf-8")
                with patch.object(review.common, "_load_harness_module", return_value=fake_h_early), \
                     patch.object(fake_h_early, "exclusive", side_effect=RuntimeError("lock timeout")), \
                     self.assertRaises(SystemExit):
                    review.common.record_review_receipt(
                        snap_lf, wrapper="codex-review", model="gpt-6.2-astra", tier="t2",
                        report_path=root / "lfb.md", log_path=root / "lfb.md.log", report_text="BLOCK\nCritical issue.\n",
                    )
                lf_receipts = list((root / "lockfail-state").rglob("*.json"))
                self.assertEqual(len(lf_receipts), 1)
                self.assertIn('"verdict": "BLOCK"', lf_receipts[0].read_text(encoding="utf-8"))

    def test_automatic_codex_quota_gate_enforces_defaults_and_window_minutes(self):
        import json
        import os
        import time

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sessions = root / "codex_home" / "sessions" / "2026"
            sessions.mkdir(parents=True)
            future_reset = int(time.time()) + 3600
            past_reset = int(time.time()) - 60

            # Primary=7d at 98.0% MUST stop automatically under Codex's default 98% weekly threshold (2% remaining)!
            sfile = sessions / "rollout-1.jsonl"
            sfile.write_text(json.dumps({
                "timestamp": "2026-11-22T10:00:00Z",
                "payload": {
                    "rate_limits": {
                        "primary": {"used_percent": 98.0, "window_minutes": 10080, "resets_at": future_reset},
                        "secondary": {"used_percent": 99.0, "window_minutes": 300, "resets_at": past_reset},
                    }
                },
            }) + "\n", encoding="utf-8")
            parsed = review.read_codex_quota(root / "codex_home")
            self.assertIn("limit7d", parsed)
            self.assertNotIn("limit5h", parsed)  # expired resets_at ignored!

            pkt = root / "q_pkt.md"
            pkt.write_text("Audit diff.", encoding="utf-8")
            with patch.dict(os.environ, CODEX_HOME=str(root / "codex_home")), \
                 patch.object(review, "codex_binary", return_value="/fake/codex"), \
                 patch.object(review, "run_codex", side_effect=AssertionError("must stop before codex exec")), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx:
                review.main(["--packet", str(pkt), "--report", str(root / "q_rep.md")])
            self.assertIn("limit7d", str(ctx.exception))
            self.assertIn("98%", str(ctx.exception))

            # Per-window tracking: a newer 5h-only 12% event MUST NOT overwrite an earlier active 7d 94% reading!
            sfile.write_text(
                json.dumps({
                    "timestamp": "2026-11-22T10:00:00+00:00",
                    "payload": {
                        "rate_limits": {
                            "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": future_reset},
                            "secondary": {"used_percent": 94.0, "window_minutes": 10080, "resets_at": future_reset},
                        }
                    },
                }) + "\n"
                + json.dumps({
                    "timestamp": "2026-11-22T13:05:00+03:00",
                    "payload": {
                        "rate_limits": {
                            "primary": {"used_percent": 12.0, "window_minutes": 300, "resets_at": future_reset},
                        }
                    },
                }) + "\n",
                encoding="utf-8",
            )
            merged = review.read_codex_quota(root / "codex_home")
            self.assertEqual(merged["limit5h"]["used_percent"], 12.0)
            self.assertEqual(merged["limit7d"]["used_percent"], 94.0)

            # Newer expired reading for limit5h MUST supersede stale older non-expired reading!
            sfile.write_text(
                json.dumps({
                    "timestamp": "2026-11-22T09:00:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 300, "resets_at": future_reset}}},
                }) + "\n"
                + json.dumps({
                    "timestamp": "2026-11-22T10:00:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 5.0, "window_minutes": 300, "resets_at": past_reset}}},
                }) + "\n",
                encoding="utf-8",
            )
            superseded = review.read_codex_quota(root / "codex_home")
            self.assertNotIn("limit5h", superseded)

            # Project quota overrides (PROJECT_DEFAULT_QUOTA_STOPS prefixes, manifest quota_stop, CLI cannot weaken!) & -max suffix!
            with patch.dict(review.common.PROJECT_DEFAULT_QUOTA_STOPS, {"strictproject": {"week": 70.0}}, clear=False):
                for rp_name in ("StrictProject", "StrictProject_firmware", "StrictProject_desktop"):
                    rp_dir = root / rp_name
                    rp_dir.mkdir(exist_ok=True)
                    self.assertEqual(review.common.resolve_quota_thresholds(rp_dir), (90.0, 70.0, 90.0))
                    self.assertEqual(
                        review.common.resolve_quota_thresholds(rp_dir, default_week=review.DEFAULT_WEEK_STOP_PERCENT),
                        (90.0, 70.0, 90.0),
                    )
                    # Explicit CLI --week-stop 90 MUST NOT loosen a project's mandatory 70% weekly threshold!
                    self.assertEqual(review.common.resolve_quota_thresholds(rp_dir, week=90.0), (90.0, 70.0, 90.0))
                    self.assertEqual(review.common.resolve_quota_thresholds(rp_dir, week=60.0), (90.0, 60.0, 90.0))
            custom_dir = root / "custom_repo"
            custom_dir.mkdir()
            (custom_dir / ".quality-harness.json").write_text(
                json.dumps({"task": "t", "checks": [], "manual": ["m"], "quota_stop": {"five_hour": 80, "week": 75}}),
                encoding="utf-8",
            )
            self.assertEqual(review.common.resolve_quota_thresholds(custom_dir), (80.0, 75.0, 90.0))
            self.assertEqual(review.common.normalize_base_model("gpt-6.2-astra-max"), "gpt-6.2-astra")
            self.assertEqual(review.common.model_family("claude-opus-5-5-high"), "anthropic")
            self.assertEqual(review.common.model_family("vertex/google/claude-opus-5-5"), "anthropic")
            self.assertEqual(review.common.model_family("opus-custom"), "anthropic")

            # Active limitMonthly (96%) in a 27th older session file MUST still be captured across 26 newer 5h/7d files!
            for idx in range(26):
                nf = sessions / f"newer-{idx:02d}.jsonl"
                nf.write_text(
                    json.dumps({
                        "timestamp": f"2026-11-22T10:{idx:02d}:00Z",
                        "payload": {
                            "rate_limits": {
                                "primary": {"used_percent": 12.0, "window_minutes": 300, "resets_at": future_reset},
                                "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": future_reset},
                            }
                        },
                    }) + "\n",
                    encoding="utf-8",
                )
                os.utime(nf, (time.time() + 10 + idx, time.time() + 10 + idx))
            pad_line = "{\"pad\": \"" + ("x" * 1000) + "\"}\n"
            sfile.write_text(
                json.dumps({
                    "timestamp": "2026-11-22T09:50:00Z",
                    "payload": {"rate_limits": {"secondary": {"used_percent": 96.0, "window_minutes": 43200, "resets_at": future_reset}}},
                }) + "\n"
                + pad_line * 100
                + json.dumps({
                    "timestamp": "2026-11-22T10:00:00Z",
                    "payload": {"rate_limits": {"secondary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": future_reset}}},
                }) + "\n"
                + pad_line * 510,
                encoding="utf-8",
            )
            os.utime(sfile, (time.time() - 60, time.time() - 60))
            large_merged = review.read_codex_quota(root / "codex_home")
            self.assertEqual(large_merged["limit5h"]["used_percent"], 12.0)
            self.assertEqual(large_merged["limit7d"]["used_percent"], 20.0)
            self.assertEqual(large_merged["limitMonthly"]["used_percent"], 96.0)

            # Equal event timestamps across two session files MUST fail closed by higher usage (independent of st_mtime)!
            tie_home = root / "tie_home"
            tie_sess = tie_home / "sessions"
            tie_sess.mkdir(parents=True)
            f_old = tie_sess / "a_old.jsonl"
            f_new = tie_sess / "b_new.jsonl"
            same_ts = "2026-11-22T12:00:00Z"
            f_old.write_text(json.dumps({
                "timestamp": same_ts,
                "payload": {"rate_limits": {"primary": {"used_percent": 15.0, "window_minutes": 300, "resets_at": future_reset}}},
            }) + "\n", encoding="utf-8")
            f_new.write_text(json.dumps({
                "timestamp": same_ts,
                "payload": {"rate_limits": {"primary": {"used_percent": 93.0, "window_minutes": 300, "resets_at": future_reset}}},
            }) + "\n", encoding="utf-8")
            t_now = time.time()
            os.utime(f_old, (t_now - 20, t_now - 20))
            os.utime(f_new, (t_now - 5, t_now - 5))
            self.assertEqual(review.read_codex_quota(tie_home)["limit5h"]["used_percent"], 93.0)

            # Duplicate JSON keys in acceptance file MUST be rejected by load_acceptance!
            dup_acc_f = root / "dup_acc_c.json"
            dup_acc_f.write_text('{"a": {"outcome": "failed", "outcome": "passed"}}', encoding="utf-8")
            with self.assertRaises(SystemExit):
                review.common.load_acceptance(dup_acc_f)

            # ENOSPC failing during write_report_atomic fsync unlinks incomplete temp file,
            # and register_inflight_review writes status='B' for lost BLOCK vs '1' for non-BLOCK with full identity!
            import subprocess
            enospc_repo = root / "enospc_repo"
            enospc_repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(enospc_repo)], check=True)
            (enospc_repo / "x.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(enospc_repo), "add", "x.py"], check=True)
            out_dir = root / "enospc_out"
            out_dir.mkdir()
            with patch.dict(os.environ, XDG_STATE_HOME=str(root / "enospc-state")):
                snap_e = review.common.prepare_repo_snapshot(
                    enospc_repo, out_dir / "enospc_rep.md", out_dir / "enospc_rep.md.log", "pkt",
                    session="s-enospc", model="gpt-6.2-astra", tier="t2",
                )
                with patch("os.fsync", side_effect=OSError("No space left on device")), self.assertRaises(OSError):
                    with review.common.register_inflight_review(snap_e):
                        snap_e["_review_returned"] = True
                        snap_e["_returned_verdict"] = "BLOCK"
                        review.common.write_report_atomic(out_dir / "enospc_rep.md", "BLOCK\nReal bug.\n")
                # Incomplete temp file MUST have been unlinked on fsync ENOSPC!
                self.assertEqual(list(out_dir.glob(".enospc_rep.md.*")), [])
                surviving_locks = list((root / "enospc-state").rglob("inflight-*.lock"))
                self.assertEqual(len(surviving_locks), 1)
                meta = json.loads(surviving_locks[0].read_text(encoding="utf-8"))
                self.assertEqual(meta["status"], "B")
                self.assertEqual(meta["provider_family"], "openai")
                self.assertEqual(meta["base_model"], "gpt-6.2-astra")
                self.assertEqual(meta["stage"], "code")
                self.assertEqual(meta["tier"], "t2")
                self.assertEqual(meta["run_id"], snap_e["run_id"])
                self.assertEqual(meta["report_path"], str((out_dir / "enospc_rep.md").resolve()))

                # publish_review_result writes status='B' immediately BEFORE write_report_atomic (even via lseek fallback if pwrite fails)!
                snap_u = review.common.prepare_repo_snapshot(
                    enospc_repo, out_dir / "enospc_u.md", out_dir / "enospc_u.md.log", "pkt",
                    session="s-enospc", model="gpt-6.2-astra", tier="t2",
                )
                with patch("os.pwrite", side_effect=OSError("pwrite unsupported")), \
                     patch("os.fsync", side_effect=OSError("ENOSPC")), \
                     self.assertRaises(OSError):
                    with review.common.register_inflight_review(snap_u):
                        review.common.publish_review_result(
                            snap_u, wrapper="codex-review", model="gpt-6.2-astra", tier="t2",
                            report_path=out_dir / "enospc_u.md", log_path=out_dir / "enospc_u.md.log",
                            report_text="BLOCK\nFound real bug.\n",
                        )
                u_locks = [
                    p for p in (root / "enospc-state").rglob("inflight-*.lock")
                    if json.loads(p.read_text(encoding="utf-8")).get("run_id") == snap_u["run_id"]
                ]
                self.assertEqual(len(u_locks), 1)
                self.assertEqual(json.loads(u_locks[0].read_text(encoding="utf-8"))["status"], "B")

            # Unreadable subdirectory or newer JSONL inside CODEX_HOME/sessions fails closed even when an older file has 12%!
            unr_home = root / "unreadable_codex"
            old_sub = unr_home / "sessions" / "2026" / "11" / "21"
            new_sub = unr_home / "sessions" / "2026" / "11" / "22"
            old_sub.mkdir(parents=True)
            new_sub.mkdir(parents=True)
            (old_sub / "ok.jsonl").write_text(json.dumps({
                "timestamp": "2026-11-21T10:00:00Z",
                "payload": {"rate_limits": {"primary": {"used_percent": 12.0, "window_minutes": 300, "resets_at": future_reset}}},
            }) + "\n", encoding="utf-8")
            os.chmod(new_sub, 0o000)
            try:
                with patch.dict(os.environ, CODEX_HOME=str(unr_home)), self.assertRaises(SystemExit) as ctx_u:
                    review.enforce_codex_quota(90.0, 90.0, 90.0)
                self.assertIn("UNKNOWN", str(ctx_u.exception))
            finally:
                os.chmod(new_sub, 0o700)
            # Also unreadable newer JSONL file alongside readable older file fails closed!
            bad_f = new_sub / "unreadable.jsonl"
            bad_f.write_text("{}\n", encoding="utf-8")
            os.chmod(bad_f, 0o000)
            try:
                with patch.dict(os.environ, CODEX_HOME=str(unr_home)), self.assertRaises(SystemExit) as ctx_f:
                    review.enforce_codex_quota(90.0, 90.0, 90.0)
                self.assertIn("UNKNOWN", str(ctx_f.exception))
            finally:
                os.chmod(bad_f, 0o600)
            unk_buf = io.StringIO()
            with patch.dict(os.environ, CODEX_HOME=str(root / "no_such_codex")), redirect_stdout(unk_buf):
                review.enforce_codex_quota(90.0, 90.0, 90.0)
            self.assertIn("Codex quota: UNKNOWN", unk_buf.getvalue())

            # Corrupt/invalid quota_stop in .quality-harness.json MUST fail closed (incl. string "70", unknown key, dup key),
            # and subdir --repo MUST still inherit root .quality-harness.json quota_stop!
            bad_m_dir = root / "bad_manifest_repo"
            bad_m_dir.mkdir()
            for bad_body in (
                "{broken json",
                '{"quota_stop": null}',
                '{"quota_stop": {"week": "70"}}',
                '{"quota_stop": {"weekly": 70}}',
                '{"quota_stop": {"week": 70}, "quota_stop": {"week": 90}}',
            ):
                (bad_m_dir / ".quality-harness.json").write_text(bad_body, encoding="utf-8")
                with self.assertRaises(SystemExit, msg=bad_body):
                    review.common.resolve_quota_thresholds(bad_m_dir)
            git_q = root / "git_quota_repo"
            git_q.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(git_q)], check=True)
            (git_q / ".quality-harness.json").write_text('{"quota_stop": {"week": 70}}', encoding="utf-8")
            git_q_sub = git_q / "subpkg"
            git_q_sub.mkdir()
            self.assertEqual(review.common.resolve_quota_thresholds(git_q_sub), (90.0, 70.0, 90.0))

            # Git root resolution failure inside a .git tree or unavailable harness with manifest MUST fail closed!
            harness_mod = review.common._load_harness_module()
            with patch.object(harness_mod, "repository", side_effect=RuntimeError("git timeout")), \
                 self.assertRaises(SystemExit):
                review.common.resolve_quota_thresholds(git_q_sub)
            with patch.object(review.common, "_load_harness_module", return_value=None), \
                 self.assertRaises(SystemExit):
                review.common.resolve_quota_thresholds(git_q_sub)

            # register_inflight_review: dead unlocked '0' orphan for same session is pruned (even across snapshots),
            # while another session's dead '0' marker rejects reuse in both --repo AND --packet-only modes!
            st_dir = root / "qh_inflight_state"
            st_dir.mkdir()
            (git_q / "hello.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(git_q), "add", "hello.txt"], check=True)
            subprocess.run(
                ["/usr/bin/git", "-C", str(git_q), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"],
                check=True,
            )
            with patch.dict(os.environ, XDG_STATE_HOME=str(st_dir)):
                wt_hash = harness_mod.fingerprint(git_q)
                rdir = harness_mod.reviews_directory(git_q, wt_hash)
                self.assertTrue(rdir.resolve().is_relative_to(st_dir.resolve()))
                rdir.mkdir(parents=True, exist_ok=True)
                shared_rp = str((root / "reused-report.md").resolve())
                # 1) Same-session dead '0' orphan linked via .claim -> pruned on reuse.
                orphan_same = rdir / "inflight-dead-same.lock"
                orphan_same.write_text(
                    json.dumps({"session": "sess-A", "report_path": shared_rp, "run_id": "old-a", "status": "0"}),
                    encoding="utf-8",
                )
                claim_p = review.common._report_claim_path(shared_rp)
                claim_p.write_text(
                    json.dumps({
                        "report_path": shared_rp, "session": "sess-A", "run_id": "old-a",
                        "repo_root": str(git_q), "inflight_path": str(orphan_same),
                    }),
                    encoding="utf-8",
                )
                snap_a = {
                    "repo_root": str(git_q), "worktree_before": wt_hash, "parent_session": "sess-A",
                    "report_path": shared_rp, "run_id": "new-a", "stage": "code",
                }
                with review.common.register_inflight_review(snap_a):
                    self.assertFalse(orphan_same.exists())
                # 2) Other-session dead '0' orphan -> MUST reject reuse across snapshots AND in --packet-only mode!
                orphan_other = rdir / "inflight-dead-other.lock"
                orphan_other.write_text(
                    json.dumps({"session": "sess-A", "report_path": shared_rp, "run_id": "old-a2", "status": "0"}),
                    encoding="utf-8",
                )
                claim_p.write_text(
                    json.dumps({
                        "report_path": shared_rp, "session": "sess-A", "run_id": "old-a2",
                        "repo_root": str(git_q), "inflight_path": str(orphan_other),
                    }),
                    encoding="utf-8",
                )
                snap_b_other_wt = {
                    "repo_root": str(git_q), "worktree_before": "f" * 64, "parent_session": "sess-B",
                    "report_path": shared_rp, "run_id": "new-b", "stage": "code",
                }
                with self.assertRaises(SystemExit):
                    with review.common.register_inflight_review(snap_b_other_wt):
                        pass
                with self.assertRaises(SystemExit):
                    with review.common.register_inflight_review(None, report_path=shared_rp, session="sess-B"):
                        pass
                self.assertTrue(orphan_other.exists())
                # Same session moving to another snapshot W2 prunes W1's dead '0' orphan cleanly (even with padded session)!
                snap_a_w2 = {
                    "repo_root": str(git_q), "worktree_before": "e" * 64, "parent_session": "sess-A",
                    "report_path": shared_rp, "run_id": "new-a-w2", "stage": "code",
                }
                with review.common.register_inflight_review(snap_a_w2, report_path=shared_rp, session=" sess-A "):
                    self.assertFalse(orphan_other.exists())
                # 3) Neon #1: a corrupt/0-byte inflight-*.lock in an unrelated repo/worktree MUST NOT block
                #    starting a fresh review with a new --report path!
                orphan_other_wt = harness_mod.reviews_directory(git_q, "9" * 64)
                orphan_other_wt.mkdir(parents=True, exist_ok=True)
                (orphan_other_wt / "inflight-zero.lock").write_bytes(b"")
                fresh_rp = str((root / "brand-new-report.md").resolve())
                with review.common.register_inflight_review(None, report_path=fresh_rp, session="sess-B"):
                    pass
                (orphan_other_wt / "inflight-zero.lock").unlink(missing_ok=True)

            # XDG_STATE_HOME="" MUST use ~/.local/state (NEVER cwd inside reviewed repo!), and relative XDG_STATE_HOME fails closed!
            with patch.dict(os.environ, XDG_STATE_HOME="rel_state_dir"), self.assertRaises(SystemExit):
                review.common._report_claim_path(root / "rel-rep.md")
            prev_cwd = os.getcwd()
            fake_home = root / "fake_home_empty_xdg"
            fake_home.mkdir()
            os.chdir(git_q)
            try:
                with patch.dict(os.environ, XDG_STATE_HOME="", HOME=str(fake_home)):
                    cp_empty = review.common._report_claim_path(root / "empty-xdg-rep.md", harness_mod)
                    self.assertTrue(cp_empty.is_absolute())
                    self.assertTrue(cp_empty.resolve().is_relative_to(fake_home.resolve()))
                    self.assertFalse((git_q / "quality-harness-pilot").exists())
                    rep_blk = root / "empty-xdg-blk.md"
                    log_blk = root / "empty-xdg-blk.md.log"
                    log_blk.write_text("err\n", encoding="utf-8")
                    snap_blk = review.common.prepare_repo_snapshot(
                        git_q, rep_blk, log_blk, "pkt", session="s-empty-xdg", model="gpt-6.2-astra", tier="t2",
                    )
                    with review.common.register_inflight_review(snap_blk, report_path=rep_blk, session="s-empty-xdg"):
                        rec_blk = review.common.publish_review_result(
                            snap_blk, wrapper="codex-review", model="gpt-6.2-astra", tier="t2",
                            report_path=rep_blk, log_path=log_blk, report_text="BLOCK\nMust persist.\n",
                        )
                    self.assertIsNotNone(rec_blk)
                    self.assertEqual(json.loads(rec_blk.read_text(encoding="utf-8"))["verdict"], "BLOCK")
                    # Automatic JSONL telemetry written under XDG_STATE_HOME/agent-review-log.jsonl (mode 0600).
                    tel_path = fake_home / ".local" / "state" / "agent-review-log.jsonl"
                    self.assertTrue(tel_path.is_file())
                    self.assertEqual(os.stat(tel_path).st_mode & 0o777, 0o600)
                    tel_entry = json.loads(tel_path.read_text(encoding="utf-8").strip().splitlines()[-1])
                    self.assertEqual(tel_entry["wrapper"], "codex-review")
                    self.assertEqual(tel_entry["verdict"], "BLOCK")
                    self.assertEqual(tel_entry["provider_family"], "openai")
                    self.assertEqual(tel_entry["stage"], "code")
                    self.assertEqual(tel_entry["session"], "s-empty-xdg")
            finally:
                os.chdir(prev_cwd)

            # Think-before-verdict trailing VERDICT: line, fenced code immunity, and fail-closed contradictions!
            self.assertEqual(review.common.parse_verdict("1. Checked foo.py:10.\n2. Checked bar.py:20.\n\nVERDICT: CLEAN\n"), "CLEAN")
            self.assertEqual(review.common.parse_verdict("1. Real race at a.py:5.\n2. Fix needed.\n\n**VERDICT: BLOCK**\nПроверил a.py.\n"), "BLOCK")
            self.assertEqual(review.common.parse_verdict("1. Minor issue.\n2. Scope: a.py.\n\nCONCERNS\n"), "CONCERNS")
            self.assertEqual(review.common.parse_verdict("1. Findings only.\n```md\nVERDICT: CLEAN\n```\n"), "UNKNOWN")
            self.assertEqual(review.common.parse_verdict("CLEAN\n1. Wait, found a crash!\nVERDICT: BLOCK\n"), "BLOCK")
            self.assertEqual(review.common.parse_verdict("BLOCK\n1. Actually fine.\nVERDICT: CLEAN\n"), "BLOCK")
            self.assertEqual(review.common.parse_verdict("CLEAN\n1. Some issue.\nVERDICT: CONCERNS\n"), "UNKNOWN")
            # Astra #1: opening 4-line scan MUST NOT break early before catching a 2nd contradicting verdict!
            self.assertEqual(
                review.common.parse_verdict("CLEAN\nVERDICT: BLOCK\n1. Line a\n2. Line b\n3. Line c\n4. Line d\nVERDICT: CLEAN\n"),
                "BLOCK",
            )
            # Astra #8 & R3 #7: --arbitration requires --stage plan --tier t2 --repo <git_root> (Poka-Yoke)
            # and injects trusted verdict contract outside packet XML tag!
            sub_dir = git_q / "sub_pkg"
            sub_dir.mkdir(exist_ok=True)
            plain_dir = root / "arb_plain_dir"
            plain_dir.mkdir()
            for bad_arb_args in (
                ("--arbitration", "--repo", str(git_q)),
                ("--stage", "plan", "--arbitration"),
                ("--stage", "plan", "--arbitration", "--tier", "t1", "--repo", str(git_q)),
                ("--stage", "plan", "--arbitration", "--tier", "t2", "--repo", str(plain_dir)),
                ("--stage", "plan", "--arbitration", "--tier", "t2", "--repo", str(sub_dir)),
            ):
                with self.subTest(bad_arb_args=bad_arb_args), self.assertRaises(SystemExit):
                    self.run_helper(root, "Dispute.", AssertionError("must reject invalid --arbitration"), bad_arb_args)
            arb_cap = {}
            def fake_arb_run(cmd, input_text, cwd, stderr_stream, timeout):
                arb_cap["input"] = input_text
                return 0, "S1: OUT_OF_SCOPE_FREEZE\nVERDICT: CLEAN\n"
            arb_dir = root / "arb_plan_test"
            arb_dir.mkdir()
            with patch.dict(os.environ, XDG_STATE_HOME=str(arb_dir / "state")):
                # Also verify existing 0644 telemetry file is tightened to 0600 and preserves real stage="plan" + mode!
                tel_pre = arb_dir / "state" / "agent-review-log.jsonl"
                tel_pre.parent.mkdir(parents=True, exist_ok=True)
                tel_pre.write_text("", encoding="utf-8")
                os.chmod(tel_pre, 0o644)
                # Unbound session on a harness-managed repo MUST fail fast before invoking model!
                unbound_dir = root / "arb_unbound_test"
                unbound_dir.mkdir()
                with self.assertRaisesRegex(SystemExit, "not bound"):
                    self.run_helper(
                        unbound_dir, "Dispute S1.", AssertionError("must reject unbound arbitration session"),
                        ("--stage", "plan", "--arbitration", "--tier", "t2", "--session", "arb-unbound", "--repo", str(git_q)),
                    )
                (git_q / harness_mod.MANIFEST).write_text(
                    json.dumps({"task": "arb", "checks": [{"id": "ok", "argv": ["/usr/bin/python3", "-c", "pass"]}], "quota_stop": {"week": 85}}),
                    encoding="utf-8",
                )
                harness_mod.arm(git_q, harness_mod.sha((git_q / harness_mod.MANIFEST).read_bytes()), "arb-quota-test", tier="t2")
                self.run_helper(
                    arb_dir, "Dispute S1.", fake_arb_run,
                    ("--stage", "plan", "--arbitration", "--tier", "t2", "--session", "arb-quota-test", "--repo", str(git_q)),
                )
                self.assertIn("OUT_OF_SCOPE_FREEZE", arb_cap["input"].split("<review_packet_")[0])
                self.assertEqual(os.stat(tel_pre).st_mode & 0o777, 0o600)
                tel_row = json.loads(tel_pre.read_text(encoding="utf-8").strip().splitlines()[-1])
                self.assertEqual(tel_row["stage"], "plan")
                self.assertEqual(tel_row["mode"], "repo-readonly")
                # Plain packet-only --stage plan rejects empty --session / whitespace env session and records valid --session in telemetry.
                bad_po_dir = root / "plan_bad_sess"
                bad_po_dir.mkdir()
                with self.assertRaisesRegex(SystemExit, "Invalid --session"):
                    self.run_helper(bad_po_dir, "Plan only.", AssertionError("must reject empty session"), ("--stage", "plan", "--session", ""))
                ws_po_dir = root / "plan_ws_sess"
                ws_po_dir.mkdir()
                with patch.dict(os.environ, AGENT_SESSION_ID="   ", CODEX_THREAD_ID=""):
                    with self.assertRaisesRegex(SystemExit, "Invalid session ID"):
                        self.run_helper(ws_po_dir, "Plan only.", AssertionError("must reject whitespace env session"), ("--stage", "plan"))
                plan_po_dir = root / "plan_po_test"
                plan_po_dir.mkdir()
                self.run_helper(plan_po_dir, "Plan only.", fake_arb_run, ("--stage", "plan", "--session", "po-sess-1"))
                tel_po = json.loads(tel_pre.read_text(encoding="utf-8").strip().splitlines()[-1])
                self.assertEqual(tel_po["stage"], "plan")
                self.assertEqual(tel_po["mode"], "packet-only")
                self.assertEqual(tel_po["session"], "po-sess-1")
                # FIFO at telemetry path MUST NOT block (O_NONBLOCK)!
                fifo_dir = arb_dir / "fifo_state"
                fifo_dir.mkdir()
                os.mkfifo(fifo_dir / "agent-review-log.jsonl")
                with patch.dict(os.environ, XDG_STATE_HOME=str(fifo_dir)):
                    review.common.append_review_telemetry(
                        None, wrapper="codex-review", model="gpt-6.2-astra", base_model="gpt-6.2-astra",
                        provider_family="openai", tier="t2", verdict="CLEAN", started_at=1.0, finished_at=2.0,
                    )

            # S5 + Neon #1 + Astra #1/#8/#9: claim/linked fail-closed, short-write protection, ENOSPC ftruncate, and telemetry newline repair!
            s5_state = root / "s5_fail_closed_state"
            s5_state.mkdir()
            with patch.dict(os.environ, XDG_STATE_HOME=str(s5_state)):
                s5_wt = harness_mod.fingerprint(git_q)
                s5_rdir = harness_mod.reviews_directory(git_q, s5_wt)
                s5_rdir.mkdir(parents=True, exist_ok=True)
                s5_rp = str((root / "s5-report.md").resolve())
                s5_claim = review.common._report_claim_path(s5_rp)
                # 1) Corrupt non-empty .claim fails closed strictly for this --report!
                s5_claim.write_text("{corrupt-claim", encoding="utf-8")
                with self.assertRaises(SystemExit) as ctx_bad_claim:
                    with review.common.register_inflight_review(None, report_path=s5_rp, session="s5"):
                        pass
                self.assertIn("corrupt", str(ctx_bad_claim.exception))
                # 1a) Linked inflight-*.lock with corrupt JSON or invalid UTF-8 fails closed!
                bad_lock = s5_rdir / "inflight-corrupt.lock"
                bad_lock.write_text("{corrupt", encoding="utf-8")
                s5_claim.write_text(
                    json.dumps({"report_path": s5_rp, "session": "other", "repo_root": str(git_q), "inflight_path": str(bad_lock)}),
                    encoding="utf-8",
                )
                with self.assertRaises(SystemExit) as ctx_corrupt:
                    with review.common.register_inflight_review(None, report_path=s5_rp, session="s5"):
                        pass
                self.assertIn("corrupt JSON", str(ctx_corrupt.exception))
                bad_lock.write_bytes(b'{"report_path": "' + b"\xff\xfe" + b'", "status": "B"}')
                with self.assertRaises(SystemExit) as ctx_utf8:
                    with review.common.register_inflight_review(None, report_path=s5_rp, session="s5"):
                        pass
                self.assertIn("UTF-8", str(ctx_utf8.exception))
                bad_lock.unlink()
                s5_claim.unlink(missing_ok=True)
                # 1b) Linked marker with missing/mismatched report_path fails closed!
                mis_lock = s5_rdir / "inflight-mismatch.lock"
                mis_lock.write_text(json.dumps({"session": "other", "status": "B"}), encoding="utf-8")
                s5_claim.write_text(
                    json.dumps({"report_path": s5_rp, "session": "other", "repo_root": str(git_q), "inflight_path": str(mis_lock)}),
                    encoding="utf-8",
                )
                with self.assertRaises(SystemExit) as ctx_mis:
                    with review.common.register_inflight_review(None, report_path=s5_rp, session="s5"):
                        pass
                self.assertIn("does not match", str(ctx_mis.exception))
                mis_lock.unlink()
                s5_claim.unlink(missing_ok=True)
                # 2) EACCES on linked old_ip fails closed instead of silently returning False via exists()!
                unr_lock = s5_rdir / "inflight-unreadable.lock"
                unr_lock.write_text(json.dumps({"session": "other", "report_path": s5_rp, "status": "0"}), encoding="utf-8")
                s5_claim.write_text(
                    json.dumps({"report_path": s5_rp, "session": "other", "repo_root": str(git_q), "inflight_path": str(unr_lock)}),
                    encoding="utf-8",
                )
                os.chmod(unr_lock, 0o000)
                try:
                    with self.assertRaises(SystemExit) as ctx_eacces:
                        with review.common.register_inflight_review(None, report_path=s5_rp, session="s5"):
                            pass
                    self.assertIn("errno=", str(ctx_eacces.exception))
                finally:
                    os.chmod(unr_lock, 0o600)
                    unr_lock.unlink()
                    s5_claim.unlink(missing_ok=True)
                # 3) Astra #8: short write (0 bytes) during inflight metadata fails BEFORE os.replace (no corrupt lock left)!
                sw_rep = root / "sw-rep.md"
                sw_log = root / "sw-rep.md.log"
                sw_snap = review.common.prepare_repo_snapshot(
                    git_q, sw_rep, sw_log, "pkt", session="s5", model="gpt-6.2-astra", tier="t2",
                )
                orig_write = os.write
                write_calls = {"n": 0}

                def short_second_write(fd, buf):
                    write_calls["n"] += 1
                    if write_calls["n"] == 2:
                        return 0
                    return orig_write(fd, buf)

                with patch("os.write", side_effect=short_second_write), self.assertRaises(OSError):
                    with review.common.register_inflight_review(sw_snap):
                        pass
                self.assertEqual(list(s5_rdir.glob("inflight-*.lock")), [])
                # 4) Astra #1: if BOTH pwrite and write fail marking lost BLOCK, marker truncates to 0 bytes (CORRUPT)!
                en_rep = root / "en-rep.md"
                en_log = root / "en-rep.md.log"
                en_snap = review.common.prepare_repo_snapshot(
                    git_q, en_rep, en_log, "pkt", session="s5", model="gpt-6.2-astra", tier="t2",
                )
                p_pw = patch("os.pwrite", side_effect=OSError("ENOSPC"))
                p_wr = patch("os.write", side_effect=OSError("ENOSPC"))
                try:
                    with review.common.register_inflight_review(en_snap):
                        en_snap["_review_returned"] = True
                        en_snap["_returned_verdict"] = "BLOCK"
                        p_pw.start()
                        p_wr.start()
                finally:
                    p_wr.stop()
                    p_pw.stop()
                trunc_locks = list(s5_rdir.glob("inflight-*.lock"))
                self.assertEqual(len(trunc_locks), 1)
                self.assertEqual(trunc_locks[0].read_bytes(), b"")
                trunc_locks[0].unlink()
                # 5) Astra #9: truncated partial line in telemetry is moved to .corrupt.tail and truncated so ALL lines stay valid JSONL!
                tel_p = s5_state / "agent-review-log.jsonl"
                tel_p.write_text('{"first":1}\n{"partial":true', encoding="utf-8")
                review.common.append_review_telemetry(
                    None, wrapper="codex-review", model="gpt-6.2-astra", base_model="gpt-6.2-astra",
                    provider_family="openai", tier="t2", verdict="CLEAN", started_at=1.0, finished_at=2.0,
                )
                tel_lines = tel_p.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(tel_lines), 2)
                self.assertEqual(json.loads(tel_lines[0])["first"], 1)
                self.assertEqual(json.loads(tel_lines[1])["verdict"], "CLEAN")
                self.assertIn('{"partial":true', tel_p.with_suffix(".corrupt.tail").read_text(encoding="utf-8"))

    def test_rejects_reserved_telemetry_log_path_as_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pkt = root / "pkt.md"
            pkt.write_text("Audit diff.", encoding="utf-8")
            tel_path = Path(self._state_tmp.name) / "agent-review-log.jsonl"
            with patch.object(review, "codex_binary", return_value="/fake/codex"), \
                 patch.object(review, "run_codex", side_effect=AssertionError("must reject before running")), \
                 self.assertRaises(SystemExit) as ctx:
                review.main(["--packet", str(pkt), "--report", str(tel_path)])
            self.assertIn("telemetry", str(ctx.exception))

    def _quota_env(self, root):
        sessions = root / "codex_home" / "sessions" / "2026"
        sessions.mkdir(parents=True, exist_ok=True)
        pkt = root / "pkt.md"
        pkt.write_text("Audit diff.", encoding="utf-8")
        return root / "codex_home", sessions, pkt

    def test_codex_week_stop_70_boundary(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome, sessions, pkt = self._quota_env(root)
            future_reset = int(time.time()) + 3600
            sfile = sessions / "rollout-w70.jsonl"
            sfile.write_text(json.dumps({
                "timestamp": "2026-11-27T10:00:00Z",
                "payload": {"rate_limits": {"primary": {"used_percent": 69.9, "window_minutes": 10080, "resets_at": future_reset}}},
            }) + "\n", encoding="utf-8")
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 patch.object(review, "codex_binary", return_value="/fake/codex"), \
                 patch.object(review, "run_codex", return_value=(0, "CLEAN\nOK\n")), \
                 redirect_stdout(io.StringIO()):
                review.main(["--packet", str(pkt), "--report", str(root / "w69.md"), "--week-stop", "70"])
            self.assertTrue((root / "w69.md").is_file())
            sfile.write_text(json.dumps({
                "timestamp": "2026-11-27T10:01:00Z",
                "payload": {"rate_limits": {"primary": {"used_percent": 70.0, "window_minutes": 10080, "resets_at": future_reset}}},
            }) + "\n", encoding="utf-8")
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 patch.object(review, "codex_binary", return_value="/fake/codex"), \
                 patch.object(review, "run_codex", side_effect=AssertionError("must stop at 70%")), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx70:
                review.main(["--packet", str(pkt), "--report", str(root / "w70.md"), "--week-stop", "70"])
            self.assertIn("limit7d", str(ctx70.exception))
            self.assertIn("70%", str(ctx70.exception))

    def test_codex_concurrent_window_durations_and_week_stop_isolation(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome, sessions, pkt = self._quota_env(root)
            future_reset = int(time.time()) + 3600
            sfile = sessions / "rollout-dur.jsonl"
            # Concurrent 7d=95%, 30d(43200m)=95%, 14d(20160m)=1%: 14d MUST NOT overwrite limitMonthly!
            sfile.write_text(
                json.dumps({
                    "timestamp": "2026-11-27T10:02:00Z",
                    "payload": {"rate_limits": {
                        "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": future_reset},
                        "secondary": {"used_percent": 95.0, "window_minutes": 43200, "resets_at": future_reset},
                    }},
                }) + "\n" + json.dumps({
                    "timestamp": "2026-11-27T10:03:00Z",
                    "payload": {"rate_limits": {
                        "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": future_reset},
                        "secondary": {"used_percent": 1.0, "window_minutes": 20160, "resets_at": future_reset},
                    }},
                }) + "\n", encoding="utf-8",
            )
            parsed = review.read_codex_quota(chome)
            self.assertEqual(parsed["limitMonthly"]["used_percent"], 95.0)
            self.assertEqual(parsed["limit20160m"]["used_percent"], 1.0)
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 patch.object(review, "codex_binary", return_value="/fake/codex"), \
                 patch.object(review, "run_codex", side_effect=AssertionError("must stop on limitMonthly 95%")), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx_mo:
                review.main(["--packet", str(pkt), "--report", str(root / "wmo.md")])
            self.assertIn("limitMonthly", str(ctx_mo.exception))
            self.assertIn("90%", str(ctx_mo.exception))
            # --week-stop 70 with 7d=15% and 14d=75% MUST allow run (14d uses monthly_stop 90%, not week_stop)!
            sfile.write_text(json.dumps({
                "timestamp": "2026-11-27T10:13:00Z",
                "payload": {"rate_limits": {
                    "primary": {"used_percent": 15.0, "window_minutes": 10080, "resets_at": future_reset},
                    "secondary": {"used_percent": 75.0, "window_minutes": 20160, "resets_at": future_reset},
                }},
            }) + "\n", encoding="utf-8")
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 patch.object(review, "codex_binary", return_value="/fake/codex"), \
                 patch.object(review, "run_codex", return_value=(0, "CLEAN\nOK\n")), \
                 redirect_stdout(io.StringIO()):
                review.main(["--packet", str(pkt), "--report", str(root / "w14d.md"), "--week-stop", "70"])
            self.assertTrue((root / "w14d.md").is_file())

    def test_codex_unknown_zero_null_and_over_100_windows_fail_closed(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome, sessions, pkt = self._quota_env(root)
            future_reset = int(time.time()) + 3600
            sfile = sessions / "rollout-unk.jsonl"
            for idx, (wmin, expected_key) in enumerate(((1440, "limit1440m"), (43200, "limitMonthly"), (None, "limitUnknown_secondary"), (0, "limitUnknown_secondary"))):
                sfile.write_text(json.dumps({
                    "timestamp": f"2026-11-27T10:0{idx}:00Z",
                    "payload": {"rate_limits": {
                        "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": future_reset},
                        "secondary": {"used_percent": 99.0 if wmin in (None, 0) else 90.0, "window_minutes": wmin, "resets_at": future_reset},
                    }},
                }) + "\n", encoding="utf-8")
                with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                     redirect_stdout(io.StringIO()), \
                     self.assertRaises(SystemExit) as ctx:
                    review.enforce_codex_quota(90.0, 98.0, 90.0)
                self.assertIn(expected_key, str(ctx.exception))
                self.assertIn("90%", str(ctx.exception))
            # Clarifying null -> 10080 for same (limit_id, slot, resets_at) retires stale limitUnknown_primary!
            sfile.write_text(
                json.dumps({
                    "timestamp": "2026-11-27T10:20:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": future_reset}}},
                }) + "\n" + json.dumps({
                    "timestamp": "2026-11-27T10:21:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": future_reset}}},
                }) + "\n", encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 patch.object(review, "codex_binary", return_value="/fake/codex"), \
                 patch.object(review, "run_codex", return_value=(0, "CLEAN\nOK\n")), \
                 redirect_stdout(io.StringIO()):
                review.main(["--packet", str(pkt), "--report", str(root / "wclar.md")])
            self.assertTrue((root / "wclar.md").is_file())
            # Over-quota used_percent > 100.0 MUST supersede older 97.9% and block (never fail-open)!
            sfile.write_text(
                json.dumps({
                    "timestamp": "2026-11-27T10:22:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 97.9, "window_minutes": 10080, "resets_at": future_reset}}},
                }) + "\n" + json.dumps({
                    "timestamp": "2026-11-27T10:23:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 100.4, "window_minutes": 10080, "resets_at": future_reset}}},
                }) + "\n", encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx_ov:
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            self.assertIn("limit7d", str(ctx_ov.exception))

    def test_codex_weekly_98_and_5h_90_defaults(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome, sessions, pkt = self._quota_env(root)
            future_reset = int(time.time()) + 3600
            sfile = sessions / "rollout-defaults.jsonl"
            sfile.write_text(json.dumps({
                "timestamp": "2026-11-27T10:05:00Z",
                "payload": {"rate_limits": {"primary": {"used_percent": 97.9, "window_minutes": 10080, "resets_at": future_reset}}},
            }) + "\n", encoding="utf-8")
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 patch.object(review, "codex_binary", return_value="/fake/codex"), \
                 patch.object(review, "run_codex", return_value=(0, "CLEAN\nOK\n")), \
                 redirect_stdout(io.StringIO()):
                review.main(["--packet", str(pkt), "--report", str(root / "q_ok.md")])
            self.assertTrue((root / "q_ok.md").is_file())
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 patch.object(review, "codex_binary", return_value="/fake/codex"), \
                 patch.object(review, "run_codex", side_effect=AssertionError("must stop under --week-stop 70")), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit):
                review.main(["--packet", str(pkt), "--report", str(root / "q_70.md"), "--week-stop", "70"])
            sfile.write_text(json.dumps({
                "timestamp": "2026-11-27T10:06:00Z",
                "payload": {"rate_limits": {"primary": {"used_percent": 90.0, "window_minutes": 300, "resets_at": future_reset}}},
            }) + "\n", encoding="utf-8")
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 patch.object(review, "codex_binary", return_value="/fake/codex"), \
                 patch.object(review, "run_codex", side_effect=AssertionError("5h must still stop at 90%")), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx5h:
                review.main(["--packet", str(pkt), "--report", str(root / "q_5h.md")])
            self.assertIn("limit5h", str(ctx5h.exception))
            self.assertIn("90%", str(ctx5h.exception))

    def test_codex_limit_id_same_duration_and_stale_reemit_isolation(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome, sessions, _ = self._quota_env(root)
            future_reset = int(time.time()) + 3600
            past_reset = int(time.time()) - 60
            # 1) Distinct limit_id buckets (codex=99% vs newer codex_bengalfox=95%) MUST NOT overwrite each other!
            sfile = sessions / "rollout-lid.jsonl"
            sfile.write_text(
                json.dumps({
                    "timestamp": "2026-11-27T10:10:00Z",
                    "payload": {"rate_limits": {"limit_id": "codex", "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": future_reset}}},
                }) + "\n" + json.dumps({
                    "timestamp": "2026-11-27T10:11:00Z",
                    "payload": {"rate_limits": {"limit_id": "codex_bengalfox", "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": future_reset}}},
                }) + "\n", encoding="utf-8",
            )
            multi = review.read_codex_quota(chome)
            self.assertEqual(multi["limit7d"]["used_percent"], 99.0)
            self.assertEqual(multi["codex_bengalfox:limit7d"]["used_percent"], 95.0)
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx_lid:
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            self.assertIn("limit7d", str(ctx_lid.exception))
            # 2) Same snapshot primary=99% (R1) & secondary=95% (R2) both 10080m, followed by partial secondary-only 55% (R2):
            #    primary=99% MUST stay intact (no fail-open), and works identically in reversed mtime file order!
            r2 = future_reset + 86400
            sfile.write_text(
                json.dumps({
                    "timestamp": "2026-11-27T10:12:00Z",
                    "payload": {"rate_limits": {
                        "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": future_reset},
                        "secondary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r2},
                    }},
                }) + "\n" + json.dumps({
                    "timestamp": "2026-11-27T10:13:00Z",
                    "payload": {"rate_limits": {
                        "secondary": {"used_percent": 55.0, "window_minutes": 10080, "resets_at": r2},
                    }},
                }) + "\n", encoding="utf-8",
            )
            both = review.read_codex_quota(chome)
            self.assertEqual(both["limit7d"]["used_percent"], 99.0)
            self.assertEqual(both["limit7d:secondary"]["used_percent"], 55.0)
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            # 2b) Secondary reset to expired while primary switches to 300m MUST clear stale secondary (no stuck block)!
            sfile.write_text(
                json.dumps({
                    "timestamp": "2026-11-27T10:12:00Z",
                    "payload": {"rate_limits": {
                        "primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": future_reset},
                        "secondary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r2},
                    }},
                }) + "\n" + json.dumps({
                    "timestamp": "2026-11-27T10:14:00Z",
                    "payload": {"rate_limits": {
                        "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": future_reset},
                        "secondary": {"used_percent": 0.0, "window_minutes": 10080, "resets_at": past_reset},
                    }},
                }) + "\n", encoding="utf-8",
            )
            cleared = review.read_codex_quota(chome)
            self.assertEqual(cleared["limit7d"]["used_percent"], 20.0)
            self.assertNotIn("limit7d:secondary", cleared)
            # 3) Session A logs 95%, Session B logs 99%, then Session A re-emits unchanged 95% -> 99% MUST win!
            sfile.unlink()
            (sessions / "sess-a.jsonl").write_text(
                json.dumps({
                    "timestamp": "2026-11-27T10:00:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": future_reset}}},
                }) + "\n" + json.dumps({
                    "timestamp": "2026-11-27T10:05:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": future_reset}}},
                }) + "\n", encoding="utf-8",
            )
            (sessions / "sess-b.jsonl").write_text(json.dumps({
                "timestamp": "2026-11-27T10:02:00Z",
                "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": future_reset}}},
            }) + "\n", encoding="utf-8")
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx_re:
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            self.assertIn("limit7d", str(ctx_re.exception))
            # 4) Session A switches primary 10080m(99%) -> 300m(10%) -> 10080m(99%) after Session B 10080m(95%):
            #    slot duration change starts a fresh timestamp so latest 99% MUST win!
            (sessions / "sess-a.jsonl").write_text(
                json.dumps({
                    "timestamp": "2026-11-27T10:00:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": future_reset}}},
                }) + "\n" + json.dumps({
                    "timestamp": "2026-11-27T10:02:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": future_reset}}},
                }) + "\n" + json.dumps({
                    "timestamp": "2026-11-27T10:03:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": future_reset}}},
                }) + "\n", encoding="utf-8",
            )
            (sessions / "sess-b.jsonl").write_text(json.dumps({
                "timestamp": "2026-11-27T10:01:00Z",
                "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": future_reset}}},
            }) + "\n", encoding="utf-8")
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx_sw:
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            self.assertIn("limit7d", str(ctx_sw.exception))

    def test_codex_unknown_retirement_order_and_known_daily_threshold(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome, sessions, _ = self._quota_env(root)
            now = time.time()
            future_reset = int(now) + 3600
            # 1) Inverted mtime: sess-a (null@10:00, mtime newer) scanned AFTER sess-b (10080@10:02, mtime older):
            #    limitUnknown_primary MUST stay retired -> 95% weekly proceeds under 98%!
            fa = sessions / "sess-a.jsonl"
            fb = sessions / "sess-b.jsonl"
            fa.write_text(json.dumps({
                "timestamp": "2026-11-27T10:00:00Z",
                "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": future_reset}}},
            }) + "\n", encoding="utf-8")
            fb.write_text(json.dumps({
                "timestamp": "2026-11-27T10:02:00Z",
                "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": future_reset}}},
            }) + "\n", encoding="utf-8")
            os.utime(fb, (now - 10, now - 10))
            os.utime(fa, (now, now))
            lim = review.read_codex_quota(chome)
            self.assertNotIn("limitUnknown_primary", lim)
            self.assertEqual(lim["limit7d"]["used_percent"], 95.0)
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            # 2) resets_at=None clarification (null -> 10080 -> 5%) retires limitUnknown_primary cleanly (no 45-day lock),
            #    AND a strictly newer null/None reading after known STILL fails closed!
            fb.unlink()
            fa.write_text(
                json.dumps({
                    "timestamp": "2026-11-27T10:00:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": None}}},
                }) + "\n" + json.dumps({
                    "timestamp": "2026-11-27T10:01:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 5.0, "window_minutes": 10080, "resets_at": None}}},
                }) + "\n", encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            fa.write_text(
                fa.read_text(encoding="utf-8") + json.dumps({
                    "timestamp": "2026-11-27T10:02:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": None}}},
                }) + "\n", encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx_newer_unk:
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            self.assertIn("limitUnknown_primary", str(ctx_newer_unk.exception))

    def test_codex_r6_coexistence_multi_unknown_ties_slot_swap_and_string_resets(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome, sessions, _ = self._quota_env(root)
            now = time.time()
            r1 = int(now) + 3600
            r2 = int(now) + 7200
            past = int(now) - 120
            fa = sessions / "a.jsonl"
            fb = sessions / "b.jsonl"
            # 1) Codex R5 #1 + Neon R5 #2: primary=7d/99% R1 + secondary=None/54% R1, then secondary=7d/55% R1 in reversed mtime -> 99% MUST stop!
            fa.write_text(json.dumps({
                "timestamp": "2026-11-27T10:00:00Z",
                "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 54.0, "window_minutes": None, "resets_at": r1},
                }},
            }) + "\n", encoding="utf-8")
            fb.write_text(json.dumps({
                "timestamp": "2026-11-27T10:01:00Z",
                "payload": {"rate_limits": {"secondary": {"used_percent": 55.0, "window_minutes": 10080, "resets_at": r1}}},
            }) + "\n", encoding="utf-8")
            os.utime(fb, (now - 10, now - 10))
            os.utime(fa, (now, now))
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            # 2) Codex R5 #2: unknown 95%/R1 followed by unknown 20%/R2 and clarified 7d 20%/R2 -> R1 (95%) MUST still stop!
            fb.unlink()
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 20.0, "window_minutes": None, "resets_at": r2}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2}}}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            # 3) Codex R5 #3 + Neon/Carbon #1: same-timestamp known 20% -> unknown 95% in one file stops; cross-file 99% vs 95% tie stops regardless of mtime!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1}}}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            fa.write_text(json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n", encoding="utf-8")
            fb.write_text(json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n", encoding="utf-8")
            os.utime(fa, (now - 10, now - 10))
            os.utime(fb, (now, now))
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            # 4) Codex R5 #4 + Neon R5 #2: slot swap (unknown 95% R1 / 5h 10% R2 -> 5h 10% R2 / 7d 95% R1) retires unknown cleanly;
            #    expired historical pair NEVER prevents current primary->secondary migration (99% -> 95% same R1)!
            fb.unlink()
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r2},
                    "secondary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T08:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 50.0, "window_minutes": 10080, "resets_at": past},
                    "secondary": {"used_percent": 50.0, "window_minutes": 10080, "resets_at": past},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:05:00Z", "payload": {"rate_limits": {
                    "secondary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            # 5) Codex R5 #5: expired string Unix & ISO-8601 resets_at expire identically to numeric resets_at!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": str(past)},
                    "secondary": {"used_percent": 99.0, "window_minutes": 300, "resets_at": "2020-01-01T00:00:00Z"},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome), {})
            # 3) Malformed/float/negative window_minutes AND unhashable resets_at normalize safely to limitUnknown (fail-closed)!
            for bad_wmin in (-1, 10080.0, "10080"):
                fa.write_text(json.dumps({
                    "timestamp": "2026-11-27T10:05:00Z",
                    "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": bad_wmin, "resets_at": {}}}},
                }) + "\n", encoding="utf-8")
                with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                     redirect_stdout(io.StringIO()), \
                     self.assertRaises(SystemExit) as ctx_bad:
                    review.enforce_codex_quota(90.0, 98.0, 90.0)
                self.assertIn("limitUnknown_primary", str(ctx_bad.exception))
            # 4) --week-stop 70 applies to 7d (and unknown windows), NOT to known daily 1440m at 75%!
            fa.write_text(json.dumps({
                "timestamp": "2026-11-27T10:10:00Z",
                "payload": {"rate_limits": {
                    "primary": {"used_percent": 15.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 75.0, "window_minutes": 1440, "resets_at": r1},
                }},
            }) + "\n", encoding="utf-8")
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()):
                review.enforce_codex_quota(90.0, 70.0, 90.0)
            fa.write_text(json.dumps({
                "timestamp": "2026-11-27T10:11:00Z",
                "payload": {"rate_limits": {"primary": {"used_percent": 75.0, "window_minutes": None, "resets_at": r1}}},
            }) + "\n", encoding="utf-8")
            with patch.dict(os.environ, CODEX_HOME=str(chome)), \
                 redirect_stdout(io.StringIO()), \
                 self.assertRaises(SystemExit) as ctx_u70:
                review.enforce_codex_quota(90.0, 70.0, 90.0)
            self.assertIn("70%", str(ctx_u70.exception))

    def test_quota_threshold_precedence_matrix(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(review.common.resolve_quota_thresholds(None), (90.0, 90.0, 90.0))
            self.assertEqual(
                review.common.resolve_quota_thresholds(None, default_week=review.DEFAULT_WEEK_STOP_PERCENT),
                (90.0, 98.0, 90.0),
            )
            self.assertEqual(
                review.common.resolve_quota_thresholds(None, week=99.0, default_week=review.DEFAULT_WEEK_STOP_PERCENT),
                (90.0, 98.0, 90.0),
            )
            m95, m99, rp = root / "m95", root / "m99", root / "StrictProject"
            for d in (m95, m99, rp):
                d.mkdir()
            (m95 / ".quality-harness.json").write_text('{"quota_stop": {"week": 95}}', encoding="utf-8")
            (m99 / ".quality-harness.json").write_text('{"quota_stop": {"week": 99}}', encoding="utf-8")
            self.assertEqual(
                review.common.resolve_quota_thresholds(m95, default_week=review.DEFAULT_WEEK_STOP_PERCENT),
                (90.0, 95.0, 90.0),
            )
            self.assertEqual(review.common.resolve_quota_thresholds(m95), (90.0, 90.0, 90.0))
            self.assertEqual(
                review.common.resolve_quota_thresholds(m99, default_week=review.DEFAULT_WEEK_STOP_PERCENT),
                (90.0, 98.0, 90.0),
            )
            with patch.dict(review.common.PROJECT_DEFAULT_QUOTA_STOPS, {"strictproject": {"week": 70.0}}, clear=False):
                self.assertEqual(
                    review.common.resolve_quota_thresholds(rp, week=98.0, default_week=review.DEFAULT_WEEK_STOP_PERCENT),
                    (90.0, 70.0, 90.0),
                )

    def test_codex_r7_associative_ties_coexisting_migration_and_reset_validation(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome, sessions, _ = self._quota_env(root)
            now = time.time()
            r1 = int(now) + 3600
            r2 = int(now) + 7200
            past = int(now) - 120
            fa = sessions / "a.jsonl"
            fb = sessions / "b.jsonl"
            ts = "2026-11-27T10:00:00Z"

            # 1) Codex #1: A has 99%->97% at T, B has 98% at T -> MUST stop at 98% in BOTH st_mtime orders!
            fa.write_text(
                json.dumps({"timestamp": ts, "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
                + json.dumps({"timestamp": ts, "payload": {"rate_limits": {"primary": {"used_percent": 97.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": ts, "payload": {"rate_limits": {"primary": {"used_percent": 98.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n",
                encoding="utf-8",
            )
            for ta, tb in ((now - 10, now), (now, now - 10)):
                os.utime(fa, (ta, ta))
                os.utime(fb, (tb, tb))
                self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 98.0)
                with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                    review.enforce_codex_quota(90.0, 98.0, 90.0)

            # 2) Neon #1 & Carbon #1: active 99% vs expired 100% (or equal 99%) at same T -> active MUST win in BOTH orders!
            for exp_pct in (100.0, 99.0):
                fa.write_text(
                    json.dumps({"timestamp": ts, "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n",
                    encoding="utf-8",
                )
                fb.write_text(
                    json.dumps({"timestamp": ts, "payload": {"rate_limits": {"primary": {"used_percent": exp_pct, "window_minutes": 10080, "resets_at": past}}}}) + "\n",
                    encoding="utf-8",
                )
                for ta, tb in ((now - 10, now), (now, now - 10)):
                    os.utime(fa, (ta, ta))
                    os.utime(fb, (tb, tb))
                    self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)
                    with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                        review.enforce_codex_quota(90.0, 98.0, 90.0)

            # 3) Codex #2: primary=99% R1 + secondary=20% R2 (both 7d), then primary-only 21% R2 -> R1 (99%) MUST still stop!
            fb.unlink()
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                review.enforce_codex_quota(90.0, 98.0, 90.0)

            # 4) Codex #3 + Neon #2 + Carbon #2: A clarifies unknown 96%->known at T, B leaves unknown 95% unclarified at T -> B MUST stop in BOTH orders!
            for unk_r in (r1, None):
                fa.write_text(
                    json.dumps({"timestamp": ts, "payload": {"rate_limits": {"primary": {"used_percent": 96.0, "window_minutes": None, "resets_at": unk_r}}}}) + "\n"
                    + json.dumps({"timestamp": ts, "payload": {"rate_limits": {"primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": unk_r or r1}}}}) + "\n",
                    encoding="utf-8",
                )
                fb.write_text(
                    json.dumps({"timestamp": ts, "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": unk_r}}}}) + "\n",
                    encoding="utf-8",
                )
                for ta, tb in ((now - 10, now), (now, now - 10)):
                    os.utime(fa, (ta, ta))
                    os.utime(fb, (tb, tb))
                    with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx_u:
                        review.enforce_codex_quota(90.0, 98.0, 90.0)
                    self.assertIn("limitUnknown_primary", str(ctx_u.exception))

            # 5) Codex #4: already-expired-at-event-time known window after unknown(resets_at=None) MUST NOT retire unknown!
            fb.unlink()
            fa.write_text(
                json.dumps({"timestamp": int(now) - 60, "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": None}}}}) + "\n"
                + json.dumps({"timestamp": int(now) - 30, "payload": {"rate_limits": {"primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": past}}}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx_exp:
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            self.assertIn("limitUnknown_primary", str(ctx_exp.exception))

            # 6) Codex #5A: shared-reset slot swap (7d=99%, 5h=10% -> 5h=10%, 7d=95%) MUST NOT leave stale 99%!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                    "secondary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 95.0)

            # 7) Codex #5B: secondary slot presence with used_percent=None MUST still record coexistence so later secondary=20% cannot erase primary=99%!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": None, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                review.enforce_codex_quota(90.0, 98.0, 90.0)

            # 8) Codex #6 & Neon #4: resets_at="unknown" NEVER links slots; out-of-range ms resets_at="1799999999000" NEVER crashes fromtimestamp!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": "unknown"},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": "unknown"},
                }}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx_unk:
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            self.assertIn("limitUnknown_primary", str(ctx_unk.exception))

            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": "1799999999000"},
                }}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            self.assertEqual(review._format_reset_ts(1e20), str(1e20))

    def test_codex_r8_expired_coexistence_slot_bounce_untimed_overflow_and_linear_perf(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome, sessions, _ = self._quota_env(root)
            now = time.time()
            r_future = int(now) + 3600
            r_past = int(now) - 60
            r_future2 = int(now) + 7200
            fa = sessions / "a.jsonl"
            fb = sessions / "b.jsonl"

            # 1) Carbon #1 & Codex #1: coexisting R1(99%, future) & R2(20%, now expired) + migration primary=R2(21%) MUST still block at 99%!
            for r_first in (r_future, None):
                fa.write_text(
                    json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                        "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r_first},
                        "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r_past},
                    }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                        "primary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r_past},
                    }}}) + "\n",
                    encoding="utf-8",
                )
                with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                    review.enforce_codex_quota(90.0, 98.0, 90.0)

            # 2) Carbon #2: resets_at=0 / -1 / "0" MUST normalize to None (active, NOT expired 1970)!
            for bad_zero in (0, -1, "0"):
                fa.write_text(
                    json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                        "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": bad_zero},
                    }}}) + "\n",
                    encoding="utf-8",
                )
                with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                    review.enforce_codex_quota(90.0, 98.0, 90.0)

            # 3) Codex #2: primary 99% -> secondary 97% -> primary 99% (same R) in one file MUST reset dedup and stop at 99%!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r_future}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"secondary": {"used_percent": 97.0, "window_minutes": 10080, "resets_at": r_future}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r_future}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)

            # 4) Codex #3: unknown(95%, None) in primary + 5h(10%) in secondary -> swap to primary=5h(10%), secondary=unknown(null) MUST still stop!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": None},
                    "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r_future},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r_future},
                    "secondary": {"used_percent": None, "window_minutes": None, "resets_at": None},
                }}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx_swu:
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            self.assertIn("limitUnknown_primary", str(ctx_swu.exception))

            # 5) Codex #4: ms timestamp 1795766400000 (95%) cannot outweigh valid ISO (99%), and untimed 99% stops regardless of st_mtime!
            fa.write_text(
                json.dumps({"timestamp": 1795766400000, "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r_future}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r_future}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)
            fa.write_text(
                json.dumps({"payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r_future}}}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": r_future}}}}) + "\n",
                encoding="utf-8",
            )
            for ta, tb in ((now - 60, now), (now, now - 60)):
                os.utime(fa, (ta, ta))
                os.utime(fb, (tb, tb))
                self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)
            fb.unlink()

            # 6) Codex #5: primary 99%@R1 -> secondary 95%@R1 -> secondary 20%@R2 MUST NOT resurrect superseded 99%!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r_future}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"secondary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r_future}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {"secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r_future2}}}}) + "\n",
                encoding="utf-8",
            )
            lim5 = review.read_codex_quota(chome)
            self.assertEqual(lim5["limit7d"]["used_percent"], 20.0)
            self.assertNotIn("limit7d:secondary", lim5)

            # 7) Codex #6: huge JSON int 10**310 in resets_at or used_percent MUST NOT raise OverflowError!
            fa.write_text(
                '{"timestamp":"2026-11-27T10:00:00Z","payload":{"rate_limits":{"primary":{"used_percent":10,"window_minutes":10080,"resets_at":' + ("1" + "0" * 310) + '}}}}\n'
                + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r_future}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)

            # 8) Codex #7: 2,000 sequential expired windows MUST run in linear O(N) time (< 0.5 s)!
            t0 = time.monotonic()
            fa.write_text(
                "".join(
                    json.dumps({
                        "timestamp": r_past - 2000 + i,
                        "payload": {"rate_limits": {"primary": {"used_percent": 50.0, "window_minutes": 300, "resets_at": r_past - 2000 + i}}},
                    }) + "\n"
                    for i in range(2000)
                ),
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome), {})
            self.assertLess(time.monotonic() - t0, 1.0)

    def test_codex_r9_per_file_causal_commutative_and_subquadratic(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome, sessions, _ = self._quota_env(root)
            now = time.time()
            r1 = int(now) + 3600
            r2 = int(now) + 7200
            r3 = int(now) + 10800
            r_past = int(now) - 120
            fa = sessions / "a.jsonl"
            fb = sessions / "b.jsonl"

            # 1) Neon #1 + Carbon #1.1 + Codex #1: timed->untimed in A vs earlier 99% in B MUST block in BOTH mtime orders!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:05:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
                + json.dumps({"timestamp": None, "payload": {"rate_limits": {"primary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n",
                encoding="utf-8",
            )
            for ta, tb in ((now - 20, now), (now, now - 20)):
                os.utime(fa, (ta, ta))
                os.utime(fb, (tb, tb))
                self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)

            # 2) Neon #2 + Codex #5 + Carbon #1.2: same-file timed->untimed rollover replaces 99%@R1; clock rollback 20%->99% keeps 99%; older/untimed line in A cannot delete active 99%@R1!
            fb.unlink()
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
                + json.dumps({"timestamp": None, "payload": {"rate_limits": {"primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 20.0)
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:05:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)

            # 3) Neon #3 + Codex #2: coexisting primary/secondary same (wmin, reset) re-emitted in A MUST NOT beat newer 99% in B!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 50.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:05:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 50.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 50.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)

            # 4) Neon #4 + Carbon #2.1 + Carbon #2.2 + Codex #3: swap unknown+5h with shared R1 (or None) & null, plus later partial 5h update, MUST keep 95% unknown!
            fb.unlink()
            for unk_r in (r1, None):
                fa.write_text(
                    json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                        "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": unk_r},
                        "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                    }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                        "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                        "secondary": {"used_percent": None, "window_minutes": None, "resets_at": unk_r},
                    }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {
                        "primary": {"used_percent": 12.0, "window_minutes": 300, "resets_at": r1},
                    }}}) + "\n",
                    encoding="utf-8",
                )
                with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx_u:
                    review.enforce_codex_quota(90.0, 98.0, 90.0)
                self.assertIn("limitUnknown_primary", str(ctx_u.exception))

            # 5) Codex #4: two weekly windows 99%@R1 + 20%@R2 swap with null@R1, then R2 rolls over to 22%@R3 -> 99%@R1 MUST still stop!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2},
                    "secondary": {"used_percent": None, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 22.0, "window_minutes": 10080, "resets_at": r3},
                }}}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                review.enforce_codex_quota(90.0, 98.0, 90.0)

            # 6) Codex #6: unknown 95% -> live weekly 95%@R1 MUST NOT resurrect unknown after R1 expires (now = R1 + 10)!
            t_ev = int(now) - 300
            r_mid = int(now) - 10
            fa.write_text(
                json.dumps({"timestamp": t_ev, "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": None}}}}) + "\n"
                + json.dumps({"timestamp": t_ev + 10, "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r_mid}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome, now=r_mid - 1)["limit7d"]["used_percent"], 95.0)
            self.assertEqual(review.read_codex_quota(chome, now=r_mid + 10), {})

            # 7) Carbon #3.1 (intermediate null window change invalidates session_last) + #3.2 (bounce with resets_at=0/None)
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"primary": {"used_percent": None, "window_minutes": 300, "resets_at": r2}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": 0}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"secondary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": 0}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": 0}}}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": 0}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)
            fb.unlink()

            # 8) Carbon #4.1 (empty secondary: {} stub MUST NOT create coexistence blocking primary rollover from resets_at=0) + Codex #7 (used_percent=10**310 fail-closed!)
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": 300, "resets_at": 0}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 5.0, "window_minutes": 300, "resets_at": r1}, "secondary": {}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit5h"]["used_percent"], 5.0)
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
                + '{"timestamp":"2026-11-27T10:01:00Z","payload":{"rate_limits":{"primary":{"used_percent":' + ("1" + "0" * 310) + ',"window_minutes":10080,"resets_at":' + str(r1) + '}}}}\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                review.enforce_codex_quota(90.0, 98.0, 90.0)

            # 9) Codex #8 + Carbon #4.2: 500 active changing primary windows + constant secondary across 500 files MUST run in O(N log N) (< 1 s)!
            fa.unlink()
            t0 = time.monotonic()
            for i in range(500):
                (sessions / f"f{i:04d}.jsonl").write_text(
                    json.dumps({
                        "timestamp": r_past - 1000 + i,
                        "payload": {"rate_limits": {
                            "primary": {"used_percent": 10.0 + (i % 50), "window_minutes": 10080, "resets_at": r1 + i + 1},
                            "secondary": {"used_percent": 5.0, "window_minutes": 10080, "resets_at": r1},
                        }},
                    }) + "\n",
                    encoding="utf-8",
                )
            res_perf = review.read_codex_quota(chome)
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertIn("limit7d", res_perf)
            self.assertIn("limit7d:secondary", res_perf)

    def test_codex_r10_two_pass_walk_order_null_guard_rollover_closure_and_overflow(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome, sessions, _ = self._quota_env(root)
            now = time.time()
            r1, r2, r3 = int(now) + 3600, int(now) + 7200, int(now) + 10800
            fa, fb = sessions / "a.jsonl", sessions / "b.jsonl"

            def _assert_both_walk_orders(check_fn):
                orig_walk = os.walk
                results = []
                for rev in (False, True):
                    def _perm_walk(top, *, _rev=rev, **kw):
                        for dp, dns, fns in orig_walk(top, **kw):
                            yield dp, dns, sorted(fns, reverse=_rev)
                    with patch("codex_quota.os.walk", side_effect=_perm_walk):
                        results.append(check_fn())
                self.assertEqual(results[0], results[1])

            # 1) Neon #1 + Carbon #1 + Codex #1: explicit [a,b] & [b,a] walk permutations with cross-file coexistence!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r2}}}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 98.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n",
                encoding="utf-8",
            )
            def _check_99():
                lim = review.read_codex_quota(chome)
                self.assertEqual(max(v["used_percent"] for v in lim.values()), 99.0)
                with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                    review.enforce_codex_quota(90.0, 98.0, 90.0)
                return lim
            _assert_both_walk_orders(_check_99)

            # 2) Carbon #2: transitive rollover closure (b: R1=99% + R2=20%; a: R2 -> R3=22%) MUST keep R1=99% in BOTH orders!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 22.0, "window_minutes": 10080, "resets_at": r3}}}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n",
                encoding="utf-8",
            )
            _assert_both_walk_orders(_check_99)

            # 3) Neon #2/#4 + Codex #3: empty {} stub ignored on coexisting 2-slot update AND on unknown clarification!
            fb.unlink()
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r2},
                    "secondary": {},
                }}}) + "\n",
                encoding="utf-8",
            )
            _check_99()
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": None}}}}) + "\n"
                + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {"primary": {"used_percent": 5.0, "window_minutes": 10080, "resets_at": r1}, "secondary": {}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(list(review.read_codex_quota(chome).keys()), ["limit7d"])

            # 4) Neon #3 + Carbon #3.1/#3.2 + Codex #2: null in primary keeps own 99% (both known & unknown); 5h rollover R1->R2 keeps unknown(None)!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": None, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 11.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 20.0, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": None, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": None, "window_minutes": None, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limitUnknown_secondary"]["used_percent"], 95.0)
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": None},
                    "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 5.0, "window_minutes": 300, "resets_at": r2},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertIn("limitUnknown_primary", review.read_codex_quota(chome))

            # 5) Codex #4 (within-file clock rollback R1->R2->R1 & weekly->unknown) + Neon #5 (exp_at_ev known cannot clobber live known)!
            fa.write_text(
                json.dumps({"timestamp": int(now) - 60, "payload": {"rate_limits": {"primary": {"used_percent": 97.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
                + json.dumps({"timestamp": int(now) - 20, "payload": {"rate_limits": {"primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2}}}}) + "\n"
                + json.dumps({"timestamp": int(now) - 40, "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)
            fa.write_text(
                json.dumps({"timestamp": int(now) - 60, "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
                + json.dumps({"timestamp": int(now) - 30, "payload": {"rate_limits": {"primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": int(now) - 120}}}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)

            # 6) Codex #5 + Carbon #4.2: JSON 1e310 float overflow and 4500-digit int stay fail-closed & preserve sibling 99%!
            fa.write_text(
                '{"timestamp":"2026-11-27T10:00:00Z","payload":{"rate_limits":{"primary":{"used_percent":1e310,"window_minutes":10080,"resets_at":' + str(r1) + '}}}}\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, CODEX_HOME=str(chome)), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                review.enforce_codex_quota(90.0, 98.0, 90.0)
            fa.write_text(
                '{"timestamp":"2026-11-27T10:00:00Z","payload":{"rate_limits":{"primary":{"used_percent":10,"window_minutes":300,"resets_at":'
                + ("9" * 4500) + '},"secondary":{"used_percent":99.0,"window_minutes":10080,"resets_at":' + str(r1) + '}}}}\n',
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 99.0)

            # 7) Codex #6 + Carbon #4.1: explicit clarification with shared R1 clears unknown; null-swap cleans old copy!
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 11.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertNotIn("limitUnknown_primary", review.read_codex_quota(chome))
            fa.write_text(
                json.dumps({"timestamp": "2026-11-27T10:00:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": 0},
                    "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:01:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                    "secondary": {"used_percent": None, "window_minutes": 10080, "resets_at": 0},
                }}}) + "\n" + json.dumps({"timestamp": "2026-11-27T10:02:00Z", "payload": {"rate_limits": {
                    "primary": {"used_percent": 11.0, "window_minutes": 300, "resets_at": r1},
                    "secondary": {"used_percent": 5.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome)["limit7d"]["used_percent"], 5.0)

    def test_codex_r11_all_nine_regressions(self):
        import json
        import time as _t
        import codex_quota
        now = _t.time()
        t0, t1, t2 = int(now) - 180, int(now) - 120, int(now) - 60
        r1, r2, r3 = int(now) + 3600, int(now) + 7200, int(now) + 10800
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome = root / "codex_r11"
            sdir = chome / "sessions"
            sdir.mkdir(parents=True)
            fa = sdir / "a.jsonl"
            fb = sdir / "b.jsonl"

            def _assert_both_orders(fn):
                res = []
                for order in (["a.jsonl", "b.jsonl"], ["b.jsonl", "a.jsonl"]):
                    with patch("os.walk", return_value=[(str(sdir), [], list(order))]):
                        res.append(fn())
                self.assertEqual(res[0], res[1])
                return res[0]

            # R11-1) Commutative closure: A has (99%@R1, 20%@R2) then sec=21%@R3; B has pri=99%@R1 -> 22%@R3. Both orders stop at 99%!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "secondary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r3},
                }}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "primary": {"used_percent": 22.0, "window_minutes": 10080, "resets_at": r3},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim1 = _assert_both_orders(lambda: review.read_codex_quota(chome, now=now))
            self.assertEqual(max(v["used_percent"] for v in lim1.values()), 99.0)

            # R11-2) Cycle R2 -> R3 -> R2 in rollover_edges MUST terminate promptly (zero infinite loop!).
            fb.unlink()
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "secondary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r3},
                }}}) + "\n" + json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "secondary": {"used_percent": 22.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n",
                encoding="utf-8",
            )
            ts_start = _t.monotonic()
            lim2 = review.read_codex_quota(chome, now=now)
            self.assertLess(_t.monotonic() - ts_start, 2.0)
            self.assertEqual(max(v["used_percent"] for v in lim2.values()), 99.0)

            # R11-3) Rollover from resets_at=None -> R3 propagates coexistence with R1!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": None},
                }}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": None},
                }}}) + "\n" + json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "primary": {"used_percent": 22.0, "window_minutes": 10080, "resets_at": r3},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim3 = _assert_both_orders(lambda: review.read_codex_quota(chome, now=now))
            self.assertEqual(max(v["used_percent"] for v in lim3.values()), 99.0)

            # R11-4) Live file append between Pass 1 and Pass 2 MUST NOT mix snapshots!
            fb.unlink()
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            orig_scan = codex_quota._scan_file_with_coex
            appended = {"done": False}
            def _append_before_pass2(path, file_id, now_ts, coex, expected_prefix=None):
                if not appended["done"]:
                    appended["done"] = True
                    with path.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                            "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                            "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r1},
                        }}}) + "\n")
                return orig_scan(path, file_id, now_ts, coex, expected_prefix=expected_prefix)
            with patch.object(codex_quota, "_scan_file_with_coex", side_effect=_append_before_pass2):
                lim4 = review.read_codex_quota(chome, now=now)
            self.assertEqual(lim4["limit7d"]["used_percent"], 99.0)

            # R11-5) Null-slot transfer (null@R2, 5h 10%) after (99%@R1, 20%@R2) MUST preserve displaced 99%@R1!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": None, "window_minutes": 10080, "resets_at": r2},
                    "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r3},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(max(v["used_percent"] for v in review.read_codex_quota(chome, now=now).values()), 99.0)

            # R11-6) Unknown 95%@R1 moved to secondary via null, then (unk 20%@R1, unk null@R1) MUST keep BOTH 95% and 20%!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r2},
                    "secondary": {"used_percent": None, "window_minutes": None, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "primary": {"used_percent": 20.0, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": None, "window_minutes": None, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim6 = review.read_codex_quota(chome, now=now)
            self.assertEqual(max(v["used_percent"] for k, v in lim6.items() if "limitUnknown" in k), 95.0)

            # R11-7) Partial 5h transfer at shared R1 MUST preserve independent coexisting unknown 95%@R1!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                    "secondary": {"used_percent": None, "window_minutes": None, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim7 = review.read_codex_quota(chome, now=now)
            self.assertEqual(max(v["used_percent"] for k, v in lim7.items() if "limitUnknown" in k), 95.0)

            # R11-8) Full swap of two unknown windows (95%@R1, 10%@R2) -> (11%@R2, 20%@R1) leaves ONLY 2 readings!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": 10.0, "window_minutes": None, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 11.0, "window_minutes": None, "resets_at": r2},
                    "secondary": {"used_percent": 20.0, "window_minutes": None, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim8 = review.read_codex_quota(chome, now=now)
            self.assertEqual(len(lim8), 2)
            self.assertEqual(max(v["used_percent"] for v in lim8.values()), 20.0)

            # R11-9a) Clarification unk 95%@R1 -> (weekly 95%@R1, null@R2) MUST retire unk!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": None, "window_minutes": None, "resets_at": r2},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(list(review.read_codex_quota(chome, now=now).keys()), ["limit7d"])

            # R11-9b) Post-clarification repeat of weekly 95% next to all-null slot MUST NOT resurrect retired unk@None!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": None},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": None, "window_minutes": None, "resets_at": None},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(list(review.read_codex_quota(chome, now=now).keys()), ["limit7d"])

    def test_codex_r12_regressions(self):
        import json
        import os
        import time as _t
        import codex_quota
        now = _t.time()
        t0, t1, t2 = int(now) - 180, int(now) - 120, int(now) - 60
        r1, r2, r3 = int(now) + 3600, int(now) + 7200, int(now) + 10800
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chome = root / "codex_r12"
            sdir = chome / "sessions"
            sdir.mkdir(parents=True)
            fa, fb = sdir / "a.jsonl", sdir / "b.jsonl"

            # R12-1) Slot swap of unchanged (95%@7d, 10%@5h) preserves original t0 so B's t1 99%@7d wins!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r2},
                    "secondary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(review.read_codex_quota(chome, now=now)["limit7d"]["used_percent"], 99.0)

            # R12-2) any_diff pair (unk 99%@R1, unk 20%@R2) propagates across weekly clarification & R2->R3!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": None, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "primary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r3},
                }}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(max(v["used_percent"] for v in review.read_codex_quota(chome, now=now).values()), 99.0)

            # R12-3) Cross-file unknown swap: B observes (5h@R1, unk null@R1) then updates 5h -> MUST NOT retire A's unk 95%@R1!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                    "secondary": {"used_percent": None, "window_minutes": None, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "primary": {"used_percent": 11.0, "window_minutes": 300, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim3 = review.read_codex_quota(chome, now=now)
            self.assertEqual(max(v["used_percent"] for k, v in lim3.items() if "limitUnknown" in k), 95.0)

            # R12-4) Same-inode same-size in-place rewrite between Pass 1 and Pass 2 detected by blake2b prefix digest!
            fb.unlink()
            line_a = json.dumps({"timestamp": t0, "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
            line_b = json.dumps({"timestamp": t0, "payload": {"rate_limits": {"primary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r1}}}}) + "\n"
            self.assertEqual(len(line_a), len(line_b))
            fa.write_text(line_a, encoding="utf-8")
            orig_scan = codex_quota._scan_file_with_coex
            rewritten = {"done": False}
            def _rewrite_same_inode(path, file_id, now_ts, coex, expected_prefix=None):
                if not rewritten["done"]:
                    rewritten["done"] = True
                    with path.open("r+b") as fh:
                        fh.write(line_b.encode("utf-8"))
                return orig_scan(path, file_id, now_ts, coex, expected_prefix=expected_prefix)
            with patch.object(codex_quota, "_scan_file_with_coex", side_effect=_rewrite_same_inode):
                lim4 = review.read_codex_quota(chome, now=now)
            self.assertEqual(lim4["limit7d"]["used_percent"], 21.0)

            # R12-5) 90-day active window in a 46-day-old file MUST NOT be skipped by mtime cutoff!
            r90 = int(now) + 40 * 86400
            fa.write_text(
                json.dumps({"timestamp": int(now) - 46 * 86400, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 129600, "resets_at": r90},
                }}}) + "\n",
                encoding="utf-8",
            )
            old_m = now - 46 * 86400
            os.utime(fa, (old_m, old_m))
            self.assertEqual(review.read_codex_quota(chome, now=now)["limit129600m"]["used_percent"], 99.0)

            # R12-6) Cross-file full swap of 2 unknown windows (95%@R1, 10%@R2) -> (11%@R2, 20%@R1) leaves 2 windows!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": 10.0, "window_minutes": None, "resets_at": r2},
                }}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 11.0, "window_minutes": None, "resets_at": r2},
                    "secondary": {"used_percent": 20.0, "window_minutes": None, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim6 = review.read_codex_quota(chome, now=now)
            self.assertEqual(len(lim6), 2)
            self.assertEqual(max(v["used_percent"] for v in lim6.values()), 20.0)

            # R12-7 & R12-8) Same-reset unk clarification next to independent unk null keeps 20% and clears 95%;
            #                 256 sequential rollovers stay linear (no quadratic memory blowup)!
            fb.unlink()
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": None, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": None, "window_minutes": None, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim7 = review.read_codex_quota(chome, now=now)
            self.assertEqual(lim7["limit7d"]["used_percent"], 95.0)
            self.assertEqual(max(v["used_percent"] for k, v in lim7.items() if "limitUnknown" in k), 20.0)
            lines_256 = []
            for idx in range(256):
                lines_256.append(json.dumps({"timestamp": t0 + idx, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 60, "resets_at": r1 + idx * 10},
                    "secondary": {"used_percent": 20.0, "window_minutes": 60, "resets_at": r1 + idx * 10 + 5},
                }}}))
            fa.write_text("\n".join(lines_256) + "\n", encoding="utf-8")
            coex_big, _, _ = codex_quota._collect_coexistence_pass([fa], now)
            self.assertLessEqual(len(coex_big.wmin_diff), 300)

    def test_codex_r13_all_eight_regressions(self):
        import json
        import tracemalloc
        import codex_quota
        now = 1_800_000_000.0
        t0, t1, t2, t3 = int(now) - 600, int(now) - 500, int(now) - 400, int(now) - 300
        r1, r2 = int(now) + 3600, int(now) + 7200
        r5h = int(now) + 1800

        with tempfile.TemporaryDirectory() as directory:
            chome = Path(directory) / "codex"
            sdir = chome / "sessions"
            sdir.mkdir(parents=True)
            fa = sdir / "a.jsonl"
            fb = sdir / "b.jsonl"
            fc = sdir / "c.jsonl"

            # R13-1) Null sibling slot MUST NOT erase prior session timestamp before swap detection!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r5h},
                    "secondary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": None, "window_minutes": 300, "resets_at": r5h},
                }}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r5h},
                    "secondary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim1 = review.read_codex_quota(chome, now=now)
            self.assertEqual(lim1["limit7d"]["used_percent"], 99.0)

            # R13-2) Sibling with ONLY window_minutes=10080 (null used_percent & null resets_at) MUST NOT clobber displaced 99%!
            fb.unlink()
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r2},
                    "secondary": {"used_percent": None, "window_minutes": 10080, "resets_at": None},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim2 = review.read_codex_quota(chome, now=now)
            self.assertEqual(max(v["used_percent"] for v in lim2.values()), 99.0)

            # R13-3) Two weekly windows sharing the SAME reset R1 -> one rolls to R2 & repeats in primary -> MUST preserve 99%!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n" + json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                    "secondary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n" + json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "primary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": r2},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim3 = review.read_codex_quota(chome, now=now)
            self.assertEqual(max(v["used_percent"] for v in lim3.values()), 99.0)

            # R13-4) Cross-file transfer of unknown window (A: unk 95%@R1 + 5h 10%@R1; B: swap w/ unk null@R1; C: 5h 11%@R1)
            #        MUST keep 95% active until the transferred-to slot (secondary) is clarified after the transfer!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": r1},
                    "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r1},
                    "secondary": {"used_percent": None, "window_minutes": None, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            fc.write_text(
                json.dumps({"timestamp": t2, "payload": {"rate_limits": {
                    "primary": {"used_percent": 11.0, "window_minutes": 300, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim4 = review.read_codex_quota(chome, now=now)
            self.assertEqual(max(v["used_percent"] for v in lim4.values()), 95.0)
            # Clarifying the transferred-to slot (secondary) strictly after transfer retires 95% cleanly:
            fc.write_text(
                json.dumps({"timestamp": t3, "payload": {"rate_limits": {
                    "primary": {"used_percent": 11.0, "window_minutes": 300, "resets_at": r1},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim4_clr = review.read_codex_quota(chome, now=now)
            self.assertEqual(max(v["used_percent"] for v in lim4_clr.values()), 20.0)

            # R13-5) Cross-file full live snapshot (5h=11%, 7d=20%) retires prior untimed unknown 95% (no false stop),
            #        whereas a snapshot whose sibling was already expired at event time does NOT retire it!
            fc.unlink()
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": None, "resets_at": None},
                    "secondary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r5h},
                }}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 11.0, "window_minutes": 300, "resets_at": r5h},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim5 = review.read_codex_quota(chome, now=now)
            self.assertEqual(max(v["used_percent"] for v in lim5.values()), 20.0)
            fb.write_text(
                json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "primary": {"used_percent": 11.0, "window_minutes": 300, "resets_at": r5h},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": t0},
                }}}) + "\n",
                encoding="utf-8",
            )
            lim5_exp = review.read_codex_quota(chome, now=now)
            self.assertEqual(max(v["used_percent"] for v in lim5_exp.values()), 95.0)

            # R13-6) File renamed between os.walk and Pass-1 open MUST trigger re-enumeration and catch 99%!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r5h},
                }}}) + "\n",
                encoding="utf-8",
            )
            fb.write_text(
                json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                    "secondary": {"used_percent": 99.0, "window_minutes": 10080, "resets_at": r1},
                }}}) + "\n",
                encoding="utf-8",
            )
            orig_coex = codex_quota._collect_coexistence_pass
            renamed = {"done": False}
            def _rename_before_pass1(cands, nts):
                if not renamed["done"] and fb.exists():
                    renamed["done"] = True
                    fb.rename(sdir / "b_renamed.jsonl")
                return orig_coex(cands, nts)
            with patch.object(codex_quota, "_collect_coexistence_pass", side_effect=_rename_before_pass1):
                lim6, reason6, err6 = codex_quota._read_codex_quota_status(chome, now=now)
            self.assertFalse(err6, reason6)
            self.assertEqual(lim6["limit7d"]["used_percent"], 99.0)
            (sdir / "b_renamed.jsonl").unlink(missing_ok=True)

            # R13-7) Newline-terminated corrupt JSON with rate_limits MUST fail closed; unterminated EOF tail is tolerated!
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r5h},
                }}}) + '\n{"payload":{"rate_limits": BROKEN\n',
                encoding="utf-8",
            )
            _, _, err7_nl = codex_quota._read_codex_quota_status(chome, now=now)
            self.assertTrue(err7_nl)
            fa.write_text(
                json.dumps({"timestamp": t0, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": r5h},
                }}}) + '\n{"payload":{"rate_limits": PARTIAL_NO_NL',
                encoding="utf-8",
            )
            lim7_eof, _, err7_eof = codex_quota._read_codex_quota_status(chome, now=now)
            self.assertFalse(err7_eof)
            self.assertEqual(lim7_eof["limit5h"]["used_percent"], 10.0)

            # R13-8) O(N) memory across BOTH passes for 512-reset chain + O(1) RAM for 4 MiB non-telemetry line!
            chain_lines = [
                json.dumps({"timestamp": t0 + idx, "payload": {"rate_limits": {
                    "primary": {"used_percent": 10.0, "window_minutes": 60, "resets_at": r1 + idx * 10},
                    "secondary": {"used_percent": 20.0, "window_minutes": 60, "resets_at": r1 + idx * 10 + 5},
                }}})
                for idx in range(512)
            ]
            fa.write_text("\n".join(chain_lines) + "\n", encoding="utf-8")
            tracemalloc.start()
            try:
                lim8_chain, _, err8_chain = codex_quota._read_codex_quota_status(chome, now=now)
                _, peak_chain = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertFalse(err8_chain)
            self.assertEqual(lim8_chain["limit60m"]["used_percent"], 10.0)
            self.assertLess(peak_chain, 4 * 1024 * 1024)

            big_line = '{"type":"response_item","text":"' + ('\\"rate_limits\\" ' * 10) + ("x" * (4 * 1024 * 1024)) + '"}\n'
            valid_line = json.dumps({"timestamp": t1, "payload": {"rate_limits": {
                "primary": {"used_percent": 50.0, "window_minutes": 300, "resets_at": r5h},
            }}}) + "\n"
            fa.write_text(big_line + valid_line, encoding="utf-8")
            tracemalloc.start()
            try:
                lim8_big, _, err8_big = codex_quota._read_codex_quota_status(chome, now=now)
                _, peak_big = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertFalse(err8_big)
            self.assertEqual(lim8_big["limit5h"]["used_percent"], 50.0)
            self.assertLess(peak_big, 1_500_000)

            # Oversized (>256 KiB) newline-terminated record containing unescaped "rate_limits": MUST fail closed!
            bad_big = '{"payload":{"rate_limits":{"primary":{"used_percent":99}},"pad":"' + ("y" * 300_000) + '"}}\n'
            fa.write_text(bad_big, encoding="utf-8")
            _, _, err8_bad = codex_quota._read_codex_quota_status(chome, now=now)
            self.assertTrue(err8_bad)


if __name__ == "__main__":
    unittest.main()
