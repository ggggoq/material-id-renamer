"""可测试的桌面状态模型；预览任务只接收普通 Python 数据，不接触 Tk。"""

import re
from dataclasses import dataclass, field
from pathlib import Path

from .naming import PlannedAction, VideoRequest, batch_directory_snapshot, normalize_date, plan_batch
from .parser import STANDARD_RE, assert_no_nested, inspect_video, normalize_sku, normalized_path, split_pasted_paths
from .constants import TARGET_KINDS


def clean_path(text: str) -> str:
    paths = split_pasted_paths(text)
    if len(paths) > 1:
        raise ValueError("此处只能填写一个路径，请移除多个不同路径")
    return paths[0] if paths else ""


def guess_method(filename: str) -> str:
    match = STANDARD_RE.fullmatch(filename) or STANDARD_RE.fullmatch(Path(filename).stem)
    if match:
        return match[5].upper()
    if re.search(r"混修|混剪|AI\s*[+＋]\s*实拍", filename, re.I):
        return "H"
    return "S" if "实拍" in filename else "A"


@dataclass
class FileRow:
    source: Path
    sku: str
    method: str
    selected: bool = True
    locked: bool = False
    origin: Path | None = None
    target_kind: str = "video_file"

    @classmethod
    def from_path(cls, path: Path) -> "FileRow":
        info = inspect_video(path)
        return cls(path, info.sku, guess_method(path.name), not info.already_standard,
                   info.already_standard, None, info.target_kind)


@dataclass(frozen=True)
class Settings:
    channel: str
    date: str
    same_as_input: bool
    output_dir: str
    operation: str


@dataclass
class Preview:
    plans: dict[str, PlannedAction] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    hints: dict[str, str] = field(default_factory=dict)


def preview_rows(rows: list[FileRow], settings: Settings, *, directory_cache: bool = False) -> Preview:
    result = Preview()
    try:
        # 路径粘贴校验必须先于任何文件系统访问。
        output_text = clean_path(settings.output_dir)
    except ValueError as exc:
        result.errors = {normalized_path(row.source): str(exc) for row in rows}
        return result
    try:
        assert_no_nested([row.source for row in rows])
        folders = [row for row in rows if row.target_kind == "image_folder"]
        if not settings.same_as_input and output_text and folders:
            output = Path(output_text).resolve()
            if any(row.target_kind == "image_folder" and
                   (output == row.source.resolve() or row.source.resolve() in output.parents) for row in folders):
                raise ValueError("输出目录不能位于本批任一输入套图内部")
    except ValueError as exc:
        result.errors = {normalized_path(row.source): str(exc) for row in rows}
        return result
    eligible: list[FileRow] = []
    for row in rows:
        key = normalized_path(row.source)
        if row.locked:
            result.hints[key] = "已合规·跳过"
            continue
        if not row.selected:
            result.hints[key] = "未勾选·不处理"
            continue
        try:
            normalize_sku(row.sku)
            normalize_date(settings.date)
            if not settings.same_as_input and not output_text:
                raise ValueError("未填输出目录")
            eligible.append(row)
        except ValueError as exc:
            result.errors[key] = "缺款号·待补" if not row.sku.strip() else str(exc)
    snapshots = {}
    for method in ("A", "S", "H"):
        group = [row for row in eligible if row.method == method]
        if not group:
            continue
        # 独立捕获不存在等单文件异常，不让整组预览失效。
        valid: list[FileRow] = []
        for row in group:
            if row.source.exists():
                valid.append(row)
            else:
                result.errors[normalized_path(row.source)] = "源文件不存在"
        try:
            plans = plan_batch(
                [VideoRequest(row.source, row.sku, row.target_kind) for row in valid],
                channel=settings.channel, method=method, date=settings.date,
                same_as_input=settings.same_as_input, output_dir=output_text,
                operation=settings.operation,
                directory_cache=directory_cache,
                directory_snapshots=snapshots,
            )
            for plan in plans:
                key = normalized_path(plan.source)
                result.plans[key] = plan
                scan = batch_directory_snapshot(plan.target.parent, snapshots,
                                                use_cache=directory_cache).for_key(plan.key)
                used_dir = scan.maximum
                prefix = plan.material + method
                if used_dir and plan.sequence == used_dir + 1:
                    location = "输出子目录" if scan.nested > scan.current else "输出目录"
                    result.hints[key] = f"{location}已有{prefix}{used_dir:02d} → 顺延{prefix}{plan.sequence:02d}"
                elif plan.sequence > 1:
                    result.hints[key] = f"同批连号 → {prefix}{plan.sequence:02d}"
                else:
                    result.hints[key] = {"rename": "原地重命名", "copy": "复制·保留原件", "move": "移动·剪切"}[plan.operation]
                if scan.limited:
                    result.hints[key] += " · 扫描达5000项上限"
        except (OSError, ValueError) as exc:
            for row in valid:
                result.errors[normalized_path(row.source)] = str(exc)
    return result
