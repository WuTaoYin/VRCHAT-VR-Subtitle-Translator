# -*- coding: utf-8 -*-
"""qa_translate_numeric_test.py —— v1.85「纯数字被误判为翻译失败」修复的验证脚本。

覆盖背景（用户实测报的 bug）：说「123」→ 程序显示「翻译失败：未知原因」，
并把「123（翻译失败）」广播到整个 VRChat 房间。

**全程用桩对象**：不起 GUI、不开网络、不碰音频设备。
运行：
    python qa_translate_numeric_test.py

判定：全部用例通过则退出码 0，打印 PASS 汇总；任一失败则退出码 1。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import translator                      # noqa: E402
import speech_pipeline                  # noqa: E402

_PASS = []
_FAIL = []


def check(name, cond, extra=""):
    """记录一条断言结果。cond 为真记 PASS，否则记 FAIL。"""
    if cond:
        _PASS.append(name)
        print("  [PASS] %s %s" % (name, extra))
    else:
        _FAIL.append(name)
        print("  [FAIL] %s %s" % (name, extra))


# --------------------------------------------------------------- 桩：HTTP
class _FakeResp(object):
    """伪造的 requests.Response：只提供 _call_llm 用到的 status_code / json()。"""

    def __init__(self, content, status=200):
        self.status_code = status
        self._content = content

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


class _FakeSession(object):
    """伪造的 requests.Session：记录调用次数，返回固定 content。"""

    def __init__(self, content):
        self.content = content
        self.calls = []
        self.trust_env = True
        self.proxies = {}

    def post(self, url, headers=None, data=None, timeout=None):
        self.calls.append(url)
        return _FakeResp(self.content)


class _NoNetSession(object):
    """只要被调用就炸 —— 用来证明「纯数字根本不该发起网络请求」。"""

    def __init__(self):
        self.calls = []
        self.trust_env = True
        self.proxies = {}

    def post(self, url, headers=None, data=None, timeout=None):
        self.calls.append(url)
        raise AssertionError("纯数字/纯符号不该发起任何网络请求，但 post() 被调用了")


def _mk_translator(session, fallback="AI 翻译"):
    """造一个配置齐全的 Translator，并把网络层换成桩。"""
    cfg = translator.LLMConfig(
        base_url="https://example.invalid", api_key="sk-unit-test",
        model="unit-model", fallback=fallback)
    tr = translator.Translator(cfg)
    tr._session = session
    return tr


# ============================================================ 1. _has_translatable_char
def case_has_translatable_char():
    print("\n[1] _has_translatable_char 字符系统判定")
    f = translator._has_translatable_char
    should_be_true = [
        ("hello", "拉丁"), ("Hello World", "拉丁带空格"),
        ("你好", "汉字"), ("粤语", "汉字"),
        ("こんにちは", "日文假名"), ("안녕하세요", "韩文"),
        ("Привет", "西里尔"), ("Ελλάδα", "希腊"),
        ("สวัสดี", "泰文"), ("مرحبا", "阿拉伯文"),
        ("नमस्ते", "天城文"), ("Việt Nam", "越南语扩展拉丁"),
        ("café", "带重音拉丁"),
    ]
    for s, why in should_be_true:
        check("含可翻译字符(%s) %r" % (why, s), f(s) is True)

    should_be_false = [
        ("123", "纯数字"), ("1234567", "长数字"),
        ("...", "纯点"), ("!!!", "纯感叹号"),
        ("2026-10-29", "纯日期"), ("1 23", "数字带空格"),
        ("😀", "纯 emoji"), ("🎉🎊", "多 emoji"),
        ("", "空串"), ("   ", "纯空白"), ("-_=+", "纯符号"),
    ]
    for s, why in should_be_false:
        check("无可翻译字符(%s) %r" % (why, s), f(s) is False)

    check("None 安全", f(None) is False)


# ============================================================ 2. 纯数字不走 LLM
def case_numeric_early_return():
    print("\n[2] translate() 对纯数字/纯符号：原样透传 + 零网络请求")
    cases = ["123", "1234567", "...", "!!!", "2026-10-29", "1 23", "😀"]
    for s in cases:
        sess = _NoNetSession()
        tr = _mk_translator(sess)
        out = tr.translate(s, source_lang="中文", target_lang="英语")
        check("translate(%r) 返回原样" % s, out == s, "-> %r" % out)
        check("translate(%r) 未发起网络" % s, len(sess.calls) == 0,
              "post 次数=%d" % len(sess.calls))
        check("translate(%r) last_raw 已记录" % s, tr.last_raw == s)


# ============================================================ 2b. 免费兜底引擎也走早退
def case_free_fallback_early_return():
    print("\n[2b] 免费兜底引擎（MyMemory / Google）：纯数字也不发网络请求")
    for mode in ("MyMemory（免费·国内）", "Google（免费·需代理）"):
        sess = _NoNetSession()
        tr = _mk_translator(sess, fallback=mode)

        # free_translate 内部自建 Session（不走 tr._session），所以这里再堵一层：
        # 只要早退没生效、真的进了免费兜底分支，这个函数就会被调到并炸掉。
        real_free = translator.free_translate
        calls = []

        def _boom(text, src, tgt, m, _rf=real_free, _c=calls):
            _c.append(m)
            raise AssertionError("纯数字不该进免费兜底分支，但 free_translate 被调用了")

        translator.free_translate = _boom
        try:
            out = tr.translate("123", source_lang="中文", target_lang="英语")
        finally:
            translator.free_translate = real_free

        check("[%s] 返回原样" % mode, out == "123", "-> %r" % out)
        check("[%s] free_translate 未被调用" % mode, len(calls) == 0,
              "调用次数=%d" % len(calls))
        check("[%s] _session.post 未被调用" % mode, len(sess.calls) == 0,
              "post 次数=%d" % len(sess.calls))
        check("[%s] last_fallback 未被污染" % mode, tr.last_fallback == "")

    # 正常文字仍要真的走免费兜底（不能被早退误伤）
    real_free = translator.free_translate
    seen = []

    def _fake(text, src, tgt, m, _s=seen):
        _s.append((text, m))
        return ("Hello", "MyMemory")

    translator.free_translate = _fake
    try:
        tr2 = _mk_translator(_NoNetSession(), fallback="MyMemory（免费·国内）")
        out2 = tr2.translate("你好", source_lang="中文", target_lang="英语")
    finally:
        translator.free_translate = real_free
    check("正常文字仍走免费兜底", out2 == "Hello" and len(seen) == 1,
          "-> %r, free_translate 调用=%d" % (out2, len(seen)))


# ============================================================ 2c. 空文本不能被吞
def case_empty_text_not_swallowed():
    print("\n[2c] 空文本：新早退不得吞掉，必须照旧抛 TranslationError")
    # 免费兜底分支要真的被走到才能证明「没被新早退短路」，
    # 但 free_translate 内部会自建 Session 发真请求 —— 这里桩掉，保持无网络。
    real_free = translator.free_translate
    seen = []

    def _no_result(text, src, tgt, m, _s=seen):
        _s.append((text, m))
        return ("", "")

    translator.free_translate = _no_result
    try:
        for mode in ("AI 翻译", "MyMemory（免费·国内）", "Google（免费·需代理）"):
            tr = _mk_translator(_NoNetSession(), fallback=mode)
            raised = ""
            try:
                tr.translate("", source_lang="中文", target_lang="英语")
            except translator.TranslationError as e:
                raised = str(e)
            check("[%s] translate('') 抛 TranslationError" % mode,
                  bool(raised), "-> %r" % raised[:40])
    finally:
        translator.free_translate = real_free

    # AI 翻译路径：空文本的文案必须仍是「待翻译文本为空」（不被早退改写）
    tr = _mk_translator(_NoNetSession())
    raised = ""
    try:
        tr.translate("", source_lang="中文", target_lang="英语")
    except translator.TranslationError as e:
        raised = str(e)
    check("[AI 翻译] 文案仍是「待翻译文本为空」", "待翻译文本为空" in raised,
          "-> %r" % raised)

    # 免费兜底路径确实被走到了（证明只是绕过早退，不是整段被跳过）
    check("免费兜底分支对空文本仍被调用", any(t == "" for t, _m in seen),
          "调用记录=%s" % (seen,))

    # None / 纯空白同样不能被吞
    tr = _mk_translator(_NoNetSession())
    raised = ""
    try:
        tr.translate("   ", source_lang="中文", target_lang="英语")
    except translator.TranslationError as e:
        raised = str(e)
    check("translate('   ') 抛 TranslationError", "待翻译文本为空" in raised,
          "-> %r" % raised)
    check("translate('   ') 未被 diag 记成成功",
          bool(tr.diag_snapshot()) and tr.diag_snapshot()[-1]["error"] != "",
          "-> %r" % (tr.diag_snapshot()[-1]["error"] if tr.diag_snapshot() else None))


# ============================================================ 2d. diag_ring 留痕
def case_passthrough_diag_ring():
    print("\n[2d] 早退透传也必须落进 diag_ring（新增证据链）")
    for mode in ("AI 翻译", "MyMemory（免费·国内）", "Google（免费·需代理）"):
        tr = _mk_translator(_NoNetSession(), fallback=mode)
        tr.translate("1234567", source_lang="中文", target_lang="英语")
        snap = tr.diag_snapshot()
        ok = (len(snap) == 1 and snap[0]["orig_len"] == 7
              and snap[0]["out_len"] == 7 and snap[0]["raw_len"] == 7
              and snap[0]["error"] == "")
        check("[%s] 透传记录已入 diag_ring" % mode, ok,
              "-> %s" % (snap[0] if snap else None))


# ============================================================ 3. _clean_translation 守卫
def case_clean_translation():
    print("\n[3] _clean_translation：真回显仍丢弃，数字回显保留")
    ct = translator._clean_translation

    # 真回显（含汉字）→ 必须仍被丢弃，否则模型偷懒回显原文就没人拦了
    check("回显中文原文 -> 空", ct("你好", "你好") == "")
    check("回显英文原文 -> 空", ct("Hello", "Hello") == "")
    check("回显日文原文 -> 空", ct("こんにちは", "こんにちは") == "")
    check("双语回显：丢原文留译文",
          ct("你好\nHello", "你好") == "Hello", "-> %r" % ct("你好\nHello", "你好"))

    # 数字/符号「回显」→ 现在是有效译文，必须保留
    check("数字回显 -> 保留", ct("123", "123") == "123", "-> %r" % ct("123", "123"))
    check("日期回显 -> 保留", ct("2026-10-29", "2026-10-29") == "2026-10-29")
    check("纯点回显 -> 保留", ct("...", "...") == "...")
    check("emoji 回显 -> 保留", ct("😀", "😀") == "😀")

    # 正常译文不受影响
    check("正常译文保留", ct("Hello world", "你好世界") == "Hello world")
    check("重复行去重仍生效", ct("Hello\nHello", "你好") == "Hello")
    check("剥包裹引号仍生效", ct('"Hello"', "你好") == "Hello")


# ============================================================ 4. 正常文字仍走 LLM
def case_normal_text_still_uses_llm():
    print("\n[4] 正常文字：仍照旧调 LLM（不能被早退误伤）")
    sess = _FakeSession("Hello")
    tr = _mk_translator(sess)
    out = tr.translate("你好", source_lang="中文", target_lang="英语")
    check("正常文字返回译文", out == "Hello", "-> %r" % out)
    check("正常文字走了网络", len(sess.calls) == 1, "post 次数=%d" % len(sess.calls))
    check("正常文字 last_raw 记录原始返回", tr.last_raw == "Hello")


# ============================================================ 5. 真·空译文要有原因
def case_empty_output_has_reason():
    print("\n[5] 模型回显导致译文为空：Translator 侧仍返回空（守卫生效）")
    sess = _FakeSession("你好")          # 模型把中文原样返回 = 真回显
    tr = _mk_translator(sess)
    out = tr.translate("你好", source_lang="中文", target_lang="英语")
    check("真回显 -> 译文为空", out == "", "-> %r" % out)
    check("真回显时 last_raw 保留证据", tr.last_raw == "你好")
    check("真回显触发了 strict 重试", len(sess.calls) == 2,
          "post 次数=%d" % len(sess.calls))


# ============================================================ 6. 诊断环形缓冲 + 隐私
def case_diag_ring():
    print("\n[6] diag_ring：留痕 + 隐私红线（原文只存前 8 字）")
    sess = _FakeSession("Hello")
    tr = _mk_translator(sess)
    tr.translate("这是一句比较长的中文原文不应该被完整存进诊断", "中文", "英语")
    snap = tr.diag_snapshot()
    check("diag_snapshot 有记录", len(snap) == 1, "条数=%d" % len(snap))
    if snap:
        d = snap[0]
        check("orig_head 不超过 8 字", len(d["orig_head"]) <= 8,
              "-> %r" % d["orig_head"])
        check("orig_len 记录真实长度", d["orig_len"] == len(
            "这是一句比较长的中文原文不应该被完整存进诊断"))
        check("记录了 raw_head", isinstance(d["raw_head"], str))
        check("记录了 out_len", d["out_len"] == 5)
        check("error 为空（本次成功）", d["error"] == "")
        check("字段齐全", set(["ts", "src", "tgt", "orig_len", "orig_head",
                              "raw_len", "raw_head", "out_len", "elapsed",
                              "fallback", "error"]).issubset(set(d.keys())))

    # 抛异常也要留痕
    tr2 = _mk_translator(_FakeSession("x"))
    tr2.config.api_key = ""
    try:
        tr2.translate("你好", "中文", "英语")
    except translator.TranslationError:
        pass
    snap2 = tr2.diag_snapshot()
    check("抛异常也留痕", len(snap2) == 1 and "API Key" in (snap2[0]["error"] or ""),
          "-> %r" % (snap2[0]["error"] if snap2 else None))

    # 上限 20 条
    tr3 = _mk_translator(_NoNetSession())
    for i in range(25):
        tr3.translate(str(i), "中文", "英语")
    check("diag_ring 上限 20", len(tr3.diag_snapshot()) == 20,
          "条数=%d" % len(tr3.diag_snapshot()))


# ============================================================ 7. speech_pipeline
def _mk_pipe(cfg, log_box):
    """绕过 __init__ 造一个 SpeechPipeline（避免碰音频设备）。"""
    p = speech_pipeline.SpeechPipeline.__new__(speech_pipeline.SpeechPipeline)
    p._cfg = cfg
    p.name = "unit"
    p._log_fn = lambda m: log_box.append(m)
    p.last_trans_error = ""
    p.last_trans_skipped = False
    p._fb_logged = False
    return p


def case_pipeline_empty_reason():
    print("\n[7] speech_pipeline：空译文必须有原因，且日志带模型原始返回")
    log_box = []
    sess = _FakeSession("你好")            # 模型回显中文原文 → 译文空
    tr = _mk_translator(sess)
    p = _mk_pipe({"use_llm_translate": True, "translator": tr,
                  "src_lang": "中文", "tgt_lang": "英语"}, log_box)
    out = p._maybe_llm_translate("你好")
    check("回显 -> 译文空", out == "", "-> %r" % out)
    check("last_trans_error 非空（不再是「未知原因」）",
          bool(p.last_trans_error), "-> %r" % p.last_trans_error)
    check("原因里含目标语言", "英语" in p.last_trans_error)
    check("日志里带模型原始返回证据",
          any("模型原始返回" in m and "你好" in m for m in log_box),
          "日志 %d 行" % len(log_box))
    check("空译文不算 skipped", p.last_trans_skipped is False)


def case_pipeline_success():
    print("\n[8] speech_pipeline：成功翻译清空原因、skipped=False")
    log_box = []
    tr = _mk_translator(_FakeSession("Hello"))
    p = _mk_pipe({"use_llm_translate": True, "translator": tr,
                  "src_lang": "中文", "tgt_lang": "英语"}, log_box)
    p.last_trans_error = "上一次的旧错误"
    out = p._maybe_llm_translate("你好")
    check("成功返回译文", out == "Hello", "-> %r" % out)
    check("成功后 last_trans_error 清空", p.last_trans_error == "")
    check("成功后 skipped=False", p.last_trans_skipped is False)


def case_pipeline_room_skip():
    print("\n[9] speech_pipeline：房间模式「合理地不翻译」-> last_trans_skipped=True")
    log_box = []
    tr = _mk_translator(_NoNetSession())     # 若真去调网络，测试会炸
    p = _mk_pipe({"use_llm_translate": True, "translator": tr,
                  "src_lang": "中文", "tgt_lang": "中文",
                  "targets_resolver": lambda s: []}, log_box)
    out = p._maybe_llm_translate("你好")
    check("房间模式跳过 -> 返回空", out == "", "-> %r" % out)
    check("last_trans_skipped=True", p.last_trans_skipped is True)
    check("未发起网络请求", len(tr._session.calls) == 0)


def case_pipeline_exception():
    print("\n[10] speech_pipeline：抛异常 -> 原因=异常信息，skipped=False")
    log_box = []

    class _Boom(object):
        last_raw = ""

        def translate(self, text, source_lang="中文", target_lang="英语"):
            raise translator.TranslationError("翻译服务返回 HTTP 401：密钥无效")

    p = _mk_pipe({"use_llm_translate": True, "translator": _Boom(),
                  "src_lang": "中文", "tgt_lang": "英语"}, log_box)
    out = p._maybe_llm_translate("你好")
    check("异常 -> 译文空", out == "", "-> %r" % out)
    check("异常 -> 原因=异常信息", "401" in p.last_trans_error,
          "-> %r" % p.last_trans_error)
    check("异常 -> skipped=False", p.last_trans_skipped is False)


def main():
    print("=" * 64)
    print("v1.85 纯数字误判修复 —— 桩对象验证（无网络 / 无 GUI / 无音频）")
    print("=" * 64)
    case_has_translatable_char()
    case_numeric_early_return()
    case_free_fallback_early_return()
    case_empty_text_not_swallowed()
    case_passthrough_diag_ring()
    case_clean_translation()
    case_normal_text_still_uses_llm()
    case_empty_output_has_reason()
    case_diag_ring()
    case_pipeline_empty_reason()
    case_pipeline_success()
    case_pipeline_room_skip()
    case_pipeline_exception()

    print("\n" + "=" * 64)
    print("汇总：PASS=%d  FAIL=%d" % (len(_PASS), len(_FAIL)))
    if _FAIL:
        print("失败用例：")
        for n in _FAIL:
            print("  - %s" % n)
    print("=" * 64)
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
