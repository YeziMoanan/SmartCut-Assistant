"""Strict source-release inventory shared by the release and directory installer."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath


INVENTORY = "build_tools/release-files.json"
RECEIPT = "release-manifest.json"
GENERATED = {"conf/settings.json", "conf/bgm.json", "conf/llm.json", "版本.txt"}
PRIVATE = {"conf/settings.json", "conf/llm.json", "conf/bgm.json", "conf/director_memory.json"}
BLOCKED_DIRS = {"bin", ".venv", "runtime", "_internal", "models", "__pycache__", ".git"}
TEXT_SUFFIXES = {".py", ".txt", ".md", ".ps1", ".bat", ".cmd", ".json", ".xml", ".cs",
                 ".js", ".jsx", ".css", ".html", ".yaml", ".yml", ".lock", ".toml", ".spec"}
ASSETS = {"assets/icon.ico", "assets/icon.png", "assets/icon_512.png"}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def safe_name(name):
    path = PurePosixPath(name)
    if (not name or path.is_absolute() or "\\" in name or ":" in name
            or path.as_posix() != name or any(x in {".", ".."} or x.endswith((".", " "))
            or x.casefold() in BLOCKED_DIRS for x in path.parts)):
        raise ValueError("非法发行路径：" + str(name))
    return path


def inventory(root):
    data = json.loads((Path(root) / INVENTORY).read_text("utf-8"))
    files = data["files"]
    if (data.get("schema") != 1 or data.get("mode") != "source-bootstrap"
            or files != sorted(set(files)) or len({n.casefold() for n in files}) != len(files)
            or set(files) & GENERATED or RECEIPT in files
            or set(data["assets_sha256"]) != ASSETS):
        raise ValueError("发行清单的类型、条目或资源列表无效")
    for name in files:
        safe_name(name)
    return data


def read_source(root, name):
    path = Path(root) / safe_name(name)
    resolved = path.resolve(strict=True)
    if resolved != (Path(root).resolve() / name):
        raise ValueError("不收集指向其他文件的链接：" + name)
    return path.read_bytes()


def check_member(name, data, inventory):
    path = safe_name(name)
    if name in ASSETS:
        if sha256(data) != inventory["assets_sha256"].get(name):
            raise ValueError("图标内容与清单不符：" + name)
        return
    # A whole wheel/archive/native library is never a public source member.
    if name not in {"LICENSE"} and path.suffix.lower() not in TEXT_SUFFIXES:
        if not (path.parts[0] == "LICENSES" and path.suffix.lower() in {"", ".apache", ".bsd", ".mit"}):
            raise ValueError("不允许的发行文件类型：" + name)
    if (data.startswith((b"MZ", b"\x7fELF", b"\x1f\x8b", b"7z\xbc\xaf\x27\x1c",
                         b"Rar!", b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))
            or b"\x00" in data):
        raise ValueError("发现归档、原生库或改名的二进制：" + name)
    try:
        data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("非 UTF-8 发行源码：" + name) from exc


def check_receipt(root, policy):
    """When installing a built release, check every payload hash before copying."""
    manifest = Path(root) / RECEIPT
    if not manifest.exists():  # A development checkout uses the same allowlist.
        return
    receipt = json.loads(read_source(root, RECEIPT).decode("utf-8"))
    from product_info import PRODUCT_ID, VERSION
    if (receipt.get("schema") != 1 or receipt.get("product") != PRODUCT_ID
            or receipt.get("version") != VERSION or receipt.get("mode") != "source-bootstrap"):
        raise ValueError("发行清单的产品或版本不匹配")
    hashes = receipt.get("sha256", {})
    if set(hashes) != set(policy["files"]) | GENERATED:
        raise ValueError("发行文件清单不完整")
    for name, expected in hashes.items():
        if name in PRIVATE:  # The running app may have changed these; they are never copied.
            continue
        data = read_source(root, name)
        check_member(name, data, policy)
        if sha256(data) != expected:
            raise ValueError("发行文件校验失败：" + name)

