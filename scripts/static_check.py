#!/usr/bin/python3 -B
"""Mandatory deterministic static-analysis / SAST pre-review layer (zero repo code execution)."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterable
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib

sys.dont_write_bytecode = True

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
from _hygiene_patterns import (  # noqa: E402
    parse_yaml_strict_safe,
    redact_secrets,
    sanitize_git_diff_check_output,
    scan_git_diff_blobs,
    scan_hygiene_file,
    scan_staged_hygiene,
)

SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", ".cache", "node_modules", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".hypothesis", "build", "dist", ".tox",
})
SHELL_EXTS = frozenset({".sh", ".bash"})
C_EXTS = frozenset({".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx"})
MODULARITY_EXTS = frozenset({".py", ".js", ".ts", ".rs", ".go"}) | SHELL_EXTS | C_EXTS
DEFAULT_MAX_FILE_LINES = 900
DEFAULT_MAX_FUNC_LINES = 180
CONFLICT_RE = re.compile(rb"^(?:<{7} |={7}$|>{7} )", re.MULTILINE)
SECRET_KEY_RE = re.compile(
    rb"-----BEGIN (?:(?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----"
)


@dataclass
class CheckResult:
    tool: str
    status: str  # PASS | FAIL | WARN | SKIP
    files_checked: int
    summary: str
    details: str = ""


def find_trusted_tool(name: str, repo: Path) -> str | None:
    """Locate a trusted host binary outside the target repository (never execute repo-controlled binaries)."""
    home = Path.home()
    repo_resolved = repo.resolve()
    candidates = [
        home / ".local/bin" / name,
        home / ".local/share/agent-tools/venv/bin" / name,
    ]
    which = shutil.which(name)
    if which:
        candidates.append(Path(which))
    for path in candidates:
        if not (path.is_file() and os.access(path, os.X_OK)):
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(repo_resolved):
            continue
        return str(path.absolute())
    return None


def _reset_sigchld() -> None:
    """Restore SIGCHLD to SIG_DFL so inherited SIG_IGN never causes waitpid ECHILD -> rc=0."""
    if hasattr(signal, "SIGCHLD"):
        try:
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        except (ValueError, OSError):
            pass


def _clean_git_env() -> dict[str, str]:
    """Strip inherited GIT_* and LC_ALL/LANGUAGE overrides so -C <repo> and English C messages stay deterministic."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if "LC_ALL" in env:
        env.setdefault("LC_CTYPE", env["LC_ALL"])
        env.pop("LC_ALL", None)
    env.pop("LANGUAGE", None)
    env["LC_MESSAGES"] = "C"
    return env


def _is_inside_git_tree(repo: Path) -> bool:
    cur = repo.resolve()
    return any((parent / ".git").exists() for parent in (cur, *cur.parents))


def git_toplevel(repo: Path) -> Path | None:
    _reset_sigchld()
    try:
        res = subprocess.run(
            ["/usr/bin/git", "-C", str(repo), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10, check=False, env=_clean_git_env(),
        )
        if res.returncode == 0 and res.stdout.strip():
            return Path(res.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def collect_files(
    repo: Path,
    changed_only: bool,
    explicit_files: list[Path] | None,
    base_rev: str | None = None,
) -> list[Path]:
    """Return sorted existing regular files (non-symlink) inside repo."""
    repo = repo.resolve()
    if explicit_files is not None:
        if not explicit_files:
            raise SystemExit("--files requires at least one file path.")
        found = []
        for item in explicit_files:
            candidate = item if item.is_absolute() else (repo / item)
            if candidate.is_symlink():
                raise SystemExit(f"Refusing symlink target in --files: {item}")
            if not candidate.is_file():
                raise SystemExit(f"Explicit --files target not found: {item}")
            resolved = candidate.resolve()
            if not resolved.is_relative_to(repo):
                raise SystemExit(f"Explicit --files target escapes --repo ({repo}): {item}")
            found.append(resolved)
        return sorted(set(found))

    if changed_only or base_rev is not None:
        toplevel = git_toplevel(repo)
        if toplevel is None:
            raise SystemExit(f"--changed/--base requires a Git repository, but {repo} is not inside a Git work tree.")
        top_resolved = toplevel.resolve()
        files: list[Path] = []

        clean_env = _clean_git_env()
        if base_rev is not None:
            if not base_rev or base_rev.startswith("-"):
                raise SystemExit(f"Invalid --base revision '{base_rev}': revisions must not start with '-'.")
            ver_res = subprocess.run(
                ["/usr/bin/git", "-C", str(top_resolved), "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base_rev}^{{commit}}"],
                capture_output=True, timeout=10, check=False, env=clean_env,
            )
            if ver_res.returncode != 0:
                raise SystemExit(f"Invalid --base revision '{base_rev}' in {top_resolved}.")
            diff_res = subprocess.run(
                [
                    "/usr/bin/git", "--literal-pathspecs", "-C", str(top_resolved),
                    "diff", "--name-only", "-z", "--end-of-options", f"{base_rev}...HEAD", "--", str(repo),
                ],
                capture_output=True, timeout=15, check=False, env=clean_env,
            )
            if diff_res.returncode != 0:
                raise SystemExit(f"git diff {base_rev}...HEAD failed in {top_resolved} (exit {diff_res.returncode}).")
            for raw_rel in diff_res.stdout.split(b"\0"):
                if not raw_rel:
                    continue
                path = top_resolved / os.fsdecode(raw_rel)
                if not path.is_relative_to(repo):
                    continue
                if path.is_file() and not path.is_symlink():
                    try:
                        resolved = path.resolve()
                    except OSError:
                        continue
                    if resolved.is_relative_to(repo) and not (set(resolved.relative_to(repo).parts[:-1]) & SKIP_DIRS):
                        files.append(resolved)

        res = subprocess.run(
            [
                "/usr/bin/git", "--literal-pathspecs", "-C", str(top_resolved),
                "status", "--porcelain", "-z", "--untracked-files=all", "--", str(repo),
            ],
            capture_output=True, timeout=15, check=False, env=clean_env,
        )
        if res.returncode != 0:
            raise SystemExit(f"git status failed in {top_resolved} (exit {res.returncode}).")
        tokens = res.stdout.split(b"\0")
        i = 0
        while i < len(tokens):
            entry = tokens[i]
            i += 1
            if len(entry) < 4:
                continue
            status = entry[:2]
            rel = os.fsdecode(entry[3:])
            if status[0:1] in (b"R", b"C") or status[1:2] in (b"R", b"C"):
                i += 1
            path = top_resolved / rel
            if not path.is_relative_to(repo):
                continue
            if path.is_file() and not path.is_symlink():
                try:
                    resolved = path.resolve()
                except OSError:
                    continue
                if resolved.is_relative_to(repo) and not (set(resolved.relative_to(repo).parts[:-1]) & SKIP_DIRS):
                    files.append(resolved)
        return sorted(set(files))

    all_files: list[Path] = []

    def _on_walk_error(err: OSError) -> None:
        raise SystemExit(f"Failed to scan {err.filename or repo}: {err}")

    for root, dirs, names in os.walk(repo, onerror=_on_walk_error):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not (Path(root) / d).is_symlink()]
        for name in names:
            p = Path(root) / name
            if p.is_file() and not p.is_symlink():
                all_files.append(p)
    return sorted(all_files)


def is_shell_file(path: Path) -> bool:
    if path.suffix.lower() in SHELL_EXTS:
        return True
    if path.suffix:
        return False
    try:
        with path.open("rb") as f:
            head = f.read(128)
    except OSError:
        return False
    first = head.splitlines()[0] if head else b""
    return first.startswith(b"#!") and any(tok in first for tok in (b"/sh", b"/bash", b" bash", b" sh"))


def run_cmd(cmd: list[str], cwd: Path, timeout: int = 120, *, strip_env: Iterable[str] = ()) -> tuple[int, str]:
    _reset_sigchld()
    env = _clean_git_env()
    for key in strip_env:
        env.pop(key, None)
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd), capture_output=True, text=False, timeout=timeout, check=False, env=env,
        )
        # Decode raw bytes with replacement (avoiding text=True universal newlines that convert bare CR to LF).
        out_s = proc.stdout.decode("utf-8", errors="replace").strip()
        err_s = proc.stderr.decode("utf-8", errors="replace").strip()
        combined = "\n".join(part for part in (out_s, err_s) if part)
        return proc.returncode, combined
    except subprocess.TimeoutExpired:
        return 124, f"Timed out after {timeout}s"
    except OSError as error:
        return 127, str(error)


def trim_details(text: str, max_lines: int = 40) -> str:
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    return "\n".join(lines[:max_lines]) + f"\n... ({len(lines) - max_lines} more lines omitted)"


def check_python_ast(py_files: list[Path], repo: Path) -> CheckResult:
    if not py_files:
        return CheckResult("python-ast", "SKIP", 0, "no Python files")
    errors = []
    for path in py_files:
        try:
            ast.parse(path.read_bytes(), filename=str(path))
        except (SyntaxError, ValueError, OSError) as error:
            rel = path.relative_to(repo)
            errors.append(f"{rel}: {error}")
    if errors:
        return CheckResult("python-ast", "FAIL", len(py_files), f"{len(errors)} syntax error(s)", trim_details("\n".join(errors)))
    return CheckResult("python-ast", "PASS", len(py_files), f"{len(py_files)} file(s) parsed cleanly")


def _has_ruff_config(repo: Path) -> bool:
    if (repo / "ruff.toml").is_file() or (repo / ".ruff.toml").is_file():
        return True
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            return isinstance(data.get("tool"), dict) and "ruff" in data["tool"]
        except (OSError, ValueError):
            return False
    return False


def check_ruff(py_files: list[Path], repo: Path) -> CheckResult:
    if not py_files:
        return CheckResult("ruff", "SKIP", 0, "no Python files")
    ruff = find_trusted_tool("ruff", repo)
    if not ruff:
        return CheckResult("ruff", "SKIP", len(py_files), "ruff not installed")
    cmd = [ruff, "check", "--no-cache", "--no-fix", "--output-format", "concise"]
    if not _has_ruff_config(repo):
        cmd.extend(["--select", "E,F,W,B,UP", "--ignore", "E501"])
    cmd.extend(str(p.relative_to(repo)) for p in py_files)
    rc, out = run_cmd(cmd, repo)
    if rc == 0:
        return CheckResult("ruff", "PASS", len(py_files), f"{len(py_files)} file(s) clean")
    return CheckResult("ruff", "FAIL", len(py_files), "lint/bug findings", trim_details(out))


def _mypy_module_name(path: Path, repo: Path) -> str:
    """Compute mypy's effective module name (stopping upward ascent at non-identifier/hyphenated directories)."""
    rel = path.relative_to(repo)
    parts: list[str] = []
    if rel.stem != "__init__":
        parts.append(rel.stem)
    for parent_part in reversed(rel.parts[:-1]):
        if not parent_part.isidentifier():
            break
        parts.append(parent_part)
    parts.reverse()
    return ".".join(parts) or rel.stem


def _partition_mypy_batches(py_files: list[Path], repo: Path) -> list[list[Path]]:
    """Group Python files into minimal batches without colliding mypy module names (e.g. hyphenated skill dirs)."""
    batches: list[list[Path]] = []
    batch_names: list[set[str]] = []
    for path in py_files:
        mod = _mypy_module_name(path, repo)
        placed = False
        for batch, names in zip(batches, batch_names, strict=True):
            if mod not in names:
                batch.append(path)
                names.add(mod)
                placed = True
                break
        if not placed:
            batches.append([path])
            batch_names.append({mod})
    return batches


def check_mypy(py_files: list[Path], repo: Path) -> CheckResult:
    if not py_files:
        return CheckResult("mypy", "SKIP", 0, "no Python files")
    mypy = find_trusted_tool("mypy", repo)
    if not mypy:
        return CheckResult("mypy", "SKIP", len(py_files), "mypy not installed")
    # Pass --config-file /dev/null and temp --cache-dir so mypy never runs repo plugins or dirties repo worktree.
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="agent-mypy-cache-") as cache_dir:
        base_cmd = [
            mypy,
            "--config-file",
            os.devnull,
            "--cache-dir",
            cache_dir,
            "--ignore-missing-imports",
            "--no-error-summary",
            "--hide-error-context",
            "--explicit-package-bases",
            "--follow-imports=silent",
        ]
        for batch in _partition_mypy_batches(py_files, repo):
            cmd = [*base_cmd, *(str(p.relative_to(repo)) for p in batch)]
            rc, out = run_cmd(cmd, repo, timeout=180, strip_env=("MYPYPATH",))
            if rc != 0:
                failures.append(out or f"mypy exited with code {rc}")
    if not failures:
        return CheckResult("mypy", "PASS", len(py_files), f"{len(py_files)} file(s) type-checked")
    return CheckResult("mypy", "FAIL", len(py_files), "type findings", trim_details("\n".join(failures)))


def check_bandit(py_files: list[Path], repo: Path) -> CheckResult:
    prod_files = [
        p for p in py_files
        if not (
            p.name.startswith("test_")
            or p.name.endswith("_test.py")
            or "tests" in p.relative_to(repo).parts
        )
    ]
    if not prod_files:
        return CheckResult("bandit", "SKIP", 0, "no non-test Python files")
    bandit = find_trusted_tool("bandit", repo)
    if not bandit:
        return CheckResult("bandit", "SKIP", len(prod_files), "bandit not installed")
    cmd = [bandit, "-q", "-ll", "-ii", "--skip", "B404,B603,B110", *[str(p.relative_to(repo)) for p in prod_files]]
    rc, out = run_cmd(cmd, repo)
    if rc == 0:
        return CheckResult("bandit", "PASS", len(prod_files), f"{len(prod_files)} file(s) clean")
    return CheckResult("bandit", "FAIL", len(prod_files), "security findings", trim_details(out))


def check_shell(sh_files: list[Path], repo: Path) -> list[CheckResult]:
    results: list[CheckResult] = []
    if not sh_files:
        return [CheckResult("shellcheck", "SKIP", 0, "no shell scripts")]
    bash_errors = []
    for path in sh_files:
        rc, out = run_cmd(["/usr/bin/bash", "-n", str(path)], repo, timeout=30)
        if rc != 0:
            bash_errors.append(f"{path.relative_to(repo)}: {out}")
    if bash_errors:
        results.append(CheckResult("bash-syntax", "FAIL", len(sh_files), f"{len(bash_errors)} syntax error(s)", trim_details("\n".join(bash_errors))))
    else:
        results.append(CheckResult("bash-syntax", "PASS", len(sh_files), f"{len(sh_files)} script(s) parsed"))

    sc = find_trusted_tool("shellcheck", repo)
    if not sc:
        results.append(CheckResult("shellcheck", "SKIP", len(sh_files), "shellcheck not installed"))
    else:
        cmd = [sc, "-S", "warning", "-f", "gcc", *[str(p.relative_to(repo)) for p in sh_files]]
        rc, out = run_cmd(cmd, repo)
        if rc == 0:
            results.append(CheckResult("shellcheck", "PASS", len(sh_files), f"{len(sh_files)} script(s) clean"))
        else:
            results.append(CheckResult("shellcheck", "FAIL", len(sh_files), "shellcheck findings", trim_details(out)))
    return results


def _find_compile_commands(repo: Path) -> Path | None:
    for candidate in (repo / "compile_commands.json", repo / "build/compile_commands.json"):
        if candidate.is_file():
            return candidate
    return None


def _compile_db_files(compile_db: Path) -> set[Path]:
    """Return resolved source file paths covered by compile_commands.json."""
    try:
        entries = json.loads(compile_db.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(entries, list):
        return set()
    covered: set[Path] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        fval = entry.get("file")
        if not isinstance(fval, str) or not fval:
            continue
        fpath = Path(fval)
        if not fpath.is_absolute() and isinstance(entry.get("directory"), str):
            fpath = Path(entry["directory"]) / fpath
        try:
            covered.add(fpath.resolve())
        except OSError:
            continue
    return covered


def check_c_cpp(c_files: list[Path], repo: Path) -> list[CheckResult]:
    if not c_files:
        return [CheckResult("c-static", "SKIP", 0, "no C/C++ files")]
    cppcheck = find_trusted_tool("cppcheck", repo)
    if not cppcheck:
        return [CheckResult("c-static", "SKIP", len(c_files), "cppcheck not installed")]
    compile_db = _find_compile_commands(repo)
    base_cmd = [
        cppcheck,
        "--enable=warning,performance,portability",
        "--suppress=missingIncludeSystem",
        "--inline-suppr",
        "--error-exitcode=1",
        "--quiet",
    ]
    header_exts = {".h", ".hpp", ".hh", ".hxx"}
    db_files = _compile_db_files(compile_db) if compile_db is not None else set()
    in_db_tus = [p for p in c_files if p.resolve() in db_files and p.suffix.lower() not in header_exts]
    uncovered = [p for p in c_files if p not in in_db_tus]

    used_db_cppcheck = False
    if compile_db is not None and in_db_tus:
        used_db_cppcheck = True
        db_cmd = [*base_cmd, f"--project={compile_db}"]
        for p in in_db_tus:
            db_cmd.append(f"--file-filter={p.resolve()}")
        rc, out = run_cmd(db_cmd, repo, timeout=180)
        if rc != 0:
            return [CheckResult("c-static", "FAIL", len(c_files), "cppcheck findings", trim_details(out))]

    if uncovered:
        direct_cmd = list(base_cmd)
        for inc in ("Inc", "include"):
            if (repo / inc).is_dir():
                direct_cmd.extend(["-I", inc])
        direct_cmd.extend(str(p.relative_to(repo)) for p in uncovered)
        rc, out = run_cmd(direct_cmd, repo, timeout=180)
        if rc != 0:
            return [CheckResult("c-static", "FAIL", len(c_files), "cppcheck findings", trim_details(out))]

    clang_tidy = find_trusted_tool("clang-tidy", repo)
    clang_tidy_ran = False
    extra_results: list[CheckResult] = []
    if compile_db is not None and in_db_tus:
        if clang_tidy is None:
            # Emit explicit SKIP with file count so --strict-partial catches missing clang-tidy on DB-covered TUs!
            extra_results.append(CheckResult("clang-tidy", "SKIP", len(in_db_tus), "clang-tidy not installed"))
        else:
            clang_tidy_ran = True
            ct_cmd = [
                clang_tidy, "-p", str(compile_db.parent), "--warnings-as-errors=*", "--quiet",
                *(str(p.relative_to(repo)) for p in in_db_tus),
            ]
            ct_rc, ct_out = run_cmd(ct_cmd, repo, timeout=180)
            if ct_rc != 0 or "warning:" in ct_out or "error:" in ct_out:
                return [CheckResult("c-static", "FAIL", len(c_files), "clang-tidy findings", trim_details(ct_out))]
    if clang_tidy_ran:
        mode = "cppcheck+clang-tidy"
    elif used_db_cppcheck:
        mode = "cppcheck+compile_commands"
    else:
        mode = "cppcheck"
    return [CheckResult("c-static", "PASS", len(c_files), f"{len(c_files)} file(s) clean ({mode})"), *extra_results]


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"non-standard JSON constant {token}")


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, val in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = val
    return obj


def check_structured_configs(files: Iterable[Path], repo: Path) -> list[CheckResult]:
    jt_checked = 0
    jt_errors = []
    yaml_files: list[Path] = []

    for path in files:
        ext = path.suffix.lower()
        if ext == ".json":
            jt_checked += 1
            try:
                json.loads(
                    path.read_text(encoding="utf-8"),
                    parse_constant=_reject_json_constant,
                    object_pairs_hook=_reject_duplicate_json_keys,
                )
            except (OSError, ValueError) as error:
                jt_errors.append(f"{path.relative_to(repo)}: {error}")
        elif ext == ".toml":
            jt_checked += 1
            try:
                tomllib.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                jt_errors.append(f"{path.relative_to(repo)}: {error}")
        elif ext in (".yml", ".yaml"):
            yaml_files.append(path)

    results: list[CheckResult] = []
    if jt_checked == 0:
        results.append(CheckResult("config-parse", "SKIP", 0, "no JSON/TOML files"))
    elif jt_errors:
        results.append(CheckResult("config-parse", "FAIL", jt_checked, f"{len(jt_errors)} parse error(s)", trim_details("\n".join(jt_errors))))
    else:
        results.append(CheckResult("config-parse", "PASS", jt_checked, f"{jt_checked} JSON/TOML file(s) valid"))

    if not yaml_files:
        results.append(CheckResult("yaml-parse", "SKIP", 0, "no YAML files"))
    else:
        try:
            import yaml  # type: ignore  # noqa: F401
        except ImportError:
            results.append(CheckResult("yaml-parse", "FAIL", len(yaml_files), "PyYAML not available in current interpreter; run via ~/.local/share/agent-tools/venv/bin/python"))
        else:
            yaml_errors = []
            for path in yaml_files:
                try:
                    raw_text = path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as error:
                    yaml_errors.append(f"{path.relative_to(repo)}: failed to read ({error})")
                    continue
                _, err_msg = parse_yaml_strict_safe(yaml, raw_text, multi_doc=True)
                if err_msg is not None:
                    yaml_errors.append(f"{path.relative_to(repo)}: {err_msg}")
            if yaml_errors:
                results.append(CheckResult("yaml-parse", "FAIL", len(yaml_files), f"{len(yaml_errors)} YAML error(s)", trim_details("\n".join(yaml_errors))))
            else:
                results.append(CheckResult("yaml-parse", "PASS", len(yaml_files), f"{len(yaml_files)} YAML file(s) valid"))
    return results


def _scan_staged_hygiene(toplevel: Path, repo: Path, findings: list[str]) -> None:
    """Stream-scan staged regular Git index blobs (incl. renames/copies/type-changes); fail closed on Git errors."""
    _reset_sigchld()
    scan_staged_hygiene(
        toplevel, repo, findings,
        skip_dirs=SKIP_DIRS,
        conflict_re=CONFLICT_RE,
        secret_key_re=SECRET_KEY_RE,
        clean_env=_clean_git_env(),
    )


def check_hygiene(files: list[Path], repo: Path, *, base_rev: str | None = None) -> CheckResult:
    findings: list[str] = []
    scanned = 0
    for path in files:
        rel = path.relative_to(repo)
        try:
            is_text, file_findings = scan_hygiene_file(path, str(rel), CONFLICT_RE, SECRET_KEY_RE)
        except OSError as error:
            findings.append(f"{rel}: failed to read ({error})")
            continue
        if not is_text:
            continue
        scanned += 1
        findings.extend(file_findings)
    toplevel = git_toplevel(repo)
    if toplevel is None and _is_inside_git_tree(repo):
        findings.append("git rev-parse --show-toplevel failed inside Git repository (git diff --check could not run)")
    elif toplevel is not None:
        repo_resolved = repo.resolve()
        _scan_staged_hygiene(toplevel, repo_resolved, findings)
        diff_checks = [
            ("git diff --check", ["diff", "--no-color", "--check", "--", str(repo_resolved)]),
            ("git diff --cached --check", ["diff", "--no-color", "--cached", "--check", "--", str(repo_resolved)]),
        ]
        if base_rev:
            if base_rev.startswith("-"):
                raise SystemExit(f"Invalid --base revision '{base_rev}': revisions must not start with '-'.")
            _reset_sigchld()
            scan_git_diff_blobs(
                toplevel, repo_resolved, findings,
                diff_args=[
                    "diff", "--raw", "-z", "--no-renames", "--no-abbrev",
                    "--diff-filter=ACMRT", "--end-of-options", f"{base_rev}...HEAD", "--", str(repo_resolved),
                ],
                source_label="HEAD",
                skip_dirs=SKIP_DIRS,
                conflict_re=CONFLICT_RE,
                secret_key_re=SECRET_KEY_RE,
                clean_env=_clean_git_env(),
            )
            diff_checks.append((f"git diff --check {base_rev}...HEAD", ["diff", "--no-color", "--check", "--end-of-options", f"{base_rev}...HEAD", "--", str(repo_resolved)]))
        for label, git_args in diff_checks:
            rc, out = run_cmd(["/usr/bin/git", "--literal-pathspecs", "-C", str(toplevel), *git_args], repo_resolved, timeout=30)
            if rc != 0:
                sanitized = redact_secrets(sanitize_git_diff_check_output(out)) if out else ""
                findings.append(f"{label}:\n" + trim_details(sanitized, 15) if sanitized else f"{label}: git exited with code {rc}")
    if findings:
        return CheckResult("hygiene", "FAIL", scanned, f"{len(findings)} hygiene/secret issue(s)", redact_secrets(trim_details("\n".join(findings))))
    return CheckResult("hygiene", "PASS", scanned, f"{scanned} text file(s) clean")


def check_modularity(
    files: list[Path],
    repo: Path,
    *,
    max_file_lines: int = DEFAULT_MAX_FILE_LINES,
    max_func_lines: int = DEFAULT_MAX_FUNC_LINES,
    enforce: bool = False,
) -> CheckResult:
    """Detect oversized production source files and Python functions (WARN by default, FAIL with --enforce-modularity)."""
    if max_file_lines <= 0 and max_func_lines <= 0:
        return CheckResult("modularity", "SKIP", 0, "modularity thresholds disabled")
    prod_files = [
        p for p in files
        if (p.suffix.lower() in MODULARITY_EXTS or is_shell_file(p))
        and not (
            p.name.startswith("test_")
            or p.name.endswith("_test.py")
            or "tests" in p.relative_to(repo).parts
        )
    ]
    if not prod_files:
        return CheckResult("modularity", "SKIP", 0, "no production source files")

    findings: list[str] = []
    for path in prod_files:
        rel = path.relative_to(repo)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            findings.append(f"{rel}: failed to read ({error})")
            continue
        line_count = len(text.splitlines())
        if max_file_lines > 0 and line_count > max_file_lines:
            findings.append(f"{rel}: {line_count} lines exceeds limit ({max_file_lines})")
        if max_func_lines > 0 and path.suffix.lower() == ".py":
            try:
                tree = ast.parse(text, filename=str(path))
            except (SyntaxError, ValueError):
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    span = (node.end_lineno or node.lineno) - node.lineno + 1
                    if span > max_func_lines:
                        findings.append(f"{rel}:{node.lineno} {node.name}(): {span} lines exceeds limit ({max_func_lines})")
    if findings:
        status = "FAIL" if enforce else "WARN"
        return CheckResult(
            "modularity",
            status,
            len(prod_files),
            f"{len(findings)} oversized file/function finding(s) (limits: file<={max_file_lines}L, func<={max_func_lines}L)",
            trim_details("\n".join(findings)),
        )
    return CheckResult("modularity", "PASS", len(prod_files), f"{len(prod_files)} file(s) modular")


def run_all_checks(
    repo: Path,
    *,
    changed_only: bool = False,
    explicit_files: list[Path] | None = None,
    base_rev: str | None = None,
    skip_mypy: bool = False,
    enforce_modularity: bool = False,
    max_file_lines: int = DEFAULT_MAX_FILE_LINES,
    max_func_lines: int = DEFAULT_MAX_FUNC_LINES,
) -> tuple[list[CheckResult], int]:
    repo = repo.resolve()
    files = collect_files(repo, changed_only=changed_only, explicit_files=explicit_files, base_rev=base_rev)
    py_files = [p for p in files if p.suffix.lower() == ".py"]
    sh_files = [p for p in files if is_shell_file(p)]
    c_files = [p for p in files if p.suffix.lower() in C_EXTS]

    results = [
        check_python_ast(py_files, repo),
        check_ruff(py_files, repo),
    ]
    if not skip_mypy:
        results.append(check_mypy(py_files, repo))
    results.append(check_bandit(py_files, repo))
    results.extend(check_shell(sh_files, repo))
    results.extend(check_c_cpp(c_files, repo))
    results.extend(check_structured_configs(files, repo))
    results.append(check_hygiene(files, repo, base_rev=base_rev))
    results.append(
        check_modularity(
            files, repo,
            max_file_lines=max_file_lines,
            max_func_lines=max_func_lines,
            enforce=enforce_modularity,
        )
    )
    for item in results:
        if item.summary:
            item.summary = redact_secrets(item.summary)
        if item.details:
            item.details = redact_secrets(item.details)
    return results, len(files)


def main(argv: list[str] | None = None) -> int:
    _reset_sigchld()
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", type=Path, default=Path("."), help="Target repository/directory.")
    parser.add_argument("--changed", action="store_true", help="Inspect git-modified and untracked files.")
    parser.add_argument("--base", default=None, help="Git base rev; inspects `<base>...HEAD` plus working tree changes.")
    parser.add_argument("--files", nargs="+", type=Path, default=None, help="Explicit file list inside --repo.")
    parser.add_argument("--skip-mypy", action="store_true", help="Skip mypy (useful for untyped legacy scripts).")
    parser.add_argument("--strict-partial", action="store_true", help="Exit non-zero on PARTIAL (0 files or missing checker for a present language).")
    parser.add_argument("--enforce-modularity", action="store_true", help="Treat oversized production files/functions as FAIL instead of WARN.")
    parser.add_argument("--max-file-lines", type=int, default=DEFAULT_MAX_FILE_LINES, help=f"Max production file lines (default: {DEFAULT_MAX_FILE_LINES}; 0 disables).")
    parser.add_argument("--max-func-lines", type=int, default=DEFAULT_MAX_FUNC_LINES, help=f"Max production Python function lines (default: {DEFAULT_MAX_FUNC_LINES}; 0 disables).")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(argv)

    repo = args.repo.expanduser().resolve()
    if not repo.is_dir():
        print(f"Directory does not exist: {repo}", file=sys.stderr)
        return 2

    results, matched_files = run_all_checks(
        repo,
        changed_only=args.changed,
        explicit_files=args.files,
        base_rev=args.base,
        skip_mypy=args.skip_mypy,
        enforce_modularity=args.enforce_modularity,
        max_file_lines=args.max_file_lines,
        max_func_lines=args.max_func_lines,
    )
    failed = [r for r in results if r.status == "FAIL"]
    skipped_with_files = [r for r in results if r.status == "SKIP" and r.files_checked > 0]
    is_partial = (matched_files == 0) or bool(skipped_with_files)
    verdict = "FAIL" if failed else ("PARTIAL" if is_partial else "PASS")

    if args.as_json:
        print(json.dumps({"verdict": verdict, "files_matched": matched_files, "results": [asdict(r) for r in results]}, ensure_ascii=False, indent=2))
    else:
        print(f"Static check report ({repo}, {matched_files} file(s) matched):")
        for r in results:
            print(f"  [{r.status:4s}] {r.tool:12s} ({r.files_checked:3d} files) — {r.summary}")
            if r.details:
                for line in r.details.splitlines():
                    print(f"         {line}")
        if verdict == "PARTIAL" and matched_files == 0:
            print("Overall deterministic gate: PARTIAL (0 files matched; pass --base <rev> for committed changes)")
        elif verdict == "PARTIAL":
            missing = ", ".join(r.tool for r in skipped_with_files)
            print(f"Overall deterministic gate: PARTIAL (skipped tools with matching files: {missing})")
        else:
            print(f"Overall deterministic gate: {verdict} ({len(failed)} failed)")

    if failed:
        return 1
    if is_partial and args.strict_partial:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
