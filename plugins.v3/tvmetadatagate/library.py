"""Resolve and refresh only library items confirmed by MoviePilot transfer history."""
from __future__ import annotations

from pathlib import Path, PurePosixPath


def target_path(value: str, root: str, storage: str) -> PurePosixPath | None:
    """Reject targets outside the saved library, including local symlink escapes."""
    path = PurePosixPath(value)
    parent = PurePosixPath(root)
    if not path.is_absolute() or not parent.is_absolute() or ".." in (*path.parts, *parent.parts):
        return None
    if path == parent or not path.is_relative_to(parent):
        return None
    if storage == "local":
        try:
            resolved = Path(path).resolve()
            base = Path(parent).resolve()
        except (OSError, RuntimeError):
            return None
        if resolved == base or not resolved.is_relative_to(base):
            return None
    return path

