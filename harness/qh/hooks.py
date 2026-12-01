"""Antigravity & Codex lifecycle hook handlers (PreInvocation, PreToolUse, PostToolUse, Stop)."""

import os
import secrets
import time

from . import rt
from .constants import (
    ANTIGRAVITY_COMMAND_TOOLS,
    ANTIGRAVITY_MUTATING_FILE_TOOLS,
    CODEX_COMMAND_TOOLS,
    CODEX_MUTATING_FILE_TOOLS,
    HOOK_BASELINE_BUDGET_SEC,
    MANIFEST,
    MAX_CMD_PATH_PROBES,
    REVIEWER_ENV_FLAG,
    T0_SAFE_FILENAMES,
    NotVerified,
    sha,
)
from .git_state import (
    _dirty_file_snapshot,
    _make_baseline,
    confirm_repo_root,
    find_manifest_root,
    scoped_repo_probe_cache,
)
from .session_store import (
    _auto_arm_repo,
    _lock_timeout_for,
    _path_exists_strict,
    _refresh_watched_baseline_locked,
    _save_or_unlink_snapshot,
    _update_binding_locked,
    _write_dirty_snapshot,
    _write_watch_dirty_snapshot,
    binding_path,
    dirty_snapshot_path,
    exclusive,
    mark_turn_state,
    read_binding,
    read_session_state,
    watch_dirty_snapshot_path,
    write_session_state,
)
from .shell_guard import (
    _command_is_mutating,
    _command_target_manifest_repos,
    _command_target_manifest_repos_with_paths,
)
from .shell_lex import (
    _extract_command_info,
    _extract_tool_paths,
    _patch_removes_target,
)
from .stop_gate import stop
from .tier_parser import (
    _detect_transcript_new_turn,
    _refresh_session_from_event,
    _sync_binding_tier_locked,
    is_t0_allowed_path,
    parse_owner_tier_directive,
)
from .watch import (
    _arm_dirty_repo,
    _derive_transient_watched,
    _detect_dirty_watched_repos,
    _manifest_was_deleted_this_turn,
    _parse_transient_call_map,
    _record_approved_manifest,
    _release_transient_watched_locked,
    _snapshot_watched_roots,
    _transient_call_key,
)


def _handle_pre_invocation_or_prompt(event):
    pre_start = time.monotonic()
    event_deadline = pre_start + 7.5
    is_antigravity = 'hookEventName' in event
    session = event.get('conversationId') if is_antigravity else event.get('session_id')
    if not session:
        return {}
    user_text = event.get('lastUserInput') if is_antigravity else event.get('prompt')
    stripped_text = user_text.strip() if isinstance(user_text, str) else ''
    has_user_text = bool(stripped_text)
    prompt_hash = sha(stripped_text.encode('utf-8', 'surrogatepass')) if has_user_text else ''

    path = binding_path(session)
    tier_notice = None
    with exclusive(path, blocking=True):
        state = read_session_state(session)
        prev_hash = state.get('prompt_hash')
        prev_owner_tier = state.get('owner_tier')
        prev_watched = dict(state.get('watched_baselines') or {})
        turn_closed = bool(state.get('turn_closed'))
        effective_hash = prompt_hash if has_user_text else (prev_hash or '')
        transcript_new_turn = False
        prefetched_transcript = None
        if is_antigravity and not has_user_text and prev_hash is not None:
            is_new_turn = False
        else:
            is_new_turn = (
                (not is_antigravity)
                or turn_closed
                or (prev_hash is None)
                or (has_user_text and prev_hash is not None and effective_hash != prev_hash)
            )
            if not is_new_turn and is_antigravity and has_user_text and event.get('transcriptPath'):
                is_new_turn, prefetched_transcript = _detect_transcript_new_turn(event, state, effective_hash, user_text)
                if is_new_turn:
                    transcript_new_turn = True
        if is_new_turn:
            # Reserve ~2.5s for multi-repo T2->T0 verification only when a T0 disarm on an existing binding is possible.
            may_disarm_t0 = _path_exists_strict(path) and parse_owner_tier_directive(user_text) == 't0'
            _snapshot_watched_roots(
                session, event, state,
                prev_watched=prev_watched, prev_owner_tier=prev_owner_tier,
                event_deadline=(pre_start + 5.0) if may_disarm_t0 else event_deadline,
            )
            state['prompt_hash'] = effective_hash
            state['turn_seq'] = int(state.get('turn_seq', 0)) + 1
            state['stop_blocks'] = 0
            state['turn_started_at'] = time.time()
        state, tier_changed = _refresh_session_from_event(
            session, event, state,
            force_new_turn=is_new_turn,
            prefetched_transcript=prefetched_transcript,
            known_user_flushed=transcript_new_turn,
        )
        if is_new_turn:
            state['turn_closed'] = False
        if tier_changed and state.get('owner_tier') is not None:
            tier_notice = _sync_binding_tier_locked(
                session, state['owner_tier'], state, explicit_fresh=True, deadline=event_deadline,
            )

        has_binding = _path_exists_strict(path)
        prompt_changed = has_user_text and prev_hash is not None and effective_hash != prev_hash
        had_needs_owner = bool(state.get('needs_owner'))
        needs_owner_warning = bool(
            (is_new_turn and had_needs_owner)
            or (prompt_changed and has_binding and state.get('unfinished_idle_pause'))
        )
        if needs_owner_warning:
            state['needs_owner'] = False
            state['unfinished_idle_pause'] = False
        elif prompt_changed:
            state['unfinished_idle_pause'] = False
        should_remind = (
            state.get('owner_tier') is None
            and not has_binding
            and state.get('reminded_prompt_hash') != effective_hash
        )
        if should_remind:
            state['reminded_prompt_hash'] = effective_hash
        lock_owner = bool(is_new_turn and had_needs_owner)
        if is_antigravity:
            if is_new_turn or (has_user_text and prev_hash is None):
                _update_binding_locked(
                    session, waiting=False, prompt_hash=effective_hash,
                    only_new_turn=(not transcript_new_turn), lock_needs_owner=lock_owner,
                )
        else:
            _update_binding_locked(
                session, waiting=False,
                prompt_hash=(effective_hash if has_user_text else None),
                lock_needs_owner=lock_owner,
            )
        write_session_state(session, state)

    messages = []
    if tier_notice:
        messages.append(tier_notice)
    if needs_owner_warning:
        messages.append(
            'ВНИМАНИЕ: предыдущий ход завершился БЕЗ подтверждённой готовности quality-harness. '
            'Перед продолжением покажи владельцу незакрытые проверки/ревью.'
        )
    if should_remind:
        codex_tip = (
            ' Если по задаче T1 требуется двухходовое уточнение без правок, попроси владельца ответить с префиксом '
            'T1 (например: «T1, вариант А»).'
            if not is_antigravity
            else ' Правка файлов до фиксации тира будет заблокирована PreToolUse-хуком.'
        )
        messages.append(
            'Правило владельца (Этап 0 — до любых правок): если запрос требует изменений кода, конфигов, скриптов '
            'или правил в репозитории с .quality-harness.json, ПЕРВЫМ ШАГОМ (до правок и тяжёлых проверок) '
            '1) спроси владельца тир задачи: T2 (полный цикл + полные --repo ревью на финальном снимке) или T1 '
            '(тривиальный локальный код, 1 кросс-семейное ревью); '
            '2) проясни задачу до чёткого ТЗ — задай короткие конкретные вопросы по всем значимым неоднозначностям, '
            'краевым случаям и критериям приёмки с вариантами и trade-offs.'
            f'{codex_tip} '
            'Для чисто информационных вопросов без правок спрашивать тир не нужно.'
        )
    if not messages:
        return {}
    joined = '\n'.join(messages)
    if is_antigravity:
        return {'injectSteps': [{'systemMessage': {'systemMessage': joined}}]}
    return {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': joined}}


def _handle_pre_tool_use(event):
    if 'hookEventName' not in event:
        return {}
    pre_start = time.monotonic()
    try:
        tc = event.get('toolCall')
        if not isinstance(tc, dict):
            return {'decision': 'deny', 'reason': 'Некорректный payload PreToolUse (toolCall не объект); fail-closed.'}
        tool_name = tc.get('name', '')
        is_file_tool = tool_name in ANTIGRAVITY_MUTATING_FILE_TOOLS
        is_cmd_tool = tool_name in ANTIGRAVITY_COMMAND_TOOLS
        if not is_file_tool and not is_cmd_tool:
            return {'decision': 'allow'}

        gated = []
        targets = []
        cmd_repos = []
        cmd_line = ''
        workdirs = []
        cmd_truncated = False
        with scoped_repo_probe_cache(budget_seconds=3.0):
            if is_file_tool:
                targets = _extract_tool_paths(event)
                if not targets:
                    return {
                        'decision': 'deny',
                        'reason': f'Не удалось извлечь путь файла из PreToolUse ({tool_name}); правка заблокирована (fail-closed).',
                    }
                for target in targets:
                    if target.name == MANIFEST and not os.path.lexists(target):
                        del_parent = target.parent.resolve() if target.parent.exists() else target.parent
                        del_root = confirm_repo_root(del_parent)
                        if del_root is not None:
                            gated.append((target, del_root))
                            continue
                    repo = find_manifest_root(target)
                    if repo is not None:
                        gated.append((target, repo))
                if not gated:
                    return {'decision': 'allow'}
            elif is_cmd_tool:
                cmd_line, workdirs, malformed = _extract_command_info(event)
                if malformed:
                    return {
                        'decision': 'deny',
                        'reason': 'Некорректные аргументы shell-команды в PreToolUse; правка заблокирована (fail-closed).',
                    }
                if not _command_is_mutating(cmd_line):
                    return {'decision': 'allow'}
                cmd_repos, truncated = _command_target_manifest_repos(cmd_line, workdirs)
                if not cmd_repos and not truncated:
                    return {'decision': 'allow'}
                cmd_truncated = truncated

        session = event.get('conversationId')
        if not session:
            return {
                'decision': 'deny',
                'reason': 'PreToolUse без conversationId в репозитории с .quality-harness.json; правка заблокирована (fail-closed).',
            }

        budget = rt('HOOK_BASELINE_BUDGET_SEC', HOOK_BASELINE_BUDGET_SEC)
        path = binding_path(session)
        with exclusive(path, blocking=True, timeout=_lock_timeout_for(pre_start + 7.5)):
            state = read_session_state(session)
            binding = read_binding(session)
            bound_roots = set(binding['repos'].keys()) if binding else set()
            state, tier_changed = _refresh_session_from_event(session, event, state)
            if tier_changed and state.get('owner_tier') is not None:
                _sync_binding_tier_locked(session, state['owner_tier'], state, explicit_fresh=True, deadline=pre_start + 7.5)
            owner_tier = state.get('owner_tier')

            # Decide deny BEFORE mutating watched_baselines/dirty snapshots so denied attempts never pollute watched repos.
            deny_reason = None
            if owner_tier is None:
                deny_reason = (
                    'Правка в репозитории с .quality-harness.json заблокирована: тир задачи ещё не зафиксирован у владельца. '
                    'ПЕРВЫМ ШАГОМ спроси владельца через ask_question (T2 или T1), и только после ответа редактируй файлы '
                    '(если на ask_question уже дан ответ, владелец может подтвердить тир прямым сообщением T2/T1 в чат).'
                )
            elif cmd_truncated and owner_tier == 't0':
                deny_reason = f'Тир T0 запрещает команду с более чем {MAX_CMD_PATH_PROBES} путями или скрытой областью (fail-closed).'
            elif owner_tier == 't0':
                if is_cmd_tool:
                    deny_reason = 'Тир T0 запрещает изменяющие shell-команды в репозитории с .quality-harness.json. Запроси у владельца T1/T2.'
                else:
                    for target, repo in gated:
                        if not is_t0_allowed_path(target, repo):
                            deny_reason = (
                                f'Тир T0 запрещает правку файла {target.name} в {repo.name} '
                                f'(разрешены только {", ".join(sorted(T0_SAFE_FILENAMES))} вне ~/.agents). '
                                'Запроси у владельца повышение тира до T1 или T2.'
                            )
                            break

            if deny_reason is not None:
                write_session_state(session, state)
                return {'decision': 'deny', 'reason': deny_reason}

            approved_map = dict(state.get('approved_manifests') or {})
            passive_map = state.get('passive_baselines') or {}
            watched = dict(state.get('watched_baselines') or {})
            call_map = _parse_transient_call_map(state.get('transient_call_repos'))
            transient = _derive_transient_watched(call_map)
            call_key = _transient_call_key(tool_name, is_file_tool, targets=targets, cmd_line=cmd_line, workdirs=workdirs)
            pre_deadline = min(time.monotonic() + budget, pre_start + 7.5)
            pre_fallback = min(pre_deadline + 1.0, pre_start + 8.5)
            seen_pre = set()
            pre_transient_rkeys = []
            pre_pinned_rkeys = []
            pre_init_rkeys = []
            for repo in [r for _, r in gated] + cmd_repos:
                rkey = str(repo.resolve())
                if rkey in seen_pre:
                    continue
                seen_pre.add(rkey)
                if not os.path.lexists(repo / MANIFEST):
                    pre_init_rkeys.append(rkey)
                    continue
                is_transient = (rkey not in bound_roots) and ((rkey not in watched) or (rkey in transient))
                if rkey not in watched:
                    rem = max(0.0, pre_deadline - time.monotonic())
                    base_entry = _make_baseline(repo, budget_seconds=min(1.5, rem), head_deadline=pre_fallback)
                    watched[rkey] = base_entry
                    try:
                        d_snap = _dirty_file_snapshot(
                            repo, deadline=min(pre_fallback, max(pre_deadline, time.monotonic() + 0.5)),
                        )
                    except (NotVerified, OSError):
                        d_snap = None
                    if d_snap is not None and not os.path.lexists(dirty_snapshot_path(session, repo)):
                        try:
                            _write_dirty_snapshot(session, repo, d_snap, head=base_entry['head'])
                        except (NotVerified, OSError):
                            pass
                    _save_or_unlink_snapshot(
                        _write_watch_dirty_snapshot, watch_dirty_snapshot_path,
                        session, repo, d_snap, head=base_entry['head'],
                    )
                if is_transient:
                    pre_transient_rkeys.append(rkey)
                else:
                    pre_pinned_rkeys.append(rkey)
                if rkey not in approved_map:
                    passive_entry = passive_map.get(rkey)
                    passive_manifest = passive_entry.get('manifest') if isinstance(passive_entry, dict) else None
                    if passive_manifest is not None:
                        approved_map[rkey] = passive_manifest
                _record_approved_manifest(
                    approved_map, repo, rkey,
                    deadline=min(pre_fallback, max(pre_deadline, time.monotonic() + 0.5)),
                )
            if cmd_truncated and not pre_transient_rkeys and not pre_pinned_rkeys and not pre_init_rkeys:
                pre_pinned_rkeys.append('*')
            if pre_transient_rkeys or pre_pinned_rkeys or pre_init_rkeys:
                call_map.setdefault(call_key, []).append(
                    [secrets.token_hex(8), pre_transient_rkeys, pre_pinned_rkeys, pre_init_rkeys]
                )
            state['watched_baselines'] = watched
            state['approved_manifests'] = approved_map
            state['transient_watched'] = _derive_transient_watched(call_map)
            state['transient_call_repos'] = call_map
            write_session_state(session, state)
        return {'decision': 'allow'}
    except Exception as error:
        return {
            'decision': 'deny',
            'reason': f'Не удалось проверить состояние тира quality-harness ({error}); правка заблокирована (fail-closed).',
        }


def _safe_mark_needs_owner(mark_fn, session, *, only_if_unconfirmed_tier=False, deadline=None):
    """Best-effort needs_owner persistence with bounded retry so lock contention/EIO never aborts repo arming."""
    kwargs = {'needs_owner': True}
    if only_if_unconfirmed_tier:
        kwargs['only_if_unconfirmed_tier'] = True
    if deadline is not None:
        kwargs['deadline'] = deadline
    for attempt in range(2):
        if attempt > 0 and deadline is not None and time.monotonic() >= deadline:
            return
        try:
            mark_fn(session, **kwargs)
            return
        except (NotVerified, OSError):
            continue


def _arm_repos_with_retry(items, arm_one, *, deadline=None):
    """Arm every repo independently with bounded retry on transient I/O errors; return (armed, handled, failed_rkeys)."""
    armed = []
    handled = []
    retry_items = []
    for item in items:
        try:
            if arm_one(item):
                armed.append(item)
            handled.append(item)
        except (NotVerified, OSError):
            retry_items.append(item)
    failed_rkeys = set()
    for item in retry_items:
        if deadline is not None and time.monotonic() >= deadline:
            failed_rkeys.add(str(item[0].resolve()))
            continue
        try:
            if arm_one(item):
                armed.append(item)
            handled.append(item)
        except (NotVerified, OSError):
            failed_rkeys.add(str(item[0].resolve()))
    return armed, handled, failed_rkeys


def _finish_post_tool_refresh_and_release(
    session, path, state, refresh_repos, *,
    release_call_key=None,
    allowed_rkeys=None,
    keep_rkeys=(),
    mark_fn=None,
    deadline=None,
):
    """Refresh baselines for armed repos and release matching-turn checked PreToolUse entries."""
    expected_turn_seq = int(state.get('turn_seq', 0))
    for repo in refresh_repos:
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            with exclusive(path, blocking=True, timeout=_lock_timeout_for(deadline)):
                _refresh_watched_baseline_locked(session, repo, expected_turn_seq=expected_turn_seq, deadline=deadline)
        except (NotVerified, OSError):
            pass
    unhandled = set()
    if release_call_key and (state.get('transient_watched') or state.get('transient_call_repos')):
        try:
            with exclusive(path, blocking=True, timeout=_lock_timeout_for(deadline)):
                fresh_st = read_session_state(session)
                if int(fresh_st.get('turn_seq', 0)) == expected_turn_seq:
                    if _release_transient_watched_locked(
                        session, fresh_st, release_call_key,
                        checked_state=state,
                        allowed_rkeys=allowed_rkeys,
                        keep_rkeys=keep_rkeys,
                        unhandled_out=unhandled,
                    ):
                        write_session_state(session, fresh_st)
        except (NotVerified, OSError):
            pass
    if unhandled and mark_fn is not None:
        _safe_mark_needs_owner(mark_fn, session, deadline=deadline)


def _is_confirmed_manifest_deletion(
    event, tool_name, is_antigravity, target, del_root, del_rkey, state, bound_roots, binding_read_error, deadline,
):
    """Confirm a missing MANIFEST in file-tool PostToolUse was actually deleted rather than an uncreated plain-repo file."""
    if (binding_read_error
            or del_rkey in (state.get('watched_baselines') or {})
            or del_rkey in bound_roots
            or del_rkey in (state.get('approved_manifests') or {})):
        return True
    if not is_antigravity and tool_name == 'apply_patch' and _patch_removes_target(event, target):
        return True
    return _manifest_was_deleted_this_turn(
        del_root, del_rkey, state, state.get('turn_started_at', 0.0), deadline,
    )


def _handle_post_tool_use(event):
    post_start = time.monotonic()
    is_antigravity = 'hookEventName' in event
    session = event.get('conversationId') if is_antigravity else event.get('session_id')
    if not session:
        return {}
    tool_name = (event.get('toolCall') or {}).get('name', '') if is_antigravity else event.get('tool_name', '')

    path = binding_path(session)
    bound_roots = set()
    binding_read_error = False
    with exclusive(path, blocking=True):
        state = read_session_state(session)
        try:
            binding = read_binding(session)
            if binding:
                bound_roots = set(binding['repos'].keys())
        except (NotVerified, ValueError, OSError):
            binding_read_error = True
        state, tier_changed = _refresh_session_from_event(session, event, state)
        if tier_changed and state.get('owner_tier') is not None:
            _sync_binding_tier_locked(session, state['owner_tier'], state, explicit_fresh=True, deadline=post_start + 5.5)
        try:
            write_session_state(session, state)
        except (NotVerified, OSError):
            pass

    if tool_name == 'ask_question':
        return {}

    is_file_tool = tool_name in (ANTIGRAVITY_MUTATING_FILE_TOOLS if is_antigravity else CODEX_MUTATING_FILE_TOOLS)
    is_cmd_tool = tool_name in (ANTIGRAVITY_COMMAND_TOOLS if is_antigravity else CODEX_COMMAND_TOOLS)
    detect_deadline, arm_deadline, refresh_deadline = post_start + 8.0, post_start + 8.6, post_start + 9.2
    probe_budget = max(0.0, min(3.0, (post_start + 7.4) - time.monotonic()))

    if is_file_tool:
        mark_fn = rt('mark_turn_state', mark_turn_state)
        touched_repos = {}
        t0_allowed_repos = set()
        noop_manifest_repos = set()
        had_probe_error = binding_read_error
        file_targets = _extract_tool_paths(event)
        with scoped_repo_probe_cache(budget_seconds=probe_budget):
            for target in file_targets:
                if target.name == MANIFEST and not os.path.lexists(target):
                    try:
                        del_parent = target.parent.resolve()
                        del_root = confirm_repo_root(del_parent)
                    except NotVerified:
                        had_probe_error = True
                        continue
                    except OSError:
                        del_root = None
                    if del_root is not None:
                        del_rkey = str(del_root.resolve())
                        if _is_confirmed_manifest_deletion(
                            event, tool_name, is_antigravity, target, del_root, del_rkey,
                            state, bound_roots, binding_read_error, detect_deadline,
                        ):
                            entry = touched_repos.setdefault(del_root, {'manifest_missing': False, 'tier_violation': ''})
                            entry['manifest_missing'] = True
                        else:
                            noop_manifest_repos.add(del_rkey)
                        continue
                try:
                    repo = find_manifest_root(target)
                except NotVerified:
                    had_probe_error = True
                    continue
                if repo is None:
                    continue
                if state.get('owner_tier') == 't0':
                    if is_t0_allowed_path(target, repo):
                        t0_allowed_repos.add(str(repo.resolve()))
                        continue
                    entry = touched_repos.setdefault(repo, {'manifest_missing': False, 'tier_violation': ''})
                    if not entry['tier_violation']:
                        entry['tier_violation'] = (
                            f'Тир T0 нарушен правкой {target.name} в {repo.name}; '
                            'требуется подтверждение T1/T2 у владельца.'
                        )
                else:
                    touched_repos.setdefault(repo, {'manifest_missing': False, 'tier_violation': ''})
        owner_marked = [False]

        def _arm_file_item(item):
            repo, info = item
            mark_it = had_probe_error and not owner_marked[0]
            arm_kw = (
                {'manifest_missing': True, 'skip_if_manifest_error': True}
                if info['manifest_missing']
                else {'tier_violation': info['tier_violation'], 'preserve_wait_if_unchanged': True}
            )
            return bool(_auto_arm_repo(
                session, repo, deadline=arm_deadline,
                mark_needs_owner=mark_it, needs_owner_saved_out=owner_marked, **arm_kw,
            ))

        armed_items, handled_items, failed_rkeys = _arm_repos_with_retry(
            list(touched_repos.items()), _arm_file_item, deadline=arm_deadline,
        )
        if (had_probe_error and not owner_marked[0]) or failed_rkeys:
            _safe_mark_needs_owner(mark_fn, session, deadline=refresh_deadline)
        refresh_repos = [repo for repo, info in armed_items if not info['manifest_missing']]
        handled_repos = {str(repo.resolve()) for repo, _ in handled_items} | t0_allowed_repos | noop_manifest_repos
        release_key = (
            _transient_call_key(tool_name, True, targets=file_targets)
            if (is_antigravity and not had_probe_error)
            else None
        )
        _finish_post_tool_refresh_and_release(
            session, path, state, refresh_repos,
            release_call_key=release_key, allowed_rkeys=handled_repos, keep_rkeys=failed_rkeys,
            mark_fn=mark_fn, deadline=refresh_deadline,
        )
    elif is_cmd_tool:
        cmd_line, workdirs, malformed = _extract_command_info(event)
        overflow_flags = []
        with scoped_repo_probe_cache(budget_seconds=probe_budget):
            if malformed:
                extra_repo_paths = {}
                for wd in workdirs:
                    try:
                        wroot = find_manifest_root(wd)
                    except NotVerified:
                        overflow_flags.append(True)
                        wroot = None
                    if wroot is not None:
                        extra_repo_paths.setdefault(wroot, [])
                cmd_truncated = True
            else:
                try:
                    if _command_is_mutating(cmd_line):
                        extra_repo_paths, cmd_truncated = _command_target_manifest_repos_with_paths(
                            cmd_line, workdirs, _overflow_out=overflow_flags,
                        )
                    else:
                        extra_repo_paths, cmd_truncated = {}, False
                except NotVerified:
                    extra_repo_paths, cmd_truncated = {}, True
                    overflow_flags.append(True)
        mark_fn = rt('mark_turn_state', mark_turn_state)
        need_owner_uncond = bool(malformed or overflow_flags or (cmd_truncated and not (state.get('watched_baselines') or {})))
        need_owner_unconf = bool((not need_owner_uncond) and cmd_truncated and state.get('owner_tier') in (None, 't0'))
        dirty_repos = _detect_dirty_watched_repos(
            state, extra_repos=sorted(extra_repo_paths), extra_repo_paths=extra_repo_paths,
            session=session, deadline=detect_deadline,
        )
        owner_marked = [False]

        def _arm_cmd_item(item):
            repo, manifest_missing = item
            mark_it = need_owner_uncond and not owner_marked[0]
            return bool(_arm_dirty_repo(
                session, repo, state,
                manifest_missing=manifest_missing, preserve_wait_if_unchanged=True,
                violation_prefix='shell-правкой', deadline=arm_deadline,
                mark_needs_owner=mark_it, needs_owner_saved_out=owner_marked,
            ))

        armed_dirty, _, failed_rkeys = _arm_repos_with_retry(dirty_repos, _arm_cmd_item, deadline=arm_deadline)
        if (need_owner_uncond and not owner_marked[0]) or failed_rkeys:
            _safe_mark_needs_owner(mark_fn, session, deadline=refresh_deadline)
        elif need_owner_unconf:
            _safe_mark_needs_owner(mark_fn, session, only_if_unconfirmed_tier=True, deadline=refresh_deadline)
        refresh_repos = [repo for repo, manifest_missing in armed_dirty if not manifest_missing]
        release_key = (
            _transient_call_key(tool_name, False, cmd_line=cmd_line, workdirs=workdirs)
            if is_antigravity
            else None
        )
        _finish_post_tool_refresh_and_release(
            session, path, state, refresh_repos,
            release_call_key=release_key, keep_rkeys=failed_rkeys, mark_fn=mark_fn, deadline=refresh_deadline,
        )
    return {}


def hook(event):
    if os.environ.get(REVIEWER_ENV_FLAG) == '1':
        return {}
    if not isinstance(event, dict):
        return {}
    if 'hookEventName' in event:
        name = event.get('hookEventName')
        if name == 'PreInvocation':
            return _handle_pre_invocation_or_prompt(event)
        if name == 'PreToolUse':
            return _handle_pre_tool_use(event)
        if name == 'PostToolUse':
            return _handle_post_tool_use(event)
        if name == 'Stop':
            return stop(event)
        return {}
    name = event.get('hook_event_name')
    if name == 'UserPromptSubmit':
        return _handle_pre_invocation_or_prompt(event)
    if name == 'PostToolUse':
        return _handle_post_tool_use(event)
    if name == 'Stop':
        return stop(event)
    return {}
