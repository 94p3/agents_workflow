"""O(1)-RAM prefix-locked JSONL streaming and value/timestamp normalization for Codex quota telemetry."""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re


class SnapshotChanged(Exception):
    """Raised when a session log was replaced or truncated between Pass 1 and Pass 2."""


class CorruptTelemetryError(OSError):
    """Raised when a newline-terminated JSONL record containing rate_limits is malformed or oversized."""


_CHUNK_BYTES = 65_536
_MAX_TELEMETRY_LINE_BYTES = 262_144
_UNESCAPED_RL_KEY_RE = re.compile(rb'(?<!\\)"rate_limits"\s*:')


def window_key_for_minutes(window_minutes, *, slot="unknown"):
    if window_minutes is None or window_minutes == 0:
        return f"limitUnknown_{slot}"
    if window_minutes == 300:
        return "limit5h"
    if window_minutes == 10080:
        return "limit7d"
    if window_minutes == 43200:
        return "limitMonthly"
    return f"limit{window_minutes}m"


def normalize_limit_id(limit_id):
    return limit_id.strip() if isinstance(limit_id, str) and limit_id.strip() else "codex"


def limit_bucket_key(limit_id, window_minutes, slot):
    lid = normalize_limit_id(limit_id)
    base = window_key_for_minutes(window_minutes, slot=slot)
    return base if lid == "codex" else f"{lid}:{base}"


def parse_json_int(raw: str):
    """Avoid ValueError on >4300-digit ints so sibling slots stay intact and huge positive ints stay fail-closed."""
    if len(raw) > 309:
        return -math.inf if raw.startswith("-") else math.inf
    return int(raw)


def valid_unix_ts(val):
    if type(val) not in (int, float):
        return None
    try:
        fval = float(val)
        if not math.isfinite(fval) or fval <= 0.0:
            return None
        datetime.fromtimestamp(fval, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return fval


def valid_used_percent(val):
    """Validate non-negative numeric usage; overflowing positive ints/floats (+inf) stay fail-closed."""
    if type(val) is int:
        if val < 0:
            return None
        try:
            return float(val)
        except OverflowError:
            return math.inf
    if type(val) is float:
        if math.isnan(val) or val < 0.0:
            return None
        return val
    return None


def normalize_reset_ts(raw_reset):
    """Normalize a representable positive Unix/ISO reset timestamp to float seconds, else None."""
    num = valid_unix_ts(raw_reset)
    if num is not None:
        return num
    if isinstance(raw_reset, str):
        s = raw_reset.strip()
        if not s:
            return None
        try:
            num = valid_unix_ts(float(s))
            if num is not None:
                return num
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return valid_unix_ts(dt.timestamp())
        except ValueError:
            return None
    return None


def is_expired_reset(resets_at, now_ts):
    return type(resets_at) in (int, float) and math.isfinite(resets_at) and resets_at <= now_ts


def is_expired_at_event(resets_at, event_ts, now_ts):
    """True if resets_at was already expired when the event occurred (or untimed & expired now)."""
    if resets_at is None:
        return False
    ref_ts = event_ts if event_ts is not None else now_ts
    return is_expired_reset(resets_at, ref_ts)


def format_reset_ts(resets_at):
    if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool) and math.isfinite(resets_at):
        try:
            return datetime.fromtimestamp(float(resets_at), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OverflowError, OSError, ValueError):
            return str(resets_at)
    return str(resets_at)


def parse_rate_limit_line(raw_line: bytes):
    """Parse one raw JSONL line into (lid, event_ts, raw_slots) or None; fail-closed on corrupt complete lines."""
    if b"rate_limits" not in raw_line:
        return None
    try:
        obj = json.loads(raw_line.decode("utf-8", errors="replace"), parse_int=parse_json_int)
    except ValueError:
        if raw_line.endswith(b"\n"):
            raise CorruptTelemetryError("Malformed newline-terminated rate_limits JSONL record") from None
        return None
    if not isinstance(obj, dict):
        return None
    payload = obj.get("payload")
    rl = (payload.get("rate_limits") if isinstance(payload, dict) else None) or obj.get("rate_limits")
    if not isinstance(rl, dict):
        return None
    raw_slots: dict[str, tuple[float | None, int | None, float | None]] = {}
    for slot in ("primary", "secondary"):
        win = rl.get(slot)
        if not isinstance(win, dict) or not win:
            continue
        wmin = win.get("window_minutes")
        norm_wmin = wmin if (type(wmin) is int and wmin > 0) else None
        norm_reset = normalize_reset_ts(win.get("resets_at"))
        used_f = valid_used_percent(win.get("used_percent"))
        raw_slots[slot] = (used_f, norm_wmin, norm_reset)
    if raw_slots:
        return normalize_limit_id(rl.get("limit_id")), normalize_reset_ts(obj.get("timestamp")), raw_slots
    return None


def _iter_bounded_raw_lines(stream, hasher, *, byte_limit: int | None = None):
    """Yield bounded raw lines in O(1) RAM; oversized non-telemetry lines are streamed without buffering."""
    buf = bytearray()
    oversized = False
    oversized_has_rl = False
    tail_overlap = b""
    rem = byte_limit

    def _finish_line(ended_with_nl: bool):
        nonlocal oversized, oversized_has_rl, tail_overlap
        if oversized:
            had_rl = oversized_has_rl
            oversized = False
            oversized_has_rl = False
            tail_overlap = b""
            buf.clear()
            if had_rl and ended_with_nl:
                raise CorruptTelemetryError("Oversized rate_limits JSONL record exceeds 256 KiB safety cap")
            return None
        if not buf:
            return None
        line = bytes(buf)
        buf.clear()
        return line

    while True:
        if rem is not None and rem <= 0:
            break
        to_read = _CHUNK_BYTES if rem is None else min(_CHUNK_BYTES, rem)
        chunk = stream.read(to_read)
        if not chunk:
            if rem is not None and rem > 0:
                raise SnapshotChanged()
            break
        hasher.update(chunk)
        if rem is not None:
            rem -= len(chunk)
        pos = 0
        clen = len(chunk)
        while pos < clen:
            nl = chunk.find(b"\n", pos)
            seg = chunk[pos : (nl + 1 if nl >= 0 else clen)]
            if not oversized:
                if len(buf) + len(seg) <= _MAX_TELEMETRY_LINE_BYTES:
                    buf.extend(seg)
                else:
                    oversized = True
                    tail_buf = bytes(buf[-32:])
                    oversized_has_rl = bool(
                        _UNESCAPED_RL_KEY_RE.search(buf)
                        or _UNESCAPED_RL_KEY_RE.search(tail_buf + seg)
                    )
                    tail_overlap = (tail_buf + seg)[-32:]
                    buf.clear()
            else:
                if not oversized_has_rl and _UNESCAPED_RL_KEY_RE.search(tail_overlap + seg):
                    oversized_has_rl = True
                tail_overlap = (tail_overlap + seg)[-32:]
            if nl >= 0:
                done = _finish_line(True)
                if done is not None:
                    yield done
                pos = nl + 1
            else:
                pos = clen
    tail = _finish_line(False)
    if tail is not None:
        yield tail


def iter_rate_limit_events(
    path: Path, *, prefix_out: dict | None = None, expected_prefix: tuple[int, int, int, bytes] | None = None,
):
    """Yield (lid, event_ts, raw_slots) in O(1) RAM over a hash-pinned (dev, ino, byte_end, blake2b) prefix."""
    with path.open("rb") as stream:
        st_open = os.fstat(stream.fileno())
        hasher = hashlib.blake2b(digest_size=16)
        if expected_prefix is not None:
            exp_dev, exp_ino, byte_end, exp_digest = expected_prefix
            if st_open.st_dev != exp_dev or st_open.st_ino != exp_ino or st_open.st_size < byte_end:
                raise SnapshotChanged()
            for raw_line in _iter_bounded_raw_lines(stream, hasher, byte_limit=byte_end):
                parsed = parse_rate_limit_line(raw_line)
                if parsed is not None:
                    yield parsed
            if hasher.digest() != exp_digest:
                raise SnapshotChanged()
            return
        byte_end = 0
        for raw_line in _iter_bounded_raw_lines(stream, hasher, byte_limit=None):
            parsed = parse_rate_limit_line(raw_line)
            if parsed is not None:
                yield parsed
        byte_end = stream.tell()
        if prefix_out is not None:
            prefix_out[path] = (st_open.st_dev, st_open.st_ino, byte_end, hasher.digest())
