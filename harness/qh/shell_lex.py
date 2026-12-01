"""Tool-payload path/command extractors, POSIX shell tokenizer, and runner-prefix helpers."""

import json
import os
from pathlib import Path
import re
import shlex

from .constants import (
    AGENTS_RUNNER_RELPATHS,
    MANIFEST,
    PATCH_PATH_RE,
    PYTHON_BINS,
    SAFE_ENV_PREFIX_RE,
    SAFE_HOME_PATH_RE,
    TRUSTED_BIN_PREFIXES,
    NotVerified,
)
from .git_state import find_manifest_root
from .shell_interp import _step_python_runner_flag


def _extract_tool_paths(event):
    """Extract target file path(s) from Antigravity or Codex tool payloads (including notebook_edit and CRLF patches)."""
    paths = []
    if 'hookEventName' in event:
        tc = event.get('toolCall') or {}
        args = tc.get('args')
        if isinstance(args, str):
            try:
                loaded = json.loads(args)
                args = loaded if isinstance(loaded, dict) else {}
            except ValueError:
                args = {}
        if isinstance(args, dict):
            for key in ('Path', 'TargetFile', 'file_path', 'path', 'notebook_path', 'NotebookPath', 'target_file'):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    paths.append(val.rstrip('\r'))
    else:
        args = event.get('tool_input')
        if isinstance(args, str):
            parsed = None
            if args.lstrip().startswith('{'):
                try:
                    loaded = json.loads(args)
                    if isinstance(loaded, dict):
                        parsed = loaded
                except ValueError:
                    parsed = None
            if parsed is not None:
                args = parsed
            else:
                paths.extend(m.rstrip('\r') for m in PATCH_PATH_RE.findall(args))
                args = {}
        if isinstance(args, dict):
            for key in ('file_path', 'path', 'notebook_path', 'target_file'):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    paths.append(val.rstrip('\r'))
            for key in ('command', 'patch', 'input'):
                val = args.get(key, '')
                if isinstance(val, str):
                    paths.extend(m.rstrip('\r') for m in PATCH_PATH_RE.findall(val))
    cwd = event.get('cwd')
    resolved = []
    for raw in paths:
        p = Path(raw).expanduser()
        if not p.is_absolute() and isinstance(cwd, str) and cwd:
            p = Path(cwd) / p
        resolved.append(p)
    return resolved


_PATCH_DELETE_RE = re.compile(r'^\*\*\* Delete File: (.+)$', re.MULTILINE)
_PATCH_MOVE_SRC_RE = re.compile(r'^\*\*\* Update File: (.+)\r?\n\*\*\* Move to: ', re.MULTILINE)


def _patch_removes_target(event, target):
    """Return True if a Codex apply_patch payload explicitly deletes or moves away from target."""
    if 'hookEventName' in event:
        return False
    args = event.get('tool_input')
    texts = []
    if isinstance(args, str):
        parsed = None
        if args.lstrip().startswith('{'):
            try:
                loaded = json.loads(args)
                if isinstance(loaded, dict):
                    parsed = loaded
            except ValueError:
                parsed = None
        if parsed is not None:
            args = parsed
        else:
            texts.append(args)
            args = {}
    if isinstance(args, dict):
        for key in ('command', 'patch', 'input'):
            val = args.get(key)
            if isinstance(val, str):
                texts.append(val)
    if not texts:
        return False
    cwd = event.get('cwd')
    try:
        target_key = target.parent.resolve() / target.name
    except OSError:
        target_key = target
    for text in texts:
        for pat in (_PATCH_DELETE_RE, _PATCH_MOVE_SRC_RE):
            for raw in pat.findall(text):
                p = Path(raw.rstrip('\r')).expanduser()
                if not p.is_absolute() and isinstance(cwd, str) and cwd:
                    p = Path(cwd) / p
                try:
                    p_key = p.parent.resolve() / p.name
                except OSError:
                    p_key = p
                if p_key == target_key:
                    return True
    return False


def _extract_command_info(event):
    """Return (cmd_line, extra_workdirs, malformed) for Antigravity run_command or Codex shell tools."""
    extra_dirs = []
    malformed = False
    if 'hookEventName' in event:
        args = (event.get('toolCall') or {}).get('args')
        if isinstance(args, str):
            try:
                loaded = json.loads(args)
                args = loaded if isinstance(loaded, dict) else None
            except ValueError:
                args = None
        if not isinstance(args, dict):
            malformed = True
            cmd_line = ''
        else:
            raw_cmd = args.get('CommandLine')
            if isinstance(raw_cmd, list) and all(isinstance(x, str) for x in raw_cmd):
                cmd_line = shlex.join(raw_cmd)
            elif isinstance(raw_cmd, str):
                cmd_line = raw_cmd
            else:
                malformed = True
                cmd_line = ''
            for key in ('Cwd', 'cwd', 'workdir'):
                wd = args.get(key)
                if isinstance(wd, str) and wd.strip():
                    extra_dirs.append(wd.strip())
        for ws in (event.get('workspacePaths') or []):
            if isinstance(ws, str) and ws.strip():
                extra_dirs.append(ws.strip())
    else:
        args = event.get('tool_input')
        if isinstance(args, str):
            if args.lstrip().startswith('{'):
                try:
                    loaded = json.loads(args)
                    args = loaded if isinstance(loaded, dict) else {'command': args}
                except ValueError:
                    args = {'command': args}
            else:
                args = {'command': args}
        if not isinstance(args, dict):
            malformed = True
            cmd_line = ''
        else:
            raw_cmd = args.get('command') if args.get('command') is not None else args.get('cmd')
            if isinstance(raw_cmd, list) and all(isinstance(x, str) for x in raw_cmd):
                cmd_line = shlex.join(raw_cmd)
            elif isinstance(raw_cmd, str):
                cmd_line = raw_cmd
            else:
                malformed = True
                cmd_line = ''
            explicit_codex_wds = []
            event_cwd = event.get('cwd')
            for key in ('workdir', 'cwd'):
                wd = args.get(key)
                if isinstance(wd, str) and wd.strip():
                    wd_str = wd.strip()
                    wd_path = Path(wd_str).expanduser()
                    if not wd_path.is_absolute() and isinstance(event_cwd, str) and event_cwd.strip():
                        wd_str = str(Path(event_cwd.strip()) / wd_path)
                    explicit_codex_wds.append(wd_str)
            if explicit_codex_wds:
                extra_dirs.extend(explicit_codex_wds)
                return cmd_line, extra_dirs, malformed
    cwd = event.get('cwd')
    if isinstance(cwd, str) and cwd.strip():
        extra_dirs.append(cwd.strip())
    return cmd_line, extra_dirs, malformed


def _expand_home_vars(token):
    home = str(Path.home())
    if token.startswith('$HOME'):
        return home + token[5:]
    if token.startswith('${HOME}'):
        return home + token[7:]
    return os.path.expanduser(token)


def _token_candidates(tok, active_wds):
    """Expand an absolute/home token once or join a relative token against every active working directory."""
    if tok.startswith(('~', '/', '$HOME', '${HOME}')):
        return [_expand_home_vars(tok)]
    return [str(wd / tok) for wd in active_wds]


def _is_safe_redirect_target(target, tmp_prefix):
    if not target or any(ch in target for ch in '$*?['):
        return False
    if target == '/dev/null':
        return True
    if not target.startswith(('/', '~')):
        return False
    try:
        resolved = os.path.realpath(os.path.expanduser(target))
    except OSError:
        return False
    if not (resolved == tmp_prefix.rstrip(os.sep) or resolved.startswith(tmp_prefix)):
        return False
    if Path(resolved).name == MANIFEST:
        return False
    try:
        return find_manifest_root(resolved) is None
    except NotVerified:
        return False


def _trusted_command_name(raw_cmd):
    """Return bare command name ONLY for bare names or trusted system paths (never './git' or arbitrary paths)."""
    if not raw_cmd:
        return None
    if '/' not in raw_cmd:
        return raw_cmd
    if raw_cmd.startswith(TRUSTED_BIN_PREFIXES) and '..' not in raw_cmd.split('/'):
        return Path(raw_cmd).name
    return None


def _agents_script_relpath(token):
    """If token resolves via abs/~/$HOME or ~/.local/bin symlink to a known ~/.agents runner script, return relpath."""
    if not token or token.startswith('-'):
        return None
    hub_roots = []
    for root in (Path(__file__).resolve().parents[2], (Path.home() / '.agents').resolve()):
        if root not in hub_roots:
            hub_roots.append(root)
    candidates = []
    if token.startswith(('~', '/', '$HOME', '${HOME}')):
        candidates.append(_expand_home_vars(token))
    elif '/' not in token:
        local_link = Path.home() / '.local/bin' / token
        if local_link.exists():
            candidates.append(str(local_link))
    for cand in candidates:
        try:
            resolved = Path(os.path.realpath(cand))
        except (OSError, ValueError):
            continue
        for hub in hub_roots:
            try:
                if resolved.is_relative_to(hub):
                    rel = str(resolved.relative_to(hub))
                    if rel in AGENTS_RUNNER_RELPATHS:
                        return rel
            except (OSError, ValueError):
                continue
    return None


def _unwrap_launcher_prefix(tokens, *, allow_unsafe_env=False):
    """Unwrap safe launcher wrappers (timeout, nice, stdbuf, env) and return (cmd_idx, had_unsafe_env)."""
    idx = 0
    had_unsafe_env = False
    while idx < len(tokens):
        while idx < len(tokens) and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', tokens[idx]):
            if not SAFE_ENV_PREFIX_RE.match(tokens[idx]):
                if not allow_unsafe_env:
                    return None, True
                had_unsafe_env = True
            idx += 1
        if idx >= len(tokens):
            return None, had_unsafe_env
        head = _trusted_command_name(tokens[idx])
        if head == 'env':
            idx += 1
            while idx < len(tokens):
                t = tokens[idx]
                if re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', t):
                    if not SAFE_ENV_PREFIX_RE.match(t):
                        if not allow_unsafe_env:
                            return None, True
                        had_unsafe_env = True
                    idx += 1
                elif allow_unsafe_env and t in ('-i', '--ignore-environment'):
                    idx += 1
                elif allow_unsafe_env and t == '-u' and idx + 1 < len(tokens):
                    idx += 2
                else:
                    break
            continue
        if head == 'timeout':
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith('-'):
                t = tokens[idx]
                if t in ('-s', '-k', '--signal', '--kill-after'):
                    idx += 2
                elif t in ('--preserve-status', '--foreground', '-v', '--verbose') or t.startswith(('--signal=', '--kill-after=')):
                    idx += 1
                else:
                    return None, had_unsafe_env
            if idx >= len(tokens):
                return None, had_unsafe_env
            idx += 1
            continue
        if head == 'nice':
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith('-'):
                t = tokens[idx]
                if t in ('-n', '--adjustment'):
                    idx += 2
                elif t.startswith('--adjustment=') or (len(t) > 1 and t[1:].isdigit()):
                    idx += 1
                else:
                    return None, had_unsafe_env
            continue
        if head == 'stdbuf':
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith('-'):
                t = tokens[idx]
                if t in ('-i', '-o', '-e', '--input', '--output', '--error'):
                    idx += 2
                elif t.startswith(('-i', '-o', '-e', '--input=', '--output=', '--error=')):
                    idx += 1
                else:
                    return None, had_unsafe_env
            continue
        return idx, had_unsafe_env
    return None, had_unsafe_env


def _find_agents_runner_in_segment(seg, *, allow_unsafe_env=False):
    """Return (cmd_idx, script_idx, script_rel) if seg invokes a known ~/.agents runner."""
    cmd_i, _ = _unwrap_launcher_prefix(seg, allow_unsafe_env=allow_unsafe_env)
    if cmd_i is None or cmd_i >= len(seg):
        return None, None, None
    raw_cmd = seg[cmd_i]
    direct_rel = _agents_script_relpath(raw_cmd)
    if direct_rel is not None:
        return cmd_i, cmd_i, direct_rel
    cmd = _trusted_command_name(raw_cmd)
    try:
        expanded_raw = (
            str(Path(os.path.realpath(_expand_home_vars(raw_cmd))))
            if raw_cmd.startswith(('~', '/', '$HOME', '${HOME}')) else ''
        )
    except OSError:
        expanded_raw = ''
    venv_py = str((Path.home() / '.local/share/agent-tools/venv/bin/python').resolve())
    is_python = (
        (cmd in PYTHON_BINS)
        or bool(cmd and re.fullmatch(r'python3\.\d+', cmd))
        or (bool(expanded_raw) and expanded_raw == venv_py)
    )
    if not is_python:
        return cmd_i, None, None
    p_i = cmd_i + 1
    while p_i < len(seg):
        step = _step_python_runner_flag(seg[p_i])
        if not step:
            break
        p_i += step
    if p_i < len(seg):
        script_rel = _agents_script_relpath(seg[p_i])
        if script_rel is not None:
            return cmd_i, p_i, script_rel
    return cmd_i, None, None


def _scan_rep_flag_values(script_args, target_flag, *, allowed_rep_flags):
    """Extract all values for target_flag (`--repo`/`--report`), flagging ambiguous `--rep*` abbreviations."""
    values = []
    abbrev_truncated = False
    eq_prefix = target_flag + '='
    allowed_prefixes = tuple(f + '=' for f in allowed_rep_flags)
    i = 0
    while i < len(script_args):
        t = script_args[i]
        if t.startswith('--rep') and not (t in allowed_rep_flags or t.startswith(allowed_prefixes)):
            abbrev_truncated = True
            i += 1
            continue
        if t == target_flag and i + 1 < len(script_args):
            values.append(script_args[i + 1])
            i += 2
            continue
        if t.startswith(eq_prefix):
            values.append(t.split('=', 1)[1])
        i += 1
    return values, abbrev_truncated


def _review_report_is_outside_repos(script_args):
    """Return True iff review.py has explicit static --report path(s) (and .log) strictly outside all manifest repos."""
    values, abbrev_trunc = _scan_rep_flag_values(script_args, '--report', allowed_rep_flags=('--repo', '--report'))
    if abbrev_trunc or not values:
        return False
    for report_val in values:
        if not report_val or any(ch in report_val for ch in '*?[') or ('$' in report_val and not SAFE_HOME_PATH_RE.match(report_val)):
            return False
        if not report_val.startswith(('~', '/', '$HOME', '${HOME}')):
            return False
        try:
            expanded = _expand_home_vars(report_val)
            resolved_rep = os.path.realpath(expanded)
            resolved_log = os.path.realpath(expanded + '.log')
        except OSError:
            return False
        try:
            if find_manifest_root(resolved_rep) is not None or find_manifest_root(resolved_log) is not None:
                return False
        except NotVerified:
            return False
    return True


def _tokenize_shell_detailed(cmd_line):
    """Quote-preserving POSIX shell tokenizer returning list[(token, is_operator, is_io_num)]."""
    tokens = []
    buf = []
    has_word = False
    was_quoted = False
    i = 0
    n = len(cmd_line)
    op_chars = set(';&|<>(){}\n')
    multi_ops = ('&&', '||', '&>>', '&>', '>>', '>|', '<>', '>&', '<<<', '<<')

    def flush(next_is_redir=False):
        nonlocal has_word, was_quoted
        if has_word:
            word = ''.join(buf)
            is_io_num = bool(next_is_redir and (not was_quoted) and word.isdigit())
            tokens.append((word, False, is_io_num))
            buf.clear()
            has_word = False
            was_quoted = False

    while i < n:
        ch = cmd_line[i]
        if ch in ' \t\r':
            flush(False)
            i += 1
            continue
        if ch == '#' and not has_word:
            # POSIX comment: discard through end-of-line without consuming '\n' (which remains a command separator).
            while i < n and cmd_line[i] != '\n':
                i += 1
            continue
        if ch == '\\':
            if i + 1 >= n:
                raise ValueError('dangling backslash')
            if cmd_line[i + 1] == '\n':
                i += 2
                continue
            buf.append(cmd_line[i + 1])
            has_word = True
            was_quoted = True
            i += 2
            continue
        if ch == '$' and i + 1 < n and cmd_line[i + 1] == '{':
            close_i = cmd_line.find('}', i + 2)
            if close_i != -1:
                var_name = cmd_line[i + 2:close_i]
                if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', var_name):
                    buf.append(cmd_line[i:close_i + 1])
                    has_word = True
                    i = close_i + 1
                    continue
        if ch == '$' and i + 1 < n and cmd_line[i + 1] == "'":
            buf.append('$')
            has_word = True
            was_quoted = True
            i += 2
            while i < n and cmd_line[i] != "'":
                if cmd_line[i] == '\\' and i + 1 < n:
                    buf.append(cmd_line[i + 1])
                    i += 2
                else:
                    buf.append(cmd_line[i])
                    i += 1
            if i >= n:
                raise ValueError('unclosed ansi-c quote')
            i += 1
            continue
        if ch == "'":
            has_word = True
            was_quoted = True
            i += 1
            while i < n and cmd_line[i] != "'":
                buf.append(cmd_line[i])
                i += 1
            if i >= n:
                raise ValueError('unclosed single quote')
            i += 1
            continue
        if ch == '"':
            has_word = True
            was_quoted = True
            i += 1
            while i < n and cmd_line[i] != '"':
                if cmd_line[i] == '\\' and i + 1 < n:
                    nxt = cmd_line[i + 1]
                    if nxt == '\n':
                        i += 2
                        continue
                    if nxt in ('"', '\\', '$', '`'):
                        buf.append(nxt)
                        i += 2
                        continue
                buf.append(cmd_line[i])
                i += 1
            if i >= n:
                raise ValueError('unclosed double quote')
            i += 1
            continue
        if ch in op_chars:
            flush(next_is_redir=(ch in ('<', '>')))
            matched_op = next((op for op in multi_ops if cmd_line.startswith(op, i)), None)
            if matched_op is not None:
                tokens.append((matched_op, True, False))
                i += len(matched_op)
            else:
                tokens.append((ch, True, False))
                i += 1
            continue
        buf.append(ch)
        has_word = True
        i += 1
    flush(False)
    return tokens


def _parse_harness_cli_args(script_args):
    """Parse harness.py CLI args from index 0 (supporting flags before or after positional mode)."""
    value_opts = frozenset({'--repo', '--manifest-sha', '--session', '--revision', '--tier', '--reason', '--acceptance'})
    mode = None
    repo_paths = []
    abbrev_truncated = False
    i = 0
    while i < len(script_args):
        t = script_args[i]
        if t.startswith('--rep') and not (t == '--repo' or t.startswith('--repo=')):
            abbrev_truncated = True
            i += 1
            continue
        if t == '--repo' and i + 1 < len(script_args):
            repo_paths.append(script_args[i + 1])
            i += 2
            continue
        if t.startswith('--repo='):
            repo_paths.append(t.split('=', 1)[1])
            i += 1
            continue
        if t in value_opts and i + 1 < len(script_args):
            i += 2
            continue
        if t.startswith('-'):
            i += 1
            continue
        if mode is None:
            mode = t
        i += 1
    return mode, repo_paths, abbrev_truncated
