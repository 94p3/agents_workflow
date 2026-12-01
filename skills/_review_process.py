"""Isolated subprocess execution, per-provider concurrency slots, atomic report output, and telemetry."""

from contextlib import contextmanager
from datetime import UTC, datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import tempfile
import time

_HARNESS_DIR = str(Path(__file__).resolve().parents[1] / "harness")
if _HARNESS_DIR not in sys.path:
    sys.path.insert(0, _HARNESS_DIR)

from qh import _verify_guardian as _GUARDIAN_MOD  # noqa: E402

STRIPPED_ENV_KEYS = ("CODEX_THREAD_ID", "AGENT_SESSION_ID")
REVIEWER_ENV_FLAG = "QUALITY_HARNESS_REVIEWER"
DEFAULT_T2_TIMEOUT = 7200
MAX_PROVIDER_SLOTS = 2
_ACTIVE_CHILD_FDS: list[int] = []


def _guardian():
    return _GUARDIAN_MOD


def resolve_state_dir(harness=None):
    """Return canonical absolute state directory (matching harness.state_directory() even when XDG_STATE_HOME='')."""
    if harness is not None:
        try:
            return harness.state_directory()
        except Exception as error:
            raise SystemExit(f"Invalid quality-harness state directory: {error}") from None
    base = Path(os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state"))
    if not base.is_absolute():
        raise SystemExit(f"XDG_STATE_HOME must be an absolute path, got: {base}")
    return base / "quality-harness-pilot"


@contextmanager
def term_signal_exit():
    """Convert SIGTERM/SIGHUP into SystemExit so finally-blocks always tear down child process groups cleanly."""
    with _guardian().term_signal_exit():
        yield


@contextmanager
def inherit_child_fd(fd):
    """Register an open lock FD so isolated child guardians inherit and hold it until child groups exit."""
    _ACTIVE_CHILD_FDS.append(fd)
    try:
        yield fd
    finally:
        if fd in _ACTIVE_CHILD_FDS:
            _ACTIVE_CHILD_FDS.remove(fd)


@contextmanager
def acquire_provider_slot(provider_family, *, max_slots=MAX_PROVIDER_SLOTS, timeout=DEFAULT_T2_TIMEOUT):
    """Enforce inter-process concurrency cap (default <=2 per quota bucket), tied to child CLI lifetime via pass_fds."""
    family = re.sub(r"[^a-z0-9_-]", "_", (provider_family or "unknown").lower()) or "unknown"
    slot_dir = resolve_state_dir() / "slots"
    slot_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = None if timeout == 0 else (time.monotonic() + max(0.2, float(timeout)))
    lock_fd = None
    try:
        while True:
            for idx in range(max_slots):
                slot_path = slot_dir / f"{family}-slot-{idx}.lock"
                fd = os.open(slot_path, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_fd = fd
                    break
                except BlockingIOError:
                    os.close(fd)
            if lock_fd is not None:
                break
            if deadline is not None and time.monotonic() >= deadline:
                raise SystemExit(
                    f"Timed out waiting for a free '{family}' review concurrency slot ({max_slots} slots busy)."
                )
            time.sleep(0.1)
        with inherit_child_fd(lock_fd):
            yield lock_fd
    finally:
        if lock_fd is not None:
            # Close WITHOUT flock(LOCK_UN): Linux flock is per open file description, so closing lets
            # any still-running guardian inheriting lock_fd keep the slot locked until the child group exits.
            os.close(lock_fd)


def run_isolated(cmd, input_text, cwd, stderr_stream, timeout):
    """Run a reviewer CLI under the shared process-group guardian with non-blocking stdin/stdout pumping."""
    clean_env = {
        k: v for k, v in os.environ.items()
        if k not in STRIPPED_ENV_KEYS and not k.startswith("GIT_")
    }
    clean_env[REVIEWER_ENV_FLAG] = "1"
    eff_timeout = None if timeout == 0 else float(timeout)
    inherited_fds = tuple(_ACTIVE_CHILD_FDS)
    input_bytes = input_text.encode("utf-8") if input_text is not None else b""
    deadline = None if eff_timeout is None else (time.monotonic() + eff_timeout)
    guardian_mod = _guardian()

    with guardian_mod.term_signal_exit():
        with guardian_mod.spawn_guarded(
            list(cmd),
            cwd=cwd,
            env=clean_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_stream,
            extra_pass_fds=inherited_fds,
        ) as (proc, get_result):
            stdout_chunks = []
            sel = selectors.DefaultSelector()
            try:
                if proc.stdin is not None:
                    os.set_blocking(proc.stdin.fileno(), False)
                    if input_bytes:
                        sel.register(proc.stdin, selectors.EVENT_WRITE)
                    else:
                        proc.stdin.close()
                if proc.stdout is not None:
                    os.set_blocking(proc.stdout.fileno(), False)
                    sel.register(proc.stdout, selectors.EVENT_READ)

                view = memoryview(input_bytes)
                written = 0
                stdout_eof = proc.stdout is None
                exited_at = None

                while True:
                    rc = proc.poll()
                    if rc is not None and exited_at is None:
                        exited_at = time.monotonic()
                        if proc.stdin is not None and not proc.stdin.closed:
                            try:
                                sel.unregister(proc.stdin)
                            except (KeyError, ValueError):
                                pass
                            proc.stdin.close()
                    if rc is not None and (stdout_eof or (time.monotonic() - exited_at) >= 0.15):
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(cmd, eff_timeout, output=b"".join(stdout_chunks))

                    if not sel.get_map():
                        rem_wait = None if deadline is None else max(0.0, deadline - time.monotonic())
                        try:
                            proc.wait(timeout=rem_wait)
                        except subprocess.TimeoutExpired:
                            raise subprocess.TimeoutExpired(cmd, eff_timeout, output=b"".join(stdout_chunks)) from None
                        break

                    wait_s = 0.05
                    if deadline is not None:
                        wait_s = min(wait_s, max(0.0, deadline - time.monotonic()))
                    events = sel.select(timeout=wait_s)
                    if not events and rc is not None:
                        break
                    for key, mask in events:
                        if key.fileobj is proc.stdin and (mask & selectors.EVENT_WRITE):
                            try:
                                n = os.write(proc.stdin.fileno(), view[written:written + 65536])
                                written += n
                                if written >= len(view):
                                    sel.unregister(proc.stdin)
                                    proc.stdin.close()
                            except BlockingIOError:
                                continue
                            except (BrokenPipeError, OSError):
                                try:
                                    sel.unregister(proc.stdin)
                                except (KeyError, ValueError):
                                    pass
                                proc.stdin.close()
                        elif key.fileobj is proc.stdout and (mask & selectors.EVENT_READ):
                            try:
                                chunk = os.read(proc.stdout.fileno(), 65536)
                            except BlockingIOError:
                                continue
                            if not chunk:
                                stdout_eof = True
                                try:
                                    sel.unregister(proc.stdout)
                                except (KeyError, ValueError):
                                    pass
                            else:
                                stdout_chunks.append(chunk)

                child_rc, group_gone = get_result()
                eff_rc = 137 if (child_rc is None or not group_gone) else ((128 - child_rc) if child_rc < 0 else child_rc)
                return eff_rc, b"".join(stdout_chunks).decode("utf-8", errors="replace")
            finally:
                sel.close()
                if proc.stdin and not proc.stdin.closed:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                if proc.stdout and not proc.stdout.closed:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass


def append_debug_stdout(log_path, stdout_text):
    """Append tail of stdout to the private log on failure so error details are never lost."""
    if not stdout_text:
        return
    with log_path.open("a", encoding="utf-8") as stream:
        stream.write("\n--- stdout (captured on failure) ---\n")
        stream.write(stdout_text[-16_384:])


def write_report_atomic(report_path, content):
    """Atomically write report (0600 + fsync + hardlink), unlinking incomplete temps and preserving only fsynced ones."""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{report_path.name}.",
            dir=report_path.parent,
            mode="w",
            encoding="utf-8",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            os.chmod(tmp_path, 0o600)
            tmp.write(content if content.endswith("\n") else content + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    try:
        os.link(tmp_path, report_path)
    except OSError as error:
        raise SystemExit(
            f"Review completed, but linking {report_path} failed ({error}); preserved response at {tmp_path}"
        ) from None
    tmp_path.unlink(missing_ok=True)


def subdir_worktree_key(repo_path):
    """Return deterministic verifiable worktree identifier for --repo paths without a Git-root snapshot."""
    resolved = Path(repo_path).expanduser().resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return f"dir-{digest}"


def append_review_telemetry(
    snapshot, *, wrapper, model, base_model, provider_family, tier, verdict,
    started_at, finished_at, stage=None, mode=None, harness=None, session=None,
    repo_path=None,
):
    """Best-effort atomic 0600 JSONL telemetry append to ${XDG_STATE_HOME:-~/.local/state}/agent-review-log.jsonl."""
    try:
        state_base = resolve_state_dir(harness).parent
        log_file = state_base / "agent-review-log.jsonl"
        resolved_log = log_file.resolve()
        if snapshot and snapshot.get("repo_root"):
            repo_res = Path(snapshot["repo_root"]).resolve()
            if resolved_log == repo_res or resolved_log.is_relative_to(repo_res):
                return
            repo_name = repo_res.name
            worktree_val = (snapshot.get("worktree_before") or "")[:12]
        elif repo_path is not None:
            repo_res = Path(repo_path).expanduser().resolve()
            if resolved_log == repo_res or resolved_log.is_relative_to(repo_res):
                return
            repo_name = repo_res.name
            worktree_val = subdir_worktree_key(repo_res)
        else:
            repo_name = ""
            worktree_val = ""
        state_base.mkdir(parents=True, exist_ok=True, mode=0o700)
        eff_stage = stage or (snapshot.get("stage") if snapshot else None) or "code"
        eff_mode = mode or ("repo-readonly" if (snapshot or repo_path is not None) else "packet-only")
        eff_session = (snapshot.get("parent_session") or "") if snapshot else (session or "")
        record = {
            "ts": datetime.fromtimestamp(float(finished_at), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "wrapper": wrapper,
            "stage": eff_stage,
            "mode": eff_mode,
            "tier": tier,
            "model": model,
            "base_model": base_model,
            "provider_family": provider_family,
            "verdict": verdict,
            "duration_sec": round(max(0.0, float(finished_at) - float(started_at)), 2),
            "repo": repo_name,
            "worktree": worktree_val,
            "session": eff_session,
        }
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(log_file, flags, 0o600)
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode):
                os.fchmod(fd, 0o600)
                locked = False
                for _ in range(5):
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except BlockingIOError:
                        time.sleep(0.01)
                if not locked:
                    return
                st_cur = os.fstat(fd)
                if st_cur.st_size > 0 and os.pread(fd, 1, st_cur.st_size - 1) != b"\n":
                    # Recover from an interrupted partial line so sequential JSONL readers stay valid, preserving raw tail.
                    scan_len = min(st_cur.st_size, 65_536)
                    tail_off = st_cur.st_size - scan_len
                    chunk = os.pread(fd, scan_len, tail_off)
                    nl_pos = chunk.rfind(b"\n")
                    cut_pos = (tail_off + nl_pos + 1) if nl_pos >= 0 else 0
                    corrupt_tail = chunk[nl_pos + 1:] if nl_pos >= 0 else chunk
                    if corrupt_tail:
                        try:
                            cpath = log_file.with_suffix(".corrupt.tail")
                            cfd = os.open(cpath, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
                            try:
                                os.write(cfd, corrupt_tail + b"\n")
                            finally:
                                os.close(cfd)
                        except OSError:
                            pass
                    os.ftruncate(fd, cut_pos)
                view = memoryview(line)
                written = 0
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        break
                    written += n
        finally:
            os.close(fd)
    except (OSError, SystemExit, ValueError, TypeError):
        pass
