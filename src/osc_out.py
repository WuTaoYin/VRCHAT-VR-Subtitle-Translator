# -*- coding: utf-8 -*-
"""
osc_out.py — OSC 输出模块（VRChat 原生 ChatBox + AI_Talk 双目标）

两个输出目标：
1. VRChat 原生 ChatBox（默认 127.0.0.1:9000）
   - /chatbox/input  ,sTT   参数：文本、是否立即发送(immediate)、是否播放提示音(sfx)
     文本上限 144 字符 / 9 行（VRChat 侧限制；超长由本模块按 chatbox_max_chars 截断）
   - /chatbox/typing ,T     显示/隐藏「正在输入…」指示
   - VRChat 对连续消息有约 1500ms 的间隔限制 → 本模块内置节流
2. AI_Talk（默认 127.0.0.1:9101）
   - /avatar/parameters/AI_TalkText / SpeakerName / ExternalText / UseExternalASR
   - 与旧项目 讯飞识别GUI_云版.py 的实现 **字节完全一致**

设计：所有 socket 均由 OSCRouter 持有并复用，发送加锁，保证线程安全。
"""
import socket
import struct
import threading
import time
from typing import Optional

VRCHAT_HOST = "127.0.0.1"
CHATBOX_PORT = 9000
AITALK_PORT = 9101
CHATBOX_MAX_CHARS = 140          # v1.34：VRChat 官方上限 144 字符 / 9 行，留 4 字余量
CHATBOX_MAX_LINES = 9            # VRChat ChatBox 最多 9 行
CHATBOX_MIN_INTERVAL = 1.5       # VRChat 约 1500ms 消息间隔限制

SEND_MODE_ORIGINAL = "仅原文"
SEND_MODE_TRANSLATED = "仅译文"
SEND_MODE_BILINGUAL = "双语"
SEND_MODES = [SEND_MODE_ORIGINAL, SEND_MODE_TRANSLATED, SEND_MODE_BILINGUAL]

# v1.22：双语的上下顺序（用户可在外观窗口里切换）
BILINGUAL_ORDER_ORIG_FIRST = "原文在上"
BILINGUAL_ORDER_TRANS_FIRST = "译文在上"
BILINGUAL_ORDERS = [BILINGUAL_ORDER_TRANS_FIRST, BILINGUAL_ORDER_ORIG_FIRST]


# ============ OSC 协议（手写） ============
def _pad(data: bytes) -> bytes:
    return data + b"\x00" * ((4 - len(data) % 4) % 4)


def _build_osc(address: str, *args) -> bytes:
    """把 (地址, 参数...) 打包为 OSC 消息。

    支持的参数类型：str(s) / bool(T/F) / int(i) / float(f)。
    注意 bool 判定必须先于 int（bool 是 int 的子类）。
    """
    addr = _pad(address.encode("utf-8") + b"\x00")
    types = b","
    payload = b""
    for a in args:
        if isinstance(a, bool):
            types += b"T" if a else b"F"
        elif isinstance(a, str):
            types += b"s"
            payload += _pad(a.encode("utf-8") + b"\x00")
        elif isinstance(a, int):
            types += b"i"
            payload += struct.pack(">i", a)
        elif isinstance(a, float):
            types += b"f"
            payload += struct.pack(">f", a)
    return addr + _pad(types + b"\x00") + payload


def _clip_prefer_translation(text: str, original: str, translated: str,
                             max_chars: int, max_lines: int = 0) -> str:
    """裁剪到 ChatBox 上限，但**优先保住译文**（v1.34）。

    为什么需要：VRChat 的 ChatBox 上限是 144 字符 / 9 行，超了必须砍。
    旧实现直接砍尾部 —— 而「原文在上」的默认顺序下，被砍掉的正好是译文，
    对方只看到一串中文，等于白翻。

    策略（依次尝试，取第一个装得下的）：
      1. 原样（双语两行都放得下）
      2. 只发译文
      3. 译文按字数硬截断（结尾加「…」）
    """
    text = (text or "").strip()
    if max_chars and max_chars > 0 and len(text) > max_chars:
        tr = (translated or "").strip()
        if tr and len(tr) <= max_chars and text != tr:
            return tr                      # 砍掉原文，保全译文
    if max_lines and max_lines > 0 and len(text.split("\n")) > max_lines:
        tr = (translated or "").strip()
        if tr and len(tr.split("\n")) <= max_lines and text != tr:
            return tr
    return Chatbox.clip(text, max_chars, max_lines)


def _compose_text(original: str, translated: str, mode: str,
                  order: str = "", mark_failed: bool = False) -> str:
    """按发送模式组合最终文本。

    Args:
        order: 双语的上下顺序（v1.22）。"译文在上" → 译文第一行、原文第二行；
               其它值 → 原文在上（历史行为）。对 ChatBox 和 VR 字幕同时生效，
               因为两者都从这里取文本。
        mark_failed: v1.41。仅对**双语**模式生效：当译文为空（翻译失败）时，
               若为 True 则在原文后追加「（翻译失败）」标记，避免用户误以为在正常工作。
               ⚠ VR 字幕调用方**不要**传 True（头显上不该出现该字样，靠状态栏提示即可）。
    """
    original = (original or "").strip()
    translated = (translated or "").strip()
    if mode == SEND_MODE_TRANSLATED:
        return translated or original     # 无译文时回退原文，避免发空
    if mode == SEND_MODE_BILINGUAL:
        if original and translated and translated != original:
            if str(order or "").strip() == BILINGUAL_ORDER_TRANS_FIRST:
                return f"{translated}\n{original}"
            return f"{original}\n{translated}"
        if original and mark_failed:
            # 翻译本应发生却没有译文 → 明确标注，而不是静默只发原文
            return f"{original}\n（翻译失败）"
        return original or translated
    return original                       # 默认「仅原文」


class _UDPSender:
    """UDP 发送基类（socket 复用 + 线程安全）。"""

    def __init__(self, host: str = VRCHAT_HOST, port: int = CHATBOX_PORT):
        self._host = host
        self._port = port
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._closed = False
        self._ensure_sock()

    def _ensure_sock(self):
        if self._sock is None and not self._closed:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send_raw(self, address: str, *args) -> None:
        """发送一条原始 OSC 消息（线程安全）。"""
        msg = _build_osc(address, *args)
        with self._lock:
            if self._closed:
                return
            self._ensure_sock()
            try:
                self._sock.sendto(msg, (self._host, self._port))
            except OSError:
                # UDP 发送失败（如目标不存在）不致命，忽略
                pass

    def close(self):
        with self._lock:
            self._closed = True
            if self._sock is not None:
                try:
                    self._sock.close()
                except Exception:
                    pass
                self._sock = None


class Chatbox(_UDPSender):
    """VRChat 原生 ChatBox 输出。"""

    def __init__(self, host: str = VRCHAT_HOST, port: int = CHATBOX_PORT,
                 max_chars: int = CHATBOX_MAX_CHARS,
                 min_interval: float = CHATBOX_MIN_INTERVAL,
                 max_lines: int = CHATBOX_MAX_LINES):
        super().__init__(host, port)
        self.max_chars = int(max_chars)
        self.max_lines = int(max_lines)
        self.min_interval = float(min_interval)
        self._last_send = 0.0
        self.last_sent_text = ""   # 最近一次实际发出的（已截断）文本，供 VR 字幕同步

    @staticmethod
    def clip(text: str, max_chars: int, max_lines: int = CHATBOX_MAX_LINES) -> str:
        """裁剪到 VRChat ChatBox 可显示范围：先按行数（≤max_lines），再按字符数。

        Args:
            text: 待裁剪文本（可含 \\n）。
            max_chars: 最大字符数（≤0 表示不限）。
            max_lines: 最大行数（≤0 表示不限）。

        Returns:
            裁剪后的文本；超行/超字数时对应位置加省略号「…」。
        """
        text = (text or "").strip()
        # ① 先按行裁（字符裁会破坏行结构，所以先裁行）
        if max_lines and max_lines > 0:
            lines = text.split("\n")
            if len(lines) > max_lines:
                lines = lines[:max_lines]
                lines[-1] = lines[-1] + "…"
                text = "\n".join(lines)
        # ② 再按字符裁
        if max_chars and max_chars > 0 and len(text) > max_chars:
            if max_chars <= 1:
                return text[:max_chars]
            return text[:max_chars - 1] + "…"
        return text

    def _throttle(self):
        """遵守 VRChat 消息间隔限制，避免消息被丢弃。"""
        now = time.time()
        wait = self.min_interval - (now - self._last_send)
        if wait > 0:
            time.sleep(wait)
        self._last_send = time.time()

    def send(self, text: str, immediate: bool = True, sfx: bool = True) -> bool:
        """发送 ChatBox 文本。返回是否真正发送。"""
        clipped = self.clip(text, self.max_chars, self.max_lines)
        self.last_sent_text = clipped     # 记录截断后的实际文本（供 VR 字幕严格同步）
        if not clipped:
            return False
        self._throttle()
        # /chatbox/input  ,sTT   文本 / 立即发送 / 提示音
        self.send_raw("/chatbox/input", clipped, bool(immediate), bool(sfx))
        return True

    def set_typing(self, on: bool) -> None:
        """/chatbox/typing ,T  显示或隐藏「正在输入…」。"""
        self.send_raw("/chatbox/typing", bool(on))


class AITalkOSC(_UDPSender):
    """AI_Talk OSC 输出（与旧项目实现字节一致）。"""

    def __init__(self, host: str = VRCHAT_HOST, port: int = AITALK_PORT):
        super().__init__(host, port)

    def send_text(self, text: str, speaker: str = "") -> None:
        """发送识别/翻译文本到 AI_Talk。"""
        full = f"{speaker}; {text}" if speaker else text
        self.send_raw("/avatar/parameters/AI_TalkText", full)
        if speaker:
            self.send_raw("/avatar/parameters/SpeakerName", speaker)
        self.send_raw("/avatar/parameters/ExternalText", text)

    def take_over_asr(self, on: bool) -> None:
        """通知 AI_Talk 是否接管外部 ASR。"""
        self.send_raw("/avatar/parameters/UseExternalASR", 1.0 if on else 0.0)


class OSCRouter:
    """按配置把文本分发到一个或多个 OSC 目标。"""

    def __init__(self,
                 enable: bool = False,
                 chatbox_enabled: bool = True,
                 chatbox_port: int = CHATBOX_PORT,
                 chatbox_max_chars: int = CHATBOX_MAX_CHARS,
                 chatbox_max_lines: int = CHATBOX_MAX_LINES,
                 typing_indicator: bool = True,
                 aitalk_enabled: bool = True,
                 aitalk_port: int = AITALK_PORT,
                 speaker: str = "",
                 send_mode: str = SEND_MODE_BILINGUAL,
                 bilingual_order: str = BILINGUAL_ORDER_ORIG_FIRST):
        self.enable = bool(enable)
        self.chatbox_enabled = bool(chatbox_enabled)
        self.typing_indicator = bool(typing_indicator)
        self.aitalk_enabled = bool(aitalk_enabled)
        self.speaker = speaker or ""
        self.send_mode = send_mode if send_mode in SEND_MODES else SEND_MODE_BILINGUAL
        # v1.30：ChatBox 也必须遵守「译文在上/原文在上」。
        # 之前 compose() 没接这个参数，导致 ChatBox 永远原文在上、而 VR 字幕是译文在上。
        self.bilingual_order = (bilingual_order
                                if bilingual_order in BILINGUAL_ORDERS
                                else BILINGUAL_ORDER_ORIG_FIRST)
        # 最近一次 send() 实际发出的文本（ChatBox 截断后的结果，或未截断原文），
        # 供 VR 头显字幕严格同步使用（OSC 发什么，VR 就显示什么）。
        self.last_sent_text = ""
        self._chatbox: Optional[Chatbox] = None
        self._aitalk: Optional[AITalkOSC] = None
        try:
            self._chatbox = Chatbox(port=int(chatbox_port), max_chars=int(chatbox_max_chars),
                                    max_lines=int(chatbox_max_lines))
        except Exception:
            self._chatbox = None
        try:
            self._aitalk = AITalkOSC(port=int(aitalk_port))
        except Exception:
            self._aitalk = None

    # ---- 生命周期 ----
    def take_over_asr(self, on: bool):
        """启动/停止时通知 AI_Talk 接管外部 ASR（仅当目标启用）。"""
        if self.enable and self.aitalk_enabled and self._aitalk is not None:
            self._aitalk.take_over_asr(on)

    def set_typing(self, on: bool):
        """翻译期间显示/隐藏 ChatBox 正在输入指示。"""
        if (self.enable and self.chatbox_enabled and self.typing_indicator
                and self._chatbox is not None):
            self._chatbox.set_typing(on)

    def compose(self, original: str, translated: str = "") -> str:
        """【中转站 · 第 1 步】产出即将分发给所有输出的**唯一一份**最终文本。

        这一步就会把 ChatBox 的 144 字上限应用上，从而保证后面的 OSC 输出与
        VR 头显字幕拿到的是**同一个字符串**（否则 ChatBox 收到 144 字、VR 收到
        全文，就又不同步了）。

        Args:
            original: 识别原文。
            translated: 翻译译文。

        Returns:
            最终文本（已按 send_mode 组合、已按 ChatBox 上限裁剪）。
        """
        text = _compose_text(original, translated, self.send_mode, self.bilingual_order)
        if self.chatbox_enabled and self._chatbox is not None:
            try:
                # v1.34：超长时**优先保住译文**。
                # 旧行为是无脑截前 N 个字，而「原文在上」时被砍掉的正是译文，
                # 结果外国人只看到一堆中文 —— 对他毫无意义。
                text = _clip_prefer_translation(
                    text, original, translated,
                    self._chatbox.max_chars, self._chatbox.max_lines)
            except Exception:
                pass
        return text

    def send_text(self, text: str) -> bool:
        """【中转站 · 第 2 步】把中转站产出的同一份文本**原样**分发到各 OSC 目标。

        与 :meth:`send` 的区别：**不再重新 compose**——文本已由 :meth:`compose`
        决定，这里只负责原样分发。

        Args:
            text: 由 :meth:`compose` 产出的最终文本。

        Returns:
            bool：是否发送成功。
        """
        if not self.enable:
            return False
        if not (text or "").strip():
            return False
        sent = False
        if self.chatbox_enabled and self._chatbox is not None:
            try:
                sent = self._chatbox.send(text) or sent
            except Exception:
                pass
        if self.aitalk_enabled and self._aitalk is not None:
            try:
                self._aitalk.send_text(text, speaker=self.speaker)
                sent = True
            except Exception:
                pass
        # 兜底/调试信息：主流程直接用 compose() 返回值，不依赖本属性
        self.last_sent_text = text
        return sent

    def send(self, original: str, translated: str = "") -> bool:
        """按模式组合文本并发送到所有启用目标。返回是否发送成功。

        保留原有签名供其他调用方使用；内部就是「先 compose 再 send_text()」，
        与中转站主流程共用同一套分发逻辑，避免出现两份不一致的实现。

        v1.88b：以前这里直接调 ``_compose_text(original, translated, send_mode)``，
        **漏传 ``bilingual_order``** —— docstring 写着「先 compose」，实现却是第二套，
        结果用户选「译文在上」时这条路径仍按「原文在上」发。改为真调 ``compose()``。
        """
        if not self.enable:
            return False
        return self.send_text(self.compose(original, translated))

    def close(self):
        for obj in (self._chatbox, self._aitalk):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
