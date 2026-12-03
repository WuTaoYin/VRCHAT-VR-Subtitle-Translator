# -*- coding: utf-8 -*-
"""讯飞输入法云 IAT 的逆向识别客户端。

这里保留项目原有的逆向协议实现，包括设备注册、签名、WebSocket 音频帧、
语言端点选择和结果解析，并加入凭据外置、超时、错误码处理和重试。每台机器
使用自己的本地凭据文件，仓库只提供模板。

依赖：requests、websocket-client、opuslib。
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import uuid

import requests

# ========== 讯飞凭据：环境变量优先，其次读取程序目录的本机文件 ==========
API_KEY = ""
API_SECRET = ""
APP_ID = ""
_CREDENTIALS_LOADED = False
APP_VER = "3.0.1750"

UPS_HOST = "ups.xfyun.cn"
UPS_URL = "https://ups.xfyun.cn/v2/users/unique_user"

IAT_HOST = "100ime-iat-api.xfyun.cn"
IAT_URL = "wss://100ime-iat-api.xfyun.cn/v2/iat"
IAT_NICHE_HOST = "iat-niche-api.xfyun.cn"   # 外语识别专用端点（俄/德/法/日/韩/泰/越…）

AUDIO_ENC = "opus-wb"
AUDIO_FORMAT = "audio/L16;rate=16000"
ENGINE = "sms16k"
PD = "game"
SAMPLE_RATE = 16000

# 识别网络参数（可在构造时覆盖）
DEFAULT_CONNECT_TIMEOUT = 15.0      # ws 建连超时
DEFAULT_RECV_TIMEOUT = 8.0          # 单次 recv 超时
DEFAULT_TOTAL_TIMEOUT = 25.0        # 一次识别的总时间上限（防挂死）
DEFAULT_MAX_ATTEMPTS = 3            # 单句识别最大尝试次数
DEFAULT_UPS_TIMEOUT = 10.0          # 注册接口超时

# ========== 错误码 → 中文提示（best-effort） ==========
ERROR_HINTS = {
    10105: "无权限：鉴权失败或 uid 失效",
    10106: "非法参数：app_id 或业务参数错误",
    10110: "会话超时",
    10114: "会话超时（未收到音频）",
    10119: "会话超时（静音时长超上限）",
    10120: "识别无结果（音频可能为空或全是噪声）",
    10160: "会话超时",
    10163: "鉴权失败：api_key 或签名错误",
    10165: "无效的 app_id",
    10200: "音频格式错误或解码失败",
    10222: "网络异常或服务不可用",
    10313: "服务端限流，请稍后重试",
    10500: "服务内部错误",
    10700: "音频数据为空",
}
# 触发「清 uid 并自动重新注册」的错误码
AUTH_ERROR_CODES = {10105, 10163, 10165}
# 触发退避重试的限流类错误码
RATE_LIMIT_CODES = {10313}


def describe_error(code, message=""):
    """把讯飞错误码转成中文可读提示。"""
    hint = ERROR_HINTS.get(code)
    if hint:
        return f"[{code}] {hint}" + (f"（原始信息：{message}）" if message else "")
    if code in (None, 0, "0"):
        return message or "未知错误"
    return f"[{code}] {message or '未知错误'}"


class AsrError(Exception):
    """讯飞云 ASR 异常。

    Attributes:
        code: 讯飞返回的错误码（可能为 None）。
        message: 原始信息。
        auth: 是否为鉴权类错误（调用方应清 uid 重注册）。
        retryable: 是否值得重试。
    """

    def __init__(self, message, code=None, auth=False, retryable=True):
        super().__init__(message)
        self.code = code
        self.message = message
        self.auth = auth
        self.retryable = retryable


def _credentials_path() -> str:
    override = os.environ.get("XUNFEI_CREDENTIALS_FILE", "").strip()
    if override:
        return override
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "xunfei_credentials.json")


def _load_credentials() -> None:
    """Load per-machine credentials without putting secrets in source code."""
    global API_KEY, API_SECRET, APP_ID, _CREDENTIALS_LOADED
    if _CREDENTIALS_LOADED:
        return
    API_KEY = os.environ.get("XUNFEI_API_KEY", "").strip()
    API_SECRET = os.environ.get("XUNFEI_API_SECRET", "").strip()
    APP_ID = os.environ.get("XUNFEI_APP_ID", "").strip()
    if not (API_KEY and API_SECRET and APP_ID):
        try:
            with open(_credentials_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                API_KEY = API_KEY or str(data.get("api_key", "")).strip()
                API_SECRET = API_SECRET or str(data.get("api_secret", "")).strip()
                APP_ID = APP_ID or str(data.get("app_id", "")).strip()
        except (OSError, ValueError, TypeError):
            pass
    _CREDENTIALS_LOADED = True


def _require_credentials() -> None:
    """Fail clearly when the optional Xunfei backend is not configured."""
    _load_credentials()
    if not (API_KEY and API_SECRET and APP_ID):
        raise AsrError(
            "讯飞识别未配置。请在程序目录创建 xunfei_credentials.json，"
            "或设置 XUNFEI_API_KEY、XUNFEI_API_SECRET 和 XUNFEI_APP_ID。",
            code=None,
            auth=True,
            retryable=False,
        )


def _hmac_sha256_base64(key: str, msg: str) -> str:
    return base64.b64encode(
        hmac.new(key.encode(), msg.encode(), hashlib.sha256).digest()
    ).decode()


def _make_signature(host: str, date: str, request_line: str) -> str:
    """讯飞签名：base64(hmac-sha256(api_secret, "host: {host}\\ndate: {date}\\n{request_line}"))"""
    content = f"host: {host}\ndate: {date}\n{request_line}"
    return _hmac_sha256_base64(API_SECRET, content)


def _make_authorization(host: str, date: str, request_line: str) -> str:
    signature = _make_signature(host, date, request_line)
    return (
        f'hmac api_key="{API_KEY}", algorithm="hmac-sha256", '
        f'headers="host date request-line", signature="{signature}"'
    )


def _gen_unique_id() -> str:
    """生成 18 位数字 unique_id（13 位毫秒时间戳 + 5 位随机）。"""
    return str(int(time.time() * 1000)) + str(uuid.uuid4().int % 100000).zfill(5)


def _gmt_now() -> str:
    return time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())


class XunfeiCloudASR:
    """讯飞云 IAT 客户端（独立分发版）。

    Args:
        uid_path: uid 持久化文件路径；None 时默认放在程序同目录。
        connect_timeout / recv_timeout / total_timeout: ws 网络超时（秒）。
        max_attempts: 单句识别最大尝试次数。
    """

    def __init__(self, uid_path=None,
                 connect_timeout=DEFAULT_CONNECT_TIMEOUT,
                 recv_timeout=DEFAULT_RECV_TIMEOUT,
                 total_timeout=DEFAULT_TOTAL_TIMEOUT,
                 ups_timeout=DEFAULT_UPS_TIMEOUT,
                 max_attempts=DEFAULT_MAX_ATTEMPTS):
        self.session = requests.Session()
        self.uid = None
        self._uid_path = uid_path
        self.connect_timeout = float(connect_timeout)
        self.recv_timeout = float(recv_timeout)
        self.total_timeout = float(total_timeout)
        self.ups_timeout = float(ups_timeout)
        self.max_attempts = int(max_attempts)
        self._encoder = None          # B5：opuslib Encoder 实例级复用
        self._opus_cache_ready = False

    # ---------- 路径 ----------
    def _base_dir(self):
        if getattr(sys, "frozen", False):
            return os.path.dirname(os.path.abspath(sys.executable))
        return os.path.dirname(os.path.abspath(__file__))

    def _uid_file_path(self):
        if self._uid_path:
            return self._uid_path
        return os.path.join(self._base_dir(), "xunfei_uid.txt")

    # ---------- UID 本地持久化 ----------
    def _load_uid(self):
        """读取本地持久化的 uid（有就直接复用，不再注册）。"""
        try:
            p = self._uid_file_path()
            if os.path.exists(p):
                with open(p, "r", encoding="utf-8") as f:
                    u = f.read().strip()
                if u and len(u) >= 10:
                    return u
        except Exception:
            pass
        return None

    def _save_uid(self, uid):
        try:
            with open(self._uid_file_path(), "w", encoding="utf-8") as f:
                f.write(uid)
        except Exception:
            pass

    def _clear_uid(self):
        """清掉本地 uid（识别失效时调用，下次自动重新注册）。"""
        try:
            p = self._uid_file_path()
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass
        self.uid = None

    # ---------- 设备注册（A4：健壮化） ----------
    def register_device(self):
        """获取 uid：优先复用本地持久化的 uid，没有才注册新的并保存。

        Returns:
            uid 字符串；失败返回 None（不抛异常，由调用方决定）。
        """
        _require_credentials()

        # 1. 优先复用本地 uid（每台设备终生只注册一次）
        local_uid = self._load_uid()
        if local_uid:
            self.uid = local_uid
            return local_uid

        # 2. 本地没有才去注册
        date = _gmt_now()
        request_line = "POST /v2/users/unique_user HTTP/1.1"
        auth = _make_authorization(UPS_HOST, date, request_line)

        uid = _gen_unique_id()
        body = json.dumps({"app_id": APP_ID, "outmode": "auth", "unique_id": uid})
        digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()

        headers = {
            "Accept": "application/json;version=1.0",
            "Authorization": auth,
            "Content-Type": "application/json",
            "Date": date,
            "Digest": f"SHA-256={digest}",
            "Host": UPS_HOST,
        }
        try:
            r = self.session.post(UPS_URL, data=body, headers=headers, timeout=self.ups_timeout)
            r.raise_for_status()
            data = r.json()
        except requests.RequestException as e:
            raise AsrError(f"设备注册网络异常：{e}", code=None, auth=False, retryable=True)
        except ValueError as e:
            # r.json() 失败（非 JSON 响应）
            raise AsrError(f"设备注册返回非 JSON：{e}", code=None, auth=False, retryable=True)

        if isinstance(data, dict) and data.get("code") == 0:
            self.uid = uid
            self._save_uid(uid)
            return uid
        msg = data.get("message") if isinstance(data, dict) else str(data)
        raise AsrError(f"设备注册失败：{describe_error(data.get('code') if isinstance(data, dict) else None, msg)}",
                       code=data.get("code") if isinstance(data, dict) else None,
                       auth=False, retryable=True)

    # ---------- 识别（B1：重试 + deadline + 断线重连） ----------
    def recognize(self, pcm_16k: bytes, engine: str = None, language: str = None) -> str:
        """识别整段语音，带自动重试。

        Args:
            pcm_16k: 16k/16bit/单声道 PCM 字节。
            engine: 识别引擎（sms16k 普通话、cantonese-ed16k 粤语、sms-en16k 英语…）。
            language: 外语语言代码（ja_jp 日语…），传了则走 niche 端点。
        Returns:
            识别文本（可能为空字符串）。
        Raises:
            AsrError: 全部尝试失败时抛出。
        """
        last_err = None
        attempts = max(1, self.max_attempts)
        for attempt in range(1, attempts + 1):
            try:
                return self._recognize_once(pcm_16k, engine=engine, language=language)
            except AsrError as e:
                last_err = e
                # 鉴权类错误：清 uid 并重注册后重试
                if e.auth:
                    self._clear_uid()
                    try:
                        self.register_device()
                    except Exception:
                        pass
                if attempt < attempts and e.retryable:
                    time.sleep(min(0.5 * attempt, 1.5))
                    continue
                if e.retryable and attempt >= attempts:
                    break
                raise
            except Exception as e:  # 兜底：未预期异常也重试
                last_err = AsrError(str(e), code=None, auth=False, retryable=True)
                if attempt < attempts:
                    time.sleep(min(0.5 * attempt, 1.5))
                    continue
                break
        if isinstance(last_err, AsrError):
            raise last_err
        raise AsrError(str(last_err) if last_err else "识别失败")

    def _recognize_once(self, pcm_16k: bytes, engine: str = None, language: str = None) -> str:
        """单次识别（不含重试）。"""
        import websocket  # websocket-client

        _require_credentials()

        if not self.uid:
            self.register_device()
        if not self.uid:
            raise AsrError("未获取到 uid，无法识别", code=None, auth=True, retryable=True)

        opus_chunks = self._encode_opus(pcm_16k)
        if not opus_chunks:
            return ""

        _host = IAT_NICHE_HOST if language else IAT_HOST
        date = _gmt_now()
        request_line = "GET /v2/iat HTTP/1.1"
        signature = _make_signature(_host, date, request_line)
        auth_plain = (
            f'hmac username="{API_KEY}", algorithm="hmac-sha256", '
            f'headers="host date request-line", signature="{signature}"'
        )
        auth_b64 = base64.b64encode(auth_plain.encode()).decode()
        from urllib.parse import quote
        url = (f"wss://{_host}/v2/iat?date={quote(date)}&host={quote(_host)}"
               f"&authorization={quote(auth_b64)}")

        try:
            ws = websocket.create_connection(url, timeout=self.connect_timeout)
        except Exception as e:
            raise AsrError(f"识别 WebSocket 连接失败：{e}", code=None, auth=False, retryable=True)

        deadline = time.time() + self.total_timeout
        result_text = ""
        device_id = base64.b64encode(uuid.uuid4().bytes).decode()[:22]

        _biz = {
            "aue": AUDIO_ENC, "ent": engine or ENGINE, "eos": 4000, "pd": PD,
            "vad_enable": True, "vad_speech_tail": 4000, "vad_timeout": 4000,
        }
        if language:
            _biz["language"] = language

        try:
            first = {
                "business": _biz,
                "common": {
                    "app.ver": APP_VER, "app_id": APP_ID,
                    "device.imei": device_id, "device.imsi": device_id,
                    "device_id": device_id, "uid": self.uid,
                },
                "data": {
                    "audio": base64.b64encode(opus_chunks[0]).decode(),
                    "encoding": AUDIO_ENC, "format": AUDIO_FORMAT, "status": 1,
                },
            }
            ws.send(json.dumps(first))

            for chunk in opus_chunks[1:]:
                frame = {"data": {"audio": base64.b64encode(chunk).decode(),
                                  "encoding": AUDIO_ENC, "format": AUDIO_FORMAT,
                                  "status": 1}}
                ws.send(json.dumps(frame))

            ws.send(json.dumps({"data": {"audio": "", "encoding": AUDIO_ENC,
                                         "format": AUDIO_FORMAT, "status": 2}}))

            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise AsrError("识别超时（服务端未在限定时间内返回）",
                                   code=None, auth=False, retryable=True)
                # 每次 recv 最多等 min(剩余, 单次超时)，保证整体不挂死
                try:
                    ws.settimeout(min(remaining, self.recv_timeout))
                except Exception:
                    pass
                try:
                    msg = ws.recv()
                except Exception as e:
                    # 单次 recv 失败：可能是超时，也可能是断线；交由外层重试
                    if time.time() >= deadline:
                        raise AsrError("识别超时", code=None, auth=False, retryable=True)
                    raise AsrError(f"识别接收失败（连接中断）：{e}",
                                   code=None, auth=False, retryable=True)

                try:
                    data = json.loads(msg)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue

                d = data.get("data") or {}
                code = data.get("code")
                # 服务端返回错误码
                if code not in (0, None, "0"):
                    is_auth = code in AUTH_ERROR_CODES
                    hint = describe_error(code, data.get("message") or data.get("desc") or "")
                    if code in RATE_LIMIT_CODES:
                        raise AsrError(f"识别被限流：{hint}", code=code, auth=False, retryable=True)
                    raise AsrError(f"识别返回错误：{hint}", code=code,
                                   auth=is_auth, retryable=True)

                result = d.get("result") or {}
                ws_list = result.get("ws") or []
                text = "".join(cw.get("w", "") for item in ws_list for cw in item.get("cw", []))
                if text:
                    result_text = _merge_asr_text(result_text, text)

                if d.get("status") in (2, "2"):
                    break
        finally:
            try:
                ws.close()
            except Exception:
                pass

        return result_text

    # ---------- opus 编码（B5：Encoder 复用） ----------
    def _ensure_opus_path(self):
        """把 opus.dll 所在目录加入 PATH（PyInstaller 打包后 find_library 可能找不到）。"""
        if self._opus_cache_ready:
            return
        try:
            _opus_dirs = []
            if hasattr(sys, "_MEIPASS"):          # PyInstaller onefile 解压目录 / onedir 的 _internal
                _opus_dirs.append(sys._MEIPASS)
            if getattr(sys, "frozen", False):
                _exe_dir = os.path.dirname(sys.executable)
                _opus_dirs.append(_exe_dir)
                _opus_dirs.append(os.path.join(_exe_dir, "_internal"))
            _opus_dirs.append(os.path.dirname(os.path.abspath(__file__)))
            for _d in _opus_dirs:
                if _d and os.path.exists(os.path.join(_d, "opus.dll")):
                    os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")
                    break
        except Exception:
            pass
        self._opus_cache_ready = True

    def _get_encoder(self):
        """获取（惰性创建并复用的）opus 编码器。"""
        if self._encoder is not None:
            return self._encoder
        self._ensure_opus_path()
        try:
            import opuslib
        except ImportError:
            raise AsrError("需要安装 opuslib：pip install opuslib",
                           code=None, auth=False, retryable=False)
        self._encoder = opuslib.Encoder(SAMPLE_RATE, 1, "audio")
        return self._encoder

    def _encode_opus(self, pcm: bytes) -> list:
        """PCM → opus 帧列表，每帧带 2 字节大端长度前缀（讯飞格式）。"""
        import struct
        enc = self._get_encoder()
        frame_samples = 320      # 20ms @ 16kHz = 320 样本
        frame_bytes = 640        # 320 样本 * 2 字节
        chunks = []
        if not pcm:
            return chunks
        for i in range(0, len(pcm), frame_bytes):
            p = pcm[i:i + frame_bytes]
            if len(p) < frame_bytes:
                p += b"\x00" * (frame_bytes - len(p))
            opus = enc.encode(p, frame_samples)
            chunks.append(struct.pack(">H", len(opus)) + opus)
        return chunks


def _merge_asr_text(acc: str, new: str) -> str:
    """A5：合并识别片段，防止累积型回复导致的文本重复。

    规则：
    - new 为空 → 保持
    - new 与 acc 相同 / new 是 acc 前缀的后半重复 → 取更长的那个
    - new 以 acc 开头（累积型）→ 用 new 覆盖
    - acc 以 new 结尾（重复尾段）→ 丢弃 new
    - 其它 → 视为增量，直接拼接
    """
    if not new:
        return acc
    if not acc:
        return new
    if new == acc:
        return acc
    if new.startswith(acc):
        return new
    if acc.endswith(new):
        return acc
    if acc.startswith(new):
        return acc
    return acc + new


if __name__ == "__main__":
    asr = XunfeiCloudASR()
    uid = asr.register_device()
    print(f"uid = {uid}")
