"""Exercise the hook's diagnostics and boundaries using real temporary files."""

import json
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


HOOK = Path(__file__).with_name("post_edit_check.py")


class HookTests(unittest.TestCase):
    def run_hook(self, root, patch):
        result = subprocess.run(
            ["python3", str(HOOK)], input=json.dumps({"cwd": str(root), "tool_name": "apply_patch",
                "tool_input": {"command": patch}}), text=True, capture_output=True, check=True,
        )
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"] if result.stdout else ""

    def test_valid_python_is_silent_and_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "ok.py"
            text = "value = 1\n"
            path.write_text(text)
            self.assertEqual(self.run_hook(root, "*** Add File: ok.py"), "")
            self.assertEqual(path.read_text(), text)

    def test_invalid_python_and_json_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bad.py").write_text("def invalid(:\n")
            (root / "bad.json").write_text('{"a":')
            output = self.run_hook(root, "*** Update File: bad.py\n*** Add File: bad.json")
            self.assertIn("bad.py", output)
            self.assertIn("bad.json", output)

    def test_non_code_files_do_not_consume_syntax_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            edited = []
            for n in range(32):
                doc = root / f"doc-{n}.md"
                doc.write_text("# Documentation")
                edited.append(f"*** Update File: {doc.name}")
            (root / "bad.py").write_text("def invalid(:\n")
            edited.append("*** Update File: bad.py")
            output = self.run_hook(root, "\n".join(edited))
            self.assertIn("bad.py", output)
            self.assertNotIn("Only the first", output)

    def test_outside_and_symlink_targets_are_not_read(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "repo"
            root.mkdir()
            outside = base / "private.py"
            outside.write_text("def invalid(:\n")
            (root / "link.py").symlink_to(outside)
            self.assertEqual(self.run_hook(root, "*** Update File: ../private.py\n*** Update File: link.py"), "")

    def test_python_context_error_is_reported_without_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "invalid.py").write_text("return 1\n")
            self.assertIn("invalid.py", self.run_hook(root, "*** Update File: invalid.py"))

    def test_nonstandard_json_constants_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "invalid.json").write_text('{"value": NaN}')
            self.assertIn("invalid.json", self.run_hook(root, "*** Update File: invalid.json"))

    def test_project_local_linter_is_not_executed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            linter = root / ".venv/bin/ruff"
            linter.parent.mkdir(parents=True)
            marker = root / "executed"
            linter.write_text(f"#!/bin/bash\ntouch '{marker}'\n")
            linter.chmod(0o755)
            (root / "ok.py").write_text("value = 1\n")
            self.assertEqual(self.run_hook(root, "*** Update File: ok.py"), "")
            self.assertFalse(marker.exists())

    def test_read_error_does_not_erase_another_files_diagnostic(self):
        spec = importlib.util.spec_from_file_location("edit_check", HOOK)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bad.py").write_text("def invalid(:\n")
            (root / "unreadable.py").write_text("value = 1\n")
            real_open = module.tokenize.open
            def open_file(path):
                if path.name == "unreadable.py":
                    raise PermissionError("Cannot read file")
                return real_open(path)
            event = {"cwd": str(root), "tool_input": {"command": "*** Update File: bad.py\n*** Update File: unreadable.py"}}
            with patch.object(module.tokenize, "open", side_effect=open_file):
                problems = module.checks(event)
            self.assertTrue(any("bad.py" in item for item in problems))
            self.assertTrue(any("unreadable.py" in item for item in problems))

    def test_shell_is_parsed_without_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "executed"
            (root / "script.sh").write_text(f"#!/bin/bash\ntouch '{marker}'\n")
            self.assertEqual(self.run_hook(root, "*** Update File: script.sh"), "")
            self.assertFalse(marker.exists())

    def test_string_tool_input_and_crlf_patch_paths_are_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bad.py").write_text("def broken(:\n")
            res = subprocess.run(
                ["python3", str(HOOK)],
                input=json.dumps({
                    "cwd": str(root),
                    "tool_name": "apply_patch",
                    "tool_input": "*** Update File: bad.py\r\n@@\r\n",
                }),
                text=True, capture_output=True, check=True,
            )
            self.assertEqual(res.stderr, "")
            out = json.loads(res.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("bad.py", out)


if __name__ == "__main__":
    unittest.main()
