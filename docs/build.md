# 源码运行与构建

在 Windows 10/11 x64 上使用 Python 3.12。源码入口是 `src/xunfei_translator.py`。日常使用可以下载 Windows ZIP。 [GitHub Releases](https://github.com/WuTaoYin/VRCHAT-VR-Subtitle-Translator/releases)

## 从源码运行

在仓库根目录打开 PowerShell，创建虚拟环境并运行。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe src/xunfei_translator.py
```

首次启动后从设置页配置 Soniox 和 DeepSeek。源码运行时，本机设置保存在 `src/config.json`。扬声器输入使用 Windows WASAPI 回环。头显显示需要正在运行的 SteamVR 和已连接的头显。 [配置与使用教程](tutorial.md)

源码运行时使用讯飞功能，需要将与 Python 架构匹配的 `opus.dll` 放在 `src/`，或将 DLL 所在目录加入当前 PowerShell 会话的 `PATH`。

## 运行回归检查

在仓库根目录用虚拟环境的 Python 单独执行每个脚本。以下七个脚本与 Windows CI 一致。

```powershell
$env:PYTHONIOENCODING = 'utf-8'
$vrPython = '.\.venv\Scripts\python.exe'
& $vrPython -m compileall -q src scripts tests
& $vrPython tests/test_elevation.py
& $vrPython tests/qa_regress_test.py
& $vrPython tests/qa_translate_numeric_test.py
& $vrPython tests/qa_trans_skip_v191_test.py
& $vrPython tests/qa_overlay_test.py
& $vrPython tests/qa_vr_rebuild_fix_test.py
& $vrPython tests/qa_vrpath_v189_test.py
```

这组检查使用模拟数据和替代运行环境验证翻译、配置兼容、字幕渲染及 Overlay 恢复。另有 `tests/qa_vrpath_v190_test.py` 涉及本机 SteamVR 安装和日志路径，可在专用测试环境单独运行。音频输入、云服务及头显显示还需真机联调。

## PyInstaller 构建

Windows x64 内测包使用 PyInstaller 目录式构建。v1.95 的已验证构建使用 Python 3.12、PyInstaller 6.22.3 和 Opus 1.5.2。基础依赖按兼容范围安装，后续构建的 SHA-256 可能变化。

完整构建需要 x64 `opus.dll` 及同版本的 `COPYING` 文件。如果从 Opus 官方源码编译，在安装了 Visual Studio C++ 工具和 CMake 的 PowerShell 中执行以下命令。示例使用解压到仓库目录下的 `opus-1.5.2/`，也可以改为本机的源码路径。 [Opus 1.5.2 官方发布](https://github.com/xiph/opus/releases/tag/v1.5.2)

```powershell
cmake -S .\opus-1.5.2 -B .\build\opus -A x64 -DOPUS_BUILD_SHARED_LIBRARY=ON -DOPUS_BUILD_PROGRAMS=OFF -DOPUS_BUILD_TESTING=OFF
cmake --build .\build\opus --config Release
```

将编译出的 `opus.dll` 放进 `.venv/` 根目录，再从仓库根目录构建并组装 ZIP。

```powershell
$env:PYTHONIOENCODING = 'utf-8'
$env:Path = "$(Resolve-Path .\.venv)$([IO.Path]::PathSeparator)$env:Path"
$vrPython = '.\.venv\Scripts\python.exe'
& $vrPython -m pip install -r requirements-dev.txt
& $vrPython -m PyInstaller scripts/xunfei_translator.spec --noconfirm --clean
& $vrPython scripts/pack_release.py --opus-license .\opus-1.5.2\COPYING
```

PyInstaller 将目录式产物写入 `dist/`。打包脚本将 EXE、`_internal/`、HTML 教程和项目许可放入 `发布包/VRSubtitleTranslator-v1.95-Windows-x64.zip`，随包有 DLL 时也附带 Opus 许可。脚本同时生成 `.zip.sha256` 校验文件。

公开发版前，完整解压 ZIP 并确认 EXE 正常打开和退出。随后分别验证麦克风、扬声器回环、Soniox、DeepSeek 和 SteamVR Overlay。下载者可以用 PowerShell 核对 ZIP 的 SHA-256。

```powershell
Get-FileHash -Algorithm SHA256 .\VRSubtitleTranslator-v1.95-Windows-x64.zip
```

旧 v1.95 内测 EXE 含旧凭据。公开发布使用经检查的新构建。打包脚本检查常见本机文件名、EXE 可见字符串和教程文本。发布前还需核查 EXE 的压缩模块和第三方运行库。

