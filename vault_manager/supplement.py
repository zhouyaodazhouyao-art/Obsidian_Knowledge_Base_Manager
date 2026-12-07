"""Preview additive Markdown knowledge imports against the current Vault."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher

from .filesystem import digest, read_vault
from .package import (
    BOM, HASH, MAX_FILE, VaultError, raw_hash, read_entry, register_path,
    release_hash, validate_path,
)
from .storage import read_blob, save_blob

MAX_POINTS = 3_000
MAX_VAULT_POINTS = 120_000
MAX_VAULT_BYTES = 128 * 1024 * 1024
HEADING = re.compile(r"^ {0,3}#{1,6}\s+\S")
ITEM = re.compile(r"^ {0,3}(?:[-+*]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
SENTENCE = re.compile(r"(?<=[。！？；])\s*|(?<=[.!?;])\s+")
FENCE = re.compile(r"^ {0,3}([\x60~])\1{2,}")
DECIMAL_TEXT = str.maketrans("零一二三四五六七八九两", "01234567892")
LABELS = {"new": "新增", "duplicate": "重复跳过", "review": "疑似重复或冲突"}


@dataclass(frozen=True)
class Point:
    path: str
    headings: tuple[str, ...]
    text: str


@dataclass(frozen=True)
class Result:
    id: int
    point: Point
    status: str
    match: Point | None = None


@dataclass(frozen=True)
class Review:
    action: str
    text: str = ""


@dataclass(frozen=True)
class SupplementPreview:
    fingerprint: str
    source: str
    points: tuple[Result, ...]
    unreadable: tuple[str, ...]
    target_hashes: dict[str, str | None]
    token: str


def validate_markdown(path):
    path = validate_path(path)
    if not path.lower().endswith(".md"):
        raise VaultError(f"知识补充包只接受 UTF-8 Markdown：{path}")
    return path


def markdown_text(data, path):
    try:
        return data.decode("utf-8-sig")
    except UnicodeError as exc:
        raise VaultError(f"Markdown 不是 UTF-8：{path}") from exc


def load_inputs(archive, files, manifest_info, db):
    """Return the Markdown paths and store only verified Markdown payloads."""
    paths = {}
    if manifest_info is None:
        for path in files:
            if path.lower().endswith(".md"):
                paths[validate_markdown(path)] = (path, None)
    else:
        manifest_path, manifest = manifest_info
        prefix = manifest_path.removesuffix("manifest.json") + "payload/"
        if type(manifest.get("schema_version", 1)) is not int or manifest.get("schema_version", 1) != 1:
            raise VaultError("不支持的知识补充包协议版本。")
        if not isinstance(manifest.get("files"), list) or not manifest["files"]:
            raise VaultError("知识补充包清单必须声明非空的 files。")
        for item in manifest["files"]:
            if not isinstance(item, dict) or "path" not in item:
                raise VaultError("知识补充包的每项文件须声明 path。")
            path = validate_markdown(item["path"])
            if path in paths:
                raise VaultError(f"Manifest 含重复文件：{path}")
            expected = item.get("after")
            if expected is not None and (not isinstance(expected, str) or not HASH.fullmatch(expected)):
                raise VaultError(f"Manifest SHA-256 格式错误：{path}")
            if prefix + path not in files:
                raise VaultError(f"payload 缺少文件：{path}")
            paths[path] = (prefix + path, expected)
        if {p.removeprefix(prefix) for p in files if p.startswith(prefix)} != set(paths):
            raise VaultError("payload 含 Manifest 未声明的文件。")
    if not paths:
        raise VaultError("ZIP 没有可导入的 Markdown 文件。")
    if sum(files[member].file_size for member, _ in paths.values()) > 32 * 1024 * 1024:
        raise VaultError("补充包的 Markdown 总大小超出 32 MiB，请拆分 ZIP。")
    entries = {}
    for path, (member, expected) in sorted(paths.items()):
        data = read_entry(archive, files[member])
        if expected is not None and release_hash(data) != expected.lower():
            raise VaultError(f"payload SHA-256 不匹配：{path}")
        markdown_text(data, path)
        entries[path] = save_blob(db, data)
    return entries


def source_json(entries):
    return json.dumps(entries, ensure_ascii=False, sort_keys=True)


def load_staged(db, fingerprint):
    row = db.execute("SELECT * FROM supplement_packages WHERE fingerprint = ?", (fingerprint,)).fetchone()
    if row is None:
        raise VaultError("找不到已导入的知识补充包。")
    return row["source"], json.loads(row["entries"])


def split_points(path, text):
    """Use Markdown structure and complete sentences as reviewable units."""
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() in {"---", "..."}), None)
        if end is not None:
            lines = lines[end + 1:]
    headings, block = [], []
    fence = None

    def flush():
        if not block:
            return
        content = "\n".join(block).strip()
        block.clear()
        if not content:
            return
        # Keep fenced code, tables, quotations and indented blocks together.
        if FENCE.match(content) or any(line.startswith(("|", ">", "    ", "\t")) for line in content.splitlines()):
            yield Point(path, tuple(headings), content)
            return
        for sentence in SENTENCE.split(content):
            if sentence := sentence.strip():
                yield Point(path, tuple(headings), sentence)

    for line in lines:
        marker = FENCE.match(line)
        if fence:
            block.append(line)
            if marker and marker[0].strip()[0] == fence[0] and len(marker[0].strip()) >= len(fence):
                fence = None
                yield from flush()
        elif marker:
            yield from flush()
            fence = marker[0].strip()
            block.append(line)
        elif HEADING.match(line):
            yield from flush()
            heading = line.strip()
            level = heading.index(" ")
            while headings and headings[-1].index(" ") >= level:
                headings.pop()
            headings.append(heading)
        elif not line.strip():
            yield from flush()
        elif ITEM.match(line):
            yield from flush()
            block.append(ITEM.sub("", line, count=1))
        elif line.strip() not in {"---", "***", "___"}:
            block.append(line)
    yield from flush()


def exact_key(text):
    if FENCE.match(text):
        return text.strip()
    # Formatting and terminal full stops do not distinguish a fact.
    text = re.sub(r"\*\*([^*\n]+)\*\*|__([^_\n]+)__", lambda m: m[1] or m[2], text)
    return re.sub(r"\s+", " ", text).strip().rstrip("。.")


def search_key(text):
    folded = unicodedata.normalize("NFKC", exact_key(text)).casefold().translate(DECIMAL_TEXT)
    return "".join(char for char in folded if char.isalnum())[:600]


def grams(key):
    return {key[i:i + 2] for i in range(len(key) - 1)}


class PointIndex:
    def __init__(self):
        self.exact = {}
        self.rows = []
        self.postings = defaultdict(list)

    def add(self, point):
        if self.exact.setdefault(exact_key(point.text), point) is not point:
            return
        key = search_key(point.text)
        if FENCE.match(point.text) or len(key) < 4:
            return
        index = len(self.rows)
        features = grams(key)
        self.rows.append((point, key, features))
        for term in features:
            self.postings[term].append(index)

    def match(self, point):
        exact = self.exact.get(exact_key(point.text))
        if exact:
            return "duplicate", exact
        key = search_key(point.text)
        if FENCE.match(point.text) or len(key) < 4:
            return "new", None
        features = grams(key)
        postings = [self.postings[term] for term in sorted(features) if 0 < len(self.postings.get(term, ())) <= 600]
        shortlist = Counter(index for posting in sorted(postings, key=len)[:28] for index in posting)
        best, score = None, 0.0
        for index, overlap in shortlist.most_common(24):
            if overlap < 2:
                continue
            candidate, other, other_features = self.rows[index]
            shared = len(features & other_features)
            containment = shared / min(len(features), len(other_features))
            similarity = SequenceMatcher(None, key, other, autojunk=False).ratio()
            if (similarity >= 0.60 or shared >= 3 and containment >= 0.50) and similarity + containment > score:
                best, score = candidate, similarity + containment
        return ("review", best) if best else ("new", None)


def preview(db, vault, fingerprint, source, entries, local_paths):
    index, unreadable = PointIndex(), []
    total_bytes = total_points = 0
    for path in sorted(local_paths):
        try:
            data = read_vault(vault, path)
            if data is None:
                raise VaultError(f"文件已变化：{path}")
            text = markdown_text(data, path)
        except (OSError, VaultError):
            unreadable.append(path)
            continue
        total_bytes += len(data)
        if total_bytes > MAX_VAULT_BYTES:
            raise VaultError("本地 Markdown 总大小超出知识点扫描限制。")
        for point in split_points(path, text):
            total_points += 1
            if total_points > MAX_VAULT_POINTS:
                raise VaultError("本地知识点数量超出扫描限制。")
            index.add(point)
    results, targets, path_index = [], {}, {}
    for path, blob in sorted(entries.items()):
        register_path(path_index, path, False)
        existing = read_vault(vault, path)
        if existing is not None:
            markdown_text(existing, path)
        targets[path] = digest(existing)
        for point in split_points(path, markdown_text(read_blob(db, blob), path)):
            if len(results) >= MAX_POINTS:
                raise VaultError("补充包的知识点过多，请拆分 ZIP。")
            status, match = index.match(point)
            results.append(Result(len(results) + 1, point, status, match))
            if status != "duplicate":
                index.add(point)
    if not results:
        raise VaultError("补充包没有可预览的知识点。")
    token_data = [fingerprint, [asdict(result) for result in results], unreadable, targets]
    token = raw_hash(json.dumps(token_data, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return SupplementPreview(fingerprint, source, tuple(results), tuple(unreadable), targets, token)


def file_changes(db, vault, checked, decisions):
    valid = {result.id for result in checked.points if result.status != "duplicate"}
    if not decisions.keys() <= valid:
        raise VaultError("知识点选择与当前预览不一致。")
    groups = defaultdict(list)
    selected_keys = set()
    for result in checked.points:
        if result.status == "duplicate":
            continue
        choice = decisions.get(result.id)
        if choice is None:
            if result.status == "review":
                raise VaultError(f"请先确认疑似重复或冲突的知识点 #{result.id}。")
            choice = Review("include")
        if choice.action == "skip":
            continue
        if choice.action == "edit" and choice.text.strip():
            text = choice.text.strip()
        elif choice.action == "include":
            text = result.point.text
        else:
            raise VaultError(f"知识点 #{result.id} 的处理方式无效。")
        key = exact_key(text)
        if key not in selected_keys:
            groups[result.point.path].append(Point(result.point.path, result.point.headings, text))
            selected_keys.add(key)
    records = []
    for path, points in groups.items():
        before = read_vault(vault, path)
        if digest(before) != checked.target_hashes[path]:
            raise VaultError(f"知识笔记在预览后已变化：{path}")
        previous = ()
        sections = []
        for point in points:
            common = 0
            for left, right in zip(previous, point.headings):
                if left != right:
                    break
                common += 1
            headings = point.headings[common:]
            sections.extend(headings)
            sections.append(point.text)
            previous = point.headings
        newline = "\r\n" if before and b"\r\n" in before else "\n"
        content = ("\n\n".join(sections) + "\n").replace("\r\n", "\n").replace("\n", newline).encode("utf-8")
        if before and before.removeprefix(BOM):
            content = before + newline.encode() * (1 if before.endswith(b"\n") else 2) + content
        elif before == BOM:
            content = BOM + content
        if len(content) > MAX_FILE:
            raise VaultError(f"追加后文件超出大小限制：{path}")
        records.append((path, save_blob(db, before) if before is not None else None, save_blob(db, content), "supplement"))
    if not records:
        raise VaultError("没有需要写入的新增知识点。")
    return records
