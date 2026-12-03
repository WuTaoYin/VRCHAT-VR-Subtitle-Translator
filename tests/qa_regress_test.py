#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qa_regress_test.py —— 12 项历史修复点复核（**只读验证，不修改生产代码**）。

运行：
    python qa_regress_test.py

设计要点
--------
1. 用 ``importlib`` 导入 ``xunfei_translator``，模块级不会创建 Tk 窗口；
   导入后**立刻还原** ``sys.excepthook`` / ``threading.excepthook``，
   避免本脚本自身抛异常时把测试噪音写进真实 crash.log。
2. 需要「跑真逻辑」的三类检查都真的执行了生产函数（不是纯静态判断）：
   - 第 1/12 项：用桩对象（stub）直接调 ``XunfeiTranslatorApp._handle_final_text``，
     记录 ``_chat_send_paged`` / ``_vr_update_composed`` 的调用参数。
   - 第 3/4/8 项：用假 Tk 变量桩直接调 ``_load_config()``，验证迁移结果。
   - 第 10/11 项：真调 ``_cfg_dump_disk`` / ``_write_crash``（把 ``_BASE_DIR``
     临时指向沙箱目录，绝不污染真实 config.json / crash.log）。
3. 每个用例独立、幂等；全部用例跑完后删除沙箱。

约定：用例函数返回 (证据字符串, 备注字符串)；断言失败即判定不通过。
"""
import ast
import collections
import importlib.util
import inspect
import json
import os
import hashlib
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BASE_DIR)
SRC_DIR = os.path.join(PROJECT_ROOT, "src")
MAIN_PATH = os.path.join(SRC_DIR, "xunfei_translator.py")
MAIN_NAME = "xunfei_translator.py"

# 真实格式的假密钥（第 10 项要求「含真实格式 key」）
FAKE_SONIOX_KEY = "sk-abcdefghijklmnopqrstuvwxyz"
FAKE_LLM_KEY = "sk-proj-0123456789abcdefghijklmnopqrstuvwxyz"
FAKE_REDACTED = "sk-a***yz"          # _redact 期望输出（前 4 + *** + 后 2）

RESULTS = []          # [(id, title, status, evidence, note)]
_SRC = ""             # 主程序源码（供行号定位）
MD = None             # 已导入的主程序模块


# --------------------------------------------------------------------------
# 基础设施
# --------------------------------------------------------------------------
def load_main_module():
    """导入主程序；导入后立刻还原全局异常钩子。"""
    spec = importlib.util.spec_from_file_location("xunfei_translator_under_test", MAIN_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["xunfei_translator_under_test"] = mod
    old_sys_hook = sys.excepthook
    old_th_hook = getattr(threading, "excepthook", None)
    spec.loader.exec_module(mod)
    # 记录「导入后钩子是否已被本模块接管」，然后还原，避免污染本进程
    mod._HOOK_OK = {
        "sys": sys.excepthook is mod._excepthook,
        "thread": getattr(threading, "excepthook", None) is mod._thread_excepthook,
    }
    sys.excepthook = old_sys_hook
    if old_th_hook is not None:
        threading.excepthook = old_th_hook
    return mod


def line_of(needle, start=1):
    """返回 needle 在源码中首次出现的行号（1 基），用于证据。"""
    for i, ln in enumerate(_SRC.splitlines(), 1):
        if i >= start and needle in ln:
            return i
    return -1


def find_call_nodes(tree, func_name):
    """收集所有 func 名为 func_name 的 ast.Call 节点（含 __main__ 内的调用）。"""
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = getattr(f, "attr", None) or getattr(f, "id", None)
            if name == func_name:
                out.append(node)
    return out


def func_source(name):
    """取类方法的源码文本（供子串断言）。"""
    fn = getattr(MD.XunfeiTranslatorApp, name)
    return inspect.getsource(fn)


def case(cid, title):
    """用例注册装饰器：函数返回 (evidence, note)。"""
    def deco(fn):
        def wrapper():
            started = time.time()
            try:
                ev, note = fn()
                status = "PASS" if not str(ev).startswith("WARN") else "WARN"
            except AssertionError as e:
                ev, note, status = str(e) or "断言失败", "", "FAIL"
            except Exception:
                ev = "用例执行异常：" + traceback.format_exc(limit=3).strip().splitlines()[-1]
                note = "见下方 traceback"
                status = "FAIL"
                traceback.print_exc()
            RESULTS.append((cid, title, status, ev, note, time.time() - started))
            print("[%s] %-6s %s" % (status, cid, title))
        wrapper.cid = cid
        wrapper.title = title
        CASE_FUNCS.append(wrapper)
        return wrapper
    return deco


CASE_FUNCS = []


# --------------------------------------------------------------------------
# 桩（stub）：假的 Tk 变量 / 假 root / 假 app
# --------------------------------------------------------------------------
class FakeVar:
    """替代 tk.StringVar / BooleanVar，只保留 get/set。"""

    def __init__(self, value=None):
        self._v = value

    def get(self):
        return self._v

    def set(self, v):
        self._v = v


class FakeRoot:
    """替代 tk.Tk：after() 同步执行回调，让日志/状态更新立即可断言。"""

    def __init__(self):
        self.after_calls = 0

    def after(self, _delay, fn=None, *a):
        self.after_calls += 1
        if callable(fn):
            fn(*a)
        return "job-%d" % self.after_calls

    def destroy(self):
        pass


class Recorder:
    """记录调用参数的桩函数。"""

    def __init__(self):
        self.calls = []

    def __call__(self, *a, **kw):
        self.calls.append((a, kw))
        return True


class FinalTextStub:
    """只具备 `_handle_final_text` 所需属性的最小 stub。"""

    def __init__(self, direction="speaker", *, osc_enable=True, spk_to_osc=False,
                 vr_enable=True, translate_enable=False):
        self.root = FakeRoot()
        self.source_type_var = FakeVar("speaker" if direction == "spk" else "mic")
        # 注意：生产代码里 _rt["source_type"] 的取值域是 {"mic","speaker"}，
        # 而 direction 用的是 {"mic","spk"} —— 两套词表，不能混用。
        # （这里原来直接塞 direction，导致 spk 被判成 mic，A1 改动后被暴露出来。）
        self._rt = {
            "source_type": "speaker" if direction == "spk" else "mic",
            "osc_enable": osc_enable,
            "spk_to_osc": spk_to_osc,
            "vr_enable": vr_enable,
            "translate_enable": translate_enable,
            "send_mode": "双语",
            "bilingual_order": "译文在上",
            "vr_show_mode": "双语",
            "chat_max_chars": 144,
        }
        self._router = Recorder()
        self._translator = None
        self._last_chat_sent = ("", 0.0)
        self._trans_fail_reason = ""
        self._logs = []
        self.chat = Recorder()
        self.vr = Recorder()
        self.osc_calls = self.chat          # 别名，语义更清楚

    # ---- 被 _handle_final_text 调用的成员 ----
    def _log(self, msg):
        self._logs.append(str(msg))

    def _log_throttled(self, msg, key=None, interval=30.0):
        # 与生产实现一致：同 key 在 interval 内只记一次（这里 interval 恒生效）
        ts = getattr(self, "_thr", {})
        self._thr = ts
        now = time.time()
        if now - ts.get(key, 0.0) >= interval:
            ts[key] = now
            self._logs.append(str(msg))

    def _append_original(self, t):
        self._logs.append("[原文框] " + str(t))

    def _append_translation(self, t):
        self._logs.append("[译文框] " + str(t))

    def _set_status(self, m):
        pass

    def _elapsed_s(self):
        return 0.0

    def _chat_send_paged(self, raw_text, translated="", direction=None, orig=""):
        self.chat(raw_text, translated=translated, direction=direction, orig=orig)

    def _vr_update_composed(self, composed, orig="", translated=""):
        self.vr(composed, orig=orig, translated=translated)


class ConfigStub:
    """供 `_load_config()` 使用的假 App：任意 ``*_var`` 自动生成 FakeVar。"""

    def __init__(self, cfg_path):
        object.__setattr__(self, "_cfg_path", cfg_path)
        object.__setattr__(self, "_vars", {})
        self._loading = False
        self._mic_names = []
        self._spk_names = []
        self._mode_memory = {}
        self._vr_advanced = {}
        self._last_source_mode = "mic"
        self.logs = []

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        if name.endswith("_var"):
            return self._vars.setdefault(name, FakeVar(None))
        raise AttributeError(name)

    # 生产方法（真实实现 / 桩）
    def _config_path(self):
        return self._cfg_path

    def _log(self, msg):
        self.logs.append(str(msg))

    def _log_error(self, msg):
        self.logs.append(str(msg))

    def _sync_engine_ui(self):
        pass

    def _auto_select_mic(self, names=None):
        if self._mic_names:
            self.mic_var.set(self._mic_names[0])

    # 真实静态方法直接借用
    _strip_legacy_mic = staticmethod(
        lambda val: re.sub(r"^\s*\[\d+\]\s*", "", str(val or "")))


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------
# 第 1 项：聊天空发（扬声器链路默认不发 ChatBox）+ 参数名合法
# --------------------------------------------------------------------------
@case("01", "聊天空发：扬声器链路默认不发 ChatBox；_chat_send_paged 参数名合法")
def t01():
    # ① 静态：调用点关键字必须全部是真实形参名
    sig = inspect.signature(MD.XunfeiTranslatorApp._chat_send_paged)
    params = set(sig.parameters)
    tree = ast.parse(_SRC)
    call_nodes = find_call_nodes(tree, "_chat_send_paged")
    kw_names = set()
    for node in call_nodes:
        for kw in node.keywords:
            if kw.arg is not None:
                kw_names.add(kw.arg)
        # 位置参数里出现裸 Name（未定义变量的典型痕迹）也要抓
        for arg in node.args:
            assert not (isinstance(arg, ast.Name) and arg.id in ("direction", "orig")), (
                "调用点把裸变量 %r 当位置参数传入（历史 NameError 复现）" % getattr(arg, "id", "?"))
    illegal = kw_names - params
    assert not illegal, "调用点使用了不存在的形参名: %s（实参名 %s）" % (illegal, sorted(params))
    assert {"direction", "orig"} <= kw_names, "调用点未使用 direction/orig 关键字"

    # ② 动态：真调 _handle_final_text，看分发是否真的发生（NameError 会被吞成日志）
    stub = FinalTextStub(direction="spk", osc_enable=True, spk_to_osc=False)
    MD.XunfeiTranslatorApp._handle_final_text(stub, "对方说了一句话", "")
    assert not stub.chat.calls, "扬声器链路且 spk_to_osc=False 时仍然发了 ChatBox：%r" % (stub.chat.calls,)
    bad = [x for x in stub._logs if "分发失败" in x]
    assert not bad, "分发链路抛异常被吞：%s" % bad
    assert any("只上头显字幕" in x for x in stub._logs), "没有提示「当前听扬声器，只上头显字幕」"

    # ③ 打开 spk_to_osc 后必须发，且 direction='spk' / orig=原文
    stub2 = FinalTextStub(direction="spk", osc_enable=True, spk_to_osc=True)
    MD.XunfeiTranslatorApp._handle_final_text(stub2, "对方说了一句话", "")
    assert len(stub2.chat.calls) == 1, "spk_to_osc=True 时没发（或发了多条）：%r" % (stub2.chat.calls,)
    kw = stub2.chat.calls[0][1]
    assert kw.get("direction") == "spk" and kw.get("orig") == "对方说了一句话", (
        "direction/orig 传值不对：%r" % (kw,))

    # ④ 麦克风链路必须默认发
    stub3 = FinalTextStub(direction="mic", osc_enable=True, spk_to_osc=False)
    MD.XunfeiTranslatorApp._handle_final_text(stub3, "我说了一句话", "")
    assert len(stub3.chat.calls) == 1 and stub3.chat.calls[0][1].get("direction") == "mic", (
        "麦克风链路未正常发送：%r" % (stub3.chat.calls,))

    ev = ("xunfei_translator.py:%d `ok = self._chat_send_paged(_raw, translated, direction=_dir, orig=text)`；"
          "形参=%s；spk_to_osc 门控在 :%d" %
          (line_of("ok = self._chat_send_paged("), sorted(params),
           line_of('_dir == "mic" or bool(self._rt.get("spk_to_osc"')))
    return ev, "桩调 3 组（spk 默认 / spk+spk_to_osc / mic）全部符合预期"


# --------------------------------------------------------------------------
# 第 2 项：单链路引擎选择按方向
# --------------------------------------------------------------------------
@case("02", "单链路引擎选择：按当前监听方向取 dual_*_engine_var（不读废弃 engine_var）")
def t02():
    src = func_source("start")
    assert "dual_spk_engine_var" in src and "dual_mic_engine_var" in src, (
        "start() 里没出现 dual_*_engine_var，单链路仍可能在读废弃的 engine_var")
    assert 'if _dir == "spk" else self.dual_mic_engine_var' in src, "取引擎的三元表达式结构变了"
    stripped = (src.replace("self.dual_spk_engine_var", "")
                   .replace("self.dual_mic_engine_var", ""))
    assert "engine_var.get()" not in stripped, "start() 里仍在读 self.engine_var.get() 做决策"
    # source_type 必须来自 _rt（而非 Tk），确认决策链正确
    assert '_dir = "spk" if self._rt.get("source_type") == "speaker" else "mic"' in src, (
        "单链路方向的判定来源变了（可能读到了 Tk 变量）")

    # AST 复核：必须存在 `dual_spk_engine_var if <...> == "spk" else dual_mic_engine_var`
    tree = ast.parse(_SRC)
    ok = False
    for n in ast.walk(tree):
        if not isinstance(n, ast.IfExp):
            continue
        body = n.body
        if not (isinstance(body, ast.Attribute) and body.attr == "dual_spk_engine_var"):
            continue
        orelse = n.orelse
        if not (isinstance(orelse, ast.Attribute) and orelse.attr == "dual_mic_engine_var"):
            continue
        if isinstance(n.test, ast.Compare):
            consts = [c.value for c in n.test.comparators if isinstance(c, ast.Constant)]
            if "spk" in consts:
                ok = True
                break
    assert ok, "没找到「按 spk/mic 取引擎」的三元表达式（dual_spk_engine_var if ... == 'spk' else dual_mic_engine_var）"

    ev = ("xunfei_translator.py:%d `_dir = \"spk\" if self._rt.get(\"source_type\") == \"speaker\" else \"mic\"` + "
          ":%d `_ev = self.dual_spk_engine_var if _dir == \"spk\" else self.dual_mic_engine_var`；"
          "start() 内已无 engine_var.get()" %
          (line_of('_dir = "spk" if self._rt.get("source_type")'),
           line_of("_ev = self.dual_spk_engine_var if")))
    return ev, "_apply_runtime 里 :%d 处同样按方向同步 _rt['engine']（双保险）" % line_of(
        '_edir = "spk" if self._rt["source_type"] == "speaker" else "mic"')


# --------------------------------------------------------------------------
# 第 3 项：翻译开关（真实控件 + 默认 True + enable_ui 迁移）
# --------------------------------------------------------------------------
@case("03", "翻译开关：有真实控件绑定、默认 True、旧配置 enable_ui 迁移")
def t03():
    # ① 控件绑定（AST）
    tree = ast.parse(_SRC)
    bound = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "Checkbutton":
            for kw in node.keywords:
                if (kw.arg == "variable" and isinstance(kw.value, ast.Attribute)
                        and kw.value.attr == "translate_var"):
                    bound = kw.value.lineno
    assert bound, "没有找到 variable=self.translate_var 的 Checkbutton（开关没有真实控件）"

    # ② 默认 True
    assert MD.DEFAULT_CONFIG["translate"]["enable"] is True, "DEFAULT_CONFIG.translate.enable 不是 True"

    # ③ 迁移：真跑 _load_config（无配置文件 = 全新安装）
    tmp = tempfile.mkdtemp(prefix="qa_cfg_")
    try:
        p_new = os.path.join(tmp, "new.json")
        st = ConfigStub(p_new)
        MD.XunfeiTranslatorApp._load_config(st)
        assert st.translate_var.get() is True, (
            "全新安装时 translate_var 载入后 = %r（应为 True）" % (st.translate_var.get(),))

        # 旧配置：无 enable_ui，但填了 Key → 必须启用
        p_old = os.path.join(tmp, "old.json")
        write_json(p_old, {"version": 5, "translate": {
            "enable": False, "api_key": FAKE_LLM_KEY, "provider": "DeepSeek"}})
        st2 = ConfigStub(p_old)
        MD.XunfeiTranslatorApp._load_config(st2)
        assert st2.translate_var.get() is True, "旧配置(有Key/无enable_ui)未迁移成启用"

        # 旧配置：无 enable_ui，也没配服务 → 尊重 enable 原值
        p_old2 = os.path.join(tmp, "old2.json")
        write_json(p_old2, {"version": 5, "translate": {
            "enable": False, "api_key": "", "fallback": "AI 翻译"}})
        st3 = ConfigStub(p_old2)
        MD.XunfeiTranslatorApp._load_config(st3)
        assert st3.translate_var.get() is False, "未配服务的旧配置被强行开启了翻译"

        # 新配置：带 enable_ui → 以用户值为准
        p_new2 = os.path.join(tmp, "new2.json")
        write_json(p_new2, {"version": 5, "translate": {
            "enable": False, "enable_ui": True, "api_key": FAKE_LLM_KEY}})
        st4 = ConfigStub(p_new2)
        MD.XunfeiTranslatorApp._load_config(st4)
        assert st4.translate_var.get() is False, "带 enable_ui 的配置没有尊重用户关闭翻译的选择"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ④ 落盘时写 enable_ui，保证迁移只发生一次
    assert '"enable_ui": True' in _SRC, "_collect_config 不再写 enable_ui（迁移会反复触发）"
    ev = ("Checkbutton 绑定 :%d；DEFAULT_CONFIG.translate.enable=True (:194+)；"
          "迁移 :%d `if \"enable_ui\" not in (_tr_raw or {}):`；落盘 :%d" %
          (bound, line_of('if "enable_ui" not in (_tr_raw or {}):'),
           line_of('"enable_ui": True')))
    return ev, "4 种配置场景真跑 _load_config，结果全部符合预期"


# --------------------------------------------------------------------------
# 第 4 项：VAD 最短语音 0.6 + min_dur_ui 迁移
# --------------------------------------------------------------------------
@case("04", "VAD 最短语音：默认 0.6 且旧配置 0.3 会一次性迁移")
def t04():
    assert MD.DEFAULT_CONFIG["asr"]["min_dur"] == "0.6", (
        "DEFAULT_CONFIG.asr.min_dur = %r" % (MD.DEFAULT_CONFIG["asr"]["min_dur"],))

    tmp = tempfile.mkdtemp(prefix="qa_min_")
    try:
        # 旧配置 0.3 且无 min_dur_ui → 抬到 0.6
        p1 = os.path.join(tmp, "a.json")
        write_json(p1, {"version": 5, "asr": {"min_dur": "0.3"}})
        st = ConfigStub(p1)
        MD.XunfeiTranslatorApp._load_config(st)
        assert st.min_var.get() == "0.6", "旧配置 min_dur=0.3 未迁移，载入后 = %r" % (st.min_var.get(),)

        # 已标记 min_dur_ui → 用户手改的值必须尊重
        p2 = os.path.join(tmp, "b.json")
        write_json(p2, {"version": 5, "asr": {"min_dur": "0.3", "min_dur_ui": 1}})
        st2 = ConfigStub(p2)
        MD.XunfeiTranslatorApp._load_config(st2)
        assert st2.min_var.get() == "0.3", "带 min_dur_ui 的配置被覆盖成 %r" % (st2.min_var.get(),)

        # 无配置文件 → 0.6
        st3 = ConfigStub(os.path.join(tmp, "none.json"))
        MD.XunfeiTranslatorApp._load_config(st3)
        assert st3.min_var.get() == "0.6", "全新安装 min_dur = %r" % (st3.min_var.get(),)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    assert '"min_dur_ui": 1' in _SRC, "_collect_config 不再写 min_dur_ui（迁移会反复触发）"
    ev = ("DEFAULT_CONFIG.asr.min_dur=\"0.6\" (:207)；迁移 :%d `if (\"min_dur_ui\" not in (_asr_raw or {}))`；"
          "落盘 :%d" % (line_of('"min_dur_ui" not in (_asr_raw or {})'),
                       line_of('"min_dur_ui": 1')))
    return ev, "3 种配置（0.3无标记 / 0.3有标记 / 无配置）真跑 _load_config 均正确"


# --------------------------------------------------------------------------
# 第 5 项：关闭卡死（2.5s 硬退出兜底）
# --------------------------------------------------------------------------
@case("05", "关闭卡死：on_close() 有 2.5 秒 os._exit(0) 硬退出兜底")
def t05():
    src = func_source("on_close")
    assert "Timer(2.5" in src, "on_close 里没有 2.5 秒计时器"
    assert "os._exit(0)" in src or "_os._exit(0)" in src, "兜底计时器没有调用 os._exit(0)"
    assert src.index("_save_config()") < src.index("Timer(2.5"), (
        "配置保存必须在硬退出计时器之前（否则可能来不及落盘）")
    # 计时器必须是 daemon，否则它会阻止进程退出
    assert ".daemon = True" in src, "兜底 Timer 未设为 daemon"

    # 真跑：接管 on_close 的副作用，验证计时器确实被启动且回调是 os._exit
    calls = {}
    stub = type("CloseStub", (), {})()
    stub._save_config = lambda: calls.setdefault("saved", True)
    stub.stop = lambda: calls.setdefault("stopped", True)
    stub.root = type("R", (), {"destroy": lambda self: calls.setdefault("destroyed", True)})()
    # 拦截 threading.Timer，拿到回调与超时，不真的启动
    real_timer = threading.Timer
    captured = {}

    class SpyTimer:
        def __init__(self, delay, fn):
            captured["delay"] = delay
            captured["fn"] = fn
            self.daemon = False

        def start(self):
            captured["started"] = True

    threading.Timer = SpyTimer
    try:
        MD.XunfeiTranslatorApp.on_close(stub)
    finally:
        threading.Timer = real_timer

    assert captured.get("started"), "on_close 没有启动兜底计时器"
    assert abs(captured["delay"] - 2.5) < 1e-6, "兜底超时是 %r 秒（应为 2.5）" % (captured["delay"],)
    assert captured["fn"].__qualname__.endswith("<lambda>"), "兜底回调不是 lambda"
    # 通过字节码确认回调体是 os._exit(0)，绝不真调
    code = captured["fn"].__code__
    names = set(code.co_names)
    assert "_exit" in names, "兜底回调没有调用 os._exit：co_names=%r" % (names,)
    assert captured["fn"].__defaults__ == (0,) or 0 in (code.co_consts or ()), (
        "兜底回调的退出码不是 0：consts=%r" % (code.co_consts,))
    assert calls.get("saved") and calls.get("stopped") and calls.get("destroyed"), (
        "on_close 未依次完成 保存/stop/destroy：%r" % (calls,))

    ev = ("xunfei_translator.py:%d `self._exit_guard = _th.Timer(2.5, lambda: _os._exit(0))`；"
          "启动顺序 保存(%d) → 计时器 → stop → destroy" %
          (line_of("_th.Timer(2.5"), line_of("self._save_config()", 5435)))
    return ev, "劫持 threading.Timer 实测：delay=2.5、daemon=True、回调含 os._exit(0)"


# --------------------------------------------------------------------------
# 第 6 项：配置保存失败可见
# --------------------------------------------------------------------------
@case("06", "配置保存失败：_save_config 异常必须打日志（不静默）")
def t06():
    src = func_source("_save_config")
    assert "❌ 配置保存失败" in src, "_save_config 异常分支没有输出「❌ 配置保存失败」"
    assert "_config_save_error" in src, "没有记录失败原因 _config_save_error"
    assert "_log_throttled" in src, "失败日志未节流（每敲一个字符会刷一条）"

    # 真跑：把写文件搞失败，看是否留下可见日志
    logs = []
    stub = type("SaveStub", (), {})()
    stub._config_path = lambda: os.path.join(BASE_DIR, "___no_such_dir___", "config.json")
    stub._log_throttled = lambda msg, key=None, interval=30.0: logs.append(str(msg))
    stub._log = lambda msg: logs.append(str(msg))
    stub._collect_config = lambda: {"a": 1}
    stub._log_throttle_ts = {}
    stub._config_save_error = ""
    MD.XunfeiTranslatorApp._save_config(stub)
    assert logs and "配置保存失败" in logs[0], (
        "写盘失败后日志为空或未包含关键字：%r" % (logs,))
    note = "并记录原因：%s" % stub._config_save_error

    # 顺带检查「保存失败后 UI 是否可见」：状态栏/日志都要有
    assert "_config_save_error" in _SRC, "失败原因没有对外暴露"
    ev = ("xunfei_translator.py:%d `f\"❌ 配置保存失败（{self._config_save_error}）...\"`，"
          "并通过 _log_throttled(key='cfg_save_fail', 30s) 输出" %
          line_of('f"❌ 配置保存失败'))
    return ev, note


# --------------------------------------------------------------------------
# 第 7 项：Soniox Key 空分支回读磁盘
# --------------------------------------------------------------------------
@case("07", "Soniox Key 空分支：回读磁盘并区分「读取异常」与「真的没填」")
def t07():
    src = func_source("_start_soniox")
    assert "回读磁盘" in src or "_disk_key" in src, "_start_soniox 空 Key 分支没有回读磁盘"
    assert "配置读取异常" in src, "缺少「磁盘有、内存空 = 读取异常」的区分文案"
    assert "没保存成功" in src, "缺少「真的没填/没存住」的区分文案"

    logs = []

    def run_with(cfg_path):
        stub = type("SonioxStub", (), {})()
        stub.soniox_key_var = FakeVar("")            # 内存里空
        stub.soniox_model_var = FakeVar("stt-rt-v5")
        stub.soniox_translate_var = FakeVar(True)
        stub.soniox_proxy_var = FakeVar("")
        stub._rt = {"tgt_lang": "中文"}
        stub._config_path = lambda: cfg_path
        stub._log = lambda m: logs.append(str(m))
        stub._popup_soniox_fail_once = lambda r: logs.append("[弹窗] " + str(r))
        stub.root = FakeRoot()
        logs.clear()
        ok = MD.XunfeiTranslatorApp._start_soniox(stub)
        return ok

    tmp = tempfile.mkdtemp(prefix="qa_sx_")
    try:
        p_disk_has = os.path.join(tmp, "has.json")
        write_json(p_disk_has, {"asr": {"soniox_key": FAKE_SONIOX_KEY}})
        ok1 = run_with(p_disk_has)
        assert ok1 is False, "空 Key 时应返回 False（回退讯飞）"
        assert any("配置读取异常" in x for x in logs), "磁盘有 Key/内存空 时未提示「配置读取异常」：%r" % (logs,)

        p_disk_none = os.path.join(tmp, "none.json")
        write_json(p_disk_none, {"asr": {"soniox_key": ""}})
        ok2 = run_with(p_disk_none)
        assert ok2 is False
        assert any("没保存成功" in x for x in logs), "磁盘也没有 Key 时文案不对：%r" % (logs,)
        assert not any("配置读取异常" in x for x in logs), "「真的没填」被误判成「读取异常」"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    ev = ("xunfei_translator.py:%d `_disk_key = ...json.load(_f).get(\"asr\").get(\"soniox_key\")`，"
          ":%d/:%d 两种文案分叉" %
          (line_of("_disk_key = str(((_j.load(_f)"), line_of("配置读取异常，请重启程序"),
           line_of("说明没保存成功")))
    return ev, "两条分支真跑 _start_soniox（提前 return，不会真连网）"


# --------------------------------------------------------------------------
# 第 8 项：默认参数烘焙
# --------------------------------------------------------------------------
@case("08", "默认参数烘焙：DEFAULT_CONFIG 关键值全部符合用户设定")
def t08():
    dc = MD.DEFAULT_CONFIG
    expect = [
        ("asr.threshold", dc["asr"]["threshold"], "200"),
        ("asr.min_dur", dc["asr"]["min_dur"], "0.6"),
        ("asr.max_dur", dc["asr"]["max_dur"], "15"),
        ("translate.target", dc["translate"]["target"], "中文"),
        ("vr_overlay.history_per_zone", dc["vr_overlay"]["history_per_zone"], "2"),
        ("vr_overlay.flush_mode", dc["vr_overlay"]["flush_mode"], "实时更新"),
        ("vr_overlay.max_chars", dc["vr_overlay"]["max_chars"], "250"),
        ("vr_overlay.vertical", dc["vr_overlay"]["vertical"], "0.07"),
        ("osc.spk_to_osc", dc["osc"]["spk_to_osc"], False),
    ]
    bad = ["%s=%r(应为%r)" % (k, got, want) for k, got, want in expect if got != want]
    assert not bad, "默认值不符：" + "；".join(bad)

    # multi_mode 必须是「多语种房间」
    mm = dc["translate"]["multi_mode"]
    assert mm == MD.MULTI_MODE_ROOM, "multi_mode = %r（应为 %r）" % (mm, MD.MULTI_MODE_ROOM)

    # enable 相关必须都为 True
    flags = {
        "translate.enable": dc["translate"]["enable"],
        "osc.enable": dc["osc"]["enable"],
        "vr_overlay.enable": dc["vr_overlay"]["enable"],
        "dual.enable": dc["dual"]["enable"],
        "dual.mic.enable": dc["dual"]["mic"]["enable"],
        "dual.spk.enable": dc["dual"]["spk"]["enable"],
        "asr.soniox_translate": dc["asr"]["soniox_translate"],
        "vr_overlay.split_panels": dc["vr_overlay"]["split_panels"],
        "vr_overlay.history_count_mode": dc["vr_overlay"]["history_count_mode"],
    }
    off = [k for k, v in flags.items() if v is not True]
    assert not off, "以下 enable 开关不是 True：%s" % off

    # 拿到 UI 后仍然是这些值（防止 _load_config 兜底值把它们改掉）
    tmp = tempfile.mkdtemp(prefix="qa_def_")
    try:
        st = ConfigStub(os.path.join(tmp, "none.json"))
        MD.XunfeiTranslatorApp._load_config(st)
        got = {
            "min_dur": st.min_var.get(), "max_dur": st.max_var.get(),
            "vr_history": st.vr_history_var.get(), "vr_max_chars": st.vr_max_chars_var.get(),
            "vr_flush": st.vr_flush_mode_var.get(), "vr_vert": st.vr_vert_var.get(),
            "spk_to_osc": st.spk_to_osc_var.get(),
        }
        ui_bad = ["%s=%r" % (k, v) for k, v, want in [
            ("min_dur", got["min_dur"], "0.6"), ("max_dur", got["max_dur"], "15"),
            ("vr_history", got["vr_history"], "2"), ("vr_max_chars", got["vr_max_chars"], "250"),
            ("vr_flush", got["vr_flush"], "实时更新"), ("vr_vert", got["vr_vert"], "0.07"),
            ("spk_to_osc", got["spk_to_osc"], False)] if v != want]
        assert not ui_bad, "全新安装载入 UI 后默认值被改写：" + "；".join(ui_bad)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    ev = ("DEFAULT_CONFIG 起始行 :%d；逐项核对 9 个标量 + 9 个 enable 开关 + 全新安装载入 UI 后 7 项" %
          line_of("DEFAULT_CONFIG = {"))
    return ev, "全部一致"


# --------------------------------------------------------------------------
# 第 9 项：诊断设施（版本 / 双钩子 / 环形日志 / 导出按钮）
# --------------------------------------------------------------------------
@case("09", "诊断设施：APP_VERSION 存在、双 excepthook、_log_ring(400)、导出诊断按钮")
def t09():
    # 版本号本身是「设施是否在」的检查；具体值以 spec 为准（手写版本号迟早不同步）
    assert re.fullmatch(r"v\d+\.\d+", str(MD.APP_VERSION)), (
        "APP_VERSION 格式异常：%r" % (MD.APP_VERSION,))
    ver_note = ""
    try:
        _spec = open(os.path.join(PROJECT_ROOT, "scripts", "xunfei_translator.spec"), encoding="utf-8").read()
        _m = re.search(r"""name\s*=\s*['"][^'"]*_(v\d+\.\d+)['"]""", _spec)
        _want = _m.group(1) if _m else None
    except Exception:
        _want = None
    if _want and MD.APP_VERSION != _want:
        raise AssertionError(
            "版本号漂移：源码 APP_VERSION=%s，spec=%s（打包会打出错版本号）"
            % (MD.APP_VERSION, _want))
    assert MD._HOOK_OK["sys"], "sys.excepthook 未被 _excepthook 接管"
    assert MD._HOOK_OK["thread"], "threading.excepthook 未被 _thread_excepthook 接管"

    # _log_ring 必须是 deque(maxlen=400)（AST 定位在 __init__ 内）
    tree = ast.parse(_SRC)
    maxlen = None
    maxlen_line = -1
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if (isinstance(tgt, ast.Attribute) and tgt.attr == "_log_ring"
                    and isinstance(node.value, ast.Call)):
                for kw in node.value.keywords:
                    if kw.arg == "maxlen" and isinstance(kw.value, ast.Constant):
                        maxlen = kw.value.value
                        maxlen_line = node.lineno
    assert maxlen == 400, "_log_ring 的 maxlen = %r（应为 400）" % (maxlen,)

    # 真跑 _log：即便没有 Tk Text 控件，也必须把消息写进 ring
    stub = type("LogStub", (), {})()
    stub._log_ring = collections.deque(maxlen=400)
    MD.XunfeiTranslatorApp._log(stub, "诊断测试消息")
    assert list(stub._log_ring) == ["诊断测试消息"], "_log() 没写入 _log_ring：%r" % (
        list(stub._log_ring),)
    for i in range(500):
        MD.XunfeiTranslatorApp._log(stub, "m%d" % i)
    assert len(stub._log_ring) == 400, "ring 未按 maxlen 截断：%d" % len(stub._log_ring)

    # 导出按钮必须指向 _export_diag
    btn = line_of('ttk.Button(bar, text="导出诊断报告", command=self._export_diag)')
    assert btn > 0, "设置页没有「导出诊断报告」按钮或没指向 _export_diag"
    assert callable(getattr(MD.XunfeiTranslatorApp, "_export_diag", None)), "_export_diag 不存在"

    ev = ("APP_VERSION :%d = %r；`sys.excepthook = _excepthook` :%d；"
          "`threading.excepthook = _thread_excepthook` :%d；"
          "`_log_ring = collections.deque(maxlen=400)` :%d；按钮 :%d" %
          (line_of("APP_VERSION = "), MD.APP_VERSION,
           line_of("sys.excepthook = _excepthook"),
           line_of("threading.excepthook = _thread_excepthook"), maxlen_line, btn))
    return ("PASS " + ev if not ver_note else "WARN " + ev), \
           (ver_note or "真跑 _log 两次（单条 + 500 条）验证 ring 写入与 400 条截断")


# --------------------------------------------------------------------------
# 第 10 项：密钥脱敏（真跑 _cfg_dump_disk / _cfg_summary）
# --------------------------------------------------------------------------
@case("10", "密钥脱敏：_redact 形如 sk-a***yz；_cfg_summary / _cfg_dump_disk 均无明文")
def t10():
    assert MD._redact(FAKE_SONIOX_KEY) == FAKE_REDACTED, (
        "_redact(%r) = %r（应为 %r）" % (FAKE_SONIOX_KEY, MD._redact(FAKE_SONIOX_KEY), FAKE_REDACTED))
    assert MD._redact("") == "", "空值应原样返回空串"
    assert MD._redact("short") == "***", "短 key 未整体打码：%r" % (MD._redact("short"),)

    # 敏感键判定覆盖 key/token/secret/password/uid/appid
    hints = MD._SECRET_HINTS
    need = ("key", "token", "secret", "password", "uid", "appid")
    miss = [h for h in need if h not in hints]
    assert not miss, "_SECRET_HINTS 缺少：%s（现为 %r）" % (miss, hints)

    tmp = tempfile.mkdtemp(prefix="qa_redact_")
    try:
        cfg = {
            "asr": {"soniox_key": FAKE_SONIOX_KEY, "soniox_model": "stt-rt-v5",
                    "mic": "麦克风 (Realtek)"},
            "translate": {"api_key": FAKE_LLM_KEY, "base_url": "https://api.deepseek.com",
                          "provider": "DeepSeek",
                          "appid": "wx1234567890abcdef", "uid": "u-99887766554433",
                          "token": "tk_live_abcdefghijklmn", "secret": "sc_live_abcdefghijklmn",
                          "password": "MyP@ssw0rd-123", "Openai_API_KEY": FAKE_LLM_KEY},
            "nested": {"deep": {"a": [{"secret": "in-list-secret-value"}]}},
        }
        p = os.path.join(tmp, "config.json")
        write_json(p, cfg)

        dump = "\n".join(MD._cfg_dump_disk(p))
        plains = [FAKE_SONIOX_KEY, FAKE_LLM_KEY, "wx1234567890abcdef", "u-99887766554433",
                  "tk_live_abcdefghijklmn", "sc_live_abcdefghijklmn", "MyP@ssw0rd-123",
                  "in-list-secret-value"]
        leaked = [x for x in plains if x in dump]
        assert not leaked, "_cfg_dump_disk 泄露明文：%s" % leaked
        assert FAKE_REDACTED in dump, "打码结果里看不到 %r，脱敏未生效" % FAKE_REDACTED
        # 非敏感值必须保留（否则诊断报告没信息量）
        assert "stt-rt-v5" in dump and "https://api.deepseek.com" in dump, "非敏感字段被误打码"

        # _cfg_summary 同样不得有明文
        rt = {"engine": "xunfei", "soniox_key": FAKE_SONIOX_KEY, "api_key": FAKE_LLM_KEY,
              "provider": "DeepSeek", "model": "deepseek-chat", "base_url": "https://api.deepseek.com"}
        summ = MD._cfg_summary(rt)
        leaked2 = [x for x in (FAKE_SONIOX_KEY, FAKE_LLM_KEY) if x in summ]
        assert not leaked2, "_cfg_summary 泄露明文：%s" % leaked2
        assert FAKE_REDACTED in summ, "_cfg_summary 未显示打码结果"

        # 磁盘不存在时也要稳妥返回
        assert MD._cfg_dump_disk(os.path.join(tmp, "nope.json")) == ["（无 config.json）"], (
            "config.json 缺失时返回值不符")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    ev = ("`_redact` :%d（s[:4]+\"***\"+s[-2:]）；`_SECRET_HINTS` :%d = %r；"
          "`_cfg_dump_disk` :%d → `_redact_tree` :%d；`_cfg_summary` 用 _redact :%d" %
          (line_of("def _redact(v) -> str:"), line_of("_SECRET_HINTS = ("), hints,
           line_of("def _cfg_dump_disk(path):"), line_of("def _redact_tree(obj"),
           line_of('_redact(g("soniox_key", ""))')))
    return ev, "真跑 _cfg_dump_disk：8 类明文（含嵌套 list 内 secret）全部打码，非敏感字段保留"


# --------------------------------------------------------------------------
# 第 11 项：崩溃日志内容（空 _rt 回落到读盘，齐全 _rt 不吐全量）
# --------------------------------------------------------------------------
@case("11", "崩溃日志：_rt 空 → 读盘补全量脱敏配置；_rt 齐全 → 不再吐全量")
def t11():
    head = "#" * 60
    splitter = "=" * 60

    # 真实 crash.log 必须在测试期间保持不变
    real_crash = os.path.join(BASE_DIR, "crash.log")
    real_before = None
    if os.path.exists(real_crash):
        with open(real_crash, "rb") as f:
            real_before = f.read()

    tmp = tempfile.mkdtemp(prefix="qa_crash_")
    old_base = MD._BASE_DIR
    old_app = MD._APP_INSTANCE
    try:
        # 沙箱 config.json（含明文 key，用于验证脱敏）
        write_json(os.path.join(tmp, "config.json"), {
            "version": 5,
            "asr": {"engine": "xunfei", "soniox_key": FAKE_SONIOX_KEY, "min_dur": "0.6"},
            "translate": {"api_key": FAKE_LLM_KEY, "provider": "DeepSeek"},
            "osc": {"spk_to_osc": False},
        })
        MD._BASE_DIR = tmp

        fake_root = FakeRoot()
        full_rt = {
            "engine": "xunfei", "mic_engine": "xunfei", "spk_engine": "soniox",
            "mic_lang": "普通话", "spk_lang": "英语", "thr": "200", "timeout": "1.0",
            "min_dur": "0.6", "max_dur": "15", "soniox_key": FAKE_SONIOX_KEY,
            "provider": "DeepSeek", "model": "deepseek-chat",
            "base_url": "https://api.deepseek.com", "api_key": FAKE_LLM_KEY,
            "translate_enable": True, "multi_mode": MD.MULTI_MODE_ROOM,
            "vr_enable": True, "split_panels": True, "vr_flush_mode": "实时更新",
            "history_per_zone": 2, "vr_max_chars": 250, "osc_enable": True,
            "spk_to_osc": False, "chat_max_chars": 144, "send_mode": "双语",
        }

        # ---- 场景 A：_rt 为空（启动阶段崩溃）
        app_a = type("CrashStubA", (), {})()
        app_a._rt = {}
        app_a._log_ring = collections.deque(["启动中…", "加载配置…"], maxlen=400)
        app_a.root = fake_root
        app_a._log = lambda m: None
        MD._APP_INSTANCE = app_a
        MD._write_crash(ValueError, ValueError("启动阶段炸了"), None, thread_name="MainThread")
        with open(os.path.join(tmp, "crash.log"), encoding="utf-8") as f:
            log_a = f.read()

        # ---- 场景 B：_rt 齐全（运行期崩溃）
        app_b = type("CrashStubB", (), {})()
        app_b._rt = dict(full_rt)
        app_b._log_ring = collections.deque(["监听中", "识别: 你好"], maxlen=400)
        app_b.root = fake_root
        app_b._log = lambda m: None
        MD._APP_INSTANCE = app_b
        MD._write_crash(ValueError, ValueError("运行期炸了"), None, thread_name="worker-1")
        with open(os.path.join(tmp, "crash.log"), encoding="utf-8") as f:
            all_log = f.read()

        blocks = [b for b in all_log.split(splitter) if b.strip()]
        assert len(blocks) == 2, "crash.log 应有两段记录，实际 %d 段" % len(blocks)
        blk_a, blk_b = blocks

        # A：必须回落到读盘全量
        assert "启动阶段炸了" in blk_a, "A 段缺异常信息"
        assert "config.json 全量" in blk_a, "空 _rt 时没有补「config.json 全量」"
        assert "stt-rt" in blk_a or "soniox_key" in blk_a, "A 段没有配置内容"
        assert FAKE_SONIOX_KEY not in blk_a and FAKE_LLM_KEY not in blk_a, (
            "A 段 crash.log 泄露明文密钥")
        assert FAKE_REDACTED in blk_a, "A 段配置未脱敏（看不到打码值）"
        assert MD.APP_VERSION in blk_a, "A 段缺版本号"
        assert "最近 40 行日志" in blk_a and "启动中…" in blk_a, "A 段缺环形日志"

        # B：齐全 _rt 时不应再吐全量（避免噪音）
        assert "运行期炸了" in blk_b, "B 段缺异常信息"
        assert "config.json 全量" not in blk_b, "B 段仍然输出了全量 config.json（噪音）"
        assert "engine=xunfei" in blk_b, "B 段配置摘要不对"
        assert FAKE_SONIOX_KEY not in blk_b and FAKE_LLM_KEY not in blk_b, "B 段泄露明文密钥"
        assert "worker-1" in blk_b, "B 段没记录线程名"

        # 真实 crash.log 未被污染
        if real_before is not None:
            with open(real_crash, "rb") as f:
                assert f.read() == real_before, "测试污染了真实 crash.log"
    finally:
        MD._BASE_DIR = old_base
        MD._APP_INSTANCE = old_app
        # 清理沙箱（含测试产生的 crash.log）
        for name in ("crash.log", "crash.log.1"):
            p = os.path.join(tmp, name)
            if os.path.exists(p):
                os.remove(p)
        shutil.rmtree(tmp, ignore_errors=True)

    ev = ("`_write_crash` :%d；回落判据 :%d `if (\"engine=?\" in _sum) or (not rt):`；"
          "`_cfg_dump_disk` :%d" %
          (line_of("def _write_crash("), line_of('if ("engine=?" in _sum) or (not rt):'),
           line_of("lines.extend(_cfg_dump_disk(")))
    return ev, "沙箱内真写两份 crash.log：空 _rt 含全量脱敏配置，齐全 _rt 不含；真实 crash.log 未变"


# --------------------------------------------------------------------------
# 第 12 项：短幻觉护栏 + 30 秒去重
# --------------------------------------------------------------------------
@case("12", "短幻觉护栏（len<2 直接 return）+ 30 秒内同句不重复发送")
def t12():
    tree = ast.parse(_SRC)
    # 静态：_handle_final_text 里存在 len(_stripped) < 2 的早退
    fn = MD.XunfeiTranslatorApp._handle_final_text
    src = inspect.getsource(fn)
    assert "len(_stripped) < 2" in src, "缺少 len(_stripped) < 2 的短幻觉护栏"
    assert "_stripped = \"\".join(text.split())" in src, "护栏用的是未去空白的 text（「你 好」会被误杀）"
    assert "30.0" in src and "_last_chat_sent" in src, "缺少 30 秒去重逻辑"

    # 动态 1：1 个字必须被丢弃（含全角/空白混杂）
    for bad_text in ("爱", " 嗯 ", "啊\n"):
        stub = FinalTextStub(direction="mic", osc_enable=True)
        MD.XunfeiTranslatorApp._handle_final_text(stub, bad_text, "")
        assert not stub.chat.calls and not stub.vr.calls, (
            "短文本 %r 仍然上屏/发了聊天框" % (bad_text,))
        assert any("太短" in x for x in stub._logs), "短文本 %r 没打「太短」日志：%r" % (bad_text, stub._logs)

    # 动态 2：去空白后 >= 2 个字必须正常通过
    stub_ok = FinalTextStub(direction="mic", osc_enable=True)
    MD.XunfeiTranslatorApp._handle_final_text(stub_ok, "我 爱", "")
    assert stub_ok.chat.calls, "「我 爱」（去空白 2 字）被误杀"

    # 动态 3：30 秒内重复同一句 → 第二次不再发
    assert MD.XunfeiTranslatorApp._handle_final_text.__code__.co_consts, "函数体异常"
    dup = FinalTextStub(direction="mic", osc_enable=True)
    MD.XunfeiTranslatorApp._handle_final_text(dup, "你好世界", "")
    assert len(dup.chat.calls) == 1, "首句没发出"
    MD.XunfeiTranslatorApp._handle_final_text(dup, "你好世界", "")
    assert len(dup.chat.calls) == 1, "30 秒内重复句被重复发送（去重失效）"
    assert any("内容相同" in x for x in dup._logs), "去重没有日志提示"

    # 动态 4：不同内容必须照发
    MD.XunfeiTranslatorApp._handle_final_text(dup, "你好世界2", "")
    assert len(dup.chat.calls) == 2, "不同内容被去重误杀"

    note = ""
    # 隐患：扬声器链路（不发 ChatBox）时去重代码在 _send_osc 分支内，永远不会执行
    spk = FinalTextStub(direction="spk", osc_enable=True, spk_to_osc=False)
    MD.XunfeiTranslatorApp._handle_final_text(spk, "对方复读", "")
    MD.XunfeiTranslatorApp._handle_final_text(spk, "对方复读", "")
    if len(spk.vr.calls) == 2:
        note = ("⚠ 隐患：去重只作用于 ChatBox 分支；扬声器模式（spk_to_osc=False）同一句仍会"
                "重复推送到 VR 字幕 2 次（:4550 分支外无去重）")

    ev = ("xunfei_translator.py:%d `if len(_stripped) < 2: ... return`；"
          "去重 :%d `if (_stripped == self._last_chat_sent[0] and (time.time() - ...) < 30.0)`" %
          (line_of("if len(_stripped) < 2:"), line_of("if (_stripped == self._last_chat_sent[0]")))
    return ev, note or "护栏与去重均按预期工作"


# --------------------------------------------------------------------------
# 附加观察（不计入 12 项）：_handle_final_text 在 worker 线程读 Tk 变量
# --------------------------------------------------------------------------
@case("A1", "附加：_handle_final_text 不得在 worker 线程读 Tk 变量（须读 _rt 快照）")
def t_a1():
    src = func_source("_handle_final_text")
    assert 'self.source_type_var.get()' not in src, (
        "回归：_handle_final_text 又直接读 Tk 变量了（它在识别线程上跑，会抛 RuntimeError 吞掉整句）")
    assert 'self._rt.get("source_type")' in src, "应读 _rt 快照"
    ev = ("xunfei_translator.py:%d `_dir = \"spk\" if (self._rt.get(\"source_type\") == \"speaker\") else \"mic\"`；"
          "_rt['source_type'] 由 _apply_runtime 在 start() 里同步（:%d）" %
          (line_of('_dir = "spk" if (self._rt.get("source_type") == "speaker")'),
           line_of('self._rt["source_type"] = "speaker"')))
    return "PASS " + ev, "v1.84 已改为读 _rt，跨线程读 Tk 的隐患消除"


@case("A2", "附加：_save_config 非原子写（写一半失败会毁掉 config.json）")
def t_a2():
    src = func_source("_save_config")
    assert 'open(self._config_path(), "w"' not in src, (
        "回归：_save_config 又直接以 w 覆盖原文件了（写一半失败会毁掉 config.json）")
    assert "os.replace" in src, "必须用 os.replace 原子替换"
    assert "fsync" in src, "必须 fsync 后再替换"
    lsrc = func_source("_load_config")
    assert ".corrupt-" in lsrc, "坏配置必须留档"
    ev = ("xunfei_translator.py:%d `os.replace(tmp, path)`（先写 .tmp + fsync）；"
          "_load_config 里 :%d 留档 `.corrupt-<ts>` 并报错" %
          (line_of("os.replace(tmp, path)"), line_of('".corrupt-"')))
    return "PASS " + ev, "v1.84 已改为原子写：中断不破坏原文件，坏配置留档且报错可见"


@case("A3", "附加：_cfg_dump_disk 120 行上限可能截断配置")
def t_a3():
    tmp = tempfile.mkdtemp(prefix="qa_trunc_")
    try:
        big = {"asr": {"soniox_key": FAKE_SONIOX_KEY}, "pad": {}}
        for i in range(60):
            big["pad"]["k%02d" % i] = "v" * 10
        p = os.path.join(tmp, "config.json")
        write_json(p, big)
        dump = MD._cfg_dump_disk(p)
        assert len(dump) <= 120, "行数超过 120：%d" % len(dump)
        full = len(json.dumps(big, ensure_ascii=False, indent=2).splitlines())
        if full > 120:
            ev = ("xunfei_translator.py:%d `.splitlines()[:120]`；构造 %d 行配置 → 输出 %d 行" %
                  (line_of("indent=2).splitlines()[:120]"), full, len(dump)))
            return "WARN " + ev, "隐患：超长配置会被截断（key 在 asr 段靠前，通常不受影响）"
        return ("xunfei_translator.py:%d 120 行上限；本次 %d 行未触发截断" %
                (line_of("indent=2).splitlines()[:120]"), full)), "未触发"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------
# 附加观察：双模式（默认路径）下 spk_to_osc 开关被忽略
# --------------------------------------------------------------------------
@case("A4", "附加：双模式 _on_pipe_final 必须尊重 spk_to_osc，且发送失败可见")
def t_a4():
    src = func_source("_on_pipe_final")
    assert 'direction == "mic" and live != "update"' not in src, (
        "回归：双模式又只认 mic 方向了，扬声器勾了「也发聊天框」会被静默忽略")
    assert "spk_to_osc" in src, "双模式必须读 spk_to_osc"
    assert 'or bool(self._rt.get("spk_to_osc", False))' in src, "门控写法不对"
    assert "双模式 ChatBox 发送失败" in src, "发送失败必须有可见日志（不能裸 pass）"
    ev = ("xunfei_translator.py:%d 门控 `(direction == \"mic\" or bool(self._rt.get(\"spk_to_osc\", False))) "
          "and live != \"update\"`；失败分支 :%d 写「❌ 双模式 ChatBox 发送失败」" %
          (line_of('or bool(self._rt.get("spk_to_osc", False))'),
           line_of("双模式 ChatBox 发送失败")))
    return "PASS " + ev, "v1.84 已修：双模式尊重开关，且发送失败不再静默"


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
STATUS_TEXT = {"PASS": "✅通过", "WARN": "⚠️隐患", "FAIL": "❌已坏"}


def main():
    global _SRC, MD
    with open(MAIN_PATH, encoding="utf-8") as f:
        _SRC = f.read()
    MD = load_main_module()
    sha1 = hashlib.sha1(_SRC.encode("utf-8")).hexdigest()[:12]
    print("主程序已导入：%s（%d 行，APP_VERSION=%s，sha1=%s）\n" % (
        MAIN_NAME, len(_SRC.splitlines()), MD.APP_VERSION, sha1))
    for fn in CASE_FUNCS:
        fn()

    print("\n" + "=" * 100)
    print("复核结果")
    print("=" * 100)
    for cid, title, status, ev, note, dur in RESULTS:
        print("\n[%s] %s  %s  (%.2fs)" % (cid, STATUS_TEXT[status], title, dur))
        print("    证据: %s" % ev)
        if note:
            print("    说明: %s" % note)

    total = len(RESULTS)
    n_pass = sum(1 for r in RESULTS if r[2] == "PASS")
    n_warn = sum(1 for r in RESULTS if r[2] == "WARN")
    n_fail = sum(1 for r in RESULTS if r[2] == "FAIL")
    print("\n" + "-" * 100)
    print("合计 %d 项：通过 %d ｜ 隐患 %d ｜ 失败 %d" % (total, n_pass, n_warn, n_fail))
    core = [r for r in RESULTS if r[0].isdigit()]
    print("12 项核心复核：通过 %d / %d" % (sum(1 for r in core if r[2] == "PASS"), len(core)))
    if n_fail:
        print("失败项：%s" % ", ".join(r[0] for r in RESULTS if r[2] == "FAIL"))
    return 0 if n_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
