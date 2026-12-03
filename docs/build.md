# 源码运行与构建

本项目是 Windows Tkinter 桌面程序。源码入口为 `src/xunfei_translator.py`，打包配置和脚本位于 `scripts/`。源码包含已经集成的讯飞逆向识别客户端，凭据从本机文件或环境变量读取。

## 环境

- Windows 10/11
- Python 3.12（构建配置按该版本编写）
- 麦克风识别依赖 Windows 音频设备；扬声器回环采集使用 WASAPI
- SteamVR Overlay 需要本机 SteamVR 和 OpenVR 环境
- 识别和翻译服务需要可用的网络及用户自己的 API Key

依赖见仓库根目录的 `requirements.txt` 和 `requirements-dev.txt`，至少包括 `numpy`、`sounddevice`、`soundcard`、`requests`、`websocket-client`、`opuslib`、`openvr`、`Pillow`、`PyInstaller`。其中 `soundcard` 和 OpenVR/Overlay 相关依赖用于扬声器采集及头显字幕。构建脚本还需要与 `opuslib` 匹配的 `opus.dll`。

## 从源码运行

在仓库根目录创建 Python 3.12 虚拟环境并运行。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe src/xunfei_translator.py
```

首次启动后在应用界面配置 API Key。运行时配置文件 `config.json` 会保存在程序目录，不能提交到版本控制。

## 运行回归检查

测试目录当前包含项目自己的 QA 脚本，不是标准 `pytest` 测试套件。可用 Python 运行各脚本，例如：

```powershell
python -m compileall -q src tests
python tests/test_elevation.py
python tests/qa_regress_test.py
```

其他 `tests/qa_*.py` 脚本按文件名逐个运行。音频设备、SteamVR、网络服务的实际联调仍需在 Windows 用户环境验证。

## PyInstaller 构建

`scripts/xunfei_translator.spec` 已使用仓库相对路径，入口指向 `src/xunfei_translator.py`。`scripts/pack_release.py` 会从 `docs/使用教程.html` 组装发布包。

从仓库根目录构建。需要在新 EXE 中使用讯飞时，构建前将与 Python 架构匹配的 `opus.dll` 放到虚拟环境的根目录 `.venv/`，spec 从该目录读取 DLL。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m PyInstaller scripts/xunfei_translator.spec --noconfirm --clean
.\.venv\Scripts\python.exe scripts/pack_release.py
```

PyInstaller 将目录式产物写入仓库根目录的 `dist/`。打包脚本将 EXE、`_internal/` 和教程放入 `发布包/` 下的 ZIP。构建成功后，在干净的 Windows 环境中验证启动、麦克风、扬声器回环、Soniox、DeepSeek 和 SteamVR Overlay，再分发完整 ZIP。

旧 v1.95 内测 EXE 可能含旧凭据。公开发布使用经检查的新构建。打包脚本只检查 EXE 中的可见字符串和教程文本，压缩模块和运行库需另行核查。

