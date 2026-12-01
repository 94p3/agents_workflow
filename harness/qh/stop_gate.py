"""Stop-hook verification, two-phase atomic session closure, and post-close session reset."""

from contextlib import ExitStack
import math
from pathlib import Path
import subprocess
import time

from . import rt
from .constants import (
    HEAD_ERROR,
    MAX_STOP_BLOCKS,
    TIER_RANK,
    NotVerified,
    sha,
)
from .git_state import (
    _current_head,
    _git_timeout_for,
    _tree_stat_digest,
    manifest_requires_results_review,
    read_control,
    settings,
)
from .session_store import (
    _cleanup_dirty_snapshots,
    _lock_timeout_for,
    _path_exists_strict,
    binding_path,
    exclusive,
    mark_turn_state,
    read_binding,
    read_session_state,
    receipt_path,
    reviews_lock_path,
    session_state_path,
    stop_turn_outcome,
    write_record,
    write_session_state,
)
from .tier_parser import (
    _refresh_session_from_event,
    _sync_binding_tier_locked,
    read_transcript_metadata,
)
from .verification import (
    _verifier_digest,
    acceptance_digest,
    check_reviews,
    current_proof_details,
)
from .watch import _arm_dirty_repo, _detect_dirty_watched_repos, _release_transient_watched_locked

STOP_TOTAL_BUDGET_SEC = 24.0


def _check_all_repos_ready(session, binding, state, *, reviews_locked=False, budget_deadline=None, prior_anchors=None):
    """Validate every bound repo (verify + manual + full-repo code reviews + finish).

    When `prior_anchors` is supplied (phase-2 locked recheck), avoids repeating slow full worktree byte hashes
    by verifying unchanged manifest SHA, receipt SHA, verifier digest, HEAD, full tree lstat digest, and reviews
    under canonical locks.
    """
    problems = []
    tier = binding.get('tier', 't2')
    owner_tier = state.get('owner_tier')
    if owner_tier in ('t1', 't2') and TIER_RANK[owner_tier] > TIER_RANK[tier]:
        tier = owner_tier
    author_families = state.get('author_families', [])
    created_at = binding.get('created_at', 0.0)
    if type(created_at) not in (int, float) or not math.isfinite(created_at) or created_at <= 0.0:
        problems.append(
            'у привязки задачи отсутствует положительное время создания (created_at); '
            'выполните harness.py arm для обновления отсчёта свежести квитанций'
        )
        return problems, {}
    if state.get('needs_owner'):
        problems.append(
            'в ходе выполнялась команда с неполной/переполненной областью анализа (needs_owner); '
            'проверьте затронутые внешние репозитории или зафиксируйте ожидание через harness.py wait'
        )
    min_ts = max(0.0, float(created_at) - 1.0)
    verified_anchors = {}

    for root_str, entry in sorted(binding['repos'].items()):
        root = Path(root_str)
        name = root.name
        anchor = prior_anchors.get(root_str) if prior_anchors is not None else None
        sub_deadline = budget_deadline if budget_deadline is not None else (time.monotonic() + 2.0)
        try:
            if budget_deadline is not None and time.monotonic() >= budget_deadline:
                raise NotVerified('Исчерпан бюджет времени проверки готовности.')
            if anchor is not None:
                raw_manifest, _, manual = settings(root)
                cur_manifest_sha = sha(raw_manifest)
                cur_receipt_sha = sha(read_control(receipt_path(root, session)))
                cur_head = _current_head(root, timeout=_git_timeout_for(sub_deadline))
                cur_stat = _tree_stat_digest(root, deadline=sub_deadline)
                cur_verifier = _verifier_digest()
                if (
                    cur_manifest_sha != entry['manifest']
                    or cur_manifest_sha != anchor['manifest_sha']
                    or cur_receipt_sha != anchor['proof_digest']
                    or cur_verifier != anchor['verifier']
                    or cur_head == HEAD_ERROR
                    or cur_head != anchor['head']
                    or cur_stat != anchor['tree_stat']
                ):
                    problems.append(f'{name}: снимок или квитанция изменились во время проверки готовности')
                    continue
                digest, worktree = anchor['proof_digest'], anchor['worktree']
            else:
                pre_head = _current_head(root, timeout=_git_timeout_for(sub_deadline))
                if pre_head == HEAD_ERROR:
                    problems.append(f'{name}: не удалось прочитать HEAD во время проверки готовности')
                    continue
                pre_stat = _tree_stat_digest(root, deadline=sub_deadline)
                pre_verifier = _verifier_digest()
                proof = current_proof_details(session, binding, root_str, budget_deadline=budget_deadline)
                if proof is None:
                    problems.append(f'{name}: нет свежего verify на текущем снимке/редакции')
                    continue
                digest, manual, worktree, raw_manifest = proof
                post_stat = _tree_stat_digest(root, deadline=sub_deadline)
                if _current_head(root, timeout=_git_timeout_for(sub_deadline)) != pre_head or post_stat != pre_stat:
                    problems.append(f'{name}: снимок изменился во время проверки готовности')
                    continue
                anchor = {
                    'manifest_sha': sha(raw_manifest),
                    'proof_digest': digest,
                    'worktree': worktree,
                    'head': pre_head,
                    'tree_stat': post_stat,
                    'verifier': pre_verifier,
                }
        except (NotVerified, ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError) as error:
            problems.append(f'{name}: {error}')
            continue

        cand = entry.get('finish')
        if not cand or cand.get('proof') != digest or cand.get('worktree') != worktree:
            problems.append(f'{name}: не выполнен finish --revision {binding["revision"]}')
            continue
        acc_digest = None
        if manual:
            try:
                acc_digest = acceptance_digest(Path(cand['acceptance']), manual, worktree)
                if cand.get('digest') != acc_digest:
                    problems.append(f'{name}: ручная приёмка не совпадает с текущим снимком {worktree[:12]}')
                    continue
            except (NotVerified, ValueError, OSError, KeyError, TypeError) as error:
                problems.append(f'{name}: {error}')
                continue
        try:
            req_res = manifest_requires_results_review(raw_manifest)
            check_reviews(
                root, worktree, tier, author_families,
                min_timestamp=min_ts, expected_session=session,
                require_results_review=req_res,
                expected_acceptance_sha=acc_digest,
                reviews_locked=reviews_locked,
                deadline=budget_deadline,
            )
        except NotVerified as error:
            problems.append(f'{name}: {error}')
            continue
        verified_anchors[root_str] = anchor
    return problems, verified_anchors


def _reset_session_after_close_locked(session, cur_state, event, *, is_antigravity, preserve_needs_owner=False):
    """Common task-close reset shared by armed and unarmed Stop so tier/watermarks never bleed into next task."""
    _cleanup_dirty_snapshots(session)
    close_step = cur_state.get('last_seen_step', -1)
    if is_antigravity and event.get('transcriptPath'):
        _, _, _, t_max = read_transcript_metadata(
            event['transcriptPath'],
            min_tier_step=cur_state.get('tier_consumed_step', -1),
            min_family_step=close_step,
        )
        close_step = max(close_step, t_max)
    keep_warning = bool(preserve_needs_owner and cur_state.get('needs_owner'))
    cur_state.update({
        'owner_tier': None,
        'tier_prompt_hash': None,
        'watermark_prompt_hash': None,
        'watermark_user_step': -1,
        'turn_user_step_anchored': False,
        'task_start_step': close_step,
        'last_seen_step': close_step,
        'pending_tier_watermark': False,
        'turn_started_at': 0.0,
        'author_families': [],
        'prompt_prefix': '',
        'prompt_len': 0,
        'turn_closed': True,
        'stop_blocks': 0,
        'needs_owner': keep_warning,
        'unfinished_idle_pause': False,
        'watched_baselines': {},
        'passive_baselines': {},
        'approved_manifests': {},
        'transient_watched': {},
        'transient_call_repos': {},
        'reminded_prompt_hash': None,
    })
    write_session_state(session, cur_state)


def _reset_unarmed_session_if_matching(
    session, path, start_prompt_hash, start_turn_seq, event_prompt_hash, event, is_antigravity, *, stop_deadline=None,
):
    """Reset an unarmed session under lock if still unbound; return (had_warning, late_binding, late_state)."""
    had_warning = False
    late_binding = None
    late_state = None
    with exclusive(path, blocking=True, timeout=_lock_timeout_for(stop_deadline)):
        if not _path_exists_strict(path):
            fresh = read_session_state(session)
            if (
                fresh.get('prompt_hash') == start_prompt_hash
                and (start_turn_seq is None or int(fresh.get('turn_seq', 0)) == start_turn_seq)
                and (event_prompt_hash is None or fresh.get('prompt_hash') == event_prompt_hash)
                and not fresh.get('transient_watched')
                and not fresh.get('transient_call_repos')
            ):
                had_warning = bool(fresh.get('needs_owner'))
                _reset_session_after_close_locked(
                    session, fresh, event, is_antigravity=is_antigravity, preserve_needs_owner=True,
                )
        else:
            late_binding = read_binding(session)
            if late_binding is not None:
                late_state = read_session_state(session)
    return had_warning, late_binding, late_state


def _waiting_stop_response(wait_reason, is_antigravity):
    if not is_antigravity:
        note = wait_reason or 'причина не указана'
        return {'systemMessage': f'Задача поставлена на ожидание по блокеру: {note}'}
    return {}


def _resolve_waiting_if_active(
    session, binding, start_prompt_hash, start_turn_seq, fully_idle, is_antigravity, outcome_fn, *, deadline=None,
):
    """If binding appears waiting, atomically confirm/close under lock; return (response_or_None, latest_binding)."""
    if not (binding and binding['waiting']):
        return None, binding
    status, _, wait_reason = outcome_fn(
        session, binding,
        expected_prompt_hash=start_prompt_hash,
        expected_turn_seq=start_turn_seq,
        require_waiting=True,
        close_waiting_turn=(fully_idle is not False),
        deadline=deadline,
    )
    if status == 'waiting':
        return _waiting_stop_response(wait_reason, is_antigravity), binding
    if status in ('stale_turn', 'unbound'):
        return {}, binding
    return None, read_binding(session)


def _try_close_ready_binding_locked(
    session, path, binding, verified_anchors, event, is_antigravity, stop_deadline=None, *, expected_turn_seq=None,
):
    """Atomic phase-2 close under session -> sorted verify -> sorted reviews.lock sharing stop_deadline."""
    with exclusive(path, blocking=True, timeout=_lock_timeout_for(stop_deadline)):
        cur_binding = read_binding(session)
        if cur_binding is None:
            return True, []
        cur_state = read_session_state(session)
        if expected_turn_seq is not None and int(cur_state.get('turn_seq', 0)) != expected_turn_seq:
            # Stale Stop from an earlier turn: exit {} cleanly without altering or unlinking the newer turn's binding.
            return True, []
        cur_state, cur_tier_changed = _refresh_session_from_event(session, event, cur_state)
        if cur_tier_changed and cur_state.get('owner_tier') is not None:
            _sync_binding_tier_locked(session, cur_state['owner_tier'], cur_state, explicit_fresh=True, deadline=stop_deadline)
            cur_binding = read_binding(session)
        if cur_binding is None:
            write_session_state(session, cur_state)
            return True, []
        if cur_binding != binding:
            write_session_state(session, cur_state)
            return False, ['привязка сессии изменилась во время проверки готовности']
        sorted_roots = [Path(r) for r in sorted(cur_binding['repos'].keys())]
        with ExitStack() as stack:
            for root in sorted_roots:
                stack.enter_context(exclusive(receipt_path(root), blocking=True, timeout=_lock_timeout_for(stop_deadline)))
            for root in sorted_roots:
                stack.enter_context(exclusive(reviews_lock_path(root), blocking=True, timeout=_lock_timeout_for(stop_deadline)))
            recheck_problems, _ = _check_all_repos_ready(
                session, cur_binding, cur_state,
                reviews_locked=True, budget_deadline=stop_deadline, prior_anchors=verified_anchors,
            )
            if not recheck_problems:
                # Never close/reset session while an in-flight PreToolUse call for an unbound repo is active.
                if cur_state.get('transient_call_repos') or cur_state.get('transient_watched'):
                    write_session_state(session, cur_state)
                    return False, ['во время проверки готовности обнаружен незавершённый вызов инструмента']
                # Re-verify unbound watched repos did not mutate during Phase 1 before clearing baselines.
                late_dirty = _detect_dirty_watched_repos(
                    cur_state, session=session, skip_roots=set(cur_binding['repos'].keys()), deadline=stop_deadline,
                )
                if late_dirty:
                    late_names = []
                    for d_repo, m_missing in late_dirty:
                        if _arm_dirty_repo(
                            session, d_repo, cur_state,
                            manifest_missing=m_missing, locked=True, only_if_unbound=True, deadline=stop_deadline,
                        ):
                            late_names.append(d_repo.name)
                    if late_names:
                        write_session_state(session, cur_state)
                        return False, [f'во время проверки готовности изменились наблюдаемые репозитории ({", ".join(late_names)})']
                # Persist reset session state BEFORE unlinking binding so ENOSPC/crash never leaks stale tier or drops gate.
                _reset_session_after_close_locked(session, cur_state, event, is_antigravity=is_antigravity)
                path.unlink()
                return True, []
            write_session_state(session, cur_state)
            return False, recheck_problems


def _split_turn_stop_response(session, path, cur_binding, state, event, is_antigravity, fully_idle):
    """Handle Stop where active.json already holds the new prompt_hash while session.json lagged (e.g. ENOSPC)."""
    if is_antigravity:
        term = event.get('terminationReason')
        if term and term != 'NO_TOOL_CALL':
            return {}
    if cur_binding.get('waiting'):
        if fully_idle is not False:
            cur_binding['turn_closed'] = True
            try:
                write_record(path, cur_binding)
            except (NotVerified, OSError):
                pass
        wait_msg = cur_binding.get('wait_reason') or ''
        if state.get('needs_owner'):
            note = 'ВНИМАНИЕ: после фиксации ожидания возник флаг needs_owner — проверьте внешние репозитории.'
            wait_msg = f'{wait_msg} ({note})' if wait_msg else note
        return _waiting_stop_response(wait_msg, is_antigravity)
    if fully_idle is False:
        return {}
    session_hint = f' --session {session}' if is_antigravity else ''
    return {
        'decision': 'continue' if is_antigravity else 'block',
        'reason': (
            'Незавершённый переход хода: active.json обновлён для текущего запроса, но session.json отстаёт '
            f'(возможен сбой записи/ENOSPC). Устраните сбой диска, повторите проверки или зафиксируйте ожидание '
            f'через harness.py wait{session_hint} --revision {cur_binding["revision"]} --reason "...".'
        ),
    }


def stop(event):
    is_antigravity = 'hookEventName' in event
    event_name = event.get('hookEventName') if is_antigravity else event.get('hook_event_name')
    session = event.get('conversationId') if is_antigravity else event.get('session_id')
    if event_name != 'Stop' or not session:
        return {}

    fully_idle = event.get('fullyIdle', True) if is_antigravity else True
    mark_fn = rt('mark_turn_state', mark_turn_state)
    outcome_fn = rt('stop_turn_outcome', stop_turn_outcome)
    stop_start = time.monotonic()
    stop_deadline = stop_start + STOP_TOTAL_BUDGET_SEC
    hook_deadline = stop_start + 28.5

    binding = None
    state = None
    start_prompt_hash = None
    start_turn_seq = None
    problems = []
    event_prompt = event.get('lastUserInput') if is_antigravity else event.get('prompt')
    event_prompt_hash = (
        sha(event_prompt.strip().encode('utf-8', 'surrogatepass')) if (isinstance(event_prompt, str) and event_prompt.strip()) else None
    )
    try:
        path = binding_path(session)
        if not (_path_exists_strict(path) or _path_exists_strict(session_state_path(session))):
            return {}
        with exclusive(path, blocking=True, timeout=_lock_timeout_for(stop_deadline)):
            state = read_session_state(session)
            start_prompt_hash = state.get('prompt_hash')
            start_turn_seq = int(state.get('turn_seq', 0))
            if event_prompt_hash is not None and start_prompt_hash and event_prompt_hash != start_prompt_hash:
                cur_binding = read_binding(session)
                if cur_binding is not None and cur_binding.get('prompt_hash') == event_prompt_hash:
                    return _split_turn_stop_response(
                        session, path, cur_binding, state, event, is_antigravity, fully_idle,
                    )
                return {}
            state, tier_changed = _refresh_session_from_event(session, event, state)
            if tier_changed and state.get('owner_tier') is not None:
                _sync_binding_tier_locked(session, state['owner_tier'], state, explicit_fresh=True, deadline=stop_deadline)
            write_session_state(session, state)
            binding = read_binding(session)

        # Skip fingerprinting already-bound repos here (only_if_unbound=True); Phase 1 verifies them under stop_deadline.
        skip_bound = set(binding['repos'].keys()) if binding else ()
        for dirty_repo, manifest_missing in _detect_dirty_watched_repos(
            state, session=session, skip_roots=skip_bound, deadline=stop_deadline,
        ):
            _arm_dirty_repo(
                session, dirty_repo, state,
                manifest_missing=manifest_missing,
                only_if_unbound=True,
                preserve_waiting=True,
                expected_turn_seq=start_turn_seq,
                deadline=stop_deadline,
            )
        if (state.get('transient_watched') or state.get('transient_call_repos')) and fully_idle is not False:
            try:
                with exclusive(path, blocking=True, timeout=_lock_timeout_for(stop_deadline)):
                    fresh_tr = read_session_state(session)
                    if int(fresh_tr.get('turn_seq', 0)) == start_turn_seq:
                        if _release_transient_watched_locked(session, fresh_tr, None, release_all=True, checked_state=state):
                            write_session_state(session, fresh_tr)
            except (NotVerified, OSError):
                pass
        wait_res, binding = _resolve_waiting_if_active(
            session, read_binding(session), start_prompt_hash, start_turn_seq, fully_idle, is_antigravity, outcome_fn,
            deadline=hook_deadline,
        )
        if wait_res is not None:
            return wait_res
        state = read_session_state(session)
        if int(state.get('turn_seq', 0)) != start_turn_seq:
            return {}

        if is_antigravity:
            term = event.get('terminationReason')
            if term and term != 'NO_TOOL_CALL':
                if not binding:
                    _, late_binding, _ = _reset_unarmed_session_if_matching(
                        session, path, start_prompt_hash, start_turn_seq, event_prompt_hash, event, is_antigravity,
                        stop_deadline=stop_deadline,
                    )
                    if late_binding is not None:
                        binding = late_binding
                if binding:
                    mark_fn(
                        session, binding, turn_closed=True, needs_owner=True,
                        expected_prompt_hash=start_prompt_hash, expected_turn_seq=start_turn_seq,
                        deadline=hook_deadline,
                    )
                return {}

        if not binding:
            had_warning = False
            if fully_idle is not False:
                had_warning, late_binding, late_state = _reset_unarmed_session_if_matching(
                    session, path, start_prompt_hash, start_turn_seq, event_prompt_hash, event, is_antigravity,
                    stop_deadline=stop_deadline,
                )
                if late_binding is not None:
                    binding = late_binding
                    if late_state is not None:
                        state = late_state
            else:
                binding = read_binding(session)
            wait_res, binding = _resolve_waiting_if_active(
                session, binding, start_prompt_hash, start_turn_seq, fully_idle, is_antigravity, outcome_fn,
                deadline=hook_deadline,
            )
            if wait_res is not None:
                return wait_res
            if not binding:
                if had_warning and not is_antigravity:
                    return {
                        'systemMessage': (
                            'ВНИМАНИЕ ВЛАДЕЛЬЦУ: в ходе выполнялась shell-команда со скрытой/неполной областью анализа; '
                            'проверьте, не затронуты ли репозитории вне рабочей папки.'
                        ),
                    }
                return {}

        # Phase 1 runs full fingerprinting outside the session lock so concurrent prompts never block;
        # Phase 2 re-validates binding, manifest/receipt/verifier SHA, HEAD/tree-stat digest, and reviews under locks.
        problems, verified_anchors = _check_all_repos_ready(
            session, binding, state, reviews_locked=False, budget_deadline=stop_deadline,
        )
        if not problems:
            closed, problems = _try_close_ready_binding_locked(
                session, path, binding, verified_anchors, event, is_antigravity,
                stop_deadline=stop_deadline, expected_turn_seq=start_turn_seq,
            )
            if closed:
                return {}

        if fully_idle is False:
            mark_fn(
                session, binding, unfinished_idle_pause=True,
                expected_prompt_hash=start_prompt_hash, expected_turn_seq=start_turn_seq,
                deadline=hook_deadline,
            )
            return {}
    except (NotVerified, ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError) as error:
        problems.append(f'ошибка проверки состояния: {error}')

    detail = '; '.join(problems) if problems else 'прогони согласованные проверки, ревью и finish'
    session_hint = f' --session {session}' if is_antigravity else ''
    reason = (
        f'Для текущей задачи не подтверждена готовность ({detail}). '
        f'Выполни verify/finish{session_hint} или при реальном блокере (например, исчерпаны квоты 2+ провайдеров) '
        f'зафиксируй причину через harness.py wait{session_hint} --revision <rev> --reason "...".'
    )
    try:
        status, blocks, wait_reason = outcome_fn(
            session, binding,
            increment_blocks=True, cap_at=MAX_STOP_BLOCKS,
            expected_prompt_hash=start_prompt_hash,
            expected_turn_seq=(start_turn_seq if start_turn_seq is not None else -1),
            close_if_waiting=True,
            close_waiting_turn=(fully_idle is not False),
            deadline=hook_deadline,
        )
    except (NotVerified, OSError, ValueError):
        return {'decision': 'continue' if is_antigravity else 'block', 'reason': reason}
    if status == 'unknown_turn':
        return {'decision': 'continue' if is_antigravity else 'block', 'reason': reason}
    if status in ('stale_turn', 'unbound'):
        return {}
    if status == 'waiting':
        return _waiting_stop_response(wait_reason, is_antigravity)
    if blocks > MAX_STOP_BLOCKS:
        if is_antigravity:
            return {}
        return {'systemMessage': f'ВНИМАНИЕ ВЛАДЕЛЬЦУ — задача НЕ закрыта ({detail}).'}
    return {'decision': 'continue' if is_antigravity else 'block', 'reason': reason}
