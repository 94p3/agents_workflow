"""Glob probing, symlink-aware path resolution, and manifest-repo target aggregation for shell commands."""

import glob
import os
from pathlib import Path

from .constants import MANIFEST, MAX_CMD_PATH_PROBES, NotVerified
from .git_state import confirm_repo_root, find_manifest_root
from .shell_lex import _token_candidates


def _find_manifest_root_or_overflow(path_val, *, follow_final=True, overflow_out=None):
    """Resolve manifest root; re-raise NotVerified when overflow_out is None (PreToolUse), else record overflow."""
    try:
        return find_manifest_root(path_val, follow_final=follow_final), False
    except NotVerified:
        if overflow_out is None:
            raise
        if not overflow_out:
            overflow_out.append(True)
        return None, True


def _static_glob_parent(pattern):
    """Return the longest static parent directory before the first glob metacharacter, or None."""
    meta_pos = min((pattern.find(ch) for ch in '*?[' if ch in pattern), default=-1)
    if meta_pos <= 0:
        return None
    prefix = pattern[:meta_pos]
    slash = prefix.rfind('/')
    if slash < 0:
        return None
    return prefix[:slash] or '/'


def _unmatched_glob_probes(pattern, max_probes):
    """Return (probe_paths, overflowed, static_dir) for an unmatched glob using bounded iglob scanning."""
    static_dir = _static_glob_parent(pattern)
    if not static_dir:
        return [], False, None
    tail = pattern[1:] if static_dir == '/' else pattern[len(static_dir) + 1:]
    parts = [seg for seg in tail.split('/') if seg and seg != '.']
    if not parts or any(seg == '..' or seg.startswith(':') for seg in parts):
        return [os.path.join(static_dir, '<unmatched-glob>')], False, static_dir
    if len(parts) > 1 and any(ch in seg for seg in parts[:-1] for ch in '*?['):
        scan_cap = max(max_probes * 8, 32)
        for cut in range(len(parts) - 1, 0, -1):
            parent_pat = os.path.join(static_dir, *parts[:cut])
            if not any(ch in parent_pat for ch in '*?['):
                break
            dirs = []
            scanned = 0
            overflowed = False
            for path_str in glob.iglob(parent_pat):
                scanned += 1
                if os.path.isdir(path_str):
                    dirs.append(path_str)
                    if len(dirs) > max_probes:
                        overflowed = True
                        break
                elif scanned > scan_cap:
                    overflowed = True
                    break
            if dirs or overflowed:
                probe_name = parts[-1] if cut == len(parts) - 1 else '<unmatched-glob>'
                probes = [os.path.join(d, probe_name) for d in dirs[:max_probes]] or [os.path.join(static_dir, '<unmatched-glob>')]
                return probes, overflowed, static_dir
    return [os.path.join(static_dir, *parts)], False, static_dir


def _bounded_glob_matches(pattern, max_probes):
    """Collect up to max_probes + 1 matches via glob.iglob without materializing large directory trees."""
    matches = []
    for item in glob.iglob(pattern):
        matches.append(item)
        if len(matches) > max_probes:
            break
    return matches


def _candidate_probe_tokens(cand):
    """Return unique (path, follow_final) pairs checking both symlink location (parent-resolved) and target realpath."""
    tokens = []
    cand_clean = cand.rstrip('/') or '/'
    parent_dir, base = os.path.split(cand_clean)
    lex_tok = None
    if base and base not in ('.', '..'):
        try:
            lex_tok = os.path.join(os.path.realpath(parent_dir or '.'), base)
        except OSError:
            lex_tok = cand_clean
        tokens.append((lex_tok, False))
    try:
        real_tok = os.path.realpath(cand)
    except OSError:
        real_tok = cand
    if real_tok != lex_tok:
        tokens.append((real_tok, True))
    elif not tokens:
        tokens.append((real_tok, True))
    return tokens


def _normalized_glob_pattern(pattern):
    """Normalize a matched glob pattern by resolving its static parent prefix via realpath."""
    norm_cand = pattern.rstrip('/') or '/'
    static_dir = _static_glob_parent(norm_cand)
    if static_dir:
        tail = norm_cand[1:] if static_dir == '/' else norm_cand[len(static_dir) + 1:]
        try:
            real_static = os.path.realpath(static_dir)
        except OSError:
            real_static = static_dir
        return os.path.normpath(os.path.join(real_static, tail))
    return os.path.normpath(norm_cand)


def _matched_glob_patterns(cand_pattern, match_path):
    """Return normalized realpath glob patterns for a matched glob entry without crossing final file symlinks."""
    patterns = [_normalized_glob_pattern(cand_pattern)]
    base_pat = os.path.basename(cand_pattern.rstrip('/') or '/')
    if any(ch in base_pat for ch in '*?['):
        try:
            real_parent = os.path.realpath(os.path.dirname(match_path) or '.')
        except OSError:
            real_parent = os.path.dirname(match_path) or '.'
        parent_pat = os.path.normpath(os.path.join(real_parent, base_pat))
        if parent_pat not in patterns:
            patterns.append(parent_pat)
    return patterns


def _glob_matches_multiple_dirs(pattern):
    """Return True if a glob pattern traverses wildcard subdirectories (e.g. `*/file.txt`, `**`) or trailing `/`."""
    norm = pattern.rstrip('/')
    static_dir = _static_glob_parent(norm)
    if not static_dir:
        return True
    tail = norm[1:] if static_dir == '/' else norm[len(static_dir) + 1:]
    parts = [seg for seg in tail.split('/') if seg and seg != '.']
    return len(parts) > 1 or '**' in parts or pattern.endswith('/')


def _resolve_candidate_paths(candidate_paths, repo_targets, *, overflow_out=None):
    """Expand globs with bounded iglob and resolve candidate paths to enclosing manifest repos."""
    truncated = False
    unscoped_overflow = False
    overflow_roots = set()
    overflow_cands = set()
    glob_match_patterns = {}
    regular_candidates = []
    overflow_groups = []
    def _find_root_for_probe(path_val, *, follow_final=True):
        nonlocal truncated, unscoped_overflow
        root, failed = _find_manifest_root_or_overflow(path_val, follow_final=follow_final, overflow_out=overflow_out)
        if failed:
            truncated = True
            unscoped_overflow = True
        return root

    for cand in candidate_paths:
        if any(ch in cand for ch in '*?['):
            matches = _bounded_glob_matches(cand, MAX_CMD_PATH_PROBES)
            if not matches:
                truncated = True
                probes, overflowed, static_dir = _unmatched_glob_probes(cand, MAX_CMD_PATH_PROBES)
                ov_root = _find_root_for_probe(static_dir) if (overflowed and static_dir) else None
                if overflowed:
                    # _unmatched_glob_probes only overflows across wildcard parent dirs (`*/...`), which can hide an
                    # unprobed nested manifest repo past MAX_CMD_PATH_PROBES (e.g. inside an ignored dir of ov_root).
                    unscoped_overflow = True
                    chosen = probes[:MAX_CMD_PATH_PROBES]
                    if ov_root is not None:
                        repo_targets.setdefault(ov_root, []).append(None)
                        overflow_roots.add(ov_root)
                        overflow_cands.update(chosen)
                    overflow_groups.append((ov_root is not None, chosen))
                else:
                    regular_candidates.extend(probes)
            elif len(matches) > MAX_CMD_PATH_PROBES:
                truncated = True
                static_dir = _static_glob_parent(cand)
                ov_root = _find_root_for_probe(static_dir) if static_dir else None
                chosen = matches[:MAX_CMD_PATH_PROBES]
                if ov_root is not None:
                    repo_targets.setdefault(ov_root, []).append(None)
                    overflow_roots.add(ov_root)
                    if _glob_matches_multiple_dirs(cand) or any(os.path.isdir(m) for m in matches):
                        unscoped_overflow = True
                    overflow_cands.update(chosen)
                else:
                    unscoped_overflow = True
                overflow_groups.append((ov_root is not None, chosen))
            else:
                for matched in matches:
                    pats = glob_match_patterns.setdefault(matched, [])
                    for pat in _matched_glob_patterns(cand, matched):
                        if pat not in pats:
                            pats.append(pat)
                regular_candidates.extend(matches)
        else:
            regular_candidates.append(cand)

    seen_tokens = set()
    overflow_probed_roots = set()
    glob_recorded = {}

    def _probe_candidate(cand):
        nonlocal truncated, unscoped_overflow
        in_ov = cand in overflow_cands
        for tok, follow_final in _candidate_probe_tokens(cand):
            if tok == '/dev/null' or tok.startswith('/dev/'):
                continue
            if Path(tok).name == MANIFEST and not os.path.lexists(tok):
                try:
                    del_parent = Path(tok).parent.resolve()
                    del_root = confirm_repo_root(del_parent)
                except NotVerified:
                    if overflow_out is None:
                        raise
                    truncated = True
                    unscoped_overflow = True
                    continue
                except OSError:
                    del_root = None
                if del_root is not None:
                    repo_targets.setdefault(del_root, []).append(Path(tok))
                    if in_ov:
                        overflow_probed_roots.add(del_root)
                    continue
            root = _find_root_for_probe(tok, follow_final=follow_final)
            if root is not None:
                bucket = repo_targets.setdefault(root, [])
                bucket.append(Path(tok))
                if cand in glob_match_patterns:
                    seen_pats = glob_recorded.setdefault(root, set())
                    for pat in glob_match_patterns[cand]:
                        if pat not in seen_pats:
                            seen_pats.add(pat)
                            bucket.append(('glob', pat))
                if in_ov:
                    overflow_probed_roots.add(root)

    # Probe explicit/non-overflowing candidates FIRST so an earlier overflowing flat glob never starves later targets.
    for cand in regular_candidates:
        if cand in seen_tokens:
            continue
        if len(seen_tokens) >= MAX_CMD_PATH_PROBES:
            truncated = True
            unscoped_overflow = True
            break
        seen_tokens.add(cand)
        _probe_candidate(cand)

    if overflow_groups:
        group_probed = [False] * len(overflow_groups)
        max_group_len = max((len(grp) for _, grp in overflow_groups), default=0)
        # Round-robin across overflowing globs so no single glob can starve another overflowing glob's sampling.
        for pos in range(max_group_len):
            for g_idx, (_, grp) in enumerate(overflow_groups):
                if pos >= len(grp):
                    continue
                cand = grp[pos]
                if cand in seen_tokens:
                    group_probed[g_idx] = True
                    continue
                if len(seen_tokens) >= MAX_CMD_PATH_PROBES:
                    break
                seen_tokens.add(cand)
                group_probed[g_idx] = True
                _probe_candidate(cand)
            if len(seen_tokens) >= MAX_CMD_PATH_PROBES:
                break
        if any(is_rooted and grp and not group_probed[g_idx] for g_idx, (is_rooted, grp) in enumerate(overflow_groups)):
            unscoped_overflow = True

    # If an overflowing glob inside an outer repo crossed into nested/separate manifest repos,
    # dropped matches may include an unprobed nested repo -> mark unscoped_overflow too!
    if overflow_roots and (overflow_probed_roots - overflow_roots):
        unscoped_overflow = True
    if unscoped_overflow and overflow_out is not None:
        overflow_out.append(True)
    return truncated


def _add_script_root_targets(token, active_wds, repo_targets, *, overflow_out=None):
    """If token resolves to an executable/script inside a manifest repo, add that repo root for tracked-deletion scope."""
    had_error = False
    for cand in _token_candidates(token, active_wds):
        s_root, failed = _find_manifest_root_or_overflow(cand, overflow_out=overflow_out)
        if failed:
            had_error = True
        elif s_root is not None:
            repo_targets.setdefault(s_root, []).append(s_root)
    return had_error


def _record_wd_roots(active_wds, repo_targets, *, append_wd=False, append_root=False, overflow_out=None):
    """Record enclosing manifest repos for active_wds into repo_targets."""
    had_error = False
    for wd in active_wds:
        root, failed = _find_manifest_root_or_overflow(wd, overflow_out=overflow_out)
        if failed:
            had_error = True
        elif root is not None:
            bucket = repo_targets.setdefault(root, [])
            if append_root:
                bucket.append(root)
            elif append_wd:
                bucket.append(wd)
    return had_error


def _record_init_repo_targets(raw_targets, active_wds, repo_targets, *, include_wds=False, overflow_out=None):
    """Resolve enclosing Git worktree roots (even before MANIFEST exists) for harness/init_repo.py targets."""
    had_error = False
    probe_dirs = []
    for raw_val in raw_targets:
        probe_dirs.extend(_token_candidates(raw_val, active_wds))
    if include_wds:
        probe_dirs.extend(str(wd) for wd in active_wds)
    seen_dirs = set()
    for raw_dir in probe_dirs:
        if any(ch in raw_dir for ch in '*?['):
            if overflow_out is not None and not overflow_out:
                overflow_out.append(True)
            had_error = True
            continue
        if len(seen_dirs) >= MAX_CMD_PATH_PROBES:
            if overflow_out is not None and not overflow_out:
                overflow_out.append(True)
            return True
        if raw_dir in seen_dirs:
            continue
        seen_dirs.add(raw_dir)
        try:
            probe = Path(raw_dir).expanduser().resolve()
        except OSError:
            continue
        if probe.is_file():
            probe = probe.parent
        for parent in (probe, *probe.parents):
            if not os.path.lexists(parent / '.git'):
                continue
            try:
                confirmed = confirm_repo_root(parent)
            except NotVerified:
                if overflow_out is None:
                    raise
                if not overflow_out:
                    overflow_out.append(True)
                had_error = True
                break
            if confirmed is not None:
                repo_targets.setdefault(confirmed, []).append(confirmed / MANIFEST)
                break
    return had_error
