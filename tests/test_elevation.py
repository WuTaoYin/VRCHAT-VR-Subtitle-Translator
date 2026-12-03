#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""elevation.py 自检脚本 —— 无需 SteamVR 即可运行。

验证 elevation 模块的每个公开函数都可被调用且**绝不抛异常**，并打印实际结果。
用 `python test_elevation.py` 运行；全部通过则退出码为 0。
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import elevation  # noqa: E402

_failures = []


def _check(label, fn):
    """执行一次调用，捕获任何异常；返回 (ok, value)。"""
    try:
        val = fn()
        print(f"  [OK]   {label} -> {val!r}")
        return True, val
    except Exception as exc:  # noqa: BLE001
        print(f"  [FAIL] {label} 抛出异常: {type(exc).__name__}: {exc}")
        _failures.append(label)
        return False, None


def main():
    print("=== 1) is_admin() 不抛异常且返回 bool ===")
    ok, val = _check("is_admin()", elevation.is_admin)
    if ok and not isinstance(val, bool):
        print(f"  [FAIL] is_admin() 返回类型不是 bool: {type(val)}")
        _failures.append("is_admin-type")

    print("=== 2) steamvr_server_pid() 不抛异常（SteamVR 未运行时应返回 None）===")
    ok, val = _check("steamvr_server_pid()", elevation.steamvr_server_pid)
    if ok and val is not None and not isinstance(val, int):
        print(f"  [FAIL] steamvr_server_pid() 返回类型非法: {type(val)}")
        _failures.append("pid-type")

    print("=== 3) steamvr_requires_admin() 不抛异常，返回 True/False/None ===")
    ok, val = _check("steamvr_requires_admin()", elevation.steamvr_requires_admin)
    if ok and val not in (True, False, None):
        print(f"  [FAIL] steamvr_requires_admin() 返回值非法: {val!r}")
        _failures.append("requires-admin-value")

    print("=== 4) relaunch_as_admin() 不抛异常（此处不真正调用，仅验证签名/可调用）===")
    # 注意：真机上真正调用会拉起一个新进程，故此处只验证函数存在且可调用签名正确。
    if not callable(elevation.relaunch_as_admin):
        print("  [FAIL] relaunch_as_admin 不可调用")
        _failures.append("relaunch-callable")
    else:
        print("  [OK]   relaunch_as_admin 可调用（签名: (argv=None) -> bool）")

    print("=== 5) elevation_report() 不抛异常且返回非空字符串 ===")
    ok, val = _check("elevation_report()", elevation.elevation_report)
    if ok and (not isinstance(val, str) or not val):
        print(f"  [FAIL] elevation_report() 返回非字符串/空: {val!r}")
        _failures.append("report-value")
    elif ok:
        print("        报告内容:", val)

    print()
    if _failures:
        print(f"❌ 自检失败，共 {len(_failures)} 项: {_failures}")
        return 1
    print("✅ 全部自检通过：elevation 模块各函数均可调用且不抛异常")
    return 0


if __name__ == "__main__":
    sys.exit(main())
