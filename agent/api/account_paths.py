"""Translate account path validation errors into API responses."""

from pathlib import Path

from fastapi import HTTPException

from agent.manager.account_paths import account_directory


def checked_account_dir(bot_id: str) -> Path:
    try:
        return account_directory(bot_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except NotADirectoryError as exc:
        raise HTTPException(409, str(exc)) from exc
