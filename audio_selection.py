"""Source audio ordinals used by analysis, preview and delivery (zero based)."""
from pathlib import Path

from memory_config import app_home
import state_store

FOLLOW_OUTPUT = object()


def normalized(value):
    if value is None:
        return None
    values = value if isinstance(value, (tuple, list, set)) else [value]
    tracks = tuple(dict.fromkeys(int(v) for v in values))
    if any(t < 0 for t in tracks):
        raise ValueError("音轨序号不能小于零")
    return tracks or None


def for_index(value):
    tracks = normalized(value)
    return (tracks[0] if len(tracks) == 1 else list(tracks)) if tracks else None


def from_settings(settings, home=None):
    # The panel stores one-based numbers; the old desktop dialog saved ordinals.
    if "autocut_tracks" in settings:
        raw = str(settings.get("autocut_tracks") or "").replace("，", ",")
        return normalized([int(t.strip()) - 1 for t in raw.split(",") if t.strip()])
    legacy = Path(app_home(home), "conf", "autocut.json")
    if legacy.is_file():
        return normalized((state_store.read(legacy).get("render") or {}).get("tracks"))
    return None


def configured(override=None, *, home=None):
    picked = normalized(override)
    if picked is not None:
        return picked
    return from_settings(state_store.read(Path(app_home(home), "conf", "settings.json")), home)
