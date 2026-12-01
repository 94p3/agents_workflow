"""Owner tier directive parser, Antigravity transcript reader, T0 allowlist, and tier-binding sync."""

import json
import os
from pathlib import Path
import re
import secrets
import stat
import time
from typing import NamedTuple

from . import rt
from .constants import (
    EXPLICIT_INLINE_TIER_RE,
    EXPLICIT_START_TIER_RE,
    HEAD_ERROR,
    HOOK_BASELINE_BUDGET_SEC,
    MAX_TRANSCRIPT_TAIL_BYTES,
    NEGATION_RE,
    POST_TIER_NEGATION_RE,
    RECOMMENDED_PREFIX_RE,
    SHORT_REPLY_TIER_RE,
    SNAPSHOT_FAILED_SENTINEL,
    T0_FORBIDDEN_DIRS,
    T0_SAFE_FILENAMES,
    TECHNICAL_NOUN_TIER_RE,
    TIER_QUESTION_HINT_RE,
    TIER_RANK,
    TIER_TOKEN_RE,
    VALID_TIERS,
    NotVerified,
    model_family,
    normalize_tier_token,
    sha,
)
from .git_state import _current_head, _dirty_file_snapshot, fingerprint
from .session_store import (
    _read_dirty_snapshot,
    _write_dirty_snapshot,
    binding_path,
    dirty_snapshot_path,
    read_binding,
    write_record,
)


def _extract_single_affirmative_tier(text):
    """Return normalized single affirmative tier token if unambiguous and not negated/interrogative, else None."""
    matches = list(TIER_TOKEN_RE.finditer(text))
    tokens = {normalize_tier_token(m.group(1)) for m in matches}
    tokens.discard(None)
    if len(tokens) != 1:
        return None
    first_match = matches[0]
    prefix = text[:first_match.start()]
    after = text[first_match.end():]
    first_line = text.strip().splitlines()[0].strip()
    if first_line.endswith('?') or re.match(r'^\s*\]?\s*\?', after):
        return None
    if NEGATION_RE.search(prefix) or POST_TIER_NEGATION_RE.match(after):
        return None
    return next(iter(tokens))


def parse_owner_tier_directive(text):
    """Parse an unambiguous affirmative owner tier directive (T0/T1/T2); ignore prose, negations, and multi-token text."""
    if not isinstance(text, str) or not text.strip():
        return None
    only = _extract_single_affirmative_tier(text)
    if only is None or TECHNICAL_NOUN_TIER_RE.search(text):
        return None
    if SHORT_REPLY_TIER_RE.match(text):
        return only
    if EXPLICIT_START_TIER_RE.match(text):
        return only
    if EXPLICIT_INLINE_TIER_RE.search(text):
        return only
    return None


def _find_tier_question_indices(tool_calls):
    """Return 1-based question indices inside ask_question calls whose prompt explicitly asks about task tier."""
    indices = []
    for call in tool_calls:
        if not isinstance(call, dict) or call.get('name') != 'ask_question':
            continue
        args = call.get('args') or {}
        if not isinstance(args, dict):
            continue
        raw_q = args.get('questions')
        if isinstance(raw_q, str):
            try:
                raw_q = json.loads(raw_q)
            except json.JSONDecodeError:
                raw_q = None
        if isinstance(raw_q, list):
            for idx, q in enumerate(raw_q, start=1):
                q_text = q.get('question', '') if isinstance(q, dict) else str(q)
                if TIER_QUESTION_HINT_RE.search(q_text):
                    indices.append(idx)
    return indices


def _parse_ask_answer_tier(ans_text):
    """Parse owner's affirmative tier choice from an ask_question answer already anchored to a tier question."""
    cleaned = RECOMMENDED_PREFIX_RE.sub('', (ans_text or '').strip()).strip()
    if not cleaned:
        return None
    if re.search(
        r'(?:^|\n)\s*(?:не\s+(?:подтверждаю|надо|нужно)|нет|no|not|отмена|cancel)(?![A-Za-zА-Яа-яЁё0-9_])',
        cleaned,
        re.IGNORECASE,
    ):
        return None
    direct = parse_owner_tier_directive(cleaned)
    if direct is not None:
        return direct
    return _extract_single_affirmative_tier(cleaned)


def _parse_ask_answer_block(content):
    """Extract {question_index: answer_text} from a GENERIC ask_question tool-result content block."""
    if not isinstance(content, str):
        return {}
    if any(marker in content for marker in ('Showing lines ', 'Command output:', 'Command exited with code ')):
        return {}
    for trailer in ('\nThe following is a <SYSTEM_MESSAGE>', '<SYSTEM_MESSAGE>'):
        pos = content.find(trailer)
        if pos != -1:
            content = content[:pos]
    answers_by_num = {}
    cur_q = None
    in_header = True
    for ln in content.splitlines():
        s = ln.strip()
        if not s:
            continue
        if in_header and (s.startswith('Created At:') or s.startswith('Completed At:')):
            continue
        m = re.match(r'^A(\d+):\s*(.*)$', s)
        if m:
            in_header = False
            cur_q = int(m.group(1))
            answers_by_num[cur_q] = m.group(2).strip()
        elif in_header:
            return {}
        elif cur_q is not None:
            prev_val = answers_by_num[cur_q]
            answers_by_num[cur_q] = f'{prev_val}\n{s}' if prev_val else s
    return answers_by_num


class _TranscriptScan(NamedTuple):
    tier: object
    tier_step: int
    families: set
    max_step: int
    readable: bool
    match_user_step: int
    last_user_step: int
    user_steps_above_wm: int


def _scan_transcript(
    transcript_path, min_tier_step=-1, min_family_step=-1, *,
    current_prompt_hash=None, current_prompt_text=None, current_prompt_len=None, min_match_user_step=-1,
):
    """Single-pass Antigravity JSONL transcript tail scan returning a typed _TranscriptScan."""
    empty = _TranscriptScan(None, min_tier_step, set(), min_family_step, False, -1, -1, 0)
    if not transcript_path:
        return empty
    path = Path(transcript_path)
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                return empty
            if opened.st_size > MAX_TRANSCRIPT_TAIL_BYTES:
                stream.seek(opened.st_size - MAX_TRANSCRIPT_TAIL_BYTES)
                stream.readline()
            raw = stream.read(MAX_TRANSCRIPT_TAIL_BYTES + 1)
    except OSError:
        return empty

    steps = []
    observed_families = set()
    max_step = max(min_tier_step, min_family_step)
    last_user_step = -1
    matching_user_step = -1
    user_steps_above_wm = set()
    for line in raw.decode('utf-8', errors='replace').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        step_idx = obj.get('step_index')
        if not isinstance(step_idx, int):
            continue
        if step_idx > max_step:
            max_step = step_idx
        steps.append(obj)
        if obj.get('type') == 'USER_INPUT':
            if step_idx > last_user_step:
                last_user_step = step_idx
            if step_idx > min_match_user_step:
                user_steps_above_wm.add(step_idx)
            u_content = obj.get('content')
            if step_idx > min_match_user_step and isinstance(u_content, str) and u_content.strip():
                matched_prompt = bool(
                    current_prompt_hash and sha(u_content.strip().encode('utf-8', 'surrogatepass')) == current_prompt_hash
                )
                if not matched_prompt and (current_prompt_hash or isinstance(current_prompt_text, str)):
                    req_m = re.search(r'<USER_REQUEST>\s*(.*)\s*</USER_REQUEST>', u_content, re.DOTALL)
                    trunc_fields = obj.get('truncated_fields')
                    has_trunc_meta = isinstance(trunc_fields, list) and ('content' in trunc_fields)
                    after_req = u_content[req_m.end():].strip() if req_m else ''
                    if req_m and (not after_req or after_req.startswith('<')):
                        unwrapped = req_m.group(1).strip()
                        is_truncated = bool(re.search(r'(?:\[truncated\]|\(truncated\))$', unwrapped))
                    elif re.search(r'(?:^|\n)\s*<USER_REQUEST>', u_content):
                        unwrapped = u_content.split('<USER_REQUEST>', 1)[1].strip()
                        is_truncated = True
                    else:
                        unwrapped = u_content.strip()
                        is_truncated = has_trunc_meta or bool(re.search(r'(?:\[truncated\]|\(truncated\))$', unwrapped))
                    if current_prompt_hash and unwrapped and sha(unwrapped.encode('utf-8', 'surrogatepass')) == current_prompt_hash:
                        matched_prompt = True
                    elif isinstance(current_prompt_text, str):
                        stripped_cur = current_prompt_text.strip()
                        eff_len = current_prompt_len if current_prompt_len is not None else len(stripped_cur)
                        if stripped_cur and eff_len == len(stripped_cur) and unwrapped == stripped_cur:
                            matched_prompt = True
                        elif is_truncated and stripped_cur:
                            prefix = re.sub(
                                r'(?:\s*(?:\.\.\.|…)?\s*(?:\[truncated\]|\(truncated\))|\s*(?:\.\.\.|…))+$',
                                '',
                                unwrapped,
                            ).strip()
                            if len(prefix) >= 120 and eff_len >= len(prefix):
                                if len(stripped_cur) >= len(prefix):
                                    if stripped_cur.startswith(prefix):
                                        matched_prompt = True
                                elif eff_len > len(stripped_cur) and prefix.startswith(stripped_cur):
                                    matched_prompt = True
                if matched_prompt and step_idx > matching_user_step:
                    matching_user_step = step_idx
        if step_idx > min_family_step and obj.get('type') == 'PLANNER_RESPONSE' and isinstance(obj.get('model'), str):
            fam = model_family(obj['model'])
            if fam:
                observed_families.add(fam)

    found_tier = None
    found_step = min_tier_step
    effective_min = max(min_tier_step, min_family_step, last_user_step, matching_user_step)
    for idx, step in enumerate(steps):
        if step['step_index'] <= effective_min or step.get('type') != 'PLANNER_RESPONSE':
            continue
        tool_calls = step.get('tool_calls') or []
        if not isinstance(tool_calls, list):
            continue
        tier_q_indices = _find_tier_question_indices(tool_calls)
        if not tier_q_indices:
            continue
        for follow in steps[idx + 1:]:
            if follow.get('type') == 'PLANNER_RESPONSE':
                break
            if follow.get('type') != 'GENERIC':
                continue
            answers_by_num = _parse_ask_answer_block(follow.get('content', ''))
            if not answers_by_num:
                continue
            matched_here = False
            for q_num in tier_q_indices:
                if q_num in answers_by_num:
                    candidate = _parse_ask_answer_tier(answers_by_num[q_num])
                    if candidate is not None:
                        found_tier = candidate
                        found_step = follow['step_index']
                        matched_here = True
                        break
            if matched_here:
                break
    return _TranscriptScan(
        found_tier, found_step, observed_families, max_step,
        True, matching_user_step, last_user_step, len(user_steps_above_wm),
    )


def read_transcript_metadata(
    transcript_path, min_tier_step=-1, min_family_step=-1, *,
    current_prompt_hash=None, current_prompt_text=None, min_match_user_step=-1,
):
    """Inspect Antigravity JSONL transcript tail for author families, max step, and current-turn ask_question tier."""
    scan = _scan_transcript(
        transcript_path, min_tier_step=min_tier_step, min_family_step=min_family_step,
        current_prompt_hash=current_prompt_hash, current_prompt_text=current_prompt_text,
        min_match_user_step=min_match_user_step,
    )
    return scan.tier, scan.tier_step, scan.families, scan.max_step


def is_t0_allowed_path(target_path, repo_root):
    """Strict filename allowlist for T0 edits (plain docs only, rejecting symlinks and ~/.agents)."""
    agents_hub = (Path.home() / '.agents').resolve()
    resolved_root = repo_root.resolve()
    if resolved_root == agents_hub or resolved_root.is_relative_to(agents_hub):
        return False
    raw_target = Path(target_path).expanduser()
    # Reject symlinks BEFORE .resolve() so `ln -sf README.md app.py` can NEVER pass as T0-allowed!
    if raw_target.is_symlink():
        return False
    try:
        # Also verify no intermediate component inside repo_root is a symlink and lexical name matches allowlist.
        abs_raw = raw_target if raw_target.is_absolute() else (resolved_root / raw_target)
        parent_resolved = abs_raw.parent.resolve()
        if not parent_resolved.is_relative_to(resolved_root):
            return False
        probe = abs_raw
        while probe != resolved_root and probe != probe.parent:
            if probe.is_symlink():
                return False
            probe = probe.parent
    except OSError:
        return False
    resolved_target = abs_raw.resolve()
    if resolved_target == agents_hub or resolved_target.is_relative_to(agents_hub):
        return False
    if not resolved_target.is_relative_to(resolved_root):
        return False
    rel = resolved_target.relative_to(resolved_root)
    if any(part in T0_FORBIDDEN_DIRS for part in rel.parts[:-1]):
        return False
    return rel.name in T0_SAFE_FILENAMES and raw_target.name in T0_SAFE_FILENAMES


def _check_t0_changed_files(root, session=None, *, deadline=None):
    """Return non-T0-allowed relative paths changed (content, index, mode, or HEAD commit) since task/turn start."""
    budget = rt('HOOK_BASELINE_BUDGET_SEC', HOOK_BASELINE_BUDGET_SEC)
    eff_dl = time.monotonic() + budget
    if deadline is not None:
        eff_dl = min(eff_dl, deadline)
    try:
        current = _dirty_file_snapshot(root, deadline=eff_dl)
    except (NotVerified, OSError):
        return ['<git-status-error>']
    if session is not None:
        has_snap, base_head, baseline = _read_dirty_snapshot(session, root)
        if not has_snap:
            return ['<no-t0-baseline>']
    else:
        base_head, baseline = '', {}
    rem_head = eff_dl - time.monotonic()
    if rem_head <= 0:
        return ['<git-status-error>']
    cur_head = _current_head(root, timeout=min(4.0, rem_head))
    if base_head == HEAD_ERROR or cur_head == HEAD_ERROR or (base_head and cur_head != base_head):
        return ['<HEAD-changed>']
    touched = set()
    for rel, sig in current.items():
        if baseline.get(rel) != sig:
            touched.add(rel)
    for rel in baseline:
        if rel not in current:
            touched.add(rel)
    return [rel for rel in sorted(touched) if not is_t0_allowed_path(root / rel, root)]


def _sync_binding_tier_locked(session, new_tier, state, *, explicit_fresh=False, deadline=None):
    """Atomically sync active.json tier on explicit owner upgrade (T1->T2), clarification (T2->T1), or clean T0 disarm."""
    if new_tier not in VALID_TIERS:
        return None
    path = binding_path(session)
    try:
        binding = read_binding(session)
    except (NotVerified, ValueError, OSError):
        return None
    if binding is None:
        return None
    old_tier = binding.get('tier', 't2')
    t0_timeout_msg = 'Не удалось подтвердить переход на T0 в пределах бюджета хука; сохранён прежний тир.'

    if new_tier == 't0' and explicit_fresh:
        if state.get('needs_owner'):
            state['owner_tier'] = old_tier
            return None
        agents_hub = (Path.home() / '.agents').resolve()
        is_strong_binding = bool(binding.get('explicit_arm')) or binding.get('created_with_tier') in ('t1', 't2')
        can_disarm_waiting_plan = bool(binding.get('explicit_arm')) and bool(binding.get('waiting'))
        if is_strong_binding and not can_disarm_waiting_plan:
            state['owner_tier'] = old_tier
            return None
        budget = rt('HOOK_BASELINE_BUDGET_SEC', HOOK_BASELINE_BUDGET_SEC)
        fp_fn = rt('fingerprint', fingerprint)
        pending_t0_snaps = []
        for root_str, entry in binding['repos'].items():
            resolved = Path(root_str).resolve()
            if resolved == agents_hub or resolved.is_relative_to(agents_hub):
                state['owner_tier'] = old_tier
                return None
            if entry.get('tier_violation') or entry.get('manifest_error') or entry.get('manifest_needs_reapproval'):
                state['owner_tier'] = old_tier
                return None
            if can_disarm_waiting_plan:
                arm_wt = str(entry.get('arm_wt') or '')
                arm_head = str(entry.get('arm_head') or '')
                if not arm_wt or arm_wt == SNAPSHOT_FAILED_SENTINEL or not arm_head or arm_head == HEAD_ERROR:
                    state['owner_tier'] = old_tier
                    return None
                try:
                    step_start = time.monotonic()
                    step_budget = min(budget, deadline - step_start) if deadline is not None else budget
                    if deadline is not None and step_budget <= 0.1:
                        state['owner_tier'] = old_tier
                        return t0_timeout_msg
                    if fp_fn(resolved, budget_seconds=step_budget) != arm_wt:
                        state['owner_tier'] = old_tier
                        return None
                    head_to = min(4.0, deadline - time.monotonic()) if deadline is not None else 4.0
                    if deadline is not None and head_to <= 0.1:
                        state['owner_tier'] = old_tier
                        return t0_timeout_msg
                    cur_head = _current_head(resolved, timeout=head_to)
                    if cur_head != arm_head:
                        state['owner_tier'] = old_tier
                        if cur_head == HEAD_ERROR and deadline is not None and time.monotonic() >= deadline - 0.1:
                            return t0_timeout_msg
                        return None
                    if not os.path.lexists(dirty_snapshot_path(session, resolved)):
                        snap_dl = time.monotonic() + max(budget, 1.0)
                        if deadline is not None:
                            snap_dl = min(snap_dl, deadline)
                        cur_snap = _dirty_file_snapshot(resolved, deadline=snap_dl)
                        pending_t0_snaps.append((resolved, cur_snap, arm_head))
                except (NotVerified, OSError):
                    state['owner_tier'] = old_tier
                    now_err = time.monotonic()
                    if deadline is not None and (now_err >= deadline - 0.1 or (now_err - step_start) >= step_budget - 0.1):
                        return t0_timeout_msg
                    return None
            else:
                if not os.path.lexists(dirty_snapshot_path(session, resolved)):
                    state['owner_tier'] = old_tier
                    return None
                if deadline is not None and (deadline - time.monotonic()) <= 0.1:
                    state['owner_tier'] = old_tier
                    return t0_timeout_msg
                if _check_t0_changed_files(resolved, session, deadline=deadline):
                    state['owner_tier'] = old_tier
                    if deadline is not None and time.monotonic() >= deadline - 0.1:
                        return t0_timeout_msg
                    return None
        for resolved, cur_snap, arm_head in pending_t0_snaps:
            try:
                _write_dirty_snapshot(session, resolved, cur_snap, head=arm_head)
            except (NotVerified, OSError):
                state['owner_tier'] = old_tier
                return None
        path.unlink(missing_ok=True)
        return None

    if new_tier not in ('t1', 't2'):
        return None

    has_violation = any(entry.get('tier_violation') for entry in binding['repos'].values())
    if TIER_RANK[new_tier] > TIER_RANK[old_tier] or has_violation or (explicit_fresh and new_tier != old_tier):
        binding['tier'] = new_tier
        binding['revision'] = secrets.token_hex(16)
        binding['waiting'] = False
        binding['wait_reason'] = ''
        for entry in binding['repos'].values():
            entry.pop('finish', None)
            entry['tier_violation'] = ''
        write_record(path, binding)
    return None


def _detect_transcript_new_turn(event, state, effective_hash, user_text):
    """Single-read transcript check for Antigravity repeat-prompt new turns; returns (is_new_turn, _TranscriptScan)."""
    wm_user_step = int(state.get('watermark_user_step', -1))
    scan = _scan_transcript(
        event['transcriptPath'],
        min_tier_step=state.get('tier_consumed_step', -1),
        min_family_step=state.get('task_start_step', -1),
        current_prompt_hash=effective_hash,
        current_prompt_text=user_text,
        min_match_user_step=wm_user_step,
    )
    if not scan.readable:
        return False, scan
    if bool(state.get('turn_user_step_anchored')):
        is_new = (scan.match_user_step > wm_user_step) or (wm_user_step >= 0 and scan.last_user_step > wm_user_step)
    else:
        is_new = scan.user_steps_above_wm >= 2
    return is_new, scan


def _refresh_session_from_event(
    session, event, state, *, force_new_turn=False, prefetched_transcript=None, known_user_flushed=False,
):
    """Update author_families and owner_tier once per prompt/answer (single transcript read, truncated-USER_INPUT safe)."""
    is_antigravity = 'hookEventName' in event
    fam = model_family(event.get('modelName')) if is_antigravity else 'openai'
    if fam and fam not in state['author_families']:
        state['author_families'] = sorted(set(state['author_families']) | {fam})

    tier_changed_fresh = False
    user_text = event.get('lastUserInput') if is_antigravity else event.get('prompt')
    stripped_user_text = user_text.strip() if isinstance(user_text, str) else ''
    cur_prompt_hash = (
        sha(stripped_user_text.encode('utf-8', 'surrogatepass')) if stripped_user_text else ''
    )
    state_prompt_hash = state.get('prompt_hash')
    ev_name = event.get('hookEventName') if is_antigravity else event.get('hook_event_name')
    is_stale_turn_prompt = (
        is_antigravity
        and ev_name != 'PreInvocation'
        and bool(cur_prompt_hash)
        and bool(state_prompt_hash)
        and cur_prompt_hash != state_prompt_hash
    )
    is_fresh_prompt_event = (not is_stale_turn_prompt) and (
        force_new_turn
        or (not is_antigravity and ev_name == 'UserPromptSubmit')
        or (is_antigravity and ev_name == 'PreInvocation' and bool(state.get('turn_closed')))
        or (bool(cur_prompt_hash) and cur_prompt_hash != state.get('tier_prompt_hash'))
    )
    needs_watermark_anchor = (not is_stale_turn_prompt) and (
        force_new_turn
        or (is_antigravity and ev_name == 'PreInvocation' and bool(state.get('turn_closed')))
        or (bool(cur_prompt_hash) and cur_prompt_hash != state.get('watermark_prompt_hash'))
    )
    if not is_stale_turn_prompt and stripped_user_text and (
        needs_watermark_anchor or not state.get('prompt_prefix')
    ):
        state['prompt_prefix'] = stripped_user_text[:512]
        state['prompt_len'] = len(stripped_user_text)
    if is_fresh_prompt_event:
        parsed = parse_owner_tier_directive(user_text)
        if parsed is not None:
            state['owner_tier'] = parsed
            state['tier_prompt_hash'] = cur_prompt_hash
            tier_changed_fresh = True
            needs_watermark_anchor = True

    if not (is_antigravity and event.get('transcriptPath')):
        if needs_watermark_anchor:
            if cur_prompt_hash:
                state['watermark_prompt_hash'] = cur_prompt_hash
            state['turn_user_step_anchored'] = False
            state['tier_consumed_step'] = max(state.get('tier_consumed_step', -1), state.get('last_seen_step', -1))
            state['pending_tier_watermark'] = bool(is_antigravity)
        return state, tier_changed_fresh

    prev_last_seen = state.get('last_seen_step', -1)
    wm_user_step = state.get('watermark_user_step', -1)
    target_ph = cur_prompt_hash if (not is_stale_turn_prompt and cur_prompt_hash) else state_prompt_hash
    if not is_stale_turn_prompt and stripped_user_text:
        target_text = stripped_user_text
        target_len = len(stripped_user_text)
    else:
        target_text = state.get('prompt_prefix') or None
        raw_plen = state.get('prompt_len')
        target_len = raw_plen if (type(raw_plen) is int and raw_plen > 0) else (len(target_text) if target_text else None)
    if prefetched_transcript is not None:
        scan = prefetched_transcript
    else:
        min_match_step = prev_last_seen if needs_watermark_anchor else wm_user_step
        scan = _scan_transcript(
            event['transcriptPath'],
            min_tier_step=state.get('tier_consumed_step', -1),
            min_family_step=state.get('task_start_step', -1),
            current_prompt_hash=target_ph,
            current_prompt_text=target_text,
            current_prompt_len=target_len,
            min_match_user_step=min_match_step,
        )

    if needs_watermark_anchor:
        if cur_prompt_hash:
            state['watermark_prompt_hash'] = cur_prompt_hash
        if scan.readable:
            # Anchor watermark_user_step with prev_last_seen so a prior USER_INPUT scrolled off 256 KiB never resets to -1.
            state['watermark_user_step'] = max(scan.match_user_step, scan.last_user_step, prev_last_seen)
            state['tier_consumed_step'] = max(state.get('tier_consumed_step', -1), prev_last_seen, scan.max_step)
            new_user_already_flushed = (
                known_user_flushed
                or (scan.match_user_step >= 0)
                or (scan.last_user_step > prev_last_seen and prev_last_seen >= 0)
            )
            state['turn_user_step_anchored'] = bool(new_user_already_flushed)
            state['pending_tier_watermark'] = (scan.max_step >= 0 and not new_user_already_flushed)
            if scan.max_step > prev_last_seen:
                state['last_seen_step'] = scan.max_step
            if scan.families:
                state['author_families'] = sorted(set(state['author_families']) | scan.families)
            return state, tier_changed_fresh
        state['watermark_user_step'] = max(wm_user_step, prev_last_seen)
        state['turn_user_step_anchored'] = False
        state['tier_consumed_step'] = max(state.get('tier_consumed_step', -1), prev_last_seen)
        state['pending_tier_watermark'] = True
        return state, tier_changed_fresh

    if scan.readable:
        if scan.max_step > prev_last_seen:
            state['last_seen_step'] = scan.max_step
        if scan.families:
            state['author_families'] = sorted(set(state['author_families']) | scan.families)
        if not is_stale_turn_prompt and not state.get('turn_user_step_anchored'):
            if scan.match_user_step >= 0:
                anchor_step = scan.match_user_step
            elif wm_user_step >= 0 and scan.last_user_step > wm_user_step:
                anchor_step = scan.last_user_step
            else:
                anchor_step = -1
            if anchor_step >= 0:
                state['watermark_user_step'] = max(wm_user_step, anchor_step)
                state['turn_user_step_anchored'] = True
                if state.get('pending_tier_watermark'):
                    state['pending_tier_watermark'] = False
                    state['tier_consumed_step'] = max(state.get('tier_consumed_step', -1), anchor_step)
        t_tier = scan.tier
        if state.get('pending_tier_watermark'):
            tc = event.get('toolCall') or {}
            is_tier_ask_post = (
                ev_name == 'PostToolUse'
                and tc.get('name') == 'ask_question'
                and bool(_find_tier_question_indices([tc]))
            )
            if is_tier_ask_post and (scan.last_user_step < 0 or (wm_user_step < 0 and prev_last_seen < 0 and scan.last_user_step == 0)):
                state['pending_tier_watermark'] = False
            else:
                state['tier_consumed_step'] = max(state.get('tier_consumed_step', -1), scan.max_step)
                t_tier = None
        if not is_stale_turn_prompt and t_tier is not None and scan.tier_step > state.get('tier_consumed_step', -1):
            state['owner_tier'] = t_tier
            state['tier_consumed_step'] = scan.tier_step
            if cur_prompt_hash:
                state['tier_prompt_hash'] = cur_prompt_hash
            tier_changed_fresh = True
    return state, tier_changed_fresh
