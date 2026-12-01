#!/usr/bin/python3
"""Safe isolated Python AST mutation-testing runner (never modifies the live working tree)."""

from __future__ import annotations

import argparse
import ast
import copy
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from _mutation_isolate import (  # noqa: E402, F401
    COPY_IGNORE_DIRS,
    _clean_git_env,
    _collect_isolated_import_roots,
    _extract_explicit_config_files,
    _find_exec_index,
    _guardian,
    _is_inside_any_git_repo,
    _parse_cmd_wrappers,
    _pytest_args_start,
    _python_ignores_pythonpath,
    _remap_cmd_paths,
    _remap_pytest_addopts,
    _remap_pythonpath,
    _remap_single_path,
    _reset_sigchld,
    _scan_python_invocation,
    _setup_runtime_hooks,
    _timeout_wrapper_info,
    _valid_repo_lex,
    sanitize_isolated_configs,
    stage_isolated_copy,
)

HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


@dataclass(frozen=True)
class Mutant:
    rel_path: str
    lineno: int
    description: str
    mutated_source: str


def git_changed_python(repo: Path, base_rev: str | None = None) -> tuple[list[Path], dict[str, set[int] | None]]:
    """Return (target_paths, {rel_path: line_set_or_None_for_all}) across committed (<base_rev>..wt), staged, unstaged, and untracked .py files."""
    _reset_sigchld()
    clean_env = _clean_git_env()
    top_res = subprocess.run(
        ["/usr/bin/git", "-C", str(repo), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, timeout=15, check=False, env=clean_env,
    )
    if top_res.returncode != 0 or not top_res.stdout.strip():
        raise SystemExit(f"--changed/--base requires a Git repository, but {repo} is not inside a Git work tree.")
    toplevel = Path(top_res.stdout.strip()).resolve()
    repo_res = repo.resolve()

    line_map: dict[str, set[int] | None] = {}

    if base_rev is not None and (not base_rev or base_rev.startswith("-")):
        raise SystemExit(f"Invalid --base revision '{base_rev}': revisions must not start with '-'.")
    diff_ref = base_rev or "HEAD"
    ref_ok = subprocess.run(
        ["/usr/bin/git", "-C", str(toplevel), "rev-parse", "--verify", "--quiet", "--end-of-options", f"{diff_ref}^{{commit}}"],
        capture_output=True, timeout=10, check=False, env=clean_env,
    ).returncode == 0
    if base_rev is not None and not ref_ok:
        raise SystemExit(f"Invalid --base revision '{base_rev}' in {toplevel}.")
    if ref_ok:
        diff_res = subprocess.run(
            [
                "/usr/bin/git", "-c", "core.quotePath=false", "-C", str(toplevel),
                "diff", "-U0", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/",
                "--end-of-options", diff_ref, "--", "*.py",
            ],
            capture_output=True, text=True, timeout=20, check=False, env=clean_env,
        )
        if diff_res.returncode != 0:
            raise SystemExit(f"git diff {diff_ref} failed (exit {diff_res.returncode}).")
        current_rel: str | None = None
        for line in diff_res.stdout.splitlines():
            if line.startswith("+++ b/"):
                # Git appends a trailing tab to filenames containing spaces in unified diff headers!
                rel_path = line[6:].rstrip("\t")
                full = (toplevel / rel_path).resolve()
                if full.is_file() and full.is_relative_to(repo_res):
                    current_rel = str(full.relative_to(repo_res))
                    line_map.setdefault(current_rel, set())
                else:
                    current_rel = None
            elif line.startswith("+++ "):
                current_rel = None
            elif current_rel and line.startswith("@@ "):
                m = HUNK_RE.match(line)
                if m:
                    start = int(m.group(1))
                    count = int(m.group(2)) if m.group(2) is not None else 1
                    lines = line_map[current_rel]
                    if lines is not None and count > 0:
                        for ln in range(start, start + count):
                            lines.add(ln)

    st_res = subprocess.run(
        ["/usr/bin/git", "-C", str(toplevel), "status", "--porcelain", "-z", "--untracked-files=all"],
        capture_output=True, timeout=15, check=False, env=clean_env,
    )
    if st_res.returncode != 0:
        raise SystemExit(f"git status failed (exit {st_res.returncode}).")
    tokens = st_res.stdout.split(b"\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        rel_top = os.fsdecode(entry[3:])
        if status[0:1] in (b"R", b"C") or status[1:2] in (b"R", b"C"):
            i += 1
        if not rel_top.endswith(".py"):
            continue
        if status == b"??" or not ref_ok:
            full = toplevel / rel_top
            if full.is_file() and not full.is_symlink():
                resolved = full.resolve()
                if resolved.is_relative_to(repo_res):
                    line_map[str(resolved.relative_to(repo_res))] = None

    filtered = {
        k: v
        for k, v in line_map.items()
        if (v is None or len(v) > 0)
        and not (set(Path(k).parts) & COPY_IGNORE_DIRS)
        and not (
            Path(k).name.startswith("test_")
            or Path(k).name.endswith("_test.py")
            or Path(k).name == "conftest.py"
        )
    }
    targets = [repo_res / rel for rel in sorted(filtered)]
    return targets, filtered


COMPARE_SWAPS: dict[type[ast.cmpop], tuple[type[ast.cmpop], str]] = {
    ast.Lt: (ast.LtE, "< -> <="),
    ast.LtE: (ast.Lt, "<= -> <"),
    ast.Gt: (ast.GtE, "> -> >="),
    ast.GtE: (ast.Gt, ">= -> >"),
    ast.Eq: (ast.NotEq, "== -> !="),
    ast.NotEq: (ast.Eq, "!= -> =="),
    ast.Is: (ast.IsNot, "is -> is not"),
    ast.IsNot: (ast.Is, "is not -> is"),
    ast.In: (ast.NotIn, "in -> not in"),
    ast.NotIn: (ast.In, "not in -> in"),
}


def _is_main_guard(node: ast.If) -> bool:
    test = node.test
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
    )


def _iter_mutable_nodes(tree: ast.AST) -> list[tuple[int, ast.AST]]:
    """Return (walk_index, node) pairs while excluding `if __name__ == '__main__':` guards and their test subtree."""
    walk_nodes = list(ast.walk(tree))
    index_of = {id(n): idx for idx, n in enumerate(walk_nodes)}
    excluded: set[int] = set()
    for node in walk_nodes:
        if isinstance(node, ast.If) and _is_main_guard(node):
            excluded.add(id(node))
            for sub in ast.walk(node.test):
                excluded.add(id(sub))
    return [(index_of[id(n)], n) for n in walk_nodes if id(n) not in excluded]


def _extract_leading_headers(source: str) -> str:
    """Preserve executable shebang (#!) and PEP 263 coding cookie lines stripped by ast.unparse."""
    lines = source.splitlines(keepends=True)
    header: list[str] = []
    if lines and lines[0].startswith("#!"):
        header.append(lines[0])
        if len(lines) > 1 and re.match(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", lines[1]):
            header.append(lines[1])
    elif lines and re.match(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", lines[0]):
        header.append(lines[0])
    return "".join(header)


def generate_mutants(source: str, rel_path: str, allowed_lines: set[int] | None = None, limit: int = 40) -> list[Mutant]:
    """Generate high-signal non-equivalent AST mutants for a Python module."""
    tree = ast.parse(source, filename=rel_path)
    header_prefix = _extract_leading_headers(source)
    mutants: list[Mutant] = []

    def add_mutant(node_index: int, mutator, lineno: int, end_lineno: int, desc: str) -> None:
        if len(mutants) >= limit:
            return
        if allowed_lines is not None and not any(ln in allowed_lines for ln in range(lineno, max(lineno, end_lineno) + 1)):
            return
        cloned = copy.deepcopy(tree)
        nodes = list(ast.walk(cloned))
        target = nodes[node_index]
        mutator(target)
        ast.fix_missing_locations(cloned)
        try:
            mutated = header_prefix + ast.unparse(cloned)
        except Exception:
            return
        if mutated != source:
            mutants.append(Mutant(rel_path=rel_path, lineno=lineno, description=desc, mutated_source=mutated + "\n"))

    for idx, node in _iter_mutable_nodes(tree):
        if len(mutants) >= limit:
            break
        lineno = getattr(node, "lineno", 0)
        if not lineno:
            continue
        end_lineno = getattr(node, "end_lineno", lineno) or lineno

        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            op_type = type(node.ops[0])
            if op_type in COMPARE_SWAPS:
                new_cls, desc = COMPARE_SWAPS[op_type]
                add_mutant(idx, lambda n, c=new_cls: n.ops.__setitem__(0, c()), lineno, end_lineno, desc)
        elif isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                add_mutant(idx, lambda n: setattr(n, "op", ast.Or()), lineno, end_lineno, "and -> or")
            elif isinstance(node.op, ast.Or):
                add_mutant(idx, lambda n: setattr(n, "op", ast.And()), lineno, end_lineno, "or -> and")
        elif isinstance(node, ast.If):
            test_end = getattr(node.test, "end_lineno", lineno) or lineno
            add_mutant(
                idx,
                lambda n: setattr(n, "test", ast.UnaryOp(op=ast.Not(), operand=n.test)),
                lineno,
                test_end,
                "invert if-condition",
            )
        elif isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, bool):
            flipped = not node.value.value
            add_mutant(
                idx,
                lambda n, v=flipped: setattr(n, "value", ast.Constant(value=v)),
                lineno,
                end_lineno,
                f"return {node.value.value} -> return {flipped}",
            )
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
            if isinstance(node.op, ast.Add):
                add_mutant(idx, lambda n: setattr(n, "op", ast.Sub()), lineno, end_lineno, "+ -> -")
            else:
                add_mutant(idx, lambda n: setattr(n, "op", ast.Add()), lineno, end_lineno, "- -> +")

    return mutants


def select_round_robin(per_file: list[list[Mutant]], max_mutants: int) -> list[Mutant]:
    """Distribute mutant budget evenly across target files instead of exhausting it on the first file."""
    selected: list[Mutant] = []
    idx = 0
    while len(selected) < max_mutants:
        added_any = False
        for bucket in per_file:
            if idx < len(bucket):
                selected.append(bucket[idx])
                added_any = True
                if len(selected) >= max_mutants:
                    break
        if not added_any:
            break
        idx += 1
    return selected


_PYTEST_STATUS_RE = re.compile(rb"^(\d{5}) (\d{5}) ([0PFE])([0E])$")


def _parse_pytest_status(raw: bytes) -> tuple[bool, int, int, bytes, bytes]:
    """Validate 14-byte _pytest_status header, returning (valid, started, finished, last_state, sticky)."""
    match = _PYTEST_STATUS_RE.match(raw)
    if match is None:
        return False, 0, 0, b"0", b"0"
    started, finished = int(match.group(1)), int(match.group(2))
    last_st, sticky = match.group(3), match.group(4)
    if finished > started:
        return False, started, finished, last_st, sticky
    if started == 0 and (last_st != b"0" or sticky != b"0"):
        return False, started, finished, last_st, sticky
    if started > 0 and started == finished and last_st == b"0":
        return False, started, finished, last_st, sticky
    if last_st == b"E" and sticky != b"E":
        return False, started, finished, last_st, sticky
    return True, started, finished, last_st, sticky


def run_test_cmd(
    cmd: list[str], cwd: Path, timeout: int,
    *, repo_root: Path | None = None, repo_lex: Path | None = None, repo_raw_prefix: str | None = None,
) -> tuple[str, int]:
    """Run test command under the shared process-group guardian with stripped GIT_*/PYTHONOPTIMIZE and remapped paths."""
    env = {
        k: v for k, v in _clean_git_env().items()
        if k != "PYTHONOPTIMIZE" and not k.startswith("_AGENTS_MUTATE_")
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_CEILING_DIRECTORIES"] = str(cwd.resolve().parent)
    orig_plugins = ",".join(
        p.strip() for p in env.get("PYTEST_PLUGINS", "").split(",")
        if p.strip() and p.strip() != "_agents_mutate_plugin"
    )
    if orig_plugins:
        env["PYTEST_PLUGINS"] = orig_plugins
    else:
        env.pop("PYTEST_PLUGINS", None)
    effective_cmd = (
        _remap_cmd_paths(cmd, repo_root, cwd, repo_lex=repo_lex, repo_raw_prefix=repo_raw_prefix)
        if repo_root is not None else cmd
    )
    iso_roots: list[str] = []
    merged_pp: list[str] = []
    if repo_root is not None:
        repo_res = repo_root.resolve()
        eff_lex = repo_lex if repo_lex is not None else Path(os.path.abspath(repo_root))
        cwd_res = cwd.resolve()
        iso_roots = _collect_isolated_import_roots(repo_res, cwd_res, effective_cmd, path_env=env.get("PATH"))
        existing_pp = _remap_pythonpath(env["PYTHONPATH"], repo_res, cwd_res) if env.get("PYTHONPATH") else ""
        merged_pp.extend(iso_roots)
        for part in existing_pp.split(os.pathsep):
            if part and part not in merged_pp and not (Path(part) / "_agents_mutate_plugin.py").is_file():
                merged_pp.append(part)
        for env_path_key in ("COVERAGE_FILE", "XDG_CACHE_HOME"):
            if env.get(env_path_key):
                env[env_path_key] = _remap_single_path(
                    env[env_path_key], repo_res, cwd_res, COPY_IGNORE_DIRS,
                    repo_lex=eff_lex, repo_raw_prefix=repo_raw_prefix,
                )
        if env.get("PYTEST_ADDOPTS"):
            env["PYTEST_ADDOPTS"] = _remap_pytest_addopts(
                env["PYTEST_ADDOPTS"], repo_res, cwd_res,
                repo_lex=eff_lex, repo_raw_prefix=repo_raw_prefix,
            )
    elif env.get("PYTHONPATH"):
        merged_pp.extend(
            p for p in env["PYTHONPATH"].split(os.pathsep)
            if p and not (Path(p) / "_agents_mutate_plugin.py").is_file()
        )
    exec_idx, timeout_wrapped, timeout_preserve_status, bad_env = _parse_cmd_wrappers(effective_cmd)
    pytest_mode = _pytest_args_start(effective_cmd, exec_idx=exec_idx) is not None
    if timeout_preserve_status:
        raise SystemExit("Refusing `timeout --preserve-status` in mutation test_cmd (use --timeout or plain `timeout` so timeouts stay distinguishable from kills).")
    if bad_env:
        raise SystemExit(
            f"Refusing `{bad_env}` in mutation test_cmd "
            "(it clears, unsets, or splits isolated PYTHONPATH, PYTEST_PLUGINS, or runtime hook variables)."
        )
    if _scan_python_invocation(effective_cmd, exec_idx)[0]:
        raise SystemExit(
            "Refusing `python -E` / `-I` / `-S` in mutation test_cmd "
            "(it ignores isolated PYTHONPATH or disables sitecustomize live-import detection)."
        )
    guardian_mod = _guardian()
    with tempfile.TemporaryDirectory(prefix="agent-mutate-tmp-", dir=str(cwd.resolve().parent)) as run_tmp:
        run_tmp_path = Path(run_tmp)
        env["TMPDIR"] = run_tmp
        env["TEMP"] = run_tmp
        env["TMP"] = run_tmp
        hook_dir = _setup_runtime_hooks(run_tmp_path)
        env["_AGENTS_MUTATE_RUN_TMP"] = run_tmp
        env["_AGENTS_MUTATE_IGNORED"] = os.pathsep.join(sorted(COPY_IGNORE_DIRS - {"__pycache__"}))
        if repo_root is not None:
            repo_res = repo_root.resolve()
            env["_AGENTS_MUTATE_REPO"] = str(repo_res)
            env["_AGENTS_MUTATE_WORK"] = str(cwd.resolve())
            valid_lex = _valid_repo_lex(repo_lex, repo_res)
            if valid_lex is not None:
                env["_AGENTS_MUTATE_REPO_LEX"] = str(valid_lex)
        # Place hook_dir FIRST so project sitecustomize.py never shadows live-import detection.
        env["PYTHONPATH"] = os.pathsep.join([str(hook_dir), *merged_pp])
        # Inject plugin via PYTEST_PLUGINS (immune to PYTEST_ADDOPTS overrides/trailing `--`).
        # Wrapper boundary (frozen): direct pytest catches all rc >= 2; inside sh/make wrappers, early pytest
        # argparse UsageError before PYTEST_PLUGINS loads is caught on baseline failure and not tracked per-PID.
        env["PYTEST_PLUGINS"] = f"_agents_mutate_plugin,{orig_plugins}" if orig_plugins else "_agents_mutate_plugin"
        run_cmd = list(effective_cmd)
        # Preserve hook_dir + iso_roots (WITHOUT leaking parent PYTHONPATH!) on explicit `env PYTHONPATH=...`.
        for p_idx in range(exec_idx):
            tok = run_cmd[p_idx]
            if tok.startswith("PYTHONPATH="):
                raw_val = tok.split("=", 1)[1]
                parts = [str(hook_dir)]
                for item in raw_val.split(os.pathsep):
                    if item and item not in parts and not (Path(item) / "_agents_mutate_plugin.py").is_file():
                        parts.append(item)
                for item in iso_roots:
                    if item and item not in parts:
                        parts.append(item)
                run_cmd[p_idx] = "PYTHONPATH=" + os.pathsep.join(parts)
            elif tok.startswith("PYTEST_PLUGINS="):
                raw_val = tok.split("=", 1)[1]
                plugs = ["_agents_mutate_plugin"]
                for item in raw_val.split(","):
                    p_clean = item.strip()
                    if p_clean and p_clean not in plugs:
                        plugs.append(p_clean)
                run_cmd[p_idx] = "PYTEST_PLUGINS=" + ",".join(plugs)
        try:
            with guardian_mod.spawn_guarded(
                run_cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as (proc, get_result):
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    return "TIMEOUT", 124
                rc, group_gone = get_result()
        except OSError:
            return "ERROR", 1
        if rc is None or not group_gone:
            # Guardian failure (e.g. EMFILE / SIGKILL / lingering group) is NEVER a confirmed mutant kill!
            return "ERROR", 1
        try:
            live_bytes = (run_tmp_path / "_live_import_status").read_bytes()
            pt_st = (run_tmp_path / "_pytest_status").read_bytes()
        except OSError:
            return "ERROR", rc or 1
        if live_bytes != b"0":
            # Importing/executing live-repo source (b"1") or corrupt status bytes invalidate the run.
            return "ERROR", rc or 1
        valid_pt, pt_started, pt_finished, pt_last, pt_sticky = _parse_pytest_status(pt_st)
        if not valid_pt or pt_sticky == b"E":
            # Corrupt status or sticky runner error always invalidates the run.
            return "ERROR", rc or 1
        if rc < 0:
            return "SIGNAL", rc
        if timeout_wrapped and rc in (124, 137):
            return "TIMEOUT", rc
        if timeout_wrapped and rc == 125:
            return "ERROR", rc
        if pt_started != pt_finished:
            # Top-level pytest crashed/exited early (e.g. os._exit/SIGKILL) before pytest_sessionfinish -> ERROR.
            return "ERROR", rc or 1
        if rc == 0:
            return "PASS", rc
        if pytest_mode and rc >= 2 and not (pt_started > 0 and pt_last == b"F" and rc == 2):
            # pytest rc 2..5 without a confirmed collection failure is runner failure, NOT a confirmed kill!
            return "ERROR", rc
        if rc in (126, 127):
            return "ERROR", rc
        return "FAIL", rc


def run_mutation_suite(
    repo: Path,
    targets: list[Path],
    test_cmd: list[str],
    *,
    line_map: dict[str, set[int] | None] | None = None,
    max_mutants: int = 40,
    timeout: int = 30,
    repo_lex: Path | None = None,
    repo_raw_prefix: str | None = None,
) -> dict:
    eff_lex = repo_lex if repo_lex is not None else Path(os.path.abspath(repo))
    eff_raw = repo_raw_prefix if repo_raw_prefix is not None else str(repo).rstrip(os.sep)
    repo = repo.resolve()
    per_file_buckets: list[list[Mutant]] = []
    candidate_files = 0
    for target in targets:
        candidate = target if target.is_absolute() else (repo / target)
        if candidate.is_symlink():
            raise SystemExit(f"Refusing symlink mutation target: {target}")
        abs_t = candidate.resolve()
        if not abs_t.is_file() or not abs_t.is_relative_to(repo):
            raise SystemExit(f"Mutation target must be a file inside {repo}: {target}")
        rel = str(abs_t.relative_to(repo))
        if set(Path(rel).parts) & COPY_IGNORE_DIRS:
            raise SystemExit(f"Refusing to mutate file inside ignored directory: {rel}")
        candidate_files += 1
        allowed = line_map.get(rel) if line_map is not None else None
        bucket = generate_mutants(abs_t.read_text(encoding="utf-8"), rel, allowed_lines=allowed, limit=max_mutants)
        if bucket:
            per_file_buckets.append(bucket)

    mutants = select_round_robin(per_file_buckets, max_mutants)
    mutated_files = sorted({m.rel_path for m in mutants})
    if not mutants:
        return {
            "baseline": "SKIP", "total": 0, "killed": 0, "survived": [], "timed_out": [], "signaled": [], "errored": [],
            "files_targeted": candidate_files, "files_mutated": 0,
        }

    # Ensure temp staging directory NEVER lives inside repo OR any enclosing Git repo!
    tmp_parent: str | None = None
    default_tmp = Path(tempfile.gettempdir()).resolve()
    if default_tmp == repo or default_tmp.is_relative_to(repo) or _is_inside_any_git_repo(default_tmp):
        for fb_cand in (Path(os.sep, "tmp"), Path(os.sep, "var", "tmp"), Path.home() / ".cache"):
            fb = fb_cand.resolve()
            if fb.is_dir() and fb != repo and not fb.is_relative_to(repo) and not _is_inside_any_git_repo(fb):
                tmp_parent = str(fb)
                break
        if tmp_parent is None:
            raise SystemExit(
                f"Temporary directory ({default_tmp}) is inside a Git repository; set TMPDIR outside all Git repos."
            )

    with tempfile.TemporaryDirectory(prefix="agent-mutate-", dir=tmp_parent) as tmp:
        tmp_root = Path(tmp).resolve()
        template_copy = tmp_root / "template"
        stage_isolated_copy(repo, template_copy, sanitize_configs=False)

        # Baseline runs in its own disposable copy so test side-effects never pollute mutants.
        base_work = tmp_root / "run-baseline"
        shutil.copytree(template_copy, base_work, symlinks=True)
        try:
            eff_base_cmd = _remap_cmd_paths(test_cmd, repo, base_work, repo_lex=eff_lex, repo_raw_prefix=eff_raw)
            sanitize_isolated_configs(
                base_work, repo, repo_lex=eff_lex, repo_raw_prefix=eff_raw,
                extra_configs=_extract_explicit_config_files(eff_base_cmd, base_work),
            )
            base_status, base_rc = run_test_cmd(
                test_cmd, base_work, timeout=timeout, repo_root=repo, repo_lex=eff_lex, repo_raw_prefix=eff_raw,
            )
        finally:
            shutil.rmtree(base_work, ignore_errors=True)
        if base_status != "PASS":
            raise SystemExit(
                f"Baseline tests failed in isolated copy ({base_status}, rc={base_rc}, timeout={timeout}s); "
                "fix tests or raise --timeout before mutation testing."
            )

        killed = 0
        timed_out: list[dict] = []
        signaled: list[dict] = []
        errored: list[dict] = []
        survived: list[dict] = []
        for idx, m in enumerate(mutants):
            run_dir = tmp_root / f"run-{idx}"
            shutil.copytree(template_copy, run_dir, symlinks=True)
            try:
                eff_run_cmd = _remap_cmd_paths(test_cmd, repo, run_dir, repo_lex=eff_lex, repo_raw_prefix=eff_raw)
                sanitize_isolated_configs(
                    run_dir, repo, repo_lex=eff_lex, repo_raw_prefix=eff_raw,
                    extra_configs=_extract_explicit_config_files(eff_run_cmd, run_dir),
                )
                target_file = run_dir / m.rel_path
                if target_file.is_symlink() or not target_file.resolve().is_relative_to(run_dir):
                    raise SystemExit(f"Refusing to write mutant outside isolated copy: {m.rel_path}")
                target_file.write_text(m.mutated_source, encoding="utf-8")
                status, rc = run_test_cmd(
                    test_cmd, run_dir, timeout=timeout, repo_root=repo, repo_lex=eff_lex, repo_raw_prefix=eff_raw,
                )
            finally:
                shutil.rmtree(run_dir, ignore_errors=True)
            if status == "FAIL":
                killed += 1
            elif status == "TIMEOUT":
                timed_out.append({"file": m.rel_path, "line": m.lineno, "mutation": m.description})
            elif status == "SIGNAL":
                signaled.append({"file": m.rel_path, "line": m.lineno, "mutation": m.description, "signal": -rc})
            elif status == "ERROR":
                errored.append({"file": m.rel_path, "line": m.lineno, "mutation": m.description, "rc": rc})
            else:
                survived.append({"file": m.rel_path, "line": m.lineno, "mutation": m.description})

        return {
            "baseline": "PASS",
            "total": len(mutants),
            "killed": killed,
            "timed_out": timed_out,
            "signaled": signaled,
            "errored": errored,
            "survived": survived,
            "files_targeted": candidate_files,
            "files_mutated": len(mutated_files),
        }


def main(argv: list[str] | None = None) -> int:
    _reset_sigchld()
    with _guardian().term_signal_exit():
        return _main_impl(argv)


def _main_impl(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", type=Path, default=Path("."), help="Target repository/directory.")
    parser.add_argument("--targets", nargs="*", type=Path, default=None, help="Python file(s) to mutate.")
    parser.add_argument("--changed", action="store_true", help="Mutate staged, unstaged, and untracked Python changes.")
    parser.add_argument("--base", default=None, help="Git base rev; mutates Python lines changed since <base> plus untracked files.")
    parser.add_argument("--max-mutants", type=int, default=40, help="Maximum mutants to test (default: 40).")
    parser.add_argument("--timeout", type=int, default=30, help="Per-run test timeout in seconds (default: 30).")
    parser.add_argument("--min-score", type=float, default=0.0, help="Fail if confirmed kill score (%%) is below threshold.")
    parser.add_argument("test_cmd", nargs=argparse.REMAINDER, help="Test command (prefix with `--`).")
    args = parser.parse_args(argv)

    cmd = args.test_cmd[1:] if args.test_cmd and args.test_cmd[0] == "--" else list(args.test_cmd)
    if not cmd:
        parser.error("Provide a test command after `--`, e.g. `-- python3 test_foo.py`.")

    expanded_repo = args.repo.expanduser()
    raw_repo_str = str(expanded_repo if expanded_repo.is_absolute() else (Path.cwd() / expanded_repo)).rstrip(os.sep)
    repo = expanded_repo.resolve()
    repo_lex = Path(os.path.abspath(expanded_repo))
    line_map: dict[str, set[int] | None] | None = None
    targets: list[Path] = []
    if args.changed or args.base is not None:
        targets, line_map = git_changed_python(repo, base_rev=args.base)
    elif args.targets:
        targets = list(args.targets)
    else:
        parser.error("Specify --targets <files...>, --changed, or --base <rev>.")

    report = run_mutation_suite(
        repo, targets, cmd, line_map=line_map, max_mutants=args.max_mutants, timeout=args.timeout,
        repo_lex=repo_lex, repo_raw_prefix=raw_repo_str,
    )
    total = report["total"]
    if total == 0:
        if args.min_score > 0:
            print("Mutation check PARTIAL/FAIL: 0 applicable mutants generated with --min-score > 0.", file=sys.stderr)
            return 1
        print("Mutation check: PARTIAL (0 applicable mutants; pass --base <rev> for committed changes).")
        return 0
    score = (report["killed"] / total) * 100.0
    sig_list = report.get("signaled") or []
    err_list = report.get("errored") or []
    sig_note = f", {len(sig_list)} signaled" if sig_list else ""
    err_note = f", {len(err_list)} runner-errors" if err_list else ""
    print(
        f"Mutation score: {report['killed']}/{total} ({score:.1f}% confirmed kills, "
        f"{len(report['timed_out'])} timeouts{sig_note}{err_note}, {len(report['survived'])} survived; "
        f"coverage {report['files_mutated']}/{report['files_targeted']} files)"
    )
    if report["timed_out"]:
        print("Timed-out mutants (not counted as confirmed kills):")
        for item in report["timed_out"]:
            print(f"  - {item['file']}:{item['line']}  {item['mutation']}")
    if sig_list:
        print("Signal-terminated mutants (not counted as confirmed kills):")
        for item in sig_list:
            print(f"  - {item['file']}:{item['line']}  {item['mutation']} (signal {item['signal']})")
    if err_list:
        print("Runner-error mutants (not counted as confirmed kills):")
        for item in err_list:
            print(f"  - {item['file']}:{item['line']}  {item['mutation']} (rc={item['rc']})")
    if report["survived"]:
        print("Surviving mutants (potential test blind spots):")
        for item in report["survived"]:
            print(f"  - {item['file']}:{item['line']}  {item['mutation']}")
    if err_list:
        print(f"Mutation check failed: {len(err_list)} mutant run(s) hit runner errors.", file=sys.stderr)
        return 1
    if score < args.min_score:
        print(f"Mutation score {score:.1f}% is below threshold {args.min_score:.1f}%.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
