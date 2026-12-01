"""Per-run pytest isolation hook copied into run_tmp/_hooks/_agents_mutate_plugin.py by mutation_check.py.

Status file layout (`_pytest_status`, 14 pre-allocated ASCII bytes initialized to b"00000 00000 00"):
  bytes 0..4:   started top-level pytest invocation count (zero-padded 5-digit decimal)
  bytes 6..10:  finished top-level pytest invocation count (zero-padded 5-digit decimal)
  byte 12:      latest outcome: b"0" (active/none), b"P" (exitstatus < 2), b"F" (exitstatus == 2 with collection failure),
                or b"E" (runner error / interrupted / early exit before sessionfinish)
  byte 13:      sticky error flag: b"E" once any top-level pytest hits runner error; never cleared by later runs
"""

from __future__ import annotations

import atexit
import fcntl
import os
import pathlib
import re
import secrets

import pytest

_STATUS_RE = re.compile(rb"^(\d{5}) (\d{5}) ([0PFE])([0E])$")
_MAX_COUNT = 99999


def _update_status_locked(
    *, inc_started: bool = False, inc_finished: bool = False, last_state: bytes | None = None, sticky_err: bool = False,
) -> None:
    rt = os.environ.get("_AGENTS_MUTATE_RUN_TMP", "")
    if not rt:
        return
    try:
        fd = os.open(os.path.join(rt, "_pytest_status"), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            raw = os.pread(fd, 32, 0)
            match = _STATUS_RE.match(raw)
            if match is None:
                raise OSError("corrupt _pytest_status header")
            started = int(match.group(1))
            finished = int(match.group(2))
            cur_last = match.group(3)
            cur_sticky = match.group(4)
            if inc_started:
                started += 1
            if inc_finished:
                finished += 1
            if started > _MAX_COUNT or finished > _MAX_COUNT:
                raise OSError("_pytest_status counter overflow")
            new_last = last_state if last_state is not None else cur_last
            new_sticky = b"E" if (sticky_err or cur_sticky == b"E") else b"0"
            payload = f"{started:05d} {finished:05d} {new_last.decode('ascii')}{new_sticky.decode('ascii')}".encode("ascii")
            os.lseek(fd, 0, os.SEEK_SET)
            if os.write(fd, payload) != len(payload):
                raise OSError("short write to _pytest_status")
        finally:
            os.close(fd)
    except OSError:
        # Fail closed with exit 126 (always classified as ERROR by mutation_check.py, never PASS/FAIL).
        os._exit(126)


# Keep PYTEST_PLUGINS intact so child pytest processes still isolate basetemp/log_file/xmlpath,
# while gating _pytest_status recording strictly to the owning top-level PID (fork-safe).
_IS_TOP = False
_OWNER_PID = 0
_DEPTH = 0
_TOP_CONFIG: pytest.Config | None = None
_TOP_COLLECT_FAILED = False
_TOP_PENDING = False


def _is_owner() -> bool:
    return _IS_TOP and os.getpid() == _OWNER_PID


def _on_process_exit() -> None:
    global _TOP_PENDING
    if _is_owner() and _TOP_PENDING:
        _TOP_PENDING = False
        _update_status_locked(inc_finished=True, last_state=b"E", sticky_err=True)


if os.environ.get("_AGENTS_MUTATE_IN_PYTEST") != "1" and not os.environ.get("PYTEST_XDIST_WORKER"):
    _IS_TOP = True
    _OWNER_PID = os.getpid()
    _TOP_PENDING = True
    _update_status_locked(inc_started=True, last_state=b"0")
    atexit.register(_on_process_exit)


def _redir_in_repo(val: str, repo_p: pathlib.Path, work_p: pathlib.Path, repo_lex_p: pathlib.Path | None) -> str:
    if not val:
        return val
    expanded = os.path.expanduser(os.path.expandvars(str(val)))
    p_lex = pathlib.Path(os.path.abspath(expanded))
    bases = [repo_p]
    if repo_lex_p is not None and repo_lex_p != repo_p:
        bases.append(repo_lex_p)
    for base in bases:
        if p_lex == base or p_lex.is_relative_to(base):
            return str(work_p / p_lex.relative_to(base))
    try:
        vr = pathlib.Path(expanded).resolve()
        if vr == repo_p or vr.is_relative_to(repo_p):
            return str(work_p / vr.relative_to(repo_p))
    except OSError:
        pass
    return val


_ADDOPTION_SEEN = False


@pytest.hookimpl(tryfirst=True)
def pytest_addoption(parser: pytest.Parser) -> None:
    """Track every top-level pytest invocation from option registration (catches UsageError before configure)."""
    global _TOP_PENDING, _ADDOPTION_SEEN
    if _is_owner() and _DEPTH == 0:
        if _ADDOPTION_SEEN:
            prev_aborted = _TOP_PENDING
            _TOP_PENDING = True
            _update_status_locked(inc_started=True, last_state=b"0", sticky_err=prev_aborted)
        else:
            _ADDOPTION_SEEN = True
            _TOP_PENDING = True


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    global _DEPTH, _TOP_CONFIG, _TOP_COLLECT_FAILED, _TOP_PENDING
    if _is_owner():
        _DEPTH += 1
        if _DEPTH == 1:
            _TOP_CONFIG = config
            _TOP_COLLECT_FAILED = False
            _TOP_PENDING = True
            os.environ["_AGENTS_MUTATE_IN_PYTEST"] = "1"
    rt = os.environ.get("_AGENTS_MUTATE_RUN_TMP", "")
    if rt:
        config.option.basetemp = os.path.join(rt, f"bt-{os.getpid()}-{secrets.token_hex(4)}")
    repo = os.environ.get("_AGENTS_MUTATE_REPO", "")
    work = os.environ.get("_AGENTS_MUTATE_WORK", "")
    if repo and work:
        repo_p, work_p = pathlib.Path(repo), pathlib.Path(work)
        raw_lex = os.environ.get("_AGENTS_MUTATE_REPO_LEX", "")
        repo_lex_p = pathlib.Path(raw_lex) if raw_lex else None
        for attr in ("log_file", "xmlpath"):
            cur = getattr(config.option, attr, None)
            if cur:
                setattr(config.option, attr, _redir_in_repo(cur, repo_p, work_p, repo_lex_p))
        if not getattr(config.option, "log_file", None):
            try:
                ini_lf = config.getini("log_file")
            except (ValueError, KeyError):
                ini_lf = None
            if ini_lf:
                new_lf = _redir_in_repo(str(ini_lf), repo_p, work_p, repo_lex_p)
                if new_lf != ini_lf:
                    config.option.log_file = new_lf


def pytest_collectreport(report: pytest.CollectReport) -> None:
    global _TOP_COLLECT_FAILED
    if _is_owner() and _DEPTH == 1 and report.failed:
        _TOP_COLLECT_FAILED = True


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int | pytest.ExitCode) -> None:
    global _TOP_PENDING
    if _is_owner() and session.config is _TOP_CONFIG:
        _TOP_PENDING = False
        code = int(exitstatus)
        if code == 2 and _TOP_COLLECT_FAILED:
            _update_status_locked(inc_finished=True, last_state=b"F")
        elif code >= 2:
            _update_status_locked(inc_finished=True, last_state=b"E", sticky_err=True)
        else:
            _update_status_locked(inc_finished=True, last_state=b"P")


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config: pytest.Config) -> None:
    global _DEPTH, _TOP_CONFIG, _TOP_PENDING
    if _is_owner():
        if config is _TOP_CONFIG:
            if _TOP_PENDING:
                _TOP_PENDING = False
                _update_status_locked(inc_finished=True, last_state=b"E", sticky_err=True)
            _TOP_CONFIG = None
        _DEPTH = max(0, _DEPTH - 1)
        if _DEPTH == 0:
            # Restore env so a subsequent subprocess pytest after pytest.main() still runs as top-level!
            os.environ.pop("_AGENTS_MUTATE_IN_PYTEST", None)
