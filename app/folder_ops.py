"""整夹操作：内容校验、独占创建、跨盘失败恢复与安全撤销。"""

import errno
import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Callable


def folder_manifest(folder: Path) -> tuple:
    result: list[tuple] = []
    for root, dirs, files in os.walk(folder, followlinks=False, onerror=lambda exc: (_ for _ in ()).throw(exc)):
        parent = Path(root)
        for name in sorted(dirs + files):
            path = parent / name
            if path.is_symlink() or os.path.isjunction(path):
                raise ValueError(f"套图内存在链接，禁止整夹操作：{path}")
            stat = path.stat()
            relative = path.relative_to(folder).as_posix()
            if path.is_dir():
                result.append((relative, "dir", stat.st_mtime_ns))
            else:
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(block)
                result.append((relative, "file", stat.st_size, stat.st_mtime_ns, digest.hexdigest()))
    return tuple(sorted(result))


def folder_fingerprint(folder: Path) -> str:
    return hashlib.sha256(repr(folder_manifest(folder)).encode("utf-8")).hexdigest()


def copy_folder(source: Path, target: Path) -> None:
    before = folder_manifest(source)
    # 独占顶层目录；mkdir 失败时绝不删除他人目录。
    target.mkdir()
    try:
        shutil.copytree(source, target, dirs_exist_ok=True)
        if folder_manifest(source) != before or folder_manifest(target) != before:
            raise OSError("整夹复制校验失败或源目录在复制期间发生变化")
    except BaseException as exc:
        try:
            shutil.rmtree(target)
        except OSError as cleanup:
            raise OSError(f"复制失败，源目录无损；目标残留待人工核查 {target}：{cleanup}") from exc
        raise


def move_folder(source: Path, target: Path, rename: Callable[[Path, Path], None]) -> None:
    # 拒绝目录内链接，避免跨盘与撤销时误操作外部素材。
    folder_manifest(source)
    try:
        rename(source, target)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
            raise
    copy_folder(source, target)
    quarantine_root = Path(tempfile.mkdtemp(prefix=".asset-id-source-", suffix=".recovery", dir=source.parent))
    quarantine = quarantine_root / source.name
    try:
        if folder_manifest(source) != folder_manifest(target):
            raise OSError("跨盘复制完成后源素材发生变化，取消移动")
        rename(source, quarantine)
        try:
            shutil.rmtree(quarantine)
        except BaseException as deletion_error:
            # 部分删除失败也不丢源内容：从已校验的完整副本恢复到原始空闲路径。
            try:
                copy_folder(target, source)
            except BaseException as restore_error:
                raise OSError(f"跨盘清理失败且恢复失败；完整素材保留于 {target}，部分原件于 {quarantine}：{restore_error}") from deletion_error
            shutil.rmtree(target)
            raise OSError(f"跨盘清理失败，源目录已完整恢复；部分备份保留于 {quarantine}") from deletion_error
    except BaseException:
        # 只有源路径仍完整且校验一致时，才允许回滚目标；否则保留完整目标作恢复依据。
        if source.is_dir() and target.is_dir():
            if folder_manifest(source) == folder_manifest(target):
                shutil.rmtree(target)
        raise
    finally:
        try:
            quarantine_root.rmdir()
        except OSError:
            pass
