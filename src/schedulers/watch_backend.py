"""Filesystem-event backend selection for the watch daemon.

Keeps observer construction, availability validation and shared watch-set
synchronisation behind one seam so WatcherScheduler does not branch on backend
name strings throughout its lifecycle.
"""

from __future__ import annotations

import logging

from watchdog.observers import Observer
from watchdog.observers.polling import PollingObserver

from src.config_file import ConfigError, WatcherBackend

logger = logging.getLogger()

SHARED_BACKEND_UNAVAILABLE = (
    "watch.watcher='shared-fsevents' requires macOS with the watchdog FSEvents binding available"
)


class WatchdogBackend:
    """Default backend: one watchdog observer/emitter per configured directory."""

    name: WatcherBackend = 'watchdog'

    def validate(self) -> None:
        return None

    def make_observer(self):
        return Observer()

    def make_fallback_observer(self, timeout: float):
        return PollingObserver(timeout=timeout)

    def sync_observer(self, observer) -> None:
        return None

    def watch_is_live(self, observer, watch) -> bool | None:
        """Watchdog private emitter lookup stays encapsulated inside the backend."""
        if observer is not None and not observer.is_alive():
            return False
        emitters = getattr(observer, '_emitter_for_watch', None)
        if not isinstance(emitters, dict):
            return None
        emitter = emitters.get(watch)
        return False if emitter is None else emitter.is_alive()


class SharedFSEventsBackend:
    """macOS shared FSEvents stream with a single shared polling fallback."""

    name: WatcherBackend = 'shared-fsevents'

    @staticmethod
    def _module():
        from src.schedulers import shared_fsevents

        return shared_fsevents

    def available(self) -> bool:
        return self._module().shared_fsevents_available()

    def validate(self) -> None:
        if not self.available():
            raise ConfigError(SHARED_BACKEND_UNAVAILABLE)

    def make_observer(self):
        return self._module().SharedFSEventsObserver()

    def make_fallback_observer(self, timeout: float):
        return self._module().SharedPollingObserver(timeout=timeout)

    def sync_observer(self, observer) -> None:
        try:
            observer.rebuild_if_dirty()
        except Exception as exc:  # noqa: BLE001 — one watch-set sync failure must not kill the loop
            logger.warning('Failed to synchronize shared FSEvents watch set: %s: %s', type(exc).__name__, exc)

    def watch_is_live(self, observer, watch) -> bool | None:
        if observer is None:
            return None
        return bool(observer.watch_is_live(watch))


Backend = WatchdogBackend | SharedFSEventsBackend


def create_watch_backend(name: WatcherBackend) -> Backend:
    if name == 'shared-fsevents':
        backend: Backend = SharedFSEventsBackend()
    elif name == 'watchdog':
        backend = WatchdogBackend()
    else:
        raise ConfigError(f'unknown watch backend: {name!r}')
    backend.validate()
    return backend
