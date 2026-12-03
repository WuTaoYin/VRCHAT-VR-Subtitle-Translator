# -*- coding: utf-8 -*-
"""v1.88「字幕不显示」修复 · 证明式测试（伪 OpenVR，无需真机）。

背景（为什么会新增这个文件）：
  qa_overlay_test.py 的 12 条主用例 + 17 个变异体是历史基线，**不要改它**
  （它的 mtime 一直早于业务改动，是「测试没被改来迁就实现」的证据）。
  但 v1.88 在 _do_one_rebuild() 里加了 _safe_shutdown_locked()，它会顺手直接
  销毁主/副 handle，于是 T11 原本用来区分 M13/M14 的差异被抹平了 ——
  变异测试从 17/17 变成 15/17。功能没变弱，是**断言灵敏度下降**，
  所以这里补一组独立的、直接钉住实现的用例把灵敏度找回来。

覆盖的修复点：
  R1  重建(_do_one_rebuild) 必须整会话 openvr.shutdown()（释放 200 块）
  R2  没有 shutdown 就不许把 _push_count 假刷新；有 shutdown 才归零
  R3  createOverlay 返回 handle=0 → start() 判失败并清理
  R4  首帧纹理上传失败 → start() 判失败（不再假装「已连接」）
  R5  showOverlay 抛异常 → start() 判失败
  R6  isOverlayVisible=False（没戴头显）→ 仍判成功，不能误伤
  R7  _cleanup_stale_overlay_locked() 自身在 findOverlay 失效时直接销毁两个 handle
      —— 补回 M13/M14 的覆盖
  R8  try_fix_vrpath() 的 config/log 落在 Steam 安装根、runtime 落在 SteamVR 根
      + 备份 + 保留 external_drivers + 写回可解析

用法：
  python qa_vr_rebuild_fix_test.py              # 跑全部
  python qa_vr_rebuild_fix_test.py --mutate     # 变异自测：改坏实现后对应用例必须 FAIL
  python qa_vr_rebuild_fix_test.py --child R1   # 内部用：只跑一个用例
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import qa_overlay_test as Q  # 复用伪运行时夹具；import 时已注入 fake openvr

V = Q.V
_openvr_mod = sys.modules["openvr"]
_SHUTDOWN = {"n": 0}


def _counting_shutdown():
    _SHUTDOWN["n"] += 1


_openvr_mod.shutdown = _counting_shutdown

CHECKS = []


def ck(cond, msg):
    ok = bool(cond)
    CHECKS.append((ok, msg))
    print(("  [PASS] " if ok else "  [FAIL] ") + msg)
    return ok


def _fresh(tag):
    rt = Q.use_runtime(Q.FakeRuntime(tag))
    mgr = Q.make_manager(rt)
    return rt, mgr


def _safe_stop(mgr):
    try:
        mgr._stop_watchdog()
    except Exception:
        pass


# --------------------------------------------------------------------- R1
def case_R1():
    print("\nR1 重建必须整会话 shutdown（释放共享内存块）")
    rt, mgr = _fresh("r1")
    ok, err = mgr.start()
    ck(ok is True, "首轮 start() 成功（err=%r）" % (err,))
    ck(mgr._we_initialized is True, "start() 后 _we_initialized=True")

    n0 = _SHUTDOWN["n"]
    mgr._active = False                 # 复现 watchdog 重建入口状态
    rebuilt = mgr._do_one_rebuild()
    ck(_SHUTDOWN["n"] > n0,
       "_do_one_rebuild() 真的调用了 openvr.shutdown()（%d → %d）"
       % (n0, _SHUTDOWN["n"]))
    ck(rebuilt is True, "重建成功")
    ck(mgr._session_released is False, "start() 已一次性消费释放标记")
    ck(rt.outstanding() == 1, "重建后存活 handle 恒为 1（无泄漏）")
    # 源码锚点：防止有人把这一行"优化"掉
    src = open(os.path.join(Q._TARGET, "vr_overlay.py"), encoding="utf-8").read()
    body = src.split("def _do_one_rebuild(self) -> bool:", 1)[1].split(
        "\n    def ", 1)[0]
    ck("self._safe_shutdown_locked()" in body,
       "_do_one_rebuild 函数体里保留了 _safe_shutdown_locked()")
    _safe_stop(mgr)

    # 单独钉住「shutdown 会置释放标记」：否则 start() 永远看不到它，
    # 计数会一直被当成"没释放"而保留旧值。
    _rt3, mgr3 = _fresh("r1c")
    mgr3.start()
    mgr3._session_released = False
    released3 = mgr3._safe_shutdown_locked()
    ck(released3 is True, "正常 shutdown 时 _safe_shutdown_locked() 返回 True")
    ck(mgr3._session_released is True,
       "_safe_shutdown_locked() 会标记整会话已释放")
    _safe_stop(mgr3)


# --------------------------------------------------------------------- R2
def case_R2():
    print("\nR2 块预算计数不许假刷新")
    # (a) 没 shutdown 直接 start → 保留旧计数
    rt, mgr = _fresh("r2a")
    ok, _ = mgr.start()
    ck(ok is True, "(a) 首轮 start 成功")
    mgr._active = False
    mgr._push_count = 120
    mgr._session_released = False
    mgr._we_initialized = True
    ok2, _ = mgr.start()
    ck(ok2 is True, "(a) 二次 start 成功")
    ck(120 <= mgr._push_count <= 123,
       "(a) 未释放会话 → _push_count 保留旧值 %d（不是 0）" % mgr._push_count)
    _safe_stop(mgr)

    # (b) 已 shutdown → 计数真归零（首帧会推 1 次，故 <=3）
    rt2, mgr2 = _fresh("r2b")
    ok, _ = mgr2.start()
    mgr2._active = False
    mgr2._push_count = 120
    mgr2._session_released = True
    mgr2._we_initialized = True
    mgr2.start()
    ck(mgr2._push_count <= 3,
       "(b) 已释放会话 → _push_count 真归零（现值 %d）" % mgr2._push_count)
    ck(mgr2._session_released is False, "(b) 释放标记已消费")
    _safe_stop(mgr2)


# --------------------------------------------------------------------- R3
def case_R3():
    print("\nR3 createOverlay 返回 handle=0 必须判启动失败")
    rt, mgr = _fresh("r3")
    orig = Q.FakeOverlay.createOverlay
    Q.FakeOverlay.createOverlay = lambda self, k, n: 0
    try:
        ok, err = mgr.start()
        ck(ok is False, "start() 返回 False")
        ck("handle=0" in str(err), "错误信息点明无效句柄：%r" % (err,))
        ck(mgr._active is False, "_active 未被置 True")
        ck(rt.outstanding() == 0, "没有留下半初始化 handle")
        ck(mgr._session_released is True,
           "走外层 except 的 _safe_shutdown_locked() 统一清理路径")
    finally:
        Q.FakeOverlay.createOverlay = orig
        _safe_stop(mgr)


# --------------------------------------------------------------------- R4
def case_R4():
    print("\nR4 首帧纹理上传失败必须判启动失败（不再假装已连接）")
    rt, mgr = _fresh("r4")
    rt.raw_fail_mode = "raise"      # setOverlayRaw 抛 201 blocks 形态异常
    rt.file_fail_mode = True        # 文件兜底也失败
    ok, err = mgr.start()
    ck(ok is False, "start() 返回 False（原来会返回 True 并弹「已连接」）")
    ck(mgr._active is False, "_active 未被置 True")
    ck(Q.logs_contain(mgr, "首帧纹理上传失败"), "留了明确失败日志")
    ck(rt.outstanding() == 0, "失败后 overlay 已清理")
    _safe_stop(mgr)


# --------------------------------------------------------------------- R5 / R6
def case_R5():
    print("\nR5 showOverlay 抛异常必须判启动失败")
    rt, mgr = _fresh("r5")
    orig = Q.FakeOverlay.showOverlay

    def _boom(self, h):
        raise RuntimeError("showOverlay boom")

    Q.FakeOverlay.showOverlay = _boom
    try:
        ok, err = mgr.start()
        ck(ok is False, "start() 返回 False")
        ck(mgr._visible is False, "_visible=False")
        ck(rt.outstanding() == 0, "失败后 overlay 已清理")
    finally:
        Q.FakeOverlay.showOverlay = orig
        _safe_stop(mgr)


def case_R6():
    print("\nR6 isOverlayVisible=False（没戴头显）不能误判为硬失败")
    rt, mgr = _fresh("r6")
    rt.visible = False
    ok, err = mgr.start()
    ck(ok is True, "start() 仍成功（err=%r）" % (err,))
    ck(Q.logs_contain(mgr, "isOverlayVisible=False"),
       "只留诊断日志，不拆建")
    _safe_stop(mgr)


# --------------------------------------------------------------------- R7
def case_R7():
    print("\nR7 清理函数自身在 findOverlay 失效时直接销毁两个 handle（补 M13/M14）")
    rt = Q.use_runtime(Q.FakeRuntime("r7"))
    rt.find_returns_zero = True
    mgr = Q.make_manager(rt)
    mgr._overlay = Q.FakeOverlay(rt)
    h1 = rt.create_overlay(mgr._key)
    h2 = rt.create_overlay(mgr._key + ".2")
    mgr._handle, mgr._handle2 = h1, h2
    ck(rt.outstanding() == 2, "预置主+副 2 个 handle")
    mgr._cleanup_stale_overlay_locked()
    ck(rt.is_alive(h1) is False, "主 handle 被直接销毁（不依赖 findOverlay）")
    ck(rt.is_alive(h2) is False, "副 handle 被直接销毁（不依赖 findOverlay）")
    ck(rt.outstanding() == 0, "无残留 handle")
    ck(mgr._handle is None and mgr._handle2 is None, "引用已置空")


# --------------------------------------------------------------------- R8
def case_R8():
    print("\nR8 try_fix_vrpath：config/log 用 Steam 安装根、runtime 用 SteamVR 根")
    tmp = tempfile.mkdtemp(prefix="vrpath_fix_")
    install_root = os.path.join(tmp, "SteamInstall")
    svr_root = os.path.join(tmp, "SteamLibrary")
    os.makedirs(os.path.join(install_root, "config"), exist_ok=True)
    os.makedirs(os.path.join(install_root, "logs"), exist_ok=True)
    os.makedirs(os.path.join(svr_root, "steamapps", "common", "SteamVR"),
                exist_ok=True)

    vrpath = os.path.join(tmp, "openvrpaths.vrpath")
    with open(vrpath, "w", encoding="utf-8") as f:
        json.dump({
            "config": [os.path.join(tmp, "GONE", "config")],
            "log": [os.path.join(tmp, "GONE", "logs")],
            "runtime": [os.path.join(tmp, "GONE", "steamapps", "common", "SteamVR")],
            "external_drivers": ["D:/drivers/"],
            "jsonid": "vrpathreg", "version": 1,
        }, f)

    saved = (V.vrpath_registry_file, V._steam_root_candidates,
             V._steam_install_root)
    V.vrpath_registry_file = lambda: vrpath
    V._steam_root_candidates = lambda cfg: [svr_root]
    V._steam_install_root = lambda: install_root
    try:
        fixed, detail = V.try_fix_vrpath()
        ck(fixed is True, "自动修复返回成功（%s）" % (detail,))
        with open(vrpath, encoding="utf-8") as f:
            cfg = json.load(f)
        ck(cfg["config"] and os.path.isdir(os.path.normpath(cfg["config"][0]))
           and os.path.normpath(cfg["config"][0]) ==
           os.path.normpath(os.path.join(install_root, "config")),
           "config 落在 Steam 安装根：%r" % (cfg.get("config"),))
        ck(os.path.normpath(cfg["log"][0]) ==
           os.path.normpath(os.path.join(install_root, "logs")),
           "log 落在 Steam 安装根：%r" % (cfg.get("log"),))
        ck(os.path.normpath(cfg["runtime"][0]) ==
           os.path.normpath(os.path.join(svr_root, "steamapps", "common", "SteamVR")),
           "runtime 落在 SteamVR 实际所在库：%r" % (cfg.get("runtime"),))
        ck(cfg.get("external_drivers") == ["D:/drivers/"], "external_drivers 原样保留")
        ck(cfg.get("jsonid") == "vrpathreg" and cfg.get("version") == 1,
           "jsonid / version 原样保留")
        ck(os.path.isfile(vrpath + ".bak"), "原文件已备份为 .bak")
        # 再修一次应判「不是路径问题」，且不能覆盖已有 .bak
        fixed2, _ = V.try_fix_vrpath()
        ck(fixed2 is False, "路径已有效时不重复改写")
    finally:
        (V.vrpath_registry_file, V._steam_root_candidates,
         V._steam_install_root) = saved
        shutil.rmtree(tmp, ignore_errors=True)


def case_R9():
    """独立复核 M2/M3：openvr.shutdown 卡住时绝不能继续 init / 归零计数。"""
    print("\nR9 openvr.shutdown 超时：不重建、不置释放标记、不归零块预算")
    rt, mgr = _fresh("r9")
    mgr.start()
    calls = {"start": 0}
    orig_start = mgr.start

    def _fake_start():
        calls["start"] += 1
        return True, ""

    mgr.start = _fake_start
    orig_shutdown = _openvr_mod.shutdown

    def _hang():
        time.sleep(2.0)          # > _safe_shutdown_locked 的 join(1.0)

    _openvr_mod.shutdown = _hang
    try:
        mgr._active = False
        mgr._push_count = 150
        mgr._session_released = True
        ret = mgr._do_one_rebuild()
        ck(ret is False, "会话未释放 → 本轮重建返回 False")
        ck(calls["start"] == 0,
           "超时后**没有**立刻 start()/init（避免与卡住的 vrclient 并发）")
        ck(mgr._session_released is False, "超时后释放标记保持 False")
        ck(mgr._push_count == 150, "块预算保留旧值 150（不许归零）")
        ck(Q.logs_contain(mgr, "尚未释放完成"), "留了可诊断的跳过日志")
    finally:
        _openvr_mod.shutdown = orig_shutdown
        mgr.start = orig_start
        _safe_stop(mgr)


def case_R10():
    """独立复核 S2：注册表残留的旧盘不能被当成 Steam 安装根。"""
    print("\nR10 _steam_install_root 必须认 steam.exe（拒绝只「目录存在」的残留根）")
    import types
    tmp = tempfile.mkdtemp(prefix="steamroot_")
    bad = os.path.join(tmp, "old_disk")
    good = os.path.join(tmp, "real_steam")
    os.makedirs(bad)
    os.makedirs(good)
    with open(os.path.join(good, "steam.exe"), "wb") as f:
        f.write(b"")
    fake = types.ModuleType("winreg")
    fake.HKEY_CURRENT_USER = 1
    fake.HKEY_LOCAL_MACHINE = 2

    class _K:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    state = {"val": bad}
    fake.OpenKey = lambda h, k: _K()
    fake.QueryValueEx = lambda k, n: (state["val"], 0)
    old = sys.modules.get("winreg")
    sys.modules["winreg"] = fake
    try:
        got = V._steam_install_root()
        ck(got == "", "目录存在但没有 steam.exe → 拒绝（返回空串）")
        state["val"] = good
        got2 = V._steam_install_root()
        ck(os.path.normpath(got2) == os.path.normpath(good),
           "只有带 steam.exe 的安装根才被采用")
    finally:
        if old is not None:
            sys.modules["winreg"] = old
        else:
            sys.modules.pop("winreg", None)
        shutil.rmtree(tmp, ignore_errors=True)


CASES = {
    "R1": case_R1, "R2": case_R2, "R3": case_R3, "R4": case_R4,
    "R5": case_R5, "R6": case_R6, "R7": case_R7, "R8": case_R8,
    "R9": case_R9, "R10": case_R10,
}

# 变异体：改坏实现后，对应用例必须 FAIL（证明断言不是摆设）
MUTANTS = (
    ("V1", "R1", "重建去掉整会话 shutdown",
     "            with self._lock:\n"
     "                released = self._safe_shutdown_locked()\n",
     "            with self._lock:\n"
     "                released = True  # MUTANT\n"),
    ("V2", "R9", "_safe_shutdown_locked 无条件标记已释放会话（超时也置 True）",
     "            self._session_released = released\n",
     "            self._session_released = True  # MUTANT\n"),
    ("V3", "R7", "M13：清理只靠 findOverlay，删掉直接销毁",
     "            for _h in (getattr(self, \"_handle\", None), getattr(self, \"_handle2\", None)):\n"
     "                if _h:\n"
     "                    try:\n"
     "                        self._log(f\"🧹 销毁旧叠层 handle={_h}\\n\")\n"
     "                        self._overlay.destroyOverlay(_h)\n"
     "                    except Exception:\n"
     "                        pass\n",
     "            pass  # MUTANT\n"),
    ("V4", "R4", "首帧上传失败退回「只记日志、假装成功」",
     "                    self._log(f\"❌ VR 字幕首帧纹理上传失败：{self._err_desc(e)}\\n\")\n"
     "                    raise\n",
     "                    self._log(f\"❌ VR 字幕首帧纹理上传失败：{self._err_desc(e)}\\n\")\n"),
    ("V5", "R2", "块预算无条件假刷新",
     "                if not _released:\n"
     "                    self._push_count = _pc_before_start\n",
     "                pass  # MUTANT\n"),
    ("V6", "R8", "config/log 又退回用 SteamVR 库根去拼",
     '    if "config" in problems:\n'
     '        changed["config"] = [os.path.join(install_root, "config") + os.sep]\n'
     '    if "log" in problems:\n'
     '        changed["log"] = [os.path.join(install_root, "logs") + os.sep]\n',
     '    if "config" in problems:\n'
     '        changed["config"] = [os.path.join(root, "config") + os.sep]\n'
     '    if "log" in problems:\n'
     '        changed["log"] = [os.path.join(root, "logs") + os.sep]\n'),
    ("V7", "R9", "shutdown 超时仍继续 init（与卡住的 vrclient 并发）",
     "            if not released:\n"
     "                # openvr.shutdown 超时：vrclient 仍被占用、共享内存块也没回收。\n",
     "            if False:  # MUTANT\n"
     "                # openvr.shutdown 超时：vrclient 仍被占用、共享内存块也没回收。\n"),
    ("V8", "R9", "box 没回报也当成已释放",
     '                    released = bool(box.get("done")) and not _t.is_alive()\n',
     "                    released = True  # MUTANT\n"),
)


def _run_one(name):
    CASES[name]()
    return all(ok for ok, _ in CHECKS)


def run_mutate():
    src_path = os.path.join(Q._HERE, "vr_overlay.py")
    src = open(src_path, encoding="utf-8").read()
    print("=" * 74)
    print("v1.88 修复 · 变异自测（改坏实现 → 对应用例必须 FAIL）")
    print("=" * 74)
    killed = 0
    tmpdir = tempfile.mkdtemp(prefix="v188_mut_")
    try:
        for mid, case, desc, old, new in MUTANTS:
            if src.count(old) != 1:
                print("  %-4s %-4s INVALID 锚点命中 %d 次" % (mid, case, src.count(old)))
                continue
            bad = os.path.join(tmpdir, mid)
            os.makedirs(bad, exist_ok=True)
            with open(os.path.join(bad, "vr_overlay.py"), "w", encoding="utf-8") as f:
                f.write(src.replace(old, new, 1))
            env = dict(os.environ, QA_OVERLAY_TARGET=bad)
            r = subprocess.run(
                [sys.executable, "-B", os.path.abspath(__file__), "--child", case],
                env=env, capture_output=True, text=True, cwd=Q._HERE, timeout=120)
            dead = r.returncode != 0
            killed += int(dead)
            print("  %-4s %-4s %-8s %s" %
                  (mid, case, "KILLED" if dead else "SURVIVED", desc))
            if not dead:
                print("       stdout尾部: %s" % r.stdout.strip()[-300:])
        print("-" * 74)
        print("变异体 %d 个 ｜ 被杀死 %d ｜ 存活 %d"
              % (len(MUTANTS), killed, len(MUTANTS) - killed))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0 if killed == len(MUTANTS) else 1


def main():
    if "--child" in sys.argv:
        i = sys.argv.index("--child")
        name = sys.argv[i + 1]
        ok = _run_one(name)
        print("RESULT: %s=%s" % (name, "PASS" if ok else "FAIL"))
        return 0 if ok else 1
    if "--mutate" in sys.argv:
        return run_mutate()
    print("=" * 74)
    print("v1.88「字幕不显示」修复 · 证明式回测（伪 OpenVR，无真机依赖）")
    print("=" * 74)
    for name in CASES:
        try:
            case = name
            before = len(CHECKS)
            CASES[case]()
            if not all(ok for ok, _ in CHECKS[before:]):
                print("  ^^ 用例 %s 存在 FAIL" % case)
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            CHECKS.append((False, "%s 抛异常：%s" % (name, e)))
    passed = sum(1 for ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    print()
    print("=" * 74)
    print("汇总: 共 %d 条断言 ｜ PASS %d ｜ FAIL %d" % (len(CHECKS), passed, failed))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
