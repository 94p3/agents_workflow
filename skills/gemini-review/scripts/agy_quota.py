"""Pre-exhaustion Antigravity (agy) quota reader and stop gate via documented `agy --output-format json -p /usage`."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import _review_common as common  # noqa: E402

DEFAULT_USAGE_TIMEOUT = 20.0
REQUIRED_FAMILY_WINDOWS = frozenset({"5h", "weekly"})
ALL_KNOWN_FAMILIES = ("google", "anthropic")

# Official Antigravity permission engine uses `action(target)` syntax (Deny > Ask > Allow).
DENY_NON_READONLY_ACTIONS = (
    "command(*)",
    "write_file(*)",
    "read_url(*)",
    "execute_url(*)",
    "download_url(*)",
    "mcp(*)",
    "unsandboxed(*)",
)
DENY_ALL_TOOLS_SETTINGS = json.dumps({
    "permissions": {
        "deny": ["read_file(*)", *DENY_NON_READONLY_ACTIONS],
    }
})

_HTTP_CODE_PREFIX = (
    r"\b(?:http(?:/\d+(?:\.\d+)?)?[ \t:=]+|"
    r"(?:http[ \t_-]*)?(?:status(?:[ \t_-]*code)?|error(?:[ \t_-]*code)?|code)"
    r"[\"']?[ \t]*[:= \t][ \t]*[\"']?)"
)
_NON_TRANSIENT_ERR_RE = re.compile(
    rf"(?:unauthenticated|unauthorized|invalid[\s_-]*api[\s_-]*key|not[\s_-]*logged[\s_-]*in|"
    rf"login[\s_-]*required|permission[\s_-]*denied|forbidden|unsupported[\s_-]*auth|"
    rf"{_HTTP_CODE_PREFIX}(?:401|403)\b)",
    re.IGNORECASE,
)
RATE_LIMIT_ERR_RE = re.compile(
    rf"(?:{_HTTP_CODE_PREFIX}429\b|"
    r"rate[\s_-]*limit(?:ed|ing|[\s_-]*(?:exceeded|reached|hit|error))|"
    r"quota[\s_-]*(?:reached|exceeded|exhausted)|"
    r"resource[\s_-]*exhausted|too[\s_-]+many[\s_-]+requests|exhausted\s+your\s+capacity)",
    re.IGNORECASE,
)
_NUM_TURNS_KEY_RE = re.compile(r'"num_turns"\s*:')
_JSON_ARRAY_LINE_RE = re.compile(
    r"^[ \t]*\[[ \t]*(?:"
    r"$|"
    r"[\{\[\"]|"
    r"\][ \t]*$|"
    r"(?:true|false|null)(?:$|[ \t,\]])|"
    r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?(?:$|[ \t]*,|[ \t]*\][ \t]*$)"
    r")"
)


def _is_non_transient_error(text: str) -> bool:
    return bool(_NON_TRANSIENT_ERR_RE.search(text) or RATE_LIMIT_ERR_RE.search(text))


class _TransientUsageError(RuntimeError):
    """Transient /usage RPC/timeout/process error eligible for a single retry."""


def agy_binary() -> str:
    return common.find_binary("AGY_BIN", [str(Path.home() / ".gemini/bin/agy")], "agy")


def parse_iso_epoch(raw_ts: object) -> float | None:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return float(dt.timestamp())


def _bucket_family(group_name: str, bucket_id: str) -> str:
    bid = bucket_id.strip().lower()
    gname = group_name.strip().lower()

    id_fam: str | None = None
    if bid.startswith("gemini-"):
        id_fam = "google"
    elif bid.startswith(("3p-", "claude-", "anthropic-")):
        id_fam = "anthropic"

    has_gemini = "gemini" in gname
    has_3p = any(tok in gname for tok in ("claude", "third-party", "anthropic"))
    group_fam: str | None = None
    if has_gemini and not has_3p:
        group_fam = "google"
    elif has_3p and not has_gemini:
        group_fam = "anthropic"

    if id_fam is not None and group_fam is not None and id_fam != group_fam:
        raise ValueError(
            f"Antigravity /usage bucket '{bucket_id}' ({id_fam}) contradicts group '{group_name}' ({group_fam})"
        )
    return id_fam or group_fam or "unknown"


def _expected_window_from_id(bucket_id: str) -> str | None:
    bid = bucket_id.strip().lower()
    if bid.endswith("-5h"):
        return "5h"
    if bid.endswith("-weekly") or bid.endswith("-7d"):
        return "weekly"
    if bid.endswith("-monthly") or bid.endswith("-30d"):
        return "monthly"
    return None


def _normalize_window(raw_window: object) -> str:
    win = str(raw_window or "").strip().lower()
    if win in ("weekly", "week", "7d"):
        return "weekly"
    if win in ("monthly", "month", "30d"):
        return "monthly"
    return win


def _to_decimal_fraction(raw: object, bucket_id: str) -> Decimal:
    if isinstance(raw, bool):
        raise ValueError(f"Unreadable remaining_fraction for bucket '{bucket_id}'")
    if isinstance(raw, Decimal):
        frac = raw
    elif isinstance(raw, int):
        frac = Decimal(raw)
    elif isinstance(raw, float):
        if not math.isfinite(raw):
            raise ValueError(f"Unreadable remaining_fraction for bucket '{bucket_id}'")
        try:
            frac = Decimal(str(raw))
        except InvalidOperation as error:
            raise ValueError(f"Invalid decimal remaining_fraction for bucket '{bucket_id}': {error}") from None
    else:
        raise ValueError(f"Unreadable remaining_fraction for bucket '{bucket_id}'")
    if not frac.is_finite() or frac < Decimal("0") or frac > Decimal("1"):
        raise ValueError(f"Out-of-range remaining_fraction ({frac}) for bucket '{bucket_id}'")
    return frac


def _required_prec(*values: Decimal) -> int:
    total = 16
    for val in values:
        tup = val.as_tuple()
        exp = abs(tup.exponent) if isinstance(tup.exponent, int) else 0
        total += len(tup.digits) + exp
    return max(64, total)


def _exact_used_percent(frac: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _required_prec(frac)
        return (Decimal("1") - frac) * Decimal("100")


def _exceeds_stop(frac: Decimal, limit: Decimal) -> bool:
    """Exact arbitrary-precision comparison: (1 - frac) * 100 >= limit without 28-digit Decimal subtraction rounding."""
    with localcontext() as ctx:
        ctx.prec = _required_prec(frac, limit)
        return frac <= Decimal("1") - (limit / Decimal("100"))


def parse_usage_payload(payload: object) -> dict[str, list[dict]]:
    """Validate `agy --output-format json -p /usage` envelope and group buckets by provider family."""
    if not isinstance(payload, dict):
        raise ValueError("Antigravity /usage response must be a JSON object")
    has_num_turns = "num_turns" in payload
    num_turns = payload.get("num_turns")
    if payload.get("status") != "SUCCESS":
        err_parts = [p for p in (str(payload.get("error") or "").strip(), str(payload.get("message") or "").strip()) if p]
        for code_key in ("statusCode", "status_code", "code"):
            if payload.get(code_key) is not None:
                err_parts.append(f"{code_key}={payload[code_key]}")
        err = " | ".join(dict.fromkeys(err_parts)) or str(payload.get("status") or "unknown error")
        payload_blob = json.dumps(payload, ensure_ascii=False, default=str)
        zero_or_absent_turns = (not has_num_turns) or (type(num_turns) is int and num_turns == 0)
        if zero_or_absent_turns and not _is_non_transient_error(err) and not _is_non_transient_error(payload_blob):
            raise _TransientUsageError(f"Antigravity /usage failed transiently: {err}")
        raise ValueError(f"Antigravity /usage failed: {err}")
    if type(num_turns) is not int or num_turns != 0:
        raise ValueError(f"Antigravity /usage unexpectedly ran model turns (num_turns={num_turns!r})")
    cmd_obj = payload.get("command")
    if not isinstance(cmd_obj, dict) or cmd_obj.get("name") != "usage":
        raise ValueError("Antigravity /usage response missing command.name == 'usage'")
    data = cmd_obj.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list) or not groups:
        raise ValueError("Antigravity /usage response contained no quota groups")

    by_family: dict[str, list[dict]] = {}
    seen_bucket_ids: set[str] = set()
    for group in groups:
        if not isinstance(group, dict):
            raise ValueError("Antigravity /usage group entry is not an object")
        gname = str(group.get("name") or "")
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            raise ValueError(f"Antigravity /usage group '{gname}' missing buckets list")
        for bucket in buckets:
            if not isinstance(bucket, dict):
                raise ValueError(f"Antigravity /usage bucket in '{gname}' is not an object")
            bid = str(bucket.get("id") or "").strip()
            if not bid:
                raise ValueError(f"Antigravity /usage bucket in '{gname}' missing id")
            bid_key = bid.lower()
            if bid_key in seen_bucket_ids:
                raise ValueError(f"Antigravity /usage payload contains duplicate bucket id '{bid}'")
            seen_bucket_ids.add(bid_key)
            win = _normalize_window(bucket.get("window"))
            expected_win = _expected_window_from_id(bid)
            if expected_win is not None and win != expected_win:
                raise ValueError(
                    f"Antigravity /usage bucket '{bid}' reports contradictory window {win!r} (expected {expected_win!r})"
                )
            frac = _to_decimal_fraction(bucket.get("remaining_fraction"), bid)
            used_pct = _exact_used_percent(frac)
            raw_reset = bucket.get("reset_time")
            reset_epoch = parse_iso_epoch(raw_reset)
            if reset_epoch is None:
                raise ValueError(f"Antigravity /usage bucket '{bid}' missing or unreadable reset_time: {raw_reset!r}")
            fam = _bucket_family(gname, bid)
            by_family.setdefault(fam, []).append({
                "id": bid,
                "group": gname,
                "window": win,
                "remaining_fraction": frac,
                "used_percent": used_pct,
                "reset_time": str(raw_reset).strip(),
                "reset_epoch": reset_epoch,
            })
    return by_family


def _scan_err_stream(err_stream: Any, max_tail_bytes: int = 2048) -> tuple[str, str]:
    """Stream-scan full stderr in O(1) memory for non-transient errors; return (tail_snippet, first_non_transient_hit)."""
    try:
        err_stream.flush()
        buf = err_stream.buffer
        buf.seek(0)
        tail_buf = b""
        prev_tail = b""
        hit = ""
        while True:
            chunk = buf.read(4096)
            if not chunk:
                break
            if not hit:
                window = (prev_tail + chunk).decode("utf-8", errors="replace")
                if _is_non_transient_error(window):
                    for line in window.splitlines():
                        stripped = line.strip()
                        if stripped and _is_non_transient_error(stripped):
                            hit = stripped[:300]
                            break
                    if not hit:
                        hit = window.strip()[:300]
                prev_tail = chunk[-128:]
            tail_buf = (tail_buf + chunk)[-max_tail_bytes:]
        return tail_buf.decode("utf-8", errors="replace").strip(), hit
    except OSError as error:
        raise ValueError(f"Antigravity /usage stderr read failed: {error}") from None


def _inspect_stdout_failure(raw_stdout: object, context_desc: str) -> str:
    """Validate partial/error stdout for model turns or truncated JSON (raising ValueError) and extract error+message."""
    if isinstance(raw_stdout, bytes):
        stdout_text = raw_stdout.decode("utf-8", errors="replace")
    elif isinstance(raw_stdout, str):
        stdout_text = raw_stdout
    else:
        return ""
    stripped = stdout_text.strip()
    if not stripped:
        return ""
    try:
        err_payload = json.loads(stripped)
    except ValueError:
        looks_like_json = (
            bool(_NUM_TURNS_KEY_RE.search(stripped))
            or any(line.lstrip().startswith("{") or bool(_JSON_ARRAY_LINE_RE.match(line)) for line in stripped.splitlines())
        )
        if looks_like_json:
            raise ValueError(
                f"Antigravity /usage returned truncated/malformed JSON ({context_desc}): {stripped[:300]}"
            ) from None
        return ""
    if not isinstance(err_payload, dict):
        raise ValueError(
            f"Antigravity /usage returned unexpected non-object JSON ({context_desc}): {stripped[:300]}"
        )
    if "num_turns" in err_payload:
        nt = err_payload["num_turns"]
        if not (type(nt) is int and nt == 0):
            raise ValueError(f"Antigravity /usage unexpectedly ran model turns ({context_desc}, num_turns={nt!r})")
    parts = [str(err_payload[k]).strip() for k in ("error", "message") if err_payload.get(k)]
    return "; ".join(dict.fromkeys(parts))


def _run_usage_once(binary: str, *, timeout: float) -> dict[str, list[dict]]:
    timeout_s = max(1, int(math.ceil(timeout)))
    cmd = [
        binary,
        "--sandbox",
        "--settings",
        DENY_ALL_TOOLS_SETTINGS,
        "--output-format",
        "json",
        "--print-timeout",
        f"{timeout_s}s",
        "-p",
        "/usage",
    ]
    with tempfile.TemporaryDirectory(prefix="agy-quota-cwd-") as tmp_dir:
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as err_stream:
            try:
                rc, stdout = common.run_isolated(cmd, "", Path(tmp_dir), err_stream, timeout + 5.0)
            except subprocess.TimeoutExpired as exc:
                err_tail, non_transient_err = _scan_err_stream(err_stream)
                raw_out = exc.output
                out_text = raw_out.decode("utf-8", errors="replace") if isinstance(raw_out, bytes) else (raw_out if isinstance(raw_out, str) else "")
                if out_text.strip():
                    parsed_err = _inspect_stdout_failure(out_text, f"timeout after {timeout_s}s")
                    detail = "\n".join(dict.fromkeys(p for p in (parsed_err, non_transient_err, err_tail, out_text.strip()[:512]) if p))
                    raise ValueError(f"Antigravity /usage timed out with partial output ({timeout_s}s): {detail}") from None
                if non_transient_err:
                    raise ValueError(f"Antigravity /usage timed out with non-transient error ({timeout_s}s): {non_transient_err}") from None
                raise _TransientUsageError(f"Antigravity /usage timed out after {timeout_s}s") from None
            err_tail, non_transient_err = _scan_err_stream(err_stream)
            if rc != 0:
                parsed_err = _inspect_stdout_failure(stdout, f"exit {rc}")
                full_out = (stdout or "").strip()
                out_head = full_out[:512]
                detail_parts = [p for p in (parsed_err, non_transient_err, err_tail, out_head) if p]
                detail = "\n".join(dict.fromkeys(detail_parts)) or f"exit {rc}"
                if non_transient_err or _is_non_transient_error(detail) or _is_non_transient_error(full_out):
                    if not non_transient_err and not _is_non_transient_error(detail):
                        for line in full_out.splitlines():
                            sline = line.strip()
                            if sline and _is_non_transient_error(sline):
                                detail = f"{detail}\n{sline[:300]}"
                                break
                    raise ValueError(f"Antigravity /usage failed ({rc}): {detail}")
                raise _TransientUsageError(f"Antigravity /usage exited {rc}: {detail}")
            if non_transient_err:
                raise ValueError(f"Antigravity /usage reported non-transient error on stderr: {non_transient_err}")
    if not isinstance(stdout, str) or not stdout.strip():
        raise _TransientUsageError("Antigravity /usage returned empty stdout")
    try:
        envelope = json.loads(stdout, parse_float=Decimal)
    except ValueError as error:
        raise ValueError(f"Antigravity /usage returned invalid JSON: {error}") from None
    return parse_usage_payload(envelope)


def read_agy_quota(
    binary: str | None = None,
    *,
    timeout: float = DEFAULT_USAGE_TIMEOUT,
    max_attempts: int = 2,
) -> dict[str, list[dict]]:
    """Query Antigravity quota via `agy --output-format json -p /usage` with bounded retries on transient failures only."""
    resolved = binary or agy_binary()
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            return _run_usage_once(resolved, timeout=timeout)
        except _TransientUsageError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(0.2)
    raise _TransientUsageError("Antigravity /usage failed")


def _threshold_for_window(
    window: str,
    five_hour_stop: Decimal,
    week_stop: Decimal,
    monthly_stop: Decimal,
) -> Decimal:
    if window == "5h":
        return five_hour_stop
    if window == "weekly":
        return week_stop
    if window == "monthly":
        return monthly_stop
    return min(five_hour_stop, week_stop, monthly_stop)


def _evaluate_family_buckets(
    family: str,
    buckets: list[dict] | None,
    now_epoch: float,
    thresholds: tuple[Decimal, Decimal, Decimal] | None = None,
) -> tuple[bool, str | None]:
    """Validate completeness/freshness across ALL family buckets and (when thresholds given) enforce stop limits."""
    if not buckets:
        return False, f"Antigravity (/usage) quota unknown: no quota buckets reported for family '{family}'; refusing fail-closed."
    seen_windows = {b["window"] for b in buckets}
    missing = sorted(REQUIRED_FAMILY_WINDOWS - seen_windows)
    if missing:
        return False, (
            f"Antigravity (/usage) quota incomplete for family '{family}': missing required window(s) "
            f"{', '.join(missing)}; refusing fail-closed."
        )
    fresh_windows: set[str] = set()
    stale_ids: set[str] = set()
    for bucket in buckets:
        bid = str(bucket.get("id") or "<unknown>")
        reset_epoch = bucket.get("reset_epoch")
        frac: Decimal = bucket["remaining_fraction"]
        # Live Antigravity `/usage` emits 1970-01-01T00:00:00Z (epoch 0) with remaining_fraction == 1 for unused/reset rolling windows.
        is_idle_full_sentinel = (reset_epoch == 0.0 and frac == Decimal("1"))
        if not is_idle_full_sentinel and (reset_epoch is None or reset_epoch <= now_epoch):
            stale_ids.add(bid)
            continue
        fresh_windows.add(bucket["window"])
        if thresholds is None:
            continue
        d_5h, d_week, d_month = thresholds
        limit = _threshold_for_window(bucket["window"], d_5h, d_week, d_month)
        used_pct: Decimal = bucket["used_percent"]
        if _exceeds_stop(frac, limit):
            rem_pct = frac * Decimal("100")
            reset_note = f", resets {bucket['reset_time']}" if bucket.get("reset_time") else ""
            return False, (
                f"Antigravity quota stop ({family}/{bid}, window={bucket['window'] or 'unknown'}): "
                f"used {used_pct:.1f}% ({rem_pct:.1f}% remaining) >= stop {limit:.1f}%{reset_note}. "
                "Pause task until reset (harness.py wait)."
            )
    if stale_ids:
        return True, (
            f"Antigravity (/usage) returned stale/expired quota bucket(s) for '{family}': "
            f"{', '.join(sorted(stale_ids))}; refusing fail-closed."
        )
    missing_fresh = sorted(REQUIRED_FAMILY_WINDOWS - fresh_windows)
    if missing_fresh:
        return False, (
            f"Antigravity (/usage) quota incomplete for family '{family}': missing fresh required window(s) "
            f"{', '.join(missing_fresh)}; refusing fail-closed."
        )
    return False, None


def enforce_agy_quota(
    binary: str,
    family: str,
    five_hour_stop: float,
    week_stop: float,
    monthly_stop: float,
    *,
    now: float | None = None,
    timeout: float = DEFAULT_USAGE_TIMEOUT,
) -> dict[str, list[dict]]:
    """Fail-closed pre-exhaustion quota gate for Antigravity (`google`/`anthropic`) with a shared 2-attempt budget."""
    if family not in ALL_KNOWN_FAMILIES:
        raise SystemExit(f"Antigravity quota check unsupported for unknown provider family '{family}'; refusing fail-closed.")
    thresholds = (Decimal(str(five_hour_stop)), Decimal(str(week_stop)), Decimal(str(monthly_stop)))

    for attempt in range(2):
        try:
            by_family = read_agy_quota(binary, timeout=timeout, max_attempts=1)
        except _TransientUsageError as error:
            if attempt == 0:
                time.sleep(0.2)
                continue
            raise SystemExit(
                f"Antigravity (/usage) quota unavailable ({type(error).__name__}: {error}); "
                "refusing to run review because missing/errored quota is never treated as zero."
            ) from None
        except Exception as error:
            raise SystemExit(
                f"Antigravity (/usage) quota unavailable ({type(error).__name__}: {error}); "
                "refusing to run review because missing/errored quota is never treated as zero."
            ) from None
        now_epoch = time.time() if now is None else float(now)
        needs_retry, message = _evaluate_family_buckets(family, by_family.get(family), now_epoch, thresholds)
        if message is None:
            return by_family
        if needs_retry and attempt == 0:
            time.sleep(0.2)
            continue
        raise SystemExit(message)
    raise SystemExit(f"Antigravity (/usage) quota unavailable for '{family}'; refusing fail-closed.")


def read_validated_agy_quota(
    binary: str | None = None,
    *,
    families: tuple[str, ...] = ALL_KNOWN_FAMILIES,
    now: float | None = None,
    timeout: float = DEFAULT_USAGE_TIMEOUT,
) -> dict[str, list[dict]]:
    """Query and validate completeness/freshness for standalone CLI inspection under a shared 2-attempt budget."""
    for attempt in range(2):
        try:
            by_family = read_agy_quota(binary, timeout=timeout, max_attempts=1)
        except _TransientUsageError:
            if attempt == 0:
                time.sleep(0.2)
                continue
            raise
        now_epoch = time.time() if now is None else float(now)
        retry_needed = False
        first_err: str | None = None
        for fam in families:
            fam_retry, msg = _evaluate_family_buckets(fam, by_family.get(fam), now_epoch, None)
            if msg is not None:
                if first_err is None:
                    first_err = msg
                if fam_retry:
                    retry_needed = True
                else:
                    raise SystemExit(msg)
        if first_err is None:
            return by_family
        if retry_needed and attempt == 0:
            time.sleep(0.2)
            continue
        raise SystemExit(first_err)
    raise SystemExit("Antigravity (/usage) quota validation failed; refusing fail-closed.")


def _serialize_summary(by_family: dict[str, list[dict]]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for fam, items in by_family.items():
        out[fam] = [
            {
                "id": b["id"],
                "window": b["window"],
                "used_percent": float(b["used_percent"].quantize(Decimal("0.01"))),
                "remaining_percent": float((b["remaining_fraction"] * Decimal("100")).quantize(Decimal("0.01"))),
                "reset_time": b["reset_time"],
            }
            for b in items
        ]
    return out


def main() -> int:
    try:
        summary = _serialize_summary(read_validated_agy_quota())
    except SystemExit:
        raise
    except Exception as error:
        raise SystemExit(f"Antigravity quota check failed ({type(error).__name__}): {error}") from None
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
