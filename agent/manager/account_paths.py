"""Filesystem boundaries for account migration and removal."""

import re
from pathlib import Path

from conf.constants import SysVar


def account_directory(bot_id: str) -> Path:
    """Return a direct account child, allowing a missing directory for orphan cleanup."""
    if not isinstance(bot_id, str) or not re.fullmatch(r"[0-9][0-9_]{0,254}", bot_id):
        raise ValueError("Invalid bot_id")
    root = Path(SysVar.ACCOUNT_PATH).resolve()
    path = root / bot_id
    if path.is_symlink() or path.resolve().parent != root:
        raise ValueError("Unsafe account path")
    if path.exists() and not path.is_dir():
        raise NotADirectoryError("Account path is not a directory")
    return path
