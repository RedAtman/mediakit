"""Shared FSEvents stream backend for the macOS watch daemon.

watchdog's public observer creates one FSEvents emitter thread and one native
stream per scheduled directory. This module keeps the same observer-shaped API
for WatcherScheduler but puts every watched directory into one shared FSEvents
stream (one emitter thread), with one shared polling fallback thread when the
stream fails.

FSEvents streams are recursive at the OS level, so non-recursive watched
directories are filtered here; overlapping watches are deduplicated by routing
each event through one path matcher.
"""

from __future__ import annotations

import logging
import os
from queue import Empty
import sys
import threading
import time
from typing import Callable, Protocol

from watchdog.events import FileCreatedEvent, FileDeletedEvent, FileModifiedEvent, FileMovedEvent, FileSystemEvent
from watchdog.observers.api import EventEmitter, EventQueue, ObservedWatch
from watchdog.utils.dirsnapshot import DirectorySnapshot, DirectorySnapshotDiff

logger = logging.getLogger()

_WATCH_MATCH = Callable[[str], bool]


class _EmitterLike(Protocol):
    def start(self) -> None: ...

    def stop(self) -> None: ...

    def is_alive(self) -> bool: ...

    def join(self, timeout: float | None = None) -> None: ...


def _canonical(path: str | bytes) -> str:
    return os.path.realpath(os.fsdecode(path))


def _canonical_event(path: str | bytes) -> str:
    """Canonicalize the parent directory but keep the event leaf name.

    A file that is itself a symlink inside a watched directory must stay
    addressable by its entry path; resolving the leaf would point outside the
    watched tree and silently drop the event.
    """
    raw = os.fsdecode(path)
    parent, name = os.path.split(raw)
    if not name:
        return _canonical(raw)
    return os.path.normpath(os.path.join(_canonical(parent or os.curdir), name))


def _canonical_matches(canonical: str, recursive: bool, watch_dir: str) -> bool:
    if recursive:
        return canonical.startswith(watch_dir.rstrip(os.sep) + os.sep)
    return os.path.dirname(canonical) == watch_dir


def _path_matches(path: str, recursive: bool, watch_dir: str) -> bool:
    return _canonical_matches(_canonical_event(path), recursive, watch_dir)


def event_path(event: FileSystemEvent) -> str:
    return os.fsdecode(event.dest_path if isinstance(event, FileMovedEvent) else event.src_path)


def event_allowed(event: FileSystemEvent, matches: _WATCH_MATCH) -> bool:
    if event.is_directory:
        return False
    return matches(event_path(event))


try:
    import _watchdog_fsevents as _fsevents
    from watchdog.observers.fsevents import FSEventsEmitter
except ImportError:  # non-macOS or watchdog wheel without FSEvents
    _fsevents = None
    FSEventsEmitter = None


def shared_fsevents_available() -> bool:
    return sys.platform == 'darwin' and _fsevents is not None and FSEventsEmitter is not None


class _SharedObserverBase:
    """Common bookkeeping for the shared event sources."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._handlers: dict[ObservedWatch, set] = {}
        self._watch_rules: dict[ObservedWatch, tuple[str, bool]] = {}
        self._emitter_for_watch: dict[ObservedWatch, object] = {}
        self._running = False
        self._stop_event = threading.Event()
        self._event_queue: EventQueue = EventQueue()
        self._dispatcher: threading.Thread | None = None
        self._emitter: _EmitterLike | None = None

    def _watch_set_changed(self) -> None:
        return None

    def _snapshot_rules(self) -> list[tuple[str, bool]]:
        return list(self._watch_rules.values())

    def matches_path(self, path: str) -> bool:
        canonical = _canonical_event(path)
        with self._lock:
            rules = self._snapshot_rules()
        return any(_canonical_matches(canonical, recursive, watch_dir) for watch_dir, recursive in rules)

    def schedule(
        self,
        event_handler,
        path: str,
        *,
        recursive: bool = False,
        event_filter: list[type[FileSystemEvent]] | None = None,
    ) -> ObservedWatch:
        watch = ObservedWatch(path, recursive=recursive, event_filter=event_filter)
        with self._lock:
            existing = next((item for item in self._handlers if item == watch), None)
            if existing is not None:
                watch = existing
            self._handlers.setdefault(watch, set()).add(event_handler)
            self._watch_rules[watch] = (_canonical(path), recursive)
            self._watch_set_changed()
            if self._emitter_for_watch:
                emitter = next(iter(self._emitter_for_watch.values()))
                self._emitter_for_watch[watch] = emitter
        return watch

    def unschedule(self, watch: ObservedWatch) -> None:
        with self._lock:
            self._handlers.pop(watch, None)
            self._watch_rules.pop(watch, None)
            self._emitter_for_watch.pop(watch, None)
            self._watch_set_changed()

    def _handlers_for_event(self, event: FileSystemEvent) -> set:
        """Handlers of watches that cover this event and accept its class.

        Routing by path is what keeps two scheduled directories from cross-delivering
        each other's events now that they share one FSEvents stream.
        """
        target = _canonical_event(event_path(event))
        handlers: set = set()
        with self._lock:
            for watch, group in self._handlers.items():
                event_filter = watch.event_filter
                if event_filter is not None and not any(isinstance(event, cls) for cls in event_filter):
                    continue
                rule = self._watch_rules.get(watch)
                if rule is None:
                    continue
                watch_dir, recursive = rule
                if _canonical_matches(target, recursive, watch_dir):
                    handlers.update(group)
        return handlers

    def _dispatch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._event_queue.get(timeout=0.1)
            except Empty:
                continue
            if item is None:
                break
            event = item[0] if isinstance(item, tuple) else item
            for handler in self._handlers_for_event(event):
                try:
                    handler.dispatch(event)
                except Exception:  # noqa: BLE001 — one handler must not stop delivery
                    logger.exception('Shared watcher handler failed for %s', event_path(event))

    def _start_dispatcher(self) -> None:
        self._stop_event.clear()
        self._dispatcher = threading.Thread(
            target=self._dispatch_loop, name=f'{type(self).__name__}-dispatch', daemon=True
        )
        self._dispatcher.start()

    def _stop_dispatcher(self, join: bool = True) -> None:
        self._stop_event.set()
        self._event_queue.put(None)
        if join and self._dispatcher is not None:
            self._dispatcher.join(timeout=5)

    def is_alive(self) -> bool:
        return bool(self._running and self._dispatcher is not None and self._dispatcher.is_alive())

    def _start_emitter(self) -> None:
        raise NotImplementedError

    def _stop_emitter(self) -> None:
        raise NotImplementedError

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._start_dispatcher()
        self._start_emitter()

    def stop(self) -> None:
        """Request shutdown without waiting; join() reaps both threads.

        The watcher detach path calls stop() from a signal handler and must not
        block on a slow emitter/dispatcher join.
        """
        with self._lock:
            self._running = False
        self._stop_emitter()
        self._stop_dispatcher(join=False)

    def join(self, timeout: float | None = None) -> None:
        deadline = None if timeout is None else time.monotonic() + timeout
        for target in (self._dispatcher, self._emitter):
            if target is None:
                continue
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            target.join(timeout=remaining)

    def handle_root_changed(self, path: str) -> None:
        """Detach only the watch(es) whose directory changed at the root.

        FSEvents reports this when a watched root (or a parent) is renamed or
        deleted. watchdog's per-path emitter responds by stopping itself; in the
        shared stream that would kill every other directory's events. Drop the
        affected watch from active routing/mapping so the watcher audit moves
        just that directory to the polling fallback and the next stream rebuild
        omits it.
        """
        canonical = _canonical(path)
        prefix = canonical.rstrip(os.sep) + os.sep
        with self._lock:
            affected = [
                watch
                for watch, (watch_dir, _recursive) in self._watch_rules.items()
                if watch_dir == canonical or watch_dir.startswith(prefix)
            ]
            for watch in affected:
                self._handlers.pop(watch, None)
                self._watch_rules.pop(watch, None)
                self._emitter_for_watch.pop(watch, None)
            if affected:
                self._watch_set_changed()
        if affected:
            logger.warning(
                'Shared FSEvents root changed for %d watch(es) at %s; moving them to polling', len(affected), path
            )


class _SharedPollingEmitter:
    """One poller thread that snapshots every active watch on each tick."""

    def __init__(self, observer: 'SharedPollingObserver') -> None:
        self._observer = observer
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, name='shared-polling', daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def join(self, timeout: float | None = None) -> None:
        self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def _emit_diff(self, path: str, recursive: bool, old: DirectorySnapshot, new: DirectorySnapshot, seen: set) -> None:
        watch_dir = _canonical(path)
        diff = DirectorySnapshotDiff(old, new)
        events = []
        for src in diff.files_deleted:
            events.append(FileDeletedEvent(src))
        for src in diff.files_modified:
            events.append(FileModifiedEvent(src))
        for src in diff.files_created:
            events.append(FileCreatedEvent(src))
        for src, dest in diff.files_moved:
            events.append(FileMovedEvent(src, dest))
        for event in events:
            target = event_path(event)
            if not _path_matches(target, recursive, watch_dir):
                continue
            key = (type(event).__name__, event.src_path, getattr(event, 'dest_path', None))
            if key in seen:
                continue
            seen.add(key)
            self._observer._event_queue.put(event)

    def _run(self) -> None:
        while not self._stop_event.wait(self._observer.timeout):
            with self._observer._lock:
                watches = list(self._observer._handlers)
            seen: set = set()
            for watch in watches:
                path = watch.path
                token = self._observer._next_snapshot_token()
                try:
                    new = DirectorySnapshot(path, recursive=watch.is_recursive)
                except OSError:
                    continue
                with self._observer._lock:
                    if watch not in self._observer._handlers:
                        continue
                    if token < self._observer._snapshot_tokens.get(watch, 0):
                        # A newer baseline was stored while this walk ran (for
                        # example an unschedule/reschedule); never regress it.
                        continue
                    old = self._observer._snapshots.get(watch)
                    self._observer._snapshots[watch] = new
                    self._observer._snapshot_tokens[watch] = token
                if old is not None:
                    self._emit_diff(path, watch.is_recursive, old, new, seen)


class SharedPollingObserver(_SharedObserverBase):
    """One polling thread for all watched directories (shared fallback)."""

    def __init__(self, *, timeout: float = 5.0) -> None:
        super().__init__()
        self.timeout = timeout
        self._snapshots: dict[ObservedWatch, DirectorySnapshot] = {}
        # Monotonic scan order so a slow, older walk cannot overwrite a newer
        # baseline from schedule() or another race window.
        self._snapshot_tokens: dict[ObservedWatch, int] = {}
        self._snapshot_clock = 0

    def _next_snapshot_token(self) -> int:
        with self._lock:
            self._snapshot_clock += 1
            return self._snapshot_clock

    def schedule(
        self,
        event_handler,
        path: str,
        *,
        recursive: bool = False,
        event_filter: list[type[FileSystemEvent]] | None = None,
    ) -> ObservedWatch:
        with self._lock:
            running = self._running
        snapshot = None
        token = 0
        if running:
            token = self._next_snapshot_token()
            try:
                # Snapshot before registering the watch: the poller cannot see
                # this watch and store an older baseline first. The full-tree
                # walk stays outside the observer lock so scheduling never
                # stalls event dispatch while a large folder is snapshotted.
                snapshot = DirectorySnapshot(path, recursive=recursive)
            except OSError:
                snapshot = None
        watch = super().schedule(event_handler, path, recursive=recursive, event_filter=event_filter)
        with self._lock:
            if watch in self._handlers and self._running:
                if snapshot is not None and watch not in self._snapshots:
                    self._snapshots[watch] = snapshot
                    self._snapshot_tokens[watch] = token
                if self._emitter is not None:
                    self._emitter_for_watch[watch] = self._emitter
        return watch

    def unschedule(self, watch: ObservedWatch) -> None:
        super().unschedule(watch)
        with self._lock:
            self._snapshots.pop(watch, None)
            self._snapshot_tokens.pop(watch, None)

    def _start_emitter(self) -> None:
        with self._lock:
            watches = list(self._handlers)
            existing = set(self._snapshots)
        fresh: dict[ObservedWatch, tuple[int, DirectorySnapshot]] = {}
        for watch in watches:
            if watch in existing:
                continue
            token = self._next_snapshot_token()
            try:
                fresh[watch] = (token, DirectorySnapshot(watch.path, recursive=watch.is_recursive))
            except OSError:
                pass
        with self._lock:
            for watch, (token, snap) in fresh.items():
                if watch in self._handlers and watch not in self._snapshots:
                    self._snapshots[watch] = snap
                    self._snapshot_tokens[watch] = token
            self._emitter = _SharedPollingEmitter(self)
            self._emitter_for_watch = {watch: self._emitter for watch in self._handlers}
            self._emitter.start()

    def _stop_emitter(self) -> None:
        emitter = self._emitter
        if emitter is not None:
            emitter.stop()

    def is_alive(self) -> bool:
        return bool(
            self._running
            and self._dispatcher is not None
            and self._dispatcher.is_alive()
            and self._emitter is not None
            and self._emitter.is_alive()
        )


if _fsevents is not None and FSEventsEmitter is not None:

    class _NativeSharedFSEventsEmitter(FSEventsEmitter):
        """One watchdog FSEventsEmitter hosting one multi-path FSEvents stream."""

        def __init__(self, event_queue: EventQueue, paths: list[str], matches: _WATCH_MATCH, timeout: float) -> None:
            normalized = [os.path.abspath(os.path.expanduser(path)) for path in paths]
            anchor = os.path.commonpath(normalized) if normalized else '/'
            super().__init__(event_queue, ObservedWatch(anchor, recursive=True), timeout=timeout)
            self._paths = normalized
            self._matches = matches
            self._on_root_changed: Callable[[str], None] | None = None

        def set_root_changed_callback(self, callback: Callable[[str], None]) -> None:
            self._on_root_changed = callback

        def queue_event(self, event: FileSystemEvent) -> None:
            if event_allowed(event, self._matches):
                EventEmitter.queue_event(self, event)

        def events_callback(self, paths, inodes, flags, ids) -> None:
            """Filter root_changed before watchdog's queue_events can stop the stream."""
            assert _fsevents is not None
            cls = _fsevents.NativeEvent
            try:
                events = [
                    cls(path, inode, event_flags, event_id)
                    for path, inode, event_flags, event_id in zip(paths, inodes, flags, ids)
                ]
                kept: list = []
                for event in events:
                    if not event.is_root_changed:
                        kept.append(event)
                        continue
                    changed = os.fsdecode(event.path)
                    logger.info('Shared FSEvents root changed: %s', changed)
                    if self._on_root_changed is not None:
                        self._on_root_changed(changed)
                with self._lock:
                    self.queue_events(self.timeout, kept)
            except Exception:
                logger.exception('Unhandled exception in shared FSEvents callback')

        def run(self) -> None:
            self.pathnames = self._paths
            self._start_time = time.monotonic()
            fsevents = _fsevents
            assert fsevents is not None
            try:
                fsevents.add_watch(self, self.watch, self.events_callback, self.pathnames)
                fsevents.read_events(self)
            except Exception:
                logger.exception('Unhandled exception in shared FSEvents emitter')

    def _make_shared_emitter(
        event_queue: EventQueue, paths: list[str], matches: _WATCH_MATCH, timeout: float
    ) -> _EmitterLike:
        return _NativeSharedFSEventsEmitter(event_queue, paths, matches, timeout)

else:

    def _make_shared_emitter(
        event_queue: EventQueue, paths: list[str], matches: _WATCH_MATCH, timeout: float
    ) -> _EmitterLike:  # pragma: no cover - unavailable platform
        raise RuntimeError('shared FSEvents backend is not available on this platform')


class SharedFSEventsObserver(_SharedObserverBase):
    """Observer-like facade backed by one shared FSEvents stream."""

    def __init__(self, *, timeout: float = 1.0) -> None:
        super().__init__()
        self.timeout = timeout
        self._dirty = False
        self._emitter: _EmitterLike | None = None

    def _watch_set_changed(self) -> None:
        self._dirty = True

    def _start_emitter(self) -> None:
        with self._lock:
            paths = sorted({os.path.abspath(os.path.expanduser(watch.path)) for watch in self._handlers})
            if not paths:
                self._dirty = False
                self._emitter = None
                self._emitter_for_watch = {}
                return
            emitter = _make_shared_emitter(self._event_queue, paths, self.matches_path, self.timeout)
            setter = getattr(emitter, 'set_root_changed_callback', None)
            if callable(setter):
                setter(self.handle_root_changed)
            self._emitter = emitter
            self._emitter_for_watch = {watch: self._emitter for watch in self._handlers}
            self._dirty = False
        emitter.start()

    def _stop_emitter(self) -> None:
        emitter = self._emitter
        if emitter is not None:
            try:
                emitter.stop()
            except Exception:  # noqa: BLE001 — best effort cleanup
                logger.exception('Failed to stop shared FSEvents emitter')

    def rebuild_if_dirty(self) -> None:
        """Rebuild the single stream once per path-set change (config path only).

        Recovery from a dead stream must stay on polling: if the emitter is no
        longer alive, never call FSEventStreamCreate from this path.
        """
        old: _EmitterLike | None = None
        with self._lock:
            if not self._running or not self._dirty:
                return
            if self._emitter is not None and not self._emitter.is_alive():
                self._dirty = False
                return
            old = self._emitter
            self._emitter = None
            self._dirty = False
        if old is not None:
            try:
                old.stop()
                old.join(timeout=5)
            except Exception:  # noqa: BLE001 — best effort cleanup
                logger.exception('Failed to retire shared FSEvents emitter during rebuild')
        self._start_emitter()

    def is_alive(self) -> bool:
        return bool(
            self._running
            and self._dispatcher is not None
            and self._dispatcher.is_alive()
            and (self._emitter is None or self._emitter.is_alive())
        )
