#!/usr/bin/python3
"""Generate and validate .quality-harness.json for an existing or new Git repository."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile

_HARNESS_DIR = str(Path(__file__).resolve().parent)
if _HARNESS_DIR not in sys.path:
    sys.path.insert(0, _HARNESS_DIR)

from qh.constants import NotVerified, sha  # noqa: E402
from qh.git_state import _reset_sigchld, parse_manifest, repository  # noqa: E402

STATIC_CHECK_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/static_check.py"
TOOLS_PYTHON = Path.home() / ".local/share/agent-tools/venv/bin/python"


def _git_root(path: Path) -> Path:
    try:
        return repository(path)
    except NotVerified:
        raise SystemExit(f"Target is not inside a Git repository: {path}") from None


def _find_project_python(repo: Path) -> Path | None:
    candidates = [
        repo / ".venv/bin/python",
        repo / ".venv/bin/python3",
        repo / "venv/bin/python",
        repo / ".cache/runtime/bin/python",
    ]
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def _has_python_tests(repo: Path) -> bool:
    tests_dir = repo / "tests"
    if tests_dir.is_dir() and any(tests_dir.rglob("test_*.py")):
        return True
    return any(repo.glob("test_*.py"))


def detect_checks(repo: Path) -> tuple[list[dict], list[str]]:
    """Detect real runnable automated checks and manual verification requirements for a Git repository."""
    repo = repo.resolve()
    checks: list[dict] = []
    manual: list[str] = []

    check_all = repo / "scripts/check_all.sh"
    if check_all.is_file():
        checks.append({
            "id": "check-all",
            "argv": ["/usr/bin/bash", "scripts/check_all.sh"],
            "timeout": 600,
        })
    elif (repo / "tests/Makefile").is_file() and (make_bin := shutil.which("make")):
        makefile_text = (repo / "tests/Makefile").read_text(encoding="utf-8", errors="ignore")
        has_test_target = bool(re.search(r"^\s*test\s*:(?!=)", makefile_text, re.MULTILINE))
        if has_test_target:
            checks.append({
                "id": "host-tests",
                "argv": [str(Path(make_bin).resolve()), "-C", "tests", "test"],
                "timeout": 240,
            })
        else:
            checks.append({
                "id": "host-build",
                "argv": [str(Path(make_bin).resolve()), "-C", "tests"],
                "timeout": 240,
            })
            manual.append("repo-tests")
    elif _has_python_tests(repo):
        proj_py = _find_project_python(repo)
        if proj_py is not None and (proj_py.parent / "pytest").is_file():
            checks.append({
                "id": "pytest",
                "argv": [str(proj_py.absolute()), "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                "timeout": 300,
            })
        elif TOOLS_PYTHON.is_file() and (TOOLS_PYTHON.parent / "pytest").is_file():
            checks.append({
                "id": "pytest",
                "argv": [str(TOOLS_PYTHON.absolute()), "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                "timeout": 300,
            })
        else:
            manual.append("repo-tests")

    if not checks and "repo-verification" not in manual:
        manual.append("repo-verification")

    if STATIC_CHECK_SCRIPT.is_file():
        py_bin = TOOLS_PYTHON if TOOLS_PYTHON.is_file() else Path("/usr/bin/python3")
        checks.append({
            "id": "static-check",
            "argv": [str(py_bin.absolute()), str(STATIC_CHECK_SCRIPT.resolve()), "--repo", ".", "--skip-mypy", "--strict-partial"],
            "timeout": 120,
        })

    return checks, manual


def _validate_manifest_bytes(manifest_bytes: bytes) -> str:
    """Validate serialized manifest bytes via canonical qh.git_state.parse_manifest and format describe output."""
    try:
        checks, manual = parse_manifest(manifest_bytes)
    except (NotVerified, ValueError, KeyError, TypeError) as error:
        raise SystemExit(f"Generated manifest failed canonical harness validation: {error}") from None
    lines = [f"SHA-256 {sha(manifest_bytes)}"]
    for check in checks:
        lines.append(f"{check['id']} {shlex.join(check['argv'])}")
    for criterion in manual:
        lines.append(f"Ручная приёмка {criterion}")
    return "\n".join(lines)


def build_manifest(repo: Path, task_label: str = "T2 baseline v1") -> dict:
    checks, manual = detect_checks(repo)
    return {
        "task": task_label,
        "checks": checks,
        "manual": manual,
    }


def _write_temp(parent: Path, name: str, data: bytes) -> Path:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{name}.", dir=parent, mode="wb", delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        result = tmp_path
        tmp_path = None
        return result
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def init_repo(repo: Path, *, force: bool = False, task_label: str = "T2 baseline v1") -> tuple[Path, bool, str]:
    _reset_sigchld()
    target = repo.expanduser().resolve()
    if not target.is_dir():
        raise SystemExit(f"Repository directory does not exist: {target}")
    git_root = _git_root(target)
    manifest_path = git_root / ".quality-harness.json"
    if manifest_path.exists() and not force:
        return manifest_path, False, "already-exists"

    manifest = build_manifest(git_root, task_label=task_label)
    new_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    describe_info = _validate_manifest_bytes(new_bytes)

    if not force:
        # Atomic creation via hardlink: fails with FileExistsError if another process raced us.
        tmp_path = _write_temp(git_root, manifest_path.name, new_bytes)
        try:
            try:
                os.link(tmp_path, manifest_path)
            except FileExistsError:
                return manifest_path, False, "already-exists"
        finally:
            tmp_path.unlink(missing_ok=True)
    else:
        tmp_path = _write_temp(git_root, manifest_path.name, new_bytes)
        try:
            os.replace(tmp_path, manifest_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    return manifest_path, True, describe_info


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", type=Path, default=Path("."), help="Target Git repository path.")
    parser.add_argument("--task", default="T2 baseline v1", help="Initial task label in .quality-harness.json.")
    parser.add_argument("--force", action="store_true", help="Overwrite an existing .quality-harness.json.")
    args = parser.parse_args(argv)

    path, created, info = init_repo(args.repo, force=args.force, task_label=args.task)
    if created:
        print(f"Created {path}:\n{info}")
    else:
        print(f"Kept existing {path} (use --force to regenerate).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
