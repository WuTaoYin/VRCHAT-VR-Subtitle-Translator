# -*- coding: utf-8 -*-
"""v1.89「SteamVR 路径配置闭环自修复」证明式测试（伪 OpenVR，无需真机）。

背景（为什么要新增这个文件）：
  v1.88 的现场弹窗仍然让用户「关掉 SteamVR / 双击 vrpathreg.exe / 删掉
  openvrpaths.vrpath」，用户明确拒绝：
      「就不能自动完成吗 不要用户删掉文件夹 或者诊断之类的」
  所以 v1.89 把「修一次」改成**闭环试错**，并把三处已确认的失效点补上。
  本文件把这三个失效点各自钉成一条断言，防止以后被"优化"回去：

  X1  _steam_layout_from_exe() 能从真进程路径反推布局（乱路径必须拒绝）
  X2  _steam_layout_from_exe() 拒绝"看着像但不是 steamapps/common/SteamVR"的路径
  X3  _dir_writable() 对不存在目录返回 False（"目录在但不可写"必须能被识别）
  X4  vrpath_registry_files() 覆盖当前 %LOCALAPPDATA%，且**存在的排前面**
      （对应失效点①：本进程是管理员、vrserver 是非管理员，文件根本不是同一份）
  X5  vrpath_registry_files() 在用户目录读不了/不存在时也不抛异常
  X6  _vrpath_candidates() 首选运行中 vrserver.exe 的真实布局，且 config/log
      真的可写、external_drivers / jsonid / version 正确
  X7  _read_vrpath_json / _write_vrpath：坏 JSON 返回 {}；写盘备份 .bak 且原子替换
  X8  **闭环行为**：第一次 init 报路径配置损坏 → 自己修 → 第二次成功；
      调用次数必须正好 2（不是"修了再跑一轮"了事）
  X9  失败文案里不再出现 vrpathreg / 删掉 / 关掉 SteamVR / 手动

用法：
  python qa_vrpath_v189_test.py     # 全部通过时 exit 0
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

import qa_overlay_test as Q  # 复用伪运行时夹具；import 时已注入 fake openvr

V = Q.V

CHECKS = []


def ck(cond, msg):
    ok = bool(cond)
    CHECKS.append((ok, msg))
    print(("  [PASS] " if ok else "  [FAIL] ") + msg)
    return ok


def _tmpdir(tag):
    return tempfile.mkdtemp(prefix="v189_%s_" % tag)


def _touch(path, data=b""):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


# --------------------------------------------------------------------- X1 / X2
def case_X1():
    print("\nX1 _steam_layout_from_exe：从真进程路径反推布局")
    got = V._steam_layout_from_exe(
        r"C:\steam\steamapps\common\SteamVR\bin\win64\vrserver.exe")
    ck(got[0] == r"C:\steam\steamapps\common\SteamVR",
       "SteamVR 目录 = C:\\steam\\steamapps\\common\\SteamVR（实际 %r）" % (got[0],))
    ck(got[1] == r"C:\steam", "Steam 根 = C:\\steam（实际 %r）" % (got[1],))

    # 库在别的盘也一样
    got2 = V._steam_layout_from_exe(
        r"D:\SteamLibrary\steamapps\common\SteamVR\bin\win64\vrserver.exe")
    ck(got2 == (r"D:\SteamLibrary\steamapps\common\SteamVR", r"D:\SteamLibrary"),
       "非标准库 D:\\SteamLibrary 也能反推（实际 %r）" % (got2,))

    for bad in ("", None, "  ", r"C:\Windows\System32\notepad.exe",
                r"C:\steam\steamapps\common\SteamVR\bin\win64\other.exe",
                r"vrserver.exe"):
        r = V._steam_layout_from_exe(bad)
        ck(r == ("", ""), "乱路径 %r → (\"\", \"\")（实际 %r）" % (bad, r))


def case_X2():
    print("\nX2 _steam_layout_from_exe：拒绝「像但不对」的布局")
    for bad in (
        r"C:\steam\common\SteamVR\bin\win64\vrserver.exe",            # 少 steamapps
        r"C:\steam\steamapps\common\OtherVR\bin\win64\vrserver.exe",  # 不是 SteamVR
        r"C:\steam\SteamVR\bin\win64\vrserver.exe",                   # 不成层级
    ):
        r = V._steam_layout_from_exe(bad)
        ck(r == ("", ""), "拒绝 %s" % bad)


# --------------------------------------------------------------------- X3
def case_X3():
    print("\nX3 _dir_writable：不存在 / 非法路径一律 False，真目录 True")
    tmp = _tmpdir("writable")
    try:
        missing = os.path.join(tmp, "no_such_dir")
        ck(V._dir_writable(missing) is False, "不存在的目录 → False")
        ck(V._dir_writable("") is False, "空串 → False")
        ck(V._dir_writable("   ") is False, "纯空白 → False")
        ck(V._dir_writable(None) is False, "None → False")
        ck(V._dir_writable(_touch(os.path.join(tmp, "a_file"))) is False,
           "指向文件（不是目录）→ False")
        real = os.path.join(tmp, "real_dir")
        os.makedirs(real, exist_ok=True)
        ck(V._dir_writable(real) is True, "真实可写目录 → True")
        ck(V._dir_writable(real) is True, "重复调用仍是 True（探测文件已清掉）")
        ck([n for n in os.listdir(real) if n.startswith(".xf_wtest_")] == [],
           "探测文件没有留在目录里")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- X4 / X5
def case_X4():
    print("\nX4 vrpath_registry_files：含当前 LOCALAPPDATA，且「存在的排前面」")
    tmp = _tmpdir("vrfiles")
    old = os.environ.get("LOCALAPPDATA")
    try:
        fake_local = os.path.join(tmp, "LocalAppData")
        os.environ["LOCALAPPDATA"] = fake_local
        cur = V.vrpath_registry_file()
        ck(os.path.normpath(cur) == os.path.normpath(
            os.path.join(fake_local, "openvr", "openvrpaths.vrpath")),
           "vrpath_registry_file() 跟随 LOCALAPPDATA（%r）" % (cur,))

        # (a) 当前那份不存在时也要被列出
        files = V.vrpath_registry_files()
        ck(any(os.path.normpath(p) == os.path.normpath(cur) for p in files),
           "列表包含当前 %LOCALAPPDATA% 那份")
        ck(len(files) == len({p.lower() for p in files}), "列表已去重")

        # (b) 让它存在 → 必须排第一（存在的排前面）
        _touch(cur, b'{"runtime": []}')
        files2 = V.vrpath_registry_files()
        ck(os.path.normpath(files2[0]) == os.path.normpath(cur),
           "存在的那份排在最前（实际 %r）" % (files2[0],))
        isfile = [os.path.isfile(p) for p in files2]
        ck(isfile == sorted(isfile, reverse=True),
           "排序满足：存在的全部排在不存在的前面")
    finally:
        if old is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = old
        shutil.rmtree(tmp, ignore_errors=True)


def case_X5():
    print("\nX5 vrpath_registry_files：用户目录不可读/不存在时也绝不抛异常")
    tmp = _tmpdir("vrfiles_bad")
    saved = (os.environ.get("LOCALAPPDATA"), os.environ.get("USERPROFILE"),
             os.environ.get("SystemDrive"))
    try:
        os.environ["LOCALAPPDATA"] = os.path.join(tmp, "nope", "Local")
        os.environ["USERPROFILE"] = os.path.join(tmp, "nope", "Profile")
        os.environ["SystemDrive"] = "Q:"          # 不存在的盘 → listdir 必失败
        r = V.vrpath_registry_files()
        ck(isinstance(r, list) and len(r) >= 1,
           "仍返回列表（%d 项），未抛异常" % len(r))
    finally:
        for k, v in zip(("LOCALAPPDATA", "USERPROFILE", "SystemDrive"), saved):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- X6
def case_X6():
    print("\nX6 _vrpath_candidates：首选运行中 vrserver.exe 的真实布局")
    tmp = _tmpdir("cands")
    svr_exe = _touch(os.path.join(tmp, "Steam", "steamapps", "common",
                                  "SteamVR", "bin", "win64", "vrserver.exe"))
    saved = (V.vrserver_exe_path, V._steam_install_root)
    V.vrserver_exe_path = lambda: svr_exe
    V._steam_install_root = lambda: os.path.join(tmp, "Steam")
    try:
        cands = V._vrpath_candidates({"external_drivers": ["D:/drivers/"]})
        ck(len(cands) >= 1, "生成至少 1 个候选（%d）" % len(cands))
        c0 = cands[0] if cands else {}
        sv_dir = os.path.join(tmp, "Steam", "steamapps", "common", "SteamVR")
        ck(os.path.normpath(c0.get("runtime", [""])[0]) == os.path.normpath(sv_dir),
           "候选 1 的 runtime 来自真进程路径（%r）" % (c0.get("runtime"),))
        ck(os.path.normpath(c0.get("config", [""])[0]) ==
           os.path.normpath(os.path.join(tmp, "Steam", "config")),
           "config 落在 Steam 安装根（%r）" % (c0.get("config"),))
        ck(os.path.normpath(c0.get("log", [""])[0]) ==
           os.path.normpath(os.path.join(tmp, "Steam", "logs")),
           "log 落在 Steam 安装根（%r）" % (c0.get("log"),))
        ck(V._dir_writable(c0.get("config", [""])[0]) is True,
           "候选 config 目录**真能写**（不只是存在）")
        ck(V._dir_writable(c0.get("log", [""])[0]) is True,
           "候选 log 目录**真能写**（不只是存在）")
        ck(c0.get("external_drivers") == ["D:/drivers/"],
           "external_drivers 原样保留")
        ck(c0.get("jsonid") == "vrpathreg" and c0.get("version") == 1,
           "jsonid=vrpathreg / version=1")
        ck(os.path.normpath(c0.get("runtime", ["x"])[0]).lower().endswith(
            os.path.join("steamapps", "common", "steamvr")),
           "runtime 指向真实的 steamapps\\common\\SteamVR")
        # 去重键是 (runtime, config)：同一个 runtime 允许有两种 config 布局，
        # 但完全相同的 (runtime, config) 组合不能重复产出。
        keys = [(os.path.normpath(x["runtime"][0]).lower(),
                 os.path.normpath(x["config"][0]).lower()) for x in cands]
        ck(len(keys) == len(set(keys)), "候选按 (runtime, config) 去重")

        # 回归：vrserver 没在跑时（路径为空）绝不能凭空造出 runtime="."
        V.vrserver_exe_path = lambda: ""
        try:
            cands2 = V._vrpath_candidates({})
        finally:
            V.vrserver_exe_path = lambda: svr_exe
        names = [os.path.basename(os.path.normpath(x["runtime"][0])).lower()
                 for x in cands2]
        ck(all(n == "steamvr" for n in names),
           "空路径不产生「runtime=当前目录」的假候选（%r）" % (names,))
    finally:
        (V.vrserver_exe_path, V._steam_install_root) = saved
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- X7
def case_X7():
    print("\nX7 _read_vrpath_json / _write_vrpath：坏 JSON 不抛，写盘备份 .bak")
    tmp = _tmpdir("write")
    try:
        p = os.path.join(tmp, "openvr", "openvrpaths.vrpath")
        _touch(p, b"not a json at all {{{")
        ck(Q.V.VROverlayManager._read_vrpath_json(p) == {},
           "坏 JSON → {}（不抛异常）")
        ck(Q.V.VROverlayManager._read_vrpath_json(os.path.join(tmp, "no.json")) == {},
           "文件不存在 → {}")

        mgr = Q.make_manager()
        cfg = {"runtime": ["C:\\a\\"], "config": ["C:\\b\\"], "log": ["C:\\c\\"],
               "external_drivers": None, "jsonid": "vrpathreg", "version": 1}
        okw, why = mgr._write_vrpath(p, cfg)
        ck(okw is True and why == "", "写盘成功（%r）" % (why,))
        with open(p, encoding="utf-8") as f:
            back = json.load(f)
        ck(back.get("runtime") == ["C:\\a\\"], "内容已原子替换")
        ck(os.path.isfile(p + ".bak"), "写了 .bak 备份")
        bak_txt = open(p + ".bak", encoding="utf-8").read()
        ck("not a json" in bak_txt, ".bak 保留的是**原始**内容")

        # 再写一次：.bak 不能被新内容覆盖
        mgr._write_vrpath(p, dict(cfg, version=2))
        ck("not a json" in open(p + ".bak", encoding="utf-8").read(),
           "已存在的 .bak 不被覆盖")
        ck(not os.path.exists(p + ".tmp"), "没有残留 .tmp")

        # 写不了时返回 (False, 原因) 且不抛
        blocker = _touch(os.path.join(tmp, "blocker"))
        okb, whyb = mgr._write_vrpath(os.path.join(blocker, "x", "y.vrpath"), cfg)
        ck(okb is False and isinstance(whyb, str) and whyb != "",
           "不可写路径 → (False, 原因)（%r）" % (whyb,))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- X8
def case_X8():
    print("\nX8 闭环自修复：第一次报路径损坏 → 自动改写 → 第二次 init 成功")
    tmp = _tmpdir("loop")
    try:
        vrpath = os.path.join(tmp, "openvrpaths.vrpath")
        _touch(vrpath, json.dumps({
            "runtime": ["C:\\GONE\\steamapps\\common\\SteamVR\\"],
            "config": ["C:\\GONE\\config\\"], "log": ["C:\\GONE\\logs\\"],
            "jsonid": "vrpathreg", "version": 1,
        }).encode("utf-8"))
        cand = {
            "runtime": ["C:\\steam\\steamapps\\common\\SteamVR\\"],
            "config": ["C:\\steam\\config\\"], "log": ["C:\\steam\\logs\\"],
            "external_drivers": None, "jsonid": "vrpathreg", "version": 1,
        }
        saved = (V.vrpath_registry_files, V._vrpath_candidates)
        V.vrpath_registry_files = lambda: [vrpath]
        V._vrpath_candidates = lambda cfg=None: [cand]

        rt = Q.use_runtime(Q.FakeRuntime("v189loop"))
        mgr = Q.make_manager(rt)
        calls = {"n": 0}
        err_line = ("Background（VRCT配方·无参数）: " + V.VRPATH_ERR_PREFIX
                    + "SteamVR 日志路径未配置")

        def _fake_run():
            calls["n"] += 1
            if calls["n"] == 1:
                return False, [err_line]
            return True, []

        mgr._run_all_init_modes_locked = _fake_run
        try:
            ok, err = mgr._init_runtime_locked()
            ck(ok is True, "_init_runtime_locked() 返回 True（err=%r）" % (err,))
            ck(err == "", "成功时 err 为空串（%r）" % (err,))
            ck(calls["n"] == 2,
               "init 总共只跑 2 次（1 次诊断 + 1 次修复后验证，实际 %d）"
               % calls["n"])
            ck(Q.logs_contain(mgr, "闭环试错"), "日志点明走了闭环试错")
            ck(Q.logs_contain(mgr, "候选方案 1 个"), "日志给出候选数量")
            ck(Q.logs_contain(mgr, "自动修复后 SteamVR 初始化成功"),
               "日志记录了「修复后成功」")
            with open(vrpath, encoding="utf-8") as f:
                written = json.load(f)
            ck(written.get("runtime") == cand["runtime"],
               "候选配置已真的写进 vrpath（%r）" % (written.get("runtime"),))
            ck(os.path.isfile(vrpath + ".bak"), "原文件已备份 .bak")

            # 候选为 0 个时：不许崩，且文案里没有手动步骤
            V._vrpath_candidates = lambda cfg=None: []
            calls["n"] = 0
            mgr2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v189loop2")))
            mgr2._run_all_init_modes_locked = _fake_run
            ok2, err2 = mgr2._init_runtime_locked()
            ck(ok2 is False, "无候选时返回 False")
            ck(isinstance(err2, str) and err2 != "", "仍给出可读错误文案")
        finally:
            (V.vrpath_registry_files, V._vrpath_candidates) = saved
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- X9
def case_X9():
    print("\nX9 文案：不再让用户删文件 / 跑工具 / 手动诊断")
    hint = V.VRPATH_FIX_HINT
    for bad in ("vrpathreg", "删掉", "删除", "关掉 SteamVR", "双击", "手动",
                "openvrpaths", "AppData"):
        ck(bad not in hint, "VRPATH_FIX_HINT 不含 %r" % (bad,))
    ck("不需要" in hint, "明确告诉用户「不需要」动手")
    ck("自动" in hint, "说明程序会自动处理")
    lines = hint.splitlines()
    ck(all(len(ln) <= 50 for ln in lines),
       "每行 ≤ 50 显示宽度（最长 %d）" % max(len(ln) for ln in lines))

    # 源码里也不许再出现"手动处理"指引
    src = open(os.path.join(Q._TARGET, "vr_overlay.py"), encoding="utf-8").read()
    body = src.split("def _init_runtime_locked(self):", 1)[1].split(
        "\n    def ", 1)[0]
    for bad in ("vrpathreg", "删掉", "关掉 SteamVR"):
        ck(bad not in body, "_init_runtime_locked 里不含 %r" % (bad,))
    ck("_vrpath_candidates(" in body, "改用了候选生成")
    ck("self._write_vrpath(" in body, "改用了原子写回")


# --------------------------------------------------------------------- X10
def case_X10():
    print("\nX10 _vrpath_needs_repair：健康 → False，坏/缺 → True（P0 的安全闸门）")
    tmp = _tmpdir("needsrepair")
    try:
        sv = os.path.join(tmp, "Steam", "steamapps", "common", "SteamVR")
        cfg = os.path.join(tmp, "Steam", "config")
        log = os.path.join(tmp, "Steam", "logs")
        for d in (sv, cfg, log):
            os.makedirs(d, exist_ok=True)

        healthy = os.path.join(tmp, "healthy.vrpath")
        _touch(healthy, json.dumps({
            "runtime": [sv + os.sep], "config": [cfg + os.sep],
            "log": [log + os.sep], "external_drivers": None,
            "jsonid": "vrpathreg", "version": 1,
        }).encode("utf-8"))
        ck(V._vrpath_needs_repair(healthy) is False,
           "三项都存在且可写 → False（健康，不许碰）")

        # log 目录不存在 → True
        nolog = os.path.join(tmp, "nolog.vrpath")
        _touch(nolog, json.dumps({
            "runtime": [sv + os.sep], "config": [cfg + os.sep],
            "log": [os.path.join(tmp, "NO_SUCH_LOGS") + os.sep],
        }).encode("utf-8"))
        ck(V._vrpath_needs_repair(nolog) is True, "log 目录不存在 → True")

        # 坏 JSON → True
        bad = os.path.join(tmp, "bad.vrpath")
        _touch(bad, b"{ this is not json")
        ck(V._vrpath_needs_repair(bad) is True, "坏 JSON → True")

        # 文件不存在 → True（值得建）
        ck(V._vrpath_needs_repair(os.path.join(tmp, "absent.vrpath")) is True,
           "文件不存在 → True")

        # 空列表 / 非 dict → True
        empty = os.path.join(tmp, "empty.vrpath")
        _touch(empty, b'{"runtime": [], "config": [], "log": []}')
        ck(V._vrpath_needs_repair(empty) is True, "三项为空 → True")
        arr = os.path.join(tmp, "arr.vrpath")
        _touch(arr, b'[1, 2, 3]')
        ck(V._vrpath_needs_repair(arr) is True, "不是 JSON 对象 → True")
        ck(V._vrpath_needs_repair("") is True, "空路径 → True（交给写盘环节判）")

        # runtime 只要求存在、不要求可写：Program Files 下的 SteamVR 不能被
        # 判成"损坏"，否则这个保护形同虚设（源码锚点）。
        src = open(os.path.join(Q._TARGET, "vr_overlay.py"), encoding="utf-8").read()
        fn = src.split("def _vrpath_needs_repair(path) -> bool:", 1)[1].split(
            "\ndef ", 1)[0]
        ck('key in ("config", "log") and not _dir_writable(d)' in fn,
           "只有 config/log 判可写；runtime 只判存在（不误判 Program Files）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- X11
def case_X11():
    print("\nX11 闭环修复：健康的那份 vrpath 绝不被覆盖（P0）")
    tmp = _tmpdir("healthy_skip")
    try:
        sv = os.path.join(tmp, "Good", "steamapps", "common", "SteamVR")
        cfg = os.path.join(tmp, "Good", "config")
        log = os.path.join(tmp, "Good", "logs")
        for d in (sv, cfg, log):
            os.makedirs(d, exist_ok=True)

        # A = 健康（别人/别的账户正在用的那份）
        a = os.path.join(tmp, "acctA", "openvrpaths.vrpath")
        _touch(a, json.dumps({
            "runtime": [sv + os.sep], "config": [cfg + os.sep],
            "log": [log + os.sep], "external_drivers": ["KEEP_ME"],
            "jsonid": "vrpathreg", "version": 1,
        }).encode("utf-8"))
        # B = 坏（路径全不存在）
        b = os.path.join(tmp, "acctB", "openvrpaths.vrpath")
        _touch(b, json.dumps({
            "runtime": [os.path.join(tmp, "GONE", "SteamVR") + os.sep],
            "config": [os.path.join(tmp, "GONE", "config") + os.sep],
            "log": [os.path.join(tmp, "GONE", "logs") + os.sep],
        }).encode("utf-8"))
        before_a = open(a, "rb").read()
        before_b = open(b, "rb").read()

        cand = {
            "runtime": [sv + os.sep], "config": [cfg + os.sep],
            "log": [log + os.sep], "external_drivers": None,
            "jsonid": "vrpathreg", "version": 1,
        }
        saved = (V.vrpath_registry_files, V._vrpath_candidates)
        V.vrpath_registry_files = lambda: [a, b]
        V._vrpath_candidates = lambda cfg=None: [cand]
        calls = {"n": 0}
        err_line = "Background: " + V.VRPATH_ERR_PREFIX + "SteamVR 日志路径未配置"

        def _fake_run():
            calls["n"] += 1
            if calls["n"] == 1:
                return False, [err_line]
            return True, []

        rt = Q.use_runtime(Q.FakeRuntime("v189skip"))
        mgr = Q.make_manager(rt)
        mgr._run_all_init_modes_locked = _fake_run
        try:
            ok, err = mgr._init_runtime_locked()
            ck(ok is True, "最终 init 成功（err=%r）" % (err,))
            ck(calls["n"] == 2, "init 只跑 2 次（实际 %d）" % calls["n"])
            ck(open(a, "rb").read() == before_a,
               "健康文件 A 的内容**逐字节未变**（没被为了修 B 而覆盖）")
            ck(open(b, "rb").read() != before_b, "坏文件 B 确实被重写了")
            with open(b, encoding="utf-8") as f:
                bw = json.load(f)
            ck(os.path.normpath(bw["runtime"][0]).lower() ==
               os.path.normpath(sv).lower(), "B 的 runtime 已指向真实 SteamVR")
            ck(Q.logs_contain(mgr, "跳过健康的 vrpath"),
               "日志明确记录「跳过健康的 vrpath」")
            ck(not os.path.exists(a + ".bak"),
               "被跳过的 A 连 .bak 都没生成（完全没碰）")
        finally:
            (V.vrpath_registry_files, V._vrpath_candidates) = saved
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- X12
def case_X12():
    print("\nX12 每份 runtime 产出两种 config/log 布局（P1：注册表残留旧盘也能修）")
    tmp = _tmpdir("dual")
    lib = os.path.join(tmp, "Lib")
    sv = os.path.join(lib, "steamapps", "common", "SteamVR")
    inst = os.path.join(tmp, "Steam")
    os.makedirs(sv, exist_ok=True)
    os.makedirs(inst, exist_ok=True)
    saved = (V._steam_layout_from_exe, V._steam_install_root,
             V.vrserver_exe_path, V._steam_root_candidates)
    V._steam_layout_from_exe = lambda p: (sv, lib)      # 真进程在库根下
    V._steam_install_root = lambda: inst               # 注册表说安装根在别处
    V._steam_root_candidates = lambda cfg: []
    V.vrserver_exe_path = lambda: os.path.join(sv, "bin", "win64", "vrserver.exe")
    try:
        cands = V._vrpath_candidates({})
        configs = [os.path.normpath(c["config"][0]).lower() for c in cands]
        want_a = os.path.normpath(os.path.join(inst, "config")).lower()
        want_b = os.path.normpath(os.path.join(lib, "config")).lower()
        ck(want_a in configs, "布局 A（注册表安装根 %s）出现" % want_a)
        ck(want_b in configs, "布局 B（SteamVR 所在根 %s）出现" % want_b)
        ck(len(configs) == len(set(configs)), "候选 config 互不重复")
        rts = {os.path.normpath(c["runtime"][0]).lower() for c in cands}
        ck(rts == {os.path.normpath(sv).lower()},
           "两种布局共用同一个真实 runtime（%r）" % (rts,))
        ck(len(cands) == 2, "恰好 2 份候选（实际 %d）" % len(cands))
        for c in cands:
            ck(V._dir_writable(c["config"][0]) is True,
               "config 可真写：%s" % (c["config"][0],))
    finally:
        (V._steam_layout_from_exe, V._steam_install_root,
         V.vrserver_exe_path, V._steam_root_candidates) = saved
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------- X13
def case_X13():
    print("\nX13 失败文案用**实测**次数，且不含任何手动指引（P2）")
    err_line = "Background: " + V.VRPATH_ERR_PREFIX + "SteamVR 日志路径未配置"
    tmp = _tmpdir("msg")
    try:
        sv = os.path.join(tmp, "Steam", "steamapps", "common", "SteamVR")
        cfg = os.path.join(tmp, "Steam", "config")
        log = os.path.join(tmp, "Steam", "logs")
        for d in (sv, cfg, log):
            os.makedirs(d, exist_ok=True)
        vp = os.path.join(tmp, "openvrpaths.vrpath")
        _touch(vp, json.dumps({"runtime": [], "config": [], "log": []}).encode())
        cand = {"runtime": [sv + os.sep], "config": [cfg + os.sep],
                "log": [log + os.sep], "external_drivers": None,
                "jsonid": "vrpathreg", "version": 1}
        saved = (V.vrpath_registry_files, V._vrpath_candidates)
        V.vrpath_registry_files = lambda: [vp]
        V._vrpath_candidates = lambda cfg=None: [cand]
        try:
            mgr = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v189msg1")))
            mgr._run_all_init_modes_locked = lambda: (False, [err_line])
            ok, msg = mgr._init_runtime_locked()
            ck(ok is False, "失败时返回 False")
            ck("已自动尝试 1 种修复方案" in msg,
               "文案写出**真实**尝试次数 1（%r）" % (msg.splitlines()[0],))
            ck("已尝试自动修复但仍不行" not in msg,
               "不再出现旧的硬编码「已尝试自动修复但仍不行」")
            for bad in ("删", "vrpathreg", "AppData", "关掉 SteamVR"):
                ck(bad not in msg, "失败文案不含 %r" % (bad,))

            # tried == 0：一个候选都推不出来
            V._vrpath_candidates = lambda cfg=None: []
            mgr2 = Q.make_manager(Q.use_runtime(Q.FakeRuntime("v189msg2")))
            mgr2._run_all_init_modes_locked = lambda: (False, [err_line])
            ok2, msg2 = mgr2._init_runtime_locked()
            ck(ok2 is False, "(tried=0) 返回 False")
            ck("未能从本机推断出可用的 SteamVR 路径" in msg2,
               "(tried=0) 文案说明推不出可用路径（%r）" % (msg2.splitlines()[0],))
            ck("已自动尝试 0 种" not in msg2, "(tried=0) 不会写成「尝试 0 种」")
            for bad in ("删", "vrpathreg"):
                ck(bad not in msg2, "(tried=0) 文案不含 %r" % (bad,))
        finally:
            (V.vrpath_registry_files, V._vrpath_candidates) = saved
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


CASES = (
    ("X1", case_X1), ("X2", case_X2), ("X3", case_X3), ("X4", case_X4),
    ("X5", case_X5), ("X6", case_X6), ("X7", case_X7), ("X8", case_X8),
    ("X9", case_X9), ("X10", case_X10), ("X11", case_X11),
    ("X12", case_X12), ("X13", case_X13),
)


def main():
    print("=" * 74)
    print("v1.89 SteamVR 路径配置 · 闭环自修复证明式回测（伪 OpenVR，无真机依赖）")
    print("=" * 74)
    print("被测文件: %s" % os.path.join(Q._TARGET, "vr_overlay.py"))
    for name, fn in CASES:
        before = len(CHECKS)
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            CHECKS.append((False, "%s 抛异常：%s" % (name, e)))
        if not all(ok for ok, _ in CHECKS[before:]):
            print("  ^^ 用例 %s 存在 FAIL" % name)
    passed = sum(1 for ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    print()
    print("=" * 74)
    print("汇总: 共 %d 条断言 ｜ PASS %d ｜ FAIL %d" % (len(CHECKS), passed, failed))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
