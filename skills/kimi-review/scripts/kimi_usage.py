"""Read Kimi account quota through its authenticated local API without exposing credentials."""

import ctypes
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import _review_process as proc_util  # noqa: E402


def kimi_binary():
    """Locate the Kimi CLI binary and return its resolved absolute path."""
    home = Path.home()
    candidates = (
        os.environ.get("KIMI_BIN"),
        shutil.which("kimi"),
        str(home / ".kimi-code/bin/kimi"),
        str(home / ".local/bin/kimi"),
        str(home / ".local/share/agent-tools/kimi/bin/kimi"),
    )
    for candidate in candidates:
        if candidate:
            path = Path(candidate).expanduser()
            if path.is_file():
                return str(path.resolve())
    raise FileNotFoundError(
        "Kimi CLI binary not found (checked KIMI_BIN, PATH, ~/.kimi-code/bin/kimi, "
        "~/.local/bin/kimi, and ~/.local/share/agent-tools/kimi/bin/kimi)."
    )


def quota_windows(envelope):
    if not isinstance(envelope, dict):
        raise ValueError("Kimi quota response must be a JSON object")
    data = envelope.get("data")
    if not isinstance(data, dict) or envelope.get("code") != 0 or data.get("kind") != "ok":
        raise ValueError("Kimi account service did not return a valid quota reading")
    quota = data.get("quota")
    usages = quota.get("usages") if isinstance(quota, dict) else None
    if not isinstance(usages, dict) or not usages:
        raise ValueError("Kimi quota response contained no windows")
    windows = {}
    for key, value in usages.items():
        ratio = value.get("usedRatio") if isinstance(value, dict) else None
        if type(ratio) not in (int, float) or not math.isfinite(ratio) or not 0 <= ratio <= 1:
            raise ValueError(f"Kimi quota measurement is unreadable: {key}")
        windows[key] = {"used_percent": ratio * 100, "resets_at": value.get("resetAt")}
    return windows


def _free_loopback_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _make_pdeathsig_preexec(parent_pid):
    if not sys.platform.startswith("linux"):
        return None

    def _preexec():
        os.setsid()
        try:
            libc = ctypes.CDLL(None)
            libc.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG = 1
        except Exception:
            pass
        if os.getppid() != parent_pid:
            os._exit(128 + signal.SIGKILL)

    return _preexec


def _read_quota_once(binary):
    port = _free_loopback_port()
    preexec = _make_pdeathsig_preexec(os.getpid())
    with tempfile.TemporaryFile() as log:
        server = subprocess.Popen(
            [binary, "web", "--no-open", "--host", "127.0.0.1", "--port", str(port)],
            cwd=tempfile.gettempdir(),
            stdout=log,
            stderr=log,
            preexec_fn=preexec,
            start_new_session=(preexec is None),
        )
        try:
            deadline = time.monotonic() + 20
            match = None
            while time.monotonic() < deadline:
                output = os.pread(log.fileno(), 65536, 0).decode(errors="replace")
                match = re.search(r"http://127\.0\.0\.1:\d+/#token=([A-Za-z0-9._~%-]+)", output)
                if match:
                    break
                if server.poll() is not None:
                    raise RuntimeError("Kimi quota server exited before becoming ready; startup log is private")
                time.sleep(0.1)
            if not match:
                raise TimeoutError("Kimi quota server did not become ready within 20 seconds")
            url = urlsplit(match.group(0))
            token = parse_qs(url.fragment)["token"][0]
            request = Request(
                f"{url.scheme}://{url.netloc}/api/v1/oauth/usage",
                headers={"Authorization": "Bearer " + token},
            )
            # Bypass environment HTTP proxies so the local loopback Bearer token never leaves localhost.
            opener = build_opener(ProxyHandler({}))
            with opener.open(request, timeout=25) as response:
                envelope = json.load(response)
            return quota_windows(envelope)
        finally:
            if server.poll() is None:
                try:
                    os.killpg(server.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(server.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    server.wait()


def read_quota():
    binary = kimi_binary()
    with proc_util.term_signal_exit():
        for attempt in range(2):
            try:
                return _read_quota_once(binary)
            except RuntimeError:
                if attempt == 1:
                    raise
                time.sleep(0.1)


if __name__ == "__main__":
    try:
        print(json.dumps(read_quota(), ensure_ascii=False))
    except Exception as error:
        raise SystemExit(f"Kimi quota check failed ({type(error).__name__}): {error}") from None
