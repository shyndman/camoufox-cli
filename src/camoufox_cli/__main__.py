"""Entry point: python -m camoufox_cli"""

import argparse
import logging
import os
import sys

from .server import DaemonServer
from .types import DEFAULT_IDLE_TIMEOUT, DEFAULT_RUNTIME_DIR

logger = logging.getLogger(__name__)


class _Args(argparse.Namespace):
    """Typed view of the daemon's parsed CLI args.

    Defaults mirror the ``add_argument`` defaults below; argparse overwrites
    them from the command line.
    """

    runtime_dir: str = DEFAULT_RUNTIME_DIR
    timeout: float = float(DEFAULT_IDLE_TIMEOUT)


def main() -> None:
    parser = argparse.ArgumentParser(description="camoufox-cli daemon server")
    _ = parser.add_argument(
        "--runtime-dir",
        default=DEFAULT_RUNTIME_DIR,
        help="Runtime directory for daemon socket, pid, lock, and log files",
    )
    _ = parser.add_argument(
        "--timeout",
        type=float,
        default=float(DEFAULT_IDLE_TIMEOUT),
        help="Idle timeout in seconds when no Browser has launched",
    )
    args = parser.parse_args(namespace=_Args())

    logging.basicConfig(
        level=logging.INFO,
        format="[camoufox-cli] %(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    server = DaemonServer(
        runtime_dir=args.runtime_dir,
        default_timeout_s=args.timeout,
    )

    logger.info(
        "Starting daemon pid=%d runtime_dir=%s default_timeout_s=%ss",
        os.getpid(),
        args.runtime_dir,
        args.timeout,
    )
    server.start()


if __name__ == "__main__":
    main()
