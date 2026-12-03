#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qa_overlay_test.py —— VR 字幕「OpenVR 共享内存块耗尽」修复的证明式回测。

被测文件：vr_overlay.py（**只读，不修改**）

用例（T1–T12）
--------------
  T1  块耗尽：raw 失败计数 / 文件方式成功不清零 / >=3 判不健康
  T2  轮换门控（v1.84b：同帧去重 + 150 软线 + 185 紧急线）
  T3  轮换成功后 return（不得用旧 handle 再推）
  T4  拆建互斥（_rebuild_lock 抢不到即返回）
  T5  _health_ok 在重建期短路返回 True
  T6  重建前销毁两个残留 key（self._key 与 .2）
  T7  5 轮「失败→重建」计数复位 + handle 配平
  T8  createOverlay 抛异常不留半初始化状态
  T9  重建失败话术分流（块耗尽 → 指向重启 SteamVR）
  T10 降级门控：1 次不拆 / 2 次才 degraded / 3 次走 raw_fail（P1）
  T11 findOverlay 失效时仍直接销毁主/副 handle（P2）
  T12 特征化：重建后 update_text 路径丢失上一句（已知缺陷，待修）

四种跑法
--------
    python qa_overlay_test.py             # 12 条用例（约 1 秒）
    python qa_overlay_test.py -v          # 逐条断言明细
    python qa_overlay_test.py --mutate    # 变异测试：16 个变异体必须全部被杀死
    python qa_overlay_test.py --p2        # P2 修复前/后的 destroy 与泄漏对比

驱动方式
--------
在 ``import vr_overlay`` 之前把「伪 openvr」注入 ``sys.modules``，用伪 IVROverlay
记录并控制 createOverlay / setOverlayRaw / setOverlayFromFile / destroyOverlay /
findOverlay / isOverlayVisible 的每一次调用，从而在**无 SteamVR、无头显、无真
openvr** 的环境下驱动 VROverlayManager 的真实状态机。

伪运行时刻意还原三个真机行为，否则测不出问题：
  * 已 destroy 的 handle 再 setOverlayRaw → 返回非 0（真机为 InvalidHandle），
    这样「轮换后忘记 return、拿旧 handle 再推」会立刻暴露成一次**假失败**。
  * createOverlay 对已存在的 key 抛 KeyInUse —— 还原现场
    「Refusing to create memory block because 201 blocks are already outstanding」
    之后的重建困境。
  * findOverlay 可被打成永远返回 0 —— 还原「运行时状态漂移、按 key 查不回来」，
    这正是 P2 泄漏的触发条件。

退出码：0 = 全部 PASS；1 = 存在 FAIL。
"""
from __future__ import annotations

import os
import sys
import threading
import time
import traceback
import types

_HERE = os.path.dirname(os.path.abspath(__file__))
# 被测目录：默认就是本目录；--mutate 模式下指向一份「被故意改坏」的临时副本。
_TARGET = os.environ.get("QA_OVERLAY_TARGET") or os.path.join(os.path.dirname(_HERE), "src")
for _p in (_HERE, _TARGET):
    if _p not in sys.path:
        sys.path.insert(0, _p)
# 脚本所在目录会自动排在 sys.path[0]，会把副本顶掉 —— 这里把被测目录强行推到最前。
if _TARGET in sys.path:
    sys.path.remove(_TARGET)
sys.path.insert(0, _TARGET)

VERBOSE = "-v" in sys.argv or "--verbose" in sys.argv
CHILD = "--child" in sys.argv            # 被 --mutate 拉起的子进程
QUIET = CHILD or "-q" in sys.argv or "--quiet" in sys.argv
MUTATE = "--mutate" in sys.argv


# =====================================================================
# 一、伪 OpenVR 运行时
# =====================================================================
class VROverlayError(Exception):
    """模仿 pyopenvr 的异常：message 常为空，真实错误码在 ``error_value``。"""

    def __init__(self, message="", error_value=None):
        super().__init__(message)
        if error_value is not None:
            self.error_value = error_value


class HmdMatrix34_t:  # noqa: N801  （与 openvr 同名，故意）
    """``openvr.HmdMatrix34_t`` 的最小可用替身：只要求 ``.m[3][4]`` 可写。"""

    def __init__(self):
        self.m = [[0.0] * 4 for _ in range(3)]


class FakeRuntime:
    """进程级共享的「OpenVR 运行时」：overlay 注册表 + 全部调用计数器。

    真实 OpenVR 的 overlay 是**进程全局**的（同名 key 跨 IVROverlay 实例可见），
    这正是「重建前必须 findOverlay+destroyOverlay」的根因，故此处也做成全局表。
    """

    def __init__(self, name="runtime"):
        self.name = name
        self._lk = threading.Lock()
        self._next_handle = 1
        self.by_key = {}          # key -> handle（当前存活）
        self.handle_key = {}      # handle -> key
        self.alive = set()        # 存活 handle
        # 计数器
        self.create_calls = 0
        self.destroy_calls = 0
        self.raw_calls = []       # [(seq, handle)]，按时间顺序
        self.raw_ok = 0
        self.raw_seq = 0
        self.file_calls = 0
        self.file_ok = 0
        self.show_calls = 0
        self.buffer_mismatch = 0  # setOverlayRaw 缓冲区尺寸不符次数（真机会失败）
        self.destroyed_handles = []   # 真正被销毁（且此前存活）的 handle 列表
        # 行为开关（测试用）
        self.raw_fail_mode = None     # None / "code"（返回错误码）/ "raise"（抛异常）
        self.raw_fail_code = 1
        self.file_fail_mode = None    # None / True
        self.create_raises = False    # createOverlay 是否抛异常
        self.create_exc = None
        self.visible = True           # isOverlayVisible 的返回值
        # v1.84/T11：模拟「运行时按 key 查不回来」（状态漂移 / key 被别的实例占着）
        self.find_returns_zero = False

    # ---------------- 查询 ----------------
    def outstanding(self):
        """当前存活的 handle 数（= 泄漏指标：稳态应恒为 1 个主 handle）。"""
        with self._lk:
            return len(self.alive)

    def is_alive(self, handle):
        with self._lk:
            return handle in self.alive

    def raw_calls_on(self, handle):
        with self._lk:
            return [seq for seq, h in self.raw_calls if h == handle]

    # ---------------- IVROverlay 底层动作 ----------------
    def create_overlay(self, key):
        with self._lk:
            self.create_calls += 1
            if self.create_raises:
                raise (self.create_exc
                       or VROverlayError("VROverlayError_KeyInUse", 2))
            if key in self.by_key:
                # 真机：同名 key 未销毁 → KeyInUse（现场就是卡在这一步）
                raise VROverlayError("VROverlayError_KeyInUse", 2)
            h = self._next_handle
            self._next_handle += 1
            self.by_key[key] = h
            self.handle_key[h] = key
            self.alive.add(h)
            return h

    def destroy_overlay(self, handle):
        with self._lk:
            if not handle or handle not in self.alive:
                return 0                     # 重复销毁不重复计数
            self.alive.discard(handle)
            key = self.handle_key.pop(handle, None)
            if key is not None and self.by_key.get(key) == handle:
                del self.by_key[key]
            self.destroy_calls += 1
            self.destroyed_handles.append(handle)
            return 0

    def find_overlay(self, key):
        with self._lk:
            if self.find_returns_zero:
                return 0                 # 模拟运行时查不回来（P2 的关键场景）
            return self.by_key.get(key, 0)

    def set_raw(self, handle, buf, width, height, depth):
        with self._lk:
            self.raw_seq += 1
            self.raw_calls.append((self.raw_seq, handle))
            try:
                n = len(buf)
            except Exception:
                n = -1
            if n != int(width) * int(height) * int(depth):
                self.buffer_mismatch += 1
                return 101              # 真机：VROverlayError_InvalidTexture
            if self.raw_fail_mode == "code":
                return self.raw_fail_code
            if self.raw_fail_mode == "raise":
                e = VROverlayError(
                    "Refusing to create memory block because 201 blocks "
                    "are already outstanding", 1101)
                raise e
            if handle not in self.alive:
                return 100              # 真机：VROverlayError_InvalidHandle
            self.raw_ok += 1
            return 0

    def set_from_file(self, handle, path):
        with self._lk:
            self.file_calls += 1
            if self.file_fail_mode:
                return 3                # 真机：VROverlayError_InvalidDirectory
            self.file_ok += 1
            return 0


class FakeOverlay:
    """伪 ``IVROverlay``：所有方法都转发到共享 FakeRuntime 并留痕。"""

    def __init__(self, runtime):
        self._rt = runtime

    # --- 生命周期 ---
    def createOverlay(self, key, name):                      # noqa: N802
        return self._rt.create_overlay(str(key))

    def destroyOverlay(self, handle):                        # noqa: N802
        return self._rt.destroy_overlay(handle)

    def findOverlay(self, key):                               # noqa: N802
        return self._rt.find_overlay(str(key))

    # --- 纹理 ---
    def setOverlayRaw(self, handle, buf, width, height, depth):   # noqa: N802
        return self._rt.set_raw(handle, buf, width, height, depth)

    def setOverlayFromFile(self, handle, path):                   # noqa: N802
        return self._rt.set_from_file(handle, path)

    def clearOverlayTexture(self, handle):                        # noqa: N802
        return 0

    # --- 外观 ---
    def setOverlayWidthInMeters(self, handle, w):                   # noqa: N802
        return 0

    def setOverlayAlpha(self, handle, a):                           # noqa: N802
        return 0

    def setOverlaySortOrder(self, handle, order):                   # noqa: N802
        return 0

    def getOverlaySortOrder(self, handle):                          # noqa: N802
        return 100

    def setOverlayFlag(self, handle, flag, enabled):                # noqa: N802
        return 0

    # --- 位姿 ---
    def setOverlayTransformTrackedDeviceRelative(self, h, dev, m):  # noqa: N802
        return 0

    def setOverlayTransformAbsolute(self, h, origin, m):            # noqa: N802
        return 0

    # --- 可见性 ---
    def showOverlay(self, handle):                                  # noqa: N802
        self._rt.show_calls += 1
        return 0

    def hideOverlay(self, handle):                                  # noqa: N802
        return 0

    def isOverlayVisible(self, handle):                             # noqa: N802
        return bool(self._rt.visible)


# 「当前生效」的伪运行时：伪 openvr 模块的 VROverlay() 从这里取。
_ACTIVE = {"runtime": FakeRuntime("default")}


def _vroverlay_factory():
    rt = _ACTIVE["runtime"]
    if rt is None:
        raise RuntimeError("伪 openvr 尚未绑定运行时")
    return FakeOverlay(rt)


def _build_fake_openvr_module():
    """构造一个足以让 vr_overlay 完整跑起来的 openvr 模块替身。"""
    m = types.ModuleType("openvr")
    m.__qa_fake__ = True
    # 常量
    m.VRApplication_Overlay = 2
    m.VRApplication_Background = 3
    m.k_unTrackedDeviceIndex_Hmd = 0
    m.TrackingUniverseStanding = 1
    m.VROverlayFlags_SortWithNonSceneOverlays = 16384
    m.VROverlayError_KeyInUse = 2
    # 类型
    m.HmdMatrix34_t = HmdMatrix34_t
    # 接口
    m.VROverlay = _vroverlay_factory
    m.init = lambda *a, **k: object()
    m.shutdown = lambda: None
    m.isRuntimeInstalled = lambda: True
    return m


def install_fake_openvr():
    """把伪 openvr 塞进 sys.modules（必须在 import vr_overlay 之前调用）。"""
    sys.modules["openvr"] = _build_fake_openvr_module()


def use_runtime(rt):
    """切换当前伪运行时（每个用例一套独立计数器）。"""
    _ACTIVE["runtime"] = rt
    return rt


# =====================================================================
# 二、装载被测模块（此时 openvr 已是伪的）
# =====================================================================
install_fake_openvr()
import vr_overlay as V  # noqa: E402  （必须在注入之后导入）

# 跳过「等待 vrmonitor.exe 出现」的 30s 轮询（与本次被测逻辑无关）
V._steamvr_monitor_running = lambda: True


# =====================================================================
# 三、源码锚点（证据行号自校验）
# =====================================================================
# name -> (唯一特征片段, 尾随行数)。
# 行号在运行时按片段现查（不写死）：源码增删几行也不会让证据失效。
ANCHORS = {
    "apply_texture_to": ("def _apply_texture_to(self, img, handle):", 0),
    "rotate_return": ("此处绝不能用入参旧 handle 再推", 1),      # L..+1 即 return
    "raw_buf_send": ("buf = ctypes.create_string_buffer(raw, len(raw))", 0),
    "raw_err_code": ("if _err not in (0, None):", 1),
    "raw_ok_reset":
        ("self._push_count = min(int(getattr(self, \"_push_count\", 0)) + 1, 9999)", 0),
    # v1.84 起改成跨行写法（min( \n int(...)+1, 9999)），锚点只取首行 + 尾随 1 行
    "raw_fail_acc": ("self._raw_fail_count = min(", 1),
    "file_fallback":
        ("_err2 = self._overlay.setOverlayFromFile(handle, self._tmp_png_path)", 0),
    "health_lock_short_circuit":
        ("if getattr(self, \"_rebuild_lock\", None) is not None "
         "and self._rebuild_lock.locked():", 1),
    "health_raw_fail": ("self._mark_unhealthy(\"raw_fail\")", 0),
    "health_degraded_gate":
        ("if (int(getattr(self, \"_raw_fail_count\", 0)) >= 2", 1),
    "try_rebuild": ("def _try_rebuild(self) -> bool:", 3),
    "dedup_gate": ("and _dg == getattr(self, \"_last_raw_digest\", None)", 1),
    "rotate_gate_soft": ("_due_soft = (_pc >= 150", 0),
    "rotate_gate_hard": ("_due_hard = _pc >= 185", 0),
    "cleanup_direct_destroy":
        ("for _h in (getattr(self, \"_handle\", None), getattr(self, \"_handle2\", None)):", 9),
    "cleanup_keys": ("for k in (self._key, self._key + \".2\"):", 0),
    "start_no_null_handle2": ("# v1.84：**不要**在这里把 _handle2 置空", 7),
    "secondary_destroy_before_null": ("# v1.84：置空前先把可能还活着的旧副叠层销毁掉", 7),
    "secondary_orphan_destroy":
        ("# v1.84：handle 已经 createOverlay 出来了但没存进 self._handle2", 6),
    "start_reset_counters": ("# v1.71：重建/重开后复位纹理失败与块预算计数", 4),
    "start_create": ("self._handle = self._overlay.createOverlay(self._key, self._name)", 0),
    "start_except": ("创建 VR 字幕失败", 0),
    "rebuild_fail_block_hint": ("SteamVR 的共享内存块已被用尽", 0),
}

_LOCATED = {}          # name -> 起始行号（0 = 没找到）


def _source_lines():
    try:
        with open(os.path.join(_TARGET, "vr_overlay.py"), "r", encoding="utf-8") as f:
            return f.read().splitlines()
    except Exception:
        return []


_SRC = _source_lines()


def locate_anchors():
    """按特征片段定位证据行号；返回未命中的锚点名列表。"""
    _LOCATED.clear()
    for name, (pat, _tail) in ANCHORS.items():
        _LOCATED[name] = 0
        for i, line in enumerate(_SRC, 1):
            if pat in line:
                _LOCATED[name] = i
                break
    return [n for n, ln in _LOCATED.items() if not ln]


def anchor_text(name):
    """返回 'L2059-2060' 形式的证据锚点。"""
    ln = _LOCATED.get(name, 0)
    if not ln:
        return "L?"
    tail = ANCHORS[name][1]
    return "L%d" % ln if not tail else "L%d-%d" % (ln, ln + tail)


def anchor_src(name):
    ln = _LOCATED.get(name, 0)
    if 1 <= ln <= len(_SRC):
        return _SRC[ln - 1].strip()
    return "（未找到）"


def verify_anchors():
    """校验所有特征片段都能定位；返回 (ok, 缺失项列表)。"""
    missing = locate_anchors()
    return (not missing), missing


def source_fingerprint():
    """被测文件的内容指纹（sha256 前 12 位）+ mtime，把结论钉在具体版本上。"""
    import hashlib
    path = os.path.join(_TARGET, "vr_overlay.py")
    try:
        with open(path, "rb") as f:
            data = f.read()
        return hashlib.sha256(data).hexdigest()[:12], os.path.getmtime(path)
    except Exception:
        return "?", 0.0


# =====================================================================
# 四、用例基类 / 测试夹具
# =====================================================================
class Case:
    """一个用例：收集多条断言，最后算出 PASS/FAIL，并保留证据。"""

    def __init__(self, cid, title, anchor_names=()):
        self.cid = cid
        self.title = title
        self.checks = []          # [(ok, desc)]
        self.anchor_names = list(anchor_names)
        self.error = None         # 用例自身抛异常时的堆栈

    def check(self, ok, desc):
        self.checks.append((bool(ok), desc))
        return bool(ok)

    def eq(self, actual, expected, desc):
        return self.check(actual == expected,
                          "%s（期望 %r，实际 %r）" % (desc, expected, actual))

    @property
    def ok(self):
        return self.error is None and all(ok for ok, _ in self.checks)

    def evidence(self):
        names = self.anchor_names
        if not names:
            return "-"
        return " / ".join(anchor_text(n) for n in names)

    def failures(self):
        return [d for ok, d in self.checks if not ok]


class Harness(V.VROverlayManager):
    """测试夹具：只屏蔽两处与本命题无关的「环境副作用」。

    1. ``_start_watchdog`` —— 真实现会每 5 秒后台跑一次健康检查并可能自主重建，
       会污染计数器观测。测试里用 ``_try_rebuild()`` 显式触发重建（真实入口）。
    2. 构造后关掉日志落盘（``_file_log_enabled=False``），避免在源码目录写 vr.log；
       日志改由内存 list 捕获，反而更容易做证据。

    另外给 ``_backoff_sleep`` 加一个**安全阀**：``_rebuild_loop`` 在重建彻底失败时会
    进入「每 30 秒重试一次、永不放弃」的低频循环（生产上这是对的），但在测试里会把
    进程挂死。安全阀只压缩「等待时长」，并在累计 12 次后置停止位让循环退出 ——
    重建尝试逻辑本身照跑，不改判定。
    """

    def _start_watchdog(self):          # noqa: D102  （夹具覆盖）
        self._watchdog_thread = None

    def _backoff_sleep(self, delay) -> bool:
        self._backoff_n = getattr(self, "_backoff_n", 0) + 1
        if self._backoff_n > 12:        # 安全阀：别让无限低频重试挂死测试
            self._watchdog_stop.set()
            return True
        return self._watchdog_stop.wait(min(float(delay), 0.01))


def make_manager(rt=None, **cfg_over):
    """建一个干净的 manager（未 start、无 overlay）。"""
    if rt is not None:
        use_runtime(rt)
    conf = {"split_panels": False, "tex_width": 256, "tex_height": 128,
            "font_size": 24, "max_lines": 4}
    conf.update(cfg_over)
    logs = []
    mgr = Harness(config=conf, logger=logs.append)
    mgr._file_log_enabled = False       # 不写 vr.log
    mgr._logs = logs
    return mgr


def make_live_manager(rt):
    """造一个「已成功启动」的 manager：等价于 start() 之后的稳态。

    刻意**绕过** start()：本组用例要单点验证 _apply_texture_to 的门控/计数，
    不希望 start() 内部的首次渲染与 4 种 init 模式尝试干扰计数。
    """
    mgr = make_manager(rt)
    mgr._overlay = FakeOverlay(rt)
    mgr._handle = rt.create_overlay(mgr._key)
    mgr._active = True
    mgr._visible = True
    mgr._use_raw = True
    now = time.time()
    mgr._last_visible_ts = now
    mgr._last_push_ts = now
    mgr._last_rotate_ts = now
    return mgr


def logs_contain(mgr, needle):
    return any(needle in m for m in mgr._logs)


# =====================================================================
# 五、8 条用例
# =====================================================================
def test_01_block_exhaustion():
    """T1 块耗尽：raw 连续失败 → 计数累加 → >=3 判不健康；成功落文件不清零。

    两个子场景：① setOverlayRaw 返回错误码；② 抛带 error_value 的异常（现场形态）。
    """
    c = Case("T1", "块耗尽：raw 失败计数 + 降级 + 文件成功不清零",
             ["raw_err_code", "raw_fail_acc", "raw_ok_reset", "file_fallback",
              "health_raw_fail"])
    rt = use_runtime(FakeRuntime("t1"))
    mgr = make_live_manager(rt)

    # ---- ① 返回错误码 ----
    rt.raw_fail_mode = "code"
    rt.raw_fail_code = 101
    before_raw_calls = len(rt.raw_calls)
    c.eq(mgr._raw_fail_count, 0, "初始 raw 失败计数")

    r1 = mgr.update_text("你好", "hello")
    c.check(r1 is True, "raw 失败但文件方式成功 → update_text 仍返回 True（字幕不消失）")
    c.eq(mgr._raw_fail_count, 1, "第 1 次 raw 失败后计数")
    c.eq(mgr._texture_degraded, True, "第 1 次失败即进入「降级（改用文件）」")
    c.eq(rt.file_calls, 1, "setOverlayFromFile 被调用")
    c.eq(rt.file_ok, 1, "setOverlayFromFile **成功**")

    r2 = mgr.update_text("你好2", "hello2")
    r3 = mgr.update_text("你好3", "hello3")
    c.check(r2 and r3, "后续两次仍走文件方式成功")
    c.eq(mgr._raw_fail_count, 3, "3 次连续失败后计数=3（**未被文件成功清零**）")
    c.eq(rt.file_ok, 3, "3 次 setOverlayFromFile 全部成功（关键对照）")
    c.eq(mgr._use_raw, True, "_use_raw 未被永久关掉（等待重建复位，不永久降级）")
    c.eq(len(rt.raw_calls) - before_raw_calls, 3,
         "3 次推送各尝试 1 次 setOverlayRaw（无重复推）")

    # 健康判定：>=3 次 → 不健康，且原因是 raw_fail
    c.eq(mgr._health_ok(), False, "_raw_fail_count>=3 时 _health_ok() 为 False")
    c.eq(mgr._last_health_reason, "raw_fail", "不健康原因被记录为 raw_fail")

    # ---- ② 抛带 error_value 的异常 ----
    rt2 = use_runtime(FakeRuntime("t1b"))
    mgr2 = make_live_manager(rt2)
    rt2.raw_fail_mode = "raise"
    mgr2.update_text("你好", "hello")
    c.eq(mgr2._raw_fail_count, 1, "抛异常形态下计数同样 +1")
    c.check(logs_contain(mgr2, "code=1101"),
            "日志里出现 error_value（code=1101）—— 真实错误码没有被吞掉")
    c.check(logs_contain(mgr2, "201 blocks"),
            "日志里保留了 OpenVR 原始报文（201 blocks outstanding）")

    # ---- ③ 对照：raw 恢复成功必须清零 ----
    rt2.raw_fail_mode = None
    mgr2.update_text("你好", "hello")
    c.eq(mgr2._raw_fail_count, 0, "raw 成功时才清零计数（与文件成功形成对照）")
    c.eq(rt2.raw_ok, 1, "raw 成功推送 1 次")
    return c


def test_02_rotation_gate():
    """T2 轮换门控（**注意：v1.84b 已重标定，旧的 120/300s/2s 三重门已不存在**）。

    现行策略（vr_overlay.py 注释原文：旧门控在数学上永远来不及）：
      · 同帧去重：同内容 + 同 handle 且距上次成功推送 <5s → 直接不推（省块）
      · 软线：_push_count >= 150 **且** 空闲 >= 1.0s **且** 距上次轮换 >= 20s
      · 紧急线：_push_count >= 185（不看空闲、不看间隔，宁可闪也不撞 200 上限）
    """
    c = Case("T2", "轮换门控（v1.84b）：同帧去重 + 150 软线 + 185 紧急线",
             ["dedup_gate", "rotate_gate_soft", "rotate_gate_hard"])

    def fresh(tag):
        rt = use_runtime(FakeRuntime(tag))
        mgr = make_live_manager(rt)
        return rt, mgr

    # ---- (0) 同帧去重：同内容重复推送不消耗块 ----
    rt, mgr = fresh("t2-dedup")
    mgr.update_text("同一句", "")
    n1 = len(rt.raw_calls)
    mgr.update_text("同一句", "")          # 完全一样（同 handle、<5s）
    c.eq(len(rt.raw_calls) - n1, 0, "(0) 同帧重复推送被跳过（不消耗共享内存块）")
    mgr.update_text("换一句", "")          # 内容变了
    c.eq(len(rt.raw_calls) - n1, 1, "(0) 内容变了照常推送")

    # ---- (a) 149 次 + 都空闲：未到软线，不轮换 ----
    rt, mgr = fresh("t2a")
    now = time.time()
    mgr._push_count = 149
    mgr._last_rotate_ts = now - 1000.0
    mgr._last_push_ts = now - 10.0
    bc = rt.create_calls
    br = mgr._last_rotate_ts
    mgr.update_text("a", "")
    c.eq(rt.create_calls, bc, "(a) _push_count=149 <150 → 未轮换")
    c.eq(mgr._last_rotate_ts, br, "(a) _last_rotate_ts 未变")
    c.eq(mgr._push_count, 150, "(a) 正常累加到 150")

    # ---- (b) 150 次 + 空闲够，但距上次轮换只有 5s（<20s）：不轮换 ----
    rt, mgr = fresh("t2b")
    now = time.time()
    mgr._push_count = 150
    mgr._last_rotate_ts = now - 5.0
    mgr._last_push_ts = now - 10.0
    bc = rt.create_calls
    mgr.update_text("b", "")
    c.eq(rt.create_calls, bc, "(b) 距上次轮换 5s(<20s) → 软线不成立，未轮换")
    c.eq(mgr._push_count, 151, "(b) 继续累加到 151")

    # ---- (c) 150 次 + 间隔够，但距上次推送 0.5s（说话中间）：不轮换 ----
    rt, mgr = fresh("t2c")
    now = time.time()
    mgr._push_count = 150
    mgr._last_rotate_ts = now - 1000.0
    mgr._last_push_ts = now - 0.5
    bc = rt.create_calls
    mgr.update_text("c", "")
    c.eq(rt.create_calls, bc, "(c) 空闲 0.5s(<1s) → 不在说话中间拆叠层")

    # ---- (d) 三条件齐备（软线）→ 必须轮换 ----
    rt, mgr = fresh("t2d")
    old_handle = mgr._handle
    now = time.time()
    mgr._push_count = 150
    mgr._last_rotate_ts = now - 1000.0
    mgr._last_push_ts = now - 10.0
    mgr.update_text("d", "")
    c.check(mgr._handle != old_handle, "(d) 软线成立 → handle 换新（真拆建）")
    c.check(mgr._last_rotate_ts > now - 5.0, "(d) _last_rotate_ts 已刷新")
    c.eq(mgr._push_count, 0, "(d) _push_count 归零")
    c.check(logs_contain(mgr, "内存块预算轮换"), "(d) 打出轮换日志")
    c.eq(rt.is_alive(old_handle), False, "(d) 旧 handle 已销毁")
    c.eq(rt.buffer_mismatch, 0, "(d) setOverlayRaw 缓冲区尺寸正确")

    # ---- (e) 紧急线 185：即使刚推送过、刚轮换过，也必须轮换 ----
    rt, mgr = fresh("t2e")
    old_handle = mgr._handle
    now = time.time()
    mgr._push_count = 185
    mgr._last_rotate_ts = now            # 距上次轮换 0s
    mgr._last_push_ts = now              # 刚刚推送过（不空闲）
    mgr.update_text("e", "")
    c.check(mgr._handle != old_handle, "(e) 紧急线 185 → 无视空闲/间隔，照样轮换")
    c.check(logs_contain(mgr, "紧急"), "(e) 日志标注「紧急」")
    return c


def test_03_return_after_rotate():
    """T3 轮换后必须 return：不得再用旧 handle 推一次（否则伪造假失败）。"""
    c = Case("T3", "轮换成功后 return（旧 handle 不再被推送）",
             ["rotate_return", "raw_buf_send", "raw_fail_acc"])
    rt = use_runtime(FakeRuntime("t3"))
    mgr = make_live_manager(rt)
    old_handle = mgr._handle
    c.eq(len(rt.raw_calls_on(old_handle)), 0, "轮换前旧 handle 的 raw 调用次数（基线）")

    now = time.time()
    mgr._push_count = 150               # v1.84b 软线
    mgr._last_rotate_ts = now - 1000.0
    mgr._last_push_ts = now - 10.0
    mgr.update_text("轮换", "")

    old_raw = rt.raw_calls_on(old_handle)
    new_raw = [seq for seq, h in rt.raw_calls if h == mgr._handle]
    c.eq(old_raw, [], "本次推送**没有**对旧 handle 调用 setOverlayRaw（证明已 return）")
    c.check(len(new_raw) >= 1,
            "内容由新 handle 重新推上去（新 handle raw 调用 %d 次）" % len(new_raw))
    c.eq(mgr._raw_fail_count, 0,
         "计数未被污染：_raw_fail_count=0（若漏 return，旧 handle 会返回 InvalidHandle "
         "并累加成 1）")
    c.eq(mgr._texture_degraded, False, "未被误标为降级")
    c.eq(mgr._health_ok(), True, "轮换后健康检查通过（无假故障）")
    return c


def test_04_rebuild_mutex():
    """T4 互斥：_rebuild_lock 被占用时，另一线程 _try_rebuild() 立即返回 False。"""
    c = Case("T4", "拆建互斥（_rebuild_lock 抢不到即返回）",
             ["try_rebuild", "start_create"])
    rt = use_runtime(FakeRuntime("t4"))
    mgr = make_live_manager(rt)
    mgr._active = False                  # 模拟已判不健康、需要重建
    before_create = rt.create_calls

    result = {}

    def worker():
        t0 = time.monotonic()
        try:
            result["ret"] = mgr._try_rebuild()
        except Exception as e:                       # noqa: BLE001
            result["exc"] = e
        result["elapsed"] = time.monotonic() - t0

    mgr._rebuild_lock.acquire()
    try:
        th = threading.Thread(target=worker, daemon=True)
        th.start()
        th.join(timeout=3.0)
        c.check(not th.is_alive(), "第二次重建在 3s 内返回（没有卡住）")
        c.eq(result.get("ret"), False, "_try_rebuild() 返回 False")
        c.check("exc" not in result, "未抛异常")
        c.check(result.get("elapsed", 9) < 0.5,
                "耗时 %.4fs < 0.5s（立即返回，非阻塞等待）" % result.get("elapsed", 9))
        c.eq(rt.create_calls, before_create, "没有产生第二次 createOverlay")
        c.eq(rt.destroy_calls, 0, "没有产生 destroyOverlay")
    finally:
        mgr._rebuild_lock.release()

    # 锁释放后应能正常重建（互斥不是永久关闭）
    ok = mgr._try_rebuild()
    c.check(ok is True, "锁释放后 _try_rebuild() 能成功（互斥只是一次性拒绝）")
    c.check(rt.create_calls > before_create, "此时才产生 createOverlay")
    return c


def test_05_health_lock_short_circuit():
    """T5 锁短路：重建期间 _health_ok() 必须返回 True，不得误判。"""
    c = Case("T5", "_health_ok 在 _rebuild_lock 持有时短路返回 True",
             ["health_lock_short_circuit", "health_raw_fail"])
    rt = use_runtime(FakeRuntime("t5"))
    mgr = make_live_manager(rt)
    mgr._raw_fail_count = 5              # 正常情况下必然判不健康
    mgr._last_health_reason = ""         # 清空，便于观察是否被改写

    out = {}

    def probe():
        out["ok"] = mgr._health_ok()
        out["reason"] = mgr._last_health_reason

    mgr._rebuild_lock.acquire()
    try:
        th = threading.Thread(target=probe, daemon=True)
        th.start()
        th.join(timeout=3.0)
        c.eq(out.get("ok"), True, "锁被持有 → _health_ok() 返回 True（即使 raw_fail=5）")
        c.eq(out.get("reason"), "", "未写入不健康原因（没有自我拆台）")
    finally:
        mgr._rebuild_lock.release()

    # 释放后立刻恢复真实判定，证明短路是「临时」而非「永久致盲」
    c.eq(mgr._health_ok(), False, "锁释放后 → 恢复判不健康")
    c.eq(mgr._last_health_reason, "raw_fail", "恢复后原因为 raw_fail")
    return c


def test_06_dual_key_cleanup():
    """T6 双 key 清理：重建前 self._key 与 self._key+'.2' 两个残留都必须被销毁。"""
    c = Case("T6", "重建前销毁两个残留 key（防 KeyInUse）",
             ["cleanup_keys", "start_create"])
    rt = use_runtime(FakeRuntime("t6"))
    mgr = make_manager(rt)
    main_key = mgr._key
    second_key = mgr._key + ".2"
    stale_main = rt.create_overlay(main_key)          # 上一轮未销毁的残留
    stale_second = rt.create_overlay(second_key)      # 下区残留
    c.eq(rt.outstanding(), 2, "预置 2 个同名残留 handle")

    ok, err = mgr.start()
    c.eq(ok, True, "有残留时 start() 仍成功（err=%r）" % (err,))
    c.check(stale_main in rt.destroyed_handles,
            "残留主 key handle=%s 被 destroyOverlay" % stale_main)
    c.check(stale_second in rt.destroyed_handles,
            "残留次 key handle=%s 被 destroyOverlay" % stale_second)
    c.check(logs_contain(mgr, "发现同名叠层残留 %s" % main_key),
            "主 key 残留有日志证据")
    c.check(logs_contain(mgr, "发现同名叠层残留 %s" % second_key),
            "次 key 残留有日志证据")
    c.eq(rt.outstanding(), 1, "清理后只剩本次新建的 1 个主 handle")
    c.eq(mgr._handle in rt.alive, True, "当前 handle 存活")
    mgr._stop_watchdog()
    return c


def test_07_rebuild_idempotent():
    """T7 重建幂等：5 轮「失败→重建」后计数复位、handle 不泄漏。"""
    c = Case("T7", "5 轮失败→重建：计数复位 + handle 配平",
             ["raw_fail_acc", "raw_ok_reset", "start_reset_counters", "try_rebuild"])
    rt = use_runtime(FakeRuntime("t7"))
    mgr = make_manager(rt)
    ok, err = mgr.start()
    c.eq(ok, True, "首轮 start() 成功（err=%r）" % (err,))
    c.eq(rt.outstanding(), 1, "启动后存活 handle 数=1")

    rounds = []
    all_ok = True
    for i in range(5):
        # ① 制造 raw 连续失败（并压住轮换门控，确保失败走"计数"路径而非"轮换"）
        rt.raw_fail_mode = "code"
        mgr._push_count = 150              # 故意压到软线（v1.84b 阈值）
        mgr._last_rotate_ts = time.time()   # 门控「距上次轮换 >=20s」拦住轮换
        mgr._last_push_ts = time.time()     # 门控「空闲 >=1s」拦住轮换
        for k in range(3):
            mgr.update_text("失败-%d-%d" % (i, k), "")
        fail_cnt = mgr._raw_fail_count
        healthy = mgr._health_ok()
        reason = mgr._last_health_reason

        # ② SteamVR「恢复」→ 走真实重建入口
        rt.raw_fail_mode = None
        rebuilt = mgr._try_rebuild()
        info = {
            "round": i + 1,
            "fail_cnt": fail_cnt,
            "healthy": healthy,
            "reason": reason,
            "rebuilt": rebuilt,
            "push_count": mgr._push_count,
            "raw_fail": mgr._raw_fail_count,
            "outstanding": rt.outstanding(),
            "created": rt.create_calls,
            "destroyed": rt.destroy_calls,
        }
        rounds.append(info)
        if not (fail_cnt == 3 and healthy is False and reason == "raw_fail"
                and rebuilt is True and mgr._raw_fail_count == 0
                and mgr._push_count <= 3 and rt.outstanding() == 1):
            all_ok = False

    c.check(all_ok, "5 轮全部满足「失败计数=3 → 判不健康 → 重建成功 → 计数复位」")
    detail = "; ".join("R%d fail=%d push=%d out=%d" %
                       (r["round"], r["fail_cnt"], r["push_count"], r["outstanding"])
                       for r in rounds)
    c.check(all_ok, "逐轮明细：" + detail)
    last = rounds[-1]
    c.eq(last["raw_fail"], 0, "末轮重建后 _raw_fail_count 复位为 0")
    c.check(last["push_count"] <= 3,
            "末轮重建后 _push_count=%d（<=3，块预算已复位；若未复位应≈120）"
            % last["push_count"])
    c.eq(last["outstanding"], 1, "handle 不泄漏：存活数恒为 1")
    c.eq(rt.create_calls - rt.destroy_calls, rt.outstanding(),
         "create/destroy 配平（新建 %d / 销毁 %d / 存活 %d）"
         % (rt.create_calls, rt.destroy_calls, rt.outstanding()))
    c.eq(rt.buffer_mismatch, 0, "全程 setOverlayRaw 缓冲区尺寸正确")
    mgr._stop_watchdog()
    return c


def test_08_create_raises():
    """T8 异常路径：createOverlay 抛异常时不留半初始化状态、不崩、不留锁。"""
    c = Case("T8", "createOverlay 抛异常 → 无半初始化状态 / 不崩 / 不留锁",
             ["start_except", "start_create", "raw_ok_reset"])
    rt = use_runtime(FakeRuntime("t8"))
    mgr = make_manager(rt)
    rt.create_raises = True
    rt.create_exc = VROverlayError("VROverlayError_KeyInUse", 1101)

    ret = {"ok": None, "err": None, "exc": None}
    try:
        ret["ok"], ret["err"] = mgr.start()
    except Exception as e:                       # noqa: BLE001
        ret["exc"] = e

    c.check("exc" not in ret or ret["exc"] is None, "start() 未把异常抛给调用方")
    c.eq(ret.get("ok"), False, "start() 返回 (False, 原因)")
    c.check(isinstance(ret.get("err"), str) and "创建 VR 字幕失败" in (ret["err"] or ""),
            "错误信息可读：%r" % (ret.get("err"),))
    c.eq(mgr._active, False, "_active 为 False（无半初始化）")
    c.eq(mgr._overlay, None, "_overlay 已清空")
    c.eq(mgr._handle, None, "_handle 已清空")
    c.eq(mgr._handle2, None, "_handle2 已清空")
    c.eq(mgr.split_enabled, False, "split_enabled 为 False")
    c.eq(mgr._we_initialized, False, "_we_initialized 已复位")
    c.eq(mgr._rebuild_lock.locked(), False, "_rebuild_lock 未被留下")
    got_lock = mgr._lock.acquire(timeout=0.5)
    c.check(got_lock, "self._lock 未被留下（0.5s 内可再次获取）")
    if got_lock:
        mgr._lock.release()
    c.eq(rt.outstanding(), 0, "没有留下孤儿 handle")

    # 恢复后应能正常启动 —— 证明失败未污染状态
    rt.create_raises = False
    ok, err = mgr.start()
    c.eq(ok, True, "环境恢复后 start() 成功（err=%r）" % (err,))
    c.eq(rt.outstanding(), 1, "恢复后存活 handle 数=1")
    mgr._stop_watchdog()
    return c


def test_09_rebuild_fail_message():
    """T9（附加）重建失败话术：raw 块耗尽 vs 其他原因，必须给不同的处置指引。

    覆盖 2026-10-26 19:31 新增的 v1.84 分支：块耗尽时 SteamVR 明明在跑，
    原话术「请检查 SteamVR 是否运行」会把用户带偏（客户就是反复重启本程序无效）。
    """
    c = Case("T9", "重建失败话术分流（块耗尽 → 指向重启 SteamVR）",
             ["rebuild_fail_block_hint"])

    def run(raw_fail_count):
        rt = use_runtime(FakeRuntime("t9-%d" % raw_fail_count))
        mgr = make_manager(rt)
        rt.create_raises = True            # 重建必然失败
        mgr._raw_fail_count = raw_fail_count
        calls = {"n": 0}

        def fake_backoff(_delay):
            # 只加速退避，不改判定逻辑：5 次快退避后置停止位退出低频循环
            calls["n"] += 1
            if calls["n"] > 5:
                mgr._watchdog_stop.set()
                return True
            return False

        mgr._backoff_sleep = fake_backoff
        mgr._rebuild_loop()
        return mgr

    mgr_block = run(3)
    c.check(logs_contain(mgr_block, "已被用尽"),
            "raw_fail_count=3 → 日志指向「共享内存块已被用尽」")
    c.check(logs_contain(mgr_block, "重启 SteamVR"),
            "并明确给出「重启 SteamVR（不是关本程序）」的处置指引")
    c.check(not logs_contain(mgr_block, "请检查 SteamVR 是否运行"),
            "不再输出会误导的旧话术「请检查 SteamVR 是否运行」")

    mgr_other = run(0)
    c.check(logs_contain(mgr_other, "请检查 SteamVR 是否运行"),
            "raw_fail_count=0（非块耗尽）→ 仍用通用话术，未被新分支覆盖")
    c.check(not logs_contain(mgr_other, "已被用尽"),
            "非块耗尽场景不误报「块用尽」")
    return c


def test_10_degraded_gate():
    """T10 降级门控（P1 修复后）：单次 raw 失败不得触发拆建，2 次才判 degraded。

    三格对照：
      1 次失败 + 静默 11s → 健康（靠文件方式继续显示，不白闪）
      2 次失败 + 静默 11s → degraded（确实持续失败，才拆）
      3 次失败          → raw_fail（由更高的门槛接管）
    """
    c = Case("T10", "降级门控：1 次不拆 / 2 次才 degraded / 3 次走 raw_fail",
             ["health_degraded_gate", "health_raw_fail", "raw_fail_acc"])

    def run(fails, silence):
        rt = use_runtime(FakeRuntime("t10-%d" % fails))
        mgr = make_live_manager(rt)
        rt.raw_fail_mode = "code"
        for i in range(fails):
            mgr.update_text("失败%d" % i, "")
        if silence:
            mgr._texture_degraded_ts -= silence
        ok = mgr._health_ok()
        return mgr, rt, ok

    # ---- ① 1 次失败 + 静默 11s → 不拆建 ----
    mgr, rt, ok = run(1, 11.0)
    c.eq(mgr._raw_fail_count, 1, "① raw 只失败 1 次")
    c.eq(rt.file_ok, 1, "① 文件方式已顶上（字幕在，用户看得见）")
    c.eq(ok, True, "① 静默 11s 仍判健康 —— 不再因单次失败整层拆建")
    c.eq(mgr._last_health_reason, "", "① 未写入不健康原因（不会触发重建）")

    # ---- ② 2 次失败 + 静默 11s → degraded ----
    mgr, rt, ok = run(2, 11.0)
    c.eq(mgr._raw_fail_count, 2, "② raw 连续失败 2 次")
    c.eq(ok, False, "② 静默 11s 后判不健康（持续失败必须拆）")
    c.eq(mgr._last_health_reason, "degraded", "② 原因为 degraded")

    # ---- ③ 3 次失败 → raw_fail（更高门槛先接管）----
    mgr, rt, ok = run(3, 0.0)
    c.eq(ok, False, "③ 3 次失败立即判不健康（不等 10 秒）")
    c.eq(mgr._last_health_reason, "raw_fail", "③ 原因为 raw_fail（不是 degraded）")

    # ---- ④ 计数钳制（P5）：长期失败不会把计数器顶爆 ----
    rt = use_runtime(FakeRuntime("t10-clamp"))
    mgr = make_live_manager(rt)
    mgr._raw_fail_count = 9999
    rt.raw_fail_mode = "code"
    mgr.update_text("钳制", "")
    c.eq(mgr._raw_fail_count, 9999, "④ 计数钳在 9999（不再无限增长）")
    return c


def test_11_p2_direct_destroy():
    """T11（P2 修复）findOverlay 查不回来时，仍必须销毁主/副两个旧 handle。

    场景还原现场最难恢复的那一档：运行时状态漂移 → findOverlay 一律返回 0。
    修复前只靠 findOverlay 兜，于是重建时旧 handle 全部丢失引用、永不销毁，
    它占的共享内存块只能等重启 SteamVR —— 正好是「字幕没了、重启程序也没用」。
    """
    c = Case("T11", "P2：findOverlay 失效时仍直接销毁 _handle/_handle2",
             ["cleanup_direct_destroy", "start_no_null_handle2",
              "secondary_destroy_before_null"])
    rt = use_runtime(FakeRuntime("t11"))
    mgr = make_manager(rt, split_panels=False)
    ok, err = mgr.start()
    c.eq(ok, True, "首次 start() 成功（err=%r）" % (err,))
    h_main = mgr._handle
    # 模拟「分屏副叠层已创建」：自己分配 .2 handle 并挂到对象上
    h2 = rt.create_overlay(mgr._key + ".2")
    mgr._handle2 = h2
    mgr._has2 = True
    mgr.split_enabled = True
    c.eq(rt.outstanding(), 2, "重建前存活 handle = 主 + 副 = 2")

    rt.find_returns_zero = True        # 关键：运行时按 key 一律查不回来
    mgr.split_panels = True            # 重建时把副叠层重新建出来（便于验证引用已更新）
    c.eq(rt.find_overlay(mgr._key), 0, "findOverlay 已被打成永远返回 0")

    ok_rb = mgr._try_rebuild()
    c.eq(ok_rb, True, "重建成功（findOverlay 失效也不影响）")

    c.check(h_main in rt.destroyed_handles,
            "① 旧主 handle=%s 收到过 destroyOverlay" % h_main)
    c.check(h2 in rt.destroyed_handles,
            "② 旧副 handle=%s 也收到过 destroyOverlay（P2 核心）" % h2)
    c.eq(rt.is_alive(h_main), False, "③ 旧主 handle 已不是 alive")
    c.eq(rt.is_alive(h2), False, "③ 旧副 handle 已不是 alive")
    c.eq(rt.set_raw(h2, b"\0" * 16, 2, 2, 4), 100,
         "③ 伪运行时对已销毁 handle 的推送返回 InvalidHandle(100)")
    c.check(mgr._handle2 is not None and mgr._handle2 != h2,
            "④ 重建后 _handle2 已换新值（%r ≠ %r）" % (mgr._handle2, h2))
    c.eq(rt.is_alive(mgr._handle), True, "④ 新主 handle 存活")
    c.eq(rt.is_alive(mgr._handle2), True, "④ 新副 handle 存活")
    c.eq(rt.outstanding(), 2, "重建后存活仍为 2（无泄漏、无重复）")
    c.eq(rt.create_calls - rt.destroy_calls, rt.outstanding(),
         "create/destroy 配平（新建 %d / 销毁 %d / 存活 %d）"
         % (rt.create_calls, rt.destroy_calls, rt.outstanding()))
    mgr._stop_watchdog()
    return c


def test_12_replay_after_rebuild():
    """T12 重建后"上一句"必须恢复 —— 三条路径都要一致。

    历史缺陷（v1.84b 已修）：
      · start() 里的 `_render_locked("VR 字幕翻译器", "等待语音…")` 会把 `_last_text`
        覆盖成占位文案（`_render_locked` 第一行就写 `_last_text`）；
      · 于是 `_do_one_rebuild()` 之后调的 `_replay_last()`，从 `_last_text` 分支拿到的
        是占位文案 —— 真正那句字幕**没有**被恢复，屏上回到「等待语音…」。
      · 修复：`_render_locked` 增加 `remember` 参数，`start()` 的占位渲染传
        `remember=False`，不覆盖「上一句」。
    本用例现在断言**正确行为**（重建后仍能恢复上一句），修复被回退时会立刻变红。
    """
    c = Case("T12", "重建后恢复上一句：update_text / dual_split 都要恢复",
             ["start_reset_counters"])
    rt = use_runtime(FakeRuntime("t12"))
    mgr = make_manager(rt)
    ok, _ = mgr.start()
    c.eq(ok, True, "启动成功")
    mgr.update_text("真实字幕内容", "real subtitle")
    c.eq(mgr._last_text, ("真实字幕内容", "real subtitle"), "重建前 _last_text 是真的字幕")

    mgr._backoff_sleep = lambda _d: True       # 截断退避等待，不改判定
    c.eq(mgr._try_rebuild(), True, "重建成功")
    c.eq(mgr._last_text, ("真实字幕内容", "real subtitle"),
         "重建后 _last_text 仍是真字幕（占位文案不得覆盖）")

    # 对照：update_dual_split 路径能正确恢复
    rt2 = use_runtime(FakeRuntime("t12b"))
    mgr2 = qa_dual_manager(rt2)
    mgr2.update_dual_split(["我说的话"], ["对方的话"])
    before = mgr2._last_split
    mgr2._backoff_sleep = lambda _d: True
    mgr2._try_rebuild()
    c.eq(mgr2._last_split, before, "对照：update_dual_split 路径重建后仍能恢复（_last_split 未被覆盖）")
    mgr._stop_watchdog()
    mgr2._stop_watchdog()
    return c


def qa_dual_manager(rt):
    """造一个「已进入上下分离模式」的 manager（两个 overlay 都在）。"""
    mgr = make_manager(rt, split_panels=True)
    ok, _ = mgr.start()
    assert ok and mgr._handle2, "分屏模式启动失败"
    return mgr


ALL_TESTS = (
    test_01_block_exhaustion,
    test_02_rotation_gate,
    test_03_return_after_rotate,
    test_04_rebuild_mutex,
    test_05_health_lock_short_circuit,
    test_06_dual_key_cleanup,
    test_07_rebuild_idempotent,
    test_08_create_raises,
    test_09_rebuild_fail_message,
    test_10_degraded_gate,
    test_11_p2_direct_destroy,
    test_12_replay_after_rebuild,
)


# =====================================================================
# 七、变异测试：证明这些用例**不是白过**的
# =====================================================================
# 每条变异都「把一处修复改坏」，然后要求指定用例必须 FAIL。
# 若变异后用例仍 PASS，说明该用例对本修复不敏感（等于没测）。
#
# 软线门控那一行被 M2/M3/M4 共用，抽成常量，改字段即可（也免得同串三份走样）。
_GATE_SOFT = ("                _due_soft = (_pc >= 150 and _idle >= 1.0"
              " and _since_rot >= 20.0)\n")

MUTANTS = (
    {
        "mid": "M1", "case": "T3",
        "desc": "轮换成功后删掉 return（继续用旧 handle 推）",
        "old": ("                        # 用**新** handle 恢复内容；"
                "此处绝不能用入参旧 handle 再推。\n"
                "                        return\n"),
        "new": ("                        # 用**新** handle 恢复内容；"
                "此处绝不能用入参旧 handle 再推。\n"
                "                        pass  # MUTANT\n"),
    },
    {
        "mid": "M2", "case": "T2",
        "desc": "软线去掉「空闲≥1s」（说话中间也会拆）",
        "old": _GATE_SOFT,
        "new": _GATE_SOFT.replace("_idle >= 1.0", "_idle >= 0.0"),
    },
    {
        "mid": "M3", "case": "T2",
        "desc": "软线去掉「距上次轮换≥20s」（每帧都可能拆）",
        "old": _GATE_SOFT,
        "new": _GATE_SOFT.replace("_since_rot >= 20.0", "_since_rot >= 0.0"),
    },
    {
        "mid": "M4", "case": "T2",
        "desc": "软线阈值 150 → 999（永不轮换，只能等 185 紧急线）",
        "old": _GATE_SOFT,
        "new": _GATE_SOFT.replace("_pc >= 150", "_pc >= 999"),
    },
    {
        "mid": "M16", "case": "T2",
        "desc": "去掉「同帧去重」（每帧都重复消耗共享内存块）",
        "old": ('            if (_dg is not None\n'
                '                    and _dg == getattr(self, "_last_raw_digest", None)\n'
                '                    and (_now_d - float('
                'getattr(self, "_last_raw_ts", 0.0))) < 5.0):\n'
                '                return\n'),
        "new": "            if False:  # MUTANT：去掉同帧去重\n                return\n",
    },
    {
        "mid": "M5", "case": "T5",
        "desc": "_health_ok 删掉「重建期间短路」（自己拆自己）",
        "old": ('            if getattr(self, "_rebuild_lock", None) is not None '
                'and self._rebuild_lock.locked():\n'
                '                return True\n'),
        "new": "            if False:\n                return True\n",
    },
    {
        "mid": "M6", "case": "T1",
        "desc": "raw 失败阈值 3 → 99（故障永不触发重建）",
        "old": 'if int(getattr(self, "_raw_fail_count", 0)) >= 3:',
        "new": 'if int(getattr(self, "_raw_fail_count", 0)) >= 99:',
    },
    {
        "mid": "M7", "case": "T6",
        "desc": "清理只清主 key、漏掉 '.2'（次 overlay 残留 → KeyInUse）",
        "old": "            for k in (self._key, self._key + \".2\"):",
        "new": "            for k in (self._key,):",
    },
    {
        "mid": "M8", "case": "T4",
        "desc": "_try_rebuild 不抢锁（看门狗与自愈同时拆建）",
        "old": ('        rl = getattr(self, "_rebuild_lock", None)\n'
                '        if rl is not None and not rl.acquire(blocking=False):\n'
                '            return False\n'),
        "new": ('        rl = getattr(self, "_rebuild_lock", None)\n'
                '        if False:\n'
                '            return False\n'),
    },
    {
        "mid": "M9", "case": "T1",
        "desc": "文件方式成功后清零 _raw_fail_count（故障被伪装成成功）",
        "old": ('        if _err2 not in (0, None):\n'
                '            raise RuntimeError(f"setOverlayFromFile 返回错误码 {_err2}")\n'),
        "new": ('        if _err2 not in (0, None):\n'
                '            raise RuntimeError(f"setOverlayFromFile 返回错误码 {_err2}")\n'
                '        self._raw_fail_count = 0  # MUTANT\n'),
    },
    {
        "mid": "M10", "case": "T7",
        "desc": "start() 不复位 _raw_fail_count/_push_count（重建后立刻又判故障）",
        "old": ('                # v1.71：重建/重开后复位纹理失败与块预算计数\n'
                '                self._texture_degraded = False\n'
                '                self._texture_degraded_ts = 0.0\n'
                '                self._raw_fail_count = 0\n'
                '                self._push_count = 0\n'),
        "new": ('                # v1.71：重建/重开后复位纹理失败与块预算计数\n'
                '                self._texture_degraded = False\n'
                '                self._texture_degraded_ts = 0.0\n'
                '                pass  # MUTANT\n'),
    },
    {
        "mid": "M11", "case": "T8",
        "desc": "createOverlay 异常时不清理（留半初始化状态）",
        "old": ('            except Exception as e:\n'
                '                self._safe_shutdown_locked()\n'
                '                return False, f"创建 VR 字幕失败：{e}"\n'),
        "new": ('            except Exception as e:\n'
                '                return False, f"创建 VR 字幕失败：{e}"\n'),
    },
    {
        "mid": "M12", "case": "T1",
        "desc": "raw 返回错误码被当成成功（不看返回码，只靠异常）",
        "old": ("                if _err not in (0, None):\n"
                '                    raise RuntimeError(f"setOverlayRaw 返回错误码 {_err}")\n'),
        "new": "                if False:  # MUTANT\n                    pass\n",
    },
    {
        "mid": "M13", "case": "T11",
        "desc": "P2 回退：清理时不直接销毁 handle，只靠 findOverlay 兜",
        "old": ('            # ① 先直接销毁自己持有的 handle'
                '（最可靠，不依赖运行时按 key 查得回来）\n'
                '            for _h in (getattr(self, "_handle", None), '
                'getattr(self, "_handle2", None)):\n'
                '                if _h:\n'
                '                    try:\n'
                '                        self._log(f"🧹 销毁旧叠层 handle={_h}\\n")\n'
                '                        self._overlay.destroyOverlay(_h)\n'
                '                    except Exception:\n'
                '                        pass\n'
                '            self._handle = None\n'
                '            self._handle2 = None\n'
                '            self._has2 = False\n'),
        "new": ('            # ① MUTANT：整段直接销毁被拿掉，退回「只靠 findOverlay」\n'
                '            self._handle = None\n'
                '            self._handle2 = None\n'
                '            self._has2 = False\n'),
    },
    {
        "mid": "M14", "case": "T11",
        "desc": "P2 旧 bug：start() 在清理前就把 _handle2 置空（副叠层丢引用）",
        "old": ('            # _has2 只是"能否用副叠层渲染"的开关，必须先关掉，免得渲染线程\n'
                '            # 拿着已失效的 _handle2 去推图。\n'
                '            self._has2 = False\n'),
        "new": ('            # _has2 只是"能否用副叠层渲染"的开关，必须先关掉，免得渲染线程\n'
                '            # 拿着已失效的 _handle2 去推图。\n'
                '            self._handle2 = None  # MUTANT：复原旧 bug（清理前先丢引用）\n'
                '            self._has2 = False\n'),
    },
    {
        "mid": "M15", "case": "T10",
        "desc": "P1 回退：degraded 门控去掉 raw_fail>=2（单次失败也拆）",
        "old": ("                if (int(getattr(self, \"_raw_fail_count\", 0)) >= 2\n"
                "                        and (now - float("
                "getattr(self, \"_texture_degraded_ts\", 0.0))) > 10.0):\n"),
        "new": ("                if ((now - float(getattr(self, \"_texture_degraded_ts\", 0.0)))"
                " > 10.0):  # MUTANT\n"),
    },
    {
        "mid": "M17", "case": "T12",
        "desc": "P-new 回退：start() 占位渲染不传 remember=False（重建后恢复成「等待语音…」）",
        "old": ('self._render_locked("VR 字幕翻译器", "等待语音…", remember=False)'),
        "new": ('self._render_locked("VR 字幕翻译器", "等待语音…")  # MUTANT'),
    },
)


def _parse_results(stdout):
    """从子进程输出里取 RESULT: T1=PASS T2=FAIL ... （该行前面可能还有中文标签）。"""
    for line in stdout.splitlines():
        if "RESULT:" not in line:
            continue
        out = {}
        for tok in line.split("RESULT:", 1)[1].split():
            if "=" in tok:
                k, v = tok.split("=", 1)
                out[k] = v
        if out:
            return out
    return {}


def _parse_p2(stdout):
    """从子进程输出里取 P2RESULT: k=v k=v ..."""
    for line in stdout.splitlines():
        if "P2RESULT:" not in line:
            continue
        out = {}
        for tok in line.split("P2RESULT:", 1)[1].split():
            if "=" in tok:
                k, v = tok.split("=", 1)
                out[k] = v
        if out:
            return out
    return {}


def p2_scenario(rounds=3):
    """P2 泄漏度量场景：findOverlay 永远返回 0，连续重建 N 轮，看 handle 有没有配上。

    返回指标：
      destroy_total  总销毁次数
      destroy_main   修复前那个主 handle 是否被销毁（1/0）
      destroy_h2     修复前那个副 handle 是否被销毁（1/0）
      alive_trace    每轮重建后的存活 handle 数
      leaked         结束时仍存活的老 handle 个数（主 + 副）
    """
    rt = use_runtime(FakeRuntime("p2"))
    mgr = make_manager(rt, split_panels=False)
    ok, _err = mgr.start()
    if not ok:
        return {"error": "start 失败"}
    h_main = mgr._handle
    h2 = rt.create_overlay(mgr._key + ".2")     # 模拟分屏副叠层
    mgr._handle2, mgr._has2, mgr.split_enabled = h2, True, True
    rt.find_returns_zero = True                  # 关键：运行时按 key 查不回来
    mgr.split_panels = True                      # 重建时把副叠层重新建出来
    # 失败时 _rebuild_loop 会 1/2/4/8/16 退避，再进 30s 无限重试 —— 度量时不要等
    # （只截断"等待"，不改判定：返回 True 表示"被要求停止"，_rebuild_loop 立刻退出）
    mgr._backoff_sleep = lambda _delay: True
    trace = [rt.outstanding()]
    ok_n = 0
    for _ in range(rounds):
        if mgr._try_rebuild():
            ok_n += 1
        trace.append(rt.outstanding())
    mgr._stop_watchdog()
    return {
        "destroy_total": rt.destroy_calls,
        "destroy_main": int(h_main in rt.destroyed_handles),
        "destroy_h2": int(h2 in rt.destroyed_handles),
        "rebuild_ok": "%d/%d" % (ok_n, rounds),
        "alive_trace": ",".join(str(t) for t in trace),
        "leaked": int(rt.is_alive(h_main)) + int(rt.is_alive(h2)),
        "alive_final": rt.outstanding(),
    }


def p2_child():
    """子进程入口：只打印一行 P2RESULT。"""
    stats = p2_scenario()
    print("P2RESULT: " + " ".join("%s=%s" % kv for kv in stats.items()))
    return 0


def run_p2_report():
    """打印「P2 修复前 / 修复后」的 destroy 次数与泄漏对比（含变异体实测）。"""
    import shutil
    import subprocess
    import tempfile

    path = os.path.join(_TARGET, "vr_overlay.py")
    with open(path, "r", encoding="utf-8") as f:
        src = f.read()

    def child_with(mutant_src):
        tmp = tempfile.mkdtemp(prefix="qa_overlay_p2_")
        try:
            with open(os.path.join(tmp, "vr_overlay.py"), "w", encoding="utf-8") as f:
                f.write(mutant_src)
            env = dict(os.environ)
            env["QA_OVERLAY_TARGET"] = tmp
            proc = subprocess.run(
                [sys.executable, os.path.abspath(__file__), "-q", "--p2child"],
                capture_output=True, text=True, env=env, cwd=tmp, timeout=180)
            return _parse_p2(proc.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    rows = [("修复后（当前代码）", p2_scenario(), "")]
    for m in MUTANTS:
        if m["mid"] not in ("M13", "M14"):
            continue
        if m["old"] not in src:
            rows.append((m["mid"] + " 锚点失效", {}, ""))
            continue
        got = child_with(src.replace(m["old"], m["new"], 1))
        label = "修复前" if m["mid"] == "M13" else "半修复"
        rows.append(("%s（%s）" % (label, m["mid"]), got, m["desc"]))

    print("=" * 78)
    print("P2 对比实验：findOverlay 永远返回 0 时，连续 3 轮重建的销毁/泄漏")
    print("=" * 78)
    print("%-22s %-8s %-7s %-7s %-9s %-9s %-9s %s"
          % ("版本", "销毁次数", "销毁主", "销毁副", "重建成功", "存活轨迹", "残留老handle", "最终存活"))
    print("-" * 100)
    for name, st, _desc in rows:
        if not st:
            print("%-22s (无数据)" % name)
            continue
        print("%-22s %-8s %-7s %-7s %-9s %-9s %-9s %s"
              % (name, st.get("destroy_total"), st.get("destroy_main", "-"),
                 st.get("destroy_h2", "-"), st.get("rebuild_ok", "-"),
                 st.get("alive_trace", "-"), st.get("leaked", "-"),
                 st.get("alive_final", "-")))
    print("-" * 100)
    print("说明：存活轨迹 = [首次启动后] + 每轮重建后的存活 handle 数。")
    print("      修复前 destroy=0 → 老 handle 永久存活，且下一轮 createOverlay 撞 KeyInUse，")
    print("      重建直接失败（字幕再也回不来，只能重启 SteamVR 清块）。")
    print("      M14（只丢 _handle2 引用）= 主层能重建、副层永久泄漏 → 上下分离此后失效。")
    print()
    return 0


def run_mutations():
    import shutil
    import subprocess
    import tempfile

    path = os.path.join(_TARGET, "vr_overlay.py")
    with open(path, "r", encoding="utf-8") as f:
        src = f.read()
    print("=" * 78)
    print("变异测试（mutation testing）：把每处修复改坏，看对应用例是否会 FAIL")
    print("被测文件: %s" % path)
    print("=" * 78)
    rows = []
    for m in MUTANTS:
        if m["old"] not in src:
            rows.append((m["mid"], m["case"], "锚点失效（该变异无法施加）", "SKIP"))
            continue
        mutated = src.replace(m["old"], m["new"], 1)
        tmp = tempfile.mkdtemp(prefix="qa_overlay_mut_")
        try:
            with open(os.path.join(tmp, "vr_overlay.py"), "w", encoding="utf-8") as f:
                f.write(mutated)
            env = dict(os.environ)
            env["QA_OVERLAY_TARGET"] = tmp
            proc = subprocess.run(
                [sys.executable, os.path.abspath(__file__), "-q", "--child"],
                capture_output=True, text=True, env=env, cwd=tmp, timeout=180)
            got = _parse_results(proc.stdout)
            target = got.get(m["case"], "MISSING")
            verdict = "KILLED" if target == "FAIL" else "SURVIVED"
            if target == "MISSING":
                err = (proc.stderr.strip().splitlines() or ["(无 stderr)"])[-1]
                verdict = "SURVIVED（子进程 rc=%d 无结果：%s）" % (
                    proc.returncode, err[:60])
            rows.append((m["mid"], m["case"], m["desc"], verdict))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    width = [6, 6, 52, 16]
    print("%-6s %-6s %-52s %-16s" % ("变异", "目标", "把什么改坏了", "结果"))
    print("-" * 86)
    for r in rows:
        print("%-6s %-6s %-52s %-16s" % r)
    killed = sum(1 for r in rows if r[3].startswith("KILLED"))
    print("-" * 86)
    print("变异体 %d 个 ｜ 被杀死 %d ｜ 存活 %d ｜ 无效 %d"
          % (len(rows), killed,
             sum(1 for r in rows if r[3].startswith("SURVIVED")),
             sum(1 for r in rows if r[3] in ("SKIP",) or "锚点失效" in r[2])))
    survived = [r for r in rows if r[3].startswith("SURVIVED")]
    if survived:
        print()
        print("⚠ 存活变异体 = 用例盲区（这些修复被改坏也测不出来）：")
        for r in survived:
            print("   %s %s: %s" % (r[0], r[1], r[2]))
    print()
    return 0 if not survived and killed == len(rows) else 1


# =====================================================================
# 八、汇总表
# =====================================================================
def _cid_of(fn):
    """从函数名 test_04_xxx 推出稳定用例号 T4（用例内部抛异常时也要能对上号）。"""
    try:
        return "T%d" % int(fn.__name__.split("_")[1])
    except Exception:
        return fn.__name__


def _pad(s, width):
    """按显示宽度右补空格（中文按 2 列估算）。"""
    def w(t):
        return sum(2 if ord(ch) > 0x2E80 else 1 for ch in t)
    return s + " " * max(0, width - w(s))


def render_table(cases):
    head = ("用例", "结果", "说明", "证据(源码行号)")
    rows = [head]
    for c in cases:
        note = c.title if c.ok else ("失败： " + "；".join(c.failures()[:3]))
        rows.append((c.cid, "PASS" if c.ok else "FAIL", note, c.evidence()))
    widths = [max(sum(2 if ord(ch) > 0x2E80 else 1 for ch in r[i]) for r in rows) + 2
              for i in range(4)]
    out = []
    for idx, r in enumerate(rows):
        out.append(" | ".join(_pad(r[i], widths[i]) for i in range(4)).rstrip())
        if idx == 0:
            out.append("-+-".join("-" * w for w in widths))
    return "\n".join(out)


def main():
    if "--p2child" in sys.argv:
        return p2_child()
    if "--p2" in sys.argv:
        return run_p2_report()
    if MUTATE:
        return run_mutations()
    sha, mtime = source_fingerprint()
    print("=" * 78)
    print("VR 字幕 OpenVR「共享内存块耗尽」修复 · 证明式回测")
    print("被测文件: %s" % os.path.join(_TARGET, "vr_overlay.py"))
    print("内容指纹: sha256:%s ｜ mtime %s"
          % (sha, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))))
    print("环境: Python %s ｜ 伪 openvr 注入（未安装/未连接真 SteamVR）"
          % sys.version.split()[0])
    print("=" * 78)

    ok_anchor, missing = verify_anchors()
    if ok_anchor:
        print("源码锚点自校验: OK（%d/%d 个证据片段全部定位）"
              % (len(ANCHORS), len(ANCHORS)))
    else:
        print("源码锚点自校验: **缺失 %d 个**（断言不受影响，证据行号标 L?）"
              % len(missing))
        for m in missing:
            print("   -", m)
    print()

    cases = []
    for fn in ALL_TESTS:
        case = None
        try:
            case = fn()
        except Exception:                       # noqa: BLE001
            case = Case(_cid_of(fn), (fn.__doc__ or "").strip().splitlines()[0])
            case.error = traceback.format_exc()
            last = case.error.strip().splitlines()[-1]
            case.check(False, "用例执行时抛出异常：%s" % last[:120])
        cases.append(case)
        if (VERBOSE or not case.ok) and not QUIET:
            print("[%s] %s" % (case.cid, case.title))
            for ok, desc in case.checks:
                print("   %s %s" % ("✓" if ok else "✗", desc))
            if not case.checks and not case.error:
                print("   （无断言）")
            if case.error:
                print("   ! 用例执行异常:\n" + case.error)
            print()

    print(render_table(cases))
    total = len(cases)
    passed = sum(1 for c in cases if c.ok)
    failed = total - passed
    print()
    print("汇总: 共 %d 条 ｜ PASS %d ｜ FAIL %d" % (total, passed, failed))
    if failed:
        print("失败用例: " + ", ".join(c.cid for c in cases if not c.ok))
    print()
    print("结果标签行（供自动比对）: RESULT: "
          + " ".join("%s=%s" % (c.cid, "PASS" if c.ok else "FAIL") for c in cases))
    if not QUIET:
        print()
        print("附: 证据源码锚点（vr_overlay.py，行号运行时实查）")
        for name in ANCHORS:
            print("  %-11s %-26s | %s"
                  % (anchor_text(name), name, anchor_src(name)[:68]))
    sha_end, _ = source_fingerprint()
    if sha_end != sha:
        print()
        print("⚠ 测试期间 vr_overlay.py 被改动（%s → %s），本结论对应开始时的版本。"
              % (sha, sha_end))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
