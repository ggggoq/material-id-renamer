"""更新器网络、SemVer、下载校验、安装脚本及仓库配置测试。"""

import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import updater
from app.storage import load_config, save_config


class FakeResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        self._stream = io.BytesIO(body)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self._stream.close()

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)


def release(
    version: str = "v2.1.0",
    assets: list[dict[str, str]] | None = None,
    body: str = "更新说明",
) -> bytes:
    if assets is None:
        assets = [{
            "name": "素材id命名工具.exe",
            "browser_download_url": "https://github.com/example/app/releases/download/v2.1.0/app.exe",
        }]
    return json.dumps({
        "tag_name": version,
        "html_url": "https://github.com/example/app/releases/tag/v2.1.0",
        "body": body,
        "assets": assets,
    }).encode("utf-8")


class UpdaterTests(unittest.TestCase):
    def test_ascii_release_asset_has_priority_over_chinese_and_other_exes(self) -> None:
        assets = [
            {"name": name, "browser_download_url": f"https://example.com/{index}"}
            for index, name in enumerate((
                "other.exe", "素材id命名工具.exe", "素材id命名工具.exe.sha256",
                "material-id-renamer.exe", "material-id-renamer.sha256",
                "material-id-renamer.exe.sha256",
            ))
        ]
        with patch("app.updater.urlopen", return_value=FakeResponse(release(assets=assets))):
            result = updater.check_update()
        self.assertEqual(result["asset_url"], "https://example.com/3")
        self.assertEqual(result["sha256_url"], "https://example.com/5")

    def test_ascii_asset_checksum_stem_and_unique_arbitrary_name_are_compatible(self) -> None:
        for name in ("material-id-renamer.sha256", "checksums.sha256"):
            with self.subTest(name=name):
                urls = updater._release_assets([
                    {"name": "material-id-renamer.exe", "browser_download_url": "https://example.com/app.exe"},
                    {"name": name, "browser_download_url": "https://example.com/checksum"},
                ])
                self.assertEqual(urls, ("https://example.com/app.exe", "https://example.com/checksum"))

    def test_multiple_unknown_executables_do_not_pick_arbitrary_installer(self) -> None:
        assets = [
            {"name": name, "browser_download_url": f"https://example.com/{name}"}
            for name in ("helper.exe", "unknown.exe")
        ]
        self.assertEqual(updater._release_assets(assets), (None, None))

    def test_multiple_unrelated_checksums_do_not_pick_arbitrary_digest(self) -> None:
        urls = updater._release_assets([
            {"name": name, "browser_download_url": f"https://example.com/{name}"}
            for name in ("material-id-renamer.exe", "helper.sha256", "unknown.sha256")
        ])
        self.assertEqual(urls, ("https://example.com/material-id-renamer.exe", None))

    def test_ascii_asset_download_verifies_checksum_and_keeps_local_chinese_target(self) -> None:
        content = b"ascii release installer"
        digest = hashlib.sha256(content).hexdigest()
        assets = [
            {"name": name, "browser_download_url": f"https://example.com/{name}"}
            for name in ("material-id-renamer.exe", "material-id-renamer.exe.sha256")
        ]
        with patch("app.updater.urlopen", return_value=FakeResponse(release(assets=assets))):
            info = updater.check_update()
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "素材id命名工具.exe"
            target.write_bytes(b"old installer")
            with patch("app.updater.urlopen", side_effect=[
                FakeResponse(content), FakeResponse(f"{digest}  material-id-renamer.exe\n".encode()),
            ]) as opened:
                downloaded = updater.download_update(info, target)
            self.assertEqual(downloaded.name, "素材id命名工具.exe.new")
            self.assertEqual(downloaded.read_bytes(), content)
            self.assertEqual(target.read_bytes(), b"old installer")
            self.assertFalse((target.parent / "material-id-renamer.exe").exists())
            self.assertEqual(opened.call_args_list[0].args[0].full_url,
                             "https://example.com/material-id-renamer.exe")
            self.assertEqual(opened.call_args_list[1].args[0].full_url,
                             "https://example.com/material-id-renamer.exe.sha256")

    def test_ascii_asset_invalid_checksum_is_rejected_and_removed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "素材id命名工具.exe"
            with patch("app.updater.urlopen", side_effect=[
                FakeResponse(b"invalid"), FakeResponse(("0"*64+"  material-id-renamer.exe\n").encode()),
            ]):
                with self.assertRaisesRegex(ValueError, "SHA256"):
                    updater.download_update({
                        "asset_url": "https://example.com/material-id-renamer.exe",
                        "sha256_url": "https://example.com/material-id-renamer.exe.sha256",
                    }, target)
            self.assertFalse(target.with_name(target.name+".new").exists())

    def test_default_repository_is_ready_without_configuration(self) -> None:
        self.assertEqual(updater.DEFAULT_GITHUB_REPO, "ggggoq/material-id-renamer")
        with patch("app.updater.urlopen", return_value=FakeResponse(release())) as opened:
            updater.check_update()
        self.assertEqual(opened.call_args.args[0].full_url,
                         "https://api.github.com/repos/ggggoq/material-id-renamer/releases/latest")

    def test_release_checksum_formats_match_build_artifacts(self) -> None:
        digest = hashlib.sha256(b"example").hexdigest()
        for text in (digest, f"{digest}  素材id命名工具.exe\n"):
            with self.subTest(text=text), patch(
                    "app.updater._open", return_value=FakeResponse(text.encode("utf-8"))):
                self.assertEqual(updater._read_sha256("https://example.com/app.exe.sha256"), digest)

    def test_strict_semver_and_prerelease_precedence(self) -> None:
        self.assertTrue(updater._version_is_newer("v2.0.0", "1.9.9"))
        self.assertTrue(updater._version_is_newer("2.0.0-rc.2", "2.0.0-rc.1"))
        self.assertTrue(updater._version_is_newer("2.0.0-rc.10", "2.0.0-rc.2"))
        self.assertTrue(updater._version_is_newer("2.0.0", "2.0.0-rc.9"))
        self.assertFalse(updater._version_is_newer("2.0.0-rc.1", "2.0.0"))
        self.assertFalse(updater._version_is_newer("2.0.0+one", "v2.0.0+two"))
        for value in ("2.0", "02.0.0", "2.0.0-01", "2.0.0-", "v2.0.0.1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                updater._parse_version(value)

    def test_empty_or_invalid_repo_is_a_chinese_error(self) -> None:
        for repo in ("", "  ", "https://github.com/org/repo", "owner/repo/extra"):
            with self.subTest(repo=repo), self.assertRaisesRegex(ValueError, "仓库"):
                updater.check_update(repo)

    def test_check_update_uses_github_latest_and_named_assets(self) -> None:
        assets = [
            {"name": "other.exe", "browser_download_url": "https://example.com/other.exe"},
            {
                "name": "素材id命名工具.exe.sha256",
                "browser_download_url": "https://github.com/example/app/releases/download/v2.1.0/app.exe.sha256",
            },
            {
                "name": "素材id命名工具.exe",
                "browser_download_url": "https://github.com/example/app/releases/download/v2.1.0/app.exe",
            },
        ]
        response = FakeResponse(release(assets=assets))
        with patch("app.updater.urlopen", return_value=response) as open_url:
            result = updater.check_update("example/app", "2.0.0")
        self.assertEqual(result, {
            "available": True,
            "version": "v2.1.0",
            "url": "https://github.com/example/app/releases/tag/v2.1.0",
            "asset_url": "https://github.com/example/app/releases/download/v2.1.0/app.exe",
            "sha256_url": "https://github.com/example/app/releases/download/v2.1.0/app.exe.sha256",
            "notes": "更新说明",
        })
        request, timeout = open_url.call_args.args[0], open_url.call_args.kwargs["timeout"]
        self.assertEqual(request.full_url, "https://api.github.com/repos/example/app/releases/latest")
        user_agent = request.get_header("User-agent")
        self.assertTrue(user_agent.isascii())
        user_agent.encode("latin-1")
        self.assertEqual(timeout, 10)

    def test_release_asset_fallback_and_sha_selection(self) -> None:
        def check(assets: list[dict[str, str]]) -> dict[str, object]:
            with patch("app.updater.urlopen", return_value=FakeResponse(release(assets=assets))):
                return updater.check_update("example/app", "2.0.0")

        assets = [
            {
                "name": "fallback.exe",
                "browser_download_url": "https://example.com/fallback.exe",
            },
            {
                "name": "fallback.exe.sha256",
                "browser_download_url": "https://example.com/fallback.exe.sha256",
            },
            {
                "name": "素材id命名工具.exe",
                "browser_download_url": "https://example.com/named.exe",
            },
            {
                "name": "素材id命名工具.exe.sha256",
                "browser_download_url": "https://example.com/named.exe.sha256",
            },
        ]
        exact = check(assets)
        self.assertEqual(exact["asset_url"], "https://example.com/named.exe")
        self.assertEqual(exact["sha256_url"], "https://example.com/named.exe.sha256")

        fallback = check(assets[:2])
        self.assertEqual(fallback["asset_url"], "https://example.com/fallback.exe")
        self.assertEqual(fallback["sha256_url"], "https://example.com/fallback.exe.sha256")

        first_optional = check([
            assets[0],
            {
                "name": "checksums.sha256",
                "browser_download_url": "https://example.com/checksums.sha256",
            },
        ])
        self.assertEqual(first_optional["sha256_url"], "https://example.com/checksums.sha256")

    def test_check_update_release_without_exe_and_invalid_release_version(self) -> None:
        with patch("app.updater.urlopen", return_value=FakeResponse(release(assets=[]))):
            with self.assertRaisesRegex(RuntimeError, "找不到"):
                updater.check_update("example/app", "1.0.0")
        with patch("app.updater.urlopen", return_value=FakeResponse(release(version="2.0"))):
            with self.assertRaisesRegex(ValueError, "语义化"):
                updater.check_update("example/app", "1.0.0")

    def test_check_update_reports_no_update_without_requiring_asset(self) -> None:
        with patch("app.updater.urlopen", return_value=FakeResponse(release("v1.9.0", []))):
            result = updater.check_update("example/app", "2.0.0")
        self.assertFalse(result["available"])
        self.assertIsNone(result["asset_url"])

    def test_check_update_maps_http_errors_to_clear_chinese(self) -> None:
        from urllib.error import HTTPError

        for status, expected in (
            (404, "尚无发布/仓库不存在"),
            (403, "GitHub限流"),
            (429, "GitHub限流"),
        ):
            with self.subTest(status=status), patch(
                "app.updater.urlopen",
                side_effect=HTTPError(
                    "https://api.github.com", status, "error", {}, None
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, expected):
                    updater.check_update("example/app")

    def test_check_update_maps_network_timeout_to_chinese(self) -> None:
        from urllib.error import URLError

        with patch(
            "app.updater.urlopen",
            side_effect=URLError(TimeoutError("timed out")),
        ):
            with self.assertRaisesRegex(RuntimeError, "网络请求超时"):
                updater.check_update("example/app")

    def test_stream_download_progress_and_sha256_validation(self) -> None:
        content = b"downloaded installer payload"
        checksum = hashlib.sha256(content).hexdigest().encode("ascii") + b"  installer.exe\n"
        info = {
            "asset_url": "https://github.com/example/app/installer.exe",
            "sha256_url": "https://github.com/example/app/installer.exe.sha256",
        }
        calls = [
            FakeResponse(content, {"Content-Length": str(len(content))}),
            FakeResponse(checksum),
        ]
        progress: list[tuple[int, int]] = []
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "素材id命名工具.exe"
            with patch("app.updater.urlopen", side_effect=calls):
                result = updater.download_update(info, target, lambda done, total: progress.append((done, total)))
            self.assertEqual(result, target.with_name(target.name + ".new"))
            self.assertEqual(result.read_bytes(), content)
            self.assertEqual(progress, [(len(content), len(content))])

    def test_bad_sha256_removes_downloaded_file(self) -> None:
        info = {
            "asset_url": "https://github.com/example/app/installer.exe",
            "sha256_url": "https://github.com/example/app/installer.exe.sha256",
        }
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "app.exe"
            with patch("app.updater.urlopen", side_effect=[
                FakeResponse(b"payload"), FakeResponse(b"0" * 64),
            ]):
                with self.assertRaisesRegex(ValueError, "篡改"):
                    updater.download_update(info, target)
            self.assertFalse(target.with_name("app.exe.new").exists())

    def test_mismatched_content_length_and_empty_download_are_rejected(self) -> None:
        cases = (
            (FakeResponse(b"short", {"Content-Length": "99"}), "长度不符"),
            (FakeResponse(b"", {"Content-Length": "0"}), "为空"),
        )
        for response, message in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "app.exe"
                with patch("app.updater.urlopen", return_value=response):
                    with self.assertRaisesRegex(ValueError, message):
                        updater.download_update(
                            {"asset_url": "https://github.com/a/b/file.exe"}, target
                        )
                self.assertFalse(target.with_name("app.exe.new").exists())

    def test_failed_download_removes_partial_file(self) -> None:
        class BrokenResponse(FakeResponse):
            def read(self, size: int = -1) -> bytes:
                if not hasattr(self, "read_once"):
                    self.read_once = True
                    return b"partial"
                raise OSError("broken connection")

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "app.exe"
            with patch("app.updater.urlopen", return_value=BrokenResponse(b"")):
                with self.assertRaisesRegex(RuntimeError, "下载更新包失败"):
                    updater.download_update({"asset_url": "https://github.com/a/b/file.exe"}, target)
            self.assertFalse(target.with_name("app.exe.new").exists())

    def test_install_update_launches_hidden_powershell_with_rollback_script(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "app.exe"
            new = root / "app.exe.new"
            target.write_bytes(b"old")
            new.write_bytes(b"new")
            sentinel = object()
            with patch("app.updater.subprocess.Popen", return_value=sentinel) as popen:
                result = updater.install_update(new, target, 1234)
            self.assertIs(result, sentinel)
            command = popen.call_args.args[0]
            self.assertIn("-WindowStyle", command)
            self.assertIn("-NoProfile", command)
            self.assertIn(getattr(updater.subprocess, "CREATE_NO_WINDOW", 0), [
                popen.call_args.kwargs["creationflags"],
            ])
            script_path = Path(command[-1])
            script = script_path.read_text(encoding="utf-8-sig")
            self.assertIn("Get-Process -Id $targetPid", script)
            self.assertIn("[System.IO.File]::Replace", script)
            self.assertIn("$backupPath = $scriptPath + '.bak'", script)
            self.assertIn("$replaceSucceeded = $false", script)
            self.assertIn("if ($replaceSucceeded -and (Test-Path -LiteralPath $backupPath", script)
            self.assertIn("$replaceSucceeded = $true", script)
            self.assertNotIn("$backupPath = $targetPath + '.bak'", script)
            self.assertIn("Start-Process -FilePath $targetPath", script)
            self.assertIn(
                "if ($updateSucceeded -and $replaceSucceeded -and $restartSucceeded",
                script,
            )
            self.assertIn("Remove-Item -LiteralPath $backupPath", script)
            script_path.unlink()

    def test_install_update_rejects_missing_installer_and_invalid_pid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "app.exe"
            with self.assertRaises(FileNotFoundError):
                updater.install_update(root / "missing.new", target, 12)
            source = root / "app.exe.new"
            source.write_bytes(b"new")
            with self.assertRaisesRegex(ValueError, "PID"):
                updater.install_update(source, target, 0)

    def test_storage_loads_and_saves_github_repo_setting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            self.assertEqual(load_config(path).get("github_repo", ""), "")
            save_config({"github_repo": "  owner/repo  "}, path)
            self.assertEqual(load_config(path).get("github_repo", ""), "owner/repo")
            save_config({"github_repo": 42}, path)
            self.assertEqual(load_config(path).get("github_repo", ""), "")


if __name__ == "__main__":
    unittest.main()
