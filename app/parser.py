"""文件导入及保守款号识别。"""

import datetime as dt
import os
import re
import ntpath
from dataclasses import dataclass, field
from pathlib import Path

from .constants import VIDEO_EXTENSIONS, IMAGE_EXTENSIONS, TARGET_KINDS

STANDARD_RE = re.compile(
    r"^([A-Z0-9]+)-(TM|SY|DZ|DS|WP|XH|JP|JZ)-(\d{6})-([VP])([ASH])(\d{2,3})$",
    re.IGNORECASE,
)
CAMERA_RE = re.compile(r"^(?:IMG|VID|MOV|DSC|PXL|REC|VIDEO|CLIP|TEST|NEW|WX|MMEXPORT)", re.I)


@dataclass(frozen=True)
class VideoInfo:
    path: Path
    sku: str
    already_standard: bool
    target_kind: str = "video_file"


def normalize_sku(value: str) -> str:
    sku = value.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2,20}", sku):
        raise ValueError("款号须为 2~20 位大写字母或数字，不能包含中文、空格或符号")
    return sku


def extract_sku(filename: str | Path) -> str:
    stem = Path(filename).stem
    standard = STANDARD_RE.fullmatch(stem)
    if standard:
        return standard[1].upper()
    if CAMERA_RE.match(stem):
        return ""
    match = re.match(r"^([A-Za-z]{1,4}\d{5,9})(?![A-Za-z0-9])", stem)
    if match:
        return match[1].upper()
    match = re.match(r"^(\d{6,12})(?=$|[\s_\-（(])", stem)
    if match:
        number = match[1]
        if len(number) == 8:
            try:
                dt.datetime.strptime(number, "%Y%m%d")
                return ""
            except ValueError:
                pass
        return number
    if (re.fullmatch(r"[A-Za-z0-9]{2,20}", stem)
            and re.search(r"[A-Za-z]", stem) and re.search(r"\d", stem)):
        return stem.upper()
    return ""


def inspect_video(path: str | Path) -> VideoInfo:
    path = Path(path)
    kind = detect_kind(path)
    name = path.name if kind == "image_folder" else path.stem
    match = STANDARD_RE.fullmatch(name)
    sku = match[1].upper() if match else extract_sku(path.name + ".asset" if kind == "image_folder" else path)
    return VideoInfo(path, sku, bool(match), kind)


def detect_kind(path: Path) -> str:
    if path.is_dir():
        return "image_folder"
    if path.suffix.lower() in IMAGE_EXTENSIONS:
        return "image_file"
    if path.suffix.lower() in VIDEO_EXTENSIONS:
        return "video_file"
    raise ValueError(f"不支持的素材：{path}")


def validate_source(path: Path, kind: str) -> None:
    if kind not in TARGET_KINDS:
        raise ValueError(f"不支持的对象类型：{kind}")
    if path.is_symlink() or os.path.isjunction(path):
        raise ValueError(f"禁止操作符号链接或目录联接：{path}")
    if kind == "image_folder":
        if not path.is_dir() or path.parent == path:
            raise ValueError(f"套图须为普通目录，禁止盘符根目录：{path}")
    elif (not path.is_file() or path.suffix.lower() not in
          (VIDEO_EXTENSIONS if kind == "video_file" else IMAGE_EXTENSIONS)):
        raise ValueError(f"文件不存在或类型不符：{path}")


def assert_no_nested(paths: list[Path]) -> None:
    resolved = [(path, path.resolve()) for path in paths]
    for index, (path, real) in enumerate(resolved):
        for other, second in resolved[index + 1:]:
            if real == second or real in second.parents or second in real.parents:
                raise ValueError(f"父子嵌套或路径别名冲突，必须移除一方：{path} ↔ {other}")


def normalized_path(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


@dataclass(frozen=True)
class ImportIssue:
    path: str
    message: str


@dataclass
class ImportResult:
    videos: list[Path] = field(default_factory=list)
    issues: list[ImportIssue] = field(default_factory=list)
    kinds: dict[str, str] = field(default_factory=dict)


def split_pasted_paths(text: str) -> list[str]:
    """先纯字符串拆分及去重，避免把连续粘贴的根路径交给文件系统。"""
    result, seen = [], set()
    for line in text.splitlines():
        # 盘符根与 UNC 根都是新路径起点；单个路径中的空格原样保留。
        parts = re.split(r'(?=[A-Za-z]:[\\/]|\\\\[^\\/\s]+[\\/])', line)
        for part in parts:
            cleaned = part.strip().strip("\"'“”").strip()
            if not cleaned:
                continue
            key = ntpath.normcase(ntpath.normpath(cleaned))
            if key not in seen:
                seen.add(key)
                result.append(cleaned)
    return result


def parse_paths(text: str, recursive: bool = False, target_kind: str = "video_file",
                scan_children: bool = False, progress=None) -> ImportResult:
    result = ImportResult()
    seen: set[str] = set()
    scanned = 0

    def report(path):
        nonlocal scanned
        scanned += 1
        if progress:
            progress(scanned, 0, str(path))

    def add(path: Path, explicit_file: bool = False) -> None:
        try:
            kind = detect_kind(path)
            validate_source(path, kind)
            if not explicit_file and target_kind == "video_file" and kind != "video_file":
                raise ValueError("非视频文件")
            if not explicit_file and target_kind != "video_file" and kind == "video_file":
                raise ValueError("非图片素材")
        except (ValueError, OSError) as exc:
            result.issues.append(ImportIssue(str(path), str(exc)))
            return
        if normalized_path(path) not in seen:
            seen.add(normalized_path(path))
            result.videos.append(path.absolute())
            result.kinds[normalized_path(path)] = kind

    for cleaned in split_pasted_paths(text):
        path = Path(cleaned)
        report(path)
        try:
            if path.is_dir():
                if target_kind == "image_folder":
                    if scan_children:
                        children = []
                        for item in path.iterdir():
                            report(item)
                            if item.is_dir():
                                children.append(item)
                        for item in sorted(children):
                            add(item)
                    else:
                        add(path)
                else:
                    extensions = VIDEO_EXTENSIONS if target_kind == "video_file" else IMAGE_EXTENSIONS
                    files = path.rglob("*") if recursive else path.glob("*")
                    candidates = []
                    for item in files:
                        report(item)
                        if item.is_file() and item.suffix.lower() in extensions:
                            candidates.append(item)
                    for item in sorted(candidates):
                        add(item)
            elif path.is_file():
                # 明确粘贴的文件路径按自身类型导入，允许 V/P 混合粘贴。
                add(path, explicit_file=True)
            else:
                result.issues.append(ImportIssue(cleaned, "路径不存在或无法访问"))
        except OSError as exc:
            result.issues.append(ImportIssue(cleaned, str(exc)))
    try:
        assert_no_nested(result.videos)
    except ValueError as exc:
        result.issues.append(ImportIssue("", str(exc)))
        result.videos.clear()
        result.kinds.clear()
    return result
