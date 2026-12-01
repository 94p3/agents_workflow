"""Unit tests for isolated Python AST mutation_check.py runner."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mutation_check as mc


class MutationCheckTests(unittest.TestCase):
    def test_kills_mutants_with_strong_tests_and_skips_main_guard_compare(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = (
                "def classify(x, limit):\n"
                "    if x <= 0:\n"
                "        return 'low'\n"
                "    if x > limit:\n"
                "        return 'high'\n"
                "    return 'ok'\n"
                "if __name__ == '__main__':\n"
                "    raise RuntimeError('must never execute on import')\n"
            )
            mod = root / "calc.py"
            mod.write_text(src, encoding="utf-8")
            mutants = mc.generate_mutants(src, "calc.py", limit=30)
            self.assertFalse(any("__main__" in m.mutated_source and "!=" in m.mutated_source for m in mutants))

            weak_test = root / "test_weak.py"
            weak_test.write_text(
                "import calc\nassert calc.classify(5, 10) == 'ok'\nassert calc.classify(-1, 10) == 'low'\n",
                encoding="utf-8",
            )
            report_weak = mc.run_mutation_suite(root, [mod], [sys.executable, "test_weak.py"], max_mutants=20, timeout=10)
            self.assertGreater(report_weak["total"], 0)
            self.assertGreater(len(report_weak["survived"]), 0)
            self.assertEqual(mod.read_text(encoding="utf-8"), src)

            strong_test = root / "test_strong.py"
            strong_test.write_text(
                "import calc\n"
                "assert calc.classify(-1, 10) == 'low'\n"
                "assert calc.classify(0, 10) == 'low'\n"
                "assert calc.classify(1, 10) == 'ok'\n"
                "assert calc.classify(10, 10) == 'ok'\n"
                "assert calc.classify(11, 10) == 'high'\n",
                encoding="utf-8",
            )
            report_strong = mc.run_mutation_suite(root, [mod], [sys.executable, "test_strong.py"], max_mutants=20, timeout=10)
            self.assertEqual(report_strong["killed"], report_strong["total"])
            self.assertEqual(report_strong["survived"], [])
            self.assertEqual(report_strong["timed_out"], [])
            self.assertEqual(mod.read_text(encoding="utf-8"), src)

    def test_changed_detects_staged_and_untracked_files_and_rejects_non_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(SystemExit):
                mc.git_changed_python(root)

            subprocess.run(["/usr/bin/git", "init", "-q", str(root)], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "config", "user.email", "t@e.st"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "config", "user.name", "T"], check=True)
            (root / "a.py").write_text("def f(x):\n    return x > 0\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(root), "add", "a.py"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "commit", "-q", "-m", "init"], check=True)
            # Staged edit to a.py + brand new untracked b.py + test file (must be excluded from --changed!).
            (root / "a.py").write_text("def f(x):\n    return x >= 1\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(root), "add", "a.py"], check=True)
            (root / "b.py").write_text("def g(y):\n    return y < 5\n", encoding="utf-8")
            (root / "test_b.py").write_text("def test_x():\n    assert 1 < 2\n", encoding="utf-8")
            targets, line_map = mc.git_changed_python(root)
            names = sorted(p.name for p in targets)
            self.assertEqual(names, ["a.py", "b.py"])
            self.assertIn(2, line_map["a.py"])
            self.assertIsNone(line_map["b.py"])

            # Committed change is still caught when --base HEAD~1 is passed!
            subprocess.run(["/usr/bin/git", "-C", str(root), "add", "a.py", "b.py"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "commit", "-q", "-m", "second"], check=True)
            targets_clean, _ = mc.git_changed_python(root)
            self.assertEqual(targets_clean, [])
            targets_base, line_map_base = mc.git_changed_python(root, base_rev="HEAD~1")
            self.assertEqual(sorted(p.name for p in targets_base), ["a.py", "b.py"])
            self.assertIn(2, line_map_base["a.py"])
            # Tracked Python filename containing spaces (trailing tab in git diff +++ header) MUST be detected!
            spaced = root / "my mod.py"
            spaced.write_text("def h(z):\n    return z > 0\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(root), "add", "my mod.py"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "commit", "-q", "-m", "spaced"], check=True)
            spaced.write_text("def h(z):\n    return z >= 1\n", encoding="utf-8")
            targets_sp, _ = mc.git_changed_python(root)
            self.assertEqual([p.name for p in targets_sp], ["my mod.py"])

    def test_failing_baseline_aborts_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod = root / "m.py"
            mod.write_text("def f(x):\n    return x > 0\n", encoding="utf-8")
            (root / "bad_test.py").write_text("assert False\n", encoding="utf-8")
            with self.assertRaises(SystemExit) as ctx:
                mc.run_mutation_suite(root, [mod], [sys.executable, "bad_test.py"], max_mutants=5, timeout=10)
            self.assertIn("Baseline tests failed", str(ctx.exception))

    def test_stage_copy_drops_escaping_symlinks_rewrites_internal_and_round_robin_covers_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text("untouched", encoding="utf-8")
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "sub").mkdir()
            (repo / "escape_link").symlink_to(outside)
            (repo / "real.txt").write_text("inside\n", encoding="utf-8")
            # Internal absolute symlink at root (previously off-by-one!) and relative roundtrip symlink.
            (repo / "abs_internal").symlink_to((repo / "real.txt").resolve())
            (repo / "sub" / "rel_roundtrip").symlink_to(Path("../../repo/real.txt"))
            (repo / ".hypothesis").mkdir()
            (repo / ".hypothesis" / "cache").write_text("x", encoding="utf-8")
            (repo / "a.py").write_text("def a(x):\n    return x > 1 and x < 5\n", encoding="utf-8")
            (repo / "b.py").write_text("def b(y):\n    return y > 2 and y < 6\n", encoding="utf-8")
            (repo / "test_ab.py").write_text("import a, b\nassert a.a(3) and b.b(4)\n", encoding="utf-8")
            work = Path(tmp) / "work"
            mc.stage_isolated_copy(repo, work)
            self.assertFalse((work / "escape_link").exists())
            self.assertFalse((work / ".hypothesis").exists())
            self.assertEqual((work / "abs_internal").resolve(), (work / "real.txt").resolve())
            self.assertEqual((work / "sub" / "rel_roundtrip").resolve(), (work / "real.txt").resolve())
            report = mc.run_mutation_suite(repo, [repo / "a.py", repo / "b.py"], [sys.executable, "test_ab.py"], max_mutants=2, timeout=10)
            self.assertEqual(report["files_mutated"], 2)

            # CLI preserves internal `--` inside test command while stripping single leading `--`.
            rc = mc.main([
                "--repo", str(repo), "--targets", "a.py", "--max-mutants", "1", "--timeout", "10",
                "--", sys.executable, "-c", "import sys, a; assert '--' in sys.argv and a.a(3)", "--", "extra",
            ])
            self.assertEqual(rc, 0)

            # Fresh copy per mutant: use a DELIBERATELY SURVIVING mutant (boundary x > 1 untested)
            # so cross-run state leakage would falsely kill it and fail the assertion!
            (repo / "exec_script.py").write_text(
                "#!/usr/bin/python3\ndef check(x):\n    return x > 1\n", encoding="utf-8",
            )
            shebang_muts = mc.generate_mutants((repo / "exec_script.py").read_text(encoding="utf-8"), "exec_script.py")
            self.assertTrue(shebang_muts and shebang_muts[0].mutated_source.startswith("#!/usr/bin/python3\n"))

            (repo / "test_stateful.py").write_text(
                "from pathlib import Path\nimport exec_script\n"
                "assert not Path('leaked.flag').exists(), 'State leaked from prior run!'\n"
                "Path('leaked.flag').write_text('dirty')\n"
                "assert exec_script.check(5)\n",
                encoding="utf-8",
            )
            rep_iso = mc.run_mutation_suite(
                repo, [repo / "exec_script.py"], [sys.executable, "test_stateful.py"], max_mutants=4, timeout=10,
            )
            self.assertGreater(len(rep_iso["survived"]), 0)
            self.assertFalse((repo / "leaked.flag").exists())

            # Inherited GIT_DIR / GIT_WORK_TREE must be stripped so isolated tests never see or mutate parent repo!
            import os
            from unittest.mock import patch
            parent_git = Path(tmp) / "parent_git"
            parent_git.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(parent_git)], check=True)
            (repo / "test_git_env.py").write_text(
                "import os, a\n"
                "assert 'GIT_DIR' not in os.environ and 'GIT_WORK_TREE' not in os.environ\n"
                "assert a.a(3)\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, GIT_DIR=str(parent_git / ".git"), GIT_WORK_TREE=str(parent_git)):
                rep_git = mc.run_mutation_suite(
                    repo, [repo / "a.py"], [sys.executable, "test_git_env.py"], max_mutants=1, timeout=10,
                )
            self.assertEqual(rep_git["baseline"], "PASS")
            # Inherited PYTHONPATH pointing into live repo MUST be remapped to run_dir so mutants are actually imported!
            src_dir = repo / "src"
            src_dir.mkdir()
            (src_dir / "m_pp.py").write_text("def check(x):\n    return x > 0\n", encoding="utf-8")
            (repo / "test_pp.py").write_text("import m_pp\nassert m_pp.check(1) and not m_pp.check(0)\n", encoding="utf-8")
            with patch.dict(os.environ, PYTHONPATH=str(src_dir.resolve())):
                rep_pp = mc.run_mutation_suite(
                    repo, [src_dir / "m_pp.py"], [sys.executable, "test_pp.py"], max_mutants=4, timeout=10,
                )
            self.assertEqual(rep_pp["killed"], rep_pp["total"])
            self.assertGreater(rep_pp["total"], 0)
            # Signal termination (rc < 0) MUST be tracked as 'signaled' (NOT confirmed kill), and TMPDIR inside repo must not recurse!
            (repo / "test_sig.py").write_text(
                "import os, signal, m_pp\nif not (m_pp.check(1) and not m_pp.check(0)):\n    os.kill(os.getpid(), signal.SIGKILL)\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, PYTHONPATH=str(src_dir.resolve())):
                rep_sig = mc.run_mutation_suite(
                    repo, [src_dir / "m_pp.py"], [sys.executable, "test_sig.py"], max_mutants=2, timeout=10,
                )
            self.assertEqual(rep_sig["killed"], 0)
            self.assertGreater(len(rep_sig["signaled"]), 0)
            inner_tmp = repo / "inner_tmp"
            inner_tmp.mkdir()
            with patch.dict(os.environ, PYTHONPATH=str(src_dir.resolve())), \
                 patch.object(mc.tempfile, "gettempdir", return_value=str(inner_tmp)):
                rep_tmp = mc.run_mutation_suite(
                    repo, [src_dir / "m_pp.py"], [sys.executable, "test_pp.py"], max_mutants=1, timeout=10,
                )
            self.assertEqual(rep_tmp["killed"], 1)
            # Multiline comparison starting on line 2 with operator on line 3 MUST match allowed_lines={3}!
            ml_src = "def f(x, limit):\n    return (\n        x\n        <= limit\n    )\n"
            ml_muts = mc.generate_mutants(ml_src, "ml.py", allowed_lines={4})
            self.assertTrue(any("<=" in m.description for m in ml_muts))
            # pytest exit code 5 (no tests collected) and exit code 4 (CLI usage error) MUST be categorized as 'ERROR', NOT confirmed mutant kill!
            (repo / "test_empty_collect.py").write_text("def test_noop():\n    assert True\n", encoding="utf-8")
            st_err, rc_err = mc.run_test_cmd(
                [sys.executable, "-m", "pytest", "test_empty_collect.py", "-k", "definitely_no_such_test_xyz"],
                repo, timeout=10,
            )
            self.assertEqual(st_err, "ERROR")
            self.assertEqual(rc_err, 5)
            st_cli, rc_cli = mc.run_test_cmd([sys.executable, "-m", "pytest", "--definitely-unknown-flag"], repo, timeout=10)
            self.assertEqual(st_cli, "ERROR")
            self.assertEqual(rc_cli, 4)

            # Deletion-only diff hunk (`@@ -N +M,0 @@`) MUST NOT add unchanged line M to changed_python_files_and_lines!
            del_repo = Path(tmp) / "del_repo"
            del_repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(del_repo)], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(del_repo), "config", "user.email", "t@e.st"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(del_repo), "config", "user.name", "T"], check=True)
            (del_repo / "m.py").write_text("def f(x):\n    if x > 0:\n        return 1\n    # trailing comment\n    return 0\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(del_repo), "add", "m.py"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(del_repo), "commit", "-q", "-m", "base"], check=True)
            (del_repo / "m.py").write_text("def f(x):\n    if x > 0:\n        return 1\n    return 0\n", encoding="utf-8")
            targets_del, changed_map = mc.git_changed_python(del_repo)
            self.assertEqual(targets_del, [])
            self.assertNotIn("m.py", changed_map)

            # env-wrapped pytest rc=2 -> ERROR (not kill), PYTHONOPTIMIZE stripped, and abs inside-repo test path remapped!
            st_env_pt, rc_env_pt = mc.run_test_cmd(
                ["/usr/bin/env", "FOO=1", sys.executable, "-m", "pytest", "--definitely-unknown-flag"],
                repo, timeout=10,
            )
            self.assertEqual(st_env_pt, "ERROR")
            self.assertEqual(rc_env_pt, 4)
            (repo / "test_opt.py").write_text("assert False, 'must fail even if PYTHONOPTIMIZE=1'\n", encoding="utf-8")
            with patch.dict(os.environ, PYTHONOPTIMIZE="1"):
                st_opt, _ = mc.run_test_cmd([sys.executable, "test_opt.py"], repo, timeout=10)
            self.assertEqual(st_opt, "FAIL")
            # Absolute path to test inside repo MUST be remapped to run_dir so it imports mutated module!
            (repo / "test_abs_path.py").write_text(
                f"import sys, pathlib; here = pathlib.Path(__file__).resolve().parent; "
                f"assert str(here) != {str(repo.resolve())!r}; "
                "sys.path.insert(0, str(here)); import a; "
                "assert a.a(3) and not a.a(1) and not a.a(5)\n",
                encoding="utf-8",
            )
            rep_abs = mc.run_mutation_suite(
                repo, [repo / "a.py"], [sys.executable, str((repo / "test_abs_path.py").resolve())], max_mutants=2, timeout=10,
            )
            self.assertEqual(rep_abs["killed"], rep_abs["total"])
            self.assertGreater(rep_abs["total"], 0)

            # _remap_cmd_paths keeps .cache/ and .venv/ binaries at any index, remaps --opt= and env PYTHONPATH=,
            # and run_test_cmd isolates TMPDIR outside the live repo!
            fake_run = Path(tmp) / "fake_run_dir"
            fake_run.mkdir()
            cache_py = str((repo / ".cache/runtime/bin/python").resolve())
            venv_pt = str((repo / ".venv/bin/pytest").resolve())
            junit_out = str((repo / "junit.xml").resolve())
            cache_junit = str((repo / ".cache/junit.xml").resolve())
            cache_cov = str((repo / ".cache/cov.dat").resolve())
            remapped = mc._remap_cmd_paths(
                [
                    "/usr/bin/env", f"PYTHONPATH={src_dir.resolve()}", f"COVERAGE_FILE={cache_cov}",
                    cache_py, venv_pt, f"--junitxml={junit_out}", f"--junitxml={cache_junit}",
                ],
                repo,
                fake_run,
            )
            self.assertEqual(remapped[1], f"PYTHONPATH={(fake_run / 'src').resolve()}")
            self.assertEqual(remapped[2], f"COVERAGE_FILE={(fake_run / '.cache/cov.dat').resolve()}")
            self.assertEqual(remapped[3], cache_py)
            self.assertEqual(remapped[4], venv_pt)
            self.assertEqual(remapped[5], f"--junitxml={(fake_run / 'junit.xml').resolve()}")
            self.assertEqual(remapped[6], f"--junitxml={(fake_run / '.cache/junit.xml').resolve()}")
            (fake_run / "test_tmpdir.py").write_text(
                f"import os, pathlib; td = pathlib.Path(os.environ['TMPDIR']).resolve(); "
                f"assert not td.is_relative_to(pathlib.Path({str(repo.resolve())!r}))\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, TMPDIR=str(inner_tmp.resolve())):
                st_td2, _ = mc.run_test_cmd([sys.executable, "test_tmpdir.py"], fake_run, timeout=10, repo_root=repo)
            self.assertEqual(st_td2, "PASS")

            # Inherited COVERAGE_FILE inside repo MUST be remapped into isolated run_dir, and `timeout` wrapper rc=124/5 handled!
            (fake_run / "test_cov_env.py").write_text(
                f"import os, pathlib; cf = pathlib.Path(os.environ['COVERAGE_FILE']).resolve(); "
                f"assert cf == pathlib.Path({str((fake_run / '.cache/cov.dat').resolve())!r})\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, COVERAGE_FILE=str((repo / ".cache/cov.dat").resolve())):
                st_cov, _ = mc.run_test_cmd([sys.executable, "test_cov_env.py"], fake_run, timeout=10, repo_root=repo)
            self.assertEqual(st_cov, "PASS")
            st_to_pt, rc_to_pt = mc.run_test_cmd(
                ["/usr/bin/timeout", "10", sys.executable, "-m", "pytest", "test_empty_collect.py", "-k", "no_such_xyz"],
                repo, timeout=15,
            )
            self.assertEqual(st_to_pt, "ERROR")
            self.assertEqual(rc_to_pt, 5)
            st_to_124, rc_to_124 = mc.run_test_cmd(
                ["/usr/bin/timeout", "0.1", sys.executable, "-c", "import time; time.sleep(5)"],
                repo, timeout=10,
            )
            self.assertEqual(st_to_124, "TIMEOUT")
            self.assertEqual(rc_to_124, 124)

            # timeout --preserve-status rejected explicitly; python -B .venv/bin/pytest, env PYTEST_ADDOPTS, & --cov-report=xml: remapped!
            with self.assertRaises(SystemExit):
                mc.run_test_cmd(
                    ["/usr/bin/timeout", "--preserve-status", "0.1", sys.executable, "-c", "import time; time.sleep(5)"],
                    repo, timeout=10,
                )
            self.assertIsNotNone(mc._pytest_args_start([cache_py, "-B", venv_pt, "-q"]))
            rel_venv_bin = repo / ".venv" / "bin"
            rel_venv_bin.mkdir(parents=True, exist_ok=True)
            rel_py = rel_venv_bin / "python"
            rel_py.write_text("#!/bin/sh\n", encoding="utf-8")
            rel_pt = rel_venv_bin / "pytest"
            rel_pt.write_text("#!/bin/sh\n", encoding="utf-8")
            remapped_rel = mc._remap_cmd_paths(
                [
                    "env", f"PYTEST_ADDOPTS=--cov-report=xml:{(repo / 'cov.xml').resolve()}",
                    ".venv/bin/python", "-B", ".venv/bin/pytest",
                ],
                repo,
                fake_run,
            )
            self.assertEqual(remapped_rel[1], f"PYTEST_ADDOPTS=--cov-report=xml:{(fake_run / 'cov.xml').resolve()}")
            self.assertEqual(remapped_rel[2], str(rel_py.absolute()))
            self.assertEqual(remapped_rel[4], str(rel_pt.absolute()))
            (fake_run / "test_addopts.py").write_text(
                f"import os; assert {str((fake_run / '.cache/j.xml').resolve())!r} in os.environ['PYTEST_ADDOPTS']\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, PYTEST_ADDOPTS=f"--junitxml={(repo / '.cache/j.xml').resolve()}"):
                st_ao, _ = mc.run_test_cmd([sys.executable, "test_addopts.py"], fake_run, timeout=10, repo_root=repo)
            self.assertEqual(st_ao, "PASS")

            # Symlinked dir `<repo>/reports -> /external/dir` MUST still be remapped into run_dir (never clobbering external dir)!
            ext_reports = Path(tmp) / "external_reports"
            ext_reports.mkdir()
            (repo / "reports").symlink_to(ext_reports)
            remapped_sym = mc._remap_cmd_paths(
                [sys.executable, "-mpytest", f"--cov-report=xml:{(repo / 'reports').absolute()}/coverage.xml"],
                repo,
                fake_run,
            )
            self.assertEqual(remapped_sym[2], f"--cov-report=xml:{fake_run.resolve() / 'reports/coverage.xml'}")
            self.assertIsNotNone(mc._pytest_args_start([sys.executable, "-mpytest", "tests"]))
            self.assertIsNotNone(mc._pytest_args_start(["py.test", "-q"]))
            self.assertIsNotNone(mc._pytest_args_start(["pytest-3.12", "-q"]))
            self.assertIsNone(mc._pytest_args_start([sys.executable, "my_runner.py", "-m", "pytest"]))
            # GNU `timeout -k` sending SIGKILL (rc=137) MUST classify as TIMEOUT, NOT confirmed FAIL kill!
            st_tk, rc_tk = mc.run_test_cmd(
                [
                    "/usr/bin/timeout", "-k", "0.1", "0.1", sys.executable, "-c",
                    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(10)",
                ],
                repo, timeout=10,
            )
            self.assertEqual(st_tk, "TIMEOUT")
            self.assertEqual(rc_tk, 137)

            # CLI --repo passed via symlink + symlinked reports -> /external/dir MUST still remap --junitxml into isolated run_dir!
            sym_repo = Path(tmp) / "sym_repo_link"
            sym_repo.symlink_to(repo)
            ext_junit = ext_reports / "cli_junit.xml"
            (repo / "test_cli_sym.py").write_text(
                "import pathlib, sys; import a\n"
                "out = [arg.split('=', 1)[1] for arg in sys.argv[1:] if arg.startswith('--junitxml=')][0]\n"
                "pathlib.Path(out).parent.mkdir(parents=True, exist_ok=True)\n"
                "pathlib.Path(out).write_text('ok', encoding='utf-8')\n"
                "assert a.a(3) and not a.a(1) and not a.a(5)\n",
                encoding="utf-8",
            )
            rc_cli = mc.main([
                "--repo", str(sym_repo), "--targets", "a.py", "--max-mutants", "1", "--timeout", "10", "--",
                sys.executable, "test_cli_sym.py", f"--junitxml={sym_repo}/reports/cli_junit.xml",
            ])
            self.assertEqual(rc_cli, 0)
            self.assertFalse(ext_junit.exists())

            # CLI `--repo alias/..` (where alias -> repo/sub) MUST resolve symlink BEFORE `..` AND remap alias/../reports/*!
            sub_dir = repo / "sub_dir"
            sub_dir.mkdir(exist_ok=True)
            alias_dir = Path(tmp) / "other_parent"
            alias_dir.mkdir()
            alias_link = alias_dir / "alias"
            alias_link.symlink_to(sub_dir)
            ext_alias_junit = ext_reports / "alias_dotdot.xml"
            rc_dotdot = mc.main([
                "--repo", f"{alias_link}/..", "--targets", "a.py", "--max-mutants", "1", "--timeout", "10", "--",
                sys.executable, "test_cli_sym.py", f"--junitxml={alias_link}/../reports/alias_dotdot.xml",
            ])
            self.assertEqual(rc_dotdot, 0)
            self.assertFalse(ext_alias_junit.exists())
            # Double slash `<repo>//tmp/junit.xml` MUST stay inside isolated run_dir (never become `/tmp/junit.xml`)!
            dbl_remapped = mc._remap_cmd_paths(
                [sys.executable, f"--junitxml={repo.resolve()}//tmp/junit.xml"],
                repo, fake_run, repo_raw_prefix=str(repo.resolve()),
            )
            self.assertEqual(dbl_remapped[1], f"--junitxml={fake_run.resolve() / 'tmp/junit.xml'}")
            # Exact exit(200) classifies as FAIL (NOT SIGNAL), while guardian failure (rc=None / OSError) classifies as ERROR!
            st_200, rc_200 = mc.run_test_cmd([sys.executable, "-c", "import sys; sys.exit(200)"], repo, timeout=10)
            self.assertEqual((st_200, rc_200), ("FAIL", 200))
            st_sig, rc_sig = mc.run_test_cmd([sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"], repo, timeout=10)
            self.assertEqual((st_sig, rc_sig), ("SIGNAL", -9))

            # OSError from spawn_guarded (e.g. EMFILE) and guardian rc=None both yield ("ERROR", 1),
            # and CLI main() returns 1 whenever any mutant errored (even at default --min-score 0)!
            from contextlib import contextmanager
            from unittest.mock import patch as _patch
            with _patch.object(mc._guardian(), "spawn_guarded", side_effect=OSError(24, "Too many open files")):
                self.assertEqual(mc.run_test_cmd([sys.executable, "-c", "pass"], repo, timeout=10), ("ERROR", 1))

            @contextmanager
            def fake_none_guardian(*args, **kwargs):
                class _P:
                    def wait(self, timeout=None):
                        return 1
                yield _P(), (lambda: (None, True))

            with _patch.object(mc._guardian(), "spawn_guarded", side_effect=fake_none_guardian):
                self.assertEqual(mc.run_test_cmd([sys.executable, "-c", "pass"], repo, timeout=10), ("ERROR", 1))
            with _patch.object(mc, "run_mutation_suite", return_value={
                "baseline": "PASS", "total": 1, "killed": 0, "timed_out": [], "signaled": [],
                "errored": [{"file": "a.py", "line": 1, "mutation": "x", "rc": 1}],
                "survived": [], "files_targeted": 1, "files_mutated": 1,
            }):
                self.assertEqual(mc.main(["--repo", str(repo), "--targets", "a.py", "--", sys.executable, "-c", "pass"]), 1)

            # --override-ini=log_file=<repo>/... (and -o= / -o attached) MUST remap into run_dir without truncating live log,
            # and pytest.ini addopts --basetemp=<repo>/victim MUST be overridden so live victim dir is never rm_rf'd!
            live_log = repo / "existing.log"
            live_log.write_text("KEEP_LOG\n", encoding="utf-8")
            remapped_oi = mc._remap_cmd_paths(
                [
                    "pytest",
                    f"--override-ini=log_file={live_log}",
                    f"-o=log_file={live_log}",
                    f"-olog_file={live_log}",
                    f"--override-ini=addopts=--junitxml={repo}/reports/oi.xml",
                ],
                repo, fake_run,
            )
            self.assertEqual(remapped_oi[1], f"--override-ini=log_file={fake_run.resolve() / 'existing.log'}")
            self.assertEqual(remapped_oi[2], f"-o=log_file={fake_run.resolve() / 'existing.log'}")
            self.assertEqual(remapped_oi[3], f"-olog_file={fake_run.resolve() / 'existing.log'}")
            self.assertEqual(remapped_oi[4], f"--override-ini=addopts=--junitxml={fake_run.resolve() / 'reports/oi.xml'}")

            pytest_repo = Path(tmp) / "pytest_iso_repo"
            pytest_repo.mkdir()
            victim_bt = pytest_repo / "victim_basetemp"
            victim_bt.mkdir()
            (victim_bt / "keep.txt").write_text("DO_NOT_DELETE", encoding="utf-8")
            (pytest_repo / "live.log").write_text("KEEP_ME\n", encoding="utf-8")
            (pytest_repo / "pytest.ini").write_text(f"[pytest]\naddopts = --basetemp={victim_bt}\n", encoding="utf-8")
            (pytest_repo / "mod_p.py").write_text("def f(x):\n    return x > 2\n", encoding="utf-8")
            (pytest_repo / "test_mod_p.py").write_text(
                "import mod_p\ndef test_f(tmp_path):\n    assert mod_p.f(3) and not mod_p.f(2)\n",
                encoding="utf-8",
            )
            rc_pt = mc.main([
                "--repo", str(pytest_repo), "--targets", "mod_p.py", "--max-mutants", "2", "--timeout", "15", "--",
                sys.executable, "-m", "pytest", "-q", f"--override-ini=log_file={pytest_repo}/live.log", "test_mod_p.py",
            ])
            self.assertEqual(rc_pt, 0)
            self.assertTrue((victim_bt / "keep.txt").is_file())
            self.assertEqual((pytest_repo / "live.log").read_text(encoding="utf-8"), "KEEP_ME\n")

            # pytest.ini `log_file = <repo>/ini.log` + `addopts = --basetemp=<repo>/victim` MUST stay isolated
            # EVEN when pytest is invoked indirectly through a shell wrapper script!
            ini_log = pytest_repo / "ini.log"
            ini_log.write_text("KEEP_INI\n", encoding="utf-8")
            (pytest_repo / "pytest.ini").write_text(
                f"[pytest]\nlog_file = {ini_log}\naddopts = --basetemp={victim_bt}\n",
                encoding="utf-8",
            )
            wrapper_sh = pytest_repo / "run_tests.sh"
            wrapper_sh.write_text(f"#!/bin/sh\nexec {sys.executable} -m pytest -q test_mod_p.py\n", encoding="utf-8")
            rc_sh = mc.main([
                "--repo", str(pytest_repo), "--targets", "mod_p.py", "--max-mutants", "2", "--timeout", "15", "--",
                "/bin/sh", "run_tests.sh",
            ])
            self.assertEqual(rc_sh, 0)
            self.assertTrue((victim_bt / "keep.txt").is_file())
            self.assertEqual(ini_log.read_text(encoding="utf-8"), "KEEP_INI\n")

            # Editable .venv (.pth pointing to `<repo>/src`) MUST import mutated copy inside run_dir (not live repo)!
            ed_repo = Path(tmp) / "editable_src_repo"
            (ed_repo / "src" / "edpkg").mkdir(parents=True)
            (ed_repo / "src" / "edpkg" / "__init__.py").write_text("", encoding="utf-8")
            (ed_repo / "src" / "edpkg" / "calc.py").write_text("def check(x):\n    return x > 10\n", encoding="utf-8")
            py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
            sp = ed_repo / ".venv" / "lib" / py_ver / "site-packages"
            sp.mkdir(parents=True)
            (sp / "edpkg.pth").write_text(f"{(ed_repo / 'src').resolve()}\n", encoding="utf-8")
            (ed_repo / "test_ed.py").write_text(
                "import os, pathlib, edpkg.calc as c\n"
                "assert pathlib.Path(c.__file__).resolve().is_relative_to(pathlib.Path(os.getcwd()).resolve()), c.__file__\n"
                "assert c.check(11) and not c.check(10)\n",
                encoding="utf-8",
            )
            rep_ed = mc.run_mutation_suite(
                ed_repo, [Path("src/edpkg/calc.py")], [sys.executable, "test_ed.py"], max_mutants=2, timeout=10,
            )
            self.assertGreater(rep_ed["killed"], 0)
            self.assertEqual(rep_ed["survived"], [])

            # Round-25 regressions: pytest.toml log_file + shell explicit --basetemp + shell pytest rc=5 -> ERROR,
            # left-boundary URL preservation, non-src .pth via PATH, src/__init__.py exclusion, live-import detection!
            toml_repo = Path(tmp) / "toml_iso_repo"
            toml_repo.mkdir()
            toml_victim = toml_repo / "victim_toml_bt"
            toml_victim.mkdir()
            (toml_victim / "keep.txt").write_text("KEEP_TOML_BT", encoding="utf-8")
            toml_log = toml_repo / "toml_live.log"
            toml_log.write_text("KEEP_TOML_LOG\n", encoding="utf-8")
            (toml_repo / "pytest.toml").write_text(f'[pytest]\nlog_file = "{toml_log}"\n', encoding="utf-8")
            (toml_repo / "pyproject.toml").write_text(
                f'[project.urls]\nhomepage = "https://example.com{toml_repo.resolve()}"\n',
                encoding="utf-8",
            )
            (toml_repo / "mod_t.py").write_text("def g(x):\n    return x > 1\n", encoding="utf-8")
            (toml_repo / "test_mod_t.py").write_text(
                "import logging, mod_t\ndef test_g(tmp_path):\n    logging.warning('w')\n    assert mod_t.g(2) and not mod_t.g(1)\n",
                encoding="utf-8",
            )
            sh_explicit_bt = toml_repo / "run_bt.sh"
            sh_explicit_bt.write_text(
                f"#!/bin/sh\nexec {sys.executable} -m pytest -q --basetemp={toml_victim} test_mod_t.py\n",
                encoding="utf-8",
            )
            self.assertEqual(
                mc.main(["--repo", str(toml_repo), "--targets", "mod_t.py", "--max-mutants", "2", "--timeout", "15", "--", "/bin/sh", "run_bt.sh"]),
                0,
            )
            self.assertTrue((toml_victim / "keep.txt").is_file())
            self.assertEqual(toml_log.read_text(encoding="utf-8"), "KEEP_TOML_LOG\n")
            # Left boundary preserves URLs in pyproject.toml!
            staged_toml = Path(tmp) / "staged_toml_copy"
            mc.stage_isolated_copy(toml_repo, staged_toml)
            self.assertIn(f"https://example.com{toml_repo.resolve()}", (staged_toml / "pyproject.toml").read_text(encoding="utf-8"))
            # Shell wrapper forwarding pytest exit 5 (no tests collected) MUST classify as ERROR (not FAIL kill)!
            sh_rc5 = staged_toml / "run_rc5.sh"
            sh_rc5.write_text(f"#!/bin/sh\nexec {sys.executable} -m pytest -q -k no_such_test_xyz test_mod_t.py\n", encoding="utf-8")
            st_5, rc_5 = mc.run_test_cmd(["/bin/sh", "run_rc5.sh"], staged_toml, timeout=15, repo_root=toml_repo)
            self.assertEqual((st_5, rc_5), ("ERROR", 5))
            # Importing live-repo module inside isolated run MUST classify as ERROR (never fake PASS)!
            st_leak, _ = mc.run_test_cmd(
                [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(toml_repo.resolve())!r}); import mod_t"],
                staged_toml, timeout=10, repo_root=toml_repo,
            )
            self.assertEqual(st_leak, "ERROR")
            # Non-src editable .pth resolved via bare `pytest` on PATH + src/__init__.py NOT added to PYTHONPATH!
            lib_repo = Path(tmp) / "non_src_pth_repo"
            (lib_repo / "custom_lib" / "pk").mkdir(parents=True)
            (lib_repo / "src").mkdir()
            (lib_repo / "src" / "__init__.py").write_text("", encoding="utf-8")
            ext_venv = Path(tmp) / "ext_venv"
            (ext_venv / "bin").mkdir(parents=True)
            fake_pt = ext_venv / "bin" / "pytest"
            fake_pt.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_pt.chmod(0o755)
            ext_sp = ext_venv / "lib" / py_ver / "site-packages"
            ext_sp.mkdir(parents=True)
            (ext_sp / "pk.pth").write_text(f"{(lib_repo / 'custom_lib').resolve()}\n", encoding="utf-8")
            lib_run = Path(tmp) / "lib_run_copy"
            mc.stage_isolated_copy(lib_repo, lib_run)
            iso_roots = mc._collect_isolated_import_roots(
                lib_repo.resolve(), lib_run.resolve(), ["pytest", "-q"], path_env=str(ext_venv / "bin"),
            )
            self.assertIn(str((lib_run / "custom_lib").resolve()), iso_roots)
            self.assertNotIn(str((lib_run / "src").resolve()), iso_roots)
            # _remap_pytest_addopts remaps first positional token even inside .cache!
            self.assertEqual(
                mc._remap_pytest_addopts(f"{repo.resolve()}/.cache/tests", repo.resolve(), fake_run.resolve()),
                f"{fake_run.resolve()}/.cache/tests",
            )

            # Round-26 regressions: PYTEST_PLUGINS immune to shell PYTEST_ADDOPTS=-q, ${VAR} xmlpath expansion,
            # UsageError rc=4 via shell -> ERROR, nested child pytest rc=5 inside passing test -> PASS,
            # attached -c<repo>/ci.ini remapping + sh -c ignored by _extract_explicit_config_files,
            # exec_module without sys.modules caught by audit hook, and project sitecustomize.py not shadowing!
            self.assertIn(".tox", mc.COPY_IGNORE_DIRS)
            self.assertIn(".nox", mc.COPY_IGNORE_DIRS)
            live_xml = toml_repo / "reports" / "junit.xml"
            live_xml.parent.mkdir(parents=True, exist_ok=True)
            live_xml.write_text("<keep/>\n", encoding="utf-8")
            sh_override = staged_toml / "run_override_addopts.sh"
            sh_override.write_text(
                f"#!/bin/sh\nPYTEST_ADDOPTS=-q CI_PROJECT_DIR={toml_repo.resolve()} "
                f"exec {sys.executable} -m pytest --basetemp={toml_victim} "
                f"--junitxml='${{CI_PROJECT_DIR}}/reports/junit.xml' test_mod_t.py\n",
                encoding="utf-8",
            )
            st_ov, rc_ov = mc.run_test_cmd(["/bin/sh", "run_override_addopts.sh"], staged_toml, timeout=15, repo_root=toml_repo)
            self.assertEqual((st_ov, rc_ov), ("PASS", 0))
            self.assertTrue((toml_victim / "keep.txt").is_file())
            self.assertEqual(live_xml.read_text(encoding="utf-8"), "<keep/>\n")
            # Shell wrapper hitting pytest UsageError (rc=4 before sessionfinish) MUST classify as ERROR!
            sh_rc4 = staged_toml / "run_rc4.sh"
            sh_rc4.write_text(f"#!/bin/sh\nexec {sys.executable} -m pytest --definitely-bad-flag-xyz test_mod_t.py\n", encoding="utf-8")
            st_4, rc_4 = mc.run_test_cmd(["/bin/sh", "run_rc4.sh"], staged_toml, timeout=15, repo_root=toml_repo)
            self.assertEqual((st_4, rc_4), ("ERROR", 4))
            # Outer passing test running a negative child pytest (rc=5) MUST STILL classify as PASS!
            (staged_toml / "test_nested_pt.py").write_text(
                "import subprocess, sys\n"
                "def test_child_rc5():\n"
                "    r = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-k', 'no_such_xyz', 'test_mod_t.py'])\n"
                "    assert r.returncode == 5\n",
                encoding="utf-8",
            )
            st_np, rc_np = mc.run_test_cmd([sys.executable, "-m", "pytest", "-q", "test_nested_pt.py"], staged_toml, timeout=15, repo_root=toml_repo)
            self.assertEqual((st_np, rc_np), ("PASS", 0))
            # Attached -c<repo>/ci.ini remaps cleanly; `sh -c ./run_bt.sh` is ignored by _extract_explicit_config_files!
            remapped_c = mc._remap_cmd_paths(["pytest", f"-c{toml_repo.resolve()}/ci.ini", "test_mod_t.py"], toml_repo, staged_toml)
            self.assertEqual(remapped_c[1], f"-c{staged_toml.resolve()}/ci.ini")
            self.assertEqual(mc._extract_explicit_config_files(["/bin/sh", "-c", "./run_bt.sh"], staged_toml), [])
            # Project sitecustomize.py does NOT shadow live-import detection, and exec_module without sys.modules is caught!
            (staged_toml / "sitecustomize.py").write_text("_PROJ_SC_RAN = True\n", encoding="utf-8")
            st_ex, _ = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    (
                        f"import importlib.util; s = importlib.util.spec_from_file_location('_unreg', {str((toml_repo / 'mod_t.py').resolve())!r}); "
                        "m = importlib.util.module_from_spec(s); s.loader.exec_module(m)"
                    ),
                ],
                staged_toml, timeout=10, repo_root=toml_repo,
            )
            self.assertEqual(st_ex, "ERROR")

            # Round-27 regressions: merged _PyOS_GetOpt scanner (-Wignore::ImportWarning, -Bm pytest, -BI),
            # upfront refusal of python -E/-I (S3), _valid_repo_lex, cached .pyc via exec_module (live -> ERROR,
            # isolated sourceless .pyc with stale live co_filename -> PASS) (S2), sticky sequential top-level pytest
            # error (5 then 0 -> ERROR; 0 then UsageError 4 -> ERROR), child pytest basetemp isolation, and fail-closed status!
            self.assertFalse(mc._python_ignores_pythonpath([sys.executable, "-Wignore::ImportWarning", "-m", "pytest"]))
            self.assertTrue(mc._python_ignores_pythonpath([sys.executable, "-BI", "-m", "pytest"]))
            self.assertTrue(mc._python_ignores_pythonpath([sys.executable, "-Em", "pytest"]))
            self.assertIsNotNone(mc._pytest_args_start([sys.executable, "-Wignore::ImportWarning", "-Bm", "pytest", "-q"]))
            self.assertIsNotNone(mc._pytest_args_start([sys.executable, "-Bmpytest", "-q"]))
            for bad_py_flag in ("-E", "-I", "-S", "-BI", "-BS"):
                with self.assertRaises(SystemExit, msg=bad_py_flag):
                    mc.run_test_cmd([sys.executable, bad_py_flag, "-c", "pass"], staged_toml, timeout=10, repo_root=toml_repo)

            # S2: pre-compiled __pycache__/*.pyc in live repo loaded via SourceFileLoader, SourcelessFileLoader,
            # OR runpy.run_path MUST yield ERROR; isolated .py, SourcelessFileLoader, AND runpy.run_path on
            # isolated sourceless .pyc (with stale live co_filename) MUST yield PASS!
            import py_compile
            live_pyc = Path(py_compile.compile(str(toml_repo / "mod_t.py")))
            self.assertTrue(live_pyc.is_file())
            st_pyc_live, _ = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    (
                        f"import importlib.util; s = importlib.util.spec_from_file_location('_u_pyc', {str((toml_repo / 'mod_t.py').resolve())!r}); "
                        "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); assert m.g(2)"
                    ),
                ],
                staged_toml, timeout=10, repo_root=toml_repo,
            )
            self.assertEqual(st_pyc_live, "ERROR")
            st_sl_live, _ = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    (
                        f"import importlib.machinery, importlib.util; "
                        f"l = importlib.machinery.SourcelessFileLoader('_u_sl_live', {str(live_pyc.resolve())!r}); "
                        "s = importlib.util.spec_from_loader('_u_sl_live', l); "
                        "m = importlib.util.module_from_spec(s); l.exec_module(m); assert m.g(2)"
                    ),
                ],
                staged_toml, timeout=10, repo_root=toml_repo,
            )
            self.assertEqual(st_sl_live, "ERROR")
            st_rp_live, _ = mc.run_test_cmd(
                [sys.executable, "-c", f"import runpy; runpy.run_path({str(live_pyc.resolve())!r})"],
                staged_toml, timeout=10, repo_root=toml_repo,
            )
            self.assertEqual(st_rp_live, "ERROR")
            st_iso_mod, _ = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    (
                        f"import importlib.util; s = importlib.util.spec_from_file_location('_u_iso', {str((staged_toml / 'mod_t.py').resolve())!r}); "
                        "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); assert m.g(2)"
                    ),
                ],
                staged_toml, timeout=10, repo_root=toml_repo,
            )
            self.assertEqual(st_iso_mod, "PASS")
            iso_pyc = staged_toml / "mod_t_sourceless.pyc"
            iso_pyc.write_bytes(live_pyc.read_bytes())
            st_iso_pyc, _ = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    (
                        f"import importlib.machinery, importlib.util; "
                        f"l = importlib.machinery.SourcelessFileLoader('_u_sl', {str(iso_pyc.resolve())!r}); "
                        "s = importlib.util.spec_from_loader('_u_sl', l); "
                        "m = importlib.util.module_from_spec(s); l.exec_module(m); assert m.g(2)"
                    ),
                ],
                staged_toml, timeout=10, repo_root=toml_repo,
            )
            self.assertEqual(st_iso_pyc, "PASS")
            st_iso_runpy, _ = mc.run_test_cmd(
                [sys.executable, "-c", f"import runpy; ns = runpy.run_path({str(iso_pyc.resolve())!r}); assert ns['g'](2)"],
                staged_toml, timeout=10, repo_root=toml_repo,
            )
            self.assertEqual(st_iso_runpy, "PASS")

            # S4 sticky error + Carbon #1.1 + Astra #3:
            # 1) Sequential top-level pytest (rc=5 then rc=0; AND UsageError rc=4 before sessionfinish then rc=0) -> ERROR!
            sh_seq_5_0 = staged_toml / "run_seq_5_0.sh"
            sh_seq_5_0.write_text(
                f"#!/bin/sh\n{sys.executable} -m pytest -q -k no_such_xyz test_mod_t.py\n"
                f"{sys.executable} -m pytest -q test_mod_t.py\nexit 2\n",
                encoding="utf-8",
            )
            st_seq1, _ = mc.run_test_cmd(["/bin/sh", "run_seq_5_0.sh"], staged_toml, timeout=15, repo_root=toml_repo)
            self.assertEqual(st_seq1, "ERROR")
            sh_seq_4_0 = staged_toml / "run_seq_4_0.sh"
            sh_seq_4_0.write_text(
                f"#!/bin/sh\n{sys.executable} -m pytest --definitely-bad-flag-xyz test_mod_t.py\n"
                f"{sys.executable} -m pytest -q test_mod_t.py\n",
                encoding="utf-8",
            )
            st_seq_4_0, _ = mc.run_test_cmd(["/bin/sh", "run_seq_4_0.sh"], staged_toml, timeout=15, repo_root=toml_repo)
            self.assertEqual(st_seq_4_0, "ERROR")
            sh_seq_0_4 = staged_toml / "run_seq_0_4.sh"
            sh_seq_0_4.write_text(
                f"#!/bin/sh\n{sys.executable} -m pytest -q test_mod_t.py\n"
                f"exec {sys.executable} -m pytest --definitely-bad-flag-xyz test_mod_t.py\n",
                encoding="utf-8",
            )
            st_seq2, rc_seq2 = mc.run_test_cmd(["/bin/sh", "run_seq_0_4.sh"], staged_toml, timeout=15, repo_root=toml_repo)
            self.assertEqual((st_seq2, rc_seq2), ("ERROR", 4))

            # 2) Nested IN-PROCESS pytest.main() returning rc=5 inside a passing test MUST yield PASS!
            (staged_toml / "test_inproc_pt.py").write_text(
                "import pytest\n"
                "def test_nested_main():\n"
                "    assert pytest.main(['-q', '-k', 'no_such_xyz', 'test_mod_t.py']) == 5\n",
                encoding="utf-8",
            )
            st_inproc, _ = mc.run_test_cmd([sys.executable, "-m", "pytest", "-q", "test_inproc_pt.py"], staged_toml, timeout=15, repo_root=toml_repo)
            self.assertEqual(st_inproc, "PASS")

            # 3) Import-time mutant failing pytest collection (rc=2, CollectReport.failed=True) MUST kill mutant (NOT ERROR)!
            imp_repo = Path(tmp) / "import_kill_repo"
            imp_repo.mkdir()
            (imp_repo / "imp_mod.py").write_text("FLAG = 1 > 0\nif not FLAG:\n    raise ValueError('broken import')\n", encoding="utf-8")
            (imp_repo / "test_imp_mod.py").write_text("import imp_mod\ndef test_ok():\n    assert imp_mod.FLAG\n", encoding="utf-8")
            rep_imp = mc.run_mutation_suite(
                imp_repo, [imp_repo / "imp_mod.py"], [sys.executable, "-m", "pytest", "-q", "test_imp_mod.py"], max_mutants=4, timeout=15,
            )
            self.assertEqual(rep_imp["errored"], [])
            self.assertGreater(rep_imp["killed"], 0)

            # Child pytest spawned inside an outer test MUST STILL isolate --basetemp (never rm_rf live victim)!
            (staged_toml / "test_child_bt.py").write_text(
                "import subprocess, sys\n"
                "def test_child_basetemp():\n"
                f"    r = subprocess.run([sys.executable, '-m', 'pytest', '-q', '--basetemp={toml_victim}', 'test_mod_t.py'])\n"
                "    assert r.returncode == 0\n",
                encoding="utf-8",
            )
            st_cbt, _ = mc.run_test_cmd([sys.executable, "-m", "pytest", "-q", "test_child_bt.py"], staged_toml, timeout=15, repo_root=toml_repo)
            self.assertEqual(st_cbt, "PASS")
            self.assertTrue((toml_victim / "keep.txt").is_file())

            # Bogus repo_lex is ignored, inconsistent b"1E0"/deleted status fails closed, and unwritable _live_import_status exits 126 -> ERROR!
            self.assertIsNone(mc._valid_repo_lex(Path(tmp) / "other_unrelated_dir", toml_repo.resolve()))
            st_corrupt, _ = mc.run_test_cmd(
                [sys.executable, "-c", "import os, pathlib; (pathlib.Path(os.environ['_AGENTS_MUTATE_RUN_TMP']) / '_pytest_status').unlink()"],
                staged_toml, timeout=10, repo_root=toml_repo,
            )
            self.assertEqual(st_corrupt, "ERROR")
            st_bad_state, _ = mc.run_test_cmd(
                [sys.executable, "-c", "import os, pathlib; (pathlib.Path(os.environ['_AGENTS_MUTATE_RUN_TMP']) / '_pytest_status').write_bytes(b'00001 00001 E0')"],
                staged_toml, timeout=10, repo_root=toml_repo,
            )
            self.assertEqual(st_bad_state, "ERROR")
            st_eio_live, _ = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    (
                        "import os, pathlib, sys; "
                        "os.chmod(pathlib.Path(os.environ['_AGENTS_MUTATE_RUN_TMP']) / '_live_import_status', 0o400); "
                        f"sys.path.insert(0, {str(toml_repo.resolve())!r}); import mod_t"
                    ),
                ],
                staged_toml, timeout=10, repo_root=toml_repo,
            )
            self.assertEqual(st_eio_live, "ERROR")

    def test_round3_unfinished_status_sequential_pytest_main_relative_loader_env_pp_and_ignored_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "r3_repo"
            repo.mkdir()
            (repo / "mod_r3.py").write_text("def check(x):\n    return x > 0\n", encoding="utf-8")
            (repo / "test_r3.py").write_text("import mod_r3\ndef test_ok():\n    assert mod_r3.check(1)\n", encoding="utf-8")
            work = root / "r3_work"
            mc.stage_isolated_copy(repo, work)

            # 1) Astra #5: unfinished _pytest_status (started=1, finished=0) MUST yield ERROR on BOTH rc=0 AND rc=1!
            for rc_val in (0, 1):
                st_unfin, _ = mc.run_test_cmd(
                    [
                        sys.executable, "-c",
                        f"import os, pathlib, sys; (pathlib.Path(os.environ['_AGENTS_MUTATE_RUN_TMP']) / '_pytest_status').write_bytes(b'00001 00000 00'); sys.exit({rc_val})",
                    ],
                    work, timeout=10, repo_root=repo,
                )
                self.assertEqual(st_unfin, "ERROR", msg=f"rc={rc_val}")

            # 2) Astra #6a: 3 sequential in-process pytest.main() returning 0, 4, 0 MUST yield ERROR!
            st_seq_main, _ = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    "import pytest; assert pytest.main(['-q', 'test_r3.py']) == 0; "
                    "assert pytest.main(['--bad-flag-xyz']) == 4; "
                    "assert pytest.main(['-q', 'test_r3.py']) == 0",
                ],
                work, timeout=15, repo_root=repo,
            )
            self.assertEqual(st_seq_main, "ERROR")

            # 3) Astra #6b: completed pytest.main() followed by top-level subprocess pytest rc=5 MUST yield ERROR!
            st_main_sub, _ = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    "import pytest, subprocess, sys; assert pytest.main(['-q', 'test_r3.py']) == 0; "
                    "r = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-k', 'no_such_xyz', 'test_r3.py']); "
                    "assert r.returncode == 5",
                ],
                work, timeout=15, repo_root=repo,
            )
            self.assertEqual(st_main_sub, "ERROR")

            # 4) Astra #7: relative path to live repo in SourceFileLoader.exec_module MUST yield ERROR!
            st_rel_live, _ = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    "import importlib.util; s = importlib.util.spec_from_file_location('_rel', '../r3_repo/mod_r3.py'); "
                    "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); assert m.check(1)",
                ],
                work, timeout=10, repo_root=repo,
            )
            self.assertEqual(st_rel_live, "ERROR")

            # 5) Astra #8: `env PYTHONPATH=<repo>/src python ...` MUST preserve hook_dir (live import caught as ERROR)!
            (repo / "src").mkdir()
            (repo / "src" / "pkg_x.py").write_text("VAL = 1\n", encoding="utf-8")
            work2 = root / "r3_work2"
            mc.stage_isolated_copy(repo, work2)
            st_env_pp, _ = mc.run_test_cmd(
                [
                    "/usr/bin/env", f"PYTHONPATH={(repo / 'src').resolve()}", sys.executable, "-c",
                    f"import sys; sys.path.insert(0, {str(repo.resolve())!r}); import mod_r3",
                ],
                work2, timeout=10, repo_root=repo,
            )
            self.assertEqual(st_env_pp, "ERROR")

            # 6) Carbon #2: git_changed_python ignores untracked .venv/*.py instead of failing run_mutation_suite!
            git_r = root / "r3_git_venv"
            git_r.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(git_r)], check=True)
            (git_r / "app.py").write_text("def f(x):\n    return x > 0\n", encoding="utf-8")
            (git_r / ".venv" / "lib").mkdir(parents=True)
            (git_r / ".venv" / "lib" / "site_mod.py").write_text("def g(x):\n    return x > 0\n", encoding="utf-8")
            targets, _ = mc.git_changed_python(git_r)
            self.assertEqual([p.name for p in targets], ["app.py"])

    def test_round3_hotfix_multirun_crash_parallel_pytest_env_isolation_and_pathlike_relative(self):
        import os
        import py_compile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "r3h_repo"
            repo.mkdir()
            (repo / "mod_h.py").write_text("def check(x):\n    return x > 0\n", encoding="utf-8")
            (repo / "test_ok.py").write_text("import mod_h\ndef test_a():\n    assert mod_h.check(1)\n", encoding="utf-8")
            (repo / "test_crash.py").write_text("import os\ndef test_die():\n    os._exit(1)\n", encoding="utf-8")
            work = root / "r3h_work"
            mc.stage_isolated_copy(repo, work)

            # 1) Astra #4a: OS process #1 crashes via os._exit(1) then OS process #2 passes (rc=0) + wrapper exits 2 -> ERROR!
            sh_crash_then_ok = work / "run_crash_ok.sh"
            sh_crash_then_ok.write_text(
                f"#!/bin/sh\n{sys.executable} -m pytest -q test_crash.py\n"
                f"{sys.executable} -m pytest -q test_ok.py\nexit 2\n",
                encoding="utf-8",
            )
            st_c, _ = mc.run_test_cmd(["/bin/sh", "run_crash_ok.sh"], work, timeout=15, repo_root=repo)
            self.assertEqual(st_c, "ERROR")

            # 2) Astra #4b: two VALID parallel top-level pytest processes both passing -> PASS!
            sh_parallel = work / "run_parallel.sh"
            sh_parallel.write_text(
                f"#!/bin/sh\n{sys.executable} -m pytest -q test_ok.py &\np1=$!\n"
                f"{sys.executable} -m pytest -q test_ok.py &\np2=$!\n"
                "wait $p1 && wait $p2\n",
                encoding="utf-8",
            )
            st_par, rc_par = mc.run_test_cmd(["/bin/sh", "run_parallel.sh"], work, timeout=15, repo_root=repo)
            self.assertEqual((st_par, rc_par), ("PASS", 0))

            # 3) Astra #5a: env -i / env - / --ignore-environment / -u PYTHONPATH / --unset=PYTEST_PLUGINS / _AGENTS_MUTATE_* refused!
            bad_env_cmds = [
                ["/usr/bin/env", "-i", sys.executable, "-c", "pass"],
                ["/usr/bin/env", "-", sys.executable, "-c", "pass"],
                ["/usr/bin/env", "--ignore-environment", sys.executable, "-c", "pass"],
                ["/usr/bin/env", "-u", "PYTHONPATH", sys.executable, "-c", "pass"],
                ["/usr/bin/env", "-uPYTHONPATH", sys.executable, "-c", "pass"],
                ["/usr/bin/env", "--unset=PYTEST_PLUGINS", sys.executable, "-c", "pass"],
                ["/usr/bin/env", "-u", "_AGENTS_MUTATE_RUN_TMP", sys.executable, "-c", "pass"],
                ["/usr/bin/env", "_AGENTS_MUTATE_RUN_TMP=/tmp", sys.executable, "-c", "pass"],
            ]
            for bad_cmd in bad_env_cmds:
                with self.subTest(cmd=bad_cmd), self.assertRaises(SystemExit):
                    mc.run_test_cmd(bad_cmd, work, timeout=10, repo_root=repo)

            # 4) Astra #5b: `env PYTHONPATH=` clears parent PYTHONPATH (never re-injects parent dir) while keeping hook_dir!
            parent_extra = root / "parent_extra_pkg"
            parent_extra.mkdir()
            (parent_extra / "parent_only_mod.py").write_text("X = 1\n", encoding="utf-8")
            with patch.dict(os.environ, PYTHONPATH=str(parent_extra.resolve())):
                st_clr, rc_clr = mc.run_test_cmd(
                    [
                        "/usr/bin/env", "PYTHONPATH=", sys.executable, "-c",
                        f"import sys; assert {str(parent_extra.resolve())!r} not in sys.path",
                    ],
                    work, timeout=10, repo_root=repo,
                )
                self.assertEqual((st_clr, rc_clr), ("PASS", 0))
                st_clr_live, _ = mc.run_test_cmd(
                    [
                        "/usr/bin/env", "PYTHONPATH=", sys.executable, "-c",
                        f"import sys; sys.path.insert(0, {str(repo.resolve())!r}); import mod_h",
                    ],
                    work, timeout=10, repo_root=repo,
                )
                self.assertEqual(st_clr_live, "ERROR")

            # 5) Astra #6a: SourcelessFileLoader given PosixPath directly to live .pyc MUST yield ERROR!
            live_pyc = Path(py_compile.compile(str(repo / "mod_h.py")))
            st_pl, _ = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    (
                        "import importlib.machinery, pathlib, types; "
                        f"l = importlib.machinery.SourcelessFileLoader('_sl_p', pathlib.Path({str(live_pyc.resolve())!r})); "
                        "m = types.ModuleType('_sl_p'); l.exec_module(m); assert m.check(1)"
                    ),
                ],
                work, timeout=10, repo_root=repo,
            )
            self.assertEqual(st_pl, "ERROR")

            # 6) Astra #6b: compile() and exec() with relative path into live repo MUST yield ERROR!
            st_comp_rel, _ = mc.run_test_cmd(
                [sys.executable, "-c", "compile('x = 1\\n', '../r3h_repo/mod_h.py', 'exec')"],
                work, timeout=10, repo_root=repo,
            )
            self.assertEqual(st_comp_rel, "ERROR")
            st_exec_rel, _ = mc.run_test_cmd(
                [sys.executable, "-c", "exec(compile('x = 1\\n', '../r3h_repo/mod_h.py', 'exec'), {})"],
                work, timeout=10, repo_root=repo,
            )
            self.assertEqual(st_exec_rel, "ERROR")

    def test_r31_fixes_unified_wrapper_parser_fast_skip_symlink_bytes_path_and_signal_timeout(self):
        import os
        import signal as sig_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "r31_repo"
            repo.mkdir()
            (repo / "mod_z.py").write_text("def f(x):\n    return x > 0\n", encoding="utf-8")
            (repo / "test_sig.py").write_text(
                "import os, signal\ndef test_kill():\n    os.kill(os.getpid(), signal.SIGTERM)\n",
                encoding="utf-8",
            )
            (repo / "test_sleep.py").write_text(
                "import time\ndef test_wait():\n    time.sleep(5)\n",
                encoding="utf-8",
            )
            work = root / "r31_work"
            mc.stage_isolated_copy(repo, work)

            # 1) Neon #2: bundled env flags (-vu PYTHONPATH, -vC /tmp python -E, -S) caught; -C /tmp/timeout is NOT timeout!
            for bad_cmd in (
                ["/usr/bin/env", "-vu", "PYTHONPATH", sys.executable, "-c", "pass"],
                ["/usr/bin/env", "-vC", "/tmp", sys.executable, "-E", "-c", "pass"],
                ["/usr/bin/env", "-S", f"{sys.executable} -E -c pass"],
                ["/usr/bin/env", "--split-string=python3 -I -c pass"],
            ):
                with self.subTest(cmd=bad_cmd), self.assertRaises(SystemExit):
                    mc.run_test_cmd(bad_cmd, work, timeout=10, repo_root=repo)
            exec_i, has_to, preserve, bad_env = mc._parse_cmd_wrappers(
                ["/usr/bin/env", "-C", "/tmp/timeout", sys.executable, "test.py"]
            )
            self.assertEqual((exec_i, has_to, preserve, bad_env), (3, False, False, None))

            # 2) Opus L1 note: bytes filename in compile() pointing to live repo MUST yield ERROR (kills bytes mutant)!
            live_mod_bytes = os.fsencode(repo.resolve() / "mod_z.py")
            st_bytes, _ = mc.run_test_cmd(
                [sys.executable, "-c", f"compile('x = 1\\n', {live_mod_bytes!r}, 'exec')"],
                work, timeout=10, repo_root=repo,
            )
            self.assertEqual(st_bytes, "ERROR")

            # 3) Astra #5: symlink inside external prefix pointing to live repo MUST resolve BEFORE _FAST_SKIP_PREFIXES!
            ext_link_dir = root / "ext_prefix" / "lib"
            ext_link_dir.mkdir(parents=True)
            ext_link = ext_link_dir / "linked_mod.py"
            ext_link.symlink_to(repo.resolve() / "mod_z.py")
            st_ext_sym, _ = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    (
                        "import sitecustomize; "
                        f"sitecustomize._FAST_SKIP_PREFIXES = ({str((root / 'ext_prefix').resolve()) + os.sep!r},); "
                        "sitecustomize._PATH_VERDICT_CACHE.clear(); "
                        f"assert sitecustomize._path_is_live_repo_source({str(ext_link)!r}, allow_relative=True)"
                    ),
                ],
                work, timeout=10, repo_root=repo,
            )
            self.assertEqual(st_ext_sym, "PASS")

            # 4) Astra #7: SIGTERM and GNU `timeout` killing pytest (started=1, finished=0) classify as SIGNAL / TIMEOUT!
            st_sig, rc_sig = mc.run_test_cmd(
                [sys.executable, "-m", "pytest", "-q", "test_sig.py"],
                work, timeout=15, repo_root=repo,
            )
            self.assertEqual((st_sig, rc_sig), ("SIGNAL", -sig_mod.SIGTERM))
            st_to, rc_to = mc.run_test_cmd(
                ["/usr/bin/timeout", "1", sys.executable, "-m", "pytest", "-q", "test_sleep.py"],
                work, timeout=15, repo_root=repo,
            )
            self.assertEqual((st_to, rc_to), ("TIMEOUT", 124))

    def test_r32_astra_fixes_attached_env_chdir_retargeted_symlink_and_fork_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "r32_repo"
            repo.mkdir()
            (repo / "mod_a.py").write_text("VAL = 1\n", encoding="utf-8")
            (repo / "test_fork.py").write_text(
                "import atexit, os\n"
                "def test_real_fork():\n"
                "    pid = os.fork()\n"
                "    if pid == 0:\n"
                "        atexit._run_exitfuncs()\n"
                "        os._exit(0)\n"
                "    _, st = os.waitpid(pid, 0)\n"
                "    assert os.WIFEXITED(st) and os.WEXITSTATUS(st) == 0\n",
                encoding="utf-8",
            )
            work = root / "r32_work"
            mc.stage_isolated_copy(repo, work)

            # 1) Astra #1: `env -C<repo>` and `env -vC<repo>` MUST remap attached chdir target to isolated work dir!
            for cflag in (f"-C{repo.resolve()}", f"-vC{repo.resolve()}"):
                st_c, rc_c = mc.run_test_cmd(
                    [
                        "/usr/bin/env", cflag, sys.executable, "-c",
                        f"import os, pathlib; assert pathlib.Path(os.getcwd()).resolve() == pathlib.Path({str(work.resolve())!r})",
                    ],
                    work, timeout=10, repo_root=repo,
                )
                self.assertEqual((st_c, rc_c), ("PASS", 0), msg=cflag)

            # 2) Astra #6: retargeting a symlink mid-run MUST NOT return a stale cached False verdict!
            st_sym, rc_sym = mc.run_test_cmd(
                [
                    sys.executable, "-c",
                    (
                        "import pathlib, sitecustomize; "
                        f"link = pathlib.Path({str((work / 'dyn_link.py').resolve())!r}); "
                        f"safe = pathlib.Path({str((work / 'mod_a.py').resolve())!r}); "
                        f"live = pathlib.Path({str((repo / 'mod_a.py').resolve())!r}); "
                        "link.symlink_to(safe); "
                        "assert not sitecustomize._path_is_live_repo_source(str(link), allow_relative=True); "
                        "link.unlink(); link.symlink_to(live); "
                        "assert sitecustomize._path_is_live_repo_source(str(link), allow_relative=True)"
                    ),
                ],
                work, timeout=10, repo_root=repo,
            )
            self.assertEqual((st_sym, rc_sym), ("PASS", 0))

            # 3) Astra #7: real os.fork() child exiting 0 inside pytest MUST NOT trigger parent's atexit -> PASS!
            st_fk, rc_fk = mc.run_test_cmd(
                [sys.executable, "-m", "pytest", "-q", "test_fork.py"],
                work, timeout=15, repo_root=repo,
            )
            self.assertEqual((st_fk, rc_fk), ("PASS", 0))


if __name__ == "__main__":
    unittest.main()
