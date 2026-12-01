"""Deterministic, order-independent 2-pass Codex CLI session quota parser and fail-closed stop gate."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import stat
import time

from _codex_jsonl import (
    SnapshotChanged as _SnapshotChanged,
    format_reset_ts as _format_reset_ts,
    is_expired_at_event as _is_expired_at_event,
    is_expired_reset as _is_expired_reset,
    iter_rate_limit_events as _iter_rate_limit_events,
    limit_bucket_key as _limit_bucket_key,
)


@dataclass
class _CoexGraph:
    """Immutable-graph coexistence oracle built in Pass 1 with lazy O(V+E) reverse-rollover closure."""

    resets: frozenset[tuple[str, float]]
    wmin_same: frozenset[tuple[str, int, float | None]]
    any_same: frozenset[tuple[str, float | None]]
    wmin_diff: frozenset[tuple[str, int, frozenset]]
    any_diff: frozenset[tuple[str, frozenset]]
    unk_none_wmin: frozenset[tuple[str, int]]
    direct_wmin_peers: dict[tuple[str, int, float | None], frozenset[float | None]]
    direct_any_peers: dict[tuple[str, float | None], frozenset[float | None]]
    rev_rollovers: dict[tuple[str, int, float | None], frozenset[float | None]]

    def _ancestors(self, lid: str, wmin: int, reset: float | None) -> set[float | None]:
        """O(V) transient reverse-rollover walk (zero O(V^2) persistent per-node ancestor caching)."""
        visited: set[float | None] = {reset}
        q = deque([reset])
        while q:
            cur = q.popleft()
            for prev in self.rev_rollovers.get((lid, wmin, cur), ()):
                if prev not in visited:
                    visited.add(prev)
                    q.append(prev)
        return visited

    def pair_coexisted(self, lid: str, wmin: int | None, r1: float | None, r2: float | None) -> bool:
        if r1 == r2:
            if wmin is not None and (lid, wmin, r1) in self.wmin_same:
                return True
            return (lid, r1) in self.any_same
        pair = frozenset((r1, r2))
        if wmin is not None and (lid, wmin, pair) in self.wmin_diff:
            return True
        if (lid, pair) in self.any_diff:
            return True
        if wmin is None or not self.rev_rollovers:
            return False
        if not self.wmin_same and not self.any_same and not self.direct_wmin_peers and not self.direct_any_peers:
            return False
        anc1 = self._ancestors(lid, wmin, r1)
        anc2 = self._ancestors(lid, wmin, r2)
        small, big = (anc1, anc2) if len(anc1) <= len(anc2) else (anc2, anc1)
        for cand in small:
            # Shared ancestor where two windows previously coexisted on the same reset (one rolled over).
            if cand in big and ((lid, wmin, cand) in self.wmin_same or (lid, cand) in self.any_same):
                return True
            peers = self.direct_wmin_peers.get((lid, wmin, cand))
            if peers and any(p != cand and p in big for p in peers):
                return True
            any_p = self.direct_any_peers.get((lid, cand))
            if any_p and any(p != cand and p in big for p in any_p):
                return True
        return False


@dataclass
class _SlotRec:
    used_percent: float
    wmin: int | None
    reset: float | None
    eff_ts: float | None
    origin_slot: str
    file_id: int
    expired_at_event: bool = False

    def to_win(self) -> dict:
        return {"used_percent": self.used_percent, "window_minutes": self.wmin, "resets_at": self.reset}


@dataclass
class _FileSummary:
    file_id: int
    known: dict[tuple[str, str, int], _SlotRec] = field(default_factory=dict)
    unknown: dict[tuple[str, str, float | None], _SlotRec] = field(default_factory=dict)
    rolled_over_ts: dict[tuple[str, int, float], float] = field(default_factory=dict)
    clarified_slot_ts: dict[tuple[str, str, float], float] = field(default_factory=dict)
    clarified_reset_ts: dict[tuple[str, float], float] = field(default_factory=dict)
    clarified_none_ts: dict[tuple[str, str, int], float] = field(default_factory=dict)
    clarified_both_none_ts: dict[tuple[str, str], float] = field(default_factory=dict)
    transferred_unk_slot_ts: dict[tuple[str, str, float], float] = field(default_factory=dict)


def _bump_max(store: dict, key, ts: float | None):
    if ts is None:
        return
    prev = store.get(key)
    if prev is None or ts > prev:
        store[key] = ts


def _bump_top2_by_file(store: dict, key, ts: float, file_id: int):
    """Track top-2 (ts, file_id) pairs across distinct files so a file never suppresses its own post-rollback record."""
    cur = store.get(key)
    if cur is None:
        store[key] = [(ts, file_id)]
        return
    for idx, (old_ts, old_fid) in enumerate(cur):
        if old_fid == file_id:
            if ts > old_ts:
                cur[idx] = (ts, file_id)
                cur.sort(key=lambda item: item[0], reverse=True)
            return
    cur.append((ts, file_id))
    cur.sort(key=lambda item: item[0], reverse=True)
    if len(cur) > 2:
        del cur[2:]


def _max_ts_from_other_file(store: dict, key, file_id: int) -> float | None:
    cur = store.get(key)
    if not cur:
        return None
    for ts, fid in cur:
        if fid != file_id:
            return ts
    return None


def _is_all_null_slot(slot_val: tuple[float | None, int | None, float | None]) -> bool:
    return slot_val[0] is None and slot_val[1] is None and slot_val[2] is None


def _record_coex_pair(lid, p_wmin, p_reset, s_wmin, s_reset, resets, wmin_same, any_same, wmin_diff, any_diff, unk_none_wmin):
    if p_wmin is None and p_reset is None and s_wmin is not None:
        unk_none_wmin.add((lid, s_wmin))
    elif s_wmin is None and s_reset is None and p_wmin is not None:
        unk_none_wmin.add((lid, p_wmin))
    if p_reset == s_reset:
        if p_reset is not None:
            resets.add((lid, p_reset))
        if p_wmin is not None and s_wmin is not None:
            if p_wmin == s_wmin:
                wmin_same.add((lid, p_wmin, p_reset))
        elif p_wmin is not None:
            wmin_same.add((lid, p_wmin, p_reset))
        elif s_wmin is not None:
            wmin_same.add((lid, s_wmin, p_reset))
        else:
            any_same.add((lid, p_reset))
        return
    pair = frozenset((p_reset, s_reset))
    if p_wmin is not None and s_wmin is not None:
        if p_wmin == s_wmin:
            wmin_diff.add((lid, p_wmin, pair))
    elif p_wmin is not None:
        wmin_diff.add((lid, p_wmin, pair))
    elif s_wmin is not None:
        wmin_diff.add((lid, s_wmin, pair))
    else:
        any_diff.add((lid, pair))


def _collect_coexistence_pass(
    candidates: list[Path], now_ts: float,
) -> tuple[_CoexGraph, dict[Path, tuple[int, int, int, bytes]], int]:
    """Pass 1: build the commutative coexistence graph (O(V+E) lazy closure) and hash-pin per-file prefixes."""
    resets: set[tuple[str, float]] = set()
    wmin_same: set[tuple[str, int, float | None]] = set()
    any_same: set[tuple[str, float | None]] = set()
    wmin_diff: set[tuple[str, int, frozenset]] = set()
    any_diff: set[tuple[str, frozenset]] = set()
    unk_none_wmin: set[tuple[str, int]] = set()
    rollover_edges: dict[tuple[str, int, float | None], set[float | None]] = {}
    prefixes: dict[Path, tuple[int, int, int, bytes]] = {}
    read_errors = 0

    for path in candidates:
        live_unk_none: set[tuple[str, str]] = set()
        last_slot_reset: dict[tuple[str, str, int], float | None] = {}
        held_null: dict[tuple[str, str], tuple[int, float]] = {}
        try:
            for lid, event_ts, raw_slots in _iter_rate_limit_events(path, prefix_out=prefixes):
                for slot, (used_f, norm_wmin, norm_reset) in raw_slots.items():
                    if used_f is not None and norm_wmin is None and norm_reset is None:
                        live_unk_none.add((lid, slot))
                if "primary" in raw_slots and "secondary" in raw_slots:
                    p_val, s_val = raw_slots["primary"], raw_slots["secondary"]
                    p_null, s_null = _is_all_null_slot(p_val), _is_all_null_slot(s_val)
                    p_carries_unk = (lid, "primary") in live_unk_none or (
                        (lid, "secondary") in live_unk_none and s_val[0] is not None and s_val[1:] != (None, None)
                    )
                    s_carries_unk = (lid, "secondary") in live_unk_none or (
                        (lid, "primary") in live_unk_none and p_val[0] is not None and p_val[1:] != (None, None)
                    )
                    if ((not p_null) or p_carries_unk) and ((not s_null) or s_carries_unk):
                        _record_coex_pair(
                            lid, p_val[1], p_val[2], s_val[1], s_val[2],
                            resets, wmin_same, any_same, wmin_diff, any_diff, unk_none_wmin,
                        )
                    if p_null and p_carries_unk and (lid, "primary") not in live_unk_none:
                        live_unk_none.discard((lid, "secondary"))
                        live_unk_none.add((lid, "primary"))
                    if s_null and s_carries_unk and (lid, "secondary") not in live_unk_none:
                        live_unk_none.discard((lid, "primary"))
                        live_unk_none.add((lid, "secondary"))
                for slot, (used_f, norm_wmin, norm_reset) in raw_slots.items():
                    other_slot = "secondary" if slot == "primary" else "primary"
                    if used_f is None:
                        if norm_wmin is not None and norm_reset is not None:
                            held_null[(lid, slot)] = (norm_wmin, norm_reset)
                        else:
                            held_null.pop((lid, slot), None)
                        continue
                    held_null.pop((lid, slot), None)
                    if norm_wmin is None:
                        continue
                    if other_slot not in raw_slots:
                        other_null = held_null.get((lid, other_slot))
                        if other_null is not None and other_null[0] == norm_wmin and other_null[1] != norm_reset:
                            wmin_diff.add((lid, norm_wmin, frozenset((norm_reset, other_null[1]))))
                    if not _is_expired_at_event(norm_reset, event_ts, now_ts):
                        other_is_all_null = other_slot in raw_slots and _is_all_null_slot(raw_slots[other_slot])
                        if not other_is_all_null:
                            live_unk_none.discard((lid, slot))
                        slot_key = (lid, slot, norm_wmin)
                        if slot_key in last_slot_reset:
                            prev_r = last_slot_reset[slot_key]
                            if prev_r != norm_reset:
                                rollover_edges.setdefault((lid, norm_wmin, prev_r), set()).add(norm_reset)
                        last_slot_reset[slot_key] = norm_reset
        except FileNotFoundError:
            raise _SnapshotChanged() from None
        except OSError:
            read_errors += 1
            continue

    direct_wmin_map: dict[tuple[str, int, float | None], set[float | None]] = {}
    for lid, wmin, pair in wmin_diff:
        r_a, r_b = tuple(pair)
        direct_wmin_map.setdefault((lid, wmin, r_a), set()).add(r_b)
        direct_wmin_map.setdefault((lid, wmin, r_b), set()).add(r_a)
    direct_any_map: dict[tuple[str, float | None], set[float | None]] = {}
    for lid, pair in any_diff:
        r_a, r_b = tuple(pair)
        direct_any_map.setdefault((lid, r_a), set()).add(r_b)
        direct_any_map.setdefault((lid, r_b), set()).add(r_a)
    rev_roll_map: dict[tuple[str, int, float | None], set[float | None]] = {}
    for (lid, wmin, old_r), targets in rollover_edges.items():
        d_w = direct_wmin_map.get((lid, wmin, old_r), ())
        d_a = direct_any_map.get((lid, old_r), ())
        for nr in targets:
            if nr != old_r and nr not in d_w and nr not in d_a:
                rev_roll_map.setdefault((lid, wmin, nr), set()).add(old_r)

    return _CoexGraph(
        resets=frozenset(resets),
        wmin_same=frozenset(wmin_same),
        any_same=frozenset(any_same),
        wmin_diff=frozenset(wmin_diff),
        any_diff=frozenset(any_diff),
        unk_none_wmin=frozenset(unk_none_wmin),
        direct_wmin_peers={k: frozenset(v) for k, v in direct_wmin_map.items()},
        direct_any_peers={k: frozenset(v) for k, v in direct_any_map.items()},
        rev_rollovers={k: frozenset(v) for k, v in rev_roll_map.items()},
    ), prefixes, read_errors


def _apply_null_slots(
    lid: str,
    raw_slots: dict[str, tuple[float | None, int | None, float | None]],
    known_slots: dict[tuple[str, str, int], _SlotRec],
    unk_slots: dict[tuple[str, str, float | None], _SlotRec],
    session_last: dict[tuple[str, str], tuple],
    coex: _CoexGraph,
) -> set[tuple[str, float | None]]:
    """Handle slots arriving with used_percent=None without clobbering active coexisting measurements."""
    swapped_unconfirmed_unk: set[tuple[str, float | None]] = set()
    snap_known = {
        (s, w_i): known_slots.get((lid, s, w_i))
        for _u, w_i, _r in raw_slots.values()
        if w_i is not None
        for s in ("primary", "secondary")
    }
    snap_unk = {
        (s, raw_slots[k][2]): unk_slots.get((lid, s, raw_slots[k][2]))
        for k in raw_slots
        if raw_slots[k][1] is None
        for s in ("primary", "secondary")
    }

    for slot, (used_f, norm_wmin, norm_reset) in raw_slots.items():
        if used_f is not None:
            continue
        other_slot = "secondary" if slot == "primary" else "primary"
        prev_sess = session_last.get((lid, slot))
        if prev_sess is not None and prev_sess[0][1:] != (norm_wmin, norm_reset):
            session_last.pop((lid, slot), None)

        other_raw = raw_slots.get(other_slot)
        other_displaced = other_raw is not None and other_raw[0] is not None and other_raw[1:] != (norm_wmin, norm_reset)
        if not other_displaced:
            continue
        if norm_wmin is not None:
            own_rec = snap_known.get((slot, norm_wmin))
            if own_rec is not None and own_rec.reset == norm_reset:
                continue
            old_other = snap_known.get((other_slot, norm_wmin))
            if old_other is not None and old_other.reset == norm_reset:
                known_slots[(lid, slot, norm_wmin)] = _SlotRec(
                    used_percent=old_other.used_percent, wmin=old_other.wmin, reset=old_other.reset,
                    eff_ts=old_other.eff_ts, origin_slot=old_other.origin_slot,
                    file_id=old_other.file_id, expired_at_event=old_other.expired_at_event,
                )
                other_writes_same_wmin = (
                    other_raw is not None
                    and other_raw[1] == norm_wmin
                    and (other_raw[0] is not None or other_raw[2] is not None)
                )
                if (
                    own_rec is not None
                    and own_rec.reset != norm_reset
                    and coex.pair_coexisted(lid, norm_wmin, own_rec.reset, norm_reset)
                    and not other_writes_same_wmin
                ):
                    known_slots[(lid, other_slot, norm_wmin)] = own_rec
                elif not coex.pair_coexisted(lid, norm_wmin, norm_reset, norm_reset):
                    known_slots.pop((lid, other_slot, norm_wmin), None)
        else:
            if snap_unk.get((slot, norm_reset)) is not None:
                continue
            old_other_u = snap_unk.get((other_slot, norm_reset))
            if old_other_u is not None:
                unk_slots[(lid, slot, norm_reset)] = _SlotRec(
                    used_percent=old_other_u.used_percent, wmin=None, reset=old_other_u.reset,
                    eff_ts=old_other_u.eff_ts, origin_slot=old_other_u.origin_slot,
                    file_id=old_other_u.file_id, expired_at_event=old_other_u.expired_at_event,
                )
                unk_slots.pop((lid, other_slot, norm_reset), None)
                swapped_unconfirmed_unk.add((other_slot, norm_reset))
    return swapped_unconfirmed_unk


def _apply_numeric_slots(
    lid: str,
    raw_slots: dict[str, tuple[float | None, int | None, float | None]],
    event_ts: float | None,
    now_ts: float,
    file_id: int,
    swapped_unconfirmed_unk: set[tuple[str, float | None]],
    prev_sess_snap: dict[str, tuple | None],
    known_slots: dict[tuple[str, str, int], _SlotRec],
    unk_slots: dict[tuple[str, str, float | None], _SlotRec],
    session_last: dict[tuple[str, str], tuple],
    displaced_unk_resets: set[tuple[str, str, float]],
    summary: _FileSummary,
    coex: _CoexGraph,
):
    """Apply numeric slot updates causally within one file against the frozen coexistence graph."""
    snap_known = {
        (s, w_i): known_slots.get((lid, s, w_i))
        for u_f, w_i, _r in raw_slots.values()
        if u_f is not None and w_i is not None
        for s in ("primary", "secondary")
    }
    snap_unk = {
        (s, raw_slots[k][2]): unk_slots.get((lid, s, raw_slots[k][2]))
        for k in raw_slots
        if raw_slots[k][1] is None
        for s in ("primary", "secondary")
    }
    both_known_numeric = (
        "primary" in raw_slots
        and "secondary" in raw_slots
        and raw_slots["primary"][0] is not None
        and raw_slots["primary"][1] is not None
        and not _is_expired_at_event(raw_slots["primary"][2], event_ts, now_ts)
        and raw_slots["secondary"][0] is not None
        and raw_slots["secondary"][1] is not None
        and not _is_expired_at_event(raw_slots["secondary"][2], event_ts, now_ts)
    )

    for slot, (used_f, norm_wmin, norm_reset) in raw_slots.items():
        if used_f is None:
            continue
        other_slot = "secondary" if slot == "primary" else "primary"
        other_raw = raw_slots.get(other_slot)
        coex_in_event = other_raw is not None and other_raw[1:] == (norm_wmin, norm_reset)
        coex_same = coex.pair_coexisted(lid, norm_wmin, norm_reset, norm_reset)
        if (norm_wmin is not None or norm_reset is not None) and not coex_in_event and not coex_same:
            other_prev = session_last.get((lid, other_slot))
            if other_prev is not None and other_prev[0][1:] == (norm_wmin, norm_reset):
                session_last.pop((lid, other_slot), None)

        val_sig = (used_f, norm_wmin, norm_reset)
        prev_sess = prev_sess_snap.get(slot)
        other_sess = prev_sess_snap.get(other_slot)
        if prev_sess is not None and prev_sess[0] == val_sig:
            effective_ts = prev_sess[1]
            session_last[(lid, slot)] = (val_sig, effective_ts)
        elif (
            (norm_wmin is not None or norm_reset is not None)
            and not coex_in_event
            and not coex_same
            and other_sess is not None
            and other_sess[0] == val_sig
        ):
            # Unambiguous slot swap of an unchanged measurement preserves its original observation timestamp.
            effective_ts = other_sess[1]
            session_last[(lid, slot)] = (val_sig, effective_ts)
        else:
            effective_ts = event_ts
            session_last[(lid, slot)] = (val_sig, effective_ts)

        exp_at_ev = _is_expired_at_event(norm_reset, effective_ts, now_ts)
        rec = _SlotRec(
            used_percent=used_f, wmin=norm_wmin, reset=norm_reset,
            eff_ts=effective_ts, origin_slot=slot, file_id=file_id, expired_at_event=exp_at_ev,
        )
        if norm_wmin is None:
            if norm_reset is not None:
                displaced_unk_resets.discard((lid, slot, norm_reset))
            unk_slots[(lid, slot, norm_reset)] = rec
            if (
                other_raw is not None
                and (other_raw[1] is not None or other_raw[2] != norm_reset)
                and snap_unk.get((other_slot, norm_reset)) is not None
                and not coex.pair_coexisted(lid, None, norm_reset, norm_reset)
            ):
                unk_slots.pop((lid, other_slot, norm_reset), None)
            continue

        old_same = snap_known.get((slot, norm_wmin))
        old_other = snap_known.get((other_slot, norm_wmin))
        if exp_at_ev and old_same is not None and not old_same.expired_at_event and old_same.reset != norm_reset:
            continue
        known_slots[(lid, slot, norm_wmin)] = rec

        other_writes_same_wmin = (
            other_raw is not None
            and other_raw[1] == norm_wmin
            and (other_raw[0] is not None or other_raw[2] is not None)
        )
        if (
            old_same is not None
            and old_same.reset != norm_reset
            and coex.pair_coexisted(lid, norm_wmin, old_same.reset, norm_reset)
            and not other_writes_same_wmin
        ):
            if old_other is None or old_other.reset == norm_reset:
                known_slots[(lid, other_slot, norm_wmin)] = old_same
        elif old_other is not None and old_other.reset == norm_reset and not coex_same and not other_writes_same_wmin:
            known_slots.pop((lid, other_slot, norm_wmin), None)
        elif (
            old_same is not None
            and old_same.reset is not None
            and old_same.reset != norm_reset
            and not coex.pair_coexisted(lid, norm_wmin, old_same.reset, norm_reset)
            and not exp_at_ev
        ):
            _bump_max(summary.rolled_over_ts, (lid, norm_wmin, old_same.reset), effective_ts)

        if not exp_at_ev:
            xfer_ts = event_ts if event_ts is not None else (effective_ts if effective_ts is not None else math.inf)
            partial_coex_transfer = (
                norm_reset is not None
                and other_raw is None
                and (lid, norm_reset) in coex.resets
                and old_other is not None
                and old_other.reset == norm_reset
                and (lid, slot, norm_reset) in unk_slots
            )
            if partial_coex_transfer and norm_reset is not None:
                displaced_unk = unk_slots.pop((lid, slot, norm_reset))
                unk_slots.setdefault((lid, other_slot, norm_reset), displaced_unk)
                displaced_unk_resets.add((lid, slot, norm_reset))
                _bump_max(summary.transferred_unk_slot_ts, (lid, slot, norm_reset), xfer_ts)
                continue
            if norm_reset is not None:
                # Only treat other_slot=null@norm_reset as an unconfirmed transfer when other_slot did NOT already own an unk!
                other_is_null_same_reset = (
                    other_raw is not None and other_raw[0] is None and other_raw[1] is None and other_raw[2] == norm_reset
                )
                other_already_owned_unk = snap_unk.get((other_slot, norm_reset)) is not None and (slot, norm_reset) not in swapped_unconfirmed_unk
                other_unconfirmed_reset = (
                    (slot, norm_reset) in swapped_unconfirmed_unk
                    or (other_is_null_same_reset and not other_already_owned_unk)
                )
                if other_unconfirmed_reset:
                    displaced_unk_resets.add((lid, slot, norm_reset))
                    _bump_max(summary.transferred_unk_slot_ts, (lid, slot, norm_reset), xfer_ts)
                elif (lid, slot, norm_reset) not in displaced_unk_resets:
                    _bump_max(summary.clarified_slot_ts, (lid, slot, norm_reset), effective_ts)
                    _bump_max(summary.clarified_reset_ts, (lid, norm_reset), effective_ts)
                    if (lid, norm_reset) in coex.resets:
                        unk_slots.pop((lid, slot, norm_reset), None)
                    else:
                        unk_slots.pop((lid, slot, norm_reset), None)
                        unk_slots.pop((lid, other_slot, norm_reset), None)
            other_unconfirmed_none = (
                (slot, None) in swapped_unconfirmed_unk
                or (other_raw is not None and _is_all_null_slot(other_raw) and (lid, slot, None) in unk_slots)
            )
            if not other_unconfirmed_none:
                _bump_max(summary.clarified_none_ts, (lid, slot, norm_wmin), effective_ts)
                if both_known_numeric:
                    _bump_max(summary.clarified_both_none_ts, (lid, slot), effective_ts)
                if both_known_numeric or (lid, norm_wmin) not in coex.unk_none_wmin:
                    unk_slots.pop((lid, slot, None), None)


def _scan_file_with_coex(
    path: Path, file_id: int, now_ts: float, coex: _CoexGraph, expected_prefix: tuple[int, int, int, bytes] | None = None,
) -> _FileSummary | None:
    """Pass 2: reduce one file causally over the exact Pass-1 hash-pinned prefix reading ONLY frozen coex."""
    summary = _FileSummary(file_id=file_id)
    session_last: dict[tuple[str, str], tuple] = {}
    displaced_unk_resets: set[tuple[str, str, float]] = set()
    for lid, event_ts, raw_slots in _iter_rate_limit_events(path, expected_prefix=expected_prefix):
        prev_sess_snap = {s: session_last.get((lid, s)) for s in ("primary", "secondary")}
        swapped_unk = _apply_null_slots(lid, raw_slots, summary.known, summary.unknown, session_last, coex)
        _apply_numeric_slots(
            lid, raw_slots, event_ts, now_ts, file_id, swapped_unk, prev_sess_snap,
            summary.known, summary.unknown, session_last, displaced_unk_resets, summary, coex,
        )
    if (
        summary.known or summary.unknown or summary.rolled_over_ts or summary.clarified_slot_ts
        or summary.clarified_none_ts or summary.clarified_both_none_ts or summary.transferred_unk_slot_ts
    ):
        return summary
    return None


def _collapse_records(recs: list[_SlotRec]) -> tuple[float | None, list[_SlotRec], list[_SlotRec]]:
    """Commutatively reduce records from distinct files to (max_timed_ts, newest_timed_recs, untimed_recs)."""
    max_ts: float | None = None
    timed: list[_SlotRec] = []
    untimed: list[_SlotRec] = []
    for rec in recs:
        if rec.eff_ts is None:
            untimed.append(rec)
        elif max_ts is None or rec.eff_ts > max_ts:
            max_ts = rec.eff_ts
            timed = [rec]
        elif rec.eff_ts == max_ts:
            timed.append(rec)
    return max_ts, timed, untimed


def _pick_fail_closed_win(recs: list[_SlotRec]) -> dict:
    best = max(recs, key=lambda r: (r.used_percent, "" if r.reset is None else f"{r.reset:.6f}"))
    return best.to_win()


def _project_known_limits(
    coex: _CoexGraph,
    now_ts: float,
    known_by_slot: dict,
    rolled_over_top2: dict,
) -> dict:
    """Resolve cross-file rollovers in O(N log N + |coex_edges|), drop expired windows, and project keys."""
    live_by_group: dict[tuple[str, int], dict[tuple[str, float | None], tuple[float | None, list[_SlotRec], list[_SlotRec]]]] = {}
    for (lid, slot, wmin), resets_raw in known_by_slot.items():
        collapsed = {r: _collapse_records(recs) for r, recs in resets_raw.items()}
        active_resets = [r for r in collapsed if not _is_expired_reset(r, now_ts)]
        if not active_resets:
            continue
        timed_order = sorted(
            [
                (r_ts, r)
                for r, (r_ts, r_timed, _) in collapsed.items()
                if r_ts is not None and any(not rec.expired_at_event for rec in r_timed)
            ],
            key=lambda item: item[0],
            reverse=True,
        )
        other_slot = "secondary" if slot == "primary" else "primary"
        other_slot_resets = known_by_slot.get((lid, other_slot, wmin), {})

        for reset in active_resets:
            ts, timed_recs, untimed_recs = collapsed[reset]
            kept_t = list(timed_recs)
            kept_u = list(untimed_recs)
            if ts is not None and kept_t:
                if reset is not None and not coex.pair_coexisted(lid, wmin, reset, reset):
                    if reset in other_slot_resets:
                        other_ts, _, _ = _collapse_records(other_slot_resets[reset])
                        if other_ts is not None and other_ts > ts:
                            kept_t = []
                    if kept_t:
                        kept_t = [
                            r for r in kept_t
                            if not (
                                (ro_other := _max_ts_from_other_file(rolled_over_top2, (lid, wmin, reset), r.file_id)) is not None
                                and ro_other > ts
                            )
                        ]
            if ts is not None and kept_t:
                for other_ts, other_r in timed_order:
                    if other_ts <= ts:
                        break
                    if other_r == reset or coex.pair_coexisted(lid, wmin, reset, other_r):
                        continue
                    kept_t = []
                    break
            if kept_t or kept_u:
                live_by_group.setdefault((lid, wmin), {})[(slot, reset)] = (ts if kept_t else None, kept_t, kept_u)

    active: dict[str, dict] = {}
    for (lid, wmin), slot_entries in sorted(live_by_group.items()):
        merged_entries: list[tuple[str, dict]] = []
        resets_present = sorted(
            {reset for (_, reset) in slot_entries},
            key=lambda r: (r is None, "" if r is None else f"{r:.6f}"),
        )
        for reset in resets_present:
            p_entry = slot_entries.get(("primary", reset))
            s_entry = slot_entries.get(("secondary", reset))
            coex_same = coex.pair_coexisted(lid, wmin, reset, reset)
            if p_entry is not None and s_entry is not None and reset is not None and not coex_same:
                _, m_t, m_u = _collapse_records(p_entry[1] + p_entry[2] + s_entry[1] + s_entry[2])
                merged_entries.append(("merged", _pick_fail_closed_win(m_t + m_u)))
            else:
                if p_entry is not None:
                    merged_entries.append(("primary", _pick_fail_closed_win(p_entry[1] + p_entry[2])))
                if s_entry is not None:
                    merged_entries.append(("secondary", _pick_fail_closed_win(s_entry[1] + s_entry[2])))
        merged_entries.sort(
            key=lambda item: (
                0 if item[0] == "primary" else (1 if item[0] == "merged" else 2),
                -item[1]["used_percent"],
                "" if item[1].get("resets_at") is None else f"{item[1]['resets_at']:.6f}",
            )
        )
        base = _limit_bucket_key(lid, wmin, "primary")
        active[base] = merged_entries[0][1]
        extra_idx = 2
        for slot_hint, win_obj in merged_entries[1:]:
            if slot_hint == "secondary" and f"{base}:secondary" not in active:
                active[f"{base}:secondary"] = win_obj
            else:
                active[f"{base}:{extra_idx}"] = win_obj
                extra_idx += 1
    return active


def _project_unknown_limits(
    coex: _CoexGraph,
    now_ts: float,
    unknown_recs: list[tuple[str, str, _SlotRec]],
    clarified_slot_top2: dict,
    clarified_reset_top2: dict,
    clarified_none_top2: dict,
    transferred_unk_max: dict[tuple[str, str, float], float],
    active: dict,
) -> None:
    """Retire unknown windows strictly superseded across OTHER files by strictly newer live-at-event-time known windows."""
    by_key: dict[tuple[str, str, float | None], list[_SlotRec]] = {}
    for lid, slot, urec in unknown_recs:
        if _is_expired_reset(urec.reset, now_ts):
            continue
        retired = False
        if urec.eff_ts is not None:
            if urec.reset is not None:
                if (lid, urec.reset) in coex.resets:
                    xfer_ts = transferred_unk_max.get((lid, slot, urec.reset))
                    if xfer_ts is not None and xfer_ts >= urec.eff_ts:
                        other_slot = "secondary" if slot == "primary" else "primary"
                        back_xfer = transferred_unk_max.get((lid, other_slot, urec.reset))
                        if back_xfer is not None and back_xfer >= xfer_ts:
                            own_c_ts = _max_ts_from_other_file(clarified_slot_top2, (lid, slot, urec.reset), urec.file_id)
                            other_c_ts = _max_ts_from_other_file(clarified_slot_top2, (lid, other_slot, urec.reset), urec.file_id)
                            c_ts = (
                                min(own_c_ts, other_c_ts)
                                if (own_c_ts is not None and other_c_ts is not None and own_c_ts > back_xfer and other_c_ts > back_xfer)
                                else None
                            )
                        else:
                            other_c_ts = _max_ts_from_other_file(clarified_slot_top2, (lid, other_slot, urec.reset), urec.file_id)
                            c_ts = other_c_ts if (other_c_ts is not None and other_c_ts > xfer_ts) else None
                    else:
                        c_ts = _max_ts_from_other_file(clarified_slot_top2, (lid, slot, urec.reset), urec.file_id)
                else:
                    c_ts = _max_ts_from_other_file(clarified_reset_top2, (lid, urec.reset), urec.file_id)
            else:
                c_ts = _max_ts_from_other_file(clarified_none_top2, (lid, slot), urec.file_id)
            retired = c_ts is not None and c_ts > urec.eff_ts
        if not retired:
            coex_same = coex.pair_coexisted(lid, None, urec.reset, urec.reset)
            if coex_same:
                group_slot = slot
            elif urec.reset is not None:
                # Non-coexisting unknown windows with identical resets_at across slots represent one window.
                group_slot = ""
            else:
                group_slot = urec.origin_slot
            by_key.setdefault((lid, group_slot, urec.reset), []).append(urec)

    unk_by_slot: dict[tuple[str, str], list[dict]] = {}
    for (lid, group_slot, _), recs in by_key.items():
        _, timed, untimed = _collapse_records(recs)
        winning = timed + untimed
        if winning:
            best = max(winning, key=lambda r: (r.used_percent, "" if r.reset is None else f"{r.reset:.6f}"))
            display_slot = best.origin_slot if group_slot == "" else (
                best.origin_slot if len({r.origin_slot for r in winning}) == 1 else group_slot
            )
            unk_by_slot.setdefault((lid, display_slot), []).append(best.to_win())

    for (lid, origin_slot), wins in sorted(unk_by_slot.items()):
        wins.sort(key=lambda w: (-w["used_percent"], str(w.get("resets_at"))))
        base = _limit_bucket_key(lid, None, origin_slot)
        active[base] = wins[0]
        for idx, extra in enumerate(wins[1:], start=2):
            active[f"{base}:{idx}"] = extra


def _project_active_limits(summaries: list[_FileSummary], coex: _CoexGraph, now_ts: float) -> dict:
    """Commutatively project all per-file summaries into active display buckets."""
    known_by_slot: dict[tuple[str, str, int], dict[float | None, list[_SlotRec]]] = {}
    unknown_recs: list[tuple[str, str, _SlotRec]] = []
    rolled_over_top2: dict[tuple[str, int, float], list[tuple[float, int]]] = {}
    clarified_slot_top2: dict[tuple[str, str, float], list[tuple[float, int]]] = {}
    clarified_reset_top2: dict[tuple[str, float], list[tuple[float, int]]] = {}
    clarified_none_top2: dict[tuple[str, str], list[tuple[float, int]]] = {}
    transferred_unk_max: dict[tuple[str, str, float], float] = {}

    for fsum in summaries:
        for (lid, slot, wmin), rec in fsum.known.items():
            known_by_slot.setdefault((lid, slot, wmin), {}).setdefault(rec.reset, []).append(rec)
        for (lid, slot, _), urec in fsum.unknown.items():
            unknown_recs.append((lid, slot, urec))
        for rkey, ts in fsum.rolled_over_ts.items():
            _bump_top2_by_file(rolled_over_top2, rkey, ts, fsum.file_id)
        for skey, ts in fsum.clarified_slot_ts.items():
            _bump_top2_by_file(clarified_slot_top2, skey, ts, fsum.file_id)
        for ckey, ts in fsum.clarified_reset_ts.items():
            _bump_top2_by_file(clarified_reset_top2, ckey, ts, fsum.file_id)
        for (lid, slot, wmin), ts in fsum.clarified_none_ts.items():
            if (lid, wmin) not in coex.unk_none_wmin:
                _bump_top2_by_file(clarified_none_top2, (lid, slot), ts, fsum.file_id)
        for bkey, ts in fsum.clarified_both_none_ts.items():
            _bump_top2_by_file(clarified_none_top2, bkey, ts, fsum.file_id)
        for tkey, ts in fsum.transferred_unk_slot_ts.items():
            _bump_max(transferred_unk_max, tkey, ts)

    active = _project_known_limits(coex, now_ts, known_by_slot, rolled_over_top2)
    _project_unknown_limits(
        coex, now_ts, unknown_recs, clarified_slot_top2, clarified_reset_top2, clarified_none_top2,
        transferred_unk_max, active,
    )
    return active


def _read_codex_quota_status(codex_home=None, *, now=None):
    """Return (active_limits, unknown_reason, had_read_error) from CODEX_HOME/sessions/*.jsonl."""
    base = Path(codex_home or os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()
    sessions_dir = base / "sessions"
    try:
        st_dir = sessions_dir.stat()
    except FileNotFoundError:
        return {}, f"no session logs directory at {sessions_dir}", False
    except OSError as error:
        return {}, f"cannot stat {sessions_dir} ({error})", True
    if not stat.S_ISDIR(st_dir.st_mode):
        return {}, f"no session logs directory at {sessions_dir}", False
    now_ts = time.time() if now is None else float(now)

    def _enumerate_candidates() -> tuple[list[Path], int, bool]:
        found: list[Path] = []
        errs = 0
        saw_missing = False

        def _on_walk_error(err):
            nonlocal errs, saw_missing
            if isinstance(err, FileNotFoundError):
                saw_missing = True
            else:
                errs += 1

        for dirpath, _, filenames in os.walk(sessions_dir, onerror=_on_walk_error):
            for fname in filenames:
                if not fname.endswith(".jsonl"):
                    continue
                path = Path(dirpath) / fname
                try:
                    st = path.stat()
                    if stat.S_ISREG(st.st_mode):
                        found.append(path)
                except FileNotFoundError:
                    saw_missing = True
                    continue
                except OSError:
                    errs += 1
                    continue
        return found, errs, saw_missing

    scan_errors = pass1_errors = pass2_errors = 0
    summaries: list[_FileSummary] = []
    coex: _CoexGraph | None = None
    for _attempt in range(3):
        candidates, scan_errors, saw_missing = _enumerate_candidates()
        if saw_missing:
            continue
        try:
            coex, prefixes, pass1_errors = _collect_coexistence_pass(candidates, now_ts)
        except _SnapshotChanged:
            continue
        summaries = []
        pass2_errors = 0
        snapshot_changed = False
        for file_id, path in enumerate(candidates):
            prefix = prefixes.get(path)
            if prefix is None:
                continue
            try:
                fsum = _scan_file_with_coex(path, file_id, now_ts, coex, expected_prefix=prefix)
                if fsum is not None:
                    summaries.append(fsum)
            except (_SnapshotChanged, FileNotFoundError):
                snapshot_changed = True
                break
            except OSError:
                pass2_errors += 1
                continue
        if not snapshot_changed:
            break
    else:
        return {}, f"Codex session logs changed concurrently during scan under {sessions_dir}", True

    if scan_errors > 0 or pass1_errors > 0 or pass2_errors > 0 or coex is None:
        return {}, f"failed reading Codex session logs under {sessions_dir}", True

    active = _project_active_limits(summaries, coex, now_ts)
    if not active:
        return {}, f"no active rate_limits recorded under {sessions_dir}", False
    return active, "", False


def read_codex_quota(codex_home=None, *, now=None):
    """Read the newest active (non-expired) Codex rate_limits per window key from CODEX_HOME/sessions/*.jsonl."""
    active, _, _ = _read_codex_quota_status(codex_home=codex_home, now=now)
    return active


def _threshold_for_window(win, five_hour_stop, week_stop, monthly_stop, unknown_stop):
    wmin = win.get("window_minutes")
    if type(wmin) is int and wmin > 0:
        if wmin == 300:
            return five_hour_stop
        if wmin == 10080:
            return week_stop
        if wmin > 10080:
            return monthly_stop
        return min(five_hour_stop, monthly_stop)
    return unknown_stop


def enforce_codex_quota(five_hour_stop, week_stop, monthly_stop):
    """Stop deterministically before running `codex exec` if any active window reached its stop threshold or logs errored."""
    limits, unknown_reason, had_read_error = _read_codex_quota_status()
    if had_read_error:
        raise SystemExit(
            f"Codex quota: UNKNOWN ({unknown_reason}); refusing to treat errored quota telemetry as zero."
        )
    if not limits:
        print(f"Codex quota: UNKNOWN ({unknown_reason}; Codex CLI exposes rate_limits only in session logs).", flush=True)
        return
    fallback_stop = min(five_hour_stop, week_stop, monthly_stop)
    for key, win in sorted(limits.items()):
        threshold = _threshold_for_window(win, five_hour_stop, week_stop, monthly_stop, fallback_stop)
        reset_label = _format_reset_ts(win.get("resets_at"))
        print(f"Codex {key}: used {win['used_percent']:.1f}%, resets {reset_label}", flush=True)
        if win["used_percent"] >= threshold:
            raise SystemExit(
                f"Codex {key} reached the configured stop threshold ({threshold:g}%; resets {reset_label})."
            )
