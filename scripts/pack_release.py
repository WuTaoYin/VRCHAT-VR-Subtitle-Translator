# -*- coding: utf-8 -*-
r"""在项目根目录运行 PyInstaller 后，生成 Windows 发布 ZIP 和 SHA256 文件。

    python scripts/pack_release.py
    python scripts/pack_release.py --opus-license C:\path\to\opus\COPYING
"""
from __future__ import annotations

import argparse
import hashlib
import re
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SPEC = HERE / "xunfei_translator.spec"
SRC = ROOT / "src" / "xunfei_translator.py"
TUTORIAL = ROOT / "docs" / "使用教程.html"
OUT_ROOT = ROOT / "发布包"


def _spec_name() -> str:
    """COLLECT 的 name 是 spec 最后一项 name。"""
    names = re.findall(r"^\s*name\s*=\s*['\"]([^'\"]+)['\"]", SPEC.read_text(encoding="utf-8"), re.M)
    return names[-1] if names else ""


def _src_version() -> str:
    match = re.search(r"^APP_VERSION\s*=\s*['\"]([^'\"]+)['\"]", SRC.read_text(encoding="utf-8"), re.M)
    return match.group(1) if match else ""


def _check_inputs(exe: Path, tutorial: str) -> None:
    exe_bytes = exe.read_bytes()
    marker = rb"sk-[A-Za-z0-9_-]{20,}|apikey=|api_key=|uid="
    if re.search(marker, exe_bytes, re.I) or re.search(marker, tutorial.encode("utf-8"), re.I):
        raise ValueError("EXE 或 HTML 教程里存在疑似凭据的可见字符串")

    pe_offset = int.from_bytes(exe_bytes[0x3C:0x40], "little")
    if exe_bytes[:2] != b"MZ" or exe_bytes[pe_offset:pe_offset + 6] != b"PE\x00\x00\x64\x86":
        raise ValueError("需要 Windows x64 编译产物")


def _runtime_assets(internal: Path) -> list[tuple[Path, PurePosixPath]]:
    if not internal.is_dir() or internal.is_symlink():
        raise ValueError("找不到有效的 _internal，无法生成完整的 onedir 发布包")

    root = internal.resolve()
    runtime = []
    for path in sorted(internal.rglob("*")):
        relative = PurePosixPath(path.relative_to(internal).as_posix())
        name = path.name.casefold()
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"_internal 里存在链接或外部路径 {relative}")
        if (name in {"config.json", "xunfei_credentials.json", "xunfei_uid.txt", "vr_diag_log.txt",
                     "_early.txt", ".env"}
                or re.fullmatch(r"(?:config|xunfei_credentials)\.json\..+", name)
                or re.search(r"\.log(?:\..*)?$", name)
                or name.startswith("诊断报告_")):
            raise ValueError(f"_internal 里存在本地配置或日志 {relative}")
        if path.is_file():
            runtime.append((path, PurePosixPath("_internal") / relative))
    if not runtime:
        raise ValueError("_internal 里没有运行库文件")
    return runtime


def _bundle(opus_license: Path | None) -> Path:
    version = _src_version()
    name = _spec_name()
    match = re.search(r"v\d+(?:\.\d+)*", name)
    if not version or match is None or match.group() != version:
        raise ValueError(f"版本号未找到或不一致，APP_VERSION={version!r}，spec name={name!r}")

    dist = ROOT / "dist" / name
    executables = [item for item in dist.glob("*.exe") if item.is_file()]
    if len(executables) != 1 or not executables[0].name.isascii() or executables[0].is_symlink():
        raise ValueError(f"{dist} 必须包含一个使用 ASCII 文件名的 EXE，请先运行 PyInstaller")
    exe = executables[0]
    tutorial = TUTORIAL.read_text(encoding="utf-8")
    if not re.search(rf"\b{re.escape(version)}(?!\d|\.\d)", tutorial):
        raise ValueError(f"使用教程.html 里没出现 {version}，请先更新教程")
    _check_inputs(exe, tutorial)

    runtime = _runtime_assets(dist / "_internal")
    assets = [(exe, PurePosixPath(exe.name)), (TUTORIAL, PurePosixPath(TUTORIAL.name)),
              (ROOT / "LICENSE", PurePosixPath("LICENSE")), *runtime]
    if any(path.name.casefold() == "opus.dll" for path, _ in runtime):
        if opus_license is None:
            raise ValueError("运行库包含 opus.dll，请用 --opus-license 指向与该 DLL 对应的上游 COPYING")
        notice = opus_license.read_text(encoding="utf-8")
        if "Xiph.Org" not in notice or "Redistribution and use in source and binary forms" not in notice:
            raise ValueError("--opus-license 指定的文件缺少 Opus 上游版权和许可文本")
        assets.append((opus_license, PurePosixPath("OPUS-LICENSE.txt")))

    release_name = f"VRSubtitleTranslator-{version}-Windows-x64"
    archive_name = f"{release_name}.zip"
    checksum_name = f"{archive_name}.sha256"
    files = {f"{release_name}/{relative}": source for source, relative in assets}

    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".release-", dir=OUT_ROOT) as staging:
        archive_path = Path(staging) / archive_name
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for member, source in files.items():
                archive.write(source, arcname=member)
        with zipfile.ZipFile(archive_path) as archive:
            if len(archive.namelist()) != len(files) or set(archive.namelist()) != files.keys():
                raise ValueError("ZIP 文件清单与预期不一致")
            bad_member = archive.testzip()
            if bad_member is not None:
                raise ValueError(f"ZIP CRC 校验失败 {bad_member}")

        hasher = hashlib.sha256()
        with archive_path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                hasher.update(chunk)
        checksum = Path(staging) / checksum_name
        checksum.write_text(f"{hasher.hexdigest()}  {archive_name}\n", encoding="ascii", newline="\n")
        destination = archive_path.replace(OUT_ROOT / archive_name)
        checksum.replace(OUT_ROOT / checksum_name)
    return destination


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打包并校验 Windows x64 发布 ZIP")
    parser.add_argument("--opus-license", type=Path, help="与打包的 opus.dll 对应的上游 COPYING 文件")
    args = parser.parse_args(argv)
    try:
        archive = _bundle(args.opus_license)
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        parser.exit(1, f"打包失败，{error}\n")
    print(f"ZIP 完整性及 CRC 校验通过，{archive}")
    print(f"SHA256 校验文件，{archive}.sha256")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
