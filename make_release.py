"""Build the one public source-bootstrap ZIP from an explicit file inventory."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import zipfile

import product_info
import release_policy as policy

BASE = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(BASE, "dist")
NAME = product_info.PRODUCT_ID
RELEASE_VERSION = product_info.VERSION

# 打包时写一份「干净的默认配置」，不要把本机的导出路径带给别人
CLEAN_CONF = {
    "conf/settings.json": json.dumps({"model": "large-v3"}, ensure_ascii=False, indent=2) + "\n",
    "conf/llm.json": json.dumps({
        "models": {
            "fast": "Qwen3-4B-Instruct-2507-Q4_K_M.gguf",
            "smart": "Qwen3-8B-Q4_K_M.gguf",
            "large": "Qwen3-14B-Q4_K_M.gguf",
        },
        "active_tier": "smart",
        "tasks": {name: "smart" for name in (
            "proofread", "subtitle", "segment", "paragraph", "complete",
            "analyst", "writer", "editor", "director",
        )},
        "escalate": False,
        "disable_thinking": True,
    }, ensure_ascii=False, indent=2) + "\n",
    "conf/bgm.json": '{\n  "folder": "",\n  "enabled": "1",\n'
                     '  "level_db": "-22",\n  "duck_db": "0",\n  "loudness_norm": "1",\n'
                     '  "attack_ms": "30",\n  "release_ms": "600",\n'
                     '  "seg_len": "150",\n  "xfade": "2.0",\n'
                     '  "fade_in": "1.5",\n  "fade_out": "4.0",\n'
                     '  "seed": ""\n}\n',
}


def _json_file(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError, TypeError):
        return None


def publication_metadata_issues(base=BASE):
    """Return release-blocking legal/provenance metadata problems."""
    root = os.path.abspath(base)
    issues = []
    licence = os.path.join(root, "LICENSE")
    try:
        with open(licence, encoding="utf-8") as handle:
            licence_text = handle.read().strip()
    except OSError:
        licence_text = ""
    if len(licence_text) < 40:
        issues.append("LICENSE 缺失或尚未填写正式开源许可证")

    lock = os.path.join(root, "requirements.lock")
    try:
        with open(lock, encoding="utf-8") as handle:
            lock_text = handle.read()
    except OSError:
        lock_text = ""
    if "==" not in lock_text:
        issues.append("requirements.lock 缺失或没有锁定依赖版本")

    sbom = _json_file(os.path.join(root, "SBOM.cdx.json"))
    if not (isinstance(sbom, dict)
            and sbom.get("bomFormat") == "CycloneDX"
            and isinstance(sbom.get("components"), list)
            and sbom["components"]):
        issues.append("SBOM.cdx.json 缺失或不是有效的 CycloneDX 清单")

    manifest = _json_file(os.path.join(root, "LICENSES", "manifest.json"))
    if not (isinstance(manifest, dict) and manifest.get("components")):
        issues.append("LICENSES/manifest.json 缺失或没有组件清单")
    return issues


_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
)
_WINDOWS_ABSOLUTE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]:\\+[^\s\"'；，。]+)")
_POSIX_PRIVATE = re.compile(r"(?<![A-Za-z0-9])(/(?:home|Users)/[^\s\"'；，。]+)")


def _public_example_path(value):
    """Recognize conventional placeholders without hiding real user paths."""
    normalized = str(value or "").replace("/", "\\").casefold()
    if any(mark in normalized for mark in ("<", ">", "{", "}", "*", "%")):
        return True
    examples = (
        r"c:\windows", r"c:\program", r"d:\media", r"d:\apps\smartcut",
        r"d:\adobecep",
        r"d:\录像", r"d:\索引", r"d:\片库", r"e:\本地大模型",
        r"z:\不存在",
    )
    return "..." in normalized or "…" in normalized or normalized.startswith(examples)


def audit_text_for_private_data(text, relative_path=""):
    """Find credentials and machine-specific absolute paths in public text."""
    findings = []
    for number, raw in enumerate(str(text or "").splitlines(), 1):
        line = raw.replace("\\\\", "\\")
        for pattern in _SECRET_PATTERNS:
            if pattern.search(line):
                findings.append("%s:%d 检测到疑似真实密钥" %
                                (relative_path or "<text>", number))
                break
        is_example = bool(re.search(r"示例|example|placeholder", line, re.I))
        for match in _WINDOWS_ABSOLUTE.finditer(line):
            value = match.group(1)
            if is_example or _public_example_path(value):
                continue
            findings.append("%s:%d 检测到本机绝对路径：%s" %
                            (relative_path or "<text>", number, value))
        for match in _POSIX_PRIVATE.finditer(line):
            if not is_example:
                findings.append("%s:%d 检测到本机绝对路径：%s" %
                                (relative_path or "<text>", number, match.group(1)))
    return findings


def write_sha256(path):
    """Write the conventional ``<archive>.sha256`` sidecar."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    output = str(path) + ".sha256"
    with open(output, "w", encoding="ascii", newline="\n") as handle:
        handle.write("%s  %s\n" % (digest.hexdigest(), os.path.basename(path)))
    return output


def version_text():
    return "SmartCut 智能剪辑助手\n版本：%s\n入口：app_main.py\n" % RELEASE_VERSION


def canonical_bytes(name, data):
    if name in policy.ASSETS:
        return data
    # Normalize checkout-dependent EOL, preserving upstream text and any BOM.
    data = data.replace(b"\r\n", b"\n")
    if name.lower().endswith((".bat", ".cmd", ".ps1")):
        if name.lower().endswith((".bat", ".cmd")):
            data = data.removeprefix(b"\xef\xbb\xbf").replace(b"\r", b"\n")
        data = data.replace(b"\n", b"\r\n")
    return data


def package_contents(root):
    rules = policy.inventory(root)
    entries = {name: canonical_bytes(name, policy.read_source(root, name))
               for name in rules["files"]}
    # Catch new runtime modules accidentally omitted from the maintained inventory.
    local = {p.stem for p in Path(root).glob("*.py")}
    for name, data in entries.items():
        if not name.endswith(".py"):
            continue
        tree = ast.parse(data.decode("utf-8-sig"), filename=name)
        for node in ast.walk(tree):
            names = ([item.name for item in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else [])
            for imported in names:
                top = imported.split(".")[0]
                if top in local and top + ".py" not in entries:
                    raise ValueError("%s 引用了未登记的本地模块 %s" % (name, top))
    for name, value in {**CLEAN_CONF, "版本.txt": version_text()}.items():
        entries[name] = value.encode("utf-8")
    for name, data in entries.items():
        policy.check_member(name, data, rules)
        if name not in policy.ASSETS:
            findings = audit_text_for_private_data(data.decode("utf-8-sig"), name)
            if findings:
                raise ValueError("隐私扫描未通过：" + "；".join(findings[:4]))
    receipt = {"schema": 1, "mode": "source-bootstrap", "product": NAME,
               "version": RELEASE_VERSION, "entry": "app_main.py",
               "external_tools": ["ffmpeg", "ffprobe"],
               "sha256": {name: policy.sha256(data) for name, data in entries.items()}}
    entries[policy.RECEIPT] = (json.dumps(receipt, ensure_ascii=False, indent=2,
                                         sort_keys=True) + "\n").encode("utf-8")
    return entries


def verify_archive(path, root=BASE):
    # Check the actual ZIP against the source checkout, not its own assertions.
    expected = package_contents(root)
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(expected) or set(names) != {NAME + "/" + n for n in expected}:
            raise ValueError("ZIP 有额外、重复或缺少的成员")
        for name, data in expected.items():
            member = archive.getinfo(NAME + "/" + name)
            if member.file_size != len(data) or archive.read(member) != data:
                raise ValueError("ZIP 内容与清单不一致：" + name)


def write_archive(path, entries):
    with zipfile.ZipFile(path, "w") as archive:
        for name in sorted(entries):
            info = zipfile.ZipInfo(NAME + "/" + name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, entries[name], compresslevel=9)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output", type=Path, default=Path(DIST))
    parser.add_argument("--verify", type=Path, help="核对 ZIP 与当前工作树每项内容")
    parser.add_argument("--expect-tag", help="必须等于 v + product_info.VERSION")
    args = parser.parse_args(argv)
    if args.expect_tag and args.expect_tag != "v" + RELEASE_VERSION:
        parser.error("Git tag 与 product_info.VERSION 不一致")
    try:
        issues = publication_metadata_issues()
        if issues:
            raise ValueError("；".join(issues))
        if args.verify:
            verify_archive(args.verify)
            print("发行包逐文件校验通过：", args.verify)
            return 0
        entries = package_contents(BASE)
        args.output.mkdir(parents=True, exist_ok=True)
        archive = args.output / ("%s_v%s.zip" % (NAME, RELEASE_VERSION))
        with tempfile.TemporaryDirectory(dir=args.output, prefix=".build-") as tmp:
            candidate = Path(tmp) / archive.name
            write_archive(candidate, entries)
            verify_archive(candidate)
            sidecar = write_sha256(candidate)
            os.replace(candidate, archive)
            os.replace(sidecar, str(archive) + ".sha256")
        print("已生成 source-bootstrap：%s（%d 文件）。" % (archive, len(entries)))
        return 0
    except (OSError, ValueError, TypeError, KeyError, zipfile.BadZipFile) as exc:
        print("发行检查失败：", exc, file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
