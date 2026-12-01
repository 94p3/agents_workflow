"""Unit tests for check_agents_hub.py (AGENTS.md byte budget, SKILL.md frontmatter, symlinks, literal refs)."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_agents_hub as hub


def _make_valid_hub(root: Path, agents_text: str = "# Rules\nSee ~/.agents/workflow/WORKFLOW.md\n") -> None:
    (root / "AGENTS.md").write_text(agents_text, encoding="utf-8")
    (root / "workflow").mkdir()
    (root / "workflow" / "WORKFLOW.md").write_text("# Workflow\nSee ~/.agents/skills/demo/SKILL.md\n", encoding="utf-8")
    skill_dir = root / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill description.\n---\n# Demo\n",
        encoding="utf-8",
    )
    (root / "hooks").mkdir()


class CheckAgentsHubTests(unittest.TestCase):
    def test_valid_hub_passes_and_counts_utf8_bytes_not_characters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 600 Cyrillic chars == 1200 UTF-8 bytes (> 1000 max_bytes, even though len(str) == 600!).
            _make_valid_hub(root, "Я" * 600)
            total, warnings, errors = hub.check_hub(root, warn_bytes=800, max_bytes=1000)
            self.assertEqual(total, 1200)
            self.assertEqual(warnings, [])
            self.assertEqual(len(errors), 1)
            self.assertIn("1200 bytes", errors[0])
            self.assertEqual(hub.main(["--repo", str(root), "--warn-bytes", "800", "--max-bytes", "1000"]), 1)

            # Exact boundaries: == warn_bytes (PASS, no warn), == max_bytes (WARN, exit 0), max_bytes + 1 (FAIL, exit 1).
            _make_valid_hub(root / "b1" if (root / "b1").mkdir() is None else root, "a" * 100)
            b1 = root / "b1"
            total_eq_w, w_eq_w, e_eq_w = hub.check_hub(b1, warn_bytes=100, max_bytes=120)
            self.assertEqual((total_eq_w, w_eq_w, e_eq_w), (100, [], []))
            total_eq_m, w_eq_m, e_eq_m = hub.check_hub(b1, warn_bytes=80, max_bytes=100)
            self.assertEqual(total_eq_m, 100)
            self.assertEqual(len(w_eq_m), 1)
            self.assertEqual(e_eq_m, [])
            self.assertEqual(hub.main(["--repo", str(b1), "--warn-bytes", "80", "--max-bytes", "100"]), 0)

            for bad_cli in (
                ["--repo", str(b1), "--warn-bytes", "0", "--max-bytes", "100"],
                ["--repo", str(b1), "--warn-bytes", "100", "--max-bytes", "0"],
                ["--repo", str(b1), "--warn-bytes", "101", "--max-bytes", "100"],
            ):
                with self.assertRaises(SystemExit):
                    hub.main(bad_cli)

    def test_expanded_at_include_counts_recursively_enforces_repo_containment_and_detects_cycles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "hub"
            repo.mkdir()
            outside = root / "outside.md"
            outside.write_text("z" * 600, encoding="utf-8")

            # Nested AGENTS.md -> a.md -> b.md MUST count transitively!
            (repo / "b.md").write_text("x" * 500, encoding="utf-8")
            (repo / "a.md").write_text("@[b](b.md)\n", encoding="utf-8")
            _make_valid_hub(repo, "# Rules\n@[a](a.md)\n")
            total, _, errors = hub.check_hub(repo, warn_bytes=300, max_bytes=400)
            self.assertGreater(total, 500)
            self.assertTrue(any("hard limit" in e for e in errors))

            # ~/.agents/... include inside temp repo MUST resolve inside --repo (NOT host $HOME/.agents)!
            (repo / "AGENTS.md").write_text("# Rules\n@[missing](~/.agents/nonexistent_local.md)\n", encoding="utf-8")
            _, _, inc_errors = hub.check_hub(repo, warn_bytes=1000, max_bytes=2000)
            self.assertTrue(any("broken @[...] include" in e for e in inc_errors))

            # R10-B1: Broken/escaped/cyclic @[...] targets containing query secrets OR ~/.agents/ path markers
            # MUST report file:line without echoing the untrusted target string or leaking it via pass-2 literal ref scan!
            secret_qs = "super_secret_token_998877"
            secret_seg = "DEMO_MARKER_SECRET_7766"
            (repo / "AGENTS.md").write_text(
                f"# Rules\n@[guide](https://example.invalid/doc?access_token={secret_qs})\n"
                f"@[esc](../outside.md?access_token={secret_qs})\n"
                f"@[local](~/.agents/workflow/{secret_seg}.md)\n",
                encoding="utf-8",
            )
            _, _, leak_errors = hub.check_hub(repo, warn_bytes=1000, max_bytes=2000)
            self.assertEqual(len(leak_errors), 3, leak_errors)
            self.assertTrue(any("AGENTS.md:2:" in e for e in leak_errors), leak_errors)
            self.assertTrue(any("AGENTS.md:3:" in e for e in leak_errors), leak_errors)
            self.assertTrue(any("AGENTS.md:4:" in e for e in leak_errors), leak_errors)
            joined_leaks = "\n".join(leak_errors)
            self.assertNotIn(secret_qs, joined_leaks)
            self.assertNotIn(secret_seg, joined_leaks)

            # Broken/escaped @[...](...) inside workflow/*.md and skills/*/SKILL.md (not included from AGENTS.md)
            # MUST also be caught without echoing untrusted target strings, and Unicode/Markdown literal refs MUST be caught!
            (repo / "AGENTS.md").write_text("# Clean root\n", encoding="utf-8")
            (repo / "workflow" / "WORKFLOW.md").write_text(
                f"# Workflow\n@[guide](~/.agents/workflow/{secret_seg}.md)\n"
                f"@[esc](../../outside.md?access_token={secret_qs})\n"
                "See `~/.agents/workflow/Черновик.md`, **~/.agents/workflow/missing_bold.md**, "
                "and [doc](<~/.agents/workflow/missing_angle.md>).\n",
                encoding="utf-8",
            )
            (repo / "skills" / "demo" / "SKILL.md").write_text(
                f"---\nname: demo\ndescription: Demo.\n---\n@[s](~/.agents/skills/{secret_seg}.md)\n",
                encoding="utf-8",
            )
            _, _, doc_errors = hub.check_hub(repo, warn_bytes=1000, max_bytes=2000)
            joined_docs = "\n".join(doc_errors)
            self.assertTrue(any("workflow/WORKFLOW.md:2: broken @[...] include target" in e for e in doc_errors), doc_errors)
            self.assertTrue(any("workflow/WORKFLOW.md:3: @[...] include escapes --repo or is invalid" in e for e in doc_errors), doc_errors)
            self.assertTrue(any("skills/demo/SKILL.md:5: broken @[...] include target" in e for e in doc_errors), doc_errors)
            self.assertTrue(any("workflow/Черновик.md" in e for e in doc_errors), doc_errors)
            self.assertTrue(any("workflow/missing_bold.md" in e for e in doc_errors), doc_errors)
            self.assertTrue(any("workflow/missing_angle.md" in e for e in doc_errors), doc_errors)
            self.assertNotIn(secret_qs, joined_docs)
            self.assertNotIn(secret_seg, joined_docs)

            # Path escaping --repo MUST be rejected!
            (repo / "AGENTS.md").write_text("# Rules\n@[esc](../outside.md)\n", encoding="utf-8")
            _, _, esc_errors = hub.check_hub(repo, warn_bytes=1000, max_bytes=2000)
            self.assertTrue(any("escapes --repo" in e for e in esc_errors))

            # Include cycle a.md -> b.md -> a.md MUST be detected without hanging!
            (repo / "b.md").write_text("@[a](a.md)\n", encoding="utf-8")
            (repo / "AGENTS.md").write_text("# Rules\n@[a](a.md)\n", encoding="utf-8")
            _, _, cyc_errors = hub.check_hub(repo, warn_bytes=1000, max_bytes=2000)
            self.assertTrue(any("cycle" in e for e in cyc_errors))

    def test_skill_frontmatter_validation_catches_mismatch_missing_null_and_malformed_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_hub(root)
            bad_name = root / "skills" / "alpha"
            bad_name.mkdir()
            secret_name = "ghp_" + "AbCdEf123456" * 3
            (bad_name / "SKILL.md").write_text(f"---\nname: {secret_name}\ndescription: ok\n---\n", encoding="utf-8")
            empty_desc = root / "skills" / "beta"
            empty_desc.mkdir()
            (empty_desc / "SKILL.md").write_text("---\nname: beta\ndescription: null\n---\n", encoding="utf-8")
            bad_yaml = root / "skills" / "eps"
            bad_yaml.mkdir()
            secret_alias = "MIIEvQIBADANBgkqhkiG9w0BAQEF"
            (bad_yaml / "SKILL.md").write_text(f"---\nname: eps\ndescription: *{secret_alias}\n  bad: [\n---\n", encoding="utf-8")
            dup_yaml = root / "skills" / "zeta"
            dup_yaml.mkdir()
            (dup_yaml / "SKILL.md").write_text(f"---\n{secret_alias}: 1\n{secret_alias}: 2\nname: zeta\ndescription: ok\n---\n", encoding="utf-8")
            no_md = root / "skills" / "gamma"
            no_md.mkdir()
            # Multiline folded YAML description & comment lines MUST parse cleanly; helper '_' dirs ignored.
            multi = root / "skills" / "delta"
            multi.mkdir()
            (multi / "SKILL.md").write_text(
                "---\n# comment\nname: delta\ndescription: >-\n  First line\n  second line.\n---\n",
                encoding="utf-8",
            )
            (root / "skills" / "__pycache__").mkdir()

            errors = hub.check_skills_frontmatter(root)
            self.assertEqual(len(errors), 5, errors)
            self.assertTrue(any("alpha" in e and "does not match" in e for e in errors))
            self.assertTrue(any("beta" in e and "description" in e for e in errors))
            self.assertTrue(any("eps" in e and "YAML syntax error at line" in e for e in errors))
            self.assertTrue(any("zeta" in e and "duplicate YAML key" in e for e in errors))
            self.assertTrue(any("gamma" in e and "missing SKILL.md" in e for e in errors))
            # Untrusted frontmatter values, alias names, duplicate keys, !!int/!!bool/!!timestamp tags, and cyclic anchors
            # MUST NEVER leak values or crash with KeyError/IndexError/AttributeError/RecursionError!
            joined_errs = "\n".join(errors)
            self.assertNotIn(secret_name, joined_errs)
            self.assertNotIn(secret_alias, joined_errs)

            for sname, fm_body in (
                ("tag_int", f"name: tag_int\ndescription: !!int {secret_alias}"),
                ("tag_bool", f"name: tag_bool\ndescription: !!bool {secret_alias}"),
                ("tag_empty_int", "name: tag_empty_int\ndescription: !!int ''"),
                ("tag_ts", f"name: tag_ts\ndescription: !!timestamp {secret_alias}"),
                ("cyc_anchor", "a: &a\n  self: *a\nname: cyc_anchor\ndescription: ok"),
            ):
                sdir = root / "skills" / sname
                sdir.mkdir()
                (sdir / "SKILL.md").write_text(f"---\n{fm_body}\n---\n", encoding="utf-8")
            tag_errs = hub.check_skills_frontmatter(root)
            self.assertNotIn(secret_alias, "\n".join(tag_errs))
            self.assertTrue(any("tag_int" in e and "YAML parse error" in e for e in tag_errs), tag_errs)
            self.assertTrue(any("tag_bool" in e and "YAML parse error" in e for e in tag_errs), tag_errs)
            self.assertFalse(any("cyc_anchor" in e for e in tag_errs), tag_errs)

            # Missing PyYAML MUST fail closed (no divergent stdlib fallback)!
            from unittest.mock import patch
            with patch.object(hub, "yaml", None):
                no_yaml_errs = hub.check_skills_frontmatter(root)
            self.assertTrue(any("PyYAML not available" in e for e in no_yaml_errs), no_yaml_errs)

    def test_symlink_containment_and_unreadable_skills_dir_fail_closed(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside_agents = base / "outside_agents.md"
            outside_agents.write_text("# Small external file\n", encoding="utf-8")
            outside_skill = base / "outside_skill.md"
            outside_skill.write_text("---\nname: demo\ndescription: External.\n---\n", encoding="utf-8")
            outside_wf = base / "outside_wf.md"
            outside_wf.write_text("# External workflow\n", encoding="utf-8")

            repo = base / "hub"
            repo.mkdir()
            _make_valid_hub(repo)
            (repo / "AGENTS.md").unlink()
            (repo / "AGENTS.md").symlink_to(outside_agents)
            (repo / "skills" / "demo" / "SKILL.md").unlink()
            (repo / "skills" / "demo" / "SKILL.md").symlink_to(outside_skill)
            (repo / "workflow" / "ext.md").symlink_to(outside_wf)

            _, _, errors = hub.check_hub(repo)
            self.assertTrue(any("AGENTS.md" in e and "outside --repo" in e for e in errors), errors)
            self.assertTrue(any("skills/demo/SKILL.md" in e and "outside --repo" in e for e in errors), errors)
            self.assertTrue(any("workflow/ext.md" in e and "outside --repo" in e for e in errors), errors)

            # Live symlink hooks/ -> outside_dir MUST be rejected before os.walk (never enumerate external dir)!
            outside_hooks = base / "outside_hooks"
            outside_hooks.mkdir()
            (outside_hooks / "secret_file.py").write_text("x = 1\n", encoding="utf-8")
            repo_h = base / "hub_hooks_esc"
            repo_h.mkdir()
            _make_valid_hub(repo_h)
            (repo_h / "hooks").rmdir()
            (repo_h / "hooks").symlink_to(outside_hooks)
            hook_sym_errs = hub.check_dangling_symlinks(repo_h)
            self.assertTrue(any("hooks" in e and "outside --repo" in e for e in hook_sym_errs), hook_sym_errs)
            _, _, hub_h_errs = hub.check_hub(repo_h)
            self.assertTrue(any("hooks" in e and "outside --repo" in e for e in hub_h_errs), hub_h_errs)

            # Unreadable skills/ dir MUST report error cleanly instead of crashing with unhandled PermissionError!
            repo2 = base / "hub2"
            repo2.mkdir()
            _make_valid_hub(repo2)
            os.chmod(repo2 / "skills", 0o000)
            try:
                fm_errs = hub.check_skills_frontmatter(repo2)
                self.assertTrue(any("skills/: unreadable" in e for e in fm_errs), fm_errs)
            finally:
                os.chmod(repo2 / "skills", 0o700)

    def test_dangling_symlink_unreadable_dir_and_literal_refs_including_skill_md(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_hub(
                root,
                "# Rules\n"
                "Valid: ~/.agents/workflow/WORKFLOW.md\n"
                "Dynamic skipped: ~/.agents/skills/*/SKILL.md, ~/.agents/scripts/{a,b}.py, ~/.agents/<path>, "
                "~/.agents/skills/$SKILL/SKILL.md, ~/.agents/scripts/foo?.py, ~/.agents/..., ~/.agents/some_placeholder/...\n"
                "Broken: ~/.agents/scripts/does_not_exist.py\n",
            )
            # Broken literal ref inside SKILL.md AND nested skills/<name>/extra.md MUST both be caught!
            (root / "skills" / "demo" / "SKILL.md").write_text(
                "---\nname: demo\ndescription: Demo.\n---\nSee ~/.agents/scripts/missing_from_skill.py\n",
                encoding="utf-8",
            )
            (root / "skills" / "demo" / "reviewer.md").write_text(
                "See ~/.agents/scripts/missing_from_nested.py\n",
                encoding="utf-8",
            )
            (root / "hooks" / "broken_link").symlink_to(root / "nope.py")
            _, _, errors = hub.check_hub(root)
            self.assertEqual(len(errors), 4, errors)
            self.assertTrue(any("dangling symlink" in e and "broken_link" in e for e in errors))
            self.assertTrue(any("does_not_exist.py" in e for e in errors))
            self.assertTrue(any("missing_from_skill.py" in e for e in errors))
            self.assertTrue(any("missing_from_nested.py" in e for e in errors))
            self.assertFalse(any("some_placeholder" in e for e in errors))

            # Top-level dangling hooks symlink & unreadable subdir MUST fail closed!
            (root / "hooks" / "broken_link").unlink()
            (root / "hooks").rmdir()
            (root / "hooks").symlink_to(root / "no_such_hooks_dir")
            unr = root / "skills" / "demo" / "locked"
            unr.mkdir()
            os.chmod(unr, 0o000)
            try:
                sym_errors = hub.check_dangling_symlinks(root)
                self.assertTrue(any("dangling symlink: hooks" in e for e in sym_errors), sym_errors)
                self.assertTrue(any("unreadable path" in e for e in sym_errors), sym_errors)
            finally:
                os.chmod(unr, 0o700)


if __name__ == "__main__":
    unittest.main()
