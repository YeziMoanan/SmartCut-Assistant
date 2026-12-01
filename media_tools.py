"""Locate and validate the FFmpeg tools used by SmartCut."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from functools import lru_cache
from dataclasses import dataclass
from pathlib import Path

from memory_config import app_home


class MediaToolsError(FileNotFoundError):
    """A configured or discovered directory has no usable media tool pair."""


MediaToolError = MediaToolsError


@dataclass(frozen=True)
class MediaTools:
    ffmpeg: str
    ffprobe: str
    source: str


@dataclass(frozen=True)
class MediaToolCapabilities:
    encoders: frozenset[str]
    filters: frozenset[str]


def _pair(directory: Path, source: str):
    suffix = ".exe" if os.name == "nt" else ""
    files = [directory / (name + suffix) for name in ("ffmpeg", "ffprobe")]
    if all(p.is_file() and os.access(p, os.X_OK) for p in files):
        return MediaTools(*(str(p.resolve()) for p in files), source)
    return None


def resolve_tools(home: str | os.PathLike | None = None, *, configured_dir: str | None = None) -> MediaTools:
    """Explicit env > installed settings > legacy app bin > one PATH entry.

    A broken explicit path is an error, never a reason to switch executables.
    Empty/relative PATH entries are ignored so project media cannot shadow tools.
    The ``bin`` fallback keeps in-place upgrades from v1.1.6 and automatic
    first-run preparation working. Clearing a settings preview removes only
    the saved override, so ``bin`` and then PATH remain eligible.
    """
    root = Path(app_home(home))
    source = "SMARTCUT_FFMPEG_DIR"
    value = os.environ.get(source, "").strip()
    if not value and configured_dir is not None:
        # Preview the unsaved settings form; an explicit empty string means PATH.
        value = configured_dir.strip()
        source = "设置：媒体工具目录"
    elif not value:
        source = "conf/settings.json:media_tools_dir"
        settings = root / "conf" / "settings.json"
        try:
            data = json.loads(settings.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict) or not isinstance(data.get("media_tools_dir", ""), str):
                raise ValueError("media_tools_dir 必须是字符串")
            value = data.get("media_tools_dir", "").strip()
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as exc:
            raise MediaToolsError(f"无法读取媒体工具设置 {settings}：{exc}") from exc
    if value:
        directory = root / Path(os.path.expandvars(value)).expanduser()
        pair = _pair(directory, source)
        if pair is not None:
            return pair
        raise MediaToolsError(f"{source} 指向 {directory}，其中须同时有可执行的 ffmpeg 和 ffprobe。"
                              "请选择这两个工具所在的目录。")
    pair = _pair(root / "bin", "安装目录：bin")
    if pair is not None:
        return pair
    for item in os.environ.get("PATH", "").split(os.pathsep):
        path = Path(item.strip('"'))
        if path.is_absolute():
            pair = _pair(path, "PATH")
            if pair is not None:
                return pair
    raise MediaToolsError("找不到外部 ffmpeg 和 ffprobe。请在设置中选择同时包含两者的目录，"
                          "或指定 SMARTCUT_FFMPEG_DIR，或将工具所在目录加入 PATH。")


def _describe(executable, option, timeout):
    try:
        proc = subprocess.run([executable, "-hide_banner", option], capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, check=False,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaToolsError(f"{executable} {option} 未完成：{exc}") from exc
    if proc.returncode:
        reason = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise MediaToolsError(f"{executable} {option} 失败（{proc.returncode}）："
                              + (reason[-1][:180] if reason else "没有诊断输出"))
    return proc.stdout


def tool_version(pair: MediaTools, timeout=4) -> str:
    """Execute both selected files and reject a mismatched build/version pair."""
    identities = []
    for name in ("ffmpeg", "ffprobe"):
        executable = getattr(pair, name)
        output = _describe(executable, "-version", timeout)
        match = re.search(r"^" + name + r" version (\S+)", output, re.MULTILINE)
        if match is None:
            raise MediaToolsError(f"{executable} 没有返回有效的 {name} 版本。")
        identities.append((match.group(1), tuple(re.findall(
            r"^\s*(libav(?:util|codec|format))\s+([^\r\n]+)", output, re.MULTILINE))))
    if identities[0] != identities[1]:
        raise MediaToolsError(f"两个媒体工具版本或库构建不一致：ffmpeg {identities[0][0]}，"
                              f"ffprobe {identities[1][0]}。请选择同一发行构建。")
    return identities[0][0]


def _listed_names(output: str) -> frozenset[str]:
    """Return item names from FFmpeg's flag/name/description tables."""
    return frozenset(match.group(1) for match in re.finditer(
        r"^\s*\S+\s+(\S+)(?:\s|$)", output or "", re.MULTILINE))


def tool_capabilities(pair: MediaTools, timeout=5) -> MediaToolCapabilities:
    """Inspect the encoder and filter features required by delivery paths."""
    encoders = _listed_names(_describe(pair.ffmpeg, "-encoders", timeout))
    filters = _listed_names(_describe(pair.ffmpeg, "-filters", timeout))
    return MediaToolCapabilities(encoders=encoders, filters=filters)


def validate_delivery_capabilities(pair: MediaTools, timeout=5) -> MediaToolCapabilities:
    """Reject builds that cannot encode SmartCut's standard video/subtitle output."""
    capabilities = tool_capabilities(pair, timeout=timeout)
    missing = []
    if "libx264" not in capabilities.encoders:
        missing.append("libx264 编码器")
    if "ass" not in capabilities.filters:
        missing.append("ass 字幕滤镜")
    if missing:
        raise MediaToolsError("当前 FFmpeg 构建缺少交付所需能力：%s。请安装包含 libx264 和 libass 的完整构建。"
                              % "、".join(missing))
    return capabilities


def filter_complex_file_option(ffmpeg: str | os.PathLike) -> str:
    """Select the supported FFmpeg option for loading a filter graph from a file.

    New FFmpeg builds use the slash-prefixed option; older builds expose the
    deprecated filter_complex_script option. Probe help once per executable
    and retain the result for the life of the process.
    """
    executable = os.fspath(ffmpeg)
    located = shutil.which(executable) or executable
    return _filter_complex_file_option(os.path.normcase(os.path.realpath(located)))


@lru_cache(maxsize=32)
def _filter_complex_file_option(executable: str) -> str:
    try:
        proc = subprocess.run(
            [executable, "-hide_banner", "-h", "full"], capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=8,
            check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        # Keep working with older tools if capability discovery is unavailable.
        return "-filter_complex_script"
    if proc.returncode != 0:
        return "-filter_complex_script"
    if re.search(r"(?m)^\s*-filter_complex_script(?:\s|$)",
                 (proc.stdout or "") + "\n" + (proc.stderr or "")):
        return "-filter_complex_script"
    return "-/filter_complex"


def describe_tools(home=None, *, configured_dir=None):
    """User-requested read-only diagnostics. Never encode or download anything."""
    pair = resolve_tools(home, configured_dir=configured_dir)
    version = tool_version(pair)
    capabilities = tool_capabilities(pair)
    def available(names, name):
        return "有" if name in names else "无"
    return (f"FFmpeg / ffprobe {version}（{pair.source}）\n"
            f"{pair.ffmpeg}\n{pair.ffprobe}\n"
            f"libx264：{available(capabilities.encoders, 'libx264')}；"
            f"NVENC 编码器：{available(capabilities.encoders, 'h264_nvenc')}；"
            f"ASS 字幕烧录：{available(capabilities.filters, 'ass')}；"
            f"SRT 字幕烧录：{available(capabilities.filters, 'subtitles')}。"
            "编码器列出仅表示构建包含它。")
