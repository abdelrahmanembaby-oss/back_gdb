"""Safe ZIP extraction helpers for structured geospatial containers."""

from __future__ import annotations

import os
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from app.core.execution.base import DataValidationError


MAX_ZIP_ENTRIES = int(os.getenv("STRUCTURED_CONTAINER_ZIP_MAX_ENTRIES", "20000"))
MAX_ZIP_UNCOMPRESSED_BYTES = int(
    os.getenv("STRUCTURED_CONTAINER_ZIP_MAX_UNCOMPRESSED_BYTES", str(20 * 1024 * 1024 * 1024))
)
MAX_ZIP_COMPRESSION_RATIO = float(os.getenv("STRUCTURED_CONTAINER_ZIP_MAX_COMPRESSION_RATIO", "100"))
MIN_ZIP_RATIO_CHECK_BYTES = int(os.getenv("STRUCTURED_CONTAINER_ZIP_MIN_RATIO_CHECK_BYTES", str(1024 * 1024)))

BLOCKED_EXTENSIONS = {
    ".bat", ".cmd", ".com", ".dll", ".exe", ".js", ".jse", ".msi", ".ps1",
    ".scr", ".sh", ".vbe", ".vbs", ".wsf",
}
NESTED_ARCHIVE_EXTENSIONS = {
    ".7z", ".bz2", ".gz", ".rar", ".tar", ".tgz", ".xz", ".zip",
}


@dataclass(frozen=True)
class SafeZipExtraction:
    root_path: Path
    entry_count: int
    uncompressed_bytes: int


def extract_single_container_dir(
    zip_path: Path,
    destination_dir: Path,
    *,
    required_suffix: str,
) -> SafeZipExtraction:
    """Extract one container directory from a ZIP after structural validation."""
    required_suffix = required_suffix.lower()
    destination_dir.mkdir(parents=True, exist_ok=True)

    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise DataValidationError("The uploaded ZIP is invalid or corrupt.") from exc

    with zf:
        infos = zf.infolist()
        if not infos:
            raise DataValidationError("The uploaded ZIP is empty.")
        if len(infos) > MAX_ZIP_ENTRIES:
            raise DataValidationError("The uploaded ZIP contains too many files.")

        total_uncompressed = 0
        root_candidates: set[PurePosixPath] = set()
        normalized: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []

        for info in infos:
            path = _normalize_member_path(info.filename)
            if path is None:
                continue
            _validate_member(info, path)
            total_uncompressed += int(info.file_size or 0)
            if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise DataValidationError("The uploaded ZIP expands beyond the allowed size.")

            for idx, part in enumerate(path.parts):
                if part.lower().endswith(required_suffix):
                    root_candidates.add(PurePosixPath(*path.parts[: idx + 1]))
                    break
            normalized.append((info, path))

        if len(root_candidates) != 1:
            raise DataValidationError(
                f"The ZIP must contain exactly one {required_suffix} folder."
            )

        root = next(iter(root_candidates))
        has_container_child = False
        for info, path in normalized:
            if path == root and not info.is_dir():
                raise DataValidationError(
                    f"The ZIP must contain a {required_suffix} folder, not a file."
                )
            if path == root:
                continue
            if _is_relative_to(path, root):
                has_container_child = True
            is_allowed_ancestor_dir = info.is_dir() and _is_relative_to(root, path)
            if not _is_relative_to(path, root) and not is_allowed_ancestor_dir:
                raise DataValidationError(
                    f"The ZIP contains files outside the {required_suffix} folder."
                )
        if not has_container_child:
            raise DataValidationError(f"The {required_suffix} folder is empty.")

        for info, path in normalized:
            target = (destination_dir / Path(*path.parts)).resolve()
            if not _is_path_inside(target, destination_dir.resolve()):
                raise DataValidationError("The ZIP contains an unsafe file path.")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)

    return SafeZipExtraction(
        root_path=destination_dir / Path(*root.parts),
        entry_count=len(normalized),
        uncompressed_bytes=total_uncompressed,
    )


def _normalize_member_path(name: str) -> PurePosixPath | None:
    cleaned = name.replace("\\", "/").strip()
    if not cleaned:
        return None
    if "\x00" in cleaned:
        raise DataValidationError("The ZIP contains an invalid file name.")
    posix = PurePosixPath(cleaned)
    windows = PureWindowsPath(cleaned)
    if posix.is_absolute() or windows.is_absolute() or windows.drive:
        raise DataValidationError("The ZIP contains an absolute file path.")
    if any(part in {"", ".", ".."} for part in posix.parts):
        raise DataValidationError("The ZIP contains an unsafe relative file path.")
    return posix


def _validate_member(info: zipfile.ZipInfo, path: PurePosixPath) -> None:
    if info.flag_bits & 0x1:
        raise DataValidationError("Encrypted ZIP files are not supported.")

    mode = (info.external_attr >> 16) & 0o170000
    if mode and (stat.S_ISLNK(mode) or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))):
        raise DataValidationError("The ZIP contains unsupported link or device entries.")

    suffix = Path(path.name).suffix.lower()
    if suffix in BLOCKED_EXTENSIONS:
        raise DataValidationError("The ZIP contains executable or script files.")
    if suffix in NESTED_ARCHIVE_EXTENSIONS:
        raise DataValidationError("Nested archives inside container uploads are not supported.")

    compressed = max(int(info.compress_size or 0), 1)
    uncompressed = int(info.file_size or 0)
    if uncompressed >= MIN_ZIP_RATIO_CHECK_BYTES and uncompressed / compressed > MAX_ZIP_COMPRESSION_RATIO:
        raise DataValidationError("The ZIP compression ratio is too high.")


def _is_relative_to(path: PurePosixPath, parent: PurePosixPath) -> bool:
    return path.parts[: len(parent.parts)] == parent.parts


def _is_path_inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False
