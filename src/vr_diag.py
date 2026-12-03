#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VR 头显字幕诊断工具（vr_diag.py）

用途：当「讯飞语音翻译器」的 VR 头显字幕在头显里看不见时，用本脚本**一次定位**
是哪一层出问题（init / overlay 创建 / 渲染上传 / 可见性 / 位置朝向）。

用法：双击 `VR字幕诊断.bat`，或在项目目录命令行执行：
    python vr_diag.py

特性：
  - 无 GUI 依赖，控制台运行；全程同时写入同目录 `vr_diag_log.txt`。
  - 分层输出每一步 OK/FAIL，失败只记不崩。
  - 渲染「自描述」测试图案：图案里直接印着当前【变体编号】，这样用户戴着头显
    就能读出是哪一步在显示（无需看桌面控制台）。
  - 位置/朝向扫查：依次测试 5 个候选位姿（含 -Z 与 +Z 方向、相对头显与绝对世界、
    以及绕 Y 轴 180° 翻转），逐个显示，用户只要记住头显里出现的是哪个变体。

参数（可选）：
  --seconds N   每个变体保持秒数（默认 6）
  --no-sweep    跳过位置扫查，只在当前 App 位姿显示一次
  --no-prompt   结束时不做交互提问

本脚本内的 openvr 调用顺序 / 参数 / 矩阵公式，与 `vr_overlay.py` 的
`VROverlayManager.start()` **完全一致**（参数直接取自 VROverlayManager.DEFAULTS）。
"""
import datetime
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback

# ---------------------------------------------------------------- 初始化
_HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(_HERE, "vr_diag_log.txt")
sys.path.insert(0, _HERE)

# init 候选模式（与 vr_overlay.VR_INIT_MODES 保持一致；每项：label / 常量名 / startup）
try:
    from vr_overlay import VR_INIT_MODES as _VR_MODES, VR_INIT_TIMEOUT as _VR_TO
    INIT_MODES = [{"label": l, "apptype_name": a, "startup": s} for (l, a, s) in _VR_MODES]
    DEFAULT_INIT_TIMEOUT = float(_VR_TO)
except Exception:
    INIT_MODES = [
        {"label": "Background（VRCT配方·无参数）", "apptype_name": "VRApplication_Background", "startup": None},
        {"label": "Overlay+应用名", "apptype_name": "VRApplication_Overlay", "startup": "xunfei.translator"},
        {"label": "Background+应用名", "apptype_name": "VRApplication_Background", "startup": "xunfei.translator"},
        {"label": "Overlay（旧行为·无startup info）", "apptype_name": "VRApplication_Overlay", "startup": None},
    ]
    DEFAULT_INIT_TIMEOUT = 15.0
PROBE_SENTINEL = "INIT_PROBE_RESULT:"

_log_file = None
_call_count = {"n": 0}          # overlay 方法调用计数（退出时报告）


def log(msg=""):
    """同时打印到控制台与日志文件（任何情况都不抛异常）。"""
    try:
        print(msg)
    except Exception:
        try:
            print(str(msg).encode("utf-8", "replace").decode("utf-8", "replace"))
        except Exception:
            pass
    try:
        if _log_file is not None:
            _log_file.write(str(msg) + "\n")
            _log_file.flush()
    except Exception:
        pass


def hr(title=""):
    log("")
    log("=" * 66)
    if title:
        log("== " + title)
        log("=" * 66)


def _open_log():
    global _log_file
    try:
        _log_file = open(LOG_PATH, "w", encoding="utf-8", errors="replace")
    except Exception:
        _log_file = None


# ---------------------------------------------------------------- 参数与常量
def _load_defaults():
    """从 vr_overlay.py 读取与 App 完全一致的默认参数；失败则用内联兜底。"""
    fallback = {
        "width_meters": 1.2, "distance": 1.5, "horizontal": 0.0, "vertical": -0.12,
        "opacity": 1.0, "font_size": 34, "tex_width": 1024, "tex_height": 512,
        "max_lines": 6, "show_mode": "双语", "channel_order": "RGBA",
    }
    sort_order, flag_ns = 100, 16384
    try:
        import vr_overlay as V
        d = dict(V.VROverlayManager.DEFAULTS)
        sort_order = int(getattr(V.VROverlayManager, "SORT_ORDER", 100))
        flag_ns = int(getattr(V.VROverlayManager, "FLAG_SORT_WITH_NON_SCENE_FALLBACK", 16384))
        fallback.update(d)
    except Exception as e:
        log(f"[警告] 无法从 vr_overlay 读取默认值（{e}），使用内联兜底值")
    return fallback, sort_order, flag_ns


def parse_args(argv):
    opts = {"seconds": 6, "sweep": True, "prompt": True,
            "probe_init": False, "init_mode": 0,
            "init_timeout": DEFAULT_INIT_TIMEOUT}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--no-sweep":
            opts["sweep"] = False
        elif a == "--no-prompt":
            opts["prompt"] = False
        elif a == "--probe-init":
            opts["probe_init"] = True
        elif a == "--seconds" and i + 1 < len(argv):
            try:
                opts["seconds"] = max(1, int(argv[i + 1]))
            except Exception:
                pass
            i += 1
        elif a == "--init-mode" and i + 1 < len(argv):
            try:
                opts["init_mode"] = int(argv[i + 1])
            except Exception:
                pass
            i += 1
        elif a == "--init-timeout" and i + 1 < len(argv):
            try:
                opts["init_timeout"] = max(2.0, float(argv[i + 1]))
            except Exception:
                pass
            i += 1
        i += 1
    return opts


# ---------------------------------------------------------------- init 探测
def _init_inprocess(mode, timeout):
    """在子线程里用指定模式 init（带超时）。返回 (status, detail)，status ∈ OK/FAIL/TIMEOUT。"""
    import openvr
    apptype = getattr(openvr, mode["apptype_name"], None)
    if apptype is None:
        return "FAIL", f"绑定缺少常量 {mode['apptype_name']}"
    box = {"done": False, "err": None}

    def _w():
        try:
            if mode["startup"] is None:
                openvr.init(apptype)
            else:
                openvr.init(apptype, mode["startup"])
            box["done"] = True
        except Exception as e:  # noqa: BLE001
            box["err"] = e

    t = threading.Thread(target=_w, daemon=True)
    t.start()
    t.join(timeout)
    if box["done"]:
        return "OK", ""
    if box["err"] is not None:
        return "FAIL", f"{type(box['err']).__name__}: {box['err']}"
    return "TIMEOUT", f"init 超时（超过 {timeout:g}s 未返回，疑似阻塞）"


def probe_mode_in_subprocess(idx, timeout):
    """把「用模式 idx 做 init」放到独立子进程执行并强制超时，返回 (status, detail)。

    用子进程隔离的原因：若某个 init 卡死并持有 openvr 内部锁，同进程内的后续
    init 尝试会一起卡住；独立进程可被干净地 kill，且不影响下一个模式的尝试。
    """
    cmd = [sys.executable, os.path.abspath(__file__),
           "--probe-init", "--init-mode", str(idx), "--init-timeout", str(timeout)]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except Exception as e:
        return "SPAWN_FAIL", str(e)
    try:
        out, _ = p.communicate(timeout=timeout + 6)
    except subprocess.TimeoutExpired:
        try:
            p.kill()
        except Exception:
            pass
        try:
            p.communicate(timeout=5)
        except Exception:
            pass
        return "TIMEOUT", f"子进程超过 {timeout + 6:.0f}s 未结束（init 阻塞）"
    text = _decode_bytes(out)
    m = re.search(r"INIT_PROBE_RESULT:(\{.*?\})", text)
    if not m:
        return "NOPARSE", (text.strip()[-200:] or "(子进程无输出)")
    try:
        d = json.loads(m.group(1))
        return d.get("status", "?"), d.get("detail", "")
    except Exception:
        return "NOPARSE", text.strip()[-200:]


def probe_main(idx, timeout):
    """子进程探针入口：只做一次 init，打印结果标记后退出（不写日志文件）。"""
    if idx < 0 or idx >= len(INIT_MODES):
        print(PROBE_SENTINEL + json.dumps({"status": "BAD_MODE", "detail": str(idx)},
                                          ensure_ascii=False))
        return 0
    status, detail = _init_inprocess(INIT_MODES[idx], timeout)
    print(PROBE_SENTINEL + json.dumps(
        {"mode": idx, "status": status, "detail": detail}, ensure_ascii=False))
    if status == "OK":
        try:
            import openvr
            openvr.shutdown()
        except Exception:
            pass
    return 0


# ---------------------------------------------------------------- 环境检查
def _decode_bytes(b):
    """稳健解码子进程输出（中文 Windows 的 tasklist 是 GBK，非 UTF-8）。"""
    if b is None:
        return ""
    for enc in ("utf-8", "gbk", "cp936", "latin-1"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return b.decode("ascii", "replace")


def check_steamvr_processes():
    names = ["vrserver.exe", "vrmonitor.exe", "vrcompositor.exe"]
    found = {}
    for n in names:
        running = None
        try:
            # 用字节捕获再自行解码：避免 text=True 在 GBK 输出上抛 UnicodeDecodeError
            out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {n}"],
                                 capture_output=True, timeout=12)
            text = _decode_bytes(out.stdout).lower()
            running = n.lower() in text
        except Exception:
            running = None
        found[n] = running
        tag = "运行中" if running is True else ("未运行" if running is False else "无法检测")
        log(f"    - {n:18s}: {tag}")
    return found


def _monitor_running():
    """检测 SteamVR 监控进程（vrmonitor.exe）是否在运行。

    优先用 psutil；无 psutil 时回退 tasklist 子进程（字节捕获 + 多编码容错解码，
    规避中文 Windows 的 GBK 输出）。返回 True/False/None(None=无法判定)。
    """
    name = "vrmonitor.exe"
    try:
        import psutil
        want = name.lower()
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
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}"],
                             capture_output=True, timeout=12)
        text = _decode_bytes(out.stdout).lower()
        return name.lower() in text
    except Exception:
        return None


def wait_steamvr_ready(timeout=30.0, interval=2.0):
    """init 前轮询等待 SteamVR 就绪（vrmonitor.exe 出现），最多 timeout 秒。

    参照 VRCT：先等 SteamVR 起来再 init 可提高成功率。超时后**仍继续探测**。
    """
    deadline = time.monotonic() + timeout
    announced = False
    while True:
        st = _monitor_running()
        if st is True:
            if announced:
                log("    已检测到 SteamVR（vrmonitor.exe）就绪，继续。")
            return True
        if st is None:
            log("    [--] 无法检测 SteamVR 进程，跳过就绪等待。")
            return True
        if time.monotonic() >= deadline:
            log(f"    [!] 等待 SteamVR 就绪超时（{timeout:g}s），仍继续探测。")
            return False
        if not announced:
            log("    等待 SteamVR 就绪（vrmonitor.exe）…  请先启动 SteamVR。")
            announced = True
        time.sleep(interval)


# ---------------------------------------------------------------- 图案渲染
def _load_font(size):
    try:
        from PIL import ImageFont
    except Exception:
        return None
    for p in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\msyhbd.ttc",
              r"C:\Windows\Fonts\simhei.ttf", r"C:\Windows\Fonts\simsun.ttc",
              r"C:\Windows\Fonts\arial.ttf"):
        try:
            if os.path.exists(p):
                return ImageFont.truetype(p, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def render_pattern(title, subtitle):
    """渲染「自描述」测试图案（大字标题 + 边框 + 副标题 + 时间）。

    与 vr_overlay.py 的 _compose_image 同一思路（不透明背景 + RGBA）。
    """
    from PIL import Image, ImageDraw
    W, H = 1024, 512
    img = Image.new("RGBA", (W, H), (16, 16, 24, 255))   # 不透明深色底
    d = ImageDraw.Draw(img)
    d.rectangle([4, 4, W - 5, H - 5], outline=(255, 215, 0, 255), width=6)

    fb = _load_font(84)
    fs = _load_font(36)
    ft = _load_font(26)

    def center(text, y, font, fill):
        try:
            w = d.textlength(text, font=font)
        except Exception:
            w = len(text) * 40
        d.text(((W - w) / 2, y), text, font=font, fill=fill)

    center(title, 110, fb, (120, 255, 170, 255))
    center(subtitle, 250, fs, (140, 220, 255, 255))
    center("如果你能看到这个方框，说明 Overlay 显示成功", 360, ft, (255, 255, 255, 255))
    center(datetime.datetime.now().strftime("%H:%M:%S"), 430, ft, (200, 200, 200, 255))
    return img


# ---------------------------------------------------------------- 位姿矩阵
def make_matrix(x, y, z, yaw_deg=0.0):
    """构造 HmdMatrix34_t：单位旋转 + 平移，可选绕 Y 轴旋转 yaw_deg 度。

    yaw=0 时与 vr_overlay.py 的 _apply_transform_locked 完全一致
    （平移分量写入 m[0][3]/m[1][3]/m[2][3]，右+x / 上+y / 前-z）。
    """
    import openvr
    c = math.cos(math.radians(yaw_deg))
    s = math.sin(math.radians(yaw_deg))
    m = openvr.HmdMatrix34_t()
    m.m[0][0] = c;  m.m[0][1] = 0.0; m.m[0][2] = s;  m.m[0][3] = float(x)
    m.m[1][0] = 0.0; m.m[1][1] = 1.0; m.m[1][2] = 0.0; m.m[1][3] = float(y)
    m.m[2][0] = -s; m.m[2][1] = 0.0; m.m[2][2] = c;  m.m[2][3] = float(z)
    return m


# ---------------------------------------------------------------- 主流程
def main():
    opts = parse_args(sys.argv[1:])
    _open_log()
    hr("VR 头显字幕诊断  vr_diag.py")
    log("时间: " + datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    log("日志文件: " + LOG_PATH)
    log("提示：请先**戴好头显**、确认 SteamVR 已运行，再观察头显画面。")

    stats = {"init_ok": False, "init_mode": None, "init_modes": [],
             "overlay_ok": False, "texture_via": "",
             "show_ok": False, "visible_readback": None, "variant_visible": ""}

    # ---- [0] 环境 ----
    hr("[0] 环境检查")
    log(f"    Python: {sys.version.split()[0]}  ({sys.executable})")
    log(f"    脚本目录: {_HERE}")
    try:
        import openvr
        log(f"    openvr: 已导入，版本 {getattr(openvr, '__version__', '?')}")
        try:
            log(f"    isRuntimeInstalled(): {bool(openvr.isRuntimeInstalled())}")
        except Exception as e:
            log(f"    isRuntimeInstalled() 失败: {e}")
    except Exception as e:
        log(f"    [FAIL] 无法导入 openvr: {type(e).__name__}: {e}")
        log("    → 请先安装 openvr：pip install openvr")
        _finish(stats)
        return
    log("    SteamVR 进程：")
    check_steamvr_processes()
    try:
        from PIL import Image  # noqa: F401
        log("    Pillow: 已导入")
    except Exception as e:
        log(f"    [FAIL] 无法导入 Pillow: {e}")
        _finish(stats)
        return

    defaults, sort_order, flag_ns = _load_defaults()
    log(f"    使用参数(与 App 一致): {defaults}  sort={sort_order} flag_ns={flag_ns}")

    overlay = None
    initialized = False
    try:
        # ---- [1] 多模式 init 探测（子进程隔离 + 超时）----
        hr("[1] openvr.init 多模式探测（每模式独立子进程，超时 %gs）" % opts["init_timeout"])
        log("    背景：真机曾出现 openvr.init 长时间阻塞不返回；故每个模式用独立进程 + 强制超时。")
        log("    门控：先等待 SteamVR（vrmonitor.exe）就绪再探测（参照 VRCT 配方）。")
        wait_steamvr_ready()
        best = None
        for idx, mode in enumerate(INIT_MODES):
            status, detail = probe_mode_in_subprocess(idx, opts["init_timeout"])
            tag = {"OK": "[OK]  ", "FAIL": "[FAIL]", "TIMEOUT": "[超时] "}.get(status, "[?]    ")
            log(f"    {tag} 模式{idx} {mode['label']}：{detail or status}")
            stats["init_modes"].append((idx, mode["label"], status, detail))
            if status == "OK" and best is None:
                best = idx
        if best is None:
            log("")
            log("    → 结论：所有 init 模式均失败/超时 —— 这是【环境层】问题（SteamVR / Pico 串流），")
            log("      不是本软件 bug。请先在头显里确认能看到 SteamVR 主界面，再重跑本脚本。")
            stats["init_ok"] = False
            _finish(stats)
            return
        log("")
        log(f"    >>> 可用 init 模式：模式{best}「{INIT_MODES[best]['label']}」")
        stats["init_mode"] = best

        # 在【本进程】用胜出模式正式 init（仍带超时）
        status, detail = _init_inprocess(INIT_MODES[best], opts["init_timeout"])
        if status != "OK":
            log(f"    [FAIL] 本进程用模式{best} init 仍未成功：{status} {detail}")
            _finish(stats)
            return
        initialized = True
        stats["init_ok"] = True
        log(f"    [OK] 本进程 init 成功（模式{best}）")

        # ---- [2] createOverlay ----
        hr("[2] 创建 Overlay")
        overlay = openvr.VROverlay()
        handle = overlay.createOverlay("xunfei.diag.overlay", "讯飞语音翻译器 · 诊断")
        _call_count["n"] += 1
        stats["overlay_ok"] = handle not in (None, 0)
        log(f"    createOverlay -> handle = {handle}" + ("" if stats["overlay_ok"] else "  [警告] handle 为 0！"))

        # ---- [3] 逐项设置（镜像 vr_overlay.start()）----
        hr("[3] 逐项设置（与 vr_overlay.py 完全一致）")

        def try_call(desc, fn):
            _call_count["n"] += 1
            try:
                fn()
                log(f"    [OK]   {desc}")
                return True
            except Exception as e:
                log(f"    [FAIL] {desc} -> {type(e).__name__}: {e}")
                return False

        try_call(f"setOverlayWidthInMeters({defaults['width_meters']})",
                 lambda: overlay.setOverlayWidthInMeters(handle, float(defaults["width_meters"])))
        try_call(f"setOverlayAlpha({defaults['opacity']})",
                 lambda: overlay.setOverlayAlpha(handle, float(defaults["opacity"])))
        try_call(f"setOverlaySortOrder({sort_order})",
                 lambda: overlay.setOverlaySortOrder(handle, int(sort_order)))
        try:
            got = overlay.getOverlaySortOrder(handle)
            log(f"          回读 getOverlaySortOrder = {got}")
        except Exception as e:
            log(f"    [--]   getOverlaySortOrder 不可用: {e}")
        flag = getattr(openvr, "VROverlayFlags_SortWithNonSceneOverlays", flag_ns)
        try_call(f"setOverlayFlag(SortWithNonSceneOverlays={flag}, True)",
                 lambda: overlay.setOverlayFlag(handle, flag, True))

        x = float(defaults["horizontal"]); y = float(defaults["vertical"])
        z = -float(defaults["distance"])
        mat = make_matrix(x, y, z, 0.0)
        try_call(f"setOverlayTransformTrackedDeviceRelative(Hmd, 平移({x},{y},{z}))",
                 lambda: overlay.setOverlayTransformTrackedDeviceRelative(
                     handle, openvr.k_unTrackedDeviceIndex_Hmd, mat))

        # ---- [4] 渲染并上传测试图案 ----
        hr("[4] 渲染测试图案并上传")
        tmp_png = os.path.join(tempfile.gettempdir(), "xunfei_vr_diag.png")

        def upload(title, subtitle):
            """上传一次图案；返回使用的方式字符串。"""
            img = render_pattern(title, subtitle)
            raw = img.tobytes()
            if str(defaults.get("channel_order", "RGBA")).upper() == "BGRA":
                ba = bytearray(raw)
                ba[0::4], ba[2::4] = ba[2::4], ba[0::4]
                raw = bytes(ba)
            _call_count["n"] += 1
            try:
                import ctypes
                buf = ctypes.create_string_buffer(raw, len(raw))
                overlay.setOverlayRaw(handle, buf, img.width, img.height, 4)
                log("    [OK]   setOverlayRaw（直接送像素）")
                return "raw"
            except Exception as e:
                log(f"    [FAIL] setOverlayRaw -> {type(e).__name__}: {e}")
            # 降级：写 PNG + setOverlayFromFile
            try:
                img.save(tmp_png, "PNG")
                _call_count["n"] += 1
                overlay.setOverlayFromFile(handle, tmp_png)
                log(f"    [OK]   setOverlayFromFile（降级，临时图 {tmp_png}）")
                return "file"
            except Exception as e:
                log(f"    [FAIL] setOverlayFromFile -> {type(e).__name__}: {e}")
                return "none"

        stats["texture_via"] = upload("测试字幕 TEST 123", "初始化显示测试")
        log(f"    纹理上传方式: {stats['texture_via'] or 'none'}")

        # ---- [5] showOverlay + 可见性回读 ----
        hr("[5] showOverlay 与可见性回读")
        try:
            _call_count["n"] += 1
            overlay.showOverlay(handle)
            stats["show_ok"] = True
            log("    [OK]   showOverlay")
        except Exception as e:
            log(f"    [FAIL] showOverlay -> {type(e).__name__}: {e}")
        try:
            vis = overlay.isOverlayVisible(handle)
            stats["visible_readback"] = bool(vis)
            log(f"    isOverlayVisible 回读 = {bool(vis)}")
        except Exception as e:
            log(f"    [--]   isOverlayVisible 不可用: {e}")

        # ---- [6] 位置/朝向扫查 ----
        variants = [
            ("A", "HMD相对 前1.5m 下0.12m（当前App位姿）", "rel", (x, y, z), 0.0),
            ("B", "HMD相对 正前方1.5m（无垂直偏移）", "rel", (x, 0.0, z), 0.0),
            ("C", "HMD相对 后方+1.5m（验证 -Z/+Z 方向）", "rel", (x, y, -z), 0.0),
            ("D", "HMD相对 前1.5m + 绕Y轴180°（验证朝向）", "rel", (x, y, z), 180.0),
            ("E", "绝对世界位姿 (0,1.2,-1.5)（helloworld 式）", "abs", (0.0, 1.2, -1.5), 0.0),
        ]
        if opts["sweep"]:
            hr("[6] 位置/朝向扫查 —— 请看头显，记住出现的【变体编号】")
            log(f"    每个变体显示 {opts['seconds']} 秒。图案里的大字就是变体编号。")
            for code, desc, kind, pos, yaw in variants:
                log(f"    >>> 变体 {code}: {desc}  （保持 {opts['seconds']}s）")
                stats["variant_visible"] = code  # 记录最后尝试的
                upload(f"变体 {code}", desc)
                m = make_matrix(pos[0], pos[1], pos[2], yaw)
                _call_count["n"] += 1
                try:
                    if kind == "rel":
                        overlay.setOverlayTransformTrackedDeviceRelative(
                            handle, openvr.k_unTrackedDeviceIndex_Hmd, m)
                    else:
                        overlay.setOverlayTransformAbsolute(
                            handle, getattr(openvr, "TrackingUniverseStanding", 1), m)
                except Exception as e:
                    log(f"        [FAIL] 设置变体 {code} 位姿: {type(e).__name__}: {e}")
                overlay.showOverlay(handle)
                for i in range(opts["seconds"]):
                    time.sleep(1)
                    log(f"        · 变体 {code} 心跳 {i+1}/{opts['seconds']}s")
            log("    扫查结束。")
        else:
            hr("[6] 已跳过扫查（--no-sweep），保持当前位姿显示")
            log(f"    保持 {opts['seconds']} 秒，请看头显。")
            for i in range(opts["seconds"]):
                time.sleep(1)
                log(f"    · 心跳 {i+1}/{opts['seconds']}s")

        # ---- [7] 交互提问 ----
        if opts["prompt"]:
            hr("[7] 结果登记（请回到电脑）")
            try:
                ans = input("你在头显中看到测试字幕了吗？看到的变体编号（A/B/C/D/E/都没看到）：")
            except Exception:
                ans = ""
            stats["variant_visible"] = (ans or "").strip()
            log(f"    用户回答: {stats['variant_visible'] or '(空)'}")

    except Exception:
        hr("[异常] 未预期的错误")
        log(traceback.format_exc())
    finally:
        # ---- [8] 清理 ----
        try:
            if overlay is not None and stats["overlay_ok"]:
                try:
                    overlay.destroyOverlay(handle)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            if initialized:
                openvr.shutdown()
        except Exception:
            pass

    _finish(stats)


def _finish(stats):
    hr("[汇总] 分层诊断结论")
    log(f"    [0] openvr 导入 ........ {'OK' if stats else '见上方'}")
    log(f"    [1] init ............... {'OK' if stats['init_ok'] else 'FAIL'}"
        f"  可用模式={stats.get('init_mode')}")
    for (idx, label, status, detail) in stats.get("init_modes", []):
        log(f"          模式{idx} {label}: {status} {detail}")
    log(f"    [2] createOverlay ...... {'OK' if stats['overlay_ok'] else 'FAIL'}")
    log(f"    [4] 纹理上传 ........... {stats['texture_via'] or 'FAIL'}")
    log(f"    [5] showOverlay ........ {'OK' if stats['show_ok'] else 'FAIL'}  "
        f"可见性回读={stats['visible_readback']}")
    log(f"    [6] 用户看到的变体 ..... {stats['variant_visible'] or '(未记录)'}")
    log(f"    overlay 方法调用次数 ... {_call_count['n']}")
    log("")
    log("对照解读：")
    log("  · init 就 FAIL           → SteamVR/头显/串流问题（先解决环境）")
    log("  · 纹理上传 none          → 贴图没送到 overlay（看不见的根因）")
    log("  · showOverlay FAIL       → overlay 未显示")
    log("  · 只有某变体可见         → 位置/朝向问题（据编号即可确认 -Z/+Z 或旋转）")
    log("  · 全部 None 不可见       → overlay 层被遮挡/渲染顺序问题")
    log(f"\n完整日志已写入：{LOG_PATH}")
    try:
        if _log_file is not None:
            _log_file.flush()
    except Exception:
        pass


if __name__ == "__main__":
    try:
        _argv = sys.argv[1:]
        if "--probe-init" in _argv:
            # 子进程探针模式：只做一次 init，不写日志文件
            _o = parse_args(_argv)
            sys.exit(probe_main(_o["init_mode"], _o["init_timeout"]))
        main()
    except Exception:
        try:
            traceback.print_exc()
        except Exception:
            pass
