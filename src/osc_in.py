# -*- coding: utf-8 -*-
"""OSC 静音监听（v1.36）。

VRChat 开启 OSC 后，会把「自己是否静音」通过 OSC 广播到本机 **9001** 端口：
    /avatar/parameters/MuteSelf   ,T / ,F   （部分版本用 int 1/0）

本程序原来只发不收（ChatBox 走 9000 端口发给 VRChat）。这里补一个**只读**的
UDP 监听，专收 MuteSelf：闭麦 → 暂停麦克风链路的识别与翻译；开麦 → 恢复。

设计要点：
  · 只绑 127.0.0.1，不对外暴露；
  · 只认 MuteSelf 一个地址，其它消息直接丢弃（不解析、不记录，避免刷屏）；
  · 端口被占用/收不到包都不抛异常，只写一条日志，绝不影响主流程。
"""
import socket
import struct
import threading
import time

# VRChat 默认把 avatar 参数发到这个端口（VRChat 自己监听 9000）
DEFAULT_LISTEN_PORT = 9001
MUTE_ADDRESS = "/avatar/parameters/MuteSelf"


def _read_osc_string(data: bytes, pos: int):
    """读一个 OSC 字符串（以 \\0 结尾、4 字节对齐），返回 (字符串, 新位置)。"""
    end = data.find(b"\x00", pos)
    if end < 0:
        return "", len(data)
    s = data[pos:end].decode("utf-8", "ignore")
    pos = end + 1
    while pos % 4 != 0:          # 对齐到 4 字节
        pos += 1
    return s, pos


def parse_mute(data: bytes):
    """解析一条 OSC 报文，是 MuteSelf 就返回 (True/False)，否则返回 None。"""
    try:
        if not data:
            return None
        addr, pos = _read_osc_string(data, 0)
        if addr != MUTE_ADDRESS:
            return None
        tags, pos = _read_osc_string(data, pos)
        if not tags.startswith(","):
            return None
        tag = tags[1:2]
        if tag == "T":
            return True
        if tag == "F":
            return False
        if tag == "i":
            if pos + 4 > len(data):
                return None
            return struct.unpack(">i", data[pos:pos + 4])[0] != 0
        if tag == "f":
            if pos + 4 > len(data):
                return None
            return struct.unpack(">f", data[pos:pos + 4])[0] != 0.0
    except Exception:
        return None
    return None


class OSCMuteListener(threading.Thread):
    """后台线程：收 VRChat 的 MuteSelf，状态一变就回调 on_change(bool)。"""

    def __init__(self, port: int = DEFAULT_LISTEN_PORT, on_change=None, logger=None):
        super().__init__(daemon=True, name="osc-mute")
        self.port = int(port or DEFAULT_LISTEN_PORT)
        self._on_change = on_change
        self._log_fn = logger
        self._sock = None
        self._stop = threading.Event()
        self.muted = False
        self.received = 0          # 收到过多少条 MuteSelf（用于判断"根本没连上"）

    def _log(self, msg):
        if self._log_fn:
            try:
                self._log_fn(msg)
            except Exception:
                pass

    def run(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", self.port))
            s.settimeout(0.5)
            self._sock = s
        except Exception as e:  # noqa: BLE001
            self._log(f"⚠ 静音监听启动失败（端口 {self.port} 被占用？）：{e}\n"
                      f"   「闭麦暂停翻译」将不可用，其它功能不受影响。\n")
            return

        self._log(f"🎤 已在端口 {self.port} 监听 VRChat 静音状态（闭麦自动暂停翻译）\n")
        while not self._stop.is_set():
            try:
                data, _addr = self._sock.recvfrom(2048)
            except socket.timeout:
                continue
            except Exception:
                time.sleep(0.1)
                continue
            muted = parse_mute(data)
            if muted is None:
                continue
            self.received += 1
            if muted != self.muted:
                self.muted = muted
                try:
                    if self._on_change:
                        self._on_change(muted)
                except Exception:
                    pass

    def stop(self):
        self._stop.set()
        try:
            if self._sock is not None:
                self._sock.close()
        except Exception:
            pass
        self._sock = None
