# -*- coding: utf-8 -*-
"""speech_pipeline.py — 单条「音频→VAD→识别→翻译→回调」流水线（可多实例并行）。

设计目标（v1.15 双模式）：
  两条完全独立的流水线（麦克风 / 扬声器）各自：
    · 独立的音频采集与 VAD（互不打断）
    · 独立的识别线程与队列（互不阻塞）
    · Soniox 时各自一个 WebSocket 会话（Soniox 一个会话只能一路音频+一个固定目标）

本模块**不依赖 Tkinter、不直接操作 UI**：
  · 所有参数通过 configure(cfg) 传入；
  · 结果通过 on_final 回调交回调用方（在识别线程里调用，调用方必须快速返回）。

为避免与 xunfei_translator 循环导入，以下由调用方通过 cfg 注入：
  · vad_factory —— 可调用对象，返回一个具备 feed/has_trigger/pop_trigger/state 的 VAD 检测器
  · asr —— 讯飞识别客户端（具备 recognize(pcm, engine=, language=)）
  · lang_cfg —— 讯飞识别语言参数（{"ent": ...} 或 {"language": ...}）
  · translator —— Translator 实例（LLM 翻译）
"""
import queue
import threading
import time

import numpy as np

try:  # sounddevice：麦克风（RawInputStream）
    import sounddevice as sd
except Exception:  # noqa: BLE001
    sd = None

try:  # soundcard：扬声器回环
    import soundcard as sc
except Exception:  # noqa: BLE001
    sc = None

from soniox_asr import SonioxRealtimeASR
import translator as translator_mod

SAMPLE_RATE = 16000
BLOCK_MS = 0.02                 # 20ms/块 @16k = 320 采样
PAD_FRONT_MS = 200              # 识别前补的静音（毫秒），防首字被切
SEG_QUEUE_MAX = 8               # 待识别语音段队列上限（超出丢最旧）
BOUNDARY_QUEUE_MAX = 8

# v1.51：流式上屏（Soniox 临时结果）相关参数
LIVE_GAP_DEFAULT = 0.4          # 实时刷新间隔（秒）：0.4s ≈ 说到哪、字出到哪
LIVE_TRANS_MIN_GAP = 0.6        # 两次**翻译**的最小间隔（秒）：临时尾巴刷新不翻译，只有新定稿才翻译
LIVE_EMIT_SLOW_SEC = 0.20       # 单次上屏耗时超过这个值 → 认为下游在阻塞（ChatBox 有 1.5s 节流）
LIVE_EMIT_SLOW_GAP = 1.6        # 阻塞时把实时刷新自动降频到这个间隔，避免识别线程被拖住

# v1.54：自动重连（看门狗）
WD_TICK_SEC = 0.5               # 看门狗循环步长（秒）
SO_CHECK_SEC = 1.0              # 每 1 秒检查一次 Soniox 长连接
DEV_CHECK_SEC = 2.0             # 每 2 秒检查一次采集（麦克风流 / 扬声器回环线程）
SO_RETRY_MAX = 8                # Soniox 连续重连最多 8 次
SO_RETRY_BACKOFF = (0.5, 1.0, 2.0, 4.0, 8.0)   # 指数退避（第 6~8 次沿用 8s）
MIC_RETRY_MAX = 5               # 采集流连续重开最多 5 次
SPK_RETRY_MAX = 5               # 扬声器回环线程连续重启最多 5 次
REOPEN_BACKOFF_SEC = 1.0        # 采集/回环重开的退避（秒）
RECOVER_LOG_MIN_GAP = 60.0      # 同一类恢复日志 60 秒内最多一条（防刷屏）
# v1.55：麦克风「回调判活」窗口 —— 超过这么多秒没有任何音频回调 = 流已死。
# 比 sounddevice 的 stream.is_active() 可靠（WASAPI 上它可能恒 True 或直接抛异常）。
# v1.59：30 秒（原 8 秒）。8 秒太激进 —— 蓝牙/串流设备省电、WASAPI 共享缓冲、
# 某些虚拟声卡本来就会十几秒不出数据，被当成"死流"反复关开 → 用户感知「一下能用一下不能用」。
MIC_CB_STALE_SEC = 30.0
MIC_REOPEN_COOLDOWN = 60.0      # 两次「关流重开」之间至少间隔（秒），防抖
MIC_NO_DATA_MAX = 3             # 「设备在但一直没数据」最多折腾几次就停手
# v1.55：设备丢失后**永不放弃** —— 连续重试达到上限后改用低频长间隔继续等
DEV_WAIT_RETRY_SEC = 10.0       # 达到上限后的重试间隔（秒）
DEV_WAIT_LOG_GAP = 300.0        # 「正在等待设备回来」日志的提醒间隔（5 分钟）
# v1.58：Soniox 重连同样永不放弃 —— 快速退避用完后改为固定 10 秒间隔无限重试
SO_WAIT_RETRY_SEC = 10.0


def _friendly_net_error(text) -> str:
    """把网络类异常文本翻成「人话」（只用于展示，不改异常类型/内容）。

    Args:
        text: 原始异常文本（`str(exc)`）。

    Returns:
        人话描述；无法识别时返回空串（调用方保持原样输出）。
    """
    s = str(text or "")
    low = s.lower()
    if ("getaddrinfo" in low or "11001" in s or "10051" in s
            or "name or service not known" in low
            or "nodename nor servname" in low):
        return "域名解析失败（网络或代理/加速器不可用）"
    if "timed out" in low or "timeout" in low:
        return "连接超时（网络不通或代理异常）"
    return ""


def _split_by_chars(text: str, limit: int) -> list:
    """把一段长文本切成每份 ≤ limit 字的若干份（v1.32）。

    切点优先选句末标点（。！？；.!?;）或换行，其次逗号，实在没有才硬切。
    **绝不加省略号、绝不丢字** —— 用户明确要求字幕上不要出现「…」。

    Args:
        text: 原文（可能很长）。
        limit: 每份上限字数；<=0 表示不切（返回整段一份）。

    Returns:
        切好的列表；输入为空时返回 []。
    """
    s = (text or "").strip()
    if not s:
        return []
    if limit <= 0 or len(s) <= limit:
        return [s]

    out = []
    rest = s
    while len(rest) > limit:
        head = rest[:limit]
        # 从后往前找最靠后的句末标点；找不到再退到逗号——切点越靠后，碎块越少
        cut = -1
        for i in range(len(head) - 1, max(limit // 2, 0) - 1, -1):
            if head[i] in "。！？；!?;\n":
                cut = i + 1
                break
        if cut < 0:
            for i in range(len(head) - 1, max(limit // 2, 0) - 1, -1):
                if head[i] in "，、, ":
                    cut = i + 1
                    break
        if cut <= 0:
            cut = limit                      # 实在没有标点 → 硬切（也不丢字）
        out.append(rest[:cut].strip())
        rest = rest[cut:].lstrip()
    if rest.strip():
        out.append(rest.strip())
    return [x for x in out if x]


class SpeechPipeline:
    """一条完整的语音→文字→翻译流水线（可多实例并行）。"""

    def __init__(self, name, direction, on_final, logger=None):
        """初始化（不启动）。

        Args:
            name: 显示名（"麦克风" / "扬声器"）。
            direction: "mic" / "spk"。
            on_final: 回调
                (direction:str, original:str, translated:str, detected_lang:str, engine:str) -> None
                在识别线程里调用，必须快速返回（调用方用 root.after 切回 UI 线程）。
            logger: callable(str) 或 None。
        """
        self.name = name
        self.direction = direction
        self._on_final = on_final
        self._log_fn = logger

        self._cfg = {}
        self._running = False
        self._busy = False
        # v1.32：Soniox「字数满即上屏」的闩锁（见 feed_audio）
        self._char_flush_locked = False
        # v1.33：实时字幕状态（是否已开了一条实时字幕 / 上次推的原文 / 上次时间）
        self._live_open = False
        self._live_last_text = ""
        self._live_last_ts = 0.0
        # v1.51：流式上屏 —— 记录「已定稿部分」快照与最近一次译文缓存
        #   · _live_final_snapshot：上一次看到时**已定稿**的原文；
        #     只有它变化（新 token 定稿）才值得付费翻译一次。
        #   · _live_last_trans：最近一次译文，临时尾巴刷新时先复用它，
        #     避免译文在两次翻译之间「闪空」。
        self._live_final_snapshot = ""
        self._live_last_trans = ""
        self._live_trans_ts = 0.0
        # v1.51 自适应保护：单次实时上屏耗时过长（下游 ChatBox 有 1.5s 节流会阻塞
        # 识别线程）时，自动把实时刷新降频，避免句子识别被拖住。
        self._live_emit_ts = 0.0
        self._live_slow_gap = 0.0
        self._live_slow_warned = False
        self._live_queue = queue.Queue(maxsize=4)
        # v1.36：闭麦暂停（VRChat MuteSelf）—— 暂停时音频直接丢弃，不识别不翻译
        self._paused = False
        self._stop_event = threading.Event()

        self._audio_queue = queue.Queue()
        self._segment_queue = queue.Queue(maxsize=SEG_QUEUE_MAX)
        self._soniox_boundary_queue = queue.Queue(maxsize=BOUNDARY_QUEUE_MAX)

        self._vad_thread = None
        self._recog_thread = None
        self._spk_thread = None
        self._stream = None

        # v1.54：自动重连（看门狗）
        self._wd_thread = None
        self._wd_stop = threading.Event()
        self._so_retry = 0              # Soniox 连续重连失败次数
        self._so_next_ts = 0.0
        self._net_waiting = False       # v1.58：是否已进入「低频无限重试」阶段
        self._mic_retry = 0             # 采集流连续重开失败次数（设备不在时的等待计数）
        self._mic_next_ts = 0.0
        # v1.59：区分「设备不在」与「设备在但没数据」，避免看门狗抖动
        self._mic_last_reopen_ts = 0.0  # 上次「关流重开」的时刻（冷却用）
        self._mic_no_data_reopens = 0   # 因「设备在但无数据」重开的累计次数
        self._mic_no_data_given_up = False   # 折腾够次数后停手（等用户手动处理）
        self._spk_retry = 0             # 扬声器回环线程连续重启次数
        self._spk_next_ts = 0.0
        # v1.55：最近一次音频回调的时间（time.monotonic）。0 = 还没收到过回调。
        self._last_cb_ts = 0.0
        # v1.56：未显式指定设备时，**绑定的真实设备名**。
        # 用户从没选过设备 → 走「系统默认」，但 Windows 的默认设备会在摘戴头显时
        # 被切走；如果每次重开都重新问「当前默认是谁」，就会录到笔记本麦。
        # 所以第一次打开时把默认设备的**真实名字**记下来，之后一律按名字找。
        self._bound_mic_name = ""
        self._bound_spk_name = ""
        self._log_last_ts = {}          # 日志限流：{类别: 上次打印时间}

        self._soniox = None
        self._active_engine = "xunfei"
        self._active_soniox_translate = False
        self._last_detected_lang = ""       # ISO 码（供「跟随对方语言」用）
        self._no_target_warned = False      # 「目标==源」只提示一次
        # v1.41：最近一次翻译失败的**具体原因**（供 UI 常驻提示/弹窗使用）。
        # 成功翻译时清空；空串表示「没有已知失败」。
        self.last_trans_error = ""
        # v1.85：最近一次是否是「**合理地不翻译**」（多语种房间模式下，
        # 这句的源语言 == 「我的语言」，本来就不需要译文）。
        # 上层据此区分「没翻（正常）」与「想翻没翻出来（失败）」——
        # 以前两者都表现为译文为空，被一律判成失败，用户看到「翻译失败：未知原因」。
        self.last_trans_skipped = False
        # v1.91：最近一次「**合理地**没发起翻译」的可读原因（""=本次真的去翻了）。
        # 与 last_trans_error 严格分工：
        #   · last_skip_reason  —— 正常跳过（开关关、没翻译器、同语言…），**不是**失败；
        #   · last_trans_error  —— 真失败（抛异常 / 模型没产出译文）。
        # 之所以单独加一个字段：用户只看到一堆「原文: N 字」却一条译文都没有，
        # 完全无法判断「是没翻」还是「翻了但失败」，诊断报告也看不出原因。
        self.last_skip_reason = ""
        # 「同一个跳过原因只打一次日志」的去重集合（避免每句都刷屏）
        self._skip_note_seen = set()
        # 「开始翻译：src → targets」只打一次，用来证明翻译到底有没有被发起
        self._trans_start_logged = False

    # ------------------------------------------------------------------ 基础
    def _log(self, msg):
        try:
            if self._log_fn:
                self._log_fn(msg)
        except Exception:
            pass

    def configure(self, cfg):
        """更新参数（不重启）。字段见模块 docstring / 任务规格。

        v1.56：若用户**换了设备**（device_name 变化）→ 清空绑定的真实设备名，
        下一次打开时重新解析并绑定；否则会一直用着旧设备的名字。
        """
        if isinstance(cfg, dict):
            old_dev = (self._cfg.get("device_name") or "").strip()
            new_cfg = dict(cfg)
            new_dev = (new_cfg.get("device_name") or "").strip()
            self._cfg = new_cfg
            if new_dev != old_dev:
                self._bound_mic_name = ""
                self._bound_spk_name = ""
                # v1.59：换设备 → 解除「设备在但无数据」的停手状态
                self._mic_no_data_reopens = 0
                self._mic_no_data_given_up = False
                self._mic_last_reopen_ts = 0.0

    def _cfg_get(self, key, default=None):
        return self._cfg.get(key, default)

    @property
    def is_running(self):
        return bool(self._running)

    @property
    def device_waiting(self) -> bool:
        """v1.55：是否正处于「音频设备暂不可用、正在等它回来」的状态。

        给主程序显示用（例如状态栏写「等待音频设备…」）。
        判定：麦克风流或扬声器回环的重试次数已经用完快速重试额度（进入低频长等）。
        """
        try:
            if self._mic_retry >= MIC_RETRY_MAX:
                return True
            if self._spk_retry >= SPK_RETRY_MAX:
                return True
            return False
        except Exception:
            return False

    @property
    def net_waiting(self) -> bool:
        """v1.58：是否正在「网络不可用、低频无限重连」阶段（供 UI 显示）。"""
        try:
            return bool(self._net_waiting)
        except Exception:
            return False

    @property
    def last_detected_lang(self):
        """最近一次识别到的语言（ISO 码），供「跟随对方语言」用。"""
        return self._last_detected_lang or ""

    # ------------------------------------------------------------- 生命周期
    def start(self):
        """打开音频源 + 启动线程。返回 (成功, 错误描述)，不抛异常。"""
        if self._running:
            return True, ""
        try:
            engine = "soniox" if self._cfg_get("engine") == "soniox" else "xunfei"
            self._active_engine = engine
            self._active_soniox_translate = False
            self._soniox = None

            if engine == "soniox":
                ok, err = self._start_soniox()
                if not ok:
                    # 回退讯飞（不抛异常）
                    self._log(f"⚠ [{self.name}] Soniox 启动失败，回退讯飞：{err}\n")
                    self._active_engine = "xunfei"

            ok, err = self._open_device()
            if not ok:
                if self._soniox is not None:
                    try:
                        self._soniox.stop()
                    except Exception:
                        pass
                    self._soniox = None
                return False, err

            self._start_threads()
            return True, ""
        except Exception as e:  # noqa: BLE001
            return False, f"{type(e).__name__}: {e}"

    def _start_threads(self):
        self._drain(self._audio_queue)
        self._drain(self._segment_queue)
        self._drain(self._soniox_boundary_queue)
        self._running = True
        self._stop_event.clear()
        # v1.54：手动（重新）启动时把重连计数清零，用户重启后能自动恢复
        self._so_retry = 0
        self._so_next_ts = 0.0
        self._mic_retry = 0
        self._mic_next_ts = 0.0
        # v1.59：手动（重新）开始监听 → 解除「无数据停手」状态
        self._mic_no_data_reopens = 0
        self._mic_no_data_given_up = False
        self._mic_last_reopen_ts = 0.0
        self._spk_retry = 0
        self._spk_next_ts = 0.0
        self._vad_thread = threading.Thread(target=self._vad_loop, daemon=True,
                                            name=f"{self.direction}-vad")
        self._recog_thread = threading.Thread(target=self._recognize_worker, daemon=True,
                                              name=f"{self.direction}-recog")
        self._vad_thread.start()
        self._recog_thread.start()
        self._start_watchdog()

    def stop(self):
        """停止并回收线程/流/Soniox。幂等、不抛异常。"""
        try:
            self._running = False
            self._stop_event.set()
            # v1.54：先停看门狗，避免它在清理期间又去重开设备
            self._wd_stop.set()
            th = self._wd_thread
            if th is not None and th is not threading.current_thread():
                try:
                    th.join(timeout=2)
                except Exception:
                    pass
            self._wd_thread = None
            if self._stream is not None:
                try:
                    self._stream.stop()
                    self._stream.close()
                except Exception:
                    pass
                self._stream = None
            if self._spk_thread is not None:
                try:
                    self._spk_thread.join(timeout=2)
                except Exception:
                    pass
                self._spk_thread = None
            for th in (self._vad_thread, self._recog_thread):
                if th is not None:
                    try:
                        th.join(timeout=2)
                    except Exception:
                        pass
            self._vad_thread = None
            self._recog_thread = None
            if self._soniox is not None:
                try:
                    self._soniox.stop()
                except Exception:
                    pass
                self._soniox = None
            self._active_soniox_translate = False
        except Exception as e:  # noqa: BLE001
            self._log(f"⚠ [{self.name}] stop 异常：{e}\n")

    @staticmethod
    def _drain(q):
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                return

    # ------------------------------------------------------ 自动重连（v1.54）
    def _start_watchdog(self):
        """启动看门狗线程（daemon）。已在跑就直接返回。"""
        try:
            th = self._wd_thread
            if th is not None and th.is_alive():
                return
            self._wd_stop.clear()
            self._wd_thread = threading.Thread(target=self._watchdog_loop, daemon=True,
                                               name=f"{self.direction}-wd")
            self._wd_thread.start()
        except Exception as e:  # noqa: BLE001
            self._log(f"⚠ [{self.name}] 看门狗启动失败：{e}\n")

    def _watchdog_loop(self):
        """每 1s 检查 Soniox 长连接、每 2s 检查采集流 / 回环线程。

        只做「发现断了 → 重连」，任何异常都吞掉并记日志，绝不影响采集与识别线程。
        """
        last_so = 0.0
        last_dev = 0.0
        while not self._wd_stop.is_set():
            try:
                now = time.time()
                if self._running:
                    if now - last_so >= SO_CHECK_SEC:
                        last_so = now
                        self._wd_check_soniox(now)
                    if now - last_dev >= DEV_CHECK_SEC:
                        last_dev = now
                        self._wd_check_device(now)
            except Exception as e:  # noqa: BLE001
                try:
                    self._log(f"⚠ [{self.name}] 看门狗异常：{e}\n")
                except Exception:
                    pass
            self._wd_stop.wait(WD_TICK_SEC)

    def _log_rate(self, key, msg, force=False, gap=None):
        """日志限流：同一类别 60 秒内最多一条（force=True 时只保证 2 秒防抖）。

        Args:
            gap: 自定义最小间隔（秒）；None 时用默认 60s / force 时 2s。
        """
        try:
            now = time.time()
            last = self._log_last_ts.get(key, 0.0)
            if gap is None:
                gap = 2.0 if force else RECOVER_LOG_MIN_GAP
            if (now - last) < gap:
                return
            self._log_last_ts[key] = now
            self._log(msg)
        except Exception:
            pass

    @staticmethod
    def _so_is_alive(so):
        """判断 Soniox 连接是否活着（兼容 is_alive 是属性或方法两种写法）。

        判不出来时返回 True —— 宁可漏一次重连，也不要误判把正常连接砍掉。
        """
        try:
            v = getattr(so, "is_alive", None)
            if v is None:
                return True
            return bool(v() if callable(v) else v)
        except Exception:
            return True

    def _wd_check_soniox(self, now):
        """Soniox 长连接看门狗（v1.58：**永不放弃**）。

        前 ``SO_RETRY_MAX``(8) 次用快速退避 0.5/1/2/4/8 秒（合计约 40 秒）；
        第 9 次起改为**固定 10 秒间隔无限重试**，直到 ``stop()``。

        为什么改：用户开加速器/DNS 抖动时，恢复常常要 1 分钟以上，
        旧的「8 次后永久放弃」表现就是「识别再也回不来，必须手动重启监听」。
        """
        if self._active_engine != "soniox" or not self._running:
            return
        so = self._soniox
        if so is not None and self._so_is_alive(so):
            if self._so_retry:
                self._so_retry = 0          # 连接已好 → 计数归零
                self._so_next_ts = 0.0
                self._net_waiting = False
            return
        if now < self._so_next_ts:
            return                          # 还在退避期内
        fast = self._so_retry < SO_RETRY_MAX
        self._so_retry += 1
        delay = (SO_RETRY_BACKOFF[min(self._so_retry - 1, len(SO_RETRY_BACKOFF) - 1)]
                 if fast else SO_WAIT_RETRY_SEC)
        self._so_next_ts = now + delay
        if fast:
            self._log_rate("so-retry",
                           f"⚠ [{self.name}] 网络不可用，正在自动重连…"
                           f"（第 {self._so_retry} 次，{delay:.1f}s 后重试）\n")
        else:
            self._net_waiting = True
            self._log_rate("so-wait",
                           f"⏸ [{self.name}] 网络仍不可用，已改为每 "
                           f"{SO_WAIT_RETRY_SEC:.0f} 秒重试（无需手动重启）\n")
        ok, err = False, ""
        try:
            if self._soniox is not None:
                try:
                    self._soniox.stop()
                except Exception:
                    pass
                self._soniox = None
            ok, err = self._start_soniox()
        except Exception as e:  # noqa: BLE001
            ok, err = False, f"{type(e).__name__}: {e}"
        if ok:
            self._so_retry = 0
            self._so_next_ts = 0.0
            self._net_waiting = False
            # 断线期间的音频直接丢弃，重连后不补识别（避免憋一堆旧句子）
            try:
                self._drain(self._audio_queue)
            except Exception:
                pass
            self._log_rate("so-ok", f"🔁 [{self.name}] 识别已重连\n", gap=5.0)
        else:
            # 失败原因翻成人话，但**原始文本照样进日志**（便于排查）
            friendly = _friendly_net_error(err)
            if friendly:
                self._log_rate("so-why",
                               f"   ↳ {friendly}｜原始：{err}\n", gap=30.0)

    def _wd_check_device(self, now):
        """采集看门狗：麦克风流是否还活着 / 扬声器回环线程是否还活着。"""
        if not self._running:
            return
        try:
            kind = self._cfg_get("source_kind", "mic")
        except Exception:
            kind = "mic"
        if kind == "speaker" or self.direction == "spk":
            self._wd_check_spk(now)
        else:
            self._wd_check_mic(now)

    def _wd_check_mic(self, now):
        """麦克风流看门狗（v1.59：**不再抖动**）。

        判据（按顺序）：
          ① ``MIC_CB_STALE_SEC``(30s) 内有过音频回调 → 活着，失败计数清零；
          ② 从未回调过（刚启动）→ 不判死；
          ③ 30 秒无回调时，先**分清两种情况**：
             a. **设备不在了**（按名字解析不到索引）→ 走「10 秒一次无限等待」，
                **不受 60 秒冷却限制、不计入无数据次数**（等设备回来天经地义）；
             b. **设备还在、只是没数据**（蓝牙/串流省电、虚拟声卡、被独占静音…）
                → 受 ``MIC_REOPEN_COOLDOWN``(60s) 冷却限制；累计 ``MIC_NO_DATA_MAX``(3)
                次仍无数据就**停手并提示用户换麦**，不再反复关开。

        ⚠️ v1.55 曾把「8 秒无回调」一律当死流重开，导致部分设备「一下能用一下不能用」；
        这里通过 a/b 分流 + 冷却 + 次数上限彻底避免。

        Args:
            now: 当前时间（time.time 基准，用于退避/冷却计时；与回调时间戳的 monotonic 基准分开）。
        """
        if not self._running:          # stop() 之后绝不重开
            return
        st = self._stream
        if st is None:
            return
        mono = time.monotonic()
        last_cb = self._last_cb_ts
        # ① 有回调 = 活着
        if last_cb and (mono - last_cb) < MIC_CB_STALE_SEC:
            if self._mic_retry:
                self._mic_retry = 0
            return
        # ② 还没收到过任何回调（刚启动）→ 给宽限期，不判死
        if not last_cb:
            return

        # ③ 已超过 30 秒没回调 → 先判断「设备还在不在」
        dev_name = (self._cfg_get("device_name") or "").strip() or self._bound_mic_name
        dev_present = True                  # 解析异常时保守当作「在」（有冷却兜底）
        if dev_name:
            try:
                dev_present = self._resolve_mic_index(dev_name) is not None
            except Exception:
                dev_present = True

        if not dev_present:
            # ---- a. 设备不在：10 秒一次无限等待（不计冷却、不计无数据次数）
            if now < self._mic_next_ts:
                return
            waiting = self._mic_retry >= MIC_RETRY_MAX
            self._mic_retry += 1
            self._mic_next_ts = now + (DEV_WAIT_RETRY_SEC if waiting
                                       else REOPEN_BACKOFF_SEC)
            ok, err = self._mic_close_and_reopen(st)
            self._mic_last_reopen_ts = now
            if ok:
                self._mic_retry = 0
                self._last_cb_ts = time.monotonic()   # 新流宽限期
                self._log_rate("mic-ok",
                               f"🔁 [{self.name}] 音频设备已回来，采集流已恢复\n",
                               gap=5.0)
                self._log_last_ts.pop("mic-wait", None)
            else:
                self._log_rate("mic-wait",
                               f"⏸ [{self.name}] 音频设备暂不可用，正在等待设备回来…"
                               f"（{err}）\n", gap=DEV_WAIT_LOG_GAP)
            return

        # ---- a2. 之前在「等设备回来」，现在设备在了 → 按「设备已回来」处理
        #      （不受 60 秒冷却限制：这里等的是设备本身，不是"没数据"的抖动）
        if self._mic_retry >= MIC_RETRY_MAX:
            if now < self._mic_next_ts:
                return
            self._mic_retry += 1
            self._mic_next_ts = now + DEV_WAIT_RETRY_SEC
            ok, err = self._mic_close_and_reopen(st)
            self._mic_last_reopen_ts = now
            if ok:
                self._mic_retry = 0
                self._last_cb_ts = time.monotonic()   # 新流宽限期
                self._log_rate("mic-ok",
                               f"🔁 [{self.name}] 音频设备已回来，采集流已恢复\n",
                               gap=5.0)
                self._log_last_ts.pop("mic-wait", None)
            else:
                self._log_rate("mic-wait",
                               f"⏸ [{self.name}] 音频设备暂不可用，正在等待设备回来…"
                               f"（{err}）\n", gap=DEV_WAIT_LOG_GAP)
            return

        # ---- b. 设备在，但一直没有数据
        if self._mic_no_data_given_up:
            return                              # 已经停手，等用户手动处理
        if (now - self._mic_last_reopen_ts) < MIC_REOPEN_COOLDOWN:
            return                              # 冷却期内：只等待，不折腾
        if self._mic_no_data_reopens >= MIC_NO_DATA_MAX:
            self._mic_no_data_given_up = True
            self._log_rate("mic-nodata",
                           f"❌ [{self.name}] 该设备已连接但一直没有音频数据"
                           f"（可能是虚拟声卡/被独占/静音），请换一个麦克风\n",
                           gap=60.0)
            return
        self._mic_no_data_reopens += 1
        self._mic_last_reopen_ts = now
        ok, err = self._mic_close_and_reopen(st)
        if ok:
            self._last_cb_ts = time.monotonic()     # 给新流 30 秒宽限
            self._log_rate("mic-reopen",
                           f"🔁 [{self.name}] 采集流已重开"
                           f"（第 {self._mic_no_data_reopens}/{MIC_NO_DATA_MAX} 次）\n",
                           gap=60.0)
        else:
            self._log_rate("mic-reopen-fail",
                           f"⚠ [{self.name}] 采集流重开失败：{err}\n", gap=60.0)

    def _mic_close_and_reopen(self, st):
        """关掉当前流并尝试重开（不抛异常）。返回 (ok, err)。"""
        try:
            try:
                st.stop()
                st.close()
            except Exception:
                pass
            self._stream = None
            # 重开前清时间戳，避免重开后立刻又被判死
            self._last_cb_ts = 0.0
            return self._open_mic()
        except Exception as e:  # noqa: BLE001
            return False, f"{type(e).__name__}: {e}"

    def _wd_check_spk(self, now):
        """扬声器回环看门狗：回环线程死了就重启（最多 5 次）。"""
        th = self._spk_thread
        if th is None or th.is_alive():
            return
        # v1.55：同样**永不放弃** —— 达到上限后每 10 秒继续等
        if now < self._spk_next_ts:
            return
        waiting = self._spk_retry >= SPK_RETRY_MAX
        self._spk_retry += 1
        self._spk_next_ts = now + (DEV_WAIT_RETRY_SEC if waiting else REOPEN_BACKOFF_SEC)
        ok, err = False, ""
        try:
            self._spk_thread = None
            ok, err = self._open_speaker()
        except Exception as e:  # noqa: BLE001
            ok, err = False, f"{type(e).__name__}: {e}"
        if ok:
            self._spk_retry = 0
            self._log_rate("spk-ok", f"🔁 [{self.name}] 扬声器回环已恢复\n", gap=5.0)
            self._log_last_ts.pop("spk-wait", None)
        else:
            self._log_rate("spk-wait",
                           f"⏸ [{self.name}] 扬声器回环暂不可用，正在等待设备回来…"
                           f"（{err}）\n", gap=DEV_WAIT_LOG_GAP)

    # ------------------------------------------------------------ 音频采集
    def _open_device(self):
        """按 source_kind 打开麦克风或扬声器回环。返回 (成功, 错误)。"""
        kind = self._cfg_get("source_kind", "mic")
        if kind == "speaker":
            return self._open_speaker()
        return self._open_mic()

    @staticmethod
    def _default_input_name():
        """解析「当前系统默认输入设备」的真实名字（失败返回 ""）。

        v1.56：只在**首次绑定**时调用一次。之后一律按名字找设备，不再跟随默认设备
        漂移（摘戴头显时 Windows 会把默认录音设备切走）。

        Returns:
            str：设备名；解析不出来时返回空串（调用方据此返回失败，交给看门狗重试）。
        """
        if sd is None:
            return ""
        try:
            idx = sd.default.device[0]
        except Exception:
            idx = None                      # 某些后端 default.device 是 None 或会抛
        try:
            if idx is None or int(idx) < 0:
                d = sd.query_devices(kind="input")
                return str((d or {}).get("name", "") or "").strip()
            d = sd.query_devices(int(idx))
            return str((d or {}).get("name", "") or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _default_speaker_name():
        """解析「当前系统默认输出设备」的真实名字（失败返回 ""）。"""
        if sc is None:
            return ""
        try:
            sp = sc.default_speaker()
            return str(getattr(sp, "name", "") or "").strip()
        except Exception:
            return ""

    def _open_mic(self):
        """打开麦克风流（v1.56：未指定设备时**绑定真实设备名**，绝不跟着默认设备漂移）。

        三种情况：
          1. 配置里显式选了设备（`device_name` 非空）→ 用它，并同步绑定名；
          2. 没选过、但有绑定名 → 用绑定名（即使系统默认已经变了）；
          3. 首次运行（两者都没有）→ 解析当前系统默认输入设备的**真实名字**并绑定，
             之后按名字找索引，**不再用 device=None**。

        名字找不到时直接返回失败（不换设备），交给看门狗 10 秒一次等它回来。

        Returns:
            (ok, err)
        """
        if sd is None:
            return False, "缺少 sounddevice 依赖"
        cfg_name = (self._cfg_get("device_name") or "").strip()
        name = cfg_name or self._bound_mic_name
        if not name:
            # 首次绑定：把「当前默认设备」固化成一个具体名字
            name = self._default_input_name()
            if not name:
                self._stream = None
                return False, "无法解析系统默认麦克风（稍后重试）"
            self._bound_mic_name = name
            self._log_rate("mic-bind",
                           f"🎙 [{self.name}] 未指定设备，已绑定当前默认设备：{name}\n")
        elif cfg_name and cfg_name != self._bound_mic_name:
            # 用户显式选了设备 → 以配置为准，并同步绑定名
            self._bound_mic_name = cfg_name
        idx = self._resolve_mic_index(name)
        if idx is None:
            # 设备还没回来（拔头显/被独占/被禁用）→ 不换设备，等看门狗重试
            self._stream = None
            return False, f"设备未找到：{name}"
        try:
            self._stream = sd.RawInputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                blocksize=int(SAMPLE_RATE * BLOCK_MS),
                callback=self._sd_callback, device=idx, latency="low")
            self._stream.start()
            # v1.55：成功打开就给一个 8 秒宽限期（从此刻起算）。
            # 这样「打开了但设备一声不响」也能在 8 秒后被看门狗发现并重开，
            # 而不是永远卡在「从未回调 → 不判死」。
            try:
                self._last_cb_ts = time.monotonic()
            except Exception:
                pass
            self._log(f"🎙 [{self.name}] 麦克风已打开：{name}\n")
            return True, ""
        except Exception as e:  # noqa: BLE001
            self._stream = None
            return False, f"麦克风打开失败：{type(e).__name__}: {e}"

    def _open_speaker(self):
        """打开扬声器回环（v1.56：未指定设备时绑定真实设备名，不再用「系统默认」漂移）。"""
        if sc is None:
            return False, "缺少 soundcard 依赖（扬声器回环不可用）"
        cfg_name = (self._cfg_get("device_name") or "").strip()
        name = cfg_name or self._bound_spk_name
        if not name:
            name = self._default_speaker_name()
            if not name:
                return False, "无法解析系统默认扬声器（稍后重试）"
            self._bound_spk_name = name
            self._log_rate("spk-bind",
                           f"🔊 [{self.name}] 未指定设备，已绑定当前默认扬声器：{name}\n")
        elif cfg_name and cfg_name != self._bound_spk_name:
            self._bound_spk_name = cfg_name
        try:
            mic = sc.get_microphone(id=str(name), include_loopback=True)
        except Exception as e:  # noqa: BLE001
            return False, f"无法打开扬声器「{name}」的回环：{e}"
        if mic is None:
            return False, f"未找到扬声器「{name}」的回环设备"
        # v1.55：只做可见性检查（不改变成功与否）—— 万一 soundcard 找不到 id
        # 却返回了别的设备，日志里能看出来，不至于「显示打开了、实际录的是别人」。
        try:
            got = str(getattr(mic, "name", "") or "").strip()
            if got and got != name and name not in got:
                self._log(f"⚠ [{self.name}] 回环设备名与选择不一致："
                          f"选了「{name}」，实际「{got}」\n")
        except Exception:
            pass
        self._spk_thread = threading.Thread(target=self._speaker_loop, args=(mic, name),
                                             daemon=True, name=f"{self.direction}-spk")
        self._spk_thread.start()
        self._log(f"🔊 [{self.name}] 扬声器已打开（回环监听）：{name}\n")
        return True, ""

    @staticmethod
    def _resolve_mic_index(name):
        if sd is None or not name:
            return None
        try:
            for i, d in enumerate(sd.query_devices()):
                if d.get("max_input_channels", 0) > 0 and d.get("name") == name:
                    return i
        except Exception:
            pass
        return None

    def _sd_callback(self, indata, frames, time_info, status):
        # v1.55：音频热路径 —— 只记一个时间戳（不加锁、不打日志、不做判断）。
        # 看门狗用「多久没回调」判断流是否还活着，比 is_active() 可靠。
        self._last_cb_ts = time.monotonic()
        # v1.59：收到数据就说明「有数据」了 → 清掉无数据计数/停手状态
        # （热路径，只有两次 int/bool 赋值，无锁无日志）
        self._mic_no_data_reopens = 0
        self._mic_no_data_given_up = False
        try:
            self.feed_audio(bytes(indata), frames)
        except Exception:
            pass

    @staticmethod
    def _float_to_int16_bytes(arr):
        a = np.clip(np.asarray(arr, dtype=np.float32), -1.0, 1.0)
        return (a * 32767.0).astype(np.int16).tobytes()

    def _speaker_loop(self, mic, name):
        nframes = int(SAMPLE_RATE * BLOCK_MS)
        try:
            with mic.recorder(samplerate=SAMPLE_RATE, channels=1) as rec:
                while not self._stop_event.is_set():
                    try:
                        data = rec.record(numframes=nframes)
                    except Exception as e:  # noqa: BLE001
                        if self._stop_event.is_set():
                            break
                        self._log(f"❌ [{self.name}] 扬声器读取失败：{e}\n")
                        break
                    arr = np.asarray(data, dtype=np.float32).reshape(-1)
                    if arr.size == 0:
                        continue
                    self.feed_audio(self._float_to_int16_bytes(arr), arr.size)
        except Exception as e:  # noqa: BLE001
            if not self._stop_event.is_set():
                self._log(f"❌ [{self.name}] 扬声器采集失败：{e}\n")

    def set_paused(self, paused):
        """暂停 / 恢复这条链路（v1.36：VRChat 闭麦时调用）。

        暂停期间音频**直接丢掉**，既不送识别也不翻译 —— 既不会白花钱，
        也不会出现「明明闭麦了却还在翻译」的怪现象。
        """
        paused = bool(paused)
        if paused == self._paused:
            return
        self._paused = paused
        if paused:
            # 丢掉已缓冲的音频与半截结果，恢复时不把闭麦前的话补翻出来
            try:
                self._drain(self._audio_queue)
            except Exception:
                pass
            try:
                if self._soniox is not None:
                    self._soniox.reset()
            except Exception:
                pass
            self._live_last_text = ""
            # v1.51：闭麦/重置后「已定稿快照」和译文缓存都要清，否则恢复后第一句
            # 会被误判成「没有新定稿」、只显示旧译文
            self._live_final_snapshot = ""
            self._live_last_trans = ""
            self._live_trans_ts = 0.0

    def is_paused(self):
        return bool(self._paused)

    def feed_audio(self, pcm: bytes, frames=None):
        """推送一块 PCM（任意线程；音频回调 / 测试 / 采集线程都走这里）。"""
        if not self._running or not pcm:
            return
        if self._paused:
            return                      # 闭麦中：直接丢弃
        # v1.54：Soniox 断线（看门狗正在重连）期间**直接丢弃音频**，
        # 不堆队列、不补识别 —— 否则重连成功后会突然吐出一堆旧句子。
        if self._active_engine == "soniox":
            _so = self._soniox
            if _so is None or not self._so_is_alive(_so):
                return
        try:
            self._audio_queue.put(pcm)
        except Exception:
            pass
        if self._active_engine == "soniox" and self._soniox is not None:
            try:
                self._soniox.feed(pcm)
                # v1.32：**文字攒满就立刻断句上屏，不等静音**。
                # Soniox 是流式的（token 一边到一边累积），所以能按字数精确触发；
                # 讯飞是非流式（整段音频发完才出文本），只能靠 vad_max_dur 控制节奏。
                limit = int(self._cfg_get("flush_chars", 0) or 0)
                # v1.33：实时更新模式 —— 每隔 gap 秒偷看一次识别进度，先显示出来
                # v1.51：默认 1.8s → 0.4s，配合「临时结果」实现「说到哪、字出到哪」
                if str(self._cfg_get("flush_mode", "")) == "实时更新":
                    gap = float(self._cfg_get("live_gap", LIVE_GAP_DEFAULT)
                                or LIVE_GAP_DEFAULT)
                    _now = time.time()
                    if _now - self._live_last_ts >= gap:
                        self._live_last_ts = _now
                        try:
                            self._live_queue.put_nowait(True)
                        except queue.Full:
                            pass
                # 闩锁：投一次就锁住，等识别线程真正处理完（finalize 会把缓冲清零）再放开。
                # 否则 feed_audio 每 20ms 调用一次，会把 boundary 队列打满 8 个。
                if (limit > 0 and not self._char_flush_locked
                        and self._soniox.pending_chars() >= limit):
                    self._char_flush_locked = True
                    try:
                        self._soniox_boundary_queue.put_nowait(True)
                        self._log(f"📤 [{self.name}] 字幕已攒满 {limit} 字 → 立即上屏（不等静音）\n")
                    except queue.Full:
                        pass
            except Exception:
                pass

    # ---------------------------------------------------------------- VAD
    def _vad_params(self):
        return (float(self._cfg_get("vad_threshold", 400.0) or 400.0),
                float(self._cfg_get("vad_timeout", 1.0) or 1.0),
                float(self._cfg_get("vad_min_dur", 0.3) or 0.3),
                float(self._cfg_get("vad_max_dur", 15.0) or 15.0))

    def _vad_loop(self):
        thr, timeout, min_dur, max_dur = self._vad_params()
        # 自适应噪声校准（1.0s 取中位 RMS）；无 vad_factory 时跳过 VAD（仍可 enqueue 测试）
        noise = []
        deadline = time.time() + 1.0
        while time.time() < deadline and not self._stop_event.is_set():
            try:
                c = self._audio_queue.get_nowait()
                noise.append(float(np.sqrt(np.mean(
                    np.frombuffer(c, np.int16).astype(np.float64) ** 2))))
            except queue.Empty:
                time.sleep(0.01)
        if noise:
            med = float(np.median(noise))
            auto = min(max(thr, med + 80.0), 700.0)
            if auto > thr:
                thr = auto

        factory = self._cfg_get("vad_factory")
        if factory is None:
            # 无 VAD 检测器：仅消费队列（识别只能靠外部 _enqueue_segment）
            while not self._stop_event.is_set():
                try:
                    self._audio_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
            return

        detector = factory(silence_threshold=thr, silence_timeout=timeout,
                           min_duration=min_dur, max_duration=max_dur)
        while not self._stop_event.is_set():
            try:
                chunk = self._audio_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                detector.feed(chunk)
            except Exception:
                continue
            while True:
                try:
                    triggered = detector.has_trigger()
                except Exception:
                    triggered = False
                if not triggered:
                    break
                pcm = detector.pop_trigger()
                if self._active_engine == "soniox":
                    try:
                        self._soniox_boundary_queue.put_nowait(True)
                    except queue.Full:
                        pass
                else:
                    pad = b"\x00" * (int(SAMPLE_RATE * PAD_FRONT_MS / 1000) * 2)
                    self._enqueue_segment(pad + pcm)

    def _enqueue_segment(self, pcm):
        try:
            self._segment_queue.put_nowait(pcm)
            return
        except queue.Full:
            pass
        try:
            self._segment_queue.get_nowait()
        except queue.Empty:
            pass
        try:
            self._segment_queue.put_nowait(pcm)
        except queue.Full:
            pass

    # ------------------------------------------------------------ 识别线程
    def _recognize_worker(self):
        while not self._stop_event.is_set():
            if self._active_engine == "soniox":
                try:
                    self._soniox_boundary_queue.get(timeout=0.2)
                except queue.Empty:
                    # v1.33：没等到断句，看看有没有「实时更新」要处理
                    if not self._live_queue.empty():
                        try:
                            self._live_queue.get_nowait()
                        except queue.Empty:
                            pass
                        self._process_live_update()
                    continue
                self._process_soniox_segment()
            else:
                try:
                    pcm = self._segment_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                self._process_segment(pcm)

    def _process_segment(self, pcm):
        self._busy = True
        try:
            self._process_segment_impl(pcm)
        finally:
            self._busy = False

    def _process_segment_impl(self, pcm):
        """讯飞路径：整段识别 → (可选)LLM 翻译 → on_final。"""
        asr = self._cfg_get("asr")
        if asr is None:
            return
        lang_cfg = self._cfg_get("lang_cfg") or {"ent": "sms16k"}
        try:
            text = asr.recognize(pcm, engine=lang_cfg.get("ent"),
                                 language=lang_cfg.get("language"))
        except Exception as e:  # noqa: BLE001
            # v1.58：网络类异常翻成人话，**原始错误照样打出来**（便于排查）
            _friendly = _friendly_net_error(e)
            if _friendly:
                self._log(f"❌ [{self.name}] 识别异常：{_friendly}｜原始：{e}\n")
            else:
                self._log(f"❌ [{self.name}] 识别异常：{e}\n")
            return
        text = (text or "").strip()
        if not text:
            return
        # v1.32：讯飞**不切段**（切段会破坏上下文、降低识别与翻译质量，用户明确反对）。
        # 一段就是一次上屏；字幕太长时由显示层按字数上限自动折成多条，不丢字。
        trans = self._maybe_llm_translate(text)
        self._emit(text, trans, "", "xunfei")

    def _process_soniox_segment(self):
        """Soniox 路径：finalize → (内置译文 / LLM 翻译) → on_final。"""
        self._busy = True
        try:
            so = self._soniox
            if so is None:
                return
            try:
                orig, trans = so.finalize()
            except Exception as e:  # noqa: BLE001
                self._log(f"❌ [{self.name}] Soniox 收尾异常：{e}\n")
                return
            orig = (orig or "").strip()
            if not orig:
                return
            iso = ""
            detected_disp = ""
            try:
                iso = (so.last_language or "").strip().lower()
                if iso:
                    self._last_detected_lang = iso
                    detected_disp = translator_mod.language_from_iso(iso)
            except Exception:
                pass
            trans = (trans or "").strip()
            if not (trans and self._active_soniox_translate):
                trans = self._maybe_llm_translate(orig, detected_disp)
            # 实时模式下，这条实时字幕要「封口」——用最终结果替换它，而不是再加一条
            self._emit(orig, trans, detected_disp, "soniox",
                       "seal" if self._live_open else None)
            self._live_open = False
            self._live_last_text = ""
            # v1.51：这一句已封口 → 快照/译文缓存清零，下一句重新开始
            self._live_final_snapshot = ""
            self._live_last_trans = ""
            self._live_trans_ts = 0.0
        finally:
            self._busy = False
            # 本轮已 finalize（缓冲清零）→ 解锁，允许下一轮重新按字数触发
            self._char_flush_locked = False

    # ------------------------------------------------------------ 实时字幕
    def _process_live_update(self):
        """实时模式：偷看当前累积的原文，**替换**同一条字幕（v1.33 / v1.51）。

        不调用 finalize，所以不会打断 Soniox 的断句；纯属「先给你看一眼」。

        v1.51 起区分两种变化，实现「说到哪、字出到哪」又不多花翻译钱：
          · **已定稿部分**变长（有 token 定稿）→ 重新翻译一次
            （两次翻译至少间隔 ``LIVE_TRANS_MIN_GAP`` 秒）；
          · 只有**临时尾巴**在变长 → **立即上屏、不翻译**，译文沿用上一次的
            （``self._live_last_trans``），所以画面不会闪空。
        """
        so = self._soniox
        if so is None or self._busy:
            return
        try:
            full_orig, builtin_trans = so.peek_text()
        except Exception:
            return
        full_orig = (full_orig or "").strip()
        if not full_orig or full_orig == self._live_last_text:
            return
        # ---- 拆出「已定稿」与「临时尾巴」----
        p_orig = ""
        try:
            p_orig = (so.peek_partial()[0] or "").strip()
        except Exception:
            p_orig = ""
        if p_orig and full_orig.endswith(p_orig):
            final_orig = full_orig[:-len(p_orig)]
        else:
            # 尾巴不是后缀（例如刚被修正过）→ 保守当成「整段都已定稿」，宁可多翻一次
            p_orig = ""
            final_orig = full_orig
        new_final = (final_orig != self._live_final_snapshot)

        # ---- v1.51 自适应降频：下游（ChatBox 1.5s 节流）若在阻塞，别把识别线程拖住 ----
        now = time.time()
        if self._live_slow_gap > 0 and (now - self._live_emit_ts) < self._live_slow_gap:
            return

        self._live_last_text = full_orig
        self._live_final_snapshot = final_orig
        self._busy = True
        t_emit = time.time()
        try:
            trans = ""
            need_trans = new_final and (
                t_emit - self._live_trans_ts >= LIVE_TRANS_MIN_GAP)
            if need_trans:
                if self._active_soniox_translate and (builtin_trans or "").strip():
                    trans = builtin_trans.strip()
                else:
                    iso = ""
                    try:
                        iso = (so.last_language or "").strip().lower()
                    except Exception:
                        pass
                    trans = self._maybe_llm_translate(
                        full_orig, translator_mod.language_from_iso(iso) if iso else "")
                self._live_trans_ts = t_emit
                if (trans or "").strip():
                    self._live_last_trans = trans.strip()
            else:
                # 只有临时尾巴在长（或翻译还在节流窗口内）→ 用上一次译文，不花钱
                trans = self._live_last_trans
            self._emit(full_orig, trans, "", "soniox", "update")
            self._live_open = True
            self._live_emit_ts = time.time()
            # 下游耗时过长（典型：ChatBox 的 1.5s 节流 sleep）→ 自动降频保护识别线程
            if (self._live_emit_ts - t_emit) > LIVE_EMIT_SLOW_SEC:
                self._live_slow_gap = LIVE_EMIT_SLOW_GAP
                if not self._live_slow_warned:
                    self._live_slow_warned = True
                    self._log(
                        f"ℹ [{self.name}] 实时上屏下游较慢（>"
                        f"{LIVE_EMIT_SLOW_SEC:.2f}s），已自动把实时刷新间隔放宽到 "
                        f"{LIVE_EMIT_SLOW_GAP:.1f}s，避免拖慢识别\n")
        except Exception as e:  # noqa: BLE001
            self._log(f"⚠ [{self.name}] 实时字幕更新失败：{e}\n")
        finally:
            self._busy = False

    def _note_trans_skip(self, reason):
        """记录（并首次打印）「这次为什么**没有**发起翻译」。

        v1.91：这条链路上的「译文为空」有两种完全不同的原因，以前无法区分：

        * **合理跳过** —— 翻译开关关着 / 没有翻译器实例 / 这句话的源语言就是
          目标语言（多语种房间里「对方说中文」很常见）。这不是故障；
        * **真失败** —— 调了接口但抛异常，或模型返回被清洗成空。

        本方法只负责前者：写 ``last_skip_reason`` 并**首次**打印一行说明，
        **绝不**写 ``last_trans_error``（那是给真失败用的，会点亮状态栏红字）。

        Args:
            reason: 可读原因（只能包含语言名/字数这类元信息，禁止放用户原文）。

        Returns:
            str: 规整后的原因文本。
        """
        reason = (reason or "").strip() or "未知原因"
        self.last_skip_reason = reason
        # 允许对象是绕过 __init__ 造的（测试里的桩）—— 惰性建集合
        seen = getattr(self, "_skip_note_seen", None)
        if seen is None:
            seen = set()
            self._skip_note_seen = seen
        if reason in seen:
            return reason
        seen.add(reason)
        self._log(f"ℹ [{self.name}] 未发起翻译：{reason}（同原因只提示一次）\n")
        return reason

    def _note_trans_start(self, src, targets):
        """首次真正发起翻译时打一行「开始翻译：src → 目标」，仅一次。

        目的：让日志能证明「翻译到底有没有被发起」。用户现场出现过连续几十条
        「原文: N 字」却一条译文都没有的情况，只看日志无法判断是没发起还是
        发起了但失败；这一行把两种情况彻底区分开。

        Args:
            src: 源语言显示名。
            targets: 目标语言显示名列表。
        """
        if getattr(self, "_trans_start_logged", False):
            return
        self._trans_start_logged = True
        _tgt = "/".join([str(t) for t in (targets or []) if str(t)]) or "（无）"
        self._log(f"ℹ [{self.name}] 开始翻译：{src or '?'} → {_tgt}\n")

    def _maybe_llm_translate(self, text, src_override=""):
        """LLM 翻译。支持三种目标来源（v1.24）：

        1. ``targets_resolver``：回调 ``(src_display) -> [目标语言, ...]``，
           用于「多语种房间」模式 —— 目标要按**这句话的源语言**动态算，
           所以必须把 src 传进去，不能像以前那样无参解析。
        2. ``tgt_lang`` / ``tgt_lang2``：固定目标模式（1~2 种）。
        3. ``tgt_lang_resolver``：旧的无参回调（「跟随对方」），保留兼容。

        多个目标**并行**翻译，结果按顺序换行拼接；下游 OSC / VR 无需知道细节。
        """
        # v1.85：默认「不是合理地跳过」。放在最前面，保证**所有**出口都先归位，
        # 不会残留上一句的 True（例如上一句房间模式跳过、这一句翻译被关掉）。
        # 只有下面 room 模式判定「源语言==我的语言」那一支会把它置 True。
        self.last_trans_skipped = False
        # v1.91：同理清掉上一句的「跳过原因」，避免诊断里显示陈年旧原因。
        self.last_skip_reason = ""
        if not self._cfg_get("use_llm_translate"):
            self._note_trans_skip("翻译开关关闭(use_llm_translate=False)")
            return ""
        tr = self._cfg_get("translator")
        if tr is None:
            # ⚠ 这里**故意不**置 last_trans_skipped：没有翻译器实例是**真问题**
            #（配置/生命周期出错），必须让上层按「翻译失败」暴露出来，
            # 否则用户看到的只是「静默没有译文」，比报错更难排查。
            self._note_trans_skip("没有翻译器实例(translator=None)")
            return ""
        src = (src_override or self._cfg_get("src_lang", "中文") or "").strip()

        # v1.91：`resolved_all` 记录「解析出来的全部目标（含与源相同的那些）」，
        # 只用于给用户一句看得懂的解释；真正用于翻译的是下面的 `uniq`。
        # 若只拿过滤后的列表拼原因，会出现「目标语言与源语言相同(中文==)」这种半截文案。
        resolved_all = []
        dyn = self._cfg_get("targets_resolver")
        if dyn:
            try:
                resolved_all = [str(x).strip() for x in (dyn(src) or []) if str(x).strip()]
            except Exception as e:  # noqa: BLE001
                self._log(f"⚠ [{self.name}] 目标语言解析失败，回退固定目标：{e}\n")
                resolved_all = []
        # ⚠ 房间模式解析器只调用一次：它有副作用（累积房间语言、刷新界面标签）
        targets = [t for t in resolved_all if t != src]

        if not targets:
            def _resolve(key, resolver_key, default=""):
                val = self._cfg_get(key, default)
                fn = self._cfg_get(resolver_key)
                if fn:
                    try:
                        r = fn()
                        if r:
                            val = r
                    except Exception:
                        pass
                return (val or "").strip()

            for key, rkey, dflt in (("tgt_lang", "tgt_lang_resolver", "英语"),
                                    ("tgt_lang2", "tgt_lang2_resolver", "")):
                t = _resolve(key, rkey, dflt)
                if t:
                    resolved_all.append(t)
                if t and t != src and t not in targets:
                    targets.append(t)

        # 统一去重 / 剔除与源语言相同的目标
        uniq = []
        for t in targets:
            if t and t != src and t not in uniq:
                uniq.append(t)
        if not uniq:
            # 目标与源相同 → 不翻译。以前是静默返回空串，用户只看到原文，
            # 完全不知道为什么没翻；现在明确说一次（只提示一次，避免刷屏）。
            # ⚠ 多语种房间模式（dyn 有值）下这是**正常情况**：
            #   对方本来就说中文（= 我的语言），当然不用翻。别用「去改目标」吓人。
            if dyn:
                # v1.91：把原因写进 last_skip_reason（上层据此显示「同语言，无需翻译」），
                # 并保证**不**写 last_trans_error —— 正常行为不点红字。
                self._note_trans_skip(f"这句话是{src}，与我的语言相同，无需翻译")
                # v1.85：这是**合理的跳过**，不是失败。置位让上层不要报「翻译失败」。
                self.last_trans_skipped = True
                return ""
            if not getattr(self, "_no_target_warned", False):
                self._no_target_warned = True
                self._log(f"⚠ [{self.name}] 目标语言与源语言相同（{src}），"
                          f"这条链路不会翻译，只显示原文。请到「③ 翻译」里把目标改成别的语言。\n")
            # v1.41：这是"配置成不翻译"，也要让 UI 能区分（但 room 模式下的
            # 「对方说中文→无需翻译」属正常行为，不在此设置，避免误报）。
            # v1.91：改用 last_skip_reason + last_trans_skipped —— 配置成「源==目标」
            # 属于「本来就翻不出来」的**合理跳过**，不该点亮红色「翻译失败」。
            # 上面那条 ⚠ 日志已经把「去改目标」这个可执行动作说清楚了。
            _tgt_desc = (resolved_all[0] if resolved_all else "")
            self._note_trans_skip(f"目标语言与源语言相同({src}=={_tgt_desc})")
            self.last_trans_skipped = True
            return ""

        def _one(lang):
            try:
                out = (tr.translate(text, source_lang=src, target_lang=lang) or "").strip()
                if out:
                    # v1.41：翻译成功 → 清空失败原因（UI 据此清除红色状态）
                    self.last_trans_error = ""
                    self.last_trans_skipped = False
                else:
                    # v1.85：**没抛异常，但译文是空的**。
                    # 以前这里无条件清空失败原因，上层 `_on_pipe_final` 只能兜底
                    # 显示「未知原因」（用户实测报的 bug）。现在写入具体原因，
                    # 并把模型原始返回的前 200 字写进日志 —— 这是「译文被清洗成空」
                    # 的唯一证据，以前完全丢失，导致无法远程定位。
                    _n = len(text or "")
                    _raw = ""
                    try:
                        _raw = str(getattr(tr, "last_raw", "") or "")[:200]
                    except Exception:
                        _raw = ""
                    self.last_trans_error = (
                        f"模型返回内容无效未产出译文（目标 {lang}，原文 {_n} 字）")
                    self.last_trans_skipped = False
                    self._log(f"⚠ [{self.name}] 翻译到「{lang}」未产出译文"
                              f"（目标 {lang}，原文 {_n} 字）；"
                              f"模型原始返回前 200 字：{_raw!r}\n")
                # v1.34：主服务失败、走了免 Key 免费接口 → 明确说一次，
                # 避免"能出字"掩盖了「Key 错了 / 欠费了」这个真问题。
                who = getattr(tr, "last_fallback", "")
                if who and not getattr(self, "_fb_logged", False):
                    self._fb_logged = True
                    self._log(f"⚠ [{self.name}] 主翻译服务不可用，已自动改用 {who} 免费接口兜底"
                              f"（质量较低）。请检查「API Key / 余额 / 网络」。\n")
                return out
            except Exception as e:  # noqa: BLE001
                # v1.41：记录**具体原因**（额度用尽 / Key 无效 / 余额不足 / 网络…），
                # 供 UI 常驻红色提示，而不是静默只发原文。
                self.last_trans_error = str(e).strip() or type(e).__name__
                self.last_trans_skipped = False
                self._log(f"⚠ [{self.name}] 翻译到「{lang}」失败：{e}\n")
                return ""

        # v1.91：真正发起翻译前打一行（仅首次），日志因此能证明翻译有没有被发起。
        self._note_trans_start(src, uniq)
        if len(uniq) == 1:
            return _one(uniq[0])

        # 多目标：并行（每个目标一次 API 调用，串行会让延迟翻倍）
        outs = []
        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=len(uniq)) as ex:
                outs = list(ex.map(_one, uniq))
        except Exception as e:  # noqa: BLE001
            self._log(f"⚠ [{self.name}] 多目标并行翻译异常，改为串行：{e}\n")
            outs = [_one(t) for t in uniq]
        return "\n".join([o for o in outs if o])

    def _emit(self, orig, trans, detected_lang, engine, live=None):
        """把一次结果交给上层（在识别线程里调用，调用方必须快速返回）。

        Args:
            live: v1.33 新增，控制字幕「追加还是替换」：
                · ``None``      —— 普通结果，追加一条新字幕（讯飞路径 / 满即上屏）
                · ``"update"``  —— 实时刷新的中间结果，第一次出现时开新条，
                                   之后**替换**同一条（不刷屏）
                · ``"seal"``    —— 实时模式的收尾结果，替换掉那条实时字幕并封口，
                                   之后的句子重新开新条
        """
        try:
            if self._on_final:
                self._on_final(self.direction, orig, trans, detected_lang, engine, live)
        except Exception as e:  # noqa: BLE001
            self._log(f"⚠ [{self.name}] on_final 回调异常：{e}\n")

    # ------------------------------------------------------------ Soniox
    def _start_soniox(self):
        key = (self._cfg_get("soniox_key") or "").strip()
        if not key:
            return False, "未填写 Soniox API Key"
        model = (self._cfg_get("soniox_model") or "stt-rt-v5").strip() or "stt-rt-v5"
        proxy = (self._cfg_get("soniox_proxy") or "").strip() or None
        target_code = self._cfg_get("target_lang_code")
        want_translate = bool(self._cfg_get("soniox_translate"))
        enable_tr = bool(want_translate and target_code)

        def _lg(m):
            self._log(m)

        self._soniox = SonioxRealtimeASR(
            api_key=key, model=model, target_lang_code=target_code,
            enable_translation=enable_tr, proxy=proxy, logger=_lg)
        ok, err = self._soniox.start()
        if not ok:
            self._soniox = None
            return False, err
        self._active_soniox_translate = enable_tr
        self._log(f"🎧 [{self.name}] Soniox 已连接（自动多语言）\n")
        return True, ""
