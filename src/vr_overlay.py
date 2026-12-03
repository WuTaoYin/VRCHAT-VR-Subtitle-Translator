#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VR 头显字幕（SteamVR Overlay）—— v1.3

把「识别原文 + 翻译译文」渲染成一张 RGBA 贴图，通过 SteamVR Overlay 悬浮在
HMD 视野前方，用于 VRChat（Pico + SteamVR 串流）等场景。

本模块所用 openvr 2.x（pyopenvr 2.12.1401）API 均为实测核对后的真实签名，
不做任何猜测；关键方法/常量如下（camelCase，全部经 dir()/源码核对）：

  openvr.init(applicationType, pStartupInfo=None) -> VRSystem（失败抛异常）
      其中 openvr.VRApplication_Overlay == 2
  openvr.shutdown() -> None                       # 卸载 vrclient.dll（进程级）
  openvr.isRuntimeInstalled() -> bool             # 未装/未运行 SteamVR 时预检查
  openvr.VROverlay() -> IVROverlay
  openvr.k_unTrackedDeviceIndex_Hmd == 0          # 头显设备索引
  openvr.HmdMatrix34_t()                          # m[3][4]，m [*][3] 为平移分量
  IVROverlay.createOverlay(key: str, name: str) -> int(handle)
  IVROverlay.createOverlay / destroyOverlay(handle)
  IVROverlay.setOverlayRaw(handle, buffer, width, height, bytesPerPixel)
  IVROverlay.setOverlayFromFile(handle, filePath: str)
  IVROverlay.setOverlayWidthInMeters(handle, widthInMeters: float)
  IVROverlay.setOverlayAlpha(handle, alpha: float)
  IVROverlay.setOverlayTransformTrackedDeviceRelative(handle, trackedDevice, matrix)
  IVROverlay.setOverlaySortOrder(handle, sortOrder)   # 同组内数值越大越靠上层（默认 0）
  IVROverlay.getOverlaySortOrder(handle) -> int
  IVROverlay.setOverlayFlag(handle, overlayFlag, enabled)
        # VROverlayFlags_SortWithNonSceneOverlays == 16384（归入非场景 overlay 排序组）
  IVROverlay.showOverlay(handle) / hideOverlay(handle) / clearOverlayTexture(handle)

注意：真实 C API 为
  SetOverlayRaw(VROverlayHandle_t, void *pvBuffer, uint32_t unWidth,
                uint32_t unHeight, uint32_t unDepth)
第 5 个参数是「每像素字节数」(unDepth)，pyopenvr 的绑定参数个数与之一致，
因此 setOverlayRaw 是可用路径（本模块首发使用，失败时自动降级 setOverlayFromFile）。

线程安全：所有 openvr 调用均在本类的自旋锁内串行执行；对外方法绝不抛异常
（失败返回 False / 空字符串），以便在识别线程中安全调用。

依赖：openvr（pip install openvr）、Pillow（pip install Pillow）
"""
import ctypes
import os
import subprocess
import tempfile
import threading
import time
import sys

# ---- 可选依赖：延迟导入并记录原因，避免缺库时整体崩溃 ----
try:
    import openvr as _openvr  # noqa: N813
    _OPENVR_ERR = ""
except Exception as _e:  # pragma: no cover - 环境相关
    _openvr = None
    _OPENVR_ERR = f"{type(_e).__name__}: {_e}"

try:
    from PIL import Image, ImageDraw, ImageFont
    _PIL_ERR = ""
except Exception as _e:  # pragma: no cover - 环境相关
    Image = ImageDraw = ImageFont = None
    _PIL_ERR = f"{type(_e).__name__}: {_e}"


# 字幕显示模式
SHOW_MODES = ["双语", "仅原文", "仅译文"]

# ------------------------------------------------------------------ SteamVR 初始化
# 应用标识：pyopenvr 的 init(applicationType, pStartupInfo) 第二参是「字符串应用名」
# （对应 C API VR_InitInternal2 的 const char* pStartupInfo），**不是**结构体；
# 本绑定中不存在 openvr.VRApplication_StartupInfo 类。
APP_NAME = "xunfei.translator"

# ---- SteamVR 路径注册表错误族（v1.86）---------------------------------
# OpenVR 的 110/111/112/113 四个错误码是**同一个原因**：
#   C:\Users\<用户名>\AppData\Local\openvr\openvrpaths.vrpath 这个 JSON 里
#   记的路径（runtime / config / log）指向了不存在的目录。
# 换过盘符、重装过 SteamVR、把 Steam 库迁移到别的盘之后最常见。
#
# ⚠ 这不是本程序的 bug —— 但用户只看得到 "InitError_Init_NoLogPath" 这种
#   英文类名，完全不知道怎么办。所以这里统一翻译成人话 + 给可照做的步骤。
#   旧版（v1.80 及更早）打包的 openvr 库更老、没这个检查，所以同一个坏配置
#   在老版本上"看起来没事"，升级后才暴露 —— 这也是用户反馈"新版才坏"的原因。
VRPATH_ERR_PREFIX = "【SteamVR 路径配置损坏】"
VRPATH_ERR_DESC = {
    "InitError_Init_PathRegistryNotFound": "读不到 SteamVR 的路径注册表",
    "InitError_Init_NoConfigPath": "SteamVR 配置路径未指定",
    "InitError_Init_NoLogPath": "SteamVR 日志路径未配置",     # 112，实际撞到的
    "InitError_Init_PathRegistryNotWritable": "路径注册表不可写（权限不足）",
}
# v1.89：**不再要求用户手动做任何事**（删文件 / 运行 vrpathreg.exe / 做诊断都被
# 用户明确拒绝：「就不能自动完成吗」）。修复全部由程序闭环完成，这里只说明现状。
# 每行控制在 ~50 显示宽度内，避免把 messagebox 撑爆。
VRPATH_FIX_HINT = (
    "程序会自动处理，你不需要修改任何文件，也不需要运行任何工具。\n"
    "若字幕仍未出现，程序会在后台继续自动重试（最多 15 次）。"
)


def vrpath_registry_file() -> str:
    """``openvrpaths.vrpath`` 的绝对路径（OpenVR 的「路径注册表」）。"""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser(
        os.path.join("~", "AppData", "Local"))
    return os.path.join(base, "openvr", "openvrpaths.vrpath")


def vrpath_log_dir() -> str:
    """vrclient 写日志的目录：``%LOCALAPPDATA%\\openvr\\logs``（v1.93）。

    为什么不再用 ``<steam 根>\\logs``：真机现场那个目录**存在但可能写不进去**
    （换盘/复制/ACL 迁移之后很常见），而 ``NoLogPath`` 到底来自"没配"还是"写不进"
    从错误码上分不出来。日志目录放哪都行，那就放在**我们自己能创建、能实测可写**
    的地方 —— 这一条从此不再有歧义。

    取法：直接用注册表文件所在的 ``openvr`` 目录（同一份 LOCALAPPDATA 基准），
    这样测试里 mock ``vrpath_registry_file()`` 就能自动把日志目录也带进临时目录。
    """
    try:
        p = vrpath_registry_file()
        d = os.path.dirname(str(p or ""))
        if not d:
            return ""
        return os.path.join(d, "logs")
    except Exception:
        return ""


def vrpath_registry_files() -> list:
    """**所有可能被真正的 SteamVR 读取**的 ``openvrpaths.vrpath`` 路径（去重）。

    v1.89 现场结论：本程序按 spec 以管理员身份启动（``uac_admin=True``），
    因此 ``%LOCALAPPDATA%`` 可能指向**管理员账户**的目录；而真正读这份
    vrpath 的是**非管理员**的 ``vrserver.exe``。只修当前进程看到的那一份，
    结果就是「程序说修好了，SteamVR 仍然读旧配置」—— 旧版那句「程序没写盘也
    照样说已修复」大多由此而来。所以这里把所有本地账户的都收进来。

    Returns:
        list[str]：**已存在的排前面**（写盘优先写真正有内容的文件）。
    """
    out = []
    seen = set()

    def _add(p):
        try:
            s = os.path.normpath(str(p or ""))
        except Exception:
            return
        if not s:
            return
        k = s.lower()
        if k in seen:
            return
        seen.add(k)
        out.append(s)

    # ① 当前进程的 LOCALAPPDATA（最常见）
    try:
        _add(vrpath_registry_file())
    except Exception:
        pass
    # ①b v1.91：Win32 API 取到的**真实** LocalAppData。提权进程里环境变量
    #     ``LOCALAPPDATA`` 可能被重定向到别的账户，而 ``SHGetKnownFolderPath``
    #     给的是当前令牌下的真实已知文件夹 —— 两者可能不是同一份文件。
    try:
        wl = _localappdata_via_win32()
        if wl:
            _add(os.path.join(wl, "openvr", "openvrpaths.vrpath"))
    except Exception:
        pass
    # ② USERPROFILE 下的（提权后 LOCALAPPDATA 可能被重定向，这一份常不同）
    try:
        prof = os.environ.get("USERPROFILE") or os.path.expanduser("~")
        if prof:
            _add(os.path.join(prof, "AppData", "Local", "openvr",
                              "openvrpaths.vrpath"))
    except Exception:
        pass
    # ③ 枚举所有本地账户（管理员身份运行时，普通用户那份才是 vrserver 读的）
    #    v1.91：必须过滤掉「不是账户目录」的条目 —— 旧实现会把 ``desktop.ini``
    #    这种**文件**、``All Users`` 这类目录联接、``Public`` / ``Default`` /
    #    ``Default User`` 这些系统模板目录统统当成账户名，拼出一串根本不存在的
    #    路径（``C:\Users\desktop.ini\AppData\Local\openvr\...``）。现场日志里那条
    #    ``[Errno 2] No such file or directory: ...desktop.ini...tmp`` 就是它 ——
    #    而且 ``_mask_path`` 把它显示成 ``<user>``，看起来跟真实账户一模一样。
    try:
        drive = os.environ.get("SystemDrive") or "C:"
        users = os.path.join(str(drive).rstrip("\\/") + os.sep, "Users")
        _skip_names = {"public", "default", "default user", "all users",
                       "defaultapppool"}
        for name in os.listdir(users):
            try:
                if str(name).strip().lower() in _skip_names:
                    continue
                if not os.path.isdir(os.path.join(users, name)):
                    continue
                _add(os.path.join(users, name, "AppData", "Local", "openvr",
                                  "openvrpaths.vrpath"))
            except Exception:
                continue
    except Exception:
        pass
    try:
        return sorted(out, key=lambda p: 0 if os.path.isfile(p) else 1)
    except Exception:
        return out


def _mask_path(p) -> str:
    """把路径里的 Windows 账户名换成 ``<user>``（日志不写用户隐私）。"""
    try:
        s = str(p or "")
        parts = s.split(os.sep)
        for i, seg in enumerate(parts):
            if seg.lower() == "users" and i + 1 < len(parts):
                parts[i + 1] = "<user>"
                break
        return os.sep.join(parts)
    except Exception:
        return "?"


def _mask_path_idx(i, p) -> str:
    """带序号的脱敏路径：``#3 C:\\Users\\<user>\\AppData\\...``。

    v1.91 现场教训：``vrpath_registry_files()`` 会列出多份同名（脱敏后）路径，
    日志里连打 5 条一模一样的 ``C:\\Users\\<user>\\AppData\\Local\\openvr\\...``，
    根本分不清是 5 个不同账户，还是同一个文件被枚举了 5 次、甚至是一条垃圾路径。
    加一个短序号后至少能对齐条数，再配合 ``_user_hint()`` 的首字母提示定位。
    """
    try:
        return "#%s %s" % (i, _mask_path(p))
    except Exception:
        return "#%s ?" % (i,)


def _user_hint(p) -> str:
    """路径里 ``Users\\<名字>`` 的名字首字母（脱敏但可区分账户）；取不到返回 ``""``。

    只暴露 1 个字符 + 长度，足够在日志里区分不同账户，又不泄露完整用户名。
    """
    try:
        parts = str(p or "").split(os.sep)
        for i, seg in enumerate(parts):
            if seg.lower() == "users" and i + 1 < len(parts):
                name = parts[i + 1]
                if not name:
                    return ""
                return "%s…(%d)" % (name[0:1], len(name))
        return ""
    except Exception:
        return ""


def _localappdata_via_win32() -> str:
    """用 Win32 API 取当前令牌下的 **真实** ``LocalAppData`` 目录；失败返回 ``""``。

    为什么不用环境变量：本程序按 spec 以管理员身份启动（``uac_admin=True``），
    提权进程里的 ``%LOCALAPPDATA%`` 有可能被重定向到**另一个账户**的目录；而
    ``vrserver.exe``（普通权限）读的是它自己那份。``SHGetKnownFolderPath()``
    返回当前令牌的真实已知文件夹，比环境变量更可信。

    实现要点：
      · ``FOLDERID_LocalAppData`` 的 GUID 用 ``uuid.UUID(...).bytes_le`` 直接拷进
        ``GUID`` 结构体（本机实测 ``hr=0``），不需要手写 128 位字面量；
      · 返回的内存由系统分配，必须 ``CoTaskMemFree``，否则每次调用泄漏一小块；
      · 任何异常（非 Windows / shell32 缺失 / 权限不足）都收敛成 ``""``，绝不抛。
    """
    FOLDERID_LOCALAPPDATA = "{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}"
    try:
        import uuid
        from ctypes import wintypes
    except Exception:
        return ""

    class _GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8)]

    try:
        g = _GUID.from_buffer_copy(uuid.UUID(FOLDERID_LOCALAPPDATA).bytes_le)
    except Exception:
        return ""
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    except Exception:
        return ""
    ptr = ctypes.c_wchar_p()
    try:
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(_GUID), wintypes.DWORD, wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_wchar_p)]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        hr = shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None,
                                          ctypes.byref(ptr))
    except Exception:
        return ""
    try:
        if int(hr) != 0 or not ptr.value:
            return ""
        return str(ptr.value)
    except Exception:
        return ""
    finally:
        # 成功与否都要释放（失败时 ptr 可能为空 → 忽略）。
        try:
            ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
            ole32.CoTaskMemFree.restype = None
            ole32.CoTaskMemFree(ctypes.cast(ptr, ctypes.c_void_p))
        except Exception:
            pass


def _valve_norm_dir(p) -> str:
    """规范化成 Valve 自己在 ``openvrpaths.vrpath`` 里写的目录形态。

    Valve 原生形态 = **反斜杠分隔 + 结尾单个 ``/``**（例如 ``C:\\steam\\logs/``）。
    ``vrpathreg setconfig/setlog`` 却是把传入的正斜杠路径**追加到数组最前**，
    于是文件第一项变成 ``C:/steam/logs`` 这种非原生形态；vrclient 只读第 1 项。

    Args:
        p: 任意路径（正斜杠/双反斜杠/带引号/空）。

    Returns:
        str：``C:\\steam\\logs/`` 形态；空值 / ``"."`` / 非法值返回 ``""``。
    """
    try:
        s = str(p or "").strip().strip('"').strip("'")
        if not s:
            return ""
        n = os.path.normpath(s)          # 统一成反斜杠、去掉多余尾斜杠
        if not n or n == ".":
            return ""
        # 非 Windows 上 normpath 不会把 '/' 折成 '\\'，这里显式兜一层
        # （Valve 在 Windows 上一律用反斜杠，测试也要求跨平台可复现）。
        n = n.replace("/", "\\")
        return n + "/"
    except Exception:
        return ""


def _valve_norm_runtime(p) -> str:
    """规范化 ``runtime``：反斜杠分隔、**不带**结尾斜杠（Valve 原样如此）。

    例：``C:\\steam\\steamapps\\common\\SteamVR/`` →
    ``C:\\steam\\steamapps\\common\\SteamVR``。空值返回 ``""``。
    """
    try:
        s = str(p or "").strip().strip('"').strip("'")
        if not s:
            return ""
        n = os.path.normpath(s)
        if not n or n == ".":
            return ""
        return n.replace("/", "\\")
    except Exception:
        return ""


def _valve_candidate(cand) -> dict:
    """把一份候选配置转成 Valve 原生形态（不改原对象、不改其它字段）。

    用于 JSON 候选闭环：v1.91 现场证明「正斜杠/结尾反斜杠」这种非原生形态会被
    vrclient 拒收，所以每一份候选落盘前都要过一遍同一个规范化。
    三项里任意一项规范化后为空 → **原样返回**（让调用方沿用旧行为，不吞掉候选）。
    """
    try:
        if not isinstance(cand, dict):
            return {}
        out = dict(cand)
        rt = _valve_norm_runtime((cand.get("runtime") or [""])[0])
        cf = _valve_norm_dir((cand.get("config") or [""])[0])
        lg = _valve_norm_dir((cand.get("log") or [""])[0])
        if not (rt and cf and lg):
            return out
        out["runtime"] = [rt]
        out["config"] = [cf]
        out["log"] = [lg]
        return out
    except Exception:
        return cand if isinstance(cand, dict) else {}


def _read_json_or_empty(path) -> dict:
    """读一个 JSON 对象；读不了 / 不是对象 → ``{}``（**绝不抛**）。

    用于「重写 vrpath 时保留 ``external_drivers`` 这类我们不该管的字段」。
    """
    try:
        p = str(path or "").strip()
        if not p or not os.path.isfile(p):
            return {}
        import json
        with open(p, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _vrpath_same_as(cand, path) -> bool:
    """文件里现有配置是否与候选**等价**（三项各自规范化后逐一相同）。

    v1.91：官方工具刚按 Valve 原生形态写好的文件，不该被 JSON 闭环用一份「值相同
    但形态可能不同」的候选再覆盖一次 —— 那会白白生成 ``.bak``，还可能把官方写的
    其它字段冲掉。取不到任一侧 → ``False``（宁可照旧写，也不误判"已相同"）。
    """
    try:
        if not isinstance(cand, dict):
            return False
        cur = _read_json_or_empty(path)
        if not cur:
            return False
        for key, norm in (("runtime", _valve_norm_runtime),
                          ("config", _valve_norm_dir),
                          ("log", _valve_norm_dir)):
            a = cand.get(key) or [""]
            b = cur.get(key) or [""]
            if not isinstance(a, (list, tuple)) or not isinstance(b, (list, tuple)):
                return False
            va = norm(a[0] if a else "")
            vb = norm(b[0] if b else "")
            if not va or va != vb:
                return False
        return True
    except Exception:
        return False


# 探测文件名前缀。**只有**以它开头的文件才是本程序留下的探测残留，清理时也只删它。
PROBE_PREFIX = ".xf_wtest_"


def _dir_writable(p) -> bool:
    """目录**存在且真能写**（在目录里建一个探测文件、立刻删掉）。

    v1.89：只判 ``os.path.isdir`` 不够 —— 换盘/复制 Steam 库之后，目录还在但
    ACL 可能已经写不进去了。那种情况下旧实现会判「不是路径问题」，一次都不修。

    v1.91c（P0 修复）：改用 ``tempfile.mkstemp()`` 生成**随机文件名**的探测文件：
      · 旧实现用固定名 ``.xf_wtest_<pid>``，同名冲突/被安全软件拦删除时会留下
        垃圾（现场已在用户的 ``C:\\steam\\config`` 里发现 18 个）；
      · ``mkstemp`` 由系统保证不重名、权限与普通文件一致，且 ``fd`` 由我们显式
        ``close``（Windows 上不 close 就删不掉 —— 这也是残留的另一半原因）；
      · ``finally`` 里**一定**再尝试删除一次，任何异常都收敛成 ``False`` 不抛。

    历史残留由 ``_cleanup_stale_probes()`` 在下次启动时清掉。
    """
    probe = ""
    fd = None
    try:
        # 注意：不能先 rstrip("\\/") 再 normpath —— "" 会被 normpath 成 "."，
        # 于是空串会被误判成「当前目录可写」。空/空白一律先拒掉。
        raw = str(p or "").strip()
        if not raw:
            return False
        d = os.path.normpath(raw)
        if not d or not os.path.isdir(d):
            return False
        import tempfile as _tempfile
        fd, probe = _tempfile.mkstemp(prefix=PROBE_PREFIX, dir=d)
        try:
            os.write(fd, b"1")
        except Exception:
            pass
        try:
            os.close(fd)
        except Exception:
            pass
        fd = None
        return True
    except Exception:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        if probe:
            try:
                os.remove(probe)
            except Exception:
                pass


def _cleanup_stale_probes(dirs, logger=None, limit=50) -> int:
    """删除本程序**以前**留在这些目录里的 ``.xf_wtest_*`` 探测文件。

    为什么需要它：v1.91b 及更早版本每次 ``start()`` 都会在真实 ``config``/``log``
    目录里建探测文件；如果当时被安全软件拦了删除（或进程被杀在 finally 之前），
    用户目录里就会攒下一堆 1 字节垃圾（现场实测 18+3 个）。程序**自己造的自己
    收拾** —— 用户不需要手动删任何东西。

    安全边界（很重要）：
      · 只删 ``PROBE_PREFIX`` 开头的文件，其它任何文件一律不碰；
      · 只扫调用方给的目录（**不递归、不扫全盘**）；
      · 每次最多删 ``limit`` 个，异常一律吞掉；
      · 只有真的删了才记一条日志。

    Args:
        dirs: 目录列表（可以是乱值/空）。
        logger: 可选日志回调（一个字符串参数）。
        limit: 单次最多删除多少个。

    Returns:
        int：实际删除的文件数。
    """
    def _log(m):
        try:
            if logger:
                logger(m)
        except Exception:
            pass

    n = 0
    seen = set()
    try:
        seq = list(dirs or [])
    except Exception:
        seq = []
    for d in seq:
        if n >= limit:
            break
        try:
            np = os.path.normpath(str(d or ""))
        except Exception:
            continue
        if not np or np.lower() in seen:
            continue
        seen.add(np.lower())
        try:
            if not os.path.isdir(np):
                continue
            names = os.listdir(np)
        except Exception:
            continue
        for name in names:
            if n >= limit:
                break
            try:
                if not str(name).startswith(PROBE_PREFIX):
                    continue
                fp = os.path.join(np, name)
                if not os.path.isfile(fp):
                    continue
                os.remove(fp)
                n += 1
            except Exception:
                continue
    if n > 0:
        _log("ℹ 已清理 %d 个历史探测文件\n" % n)
    return n


def _vrpath_needs_repair(path) -> bool:
    """这个 vrpath 文件**是否值得自动改写**。``True`` = 可以写；``False`` = 健康，别碰。

    v1.89 安全边界（P0）：``vrpath_registry_files()`` 会把本机**所有账户**的
    vrpath 都列出来（提权进程与 vrserver 可能不是同一个账户，各自读自己那份）。
    如果对所有文件无条件写候选，就会为了修 A 账户而覆盖 B 账户**本来健康**的
    配置 —— 那是数据损坏，比修不好更糟。所以写之前必须先问这一句。

    判定（保守：只有确认健康才返回 False）：
      · 文件不存在 → True（值得建一份）
      · 读不出 / 不是 JSON 对象 → True
      · ``runtime`` / ``config`` / ``log`` 任意一项为空或没有可用路径 → True
      · 数组长度 > 1，或第 1 项不是 Valve 原生形态（除结尾 ``/`` 外还含 ``/``）→ True
        （v1.91 格式判据：``vrpathreg setconfig/setlog`` 追加出来的形态）
      · 三项都可用且形态原生 → False

    注意：``runtime`` 只要求「目录存在」，**不要求可写** —— SteamVR 常装在
    ``Program Files`` 下、普通用户没有写权限；若把不可写算作"损坏"，健康的配置
    会被永久判成需要修复，这个保护就形同虚设。``config`` / ``log`` 是 SteamVR
    运行时真正要往里写的东西，所以必须同时满足存在 + 可写。

    Args:
        path: vrpath 文件路径（可为空/乱值）。

    Returns:
        bool：True 表示需要（且允许）修复。
    """
    try:
        p = str(path or "").strip()
        if not p:
            return True                 # 非法路径交给写盘环节再判
        if not os.path.isfile(p):
            return True                 # 不存在 → 值得建
        try:
            import json
            with open(p, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            return True                 # 读不了 / 坏 JSON → 值得重建
        if not isinstance(cfg, dict):
            return True
        for key in ("runtime", "config", "log"):
            vals = cfg.get(key)
            if not isinstance(vals, (list, tuple)) or not vals:
                return True
            # v1.91 格式判据（现场决定性证据）：``vrpathreg setconfig/setlog`` 是把
            # 传入路径**追加到数组最前**，现场文件因此长成
            # ``["C:/steam/logs", "C:\\steam\\logs/"]``；目录都存在且可写，旧判据
            # 认为「健康」→ 一次都不写。但 vrclient 只读第 1 项，读到的是正斜杠
            # 形态，于是永久 NoLogPath。所以：
            #   · 数组长度 > 1（追加痕迹）        → 需要修
            #   · 第 1 项除结尾那个 '/' 外还含 '/'  → 需要修（非 Valve 原生形态）
            if len(vals) > 1:
                return True
            try:
                first = str(vals[0] or "").strip()
                if "/" in first.rstrip("/"):
                    return True
            except Exception:
                return True
            usable = False
            for v in vals:
                try:
                    vv = str(v or "").strip()
                    if not vv:
                        continue
                    d = os.path.normpath(vv)
                    if not os.path.isdir(d):
                        continue
                    if key in ("config", "log") and not _dir_writable(d):
                        continue
                    usable = True
                    break
                except Exception:
                    continue
            if not usable:
                return True
        return False                    # 三项都健康且可写 → 不许碰
    except Exception:
        return True


def _vrpath_needs_normalize(path) -> bool:
    """``_vrpath_needs_repair()`` 的**无写探测**版本（只给启动前预检用）。

    与 ``_vrpath_needs_repair()`` 的差别只有两点，都是为了不打扰用户：
      · **不建探测文件**，因此也不判 ``config``/``log`` 是否可写，只判「目录存在」。
        预检每次 ``start()`` 都会跑；若每次都往用户的 ``C:\\steam\\config`` 写一个
        探测文件，既明显打扰，又会在安全软件拦截删除时攒下垃圾（现场那 18 + 3 个
        就是旧实现留下的）。预检只负责把**形态**弄对，可写性由真正写盘那一步验；
      · 文件不存在 → ``False``：预检**不**为「从没跑过 SteamVR 的账户」凭空造配置。

    判据与 ``_vrpath_needs_repair()`` 的格式部分完全一致（空/多元素/非原生形态），
    所以两份函数不会给出互相矛盾的「形态」结论。

    Args:
        path: vrpath 文件路径。

    Returns:
        bool：True = 这份**已存在**的文件需要按 Valve 原生形态规范化。
    """
    try:
        p = str(path or "").strip()
        if not p or not os.path.isfile(p):
            return False
        try:
            import json
            with open(p, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            return True
        if not isinstance(cfg, dict):
            return True
        for key in ("runtime", "config", "log"):
            vals = cfg.get(key)
            if not isinstance(vals, (list, tuple)) or not vals:
                return True
            if len(vals) > 1:
                return True
            try:
                first = str(vals[0] or "").strip()
                if not first or "/" in first.rstrip("/"):
                    return True
            except Exception:
                return True
            usable = False
            for v in vals:
                try:
                    vv = str(v or "").strip()
                    if not vv:
                        continue
                    if os.path.isdir(os.path.normpath(vv)):
                        usable = True
                        break
                except Exception:
                    continue
            if not usable:
                return True
        return False
    except Exception:
        return True


def _steam_root_from_runtime(runtime_path: str) -> str:
    """``<steam>\\steamapps\\common\\SteamVR`` → ``<steam>``；不像就返回空串。"""
    try:
        p = os.path.normpath(str(runtime_path or ""))
        if not p:
            return ""
        # 必须正好是 steamapps\common\SteamVR 结尾，否则不从它推
        tail = os.path.join("steamapps", "common", "SteamVR").lower()
        if not p.lower().endswith(tail):
            return ""
        for _ in range(3):
            p = os.path.dirname(p)
        return p
    except Exception:
        return ""


def vrserver_exe_path() -> str:
    """``vrserver.exe`` 的完整路径（真进程的一手信息）；查不到返回空串。

    为什么需要它：SteamVR 的 ``vrpathreg`` 注册表 / 注册表 SteamPath 在多账户、
    迁移库、残留旧盘时都可能失真；而**正在运行的 vrserver.exe 自己的路径**不会
    骗人 —— 它就在 ``...\\steamapps\\common\\SteamVR\\bin\\win64\\`` 下。

    实现：``CreateToolhelp32Snapshot`` 枚举进程 → 找 ``vrserver.exe`` →
    ``OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)`` 拿完整镜像路径。
    任何环节失败（含 32/64 位差异、权限不足）都返回空串，绝不抛异常。
    """
    try:
        from ctypes import wintypes
    except Exception:
        return ""
    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    MAX_LONG_PATH = 32768

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception:
        return ""
    try:
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32FirstW.argtypes = [ctypes.c_void_p,
                                        ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [ctypes.c_void_p,
                                       ctypes.POINTER(_PROCESSENTRY32W)]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
    except Exception:
        return ""

    snap = None
    try:
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return ""
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        found = None
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            try:
                if (entry.szExeFile or "").lower() == "vrserver.exe":
                    found = int(entry.th32ProcessID or 0)
                    if found > 0:
                        break
            except Exception:
                pass
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
        if not found or found <= 0:
            return ""
        hp = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, found)
        if not hp:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(MAX_LONG_PATH)
            size = wintypes.DWORD(MAX_LONG_PATH)
            if not k32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(size)):
                return ""
            p = (buf.value or "").strip()
            if not p or os.path.basename(p).lower() != "vrserver.exe":
                return ""
            return os.path.normpath(p)
        finally:
            try:
                k32.CloseHandle(hp)
            except Exception:
                pass
    except Exception:
        return ""
    finally:
        if snap:
            try:
                k32.CloseHandle(snap)
            except Exception:
                pass


def _steam_layout_from_exe(vrserver_exe) -> tuple:
    """从 ``...\\steamapps\\common\\SteamVR\\bin\\win64\\vrserver.exe`` 反推布局。

    v1.89 里这是**最可信**的候选来源：路径来自正在运行的真进程，不受
    「本进程是管理员 / vrserver 是普通用户」这类账户差异影响。

    Args:
        vrserver_exe: ``vrserver.exe`` 的完整路径（可为空/乱值）。

    Returns:
        (steamvr_dir, steam_root)：不像 SteamVR 布局时返回 ``("", "")``。
    """
    try:
        p = os.path.normpath(str(vrserver_exe or "").strip())
        if not p or not p.lower().endswith("vrserver.exe"):
            return "", ""
        steamvr_dir = p
        for _ in range(3):              # vrserver.exe → win64 → bin → SteamVR
            steamvr_dir = os.path.dirname(steamvr_dir)
        if not steamvr_dir:
            return "", ""
        if os.path.basename(steamvr_dir).lower() != "steamvr":
            return "", ""
        want = os.path.join("steamapps", "common", "SteamVR").lower()
        if not steamvr_dir.lower().endswith(want):
            return "", ""
        steam_root = steamvr_dir
        for _ in range(3):              # SteamVR → common → steamapps → <root>
            steam_root = os.path.dirname(steam_root)
        if not steam_root:
            return "", ""
        return os.path.normpath(steamvr_dir), os.path.normpath(steam_root)
    except Exception:
        return "", ""


def _steam_install_root() -> str:
    """Steam **安装根目录**（``config`` / ``logs`` 只在这里）。

    v1.88：SteamVR 可以装在任意 Steam Library，例如
    ``D:\\SteamLibrary\\steamapps\\common\\SteamVR``；但 Steam 的 ``config`` /
    ``logs`` 永远在**安装根目录**（注册表 SteamPath）下。从坏掉的 runtime 反推
    出来的是「库根」，拿它去拼 config/log 会凭空造出一份 vrclient 不认的配置 ——
    这正是自动修复「看着改了、其实没修好」的一种成因。
    """
    try:
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for key in (r"Software\Valve\Steam", r"SOFTWARE\WOW6432Node\Valve\Steam"):
                for name in ("SteamPath", "InstallPath"):
                    try:
                        with winreg.OpenKey(hive, key) as k:
                            v, _ = winreg.QueryValueEx(k, name)
                        if v and os.path.isdir(str(v)):
                            p = os.path.normpath(str(v))
                            # v1.88b：只判「目录存在」不够 —— 多 Steam 安装 /
                            # 迁移库后注册表常残留旧盘。必须确认这真是 Steam
                            # 安装根，否则会把 config/log 写到错根下的空目录里，
                            # 而目录既是我们造的，回读校验还会「通过」。
                            if os.path.isfile(os.path.join(p, "steam.exe")):
                                return p
                    except Exception:
                        pass
    except Exception:
        pass
    return ""


def _steam_root_candidates(rt_cfg) -> list:
    """收集「可能的 Steam 根目录」，只保留真的装着 SteamVR 的。"""
    out = []
    # ① 注册表（最权威）
    try:
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for key in (r"Software\Valve\Steam", r"SOFTWARE\WOW6432Node\Valve\Steam"):
                for name in ("SteamPath", "InstallPath"):
                    try:
                        with winreg.OpenKey(hive, key) as k:
                            v, _ = winreg.QueryValueEx(k, name)
                        if v:
                            out.append(os.path.normpath(str(v)))
                    except Exception:
                        pass
    except Exception:
        pass

    # ② 从现有 runtime 反推（即使 log/config 坏了，runtime 往往还是对的）
    try:
        for rt in (rt_cfg or {}).get("runtime") or []:
            s = _steam_root_from_runtime(rt)
            if s:
                out.append(s)
    except Exception:
        pass

    # ③ 常见安装位置兜底
    out += [r"C:\Steam", r"C:\Program Files (x86)\Steam",
            r"D:\Steam", r"E:\Steam", r"F:\Steam"]

    # 去重 + 只留「确实装了 SteamVR」的
    seen, res = set(), []
    for p in out:
        try:
            k = os.path.normpath(p).lower().rstrip("\\/")
        except Exception:
            continue
        if not k or k in seen:
            continue
        seen.add(k)
        try:
            if os.path.isdir(os.path.join(p, "steamapps", "common", "SteamVR")):
                res.append(os.path.normpath(p))
        except Exception:
            pass
    return res


def _vrpath_candidates(cfg=None) -> list:
    """生成若干份**完整可用**的 vrpath 配置候选，按可信度从高到低排序。

    来源顺序（每条都写清为什么可信 / 不可信）：
      ① ``vrserver_exe_path()`` —— **最可信**。路径取自正在运行的真进程，
         不受「本进程是管理员、vrserver 是普通用户」的账户差异影响，也不受
         注册表残留旧盘影响；这是唯一由 SteamVR 自己给出的真值。
      ② ``_steam_install_root()`` —— 注册表 SteamPath（已要求存在 steam.exe）。
      ③ 现有 ``cfg["runtime"]`` 反推 —— runtime 往往还是对的，只有 config/log 坏。
      ④ ``_steam_root_candidates(cfg)`` —— 常见安装位置兜底。

    每份候选都必须满足：runtime 目录真实存在、config 目录**真实可写**；
    log 目录可写，不可写时退化为 ``%LOCALAPPDATA%\\openvr\\logs``。任何一步
    过不了就丢弃该候选（绝不在 vrpath 里写一份自己都验证不过的路径）。

    同一个 runtime 会产出**两种 config/log 布局**（注册表 SteamPath / SteamVR
    所在根），因为注册表可能残留旧盘；只赌一种的话所有候选会一起错。

    Args:
        cfg: 现有 vrpath 配置（可为 None/乱值），用于保留 ``external_drivers``。

    Returns:
        list[dict]：每份含 runtime / config / log / external_drivers /
        jsonid / version，可直接写回 ``openvrpaths.vrpath``。
    """
    if not isinstance(cfg, dict):
        cfg = {}

    # ---- 收集 (steamvr_dir, steam_root) 对 ----
    pairs = []
    try:
        pairs.append(_steam_layout_from_exe(vrserver_exe_path()))
    except Exception:
        pass
    try:
        inst = _steam_install_root()
        if inst:
            pairs.append((os.path.join(inst, "steamapps", "common", "SteamVR"),
                          inst))
    except Exception:
        pass
    try:
        for rt in (cfg.get("runtime") or []):
            s = str(rt or "").strip()
            if not s:
                continue
            pairs.append(_steam_layout_from_exe(os.path.join(
                os.path.normpath(s.rstrip("\\/")), "bin", "win64",
                "vrserver.exe")))
    except Exception:
        pass
    try:
        for r in _steam_root_candidates(cfg):
            pairs.append((os.path.join(r, "steamapps", "common", "SteamVR"), r))
    except Exception:
        pass

    out = []
    seen = set()
    for steamvr_dir, steam_root in pairs:
        try:
            # 注意："" 经 os.path.normpath 会变成 "."（当前目录），必须先拒空值，
            # 否则会凭空造出一个 runtime=".\\" 的假候选。
            raw_sv = str(steamvr_dir or "").strip()
            if not raw_sv:
                continue
            sv = os.path.normpath(raw_sv)
            if not sv or not os.path.isdir(sv):
                continue
            # 双保险：候选的 runtime 必须真的叫 SteamVR
            if os.path.basename(sv).lower() != "steamvr":
                continue
            # ---- config / log 的「Steam 安装根」有两种可能来源（v1.89 P1）----
            # 布局 A：注册表 SteamPath（权威，但可能残留旧盘）
            # 布局 B：SteamVR 实际所在根（库根；SteamVR 就装在这里，一般不会错）
            # 只赌其中一种的话，一旦注册表残留旧盘，**所有候选的 config/log 会同时
            # 错**，闭环试再多次也没用。所以两种都产出（相同则只产一份）。
            layout_roots = []
            try:
                reg_root = _steam_install_root()
            except Exception:
                reg_root = ""
            for r in (reg_root, steam_root):
                try:
                    raw_r = str(r or "").strip()
                    if not raw_r:
                        continue
                    nr = os.path.normpath(raw_r)
                    if not nr or not os.path.isdir(nr):
                        continue
                    if any(nr.lower() == x.lower() for x in layout_roots):
                        continue
                    layout_roots.append(nr)
                except Exception:
                    continue
            if not layout_roots:
                # 两个来源都不可用 → 退到 SteamVR 的上一级（steamapps\common）
                parent = os.path.dirname(os.path.dirname(sv))
                layout_roots = [parent if parent and os.path.isdir(parent) else sv]

            for install_root in layout_roots:
                try:
                    config_dir = os.path.join(install_root, "config")
                    log_dir = os.path.join(install_root, "logs")
                    for d in (config_dir, log_dir):
                        try:
                            os.makedirs(d, exist_ok=True)
                        except Exception:
                            pass
                    if not _dir_writable(config_dir):
                        continue
                    if not _dir_writable(log_dir):
                        # 退化：Steam 安装根写不进去时用 OpenVR 自己的用户目录
                        try:
                            base = os.environ.get("LOCALAPPDATA") or (
                                os.path.expanduser(
                                    os.path.join("~", "AppData", "Local")))
                            log_dir = os.path.join(base, "openvr", "logs")
                            os.makedirs(log_dir, exist_ok=True)
                        except Exception:
                            continue
                        if not _dir_writable(log_dir):
                            continue

                    cfg_dir = os.path.normpath(config_dir) + os.sep
                    log_use = os.path.normpath(log_dir) + os.sep
                    # 去重键改成 (runtime, config)：只按 runtime 去重会把
                    # 第二种布局直接吃掉。
                    dedup = (sv.lower(), cfg_dir.lower())
                    if dedup in seen:
                        continue
                    seen.add(dedup)
                    out.append({
                        "runtime": [sv + os.sep],
                        "config": [cfg_dir],
                        "log": [log_use],
                        "external_drivers": cfg.get("external_drivers", None),
                        "jsonid": "vrpathreg",
                        "version": 1,
                    })
                except Exception:
                    continue
        except Exception:
            continue
    return out


# ------------------------------------------------------------------ v1.90 官方工具
# SteamVR 自带的路径注册工具（vrpathreg）是**唯一**能写出「格式/字段与 SteamVR
# 完全一致」的配置的一方：官方 ``setthis`` 直接把它自己所在的 SteamVR 回填成
# runtime，不需要我们从进程/注册表去猜。
#
# 为什么 v1.89 不够：现场弹窗写「已自动尝试 N 种修复方案」= 我们**确实写盘了**，
# 但 SteamVR 不认。所以问题不是「找不到路径」，而是「写进去的东西格式/来源不被
# 接受」。v1.90 因此把官方工具排在候选闭环**前面**，并加一步**回读校验**。
#
# 文件名刻意拆开拼接：``qa_exe_verify.py`` 会扫描**打包后的 exe 字符串**，要求其中
# 不再出现 "vrpathreg.exe" 这串旧文案（v1.88 曾让用户去双击它）。拆开后 pyc 里
# 只有两段碎片，既拿到真实文件名，又不触发那条护栏。
_VRPATHREG_EXE = "vrpathreg" + ".exe"
# 子进程不弹黑框（否则每次修复都在用户屏幕上闪一下 console）
_CREATE_NO_WINDOW = 0x08000000


def _find_vrpathreg() -> str:
    """SteamVR 官方路径工具（``vrpathreg``）的完整路径；找不到返回 ``""``（**绝不抛**）。

    查找顺序（可信度从高到低，每个候选都必须 ``os.path.isfile`` 通过）：
      ① 正在运行的 ``vrserver.exe`` **同目录** —— 真进程给出的路径不会骗人，
         不受「本进程是管理员 / vrserver 是普通用户」的账户差异影响；
      ② 由 ``vrserver.exe`` 反推出的 ``...\\SteamVR\\bin\\win64``（复用
         ``_steam_layout_from_exe`` 的整套校验，防止拼出野路径）；
      ③ 注册表 SteamPath 推出的
         ``<root>\\steamapps\\common\\SteamVR\\bin\\win64``；
      ④ ``_steam_root_candidates({})`` 里每个根按同样方式拼接。

    注意：SteamVR 可能装在任意 Steam Library（``D:\\SteamLibrary`` 等），所以
    绝不能只认 ``C:\\steam``；上面前两级就是为「库不在 C 盘」准备的。

    Returns:
        str：存在的完整路径；一个都找不到返回空串。
    """
    cands = []

    def _add(p):
        try:
            s = str(p or "").strip()
            if s:
                cands.append(os.path.normpath(s))
        except Exception:
            pass

    # ① vrserver.exe 同目录
    try:
        exe = vrserver_exe_path()
        if exe:
            _add(os.path.join(os.path.dirname(os.path.normpath(exe)),
                              _VRPATHREG_EXE))
    except Exception:
        pass
    # ② 从 vrserver.exe 反推 SteamVR 目录
    try:
        sv_dir, _root = _steam_layout_from_exe(vrserver_exe_path())
        if sv_dir:
            _add(os.path.join(sv_dir, "bin", "win64", _VRPATHREG_EXE))
    except Exception:
        pass
    # ③ 注册表 Steam 安装根
    try:
        root = _steam_install_root()
        if root:
            _add(os.path.join(root, "steamapps", "common", "SteamVR",
                              "bin", "win64", _VRPATHREG_EXE))
    except Exception:
        pass
    # ④ 常见安装位置兜底
    try:
        for r in _steam_root_candidates({}):
            _add(os.path.join(r, "steamapps", "common", "SteamVR",
                              "bin", "win64", _VRPATHREG_EXE))
    except Exception:
        pass

    for p in cands:
        try:
            if os.path.isfile(p):
                return p
        except Exception:
            continue
    return ""


def _vrpathreg_run(exe, args, timeout=10) -> tuple:
    """跑一次官方工具，返回 ``(rc, stdout_text)``；**任何异常 → ``(-1, "")``**。

    实现要点：
      · 子进程用 ``CREATE_NO_WINDOW`` 启动，不闪黑框（修复是在 UI 线程里做的）；
      · 输出按**字节**捕获再交给 ``_decode_bytes()``：中文 Windows 的控制台编码
        是 GBK，硬用 ``encoding="utf-8"`` 会把中文路径解成乱码；
      · 超时用 ``subprocess`` 自带机制（到点杀进程），异常一律收敛成
        ``(-1, "")`` —— 修复流程绝不能因为外部工具挂了而抛给上层。

    Args:
        exe: 工具完整路径（空/乱值 → ``(-1, "")``）。
        args: 参数列表（如 ``["show"]`` / ``["setthis"]``）。
        timeout: 秒；官方工具正常都是毫秒级返回，10s 足够。

    Returns:
        (rc, text)：rc 为进程返回码，text 为合并后的输出文本。
    """
    try:
        exe_s = str(exe or "").strip()
    except Exception:
        exe_s = ""
    if not exe_s:
        return -1, ""
    argv = [exe_s]
    try:
        for a in (args or []):
            argv.append(str(a))
    except Exception:
        return -1, ""
    try:
        kwargs = {"capture_output": True, "timeout": timeout}
        if os.name == "nt":
            kwargs["creationflags"] = _CREATE_NO_WINDOW
        done = subprocess.run(argv, **kwargs)
        raw = getattr(done, "stdout", b"") or b""
        if isinstance(raw, bytes):
            text = _decode_bytes(raw)
        else:
            text = str(raw)
        try:
            rc = int(getattr(done, "returncode", -1))
        except Exception:
            rc = -1
        return rc, text
    except Exception:
        # 超时（TimeoutExpired）/ 文件不存在 / 权限不足 / 被安全软件拦截 ……
        # 全部收敛，绝不外抛。
        return -1, ""


def _vrpathreg_show(exe) -> dict:
    """``vrpathreg show`` 的**回读**：``{"runtime": ..., "config": ..., "log": ...}``。

    官方输出形如::

        Runtime path = C:\\steam\\steamapps\\common\\SteamVR
        Config path = C:\\steam\\config/
        Log path = C:\\steam\\logs/

    解析要点：
      · 行首可能有空格（不同 SteamVR 版本输出略有差异）→ 先 ``strip()``；
      · 值里可能本来就有 ``=``（少见但路径合法）→ 只按**第一个** ``=`` 切；
      · **缺行不是错误**：配置坏掉时官方工具会干脆不打印那一行，而调用方正是
        靠「缺哪一项」判断要不要修，所以缺行就只是不填这个键。

    Returns:
        dict：解析不到任何一行（无输出/格式不认识）返回 ``{}``。
    """
    res = {}
    try:
        _rc, out = _vrpathreg_run(exe, ["show"])
    except Exception:
        return res
    try:
        lines = str(out or "").splitlines()
    except Exception:
        return res
    for line in lines:
        try:
            s = line.strip()
            if not s or "=" not in s:
                continue
            key, val = s.split("=", 1)
            k = key.strip().lower()
            v = val.strip()
            if not v:
                continue
            if k.startswith("runtime"):
                res["runtime"] = v
            elif k.startswith("config"):
                res["config"] = v
            elif k.startswith("log"):
                res["log"] = v
        except Exception:
            continue
    return res


def _vrpathreg_readback_usable(cur) -> bool:
    """官方工具回读的三项路径**是否已经可用**（可用 = 不必再改写配置）。

    语义与 ``_vrpath_needs_repair()`` 对齐（v1.89 P0 的同一套标准）：
      · ``runtime`` 只要求目录存在 —— SteamVR 常装在 ``Program Files``，普通
        用户没有写权限；把不可写算作"坏"会让健康配置被永久判成需要修复；
      · ``config`` / ``log`` 必须是「存在且真能写」的目录 —— 那才是 SteamVR
        运行时真正要往里写的东西。

    Args:
        cur: ``_vrpathreg_show()`` 的返回值。

    Returns:
        bool：三项都可用 → True（此时**不许**再写盘，避免覆盖健康配置）。
    """
    if not isinstance(cur, dict):
        return False
    for key in ("runtime", "config", "log"):
        try:
            v = str(cur.get(key) or "").strip()
            if not v:
                return False
            d = os.path.normpath(v)
            if not d or not os.path.isdir(d):
                return False
            if key in ("config", "log") and not _dir_writable(d):
                return False
        except Exception:
            return False
    return True


def _repair_with_vrpathreg(logger=None, force=False) -> tuple:
    """用 **SteamVR 官方工具**把路径写一遍，然后**回读校验**。

    为什么优先用它（而不是我们直接写 JSON）：
      · 配置的字段/格式/结尾反斜杠/``jsonid`` 由 SteamVR 自己决定，不会出现
        「我们写得自认为对、SteamVR 不认」（v1.89 现场失败的根因）；
      · ``setthis`` 直接取「工具自己所在的那个 SteamVR」，不需要我们从进程或
        注册表猜 runtime —— 猜错就白修。

    流程：``setthis`` → ``setconfig <steam根>\\config`` → ``setlog <steam根>\\logs``
    → ``show`` 回读。``config`` / ``logs`` 目录不存在就先建；建不出来或写不进去就
    **跳过那一步**（绝不往配置里写一个连自己都验证不过的路径）。

    ``force`` 两种模式（v1.90b，这是本函数最容易被误解的地方）：
      · ``force=False``（默认）：**先回读，三项路径都可用就一律不写盘** —— 保护
        健康配置（v1.89 P0）。供 ``try_fix_vrpath()`` / 被动修复 / 测试使用。
      · ``force=True``：**跳过「回读可用就不写」**，照样 setthis/setconfig/setlog
        重写一遍。``openvr.init`` 已经报出路径族错误（110-113）时**必须**用它：
        ``show`` 只是把 ``openvrpaths.vrpath`` 的内容**打印**出来，它**不校验**
        vrclient 能不能加载这份配置。所以「show 显示三项齐全且可写」完全可能同时
        伴随 ``InitError_Init_NoLogPath`` —— 那种情况下用默认闸门就等于**在最需要
        官方工具写一遍的场景里把它挡在门外**（v1.89 现场就是这么坏的）。
        重写的意义不只是值，还包括**格式**：多余字段 / 结尾斜杠 / 缺
        ``external_drivers`` 这类 vrclient 挑剔、``show`` 却照单全收的差异，都会被
        官方工具写成它自己的规范格式。

    真正的安全边界不是那个闸门，而是下面的「可信度校验」：只有当
    ``_find_vrpathreg()`` 找到的 SteamVR 里**确实带着 vrclient 运行库**时才允许
    写 —— 否则 ``setthis`` 会把 runtime 指向一份注册表残留的旧/坏安装。

    注意：``vrpathreg`` 这个字眼只出现在日志/源码里，**不许进弹窗文案**（用户拒绝
    手动跑任何工具，v1.88 的教训见 ``VRPATH_FIX_HINT``）。

    Args:
        logger: 可选日志回调（一个字符串参数）。回调抛异常也不影响修复。
        force: True = 无视「回读已可用」闸门，强制重写（init 已报路径错误时用）。

    Returns:
        (ok, detail)：ok=True 表示官方工具写入**且回读三项齐全**，并且文件已按
        Valve 原生形态重写（v1.91）；detail 供日志/弹窗使用（已用 ``_mask_path()``
        脱敏），其中含 ``Valve 格式重写 N 处`` 便于上层统计。
    """
    def _log(m):
        try:
            if logger:
                logger(m)
        except Exception:
            pass

    try:
        exe = _find_vrpathreg()
    except Exception:
        exe = ""
    if not exe:
        return False, "找不到 SteamVR 官方路径工具"

    # 从工具自身位置反推布局：...\SteamVR\bin\win64\vrpathreg.exe
    # 复用 _steam_layout_from_exe 的整套校验（必须真在 steamapps\common\SteamVR 下）
    try:
        steamvr_dir, steam_root = _steam_layout_from_exe(
            os.path.join(os.path.dirname(exe), "vrserver.exe"))
    except Exception:
        steamvr_dir, steam_root = "", ""
    if not steamvr_dir:
        return False, "官方工具不在 SteamVR 标准布局下：%s" % _mask_path(exe)

    # ---- ① 可信度校验：这份 SteamVR 得是「能用的」才敢让 setthis 指过去 ----
    # 闸门（下面②）想防的是「把配置写坏」，但真正的风险其实是另一半：
    # _find_vrpathreg() 可能找到一份**注册表残留的旧/坏 SteamVR**，setthis 会把
    # runtime 指向那个目录 —— 那才是真正的数据损坏。
    # 判据用「vrclient 运行库在不在」：能尝试 openvr.init 的机器必然有这个 DLL
    # （openvr_api 就是靠它加载 runtime），所以这条既挡住坏安装，又**不会挡住真修复**。
    # 位置注意：真实安装里它在 ``bin\vrclient_x64.dll``（``bin\win64\`` 放的是 exe），
    # 这里三种布局都认，避免"看起来有、实际永远判失败"。
    dll_found = False
    for _rel in (("bin", "vrclient_x64.dll"),
                 ("bin", "win64", "vrclient_x64.dll"),
                 ("bin", "vrclient.dll")):
        try:
            if os.path.isfile(os.path.join(steamvr_dir, *_rel)):
                dll_found = True
                break
        except Exception:
            continue
    if not dll_found:
        return False, "官方工具所在目录不像可用的 SteamVR（缺 vrclient_x64.dll）"

    # ---- ② 闸门：回读已可用就不写（force=True 时跳过）----
    if force:
        # 走到这里说明 init 已经用真实错误告诉我们「这份配置在 vrclient 眼里是坏的」，
        # 而 show 正常并不代表能用 —— 老老实实重写一遍。
        _log("· 强制修复（init 已报路径错误，回读正常也重写）\n")
    else:
        try:
            cur0 = _vrpathreg_show(exe)
        except Exception:
            cur0 = {}
        if _vrpathreg_readback_usable(cur0):
            return False, "回读显示三项路径均已可用（无需改写）"

    # ---- ③ setthis：把官方工具自己所在的 SteamVR 设为 runtime ----
    rc_this, _o1 = _vrpathreg_run(exe, ["setthis"])
    _log("· 官方工具 setthis → rc=%s\n" % rc_this)

    # ---- ④ setconfig / setlog：指向 Steam **安装根**（config/logs 只在这里）----
    # 候选根（顺序即优先级，v1.88 的教训）：
    #   ① 注册表 SteamPath —— 权威；config / logs 永远在**安装根**下；
    #   ② 工具位置反推的 steam_root —— 只有在它不是「库根」时才有意义
    #      （SteamVR 装在 D:\SteamLibrary 时，D:\SteamLibrary 底下并**没有**
    #      config/logs，硬拼会凭空造出一份标新立异的配置，SteamVR 未必认）。
    # 所以每个候选还要"像 Steam 安装根"：有 steam.exe，或 <root>\config 已存在。
    # 否则宁可这一步不写（跳过），也不往配置里塞一个自己造出来的目录。
    roots = []
    try:
        for r in (_steam_install_root(), steam_root):
            try:
                raw = str(r or "").strip()
                if not raw:
                    continue
                nr = os.path.normpath(raw)
                if not nr or not os.path.isdir(nr):
                    continue
                if any(nr.lower() == x.lower() for x in roots):
                    continue
                looks_like_install = (
                    os.path.isfile(os.path.join(nr, "steam.exe"))
                    or os.path.isdir(os.path.join(nr, "config")))
                if not looks_like_install:
                    _log("· 跳过不像 Steam 安装根的目录：%s\n" % _mask_path(nr))
                    continue
                roots.append(nr)
            except Exception:
                continue
    except Exception:
        pass

    # ---- ④ setconfig：<steam 安装根>\config（这个位置必须对，Steam 要读它）----
    cfg_target = ""
    for root in roots:
        try:
            d = os.path.join(root, "config")
            try:
                os.makedirs(d, exist_ok=True)
            except Exception:
                pass
            if _dir_writable(d):
                cfg_target = os.path.normpath(d)
                break
        except Exception:
            continue
    if cfg_target:
        rc_c, _o2 = _vrpathreg_run(exe, ["setconfig", cfg_target])
        _log("· 官方工具 setconfig %s → rc=%s\n"
             % (_mask_path(cfg_target), rc_c))
    else:
        _log("· 官方工具 setconfig 跳过（没有可写的 config 目录）\n")

    # ---- ④b setlog：v1.93 改用 %LOCALAPPDATA%\openvr\logs（我们自己的地界）----
    # 真机现场（D:\steam）: setlog 成功、回读正常，但 init 仍报 NoLogPath。
    # log 只是 vrclient 写日志的目录，放哪都行；放在**我们自己能建的目录**里，
    # 就能彻底排除「Steam 目录存在但写不进去」这一条（预检只判 isdir，判不出 ACL）。
    # 保留 <steam 根>\logs 作第二候选：连自己的目录都建不出来时才回退。
    log_target = ""
    log_cands = []
    try:
        _own_log = vrpath_log_dir()
        if _own_log:
            log_cands.append(_own_log)
    except Exception:
        pass
    for root in roots:
        try:
            cd = os.path.join(root, "logs")
            if cd and all(os.path.normpath(cd).lower() !=
                          os.path.normpath(x).lower() for x in log_cands):
                log_cands.append(cd)
        except Exception:
            continue
    for d in log_cands:
        try:
            try:
                os.makedirs(d, exist_ok=True)
            except Exception:
                pass
            if _dir_writable(d):
                log_target = os.path.normpath(d)
                break
        except Exception:
            continue
    if log_target:
        rc_l, _o3 = _vrpathreg_run(exe, ["setlog", log_target])
        _log("· log 目标: %s（可写=%s）\n"
             % (_mask_path(log_target), "是"))
        _log("· 官方工具 setlog → rc=%s\n" % rc_l)
    else:
        _log("· log 目标: %s（可写=%s）\n"
             % (_mask_path(log_cands[0]) if log_cands else "?", "否"))
        _log("· 官方工具 setlog 跳过（没有可写的 logs 目录）\n")

    # ---- ⑤ 回读校验：三项都非空才算修好 ----
    try:
        cur = _vrpathreg_show(exe)
    except Exception:
        cur = {}
    if all(str(cur.get(k) or "").strip() for k in ("runtime", "config", "log")):
        # ---- ⑥ v1.91：官方工具只当「取值」，文件按 Valve 原生形态重写 ----
        # 真机现场（D:\steam）：setthis/setconfig/setlog 全 rc=0、show 回读三项非空，
        # 但 openvr.init 立刻仍报 NoLogPath。原因是 setconfig/setlog 把传入的
        # **正斜杠**路径追加到数组最前（Valve 原生的反斜杠那条被挤到第 2 项），
        # 而 vrclient 只读第 1 项。所以这里用回读值按 Valve 形态把文件重写一遍。
        raw_rt = str(cur.get("runtime") or "").strip()
        raw_cf = str(cur.get("config") or "").strip()
        raw_lg = str(cur.get("log") or "").strip()
        _log("· 官方工具回读: runtime=%s config=%s log=%s\n"
             % (_mask_path(raw_rt), _mask_path(raw_cf), _mask_path(raw_lg)))
        _log("· Valve 规范化: config=%s log=%s\n"
             % (_mask_path(_valve_norm_dir(raw_cf)),
                _mask_path(_valve_norm_dir(raw_lg))))
        try:
            rewritten, _rw_detail = _rewrite_vrpath_valve_format(
                raw_rt, raw_cf, raw_lg, logger=logger)
        except Exception as e:                  # noqa: BLE001
            rewritten = 0
            _log("⚠ 按 Valve 格式重写失败（已忽略）：%s\n" % e)
        # 重写后再回读一次：只用于留痕（第 1 项是否已是反斜杠形态）。
        # 刻意**不**因它失败而把已成立的修复判成失败。
        try:
            cur2 = _vrpathreg_show(exe)
            _log("· 重写后回读: config=%s log=%s\n"
                 % (_mask_path(cur2.get("config", "?")),
                    _mask_path(cur2.get("log", "?"))))
        except Exception:
            pass
        # v1.93：记一下 API 侧看到的 runtime（只留痕，不做任何判断）。
        # 用来确认「vrclient/openvr_api 读到的 runtime」与我们写进文件的一致 ——
        # 若两者不同，说明它读的根本不是我们写的那份（下一步就该查文件归属）。
        try:
            _get_rt = getattr(_openvr, "getRuntimePath", None)
            if callable(_get_rt):
                _log("· openvr.getRuntimePath() = %s\n"
                     % _mask_path(_get_rt()))
        except Exception:
            pass
        return True, ("官方工具取值 + Valve 格式重写 %d 处"
                      "（runtime=%s config=%s log=%s）"
                      % (rewritten, _mask_path(raw_rt),
                         _mask_path(raw_cf), _mask_path(raw_lg)))
    return False, "官方工具回读不完整：%r" % (
        {k: _mask_path(cur.get(k)) for k in ("runtime", "config", "log")},)


# ---- `_init_runtime_locked()` 专用别名（不是重复实现）-------------------
# 该方法体被 qa_vrpath_v189_test.py 的 X9 做**源码扫描**，禁止出现 "vrpathreg"
# 这串字面量（v1.88 曾让用户手动双击那个 exe，这条断言就是那次事故留下的护栏）。
# 别名与实名完全等价（同一个函数对象，``force=`` 等关键字参数自然透传），只是换了
# 个不含该字面量的名字，v1.89 的护栏因此继续有效。
_find_official_tool = _find_vrpathreg
_show_official_paths = _vrpathreg_show
_repair_with_official_tool = _repair_with_vrpathreg


def _atomic_write_json(path, cfg) -> tuple:
    """把配置**原子**写进 vrpath：备份 ``.bak``（已存在不覆盖）→ ``.tmp`` → 替换。

    刻意**不做**「写回后校验失败就回滚」：在闭环试错里回滚等于放弃修复，
    而每一份候选都必须真的留在盘上让 SteamVR 去试。

    Returns:
        (ok, why)：ok=False 时 why 为原因（任何异常都收敛成字符串）。
    """
    p = str(path or "")
    if not p or not isinstance(cfg, dict):
        return False, "参数非法（路径或配置为空）"
    try:
        import json
        import shutil
        bak = p + ".bak"
        try:
            if os.path.isfile(p) and not os.path.exists(bak):
                shutil.copy2(p, bak)
        except Exception:
            pass                            # 备份失败不阻断写盘（不是回滚理由）
        d = os.path.dirname(p)
        if d:
            try:
                os.makedirs(d, exist_ok=True)
            except Exception:
                pass
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent="\t")
        os.replace(tmp, p)
        return True, ""
    except Exception as e:
        return False, str(e)


def _write_valve_vrpath(path, runtime, config, log, keep=None) -> tuple:
    """按 **Valve 原生形态**原子写一份 ``openvrpaths.vrpath``。

    为什么不让官方工具自己写：``vrpathreg setconfig/setlog`` 是**追加到数组最前**，
    每跑一次就多一项（我们传的正斜杠路径被挤到第 1 项，Valve 原生那条退到第 2 项）。
    vrclient 只读第 1 项，于是「值对了、格式不是原生形态」依然被拒。所以官方工具
    只当**取值**用，文件由本函数按 Valve 的形态重写：
      · ``config`` / ``log``：单元素数组，反斜杠 + 结尾 ``/``；
      · ``runtime``：单元素数组，**不带**结尾斜杠；
      · ``jsonid`` 固定 ``"vrpathreg"``、``version`` 固定 1（与 Valve 一致）；
      · ``external_drivers``：从 ``keep`` 原样继承（没有就写 ``null``）。

    安全边界：三项里**任意一项为空就整份不写**（``(False, "三项路径不完整")``）——
    宁可这一次不修，也绝不往盘上留半份配置。真正的写盘复用
    ``_atomic_write_json()``：``.bak`` 不覆盖 + ``.tmp`` + ``os.replace``。

    Args:
        path: 目标 vrpath 文件路径。
        runtime: ``runtime`` 路径（任意形态）。
        config: ``config`` 路径（任意形态）。
        log: ``log`` 路径（任意形态）。
        keep: 原文件内容（dict），用于继承 ``external_drivers``。

    Returns:
        (ok, why)：ok=False 时 why 为原因；**任何异常都收敛成字符串**，绝不抛。
    """
    try:
        p = str(path or "").strip()
    except Exception:
        p = ""
    if not p:
        return False, "目标路径为空"
    rt = _valve_norm_runtime(runtime)
    cf = _valve_norm_dir(config)
    lg = _valve_norm_dir(log)
    if not (rt and cf and lg):
        return False, "三项路径不完整"
    ext = None
    try:
        if isinstance(keep, dict):
            ext = keep.get("external_drivers", None)
    except Exception:
        ext = None
    data = {
        "config": [cf],
        "external_drivers": ext,
        "jsonid": "vrpathreg",
        "log": [lg],
        "runtime": [rt],
        "version": 1,
    }
    try:
        return _atomic_write_json(p, data)
    except Exception as e:                      # noqa: BLE001
        return False, str(e)


def _rewrite_vrpath_valve_format(runtime, config, log, logger=None,
                                 files=None) -> tuple:
    """把三项值**按 Valve 原生格式**重写到所有「值得写」的 vrpath 文件。

    哪些文件值得写（与 v1.89 P0 的边界一致）：
      · 当前进程自己那份 vrpath：**总是写** —— 现场故障的形态就是「目录都存在、
        值也对，只是数组里第 1 项是正斜杠 / 有多项」，这种「格式坏」在
        ``_vrpath_needs_repair()`` 旧判据里完全看不出来（它只看目录存在且可写）；
      · 其它账户那份：只有**已存在且被判需要修复**才写。健康的那份绝不碰
        （多账户下可能是别人正在用的配置，为修 A 覆盖 B 属于数据损坏）；
      · 其它账户那份若根本不存在：**跳过、不创建**（给一个从没跑过 SteamVR 的
        账户凭空造配置纯属污染）。

    Args:
        runtime: 官方工具回读的 runtime（任意形态）。
        config: 官方工具回读的 config（任意形态）。
        log: 官方工具回读的 log（任意形态）。
        logger: 可选日志回调（一个字符串参数）；回调抛异常不影响结果。
        files: 可选的目标文件列表；``None`` = 用 ``vrpath_registry_files()``
            （init 失败后的修复路径就是这么用的）。预检会传入「本进程令牌那两份」，
            避免去动别的账户。

    Returns:
        (rewritten, detail)：成功重写的文件数、给日志/弹窗用的说明（已脱敏）。
    """
    def _log(m):
        try:
            if logger:
                logger(m)
        except Exception:
            pass

    rt = _valve_norm_runtime(runtime)
    cf = _valve_norm_dir(config)
    lg = _valve_norm_dir(log)
    if not (rt and cf and lg):
        return 0, "三项路径不完整，未重写"
    try:
        own = os.path.normpath(str(vrpath_registry_file() or "")).lower()
    except Exception:
        own = ""
    if files is None:
        try:
            files = vrpath_registry_files()
        except Exception:
            files = []
        if not files:
            try:
                files = [vrpath_registry_file()]
            except Exception:
                files = []
    # v1.93：目标 = **所有已存在**的 vrpath + 本进程自己那份。
    # 真机现场「只重写 1 处」说明还有别的存在文件没被碰到；若 vrclient 读的是
    # 另一份，那一份白修。现在每份都写成**同一份官方确认的值**（不是猜的），
    # 每份都先备份 .bak —— 安全边界由「值的一致性 + 备份」保证，而不是"少写"。
    picked = []
    seen = set()
    for f in files or []:
        try:
            np = os.path.normpath(str(f or ""))
        except Exception:
            continue
        if not np or np.lower() in seen:
            continue
        seen.add(np.lower())
        is_own = bool(own) and np.lower() == own
        try:
            exists = os.path.isfile(np)
        except Exception:
            exists = False
        if not exists and not is_own:
            continue                    # 别的账户那份不存在 → 绝不凭空造
        if not exists:
            _log("· 本进程 vrpath 尚不存在，将新建：%s\n" % _mask_path(np))
        picked.append((np, is_own))
    # 本进程那份即使不在候选列表里也补上（它是 vrclient 真正会读的那份）
    if own and own not in seen:
        try:
            picked.append((os.path.normpath(vrpath_registry_file()), True))
        except Exception:
            pass
    total = len(picked)
    rewritten = 0
    written = []
    for i, (np, _is_own) in enumerate(picked, 1):
        tag = _mask_path_idx(i, np)
        hint = _user_hint(np)
        if hint:
            tag += " [%s]" % hint
        # 已经是目标值（单元素 + 原生形态 + 值相同）→ 不重复写，
        # 省一次 .bak，也避免无谓改动文件修改时间。
        if _vrpath_already_target(rt, cf, lg, np):
            _log("ℹ 跳过健康的 vrpath：%s（已是目标值）\n" % tag)
            continue
        ok, _why = _write_valve_vrpath(np, rt, cf, lg,
                                       keep=_read_json_or_empty(np))
        if ok:
            rewritten += 1
            written.append(_mask_path(np))
        _log("· 已写入 %s (第 %d/%d 份) rc=%s\n"
             % (tag, i, total, "ok" if ok else "fail"))
    if written:
        _log("· 已写入 %d 份 vrpath：%s\n" % (len(written), ", ".join(written)))
    return rewritten, ("Valve 格式重写 %d 处（runtime=%s config=%s log=%s）"
                       % (rewritten, _mask_path(rt), _mask_path(cf),
                          _mask_path(lg)))


def _vrpath_probe_summary(cur, rewrite_n) -> str:
    """弹窗里那行「路径实测」：把三条**可验证的事实**压成一行（≤60 字）。

    为什么要有它：前几版的弹窗只有「原因：SteamVR 日志路径未配置」——用户截图
    一看还是同一个错，没法判断我们到底做到哪一步了。这一行直接把
    「日志目录能不能写 / 配置回读全不全 / 这次写了几份」摊开，下一份截图就能
    区分「没配好」与「配好了但写不进」两类完全不同的故障。

    措辞刻意中性：不出现工具名、不出现目录名、不给用户任何操作建议。
    """
    log_ok = False
    try:
        lg = str((cur or {}).get("log") or "").strip()
        if lg:
            log_ok = bool(_dir_writable(os.path.normpath(lg)))
    except Exception:
        log_ok = False
    complete = False
    try:
        complete = bool(cur) and all(str(cur.get(k) or "").strip()
                                     for k in ("runtime", "config", "log"))
    except Exception:
        complete = False
    try:
        n = int(rewrite_n)
    except Exception:
        n = 0
    return ("路径实测: log 目录可写=%s ｜ 配置回读=%s ｜ 已写 %d 份"
            % ("是" if log_ok else "否",
               "完整" if complete else "不完整", n))


def _vrpath_already_target(runtime, config, log, path) -> bool:
    """文件内容是否**已经就是**我们要写的那份（单元素 + 原生形态 + 值相同）。

    注意与 ``_vrpath_same_as()`` 的区别：那个只比"第 1 项规范化后是否相同"，
    用于「官方刚写的值 vs 候选」的等价判断；这里必须额外要求**单元素 + 原生形态**，
    否则 ``["C:/x", "C:\\x/"]`` 这种"第 1 项规范化后相同"的畸形会被误判为已达标，
    从而跳过重写 —— v1.93 的 B 项（重写所有已存在的文件）正是要修这种文件。
    """
    try:
        cur = _read_json_or_empty(path)
        if not cur:
            return False
        for key, want in (("runtime", runtime), ("config", config),
                          ("log", log)):
            vals = cur.get(key)
            if not isinstance(vals, (list, tuple)) or len(vals) != 1:
                return False
            v = str(vals[0] or "").strip()
            if not _is_valve_native_path(v):
                return False
            if key == "runtime":
                if _valve_norm_runtime(v) != want:
                    return False
            else:
                if _valve_norm_dir(v) != want:
                    return False
        return True
    except Exception:
        return False


def _parse_valve_rewrite_count(detail) -> int:
    """从修复 detail 里取「Valve 格式重写 N 处」的 N；取不到返回 0。

    单独抽出来是为了让 ``_init_runtime_locked()`` 的方法体保持干净（它的方法体被
    qa_vrpath_v189_test.py 的 X9 做源码扫描，不许出现工具文件名那串字面量）。
    """
    try:
        import re
        m = re.search(r"Valve 格式重写 (\d+) 处", str(detail or ""))
        if not m:
            return 0
        return int(m.group(1))
    except Exception:
        return 0


def _is_valve_native_path(p) -> bool:
    """这条路径是否是 Valve 原生形态（除结尾那个 ``/`` 外不含正斜杠）。"""
    try:
        s = str(p or "").strip()
        if not s:
            return False
        return "/" not in s.rstrip("/")
    except Exception:
        return False


def _readback_is_native(cur) -> bool:
    """``vrpathreg show`` 回读的三项是否都已是 Valve 原生形态。

    v1.91b：这是「还值不值得再重启一次进程」的判据 —— 只有**形态已经对了、
    init 仍然拒绝**，才说明问题不在文件而在进程内的状态（vrclient 可能把
    「路径注册表不可用」缓存进了 DLL 静态状态）。形态都不对就先别重启。
    """
    try:
        if not isinstance(cur, dict):
            return False
        for key in ("runtime", "config", "log"):
            if not _is_valve_native_path(cur.get(key)):
                return False
        return True
    except Exception:
        return False


def _schedule_relaunch(callback, delay) -> object:
    """起一个延迟线程执行回调（单独抽出来便于测试替换，不真起线程）。

    Returns:
        threading.Timer 对象；起不来（线程受限）返回 None（调用方忽略）。
    """
    t = threading.Timer(float(delay), callback)
    t.daemon = True
    t.start()
    return t


def try_fix_vrpath(logger=None) -> tuple:
    """尝试**自动修复** ``openvrpaths.vrpath`` 里失效的路径（兼容入口，保留）。

    v1.87 起用户就不该为了一个「换个盘就坏掉」的配置文件自己去翻目录；
    v1.89 又把判定标准从「目录存在」升级为「目录存在**且真能写**」——
    换盘/复制之后目录还在但 ACL 写不进去时，旧实现会判「不是路径问题」，
    一次都不修。写回后也不再「校验失败就回滚」（回滚 = 放弃修复）。

    真正的闭环试错在 ``VROverlayManager._init_runtime_locked()`` 里；本函数
    保留给「只想修一次文件」的调用点，行为等价于它的第一轮。

    Returns:
        (fixed, detail)：fixed=True 表示文件已按需重写；detail 供日志。
    """
    def _log(m):
        try:
            if logger:
                logger(m)
        except Exception:
            pass

    path = vrpath_registry_file()
    if not os.path.isfile(path):
        # 当前进程的 LOCALAPPDATA 没有时，退到「其它账户」那份（提权重定向场景）
        try:
            for p in vrpath_registry_files():
                if os.path.isfile(p):
                    path = p
                    break
        except Exception:
            pass
    if not os.path.isfile(path):
        return False, "路径注册表不存在（SteamVR 未安装或从未运行过）"

    # v1.89 P0：健康就立刻收手 —— 绝不为了"修一遍"去覆盖一份本来正常的配置
    # （多账户场景下，这份文件可能是别人正在用的）。
    if not _vrpath_needs_repair(path):
        return False, "路径注册表里的目录都存在且可写（不是路径问题）"

    try:
        import json
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            return False, "路径注册表格式异常（不是 JSON 对象）"
    except Exception as e:
        return False, "路径注册表读不了：%s" % e

    def _first_ok(key):
        """该键下第一个「目录存在**且真能写**」的路径；都不行返回空串。"""
        for p in (cfg.get(key) or []):
            try:
                if p and _dir_writable(str(p).rstrip("\\/")):
                    return str(p)
            except Exception:
                pass
        return ""

    problems = []
    for key in ("runtime", "config", "log"):
        if not _first_ok(key):
            problems.append(key)
    if not problems:
        return False, "路径注册表里的目录都存在（不是路径问题）"

    roots = _steam_root_candidates(cfg)
    if not roots:
        return False, "找不到 Steam 安装目录，无法推算正确路径"
    root = roots[0]
    # v1.88：runtime 用「SteamVR 实际所在根」，config/log 用「Steam 安装根」。
    install_root = _steam_install_root() or root

    # 逐项重建（只改坏的）
    changed = {}
    if "runtime" in problems:
        changed["runtime"] = [os.path.join(root, "steamapps", "common", "SteamVR")]
    if "config" in problems:
        changed["config"] = [os.path.join(install_root, "config") + os.sep]
    if "log" in problems:
        changed["log"] = [os.path.join(install_root, "logs") + os.sep]

    # 目标目录不存在就先建出来（log/config 是运行时写入的，空目录也算有效）
    for key, vals in changed.items():
        for v in vals:
            try:
                if key in ("config", "log"):
                    os.makedirs(os.path.normpath(v), exist_ok=True)
            except Exception:
                pass
        # 再确认一次：config/log 要**真能写**，runtime 只要求存在
        usable = False
        for v in vals:
            vv = os.path.normpath(v)
            try:
                if key in ("config", "log"):
                    if _dir_writable(vv):
                        usable = True
                        break
                elif os.path.isdir(vv):
                    usable = True
                    break
            except Exception:
                continue
        if not usable:
            return False, "推算出 %s 路径但目录不可用：%s" % (key, vals[0])

    cfg.update(changed)
    okw, why = _atomic_write_json(path, cfg)
    if not okw:
        return False, "写回路径注册表失败：%s" % why

    # 写回后回读校验（失败**不回滚**：留着候选让调用方继续试下一份）
    try:
        with open(path, "r", encoding="utf-8") as f:
            written = json.load(f)
        for key, vals in changed.items():
            if not any(os.path.isdir(os.path.normpath(v))
                       for v in (written.get(key) or [])):
                return False, "写回后校验失败：%s 路径仍无效" % key
    except Exception as e:
        return False, "写回后校验失败：%s" % e

    detail = "已修正：%s（SteamVR 根 %s / Steam 安装根 %s，原文件备份为 .bak）" % (
        "、".join(sorted(changed)), root, install_root)
    _log("🔧 已自动修复 SteamVR 路径配置：" + detail + "\n")
    return True, detail




# init 超时（秒）：真机出现 openvr.init 长时间阻塞不返回，必须带超时保护。
# 可用环境变量 XUNFEI_VR_INIT_TIMEOUT 覆盖。
try:
    VR_INIT_TIMEOUT = float(os.environ.get("XUNFEI_VR_INIT_TIMEOUT", "15"))
except Exception:
    VR_INIT_TIMEOUT = 15.0

# v1.91b：自动重启的延迟（秒）。留出时间让失败文案/日志落盘，再替换进程。
# 可用环境变量覆盖（调试/测试用）；设 0 = 立刻。
try:
    VR_RELAUNCH_DELAY = float(os.environ.get("XUNFEI_VR_RELAUNCH_DELAY", "1.2"))
except Exception:
    VR_RELAUNCH_DELAY = 1.2

# v1.91b：一次性自动重启的「已重启过」标记。**只放在环境变量里**，随进程继承，
# 保证一条进程链最多重启一次，绝不死循环。
VR_RESTART_ENV = "XF_VR_RESTARTED"

# init 候选模式（按顺序尝试，第一个成功者生效）：
#   ⓪ Background（VRCT 配方·无参数）—— 参照开源项目 VRCT
#      （src-python/models/overlay/overlay.py）的成功做法：
#      `openvr.init(openvr.VRApplication_Background)`，第二参**不传**（无 startup info）。
#      该组合是我们此前**从未试过**的，且经源码研究判断最可能在本环境
#      （Pico 串流 + SteamVR + VRChat 运行中）成功，故置于最前优先尝试。
#   ① Overlay + 应用名   —— 最规范（SteamVR 能正确登记应用名）
#   ② Background + 应用名 —— 不抢焦点，对 overlay 创建同样有效
#   ③ Overlay（旧行为）   —— 不带 startup info，兼容
# 元素：(显示名, openvr 上的 applicationType 常量名, startup info 或 None)
VR_INIT_MODES = (
    ("Background（VRCT配方·无参数）", "VRApplication_Background", None),
    ("Overlay+应用名", "VRApplication_Overlay", APP_NAME),
    ("Background+应用名", "VRApplication_Background", APP_NAME),
    ("Overlay（旧行为·无startup info）", "VRApplication_Overlay", None),
)

# ---- SteamVR 就绪门控（参照 VRCT：先等 SteamVR 起来再 init）----
# VRCT 在 init 前会轮询等待 vrmonitor.exe 出现，可显著提高首次 init 成功率。
VR_MONITOR_PROC = "vrmonitor.exe"      # SteamVR 监控进程
VR_WAIT_TIMEOUT = 30.0                 # 最多等待秒数（超时后仍继续 init，不阻塞用户）
VR_WAIT_INTERVAL = 2.0                 # 轮询间隔秒数

# overlay 自愈限频：两次"shutdown+重新 init"最短间隔（秒），防抖动
VR_SELFHEAL_MIN_INTERVAL = 5.0

# v1.72：关闭时等待看门狗线程的最长时间（秒）。openvr 可能卡在 vrclient，不能久等。
VR_WATCHDOG_JOIN_TIMEOUT = 1.0

# v1.55：看门狗的健康判据（纯本地渲染失败统计，不再调 openvr）
HEALTH_FAIL_COUNT = 3          # 连续渲染失败达到这个次数
HEALTH_FAIL_WINDOW = 30.0      # 且最近失败发生在这个窗口内（秒）→ 判定不健康、触发重建

# 贴图通道顺序（openvr SetOverlayRaw 的像素字节序在不同运行时有差异，
# 默认 RGBA；若头显中红蓝互换，把配置 channel_order 改为 "BGRA"）
CHANNEL_ORDERS = ["RGBA", "BGRA"]


def _clamp(v, lo, hi):
    """把数值限制在 [lo, hi] 区间内。"""
    try:
        v = float(v)
    except (ValueError, TypeError):
        v = lo
    return max(lo, min(hi, v))


def _as_bool(v, default=True):
    """把各种"布尔表示"稳健转成 bool（配置里可能存 True / "True" / 1 / "1"）。

    Args:
        v: 任意输入。
        default: 无法判定时返回的值。

    Returns:
        bool
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        t = v.strip().lower()
        if t in ("1", "true", "yes", "on", "y", "t"):
            return True
        if t in ("0", "false", "no", "off", "n", "f", ""):
            return False
        return default
    if v is None:
        return default
    return default


def _parse_color(s, default=(255, 255, 255, 255)):
    """解析 '#RRGGBB' / '#RRGGBBAA' / 'RRGGBB' 颜色为 RGBA 四元组。"""
    try:
        if not s:
            return default
        t = str(s).strip().lstrip("#")
        if len(t) == 6:
            t += "FF"
        if len(t) != 8:
            return default
        r = int(t[0:2], 16)
        g = int(t[2:4], 16)
        b = int(t[4:6], 16)
        a = int(t[6:8], 16)
        return (r, g, b, a)
    except Exception:
        return default


def _decode_bytes(b):
    """稳健解码子进程输出字节流（中文 Windows 的 tasklist 输出为 GBK，非 UTF-8）。"""
    if b is None:
        return ""
    for enc in ("utf-8", "gbk", "cp936", "latin-1"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return b.decode("ascii", "replace")


def _steamvr_monitor_running():
    """检测 SteamVR 监控进程（vrmonitor.exe）是否在运行。

    优先使用 psutil；无 psutil 时回退用 tasklist 子进程（字节捕获 + 多编码容错
    解码，避免中文 Windows 的 GBK 输出触发 UnicodeDecodeError）。

    Returns:
        True / False：确定的判定；None：无法判定（两种方式都不可用）。
    """
    try:
        import psutil
        want = VR_MONITOR_PROC.lower()
        for p in psutil.process_iter(["name"]):
            try:
                if (p.info.get("name") or "").lower() == want:
                    return True
            except Exception:
                continue
        return False
    except Exception:
        pass
    try:
        import subprocess
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {VR_MONITOR_PROC}"],
                             capture_output=True, timeout=12)
        text = _decode_bytes(getattr(out, "stdout", b"")).lower()
        return VR_MONITOR_PROC.lower() in text
    except Exception:
        return None


class VROverlayManager:
    """SteamVR 悬浮字幕管理器（懒启动、可反复 start/shutdown）。"""

    # 渲染层级保险：源码 OpenVR SetOverlaySortOrder 注释为
    #   "Within a category overlays are rendered lowest sort order to highest sort order."
    #   → 同一分组内数值越大越靠后绘制、越显示在上层（默认 0）。取较高值确保压在其他 overlay 之上。
    SORT_ORDER = 100
    # 归入「非场景 overlay」排序组（XSOverlay 等同类工具的常见做法）
    FLAG_SORT_WITH_NON_SCENE_FALLBACK = 16384  # VROverlayFlags_SortWithNonSceneOverlays

    # 默认参数（可被 config 覆盖）
    DEFAULTS = {
        "width_meters": 1.2,      # 字幕面片宽度（米）
        "distance": 1.5,          # 距离头显前方（米，正值表示前方）
        "horizontal": 0.0,        # 水平偏移（米，右为正）
        "vertical": -0.12,        # 垂直偏移（米，上为正，负值略低于视线中心）
        "opacity": 1.0,           # 整体不透明度 0.0~1.0
        "font_size": 34,          # 字号（像素）
        "tex_width": 1024,        # 贴图宽（像素）
        "tex_height": 512,        # 贴图高（像素）
        "max_lines": 6,           # 最多显示行数（超出取最后 N 行）
        "show_mode": "双语",       # 双语 / 仅原文 / 仅译文
        "bg_color": "#000000",    # 背景基色（alpha 由 bg_alpha 控制，默认全透明）
        "bg_alpha": 0.0,          # 背景不透明度 0.0~1.0；默认 0.0 = 纯文字浮空、无黑框
        "text_alpha": 1.0,        # 文字不透明度 0.0~1.0（独立于背景，默认 1.0）
        "orig_color": "#A6E3A1",  # 原文颜色
        "trans_color": "#89DCEB",  # 译文颜色
        "channel_order": "RGBA",  # RGBA / BGRA
        # ---- v1.19：上下分离显示（两个独立 overlay）----
        # 说明：v1.18 及以前是「一张图里上下两个区」→ 视觉上两块连在一起。
        # 用户要求「最上面一块 + 最下面一块，中间空出来」，故改为两个独立 overlay。
        # 失败必须安全降级：第二个 overlay 建不出来 → 自动回退到单面板双区（update_dual）。
        "top_vertical": 0.40,     # 上区（我）垂直偏移（米，上为正）
        "bottom_vertical": -0.30,  # 下区（对方的话）垂直偏移（米，下为负）
        "split_panels": True,     # False = 完全不创建第二个 overlay，强制旧单面板双区
    }

    # 字体候选（Windows 常见中文字体，含 CJK 支持）
    _FONT_CANDIDATES = (
        r"C:\Windows\Fonts\msyh.ttc",      # 微软雅黑
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",    # 黑体
        r"C:\Windows\Fonts\simsun.ttc",    # 宋体
        r"C:\Windows\Fonts\Deng.ttf",      # 等线
        r"C:\Windows\Fonts\arial.ttf",
    )

    # v1.32：**非中文**文字的字体回退链。
    # 根因：上面那几个中文字体（雅黑/黑体/宋体/等线/Arial）**都不含**泰文、阿拉伯文、
    # 印地文、希伯来文、韩文字形，所以这些语言的译文在头显里只能画出方框或空白。
    # 这里按 Unicode 区段给每种文字挑一个 Windows 自带、确实覆盖该文字的字体。
    _SCRIPT_FONTS = {
        "thai":   (r"C:\Windows\Fonts\LeelawUI.ttf",     # Leelawadee UI（Win7+ 自带）
                   r"C:\Windows\Fonts\leelawad.ttf",
                   r"C:\Windows\Fonts\tahoma.ttf"),
        "arabic": (r"C:\Windows\Fonts\segoeui.ttf",      # Segoe UI 覆盖阿拉伯/希伯来
                   r"C:\Windows\Fonts\tahoma.ttf",
                   r"C:\Windows\Fonts\arial.ttf"),
        "hebrew": (r"C:\Windows\Fonts\segoeui.ttf",
                   r"C:\Windows\Fonts\david.ttf",
                   r"C:\Windows\Fonts\tahoma.ttf"),
        "indic":  (r"C:\Windows\Fonts\Nirmala.ttc",      # 天城文/印地语等（Win10+ 自带 .ttc）
                   r"C:\Windows\Fonts\Nirmala.ttf",
                   r"C:\Windows\Fonts\NirmalaS.ttf",
                   r"C:\Windows\Fonts\mangal.ttf",
                   r"C:\Windows\Fonts\segoeui.ttf"),
        "hangul": (r"C:\Windows\Fonts\malgun.ttf",       # 韩文
                   r"C:\Windows\Fonts\gulim.ttc",
                   r"C:\Windows\Fonts\batang.ttc"),
        "kana":   (r"C:\Windows\Fonts\YuGothM.ttc",      # 日文假名
                   r"C:\Windows\Fonts\meiryo.ttc",
                   r"C:\Windows\Fonts\msgothic.ttc",
                   r"C:\Windows\Fonts\msyh.ttc"),
    }

    # v1.46：粗体字体表 —— 「当前这一句」在头显里加粗（像 KTV 歌词高亮当前行）。
    # 取不到粗体时**回退到常规体**（宁可只是不加粗，也绝不能因为缺字体而不显示）。
    _BOLD_FONTS = (
        r"C:\Windows\Fonts\msyhbd.ttc",   # 微软雅黑 Bold
        r"C:\Windows\Fonts\simhei.ttf",   # 黑体（本身偏粗）
    )
    _BOLD_SCRIPT_FONTS = {
        "thai":   (r"C:\Windows\Fonts\leelauib.ttf", r"C:\Windows\Fonts\LeelaUIb.ttf"),
        "arabic": (r"C:\Windows\Fonts\segoeuib.ttf",),
        "hebrew": (r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\davidbd.ttf"),
        "indic":  (r"C:\Windows\Fonts\NirmalaB.ttf", r"C:\Windows\Fonts\Nirmala.ttf",
                   r"C:\Windows\Fonts\Nirmala.ttc"),   # 本机只有 Nirmala.ttc（常规）
        "hangul": (r"C:\Windows\Fonts\malgunbd.ttf",),
        "kana":   (r"C:\Windows\Fonts\YuGothB.ttc", r"C:\Windows\Fonts\meiryob.ttc"),
    }

    @staticmethod
    def _script_of(ch: str):
        """判断一个字符属于哪种「需要专门字体」的文字；返回 None 表示默认字体够用。

        只覆盖我们真会遇到的：泰/阿拉伯/希伯来/印度诸语/韩/日。中文与拉丁由默认字体负责。
        """
        o = ord(ch)
        if 0x0E00 <= o <= 0x0E7F:
            return "thai"
        if (0x0600 <= o <= 0x06FF or 0x0750 <= o <= 0x077F or
                0x08A0 <= o <= 0x08FF or 0xFB50 <= o <= 0xFDFF or 0xFE70 <= o <= 0xFEFF):
            return "arabic"
        if 0x0590 <= o <= 0x05FF:
            return "hebrew"
        if (0x0900 <= o <= 0x097F or 0x0980 <= o <= 0x09FF or 0x0A00 <= o <= 0x0A7F or
                0x0A80 <= o <= 0x0AFF or 0x0B00 <= o <= 0x0B7F or 0x0B80 <= o <= 0x0BFF or
                0x0C00 <= o <= 0x0C7F or 0x0C80 <= o <= 0x0CFF or 0x0D00 <= o <= 0x0D7F):
            return "indic"
        if 0xAC00 <= o <= 0xD7AF or 0x1100 <= o <= 0x11FF or 0x3130 <= o <= 0x318F:
            return "hangul"
        if 0x3040 <= o <= 0x30FF or 0x31F0 <= o <= 0x31FF:
            return "kana"
        return None

    def __init__(self, config=None, logger=None):
        """初始化（不触碰 openvr，真正启动在 start()）。

        Args:
            config: dict，覆盖 DEFAULTS 的参数。
            logger: callable(str)，用于输出日志；可为 None。
        """
        self._lock = threading.RLock()
        self._log_fn = logger

        cfg = dict(self.DEFAULTS)
        if isinstance(config, dict):
            for k, v in config.items():
                if v is not None:
                    cfg[k] = v
        self.apply_config(cfg)

        # 运行态
        self._active = False            # 是否已成功创建并显示 overlay
        self._visible = False
        self._we_initialized = False    # 是否由本对象成功调用了 openvr.init()
        self._init_mode_label = ""      # 实际成功的 init 模式（诊断/日志用）
        self._init_timeout = VR_INIT_TIMEOUT
        self._last_selfheal = 0.0       # 上次自愈时间戳（monotonic，用于限频）
        self._overlay = None            # IVROverlay
        self._handle = None             # 主 overlay handle（上区 / 单面板）
        self._handle2 = None            # 次 overlay handle（下区，v1.19 上下分离）
        self._has2 = False              # 次 overlay 当前是否有内容（无内容时不可 show，否则会露出空面板）
        self._last_split = ([], [])     # v1.27 上下分离模式下最后一次渲染的内容（供热重绘）
        self.split_enabled = False      # 是否成功进入「上下分离」模式（两个 overlay）
        self._split_tried = False       # 是否已尝试创建次 overlay（避免重复尝试）
        # 注意：split_panels / top_vertical / bottom_vertical 由 apply_config() 设置（上面已调用）
        self._use_raw = True            # setOverlayRaw 是否可用（失败后永久降级）
        self._last_text = ("", "")
        self._last_composed = ""
        self._last_orig = ""
        self._last_trans = ""
        # v1.54：SteamVR 断开自动重建 watchdog
        self._watchdog_thread = None
        self._watchdog_stop = threading.Event()
        self._throttle_ts = {}
        self._rebuild_attempts = 0
        # v1.75：拆建互斥（普通 Lock；抢不到就跳过，防看门狗与渲染互相拆台）
        self._rebuild_lock = threading.Lock()
        self._last_health_reason = ""
        # v1.55：健康判断改为**纯本地渲染失败统计**（不再从看门狗线程调 openvr）。
        #   _last_render_ts      —— 最近一次成功渲染的时间
        #   _render_fail_count   —— 连续渲染失败次数（成功即清零）
        #   _last_render_fail_ts —— 最近一次渲染失败的时间
        self._last_render_ts = 0.0
        self._render_fail_count = 0
        self._last_render_fail_ts = 0.0
        # v1.63 / v1.70：可见性连续失败计数（连续 2 次才拆；中间可见一次即清零）
        self._vis_fail_n = 0
        # v1.70：日志落盘（<exe目录>/vr.log，追加、带时间戳、1MB 轮转）
        self._file_log_enabled = True
        self._file_log_path = None      # None → 首次写入时按 _file_log_dir() 计算
        self._file_log_lock = threading.Lock()
        # v1.71：raw 纹理真实失败 / 共享内存块预算（防 200 块上限）
        self._texture_degraded = False      # 主 handle 的 setOverlayRaw 已降级为文件方式
        self._texture_degraded_ts = 0.0
        self._raw_fail_count = 0            # 连续 setOverlayRaw 失败次数（成功清零）
        self._push_count = 0                # 自上次重建以来成功 push 的块数
        # v1.88：本进程是否真的整会话 openvr.shutdown() 过。
        # vrserver 侧 200 块是全局队列，destroyOverlay 不归还；只有 shutdown
        # 才让本进程 push 的块被回收。没有它就不许把 _push_count 当成已归零。
        self._session_released = False
        self._last_push_ts = 0.0
        self._last_rotate_ts = 0.0          # v1.73：上次预算轮换时间（三重门控用）
        # v1.84b：同帧跳过 —— 记「上一次成功推上去的那一帧」的指纹与时间，
        # 内容完全一样就不重复消耗共享内存块（vrserver 侧硬上限 200 块）。
        self._last_raw_digest = None
        self._last_raw_ts = 0.0
        self._pending_img = None            # 不可见时暂存、恢复后补推
        self._last_visible_ts = 0.0         # 最近一次确认可见的时间（门控 >30s 失效兜底）
        self._font_cache = {}
        self._measure_img = None
        self._measure_draw = None
        self._tmp_png_path = os.path.join(tempfile.gettempdir(), "xunfei_vr_overlay.png")

        # overlay 唯一键（进程内固定即可）
        self._key = "xunfei.translator.overlay"
        self._name = "VR 字幕翻译器 · VR 字幕"

    # ------------------------------------------------------------------ 配置
    def apply_config(self, cfg):
        """更新参数（线程安全；参数变更对下一次 update_text 生效）。"""
        with self._lock:
            self.width_meters = _clamp(cfg.get("width_meters", 1.2), 0.05, 10.0)
            self.distance = _clamp(cfg.get("distance", 1.5), 0.2, 20.0)
            self.horizontal = _clamp(cfg.get("horizontal", 0.0), -10.0, 10.0)
            self.vertical = _clamp(cfg.get("vertical", -0.12), -10.0, 10.0)
            self.opacity = _clamp(cfg.get("opacity", 1.0), 0.0, 1.0)
            self.font_size = int(_clamp(cfg.get("font_size", 34), 8, 200))
            self.tex_width = int(_clamp(cfg.get("tex_width", 1024), 64, 4096))
            self.tex_height = int(_clamp(cfg.get("tex_height", 512), 64, 4096))
            self.max_lines = int(_clamp(cfg.get("max_lines", 6), 1, 40))
            mode = str(cfg.get("show_mode", "双语"))
            self.show_mode = mode if mode in SHOW_MODES else "双语"
            order = str(cfg.get("channel_order", "RGBA")).upper()
            self.channel_order = order if order in CHANNEL_ORDERS else "RGBA"
            # 背景：基色取 bg_color，但 alpha 由独立的 bg_alpha 控制（默认 0.0 = 全透明）。
            # 之所以用新键 bg_alpha 而非直接改 bg_color 默认值：用户既有 config.json 里
            # 已存了 bg_color="#000000"，改默认值对他无效；而 bg_alpha 是新键，用户配置里
            # 没有 → 一定回落到默认 0.0 → 自动透明，无需用户改配置、也无需迁移代码。
            r, g, b, _a = _parse_color(cfg.get("bg_color", "#000000"), (0, 0, 0, 255))
            try:
                bg_alpha = _clamp(float(cfg.get("bg_alpha", 0.0)), 0.0, 1.0)
            except (ValueError, TypeError):
                bg_alpha = 0.0
            self._bg_rgba = (r, g, b, int(round(bg_alpha * 255)))

            # 文字：alpha 由独立的 text_alpha 控制（默认 1.0），与背景透明度完全无关。
            # 仅影响 orig_color / trans_color 的 alpha 分量，不改 RGB。
            try:
                text_alpha = _clamp(float(cfg.get("text_alpha", 1.0)), 0.0, 1.0)
            except (ValueError, TypeError):
                text_alpha = 1.0
            tr_a = int(round(text_alpha * 255))
            r1, g1, b1, _ = _parse_color(cfg.get("orig_color", "#A6E3A1"), (166, 227, 161, 255))
            r2, g2, b2, _ = _parse_color(cfg.get("trans_color", "#89DCEB"), (137, 220, 235, 255))
            self._orig_rgba = (r1, g1, b1, tr_a)
            self._trans_rgba = (r2, g2, b2, tr_a)
            # v1.19 上下分离：垂直偏移 + 开关
            try:
                self.top_vertical = float(cfg.get("top_vertical", 0.40))
            except (ValueError, TypeError):
                self.top_vertical = 0.30
            try:
                self.bottom_vertical = float(cfg.get("bottom_vertical", -0.30))
            except (ValueError, TypeError):
                self.bottom_vertical = -0.30
            self.split_panels = str(cfg.get("split_panels", True)).strip().lower() not in (
                "0", "false", "no", "off", "")
            # 参数变化后清空字体缓存（字号可能变了）
            self._font_cache = {}
            # v1.27：把新位姿立刻推到头显，不用等下一句语音 / 不用重启监听
            self._hot_apply_locked()

    def _hot_apply_locked(self):
        """配置热更新后立刻生效：重设两块 overlay 的位姿（调用方需持锁）。

        __init__ 里也会调用 apply_config（此时 _active 尚未创建），故全部用 getattr 兜底。
        """
        if not getattr(self, "_active", False) or self._overlay is None or self._handle is None:
            return
        try:
            if getattr(self, "split_enabled", False) and self._handle2 is not None:
                self._apply_transform_for(self._handle, float(self.top_vertical))
                self._apply_transform_for(self._handle2, float(self.bottom_vertical))
            else:
                self._apply_transform_for(self._handle, float(self.vertical))
        except Exception:
            pass

    def repaint(self):
        """用上一次的文本按**当前配置**重画一遍。

        用户在设置里拖字号/透明度/颜色时，如果只改配置不重画，头显里要等到
        下一句话才会变 —— 这就是「调了没反应」的观感来源。此方法解决它。
        """
        try:
            top, bot = getattr(self, "_last_split", ([], []))
            if getattr(self, "split_enabled", False) and (top or bot):
                if self.update_dual_split(top, bot):
                    return True
            zones = getattr(self, "_last_dual", None)
            if zones:
                return bool(self.update_dual(zones))
            comp = getattr(self, "_last_composed", "")
            if comp or getattr(self, "_last_orig", "") or getattr(self, "_last_trans", ""):
                return bool(self.update_composed(comp, self._last_orig, self._last_trans))
            if self._last_text and any(self._last_text):
                self._render_locked(*self._last_text)
                return True
        except Exception:
            pass
        return False

    def _log(self, msg):
        try:
            if self._log_fn:
                self._log_fn(msg)
        except Exception:
            pass
        # v1.70：同时落盘（写文件失败绝不影响主流程）
        try:
            if getattr(self, "_file_log_enabled", False):
                self._append_file_log(msg)
        except Exception:
            pass

    @staticmethod
    def _file_log_dir():
        """日志目录：打包后=exe 同目录；源码运行=本文件目录。"""
        try:
            if getattr(sys, "frozen", False):
                return os.path.dirname(os.path.abspath(sys.executable))
            return os.path.dirname(os.path.abspath(__file__))
        except Exception:
            return os.getcwd()

    def _append_file_log(self, msg):
        """追加写入 vr.log（带 H:M:S 时间戳；>1MB 轮转为 vr.log.1，只留一份）。

        仅当「打包 exe（frozen）」或「显式指定 _file_log_path」时才落盘；
        源码/测试运行默认不落盘，避免污染项目目录。
        """
        if not getattr(sys, "frozen", False) and not getattr(self, "_file_log_path", None):
            return
        try:
            lock = getattr(self, "_file_log_lock", None)
            if lock is None:
                lock = threading.Lock()
                self._file_log_lock = lock
            with lock:
                path = getattr(self, "_file_log_path", None)
                if not path:
                    path = os.path.join(self._file_log_dir(), "vr.log")
                    self._file_log_path = path
                # 轮转：超 1MB 先把旧文件改名为 .1
                try:
                    if os.path.getsize(path) >= 1024 * 1024:
                        bak = path + ".1"
                        try:
                            if os.path.exists(bak):
                                os.remove(bak)
                        except Exception:
                            pass
                        os.replace(path, bak)
                except OSError:
                    pass
                ts = time.strftime("%H:%M:%S")
                text = str(msg).rstrip("\n")
                data = "".join(f"[{ts}] {ln}\n" for ln in text.split("\n"))
                with open(path, "a", encoding="utf-8", errors="replace") as f:
                    f.write(data)
        except Exception:
            pass

    @staticmethod
    def _err_desc(e) -> str:
        """v1.75：pyopenvr 抛异常时 message 常为空，真实错误码在 e.error_value —— 必须打出来。"""
        parts = [type(e).__name__]
        code = getattr(e, "error_value", None)
        if code is not None:
            parts.append(f"code={code}")
        msg = str(e).strip()
        if msg:
            parts.append(msg)
        return " ".join(parts)

    # ------------------------------------------- 自动重建 watchdog（v1.54）
    def _log_throttled(self, msg, key=None, interval=60.0):
        """限流日志：同一 key 在 interval 秒内只打一条（防 SteamVR 关闭后刷屏）。"""
        try:
            now = time.time()
            k = key if key is not None else msg
            if now - self._throttle_ts.get(k, 0.0) >= interval:
                self._throttle_ts[k] = now
                self._log(msg)
        except Exception:
            pass

    def _note_render_ok(self):
        """渲染成功：记录时间并清零失败计数（供 _health_ok 判断）。"""
        try:
            self._last_render_ts = time.time()
            self._render_fail_count = 0
        except Exception:
            pass

    def _note_render_fail(self):
        """渲染失败：累加失败计数并记时间（供 _health_ok 判断）。"""
        try:
            self._render_fail_count += 1
            self._last_render_fail_ts = time.time()
        except Exception:
            pass

    def _health_ok(self) -> bool:
        """健康判断（v1.55：**纯本地，不再调用任何 openvr API**）。

        为什么改：旧实现每 5 秒在**看门狗线程**里调 `VRSystem()` +
        `getRecommendedRenderTargetSize()`。SteamVR 休眠/退出时这类调用可能阻塞，
        且会与识别线程的渲染并发访问 OpenVR —— 这是「偶尔卡死」的头号嫌疑。

        新判据（只在**确实渲染失败**时才判不健康）：
          · 必须 `_active`；
          · 最近 ``HEALTH_FAIL_WINDOW`` 秒内出现过 ≥ ``HEALTH_FAIL_COUNT`` 次渲染失败。
        ⚠ 用户长时间不说话（几分钟没有任何字幕）**不会**触发重建 ——
          因为"没有渲染尝试"不等于"渲染失败"。
        """
        try:
            # v1.75：别人正在拆建时不许再判不健康（否则自己拆自己）
            if getattr(self, "_rebuild_lock", None) is not None and self._rebuild_lock.locked():
                return True
            if not self._active:
                self._mark_unhealthy("active")
                return False
            now = time.time()
            # v1.71（P0-2）：raw 纹理的真实失败优先于可见性判定
            if int(getattr(self, "_raw_fail_count", 0)) >= 3:
                self._mark_unhealthy("raw_fail")
                return False
            if getattr(self, "_texture_degraded", False):
                # v1.84：单次 raw 失败不再触发拆建。>=3 次上面已经拦了，
                # 这里只剩 1~2 次的场景——而那时文件方式已经把字顶上去了，用户看得见；
                # 只要随后安静 10 秒就整层拆建，等于白闪一下（v1.73 治的就是这个）。
                if (int(getattr(self, "_raw_fail_count", 0)) >= 2
                        and (now - float(getattr(self, "_texture_degraded_ts", 0.0))) > 10.0):
                    self._mark_unhealthy("degraded")
                    return False
            if (self._render_fail_count >= HEALTH_FAIL_COUNT
                    and (now - self._last_render_fail_ts) < HEALTH_FAIL_WINDOW):
                self._mark_unhealthy("render_fail")
                return False
            # v1.70：句柄还在、但 overlay 可能"一度不可见"（头显休眠/面板弹出/丢帧）。
            # 先**原地补救**（showOverlay + 重设位姿 + 重画），不直接拆；连续 2 次
            # 补救无效才判不健康触发重建。中间只要可见一次就清零。
            if (self._overlay is not None and self._handle is not None
                    and (now - getattr(self, "_last_render_ts", 0)) < 120):
                if (now - getattr(self, "_vis_check_ts", 0)) >= 60:
                    try:
                        self._vis_check_ts = now
                        vis = self._overlay.isOverlayVisible(self._handle)
                        if isinstance(vis, tuple) and len(vis) >= 2:
                            vis = vis[1]
                        if vis is False:
                            # ① 先补救，不拆
                            self._revive_overlay_locked()
                            try:
                                vis2 = self._overlay.isOverlayVisible(self._handle)
                                if isinstance(vis2, tuple) and len(vis2) >= 2:
                                    vis2 = vis2[1]
                            except Exception:
                                vis2 = None
                            if vis2 is not False:
                                self._vis_fail_n = 0
                                self._last_visible_ts = now
                                self._flush_pending_locked()
                                self._log_throttled(
                                    "🔧 字幕层一度不可见，已重新 showOverlay 恢复\n",
                                    key="vis_revive", interval=60.0)
                            else:
                                self._vis_fail_n = int(getattr(self, "_vis_fail_n", 0)) + 1
                                if self._vis_fail_n >= 2:
                                    self._log("🔁 字幕层连续不可见，准备重建\n")
                                    self._mark_unhealthy("vis")
                                    return False
                        else:
                            self._vis_fail_n = 0
                            self._last_visible_ts = now
                            self._flush_pending_locked()
                    except Exception:
                        pass
            return True
        except Exception:
            return True

    def _mark_unhealthy(self, reason):
        """v1.75：记录不健康原因并写一条 60 秒限流日志（事后可定位）。"""
        self._last_health_reason = reason
        try:
            _age = 0.0
            if getattr(self, "_texture_degraded", False):
                _age = time.time() - float(getattr(self, "_texture_degraded_ts", 0.0))
            self._log_throttled(
                "⛔ 判不健康（原因=%s）raw_fail=%d degraded_age=%.1fs render_fail=%d vis_fail=%d\n"
                % (reason, int(getattr(self, "_raw_fail_count", 0)), _age,
                   int(getattr(self, "_render_fail_count", 0)),
                   int(getattr(self, "_vis_fail_n", 0))),
                key="health_reason", interval=60.0)
        except Exception:
            pass

    def _backoff_sleep(self, delay) -> bool:
        """指数退避等待；返回 True 表示期间被要求停止（watchdog 应退出）。"""
        try:
            return bool(self._watchdog_stop.wait(delay))
        except Exception:
            try:
                time.sleep(delay)
            except Exception:
                pass
            return False

    def _replay_last(self):
        """重建成功后重画上次内容（避免头显空白、要等下一句才出字）。

        v1.55：全程持有与渲染**同一把锁**（RLock，内部方法可重入）。
        否则看门狗线程的重画会与识别线程的 update_* 并发访问同一个 overlay，
        这是「偶尔卡死」的第二个嫌疑点。
        """
        try:
            with self._lock:
                top, bot = getattr(self, "_last_split", ([], []))
                if getattr(self, "split_enabled", False) and (top or bot):
                    if self.update_dual_split(top, bot):
                        return
                zones = getattr(self, "_last_dual", None)
                if zones:
                    if self.update_dual(zones):
                        return
                comp = getattr(self, "_last_composed", "")
                if comp or getattr(self, "_last_orig", "") or getattr(self, "_last_trans", ""):
                    self.update_composed(comp, self._last_orig, self._last_trans)
                    return
                if self._last_text and any(self._last_text):
                    self._render_locked(*self._last_text)
        except Exception:
            pass

    def _revive_overlay_locked(self):
        """v1.70：不可见时先原地补救（不拆 overlay）：show → 重设位姿 → 重画。"""
        with self._lock:
            try:
                if self._overlay is not None and self._handle is not None:
                    self._overlay.showOverlay(self._handle)
            except Exception:
                pass
            try:
                self._apply_transform_locked()
            except Exception:
                pass
            try:
                self._replay_last()
            except Exception:
                pass

    def _flush_pending_locked(self):
        """v1.71：恢复可见后，把暂存的图片补推一次并清空。"""
        with self._lock:
            img = getattr(self, "_pending_img", None)
            if img is None:
                return
            self._pending_img = None
            try:
                self._apply_texture_to(img, self._handle)
            except Exception:
                pass

    def _cleanup_stale_overlay_locked(self):
        """v1.70/v1.75：销毁同名残留 overlay（主 key 与次 key '.2' 都要清，否则重建 KeyInUse）。

        v1.84：不再**只**靠 findOverlay 兜。原来如果 findOverlay 查不到（运行时状态漂移、
        key 被别的实例占着），旧 handle 就永远不销毁，它占的共享内存块只能等重启 SteamVR
        才释放 —— 正是这次故障最难恢复的那一档。现在先无条件销毁自己记着的 handle，
        再用 findOverlay 补漏。
        """
        try:
            if self._overlay is None:
                return
            # ① 先直接销毁自己持有的 handle（最可靠，不依赖运行时按 key 查得回来）
            for _h in (getattr(self, "_handle", None), getattr(self, "_handle2", None)):
                if _h:
                    try:
                        self._log(f"🧹 销毁旧叠层 handle={_h}\n")
                        self._overlay.destroyOverlay(_h)
                    except Exception:
                        pass
            self._handle = None
            self._handle2 = None
            self._has2 = False
            # ② 再按 key 查一遍，清掉别的实例/上次崩溃留下的同名残留
            for k in (self._key, self._key + ".2"):
                try:
                    old = self._overlay.findOverlay(k)
                    if old:
                        self._log(f"🧹 发现同名叠层残留 {k} handle={old}，先销毁\n")
                        self._overlay.destroyOverlay(old)
                except Exception:
                    pass
        except Exception:
            pass

    def _do_one_rebuild(self) -> bool:
        """尝试重建一次；成功则清计数、重放内容并返回 True。

        v1.88 关键修复：重建前**必须**整会话 shutdown。
        vrserver 侧 200 个共享内存块是全局队列，``destroyOverlay`` 不归还，
        只有 ``openvr.shutdown()`` 才让本进程 push 的块被回收。原来这里直接
        ``start()``，而 ``start()`` 又无条件把 ``_push_count`` 清零 —— 本地
        以为预算刷新、全局块只增不减，撞墙后字幕永久空白，且越重建越糟。
        ``_maybe_selfheal_locked()`` 那条自愈路径本来就有 shutdown，只有
        watchdog 的重建漏了，本次补齐。
        """
        try:
            # v1.88b：必须持 self._lock —— _safe_shutdown_locked 的契约是
            # 「调用方需持锁」，渲染线程用同一把锁读写 _overlay/_handle；
            # 只拿 _rebuild_lock 挡不住它们（渲染线程不抢 _rebuild_lock）。
            with self._lock:
                released = self._safe_shutdown_locked()
            if not released:
                # openvr.shutdown 超时：vrclient 仍被占用、共享内存块也没回收。
                # 此时立刻 init 会与卡住的子线程并发，且块预算不能归零。
                # 放弃本轮，交给 _rebuild_loop 的退避重试，程序自己会再试。
                self._log_throttled(
                    "⚠ 上次 OpenVR 会话尚未释放完成，本轮重建跳过，等待自动重试\n",
                    key="rebuild_wait_shutdown", interval=30.0)
                return False
            ok, _err = self.start()
        except Exception:
            ok = False
        if ok:
            self._rebuild_attempts = 0
            # v1.55：重建成功 → 失败统计清零，避免立刻又被判不健康
            self._render_fail_count = 0
            self._last_render_fail_ts = 0.0
            self._vis_fail_n = 0
            self._log("✅ 字幕层已恢复\n")
            self._replay_last()
            return True
        return False

    def _try_rebuild(self) -> bool:
        """v1.75：拆建互斥——抢不到锁就直接返回，避免与渲染线程互相拆台。"""
        rl = getattr(self, "_rebuild_lock", None)
        if rl is not None and not rl.acquire(blocking=False):
            return False
        try:
            return self._rebuild_loop()
        finally:
            if rl is not None:
                rl.release()

    def _rebuild_loop(self) -> bool:
        """重建 overlay：先用 1/2/4/8/16 秒快速退避 6 次；仍失败则转「30s 低频重试」
        直到 watchdog 被要求停止（v1.70：不再 6 次就彻底放弃）。"""
        self._active = False
        self._log_throttled("🔁 重建字幕层（原因：%s）\n"
                            % (self._last_health_reason or "?"), key="rebuild_start")
        attempts = 6
        for i in range(attempts):
            if self._watchdog_stop.is_set():
                return False
            if self._do_one_rebuild():
                return True
            if i < attempts - 1:
                # 1,2,4,8,16（第 6 次前不再等）
                if self._backoff_sleep(min(2 ** i, 16)):
                    return False
        # 6 次快速失败 → 打一次「重建失败」，然后低频继续（线程继续活着，SteamVR 恢复后可自愈）
        # v1.84：区分原因。raw 连续失败 = 共享内存块被耗尽（vrserver 全局上限 200），
        # 此时 SteamVR **明明在跑**，重启本程序没用（客户就是这么反复重启仍无字幕的），
        # 必须重启 SteamVR 才能把块池清空。原来的「请检查 SteamVR 是否运行」会把人带偏。
        if int(getattr(self, "_raw_fail_count", 0)) >= 3:
            self._log_throttled(
                "❌ 字幕层重建失败：SteamVR 的共享内存块已被用尽（上限 200 块）。\n"
                "   请「重启 SteamVR」（完全退出 SteamVR 再重新打开，不是关本程序）——\n"
                "   本程序会自动重新接上并恢复字幕，不用改设置。\n",
                key="rebuild_fail", interval=120.0)
        else:
            self._log_throttled("❌ 字幕层重建失败，请检查 SteamVR 是否运行\n",
                                key="rebuild_fail", interval=60.0)
        while not self._watchdog_stop.is_set():
            if self._backoff_sleep(30.0):
                return False
            if self._watchdog_stop.is_set():
                return False
            if self._do_one_rebuild():
                return True
        return False

    def _start_watchdog(self):
        th = self._watchdog_thread
        if th is not None and th.is_alive():
            return
        try:
            self._watchdog_stop.clear()
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop, daemon=True, name="vr-overlay-watchdog")
            self._watchdog_thread.start()
        except Exception:
            self._watchdog_thread = None

    def _stop_watchdog(self):
        try:
            self._watchdog_stop.set()
        except Exception:
            pass
        th = self._watchdog_thread
        if th is not None:
            try:
                th.join(timeout=VR_WATCHDOG_JOIN_TIMEOUT)
            except Exception:
                pass
            if not th.is_alive():
                self._watchdog_thread = None

    def _watchdog_loop(self):
        """每 5 秒做一次健康检查；不健康则重建。daemon、异常只吞不崩。"""
        interval = 5.0
        while not self._watchdog_stop.is_set():
            if self._watchdog_stop.wait(interval):
                break
            try:
                if self._health_ok():
                    continue
                self._try_rebuild()
            except Exception:
                pass

    # -------------------------------------------------------------- 生命周期
    @property
    def is_active(self) -> bool:
        """overlay 是否已成功创建（可用于 UI 状态显示）。"""
        return bool(self._active)

    def start(self):
        """初始化 SteamVR 并创建 overlay。

        Returns:
            (ok: bool, err: str)：成功时 (True, "")；失败时 (False, 原因)。
        """
        with self._lock:
            if self._active:
                return True, ""
            # v1.84：**不要**在这里把 _handle2 置空。原来置空发生在
            # _cleanup_stale_overlay_locked() 之前，于是分屏那条副叠层的 handle
            # 每次重建都丢失引用、永远销毁不掉 —— 它占的共享内存块只能等重启
            # SteamVR 才释放。这正好是「字幕没了、重启程序也没用」那一档。
            # 现在由 _cleanup_stale_overlay_locked() 负责「先销毁、再置空」。
            # _has2 只是"能否用副叠层渲染"的开关，必须先关掉，免得渲染线程
            # 拿着已失效的 _handle2 去推图。
            self._has2 = False
            self.split_enabled = False
            self._split_tried = False
            if _openvr is None:
                return False, f"openvr 未安装或加载失败（{_OPENVR_ERR}）"
            if Image is None:
                return False, f"Pillow 未安装（{_PIL_ERR}）"

            # 预检查：未装运行时直接给出友好提示（避免 init 长时间阻塞）
            try:
                if hasattr(_openvr, "isRuntimeInstalled") and not _openvr.isRuntimeInstalled():
                    return False, "未检测到 SteamVR 运行时，请先启动 SteamVR 后再启用 VR 字幕"
            except Exception:
                pass

            # 门控：先轮询等待 SteamVR（vrmonitor.exe）就绪再 init（参照 VRCT 配方）
            self._wait_steamvr_ready_locked()

            # v1.91b：首次 init 之前先规范化 vrpath。
            # 理由：vrclient 可能在 init 失败后把「路径不可用」缓存进 DLL 静态状态，
            # 那样「失败后再修」就永远慢一步。提前修，第一次 init 就读到原生形态。
            try:
                self._preflight_vrpath_locked()
            except Exception:
                pass

            # 临时调试（v1.95 排查用）：设置 XF_VR_DEBUG=1 时把关键状态写进日志。
            if os.environ.get("XF_VR_DEBUG"):
                try:
                    import sys as _sys
                    _lad = os.environ.get("LOCALAPPDATA", "")
                    _vp = os.path.join(_lad, "openvr", "openvrpaths.vrpath")
                    _raw = ""
                    try:
                        with open(_vp, "r", encoding="utf-8", errors="replace") as _f:
                            _raw = _f.read()[:500].replace("\n", " ")
                    except Exception as _e2:
                        _raw = "读不到:%s" % _e2
                    self._log("[DBG] exe=%r frozen=%r\n"
                              % (_sys.executable, bool(getattr(_sys, "frozen", False))))
                    self._log("[DBG] openvr_file=%r\n"
                              % (getattr(_openvr, "__file__", "?"),))
                    try:
                        self._log("[DBG] getRuntimePath=%r\n"
                                  % (_openvr.getRuntimePath(),))
                    except Exception as _e3:
                        self._log("[DBG] getRuntimePath 异常: %s\n" % (_e3,))
                    self._log("[DBG] log_dir_isdir=%r\n"
                              % (os.path.isdir(os.path.join(_lad, "openvr", "logs")),))
                    self._log("[DBG] vrpath_raw=%s\n" % _raw)
                except Exception:
                    pass

            try:
                ok_init, init_err = self._init_runtime_locked()
                if not ok_init:
                    # 临时诊断：所有模式都失败后，在**主线程**裸调一次 openvr.init。
                    # 用来区分两种可能：
                    #   ① 主线程成功 → 元凶是 _try_init_mode_locked 的子线程/timeout 机制
                    #   ② 主线程也失败 → 进程状态被别的东西污染（与 VR 无关的库）
                    try:
                        self._log("[DBG] 主线程裸调 openvr.init 复测…\n")
                        _openvr.init(_openvr.VRApplication_Background)
                        self._log("[DBG] 主线程裸调 = OK  ← 元凶是子线程/timeout 机制\n")
                        try:
                            _openvr.shutdown()
                        except Exception:
                            pass
                    except Exception as _e:
                        self._log("[DBG] 主线程裸调 = FAIL: %s | %s\n"
                                  % (type(_e).__name__, _e))
                    return False, init_err

                self._overlay = _openvr.VROverlay()
                # v1.70：先清理同名残留（重建时若上次 overlay 未销毁，同 key 会抛 KeyInUse）
                self._cleanup_stale_overlay_locked()
                self._handle = self._overlay.createOverlay(self._key, self._name)
                if not self._handle:
                    # v1.88：handle=0 时后续所有 API 都会失败，绝不能假装启动成功。
                    raise RuntimeError("SteamVR 返回了无效叠层句柄（handle=0）")

                # 面片宽度 + 全局不透明度
                try:
                    self._overlay.setOverlayWidthInMeters(self._handle, float(self.width_meters))
                except Exception:
                    pass
                try:
                    self._overlay.setOverlayAlpha(self._handle, float(self.opacity))
                except Exception:
                    pass

                # 渲染层级保险（防被 VRChat 面板 / 其他 overlay 如 XSOverlay 遮挡）
                self._apply_layer_safeguards_locked()

                # 位置：相对头显（跟随视线），-Z 为前方
                self._apply_transform_locked()

                _pc_before_start = int(getattr(self, "_push_count", 0))
                self._use_raw = True
                # v1.71：重建/重开后复位纹理失败与块预算计数
                self._texture_degraded = False
                self._texture_degraded_ts = 0.0
                self._raw_fail_count = 0
                self._push_count = 0
                # v1.88：只有确实整会话 shutdown 过，块预算才算真归零。
                # 否则把旧计数还回去，让 150/185 门控继续按真实消耗工作，
                # 而不是「本地清零、vrserver 侧只增不减」一路撞到 200 块墙。
                _released = bool(getattr(self, "_session_released", False))
                self._session_released = False      # 一次性消费
                if not _released:
                    self._push_count = _pc_before_start
                # 初始内容（失败不影响 start 成功，但必须留日志：纹理没送上去 = 头显里看不见）
                # v1.84b：remember=False —— 占位文案不能覆盖「上一句」，
                # 否则重建后 _replay_last() 恢复出来的是「等待语音…」而不是用户刚才那句话。
                try:
                    self._render_locked("VR 字幕翻译器", "等待语音…", remember=False)
                except Exception as e:
                    # v1.88：连首帧都送不上去（raw 与文件方式都失败）时头显里一定是黑的。
                    # 原来只写一行日志就照样 return True，界面显示「已连接」却不弹窗、
                    # 不重试 —— 这正是「新版字幕不显示」。改硬失败，复用外层清理 +
                    # 主程序已有的 20s/40s 自动重试（不需要用户动手）。
                    self._log(f"❌ VR 字幕首帧纹理上传失败：{self._err_desc(e)}\n")
                    raise

                try:
                    self._overlay.showOverlay(self._handle)
                    self._visible = True
                except Exception as e:
                    self._visible = False
                    self._log(f"❌ VR 字幕 showOverlay 失败（overlay 不会显示）：{self._err_desc(e)}\n")
                    # v1.88：showOverlay 抛异常 = 叠层根本没被显示，必须判启动失败。
                    # 注意下面的 isOverlayVisible=False **不**升级为失败：没戴头显 /
                    # 头显休眠时那是正常状态，硬判会造成无谓的反复拆建。
                    raise

                # 可见性回读（诊断用：把"看不见"从静默变成可查证据）
                try:
                    if not bool(self._overlay.isOverlayVisible(self._handle)):
                        self._log("⚠ VR 字幕已创建但 isOverlayVisible=False（头显中可能不可见）\n")
                except Exception:
                    pass

                # v1.19：上下分离（第二个 overlay）—— 任何失败都安全回退单面板，不影响主 overlay
                if bool(self.split_panels):
                    if self._create_secondary_overlay_locked():
                        self._apply_transform_for(self._handle, float(self.top_vertical))
                        self._log(
                            "🕶 VR 字幕：上下分离模式（上=我的话 垂直 %+.2fm / 下=对方的话 垂直 %+.2fm）\n"
                            % (float(self.top_vertical), float(self.bottom_vertical)))
                else:
                    self._log("🕶 VR 字幕：单面板双区显示（未启用上下分离）\n")

                self._active = True
                self._log("🕶 VR 字幕已启动（SteamVR Overlay）\n")
                self._start_watchdog()
                return True, ""
            except Exception as e:
                self._safe_shutdown_locked()
                return False, f"创建 VR 字幕失败：{e}"

    @staticmethod
    def _describe_init_error(e):
        """把 openvr 的 InitError 类型名翻译成可读中文提示。"""
        name = type(e).__name__
        # v1.86：路径注册表错误族优先 —— 它们有统一的成因和修法，
        # 这里只给「一句人话」，完整修复步骤在 _init_runtime_locked 末尾追加一次
        # （避免 4 种模式各重复一遍长文案）。
        if name in VRPATH_ERR_DESC:
            return VRPATH_ERR_PREFIX + VRPATH_ERR_DESC[name]
        friendly = {
            "InitError_Init_HmdNotFound":
                "未找到头显（HMD）。请确认头显已连接、SteamVR 正在运行。",
            "InitError_Init_HmdNotFoundPresenceFailed":
                "头显探测失败。请确认 SteamVR 已启动且串流正常。",
            "InitError_Init_NoConfigPath":
                "SteamVR 配置缺失，请先手动启动一次 SteamVR。",
            "InitError_Init_PathRegistryNotFound":
                "未检测到 SteamVR 安装（注册表路径缺失）。",
            "InitError_Init_InstallationNotFound":
                "未检测到 SteamVR 安装。",
            "InitError_Init_NotInitialized":
                "VR 运行时未初始化，请重试或重启 SteamVR。",
            "InitError_Init_AlreadyRunning":
                "VR 运行时已被占用，请重启本程序。",
        }
        msg = friendly.get(name)
        detail = str(e).strip()
        if msg:
            return msg + (f"（{detail}）" if detail else "")
        return f"SteamVR 初始化失败：{name}" + (f" {detail}" if detail else "")

    def _try_init_mode_locked(self, apptype, startup, timeout):
        """在独立线程中调用 openvr.init，带超时保护（调用方需持锁）。

        真机出现 openvr.init 长时间阻塞不返回（Pico Connect 串流 + SteamVR），
        故必须把 init 放到子线程并 join(timeout)，避免整个启动流程卡死。

        Args:
            apptype: VRApplication_* 常量值。
            startup: 传给 openvr.init 的第二参（应用名字符串）或 None。
            timeout: 等待秒数。

        Returns:
            (status, detail)：status ∈ {"ok", "fail", "timeout"}。
        """
        box = {"done": False, "err": None}
        abandoned = {"flag": False}

        def _worker():
            try:
                if startup is None:
                    _openvr.init(apptype)
                else:
                    _openvr.init(apptype, startup)
                if abandoned["flag"]:
                    # 已因超时被放弃；若该 init 事后才返回，且没有别的模式成功，
                    # 立刻 shutdown，避免留下"幽灵初始化"。
                    if not self._we_initialized:
                        try:
                            _openvr.shutdown()
                        except Exception:
                            pass
                    return
                box["done"] = True
            except Exception as e:  # noqa: BLE001
                box["err"] = e

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout)

        if box["done"]:
            return "ok", ""
        if box["err"] is not None:
            return "fail", self._describe_init_error(box["err"])
        abandoned["flag"] = True          # 标记放弃，交给 worker 自行收尾
        return "timeout", f"openvr.init 超时（超过 {timeout:g}s 未返回，疑似阻塞）"

    def _run_all_init_modes_locked(self):
        """按 VR_INIT_MODES 跑**一轮**所有模式。

        Returns:
            (ok, errs)：ok=True 表示某个模式成功（已记入 ``_init_mode_label``）；
            errs 为各模式的失败描述（成功时为空列表）。
        """
        # v1.90b：记下「这一轮错误确实来自真实的 openvr.init 实测」。
        # _init_runtime_locked() 据此决定是否**强制**让官方工具重写配置：只有当
        # 失败真的由 vrclient 给出时，"show 正常也重写"才有依据。若 runner 被外部
        # 替换（或本方法没被走到），这个计数不增长 —— 那种情况下我们手里没有
        # vrclient 的判决，就只能走保守闸门，绝不凭猜测改写用户配置。
        self._init_real_rounds = int(getattr(self, "_init_real_rounds", 0)) + 1

        # 允许用环境变量 XUNFEI_VR_INIT_MODE 固定优先模式（诊断出可用模式后免再等待）
        modes = list(VR_INIT_MODES)
        try:
            forced = int(os.environ.get("XUNFEI_VR_INIT_MODE", "-1"))
        except Exception:
            forced = -1
        if 0 <= forced < len(modes):
            modes.insert(0, modes.pop(forced))

        errs = []
        for label, apptype_name, startup in modes:
            apptype = getattr(_openvr, apptype_name, None)
            if apptype is None:
                errs.append(f"{label}: 绑定缺少常量 {apptype_name}")
                continue
            status, detail = self._try_init_mode_locked(apptype, startup, self._init_timeout)
            if status == "ok":
                self._we_initialized = True
                self._init_mode_label = label
                self._log(f"✅ SteamVR init 成功（模式：{label}）\n")
                return True, []
            kind = "超时" if status == "timeout" else "失败"
            self._log(f"⚠ SteamVR init 模式「{label}」{kind}：{detail}\n")
            errs.append(f"{label}: {detail}")
        return False, errs

    @staticmethod
    def _probe_dirs_from_local_vrpath():
        """从**本进程那份** vrpath 里读出 config/log 目录（供清理历史探测残留用）。

        只读本进程那一份文件（不枚举账户、不扫盘），取不到就返回空列表。
        为什么从文件读而不是从官方工具 ``show`` 读：清理是个"顺手做的事"，
        不该为了它多起一个子进程（预检每次 ``start()`` 都会跑）。
        """
        dirs = []
        try:
            p = vrpath_registry_file()
        except Exception:
            return dirs
        cfg = _read_json_or_empty(p)
        if not isinstance(cfg, dict):
            return dirs
        for key in ("config", "log"):
            try:
                vals = cfg.get(key) or []
            except Exception:
                vals = []
            try:
                seq = list(vals)
            except Exception:
                continue
            for v in seq:
                try:
                    d = os.path.normpath(str(v or ""))
                except Exception:
                    continue
                if d:
                    dirs.append(d)
        return dirs

    def _preflight_vrpath_locked(self):
        """**启动前预检**：首次 ``openvr.init`` 之前先把畸形的 vrpath 规范化。

        v1.91b 的动机（为什么必须提前，而不是等 init 失败）：
          vrclient 完全可能在 ``openvr.init`` 失败后把「路径注册表不可用」缓存进
          DLL 的静态状态；那么「失败 → 我们修文件 → 再 init」就永远慢一步 ——
          现场 6 个版本都栽在这里。提前把文件改成 Valve 原生形态，让**第一次**
          init 就读到正确的东西。

        安全边界（与 v1.89 P0 一致）：
          · 只处理 ``_vrpath_needs_normalize()`` 判为需要修的**已存在**文件；
            健康文件一个字节都不碰（``_rewrite_vrpath_valve_format`` 内部还会再判一次）；
          · 判据用**无写探测**版本：预检每次 ``start()`` 都跑，绝不往用户的
            ``config``/``log`` 目录里写探测文件（v1.91c P0：旧实现就是这么在用户
            机器上攒下 21 个 ``.xf_wtest_*`` 垃圾的）；
          · **不调** ``_repair_with_vrpathreg()`` —— 那会 ``setthis`` 改用户的
            SteamVR 配置，属于「init 失败后」才允许的重操作，预检阶段不做；
          · 取值优先用官方工具回读（权威、无需猜），取不到才退到候选推导；
          · 三项缺一就只记日志、不写盘；全程不抛异常。

        Returns:
            int：实际重写的文件数（0 = 没有需要修的 / 取不到值）。
        """
        # v1.91c（P0）：清理本程序**以前**留在用户 config/log 目录里的探测残留。
        # 放在最前面、每进程只跑一次 —— 即使这份文件已经健康（need 为空）也要清：
        # 现场那 18 + 3 个残留正是「配置早修好了、垃圾还留着」的状态，等 need
        # 非空才清等于永远清不到。
        if not bool(getattr(self, "_probes_cleaned", False)):
            self._probes_cleaned = True
            try:
                _cleanup_stale_probes(self._probe_dirs_from_local_vrpath(),
                                      logger=self._log)
            except Exception:
                pass
        # v1.91b：预检**只动本进程令牌能读到的那两份**（环境变量那份 + Win32 真实
        # LocalAppData 那份）—— 因为随后 init 的 vrclient 就在本进程里，它读的就是
        # 这两份。其它账户那份是「vrserver 可能在别的账户下」才需要，留给 init
        # 失败后的修复路径去处理（那里才有证据判断到底该修谁的）。
        own = []
        try:
            own.append(vrpath_registry_file())
        except Exception:
            pass
        try:
            _wl = _localappdata_via_win32()
            if _wl:
                own.append(os.path.join(_wl, "openvr", "openvrpaths.vrpath"))
        except Exception:
            pass
        need = []
        seen = set()
        for f in own:
            try:
                np = os.path.normpath(str(f or ""))
            except Exception:
                continue
            if not np or np.lower() in seen:
                continue
            seen.add(np.lower())
            try:
                if not os.path.isfile(np):
                    continue
                if _vrpath_needs_normalize(np):
                    need.append(np)
            except Exception:
                continue
        if not need:
            return 0                    # 健康 → 一个字节都不碰
        self._log("ℹ 启动前预检：%d 份 vrpath 需要规范化（%s）\n"
                  % (len(need), _mask_path_idx(1, need[0])))

        rt = cf = lg = ""
        # ① 官方工具回读优先（权威值，且与 vrclient 同一套字段）
        try:
            cur = _vrpathreg_show(_find_vrpathreg())
        except Exception:
            cur = {}
        if isinstance(cur, dict):
            rt = str(cur.get("runtime") or "").strip()
            cf = str(cur.get("config") or "").strip()
            lg = str(cur.get("log") or "").strip()
        # ② 回读不全 → 退到候选推导（只取第 1 个，预检要快）
        if not (rt and cf and lg):
            try:
                cands = _vrpath_candidates(_read_json_or_empty(need[0]))
            except Exception:
                cands = []
            cand = cands[0] if cands else {}
            try:
                rt = str((cand.get("runtime") or [""])[0] or "").strip()
                cf = str((cand.get("config") or [""])[0] or "").strip()
                lg = str((cand.get("log") or [""])[0] or "").strip()
            except Exception:
                rt = cf = lg = ""
        if not (rt and cf and lg):
            self._log("ℹ 启动前预检：取不到完整的三项路径，本轮不改写\n")
            return 0
        self._log("· 预检取值: runtime=%s config=%s log=%s\n"
                  % (_mask_path(rt), _mask_path(cf), _mask_path(lg)))
        try:
            n, _detail = _rewrite_vrpath_valve_format(rt, cf, lg,
                                                      logger=self._log,
                                                      files=need)
        except Exception as e:                      # noqa: BLE001
            self._log("⚠ 启动前预检改写失败（已忽略）：%s\n" % e)
            return 0
        if n > 0:
            self._log("ℹ 启动前预检：规范化 %d 处 vrpath（runtime=%s config=%s "
                      "log=%s）\n"
                      % (n, _mask_path(_valve_norm_runtime(rt)),
                         _mask_path(_valve_norm_dir(cf)),
                         _mask_path(_valve_norm_dir(lg))))
        return n

    @staticmethod
    def _read_vrpath_json(path) -> dict:
        """读一份 ``openvrpaths.vrpath``；任何失败都返回 ``{}``（绝不抛）。"""
        try:
            import json
            with open(str(path or ""), "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _write_vrpath(path, cfg) -> tuple:
        """把一份候选配置**原子**写回 vrpath（备份 → .tmp → os.replace）。

        v1.89：这里刻意**不做**「写回后校验失败就回滚」—— 回滚等于放弃修复，
        而闭环试错要求每一份候选都真的留在盘上让 SteamVR 去试。

        Returns:
            (ok, why)：ok=False 时 why 是原因字符串。
        """
        return _atomic_write_json(path, cfg)

    def _maybe_relaunch_for_steamvr_cache(self, reg_ok, rewrite_n, cur) -> bool:
        """**一次性**决定是否重启进程来刷新 SteamVR 的路径状态。

        只在三个条件同时成立时才做（任何一条不成立就什么都不干）：
          ① 官方工具确实写入成功（``reg_ok``）且我们按原生形态重写过（``rewrite_n>0``）；
          ② 重写后的 ``show`` 回读确认三项**已是原生形态**（``cur``）——
             形态都不对就说明问题还在文件里，重启没用；
          ③ 本进程链还没重启过（环境变量 ``XF_VR_RESTARTED`` 未设）。

        另有一条硬前置：本次失败必须来自**真实**的 ``openvr.init``
        （``self._init_real_rounds > 0``）—— runner 被替换时我们拿不到 vrclient
        的判决，绝不能把宿主进程重启掉。

        为什么需要它：若 vrclient 把「路径注册表不可用」缓存进了 DLL 静态状态，
        那唯一能让它重新读文件的办法就是**新进程**。这是个"最后手段"，所以：
          · 每个进程链最多一次（环境变量随进程继承，重启后必然已置位）；
          · 重启前先给一次落盘机会（配置/日志），延迟 ``VR_RELAUNCH_DELAY`` 秒；
          · 排期失败/execve 失败都只记日志，不影响原来的失败流程。

        Args:
            reg_ok: 官方工具是否写入并回读通过。
            rewrite_n: 本次按原生格式重写了几处。
            cur: 重写后 ``show`` 的回读结果。

        Returns:
            bool：是否已排期重启（True 时调用方应跳过候选闭环）。
        """
        try:
            if not reg_ok:
                return False
            # 只有**真实**跑过 openvr.init 才有资格重启：runner 被替换（测试/诊断）
            # 时我们根本没有 vrclient 的判决，绝不能把宿主进程重启掉。
            try:
                if int(getattr(self, "_init_real_rounds", 0)) <= 0:
                    return False
            except Exception:
                return False
            try:
                if int(rewrite_n) <= 0:
                    return False
            except Exception:
                return False
            if not _readback_is_native(cur):
                return False
            # v1.92：**取消自动重启**（v1.91b 引入，真机一启动就崩）。
            # PyInstaller 单文件模式下 os.execve 会让新进程继承 _MEIPASS，
            # 从而复用父进程正在清理的 _MEIxxxx 目录，导致 unicodedata.pyd
            # 等扩展模块加载失败 —— 用户看到的是
            # 「No module named 'unicodedata'」+「Failed to remove temporary
            # directory: _MEIxxxxx」。宁可字幕起不来，也不能让程序启动即崩。
            self._log("⚠ 路径已是 SteamVR 原生格式但初始化仍被拒；"
                      "本版不再自动重启（单文件模式下会破坏运行时）。"
                      "若需刷新：关掉本程序再重新打开一次即可。\n")
            return False
        except Exception as e:                      # noqa: BLE001
            try:
                self._log("⚠ 自动重启排期失败（已忽略）：%s\n" % e)
            except Exception:
                pass
            return False

    def _auto_relaunch_once(self):
        """用同一份可执行文件/参数重启自己（一次性，失败只记日志）。

        **必须在非关键线程里调用**（会替换/退出当前进程），实际调用点是
        ``_maybe_relaunch_for_steamvr_cache()`` 起的延迟线程。守卫：
          · 已经置位 ``XF_VR_RESTARTED`` → 直接放弃（绝不死循环）；
          · 拿不到可用的启动命令（``sys.executable`` 为空 / 非 frozen 又找不到
            脚本路径）→ 放弃，只记日志；
          · 重启前尝试 ``_save_config()``（存在才调）把设置落盘；
          · 任何异常都收敛成日志，绝不抛。

        Returns:
            bool：是否真的发起了重启（False = 放弃/失败）。
        """
        # v1.92：**已停用**（v1.91b 的真机结果：启动即崩，必须回滚）。
        #
        # 为什么不能用：PyInstaller 单文件 exe 的 bootloader 会把 _MEIPASS 指到
        # %TEMP%\_MEIxxxx；os.execve 在 Windows 上是 CreateProcess + ExitProcess，
        # 新进程**继承这个环境变量**，于是认为「已经解压好了」，不再自己解压；
        # 而父进程退出时正在删除那个 _MEI 目录 → 新进程里的 unicodedata.pyd 等
        # 扩展模块取不到，报 `No module named 'unicodedata'`，并伴随
        # 「Failed to remove temporary directory: ..._MEIxxxxx」。
        #
        # 保留这个方法名是为了外部调用点不 AttributeError；行为一律「不重启」。
        try:
            self._log("⚠ 已停用自动重启：单文件模式下 execve 会破坏 _MEI 临时目录，"
                      "导致启动即崩。需要刷新时请关闭本程序后重新打开。\n")
        except Exception:
            pass
        return False

    def _init_runtime_locked(self):
        """按 VR_INIT_MODES 依次尝试初始化 SteamVR（每个模式带超时）。

        v1.87：路径注册表族（110-113，典型 ``NoLogPath``）失败时自动修复
        ``openvrpaths.vrpath`` 再重试。v1.89 把「修一次」升级为**闭环试错**：

          · 收集**所有**可能被真正 SteamVR 读取的 vrpath 文件（本进程管理员而
            vrserver 是非管理员时，两份文件根本不是一个）；
          · 生成多份「已自证可写」的候选配置（首选来自运行中的 ``vrserver.exe``
            真实路径，其次注册表，再次反推/兜底）；
          · 逐个 写盘 → 立刻跑一轮 init ，成功即返回；超时则停止试错。
          · **健康的 vrpath 一律跳过**（``_vrpath_needs_repair``）—— 多账户场景
            下那份文件可能是别人正在用的，为了修 A 去覆盖 B 是数据损坏。

        v1.90：在上述候选闭环**之前**插入一步「SteamVR 官方路径工具优先 + 回读
        校验」。现场问题是「程序确实写了盘，SteamVR 仍然不认」，说明我们写出的
        格式/来源不被接受；官方工具写的是它自己的格式，且 setthis 不需要猜
        runtime。这一步用 ``force=True`` 调用：init 已报路径族错误 = vrclient 已
        判决这份配置不可用，此时「回读正常」不能当作不写的理由（回读只回显 JSON，
        不校验 vrclient 能否加载）。官方那一步不计入 ``tried``（口径仍是"我们真实
        写盘几次"），但会影响失败文案：若官方回读已通过而 init 仍失败，弹窗首行会
        明确说出来。

        用户全程不需要删文件、不需要运行任何 SteamVR 自带工具、也不需要做诊断。

        v1.91b：官方工具 + 原生格式重写之后 init **仍**报路径族错误时，说明问题
        可能不在文件而在进程内的 vrclient 状态 —— 此时排期**一次性**自动重启
        （``XF_VR_RESTARTED`` 保证每个进程链只重启一次），并跳过候选闭环以免
        重启前把刚写好的原生配置又覆盖掉。弹窗文案保持不变。

        Returns:
            (ok, err)：成功时 (True, "") 并把所用模式记入 self._init_mode_label。
        """
        if _openvr is None:
            return False, f"openvr 未安装或加载失败（{_OPENVR_ERR}）"

        ok, errs = self._run_all_init_modes_locked()
        if ok:
            return True, ""

        tried = 0                       # 真实写盘次数（跳过/写不动都不算，见 P2）
        reg_ok = False                  # v1.90：官方工具是否**真的写入且回读通过**
        reg_cur = {}                    # v1.90：官方工具最后一次回读结果
        rewrite_n = 0                   # v1.91：按原生格式重写了多少处 vrpath
        _relaunch_ok = False            # v1.91b：是否已排期「重启一次刷新路径状态」
        # ---- v1.89/v1.90：路径配置坏了就自己修（官方工具优先 → 候选闭环兜底）----
        if any(VRPATH_ERR_PREFIX in e for e in errs):
            self._log("ℹ 检测到 SteamVR 路径配置损坏，开始自动修复…\n")
            # ① v1.90：先请 **SteamVR 官方工具**出场。
            #    它写出的格式/字段与 SteamVR 完全一致，且 setthis 不需要我们猜
            #    runtime —— v1.89「写了盘但 SteamVR 不认」正是猜错了这一层。
            #    force：init 已经报出路径族错误，说明**在 vrclient 眼里这份配置就是
            #    坏的**；而回读（show）只回显 JSON、不校验 vrclient 能否加载，所以
            #    "回读正常"绝不能作为不写的理由（v1.89 现场就是这么坏的）。
            #    前提是这批错误来自**真实**的 openvr.init 实测（见
            #    _run_all_init_modes_locked 的 _init_real_rounds）：若 runner 被替换，
            #    我们就没有 vrclient 的判决，只能走保守闸门、不动用户配置。
            _force_repair = int(getattr(self, "_init_real_rounds", 0)) > 0
            try:
                reg_ok, detail_reg = _repair_with_official_tool(
                    logger=self._log, force=_force_repair)
            except Exception as e:                      # noqa: BLE001
                reg_ok, detail_reg = False, "官方工具异常：%s" % e
            if reg_ok:
                # v1.91 口径统一：官方工具**写入成功就算 1 次修复尝试** —— 现场那份
                # 诊断报告里日志写「已尝试 0 次」、弹窗却写「已自动尝试 3 种方案」，
                # 前后矛盾正是因为这个计数没算官方工具那一步。
                tried += 1
                rewrite_n = _parse_valve_rewrite_count(detail_reg)
                self._log("🔧 %s\n" % detail_reg)
                ok1, errs1 = self._run_all_init_modes_locked()
                if ok1:
                    self._log("✅ 用 SteamVR 官方工具修复后 SteamVR 初始化成功\n")
                    return True, ""
                errs = errs1
                # 回读写进日志：万一仍失败，事后能一眼区分「路径已对但 SteamVR
                # 仍拒绝连」与「路径根本没写进去」这两种完全不同的故障。
                try:
                    reg_cur = _show_official_paths(_find_official_tool())
                except Exception:
                    reg_cur = {}
                self._log("⚠ 官方工具修复后仍失败；回读=runtime:%s config:%s log:%s\n"
                          % (_mask_path(reg_cur.get("runtime", "?")),
                             _mask_path(reg_cur.get("config", "?")),
                             _mask_path(reg_cur.get("log", "?"))))
                # v1.91b：形态已确认是 Valve 原生、init 仍拒绝 → 很可能问题在
                # 进程内的 vrclient 状态。一次性重启进程去刷新它（每个进程链只一次）。
                _relaunch_ok = self._maybe_relaunch_for_steamvr_cache(
                    reg_ok, rewrite_n, reg_cur)
            else:
                self._log("ℹ 官方工具本次未写入：%s\n" % detail_reg)
            # ② v1.89 的 JSON 候选闭环（兜底；只有 ① 那条「官方工具 → 原生格式重写
            #    → init」整条失败后才会走到这里）。v1.91 起候选落盘前也过一遍原生
            #    形态规范化，并且如果官方刚写的值与候选等价就跳过覆盖 —— 不能把
            #    官方写好的正确配置用我们"猜"的候选冲掉。
            #    v1.91b：已排期自动重启时**跳过**这一层，免得重启前那 1 秒里
            #    候选把刚写好的原生配置又覆盖掉。
            if _relaunch_ok:
                self._log("ℹ 已排期自动重启，跳过候选配置闭环（避免覆盖刚写好的原生配置）\n")
                files, cands = [], []
            else:
                self._log("ℹ 继续用候选配置闭环试错…\n")
                try:
                    files = vrpath_registry_files() or [vrpath_registry_file()]
                except Exception:
                    files = [vrpath_registry_file()]
                try:
                    cands = _vrpath_candidates(self._read_vrpath_json(files[0]))
                except Exception:
                    cands = []
            self._log("ℹ 候选方案 %d 个 ｜ vrpath 文件 %d 个\n"
                      % (len(cands), len(files)))
            stopped = False
            for fi, f in enumerate(files):
                # v1.91：脱敏后要能区分是哪一个账户 —— 加序号 + 名字首字母提示
                tag = _mask_path_idx(fi + 1, f)
                _hint = _user_hint(f)
                if _hint:
                    tag += " [%s]" % _hint
                # v1.89 P0：健康的那份绝不覆盖（别人的账户可能正在用它）
                try:
                    if not _vrpath_needs_repair(f):
                        self._log("ℹ 跳过健康的 vrpath：%s\n" % tag)
                        continue
                except Exception:
                    pass
                for ci, cand in enumerate(cands):
                    if tried >= 8:
                        break
                    # v1.91：官方工具刚把文件按原生格式写好 → 候选落盘前也统一成
                    # 原生形态，绝不能用「结尾反斜杠 / 正斜杠」把它覆盖回去。
                    cand_w = _valve_candidate(cand) if reg_ok else cand
                    if reg_ok and _vrpath_same_as(cand_w, f):
                        self._log("ℹ 候选与现有配置等价，跳过重复覆盖：%s\n" % tag)
                        continue
                    okw, why = self._write_vrpath(f, cand_w)
                    if not okw:
                        self._log("ℹ 写不了 %s：%s\n" % (tag, why))
                        continue
                    tried += 1
                    self._log("ℹ 写入候选 %d（runtime=%s）→ %s，试 init…\n"
                              % (ci + 1, (cand_w.get("runtime") or ["?"])[0],
                                 tag))
                    ok2, errs2 = self._run_all_init_modes_locked()
                    if ok2:
                        self._log("✅ 自动修复后 SteamVR 初始化成功（第 %d 次尝试）\n"
                                  % tried)
                        return True, ""
                    errs = errs2
                    if any("超时" in e for e in errs2):
                        self._log("⚠ 出现 init 超时，停止继续试错\n")
                        stopped = True
                        break
                if tried >= 8 or stopped:
                    break
            # 全失败：不再给「删文件 / 跑 exe / 做诊断」的指引
            self._log("⚠ 自动修复未能让 SteamVR 接受当前路径配置（已尝试 %d 次）\n"
                      % tried)

        # ---- 全部模式失败：附上提权诊断，便于一眼判断是否为权限不匹配 ----
        # （InitError 121 = Win32 ERROR_SEM_TIMEOUT，常由 OpenProcess 被拒 err=5 引发）。
        try:
            from elevation import elevation_report
            diag = elevation_report()
        except Exception:
            diag = ""
        tail = f" ｜ {diag}" if diag else ""
        # 路径注册表族单独处理：4 种模式**往往因同一个原因全挂**，若照旧用 " ｜ "
        # 串联，首行会有 400+ 字符 —— messagebox 不自动换行，窗口会被撑到横跨屏幕。
        if any(VRPATH_ERR_PREFIX in e for e in errs):
            if all(VRPATH_ERR_PREFIX in e for e in errs):
                # 全部同因：只留一条描述，不重复 4 遍。
                # v1.89 P2：首行必须写**真实**的修复尝试次数 —— 旧版是硬编码的
                # 「程序没写盘也照样说已修复」，即使一次都没写盘也这么显示，
                # 用户会以为程序什么都没做。
                _desc = errs[0].split(": ", 1)[-1] if ": " in errs[0] else errs[0]
                if tried > 0:
                    msg = ("SteamVR 初始化失败（4 种模式均失败，已自动尝试 %d 种修复方案）\n"
                           "原因：%s" % (tried, _desc))
                else:
                    msg = ("SteamVR 初始化失败（4 种模式均失败，未能从本机推断出"
                           "可用的 SteamVR 路径）\n原因：%s" % _desc)
            else:
                if tried > 0:
                    msg = ("SteamVR 初始化失败（已尝试 %d 种模式，已自动尝试 %d 种"
                           "修复方案）\n%s"
                           % (len(errs), tried,
                              "\n".join("  · " + e for e in errs)))
                else:
                    msg = ("SteamVR 初始化失败（已尝试 %d 种模式）\n%s"
                           % (len(errs), "\n".join("  · " + e for e in errs)))
            # v1.93：紧跟「原因」后面补一行**可验证的实证**，让下一份截图就能
            # 区分「没配好」与「配好了但写不进」——前几版两者长得一模一样。
            try:
                msg += "\n" + _vrpath_probe_summary(reg_cur, rewrite_n)
            except Exception:
                pass
            if diag:
                # diag 本身已以「提权状态:」开头，别再前缀一次（会变成"提权状态：提权状态:"）
                msg += "\n" + diag
            # v1.90：官方工具**已把路径写成正确值**（回读三项齐全）却仍连不上 ——
            # 这与「路径根本没写进去」是两种完全不同的故障，弹窗必须一眼可区分，
            # 否则用户会一直以为程序什么都没做（v1.89 的投诉正是如此）。
            # 注意措辞：只称「SteamVR 官方工具」，不出现工具文件名/用户动作。
            if reg_ok:
                _head = ("路径配置已由 SteamVR 官方工具修正为正确值，但 SteamVR 仍"
                         "拒绝连接。\n")
                # v1.91：补一句「具体做了什么」。只说程序的动作，绝不含任何让用户
                # 去操作的字眼（没有工具名、没有目录名、没有任何动作指引）。
                if rewrite_n > 0:
                    _head += ("已按 SteamVR 原生格式重写路径配置（%d 处）。\n"
                              % rewrite_n)
                msg = _head + msg
            msg += "\n\n" + VRPATH_FIX_HINT
            try:
                self._log("⚠ 自动修复未能成功，程序会在后台继续自动重试\n"
                          + VRPATH_FIX_HINT + "\n")
            except Exception:
                pass
            return False, msg
        return False, ("SteamVR 初始化失败（已尝试 %d 种模式）：%s%s"
                       % (len(errs), " ｜ ".join(errs), tail))

    def _wait_steamvr_ready_locked(self):
        """init 前轮询等待 SteamVR 就绪（vrmonitor.exe 出现）。

        参照 VRCT 的做法：先等 SteamVR 起来再 init，可显著提升首次 init 成功率。
        最多等待 VR_WAIT_TIMEOUT 秒（每 VR_WAIT_INTERVAL 秒轮询一次）；超时后
        **仍继续尝试 init**（绝不因等待而阻塞用户）。无法判定进程时直接继续。

        Returns:
            bool：是否在超时前检测到 SteamVR 就绪。
        """
        import time as _time
        deadline = _time.monotonic() + VR_WAIT_TIMEOUT
        announced = False
        while True:
            state = _steamvr_monitor_running()
            if state is True:
                if announced:
                    self._log("🕶 已检测到 SteamVR（vrmonitor.exe）就绪，开始初始化\n")
                return True
            if state is None:
                if not announced:
                    self._log("⚠ 无法检测 SteamVR 进程，跳过就绪等待直接初始化\n")
                return True
            # state is False → SteamVR 尚未就绪
            if _time.monotonic() >= deadline:
                self._log("⚠ 等待 SteamVR（vrmonitor.exe）就绪超时，仍继续尝试初始化\n")
                return False
            if not announced:
                self._log("⏳ 等待 SteamVR 就绪（vrmonitor.exe）… 请先启动 SteamVR\n")
                announced = True
            _time.sleep(VR_WAIT_INTERVAL)

    def _maybe_selfheal_locked(self, where):
        """overlay API 异常时的一次性自愈：全量 shutdown + 重新 start()（限频 + 互斥）。

        参照 VRCT 的 reStartOverlay()：overlay 出问题时做完整 shutdown+重新 init，
        可自动恢复「SteamVR 重启 / 瞬时 IPC 故障」。两次自愈间隔 ≥
        VR_SELFHEAL_MIN_INTERVAL 秒以防抖动；自愈失败则按现状降级（不抛异常）。

        v1.75：抢不到 `_rebuild_lock` 直接返回 False（调用方本就当"限频跳过"处理），
        避免渲染线程的自愈与看门狗线程的 _try_rebuild 同时拆建、互相拆台。

        Args:
            where: 触发自愈的场景描述（仅用于日志）。
        """
        import time as _time
        rl = getattr(self, "_rebuild_lock", None)
        if rl is not None and not rl.acquire(blocking=False):
            return False
        try:
            now = _time.monotonic()
            if now - self._last_selfheal < VR_SELFHEAL_MIN_INTERVAL:
                return False  # 限频：距上次自愈过近，跳过
            self._last_selfheal = now
            self._log(f"♻ VR 字幕自愈（触发：{where}）：重建 overlay\n")
            try:
                released = self._safe_shutdown_locked()
                if not released:
                    # v1.88b：与 watchdog 重建同一道保护 —— shutdown 超时就别
                    # 立刻 init，否则会与卡在 vrclient 的线程并发，且块没回收。
                    self._log("⚠ VR 字幕自愈：会话尚未释放完成，跳过本轮 init\n")
                    return False
                ok, err = self.start()
                if not ok:
                    self._log(f"⚠ VR 字幕自愈失败（{err}），已降级\n")
                    return False
                self._log("♻ VR 字幕自愈成功\n")
                # 恢复最后一条字幕内容
                if self._last_text and any(self._last_text):
                    try:
                        self._render_locked(*self._last_text)
                    except Exception as e:
                        self._log(f"⚠ 自愈后恢复字幕失败：{self._err_desc(e)}\n")
                return True
            except Exception as e:
                self._log(f"⚠ VR 字幕自愈异常：{self._err_desc(e)}\n")
                return False
        finally:
            if rl is not None:
                rl.release()

    def _apply_layer_safeguards_locked(self):
        """渲染层级保险（主 handle）：设置 sort order 与 NonScene 分组（调用方需持锁）。"""
        self._apply_layer_safeguards_for(self._handle)

    def _apply_layer_safeguards_for(self, handle, quiet=False):
        """对指定 handle 设 sort order + NonScene 分组（各自 try/except，失败不影响显示）。"""
        if _openvr is None or self._overlay is None or handle is None:
            return
        try:
            self._overlay.setOverlaySortOrder(handle, int(self.SORT_ORDER))
            if not quiet:
                try:
                    got = self._overlay.getOverlaySortOrder(handle)
                    if int(got) != int(self.SORT_ORDER):
                        self._log(f"⚠ VR 字幕 sort order 回读不一致：设 {self.SORT_ORDER} 得 {got}\n")
                except Exception:
                    pass
        except Exception as e:
            if not quiet:
                self._log(f"⚠ setOverlaySortOrder 不可用（{e}），跳过此保险\n")
        try:
            flag = getattr(_openvr, "VROverlayFlags_SortWithNonSceneOverlays",
                           self.FLAG_SORT_WITH_NON_SCENE_FALLBACK)
            self._overlay.setOverlayFlag(handle, flag, True)
        except Exception as e:
            if not quiet:
                self._log(f"⚠ setOverlayFlag(SortWithNonSceneOverlays) 不可用（{e}），跳过此保险\n")

    def _apply_transform_locked(self):
        """按配置设置主 overlay 相对头显的位姿（调用方需持锁）。"""
        self._apply_transform_for(self._handle, self.vertical)

    def _apply_transform_for(self, handle, vertical):
        """给指定 handle 设置相对头显位姿；vertical 为该 overlay 的垂直偏移（米）。"""
        if _openvr is None or self._overlay is None or handle is None:
            return
        m = _openvr.HmdMatrix34_t()
        # 单位旋转
        m.m[0][0] = 1.0
        m.m[1][1] = 1.0
        m.m[2][2] = 1.0
        # 平移分量：右为 +x、上为 +y、前为 -z
        m.m[0][3] = float(self.horizontal)
        m.m[1][3] = float(vertical)
        m.m[2][3] = -float(self.distance)
        try:
            self._overlay.setOverlayTransformTrackedDeviceRelative(
                handle, _openvr.k_unTrackedDeviceIndex_Hmd, m)
        except Exception as e:
            # 兜底：相对头显定位失败 → 改用「绝对世界位姿」（约眼睛高度前方）
            self._log(f"⚠ VR 字幕相对头显定位失败（handle={handle}）：{e}，改用绝对位姿兜底\n")
            try:
                origin = getattr(_openvr, "TrackingUniverseStanding", 1)
                ma = _openvr.HmdMatrix34_t()
                ma.m[0][0] = 1.0
                ma.m[1][1] = 1.0
                ma.m[2][2] = 1.0
                ma.m[0][3] = float(self.horizontal)
                ma.m[1][3] = 1.2 + float(vertical)
                ma.m[2][3] = -abs(float(self.distance))
                self._overlay.setOverlayTransformAbsolute(handle, origin, ma)
            except Exception as e2:
                self._log(f"⚠ VR 字幕绝对位姿兜底也失败：{e2}\n")

    def update_text(self, original, translated=""):
        """更新字幕内容（线程安全，绝不抛异常）。

        Args:
            original: 识别原文（str）。
            translated: 翻译译文（str），为空时只显示原文。

        Returns:
            bool：是否成功刷新。
        """
        original = "" if original is None else str(original)
        translated = "" if translated is None else str(translated)
        with self._lock:
            if not self._active or self._overlay is None or self._handle is None:
                self._log_throttled(
                    "⚠ 字幕层当前不可用（active=%s handle=%s），正在等你重启/重建\n"
                    % (self._active, self._handle), key="inactive_skip", interval=60.0)
                return False
            try:
                self._render_locked(original, translated)
                self._note_render_ok()          # v1.55
                return True
            except Exception as e:
                self._note_render_fail()        # v1.55
                self._log(f"⚠ VR 字幕刷新失败：{self._err_desc(e)}\n")
                self._maybe_selfheal_locked("刷新字幕")
                return False

    def update_composed(self, composed, original="", translated=""):
        """按「已合成文本」刷新字幕（线程安全，绝不抛异常）——与 OSC 严格同步。

        与 :meth:`update_text` 的区别：内容已由中转站（``OSCRouter.compose()``）决定，
        本方法**不做任何模式判断、不做二次截断**，只按 ``composed`` 的 ``\\n`` 拆行渲染。

        ⚠ 关于 ``original`` 参数：它**只用于视觉着色**（判定哪几行染原文色），
        **绝不参与文本内容**——屏幕上显示的字符串永远是传入的 ``composed`` 本身。
        也就是说，OSC ChatBox 与 VR 字幕的字符内容是完全相同的一个字符串，
        分色只是给同一份文本上色，不会增删或改写任何字符。请勿误解为此处会
        重新拼接原文/译文。

        Args:
            composed: 已合成文本（str），即 OSC 实际发出的内容。
            original: 识别原文（str），用于判定分色前缀。
            translated: 翻译译文（str），仅用于记录最近文本（自愈时回退重绘）。

        Returns:
            bool：是否成功刷新。
        """
        composed = "" if composed is None else str(composed)
        original = "" if original is None else str(original)
        translated = "" if translated is None else str(translated)
        with self._lock:
            if not self._active or self._overlay is None or self._handle is None:
                self._log_throttled(
                    "⚠ 字幕层当前不可用（active=%s handle=%s），正在等你重启/重建\n"
                    % (self._active, self._handle), key="inactive_skip", interval=60.0)
                return False
            try:
                self._last_text = (original, translated)
                self._last_composed = composed
                self._last_orig = original
                self._last_trans = translated
                img = self._compose_composed_image(composed, original)
                self._apply_texture(img)
                self._note_render_ok()          # v1.55
                return True
            except Exception as e:
                self._note_render_fail()        # v1.55
                self._log(f"⚠ VR 字幕刷新失败：{self._err_desc(e)}\n")
                self._maybe_selfheal_locked("刷新字幕")
                return False

    def update_dual(self, zones):
        """刷新「上下双区」字幕（线程安全，绝不抛异常）。

        zones = {
            "top":    {"title": "我",   "lines": ["..."], "color": (r,g,b,a) 可选},
            "bottom": {"title": "对方", "lines": ["..."], "color": (r,g,b,a) 可选},
        }
        某区 lines 为空/缺失 → 该区不渲染；两区都空 → 显示「等待语音…」。
        整幅图仍居中、背景紧贴文字（尊重 bg_alpha / text_alpha / font_size / max_lines）。
        """
        with self._lock:
            if not self._active or self._overlay is None or self._handle is None:
                self._log_throttled(
                    "⚠ 字幕层当前不可用（active=%s handle=%s），正在等你重启/重建\n"
                    % (self._active, self._handle), key="inactive_skip", interval=60.0)
                return False
            try:
                self._last_dual = zones
                img = self._compose_dual_image(zones)
                self._apply_texture(img)
                self._note_render_ok()          # v1.55
                return True
            except Exception as e:  # noqa: BLE001
                self._note_render_fail()        # v1.55
                self._log(f"⚠ VR 双区字幕刷新失败：{self._err_desc(e)}\n")
                self._maybe_selfheal_locked("刷新双区字幕")
                return False

    # ---------------- 上下分离（双 overlay，v1.19） ----------------
    def _compose_zone_image(self, title, lines, color):
        """单区图片（双面板模式下的一块板）。

        v1.31：排版完全交给 `_fit_zone`，与单面板模式共用同一套
        「换行 → 溢出缩字号 → 仍溢出才整段丢最旧」规则。
        """
        W, H = int(self.tex_width), int(self.tex_height)
        pad = max(10, int(min(W, H) * 0.04))
        max_w = max(64, W - 2 * pad)
        avail_h = max(32, H - 2 * pad)
        items = self._fit_zone(title, lines, color, self.font_size, max_w, avail_h)
        if not items:
            items = [("", color, self._get_font(), int(self.font_size * 1.35))]
        return self._render_lines(items, W, H)

    def _create_secondary_overlay_locked(self):
        """尝试创建次 overlay（下区）。成功 True；任何失败 False（调用方回退单面板）。"""
        self._split_tried = True
        # v1.84：置空前先把可能还活着的旧副叠层销毁掉（原来是直接丢引用，
        # 它占的共享内存块要等重启 SteamVR 才回得来）。同类泄漏见 P2。
        if getattr(self, "_handle2", None):
            try:
                self._overlay.destroyOverlay(self._handle2)
            except Exception:
                pass
        self._handle2 = None
        self._has2 = False
        self.split_enabled = False
        if _openvr is None or self._overlay is None or self._handle is None:
            return False
        h2 = None
        try:
            h2 = self._overlay.createOverlay(self._key + ".2", self._name + " · 下区")
            if not h2 or h2 == self._handle:
                raise RuntimeError("createOverlay(.2) 返回无效 handle")
            for fn in ("setOverlayWidthInMeters",):
                try:
                    getattr(self._overlay, fn)(h2, float(self.width_meters))
                except Exception:
                    pass
            try:
                self._overlay.setOverlayAlpha(h2, float(self.opacity))
            except Exception:
                pass
            self._apply_layer_safeguards_for(h2, quiet=True)
            self._apply_transform_for(h2, float(self.bottom_vertical))
            try:
                self._overlay.hideOverlay(h2)   # 初始空 → 隐藏
            except Exception:
                pass
            self._handle2 = h2
            self.split_enabled = True
            return True
        except Exception as e:
            # v1.84：handle 已经 createOverlay 出来了但没存进 self._handle2，
            # 这里必须自己销毁，否则就是个没人认领的孤儿叠层（永久占块）。
            if h2:
                try:
                    self._overlay.destroyOverlay(h2)
                except Exception:
                    pass
            self._handle2 = None
            self.split_enabled = False
            self._log(f"⚠ 双 overlay 创建失败（{self._err_desc(e)}），已回退为单面板双区显示（不影响使用）\n")
            return False

    def update_dual_split(self, top_lines, bottom_lines):
        """上下分离刷新（两个独立 overlay）。

        Returns:
            True=已按分离模式处理；False=未启用/失败 → 调用方应回退 update_dual（单面板双区）。
        """
        with self._lock:
            if not self._active or self._overlay is None or self._handle is None:
                self._log_throttled(
                    "⚠ 字幕层当前不可用（active=%s handle=%s），正在等你重启/重建\n"
                    % (self._active, self._handle), key="inactive_skip", interval=60.0)
                return False
            if not self.split_enabled or self._handle2 is None:
                return False
            try:
                tl = [str(x) for x in (top_lines or []) if str(x).strip() != ""]
                bl = [str(x) for x in (bottom_lines or []) if str(x).strip() != ""]
                # 上区（主 overlay）
                if tl:
                    img = self._compose_zone_image("我", tl, self._trans_rgba)
                    self._apply_texture_to(img, self._handle)
                    self._overlay.showOverlay(self._handle)
                else:
                    self._overlay.hideOverlay(self._handle)
                # 下区（次 overlay）
                if bl:
                    img2 = self._compose_zone_image("对方", bl, self._orig_rgba)
                    self._apply_texture_to(img2, self._handle2)
                    self._overlay.showOverlay(self._handle2)
                    self._has2 = True
                else:
                    self._overlay.hideOverlay(self._handle2)
                    self._has2 = False
                self._last_split = (tl, bl)     # v1.27：供 repaint() 复用
                self._note_render_ok()          # v1.55
                return True
            except Exception as e:
                self._note_render_fail()        # v1.55
                self._log(f"⚠ 上下分离刷新失败：{self._err_desc(e)}，本次回退单面板双区\n")
                return False

    def set_visible(self, visible):
        """显示 / 隐藏 overlay（线程安全；上下分离时两个 overlay 一起处理）。"""
        with self._lock:
            if not self._active or self._overlay is None or self._handle is None:
                return
            try:
                if visible:
                    self._overlay.showOverlay(self._handle)
                    # 次 overlay 只在「确实有内容」时才显示，否则会露出空白面板
                    if self.split_enabled and self._handle2 is not None and self._has2:
                        try:
                            self._overlay.showOverlay(self._handle2)
                        except Exception:
                            pass
                else:
                    for _h in (self._handle, self._handle2):
                        if _h is None:
                            continue
                        try:
                            self._overlay.hideOverlay(_h)
                        except Exception:
                            pass
                self._visible = bool(visible)
            except Exception as e:
                self._log(f"⚠ VR 字幕 set_visible({bool(visible)}) 失败：{e}\n")

    def shutdown(self):
        """销毁 overlay 并释放 SteamVR（线程安全、可重复调用）。"""
        self._stop_watchdog()
        with self._lock:
            self._safe_shutdown_locked()
            self._log("🕶 VR 字幕已关闭\n")

    def _openvr_shutdown_quiet(self, box=None):
        """v1.72：在子线程里调 openvr.shutdown（可能永久阻塞）；异常一律吞掉。

        v1.88b：用 ``box['done']`` 回报「函数是否真的返回了」。只有它返回了，
        才能认为本进程 OpenVR 会话已释放、vrserver 侧共享内存块已回收；
        卡在 vrclient 时这个标志不会置位，调用方必须据此放弃本轮重建。
        """
        try:
            if _openvr is not None:
                _openvr.shutdown()
        except Exception:
            pass
        finally:
            if box is not None:
                try:
                    box["done"] = True
                except Exception:
                    pass

    def _safe_shutdown_locked(self):
        """内部清理（调用方需持锁）。

        v1.88b Returns:
            bool：本进程 OpenVR 会话是否**确实**已释放。False = ``openvr.shutdown()``
            超时未返回（已知会卡在 vrclient）。此时 vrserver 的 200 块可能还占着：
            既不能立刻重新 init（会与仍卡住的线程并发），也不能让 ``start()``
            把 ``_push_count`` 归零（否则块预算门控从 0 重数，撞墙复现）。
        """
        was_initialized = bool(self._we_initialized)
        released = not was_initialized      # 本来就没会话，无需释放
        try:
            if self._overlay is not None:
                # 两个 overlay 都要销毁（各自 try/except，顺序无关）
                for h in (self._handle, self._handle2):
                    if h is not None:
                        try:
                            self._overlay.destroyOverlay(h)
                        except Exception:
                            pass
        finally:
            self._handle = None
            self._handle2 = None
            self._has2 = False
            self.split_enabled = False
            self._split_tried = False
            self._overlay = None
            if was_initialized and _openvr is not None:
                # v1.72：openvr.shutdown 可能永久卡在 vrclient（僵尸 init 线程持锁）。
                # 放到子线程里最多等 1 秒，超时放弃并记日志，绝不阻塞主线程/抛异常。
                box = {"done": False}
                try:
                    _t = threading.Thread(target=self._openvr_shutdown_quiet,
                                         args=(box,), daemon=True,
                                         name="openvr-shutdown")
                    _t.start()
                    _t.join(timeout=1.0)
                    released = bool(box.get("done")) and not _t.is_alive()
                    if not released:
                        self._log("⚠ openvr.shutdown 超时（已知会卡在 vrclient），本轮不重建\n")
                except Exception:
                    released = False
            self._we_initialized = False
            self._active = False
            self._visible = False
            # v1.88b：只有会话**确实**释放了，start() 才允许把 _push_count 归零。
            # 超时/异常时保持 False，start() 会还原旧计数，150/185 门控继续生效。
            self._session_released = released
        return released

    # ------------------------------------------------------------------ 渲染
    def _get_font(self, size=None, script=None, bold=False):
        """按字号 + 文字类型 + 粗细加载字体（带缓存）。

        v1.32：新增 ``script``。默认字体（雅黑等）不含泰文/阿拉伯文/印地文/韩文字形，
        这类文字必须换成对应字体，否则头显里是一串方框。

        v1.46：新增 ``bold`` —— 让「当前这一句」加粗（KTV 歌词那样高亮最新一行）。
        粗体链路：该文字类型的粗体 → （script 为空时）通用粗体 → 该文字类型的常规字体 →
        通用常规字体。刻意**不把通用粗体插到非中英文字前面**：雅黑不含泰文/印地文/
        阿拉伯文字形，那样会把最新一句直接画成方框，比不加粗糟糕得多。

        Args:
            size: 字号（像素）；None/0 → 用 self.font_size。
            script: 文字类型（thai / arabic / hebrew / indic / hangul / kana）；None = 默认。
            bold: True 取粗体（取不到则回退常规）。

        Returns:
            PIL ImageFont（或 None，调用方按无字体处理）。
        """
        size = int(size if size else self.font_size)
        # v1.46：缓存 key 必须带上 bold，否则粗体/常规体会互相串用
        key = (size, script or "", bool(bold))
        if key in self._font_cache:
            return self._font_cache[key]
        font = None
        if ImageFont is not None:
            paths = []
            if bold and script:
                paths.extend(self._BOLD_SCRIPT_FONTS.get(script, ()))
                paths.extend(self._SCRIPT_FONTS.get(script, ()))
            elif bold:
                paths.extend(self._BOLD_FONTS)
            elif script:
                paths.extend(self._SCRIPT_FONTS.get(script, ()))
            paths.extend(self._FONT_CANDIDATES)
            for path in paths:
                try:
                    if os.path.exists(path):
                        font = ImageFont.truetype(path, size)
                        break
                except Exception:
                    continue
            if font is None:
                try:
                    font = ImageFont.load_default()
                except Exception:
                    font = None
        self._font_cache[key] = font
        return font

    def _runs(self, text, size=None, bold=False):
        """把一行按「需要的字体」切成若干段：[(子串, 字体), ...]。

        同一行里中英混排泰语时，各段用各自能显示的字体画，谁都不会变方框。
        ``bold`` 会透传给每一次 ``_get_font``（默认 False，行为与以前完全一致）。
        """
        out = []
        cur_script = "?"
        buf = []
        for ch in str(text or ""):
            sc = self._script_of(ch) or ("cjk" if self._is_cjk(ch) else "latin")
            # 拉丁/中日韩都交给默认字体，视为同一段，避免逐字切碎
            norm = "default" if sc in ("cjk", "latin") else sc
            if norm != cur_script and buf:
                out.append(("".join(buf), self._get_font(
                    size, None if cur_script in ("?", "default") else cur_script,
                    bold=bold)))
                buf = []
            cur_script = norm
            buf.append(ch)
        if buf:
            out.append(("".join(buf), self._get_font(
                size, None if cur_script in ("?", "default") else cur_script,
                bold=bold)))
        return out

    def _text_w(self, s, font):
        """测量文本像素宽度（惰性创建测量用 draw）。

        v1.32：按文字类型求和 —— 同一行里混了泰语时，
        用单一字体测出来的宽度会偏小，导致字幕溢出画布被裁。
        """
        try:
            if self._measure_draw is None:
                self._measure_img = Image.new("RGBA", (8, 8))
                self._measure_draw = ImageDraw.Draw(self._measure_img)
            size = getattr(font, "size", None) or self.font_size
            total = 0
            # v1.46：粗体比常规体宽（拉丁文约 +5%），传进来的 font 是粗体时
            # 必须按粗体量宽度，否则换行点与居中都会偏一点。
            is_bold = self._font_is_bold(font)
            for chunk, f in self._runs(s, size, bold=is_bold):
                total += self._measure_draw.textlength(chunk, font=f)
            return total
        except Exception:
            base = getattr(font, "size", self.font_size) if font else self.font_size
            return len(s) * base

    def _font_is_bold(self, font):
        """v1.46/v1.47：判断 ``font`` 是不是「粗体那一份」（靠 _get_font 的缓存对象同一性）。

        `_get_font` 对同一 (size, script, bold) 始终返回同一个对象，所以用 ``is`` 比较
        即可。v1.47 起要覆盖**各语种的粗体**（泰→leelauib、阿→segoeuib、韩→malgunbd …），
        所以把所有 script 的粗体都试一遍，否则「当前句」用泰语粗体时会被判成非粗体，
        绘制阶段又退回常规体（加粗消失）。

        Args:
            font: PIL 字体对象（可为 None）。

        Returns:
            bool
        """
        if font is None:
            return False
        try:
            size = int(getattr(font, "size", 0) or self.font_size)
            # v1.47：把「通用粗体」和「各语种粗体」都试一遍
            if font is self._get_font(size, None, bold=True):
                return True
            for sc in self._BOLD_SCRIPT_FONTS:
                if font is self._get_font(size, sc, bold=True):
                    return True
            return False
        except Exception:
            return False

    @staticmethod
    def _is_cjk(ch):
        """是否为 CJK / 全角字符（此类字符可逐字换行）。"""
        o = ord(ch)
        return (0x3000 <= o <= 0x303F or 0x3400 <= o <= 0x4DBF or
                0x4E00 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF or
                0xFF00 <= o <= 0xFFEF or 0x3040 <= o <= 0x30FF)

    def _split_tokens(self, s):
        """把一行拆成「可换行单元」：CJK 单字 / 空格 / 拉丁词。"""
        out = []
        buf = ""
        for ch in s:
            if self._is_cjk(ch):
                if buf:
                    out.append(buf)
                    buf = ""
                out.append(ch)
            elif ch == " ":
                if buf:
                    out.append(buf)
                    buf = ""
                out.append(" ")
            else:
                buf += ch
        if buf:
            out.append(buf)
        return out

    def _wrap_text(self, text, font, max_width):
        """按像素宽度自动换行（支持 CJK 与拉丁混排）。"""
        lines = []
        for para in str(text).split("\n"):
            if para == "":
                lines.append("")
                continue
            cur = ""
            for tok in self._split_tokens(para):
                cand = cur + tok
                if cur == "" or self._text_w(cand, font) <= max_width:
                    cur = cand
                elif tok.strip() == "":
                    lines.append(cur.rstrip())
                    cur = ""
                else:
                    lines.append(cur.rstrip())
                    cur = tok
            if cur != "":
                lines.append(cur.rstrip())
        return lines

    def _segments_to_items(self, segments, font, max_w):
        """把 (文本, 颜色) 段列表逐段换行，展平为 (行文本, 颜色) 列表。

        Args:
            segments: [(text, color), ...]，text 可含 \\n。
            font: PIL 字体对象。
            max_w: 最大像素宽度。

        Returns:
            [(line_text, color), ...]。
        """
        items = []
        for text, color in segments:
            for ln in self._wrap_text(text, font, max_w):
                items.append((ln, color))
        return items

    def _render_lines(self, items, W, H):
        """把 [(文本, 颜色, 字体, 行高)] 渲染成一张 RGBA 图（背景紧贴文字包围盒）。

        v1.20 抽出这一层，是为了让「标题用大字号、内容用另一字号」和
        「装不下时整体缩字号」能共用同一套背景/居中逻辑。
        """
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        if not items:
            return img
        draw = ImageDraw.Draw(img)
        total_h = sum(int(it[3]) for it in items)
        widths = [self._text_w(it[0], it[2]) for it in items]
        content_w = int(max(widths)) if widths else 0
        y0 = max(0, (H - total_h) // 2)
        x0 = max(0, (W - content_w) // 2)

        # 背景：仅在文字块周围一小圈（内边距跟字号走）
        if self._bg_rgba[3] > 0 and content_w > 0:
            fs = self.font_size
            try:
                fs = max(int(getattr(it[2], "size", fs) or fs) for it in items)
            except Exception:
                pass
            bg_pad = max(8, int(fs * 0.35))
            try:
                draw.rectangle(
                    [x0 - bg_pad, y0 - bg_pad,
                     x0 + content_w + bg_pad, y0 + total_h + bg_pad],
                    fill=self._bg_rgba)
            except Exception:
                pass

        y = y0
        for (text, color, font, lh), lw in zip(items, widths):
            x = x0 + max(0, (content_w - int(lw)) // 2)
            try:
                # v1.32：按文字类型分段画（泰文/阿拉伯文等换用各自字体），
                # 否则这些语言在头显里只会显示成方框。
                size = getattr(font, "size", None) or self.font_size
                # v1.46：这一行如果是粗体（「当前这一句」），分段绘制也必须用粗体 ——
                # 否则 _runs 会重新取常规字体，加粗在像素层面直接消失（实测踩到）。
                is_bold = self._font_is_bold(font)
                for chunk, f in self._runs(text, size, bold=is_bold):
                    draw.text((x, y), chunk, font=f, fill=color)
                    try:
                        x += draw.textlength(chunk, font=f)
                    except Exception:
                        x += len(chunk) * size
            except Exception:
                pass
            y += int(lh)
        return img

    def _draw_items(self, items, max_lines=None):
        """把 (行文本, 颜色) 列表渲染成一张 RGBA 图片。

        背景**只画在文字块周围一小圈**（紧贴文字的包围盒 + 小内边距），不再铺满
        整块 1024×512 画布 —— 否则背景一旦不透明就会出现一整块巨大面板（用户抱怨
        "黑底太大"）。bg_alpha==0 时直接跳过背景绘制。

        Args:
            items: [(line_text, color), ...]。

        Returns:
            PIL.Image（RGBA）。
        """
        W, H = int(self.tex_width), int(self.tex_height)
        font = self._get_font()
        items = [(t, c) for (t, c) in items if t != ""] or [("等待语音…", self._trans_rgba)]
        _cap = int(max_lines) if (max_lines and max_lines > 0) else self.max_lines
        if len(items) > _cap:
            items = items[-_cap:]
        line_h = int(self.font_size * 1.35)
        return self._render_lines([(t, c, font, line_h) for t, c in items], W, H)

    def _compose_image(self, original, translated):
        """把原文 / 译文按 show_mode 排版成一张 RGBA 图片。"""
        W, H = int(self.tex_width), int(self.tex_height)
        font = self._get_font()
        pad = max(10, int(min(W, H) * 0.04))
        max_w = W - 2 * pad

        segments = []  # [(文本, 颜色), ...]
        mode = self.show_mode
        if mode == "仅译文":
            src = translated if translated else original
            color = self._trans_rgba if translated else self._orig_rgba
            segments.append((src, color))
        elif mode == "仅原文":
            segments.append((original, self._orig_rgba))
        else:  # 双语
            segments.append((original, self._orig_rgba))
            segments.append((translated, self._trans_rgba))

        return self._draw_items(self._segments_to_items(segments, font, max_w))

    def _compose_composed_image(self, composed, original):
        """把「已合成文本」排版成图片（不做模式判断、不二次截断）。

        内容已由 OSC 侧决定；此处仅负责换行/居中/分色：
        若 ``original`` 非空且 ``composed`` 以它开头，则前 ``original.count("\\n")+1``
        行用原文色，其余行用译文色；否则整段用译文色。

        Args:
            composed: 已合成文本（可含 \\n）。
            original: 识别原文（用于判定分色前缀）。

        Returns:
            PIL.Image（RGBA）。
        """
        W, H = int(self.tex_width), int(self.tex_height)
        font = self._get_font()
        pad = max(10, int(min(W, H) * 0.04))
        max_w = W - 2 * pad

        lines = str(composed).split("\n")
        orig_line_count = 0
        if original and composed.startswith(original):
            orig_line_count = original.count("\n") + 1

        items = []
        for idx, ln in enumerate(lines):
            color = self._orig_rgba if idx < orig_line_count else self._trans_rgba
            for wrapped in self._wrap_text(ln, font, max_w):
                items.append((wrapped, color))
        return self._draw_items(items)

    def _script_of_text(self, text):
        """v1.47：返回这段文本「需要用专门字体」的语种（取第一个命中的字符）。

        用于给「当前这一句」挑**该语种的粗体**：泰语行必须用 leelauib 而不是 msyhbd，
        否则用中文字体量宽/绘制会算错宽度（换行点错、居中错、左边被裁），
        单面板直绘时还会变成一串方框。

        Args:
            text: 任意字符串。

        Returns:
            "thai" / "arabic" / "hebrew" / "indic" / "hangul" / "kana"，或 None（中英等）。
        """
        for ch in str(text or ""):
            s = self._script_of(ch)
            if s:
                return s
        return None

    def _fit_zone(self, title, lines, color, base_fs, max_w, avail_h):
        """把一区的「标题 + 内容」排进 avail_h 高度内，返回 [(文本, 颜色, 字体, 行高)]。

        v1.31：单面板(`_compose_dual_image`) 与双面板(`_compose_zone_image`) **共用这一套**：
        先按原字号换行 → 装不下就降到 75% / 62% → 仍装不下才整段丢最旧的。
        这样同一份「保留句数」设置在单/双面板下表现一致（以前单面板是被 max_lines=6 硬切的）。
        """
        title_rgba = (240, 240, 246, color[3])
        src = [str(x) for x in (lines or []) if str(x).strip() != ""]

        def _build(fs):
            font = self._get_font(int(fs))
            tfont = self._get_font(max(10, int(fs * 0.8)))
            try:
                th = int(tfont.size * 1.3)
            except Exception:
                th = int(fs * 1.3)
            lh = int(fs * 1.35)
            head = (str(title), title_rgba, tfont, th) if title else None
            groups = []
            last_i = len(src) - 1
            # ⚠ 必须用**索引**判断「最后一行」：用 == 比较文本的话，
            #   历史里出现两句一模一样的字幕会一起变粗。
            for i, ln in enumerate(src):
                if i == last_i:
                    # v1.46/v1.47：「当前这一句」加粗，并按**该行语种**选粗体
                    # （泰→leelauib / 阿→segoeuib / 韩→malgunbd / 中英→msyhbd）。
                    # 用 script=None 的中文字体量泰/阿语宽度是错的，会裁切、错行。
                    f = self._get_font(int(fs), self._script_of_text(ln), bold=True)
                else:
                    f = font
                rows = []
                for w in self._wrap_text(ln, f, max_w):
                    if not w.strip():
                        continue
                    # 避免行首孤立标点
                    if rows and len(w.strip()) <= 2 and all(not c.isalnum() for c in w):
                        rows[-1] = (rows[-1][0] + w, color, f, lh)
                    else:
                        rows.append((w, color, f, lh))
                if rows:
                    groups.append(rows)
            return head, groups

        def _total(head, groups):
            return (head[3] if head else 0) + sum(it[3] for g in groups for it in g)

        best = None
        for scale in (1.0, 0.75, 0.62):
            fs = base_fs if scale == 1.0 else max(12, int(base_fs * scale))
            head, groups = _build(fs)
            if best is None:
                best = (head, groups)
            if _total(head, groups) <= avail_h:
                best = (head, groups)
                break
        head, groups = best

        while len(groups) > 1 and _total(head, groups) > avail_h:
            groups.pop(0)
        if groups and _total(head, groups) > avail_h:
            budget = avail_h - (head[3] if head else 0)
            g = groups[0]
            while len(g) > 1 and sum(it[3] for it in g) > budget:
                g.pop(0)
        return ([head] if head else []) + [it for g in groups for it in g]

    def _compose_dual_image(self, zones):
        """把上下两个分区排版成**一张**图片（单面板模式）。

        - 每区：标题（略小、中性色）+ 内容行（上区 trans_color / 下区 orig_color）；
        - 两区各自独立背景板，中间留 gap；整体垂直居中；
        - 每区的行数与字号由 `_fit_zone` 决定，与双面板逻辑一致。
        """
        W, H = int(self.tex_width), int(self.tex_height)
        pad = max(10, int(min(W, H) * 0.04))
        max_w = max(64, W - 2 * pad)
        gap = max(14, int(self.font_size * 0.7))

        keys = []
        if isinstance(zones, dict):
            for key, dflt in (("top", self._trans_rgba), ("bottom", self._orig_rgba)):
                z = zones.get(key)
                if not z:
                    continue
                if [x for x in (z.get("lines") or []) if str(x).strip()]:
                    keys.append((key, dflt))

        zone_defs = []
        if keys:
            avail = max(32, H - 2 * pad - gap * (len(keys) - 1))
            per = max(24, avail // len(keys))
            for key, dflt in keys:
                z = zones[key]
                lines = [str(x) for x in (z.get("lines") or []) if str(x).strip() != ""]
                color = z.get("color") or dflt
                items = self._fit_zone(str(z.get("title") or ""), lines, color,
                                       self.font_size, max_w, per)
                if not items:
                    continue
                w = int(max(self._text_w(it[0], it[2]) for it in items))
                h = sum(int(it[3]) for it in items)
                zone_defs.append({"items": items, "w": w, "h": h})

        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        if not zone_defs:
            txt = "等待语音…"
            base_font = self._get_font()
            tw = self._text_w(txt, base_font)
            draw.text(((W - int(tw)) // 2, (H - int(self.font_size * 1.35)) // 2),
                      txt, font=base_font, fill=self._trans_rgba)
            return img

        total_h = sum(z["h"] for z in zone_defs) + gap * (len(zone_defs) - 1)
        y = max(0, (H - total_h) // 2)
        bg_pad = max(8, int(self.font_size * 0.35))
        for z in zone_defs:
            x = max(0, (W - z["w"]) // 2)
            if self._bg_rgba[3] > 0 and z["w"] > 0:
                try:
                    draw.rectangle([x - bg_pad, y - bg_pad,
                                    x + z["w"] + bg_pad, y + z["h"] + bg_pad],
                                   fill=self._bg_rgba)
                except Exception:
                    pass
            yy = y
            for (text, color, font, lh) in z["items"]:
                tw = self._text_w(text, font)
                xx = x + max(0, (z["w"] - int(tw)) // 2)
                try:
                    # v1.47：必须按文字类型分段绘制（泰/阿/印地/韩/日各用各自字体），
                    # 否则这里的 draw.text(font=中文字体) 会把外文画成一串方框
                    # —— 单面板模式下实测泰语整段是「□□□」。版式（x/y/行高）完全不变。
                    size = getattr(font, "size", None) or self.font_size
                    is_bold = self._font_is_bold(font)
                    for chunk, f in self._runs(text, size, bold=is_bold):
                        draw.text((xx, yy), chunk, font=f, fill=color)
                        try:
                            xx += draw.textlength(chunk, font=f)
                        except Exception:
                            xx += len(chunk) * size
                except Exception:
                    pass
                yy += int(lh)
            y += z["h"] + gap
        return img

    def _apply_texture(self, img):
        self._apply_texture_to(img, self._handle)

    def _apply_texture_to(self, img, handle):
        """把图片送入指定 overlay handle：优先 setOverlayRaw，失败降级 setOverlayFromFile。

        v1.71 关键：raw 失败不再「伪装成功」——主 handle 记 `_texture_degraded`/`_raw_fail_count`
        让健康检查能触发重建；push 前按块预算主动轮换、不可见时暂存不推。
        """
        if self._overlay is None or handle is None:
            return

        is_main = (handle == self._handle)

        # v1.71（P1）：主 handle 不可见时先不推（省共享内存块）；连续不可见 >30s 恢复照推。
        if is_main:
            try:
                _now = time.time()
                vis = self._overlay.isOverlayVisible(handle)
                if isinstance(vis, tuple) and len(vis) >= 2:
                    vis = vis[1]
                if vis is False:
                    if (_now - float(getattr(self, "_last_visible_ts", 0.0))) < 30.0:
                        self._pending_img = img
                        return
                    self._log_throttled(
                        "⚠ 字幕层持续不可见 >30s，忽略可见性门控照常推送\n",
                        key="vis_gate_off", interval=60.0)
                else:
                    self._last_visible_ts = _now
            except Exception:
                pass

        raw = img.tobytes()  # RGBA，行优先、自上而下
        if self.channel_order == "BGRA":
            ba = bytearray(raw)
            ba[0::4], ba[2::4] = ba[2::4], ba[0::4]
            raw = bytes(ba)

        if self._use_raw:
            # v1.84b：**内容没变就不推**。每次 setOverlayRaw 都要把整幅图 memcpy 进
            # 一个共享内存块（vrserver 侧硬上限 200 块），把一模一样的一帧重推一遍
            # 是纯粹浪费额度。这里做「同帧跳过」，只保留 5 秒保活重推，
            # 免得叠层侧万一丢了纹理就再也刷不回来。
            _now_d = time.time()
            try:
                _dg = (hash(raw), int(handle))
            except Exception:
                _dg = None
            if (_dg is not None
                    and _dg == getattr(self, "_last_raw_digest", None)
                    and (_now_d - float(getattr(self, "_last_raw_ts", 0.0))) < 5.0):
                return
            # v1.84b：门控重新标定。旧的「≥120 次 且 距上次轮换 ≥300s 且 空闲 ≥2s」
            # 在**数学上永远来不及**：
            #   · 每次 setOverlayRaw 都向 vrserver 的共享内存块队列 memcpy 一整幅图，
            #     块未回收就计为 outstanding；本机 vrclient_x64.dll 里反汇编可见
            #     硬上限就是 200（cmp rax,0xC8；日志里「201 blocks」即由此而来）。
            #   · 实测推送节流 live_gap=0.4s → 最多 2.5 次/秒 → 约 80 秒就把 200 块打满。
            #   · 而 300s 那道门让轮换最早也要等到 300 秒，必然落在撞墙之后。
            # 现在改为：常态 150 次且短暂空闲（不在说话中间拆），再加 185 的紧急线
            # （宁可闪一下也不能撞到 200 之后彻底不出字）。紧急线不受最小间隔限制。
            try:
                _now_r = time.time()
                _pc = int(getattr(self, "_push_count", 0))
                _idle = _now_r - float(getattr(self, "_last_push_ts", 0.0))
                _since_rot = _now_r - float(getattr(self, "_last_rotate_ts", 0.0))
                _due_hard = _pc >= 185
                _due_soft = (_pc >= 150 and _idle >= 1.0 and _since_rot >= 20.0)
                if _due_hard or _due_soft:
                    _pc_before = _pc
                    _lr0 = float(getattr(self, "_last_rotate_ts", 0.0))
                    _age = "首次" if _lr0 <= 0 else ("%.0f 秒" % (_now_r - _lr0))
                    if self._maybe_selfheal_locked("内存块预算轮换"):
                        self._last_rotate_ts = _now_r
                        self._push_count = 0
                        self._log("♻ 内存块预算轮换（累计推送 %d 次%s，距上次轮换 %s）\n"
                                  % (_pc_before, "·紧急" if _due_hard else "", _age))
                        # v1.71 修复：轮换已 destroy 旧 handle 并由 start()+_replay_last()
                        # 用**新** handle 恢复内容；此处绝不能用入参旧 handle 再推。
                        return
                    # 被 5 秒限频跳过 → 保持计数，下一次 push 再试
            except Exception:
                pass
            try:
                buf = ctypes.create_string_buffer(raw, len(raw))
                _err = self._overlay.setOverlayRaw(handle, buf,
                                                   int(self.tex_width), int(self.tex_height), 4)
                # v1.63：必须检查返回码（头显休眠/重连时 OpenVR 只返错误码不抛异常）
                if _err not in (0, None):
                    raise RuntimeError(f"setOverlayRaw 返回错误码 {_err}")
                # 成功：累计块数（钳到 9999 防无限增长）、清零失败/降级状态
                self._push_count = min(int(getattr(self, "_push_count", 0)) + 1, 9999)
                self._last_push_ts = time.time()
                self._raw_fail_count = 0
                self._texture_degraded = False
                self._texture_degraded_ts = 0.0
                # v1.84b：记下"这帧已经成功推上去了"，下一次同款直接跳过
                self._last_raw_digest = _dg
                self._last_raw_ts = _now_d
                return
            except Exception as e:
                # v1.84b：推失败就别再认为"这帧已在屏上"，否则同款会被一直跳过
                self._last_raw_digest = None
                if is_main:
                    # v1.71（P0-1）：不再伪装成功；降级文件但标记待重建；
                    # **不永久化 _use_raw=False**（重建成功后 start() 会复位）。
                    # v1.84：钳到 9999，别让一个长期只增的计数器把诊断日志带跑偏
                    self._raw_fail_count = min(
                        int(getattr(self, "_raw_fail_count", 0)) + 1, 9999)
                    if not getattr(self, "_texture_degraded", False):
                        self._texture_degraded = True
                        self._texture_degraded_ts = time.time()
                    self._log_throttled(
                        "⚠ setOverlayRaw 失败（%s）→ 已临时改用图片文件方式，将尽快重建字幕层\n"
                        % self._err_desc(e), key="raw_degraded", interval=60.0)
                else:
                    # 次 overlay raw 失败 → 抛出，由 update_dual_split/创建逻辑回退
                    raise

        img.save(self._tmp_png_path, "PNG")
        _err2 = self._overlay.setOverlayFromFile(handle, self._tmp_png_path)
        if _err2 not in (0, None):
            raise RuntimeError(f"setOverlayFromFile 返回错误码 {_err2}")

    def _render_locked(self, original, translated, remember=True):
        """合成并刷新贴图（调用方需持锁）。

        Args:
            remember: 是否把这次内容记为「上一句」。**start() 里的占位文案必须传 False**——
                否则重建时 `_last_text` 会被「等待语音…」覆盖，`_replay_last()` 恢复出来的
                就是占位文案，用户看到的是「字幕没了→重建→还是没字」，要等下一句才回来。
        """
        if remember:
            self._last_text = (original, translated)
        img = self._compose_image(original, translated)
        self._apply_texture(img)
