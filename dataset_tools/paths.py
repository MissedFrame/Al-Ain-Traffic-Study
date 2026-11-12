"""Read-only, portable path validation for private dataset artifacts."""

from __future__ import annotations

import os
import stat
from pathlib import Path, PureWindowsPath


_WINDOWS_FORBIDDEN = set('<>:"|?*')
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_REPARSE_POINT = 0x0400


def _is_reparse_point(path: Path) -> bool:
    """Return true for symlinks and Windows reparse-point directories/files."""
    try:
        info = path.lstat()
    except OSError:
        raise
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    if attributes & _REPARSE_POINT:
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction()) if is_junction is not None else False


def _validate_relative_path(relative: str) -> tuple[str, ...]:
    if not isinstance(relative, str) or not relative:
        raise ValueError("Dataset paths must be non-empty relative POSIX paths")
    if len(relative) > 1024:
        raise ValueError("Dataset paths must not exceed 1024 characters")
    if "\\" in relative or "\x00" in relative:
        raise ValueError("Dataset paths must use forward slashes and contain no NUL")
    if relative.startswith("/") or relative.endswith("/"):
        raise ValueError("Dataset paths must be normalized relative file paths")

    parts = tuple(relative.split("/"))
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Dataset paths cannot contain empty, dot, or parent segments")

    for part in parts:
        if len(part) > 255:
            raise ValueError("Dataset path segments must not exceed 255 characters")
        if part[-1] in {".", " "}:
            raise ValueError("Dataset path segments cannot end in a dot or space")
        if any(ord(character) < 32 or ord(character) == 127 or character in _WINDOWS_FORBIDDEN for character in part):
            raise ValueError("Dataset path segment contains a control or Windows-reserved character")
        device_name = part.split(".", 1)[0].upper()
        if device_name in _WINDOWS_RESERVED or PureWindowsPath(part).is_reserved():
            raise ValueError("Dataset path segment uses a reserved Windows device name")

    return parts


def _absolute_path_without_reparse(path: Path) -> Path:
    absolute = Path(os.path.abspath(os.fspath(path)))
    anchor = Path(absolute.anchor)
    current = anchor
    try:
        if _is_reparse_point(current):
            raise ValueError("Dataset root cannot be a symlink or reparse point")
    except OSError as exc:
        raise ValueError("Dataset root is inaccessible") from exc

    for part in absolute.parts[1:]:
        current = current / part
        try:
            if _is_reparse_point(current):
                raise ValueError("Dataset root cannot contain symlink or reparse-point segments")
        except FileNotFoundError:
            raise ValueError("Dataset root does not exist") from None
        except OSError as exc:
            raise ValueError("Dataset root is inaccessible") from exc

    try:
        resolved = absolute.resolve(strict=True)
    except OSError as exc:
        raise ValueError("Dataset root does not exist or cannot be resolved") from exc
    if not resolved.is_dir():
        raise ValueError("Dataset root must be a directory")
    return resolved


def safe_file(root: Path, relative: str) -> Path:
    """Resolve an existing regular file safely beneath ``root``.

    ``relative`` must be a normalized POSIX-style relative path. Every segment,
    including the root and final file, is checked without following symlinks or
    Windows junction/reparse points. Missing files raise ``FileNotFoundError``;
    unsafe, non-regular, or escaping paths raise ``ValueError``.
    """
    parts = _validate_relative_path(relative)
    resolved_root = _absolute_path_without_reparse(Path(root))
    candidate = resolved_root

    for index, part in enumerate(parts):
        candidate = candidate / part
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError("Dataset file path is inaccessible") from exc

        if _is_reparse_point(candidate):
            raise ValueError("Dataset file path cannot contain symlinks or reparse points")
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise ValueError("Dataset file path has a non-directory parent segment")
        if index == len(parts) - 1 and not stat.S_ISREG(info.st_mode):
            raise ValueError("Dataset artifact must be a regular file")

    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ValueError("Dataset file path cannot be resolved") from exc
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError("Dataset file path escapes the dataset root") from exc
    return resolved
