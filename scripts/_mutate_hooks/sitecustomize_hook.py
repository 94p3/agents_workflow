"""Detect live-repo module imports, FileLoader/pkgutil cached .pyc loads, and exec/compile hits in isolated runs.

Copied into run_tmp/_hooks/sitecustomize.py by mutation_check.py (intentionally NOT named sitecustomize.py
inside the repository to prevent accidental auto-import).
"""

from __future__ import annotations

import atexit
import importlib.machinery
import importlib.util
import os
import pathlib
import pkgutil
import sys
from typing import Any

_THIS_DIR = os.path.abspath(os.path.dirname(__file__))
# Never ignore "__pycache__" here so direct loads of <live_repo>/__pycache__/*.pyc are caught as live imports!
_DEFAULT_IGNORED = (
    ".git", ".venv", "venv", ".tox", ".nox", ".cache", "node_modules",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis",
)
_RAW_IGNORED = os.environ.get("_AGENTS_MUTATE_IGNORED", "")
_IGNORED = (
    frozenset(p for p in _RAW_IGNORED.split(os.pathsep) if p and p != "__pycache__")
    if _RAW_IGNORED
    else frozenset(_DEFAULT_IGNORED)
)

_REPO_RAW = os.environ.get("_AGENTS_MUTATE_REPO", "")
_REPO_P: pathlib.Path | None = None
_REPO_ENV_PREFIXES: tuple[pathlib.Path, ...] = ()
_FAST_SKIP_PREFIXES: tuple[str, ...] = ()

if _REPO_RAW:
    try:
        _REPO_P = pathlib.Path(_REPO_RAW).resolve()
    except OSError:
        _REPO_P = pathlib.Path(_REPO_RAW)
    _repo_str = str(_REPO_P)
    _under_repo: list[pathlib.Path] = []
    _outside_prefixes: list[str] = []
    for _cand in ("/usr/", "/lib/"):
        if not (_repo_str + os.sep).startswith(_cand):
            _outside_prefixes.append(_cand)
    for _raw_pref in (sys.prefix, sys.base_prefix, getattr(sys, "exec_prefix", "")):
        if not _raw_pref:
            continue
        try:
            _pref = pathlib.Path(_raw_pref).resolve()
        except OSError:
            continue
        if _pref != _REPO_P and _pref.is_relative_to(_REPO_P):
            if _pref not in _under_repo:
                _under_repo.append(_pref)
        elif not (_REPO_P == _pref or _REPO_P.is_relative_to(_pref)):
            _pstr = str(_pref).rstrip(os.sep) + os.sep
            if _pstr not in _outside_prefixes:
                _outside_prefixes.append(_pstr)
    _REPO_ENV_PREFIXES = tuple(_under_repo)
    _FAST_SKIP_PREFIXES = tuple(_outside_prefixes)

_PATH_VERDICT_CACHE: dict[str, bool] = {}
_SAFE_CODES: dict[int, object] = {}


def _mark_live_import() -> None:
    rt = os.environ.get("_AGENTS_MUTATE_RUN_TMP", "")
    if not rt:
        return
    try:
        fd = os.open(os.path.join(rt, "_live_import_status"), os.O_WRONLY)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.write(fd, b"1") != 1:
                raise OSError("short write to _live_import_status")
        finally:
            os.close(fd)
    except OSError:
        # Fail closed with exit 126 (always classified as ERROR by mutation_check.py, never PASS/FAIL).
        os._exit(126)


def _path_is_live_repo_source(raw_path: object, *, allow_relative: bool = False) -> bool:
    if _REPO_P is None or not raw_path:
        return False
    if isinstance(raw_path, os.PathLike):
        try:
            raw_path = os.fspath(raw_path)
        except (TypeError, OSError):
            return False
    if isinstance(raw_path, bytes):
        raw_path = os.fsdecode(raw_path)
    if not isinstance(raw_path, str) or not raw_path:
        return False
    if not os.path.isabs(raw_path):
        if not allow_relative or (raw_path.startswith("<") and raw_path.endswith(">")):
            return False
        raw_path = os.path.abspath(raw_path)
    try:
        mr = pathlib.Path(raw_path).resolve()
    except OSError:
        return False
    mr_str = str(mr)
    cached = _PATH_VERDICT_CACHE.get(mr_str)
    if cached is not None:
        return cached
    if _FAST_SKIP_PREFIXES and mr_str.startswith(_FAST_SKIP_PREFIXES):
        result = False
    elif not mr.is_relative_to(_REPO_P):
        result = False
    elif set(mr.relative_to(_REPO_P).parts) & _IGNORED:
        result = False
    elif any(mr.is_relative_to(pref) for pref in _REPO_ENV_PREFIXES):
        result = False
    else:
        result = True
    if len(_PATH_VERDICT_CACHE) >= 4096:
        _PATH_VERDICT_CACHE.clear()
    _PATH_VERDICT_CACHE[mr_str] = result
    return result


def _register_safe_code(code: Any) -> None:
    if code is not None:
        if len(_SAFE_CODES) >= 1024:
            _SAFE_CODES.clear()
        _SAFE_CODES[id(code)] = code


def _check_live_imports() -> None:
    if _REPO_P is None:
        return
    for mod in list(sys.modules.values()):
        mf = getattr(mod, "__file__", None)
        if mf and _path_is_live_repo_source(mf, allow_relative=True):
            _mark_live_import()
            return


def _wrap_loader_get_code(loader_cls: type[Any]) -> None:
    orig_get_code = loader_cls.get_code

    def _checked_get_code(self: Any, fullname: str) -> Any:
        code = orig_get_code(self, fullname)
        loader_path = getattr(self, "path", None)
        if loader_path:
            if _path_is_live_repo_source(loader_path, allow_relative=True):
                _mark_live_import()
            else:
                _register_safe_code(code)
        return code

    loader_cls.get_code = _checked_get_code


def _wrap_pkgutil_read_code() -> None:
    orig_read_code = pkgutil.read_code

    def _checked_read_code(stream: Any) -> Any:
        code = orig_read_code(stream)
        raw_name = getattr(stream, "name", None)
        if isinstance(raw_name, (str, bytes, os.PathLike)) and raw_name:
            if _path_is_live_repo_source(raw_name, allow_relative=True):
                _mark_live_import()
            else:
                _register_safe_code(code)
        return code

    pkgutil.read_code = _checked_read_code


def _audit_live_load(event: str, args: tuple[Any, ...]) -> None:
    if _REPO_P is None:
        return
    if event == "compile" and len(args) >= 2:
        if _path_is_live_repo_source(args[1], allow_relative=True):
            _mark_live_import()
    elif event == "exec" and args:
        code_obj = args[0]
        cid = id(code_obj)
        if _SAFE_CODES.get(cid) is code_obj:
            _SAFE_CODES.pop(cid, None)
            return
        fname = getattr(code_obj, "co_filename", None)
        if _path_is_live_repo_source(fname, allow_relative=True):
            _mark_live_import()


if not sys.__dict__.get("_agents_mutate_sc_loaded", False):
    sys.__dict__["_agents_mutate_sc_loaded"] = True
    atexit.register(_check_live_imports)
    if _REPO_P is not None:
        _wrap_loader_get_code(importlib.machinery.SourceFileLoader)
        _wrap_loader_get_code(importlib.machinery.SourcelessFileLoader)
        _wrap_pkgutil_read_code()
        sys.addaudithook(_audit_live_load)
    try:
        _rest = [
            p for p in sys.path
            if os.path.abspath(p) != _THIS_DIR
            and not os.path.isfile(os.path.join(os.path.abspath(p), "_agents_mutate_plugin.py"))
        ]
        _spec = importlib.machinery.PathFinder.find_spec("sitecustomize", _rest)
        if _spec is not None and _spec.loader is not None:
            _mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
    except Exception:
        pass
