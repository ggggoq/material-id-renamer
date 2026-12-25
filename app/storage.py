"""本机状态存储：可隔离路径、损坏容错及原子写入。"""

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DEFAULT_CONFIG: dict[str, Any] = {
    "channel": "TM", "same_as_input": True, "output_dir": "", "operation": "copy",
}


def state_path(kind: str, override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override)
    env = os.environ.get(f"VIDEO_ID_{kind.upper()}_PATH")
    if env:
        return Path(env)
    root = os.environ.get("VIDEO_ID_DATA_DIR")
    if root:
        return Path(root) / f"{kind}.json"
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return base / "VideoIDRenamer" / f"{kind}.json"


def read_json(path: Path, *, strict: bool = False) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def load_history(path: str | Path | None = None) -> dict[str, int]:
    raw = read_json(state_path("history", path))
    return {key: value for key, value in raw.items()
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0}


@contextmanager
def history_lock(path: Path) -> Iterator[None]:
    """同机执行互斥；不等待，遗留锁明确报错而非冒险并发写历史。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise RuntimeError(f"发号历史正在使用或存在遗留锁：{lock}") from exc
    try:
        os.close(fd)
        yield
    finally:
        lock.unlink()


def load_config(path: str | Path | None = None, *, strict: bool = False) -> dict[str, Any]:
    raw = read_json(state_path("config", path), strict=strict)
    result = DEFAULT_CONFIG.copy()
    from .constants import CHANNELS
    if raw.get("channel") in CHANNELS.values():
        result["channel"] = raw["channel"]
    if isinstance(raw.get("same_as_input"), bool):
        result["same_as_input"] = raw["same_as_input"]
    if isinstance(raw.get("output_dir"), str):
        result["output_dir"] = raw["output_dir"]
    if raw.get("operation") in ("copy", "move"):
        result["operation"] = raw["operation"]
    if raw.get("material") in ("V", "P"):
        result["material"] = raw["material"]
    if raw.get("image_object") in ("image_folder", "image_file"):
        result["image_object"] = raw["image_object"]
    if isinstance(raw.get("github_repo"), str):
        result["github_repo"] = raw["github_repo"].strip()
    return result


def save_config(config: dict[str, Any], path: str | Path | None = None) -> None:
    target = state_path("config", path)
    atomic_json(target, config)
