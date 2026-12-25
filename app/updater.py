"""GitHub Release 更新检查、下载与 Windows 静默安装辅助。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .constants import APP_VERSION

DEFAULT_GITHUB_REPO = "ggggoq/material-id-renamer"

_TIMEOUT = 10
_CHUNK_SIZE = 64 * 1024
_EXE_ASSET_NAME = "素材id命名工具.exe"
_RELEASE_EXE_ASSET_NAME = "material-id-renamer.exe"
_USER_AGENT = f"MaterialIdRenamer-Updater/{APP_VERSION} (Windows)"
_SEMVER = re.compile(
    r"^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_SHA256_LINE = re.compile(r"^\s*([0-9a-fA-F]{64})(?:\s+\*?.*)?\s*$")

ProgressCallback = Callable[[int, int], None]


def _parse_version(version: str) -> tuple[tuple[int, int, int], tuple[str, ...] | None]:
    """解析严格 SemVer；接受常见的 v 前缀，build metadata 不参与优先级。"""
    if not isinstance(version, str):
        raise ValueError("版本号必须是字符串，并符合严格语义化版本规范。")
    match = _SEMVER.fullmatch(version)
    if not match:
        raise ValueError(f"版本号不符合严格语义化版本规范：{version!r}")

    prerelease_text = match.group(4)
    prerelease = tuple(prerelease_text.split(".")) if prerelease_text else None
    if prerelease and any(
        identifier.isdigit() and len(identifier) > 1 and identifier.startswith("0")
        for identifier in prerelease
    ):
        raise ValueError(f"预发布版本号的数字标识符不能有前导零：{version!r}")
    return (
        (int(match.group(1)), int(match.group(2)), int(match.group(3))),
        prerelease,
    )


def _version_is_newer(candidate: str, current: str) -> bool:
    candidate_core, candidate_pre = _parse_version(candidate)
    current_core, current_pre = _parse_version(current)
    if candidate_core != current_core:
        return candidate_core > current_core
    if candidate_pre is None:
        return current_pre is not None
    if current_pre is None:
        return False

    for candidate_id, current_id in zip(candidate_pre, current_pre):
        if candidate_id == current_id:
            continue
        candidate_numeric = candidate_id.isdigit()
        current_numeric = current_id.isdigit()
        if candidate_numeric and current_numeric:
            return int(candidate_id) > int(current_id)
        if candidate_numeric != current_numeric:
            return not candidate_numeric
        return candidate_id > current_id
    return len(candidate_pre) > len(current_pre)


def _request(url: str) -> Request:
    return Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": _USER_AGENT,
        },
    )


def _open(url: str, timeout: float = _TIMEOUT):
    try:
        return urlopen(_request(url), timeout=timeout)
    except HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(
                "GitHub 尚无发布/仓库不存在（HTTP 404），请检查仓库地址与 Release。"
            ) from exc
        if exc.code in (403, 429):
            raise RuntimeError(
                f"GitHub限流或访问受限（HTTP {exc.code}），请稍后重试并检查仓库权限。"
            ) from exc
        raise RuntimeError(f"访问 GitHub 失败（HTTP {exc.code}）：{exc.reason}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(
            reason, (TimeoutError, socket.timeout)
        ):
            raise RuntimeError(f"GitHub 网络请求超时（{timeout:g} 秒）。") from exc
        raise RuntimeError(f"连接 GitHub 失败：{reason}") from exc


def _valid_https_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    parsed = urlparse(value)
    return parsed.scheme == "https" and bool(parsed.netloc) and not parsed.username and not parsed.password


def _release_assets(assets: object) -> tuple[str | None, str | None]:
    if not isinstance(assets, list):
        return None, None
    valid_assets: list[tuple[str, str]] = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        download_url = asset.get("browser_download_url")
        if not isinstance(name, str) or not _valid_https_url(download_url):
            continue
        valid_assets.append((name, download_url))

    selected = None
    for preferred_name in (_RELEASE_EXE_ASSET_NAME, _EXE_ASSET_NAME):
        selected = next(
            (item for item in valid_assets if item[0].casefold() == preferred_name.casefold()),
            None,
        )
        if selected is not None:
            break
    if selected is None:
        executables = [item for item in valid_assets if item[0].casefold().endswith(".exe")]
        selected = executables[0] if len(executables) == 1 else None
    if selected is None:
        return None, None

    exe_name, exe_url = selected
    sha_assets = [
        item for item in valid_assets if item[0].casefold().endswith(".sha256")
    ]
    exe_stem = Path(exe_name).stem.casefold()
    associated_names = (
        f"{exe_name}.sha256".casefold(),
        f"{exe_stem}.sha256".casefold(),
    )
    checksum = None
    for name in associated_names:
        checksum = next((item for item in sha_assets if item[0].casefold() == name), None)
        if checksum is not None:
            break
    if checksum is None and len(sha_assets) == 1:
        checksum = sha_assets[0]
    return exe_url, checksum[1] if checksum else None


def check_update(
    repo: str = DEFAULT_GITHUB_REPO,
    current_version: str = APP_VERSION,
    timeout: float = _TIMEOUT,
) -> dict[str, object]:
    """查询 GitHub latest Release，并返回版本、页面、EXE 与可选校验文件信息。"""
    if not isinstance(repo, str) or not repo.strip():
        raise ValueError("GitHub 仓库地址不能为空，请填写 owner/repo。")
    repo = repo.strip().strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("GitHub 仓库地址格式无效，请填写 owner/repo。")
    _parse_version(current_version)

    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        with _open(api_url, timeout=timeout) as response:
            release = json.loads(response.read().decode("utf-8"))
    except RuntimeError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, OSError, TimeoutError) as exc:
        if isinstance(exc, (TimeoutError, socket.timeout)):
            raise RuntimeError(f"读取 GitHub Release 网络超时（{timeout:g} 秒）。") from exc
        raise RuntimeError(f"无法读取 GitHub Release 数据：{exc}") from exc

    if not isinstance(release, dict):
        raise RuntimeError("GitHub 返回的 Release 数据格式无效。")
    version = release.get("tag_name")
    if not isinstance(version, str):
        raise RuntimeError("GitHub Release 缺少有效的 tag_name 版本号。")
    try:
        available = _version_is_newer(version, current_version)
    except ValueError as exc:
        raise ValueError(f"GitHub Release 版本无效：{exc}") from exc

    asset_url, sha256_url = _release_assets(release.get("assets"))
    if available and asset_url is None:
        raise RuntimeError(f"新版本 Release 中找不到 {_EXE_ASSET_NAME}。")
    release_url = release.get("html_url")
    notes = release.get("body")
    return {
        "available": available,
        "version": version,
        "url": release_url if isinstance(release_url, str) else "",
        "asset_url": asset_url,
        "sha256_url": sha256_url,
        "notes": notes if isinstance(notes, str) else "",
    }


def _read_sha256(url: str) -> str:
    if not _valid_https_url(url):
        raise ValueError("SHA256 校验文件地址无效，必须使用 HTTPS。")
    try:
        with _open(url) as response:
            text = response.read().decode("utf-8-sig")
    except RuntimeError:
        raise
    except (UnicodeDecodeError, OSError, TimeoutError) as exc:
        if isinstance(exc, (TimeoutError, socket.timeout)):
            raise RuntimeError(f"读取 SHA256 文件网络超时（{_TIMEOUT} 秒）。") from exc
        raise RuntimeError(f"读取 SHA256 校验文件失败：{exc}") from exc
    match = _SHA256_LINE.fullmatch(text)
    if not match:
        raise ValueError("SHA256 校验文件格式无效，应以 64 位十六进制摘要开头。")
    return match.group(1).lower()


def download_update(
    info: dict[str, object],
    target_exe: str | Path,
    progress: ProgressCallback | None = None,
) -> Path:
    """流式下载至 ``<target_exe>.new``；校验失败或中断时删除残留文件。"""
    if not isinstance(info, dict) or not _valid_https_url(info.get("asset_url")):
        raise ValueError("更新信息缺少有效的 HTTPS 安装包地址。")
    target = Path(target_exe)
    new_path = target.with_name(target.name + ".new")
    target.parent.mkdir(parents=True, exist_ok=True)

    try:
        with _open(str(info["asset_url"])) as response, new_path.open("wb") as output:
            raw_length = getattr(response, "headers", {}).get("Content-Length", "0")
            try:
                total = max(0, int(raw_length))
            except (TypeError, ValueError):
                total = 0
            downloaded = 0
            while True:
                chunk = response.read(_CHUNK_SIZE)
                if not chunk:
                    break
                output.write(chunk)
                downloaded += len(chunk)
                if progress is not None:
                    progress(downloaded, total)
            output.flush()
            os.fsync(output.fileno())

        if downloaded == 0:
            raise ValueError("下载的更新包为空，已删除下载文件。")
        if total > 0 and downloaded != total:
            raise ValueError(
                f"更新包长度不符（声明 {total} 字节，实际 {downloaded} 字节），"
                "已删除下载文件。"
            )

        checksum_url = info.get("sha256_url")
        if checksum_url:
            expected = _read_sha256(str(checksum_url))
            digest = hashlib.sha256()
            with new_path.open("rb") as downloaded_file:
                for chunk in iter(lambda: downloaded_file.read(_CHUNK_SIZE), b""):
                    digest.update(chunk)
            if digest.hexdigest().lower() != expected:
                raise ValueError("更新包 SHA256 校验失败，文件可能已被篡改；已删除下载文件。")
        return new_path
    except (URLError, TimeoutError, OSError) as exc:
        try:
            new_path.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(
            getattr(exc, "reason", None), (TimeoutError, socket.timeout)
        ):
            raise RuntimeError(f"下载更新包网络超时（{_TIMEOUT} 秒）。") from exc
        raise RuntimeError(f"下载更新包失败：{exc}") from exc
    except Exception:
        try:
            new_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _ps_quote(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _install_script(new_path: Path, target_exe: Path, pid: int, script_path: Path) -> str:
    new_literal = _ps_quote(new_path.resolve())
    target_literal = _ps_quote(target_exe.resolve())
    script_literal = _ps_quote(script_path.resolve())
    return f"""$ErrorActionPreference = 'Stop'
$newPath = {new_literal}
$targetPath = {target_literal}
$scriptPath = {script_literal}
$targetPid = {pid}
$backupPath = $scriptPath + '.bak'
$replaceSucceeded = $false
$updateSucceeded = $false
$restartSucceeded = $false
try {{
    while (Get-Process -Id $targetPid -ErrorAction SilentlyContinue) {{
        Start-Sleep -Milliseconds 250
    }}
    if (-not (Test-Path -LiteralPath $newPath -PathType Leaf)) {{
        throw '更新文件不存在。'
    }}
    if (Test-Path -LiteralPath $targetPath -PathType Leaf) {{
        [System.IO.File]::Replace($newPath, $targetPath, $backupPath, $true)
        $replaceSucceeded = $true
    }} else {{
        [System.IO.File]::Move($newPath, $targetPath)
    }}
    $updateSucceeded = $true
}} catch {{
    if ($replaceSucceeded -and (Test-Path -LiteralPath $backupPath -PathType Leaf)) {{
        try {{
            $rollbackPath = $scriptPath + '.rollback-new'
            [System.IO.File]::Replace($backupPath, $targetPath, $rollbackPath, $true)
            if (Test-Path -LiteralPath $rollbackPath) {{
                Remove-Item -LiteralPath $rollbackPath -Force
            }}
            $replaceSucceeded = $false
            $updateSucceeded = $false
        }} catch {{
        }}
    }}
    if (Test-Path -LiteralPath $newPath) {{
        Remove-Item -LiteralPath $newPath -Force -ErrorAction SilentlyContinue
    }}
}}
if (Test-Path -LiteralPath $targetPath -PathType Leaf) {{
    try {{
        Start-Process -FilePath $targetPath -WorkingDirectory (Split-Path -Parent $targetPath) -ErrorAction Stop
        $restartSucceeded = $true
    }} catch {{
        if ($replaceSucceeded -and (Test-Path -LiteralPath $backupPath -PathType Leaf)) {{
            try {{
                $rollbackPath = $scriptPath + '.rollback-new'
                [System.IO.File]::Replace($backupPath, $targetPath, $rollbackPath, $true)
                if (Test-Path -LiteralPath $rollbackPath) {{
                    Remove-Item -LiteralPath $rollbackPath -Force
                }}
                $replaceSucceeded = $false
                $updateSucceeded = $false
            }} catch {{}}
        }}
        if (Test-Path -LiteralPath $targetPath -PathType Leaf) {{
            try {{
                Start-Process -FilePath $targetPath -WorkingDirectory (Split-Path -Parent $targetPath) -ErrorAction Stop
                $restartSucceeded = $true
            }} catch {{}}
        }}
    }}
}}
if ($updateSucceeded -and $replaceSucceeded -and $restartSucceeded -and
    (Test-Path -LiteralPath $backupPath -PathType Leaf)) {{
    Remove-Item -LiteralPath $backupPath -Force -ErrorAction SilentlyContinue
}}
Remove-Item -LiteralPath $scriptPath -Force -ErrorAction SilentlyContinue
"""


def install_update(
    new_path: str | Path,
    target_exe: str | Path,
    pid: int,
) -> subprocess.Popen:
    """启动隐藏 PowerShell 更新器，等待旧进程退出后原子替换并重启。"""
    source = Path(new_path)
    target = Path(target_exe)
    if not source.is_file():
        raise FileNotFoundError(f"待安装的更新文件不存在：{source}")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError("应用进程 PID 必须是正整数。")
    if not target.parent.is_dir():
        raise FileNotFoundError(f"应用所在目录不存在：{target.parent}")

    fd, raw_script_path = tempfile.mkstemp(
        prefix=f".{target.name}.update-", suffix=".ps1", dir=target.parent
    )
    script_path = Path(raw_script_path)
    try:
        script = _install_script(source, target, pid, script_path)
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="\r\n") as stream:
            stream.write(script)
        powershell = shutil.which("powershell.exe") or "powershell.exe"
        return subprocess.Popen(
            [
                powershell,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
            ],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
        )
    except Exception as exc:
        try:
            script_path.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, (FileNotFoundError, ValueError)):
            raise
        raise RuntimeError(f"无法启动静默更新程序：{exc}") from exc
