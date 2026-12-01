"""Read-only shell command classifier, runner target scoping, and nested-executor path scanner."""

import os
from pathlib import Path
import re
import tempfile

from .constants import (
    AGENTS_READONLY_RELPATHS,
    CONTROL_KEYWORDS,
    EMBEDDED_PATH_RE,
    FIND_MUTATING_FLAGS,
    GIT_ALLOWED_GLOBAL_FLAGS_NO_ARG,
    GIT_ALLOWED_GLOBAL_FLAGS_WITH_ARG,
    GIT_DISALLOWED_FLAGS,
    GIT_ONELINE_SUBCOMMANDS,
    PYTHON_BINS,
    READONLY_COMMANDS,
    READONLY_GIT_SUBCOMMANDS,
    READONLY_SYSTEMCTL_SUBCOMMANDS,
    REVIEW_WRAPPER_RELPATHS,
    SAFE_ENV_PREFIX_RE,
    SAFE_HOME_PATH_RE,
    SCRIPT_EVAL_BINS,
    SHELL_EXEC_BINS,
    SYSTEMCTL_ALLOWED_PRE_FLAGS,
)
from .shell_interp import _scan_interpreter_inline
from .shell_lex import (
    _expand_home_vars,
    _find_agents_runner_in_segment,
    _is_safe_redirect_target,
    _parse_harness_cli_args,
    _review_report_is_outside_repos,
    _scan_rep_flag_values,
    _token_candidates,
    _tokenize_shell_detailed,
    _trusted_command_name,
    _unwrap_launcher_prefix,
)
from .shell_paths import (
    _add_script_root_targets,
    _find_manifest_root_or_overflow,
    _record_init_repo_targets,
    _record_wd_roots,
    _resolve_candidate_paths,
)

_CMD_SEPS = frozenset({'&&', '||', '|', ';', '\n', '&', '(', ')', '{', '}'})
_REDIRECT_OPS = frozenset({'>', '>>', '>|', '&>', '&>>', '<>', '>&'})
_CLEAN_SHELL_SHORT_FLAGS = frozenset('cleuf')
_UNSAFE_SHELL_DOLLAR_RE = re.compile(r'\$(?!HOME(?:/|[^A-Za-z0-9_]|$)|\{HOME\})')


def _extract_clean_shell_wrapper_payload(seg):
    """Positive allowlist for pure single-command `sh|bash|zsh|dash -c/-lc <payload>` with zero extra args/env/expansions."""
    cmd_i, had_unsafe = _unwrap_launcher_prefix(seg, allow_unsafe_env=False)
    if cmd_i is None or had_unsafe or cmd_i >= len(seg):
        return None
    if _trusted_command_name(seg[cmd_i]) not in SHELL_EXEC_BINS:
        return None
    rest = seg[cmd_i + 1:]
    idx = 0
    seen_c = False
    while idx < len(rest):
        tok = rest[idx]
        if tok == '--':
            idx += 1
            break
        if tok == '--login':
            idx += 1
            continue
        if tok.startswith('-') and not tok.startswith('--') and len(tok) > 1 and all(ch in _CLEAN_SHELL_SHORT_FLAGS for ch in tok[1:]):
            if 'c' in tok[1:]:
                if seen_c:
                    return None
                seen_c = True
            idx += 1
            continue
        break
    if not seen_c or idx != len(rest) - 1:
        return None
    payload = rest[idx]
    if not payload or payload == '-' or '`' in payload or '$(' in payload or _UNSAFE_SHELL_DOLLAR_RE.search(payload):
        return None
    return payload


def _is_trusted_agents_readonly_invocation(tokens):
    """Allow provably repo-non-mutating ~/.agents hub tools."""
    cmd_i, script_i, script_rel = _find_agents_runner_in_segment(tokens, allow_unsafe_env=False)
    if cmd_i is None:
        return False
    if _trusted_command_name(tokens[cmd_i]) == 'agent-static-check':
        return True
    if script_rel in AGENTS_READONLY_RELPATHS:
        return True
    if script_rel == 'harness/harness.py' and script_i is not None:
        mode, _, abbrev_trunc = _parse_harness_cli_args(tokens[script_i + 1:])
        return (not abbrev_trunc) and mode in ('describe', 'status', 'wait', 'finish')
    if script_rel in REVIEW_WRAPPER_RELPATHS and script_i is not None:
        return _review_report_is_outside_repos(tokens[script_i + 1:])
    return False


def _is_readonly_git_segment(rest):
    g_idx = 0
    sub = None
    while g_idx < len(rest):
        tok = rest[g_idx]
        if tok in GIT_ALLOWED_GLOBAL_FLAGS_WITH_ARG:
            g_idx += 2
        elif tok in GIT_ALLOWED_GLOBAL_FLAGS_NO_ARG:
            g_idx += 1
        elif tok.startswith('-'):
            return False
        else:
            sub = tok
            g_idx += 1
            break
    if sub not in READONLY_GIT_SUBCOMMANDS:
        return False
    for t in rest[g_idx:]:
        if t == '--oneline' and sub in GIT_ONELINE_SUBCOMMANDS:
            continue
        if t in GIT_DISALLOWED_FLAGS or t.startswith(('-c', '-o', '-O', '--o', '--ex', '--te', '--config-env', '--upload-pack')):
            return False
        if t.startswith('-') and not t.startswith('--') and len(t) > 2 and ('O' in t[1:]):
            return False
    return True


def _is_readonly_tool_segment(cmd, rest):
    if cmd in READONLY_COMMANDS:
        return True
    if cmd == 'env' and not rest:
        return True
    if cmd in ('rg', 'grep', 'egrep', 'fgrep'):
        return not any(
            t in ('--pre', '--pre-glob', '--hostname-bin')
            or t.startswith(('--pre=', '--pre-glob=', '--hostname-bin='))
            for t in rest
        )
    if cmd == 'find':
        return not any(t in FIND_MUTATING_FLAGS for t in rest)
    if cmd == 'git':
        return _is_readonly_git_segment(rest)
    if cmd == 'systemctl':
        s_idx = 0
        sub = None
        while s_idx < len(rest):
            tok = rest[s_idx]
            if tok in SYSTEMCTL_ALLOWED_PRE_FLAGS:
                s_idx += 1
            elif tok.startswith('-'):
                return False
            else:
                sub = tok
                break
        return sub in READONLY_SYSTEMCTL_SUBCOMMANDS
    if cmd == 'ruff':
        return bool(
            rest and rest[0] == 'check' and '--no-fix' in rest[1:] and not any(
                t in ('--fix', '--fix-only', '--unsafe-fixes', '--add-noqa', '-w', '--watch', '--output-file', '--cache-dir', '--config')
                or t.startswith(('-o', '--output-file=', '--add-noqa', '--cache-dir=', '--config='))
                for t in rest[1:]
            )
        )
    return False


def _split_shell_segments(raw_tokens):
    """Split detailed shell tokens into ([(raw_seg, from_pipe), ...], has_subshell, has_bg)."""
    segments = []
    cur_seg = []
    next_from_pipe = False
    has_subshell = False
    has_bg = False
    for tok, is_op, is_io_num in raw_tokens:
        if is_op and tok in _CMD_SEPS:
            if tok in ('(', ')', '{', '}'):
                has_subshell = True
            elif tok == '&':
                has_bg = True
            if cur_seg:
                segments.append((cur_seg, next_from_pipe))
                cur_seg = []
            next_from_pipe = (tok == '|')
        else:
            cur_seg.append((tok, is_op, is_io_num))
    if cur_seg:
        segments.append((cur_seg, next_from_pipe))
    return segments, has_subshell, has_bg


def _segment_is_readonly_safe(tokens):
    """Return True iff a single redirect-free plain token segment is provably read-only."""
    if not tokens:
        return True
    if any('$(' in t or '`' in t or ('$' in t and not SAFE_HOME_PATH_RE.match(t)) for t in tokens):
        return False
    idx = 0
    while idx < len(tokens) and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', tokens[idx]):
        if not SAFE_ENV_PREFIX_RE.match(tokens[idx]):
            return False
        idx += 1
    if idx >= len(tokens):
        return False
    raw_cmd = tokens[idx]
    if raw_cmd in CONTROL_KEYWORDS:
        return False
    if _is_trusted_agents_readonly_invocation(tokens):
        return True
    cmd = _trusted_command_name(raw_cmd)
    return cmd is not None and _is_readonly_tool_segment(cmd, tokens[idx + 1:])


def _command_is_readonly_safe(cmd_line, *, _depth=0):
    """Strict quote-preserving, newline-aware allowlist of provably read-only shell commands."""
    if not cmd_line or not cmd_line.strip():
        return True
    if '`' in cmd_line:
        return False
    tmp_prefix = os.path.realpath(tempfile.gettempdir()) + os.sep
    try:
        all_tokens = _tokenize_shell_detailed(cmd_line)
    except ValueError:
        return False
    segments, has_subshell, has_bg = _split_shell_segments(all_tokens)
    if has_subshell or has_bg:
        return False
    for raw_seg, from_pipe in segments:
        if any(is_op and tok not in _REDIRECT_OPS and tok not in ('<', '<<', '<<<') for tok, is_op, _ in raw_seg):
            return False
        seg, unsafe_redirs, here_strings, has_stdin_redir, redir_trunc = _parse_segment_redirects(raw_seg, tmp_prefix)
        if unsafe_redirs or redir_trunc:
            return False
        if _segment_is_readonly_safe(seg):
            continue
        if not here_strings and not has_stdin_redir and not from_pipe and _depth < 2:
            clean_payload = _extract_clean_shell_wrapper_payload(seg)
            if clean_payload is not None and _command_is_readonly_safe(clean_payload, _depth=_depth + 1):
                continue
        return False
    return True


def _command_is_mutating(cmd_line):
    """Fail-closed command mutation classifier: True unless every segment is provably read-only."""
    return not _command_is_readonly_safe(cmd_line)


def _extract_mutation_runner_paths(script_args, active_wds, depth, *, overflow_out=None):
    """Inspect `mutation_check.py` arguments (including nested executors and embedded paths after `--`)."""
    venv_dirs = frozenset({'.venv', 'venv', '.tox', '.nox', '.cache'})
    safe_runners = frozenset({'pytest', 'python', 'python3', 'unittest', 'coverage', 'tox'})
    explicit_paths = []
    nested_repo_targets = {}
    truncated = False
    i = 0
    after_dashdash = False
    test_tokens = []
    while i < len(script_args):
        t = script_args[i]
        if t == '--':
            after_dashdash = True
            test_tokens = script_args[i + 1:]
            break
        if t in ('--repo', '--base', '--max-mutants', '--timeout', '--min-score'):
            i += 2
            continue
        if t == '--changed' or t.startswith(('--repo=', '--base=', '--max-mutants=', '--timeout=', '--min-score=', '--targets=')):
            i += 1
            continue
        if t == '--targets':
            i += 1
            while i < len(script_args) and not script_args[i].startswith('-') and script_args[i].endswith('.py'):
                i += 1
            continue
        test_tokens = script_args[i:]
        break

    if test_tokens:
        sub_cmd_i, _ = _unwrap_launcher_prefix(test_tokens, allow_unsafe_env=True)
        n_targets, n_paths, n_trunc, _ = _analyze_nested_executor(
            test_tokens, sub_cmd_i, active_wds, depth, overflow_out=overflow_out,
        )
        for r_key, r_paths in n_targets.items():
            nested_repo_targets.setdefault(r_key, []).extend(r_paths)
        explicit_paths.extend(n_paths)
        if n_trunc:
            truncated = True

    for idx_t, tok in enumerate(test_tokens):
        if after_dashdash and idx_t == 0 and tok.startswith(('~', '/', '$HOME', '${HOME}')):
            p_tok = Path(_expand_home_vars(tok))
            if p_tok.name in safe_runners and (set(p_tok.parts) & venv_dirs):
                continue
        if tok.startswith('--') and '=' in tok:
            val = tok.split('=', 1)[1]
            if val and (not after_dashdash or val.startswith(('~', '/', '$HOME', '${HOME}'))):
                explicit_paths.append(val)
        elif tok.startswith('-'):
            continue
        elif not after_dashdash or tok.startswith(('~', '/', '$HOME', '${HOME}')):
            explicit_paths.append(tok)
            if any(ch in tok for ch in ('/', '~', '$')):
                explicit_paths.extend(_extract_embedded_paths(tok))
        elif any(ch in tok for ch in ('/', '~', '$')):
            explicit_paths.extend(_extract_embedded_paths(tok))
    return explicit_paths, (not after_dashdash), False, truncated, nested_repo_targets


def _extract_runner_explicit_paths(script_rel, script_args):
    """Extract ONLY real target paths for known ~/.agents runners."""
    if script_rel in AGENTS_READONLY_RELPATHS:
        return [], False, False, False
    if script_rel == 'harness/harness.py':
        mode, repo_paths, abbrev_trunc = _parse_harness_cli_args(script_args)
        if mode in ('describe', 'status', 'wait', 'finish') and not abbrev_trunc:
            return [], False, False, False
        return repo_paths, True, (not repo_paths), abbrev_trunc
    if script_rel == 'harness/init_repo.py':
        repo_vals, abbrev_trunc = _scan_rep_flag_values(script_args, '--repo', allowed_rep_flags=('--repo',))
        return repo_vals, True, (not repo_vals), abbrev_trunc
    if script_rel == 'harness/required_unittest.py':
        return [a for a in script_args if not a.startswith('-')], True, True, False
    if script_rel in REVIEW_WRAPPER_RELPATHS:
        rep_vals, abbrev_trunc = _scan_rep_flag_values(script_args, '--report', allowed_rep_flags=('--repo', '--report'))
        explicit_paths = []
        for rep_val in rep_vals:
            explicit_paths.append(rep_val)
            if rep_val:
                explicit_paths.append(rep_val + '.log')
        return explicit_paths, True, False, abbrev_trunc
    return [], True, True, False


def _parse_segment_redirects(raw_seg, tmp_prefix):
    """Strip redirects from raw_seg and return (plain_tokens, unsafe_redir_targets, here_strings, has_stdin_redir, truncated)."""
    seg_pairs = []
    unsafe_redir_targets = []
    here_strings = []
    has_stdin_redir = False
    truncated = False
    idx = 0
    while idx < len(raw_seg):
        tok, is_op, is_io_num = raw_seg[idx]
        if is_op and tok in _REDIRECT_OPS:
            nxt, nxt_is_op, _ = raw_seg[idx + 1] if idx + 1 < len(raw_seg) else ('', True, False)
            if seg_pairs and seg_pairs[-1][1]:
                seg_pairs.pop()
            if tok == '>&' and not nxt_is_op and (nxt.isdigit() or nxt == '-'):
                idx += 2
                continue
            if nxt_is_op or not _is_safe_redirect_target(nxt, tmp_prefix):
                if nxt_is_op or not nxt or '`' in nxt or ('$' in nxt and not SAFE_HOME_PATH_RE.match(nxt)):
                    truncated = True
                elif nxt:
                    unsafe_redir_targets.append(nxt)
            idx += 2
            continue
        if is_op and tok in ('<', '<<', '<<<'):
            has_stdin_redir = True
            nxt, nxt_is_op, _ = raw_seg[idx + 1] if idx + 1 < len(raw_seg) else ('', True, False)
            if seg_pairs and seg_pairs[-1][1]:
                seg_pairs.pop()
            if nxt_is_op or not nxt or '$(' in nxt or '`' in nxt or ('$' in nxt and not SAFE_HOME_PATH_RE.match(nxt)):
                truncated = True
            elif tok == '<<<':
                here_strings.append(nxt)
            idx += 2
            continue
        seg_pairs.append((tok, is_io_num))
        idx += 1
    return [w for w, _ in seg_pairs], unsafe_redir_targets, here_strings, has_stdin_redir, truncated


def _update_cd_workdirs(seg, active_wds):
    """If seg is `[ENV=...] cd [flags] [dir]`, update active_wds and return (handled, truncated)."""
    cd_i = 0
    cd_unsafe_env = False
    while cd_i < len(seg) and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', seg[cd_i]):
        if not SAFE_ENV_PREFIX_RE.match(seg[cd_i]):
            cd_unsafe_env = True
        cd_i += 1
    if cd_i >= len(seg) or seg[cd_i] != 'cd':
        return False, False
    truncated = cd_unsafe_env
    cd_args = seg[cd_i + 1:]
    k = 0
    cd_flag_unknown = False
    while k < len(cd_args) and cd_args[k].startswith('-'):
        fl = cd_args[k]
        if fl == '--':
            k += 1
            break
        if fl == '-':
            cd_flag_unknown = True
            break
        if len(fl) > 1 and all(c in 'LPe@' for c in fl[1:]):
            k += 1
        else:
            cd_flag_unknown = True
            break
    if cd_flag_unknown:
        truncated = True
    elif k >= len(cd_args):
        home_dir = Path.home().resolve()
        if home_dir.is_dir() and home_dir not in active_wds:
            active_wds.append(home_dir)
    else:
        cd_raw = cd_args[k]
        if any(ch in cd_raw for ch in '*?[') or ('$' in cd_raw and not SAFE_HOME_PATH_RE.match(cd_raw)):
            truncated = True
        else:
            for c in _token_candidates(cd_raw, active_wds):
                try:
                    cd_dir = Path(c).resolve()
                    if cd_dir.is_dir() and cd_dir not in active_wds:
                        active_wds.append(cd_dir)
                except OSError:
                    pass
    return True, truncated


def _extract_embedded_paths(text):
    """Extract embedded absolute, tilde, or $HOME path literals from quoted shell/script payloads."""
    found = []
    for match in EMBEDDED_PATH_RE.findall(text or ''):
        cleaned = match.rstrip('\'".,;):]}')
        if cleaned and not cleaned.startswith('/dev/'):
            found.append(_expand_home_vars(cleaned))
    return found


def _extract_depth_limit_paths(payload_text, active_wds, extra_paths):
    """Tokenize a shell payload at recursion limit (no further recursion) so quoted, spaced, and relative paths are kept."""
    tmp_prefix = os.path.realpath(tempfile.gettempdir()) + os.sep
    try:
        raw_tokens = _tokenize_shell_detailed(payload_text)
    except ValueError:
        raw_tokens = [(t, False, False) for t in payload_text.split()]
        extra_paths.extend(_extract_embedded_paths(payload_text))
    segments, _, _ = _split_shell_segments(raw_tokens)
    local_wds = list(active_wds)
    for raw_seg, _ in segments:
        seg, unsafe_redir_targets, here_strings, _, _ = _parse_segment_redirects(raw_seg, tmp_prefix)
        for rtarget in unsafe_redir_targets:
            extra_paths.extend(_token_candidates(rtarget, local_wds))
        for hs in here_strings:
            extra_paths.extend(_extract_embedded_paths(hs))
        if not seg:
            continue
        handled_cd, _ = _update_cd_workdirs(seg, local_wds)
        if handled_cd:
            continue
        cmd_i, _ = _unwrap_launcher_prefix(seg, allow_unsafe_env=True)
        _collect_segment_tokens(seg, cmd_i, local_wds, extra_paths)


def _merge_nested_shell_targets(payload_text, active_wds, depth, sub_repo_targets, extra_paths, *, overflow_out=None):
    """Recursively analyze nested shell payload, preserving per-repo target paths, None sentinels, and overflow flags."""
    if not payload_text:
        return True
    if depth >= 2:
        _extract_depth_limit_paths(payload_text, active_wds, extra_paths)
        return True
    nested_map, nested_trunc = _command_target_manifest_repos_with_paths(
        payload_text, active_wds, _depth=depth + 1, _overflow_out=overflow_out,
    )
    for n_root, n_paths in nested_map.items():
        sub_repo_targets.setdefault(n_root, []).extend(n_paths)
    if not nested_map:
        extra_paths.extend(_extract_embedded_paths(payload_text))
    return nested_trunc


def _analyze_nested_executor(
    seg, cmd_i, active_wds, depth, *, here_strings=(), has_stdin_redir=False, from_pipe=False, overflow_out=None,
):
    """Inspect `bash/sh -c/-ce`, `python -W -c`, `perl|node|ruby -e/--eval`, pipes, and stdin/here-string payloads."""
    if cmd_i is None or cmd_i >= len(seg):
        return {}, [], False, set()
    raw_head = seg[cmd_i]
    head = _trusted_command_name(raw_head) or Path(raw_head).name
    is_shell = head in SHELL_EXEC_BINS
    is_python = head in PYTHON_BINS or head.startswith('python3.')
    is_script = head in SCRIPT_EVAL_BINS
    if not (is_shell or is_python or is_script):
        return {}, [], False, set()

    sub_repo_targets = {}
    extra_paths = []
    truncated = False

    def _any_manifest_root(paths):
        nonlocal truncated
        found = False
        for candidate in paths:
            root, failed = _find_manifest_root_or_overflow(candidate, overflow_out=overflow_out)
            if failed:
                truncated = True
            elif root is not None:
                found = True
        return found

    has_wd_repo = _any_manifest_root(active_wds)

    for hs in here_strings:
        if is_shell:
            if _merge_nested_shell_targets(hs, active_wds, depth, sub_repo_targets, extra_paths, overflow_out=overflow_out):
                truncated = True
        else:
            hs_paths = _extract_embedded_paths(hs)
            extra_paths.extend(hs_paths)
            if not has_wd_repo and not _any_manifest_root(hs_paths):
                truncated = True

    matched_inline, payload, has_positional, explicit_stdin, positional_tok, skip_rel = _scan_interpreter_inline(
        seg[cmd_i + 1:], is_shell=is_shell, is_python=is_python, is_script=is_script, script_bin=head,
    )
    skip_seg_indices = {cmd_i + 1 + rel_i for rel_i in skip_rel}
    if matched_inline:
        if is_shell:
            if _merge_nested_shell_targets(payload, active_wds, depth, sub_repo_targets, extra_paths, overflow_out=overflow_out):
                truncated = True
        else:
            payload_paths = _extract_embedded_paths(payload)
            extra_paths.extend(payload_paths)
            if not has_wd_repo and not _any_manifest_root(payload_paths):
                truncated = True
    elif has_positional and positional_tok:
        if _add_script_root_targets(positional_tok, active_wds, sub_repo_targets, overflow_out=overflow_out):
            truncated = True

    reads_stdin = has_stdin_redir or explicit_stdin or from_pipe or (not has_positional)
    if not matched_inline and reads_stdin and not sub_repo_targets and not has_wd_repo:
        if not _any_manifest_root(extra_paths):
            truncated = True
    return sub_repo_targets, extra_paths, truncated, skip_seg_indices


def _collect_segment_tokens(seg, cmd_i, active_wds, candidate_paths, *, skip_indices=()):
    """Extract candidate paths from general mutating command tokens (skipping exact interpreter option/inline indices)."""
    for i, tok in enumerate(seg):
        if not tok or i in skip_indices:
            continue
        extracted = []
        if tok.startswith('--') and '=' in tok:
            val = tok.split('=', 1)[1]
            if val:
                extracted.append(val)
        elif tok.startswith('-'):
            if '=' in tok:
                val = tok.split('=', 1)[1]
                if val:
                    extracted.append(val)
            elif len(tok) > 2 and (tok.startswith('-C') or any(ch in tok[2:] for ch in ('/', '~', '$'))):
                extracted.append(tok[2:])
                if any(ch in tok[2:] for ch in ('/', '~', '$')):
                    candidate_paths.extend(_extract_embedded_paths(tok[2:]))
            else:
                continue
        else:
            if cmd_i is not None and i <= cmd_i and '/' not in tok and not tok.startswith(('~', '$HOME', '${HOME}')):
                if '=' not in tok:
                    continue
            extracted.append(tok)
            if '=' in tok:
                rhs = tok.split('=', 1)[1]
                if rhs:
                    extracted.append(rhs)

        for raw_val in extracted:
            if not raw_val.startswith(('~', '/', '$HOME', '${HOME}')) and any(ch in raw_val for ch in ' \t\n\'"()$'):
                candidate_paths.extend(_extract_embedded_paths(raw_val))
            candidate_paths.extend(_token_candidates(raw_val, active_wds))


def _command_target_manifest_repos_with_paths(cmd_line, workdirs, *, _depth=0, _overflow_out=None):
    """Find manifest-bearing repos and explicit candidate paths targeted by mutating segments."""
    repo_targets = {}
    resolved_wds = []
    for wd in workdirs:
        try:
            resolved_wds.append(Path(wd).expanduser().resolve())
        except OSError:
            pass
    if not resolved_wds:
        resolved_wds.append(Path.cwd())

    tmp_prefix = os.path.realpath(tempfile.gettempdir()) + os.sep
    truncated = '`' in (cmd_line or '')
    try:
        raw_tokens = _tokenize_shell_detailed(cmd_line or '')
    except ValueError:
        truncated = True
        raw_tokens = [(t, False, False) for t in (cmd_line or '').split()]

    segments, has_subshell, _ = _split_shell_segments(raw_tokens)
    if has_subshell:
        truncated = True

    candidate_paths = []
    active_wds = list(resolved_wds)
    for raw_seg, from_pipe in segments:
        seg, unsafe_redir_targets, here_strings, has_stdin_redir, redir_trunc = _parse_segment_redirects(raw_seg, tmp_prefix)
        if redir_trunc:
            truncated = True
        for rtarget in unsafe_redir_targets:
            candidate_paths.extend(_token_candidates(rtarget, active_wds))
        if not seg:
            if redir_trunc:
                if _record_wd_roots(active_wds, repo_targets, append_root=True, overflow_out=_overflow_out):
                    truncated = True
            continue

        handled_cd, cd_trunc = _update_cd_workdirs(seg, active_wds)
        if handled_cd:
            if cd_trunc:
                truncated = True
            continue

        if not unsafe_redir_targets and not redir_trunc and _segment_is_readonly_safe(seg):
            continue

        clean_wrapper_parsed = False
        if not unsafe_redir_targets and not redir_trunc and not here_strings and not has_stdin_redir and not from_pipe and _depth < 2:
            clean_payload = _extract_clean_shell_wrapper_payload(seg)
            if clean_payload is not None:
                clean_wrapper_parsed = True
                nested_map, nested_trunc = _command_target_manifest_repos_with_paths(
                    clean_payload, active_wds, _depth=_depth + 1, _overflow_out=_overflow_out,
                )
                for n_root, n_paths in nested_map.items():
                    repo_targets.setdefault(n_root, []).extend(n_paths)
                if not nested_trunc:
                    continue
                truncated = True

        if any(
            (re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', t) and not SAFE_ENV_PREFIX_RE.match(t))
            or '`' in t
            or ('$' in t and not SAFE_HOME_PATH_RE.match(t))
            for t in seg
        ):
            truncated = True
        cmd_i, script_i, script_rel = _find_agents_runner_in_segment(seg, allow_unsafe_env=True)

        if script_rel is not None and script_i is not None:
            if script_rel == 'scripts/mutation_check.py':
                runner_paths, allow_rel, mutates_wds, r_trunc, m_targets = _extract_mutation_runner_paths(
                    seg[script_i + 1:], active_wds, _depth, overflow_out=_overflow_out,
                )
                for m_root, m_paths in m_targets.items():
                    repo_targets.setdefault(m_root, []).extend(m_paths)
            elif script_rel == 'harness/init_repo.py':
                runner_paths, _, mutates_wds, r_trunc = _extract_runner_explicit_paths(script_rel, seg[script_i + 1:])
                if r_trunc:
                    truncated = True
                if _record_init_repo_targets(
                    runner_paths, active_wds, repo_targets,
                    include_wds=mutates_wds, overflow_out=_overflow_out,
                ):
                    truncated = True
                continue
            else:
                runner_paths, allow_rel, mutates_wds, r_trunc = _extract_runner_explicit_paths(script_rel, seg[script_i + 1:])
            if r_trunc:
                truncated = True
            if mutates_wds:
                if _record_wd_roots(active_wds, repo_targets, overflow_out=_overflow_out):
                    truncated = True
            for raw_val in runner_paths:
                if allow_rel:
                    candidate_paths.extend(_token_candidates(raw_val, active_wds))
                elif raw_val.startswith(('~', '/', '$HOME', '${HOME}')):
                    candidate_paths.append(_expand_home_vars(raw_val))
            continue

        skip_seg_indices = {len(seg) - 1} if clean_wrapper_parsed else set()
        if not clean_wrapper_parsed:
            nested_targets, nested_paths, nested_trunc, skip_seg_indices = _analyze_nested_executor(
                seg, cmd_i, active_wds, _depth,
                here_strings=here_strings, has_stdin_redir=has_stdin_redir, from_pipe=from_pipe,
                overflow_out=_overflow_out,
            )
            for n_root, n_paths in nested_targets.items():
                repo_targets.setdefault(n_root, []).extend(n_paths)
            candidate_paths.extend(nested_paths)
            if nested_trunc:
                truncated = True

        if _record_wd_roots(active_wds, repo_targets, append_wd=True, overflow_out=_overflow_out):
            truncated = True
        if cmd_i is not None and cmd_i < len(seg):
            raw_exec = seg[cmd_i]
            if '/' in raw_exec or raw_exec.startswith(('~', '$HOME', '${HOME}')):
                if _add_script_root_targets(raw_exec, active_wds, repo_targets, overflow_out=_overflow_out):
                    truncated = True

        _collect_segment_tokens(seg, cmd_i, active_wds, candidate_paths, skip_indices=skip_seg_indices)

    if _resolve_candidate_paths(candidate_paths, repo_targets, overflow_out=_overflow_out):
        truncated = True
    return repo_targets, truncated


def _command_target_manifest_repos(cmd_line, workdirs, *, _depth=0):
    """Find manifest-bearing repos targeted by mutating segments (redirects, globs, runners, nested -c/-e, deleted manifests)."""
    repo_targets, truncated = _command_target_manifest_repos_with_paths(cmd_line, workdirs, _depth=_depth)
    return sorted(repo_targets), truncated
