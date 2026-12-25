"""安全执行及可逆撤销；核心层不依赖 UI。

进度回调接收 (已完成数, 总数, 记录)。回调异常单独记录，不中断文件操作。
发号只依据目标目录及本批序列；本机历史仅为可失败的审计副本。
"""

import errno
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .naming import PlannedAction, batch_directory_snapshot, sequence_name, invalidate_directory_cache
from .parser import assert_no_nested, normalized_path, validate_source
from .folder_ops import copy_folder, folder_fingerprint, folder_manifest, move_folder
from .storage import atomic_json, history_lock, load_history, state_path


@dataclass
class BatchActionRecord:
    source: Path
    target: Path
    operation: str
    video_id: str
    sku: str
    channel: str
    date: str
    method: str
    status: str = "pending"
    error: str = ""
    sequence: int = 0
    fingerprint: tuple[int, int] | str | None = None
    undone: bool = False
    target_kind: str = "video_file"
    material: str = "V"


@dataclass
class BatchResult:
    records: list[BatchActionRecord] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    internal_errors: list[Exception] = field(default_factory=list)

    @property
    def succeeded(self) -> int:
        return sum(record.status == "success" for record in self.records)

    @property
    def failed(self) -> int:
        return sum(record.status == "failed" for record in self.records)

    @property
    def skipped(self) -> int:
        return sum(record.status == "skipped" for record in self.records)


ProgressCallback = Callable[[int, int, BatchActionRecord], None]
_execution_lock = threading.RLock()


def _fingerprint(path: Path) -> tuple[int, int] | str:
    if path.is_dir():
        return folder_fingerprint(path)
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def _occupied(path: Path) -> bool:
    return os.path.lexists(path)


def _rename_no_replace(source: Path, target: Path) -> None:
    if os.name == "nt":
        # Windows os.rename 原子拒绝覆盖（不能用 os.replace）。
        os.rename(source, target)
    else:
        # 测试/移植场景避免 POSIX rename 的覆盖语义。
        os.link(source, target)
        try:
            source.unlink()
        except OSError:
            target.unlink()
            raise


def _copy_no_replace(source: Path, target: Path) -> None:
    # xb 的独占创建同时封住“检查后又出现文件”的竞争窗口。
    with source.open("rb") as src:
        with target.open("xb") as dst:
            try:
                shutil.copyfileobj(src, dst)
            except BaseException:
                dst.close()
                target.unlink()
                raise
    try:
        shutil.copystat(source, target)
    except OSError:
        pass  # 元数据复制失败不影响已完整复制的内容。


def _move_no_replace(source: Path, target: Path) -> None:
    try:
        _rename_no_replace(source, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
            raise
        # 跨磁盘仅向本次独占临时目录调用 shutil.move，再安全发布目标。
        folder = Path(tempfile.mkdtemp(prefix=".video-id-move-", suffix=".recovery", dir=target.parent))
        staged = folder / source.name
        try:
            try:
                shutil.move(str(source), str(staged))
            except OSError as stage_error:
                raise OSError(f"跨盘暂存失败，请核查源文件及恢复目录 {folder}：{stage_error}") from stage_error
            try:
                _rename_no_replace(staged, target)
            except BaseException as publish_error:
                try:
                    _copy_no_replace(staged, source)
                except BaseException as restore_error:
                    # 恢复失败时保留暂存素材，绝不自动清理非空目录。
                    raise OSError(f"发布失败且无法恢复源文件；素材保存在 {staged}：{restore_error}") from publish_error
                staged.unlink()
                raise
        finally:
            try:
                folder.rmdir()
            except OSError:
                pass


def _notify(callback: ProgressCallback | None, index: int, total: int,
            record: BatchActionRecord, result: BatchResult) -> None:
    if callback:
        try:
            callback(index, total, record)
        except Exception as exc:
            result.internal_errors.append(exc)
            message = f"进度回调失败：{exc}"
            if message not in result.errors:
                result.errors.append(message)


def execute_batch(plans: Iterable[PlannedAction], *,
                  history_path: str | Path | None = None,
                  progress: ProgressCallback | None = None) -> BatchResult:
    actions = list(plans)
    assert_no_nested([p.source for p in actions])
    for plan in actions:
        if not plan.already_standard:
            output = plan.target.parent.resolve()
            if any(other.target_kind == "image_folder" and
                   (other.source.resolve() == output or other.source.resolve() in output.parents)
                   for other in actions):
                raise ValueError("输出目录不能位于本批任一输入套图内部")
    result = BatchResult()
    history_file = state_path("history", history_path)
    with _execution_lock:
        history = {}
        affected = {normalized_path(path): path for plan in actions
                    if not plan.already_standard and plan.operation != "skip"
                    for path in (plan.source.parent, plan.target.parent)}
        invalidate_directory_cache(*affected.values())
        snapshots, counters = {}, {}
        # 强制刷新每个实际输出目录一次，所有前缀共用整目录快照。
        for plan in actions:
            if not plan.already_standard and plan.operation != "skip":
                batch_directory_snapshot(plan.target.parent, snapshots)
        for index, plan in enumerate(actions, 1):
            record = BatchActionRecord(
                plan.source, plan.target, plan.operation, plan.target.stem,
                plan.sku, plan.channel,
                plan.date if isinstance(plan.date, str) else plan.date.isoformat(), plan.method,
                sequence=plan.sequence, target_kind=plan.target_kind, material=plan.material,
            )
            result.records.append(record)
            _notify(progress, index - 1, len(actions), record, result)
            try:
                if plan.already_standard or plan.operation == "skip":
                    record.status = "skipped"
                    record.error = "已合规素材 ID，遵循一码终身制"
                elif normalized_path(plan.source) == normalized_path(plan.target):
                    record.status = "skipped"
                    record.error = "源和目标路径相同，禁止覆盖"
                else:
                    if plan.operation not in ("rename", "copy", "move"):
                        raise ValueError(f"不支持的操作：{plan.operation}")
                    validate_source(plan.source, plan.target_kind)
                    if plan.target_kind == "image_folder":
                        folder_manifest(plan.source)
                    plan.target.parent.mkdir(parents=True, exist_ok=True)
                    counter_key = (normalized_path(plan.target.parent), plan.key)
                    used = snapshots[counter_key[0]].for_key(plan.key).maximum
                    number = max(plan.sequence,
                                 counters.get(counter_key, used) + 1)
                    while True:
                        target = plan.target.parent / sequence_name(plan.key, number, "" if plan.target_kind == "image_folder" else plan.source.suffix)
                        record.target, record.video_id, record.sequence = target, target.name if plan.target_kind == "image_folder" else target.stem, number
                        if _occupied(target):
                            number += 1
                            continue
                        try:
                            if plan.target_kind == "image_folder" and plan.operation == "copy":
                                copy_folder(plan.source, target)
                            elif plan.target_kind == "image_folder" and plan.operation == "move":
                                move_folder(plan.source, target, _rename_no_replace)
                            elif plan.operation == "copy":
                                _copy_no_replace(plan.source, target)
                            elif plan.operation == "rename":
                                _rename_no_replace(plan.source, target)
                            else:
                                _move_no_replace(plan.source, target)
                            counters[counter_key] = number
                            break
                        except FileExistsError:
                            number += 1
                    # 操作成功后先记录发号，再读取非关键文件元信息。
                    history[plan.key] = max(history.get(plan.key, 0), number)
                    record.status = "success"
                    try:
                        record.fingerprint = _fingerprint(target)
                    except OSError as exc:
                        result.errors.append(f"文件操作成功但无法读取撤销校验信息，禁止自动撤销：{target}：{exc}")
            except Exception as exc:
                record.status, record.error = "failed", str(exc)
                if not isinstance(exc, (OSError, ValueError)):
                    result.internal_errors.append(exc)
            _notify(progress, index, len(actions), record, result)
        invalidate_directory_cache(*affected.values())
        try:
            # 审计在文件操作之后单独尝试；写入/锁失败不得阻断后续发号。
            with history_lock(history_file):
                audit = load_history(history_file)
                for key, number in history.items():
                    audit[key] = max(audit.get(key, 0), number)
                atomic_json(history_file, audit)
        except (OSError, RuntimeError) as exc:
            result.internal_errors.append(exc)
            result.errors.append(f"文件操作已结束，但历史保存失败；台账仍保留，可继续按目标目录发号：{exc}")
    return result


def undo_batch(batch: BatchResult, *, progress: ProgressCallback | None = None) -> BatchResult:
    result = BatchResult()
    for index, original in enumerate(reversed(batch.records), 1):
        record = BatchActionRecord(
            original.source, original.target, original.operation, original.video_id,
            original.sku, original.channel, original.date, original.method,
            sequence=original.sequence, target_kind=original.target_kind, material=original.material,
        )
        result.records.append(record)
        _notify(progress, index - 1, len(batch.records), record, result)
        try:
            if original.status != "success" or original.undone:
                record.status, record.error = "skipped", "非成功操作或已撤销"
            elif not original.target.exists():
                record.status, record.error = "skipped", "目标文件不存在"
            elif original.fingerprint is None or _fingerprint(original.target) != original.fingerprint:
                record.status, record.error = "failed", "目标文件已变化，拒绝撤销"
            elif original.operation in ("rename", "move") and _occupied(original.source):
                record.status, record.error = "failed", "原路径已被占用，拒绝覆盖"
            else:
                if original.operation == "copy":
                    if original.target_kind == "image_folder":
                        # 先隔离再删除；删除失败时保留可恢复副本并明确报错。
                        recovery = Path(tempfile.mkdtemp(prefix=".asset-id-undo-", suffix=".recovery", dir=original.target.parent))
                        backup = recovery / original.target.name
                        try:
                            copy_folder(original.target, backup)
                            try:
                                shutil.rmtree(original.target)
                            except BaseException:
                                if not original.target.exists():
                                    copy_folder(backup, original.target)
                                else:
                                    # 不覆写剩余项，完整副本仍安全保留于 recovery。
                                    raise OSError(f"删除副本失败；完整恢复副本位于 {backup}")
                                raise
                            shutil.rmtree(backup)
                        finally:
                            try:
                                recovery.rmdir()
                            except OSError:
                                pass
                    else:
                        original.target.unlink()
                elif original.operation in ("rename", "move"):
                    if original.target_kind == "image_folder":
                        move_folder(original.target, original.source, _rename_no_replace)
                    else:
                        _move_no_replace(original.target, original.source)
                else:
                    raise ValueError("不支持的撤销操作")
                original.undone = True
                record.status = "success"
        except Exception as exc:
            record.status, record.error = "failed", str(exc)
            if not isinstance(exc, (OSError, ValueError)):
                result.internal_errors.append(exc)
        invalidate_directory_cache(original.source.parent, original.target.parent)
        _notify(progress, index, len(batch.records), record, result)
    return result
