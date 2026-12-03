# -*- coding: utf-8 -*-
"""
translator.py — LLM 翻译模块（OpenAI 兼容 Chat Completions 接口）

支持任意 OpenAI 兼容服务：
    POST {base_url}/chat/completions
    Headers: Authorization: Bearer {api_key}
    Body:   {"model": ..., "messages": [...], "temperature": ...}

预置服务商模板（Base URL 可按需修改）：
    豆包（火山方舟）、DeepSeek、Kimi（Moonshot）、OpenAI、自定义

设计要点：
- system prompt 约束模型「只输出译文、不解释、保留口语语气」
- 任何失败抛出 TranslationError，由调用方决定「原文照常显示 + 标红错误」
- 无第三方 SDK 依赖，仅用 requests
"""
import collections
import json
import re
import time
from dataclasses import dataclass
from typing import List, Optional

import requests

CONNECT_TIMEOUT = 5.0     # 建连超时（秒）。实测建连到 api.deepseek.com 仅 16~28ms，5s 足够。
# v1.41：读取超时 45 → 15s。45s 一次慢请求会让该方向的识别线程卡 45 秒
# （_busy 期间实时字幕不更新），改为 15s：既容忍服务端抖动，又不长时间堵住流水线。
READ_TIMEOUT = 15.0
# requests 的 timeout 支持 (连接超时, 读取超时) 元组；translate() 里 post() 直接用它。
# 保留 DEFAULT_TIMEOUT 这个名字（LLMConfig.timeout 仍以它为默认值），但值改为元组。
DEFAULT_TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)
MAX_ATTEMPTS = 3        # 总尝试次数（首次 + 最多 2 次重试）
RETRY_INTERVAL = 0.6    # 重试间隔（秒）

# 预置服务商模板：显示名 -> (BaseURL, 默认模型名, 说明)
PROVIDER_TEMPLATES = {
    "豆包（火山方舟）": (
        "https://ark.cn-beijing.volces.com/api/v3",
        "doubao-seed-2-0-mini-260428",
        # v1.48：实测（2026-10-20）mini 档中位 2.28s / P90 2.89s，是当前账号可用的最快豆包模型；
        # 也可填接入点 ID（ep-…）。前提：先在方舟控制台「开通管理」里开通该模型。
        "模型 ID 直接填（推荐 doubao-seed-2-0-mini-260428，实测中位 2.3 秒）"
        "或接入点 ID（ep-…）；需先在控制台「开通管理」开通",
    ),
    "DeepSeek": (
        "https://api.deepseek.com",
        "deepseek-chat",
        "DeepSeek 官方 API。推荐 deepseek-chat：2026-10-20 两轮交叉实测，"
        "chat 中位 0.72s / P90 0.88s，flash 中位 1.17s / P90 1.59s，chat 快约 40%",
    ),
    "Kimi（Moonshot）": (
        "https://api.moonshot.cn/v1",
        "moonshot-v1-8k",
        "月之暗面 Kimi",
    ),
    "OpenAI": (
        "https://api.openai.com/v1",
        "gpt-4o-mini",
        "OpenAI 官方或反向代理",
    ),
    "自定义": (
        "",
        "",
        "自行填写 BaseURL 与模型名（OpenAI 兼容即可）",
    ),
}

# 翻译方向下拉：显示名 -> 送入模型的英文语言名
# 覆盖讯飞识别层支持的全部「外语」（见 xunfei_translator.LANG_OPTIONS 中走 {"language":...}
# 的 14 种 + 英语 + 粤语）。中文方言/民族语（上海话、藏语…）**故意不收录**——它们本质是中文，
# 保持原样透传给 LLM 即可（见 ZH_DIALECT_NAMES 与 missing_language_names()）。
LANGUAGE_NAMES = {
    "中文": "Chinese",
    "英语": "English",
    "日语": "Japanese",
    "韩语": "Korean",
    "俄语": "Russian",
    "西班牙语": "Spanish",
    "法语": "French",
    "德语": "German",
    "葡萄牙语": "Portuguese",
    "意大利语": "Italian",
    "泰语": "Thai",
    "越南语": "Vietnamese",
    "印尼语": "Indonesian",
    "阿拉伯语": "Arabic",
    "印地语": "Hindi",
    "土耳其语": "Turkish",
    "粤语": "Cantonese",
}

# 语言显示名 -> ISO 码（供 Soniox 内置翻译 target_language 使用；键与 LANGUAGE_NAMES 一致）
LANGUAGE_CODES = {
    "中文": "zh", "英语": "en", "日语": "ja", "韩语": "ko", "俄语": "ru",
    "西班牙语": "es", "法语": "fr", "德语": "de", "葡萄牙语": "pt",
    "意大利语": "it", "泰语": "th", "越南语": "vi", "印尼语": "id",
    "阿拉伯语": "ar", "印地语": "hi", "土耳其语": "tr",
}

# ISO 码 -> 显示名 的反向映射（供 Soniox 检测语言回填翻译源语言用）
ISO_TO_LANGUAGE = {v: k for k, v in LANGUAGE_CODES.items()}
# 额外补几个常见语言（不在下拉框里，但 Soniox 可能检测出来；用于日志/源语言提示）
ISO_TO_LANGUAGE_EXTRA = {
    "zh": "中文", "en": "英语", "ja": "日语", "ko": "韩语", "ru": "俄语",
    "es": "西班牙语", "fr": "法语", "de": "德语", "pt": "葡萄牙语",
    "it": "意大利语", "th": "泰语", "vi": "越南语", "id": "印尼语",
    "ar": "阿拉伯语", "hi": "印地语", "tr": "土耳其语",
    "nl": "荷兰语", "pl": "波兰语", "sv": "瑞典语", "uk": "乌克兰语",
    "he": "希伯来语", "fa": "波斯语", "ms": "马来语", "tl": "他加禄语",
    "cs": "捷克语", "da": "丹麦语", "fi": "芬兰语", "el": "希腊语",
    "hu": "匈牙利语", "no": "挪威语", "ro": "罗马尼亚语", "sk": "斯洛伐克语",
}


def language_from_iso(code: str) -> str:
    """ISO 语言码 → 中文显示名。未知码/空串返回空串（调用方回退到用户手选设置）。

    大小写不敏感；不抛异常。Soniox 的 language 字段通常是两位小写（如 "ja"），
    这里也兼容带地区的写法（"ja-JP" 取语言部分 "ja"）。
    """
    try:
        c = (code or "").strip().lower()
        if not c:
            return ""
        # 兼容 "ja-JP" / "zh_CN" 这类带地区码
        c = c.replace("_", "-").split("-", 1)[0]
        return ISO_TO_LANGUAGE_EXTRA.get(c) or ISO_TO_LANGUAGE.get(c) or ""
    except Exception:
        return ""


# 「自定义」时直接把用户输入作为语言名使用
TARGET_LANGUAGE_OPTIONS = ["英语", "中文", "日语", "韩语", "俄语", "西班牙语", "法语", "德语",
                           "葡萄牙语", "意大利语", "泰语", "越南语", "印尼语", "阿拉伯语",
                           "印地语", "土耳其语", "粤语", "自定义"]

# 源语言下拉中新增的「自动双向」选项：仅用于中英互译。
# 选中后由 detect_zh_en() 依据识别出的原文自动判定方向（中文→英语 / 英语→中文）。
# ⚠ 该字符串是「哨兵值」，绝不能作为语言名直接送进 build_system_prompt()
#   （LANGUAGE_NAMES 里没有它，会被原样塞进 prompt）——必须在调用翻译前解析掉。
AUTO_SOURCE_ZH_EN = "中英互译（自动）"

# 「中英互译（自动）」仅对中英生效；韩/日等其它语言保持「固定方向」，不提供自动。
SOURCE_LANGUAGE_OPTIONS = ["中文", AUTO_SOURCE_ZH_EN, "英语", "日语", "韩语",
                           "俄语", "西班牙语", "法语", "德语",
                           "葡萄牙语", "意大利语", "泰语", "越南语", "印尼语",
                           "阿拉伯语", "印地语", "土耳其语", "粤语", "自定义"]

# 中文方言/变体白名单：这些识别语言本质是中文，**不配英文名**（保持原样透传给 LLM）。
# 显式列举——不靠「含『话』字」之类脆弱规则（否则「普通话」不含"话"、「维吾尔语」含非中文语义都会误判）。
# 注：粤语(cantonese-ed16k)虽也是中文变体，但作为独立识别引擎、常需译为标准中文或外语，
#     故**不入本表**、纳入 LANGUAGE_NAMES（Cantonese）以便正规表达。
ZH_DIALECT_NAMES = {
    "普通话",
    # 官话/方言（23 种中文方言，粤语除外）
    "东北话", "河南话", "天津话", "长沙话", "山东话", "武汉话", "合肥话",
    "南昌话", "河北话", "闽南话", "客家话", "贵州话", "甘肃话", "宁夏话",
    "台湾话", "云南话", "太原话", "山西话", "皖北话", "上海话", "苏州话",
    "南京话",
    # 民族语言（本质为中文语境，讯飞按方言端点识别，不配英文名）
    "藏语", "维吾尔语", "彝语", "壮语",
}


def missing_language_names(asr_language_names):
    """返回「非中文方言但缺少英文名映射」的识别语言列表（一致性自检用）。

    输入通常是 ``xunfei_translator.LANG_NAMES``。用于保证：讯飞识别层新增外语时，
    一跑本函数即可发现有没有漏配 ``LANGUAGE_NAMES``（漏配会被原样塞进英文提示词）。

    Args:
        asr_language_names: 讯飞识别语言显示名列表。

    Returns:
        需要英文名却未在 LANGUAGE_NAMES 中的语言名列表（按输入顺序）；全部齐备时返回 []。
    """
    return [n for n in asr_language_names
            if n not in ZH_DIALECT_NAMES and n not in LANGUAGE_NAMES]


class TranslationError(Exception):
    """翻译异常。"""


def detect_zh_en(text: str, default: str = "中文") -> str:
    """判断一段文本主要是「中文」还是「英语」，返回 "中文" 或 "英语"。

    仅用于「中英互译（自动）」模式决定翻译方向。规则（简单但对抗噪鲁棒）：
      - 只要出现任意 CJK 统一汉字（U+4E00~U+9FFF）→ 判为 "中文"
        （一整句英文里几乎不可能混入汉字，所以这个判据误判率极低；
         反过来「中文里夹英文单词」很常见，故以汉字为最高优先级）
      - 否则只要含有 ASCII 字母（A-Z/a-z）→ 判为 "英语"
      - 两者都没有（纯数字 / 标点 / emoji / 空串，或韩文/日文假名等）→ 返回 default

    Args:
        text: 识别出的原文。
        default: 无法判定时返回的值（默认 "中文"）。

    Returns:
        "中文" 或 "英语"（或 default）。

    Note:
        韩文（谚文）、日文（假名）等既非汉字也非 ASCII 字母。若用户在「中英互译
        （自动）」模式下误说韩/日（本模式不支持），会落到 default（中文），
        即按「中文→英语」处理；不会崩溃，属可接受的误用兜底。
    """
    if not text:
        return default
    if any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return "中文"
    if any(ch.isascii() and ch.isalpha() for ch in text):
        return "英语"
    return default


def build_system_prompt(source_lang: str, target_lang: str) -> str:
    """构造翻译用的 system prompt（只输出译文）。

    v1.32 重写，原因（都是实测出来的问题）：
    - 旧提示词末尾有「If the text is already in {tgt}, return it unchanged.」，
      等于给模型一条逃生口 —— 它经常据此把中文原样返回（用户看到的「中文进中文出」）。
    - 旧提示词太长、约束太多，模型反而会附注、给多个候选（用户看到的「两行英语」）。
    现在只保留四句硬约束：翻成什么 / 只输出译文 / 一行对一行 / 保留口语与专名。
    """
    src = LANGUAGE_NAMES.get(source_lang, source_lang or "auto")
    tgt = LANGUAGE_NAMES.get(target_lang, target_lang)
    return (
        f"You are a translator. Translate from {src} into {tgt}.\n"
        f"Output only the translated text: no quotes, no explanations, no language "
        f"labels, no alternatives, no notes.\n"
        f"One output line per input line. Keep the colloquial spoken tone; "
        f"preserve names, numbers and emoji."
    )


def build_strict_prompt(source_lang: str, target_lang: str) -> str:
    """v1.42：更硬的重试提示词（第一次输出被清洗成空时，最多再用一次）。

    针对真实问题：DeepSeek 偶发不守格式（回显原文 / 加标签前缀 / 加解释 / 拒答），
    导致清洗后为空、只剩原文。此处用最强约束再要一次，仍不行就返回空（上游显示失败原因）。
    """
    src = LANGUAGE_NAMES.get(source_lang, source_lang or "auto")
    tgt = LANGUAGE_NAMES.get(target_lang, target_lang)
    return (
        f"Translate {src} into {tgt}. "
        f"OUTPUT THE TRANSLATION ONLY. "
        f"Never repeat the source text. "
        f"Never add labels, prefixes, quotes, notes, or explanations. "
        f"If you cannot translate, output nothing."
    )


# v1.85：「这段文字里有没有**需要翻译的字符**」的判定表。
# 只列**文字系统**（字母/汉字/假名…），不含数字、标点、空白、emoji。
# 用途见 _has_translatable_char。
_TRANSLATABLE_RE = re.compile(
    "["
    "A-Za-z"                    # 拉丁字母（英/西/法/德/葡/意/印尼/越南…）
    "\u00c0-\u024f"             # Latin-1 补充 + Latin Extended-A/B（é ü ñ ł …）
    "\u1e00-\u1eff"             # Latin Extended Additional（越南语声调字母）
    "\u0370-\u03ff"             # 希腊文
    "\u0400-\u04ff"             # 西里尔文（俄语）
    "\u0590-\u05ff"             # 希伯来文
    "\u0600-\u06ff"             # 阿拉伯文
    "\u0900-\u097f"             # 天城文（印地语）
    "\u0e00-\u0e7f"             # 泰文
    "\u3040-\u30ff"             # 日文假名
    "\u3400-\u4dbf"             # CJK 扩展 A
    "\u4e00-\u9fff"             # CJK 基本区（汉字）
    "\uf900-\ufaff"             # CJK 兼容表意文字
    "\uac00-\ud7af"             # 韩文音节
    "\uff21-\uff3a\uff41-\uff5a"  # 全角拉丁字母
    "]"
)


def _has_translatable_char(s: str) -> bool:
    """字符串里是否含**任何需要翻译的字符**（字母 / 汉字 / 假名 / 谚文 …）。

    纯数字（"123"）、纯标点（"..." / "!!!"）、纯日期（"2026-10-29"）、纯 emoji
    都返回 False —— 这类内容翻成任何语言都还是它自己，不需要调 LLM。

    v1.85 为什么要有它（用户实测报的 bug）：
        ``_clean_translation`` 里有条「这行等于原文 → 当作模型回显，丢弃」的规则，
        本意是防模型偷懒把中文原样返回。但 "123" 翻成英语还是 "123"，
        必然命中该规则 → 译文被洗成空串 → 上层判定「翻译失败：未知原因」，
        并把「123（翻译失败）」广播到整个 VRChat 房间。

    Args:
        s: 待判定字符串。None 安全。

    Returns:
        bool：含可翻译字符为 True；空串 / 纯符号为 False。
    """
    return bool(_TRANSLATABLE_RE.search(s or ""))


@dataclass
class LLMConfig:
    """LLM 连接配置。"""
    base_url: str = "https://api.deepseek.com"
    api_key: str = ""
    model: str = "deepseek-chat"
    # v1.34：主服务失败时的免费兜底（自动 / MyMemory / Google / 关闭）
    fallback: str = "自动"
    # timeout 可为 float，也可为 (connect, read) 元组（requests 原生支持）。
    timeout: tuple = DEFAULT_TIMEOUT

    @property
    def endpoint(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"


class Translator:
    """OpenAI 兼容的翻译客户端。"""

    def __init__(self, config: Optional[LLMConfig] = None):
        self.config = config or LLMConfig()
        # 最近一次 translate() 的实际耗时（秒）。成功/失败都会更新；供 UI 日志显示。
        self.last_elapsed = 0.0
        # 最近一次是哪个免费接口兜的底（空串 = 用的主服务）。供 UI 日志提示。
        self.last_fallback = ""
        # v1.85：最近一次拿到的**模型原始返回**（未经 _sanitize_llm_output 清洗）。
        # 诊断专用 —— 译文被清洗成空时，只有它能证明「模型其实返回了内容」。
        self.last_raw = ""
        # v1.85：最近 20 次翻译的字段级诊断记录（见 diag_snapshot()）。
        # ⚠ 隐私红线：只存原文长度 + **前 8 个字**，绝不存完整原文
        #   （原文是用户的说话内容，诊断报告是要发给开发者的）。
        self.diag_ring = collections.deque(maxlen=20)
        self._session = requests.Session()
        # 强制直连：完全绕过系统/环境代理（如 iKuuu VPN 127.0.0.1:7890）。
        # trust_env=False 让 requests 不读 HTTP_PROXY/HTTPS_PROXY 环境变量与注册表代理；
        # proxies 显式置空兜底禁用。
        self._session.trust_env = False
        self._session.proxies = {"http": None, "https": None}

    def update_config(self, config: LLMConfig) -> None:
        self.config = config

    def translate(self, text: str, source_lang: str = "中文", target_lang: str = "英语") -> str:
        """翻译一段文本（并记录本次墙钟耗时）。

        Args:
            text: 待翻译文本（原文）。
            source_lang: 源语言显示名。
            target_lang: 目标语言显示名。
        Returns:
            译文文本。
        Raises:
            TranslationError: 配置缺失、网络错误、服务返回异常时。

        Side effect:
            无论成功或失败（含抛异常），都会把本次实际耗时（秒）写入 self.last_elapsed。
        """
        _t0 = time.monotonic()
        self.last_fallback = ""
        self.last_raw = ""
        _out = ""
        _err = ""
        try:
            try:
                # ---- v1.85b：纯数字 / 纯符号 / 纯 emoji → 无需翻译，原样透传 ----
                # 放在 `_mode` 分支**之前**：选了免费兜底引擎（MyMemory / Google）时
                # 也要省掉这次无谓的 HTTP 往返 —— 否则说一句「123」照样发一次请求，
                # 还白白吃掉免费接口的每日限额/触发限流。
                # AI 翻译路径由 _translate_impl 里同一个早退兜住（那条要留在配置校验
                # 之后），这里让**三条引擎路径行为一致**。
                #
                # ⚠ 两个不能破的约束：
                #   ① 空文本必须照旧走原流程 —— 最终由 _translate_impl 抛
                #      「待翻译文本为空」，绝不能在这里被静默吞掉，所以加了 `_t and`。
                #   ② AUTO_SOURCE_ZH_EN 哨兵此时尚未解析，但不影响本判定：
                #      纯数字不含任何字母/汉字，detect_zh_en 的结果不改变结论。
                _t = (text or "").strip()
                if _t and not _has_translatable_char(_t):
                    self.last_raw = _t        # 诊断：透传也要留痕
                    _out = _t
                    return _out

                # v1.34：翻译引擎**三选一**（用户要求：不做自动兜底）
                #   AI 翻译        —— 调你配置的 OpenAI 兼容服务，质量最好，按量收费
                #   MyMemory 免费  —— 免 Key，国内可直连，质量一般
                #   Google 免费    —— 免 Key，比 MyMemory 好，但国内需代理
                _mode = str(getattr(self.config, "fallback", "AI 翻译") or "AI 翻译")
                _mode = LEGACY_FALLBACK_MAP.get(_mode, _mode)
                if _mode in ("MyMemory（免费·国内）", "Google（免费·需代理）"):
                    fb, who = free_translate(text, source_lang, target_lang, _mode)
                    if fb:
                        self.last_fallback = who
                        self.last_raw = fb          # 诊断：存原始返回，再清洗
                        _out = _clean_translation(fb, text) or fb
                        return _out
                    raise TranslationError(
                        f"{_mode} 没有返回结果（网络不通 / 被限流 / 该语言不支持），"
                        f"可改用「AI 翻译」或在设置里换一个免费引擎")
                _out = self._translate_impl(text, source_lang, target_lang)
                return _out
            except Exception as e:
                _err = str(e).strip() or type(e).__name__
                raise
        finally:
            try:
                self.last_elapsed = time.monotonic() - _t0
            except Exception:
                pass
            # v1.85：成功、空译文、抛异常**三种出口都要留痕**，否则「译文被清洗成空」
            # 这类问题在诊断里完全不可见（用户只能看到「未知原因」）。
            self._diag_append(text, source_lang, target_lang, _out, _err)

    def _diag_append(self, text: str, source_lang: str, target_lang: str,
                     out: str, err: str) -> None:
        """往诊断环形缓冲追加一条字段级记录。只吞不抛（诊断绝不能影响主流程）。

        ⚠ 隐私红线：``orig_head`` 只存**前 8 个字**，绝不存完整原文。

        Args:
            text: 原文（只取长度与前 8 字）。
            source_lang: 源语言显示名。
            target_lang: 目标语言显示名。
            out: 本次译文案（清洗后）。
            err: 异常信息（空串 = 没抛异常）。
        """
        try:
            self.diag_ring.append({
                "ts": time.time(),
                "src": source_lang,
                "tgt": target_lang,
                "orig_len": len(text or ""),
                "orig_head": (text or "")[:8],
                "raw_len": len(self.last_raw or ""),
                "raw_head": (self.last_raw or "")[:12],
                "out_len": len(out or ""),
                "elapsed": getattr(self, "last_elapsed", 0.0),
                "fallback": getattr(self, "last_fallback", ""),
                "error": err or "",
            })
        except Exception:
            pass

    def diag_snapshot(self) -> list:
        """返回最近若干次翻译的字段级诊断记录（最多 20 条，只读副本）。

        Returns:
            list[dict]：每条含 ts/src/tgt/orig_len/orig_head/raw_len/raw_head/
            out_len/elapsed/fallback/error。读取失败时返回空列表。
        """
        try:
            return list(self.diag_ring)
        except Exception:
            return []

    def _translate_impl(self, text: str, source_lang: str = "中文", target_lang: str = "英语") -> str:
        """translate() 的实际实现（不含耗时统计）。"""
        text = (text or "").strip()

        # ---- 防御性解析「中英互译（自动）」哨兵值（双保险）----
        # 主路径已在调用点解析方向；这里再兜一次，确保任何调用路径都不会把
        # 中文选项名 "中英互译（自动）" 直接塞进 build_system_prompt()。
        if source_lang == AUTO_SOURCE_ZH_EN:
            # v1.32：这个选项只用来**判定源语言**，不再覆盖目标语言。
            # 旧代码会把目标强制改成 英语/中文，导致用户在「③ 翻译」里设的目标被无视
            # （例如目标设了日语，说中文时却被翻成英语）。
            source_lang = detect_zh_en(text, default="中文")

        if not text:
            raise TranslationError("待翻译文本为空")
        if not self.config.api_key:
            raise TranslationError("未配置 API Key（请在「设置 → 翻译」中填写）")
        if not self.config.base_url:
            raise TranslationError("未配置 Base URL")
        if not self.config.model:
            raise TranslationError("未配置模型名")

        # ---- v1.85：纯数字 / 纯符号 / 纯 emoji → 无需翻译，原样透传 ----
        # 背景（用户实测报的 bug）：说「123」被判成「翻译失败：未知原因」。
        # 根因是这类内容翻成任何语言都还是它自己，必然被 _clean_translation 的
        # 「这行等于原文 → 当作模型回显丢弃」规则误杀 → 译文空 → 上层报失败。
        # 这里直接不调 LLM：既省一次网络往返，又从根本上杜绝误判。
        # ⚠ 两个位置约束：
        #   ① 必须在 AUTO_SOURCE_ZH_EN 哨兵被解析掉**之后**（上面已做），
        #      否则 detect_zh_en() 没机会判定方向；
        #   ② 放在配置校验**之后**——Key / URL / 模型没填是必须暴露的真问题，
        #      不能让一句 "123" 把它悄悄盖过去。
        if not _has_translatable_char(text):
            self.last_raw = text
            return text

        # 第一次：标准提示词
        content = self._call_llm(build_system_prompt(source_lang, target_lang), text)
        # v1.85：先存**未经清洗**的原始返回（诊断用），再交给清洗。
        # 顺序不能反 —— 译文被洗成空时，这是唯一能证明「模型其实有返回」的证据。
        self.last_raw = content
        result = _sanitize_llm_output(content, text, target_lang)
        # v1.42：模型偶发不守格式（回显原文/带标签/带解释/拒答）被清洗成空 →
        # 用更严格的提示词**最多重试一次**；source==target 属合法相同，不重试。
        if not result and text and source_lang != target_lang:
            try:
                content2 = self._call_llm(build_strict_prompt(source_lang, target_lang), text)
                self.last_raw = content2
                result = _sanitize_llm_output(content2, text, target_lang)
            except TranslationError:
                result = ""
        return result

    def _call_llm(self, system_prompt: str, user_text: str) -> str:
        """发送一次翻译请求（含网络错误 / 5xx 重试），返回模型原始 content。

        Raises:
            TranslationError: 配置/鉴权(4xx)/解析错误，或网络重试耗尽。
        """
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ]
        body = {
            "model": self.config.model,
            "messages": messages,
            # v1.32：0.0 保证同一句每次输出一致（0.3 时会时而行、时而多行）
            "temperature": 0.0,
            "stream": False,
        }
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }

        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        last_err = "翻译失败"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            # ---- 发送请求（请求失败/超时 → 可重试）----
            try:
                r = self._session.post(self.config.endpoint, headers=headers,
                                       data=payload, timeout=self.config.timeout)
            except requests.RequestException as e:
                last_err = f"翻译请求失败：{e}"
                if attempt < MAX_ATTEMPTS:
                    time.sleep(RETRY_INTERVAL)
                    continue
                break

            # ---- HTTP 4xx：鉴权/参数错误，不重试，立即抛 ----
            if 400 <= r.status_code < 500:
                raise TranslationError(
                    f"翻译服务返回 HTTP {r.status_code}：{_extract_error(r)}")

            # ---- HTTP 5xx：服务端错误，可重试 ----
            if r.status_code >= 500:
                last_err = f"翻译服务返回 HTTP {r.status_code}：{_extract_error(r)}"
                if attempt < MAX_ATTEMPTS:
                    time.sleep(RETRY_INTERVAL)
                    continue
                break

            # ---- 其它非 200（3xx 等）：不重试 ----
            if r.status_code != 200:
                raise TranslationError(
                    f"翻译服务返回 HTTP {r.status_code}：{_extract_error(r)}")

            # ---- 200：解析响应（解析类错误不重试，直接抛）----
            try:
                data = r.json()
            except ValueError:
                raise TranslationError("翻译服务返回非 JSON 响应")

            try:
                choices: List[dict] = data["choices"]
                content = choices[0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                raise TranslationError(f"翻译响应格式异常：{str(data)[:200]}")
            return content

        # ---- 重试耗尽 ----
        raise TranslationError(f"{last_err}（已重试 {MAX_ATTEMPTS - 1} 次）")


_WRAP_PAIRS = (('"', '"'), ("“", "”"), ("「", "」"), ("『", "』"), ("'", "'"), ("《", "》"))


def _strip_wrap_quotes(s: str) -> str:
    """去掉**首尾成对**的包裹引号/反引号；只剥一层，不碰句中的引号。

    例：`"Hello"` → `Hello`；`“你好”` → `你好`；`Hello "world"` → 原样（不在首尾成对）。
    """
    s = (s or "").strip()
    # 反引号单独处理：模型常把整句包在 ``` 或 ` 里
    if len(s) >= 2 and s.startswith("`") and s.endswith("`"):
        s = s.strip("`").strip()
    for a, b in _WRAP_PAIRS:
        if len(s) >= 2 and s.startswith(a) and s.endswith(b):
            return s[1:-1].strip()
    return s


def _clean_translation(result: str, source_text: str) -> str:
    """清洗模型输出，解决四类真实问题：

    1. 整段/单行被引号或反引号包住 → 去掉，否则字幕里会多出 `"`。
    2. 连续重复行（模型给了两个候选）→ 只保留第一行，避免「两行英语」。
    3. 某一行与原文完全相同 → 丢掉，避免「中文原样返回」重复显示。
    4. 全是空行/纯空白 → 返回空串，由上游只显示原文。

    注意处理顺序：**必须先逐行剥、再兜一次整段**。
    反例（v1.32 自测抓到的）：模型输出 `"Hello."\\n"How are you?"`，
    若先剥整段，首尾两个 `"` 会被当成一对剥掉，中间残留 `Hello."\\n"How are you?`。
    """
    raw = (result or "").strip()
    if not raw:
        return ""

    src_lines = {(ln or "").strip() for ln in (source_text or "").splitlines() if (ln or "").strip()}
    out = []
    for ln in raw.splitlines():
        t = _strip_wrap_quotes(ln)      # 逐行剥（模型常按行加引号）
        if not t:
            continue
        # v1.85：只对**含可翻译字符**的行启用「等于原文 → 当作模型回显丢弃」。
        # "123" / "..." / "2026-10-29" / emoji 这类不含任何字母汉字的行，
        # 译文本来就必然等于原文；照旧丢弃 = 把有效译文误判成「模型没翻译」，
        # 用户看到的就是「翻译失败：未知原因」。加上这个守卫后这类行会被保留。
        # 真正的「模型偷懒回显中文原文」（含汉字）仍然会被正确丢弃。
        if t in src_lines and _has_translatable_char(t):
            continue
        if out and t == out[-1]:        # 与上一行完全相同 → 去重
            continue
        out.append(t)

    s = "\n".join(out).strip()
    # v1.85 兜底：上面把整段误杀干净了（out 为空但原本有内容），
    # 且原文本身不含可翻译字符 → 整句都是数字/符号，用原始输出兜底，
    # 不要返回空串、把「其实有译文」粉饰成「翻译失败」。
    if not s and raw and not _has_translatable_char(source_text or ""):
        return _strip_wrap_quotes(raw)
    # 兜底：整段被一对引号包住、且内部是真正的多行译文（如 '"Hello\\nWorld"'）
    s = _strip_wrap_quotes(s)
    return s


# v1.42：模型偶发「不守格式」噪声的识别正则
_LABEL_RE = re.compile(
    r"^\s*(译文|翻译结果|翻译|英文|日文|中文|目标语言|Translation|Translated|English|Output|Result)"
    r"\s*[:：]\s*", re.IGNORECASE)
_LEADIN_RE = re.compile(
    r"^\s*(以下是|下面是|翻译如下|译文如下|翻译为|翻译成|这是|好的[，,]?|当然[，,]?"
    r"|Sure[!,. ]*|Here(?:'s| is)\b)", re.IGNORECASE)
_TAILNOTE_RE = re.compile(
    r"[(（][^()（）]*(?:注意|说明|注：|Note|lit\.|literally|informal)[^()（）]*[)）]\s*$",
    re.IGNORECASE)
_REFUSAL_RE = re.compile(
    r"(无法翻译|我不能|作为(?:一个)?AI|I cannot|I'm sorry, but|As an AI)", re.IGNORECASE)

# v1.43：引导语与译文之间用「破折号 / 前后带空格的连字符」连接、且**没有冒号**的情况。
#   "Here is the translation — Good morning"  →  "Good morning"
# 只切「行内第一个」分隔符；左侧必须 ≤30 字符且是**明确的引导语句式**（见下），
# 因此 "Hello — how are you" / "Time: 3pm" 这类正常译文不会被误切。
_DASH_SEP_RE = re.compile(r"—|–|(?<=\s)-(?=\s)")
# v1.44：把旧判据「左侧**含**某个关键词」收紧为「左侧必须**匹配引导语句式**」。
# 旧判据太宽，实测会把正常译文切坏：
#   'I translated it — no, I did not' → 'no, I did not'（意思反了）
#   'The translation — a rough one'   → 'a rough one'（丢主语）
_LEADIN_WORD_RE = re.compile(
    r"("
    r"here\s+is"                      # Here is (the translation) —
    r"|here's"                        # Here's the translation —
    r"|this\s+is\s+the\s+translation"  # This is the translation —
    r"|the\s+translation\s+is"        # The translation is —
    r"|translation\s+is"              # Translation is —
    r"|以下是"                         # 以下是翻译 —
    r"|下面是"                         # 下面是译文 —
    r"|翻译如下"                       # 翻译如下 —
    r"|译文如下"                       # 译文如下 —
    r"|翻译结果"                       # 翻译结果 —
    r")",
    re.IGNORECASE)
# v1.44 负向守卫（双保险）：左侧以人称代词开头 → 明显是一句正常句子，绝不切。
_NOT_LEADIN_RE = re.compile(
    r"^(I|I'm|we|we're|they|they're|he|she|it|you)\b", re.IGNORECASE)
# 左侧引导语的字符数上限（超过即认为不是引导语，避免误伤正文）
LEADIN_DASH_MAX_LEFT = 30


def _strip_leadin_dash(line: str) -> str:
    """v1.43/v1.44：把「引导语 — 译文」型的一行剥成只剩译文。

    只在**第一个**分隔符（``—`` / ``–`` / 前后带空格的 ``-``）处切一次，且必须同时满足：
      1. 分隔符左侧（strip 后）长度 ≤ ``LEADIN_DASH_MAX_LEFT``（30）；
      2. 左侧**不是**以人称代词开头的正常句子（``I / we / they / he / she / it / you``）；
      3. 左侧**匹配明确的引导语句式**（here is / here's / this is the translation /
         the translation is / translation is / 以下是 / 下面是 / 翻译如下 / 译文如下 / 翻译结果）。
    否则原样返回，避免把 ``Hello — how are you`` / ``I translated it — no`` 这类正常译文切坏。

    Args:
        line: 已 strip 的单行文本。

    Returns:
        剥掉左侧引导语后的右侧内容（已 strip）；不满足条件时原样返回。
        右侧为空时返回空串，由调用方丢弃整行。
    """
    text = line or ""
    m = _DASH_SEP_RE.search(text)
    if m is None:
        return text
    left = text[:m.start()].strip()
    right = text[m.end():].strip()
    if len(left) > LEADIN_DASH_MAX_LEFT:
        return text
    if _NOT_LEADIN_RE.match(left):
        return text                      # 正常句子（I/we/they/…开头）→ 绝不切
    if not _LEADIN_WORD_RE.search(left):
        return text
    return right


def _sanitize_llm_output(result, source_text, target_lang) -> str:
    """v1.42：剥掉模型偶发「不守格式」的内容，再交给 _clean_translation。

    处理（顺序）：① 代码围栏 ② 拒答/元话语→空 ③ 标签前缀 + 纯引导语行
    ④ 行尾括号注释 ⑤ 原有清洗（引号 / 重复行 / 等于原文 / 空）。

    仅匹配**已知标签/引导语**，不会误删正文里的冒号（例如 "Time: 3pm"）。
    """
    s = (result or "").strip()
    if not s:
        return ""

    # ① 代码围栏：去掉首/尾 ```（或 ```lang）行
    lines = s.splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    s = "\n".join(lines).strip()
    if not s:
        return ""

    # ② 拒答 / 元话语 → 空串（上游会触发一次严格重试）
    if _REFUSAL_RE.search(s):
        return ""

    # ③ 逐行：去标签前缀；纯引导语行丢弃（带冒号的取冒号后正文）
    out = []
    for ln in s.splitlines():
        t = ln.strip()
        if not t:
            continue
        t = _LABEL_RE.sub("", t).strip()
        if not t:
            continue
        # ③a v1.43：引导语 + 破折号/连字符 连接（无冒号）→ 只保留右侧译文
        # 例："Here is the translation — Good morning" → "Good morning"
        # 必须放在下面「纯引导语行（len<20 直接丢弃）」之前：否则 "翻译如下 – 早上好"
        # 这类中文短句会先被整行丢掉（实测踩到）。
        t = _strip_leadin_dash(t).strip()
        if not t:
            continue
        if _LEADIN_RE.match(t):
            if ":" in t or "：" in t:
                t = re.split(r"[:：]", t, 1)[1].strip()
            # v1.85：没有显式分隔符时**不再丢弃整行**。
            # 旧逻辑是 `elif len(t) < 20: continue` —— 但 _LEADIN_RE 里的
            # 「这是」「好的」「当然」「Here is」本身就是高频**合法译文**开头，
            # 于是这些真译文被整行吃掉，用户看到「翻译失败」：
            #   OK → 好的            被丢
            #   This is my friend → 这是我的朋友   被丢
            #   这是我的猫 → Here is my cat         被丢
            #   Of course → 当然     被丢
            # 真正的引导语几乎必然带分隔符（"译文如下：xxx" / "Here is … — xxx"），
            # 所以无分隔符时按译文保留。宁可偶尔留一句引导语，不能吞掉真译文。
        if not t:
            continue
        out.append(t)
    s = "\n".join(out).strip()
    if not s:
        return ""

    # ④ 行尾括号注释（Note / 说明 / 注 等）
    s = _TAILNOTE_RE.sub("", s).strip()

    # ⑤ 原有清洗
    return _clean_translation(s, source_text)


# ============================================================ 免费兜底翻译（v1.34）
# 参考 Kikitan Translator 的思路：主翻译（要 Key、按量收费）失败时，
# 自动切换到**免 Key 的免费接口**，保证"翻译不出来"不会变成"完全没字幕"。
#
# ⚠ 实测（2026-10-18，本机国内网络）：
#     · MyMemory  api.mymemory.translated.net   可用，约 2.0 秒
#     · Google    translate.googleapis.com      超时（国内不通，需代理/在国外）
#   所以「自动」= 先 MyMemory，失败再 Google。质量肯定不如 DeepSeek，只当救急。
FREE_FALLBACK_MODES = ["AI 翻译", "MyMemory（免费·国内）", "Google（免费·需代理）"]
# 旧配置里的「自动 / 关闭」统一映射到「AI 翻译」
LEGACY_FALLBACK_MAP = {"自动": "AI 翻译", "关闭": "AI 翻译", "MyMemory": "MyMemory（免费·国内）",
                       "Google": "Google（免费·需代理）"}


def _free_google(text, src_code, tgt_code, timeout=6.0):
    """Google 免费接口（client=gtx，不需要 Key）。国内通常不通。"""
    import urllib.parse
    url = ("https://translate.googleapis.com/translate_a/single"
           f"?client=gtx&sl={src_code}&tl={tgt_code}&dt=t&dj=1&q="
           + urllib.parse.quote(text))
    s = requests.Session()
    s.trust_env = False
    s.proxies = {"http": None, "https": None}
    r = s.get(url, timeout=timeout)
    r.raise_for_status()
    data = r.json()
    out = "".join(seg.get("trans", "") for seg in (data.get("sentences") or []))
    return out.strip()


def _free_mymemory(text, src_code, tgt_code, timeout=8.0):
    """MyMemory 免费接口（不需要 Key，国内可直连；有频率/每日限额）。

    注意：限额用尽时 MyMemory 会把告警文本塞进 ``translatedText``。这时**必须抛错**
    （而不是返回空串），否则上层只会看到「没有译文」，用户永远不知道是额度问题。
    """
    import urllib.parse
    url = ("https://api.mymemory.translated.net/get?q="
           + urllib.parse.quote(text)
           + f"&langpair={src_code}|{tgt_code}")
    s = requests.Session()
    s.trust_env = False
    s.proxies = {"http": None, "https": None}
    r = s.get(url, timeout=timeout)
    r.raise_for_status()
    data = r.json()
    out = ((data.get("responseData") or {}).get("translatedText") or "").strip()
    up = out.upper()
    # ① 额度/限流类告警 → 抛「额度已用完」，让 UI 明确提示改用 AI 翻译
    if "MYMEMORY WARNING" in up or "QUOTA" in up:
        raise TranslationError(
            "MyMemory 免费额度已用完（按 IP 计）。请到 设置→③翻译→翻译引擎 改成「AI 翻译」")
    # ② 参数类拒绝（语言对不支持 / 文本过长）→ 抛具体原因，便于区分
    if up.startswith(("PLEASE SELECT", "QUERY LENGTH LIMIT")):
        raise TranslationError(
            f"MyMemory 拒绝了该请求：{out[:80]}（语言对不支持或文本过长）")
    return out


def free_translate(text: str, source_lang: str, target_lang: str,
                   mode: str = "自动"):
    """用免 Key 的免费接口翻译，作为主服务的兜底。

    Args:
        text: 原文。
        source_lang / target_lang: 语言**显示名**（如「中文」「英语」）。
        mode: 见 FREE_FALLBACK_MODES。

    Returns:
        (译文, 来源名)；全部失败返回 ("", "")。来源名用于在日志里说明「这句是免费接口翻的」。

    Raises:
        TranslationError: 免费接口明确报错（额度用尽 / 参数被拒）时**向上抛**，
            以便 UI 显示准确原因；网络异常仍按旧行为吞掉并继续尝试下一个引擎。
    """
    text = (text or "").strip()
    mode = (mode or "自动").strip()
    if not text or mode not in ("MyMemory（免费·国内）", "Google（免费·需代理）", "自动", "MyMemory", "Google"):
        return "", ""
    src = LANGUAGE_CODES.get(source_lang) or ""
    tgt = LANGUAGE_CODES.get(target_lang) or ""
    if not src or not tgt or src == tgt:
        return "", ""

    order = []
    if mode.startswith("MyMemory"):
        order = [("MyMemory", _free_mymemory)]
    elif mode.startswith("Google"):
        order = [("Google", _free_google)]

    for name, fn in order:
        try:
            out = fn(text, src, tgt)
            if out:
                return out, name
        except TranslationError:
            # 额度用尽 / 参数被拒等**明确原因**：不要吞掉，交给 UI 显示
            raise
        except Exception:
            # 网络/超时等：保持旧行为，继续尝试下一个免费引擎
            continue
    return "", ""


def _extract_error(resp) -> str:
    """从错误响应中尽量提取可读信息。"""
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or err)
            if isinstance(err, str):
                return err
            return str(data.get("message") or data)[:200]
    except Exception:
        pass
    try:
        return resp.text[:200]
    except Exception:
        return "（无法读取响应内容）"


def resolve_language(value: str) -> str:
    """把下拉中文名解析为送入模型的语言名。"""
    if not value:
        return "auto"
    return LANGUAGE_NAMES.get(value, value)
