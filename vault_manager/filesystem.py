"""Guarded Vault access and same-directory atomic replacement."""

from __future__ import annotations

import errno
import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .package import MAX_FILE, VaultError, path_key, raw_hash, validate_path

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    handle_info = kernel32.GetFileInformationByHandleEx
    handle_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    move_file = kernel32.MoveFileExW
    move_file.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    invalid_handle = ctypes.c_void_p(-1).value


def windows_handle(path: Path, access: int, *, directory: bool):
    # Open the entry itself and deny renames while this handle is held.
    flags = 0x00200000 | (0x02000000 if directory else 0)
    handle = create_file(str(path), access, 3, None, 3, flags, None)
    if handle == invalid_handle:
        raise ctypes.WinError(ctypes.get_last_error())
    attributes_and_tag = (wintypes.DWORD * 2)()
    if not handle_info(handle, 9, attributes_and_tag, ctypes.sizeof(attributes_and_tag)):
        error = ctypes.get_last_error()
        close_handle(handle)
        raise ctypes.WinError(error)
    attributes = attributes_and_tag[0]
    if attributes & 0x400 or bool(attributes & 0x10) != directory:
        close_handle(handle)
        raise VaultError(f"路径为链接、重解析点或类型不匹配：{path}")
    return handle


def check_entry(path: Path, *, directory: bool):
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
        or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        or (not directory and info.st_nlink != 1)
    ):
        raise VaultError(f"路径为链接、重解析点或类型不匹配：{path}")
    return info


@contextmanager
def guard_directory(path: Path):
    check_entry(path, directory=True)
    if os.name == "nt":
        handle = windows_handle(path, 0x80, directory=True)
        try:
            yield
        finally:
            close_handle(handle)
    else:
        yield


@contextmanager
def guard_root(root: Path):
    with ExitStack() as guards:
        for parent in (*reversed(root.parents), root):
            guards.enter_context(guard_directory(parent))
        yield


def checked_child(parent: Path, name: str) -> Path:
    candidate = parent / name
    with os.scandir(parent) as entries:
        matches = [entry.name for entry in entries if path_key(entry.name) == path_key(name)]
    if matches == [name]:
        return candidate
    if matches:
        raise VaultError(f"磁盘文件名存在大小写冲突：{candidate}")
    # Windows can also resolve a DOS short-name alias with a different spelling.
    try:
        candidate.lstat()
    except FileNotFoundError:
        return candidate
    raise VaultError(f"拒绝文件名别名：{candidate}")


@contextmanager
def checked_path(root: Path, relative: str):
    parts = validate_path(relative).split("/")
    with ExitStack() as guards:
        parent = root
        for i, part in enumerate(parts[:-1]):
            child = checked_child(parent, part)
            try:
                guards.enter_context(guard_directory(child))
            except FileNotFoundError:
                yield None
                return
            parent = child
        yield checked_child(parent, parts[-1])


def read_file(path: Path) -> bytes | None:
    try:
        check_entry(path, directory=False)
        if os.name == "nt":
            handle = windows_handle(path, 0x80000000, directory=False)
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            except OSError:
                close_handle(handle)
                raise
        else:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) not in (2, 3):
            raise
        return None
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > MAX_FILE:
            raise VaultError(f"文件经检查不可读或超过大小限制：{path}")
        data = stream.read(MAX_FILE + 1)
        after = os.fstat(stream.fileno())
        if (len(data), before.st_size, before.st_mtime_ns) != (after.st_size, after.st_size, after.st_mtime_ns):
            raise VaultError(f"文件正在被其他程序修改：{path}")
        return data


def read_vault(root: Path, relative: str) -> bytes | None:
    with checked_path(root, relative) as path:
        return read_file(path) if path is not None else None


def ensure_parents(root: Path, relative: str, record) -> None:
    parts = validate_path(relative).split("/")[:-1]
    with ExitStack() as guards:
        parent = root
        for i, part in enumerate(parts):
            child = checked_child(parent, part)
            try:
                guards.enter_context(guard_directory(child))
            except FileNotFoundError:
                record("/".join(parts[:i + 1]))
                child.mkdir()
                sync_directory(parent)
                guards.enter_context(guard_directory(child))
            parent = child


def digest(data: bytes | None) -> str | None:
    return raw_hash(data) if data is not None else None


def sync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def replace_file(path: Path, temp: Path, data: bytes | None, expected: str | None) -> None:
    if data is not None:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    if digest(read_file(path)) != expected:
        raise VaultError(f"写入前文件已变化：{path}")
    if data is None:
        path.unlink()
    elif os.name == "nt":
        if not move_file(str(temp), str(path), 0x8 | (0x1 if expected is not None else 0)):
            raise ctypes.WinError(ctypes.get_last_error())
    elif expected is None:
        os.link(temp, path, follow_symlinks=False)
        temp.unlink()
    else:
        os.replace(temp, path)
    sync_directory(path.parent)


def remove_if_empty(path: Path) -> None:
    try:
        check_entry(path, directory=True)
        path.rmdir()
        sync_directory(path.parent)
    except FileNotFoundError:
        pass
    except OSError as exc:
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST) and getattr(exc, "winerror", None) != 145:
            raise
