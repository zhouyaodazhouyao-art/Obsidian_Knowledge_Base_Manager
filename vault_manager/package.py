"""Read-only validation for full releases and incremental ZIPs."""

from __future__ import annotations

import hashlib
import json
import ntpath
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from zipfile import BadZipFile, ZipFile

MAX_FILES = 20_000
MAX_TOTAL = 1024 * 1024 * 1024
MAX_FILE = 64 * 1024 * 1024
MAX_MANIFEST = 4 * 1024 * 1024
BOM = b"\xef\xbb\xbf"
HASH = re.compile(r"[0-9a-fA-F]{64}")
DEVICE = re.compile(r"(?i:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])")
NUMERIC_VERSION = re.compile(r"v?(\d+(?:\.\d+)*)", re.IGNORECASE)


class VaultError(Exception):
    """An error suitable for presentation to the user."""


def raw_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def release_hash(data: bytes) -> str:
    return raw_hash(data.removeprefix(BOM).replace(b"\r\n", b"\n"))


def path_key(path: str) -> str:
    return path.casefold().upper()


def validate_path(path: str, *, protect_config: bool = True) -> str:
    if not isinstance(path, str) or not path or ntpath.isabs(path) or "\\" in path:
        raise VaultError(f"非法相对路径：{path!r}")
    for part in path.split("/"):
        if (
            not part or part in {".", ".."} or part[-1] in " ."
            or any(ord(c) < 32 or c in '<>:"|?*' or 0xD800 <= ord(c) <= 0xDFFF for c in part)
            or len(part.encode("utf-16-le")) > 510
            or DEVICE.fullmatch(part.split(".")[0].rstrip(" "))
        ):
            raise VaultError(f"非法 Windows 路径：{path!r}")
        if protect_config and part.casefold() == ".obsidian":
            raise VaultError(f"禁止更新 Obsidian 配置：{path}")
    return path


def register_path(index: dict[str, tuple[str, bool]], path: str, directory: bool) -> None:
    prefix = ""
    parts = path.split("/")
    for n, part in enumerate(parts):
        prefix = f"{prefix}/{part}" if prefix else part
        kind = n < len(parts) - 1 or directory
        key = path_key(prefix)
        if index.setdefault(key, (prefix, kind)) != (prefix, kind):
            raise VaultError(f"路径存在大小写冲突或文件与目录重名：{prefix}")


def read_entry(archive: ZipFile, info, limit: int = MAX_FILE) -> bytes:
    if info.file_size > limit:
        raise VaultError(f"ZIP 文件超出大小限制：{info.filename}")
    with archive.open(info) as stream:
        data = stream.read(limit + 1)
    if len(data) != info.file_size or len(data) > limit:
        raise VaultError(f"ZIP 文件大小不一致：{info.filename}")
    return data


@contextmanager
def validated_zip(source: Path):
    try:
        if source.stat().st_size > MAX_TOTAL + 64 * 1024 * 1024:
            raise VaultError("ZIP 压缩文件超出大小限制。")
        with ZipFile(source) as archive:
            index, seen, files = {}, set(), {}
            entries = archive.infolist()
            if len(entries) > MAX_FILES or sum(info.file_size for info in entries) > MAX_TOTAL:
                raise VaultError("ZIP 解压大小或条目数量超出限制。")
            for info in entries:
                directory = info.is_dir()
                path = info.orig_filename
                if path != info.filename or "\x00" in path:
                    raise VaultError("ZIP 文件名含非法字符。")
                path = validate_path(path.removesuffix("/") if directory else path, protect_config=False)
                kind = stat.S_IFMT(info.external_attr >> 16)
                if (
                    kind not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
                    or info.external_attr & 0x400
                    or info.flag_bits & 1
                    or directory and info.file_size
                ):
                    raise VaultError(f"ZIP 含链接、加密文件或特殊条目：{path}")
                if path in seen:
                    raise VaultError(f"ZIP 含重复条目：{path}")
                seen.add(path)
                register_path(index, path, directory)
                if not directory:
                    if info.file_size > MAX_FILE:
                        raise VaultError(f"ZIP 文件超出大小限制：{path}")
                    files[path] = info
            yield archive, files
    except (OSError, BadZipFile, RuntimeError, NotImplementedError, UnicodeError, EOFError) as exc:
        raise VaultError(f"无法读取 ZIP：{exc}") from exc


def validate_version(value) -> str:
    if (
        not isinstance(value, str) or not value or value != value.strip()
        or len(value) > 128 or any(not c.isprintable() for c in value)
    ):
        raise VaultError(f"版本标签无效：{value!r}")
    return value


def version_label(version: str) -> str:
    match = NUMERIC_VERSION.fullmatch(version)
    return match[1] if match else version


def numeric_version(version: str) -> tuple[int, ...] | None:
    match = NUMERIC_VERSION.fullmatch(version)
    return tuple(map(int, match[1].split("."))) if match else None


def check_transition(base: str, target: str) -> bool:
    """Reject equivalent or reverse numeric releases and flag a numeric gap."""
    a, b = numeric_version(base), numeric_version(target)
    if base == target:
        raise VaultError("目标版本与基础版本相同。")
    if a is None or b is None:
        return False
    length = max(len(a), len(b))
    a, b = a + (0,) * (length - len(a)), b + (0,) * (length - len(b))
    if b <= a:
        raise VaultError("目标版本必须高于基础版本。")
    first = next(i for i, (old, new) in enumerate(zip(a, b)) if old != new)
    return b[first] - a[first] > 1 or any(b[first + 1:])


def unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise VaultError(f"Manifest 含重复键：{key}")
        result[key] = value
    return result


@dataclass(frozen=True)
class Entry:
    path: str
    before: str | None
    after: str
    blob: str


@dataclass(frozen=True)
class Package:
    version: str
    base: str
    package_id: str | None
    module: str | None
    published_at: str | None
    version_gap: bool
    entries: tuple[Entry, ...]

    @property
    def fingerprint(self) -> str:
        fields = [self.base, self.version, sorted(
            (e.path, e.before, e.after, e.blob) for e in self.entries
        )]
        return raw_hash(json.dumps(fields, ensure_ascii=False).encode("utf-8"))


def manifest_in_zip(archive, files, *, required=True):
    candidates = [p for p in files if p.split("/")[-1] == "manifest.json" and p.count("/") <= 1]
    if not candidates and not required:
        return None
    if len(candidates) != 1:
        raise VaultError("ZIP 根目录或一层包装目录必须含唯一的 manifest.json。")
    path = candidates[0]
    try:
        manifest = json.loads(
            read_entry(archive, files[path], MAX_MANIFEST).decode("utf-8-sig"),
            object_pairs_hook=unique_json,
        )
    except (ValueError, RecursionError) as exc:
        raise VaultError(f"Manifest JSON 无效：{exc}") from exc
    if not isinstance(manifest, dict):
        raise VaultError("Manifest 必须是 JSON 对象。")
    return path, manifest


def load_package(source: Path, save_blob) -> Package:
    with validated_zip(source) as (archive, files):
        path, manifest = manifest_in_zip(archive, files)
        prefix = path.removesuffix("manifest.json") + "payload/"
        if not isinstance(manifest.get("files"), list) or not manifest["files"]:
            raise VaultError("Manifest 必须声明非空的 files 清单。")
        schema = manifest.get("schema_version", 1)
        if type(schema) is not int or schema != 1:
            raise VaultError(f"不支持的增量包协议版本：{schema!r}")
        base, version = validate_version(manifest.get("base")), validate_version(manifest.get("version"))
        gap = check_transition(base, version)
        optional = {}
        for key in ("package_id", "module", "published_at"):
            value = manifest.get(key)
            optional[key] = validate_version(value) if value is not None else None
        paths, index, entries = set(), {}, []
        for item in manifest["files"]:
            if not isinstance(item, dict) or not {"path", "before", "after"} <= item.keys():
                raise VaultError("每项文件必须声明 path、before 和 after。")
            name = validate_path(item["path"])
            before, after = item["before"], item["after"]
            if (
                (before is not None and (not isinstance(before, str) or not HASH.fullmatch(before)))
                or not isinstance(after, str) or not HASH.fullmatch(after)
            ):
                raise VaultError(f"Manifest SHA-256 格式错误：{name}")
            if name in paths:
                raise VaultError(f"Manifest 含重复文件：{name}")
            paths.add(name)
            register_path(index, name, False)
            if prefix + name not in files:
                raise VaultError(f"校验失败，payload 缺少文件：{name}")
            data = read_entry(archive, files[prefix + name])
            if release_hash(data) != after.lower():
                raise VaultError(f"校验失败，payload SHA-256 不匹配：{name}")
            entries.append(Entry(name, before.lower() if before is not None else None, after.lower(), save_blob(data)))
        extra = set(p.removeprefix(prefix) for p in files if p.startswith(prefix)) - paths
        if extra:
            raise VaultError(f"payload 含 Manifest 未声明的文件：{min(extra)}")
        return Package(version, base, version_gap=gap, entries=tuple(entries), **optional)


def baseline_files(source: Path, prefix: str | None = None):
    with validated_zip(source) as (archive, files):
        if prefix is None:
            tops = {p.split("/")[0] for p in files}
            wrap = len(tops) == 1 and all("/" in p for p in files)
            prefix = next(iter(tops)) if wrap and next(iter(tops)).casefold() != ".obsidian" else ""
        if prefix:
            prefix = validate_path(prefix) + "/"
        emitted = False
        for path, info in files.items():
            if path.startswith(prefix):
                name = path.removeprefix(prefix)
                if ".obsidian" in name.casefold().split("/"):
                    continue
                emitted = True
                yield validate_path(name), read_entry(archive, info)
        if not emitted:
            raise VaultError("完整 ZIP 所选目录没有可导入的知识库文件。")
