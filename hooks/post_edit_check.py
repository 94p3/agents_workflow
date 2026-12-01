"""Check syntax without executing edited files or project-local programs."""

import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import tokenize
import warnings


def _reset_sigchld():
    if hasattr(signal, "SIGCHLD"):
        try:
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        except (ValueError, OSError):
            pass


def reject_json_constant(name):
    raise ValueError(f"Non-standard JSON constant: {name}")


def edited_files(event, root):
    arguments = event.get("tool_input", {})
    raw_paths = []
    if isinstance(arguments, str):
        parsed = None
        try:
            loaded = json.loads(arguments)
            if isinstance(loaded, dict):
                parsed = loaded
        except ValueError:
            parsed = None
        if parsed is not None:
            arguments = parsed
        else:
            raw_paths.extend(
                m.rstrip("\r") for m in re.findall(r"^\*\*\* (?:Add File|Update File|Move to): (.+)$", arguments, re.MULTILINE)
            )
            arguments = {}
    if isinstance(arguments, dict):
        for key in ("file_path", "path"):
            val = arguments.get(key)
            if isinstance(val, str):
                raw_paths.append(val.rstrip("\r"))
        for key in ("command", "patch", "input"):
            patch = arguments.get(key, "")
            if isinstance(patch, str):
                raw_paths.extend(
                    m.rstrip("\r") for m in re.findall(r"^\*\*\* (?:Add File|Update File|Move to): (.+)$", patch, re.MULTILINE)
                )
    paths = []
    for raw in raw_paths:
        path = (root / raw).resolve()
        if path.is_relative_to(root) and path.is_file() and path not in paths:
            paths.append(path)
    return paths


def checks(event):
    root = Path(event["cwd"]).resolve()
    paths = [path for path in edited_files(event, root) if path.suffix in {".py", ".json", ".sh"}]
    problems = []
    for path in paths[:32]:
        label = str(path.relative_to(root))
        try:
            if path.stat().st_size > 1_000_000:
                problems.append(f"{label}: automatic syntax check skipped (file over 1 MB)")
                continue
            if path.suffix == ".py":
                with tokenize.open(path) as stream, warnings.catch_warnings(record=True) as caught:
                    compile(stream.read(), label, "exec", dont_inherit=True)
                problems.extend(f"{label}:{warning.lineno}: {warning.message}" for warning in caught)
            elif path.suffix == ".json":
                json.loads(path.read_text(), parse_constant=reject_json_constant)
            elif path.suffix == ".sh":
                _reset_sigchld()
                result = subprocess.run(
                    ["/bin/bash", "-n", str(path)], capture_output=True, text=True, timeout=2,
                    env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                )
                if result.returncode:
                    problems.append(result.stderr.splitlines()[0] if result.stderr else f"{label}: bash syntax check failed")
        except (OSError, SyntaxError, ValueError, UnicodeError) as error:
            problems.append(f"{label}: {error}")
        except subprocess.TimeoutExpired:
            problems.append(f"{label}: syntax check timed out")
    if len(paths) > 32:
        problems.append("Only the first 32 edited files received automatic checks; run the project checks.")
    return problems


def main():
    try:
        problems = checks(json.load(sys.stdin))
    except (KeyError, OSError, ValueError, RecursionError) as error:
        problems = [f"Automatic edit check unavailable ({type(error).__name__}); run project checks."]
    if problems:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext":
              "Edited-file checks (files were not modified):\n" + "\n".join(problems)[:2500]}}, ensure_ascii=False))


if __name__ == "__main__":
    main()
