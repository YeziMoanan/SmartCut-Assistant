"""Shared JSON state for the desktop app, worker and Premiere bridge.

Locks belong to a stable sibling file: replacing the JSON cannot release a
writer's lock, and a crashed process releases its OS lock automatically.
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


class StateConflict(OSError):
    pass


class InvalidState(ValueError):
    pass


_UNSET = object()
_log = logging.getLogger(__name__)


@contextmanager
def _locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a+b") as lock:
        # Acquire on a separate file description for every caller (including
        # threads of the same process). Never unlink the lock inode.
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + 5
            while True:
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if time.monotonic() >= deadline:
                        raise StateConflict(f"{path.name} 正在由另一个任务保存，请重试") from exc
                    time.sleep(0.025)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def _atomic_bytes(path, body):
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _decode(body):
    data = json.loads(body.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise InvalidState("必须是 JSON 对象")
    return data


def _backup(path):
    return Path(str(path) + ".last-good")


def _recover(path, *, required, notify):
    """Re-read under the writer lock; never rename an unreadable/locked file."""
    current = _bytes(path)
    if current is not None:
        try:
            return _decode(current), current
        except (ValueError, UnicodeError):
            pass
    previous = _bytes(_backup(path))
    fallback = None
    if previous is not None:
        try:
            fallback = _decode(previous)
        except (ValueError, UnicodeError):
            pass
    if current is None and previous is None:
        if required:
            raise FileNotFoundError(path)
        return {}, None
    detail = f"{path.name} 缺失或损坏。"
    if current is not None:
        damaged = path.with_name(f"{path.name}.corrupt-{uuid4().hex}.bak")
        _atomic_bytes(damaged, current)
        detail += f"原件已保存在 {damaged.name}。"
    if fallback is not None:
        _atomic_bytes(path, previous)
        message = detail + "已恢复上一份有效快照，请核对最近改动。"
        (notify or _log.warning)(message)
        return fallback, previous
    if required:
        raise InvalidState(detail + "没有可恢复的快照，请选择备份或重新分析。")
    # Reset only after the corrupt bytes have been preserved. Keep an invalid
    # last-good file for inspection until a later successful save.
    _atomic_bytes(path, b"{}\n")
    (notify or _log.warning)(detail + "没有可恢复的快照，已重置配置；请核对设置。")
    return {}, b"{}\n"


def snapshot(path, *, required=False, notify=None):
    """Read a validated object and the exact bytes used for its revision/backup."""
    path = Path(path)
    body = _bytes(path)
    if body is None and not _backup(path).exists():
        if required:
            raise FileNotFoundError(path)
        data = {}
    else:
        try:
            if body is None:
                raise InvalidState("文件缺失")
            data = _decode(body)
        except (ValueError, UnicodeError):
            with _locked(path):
                data, body = _recover(path, required=required, notify=notify)
    return data, body


def read(path, *, required=False, notify=None, revision=False):
    data, body = snapshot(path, required=required, notify=notify)
    return (data, revision_of(body)) if revision else data


def revision_of(body):
    return hashlib.sha256(body).hexdigest() if body is not None else None


def _commit(path, data, previous, indent):
    if not isinstance(data, dict):
        raise TypeError("状态更新必须返回字典")
    body = (json.dumps(data, ensure_ascii=False, indent=indent) + "\n").encode("utf-8")
    if body != previous:
        # On a first write the new value itself is a valid recovery point.
        # Publish that first snapshot *after* the live file exists, so a
        # failed first publication cannot be mistaken for a completed job.
        if previous is not None:
            _atomic_bytes(_backup(path), previous)
        _atomic_bytes(path, body)
        if previous is None:
            try:
                _atomic_bytes(_backup(path), body)
            except OSError as exc:
                _log.warning("%s 已写入，但未能建立首个恢复快照：%s", path.name, exc)
    return revision_of(body)


def update(path, transform, *, notify=None, required=False, indent=2):
    """Apply a quick read/modify/write function in one process-shared lock."""
    path = Path(path)
    with _locked(path):
        current, body = _recover(path, required=required, notify=notify)
        result = transform(current)
        if not isinstance(result, dict):
            raise TypeError("状态更新必须返回字典")
        _commit(path, result, body, indent)
        return result


def patch(path, changes, *, baseline=None, defaults=None, notify=None):
    """Compare only edited fields; unrelated changes and unknown keys survive."""
    def merge(current):
        for key, wanted in changes.items():
            active = current.get(key, _UNSET)
            if baseline is not None and active != baseline.get(key, _UNSET) and active != wanted:
                raise StateConflict(f"{Path(path).name} 的字段 {key} 已在别处修改；请重新打开设置。")
        return {**(defaults or {}), **current, **changes}
    return update(path, merge, notify=notify)


class Settings(dict):
    """Retain the read snapshot while leaving existing widget APIs unchanged."""
    def __init__(self, raw, defaults=None):
        super().__init__({**(defaults or {}), **raw})
        self.original = dict(self)
        self.raw = dict(raw)

    def changes(self, value):
        return {k: v for k, v in value.items() if self.original.get(k, _UNSET) != v}

    def save(self, path, value=None, *, notify=None):
        return patch(path, self.changes(self if value is None else value),
                     baseline=self.raw, notify=notify)


def replace(path, data, *, expected=_UNSET, indent=1, notify=None):
    """Publish a whole index; a stale card editor must not replace newer work."""
    path = Path(path)
    with _locked(path):
        _, previous = _recover(path, required=False, notify=notify)
        if expected is not _UNSET and expected != revision_of(previous):
            raise StateConflict(f"{path.name} 已在别处更新，请重新打开后再操作。")
        return _commit(path, data, previous, indent)


atomic_write_json = replace


def update_index(path, transform, *, notify=None):
    return update(path, transform, required=True, indent=1, notify=notify)
