#!/usr/bin/python3
"""CLI entry point and public facade for the modular quality-harness (`qh/*`)."""

import argparse
import errno
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

_HARNESS_DIR = str(Path(__file__).resolve().parent)
if _HARNESS_DIR not in sys.path:
    sys.path.insert(0, _HARNESS_DIR)

import qh as _qh  # noqa: E402
from qh.constants import (  # noqa: E402, F401
    HEAD_UNBORN,
    HOOK_BASELINE_BUDGET_SEC,
    MANIFEST,
    MAX_SCAN_BYTES,
    MAX_STOP_BLOCKS,
    REVIEWER_ENV_FLAG,
    SNAPSHOT_FAILED_SENTINEL,
    VALID_TIERS,
    NotVerified,
    model_family,
    normalize_tier_token,
    parse_verdict,
    sha,
)
from qh.git_state import (  # noqa: E402, F401
    _current_head,
    _extra_repo_mutated_since_turn,
    _make_baseline,
    _manifest_head_matches,
    _reject_duplicate_json_keys,
    _reset_sigchld,
    find_manifest_root,
    fingerprint,
    git,
    parse_manifest,
    parse_quota_stop,
    read_control,
    repository,
    settings,
)
from qh.hooks import hook  # noqa: E402, F401
from qh.session_store import (  # noqa: E402, F401
    _path_exists_strict,
    _validate_session_id,
    arm,
    binding_path,
    default_session_state,
    dirty_snapshot_path,
    exclusive,
    mark_turn_state,
    read_binding,
    read_session_state,
    receipt_path,
    reviews_directory,
    reviews_lock_path,
    session_state_path,
    state_directory,
    stop_turn_outcome,
    update_binding,
    write_record,
    write_session_state,
)
from qh.shell_guard import (  # noqa: E402, F401
    _command_is_mutating,
    _command_is_readonly_safe,
    _command_target_manifest_repos,
)
from qh.shell_lex import (  # noqa: E402, F401
    _extract_tool_paths,
    _review_report_is_outside_repos,
)
from qh.stop_gate import (  # noqa: E402, F401
    _check_all_repos_ready,
    _try_close_ready_binding_locked,
    stop,
)
from qh.tier_parser import (  # noqa: E402, F401
    _check_t0_changed_files,
    _parse_ask_answer_tier,
    is_t0_allowed_path,
    parse_owner_tier_directive,
    read_transcript_metadata,
)
from qh.verification import (  # noqa: E402, F401
    _check_inflight_reviews,
    check_reviews,
    execute,
    finish,
    verify,
)
from qh.watch import (  # noqa: E402, F401
    _detect_dirty_watched_repos,
    _snapshot_watched_roots,
)

_facade_self = sys.modules.get(__name__)
if _facade_self is not None:
    _qh.register_facade(_facade_self)


def _run_hook_cli():
    event = None
    try:
        event = json.load(sys.stdin)
        # ensure_ascii=True prevents UnicodeEncodeError if a Linux non-UTF-8 path (surrogateescape) appears in reason.
        print(json.dumps(hook(event), ensure_ascii=True))
    except Exception as error:
        print(f'quality-harness hook error ({type(error).__name__}): {error}', file=sys.stderr)
        if isinstance(event, dict) and event.get('hookEventName') == 'PreToolUse':
            print(json.dumps({'decision': 'deny', 'reason': f'Ошибка PreToolUse ({type(error).__name__}); fail-closed.'}, ensure_ascii=True))
        elif isinstance(event, dict) and (event.get('hookEventName') == 'Stop' or event.get('hook_event_name') == 'Stop'):
            is_ag = 'hookEventName' in event
            sid = event.get('conversationId') if is_ag else event.get('session_id')
            has_state = False
            if sid:
                try:
                    has_state = _path_exists_strict(binding_path(sid)) or _path_exists_strict(session_state_path(sid))
                except Exception:
                    has_state = True
            if not has_state and isinstance(event.get('cwd'), str) and event['cwd']:
                try:
                    has_state = find_manifest_root(event['cwd']) is not None
                except Exception:
                    has_state = True
            if has_state:
                dec = 'continue' if is_ag else 'block'
                print(json.dumps({'decision': dec, 'reason': f'Ошибка Stop-хука ({type(error).__name__}); fail-closed.'}, ensure_ascii=True))
            else:
                print('{}')
        else:
            print('{}')


def _print_status(session, structured):
    """Print plain revision or lock-free structured JSON status for the requested session."""
    binding = read_binding(session)
    if structured:
        if binding is None:
            payload = {
                'active': False,
                'revision': None,
                'tier': None,
                'waiting': False,
                'wait_reason': '',
                'repos': [],
            }
        else:
            waiting = binding['waiting']
            payload = {
                'active': True,
                'revision': binding['revision'],
                'tier': binding['tier'],
                'waiting': waiting,
                'wait_reason': binding['wait_reason'] if waiting else '',
                'repos': sorted(binding['repos']),
            }
        print(json.dumps(payload, ensure_ascii=True))
    elif binding is None:
        raise NotVerified('К сессии не привязана задача.')
    else:
        print(binding['revision'])


def _is_state_dir_error(error):
    """Return True iff an OSError carries an explicit path at/inside the harness state directory (or its immediate parent)."""
    fname = getattr(error, 'filename', None)
    if fname is None:
        return False
    try:
        state_root = state_directory().resolve()
        target = Path(fname).expanduser().resolve()
        return target == state_root or target == state_root.parent or target.is_relative_to(state_root)
    except (NotVerified, OSError, TypeError, ValueError):
        return False


def _print_state_write_hint(mode, error):
    """Print truthful errno diagnostics when mutating harness commands hit a read-only/denied state directory."""
    if mode not in ('arm', 'verify', 'wait', 'finish'):
        return
    if not isinstance(error, OSError) or error.errno not in (errno.EROFS, errno.EACCES, errno.EPERM):
        return
    if not _is_state_dir_error(error):
        return
    code_name = errno.errorcode.get(error.errno, str(error.errno))
    try:
        sdir = str(state_directory())
    except (NotVerified, OSError):
        sdir = '~/.local/state/quality-harness-pilot'
    print(
        f'Запись состояния quality-harness в {sdir} отклонена ({code_name}): '
        'каталог состояния недоступен для записи в текущей песочнице/политике клиента '
        '(например, sandbox_approval=false или отсутствует инструмент запроса прав). '
        'Смена XDG_STATE_HOME или запись в /tmp НЕ относится к активной задаче, проверяемой хост-хуками. '
        'Проверьте фактические revision, waiting и wait_reason через `harness.py status --json` в этой же сессии.',
        file=sys.stderr,
    )


def main():
    _reset_sigchld()
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('mode', choices=('describe', 'arm', 'status', 'verify', 'wait', 'finish', 'hook'))
    parser.add_argument('--repo', default=None)
    parser.add_argument('--json', action='store_true', help='Print lock-free structured JSON status (status mode only).')
    parser.add_argument('--manifest-sha')
    parser.add_argument('--session')
    parser.add_argument('--revision')
    parser.add_argument('--tier', choices=VALID_TIERS, default=None)
    parser.add_argument('--reason', default='')
    parser.add_argument('--acceptance', type=Path)
    args = parser.parse_args()
    if args.json and args.mode != 'status':
        parser.error('--json поддерживается только для режима status.')
    os.umask(0o077)
    if args.mode == 'hook':
        _run_hook_cli()
        return
    if args.session is not None:
        session = args.session
    else:
        agent_sid = os.environ.get('AGENT_SESSION_ID') or None
        codex_sid = os.environ.get('CODEX_THREAD_ID') or None
        if agent_sid and codex_sid and agent_sid != codex_sid:
            print('Конфликт AGENT_SESSION_ID и CODEX_THREAD_ID; передайте --session явно.', file=sys.stderr)
            raise SystemExit(1)
        session = agent_sid or codex_sid
    try:
        if args.session is not None:
            _validate_session_id(session)
        if args.mode == 'describe':
            raw, checks, manual = settings(repository(args.repo or '.'))
            print('SHA-256', sha(raw))
            for check in checks:
                print(check['id'], shlex.join(check['argv']))
            for criterion in manual:
                print('Ручная приёмка', criterion)
        elif args.mode == 'verify':
            root = repository(args.repo or '.')
            binding = read_binding(session) if session is not None else None
            attached = args.session if args.session is not None else (session if binding and str(root) in binding['repos'] else None)
            verify(root, args.manifest_sha, attached)
        elif args.mode == 'arm':
            print(arm(repository(args.repo or '.'), args.manifest_sha, session, tier=args.tier))
        elif args.mode == 'status':
            _print_status(session, args.json)
        elif args.mode == 'wait':
            if not args.reason.strip():
                raise NotVerified('Укажите реальную причину блокера через --reason "...".')
            update_binding(session, waiting=True, expected=args.revision, reason=args.reason)
        elif args.mode == 'finish':
            target_repo = repository(args.repo) if args.repo is not None else None
            finish(session, args.revision, args.acceptance, repo=target_repo)
    except (NotVerified, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        print(f'Проверка не подтверждена ({type(error).__name__}).', file=sys.stderr)
        if isinstance(error, NotVerified):
            print(error, file=sys.stderr)
        else:
            _print_state_write_hint(args.mode, error)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
