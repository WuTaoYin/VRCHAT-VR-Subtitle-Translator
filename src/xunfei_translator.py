#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VR 字幕翻译器 —— 独立桌面软件

功能：
  1) 语音转文字：VAD 全自动分段 → 讯飞云 IAT（复用逆向破解客户端）
  2) 可选 LLM 翻译：OpenAI 兼容接口，界面双语显示
  3) 可选 OSC 输出：VRChat 原生 ChatBox(9000) + AI_Talk(9101)
  4) 可选 VR 头显字幕：SteamVR Overlay 悬浮显示「原文 + 译文」（v1.3）

设计特点：
  - 与旧 VRChat 管线完全解耦，可单独分发（便携风格，配置存程序同目录 config.json）
  - 识别期间音频进独立缓冲队列，不丢句（研究报告 B3）
  - 识别放入独立线程并带网络 deadline，停止时线程可收敛（B2）
  - 全局异常钩子：打包后不静默崩溃（A7）
  - 配置带 version 字段 + 默认值深度合并（B8）

运行环境：Python 3.12；依赖 sounddevice / numpy / opuslib / websocket-client / requests
（VR 头显字幕依赖 openvr + Pillow；缺失时该功能自动禁用，不影响其余功能）
"""
import collections
import copy
import json
import os
import queue
import re
import sys
import faulthandler
import threading
import time
import tkinter as tk
import traceback
from tkinter import messagebox, ttk, colorchooser

import numpy as np
import sounddevice as sd

# ---- 可选依赖：soundcard（扬声器回环采集）----
# sounddevice 捆绑的 PortAudio 未编译 loopback 支持，无法直接"监听扬声器"；
# soundcard 是纯 Python 包（WASAPI 回环），支持 16000Hz 直采，故扬声器模式用它。
try:
    import soundcard as sc
    _SOUNDCARD_ERR = ""
except Exception as _e:  # pragma: no cover - 环境相关
    sc = None
    _SOUNDCARD_ERR = f"{type(_e).__name__}: {_e}"

# 本目录加入 sys.path，确保独立运行时能找到同目录模块
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from xunfei_asr_cloud import XunfeiCloudASR, AsrError
from translator import (Translator, LLMConfig, TranslationError,
                        PROVIDER_TEMPLATES, SOURCE_LANGUAGE_OPTIONS,
                        TARGET_LANGUAGE_OPTIONS, LANGUAGE_CODES)
import translator  # 需要 translator.AUTO_SOURCE_ZH_EN / translator.detect_zh_en
import osc_out
from osc_out import OSCRouter, SEND_MODES
import elevation
from soniox_asr import SonioxRealtimeASR, SonioxError
from speech_pipeline import SpeechPipeline, _split_by_chars
import osc_in
from vr_overlay import VROverlayManager
from vr_overlay import SHOW_MODES as VR_SHOW_MODES
# v1.33：字幕上屏方式（只对 Soniox 流式有效）
VR_FLUSH_MODES = ["满即上屏", "实时更新"]

# ============ 基础常量 ============
if hasattr(sys, "frozen"):
    _BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    _BASE_DIR = os.path.dirname(os.path.abspath(__file__))

SAMPLE_RATE = 16000
BLOCK_MS = 0.02
PAD_FRONT_MS = 200            # 识别前补的静音（毫秒），防首字被切
SEG_QUEUE_MAX = 8             # 待识别语音段队列上限（超出丢最旧）

# 识别语言（显示名 → 参数）：方言/民族语言用 ent 走 100ime，外语用 language 走 niche 端点
LANG_OPTIONS = [
    ("普通话", {"ent": "sms16k"}),
    ("英语", {"ent": "sms-en16k"}),
    ("粤语", {"ent": "cantonese-ed16k"}),
    ("东北话", {"ent": "dongbeiese16k"}),
    ("河南话", {"ent": "henanese16k"}),
    ("天津话", {"ent": "tianjinese16k"}),
    ("长沙话", {"ent": "changshanese16k"}),
    ("山东话", {"ent": "shandongnese16k"}),
    ("武汉话", {"ent": "wuhanese16k"}),
    ("合肥话", {"ent": "hefeinese16k"}),
    ("南昌话", {"ent": "nanchangnese16k"}),
    ("河北话", {"ent": "hebeinese16k"}),
    ("闽南话", {"ent": "minnanese16k"}),
    ("客家话", {"ent": "hakkanese16k"}),
    ("贵州话", {"ent": "guizhounese16k"}),
    ("甘肃话", {"ent": "gansunese16k"}),
    ("宁夏话", {"ent": "ningxianese16k"}),
    ("台湾话", {"ent": "taiwanese"}),
    ("云南话", {"ent": "yunnanese16k"}),
    ("太原话", {"ent": "taiyuanese16k"}),
    ("山西话", {"ent": "shanxinese16k"}),
    ("皖北话", {"ent": "wanbeinese"}),
    ("上海话", {"ent": "shanghainese16k"}),
    ("苏州话", {"ent": "suzhounese"}),
    ("南京话", {"ent": "nankinese16k"}),
    ("藏语", {"ent": "tibetan16k"}),
    ("维吾尔语", {"ent": "uyghur16k"}),
    ("彝语", {"ent": "yinese"}),
    ("壮语", {"ent": "zhuangnese"}),
    ("日语", {"language": "ja_jp"}),
    ("韩语", {"language": "ko_kr"}),
    ("俄语", {"language": "ru-ru"}),
    ("德语", {"language": "de_DE"}),
    ("法语", {"language": "fr_fr"}),
    ("西班牙语", {"language": "es_es"}),
    ("葡萄牙语", {"language": "pt_PT"}),
    ("意大利语", {"language": "it_IT"}),
    ("泰语", {"language": "th_TH"}),
    ("越南语", {"language": "vi_VN"}),
    ("印尼语", {"language": "id_ID"}),
    ("阿拉伯语", {"language": "ar_il"}),
    ("印地语", {"language": "hi_in"}),
    ("土耳其语", {"language": "tr_TR"}),
]
LANG_NAMES = [n for n, _ in LANG_OPTIONS]
LANG_MAP = dict(LANG_OPTIONS)


def asr_lang_to_trans_lang(name, default="中文"):
    """讯飞「识别语言」显示名 → 翻译用的「语言」显示名（v1.91）。

    为什么需要这层映射：识别层用的是讯飞的语言名（``普通话`` / ``粤语`` /
    ``日语`` …），翻译层用的是 ``translator.LANGUAGE_NAMES`` 里的语言名
    （``中文`` / ``粤语`` / ``日语`` …）。二者**不完全重合**，直接把
    ``普通话`` 当源语言塞进 prompt 会得到一个奇怪的英文短语。

    规则（按优先级）：
        1. 已经是翻译层语言名（``translator.LANGUAGE_NAMES`` 的键）→ 原样返回；
        2. 中文方言/民族语言（``translator.ZH_DIALECT_NAMES``，含「普通话」）→ ``中文``；
        3. 其它以「话」结尾的（新增方言没来得及进白名单）→ ``中文``；
        4. 其余原样返回（未知语言名交给 LLM 自己理解，至少不丢信息）。

    Args:
        name: 识别语言显示名（可能为空）。
        default: ``name`` 为空时的兜底语言名。

    Returns:
        str: 翻译层语言显示名。
    """
    n = (name or "").strip()
    if not n:
        return default
    try:
        if n in translator.LANGUAGE_NAMES:
            return n
        if n in getattr(translator, "ZH_DIALECT_NAMES", set()):
            return "中文"
    except Exception:  # noqa: BLE001
        pass
    if n.endswith("话"):
        return "中文"
    return n

# 识别引擎取值
ENGINE_XUNFEI = "xunfei"
ENGINE_SONIOX = "soniox"

# 麦克风链路目标语言的特殊选项：跟随对方（spk 链路）实时检测到的语言
FOLLOW_OTHER = "跟随对方（自动）"
# v1.23：第二种目标语言（可选）。"自定义"只放在第一目标里，避免两个自定义打架。
TGT2_NONE = "（不翻译第二种）"
# v1.24：两种多语言工作模式
MULTI_MODE_FIXED = "固定目标"
MULTI_MODE_ROOM = "多语种房间（自动累积）"
MULTI_MODES = [MULTI_MODE_FIXED, MULTI_MODE_ROOM]

# v1.28 白色简约主题（统一在这里改，不要各处硬编码颜色）
UI_BG = "#ffffff"
UI_BG2 = "#f6f8fa"
UI_FG = "#1f2328"
UI_MUT = "#6e7781"
UI_LINE = "#d0d7de"
UI_ACCENT = "#2f6feb"
UI_OK = "#1f9d55"       # 成功提示（v1.39 测试连接用）
UI_WARN = "#c2410c"      # 失败提示

# ---------------- 底层水印（v1.37，写死，不留设置项） ----------------
# Tk 的 Frame/Text 只能设纯色、不能贴图；只有 Canvas 能画图。
# 所以主窗口改用 Canvas 当底板（底层水印），原布局照旧用 pack 压在上面，
# 区块之间的留白处就会透出水印。这是 Tk 能做到的「底层水印」上限。
# v1.84：水印改成「反馈渠道 + 版本」两行。
# 原来那行 VRC 玩笑话删掉了 —— 水印是给用户看的第一眼信息，
# 应该用来告诉他出问题找谁、装的是哪个版本。
WATERMARK_LINES = (
    "QQ:3309564916",
    "内测版 · 有问题反馈到此 QQ",
)
_WM_TEXT_COLOR = "#edf0f5"   # 很浅的灰，不影响读字
_WM_SIZE = 15
_WM_STEP_X = 340             # 横向密度（两行文字更宽，间距跟着放宽）
_WM_STEP_Y = 72              # 纵向密度（要有空间放两行）


def _make_watermark_image(w, h):
    """生成 w×h 的白底 + 斜向密铺水印图（给 Canvas 当底层）。"""
    from PIL import Image, ImageDraw, ImageFont
    w, h = max(64, int(w)), max(64, int(h))
    img = Image.new("RGB", (w, h), "#ffffff")
    layer = Image.new("RGBA", (w, h), (255, 255, 255, 0))
    d = ImageDraw.Draw(layer)
    font = None
    for fp in (r"C://Windows//Fonts//msyh.ttc", r"C://Windows//Fonts//simhei.ttf"):
        try:
            font = ImageFont.truetype(fp, _WM_SIZE)
            break
        except Exception:
            continue
    if font is None:
        return img
    pad = int(_WM_SIZE * 2)
    _line_h = int(_WM_SIZE * 1.6)
    for y in range(-h, h * 2, _WM_STEP_Y):
        for x in range(-w - pad, w * 2, _WM_STEP_X):
            for _i, _line in enumerate(WATERMARK_LINES):
                d.text((x, y + _i * _line_h), _line, font=font, fill=_WM_TEXT_COLOR)
    layer = layer.rotate(30, expand=False, resample=Image.BICUBIC)
    return Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")
TGT2_OPTIONS = [TGT2_NONE] + [x for x in translator.TARGET_LANGUAGE_OPTIONS if x != "自定义"]

# 每种监听对象各自记住自己的设置（首次默认值；运行时按模式分别记忆，互不覆盖）
# 扬声器首次默认 = Soniox + 中文 + 内置翻译（优先中文用户）；麦克风首次默认 = 讯飞 + 英语
DEFAULT_MODE_MEMORY = {
    "mic":     {"engine": ENGINE_XUNFEI,  "target": "英语", "soniox_translate": False},
    "speaker": {"engine": ENGINE_SONIOX,  "target": "中文", "soniox_translate": True},
}

# ============ 默认配置（统一默认值：timeout=1.5 / max_dur=15 / threshold=400）============
DEFAULT_CONFIG = {
    "version": 5,      # v3: history 语义; v4: 目标按方向; v5: ChatBox 上限 120→140
    "asr": {
        "source_type": "mic",
        "mic": "",
        "speaker": "",
        "lang": "普通话",          # 旧键（= 只有一个识别语言的年代），等同 mic_lang，仅作兼容
        # v1.69：识别语言**按链路**拆开 —— 「我说中文、对方说日语」两条链路必须各认一种。
        # 旧配置里没有这两项时，_load_config 会把 asr.lang 同时迁移给两边（不偷偷改用户设置）。
        "mic_lang": "普通话",      # 麦克风链路：我说的话是什么语言
        "spk_lang": "英语",        # 扬声器链路：对方说的话是什么语言（默认对方说英语）
        "threshold": "200",
        "timeout": "1.0",
        "min_dur": "0.6",
        "max_dur": "15",
        # 识别引擎：xunfei(讯飞，需选语言) | soniox(自动多语言)
        "engine": "xunfei",
        "soniox_key": "",
        "soniox_model": "stt-rt-v5",
        "soniox_translate": True,     # 默认用 Soniox 自带翻译（扬声器模式：听+译一条流完成）
        "soniox_proxy": "",           # 如 http://127.0.0.1:7890，空=直连
        # 每种监听对象各自记住自己的设置（engine/target/soniox_translate），互不覆盖
        "mode_memory": {
            "mic": dict(DEFAULT_MODE_MEMORY["mic"]),
            "speaker": dict(DEFAULT_MODE_MEMORY["speaker"]),
        },
    },
    "translate": {
        "enable": True,
        "source": "中文",
        "target": "中文",
        "target2": "",              # v1.23 第二种目标语言（空 = 不翻第二种）
        "my_target": "英语",        # v1.29 我说的话翻成什么
        "my_target2": "",
        "their_target": "中文",     # v1.29 对方说的话翻成什么
        "their_target2": "",
        "multi_mode": MULTI_MODE_ROOM,   # v1.24 固定目标 / 多语种房间（v1.78 默认多语种房间）
        "room_max": "3",            # 多语种房间：每句最多翻几种
        "custom_source": "",        # 源语言选「自定义」时真正使用的名字
        "custom_target": "",        # 目标语言选「自定义」时真正使用的名字
        "provider": "DeepSeek",
        "base_url": "https://api.deepseek.com",
        "api_key": "",
        "model": "deepseek-chat",
        # v1.34：主服务失败时用免 Key 免费接口兜底（自动/MyMemory/Google/关闭）
        "fallback": "AI 翻译",
    },
    "osc": {
        "enable": True,
        "chatbox": True,
        # v1.79：是否把「扬声器」听到的内容也发到聊天框（默认关，防止把别人的话当成你说的发出去）
        "spk_to_osc": False,
        # 译完自动发：True = 保持「翻译完成立刻发进聊天框」的老行为（默认值，老配置缺键也走这条）；
        # False = 手动确认模式 —— 结果先停在界面上，用户可以改，点「发送到聊天框」才发。
        "auto_send_on_final": True,
        # v1.36：闭麦暂停 —— 监听 VRChat 广播的 MuteSelf，闭麦时暂停麦克风链路
        "mute_pause": True,
        "mute_port": "9001",
        "chatbox_port": "9000",
        "chatbox_max_chars": "144",   # v1.34：VRChat 官方上限 144 字符 / 9 行（v1.78 默认 144）
        "typing_indicator": True,
        "aitalk": True,
        "aitalk_port": "9101",
        "speaker": "",
        "send_mode": "双语",
        "bilingual_order": "译文在上",   # v1.22 双语顺序：译文在上 / 原文在上
    },
    "vr_overlay": {
        "enable": True,
        "width_meters": "1.2",
        "distance": "1.5",
        "horizontal": "0.0",
        "vertical": "0.07",
        "opacity": "1.0",
        "font_size": "34",
        "max_lines": "6",
        "history_per_zone": "2",      # v1.25 改语义：保留的**历史**句数（0=只显示当前句）
        "history_count_mode": True,   # 有它 = 新语义；旧配置缺它时自动把「总条数」换算成「历史句数」
        "show_mode": "双语",
        # v1.32：字幕「显示内容」按方向分开 —— 两个方向的需求本来就相反：
        #   · 我说的话：我要看到自己说了什么（原文）+ 翻成什么样（译文）→ 双语
        #   · 对方说的话：我只要看懂，不需要看那串看不懂的外语 → 仅译文
        "mic_show": "双语",
        "spk_show": "仅译文",
        # v1.32：单条字幕的字数上限（VR 字幕不受 ChatBox 144 字限制）。
        # 超过就自动切成下一条，**绝不加省略号、不截断**。
        "max_chars": "250",   # v1.61：250→400；v1.78 默认回到 250（用户偏好）
        # v1.33：上屏方式 —— 「实时更新」边说边刷（多人聊天，不用等对方说完）；
        # 「满即上屏」攒满 or 说完再上（单人 / 长独白，字幕不乱跳）。
        "flush_mode": "实时更新",
        # v1.35：长句自动翻页 —— 一条字幕超过 page_chars 就分页，每 page_secs 秒翻一页
        "page_chars": "144",
        "page_secs": "5",
        "tex_width": "1024",
        "tex_height": "512",
        "bg_color": "#000000",
        "bg_alpha": "0.0",
        "text_alpha": "1.0",
        "orig_color": "#A6E3A1",
        "trans_color": "#89DCEB",
        "channel_order": "RGBA",
        "top_vertical": "0.40",       # v1.20 上区（我）垂直偏移（米）；用户要求抬高 1/3
        "bottom_vertical": "-0.30",   # 下区垂直偏移（米）
        "split_panels": True,         # 是否上下分离（两个 overlay）；False→单面板双区
    },
    # 双模式（v1.15）：每条链路独立开关 / 引擎 / 目标语言。
    # 音频设备、VAD 参数、Soniox key、翻译服务与 key 仍沿用 asr / translate（共用）。
    "dual": {
        "enable": True,      # v1.78：默认开启双链路（用户偏好）
        "mic": {"enable": True, "engine": "xunfei", "target": FOLLOW_OTHER, "target2": ""},
        "spk": {"enable": True, "engine": "soniox", "target": "中文", "target2": ""},
    },
}


# ============ 全局异常钩子（A7：打包后不静默崩溃 / v1.82 诊断） ============
APP_VERSION = "v1.95"
# v1.84：对外版本标识。内测版单独打频道后缀，界面右下角 / 崩溃日志 / 诊断报告
# 统一显示 APP_DISPLAY，用户报障时一眼能说清是哪个包。
# APP_VERSION 保持纯版本号（打包脚本按它和 spec 校验、程序内部比较也用它）。
APP_CHANNEL = "内测版"
APP_DISPLAY = "%s %s" % (APP_VERSION, APP_CHANNEL)
_APP_INSTANCE = None


def _redact(v) -> str:
    """把密钥抹成 sk-a***yz；空值原样返回空串。"""
    s = str(v or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "***"
    return s[:4] + "***" + s[-2:]


# v1.85：诊断报告里的「用户说话内容」脱敏。
# 报告是明确让用户「发给开发者」的，而 _log_ring 里存着整句原文与译文：
#     ✏ 原文: 我昨天下午在秋叶原…
#     🎤 译文[中文→英语·0.0s]: I bought a…
#     📤 已发送: …（同一句的分页预览）
# 旧版原样导出 = 把用户最近说过的话全交出去。这里只隐藏这几类行，
# 时间戳 / 报错 / 房间目标 / 阻塞诊断等一律原样保留，诊断价值不受影响。
_CONTENT_LOG_MARKS = ("原文:", "原文：", "译文[", "译文:", "译文：",
                      "已发送:", "已发送：")


def _redact_log_line(raw) -> str:
    """把含用户说话内容的日志行正文换成「N 字（隐私，已隐藏）」。只吞不抛。"""
    try:
        s = str(raw).rstrip("\n")
        for mark in _CONTENT_LOG_MARKS:
            i = s.find(mark)
            if i < 0:
                continue
            # 「译文[中文→英语·0.0s]: xxx」——正文在最后一个冒号之后
            j = s.rfind(":", i)
            if j < 0:
                j = s.rfind("：", i)
            if j < 0:
                j = i + len(mark) - 1
            head, body = s[:j + 1], s[j + 1:]
            return "%s %d 字（隐私，已隐藏）" % (head, len(body.strip()))
        return s
    except Exception:  # noqa: BLE001
        # 脱敏失败宁可整行不导出，也不能因异常把原始内容漏出去
        return "（该行日志无法脱敏，已跳过）"


def _cfg_summary(rt) -> str:
    """从内存运行时快照生成脱敏配置摘要（**不碰任何 Tk 对象**）。"""
    rt = rt or {}

    def g(k, d="?"):
        try:
            v = rt.get(k)
        except Exception:
            return d
        if v is None or v == "":
            return d
        return v

    try:
        return "\n".join([
            "asr: engine=%s | mic=%s | spk=%s | mic_lang=%s | spk_lang=%s"
            % (g("engine"), g("mic_engine"), g("spk_engine"), g("mic_lang"), g("spk_lang")),
            "     thr=%s timeout=%s min=%s max=%s | soniox_key=%s"
            % (g("thr"), g("timeout"), g("min_dur"), g("max_dur"),
               _redact(g("soniox_key", "")) or "?"),
            "translate: provider=%s | model=%s | base=%s"
            % (g("provider"), g("model"), g("base_url")),
            "     api_key=%s | enable=%s | multi_mode=%s"
            % (_redact(g("api_key", "")) or "?", g("translate_enable"), g("multi_mode")),
            "vr: enable=%s split=%s flush=%s history=%s max_chars=%s"
            % (g("vr_enable"), g("split_panels"), g("vr_flush_mode"),
               g("history_per_zone"), g("vr_max_chars")),
            "osc: enable=%s spk_to_osc=%s chat_max=%s send=%s auto_send=%s"
            % (g("osc_enable"), g("spk_to_osc"), g("chat_max_chars"), g("send_mode"),
               g("auto_send_on_final", True)),
        ])
    except Exception:
        return "（配置读取失败）"


# v1.82b：启动阶段崩溃时 _rt 还没建好 —— 直接读 config.json 出全量脱敏快照。
_SECRET_HINTS = ("key", "token", "secret", "password", "uid", "appid", "app_id")


def _redact_tree(obj, _depth=0):
    """递归脱敏：键名带 key/token/secret/password/uid 的值一律打码。只吞不抛。"""
    try:
        if _depth > 6:
            return "..."
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                if any(h in str(k).lower() for h in _SECRET_HINTS):
                    out[k] = _redact(v)
                else:
                    out[k] = _redact_tree(v, _depth + 1)
            return out
        if isinstance(obj, (list, tuple)):
            return [_redact_tree(v, _depth + 1) for v in list(obj)[:20]]
        return obj
    except Exception:
        return "?"


def _cfg_dump_disk(path):
    """读 config.json 生成全量脱敏快照（最多 120 行）。绝不抛。"""
    try:
        if not os.path.exists(path):
            return ["（无 config.json）"]
        import json
        with open(path, encoding="utf-8", errors="replace") as f:
            data = json.load(f)
        return json.dumps(_redact_tree(data), ensure_ascii=False,
                          indent=2).splitlines()[:120]
    except Exception as e:
        return ["（config.json 读取失败: %s: %s）" % (type(e).__name__, e)]


def _tail_file(path, n=100):
    """读文件末尾 n 行；不存在/失败都返回一行说明（绝不抛）。"""
    try:
        if not os.path.exists(path):
            return ["（无 %s）" % os.path.basename(path)]
        with open(path, encoding="utf-8", errors="replace") as f:
            return [ln.rstrip("\n") for ln in f.readlines()[-int(n):]]
    except Exception as e:
        return ["（读取失败: %s）" % e]


def _write_crash(exc_type, exc_val, exc_tb, thread_name=None):
    """写一份自包含诊断到 crash.log（版本/线程/脱敏配置/最近 40 行日志）。只吞不抛。"""
    try:
        import datetime
        import platform
        _ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _py = platform.python_version()
        _os = platform.platform()
    except Exception:
        _ts, _py, _os = "?", "?", "?"
    try:
        app = globals().get("_APP_INSTANCE")
        rt = {}
        ring = []
        if app is not None:
            try:
                rt = dict(getattr(app, "_rt", {}) or {})
            except Exception:
                rt = {}
            try:
                ring = list(getattr(app, "_log_ring", []) or [])[-40:]
            except Exception:
                ring = []
        path = os.path.join(_BASE_DIR, "crash.log")
        # 2MB 轮转（只留一份 .1）
        try:
            if os.path.getsize(path) >= 2 * 1024 * 1024:
                bak = path + ".1"
                try:
                    if os.path.exists(bak):
                        os.remove(bak)
                except Exception:
                    pass
                os.replace(path, bak)
        except OSError:
            pass
        lines = []
        lines.append("=" * 60)
        lines.append(_ts)
        lines.append("版本: %s ｜ Python: %s ｜ OS: %s" % (APP_DISPLAY, _py, _os))
        lines.append("线程: %s" % (thread_name or "MainThread"))
        lines.append("--- 异常 ---")
        try:
            lines.append("".join(traceback.format_exception(exc_type, exc_val, exc_tb)).rstrip())
        except Exception:
            lines.append("（traceback 生成失败）")
        lines.append("--- 关键配置（已脱敏）---")
        _sum = _cfg_summary(rt)
        lines.append(_sum)
        # v1.82b：启动阶段（__init__ 未走完）崩溃时 _rt 还是空的，上面的摘要全是 ?。
        # 这时补一份直接读盘的全量配置，否则「一启动就闪退」的日志等于没有信息。
        if ("engine=?" in _sum) or (not rt):
            lines.append("--- config.json 全量（已脱敏；启动阶段运行时未建好时补上）---")
            lines.extend(_cfg_dump_disk(os.path.join(_BASE_DIR, "config.json")))
        lines.append("--- 最近 40 行日志 ---")
        lines.extend([str(x).rstrip("\n") for x in ring] or ["（无）"])
        lines.append("")
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass
    # 给用户一句提示（Tk 可能已坏，整段吞异常）
    try:
        _app = globals().get("_APP_INSTANCE")
        if _app is not None:
            _app.root.after(0, lambda: _app._log(
                "❌ 程序异常已记录到 crash.log（把程序目录里的 crash.log 发给开发者即可）\n"))
    except Exception:
        pass


def _excepthook(exc_type, exc_val, exc_tb):
    _write_crash(exc_type, exc_val, exc_tb, thread_name="MainThread")
    try:
        sys.__excepthook__(exc_type, exc_val, exc_tb)
    except Exception:
        pass


def _thread_excepthook(args):
    """worker 线程未捕获异常 —— 默认只打到 stderr，窗口版程序里等于消失。"""
    try:
        name = getattr(getattr(args, "thread", None), "name", "?")
        _write_crash(args.exc_type, args.exc_value, args.exc_traceback, thread_name=name)
    except Exception:
        pass


sys.excepthook = _excepthook
try:
    threading.excepthook = _thread_excepthook
except Exception:
    pass


def _deep_merge(defaults: dict, loaded: dict) -> dict:
    """B8：把已加载配置深度合并到默认配置上（缺失键用默认值补齐）。"""
    result = {}
    for k, v in defaults.items():
        if isinstance(v, dict):
            sub = loaded.get(k) if isinstance(loaded, dict) else None
            result[k] = _deep_merge(v, sub if isinstance(sub, dict) else {})
        else:
            if isinstance(loaded, dict) and k in loaded and loaded[k] is not None:
                result[k] = loaded[k]
            else:
                result[k] = v
    # 保留 loaded 中额外的键（向前兼容）
    if isinstance(loaded, dict):
        for k, v in loaded.items():
            if k not in result:
                result[k] = v
    return result


def _safe_float(s, default):
    try:
        return float(s)
    except (ValueError, TypeError):
        return default


def _safe_int(s, default):
    try:
        return int(float(s))
    except (ValueError, TypeError):
        return default


# ============ v1.45：翻页参数（可自由输入）的合法区间 ============
# 用户要求「自主控制翻页时长」，界面上两个下拉框已改成可编辑（state="normal"）。
# 可编辑就必须钳制，否则用户输 abc / 99999 会一路传到分页逻辑里。
PAGE_CHARS_RANGE = (80, 600)      # 每页字数：80 ~ 600
PAGE_CHARS_DEFAULT = 144
PAGE_SECS_RANGE = (1, 60)         # 翻页间隔：1 ~ 60 秒
PAGE_SECS_DEFAULT = 5


def _clamp_var_int(var, lo, hi, default):
    """读取 StringVar → 钳到 [lo, hi] 的整数，并**把结果写回该变量**。

    规则（与交付规格的用例表一致）：
      · 纯数字（含 "2.5" 这类小数）：先向下取整，再钳进 [lo, hi]；
      · 非数字 / 空串 / 取值异常：回落 ``default``；
      · 无论哪种情况，只要界面里的文本与最终值不同，就写回 ``str(最终值)``，
        避免用户输入 "abc" 后界面还显示 "abc"，下次保存又把它存进配置。

    Args:
        var: tk 的 StringVar（或任何有 get/set 的对象）。
        lo: 允许的下界（含）。
        hi: 允许的上界（含）。
        default: 非数字时的回落值。

    Returns:
        int：最终生效的整数。
    """
    try:
        raw = str(var.get()).strip()
    except Exception:
        raw = ""
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        val = int(default)
    if val < lo:
        val = int(lo)
    elif val > hi:
        val = int(hi)
    try:
        if str(var.get()).strip() != str(val):
            var.set(str(val))
    except Exception:
        pass
    return val


# ============ VAD 状态机 ============
class SpeechDetector:
    """RMS 能量检测：idle → speaking → 静音超时/达最大时长触发完整语音段。"""

    def __init__(self, silence_threshold=400.0, silence_timeout=1.5,
                 min_duration=0.3, max_duration=15.0):
        self.threshold = float(silence_threshold)
        self.timeout = float(silence_timeout)
        self.min_dur = float(min_duration)
        self.max_dur = float(max_duration)
        self._buf = []
        self._dur = 0.0
        self._sil = 0.0
        self._state = "idle"
        self._trig = queue.Queue()

    @property
    def state(self):
        return self._state

    def feed(self, chunk: bytes) -> None:
        rms = float(np.sqrt(np.mean(np.frombuffer(chunk, np.int16).astype(np.float64) ** 2)))
        has_voice = rms > self.threshold
        fd = len(chunk) / 2 / SAMPLE_RATE

        if self._state == "idle":
            if has_voice:
                self._state = "speaking"
                self._buf = [chunk]
                self._dur = fd
                self._sil = 0.0
        elif self._state == "speaking":
            self._buf.append(chunk)
            self._dur += fd
            self._sil = 0.0 if has_voice else self._sil + fd
            reason = ""
            if self._sil >= self.timeout:
                reason = "静音超时"
            elif self._dur >= self.max_dur:
                reason = "达最大时长"
            if reason:
                if self._dur >= self.min_dur:
                    self._trig.put(b"".join(self._buf))
                self._buf = []
                self._dur = 0.0
                self._sil = 0.0
                self._state = "idle"

    def has_trigger(self) -> bool:
        return not self._trig.empty()

    def pop_trigger(self) -> bytes:
        return self._trig.get_nowait()


# ============ 主应用 ============
class XunfeiTranslatorApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        # v1.82b：**尽早**登记实例。原来在 main() 里 __init__ 跑完才赋值，
        # 结果「一启动就闪退」（_build_ui / _refresh_devices / _load_config 抛异常）
        # 时钩子拿不到实例，crash.log 里既没配置也没日志 —— 而这恰恰是最常见的报障。
        globals()["_APP_INSTANCE"] = self
        self.root.title("VR 字幕翻译器 %s" % APP_DISPLAY)
        self.root.geometry("800x900")
        self.root.minsize(660, 700)
        self.root.configure(bg=UI_BG)

        # 运行状态
        self._running = False
        self._stream = None
        self._spk_thread = None            # 扬声器回环采集线程
        self._mic_names = []               # 最近一次扫描到的麦克风设备名（soundcard）
        self._spk_names = []               # 最近一次扫描到的扬声器设备名（soundcard）
        self._audio_queue = queue.Queue()
        self._segment_queue = queue.Queue(maxsize=SEG_QUEUE_MAX)
        self._vad_thread = None
        self._recog_thread = None
        self._stop_event = threading.Event()
        self._rms_holder = {"val": 0.0, "state": "idle", "thr": 0.0}
        self._busy = False          # 识别/翻译进行中（此时状态栏不被电平刷新覆盖）
        self._trans_fail_popup_shown = False   # 本次运行内翻译失败弹窗是否已弹过（只弹首次）
        # v1.41：最近一次翻译失败的**具体原因**（""=正常）。非空时状态栏常驻红色提示，
        # 成功翻译一次才清除 —— 这是「不许静默降级」的核心状态。
        self._trans_fail_reason = ""
        # v1.91：最近一次「合理地不翻译」的**非错误**提示（同语言/无需翻译）。
        # 与 _trans_fail_reason 互斥显示：非空时状态栏写一行说明而不是红字。
        self._trans_skip_note = ""
        # v1.91：「对方的话不发聊天框（spk_to_osc=False）」是否已提示过（同进程只提示一次）
        self._spk_no_osc_hinted = False
        # 手动确认模式下的「当前待发送句」：{"direction","orig","trans"}
        # 识别线程整体替换这个 dict（原子操作，不会撕裂），主线程只读。
        self._pending_send = {}
        self._vr_fail_popup_shown = False      # 本次运行内 VR 字幕失败弹窗是否已弹过
        self._vr_starting = False              # VR 字幕是否正在后台启动中

        # Soniox 实时识别（长连接）
        self._soniox = None
        self._active_engine = "xunfei"          # start() 时冻结，供音频/识别线程安全读取（不碰 Tk）
        self._active_soniox_translate = False   # 本次连接是否启用了 Soniox 内置翻译
        self._soniox_boundary_queue = queue.Queue(maxsize=8)   # VAD 断句信号（Soniox 用）
        self._soniox_fail_popup_shown = False   # 本次运行内 Soniox 失败弹窗是否已弹过

        # 每种监听对象各自记住的设置（engine/target/soniox_translate）
        self._mode_memory = copy.deepcopy(DEFAULT_CONFIG["asr"]["mode_memory"])
        self._last_source_mode = "mic"          # 加载配置后由 _load_config 设为实际的 source_type

        # 双模式（v1.15，灰度）：两条独立流水线 + 上下分区；_dual_active 供音频线程安全读取
        self._pipes = {}
        self._pipe_translators = {}
        self._pipe_asr = {}
        self._zone_top = []
        self._zone_bottom = []
        self._zone_lock = threading.Lock()
        # v1.76：每句「最少停留」阅读窗口（窗口内新句只暂存，不改 zone）
        self._vr_hold_until = {"mic": 0.0, "spk": 0.0}
        self._vr_pending = {"mic": None, "spk": None}
        self._vr_pending_job = {"mic": None, "spk": None}
        # v1.79：ChatBox 发送去重 + 日志限流
        self._last_chat_sent = ("", 0.0)
        self._log_throttle_ts = {}
        # v1.81：最近一次配置保存失败的原因（空 = 成功）
        self._config_save_error = ""
        # v1.82：内存日志环形缓冲（崩溃诊断用；不读 Tk Text）
        self._log_ring = collections.deque(maxlen=400)
        self._dual_active = False
        self._follow_warned = False

        # 组件（延迟创建）
        self._asr = None
        self._translator = None
        self._router = None
        self._vr = None
        # VR 高级参数（贴图尺寸/颜色/通道序等，界面不暴露，来自 config.json）
        self._vr_advanced = dict(DEFAULT_CONFIG["vr_overlay"])

        # 运行时配置（主线程写、识别线程读的原始类型快照）
        self._rt = self._make_runtime_defaults()
        self._loading = False

        # ⚠ 初始化保护：整个启动序列期间必须 _loading=True，任何变量 set 都不得触发
        # _save_config()。否则 _refresh_devices()→_auto_select_mic() 会在 _load_config()
        # 之前用「默认变量值」覆盖 config.json，导致用户 API Key 等设置每次启动被抹掉。
        self._loading = True
        try:
            self._init_vars()
            self._build_ui()
            self._refresh_devices()
            self._load_config()
            self._apply_runtime()
        finally:
            self._loading = False
        # v1.36：启动常驻泵（子线程 → 主线程消息，如闭麦状态）
        try:
            self._ui_beat = time.time()
            self.root.after(150, self._ui_pump)
        except Exception:
            pass
        # v1.63：启动「界面卡死」监测（卡住时把全线程调用栈写进 freeze.log）
        try:
            self._start_freeze_watchdog()
        except Exception:
            pass

    # ---------------- 卡死诊断（v1.63） ----------------
    def _start_freeze_watchdog(self):
        """主线程超过约 11 秒没有心跳 → 判定卡死，dump 所有线程栈到 freeze.log。

        为什么需要：卡死不是 Python 异常，crash.log 里什么都没有。
        有了 freeze.log，下次卡死能直接看到"卡在哪一行/哪个线程持有"。
        """
        if getattr(self, "_freeze_thread", None) is not None:
            return
        import faulthandler
        import threading
        path = os.path.join(_BASE_DIR, "freeze.log")
        try:
            self._freeze_fh = open(path, "a", encoding="utf-8", errors="replace")
            faulthandler.enable(file=self._freeze_fh)
        except Exception:
            self._freeze_fh = None
        self._freeze_stop = threading.Event()

        def _loop():
            misses = 0
            frozen_at = 0.0
            last_dump = 0.0
            while not self._freeze_stop.wait(2.0):
                try:
                    gap = time.time() - float(getattr(self, "_ui_beat", 0) or 0)
                except Exception:
                    gap = 0
                if gap > 5.0:
                    misses += 1
                    if misses >= 3 and (time.time() - last_dump) > 60:
                        last_dump = time.time()
                        frozen_at = time.time()
                        if self._freeze_fh is not None:
                            try:
                                self._freeze_fh.write(
                                    "\n===== FROZEN at %s（主线程已 %.0f 秒无心跳）=====\n"
                                    % (time.strftime("%Y-%m-%d %H:%M:%S"), gap))
                                self._freeze_fh.flush()
                                faulthandler.dump_traceback(file=self._freeze_fh)
                                self._freeze_fh.flush()
                            except Exception:
                                pass
                else:
                    if frozen_at and self._freeze_fh is not None:
                        try:
                            self._freeze_fh.write(
                                "===== RESUMED at %s（卡了 %.0f 秒）=====\n"
                                % (time.strftime("%Y-%m-%d %H:%M:%S"),
                                   time.time() - frozen_at))
                            self._freeze_fh.flush()
                        except Exception:
                            pass
                    frozen_at = 0.0
                    misses = 0

        try:
            self._freeze_thread = threading.Thread(target=_loop, daemon=True,
                                                   name="freeze-watchdog")
            self._freeze_thread.start()
        except Exception:
            self._freeze_thread = None

    # ---------------- 变量 ----------------
    def _make_runtime_defaults(self):
        return {
            "source_type": "mic",
            "lang": "普通话",
            "mic_lang": "普通话",
            "spk_lang": "英语",
            "translate_enable": False,
            "src_lang": "中文",
            "tgt_lang": "英语",
            "osc_enable": False,
            "speaker": "",
            # 译完自动发（True=立刻发；False=先停在界面上等用户点「发送到聊天框」）
            "auto_send_on_final": True,
            "send_mode": osc_out.SEND_MODE_BILINGUAL,
            "bilingual_order": osc_out.BILINGUAL_ORDER_TRANS_FIRST,
            "vr_enable": False,
            "vr_show_mode": "双语",
        }

    def _init_vars(self):
        # 识别 / 音频输入源
        self.source_type_var = tk.StringVar(value="mic")   # "mic" | "speaker"（派生值：单模式用）
        self.mic_on_var = tk.BooleanVar(value=True)        # 监听对象多选：麦克风（我的话）
        self.spk_on_var = tk.BooleanVar(value=False)       # 监听对象多选：扬声器（对方的话）
        self.mic_var = tk.StringVar()
        self.spk_var = tk.StringVar()
        # v1.69：识别语言按链路拆开。lang_var 只作兼容镜像（不再绑任何控件、
        # 不进 trace 列表），真正生效的是下面两个。
        self.lang_var = tk.StringVar(value="普通话")
        self.mic_lang_var = tk.StringVar(value="普通话")   # 麦克风链路：我说的语言
        self.spk_lang_var = tk.StringVar(value="英语")     # 扬声器链路：对方说的语言
        # 识别引擎：xunfei（讯飞，需选语言） | soniox（自动多语言）
        self.engine_var = tk.StringVar(value="xunfei")
        # v1.74：engine_var 已降级为「仅兼容旧配置」的字段（① 识别页旧单选早已删除 UI）。
        # 运行期一律改按「② 链路」页的 dual_mic/spk_engine_var（按当前监听方向取），不再读它做决策。
        self.soniox_key_var = tk.StringVar(value="")
        self.soniox_model_var = tk.StringVar(value="stt-rt-v5")
        self.soniox_translate_var = tk.BooleanVar(value=True)
        self.soniox_proxy_var = tk.StringVar(value="")
        # 双模式（v1.15，灰度：默认关闭 → 完全等价 v1.14 单链路）
        self.dual_enable_var = tk.BooleanVar(value=False)
        self.dual_mic_enable_var = tk.BooleanVar(value=True)
        self.dual_mic_engine_var = tk.StringVar(value="xunfei")
        self.dual_mic_target_var = tk.StringVar(value=FOLLOW_OTHER)
        self.dual_mic_target2_var = tk.StringVar(value=TGT2_NONE)   # v1.23 麦克风链路第二目标
        self.dual_spk_enable_var = tk.BooleanVar(value=True)
        self.dual_spk_engine_var = tk.StringVar(value="soniox")
        self.dual_spk_target_var = tk.StringVar(value="中文")
        self.dual_spk_target2_var = tk.StringVar(value=TGT2_NONE)   # v1.23 扬声器链路第二目标
        self.thr_var = tk.StringVar(value="400")
        self.timeout_var = tk.StringVar(value="1.0")
        self.min_var = tk.StringVar(value="0.3")
        self.max_var = tk.StringVar(value="15")
        # 翻译
        self.translate_var = tk.BooleanVar(value=False)
        self.src_var = tk.StringVar(value="中文")
        self.tgt_var = tk.StringVar(value="英语")
        # v1.23：选「自定义」时真正使用的语言名（原来没有输入框，「自定义」等于无效）
        self.custom_src_var = tk.StringVar(value="")
        self.custom_tgt_var = tk.StringVar(value="")
        self.tgt2_var = tk.StringVar(value=TGT2_NONE)               # 兼容保留
        # v1.29：按「谁说的话 → 翻给谁看」组织，取代 源语言/目标语言 的术语
        self.my_tgt_var = tk.StringVar(value="英语")      # 我说的话要翻成什么
        self.my_tgt2_var = tk.StringVar(value=TGT2_NONE)  # 可再翻一种
        self.their_tgt_var = tk.StringVar(value="中文")   # 对方说的话要翻成什么
        self.their_tgt2_var = tk.StringVar(value=TGT2_NONE)
        # v1.24 多语种房间
        self.multi_mode_var = tk.StringVar(value=MULTI_MODE_FIXED)
        self._room_on_var = tk.BooleanVar(value=False)   # 勾选框 ↔ multi_mode_var 的桥
        self.room_max_var = tk.StringVar(value="3")
        self.room_langs = set()          # 房间里出现过的语言（显示名）
        self._room_lock = threading.Lock()
        self._room_hint_given = False
        self.provider_var = tk.StringVar(value="DeepSeek")
        self.base_url_var = tk.StringVar(value="https://api.deepseek.com")
        self.api_key_var = tk.StringVar(value="")
        self.model_var = tk.StringVar(value="deepseek-chat")
        self.fallback_var = tk.StringVar(value="AI 翻译")
        # OSC
        self.osc_enable_var = tk.BooleanVar(value=False)
        self.chatbox_var = tk.BooleanVar(value=True)
        # v1.79：把「扬声器」听到的内容也发到聊天框（默认关）
        self.spk_to_osc_var = tk.BooleanVar(value=False)
        # 译完自动发聊天框（默认开 = 保持老行为）；关掉后进「手动确认模式」：
        # 结果停在译文框里让用户改，点「发送到聊天框」才真发。
        self.auto_send_var = tk.BooleanVar(value=True)
        self.chatbox_port_var = tk.StringVar(value="9000")
        self.chatbox_max_var = tk.StringVar(value="140")
        self.mute_pause_var = tk.BooleanVar(value=True)
        self.mute_port_var = tk.StringVar(value="9001")
        # v1.36：子线程 → 主线程的消息队列（Tk 不能在子线程里调）
        self._ui_queue = queue.Queue()
        self._mute_listener = None
        self._muted = False
        self.typing_var = tk.BooleanVar(value=True)
        self.aitalk_var = tk.BooleanVar(value=True)
        self.aitalk_port_var = tk.StringVar(value="9101")
        self.speaker_var = tk.StringVar(value="")
        self.send_mode_var = tk.StringVar(value=osc_out.SEND_MODE_BILINGUAL)
        # v1.22 双语上下顺序（译文在上 / 原文在上），对 ChatBox 与人头显字幕同时生效
        self.bilingual_order_var = tk.StringVar(value=osc_out.BILINGUAL_ORDER_TRANS_FIRST)
        # VR 头显字幕
        self.vr_enable_var = tk.BooleanVar(value=False)
        self.vr_mode_var = tk.StringVar(value="双语")
        # v1.32：字幕「显示内容」按方向分开（我的：双语；对方的：仅译文）
        self.vr_mic_show_var = tk.StringVar(value="双语")
        self.vr_spk_show_var = tk.StringVar(value="仅译文")
        # v1.32：单条字幕字数上限（VR 不受 ChatBox 144 字限制），同时是 Soniox 的「满即发」阈值
        self.vr_max_chars_var = tk.StringVar(value="400")
        # v1.33：上屏方式（满即上屏 / 实时更新）
        self.vr_flush_mode_var = tk.StringVar(value="满即上屏")
        self.vr_page_chars_var = tk.StringVar(value="144")
        self.vr_page_secs_var = tk.StringVar(value="5")
        self._vr_pages = {}
        self._vr_page_jobs = {}
        self.vr_width_var = tk.StringVar(value="1.2")
        self.vr_dist_var = tk.StringVar(value="1.5")
        self.vr_vert_var = tk.StringVar(value="-0.12")
        self.vr_opacity_var = tk.StringVar(value="1.0")
        self.vr_bgalpha_var = tk.StringVar(value="0.0")   # 背景不透明度（0=透明，纯文字浮空）
        self.vr_textalpha_var = tk.StringVar(value="1.0")  # 文字不透明度（独立于背景）
        self.vr_font_var = tk.StringVar(value="34")
        self.vr_history_var = tk.StringVar(value="2")   # 双模式：每区保留的**历史**句数（0=只当前）
        self.vr_top_vert_var = tk.StringVar(value="0.40")    # 上下分离：上区垂直偏移(米)
        self.vr_bot_vert_var = tk.StringVar(value="-0.30")   # 下区垂直偏移(米)
        self.vr_split_var = tk.BooleanVar(value=True)        # 上下分离（双面板）
        # v1.21 外观 DIY：三处配色可在「字幕外观」窗口里改
        self.vr_orig_color_var = tk.StringVar(value="#A6E3A1")   # 「对方」那一块的文字颜色
        self.vr_trans_color_var = tk.StringVar(value="#89DCEB")  # 「我」那一块的文字颜色
        self.vr_bg_color_var = tk.StringVar(value="#000000")     # 背景底板颜色
        # 状态
        self.status_var = tk.StringVar(value="● 待命")

        # 任意设置变化 → 自动保存 + 同步运行时
        # ⚠ lang_var 只是兼容镜像，**故意不放进 trace 列表**：
        # 它由 _apply_runtime 回写，若进 trace 会触发 _on_change → _apply_runtime 递归。
        for v in (self.source_type_var, self.mic_var, self.spk_var,
                  self.mic_lang_var, self.spk_lang_var,
                  self.thr_var, self.timeout_var,
                  self.min_var, self.max_var, self.translate_var, self.src_var,
                  self.tgt_var, self.tgt2_var, self.custom_src_var, self.custom_tgt_var,
                  self.multi_mode_var, self.room_max_var,
                  self.my_tgt_var, self.my_tgt2_var,
                  self.their_tgt_var, self.their_tgt2_var,
                  self.provider_var, self.base_url_var,
                  self.api_key_var, self.model_var, self.osc_enable_var,
                  self.chatbox_var, self.chatbox_port_var, self.chatbox_max_var,
                  self.typing_var, self.aitalk_var, self.aitalk_port_var,
                  self.speaker_var, self.send_mode_var, self.bilingual_order_var,
                  self.auto_send_var,
                  self.engine_var, self.soniox_key_var, self.soniox_model_var,
                  self.soniox_translate_var, self.soniox_proxy_var,
                  self.dual_enable_var, self.dual_mic_enable_var, self.dual_mic_engine_var,
                  self.dual_mic_target_var, self.dual_spk_enable_var,
                  self.dual_spk_engine_var, self.dual_spk_target_var,
                  self.dual_mic_target2_var, self.dual_spk_target2_var,
                  self.mic_on_var, self.spk_on_var,
                  self.vr_enable_var, self.vr_mode_var, self.vr_width_var,
                  self.vr_dist_var, self.vr_vert_var, self.vr_opacity_var,
                  self.vr_bgalpha_var, self.vr_textalpha_var, self.vr_font_var,
                  self.vr_history_var, self.vr_top_vert_var, self.vr_bot_vert_var,
                  self.vr_split_var,
                  self.vr_orig_color_var, self.vr_trans_color_var, self.vr_bg_color_var):
            v.trace_add("write", lambda *a: self._on_change())

        # 源语言变化 → 额外同步「中英互译（自动）」的 UI 联动（禁用/启用目标下拉）。
        # 在 _on_change 之后注册：_on_change 负责保存配置 + 同步运行时；
        # _sync_auto_ui() 只改控件 state/label（不写任何 tk 变量），
        # 因此即使处于 _loading 保护期被触发也不会引发 _save_config()。
        self.src_var.trace_add("write", lambda *a: self._sync_auto_ui())
        # v1.69：识别语言变化 → 刷新 ② 链路页的「识别：xxx」和 ③ 页的提示。
        # _sync_engine_ui / _sync_lang_ui 只改控件 state/label，不写 tk 变量，安全。
        for _v in (self.mic_lang_var, self.spk_lang_var):
            _v.trace_add("write", lambda *a: (self._sync_engine_ui(),
                                              self._sync_lang_ui()))
        # 「译完自动发」开关 → 主界面译文框 / 手动发送按钮的可用性联动。
        # _sync_manual_send_ui 只改控件 state（不写任何 tk 变量），
        # 因此载入配置期间触发也不会引发 _save_config()。
        self.auto_send_var.trace_add("write", lambda *a: self._sync_manual_send_ui())
        # v1.26：语言选择与自定义名变化 → 立即刷新「哪个框能填 / 实际翻成什么」
        for _v in (self.src_var, self.tgt_var, self.custom_src_var, self.custom_tgt_var,
                   self.multi_mode_var):
            _v.trace_add("write", lambda *a: self._sync_lang_ui())

    def _on_change(self, *_):
        if self._loading:
            return
        self._save_config()
        self._apply_runtime()

    # ---------------- UI ----------------
    @staticmethod
    def _peek_lang(raw, custom, default):
        """静默解析语言名（不写日志，供界面摘要用）。"""
        raw = (raw or "").strip()
        if raw != "自定义":
            return raw or default
        return (custom or "").strip() or default

    def _refresh_summary(self):
        """主界面「当前配置」摘要：只读，一眼看清现在会怎么跑。"""
        lbl = getattr(self, "_summary_lbl", None)
        if lbl is None:
            return
        try:
            # v1.52：摘要改读**每条链路的真实引擎**（dual_mic/spk_engine_var），
            # 不再读 engine_var —— 那个变量只是「① 页旧假开关」的残留，不参与启动逻辑，
            # 以前会出现「摘要显示 Soniox、实际跑讯飞」的对不上。
            def _eng_label(var, lang):
                try:
                    is_so = (var.get() == "soniox")
                except Exception:
                    is_so = False
                if is_so:
                    return "Soniox（自动检测语言）"
                return "讯飞（%s）" % (lang or "普通话")

            _mic_on = bool(self.mic_on_var.get())
            _spk_on = bool(self.spk_on_var.get())
            _mlang = self.mic_lang_var.get() or "普通话"
            _slang = self.spk_lang_var.get() or "英语"
            if _mic_on and _spk_on:
                eng = "语音识别：麦克风=%s｜扬声器=%s" % (
                    _eng_label(self.dual_mic_engine_var, _mlang),
                    _eng_label(self.dual_spk_engine_var, _slang))
            elif _spk_on:
                eng = "语音识别：%s" % _eng_label(self.dual_spk_engine_var, _slang)
            else:
                eng = "语音识别：%s" % _eng_label(self.dual_mic_engine_var, _mlang)
            src = self._peek_lang(self.src_var.get(), self.custom_src_var.get(), "中文")
            tgt = self._peek_lang(self.tgt_var.get(), self.custom_tgt_var.get(), "英语")
            if self.multi_mode_var.get() == MULTI_MODE_ROOM:
                tgt_txt = "多语种房间（自动累积，最多 %s 种）" % self.room_max_var.get()
            else:
                my = self._peek_lang(self.my_tgt_var.get(), self.custom_tgt_var.get(), "英语")
                th = self._peek_lang(self.their_tgt_var.get(), self.custom_tgt_var.get(), "中文")
                tgt_txt = "我说→%s / 对方→%s" % (my, th)
            outs = []
            if bool(self.osc_enable_var.get()):
                ch = []
                if bool(self.chatbox_var.get()):
                    ch.append("ChatBox")
                if bool(self.aitalk_var.get()):
                    ch.append("AI_Talk")
                outs.append("/".join(ch) if ch else "无通道")
            else:
                outs.append("OSC 关")
            outs.append("VR 字幕开（%s）" % self.vr_mode_var.get()
                        if bool(self.vr_enable_var.get()) else "VR 字幕关")
            link = "双链路" if self._dual_on() else "单链路"
            lbl.configure(text="%s ｜ %s → %s ｜ %s ｜ %s"
                               % (eng, src, tgt_txt, " · ".join(outs), link))
        except Exception:
            pass

    def _build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        # 白色简约：仅保留一个强调色（按钮），其余靠字重/边框区分层级
        style.configure(".", background=UI_BG, foreground=UI_FG,
                        font=("Microsoft YaHei", 10))
        style.configure("TLabel", background=UI_BG, foreground=UI_FG,
                        font=("Microsoft YaHei", 10))
        style.configure("Muted.TLabel", background=UI_BG, foreground=UI_MUT,
                        font=("Microsoft YaHei", 9))
        style.configure("Title.TLabel", background=UI_BG, foreground=UI_FG,
                        font=("Microsoft YaHei", 16, "bold"))
        style.configure("TFrame", background=UI_BG)
        style.configure("Card.TFrame", background=UI_BG2)
        style.configure("TLabelframe", background=UI_BG, bordercolor=UI_LINE,
                        relief="solid", borderwidth=1)
        style.configure("TLabelframe.Label", background=UI_BG, foreground=UI_MUT,
                        font=("Microsoft YaHei", 10, "bold"))
        style.configure("TCheckbutton", background=UI_BG, foreground=UI_FG)
        style.configure("TRadiobutton", background=UI_BG, foreground=UI_FG)
        style.configure("TButton", font=("Microsoft YaHei", 10), padding=(12, 6))
        style.configure("Accent.TButton", font=("Microsoft YaHei", 11, "bold"),
                        padding=(16, 9), background=UI_ACCENT, foreground="#ffffff",
                        bordercolor=UI_ACCENT)
        style.map("Accent.TButton",
                  background=[("disabled", "#b6c2cf"), ("!disabled", UI_ACCENT)],
                  foreground=[("disabled", "#ffffff"), ("!disabled", "#ffffff")])
        style.configure("TNotebook", background=UI_BG, bordercolor=UI_LINE)
        style.configure("TNotebook.Tab", padding=(16, 7), font=("Microsoft YaHei", 10))
        style.map("TNotebook.Tab",
                  background=[("selected", UI_BG), ("!selected", UI_BG2)],
                  foreground=[("selected", UI_FG), ("!selected", UI_MUT)])
        style.configure("TEntry", fieldbackground="#ffffff", bordercolor=UI_LINE)
        style.configure("TCombobox", fieldbackground="#ffffff", bordercolor=UI_LINE)

        self.root.configure(bg=UI_BG)

        # v1.37：主窗口底板改用 Canvas —— 只有它能画图，用来铺底层水印。
        # 原来的区块照旧 pack 进来（Canvas 也是容器），布局一行没动；
        # 区块之间的留白会透出水印。
        main = tk.Canvas(self.root, bg="#ffffff", highlightthickness=0, bd=0)
        main.pack(fill="both", expand=True)
        self._wm_canvas = main
        self._wm_img = None
        self._wm_item = None
        self._wm_last_size = (0, 0)
        main.bind("<Configure>", self._redraw_watermark)
        self.root.after(60, lambda: self._redraw_watermark(None))

        ttk.Label(main, text="VR 字幕翻译器", style="Title.TLabel").pack(anchor="w", pady=(12, 0))
        ttk.Label(main, text="选好监听对象与设备 → 点开始监听。所有配置都在「设置」里，主界面不再重复。",
                  style="Muted.TLabel").pack(anchor="w", pady=(3, 14))

        # ① 监听对象（决定单链路 / 双链路）
        obj = ttk.LabelFrame(main, text=" 监听对象 ", padding=10)
        obj.pack(fill="x", pady=(0, 10))
        row = ttk.Frame(obj); row.pack(fill="x")
        self.mic_on_cb = ttk.Checkbutton(row, text="麦克风 —— 我说的话",
                                         variable=self.mic_on_var, command=self._on_route_change)
        self.mic_on_cb.pack(side="left")
        self.spk_on_cb = ttk.Checkbutton(row, text="扬声器 —— 对方说的话",
                                         variable=self.spk_on_var, command=self._on_route_change)
        self.spk_on_cb.pack(side="left", padx=(20, 0))
        ttk.Label(obj, text="两个都勾＝双链路（头显上下两块）；只勾一个＝单链路（一块居中）。",
                  style="Muted.TLabel").pack(anchor="w", pady=(7, 0))

        # ② 设备
        dev = ttk.LabelFrame(main, text=" 音频设备 ", padding=10)
        dev.pack(fill="x", pady=(0, 10))
        row = ttk.Frame(dev); row.pack(fill="x", pady=2)
        ttk.Label(row, text="麦克风", width=7).pack(side="left")
        self.mic_cb = ttk.Combobox(row, textvariable=self.mic_var, state="readonly", width=40)
        self.mic_cb.pack(side="left")
        row = ttk.Frame(dev); row.pack(fill="x", pady=2)
        ttk.Label(row, text="扬声器", width=7).pack(side="left")
        self.spk_cb = ttk.Combobox(row, textvariable=self.spk_var, state="readonly", width=40)
        self.spk_cb.pack(side="left")
        ttk.Button(row, text="刷新设备", command=self._refresh_devices).pack(side="left", padx=8)

        # ③ 当前配置摘要（只读；要改就去设置）
        sm = ttk.LabelFrame(main, text=" 当前配置 ", padding=10)
        sm.pack(fill="x", pady=(0, 10))
        self._summary_lbl = ttk.Label(sm, text="", justify="left", wraplength=680)
        self._summary_lbl.pack(anchor="w")
        ttk.Button(sm, text="打开设置", command=self._open_settings).pack(anchor="w", pady=(10, 0))

        # ④ 控制
        btns = ttk.Frame(main); btns.pack(fill="x", pady=(2, 10))
        self.start_btn = ttk.Button(btns, text="开始监听", style="Accent.TButton",
                                    command=self.start)
        self.start_btn.pack(side="left", expand=True, fill="x", padx=(0, 6))
        self.stop_btn = ttk.Button(btns, text="停止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", expand=True, fill="x", padx=(6, 0))

        # ⑤ 状态（一行，不单独占一个卡片）
        ttk.Label(main, textvariable=self.status_var,
                  font=("Microsoft YaHei", 10)).pack(anchor="w", pady=(0, 8))

        # ⑥ 双语结果
        res = ttk.Frame(main); res.pack(fill="x", pady=(0, 8))
        left = ttk.LabelFrame(res, text=" 原文 ", padding=6)
        left.pack(side="left", fill="both", expand=True, padx=(0, 4))
        self.orig_text = tk.Text(left, height=2, width=20, bg="#ffffff", fg=UI_FG, bd=0,
                                 font=("Microsoft YaHei", 11), relief="flat", wrap="word")
        self.orig_text.pack(fill="both", expand=True)
        self.orig_text.config(state="disabled")
        right = ttk.LabelFrame(res, text=" 译文 ", padding=6)
        right.pack(side="left", fill="both", expand=True, padx=(4, 0))
        self.trans_text = tk.Text(right, height=2, width=20, bg="#ffffff", fg=UI_FG, bd=0,
                                  font=("Microsoft YaHei", 11), relief="flat", wrap="word")
        self.trans_text.pack(fill="both", expand=True)
        self.trans_text.config(state="disabled")

        # 手动确认模式（④ 输出页关掉「译完自动发」）的操作条：
        # 译文框会变成可编辑，用户改完点「发送到聊天框」才真发；自动模式下全部置灰。
        # ⚠ 必须先 pack(side="bottom") 的版本行之前插入，否则会把版本行挤下去。
        bar = ttk.Frame(main)
        bar.pack(fill="x", pady=(0, 8))
        self.pending_tip_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.pending_tip_var,
                  style="Muted.TLabel").pack(side="left")
        self.send_now_btn = ttk.Button(bar, text="发送到聊天框", width=14,
                                       command=self._send_pending_manual,
                                       state="disabled")
        self.send_now_btn.pack(side="right", padx=(6, 0))
        self.discard_btn = ttk.Button(bar, text="丢弃", width=6,
                                      command=self._discard_pending,
                                      state="disabled")
        self.discard_btn.pack(side="right", padx=(6, 0))

        # ⑦ v1.84：右下角常驻版本标记（内测版）
        # ⚠ 必须先 pack(side="bottom") 占住底部，再让下面的日志框 expand 填剩余空间。
        # 反过来的话，日志框一长就会把这行挤到窗口外面（设置页按钮条踩过同一个坑）。
        # 用户报障时不用再问"你装的是哪个版本"，截图右下角就能看到。
        ver = ttk.Frame(main)
        ver.pack(side="bottom", fill="x", pady=(0, 8))
        ttk.Label(ver, text=APP_DISPLAY, style="Muted.TLabel").pack(side="right")

        # ⑧ 日志（最后 pack，吃掉剩下的全部高度）
        lf = ttk.LabelFrame(main, text=" 日志 ", padding=6)
        lf.pack(fill="both", expand=True, pady=(0, 6))
        self.log_text = tk.Text(lf, height=4, width=20, bg="#ffffff", fg=UI_FG, bd=0,
                                font=("Microsoft YaHei", 10), relief="flat", wrap="word")
        self.log_text.pack(fill="both", expand=True)
        self.log_text.config(state="disabled")

        # v1.37：Canvas 没有 padding 选项 → 给直接子控件补左右边距，
        # 保持原来 ttk.Frame(padding=(16,12)) 的观感
        for _w in main.pack_slaves():
            try:
                _w.pack_configure(padx=16)
            except Exception:
                pass

    def _wm_image_for(self, w, h):
        """按尺寸取（并缓存）水印图片，供设置窗口各页复用。"""
        from PIL import ImageTk
        cache = getattr(self, "_wm_cache", None)
        if cache is None:
            self._wm_cache = cache = {}
        key = (int(w), int(h))
        if key not in cache:
            cache[key] = ImageTk.PhotoImage(_make_watermark_image(w, h))
        return cache[key]

    def _paint_watermark(self, container, w=720, h=700):
        """给一个容器（设置窗口的 tab 页）铺底层水印（v1.40）。

        ttk.Frame 不能贴图，所以在里面放一个 tk.Label，`place` 铺满 + `lower()`
        压到最底层；子控件各自有自己的白底，水印会在它们的间隙里露出来。
        """
        try:
            img = self._wm_image_for(w, h)
            lbl = tk.Label(container, image=img, bd=0, highlightthickness=0)
            lbl.place(x=0, y=0, relwidth=1, relheight=1)
            lbl.lower()
            keep = getattr(self, "_wm_painted", None)
            if keep is None:
                self._wm_painted = keep = []
            keep.append(lbl)          # 留引用防 GC
            return lbl
        except Exception:
            return None

    def _redraw_watermark(self, _event=None):
        """按窗口大小重画底层水印（v1.37）。

        只画一次图、复用同一个 canvas item，窗口缩放时重建 —— 避免每次 Configure
        都堆一个图片对象（那会越拖越卡）。
        """
        try:
            c = getattr(self, "_wm_canvas", None)
            if c is None:
                return
            w, h = c.winfo_width(), c.winfo_height()
            if w < 80 or h < 80:
                return
            if (w, h) == getattr(self, "_wm_last_size", None):
                return
            self._wm_last_size = (w, h)
            from PIL import ImageTk
            img = _make_watermark_image(w, h)
            self._wm_img = ImageTk.PhotoImage(img)      # 必须留引用，否则被 GC
            if self._wm_item is None:
                self._wm_item = c.create_image(0, 0, anchor="nw", image=self._wm_img)
            else:
                c.itemconfigure(self._wm_item, image=self._wm_img)
            c.tag_lower(self._wm_item)                  # 压到最底层
        except Exception:
            pass

    def _test_translate_conn(self):
        """用当前设置真发一句短文本，把结果（或确切错误）显示出来（v1.39）。

        为什么需要它：豆包/方舟报 401「API key format is incorrect」、
        模型名还是占位符 `ep-xxxx`、余额不足……这些都只在日志里一闪而过，
        用户根本分不清是"程序坏了"还是"设置没填对"。
        """
        lbl = getattr(self, "_test_lbl", None)

        def show(txt, color=UI_MUT):
            try:
                if lbl is not None:
                    lbl.configure(text=txt, foreground=color)
            except Exception:
                pass

        provider = self.provider_var.get().strip()
        model = self.model_var.get().strip()
        key = self.api_key_var.get().strip()
        # 明显的占位符先拦下来（豆包模板默认就是 ep-xxxxxxxxxxxxxxxx）
        if model.startswith("ep-xxxx"):
            show("✗ 模型名还是占位符。豆包要填火山方舟控制台里「接入点」的 ID（ep-开头那串真值）", UI_WARN)
            return
        if not key:
            show("✗ 没填 API Key。到官网申请一个再粘进来", UI_WARN)
            return
        # 火山方舟的 Key 是 UUID 形式（不带 sk- 前缀）；粘了别家的 Key 会报
        # "The API key format is incorrect"，提前提醒一句
        if "豆包" in provider and key.startswith("sk-"):
            show("✗ 豆包(火山方舟)的 API Key 不是 sk- 开头（通常是一串 UUID）。"
                 "你可能粘成了 DeepSeek 的 Key", UI_WARN)
            return
        show("测试中…（最多 15 秒）")

        # ⚠️ Tk 变量必须在**主线程**取好再进线程：在子线程里调 .get() 会
        #    RuntimeError: main thread is not in main loop（本项目已踩过两次）
        base_url = self.base_url_var.get().strip()

        def work():
            from translator import LLMConfig, Translator, TranslationError
            try:
                tr = Translator(LLMConfig(base_url=base_url, api_key=key,
                                          model=model, fallback="AI 翻译"))
                out = tr.translate("你好", "中文", "英语")
                self._ui_queue.put(("test", (f"✓ 成功：{out[:60]}（{tr.last_elapsed:.1f}s）", UI_OK)))
            except TranslationError as e:
                self._ui_queue.put(("test", (f"✗ {str(e)[:200]}", UI_WARN)))
            except Exception as e:  # noqa: BLE001
                self._ui_queue.put(("test", (f"✗ 异常：{str(e)[:200]}", UI_WARN)))

        threading.Thread(target=work, daemon=True).start()

    # ---------------- 设置窗口 ----------------
    def _open_settings(self):
        win = tk.Toplevel(self.root)
        win.title("设置")
        win.geometry("760x920")
        win.configure(bg=UI_BG)
        nb = ttk.Notebook(win)
        # ⚠️ 必须先给底部按钮条占位（side="bottom"），再让 Notebook 填剩余空间。
        # 反过来（先 pack Notebook）时，tab 内容一多就会把按钮条整个挤出窗口 ——
        # v1.22 实测：VR tab 变长后「保存并应用」直接看不见了。
        bar = ttk.Frame(win)
        bar.pack(side="bottom", fill="x", padx=10, pady=(0, 10))
        ttk.Button(bar, text="恢复默认", command=self._reset_defaults).pack(side="left")
        ttk.Button(bar, text="关闭", command=win.destroy).pack(side="right")
        ttk.Button(bar, text="保存并应用", command=lambda: (self._save_config(),
                                                           self._apply_runtime(),
                                                           win.destroy())).pack(side="right", padx=6)
        # v1.82：导出诊断报告（生成在「保存并应用」左边）
        ttk.Button(bar, text="导出诊断报告", command=self._export_diag).pack(side="right", padx=6)
        nb.pack(fill="both", expand=True, padx=10, pady=10)

        # Tab: 识别参数
        # v1.52：「识别引擎」原来的两个单选已被删除 —— 它其实是**假开关**
        # （只有 _refresh_summary 读，不参与任何启动逻辑）。每条链路用哪个引擎
        # 统一在「② 链路」里选，Soniox 的 Key/代理/自带翻译也搬到那里共用一份。
        # ⚠ engine_var 变量本身保留（配置兼容 / 旧配置迁移要用）。
        t1 = ttk.Frame(nb, padding=12); nb.add(t1, text="① 识别")
        # v1.69：识别语言按链路拆成两个下拉 —— 旧版只有一个「讯飞语言」，
        # 「我说中文、对方说日语」时两条链路只能共用一个，必然有一边认错。
        _mlrow = ttk.Frame(t1); _mlrow.grid(row=0, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Label(_mlrow, text="麦克风识别语言（我说的）:").pack(side="left")
        self._mic_lang_cb = ttk.Combobox(_mlrow, textvariable=self.mic_lang_var,
                                         state="readonly", width=12, values=LANG_NAMES)
        self._mic_lang_cb.pack(side="left", padx=4)
        self._mic_lang_hint = ttk.Label(_mlrow, text="仅讯飞引擎生效", foreground=UI_MUT)
        self._mic_lang_hint.pack(side="left", padx=(6, 0))

        _slrow = ttk.Frame(t1); _slrow.grid(row=1, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Label(_slrow, text="扬声器识别语言（对方说的）:").pack(side="left")
        self._spk_lang_cb = ttk.Combobox(_slrow, textvariable=self.spk_lang_var,
                                         state="readonly", width=12, values=LANG_NAMES)
        self._spk_lang_cb.pack(side="left", padx=4)
        self._spk_lang_hint = ttk.Label(_slrow, text="仅讯飞引擎生效", foreground=UI_MUT)
        self._spk_lang_hint.pack(side="left", padx=(6, 0))

        # 指路：Soniox 的共用设置在 ② 页；上屏方式在 ⑤ 页，不在这里重复放
        # ⚠ 每行控制在 ~32 个汉字以内：设置窗固定 760 宽，超了会被右边裁掉（实测 881px 溢出）
        ttk.Label(t1, text="✓ 两条链路各选一种语言，互不影响\n"
                           "✓ 我中文、对方日语 → 分别选「普通话」「日语」\n"
                           "🌍 多国客户混说 → 该链路引擎改选 Soniox\n"
                           "↑ Soniox 的 Key / 代理 / 自带翻译，见「② 链路」页\n"
                           "↑ 「满即上屏 / 实时更新」上屏方式，见「⑤ VR 字幕」页",
                  foreground=UI_ACCENT, justify="left").grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(2, 4))
        ttk.Separator(t1, orient="horizontal").grid(row=3, column=0, columnspan=2, sticky="ew", pady=8)
        self._settings_row(t1, "静音阈值(RMS):", self.thr_var, 4)
        # 说明灰字（仿「最小时长」那行）：设置窗固定 760 宽，单行超 ~32 汉字会被右边裁掉，
        # 所以拆成两行放 column=2，每行的汉字数都压在 30 以内。
        ttk.Label(t1, text="低于此音量不开录（默认 200）。环境吵/键盘声多 → 调大\n"
                           "（600~1000）；说话轻或麦克风远 → 调小（150~300）",
                  foreground=UI_MUT, justify="left").grid(
            row=4, column=2, sticky="w", padx=(8, 0))
        self._settings_row(t1, "静音超时(s):", self.timeout_var, 5)
        self._settings_row(t1, "最小时长(s):", self.min_var, 6)
        ttk.Label(t1, text="低于这个时长的声音不会被识别——防噪声/音乐误触发；话说得太短也会被忽略",
                  foreground=UI_MUT).grid(row=6, column=2, sticky="w", padx=(8, 0))
        self._settings_row(t1, "最大时长(s):", self.max_var, 7)
        ttk.Label(t1, text="提示：阈值越高越不灵敏；超时越短越早切句。\n"
                           "Soniox 引擎由服务端自动断句，静音参数影响较小。",
                  foreground=UI_MUT).grid(row=8, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self._sync_engine_ui()

        # Tab: 链路（v1.29：这里只配「每条链路用哪个引擎」，目标语言统一在「③ 翻译」里按方向配）
        td = ttk.Frame(nb, padding=12); nb.add(td, text="② 链路")
        self._route_status_lbl = ttk.Label(td, text="", foreground=UI_ACCENT)
        self._route_status_lbl.grid(row=0, column=0, columnspan=4, sticky="w", pady=6)

        ttk.Label(td, text="麦克风链路（我说的话）:").grid(row=1, column=0, sticky="w", pady=(10, 4))
        ttk.Radiobutton(td, text="讯飞", variable=self.dual_mic_engine_var,
                        value="xunfei",
                        command=self._on_engine_change).grid(row=1, column=1, sticky="w", pady=(10, 4))
        ttk.Radiobutton(td, text="Soniox（自动识别语种）", variable=self.dual_mic_engine_var,
                        value="soniox",
                        command=self._on_engine_change).grid(row=1, column=2, sticky="w", pady=(10, 4))
        # v1.69：这条链路当前到底按什么语言认字（在 ① 页选，这里只显示结果）
        self._mic_lang_lbl_d = ttk.Label(td, text="", foreground=UI_ACCENT)
        self._mic_lang_lbl_d.grid(row=1, column=3, sticky="w", padx=(10, 0), pady=(10, 4))

        ttk.Label(td, text="扬声器链路（对方说的话）:").grid(row=2, column=0, sticky="w", pady=(10, 4))
        ttk.Radiobutton(td, text="讯飞", variable=self.dual_spk_engine_var,
                        value="xunfei",
                        command=self._on_engine_change).grid(row=2, column=1, sticky="w", pady=(10, 4))
        ttk.Radiobutton(td, text="Soniox（自动识别语种）", variable=self.dual_spk_engine_var,
                        value="soniox",
                        command=self._on_engine_change).grid(row=2, column=2, sticky="w", pady=(10, 4))
        self._spk_lang_lbl_d = ttk.Label(td, text="", foreground=UI_ACCENT)
        self._spk_lang_lbl_d.grid(row=2, column=3, sticky="w", padx=(10, 0), pady=(10, 4))

        # v1.52：Soniox 的共用设置搬到这里（原来在 ① 页，和「每条链路用哪个引擎」割裂，
        # 用户看不出「选 Soniox」和「填 Key」的关系）。两条链路共用同一把 Key。
        _so = ttk.LabelFrame(td, text="Soniox 设置（两条链路共用）", padding=10)
        _so.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(14, 0))
        self._soniox_key_lbl_d, self._soniox_key_entry_d = self._settings_row(
            _so, "Soniox API Key:", self.soniox_key_var, 0, width=36, show="*")
        self._soniox_proxy_lbl_d, self._soniox_proxy_entry_d = self._settings_row(
            _so, "Soniox 代理:", self.soniox_proxy_var, 1, width=36)
        self._soniox_tr_chk_d = ttk.Checkbutton(
            _so, text="用 Soniox 自带翻译（不勾＝由本程序翻译，推荐）",
            variable=self.soniox_translate_var)
        self._soniox_tr_chk_d.grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(_so, text="⚠ 两条链路共用同一把 Key（只在这里填一次）",
                  foreground=UI_MUT, justify="left").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))

        # 不加 wraplength：标签按自然宽度请求，grid 会把列撑到能放下整行
        #（设了 wraplength 反而会在窄列里二次折行，实测排版很难看）
        # ⚠ 手动换行，每行 ≤ ~32 汉字，否则超出 760 宽的设置窗被裁掉
        ttk.Label(td, text="· 引擎在这里选；「认什么语言」在「① 识别」里选，两边可不同\n"
                           "· 对方说多国语言（外国客户）→ 扬声器链路选 Soniox，自动识别\n"
                           "· 翻成什么语言在「③ 翻译」里配",
                  foreground=UI_MUT, justify="left").grid(
            row=4, column=0, columnspan=4, sticky="w", pady=(14, 0))
        self._sync_engine_ui()
        self._refresh_route_status()

        # Tab: LLM 翻译
        t2 = ttk.Frame(nb, padding=12); nb.add(t2, text="③ 翻译")
        ttk.Label(t2, text="服务商模板:").grid(row=0, column=0, sticky="w", pady=5)
        prov = ttk.Combobox(t2, textvariable=self.provider_var, state="readonly", width=26,
                            values=list(PROVIDER_TEMPLATES.keys()))
        prov.grid(row=0, column=1, sticky="w", pady=5)
        prov.bind("<<ComboboxSelected>>", self._on_provider_selected)
        self._settings_row(t2, "Base URL:", self.base_url_var, 1, width=40)
        self._settings_row(t2, "API Key:", self.api_key_var, 2, width=40, show="*")
        _mrow = self._settings_row(t2, "模型名:", self.model_var, 3, width=40)
        # v1.39：一键测试连接，直接告诉你卡在哪（Key 格式 / 模型名 / 余额 / 网络）
        _mbtn = ttk.Frame(t2)
        _mbtn.grid(row=4, column=1, sticky="w")
        ttk.Button(_mbtn, text="测试连接", command=self._test_translate_conn).pack(side="left")
        self._test_lbl = ttk.Label(t2, text="", justify="left", wraplength=640)
        self._test_lbl.grid(row=5, column=0, columnspan=2, sticky="w", pady=(2, 4))
        # v1.34：主服务失败时的免费兜底（不需 Key）
        ttk.Label(t2, text="翻译引擎:").grid(row=6, column=0, sticky="w", pady=5)
        _fb = ttk.Frame(t2); _fb.grid(row=6, column=1, sticky="w", pady=5)
        ttk.Combobox(_fb, textvariable=self.fallback_var, state="readonly", width=22,
                     values=translator.FREE_FALLBACK_MODES).pack(side="left")
        ttk.Checkbutton(_fb, text="启用翻译（不勾＝只显示识别原文）",
                        variable=self.translate_var).pack(side="left", padx=(16, 0))
        ttk.Label(t2, text=("AI 翻译 = 用上面的服务商（质量最好，收费）；"
                            "MyMemory / Google = 免 Key 免费，质量一般（国内用 MyMemory，Google 需代理）。"),
                  foreground=UI_MUT, justify="left").grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(0, 4))
        # （旧的「源语言 / 自定义源语言名」两行已并入下面的「① 我说的话」）
        # ── v1.29：按「谁说的话 → 翻给谁看」组织，取代源语言/目标语言术语 ──
        def _sep(row, text):
            # 只放分组标题；不要同时塞 Separator 到同一格，否则两者会叠在一起
            ttk.Label(t2, text=text, font=("Microsoft YaHei", 10, "bold")).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=(12, 2))

        _sep(8, "① 我说的话")
        ttk.Label(t2, text="我说的语言:").grid(row=9, column=0, sticky="w", pady=4)
        self._src_cb_s = ttk.Combobox(t2, textvariable=self.src_var, state="readonly",
                                      width=14, values=SOURCE_LANGUAGE_OPTIONS)
        self._src_cb_s.grid(row=9, column=1, sticky="w", pady=4)
        self._src_cb_s.bind("<<ComboboxSelected>>", self._on_src_selected)
        ttk.Label(t2, text="翻成:").grid(row=10, column=0, sticky="w", pady=4)
        _r6 = ttk.Frame(t2); _r6.grid(row=10, column=1, sticky="w", pady=4)
        self._tgt_cb_s = ttk.Combobox(_r6, textvariable=self.my_tgt_var, state="readonly",
                                      width=12, values=TARGET_LANGUAGE_OPTIONS)
        self._tgt_cb_s.pack(side="left")
        ttk.Label(_r6, text="  再加一种:").pack(side="left")
        self._tgt2_cb_s = ttk.Combobox(_r6, textvariable=self.my_tgt2_var, state="readonly",
                                       width=16, values=TGT2_OPTIONS)
        self._tgt2_cb_s.pack(side="left", padx=(4, 0))

        _sep(11, "② 对方说的话")
        ttk.Label(t2, text="我听到的语言:").grid(row=12, column=0, sticky="w", pady=4)
        self._their_src_lbl = ttk.Label(t2, text="", foreground=UI_MUT)
        self._their_src_lbl.grid(row=12, column=1, sticky="w", pady=4)
        ttk.Label(t2, text="翻成:").grid(row=13, column=0, sticky="w", pady=4)
        _r9 = ttk.Frame(t2); _r9.grid(row=13, column=1, sticky="w", pady=4)
        self._their_tgt_cb_s = ttk.Combobox(_r9, textvariable=self.their_tgt_var,
                                            state="readonly", width=12,
                                            values=TARGET_LANGUAGE_OPTIONS)
        self._their_tgt_cb_s.pack(side="left")
        ttk.Label(_r9, text="  再加一种:").pack(side="left")
        self._their_tgt2_cb_s = ttk.Combobox(_r9, textvariable=self.their_tgt2_var,
                                             state="readonly", width=16, values=TGT2_OPTIONS)
        self._their_tgt2_cb_s.pack(side="left", padx=(4, 0))

        ttk.Label(t2, text="自定义语言名:").grid(row=14, column=0, sticky="w", pady=4)
        self._custom_tgt_entry_s = ttk.Entry(t2, textvariable=self.custom_tgt_var, width=24)
        self._custom_tgt_entry_s.grid(row=14, column=1, sticky="w", pady=4)
        self._resolved_lbl = ttk.Label(t2, text="", foreground=UI_ACCENT,
                                       font=("Microsoft YaHei", 9), wraplength=520,
                                       justify="left")
        self._resolved_lbl.grid(row=15, column=0, columnspan=2, sticky="w", padx=(0, 0))

        _sep(16, "③ 多人多语种（可选）")
        self._room_chk = ttk.Checkbutton(
            t2, text="开启：房间里出现几种语言就翻成几种（英国人+日本人 → 英语的话也翻日语）",
            variable=self._room_on_var, command=self._on_room_toggle)
        self._room_chk.grid(row=17, column=0, columnspan=2, sticky="w", pady=(0, 4))
        _r14 = ttk.Frame(t2); _r14.grid(row=18, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Label(_r14, text="每句最多翻").pack(side="left")
        ttk.Spinbox(_r14, from_=1, to=4, width=4,
                    textvariable=self.room_max_var).pack(side="left", padx=4)
        ttk.Label(_r14, text="种").pack(side="left")
        ttk.Button(_r14, text="清空房间语言", command=self._room_clear).pack(side="left", padx=(12, 0))
        self._room_label = ttk.Label(t2, text="当前房间语言：", foreground=UI_ACCENT)
        self._room_label.grid(row=19, column=0, columnspan=2, sticky="w", pady=(2, 0))

        self._sync_auto_ui()
        ttk.Label(t2, text=(
                            "「① 我说的话」＝把你说的翻成别人能懂的语言；「② 对方说的话」＝把对方说的翻成你能懂的语言。\n"
                            "单选一个监听对象时只用对应那一条；两个都勾时两条各按上面的设置跑。\n"
                            "语言列表里没有的（如葡萄牙语）就任选「自定义」，再在「自定义语言名」里填名字。"),
                  foreground=UI_MUT, wraplength=560, justify="left").grid(
            row=20, column=0, columnspan=2, sticky="w", pady=(10, 0))

        self._on_multi_mode_change()


        # Tab: OSC
        t3 = ttk.Frame(nb, padding=12); nb.add(t3, text="④ 输出")
        r = 0
        ttk.Checkbutton(t3, text="启用 OSC 输出", variable=self.osc_enable_var).grid(row=r, column=0, columnspan=2, sticky="w", pady=4); r += 1
        ttk.Checkbutton(t3, text="VRChat 原生 ChatBox", variable=self.chatbox_var).grid(row=r, column=0, columnspan=2, sticky="w", pady=4); r += 1
        ttk.Checkbutton(
            t3, text="把「扬声器」听到的内容也发到聊天框（默认关；开着=你听到的话会被当成你说的话发出去，慎用）",
            variable=self.spk_to_osc_var).grid(
            row=r, column=0, columnspan=2, sticky="w", pady=4); r += 1
        # 译完自动发 / 手动确认（默认开 = 保持「译完立刻发」的老行为）
        ttk.Checkbutton(
            t3, text="翻译完成后自动发送到聊天框（不勾＝先停在界面上，确认后再手动发）",
            variable=self.auto_send_var).grid(
            row=r, column=0, columnspan=2, sticky="w", pady=(8, 2)); r += 1
        ttk.Label(t3, text="勾上＝沿用老行为（译完立刻发进聊天框）；\n"
                           "不勾＝结果先停在主界面，改完点「发送到聊天框」才发。",
                  foreground=UI_MUT, justify="left").grid(
            row=r, column=0, columnspan=2, sticky="w", pady=(0, 4)); r += 1
        self._settings_row(t3, "ChatBox 端口:", self.chatbox_port_var, r, width=12); r += 1
        self._settings_row(t3, "ChatBox 字数上限:", self.chatbox_max_var, r, width=12); r += 1
        # v1.36：闭麦暂停
        ttk.Checkbutton(t3, text="闭麦时暂停翻译（读取 VRChat 的静音状态）",
                        variable=self.mute_pause_var).grid(
            row=r, column=0, columnspan=2, sticky="w", pady=(8, 2)); r += 1
        self._settings_row(t3, "静音监听端口:", self.mute_port_var, r, width=12); r += 1
        ttk.Label(t3, text="默认 9001（VRChat 把头像参数发到这个端口）。闭麦后整条麦克风链路暂停，\n"
                           "不识别、不翻译、不发 ChatBox；开麦自动恢复。",
                  foreground=UI_MUT, justify="left").grid(
            row=r, column=0, columnspan=2, sticky="w", pady=(0, 4)); r += 1
        ttk.Checkbutton(t3, text="翻译期间显示「正在输入」", variable=self.typing_var).grid(row=r, column=0, columnspan=2, sticky="w", pady=4); r += 1
        ttk.Checkbutton(t3, text="AI_Talk", variable=self.aitalk_var).grid(row=r, column=0, columnspan=2, sticky="w", pady=4); r += 1
        self._settings_row(t3, "AI_Talk 端口:", self.aitalk_port_var, r, width=12); r += 1
        self._settings_row(t3, "说话人名字:", self.speaker_var, r, width=20); r += 1
        ttk.Label(t3, text=("VRChat 官方上限：144 字符 / 9 行（超了客户端直接丢弃）。\n"
                            "本程序默认 140 留余量；超长时优先保留译文，宁可丢掉中文原文。\n"
                            "AI_Talk 无此限制。"),
                  foreground=UI_MUT, wraplength=480, justify="left").grid(
            row=r, column=0, columnspan=2, sticky="w", pady=(10, 0))

        # Tab: VR 头显字幕
        t4 = ttk.Frame(nb, padding=12); nb.add(t4, text="⑤ VR 字幕")
        ttk.Checkbutton(t4, text="启用 VR 头显字幕（SteamVR Overlay）",
                        variable=self.vr_enable_var, command=self._on_vr_toggle).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Label(t4, text="我说的话显示:").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Combobox(t4, textvariable=self.vr_mic_show_var, state="readonly", width=14,
                     values=VR_SHOW_MODES).grid(row=1, column=1, sticky="w", pady=5)
        ttk.Label(t4, text="对方说的话显示:").grid(row=2, column=0, sticky="w", pady=5)
        ttk.Combobox(t4, textvariable=self.vr_spk_show_var, state="readonly", width=14,
                     values=VR_SHOW_MODES).grid(row=2, column=1, sticky="w", pady=5)
        ttk.Label(t4, text="每条字幕字数上限:").grid(row=3, column=0, sticky="w", pady=5)
        _mc = ttk.Frame(t4); _mc.grid(row=3, column=1, sticky="w", pady=5)
        ttk.Combobox(_mc, textvariable=self.vr_max_chars_var, state="readonly", width=8,
                     values=("200", "250", "300", "400", "500")).pack(side="left")
        ttk.Label(_mc, text="字").pack(side="left", padx=(6, 0))
        # v1.34.1：这一项只对 Soniox 生效，标题必须写出来，否则用户根本找不到
        ttk.Label(t4, text="Soniox 上屏方式:").grid(row=4, column=0, sticky="w", pady=5)
        _fm = ttk.Frame(t4); _fm.grid(row=4, column=1, sticky="w", pady=5)
        ttk.Combobox(_fm, textvariable=self.vr_flush_mode_var, state="readonly", width=10,
                     values=VR_FLUSH_MODES).pack(side="left")
        # 两个选项的含义**常驻显示**（不再只显示当前选中的那条），一眼能对比
        self._flush_hint = ttk.Label(t4, text="", foreground=UI_MUT, justify="left",
                                     wraplength=660)
        self._flush_hint.grid(row=5, column=0, columnspan=2, sticky="w", pady=(0, 2))
        # 选择一变就重画 ▶ 标记（v1.34.1 曾漏掉这一句，导致箭头不动）
        try:
            self.vr_flush_mode_var.trace_add("write", lambda *_: self._sync_flush_hint())
        except Exception:
            pass
        self._sync_flush_hint()
        # v1.35：长句自动翻页
        ttk.Label(t4, text="长句自动翻页:").grid(row=6, column=0, sticky="w", pady=5)
        _pg = ttk.Frame(t4); _pg.grid(row=6, column=1, sticky="w", pady=5)
        ttk.Label(_pg, text="每").pack(side="left")
        # v1.45：用户要求「自主控制翻页时长」→ state 由 readonly 改 normal
        # （可自由输入，同时保留下拉候选值方便快速选）；取值钳制在 _apply_page_settings()
        ttk.Combobox(_pg, textvariable=self.vr_page_chars_var, state="normal", width=5,
                     values=("144", "200", "300")).pack(side="left", padx=3)
        ttk.Label(_pg, text="字一页，每").pack(side="left")
        ttk.Combobox(_pg, textvariable=self.vr_page_secs_var, state="normal", width=4,
                     values=("3", "5", "8", "10")).pack(side="left", padx=3)
        # v1.45：说明文字变长后单行会超出 760px 窗口（实测右边界到 1041 > 999），
        # 用显式换行 + wraplength 在本行内折成两行（自动折行会把「1~60」拆成「1~6 / 0」，
        # 所以这里手动控制断点）。绝不改其它行的 row 号，避免踩重叠坑。
        ttk.Label(_pg, text="秒翻下一页\n（可自己填，1~60 秒）",
                  wraplength=300, justify="left").pack(side="left", padx=(0, 0))
        ttk.Label(t4, text="双语上下顺序:").grid(row=7, column=0, sticky="w", pady=5)
        ttk.Combobox(t4, textvariable=self.bilingual_order_var, state="readonly", width=14,
                     values=osc_out.BILINGUAL_ORDERS).grid(row=7, column=1, sticky="w", pady=5)

        ttk.Label(t4, text="字幕宽度(米):").grid(row=8, column=0, sticky="w", pady=5)
        ttk.Entry(t4, textvariable=self.vr_width_var, width=12).grid(row=8, column=1, sticky="w")
        ttk.Label(t4, text="距离(米):").grid(row=9, column=0, sticky="w", pady=5)
        ttk.Entry(t4, textvariable=self.vr_dist_var, width=12).grid(row=9, column=1, sticky="w")
        ttk.Label(t4, text="整体不透明度(0-1):").grid(row=10, column=0, sticky="w", pady=5)
        ttk.Entry(t4, textvariable=self.vr_opacity_var, width=12).grid(row=10, column=1, sticky="w")

        ttk.Checkbutton(t4, text="上下分离显示（双面板）— 头显里字幕异常时可取消勾选退回单面板",
                        variable=self.vr_split_var).grid(
            row=11, column=0, columnspan=2, sticky="w", pady=(8, 4))

        ttk.Button(t4, text="打开「字幕外观」窗口（颜色 / 字号 / 透明度 / 高度 / 保留句数 · 实时预览）",
                   command=self._open_vr_style_editor).grid(
            row=12, column=0, columnspan=2, sticky="w", pady=(10, 6))

        ttk.Label(t4, text=(
                            "上面三项是「基本尺寸」；其余外观项（字号、文字/底板不透明度、\n"
                            "上下高度、颜色、保留句数）都在「字幕外观」窗口里调。\n"
                            "那个窗口带实时预览，改完点「保存并立即应用」即可在头显看到。"),
                  foreground=UI_MUT, wraplength=520, justify="left").grid(
            row=13, column=0, columnspan=2, sticky="w", pady=(4, 0))


        # v1.40：给设置窗口的每个页都铺上底层水印（和主窗口一致）
        for _tid in nb.tabs():
            try:
                self._paint_watermark(nb.nametowidget(_tid), 700, 720)
            except Exception:
                pass

        # 底部按钮条已在函数开头创建（必须先占位，否则会被 tab 内容挤出窗口）

    def _settings_row(self, parent, label, var, row, width=16, show=None, combo=None):
        """生成一行「标签 + 输入控件」，返回 (label控件, 输入控件) 供联动使用。"""
        lbl = ttk.Label(parent, text=label)
        lbl.grid(row=row, column=0, sticky="w", pady=5)
        if combo is not None:
            w = ttk.Combobox(parent, textvariable=var, state="readonly", width=width,
                             values=combo)
        else:
            w = ttk.Entry(parent, textvariable=var, width=width)
            if show:
                w.config(show=show)
        w.grid(row=row, column=1, sticky="w", pady=5)
        return lbl, w

    # ================= 字幕外观 DIY（v1.21） =================
    def _open_vr_style_editor(self):
        """独立的外观编辑窗口：左边拖滑块/选颜色，右边立刻出预览图。

        预览用的是**真正的渲染函数**（`VROverlayManager._compose_zone_image`），
        不是一个仿造的示意图 —— 你在窗口里看到的换行、字号、配色、透明底板，
        就是头显里会出现的样子。唯一看不到的是「高度」，那个用下方侧视示意图表示。
        """
        exist = getattr(self, "_vr_style_win", None)
        if exist is not None:
            try:
                exist.deiconify(); exist.lift(); exist.focus_force()
                return
            except Exception:
                pass
                self._vr_style_win = None

        BG, FG, ACC, MUT = UI_BG, UI_FG, UI_ACCENT, UI_MUT
        win = tk.Toplevel(self.root)
        self._vr_style_win = win
        win.title("字幕外观 — 拖着调，右边立刻能看")
        win.geometry("1020x980")
        win.minsize(940, 700)
        win.configure(bg=BG)
        win.protocol("WM_DELETE_WINDOW", self._close_vr_style_editor)

        left = tk.Frame(win, bg=BG)
        left.pack(side="left", fill="y", padx=(16, 6), pady=12)
        right = tk.Frame(win, bg=BG)
        right.pack(side="left", fill="both", expand=True, padx=(6, 16), pady=12)

        row = [0]           # 用递增行号，保证「说明文字」紧跟在它解释的那个控件下方

        def _head(text):
            tk.Label(left, text=text, bg=BG, fg=ACC, anchor="w",
                     font=("Microsoft YaHei", 11, "bold")).grid(
                row=row[0], column=0, columnspan=2, sticky="w", pady=(10, 3))
            row[0] += 1

        def _scale(label, var, frm, to, res, note=""):
            r = row[0]
            tk.Label(left, text=label, bg=BG, fg=FG, anchor="w",
                     font=("Microsoft YaHei", 10)).grid(row=r, column=0, sticky="w", pady=1)
            s = tk.Scale(left, variable=var, from_=frm, to=to, resolution=res,
                         orient="horizontal", length=250, showvalue=True,
                         bg=BG, fg=FG, troughcolor="#eaeef2", activebackground=ACC,
                         highlightthickness=0, bd=0, sliderrelief="flat",
                         font=("Consolas", 9),
                         command=lambda _v: self._refresh_vr_preview())
            s.grid(row=r, column=1, sticky="w", pady=1)
            row[0] = r + 1
            if note:
                tk.Label(left, text="    " + note, bg=BG, fg=MUT, anchor="w",
                         justify="left", wraplength=380,
                         font=("Microsoft YaHei", 8)).grid(
                    row=row[0], column=0, columnspan=2, sticky="w")
                row[0] += 1
            return s

        def _color_row(label, var):
            r = row[0]
            tk.Label(left, text=label, bg=BG, fg=FG, anchor="w",
                     font=("Microsoft YaHei", 10)).grid(row=r, column=0, sticky="w", pady=4)
            box = tk.Frame(left, bg=BG)
            box.grid(row=r, column=1, sticky="w", pady=4)
            sw = tk.Label(box, text="    ", bg=var.get() or "#000000",
                          relief="solid", bd=1, width=3)
            sw.pack(side="left", padx=(0, 6))

            def _sync_swatch(*_a):
                c = (var.get() or "").strip()
                if re.match(r"^#[0-9A-Fa-f]{6}$", c):
                    sw.config(bg=c)
                self._refresh_vr_preview()

            def _pick():
                try:
                    rgb, hexs = colorchooser.askcolor(color=var.get() or "#ffffff",
                                                      parent=win, title="选择颜色")
                except Exception:
                    return
                if hexs:
                    var.set(hexs)
                    _sync_swatch()

            ent = ttk.Entry(box, textvariable=var, width=9)
            ent.pack(side="left")
            ent.bind("<KeyRelease>", lambda _e: _sync_swatch())
            ttk.Button(box, text="选色", width=6, command=_pick).pack(side="left", padx=(6, 0))
            row[0] = r + 1
            return sw

        _head("⓪ 双语：谁在上面")
        _r0 = row[0]
        tk.Label(left, text="上下顺序", bg=BG, fg=FG, anchor="w",
                 font=("Microsoft YaHei", 10)).grid(row=_r0, column=0, sticky="w", pady=2)
        _bo = ttk.Combobox(left, textvariable=self.bilingual_order_var, state="readonly",
                           width=12, values=osc_out.BILINGUAL_ORDERS)
        _bo.grid(row=_r0, column=1, sticky="w", pady=2)
        _bo.bind("<<ComboboxSelected>>", lambda _e: self._refresh_vr_preview())
        row[0] = _r0 + 1
        tk.Label(left, text="    「双语」模式下两行谁在前；原文/译文各占一行",
                 bg=BG, fg=MUT, anchor="w", font=("Microsoft YaHei", 8)).grid(
            row=row[0], column=0, columnspan=2, sticky="w")
        row[0] += 1

        _head("① 位置（单位：米，正 = 视线之上）")
        _scale("「我」的高度", self.vr_top_vert_var, -0.60, 0.80, 0.01,
               note="改完要「停止监听 → 重新开始」才会移动")
        _scale("「对方」的高度", self.vr_bot_vert_var, -0.80, 0.60, 0.01)
        _scale("单面板整体高度", self.vr_vert_var, -0.80, 0.60, 0.01,
               note="仅单面板 / 单链路时生效")

        _head("② 字的大小与浓淡")
        _scale("字号（像素）", self.vr_font_var, 14, 96, 1,
               note="装不下时自动降到 75% / 62%，不会切字")
        _scale("文字不透明度", self.vr_textalpha_var, 0.0, 1.0, 0.05,
               note="0 = 字全透明   1 = 完全不透明")
        _scale("背景底板不透明度", self.vr_bgalpha_var, 0.0, 1.0, 0.05,
               note="0 = 只有字浮空   越大底板越明显")
        _scale("每区保留几句历史", self.vr_history_var, 0, 5, 1,
               note="0 = 只显示当前这句，不留旧的")

        _head("③ 颜色")
        self._vr_sw_trans = _color_row("「我」/ 译文 颜色", self.vr_trans_color_var)
        self._vr_sw_orig = _color_row("「对方」/ 原文 颜色", self.vr_orig_color_var)
        self._vr_sw_bg = _color_row("背景底板颜色", self.vr_bg_color_var)

        btns = tk.Frame(left, bg=BG)
        btns.grid(row=row[0], column=0, columnspan=2, sticky="w", pady=(18, 0))
        ttk.Button(btns, text="恢复默认外观", command=self._reset_vr_style).pack(side="left")
        ttk.Button(btns, text="关闭", command=self._close_vr_style_editor).pack(
            side="left", padx=(10, 0))
        # v1.27：这里也要有保存按钮，之前只能靠外层设置页的「保存并应用」
        ttk.Button(btns, text="💾 保存并立即应用", command=self._vr_style_save).pack(
            side="left", padx=(10, 0))
        self._vr_save_lbl = tk.Label(left, text="", bg=BG, fg=UI_ACCENT, anchor="w",
                                     justify="left", wraplength=380,
                                     font=("Microsoft YaHei", 9))
        self._vr_save_lbl.grid(row=row[0] + 1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self._vr_style_open_cfg = dict(self._vr_config())

        # ---------------- 右侧：预览 ----------------
        tk.Label(right, text="头显里长这样（棋盘格 = 透明）", bg=BG, fg=ACC,
                 font=("Microsoft YaHei", 11, "bold")).pack(anchor="w")
        holder = {}
        for key, cap in (("top", "上区 —— 我"), ("bottom", "下区 —— 对方")):
            tk.Label(right, text=cap, bg=BG, fg=MUT, anchor="w",
                     font=("Microsoft YaHei", 9)).pack(anchor="w", pady=(8, 2))
            lb = tk.Label(right, bg=UI_BG2, bd=1, relief="solid", anchor="center",
                          text="生成中…", fg=MUT, font=("Microsoft YaHei", 9))
            lb.pack(anchor="w", fill="x", pady=1)
            holder[key] = lb
        self._vr_preview_holder = holder
        self._vr_preview_imgs = {}

        tk.Label(right, text="侧视示意：字幕在你眼睛的什么高度", bg=BG, fg=ACC,
                 font=("Microsoft YaHei", 11, "bold")).pack(anchor="w", pady=(14, 4))
        cv = tk.Canvas(right, height=150, bg="#ffffff", highlightthickness=0)
        cv.pack(fill="x")
        self._vr_schem_canvas = cv
        tk.Label(right, text="灰色虚线 = 你的视线水平（0 米）；字幕是跟着头一起动的",
                 bg=BG, fg=MUT, font=("Microsoft YaHei", 8)).pack(anchor="w", pady=(3, 0))

        self._refresh_vr_preview()

    def _vr_style_save(self):
        """外观窗口里的「保存并立即应用」：落盘 + 推到头显 + 反馈结果。"""
        try:
            self._save_config()
            self._apply_runtime()
            cur = self._vr_config()
            old = getattr(self, "_vr_style_open_cfg", None) or {}
            moved = []
            for k, name in (("top_vertical", "「我」的高度"),
                            ("bottom_vertical", "「对方」的高度"),
                            ("vertical", "单面板高度")):
                try:
                    if abs(float(cur.get(k, 0)) - float(old.get(k, 0))) > 1e-6:
                        moved.append(name)
                except Exception:
                    pass
            if self._vr is None or not self._vr.is_active:
                msg = "✅ 已保存。VR 字幕还没启动，点「开始监听」后按这些设置生效"
            elif moved:
                msg = ("✅ 已保存并应用到磁盘；字号/颜色/透明度已经变了。\n"
                       "位置（%s）也试过热更新，若没动就停止监听再重新开始" % "、".join(moved))
            else:
                msg = "✅ 已保存，头显里的字幕已按新样式重画"
            lbl = getattr(self, "_vr_save_lbl", None)
            if lbl is not None:
                lbl.configure(text=msg)
            self._log(msg.replace("\n", " ") + "\n")
        except Exception as e:  # noqa: BLE001
            lbl = getattr(self, "_vr_save_lbl", None)
            if lbl is not None:
                lbl.configure(text="❌ 保存失败：%s" % e, fg="#cf222e")

    def _close_vr_style_editor(self):
        win = getattr(self, "_vr_style_win", None)
        self._vr_style_win = None
        self._vr_preview_holder = None
        self._vr_schem_canvas = None
        try:
            if win is not None:
                win.destroy()
        except Exception:
            pass

    def _reset_vr_style(self):
        """只重置外观相关项，不动音频/翻译配置。"""
        try:
            self.vr_top_vert_var.set("0.40")
            self.vr_bot_vert_var.set("-0.30")
            self.vr_font_var.set("34")
            self.vr_textalpha_var.set("1.0")
            self.vr_bgalpha_var.set("0.0")
            self.vr_history_var.set("2")
            self.vr_trans_color_var.set("#89DCEB")
            self.vr_orig_color_var.set("#A6E3A1")
            self.vr_bg_color_var.set("#000000")
            for sw, var in ((getattr(self, "_vr_sw_trans", None), self.vr_trans_color_var),
                            (getattr(self, "_vr_sw_orig", None), self.vr_orig_color_var),
                            (getattr(self, "_vr_sw_bg", None), self.vr_bg_color_var)):
                if sw is not None:
                    sw.config(bg=var.get())
        except Exception:
            pass
        self._refresh_vr_preview()

    def _refresh_vr_preview(self, *_):
        """防抖：滑块快速拖动时只在停下来 120ms 后渲染一次。"""
        if getattr(self, "_vr_style_win", None) is None:
            return
        job = getattr(self, "_vr_preview_job", None)
        if job:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        self._vr_preview_job = self.root.after(120, self._render_vr_preview_now)

    @staticmethod
    def _checker_backdrop(w, h):
        """透明区域用棋盘格表示，这样能直观看出底板透明到什么程度。"""
        from PIL import Image as _I, ImageDraw as _D
        img = _I.new("RGB", (max(1, w), max(1, h)), (38, 38, 46))
        d = _D.Draw(img)
        step = 12
        for y in range(0, max(1, h), step):
            for x in range(0, max(1, w), step):
                if ((x // step) + (y // step)) % 2 == 0:
                    d.rectangle([x, y, x + step - 1, y + step - 1], fill=(50, 50, 60))
        return img

    def _pil_to_photo(self, img, max_w=620):
        """裁到内容 + 贴棋盘底 + 等比缩放，转成 Tk 能显示的 PhotoImage。"""
        from PIL import Image as _I
        import base64
        import io as _io
        bbox = img.getbbox()
        if bbox:
            pad = 14
            box = (max(0, bbox[0] - pad), max(0, bbox[1] - pad),
                   min(img.width, bbox[2] + pad), min(img.height, bbox[3] + pad))
            if box[2] > box[0] and box[3] > box[1]:
                img = img.crop(box)
        if img.width > max_w:
            r = max_w / float(img.width)
            resample = getattr(_I, "LANCZOS", 1)
            img = img.resize((max_w, max(1, int(img.height * r))), resample)
        bg = self._checker_backdrop(img.width, img.height)
        bg.paste(img, (0, 0), img)
        # 优先 ImageTk（Pillow 官方通道，打包后最稳）；失败再退回 Tk 原生 PNG 解码
        try:
            from PIL import ImageTk
            return ImageTk.PhotoImage(bg)
        except Exception:
            buf = _io.BytesIO()
            bg.save(buf, format="PNG")
            return tk.PhotoImage(data=base64.b64encode(buf.getvalue()).decode("ascii"))

    def _render_vr_preview_now(self):
        self._vr_preview_job = None
        holder = getattr(self, "_vr_preview_holder", None)
        if not holder:
            return
        try:
            cfg = self._vr_config()
            m = VROverlayManager(config=cfg, logger=lambda _m: None)
            samples = (
                ("top", "我", ["こんにちは、はじめまして。", "你好，初次见面。"], m._trans_rgba),
                ("bottom", "对方", ["英語は話せますか？", "你会说英语吗？"], m._orig_rgba),
            )
            # v1.22：预览必须跟着「双语顺序」变，否则用户切了开关却看不到差别
            trans_first = (self.bilingual_order_var.get().strip()
                           == osc_out.BILINGUAL_ORDER_TRANS_FIRST)
            for key, title, lines, color in samples:
                if trans_first:
                    lines = [lines[1], lines[0]]     # 原文在前 → 换成译文在前
                img = m._compose_zone_image(title, lines, color)
                photo = self._pil_to_photo(img)
                self._vr_preview_imgs[key] = photo      # 必须留引用，否则被 GC 掉变空白
                holder[key].configure(image=photo, text="", fg=UI_FG)
        except Exception as e:  # noqa: BLE001
            for lb in holder.values():
                lb.configure(image="", text="预览生成失败：%s" % e, fg="#cf222e")
        self._draw_vr_schematic()

    def _draw_vr_schematic(self):
        cv = getattr(self, "_vr_schem_canvas", None)
        if cv is None:
            return
        try:
            cv.delete("all")
            W = max(240, cv.winfo_width())
            H = int(cv["height"])
            mid = H // 2
            cv.create_line(0, mid, W, mid, fill="#c9d1d9", dash=(4, 4))
            k = (H / 2.0 - 18) / 0.80          # 露出 ±0.80m 的范围
            try:
                top = float(self.vr_top_vert_var.get())
                bot = float(self.vr_bot_vert_var.get())
            except Exception:
                pass
                top, bot = 0.40, -0.30
            for label, val, color in (("我", top, self.vr_trans_color_var.get()),
                                      ("对方", bot, self.vr_orig_color_var.get())):
                y = max(13, min(H - 13, mid - val * k))
                col = color if re.match(r"^#[0-9A-Fa-f]{6}$", color or "") else UI_FG
                cv.create_rectangle(96, y - 11, W - 78, y + 11,
                                    outline=col, width=2, fill="#eaeef2")
                cv.create_text(46, y, text=label, fill=col,
                               font=("Microsoft YaHei", 10, "bold"))
                cv.create_text(W - 8, y, text="%+.2f m" % val, anchor="e",
                               fill="#9399b2", font=("Consolas", 9))
        except Exception:
            pass

    def _sync_auto_ui(self):
        """源语言选中「中英互译（自动）」时：禁用目标语言下拉并改提示文案。

        仅影响 UI（把下拉置为 disabled），**不清空/不修改** target 变量的值，
        用户切回普通源语言时目标语言原样恢复。对已销毁的设置页控件用
        winfo_exists() 兜底，不抛异常。
        """
        try:
            auto = (self.src_var.get() == translator.AUTO_SOURCE_ZH_EN)
        except Exception:
            return
        # (目标下拉, 目标标签, 普通文案, 自动模式文案)
        targets = (
            (getattr(self, "tgt_cb", None), getattr(self, "tgt_lbl", None),
             "→ 目标:", "→ 目标（自动）:"),
            (getattr(self, "_tgt_cb_s", None), getattr(self, "_tgt_lbl_s", None),
             "目标语言:", "目标语言（自动模式无需设置）:"),
        )
        for cb, lbl, normal_txt, auto_txt in targets:
            if cb is None:
                continue
            try:
                if not cb.winfo_exists():
                    continue
            except Exception:
                pass
                continue
            try:
                cb.config(state="disabled" if auto else "readonly")
            except Exception:
                pass
            if lbl is not None:
                try:
                    if lbl.winfo_exists():
                        lbl.config(text=(auto_txt if auto else normal_txt))
                except Exception:
                    pass

    def _on_src_selected(self, *_):
        """源语言下拉框选中事件 → 同步「自动模式」的 UI 联动。"""
        self._sync_auto_ui()

    def _on_engine_change(self):
        """识别引擎切换：同步控件启用状态；运行中仅提示需重启生效（不打断当前会话）。"""
        self._sync_engine_ui()
        if self._running:
            try:
                self._log("ℹ 识别引擎切换将在下次「开始监听」时生效\n")
            except Exception:
                pass

    def _sync_engine_ui(self):
        """引擎 → 控件启用/禁用联动（v1.69：识别语言按链路拆开）。

        - 麦克风链路用讯飞 → 「麦克风识别语言」可编辑；用 Soniox → 禁用（自动识别语种）
        - 扬声器链路同理，两边互不影响
        - Soniox 的 Key / 代理 / 自带翻译是两条链路共用的，**始终可编辑**
          （否则用户想先填 Key 再切引擎会被灰住）
        只改控件 state / label，不写任何 tk 变量，故 _loading 期间被调用也安全。
        """
        try:
            mic_so = (self.dual_mic_engine_var.get() == ENGINE_SONIOX)
            spk_so = (self.dual_spk_engine_var.get() == ENGINE_SONIOX)
        except Exception:
            return
        for cb, is_so in ((getattr(self, "_mic_lang_cb", None), mic_so),
                          (getattr(self, "_spk_lang_cb", None), spk_so)):
            if cb is None:
                continue
            try:
                if not cb.winfo_exists():
                    continue
                cb.config(state=("disabled" if is_so else "readonly"))
            except Exception:
                pass
        # ② 链路页：「这条链路按什么语言认字」
        # ⚠ 文案必须短：这一列和上面的单选按钮同一行，多几个字就把整页撑过 760
        #   （实测加「（讯飞）」三个字 → ② 页 reqwidth 575→799，右侧被裁）
        for name, is_so, var in (("_mic_lang_lbl_d", mic_so, self.mic_lang_var),
                                 ("_spk_lang_lbl_d", spk_so, self.spk_lang_var)):
            w = getattr(self, name, None)
            if w is None:
                continue
            try:
                if not w.winfo_exists():
                    continue
                w.config(text=("识别：自动" if is_so
                               else "识别：%s" % (var.get() or "普通话")))
            except Exception:
                pass
        # 多语种房间 + 讯飞固定语言的告警是跨控件的，交给路由状态刷新
        self._refresh_route_status()
        # Soniox 共用设置：始终可编辑（见 docstring 理由）
        for n in ("soniox_key_entry", "soniox_tr_chk", "soniox_proxy_entry",
                  "_soniox_key_entry_s", "_soniox_tr_chk_s", "_soniox_proxy_entry_s",
                  "_soniox_key_entry_d", "_soniox_tr_chk_d", "_soniox_proxy_entry_d"):
            w = getattr(self, n, None)
            if w is None:
                continue
            try:
                if not w.winfo_exists():
                    continue
                w.config(state="normal")
            except Exception:
                pass

    def _on_provider_selected(self, *_):
        name = self.provider_var.get()
        base, model, _ = PROVIDER_TEMPLATES.get(name, ("", "", ""))
        if base:
            self.base_url_var.set(base)
        if model:
            self.model_var.set(model)

    def _reset_defaults(self):
        if not messagebox.askyesno("恢复默认", "确定把设置恢复为默认值？"):
            return
        self._loading = True
        try:
            self.source_type_var.set(DEFAULT_CONFIG["asr"]["source_type"])
            self.mic_lang_var.set(DEFAULT_CONFIG["asr"]["mic_lang"])
            self.spk_lang_var.set(DEFAULT_CONFIG["asr"]["spk_lang"])
            self.lang_var.set(DEFAULT_CONFIG["asr"]["mic_lang"])
            self.engine_var.set(DEFAULT_CONFIG["asr"]["engine"])
            self.soniox_key_var.set(DEFAULT_CONFIG["asr"]["soniox_key"])
            self.soniox_model_var.set(DEFAULT_CONFIG["asr"]["soniox_model"])
            self.soniox_translate_var.set(DEFAULT_CONFIG["asr"]["soniox_translate"])
            self.soniox_proxy_var.set(DEFAULT_CONFIG["asr"]["soniox_proxy"])
            _dflt = DEFAULT_CONFIG.get("dual", {})
            self.dual_enable_var.set(bool(_dflt.get("enable", False)))
            self.dual_mic_enable_var.set(bool(_dflt.get("mic", {}).get("enable", True)))
            self.dual_mic_engine_var.set(_dflt.get("mic", {}).get("engine", ENGINE_XUNFEI))
            self.dual_mic_target_var.set(_dflt.get("mic", {}).get("target", "英语"))
            self.dual_spk_enable_var.set(bool(_dflt.get("spk", {}).get("enable", True)))
            self.dual_spk_engine_var.set(_dflt.get("spk", {}).get("engine", ENGINE_SONIOX))
            self.dual_spk_target_var.set(_dflt.get("spk", {}).get("target", "中文"))
            self.mic_on_var.set(True)
            self.spk_on_var.set(False)
            self.source_type_var.set("mic")
            self.thr_var.set(DEFAULT_CONFIG["asr"]["threshold"])
            self.timeout_var.set(DEFAULT_CONFIG["asr"]["timeout"])
            self.min_var.set(DEFAULT_CONFIG["asr"]["min_dur"])
            self.max_var.set(DEFAULT_CONFIG["asr"]["max_dur"])
            self.translate_var.set(DEFAULT_CONFIG["translate"]["enable"])
            self.src_var.set(DEFAULT_CONFIG["translate"]["source"])
            self.tgt_var.set(DEFAULT_CONFIG["translate"]["target"])
            self.tgt2_var.set(TGT2_NONE)
            self.my_tgt_var.set("英语")
            self.their_tgt_var.set("中文")
            self.my_tgt2_var.set(TGT2_NONE)
            self.their_tgt2_var.set(TGT2_NONE)
            self.multi_mode_var.set(MULTI_MODE_FIXED)
            self.room_max_var.set("3")
            self.custom_src_var.set("")
            self.custom_tgt_var.set("")
            self.provider_var.set(DEFAULT_CONFIG["translate"]["provider"])
            self.base_url_var.set(DEFAULT_CONFIG["translate"]["base_url"])
            self.api_key_var.set(DEFAULT_CONFIG["translate"]["api_key"])
            self.model_var.set(DEFAULT_CONFIG["translate"]["model"])
            self.osc_enable_var.set(DEFAULT_CONFIG["osc"]["enable"])
            self.chatbox_var.set(DEFAULT_CONFIG["osc"]["chatbox"])
            self.auto_send_var.set(DEFAULT_CONFIG["osc"]["auto_send_on_final"])
            self.chatbox_port_var.set(DEFAULT_CONFIG["osc"]["chatbox_port"])
            self.chatbox_max_var.set(DEFAULT_CONFIG["osc"]["chatbox_max_chars"])
            self.typing_var.set(DEFAULT_CONFIG["osc"]["typing_indicator"])
            self.aitalk_var.set(DEFAULT_CONFIG["osc"]["aitalk"])
            self.aitalk_port_var.set(DEFAULT_CONFIG["osc"]["aitalk_port"])
            self.speaker_var.set(DEFAULT_CONFIG["osc"]["speaker"])
            self.send_mode_var.set(DEFAULT_CONFIG["osc"]["send_mode"])
            self.bilingual_order_var.set(DEFAULT_CONFIG["osc"].get(
                "bilingual_order", osc_out.BILINGUAL_ORDER_TRANS_FIRST))
            vr = DEFAULT_CONFIG["vr_overlay"]
            self.vr_enable_var.set(vr["enable"])
            self.vr_mode_var.set(vr["show_mode"])
            self.vr_width_var.set(vr["width_meters"])
            self.vr_dist_var.set(vr["distance"])
            self.vr_vert_var.set(vr["vertical"])
            self.vr_opacity_var.set(vr["opacity"])
            self.vr_bgalpha_var.set(vr["bg_alpha"])
            self.vr_textalpha_var.set(vr["text_alpha"])
            self.vr_font_var.set(vr["font_size"])
            self.vr_history_var.set(vr.get("history_per_zone", "2"))
            self.vr_top_vert_var.set(vr.get("top_vertical", "0.40"))
            self.vr_bot_vert_var.set(vr.get("bottom_vertical", "-0.30"))
            self.vr_split_var.set(bool(vr.get("split_panels", True)))
            self.vr_orig_color_var.set("#A6E3A1")
            self.vr_trans_color_var.set("#89DCEB")
            self.vr_bg_color_var.set("#000000")
        finally:
            self._loading = False
        self._save_config()
        self._apply_runtime()

    # ---------------- 设备枚举 ----------------
    @staticmethod
    def _strip_legacy_mic(val: str) -> str:
        """把旧格式 "[3] 麦克风阵列 (Realtek(R) Audio)" 还原为纯设备名。

        向后兼容：v1.5 及以前 config.json 的 asr.mic 存的是带索引前缀的字符串。
        """
        val = (val or "").strip()
        m = re.match(r"^\[\d+\]\s*(.*)$", val)
        return m.group(1).strip() if m else val

    def _enumerate_devices(self):
        """枚举麦克风 / 扬声器设备名（soundcard 优先，回退 sounddevice）。

        **不做任何名字过滤**——用户明确要求"我电脑里有 Pico 的扬声器和麦克风就必须
        显示，别的电脑同理"，所以这里列出全部设备，绝不靠设备名猜测/排除。

        Returns:
            (mic_names: list[str], spk_names: list[str])
        """
        mic_names, spk_names = [], []
        # soundcard：可同时拿到真实麦克风与扬声器（回环），且每次调用都重新走 WASAPI 枚举
        if sc is not None:
            try:
                for m in sc.all_microphones(include_loopback=False):
                    n = str(getattr(m, "name", "") or "").strip()
                    if n and n not in mic_names:
                        mic_names.append(n)
            except Exception as e:
                self._log(f"⚠ 麦克风枚举失败: {e}\n")
            try:
                for s in sc.all_speakers():
                    n = str(getattr(s, "name", "") or "").strip()
                    if n and n not in spk_names:
                        spk_names.append(n)
            except Exception as e:
                self._log(f"⚠ 扬声器枚举失败: {e}\n")
        # 回退：soundcard 不可用/为空时，用 sounddevice 的输入设备名（同样不过滤）
        if not mic_names:
            try:
                for d in sd.query_devices():
                    if d.get("max_input_channels", 0) > 0:
                        n = str(d.get("name", "")).strip()
                        if n and n not in mic_names:
                            mic_names.append(n)
            except Exception:
                pass
        return mic_names, spk_names

    def _refresh_devices(self):
        """刷新按钮：**真正重新扫描**设备（不是摆设）。

        1) 先强制 sounddevice/PortAudio 重新初始化，让热插拔后的新设备可见；
        2) soundcard 每次都新建 COM 实例重新走 WASAPI 枚举，直接调用即可；
        3) 保留当前已选设备（若仍存在），否则回退到第一个；
        4) 往日志区给一行可见反馈。
        """
        # 1) 强制 PortAudio 重新枚举
        try:
            sd._terminate()
        except Exception:
            pass
        try:
            sd._initialize()
        except Exception:
            pass

        mic_names, spk_names = self._enumerate_devices()
        self._mic_names = mic_names
        self._spk_names = spk_names
        try:
            self.mic_cb["values"] = mic_names
            self.spk_cb["values"] = spk_names
        except Exception:
            pass

        # 保留已选（若仍存在），否则取第一个
        try:
            if self.mic_var.get() not in mic_names:
                self.mic_var.set(mic_names[0] if mic_names else "")
            if self.spk_var.get() not in spk_names:
                self.spk_var.set(spk_names[0] if spk_names else "")
        except Exception:
            pass

        self._log(f"🔊 已重新扫描：麦克风 {len(mic_names)} 个 / 扬声器 {len(spk_names)} 个\n")

    def _auto_select_mic(self, names=None):
        """自动挑一个麦克风（优先 Realtek 麦克风 → 含"麦克风/mic" → 第一个）。"""
        try:
            if names is None:
                names = list(self._mic_names or [])
            if not names:
                return
            for n in names:
                ln = n.lower()
                if "realtek" in ln and ("mic" in ln or "麦克风" in n) and "speaker" not in ln:
                    self.mic_var.set(n)
                    return
            for n in names:
                ln = n.lower()
                if "麦克风" in n or "mic" in ln:
                    self.mic_var.set(n)
                    return
            self.mic_var.set(names[0])
        except Exception:
            pass

    def _resolve_sd_input_index(self, name):
        """把设备名解析为 sounddevice 的输入设备索引（精确优先，其次子串）。"""
        name = (name or "").strip()
        if not name:
            return None
        try:
            devs = sd.query_devices()
        except Exception:
            return None
        for i, d in enumerate(devs):
            if d.get("max_input_channels", 0) > 0 and str(d.get("name", "")).strip() == name:
                return i
        lname = name.lower()
        for i, d in enumerate(devs):
            if d.get("max_input_channels", 0) > 0 and lname in str(d.get("name", "")).lower():
                return i
        return None

    def _on_source_type_change(self):
        """用户切换"监听对象"：按「模式记忆」恢复该模式自己的设置（不再强制覆盖）。

        - 每种监听对象（麦克风/扬声器）各自记住 engine / target / soniox_translate；
        - 切走时把当前设置存回旧模式；切过来时加载新模式的记忆（无记忆用该模式默认）；
        - 无 Soniox Key 时不会把引擎设为 Soniox（会连不上），回落讯飞并提示；
        - 严格只在用户交互时生效（_loading 期间直接返回，绝不改写已保存配置）。
        """
        if getattr(self, "_loading", False):
            return
        new_mode = self.source_type_var.get()          # "mic" / "speaker"
        old_mode = getattr(self, "_last_source_mode", None)
        label = "扬声器（回环）" if new_mode == "speaker" else "麦克风"

        # ① 把当前这套设置存回旧模式的记忆（此时 vars 仍持有旧模式的值）
        if old_mode and old_mode != new_mode:
            self._mode_memory[old_mode] = {
                "engine": self.engine_var.get(),
                "target": self.tgt_var.get(),
                "soniox_translate": bool(self.soniox_translate_var.get()),
            }

        # ② 先切「当前模式」标记，再加载新模式的记忆 —— 这样加载过程中触发的
        #    _save_config/_collect_config 回写的是「新模式」，不会污染旧模式记忆。
        self._last_source_mode = new_mode
        mem = self._mode_memory.get(new_mode) or DEFAULT_MODE_MEMORY.get(new_mode, {})
        want_engine = mem.get("engine")
        if want_engine in (ENGINE_XUNFEI, ENGINE_SONIOX):
            if want_engine == ENGINE_SONIOX and not (self.soniox_key_var.get() or "").strip():
                self._log("ℹ 该模式记住的是 Soniox，但还没填 Soniox API Key —— 本次仍用讯飞\n")
                self.engine_var.set(ENGINE_XUNFEI)
            else:
                self.engine_var.set(want_engine)
        if mem.get("target"):
            self.tgt_var.set(mem["target"])
        if "soniox_translate" in mem:
            self.soniox_translate_var.set(bool(mem["soniox_translate"]))

        self._sync_engine_ui()

        if self._running:
            self._log(f"🔁 已切换监听对象为「{label}」，正在按新音频源重启…\n")
            try:
                self.stop()
                self.start()
            except Exception as e:
                self._log(f"❌ 切换音频源失败: {e}\n")
        else:
            self._log(f"ℹ 已切换监听对象：{label}\n")

    def _maybe_auto_enable_soniox_translate(self):
        """工具：目标语言可映射为 Soniox 语言码 → 勾选「Soniox 自带翻译」；否则提示走 LLM。

        注：v1.14 起不再在切换监听对象时自动调用（改为每模式独立记忆），保留供手动/其它逻辑复用。
        Returns:
            True=已启用/可启用内置翻译；False=目标无语言码，走 LLM。
        """
        code = translator.LANGUAGE_CODES.get(self.tgt_var.get())
        if code:
            if not self.soniox_translate_var.get():
                self.soniox_translate_var.set(True)
                self._log(f"ℹ 已启用 Soniox 自带翻译（目标={self.tgt_var.get()}）\n")
            return True
        self._log(f"ℹ 目标语言「{self.tgt_var.get()}」无 Soniox 语言码，将由本程序 LLM 翻译\n")
        return False

    # ---------------- 运行时配置同步 ----------------
    def _apply_page_settings(self):
        """v1.45：把「长句自动翻页」两项读进运行时，**钳制并回写界面**。

        只碰 ``vr_page_chars`` / ``vr_page_secs`` 两个键与对应的两个 StringVar，
        不触碰任何分页逻辑（``_vr_pages_*`` / ``_vr_single_*`` / ``_chat_*``）。

        Returns:
            (page_chars, page_secs)：钳制后的实际取值。
        """
        chars = _clamp_var_int(self.vr_page_chars_var,
                               PAGE_CHARS_RANGE[0], PAGE_CHARS_RANGE[1],
                               PAGE_CHARS_DEFAULT)
        secs = _clamp_var_int(self.vr_page_secs_var,
                              PAGE_SECS_RANGE[0], PAGE_SECS_RANGE[1],
                              PAGE_SECS_DEFAULT)
        self._rt["vr_page_chars"] = chars
        self._rt["vr_page_secs"] = secs
        return chars, secs

    def _apply_runtime(self):
        """把 UI 变量同步到识别线程可读的运行时快照，并更新组件配置。"""
        # v1.69：识别语言按链路各取一份 —— 「我说中文、对方说日语」不再互相覆盖
        mic_lang = self.mic_lang_var.get()
        if mic_lang not in LANG_MAP:
            mic_lang = "普通话"
        spk_lang = self.spk_lang_var.get()
        if spk_lang not in LANG_MAP:
            spk_lang = "英语"
        self._rt["mic_lang"] = mic_lang
        self._rt["spk_lang"] = spk_lang
        # 旧单链路路径（_process_segment_impl）只认 _rt["lang"]：按当前实际监听的
        # 来源取对应那一份，避免「单链路在听扬声器却用麦克风语言去认」。
        try:
            _mic_on = bool(self.mic_on_var.get())
            _spk_on = bool(self.spk_on_var.get())
        except Exception:
            _mic_on, _spk_on = True, False
        lang = spk_lang if (_spk_on and not _mic_on) else mic_lang
        self._rt["lang"] = lang
        # 兼容镜像（不在 trace 列表里，回写不会触发 _on_change 递归）
        try:
            if self.lang_var.get() != lang:
                self.lang_var.set(lang)
        except Exception:
            pass
        self._rt["translate_enable"] = bool(self.translate_var.get())
        # v1.81：供日志标出「谁翻的」（AI 服务商名）
        self._rt["provider"] = self.provider_var.get()
        # v1.82：诊断快照（只读 _rt；崩溃时 worker 线程可安全读取，不碰 Tk）
        try:
            self._rt["thr"] = self.thr_var.get()
            self._rt["timeout"] = self.timeout_var.get()
            self._rt["min_dur"] = self.min_var.get()
            self._rt["max_dur"] = self.max_var.get()
            self._rt["api_key"] = self.api_key_var.get()
            self._rt["soniox_key"] = self.soniox_key_var.get()
            self._rt["base_url"] = self.base_url_var.get()
            self._rt["model"] = self.model_var.get()
            self._rt["multi_mode"] = self.multi_mode_var.get()
            self._rt["split_panels"] = bool(self.vr_split_var.get())
            self._rt["mic_engine"] = self.dual_mic_engine_var.get()
            self._rt["spk_engine"] = self.dual_spk_engine_var.get()
        except Exception:
            pass
        self._rt["src_lang"] = self.src_var.get()
        self._rt["tgt_lang"] = self.tgt_var.get()
        self._rt["osc_enable"] = bool(self.osc_enable_var.get())
        self._rt["spk_to_osc"] = bool(self.spk_to_osc_var.get())
        # 译完自动发聊天框（False = 手动确认模式：结果先停在界面上等用户点按钮）
        self._rt["auto_send_on_final"] = bool(self.auto_send_var.get())
        self._rt["speaker"] = self.speaker_var.get().strip()
        self._rt["send_mode"] = self.send_mode_var.get()
        self._rt["bilingual_order"] = self.bilingual_order_var.get()
        self._rt["vr_enable"] = bool(self.vr_enable_var.get())
        self._rt["vr_show_mode"] = self.vr_mode_var.get()
        # v1.32：按方向取字幕显示内容 + 单条字数上限
        self._rt["vr_mic_show"] = self.vr_mic_show_var.get()
        self._rt["vr_spk_show"] = self.vr_spk_show_var.get()
        self._rt["vr_max_chars"] = _safe_int(self.vr_max_chars_var.get(), 400)
        self._rt["vr_flush_mode"] = self.vr_flush_mode_var.get()
        # v1.45：翻页两项改为「可自由输入」→ 走钳制并回写界面（详见 _apply_page_settings）
        self._apply_page_settings()
        # v1.37.1：ChatBox 分页用同一套字数/秒数设置
        self._rt["chat_max_chars"] = _safe_int(self.chatbox_max_var.get(), 140)
        # v1.34：上屏方式 / 字数上限**热更新**到正在跑的管道，改完不用重启监听
        # v1.61：**实时更新模式不按字数断句**。
        # 旧版把「每条字幕字数上限」同时当成「攒满就断句」的阈值，长句每 250 字被腰斩，
        # 每段单独翻译 → 语义断裂、前面的段被顶掉，用户感知为「说长了前面就丢了」。
        # 实时模式下改由「静音超时 / 最长时长」决定断句，字数上限只用于显示。
        _live_mode = (self.vr_flush_mode_var.get() == "实时更新")
        _flush_chars = 0 if _live_mode else _safe_int(self.vr_max_chars_var.get(), 400)
        for _p in (getattr(self, "_pipes", None) or {}).values():
            try:
                _p._cfg["flush_mode"] = self.vr_flush_mode_var.get()
                _p._cfg["flush_chars"] = _flush_chars
            except Exception:
                pass
        self._rt["history_per_zone"] = _safe_int(self.vr_history_var.get(), 2)
        self._rt["zone_keep"] = self._zone_keep()
        self._rt["source_type"] = "speaker" if self.source_type_var.get() == "speaker" else "mic"
        # v1.74：单链路引擎按「当前监听方向」取 ② 链路页的引擎（engine_var 仅兼容旧配置）
        _edir = "spk" if self._rt["source_type"] == "speaker" else "mic"
        _ev = self.dual_spk_engine_var if _edir == "spk" else self.dual_mic_engine_var
        self._rt["engine"] = "soniox" if _ev.get() == ENGINE_SONIOX else "xunfei"
        self._refresh_summary()
        self._rt["soniox_translate"] = bool(self.soniox_translate_var.get())
        self._sync_engine_ui()

        # 更新翻译器配置
        if self._translator is not None:
            self._translator.update_config(LLMConfig(
                base_url=self.base_url_var.get().strip(),
                api_key=self.api_key_var.get().strip(),
                model=self.model_var.get().strip(),
                fallback=self.fallback_var.get().strip() or "AI 翻译",
            ))

        # 更新 OSC 路由器的可变开关（端口变更需重启监听生效）
        if self._router is not None:
            self._router.enable = bool(self.osc_enable_var.get())
            self._router.chatbox_enabled = bool(self.chatbox_var.get())
            self._router.aitalk_enabled = bool(self.aitalk_var.get())
            self._router.typing_indicator = bool(self.typing_var.get())
            self._router.speaker = self.speaker_var.get().strip()
            if self.send_mode_var.get() in osc_out.SEND_MODES:
                self._router.send_mode = self.send_mode_var.get()
                self._router.bilingual_order = self.bilingual_order_var.get()

        # 更新 VR 字幕参数（运行中即时生效）
        if self._vr is not None:
            try:
                _cfg = self._vr_config()
                self._vr.apply_config(_cfg)
                # v1.27：外观参数变化后立刻按新样式重画，头显里马上能看到效果，
                # 不用等下一句语音。只在配置真的变了时才重画（打字/改音频不该触发重绘）。
                _key = repr(sorted((k, str(v)) for k, v in _cfg.items()))
                if _key != getattr(self, "_vr_cfg_key", None):
                    self._vr_cfg_key = _key
                    if self._vr.is_active:
                        self._vr.repaint()
            except Exception:
                pass

    def _vr_config(self) -> dict:
        """把 VR 字幕参数整合为字典：高级项取已加载配置，界面项取 UI 变量。"""
        cfg = dict(self._vr_advanced)
        cfg.update({
            "width_meters": _safe_float(self.vr_width_var.get(), 1.2),
            "distance": _safe_float(self.vr_dist_var.get(), 1.5),
            "vertical": _safe_float(self.vr_vert_var.get(), -0.12),
            "opacity": _safe_float(self.vr_opacity_var.get(), 1.0),
            "bg_alpha": _safe_float(self.vr_bgalpha_var.get(), 0.0),
            "text_alpha": _safe_float(self.vr_textalpha_var.get(), 1.0),
            "font_size": _safe_int(self.vr_font_var.get(), 34),
            "show_mode": self.vr_mode_var.get(),
            "mic_show": getattr(self, "vr_mic_show_var", None) and self.vr_mic_show_var.get() or "双语",
            "spk_show": getattr(self, "vr_spk_show_var", None) and self.vr_spk_show_var.get() or "仅译文",
            "max_chars": getattr(self, "vr_max_chars_var", None) and self.vr_max_chars_var.get() or "400",
            "top_vertical": _safe_float(self.vr_top_vert_var.get(), 0.40),
            "bottom_vertical": _safe_float(self.vr_bot_vert_var.get(), -0.30),
            # v1.19.1：上下分离只在「双链路同时开启」时才有意义。
            # 单链路（只勾一边）时若也建第二 overlay，主字幕会被挪到 top_vertical，
            # 导致「只监听扬声器（只有对方说话）」的字幕跑到头顶——语义反转。
            # 因此单链路强制走单面板居中，与 v1.18 行为完全一致（零风险）。
            "split_panels": bool(self.vr_split_var.get()) and self._dual_on(),
            # v1.21 外观 DIY：颜色以界面变量为准（覆盖 _vr_advanced 里的旧值）
            "orig_color": self.vr_orig_color_var.get().strip() or "#A6E3A1",
            "trans_color": self.vr_trans_color_var.get().strip() or "#89DCEB",
            "bg_color": self.vr_bg_color_var.get().strip() or "#000000",
        })
        return cfg

    def _ensure_components(self):
        """惰性创建 ASR / 翻译器 / OSC 路由器。"""
        if self._asr is None:
            self._asr = XunfeiCloudASR()
        if self._translator is None:
            self._translator = Translator(LLMConfig(
                base_url=self.base_url_var.get().strip(),
                api_key=self.api_key_var.get().strip(),
                model=self.model_var.get().strip(),
                fallback=self.fallback_var.get().strip() or "AI 翻译",
            ))
        if self._router is None:
            self._router = OSCRouter(
                enable=bool(self.osc_enable_var.get()),
                chatbox_enabled=bool(self.chatbox_var.get()),
                chatbox_port=_safe_int(self.chatbox_port_var.get(), 9000),
                chatbox_max_chars=_safe_int(self.chatbox_max_var.get(), 140),
                typing_indicator=bool(self.typing_var.get()),
                aitalk_enabled=bool(self.aitalk_var.get()),
                aitalk_port=_safe_int(self.aitalk_port_var.get(), 9101),
                speaker=self.speaker_var.get().strip(),
                send_mode=self.send_mode_var.get(),
                bilingual_order=self.bilingual_order_var.get(),
            )
        if self._vr is None:
            self._vr = VROverlayManager(config=self._vr_config(),
                                        logger=lambda m: self._log(m))

    # ---------------- 音频源打开 ----------------
    def _open_audio_source(self) -> bool:
        """按当前「监听对象」打开**唯一一个**音频源。成功返回 True。"""
        if self._rt.get("source_type") == "speaker":
            return self._open_speaker_source()
        return self._open_mic_source()

    def _open_mic_source(self) -> bool:
        """麦克风模式：sounddevice RawInputStream（现有稳定路径，量纲不变）。"""
        name = self.mic_var.get().strip()
        idx = self._resolve_sd_input_index(name)
        self._stream = None
        errors = []
        for dev, label in ((idx, f"所选设备「{name}」" if name else "所选设备"),
                           (None, "默认设备")):
            try:
                self._stream = sd.RawInputStream(
                    samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                    blocksize=int(SAMPLE_RATE * BLOCK_MS),
                    callback=self._audio_cb, device=dev, latency="low",
                )
                self._stream.start()
                self._log(f"🎙 麦克风已打开：{name or '（默认设备）'}\n")
                return True
            except Exception as _e:
                errors.append(f"[{label}] {type(_e).__name__}: {_e}")
                self._stream = None
        hint = ""
        try:
            devs = [f"[{i}] {d['name']}" for i, d in enumerate(sd.query_devices())
                    if d.get("max_input_channels", 0) > 0]
            hint = "\n可用设备:\n" + "\n".join(devs)
        except Exception:
            pass
        messagebox.showerror("麦克风打开失败", "详细原因:\n" + "\n".join(errors) + hint)
        return False

    def _open_speaker_source(self) -> bool:
        """扬声器模式：soundcard WASAPI 回环（16kHz 直采，量纲与麦克风一致）。"""
        if sc is None:
            messagebox.showerror(
                "扬声器监听不可用",
                f"缺少 soundcard 依赖（{_SOUNDCARD_ERR}）。\n"
                "请改用麦克风，或重新安装完整版程序。")
            return False
        name = self.spk_var.get().strip()
        if not name:
            messagebox.showerror("扬声器监听失败",
                                 "未选择扬声器设备，请先点「刷新」并选择一个扬声器。")
            return False
        mic = None
        try:
            mic = sc.get_microphone(id=str(name), include_loopback=True)
        except Exception as e:
            messagebox.showerror("扬声器监听失败", f"无法打开扬声器「{name}」的回环：{e}")
            return False
        if mic is None:
            messagebox.showerror("扬声器监听失败",
                                 f"未找到扬声器「{name}」的回环设备。\n请点「刷新」重选。")
            return False
        # 后台线程阻塞式读取，喂给与麦克风完全相同的 _audio_cb
        self._spk_thread = threading.Thread(target=self._speaker_loop,
                                            args=(mic, name), daemon=True)
        self._spk_thread.start()
        self._log(f"🔊 扬声器已打开（回环监听）：{name}\n")
        return True

    @staticmethod
    def _float_to_int16_bytes(arr) -> bytes:
        """把 soundcard 的 float32[-1,1] PCM 转成 int16 的 bytes。

        量纲与 sounddevice 的 dtype="int16" 完全一致（float×32767），因此现有 VAD
        的 RMS 阈值无需改动。
        """
        a = np.clip(np.asarray(arr, dtype=np.float32), -1.0, 1.0)
        return (a * 32767.0).astype(np.int16).tobytes()

    def _speaker_loop(self, mic, name):
        """扬声器回环采集线程：float32[-1,1] → int16 bytes → _audio_cb。"""
        nframes = int(SAMPLE_RATE * BLOCK_MS)   # 20ms @16k = 320
        try:
            with mic.recorder(samplerate=SAMPLE_RATE, channels=1) as rec:
                while not self._stop_event.is_set():
                    try:
                        data = rec.record(numframes=nframes)
                    except Exception as e:
                        if self._stop_event.is_set():
                            break
                        self.root.after(0, lambda m=str(e):
                                        self._log(f"❌ 扬声器读取失败: {m}\n"))
                        break
                    arr = np.asarray(data, dtype=np.float32).reshape(-1)
                    if arr.size == 0:
                        continue
                    pcm = self._float_to_int16_bytes(arr)
                    self._audio_cb(pcm, arr.size, None, None)
        except Exception as e:
            if not self._stop_event.is_set():
                self.root.after(0, lambda m=str(e): self._log(f"❌ 扬声器采集失败: {m}\n"))
                self.root.after(0, self.stop)

    # ---------------- Soniox 启动 ----------------
    def _start_soniox(self) -> bool:
        """构造并连接 Soniox 实时识别。成功返回 True；失败记日志+弹一次提示并返回 False。"""
        try:
            key = (self.soniox_key_var.get() or "").strip()
            if not key:
                self._log("⚠ Soniox 未填写 API Key，回退讯飞引擎\n")
                # v1.81：区分「没填」还是「填了没存住」—— 回读磁盘配置判断
                _disk_key = ""
                try:
                    import json as _j, os as _o
                    _p = self._config_path()
                    if _o.path.exists(_p):
                        with open(_p, encoding="utf-8") as _f:
                            _disk_key = str(((_j.load(_f).get("asr") or {}).get("soniox_key") or "")).strip()
                except Exception:
                    pass
                if _disk_key:
                    self._log("⚠ Soniox Key：内存里是空的，但配置文件里有——配置读取异常，请重启程序\n")
                else:
                    self._log("⚠ Soniox Key 为空。如果你刚才填过，说明没保存成功"
                              "（请看有没有「配置保存失败」告警），请把程序放到可写目录后重填一次。\n")
                self._popup_soniox_fail_once("未填写 Soniox API Key")
                return False
            model = (self.soniox_model_var.get() or "").strip() or "stt-rt-v5"
            translate_on = bool(self.soniox_translate_var.get())
            target_code = None
            if translate_on:
                tgt = self._rt.get("tgt_lang", "英语")
                target_code = LANGUAGE_CODES.get(tgt)
                if target_code is None:
                    self._log(
                        f"ℹ 目标语言「{tgt}」无 Soniox 语言码（自定义/自动等），"
                        f"Soniox 内置翻译不启用，将由 LLM 翻译\n")
            enable_tr = bool(translate_on and target_code)
            proxy = (self.soniox_proxy_var.get() or "").strip()

            def _logger(m):
                try:
                    self.root.after(0, lambda mm=m: self._log(mm))
                except Exception:
                    pass

            self._soniox = SonioxRealtimeASR(
                api_key=key, model=model,
                target_lang_code=target_code,
                enable_translation=enable_tr,
                proxy=proxy or None,
                logger=_logger,
            )
            ok, err = self._soniox.start()
            if not ok:
                self._log(f"❌ Soniox 连接失败: {err}，回退讯飞引擎\n")
                self._popup_soniox_fail_once(err)
                self._soniox = None
                return False
            self._active_soniox_translate = enable_tr
            tgt_desc = target_code if enable_tr else ("不启用内置翻译" if translate_on else "未启用翻译")
            self._log(f"🎧 Soniox 已连接（自动多语言，目标={tgt_desc}）\n")
            return True
        except Exception as e:
            self._log(f"❌ Soniox 启动异常: {type(e).__name__}: {e}，回退讯飞引擎\n")
            self._soniox = None
            return False

    def _popup_soniox_fail_once(self, reason: str):
        """Soniox 启动失败提示（本次运行只弹一次，避免刷屏）。"""
        if self._soniox_fail_popup_shown:
            return
        self._soniox_fail_popup_shown = True
        try:
            self.root.after(0, lambda r=str(reason): messagebox.showwarning(
                "Soniox 识别引擎连接失败",
                f"Soniox 识别引擎连接失败，已临时回退到讯飞引擎。\n\n"
                f"原因：{r}\n\n"
                f"请检查 Soniox API Key / 网络 / 代理设置，或改用讯飞引擎。"))
        except Exception:
            pass

    # ---------------- 双模式（v1.15，灰度） ----------------
    def _dual_on(self) -> bool:
        """双模式派生：麦克风与扬声器两个监听对象都勾选 → 双模式（两条链路并行）。"""
        try:
            return bool(self.mic_on_var.get() and self.spk_on_var.get())
        except Exception:
            return False

    def _on_route_change(self):
        """监听对象勾选变化（用户在界面上点 Checkbutton）。"""
        if getattr(self, "_loading", False):
            return
        mic = bool(self.mic_on_var.get())
        spk = bool(self.spk_on_var.get())
        # 派生 source_type_var（单模式用；双模式占位为 mic）
        if mic and spk:
            self.source_type_var.set("mic")
        elif spk:
            self.source_type_var.set("speaker")
        elif mic:
            self.source_type_var.set("mic")
        # 镜像 dual.enable 变量（供 config / 兼容）
        try:
            self.dual_enable_var.set(bool(mic and spk))
        except Exception:
            pass
        # 单模式：切换到该方向时恢复其 mode_memory（保持 v1.14 行为）
        if not (mic and spk) and (mic or spk):
            self._apply_single_mode_memory("mic" if mic else "speaker")
        self._refresh_route_status()
        # 运行中变更 → 按新选择重启（先彻底 stop 再 start，避免设备抢占）
        if self._running:
            self._log("🔁 监听对象已变更，按新选择重启…\n")
            try:
                self.stop()
                self.start()
            except Exception as e:  # noqa: BLE001
                self._log(f"❌ 切换监听对象失败: {e}\n")

    def _apply_single_mode_memory(self, new_mode):
        """单模式：把当前设置存回旧方向、加载新方向的 mode_memory。"""
        try:
            old = getattr(self, "_last_source_mode", None)
            if old and old != new_mode:
                self._mode_memory[old] = {
                    "engine": self.engine_var.get(),
                    "target": self.tgt_var.get(),
                    "target2": ("" if self.tgt2_var.get() == TGT2_NONE else self.tgt2_var.get()),
                    "soniox_translate": bool(self.soniox_translate_var.get()),
                }
            self._last_source_mode = new_mode
            mem = self._mode_memory.get(new_mode) or DEFAULT_MODE_MEMORY.get(new_mode, {})
            want = mem.get("engine")
            if want in (ENGINE_XUNFEI, ENGINE_SONIOX):
                if want == ENGINE_SONIOX and not (self.soniox_key_var.get() or "").strip():
                    self._log("ℹ 该方向记住的是 Soniox，但还没填 API Key —— 本次仍用讯飞\n")
                    self.engine_var.set(ENGINE_XUNFEI)
                else:
                    self.engine_var.set(want)
            if mem.get("target"):
                self.tgt_var.set(mem["target"])
            self.tgt2_var.set(mem.get("target2") or TGT2_NONE)
            if "soniox_translate" in mem:
                self.soniox_translate_var.set(bool(mem["soniox_translate"]))
            self._sync_engine_ui()
        except Exception:
            pass

    def _refresh_route_status(self):
        """刷新设置页「当前模式」状态文字（若已创建）。"""
        try:
            lbl = getattr(self, "_route_status_lbl", None)
            if lbl is None:
                return
            if self._dual_on():
                txt = "当前模式：双模式（麦克风 + 扬声器同时运行，上下分区）"
            elif self.mic_on_var.get():
                txt = "当前模式：单模式（麦克风）"
            elif self.spk_on_var.get():
                txt = "当前模式：单模式（扬声器）"
            else:
                txt = "当前模式：未选择（请至少勾选一个监听对象）"
            # v1.69：多语种房间 + 讯飞固定语言 = 认不过来。房间里别人换语言时
            # 讯飞只按一个语言解码，会直接出乱码/漏字，而用户往往以为是自己网络问题。
            try:
                if (self.multi_mode_var.get() == MULTI_MODE_ROOM
                        and self.spk_on_var.get()
                        and self.dual_spk_engine_var.get() != ENGINE_SONIOX):
                    txt += ("\n⚠ 已开「多人多语种」，但扬声器链路是讯飞、只认「%s」——"
                            "别人换一种语言就会认错字。建议扬声器链路改 Soniox（自动识别）。"
                            % (self.spk_lang_var.get() or "英语"))
            except Exception:
                pass
            lbl.config(text=txt)
        except Exception:
            pass

    @staticmethod
    def _norm_dev(name):
        return (name or "").strip().lower()

    @staticmethod
    def _is_loopback_like(name):
        n = (name or "").lower()
        keys = ("立体声混音", "电脑扬声器", "stereo mix", "loopback", "回环", "what u hear", "wave out")
        return any(k in n for k in keys)

    def _pipe_log(self, msg):
        """pipeline 日志（可能来自识别/音频线程）→ 切主线程写日志。"""
        try:
            self.root.after(0, lambda m=msg: self._log(m))
        except Exception:
            pass

    def _dual_engine_label(self, direction):
        e = self.dual_mic_engine_var.get() if direction == "mic" else self.dual_spk_engine_var.get()
        return "Soniox" if e == ENGINE_SONIOX else "讯飞"

    def _follow_target_resolver(self):
        """麦克风链路「跟随对方」：实时读 spk pipeline 的 last_detected_lang（不缓存）。"""
        try:
            iso = ""
            sp = self._pipes.get("spk")
            if sp is not None and sp.is_running:
                iso = sp.last_detected_lang or ""
            disp = translator.language_from_iso(iso) if iso else ""
            if not disp:
                if not self._follow_warned:
                    self._follow_warned = True
                    self.root.after(0, lambda: self._log(
                        "ℹ 跟随对方：对方还没说过话 / 未检测到语言，本次按「英语」翻译\n"))
                return "英语"
            return disp
        except Exception:
            return "英语"

    def _resolve_lang(self, name, custom_var=None, default="英语"):
        """把界面上的语言选项解析成真正送给 LLM 的语言名。

        v1.23 修 bug：原来选中「自定义」时，字符串「自定义」会被原样塞进 prompt
        （变成 "translate into 自定义"），而界面上又没有填写自定义语言的输入框，
        所以这个选项等于失效。现在改为读取用户填写的语言名；没填则回退 default。
        """
        n = (name or "").strip()
        if n != "自定义":
            return n
        val = ""
        try:
            val = (custom_var.get() if custom_var is not None else "") or ""
            val = val.strip()
        except Exception:
            val = ""
        if not val:
            self._log(f"ℹ 语言选了「自定义」但没填语言名，本次按「{default}」处理\n")
            return default
        return val

    @staticmethod
    def _trim_zone(lst, keep):
        """把某区的历史列表裁到最多 keep 条（保留最新的）。

        ⚠️ 这里必须**原地替换**，不能用 `del lst[:-keep]`：
        keep 可能是 1 或更小，`del lst[:-0]` 等价于 `del lst[:0]`，一条都删不掉，
        历史会无限累积（v1.24 及以前的真实 bug）。
        """
        keep = max(1, int(keep))
        if len(lst) > keep:
            lst[:] = lst[-keep:]

    def _log_link_plan(self):
        """启动时把「每条链路：什么语言 → 翻成什么」写进日志。

        这条日志是为了让「到底有没有翻译、按什么方向翻」可查 —— 之前只发原文时
        用户完全看不出原因（多半是目标语言与源语言相同）。
        """
        try:
            lines = []
            for d, name in (("mic", "麦克风"), ("spk", "扬声器")):
                on = (self.mic_on_var.get() if d == "mic" else self.spk_on_var.get())
                if not on:
                    continue
                cfg = self._build_pipe_cfg(d)
                src = cfg.get("src_lang") or "自动检测"
                if d == "spk" and self.dual_spk_engine_var.get() == "soniox":
                    src = "自动检测"
                # v1.69：把「这条链路按什么语言认字」也写出来 —— 两条链路语言不同时
                # 出问题（认错字）能一眼看出是哪边的语言选错了
                if self._dual_engine_label(d) == "讯飞":
                    asr_txt = "讯飞·%s" % (cfg.get("lang") or "普通话")
                else:
                    asr_txt = "Soniox·自动"
                if cfg.get("targets_resolver"):
                    if d == "spk":
                        # v1.32：对方链路在房间模式下只翻成「我的语言」一种
                        me = self._peek_lang(self.their_tgt_var.get(),
                                             self.custom_tgt_var.get(), "中文")
                        tgt_txt = f"{me}（只翻成你的语言）"
                    else:
                        tgt_txt = "按房间语言自动决定（最多 %s 种）" % self.room_max_var.get()
                else:
                    tgt_txt = cfg.get("tgt_lang") or "英语"
                    if cfg.get("tgt_lang2"):
                        tgt_txt += " + " + cfg["tgt_lang2"]
                warn = ""
                if not cfg.get("targets_resolver") and tgt_txt.split(" + ")[0] == src:
                    warn = "   ⚠ 目标与源相同 → 这句不会翻译，只显示原文"
                lines.append("🎯 %s链路：识别[%s] %s → %s%s"
                             % (name, asr_txt, src, tgt_txt, warn))
            if lines:
                self._log("\n".join(lines) + "\n")
        except Exception:
            pass

    def _zone_keep(self):
        """每区最多保留的条数（**含当前这句**）。

        滑块值是「历史句数」0~5：0 = 只显示当前句（保留 1 条），5 = 当前 + 5 条历史。
        返回 1~6，供 _on_pipe_final 裁剪列表。
        """
        n = _safe_int(self.vr_history_var.get(), 2)
        return max(1, min(6, n + 1))

    # ---------------- 多语种房间（v1.24） ----------------
    def _on_room_toggle(self, *_):
        """勾选框 → multi_mode_var。"""
        try:
            self.multi_mode_var.set(MULTI_MODE_ROOM if self._room_on_var.get()
                                    else MULTI_MODE_FIXED)
        except Exception:
            pass
        self._sync_lang_ui()

    def _on_multi_mode_change(self, *_):
        """切换「固定目标 / 多语种房间」。"""
        try:
            self._room_on_var.set(self.multi_mode_var.get() == MULTI_MODE_ROOM)
        except Exception:
            pass
        if self.multi_mode_var.get() == MULTI_MODE_ROOM:
            self._room_hint_given = False
        self._sync_lang_ui()

    def _sync_lang_ui(self, *_):
        """维护语言相关控件的可用状态 + 「最终会翻成什么」的提示。

        规则（v1.32 修订）：
        - 勾了「多人多语种」→ **我说的话**那两处「翻成」由房间语言决定，禁用；
          **对方说的话**的「翻成」仍然**可编辑** —— 它就是「我的语言」，
          房间模式下对方说的话只翻成这一种，所以必须让用户能改。
        - 否则「翻成」都可选；只有选了「自定义」时「自定义语言名」才可填
        """
        room = (self.multi_mode_var.get() == MULTI_MODE_ROOM)
        try:
            if self._room_on_var.get() != room:
                self._room_on_var.set(room)
        except Exception:
            pass

        # 我说的话：房间模式下由房间语言决定
        for cb in (getattr(self, "_tgt_cb_s", None), getattr(self, "_tgt2_cb_s", None)):
            try:
                if cb is not None:
                    cb.configure(state="disabled" if room else "readonly")
            except Exception:
                pass
        # 对方说的话：房间模式下这就是「我的语言」，始终可改
        for cb in (getattr(self, "_their_tgt_cb_s", None),
                   getattr(self, "_their_tgt2_cb_s", None)):
            try:
                if cb is not None:
                    cb.configure(state="readonly")
            except Exception:
                pass

        want_custom = False
        for v in (self.src_var, self.my_tgt_var, self.their_tgt_var):
            try:
                if (v.get() or "").strip() == "自定义":
                    want_custom = True
            except Exception:
                pass
        entry = getattr(self, "_custom_tgt_entry_s", None)
        if entry is not None:
            try:
                entry.configure(state="normal" if want_custom else "disabled")
            except Exception:
                pass

        # 「我听到的语言」随**扬声器链路**的引擎变化（v1.69：原来读的是假开关 engine_var，
        # 且语言取的是麦克风那一份，两边配置不同时显示会骗人）
        lbl2 = getattr(self, "_their_src_lbl", None)
        if lbl2 is not None:
            try:
                if self.dual_spk_engine_var.get() == ENGINE_SONIOX:
                    lbl2.configure(text="自动检测（Soniox 会自己判断）")
                else:
                    lbl2.configure(text="%s（按「① 识别 → 扬声器识别语言」）"
                                        % (self.spk_lang_var.get() or "英语"))
            except Exception:
                pass

        lbl = getattr(self, "_resolved_lbl", None)
        if lbl is not None:
            try:
                th = self._peek_lang(self.their_tgt_var.get(), self.custom_tgt_var.get(), "中文")
                th_en = translator.LANGUAGE_NAMES.get(th) or th
                if room:
                    lbl.configure(
                        text="多人多语种：我说的话 → 按房间语言自动翻（最多 %s 种）"
                             " ｜ 对方说的话 → 只翻成 %s" % (self.room_max_var.get(), th_en),
                        foreground=UI_ACCENT)
                else:
                    my = self._peek_lang(self.my_tgt_var.get(), self.custom_tgt_var.get(), "英语")
                    my_en = translator.LANGUAGE_NAMES.get(my) or my
                    lbl.configure(text="实际发给 AI：我的译文→%s ｜ 对方译文→%s" % (my_en, th_en),
                                  foreground=UI_ACCENT)
            except Exception:
                pass

        self._refresh_room_label()

    def _room_clear(self):
        with self._room_lock:
            self.room_langs.clear()
        self._refresh_room_label()
        self._log("ℹ 已清空「房间语言」，下一次说话会重新累积\n")

    def _refresh_room_label(self):
        lbl = getattr(self, "_room_label", None)
        if lbl is None:
            return
        try:
            with self._room_lock:
                have = set(self.room_langs)
            langs = [x for x in translator.TARGET_LANGUAGE_OPTIONS if x in have]
            lbl.configure(text="当前房间语言：" + ("、".join(langs) if langs
                                                else "（还没收集到，说一句就自动累积）"))
        except Exception:
            pass

    def _room_targets_resolver(self, src_disp="", is_mic=True):
        """多语种房间模式：为「这一句」算出要翻成哪几种语言。

        ⚠ v1.32 关键修复（用户实测报的 bug）：
           原来两条链路共用同一个无方向回调，导致 **「对方说的话」也被当成
           「我要说给别人听」来扇出**。讯飞引擎没有语种检测，`,src` 会退回成
           「我的语言」（中文），于是「对方链路」的目标算成 `房间语言 − 中文` = **英语**
           —— 把听到的英语又翻成英语，中文压根不出现，表现就是「怎么还是英文在前」。

           正确语义（按方向分开）：
             · 麦克风链路（我说的话）→ 翻成房间里所有其它语言，让每个外国人都看得懂我；
             · 扬声器链路（对方说的话）→ **只翻成「我的语言」一种**，因为我只需要看懂他。

        Args:
            src_disp: 这条链路检测到的源语言显示名（Soniox 会给，讯飞为空）。
            is_mic: True = 麦克风链路（我说的话）；False = 扬声器链路（对方说的话）。
        """
        # ⚠ 「我的语言」= 我能看懂的语言 = 「对方说的话翻成」那一项，
        # 不是我说的语言（我可能用英语跟英国人说话，但我想看中文）。
        me = self._peek_lang(self.their_tgt_var.get(), self.custom_tgt_var.get(), "中文")
        src = (src_disp or "").strip()

        # 房间语言集合对两条链路都要累积：英国人说话时记下「英语」，
        # 这样我说中文时才知道该翻成英语给他看。
        with self._room_lock:
            if src:
                self.room_langs.add(src)
            # ⚠ v1.34 修 bug：以前这里**无条件** `add(me)`，于是「清空房间语言」
            #    刚清完，下一句（哪怕是对方链路）立刻又把「我的语言」填回去，
            #    用户看到的现象就是「这个按键没什么用」。
            #    现在只在「我说的是外语」时才把中文加进来 —— 那时它确实需要一个译文。
            if is_mic and src and me and src != me:
                self.room_langs.add(me)
            langs = set(self.room_langs)

        try:
            self.root.after(0, self._refresh_room_label)
        except Exception:
            pass

        # ── 对方说的话：只翻成「我的语言」，与房间里有几种语言无关 ──
        if not is_mic:
            return [me] if me else []

        # ── 我说的话：扇出到房间里除「我说的语言」以外的所有语言 ──
        if not src:
            # 讯飞没有语种检测 → 用「我说的语言」推算（这条兜底只对麦克风链路成立）
            src = self._peek_lang(self.src_var.get(), self.custom_src_var, me)
            if not self._room_hint_given:
                self._room_hint_given = True
                try:
                    self.root.after(0, lambda: self._log(
                        "ℹ 多语种房间：麦克风链路没有语种检测（讯飞只按固定语言识别），"
                        "按「我说的语言」推算要翻成哪几种；想自动识别说话语种请用 Soniox\n"))
                except Exception:
                    pass

        # 候选 = 房间语言 − {我说的语言}；如果我说的是外语，把「我的语言」也补进候选
        # （只在本次计算里补，不写回房间集合 —— 否则又会出现「清空后立刻被填回」）
        cand_pool = set(langs)
        if me and me != src:
            cand_pool.add(me)
        order = [me] + [x for x in translator.TARGET_LANGUAGE_OPTIONS if x != me]
        cand = sorted([x for x in cand_pool if x and x != src],
                      key=lambda x: order.index(x) if x in order else 999)
        cap = max(1, min(4, _safe_int(self.room_max_var.get(), 3)))
        picked = cand[:cap]
        # v1.63：把这次扇出的「源 → 目标」写进日志，便于排查"为什么少了一种语言"。
        # 同时在被上限截断时明确告警（房间 4 种语言但上限 3 → 必然少一种）。
        try:
            dropped = [x for x in cand[cap:] if x]
            msg = f"🎯 [房间] 源={src or '?'} → 目标={'/'.join(picked) if picked else '（无）'}"
            if dropped:
                msg += f"｜⚠ 已达上限 {cap} 种，未翻：{'/'.join(dropped)}（到「③ 翻译」调高上限）"
            self._log(msg + "\n")
        except Exception:
            pass
        return picked

    def _build_pipe_cfg(self, direction):
        is_mic = (direction == "mic")
        # v1.23 修 bug：单模式（只勾一边）必须读主界面的「识别引擎 / 目标语言」，
        # 原来无条件读「双模式」标签页的 dual_* 变量 —— 导致主界面的选择完全无效。
        single = not self._dual_on()
        if is_mic:
            src_kind = "mic"
            device = self.mic_var.get().strip()
        else:
            src_kind = "speaker"
            device = self.spk_var.get().strip()
        if single:
            # v1.74：单链路也按「当前监听方向」取 ② 链路页的引擎（不再读已废弃的 engine_var）
            eng = (self.dual_mic_engine_var if is_mic else self.dual_spk_engine_var).get()
            tgt_raw = self.tgt_var.get()
            tgt2_raw = self.tgt2_var.get()
        else:
            if is_mic:
                eng = self.dual_mic_engine_var.get()
                tgt_raw = self.dual_mic_target_var.get()
                tgt2_raw = self.dual_mic_target2_var.get()
            else:
                eng = self.dual_spk_engine_var.get()
                tgt_raw = self.dual_spk_target_var.get()
                tgt2_raw = self.dual_spk_target2_var.get()
        room = (self.multi_mode_var.get() == MULTI_MODE_ROOM)
        # v1.29：目标只按「方向」决定，不再区分单/双模式 ——
        # 麦克风链路 = 我说的话 → 翻成「我说的话翻成」；扬声器链路 = 对方说的话 → 翻成「对方说的话翻成」
        if is_mic:
            tgt_raw, tgt2_raw = self.my_tgt_var.get(), self.my_tgt2_var.get()
        else:
            tgt_raw, tgt2_raw = self.their_tgt_var.get(), self.their_tgt2_var.get()
        tgt = self._resolve_lang(tgt_raw, self.custom_tgt_var, "英语")
        tgt2 = "" if (not tgt2_raw or tgt2_raw == TGT2_NONE) else \
            self._resolve_lang(tgt2_raw, self.custom_tgt_var, "")
        # v1.69：识别语言按链路取 —— 我说中文、对方说日语时两边各认一种
        _lang_key = "mic_lang" if is_mic else "spk_lang"
        lang_name = self._rt.get(_lang_key) or (
            (self.mic_lang_var.get() if is_mic else self.spk_lang_var.get()) or "普通话")
        if lang_name not in LANG_MAP:
            lang_name = "普通话"
        lang_cfg = LANG_MAP.get(lang_name, {"ent": "sms16k"})
        # v1.91 关键修复（用户实测「一条译文都没有」的根因）：
        # 翻译的**源语言必须按链路取**：
        #   · 麦克风链路 = 我说的话 → 「我说的语言」(src_var)；
        #   · 扬声器链路 = 对方说的话 → 「我听到的语言」(spk 识别语言)。
        # 以前两条链路**无条件**都写 self.src_var（= 我说的语言），于是
        # 「对方说日语、我听日语、翻成中文」这条正常链路变成了
        # 「源=中文、目标=中文」→ 同语言 → 合理跳过 → 一条译文都不出，
        # 状态栏还误报「翻译失败：未知原因」。
        if is_mic:
            src_lang = self._resolve_lang(self.src_var.get(), self.custom_src_var, "中文")
        else:
            # 讯飞识别语言名（普通话/粤语/日语…）→ 翻译语言名（中文/粤语/日语…）
            src_lang = asr_lang_to_trans_lang(lang_name, "中文")
        follow = bool(is_mic and tgt == FOLLOW_OTHER)
        # 有第二目标时不能用 Soniox 内置翻译（一次只能译一种，切不了目标）
        builtin = bool(self.soniox_translate_var.get() and not follow and not tgt2 and not room)
        code = translator.LANGUAGE_CODES.get(tgt) if builtin else None
        if follow and self.soniox_translate_var.get():
            self._log("ℹ 麦克风链路目标是「跟随对方（自动）」，Soniox 内置翻译无法中途切换目标，"
                      "该链路已改用本程序 LLM 翻译\n")
        if tgt2 and self.soniox_translate_var.get():
            self._log(f"ℹ 已设置第二目标「{tgt2}」，该链路改用本程序 LLM 翻译"
                      "（Soniox 内置翻译一次只能译一种语言）\n")
        return {
            "source_kind": src_kind, "device_name": device, "engine": eng,
            "vad_threshold": _safe_float(self.thr_var.get(), 400.0),
            "vad_timeout": _safe_float(self.timeout_var.get(), 1.0),
            "vad_min_dur": _safe_float(self.min_var.get(), 0.6),
            "vad_max_dur": _safe_float(self.max_var.get(), 40.0),
            # v1.32：Soniox 流式「字数满就立刻上屏」的阈值（= 单条字幕字数上限）
            "flush_chars": _safe_int(self.vr_max_chars_var.get(), 400),
            # v1.33：实时更新排队间隔（秒）——越小越跟手，但翻译请求也越多
            "flush_mode": self.vr_flush_mode_var.get(),
            "live_gap": 0.4,   # v1.62：曾被硬编码成 1.8，覆盖了 v1.51 的 0.4
            "lang": lang_name, "lang_cfg": lang_cfg,
            "soniox_key": (self.soniox_key_var.get() or "").strip(),
            "soniox_model": self.soniox_model_var.get(),
            "soniox_proxy": self.soniox_proxy_var.get(),
            "soniox_translate": builtin,
            "target_lang_code": code,
            "src_lang": src_lang,
            "tgt_lang": (tgt if not follow else "英语"),
            "tgt_lang_resolver": (self._follow_target_resolver if follow else None),
            "tgt_lang2": tgt2,
            "tgt_lang2_resolver": None,
            # 多语种房间：按「这句话是什么语言」动态算目标（优先级高于上面两项）
            # ⚠ v1.32：必须把方向绑进去 —— 麦克风链路要扇出到多种语言，
            #    扬声器链路只翻成「我的语言」一种。共用无参回调会把方向搞反（见函数注释）。
            "targets_resolver": (
                ((lambda _src, _mic=is_mic: self._room_targets_resolver(_src, is_mic=_mic))
                 if room else None)
            ),
            "translator": self._pipe_translators.get(direction),
            "use_llm_translate": True,
            "asr": self._pipe_asr.get(direction),
            "vad_factory": SpeechDetector,
        }

    def _start_dual(self):
        """双模式启动：设备冲突校验 → 两条 SpeechPipeline。任何失败都不静默。"""
        enabled = {"mic": bool(self.mic_on_var.get()),
                   "spk": bool(self.spk_on_var.get())}
        if not any(enabled.values()):
            messagebox.showerror("双模式", "请至少启用一条链路（麦克风 或 扬声器）。")
            return
        mic_dev = self.mic_var.get().strip()
        spk_dev = self.spk_var.get().strip()
        if (enabled["mic"] and enabled["spk"] and mic_dev and spk_dev
                and self._norm_dev(mic_dev) == self._norm_dev(spk_dev)):
            messagebox.showerror("双模式设备冲突",
                                 f"麦克风链路与扬声器链路选了同一个设备：\n「{mic_dev}」\n\n"
                                 "请在下拉里分别选麦克风设备 / 扬声器设备。")
            self._log("❌ 双模式启动被拒绝：两条链路选了同一音频设备\n")
            return
        if enabled["mic"] and self._is_loopback_like(mic_dev):
            self._log("⚠ 麦克风链路设备疑似“扬声器回环/立体声混音”，可能收到本机播放的声音"
                      "形成自我循环；建议改用真实麦克风并戴耳机\n")

        self._follow_warned = False
        self._zone_top = []
        self._zone_bottom = []
        # v1.35：重启监听前取消「长句翻页」计时器，避免旧页残留
        try:
            self._vr_pages_cancel()
        except Exception:
            pass
        self._pipes = {}
        self._pipe_translators = {}
        self._pipe_asr = {}
        started = []
        for d, name in (("mic", "麦克风"), ("spk", "扬声器")):
            if not enabled[d]:
                continue
            try:
                self._pipe_translators[d] = Translator(LLMConfig(
                    base_url=self.base_url_var.get().strip(),
                    api_key=self.api_key_var.get().strip(),
                    model=self.model_var.get().strip(),
                    fallback=self.fallback_var.get().strip() or "AI 翻译"))
                self._pipe_asr[d] = XunfeiCloudASR()
                pipe = SpeechPipeline(name, d, on_final=self._on_pipe_final, logger=self._pipe_log)
                pipe.configure(self._build_pipe_cfg(d))
                ok, err = pipe.start()
            except Exception as e:  # noqa: BLE001
                ok, err = False, f"{type(e).__name__}: {e}"
            if not ok:
                self._log(f"❌ {name}链路启动失败：{err}\n")
                for p in self._pipes.values():
                    try:
                        p.stop()
                    except Exception:
                        pass
                self._pipes = {}
                messagebox.showerror("双模式启动失败", f"{name}链路启动失败：\n{err}")
                return
            self._pipes[d] = pipe
            started.append(f"{name}({self._dual_engine_label(d)})")
            self._log(f"🎧 {name}链路已启动（引擎 {self._dual_engine_label(d)}）\n")

        self._dual_active = True
        self._running = True
        self._log_link_plan()
        try:
            if self._router is not None:
                self._router.take_over_asr(True)
        except Exception:
            pass
        if self._rt.get("vr_enable") and self._vr is not None:
            try:
                self._vr.apply_config(self._vr_config())
            except Exception:
                pass
            threading.Thread(target=self._vr_start_async, daemon=True).start()
        # v1.36：开始监听后，同时监听 VRChat 的静音状态
        self._start_mute_listener()
        self._update_status_loop()
        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self._log(f"✅ 双模式已启动（{'+'.join(started)}）\n")
        self._set_status("● 监听中")

    def _stop_dual(self):
        try:
            self._chat_pages_cancel()
        except Exception:
            pass
        # v1.36：停止时关掉静音监听与翻页计时器，避免残留线程 / after 回调
        try:
            self._stop_mute_listener()
        except Exception:
            pass
        try:
            self._vr_pages_cancel()
        except Exception:
            pass
        for d, p in list(self._pipes.items()):
            try:
                p.stop()
            except Exception:
                pass
        self._pipes = {}
        self._pipe_translators = {}
        self._pipe_asr = {}
        self._dual_active = False
        try:
            if self._router is not None:
                self._router.set_typing(False)
                self._router.take_over_asr(False)
                self._router.close()
        except Exception:
            pass
        self._router = None
        try:
            if self._vr is not None:
                self._vr.shutdown()
        except Exception:
            pass

    def _sync_flush_hint(self):
        """常驻显示「满即上屏 / 实时更新」各自适合谁、代价多少（v1.34.1）。

        之前只显示"当前选中那条"的说明，用户看到的是「适合【单人】」，
        根本不知道还有「多人」这个选项 —— 所以改成两条一起列出来。
        """
        lbl = getattr(self, "_flush_hint", None)
        if lbl is None:
            return
        try:
            cur = self.vr_flush_mode_var.get()
            mark = lambda m: "▶ " if m == cur else "   "
            lbl.configure(
                text=(f"{mark('满即上屏')}满即上屏 —— 适合【单人】/ 长独白：攒满字数或说完才上屏，"
                      f"字幕不跳；API 最省（一句只翻一次）\n"
                      f"{mark('实时更新')}实时更新 —— 适合【多人】：边说边刷，不等对方说完；"
                      f"每 1.8 秒重翻，API 约 3~4 倍"),
                foreground=UI_FG)
        except Exception:
            pass

    def _vr_live_flags(self):
        """实时字幕「当前是否已开了一条」的标记（每个方向一份）。

        v1.33：SonioX 实时模式下，同一条字幕要反复替换而不是一直追加，
        否则边说边刷新会在头显里堆成几十行。
        """
        if not hasattr(self, "_vr_live_open"):
            self._vr_live_open = {"mic": False, "spk": False}
        return self._vr_live_open

    def _vr_show_for(self, direction: str) -> str:
        """该方向的字幕「显示内容」（v1.32：两个方向各一套）。

        · 我说的话 → 我要看自己的原文 + 译文，默认「双语」
        · 对方说的话 → 我只想看懂，不想看那串外语，默认「仅译文」
        任何一项没配/配错都回退到全局 show_mode，绝不留空。
        """
        key = "vr_mic_show" if direction == "mic" else "vr_spk_show"
        v = str(self._rt.get(key) or "").strip()
        if v in VR_SHOW_MODES:
            return v
        return self._rt.get("vr_show_mode", "双语")

    # ---------------- 闭麦暂停（v1.36） ----------------
    def _on_mute_changed(self, muted):
        """VRChat 静音状态变化（在监听线程里回调，必须快速返回）。"""
        self._muted = bool(muted)
        try:
            self._ui_queue.put(("mute", self._muted))
        except Exception:
            pass

    def _apply_mute_state(self, muted):
        """按静音状态暂停 / 恢复麦克风链路，并在日志里说清楚。"""
        pipe = (getattr(self, "_pipes", None) or {}).get("mic")
        try:
            if pipe is not None:
                pipe.set_paused(muted)
        except Exception:
            pass
        try:
            if muted:
                self.status_var.set("🔇 已闭麦（暂停翻译）")
                self._log("🔇 VRChat 已闭麦 → 暂停麦克风链路的识别与翻译\n")
            else:
                self.status_var.set("● 监听中")
                self._log("🎤 VRChat 已开麦 → 恢复识别与翻译\n")
        except Exception:
            pass

    def _start_mute_listener(self):
        """启动 OSC 静音监听（仅在启用「闭麦暂停」时）。"""
        self._stop_mute_listener()
        if not self.mute_pause_var.get():
            return
        try:
            port = _safe_int(self.mute_port_var.get(), osc_in.DEFAULT_LISTEN_PORT)
            self._mute_listener = osc_in.OSCMuteListener(
                port=port,
                on_change=self._on_mute_changed,
                logger=lambda m: self._ui_queue.put(("log", m)),
            )
            self._mute_listener.start()
        except Exception as e:  # noqa: BLE001
            self._mute_listener = None
            self._log(f"⚠ 静音监听启动异常：{e}\n")

    def _stop_mute_listener(self):
        try:
            if self._mute_listener is not None:
                self._mute_listener.stop()
                self._mute_listener = None
        except Exception:
            self._mute_listener = None
        self._muted = False

    # ---------------- ChatBox 长句分页（v1.37.1） ----------------
    def _chat_pages_cancel(self):
        j = getattr(self, "_chat_job", None)
        if j:
            try:
                self.root.after_cancel(j)
            except Exception:
                pass
        self._chat_job = None
        self._chat_pages = []
        self._chat_idx = 0

    def _sync_vr_with_chat(self, page):
        """把「原文 + ChatBox 当前这条」写进头显最后一条（v1.66）。

        用户要的是：头显上**先看到自己说的原话**（查有没有错字），
        下面跟着与 OSC **完全相同**的那一条译文，两边同一条、同一节奏。
        所以头显不再自己翻页，而是跟着 ChatBox 走。
        """
        try:
            direction, orig = getattr(self, "_chat_ctx", (None, ""))
            if not direction:
                return
            page = (page or "").strip()
            if not page:
                return
            # 头显**永远第一行是原文**（用户要对照自己说的有没有错字）：
            #  · 短句：这一条里已含原文 → 把原文剥出来放最上面，其余照旧；
            #  · 长句分条：这一条是纯译文 → 原文 + 这一条。
            if not orig:
                text = page
            elif orig in page:
                rest = page.replace(orig, "", 1).strip()
                text = (orig + "\n" + rest) if rest else orig
            else:
                text = orig + "\n" + page
            with self._zone_lock:
                zone = self._zone_top if direction == "mic" else self._zone_bottom
                if zone:
                    zone[-1] = text
                else:
                    zone.append(text)
                zones = self._build_zones_locked()
            # 头显跟随 ChatBox → 自己不再排翻页
            self._vr_pages_cancel(direction)
            self._vr_pages.pop(direction, None)
            self._push_zones_to_vr(zones)
        except Exception:
            pass

    def _chat_send_paged(self, raw_text, translated="", direction=None, orig=""):
        """把 ChatBox 文本按字数分页发送（v1.43：长句**优先只发译文**）。

        为什么绕开 `router.compose()`：它会在超长时「优先保译文」，
        结果长句在 ChatBox 里只剩一行外语（用户报的「只有法语」）。
        v1.37.1 改成先分页再逐页发；v1.43 再补一层：**双语装不下时，先省掉原文**，
        保证译文本身完整送达（用户原话：「把说的翻译显示完就行，原文无所谓」）。

        判定顺序（先省原文，再考虑分页）：
          1. 双语文本 ≤ cap → 原样一条发（不分页）；
          2. 双语 > cap 且**发出去的文本里确实含译文**：
             a. 译文 ≤ cap → 只发译文一条（原文省略）；
             b. 译文 > cap → 只对译文分页（页里不含原文）；
          3. 无译文（含「（翻译失败）」标记场景 / send_mode=仅原文）→ 按 raw 分页，
             与 v1.37.1 完全一致，标记不会被丢掉。

        Args:
            raw_text: 已由 ``osc_out._compose_text`` 合成好的待发文本。
            translated: 译文（可空）。为空或不在 raw 里时完全走原来的分页逻辑。

        Returns:
            bool：第一页是否发送成功。
        """
        text = (raw_text or "").strip()
        if not text:
            return False
        cap = _safe_int(self._rt.get("chat_max_chars", 140), 140)

        # v1.64：**不省略原文**。按「语言」分页：每一行 = 一种语言，
        # 行内超过 cap 才再切。原文与每种译文都会按顺序发出去。
        blocks = [ln.strip() for ln in text.split("\n") if ln.strip()]
        # 「（翻译失败）」不是一种语言，别让它单独占一条：并回上一块
        if len(blocks) > 1 and blocks[-1] in ("（翻译失败）", "(翻译失败)"):
            blocks[-2] = blocks[-2] + "\n" + blocks[-1]
            blocks.pop()
        # v1.67：**短句一条发完，不分页**。
        # 整段长度没超过一条上限时，多语言也在同一条里（原文+译文一起），
        # 只有长文才按语言/字数拆条，避免"短句也要等 5 秒看下一半"。
        if cap <= 0 or len(text) <= cap:
            pages = [text]
        else:
            pages = []
            for b in blocks:
                pages.extend(_split_by_chars(b, cap) or [b])
            if not pages:
                pages = [text]

        # v1.64：**队列式**发送。以前新句子会 cancel 掉还没发完的页，
        # 导致「前面的话没看完就被后面顶掉」；现在排到队尾，按节奏逐页发。
        if not getattr(self, "_chat_pages", None):
            self._chat_pages = []
            self._chat_idx = 0
        # v1.66：记住这句话的上下文（原文 + 方向），翻页时用它同步头显
        self._chat_ctx = (direction, (orig or "").strip())
        self._chat_pages.extend(pages)

        # v1.65：**积压上限**。头显只显示当前句，ChatBox 若无限排队就会越落越远，
        # 用户感知为"OSC 和头显不是同一句"。这里限制"还没发的页"最多 4 页
        # （约 4×翻页秒数），超出就丢弃最早的旧页，保证两边大致同步。
        _pending_cap = max(1, _safe_int(self._rt.get("chat_pending_cap", 4), 4))
        pending = len(self._chat_pages) - self._chat_idx
        if pending > _pending_cap:
            drop = pending - _pending_cap
            self._chat_pages = self._chat_pages[drop:]
            self._chat_idx = max(0, self._chat_idx - drop)
            try:
                self._log(f"⚠ ChatBox 落后过多，已丢弃最早 {drop} 页（保持与头显同步）\n")
            except Exception:
                pass

        # 已有翻页在进行 → 新页已入队，等它慢慢发完
        if getattr(self, "_chat_job", None) is not None:
            try:
                self._log(f"📥 ChatBox 排队 +{len(pages)} 页"
                          f"（队列共 {len(self._chat_pages)} 页）\n")
            except Exception:
                pass
            return True

        # 空闲 → 立刻发队首，并开始按间隔翻页
        ok = False
        first = self._chat_pages[0]
        try:
            ok = bool(self._router.send_text(first))
            if ok:
                self._log_sent_final(first)
                self._sync_vr_with_chat(first)
        except Exception:
            pass
        if len(self._chat_pages) > 1:
            self._chat_schedule()
            try:
                secs = self._rt.get("vr_page_secs", 5)
                self._log(f"📄 ChatBox 分 {len(self._chat_pages)} 页，每 {secs} 秒发一页"
                          "（原文与各语言都保留）\n")
            except Exception:
                pass
        else:
            # 只有一条 → 发完就结束，不留空队列/多余计时器
            self._chat_pages = []
            self._chat_idx = 0
        return ok

    def _chat_schedule(self):
        secs = _safe_int(self._rt.get("vr_page_secs", 5), 5)
        if secs <= 0 or not self._chat_pages:
            return
        try:
            self._chat_job = self.root.after(secs * 1000, self._chat_next)
        except Exception:
            pass

    def _chat_next(self):
        """发下一页；最后一页后停止（不循环）。"""
        try:
            idx = self._chat_idx + 1
            if idx >= len(self._chat_pages):
                self._chat_pages_cancel()
                return
            self._chat_idx = idx
            _page = self._chat_pages[idx]
            self._router.send_text(_page)
            self._log_sent_final(_page)
            self._sync_vr_with_chat(_page)
            self._chat_schedule()
        except Exception:
            self._chat_pages_cancel()

    def _vr_pages_cancel(self, direction=None):
        """取消「长句自动翻页」的计时器（新句子来了 / 停止监听 / 关闭程序时调用）。"""
        jobs = getattr(self, "_vr_page_jobs", None)
        if jobs is None:
            self._vr_page_jobs = jobs = {}
        keys = [direction] if direction else list(jobs.keys())
        for k in keys:
            j = jobs.pop(k, None)
            if j:
                try:
                    self.root.after_cancel(j)
                except Exception:
                    pass
        if direction is None:
            try:
                self._vr_pages.clear()
            except Exception:
                pass
            # v1.76：整体收尾时，一并清掉阅读窗口的待刷新 job
            try:
                self._vr_pending_cancel()
            except Exception:
                pass

    def _vr_pages_schedule(self, direction):
        """安排下一次翻页：默认 5 秒后翻下一页，翻到最后一页就停。"""
        jobs = getattr(self, "_vr_page_jobs", None)
        if jobs is None:
            self._vr_page_jobs = jobs = {}
        secs = _safe_int(self._rt.get("vr_page_secs", 5), 5)
        if secs <= 0:
            return
        try:
            jobs[direction] = self.root.after(secs * 1000,
                                              lambda d=direction: self._vr_pages_next(d))
        except Exception:
            pass

    def _vr_pages_next(self, direction):
        """翻到下一页并重新推屏；已经是最后一页就收工（不循环）。

        注意：这里**不判断 vr_enable** —— 分页状态必须照常推进，
        是否真的推到 SteamVR 由 `_push_zones_to_vr` 自己判断。
        （早期版本在这里 return，导致翻页永远不生效。）
        """
        try:
            cur = getattr(self, "_vr_pages", {}).get(direction)
            if not cur:
                return
            pages, idx = cur
            idx += 1
            if idx >= len(pages):
                self._vr_pages.pop(direction, None)
                self._vr_page_jobs.pop(direction, None)
                return
            self._vr_pages[direction] = [pages, idx]
            with self._zone_lock:
                zone = self._zone_top if direction == "mic" else self._zone_bottom
                if not zone:
                    return
                zone[-1] = pages[idx]
                zones = self._build_zones_locked()
            self._push_zones_to_vr(zones)
            self._vr_pages_schedule(direction)
        except Exception:
            pass

    def _push_zones_to_vr_hold(self, direction, zones):
        """新句切换前，让当前这一页**至少停留 page_secs 秒**再被顶掉（v1.65）。

        用户要"说完了让我再看几秒，别一满就切"。停留时长直接用「长句自动翻页」
        里的秒数（可自行设置）。翻页自身不走这里，避免把翻页也拖慢。
        """
        try:
            hold = _safe_int(self._rt.get("vr_page_secs", 5), 5)
            now = time.time()
            ts = getattr(self, "_vr_last_push_ts", None)
            if ts is None:
                ts = self._vr_last_push_ts = {}
            wait = hold - (now - float(ts.get(direction, 0) or 0))
            if wait <= 0.2:
                self._push_zones_to_vr(zones)
                ts[direction] = time.time()
                return
            jobs = getattr(self, "_vr_push_jobs", None)
            if jobs is None:
                jobs = self._vr_push_jobs = {}
            old = jobs.get(direction)
            if old:
                try:
                    self.root.after_cancel(old)
                except Exception:
                    pass

            def _fire():
                try:
                    self._vr_push_jobs.pop(direction, None)
                    self._push_zones_to_vr(zones)
                    self._vr_last_push_ts[direction] = time.time()
                except Exception:
                    pass

            jobs[direction] = self.root.after(max(1, int(wait * 1000)), _fire)
        except Exception:
            try:
                self._push_zones_to_vr(zones)
            except Exception:
                pass

    def _push_zones_to_vr(self, zones):
        """把 zones 推到 SteamVR（上下分离优先，失败回退单面板）。翻页与常态共用。"""
        try:
            if self._vr is not None and self._rt.get("vr_enable") and self._vr.is_active:
                _done = False
                if getattr(self._vr, "split_enabled", False):
                    try:
                        _top = (zones.get("top") or {}).get("lines", []) if isinstance(zones, dict) else []
                        _bot = (zones.get("bottom") or {}).get("lines", []) if isinstance(zones, dict) else []
                        _done = self._vr.update_dual_split(_top, _bot)
                    except Exception:
                        _done = False
                if not _done:
                    try:
                        self._vr.update_dual(zones)
                    except Exception:
                        pass
        except Exception:
            pass

    @staticmethod
    def _vr_dwell_secs(text: str) -> float:
        """一句字幕至少停留多久：按字数估算阅读时间，钳在 1.2~4.0 秒。"""
        n = len("".join(str(text or "").split()))
        return max(1.2, min(4.0, 1.0 + n / 8.0))

    def _vr_pending_cancel(self, direction=None):
        """v1.76：取消阅读窗口的待刷新 after，并清空暂存。"""
        dirs = [direction] if direction in ("mic", "spk") else ["mic", "spk"]
        for d in dirs:
            job = self._vr_pending_job.get(d)
            if job:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
            self._vr_pending_job[d] = None
            self._vr_pending[d] = None
            self._vr_hold_until[d] = 0.0

    def _pingpong_zone(self, direction: str, orig: str, trans: str, live=None):
        """把一次识别结果写进对应分区。

        Args:
            live: v1.33 实时模式控制
                · None       —— 追加一条（默认，讯飞 / 满即上屏）
                · "update"   —— 实时中间结果：这条还没开就新开一条，已经开着就**替换**它
                · "seal"     —— 实时收尾：用最终结果替换那条实时字幕，然后封口
        """
        mode = self._vr_show_for(direction)
        # v1.65：**头显固定「原文在上」**（先看自己说了什么、有没有错字，
        # 译文依次在下面）。ChatBox 仍走用户设置的 bilingual_order（默认译文在上）。
        text = osc_out._compose_text(orig, trans, mode, "")
        if not text:
            return
        # v1.76/v1.77：阅读窗口门控。只有「不留历史」(_zone_keep()<=1) 时才需要停留；
        # 有历史句时上一句本就在屏上，窗口应清零并立即上屏（运行中改滑块也即时生效）。
        _keep = 1
        try:
            _keep = int(self._zone_keep())
        except Exception:
            _keep = 1
        _hold = float(self._vr_hold_until.get(direction, 0.0) or 0.0)
        if _keep > 1 and (_hold or self._vr_pending_job.get(direction)):
            self._vr_hold_until[direction] = 0.0
            try:
                self._vr_pending_cancel(direction)
            except Exception:
                pass
            _hold = 0.0
        if _hold > time.time():
            self._vr_pending[direction] = (orig, trans, live)
            if not self._vr_pending_job.get(direction):
                _wait_ms = max(50, int((_hold - time.time()) * 1000) + 30)

                def _flush(d=direction):
                    self._vr_pending_job[d] = None
                    item = self._vr_pending.get(d)
                    self._vr_pending[d] = None
                    # 计时器到点即视为窗口已过（防秒级抖动导致又被打回缓冲）
                    self._vr_hold_until[d] = 0.0
                    if item:
                        try:
                            self._pingpong_zone(d, item[0], item[1], item[2])
                        except Exception:
                            pass

                self._vr_pending_job[direction] = self.root.after(_wait_ms, _flush)
            return
        # 走到这里说明窗口已过 / 本不该缓冲：清掉可能残留的 pending job，避免重复上屏
        _job = self._vr_pending_job.get(direction)
        if _job:
            try:
                self.root.after_cancel(_job)
            except Exception:
                pass
            self._vr_pending_job[direction] = None
            self._vr_pending[direction] = None
        cap = _safe_int(self._rt.get("vr_max_chars", 400), 400)

        # v1.60：**update（还在说）与 seal（说完了）必须分开**。
        # 旧版把两者混成 is_live，导致定稿也被截尾（丢字）、pages 恒空
        # （5 秒翻页永不触发，也就没有"当前页"可以整体加粗）。
        is_updating = (live == "update")
        pages = None
        if is_updating:
            # 边说边刷：一条字幕里塞不下就把前面的字顶掉（避免头显疯狂堆行）
            if cap > 0 and len(text) > cap:
                text = text[-cap:]
            parts = [text]
        else:
            # v1.62：**按语言分页** —— 一行 = 一种语言（原文 / 译文…），
            # 每种语言独占一页，页面顺序就是字幕的上下顺序；
            # 只有某一种语言本身超过 page_chars 时，才把那种语言内部再切成多页
            # （例如英文长句占两页，之后马来语一页、泰语一页、中文一页）。
            # 先显示第 1 页，之后每 page_secs 秒翻下一页（翻到最后一页停）。
            page_chars = _safe_int(self._rt.get("vr_page_chars", 144), 144)
            # v1.65：**头显同屏显示**（原文 + 各语言译文一起），不再一语言一页。
            # 只有整段超过 page_chars 才按字数切页（长句仍然翻页）。
            if page_chars > 0 and len(text) > page_chars:
                pages = _split_by_chars(text, page_chars)
            if pages:
                parts = [pages[0]]
            else:
                parts = _split_by_chars(text, cap) or [text]

        with self._zone_lock:
            zone = self._zone_top if direction == "mic" else self._zone_bottom
            opened = bool(self._vr_live_flags().get(direction))
            if live in ("update", "seal") and opened and zone:
                zone[-1] = parts[0]                      # 替换那条实时字幕
            else:
                for p in parts:
                    zone.append(p)
            if live == "update":
                self._vr_live_open[direction] = True
            elif live == "seal":
                self._vr_live_open[direction] = False
            # 一条长句被切成 N 条时，至少要留 N 条，否则前面的分条会被历史裁剪掉 = 丢字
            keep = max(int(self._rt.get("zone_keep", 1)), len(parts))
            self._trim_zone(zone, keep)
            zones = self._build_zones_locked()

        # v1.76/v1.77：这一句已上屏 → 算一个阅读窗口；窗口内下一句只暂存不显示
        #   seal = 实时定稿（说完了）；None = 整句一次到达（讯飞/满即上屏）→ 都算"定稿"
        #   update = 同一句还在刷新 → 不设窗口（否则自己卡自己）
        # v1.77：hstory_per_zone≥1 时上一句本就留在屏上，再拖是纯延迟 → 窗口清零。
        if live in ("seal", None):
            try:
                if self._zone_keep() <= 1:
                    self._vr_hold_until[direction] = time.time() + self._vr_dwell_secs(text)
                else:
                    self._vr_hold_until[direction] = 0.0
                    self._vr_pending_cancel(direction)
            except Exception:
                pass

        # 长句翻页：记住这一条的所有页，并（重新）开始计时
        self._vr_pages_cancel(direction)
        if pages and len(pages) > 1:
            self._vr_pages[direction] = [pages, 0]
            self._vr_pages_schedule(direction)
        else:
            self._vr_pages.pop(direction, None)
        # 推到头显（上下分离优先，失败自动回退单面板双区）
        # v1.65：**单页新句**走"至少停留 N 秒"再顶掉上一句；
        # 中间态（update）与多页长句立即推 —— 后者本来就有翻页停留，
        # 若也延迟会导致"计时器先翻页、首页还没显示"的跳页问题。
        if live != "update" and not (pages and len(pages) > 1):
            try:
                self._push_zones_to_vr_hold(direction, zones)
            except Exception:
                pass
            return
        try:
            if self._vr is not None and self._rt.get("vr_enable") and self._vr.is_active:
                _done = False
                if getattr(self._vr, "split_enabled", False):
                    try:
                        _top = (zones.get("top") or {}).get("lines", []) if isinstance(zones, dict) else []
                        _bot = (zones.get("bottom") or {}).get("lines", []) if isinstance(zones, dict) else []
                        _done = self._vr.update_dual_split(_top, _bot)
                    except Exception:
                        _done = False
                if not _done:
                    try:
                        self._vr.update_dual(zones)
                    except Exception:
                        pass
        except Exception:
            pass

    def _want_chat_now(self, direction):
        """这条结果是否应当**现在**就发进 VRChat 聊天框。

        ⚠ 本方法跑在**识别线程**上，因此**只读 ``self._rt`` 快照**，绝不碰任何 Tk 变量
        （跨线程读 Tk 会抛 RuntimeError，把整句字幕和 OSC 一起吞掉）。

        Args:
            direction: ``"mic"``（我说的话）或 ``"spk"``（对方说的话）。

        Returns:
            bool: True = 立刻发；False = 不发（手动确认模式下先停在界面上）。
        """
        rt = getattr(self, "_rt", None) or {}
        # 手动确认模式（④ 输出关掉「译完自动发」）：一律不发，等用户点「发送到聊天框」。
        # 老配置 / 老运行时快照缺这个键时兜底成 True（=保持「译完立刻发」的老行为），
        # 绝不能 KeyError 崩在识别线程上。
        if not bool(rt.get("auto_send_on_final", True)):
            return False
        # 自动模式：完全沿用原有的方向门控（spk 方向要显式打开 spk_to_osc 才发）。
        return (direction == "mic"
                or bool(rt.get("spk_to_osc", False)))

    def _on_pipe_final(self, direction, orig, trans, detected, engine, live=None):
        """SpeechPipeline 回调（识别线程）→ 分区 + 仅 mic 走 OSC + 上下双区字幕。"""
        try:
            orig = (orig or "").strip()
            if not orig:
                return
            trans = (trans or "").strip()
            # ---- v1.91：判定「本应翻译却没有译文」→ 让失败显形（不许静默降级）----
            _rt = getattr(self, "_rt", None) or {}
            _pipes = getattr(self, "_pipes", None) or {}
            pipe = _pipes.get(direction)
            # v1.91 修 bug（用户实测：状态栏红字「未知原因」）：
            # 停止监听后旧识别线程还会吐几条残留回调，此时 `_pipes` 已被清空 →
            # `pipe is None` → `_pcfg={}` → translation_expected 恒为 True →
            # 译文为空 → 必然判「翻译失败：未知原因」，且这个红字会一直挂着
            #（因为之后不会再有译文来清除它）。已停止就干脆丢掉，不进入任何判定。
            if pipe is None and not getattr(self, "_dual_active", False) \
                    and not getattr(self, "_running", False):
                self._log_throttled(
                    f"ℹ 收到一条停止后的残留回调（{direction}），已忽略\n",
                    key="pipe_residual_stopped", interval=60.0)
                return
            if pipe is None:
                # 还没登记进 `_pipes`（`pipe.start()` 之后才赋值，中间有窗口）
                # 或单链路/测试桩场景：**没有链路配置就不能断言「本该翻译」**。
                self._log_throttled(
                    f"ℹ 收到一条停止后的残留回调（{direction}），已忽略翻译失败判定\n",
                    key="pipe_residual_nopipe", interval=60.0)
            _pcfg = getattr(pipe, "_cfg", None) or {}
            # v1.91：`pipe is not None` 是硬前提 —— 没有链路对象就没有配置，
            # 也就无从判断「本该翻译」，绝不能据此点亮红色失败状态。
            translation_expected = (pipe is not None
                                    and bool(_rt.get("translate_enable", False))
                                    and bool(_pcfg.get("use_llm_translate", True)))
            if translation_expected:
                _src = (detected or _pcfg.get("src_lang")
                        or _rt.get("src_lang") or "").strip()
                _tgt = (_pcfg.get("tgt_lang") or "").strip()
                if _src and _tgt and _src == _tgt:
                    translation_expected = False     # 源=目标 → 无需翻译，不算失败
            # v1.85：多语种房间模式下「对方说的语言 == 我的语言 → 不需要翻译」是**正常**情况，
            # 不该报失败。SpeechPipeline 上已提供 last_trans_skipped（True = 合理地没翻译）。
            # 用带默认值的 getattr 防御：某些桩对象没有这个属性，直接取会 AttributeError
            # 崩在识别线程里，把整句字幕和 OSC 一起吞掉。
            trans_failed = bool(translation_expected and (not trans)
                                and not getattr(pipe, "last_trans_skipped", False))
            if trans_failed:
                reason = getattr(pipe, "last_trans_error", "") or "未知原因"
                self._trans_skip_note = ""
                _on_fail = getattr(self, "_on_trans_failed", None)
                if _on_fail is not None:
                    _on_fail(reason)
                else:
                    self._trans_fail_reason = reason
            elif trans:
                self._trans_fail_reason = ""         # 成功一次即清除红色状态
                self._trans_skip_note = ""
            elif pipe is not None and bool(getattr(pipe, "last_trans_skipped", False)):
                # v1.91：**合理地不翻译**（同语言 / 房间模式对方说我的语言）：
                # 清掉可能残留的红色失败状态，改为状态栏的非错误提示。
                # 不这么做的话，一次真失败留下的红字会永久挂着 —— 用户实测
                # 看到的就是「连续几十条只有原文 + 红字未知原因」。
                self._trans_fail_reason = ""
                self._trans_skip_note = (
                    str(getattr(pipe, "last_skip_reason", "") or "").strip()
                    or "同语言，无需翻译")
            # v1.91：「对方的话不发聊天框」是**设计如此**，但界面以前一句提示都没有，
            # 用户以为「连 OSC 都不发了」。同一进程只提示一次，不刷屏。
            if (direction == "spk" and not bool(_rt.get("spk_to_osc", False))
                    and not getattr(self, "_spk_no_osc_hinted", False)):
                self._spk_no_osc_hinted = True
                self._log("ℹ 当前设置不把「对方的话」发到聊天框"
                          "（可在设置 ④ 输出里打开 spk_to_osc）；"
                          "对方的译文仍会显示在字幕里\n")
            # v1.51：实时中间结果**不发给 ChatBox**。
            # 两个理由，实测出来的：
            #   ① 0.4 秒一次半句，别人看到的是不断被改写的残缺句子；
            #   ② Chatbox.send() 有 1.5 秒节流（内部 time.sleep），而这条路径跑在
            #      **识别线程**上 —— 每发一次就把识别卡 1.1~1.5 秒，字幕反而更卡。
            # 中间结果只刷 VR 字幕，ChatBox 留给封口的最终句。
            # v1.84：双模式下 spk_to_osc 之前**完全没读**——同时勾选麦克风+扬声器时
            # （dual.enable 默认 True），用户勾上「把扬声器内容也发到聊天框」被静默忽略。
            # 单链路在 v1.79 就修了同一个洞，这里漏了。
            # 手动确认模式：把这一句存成「当前待发送句」（识别线程只写普通属性，安全）。
            # live="update" 是实时中间结果，不当作待发送句。
            if live != "update":
                self._pending_send = {"direction": direction,
                                      "orig": orig,
                                      "trans": trans}
                if self._manual_send_mode():
                    try:
                        self.root.after(0, lambda d=direction, o=orig, t=trans:
                                        self._sync_manual_result(d, o, t))
                    except Exception:
                        pass
            if ((direction == "mic"
                    or bool(self._rt.get("spk_to_osc", False))) and live != "update"
                    and self._want_chat_now(direction)):
                # ChatBox 用**全局**发送模式（这是别人看到的内容），
                # 与 VR 字幕的显示模式无关 —— v1.32 起两者彻底分开。
                if self._rt.get("osc_enable") and self._router is not None:
                    try:
                        # v1.37.1：绕开 router.compose() 的「超长只留译文」截断，
                        # 先用未截断的双语文本分页，再逐页发（否则长句只剩外语）
                        # v1.85：mark_failed 固定 False —— 这段文本会**广播给整个房间**，
                        # 陌生人也会看到「（翻译失败）」。失败只留在状态栏红字 + 日志里。
                        _raw = osc_out._compose_text(
                            orig, trans, self._rt.get("send_mode", "双语"),
                            self._rt.get("bilingual_order", ""),
                            mark_failed=False)
                        # v1.43：把译文一起传进去 —— 长句双语装不下时只发译文，
                        # 保证译文完整（原文可省）
                        self._chat_send_paged(_raw, trans, direction=direction, orig=orig)
                    except Exception as e:  # noqa: BLE001
                        # v1.84：原来这里是裸 pass —— 双模式 ChatBox 发不出去时一个字都看不到
                        try:
                            self.root.after(0, lambda m=str(e): self._log(
                                f"❌ 双模式 ChatBox 发送失败：{m}\n"))
                        except Exception:
                            pass
            # 两个方向共用：按方向取显示模式 → 按字数上限切条 → 推到头显
            self._pingpong_zone(direction, orig, trans, live)
            # 读「对应链路」自己的 Translator 耗时（每路独立实例，绝不能读错）
            el = 0.0
            try:
                _tr = self._pipe_translators.get(direction)
                if _tr is not None:
                    el = float(_tr.last_elapsed)
            except Exception:
                pass
                el = 0.0
            self.root.after(0, lambda: self._log_pipe_block(
                direction, orig, trans, detected, engine, el))
        except Exception as e:  # noqa: BLE001
            try:
                self.root.after(0, lambda m=str(e): self._log(f"❌ 双模式分发异常：{m}\n"))
            except Exception:
                pass

    def _build_zones_locked(self):
        top = []
        for c in self._zone_top:
            top.extend(str(c).split("\n"))
        bot = []
        for c in self._zone_bottom:
            bot.extend(str(c).split("\n"))
        return {"top": {"title": "我", "lines": top},
                "bottom": {"title": "对方", "lines": bot}}

    def _dual_target_current(self, direction):
        if direction == "mic":
            t = self.dual_mic_target_var.get()
            if t == FOLLOW_OTHER:
                sp = self._pipes.get("spk")
                if sp is not None:
                    return translator.language_from_iso(sp.last_detected_lang) or "英语"
            return t
        return self.dual_spk_target_var.get()

    def _log_pipe_block(self, direction, orig, trans, detected, engine, elapsed=0.0):
        try:
            label = "【我】" if direction == "mic" else "【对方】"
            extra = ""
            if detected:
                extra = f"（{detected}→{self._dual_target_current(direction)}）"
            self._log(f"\n{label}{extra} 原文: {orig}\n")
            if trans:
                # v1.81：标出「谁翻的」——免费引擎优先，否则用户配的 AI 服务商
                _src = ""
                try:
                    _tr = self._pipe_translators.get(direction)
                    _src = str(getattr(_tr, "last_fallback", "") or "").strip()
                except Exception:
                    _src = ""
                if not _src:
                    try:
                        _src = str(self._rt.get("provider", "") or "").strip()
                    except Exception:
                        _src = ""
                if elapsed:
                    if _src:
                        self._log(f"{label} 译文[{_src}·{elapsed:.1f}s]: {trans}\n")
                    else:
                        self._log(f"{label} 译文[{elapsed:.1f}s]: {trans}\n")
                else:
                    self._log(f"{label} 译文: {trans}\n")
        except Exception:
            pass

    # ---------------- 生命周期 ----------------
    def start(self):
        if self._running:
            return
        # 一个监听对象都没勾 → 明确报错，不静默
        if not (self.mic_on_var.get() or self.spk_on_var.get()):
            try:
                messagebox.showerror("未选择监听对象",
                                     "请至少勾选一个监听对象（麦克风 / 扬声器）。")
            except Exception:
                pass
            self._log("❌ 未勾选任何监听对象，已取消启动\n")
            return
        self._ensure_components()
        self._apply_runtime()
        # v1.91：新一次监听不继承上一次的「合理跳过」提示 / OSC 一次性提示
        # （_trans_fail_reason 保持原语义：成功一次才清除，避免掩盖真问题）
        self._trans_skip_note = ""
        self._spk_no_osc_hinted = False

        # v1.74：翻译未启用但看起来用户是想翻译的（填了 Key / 选了免费引擎）→ 醒目提示
        try:
            _api_key = str(self.api_key_var.get() or "").strip()
            _fb_mode = str(self.fallback_var.get() or "AI 翻译")
            if (not self._rt.get("translate_enable")) and (_api_key or _fb_mode != "AI 翻译"):
                self._log("⚠ 翻译未启用（③ 翻译页「启用翻译」未勾选），本次只显示识别原文\n")
        except Exception:
            pass

        # ── 灰度开关：dual 开启 → 两条 SpeechPipeline；关闭 → 完全走旧单链路（等价 v1.14）──
        if self._dual_on():
            self._start_dual()
            return
        self._dual_active = False

        # 确定本次生效的识别引擎（冻结，供音频/识别线程安全读取，不碰 Tk）
        self._soniox_fail_popup_shown = False
        # v1.74：单链路按「当前监听方向」取 ② 链路页引擎（engine_var 仅兼容旧配置，不作决策）
        _dir = "spk" if self._rt.get("source_type") == "speaker" else "mic"
        _ev = self.dual_spk_engine_var if _dir == "spk" else self.dual_mic_engine_var
        requested = "soniox" if _ev.get() == ENGINE_SONIOX else "xunfei"
        self._active_engine = requested
        self._active_soniox_translate = False
        self._soniox = None
        if requested == "soniox":
            if not self._start_soniox():
                # 失败：临时回退讯飞（仅本会话生效；下次开始监听仍按 UI 设置尝试 Soniox）
                self._active_engine = "xunfei"
                self._rt["engine"] = "xunfei"

        # 后台预注册讯飞 uid（仅讯飞引擎需要；不阻塞 UI）
        if self._active_engine == "xunfei" and not self._asr.uid:
            threading.Thread(target=self._pre_register, daemon=True).start()

        # 打开音频源：麦克风（sounddevice）或扬声器回环（soundcard）
        if not self._open_audio_source():
            return

        # 通知 AI_Talk 接管外部 ASR
        try:
            self._router.take_over_asr(True)
            self._log(f"📡 AI_Talk 已接管 ASR（端口 {self.aitalk_port_var.get()}）\n")
        except Exception as e:
            self._log(f"⚠ AI_Talk 未连接: {e}\n")

        # 清空队列，启动线程
        self._drain(self._audio_queue)
        self._drain(self._segment_queue)
        self._drain(self._soniox_boundary_queue)
        self._running = True
        self._stop_event.clear()
        self._vad_thread = threading.Thread(target=self._vad_loop, daemon=True)
        self._recog_thread = threading.Thread(target=self._recognize_worker, daemon=True)
        self._vad_thread.start()
        self._recog_thread.start()
        self._update_status_loop()

        # VR 头显字幕（后台线程启动，避免 SteamVR 初始化阻塞 UI；须在 _running=True 之后）
        if self._rt.get("vr_enable") and self._vr is not None:
            try:
                self._vr.apply_config(self._vr_config())
            except Exception:
                pass
            threading.Thread(target=self._vr_start_async, daemon=True).start()

        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        if self._active_engine == "soniox":
            eng_desc = "Soniox（自动多语言）"
        else:
            eng_desc = f"讯飞·语言 {self._rt['lang']}"
        self._log(f"✅ 已启动 · 引擎 {eng_desc} · 翻译={'开' if self._rt['translate_enable'] else '关'}"
                  f" · OSC={'开' if self._rt['osc_enable'] else '关'}\n")
        self._set_status("● 监听中")

    def stop(self):
        # v1.76：先取消阅读窗口的待刷新 job，避免关闭后还有 after 在跑
        try:
            self._vr_pending_cancel()
        except Exception:
            pass
        if not self._running:
            return
        if self._dual_active:
            self._running = False
            try:
                self._stop_dual()
            except Exception as e:  # noqa: BLE001
                self._log(f"⚠ 停止双模式异常：{e}\n")
            self.start_btn.config(state="normal")
            self.stop_btn.config(state="disabled")
            self._set_status("● 已停止")
            self._log("⏹ 已停止（双模式）\n")
            return
        self._running = False
        self._stop_event.set()
        if self._stream:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        # 收敛扬声器回环采集线程（循环检测 _stop_event 后自行退出）
        if self._spk_thread is not None:
            try:
                self._spk_thread.join(timeout=2)
            except Exception:
                pass
            self._spk_thread = None
        # 收敛线程（识别线程最长受网络 deadline 约束）
        for th in (self._vad_thread, self._recog_thread):
            if th is not None:
                try:
                    th.join(timeout=2)
                except Exception:
                    pass
        self._vad_thread = None
        self._recog_thread = None
        # 关闭 Soniox 长连接（发送空文本帧优雅结束）
        try:
            if self._soniox is not None:
                self._soniox.stop()
        except Exception:
            pass
        self._soniox = None
        self._active_soniox_translate = False
        # 通知 AI_Talk 释放 + 关闭 OSC
        try:
            if self._router is not None:
                self._router.set_typing(False)
                self._router.take_over_asr(False)
                self._router.close()
        except Exception:
            pass
        self._router = None
        # 关闭 VR 字幕（销毁 overlay + 释放 SteamVR）
        try:
            if self._vr is not None:
                self._vr.shutdown()
        except Exception:
            pass
        self.start_btn.config(state="normal")
        self.stop_btn.config(state="disabled")
        self._set_status("● 已停止")
        self._log("⏹ 已停止\n")

    @staticmethod
    def _drain(q):
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                return

    def _pre_register(self):
        try:
            self._asr.register_device()
            if self._asr.uid:
                self.root.after(0, lambda: self._log(f"🔑 讯飞云已连接 · uid = {self._asr.uid}\n"))
            else:
                self.root.after(0, lambda: self._log("⚠ 讯飞云注册未返回 uid，识别时重试\n"))
        except Exception as e:
            self.root.after(0, lambda: self._log(f"⚠ 讯飞云注册失败: {e}\n"))

    # ---------------- 音频回调 ----------------
    def _audio_cb(self, indata, frames, time_info, status):
        if not self._running:
            return
        if self._dual_active:
            # 灰度：dual 模式下音频由各 SpeechPipeline 自行采集，旧回调不参与
            return
        # RawInputStream 回调的 indata 是 cffi buffer，必须 bytes(indata)
        chunk = bytes(indata)
        # 始终入队：识别在独立线程进行，音频不丢（B3）
        self._audio_queue.put(chunk)
        # Soniox：持续推流（音频实时在服务端处理，VAD 只负责断句）
        if self._runtime_engine() == "soniox" and self._soniox is not None:
            try:
                self._soniox.feed(chunk)
            except Exception:
                pass
        try:
            seg = chunk[:640]
            self._rms_holder["val"] = float(np.sqrt(np.mean(
                np.frombuffer(seg, np.int16).astype(np.float64) ** 2)))
        except Exception:
            pass

    def _runtime_engine(self) -> str:
        """当前生效的识别引擎（start() 时冻结）。音频/识别线程安全读取，不碰 Tk 变量。"""
        return getattr(self, "_active_engine", "xunfei") or "xunfei"

    def _get_vad_params(self):
        return (_safe_float(self.thr_var.get(), 400.0),
                _safe_float(self.timeout_var.get(), 1.0),
                _safe_float(self.min_var.get(), 0.3),
                _safe_float(self.max_var.get(), 40.0))

    # ---------------- VAD 线程 ----------------
    def _vad_loop(self):
        """消费音频 → VAD → 触发段放入识别队列（不阻塞）。"""
        thr, timeout, min_dur, max_dur = self._get_vad_params()

        # 自适应噪声校准（1.5s 取中位 RMS）
        noise_rms_list = []
        deadline = time.time() + 1.5
        while time.time() < deadline and not self._stop_event.is_set():
            try:
                r = float(np.sqrt(np.mean(
                    np.frombuffer(self._audio_queue.get_nowait(), np.int16).astype(np.float64) ** 2)))
                noise_rms_list.append(r)
            except queue.Empty:
                time.sleep(0.01)
        if noise_rms_list:
            noise_med = float(np.median(noise_rms_list))
            auto_thr = min(max(thr, noise_med + 80.0), 700.0)
            if auto_thr > thr:
                self.root.after(0, lambda nm=noise_med, a=thr, b=auto_thr: self._log(
                    f"🌡 噪声中位 RMS={nm:.0f} → 阈值 {a:.0f}→{b:.0f}\n"))
                thr = auto_thr

        detector = SpeechDetector(silence_threshold=thr, silence_timeout=timeout,
                                  min_duration=min_dur, max_duration=max_dur)
        self._rms_holder["thr"] = thr
        self.root.after(0, lambda t=thr, to=timeout, mn=min_dur, mx=max_dur: self._log(
            f"🎚 阈值={t:.0f} 静音超时={to}s 最小={mn}s 最大={mx}s\n"))

        while not self._stop_event.is_set():
            try:
                chunk = self._audio_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            detector.feed(chunk)
            self._rms_holder["state"] = detector.state
            while detector.has_trigger():
                pcm = detector.pop_trigger()
                if self._runtime_engine() == "soniox":
                    # Soniox：音频已实时推流，这里只通知识别线程断句收尾
                    try:
                        self._soniox_boundary_queue.put_nowait(True)
                    except queue.Full:
                        pass
                else:
                    pcm = b"\x00" * (int(SAMPLE_RATE * PAD_FRONT_MS / 1000) * 2) + pcm
                    self._enqueue_segment(pcm)

    def _enqueue_segment(self, pcm: bytes):
        """把待识别语音段放入队列；满则丢最旧，保证不阻塞 VAD。"""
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

    # ---------------- 识别线程（B3：独立线程，音频不丢） ----------------
    def _recognize_worker(self):
        while not self._stop_event.is_set():
            if self._runtime_engine() == "soniox":
                # Soniox：等 VAD 断句信号，再向服务端收尾取文本
                try:
                    self._soniox_boundary_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                self._process_soniox_segment()
            else:
                try:
                    pcm = self._segment_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                self._process_segment(pcm)

    def _process_segment(self, pcm: bytes):
        """包装：处理期间置忙标，结束后恢复监听状态。"""
        self._busy = True
        try:
            self._process_segment_impl(pcm)
        finally:
            self._busy = False
            self._set_status("● 监听中")

    def _process_soniox_segment(self):
        """Soniox 一次断句：向服务端收尾 → 取 (原文, 译文) → 交共用处理。"""
        self._busy = True
        try:
            self._set_status("● 识别中…")
            soniox = self._soniox
            if soniox is None:
                return
            try:
                orig, trans = soniox.finalize()
            except Exception as e:
                self.root.after(0, lambda m=str(e): self._log(f"❌ Soniox 收尾异常: {m}\n"))
                return
            orig = (orig or "").strip()
            if not orig:
                return
            hint = ""
            try:
                iso = (soniox.last_language or "").strip().lower()
                if iso:
                    hint = translator.language_from_iso(iso)   # 未知码 → ""
                    self.root.after(0, lambda lg=iso, hv=hint: self._log(
                        f"   🌐 检测语言: {lg}{('（' + hv + '）') if hv else ''}\n"))
            except Exception:
                pass
                hint = ""
            if trans and self._active_soniox_translate:
                self._handle_final_text(orig, trans)                # 用户主动勾了内置翻译 → 跳过 LLM
            else:
                self._handle_final_text(orig, "", src_hint=hint)     # 默认：Soniox 只转文字，我们翻译
        finally:
            self._busy = False
            self._set_status("● 监听中")

    def _elapsed_s(self) -> float:
        """读取最近一次翻译耗时（秒）。识别线程直接读一个 float 属性是安全的；
        任何异常都兜底为 0，绝不因日志统计影响主流程。"""
        try:
            return float(self._translator.last_elapsed)
        except Exception:
            return 0.0

    def _process_segment_impl(self, pcm: bytes):
        """讯飞路径：整段识别 → 交共用处理（翻译 / 分发）。"""
        dur = len(pcm) / 2 / SAMPLE_RATE
        self.root.after(0, lambda d=dur: self._log(f"🎤 检测到语音 {d:.1f}s，识别中…\n"))
        self._set_status("● 识别中…")

        # ---- 1) 识别 ----
        lang_name = self._rt.get("lang", "普通话")
        lang_cfg = LANG_MAP.get(lang_name, {"ent": "sms16k"})
        try:
            text = self._asr.recognize(pcm, engine=lang_cfg.get("ent"),
                                       language=lang_cfg.get("language"))
        except AsrError as e:
            self.root.after(0, lambda m=str(e): self._log(f"❌ 识别失败: {m}\n"))
            return
        except Exception as e:
            self.root.after(0, lambda m=str(e): self._log(f"❌ 识别异常: {m}\n"))
            return
        self._handle_final_text(text, "")

    def _log_throttled(self, msg, key=None, interval=30.0):
        """v1.79：App 级限流日志（同 key 在 interval 秒内只打一条，走主线程）。"""
        try:
            now = time.time()
            k = key if key is not None else msg
            if now - self._log_throttle_ts.get(k, 0.0) >= interval:
                self._log_throttle_ts[k] = now
                self.root.after(0, lambda m=msg: self._log(m))
        except Exception:
            pass

    def _handle_final_text(self, text: str, translated: str = "", src_hint: str = ""):
        """【共用】识别结果 → 原文显示 → (可选)翻译 → 中转站分发。

        讯飞路径：translated=""（若启用翻译则在本函数内走 LLM）。
        Soniox 内置翻译路径：translated 非空（跳过 LLM，直接用 Soniox 译文）。
        src_hint：可选的源语言提示（如 Soniox 检测到的 ISO 码对应的显示名）。
                  非空时优先于用户手选的 src_lang（真正实现「自动多语种」）。
        两条路径共用此函数，保证「日志 / OSC / VR 字幕 / 144 字裁剪」只有一套逻辑。
        """
        text = (text or "").strip()
        if not text:
            self.root.after(0, lambda: self._log("⚠ 没识别到内容\n"))
            return

        # v1.79：短幻觉文本直接忽略（环境音常被 ASR 幻觉成 1 个字，例如「爱」）。
        _stripped = "".join(text.split())
        if len(_stripped) < 2:
            self.root.after(0, lambda t=text:
                            self._log(f"⚠ 识别结果太短（{t!r}），已忽略，不发聊天框\n"))
            return
        # v1.79：当前监听方向 —— 单链路听「扬声器」时，识别到的不是"用户自己说的话"
        # v1.84：本函数跑在识别线程上，**不能**碰 Tk 变量（跨线程 get 抛异常会把整句
        # 字幕和 OSC 一起吞掉）。改读主线程维护的 _rt 快照，语义完全相同。
        _dir = "spk" if (self._rt.get("source_type") == "speaker") else "mic"

        self.root.after(0, lambda t=text: self._append_original(t))
        self.root.after(0, lambda t=text: self._log(f"✏ 原文: {t}\n"))

        translated = (translated or "").strip()
        _trans_skip = False     # v1.41：是否因「源=目标/无需翻译」而正常跳过（≠失败）

        # ---- 2) 译文 ----
        if translated:
            # Soniox 内置翻译：直接使用，跳过 LLM
            self.root.after(0, lambda t=translated: self._append_translation(t))
            self.root.after(0, lambda t=translated: self._log(f"🌐 译文[Soniox]: {t}\n"))
        elif self._rt.get("translate_enable") and self._translator is not None:
            self._set_status("● 翻译中…")
            try:
                self._router.set_typing(True)
            except Exception:
                pass
            try:
                src = self._rt.get("src_lang", "中文")
                tgt = self._rt.get("tgt_lang", "英语")
                # v1.91：单链路听「扬声器」时，源语言必须是**对方的语言**
                # （「我听到的语言」= spk_lang），不能沿用「我说的语言」。
                # 否则「对方说日语」会被当成「源=中文」→ 和「翻成中文」同语言
                # → 跳过翻译 → 用户只看到原文，还以为程序坏了。
                # ⚠ 只读 _rt 快照，不碰任何 Tk 变量（本函数跑在识别线程上）。
                if _dir == "spk" and not src_hint:
                    _spk_src = asr_lang_to_trans_lang(
                        self._rt.get("spk_lang") or "", src)
                    if _spk_src:
                        src = _spk_src
                skip_translate = False
                if src_hint:
                    # ① 优先：Soniox 检测到的语言（真正实现「自动多语种」）；不动 tgt
                    src = src_hint
                    skip_translate = (src == tgt)
                    self.root.after(0, lambda s=src, g=tgt, sk=skip_translate: self._log(
                        (f"⏭ 检测到的语言就是目标语言（{s}），跳过翻译\n" if sk
                         else f"🧭 按检测到的语言翻译: {s} → {g}\n")))
                elif src == translator.AUTO_SOURCE_ZH_EN:
                    # ② 用户选了「中英互译（自动）」→ 用汉字判定方向
                    src = translator.detect_zh_en(text, default="中文")
                    tgt = "英语" if src == "中文" else "中文"
                    self.root.after(0, lambda s=src, t=tgt: self._log(f"🔀 自动方向: {s} → {t}\n"))
                elif src == tgt:
                    # ③ 用户手选成「源=目标」：v1.91 起按「合理不翻译」处理。
                    # 以前的做法是「警告但照翻」—— 不但白花一次 API，还会得到
                    # 与原文相同的译文；用户看到的仍是「只有原文」，于是以为坏了。
                    # 现在明确跳过，并把原因交给状态栏做**非错误**提示。
                    skip_translate = True
                    self.root.after(0, lambda s=src: self._log(
                        f"ℹ 同语言，无需翻译（{s}）。如确实要翻译，请到「③ 翻译」"
                        f"把目标语言改成别的语言\n"))

                if skip_translate:
                    # 检测到的语言 == 目标语言：跳过翻译，原文照常分发
                    translated = ""
                    _trans_skip = True
                else:
                    translated = self._translator.translate(text, source_lang=src, target_lang=tgt)
                    el = self._elapsed_s()
                    self.root.after(0, lambda t=translated: self._append_translation(t))
                    _src = ""
                    try:
                        _src = str(getattr(self._translator, "last_fallback", "") or "").strip()
                    except Exception:
                        _src = ""
                    if not _src:
                        _src = str(self._rt.get("provider", "") or "").strip()
                    self.root.after(0, lambda t=translated, s=src, g=tgt, d=el, sr=_src:
                                    self._log((f"🌐 译文[{s}→{g}·{sr}] {d:.1f}s: {t}\n" if sr
                                               else f"🌐 译文[{s}→{g}] {d:.1f}s: {t}\n")))
            except TranslationError as e:
                el = self._elapsed_s()
                self._trans_fail_reason = str(e).strip() or "未知原因"
                self.root.after(0, lambda m=str(e), d=el:
                                self._log_error(f"⚠ 翻译失败（已按原文继续）[耗时 {d:.1f}s]: {m}\n"))
                self._popup_translate_fail_once(e)
                translated = ""
            except Exception as e:
                el = self._elapsed_s()
                self._trans_fail_reason = str(e).strip() or "未知原因"
                self.root.after(0, lambda m=str(e), d=el:
                                self._log_error(f"⚠ 翻译异常（已按原文继续）[耗时 {d:.1f}s]: {m}\n"))
                self._popup_translate_fail_once(e)
                translated = ""
            finally:
                try:
                    self._router.set_typing(False)
                except Exception:
                    pass

        # ---- 3+4) 【中转站】一个输入 → 两个完全相同的输出 ----
        #   final_text 由 OSCRouter.compose() 唯一产出（ChatBox 的 144 字裁剪在这一步
        #   就做完），然后原样分发给两个输出，保证 ChatBox 与 VR 字幕是同一个字符串。
        # v1.41：判定「翻译本应发生却没有译文」→ 维护常驻失败状态（成功一次即清除）。
        # v1.85：这个布尔**只**驱动状态栏红字 + 日志，不再影响发给聊天框的文本
        #       （那段文本会广播给整个房间，不能让陌生人看到「（翻译失败）」）。
        _trans_failed = bool(self._rt.get("translate_enable")) and (not translated) and (not _trans_skip)
        # 手动确认模式：记下「当前待发送句」（识别线程只写普通属性，主线程只读，安全）
        self._pending_send = {"direction": _dir, "orig": text, "trans": translated}
        if translated:
            self._trans_fail_reason = ""
            self._trans_skip_note = ""
        elif _trans_skip:
            # v1.91：合理跳过 → 清掉旧的红色失败状态，改成非错误提示
            self._trans_fail_reason = ""
            self._trans_skip_note = "同语言，无需翻译"
        elif _trans_failed and not self._trans_fail_reason:
            self._trans_fail_reason = "模型未返回译文"
        # v1.79：只有「麦克风」源默认发聊天框；听扬声器时默认只上头显字幕
        # （除非用户在 ④ 输出 显式打开 spk_to_osc）。
        # v1.85：再串一个 _want_chat_now —— 手动确认模式（关掉「译完自动发」）下
        #         一律不发，结果先停在主界面等用户点「发送到聊天框」。
        # ⚠ 这里用 getattr 取方法是本文件既有写法（参见 _on_trans_failed）：
        #    本函数跑在识别线程上，任何 AttributeError 都会把整句字幕和 OSC 一起吞掉。
        _want_chat = getattr(self, "_want_chat_now", None)
        _auto_ok = bool(_want_chat(_dir)) if callable(_want_chat) else True
        _send_osc = (bool(self._rt.get("osc_enable")) and self._router is not None
                     and (_dir == "mic" or bool(self._rt.get("spk_to_osc", False)))
                     and _auto_ok)
        if _dir == "spk" and not bool(self._rt.get("spk_to_osc", False)):
            self._log_throttled(
                "ℹ 当前监听的是「扬声器」，识别结果只上头显字幕，不发 VRChat 聊天框"
                "（避免把别人的话当成你说的发出去）\n", key="spk_no_osc", interval=30.0)
        if _send_osc:
            # v1.79：同一文本 30 秒内不重复发送（防幻觉复读刷屏）
            if (_stripped == self._last_chat_sent[0]
                    and (time.time() - self._last_chat_sent[1]) < 30.0):
                self._log_throttled("ℹ 与 30 秒内的内容相同，已跳过发送\n",
                                    key="chat_dup", interval=30.0)
            else:
                try:
                    # v1.37.1：不再用 router.compose() 的截断版（长句会只剩译文），
                    # 改成未截断的双语文本 → 分页发 ChatBox；VR 仍拿第 1 页保持一致。
                    # v1.85：mark_failed 固定 False —— 这段文本会**广播给整个房间**，
                    # 陌生人也会看到「（翻译失败）」。失败只留在状态栏红字 + 日志里。
                    _raw = osc_out._compose_text(
                        text, translated, self._rt.get("send_mode", "双语"),
                        self._rt.get("bilingual_order", ""),
                        mark_failed=False)
                    ok = self._chat_send_paged(_raw, translated, direction=_dir, orig=text)  # 输出① OSC（分页）
                    _first = (_raw or "").strip()
                    try:
                        _pgs = _split_by_chars(_first, _safe_int(
                            self._rt.get("chat_max_chars", 140), 140)) or [_first]
                        _first = _pgs[0]
                    except Exception:
                        pass
                    self._vr_update_composed(_first, text, translated)
                    self._last_chat_sent = (_stripped, time.time())
                except Exception as e:
                    self.root.after(0, lambda m=str(e): self._log(f"❌ OSC/字幕分发失败: {m}\n"))
        elif self._rt.get("vr_enable"):
            # OSC 未启用：VR 仍可用，用 VR 自己的显示模式走中转站同一套合成逻辑
            m = self._rt.get("vr_show_mode", "双语")
            final_text = osc_out._compose_text(
                text, translated, m, self._rt.get("bilingual_order", ""))
            self._vr_update_composed(final_text, text, translated)

    # ---------------- UI 辅助 ----------------
    def _set_status(self, msg: str):
        try:
            self.root.after(0, lambda m=msg: self.status_var.set(m))
        except Exception:
            pass

    def _drain_ui_queue(self):
        """把监听线程放进来的消息在主线程处理（v1.36）。

        绝不能在子线程里直接调 Tk（`root.after` 也不可靠），
        否则监听线程可能静默死掉 —— 测试里就是这么挂的。
        """
        q = getattr(self, "_ui_queue", None)
        if q is None:
            return
        while True:
            try:
                kind, val = q.get_nowait()
            except Exception:
                return
            try:
                if kind == "mute":
                    self._apply_mute_state(val)
                elif kind == "log":
                    self._log(val)
                elif kind == "test":
                    txt, color = val
                    lbl = getattr(self, "_test_lbl", None)
                    if lbl is not None:
                        lbl.configure(text=txt, foreground=color)
            except Exception:
                pass

    def _ui_pump(self):
        """常驻泵：每 150ms 把子线程消息搬到主线程（不依赖是否在监听）。

        为什么不挂在 `_update_status_loop` 里：那个循环在未监听时会直接 return，
        导致「闭麦/开麦」永远传不进来（测试当场抓到了这个问题）。
        """
        # v1.63：界面心跳。主线程只要还活着就会每 150ms 更新一次；
        # 冻结检测线程靠它判断"界面是否卡死"，卡住时 dump 全线程栈。
        try:
            self._ui_beat = time.time()
        except Exception:
            pass
        try:
            self._drain_ui_queue()
        except Exception:
            pass
        try:
            self.root.after(150, self._ui_pump)
        except Exception:
            pass

    def _update_status_loop(self):
        if not self._running:
            return
        self._drain_ui_queue()
        # v1.41：翻译失败是**最高优先级**常驻提示（直到成功一次才清除）
        _skip_note = str(getattr(self, "_trans_skip_note", "") or "")
        if getattr(self, "_trans_fail_reason", ""):
            self._set_status("⚠ 翻译失败：" + self._trans_fail_reason[:40] + "（当前只发原文）")
        elif _skip_note:
            # v1.91：合理跳过显示成**说明**（不是错误），让用户知道「为什么不翻译」
            self._set_status("ℹ " + _skip_note[:40] + "（只显示原文）")
        elif self._muted:
            self._set_status("🔇 已闭麦（暂停翻译）")
        # 识别/翻译进行中：不覆盖「识别中…/翻译中…」状态
        if (not self._busy and not self._muted and not _skip_note
                and not getattr(self, "_trans_fail_reason", "")):
            rms = self._rms_holder.get("val", 0)
            thr = self._rms_holder.get("thr", 0)
            st = self._rms_holder.get("state", "idle")
            st_txt = "说话中" if st == "speaking" else "待机"
            self._set_status(f"● 电平 {rms:.0f} · 阈值 {thr:.0f} · {st_txt}")
        self.root.after(300, self._update_status_loop)

    def _append_text(self, widget, text):
        try:
            widget.config(state="normal")
            widget.insert("end", text + "\n")
            if int(widget.index("end-1c").split(".")[0]) > 200:
                widget.delete("1.0", "201.0")
            widget.see("end")
            # 手动确认模式下译文框要留给用户改 —— 不能把它切回 disabled，
            # 否则新一句到来时会把用户正在敲的字强行打断（光标 / 键盘输入直接失效）。
            if widget is getattr(self, "trans_text", None) and self._manual_send_mode():
                return
            widget.config(state="disabled")
        except Exception:
            pass

    def _replace_text(self, widget, text):
        """把控件内容**整体替换**成 text（手动确认模式：只显示当前待发送的那一句）。

        Args:
            widget: 目标 ``tk.Text``。
            text: 新内容（会 strip）。
        """
        try:
            widget.config(state="normal")
            widget.delete("1.0", "end")
            widget.insert("end", (text or "").strip())
            widget.see("end")
            # 译文框在手动模式下保持 normal（用户要能在发出前改）；其余一律回到只读
            if not (widget is getattr(self, "trans_text", None)
                    and self._manual_send_mode()):
                widget.config(state="disabled")
        except Exception:
            pass

    def _append_original(self, text):
        self._append_text(self.orig_text, text)

    def _append_translation(self, text):
        """写入译文框：手动确认模式下改为「当前待发送的那一句」（清空再写 + 放开编辑）。"""
        if self._manual_send_mode():
            self._replace_text(self.trans_text, text)
        else:
            self._append_text(self.trans_text, text)
        # 译文框内容变了 → 同步「发送到聊天框 / 丢弃」两个按钮的可用性
        self._sync_manual_send_ui()

    # ---------------- 手动确认模式（④ 输出关掉「译完自动发」）----------------
    def _manual_send_mode(self) -> bool:
        """当前是否处于手动确认模式（只读运行时快照，不碰 Tk 变量）。"""
        rt = getattr(self, "_rt", None) or {}
        return not bool(rt.get("auto_send_on_final", True))

    def _sync_manual_result(self, direction, orig, trans):
        """主线程：把「当前待发送的那一句」记下来并显示到主界面结果区。

        放在主线程里统一写 ``_pending_send``，避免「界面已刷新、待发送句还没写入」
        的时序窗口（那样按钮会一直是灰的）。

        Args:
            direction: ``"mic"`` / ``"spk"``。
            orig: 原文（只读框，累积追加）。
            trans: 译文（手动模式下清空再写、放开编辑）。
        """
        self._pending_send = {"direction": direction or "mic",
                              "orig": (orig or "").strip(),
                              "trans": (trans or "").strip()}
        try:
            self._append_original(orig)
        except Exception:
            pass
        try:
            self._append_translation(trans)
        except Exception:
            pass

    def _sync_manual_send_ui(self):
        """按「译完自动发」开关联动主界面：提示文案 + 两个按钮的可用性 + 译文框只读性。

        ⚠ 只改控件 state / 文本，**不写任何 tk 变量**，
        因此载入配置期间被 trace 触发也不会引发 _save_config()。
        """
        manual = self._manual_send_mode()
        has_pending = bool(getattr(self, "_pending_send", None))
        # v1.85：方向安全闸。听扬声器（对方说的话）时，「把扬声器内容也发到聊天框」
        # 默认是关的（④ 输出里那项写着「慎用」）。手动确认模式**不能变成绕开它的后门**，
        # 否则用户一关自动发送，就顺手把「别人的话当成自己说的广播出去」这道闸也打开了。
        _blocked = bool(has_pending and self._manual_send_blocked())
        try:
            _btn = getattr(self, "send_now_btn", None)
            if _btn is not None:
                _btn.config(state=("normal" if (manual and has_pending and not _blocked)
                                   else "disabled"))
        except Exception:
            pass
        try:
            _btn = getattr(self, "discard_btn", None)
            if _btn is not None:
                _btn.config(state=("normal" if (manual and has_pending) else "disabled"))
        except Exception:
            pass
        try:
            _tip = getattr(self, "pending_tip_var", None)
            if _tip is not None:
                if not manual:
                    _tip.set("")
                elif _blocked:
                    _tip.set("这一句来自「扬声器」（对方说的话），"
                             "未开启「把扬声器内容也发到聊天框」，已禁止发送")
                else:
                    _tip.set("手动确认模式：改完点「发送到聊天框」才发")
        except Exception:
            pass
        # 自动模式下把译文框切回只读（手动模式下必须保持 normal，让用户能改）
        if not manual:
            try:
                _w = getattr(self, "trans_text", None)
                if _w is not None:
                    _w.config(state="disabled")
            except Exception:
                pass

    def _pending_trans_text(self) -> str:
        """取用户在译文框里（可能改过的）当前内容。

        Returns:
            str: 译文框当前文本；读不到则回退到待发送句里存的译文。
        """
        txt = ""
        try:
            _w = getattr(self, "trans_text", None)
            if _w is not None:
                txt = str(_w.get("1.0", "end") or "").strip()
        except Exception:
            txt = ""
        if not txt:
            txt = str((getattr(self, "_pending_send", None) or {}).get("trans") or "").strip()
        return txt

    def _manual_send_blocked(self) -> bool:
        """当前待发送句是否因**方向安全闸**而不允许手动发送。

        v1.85：听扬声器（``direction == "spk"``，即对方说的话）且用户没打开
        「把扬声器内容也发到聊天框」时，手动发送会被拒绝。这道闸在自动发送路径
        本来就存在（``_want_chat_now``），手动路径必须一致 —— 否则关掉自动发送
        就等于顺手绕过了它，把别人的话当成自己说的广播出去。

        Returns:
            bool: True = 该句禁止发往聊天框。
        """
        pending = getattr(self, "_pending_send", None) or {}
        direction = str(pending.get("direction") or "mic")
        if direction == "mic":
            return False
        rt = getattr(self, "_rt", None) or {}
        return not bool(rt.get("spk_to_osc", False))

    def _send_pending_manual(self):
        """手动确认模式：把译文框当前内容发进 VRChat 聊天框。

        ⚠ 红线：`_chat_send_paged` 的新增调用点必须带 ``direction=`` 和 ``orig=``。
        """
        pending = dict(getattr(self, "_pending_send", None) or {})
        if not pending:
            try:
                self._log("ℹ 当前没有待发送的句子\n")
            except Exception:
                pass
            return
        txt = self._pending_trans_text()
        if not txt:
            try:
                self._log("ℹ 译文是空的，没什么可发（可在译文框里先写一句）\n")
            except Exception:
                pass
            return
        direction = pending.get("direction") or "mic"
        # v1.85：方向安全闸（与自动发送路径保持一致）。按钮层面已置灰，
        # 这里再拦一次 —— 键盘/程序化调用也绕不过去。
        if self._manual_send_blocked():
            try:
                self._log("⚠ 这句来自「扬声器」（对方说的话），而「把扬声器内容也发到聊天框」没开。\n"
                          "   为避免把别人的话当成你说的广播出去，已拦下。\n"
                          "   确实要发，请到 设置 → ④ 输出 打开「把扬声器内容也发到聊天框」。\n")
            except Exception:
                pass
            return
        orig = pending.get("orig") or ""
        try:
            _raw = osc_out._compose_text(
                orig, txt, self._rt.get("send_mode", "双语"),
                self._rt.get("bilingual_order", ""),
                mark_failed=False)
            ok = self._chat_send_paged(_raw, txt, direction=direction, orig=orig)
            self._last_chat_sent = ("".join(orig.split()), time.time())
            try:
                self._log("📤 已手动发送到聊天框：%s\n" % (txt[:60],))
            except Exception:
                pass
            if not ok:
                try:
                    self._log("⚠ 手动发送未成功（OSC 未启用或被限流）\n")
                except Exception:
                    pass
        except Exception as e:  # noqa: BLE001
            try:
                self._log("❌ 手动发送到聊天框失败：%s\n" % e)
            except Exception:
                pass
        self._pending_send = {}
        try:
            _w = getattr(self, "trans_text", None)
            if _w is not None and self._manual_send_mode():
                _w.config(state="normal")
                _w.delete("1.0", "end")
        except Exception:
            pass
        self._sync_manual_send_ui()

    def _discard_pending(self):
        """手动确认模式：丢掉当前待发送句（清空译文框，不发）。"""
        self._pending_send = {}
        try:
            _w = getattr(self, "trans_text", None)
            if _w is not None and self._manual_send_mode():
                _w.config(state="normal")
                _w.delete("1.0", "end")
        except Exception:
            pass
        self._sync_manual_send_ui()
        try:
            self._log("🗑 已丢弃待发送句\n")
        except Exception:
            pass

    def _log(self, msg: str):
        try:
            self._log_ring.append(str(msg))
        except Exception:
            pass
        try:
            self.log_text.config(state="normal")
            self.log_text.insert("end", msg)
            if int(self.log_text.index("end-1c").split(".")[0]) > 300:
                self.log_text.delete("1.0", "301.0")
            self.log_text.see("end")
            self.log_text.config(state="disabled")
        except Exception:
            pass

    def _log_error(self, msg: str):
        """标红错误信息（翻译失败等）。"""
        try:
            self.log_text.config(state="normal")
            self.log_text.insert("end", msg, ("err",))
            self.log_text.tag_config("err", foreground="#cf222e")
            self.log_text.see("end")
            self.log_text.config(state="disabled")
        except Exception:
            pass

    def _popup_translate_fail_once(self, err):
        """本次运行内首次翻译失败时弹窗一次（主线程投递，防崩）。

        Args:
            err: 异常对象或错误文本。
        """
        try:
            if self._trans_fail_popup_shown:
                return
            self._trans_fail_popup_shown = True
            short = str(err)[:150]

            def _show(m=short):
                try:
                    messagebox.showwarning(
                        "翻译失败",
                        m + "\n\n已按原文继续。后续同类失败仅记日志，不再弹窗。")
                except Exception:
                    pass

            self.root.after(0, _show)
        except Exception:
            pass

    def _on_trans_failed(self, reason: str):
        """翻译失败显形（v1.41）：状态栏常驻红字 + 红色日志 + 首次弹窗。

        可在识别线程调用：本方法只直接写普通属性（线程安全），所有 Tk 操作
        都通过 ``root.after(0, ...)`` 投递到主线程，避免子线程直接碰 Tk。
        """
        reason = (reason or "").strip() or "未知原因"
        self._trans_fail_reason = reason
        try:
            self.root.after(0, lambda r=reason: self._log_error(f"⚠ 翻译失败：{r}\n"))
        except Exception:
            pass
        try:
            # 内部已用 root.after 弹窗，且「本次运行只弹一次」，线程安全
            self._popup_translate_fail_once(reason)
        except Exception:
            pass

    # ---------------- VR 头显字幕 ----------------
    def _on_vr_toggle(self):
        """运行中即时开/关 VR 字幕叠层（v1.70：原来勾选框只改配置、运行中毫无反应）。"""
        on = bool(self.vr_enable_var.get())
        # 只同步这一个运行时字段，避免 _apply_runtime 的其它副作用
        try:
            self._rt["vr_enable"] = on
        except Exception:
            pass
        if not self._running:
            return                       # 没在监听：开关只影响下次 start()
        if on:
            self._vr_retry_n = 0
            self._log("🕶 正在启用 VR 字幕…\n")
            try:
                if getattr(self, "_vr", None) is None:
                    self._ensure_components()
            except Exception:
                pass
            threading.Thread(target=self._vr_start_async, daemon=True).start()
        else:
            # 取消排队中的自动重试，避免关了又自己开
            try:
                job = getattr(self, "_vr_retry_job", None)
                if job:
                    self.root.after_cancel(job)
                self._vr_retry_job = None
                self._vr_retry_n = 0
            except Exception:
                pass
            if getattr(self, "_vr", None) is not None:
                # v1.71：shutdown 可能阻塞（看门狗卡 openvr.init 时 join 3s），放到后台
                try:
                    threading.Thread(target=self._vr.shutdown, daemon=True,
                                     name="vr-shutdown").start()
                except Exception:
                    pass
            self._log("🕶 VR 字幕已关闭\n")

    def _schedule_vr_retry(self):
        """VR 字幕启动失败后，后台自动重试（v1.68）。

        SteamVR 常见情况：程序先启动、SteamVR 后启动；或头显休眠后才戴上。
        旧版失败一次就取消勾选，用户必须手动重开。这里改成自动等它起来。
        """
        try:
            if not bool(self.vr_enable_var.get()):
                return                       # 用户自己关掉了，别打扰
            if getattr(self, "_vr_retry_job", None):
                return                       # 已经排着了
            n = int(getattr(self, "_vr_retry_n", 0) or 0) + 1
            self._vr_retry_n = n
            if n > 15:
                self._log("❌ VR 字幕：已重试 15 次仍未连上，请确认 SteamVR 正在运行、头显已连接\n")
                return
            delay = 20 if n <= 5 else 40      # 前面密一点，后面拉长
            if n in (1, 5, 10):
                self._log(f"⏳ VR 字幕将在 {delay} 秒后自动重试（第 {n}/15 次）——"
                          "启动 SteamVR / 戴上头显后会自动接上\n")

            def _fire():
                self._vr_retry_job = None
                try:
                    if not bool(self.vr_enable_var.get()):
                        return
                    if self._vr is not None and getattr(self._vr, "is_active", False):
                        self._vr_retry_n = 0
                        return
                    self._vr_start_async()
                except Exception:
                    pass

            self._vr_retry_job = self.root.after(int(delay * 1000), _fire)
        except Exception:
            pass

    def _vr_start_async(self):
        """后台启动 VR 字幕（openvr.init 可能阻塞），结果投递回主线程。"""
        ok, err = False, ""
        try:
            self._vr_starting = True
            ok, err = self._vr.start()
        except Exception as e:
            ok, err = False, f"{type(e).__name__}: {e}"
        finally:
            self._vr_starting = False

        # 启动期间用户若已点「停止」，立即回收，避免遗留悬浮层
        if ok and not self._running:
            try:
                self._vr.shutdown()
            except Exception:
                pass
            return

        def _report(ok=ok, err=err):
            try:
                if ok:
                    self._vr_retry_n = 0
                    self._log("🕶 VR 头显字幕已连接\n")
                else:
                    self._log(f"❌ VR 字幕启动失败: {err}\n")
                    self._popup_vr_fail_once(err)
                    # v1.68：**不再关掉开关**。旧版失败即取消勾选 → SteamVR 后来起来了
                    # 也不会自动重开，用户只能手动去设置里再勾一次。
                    # 现在保留用户意图，后台每 20 秒重试一次（最多 15 次 ≈ 5 分钟）。
                    self._schedule_vr_retry()
            except Exception:
                pass

        try:
            self.root.after(0, _report)
        except Exception:
            pass

    def _vr_update(self, original, translated=""):
        """刷新 VR 字幕内容（识别线程调用，线程安全、不抛异常）。"""
        try:
            if self._vr is None or not self._rt.get("vr_enable"):
                return
            if not self._vr.is_active:
                return
            self._vr.update_text(original, translated)
        except Exception:
            pass

    def _vr_update_composed(self, composed, original="", translated=""):
        """按「已合成文本」刷新 VR 字幕（识别线程调用，线程安全、不抛异常）。

        与 OSC 严格同步：文本内容已由中转站 ``OSCRouter.compose()`` 决定，
        本方法只负责把同一份字符串交给 overlay 渲染，不做任何模式判断或二次截断。
        """
        try:
            if self._vr is None or not self._rt.get("vr_enable"):
                return
            if not self._vr.is_active:
                return
            # v1.37.1：单链路也要长句翻页（之前只有双链路的 _pingpong_zone 有）
            d = "spk" if self.source_type_var.get() == "speaker" else "mic"
            page_chars = _safe_int(self._rt.get("vr_page_chars", 144), 144)
            pages = _split_by_chars(composed, page_chars) or [composed]
            self._vr_single_cancel()
            if len(pages) > 1:
                self._vr_single = [pages, 0, original, translated]
                self._vr_single_schedule()
            self._vr.update_composed(pages[0], original, translated)
        except Exception:
            pass

    def _vr_single_cancel(self):
        j = getattr(self, "_vr_single_job", None)
        if j:
            try:
                self.root.after_cancel(j)
            except Exception:
                pass
        self._vr_single_job = None
        self._vr_single = None

    def _vr_single_schedule(self):
        secs = _safe_int(self._rt.get("vr_page_secs", 5), 5)
        if secs <= 0 or not getattr(self, "_vr_single", None):
            return
        try:
            self._vr_single_job = self.root.after(secs * 1000, self._vr_single_next)
        except Exception:
            pass

    def _vr_single_next(self):
        """单链路：翻下一页（只替换字幕文本，不循环）。"""
        try:
            cur = getattr(self, "_vr_single", None)
            if not cur or self._vr is None:
                return
            pages, idx, o, t = cur
            idx += 1
            if idx >= len(pages):
                self._vr_single_cancel()
                return
            self._vr_single = [pages, idx, o, t]
            self._vr.update_composed(pages[idx], o, t)
            self._vr_single_schedule()
        except Exception:
            self._vr_single_cancel()

    def _popup_vr_fail_once(self, err):
        """本次运行内首次 VR 字幕失败时弹窗一次（主线程投递，防崩）。"""
        try:
            if self._vr_fail_popup_shown:
                return
            self._vr_fail_popup_shown = True
            # v1.86：截断从 200 放宽到 1000。
            # 路径注册表族错误（NoLogPath 等）现在带一段可照做的中文修复步骤，
            # 200 字会把步骤砍掉一半，用户还是不知道怎么修。
            short = str(err)[:1000]

            def _show(m=short):
                try:
                    messagebox.showwarning(
                        "VR 字幕启动失败",
                        m + "\n\n程序会在后台自动重试（最多 15 次），"
                            "不用手动操作；其它功能不受影响。")
                except Exception:
                    pass

            self.root.after(0, _show)
        except Exception:
            pass

    def _log_sent_final(self, final_text: str):
        """把实际发出的文本记入日志（内容直接来自中转站的 final_text）。

        刻意不再按 original/translated 重新拼一次：否则日志显示的预览会与实际
        发出的内容不一致（例如被 ChatBox 144 字裁剪后）。
        """
        preview = (final_text or "").replace("\n", " / ")
        self.root.after(0, lambda p=preview: self._log(f"📤 已发送: {p}\n"))

    # ---------------- 配置存取 ----------------
    def _config_path(self):
        return os.path.join(_BASE_DIR, "config.json")

    def _collect_config(self) -> dict:
        # 保存前：把「当前模式」的实时设置写回该模式的记忆（同一模式内改动也能落盘）
        # ⚠️ 用 _last_source_mode（当前 vars 所属模式）做 key，而不是 source_type_var：
        #    切换监听对象时 source_type_var 会先变、设置后到，用前者才不会新旧错位。
        try:
            cur = getattr(self, "_last_source_mode", None)
            if cur not in ("mic", "speaker"):
                cur = "speaker" if self.source_type_var.get() == "speaker" else "mic"
            self._mode_memory[cur] = {
                "engine": "soniox" if self.engine_var.get() == "soniox" else "xunfei",
                "target": self.tgt_var.get(),
                "target2": ("" if self.tgt2_var.get() == TGT2_NONE else self.tgt2_var.get()),
                "soniox_translate": bool(self.soniox_translate_var.get()),
            }
        except Exception:
            pass
        return {
            "version": DEFAULT_CONFIG["version"],
            "asr": {
                "source_type": "speaker" if self.source_type_var.get() == "speaker" else "mic",
                "mic_on": bool(self.mic_on_var.get()),
                "spk_on": bool(self.spk_on_var.get()),
                "mic": self.mic_var.get(),
                "speaker": self.spk_var.get(),
                "lang": self.mic_lang_var.get(),          # 旧键，保留兼容（= 麦克风语言）
                "mic_lang": self.mic_lang_var.get(),      # v1.69 麦克风链路识别语言
                "spk_lang": self.spk_lang_var.get(),      # v1.69 扬声器链路识别语言
                "threshold": self.thr_var.get(),
                "timeout": self.timeout_var.get(),
                "min_dur": self.min_var.get(),
                "min_dur_ui": 1,   # v1.80：标记该配置已带「最小时长」UI，载入时不再自动迁移
                "max_dur": self.max_var.get(),
                "engine": "soniox" if self.engine_var.get() == "soniox" else "xunfei",
                "soniox_key": self.soniox_key_var.get(),
                "soniox_model": self.soniox_model_var.get(),
                "soniox_translate": bool(self.soniox_translate_var.get()),
                "soniox_proxy": self.soniox_proxy_var.get(),
                "mode_memory": copy.deepcopy(self._mode_memory),
            },
            "dual": {
                "enable": self._dual_on(),
                "mic": {"enable": bool(self.mic_on_var.get()),
                        "engine": self.dual_mic_engine_var.get(),
                        "target": self.dual_mic_target_var.get(),
                        "target2": ("" if self.dual_mic_target2_var.get() == TGT2_NONE
                                    else self.dual_mic_target2_var.get())},
                "spk": {"enable": bool(self.spk_on_var.get()),
                        "engine": self.dual_spk_engine_var.get(),
                        "target": self.dual_spk_target_var.get(),
                        "target2": ("" if self.dual_spk_target2_var.get() == TGT2_NONE
                                    else self.dual_spk_target2_var.get())},
            },
            "translate": {
                "enable": bool(self.translate_var.get()),
                "source": self.src_var.get(),
                "target": self.tgt_var.get(),
                "target2": ("" if self.tgt2_var.get() == TGT2_NONE else self.tgt2_var.get()),
                "custom_source": self.custom_src_var.get(),
                "custom_target": self.custom_tgt_var.get(),
                "my_target": self.my_tgt_var.get(),
                "my_target2": ("" if self.my_tgt2_var.get() == TGT2_NONE
                               else self.my_tgt2_var.get()),
                "their_target": self.their_tgt_var.get(),
                "their_target2": ("" if self.their_tgt2_var.get() == TGT2_NONE
                                  else self.their_tgt2_var.get()),
                "multi_mode": self.multi_mode_var.get(),
                "room_max": self.room_max_var.get(),
                "provider": self.provider_var.get(),
                "base_url": self.base_url_var.get(),
                "api_key": self.api_key_var.get(),
                "model": self.model_var.get(),
                "fallback": self.fallback_var.get(),
                "enable_ui": True,   # v1.74：标记该配置已带「启用翻译」UI，载入时不再自动推断
            },
            "osc": {
                "enable": bool(self.osc_enable_var.get()),
                "chatbox": bool(self.chatbox_var.get()),
                "chatbox_port": self.chatbox_port_var.get(),
                "chatbox_max_chars": self.chatbox_max_var.get(),
                "spk_to_osc": bool(self.spk_to_osc_var.get()),
                "auto_send_on_final": bool(self.auto_send_var.get()),
            "mute_pause": bool(self.mute_pause_var.get()),
            "mute_port": self.mute_port_var.get(),
                "typing_indicator": bool(self.typing_var.get()),
                "aitalk": bool(self.aitalk_var.get()),
                "aitalk_port": self.aitalk_port_var.get(),
                "speaker": self.speaker_var.get(),
                "send_mode": self.send_mode_var.get(),
                "bilingual_order": self.bilingual_order_var.get(),
            },
            "vr_overlay": {
                "enable": bool(self.vr_enable_var.get()),
                "width_meters": self.vr_width_var.get(),
                "distance": self.vr_dist_var.get(),
                "horizontal": str(self._vr_advanced.get("horizontal", "0.0")),
                "vertical": self.vr_vert_var.get(),
                "opacity": self.vr_opacity_var.get(),
                "font_size": self.vr_font_var.get(),
                "history_per_zone": self.vr_history_var.get(),
                "history_count_mode": True,
                "history_ui": 1,   # v1.78：标记该配置已带「历史句数」UI，载入时不再自动迁移
                "top_vertical": self.vr_top_vert_var.get(),
                "bottom_vertical": self.vr_bot_vert_var.get(),
                "split_panels": bool(self.vr_split_var.get()),
                "max_lines": str(self._vr_advanced.get("max_lines", "6")),
                "show_mode": self.vr_mode_var.get(),
                "mic_show": self.vr_mic_show_var.get(),
                "spk_show": self.vr_spk_show_var.get(),
                "max_chars": self.vr_max_chars_var.get(),
                "flush_mode": self.vr_flush_mode_var.get(),
                "page_chars": self.vr_page_chars_var.get(),
                "page_secs": self.vr_page_secs_var.get(),
            "flush_mode": self.vr_flush_mode_var.get(),
                "tex_width": str(self._vr_advanced.get("tex_width", "1024")),
                "tex_height": str(self._vr_advanced.get("tex_height", "512")),
                "bg_color": self.vr_bg_color_var.get().strip() or "#000000",
                "bg_alpha": self.vr_bgalpha_var.get(),
                "text_alpha": self.vr_textalpha_var.get(),
                "orig_color": self.vr_orig_color_var.get().strip() or "#A6E3A1",
                "trans_color": self.vr_trans_color_var.get().strip() or "#89DCEB",
                "channel_order": str(self._vr_advanced.get("channel_order", "RGBA")),
            },
        }

    @staticmethod
    def _redact(v) -> str:
        """把密钥抹成 sk-a***yz；空值原样返回空串。"""
        return _redact(v)

    def _export_diag(self):
        """v1.82：生成一份「能直接发给开发者」的诊断报告（配置已脱敏）。"""
        try:
            import datetime
            import platform
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            path = os.path.join(_BASE_DIR, "诊断报告_%s.txt" % ts)
            lines = []
            lines.append("=== VR 字幕翻译器 诊断报告 ===")
            # v1.85：隐私说明。这份文件是明确让用户「发给开发者」的，
            # 所以必须在开头讲清楚：说过的话和译文正文已经被自动隐藏。
            lines.append("※ 本报告已自动隐藏你说过的话与译文正文（只保留位数），"
                         "API Key 也已打码。")
            lines.append("※ 若需要定位具体句子，请自行手动粘贴那一句，不要整份公开。")
            lines.append("生成时间: %s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            lines.append("版本: %s | Python: %s | OS: %s"
                         % (APP_DISPLAY, platform.python_version(), platform.platform()))
            try:
                _adm = "是" if elevation.is_admin() else "否"
            except Exception:
                _adm = "?"
            lines.append("是否管理员: %s" % _adm)
            lines.append("程序目录: %s" % _BASE_DIR)
            lines.append("--- 配置摘要（已脱敏，同 crash.log 格式）---")
            try:
                lines.append(_cfg_summary(dict(getattr(self, "_rt", {}) or {})))
            except Exception as e:
                lines.append("（读取失败: %s）" % e)
            lines.append("--- 翻译运行时快照 ---")
            try:
                _rt = dict(getattr(self, "_rt", {}) or {})
                _langs = []
                try:
                    with self._room_lock:
                        _langs = sorted(str(x) for x in (getattr(self, "room_langs", None) or ()))
                except Exception:
                    _langs = sorted(str(x) for x in (getattr(self, "room_langs", None) or ()))
                _room_max = "?"
                try:
                    _rmv = getattr(self, "room_max_var", None)
                    _room_max = str(_rmv.get()) if _rmv is not None else "?"
                except Exception:
                    _room_max = "?"
                # 每条链路最近一次翻译失败原因（SpeechPipeline.last_trans_error）
                _errs = []
                try:
                    for _d, _p in sorted((getattr(self, "_pipes", None) or {}).items()):
                        _e = str(getattr(_p, "last_trans_error", "") or "").strip()
                        _skipped = bool(getattr(_p, "last_trans_skipped", False))
                        if _e or _skipped:
                            _errs.append("%s: %s%s" % (_d, _e or "（无）",
                                                       " [正常跳过]" if _skipped else ""))
                except Exception:
                    pass
                lines.append("src_lang=%s | tgt_lang=%s | multi_mode=%s"
                             % (_rt.get("src_lang", "?"), _rt.get("tgt_lang", "?"),
                                _rt.get("multi_mode", "?")))
                lines.append("房间语言=%s | room_max=%s"
                             % (("/".join(_langs) or "（空）"), _room_max))
                lines.append("provider=%s | model=%s | auto_send_on_final=%s"
                             % (_rt.get("provider", "?"), _rt.get("model", "?"),
                                _rt.get("auto_send_on_final", True)))
                lines.append("last_trans_error=%s" % (" ｜ ".join(_errs) or "（无）",))
                # v1.85：多目标并行翻译时，每个目标独立写各自链路（共享）的
                # last_trans_error —— 谁最后返回谁生效。于是会出现「日语失败、英语成功，
                # 但这里残留着日语的失败原因」。若最近一次实际**产出了**译文，
                # 就明确标注可能是残留，避免把排查方向带偏。
                if _errs:
                    try:
                        _produced = False
                        for _p in ((getattr(self, "_pipes", None) or {}).values()):
                            _tr = getattr(_p, "_cfg", {}).get("translator") \
                                if isinstance(getattr(_p, "_cfg", None), dict) else None
                            _snap = getattr(_tr, "diag_snapshot", None)
                            if callable(_snap):
                                _rows = _snap() or []
                                if _rows and int(_rows[-1].get("out_len", 0) or 0) > 0:
                                    _produced = True
                        if _produced:
                            lines.append("  ↑ 注：最近一次翻译**实际产出了译文**，"
                                         "以上失败原因可能是其它目标语言的残留"
                                         "（多目标并行时各自写入，后返回者覆盖）")
                    except Exception:
                        pass
                if self._trans_fail_reason:
                    lines.append("当前失败状态（状态栏红字）: %s" % self._trans_fail_reason)
            except Exception as e:
                lines.append("（读取失败: %s）" % e)
            # v1.91：先证明「翻译器在不在」—— 用户现场出现过连续几十条只有原文、
            # 一条译文都没有，而诊断里只有 `[main] 共 0 条`：根本看不出双链路
            # 的 Translator 是否还在。只打印**键名与数量**，绝不打印文本内容/Key。
            try:
                _pipes_d = getattr(self, "_pipes", None) or {}
                _trs_d = getattr(self, "_pipe_translators", None) or {}
                _asr_d = getattr(self, "_pipe_asr", None) or {}

                def _key_counts(d):
                    """{'spk':obj} → "spk=1,mic=1"（键名排序，值只算个数）。"""
                    try:
                        return ",".join("%s=%d" % (k, 1) for k in sorted(d)) or "（空）"
                    except Exception:
                        return "?"

                lines.append(
                    "pipes: <%s> ｜ pipe_translators: <%s> ｜ pipe_asr: <%s> ｜ dual_active=%s"
                    % (_key_counts(_pipes_d), _key_counts(_trs_d), _key_counts(_asr_d),
                       bool(getattr(self, "_dual_active", False))))
                # 每条链路**实际生效**的源/目标语言（区别于上面全局的 src_lang=界面值）。
                # 「对方链路用错源语言」这类 bug 只能靠这一行看出来。
                _lang_bits = []
                for _d in sorted(_pipes_d):
                    _c = getattr(_pipes_d[_d], "_cfg", None)
                    if not isinstance(_c, dict):
                        continue
                    _lang_bits.append("%s(%s→%s)" % (
                        _d, str(_c.get("src_lang", "?")), str(_c.get("tgt_lang", "?"))))
                lines.append("链路语言: %s" % (" ｜ ".join(_lang_bits) or "（无）"))
                # 最近一次「合理地不翻译」的具体原因（同语言/开关关/没翻译器…）。
                # 有它就能一眼区分「没翻（正常）」与「翻了但失败」。
                _skip_reason = ""
                try:
                    for _d in sorted(_pipes_d):
                        _r = str(getattr(_pipes_d[_d], "last_skip_reason", "") or "").strip()
                        if _r:
                            _skip_reason = "%s: %s" % (_d, _r)
                            break
                except Exception:
                    _skip_reason = ""
                lines.append("last_skip_reason=%s" % (_skip_reason or "（无）"))
            except Exception as e:
                lines.append("（链路/翻译器快照读取失败: %s）" % e)
            lines.append("--- 最近 20 条翻译记录（Translator.diag_snapshot）---")
            try:
                _trs = []
                try:
                    _trs.append(("main", getattr(self, "_translator", None)))
                except Exception:
                    pass
                try:
                    for _d in sorted((getattr(self, "_pipe_translators", None) or {})):
                        _trs.append((str(_d),
                                     (getattr(self, "_pipe_translators", None) or {})[_d]))
                except Exception:
                    pass
                _any = False
                for _tag, _tr in _trs:
                    if _tr is None:
                        continue
                    # ⚠ 必须防御调用：老版本 / 桩 Translator 没有 diag_snapshot，
                    #   直接取会 AttributeError，绝不能让整个导出失败。
                    _snap = getattr(_tr, "diag_snapshot", None)
                    if not callable(_snap):
                        continue
                    _any = True
                    try:
                        _rows = list(_snap() or [])
                    except Exception as e:
                        lines.append("  [%s] 读取失败: %s" % (_tag, e))
                        continue
                    lines.append("  [%s] 共 %d 条（显示最近 %d 条）"
                                 % (_tag, len(_rows), min(20, len(_rows))))
                    for _r in _rows[-20:]:
                        if not isinstance(_r, dict):
                            continue
                        lines.append(
                            "    %s→%s | %.1fs | 原文%d字 | 清洗后%d字 | 模型返回前200字=%s%s"
                            % (_r.get("src", "?"), _r.get("tgt", "?"),
                               float(_r.get("elapsed", 0.0) or 0.0),
                               int(_r.get("orig_len", 0) or 0),
                               int(_r.get("out_len", 0) or 0),
                               repr(str(_r.get("raw_head", "") or "")[:12]),
                               (" | err=%s" % _r.get("error", "")
                                if _r.get("error") else "")))
                if not _any:
                    lines.append("  （当前 Translator 未提供 diag_snapshot，已跳过）")
            except Exception as e:
                lines.append("（读取失败: %s）" % e)
            lines.append("--- 最近 200 行界面日志（说话内容已隐藏）---")
            try:
                lines.extend([_redact_log_line(x)
                              for x in list(self._log_ring)[-200:]])
            except Exception:
                pass
            lines.append("--- 当前所有线程栈 ---")
            try:
                for tid, fr in sys._current_frames().items():
                    lines.append("### 线程 %s" % tid)
                    lines.append("".join(traceback.format_stack(fr)).rstrip())
            except Exception as e:
                lines.append("（读取失败: %s）" % e)
            lines.append("--- vr.log 末尾 100 行 ---")
            lines.extend(_tail_file(os.path.join(_BASE_DIR, "vr.log"), 100))
            lines.append("--- crash.log 末尾 100 行 ---")
            lines.extend(_tail_file(os.path.join(_BASE_DIR, "crash.log"), 100))
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            try:
                messagebox.showinfo("诊断报告已生成",
                                    "文件位置：\n%s\n\n请把这个文件发给开发者。" % path)
            except Exception:
                pass
            self._log("📄 诊断报告已生成：%s\n" % path)
        except Exception as e:
            try:
                self._log("❌ 导出诊断报告失败：%s: %s\n" % (type(e).__name__, e))
            except Exception:
                pass

    def _save_config(self):
        try:
            # v1.84：改成**原子写**。原来直接 open(path,"w") 再 json.dump，
            # 中途失败（磁盘满 / 杀软拦截 / 断电）会留下半截 JSON，
            # 下次启动 json.load 抛异常 → 静默回落 DEFAULT_CONFIG → 用户的 Key 全丢。
            # 这正是「客户说 Key 自己没了」的根因土壤。
            path = self._config_path()
            tmp = path + ".tmp"
            data = json.dumps(self._collect_config(), ensure_ascii=False, indent=2)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(data)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp, path)
            self._config_save_error = ""
        except Exception as e:
            self._config_save_error = f"{type(e).__name__}: {e}"
            # 每敲一个字符都会走这里，必须节流，否则日志被刷爆
            try:
                self._log_throttled(
                    f"❌ 配置保存失败（{self._config_save_error}）——你改的设置重启后会丢失！\n"
                    f"   请把程序放到有写入权限的目录（不要放 C:\\Program Files 或只读盘），"
                    f"或检查 config.json 是否被占用/杀软拦截。\n",
                    key="cfg_save_fail", interval=30.0)
            except Exception:
                pass

    def _load_config(self):
        # 保存并恢复 _loading，避免破坏调用方（__init__ 启动保护）已设置的状态
        was = self._loading
        self._loading = True
        try:
            cfg = DEFAULT_CONFIG
            # v1.52：保留**磁盘上原始**配置（未经 DEFAULT_CONFIG 合并），
            # 用于判断「某个键在用户配置里到底存在不存在」——合并后所有键都有默认值，
            # 就分不清「用户显式选了 xunfei」和「用户根本没这一项」了。
            raw_cfg = {}
            path = self._config_path()
            if os.path.exists(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        raw_cfg = loaded
                        cfg = _deep_merge(DEFAULT_CONFIG, loaded)
                except Exception as e:  # noqa: BLE001
                    # v1.84：不再静默回落。配置文件损坏时必须让用户知道，
                    # 并把坏文件留档（否则用户 Key「凭空消失」根本查不出来）。
                    cfg = DEFAULT_CONFIG
                    try:
                        import datetime as _dt
                        import shutil as _sh
                        _bak = path + ".corrupt-" + _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
                        try:
                            _sh.copy2(path, _bak)
                        except Exception:
                            _bak = "（留档失败）"
                        self._log_error(
                            "⚠ 配置文件损坏（%s: %s），已回落默认值。\n"
                            "   原文件已留档：%s\n"
                            "   如果 API Key 不见了，属于这个原因，需要重新填一次。\n"
                            % (type(e).__name__, e, _bak))
                    except Exception:
                        pass
            asr = cfg["asr"]; tr = cfg["translate"]; oc = cfg["osc"]

            # 模式记忆（旧配置无此键 → 用默认；缺失字段逐项兜底）
            try:
                mm = asr.get("mode_memory")
                base = copy.deepcopy(DEFAULT_MODE_MEMORY)
                if isinstance(mm, dict):
                    for mk in ("mic", "speaker"):
                        mv = mm.get(mk)
                        if isinstance(mv, dict):
                            if mv.get("engine") in (ENGINE_XUNFEI, ENGINE_SONIOX):
                                base[mk]["engine"] = mv["engine"]
                            if mv.get("target"):
                                base[mk]["target"] = mv["target"]
                            if "soniox_translate" in mv:
                                base[mk]["soniox_translate"] = bool(mv["soniox_translate"])
                self._mode_memory = base
            except Exception:
                pass
                self._mode_memory = copy.deepcopy(DEFAULT_MODE_MEMORY)

            # v1.69：识别语言按链路拆开。迁移规则（绝不偷偷改用户现有设置）：
            #   1) 配置里已有 mic_lang / spk_lang → 直接用
            #   2) 老配置（有 asr 但没有新键）→ 两边都沿用原来的 asr.lang
            #   3) 全新安装（根本没有配置文件）→ 用默认：麦克风普通话 / 扬声器英语
            _old_lang = asr.get("lang", "普通话")
            _raw_asr = raw_cfg.get("asr") if isinstance(raw_cfg.get("asr"), dict) else {}
            if "mic_lang" in _raw_asr:
                _mic_lang = asr.get("mic_lang")
            else:
                _mic_lang = _old_lang
            if "spk_lang" in _raw_asr:
                _spk_lang = asr.get("spk_lang")
            elif _raw_asr:
                _spk_lang = _old_lang
            else:
                _spk_lang = asr.get("spk_lang", "英语")
            if _mic_lang not in LANG_MAP:
                _mic_lang = "普通话"
            if _spk_lang not in LANG_MAP:
                _spk_lang = "英语"
            self.mic_lang_var.set(_mic_lang)
            self.spk_lang_var.set(_spk_lang)
            self.lang_var.set(_mic_lang)
            self.engine_var.set("soniox" if asr.get("engine") == "soniox" else "xunfei")
            self.soniox_key_var.set(asr.get("soniox_key", ""))
            self.soniox_model_var.set(asr.get("soniox_model", "stt-rt-v5"))
            self.soniox_translate_var.set(bool(asr.get("soniox_translate", True)))
            self.soniox_proxy_var.set(asr.get("soniox_proxy", ""))
            # 双模式（旧配置无 dual → 默认关闭 + 默认值）
            _dl = cfg.get("dual") or {}
            _dm = _dl.get("mic") or {}
            _ds = _dl.get("spk") or {}
            self.dual_enable_var.set(bool(_dl.get("enable", False)))
            self.dual_mic_enable_var.set(bool(_dm.get("enable", True)))
            # v1.52：旧配置迁移 —— 以前「引擎」是全局一项（asr.engine），① 页那个单选
            # 其实不生效，真正生效的只有 dual.*.engine。老用户的 asr.engine 若为 soniox，
            # 说明他当时的意图是「用 Soniox」，但 dual.mic.engine 缺省（=xunfei）会把它
            # 悄悄改回讯飞。所以：**仅当配置里根本没有 dual.mic.engine 这个键**时，
            # 才按 asr.engine 迁移；用户后来显式选过，就绝不动。
            _raw_dm = ((raw_cfg.get("dual") or {}).get("mic") or {}
                       if isinstance(raw_cfg.get("dual"), dict) else {})
            if "engine" in _raw_dm:
                # 用户在配置里显式选过 → 尊重，绝不覆盖
                _mic_eng = _dm.get("engine")
                if _mic_eng not in (ENGINE_XUNFEI, ENGINE_SONIOX):
                    _mic_eng = ENGINE_XUNFEI
            else:
                # 磁盘上没有这一项（旧版本写的配置）→ 按旧的全局 asr.engine 迁移
                _mic_eng = (ENGINE_SONIOX if asr.get("engine") == ENGINE_SONIOX
                            else ENGINE_XUNFEI)
            self.dual_mic_engine_var.set(_mic_eng)
            self.dual_mic_target_var.set(_dm.get("target") or FOLLOW_OTHER)
            self.dual_mic_target2_var.set(_dm.get("target2") or TGT2_NONE)
            self.dual_spk_enable_var.set(bool(_ds.get("enable", True)))
            self.dual_spk_engine_var.set(_ds.get("engine") if _ds.get("engine") in (ENGINE_XUNFEI, ENGINE_SONIOX) else ENGINE_SONIOX)
            self.dual_spk_target_var.set(_ds.get("target") or "中文")
            self.dual_spk_target2_var.set(_ds.get("target2") or TGT2_NONE)
            # 监听对象多选：优先 asr.mic_on/spk_on；旧配置无 → 由 dual.enable / source_type 推导
            _dual_flag = bool(_dl.get("enable", False))
            _mic_on = asr.get("mic_on")
            _spk_on = asr.get("spk_on")
            if _mic_on is None and _spk_on is None:
                if _dual_flag:
                    _mic_on, _spk_on = True, True
                elif asr.get("source_type") == "speaker":
                    _mic_on, _spk_on = False, True
                else:
                    _mic_on, _spk_on = True, False
            else:
                if _mic_on is None:
                    _mic_on = bool(_dual_flag or asr.get("source_type") != "speaker")
                if _spk_on is None:
                    _spk_on = bool(_dual_flag)
            self.mic_on_var.set(bool(_mic_on))
            self.spk_on_var.set(bool(_spk_on))
            self.dual_enable_var.set(bool(_mic_on and _spk_on))
            if _mic_on and _spk_on:
                self.source_type_var.set("mic")
            elif _spk_on:
                self.source_type_var.set("speaker")
            elif _mic_on:
                self.source_type_var.set("mic")
            self.thr_var.set(asr.get("threshold", "400"))
            self.timeout_var.set(asr.get("timeout", "1.0"))
            # v1.80：旧默认 0.3 会覆盖新默认 0.6 → 一次性抬到 0.6（防噪声误触发）。
            # 判据：磁盘原始配置的 asr 段没有 min_dur_ui 且 min_dur 数值 < 0.6。
            _asr_raw = raw_cfg.get("asr") if isinstance(raw_cfg.get("asr"), dict) else {}
            if ("min_dur_ui" not in (_asr_raw or {})
                    and _safe_float(str((_asr_raw or {}).get("min_dur", "") or ""), 99.0) < 0.6):
                asr["min_dur"] = "0.6"
                try:
                    self._log("ℹ 最小时长已从 0.3s 调整为 0.6s（v1.80 新默认，防噪声误触发；"
                              "说太短会被忽略，可在① 识别里改回）\n")
                except Exception:
                    pass
            self.min_var.set(asr.get("min_dur", "0.6"))
            self.max_var.set(asr.get("max_dur", "15"))

            # 音频输入源（含向后兼容：旧格式 asr.mic == "[3] 设备名"）
            self.source_type_var.set("speaker" if asr.get("source_type") == "speaker" else "mic")
            legacy_mic = self._strip_legacy_mic(asr.get("mic", ""))
            if legacy_mic and legacy_mic in (self._mic_names or []):
                self.mic_var.set(legacy_mic)
            elif self._mic_names:
                self._auto_select_mic()
            saved_spk = (asr.get("speaker", "") or "").strip()
            if saved_spk and saved_spk in (self._spk_names or []):
                self.spk_var.set(saved_spk)
            elif self._spk_names:
                self.spk_var.set(self._spk_names[0])

            # v1.74：旧配置没有 translate.enable_ui 键 → 按「是否配了翻译服务」推断是否启用，
            # 避免甲方那种「Key 填了、测试也通，却因默认 enable=false 永远不翻译」。
            _tr_raw = raw_cfg.get("translate") if isinstance(raw_cfg.get("translate"), dict) else {}
            if "enable_ui" not in (_tr_raw or {}):
                _want = bool(tr.get("enable", False))
                if str(tr.get("api_key", "") or "").strip() or str(tr.get("fallback", "AI 翻译") or "AI 翻译") != "AI 翻译":
                    _want = True
                self.translate_var.set(_want)
            else:
                self.translate_var.set(bool(tr.get("enable", False)))
            self.src_var.set(tr.get("source", "中文"))
            self.tgt_var.set(tr.get("target", "英语"))
            self.tgt2_var.set(tr.get("target2") or TGT2_NONE)
            # v1.29：新语义「按方向」。旧配置里没有 my_target/their_target，
            # 就从 dual.mic/spk.target 与 translate.target 推出来，保证升级后行为不变。
            _legacy_mic = str(_dm.get("target") or "").strip()
            _legacy_spk = str(_ds.get("target") or "").strip()
            if _safe_int(cfg.get("version", 0), 0) < 4:
                # 旧配置没有 my_target/their_target（_deep_merge 会塞默认值，不能靠空判断）
                _my = ("" if (not _legacy_mic or _legacy_mic == FOLLOW_OTHER)
                       else _legacy_mic) or tr.get("target") or "英语"
                _th = _legacy_spk or "中文"
            else:
                _my = tr.get("my_target") or "英语"
                _th = tr.get("their_target") or "中文"
            self.my_tgt_var.set(_my if _my in TARGET_LANGUAGE_OPTIONS else "英语")
            self.their_tgt_var.set(_th if _th in TARGET_LANGUAGE_OPTIONS else "中文")
            self.my_tgt2_var.set(tr.get("my_target2") or TGT2_NONE)
            self.their_tgt2_var.set(tr.get("their_target2") or TGT2_NONE)
            _mm = tr.get("multi_mode") or MULTI_MODE_FIXED
            self.multi_mode_var.set(_mm if _mm in MULTI_MODES else MULTI_MODE_FIXED)
            self.room_max_var.set(str(tr.get("room_max") or "3"))
            self.custom_src_var.set(tr.get("custom_source", "") or "")
            self.custom_tgt_var.set(tr.get("custom_target", "") or "")
            self.provider_var.set(tr.get("provider", "DeepSeek"))
            self.base_url_var.set(tr.get("base_url", "https://api.deepseek.com"))
            self.api_key_var.set(tr.get("api_key", ""))
            self.model_var.set(tr.get("model", "deepseek-chat"))
            _fbv = str(tr.get("fallback") or "AI 翻译")
            _fbv = translator.LEGACY_FALLBACK_MAP.get(_fbv, _fbv)
            self.fallback_var.set(_fbv if _fbv in translator.FREE_FALLBACK_MODES else "AI 翻译")

            self.osc_enable_var.set(bool(oc.get("enable", False)))
            self.spk_to_osc_var.set(bool(oc.get("spk_to_osc", False)))
            # 译完自动发：老 config.json 缺这个键时由 _deep_merge 补成 True，
            # 这里再兜一次底（默认 True = 保持「译完立刻发」的老行为）。
            self.auto_send_var.set(bool(oc.get("auto_send_on_final", True)))
            self.chatbox_var.set(bool(oc.get("chatbox", True)))
            self.chatbox_port_var.set(oc.get("chatbox_port", "9000"))
            # v1.34 迁移：老配置里存的是旧的保守值 120，直接沿用会让用户
            # 一直只能发那么点字。VRChat 官方上限是 144 字符 / 9 行，
            # 所以只要还是 120（= 从没人手动改过）就抬到 140，留 4 字余量。
            _cmax = str(oc.get("chatbox_max_chars", "140") or "140")
            if _safe_int(cfg.get("version", 0), 0) < 5 and _cmax.strip() == "120":
                _cmax = "140"
            self.chatbox_max_var.set(_cmax)
            self.mute_pause_var.set(bool(oc.get("mute_pause", True)))
            self.mute_port_var.set(str(oc.get("mute_port") or "9001"))
            self.typing_var.set(bool(oc.get("typing_indicator", True)))
            self.aitalk_var.set(bool(oc.get("aitalk", True)))
            self.aitalk_port_var.set(oc.get("aitalk_port", "9101"))
            self.speaker_var.set(oc.get("speaker", ""))
            self.send_mode_var.set(oc.get("send_mode", "双语"))
            _bo = oc.get("bilingual_order") or osc_out.BILINGUAL_ORDER_TRANS_FIRST
            self.bilingual_order_var.set(
                _bo if _bo in osc_out.BILINGUAL_ORDERS else osc_out.BILINGUAL_ORDER_TRANS_FIRST)

            # VR 头显字幕
            vr = cfg.get("vr_overlay", {}) if isinstance(cfg, dict) else {}
            if not isinstance(vr, dict):
                vr = {}
            self._vr_advanced = dict(DEFAULT_CONFIG["vr_overlay"])
            for k in ("horizontal", "max_lines", "tex_width", "tex_height",
                      "bg_color", "orig_color", "trans_color", "channel_order"):
                if vr.get(k) is not None:
                    self._vr_advanced[k] = vr[k]
            self.vr_enable_var.set(bool(vr.get("enable", False)))
            self.vr_mode_var.set(vr.get("show_mode", "双语")
                                 if vr.get("show_mode", "双语") in VR_SHOW_MODES else "双语")
            # v1.32：按方向的显示内容（老配置没有这两个键 → 用各自的默认值）
            _ms = str(vr.get("mic_show") or "双语")
            _ss = str(vr.get("spk_show") or "仅译文")
            self.vr_mic_show_var.set(_ms if _ms in VR_SHOW_MODES else "双语")
            self.vr_spk_show_var.set(_ss if _ss in VR_SHOW_MODES else "仅译文")
            _mc = str(vr.get("max_chars") or "400")
            self.vr_max_chars_var.set(_mc if _mc in ("200", "250", "300", "400", "500") else "400")
            self.vr_page_chars_var.set(str(vr.get("page_chars") or "144"))
            self.vr_page_secs_var.set(str(vr.get("page_secs") or "5"))
            _fm = str(vr.get("flush_mode") or "满即上屏")
            self.vr_flush_mode_var.set(_fm if _fm in VR_FLUSH_MODES else "满即上屏")
            self.vr_width_var.set(vr.get("width_meters", "1.2"))
            self.vr_dist_var.set(vr.get("distance", "1.5"))
            self.vr_vert_var.set(vr.get("vertical", "-0.12"))
            self.vr_opacity_var.set(vr.get("opacity", "1.0"))
            self.vr_bgalpha_var.set(vr.get("bg_alpha", "0.0"))
            self.vr_textalpha_var.set(vr.get("text_alpha", "1.0"))
            self.vr_font_var.set(vr.get("font_size", "34"))
            _oldh = vr.get("history_per_zone", "2")
            # v1.78：旧默认 0 会覆盖新默认 2 → 一次性迁移到 2（之后用户手改成 0 会被尊重）。
            # 判据：磁盘原始配置的 vr_overlay 里没有 history_ui 且 history_per_zone == "0"。
            _vr_raw = raw_cfg.get("vr_overlay") if isinstance(raw_cfg.get("vr_overlay"), dict) else {}
            _hist_migrated = False
            if ("history_ui" not in (_vr_raw or {})
                    and str((_vr_raw or {}).get("history_per_zone", "")) == "0"):
                _oldh = "2"
                _hist_migrated = True
                try:
                    self._log("ℹ 每区历史句数已从 0 调整为 2（v1.78 新默认，可在 ⑤ VR 字幕 里再改）\n")
                except Exception:
                    pass
            if _hist_migrated:
                self.vr_history_var.set("2")
            elif _safe_int(cfg.get("version", 0), 0) < 3:
                self.vr_history_var.set(str(max(0, _safe_int(_oldh, 3) - 1)))
            else:
                self.vr_history_var.set(str(_safe_int(_oldh, 2)))
            self.vr_top_vert_var.set(vr.get("top_vertical", "0.40"))
            self.vr_bot_vert_var.set(vr.get("bottom_vertical", "-0.30"))
            self.vr_split_var.set(bool(vr.get("split_panels", True)))
            self.vr_orig_color_var.set(vr.get("orig_color") or "#A6E3A1")
            self.vr_trans_color_var.set(vr.get("trans_color") or "#89DCEB")
            self.vr_bg_color_var.set(vr.get("bg_color") or "#000000")
            self._sync_engine_ui()   # 按加载到的引擎同步控件启用状态
            # 首次切换前先对齐「上一次模式」，避免把默认值写进旧模式记忆、覆盖已保存配置
            self._last_source_mode = self.source_type_var.get()
        finally:
            self._loading = was

    def on_close(self):
        # v1.72：openvr.init 被放弃后可能永久卡在 vrclient 里，shutdown 会阻塞死。
        # 先同步保存配置，再启动「硬退出兜底」计时器：2.5 秒内没正常退出就强制结束进程。
        self._save_config()
        try:
            import threading as _th, os as _os
            self._exit_guard = _th.Timer(2.5, lambda: _os._exit(0))
            self._exit_guard.daemon = True
            self._exit_guard.start()
        except Exception:
            pass
        self.stop()
        try:
            self.root.destroy()
        except Exception:
            pass


def main():
    # ── 提权闸门（必须在创建 Tk root 之前、且在 _loading 保护逻辑之外）──
    # 已确证根因：Steam 客户端自带 requireAdministrator manifest，在本机 UAC
    # 设置（ConsentPromptBehaviorAdmin=0）下静默提升；vrserver.exe 作为其子进程
    # 同样具有管理员令牌。OpenVR 初始化时会对 vrserver 调用
    # OpenProcess(SYNCHRONIZE|QUERY_INFORMATION) 以建立命名管道命名空间，非提权
    # 进程对该管理员进程调用会返回 ERROR_ACCESS_DENIED(5)，导致
    # WaitNamedPipe SteamVR_Namespace 无限重试并最终 InitError 121 →
    # VR 叠加层永远无法显示。故此处若检测到该不匹配，先尝试静默提权重启。
    try:
        if not elevation.is_admin() and elevation.steamvr_requires_admin() is True:
            print("[提权] SteamVR 正在以管理员身份运行，本程序未提权，"
                  "尝试以管理员身份静默重启…", flush=True)
            if elevation.relaunch_as_admin():
                sys.exit(0)   # 提权后的新进程接管；本进程立即退出
            # 提权失败/被取消：不退出，正常以普通权限启动，但记住这件事用于提示
            print("[提权] 提权重启失败或被取消，继续以普通权限启动"
                  "（VR 头显字幕可能无法显示）", flush=True)
            elevation.ELEVATION_BLOCKED = True
    except Exception:
        pass

    # ── 反向不匹配检测（v1.94）────────────────────────────────────────────
    # 上面那段只处理「本程序没提权、SteamVR 提权了」。反过来的组合同样是故障：
    # 本进程是管理员、SteamVR(vrserver) 是非管理员 —— 这正是 v1.93 真机现场
    # （同一台机器、同一个 vrserver pid，普通权限 init 成功、管理员 4 种模式全部
    # 报 InitError_Init_NoLogPath，而路径三项齐全、log 目录实测可写）。
    # 机理：管理员进程看到的 %LOCALAPPDATA% / 完整性级别与 vrclient 实际读取的位置
    # 未必一致，表现就是「路径全对但报日志路径未配置」。
    # 这里**只提示、只记控制台**：不做降权（降权要 CreateProcessAsUser + explorer
    # token，风险远大于收益），也不重启、不弹窗 —— 用户很反感额外弹窗。
    try:
        if elevation.is_admin() and elevation.steamvr_requires_admin() is False:
            print("[提权] 本程序以管理员身份运行，但 SteamVR 不是；"
                  "这种组合会导致头显字幕初始化失败。建议直接双击运行"
                  "（不要右键「以管理员身份运行」）。", flush=True)
    except Exception:
        pass

    # 排障：在创建任何 GUI / 启动任何线程之前，先探一次 openvr.init。
    # 用来判断「进程一启动就已经坏」还是「App 跑起来之后才坏」。
    if os.environ.get("XF_VR_DEBUG"):
        try:
            import openvr as _ovd
            try:
                _ovd.init(_ovd.VRApplication_Background)
                _r = "OK"
                try:
                    _ovd.shutdown()
                except Exception:
                    pass
            except Exception as _e:
                _r = "FAIL %s | %s" % (type(_e).__name__, _e)
        except Exception as _e2:
            _r = "IMPORT_FAIL %s | %s" % (type(_e2).__name__, _e2)
        try:
            with open(os.path.join(_BASE_DIR, "_early.txt"), "a",
                      encoding="utf-8") as _f:
                _f.write("最早期 init = %s\n" % (_r,))
        except Exception:
            pass

    try:
        root = tk.Tk()
    except Exception as e:
        print(f"无法启动 GUI: {e}")
        return
    root.report_callback_exception = lambda *a: _excepthook(*a)
    app = XunfeiTranslatorApp(root)
    # v1.82：供 worker 线程异常钩子访问（只读 _rt / _log_ring，不碰 Tk）
    globals()["_APP_INSTANCE"] = app
    # 排障入口：XF_AUTO_START=1 时启动 2.5 秒后自动点「开始监听」，
    # 便于无人值守地复现「点开始后 VR 初始化失败」的现场。生产默认不设。
    if os.environ.get("XF_AUTO_START"):
        try:
            root.after(2500, app.start)
        except Exception:
            pass
    # 启动后（_load_config() 已完成）若权限仍不匹配，在日志区给醒目提示。
    # 仅调用 _log/_log_error 写文本，不 set 任何变量，天然不会触发 _save_config。
    if elevation.ELEVATION_BLOCKED:
        try:
            app._log_error(
                "⚠ SteamVR 正在以管理员身份运行，本程序未提权，"
                "VR 头显字幕将无法显示。请关闭本程序后右键 exe → 以管理员身份运行。\n")
            app._log(f"🔍 {elevation.elevation_report()}\n")
        except Exception:
            pass
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()
    try:
        app._save_config()
    except Exception:
        pass


if __name__ == "__main__":
    main()
