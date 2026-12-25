"""确定性命名预计算，不修改素材或创建输出目录。"""

import datetime as dt
import re
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .constants import CHANNELS, METHODS, TARGET_KINDS
from .parser import STANDARD_RE, assert_no_nested, detect_kind, inspect_video, normalize_sku, normalized_path, validate_source


def normalize_date(value: dt.date | str | None = None) -> dt.date:
    if value is None:
        return dt.date.today()
    if isinstance(value, dt.datetime):
        raise ValueError("请传入 date 或 YYYY-MM-DD / YYMMDD 日期，不接受 datetime")
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return dt.date.fromisoformat(value)
        if re.fullmatch(r"\d{6}", value):
            return dt.date(2000 + int(value[:2]), int(value[2:4]), int(value[4:]))
    raise ValueError("日期必须为有效 date、YYYY-MM-DD 或 YYMMDD")


def code(value: str, mapping: dict[str, str]) -> str:
    result = mapping.get(value, value.upper())
    if result not in mapping.values():
        raise ValueError(f"不支持的编码：{value}")
    return result


def sequence_name(key: str, sequence: int, extension: str) -> str:
    if not 1 <= sequence <= 999:
        raise ValueError("同款/渠道/日期/方式流水号已超出 999，请调整日期或人工核查")
    return f"{key}{sequence:02d}{extension.lower()}"


@dataclass(frozen=True)
class ScanResult:
    current: int = 0
    nested: int = 0
    visited: int = 0
    limited: bool = False

    @property
    def maximum(self) -> int:
        return max(self.current, self.nested)


DIRECTORY_CACHE_TTL = 3.0
_directory_cache = {}
_directory_cache_lock = threading.RLock()


@dataclass(frozen=True)
class DirectorySnapshot:
    sequences: dict[str, ScanResult]
    visited: int
    limited: bool

    def for_key(self, key: str) -> ScanResult:
        return self.sequences.get(key.upper(), ScanResult(visited=self.visited, limited=self.limited))


def invalidate_directory_cache(*directories) -> None:
    """只失效受影响的目录及扫描范围覆盖它的父目录。"""
    changed = [Path(normalized_path(p)) for p in directories if p is not None and str(p)]
    with _directory_cache_lock:
        for cache_key in list(_directory_cache):
            root, depth, _ = cache_key
            root = Path(root)
            if any(p == root or (root in p.parents and len(p.relative_to(root).parts) <= depth + 1)
                   or p in root.parents for p in changed):
                _directory_cache.pop(cache_key, None)


def scan_directory(directory: Path, max_depth: int = 3,
                   max_entries: int = 5000, *, use_cache: bool = False) -> DirectorySnapshot:
    """一次遍历收集所有前缀；批内复用不受全局 TTL 是否启用影响。"""
    cache_key = (normalized_path(directory), max_depth, max_entries)
    with _directory_cache_lock:
        cached = _directory_cache.get(cache_key)
        if use_cache and cached and time.monotonic() - cached[0] < DIRECTORY_CACHE_TTL:
            return DirectorySnapshot(cached[1], cached[2], cached[3])
    maxima = {}
    visited = 0
    limited = False
    pending = deque([(directory, 0)])
    while pending:
        folder, depth = pending.popleft()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if visited >= max_entries:
                        limited = True
                        pending.clear()
                        break
                    visited += 1
                    try:
                        if entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction()):
                            continue
                        is_dir = entry.is_dir(follow_symlinks=False)
                        name = entry.name if is_dir else Path(entry.name).stem
                        match = STANDARD_RE.fullmatch(name)
                        if match:
                            found_key = f"{match[1]}-{match[2]}-{match[3]}-{match[4]}{match[5]}"
                            counts = maxima.setdefault(found_key.upper(), [0, 0])
                            bucket = 1 if depth else 0
                            counts[bucket] = max(counts[bucket], int(match[6]))
                        if is_dir and depth < max_depth and not (match and match[4].upper() == "P"):
                            pending.append((Path(entry.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    results = {found: ScanResult(*counts, visited, limited) for found, counts in maxima.items()}
    with _directory_cache_lock:
        # 限制长会话缓存占用；不清空其他仍有效目录。
        now = time.monotonic()
        for old in list(_directory_cache):
            if now - _directory_cache[old][0] >= DIRECTORY_CACHE_TTL:
                _directory_cache.pop(old, None)
        _directory_cache[cache_key] = (now, results, visited, limited)
    return DirectorySnapshot(results, visited, limited)


def batch_directory_snapshot(directory: Path, snapshots: dict[str, DirectorySnapshot], *,
                             use_cache: bool = False) -> DirectorySnapshot:
    key = normalized_path(directory)
    if key not in snapshots:
        snapshots[key] = scan_directory(directory, use_cache=use_cache)
    return snapshots[key]


def scan_sequences(directory: Path, key: str, max_depth: int = 3,
                   max_entries: int = 5000, *, use_cache: bool = False) -> ScanResult:
    return scan_directory(directory, max_depth, max_entries, use_cache=use_cache).for_key(key)


def directory_max(directory: Path, key: str) -> int:
    return scan_sequences(directory, key).maximum


@dataclass(frozen=True)
class VideoRequest:
    source: Path | str
    sku: str | None = None
    target_kind: str | None = None


@dataclass(frozen=True)
class PlannedAction:
    source: Path
    target: Path
    operation: str
    sku: str
    channel: str
    date: dt.date | str
    method: str
    sequence: int
    key: str
    already_standard: bool = False
    target_kind: str = "video_file"
    material: str = "V"


def plan_batch(
    videos: Iterable[VideoRequest | str | Path], *, channel: str,
    method: str, date: dt.date | str | None = None,
    same_as_input: bool = True, output_dir: str | Path | None = None,
    operation: str = "copy", history_path: str | Path | None = None,
    directory_cache: bool = False,
    directory_snapshots: dict[str, DirectorySnapshot] | None = None,
) -> list[PlannedAction]:
    channel, method = code(channel, CHANNELS), code(method, METHODS)
    day = normalize_date(date)
    if operation not in ("copy", "move"):
        raise ValueError("异目录操作必须为 copy 或 move")
    if not same_as_input and (output_dir is None or not str(output_dir).strip()):
        raise ValueError("请选择自定义输出目录")
    counters: dict[tuple[str, str], int] = {}
    snapshots = directory_snapshots if directory_snapshots is not None else {}
    seen: set[str] = set()
    plans: list[PlannedAction] = []
    requests = [item if isinstance(item, VideoRequest) else VideoRequest(item) for item in videos]
    unique = list({normalized_path(item.source): Path(item.source).absolute() for item in requests}.values())
    assert_no_nested(unique)
    for item in requests:
        request = item if isinstance(item, VideoRequest) else VideoRequest(item)
        source = Path(request.source).absolute()
        if normalized_path(source) in seen:
            continue
        seen.add(normalized_path(source))
        kind = request.target_kind or detect_kind(source)
        validate_source(source, kind)
        material = TARGET_KINDS[kind]
        info = inspect_video(source)
        if info.already_standard:
            # 已发号素材不重新解释渠道、日期或手工款号。
            from .parser import STANDARD_RE
            match = STANDARD_RE.fullmatch(source.name if kind == "image_folder" else source.stem)
            assert match is not None
            try:
                existing_date: dt.date | str = normalize_date(match[3])
            except ValueError:
                # 已发号识别严格按约定正则；历史异常日期也不能触发改号。
                existing_date = match[3]
            plans.append(PlannedAction(
                source, source, "skip", match[1].upper(), match[2].upper(),
                existing_date, match[5].upper(), int(match[6]),
                source.name if kind == "image_folder" else source.stem, True, kind, match[4].upper(),
            ))
            continue
        sku = normalize_sku(request.sku if request.sku is not None else info.sku)
        directory = source.parent if same_as_input else Path(output_dir).absolute()
        if kind == "image_folder" and (directory.resolve() == source.resolve() or source.resolve() in directory.resolve().parents):
            raise ValueError(f"输出目录不能位于输入套图内部：{source}")
        op = "rename" if same_as_input else operation
        if op == "move" and normalized_path(directory) == normalized_path(source.parent):
            op = "rename"
        key = f"{sku}-{channel}-{day:%y%m%d}-{material}{method}"
        used = batch_directory_snapshot(directory, snapshots, use_cache=directory_cache).for_key(key).maximum
        counter_key = (normalized_path(directory), key)
        number = max(counters.get(counter_key, 0), used) + 1
        counters[counter_key] = number
        target = directory / sequence_name(key, number, "" if kind == "image_folder" else source.suffix)
        plans.append(PlannedAction(source, target, op, sku, channel, day, method, number, key, False, kind, material))
    return plans
