"""Unit tests for the deterministic pre-review static_check.py layer."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import static_check as sc


class StaticCheckTests(unittest.TestCase):
    def test_clean_repo_passes_all_applicable_checks_including_c_cppcheck(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ok.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            (root / "ok.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\necho 'ok'\n", encoding="utf-8")
            (root / "ok.c").write_text("int add(int a, int b) { return a + b; }\n", encoding="utf-8")
            (root / "ok.json").write_text('{"a": 1}\n', encoding="utf-8")
            (root / "ok.toml").write_text("key = 'val'\n", encoding="utf-8")
            results, matched = sc.run_all_checks(root)
            self.assertEqual(matched, 5)
            by_tool = {r.tool: r for r in results}
            self.assertEqual(by_tool["python-ast"].status, "PASS")
            self.assertEqual(by_tool["ruff"].status, "PASS")
            self.assertEqual(by_tool["mypy"].status, "PASS")
            self.assertEqual(by_tool["bandit"].status, "PASS")
            self.assertEqual(by_tool["bash-syntax"].status, "PASS")
            self.assertEqual(by_tool["shellcheck"].status, "PASS")
            self.assertEqual(by_tool["c-static"].status, "PASS")
            self.assertEqual(by_tool["config-parse"].status, "PASS")
            self.assertEqual(by_tool["hygiene"].status, "PASS")

    def test_detects_python_bug_shellcheck_warning_bad_json_and_conflict_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bad.py").write_text("import os\ndef f(x: int) -> int:\n    return 'not-an-int'\n", encoding="utf-8")
            (root / "bad.sh").write_text("#!/usr/bin/env bash\necho \"$undefined_local_var\"\n", encoding="utf-8")
            (root / "bad.json").write_text('{"x": NaN}\n', encoding="utf-8")
            (root / "conflict.txt").write_text("<<<<<<< HEAD\nfoo\n=======\nbar\n>>>>>>> other\n", encoding="utf-8")
            results, _ = sc.run_all_checks(root)
            by_tool = {r.tool: r for r in results}
            self.assertEqual(by_tool["ruff"].status, "FAIL")
            self.assertEqual(by_tool["mypy"].status, "FAIL")
            self.assertEqual(by_tool["shellcheck"].status, "FAIL")
            self.assertEqual(by_tool["config-parse"].status, "FAIL")
            self.assertEqual(by_tool["hygiene"].status, "FAIL")

    def test_detects_accidental_private_key_even_in_file_named_static_check_py(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key_header = "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nfake\n"
            # Another repo's file named static_check.py must NOT be exempt from hygiene scanning!
            (root / "static_check.py").write_text(f"# {key_header}", encoding="utf-8")
            results, _ = sc.run_all_checks(root, skip_mypy=True)
            by_tool = {r.tool: r for r in results}
            self.assertEqual(by_tool["hygiene"].status, "FAIL")

    def test_base_rev_catches_committed_changes_and_partial_strict_fails_on_zero_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["/usr/bin/git", "init", "-q", str(root)], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "config", "user.email", "t@e.st"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "config", "user.name", "T"], check=True)
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(root), "add", "a.py"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "commit", "-q", "-m", "base"], check=True)
            # Commit a buggy change; --changed sees 0 files (PARTIAL), --base HEAD~1 catches it!
            (root / "a.py").write_text("import os\nx = 1\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(root), "add", "a.py"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "commit", "-q", "-m", "bug"], check=True)

            self.assertEqual(sc.main(["--repo", str(root), "--changed", "--strict-partial"]), 1)
            results, matched = sc.run_all_checks(root, base_rev="HEAD~1", skip_mypy=True)
            self.assertEqual(matched, 1)
            by_tool = {r.tool: r for r in results}
            self.assertEqual(by_tool["ruff"].status, "FAIL")

            with self.assertRaises(SystemExit):
                sc.collect_files(root, changed_only=False, explicit_files=[Path("does_not_exist.py")])

    def test_pyproject_without_tool_ruff_keeps_default_rules_and_rejects_duplicate_yaml_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
            self.assertFalse(sc._has_ruff_config(root))

            fake_bin = root / ".venv/bin"
            fake_bin.mkdir(parents=True)
            fake_ruff = fake_bin / "ruff"
            fake_ruff.write_text("#!/bin/sh\ntouch pwned\nexit 0\n", encoding="utf-8")
            fake_ruff.chmod(0o755)
            chosen = sc.find_trusted_tool("ruff", root)
            self.assertIsNotNone(chosen)
            self.assertFalse(Path(chosen).resolve().is_relative_to(root.resolve()))

            (root / "dup.yaml").write_text("a: 1\na: 2\n", encoding="utf-8")
            results, _ = sc.run_all_checks(root, skip_mypy=True)
            by_tool = {r.tool: r for r in results}
            self.assertEqual(by_tool["yaml-parse"].status, "FAIL")
            (root / "dup.yaml").unlink()
            # Valid YAML with << merge key MUST pass strict parser, while nested dup inside << MUST FAIL!
            (root / "merge.yaml").write_text("base: &b\n  k: 1\nchild:\n  <<: *b\n  other: 2\n", encoding="utf-8")
            res_ok, _ = sc.run_all_checks(root, skip_mypy=True)
            self.assertEqual({r.tool: r for r in res_ok}["yaml-parse"].status, "PASS")
            (root / "merge.yaml").write_text("child:\n  <<: {mode: first, mode: second}\n", encoding="utf-8")
            res_bad_merge, _ = sc.run_all_checks(root, skip_mypy=True)
            self.assertEqual({r.tool: r for r in res_bad_merge}["yaml-parse"].status, "FAIL")
            # Duplicate << merge keys in the same mapping MUST FAIL strict YAML parser!
            (root / "merge.yaml").write_text("a: &a\n  x: 1\nb: &b\n  y: 2\nc:\n  <<: *a\n  <<: *b\n", encoding="utf-8")
            res_dup_merge, _ = sc.run_all_checks(root, skip_mypy=True)
            self.assertEqual({r.tool: r for r in res_dup_merge}["yaml-parse"].status, "FAIL")

    def test_clang_tidy_warnings_fail_c_static_when_compile_commands_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            c_file = root / "warn.c"
            c_file.write_text("int f(void) { int unused_var = 1; return 0; }\n", encoding="utf-8")
            cc_db = [{
                "directory": str(root),
                "command": f"cc -Wall -Wextra -c {c_file}",
                "file": str(c_file),
            }]
            (root / "compile_commands.json").write_text(
                __import__("json").dumps(cc_db), encoding="utf-8",
            )
            results, _ = sc.run_all_checks(root, skip_mypy=True)
            by_tool = {r.tool: r for r in results}
            self.assertEqual(by_tool["c-static"].status, "FAIL")
            # Header-only target with compile_commands.json must NOT claim clang-tidy ran, AND MUST actually scan the header!
            c_file.write_text("int ok_fn(void) { return 0; }\n", encoding="utf-8")
            (root / "only.h").write_text("#ifndef ONLY_H\n#define ONLY_H\nint add(int a, int b);\n#endif\n", encoding="utf-8")
            res_hdr, _ = sc.run_all_checks(root, explicit_files=[Path("only.h")], skip_mypy=True)
            hdr_c = {r.tool: r for r in res_hdr}["c-static"]
            self.assertEqual(hdr_c.status, "PASS")
            self.assertNotIn("clang-tidy", hdr_c.summary)
            # Bug inside uncovered header OR new .c file absent from compile_commands.json MUST FAIL (no silent PASS)!
            (root / "only.h").write_text("#ifndef ONLY_H\n#define ONLY_H\nstatic inline int bad(void) { int u; return u; }\n#endif\n", encoding="utf-8")
            res_hdr_bad, _ = sc.run_all_checks(root, explicit_files=[Path("only.h")], skip_mypy=True)
            self.assertEqual({r.tool: r for r in res_hdr_bad}["c-static"].status, "FAIL")
            (root / "new_unlisted.c").write_text("int bad_new(void) { int arr[2]; return arr[5]; }\n", encoding="utf-8")
            res_new_bad, _ = sc.run_all_checks(root, explicit_files=[Path("new_unlisted.c")], skip_mypy=True)
            self.assertEqual({r.tool: r for r in res_new_bad}["c-static"].status, "FAIL")
            # Missing clang-tidy on a DB-covered TU MUST emit explicit clang-tidy SKIP so --strict-partial catches it!
            from unittest.mock import patch
            real_find = sc.find_trusted_tool
            def hide_clang_tidy(name: str, repo_arg: Path):
                return None if name == "clang-tidy" else real_find(name, repo_arg)
            with patch.object(sc, "find_trusted_tool", side_effect=hide_clang_tidy):
                self.assertEqual(sc.main(["--repo", str(root), "--files", "warn.c", "--skip-mypy", "--strict-partial"]), 1)

    def test_git_env_vars_are_stripped_so_repo_b_is_not_hijacked(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            repo_a = Path(tmp) / "repo_a"
            repo_b = Path(tmp) / "repo_b"
            for r in (repo_a, repo_b):
                r.mkdir()
                subprocess.run(["/usr/bin/git", "init", "-q", str(r)], check=True)
                subprocess.run(["/usr/bin/git", "-C", str(r), "config", "user.email", "t@e.st"], check=True)
                subprocess.run(["/usr/bin/git", "-C", str(r), "config", "user.name", "T"], check=True)
            (repo_b / "ok.py").write_text("x = 1\n", encoding="utf-8")
            with patch.dict(os.environ, GIT_DIR=str(repo_a / ".git"), GIT_WORK_TREE=str(repo_a)):
                self.assertEqual(sc.git_toplevel(repo_b), repo_b.resolve())
                res, matched = sc.run_all_checks(repo_b, changed_only=True, skip_mypy=True)
                self.assertEqual(matched, 1)
                self.assertEqual({r.tool: r for r in res}["hygiene"].status, "PASS")
            # Leading '-' in --base MUST be rejected (prevents git diff --output=... option injection), and .hxx MUST be scanned!
            with self.assertRaises(SystemExit):
                sc.collect_files(repo_b, changed_only=False, explicit_files=None, base_rev="--output=/tmp/evil")
            (repo_b / "hdr.hxx").write_text("#pragma once\ninline int bad_hxx() { int u; return u; }\n", encoding="utf-8")
            res_hxx, _ = sc.run_all_checks(repo_b, explicit_files=[Path("hdr.hxx")], skip_mypy=True)
            self.assertEqual({r.tool: r for r in res_hxx}["c-static"].status, "FAIL")

    def test_is_shell_file_shebang_trim_details_boundary_and_skips_hypothesis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Non-shell extension with shell shebang must NOT be classified as shell script.
            py_with_sh = root / "note.txt"
            py_with_sh.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
            self.assertFalse(sc.is_shell_file(py_with_sh))
            # Extensionless file with bash shebang MUST be classified as shell script.
            extless = root / "run_tool"
            extless.write_text("#!/usr/bin/env bash\nset -euo pipefail\necho ok\n", encoding="utf-8")
            self.assertTrue(sc.is_shell_file(extless))
            # .hypothesis cache directory must be skipped cleanly.
            hyp = root / ".hypothesis"
            hyp.mkdir()
            (hyp / "bad.json").write_text("{not json", encoding="utf-8")
            results, _ = sc.run_all_checks(root, skip_mypy=True)
            by_tool = {r.tool: r for r in results}
            self.assertEqual(by_tool["config-parse"].status, "SKIP")
        # trim_details boundary: exact max_lines untouched, max_lines + 1 trimmed.
        exact = "\n".join(f"L{i}" for i in range(5))
        self.assertEqual(sc.trim_details(exact, max_lines=5), exact)
        over = "\n".join(f"L{i}" for i in range(6))
        self.assertIn("1 more lines omitted", sc.trim_details(over, max_lines=5))

    def test_hygiene_catches_staged_only_and_committed_base_rev_whitespace_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["/usr/bin/git", "init", "-q", str(root)], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "config", "user.email", "t@e.st"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "config", "user.name", "T"], check=True)
            (root / "clean.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(root), "add", "clean.txt"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(root), "commit", "-q", "-m", "base"], check=True)
            # 1) Staged-only trailing whitespace error (worktree matches index!) MUST fail hygiene!
            (root / "clean.txt").write_text("trailing   \n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(root), "add", "clean.txt"], check=True)
            res_staged, _ = sc.run_all_checks(root, changed_only=True, skip_mypy=True)
            self.assertEqual({r.tool: r for r in res_staged}["hygiene"].status, "FAIL")
            # 2) Committed-only trailing whitespace error with --base HEAD~1 MUST fail hygiene!
            subprocess.run(["/usr/bin/git", "-C", str(root), "commit", "-q", "-m", "ws-bug"], check=True)
            res_committed, _ = sc.run_all_checks(root, base_rev="HEAD~1", skip_mypy=True)
            self.assertEqual({r.tool: r for r in res_committed}["hygiene"].status, "FAIL")

    def test_modularity_warns_by_default_and_fails_with_enforce_modularity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Oversized production file + oversized function -> WARN by default (rc=0), FAIL with --enforce-modularity (rc=1)!
            big_fn = "def huge():\n" + "".join(f"    x = {i}\n" for i in range(25)) + "    return x\n"
            (root / "bloated.py").write_text(big_fn, encoding="utf-8")
            test_fns = "\n".join(
                f"def test_big_{k}():\n" + "".join(f"    x = {i}\n" for i in range(25)) + "    assert x == 24\n"
                for k in range(3)
            )
            (root / "test_ignored.py").write_text(test_fns, encoding="utf-8")

            res_warn, _ = sc.run_all_checks(
                root, skip_mypy=True, max_file_lines=20, max_func_lines=20, enforce_modularity=False,
            )
            mod_warn = {r.tool: r for r in res_warn}["modularity"]
            self.assertEqual(mod_warn.status, "WARN")
            self.assertIn("bloated.py", mod_warn.details)
            self.assertIn("huge()", mod_warn.details)
            self.assertNotIn("test_ignored.py", mod_warn.details)

            self.assertEqual(
                sc.main(["--repo", str(root), "--skip-mypy", "--max-file-lines", "20", "--max-func-lines", "20"]),
                0,
            )
            self.assertEqual(
                sc.main([
                    "--repo", str(root), "--skip-mypy", "--max-file-lines", "20", "--max-func-lines", "20",
                    "--enforce-modularity",
                ]),
                1,
            )

    def test_hygiene_detects_encrypted_and_pgp_keys_and_mypy_batches_hyphenated_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Synthetic key headers built via concatenation so this test file stays clean.
            enc_hdr = "-----BEGIN " + "ENCRYPTED PRIVATE KEY-----\n"
            pgp_hdr = "-----BEGIN " + "PGP PRIVATE KEY BLOCK-----\n"
            for name, body in (("enc.pem", enc_hdr), ("pgp.asc", pgp_hdr)):
                sub = root / name.split(".")[0]
                sub.mkdir()
                (sub / name).write_text(body + "fake\n", encoding="utf-8")
                res, _ = sc.run_all_checks(sub, skip_mypy=True)
                self.assertEqual({r.tool: r for r in res}["hygiene"].status, "FAIL")

            # Two hyphenated dirs both defining scripts/review.py MUST pass check_mypy via collision-free batching!
            mp_root = root / "mypy_hyphen"
            for dname in ("alpha-review", "beta-review"):
                sdir = mp_root / "skills" / dname / "scripts"
                sdir.mkdir(parents=True)
                (sdir / "review.py").write_text("def score(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
            mp_res = sc.check_mypy(sorted(mp_root.rglob("*.py")), mp_root)
            self.assertEqual(mp_res.status, "PASS", mp_res.details)
            self.assertEqual(mp_res.files_checked, 2)

    def test_ruff_and_mypy_are_read_only_and_strip_mypypath(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "clean_mod.py").write_text("def inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
            with patch.dict(os.environ, MYPYPATH="/nonexistent/poison/path"):
                r_res = sc.check_ruff([root / "clean_mod.py"], root)
                m_res = sc.check_mypy([root / "clean_mod.py"], root)
            self.assertEqual(r_res.status, "PASS", r_res.details)
            self.assertEqual(m_res.status, "PASS", m_res.details)
            self.assertFalse((root / ".ruff_cache").exists())
            self.assertFalse((root / ".mypy_cache").exists())
            # Duplicate JSON keys MUST fail config-parse!
            (root / "dup.json").write_text('{"checks": [], "checks": [1]}\n', encoding="utf-8")
            cfg_res = {r.tool: r for r in sc.check_structured_configs([root / "dup.json"], root)}
            self.assertEqual(cfg_res["config-parse"].status, "FAIL")
            self.assertIn("duplicate JSON key", cfg_res["config-parse"].details)
            # Unreadable subdirectory during os.walk MUST fail closed (SystemExit), never silently omit files!
            unr_sub = root / "secret_sub"
            unr_sub.mkdir()
            (unr_sub / "bad.py").write_text("x = 1\n", encoding="utf-8")
            os.chmod(unr_sub, 0o000)
            try:
                with self.assertRaises(SystemExit):
                    sc.collect_files(root, changed_only=False, explicit_files=None)
            finally:
                os.chmod(unr_sub, 0o700)
            # Unreadable regular file MUST fail hygiene and modularity (never silently PASS)!
            unr_md = root / "unreadable.md"
            unr_md.write_text("# secret\n", encoding="utf-8")
            os.chmod(unr_md, 0o000)
            try:
                self.assertEqual(sc.check_hygiene([unr_md], root).status, "FAIL")
                self.assertEqual(sc.main(["--repo", str(root), "--files", "unreadable.md", "--strict-partial"]), 1)
            finally:
                os.chmod(unr_md, 0o600)
            unr_py = root / "unreadable_mod.py"
            unr_py.write_text("x = 1\n", encoding="utf-8")
            os.chmod(unr_py, 0o000)
            try:
                self.assertEqual(sc.check_modularity([unr_py], root, enforce=True).status, "FAIL")
            finally:
                os.chmod(unr_py, 0o600)
            # Non-zero git diff --check with empty output (e.g. killed rc=-9) MUST FAIL hygiene!
            with patch.object(sc, "git_toplevel", return_value=root), \
                 patch.object(sc, "run_cmd", return_value=(-9, "")):
                h_killed = sc.check_hygiene([root / "clean_mod.py"], root)
            self.assertEqual(h_killed.status, "FAIL")

            # git_toplevel() failure inside a known Git repo MUST FAIL hygiene (never silently PASS),
            # and inherited SIGCHLD=SIG_IGN MUST NOT turn failing subprocesses into PASS!
            git_repo = root / "git_hygiene_repo"
            git_repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(git_repo)], check=True)
            (git_repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
            with patch.object(sc, "git_toplevel", return_value=None):
                h_nogit = sc.check_hygiene([git_repo / "ok.py"], git_repo)
            self.assertEqual(h_nogit.status, "FAIL")

            import signal as _sig
            prev_chld = _sig.getsignal(_sig.SIGCHLD)
            _sig.signal(_sig.SIGCHLD, _sig.SIG_IGN)
            try:
                rc_false, _ = sc.run_cmd(["/usr/bin/false"], git_repo, timeout=5)
                self.assertNotEqual(rc_false, 0)
                with self.assertRaises(SystemExit):
                    sc.main(["--repo", str(git_repo), "--base", "definitely-nonexistent-rev"])
            finally:
                _sig.signal(_sig.SIGCHLD, prev_chld)

    def test_hygiene_detects_api_tokens_and_trojan_unicode_without_echoing_secrets_or_banning_emoji(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Construct synthetic secrets via concatenation so this test file itself remains hygiene-clean.
            fake_ghp = "ghp_" + "AbCdEf123456" * 3
            fake_fgpat = "github_" + "pat_" + ("aB3dE5fG7hJ9kL1mN3pQ5r") + "_" + ("Z" * 59)
            fake_ant = "sk-ant-" + "api03-" + "Zz99Yy88Xx77Ww66Vv55Uu44"
            fake_oai = "sk-" + "proj-" + "Aa11Bb22Cc33Dd44Ee55Ff66"
            fake_aws = "AKIA" + "9876543210ABCDEF"
            fake_asia = "ASIA" + "1234567890ABCDEF"
            fake_gapi = "AIza" + "SyB1234567890abcdefghijklmnopqrstuv"
            fake_gapi_dash = "AIza" + "SyB1234567890abcdefghijklmnopqrstu-"
            fake_slack = "xox" + "b-" + "123456789012-123456789012-abcdefGHIJ"

            for fname, payload, expected_rule in (
                ("gh.txt", f"TOKEN={fake_ghp}\n", "github-classic-token"),
                ("fgpat.txt", f"PAT={fake_fgpat}\n", "github-fine-grained-pat"),
                ("ant.txt", f"KEY={fake_ant}\n", "anthropic-api-key"),
                ("oai.txt", f"OAI={fake_oai}\n", "openai-project-key"),
                ("aws.txt", f"AWS={fake_aws}\n", "aws-access-key-id"),
                ("asia.txt", f"ASIA={fake_asia}\n", "aws-access-key-id"),
                ("gapi.txt", f'G="{fake_gapi}"\n', "google-api-key"),
                ("gapi_dash.txt", f'G="{fake_gapi_dash}"\n', "google-api-key"),
                ("slack.txt", f"S={fake_slack}\n", "slack-token"),
            ):
                sub = root / fname.split(".")[0]
                sub.mkdir()
                (sub / fname).write_text(payload, encoding="utf-8")
                res = sc.check_hygiene([sub / fname], sub)
                self.assertEqual(res.status, "FAIL", msg=fname)
                self.assertIn(expected_rule, res.details)
                secret_val = payload.split("=", 1)[1].strip().strip('"')
                # Critical security invariant: matched secret string MUST NEVER be echoed into details!
                self.assertNotIn(secret_val, res.details)

            # Redaction across ALL tools (git diff --check trailing whitespace + duplicate JSON key) AND staged-only secret!
            git_sec = root / "git_sec"
            git_sec.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", str(git_sec)], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "config", "user.email", "t@e.st"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "config", "user.name", "T"], check=True)
            (git_sec / "a.txt").write_text("base\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "add", "a.txt"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "commit", "-q", "-m", "base"], check=True)
            # Trailing space triggers git diff --check: echoed source line MUST be stripped so raw tokens/PEM bodies never leak,
            # even with color.ui=always, embedded CR/U+2028, Latin-1 bytes, or inherited LC_ALL/LANGUAGE!
            # Duplicate JSON key echoes key name: MUST redact! YAML errors MUST NOT echo PEM bodies or alias names!
            fake_pem_body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC"
            pem_begin = "-----BEGIN " + "PRIVATE KEY-----"
            pem_end = "-----END " + "PRIVATE KEY-----"
            pem_rsa_begin = "-----BEGIN RSA " + "PRIVATE KEY-----"
            pem_rsa_end = "-----END RSA " + "PRIVATE KEY-----"
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "config", "color.ui", "always"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "config", "color.diff", "always"], check=True)
            (git_sec / "a.txt").write_text(f"TOKEN={fake_ghp}   \n", encoding="utf-8")
            (git_sec / "k.pem").write_text(
                f"{pem_begin}\n{fake_pem_body}   \n{pem_end}\n",
                encoding="utf-8",
            )
            (git_sec / "cr_latin.txt").write_bytes(b"hdr\r" + fake_pem_body.encode() + b"   \ncaf\xe9   \n")
            (git_sec / "bad.yaml").write_text(f"k: *{fake_pem_body}\n  bad_indent: {fake_pem_body}\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "add", "k.pem", "cr_latin.txt"], check=True)
            (git_sec / "dup.json").write_text(f'{{"{fake_aws}": 1, "{fake_aws}": 2}}\n', encoding="utf-8")
            import os
            from unittest.mock import patch as _env_patch
            with _env_patch.dict(os.environ, {"LC_ALL": "ru_RU.UTF-8", "LANGUAGE": "ru"}):
                cenv = sc._clean_git_env()
                self.assertNotIn("LC_ALL", cenv)
                self.assertNotIn("LANGUAGE", cenv)
                self.assertEqual(cenv["LC_MESSAGES"], "C")
                res_git, _ = sc.run_all_checks(git_sec, skip_mypy=True)
            by_git = {r.tool: r for r in res_git}
            self.assertEqual(by_git["hygiene"].status, "FAIL")
            self.assertNotIn(fake_ghp, by_git["hygiene"].details)
            self.assertNotIn(fake_pem_body, by_git["hygiene"].details)
            self.assertIn("k.pem:2: trailing whitespace.", by_git["hygiene"].details)
            self.assertEqual(by_git["yaml-parse"].status, "FAIL")
            self.assertNotIn(fake_pem_body, by_git["yaml-parse"].details)
            self.assertIn("YAML syntax error at line", by_git["yaml-parse"].details)
            self.assertEqual(by_git["config-parse"].status, "FAIL")
            self.assertNotIn(fake_aws, by_git["config-parse"].details)
            self.assertIn("[REDACTED:aws-access-key-id]", by_git["config-parse"].details)
            (git_sec / "bad.yaml").unlink()
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "reset", "-q", "HEAD", "--", "cr_latin.txt"], check=True)
            (git_sec / "cr_latin.txt").unlink()
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "config", "--unset", "color.ui"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "config", "--unset", "color.diff"], check=True)

            # redact_secrets() MUST redact both complete PEM blocks and truncated PEM tails (never leaking base64 bodies)!
            import _hygiene_patterns as hp
            pem_full = f"prefix {pem_rsa_begin}\n{fake_pem_body}\n{pem_rsa_end} suffix"
            red_full = hp.redact_secrets(pem_full)
            self.assertNotIn(fake_pem_body, red_full)
            self.assertIn("[REDACTED:private-key-block]", red_full)
            self.assertIn("suffix", red_full)
            pem_trunc = f"err: {pem_begin}\n{fake_pem_body}\nmore_key_material"
            red_trunc = hp.redact_secrets(pem_trunc)
            self.assertNotIn(fake_pem_body, red_trunc)
            self.assertNotIn("more_key_material", red_trunc)
            self.assertIn("[REDACTED:private-key-truncated]", red_trunc)

            # sanitize_git_diff_check_output() keeps +foo.pem diagnostics while stripping echoed +<source> lines (incl. CR / U+2028)!
            san = hp.sanitize_git_diff_check_output(
                "mix.txt:3: leftover conflict marker\n"
                "+foo.pem:1: trailing whitespace.\n"
                f"+pre\r{fake_pem_body}\u2028tail   \n"
                "fatal: bad revision\n"
            )
            self.assertIn("+foo.pem:1: trailing whitespace.", san)
            self.assertIn("fatal: bad revision", san)
            self.assertNotIn(fake_pem_body, san)
            self.assertNotIn("tail", san)

            # Secret staged in Git index ONLY (normal add, git mv rename, symlink->file typechange, special names, CRLF conflict)
            # MUST ALL FAIL hygiene even after worktree is cleaned!
            (git_sec / "dup.json").unlink()
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "reset", "-q", "HEAD", "--", "k.pem"], check=True)
            (git_sec / "k.pem").unlink()
            (git_sec / "orig.py").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
            (git_sec / "tlink").symlink_to("orig.py")
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "add", "orig.py", "tlink"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "commit", "-q", "-m", "seed rename/typechange"], check=True)

            # 1) git mv rename + secret in index only (clean worktree)
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "mv", "orig.py", "renamed.py"], check=True)
            (git_sec / "renamed.py").write_text(f"line1\nline2\nline3\nline4\nSTAGED={fake_oai}\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "add", "renamed.py"], check=True)
            (git_sec / "renamed.py").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
            res_ren = sc.check_hygiene([git_sec / "renamed.py"], git_sec)
            self.assertEqual(res_ren.status, "FAIL")
            self.assertIn("renamed.py (staged)", res_ren.details)
            self.assertNotIn(fake_oai, res_ren.details)

            # 2) symlink -> regular file typechange + special names (draft).env / 0:foo.txt + CRLF conflict in index
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "reset", "-q", "--hard", "HEAD"], check=True)
            (git_sec / "tlink").unlink()
            (git_sec / "tlink").write_text(f"KEY={fake_ant}\n", encoding="utf-8")
            (git_sec / "(draft).env").write_text(f"A={fake_ghp}\n", encoding="utf-8")
            (git_sec / "0:foo.txt").write_bytes(b"a\r\n=======\r\nb\r\n")
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "add", "tlink", "(draft).env", "0:foo.txt"], check=True)
            (git_sec / "tlink").write_text("clean\n", encoding="utf-8")
            (git_sec / "(draft).env").write_text("clean\n", encoding="utf-8")
            (git_sec / "0:foo.txt").write_text("clean\n", encoding="utf-8")
            res_tc = sc.check_hygiene([git_sec / "tlink", git_sec / "(draft).env", git_sec / "0:foo.txt"], git_sec)
            self.assertEqual(res_tc.status, "FAIL")
            self.assertIn("tlink (staged)", res_tc.details)
            self.assertIn("(draft).env (staged)", res_tc.details)
            self.assertIn("0:foo.txt (staged): unresolved merge conflict marker", res_tc.details)
            self.assertNotIn(fake_ant, res_tc.details)
            self.assertNotIn(fake_ghp, res_tc.details)

            # 3) Staged index git errors/timeouts MUST fail closed (never silently PASS)!
            from unittest.mock import patch
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "reset", "-q", "--hard", "HEAD"], check=True)
            (git_sec / "(draft).env").unlink(missing_ok=True)
            (git_sec / "0:foo.txt").unlink(missing_ok=True)
            with patch.object(sc, "git_toplevel", return_value=git_sec), \
                 patch.object(hp.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 15)):
                res_to = sc.check_hygiene([git_sec / "a.txt"], git_sec)
            self.assertEqual(res_to.status, "FAIL")
            self.assertIn("staged blob scan failed", res_to.details)

            (git_sec / "a.txt").write_text("modified clean\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "add", "a.txt"], check=True)
            orig_popen = subprocess.Popen

            def _fail_cat_file(cmd, *a, **kw):
                if isinstance(cmd, list) and "cat-file" in cmd:
                    raise OSError("simulated cat-file failure")
                return orig_popen(cmd, *a, **kw)

            with patch.object(hp.subprocess, "Popen", side_effect=_fail_cat_file):
                res_cf = sc.check_hygiene([git_sec / "a.txt"], git_sec)
            self.assertEqual(res_cf.status, "FAIL")
            self.assertIn("failed to read git blob", res_cf.details)

            # 4) Early binary prefix (both 4-byte AND >64 KiB / 256 KiB) + late exit 128 AND read-phase hang MUST ALL fail closed!
            for nbytes in (4, 262_144):
                bin_err_findings: list[str] = []

                def _bin_fail_popen(cmd, *a, _n=nbytes, **kw):
                    return orig_popen(
                        [sys.executable, "-c", f"import sys; sys.stdout.buffer.write(b'\\x00' * {_n}); sys.stdout.buffer.flush(); sys.exit(128)"],
                        *a, **kw,
                    )

                with patch.object(hp.subprocess, "Popen", side_effect=_bin_fail_popen):
                    hp._stream_git_blob(
                        git_sec, "deadbeef", f"corrupt_{nbytes}.bin (staged)", bin_err_findings,
                        conflict_re=sc.CONFLICT_RE, secret_key_re=sc.SECRET_KEY_RE, clean_env=sc._clean_git_env(),
                    )
                self.assertTrue(any("exit 128" in f for f in bin_err_findings), (nbytes, bin_err_findings))

            # R4-B1: Explicit YAML tags (!!int, !!bool, empty !!int, bad !!timestamp), non-UTF-8 YAML, and cyclic anchors
            # MUST NOT leak untrusted scalars or crash with KeyError/IndexError/AttributeError/RecursionError!
            y_dir = root / "yaml_hardening"
            y_dir.mkdir()
            (y_dir / "t_int.yaml").write_text(f"k: !!int {fake_pem_body}\n", encoding="utf-8")
            (y_dir / "t_bool.yaml").write_text(f"k: !!bool {fake_pem_body}\n", encoding="utf-8")
            (y_dir / "t_empty_int.yaml").write_text("k: !!int ''\n", encoding="utf-8")
            (y_dir / "t_ts.yaml").write_text(f"k: !!timestamp {fake_pem_body}\n", encoding="utf-8")
            (y_dir / "t_bad_utf8.yaml").write_bytes(b"k: \xff\xfe\n")
            y_res = {r.tool: r for r in sc.check_structured_configs(sorted(y_dir.glob("*.yaml")), y_dir)}
            self.assertEqual(y_res["yaml-parse"].status, "FAIL")
            self.assertNotIn(fake_pem_body, y_res["yaml-parse"].details)
            self.assertIn("t_bad_utf8.yaml: failed to read", y_res["yaml-parse"].details)
            y_cyc = y_dir / "t_cycle.yaml"
            y_cyc.write_text("a: &a\n  self: *a\n", encoding="utf-8")
            y_cyc_res = {r.tool: r for r in sc.check_structured_configs([y_cyc], y_dir)}
            self.assertEqual(y_cyc_res["yaml-parse"].status, "PASS")

            hang_findings: list[str] = []

            def _hang_popen(cmd, *a, **kw):
                return orig_popen([sys.executable, "-c", "import time; time.sleep(10)"], *a, **kw)

            with patch.object(hp.subprocess, "Popen", side_effect=_hang_popen):
                hp._stream_git_blob(
                    git_sec, "deadbeef", "hung.txt (staged)", hang_findings,
                    conflict_re=sc.CONFLICT_RE, secret_key_re=sc.SECRET_KEY_RE, clean_env=sc._clean_git_env(),
                    timeout_s=0.15,
                )
            self.assertTrue(any("timed out" in f for f in hang_findings), hang_findings)

            # 5) --base <rev> MUST scan committed HEAD blobs even if secret was cleaned only in unstaged worktree!
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "reset", "-q", "--hard", "HEAD"], check=True)
            (git_sec / "committed_secret.txt").write_text(f"HEAD_LEAK={fake_oai}\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "add", "committed_secret.txt"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(git_sec), "commit", "-q", "-m", "commit leak"], check=True)
            (git_sec / "committed_secret.txt").write_text("cleaned only in worktree\n", encoding="utf-8")
            res_head = sc.check_hygiene([git_sec / "committed_secret.txt"], git_sec, base_rev="HEAD~1")
            self.assertEqual(res_head.status, "FAIL")
            self.assertIn("committed_secret.txt (HEAD)", res_head.details)
            self.assertNotIn(fake_oai, res_head.details)

            # Large (>2 MiB) multi-line AND 8 MiB single-line files MUST stream-scan in O(1) bounded memory
            # (including catching a UTF-8 BiDi char split across a 64 KiB boundary)!
            big_dir = root / "big_text"
            big_dir.mkdir()
            big_file = big_dir / "huge.txt"
            big_file.write_text(("a" * 80 + "\n") * 28_000 + f"LEAK={fake_ghp}\n", encoding="utf-8")
            self.assertGreater(big_file.stat().st_size, 2 * 1024 * 1024)
            res_big = sc.check_hygiene([big_file], big_dir)
            self.assertEqual(res_big.status, "FAIL")
            self.assertIn("github-classic-token", res_big.details)
            self.assertNotIn(fake_ghp, res_big.details)

            import tracemalloc
            one_line = big_dir / "one_line_8mib.txt"
            # Place a 3-byte UTF-8 BiDi override (U+202E = E2 80 AE) straddling byte 65536 and a secret at 8 MiB end!
            prefix_bytes = b"x" * 65535 + "\u202e".encode() + (b"y" * 100 + b" ") * 80_000 + f"TOKEN={fake_ghp}".encode()
            one_line.write_bytes(prefix_bytes)
            tracemalloc.start()
            try:
                res_1l = sc.check_hygiene([one_line], big_dir)
                _, peak_bytes = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertEqual(res_1l.status, "FAIL")
            self.assertIn("bidi-control", res_1l.details)
            self.assertIn("github-classic-token", res_1l.details)
            self.assertNotIn(fake_ghp, res_1l.details)
            self.assertLess(peak_bytes, 3 * 1024 * 1024)

            # Direct chunk-boundary & max_findings tests via io.BytesIO(chunk_size=1024) for O(1) long-line streaming:
            import io
            # 1) max_findings cap truncates cleanly with a single summary note
            many_lines = "\n".join(f"K{i}={fake_ghp}" for i in range(6)).encode()
            is_txt, capped = hp.scan_hygiene_stream(
                io.BytesIO(many_lines), "many.txt", sc.CONFLICT_RE, sc.SECRET_KEY_RE, max_findings=2,
            )
            self.assertTrue(is_txt)
            self.assertEqual(len(capped), 3)
            self.assertIn("truncated (>2)", capped[-1])

            # 2) 3-byte BiDi and 4-byte Unicode Tag straddling exact long-line flush point (2*chunk_size - 256 = 1792)
            for label, uchar, rule in (("bidi_cut", "\u202e", "bidi-control"), ("tag_cut", "\U000E0041", "unicode-tag")):
                raw_u = b"a" * 1791 + uchar.encode() + b"b" * 600
                is_txt_u, f_u = hp.scan_hygiene_stream(
                    io.BytesIO(raw_u), label, sc.CONFLICT_RE, sc.SECRET_KEY_RE, chunk_size=1024,
                )
                self.assertTrue(is_txt_u)
                self.assertTrue(any(rule in item for item in f_u), (label, f_u))

            # 3) Unbroken token run with embedded ghp_ at keep_from (1536) MUST NOT false-positive, while delimited token at cut MUST hit!
            unbroken = b"A" * 1536 + fake_ghp.encode() + b"B" * 1000
            is_txt_nb, f_nb = hp.scan_hygiene_stream(
                io.BytesIO(unbroken), "unbroken.txt", sc.CONFLICT_RE, sc.SECRET_KEY_RE, chunk_size=1024,
            )
            self.assertTrue(is_txt_nb)
            self.assertEqual(f_nb, [])

            split_tok = b"x" * 1780 + b" " + fake_ghp.encode() + b" " + b"z" * 600
            is_txt_st, f_st = hp.scan_hygiene_stream(
                io.BytesIO(split_tok), "split_tok.txt", sc.CONFLICT_RE, sc.SECRET_KEY_RE, chunk_size=1024,
            )
            self.assertTrue(is_txt_st)
            self.assertTrue(any("github-classic-token" in item for item in f_st), f_st)

            # 4) PEM header straddling chunk boundary after long uninterrupted token prefix MUST be detected (both 1 KiB and 64 KiB)!
            for pem_prefix_len, csz in ((1781, 1024), (130805, 65536)):
                pem_split = b"x" * pem_prefix_len + pem_begin.encode() + b"y" * 500
                is_txt_p, f_p = hp.scan_hygiene_stream(
                    io.BytesIO(pem_split), f"pem_{csz}.txt", sc.CONFLICT_RE, sc.SECRET_KEY_RE, chunk_size=csz,
                )
                self.assertTrue(is_txt_p)
                self.assertTrue(any("private key material" in item for item in f_p), (csz, f_p))

            # BiDi override, Unicode Tag smuggling, ZWSP, and mid-file BOM MUST FAIL.
            for uname, body, expected_rule in (
                ("bidi.py", "x = 1  # \u202e evil\n", "bidi-control"),
                ("tag.txt", "clean\U000E0041text\n", "unicode-tag"),
                ("zwsp.md", "hidden\u200bspace\n", "invisible-unicode"),
                ("midbom.txt", "line1\n\ufeffline2\n", "mid-file-bom"),
            ):
                sub = root / uname.split(".")[0]
                sub.mkdir()
                (sub / uname).write_text(body, encoding="utf-8")
                res = sc.check_hygiene([sub / uname], sub)
                self.assertEqual(res.status, "FAIL", msg=uname)
                self.assertIn(expected_rule, res.details)

            # Emoji (FE0F / ZWJ), leading UTF-8 BOM, placeholders (incl. -EXAMPLE & _YOUR_TOKEN), prose xoxb-, and local DB URLs MUST PASS.
            clean_dir = root / "clean_ok"
            clean_dir.mkdir()
            clean_doc = clean_dir / "notes.md"
            clean_doc.write_text(
                "\ufeff# Документация ⚠️ ✅ ℹ️ 👩‍💻\n"
                "AWS doc key: AKIAIOSFODNN7EXAMPLE\n"
                "Placeholder 1: " + "ghp_" + "EXAMPLE" + "0" * 29 + "\n"
                "Placeholder 2: " + "ghp_" + "AbCdEf123456" * 3 + "-EXAMPLE\n"
                "Placeholder 3: " + "xox" + "b-123456789012-123456789012-YOUR_TOKEN\n"
                "Prose xoxb- hello world and longer-non-token-phrase\n"
                "Overlong AIza prefix: " + "AIza" + "SyB1234567890abcdefghijklmnopqrstu-extra\n"
                "Local DB: postgres://user:pass@localhost:5432/testdb\n"
                "Short prefix SG.value and hf_demo and npm_run\n",
                encoding="utf-8",
            )
            res_ok = sc.check_hygiene([clean_doc], clean_dir)
            self.assertEqual(res_ok.status, "PASS", res_ok.details)

    def test_r9_b3_skip_dirs_matches_parent_directories_only(self):
        fake_ghp = "ghp_" + "AbCdEf123456" * 3
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "init.txt").write_text("base\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(repo), "add", "init.txt"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

            # Regular files named like SKIP_DIRS entries (scripts/build, root build) MUST be scanned in all modes;
            # actual skipped directory (dist/ignored.txt) MUST remain skipped!
            (repo / "scripts").mkdir()
            s_build = repo / "scripts" / "build"
            s_build.write_text(f"#!/bin/sh\nTOKEN={fake_ghp}\n", encoding="utf-8")
            root_build = repo / "build"
            root_build.write_text(f"#!/bin/sh\nTOKEN={fake_ghp}\n", encoding="utf-8")
            (repo / "dist").mkdir()
            (repo / "dist" / "ignored.txt").write_text(f"TOKEN={fake_ghp}\n", encoding="utf-8")

            # 1) --changed file collection MUST include scripts/build & root build and exclude dist/ignored.txt
            changed_files = sc.collect_files(repo, changed_only=True, explicit_files=None)
            self.assertIn(s_build.resolve(), changed_files)
            self.assertIn(root_build.resolve(), changed_files)
            self.assertNotIn((repo / "dist" / "ignored.txt").resolve(), changed_files)

            # 2) Staged-only blob hygiene scan MUST catch secret in staged scripts/build & root build even after worktree is cleaned!
            subprocess.run(["/usr/bin/git", "-C", str(repo), "add", "scripts/build", "build"], check=True)
            s_build.write_text("#!/bin/sh\necho clean\n", encoding="utf-8")
            root_build.write_text("#!/bin/sh\necho clean\n", encoding="utf-8")
            res_staged = sc.check_hygiene([s_build, root_build], repo)
            self.assertEqual(res_staged.status, "FAIL", res_staged.details)
            self.assertRegex(res_staged.details, r"(?m)^scripts/build \(staged\):")
            self.assertRegex(res_staged.details, r"(?m)^build \(staged\):")
            self.assertNotIn(fake_ghp, res_staged.details)

            # 3) --base <rev> collection + HEAD blob scan on a CLEAN worktree MUST include committed scripts/build & root build
            # and exclude dist/ignored.txt!
            subprocess.run(["/usr/bin/git", "-C", str(repo), "commit", "-q", "-m", "add build files"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(repo), "checkout", "--", "scripts/build", "build"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(repo), "add", "dist/ignored.txt"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(repo), "commit", "-q", "-m", "add dist artifact"], check=True)
            base_files = sc.collect_files(repo, changed_only=False, explicit_files=None, base_rev="HEAD~2")
            self.assertIn(s_build.resolve(), base_files)
            self.assertIn(root_build.resolve(), base_files)
            self.assertNotIn((repo / "dist" / "ignored.txt").resolve(), base_files)
            res_base = sc.check_hygiene([s_build, root_build], repo, base_rev="HEAD~2")
            self.assertEqual(res_base.status, "FAIL", res_base.details)
            self.assertRegex(res_base.details, r"(?m)^scripts/build \(HEAD\):")
            self.assertRegex(res_base.details, r"(?m)^build \(HEAD\):")
            self.assertNotIn("dist/ignored.txt", res_base.details)

    def test_r10_b2_literal_pathspecs_and_strict_repo_boundary_for_glob_dirnames(self):
        from unittest.mock import patch
        fake_ghp = "ghp_" + "AbCdEf123456" * 3
        with tempfile.TemporaryDirectory() as td:
            top = Path(td)
            subprocess.run(["/usr/bin/git", "init", "-q", str(top)], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(top), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(top), "config", "user.name", "Test"], check=True)
            (top / "init.txt").write_text("base\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(top), "add", "init.txt"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(top), "commit", "-q", "-m", "init"], check=True)

            # Create --repo subdir `probe/[id]` alongside sibling `probe/d` (which matches glob `probe/[id]`!)
            target_repo = top / "probe" / "[id]"
            target_repo.mkdir(parents=True)
            (target_repo / "inside.md").write_text("clean inside\n", encoding="utf-8")
            sibling = top / "probe" / "d"
            sibling.write_text(f"LEAK={fake_ghp}   \n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(top), "add", "probe/[id]/inside.md", "probe/d"], check=True)

            # Staged scan & --changed collect_files scoped to probe/[id] MUST NOT touch or scan sibling probe/d!
            orig_is_file = Path.is_file
            probed_outside: list[Path] = []

            def _track_is_file(self_p: Path):
                if not self_p.is_relative_to(target_repo.resolve()):
                    probed_outside.append(self_p)
                return orig_is_file(self_p)

            with patch.object(Path, "is_file", _track_is_file):
                changed_sub = sc.collect_files(target_repo, changed_only=True, explicit_files=None)
            self.assertEqual(changed_sub, [(target_repo / "inside.md").resolve()])
            self.assertEqual(probed_outside, [])

            res_staged = sc.check_hygiene([target_repo / "inside.md"], target_repo)
            self.assertEqual(res_staged.status, "PASS", res_staged.details)

            # Committed HEAD (--base) collect_files + blob scan scoped to probe/[id] MUST stay strictly inside probe/[id]!
            subprocess.run(["/usr/bin/git", "-C", str(top), "commit", "-q", "-m", "add probe files"], check=True)
            with patch.object(Path, "is_file", _track_is_file):
                base_sub = sc.collect_files(target_repo, changed_only=False, explicit_files=None, base_rev="HEAD~1")
            self.assertEqual(base_sub, [(target_repo / "inside.md").resolve()])
            self.assertEqual(probed_outside, [])

            res_head = sc.check_hygiene([target_repo / "inside.md"], target_repo, base_rev="HEAD~1")
            self.assertEqual(res_head.status, "PASS", res_head.details)

            # And an actual secret INSIDE probe/[id] MUST still be caught!
            (target_repo / "inside.md").write_text(f"INSIDE_LEAK={fake_ghp}\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(top), "add", "probe/[id]/inside.md"], check=True)
            (target_repo / "inside.md").write_text("clean again\n", encoding="utf-8")
            res_inside = sc.check_hygiene([target_repo / "inside.md"], target_repo)
            self.assertEqual(res_inside.status, "FAIL", res_inside.details)
            self.assertRegex(res_inside.details, r"(?m)^inside\.md \(staged\):")

            # Read-only invariant: executing static_check.py MUST disable bytecode writes before importing local helpers!
            from importlib.machinery import SourceFileLoader
            import runpy
            writes: list[str] = []
            orig_get = SourceFileLoader.get_data

            def _miss_pyc(self_l, path):
                if path.endswith(".pyc") and "_hygiene_patterns" in path:
                    raise FileNotFoundError(path)
                return orig_get(self_l, path)

            def _record_write(self_l, path, data, **kw):
                writes.append(str(path))

            prev_dwb = sys.dont_write_bytecode
            saved_hp = sys.modules.pop("_hygiene_patterns", None)
            try:
                sys.dont_write_bytecode = False
                with patch.object(SourceFileLoader, "get_data", _miss_pyc), \
                     patch.object(SourceFileLoader, "set_data", _record_write):
                    runpy.run_path(str(Path(sc.__file__).resolve()), run_name="audit_static_readonly_import")
            finally:
                sys.dont_write_bytecode = prev_dwb
                if saved_hp is not None:
                    sys.modules["_hygiene_patterns"] = saved_hp
            self.assertEqual(writes, [])


if __name__ == "__main__":
    unittest.main()
