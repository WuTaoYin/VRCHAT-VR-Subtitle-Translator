# -*- mode: python ; coding: utf-8 -*-
# VR 字幕翻译器 PyInstaller onedir 打包配置。
#
# Build from the repository root with:
#   python -m PyInstaller scripts/xunfei_translator.spec --noconfirm --clean
#
# v1.19.1 变更：单链路强制单面板（split_panels 受 _dual_on() 约束）；set_visible 覆盖两个 handle；
# v1.19   变更：vr_overlay 双 overlay 上下分离（update_dual_split）；失败回退单面板；
#             split_panels/top_vertical/bottom_vertical 配置。打包不变。
# v1.6 打包关键点：
#   * uac_admin：**v1.94 起改为 False**（原来是 True）。
#     为什么会改：真机同一台机器、同一个 vrserver（同一 pid）实测 —— 用**普通权限**
#     跑 openvr.init 成功、字幕正常显示；而管理员进程 4 种模式全部报
#     InitError_Init_NoLogPath，且此时 vrpath 三项齐全、log 目录实测可写。
#     即：管理员进程里 vrclient 看到的路径环境与 vrserver 实际读取的不一致
#     （%LOCALAPPDATA% 归属/完整性级别任一即可解释），提权反而**制造**故障。
#     另外 uac_admin=True 会让进程一启动就是管理员，使主程序里那段
#     「SteamVR 需要提权才 relaunch_as_admin()」的智能判断永远走不到，
#     等于无条件强制提权 —— 与"按需提权"的初衷相反。
#     改 False 后：默认以 asInvoker 启动（与常见 SteamVR 匹配）；
#     若某用户的 SteamVR 确实是管理员，steamvr_requires_admin() 会返回 True，
#     主程序再用 ShellExecuteW(runas)+sys.exit 提权重启（**不是 execve**）。
#     注意：uac_admin=False 时不要设置 uac_uiaccess。
#   * soundcard：扬声器回环采集依赖它（纯 Python，运行时经 cffi 调 WASAPI）。
#     它自带的 __pyinstaller hook 会收集 cffi 需要的 .py.h 头文件；这里再把
#     soundcard / cffi 显式加进 hiddenimports 兜底。
#   * openvr：用的是纯 Python 包，运行时通过 importlib.resources 定位包内 DLL
#     （libopenvr_api_64.dll），再用 ctypes.cdll.LoadLibrary 加载 —— 因此必须把
#     openvr 包目录下的数据文件/DLL 一起收进包，collect_all('openvr') 正好满足。
#   * Pillow(PIL)：用于把文本渲染成 RGBA 贴图；PyInstaller 自带 hook-PIL，这里再
#     显式补充常用子模块 hiddenimports，确保 ImageFont 的 FreeType 绑定不缺失。
import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPEC).resolve().parent.parent
SRC = ROOT / 'src'
OPUS_DLL = Path(sys.prefix) / 'opus.dll'

# opus.dll 必须随包分发（opuslib 运行时按简单名加载）
binaries = [(str(OPUS_DLL), '.')] if OPUS_DLL.exists() else []
datas = []
hiddenimports = [
    'websocket',
    # 扬声器回环采集（soundcard 纯 Python + cffi 后端）
    'soundcard', 'cffi',
    # Pillow 子模块（文本渲染）
    'PIL', 'PIL.Image', 'PIL.ImageDraw', 'PIL.ImageFont', 'PIL.ImageFont.FreeTypeFont',
    # v1.22：外观窗口的实时预览走 ImageTk（函数内延迟导入，必须显式声明）
    'PIL.ImageTk', 'PIL.ImageFile', 'PIL.PngImagePlugin',
]

# openvr 需连包内 DLL 一起收集（数据文件方式），sounddevice/opuslib 同理
for _pkg in ('sounddevice', 'opuslib', 'openvr'):
    _ret = collect_all(_pkg)
    datas += _ret[0]
    binaries += _ret[1]
    hiddenimports += _ret[2]


a = Analysis(
    [str(SRC / 'xunfei_translator.py')],
    pathex=[str(SRC)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['scipy', 'torch', 'sklearn', 'pandas', 'matplotlib'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    # ⚠ v1.95 关键：exe 文件名必须是**纯 ASCII**。
    # 真机实测（同一份代码、同一个 onedir 结构、同一台机器）：
    #   · VRTrans_dir.exe            → init OK
    #   · VR字幕翻译器_v1.95内测版.exe → InitError_Init_NoLogPath
    # 原因：OpenVR/vrclient 用 ANSI 接口按「进程名」创建日志文件
    #   %LOCALAPPDATA%\openvr\logs\vrclient_<进程名>.txt，
    # 中文名在 ANSI 下创建失败 → 报 NoLogPath（且日志目录里根本不会出现该文件）。
    # 目录名可以是中文（已验证），只有 exe 文件名不行。
    name='VRSubtitleTranslator_v1.95',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    uac_admin=False,
)
# v1.95：onedir —— 必须整目录分发，不能只发 exe。
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='VR字幕翻译器_v1.95内测版',
)
