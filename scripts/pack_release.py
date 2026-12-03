# -*- coding: utf-8 -*-
"""发版打包：把 dist 的 exe + 使用教程.html 组装成发布目录与 zip。

用法（在项目根目录运行 PyInstaller 后执行）：
    python scripts/pack_release.py

做的事：
  1. 从 .spec 的 name 读版本号，并与源码 APP_VERSION 强校验（不一致直接中止）；
  2. 组装 ``发布包/<name>/`` 与 ``发布包/<name>.zip``（zip 内带顶层目录）；
  3. 检查 EXE 和教程中的部分可见凭据格式；
  4. 只保留最近 3 个版本的 exe（更旧的删掉，避免发布包无限膨胀）。

为什么要有这个脚本：之前那个 build_release.py 放在 C:\\VRCT_download 下，
目录一清理就没了，打包流程随之丢失。放在项目里跟着代码走才可靠。
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SPEC = os.path.join(HERE, "xunfei_translator.spec")
SRC = os.path.join(ROOT, "src", "xunfei_translator.py")
TUTORIAL = os.path.join(ROOT, "docs", "使用教程.html")
OUT_ROOT = os.path.join(ROOT, "发布包")
KEEP_VERSIONS = 3

# 发布包里绝不允许出现的东西（按子串匹配，大小写不敏感）
FORBIDDEN = (
    "sk-",              # OpenAI/DeepSeek 风格 key 前缀
    "apikey=",
    "api_key=",
    "uid=",
)


def _fail(msg: str) -> None:
    print("  ❌ %s" % msg)
    sys.exit(1)


def _spec_name() -> str:
    """取**发布目录/产物目录**的名字（= COLLECT 的 name，中文）。

    v1.95 起 EXE 的 name 是纯 ASCII（VRSubtitleTranslator_vX.Y），
    COLLECT 的 name 才是中文发布名，所以这里取最后一个 name=。
    """
    with open(SPEC, encoding="utf-8") as f:
        names = re.findall(r"name\s*=\s*['\"]([^'\"]+)['\"]", f.read())
    return names[-1] if names else ""


def _src_version() -> str:
    with open(SRC, encoding="utf-8") as f:
        m = re.search(r"^APP_VERSION\s*=\s*['\"]([^'\"]+)['\"]", f.read(), re.M)
    return m.group(1) if m else ""


def main() -> int:
    name = _spec_name()
    if not name:
        _fail("spec 里读不到 name")
    ver_src = _src_version()
    if not ver_src:
        _fail("源码里读不到 APP_VERSION")
    m = re.search(r"(v\d+(?:\.\d+)*)", name)
    ver_spec = m.group(1) if m else ""
    if ver_src != ver_spec:
        _fail("版本号不一致：源码 APP_VERSION=%s，spec name=%s" % (ver_src, ver_spec or "?"))
    print("  ✅ APP_VERSION 校验通过：%s" % ver_src)

    # v1.95：onedir 形态 —— exe 在 dist/<name>/ 下，必须整目录分发。
    # 注意 exe 文件名是纯 ASCII（VRSubtitleTranslator_*.exe），与目录名（中文）不同，
    # 因为 OpenVR 按进程名创建日志文件时走 ANSI 接口，中文名会失败报 NoLogPath。
    dist_dir = os.path.join(ROOT, "dist", name)
    if not os.path.isdir(dist_dir):
        _fail("找不到目录 %s（先跑 PyInstaller）" % dist_dir)
    _exes = [f for f in os.listdir(dist_dir) if f.lower().endswith(".exe")]
    if len(_exes) != 1:
        _fail("dist 目录里应当只有一个 exe，实际：%r" % (_exes,))
    exe = os.path.join(dist_dir, _exes[0])
    if not os.path.isdir(os.path.join(dist_dir, "_internal")):
        _fail("找不到 _internal，无法生成完整的 onedir 发布包")
    if not os.path.isfile(TUTORIAL):
        _fail("找不到 使用教程.html")

    # 教程里的版本号必须与本次版本一致
    tut = open(TUTORIAL, encoding="utf-8").read()
    if ver_src not in tut:
        _fail("使用教程.html 里没出现 %s，请先更新教程里的版本号" % ver_src)

    # 在打包前检查 EXE 中的可见字符串和教程文本。
    hits = []
    with open(exe, "rb") as f:
        exe_bytes = f.read()
    for pat in ("sk-", "apikey=", "api_key=", "uid="):
        if pat.encode("ascii", "ignore") in exe_bytes:
            # sk- 在二进制里可能偶然出现，单独复核：要求后面跟 20+ 位字母数字
            if pat == "sk-" and not re.search(rb"sk-[A-Za-z0-9]{20,}", exe_bytes):
                continue
            hits.append("exe 里疑似含 %r" % pat)
    low = tut.lower()
    for pat in FORBIDDEN:
        if pat in low:
            hits.append("使用教程.html 里疑似含 %r" % pat)
    if hits:
        _fail("发现可能的敏感信息：" + "；".join(hits))
    print("  ✅ EXE 可见字符串与教程通过凭据格式检查")

    out_dir = os.path.join(OUT_ROOT, name)
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    shutil.copy2(exe, out_dir)
    shutil.copytree(os.path.join(dist_dir, "_internal"), os.path.join(out_dir, "_internal"))
    shutil.copy2(TUTORIAL, os.path.join(out_dir, "使用教程.html"))

    # 组装 zip（带顶层目录；onedir 有子目录，必须递归）
    zpath = os.path.join(OUT_ROOT, name + ".zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for root_dir, _dirs, files in os.walk(out_dir):
            for fn in sorted(files):
                fp = os.path.join(root_dir, fn)
                rel = os.path.relpath(fp, out_dir).replace(os.sep, "/")
                z.write(fp, arcname="%s/%s" % (name, rel))

    # 只保留最近 KEEP_VERSIONS 个版本目录（按版本号排序）
    vers = []
    for d in os.listdir(OUT_ROOT):
        p = os.path.join(OUT_ROOT, d)
        mm = re.match(r"VR字幕翻译器_(v\d+(?:\.\d+)*)内测版$", d)
        if os.path.isdir(p) and mm:
            vers.append((mm.group(1), p))
    vers.sort(key=lambda x: [int(t) for t in x[0].lstrip("v").split(".")])
    for old_ver, old_path in vers[:-KEEP_VERSIONS]:
        shutil.rmtree(old_path, ignore_errors=True)
        print("  - 清理旧版本目录 %s" % old_ver)

    size = os.path.getsize(zpath)
    md5 = hashlib.md5(open(exe, "rb").read()).hexdigest()
    print("  + %s  %d 字节" % (_exes[0], os.path.getsize(os.path.join(out_dir, _exes[0]))))
    print("  + 使用教程.html  %d 字节（版本占位符已确认：%s）"
          % (os.path.getsize(os.path.join(out_dir, "使用教程.html")), ver_src))
    print("  zip: %s" % zpath)
    print("  大小: %.1f MB" % (size / 1024.0 / 1024.0))
    print("  包内:")
    with zipfile.ZipFile(zpath) as z:
        for n in z.namelist():
            print("    " + n)
    print("  exe md5: %s" % md5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
