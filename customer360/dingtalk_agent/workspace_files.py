"""Bounded file access for trusted transfers into an untrusted model workspace."""

from __future__ import annotations

import os
import re
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator


class WorkspaceFileError(ValueError):
    pass


def safe_filename(name: str) -> str:
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "_", name).strip(" .")
    if not name:
        name = "attachment"
    # Leave room for the collision-resistant suffix on common filesystems.
    while len(name.encode("utf-8")) > 180:
        stem, suffix = os.path.splitext(name)
        name = stem[:-1] + suffix if len(stem) > 1 else name[:-1]
    return name


@contextmanager
def workspace_directory(
    root: Path, parts: tuple[str, ...] = (), *, create: bool = False
) -> Iterator[int]:
    """Walk directory descriptors without following model-created symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(root, flags)
    except OSError:
        raise WorkspaceFileError("Workspace is unavailable or unsafe.") from None
    try:
        for part in parts:
            if part in {"", ".", ".."} or "/" in part or "\\" in part:
                raise WorkspaceFileError("Invalid workspace directory.")
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    except OSError:
        raise WorkspaceFileError("Workspace path is unavailable or unsafe.") from None
    finally:
        os.close(fd)


def store_attachment(
    root: Path, folder: tuple[str, ...], name: str, source: BinaryIO, *, max_bytes: int
) -> Path:
    name = safe_filename(name)
    stem, suffix = os.path.splitext(name)
    unique = uuid.uuid4().hex[:12]
    final = f"{stem}-{unique}{suffix}"
    temporary = f".incoming-{uuid.uuid4().hex}.part"
    with workspace_directory(root, folder, create=True) as directory:
        try:
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            with os.fdopen(fd, "wb") as output:
                size = 0
                while chunk := source.read(min(65536, max_bytes - size + 1)):
                    size += len(chunk)
                    if size > max_bytes:
                        raise WorkspaceFileError(
                            f"Attachment exceeds the {max_bytes // 1048576} MiB transfer limit."
                        )
                    output.write(chunk)
                if not size:
                    raise WorkspaceFileError("Attachment is empty.")
                output.flush()
                os.fsync(output.fileno())
            # The UUID filename does not overwrite an earlier upload with the same name.
            os.link(
                temporary,
                final,
                src_dir_fd=directory,
                dst_dir_fd=directory,
                follow_symlinks=False,
            )
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
    return root.joinpath(*folder, final)


def write_workspace_file(root: Path, path: str, content: bytes) -> Path:
    """Trusted write of a platform-assembled artifact at a fixed path.

    Never follows symlinks and never overwrites: an existing final name raises
    FileExistsError so callers verify the persisted bytes instead of replacing
    them. The write is atomic (temporary file + hard-link publish).
    """
    candidate = Path(path)
    if candidate.is_absolute() or not candidate.parts or any(
        p in {".", ".."} for p in candidate.parts
    ):
        raise WorkspaceFileError("Artifact path must be inside the assigned workspace.")
    if not content:
        raise WorkspaceFileError("Artifact is empty.")
    temporary = f".artifact-{uuid.uuid4().hex}.part"
    with workspace_directory(root, candidate.parts[:-1], create=True) as directory:
        try:
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            with os.fdopen(fd, "wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.link(
                temporary,
                candidate.name,
                src_dir_fd=directory,
                dst_dir_fd=directory,
                follow_symlinks=False,
            )
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
    return root / candidate


def read_workspace_file(root: Path, path: str, *, max_bytes: int) -> tuple[Path, bytes]:
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(root)
        except ValueError:
            raise WorkspaceFileError(
                "File must be inside the assigned workspace."
            ) from None
    if not candidate.parts or any(p in {".", ".."} for p in candidate.parts):
        raise WorkspaceFileError("File must be inside the assigned workspace.")
    with workspace_directory(root, candidate.parts[:-1]) as directory:
        try:
            fd = os.open(
                candidate.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
            with os.fdopen(fd, "rb") as source:
                before = os.fstat(source.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise WorkspaceFileError(
                        "Only regular workspace files without hard links can be sent."
                    )
                if before.st_size > max_bytes:
                    raise WorkspaceFileError(
                        f"File exceeds the {max_bytes // 1048576} MiB transfer limit."
                    )
                content = source.read(max_bytes + 1)
                after = os.fstat(source.fileno())
                if len(content) > max_bytes or (
                    before.st_size,
                    before.st_mtime_ns,
                    before.st_ctime_ns,
                ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    raise WorkspaceFileError(
                        "File changed during reading; finish writing before sending it."
                    )
                if not content:
                    raise WorkspaceFileError("Cannot send an empty file.")
        except OSError:
            raise WorkspaceFileError(
                "File is unavailable or unsafe; use a regular file in the assigned workspace."
            ) from None
    return root / candidate, content
