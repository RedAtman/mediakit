# PROJECT KNOWLEDGE BASE

**Generated:** 2026-05-04
**Commit:** (HEAD of dev)
**Branch:** dev

## OVERVIEW

mediakit — Python 3.14+ CLI tool for batch media operations (compress, convert, scale, trim, save_text, stop). Uses ffmpeg via subprocess with in-process dynamic CPU throttling (SIGSTOP/SIGCONT), SQLAlchemy for state tracking, middleware-scheduler pattern for CLI dispatch, and tqdm for real-time progress bars.

## STRUCTURE

```
mediakit/
├── base/         # Base class hierarchy (Media → Audio/Video/Image)
├── src/          # Core package: models, mixins, patterns, schedulers, config_file.py (watch TOML)
├── utils/        # Shared utilities: command, db, logger, process, media
│   ├── throttle/ # CPU throttling subsystem (coordinator, throttler, sampling)
│   └── media_types.json  # Extension→category mapping (data-driven)
├── tests/        # pytest suite (flat, 30 files)
├── cli.py          # Entry point (shebang + [project.scripts] → mediakit)
├── folder.py       # Root-level Folder orchestrator (MRO: BaseFolder + SqlAlchemyFolderMixin)
├── config.py       # Environment config with side-effect imports (sys.path, logging init, find_dotenv)
└── pyproject.toml  # uv + pytest + Ruff + pyright + tqdm
```

## WHERE TO LOOK

| Task                      | Location                                     | Notes                                                                                                            |
| ------------------------- | -------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| CLI entry                 | `cli.py`                                     | Entry point (`mediakit` via `[project.scripts]`), parser from `utils.cli`, dispatch to `src.schedulers.folder.*` |
| Media operations          | `base/video.py` (558L), `base/audio.py`      | FFmpeg wrapper methods                                                                                           |
| Folder batch ops          | `folder.py` + `base/folder.py`               | `Folder` class with DB mixin                                                                                     |
| DB models                 | `src/models/media.py`                        | SQLAlchemy model (single source)                                                                                 |
| State machine             | `src/schemas.py`                             | Pydantic State model (-3 ignored → -2 failed → 2 finished); keys are written lazily                               |
| DB engine                 | `src/db.py`                                  | Injectable engine via `get_engine(engine=None)`                                                                  |
| Scheduler dispatcher      | `src/schedulers/folder.py`                   | MiddlewareScheduler (compress) + _SimpleScheduler (trivial actions, stop)                                        |
| Watcher scheduler         | `src/schedulers/watcher.py` (1479L)           | Watch mode: Observer + DebounceBuffer + FileStabilityTracker + callbacks.mark_compress_outcome                  |
| Dedupe                    | `src/schedulers/dedupe.py`                   | md5-based dedup: scans watched folders, moves duplicate media copies to macOS Trash (dry-run by default)          |
| Middleware pattern        | `src/patterns/middleware_context_closure.py` | Runtime ctx.next() enforcement; raises RuntimeError if middleware returns without calling it                     |
| Config                    | `config.py`                                  | Environment subclass pattern (Development/Testing/Production)                                                    |
| Watch config (TOML)       | `src/config_file.py`                         | `~/.config/mediakit/config.toml`: folders, per-path overrides, longest-prefix `Resolver`, pydantic fail-fast       |
| Watch config check        | `src/config_check.py`                        | `mediakit --check-config`: read-only report (entries/usable/missing/recursive/estimate), never mutates state       |
| CPU throttler coordinator | `utils/throttle/coordinator.py` (241L)       | `CPULimiterCoordinator` manages per-PID `ProcessThrottler` instances, manual override/distribution               |
| CPU throttler process     | `utils/throttle/throttler.py` (154L)         | `ProcessThrottler` daemon thread: samples CPU, SIGSTOP/SIGCONT via duty cycle controller                         |
| CPU sampling              | `utils/throttle/sampling.py` (233L)          | macOS: `ps` primary, `proc_pidinfo` ctypes fallback. Linux: `/proc/stat`                                         |
| Media type registry       | `utils/media_types.json`                     | Data-driven extension→category mapping loaded by `utils/media.py`                                                |
| Logging setup             | `utils/logger/init.py`                       | dictConfig with custom filters                                                                                   |
| Progress bars             | `utils/progress.py`                          | tqdm (stdout TTY / stderr non-TTY) + MediaStateProgress (DB)                                                     |
| Translation               | `utils/translator.py`                        | Baidu Translate API; lazy config validation (`_require_config()` at runtime, not import)                         |

## CONVENTIONS

- **Line length**: 120 chars (Ruff)
- **Quotes**: Single quotes (Ruff format)
- **String normalization**: Off (Ruff `format.skip-magic-trailing-comma`)
- **Imports**: Ruff import sorting (I rule), 5-group order, forced alphabetical within sections
- **Types**: pyright `basic` mode (not strict)
- **Lint pipeline**: vulture (100%) → codespell → ruff
- **Lint/format gate**: `pre-commit` (`.pre-commit-config.yaml` → ruff check F401/F841/I + ruff format) is the
  commit gate; codespell and vulture are dev dependencies run by hand. There is no `scripts/` directory
- **CLI dispatch**: MiddlewareScheduler pattern (not argparse subcommands)
- **Config**: `from config import CONFIG` — all env vars via subclass attributes
- **Testing**: pytest with unittest.TestCase, mock.patch, setUp pattern
- **Dead code**: Vulture at 100% min-confidence — no false positives tolerated
- **Lint tools**: `ruff`, `codespell`, `vulture` installed as dev deps
- **Commit**: the installed pre-commit hook formats staged files with ruff and aborts the commit if it changed
  anything (re-stage and commit again)

## ANTI-PATTERNS (THIS PROJECT)

- **Do NOT reintroduce shell launchers for the daemon** — `watcher.sh` / `watcher_.sh` / `var/folder.sh` were removed: watch config now lives in `~/.config/mediakit/config.toml`, single-instance protection is in `WatcherScheduler._ensure_single_instance()`, logging is rotated by the app and launchd owns the process lifecycle

- **Do NOT call ctx.next() inside core functions** — causes infinite loop in MiddlewareScheduler
- **Do NOT import src/ from utils/** — `utils/progress.py` imports `src.models` which creates fragile layer coupling
- **Do NOT extend config.py import graph** — already has side effects (sys.path insert, logging init)
- **Do NOT collapse the watch list to ancestor roots** — each configured folder is an independent unit of identity: `_watches` maps one `_Watch` record per configured path (watch + recursive + which observer owns it), config reload diffs `to_add`/`to_remove` per path and `_forget`s exactly the removed one, and `_feed_existing(path)` builds one `Folder(path)` per configured dir. Watching a common ancestor recursively (e.g. two roots for a 224-entry list) would delete 100+ watches from one config line change and would start processing subdirectories nobody configured. `collapse_nested` is therefore applied only when `recursive=True`, where a parent genuinely covers its children
- **Do NOT put config validation at class body** — `utils/translator.py` originally raised ValueError at import time; use `@classmethod _require_config()` called at runtime instead

## UNIQUE STYLES

- **MiddlewareScheduler**: Pre-configured middleware chains instead of argparse subcommands. Each action (compress, scale, etc.) is a `MiddlewareScheduler` instance in `src/schedulers/folder.py`
- **Single SQLAlchemy model**: `src/models/media.py` is the only ORM model (`utils/db/_sqlalchemy.py` engine); the old SQLModel `_media.py` was removed
- **Class-level thread lock**: `BaseMedia._LOCK = threading.Lock()` — shared across all instances
- **Static method triples**: `run_()` / `run__()` / `run___()` for batch dispatch
- **Lazy config validation**: `utils/translator.py` defers Baidu Translate credential checks to `_require_config()` called inside `translate()` — avoids import-time crashes when env vars are missing
- **Progress bar: tqdm with TTY detection**: `TqdmProgress` in `utils/progress.py` auto-detects TTY: uses `sys.stdout` + `dynamic_ncols` for interactive terminals, `sys.stderr` + `ascii=True` for daemon/watch mode (non-TTY, log-friendly)
- **FFmpeg progress pipe**: `base/video.py` passes `-progress pipe:1 -nostats` to ffmpeg — sends machine-readable progress to stdout (unbuffered), parsed by `FfmpegCurrentFrameStdoutParser` in `utils/process/parser.py`
- **Processing is per-directory, and the match is exact** — `_feed_existing()` queries
  `Media.dirname == folder.abspath` (equality, not a prefix), so a row can only be picked up when its own
  `dirname` is the folder being processed. Two consequences worth knowing before debugging "why is this file
  never processed": (1) a row whose `dirname` is not one of the configured folders is never queried by anything —
  `compress -f D` only sees D's rows and the watcher only sees its own folders, so such rows sit at their state
  forever, silently; (2) rows only land there by accident (a row created inside `_[compress...]` output dirs, a
  folder that was later deleted, a legacy project path). Adding a "skip unconfigured dirs" guard is pointless:
  the query already restricts to the current folder. Retryability by terminal state (below) heals interrupted
  rows only **inside** a configured folder; rows in unconfigured folders must be deleted or their folder added to
  the watch list (never add a `_[compress...]` output dir — that is how products became inputs)
- **`state` keys are lazy** — a new row starts as `{}` and a key appears only when an action actually writes it
  (`State.dump()` = `model_dump(exclude_none=True)`, and the fields default to `None`). A missing `compress`
  therefore means "never touched" = unprocessed, and `QUERY_UNPROCESSED` coalesces the JSON to `-1` before
  comparing; without that the fresh rows (`{}`) would be invisible to every scan. `trim` is the cautionary case:
  it has no scheduler, so `trim` was never a real value and every `"trim": -1` in old rows was pure default noise —
  do not reintroduce a default for an action nobody writes
- **`QUERY_UNPROCESSED` is "not finished and not ignored"** — progress values (0.0-2.0) are written into
  `state.compress` while ffmpeg runs (`utils/progress.py`), so a killed or crashed task leaves one behind. The
  query used to match only `-1/-2`, which stranded 30 such rows for years (all pointing at files that were later
  moved to `.removed/` or sat on an unmounted volume): they were never retried, and if the volume came back
  `get_or_create` would keep matching the stale row and silently skip the file. Retryability is now defined by
  terminal states only, and `make_media` logs a missing file at DEBUG — a vanished file is recoverable, a
  wrong-extension/directory entry is not, and that one still warns
- **Callback failure handling**: `src/schedulers/callbacks.py::mark_compress_outcome` is the ONLY place that turns a finished compress task into DB state — `result == 0` sets `StateChoices.finished(2)` + `soft_remove`, `ResultStatus.NOT_MEDIA(602)` sets `StateChoices.ignored(-3)` (file left where it is), otherwise `StateChoices.failed(-2)`. Both `_callback` (folder) and `_batch_callback` (watcher) call it and keep only their own bookkeeping; do not re-implement the state decision in either
- **"Not media" is decided by content, not by extension**: `BaseMedia.get_metadata` raises `exceptions.NotMediaException(101)` when ffprobe cannot open the file (e.g. AppleDouble `._foo.mp4`, which borrows a real video extension). `utils/decorator.exception` turns that into `ResultStatus.NOT_MEDIA(602)`, the watcher probes `media.metadata` before scheduling a task (the cached probe is reused by compress, so no extra process), and `ignored` is terminal: `QUERY_UNPROCESSED` selects everything **except** `finished` and `ignored`, so `failed` and any in-progress value (0.0-2.0 left behind by a killed task) stay retryable. Extension matching (`reject_reason`, the watcher `dispatch` gate) is a cheap prefilter only — never the authority. Recovery has two distinct branches: **content changed** (a finished download) means a new md5, hence a new row that is queued normally — the stale `-3` row is left behind as an orphan; **same bytes, only readable again** (permissions, remount) keeps the row at `-3`, so scans never retry it; under the default `duplicate_md5 = "skip"` a fresh watch event is treated as a terminal duplicate and skips it too — set `duplicate_md5 = "reprocess"` (globally or per folder) to reprocess same-bytes/ignored rows. `os.access` only inspects permission bits, so an SMB/cloud hiccup that fails on open but passes `access` still ends at `ignored`
- **Result contract**: the watcher feeds tasks through `media_compress.core` (not `Folder.run__`) precisely so results arrive as `response.Result`; `Folder.run__` returns plain dicts and would silently skip every state update
- **Watcher folder file fallback**: `src/file/paths.py::find_folder_file()` resolves the folder list via: (1) `WATCH_FOLDER_FILE` env var (missing file logs a warning instead of being skipped silently), (2) `~/.config/mediakit/folders.txt`, (3) parent-dir walk from cwd for the legacy `var/folder.sh`, (4) the same walk from config.py's location. `parse_folder_file()` (expanduser + normpath + de-dup) and `collapse_nested()` live in the same module so watcher and dedupe share one parser

## WATCHER INVARIANTS

Watch mode is the only long-lived process in the project, so these values are observable
behaviour rather than tuning knobs — changing one changes what a user sees. They used to
live only in a 975-line implementation plan; keep them here instead.

| Knob | Value | Observable consequence |
| --- | --- | --- |
| `DebounceBuffer(calm_period=)` | 5.0 s | a burst of writes is flushed once, 5 s after the last event |
| `DebounceBuffer(max_flush_interval=)` | 60.0 s | a file that never stops being written is still flushed after 60 s |
| `FileStabilityTracker(sample_interval=, stable_samples=, timeout=)` | 1.0 s / 3 / 30 s | a file is processed only after size+mtime stop changing for 3 samples; it is given up on after 30 s |
| config mtime poll | 5.0 s | editing the folder file adds/removes watched dirs without a restart |
| pid file | `~/.mediakit/daemon.pid` (`MEDIAKIT_PID_DIR` overrides the dir) | **written before the startup backlog drain** (see NOTES), removed on exit only if it still holds our pid, read by `mediakit stop` and by the single-instance guard |
| FSEvents emitter | one per watched path: ~33 KB (thread stack) plus one kernel stream | 224 paths ≈ 8 MB, 227 threads, ~2100 fds — measured, not estimated. Scheduling costs ~95 ms per stream and cannot be parallelised (macOS serialises stream creation): 224 paths ≈ 23 s before the daemon is fully watching. De-dupe/normalize the list (`src/file/paths.py`); treat a 4-digit path count as a bug |
| `AUDIT_INTERVAL_SECONDS =` | 5.0 s | every tick the event loop asks, per registered path, whether its emitter thread is still alive; a dead one is moved to polling and named in one ERROR line. Recovery **never** calls `FSEventStreamCreate` (see the invariant below), so the audit is the only repair mechanism and it must stay cheap |
| `[watch] watcher` | `"watchdog"` (default) or `"shared-fsevents"` (macOS only) | `watchdog` keeps one watchdog observer/emitter per configured directory. `shared-fsevents` uses one shared FSEvents stream + one emitter thread for all watched directories, plus one shared polling fallback thread; recursive/non-recursive filtering happens watcher-side. Selecting `shared-fsevents` on non-macOS fails fast, and changing the backend needs a daemon restart. Config reload/reconcile rebuilds the one shared stream for changed paths; recovery from a dead shared stream moves paths to shared polling and never recreates FSEvents. |
| `POLLING_FALLBACK_SECONDS =` | 5.0 s (matches `calm_period`) | a folder whose FSEvents stream never came up — or stopped — is watched by a `PollingObserver` instead: one polling thread per folder plus a full tree snapshot every 5 s. Coverage beats mechanism uniformity: an unwatched folder is silent, a polling thread is not |

**Invariant — recovery must not create FSEvents streams.** On 2026-12-09 a build that rescheduled a failed stream (unschedule + schedule from the main thread while 231 emitters were starting) turned a survivable `SystemError: Cannot start fsevents stream` into `SIGTRAP` inside `FSEventStreamCreate` -> `_xzm_xzone_malloc_freelist_outlined`: the daemon died and launchd restarted it in a loop, 6 crash reports in 3 cycles. Recovery therefore has exactly one action — put the path on the polling observer. A config hot-reload may still `schedule()` a genuinely new path (one stream, not a burst); the audit catches it if that stream dies.

## CPU BUDGET: THREE CEILINGS

`ProcessThrottler` can only take CPU **away**. When "the budget does nothing" (or `touch /tmp/mediakit_cpu_550`
changes nothing), the budget is not the binding ceiling. Check these three in order **before** touching
`utils/throttle/` — in 2026-11 this cost a dozen rounds of real-but-irrelevant throttle fixes.

| Ceiling | How to see it | Measured on the dev machine |
| --- | --- | --- |
| **launchd QoS class** (`ProcessType` in the installed plist) | `ps -o pri= -p <ffmpeg>`: 4 = background, 20 = standard, 31 = user-interactive | `Background` capped the whole job tree at ~0.24 core per encode. Same command, same input, same concurrency: normal QoS 585-593% vs `taskpolicy -b` 72% → **8.1x**. `Standard` took one encode from 24% to 554% |
| **Budget** (`[watch] cpu_limit` → `-c` → `CONFIG.CPU_LIMIT`, default 200) | the `target=N%` log line; it is `total / active_count` | default 200 = the whole machine may use 2 cores; with 3 workers each got ~67% |
| **Concurrency** (`--max_workers`) | `pgrep -f 'ffmpeg .* -i ' \| wc -l` | 1 worker took 554%, 2 workers took 821% total (449 + 372): total throughput rises, per-file latency worsens |

A `not binding` verdict in the log means the measured rate is below the budget, i.e. one of the other two
ceilings is in charge.

Diagnostics worth reusing (each one saved a wrong conclusion):

- `window_avg` is the **run-phase** rate — samples are only taken while the process runs. The delivered rate
  includes stopped time, so comparing the two numbers "discovers" a phantom 1.2x inflation (and a rewrite of the
  controller on that basis is a regression: it worsens the reachable low-target floor). Compare against a long-run
  `ps -o cputime` delta instead, over >= 45s because duty-cycle stops run 1-30s.
- `ps -o %cpu` is a lifetime average and misleads; use cputime deltas.
- `nice` is not the knob: `nice -n 19` and `nice -n 0` busy loops both measured 446%.
- QoS is inherited at `exec`, so a plist change only reaches **new** children; running encodes keep the old class
  until they exit (`stop --force` if you want them restarted now).

## COMMANDS

```bash
# Fix lint issues
uv run ruff check --fix . tests

# Install pre-commit hook (one-time setup)
pre-commit install

# Run full lint pipeline (manual)
pre-commit run --all-files

# Test
pytest -vv --rootdir . --color=yes --capture=tee-sys

# Lint
uv run ruff check . tests

# Build sdist + wheel
uv build

# Build the frozen binary (see NOTES for what the spec carries)
uv run --with pyinstaller==6.22.3 pyinstaller mediakit.spec --distpath dist --workpath build

# Format
uv run ruff format .

# Print version (single source: pyproject.toml [project].version)
mediakit -v

# Run CLI (compress)
mediakit compress -t video -w 1 -f /path/to/folder

# Run CLI with CPU throttling (-c = CPU limit %)
mediakit compress -t video -w 1 -c 50 -f /path/to/folder

# Compress output resolution / fps (default fallback: COMPRESS_RESOLUTION=HD, COMPRESS_FPS=24)
# --resolution takes an enum name (HD/FHD/WQHD/UHD...) or WxH, case-insensitive; downscale only
mediakit compress -t video -f /path/to/folder --resolution FHD --fps 30

# Watch mode (auto-process new files)
mediakit compress -t video --watch -f /path/to/folder

# Watch mode with folder file
mediakit compress -t video --watch   # 读 ~/.config/mediakit/config.toml

# Stop running watch daemon (graceful)
mediakit stop

# Force stop watch daemon (SIGKILL to process group)
mediakit stop --force

# Dedupe: find media files with identical md5, move duplicates to Trash
# (dry-run by default; --apply performs the actual removal)
mediakit dedupe [--apply]

# Watcher (macOS LaunchAgent)
launchctl bootstrap gui/$(id -u) macOS/LaunchAgents/mediakit.plist
```

## COMMIT RULES

- **Do NOT commit `docs/`** — All files under `docs/` are excluded from commits
- **Archive openspec before committing** — `openspec/changes/<name>` must be archived to `openspec/changes/archive/` before any openspec files can be committed

## RELEASING

`.github/workflows/ci.yml` runs the pre-commit hooks plus the pytest suite on
ubuntu-latest and macos-latest for pushes/PRs to `main` and `dev`.
`.github/workflows/release.yml` fires on any `v*` tag, re-runs the suite, refuses
to publish unless the tag equals `[project].version` in `pyproject.toml`, then
builds sdist+wheel and attaches them to a GitHub release
(`alpha`/`beta`/`rc` in the tag marks it prerelease).

```bash
# cut a release
# 1. bump [project].version in pyproject.toml (the only version source; `mediakit -v` reads it)
# 2. commit, then tag the exact commit
git tag v0.1.1 && git push origin v0.1.1
```

No secrets required: the release uses the default `GITHUB_TOKEN` with
`contents: write`.

- **0.1.7 widened `State`'s lower bound to `-3` (ignored)** — a binary older than
  0.1.7 will hit a pydantic `ValidationError` if it ever deserialises a row written by
  0.1.7+. Old versions only query `-1/-2`, so the exposure is limited to paths that
  `update_state` every row; back up `db.db` before any downgrade comparison.

## NOTES

- **Frozen binary** — `mediakit.spec` is the single source of truth for packaging:
  `uv run --with pyinstaller==6.22.3 pyinstaller mediakit.spec --distpath dist --workpath build`. CI runs
  exactly that in the `binary` job of `.github/workflows/release.yml` for macOS arm64/x86_64, Linux
  x86_64 and Windows, and attaches `mediakit-<os>-<arch>` to the GitHub release. ffmpeg is **not**
  bundled: the binary shells out to a system ffmpeg on PATH, same as the pip/uv install
- **Frozen paths** — onefile puts `__file__` in a temp dir that is deleted on exit, so `config.py`
  anchors `BASE_DIR` to `sys.executable` when `sys.frozen` is set (that is only the import root).
  `STATE_DIR` — and therefore `db.db` and `logs/` — comes from `frozen_state_dir()`: `~/Library/
  Application Support/mediakit` on macOS, `~/.local/state/mediakit` on Linux, `%LOCALAPPDATA%\mediakit`
  on Windows, precisely so `brew upgrade` cannot delete the database. A `.env` (or `~/.env`) that sets
  `SQLITE_DATABASE` still overrides this
- **Frozen bundle needs explicit hidden imports for every dynamic import** — `src/__init__.py`
  (`src.signals`), `config.py` (`utils.logger.init`, plus the `dictConfig` `()` entries that
  reflect `utils.logger.filters/formatters`), and `folder.py` (`base.{video,audio}` chosen from the
  `--type` flag). Static analysis cannot see any of them
- **`multiprocessing` is excluded from the bundle on purpose** — nothing here uses processes
  (`utils/executor.py` is ThreadPoolExecutor-only and borrows `os.cpu_count()`), but the module still
  gets bundled: PyInstaller's multiprocessing runtime hook then spawns a helper that re-enters this
  very frozen CLI, so argparse reads the hook's `-c` payload as `--cpu-limit` and the resource_tracker
  dies (older failure path: `No module named 'array'` in the onefile child). Verified 2026-11-23 by
  removing the exclude: the encode still finished, but every run printed the argparse error plus a
  `process died unexpectedly` warning. `ffmpeg-python -> future.moves` used to be one importer of the
  module; dropping that dependency (it was only used by a single `ffmpeg.probe` call, now gone) did
  **not** make the module unreachable, so the exclude has to stay
- **The pid file is a reservation, not a status flag** — `core()` writes it right after the config/paths are
  validated and *before* `_feed_existing()` drains the backlog, wrapped in `try/finally`. Writing it later (it used
  to sit just before `_run_event_loop`) left the daemon doing hours of real work with no pid file, so `mediakit
  stop` said "No running daemon found" and the single-instance guard had nothing to read — a second watcher
  would happily compress the same files into the same output dirs. Signals are installed before the backlog too,
  and the drain checks `_stop_event` between folders (the safe exit point for injected/internal stop events and tests;
  production SIGTERM/SIGINT goes through `_signal_handler` — see the startup backlog bullet). Cleanup only
  unlinks a pid file that still contains our own pid, and `src/file/pid.py` owns the path for both the scheduler
  and `_stop()` — tests point `MEDIAKIT_PID_DIR` at tmp, because a test run used to write *and delete* the real
  `~/.mediakit/daemon.pid`, silently disarming a running daemon
- **Startup backlog runs with the watcher already live** — `core()` schedules and starts the observer(s) before
  `_feed_existing()` drains existing media; `_WatchEventHandler` defers stable events into a pending set during
  the backlog and after backlog completes drains/hands them to `DebounceBuffer` itself. `_feed_existing()` records
  as normalized path -> `(st_dev, st_ino, mtime_ns, size)` fingerprint every media returned by `scan_media()` (even
  terminal/non-candidate rows) and every candidate row resolved to an on-disk file and scheduled; paths missing at
  record time are never recorded. Including the inode keeps a same-mtime/same-size recreated file distinct from
  the vanished original. Pending/late/in-flight startup events whose fingerprint still matches are skipped; modified
  files (fingerprint differs) process, and a previously recorded path that vanished (moved to `.removed/` or
  compressed away) keeps its tombstone and stays skipped instead of being forwarded to debounce; a future existing
  file with a different fingerprint or expiry processes. The map is FIFO-capped at `STARTUP_HANDLED_MAX` (100k)
  and expires `STARTUP_HANDLED_TTL_SECONDS` (300 s) after the deferral drain or outer feed drain completes (lazy
  prune on access), bounding idle memory and old-fingerprint false negatives. Late-added/reconciled directories
  (`_feed_configured_paths` batch helper; `_feed_configured_path` delegates to it for a single dir) record into the
  same map via scoped feed-tracking frames while deferral is inactive: each `begin_feed_tracking(path | paths)` pushes
  one frame holding every root of the batch (single-dir callers keep passing one path), so a config reload / reconcile
  batch keeps all roots active for every feed and an event for sibling B during A's `scan_media()` stays parked instead
  of being forwarded before B records it. Events under an active feed root are parked in a feed-pending map after
  stability and drained once when the outermost frame ends, through the same fingerprint/tombstone check, while events
  for other watched directories are forwarded immediately. Each frame stores both the root's canonical realpath and
  lexical abspath, and containment compares event realpath to canonical root and event lexical abspath to lexical root,
  so a symlinked root (e.g. macOS `/tmp` -> `/private/tmp`) with a symlink leaf under it still matches. The window does
  not touch the deferral generation, its begin expires already-stale entries and suspends the TTL deadline for the whole
  feed window (preserving unexpired entries), and its outer end drains feed-pending with the deadline still suspended,
  arming a fresh TTL deadline only after the drain completes (same FIFO cap) when no feed/deferral is active.
  Cancellation invalidates in-flight dispatches via a generation
  token and drops feed-pending events. A stop **event** seen during the backlog (`_stop_event` set by tests/internal paths) breaks the folder
  loop, and `core()`'s `finally` cancels the deferral and retires the observer only for exits before entering the
  event loop (an exception from `_run_event_loop` only runs pid cleanup); production SIGTERM/SIGINT goes
  through `_signal_handler`, which sets the same stop event, stops both observers with `join=False` (outer observer
  join only; watchdog `stop()` still joins its emitter threads), and hard-exits via `_exit_now()` (leaving the backlog
  `finally` unrun). `no_scan_existing` still starts the watcher.
  Liveness checks are a backend contract (`watch_is_live(observer, watch)` returning True/False/None): watchdog
  keeps its private `_emitter_for_watch` lookup inside `WatchdogBackend`, shared observers report from their own
  active-handler and emitter state (no fabricated `_emitter_for_watch`), and
  `SharedFSEventsBackend.sync_observer()` calls `rebuild_if_dirty()` directly.
- **The repo plist names the Homebrew entry point** (`/opt/homebrew/bin/mediakit`, Apple Silicon prefix) — a
  source checkout points `ProgramArguments` back at `<repo>/.venv/bin/mediakit`; `WorkingDirectory` stays at the
  directory owning `.env`/`db.db`/`logs/` either way. In the frozen onefile build the pid file records the
  **child** (app) pid while launchd tracks the bootloader; `mediakit stop` signalling the child still takes the
  whole job down
- **LaunchAgent gotchas (learned the hard way)** — (1) launchd does not inherit the login shell's PATH
  (`/usr/bin:/bin` only), so with an empty `FFMPEG_BIN_DIR` the daemon starts and then fails every task with
  "No such file or directory: 'ffprobe'"; the plist ships `EnvironmentVariables.PATH`. (2) A plist copied out of
  Dropbox carries `com.apple.quarantine`/`com.dropbox.attrs`, and `launchctl bootstrap` then fails with a bare
  `5: Input/output error` while `plutil -lint` passes — run `xattr -c` on the installed copy. (3) `KeepAlive`
  uses `SuccessfulExit: false` so `mediakit stop` (SIGTERM, exit 0) leaves the job down, while the
  single-instance guard exits 1 on purpose — launchd then retries it every `ThrottleInterval`, which is the
  behaviour we want when a stray daemon holds the pid file
- **Operator actions must be visible at the default log level** — `utils/logger/init.py` defaults `LOG_LEVEL` to
  **WARNING** (`config.py`'s own `LOG_LEVEL` attribute says DEBUG, which is a red herring: the logger reads the
  env var itself). So INFO-level confirmations are invisible in a normal run: a `/tmp/mediakit_cpu_*` override is
  now reported at WARNING with the total and per-worker target, and `mediakit stop` prints its outcome to stdout.
  The override poller is pinned by a test that starts the real monitor thread (interval patched to ms), drops a
  file in an injected directory and waits for `_manual_target` — the older tests stopped the thread and called
  `_scan_file_override()` by hand, which is why "the poller never starts" could pass the suite
- **CPU throttling degrades instead of crashing off Linux/macOS** — `utils/throttle/sampling.py`
  only implements those two, so `CPULimiterCoordinator` checks the platform up front and runs
  unthrottled with one warning. This is what keeps the Windows binary usable

- `.venv/` has 22k+ files from dependencies — excluded from AGENTS.md analysis
- **`requires-python` is `>=3.14,<3.15` on purpose** — pyobjc 11.1 has no cp315 wheel, so building `pyobjc-framework-quartz` from source fails on 3.15 and takes the whole `uv sync` down with it. Without the upper bound uv auto-selects the newest homebrew `python3` (3.15) whenever `.venv` is missing or deemed stale. Remove the bound only after confirming pyobjc ships cp315 wheels
- **`uv lock` is safe now** — the lock is already at revision 5 and the local uv (0.13.7) regenerates
  it without the old platform-marker churn: dropping `ffmpeg-python`/`future` produced a 24-line
  deletion with no unrelated changes (verified 2026-11-23). The old advice to hand-edit a single line
  applied to the revision 3 → 5 bump and is stale; still run `uv lock --check` after hand edits
- **`[database] path` is applied in `cli.main`, before any scheduler** — `DatabaseEngine.engine()` is a cached
  lazy property, so `apply_database_path()` sets `CONFIG.SQLITE_DATABASE`, calls `DatabaseEngine.reset()` and
  creates the parent dir; the engine itself still creates the file on first use. Precedence is `SQLITE_DATABASE`
  env > config file > default (a conflicting env logs a warning, since the user's `.env` silently winning is the
  trap we already hit with `WATCH_FOLDER_FILE`). `stop` deliberately skips config loading so a broken config can
  never block stopping a daemon. `dedupe` defaults to `CONFIG.SQLITE_DATABASE` and `--db` overrides it
- **`--check-config` answers "what did I actually configure?"** — `src/config_check.py` resolves folders the same
  way a run does (config → `--folder-file` → `~/.config/mediakit/folders.txt`), de-duplicates by realpath before
  counting (otherwise `entries 2 / usable 2 / duplicates 1` contradict each other), and prints the measured
  FSEvents cost from the WATCHER INVARIANTS table (33 KB stacks, ~9 fds and ~95 ms per stream). It is read-only
  and exits 0 even when folders are missing — an intentional entry in the list is a report item, not an error
- **The starter config has one source** — `src/config_file.py::EXAMPLE_CONFIG_TEXT` is what `mediakit
  --init-config` writes (refusing to overwrite); the repo's `config.toml.example` must stay byte-identical and a
  test enforces it, otherwise the example rots. `folders.txt.example` is validated through `parse_folder_file`
  the same way. A run with no configured folders is a hard failure (`nothing to watch …`), never a silent watch
  of `MEDIA_FILE_FOLDER`
- **CLI flags beat the config file for compress params** — `Resolver.compress_opts_for()` layers
  `[compress]` then the matched `[[watch.folders]].compress`, then overwrites with whatever CLI passed
  (`resolution`/`fps` that were actually given). An explicit `--resolution` therefore always wins, which is
  what the README promises
- **Watch config lives in `~/.config/mediakit/config.toml` (XDG, even on macOS), state stays in the platform
  state dir** — config vs state is the split; `logs/`/`db.db` do not move. Discovery order: `--config` →
  `MEDIAKIT_CONFIG` → `~/.config/mediakit/config.toml`; with no TOML it falls back to `--folder-file` →
  `~/.config/mediakit/folders.txt` → legacy `var/folder.sh` walk-ups → `-f DIR`. A bad key/path/resolution
  aborts startup via `ConfigError` (cli prints one line), because a silently-ignored typo is worse than refusing to
  start. `[watch] folders_file` keeps a plain one-path-per-line list usable, so 300+ entries need not be rewritten;
  `[[watch.folders]]` entries are merged on top and win on duplicates. Per-path `media_type`/`recursive`/`compress`
  are resolved by longest prefix over the event path (`Resolver`, realpath on both sides because macOS `/tmp` is
  `/private/tmp`); watch keeps ONE buffer/handler, so per-path behaviour must stay a lookup, not per-path threads.
  Editing the file hot-reloads folders, resolution/fps and `duplicate_md5` for subsequent events; `recursive` and `[watch] watcher` changes need a restart. Configured directories that were missing at startup (or appeared after a config/folders edit) are re-checked on the 5s config poll and added with existing-media feed without needing a config mtime change; the 5s re-check caps additions at `DEGRADE_BATCH` per tick (the mtime-change config reload path keeps its existing uncapped add), and a newly added path whose FSEvents schedule fails is moved to the polling fallback instead of retrying FSEvents every tick (shared backend uses one shared polling fallback thread; see `README.md` and `TECH_DEBT.md`).
  `cpu_limit` is global by design (single coordinator) and `max_workers` stays global for now (one pool per flush
  batch)
- **`duplicate_md5` policy (both one-shot compress and watch)** — `[compress] duplicate_md5` (default `"skip"`,
  per-folder override via `[[watch.folders]].compress.duplicate_md5`) controls files whose md5 already has a
  **terminal** row (`finished=2` / `ignored=-3`). Terminal states come from `Media.is_compress_terminal()` and
  `src/duplicate_policy.py` owns the vocabulary/default/skip predicate. `skip` leaves the input file, row and old
  outputs untouched (no task); `reprocess` updates title/dirname/ext and resets `state.compress` to `unprocessed`
  in `Media.get_or_create` so a relocated row is never left terminal before the task runs, then follows the normal
  compress pipeline and non-overwriting output naming (old outputs kept). Non-terminal rows (`failed`, interrupted
  progress 0.0-2.0) stay retryable regardless of policy. `Folder.compress_row_candidates()` keeps SQL filtering
  via `QUERY_UNPROCESSED` for skip and selects all rows in the folder (`QUERY_BY_FOLDER`) for reprocess; the
  watcher event path, watcher startup backlog and one-shot scan all resolve the policy through `Resolver`.
- `build/` directory contains stale frozen distribution (bdist.macosx-15.0-arm64)
- Largest complexity hotspot: `base/video.py:combine()` — 167 lines, 4+ nesting levels
- `config.py` uses `find_dotenv(usecwd=True)` to load `.env` — falls back to `~/.env` if not found in cwd
- `FFMPEG_BIN_DIR` default is `/opt/homebrew/bin` (not the `ffmpeg` binary) — `os.path.join()` appends `ffmpeg`
- The folder list defaults to `~/.config/mediakit/folders.txt` (`CONFIG.WATCH_FOLDER_FILE` was removed: `src/file/paths.py` reads the `WATCH_FOLDER_FILE` env var directly); the legacy `var/folder.sh` keeps working as a last-resort fallback, and an env var pointing at a missing file now logs a warning instead of being skipped silently
- `utils/translator.py` must NOT validate config at class body level — import-time crash when env vars missing
- `_batch_callback` receives `response.Result` objects (not plain dicts) — always use `result.data.get("media")`, never `result.get("new_file_path")`
- `base/video.py` compress command includes `-progress pipe:1 -nostats` — ffmpeg outputs machine-readable progress to stdout (unbuffered)
- **`media.title` must never include the extension** — `Media.path` is `dirname/title.ext`, so a title ending in `.mp4` produced `x.mp4.mp4`. A one-off migration stripped the extension from 242 stale rows on 2026-11-25; **do not re-run that UPDATE** — a file legitimately named `movie.mp4.mp4` (title `movie.mp4`, ext `mp4`) would be stripped a second time and lose its real name
- **Metadata preservation in compress (0.1.25)** — `base/video.py::compress` always passes `-map_metadata 0 -map_chapters 0`, maps streams explicitly (`0:V:0?` + decodable audio + text subtitles as mov_text for mp4 / copy for other containers + attached pics as copy) and drops bitmap subtitles / `mebx` data streams / attachments / extra non-attached video streams with a WARNING (`0:V:0?` maps the first non-attached video stream only). Stream planning runs before `self.resolution` is read so an audio+cover source (no main video) does not raise `ValueError`; it keeps its cover unmapped and warns `attached_pic:no-main-video`. `-filter:v:0`/`-r:v:0`/`-pix_fmt:v:0` MUST stay pinned to the main video stream: unfiltered `-vf` is attached to the copied cover stream and ffmpeg dies with `Filtering and streamcopy cannot be used together`. Output files also get the source mtime and, per platform, whitelisted xattrs via `utils/file.py::preserve_file_metadata` (called from `decorator.execute` and `adoption.settle`; adopted tasks bypass execute): macOS copies `kMDItemWhereFroms`/`_kMDItemUserTags`/`FinderInfo` (never `quarantine`/`dropbox`), Linux copies `user.xdg.*` (`origin.url`/`referrer.url`/`comment`/`tags`; silently skipped on filesystems without user xattr), Windows keeps mtime only (NTFS `Zone.Identifier` is a security marker like quarantine, deliberately not copied). Three measured ffmpeg 9.1 quirks live here: (1) `+use_metadata_tags` makes the mp4 muxer silently drop `attached_pic` — when a cover exists the code skips the flag and warns (mdta keys like `com.apple.quicktime.*` are then lost); (2) `-color_primaries`/`-color_trc` flags never reach libx265 VUI, so colour + PQ `master-display`/`max-cll` go through `-x265-params`; (3) macOS Python has no `os.getxattr`, hence `/usr/bin/xattr` via subprocess. `tests/test_compress_metadata.py`'s `real-ffmpeg` tests are `skipif`-guarded on the actual ffmpeg/ffprobe binaries (CI does not install ffmpeg, so a green CI does not exercise them); Dolby Vision / HDR10+ dynamic metadata is not preserved.
