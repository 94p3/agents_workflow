"""Isolation, config sanitization, editable-venv PYTHONPATH, and CLI path remapping for mutation_check.py."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import sys

_HARNESS_DIR = str(Path(__file__).resolve().parents[1] / "harness")
if _HARNESS_DIR not in sys.path:
    sys.path.insert(0, _HARNESS_DIR)

from qh import _verify_guardian as _GUARDIAN_MOD  # noqa: E402

# Never symlink directories back to the live tree so tests cannot write through symlinks into originals.
COPY_IGNORE_DIRS = frozenset({
    ".git", ".venv", "venv", ".tox", ".nox", ".cache", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis",
})
TEST_CONFIG_NAMES = frozenset({
    "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "setup.cfg", "tox.ini", "pyproject.toml",
})
_HOOKS_SRC_DIR = Path(__file__).resolve().parent / "_mutate_hooks"


def _valid_repo_lex(repo_lex: Path | None, repo_res: Path) -> Path | None:
    """Return repo_lex only if it differs from repo_res and resolves to repo_res (valid symlink alias)."""
    if repo_lex is None or repo_lex == repo_res:
        return None
    try:
        if repo_lex.resolve() == repo_res:
            return repo_lex
    except OSError:
        pass
    return None


def _reset_sigchld() -> None:
    if hasattr(signal, "SIGCHLD"):
        try:
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        except (ValueError, OSError):
            pass


def _clean_git_env() -> dict[str, str]:
    """Strip inherited GIT_* overrides so isolated copies and git queries never target the parent repository."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _guardian():
    return _GUARDIAN_MOD


def _is_inside_any_git_repo(directory: Path) -> bool:
    """Return True if directory or any of its ancestors contains a `.git` entry."""
    cur = directory.resolve()
    return any((parent / ".git").exists() for parent in (cur, *cur.parents))


def _sanitize_config_text(
    text: str,
    repo_res: Path,
    run_res: Path,
    ignored_parts: frozenset[str],
    *,
    repo_lex: Path,
    repo_raw_prefix: str | None,
) -> str:
    """Rewrite absolute inside-repo paths in copied pytest/test configs so log_file/addopts stay inside run_res."""
    candidates: list[str] = []
    valid_lex = _valid_repo_lex(repo_lex, repo_res)
    lex_cand = str(valid_lex) if valid_lex is not None else None
    for raw_p in (repo_raw_prefix, lex_cand, str(repo_res)):
        if raw_p:
            trimmed = raw_p.rstrip(os.sep)
            if trimmed and trimmed not in candidates:
                candidates.append(trimmed)
    home_str = str(Path.home()).rstrip(os.sep)
    for cand in list(candidates):
        if home_str and (cand == home_str or cand.startswith(home_str + os.sep)):
            tilde_form = "~" + cand[len(home_str):]
            if tilde_form not in candidates:
                candidates.append(tilde_form)
    # Longest prefixes first so symlink/raw prefixes match before shorter resolved prefixes.
    candidates.sort(key=len, reverse=True)
    out = text
    for prefix in candidates:
        pattern = re.compile(
            r'(?<![^\s"\'`,;:=\[\(\{])' + re.escape(prefix) + r'(?:/[^\s"\'`,;:=\]\)\}]+)?(?=$|[\s"\'`,;:=\]\)\}])'
        )
        out = pattern.sub(
            lambda m: _remap_single_path(
                m.group(0), repo_res, run_res, ignored_parts,
                preserve_ignored_bin=True, repo_lex=repo_lex, repo_raw_prefix=repo_raw_prefix,
            ),
            out,
        )
    return out


def _extract_explicit_config_files(cmd: list[str], work_res: Path) -> list[Path]:
    """Extract explicit pytest `-c <path>` / `--config-file=<path>` targets inside work_res."""
    start = _pytest_args_start(cmd)
    if start is None:
        return []
    out: list[Path] = []
    i = start
    while i < len(cmd):
        tok = cmd[i]
        if tok == "--":
            break
        raw_cfg: str | None = None
        if tok in ("-c", "--config-file") and i + 1 < len(cmd):
            raw_cfg = cmd[i + 1]
            i += 2
        elif tok.startswith(("-c=", "--config-file=")):
            raw_cfg = tok.split("=", 1)[1]
            i += 1
        elif tok.startswith("-c") and len(tok) > 2 and not tok.startswith("--"):
            raw_cfg = tok[2:]
            i += 1
        else:
            i += 1
            continue
        if raw_cfg:
            try:
                p = Path(raw_cfg)
                cand = (p if p.is_absolute() else (work_res / p)).resolve()
                if cand.is_file() and cand.is_relative_to(work_res):
                    out.append(cand)
            except OSError:
                pass
    return out


def sanitize_isolated_configs(
    work_dir: Path,
    repo_root: Path,
    *,
    repo_lex: Path | None = None,
    repo_raw_prefix: str | None = None,
    extra_configs: list[Path] | None = None,
) -> None:
    """Rewrite inside-repo paths in copied test config files (and internal symlinks) inside work_dir."""
    repo_res = repo_root.resolve()
    eff_lex = repo_lex if repo_lex is not None else Path(os.path.abspath(repo_root))
    work_res = work_dir.resolve()
    seen: set[Path] = set()

    def _sanitize_file(path: Path) -> None:
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            return
        if resolved in seen or not resolved.is_file() or not resolved.is_relative_to(work_res):
            return
        seen.add(resolved)
        try:
            raw = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return
        sanitized = _sanitize_config_text(
            raw, repo_res, work_res, COPY_IGNORE_DIRS,
            repo_lex=eff_lex, repo_raw_prefix=repo_raw_prefix,
        )
        if sanitized != raw:
            resolved.write_text(sanitized, encoding="utf-8")

    for root, dirs, names in os.walk(work_res):
        dirs[:] = [d for d in dirs if d not in COPY_IGNORE_DIRS and not (Path(root) / d).is_symlink()]
        for name in names:
            if name in TEST_CONFIG_NAMES:
                _sanitize_file(Path(root) / name)
    for cfg in extra_configs or ():
        _sanitize_file(cfg)


def stage_isolated_copy(
    src: Path,
    dst: Path,
    *,
    root_src: Path | None = None,
    root_dst: Path | None = None,
    repo_lex: Path | None = None,
    repo_raw_prefix: str | None = None,
    sanitize_configs: bool = True,
) -> None:
    """Copy src into dst with strict write isolation: skip caches/venvs, external symlinks, and remap test configs."""
    eff_lex = repo_lex if repo_lex is not None else Path(os.path.abspath(root_src or src))
    base_src = (root_src or src).resolve()
    dst.mkdir(parents=True, exist_ok=True)
    base_dst = (root_dst or dst).resolve()
    for entry in src.iterdir():
        name = entry.name
        if name in COPY_IGNORE_DIRS:
            continue
        target = dst / name
        if entry.is_symlink():
            try:
                resolved = entry.resolve(strict=True)
            except OSError:
                continue
            # Never create symlinks pointing outside the isolated copy (prevents writes into the live tree).
            if not resolved.is_relative_to(base_src):
                continue
            rel_target = resolved.relative_to(base_src)
            if set(rel_target.parts) & COPY_IGNORE_DIRS:
                continue
            os.symlink(os.path.relpath(base_dst / rel_target, dst.resolve()), target)
        elif entry.is_dir():
            stage_isolated_copy(entry, target, root_src=base_src, root_dst=base_dst, sanitize_configs=False)
        elif entry.is_file():
            shutil.copy2(entry, target)
    if sanitize_configs and root_src is None:
        sanitize_isolated_configs(base_dst, base_src, repo_lex=eff_lex, repo_raw_prefix=repo_raw_prefix)


def _remap_pythonpath(raw_pp: str, repo_root: Path, run_dir: Path) -> str:
    """Remap PYTHONPATH entries pointing inside repo_root to the isolated run_dir so tests import mutants, not live code."""
    remapped: list[str] = []
    repo_res = repo_root.resolve()
    run_res = run_dir.resolve()
    for entry in raw_pp.split(os.pathsep):
        if not entry:
            continue
        try:
            ep = Path(entry).expanduser().resolve()
            if ep == repo_res or ep.is_relative_to(repo_res):
                remapped.append(str((run_res / ep.relative_to(repo_res)).resolve()))
                continue
        except OSError:
            pass
        remapped.append(entry)
    return os.pathsep.join(remapped)


def _collect_isolated_import_roots(
    repo_res: Path, run_res: Path, cmd: list[str], *, path_env: str | None = None,
) -> list[str]:
    """Collect isolated import roots (remapped .pth editable entries, PEP 517 src/, and run_res) for PYTHONPATH."""
    roots: list[str] = []

    def _add(path: Path) -> None:
        s = str(path.resolve())
        if s not in roots and path.is_dir():
            roots.append(s)

    venv_dirs: list[Path] = [repo_res / ".venv", repo_res / "venv"]
    exec_idx = _find_exec_index(cmd)
    if exec_idx < len(cmd):
        raw_exe = cmd[exec_idx]
        try:
            if "/" not in raw_exe and not raw_exe.startswith("~"):
                found = shutil.which(raw_exe, path=path_env)
                exe_path = Path(found) if found else Path(raw_exe)
            else:
                exe_path = Path(raw_exe).expanduser()
                if not exe_path.is_absolute():
                    exe_path = repo_res / exe_path
            if exe_path.parent.name == "bin":
                venv_dirs.append(exe_path.parent.parent)
            res_exe = exe_path.resolve()
            if res_exe.parent.name == "bin":
                venv_dirs.append(res_exe.parent.parent)
        except OSError:
            pass

    seen_venvs: set[Path] = set()
    for vdir in venv_dirs:
        try:
            vres = vdir.resolve()
        except OSError:
            continue
        if vres in seen_venvs or not vres.is_dir():
            continue
        seen_venvs.add(vres)
        for pth in sorted(vres.glob("lib/python*/site-packages/*.pth")):
            try:
                lines = pth.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                continue
            for line in lines:
                stripped = line.strip()
                if not stripped or stripped.startswith(("#", "import ", "import\t")):
                    continue
                try:
                    target = Path(stripped)
                    target = (pth.parent / target).resolve() if not target.is_absolute() else target.resolve()
                except OSError:
                    continue
                if target == repo_res or target.is_relative_to(repo_res):
                    rel = target.relative_to(repo_res)
                    if not (set(rel.parts) & COPY_IGNORE_DIRS):
                        _add(run_res / rel)

    if (run_res / "src").is_dir() and not (run_res / "src" / "__init__.py").exists():
        _add(run_res / "src")
    _add(run_res)
    return roots


def _setup_runtime_hooks(run_tmp: Path) -> Path:
    """Materialize pre-allocated status files and copy statically checked runtime hooks into run_tmp/_hooks."""
    (run_tmp / "_pytest_status").write_bytes(b"00000 00000 00")
    (run_tmp / "_live_import_status").write_bytes(b"0")
    hook_dir = run_tmp / "_hooks"
    hook_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_HOOKS_SRC_DIR / "pytest_plugin.py", hook_dir / "_agents_mutate_plugin.py")
    shutil.copy2(_HOOKS_SRC_DIR / "sitecustomize_hook.py", hook_dir / "sitecustomize.py")
    return hook_dir


def _scan_python_invocation(cmd: list[str], exec_idx: int) -> tuple[bool, str | None, int | None, int | None]:
    """Scan Python CLI flags left-to-right (_PyOS_GetOpt semantics), returning (ignores_pp, mod, script_idx, args_start)."""
    if exec_idx >= len(cmd) or not Path(cmd[exec_idx]).name.startswith("python"):
        return False, None, None, None
    ignores_pp = False
    i = exec_idx + 1
    while i < len(cmd):
        tok = cmd[i]
        if tok == "--":
            return ignores_pp, None, (i + 1 if i + 1 < len(cmd) else None), (i + 2 if i + 1 < len(cmd) else None)
        if not tok.startswith("-") or tok == "-":
            return ignores_pp, None, i, i + 1
        if tok.startswith("--"):
            i += 2 if tok == "--check-hash-based-pycs" else 1
            continue
        consumed_next = False
        flags = tok[1:]
        for k, ch in enumerate(flags):
            if ch in ("E", "I", "S"):
                ignores_pp = True
            elif ch in ("W", "X"):
                # Remainder of token is option argument (e.g. -Wignore::ImportWarning); if none, next token is argument.
                if k + 1 == len(flags):
                    consumed_next = True
                break
            elif ch == "c":
                return ignores_pp, None, None, None
            elif ch == "m":
                tail = flags[k + 1:]
                if tail:
                    return ignores_pp, tail, None, i + 1
                return (
                    ignores_pp,
                    (cmd[i + 1] if i + 1 < len(cmd) else None),
                    None,
                    (i + 2 if i + 1 < len(cmd) else None),
                )
        i += 2 if consumed_next else 1
    return ignores_pp, None, None, None


def _python_ignores_pythonpath(cmd: list[str]) -> bool:
    """Return True if cmd directly invokes python with -E, -I, or -S (disabling PYTHONPATH or sitecustomize)."""
    return _scan_python_invocation(cmd, _find_exec_index(cmd))[0]


def _is_pytest_name(name: str) -> bool:
    return name in ("pytest", "py.test") or bool(re.fullmatch(r"pytest-\d+(?:\.\d+)*", name))


def _pytest_args_start(cmd: list[str], exec_idx: int | None = None) -> int | None:
    idx = _find_exec_index(cmd) if exec_idx is None else exec_idx
    if idx >= len(cmd):
        return None
    if _is_pytest_name(Path(cmd[idx]).name):
        return idx + 1
    _, mod_name, script_idx, args_start = _scan_python_invocation(cmd, idx)
    if mod_name == "pytest":
        return args_start
    if script_idx is not None and _is_pytest_name(Path(cmd[script_idx]).name):
        return args_start
    return None


_PROTECTED_ENV_VARS = frozenset({"PYTHONPATH", "PYTEST_PLUGINS"})


def _is_protected_env_var(var: str) -> bool:
    return var in _PROTECTED_ENV_VARS or var.startswith("_AGENTS_MUTATE_")


def _parse_cmd_wrappers(cmd: list[str]) -> tuple[int, bool, bool, str | None]:
    """Single-pass parser over leading env/timeout/KEY=val wrappers.

    Returns (exec_idx, has_timeout, timeout_preserve_status, bad_env_reason).
    """
    idx = 0
    has_timeout = False
    preserve_status = False
    bad_env: str | None = None
    while idx < len(cmd):
        tok = cmd[idx]
        name = Path(tok).name
        if name == "env":
            idx += 1
            while idx < len(cmd):
                t = cmd[idx]
                if t == "--":
                    idx += 1
                    break
                if t in ("-", "-i", "--ignore-environment"):
                    bad_env = bad_env or f"env {t}"
                    idx += 1
                    continue
                if t in ("-S", "--split-string") or t.startswith("--split-string="):
                    bad_env = bad_env or f"env {t}"
                    idx += 2 if (t in ("-S", "--split-string") and idx + 1 < len(cmd)) else 1
                    continue
                if t in ("-u", "--unset"):
                    var = cmd[idx + 1] if idx + 1 < len(cmd) else ""
                    if _is_protected_env_var(var):
                        bad_env = bad_env or f"env {t} {var}"
                    idx += 2 if idx + 1 < len(cmd) else 1
                    continue
                if t.startswith("--unset="):
                    var = t.split("=", 1)[1]
                    if _is_protected_env_var(var):
                        bad_env = bad_env or f"env {t}"
                    idx += 1
                    continue
                if t in ("-C", "--chdir"):
                    idx += 2 if idx + 1 < len(cmd) else 1
                    continue
                if t.startswith("--"):
                    idx += 1
                    continue
                if t.startswith("-") and len(t) > 1:
                    flags = t[1:]
                    consumed_next = False
                    for k, ch in enumerate(flags):
                        if ch == "i":
                            bad_env = bad_env or f"env {t}"
                        elif ch == "S":
                            bad_env = bad_env or f"env {t}"
                            if k + 1 == len(flags) and idx + 1 < len(cmd):
                                consumed_next = True
                            break
                        elif ch == "u":
                            var = flags[k + 1:] if k + 1 < len(flags) else (cmd[idx + 1] if idx + 1 < len(cmd) else "")
                            if _is_protected_env_var(var):
                                bad_env = bad_env or f"env -u {var}"
                            if k + 1 == len(flags) and idx + 1 < len(cmd):
                                consumed_next = True
                            break
                        elif ch == "C":
                            if k + 1 == len(flags) and idx + 1 < len(cmd):
                                consumed_next = True
                            break
                    idx += 2 if consumed_next else 1
                    continue
                if "=" in t:
                    key = t.split("=", 1)[0]
                    if key.startswith("_AGENTS_MUTATE_"):
                        bad_env = bad_env or f"env {key}=..."
                    idx += 1
                    continue
                break
            continue
        if name == "timeout":
            has_timeout = True
            idx += 1
            while idx < len(cmd) and cmd[idx].startswith("-"):
                t = cmd[idx]
                if t == "--preserve-status":
                    preserve_status = True
                idx += 2 if (t in ("-k", "-s", "--kill-after", "--signal") and idx + 1 < len(cmd)) else 1
            if idx < len(cmd):
                idx += 1  # skip duration argument
            continue
        if "=" in tok and not tok.startswith("-"):
            idx += 1
            continue
        break
    return idx, has_timeout, preserve_status, bad_env


def _find_exec_index(cmd: list[str]) -> int:
    """Return argv index of the real test executable (skipping env/timeout wrappers and leading KEY=val)."""
    return _parse_cmd_wrappers(cmd)[0]


def _timeout_wrapper_info(cmd: list[str]) -> tuple[bool, bool]:
    """Return (has_timeout_wrapper, preserve_status_flag) for GNU `timeout` wrappers."""
    _, has_to, preserve, _ = _parse_cmd_wrappers(cmd)
    return has_to, preserve


def _remap_single_path(
    raw: str, repo_res: Path, run_res: Path, ignored_parts: frozenset[str],
    *, preserve_ignored: bool = False, preserve_ignored_bin: bool = False,
    repo_lex: Path | None = None, repo_raw_prefix: str | None = None,
) -> str:
    if not raw:
        return raw
    # Handle composite `format:/abs/path` option values (e.g. pytest-cov `--cov-report=xml:/repo/cov.xml`).
    if not raw.startswith(("/", "~")) and ":" in raw:
        prefix, rest = raw.split(":", 1)
        if re.fullmatch(r"[A-Za-z0-9_.-]+", prefix) and rest.startswith(("/", "~")):
            remapped_rest = _remap_single_path(
                rest, repo_res, run_res, ignored_parts, repo_lex=repo_lex, repo_raw_prefix=repo_raw_prefix,
            )
            return f"{prefix}:{remapped_rest}"
    if not raw.startswith(("/", "~")):
        # Resolve relative project-venv executables (e.g. `.venv/bin/pytest`) against repo_res so cwd=run_dir finds them.
        if (preserve_ignored or preserve_ignored_bin) and "/" in raw:
            try:
                rel_p = Path(raw)
                if not rel_p.is_absolute() and (set(rel_p.parts) & ignored_parts):
                    cand = repo_res / rel_p
                    if cand.exists() and (preserve_ignored or "bin" in rel_p.parts):
                        return str(cand.absolute())
            except OSError:
                pass
        return raw
    # Check lexical inside-repo membership BEFORE resolving symlinks so `<repo>/reports/cov.xml`
    # (including `--repo alias/..` + `--junitxml=.../alias/../reports/j.xml`) stays isolated inside run_dir.
    rel: Path | None = None
    raw_exp = os.path.expanduser(raw)
    if repo_raw_prefix:
        trimmed_raw = raw_exp.rstrip(os.sep) or os.sep
        if trimmed_raw == repo_raw_prefix:
            rel = Path(".")
        elif raw_exp.startswith(repo_raw_prefix + os.sep):
            suffix = raw_exp[len(repo_raw_prefix) + 1:].lstrip(os.sep)
            norm_suf = os.path.normpath(suffix) if suffix else "."
            if norm_suf != ".." and not norm_suf.startswith((".." + os.sep, os.sep)):
                rel = Path(norm_suf)
    if rel is None:
        p_lex = Path(os.path.abspath(raw_exp))
        bases: list[Path] = [repo_res]
        valid_lex = _valid_repo_lex(repo_lex, repo_res)
        if valid_lex is not None:
            bases.append(valid_lex)
        for base in bases:
            if p_lex == base or p_lex.is_relative_to(base):
                rel = p_lex.relative_to(base)
                break
    if rel is None:
        try:
            p_res = Path(raw_exp).resolve()
            if p_res == repo_res or p_res.is_relative_to(repo_res):
                rel = p_res.relative_to(repo_res)
        except OSError:
            return raw
    if rel is not None:
        # Preserve ignored runtime/venv executables (e.g. .venv/bin/python or `python -B .venv/bin/pytest`),
        # never data/output paths like --junitxml=<repo>/.cache/junit.xml which must stay isolated in run_dir.
        if set(rel.parts) & ignored_parts:
            if preserve_ignored or (preserve_ignored_bin and "bin" in rel.parts):
                return raw
        return str(run_res / rel)
    return raw


def _remap_pytest_addopts(
    raw_opts: str, repo_res: Path, run_res: Path,
    *, repo_lex: Path | None = None, repo_raw_prefix: str | None = None,
) -> str:
    try:
        return shlex.join(
            _remap_cmd_paths(
                shlex.split(raw_opts), repo_res, run_res,
                repo_lex=repo_lex, repo_raw_prefix=repo_raw_prefix, preserve_exec=False,
            )
        )
    except ValueError:
        return raw_opts


def _remap_kv_value(
    key: str, val: str, repo_res: Path, run_res: Path, ignored_parts: frozenset[str],
    *, repo_lex: Path, repo_raw_prefix: str | None, allow_pythonpath: bool = False,
) -> str:
    k_clean = key.strip()
    lead = val[:len(val) - len(val.lstrip())]
    body = val.lstrip()
    if allow_pythonpath and k_clean == "PYTHONPATH":
        remapped = _remap_pythonpath(body, repo_res, run_res)
    elif k_clean in ("PYTEST_ADDOPTS", "addopts"):
        remapped = _remap_pytest_addopts(body, repo_res, run_res, repo_lex=repo_lex, repo_raw_prefix=repo_raw_prefix)
    else:
        remapped = _remap_single_path(body, repo_res, run_res, ignored_parts, repo_lex=repo_lex, repo_raw_prefix=repo_raw_prefix)
    return f"{key}={lead}{remapped}"


def _remap_cmd_paths(
    cmd: list[str], repo_root: Path, run_dir: Path,
    *, repo_lex: Path | None = None, repo_raw_prefix: str | None = None, preserve_exec: bool = True,
) -> list[str]:
    """Remap inside-repo paths in test_cmd while preserving ignored runtime/venv executables."""
    repo_res = repo_root.resolve()
    eff_lex = repo_lex if repo_lex is not None else Path(os.path.abspath(repo_root))
    run_res = run_dir.resolve()
    exec_idx = _find_exec_index(cmd) if preserve_exec else -1
    _, _, py_script_idx, _ = _scan_python_invocation(cmd, exec_idx) if preserve_exec else (False, None, None, None)
    pytest_start = _pytest_args_start(cmd) if preserve_exec else 0
    out: list[str] = []
    in_env_opts = False
    for idx, tok in enumerate(cmd):
        if not tok:
            out.append(tok)
            continue
        if preserve_exec and idx < exec_idx:
            tname = Path(tok).name
            if tname == "env":
                in_env_opts = True
                out.append(tok)
                continue
            if tok == "--" or tname == "timeout":
                in_env_opts = False
            elif in_env_opts and tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                flags = tok[1:]
                remapped_env_c = None
                for k, ch in enumerate(flags):
                    if ch in ("u", "S"):
                        break
                    if ch == "C" and k + 1 < len(flags):
                        dir_part = flags[k + 1:]
                        remapped_dir = _remap_single_path(
                            dir_part, repo_res, run_res, COPY_IGNORE_DIRS,
                            repo_lex=eff_lex, repo_raw_prefix=repo_raw_prefix,
                        )
                        remapped_env_c = f"-{flags[:k + 1]}{remapped_dir}"
                        break
                if remapped_env_c is not None:
                    out.append(remapped_env_c)
                    continue
        if tok.startswith("-") and "=" in tok:
            if tok.startswith("-o") and not tok.startswith(("-o=", "--")):
                flag, val, sep = "-o", tok[2:], ""
            else:
                flag, val = tok.split("=", 1)
                sep = "="
            if flag in ("-o", "--override-ini") and "=" in val and re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*=", val):
                ini_k, ini_v = val.split("=", 1)
                out.append(f"{flag}{sep}{_remap_kv_value(ini_k, ini_v, repo_res, run_res, COPY_IGNORE_DIRS, repo_lex=eff_lex, repo_raw_prefix=repo_raw_prefix)}")
            else:
                out.append(f"{flag}{sep}{_remap_single_path(val, repo_res, run_res, COPY_IGNORE_DIRS, repo_lex=eff_lex, repo_raw_prefix=repo_raw_prefix)}")
            continue
        if (
            pytest_start is not None
            and idx >= pytest_start
            and tok.startswith("-c")
            and len(tok) > 2
            and not tok.startswith("--")
        ):
            out.append(
                f"-c{_remap_single_path(tok[2:], repo_res, run_res, COPY_IGNORE_DIRS, repo_lex=eff_lex, repo_raw_prefix=repo_raw_prefix)}"
            )
            continue
        if tok.startswith("-"):
            out.append(tok)
            continue
        if "=" in tok and re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*=", tok):
            key, val = tok.split("=", 1)
            out.append(_remap_kv_value(key, val, repo_res, run_res, COPY_IGNORE_DIRS, repo_lex=eff_lex, repo_raw_prefix=repo_raw_prefix, allow_pythonpath=True))
            continue
        out.append(
            _remap_single_path(
                tok, repo_res, run_res, COPY_IGNORE_DIRS,
                preserve_ignored=(idx == exec_idx),
                preserve_ignored_bin=(py_script_idx is not None and idx == py_script_idx),
                repo_lex=eff_lex,
                repo_raw_prefix=repo_raw_prefix,
            )
        )
    return out
