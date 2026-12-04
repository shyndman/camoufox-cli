"""Filesystem identity and ownership helpers for runtime files."""

from __future__ import annotations

import contextlib
import logging
import os
from typing import NamedTuple

logger = logging.getLogger(__name__)


class FileIdentity(NamedTuple):
    """Device and inode pair uniquely identifying an on-disk file."""

    dev: int
    ino: int


def file_identity(path: str) -> FileIdentity | None:
    """Return ``(dev, ino)`` for ``path``, or ``None`` if the path is missing."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return FileIdentity(dev=st.st_dev, ino=st.st_ino)


def unlink_if_owned(path: str, owned_identity: FileIdentity | None) -> None:
    """Unlink ``path`` only when its current inode matches ``owned_identity``."""
    if owned_identity is None:
        return
    if file_identity(path) == owned_identity:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
            logger.debug("Unlinked owned runtime file %s", path)
