"""Interpreter option-boundary scanning for shell, Python, Node, Perl, and Ruby segments."""

from .constants import (
    PYTHON_FLAGS_NO_ARG,
    PYTHON_FLAGS_WITH_ARG,
    PYTHON_SHORT_NO_ARG_CHARS,
)

_SHELL_FLAGS_WITH_ARG = frozenset({'-o', '+o', '-O', '+O', '--rcfile', '--init-file'})
_NODE_FLAGS_WITH_ARG = frozenset({
    '-r', '--require', '-C', '--conditions', '--import', '--loader', '--env-file', '--input-type',
})
_PERL_NO_ARG_CHARS = frozenset('acfgnhpsStTuUvVwWX')
_PERL_MANDATORY_ARG_CHARS = frozenset('IFMm')
_PERL_OPTIONAL_ATTACHED_CHARS = frozenset('idDCxV')
_RUBY_NO_ARG_CHARS = frozenset('acdlnpsSvvwWy')
_RUBY_MANDATORY_ARG_CHARS = frozenset('CEFIKr')
_RUBY_OPTIONAL_ATTACHED_CHARS = frozenset('ixTW')


def _step_python_runner_flag(tok):
    """Return token step (1 or 2) if tok is a non-interactive CPython pre-script option, else 0."""
    if tok in PYTHON_FLAGS_NO_ARG or (
        tok.startswith('-') and not tok.startswith('--') and len(tok) > 1
        and all(ch in PYTHON_SHORT_NO_ARG_CHARS for ch in tok[1:])
    ):
        return 1
    if tok in PYTHON_FLAGS_WITH_ARG:
        return 2
    if tok.startswith(('-W', '-X', '--check-hash-based-pycs=')):
        return 1
    if tok.startswith('-') and not tok.startswith('--') and len(tok) > 1:
        short = tok[1:]
        stop = next((j for j, ch in enumerate(short) if ch not in PYTHON_SHORT_NO_ARG_CHARS), None)
        if stop is not None and short[stop] in ('W', 'X'):
            return 2 if stop + 1 == len(short) else 1
    return 0


def _scan_script_short_flag(tok, idx, rest, script_bin, skip_rel_indices):
    """Parse short flags per interpreter (node/perl/ruby); return (matched_inline, payload, step)."""
    if script_bin == 'node':
        if tok in ('-e', '-p', '-pe'):
            if idx + 1 < len(rest):
                skip_rel_indices.add(idx + 1)
                return True, rest[idx + 1], 2
            return True, '', 1
        return False, None, 1

    short_flags = tok[1:]
    if script_bin == 'perl':
        no_arg, mand_arg, opt_att, eval_chars, oct_chars = (
            _PERL_NO_ARG_CHARS, _PERL_MANDATORY_ARG_CHARS, _PERL_OPTIONAL_ATTACHED_CHARS, ('e', 'E'), ('0', 'l'),
        )
    else:
        no_arg, mand_arg, opt_att, eval_chars, oct_chars = (
            _RUBY_NO_ARG_CHARS, _RUBY_MANDATORY_ARG_CHARS, _RUBY_OPTIONAL_ATTACHED_CHARS, ('e',), ('0',),
        )
    j = 0
    while j < len(short_flags):
        ch = short_flags[j]
        if ch in eval_chars:
            suffix = short_flags[j + 1:]
            if suffix:
                return True, suffix, 1
            if idx + 1 < len(rest):
                skip_rel_indices.add(idx + 1)
                return True, rest[idx + 1], 2
            return True, '', 1
        if ch in mand_arg:
            return False, None, (2 if j + 1 == len(short_flags) else 1)
        if ch in opt_att:
            return False, None, 1
        if ch in oct_chars:
            j += 1
            while j < len(short_flags) and short_flags[j] in '01234567':
                j += 1
            continue
        if ch in no_arg:
            j += 1
            continue
        return False, None, 1
    return False, None, 1


def _scan_shell_short_flag(tok, idx, rest, script_bin, skip_rel_indices):
    """Parse combined shell flags (`-euo pipefail`, `-co pipefail`, `-opipefail`); return (wants_c, wants_s, step)."""
    flags = tok[1:]
    is_dash = tok.startswith('-')
    wants_c = False
    wants_s = False
    if script_bin == 'bash':
        arg_opts = 0
        for ch in flags:
            if is_dash and ch == 'c':
                wants_c = True
            elif is_dash and ch == 's':
                wants_s = True
            elif ch in ('o', 'O'):
                arg_opts += 1
        for offset in range(1, arg_opts + 1):
            if idx + offset < len(rest):
                skip_rel_indices.add(idx + offset)
        return wants_c, wants_s, 1 + arg_opts

    for j, ch in enumerate(flags):
        if ch in ('o', 'O'):
            if j + 1 == len(flags):
                if idx + 1 < len(rest):
                    skip_rel_indices.add(idx + 1)
                return wants_c, wants_s, 2
            return wants_c, wants_s, 1
        if is_dash and ch == 'c':
            wants_c = True
        elif is_dash and ch == 's':
            wants_s = True
    return wants_c, wants_s, 1


def _scan_python_option(tok, idx, rest, skip_rel_indices):
    """Parse one CPython option token; return (status, payload, explicit_stdin, step) where status in (cont, inline, mod, pos)."""
    if tok == '-i':
        return 'cont', None, True, 1
    if tok in PYTHON_FLAGS_NO_ARG:
        return 'cont', None, False, 1
    if tok == '-m':
        if idx + 1 < len(rest):
            skip_rel_indices.add(idx + 1)
        return 'mod', None, False, 1
    if tok in PYTHON_FLAGS_WITH_ARG:
        if idx + 1 < len(rest):
            skip_rel_indices.add(idx + 1)
        return 'cont', None, False, 2
    if tok.startswith(('-W', '-X', '--check-hash-based-pycs=')):
        return 'cont', None, False, 1
    if tok.startswith('-') and not tok.startswith('--') and len(tok) > 1:
        short_flags = tok[1:]
        no_arg_with_i = PYTHON_SHORT_NO_ARG_CHARS | frozenset('i')
        stop_pos = next((j for j, ch in enumerate(short_flags) if ch not in no_arg_with_i), None)
        prefix = short_flags if stop_pos is None else short_flags[:stop_pos]
        seen_i = 'i' in prefix
        if stop_pos is not None:
            stop_ch = short_flags[stop_pos]
            suffix = short_flags[stop_pos + 1:]
            if stop_ch == 'c':
                if suffix:
                    return 'inline', suffix, seen_i, 1
                if idx + 1 < len(rest):
                    skip_rel_indices.add(idx + 1)
                    return 'inline', rest[idx + 1], seen_i, 2
                return 'inline', '', seen_i, 1
            if stop_ch == 'm':
                if not suffix and idx + 1 < len(rest):
                    skip_rel_indices.add(idx + 1)
                return 'mod', None, seen_i, 1
            if stop_ch in ('W', 'X') and not suffix:
                if idx + 1 < len(rest):
                    skip_rel_indices.add(idx + 1)
                return 'cont', None, seen_i, 2
        return 'cont', None, seen_i, 1
    if tok.startswith('-'):
        return 'cont', None, False, 1
    return 'pos', tok, False, 1


def _scan_interpreter_inline(rest, *, is_shell, is_python, is_script, script_bin=''):
    """Scan interpreter options up to script/module/inline boundary; return exact skipped non-path option/inline indices."""
    payload = None
    matched_inline = False
    has_positional = False
    positional_tok = None
    explicit_stdin = False
    shell_wants_c = False
    skip_rel_indices = set()
    idx = 0
    while idx < len(rest):
        tok = rest[idx]
        if tok == '--' or (is_shell and tok == '-'):
            if shell_wants_c:
                matched_inline = True
                if idx + 1 < len(rest):
                    payload = rest[idx + 1]
                    skip_rel_indices.add(idx + 1)
                else:
                    payload = ''
            elif explicit_stdin:
                pass
            elif idx + 1 < len(rest):
                has_positional = True
                positional_tok = rest[idx + 1]
            elif tok == '-':
                explicit_stdin = True
            break
        if tok == '-':
            explicit_stdin = True
            break
        if is_shell:
            if tok in _SHELL_FLAGS_WITH_ARG:
                if tok in ('-o', '+o', '-O', '+O') and idx + 1 < len(rest):
                    skip_rel_indices.add(idx + 1)
                idx += 2
                continue
            if tok.startswith(('-', '+')) and not tok.startswith('--') and len(tok) > 1:
                wants_c, wants_s, step = _scan_shell_short_flag(tok, idx, rest, script_bin, skip_rel_indices)
                shell_wants_c = shell_wants_c or wants_c
                explicit_stdin = explicit_stdin or wants_s
                idx += step
                continue
            if tok.startswith('--'):
                idx += 1
                continue
            if shell_wants_c:
                matched_inline = True
                payload = tok
                skip_rel_indices.add(idx)
            else:
                has_positional = True
                positional_tok = tok
            break
        if is_python:
            status, val, seen_i, step = _scan_python_option(tok, idx, rest, skip_rel_indices)
            if seen_i:
                explicit_stdin = True
            if status == 'cont':
                idx += step
                continue
            if status == 'inline':
                matched_inline = True
                payload = val
            elif status == 'mod':
                has_positional = True
            else:
                has_positional = True
                positional_tok = val
            break
        if is_script:
            if tok in ('--eval', '--print'):
                matched_inline = True
                if idx + 1 < len(rest):
                    payload = rest[idx + 1]
                    skip_rel_indices.add(idx + 1)
                else:
                    payload = ''
                break
            if tok.startswith(('--eval=', '--print=')):
                matched_inline = True
                payload = tok.split('=', 1)[1]
                break
            if script_bin == 'node' and tok in _NODE_FLAGS_WITH_ARG:
                idx += 2
                continue
            if script_bin == 'ruby' and tok in ('--encoding', '--external-encoding', '--internal-encoding'):
                idx += 2
                continue
            if tok.startswith('-') and not tok.startswith('--') and len(tok) > 1:
                hit, pl, step = _scan_script_short_flag(tok, idx, rest, script_bin, skip_rel_indices)
                if hit:
                    matched_inline = True
                    payload = pl
                    break
                idx += step
                continue
            if tok.startswith('-'):
                idx += 1
                continue
            has_positional = True
            positional_tok = tok
            break
    if shell_wants_c and not matched_inline:
        matched_inline = True
        payload = ''
    return matched_inline, payload or '', has_positional, explicit_stdin, positional_tok, skip_rel_indices
