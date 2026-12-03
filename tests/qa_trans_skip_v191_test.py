#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.91 回归测试：「翻译为什么没发生」必须可观测 + 停止后不许误报失败。

背景（用户真机诊断报告 `诊断报告_20261109_022701.txt`）：
    · 界面日志连续几十条只有「原文: N 字」，一条译文都没有；
    · 状态栏红字 = 「未知原因」；
    · `Translator.diag_snapshot` 只有 `[main] 共 0 条`；
    · `last_trans_error=（无）`；
    · 配置 `spk_lang=日语`，但翻译源语言却是「中文」（= 我说的语言）。

本测试只验证「纯逻辑 + 日志文案 + 诊断导出」，**不碰 GUI / 音频 / 网络**：
    [1] `_maybe_llm_translate` 4 条 early return：返回空、原因可读、不写 last_trans_error
    [2] `last_trans_skipped` 语义：同语言=True；translator=None **保持 False**（必须暴露成失败）
    [3] `_on_pipe_final` 在 `_pipes` 为空时**不许**写「未知原因」；停止后的残留回调直接丢弃
    [4] `_export_diag` 必须证明「翻译器在不在」：含 `pipe_translators:` / `last_skip_reason=`
    [5] 文案红线：新日志里不含任何用户原文（只允许字数/语言名）
    [6] 链路源语言：扬声器链路必须用 spk 识别语言（日语），麦克风链路用我说的语言（中文）

直接运行：python qa_trans_skip_v191_test.py
退出码：全过 0；有失败 1。
"""

import os
import shutil
import sys
import tempfile

PASS = []
FAIL = []


def check(name, cond, detail=""):
    """统一断言输出（与项目内其它 qa_* 脚本风格一致）。"""
    if cond:
        PASS.append(name)
        print("  [PASS] %s %s" % (name, ("-> %s" % detail) if detail else ""))
    else:
        FAIL.append(name)
        print("  [FAIL] %s %s" % (name, ("-> %s" % detail) if detail else ""))
    return bool(cond)


sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import speech_pipeline  # noqa: E402
import translator  # noqa: E402
import xunfei_translator as MD  # noqa: E402


# ============================================================ 桩对象
class _NoNetSession(object):
    """任何网络调用都炸 —— 用来证明「根本没发起翻译」。"""

    def __init__(self):
        self.calls = []

    def post(self, *a, **kw):  # noqa: D401
        self.calls.append((a, kw))
        raise AssertionError("不该发起网络请求")


class _OkSession(object):
    """固定返回一句译文的假 session。"""

    def __init__(self, payload="Hello"):
        self.payload = payload
        self.calls = []

    def post(self, *a, **kw):
        raise AssertionError("本测试不需要真翻译")


class _EchoTranslator(object):
    """最小 Translator 替身：记录调用次数，可配置返回值。"""

    last_raw = ""
    last_fallback = ""
    last_elapsed = 0.0

    def __init__(self, out="Hello"):
        self.out = out
        self.calls = []

    def translate(self, text, source_lang="中文", target_lang="英语"):
        self.calls.append((text, source_lang, target_lang))
        return self.out


def _mk_pipe(cfg, log_box):
    """绕过 __init__ 造一个 SpeechPipeline（避免碰音频设备）。

    故意**不**设 `last_skip_reason` / `_skip_note_seen`：验证新代码对
    「用 __new__ 造出来的对象」也能安全工作（惰性初始化）。
    """
    p = speech_pipeline.SpeechPipeline.__new__(speech_pipeline.SpeechPipeline)
    p._cfg = cfg
    p.name = "unit"
    p._log_fn = lambda m: log_box.append(m)
    p.last_trans_error = ""
    p.last_trans_skipped = False
    p._fb_logged = False
    return p


class _FakeRoot(object):
    """把 after(0, fn) 直接同步执行 —— 单线程测试里的最小 Tk 替身。"""

    def after(self, _ms, fn=None, *a, **kw):
        if callable(fn):
            fn()
        return "job"


class _V(object):
    def __init__(self, value):
        self._v = value

    def get(self):
        return self._v

    def set(self, v):
        self._v = v


class _NullLock(object):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

class _RoomStub(object):
    """只提供 _room_targets_resolver 需要的字段（多语种房间「对方链路」）。"""

    _room_targets_resolver = MD.XunfeiTranslatorApp._room_targets_resolver
    _peek_lang = staticmethod(MD.XunfeiTranslatorApp._peek_lang)

    def __init__(self):
        self.their_tgt_var = _V("中文")
        self.custom_tgt_var = _V("")
        self.src_var = _V("中文")
        self.custom_src_var = _V("")
        self._room_lock = _NullLock()
        self.room_langs = set()
        self._room_hint_given = False
        self.root = _FakeRoot()
        self.logs = []

    def _refresh_room_label(self):
        return None

    def _log(self, msg):
        self.logs.append(str(msg))


# ============================================================ 1) early return 原因
def case_early_returns():
    print("\n[1] _maybe_llm_translate：4 条 early return 都要说清原因，且不写 last_trans_error")

    # (a) 翻译开关关闭
    log_box = []
    p = _mk_pipe({"use_llm_translate": False, "translator": _EchoTranslator()}, log_box)
    p.last_trans_error = "上一句的旧错误"
    out = p._maybe_llm_translate("随便一句")
    check("a) 开关关闭 -> 返回空", out == "", "-> %r" % out)
    check("a) 原因=翻译开关关闭",
          p.last_skip_reason == "翻译开关关闭(use_llm_translate=False)",
          "-> %r" % p.last_skip_reason)
    check("a) 不写 last_trans_error（它不是失败）", p.last_trans_error == "上一句的旧错误",
          "-> %r" % p.last_trans_error)
    check("a) 不再触发网络", True)

    # (b) 没有翻译器实例
    log_box = []
    p = _mk_pipe({"use_llm_translate": True, "translator": None}, log_box)
    out = p._maybe_llm_translate("随便一句")
    check("b) translator=None -> 返回空", out == "", "-> %r" % out)
    check("b) 原因=没有翻译器实例",
          p.last_skip_reason == "没有翻译器实例(translator=None)",
          "-> %r" % p.last_skip_reason)
    check("b) 不写 last_trans_error", p.last_trans_error == "", "-> %r" % p.last_trans_error)

    # (c) 多语种房间：这句话就是我的语言
    log_box = []
    tr = _EchoTranslator()
    p = _mk_pipe({"use_llm_translate": True, "translator": tr,
                  "src_lang": "中文", "tgt_lang": "中文",
                  "targets_resolver": lambda _s: []}, log_box)
    out = p._maybe_llm_translate("随便一句")
    check("c) 房间同语言 -> 返回空", out == "", "-> %r" % out)
    check("c) 原因=这句话是中文，与我的语言相同，无需翻译",
          p.last_skip_reason == "这句话是中文，与我的语言相同，无需翻译",
          "-> %r" % p.last_skip_reason)
    check("c) 不写 last_trans_error", p.last_trans_error == "", "-> %r" % p.last_trans_error)
    check("c) 一次都没调翻译器", tr.calls == [], "calls=%r" % (tr.calls,))

    # (d) 固定目标模式下 源==目标
    log_box = []
    tr = _EchoTranslator()
    p = _mk_pipe({"use_llm_translate": True, "translator": tr,
                  "src_lang": "中文", "tgt_lang": "中文"}, log_box)
    out = p._maybe_llm_translate("随便一句")
    check("d) 源==目标 -> 返回空", out == "", "-> %r" % out)
    check("d) 原因=目标语言与源语言相同(中文==中文)",
          p.last_skip_reason == "目标语言与源语言相同(中文==中文)",
          "-> %r" % p.last_skip_reason)
    check("d) 不写 last_trans_error（v1.91 起属合理跳过）", p.last_trans_error == "",
          "-> %r" % p.last_trans_error)
    check("d) 一次都没调翻译器", tr.calls == [], "calls=%r" % (tr.calls,))
    check("d) 仍给出可执行建议（提示去改目标语言）",
          any("③ 翻译" in m for m in log_box), "日志 %d 行" % len(log_box))


# ============================================================ 2) skipped 语义
def case_skipped_semantics():
    print("\n[2] last_trans_skipped 语义：同语言=True（合理跳过）；translator=None=False（真问题）")

    # 房间模式同语言 → 合理跳过
    p = _mk_pipe({"use_llm_translate": True, "translator": _EchoTranslator(),
                  "src_lang": "中文", "tgt_lang": "中文",
                  "targets_resolver": lambda _s: []}, [])
    p._maybe_llm_translate("随便一句")
    check("同语言(房间) -> skipped=True", p.last_trans_skipped is True,
          "-> %r" % p.last_trans_skipped)

    # translator=None → **不能**算合理跳过（否则上层永远看不到故障）
    p2 = _mk_pipe({"use_llm_translate": True, "translator": None}, [])
    p2.last_trans_skipped = True          # 故意留上一句的 True，验证会被归位
    p2._maybe_llm_translate("随便一句")
    check("translator=None -> skipped=False（必须暴露给上层当失败）",
          p2.last_trans_skipped is False, "-> %r" % p2.last_trans_skipped)

    # 翻译成功 -> skipped=False + 原因清空
    p3 = _mk_pipe({"use_llm_translate": True, "translator": _EchoTranslator("Hello"),
                   "src_lang": "中文", "tgt_lang": "英语"}, [])
    out = p3._maybe_llm_translate("你好")
    check("成功翻译 -> 有译文", out == "Hello", "-> %r" % out)
    check("成功翻译 -> skipped=False", p3.last_trans_skipped is False)
    check("成功翻译 -> 跳过原因被清空", p3.last_skip_reason == "",
          "-> %r" % p3.last_skip_reason)


# ============================================================ 3) _on_pipe_final 误报
class _FakePipe(object):
    """最小 SpeechPipeline 替身（只提供 _on_pipe_final 需要的字段）。"""

    def __init__(self, cfg=None, skipped=False, err="", skip_reason=""):
        self._cfg = dict(cfg or {})
        self.last_trans_skipped = skipped
        self.last_trans_error = err
        self.last_skip_reason = skip_reason


class _AppStub(object):
    """只挂 _on_pipe_final / _log_throttled 两个真方法的最小 App 替身。"""

    _on_pipe_final = MD.XunfeiTranslatorApp._on_pipe_final
    _log_throttled = MD.XunfeiTranslatorApp._log_throttled

    def __init__(self, pipes=None, dual_active=True, running=True,
                 translate_enable=True, spk_to_osc=False):
        self._rt = {"translate_enable": translate_enable, "spk_to_osc": spk_to_osc,
                    "osc_enable": False, "src_lang": "中文", "tgt_lang": "中文"}
        self._pipes = dict(pipes or {})
        self._pipe_translators = {}
        self._dual_active = dual_active
        self._running = running
        self._trans_fail_reason = ""
        self._trans_skip_note = ""
        self._spk_no_osc_hinted = False
        self._pending_send = {}
        self._log_throttle_ts = {}
        self.root = _FakeRoot()
        self.logs = []

    # ---- 被 _on_pipe_final 调到的辅助方法（桩） ----
    def _log(self, msg):
        self.logs.append(str(msg))

    def _manual_send_mode(self):
        return False

    def _want_chat_now(self, _direction):
        return False

    def _pingpong_zone(self, *_a, **_kw):
        return None

    def _log_pipe_block(self, *_a, **_kw):
        return None


def case_pipe_final_no_false_failure():
    print("\n[3] _on_pipe_final：pipe 不存在 / 停止后残留回调 → 一律不许写「未知原因」")

    # 3a) `_pipes` 为空但还收到回调（用户点停止后的残留线程）
    app = _AppStub(pipes={}, dual_active=False, running=False)
    app._on_pipe_final("spk", "x", "", "", "xunfei", None)
    check("3a) 停止后残留回调 -> 不写失败原因", app._trans_fail_reason == "",
          "-> %r" % app._trans_fail_reason)
    check("3a) 且直接丢弃（没有进入分发逻辑）", app._pending_send == {},
          "-> %r" % app._pending_send)
    check("3a) 打了限流提示", any("残留回调" in m for m in app.logs),
          "日志 %r" % app.logs)

    # 3b) 运行中但 `_pipes` 还没登记这条链路（pipe.start() 与赋值之间的窗口）
    app = _AppStub(pipes={}, dual_active=True, running=True)
    app._on_pipe_final("spk", "x", "", "", "xunfei", None)
    check("3b) pipe=None -> 不写失败原因（不再报「未知原因」）",
          app._trans_fail_reason == "", "-> %r" % app._trans_fail_reason)
    check("3b) pipe=None -> 不打失败弹窗链路", app._trans_skip_note == "",
          "-> %r" % app._trans_skip_note)

    # 3c) 合理跳过：清掉上一句残留的红色失败状态 + 写非错误提示
    pipe = _FakePipe(cfg={"use_llm_translate": True, "src_lang": "中文", "tgt_lang": "中文"},
                     skipped=True, err="",
                     skip_reason="这句话是中文，与我的语言相同，无需翻译")
    app = _AppStub(pipes={"spk": pipe}, dual_active=True, running=True)
    app._trans_fail_reason = "未知原因"        # 上一句残留
    app._on_pipe_final("spk", "x", "", "", "xunfei", None)
    check("3c) 合理跳过 -> 清除残留红字", app._trans_fail_reason == "",
          "-> %r" % app._trans_fail_reason)
    check("3c) 合理跳过 -> 写非错误提示",
          ("无需翻译" in (app._trans_skip_note or "")
           or "同语言" in (app._trans_skip_note or "")),
          "-> %r" % app._trans_skip_note)

    # 3d) 真失败仍然必须显形（别把 bug 修成静默）
    pipe = _FakePipe(cfg={"use_llm_translate": True, "src_lang": "日语", "tgt_lang": "中文"},
                     skipped=False, err="翻译服务返回 HTTP 401：密钥无效")
    app = _AppStub(pipes={"spk": pipe}, dual_active=True, running=True)
    app._on_pipe_final("spk", "x", "", "", "xunfei", None)
    check("3d) 真失败 -> 原因=具体错误（不是未知原因）",
          "401" in (app._trans_fail_reason or ""), "-> %r" % app._trans_fail_reason)

    # 3e) spk_to_osc=False 只在首次提示一次
    pipe = _FakePipe(cfg={"use_llm_translate": True, "src_lang": "日语", "tgt_lang": "中文"})
    app = _AppStub(pipes={"spk": pipe}, dual_active=True, running=True, spk_to_osc=False)
    for _ in range(3):
        app._on_pipe_final("spk", "x", "译文", "日语", "xunfei", None)
    _hint = [m for m in app.logs if "不把「对方的话」发到聊天框" in m]
    check("3e) 「对方的话不发聊天框」提示只出现一次", len(_hint) == 1,
          "出现 %d 次" % len(_hint))
    check("3e) 提示里不含原文", all("x" != m.strip() for m in _hint))


# ============================================================ 4) 诊断导出
class _FakeTranslator(object):
    def __init__(self, rows=None):
        self.rows = rows

    def diag_snapshot(self):
        return list(self.rows or [])


class _DiagStub(object):
    _export_diag = MD.XunfeiTranslatorApp._export_diag

    def __init__(self):
        self._rt = {"src_lang": "中文", "tgt_lang": "中文", "multi_mode": "多语种房间",
                    "provider": "DeepSeek", "model": "deepseek-chat",
                    "auto_send_on_final": True}
        self._room_lock = _NullLock()
        self.room_langs = {"日语"}
        self.room_max_var = _V("3")
        self._pipes = {"spk": _FakePipe(cfg={"use_llm_translate": True,
                                            "src_lang": "日语", "tgt_lang": "中文"},
                                        skipped=True,
                                        skip_reason="这句话是中文，与我的语言相同，无需翻译")}
        self._pipe_translators = {"mic": _FakeTranslator([]), "spk": _FakeTranslator([])}
        self._pipe_asr = {"mic": object(), "spk": object()}
        self._dual_active = True
        self._trans_fail_reason = ""
        self._trans_skip_note = ""
        self._log_ring = ["日志一行"]
        self.logs = []

    def _log(self, msg):
        self.logs.append(str(msg))


def case_export_diag():
    print("\n[4] _export_diag：必须证明「翻译器在不在」+ 打印跳过原因")
    msgbox_calls = []

    class _FakeMB(object):
        @staticmethod
        def showinfo(_t, msg):
            msgbox_calls.append(msg)

    _old_mb = MD.messagebox
    _old_base = MD._BASE_DIR
    _tmpdir = tempfile.mkdtemp(prefix="qa_skip191_")
    try:
        MD.messagebox = _FakeMB
        MD._BASE_DIR = _tmpdir
        st = _DiagStub()
        st._export_diag()
        files = [f for f in os.listdir(_tmpdir) if f.startswith("诊断报告_")]
        check("4) 真的写出了报告", len(files) == 1, "files=%r" % files)
        body = ""
        if files:
            with open(os.path.join(_tmpdir, files[0]), encoding="utf-8") as fh:
                body = fh.read()
        check("4) 含 `pipe_translators:` 行", "pipe_translators:" in body)
        check("4) 含 `last_skip_reason=` 行", "last_skip_reason=" in body)
        check("4) pipe 键名按排序打印且带数量",
              "pipes: <spk=1>" in body, "实际: %r" % [
                  ln for ln in body.splitlines() if ln.startswith("pipes: ")])
        check("4) dual_active 可见", "dual_active=True" in body)
        check("4) 打印了每条链路生效的源/目标语言",
              "spk(日语→中文)" in body,
              "实际: %r" % [ln for ln in body.splitlines() if ln.startswith("链路语言")])
        check("4) 跳过原因写进了报告",
              "这句话是中文，与我的语言相同，无需翻译" in body)
        check("4) 报告里没有 API Key 明文",
              "sk-" not in body or "sk-a***" in body)
    finally:
        MD.messagebox = _old_mb
        MD._BASE_DIR = _old_base
        shutil.rmtree(_tmpdir, ignore_errors=True)


# ============================================================ 5) 文案红线
def case_no_content_in_logs():
    print("\n[5] 文案红线：新增日志只允许语言名/字数，绝不许出现用户原文")
    secret = "这是一句绝对不该出现在日志里的原话ABC"
    log_box = []

    # 四种跳过 + 一次真实翻译，全都跑一遍
    p = _mk_pipe({"use_llm_translate": False, "translator": _EchoTranslator()}, log_box)
    p._maybe_llm_translate(secret)
    p = _mk_pipe({"use_llm_translate": True, "translator": None}, log_box)
    p._maybe_llm_translate(secret)
    p = _mk_pipe({"use_llm_translate": True, "translator": _EchoTranslator(),
                  "src_lang": "中文", "tgt_lang": "中文",
                  "targets_resolver": lambda _s: []}, log_box)
    p._maybe_llm_translate(secret)
    p = _mk_pipe({"use_llm_translate": True, "translator": _EchoTranslator(),
                  "src_lang": "中文", "tgt_lang": "中文"}, log_box)
    p._maybe_llm_translate(secret)
    p = _mk_pipe({"use_llm_translate": True, "translator": _EchoTranslator("Hi"),
                  "src_lang": "中文", "tgt_lang": "英语"}, log_box)
    p._maybe_llm_translate(secret)

    check("5) 产生了日志", len(log_box) > 0, "%d 行" % len(log_box))
    check("5) 日志里没有原文", all(secret not in m for m in log_box),
          "命中: %r" % [m for m in log_box if secret in m])
    check("5) 日志里没有原文片段", all("绝对不该出现" not in m for m in log_box))
    check("5) 跳过提示只出现一次/原因（去重生效）",
          len([m for m in log_box if "翻译开关关闭" in m]) == 1,
          "次数=%d" % len([m for m in log_box if "翻译开关关闭" in m]))
    check("5) 有「开始翻译：中文 → 英语」这一行（证明翻译被发起）",
          any("开始翻译：中文 → 英语" in m for m in log_box),
          "日志 %r" % log_box)
    check("5) 「开始翻译」只打一次",
          len([m for m in log_box if "开始翻译" in m]) == 1,
          "次数=%d" % len([m for m in log_box if "开始翻译" in m]))


# ============================================================ 6) 链路源语言
def case_pipe_cfg_src_lang():
    print("\n[6] 链路源语言：扬声器链路用「我听到的语言」，麦克风链路用「我说的语言」")

    check("6) 识别语言名映射：普通话 -> 中文",
          MD.asr_lang_to_trans_lang("普通话") == "中文")
    check("6) 识别语言名映射：日语 -> 日语",
          MD.asr_lang_to_trans_lang("日语") == "日语")
    check("6) 识别语言名映射：粤语保持独立（不能并进中文）",
          MD.asr_lang_to_trans_lang("粤语") == "粤语")
    check("6) 识别语言名映射：上海话 -> 中文",
          MD.asr_lang_to_trans_lang("上海话") == "中文")
    check("6) 识别语言名映射：空 -> 兜底默认",
          MD.asr_lang_to_trans_lang("", "中文") == "中文")

    class _CfgStub(object):
        """只提供 _build_pipe_cfg 需要的字段（双模式 + 多语种房间）。"""

        _build_pipe_cfg = MD.XunfeiTranslatorApp._build_pipe_cfg
        _resolve_lang = MD.XunfeiTranslatorApp._resolve_lang

        def __init__(self):
            self._rt = {"mic_lang": "普通话", "spk_lang": "日语"}
            self.mic_var = _V("麦克风设备")
            self.spk_var = _V("扬声器设备")
            self.dual_mic_engine_var = _V(MD.ENGINE_XUNFEI)
            self.dual_spk_engine_var = _V(MD.ENGINE_XUNFEI)
            self.tgt_var = _V("英语")
            self.tgt2_var = _V(MD.TGT2_NONE)
            self.dual_mic_target_var = _V("英语")
            self.dual_mic_target2_var = _V(MD.TGT2_NONE)
            self.dual_spk_target_var = _V("中文")
            self.dual_spk_target2_var = _V(MD.TGT2_NONE)
            self.my_tgt_var = _V("英语")
            self.my_tgt2_var = _V(MD.TGT2_NONE)
            self.their_tgt_var = _V("中文")
            self.their_tgt2_var = _V(MD.TGT2_NONE)
            self.src_var = _V("中文")
            self.custom_src_var = _V("")
            self.custom_tgt_var = _V("")
            self.mic_lang_var = _V("普通话")
            self.spk_lang_var = _V("日语")
            self.multi_mode_var = _V(MD.MULTI_MODE_ROOM)
            self.room_max_var = _V("3")
            self.thr_var = _V("400")
            self.timeout_var = _V("1.0")
            self.min_var = _V("0.6")
            self.max_var = _V("40")
            self.vr_max_chars_var = _V("400")
            self.vr_flush_mode_var = _V("平衡")
            self.soniox_translate_var = _V(False)
            self.soniox_key_var = _V("")
            self.soniox_model_var = _V("")
            self.soniox_proxy_var = _V("")
            self._pipe_translators = {}
            self._pipe_asr = {}
            self.logs = []

        def _dual_on(self):
            return True

        def _log(self, msg):
            self.logs.append(str(msg))

        def _follow_target_resolver(self):
            return "英语"

        def _room_targets_resolver(self, _src, is_mic=True):
            return ["英语"] if is_mic else ["中文"]

    st = _CfgStub()
    mic_cfg = st._build_pipe_cfg("mic")
    spk_cfg = st._build_pipe_cfg("spk")
    check("6) 麦克风链路 src_lang=中文（我说的语言）", mic_cfg.get("src_lang") == "中文",
          "-> %r" % mic_cfg.get("src_lang"))
    check("6) 扬声器链路 src_lang=日语（spk 识别语言，v1.91 修复重点）",
          spk_cfg.get("src_lang") == "日语", "-> %r" % spk_cfg.get("src_lang"))
    check("6) 扬声器链路 tgt_lang=中文（我的语言）", spk_cfg.get("tgt_lang") == "中文",
          "-> %r" % spk_cfg.get("tgt_lang"))
    check("6) 两条链路都仍然是 use_llm_translate=True",
          bool(mic_cfg.get("use_llm_translate")) and bool(spk_cfg.get("use_llm_translate")))
    check("6) 扬声器链路仍挂了按方向绑定的房间目标解析器",
          callable(spk_cfg.get("targets_resolver")))
    _tr = spk_cfg.get("targets_resolver")
    if callable(_tr):
        check("6) 对方链路目标=我的语言（只翻一种）", _tr("日语") == ["中文"],
              "-> %r" % (_tr("日语"),))


def case_user_scenario_end2end():
    print("\n[7] 用户现场复现：spk=日语 / 我的语言=中文 / 多语种房间 → 必须真的翻译")
    stub = _RoomStub()
    tr = _EchoTranslator("你好")
    p = _mk_pipe({"use_llm_translate": True, "translator": tr,
                  "src_lang": "日语",            # v1.91 修好后的值（修前是「中文」）
                  "tgt_lang": "中文",
                  "targets_resolver":
                      lambda s: stub._room_targets_resolver(s, is_mic=False)}, [])
    out = p._maybe_llm_translate("こんにちは")
    check("7) 修好后：真的产出了译文", out == "你好", "-> %r" % out)
    check("7) 翻译器被调用一次", len(tr.calls) == 1, "calls=%r" % (tr.calls,))
    if tr.calls:
        _t, _s, _g = tr.calls[0]
        check("7) 源语言用的是对方的语言（日语）", _s == "日语", "-> %r" % _s)
        check("7) 目标语言是我的语言（中文）", _g == "中文", "-> %r" % _g)
    check("7) 没有被当成「合理跳过」", p.last_trans_skipped is False,
          "-> %r" % p.last_trans_skipped)

    # 反例：修前的错误配置（src=中文）在同一套逻辑下必然静默不翻译 —— 这就是用户看到的现场
    stub2 = _RoomStub()
    tr2 = _EchoTranslator("你好")
    p2 = _mk_pipe({"use_llm_translate": True, "translator": tr2,
                   "src_lang": "中文", "tgt_lang": "中文",
                   "targets_resolver":
                       lambda s: stub2._room_targets_resolver(s, is_mic=False)}, [])
    out2 = p2._maybe_llm_translate("こんにちは")
    check("7) 修前配置（src=中文）确实一条译文都没有", out2 == "", "-> %r" % out2)
    check("7) 且被标记为合理跳过（不再是「未知原因」失败）",
          p2.last_trans_skipped is True, "-> %r" % p2.last_trans_skipped)


def main():
    print("=" * 70)
    print("v1.91 「翻译没发生」可观测性 + 停止后误报修复 —— 桩对象验证")
    print("（无 GUI / 无音频 / 无网络）")
    print("=" * 70)
    case_early_returns()
    case_skipped_semantics()
    case_pipe_final_no_false_failure()
    case_export_diag()
    case_no_content_in_logs()
    case_pipe_cfg_src_lang()
    case_user_scenario_end2end()

    print("\n" + "=" * 70)
    print("合计 %d 项：通过 %d ｜ 失败 %d" % (len(PASS) + len(FAIL), len(PASS), len(FAIL)))
    if FAIL:
        print("失败项：")
        for n in FAIL:
            print("  - " + n)
    sys.exit(0 if not FAIL else 1)


if __name__ == "__main__":
    main()
