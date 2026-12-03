#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 提权辅助模块 —— 解决 SteamVR 管理员权限不匹配问题。

背景（已实测确证）：
    Steam 客户端自带 ``requireAdministrator`` manifest，在本机 UAC 设置
    （``ConsentPromptBehaviorAdmin=0``）下会**静默**提升为管理员；
    ``vrserver.exe`` / ``vrmonitor.exe`` 作为 steam.exe 的子进程同样具有管理员令牌。
    而本程序以普通用户身份运行时，OpenVR 的
    ``CSharedResourceNamespaceClient::Init()`` 会对 ``vrserver`` 的 PID 调用
    ``OpenProcess(SYNCHRONIZE | PROCESS_QUERY_INFORMATION, pid)``，
    非提权进程对管理员进程调用会返回 ``ERROR_ACCESS_DENIED (5)``，
    于是 ``WaitNamedPipe SteamVR_Namespace`` 每 1.1 秒无限重试并最终以
    ``InitError 121``（即 Win32 ``ERROR_SEM_TIMEOUT``）失败 —— VR 叠加层永远显示不出来。

本模块只提供"检测 + 静默提权重启 + 诊断"三项辅助能力，实现全部用 ctypes，
不引入任何新依赖。**所有函数都绝不会抛异常**（失败也绝不能让主程序崩溃）。
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from ctypes import wintypes

# 模块级标志：启动闸门检测到"必须提权但无法提权（用户取消等）"时置 True，
# 供主程序在日志区展示醒目提示（不参与任何配置读写，天然不会触发 _save_config）。
ELEVATION_BLOCKED = False

# ------------------------------------------------------------------ Win32 常量
SYNCHRONIZE = 0x00100000                     # PROCESS_ACCESS 之同步访问
PROCESS_QUERY_INFORMATION = 0x00000400       # 查询进程信息（OpenVR 使用）
PROCESS_QUERY_LIMITED_INFORMATION = 0x00001000
TOKEN_QUERY = 0x0008
TokenElevation = 20                          # TOKEN_INFORMATION_CLASS
ERROR_ACCESS_DENIED = 5                      # Win32 错误码（拒绝访问）

# OpenVR 实际使用的 access mask：SYNCHRONIZE | PROCESS_QUERY_INFORMATION
_OVR_ACCESS = SYNCHRONIZE | PROCESS_QUERY_INFORMATION  # == 0x100400

_STEAMVR_SERVER_NAME = "vrserver.exe"


def _decode_bytes(b) -> str:
    """稳健解码子进程输出字节流（中文 Windows 的 tasklist 输出为 GBK，非 UTF-8）。

    Args:
        b: 子进程 stdout 的原始字节串（可能为 None）。

    Returns:
        解码后的文本；全部编码都失败时用 ascii + replace 兜底。
    """
    if b is None:
        return ""
    for enc in ("utf-8", "gbk", "cp936", "latin-1"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    try:
        return b.decode("ascii", "replace")
    except Exception:
        return ""


def is_admin() -> bool:
    """判断当前进程是否已提权（管理员）。

    优先用 ``shell32.IsUserAnAdmin()``；失败则回退到
    ``OpenProcessToken`` + ``TokenElevation`` 查询。

    Returns:
        True 表示当前进程具有管理员权限；任何异常一律返回 False。
    """
    # 首选：IsUserAnAdmin（简单可靠，虽已标记 deprecated 但 Win32 仍支持）
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.IsUserAnAdmin.restype = wintypes.BOOL
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        pass

    # 回退：打开自身进程令牌，查询 TokenElevation
    try:
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        handle = wintypes.HANDLE()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), TOKEN_QUERY,
                                    ctypes.byref(handle)):
            return False
        try:
            elevated = ctypes.c_int(0)
            returned = wintypes.DWORD(0)
            ok = adv.GetTokenInformation(handle, TokenElevation,
                                         ctypes.byref(elevated),
                                         ctypes.sizeof(elevated),
                                         ctypes.byref(returned))
            return bool(elevated.value) if ok else False
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return False


def steamvr_server_pid() -> int | None:
    """查找 SteamVR 服务进程 ``vrserver.exe`` 的 PID。

    用 ``tasklist /FO CSV /NH`` 枚举进程（比 psutil 更少依赖）。注意本机是中文
    Windows，tasklist 输出为 GBK，必须多编码容错解码。

    Returns:
        vrserver.exe 的整数 PID；未运行或无法获取时返回 None。
    """
    try:
        proc = subprocess.run(["tasklist", "/FO", "CSV", "/NH"],
                              capture_output=True, timeout=12)
        raw = getattr(proc, "stdout", b"")
    except Exception:
        return None

    text = _decode_bytes(raw)
    want = _STEAMVR_SERVER_NAME.lower()
    for line in text.splitlines():
        if not line.strip():
            continue
        # tasklist CSV 形如： "vrserver.exe","1234","Console","1","12,345 K"
        parts = [p.strip().strip('"') for p in line.split('","')]
        if len(parts) < 2:
            continue
        if parts[0].strip('"').lower() != want:
            continue
        try:
            return int(parts[1].replace(",", "").strip())
        except Exception:
            continue
    return None


def steamvr_requires_admin() -> bool | None:
    """检测 SteamVR 是否正以管理员权限运行（即本程序是否必须提权）。

    实现对 ``vrserver.exe`` 的 PID 复刻 OpenVR 的调用：
    ``OpenProcess(SYNCHRONIZE | PROCESS_QUERY_INFORMATION, pid)``（mask == 0x100400）。

    Returns:
        True   —— OpenProcess 失败且 ``GetLastError() == 5``（ACCESS_DENIED），
                   说明 vrserver 已提权，本程序必须同样提权才能连接；
        False  —— 成功拿到句柄（对方非提权，或至少我们能访问）；
        None   —— vrserver 未运行（无从判断，此时无需提权，openvr 会自行拉起它），
                   或出现其它无法归类的错误。
    """
    pid = steamvr_server_pid()
    if not pid:
        return None

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        ctypes.set_last_error(0)
        handle = k32.OpenProcess(_OVR_ACCESS, False, int(pid))
        if handle:
            try:
                k32.CloseHandle(handle)
            except Exception:
                pass
            return False
        err = ctypes.get_last_error()
        if err == ERROR_ACCESS_DENIED:
            return True
        return None
    except Exception:
        return None


def relaunch_as_admin(argv=None) -> bool:
    """用 ``ShellExecuteW(..., "runas", ...)`` 以管理员身份重新启动本程序。

    - 打包（``sys.frozen``）时 ``sys.executable`` 即 exe，直接启动它；
      否则 ``sys.executable`` 是 python.exe，需把脚本路径放在参数最前面。
    - 参数用 ``subprocess.list2cmdline`` 处理，自动正确加引号（兼容含空格/中文路径）。
    - 本机 ``ConsentPromptBehaviorAdmin=0``，故不会弹 UAC 确认框，会静默提升。

    Args:
        argv: 命令行参数列表；None 时使用 ``sys.argv``。

    Returns:
        True 表示已成功拉起提权进程（ShellExecuteW 返回值 > 32）；
        否则 False（用户取消、被拒绝或任何异常）。
    """
    try:
        if argv is None:
            argv = list(sys.argv)
        argv = list(argv)

        if getattr(sys, "frozen", False):
            exe = sys.executable
            params = subprocess.list2cmdline(argv[1:])
            cwd = os.path.dirname(os.path.abspath(exe))
        else:
            exe = sys.executable
            script = os.path.abspath(argv[0]) if argv else ""
            params = subprocess.list2cmdline([script] + argv[1:])
            cwd = os.path.dirname(script) if script else os.getcwd()

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteW.restype = wintypes.HINSTANCE
        shell32.ShellExecuteW.argtypes = [
            wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
            wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int,
        ]
        result = shell32.ShellExecuteW(None, "runas", exe, params, cwd, 1)
        # HINSTANCE 以指针返回；NULL(0) 转成 None，其余为地址/错误码整数。
        value = 0 if result is None else int(result)
        return value > 32
    except Exception:
        return False


def elevation_report() -> str:
    """生成人类可读的一行提权诊断信息，供写入程序日志区。

    Returns:
        形如：
        "提权状态: 本进程=非管理员 / SteamVR(vrserver pid=1234)=需要管理员 / "
        "结论=不匹配，VR 叠加层将无法工作"
        任何异常都不会抛出，失败时返回 "提权状态: 检测失败（...）"。
    """
    try:
        admin = is_admin()
        pid = steamvr_server_pid()
        requires = steamvr_requires_admin()

        me = "管理员" if admin else "非管理员"

        if pid is None:
            vr = "SteamVR(vrserver)=未运行"
            conclusion = "无需提权（SteamVR 启动后会继承本进程权限）"
        elif requires is True:
            vr = f"SteamVR(vrserver pid={pid})=需要管理员"
            if admin:
                conclusion = "匹配，VR 叠加层可正常工作"
            else:
                conclusion = "不匹配，VR 叠加层将无法工作"
        elif requires is False:
            vr = f"SteamVR(vrserver pid={pid})=非管理员"
            conclusion = "匹配，VR 叠加层可正常工作"
        else:  # None：无法判定
            vr = f"SteamVR(vrserver pid={pid})=无法判定"
            conclusion = "无法判定，若 VR 字幕不显示请尝试以管理员身份运行"

        return f"提权状态: 本进程={me} / {vr} / 结论={conclusion}"
    except Exception as exc:  # noqa: BLE001 —— 诊断信息绝不抛异常
        return f"提权状态: 检测失败（{exc}）"


if __name__ == "__main__":
    # 直接运行本模块即打印一份诊断报告（调试用）
    print(elevation_report())
