"""High-confidence secret token, redaction, and Trojan-Source/invisible Unicode scanners for static_check.py."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
from typing import Any, IO

# Symmetric token-character boundaries prevent trailing '-' false negatives and prefix-slicing false positives.
_LEFT = r"(?<![0-9A-Za-z_-])"
_RIGHT = r"(?![0-9A-Za-z_-])"

SECRET_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("anthropic-api-key", re.compile(rf"{_LEFT}sk-ant-api[0-9A-Za-z_-]{{20,}}{_RIGHT}")),
    ("openai-project-key", re.compile(rf"{_LEFT}sk-proj-[0-9A-Za-z_-]{{20,}}{_RIGHT}")),
    ("github-classic-token", re.compile(rf"{_LEFT}gh[pousr]_[A-Za-z0-9]{{36}}{_RIGHT}")),
    ("github-fine-grained-pat", re.compile(rf"{_LEFT}github_pat_[A-Za-z0-9]{{22}}_[A-Za-z0-9]{{59}}{_RIGHT}")),
    ("aws-access-key-id", re.compile(rf"{_LEFT}(?:AKIA|ASIA)[0-9A-Z]{{16}}{_RIGHT}")),
    ("google-api-key", re.compile(rf"{_LEFT}AIza[0-9A-Za-z_-]{{35}}{_RIGHT}")),
    ("slack-token", re.compile(rf"{_LEFT}xox[bp]-[0-9]{{10,}}-[0-9A-Za-z_-]{{10,}}{_RIGHT}")),
)

_PEM_BEGIN = r"-----BEGIN (?:(?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----"
_PEM_BLOCK_RE = re.compile(rf"{_PEM_BEGIN}.*?-----END [^\r\n-]+-----", re.DOTALL)
_PEM_TRUNCATED_RE = re.compile(rf"{_PEM_BEGIN}.*", re.DOTALL)
_PLACEHOLDER_MARKERS = ("EXAMPLE", "PLACEHOLDER", "DUMMY", "YOUR_", "FAKE_")

# git diff --check header lines that are immediately followed by an echoed `+<source line>`.
_GIT_DIFF_CHECK_HEADER_RE = re.compile(r"^.+:\d+: (.+)$")
_GIT_DIFF_CHECK_NO_ECHO_SUFFIXES = ("leftover conflict marker", "new blank line at EOF.")

# Invisible smuggling codepoints; intentionally excludes U+FE00..FE0F (emoji VS) and U+200D (ZWJ).
_INVISIBLE_CODEPOINTS = frozenset({
    0x115F,  # Hangul Choseong Filler
    0x1160,  # Hangul Jungseong Filler
    0x180E,  # Mongolian Vowel Separator
    0x200B,  # Zero Width Space
    0x2060,  # Word Joiner
    0x2061,  # Function Application
    0x2062,  # Invisible Times
    0x2063,  # Invisible Separator
    0x2064,  # Invisible Plus
    0x3164,  # Hangul Filler
})

_TOKEN_BYTES = frozenset(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_-")
_DEFAULT_CHUNK_SIZE = 65536
_STREAM_OVERLAP = 256
_DEFAULT_MAX_FINDINGS = 100


def _is_placeholder_token(token: str) -> bool:
    upper = token.upper()
    return any(marker in upper for marker in _PLACEHOLDER_MARKERS)


def _classify_dangerous_codepoint(cp: int, *, line_no: int, col_no: int) -> str | None:
    if 0x202A <= cp <= 0x202E or 0x2066 <= cp <= 0x2069 or cp == 0x061C:
        return "bidi-control"
    if 0xE0000 <= cp <= 0xE007F:
        return "unicode-tag"
    if cp in _INVISIBLE_CODEPOINTS:
        return "invisible-unicode"
    if cp == 0xFEFF and (line_no > 1 or col_no > 1):
        return "mid-file-bom"
    return None


def _append_finding(findings: list[str], rel: str, msg: str, max_findings: int, truncated: list[bool]) -> None:
    if len(findings) < max_findings:
        findings.append(msg)
    elif not truncated[0]:
        truncated[0] = True
        findings.append(f"{rel}: additional hygiene findings truncated (>{max_findings})")


def _scan_text_segment(
    text: str,
    line_no: int,
    rel: str,
    seen: set[tuple[int, str]],
    findings: list[str],
    *,
    col_offset: int,
    max_findings: int,
    truncated: list[bool],
    mid_token_prefix: bool = False,
) -> None:
    # Prepending a synthetic token byte prevents false _LEFT hits when continuing inside an unbroken >4 KiB token run.
    token_text = ("a" + text) if mid_token_prefix else text
    for rule_name, pattern in SECRET_TOKEN_PATTERNS:
        for match in pattern.finditer(token_text):
            if _is_placeholder_token(match.group(0)):
                continue
            key = (line_no, rule_name)
            if key not in seen:
                seen.add(key)
                _append_finding(findings, rel, f"{rel}:{line_no}: {rule_name} detected", max_findings, truncated)
            break
    if text.isascii():
        return
    for col_no, ch in enumerate(text, start=1):
        cp = ord(ch)
        if cp < 0x80:
            continue
        uni_rule = _classify_dangerous_codepoint(cp, line_no=line_no, col_no=col_offset + col_no)
        if uni_rule is not None:
            key = (line_no, uni_rule)
            if key not in seen:
                seen.add(key)
                _append_finding(
                    findings, rel, f"{rel}:{line_no}: {uni_rule} (U+{cp:04X}) detected", max_findings, truncated,
                )


def _align_utf8_end(data: bytes, idx: int) -> int:
    """Back up idx by at most 3 bytes so data[:idx] does not split a multi-byte UTF-8 sequence."""
    limit = max(0, idx - 3)
    pos = idx - 1
    while pos >= limit:
        b = data[pos]
        if (b & 0x80) == 0:
            return idx
        if (b & 0xC0) != 0x80:
            if (b & 0xE0) == 0xC0:
                seq_len = 2
            elif (b & 0xF0) == 0xE0:
                seq_len = 3
            elif (b & 0xF8) == 0xF0:
                seq_len = 4
            else:
                return idx
            return pos if pos + seq_len > idx else idx
        pos -= 1
    return idx


def _choose_long_line_split(rem: bytes, chunk_size: int) -> tuple[int, int, bool]:
    """Return (scan_end, next_start, next_mid_token) for flushing an oversized single line in O(1) memory."""
    cut = len(rem) - _STREAM_OVERLAP
    min_cut = max(1, chunk_size // 2, cut - 4096)
    probe = cut
    while probe > min_cut:
        if rem[probe - 1] not in _TOKEN_BYTES:
            cut = probe
            break
        probe -= 1
    cut = _align_utf8_end(rem, cut)
    if cut <= 0:
        cut = len(rem) - _STREAM_OVERLAP
    keep_from = max(0, cut - _STREAM_OVERLAP)
    while keep_from < cut and (rem[keep_from] & 0xC0) == 0x80:
        keep_from += 1
    next_mid_token = keep_from > 0 and rem[keep_from - 1] in _TOKEN_BYTES
    return cut, keep_from, next_mid_token


def scan_hygiene_stream(
    stream: IO[bytes],
    rel: str,
    conflict_re: re.Pattern[bytes],
    secret_key_re: re.Pattern[bytes],
    *,
    chunk_size: int = _DEFAULT_CHUNK_SIZE,
    max_findings: int = _DEFAULT_MAX_FINDINGS,
) -> tuple[bool, list[str]]:
    """Stream-scan any binary file/pipe in O(1) bounded memory (handles >8 MiB single lines); return (is_text, findings)."""
    findings: list[str] = []
    seen: set[tuple[int, str]] = set()
    truncated = [False]
    found_conflict = False
    found_privkey = False
    pending = b""
    line_no = 1
    at_line_start = True
    col_offset = 0
    mid_token_prefix = False

    def _process_segment(raw_seg: bytes, *, line_start: bool, line_end: bool, cur_mid_token: bool) -> int:
        nonlocal found_conflict, found_privkey
        if line_end:
            raw_seg = raw_seg.rstrip(b"\r")
        if line_start and not found_conflict:
            # For oversized lines (not line_end), only prefix conflict markers can match; `=======$` requires full line.
            if (line_end and conflict_re.search(raw_seg)) or (
                not line_end and (raw_seg.startswith(b"<<<<<<< ") or raw_seg.startswith(b">>>>>>> "))
            ):
                found_conflict = True
                _append_finding(findings, rel, f"{rel}: unresolved merge conflict marker", max_findings, truncated)
        if not found_privkey and secret_key_re.search(raw_seg):
            found_privkey = True
            _append_finding(findings, rel, f"{rel}: private key material detected", max_findings, truncated)
        decoded = raw_seg.decode("utf-8", errors="replace")
        if not truncated[0]:
            _scan_text_segment(
                decoded, line_no, rel, seen, findings,
                col_offset=col_offset, max_findings=max_findings, truncated=truncated,
                mid_token_prefix=cur_mid_token,
            )
        return len(decoded)

    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        if b"\0" in chunk:
            return False, []
        buf = pending + chunk
        pos = 0
        while True:
            nl = buf.find(b"\n", pos)
            if nl == -1:
                break
            _process_segment(buf[pos:nl], line_start=at_line_start, line_end=True, cur_mid_token=mid_token_prefix)
            line_no += 1
            at_line_start = True
            col_offset = 0
            mid_token_prefix = False
            pos = nl + 1
        rem = buf[pos:]
        if len(rem) > chunk_size + _STREAM_OVERLAP:
            scan_end, keep_from, next_mid_token = _choose_long_line_split(rem, chunk_size)
            _process_segment(rem[:scan_end], line_start=at_line_start, line_end=False, cur_mid_token=mid_token_prefix)
            col_offset += len(rem[:keep_from].decode("utf-8", errors="replace"))
            at_line_start = False
            mid_token_prefix = next_mid_token
            pending = rem[keep_from:]
        else:
            pending = rem

    if pending:
        _process_segment(pending, line_start=at_line_start, line_end=True, cur_mid_token=mid_token_prefix)
    return True, findings


def scan_hygiene_file(
    path: Path,
    rel: str,
    conflict_re: re.Pattern[bytes],
    secret_key_re: re.Pattern[bytes],
) -> tuple[bool, list[str]]:
    """Stream-scan a worktree file in bounded memory; return (is_text, findings)."""
    with path.open("rb") as stream:
        return scan_hygiene_stream(stream, rel, conflict_re, secret_key_re)


class DuplicateYAMLKeyError(Exception):
    """Raised when a YAML mapping contains duplicate keys (distinct from generic ValueError)."""


def parse_yaml_strict_safe(yaml_mod: Any, text: str, *, multi_doc: bool = False) -> tuple[list[Any] | None, str | None]:
    """Parse YAML strictly (rejecting duplicate keys, handling cyclic anchors) without leaking untrusted values in errors."""
    loader = yaml_mod.SafeLoader("")

    def _validate_unique_nodes(node: Any, visited: set[int]) -> None:
        if node is None:
            return
        nid = id(node)
        if nid in visited:
            return
        visited.add(nid)
        if isinstance(node, yaml_mod.MappingNode):
            seen_keys: set[object] = set()
            for key_node, val_node in node.value:
                _validate_unique_nodes(key_node, visited)
                if key_node.tag == "tag:yaml.org,2002:merge":
                    key: object = ("__yaml_merge__", "<<")
                else:
                    key = loader.construct_object(key_node, deep=True)
                    try:
                        hash(key)
                    except TypeError:
                        key = repr(key)
                if key in seen_keys:
                    raise DuplicateYAMLKeyError(f"duplicate YAML key at line {key_node.start_mark.line + 1}")
                seen_keys.add(key)
                _validate_unique_nodes(val_node, visited)
        elif isinstance(node, yaml_mod.SequenceNode):
            for item in node.value:
                _validate_unique_nodes(item, visited)

    try:
        if multi_doc:
            for doc_node in yaml_mod.compose_all(text, Loader=yaml_mod.SafeLoader):
                _validate_unique_nodes(doc_node, set())
            return list(yaml_mod.safe_load_all(text)), None
        doc_node = yaml_mod.compose(text, Loader=yaml_mod.SafeLoader)
        _validate_unique_nodes(doc_node, set())
        return [yaml_mod.safe_load(text)], None
    except DuplicateYAMLKeyError as error:
        return None, str(error)
    except yaml_mod.MarkedYAMLError as error:
        mark = error.problem_mark
        loc = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        return None, f"YAML syntax error{loc}"
    except Exception:
        return None, "YAML parse error"


def _stream_git_blob(
    toplevel: Path,
    dst_oid: str,
    label: str,
    findings: list[str],
    *,
    conflict_re: re.Pattern[bytes],
    secret_key_re: re.Pattern[bytes],
    clean_env: dict[str, str],
    timeout_s: float = 15.0,
) -> None:
    """Stream one Git blob via `git cat-file blob` under a unified deadline across read + drain + wait; require exit 0."""
    try:
        with tempfile.TemporaryFile(mode="w+b") as err_stream:
            proc = subprocess.Popen(
                ["/usr/bin/git", "-C", str(toplevel), "cat-file", "blob", dst_oid],
                stdout=subprocess.PIPE, stderr=err_stream, env=clean_env,
            )
            assert proc.stdout is not None
            timed_out = [False]

            def _kill_on_timeout() -> None:
                timed_out[0] = True
                try:
                    proc.kill()
                except OSError:
                    pass

            timer = threading.Timer(timeout_s, _kill_on_timeout)
            timer.daemon = True
            timer.start()
            try:
                is_text, blob_findings = scan_hygiene_stream(proc.stdout, label, conflict_re, secret_key_re)
                if not is_text:
                    # Drain binary stream in O(1) memory under the active timer so late exit 128 is never masked by SIGPIPE/SIGTERM.
                    while not timed_out[0] and proc.stdout.read(_DEFAULT_CHUNK_SIZE):
                        pass
                proc.stdout.close()
                rc = proc.wait()
                if timed_out[0]:
                    findings.append(f"{label}: git cat-file timed out")
                    return
                if rc != 0:
                    err_stream.seek(0)
                    err_msg = err_stream.read(256).decode("utf-8", errors="replace").strip()
                    findings.append(f"{label}: git cat-file failed (exit {rc}: {err_msg or 'unknown error'})")
                    return
                if is_text:
                    findings.extend(blob_findings)
            finally:
                timer.cancel()
                try:
                    proc.stdout.close()
                except OSError:
                    pass
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except (OSError, subprocess.SubprocessError):
                        pass
    except (OSError, subprocess.SubprocessError) as error:
        findings.append(f"{label}: failed to read git blob ({error})")


def scan_git_diff_blobs(
    toplevel: Path,
    repo: Path,
    findings: list[str],
    *,
    diff_args: list[str],
    source_label: str,
    skip_dirs: frozenset[str],
    conflict_re: re.Pattern[bytes],
    secret_key_re: re.Pattern[bytes],
    clean_env: dict[str, str],
) -> None:
    """Stream-scan regular Git blobs selected by a `git diff --raw -z` range (staged index or `<base>...HEAD`)."""
    try:
        res = subprocess.run(
            ["/usr/bin/git", "--literal-pathspecs", "-C", str(toplevel), *diff_args],
            capture_output=True, timeout=15, check=False, env=clean_env,
        )
    except (OSError, subprocess.SubprocessError) as error:
        findings.append(f"{source_label} blob scan failed: {error}")
        return
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()[:200]
        findings.append(f"{source_label} blob scan failed (git diff exit {res.returncode}: {err or 'unknown error'})")
        return

    repo_resolved = repo.resolve()
    top_resolved = toplevel.resolve()
    parts = res.stdout.split(b"\0")
    idx = 0
    while idx < len(parts):
        meta_raw = parts[idx]
        if not meta_raw:
            idx += 1
            continue
        if not meta_raw.startswith(b":"):
            findings.append(f"{source_label} blob scan failed: unexpected git diff --raw record")
            return
        fields = meta_raw[1:].decode("ascii", errors="replace").split()
        if len(fields) < 5:
            findings.append(f"{source_label} blob scan failed: malformed git diff --raw header")
            return
        dst_mode, dst_oid, status = fields[1], fields[3], fields[4]
        step = 3 if status[:1] in ("R", "C") else 2
        path_idx = idx + (2 if step == 3 else 1)
        idx += step
        if path_idx >= len(parts) or not parts[path_idx]:
            findings.append(f"{source_label} blob scan failed: truncated path in git diff --raw output")
            return
        if dst_mode not in ("100644", "100755"):
            continue
        rel_git = os.fsdecode(parts[path_idx])
        try:
            rel_repo = (top_resolved / rel_git).relative_to(repo_resolved)
        except ValueError:
            continue
        if set(rel_repo.parts[:-1]) & skip_dirs:
            continue
        label = f"{rel_repo} ({source_label})"
        if not dst_oid or set(dst_oid) == {"0"}:
            findings.append(f"{label}: invalid git object id")
            continue
        _stream_git_blob(
            toplevel, dst_oid, label, findings,
            conflict_re=conflict_re, secret_key_re=secret_key_re, clean_env=clean_env,
        )


def scan_staged_hygiene(
    toplevel: Path,
    repo: Path,
    findings: list[str],
    *,
    skip_dirs: frozenset[str],
    conflict_re: re.Pattern[bytes],
    secret_key_re: re.Pattern[bytes],
    clean_env: dict[str, str],
) -> None:
    """Stream-scan staged regular Git index blobs (incl. renames/copies/type-changes); fail closed on Git errors."""
    scan_git_diff_blobs(
        toplevel, repo, findings,
        diff_args=[
            "diff", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev",
            "--diff-filter=ACMRT", "--", str(repo.resolve()),
        ],
        source_label="staged",
        skip_dirs=skip_dirs,
        conflict_re=conflict_re,
        secret_key_re=secret_key_re,
        clean_env=clean_env,
    )


def sanitize_git_diff_check_output(out: str) -> str:
    """Strip echoed `+<source line>` lines strictly on physical LF boundaries so embedded CR/LS/PS never leak key bodies."""
    if not out:
        return out
    cleaned: list[str] = []
    skip_next_plus = False
    for line in out.split("\n"):
        if skip_next_plus and line.startswith("+"):
            skip_next_plus = False
            continue
        skip_next_plus = False
        header_line = line.rstrip("\r")
        match = _GIT_DIFF_CHECK_HEADER_RE.match(header_line)
        if match is not None:
            reason = match.group(1).strip()
            if not any(reason.endswith(sfx) for sfx in _GIT_DIFF_CHECK_NO_ECHO_SUFFIXES):
                skip_next_plus = True
        cleaned.append(header_line)
    return "\n".join(cleaned)


def redact_secrets(text: str) -> str:
    """Replace any non-placeholder API token or PEM/PGP private-key block/tail in diagnostic output."""
    if not text:
        return text
    redacted = _PEM_BLOCK_RE.sub("[REDACTED:private-key-block]", text)
    redacted = _PEM_TRUNCATED_RE.sub("[REDACTED:private-key-truncated]", redacted)
    for rule_name, pattern in SECRET_TOKEN_PATTERNS:
        def _replace(match: re.Match[str], rule: str = rule_name) -> str:
            token = match.group(0)
            return token if _is_placeholder_token(token) else f"[REDACTED:{rule}]"

        redacted = pattern.sub(_replace, redacted)
    return redacted
