"""成功记录导出；TSV 可直接粘贴到 Excel。"""

import csv
import io
from pathlib import Path

from .constants import CHANNELS, METHODS
from .executor import BatchResult

HEADERS: tuple[str, ...] = (
    "序号", "款号", "归属渠道", "渠道码", "生成日期", "制作方式", "方式码",
    "流水号", "素材唯一ID", "原文件名", "新文件名", "目标路径", "操作方式",
    "素材类型", "素材码", "对象形态",
)


def _rows(batch: BatchResult) -> list[list[str]]:
    channels = {value: key for key, value in CHANNELS.items()}
    methods = {value: key for key, value in METHODS.items()}
    records = [r for r in batch.records if r.status == "success" and not r.undone]
    return [[str(index), r.sku, channels.get(r.channel, r.channel), r.channel, r.date,
             methods.get(r.method, r.method), r.method, f"{r.sequence:02d}",
             r.video_id, r.source.name, r.target.name, str(r.target), r.operation,
             "视频" if r.material == "V" else "图片", r.material,
             {"video_file": "视频文件", "image_folder": "套图文件夹", "image_file": "单张图片"}[r.target_kind]]
            for index, r in enumerate(records, 1)]


def to_tsv(batch: BatchResult, include_header: bool = True) -> str:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter="\t", lineterminator="\r\n")
    if include_header:
        writer.writerow(HEADERS)
    writer.writerows(_rows(batch))
    return stream.getvalue()


def export_csv(batch: BatchResult, path: str | Path) -> Path:
    target = Path(path)
    # 拒绝意外覆盖已有台账。
    with target.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(HEADERS)
        writer.writerows(_rows(batch))
    return target
