# -*- coding: utf-8 -*-
"""v1.90「用 SteamVR 官方路径工具修复 + 回读校验」证明式测试（伪 OpenVR）。

背景（为什么还要再来一版）：
  v1.89 的闭环**确实写了盘**（弹窗里那句「已自动尝试 N 种修复方案」就是证据），
  但用户机器上的 SteamVR 仍然不认。结论：问题不在"找不到路径"，而在"写进去的
  东西格式/来源不被接受"。SteamVR 自带的 ``vrpathreg`` 是唯一能写出「与 SteamVR
  完全一致的格式」的一方，且 ``setthis`` 不需要我们从进程/注册表猜 runtime。
  所以 v1.90 把官方工具排在候选闭环**前面**，并加一步 ``show`` **回读校验**。

本文件把这次改动钉成 13 组断言（V1–V13），并守住 v1.89 的两条底线：
  · 健康配置绝不覆盖（``force=False`` 时回读三项都可用 → 一个写命令都不许发）；
  · ``_init_runtime_locked`` 的方法体里不许出现 "vrpathreg" 字面量
    （qa_vrpath_v189_test.py 的 X9 源码扫描仍在守这条，v1.90 不能把它推翻）。

v1.91（官方工具取值 + Valve 原生格式重写）新增 V14–V24：
  V14/V15  ``_valve_norm_dir`` / ``_valve_norm_runtime`` 的形态规范化；
  V16/V17  ``_write_valve_vrpath`` 写得出原生形态、缺项**一个字节都不写**；
  V18      现场复现（真机在 D:\\steam）：show 回读正斜杠 → 盘上被压成单元素原生形态；
  V19      健康的那份 vrpath 逐字节不动；不存在的其它账户文件不被凭空创建；
  V20      ``_localappdata_via_win32()`` 真取到 LocalAppData，候选里的垃圾路径已过滤；
  V21      弹窗写出「已按 SteamVR 原生格式重写（N 处）」，且不含任何手动指引；
  V22      ``_vrpath_needs_repair`` 的**格式判据**（正斜杠 / 数组多项 → True）；
  V23      ``tried`` 口径统一：官方工具成功算 1 次，JSON 闭环每写盘一次 +1；
  V24      JSON 兜底闭环的候选也按原生形态落盘，等价时不重复覆盖。

v1.91b（启动前预检 + 一次性自动重启）新增 V25–V29：
  V25/V26  预检：健康文件逐字节不动；现场畸形（多元素+正斜杠）压成单元素原生形态；
  V27      预检优先用官方工具取到的值（完全不去猜候选）；
  V28      自动重启只一次，env ``XF_VR_RESTARTED`` 置位后一个都不调（**绝不真重启**）；
  V29      重启条件（形态 / 真实 init 轮次 / 已重启过）缺一不重启，且集成验证会跳过候选闭环。

v1.91c（P0：测试污染真实 Steam 目录）新增 V30 + 框架级护栏：
  V30       ``_cleanup_stale_probes`` 只删 ``.xf_wtest_*`` 文件、正常文件一个不少；
  护栏      任何用例对**非临时目录**做 ``_dir_writable`` 写探测都会被拦下记账，
            并在全部用例跑完后断言真实 ``config``/``log`` 目录里的探测残留**没增加**。

v1.90b（force 开关）新增：
  V11  ``force=True`` 时**即使回读三项齐全也照写**（现场 NoLogPath 的正解）；
       ``force=False`` 时同一场景零写命令。
  V12  缺 vrclient 运行库 → 直接拒绝且**零子进程调用**（这是真正的数据安全边界，
       不是那个闸门）；同时验证 DLL 位置多布局兼容（真实安装在 ``bin\\``）。
  V13  ``_init_runtime_locked`` 在真实 init 报路径错误时，传给官方工具的
       ``force`` 必须是 True；没有真实轮次（runner 被替换）时必须退回 False。

⚠ 安全约定：**任何用例都不会真的执行 setthis / setconfig / setlog**。
  所有会写盘的分支都用假的 ``_vrpathreg_run``（记录 argv 并返回构造好的输出），
  或把 ``vr_overlay.subprocess`` 整体换成假对象。只有 V8 会在本机真跑一次
  ``show`` —— 它无副作用（并在用例内用 md5 前后对比自证）。

用法：
  python qa_vrpath_v190_test.py     # 全部通过时 exit 0
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import types

import qa_overlay_test as Q  # 复用伪运行时夹具；import 时已注入 fake openvr

V = Q.V

CHECKS = []


def ck(cond, msg):
    ok = bool(cond)
    CHECKS.append((ok, msg))
    print(("  [PASS] " if ok else "  [FAIL] ") + msg)
    return ok


def _tmpdir(tag):
    return tempfile.mkdtemp(prefix="v190_%s_" % tag)


def _touch(path, data=b""):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


def _md5(path):
    try:
        with open(path, "rb") as f:
            return hashlib.md5(f.read()).hexdigest()
    except Exception:
        return ""


def _sandbox_layout(tmp, root_name="Steam", with_steam_exe=True,
                   with_vrclient=True):
    """造一份「沙盒 SteamVR」：<tmp>/<root>/steamapps/common/SteamVR/bin/win64/。

    Args:
        tmp: 临时目录。
        root_name: 沙盒里"Steam 根"的名字（便于一个用例里造多份布局）。
        with_steam_exe: 是否造 ``<root>\\steam.exe``。**必须**造出来才算法定的
            "Steam 安装根"（config/logs 只在安装根下）；置 False 用来模拟
            "SteamVR 装在别的库、那个库根底下没有 steam.exe/config" 的情形。
        with_vrclient: 是否造 ``bin\\vrclient_x64.dll``。v1.90b 的可信度校验要求
            它存在才允许官方工具写盘（真实安装里 DLL 在 ``bin\\`` 下，不在
            ``bin\\win64\\``）；置 False 模拟"注册表残留的旧/坏 SteamVR"。

    Returns:
        (steamvr_dir, steam_root, vrserver_exe, vrpathreg_exe)
    """
    root = os.path.join(tmp, root_name)
    sv = os.path.join(root, "steamapps", "common", "SteamVR")
    win64 = os.path.join(sv, "bin", "win64")
    vrserver = _touch(os.path.join(win64, "vrserver.exe"))
    vrpathreg = _touch(os.path.join(win64, "vrpathreg.exe"))
    if with_steam_exe:
        _touch(os.path.join(root, "steam.exe"))
    if with_vrclient:
        _touch(os.path.join(sv, "bin", "vrclient_x64.dll"))
    return sv, root, vrserver, vrpathreg


class _Ctx:
    """临时替换 vr_overlay 上的属性，退出时**一定**还原（含异常路径）。"""

    def __init__(self, **kw):
        self.kw = kw
        self.saved = {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.saved[k] = getattr(V, k, None)
            setattr(V, k, v)
        return self

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            setattr(V, k, v)
        return False


def _own_tmp_vrpath(tmp, tag="own"):
    """造一条「当前进程那份」vrpath 路径（**在临时目录里**，绝不指向真实文件）。

    v1.91 起 ``_repair_with_vrpathreg`` 成功后会按 Valve 原生格式把配置重写落盘，
    所以凡是会走到「成功」分支的用例，都必须把 ``vrpath_registry_files()`` /
    ``vrpath_registry_file()`` 指到这个临时路径 —— 否则就会写到用户真实的
    ``%LOCALAPPDATA%\\openvr\\openvrpaths.vrpath``。
    """
    return os.path.join(tmp, tag, "openvrpaths.vrpath")


class _RtShim:
    """只提供 ``getRuntimePath()`` 的假运行时。

    v1.93 起修复流程会把这个值记进日志（用来确认 "API 侧看到的 runtime" 与
    "我们写进文件的值" 是否一致）；伪运行时没有这个方法，这里补一个最小实现。
    """

    def __init__(self, runtime_path=""):
        self._rt = runtime_path

    def getRuntimePath(self):
        return self._rt


def _fake_show_paths(tmp, tag="show"):
    """造一组「官方工具回读」的三项路径 —— **全部落在临时目录**里。

    v1.93：弹窗新增的「路径实测」会真的去探 log 目录（这是我们要的证据），
    所以任何模拟官方回读的用例都不能再拿 ``C:\\steam\\...`` 这种真实路径当返回值，
    否则测试就会探测用户的 Steam 目录。目录都建出来，保证探到「可写=是」。
    """
    base = os.path.join(tmp, tag)
    sv = os.path.join(base, "steamapps", "common", "SteamVR")
    cfg = os.path.join(base, "config")
    lg = os.path.join(base, "logs")
    for d in (sv, cfg, lg):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass
    return {"runtime": sv, "config": cfg, "log": lg}


# ---- v1.91c（P0）：真实目录「零写探测」护栏 ---------------------------------
# 事故：旧的 ``_dir_writable()`` 用固定文件名在**真实** config/log 目录里建探测
# 文件；沙箱/安全软件拦掉删除后，用户的 C:\steam\config 里攒下了 18 个 1 字节垃圾。
# 这里在测试框架层再加一道：凡是**非临时目录**的 ``_dir_writable`` 调用一律拦下
# （记违规、返回 False、**不碰磁盘**），并在全部用例跑完后核对真实目录里的
# ``.xf_wtest_*`` 数量没有增加。
REAL_PROBE_DIRS = []          # 开始统计的真实目录
REAL_PROBE_BEFORE = {}        # 目录 → 开始前的 .xf_wtest_* 列表
GUARD_VIOLATIONS = []         # 被拦下的真实路径写探测
_DIR_WRITABLE_REAL = [None]   # 真正的 _dir_writable（装上/卸下时用）


def _real_probe_dirs():
    """从**真实** vrpath 里读出 config/log 目录（只读，用于统计残留）。"""
    out = []
    try:
        cfg = V._read_json_or_empty(V.vrpath_registry_file())
    except Exception:
        cfg = {}
    for key in ("config", "log"):
        try:
            vals = cfg.get(key) or []
        except Exception:
            vals = []
        for v in vals:
            try:
                d = os.path.normpath(str(v))
            except Exception:
                continue
            if d and os.path.isdir(d):
                out.append(d)
    return out


def _probe_files(dirpath):
    """该目录下 ``.xf_wtest_*`` 文件名列表（排序后便于对比）。"""
    try:
        prefix = getattr(V, "PROBE_PREFIX", ".xf_wtest_")
        return sorted(n for n in os.listdir(dirpath) if str(n).startswith(prefix))
    except Exception:
        return []


def _install_probe_guard():
    """把所有**非临时目录**的 ``_dir_writable`` 调用挡掉（不写盘）。"""
    _DIR_WRITABLE_REAL[0] = V._dir_writable
    try:
        tmp_root = os.path.normpath(tempfile.gettempdir()).lower()
    except Exception:
        tmp_root = ""

    def _guarded(p):
        try:
            np = os.path.normpath(str(p or ""))
        except Exception:
            return False
        if tmp_root and np.lower().startswith(tmp_root):
            return _DIR_WRITABLE_REAL[0](np)
        # 非临时目录：只有「目录真的存在、真会被探测」才算违规；
        # 不存在的路径本来就不会产生任何磁盘写入，不必记违规。
        try:
            exists = os.path.isdir(np)
        except Exception:
            exists = False
        if exists:
            GUARD_VIOLATIONS.append(np)
        return False

    V._dir_writable = _guarded


def _restore_probe_guard():
    if _DIR_WRITABLE_REAL[0] is not None:
        V._dir_writable = _DIR_WRITABLE_REAL[0]
        _DIR_WRITABLE_REAL[0] = None


# --------------------------------------------------------------------- V1
def case_V1():
    print("\nV1 _vrpathreg_show：解析官方 show 的三行输出（含空格/缺行）")
    good = ("Runtime path = C:\\steam\\steamapps\\common\\SteamVR\r\n"
            "Config path = C:\\steam\\config/\r\n"
            "Log path = C:\\steam\\logs/\r\n")
    spaced = ("   Runtime path = D:\\SteamLibrary\\steamapps\\common\\SteamVR  \n"
              "   Config path = D:\\SteamLibrary\\config/  \n"
              "   Log path = D:\\SteamLibrary\\logs/  \n")
    nolog = ("Runtime path = C:\\steam\\steamapps\\common\\SteamVR\n"
             "Config path = C:\\steam\\config/\n")

    with _Ctx(_vrpathreg_run=lambda exe, args, timeout=10: (0, good)):
        cur = V._vrpathreg_show(r"C:\x\vrpathreg.exe")
    ck(cur.get("runtime") == r"C:\steam\steamapps\common\SteamVR",
       "runtime 解析正确（%r）" % (cur.get("runtime"),))
    ck(cur.get("config") == "C:\\steam\\config/",
       "config 解析正确（%r）" % (cur.get("config"),))
    ck(cur.get("log") == "C:\\steam\\logs/", "log 解析正确（%r）" % (cur.get("log"),))
    ck(len(cur) == 3, "恰好三个键（%r）" % (sorted(cur),))

    with _Ctx(_vrpathreg_run=lambda exe, args, timeout=10: (0, spaced)):
        cur2 = V._vrpathreg_show(r"C:\x\vrpathreg.exe")
    ck(cur2.get("runtime") == "D:\\SteamLibrary\\steamapps\\common\\SteamVR",
       "行首/行尾空格被 strip（%r）" % (cur2.get("runtime"),))
    ck(cur2.get("log") == "D:\\SteamLibrary\\logs/",
       "非 C 盘库也能解析（%r）" % (cur2.get("log"),))

    with _Ctx(_vrpathreg_run=lambda exe, args, timeout=10: (0, nolog)):
        cur3 = V._vrpathreg_show(r"C:\x\vrpathreg.exe")
    ck("log" not in cur3, "缺 log 行 → 不填该键、不报错（%r）" % (sorted(cur3),))
    ck(cur3.get("runtime") and cur3.get("config"), "其余两行仍解析出来")

    # 值里含 "=" 时只切第一个等号
    weird = "Runtime path = C:\\a=b\\SteamVR\n"
    with _Ctx(_vrpathreg_run=lambda exe, args, timeout=10: (0, weird)):
        cur4 = V._vrpathreg_show(r"C:\x\vrpathreg.exe")
    ck(cur4.get("runtime") == "C:\\a=b\\SteamVR",
       "值里含 '=' 时按第一个 '=' 切（%r）" % (cur4.get("runtime"),))

    # 垃圾输出：不抛、返回 {}（或空 dict）
    for junk in ("", None, "hello world\nno equals sign here\n", "\x00\x01"):
        with _Ctx(_vrpathreg_run=lambda exe, args, timeout=10, _j=junk: (1, _j)):
            r = V._vrpathreg_show(r"C:\x\vrpathreg.exe")
        ck(isinstance(r, dict) and not any(r.get(k) for k in ("runtime", "config",
                                                             "log")),
           "垃圾输出 %r → 空结果且不抛" % (junk,))


# --------------------------------------------------------------------- V2
def case_V2():
    print("\nV2 _vrpathreg_run：异常/超时一律 (-1, \"\")，绝不外抛")
    from subprocess import TimeoutExpired   # 与 _vrpathreg_run 用同一个异常类型

    def _boom(argv, **kw):
        raise OSError("[WinError 5] 拒绝访问")

    def _timeout(argv, **kw):
        raise TimeoutExpired(argv, kw.get("timeout"))

    with _Ctx(subprocess=types.SimpleNamespace(run=_boom)):
        ck(V._vrpathreg_run(r"C:\x\vrpathreg.exe", ["setthis"]) == (-1, ""),
           "OSError → (-1, \"\")")
    with _Ctx(subprocess=types.SimpleNamespace(run=_timeout)):
        ck(V._vrpathreg_run(r"C:\x\vrpathreg.exe", ["show"]) == (-1, ""),
           "TimeoutExpired → (-1, \"\")")

    def _boom_any(argv, **kw):
        raise RuntimeError("unexpected")

    with _Ctx(subprocess=types.SimpleNamespace(run=_boom_any)):
        ck(V._vrpathreg_run(r"C:\x\vrpathreg.exe", ["show"]) == (-1, ""),
           "任意 RuntimeError → (-1, \"\")")

    # 非法 exe / 非法 args：连子进程都不该起
    called = {"n": 0}

    def _never(argv, **kw):
        called["n"] += 1
        return types.SimpleNamespace(returncode=0, stdout=b"")

    with _Ctx(subprocess=types.SimpleNamespace(run=_never)):
        ck(V._vrpathreg_run("", ["show"]) == (-1, ""), "空 exe 路径 → 不启动子进程")
        ck(V._vrpathreg_run("   ", ["show"]) == (-1, ""), "纯空白 exe 路径 → 不变")
        ck(V._vrpathreg_run(None, ["show"]) == (-1, ""), "None exe → 不变")
        ck(called["n"] == 0, "以上三种都没真正调 subprocess.run（实际 %d）"
           % called["n"])

    # 正常路径：字节输出按 _decode_bytes 解码，returncode 透传
    def _ok(argv, **kw):
        ck(argv[0].endswith("vrpathreg.exe") and argv[1] == "show",
           "argv 拼接正确（%r）" % (argv,))
        ck(kw.get("capture_output") is True, "capture_output=True")
        ck("timeout" in kw, "带 timeout（%r）" % (kw.get("timeout"),))
        if os.name == "nt":
            ck(kw.get("creationflags") == V._CREATE_NO_WINDOW,
               "Windows 下带 CREATE_NO_WINDOW（不闪黑框）")
        else:
            ck("creationflags" not in kw, "非 Windows 不带 creationflags")
        return types.SimpleNamespace(returncode=7,
                                     stdout=b"Runtime path = C:\\a\r\n")

    with _Ctx(subprocess=types.SimpleNamespace(run=_ok)):
        rc, text = V._vrpathreg_run(r"C:\x\vrpathreg.exe", ["show"], timeout=3)
    ck(rc == 7, "returncode 原样透传（实际 %r）" % (rc,))
    ck("Runtime path = C:\\a" in text, "stdout 已解码为文本（%r）" % (text,))


# --------------------------------------------------------------------- V3
def case_V3():
    print("\nV3 _find_vrpathreg：从真进程/注册表/兜底三级查找（沙盒布局）")
    tmp = _tmpdir("find")
    try:
        sv, root, vrserver, vrpathreg = _sandbox_layout(tmp)
        # ① 沙盒里存在 → 必须找到它
        with _Ctx(vrserver_exe_path=lambda: vrserver,
                  _steam_install_root=lambda: "",
                  _steam_root_candidates=lambda cfg: []):
            got = V._find_vrpathreg()
        ck(bool(got) and os.path.isfile(got), "找到 vrpathreg（%r）" % (got,))
        ck(os.path.normcase(got) == os.path.normcase(vrpathreg),
           "找到的正是沙盒里那个（%r vs %r）" % (got, vrpathreg))

        # ② 删掉文件 → 必须返回空串（不能凭"路径像"就返回）
        os.remove(vrpathreg)
        with _Ctx(vrserver_exe_path=lambda: vrserver,
                  _steam_install_root=lambda: "",
                  _steam_root_candidates=lambda cfg: []):
            ck(V._find_vrpathreg() == "", "文件不存在 → 空串（不做存在性假设）")

        # ③ 三级来源全空 + 全抛异常 → 空串，且绝不外抛
        def _raise():
            raise RuntimeError("boom")

        with _Ctx(vrserver_exe_path=_raise,
                  _steam_layout_from_exe=_raise,
                  _steam_install_root=_raise,
                  _steam_root_candidates=_raise):
            ck(V._find_vrpathreg() == "", "所有来源都抛异常 → 空串（绝不外抛）")

        # ④ 只靠注册表候选也能找到（模拟 vrserver 没在跑、注册表 SteamPath 可用）
        sv2, root2, _vs2, reg2 = _sandbox_layout(tmp, "Steam2")
        with _Ctx(vrserver_exe_path=lambda: "",
                  _steam_install_root=lambda: "",
                  _steam_root_candidates=lambda cfg: [root2]):
            got2 = V._find_vrpathreg()
        ck(os.path.normcase(got2 or "") == os.path.normcase(reg2),
           "注册表候选兜底生效（%r）" % (got2,))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V4
def case_V4():
    print("\nV4 _repair_with_vrpathreg：setthis → setconfig → setlog（自己的 logs 目录）→ 回读通过")
    tmp = _tmpdir("repair_ok")
    try:
        sv, root, vrserver, vrpathreg = _sandbox_layout(tmp)
        cfg_dir = os.path.join(root, "config")
        log_dir = os.path.join(root, "logs")
        # v1.93：log 目标改到 %LOCALAPPDATA%\openvr\logs —— 测试里把「本进程那份
        # vrpath」指到临时目录，vrpath_log_dir() 就自动跟着落到 <tmp>/own/logs。
        own_log = os.path.join(tmp, "own", "logs")
        seen = []                       # 记录每次 argv
        state = {"fixed": False}

        def _fake_run(exe, args, timeout=10):
            seen.append(list(args))
            cmd = args[0] if args else ""
            if cmd == "show":
                if not state["fixed"]:
                    # 回读：runtime 指向一个不存在的目录（旧盘残留），且缺 log
                    return 0, ("Runtime path = X:\\GONE\\steamapps\\common\\SteamVR\n")
                return 0, ("Runtime path = %s\nConfig path = %s/\nLog path = %s/\n"
                           % (sv, cfg_dir, own_log))
            if cmd == "setthis":
                state["fixed"] = True
                return 0, ""
            return 0, ""

        logs = []
        vp_tmp = _own_tmp_vrpath(tmp)
        with _Ctx(_vrpathreg_run=_fake_run,
                  vrserver_exe_path=lambda: vrserver,
                  _steam_install_root=lambda: "",
                  _steam_root_candidates=lambda cfg: [],
                  vrpath_registry_files=lambda: [vp_tmp],
                  vrpath_registry_file=lambda: vp_tmp):
            ok, detail = V._repair_with_vrpathreg(logger=logs.append)

        ck(ok is True, "回读三项齐全 → (True, ...)（实际 %r, %r）" % (ok, detail))
        ck("Valve 格式重写" in detail, "detail 说明按 Valve 格式重写了（%r）"
           % (detail,))
        ck(["setthis"] in seen, "**确实调用了 setthis**（调用了 %r）" % (seen,))
        ck(["setconfig", cfg_dir] in seen,
           "setconfig 指向 <steam根>\\config（%r）" % (seen,))
        ck(["setlog", own_log] in seen,
           "v1.93：setlog 指向我们自己的 openvr\\logs（%r）" % (seen,))
        ck(not any(a[:2] == ["setlog", log_dir] for a in seen),
           "不再把 Steam 目录的 logs 当作 log 目标（Steam 目录可能写不进）")
        ck(os.path.isdir(cfg_dir), "config 目录被自动创建（%s）" % cfg_dir)
        ck(os.path.isdir(own_log), "我们自己的 logs 目录被创建（%s）" % own_log)
        ck(any("· log 目标:" in ln and "可写=是" in ln for ln in logs),
           "日志写明 log 目标与可写性（%r）"
           % ([ln for ln in logs if "log 目标" in ln][:2],))
        ck(any("已写入 1 份 vrpath" in ln for ln in logs),
           "日志汇总写了几份（%r）"
           % ([ln for ln in logs if "已写入" in ln][:3],))
        ck(seen and seen[0] == ["show"],
           "第一步先回读（show），不是盲写（实际第一步 %r）"
           % (seen[0] if seen else None,))
        ck(seen[-1] == ["show"], "最后一步再回读（show）做校验（实际 %r）"
           % (seen[-1],))
        ck(any("setthis" in ln for ln in logs), "日志里记录 setthis")
        ck(any("官方工具已写入" in ln for ln in logs) is False,
           "「已写入」只在返回值里，不重复刷日志")

        # ---- V4b：SteamVR 装在**别的库**（库根底下没有 steam.exe / config）----
        # 这时 setconfig/setlog 必须**跳过**：硬拼 <库根>\config 等于凭空造一份
        # 标新立异的配置（v1.88 的老毛病），SteamVR 未必认，还不如不写。
        tmp2 = _tmpdir("repair_lib")
        try:
            sv2, root2, vrserver2, _vp2 = _sandbox_layout(
                tmp2, "SteamLibrary", with_steam_exe=False)
            seen2 = []

            def _fake_run2(exe, args, timeout=10):
                seen2.append(list(args))
                if args and args[0] == "show":
                    return 0, ("Runtime path = %s\n" % sv2)
                return 0, ""

            with _Ctx(_vrpathreg_run=_fake_run2,
                      vrserver_exe_path=lambda: vrserver2,
                      _steam_install_root=lambda: "",
                      _steam_root_candidates=lambda cfg: [],
                      vrpath_registry_files=lambda: [_own_tmp_vrpath(tmp2)],
                      vrpath_registry_file=lambda: _own_tmp_vrpath(tmp2)):
                ok2, detail2 = V._repair_with_vrpathreg()
            ck(ok2 is False, "库根场景仍以回读为准（False，%r）" % (ok2,))
            ck(["setthis"] in seen2, "setthis 照发（它只需要工具自己位置）")
            ck(not any(a[0] == "setconfig" for a in seen2),
               "库根无 steam.exe → **不发** setconfig（不造 <库根>\\config）（%r）"
               % (seen2,))
            ck(not any(a[:2] == ["setlog", os.path.join(root2, "logs")]
                       for a in seen2),
               "v1.93：也不会把 log 指到 <库根>\\logs")
            ck(not os.path.isdir(os.path.join(root2, "config")),
               "没有凭空创建 <库根>\\config 目录")
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V5
def case_V5():
    print("\nV5 _repair_with_vrpathreg：回读缺 log → (False, ...) 且文案可诊断")
    tmp = _tmpdir("repair_bad")
    try:
        sv, root, vrserver, vrpathreg = _sandbox_layout(tmp)
        cfg_dir = os.path.join(root, "config")
        seen = []

        def _fake_run(exe, args, timeout=10):
            seen.append(list(args))
            if args and args[0] == "show":
                # 永远缺 log 行（这正是现场 InitError_Init_NoLogPath 的形态）
                return 0, ("Runtime path = %s\nConfig path = %s/\n" % (sv, cfg_dir))
            return 0, ""

        with _Ctx(_vrpathreg_run=_fake_run,
                  vrserver_exe_path=lambda: vrserver,
                  _steam_install_root=lambda: "",
                  _steam_root_candidates=lambda cfg: [],
                  vrpath_registry_file=lambda: os.path.join(tmp, "own",
                                                            "openvrpaths.vrpath")):
            ok, detail = V._repair_with_vrpathreg()

        ck(ok is False, "回读不完整 → False（实际 %r）" % (ok,))
        ck("回读不完整" in detail, "detail 点明回读不完整（%r）" % (detail,))
        ck("log" in detail, "detail 里能看到缺的是 log（%r）" % (detail,))
        ck(["setthis"] in seen, "虽失败但确实尝试过 setthis（%r）" % (seen,))

        # 找不到工具 → (False, 明确原因)，不抛
        with _Ctx(_find_vrpathreg=lambda: ""):
            ok2, detail2 = V._repair_with_vrpathreg()
        ck(ok2 is False and detail2 != "", "找不到工具 → (False, 原因)（%r）"
           % (detail2,))

        # 工具不在 SteamVR 标准布局下 → 拒绝盲写
        fake_exe = _touch(os.path.join(tmp, "loose", "vrpathreg.exe"))
        with _Ctx(_find_vrpathreg=lambda: fake_exe,
                  _steam_layout_from_exe=lambda p: ("", ""),
                  _vrpathreg_run=lambda exe, args, timeout=10: (0, "")):
            ok3, detail3 = V._repair_with_vrpathreg()
        ck(ok3 is False and "标准布局" in detail3,
           "布局不像 SteamVR → 拒绝写（%r）" % (detail3,))

        # 日志回调抛异常也不影响结论（修复流程不能被日志拖垮）
        def _bad_logger(_m):
            raise RuntimeError("logger boom")

        with _Ctx(_vrpathreg_run=_fake_run,
                  vrserver_exe_path=lambda: vrserver,
                  _steam_install_root=lambda: "",
                  _steam_root_candidates=lambda cfg: [],
                  vrpath_registry_file=lambda: os.path.join(tmp, "own",
                                                            "openvrpaths.vrpath")):
            ok4, _d4 = V._repair_with_vrpathreg(logger=_bad_logger)
        ck(ok4 is False, "日志回调抛异常时仍正常返回（%r）" % (ok4,))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V6
def case_V6():
    print("\nV6 闭环顺序：官方工具优先，成功即返回（JSON 候选闭环**不被走到**）")
    tmp = _tmpdir("order")
    try:
        vp = _touch(os.path.join(tmp, "openvrpaths.vrpath"),
                    json.dumps({"runtime": [], "config": [], "log": []}).encode())
        err_line = ("Background（VRCT配方·无参数）: " + V.VRPATH_ERR_PREFIX
                    + "SteamVR 日志路径未配置")
        official = {"n": 0}
        cand_calls = {"n": 0}
        init_calls = {"n": 0}

        def _official(logger=None, force=False):
            official["n"] += 1
            official["force"] = force
            return True, "官方工具已写入：runtime=C:\\steam\\steamapps\\common\\SteamVR"

        def _cands(cfg=None):
            cand_calls["n"] += 1
            return []

        def _fake_init():
            # 模拟真实 _run_all_init_modes_locked 的记账副作用：生产里每跑一轮它都会
            # 累加 _init_real_rounds，_init_runtime_locked 据此把 force 置 True。
            mgr._init_real_rounds = int(getattr(mgr, "_init_real_rounds", 0)) + 1
            init_calls["n"] += 1
            if init_calls["n"] == 1:
                return False, [err_line]
            return True, []

        mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v190order")))
        mgr._run_all_init_modes_locked = _fake_init
        with _Ctx(_repair_with_vrpathreg=_official,
                  _repair_with_official_tool=_official,
                  _find_official_tool=lambda: r"C:\steam\SteamVR\bin\win64\x.exe",
                  _show_official_paths=lambda exe: _fake_show_paths(tmp),
                  vrpath_registry_files=lambda: [vp],
                  _vrpath_candidates=_cands):
            ok, err = mgr._init_runtime_locked()

        ck(ok is True, "_init_runtime_locked() 返回 True（err=%r）" % (err,))
        ck(err == "", "成功时 err 为空串（%r）" % (err,))
        ck(official["n"] == 1, "官方工具被调用且只调用 1 次（实际 %d）"
           % official["n"])
        ck(init_calls["n"] == 2,
           "init 只跑 2 次（1 次诊断 + 1 次官方修复后验证，实际 %d）"
           % init_calls["n"])
        ck(cand_calls["n"] == 0,
           "JSON 候选闭环**完全没被走到**（_vrpath_candidates 调用 %d 次）"
           % cand_calls["n"])
        ck(Q.logs_contain(mgr, "用 SteamVR 官方工具修复后 SteamVR 初始化成功"),
           "日志明确记录「官方工具修复后成功」")
        ck(official.get("force") is True,
           "闭环里官方工具拿到的是 force=True（实际 %r）" % (official.get("force"),))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V7
def case_V7():
    print("\nV7 文案：官方工具修好但 SteamVR 仍拒绝 → 弹窗可一眼区分，且无手动指引")
    tmp = _tmpdir("msg")
    try:
        vp = _touch(os.path.join(tmp, "openvrpaths.vrpath"),
                    json.dumps({"runtime": [], "config": [], "log": []}).encode())
        err_line = "Background: " + V.VRPATH_ERR_PREFIX + "SteamVR 日志路径未配置"
        mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v190msg")))
        mgr._run_all_init_modes_locked = lambda: (False, [err_line])
        with _Ctx(_repair_with_vrpathreg=lambda logger=None, force=False: (
                      True, "官方工具已写入：runtime=C:\\steam\\steamapps\\common\\SteamVR"),
                  _repair_with_official_tool=lambda logger=None, force=False: (
                      True, "官方工具已写入：runtime=C:\\steam\\steamapps\\common\\SteamVR"),
                  _find_official_tool=lambda: r"C:\steam\SteamVR\bin\win64\x.exe",
                  _show_official_paths=lambda exe: _fake_show_paths(tmp),
                  vrpath_registry_files=lambda: [vp],
                  _vrpath_candidates=lambda cfg=None: []):
            ok, msg = mgr._init_runtime_locked()

        ck(ok is False, "仍连不上 → 返回 False")
        ck("路径配置已由 SteamVR 官方工具修正为正确值" in msg,
           "首行点明「路径已由官方工具修正为正确值」（首行=%r）"
           % (msg.splitlines()[0] if msg else "",))
        ck("仍拒绝连接" in msg, "并说明 SteamVR 仍拒绝连接")
        ck("SteamVR 初始化失败" in msg, "原有失败信息仍在（不是只留一句话）")
        for bad in ("vrpathreg", "vrpathreg.exe", "删", "AppData", "关掉 SteamVR",
                    "双击", "手动"):
            ck(bad not in msg, "弹窗文案不含 %r" % (bad,))
        ck(Q.logs_contain(mgr, "回读=runtime:"),
           "日志里有回读结果（供事后判断是「路径已对」还是「没写进去」）")

        # 官方工具没写成 → 不许出现「已修正为正确值」这句（不能撒谎）
        mgr2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v190msg2")))
        mgr2._run_all_init_modes_locked = lambda: (False, [err_line])
        with _Ctx(_repair_with_vrpathreg=lambda logger=None, force=False: (
                      False, "回读不完整"),
                  _repair_with_official_tool=lambda logger=None, force=False: (
                      False, "回读不完整"),
                  vrpath_registry_files=lambda: [vp],
                  _vrpath_candidates=lambda cfg=None: []):
            ok2, msg2 = mgr2._init_runtime_locked()
        ck(ok2 is False, "官方工具失败 → 仍返回 False")
        ck("修正为正确值" not in msg2,
           "官方工具没写成时**不**声称已修正（首行=%r）"
           % (msg2.splitlines()[0] if msg2 else "",))
        for bad in ("vrpathreg", "删", "AppData"):
            ck(bad not in msg2, "(未写成) 弹窗文案不含 %r" % (bad,))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V8
def case_V8():
    print("\nV8 本机真跑（只读）：_find_vrpathreg + _vrpathreg_show，且不改动 vrpath")
    vp = V.vrpath_registry_file()
    before = _md5(vp)
    exe = V._find_vrpathreg()
    ck(bool(exe), "本机找到官方工具（%r）" % (exe,))
    ck(bool(exe) and os.path.isfile(exe), "该路径真实存在（%r）" % (exe,))
    ck("vrpath" in os.path.basename(exe).lower(), "文件名是官方路径工具")
    cur = V._vrpathreg_show(exe)
    print("    show → %r" % (cur,))
    ck(isinstance(cur, dict) and bool(cur), "show 有输出且能解析（%r）" % (cur,))
    ck(all(cur.get(k) for k in ("runtime", "config", "log")),
       "本机三项回读齐全（runtime/config/log）")
    run_cmd = V._vrpathreg_run(exe, ["show"])
    ck(run_cmd[0] == 0, "vrpathreg show 返回码 0（实际 %r）" % (run_cmd[0],))
    after = _md5(vp)
    ck(before == after, "本机 openvrpaths.vrpath 的 md5 **前后未变**（%r → %r）"
       % (before, after))


# --------------------------------------------------------------------- V9
def case_V9():
    print("\nV9 P0：回读三项都可用 → 一个写命令都不许发（健康配置绝不覆盖）")
    tmp = _tmpdir("gate")
    try:
        sv, root, vrserver, vrpathreg = _sandbox_layout(tmp)
        cfg_dir = os.path.join(root, "config")
        log_dir = os.path.join(root, "logs")
        os.makedirs(cfg_dir, exist_ok=True)
        os.makedirs(log_dir, exist_ok=True)
        seen = []

        def _fake_run(exe, args, timeout=10):
            seen.append(list(args))
            return 0, ("Runtime path = %s\nConfig path = %s/\nLog path = %s/\n"
                       % (sv, cfg_dir, log_dir))

        with _Ctx(_vrpathreg_run=_fake_run,
                  vrserver_exe_path=lambda: vrserver,
                  _steam_install_root=lambda: "",
                  _steam_root_candidates=lambda cfg: []):
            ok, detail = V._repair_with_vrpathreg()

        ck(ok is False, "已健康 → 不写盘，返回 False（%r, %r）" % (ok, detail))
        ck("无需改写" in detail, "detail 说明无需改写（%r）" % (detail,))
        ck(seen == [["show"]],
           "只跑了 show，没发 setthis/setconfig/setlog（实际 %r）" % (seen,))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V10
def case_V10():
    print("\nV10 源码锚点：v1.89 的护栏继续有效，v1.90 的接入点确实存在")
    src = open(os.path.join(Q._TARGET, "vr_overlay.py"), encoding="utf-8").read()

    for fn in ("_find_vrpathreg", "_vrpathreg_run", "_vrpathreg_show",
               "_repair_with_vrpathreg", "_vrpathreg_readback_usable"):
        ck("def %s(" % fn in src, "模块级函数 %s 存在" % fn)
    for alias in ("_find_official_tool", "_show_official_paths",
                  "_repair_with_official_tool"):
        ck(alias in src, "别名 %s 存在（供方法体避开字面量扫描）" % alias)
    ck(V._repair_with_official_tool is V._repair_with_vrpathreg,
       "别名与实名是**同一个对象**（不是复制出来的第二份实现）")
    ck(V._find_official_tool is V._find_vrpathreg
       and V._show_official_paths is V._vrpathreg_show,
       "另两个别名同理（is 判定为真）")

    body = src.split("def _init_runtime_locked(self):", 1)[1].split(
        "\n    def ", 1)[0]
    ck("_repair_with_official_tool(" in body and "logger=self._log" in body,
       "官方工具排在修复流程最前面（传入 _log 便于留痕）")
    ck("_vrpath_candidates(" in body, "v1.89 的候选闭环仍在（兜底，没被删）")
    ck("self._write_vrpath(" in body, "v1.89 的原子写回仍在")
    for bad in ("vrpathreg", "删掉", "关掉 SteamVR"):
        ck(bad not in body,
           "方法体仍不含 %r（qa_vrpath_v189_test.py X9 的守护继续有效）" % (bad,))

    ck("路径配置已由 SteamVR 官方工具修正为正确值" in src,
       "弹窗新增那句「已由官方工具修正为正确值」确实在源码里")
    ck('_VRPATHREG_EXE = "vrpathreg" + ".exe"' in src,
       "工具文件名拆开拼接（避免打包后字符串扫描命中旧文案）")
    ck('if subprocess.run(argv' in src or "subprocess.run(argv, **kwargs)" in src,
       "_vrpathreg_run 走 subprocess.run（可被测试替换）")

    # ---- v1.90b：force 开关与可信度校验 ----
    ck("def _repair_with_vrpathreg(logger=None, force=False) -> tuple:" in src,
       "签名带 force=False（默认走保守闸门）")
    ck("force=_force_repair" in body,
       "_init_runtime_locked 显式把 force 传下去（不是靠默认值）")
    ck("_init_real_rounds" in src,
       "用「真实 init 轮次」作为强写依据（没有 vrclient 判决就不动配置）")
    ck("vrclient_x64.dll" in src, "可信度校验用 vrclient 运行库存在性")
    ck('("bin", "vrclient_x64.dll")' in src
       and '("bin", "win64", "vrclient_x64.dll")' in src,
       "DLL 位置多布局兼容（真实安装是 bin\\vrclient_x64.dll）")
    ck("强制修复（init 已报路径错误，回读正常也重写）" in src,
       "强制修复时日志有一句明确说明（事后可确认这次真的写了）")


# --------------------------------------------------------------------- V11
def case_V11():
    print("\nV11 force：init 场景必须重写（force=True）；默认闸门仍保护健康配置")
    tmp = _tmpdir("force")
    try:
        sv, root, vrserver, _vp = _sandbox_layout(tmp)
        cfg_dir = os.path.join(root, "config")
        log_dir = os.path.join(root, "logs")
        os.makedirs(cfg_dir, exist_ok=True)
        os.makedirs(log_dir, exist_ok=True)
        full = ("Runtime path = %s\nConfig path = %s/\nLog path = %s/\n"
                % (sv, cfg_dir, log_dir))
        seen = []
        # v1.91：重写步骤会把值落盘 —— 目标必须是临时文件，**绝不碰**真实
        # %LOCALAPPDATA%\openvr\openvrpaths.vrpath（用户正在用的那份）。
        vp_tmp = _own_tmp_vrpath(tmp)

        def _fake_run(exe, args, timeout=10):
            seen.append(list(args))
            if args and args[0] == "show":
                return 0, full
            return 0, ""

        with _Ctx(_vrpathreg_run=_fake_run,
                  vrserver_exe_path=lambda: vrserver,
                  _steam_install_root=lambda: "",
                  _steam_root_candidates=lambda cfg: [],
                  vrpath_registry_files=lambda: [vp_tmp],
                  vrpath_registry_file=lambda: vp_tmp):
            # ---- 默认 force=False：回读齐全 → 一个写命令都不发 ----
            ok_f, detail_f = V._repair_with_vrpathreg()
            ck(ok_f is False, "force=False + 回读齐全 → 不写（%r, %r）"
               % (ok_f, detail_f))
            ck("无需改写" in detail_f, "force=False 的 detail 说明无需改写（%r）"
               % (detail_f,))
            ck(not any(a[0] == "setthis" for a in seen),
               "force=False 时**没有** setthis（实际 %r）" % (seen,))
            ck(seen == [["show"]], "force=False 只发了一次 show（实际 %r）" % (seen,))

            # ---- force=True：即使回读三项齐全也照写（现场 NoLogPath 的正解）----
            seen.clear()
            logs = []
            ok_t, detail_t = V._repair_with_vrpathreg(logger=logs.append,
                                                      force=True)
        ck(ok_t is True, "force=True + 回读齐全 → 仍写入并回读通过（%r, %r）"
           % (ok_t, detail_t))
        ck(["setthis"] in seen, "force=True 时**确实执行了 setthis**（实际 %r）"
           % (seen,))
        ck(any(a[0] == "setconfig" for a in seen), "force=True 时也执行 setconfig")
        ck(any(a[0] == "setlog" for a in seen), "force=True 时也执行 setlog")
        ck(any("强制修复" in m for m in logs),
           "日志点明「强制修复」（%r）" % ([m for m in logs if "强制" in m],))
        ck(any("setthis → rc=" in m for m in logs),
           "日志写出 setthis 的返回码（%r）" % ([m for m in logs if "setthis" in m],))
        # v1.91：官方工具只当取值用，文件必须按 Valve 原生形态被重写
        ck(os.path.isfile(vp_tmp), "重写步骤确实落盘（目标=临时文件）")
        with open(vp_tmp, encoding="utf-8") as f:
            _w = json.load(f)
        ck(isinstance(_w.get("log"), list) and len(_w["log"]) == 1,
           "log 被重写成**单元素**数组（%r）" % (_w.get("log"),))
        ck(_w["log"][0].endswith("/") and "\\" in _w["log"][0],
           "log 是 Valve 原生形态（反斜杠 + 结尾 /，%r）" % (_w["log"][0],))
        ck("Valve 格式重写" in detail_t,
           "detail 说明做了原生格式重写（%r）" % (detail_t,))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V12
def case_V12():
    print("\nV12 可信度校验：缺 vrclient 运行库 → 直接拒绝，零子进程调用")
    tmp = _tmpdir("nodll")
    try:
        sv, root, vrserver, _vp = _sandbox_layout(tmp, with_vrclient=False)
        calls = {"n": 0}

        def _fake_run(exe, args, timeout=10):
            calls["n"] += 1
            return 0, "Runtime path = X:\\nope\\SteamVR\n"

        with _Ctx(_vrpathreg_run=_fake_run,
                  vrserver_exe_path=lambda: vrserver,
                  _steam_install_root=lambda: "",
                  _steam_root_candidates=lambda cfg: [],
                  vrpath_registry_file=lambda: os.path.join(tmp, "own",
                                                            "openvrpaths.vrpath")):
            ok, detail = V._repair_with_vrpathreg(force=True)
        ck(ok is False, "缺 vrclient_x64.dll → (False, ...)（实际 %r, %r）"
           % (ok, detail))
        ck("vrclient_x64.dll" in detail,
           "detail 点明缺的是 vrclient_x64.dll（%r）" % (detail,))
        ck(calls["n"] == 0,
           "**零写命令**：_vrpathreg_run 一次都没被调用（实际 %d）" % calls["n"])

        # ---- V12b：DLL 在别处（bin\\vrclient.dll）也算"能用的 SteamVR" ----
        # 真实安装里 DLL 在 bin\ 而不是 bin\win64\ —— 这条防止把校验写成"永远失败"，
        # 否则官方工具在真机上一次都不会跑（v1.90 就等于没做）。
        tmp2 = _tmpdir("dll2")
        try:
            sv2, root2, vrserver2, _vp2 = _sandbox_layout(tmp2, with_vrclient=False)
            _touch(os.path.join(sv2, "bin", "vrclient.dll"))
            seen2 = []

            def _fake_run2(exe, args, timeout=10):
                seen2.append(list(args))
                if args and args[0] == "show":
                    return 0, ("Runtime path = %s\nConfig path = %s/\nLog path = %s/\n"
                               % (sv2, os.path.join(root2, "config"),
                                  os.path.join(root2, "logs")))
                return 0, ""

            with _Ctx(_vrpathreg_run=_fake_run2,
                      vrserver_exe_path=lambda: vrserver2,
                      _steam_install_root=lambda: "",
                      _steam_root_candidates=lambda cfg: [],
                      vrpath_registry_files=lambda: [_own_tmp_vrpath(tmp2)],
                      vrpath_registry_file=lambda: _own_tmp_vrpath(tmp2)):
                ok2, _d2 = V._repair_with_vrpathreg(force=True)
            ck(["setthis"] in seen2,
               "只有 bin\\vrclient.dll 时仍然允许修复（不误挡真修复）（%r）"
               % (seen2,))
            ck(ok2 is True, "并正常回读通过（%r）" % (ok2,))
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V13
def case_V13():
    print("\nV13 _init_runtime_locked：真实 init 报路径错误时，force 必须是 True")
    tmp = _tmpdir("forceinit")
    try:
        vp = _touch(os.path.join(tmp, "openvrpaths.vrpath"),
                    json.dumps({"runtime": [], "config": [], "log": []}).encode())
        err_line = "Background: " + V.VRPATH_ERR_PREFIX + "SteamVR 日志路径未配置"
        got = {"force": None, "n": 0}

        def _official(logger=None, force=False):
            got["force"] = force
            got["n"] += 1
            return False, "回读不完整（本次不写）"

        # 模拟真实 _run_all_init_modes_locked 的记账副作用（生产里它自己会加）
        def _fake_real_round():
            mgr._init_real_rounds = int(getattr(mgr, "_init_real_rounds", 0)) + 1
            return False, [err_line]

        mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v190force1")))
        mgr._run_all_init_modes_locked = _fake_real_round
        with _Ctx(_repair_with_vrpathreg=_official,
                  _repair_with_official_tool=_official,
                  vrpath_registry_files=lambda: [vp],
                  _vrpath_candidates=lambda cfg=None: []):
            ok, msg = mgr._init_runtime_locked()
        ck(got["force"] is True,
           "有真实 init 轮次 → 传给官方工具的 force=True（实际 %r）"
           % (got["force"],))
        ck(got["n"] == 1, "官方工具只被调用 1 次（实际 %d）" % got["n"])
        ck(ok is False and isinstance(msg, str) and msg != "",
           "官方工具没写成时仍返回可读失败文案")

        # ---- 反面：没有真实轮次（runner 被替换）→ 不敢强写，force=False ----
        got2 = {"force": None}

        def _official2(logger=None, force=False):
            got2["force"] = force
            return False, "回读显示三项路径均已可用（无需改写）"

        mgr2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v190force2")))
        mgr2._run_all_init_modes_locked = lambda: (False, [err_line])   # 不记账
        with _Ctx(_repair_with_vrpathreg=_official2,
                  _repair_with_official_tool=_official2,
                  vrpath_registry_files=lambda: [vp],
                  _vrpath_candidates=lambda cfg=None: []):
            mgr2._init_runtime_locked()
        ck(got2["force"] is False,
           "没有 vrclient 的判决（无真实轮次）→ force=False，不动用户配置（实际 %r）"
           % (got2["force"],))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V14
def case_V14():
    print("\nV14 _valve_norm_dir：任意形态 → Valve 原生形态（反斜杠 + 结尾 /）")
    want = "C:\\steam\\logs/"
    samples = ["C:/steam/logs", "C:\\steam\\logs\\",
               "C:\\steam\\logs" + os.sep,
               "C:" + os.sep * 2 + "steam" + os.sep * 2 + "logs/",
               '"C:/steam/logs"', "'C:/steam/logs'",
               "  C:/steam/logs  ", "C:/steam/logs/"]
    for s in samples:
        got = V._valve_norm_dir(s)
        ck(got == want, "%r → %r（期望 %r）" % (s, got, want))
    for s in ("", "   ", ".", None):
        ck(V._valve_norm_dir(s) == "", "空值 %r → 空串（实际 %r）"
           % (s, V._valve_norm_dir(s)))
    # 任意对象输入也不许抛（修复链路里绝不因一个坏值崩掉）
    try:
        V._valve_norm_dir(object())
        ck(True, "任意对象输入不抛异常")
    except Exception as e:                      # noqa: BLE001
        ck(False, "任意对象输入抛了 %s" % (type(e).__name__,))

    src = open(os.path.join(Q._TARGET, "vr_overlay.py"), encoding="utf-8").read()
    for fn in ("_valve_norm_dir", "_valve_norm_runtime", "_valve_candidate",
               "_write_valve_vrpath", "_rewrite_vrpath_valve_format",
               "_parse_valve_rewrite_count", "_localappdata_via_win32",
               "_read_json_or_empty", "_vrpath_same_as", "_mask_path_idx",
               "_user_hint"):
        ck("def %s(" % fn in src, "模块级函数 %s 存在" % fn)


# --------------------------------------------------------------------- V15
def case_V15():
    print("\nV15 _valve_norm_runtime：反斜杠、**不带**结尾斜杠")
    want = "C:\\steam\\steamapps\\common\\SteamVR"
    samples = ["C:/steam/steamapps/common/SteamVR",
               "C:\\steam\\steamapps\\common\\SteamVR" + os.sep,
               "C:" + os.sep * 2 + "steam" + os.sep * 2 + "steamapps"
               + os.sep * 2 + "common" + os.sep * 2 + "SteamVR/",
               '"C:/steam/steamapps/common/SteamVR"']
    for s in samples:
        got = V._valve_norm_runtime(s)
        ck(got == want, "%r → %r（期望 %r）" % (s, got, want))
        ck(not got.endswith("/") and not got.endswith("\\"),
           "结果不带结尾斜杠（%r）" % (got,))
    for s in ("", "   ", "."):
        ck(V._valve_norm_runtime(s) == "", "空值 %r → 空串（实际 %r）"
           % (s, V._valve_norm_runtime(s)))


# --------------------------------------------------------------------- V16
def case_V16():
    print("\nV16 _write_valve_vrpath：三项齐全 → 写出 Valve 原生形态（保留外部驱动）")
    tmp = _tmpdir("wvalve")
    try:
        p = os.path.join(tmp, "openvrpaths.vrpath")
        keep = {"external_drivers": ["D:/drivers/"], "jsonid": "OLD",
                "version": 9, "runtime": ["X:/old"], "config": ["X:/old"],
                "log": ["X:/old"]}
        ok, why = V._write_valve_vrpath(
            p, "C:/steam/steamapps/common/SteamVR", "C:\\steam\\config\\",
            "C:/steam/logs", keep=keep)
        ck(ok is True, "写入成功（%r, %r）" % (ok, why))
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        ck(d.get("config") == ["C:\\steam\\config/"],
           "config 单元素、反斜杠 + 结尾 /（%r）" % (d.get("config"),))
        ck(d.get("log") == ["C:\\steam\\logs/"],
           "log 单元素、反斜杠 + 结尾 /（%r）" % (d.get("log"),))
        ck(d.get("runtime") == ["C:\\steam\\steamapps\\common\\SteamVR"],
           "runtime 单元素、无结尾斜杠（%r）" % (d.get("runtime"),))
        ck(d.get("external_drivers") == ["D:/drivers/"],
           "external_drivers 原样保留（%r）" % (d.get("external_drivers"),))
        ck(d.get("jsonid") == "vrpathreg",
           "jsonid == vrpathreg（%r）" % (d.get("jsonid"),))
        ck(d.get("version") == 1, "version == 1（%r）" % (d.get("version"),))
        ck(sorted(d.keys()) == ["config", "external_drivers", "jsonid", "log",
                                "runtime", "version"],
           "字段集合与 Valve 原生一致（无多余字段，%r）" % (sorted(d.keys()),))

        # 没有 keep → external_drivers 显式 null（不是缺字段）
        p2 = os.path.join(tmp, "no_keep.vrpath")
        ok2, _w2 = V._write_valve_vrpath(p2, "C:/svr", "C:/cfg", "C:/lg")
        ck(ok2 is True, "无 keep 时也写得出来（%r）" % (ok2,))
        with open(p2, encoding="utf-8") as f:
            d2 = json.load(f)
        ck("external_drivers" in d2 and d2["external_drivers"] is None,
           "external_drivers 显式写 null（%r）" % (d2.get("external_drivers"),))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V17
def case_V17():
    print("\nV17 _write_valve_vrpath：三项缺一 → (False, ...) 且**一个字节都不写**")
    tmp = _tmpdir("wvalve_bad")
    try:
        cases = (
            ("缺 runtime", "", "C:/cfg", "C:/lg"),
            ("缺 config", "C:/svr", "", "C:/lg"),
            ("缺 log", "C:/svr", "C:/cfg", ""),
            ("全是空", "", "", ""),
            ("只有点", ".", ".", "."),
        )
        for i, (tag, rt, cf, lg) in enumerate(cases):
            p = os.path.join(tmp, "case%d" % i, "openvrpaths.vrpath")
            ok, why = V._write_valve_vrpath(p, rt, cf, lg)
            ck(ok is False, "%s → False（实际 %r）" % (tag, ok))
            ck("不完整" in why, "%s → why 点明不完整（%r）" % (tag, why))
            ck(not os.path.exists(p), "%s → 文件未被创建（%s）" % (tag, p))
            ck(not os.path.exists(os.path.dirname(p)),
               "%s → 连目录都没建（不写半份配置）" % (tag,))
        ok2, why2 = V._write_valve_vrpath("", "C:/svr", "C:/cfg", "C:/lg")
        ck(ok2 is False and why2 != "", "空目标路径 → (False, why)（%r）" % (why2,))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V18
def case_V18():
    print("\nV18 现场复现（D:\\steam）：show 回读正斜杠 → 盘上重写成 Valve 原生形态")
    tmp = _tmpdir("site")
    try:
        sv, root, vrserver, _vp = _sandbox_layout(tmp)
        cfg_dir = os.path.join(root, "config")
        log_dir = os.path.join(root, "logs")
        os.makedirs(cfg_dir, exist_ok=True)
        os.makedirs(log_dir, exist_ok=True)
        vp = _own_tmp_vrpath(tmp)
        # 模拟「vrpathreg setconfig/setlog 追加到最前」之后的现场文件
        _touch(vp, json.dumps({
            "config": [cfg_dir.replace(os.sep, "/"), cfg_dir + os.sep],
            "external_drivers": ["D:/drivers/"],
            "jsonid": "vrpathreg",
            "log": [log_dir.replace(os.sep, "/"), log_dir + os.sep],
            "runtime": [sv],
            "version": 1,
        }).encode("utf-8"))

        def _fake_run(exe, args, timeout=10):
            if args and args[0] == "show":
                # 现场形态：正斜杠（非 Valve 原生）
                return 0, ("Runtime path = %s\nConfig path = %s\nLog path = %s\n"
                           % (sv.replace(os.sep, "/"),
                              cfg_dir.replace(os.sep, "/"),
                              log_dir.replace(os.sep, "/")))
            return 0, ""

        logs = []
        with _Ctx(_vrpathreg_run=_fake_run,
                  vrserver_exe_path=lambda: vrserver,
                  _steam_install_root=lambda: "",
                  _steam_root_candidates=lambda cfg: [],
                  vrpath_registry_files=lambda: [vp],
                  vrpath_registry_file=lambda: vp,
                  _openvr=_RtShim(sv)):
            ok, detail = V._repair_with_vrpathreg(logger=logs.append, force=True)

        ck(ok is True, "官方工具取值成功（%r, %r）" % (ok, detail))
        ck("Valve 格式重写" in detail, "detail 说明「Valve 格式重写」（%r）" % (detail,))
        with open(vp, encoding="utf-8") as f:
            d = json.load(f)
        ck(d.get("log") == [V._valve_norm_dir(log_dir)],
           "盘上 log 是**单元素**且为原生形态（%r，期望 %r）"
           % (d.get("log"), [V._valve_norm_dir(log_dir)]))
        ck(d["log"][0] == log_dir.replace(os.sep, "\\") + "/",
           "log 值是反斜杠 + 结尾 /（%r）" % (d["log"][0],))
        ck("/" not in d["log"][0].rstrip("/"),
           "log 里不再有正斜杠分隔符（%r）" % (d["log"][0],))
        ck(isinstance(d.get("config"), list) and len(d["config"]) == 1,
           "config 被压成单元素（%r）" % (d.get("config"),))
        ck(isinstance(d.get("runtime"), list) and len(d["runtime"]) == 1,
           "runtime 被压成单元素（%r）" % (d.get("runtime"),))
        ck(d["runtime"][0].endswith("SteamVR"),
           "runtime 指向 SteamVR 且无尾斜杠（%r）" % (d["runtime"][0],))
        ck(d.get("external_drivers") == ["D:/drivers/"],
           "external_drivers 被保留（%r）" % (d.get("external_drivers"),))
        ck(any("官方工具回读" in m for m in logs),
           "日志记录了官方工具回读的原始值（%r）"
           % ([m for m in logs if "回读" in m][:2],))
        ck(any("Valve 规范化" in m for m in logs),
           "日志记录了规范化后的值（%r）"
           % ([m for m in logs if "规范化" in m][:2],))
        ck(any("已写入" in m and "第 1/1 份" in m for m in logs),
           "v1.93：日志逐份记录写入结果（%r）"
           % ([m for m in logs if "已写入" in m][:2],))
        ck(any("openvr.getRuntimePath()" in m for m in logs),
           "日志记录了 API 侧看到的 runtime（%r）"
           % ([m for m in logs if "getRuntimePath" in m][:1],))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V19
def case_V19():
    print("\nV19 保护健康配置：A 健康、B 坏 → 只重写 B，A 逐字节未变")
    tmp = _tmpdir("protect")
    try:
        sv = os.path.join(tmp, "Good", "steamapps", "common", "SteamVR")
        cfg = os.path.join(tmp, "Good", "config")
        log = os.path.join(tmp, "Good", "logs")
        for d in (sv, cfg, log):
            os.makedirs(d, exist_ok=True)
        a = os.path.join(tmp, "acctA", "openvrpaths.vrpath")
        _touch(a, json.dumps({
            "runtime": [sv + os.sep], "config": [cfg + os.sep],
            "log": [log + os.sep], "external_drivers": ["KEEP_ME"],
            "jsonid": "vrpathreg", "version": 1,
        }).encode("utf-8"))
        b = os.path.join(tmp, "acctB", "openvrpaths.vrpath")
        _touch(b, json.dumps({
            "runtime": [os.path.join(tmp, "GONE", "SteamVR")],
            "config": [os.path.join(tmp, "GONE", "config")],
            "log": [os.path.join(tmp, "GONE", "logs")],
        }).encode("utf-8"))
        before_a = open(a, "rb").read()
        before_b = open(b, "rb").read()

        logs = []
        with _Ctx(vrpath_registry_files=lambda: [a, b],
                  vrpath_registry_file=lambda: b):
            n, detail = V._rewrite_vrpath_valve_format(
                sv, cfg, log, logger=logs.append)

        ck(n == 1, "只重写了 1 处（实际 %d）" % n)
        ck(open(a, "rb").read() == before_a, "健康文件 A **逐字节未变**")
        ck(not os.path.exists(a + ".bak"), "A 连 .bak 都没生成（完全没碰）")
        ck(open(b, "rb").read() != before_b, "坏文件 B 被重写了")
        ck(any("跳过健康的 vrpath" in m for m in logs),
           "日志明确记录跳过健康文件（%r）" % (logs,))
        ck(any("#1 " in m or "#2 " in m for m in logs),
           "日志里带序号（脱敏后仍可区分是哪一个，%r）" % (logs,))
        with open(b, encoding="utf-8") as f:
            bw = json.load(f)
        ck(bw.get("log") == [V._valve_norm_dir(log)],
           "B 的 log 已是原生形态（%r）" % (bw.get("log"),))
        ck("Valve 格式重写 1 处" in detail, "detail 报出重写处数（%r）" % (detail,))

        # 其它账户那份**不存在**时不许凭空造（那是污染，不是修复）。
        # v1.93：注意「本进程自己那份」即使不存在也**会**被建（vrclient 读的就是它），
        # 所以这里只断言"别的账户那份"没被创建。
        tmp2 = _tmpdir("protect2")
        try:
            miss = os.path.join(tmp2, "acctC", "openvrpaths.vrpath")
            own2 = _own_tmp_vrpath(tmp2, "ownx")
            with _Ctx(vrpath_registry_files=lambda: [miss],
                      vrpath_registry_file=lambda: own2):
                n3, _d3 = V._rewrite_vrpath_valve_format(sv, cfg, log)
            ck(n3 == 1, "只写了本进程那 1 份（实际 %d）" % n3)
            ck(not os.path.exists(miss), "**其它账户**那份确实没造出来（%s）" % miss)
            ck(os.path.isfile(own2), "本进程那份被建出来（vrclient 要读它）")
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)
        # 三项不完整 → 一处都不写，也不抛
        n4, d4 = V._rewrite_vrpath_valve_format("", "", "")
        ck(n4 == 0 and "不完整" in d4, "三项不完整 → 0 处、不抛（%r）" % (d4,))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V20
def case_V20():
    print("\nV20 _localappdata_via_win32：本机取到真实 LocalAppData（只读）")
    la = V._localappdata_via_win32()
    print("    LocalAppData → %r" % (la,))
    ck(isinstance(la, str) and la != "", "返回非空路径（%r）" % (la,))
    ck(os.path.isdir(la), "该路径真实存在（%r）" % (la,))
    ck("AppData" in la and la.rstrip("\\/").lower().endswith("local"),
       "形态是 ...\\AppData\\Local（%r）" % (la,))
    files = V.vrpath_registry_files()
    want = os.path.normpath(os.path.join(la, "openvr", "openvrpaths.vrpath"))
    ck(any(os.path.normpath(p).lower() == want.lower() for p in files),
       "vrpath_registry_files() 收录了这份（%r）" % (want,))
    # 垃圾路径必须已被过滤掉（现场 [Errno 2] ...desktop.ini... 就是它）
    bads = ("\\Users\\Public\\", "\\Users\\Default\\", "\\Users\\All Users\\",
            "desktop.ini", "\\Users\\Default User\\", "\\Users\\defaultapppool\\")
    for bad in bads:
        ck(not any(bad.lower() in p.lower() for p in files),
           "候选里没有垃圾路径 %r（%r）" % (bad, files))
    ck(len(files) == len({p.lower() for p in files}),
       "候选已去重（%d 项）" % len(files))


# --------------------------------------------------------------------- V21
def case_V21():
    print("\nV21 文案：弹窗写出「已按 SteamVR 原生格式重写（N 处）」，且无手动指引")
    tmp = _tmpdir("msg191")
    try:
        vp = _touch(os.path.join(tmp, "openvrpaths.vrpath"),
                    json.dumps({"runtime": [], "config": [], "log": []}).encode())
        err_line = "Background: " + V.VRPATH_ERR_PREFIX + "SteamVR 日志路径未配置"
        detail = ("官方工具取值 + Valve 格式重写 2 处"
                  "（runtime=C:\\steam\\steamapps\\common\\SteamVR "
                  "config=C:\\steam\\config/ log=C:\\steam\\logs/）")
        mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191msg")))
        mgr._run_all_init_modes_locked = lambda: (False, [err_line])
        with _Ctx(_repair_with_vrpathreg=lambda logger=None, force=False: (
                      True, detail),
                  _repair_with_official_tool=lambda logger=None, force=False: (
                      True, detail),
                  _find_official_tool=lambda: r"C:\steam\SteamVR\bin\win64\x.exe",
                  _show_official_paths=lambda exe: _fake_show_paths(tmp),
                  vrpath_registry_files=lambda: [vp],
                  _vrpath_candidates=lambda cfg=None: []):
            ok, msg = mgr._init_runtime_locked()

        ck(ok is False, "仍连不上 → False")
        ck("已按 SteamVR 原生格式重写路径配置（2 处）" in msg,
           "弹窗写清重写了几处（msg 前两行=%r）"
           % (msg.splitlines()[:2] if msg else "",))
        ck("路径配置已由 SteamVR 官方工具修正为正确值" in msg,
           "v1.90 那句仍在（不是被替换掉）")
        for bad in ("vrpathreg", "删", "AppData", "关掉 SteamVR", "双击",
                    "手动", "openvrpaths"):
            ck(bad not in msg, "弹窗文案不含 %r" % (bad,))

        # 没重写（detail 里没有该标记）→ 不许出现这句（不能撒谎）
        mgr2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191msg2")))
        mgr2._run_all_init_modes_locked = lambda: (False, [err_line])
        with _Ctx(_repair_with_vrpathreg=lambda logger=None, force=False: (
                      True, "官方工具已写入（本次未重写）"),
                  _repair_with_official_tool=lambda logger=None, force=False: (
                      True, "官方工具已写入（本次未重写）"),
                  _find_official_tool=lambda: r"C:\steam\SteamVR\bin\win64\x.exe",
                  _show_official_paths=lambda exe: _fake_show_paths(tmp),
                  vrpath_registry_files=lambda: [vp],
                  _vrpath_candidates=lambda cfg=None: []):
            _ok2, msg2 = mgr2._init_runtime_locked()
        ck("原生格式重写" not in msg2,
           "重写 0 处时**不**声称重写过（前两行=%r）"
           % (msg2.splitlines()[:2] if msg2 else "",))
        for bad in ("vrpathreg", "删", "AppData"):
            ck(bad not in msg2, "(N=0) 弹窗文案不含 %r" % (bad,))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V22
def case_V22():
    print("\nV22 _vrpath_needs_repair 格式判据：正斜杠 / 数组多项 → 需要修")
    tmp = _tmpdir("fmt")
    try:
        sv = os.path.join(tmp, "Steam", "steamapps", "common", "SteamVR")
        cfg = os.path.join(tmp, "Steam", "config")
        log = os.path.join(tmp, "Steam", "logs")
        for d in (sv, cfg, log):
            os.makedirs(d, exist_ok=True)

        def _mk(name, data):
            return _touch(os.path.join(tmp, name),
                          json.dumps(data).encode("utf-8"))

        # (a) Valve 原生形态（反斜杠 + 结尾 /，单元素）→ 健康，不许碰
        native = _mk("native.vrpath", {
            "runtime": [V._valve_norm_runtime(sv)],
            "config": [V._valve_norm_dir(cfg)],
            "log": [V._valve_norm_dir(log)],
            "external_drivers": None, "jsonid": "vrpathreg", "version": 1,
        })
        ck(V._vrpath_needs_repair(native) is False,
           "Valve 原生形态 → False（健康）")
        ck("\\" in json.load(open(native, encoding="utf-8"))["log"][0],
           "该文件确实是反斜杠形态（%r）"
           % (json.load(open(native, encoding="utf-8"))["log"][0],))

        # (b) 第 1 项是正斜杠（vrpathreg setconfig 追加出来的现场形态）→ 需要修
        fwd = _mk("fwd.vrpath", {
            "runtime": [V._valve_norm_runtime(sv)],
            "config": [cfg.replace(os.sep, "/")],
            "log": [V._valve_norm_dir(log)],
        })
        ck(V._vrpath_needs_repair(fwd) is True,
           "config 第 1 项含正斜杠 → True（这就是真机 NoLogPath 的形态）")
        fwd_log = _mk("fwd_log.vrpath", {
            "runtime": [V._valve_norm_runtime(sv)],
            "config": [V._valve_norm_dir(cfg)],
            "log": [log.replace(os.sep, "/")],
        })
        ck(V._vrpath_needs_repair(fwd_log) is True,
           "log 第 1 项含正斜杠 → True")

        # (c) 数组长度 > 1（追加痕迹）→ 需要修
        multi = _mk("multi.vrpath", {
            "runtime": [V._valve_norm_runtime(sv)],
            "config": [V._valve_norm_dir(cfg)],
            "log": [V._valve_norm_dir(log),
                    log.replace(os.sep, "/") + "/"],
        })
        ck(V._vrpath_needs_repair(multi) is True, "log 数组有 2 项 → True（追加痕迹）")
        multi_rt = _mk("multi_rt.vrpath", {
            "runtime": [V._valve_norm_runtime(sv), V._valve_norm_runtime(sv)],
            "config": [V._valve_norm_dir(cfg)],
            "log": [V._valve_norm_dir(log)],
        })
        ck(V._vrpath_needs_repair(multi_rt) is True, "runtime 数组有 2 项 → True")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V23
def case_V23():
    print("\nV23 tried 口径：官方工具成功算 1 次，JSON 闭环每写盘一次 +1")
    tmp = _tmpdir("tried")
    try:
        err_line = "Background: " + V.VRPATH_ERR_PREFIX + "SteamVR 日志路径未配置"
        detail = "官方工具取值 + Valve 格式重写 1 处（runtime=X config=Y log=Z）"

        # (a) 官方工具成功 + 候选 0 个 → tried == 1
        vp = _touch(os.path.join(tmp, "a.vrpath"),
                    json.dumps({"runtime": [], "config": [], "log": []}).encode())
        mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191tried1")))
        mgr._run_all_init_modes_locked = lambda: (False, [err_line])
        with _Ctx(_repair_with_vrpathreg=lambda logger=None, force=False: (
                      True, detail),
                  _repair_with_official_tool=lambda logger=None, force=False: (
                      True, detail),
                  _find_official_tool=lambda: r"C:\x\vrpath.exe",
                  _show_official_paths=lambda exe: {"runtime": "X", "config": "Y",
                                                    "log": "Z"},
                  vrpath_registry_files=lambda: [vp],
                  _vrpath_candidates=lambda cfg=None: []):
            ok, msg = mgr._init_runtime_locked()
        ck(ok is False, "(a) 仍失败 → False")
        ck("已自动尝试 1 种修复方案" in msg,
           "(a) 官方工具成功 = 1 次尝试（首行=%r）"
           % (msg.splitlines()[0] if msg else "",))
        ck("已自动尝试 0 种" not in msg, "(a) 不会写成「尝试 0 种」")
        ck(Q.logs_contain(mgr, "已尝试 1 次"),
           "(a) 日志与弹窗口径一致（日志=%r）"
           % ([ln for ln in mgr._logs if "已尝试" in ln][:2],))

        # (b) 官方工具成功 + JSON 闭环写盘 1 次 → tried == 2
        vp2 = _touch(os.path.join(tmp, "b.vrpath"),
                     json.dumps({"runtime": [], "config": [], "log": []}).encode())
        cand = {"runtime": ["C:\\GONE\\SteamVR"], "config": ["C:\\GONE\\config"],
                "log": ["C:\\GONE\\logs"], "external_drivers": None,
                "jsonid": "vrpathreg", "version": 1}
        mgr2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191tried2")))
        mgr2._run_all_init_modes_locked = lambda: (False, [err_line])
        with _Ctx(_repair_with_vrpathreg=lambda logger=None, force=False: (
                      True, detail),
                  _repair_with_official_tool=lambda logger=None, force=False: (
                      True, detail),
                  _find_official_tool=lambda: r"C:\x\vrpath.exe",
                  _show_official_paths=lambda exe: {"runtime": "X", "config": "Y",
                                                    "log": "Z"},
                  vrpath_registry_files=lambda: [vp2],
                  _vrpath_candidates=lambda cfg=None: [cand]):
            ok2, msg2 = mgr2._init_runtime_locked()
        ck(ok2 is False, "(b) 仍失败 → False")
        ck("已自动尝试 2 种修复方案" in msg2,
           "(b) 官方 1 次 + 闭环 1 次 = 2（首行=%r）"
           % (msg2.splitlines()[0] if msg2 else "",))
        ck(Q.logs_contain(mgr2, "已尝试 2 次"), "(b) 日志同样写 2 次")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V24
def case_V24():
    print("\nV24 JSON 兜底闭环：候选也按原生形态落盘；与官方值等价则不重复覆盖")
    tmp = _tmpdir("fallback")
    try:
        err_line = "Background: " + V.VRPATH_ERR_PREFIX + "SteamVR 日志路径未配置"
        detail = "官方工具取值 + Valve 格式重写 1 处（runtime=X config=Y log=Z）"
        cfg_dir = os.path.join(tmp, "Steam", "config")
        log_dir = os.path.join(tmp, "Steam", "logs")
        sv = os.path.join(tmp, "Steam", "steamapps", "common", "SteamVR")
        for d in (sv, cfg_dir, log_dir):
            os.makedirs(d, exist_ok=True)
        # 候选故意用「结尾反斜杠」这种非原生形态
        cand = {"runtime": [sv + os.sep],
                "config": [cfg_dir + os.sep], "log": [log_dir + os.sep],
                "external_drivers": None, "jsonid": "vrpathreg", "version": 1}

        # (a) 官方刚写好的值 == 候选（规范化后）→ 不许重复覆盖
        #     注意：目录**故意不存在**，否则 _vrpath_needs_repair 会直接判健康、
        #     连候选都走不到（那样就测不到"等价跳过"这条）。
        ga_sv = os.path.join(tmp, "GONE", "SteamVR")
        ga_cfg = os.path.join(tmp, "GONE", "config")
        ga_log = os.path.join(tmp, "GONE", "logs")
        cand_a = {"runtime": [ga_sv + os.sep],
                  "config": [ga_cfg + os.sep], "log": [ga_log + os.sep],
                  "external_drivers": None, "jsonid": "vrpathreg", "version": 1}
        vp = _touch(os.path.join(tmp, "same.vrpath"), json.dumps({
            "runtime": [V._valve_norm_runtime(ga_sv)],
            "config": [V._valve_norm_dir(ga_cfg)],
            "log": [V._valve_norm_dir(ga_log)],
            "external_drivers": None, "jsonid": "vrpathreg", "version": 1,
        }).encode("utf-8"))
        before = open(vp, "rb").read()
        mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191fb1")))
        mgr._run_all_init_modes_locked = lambda: (False, [err_line])
        with _Ctx(_repair_with_vrpathreg=lambda logger=None, force=False: (
                      True, detail),
                  _repair_with_official_tool=lambda logger=None, force=False: (
                      True, detail),
                  _find_official_tool=lambda: r"C:\x\vrpath.exe",
                  _show_official_paths=lambda exe: {"runtime": "X", "config": "Y",
                                                    "log": "Z"},
                  vrpath_registry_files=lambda: [vp],
                  _vrpath_candidates=lambda cfg=None: [cand_a]):
            mgr._init_runtime_locked()
        ck(open(vp, "rb").read() == before,
           "(a) 与官方值等价 → 文件**逐字节未变**（没被候选覆盖）")
        ck(not os.path.exists(vp + ".bak"), "(a) 也没生成多余 .bak")
        ck(Q.logs_contain(mgr, "候选与现有配置等价"),
           "(a) 日志说明跳过重复覆盖")

        # (b) 文件是坏的 → 候选照写，但必须是原生形态
        vp2 = _touch(os.path.join(tmp, "bad.vrpath"), json.dumps({
            "runtime": [], "config": [], "log": []}).encode())
        mgr2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191fb2")))
        mgr2._run_all_init_modes_locked = lambda: (False, [err_line])
        with _Ctx(_repair_with_vrpathreg=lambda logger=None, force=False: (
                      True, detail),
                  _repair_with_official_tool=lambda logger=None, force=False: (
                      True, detail),
                  _find_official_tool=lambda: r"C:\x\vrpath.exe",
                  _show_official_paths=lambda exe: {"runtime": "X", "config": "Y",
                                                    "log": "Z"},
                  vrpath_registry_files=lambda: [vp2],
                  _vrpath_candidates=lambda cfg=None: [cand]):
            mgr2._init_runtime_locked()
        with open(vp2, encoding="utf-8") as f:
            w = json.load(f)
        ck(w.get("log") == [V._valve_norm_dir(log_dir)],
           "(b) 候选落盘后 log 是原生形态（%r）" % (w.get("log"),))
        ck(w.get("config") == [V._valve_norm_dir(cfg_dir)],
           "(b) config 也是原生形态（%r）" % (w.get("config"),))
        ck(w["log"][0].endswith("/") and "\\" in w["log"][0],
           "(b) 没有把结尾反斜杠/正斜杠写进去（%r）" % (w["log"][0],))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V25
def case_V25():
    print("\nV25 启动前预检：健康文件（Valve 原生形态）一个字节都不碰")
    tmp = _tmpdir("pre_ok")
    try:
        sv = os.path.join(tmp, "Steam", "steamapps", "common", "SteamVR")
        cfg = os.path.join(tmp, "Steam", "config")
        log = os.path.join(tmp, "Steam", "logs")
        for d in (sv, cfg, log):
            os.makedirs(d, exist_ok=True)
        vp = os.path.join(tmp, "openvrpaths.vrpath")
        _touch(vp, json.dumps({
            "runtime": [V._valve_norm_runtime(sv)],
            "config": [V._valve_norm_dir(cfg)],
            "log": [V._valve_norm_dir(log)],
            "external_drivers": None, "jsonid": "vrpathreg", "version": 1,
        }).encode("utf-8"))
        before = open(vp, "rb").read()
        show_calls = {"n": 0}
        # v1.91c（P0）：预检还要顺手清掉本程序**以前**留下的探测残留 ——
        # 即使这份配置已经健康（need 为空），也必须清（用户机器就是这状态）。
        stray_cfg = _touch(os.path.join(cfg, ".xf_wtest_old1111"), b"1")
        stray_log = _touch(os.path.join(log, ".xf_wtest_old2222"), b"1")

        def _fake_show(exe):
            show_calls["n"] += 1
            return {"runtime": sv, "config": cfg, "log": log}

        mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191pre1")))
        with _Ctx(vrpath_registry_files=lambda: [vp],
                  vrpath_registry_file=lambda: vp,
                  _find_vrpathreg=lambda: r"C:\x\vrpath.exe",
                  _vrpathreg_show=_fake_show,
                  _vrpath_candidates=lambda cfg=None: []):
            n = mgr._preflight_vrpath_locked()

        ck(n == 0, "健康 → 重写 0 处（实际 %r）" % (n,))
        ck(open(vp, "rb").read() == before, "文件**逐字节未变**")
        ck(not os.path.exists(vp + ".bak"), "没有生成 .bak（完全没碰）")
        ck(not Q.logs_contain(mgr, "规范化"), "日志里没有「规范化」（说明没写盘）")
        ck(show_calls["n"] == 0,
           "健康时连官方工具都不用问（show 调用 %d 次）" % show_calls["n"])
        ck(not os.path.exists(stray_cfg) and not os.path.exists(stray_log),
           "历史探测残留被清掉了（即使配置本身健康）")
        ck(Q.logs_contain(mgr, "已清理 2 个历史探测文件"),
           "日志报出清理个数（%r）"
           % ([ln for ln in mgr._logs if "清理" in ln][:2],))
        ck(open(vp, "rb").read() == before, "清理过程没有改到 vrpath 本身")

        # 一份需要修的都不存在时，同样什么都不做、也不抛
        mgr2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191pre1b")))
        with _Ctx(vrpath_registry_files=lambda: [], vrpath_registry_file=lambda: vp,
                  _find_vrpathreg=lambda: "", _vrpathreg_show=lambda exe: {},
                  _vrpath_candidates=lambda cfg=None: []):
            n2 = mgr2._preflight_vrpath_locked()
        ck(n2 == 0, "空文件列表 → 0（实际 %r）" % (n2,))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V26
def case_V26():
    print("\nV26 启动前预检：现场畸形（多元素 + 正斜杠）→ 压成单元素原生形态")
    tmp = _tmpdir("pre_bad")
    try:
        vp = os.path.join(tmp, "openvrpaths.vrpath")
        _touch(vp, json.dumps({
            "runtime": ["D:\\steam\\steamapps\\common\\SteamVR"],
            "config": ["D:/steam/config", "D:\\steam\\config/"],
            "log": ["D:/steam/logs", "D:\\steam\\logs/"],
            "jsonid": "vrpathreg", "version": 1,
        }).encode("utf-8"))
        ng = V._vrpath_needs_repair(vp)
        ck(ng is True, "该文件被判「需要修」（格式判据生效，%r）" % (ng,))

        mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191pre2")))
        with _Ctx(vrpath_registry_files=lambda: [vp],
                  vrpath_registry_file=lambda: vp,
                  _find_vrpathreg=lambda: r"C:\x\vrpath.exe",
                  _vrpathreg_show=lambda exe: {
                      "runtime": "D:\\steam\\steamapps\\common\\SteamVR",
                      "config": "D:/steam/config", "log": "D:/steam/logs"},
                  _vrpath_candidates=lambda cfg=None: []):
            n = mgr._preflight_vrpath_locked()

        ck(n == 1, "重写 1 处（实际 %r）" % (n,))
        with open(vp, encoding="utf-8") as f:
            d = json.load(f)
        ck(d.get("log") == ["D:\\steam\\logs/"],
           "log 已是单元素原生形态（%r）" % (d.get("log"),))
        ck(d.get("config") == ["D:\\steam\\config/"],
           "config 已是单元素原生形态（%r）" % (d.get("config"),))
        ck(d.get("runtime") == ["D:\\steam\\steamapps\\common\\SteamVR"],
           "runtime 单元素、无尾斜杠（%r）" % (d.get("runtime"),))
        ck(Q.logs_contain(mgr, "启动前预检"), "日志点明是「启动前预检」做的")
        ck(Q.logs_contain(mgr, "规范化 1 处"),
           "日志报出规范化处数（%r）"
           % ([ln for ln in mgr._logs if "规范化" in ln][:3],))
        ck(Q.logs_contain(mgr, "· 预检取值"), "日志记录了预检取到的值（可追溯）")

        # ---- V26b：目录真实存在时，重写后该文件必须被判「健康」（不再反复重写）----
        tmp2 = _tmpdir("pre_bad2")
        try:
            sv2 = os.path.join(tmp2, "Steam", "steamapps", "common", "SteamVR")
            cfg2 = os.path.join(tmp2, "Steam", "config")
            log2 = os.path.join(tmp2, "Steam", "logs")
            for dd in (sv2, cfg2, log2):
                os.makedirs(dd, exist_ok=True)
            vp2 = os.path.join(tmp2, "openvrpaths.vrpath")
            _touch(vp2, json.dumps({
                "runtime": [sv2],
                "config": [cfg2.replace(os.sep, "/"), V._valve_norm_dir(cfg2)],
                "log": [log2.replace(os.sep, "/"), V._valve_norm_dir(log2)],
                "jsonid": "vrpathreg", "version": 1,
            }).encode("utf-8"))
            ck(V._vrpath_needs_repair(vp2) is True,
               "V26b 畸形文件 → 需要修（多元素）")
            mgr2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191pre2b")))
            with _Ctx(vrpath_registry_files=lambda: [vp2],
                      vrpath_registry_file=lambda: vp2,
                      _find_vrpathreg=lambda: r"C:\x\vrpath.exe",
                      _vrpathreg_show=lambda exe: {
                          "runtime": sv2, "config": cfg2, "log": log2},
                      _vrpath_candidates=lambda cfg=None: []):
                n2 = mgr2._preflight_vrpath_locked()
            ck(n2 == 1, "V26b 重写 1 处（实际 %r）" % (n2,))
            ck(V._vrpath_needs_repair(vp2) is False,
               "V26b 重写后该文件已判健康（目录存在 + 单元素原生形态）")
            before2 = open(vp2, "rb").read()
            with _Ctx(vrpath_registry_files=lambda: [vp2],
                      vrpath_registry_file=lambda: vp2,
                      _find_vrpathreg=lambda: r"C:\x\vrpath.exe",
                      _vrpathreg_show=lambda exe: {
                          "runtime": sv2, "config": cfg2, "log": log2},
                      _vrpath_candidates=lambda cfg=None: []):
                n3 = mgr2._preflight_vrpath_locked()
            ck(n3 == 0 and open(vp2, "rb").read() == before2,
               "V26b 第二次预检不再重写（幂等，n=%r）" % (n3,))
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V27
def case_V27():
    print("\nV27 启动前预检：优先用官方工具取到的值，不用我们猜的候选")
    tmp = _tmpdir("pre_prio")
    try:
        vp = os.path.join(tmp, "openvrpaths.vrpath")
        _touch(vp, json.dumps({"runtime": [], "config": [], "log": []}).encode())
        picked = {"cands": 0}

        def _cands(cfg=None):
            picked["cands"] += 1
            return [{"runtime": ["Z:\\guess\\SteamVR"],
                     "config": ["Z:\\guess\\config"],
                     "log": ["Z:\\guess\\logs"],
                     "external_drivers": None, "jsonid": "vrpathreg",
                     "version": 1}]

        mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191pre3")))
        with _Ctx(vrpath_registry_files=lambda: [vp],
                  vrpath_registry_file=lambda: vp,
                  _find_vrpathreg=lambda: r"C:\x\vrpath.exe",
                  _vrpathreg_show=lambda exe: {
                      "runtime": "D:\\steam\\steamapps\\common\\SteamVR",
                      "config": "D:\\steam\\config/",
                      "log": "D:\\steam\\logs/"},
                  _vrpath_candidates=_cands):
            n = mgr._preflight_vrpath_locked()

        ck(n == 1, "重写 1 处（实际 %r）" % (n,))
        ck(picked["cands"] == 0,
           "官方值齐全 → **完全不去猜候选**（_vrpath_candidates 调用 %d 次）"
           % picked["cands"])
        with open(vp, encoding="utf-8") as f:
            d = json.load(f)
        ck(d.get("log") == ["D:\\steam\\logs/"],
           "写入的是官方那份 log（%r）" % (d.get("log"),))
        ck("guess" not in json.dumps(d), "盘上没有任何猜测值（%r）" % (d,))

        # 官方取不到值 → 才退到候选
        tmp2 = _tmpdir("pre_prio2")
        try:
            vp2 = os.path.join(tmp2, "openvrpaths.vrpath")
            _touch(vp2, json.dumps({"runtime": [], "config": [], "log": []
                                    }).encode())
            mgr2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191pre3b")))
            with _Ctx(vrpath_registry_files=lambda: [vp2],
                      vrpath_registry_file=lambda: vp2,
                      _find_vrpathreg=lambda: "",
                      _vrpathreg_show=lambda exe: {},
                      _vrpath_candidates=_cands):
                n2 = mgr2._preflight_vrpath_locked()
            ck(n2 == 1 and picked["cands"] == 1,
               "官方值缺失 → 退到候选且只取 1 次（n=%r, cands=%d）"
               % (n2, picked["cands"]))
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V28
def case_V28():
    print("\nV28 自动重启：只一次；env 已置位后一个都不调（绝不真重启）")
    tmp = _tmpdir("relaunch")
    try:
        saved_exec = getattr(os, "execve")
        saved_env = os.environ.pop(V.VR_RESTART_ENV, None)
        calls = []

        def _fake_execve(path, argv, env):
            calls.append((path, list(argv), dict(env)))

        os.execve = _fake_execve
        try:
            mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191rl")))
            saved_cfg = {"n": 0}

            def _save_config():
                saved_cfg["n"] += 1

            mgr._save_config = _save_config
            # v1.92：自动重启**已停用** —— 单文件 exe 用 execve 会让新进程继承
            # _MEIPASS、复用正在被清理的 _MEIxxxx，导致启动即崩（真机事故）。
            ok1 = mgr._auto_relaunch_once()
            ck(ok1 is False, "已停用：调用不发起重启（%r）" % (ok1,))
            ck(len(calls) == 0, "execve 一次都没被调用（实际 %d）" % len(calls))
            ck(saved_cfg["n"] == 0, "也不再顺带存配置（实际 %d）" % saved_cfg["n"])
            ck(V.VR_RESTART_ENV not in os.environ,
               "不设置重启标记（不留全局副作用）")
            ck(Q.logs_contain(mgr, "已停用自动重启"), "日志明确说明已停用")
            ck(Q.logs_contain(mgr, "_MEI") or Q.logs_contain(mgr, "临时目录"),
               "日志给出了原因（_MEI 临时目录会被破坏）")

            # 重复调用仍不重启、不抛
            ok2 = mgr._auto_relaunch_once()
            ck(ok2 is False and len(calls) == 0, "重复调用仍不重启（%r）" % (ok2,))
        finally:
            os.execve = saved_exec
            os.environ.pop(V.VR_RESTART_ENV, None)
            if saved_env is not None:
                os.environ[V.VR_RESTART_ENV] = saved_env
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V29
def case_V29():
    print("\nV29 重启条件：形态/真实轮次/已重启过 三条缺一就不重启")
    tmp = _tmpdir("relaunch_cond")
    try:
        native = {"runtime": "D:\\steam\\steamapps\\common\\SteamVR",
                  "config": "D:\\steam\\config/", "log": "D:\\steam\\logs/"}
        fwd = {"runtime": "D:\\steam\\steamapps\\common\\SteamVR",
               "config": "D:/steam/config", "log": "D:/steam/logs"}
        sched = []
        saved_env = os.environ.pop(V.VR_RESTART_ENV, None)
        try:
            def _fake_sched(cb, delay):
                sched.append((cb, delay))
                return None

            with _Ctx(_schedule_relaunch=_fake_sched):
                def _fresh(tag):
                    m = Q.make_manager(Q.use_runtime(Q.FakeRuntime(tag)))
                    m._init_real_rounds = 1
                    return m

                # (a) 没重写过（rewrite_n=0）→ 不重启
                m = _fresh("v191c1")
                ck(m._maybe_relaunch_for_steamvr_cache(True, 0, native) is False,
                   "(a) rewrite_n=0 → 不重启")
                ck(len(sched) == 0, "(a) 没有排期")

                # (b) 官方没写成（reg_ok=False）→ 不重启
                ck(m._maybe_relaunch_for_steamvr_cache(False, 1, native) is False,
                   "(b) reg_ok=False → 不重启")

                # (c) 回读形态不是原生（还有正斜杠）→ 不重启
                ck(m._maybe_relaunch_for_steamvr_cache(True, 1, fwd) is False,
                   "(c) 回读仍是正斜杠 → 不重启（先去修文件）")

                # (d) 没有真实 init 轮次 → 不重启（runner 被替换时绝不重启宿主）
                m2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191c2")))
                m2._init_real_rounds = 0
                ck(m2._maybe_relaunch_for_steamvr_cache(True, 1, native) is False,
                   "(d) 无真实 init 轮次 → 不重启")

                # (e) v1.92：三条全成立也**不重启** —— 单文件 exe 用 execve 重启
                #     会让新进程复用正在被清理的 _MEIxxxx，启动即崩（真机事故）。
                m3 = _fresh("v191c3")
                ck(m3._maybe_relaunch_for_steamvr_cache(True, 1, native) is False,
                   "(e) 已停用：三条全成立也不重启")
                ck(len(sched) == 0, "(e) 一次都没排期（实际 %d）" % len(sched))
                ck(getattr(m3, "_relaunch_scheduled", False) is False,
                   "(e) 不打「已排期」标记")
                ck(Q.logs_contain(m3, "本版不再自动重启"),
                   "(e) 日志说明本版不再自动重启")
                # (f) 重复判也不排期
                ck(m3._maybe_relaunch_for_steamvr_cache(True, 1, native) is False,
                   "(f) 重复判仍不重启")
                ck(len(sched) == 0, "(f) 排期数仍为 0")

                # (g) env 置不置位都不影响（本来就不重启，也不会有死循环）
                os.environ[V.VR_RESTART_ENV] = "1"
                m4 = _fresh("v191c4")
                ck(m4._maybe_relaunch_for_steamvr_cache(True, 1, native) is False,
                   "(g) env 置位 → 仍不重启")
                ck(len(sched) == 0, "(g) 排期数仍为 0")

                # ---- 集成：_init_runtime_locked 真的走到「跳过候选闭环」----
                os.environ.pop(V.VR_RESTART_ENV, None)
                vp = os.path.join(tmp, "openvrpaths.vrpath")
                _touch(vp, json.dumps({"runtime": [], "config": [], "log": []
                                       }).encode())
                err_line = ("Background: " + V.VRPATH_ERR_PREFIX
                            + "SteamVR 日志路径未配置")
                detail = ("官方工具取值 + Valve 格式重写 1 处（runtime=X config=Y "
                          "log=Z）")
                cand_calls = {"n": 0}

                def _cands(cfg=None):
                    cand_calls["n"] += 1
                    return [{"runtime": ["Z:\\guess"], "config": ["Z:\\guess"],
                             "log": ["Z:\\guess"], "external_drivers": None,
                             "jsonid": "vrpathreg", "version": 1}]

                mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v191c5")))
                mgr._init_real_rounds = 1
                mgr._run_all_init_modes_locked = lambda: (False, [err_line])
                with _Ctx(_repair_with_vrpathreg=lambda logger=None, force=False: (
                              True, detail),
                          _repair_with_official_tool=lambda logger=None,
                          force=False: (True, detail),
                          _find_official_tool=lambda: r"C:\x\vrpath.exe",
                          _show_official_paths=lambda exe: dict(native),
                          vrpath_registry_files=lambda: [vp],
                          _vrpath_candidates=_cands):
                    ok, msg = mgr._init_runtime_locked()
                ck(ok is False, "集成：仍返回失败（弹窗保持不变）")
                ck(len(sched) == 0, "集成：不排期重启（实际 %d）" % len(sched))
                ck(Q.logs_contain(mgr, "继续用候选配置闭环试错"),
                   "集成：不再跳过候选闭环，兜底照旧走")
                ck(cand_calls["n"] >= 1,
                   "集成：候选生成确实被调用（%d 次）" % cand_calls["n"])
        finally:
            os.environ.pop(V.VR_RESTART_ENV, None)
            if saved_env is not None:
                os.environ[V.VR_RESTART_ENV] = saved_env
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V30
def case_V30():
    print("\nV30 _cleanup_stale_probes：只删 .xf_wtest_* 文件，正常文件一个不少")
    tmp = _tmpdir("cleanprobe")
    try:
        probes = [".xf_wtest_1234", ".xf_wtest_5678", ".xf_wtest_ABCDEF"]
        normals = ["config.vdf", "steam_appid.txt", "loginusers.vdf"]
        for n in probes + normals:
            _touch(os.path.join(tmp, n), b"1")
        # 同前缀但**是目录** → 不是探测文件，不许删
        os.makedirs(os.path.join(tmp, ".xf_wtest_dir"), exist_ok=True)
        after_files = sorted(os.listdir(tmp))
        ck(len(after_files) == len(probes) + len(normals) + 1,
           "准备就绪：3 个探测 + 3 个正常 + 1 个同名目录（%r）" % (after_files,))

        logs = []
        n = V._cleanup_stale_probes([tmp], logger=logs.append)
        ck(n == 3, "删掉了 3 个探测文件（实际 %r）" % (n,))
        left = sorted(os.listdir(tmp))
        ck(all(p not in left for p in probes), "3 个探测文件都没了（%r）" % (left,))
        ck(all(x in left for x in normals), "正常文件**一个不少**（%r）" % (left,))
        ck(".xf_wtest_dir" in left, "同前缀的**目录**没被删（%r）" % (left,))
        ck(any("已清理 3 个历史探测文件" in m for m in logs),
           "日志写明清理了几个（%r）" % (logs,))

        # 再来一次：没有可删的 → 0 且不重复刷日志
        logs2 = []
        n2 = V._cleanup_stale_probes([tmp], logger=logs2.append)
        ck(n2 == 0, "没有残留时返回 0（实际 %r）" % (n2,))
        ck(logs2 == [], "没删东西就不写日志（%r）" % (logs2,))

        # limit 生效
        tmp2 = _tmpdir("cleanprobe2")
        try:
            for i in range(6):
                _touch(os.path.join(tmp2, ".xf_wtest_l%d" % i), b"1")
            n3 = V._cleanup_stale_probes([tmp2], limit=2)
            ck(n3 == 2, "limit=2 时只删 2 个（实际 %r）" % (n3,))
            ck(len(_probe_files(tmp2)) == 4, "还剩 4 个（%r）" % (_probe_files(tmp2),))
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)

        # 乱值/不存在的目录 → 0，绝不抛
        for bad in ([], [""], [None], [os.path.join(tmp, "NO_SUCH_DIR")], None,
                    "not-a-list"):
            try:
                ck(V._cleanup_stale_probes(bad) == 0,
                   "乱值输入 %r → 0 且不抛" % (bad,))
            except Exception as e:                  # noqa: BLE001
                ck(False, "乱值输入 %r 抛了 %s" % (bad, type(e).__name__))

        # 探测文件必须由 mkstemp 建（随机名）→ 源码锚点
        src = open(os.path.join(Q._TARGET, "vr_overlay.py"), encoding="utf-8").read()
        fn = src.split("def _dir_writable(p) -> bool:", 1)[1].split(
            "\ndef ", 1)[0]
        ck("mkstemp(" in fn, "_dir_writable 用 tempfile.mkstemp 建探测文件")
        ck("PROBE_PREFIX" in fn, "探测文件名统一用 PROBE_PREFIX 前缀")
        ck("os.getpid()" not in fn, "不再用固定 pid 命名（旧命名会留下垃圾）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V31
def case_V31():
    print("\nV31 v1.93：log 目标优先用我们自己的 openvr\\logs；不可用才回退")
    tmp = _tmpdir("logdir")
    try:
        sv, root, vrserver, _vp = _sandbox_layout(tmp)
        cfg_dir = os.path.join(root, "config")
        steam_logs = os.path.join(root, "logs")
        vp = _own_tmp_vrpath(tmp)                 # <tmp>/own/openvrpaths.vrpath
        own_logs = os.path.join(tmp, "own", "logs")

        # (a) 首选：%LOCALAPPDATA%\openvr\logs（这里映射成 <tmp>/own/logs）
        seen = []
        logs = []

        def _fake_run(exe, args, timeout=10):
            seen.append(list(args))
            if args and args[0] == "show":
                return 0, ("Runtime path = %s\nConfig path = %s/\nLog path = %s/\n"
                           % (sv, cfg_dir, own_logs))
            return 0, ""

        with _Ctx(_vrpathreg_run=_fake_run,
                  vrserver_exe_path=lambda: vrserver,
                  _steam_install_root=lambda: "",
                  _steam_root_candidates=lambda cfg: [],
                  vrpath_registry_files=lambda: [vp],
                  vrpath_registry_file=lambda: vp):
            V._repair_with_vrpathreg(logger=logs.append, force=True)
        ck(["setlog", own_logs] in seen,
           "(a) setlog 指向自己的 openvr\\logs（%r）" % (seen,))
        ck(not any(a[:2] == ["setlog", steam_logs] for a in seen),
           "(a) 不指向 Steam 目录的 logs")
        ck(os.path.isdir(own_logs), "(a) 该目录被自动创建")
        ck(any("· log 目标:" in m and "可写=是" in m for m in logs),
           "(a) 日志写明 log 目标且可写（%r）"
           % ([m for m in logs if "log 目标" in m][:2],))

        # (b) 自己的 logs 建不出来（父路径是个文件）→ 回退 <steam根>\logs
        tmp2 = _tmpdir("logdir_bad")
        try:
            sv2, root2, vrserver2, _vp2 = _sandbox_layout(tmp2)
            cfg2 = os.path.join(root2, "config")
            steam_logs2 = os.path.join(root2, "logs")
            blocker = os.path.join(tmp2, "blocker")
            _touch(blocker, b"i am a file")       # 让它当不了目录
            vp2 = os.path.join(blocker, "openvrpaths.vrpath")
            seen2 = []
            logs2 = []

            def _fake_run2(exe, args, timeout=10):
                seen2.append(list(args))
                if args and args[0] == "show":
                    return 0, ("Runtime path = %s\nConfig path = %s/\nLog path = %s/\n"
                               % (sv2, cfg2, steam_logs2))
                return 0, ""

            with _Ctx(_vrpathreg_run=_fake_run2,
                      vrserver_exe_path=lambda: vrserver2,
                      _steam_install_root=lambda: "",
                      _steam_root_candidates=lambda cfg: [],
                      vrpath_registry_files=lambda: [vp2],
                      vrpath_registry_file=lambda: vp2):
                V._repair_with_vrpathreg(logger=logs2.append, force=True)
            ck(["setlog", steam_logs2] in seen2,
               "(b) 自己那份建不出来 → 回退 <steam根>\\logs（%r）" % (seen2,))
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)

        # (c) 两边都不可写 → 不发 setlog，日志说明跳过
        tmp3 = _tmpdir("logdir_none")
        try:
            sv3, root3, vrserver3, _vp3 = _sandbox_layout(tmp3)
            cfg3 = os.path.join(root3, "config")
            vp3 = _own_tmp_vrpath(tmp3)
            seen3 = []
            logs3 = []

            def _fake_run3(exe, args, timeout=10):
                seen3.append(list(args))
                if args and args[0] == "show":
                    return 0, ("Runtime path = %s\nConfig path = %s/\nLog path = %s/\n"
                               % (sv3, cfg3, os.path.join(root3, "logs")))
                return 0, ""

            with _Ctx(_vrpathreg_run=_fake_run3,
                      vrserver_exe_path=lambda: vrserver3,
                      _steam_install_root=lambda: "",
                      _steam_root_candidates=lambda cfg: [],
                      vrpath_registry_files=lambda: [vp3],
                      vrpath_registry_file=lambda: vp3,
                      _dir_writable=lambda p: False):
                ok3, _d3 = V._repair_with_vrpathreg(logger=logs3.append,
                                                    force=True)
            ck(not any(a[0] == "setlog" for a in seen3),
               "(c) 都不可写 → 不发 setlog（%r）" % (seen3,))
            ck(any("setlog 跳过" in m for m in logs3),
               "(c) 日志说明 setlog 被跳过（%r）"
               % ([m for m in logs3 if "跳过" in m][:2],))
            ck(any("可写=否" in m for m in logs3),
               "(c) 日志里 log 目标标成可写=否")
        finally:
            shutil.rmtree(tmp3, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V32
def case_V32():
    print("\nV32 v1.93：所有**已存在**的 vrpath 都被写成同一份正确值（不存在的绝不造）")
    tmp = _tmpdir("rewrite_all")
    try:
        sv = os.path.join(tmp, "S", "steamapps", "common", "SteamVR")
        cfg = os.path.join(tmp, "S", "config")
        lg = os.path.join(tmp, "S", "logs")
        for d in (sv, cfg, lg):
            os.makedirs(d, exist_ok=True)
        files = []
        for i in range(3):
            p = os.path.join(tmp, "acct%d" % i, "openvrpaths.vrpath")
            _touch(p, json.dumps({
                "runtime": ["X:\\old%d\\SteamVR" % i],
                "config": ["X:\\old%d\\config" % i],
                "log": ["X:\\old%d\\logs" % i],
                "external_drivers": ["KEEP%d" % i],
                "jsonid": "vrpathreg", "version": 1,
            }).encode("utf-8"))
            files.append(p)
        missing = os.path.join(tmp, "acct9", "openvrpaths.vrpath")

        logs = []
        with _Ctx(vrpath_registry_files=lambda: files + [missing],
                  vrpath_registry_file=lambda: files[0]):
            n, detail = V._rewrite_vrpath_valve_format(sv, cfg, lg,
                                                       logger=logs.append)

        ck(n == 3, "3 个已存在的都写了（实际 %d）" % n)
        for i, p in enumerate(files):
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            ck(d.get("runtime") == [V._valve_norm_runtime(sv)],
               "第 %d 份 runtime 已统一（%r）" % (i + 1, d.get("runtime"),))
            ck(d.get("config") == [V._valve_norm_dir(cfg)],
               "第 %d 份 config 已统一（%r）" % (i + 1, d.get("config"),))
            ck(d.get("log") == [V._valve_norm_dir(lg)],
               "第 %d 份 log 已统一（%r）" % (i + 1, d.get("log"),))
            ck(os.path.isfile(p + ".bak"), "第 %d 份有 .bak 备份" % (i + 1))
            ck(d.get("external_drivers") == ["KEEP%d" % i],
               "第 %d 份 external_drivers 原样保留（%r）"
               % (i + 1, d.get("external_drivers"),))
        ck(not os.path.exists(missing), "不存在的那条**没有被凭空创建**（%s）" % missing)
        ck("Valve 格式重写 3 处" in detail, "detail 报出 3 处（%r）" % (detail,))
        ck(any("第 1/3 份" in m for m in logs) and
           any("第 3/3 份" in m for m in logs),
           "日志逐份标注 (第 i/n 份)（%r）"
           % ([m for m in logs if "份)" in m][:3],))
        ck(any("已写入 3 份 vrpath" in m for m in logs),
           "日志有汇总行（%r）"
           % ([m for m in logs if "已写入" in m][:1],))

        # 再来一次：全部已是目标值 → 0 处，且不产生新的 .bak
        before_bytes = [open(p, "rb").read() for p in files]
        with _Ctx(vrpath_registry_files=lambda: files,
                  vrpath_registry_file=lambda: files[0]):
            n2, _d2 = V._rewrite_vrpath_valve_format(sv, cfg, lg)
        ck(n2 == 0, "幂等：全部达标后再跑 0 处（实际 %d）" % n2)
        ck([open(p, "rb").read() for p in files] == before_bytes,
           "幂等：三个文件逐字节未变")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- V33
def case_V33():
    print("\nV33 v1.93 弹窗：多一行「路径实测」，且不含任何手动指引")
    tmp = _tmpdir("probe_msg")
    try:
        vp = _touch(os.path.join(tmp, "openvrpaths.vrpath"),
                    json.dumps({"runtime": [], "config": [], "log": []}).encode())
        err_line = "Background: " + V.VRPATH_ERR_PREFIX + "SteamVR 日志路径未配置"
        detail = ("官方工具取值 + Valve 格式重写 1 处"
                  "（runtime=X config=Y log=Z）")
        good = _fake_show_paths(tmp, "good")

        mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v193msg")))
        mgr._run_all_init_modes_locked = lambda: (False, [err_line])
        with _Ctx(_repair_with_vrpathreg=lambda logger=None, force=False: (
                      True, detail),
                  _repair_with_official_tool=lambda logger=None, force=False: (
                      True, detail),
                  _find_official_tool=lambda: r"C:\x\vrpath.exe",
                  _show_official_paths=lambda exe: dict(good),
                  vrpath_registry_files=lambda: [vp],
                  _vrpath_candidates=lambda cfg=None: []):
            ok, msg = mgr._init_runtime_locked()

        ck(ok is False, "仍然失败 → False")
        ck("路径实测" in msg, "弹窗含「路径实测」（msg=%r）"
           % (msg.splitlines()[:6] if msg else "",))
        _line = [ln for ln in msg.splitlines() if "路径实测" in ln]
        ck(_line and "log 目录可写=是" in _line[0],
           "log 目录可写=是（%r）" % (_line[:1],))
        ck(_line and "配置回读=完整" in _line[0],
           "配置回读=完整（%r）" % (_line[:1],))
        ck(_line and "已写 1 份" in _line[0],
           "已写 1 份（%r）" % (_line[:1],))
        ck(_line and len(_line[0]) <= 60, "这一行不超过 60 字（%d）"
           % (len(_line[0]) if _line else 0,))
        ck("原因：" in msg and msg.index("原因：") < msg.index("路径实测"),
           "「路径实测」在「原因」之后")
        for bad in ("vrpathreg", "删", "AppData", "关掉 SteamVR", "openvrpaths"):
            ck(bad not in msg, "弹窗文案不含 %r" % (bad,))

        # 回读不完整 + log 不可写 → 两个词都翻面
        mgr2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v193msg2")))
        mgr2._run_all_init_modes_locked = lambda: (False, [err_line])
        with _Ctx(_repair_with_vrpathreg=lambda logger=None, force=False: (
                      True, detail),
                  _repair_with_official_tool=lambda logger=None, force=False: (
                      True, detail),
                  _find_official_tool=lambda: r"C:\x\vrpath.exe",
                  _show_official_paths=lambda exe: {},
                  vrpath_registry_files=lambda: [vp],
                  _vrpath_candidates=lambda cfg=None: []):
            _ok2, msg2 = mgr2._init_runtime_locked()
        _line2 = [ln for ln in msg2.splitlines() if "路径实测" in ln]
        ck(_line2 and "可写=否" in _line2[0], "(不完整) log 目录可写=否（%r）"
           % (_line2[:1],))
        ck(_line2 and "配置回读=不完整" in _line2[0],
           "(不完整) 配置回读=不完整（%r）" % (_line2[:1],))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


CASES = (
    ("V1", case_V1), ("V2", case_V2), ("V3", case_V3), ("V4", case_V4),
    ("V5", case_V5), ("V6", case_V6), ("V7", case_V7), ("V8", case_V8),
    ("V9", case_V9), ("V10", case_V10), ("V11", case_V11), ("V12", case_V12),
    ("V13", case_V13), ("V14", case_V14), ("V15", case_V15), ("V16", case_V16),
    ("V17", case_V17), ("V18", case_V18), ("V19", case_V19), ("V20", case_V20),
    ("V21", case_V21), ("V22", case_V22), ("V23", case_V23), ("V24", case_V24),
    ("V25", case_V25), ("V26", case_V26), ("V27", case_V27), ("V28", case_V28),
    ("V29", case_V29), ("V30", case_V30), ("V31", case_V31), ("V32", case_V32),
    ("V33", case_V33),
)


def main():
    print("=" * 74)
    print("v1.90/v1.91 SteamVR 路径修复 · 官方工具取值 + Valve 原生格式重写（伪 OpenVR）")
    print("=" * 74)
    print("被测文件: %s" % os.path.join(Q._TARGET, "vr_overlay.py"))

    # v1.91c（P0）：先拍真实目录的「探测残留」快照，再装护栏 —— 之后任何用例
    # 只要对**非临时目录**做写探测，都会被拦下并记账（绝不碰用户磁盘）。
    REAL_PROBE_DIRS[:] = _real_probe_dirs()
    REAL_PROBE_BEFORE.clear()
    for _d in REAL_PROBE_DIRS:
        REAL_PROBE_BEFORE[_d] = _probe_files(_d)
    if REAL_PROBE_BEFORE:
        print("探测残留自检目录: %s"
              % ", ".join("%s(%d)" % (d, len(v))
                          for d, v in REAL_PROBE_BEFORE.items()))
    else:
        print("探测残留自检目录: （本机没有可统计的真实 config/log 目录）")
    _install_probe_guard()
    try:
        for name, fn in CASES:
            before = len(CHECKS)
            try:
                fn()
            except Exception as e:                      # noqa: BLE001
                import traceback
                traceback.print_exc()
                ck(False, "%s 用例本身抛异常：%s: %s"
                   % (name, type(e).__name__, e))
            finally:
                got = len(CHECKS) - before
                if got == 0:
                    ck(False, "%s 没有任何断言（用例被短路了？）" % name)
    finally:
        _restore_probe_guard()
        # 护栏自身的两项证明：① 没有任何用例写探测到真实目录；
        # ② 真实目录里的 .xf_wtest_* 数量与开始时**逐个一致**（P0 的验收口径）。
        for _d, _b in REAL_PROBE_BEFORE.items():
            _a = _probe_files(_d)
            ck(_a == _b, "真实目录 %s 的探测残留没增加（%d → %d）"
               % (_d, len(_b), len(_a)))
        ck(not GUARD_VIOLATIONS,
           "没有任何用例对真实路径做写探测（违规 %r）"
           % (GUARD_VIOLATIONS[:5],))

    total = len(CHECKS)
    passed = sum(1 for ok, _ in CHECKS if ok)
    print("\n" + "=" * 74)
    print("汇总: 共 %d 条断言 ｜ PASS %d ｜ FAIL %d" % (total, passed,
                                                     total - passed))
    if total != passed:
        for ok, m in CHECKS:
            if not ok:
                print("  [FAILED] %s" % m)
    print("=" * 74)
    return 0 if total == passed and total > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
