"""Watched-repository baselining, dirty-tree detection, and auto-arming helpers."""

import math
import os
from pathlib import Path
import time

from . import rt
from .constants import (
    HEAD_ERROR,
    HOOK_BASELINE_BUDGET_SEC,
    MANIFEST,
    MANIFEST_UNVERIFIED_SENTINEL,
    MAX_WATCHED_ROOTS,
    SNAPSHOT_FAILED_SENTINEL,
    NotVerified,
    sha,
)
from .git_state import (
    _baseline_parts,
    _current_head,
    _dirty_file_snapshot,
    _extra_repo_mutated_since_turn,
    _git_metadata_mutated_since,
    _git_timeout_for,
    _make_baseline,
    _manifest_head_info,
    _stat_touched_since,
    changed_repo_status,
    confirm_repo_root,
    fingerprint,
    git,
    read_control,
    scoped_repo_probe_cache,
    try_repository,
)
from .session_store import (
    _auto_arm_repo,
    _auto_arm_repo_locked,
    _capture_or_unlink_snapshot,
    _read_passive_watch_dirty_snapshot,
    _read_watch_dirty_snapshot,
    _save_or_unlink_snapshot,
    _write_dirty_snapshot,
    _write_passive_watch_dirty_snapshot,
    _write_watch_dirty_snapshot,
    dirty_snapshot_path,
    passive_watch_dirty_snapshot_path,
    read_binding,
    state_directory,
    watch_dirty_snapshot_path,
)
from .tier_parser import _check_t0_changed_files


def _record_approved_manifest(approved_map, repo, rkey, *, timeout=None, deadline=None):
    """Pin unmodified/untracked/HEAD manifest SHA in approved_map (or unverified sentinel on error); return False on error."""
    if rkey in approved_map:
        return approved_map[rkey] != MANIFEST_UNVERIFIED_SENTINEL
    try:
        cur_sha = sha(read_control(repo / MANIFEST))
        head_status, head_sha = _manifest_head_info(repo, cur_sha, timeout=timeout, deadline=deadline)
        if head_status in ('match', 'untracked'):
            approved_map[rkey] = cur_sha
            return True
        if head_status == 'mismatch' and head_sha is not None:
            approved_map[rkey] = head_sha
            return True
        approved_map[rkey] = MANIFEST_UNVERIFIED_SENTINEL
        return False
    except (NotVerified, OSError):
        if os.path.lexists(repo / MANIFEST):
            approved_map[rkey] = MANIFEST_UNVERIFIED_SENTINEL
        return False


def _arm_dirty_repo(
    session, repo, state, *,
    manifest_missing=False,
    locked=False,
    override_owner_tier=None,
    preserve_wait_if_unchanged=False,
    preserve_waiting=False,
    expected_turn_seq=None,
    only_if_unbound=False,
    violation_prefix='правкой',
    deadline=None,
    mark_needs_owner=False,
    needs_owner_saved_out=None,
):
    """Auto-arm a dirty watched repo (enforcing T0 violations and deleted manifests consistently across hooks)."""
    arm_fn = _auto_arm_repo_locked if locked else _auto_arm_repo
    eff_tier = override_owner_tier if override_owner_tier is not None else state.get('owner_tier')
    kwargs = {
        'override_owner_tier': override_owner_tier,
        'preserve_wait_if_unchanged': preserve_wait_if_unchanged,
        'preserve_waiting': preserve_waiting,
        'expected_turn_seq': expected_turn_seq,
        'only_if_unbound': only_if_unbound,
        'deadline': deadline,
        'mark_needs_owner': mark_needs_owner,
        'needs_owner_saved_out': needs_owner_saved_out,
    }
    if locked:
        kwargs['locked_state'] = state
    if manifest_missing:
        return bool(arm_fn(session, repo, manifest_missing=True, skip_if_manifest_error=True, **kwargs))
    if eff_tier == 't0':
        bad_paths = _check_t0_changed_files(repo, session, deadline=deadline)
        if bad_paths:
            return bool(arm_fn(
                session, repo,
                tier_violation=(
                    f'Тир T0 нарушен {violation_prefix} ({", ".join(bad_paths[:5])}); '
                    'требуется подтверждение T1/T2 у владельца.'
                ),
                **kwargs,
            ))
        return False
    return bool(arm_fn(session, repo, **kwargs))


def _transient_call_key(tool_name, is_file_tool, *, targets=(), cmd_line='', workdirs=()):
    """Deterministic key pairing a PreToolUse call with its matching PostToolUse for transient baseline eviction."""
    if is_file_tool:
        body = 'file\0' + str(tool_name or '') + '\0' + '\0'.join(sorted(str(t) for t in targets))
    else:
        body = 'cmd\0' + str(tool_name or '') + '\0' + str(cmd_line or '') + '\0' + '\0'.join(str(w) for w in workdirs)
    return sha(body.encode('utf-8', 'surrogatepass'))[:16]


def _unlink_repo_dirty_snapshots(session, root):
    for snap_fn in (dirty_snapshot_path, watch_dirty_snapshot_path):
        try:
            snap_fn(session, root).unlink(missing_ok=True)
        except OSError:
            pass


def _parse_transient_call_map(raw_calls):
    """Normalize transient_call_repos into {call_key: [[cid, tr_rks, pin_rks, init_rks], ...]} (fail-closed on unknown entries)."""
    if not raw_calls:
        return {}
    if not isinstance(raw_calls, dict):
        return {'_corrupt': [['unknown:corrupt:0', [], ['*'], []]]}
    out = {}
    for ck, q in raw_calls.items():
        if not isinstance(ck, str):
            out['_corrupt'] = [['unknown:corrupt:key', [], ['*'], []]]
            continue
        if not isinstance(q, list):
            out[ck] = [[f'unknown:{ck}:0', [], ['*'], []]]
            continue
        entries = []
        for idx, item in enumerate(q):
            if (isinstance(item, list) and len(item) == 4
                    and isinstance(item[0], str)
                    and all(isinstance(part, list) for part in item[1:4])):
                tr_rks = [rk for rk in item[1] if isinstance(rk, str)]
                pin_rks = [rk for rk in item[2] if isinstance(rk, str)]
                init_rks = [rk for rk in item[3] if isinstance(rk, str)]
                if tr_rks or pin_rks or init_rks:
                    entries.append([item[0] or f'unknown:{ck}:{idx}', tr_rks, pin_rks, init_rks])
            else:
                # Fail closed on any unrecognized/corrupt entry: keep a '*' pin blocking Phase-2 Stop instead of dropping.
                raw_cid = item[0] if (isinstance(item, list) and item and isinstance(item[0], str) and item[0]) else f'unknown:{ck}:{idx}'
                entries.append([raw_cid, [], ['*'], []])
        if entries:
            out[ck] = entries
    return out


def _derive_transient_watched(call_map):
    """Derive transient_watched refcounts deterministically from transient_call_repos (single source of truth)."""
    counts = {}
    for q in call_map.values():
        for entry in q:
            if len(entry) >= 2 and isinstance(entry[1], list):
                for rk in entry[1]:
                    counts[rk] = counts.get(rk, 0) + 1
    return counts


def _split_release_entry(tr_rks, pin_rks, init_rks, keep_set, allowed_rkeys=None):
    """Split one call entry's repo lists into kept vs released sets and any missing allowed_rkeys."""
    if allowed_rkeys is not None:
        rem_tr = [rk for rk in tr_rks if (rk not in allowed_rkeys) or (rk in keep_set)]
        rel_tr = [rk for rk in tr_rks if (rk in allowed_rkeys) and (rk not in keep_set)]
        rem_pin = [rk for rk in pin_rks if (rk != '*' and rk not in allowed_rkeys) or (rk in keep_set)]
        rem_init = [rk for rk in init_rks if (rk not in allowed_rkeys) or (rk in keep_set)]
        missing = (
            [rk for rk in tr_rks if rk not in allowed_rkeys]
            + [rk for rk in pin_rks if rk != '*' and rk not in allowed_rkeys]
            + [rk for rk in init_rks if rk not in allowed_rkeys]
        )
    else:
        rem_tr = [rk for rk in tr_rks if rk in keep_set]
        rel_tr = [rk for rk in tr_rks if rk not in keep_set]
        rem_pin = [rk for rk in pin_rks if rk in keep_set]
        rem_init = [rk for rk in init_rks if rk in keep_set]
        missing = []
    return rem_tr, rel_tr, rem_pin, rem_init, missing


def _release_transient_watched_locked(
    session, state, call_key, *,
    release_all=False,
    checked_state=None,
    allowed_rkeys=None,
    keep_rkeys=(),
    unhandled_out=None,
):
    """Release checked PreToolUse calls and evict clean unbound transient external repos (caller holds exclusive lock)."""
    call_map = _parse_transient_call_map(state.get('transient_call_repos'))
    old_transient = state.get('transient_watched') or {}
    if not call_map and not old_transient:
        return False
    bound_roots = set()
    try:
        binding = read_binding(session)
        if binding:
            bound_roots = set(binding['repos'].keys())
    except (NotVerified, ValueError, OSError):
        # Fail closed on unreadable active.json: never evict if we cannot confirm binding state.
        return False

    watched = dict(state.get('watched_baselines') or {})
    approved = dict(state.get('approved_manifests') or {})
    changed = False

    # Promote bound repos from tr_rks/init_rks into pin_rks (never evicted, still blocks Phase-2 Stop until completion).
    for ck in list(call_map):
        promoted_q = []
        for cid, tr_rks, pin_rks, init_rks in call_map[ck]:
            rem_tr = [rk for rk in tr_rks if rk not in bound_roots]
            rem_init = [rk for rk in init_rks if rk not in bound_roots]
            promoted_pins = [rk for rk in (*tr_rks, *init_rks) if rk in bound_roots and rk not in pin_rks]
            if len(rem_tr) != len(tr_rks) or len(rem_init) != len(init_rks):
                changed = True
            eff_pin = list(dict.fromkeys([*pin_rks, *promoted_pins])) if promoted_pins else pin_rks
            if rem_tr or eff_pin or rem_init:
                promoted_q.append([cid, rem_tr, eff_pin, rem_init])
        if promoted_q:
            call_map[ck] = promoted_q
        else:
            call_map.pop(ck, None)

    checked_calls = _parse_transient_call_map(
        (checked_state if isinstance(checked_state, dict) else state).get('transient_call_repos')
    )
    keep_set = set(keep_rkeys)
    candidate_evict = set()

    target_keys = list(call_map) if release_all else ([call_key] if (call_key and call_key in call_map) else [])
    for ck in target_keys:
        if release_all:
            ck_checked_cids = {cid for q in checked_calls.values() for cid, _, _, _ in q}
            eff_allowed = None
        else:
            ck_checked_cids = {cid for cid, _, _, _ in checked_calls.get(ck, ())}
            eff_allowed = allowed_rkeys
        kept_q = []
        released_one = False
        for cid, tr_rks, pin_rks, init_rks in call_map[ck]:
            if cid not in ck_checked_cids or (not release_all and released_one):
                kept_q.append([cid, tr_rks, pin_rks, init_rks])
                continue
            rem_tr, rel_tr, rem_pin, rem_init, missing = _split_release_entry(
                tr_rks, pin_rks, init_rks, keep_set, eff_allowed,
            )
            if missing and isinstance(unhandled_out, set):
                unhandled_out.update(missing)
            if rel_tr or len(rem_pin) != len(pin_rks) or len(rem_init) != len(init_rks):
                changed = True
            if rel_tr:
                candidate_evict.update(rel_tr)
            if rem_tr or rem_pin or rem_init:
                kept_q.append([cid, rem_tr, rem_pin, rem_init])
            else:
                changed = True
            released_one = True
        if kept_q:
            call_map[ck] = kept_q
        else:
            call_map.pop(ck, None)

    new_transient = _derive_transient_watched(call_map)
    for rkey in candidate_evict:
        if rkey in new_transient or rkey in bound_roots:
            continue
        watched.pop(rkey, None)
        approved.pop(rkey, None)
        _unlink_repo_dirty_snapshots(session, Path(rkey))
        changed = True

    if new_transient != old_transient:
        changed = True
    if not changed:
        return False
    state['watched_baselines'] = watched
    state['approved_manifests'] = approved
    state['transient_watched'] = new_transient
    state['transient_call_repos'] = call_map
    return True


def _fast_manifest_root_hint(raw_path):
    """Zero-subprocess ancestor scan stopping at the nearest .git boundary."""
    try:
        probe = Path(raw_path).expanduser().resolve()
        if probe.is_file():
            probe = probe.parent
        for anc in (probe, *probe.parents):
            if os.path.lexists(anc / '.git'):
                return anc if (anc / MANIFEST).exists() else None
    except OSError:
        return None
    return None


def _sync_repo_dirty_snapshots(session, root, rkey, bound_roots, cur_dirty_snap, head):
    """Persist or invalidate dirty-*.json and watch-dirty-*.json for a watched repo."""
    # Never synthesize a post-edit T0 turn-start dirty-*.json for an already-bound repo.
    if rkey not in bound_roots:
        _save_or_unlink_snapshot(_write_dirty_snapshot, dirty_snapshot_path, session, root, cur_dirty_snap, head=head)
    _save_or_unlink_snapshot(_write_watch_dirty_snapshot, watch_dirty_snapshot_path, session, root, cur_dirty_snap, head=head)


def _capture_passive_agents_baseline(session, watched, deadline, *, fallback_deadline=None):
    """Keep ~/.agents out of active watched_baselines for unrelated sessions via a passive turn-start baseline."""
    passive = {}
    try:
        agents_hub = (Path.home() / '.agents').resolve()
        agents_key = str(agents_hub)
        if (agents_key not in watched and (agents_hub / MANIFEST).exists()
                and state_directory().resolve().is_relative_to(Path.home().resolve())):
            rem_agents = max(0.0, deadline - time.monotonic())
            eff_fallback = fallback_deadline if fallback_deadline is not None else (time.monotonic() + 1.0)
            p_base = _make_baseline(agents_hub, budget_seconds=min(1.0, rem_agents), head_deadline=eff_fallback)
            p_approved = {}
            manifest_dl = min(eff_fallback, time.monotonic() + max(0.5, min(1.0, rem_agents)))
            _record_approved_manifest(p_approved, agents_hub, agents_key, deadline=manifest_dl)
            if agents_key in p_approved:
                p_base['manifest'] = p_approved[agents_key]
            passive[agents_key] = p_base
            _capture_or_unlink_snapshot(
                _write_passive_watch_dirty_snapshot, passive_watch_dirty_snapshot_path,
                session, agents_hub, head=p_base['head'], deadline=min(eff_fallback, time.monotonic() + 1.0),
            )
    except OSError:
        pass
    return passive


def _iter_created_manifest_roots(state, *, skip_roots=(), session=None):
    """Yield unique init_rks (MANIFEST absent at PreToolUse, unbound & outside skip_roots) where MANIFEST now exists."""
    seen = set(skip_roots)
    candidates = []
    for q in _parse_transient_call_map(state.get('transient_call_repos')).values():
        for _, _, _, init_rks in q:
            for rkey in init_rks:
                if rkey != '*' and rkey not in seen:
                    seen.add(rkey)
                    candidates.append(rkey)
    if not candidates:
        return
    if session is not None:
        try:
            binding = read_binding(session)
            if binding:
                bound = set(binding['repos'].keys())
                candidates = [rk for rk in candidates if rk not in bound]
        except (NotVerified, ValueError, OSError):
            pass
    for rkey in candidates:
        root = Path(rkey)
        if os.path.lexists(root / MANIFEST):
            yield root


def _resolve_workspace_roots(event, deadline, cached_try_repo):
    """Resolve up to MAX_WATCHED_ROOTS workspace manifest roots within deadline (fail-closed via fast hints)."""
    raw_ws_inputs = []
    seen_raw_ws = set()
    cwd = event.get('cwd')
    if isinstance(cwd, str) and cwd and cwd not in seen_raw_ws:
        seen_raw_ws.add(cwd)
        raw_ws_inputs.append(cwd)
    for ws in (event.get('workspacePaths') or []):
        if isinstance(ws, str) and ws and ws not in seen_raw_ws:
            seen_raw_ws.add(ws)
            raw_ws_inputs.append(ws)

    workspace_roots = set()
    unresolved_ws_paths = []
    deadline_deferred_roots = set()
    for raw_ws in raw_ws_inputs:
        if len(workspace_roots) >= MAX_WATCHED_ROOTS:
            break
        if time.monotonic() >= deadline:
            hint_root = _fast_manifest_root_hint(raw_ws)
            if hint_root is not None:
                hkey = str(hint_root)
                workspace_roots.add(hkey)
                deadline_deferred_roots.add(hkey)
            continue
        ws_root = cached_try_repo(raw_ws)
        if ws_root is not None and (ws_root / MANIFEST).exists():
            ws_key = str(ws_root)
            workspace_roots.add(ws_key)
        elif ws_root is None:
            hint_root = _fast_manifest_root_hint(raw_ws)
            if hint_root is not None:
                hkey = str(hint_root)
                workspace_roots.add(hkey)
                deadline_deferred_roots.add(hkey)
            try:
                unresolved_ws_paths.append(Path(raw_ws).expanduser().resolve())
            except OSError:
                pass
    return workspace_roots, unresolved_ws_paths, deadline_deferred_roots


def _snapshot_watched_roots(session, event, state, *, prev_watched=None, prev_owner_tier=None, event_deadline=None):
    """Atomically capture new baselines, bind prior-turn edits under prev_owner_tier, and passively baseline ~/.agents."""
    bound_roots = set()
    try:
        existing_binding = read_binding(session)
        if existing_binding:
            bound_roots = set(existing_binding['repos'].keys())
    except (NotVerified, ValueError, OSError):
        bound_roots = set()

    budget = rt('HOOK_BASELINE_BUDGET_SEC', HOOK_BASELINE_BUDGET_SEC)
    start_mono = time.monotonic()
    fallback_deadline = start_mono + max(budget, 0.0) + 2.0
    if event_deadline is not None:
        fallback_deadline = min(fallback_deadline, event_deadline)
    deadline = min(start_mono + budget, fallback_deadline)
    fp_deadline = (
        min(deadline, fallback_deadline - 1.0)
        if (event_deadline is not None and fallback_deadline > start_mono)
        else deadline
    )
    repo_cache = {}

    def _cached_try_repo(raw_path, *, dl=None):
        eff_dl = fp_deadline if dl is None else dl
        if raw_path not in repo_cache:
            rem = eff_dl - time.monotonic()
            if rem <= 0.1:
                return None
            res = try_repository(raw_path, deadline=eff_dl)
            if res is not None:
                repo_cache[raw_path] = res
                repo_cache[str(res)] = res
            elif time.monotonic() < eff_dl - 0.1:
                repo_cache[raw_path] = None
            return res
        return repo_cache[raw_path]

    workspace_roots, unresolved_ws_paths, deadline_deferred_roots = _resolve_workspace_roots(
        event, fp_deadline, _cached_try_repo,
    )

    # Prioritize already-bound and previously-watched repos FIRST so large workspacePaths can never evict them.
    candidates = [*sorted(bound_roots)]
    if prev_watched:
        candidates.extend(sorted(prev_watched.keys()))
    candidates.extend(sorted(workspace_roots))

    watched = {}
    seen = set()

    if prev_watched:
        for old_root_str in sorted(prev_watched.keys()):
            old_root = Path(old_root_str)
            if not (old_root / MANIFEST).exists():
                if _arm_dirty_repo(
                    session, old_root, state,
                    manifest_missing=True, locked=True, override_owner_tier=prev_owner_tier, deadline=fallback_deadline,
                ):
                    bound_roots.add(old_root_str)

    for init_root in _iter_created_manifest_roots(state, skip_roots=bound_roots):
        if _arm_dirty_repo(
            session, init_root, state, locked=True, override_owner_tier=prev_owner_tier, deadline=fallback_deadline,
        ):
            rkey = str(init_root)
            bound_roots.add(rkey)
            if rkey not in candidates:
                candidates.insert(0, rkey)

    approved_map = dict(state.get('approved_manifests') or {})

    for raw in candidates:
        if raw in seen:
            continue
        watch_cap = max(MAX_WATCHED_ROOTS, len(bound_roots) + MAX_WATCHED_ROOTS)
        if raw not in bound_roots and not (prev_watched and raw in prev_watched) and len(watched) >= watch_cap:
            break
        use_fallback = (
            raw in bound_roots
            or bool(prev_watched and raw in prev_watched)
            or raw in deadline_deferred_roots
        )
        root = _cached_try_repo(raw, dl=fallback_deadline if use_fallback else fp_deadline)
        if root is None:
            # Preserve prior watched/bound/deferred entry on transient git failure instead of silently unwatching.
            if use_fallback and (Path(raw) / MANIFEST).exists():
                seen.add(raw)
                watched[raw] = (
                    prev_watched[raw]
                    if (prev_watched and raw in prev_watched)
                    else {'wt': SNAPSHOT_FAILED_SENTINEL, 'head': HEAD_ERROR}
                )
                _record_approved_manifest(
                    approved_map, Path(raw), raw, deadline=min(fallback_deadline, time.monotonic() + 0.5),
                )
                approved_map.setdefault(raw, MANIFEST_UNVERIFIED_SENTINEL)
            continue
        if str(root) in seen or not (root / MANIFEST).exists():
            continue
        rkey = str(root)
        seen.add(rkey)
        remaining = fp_deadline - time.monotonic()
        base_entry = _make_baseline(root, budget_seconds=remaining, head_deadline=fallback_deadline)

        cur_dirty_snap = None
        try:
            cur_dirty_snap = _dirty_file_snapshot(
                root, deadline=min(fallback_deadline, max(deadline, time.monotonic() + 1.0)),
            )
        except (NotVerified, OSError):
            cur_dirty_snap = None

        if prev_watched and rkey in prev_watched:
            old_wt, old_head = _baseline_parts(prev_watched[rkey])
            prior_changed = False
            if old_wt and old_wt != SNAPSHOT_FAILED_SENTINEL and base_entry['wt'] != SNAPSHOT_FAILED_SENTINEL:
                prior_changed = (base_entry['wt'] != old_wt)
            else:
                head_err = (old_head == HEAD_ERROR) or (base_entry['head'] == HEAD_ERROR)
                head_moved = head_err or (bool(old_head) and base_entry['head'] != old_head)
                if head_moved:
                    prior_changed = True
                else:
                    has_w, _, old_wdirty = _read_watch_dirty_snapshot(session, root)
                    prior_changed = (not has_w or cur_dirty_snap is None or cur_dirty_snap != old_wdirty)
            if prior_changed:
                if _arm_dirty_repo(
                    session, root, state, locked=True, override_owner_tier=prev_owner_tier, deadline=fallback_deadline,
                ):
                    bound_roots.add(rkey)
                    fresh_sha = (state.get('approved_manifests') or {}).get(rkey)
                    if fresh_sha is not None:
                        approved_map.setdefault(rkey, fresh_sha)

        # Do not carry clean, unbound non-workspace repos (e.g. from prior transient PreToolUse mentions) into new turns.
        is_workspace = (rkey in workspace_roots) or any(
            wp == root or wp.is_relative_to(root) for wp in unresolved_ws_paths
        )
        if rkey not in bound_roots and not is_workspace:
            approved_map.pop(rkey, None)
            _unlink_repo_dirty_snapshots(session, root)
            continue

        watched[rkey] = base_entry
        _sync_repo_dirty_snapshots(session, root, rkey, bound_roots, cur_dirty_snap, base_entry['head'])
        manifest_dl = min(fallback_deadline, max(deadline, time.monotonic() + 1.0))
        if not _record_approved_manifest(approved_map, root, rkey, deadline=manifest_dl):
            watched[rkey] = {'wt': SNAPSHOT_FAILED_SENTINEL, 'head': base_entry['head']}

    state['watched_baselines'] = watched
    state['passive_baselines'] = _capture_passive_agents_baseline(
        session, watched, fp_deadline, fallback_deadline=fallback_deadline,
    )
    state['approved_manifests'] = approved_map
    state['transient_watched'] = {}
    state['transient_call_repos'] = {}


def _is_watched_repo_dirty_fallback(root, expected_head, is_sentinel, session, *, deadline=None, passive=False):
    """Compare HEAD movement + watch-dirty delta when full fingerprint is unavailable or times out (fail-closed)."""
    try:
        if deadline is not None and time.monotonic() >= deadline:
            return True
        cur_head = _current_head(root, timeout=_git_timeout_for(deadline))
        head_err = (expected_head == HEAD_ERROR) or (cur_head == HEAD_ERROR)
        if head_err or (bool(expected_head) and cur_head != expected_head):
            return True
        read_snap = _read_passive_watch_dirty_snapshot if passive else _read_watch_dirty_snapshot
        has_snap, _, base_dirty = read_snap(session, root) if session else (False, '', {})
        if has_snap:
            snap_deadline = min(deadline, time.monotonic() + 1.0) if deadline is not None else (time.monotonic() + 1.0)
            cur_dirty = _dirty_file_snapshot(root, deadline=snap_deadline)
            return cur_dirty != base_dirty
        if is_sentinel or session is not None:
            return True
        return bool(changed_repo_status(root, timeout=_git_timeout_for(deadline)))
    except (NotVerified, OSError):
        return True


def _compare_baseline_entry(root, raw_entry, deadline, session, *, fallback_deadline=None, passive=False):
    """Return True if root diverged from raw_entry under the shared deadline (falling back on timeout)."""
    remaining = deadline - time.monotonic()
    base_wt, expected_head = _baseline_parts(raw_entry)
    is_sentinel = (not base_wt) or base_wt == SNAPSHOT_FAILED_SENTINEL
    if is_sentinel or remaining <= 0.15:
        return _is_watched_repo_dirty_fallback(
            root, expected_head, is_sentinel, session, deadline=fallback_deadline, passive=passive,
        )
    fp_fn = rt('fingerprint', fingerprint)
    try:
        return fp_fn(root, budget_seconds=remaining) != base_wt
    except (NotVerified, OSError):
        return _is_watched_repo_dirty_fallback(
            root, expected_head, is_sentinel, session, deadline=fallback_deadline, passive=passive,
        )


def _manifest_was_deleted_this_turn(extra_res, ekey, state, turn_started_at, deadline):
    """Confirm missing MANIFEST on an external Git root represents real deletion (avoiding false binds on plain repos)."""
    if deadline is not None and time.monotonic() >= deadline:
        return True
    try:
        with scoped_repo_probe_cache(budget_seconds=_git_timeout_for(deadline)):
            if confirm_repo_root(extra_res) != extra_res:
                return False
    except NotVerified:
        return True
    if ekey in (state.get('approved_manifests') or {}) or ekey in (state.get('passive_baselines') or {}):
        return True
    manifest_path = extra_res / MANIFEST
    try:
        fs_threshold = float(turn_started_at) - 0.1 if turn_started_at else None
        git_threshold = math.floor(float(turn_started_at)) - 1 if turn_started_at else None
        if os.path.lexists(manifest_path):
            # Dangling symlink at MANIFEST: flag iff turn start unknown or symlink was created/modified this turn.
            return True if fs_threshold is None else _stat_touched_since(manifest_path, fs_threshold)
        in_index = bool(
            git(extra_res, 'ls-files', '--error-unmatch', '--', MANIFEST, allowed=(0, 1), timeout=_git_timeout_for(deadline)).strip()
        )
        head_out = git(
            extra_res, 'rev-parse', '--verify', '--quiet', 'HEAD', allowed=(0, 1), timeout=_git_timeout_for(deadline)
        ).strip()
        in_head = bool(
            head_out and git(extra_res, 'ls-tree', 'HEAD', '--', MANIFEST, allowed=(0,), timeout=_git_timeout_for(deadline)).strip()
        )
        if in_index or in_head:
            if fs_threshold is None:
                return True
            if _stat_touched_since(extra_res, fs_threshold):
                return True
            return _git_metadata_mutated_since(extra_res, fs_threshold, git_threshold, deadline)
        # Neither in index nor HEAD: catch `git rm .quality-harness.json && git commit` performed in this turn.
        if head_out and fs_threshold is not None and _git_metadata_mutated_since(extra_res, fs_threshold, git_threshold, deadline):
            ct_raw = os.fsdecode(
                git(extra_res, 'log', '-1', '--format=%ct', '--', MANIFEST, allowed=(0, 1), timeout=_git_timeout_for(deadline))
            ).strip()
            if ct_raw and float(ct_raw) >= git_threshold:
                return True
        return False
    except (NotVerified, OSError, ValueError):
        return True


def _detect_dirty_watched_repos(state, *, extra_repos=(), extra_repo_paths=None, session=None, skip_roots=(), deadline=None):
    """Check watched repos (plus explicit extra_repos from mutating commands) fail-closed under one shared deadline."""
    dirty = []
    seen = set()
    skip_set = set(skip_roots)
    now = time.monotonic()
    budget = rt('HOOK_BASELINE_BUDGET_SEC', HOOK_BASELINE_BUDGET_SEC)
    if deadline is not None:
        fallback_deadline = min(now + budget + 1.5, deadline)
        eff_deadline = min(now + budget, fallback_deadline - 1.0) if fallback_deadline > now else fallback_deadline
    else:
        eff_deadline = now + budget
        fallback_deadline = eff_deadline + 1.5
    for root_str, raw_entry in (state.get('watched_baselines') or {}).items():
        if root_str in skip_set:
            seen.add(root_str)
            continue
        root = Path(root_str)
        seen.add(root_str)
        if not (root / MANIFEST).exists():
            dirty.append((root, True))
            continue
        if _compare_baseline_entry(root, raw_entry, eff_deadline, session, fallback_deadline=fallback_deadline):
            dirty.append((root, False))

    dirty_rkeys = {str(r) for r, _ in dirty}
    for init_root in _iter_created_manifest_roots(state, skip_roots=dirty_rkeys | skip_set, session=session):
        seen.add(str(init_root))
        dirty.append((init_root, False))

    passive_map = state.get('passive_baselines') or {}
    turn_started_at = state.get('turn_started_at', 0.0)
    extra_paths_map = extra_repo_paths or {}
    for extra in extra_repos:
        extra_res = Path(extra).resolve()
        ekey = str(extra_res)
        if ekey in seen or ekey in skip_set:
            continue
        seen.add(ekey)
        if not (extra_res / MANIFEST).exists():
            if _manifest_was_deleted_this_turn(extra_res, ekey, state, turn_started_at, fallback_deadline):
                dirty.append((extra_res, True))
            continue
        if ekey in passive_map:
            if _compare_baseline_entry(
                extra_res, passive_map[ekey], eff_deadline, session, fallback_deadline=fallback_deadline, passive=True,
            ):
                dirty.append((extra_res, False))
        elif _extra_repo_mutated_since_turn(
            extra_res, turn_started_at, deadline=fallback_deadline, target_paths=extra_paths_map.get(extra_res, ()),
        ):
            dirty.append((extra_res, False))
    return dirty
