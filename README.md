# 素材 ID 命名工具

Windows 桌面工具，面向跨平台视频、单张图片和整套图片文件夹，批量生成唯一素材 ID。支持预览、复制/移动/原地命名、冲突检查、撤销及台账导出。界面使用 WebView2，本地处理素材，不上传业务文件。

## 编码规范

格式：`款号-渠道-日期-素材类型制作方式序号`。

示例（虚构款号）：`K261201-TM-261201-VA01.mp4`。

- 素材类型：`V` 视频、`P` 图片；图片文件和图片夹共用 P 序号。
- 制作方式：`A` AI 生成、`S` 实拍、`H` 混剪。
- 渠道包括 `TM`、`SY`、`DZ`、`DS`、`WP`、`XH`、`JP`、`JZ`，以界面为准。
- 日期为六位年月日。序号自动续号，同组 ID 避免重复；正式执行前先检查预览。

## 本地运行

需要 Windows、Python 3.13 和 Microsoft Edge WebView2 Runtime。

```powershell
python -m pip install -r app/requirements.txt
python -m app.main
```

配置与历史记录保存在当前用户的数据目录，冷启动不自动导入旧素材或旧输出路径。源码不包含业务表格、素材、用户配置和本地验收记录。

## 测试与打包

```powershell
python -m unittest discover -s app/tests -v
python app/build_exe.py --sha256
```

完整测试需要 Windows 交互桌面（包含 Tk 窗口交互回归）。CI 仅执行核心、更新器及 WebAPI 无头测试，不启动 Tk 或 WebView2。

构建结果为项目根目录下的 `素材id命名工具.exe` 和可选的 `素材id命名工具.exe.sha256`。中间文件默认放在系统临时目录的 `material_id_renamer_build` 子目录，可通过 `PYINSTALLER_WORK_DIR` 覆盖；不会在项目根目录生成 `build/`、`dist/` 或 spec 文件。

## 检查更新

点击左下角版本号「检查更新」，默认读取公开仓库 `ggggoq/material-id-renamer` 的最新 GitHub Release，无需填写仓库。弹窗允许查看或自定义 `owner/repo`，覆盖设置仅保存在本机。

Release 上传使用稳定的 ASCII 资产名 `material-id-renamer.exe` 与 `material-id-renamer.exe.sha256`，网页可以显示中文标签。校验文件为 UTF-8 文本，内容为 `64位小写SHA256  material-id-renamer.exe` 并以换行结尾。本地构建文件名仍为 `素材id命名工具.exe`，更新时也始终替换当前运行的 EXE，不会另装一个英文名程序。

更新器优先选择 ASCII 名称，其次兼容旧中文名称，再其次仅在有唯一 EXE 时采用该文件；优先匹配选中 EXE 的同名 `.sha256`（兼容省略 `.exe`），仅在校验文件唯一时回退到其他名称。应用下载后验证摘要，再由独立更新进程等待旧程序关闭后替换并重启。没有 Release 时会提示尚未发布。SHA256 用于完整性检查，不代替代码签名或独立的来源验证。

## 发布新版本

先修改唯一版本来源 `app/constants.py` 中的 `APP_VERSION`，完成测试并提交，再推送对应标签：

```powershell
git tag v2.0.1
git push origin v2.0.1
```

GitHub Actions 会启用 UTF-8，按应用同源 SemVer 规则验证版本匹配，在 Windows Python 3.13 环境测试、构建窗口模式 EXE、检查 PE 子系统，然后复制为上述 ASCII 资产名并生成匹配校验文件上传。也可手动运行 Release 工作流，指定匹配当前代码版本的标签（自动去除首尾空格）；不填写时读取 `APP_VERSION`。已有 Release 的资产会替换为本次构建结果，带 `-` 的标签创建为预发布。
