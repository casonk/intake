"""Hold back inbox files until they have stopped changing.

A file appears in the inbox as soon as an upload starts, often empty, and grows while it is written. Nothing is
read, moved or reported as corrupt until its size, timestamps and inode have stayed the same for a while.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SETTLE_SECONDS = 120.0
# An empty or undecodable file may be a stalled upload, so it gets longer before anyone is told.
DEFAULT_BROKEN_SECONDS = 600.0
DEFAULT_POLL_SECONDS = 10


class InboxConfigError(ValueError):
    """A wait setting is not usable."""


def _wait_setting(settings: dict, key: str, default: float) -> float:
    raw = settings.get(key, default)
    try:
        value = math.nan if isinstance(raw, bool) else float(raw)
    except (TypeError, ValueError, OverflowError):
        value = math.nan
    if not (math.isfinite(value) and value >= 0):
        raise InboxConfigError(f"{key} must be a finite number of seconds, 0 or more; got {raw!r}")
    return value


def settle_seconds(settings: dict) -> float:
    return _wait_setting(settings, "inbox_settle_seconds", DEFAULT_SETTLE_SECONDS)


def broken_seconds(settings: dict) -> float:
    return max(
        _wait_setting(settings, "inbox_corrupt_after_seconds", DEFAULT_BROKEN_SECONDS),
        settle_seconds(settings),
    )


def _signature(path: Path) -> tuple[int, int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino


@dataclass
class _Seen:
    signature: tuple[int, int, int, int]
    since: float
    handled: int = 0  # 0: not yet, 1: after settling, 2: after the longer wait for broken files


class InboxWatch:
    """Remembers how long each inbox file has been unchanged."""

    def __init__(self, settle: float, broken: float, clock: Callable[[], float] = time.monotonic):
        self.settle = settle
        self.broken = max(broken, settle)
        self._clock = clock
        self._seen: dict[Path, _Seen] = {}

    def observe(self, paths: list[Path]) -> None:
        """Record the current state of *paths*, logging new and changed files."""
        now = self._clock()
        current: dict[Path, _Seen] = {}
        for path in paths:
            signature = _signature(path)
            if signature is None:
                continue
            seen = self._seen.get(path)
            if seen is None:
                print(
                    f"[inbox] new file: {path.name} ({signature[0]} bytes); "
                    f"waiting until unchanged for {self.settle:.0f}s",
                    flush=True,
                )
                seen = _Seen(signature, now)
            elif seen.signature != signature:
                print(
                    f"[inbox] still changing: {path.name} ({seen.signature[0]} -> {signature[0]} bytes); "
                    "restarting its wait",
                    flush=True,
                )
                seen = _Seen(signature, now)
            current[path] = seen
        self._seen = current

    def quiet_seconds(self, path: Path) -> float:
        """How long *path* has been unchanged; 0 if it is unknown or differs from what was last observed."""
        seen = self._seen.get(path)
        if seen is None or seen.signature != _signature(path):
            return 0.0
        return self._clock() - seen.since

    def _stage(self, seen: _Seen) -> int:
        quiet = self._clock() - seen.since
        return 2 if quiet >= self.broken else 1 if quiet >= self.settle else 0

    def due(self) -> bool:
        """True when a file has crossed a waiting threshold that no processing pass has seen yet."""
        return any(self._stage(seen) > seen.handled for seen in self._seen.values())

    def mark_handled(self) -> None:
        for seen in self._seen.values():
            seen.handled = self._stage(seen)


class AgeWatch:
    """The same question for one-shot runs, which cannot watch: time since the file last changed."""

    def quiet_seconds(self, path: Path) -> float:
        try:
            return max(time.time() - path.stat().st_ctime, 0.0)
        except OSError:
            return 0.0


def split_settled(
    paths: list[Path], watch: InboxWatch | AgeWatch, settle: float, broken: float
) -> tuple[list[Path], list[Path]]:
    """Return ``(settled, waiting)``.

    A still and its video share a name (a Live Photo), so neither is taken while the other may still arrive.
    """
    quiet = {path: watch.quiet_seconds(path) for path in paths}
    uploading = {(p.parent, p.stem.lower()) for p, seconds in quiet.items() if seconds < settle}
    settled = [p for p in paths if (p.parent, p.stem.lower()) not in uploading]
    return settled, [path for path in paths if path not in settled]
