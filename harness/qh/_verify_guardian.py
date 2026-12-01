"""Standalone stdlib process-group guardian and shared client helpers for verify, reviews, and mutation runs.

Spawns the target command in its own process group, reports its PGID and final signed exit status back to
the parent over a dedicated status pipe, and watches both the child process and a parent-death pipe.
Whether the child finishes normally or the parent dies (SIGKILL/SIGHUP/SIGTERM/timeout), the guardian
terminates the entire child process group and waits for all members to exit before releasing inherited locks.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time
from typing import IO, Any


def _terminate_and_wait_group(proc: subprocess.Popen[bytes]) -> bool:
    """Send SIGKILL to proc's process group and wait until it disappears; return True iff confirmed gone."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    for _ in range(200):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return True
        time.sleep(0.025)
    return False


def _kill_and_wait_pgid(pgid: int | None) -> None:
    if not pgid or pgid <= 0:
        return
    for _ in range(200):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        time.sleep(0.025)


def _write_status_line(fd: int, line: str) -> None:
    try:
        os.write(fd, line.encode("ascii"))
    except OSError:
        pass


def _parse_status_pipe(status_r: int) -> tuple[int | None, int | None, bool]:
    """Read guardian status pipe non-blocking, returning (child_pgid, signed_child_rc_or_None, group_gone)."""
    chunks: list[bytes] = []
    try:
        os.set_blocking(status_r, False)
        while True:
            try:
                part = os.read(status_r, 256)
            except BlockingIOError:
                break
            if not part:
                break
            chunks.append(part)
            if sum(len(c) for c in chunks) >= 1024:
                break
    except OSError:
        pass
    child_pgid: int | None = None
    child_rc: int | None = None
    group_gone = False
    for raw_line in b"".join(chunks).decode("ascii", errors="ignore").splitlines():
        parts = raw_line.strip().split()
        if len(parts) == 2 and parts[0] == "PGID" and parts[1].isdigit():
            child_pgid = int(parts[1])
        elif len(parts) == 3 and parts[0] == "EXIT":
            if parts[1] != "NONE":
                try:
                    child_rc = int(parts[1])
                except ValueError:
                    child_rc = None
            group_gone = parts[2] == "1"
    return child_pgid, child_rc, group_gone


@contextmanager
def term_signal_exit() -> Iterator[None]:
    """Convert SIGTERM/SIGHUP into SystemExit so finally-blocks always tear down guarded child groups cleanly."""
    def _on_term_signal(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    prev_handlers: dict[signal.Signals, object] = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_term_signal)
        except ValueError:
            prev_handlers.pop(sig, None)
    try:
        yield
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)  # type: ignore[arg-type]
            except ValueError:
                pass


@contextmanager
def spawn_guarded(
    cmd: list[str],
    *,
    cwd: str | Path,
    env: dict[str, str],
    stdin: int | IO[Any] | None,
    stdout: int | IO[Any] | None,
    stderr: int | IO[Any] | None,
    extra_pass_fds: tuple[int, ...] = (),
) -> Iterator[tuple[subprocess.Popen[bytes], Callable[[], tuple[int | None, bool]]]]:
    """Spawn cmd under isolated `python -I -B _verify_guardian.py` with full teardown and PID-recycling-safe cleanup."""
    pipe_r: int | None = None
    pipe_w: int | None = None
    status_r: int | None = None
    status_w: int | None = None
    guardian_script = str(Path(__file__).resolve())
    cached_status: tuple[int | None, int | None, bool] | None = None

    try:
        pipe_r, pipe_w = os.pipe()
        status_r, status_w = os.pipe()
        pass_fds = (pipe_r, status_w, *extra_pass_fds)
        with subprocess.Popen(
            [sys.executable, "-I", "-B", guardian_script, str(pipe_r), str(status_w), *cmd],
            cwd=str(cwd),
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            pass_fds=pass_fds,
            start_new_session=True,
        ) as guardian:
            os.close(pipe_r)
            pipe_r = None
            os.close(status_w)
            status_w = None

            def _read_status_once() -> tuple[int | None, int | None, bool]:
                nonlocal cached_status
                if cached_status is None:
                    cached_status = (
                        _parse_status_pipe(status_r) if status_r is not None else (None, None, False)
                    )
                return cached_status

            def _get_result() -> tuple[int | None, bool]:
                nonlocal pipe_w
                if pipe_w is not None:
                    os.close(pipe_w)
                    pipe_w = None
                try:
                    guardian.wait(timeout=5.5)
                except subprocess.TimeoutExpired:
                    pass
                _, child_rc, group_gone = _read_status_once()
                return child_rc, group_gone

            try:
                yield guardian, _get_result
            finally:
                if pipe_w is not None:
                    os.close(pipe_w)
                    pipe_w = None
                if guardian.poll() is None:
                    try:
                        guardian.wait(timeout=5.5)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(guardian.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        try:
                            guardian.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
                child_pgid, _, group_gone = _read_status_once()
                # Only fall back to direct PGID kill if guardian did NOT already confirm the group disappeared
                # (avoids signaling a recycled PGID after normal guardian completion).
                if not group_gone and child_pgid is not None:
                    _kill_and_wait_pgid(child_pgid)
    finally:
        for fd in (pipe_r, pipe_w, status_r, status_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        sys.stderr.write("usage: _verify_guardian.py <pipe_r_fd> <status_w_fd> <cmd...>\n")
        return 2
    pipe_r = int(argv[1])
    status_w = int(argv[2])
    cmd = argv[3:]
    # Restore default SIGCHLD so an inherited SIG_IGN from a parent runner never auto-reaps proc into ECHILD/rc=0!
    try:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    except (OSError, ValueError):
        pass
    try:
        proc = subprocess.Popen(cmd, start_new_session=True, close_fds=True)
    except OSError as err:
        _write_status_line(status_w, "EXIT 127 1\n")
        try:
            os.close(status_w)
        except OSError:
            pass
        sys.stderr.write(f"{err}\n")
        return 127

    parent_dead = False
    guardian_failed = False
    group_gone = False
    sel: selectors.BaseSelector | None = None
    pidfd: int | None = None
    try:
        _write_status_line(status_w, f"PGID {proc.pid}\n")
        os.set_blocking(pipe_r, False)
        sel = selectors.DefaultSelector()
        sel.register(pipe_r, selectors.EVENT_READ)
        if hasattr(os, "pidfd_open"):
            try:
                pidfd = os.pidfd_open(proc.pid, 0)
                sel.register(pidfd, selectors.EVENT_READ)
            except OSError:
                pidfd = None

        while proc.poll() is None:
            events = sel.select(timeout=None if pidfd is not None else 0.025)
            for key, _ in events:
                if key.fileobj == pipe_r:
                    try:
                        data = os.read(pipe_r, 64)
                    except BlockingIOError:
                        continue
                    if not data:
                        parent_dead = True
                        break
            if parent_dead:
                break
    except BaseException:
        guardian_failed = True
        raise
    finally:
        if sel is not None:
            sel.close()
        if pidfd is not None:
            try:
                os.close(pidfd)
            except OSError:
                pass
        group_gone = _terminate_and_wait_group(proc)
        rc = proc.returncode
        rc_tok = str(rc) if (rc is not None and not parent_dead and not guardian_failed) else "NONE"
        _write_status_line(status_w, f"EXIT {rc_tok} {1 if group_gone else 0}\n")
        try:
            os.close(status_w)
        except OSError:
            pass

    rc = proc.returncode
    if parent_dead or guardian_failed or not group_gone or rc is None:
        return 137
    return (128 - rc) if rc < 0 else rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
