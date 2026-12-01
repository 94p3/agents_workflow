"""Check execution, snapshot proof verification, review receipt validation, manual acceptance, and finish."""

from contextlib import ExitStack, nullcontext
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import stat
import subprocess
import time

from . import rt
from ._verify_guardian import spawn_guarded, term_signal_exit
from .constants import (
    MANIFEST,
    OBSERVATION_FIELDS,
    REQUIRED_RECEIPT_FIELDS,
    TIER_RANK,
    VALID_STAGES,
    VALID_WRAPPERS,
    NotVerified,
    parse_verdict,
    sha,
)
from .git_state import (
    _git_timeout_for,
    _reject_duplicate_json_keys,
    check_environment,
    fingerprint,
    manifest_requires_results_review,
    read_control,
    repository,
    settings,
)
from .session_store import (
    _lock_timeout_for,
    _refresh_watched_baseline_locked,
    binding_path,
    exclusive,
    read_binding,
    read_session_state,
    receipt_path,
    reviews_directory,
    reviews_lock_path,
    state_directory,
    write_record,
)


def _verifier_digest():
    """Hash harness.py plus all qh/*.py modules so any verifier code change invalidates prior verify receipts."""
    pkg_dir = Path(__file__).resolve().parent
    facade = pkg_dir.parent / 'harness.py'
    digest = hashlib.sha256()
    paths = [facade, *sorted(pkg_dir.glob('*.py'))]
    for item in paths:
        if item.is_file():
            digest.update(item.name.encode('utf-8'))
            digest.update(b'\0')
            digest.update(item.read_bytes())
            digest.update(b'\0')
    return digest.hexdigest()


def identity(raw, root, *, budget_seconds=None):
    fp_fn = rt('fingerprint', fingerprint)
    if budget_seconds is not None and fp_fn is fingerprint:
        wt = fp_fn(root, budget_seconds=budget_seconds)
    else:
        wt = fp_fn(root)
    return {
        'root': str(root),
        'manifest': sha(raw),
        'worktree': wt,
        'verifier': _verifier_digest(),
    }


def check_log_path(root, check_id, run_id=None):
    key = sha((f'{root}\0{check_id}').encode())[:16]
    suffix = f'-{run_id}' if run_id else ''
    return state_directory() / 'logs' / f'{check_id}-{key}{suffix}.log'


def execute(root, check):
    explicit_log = check.get('_log_path')
    log_path = Path(explicit_log) if explicit_log else check_log_path(root, check['id'], run_id=secrets.token_hex(4))
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    lock_fd = check.get('_lock_fd')
    extra_fds = (lock_fd,) if isinstance(lock_fd, int) and not isinstance(lock_fd, bool) else ()

    with term_signal_exit():
        try:
            fd = os.open(log_path, flags, 0o600)
        except FileExistsError:
            log_path = check_log_path(root, check['id'], run_id=secrets.token_hex(6))
            fd = os.open(log_path, flags, 0o600)
        with os.fdopen(fd, 'wb') as out_stream:
            with spawn_guarded(
                check['argv'],
                cwd=root,
                env=check_environment(),
                stdin=subprocess.DEVNULL,
                stdout=out_stream,
                stderr=subprocess.STDOUT,
                extra_pass_fds=extra_fds,
            ) as (guardian, get_result):
                guardian.wait(timeout=check.get('timeout', 120))
                child_rc, group_gone = get_result()
                if child_rc is None or not group_gone:
                    return 137
                return (128 - child_rc) if child_rc < 0 else child_rc


def task_revision(binding, repo_root):
    if not binding:
        return None
    target_root = str(repo_root)
    entry = binding.get('repos', {}).get(target_root)
    if not entry:
        return None
    return {
        'root': target_root,
        'manifest': entry['manifest'],
        'revision': binding['revision'],
        'waiting': binding['waiting'],
    }


def verify(root, approved, session=None):
    root = Path(root).resolve()
    raw, checks, _ = settings(root)
    if sha(raw) != approved:
        raise NotVerified('SHA проверенного manifest не совпал. Команды не запускались.')
    path = receipt_path(root, session)
    binding = read_binding(session) if session is not None else None
    repo_key = str(root)
    if session is not None:
        repo_entry = binding['repos'].get(repo_key) if binding else None
        if (not binding or not repo_entry or repo_entry['manifest'] != approved
                or repo_entry.get('manifest_needs_reapproval') or repo_entry.get('manifest_error')
                or repo_entry.get('tier_violation') or binding['waiting']):
            raise NotVerified('Привяжите текущую задачу и проверенный manifest к этой сессии.')
    exec_fn = rt('execute', execute)
    with exclusive(receipt_path(root)) as verify_lock_fd:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.unlink(missing_ok=True)
        before = identity(raw, root)
        completed = []
        run_id = secrets.token_hex(4)
        for check in checks:
            print('Проверка', check['id'], flush=True)
            attempt_log = check_log_path(root, check['id'], run_id=run_id)
            try:
                code = exec_fn(root, {**check, '_log_path': str(attempt_log), '_lock_fd': verify_lock_fd})
            except subprocess.TimeoutExpired:
                raise NotVerified(
                    f'Проверка {check["id"]} превысила тайм-аут ({check.get("timeout", 120)}с). Лог: {attempt_log}'
                ) from None
            if code:
                raise NotVerified(f'Проверка {check["id"]} завершилась с кодом {code}. Лог: {attempt_log}')
            completed.append(check['id'])
        if read_control(root / MANIFEST) != raw or identity(raw, root) != before:
            raise NotVerified('Снимок изменился во время прогона. Нужен повтор.')
        if session is not None and task_revision(read_binding(session), root) != task_revision(binding, root):
            raise NotVerified('Во время прогона пришло новое указание. Нужен повтор.')
        write_record(path, {'identity': before, 'passed': completed, 'binding': task_revision(binding, root)})
    if session is not None:
        with exclusive(binding_path(session), blocking=True):
            _refresh_watched_baseline_locked(session, root)
    else:
        print('Примечание: verify запущен без --session; для закрытия вооружённой сессии передайте --session <id>.', flush=True)
    print(f'Подтверждены {len(completed)} проверок на текущем снимке {before["worktree"][:12]}.')


def current_proof_details(session, binding, repo_root, *, budget_deadline=None):
    """Return (proof_sha, manual, worktree, raw_manifest) when verify proof is fresh, else None."""
    target_root = Path(repo_root)
    entry = binding['repos'].get(str(target_root))
    if not entry:
        raise NotVerified(f'Репозиторий {target_root} не привязан к задаче.')
    if entry.get('tier_violation'):
        raise NotVerified(entry['tier_violation'])
    if entry.get('manifest_error'):
        raise NotVerified(f'Невалидный {MANIFEST} в {target_root}: {entry["manifest_error"]}')
    if entry.get('manifest_needs_reapproval'):
        raise NotVerified(f'{MANIFEST} в {target_root} изменён; повторите describe и arm --manifest-sha.')
    if repository(target_root, timeout=_git_timeout_for(budget_deadline)) != target_root:
        raise NotVerified('Рабочая копия текущей задачи недоступна.')
    raw, checks, manual = settings(target_root)
    receipt_bytes = read_control(receipt_path(target_root, session))
    receipt = json.loads(receipt_bytes)
    expected_rev = task_revision(binding, target_root)
    budget_sec = None
    if budget_deadline is not None:
        rem = budget_deadline - time.monotonic()
        if rem <= 0:
            raise NotVerified('Исчерпан бюджет времени проверки готовности.')
        budget_sec = rem
    if (entry['manifest'] == sha(raw) and receipt['binding'] == expected_rev
            and receipt['identity'] == identity(raw, target_root, budget_seconds=budget_sec)
            and receipt['passed'] == [item['id'] for item in checks]
            and task_revision(read_binding(session), target_root) == expected_rev):
        return sha(receipt_bytes), manual, receipt['identity']['worktree'], raw
    return None


MAX_INFLIGHT_META_BYTES = 16_384


def _read_inflight_meta(fd):
    corrupt = {
        'session': '', 'report_path': '', 'run_id': '', 'status': 'CORRUPT',
        'packet_sha256': '', 'stage': '', 'provider_family': '', 'base_model': '',
        'tier': '', 'acceptance_sha256': '',
    }
    try:
        raw_meta = os.pread(fd, MAX_INFLIGHT_META_BYTES + 1, 0)
        if not raw_meta or len(raw_meta) > MAX_INFLIGHT_META_BYTES:
            return corrupt
        # Strict UTF-8 decoding (matching _review_receipts.py): never substitute U+FFFD into session/report_path.
        meta = json.loads(raw_meta.decode('utf-8'))
        if not isinstance(meta, dict):
            return corrupt
        parsed = dict(corrupt)
        for key in parsed:
            if key == 'status':
                continue
            val = meta.get(key)
            if isinstance(val, str):
                parsed[key] = val
        raw_status = meta.get('status')
        if isinstance(raw_status, str) and raw_status in ('0', '1', 'B'):
            parsed['status'] = raw_status
        return parsed
    except (OSError, ValueError):
        return corrupt


def _nonempty_regular_file(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


def _check_review_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise NotVerified('Исчерпан бюджет времени проверки квитанций ревью.')


def _report_or_preserved_temp_exists(resolved_rp, *, deadline=None):
    _check_review_deadline(deadline)
    rpath = Path(resolved_rp)
    if _nonempty_regular_file(rpath):
        return True
    prefix = f'.{rpath.name}.'
    try:
        with os.scandir(rpath.parent) as entries:
            for entry in entries:
                _check_review_deadline(deadline)
                if entry.name.startswith(prefix) and _nonempty_regular_file(Path(entry.path)):
                    return True
    except OSError:
        return False
    return False


def _inflight_recovered_by_retry(meta, lock_mtime, valid_code, valid_results, expected_acceptance_sha):
    """Classify retry recovery for an unreceipted inflight marker: 'recovered', 'superseded' (keep marker), or None."""
    if lock_mtime is None:
        return None
    m_status = meta['status']
    m_stage = meta['stage']
    m_fam = meta['provider_family']
    m_base = meta['base_model']
    m_tier = meta['tier']
    m_pkt = meta['packet_sha256']
    m_acc = meta['acceptance_sha256']
    if m_stage not in ('code', 'results') or not (m_fam and m_base and m_tier and m_pkt) or m_tier not in TIER_RANK:
        return None
    stale_results_acc = (
        m_stage == 'results'
        and expected_acceptance_sha is not None
        and bool(m_acc)
        and m_acc != expected_acceptance_sha
    )
    # Lost code BLOCK, results BLOCK on unchanged acceptance, and corrupt/invalid markers ('CORRUPT') NEVER auto-clear!
    if m_status == 'B':
        if not stale_results_acc:
            return None
    elif m_status != '1':
        return None
    pool = valid_code if m_stage == 'code' else valid_results
    for rec in pool:
        if rec.get('provider_family') != m_fam or rec.get('base_model') != m_base:
            continue
        if TIER_RANK.get(rec.get('tier'), 0) < TIER_RANK[m_tier]:
            continue
        if float(rec.get('started_at', 0.0)) < lock_mtime:
            continue
        if m_stage == 'results':
            if expected_acceptance_sha is not None:
                if rec.get('acceptance_sha256') != expected_acceptance_sha:
                    continue
            elif (rec.get('acceptance_sha256') or '') != m_acc:
                continue
            if not stale_results_acc and rec.get('packet_sha256') != m_pkt:
                continue
        elif rec.get('packet_sha256') != m_pkt:
            continue
        # Keep stale results markers on disk so rolling acceptance.json back to an earlier blocked version still blocks!
        return 'superseded' if stale_results_acc else 'recovered'
    return None


def _list_review_entries(rdir, *, deadline=None):
    """Enumerate review receipts and inflight markers in one fail-closed scandir pass."""
    _check_review_deadline(deadline)
    json_paths = []
    lock_paths = []
    try:
        with os.scandir(rdir) as entries:
            for entry in entries:
                _check_review_deadline(deadline)
                name = entry.name
                if name.endswith('.json'):
                    json_paths.append(Path(entry.path))
                elif name.startswith('inflight-') and name.endswith('.lock'):
                    lock_paths.append(Path(entry.path))
    except OSError as error:
        raise NotVerified(f'Не удалось прочитать каталог квитанций ревью {rdir}: {error}') from None
    json_paths.sort()
    lock_paths.sort()
    return json_paths, lock_paths


def _check_inflight_reviews(
    rdir, snap, expected_session=None, *,
    valid_code=(), valid_results=(), recorded_run_ids=frozenset(), unscoped_run_ids=frozenset(),
    expected_acceptance_sha=None, lock_paths=None, deadline=None,
):
    """Block closure while a live reviewer holds inflight-*.lock OR an interrupted review left an unreceipted result."""
    active = []
    unreceipted = []
    if lock_paths is None:
        _, lock_paths = _list_review_entries(rdir, deadline=deadline)
    for lock_path in lock_paths:
        _check_review_deadline(deadline)
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        except OSError as error:
            unreceipted.append(f'{lock_path.name} ({error.strerror or error})')
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                meta = _read_inflight_meta(fd)
            finally:
                os.close(fd)
            if meta['stage'] == 'plan':
                continue
            if expected_session and meta['session'] and meta['session'] != expected_session:
                continue
            active.append(lock_path.name)
            continue
        try:
            meta = _read_inflight_meta(fd)
            # Never touch or delete another session's inflight marker.
            if expected_session and meta['session'] and meta['session'] != expected_session:
                continue
            if meta['stage'] == 'plan':
                lock_path.unlink(missing_ok=True)
                continue
            keep_marker = False
            resolved_rp = ''
            if meta['report_path']:
                try:
                    resolved_rp = str(Path(meta['report_path']).expanduser().resolve())
                except OSError:
                    resolved_rp = meta['report_path']
            report_exists = bool(resolved_rp) and _report_or_preserved_temp_exists(resolved_rp, deadline=deadline)
            has_unreceipted_result = (meta['status'] != '0') or report_exists
            if has_unreceipted_result:
                already_published = bool(meta['run_id']) and (
                    (meta['run_id'] in recorded_run_ids)
                    or (not meta['session'] and meta['run_id'] in unscoped_run_ids)
                )
                if not already_published:
                    try:
                        lock_mtime = os.fstat(fd).st_mtime
                    except OSError:
                        lock_mtime = None
                    recovery = _inflight_recovered_by_retry(
                        meta, lock_mtime, valid_code, valid_results, expected_acceptance_sha,
                    )
                    if recovery == 'recovered':
                        already_published = True
                    elif recovery == 'superseded':
                        already_published = True
                        keep_marker = True
                if not already_published:
                    keep_marker = True
                    label = Path(resolved_rp).name if resolved_rp else lock_path.name
                    unreceipted.append(label)
            if not keep_marker:
                lock_path.unlink(missing_ok=True)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    _check_review_deadline(deadline)
    if active:
        raise NotVerified(
            f'На снимке {snap} ещё выполняется независимое ревью ({", ".join(active)}); '
            'дождитесь его завершения перед закрытием задачи.'
        )
    if unreceipted:
        raise NotVerified(
            f'На снимке {snap} зафиксирован результат ревью без опубликованной квитанции '
            f'({", ".join(unreceipted)}); проверьте вердикт и повторите ревью (для потерянного BLOCK нужен новый снимок или wait --reason).'
        )


def _read_valid_receipt_report(rec, *, deadline=None):
    _check_review_deadline(deadline)
    report_path = rec.get('report_path')
    log_path = rec.get('log_path')
    report_sha = rec.get('report_sha256')
    if not isinstance(report_path, str) or not isinstance(log_path, str) or not isinstance(report_sha, str):
        return None
    rpath, lpath = Path(report_path), Path(log_path)
    try:
        if not rpath.is_file() or rpath.is_symlink() or not lpath.is_file() or lpath.is_symlink():
            return None
        chunks = []
        digest = hashlib.sha256()
        with os.fdopen(os.open(rpath, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                return None
            while True:
                _check_review_deadline(deadline)
                block = stream.read(65536)
                if not block:
                    break
                chunks.append(block)
                digest.update(block)
        _check_review_deadline(deadline)
        return b''.join(chunks) if digest.hexdigest() == report_sha else None
    except OSError:
        return None


def _receipt_files_valid(rec, *, deadline=None):
    return _read_valid_receipt_report(rec, deadline=deadline) is not None


def _scan_review_receipts(
    rdir, root, worktree, tier, min_timestamp, expected_session, expected_acceptance_sha, *, json_paths=None, deadline=None,
):
    """Parse, validate, and partition review receipts under rdir in one pass."""
    valid_code = []
    valid_results = []
    blockers = []
    stale_results_blockers = []
    unknown_blockers = []
    recorded_run_ids = set()
    unscoped_run_ids = set()
    unscoped_count = 0

    if json_paths is None:
        json_paths, _ = _list_review_entries(rdir, deadline=deadline)
    for item in json_paths:
        _check_review_deadline(deadline)
        try:
            rec = json.loads(read_control(item))
        except (NotVerified, ValueError, OSError):
            blockers.append(f'повреждённая квитанция ({item.name})')
            continue
        if not isinstance(rec, dict):
            blockers.append(f'неполная схема квитанции ({item.name})')
            continue
        rec_sess = rec.get('session')
        if expected_session and isinstance(rec_sess, str) and rec_sess and rec_sess != expected_session:
            continue
        if not REQUIRED_RECEIPT_FIELDS.issubset(rec.keys()):
            blockers.append(f'неполная схема квитанции ({item.name})')
            continue
        ts_val = rec['timestamp']
        started_val = rec['started_at']
        if (not isinstance(ts_val, (int, float)) or isinstance(ts_val, bool) or not math.isfinite(ts_val)
                or not isinstance(started_val, (int, float)) or isinstance(started_val, bool) or not math.isfinite(started_val)
                or not all(isinstance(rec[k], str) and rec[k] for k in ('repo_root', 'worktree', 'model', 'base_model', 'provider_family'))
                or rec['repo_root'] != str(root) or rec['worktree'] != worktree
                or rec['mode'] != 'repo-readonly' or rec['wrapper'] not in VALID_WRAPPERS
                or rec['stage'] not in VALID_STAGES):
            blockers.append(f'несоответствующие метаданные квитанции ({item.name})')
            continue
        stage = rec['stage']
        if stage == 'plan':
            continue
        if expected_session and rec.get('session') != expected_session:
            if not rec.get('session'):
                if not min_timestamp or float(started_val) >= min_timestamp:
                    unscoped_count += 1
                # Track published unscoped run_ids separately so an already-published unscoped marker never stalls other sessions.
                if isinstance(rec.get('run_id'), str) and rec['run_id'] and (
                    rec['verdict'] in ('BLOCK', 'UNKNOWN')
                    or (rec['verdict'] in ('CLEAN', 'CONCERNS') and _receipt_files_valid(rec, deadline=deadline))
                ):
                    unscoped_run_ids.add(rec['run_id'])
            continue
        if min_timestamp and float(started_val) < min_timestamp:
            continue
        verdict = rec['verdict']
        if verdict in ('BLOCK', 'UNKNOWN'):
            if isinstance(rec.get('run_id'), str) and rec['run_id']:
                recorded_run_ids.add(rec['run_id'])
            rname = Path(rec.get('report_path', item.name)).name if isinstance(rec.get('report_path'), str) else item.name
            label = f'{rec.get("model", "?")}({stage})={verdict} ({rname})'
            rec_acc = rec.get('acceptance_sha256')
            if (stage == 'results' and expected_acceptance_sha is not None
                    and isinstance(rec_acc, str) and rec_acc and rec_acc != expected_acceptance_sha):
                stale_results_blockers.append((rec['provider_family'], rec['base_model'], float(ts_val), label))
            elif verdict == 'UNKNOWN':
                # Format-parse UNKNOWN (including stage=results on current acceptance) can be superseded ONLY by a same-packet retry started after UNKNOWN;
                # genuine BLOCK verdicts remain strictly immutable on code snapshots and unchanged acceptance.
                unknown_blockers.append((
                    rec['provider_family'], rec['base_model'], stage,
                    rec.get('packet_sha256') or '', float(ts_val), label,
                ))
            else:
                blockers.append(label)
            continue
        if verdict not in ('CLEAN', 'CONCERNS'):
            blockers.append(f'{rec.get("model", "?")}({stage})=INVALID_VERDICT ({item.name})')
            continue
        raw_report = _read_valid_receipt_report(rec, deadline=deadline)
        if raw_report is None:
            continue
        # Re-verify current verdict parser against the SHA-verified report bytes (catches legacy receipts hiding BLOCK).
        parsed_v = parse_verdict(raw_report.decode('utf-8', errors='replace'))
        if parsed_v == 'BLOCK':
            if isinstance(rec.get('run_id'), str) and rec['run_id']:
                recorded_run_ids.add(rec['run_id'])
            rname = Path(rec.get('report_path', item.name)).name if isinstance(rec.get('report_path'), str) else item.name
            blockers.append(f'{rec.get("model", "?")}({stage})=BLOCK ({rname})')
            continue
        # Record verified run_id BEFORE tier filtering so an already-published T1 run's dead marker never stalls T1->T2 upgrade.
        if isinstance(rec.get('run_id'), str) and rec['run_id']:
            recorded_run_ids.add(rec['run_id'])
        rec_tier = rec['tier']
        if tier == 't2' and rec_tier != 't2':
            continue
        if tier == 't1' and rec_tier not in ('t1', 't2'):
            continue
        if stage == 'code':
            valid_code.append(rec)
        elif stage == 'results':
            valid_results.append(rec)
    _check_review_deadline(deadline)

    for b_fam, b_base, b_ts, b_label in stale_results_blockers:
        superseded = any(
            r.get('provider_family') == b_fam
            and r.get('base_model') == b_base
            and r.get('acceptance_sha256') == expected_acceptance_sha
            and float(r.get('started_at', 0.0)) >= b_ts
            for r in valid_results
        )
        if not superseded:
            blockers.append(b_label)
    for u_fam, u_base, u_stage, u_pkt, u_ts, u_label in unknown_blockers:
        pool = valid_code if u_stage == 'code' else valid_results
        superseded = bool(u_pkt) and any(
            r.get('provider_family') == u_fam
            and r.get('base_model') == u_base
            and r.get('packet_sha256') == u_pkt
            and (u_stage != 'results' or expected_acceptance_sha is None or r.get('acceptance_sha256') == expected_acceptance_sha)
            and float(r.get('started_at', 0.0)) >= u_ts
            for r in pool
        )
        if not superseded:
            blockers.append(u_label)
    return valid_code, valid_results, blockers, unscoped_count, recorded_run_ids, unscoped_run_ids


def _verify_code_quotas(valid_code, tier, author_set, snap, unscoped_count):
    by_model = {}
    for rec in valid_code:
        fam = rec.get('provider_family') or 'unknown'
        base = rec.get('base_model') or rec.get('model') or ''
        if fam == 'unknown' or not base:
            continue
        by_model[(fam, base)] = rec
    distinct = list(by_model.values())
    families = {r['provider_family'] for r in distinct}
    unscoped_hint = (
        f' (пропущено квитанций без --session: {unscoped_count}; в Antigravity передавайте --session <id>)'
        if unscoped_count else ''
    )
    if tier == 't2':
        if len(distinct) < 3:
            raise NotVerified(
                f'Недостаточно T2-ревью кода на финальном снимке {snap}: {len(distinct)}/3 '
                f'(семейств: {len(families)}, модели: {", ".join(sorted(r["base_model"] for r in distinct)) or "нет"}){unscoped_hint}.'
            )
        if author_set:
            if len(families) < 2:
                raise NotVerified(
                    f'Нарушена кросс-семейность T2 на снимке {snap}: все ревью из одного семейства ({", ".join(sorted(families))}){unscoped_hint}.'
                )
            cross_count = sum(1 for r in distinct if r['provider_family'] not in author_set)
            if cross_count < 2:
                raise NotVerified(
                    f'Недостаточно кросс-семейных T2-ревью на снимке {snap}: {cross_count}/2 вне семейства автора '
                    f'({", ".join(sorted(author_set))}){unscoped_hint}.'
                )
        elif len(families) < 3:
            raise NotVerified(
                f'Семейство автора не определено; для гарантированной кросс-семейности T2 на снимке {snap} '
                f'требуются 3 разных семейства моделей (сейчас: {len(families)}){unscoped_hint}.'
            )
    elif tier == 't1':
        if author_set:
            if not any(r['provider_family'] not in author_set for r in distinct):
                raise NotVerified(
                    f'Для T1 на снимке {snap} нужно минимум 1 кросс-семейное ревью кода вне семейства автора '
                    f'({", ".join(sorted(author_set))}){unscoped_hint}.'
                )
        elif len(families) < 2:
            raise NotVerified(
                f'Семейство автора не определено; для гарантированной кросс-семейности T1 на снимке {snap} '
                f'нужны ревью минимум из 2 разных семейств (сейчас: {len(families)}){unscoped_hint}.'
            )


def _verify_results_quotas(valid_results, author_set, snap, expected_acceptance_sha):
    res_valid = [r for r in valid_results if r.get('provider_family') and r['provider_family'] != 'unknown']
    if expected_acceptance_sha is not None:
        res_valid = [r for r in res_valid if r.get('acceptance_sha256') == expected_acceptance_sha]
    if author_set:
        if not any(r['provider_family'] not in author_set for r in res_valid):
            raise NotVerified(
                f'Для задачи со стендом/железом/UI (require_results_review=true) на снимке {snap} '
                f'нужно минимум 1 кросс-семейное ревью результатов (--stage results'
                f'{", --acceptance <json>" if expected_acceptance_sha else ""}) вне семейства автора '
                f'({", ".join(sorted(author_set))}).'
            )
    else:
        res_families = {r['provider_family'] for r in res_valid}
        if len(res_families) < 2:
            raise NotVerified(
                f'Семейство автора не определено; для гарантированной кросс-семейности '
                f'require_results_review=true на снимке {snap} нужны --stage results ревью минимум из '
                f'2 разных семейств (сейчас: {len(res_families)}).'
            )


def check_reviews(
    root, worktree, tier, author_families=(), *,
    min_timestamp=0.0, expected_session=None, require_results_review=False,
    expected_acceptance_sha=None, reviews_locked=False, deadline=None,
):
    """Verify full-repo final-snapshot code (and optional results) review receipts under reviews.lock."""
    if tier == 't0':
        return
    _check_review_deadline(deadline)
    rdir = reviews_directory(root, worktree)
    author_set = {f for f in author_families if f}
    snap = worktree[:12]
    if not rdir.is_dir():
        needed = (
            '3 полных --repo T2-ревью кода (≥2 семейства, ≥2 кросс-семейных)'
            if tier == 't2' else '1 полное --repo кросс-семейное ревью кода'
        )
        raise NotVerified(f'Отсутствуют квитанции независимых ревью на снимке {snap}: нужно {needed}.')
    lock_ctx = nullcontext() if reviews_locked else exclusive(
        reviews_lock_path(root), blocking=True, timeout=_lock_timeout_for(deadline),
    )
    with lock_ctx:
        _check_review_deadline(deadline)
        json_paths, lock_paths = _list_review_entries(rdir, deadline=deadline)
        valid_code, valid_results, blockers, unscoped_count, recorded_run_ids, unscoped_run_ids = _scan_review_receipts(
            rdir, root, worktree, tier, min_timestamp, expected_session, expected_acceptance_sha,
            json_paths=json_paths, deadline=deadline,
        )
        _check_inflight_reviews(
            rdir, snap,
            expected_session=expected_session,
            valid_code=valid_code,
            valid_results=valid_results,
            recorded_run_ids=recorded_run_ids,
            unscoped_run_ids=unscoped_run_ids,
            expected_acceptance_sha=expected_acceptance_sha,
            lock_paths=lock_paths,
            deadline=deadline,
        )
    _check_review_deadline(deadline)
    if blockers:
        raise NotVerified(
            f'На снимке {snap} зафиксирован незакрытый вердикт/сбой ревью: {", ".join(blockers)}. '
            'Исправьте дефекты (новый снимок) или зафиксируйте спорный блокер через wait --reason.'
        )
    _verify_code_quotas(valid_code, tier, author_set, snap, unscoped_count)
    if require_results_review:
        _verify_results_quotas(valid_results, author_set, snap, expected_acceptance_sha)
    _check_review_deadline(deadline)


def acceptance_digest(path, manual, expected_worktree=None):
    raw = read_control(path)
    records = json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)
    if (not isinstance(records, dict) or set(records) != set(manual)
            or any(not isinstance(record, dict) or set(record) != OBSERVATION_FIELDS
                   or any(not isinstance(value, str) or not value.strip() for value in record.values())
                   for record in records.values())):
        raise NotVerified('Для каждого ручного ID запишите критерий, версию, действие, наблюдение и исход.')
    if any(record['outcome'] != 'passed' for record in records.values()):
        raise NotVerified('Не все обязательные ручные проверки пройдены.')
    if expected_worktree is not None:
        snap = expected_worktree[:12]
        if any(snap not in record['version'] for record in records.values()):
            raise NotVerified(f'Версия ручной приёмки должна содержать идентификатор текущего снимка ({snap}).')
    return sha(raw)


def finish(session, expected, acceptance=None, repo=None):
    path = binding_path(session)
    if not isinstance(expected, str) or not expected.strip():
        raise NotVerified('Закрытие задачи требует свежей проверки этой редакции.')
    with exclusive(path, blocking=True):
        binding = read_binding(session)
        if not binding or binding['waiting'] or binding['revision'] != expected:
            raise NotVerified('Закрытие задачи требует свежей проверки этой редакции.')
        state = read_session_state(session)
        tier = binding.get('tier', 't2')
        owner_tier = state.get('owner_tier')
        if owner_tier in ('t1', 't2') and TIER_RANK[owner_tier] > TIER_RANK[tier]:
            tier = owner_tier
        author_families = state.get('author_families', [])
        created_at = binding.get('created_at', 0.0)
        if type(created_at) not in (int, float) or not math.isfinite(created_at) or created_at <= 0.0:
            raise NotVerified(
                'У привязки задачи отсутствует положительное время создания (created_at); '
                'перевооружите задачу через harness.py arm для обновления отсчёта свежести квитанций.'
            )
        min_ts = max(0.0, float(created_at) - 1.0)

        target_roots = [str(Path(repo).resolve())] if repo else sorted(binding['repos'].keys())
        for root_str in target_roots:
            if root_str not in binding['repos']:
                raise NotVerified(f'Репозиторий {root_str} не привязан к текущей сессии.')

        candidates = {}
        with ExitStack() as stack:
            for root_str in target_roots:
                stack.enter_context(exclusive(receipt_path(Path(root_str)), blocking=True))
            for root_str in target_roots:
                stack.enter_context(exclusive(reviews_lock_path(Path(root_str)), blocking=True))
            for root_str in target_roots:
                details = current_proof_details(session, binding, root_str)
                if details is None:
                    raise NotVerified(f'Закрытие задачи требует свежей проверки {root_str} в этой редакции.')
                digest, manual, worktree, raw_manifest = details
                req_res = manifest_requires_results_review(raw_manifest)
                cand = {'proof': digest, 'worktree': worktree}
                acc_digest = None
                if manual:
                    if acceptance is None:
                        raise NotVerified(f'Приложите запись ручной приёмки для {root_str} через --acceptance.')
                    evidence = Path(acceptance).absolute()
                    acc_digest = acceptance_digest(evidence, manual, worktree)
                    cand.update(acceptance=str(evidence), digest=acc_digest)
                check_reviews(
                    Path(root_str), worktree, tier, author_families,
                    min_timestamp=min_ts, expected_session=session,
                    require_results_review=req_res,
                    expected_acceptance_sha=acc_digest,
                    reviews_locked=True,
                )
                candidates[root_str] = cand

        repos = dict(binding['repos'])
        for root_str, cand in candidates.items():
            repos[root_str] = {**repos[root_str], 'finish': cand}
        updated = {**binding, 'tier': tier, 'repos': repos}
        write_record(path, updated)
        for root_str in candidates:
            _refresh_watched_baseline_locked(session, root_str)
