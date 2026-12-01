"""Unit tests for init_repo.py (.quality-harness.json generator and validator)."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import init_repo


class InitRepoTests(unittest.TestCase):
    def make_git_repo(self, root: Path) -> None:
        subprocess.run(["/usr/bin/git", "init", "-q", str(root)], check=True)
        subprocess.run(["/usr/bin/git", "-C", str(root), "config", "user.email", "t@e.st"], check=True)
        subprocess.run(["/usr/bin/git", "-C", str(root), "config", "user.name", "T"], check=True)

    def test_generates_valid_manifest_for_check_all_repo_and_preserves_on_force_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_git_repo(root)
            (root / "scripts").mkdir()
            (root / "scripts/check_all.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            manifest_path, created, info = init_repo.init_repo(root)
            self.assertTrue(created)
            self.assertIn("SHA-256", info)
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            ids = [c["id"] for c in data["checks"]]
            self.assertIn("check-all", ids)
            self.assertIn("static-check", ids)
            self.assertEqual(data["manual"], [])

            # Second call without --force preserves existing manifest.
            _, created2, reason = init_repo.init_repo(root)
            self.assertFalse(created2)
            self.assertEqual(reason, "already-exists")

            # Failed --force (invalid empty task label) MUST restore prior manifest untouched.
            original = manifest_path.read_bytes()
            with self.assertRaises(SystemExit):
                init_repo.init_repo(root, force=True, task_label="")
            self.assertEqual(manifest_path.read_bytes(), original)

    def test_prefers_pytest_for_python_tests_and_adds_manual_when_no_tests_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_git_repo(root)
            (root / "tests").mkdir()
            (root / "tests/test_sample.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            sub = root / "nested"
            sub.mkdir()
            # Passing a subdirectory must still write to Git root!
            manifest_path, created, _ = init_repo.init_repo(sub)
            self.assertTrue(created)
            self.assertEqual(manifest_path.parent, root.resolve())
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            ids = [c["id"] for c in data["checks"]]
            self.assertIn("pytest", ids)
            self.assertIn("static-check", ids)
            pytest_argv = next(c["argv"] for c in data["checks"] if c["id"] == "pytest")
            self.assertIn("-B", pytest_argv)
            self.assertIn("no:cacheprovider", pytest_argv)
            # Generated manifest must pass harness.py verify out-of-the-box even WITHOUT .gitignore (no __pycache__ drift)!
            import hashlib
            import os
            from unittest.mock import patch
            import harness
            sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            with tempfile.TemporaryDirectory() as state_tmp:
                with patch.dict(os.environ, XDG_STATE_HOME=state_tmp):
                    harness.verify(root, sha)
            static_argv = next(c["argv"] for c in data["checks"] if c["id"] == "static-check")
            if init_repo.TOOLS_PYTHON.is_file():
                self.assertEqual(static_argv[0], str(init_repo.TOOLS_PYTHON.absolute()))
            # Must run full-repo scan with --strict-partial (never --changed, which yields 0-file PARTIAL on clean trees!).
            self.assertNotIn("--changed", static_argv)
            self.assertIn("--strict-partial", static_argv)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_git_repo(root)
            manifest_path, created, _ = init_repo.init_repo(root)
            self.assertTrue(created)
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            # No behavioral tests -> manual repo-verification MUST be required even with static-check present.
            self.assertIn("repo-verification", data["manual"])

    def test_ignores_inherited_git_work_tree_env_var(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root_a = Path(tmp) / "repo_a"
            root_b = Path(tmp) / "repo_b"
            root_a.mkdir()
            root_b.mkdir()
            self.make_git_repo(root_a)
            self.make_git_repo(root_b)
            with patch.dict(os.environ, GIT_DIR=str(root_a / ".git"), GIT_WORK_TREE=str(root_a)):
                manifest_path, created, _ = init_repo.init_repo(root_b)
            self.assertTrue(created)
            self.assertEqual(manifest_path.parent, root_b.resolve())

    def test_makefile_with_test_target_runs_test_while_build_only_keeps_manual_repo_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            r_test = Path(tmp) / "has_test"
            r_test.mkdir()
            self.make_git_repo(r_test)
            (r_test / "tests").mkdir()
            (r_test / "tests/Makefile").write_text("all:\n\t@true\ntest:\n\t@true\n", encoding="utf-8")
            m1, _, _ = init_repo.init_repo(r_test)
            d1 = json.loads(m1.read_text(encoding="utf-8"))
            self.assertEqual(d1["checks"][0]["id"], "host-tests")
            self.assertEqual(d1["checks"][0]["argv"][-1], "test")
            self.assertEqual(d1["manual"], [])

            r_build = Path(tmp) / "build_only"
            r_build.mkdir()
            self.make_git_repo(r_build)
            (r_build / "tests").mkdir()
            (r_build / "tests/Makefile").write_text("all:\n\t@true\n", encoding="utf-8")
            m2, _, _ = init_repo.init_repo(r_build)
            d2 = json.loads(m2.read_text(encoding="utf-8"))
            self.assertEqual(d2["checks"][0]["id"], "host-build")
            self.assertIn("repo-tests", d2["manual"])

    def test_force_on_non_git_dir_with_sigchld_ign_never_overwrites_cwd_manifest(self):
        import os
        import signal
        with tempfile.TemporaryDirectory() as tmp:
            cwd_repo = Path(tmp) / "cwd_repo"
            non_git = Path(tmp) / "plain_dir"
            cwd_repo.mkdir()
            non_git.mkdir()
            self.make_git_repo(cwd_repo)
            keep_manifest = cwd_repo / ".quality-harness.json"
            keep_manifest.write_text('{"sentinel": "keep"}\n', encoding="utf-8")
            prev_cwd = os.getcwd()
            prev_chld = signal.getsignal(signal.SIGCHLD)
            os.chdir(cwd_repo)
            signal.signal(signal.SIGCHLD, signal.SIG_IGN)
            try:
                with self.assertRaises(SystemExit):
                    init_repo.init_repo(non_git, force=True)
            finally:
                signal.signal(signal.SIGCHLD, prev_chld)
                os.chdir(prev_cwd)
            self.assertEqual(keep_manifest.read_text(encoding="utf-8"), '{"sentinel": "keep"}\n')


if __name__ == "__main__":
    unittest.main()
