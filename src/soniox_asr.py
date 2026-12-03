# -*- coding: utf-8 -*-
"""soniox_asr.py — Soniox 实时流式语音识别（自动多语言 + 可选内置翻译）。

设计要点（与整段式讯飞识别不同）：
  - **长连接**：一个会话持续推送 PCM 音频（握手 ~1.3s，不能每句新建连接）。
  - **VAD 只做断句**：音频实时喂给 Soniox 持续处理；VAD 检测到句尾时调 finalize()
    让服务端收尾，再取回累积的「原文 / 译文」。
  - **原文/译文分离**：token 的 translation_status=="translation" 是译文，其余
    (original/none) 是原文；分别累积。
  - **子词直接 join**：Soniox 的 token 是子词（"Bon"+"jour"），必须 "".join()，
    绝不能用空格拼接。
  - **不抛异常**：所有公开方法内部 try/except，错误走 logger。

依赖：websocket-client（项目已有），无新增第三方依赖。
协议参考（已实测）：wss://stt-rt.soniox.com/transcribe-websocket
"""
import json
import re
import threading
import time

import websocket

# 服务端要求「每 40 秒至少一帧（含音频）」，否则以 1001 关闭。留点余量。
DEFAULT_KEEPALIVE_SEC = 40.0
_KEEPALIVE_CHECK_SEC = 5.0      # 每隔多久检查一次是否该发 keepalive
_RECV_SOCK_TIMEOUT = 15.0       # recv 的 socket 超时（超时会 continue，顺带做 keepalive 检查）
_START_SNIFF_TIMEOUT = 1.5      # start() 时嗅探首条消息，快速发现鉴权/参数错误
_RECONNECT_MIN_INTERVAL = 10.0  # feed() 自动重连的最小间隔（防风暴）

# 特殊标记 token（<end> / <fin> / <silence> …）：仅在 enable_endpoint_detection 时出现，
# 是 is_final=true 的控制标记，绝不能当作正文拼进去（否则用户会看到字面 <end> 还占 144 字上限）。
_MARKER_RE = re.compile(r"^<[A-Za-z_]+>$")
# 防御：万一标记与正文粘在同一 token（如 "lattes.<end>"），把这些片段剔掉
_MARKER_RE_INLINE = re.compile(r"<[A-Za-z_]+>")


def _clean_cjk_spacing(s: str) -> str:
    """清理中文里「不该有」的空格（Soniox 中文译文是逐字 token，句间会混入独立空格 token）。

    只做三件事，**不动 CJK 与 Latin 之间的空格**（中英混排 `用 Python 写的` 必须保留）：
      ① 去掉 CJK 标点后面的空格（？。，、；：！）等）；
      ② 去掉两个 CJK 字符之间的空格；
      ③ 去首尾空白。
    纯英文完全不受影响（没有 CJK 字符/标点）。
    """
    if not s:
        return s
    # ① CJK 标点后的空格
    s = re.sub(r"(?<=[。，、；：？！）】」』》”’…—])\s+", "", s)
    # ② 两个 CJK 字符（含中日韩标点区）之间的空格
    s = re.sub(
        r"(?<=[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\u3000-\u303f])"
        r"\s+(?=[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\u3000-\u303f])",
        "", s)
    # ③ 首尾空白
    return s.strip()


class SonioxError(Exception):
    """Soniox 识别异常。"""


class SonioxRealtimeASR:
    """Soniox 实时流式识别客户端（线程安全，公开方法不抛异常）。"""

    WS_URL = "wss://stt-rt.soniox.com/transcribe-websocket"

    def __init__(self, api_key, model="stt-rt-v5", target_lang_code=None,
                 enable_translation=True, proxy=None, logger=None,
                 keepalive_sec=DEFAULT_KEEPALIVE_SEC):
        """初始化（不建连）。

        Args:
            api_key: Soniox API Key。
            model: 模型名，默认 stt-rt-v5。
            target_lang_code: 内置翻译目标语言 ISO 码（如 "zh"）。None 或
                enable_translation=False 时不发 translation 块。
            enable_translation: 是否启用内置翻译。
            proxy: "http://127.0.0.1:7890" 或 "host:port"；None/"" 表示直连。
            logger: 单参可调用对象，用于写日志（可为 None）。
            keepalive_sec: 空闲多久发一次 keepalive（默认 40s）。
        """
        self._api_key = (api_key or "").strip()
        self._model = model or "stt-rt-v5"
        self._target = target_lang_code or None
        self._enable_translation = bool(enable_translation and target_lang_code)
        self._proxy = (proxy or "").strip() or None
        self._logger = logger or (lambda m: None)
        self._keepalive_sec = float(keepalive_sec)

        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

        self._ws = None
        self._recv_thread = None
        self._running = False
        self._finished = False
        self._error = ""

        # 累积缓冲（受 _lock 保护）
        self._final_orig = []
        self._final_trans = []
        # v1.51：**尚未定稿的临时尾巴**（Soniox 会把当前不稳定的一段反复重发）。
        # 每次收到消息时**整体覆盖**，绝不累加，否则会出现「我想去我想去公园」。
        self._partial_orig = ""
        self._partial_trans = ""
        self._final_proc_ms = 0
        self._total_proc_ms = 0
        self._resp_count = 0
        self._last_language = ""
        self._endpoint_count = 0        # 收到的 <end> 标记次数（暂只统计，备用）
        self._last_endpoint_ts = 0.0

        # 发送 / keepalive 时间戳
        self._last_send_ts = 0.0
        self._last_keepalive_check = 0.0
        self._last_reconnect_ts = 0.0
        self._warned_not_connected = False

    # ---------------- 内部工具 ----------------
    def _log(self, msg):
        try:
            self._logger(msg)
        except Exception:
            pass

    @staticmethod
    def _parse_proxy(proxy):
        """把 "http://host:port" / "host:port" / "user:pass@host:port" 解析为 (host, port)。"""
        if not proxy:
            return None, None
        p = proxy.strip().rstrip("/")
        for prefix in ("http://", "https://", "socks5h://", "socks5://"):
            if p.startswith(prefix):
                p = p[len(prefix):]
                break
        if "@" in p:                       # 去掉 user:pass@
            p = p.split("@", 1)[1]
        if ":" in p:
            h, _, port = p.rpartition(":")
            try:
                return (h or None), int(port)
            except ValueError:
                return (h or None), None
        return (p or None), None

    def _ws_kwargs(self):
        kw = {"header": [f"Authorization: Bearer {self._api_key}"]}
        host, port = self._parse_proxy(self._proxy)
        if host:
            kw["http_proxy_host"] = host
            if port:
                kw["http_proxy_port"] = port
        else:
            # proxy 为空 = 直连。必须显式 http_no_proxy=["*"]，否则 websocket-client
            # 会自动套用系统/环境代理（HTTP_PROXY/HTTPS_PROXY）。
            kw["http_no_proxy"] = ["*"]
        return kw

    def _build_start_msg(self) -> str:
        msg = {
            "model": self._model,
            "audio_format": "pcm_s16le",   # 注意：不是 s16le / linear16
            "sample_rate": 16000,          # raw 格式必须带
            "num_channels": 1,             # raw 格式必须带
            "enable_language_identification": True,
            "enable_endpoint_detection": True,
            "max_endpoint_delay_ms": 1500,
            "api_key": self._api_key,      # 旧字段，双发兼容（header 优先）
        }
        if self._enable_translation and self._target:
            msg["translation"] = {"type": "one_way", "target_language": self._target}
        return json.dumps(msg)

    def _send(self, data) -> bool:
        """线程安全发送。str=文本帧 / bytes=二进制帧（音频）。

        重要：websocket-client 的 ws.send(bytes) 默认用 **文本** OPCODE，
        会把 PCM 当文本帧发出去 → 服务端无法解析。音频必须显式用 OPCODE_BINARY。
        """
        with self._send_lock:
            ws = self._ws
            if ws is None:
                return False
            try:
                if isinstance(data, (bytes, bytearray)):
                    ws.send(bytes(data), opcode=websocket.ABNF.OPCODE_BINARY)
                else:
                    ws.send(data)
                self._last_send_ts = time.time()
                return True
            except Exception as e:
                self._log(f"⚠ Soniox 发送失败: {e}")
                return False

    def _reset_buffers_locked(self):
        self._final_orig = []
        self._final_trans = []
        # v1.51：临时尾巴一并清掉（否则重连/重置后还会残留上一轮的半句）
        self._partial_orig = ""
        self._partial_trans = ""
        self._final_proc_ms = 0
        self._total_proc_ms = 0
        self._resp_count = 0

    def _take_buffers(self):
        with self._lock:
            # 拼接后清理中文多余空格（原文/译文都清；纯英文/中英混排的空格保留）
            orig = _clean_cjk_spacing("".join(self._final_orig))
            trans = _clean_cjk_spacing("".join(self._final_trans))
            self._final_orig = []
            self._final_trans = []
            # v1.51：定稿取走后，临时尾巴也没有意义了（它会被并入 final 或作废）
            self._partial_orig = ""
            self._partial_trans = ""
            return orig, trans

    # ------------------------------------------------------------ v1.32
    def pending_chars(self) -> int:
        """当前已累积、尚未断句上屏的**原文**字数。

        Soniox 是流式的：token 一边到就一边累积在 ``_final_orig`` 里，
        只有 ``finalize()`` 才交给上层。上层可以用这个方法实现
        「文字攒满了就立刻上屏，不等静音」。
        """
        try:
            with self._lock:
                return len("".join(self._final_orig).strip())
        except Exception:
            return 0

    def peek_text(self):
        """**不改动缓冲**地取当前累积的原文 + 译文（v1.33 / v1.51）。

        用于「实时更新」字幕：每隔一小段时间偷看一次当前识别到哪儿了，
        先显示出来，真正的断句仍由 ``finalize()`` 完成。

        v1.51：返回值 = **已定稿** ``_final_*`` + **临时尾巴** ``_partial_*``，
        实现「说到哪、字出到哪」。返回 ``(原文, 内置译文)``，没有内容时 ``("", "")``。
        """
        try:
            with self._lock:
                orig = _clean_cjk_spacing(
                    "".join(self._final_orig) + self._partial_orig)
                trans = _clean_cjk_spacing(
                    "".join(self._final_trans) + self._partial_trans)
            return orig, trans
        except Exception:
            return "", ""

    def peek_partial(self):
        """v1.51：只取「尚未定稿的临时尾巴」``(partial_orig, partial_trans)``。

        上层用它把 ``peek_text()`` 拆成「已定稿 / 临时」两段：
        只有「已定稿」变长时才值得重新翻译，纯粹临时尾巴变长就只刷字幕。

        Returns:
            (str, str)：没有临时内容时返回 ``("", "")``。
        """
        try:
            with self._lock:
                return (_clean_cjk_spacing(self._partial_orig),
                        _clean_cjk_spacing(self._partial_trans))
        except Exception:
            return "", ""

    def _close_ws(self):
        ws = self._ws
        self._ws = None
        self._running = False
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _maybe_keepalive(self):
        """空闲超过 keepalive_sec 就发一帧 keepalive（每 5s 最多检查一次）。"""
        try:
            now = time.time()
            if now - self._last_keepalive_check < _KEEPALIVE_CHECK_SEC:
                return
            self._last_keepalive_check = now
            if now - self._last_send_ts >= self._keepalive_sec:
                self._send(json.dumps({"type": "keepalive"}))
        except Exception:
            pass

    def _handle_message(self, msg):
        """处理一条服务端 JSON 消息（在接收线程/start 嗅探里调用）。"""
        if not isinstance(msg, dict):
            return
        # 出错
        if "error_code" in msg or "error_type" in msg:
            err = msg.get("error_message") or msg.get("error_type") or "未知错误"
            code = msg.get("error_code")
            with self._lock:
                self._error = f"Soniox 错误 {code}: {err}"
                if code == 413:            # max_duration_reached → 需重连
                    self._running = False
                self._cond.notify_all()
            self._log(f"❌ Soniox 错误 {code}: {err}")
            return
        # 正常 token / 进度
        with self._lock:
            self._resp_count += 1
            # v1.51：本条消息里的**临时结果**（不稳定尾巴）先收在局部，
            # 处理完后整体覆盖到 self._partial_*（Soniox 每次都会重发当前尾巴，
            # 累加会导致「我想去我想去公园」）。
            p_orig = []
            p_trans = []
            for tok in (msg.get("tokens") or []):
                if not isinstance(tok, dict):
                    continue
                is_final = bool(tok.get("is_final"))
                txt = tok.get("text") or ""
                # 只用【源语言】更新 last_language：翻译 token 的 language 是【目标语言】，
                # 会污染「跟随对方」。翻译 token 用 source_language（缺失则跳过，绝不退回 language）；
                # 原文 token 用 language。
                # v1.51：语言判定**只对 final token** 生效（临时结果反复变，会污染「跟随对方」）。
                if is_final:
                    _tok_lang = tok.get("language")
                    _tok_src = tok.get("source_language")
                    _is_trans = (tok.get("translation_status") == "translation")
                    if _is_trans:
                        _src = _tok_src      # 翻译 token：只认 source_language（缺失则跳过，绝不退回 language）
                    else:
                        _src = _tok_lang or _tok_src   # 原文/标记 token：language 优先，其次 source_language
                    if _src:
                        self._last_language = _src
                if not txt:
                    continue
                # ① 纯标记 token（<end>/<fin>/<silence>…）不进正文（原文/译文/临时结果都不进）
                stripped = txt.strip()
                if _MARKER_RE.match(stripped):
                    if is_final and stripped == "<end>":
                        self._endpoint_count += 1
                        self._last_endpoint_ts = time.time()
                    continue
                # ② 防御：标记与正文粘连（如 "lattes.<end>"）时剔除标记片段
                if "<" in txt and ">" in txt:
                    txt = _MARKER_RE_INLINE.sub("", txt)
                    if not txt.strip():
                        continue
                _is_trans_tok = (tok.get("translation_status") == "translation")
                if not is_final:
                    # v1.51：临时结果 → 本条消息的局部缓冲（覆盖式，不累加）
                    (p_trans if _is_trans_tok else p_orig).append(txt)
                    continue
                if _is_trans_tok:
                    self._final_trans.append(txt)
                else:                            # original / none 都是口述原文
                    self._final_orig.append(txt)
            # v1.51：整体覆盖临时尾巴。本条消息只含 final token 时这里自然清空
            #（final 已并入 _final_*，旧尾巴作废）。
            self._partial_orig = "".join(p_orig)
            self._partial_trans = "".join(p_trans)
            fp = msg.get("final_audio_proc_ms")
            tp = msg.get("total_audio_proc_ms")
            if isinstance(fp, (int, float)):
                self._final_proc_ms = int(fp)
            if isinstance(tp, (int, float)):
                self._total_proc_ms = int(tp)
            if msg.get("finished"):
                self._finished = True
            self._cond.notify_all()

    def _recv_loop(self):
        while True:
            with self._lock:
                ws = self._ws
                running = self._running
            if ws is None or not running:
                break
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                # 长连接空闲读超时是正常的：continue 并顺带做 keepalive
                self._maybe_keepalive()
                continue
            except Exception as e:
                # 某些版本超时可能抛别的异常类型，按字符串兜底识别
                if "timed out" in str(e).lower() or "timeout" in type(e).__name__.lower():
                    self._maybe_keepalive()
                    continue
                with self._lock:
                    if self._running and not self._finished:
                        self._error = f"接收异常: {type(e).__name__}: {e}"
                        self._running = False
                        self._cond.notify_all()
                self._log(f"⚠ Soniox 接收结束: {type(e).__name__}: {e}")
                break
            if raw is None or raw == "" or raw == b"":
                with self._lock:
                    self._running = False
                    self._cond.notify_all()
                break
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            self._handle_message(msg)
            self._maybe_keepalive()

    # ---------------- 公开 API ----------------
    def start(self):
        """建连 + 发 start 配置。返回 (成功, 错误描述)。失败不抛异常。"""
        try:
            return self._start_locked()
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    def _start_locked(self):
        with self._lock:
            self._close_ws()
            try:
                ws = websocket.create_connection(
                    self.WS_URL, timeout=_RECV_SOCK_TIMEOUT, **self._ws_kwargs())
            except Exception as e:
                return False, f"连接失败: {type(e).__name__}: {e}"
            try:
                ws.send(self._build_start_msg())
                self._last_send_ts = time.time()
            except Exception as e:
                try:
                    ws.close()
                except Exception:
                    pass
                return False, f"发送 start 失败: {e}"

            # 嗅探首条消息：快速发现鉴权/参数错误（假 key 会在 ~340ms 内回 401）
            first = None
            try:
                ws.settimeout(_START_SNIFF_TIMEOUT)
                first = ws.recv()
            except Exception:
                first = None
            finally:
                try:
                    ws.settimeout(_RECV_SOCK_TIMEOUT)
                except Exception:
                    pass

            if first:
                fm = None
                try:
                    fm = json.loads(first)
                except Exception:
                    fm = None
                if isinstance(fm, dict) and ("error_code" in fm or "error_type" in fm):
                    err = fm.get("error_message") or fm.get("error_type") or "未知错误"
                    code = fm.get("error_code")
                    try:
                        ws.close()
                    except Exception:
                        pass
                    return False, f"Soniox 错误 {code}: {err}"
                if isinstance(fm, dict):
                    self._handle_message(fm)   # 处理首条正常响应（可能是空 token 列表）

            self._ws = ws
            self._running = True
            self._finished = False
            self._error = ""
            self._reset_buffers_locked()
            self._last_keepalive_check = time.time()
            self._recv_thread = threading.Thread(target=self._recv_loop, daemon=True)
            self._recv_thread.start()
            return True, ""

    def feed(self, pcm_s16le: bytes) -> None:
        """推送音频（任意线程可调用，内部加锁）。未连接时尝试重连/静默丢弃。"""
        try:
            if not self.is_alive:
                now = time.time()
                if now - self._last_reconnect_ts >= _RECONNECT_MIN_INTERVAL:
                    self._last_reconnect_ts = now
                    ok, err = self.start()
                    if not ok:
                        if not self._warned_not_connected:
                            self._log(f"⚠ Soniox 未连接且重连失败: {err}")
                            self._warned_not_connected = True
                        return
                    self._log("🔄 Soniox 已重连")
                else:
                    if not self._warned_not_connected:
                        self._log("⚠ Soniox 未连接，音频丢弃")
                        self._warned_not_connected = True
                    return
            self._warned_not_connected = False
            if pcm_s16le:
                self._send(pcm_s16le)
        except Exception as e:
            self._log(f"⚠ Soniox feed 异常: {e}")

    def finalize(self, timeout=2.0):
        """断句收尾：发 finalize → 等 final_audio_proc_ms 追上 total_audio_proc_ms
        （或超时）→ 返回 (原文, 译文) 并清空累积。永不抛异常。"""
        try:
            with self._lock:
                base_resp = self._resp_count
            if not self._send(json.dumps({"type": "finalize"})):
                return self._take_buffers()
            deadline = time.time() + max(0.1, float(timeout))
            with self._cond:
                while True:
                    # 至少收到一条 finalize 之后的新响应，且没有 pending token
                    if (self._resp_count > base_resp
                            and self._total_proc_ms > 0
                            and self._final_proc_ms >= self._total_proc_ms):
                        break
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        break
                    self._cond.wait(remaining)
            return self._take_buffers()
        except Exception as e:
            self._log(f"⚠ Soniox finalize 异常: {e}")
            return "", ""

    def reset(self) -> None:
        """清空累积缓冲（不重连）。"""
        try:
            with self._cond:
                self._reset_buffers_locked()
        except Exception:
            pass

    def stop(self) -> None:
        """发空文本帧优雅结束 → 关闭连接 → 停接收线程。"""
        try:
            # 结束流要发「空文本帧」""（不是空二进制帧）
            try:
                self._send("")
            except Exception:
                pass
            with self._lock:
                self._running = False
                ws = self._ws
                self._ws = None
                self._cond.notify_all()
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
            th = self._recv_thread
            if th is not None and th is not threading.current_thread():
                try:
                    th.join(timeout=2)
                except Exception:
                    pass
            self._recv_thread = None
        except Exception as e:
            self._log(f"⚠ Soniox stop 异常: {e}")

    # ---------------- 属性 ----------------
    @property
    def is_alive(self) -> bool:
        try:
            with self._lock:
                return bool(self._running and self._ws is not None and not self._finished)
        except Exception:
            return False

    @property
    def last_language(self) -> str:
        """最近一段检测到的语言（ISO 码）。"""
        try:
            with self._lock:
                return self._last_language
        except Exception:
            return ""

    @property
    def error(self) -> str:
        """最近一次错误描述（无错为空串）。"""
        try:
            with self._lock:
                return self._error
        except Exception:
            return ""
