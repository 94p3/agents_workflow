"""Git repository inspection, manifest parsing, worktree fingerprinting, and dirty-tree snapshots."""

from contextlib import contextmanager
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
import time

from . import rt
from .constants import (
    CHECK_ID,
    HEAD_ERROR,
    HEAD_UNBORN,
    HOOK_BASELINE_BUDGET_SEC,
    MANIFEST,
    MAX_CONTROL_BYTES,
    MAX_GIT_OUTPUT,
    MAX_SCAN_BYTES,
    MAX_SUBMODULE_DEPTH,
    SNAPSHOT_FAILED_SENTINEL,
    NotVerified,
    sha,
)


def check_environment():
    return {
        name: value for name, value in os.environ.items()
        if not name.startswith('GIT_') and name != 'PYTHONOPTIMIZE'
    }


def _reset_sigchld():
    """Restore SIGCHLD to SIG_DFL so inherited SIG_IGN never causes waitpid ECHILD -> rc=0."""
    if hasattr(signal, 'SIGCHLD'):
        try:
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        except (ValueError, OSError):
            pass


def git(directory, *arguments, allowed=(0,), timeout=4):
    _reset_sigchld()
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(
                ['/usr/bin/git', '--no-optional-locks', '-c', 'core.fsmonitor=false', '-C', str(directory), *arguments],
                stdout=output, stderr=subprocess.DEVNULL, timeout=timeout, env=check_environment(),
            )
        except subprocess.SubprocessError as error:
            raise NotVerified('Превышено время ожидания или ошибка запуска Git.') from error
        if result.returncode not in allowed:
            raise NotVerified('Не удалось прочитать состояние Git.')
        if output.tell() > MAX_GIT_OUTPUT:
            raise NotVerified('Список файлов превышает предел проверки.')
        output.seek(0)
        return output.read()


def repository(cwd, *, timeout=4):
    raw = os.fsdecode(git(cwd, 'rev-parse', '--show-toplevel', timeout=timeout)).rstrip('\r\n')
    if not raw:
        raise NotVerified('Не удалось определить корень Git-репозитория.')
    return Path(raw).resolve()


def _path_variants(path):
    """Return [resolved, lexical] unique Path variants so external symlinks into repos are always caught."""
    variants = []
    try:
        expanded = Path(path).expanduser()
    except (OSError, TypeError, ValueError):
        return variants
    try:
        resolved = expanded.resolve()
        variants.append(resolved)
    except OSError:
        pass
    if expanded not in variants:
        variants.append(expanded)
    return variants


def _probe_dir_for_variant(variant):
    """Return enclosing directory for variant without following a final symlink into another tree."""
    probe = variant.parent if (variant.is_symlink() or not variant.is_dir()) else variant
    while (not probe.exists() or probe.is_symlink()) and probe != probe.parent:
        probe = probe.parent
    return probe


_PROBE_CACHE = None
_PROBE_DEADLINE = None


@contextmanager
def scoped_repo_probe_cache(budget_seconds=5.0):
    """Cache confirmed Git roots (including errors) and enforce a shared probe deadline within one hook event."""
    global _PROBE_CACHE, _PROBE_DEADLINE
    prev_cache, prev_deadline = _PROBE_CACHE, _PROBE_DEADLINE
    new_deadline = time.monotonic() + float(budget_seconds)
    _PROBE_CACHE = prev_cache if prev_cache is not None else {}
    _PROBE_DEADLINE = min(prev_deadline, new_deadline) if prev_deadline is not None else new_deadline
    try:
        yield
    finally:
        _PROBE_CACHE, _PROBE_DEADLINE = prev_cache, prev_deadline


def try_repository(path, *, timeout=4, deadline=None):
    """Return resolved Git toplevel for path (file or dir), following symlinks cleanly, or None."""
    eff_timeout = 4 if timeout is None else timeout
    for variant in _path_variants(path):
        step_timeout = eff_timeout
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0.1:
                return None
            step_timeout = min(eff_timeout, rem)
        try:
            probe = _probe_dir_for_variant(variant)
            if not probe.is_dir():
                continue
            return repository(probe, timeout=step_timeout)
        except (NotVerified, OSError, subprocess.SubprocessError):
            continue
    return None


def confirm_repo_root(parent):
    """Confirm parent is its own Git root; fail closed on local .git errors and reuse per-event probe cache/deadline."""
    if _PROBE_CACHE is not None and parent in _PROBE_CACHE:
        cached = _PROBE_CACHE[parent]
        if isinstance(cached, BaseException):
            raise cached
        return cached
    eff_timeout = 4.0
    if _PROBE_DEADLINE is not None:
        rem = _PROBE_DEADLINE - time.monotonic()
        if rem <= 0.1:
            err = NotVerified('Исчерпан бюджет времени проверки корня Git.')
            if _PROBE_CACHE is not None:
                _PROBE_CACHE[parent] = err
            raise err
        eff_timeout = min(4.0, rem)
    repo = try_repository(parent, timeout=eff_timeout, deadline=_PROBE_DEADLINE)
    if repo == parent:
        if _PROBE_CACHE is not None:
            _PROBE_CACHE[parent] = parent
        return parent
    if os.path.lexists(parent / '.git'):
        err = NotVerified('Не удалось подтвердить корень Git при проверке manifest.')
        if _PROBE_CACHE is not None:
            _PROBE_CACHE[parent] = err
        raise err
    if _PROBE_CACHE is not None:
        _PROBE_CACHE[parent] = None
    return None


def find_manifest_root(path, *, follow_final=True):
    """Find enclosing Git worktree root containing MANIFEST (ignores stray non-root samples; fails closed on git errors)."""
    if follow_final:
        variants = _path_variants(path)
    else:
        try:
            variants = [Path(path).expanduser()]
        except (OSError, TypeError, ValueError):
            variants = []
    for variant in variants:
        try:
            probe = _probe_dir_for_variant(variant)
            probe = probe.resolve()
            for parent in (probe, *probe.parents):
                if os.path.lexists(parent / MANIFEST):
                    confirmed = confirm_repo_root(parent)
                    if confirmed is not None:
                        return confirmed
        except OSError:
            continue
    return None


def changed_repo_status(root, *, timeout=4):
    """Return dict {repo_relative_str: status_xy_str} via git status --porcelain=v1 -z -uall --ignore-submodules=none."""
    raw = git(root, 'status', '--porcelain=v1', '-z', '-uall', '--ignore-submodules=none', timeout=timeout)
    statuses = {}
    entries = raw.split(b'\0')
    idx = 0
    while idx < len(entries):
        entry = entries[idx]
        idx += 1
        if len(entry) < 4:
            continue
        status_xy = os.fsdecode(entry[:2])
        rel = os.fsdecode(entry[3:])
        statuses[rel] = status_xy
        if status_xy[0] in ('R', 'C') or status_xy[1] in ('R', 'C'):
            if idx < len(entries) and entries[idx]:
                statuses[os.fsdecode(entries[idx])] = status_xy
            idx += 1
    return statuses


def _read_bounded(path, max_bytes):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise NotVerified(f'{path.name} должен быть обычным файлом.')
            if opened.st_size > max_bytes:
                raise NotVerified(f'{path.name} превышает предел размера.')
            raw = stream.read(max_bytes + 1)
    except OSError as error:
        raise NotVerified(f'{path.name} должен быть доступным обычным файлом.') from error
    if len(raw) > max_bytes:
        raise NotVerified(f'{path.name} превышает предел размера.')
    return raw


def read_control(path):
    return _read_bounded(path, MAX_CONTROL_BYTES)


def _reject_duplicate_json_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise NotVerified(f'Дублирующийся ключ JSON: {key}')
        obj[key] = value
    return obj


def parse_quota_stop(data):
    """Validate optional quota_stop mapping (when present, must be a dict of finite numbers in (0, 100])."""
    if 'quota_stop' not in data:
        return {}
    quota_stop = data['quota_stop']
    if (not isinstance(quota_stop, dict)
            or not set(quota_stop).issubset({'five_hour', 'week', 'monthly'})
            or any(
                type(v) not in (int, float) or not math.isfinite(v) or not 0 < float(v) <= 100
                for v in quota_stop.values()
            )):
        raise NotVerified(
            'Поле quota_stop должно содержать числовые пороги (0, 100] для five_hour/week/monthly.'
        )
    return {k: float(v) for k, v in quota_stop.items()}


def parse_manifest(raw):
    """Single canonical validator for .quality-harness.json bytes returning (checks, manual)."""
    data = json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)
    if not isinstance(data, dict):
        raise NotVerified('Manifest должен быть объектом JSON.')
    task = data.get('task')
    if not isinstance(task, str) or not task.strip():
        raise NotVerified('Укажите задачу и редакцию требований в поле task.')
    checks = data['checks']
    manual = data.get('manual', [])
    req_results = data.get('require_results_review', False)
    if type(req_results) is not bool:
        raise NotVerified('Поле require_results_review должно быть логическим (true/false).')
    parse_quota_stop(data)
    if (not isinstance(manual, list)
            or not all(isinstance(key, str) and CHECK_ID.fullmatch(key) for key in manual)
            or len(set(manual)) != len(manual)):
        raise NotVerified('Список manual должен содержать уникальные ID ручных проверок.')
    if not isinstance(checks, list) or not (checks or manual):
        raise NotVerified('Укажите автоматическую или ручную проверку.')
    ids = set()
    for check in checks:
        if not isinstance(check, dict) or 'id' not in check or 'argv' not in check:
            raise NotVerified('Ошибка в ID, точных argv или timeout проверки.')
        key, argv, timeout = check['id'], check['argv'], check.get('timeout', 120)
        if (not isinstance(key, str) or not CHECK_ID.fullmatch(key) or key in ids
                or not isinstance(argv, list) or not argv or not all(isinstance(arg, str) and '\0' not in arg for arg in argv)
                or not Path(argv[0]).is_absolute() or type(timeout) is not int or not 1 <= timeout <= 1200):
            raise NotVerified('Ошибка в ID, точных argv или timeout проверки.')
        ids.add(key)
    return checks, manual


def settings(root):
    raw = read_control(root / MANIFEST)
    checks, manual = parse_manifest(raw)
    return raw, checks, manual


def manifest_requires_results_review(raw):
    """Return True when manifest explicitly requires a stage=results review (stand, hardware, or real UI)."""
    data = json.loads(raw)
    return bool(data.get('require_results_review', False))


def _check_no_symlink_parents(root, path, checked_parents):
    """Ensure every intermediate directory between root and path is inside root and not a symlink."""
    parent = path.parent
    while parent != root and parent not in checked_parents:
        if not parent.is_relative_to(root) or parent.is_symlink():
            raise NotVerified('Каталог внутри снимка заменён ссылкой.')
        checked_parents.add(parent)
        parent = parent.parent


def _hash_regular_file(path, budget, deadline):
    """Stream-hash a regular file without following symlinks, debiting shared byte budget[0] under deadline."""
    content = hashlib.sha256()
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_size > budget[0]:
                raise NotVerified('Размер снимка превышает предел проверки.')
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                budget[0] -= len(block)
                if budget[0] < 0 or (deadline is not None and time.monotonic() >= deadline):
                    raise NotVerified('Исчерпан предел времени или размера снимка.')
                content.update(block)
    except OSError as error:
        raise NotVerified(f'Не удалось прочитать файл снимка: {path.name}') from error
    return content.digest()


def _git_timeout_for(deadline):
    if deadline is None:
        return 4.0
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise NotVerified('Исчерпан бюджет времени проверки снимка.')
    return min(4.0, max(0.25, rem))


def _walk_repo_digest(root, deadline, depth, *, budget=None):
    """Single canonical recursive tree walker: hashes file bytes when budget is set, else fast lstat metadata."""
    if depth > MAX_SUBMODULE_DEPTH:
        raise NotVerified('Превышена глубина вложенных подмодулей.')
    result = hashlib.sha256()

    def add(data):
        result.update(len(data).to_bytes(8, 'big'))
        result.update(data)

    head_ref = 'HEAD^{commit}' if depth > 0 else 'HEAD'
    head_allowed = (0,) if depth > 0 else (0, 1)
    add(git(root, 'rev-parse', '--verify', '--quiet', head_ref, allowed=head_allowed, timeout=_git_timeout_for(deadline)))
    index = git(root, 'ls-files', '--stage', '-z', timeout=_git_timeout_for(deadline))
    add(index)
    submodules = {}
    for record in index.split(b'\0'):
        if record.startswith(b'160000 ') and b'\t' in record:
            meta, sub_name = record.split(b'\t', 1)
            submodules[sub_name] = meta
    names = git(root, 'ls-files', '--cached', '--others', '--exclude-standard', '-z', timeout=_git_timeout_for(deadline))
    name_set = set(names.split(b'\0')) - {b''}
    if depth == 0 and os.path.lexists(root / MANIFEST):
        name_set.add(os.fsencode(MANIFEST))
    checked_parents = set()
    for name in sorted(name_set):
        if deadline is not None and time.monotonic() >= deadline:
            raise NotVerified('Не удалось быстро зафиксировать снимок этого дерева.')
        add(name)
        path = root / os.fsdecode(name)
        _check_no_symlink_parents(root, path, checked_parents)
        if name in submodules:
            if path.is_symlink() or not path.is_dir():
                raise NotVerified('Подмодуль не инициализирован или повреждён.')
            sub_resolved = path.resolve()
            if not sub_resolved.is_relative_to(root) or repository(sub_resolved, timeout=_git_timeout_for(deadline)) != sub_resolved:
                raise NotVerified('Подмодуль не инициализирован (отсутствует собственный корень Git).')
            add(b'submodule')
            add(submodules[name])
            add(_walk_repo_digest(sub_resolved, deadline, depth + 1, budget=budget).encode())
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            add(b'missing')
            continue
        add(str(info.st_mode).encode())
        if stat.S_ISLNK(info.st_mode):
            if budget is None:
                add(f'L:{info.st_ctime_ns}:'.encode() + os.fsencode(os.readlink(path)))
            else:
                add(os.fsencode(os.readlink(path)))
        elif stat.S_ISREG(info.st_mode):
            if budget is None:
                add(f'F:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}:{info.st_ino}'.encode())
            else:
                add(_hash_regular_file(path, budget, deadline))
        else:
            raise NotVerified('Снимок содержит специальный файл или вложенную рабочую копию.')
    return result.hexdigest()


def _fingerprint_tree(root, deadline, budget, depth):
    return _walk_repo_digest(root, deadline, depth, budget=budget)


def _tree_stat_digest(root, deadline, depth=0):
    """Fast metadata digest (HEAD, index, parent-symlink checks, and per-file lstat) for Phase-2 Stop recheck."""
    return _walk_repo_digest(root, deadline, depth, budget=None)


def fingerprint(root, *, budget_seconds=8.0):
    max_scan = rt('MAX_SCAN_BYTES', MAX_SCAN_BYTES)
    return _fingerprint_tree(root, time.monotonic() + budget_seconds, [max_scan], 0)


def _current_head(root, *, timeout=4):
    """Return commit SHA, HEAD_UNBORN when repo has no commits yet, or HEAD_ERROR on git failure."""
    try:
        out = os.fsdecode(git(root, 'rev-parse', '--verify', '--quiet', 'HEAD', allowed=(0, 1), timeout=timeout)).strip()
        return out if out else HEAD_UNBORN
    except (NotVerified, OSError):
        return HEAD_ERROR


def _dirty_file_snapshot(root, deadline=None):
    """Map each dirty/untracked path to [status_xy, index_meta, mode, digest] under one shared byte budget."""
    statuses = changed_repo_status(root, timeout=_git_timeout_for(deadline))
    if MANIFEST not in statuses and os.path.lexists(root / MANIFEST) and _is_git_ignored(root, MANIFEST, deadline):
        statuses[MANIFEST] = '!!'
    if not statuses:
        return {}
    index_meta = {}
    for entry in git(root, 'ls-files', '--stage', '-z', timeout=_git_timeout_for(deadline)).split(b'\0'):
        if b'\t' in entry:
            meta, name = entry.split(b'\t', 1)
            index_meta[os.fsdecode(name)] = os.fsdecode(meta)
    snap = {}
    budget = [rt('MAX_SCAN_BYTES', MAX_SCAN_BYTES)]
    checked_parents = set()
    for rel, status_xy in statuses.items():
        if deadline is not None and time.monotonic() >= deadline:
            raise NotVerified('Исчерпан бюджет времени снимка изменений.')
        full = root / rel
        _check_no_symlink_parents(root, full, checked_parents)
        idx_val = index_meta.get(rel, '')
        try:
            info = full.lstat()
        except FileNotFoundError:
            snap[rel] = [status_xy, idx_val, 'missing', '']
            continue
        mode_str = oct(stat.S_IMODE(info.st_mode))
        if idx_val.startswith('160000 ') and stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            sub_deadline = deadline if deadline is not None else (time.monotonic() + 2.0)
            # Fail closed on submodule fingerprint timeout/error so two unreadable snapshots never compare equal.
            sub_fp = _fingerprint_tree(full.resolve(), sub_deadline, budget, 1)
            snap[rel] = [status_xy, idx_val, mode_str, 'submodule:' + sub_fp]
            continue
        if stat.S_ISLNK(info.st_mode):
            snap[rel] = [status_xy, idx_val, mode_str, 'link:' + os.readlink(full)]
        elif stat.S_ISREG(info.st_mode):
            snap[rel] = [status_xy, idx_val, mode_str, _hash_regular_file(full, budget, deadline).hex()]
        else:
            raise NotVerified(f'Неподдерживаемый тип файла в снимке: {rel}')
    return snap


def _stat_touched_since(path, fs_threshold):
    """Return True if path exists and has mtime or ctime >= fs_threshold; fail closed on non-ENOENT OSError."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return max(info.st_mtime, info.st_ctime) >= fs_threshold


def _is_git_ignored(root, rel, deadline):
    """Return True iff repo-relative path rel is matched by .gitignore rules."""
    out = git(root, 'check-ignore', '--', rel, allowed=(0, 1), timeout=_git_timeout_for(deadline))
    return bool(out.strip())


def _git_metadata_mutated_since(root, fs_threshold, git_threshold, deadline):
    """Check HEAD state, reflog, commit timestamp, git metadata files, packed-refs, and active symref target."""
    head_val = _current_head(root, timeout=_git_timeout_for(deadline))
    if head_val == HEAD_ERROR:
        return True
    if head_val != HEAD_UNBORN:
        reflog_out = os.fsdecode(
            git(root, 'log', '-g', '-1', '--date=unix', '--format=%gd', 'HEAD', allowed=(0, 1), timeout=_git_timeout_for(deadline))
        ).strip()
        if reflog_out:
            match = re.search(r'@\{(\d+)\}', reflog_out)
            if not match or float(match.group(1)) >= git_threshold:
                return True
        commit_out = os.fsdecode(
            git(root, 'log', '-1', '--format=%ct', 'HEAD', allowed=(0, 1), timeout=_git_timeout_for(deadline))
        ).strip()
        if commit_out and float(commit_out) >= git_threshold:
            return True

    git_dir_raw = os.fsdecode(git(root, 'rev-parse', '--git-dir', timeout=_git_timeout_for(deadline))).strip()
    common_raw = os.fsdecode(git(root, 'rev-parse', '--git-common-dir', timeout=_git_timeout_for(deadline))).strip()
    git_dir = Path(git_dir_raw) if Path(git_dir_raw).is_absolute() else (root / git_dir_raw)
    common_dir = Path(common_raw) if Path(common_raw).is_absolute() else (root / common_raw)

    for rel_meta in ('HEAD', 'index', 'logs/HEAD', 'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'REBASE_HEAD', 'rebase-merge', 'rebase-apply'):
        if _stat_touched_since(git_dir / rel_meta, fs_threshold):
            return True
    if _stat_touched_since(common_dir / 'packed-refs', fs_threshold):
        return True

    head_path = git_dir / 'HEAD'
    if head_path.exists():
        head_text = read_control(head_path).decode('utf-8', errors='replace').strip()
        if head_text.startswith('ref:'):
            symref = head_text[4:].strip()
            if symref and not Path(symref).is_absolute() and '..' not in Path(symref).parts:
                common_res = common_dir.resolve()
                target_ref = common_dir / symref
                if not target_ref.resolve().is_relative_to(common_res):
                    return True
                sym_log_raw = os.fsdecode(
                    git(root, 'rev-parse', '--git-path', f'logs/{symref}', timeout=_git_timeout_for(deadline))
                ).strip()
                sym_log = Path(sym_log_raw) if Path(sym_log_raw).is_absolute() else (root / sym_log_raw)
                if _stat_touched_since(target_ref, fs_threshold) or _stat_touched_since(sym_log, fs_threshold):
                    return True
    return False


def _escape_git_glob(text):
    """Escape wildmatch metacharacters in a repo-relative path for Git :(exclude,glob) pathspecs."""
    out = []
    for ch in text:
        if ch in '*?[':
            out.append(f'[{ch}]')
        elif ch == '\\':
            out.append('\\\\')
        else:
            out.append(ch)
    return ''.join(out)


def _registered_submodule_roots(root, norm_targets, deadline):
    """Return Path roots for registered 160000 gitlink submodules matching targets/ancestors (O(targets), Git 2.0+, Py3.9+)."""
    by_depth = {}
    seen_rels = set()
    for tp in norm_targets:
        if tp == root or not tp.is_relative_to(root):
            continue
        probe = tp
        while probe != root and probe != probe.parent:
            rel = str(probe.relative_to(root))
            if rel not in seen_rels:
                seen_rels.add(rel)
                by_depth.setdefault(rel.count('/') + 1, []).append((rel, probe))
            probe = probe.parent
    if not by_depth:
        return set()
    submodules = set()
    chunk_size = 64
    for depth_items in by_depth.values():
        for offset in range(0, len(depth_items), chunk_size):
            batch = depth_items[offset:offset + chunk_size]
            rel_to_probe = dict(batch)
            specs = []
            for rel, _ in batch:
                specs.append(':(literal)' + rel)
                escaped = _escape_git_glob(rel)
                specs.append(f':(exclude,glob){escaped}/*')
                specs.append(f':(exclude,glob){escaped}/**')
            raw = git(root, 'ls-files', '--stage', '-z', '--', *specs, timeout=_git_timeout_for(deadline))
            for record in raw.split(b'\0'):
                if record.startswith(b'160000 ') and b'\t' in record:
                    _, raw_name = record.split(b'\t', 1)
                    probe = rel_to_probe.get(os.fsdecode(raw_name))
                    if probe is not None:
                        submodules.add(probe)
    return submodules


def _uninitialized_dir_mutated_since(full, dir_info, fs_threshold, deadline, *, max_entries=512):
    """Check whether an uninitialized 160000 submodule dir (empty or with pre-existing files) mutated since fs_threshold."""
    if max(dir_info.st_mtime, dir_info.st_ctime) >= fs_threshold:
        return True
    stack = [full]
    scanned = 0
    while stack:
        if time.monotonic() >= deadline:
            return True
        cur = stack.pop()
        with os.scandir(cur) as it:
            for entry in it:
                scanned += 1
                if scanned > max_entries or time.monotonic() >= deadline:
                    return True
                st = entry.stat(follow_symlinks=False)
                if max(st.st_mtime, st.st_ctime) >= fs_threshold:
                    return True
                if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                    stack.append(Path(entry.path))
    return False


def _is_inside_nested_git(root, path, submodule_roots=()):
    """Return True if path lies strictly inside a nested Git repository or registered 160000 submodule below root."""
    probe = path.parent
    while probe != root and probe != probe.parent:
        if probe in submodule_roots or (probe / '.git').exists():
            return True
        probe = probe.parent
    return False


def _target_paths_mutated_since(root, norm_targets, fs_threshold, deadline, submodule_roots=()):
    """Check explicit non-ignored command target paths (deferring nested-submodule paths and ignoring root cache noise)."""
    for tp in norm_targets:
        if time.monotonic() >= deadline:
            return True
        if tp == root or not tp.is_relative_to(root):
            continue
        if tp in submodule_roots or _is_inside_nested_git(root, tp, submodule_roots):
            continue
        if not tp.is_symlink() and tp.is_dir() and os.path.lexists(tp / '.git'):
            continue
        rel = str(tp.relative_to(root))
        if rel != MANIFEST and _is_git_ignored(root, rel, deadline):
            continue
        try:
            info = tp.lstat()
        except FileNotFoundError:
            anc = tp.parent
            while anc != root and not anc.exists():
                anc = anc.parent
            if _stat_touched_since(anc, fs_threshold):
                return True
            continue
        if stat.S_ISDIR(info.st_mode):
            continue
        if max(info.st_mtime, info.st_ctime) >= fs_threshold:
            return True
    return False


def _glob_parts_match(path_parts, pat_parts):
    """Segment-wise glob match supporting *?[] per segment and ** across zero or more segments."""
    if '**' not in pat_parts:
        if len(path_parts) != len(pat_parts):
            return False
        for idx, pat_seg in enumerate(pat_parts):
            if not fnmatch.fnmatchcase(path_parts[idx], pat_seg):
                return False
        return True
    dp = [False] * (len(path_parts) + 1)
    dp[0] = True
    for pat_seg in pat_parts:
        if pat_seg == '**':
            for j in range(1, len(path_parts) + 1):
                dp[j] = dp[j] or dp[j - 1]
        else:
            nxt = [False] * (len(path_parts) + 1)
            for j in range(len(path_parts)):
                if dp[j] and fnmatch.fnmatchcase(path_parts[j], pat_seg):
                    nxt[j + 1] = True
            dp = nxt
    return dp[-1]


def _glob_matches_path_or_ancestor(path_str, pattern_str):
    """Return True if pattern_str matches path_str or any directory ancestor of path_str."""
    p_parts = [s for s in os.path.normpath(path_str).split('/') if s]
    pat_parts = [s for s in os.path.normpath(pattern_str).split('/') if s]
    if not p_parts or not pat_parts:
        return False
    if _glob_parts_match(p_parts, pat_parts):
        return True
    if '**' not in pat_parts and len(pat_parts) < len(p_parts):
        return _glob_parts_match(p_parts[:len(pat_parts)], pat_parts)
    if '**' in pat_parts:
        for cut in range(1, len(p_parts)):
            if _glob_parts_match(p_parts[:cut], pat_parts):
                return True
    return False


def _extra_repo_mutated_since_turn(root, turn_started_at, *, _depth=0, deadline=None, target_paths=()):
    """Check whether an unbaselined extra_repo mutated at/after turn start (metadata, target paths, tracked/untracked files, submodules)."""
    if not turn_started_at or _depth > MAX_SUBMODULE_DEPTH:
        return True
    if deadline is None:
        deadline = time.monotonic() + rt('HOOK_BASELINE_BUDGET_SEC', HOOK_BASELINE_BUDGET_SEC)
    try:
        if time.monotonic() >= deadline:
            return True
        if any(tp is None for tp in target_paths):
            return True
        git_threshold = math.floor(float(turn_started_at)) - 1
        fs_threshold = float(turn_started_at) - 0.1
        if _git_metadata_mutated_since(root, fs_threshold, git_threshold, deadline):
            return True
        norm_targets = []
        glob_patterns = []
        for tp in target_paths:
            if isinstance(tp, tuple) and len(tp) == 2 and tp[0] == 'glob' and isinstance(tp[1], str):
                glob_patterns.append(tp[1])
            else:
                p = Path(tp)
                norm_targets.append(p if p.is_absolute() else (root / p))
        if norm_targets:
            submodule_roots = _registered_submodule_roots(root, norm_targets, deadline)
            if _target_paths_mutated_since(root, norm_targets, fs_threshold, deadline, submodule_roots):
                return True
        has_dir_or_no_targets = (not norm_targets and not glob_patterns) or any(
            (tp == root) or (not tp.is_symlink() and tp.is_dir()) or (not os.path.lexists(tp))
            for tp in norm_targets
        )

        rel_paths = set(changed_repo_status(root, timeout=_git_timeout_for(deadline)).keys())
        ls_raw = git(root, 'ls-files', '--cached', '--others', '--exclude-standard', '-z', timeout=_git_timeout_for(deadline))
        for raw_name in ls_raw.split(b'\0'):
            if raw_name:
                rel_paths.add(os.fsdecode(raw_name))
        if _depth == 0 and os.path.lexists(root / MANIFEST):
            rel_paths.add(MANIFEST)

        checked_parents = set()
        for rel in sorted(rel_paths):
            if time.monotonic() >= deadline:
                return True
            full = root / rel
            _check_no_symlink_parents(root, full, checked_parents)
            try:
                info = full.lstat()
            except FileNotFoundError:
                if (
                    has_dir_or_no_targets
                    or full in norm_targets
                    or (glob_patterns and any(_glob_matches_path_or_ancestor(str(full), pat) for pat in glob_patterns))
                ):
                    anc = full.parent
                    while anc != root and not anc.exists():
                        anc = anc.parent
                    if _stat_touched_since(anc, fs_threshold):
                        return True
                continue
            if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                sub_git = full / '.git'
                if sub_git.is_symlink():
                    return True
                if not sub_git.exists():
                    if _uninitialized_dir_mutated_since(full, info, fs_threshold, deadline):
                        return True
                    continue
                sub_root = full.resolve()
                if not sub_root.is_relative_to(root) or repository(sub_root, timeout=_git_timeout_for(deadline)) != sub_root:
                    return True
                sub_targets = [tp for tp in norm_targets if tp.is_relative_to(sub_root)]
                if sub_targets and glob_patterns:
                    sub_targets.extend(('glob', pat) for pat in glob_patterns)
                if _extra_repo_mutated_since_turn(
                    sub_root, turn_started_at, _depth=_depth + 1, deadline=deadline, target_paths=sub_targets,
                ):
                    return True
                continue
            if max(info.st_mtime, info.st_ctime) >= fs_threshold:
                return True
        return False
    except (NotVerified, OSError, ValueError):
        return True


def _manifest_head_info(root, cur_sha, *, timeout=4, deadline=None):
    """Return (status, head_sha) for MANIFEST against one resolved HEAD OID under one shared deadline."""
    eff_timeout = 4 if timeout is None else timeout
    eff_deadline = deadline if deadline is not None else (time.monotonic() + eff_timeout)

    def _step_timeout():
        rem = eff_deadline - time.monotonic()
        if rem <= 0:
            raise NotVerified('Исчерпан бюджет времени проверки манифеста.')
        return min(eff_timeout, rem)

    try:
        head_oid = os.fsdecode(
            git(root, 'rev-parse', '--verify', '--quiet', 'HEAD', allowed=(0, 1), timeout=_step_timeout())
        ).strip()
        if not head_oid:
            return 'untracked', None
        tree_entry = git(root, 'ls-tree', head_oid, '--', MANIFEST, allowed=(0,), timeout=_step_timeout())
        if not tree_entry.strip():
            return 'untracked', None
        head_sha = sha(git(root, 'show', f'{head_oid}:{MANIFEST}', allowed=(0,), timeout=_step_timeout()))
        return ('match' if head_sha == cur_sha else 'mismatch'), head_sha
    except (NotVerified, OSError):
        return 'error', None


def _manifest_head_matches(root, cur_sha, *, timeout=4, deadline=None):
    """Distinguish unborn/untracked manifest ('untracked'), matching HEAD blob ('match'), changed ('mismatch'), or error ('error')."""
    return _manifest_head_info(root, cur_sha, timeout=timeout, deadline=deadline)[0]


def _baseline_parts(entry):
    """Extract (worktree_or_sentinel, head_commit) from a watched_baselines dict entry."""
    if isinstance(entry, dict):
        return str(entry.get('wt', '')), str(entry.get('head', ''))
    return '', ''


def _make_baseline(root, *, budget_seconds=None, head_deadline=None):
    """Capture HEAD (within head_deadline) and worktree fingerprint (within budget_seconds) under shared monotonic bounds."""
    if budget_seconds is None:
        budget_seconds = rt('HOOK_BASELINE_BUDGET_SEC', HOOK_BASELINE_BUDGET_SEC)
    now = time.monotonic()
    fp_deadline = now + max(0.0, budget_seconds)
    eff_head_dl = head_deadline if head_deadline is not None else fp_deadline
    head_rem = eff_head_dl - now
    if (head_rem <= 0.1) if head_deadline is not None else (budget_seconds <= 0):
        return {'wt': SNAPSHOT_FAILED_SENTINEL, 'head': HEAD_ERROR}
    head = _current_head(root, timeout=min(4.0, head_rem))
    rem = fp_deadline - time.monotonic()
    if head == HEAD_ERROR or budget_seconds <= 0 or rem <= 0.2:
        return {'wt': SNAPSHOT_FAILED_SENTINEL, 'head': head}
    try:
        fp_fn = rt('fingerprint', fingerprint)
        return {'wt': fp_fn(root, budget_seconds=rem), 'head': head}
    except (NotVerified, OSError):
        return {'wt': SNAPSHOT_FAILED_SENTINEL, 'head': head}
