"""Session state storage, inter-process file locks, dirty snapshot files, and active task bindings."""

from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import tempfile
import time

from . import rt
from .constants import (
    HOOK_BASELINE_BUDGET_SEC,
    LOCK_TIMEOUT_SEC,
    MANIFEST,
    MAX_CONTROL_BYTES,
    MAX_DIRTY_SNAP_BYTES,
    SNAPSHOT_FAILED_SENTINEL,
    TIER_RANK,
    VALID_TIERS,
    NotVerified,
    sha,
)
from .git_state import (
    _baseline_parts,
    _dirty_file_snapshot,
    _extra_repo_mutated_since_turn,
    _make_baseline,
    _manifest_head_matches,
    _read_bounded,
    _reject_duplicate_json_keys,
    changed_repo_status,
    fingerprint,
    read_control,
    settings,
)


def state_directory():
    directory = Path(os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local/state'))
    if not directory.is_absolute():
        raise NotVerified('Каталог результатов должен находиться вне проверяемого дерева.')
    resolved = directory.resolve()
    for parent in (resolved, *resolved.parents):
        if (parent / '.git').exists() and (parent / MANIFEST).exists():
            raise NotVerified('Каталог состояния quality-harness не должен находиться внутри целевого репозитория.')
    return directory / 'quality-harness-pilot'


def receipt_path(root, session=None):
    directory = state_directory()
    if directory.resolve().is_relative_to(root):
        raise NotVerified('Каталог результатов должен находиться вне проверяемого дерева.')
    directory /= sha(os.fsencode(root))
    if session:
        directory /= sha(session.encode())
    return directory / 'result.json'


def reviews_directory(root, worktree):
    return state_directory() / 'reviews' / sha(os.fsencode(root)) / worktree


def reviews_lock_path(root):
    """Dedicated short lock path for review receipt publication/reading, independent from long-running verify.lock."""
    return state_directory() / 'reviews' / sha(os.fsencode(root)) / 'reviews.lock'


def _lock_timeout_for(deadline):
    """Compute remaining blocking flock timeout bounded by monotonic deadline (0.0 still tries LOCK_NB once)."""
    if deadline is None:
        return LOCK_TIMEOUT_SEC
    return max(0.0, min(LOCK_TIMEOUT_SEC, deadline - time.monotonic()))


@contextmanager
def exclusive(path, *, blocking=False, timeout=LOCK_TIMEOUT_SEC):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_suffix('.lock')
    with open(lock_path, 'a+') as lock:
        os.chmod(lock_path, 0o600)
        if not blocking:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise NotVerified('Проверка уже запущена в этой рабочей копии.') from error
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as error:
                    if time.monotonic() >= deadline:
                        raise NotVerified('Превышено время ожидания блокировки состояния проверки.') from error
                    time.sleep(0.025)
        yield lock.fileno()


def write_record(path, record, *, max_bytes=MAX_CONTROL_BYTES):
    payload = json.dumps(record, ensure_ascii=True).encode('utf-8')
    if max_bytes is not None and len(payload) > max_bytes:
        raise NotVerified(f'Запись {path.name} превышает предел размера ({len(payload)} > {max_bytes} байт).')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            os.chmod(temporary, 0o600)
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _validate_session_id(session):
    if not isinstance(session, str) or not re.fullmatch('[A-Za-z0-9_.-]{1,128}', session):
        raise NotVerified('Укажите идентификатор сессии агента (--session, AGENT_SESSION_ID или CODEX_THREAD_ID).')


def session_dir(session):
    _validate_session_id(session)
    return state_directory() / 'sessions' / sha(session.encode())


def binding_path(session):
    return session_dir(session) / 'active.json'


def session_state_path(session):
    return session_dir(session) / 'session.json'


def dirty_snapshot_path(session, root):
    return session_dir(session) / f'dirty-{sha(os.fsencode(Path(root).resolve()))[:16]}.json'


def watch_dirty_snapshot_path(session, root):
    """Separate watch-baseline dirty snapshot updated on arm/verify/finish/wait without mutating T0's dirty-*.json."""
    return session_dir(session) / f'watch-dirty-{sha(os.fsencode(Path(root).resolve()))[:16]}.json'


def passive_watch_dirty_snapshot_path(session, root):
    """Dedicated turn-start dirty snapshot for passive_baselines (~/.agents), isolated from active PreToolUse watch-dirty."""
    return session_dir(session) / f'passive-watch-dirty-{sha(os.fsencode(Path(root).resolve()))[:16]}.json'


def corrupt_blocks_path(session):
    return session_dir(session) / 'corrupt_blocks.txt'


def default_session_state():
    return {
        'owner_tier': None,
        'tier_prompt_hash': None,
        'watermark_prompt_hash': None,
        'watermark_user_step': -1,
        'turn_user_step_anchored': False,
        'tier_consumed_step': -1,
        'task_start_step': -1,
        'last_seen_step': -1,
        'pending_tier_watermark': False,
        'turn_started_at': 0.0,
        'author_families': [],
        'prompt_hash': None,
        'prompt_prefix': '',
        'prompt_len': 0,
        'turn_closed': False,
        'stop_blocks': 0,
        'needs_owner': False,
        'unfinished_idle_pause': False,
        'watched_baselines': {},
        'passive_baselines': {},
        'approved_manifests': {},
        'transient_watched': {},
        'transient_call_repos': {},
        'turn_seq': 0,
        'reminded_prompt_hash': None,
    }


def _path_exists_strict(path):
    """Return True if path exists, False ONLY on FileNotFoundError; fail closed with NotVerified on EACCES/EIO."""
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError as error:
        raise NotVerified(f'Не удалось проверить файл состояния {path.name}: {error}') from None


def read_session_state(session):
    path = session_state_path(session)
    if not _path_exists_strict(path):
        return default_session_state()
    data = json.loads(read_control(path))
    if not isinstance(data, dict):
        raise NotVerified('Не удалось прочитать состояние сессии.')
    merged = default_session_state()
    merged.update(data)
    if 'turn_user_step_anchored' not in data:
        merged['turn_user_step_anchored'] = (
            isinstance(merged.get('watermark_user_step'), int)
            and merged['watermark_user_step'] >= 0
            and not bool(merged.get('pending_tier_watermark'))
        )
    if merged['owner_tier'] not in (None, *VALID_TIERS):
        raise NotVerified('Некорректный тир задачи в состоянии сессии.')
    if not isinstance(merged['author_families'], list):
        raise NotVerified('Некорректный список семейств моделей в состоянии сессии.')
    if (type(merged['stop_blocks']) is not int or type(merged['tier_consumed_step']) is not int
            or type(merged['task_start_step']) is not int or type(merged['last_seen_step']) is not int
            or type(merged['watermark_user_step']) is not int or type(merged['turn_seq']) is not int):
        raise NotVerified('Некорректные счётчики в состоянии сессии.')
    return merged


def write_session_state(session, state):
    write_record(session_state_path(session), state)


def read_binding(session):
    path = binding_path(session)
    if not _path_exists_strict(path):
        return None
    try:
        raw = read_control(path)
    except NotVerified as error:
        if isinstance(error.__cause__, FileNotFoundError) and not _path_exists_strict(path):
            return None
        raise
    record = json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)
    if (not isinstance(record, dict)
            or not isinstance(record.get('revision'), str)
            or not record['revision'].strip()
            or type(record.get('waiting')) is not bool
            or ('wait_reason' in record and not isinstance(record['wait_reason'], str))
            or ('tier' in record and record['tier'] not in VALID_TIERS)):
        raise NotVerified('Не удалось прочитать текущую задачу сессии.')
    repos = record.get('repos')
    if (not isinstance(repos, dict) or not repos
            or any(
                not isinstance(r_key, str) or not Path(r_key).is_absolute()
                or not isinstance(r_val, dict) or not isinstance(r_val.get('manifest'), str)
                for r_key, r_val in repos.items()
            )):
        raise NotVerified('Не удалось прочитать список репозиториев текущей задачи сессии.')
    record['tier'] = record.get('tier', 't2')
    record['wait_reason'] = record.get('wait_reason', '')
    if 'created_at' in record:
        created_at = record['created_at']
        if type(created_at) not in (int, float) or not math.isfinite(created_at) or created_at < 0:
            raise NotVerified('Не удалось прочитать время создания текущей задачи сессии.')
        record['created_at'] = float(created_at)
    else:
        record['created_at'] = 0.0
    return record


def _write_dirty_snapshot(session, root, snap, head=''):
    write_record(dirty_snapshot_path(session, root), {'head': head, 'files': snap}, max_bytes=MAX_DIRTY_SNAP_BYTES)


def _write_watch_dirty_snapshot(session, root, snap, head=''):
    write_record(watch_dirty_snapshot_path(session, root), {'head': head, 'files': snap}, max_bytes=MAX_DIRTY_SNAP_BYTES)


def _write_passive_watch_dirty_snapshot(session, root, snap, head=''):
    write_record(passive_watch_dirty_snapshot_path(session, root), {'head': head, 'files': snap}, max_bytes=MAX_DIRTY_SNAP_BYTES)


def _save_or_unlink_snapshot(writer, path_fn, session, root, snap, *, head=''):
    """Persist a dirty-file snapshot or unlink any stale snapshot file on error (fail-closed)."""
    if snap is not None:
        try:
            writer(session, root, snap, head=head)
            return
        except (NotVerified, OSError):
            pass
    try:
        path_fn(session, root).unlink(missing_ok=True)
    except OSError:
        pass


def _capture_or_unlink_snapshot(writer, path_fn, session, root, *, head='', deadline=None):
    """Capture a dirty-file snapshot within deadline and persist it, unlinking any stale file on failure."""
    try:
        snap = _dirty_file_snapshot(root, deadline=deadline)
    except (NotVerified, OSError):
        snap = None
    _save_or_unlink_snapshot(writer, path_fn, session, root, snap, head=head)


def _read_snapshot_file(path):
    if not os.path.lexists(path):
        return False, '', {}
    try:
        data = json.loads(_read_bounded(path, MAX_DIRTY_SNAP_BYTES))
        if not isinstance(data, dict):
            return False, '', {}
        if isinstance(data.get('head'), str) and isinstance(data.get('files'), dict):
            return True, data['head'], data['files']
        return False, '', {}
    except (NotVerified, ValueError, OSError):
        return False, '', {}


def _read_dirty_snapshot(session, root):
    """Return (has_snapshot, head_str, files_dict) for T0's immutable turn-start dirty baseline."""
    return _read_snapshot_file(dirty_snapshot_path(session, root))


def _read_watch_dirty_snapshot(session, root):
    """Return (has_snapshot, head_str, files_dict) strictly for mutable watch-dirty baseline (never turn-start dirty-*.json)."""
    return _read_snapshot_file(watch_dirty_snapshot_path(session, root))


def _read_passive_watch_dirty_snapshot(session, root):
    """Return (has_snapshot, head_str, files_dict) for passive_baselines (~/.agents) turn-start dirty baseline."""
    return _read_snapshot_file(passive_watch_dirty_snapshot_path(session, root))


def _cleanup_dirty_snapshots(session):
    sdir = session_dir(session)
    if sdir.is_dir():
        for pattern in ('dirty-*.json', 'watch-dirty-*.json', 'passive-watch-dirty-*.json'):
            for f in sdir.glob(pattern):
                f.unlink(missing_ok=True)
        corrupt_blocks_path(session).unlink(missing_ok=True)


def _refresh_watched_baseline_locked(session, root, *, expected_turn_seq=None, deadline=None):
    """Update watched_baselines[root] and watch-dirty snapshot even when full fingerprint exceeds hook budget."""
    if not session:
        return
    try:
        state = read_session_state(session)
    except (NotVerified, ValueError, OSError):
        return
    if expected_turn_seq is not None and int(state.get('turn_seq', 0)) != expected_turn_seq:
        return
    key = str(Path(root).resolve())
    in_watched = key in (state.get('watched_baselines') or {})
    in_binding = False
    try:
        binding = read_binding(session)
        in_binding = bool(binding and key in binding.get('repos', {}))
    except (NotVerified, ValueError, OSError):
        in_binding = False
    if not (in_watched or in_binding):
        return
    budget = rt('HOOK_BASELINE_BUDGET_SEC', HOOK_BASELINE_BUDGET_SEC)
    if deadline is not None:
        # Reserve 0.5s for HEAD + watch-dirty snapshot so slow fingerprints never unlink watch-dirty.
        eff_budget = max(0.0, min(budget, deadline - time.monotonic() - 0.5))
        base = _make_baseline(Path(key), budget_seconds=eff_budget, head_deadline=deadline)
        snap_dl = deadline
    else:
        base = _make_baseline(Path(key), budget_seconds=budget)
        snap_dl = time.monotonic() + max(budget, 1.0)
    watched = dict(state.get('watched_baselines') or {})
    watched[key] = base
    state['watched_baselines'] = watched
    write_session_state(session, state)
    _capture_or_unlink_snapshot(
        _write_watch_dirty_snapshot, watch_dirty_snapshot_path, session, Path(key),
        head=base['head'], deadline=snap_dl,
    )


def arm(root, approved, session, *, tier=None):
    root = Path(root).resolve()
    raw, _, _ = settings(root)
    if sha(raw) != approved:
        raise NotVerified('SHA проверенного manifest не совпал. Сессия не привязана.')
    receipt_path(root)
    path = binding_path(session)
    with exclusive(path, blocking=True):
        state = read_session_state(session)
        existing = read_binding(session)
        owner_tier = state.get('owner_tier')

        if owner_tier == 't0':
            raise NotVerified(
                'При зафиксированном тире T0 вооружение/снятие нарушения запрещено; '
                'запросите у владельца подтверждение T1 или T2.'
            )

        if tier is not None:
            if tier not in VALID_TIERS:
                raise NotVerified(f'Неизвестный тир задачи: {tier}.')
            if tier in ('t0', 't1') and owner_tier != tier:
                raise NotVerified(
                    f'Тир {tier.upper()} запрещён без явного подтверждения владельца в текущей сессии '
                    f'(зафиксирован: {owner_tier or "не задан"}).'
                )
            chosen_tier = tier
        elif owner_tier in ('t1', 't2'):
            chosen_tier = owner_tier
        elif existing is not None:
            chosen_tier = existing.get('tier', 't2')
        else:
            chosen_tier = 't2'

        if chosen_tier == 't0':
            raise NotVerified('Для T0 quality-harness не вооружается (правки кода/правил в T0 запрещены).')

        budget = rt('HOOK_BASELINE_BUDGET_SEC', HOOK_BASELINE_BUDGET_SEC)
        arm_base = _make_baseline(root, budget_seconds=budget)
        # Prove the tree has NOT already been mutated before arm() — fail closed on missing/sentinel baselines!
        watched_map = state.get('watched_baselines') or {}
        has_watched_entry = str(root) in watched_map
        prev_w_wt, prev_w_head = _baseline_parts(watched_map.get(str(root)))
        if arm_base['wt'] == SNAPSHOT_FAILED_SENTINEL:
            pre_edit_diverged = True
        elif has_watched_entry:
            if not prev_w_wt or prev_w_wt == SNAPSHOT_FAILED_SENTINEL:
                pre_edit_diverged = True
            else:
                pre_edit_diverged = (
                    prev_w_wt != arm_base['wt']
                    or (bool(prev_w_head) and prev_w_head != arm_base['head'])
                )
        else:
            # Repo was not watched at turn start -> allow clean explicit_arm ONLY if working tree is clean and untouched this turn!
            try:
                pre_edit_diverged = bool(changed_repo_status(root)) or _extra_repo_mutated_since_turn(
                    root, state.get('turn_started_at', 0.0),
                )
            except (NotVerified, OSError):
                pre_edit_diverged = True
        initial_wt = prev_w_wt if (has_watched_entry and pre_edit_diverged and prev_w_wt) else arm_base['wt']
        initial_head = prev_w_head if (has_watched_entry and pre_edit_diverged and prev_w_head) else arm_base['head']

        if existing is not None:
            prev_tier = existing.get('tier', 't2')
            if TIER_RANK[chosen_tier] < TIER_RANK[prev_tier] and owner_tier != chosen_tier:
                raise NotVerified(
                    f'Понижение тира {prev_tier.upper()} -> {chosen_tier.upper()} запрещено без подтверждения владельца.'
                )
            repos = dict(existing['repos'])
            prev_entry = repos.get(str(root)) or {}
            repos[str(root)] = {
                'manifest': approved,
                'manifest_needs_reapproval': False,
                'manifest_error': '',
                'tier_violation': '',
                'arm_wt': prev_entry.get('arm_wt') or initial_wt,
                'arm_head': prev_entry.get('arm_head') or initial_head,
            }
            revision = existing['revision']
            record = {
                **existing,
                'tier': chosen_tier,
                'revision': revision,
                'created_at': float(existing.get('created_at') or time.time()),
                'explicit_arm': bool(existing.get('explicit_arm')) and not pre_edit_diverged,
                'waiting': False,
                'wait_reason': '',
                'repos': repos,
            }
        else:
            revision = secrets.token_hex(16)
            record = {
                'tier': chosen_tier,
                'revision': revision,
                'created_at': time.time(),
                'explicit_arm': not pre_edit_diverged,
                'created_with_tier': owner_tier,
                'prompt_hash': state.get('prompt_hash'),
                'waiting': False,
                'wait_reason': '',
                'turn_closed': False,
                'repos': {
                    str(root): {
                        'manifest': approved,
                        'manifest_needs_reapproval': False,
                        'manifest_error': '',
                        'tier_violation': '',
                        'arm_wt': initial_wt,
                        'arm_head': initial_head,
                    },
                },
            }
        if state.get('needs_owner'):
            _lock_binding_for_needs_owner(record)
        # Persist active.json BEFORE updating baselines/session state so ENOSPC never shifts baseline without arming.
        write_record(path, record)
        approved_map = dict(state.get('approved_manifests') or {})
        approved_map[str(root)] = approved
        state['approved_manifests'] = approved_map
        watched = dict(state.get('watched_baselines') or {})
        watched[str(root)] = arm_base
        state['watched_baselines'] = watched
        _capture_or_unlink_snapshot(
            _write_watch_dirty_snapshot, watch_dirty_snapshot_path, session, root,
            head=arm_base['head'], deadline=time.monotonic() + max(budget, 1.0),
        )
        write_session_state(session, state)
    return revision


def _has_pending_manifest_init(state, rkey):
    """Return True if rkey is in any active init_rks (MANIFEST absent at PreToolUse) or transient_call_repos is corrupt."""
    raw = state.get('transient_call_repos')
    if not raw:
        return False
    if not isinstance(raw, dict):
        return True
    for q in raw.values():
        if not isinstance(q, list):
            return True
        for item in q:
            if not (
                isinstance(item, list) and len(item) == 4
                and isinstance(item[0], str)
                and all(isinstance(part, list) for part in item[1:4])
            ):
                return True
            if rkey in item[3]:
                return True
    return False


def _auto_arm_repo_locked(
    session, root, *,
    tier_violation='', manifest_missing=False, preserve_wait_if_unchanged=False,
    preserve_waiting=False, expected_turn_seq=None,
    skip_if_manifest_error=False, override_owner_tier=None,
    locked_state=None, only_if_unbound=False, deadline=None,
    mark_needs_owner=False, needs_owner_saved_out=None,
):
    """Automatically arm a repo while caller ALREADY holds exclusive(binding_path(session)); return True if armed."""
    root = root.resolve()
    path = binding_path(session)
    fresh_state = locked_state if locked_state is not None else read_session_state(session)

    if expected_turn_seq is not None and int(fresh_state.get('turn_seq', 0)) != expected_turn_seq:
        return False
    existing = read_binding(session)
    if only_if_unbound and existing and str(root) in existing['repos']:
        return False
    if skip_if_manifest_error and existing and (existing['repos'].get(str(root)) or {}).get('manifest_error'):
        return False
    if preserve_wait_if_unchanged and existing and existing.get('waiting'):
        if not _has_pending_manifest_init(fresh_state, str(root)):
            try:
                fresh_wt, _ = _baseline_parts((fresh_state.get('watched_baselines') or {}).get(str(root)))
                budget = rt('HOOK_BASELINE_BUDGET_SEC', HOOK_BASELINE_BUDGET_SEC)
                if deadline is not None:
                    budget = min(budget, deadline - time.monotonic())
                fp_fn = rt('fingerprint', fingerprint)
                if budget > 0.1 and fresh_wt and fresh_wt != SNAPSHOT_FAILED_SENTINEL and fp_fn(root, budget_seconds=budget) == fresh_wt:
                    return False
            except (NotVerified, ValueError, OSError):
                pass

    manifest_file = root / MANIFEST
    manifest_error = ''
    manifest_needs_reapproval = False
    approved = ''
    pin_first_sha = False

    is_watched = str(root) in (fresh_state.get('watched_baselines') or {})
    approved_map = fresh_state.get('approved_manifests') or {}
    passive_entry = (fresh_state.get('passive_baselines') or {}).get(str(root))
    passive_manifest_sha = passive_entry.get('manifest') if isinstance(passive_entry, dict) else None
    trusted_sha = approved_map.get(str(root))
    if trusted_sha is None:
        trusted_sha = passive_manifest_sha
    prev_manifest_sha = (
        (existing['repos'].get(str(root)) or {}).get('manifest', '')
        if existing is not None
        else ''
    )
    if manifest_missing or not _path_exists_strict(manifest_file):
        if not manifest_missing and not is_watched:
            return False
        manifest_error = f'{MANIFEST} удалён в наблюдаемом репозитории {root.name}.'
        if not trusted_sha and not prev_manifest_sha:
            manifest_needs_reapproval = True
    else:
        receipt_path(root)
        try:
            raw, _, _ = settings(root)
            approved = sha(raw)
            if trusted_sha is not None and trusted_sha != approved:
                manifest_needs_reapproval = True
            elif trusted_sha is None:
                head_status = _manifest_head_matches(root, approved, deadline=deadline)
                if head_status in ('match', 'untracked'):
                    pin_first_sha = True
                else:
                    manifest_needs_reapproval = True
        except (NotVerified, ValueError, OSError, KeyError, TypeError) as error:
            manifest_error = str(error)
            if not trusted_sha and not prev_manifest_sha:
                manifest_needs_reapproval = True

    owner_tier = override_owner_tier if override_owner_tier is not None else fresh_state.get('owner_tier')
    if tier_violation and override_owner_tier is None and owner_tier in ('t1', 't2'):
        tier_violation = ''
    chosen_tier = owner_tier if owner_tier in ('t1', 't2') else 't2'

    if existing is not None:
        prev_tier = existing.get('tier', 't2')
        if TIER_RANK[chosen_tier] < TIER_RANK[prev_tier]:
            chosen_tier = prev_tier
        repos = dict(existing['repos'])
        prev_entry = repos.get(str(root)) or {}
        if approved and prev_entry.get('manifest') and prev_entry['manifest'] != approved:
            manifest_needs_reapproval = True
        if prev_entry.get('manifest_needs_reapproval'):
            manifest_needs_reapproval = True
        prev_violation = prev_entry.get('tier_violation', '')
        repo_rec = {
            'manifest': approved or prev_entry.get('manifest', ''),
            'manifest_needs_reapproval': manifest_needs_reapproval,
            'manifest_error': manifest_error,
            'tier_violation': tier_violation or prev_violation,
        }
        # Always preserve immutable initial arm_wt/arm_head AND clear explicit_arm once any real mutation auto-arms a repo!
        if prev_entry.get('arm_wt'):
            repo_rec['arm_wt'] = prev_entry['arm_wt']
        if prev_entry.get('arm_head'):
            repo_rec['arm_head'] = prev_entry['arm_head']
        repos[str(root)] = repo_rec
        keep_wait = bool(preserve_waiting and existing.get('waiting'))
        record = {
            **existing,
            'tier': chosen_tier,
            'created_at': float(existing.get('created_at') or time.time()),
            'explicit_arm': False,
            'waiting': keep_wait,
            'wait_reason': existing.get('wait_reason', '') if keep_wait else '',
            'repos': repos,
        }
    else:
        record = {
            'tier': chosen_tier,
            'revision': secrets.token_hex(16),
            'created_at': time.time(),
            'explicit_arm': False,
            'created_with_tier': owner_tier,
            'prompt_hash': fresh_state.get('prompt_hash'),
            'waiting': False,
            'wait_reason': '',
            'turn_closed': False,
            'repos': {
                str(root): {
                    'manifest': approved,
                    'manifest_needs_reapproval': manifest_needs_reapproval,
                    'manifest_error': manifest_error,
                    'tier_violation': tier_violation,
                },
            },
        }
    if mark_needs_owner or fresh_state.get('needs_owner'):
        _lock_binding_for_needs_owner(record)
    write_record(path, record)
    state_dirty = False
    pin_sha = (
        passive_manifest_sha
        if (passive_manifest_sha is not None and str(root) not in approved_map)
        else (approved if (pin_first_sha and approved and not manifest_needs_reapproval) else None)
    )
    if pin_sha is not None:
        amap = dict(fresh_state.get('approved_manifests') or {})
        if str(root) not in amap:
            amap[str(root)] = pin_sha
            fresh_state['approved_manifests'] = amap
            state_dirty = True
    already_needs_owner = bool(fresh_state.get('needs_owner'))
    if mark_needs_owner and not already_needs_owner:
        fresh_state['needs_owner'] = True
        state_dirty = True
    state_saved = not state_dirty
    if state_dirty and locked_state is None:
        try:
            write_session_state(session, fresh_state)
            state_saved = True
        except (NotVerified, ValueError, OSError):
            state_saved = False
    if (
        mark_needs_owner
        and isinstance(needs_owner_saved_out, list)
        and needs_owner_saved_out
        and (already_needs_owner or (locked_state is None and state_saved))
    ):
        needs_owner_saved_out[0] = True
    return True


def _auto_arm_repo(session, root, **kwargs):
    """Automatically arm a repo after an edit; never downgrades tier, breaks concurrent wait, or publishes stale tier."""
    lock_timeout = _lock_timeout_for(kwargs.get('deadline'))
    with exclusive(binding_path(session), blocking=True, timeout=lock_timeout):
        return _auto_arm_repo_locked(session, root, **kwargs)


def _lock_binding_for_needs_owner(rec):
    """Disable Stage-0 T0 plan disarm after needs_owner while keeping binding strong; return True if modified."""
    changed = bool(rec.get('explicit_arm')) or rec.get('created_with_tier') not in ('t1', 't2')
    rec['explicit_arm'] = False
    if rec.get('created_with_tier') not in ('t1', 't2'):
        rec['created_with_tier'] = rec.get('tier', 't2')
    return changed


def _update_binding_locked(
    session, *, waiting, expected=None, prompt_hash=None, only_new_turn=False, reason='', lock_needs_owner=False,
):
    """Update active.json while the caller ALREADY holds exclusive(binding_path(session))."""
    path = binding_path(session)
    record = read_binding(session)
    if record is None:
        if waiting:
            raise NotVerified('Нет активной задачи, чтобы отметить ожидание.')
        return
    if waiting:
        if expected is None or expected != record['revision']:
            raise NotVerified('Ожидание относится к другой редакции задачи.')
        try:
            st_wait = read_session_state(session)
            had_needs_owner = bool(st_wait.get('needs_owner'))
        except (NotVerified, ValueError, OSError):
            st_wait, had_needs_owner = None, True
        record['waiting'] = True
        record['wait_reason'] = (reason or '').strip()
        if had_needs_owner:
            _lock_binding_for_needs_owner(record)
        for entry in record['repos'].values():
            entry.pop('finish', None)
        write_record(path, record)
        if st_wait is not None and had_needs_owner:
            try:
                st_wait['needs_owner'] = False
                write_session_state(session, st_wait)
            except (NotVerified, ValueError, OSError):
                pass
        for root_str in record['repos']:
            _refresh_watched_baseline_locked(session, root_str)
        return
    locked_now = _lock_binding_for_needs_owner(record) if lock_needs_owner else False
    if only_new_turn:
        turn_closed = bool(record.get('turn_closed'))
        prev_hash = record.get('prompt_hash')
        if not turn_closed and prev_hash is not None and prompt_hash == prev_hash:
            if locked_now:
                write_record(path, record)
            return
        if prev_hash is None and not turn_closed:
            record['prompt_hash'] = prompt_hash
            write_record(path, record)
            return
    record['revision'] = secrets.token_hex(16)
    record['waiting'] = False
    record['wait_reason'] = ''
    record['turn_closed'] = False
    if prompt_hash is not None:
        record['prompt_hash'] = prompt_hash
    for entry in record['repos'].values():
        entry.pop('finish', None)
    write_record(path, record)


def update_binding(session, *, waiting, expected=None, prompt_hash=None, only_new_turn=False, reason=''):
    path = binding_path(session)
    if waiting and (not isinstance(expected, str) or not expected.strip()):
        raise NotVerified('Ожидание относится к другой редакции задачи.')
    if not _path_exists_strict(path):
        if waiting:
            raise NotVerified('Нет активной задачи, чтобы отметить ожидание.')
        return
    with exclusive(path, blocking=True):
        _update_binding_locked(
            session, waiting=waiting, expected=expected,
            prompt_hash=prompt_hash, only_new_turn=only_new_turn, reason=reason,
        )


def stop_turn_outcome(
    session, binding=None, *,
    turn_closed=None, increment_blocks=False, needs_owner=None,
    cap_at=None, unfinished_idle_pause=None, expected_prompt_hash=None,
    expected_turn_seq=None, require_waiting=False, close_if_waiting=False, close_waiting_turn=True,
    only_if_unconfirmed_tier=False, deadline=None,
):
    """Atomically evaluate and update turn/binding state under exclusive lock.

    Returns (status, stop_blocks, wait_reason) where status is one of:
    'updated', 'waiting', 'not_waiting', 'stale_turn', 'unbound', 'stale_revision'.
    """
    path = binding_path(session)
    expected_rev = binding['revision'] if isinstance(binding, dict) else None
    with exclusive(path, blocking=True, timeout=_lock_timeout_for(deadline)):
        try:
            state = read_session_state(session)
            state_corrupt = False
        except (NotVerified, ValueError, OSError, KeyError, TypeError):
            state = None
            state_corrupt = True

        if state_corrupt:
            if require_waiting:
                raise NotVerified('Состояние сессии повреждено при проверке ожидания.')
            cpath = corrupt_blocks_path(session)
            cpath.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                cur_blocks = int(cpath.read_text(encoding='utf-8').strip()) if cpath.exists() else 0
            except (ValueError, OSError):
                cur_blocks = 0
            if increment_blocks:
                cur_blocks += 1
                cpath.write_text(f'{cur_blocks}\n', encoding='utf-8')
            return 'updated', cur_blocks, ''

        cur_blocks = int(state.get('stop_blocks', 0))
        if expected_turn_seq == -1:
            # Caller failed to capture start_turn_seq (e.g. transient EIO); never mutate the live turn!
            return 'unknown_turn', cur_blocks, ''
        if (
            (expected_prompt_hash is not None and state.get('prompt_hash') != expected_prompt_hash)
            or (expected_turn_seq is not None and int(state.get('turn_seq', 0)) != expected_turn_seq)
        ):
            return 'stale_turn', cur_blocks, ''
        if only_if_unconfirmed_tier and state.get('owner_tier') in ('t1', 't2') and state.get('watched_baselines'):
            return 'stale_turn', cur_blocks, ''

        current = None
        binding_corrupt = False
        try:
            current = read_binding(session)
        except (NotVerified, ValueError, OSError, KeyError, TypeError):
            if require_waiting:
                raise NotVerified('Привязка сессии повреждена при проверке ожидания.') from None
            binding_corrupt = True

        if require_waiting or close_if_waiting:
            if current is None:
                if require_waiting or (expected_rev is not None and not binding_corrupt):
                    return 'unbound', cur_blocks, ''
            elif current.get('waiting'):
                if close_waiting_turn:
                    state['turn_closed'] = True
                    state['unfinished_idle_pause'] = False
                    write_session_state(session, state)
                    current['turn_closed'] = True
                    if state.get('needs_owner'):
                        _lock_binding_for_needs_owner(current)
                    write_record(path, current)
                wait_msg = current.get('wait_reason') or ''
                if state.get('needs_owner'):
                    owner_note = 'ВНИМАНИЕ: после фиксации ожидания возник флаг needs_owner — проверьте внешние репозитории.'
                    wait_msg = f'{wait_msg} ({owner_note})' if wait_msg else owner_note
                return 'waiting', cur_blocks, wait_msg
            elif require_waiting:
                return 'not_waiting', cur_blocks, ''

        if expected_rev is not None and current is not None and current.get('revision') != expected_rev:
            return 'stale_revision', cur_blocks, ''

        if turn_closed is not None:
            state['turn_closed'] = turn_closed
        if increment_blocks:
            state['stop_blocks'] = cur_blocks + 1
            if cap_at is not None and state['stop_blocks'] > cap_at:
                state['turn_closed'] = True
                state['needs_owner'] = True
        if needs_owner is not None:
            state['needs_owner'] = needs_owner
        if unfinished_idle_pause is not None:
            state['unfinished_idle_pause'] = unfinished_idle_pause
        write_session_state(session, state)

        if current is not None and (expected_rev is None or current.get('revision') == expected_rev):
            if turn_closed is not None:
                current['turn_closed'] = turn_closed
            if increment_blocks and cap_at is not None and state['stop_blocks'] > cap_at:
                current['turn_closed'] = True
            if state.get('needs_owner'):
                _lock_binding_for_needs_owner(current)
            write_record(path, current)
        return 'updated', int(state.get('stop_blocks', 0)), ''


def mark_turn_state(session, binding=None, **kwargs):
    """Update session/binding turn counters atomically without ever overwriting corrupt state or a newer turn."""
    _, blocks, _ = stop_turn_outcome(session, binding, **kwargs)
    return blocks
