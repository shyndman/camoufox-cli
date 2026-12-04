"""Non-UI logic: transport, daemon lifecycle, and system provisioning.

This module is deliberately free of any CLI/UI framework import. ``cli.py``
imports it as ``from . import operations as ops`` and calls everything as
``ops.*`` so tests can monkeypatch the transport entrypoints at call time.
"""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
import time

from .models import (
    Command,
    ErrorResponse,
    Response,
    SessionsCommand,
    command_adapter,
    response_adapter,
)
from .types import DEFAULT_RUNTIME_DIR, resolve_runtime_paths

logger = logging.getLogger(__name__)

PROFILES_DIR = os.path.expanduser("~/.camoufox-cli/profiles")
DAEMON_CONNECT_TIMEOUT_SECONDS: float = 2.0
DAEMON_START_TIMEOUT_SECONDS: float = 5.0
DAEMON_POLL_INTERVAL_SECONDS: float = 0.05
SOCKET_READ_CHUNK_SIZE: int = 4096


class ResponseError(Exception):
    """Raised when a failure occurs *after* the command was transmitted.

    The daemon may already have executed the (possibly non-idempotent) action,
    so callers MUST NOT retry on this error.
    """

    def __init__(self, cause: Exception):
        super().__init__(str(cause))
        self.cause: Exception = cause


def get_socket_path(runtime_dir: str = DEFAULT_RUNTIME_DIR) -> str:
    return resolve_runtime_paths(runtime_dir).socket_path


def get_pid_path(runtime_dir: str = DEFAULT_RUNTIME_DIR) -> str:
    return resolve_runtime_paths(runtime_dir).pid_path


def get_lock_path(runtime_dir: str = DEFAULT_RUNTIME_DIR) -> str:
    return resolve_runtime_paths(runtime_dir).lock_path


def get_log_path(runtime_dir: str = DEFAULT_RUNTIME_DIR) -> str:
    return resolve_runtime_paths(runtime_dir).log_path


def send_command(sock_path: str, command: Command) -> Response:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(sock_path)
        s.sendall(command_adapter.dump_json(command) + b"\n")
        s.shutdown(socket.SHUT_WR)
        # Past this point the command is on the wire; any failure reading the
        # reply is a ResponseError, never a retryable connect-phase error.
        try:
            data = b""
            while True:
                chunk = s.recv(SOCKET_READ_CHUNK_SIZE)
                if not chunk:
                    break
                data += chunk
            return response_adapter.validate_json(data)
        except Exception as e:
            raise ResponseError(e) from e
    finally:
        s.close()


def _can_connect(
    sock_path: str, timeout: float = DAEMON_CONNECT_TIMEOUT_SECONDS
) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(sock_path)
        return True
    except OSError:
        return False
    finally:
        s.close()


def _start_daemon_process(cmd: list[str], log_path: str) -> subprocess.Popen[bytes]:
    with open(log_path, "ab", buffering=0) as log_file:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def spawn_daemon(runtime_dir: str = DEFAULT_RUNTIME_DIR) -> None:
    paths = resolve_runtime_paths(runtime_dir)
    os.makedirs(paths.runtime_dir, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "camoufox_cli",
        "--runtime-dir",
        paths.runtime_dir,
    ]

    proc = _start_daemon_process(cmd, paths.log_path)
    logger.info("Spawned daemon pid=%d runtime_dir=%s", proc.pid, paths.runtime_dir)

    deadline = time.monotonic() + DAEMON_START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if _can_connect(paths.socket_path):
            logger.info("Daemon ready at %s", paths.socket_path)
            return

        rc = proc.poll()
        if rc is not None:
            if rc != 0:
                break
            # Exiting daemon may still hold flock briefly after closing its
            # socket; pause and re-spawn once its lock is released.
            time.sleep(DAEMON_POLL_INTERVAL_SECONDS)
            if _can_connect(paths.socket_path):
                logger.info("Daemon ready at %s", paths.socket_path)
                return
            proc = _start_daemon_process(cmd, paths.log_path)
            logger.info(
                "Re-spawned daemon pid=%d runtime_dir=%s", proc.pid, paths.runtime_dir
            )
            continue

        time.sleep(DAEMON_POLL_INTERVAL_SECONDS)

    print(
        f"Error: Daemon did not start within {int(DAEMON_START_TIMEOUT_SECONDS)} "
        + f"seconds; see {paths.log_path}",
        file=sys.stderr,
    )
    sys.exit(1)


def ensure_daemon(runtime_dir: str = DEFAULT_RUNTIME_DIR) -> None:
    if _can_connect(get_socket_path(runtime_dir)):
        return
    spawn_daemon(runtime_dir)


def list_sessions(runtime_dir: str = DEFAULT_RUNTIME_DIR) -> list[str]:
    try:
        response = send_command(get_socket_path(runtime_dir), SessionsCommand(id="r1"))
    except OSError:
        return []

    if isinstance(response, ErrorResponse):
        raise RuntimeError(response.error)
    if response.data is None or response.data.sessions is None:
        return []
    return list(response.data.sessions)


def get_profile_path(session: str) -> str:
    return os.path.join(PROFILES_DIR, session)


def list_persistent_sessions() -> list[str]:
    profiles: list[str] = []
    try:
        for name in os.listdir(PROFILES_DIR):
            if os.path.isdir(os.path.join(PROFILES_DIR, name)):
                profiles.append(name)
    except OSError:
        pass
    profiles.sort()
    return profiles


def install_browser(with_deps: bool) -> None:
    print("[camoufox-cli] Downloading browser...", file=sys.stderr)
    from camoufox.pkgman import CamoufoxFetcher

    fetcher = CamoufoxFetcher()
    fetcher.install()
    print("[camoufox-cli] Browser installed.", file=sys.stderr)
    if with_deps:
        _install_system_deps()


_APT_DEPS = [
    "libxcb-shm0",
    "libx11-xcb1",
    "libx11-6",
    "libxcb1",
    "libxext6",
    "libxrandr2",
    "libxcomposite1",
    "libxcursor1",
    "libxdamage1",
    "libxfixes3",
    "libxi6",
    "libgtk-3-0",
    "libpangocairo-1.0-0",
    "libpango-1.0-0",
    "libatk1.0-0",
    "libcairo-gobject2",
    "libcairo2",
    "libgdk-pixbuf-2.0-0",
    "libxrender1",
    "libfreetype6",
    "libfontconfig1",
    "libdbus-1-3",
    "libnss3",
    "libnspr4",
    "libatk-bridge2.0-0",
    "libdrm2",
    "libxkbcommon0",
    "libatspi2.0-0",
    "libcups2",
    "libxshmfence1",
    "libgbm1",
]

_DNF_DEPS = [
    "nss",
    "nspr",
    "atk",
    "at-spi2-atk",
    "cups-libs",
    "libdrm",
    "libXcomposite",
    "libXdamage",
    "libXrandr",
    "mesa-libgbm",
    "pango",
    "alsa-lib",
    "libxkbcommon",
    "libxcb",
    "libX11-xcb",
    "libX11",
    "libXext",
    "libXcursor",
    "libXfixes",
    "libXi",
    "gtk3",
    "cairo-gobject",
]

_YUM_DEPS = [
    "nss",
    "nspr",
    "atk",
    "at-spi2-atk",
    "cups-libs",
    "libdrm",
    "libXcomposite",
    "libXdamage",
    "libXrandr",
    "mesa-libgbm",
    "pango",
    "alsa-lib",
    "libxkbcommon",
]


def _resolve_apt_libasound() -> str:
    """Newer Debian/Ubuntu renamed libasound2 to libasound2t64."""
    result = subprocess.run(
        ["dpkg", "-l", "libasound2t64"],
        capture_output=True,
    )
    return "libasound2t64" if result.returncode == 0 else "libasound2"


def _install_system_deps() -> None:
    import platform
    import shutil

    if platform.system() != "Linux":
        print(
            "[camoufox-cli] System dependencies are only needed on Linux, skipping.",
            file=sys.stderr,
        )
        return

    print("[camoufox-cli] Installing system dependencies...", file=sys.stderr)

    if shutil.which("apt-get"):
        deps = [*_APT_DEPS, _resolve_apt_libasound()]
        _ = subprocess.run(["sudo", "apt-get", "update", "-y"], check=True)
        _ = subprocess.run(["sudo", "apt-get", "install", "-y", *deps], check=True)
    elif shutil.which("dnf"):
        _ = subprocess.run(["sudo", "dnf", "install", "-y", *_DNF_DEPS], check=True)
    elif shutil.which("yum"):
        _ = subprocess.run(["sudo", "yum", "install", "-y", *_YUM_DEPS], check=True)
    else:
        print(
            "[camoufox-cli] Could not detect a supported package manager "
            + "(apt-get, dnf, yum).",
            file=sys.stderr,
        )
        sys.exit(1)

    print("[camoufox-cli] System dependencies installed.", file=sys.stderr)
