# Technical Debt

Tracked follow-ups that are intentionally outside the current change.

## Non-macOS shared watcher backends

`[watch] watcher = "shared-fsevents"` is macOS-only. Linux (inotify) and Windows
(`ReadDirectoryChangesW` / IOCP) still use the watchdog per-directory observer
path, which creates one emitter thread per configured watch.

A future cross-platform shared-backend effort should implement platform-specific
shared watchers with the same guarantees as `shared-fsevents`:

- one or a bounded number of OS watch handles/threads for many configured folders
- recursive/non-recursive event filtering and overlap deduplication
- shared polling fallback without per-directory threads
- config hot reload and late-directory reconciliation
- fail-fast behavior for unavailable platform bindings

This is not part of the `shared-fsevents-stream` change; it requires separate
API research, implementation, and CI coverage on Linux and Windows.
