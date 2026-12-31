"""Content-addressed document storage for the knowledge pipeline."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from app.config import Settings


def storage_key(sha256: str) -> str:
    return f"{sha256[:2]}/{sha256}"


def store_document(settings: Settings, sha256: str, data: bytes) -> str:
    """Store bytes once per sha256. Atomic replace means workers never read a partial file."""
    key = storage_key(sha256)
    root = Path(settings.knowledge_storage_dir)
    target = root / key
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        return key
    handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=".upload-")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return key


def read_document(settings: Settings, key: str) -> bytes:
    path = Path(settings.knowledge_storage_dir) / key
    return path.read_bytes()


def delete_document(settings: Settings, key: str) -> None:
    path = Path(settings.knowledge_storage_dir) / key
    path.unlink(missing_ok=True)
