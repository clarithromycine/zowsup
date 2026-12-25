"""
Agent-side remote migration endpoints.

POST /api/migrate/export  — tar + base64 the account directory
POST /api/migrate/import  — receive tar + base64, extract to ACCOUNT_PATH

Used by the Router to orchestrate automated bot migration between agents.
"""

from __future__ import annotations

import base64
import io
import logging
import re
import shutil
import tarfile
import tempfile
import zlib
from pathlib import Path

from fastapi import APIRouter, HTTPException, Body

from agent.manager.bot_manager import bot_manager
from conf.constants import SysVar

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/migrate", tags=["migrate"])


def _account_dir(bot_id: str) -> Path:
    # Match account_store's on-disk account names, excluding internal directories.
    if not re.fullmatch(r"[0-9][0-9_]{0,254}", bot_id):
        raise HTTPException(400, "Invalid bot_id")
    root = Path(SysVar.ACCOUNT_PATH).resolve()
    path = root / bot_id
    if path.is_symlink() or path.resolve().parent != root:
        raise HTTPException(400, "Unsafe account path")
    if path.exists() and not path.is_dir():
        raise HTTPException(409, "Account path is not a directory")
    return path


def _check_export_member(member: tarfile.TarInfo) -> tarfile.TarInfo:
    if not (member.isdir() or member.isfile()):
        raise HTTPException(400, "Account contains a link or special file")
    return member


def _unpack(tar: tarfile.TarFile, dest: Path, bot_id: str) -> None:
    # Only create new files and directories. Never apply archive links or metadata.
    for member in tar:
        parts = member.name.split("/")
        if (parts[0] != bot_id or any(part in ("", ".", "..") for part in parts)
                or "\\" in member.name or ":" in member.name):
            raise ValueError("Invalid archive path")
        target = dest.joinpath(*parts)
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
        elif member.isfile() and len(parts) > 1 and member.size >= 0:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
        else:
            raise ValueError("Invalid archive entry")
    if not (dest / bot_id).is_dir():
        raise ValueError("Missing account directory")


@router.post("/export")
async def export_bot(bot_id: str = Body(..., embed=True)):
    """Tar+base64 the bot's account directory. Bot must be stopped first."""
    account_dir = _account_dir(bot_id)
    if not account_dir.exists():
        raise HTTPException(status_code=404, detail=f"Account directory for '{bot_id}' not found")

    # Ensure bot is stopped
    if bot_manager.get_bot_instance(bot_id) is not None:
        raise HTTPException(status_code=409, detail=f"Bot '{bot_id}' is still running, stop first")

    # Detect env from config.json
    env = "android"
    config_path = account_dir / "config.json"
    if config_path.is_file() and not config_path.is_symlink():
        import json
        try:
            cfg = json.loads(config_path.read_text())
            env = cfg.get("os_name", "android")
        except Exception:
            pass

    # Tar the directory
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(str(account_dir), arcname=bot_id, filter=_check_export_member)
    tar_b64 = base64.b64encode(buf.getvalue()).decode()

    logger.info("Exported bot '%s' (env=%s, size=%d bytes)", bot_id, env, len(tar_b64))
    return {"bot_id": bot_id, "env": env, "tar_b64": tar_b64}


@router.post("/import")
async def import_bot(
    bot_id: str = Body(..., embed=True),
    env: str = Body("android"),
    tar_b64: str = Body(..., embed=True),
):
    """Receive a tar+base64 account directory and extract it."""
    account_dir = _account_dir(bot_id)
    if account_dir.exists():
        raise HTTPException(status_code=409, detail="Account already exists")

    try:
        data = base64.b64decode(tar_b64, validate=True)
        with tempfile.TemporaryDirectory(dir=account_dir.parent) as staging:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                _unpack(tar, Path(staging), bot_id)
            if account_dir.exists() or account_dir.is_symlink():
                raise HTTPException(409, "Account already exists")
            staged_account = Path(staging) / bot_id
            staged_account.chmod(0o700)
            staged_account.rename(account_dir)
    except (ValueError, OSError, EOFError, zlib.error, tarfile.TarError) as exc:
        raise HTTPException(400, "Invalid account archive") from exc

    # Register in account store
    from agent.manager.account_store import account_store
    account_store.register(bot_id, env=env)

    logger.info("Imported bot '%s' (env=%s)", bot_id, env)
    return {"bot_id": bot_id, "env": env, "ok": True}


@router.post("/cleanup")
async def cleanup_bot(bot_id: str = Body(..., embed=True)):
    """Delete a bot's account directory and DB entry. Called after successful migration."""
    account_dir = _account_dir(bot_id)

    # Remove from account store
    from agent.manager.account_store import account_store
    account_store.remove(bot_id)

    # Remove account directory
    removed = False
    if account_dir.exists():
        shutil.rmtree(account_dir, ignore_errors=True)
        removed = True

    logger.info("Cleaned up bot '%s' (dir_removed=%s)", bot_id, removed)
    return {"bot_id": bot_id, "cleaned": True}
