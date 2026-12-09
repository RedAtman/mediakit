from concurrent.futures import Future
from functools import partial
import glob
import logging
import os
import signal
import threading
import time
from typing import Callable

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.polling import PollingObserver

from config import CONFIG
from folder import Folder, make_media
from src.config_file import Resolver, default_config_path, find_config_file, load_settings
from src.file.debounce import DebounceBuffer
from src.file.paths import collapse_nested, find_folder_file, parse_folder_file
from src.file.pid import daemon_pid_path, read_live_pid
from src.file.stability import FileStabilityTracker
from utils import exceptions, response
from utils.media import MEDIA_CATEGORIES, guess

from .callbacks import mark_compress_outcome
from .media import COMPRESS_OPTS
from .media import compress as media_compress

logger = logging.getLogger()

# 流没起来的目录改用轮询: 5s 与 DebounceBuffer 的 calm_period 对齐, 代价是每个这样的
# 目录一个轮询线程 + 每 5s 一次全树快照. 被轮询的通常只有 1-2 个 (实测 233 里 2 个),
# 而一个静默不被监视的目录代价更大.
POLLING_FALLBACK_SECONDS = 5.0


def _include_categories(media_type: str) -> list[str]:
    """把 --type 翻成事件入口可接受的 guess() 类别.

    不走 Folder.media_cls(): 'all'/'image' 在 MEDIA_CLASSES 里没有实现类,
    而这里只需要"这个扩展名该不该进管道"的粗筛, 末级 flush 仍由 MEDIA_CLS 定调.
    认不出的类型放过所有媒体类别 —— 闸门宁可漏不可误杀.
    """
    if media_type in MEDIA_CATEGORIES:
        # 'image' 在 MEDIA_CLASSES 里还没有实现类, 放行到 flush 阶段只会换来一条
        # WARNING (Folder 默认按 video 判) —— 这里只做粗筛, 不为它能不能处理背书
        return [media_type]
    return list(MEDIA_CATEGORIES)


def _processing_media_type(media_type: str) -> str:
    """--type -> 具体 MEDIA_CLS 的名字. 'all'/'image' 还没有实现类, 沿用旧行为按 video 判."""
    return media_type if media_type in ('video', 'audio') else 'video'


class _WatchEventHandler(FileSystemEventHandler):
    def __init__(
        self,
        debounce_buffer: DebounceBuffer,
        stability_tracker: FileStabilityTracker,
        categories_for: Callable[[str], list[str]] | None = None,
    ):
        self.debounce_buffer = debounce_buffer
        self.stability_tracker = stability_tracker
        # 同一轮 watch 里不同目录可以有不同的 --type, 所以类别是"按路径查"而不是整轮一个
        self._categories_for = categories_for or (lambda _path: list(MEDIA_CATEGORIES))

    def include_categories(self, path: str) -> list[str]:
        return list(self._categories_for(path))

    def dispatch(self, event):
        if event.is_directory:
            return
        if event.event_type not in ('created', 'modified', 'moved'):
            return
        if event.event_type == 'moved':
            path = event.dest_path
        else:
            path = event.src_path
        if '/_[' in path or '/.removed/' in path:
            return
        # 扩展名类别闸门: .DS_Store / ._xxx / --type 之外的扩展名在这里就出去.
        # 放行的话它们会先进 FileStabilityTracker (同步轮询阻塞 Observer 事件线程 ~3s),
        # 再进去抖缓冲, 直到 flush 阶段的类型判定才被拒.
        if guess(path) not in self._categories_for(path):
            return
        logger.info(f'File event detected: {event.event_type} {path}')
        if self.stability_tracker.wait_until_stable(path):
            self.debounce_buffer.add(path)


_thread_context = threading.local()


def _make_watched_task(scheduler, media, opts=None):
    """opts: 透传给 Video.compress 的参数 (resolution/fps), watch 模式下来自 CLI

    ponytail: 每次调用都重新解开 kwargs, 不做参数快照, 改 env 仍需重启 daemon
    """

    def task():
        _thread_context.current_path = media.path
        return scheduler(media, **(opts or {}))

    return task


def _media_row(md5: str):
    """任务键 (输入 md5) 对应的 media 行; 不存在返回 None."""
    from src.models._session import session
    from src.models.media import Base, Media

    with session(Base.metadata) as s:
        row = s.query(Media).filter(Media.md5 == md5).first()
        if row is not None:
            s.expunge(row)
        return row


class WatcherScheduler:
    # 未加载配置时的空 Resolver: 所有查询退回"整轮缺省", 行为与旧版一致.
    # 放在类上而不是 __init__, 是因为测试常用 object.__new__ 构造实例.
    _resolver: Resolver = Resolver()
    # config.toml 与旧的纯文本清单是两种解析器, mtime 轮询要分开处理
    _config_is_toml: bool = False
    # Video.compress 透传参数 (resolution/fps), 由 core() 按 CLI 覆盖; 默认空 = 全走 CONFIG 兜底
    _compress_opts: dict = {}
    # 只有真正跑起 core() 的进程才硬退 (见 _exit_now): 线程池是非 daemon 线程,
    # 正常返回会被 atexit 拖到编码结束. 直接调用 handler 的场景 (测试) 不该被带走.
    _hard_exit_allowed: bool = False

    @staticmethod
    def _normalize_path(path: str) -> str:
        try:
            return os.path.realpath(path)
        except (OSError, ValueError) as _:
            return os.path.abspath(path)

    def __init__(self):
        self._stop_event = threading.Event()
        self.observer: Observer | None = None
        # FSEvents 流创建失败时的兜底 observer (见 _recover_unwatched)
        self.fallback_observer: PollingObserver | None = None
        # 哪些目录的 watch 挂在兜底 observer 上 (path -> recursive): 卸载/重建时靠它选对
        # observer, 也靠它知道要重建哪些目录
        self._fallback_paths: dict[str, bool] = {}
        self.task_manager = None
        self._inflight_batch = threading.Event()
        self._flush_lock = threading.Lock()
        self._processing_files: set[str] = set()
        self._processing_lock = threading.Lock()

        # Dynamic config file watch state
        self._handler: _WatchEventHandler | None = None
        self._config_filepath: str | None = None
        self._config_mtime: float | None = None
        # TOML 里的 [watch] folders_file: 清单文件也要参与 mtime 轮询, 否则改清单
        # (最常见的日常操作) 要等重启才生效
        self._folders_file: str | None = None
        self._folders_mtime: float | None = None
        self._config_poll_interval: float = 5.0
        self._last_config_check: float = 0.0
        self._watched_paths: set[str] = set()
        self._path_to_watch: dict[str, object] = {}
        # Watcher parameter cache (set during core())
        self._recursive: bool = False
        self._media_type: str = 'video'
        self._max_workers: int = 1
        # self._action: str = 'compress'  # unused; kept for future extensibility

    def _batch_callback(self, future: Future):
        logger.debug('_batch_callback entered')
        try:
            result = future.result()
            logger.debug(
                '_batch_callback: future.result() type=%s, data=%s, result=%s',
                type(result).__name__,
                result.data if hasattr(result, 'data') else 'N/A',
                result,
            )
        except Exception as e:
            logger.warning('_batch_callback: future.result() raised %s: %s', type(e).__name__, e)
            current_path = getattr(_thread_context, 'current_path', None)
            if current_path is not None:
                _thread_context.current_path = None
            with self._processing_lock:
                if current_path is not None:
                    self._processing_files.discard(current_path)
            return
        if not hasattr(result, 'data') or result.data is None:
            logger.debug('_batch_callback: result.data is None or missing, early return')
            current_path = getattr(_thread_context, 'current_path', None)
            if current_path is not None:
                _thread_context.current_path = None
            with self._processing_lock:
                if current_path is not None:
                    self._processing_files.discard(current_path)
            return
        media = result.data.get('media')
        if media is None:
            logger.error('_batch_callback: result.data.get("media") returned None, data=%s', result.data)
            current_path = getattr(_thread_context, 'current_path', None)
            if current_path is not None:
                _thread_context.current_path = None
            with self._processing_lock:
                if current_path is not None:
                    self._processing_files.discard(current_path)
            return
        # Always cleanup thread-local and processing set
        current_path = getattr(_thread_context, 'current_path', None)
        if current_path is not None:
            _thread_context.current_path = None
        with self._processing_lock:
            if current_path is not None:
                self._processing_files.discard(current_path)
            if hasattr(media, 'path'):
                normalized_media_path = self._normalize_path(media.path)
                if normalized_media_path != current_path:
                    self._processing_files.discard(normalized_media_path)
        mark_compress_outcome(result)

    def _ensure_single_instance(self):
        """已有 daemon 存活就拒绝启动.

        单实例保护原先只存在于 watcher_.sh 的 pgrep 里; 脚本删掉后必须由应用自己守:
        两个 daemon 同时盯同一批目录会把同一份文件压两遍.
        """
        live = read_live_pid(daemon_pid_path())
        if live is not None:
            raise SystemExit(f'watch daemon already running (PID {live}); run `mediakit stop` first')

    def _write_pid_file(self):
        pid_path = daemon_pid_path()
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            # O_EXCL: 早先的 liveness 检查与写入之间仍有窗口, 两个进程可能同时通过检查
            fd = os.open(pid_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            live = read_live_pid(pid_path)
            if live is not None:
                raise SystemExit(f'watch daemon already running (PID {live}); run `mediakit stop` first') from None
            pid_path.unlink(missing_ok=True)  # 陈旧文件: 重来一次
            try:
                fd = os.open(pid_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                # 极端竞态: 另一进程在同一瞬间抢到了; 不要带着 traceback 崩
                raise SystemExit('watch daemon is starting up concurrently; retry in a moment') from None
        with os.fdopen(fd, 'w') as handle:
            handle.write(str(os.getpid()))
        logger.info('PID file written to %s', pid_path)

    @staticmethod
    def _cleanup_pid_file():
        pid_path = daemon_pid_path()
        try:
            owner = int(pid_path.read_text().strip())
        except OSError, ValueError:
            return
        if owner != os.getpid():
            # 只删自己写的那个: 否则任何走到清理的进程都会删掉别人的 pid 文件
            logger.warning('PID file belongs to PID %d; leaving it alone: %s', owner, pid_path)
            return
        pid_path.unlink(missing_ok=True)
        logger.info('PID file cleaned up: %s', pid_path)

    @staticmethod
    def _cpu_coordinator():
        """进程内唯一的 CPU 节流协调器 (懒建, 归 folder 所有).

        folder 在模块底部导入 watcher, 所以这两个模块只能函数内互导 —— 把这段
        导入收在一处, 建/关两条路径复用同一入口.
        """
        from src.schedulers.folder import coordinator  # noqa: PLC0415 — 避免循环导入

        return coordinator()

    def _setup_cpu_throttling(self, cpu_limit: int | None):
        if isinstance(cpu_limit, str) and cpu_limit.isdigit():
            cpu_limit = int(cpu_limit)
        # 同上: watch 模式也必须先把协调器建出来, 否则 /tmp/mediakit_cpu_* 没人扫
        coord = self._cpu_coordinator()
        if isinstance(cpu_limit, int) and cpu_limit > 0:
            coord.set_manual_override(cpu_limit)

    def _flush_callback(self, paths: list[str], media_type: str, max_workers: int):
        with self._flush_lock:
            self._inflight_batch.set()
            try:
                with self._processing_lock:
                    normalized = [self._normalize_path(p) for p in paths]
                    new_paths = [p for p in normalized if p not in self._processing_files]
                    self._processing_files.update(new_paths)

                if not new_paths:
                    return

                try:
                    tasks = []
                    for path in new_paths:
                        try:
                            # 'image'/'all' 没有对应的 MEDIA_CLASSES 实现, 与旧行为一致按 video 判定
                            folder = Folder(
                                os.path.dirname(path),
                                _processing_media_type(self._resolver.media_type_for(path, media_type)),
                            )
                            media = folder.MEDIA_CLS(path)
                        except exceptions.NotMediaException:
                            with self._processing_lock:
                                self._processing_files.discard(self._normalize_path(path))
                            logger.warning('Ignoring non-media file during watch: %s', path)
                            continue
                        except Exception as err:
                            # 目录在事件与 flush 之间消失 (Folder 构造失败) 也不能连累同批文件
                            with self._processing_lock:
                                self._processing_files.discard(self._normalize_path(path))
                            logger.warning('Cannot build media, skipping for now: %s (%s)', path, err)
                            continue
                        try:
                            # 扩展名只能粗筛 (._foo.mp4 借了 .mp4 的扩展名); 真正的判定是 ffprobe.
                            # metadata 是 cached_property: 这里探到的结果会被后续 compress 复用,
                            # 不多花一个进程; 探不到就不建任务, 免得白跑一趟再记 failed.
                            media.metadata
                        except exceptions.NotMediaException as err:
                            with self._processing_lock:
                                self._processing_files.discard(self._normalize_path(path))
                            # 同上: 级别与原因由 get_metadata 打过了, 这里只留 trace
                            logger.debug('Not processable media, skipping task: %s (%s)', path, err.msg)
                            continue
                        except Exception as err:
                            # 探测报的其他异常 (如 ffprobe 输出解析不出) 不能连累同批文件:
                            # 跳过这一条, 它保持未处理状态, 下一轮还能再试
                            with self._processing_lock:
                                self._processing_files.discard(self._normalize_path(path))
                            logger.warning('Probe failed, skipping for now: %s (%s)', path, err)
                            continue
                        # 逐目录参数: media_type 决定用哪个 MEDIA_CLS, opts 覆盖 resolution/fps
                        tasks.append(
                            _make_watched_task(
                                media_compress.core, media, self._resolver.compress_opts_for(path, self._compress_opts)
                            )
                        )
                    if tasks:
                        Folder.run___(tasks=tasks, max_workers=max_workers, callback_list=[self._batch_callback])
                finally:
                    with self._processing_lock:
                        for path in new_paths:
                            self._processing_files.discard(self._normalize_path(path))
            finally:
                self._inflight_batch.clear()

    def _retire_observer(self):
        """换新 observer 之前必须先停掉旧的.

        不 stop 的话它的 emitter 线程 / kqueue / 目录 fd 会永久留着 (每次热重载漏一份),
        而且它仍在派发同一批事件 —— 同一个文件会被重复入队.

        只能在主循环里调用 (core() 或 _check_config_file_changes): join() 若发生在
        observer 自己的 emitter 线程上会自等.
        """
        old = self.observer
        # 兑底 observer 也要停: 它里面是流没起来的那些目录, 不停就会和旧的 emitter 一样
        # 留着线程 / fd, 而且热重载之后同一批目录会被重复入队
        fallback, self.fallback_observer = self.fallback_observer, None
        self._fallback_paths.clear()
        if fallback is not None:
            try:
                fallback.stop()
                fallback.join(timeout=5)
            except Exception:  # noqa: BLE001 — 回收失败也不该阻止新 watcher 起来
                logger.exception('Failed to stop the fallback observer')
        if old is None:
            return
        try:
            old.stop()
            old.join(timeout=5)
        except Exception:  # noqa: BLE001 — 回收失败也不该阻止新 watcher 起来
            logger.exception('Failed to stop the previous observer')
        finally:
            self.observer = None

    def _setup_observer(self, path: str, recursive: bool, media_type: str, max_workers: int):
        buffer = DebounceBuffer(
            calm_period=5.0,
            max_flush_interval=60.0,
            callback=partial(self._flush_callback, media_type=media_type, max_workers=max_workers),
        )
        tracker = FileStabilityTracker(sample_interval=1.0, stable_samples=3, timeout=30.0)
        handler = _WatchEventHandler(
            buffer,
            tracker,
            lambda event_path: _include_categories(self._resolver.media_type_for(event_path, media_type)),
        )
        self._handler = handler

        self._retire_observer()
        self.observer = Observer()
        self._path_to_watch.clear()  # 与 _setup_multi_observer 对称: 不留下指向旧 observer 的句柄
        watch = self.observer.schedule(handler, path, recursive=recursive)
        self._path_to_watch[path] = watch
        self.observer.start()
        self._recover_unwatched(handler)
        logger.info('Watching folder: %s (recursive=%s)', path, recursive)

    def _adopt_previous_tasks(self):
        """接手上一个 daemon 留下的编码: 死的当场结账, 活的重新挂上节流并盯着它.

        这些文件是脱手跑的 (进度写文件, 不依赖管道), 所以 done 之前 daemon 退出并不会
        打断它们 —— 但没人结账, media 行会永远停在中间状态.
        """
        from src.schedulers.folder import coordinator
        from src.tasks import adoption

        adopted = adoption.adopt_previous_tasks(lambda pid: coordinator().attach(pid), self._monitor_for_adopted)
        if adopted:
            logger.info('Adopted %d running task(s) from the previous session', adopted)

    def _monitor_for_adopted(self, task):
        """给收养的任务重建进度管道 (与自己的任务走同一套 tqdm/DB 进度).

        这里**不构造 BaseMedia**: 它的 __init__ 会整文件算 md5, 而 GB 级输入算一遍
        要几十秒到几分钟 (三个并发 md5 + 三个 ffmpeg 读同一批文件, 实测 40~172s),
        期间 DB 的 compress 值一直冻着. 收养只需要两样东西, 都能便宜拿到:
        - 总帧数: probe_frames() 读容器元数据, 毫秒级;
        - media 行: 任务键就是 md5, 直接查库.
        """
        from base.video import probe_frames
        from src.progress import MediaStateProgress
        from utils.command import ProgressMonitor
        from utils.process.parser import FfmpegCurrentFrameStdoutParser
        from utils.progress import TqdmProgress

        media = _media_row(task.key)
        if media is None:
            return None
        frames = probe_frames(task.input_path) or 10000000
        return ProgressMonitor(
            FfmpegCurrentFrameStdoutParser,
            [TqdmProgress(total=frames, title=task.input_path), MediaStateProgress(total=frames, model=media)],
        )

    def _watch_root_of(self, path: str) -> str | None:
        """输入文件属于哪个被监视的根目录 (最长前缀, 与 resolver 同口径)."""
        normalized = self._normalize_path(path)
        matches = [root for root in self._watched_paths if self._is_under(normalized, root)]
        return max(matches, key=len) if matches else None

    @classmethod
    def _is_under(cls, normalized_path: str, root: str) -> bool:
        normalized_root = cls._normalize_path(root)
        return normalized_path == normalized_root or normalized_path.startswith(normalized_root.rstrip('/') + '/')

    @staticmethod
    def _running_keys() -> set[str]:
        """正在跑的输入集合 (二次编码闸门): 一次查询, 而不是每条 media 查一遍."""
        from src.tasks import running

        return running.live_keys()

    def _feed_existing(self, path: str, media_type: str, max_workers: int):
        folder = Folder(path, media_type)
        folder.scan_media()
        query = folder.get_query_statement('QUERY_UNPROCESSED')
        result = folder.query(query)
        assert isinstance(result, response.Result)
        if result == 0 and result.data:
            running_keys = self._running_keys()
            with self._processing_lock:
                medias = []
                for m in result.data:
                    if m.md5 in running_keys:
                        # 上一个 daemon 留下的同名编码还活着: 再起一个会把同一个输入
                        # 压两遍, 产出物互相覆盖. 收养线程负责给它结账.
                        logger.info('Skipping %s: already running under another process', m.path)
                        continue
                    normalized = self._normalize_path(m.path)
                    if normalized not in self._processing_files:
                        medias.append(m)
                        self._processing_files.add(normalized)
            if not medias:
                return
            try:
                scheduler = media_compress.core
                tasks = []
                for m in medias:
                    # Fallback: if Media.path doesn't exist on disk, try glob with
                    # any extension. Handles legacy rows where the file was moved/renamed.
                    candidate = m.path
                    media = make_media(folder, candidate) if os.path.isfile(candidate) else None
                    if media is None:
                        # glob.escape protects against titles with [] and other regex-active chars
                        matches = glob.glob(f'{glob.escape(m.dirname)}/{glob.escape(m.title)}.*')
                        for match in matches:
                            if os.path.isfile(match):
                                media = make_media(folder, match)
                                if media is not None:
                                    break
                    if media is not None:
                        tasks.append(_make_watched_task(scheduler, media, self._compress_opts))
                Folder.run___(tasks=tasks, max_workers=max_workers, callback_list=[self._batch_callback])
            except Exception as exc:
                logger.error('Failed to process existing media: %s: %s', type(exc).__name__, exc)
                raise
            finally:
                with self._processing_lock:
                    for m in medias:
                        self._processing_files.discard(self._normalize_path(m.path))

    @staticmethod
    def _mtime_of(path: str | None) -> float | None:
        if not path:
            return None
        try:
            return os.path.getmtime(path)
        except OSError:
            return None

    def _check_config_file_changes(self):
        """Poll the config file (and its [watch] folders_file) and reconcile watches."""
        if not self._config_filepath:
            logger.debug('Config monitoring: _config_filepath is None, skipping')
            return

        if not os.path.isfile(self._config_filepath):
            logger.info('Config file missing (was it deleted?): %s', self._config_filepath)
            return

        try:
            current_mtime = os.path.getmtime(self._config_filepath)
        except OSError:
            logger.warning('Failed to read mtime for config file: %s', self._config_filepath)
            return

        folders_mtime = self._mtime_of(self._folders_file)
        if current_mtime == self._config_mtime and folders_mtime == self._folders_mtime:
            logger.debug('Config monitoring: mtime unchanged (%s), skipping', self._config_mtime)
            return

        logger.info(
            'Config monitoring: mtime changed (config %s -> %s, folders %s -> %s)',
            self._config_mtime,
            current_mtime,
            self._folders_mtime,
            folders_mtime,
        )

        try:
            if self._config_is_toml:
                # 改了 TOML: 重新加载, 同时刷新 resolver, 让 resolution/fps 的改动对新事件生效.
                # recursive 的改动要重新 schedule, 属于重启才生效的项 (见 README).
                settings = load_settings(self._config_filepath)
                self._resolver = settings.resolver()
                raw_paths = self._resolver.paths()
            else:
                raw_paths = parse_folder_file(self._config_filepath)
        except Exception as exc:
            logger.warning('Failed to parse config file %s: %s. Keeping current watches.', self._config_filepath, exc)
            return

        new_valid = {p for p in raw_paths if os.path.isdir(p)}
        for p in raw_paths:
            if p not in new_valid:
                logger.warning('New config path does not exist, skipping: %s', p)

        old = self._watched_paths
        to_remove = old - new_valid
        to_add = new_valid - old

        if not to_remove and not to_add:
            logger.debug(
                'Config monitoring: mtime changed but no path diff (file content same), updating mtime tracking only'
            )
            self._config_mtime = current_mtime
            self._folders_mtime = folders_mtime
            self._folders_mtime = folders_mtime
            return

        logger.info('Config monitoring: applying change: remove=%s, add=%s', to_remove, to_add)

        if self.observer is None:
            # No observer at startup means no path was valid at startup. If any
            # are now valid, install the observer and feed them. Otherwise just
            # sync state.
            if to_add:
                logger.info(
                    'Config monitoring: observer was not initialized at startup; installing now for %d new path(s)',
                    len(to_add),
                )
                self._setup_multi_observer(sorted(to_add), self._recursive, self._media_type, self._max_workers)
                for path in to_add:
                    self._feed_existing(path, self._media_type, self._max_workers)
            else:
                logger.info('Config monitoring: observer not initialized and no new valid paths; nothing to do')
            for path in to_remove:
                self._path_to_watch.pop(path, None)
                self._watched_paths.discard(path)
            self._watched_paths.update(to_add)
            self._config_mtime = current_mtime
            self._folders_mtime = folders_mtime
            return

        for path in to_remove:
            if path in self._path_to_watch:
                self._unschedule(path)
                self._watched_paths.discard(path)
                logger.info('Stopped watching (removed from config): %s', path)

        for path in to_add:
            if not os.path.isdir(path):
                logger.warning('Cannot watch new config path (not a directory): %s', path)
                continue
            path_recursive = self._resolver.recursive_for(path, self._recursive)
            watch = self.observer.schedule(self._handler, path, recursive=path_recursive)
            self._path_to_watch[path] = watch
            self._watched_paths.add(path)
            logger.info('Started watching (added from config): %s (recursive=%s)', path, path_recursive)
            self._feed_existing(
                path, _processing_media_type(self._resolver.media_type_for(path, self._media_type)), self._max_workers
            )

        if to_add:
            # 新增的目录同样会遇上"流建不起来" (同样不会抛错), 不在启动路径上也要检查
            self._recover_unwatched(self._handler)

        self._config_mtime = current_mtime
        self._folders_mtime = folders_mtime

    def _run_event_loop(self):
        while not self._stop_event.is_set():
            if self.observer and not self.observer.is_alive():
                logger.warning('Observer died, restarting...')
                self.observer.start()
            if self.fallback_observer and not self.fallback_observer.is_alive():
                # 它现在是那几个目录的唯一监视者, 静默死掉 = 它们又回到没人看的状态
                logger.warning('Polling fallback observer died, rebuilding %d folder(s)', len(self._fallback_paths))
                self._rebuild_fallback(self._handler)
            elif self.fallback_observer:
                # 调度线程活着不等于每个目录都在被轮询: PollingEmitter 会因一次快照
                # OSError 自己 stop(), observer 看上去仍然健康
                self._recover_pollers(self._handler)
            now = time.time()
            if now - self._last_config_check >= self._config_poll_interval:
                self._check_config_file_changes()
                self._last_config_check = now
            time.sleep(1)

    def _signal_handler(self, signum, frame):
        """SIGTERM/SIGINT: 脱手退出 —— 不等在飞批次, 也不杀子进程.

        ffmpeg 已经脱手运行 (进度写文件 + `start_new_session`) 并在 running_task 里
        登记过, 所以本进程退出不再影响它, 下一次启动会收养. 旧实现在这里无限等批次、
        或宽限期后 SIGKILL, 两种都会打断正在编码的文件.
        """
        logger.info(f'Received signal {signum}, detaching and shutting down...')
        self._stop_event.set()
        if self.observer:
            self.observer.stop()
        if self.fallback_observer:
            self.fallback_observer.stop()
        # 先解冻: 节流器存在的意义是拖慢子进程, 而它们要活到下一个 daemon 接手
        self._shutdown_cpu_throttling()
        self._cleanup_pid_file()
        if self._hard_exit_allowed:
            self._exit_now()

    @staticmethod
    def _exit_now():
        """不走解释器的 atexit: 线程池是非 daemon 线程, 正常退出会一直等到编码结束.

        这正是 "stop 之后旧 daemon 还赖着 -> 单实例守卫挡住新版本" 的根因.
        """
        logging.shutdown()
        os._exit(0)

    @classmethod
    def _shutdown_cpu_throttling(cls):
        """释放 CPU 节流, 让被 SIGSTOP 的子进程能继续跑完/退出.

        之前这里写的是 `self.task_manager.stop()`, 而 `task_manager` 从未被赋值
        (恒为 None), `TaskManager` 上也没有 `stop()` —— 等于关闭时什么都没做:
        线程池的非 daemon 线程会把进程钉到编码结束, `stop` 只能等超时后强杀.
        """
        try:
            cls._cpu_coordinator().shutdown()
        except Exception:  # noqa: BLE001 — 关闭路径不该因为节流子系统再抛一次
            logger.exception('Failed to shut down CPU throttling')

    def _setup_multi_observer(self, paths: list[str], recursive: bool, media_type: str, max_workers: int):
        buffer = DebounceBuffer(
            calm_period=5.0,
            max_flush_interval=60.0,
            callback=partial(self._flush_callback, media_type=media_type, max_workers=max_workers),
        )
        tracker = FileStabilityTracker(sample_interval=1.0, stable_samples=3, timeout=30.0)
        handler = _WatchEventHandler(
            buffer,
            tracker,
            lambda event_path: _include_categories(self._resolver.media_type_for(event_path, media_type)),
        )
        self._handler = handler

        # New Observer + clear stale state so the dict matches what this Observer
        # actually schedules (callers may pass a subset when adding late paths).
        self._retire_observer()
        self.observer = Observer()
        self._path_to_watch.clear()
        for path in paths:
            path_recursive = self._resolver.recursive_for(path, recursive)
            watch = self.observer.schedule(handler, path, recursive=path_recursive)
            self._path_to_watch[path] = watch
        self.observer.start()
        self._recover_unwatched(handler)
        logger.info('Watching %d folders (recursive default=%s)', len(paths), recursive)

    # FSEvents 每个目录一条流, 启动时批量创建偶尔会失败 (实测 233 个里死了 2 个):
    # watchdog 只打一句 "Cannot start fsevents stream" 而**不带路径**, 也没人重试, 那几个
    # 目录到下次重启前都静默不被监视. 线程刚起时 is_alive() 还是 True, 所以必须等
    # 创建落定后再看.
    _EMITTER_SETTLE_SECONDS = 2.0

    def _emitter_map(self, observer):
        """watchdog 的私有 emitter 映射 (watch -> emitter); 拿不到时返回 None.

        版本变化或测试里的假 observer 都可能没有这个结构: 那样就退回来原来的行为,
        不能因为一个覆盖率保障把启动带崩.
        """
        emitters = getattr(observer, '_emitter_for_watch', None)
        return emitters if isinstance(emitters, dict) else None

    def _dropped_watches(self) -> dict[str, bool]:
        """归我们管、且 FSEvents 流已经死掉的目录 -> recursive."""
        emitters = self._emitter_map(self.observer)
        if emitters is None:
            return {}
        # 死掉的 watch 会一直留在 watchdog 的内部映射里. 不过滤的话: 已交给兜底的目录
        # 会被反复重新调度 (轮询 watch 还会被拔掉再插上), 而从配置里删掉的目录会被
        # 重新挂回轮询——然后因为 _watched_paths 里没有它, 再也删不掉.
        return {
            watch.path: watch.is_recursive
            for watch, emitter in emitters.items()
            if not emitter.is_alive() and watch.path in self._path_to_watch and watch.path not in self._fallback_paths
        }

    def _unschedule(self, path: str) -> None:
        """摘掉一个目录的 watch.

        恢复逻辑会把流没起来的目录挂到兜底 observer 上, 所以 _path_to_watch 里的
        watch 不再全属 self.observer. 对错的 observer 调 unschedule() 的代价是:
        要么静默不生效 (目录被"移除"了却还在监视), 要么 watchdog 抛 KeyError
        把事件循环带走.
        """
        watch = self._path_to_watch.pop(path, None)
        on_fallback = self._fallback_paths.pop(path, None) is not None
        if watch is None:
            return
        owners = (self.fallback_observer, self.observer) if on_fallback else (self.observer, self.fallback_observer)
        for owner in owners:
            if owner is None:
                continue
            try:
                owner.unschedule(watch)
                return
            except KeyError:
                continue
        # 两个 observer 都不认这个 watch: 不能静默——调用方接着会打 "Stopped watching"
        logger.warning('watch for %s was registered on neither observer', path)

    def _recover_unwatched(self, handler):
        """把流没起来的目录救回来: 先重排一次, 仍失败就降级成轮询.

        覆盖率优先于机制统一 —— 一个静默不被监视的目录比多几个轮询线程糟得多.
        """
        if self._emitter_map(self.observer) is None:
            return
        time.sleep(self._EMITTER_SETTLE_SECONDS)
        dropped = self._dropped_watches()
        if not dropped:
            return

        failed = dict(dropped)
        for path, recursive in dropped.items():
            logger.warning('FSEvents stream for %s did not start; rescheduling it', path)
            try:
                # 失效的 watch 还留在 watchdog 的内部映射里, 不先 unschedule 就不会新建 emitter
                self._unschedule(path)
                self._path_to_watch[path] = self.observer.schedule(handler, path, recursive=recursive)
                failed.pop(path, None)
            except Exception:  # noqa: BLE001 — 单个目录失败不该拖垮整个 watcher
                logger.exception('Cannot reschedule %s', path)

        if failed != dropped:
            time.sleep(self._EMITTER_SETTLE_SECONDS)
            # 重排后还死的加回来 (重排抛错的已经不在 observer 里, 以 failed 里的为准)
            failed.update({path: dropped[path] for path in self._dropped_watches() if path in dropped})
        if not failed:
            logger.info('Recovered %d FSEvents stream(s)', len(dropped))
            return

        polled = self._poll_instead(failed, handler)
        if polled:
            logger.error(
                '%d of %d folder(s) have no FSEvents stream; polling them every %ss instead '
                '(coverage over mechanism): %s',
                len(polled),
                len(failed),
                POLLING_FALLBACK_SECONDS,
                sorted(polled),
            )

    def _poll_instead(self, paths: dict[str, bool], handler) -> list[str]:
        """把这些目录挂到兜底 observer 上, 返回真正挂上的目录.

        复用已存在的兜底 observer: 重绑 self.fallback_observer 会让上一个的线程失去句柄
        (再也没人能 stop 它们). 句柄只在 start() 成功后才留下 —— 否则下一次调用会跳过
        start(), emitter 永远不会起来.
        """
        if self.fallback_observer is None:
            try:
                observer = PollingObserver(timeout=POLLING_FALLBACK_SECONDS)
                observer.start()
                self.fallback_observer = observer
            except Exception:  # noqa: BLE001 — 兜底本身失败只能记下来, 不能再拖垮启动
                logger.exception('Cannot start the polling observer for %s', sorted(paths))
                return []
        polled = []
        for path, recursive in paths.items():
            try:
                self._path_to_watch[path] = self.fallback_observer.schedule(handler, path, recursive=recursive)
                self._fallback_paths[path] = recursive
                polled.append(path)
            except Exception:  # noqa: BLE001 — 单个目录失败不该拖垮其它目录
                logger.exception('Cannot poll %s; it stays unwatched', path)
        return polled

    def _recover_pollers(self, handler) -> None:
        """兜底 observer 的调度线程活着, 但它下面某个目录的轮询线程可能已经自己停了.

        watchdog 的 PollingEmitter 碰到快照 OSError (挂载点消失 / 权限抖动) 会 queue 一个
        DirDeletedEvent 然后自己 stop(): observer 还活着, 那个目录却再没人看.
        """
        emitters = self._emitter_map(self.fallback_observer)
        if emitters is None:
            return
        dead = {watch.path: watch.is_recursive for watch, emitter in emitters.items() if not emitter.is_alive()}
        if not dead:
            return
        logger.warning('Polling stopped for %d folder(s); re-scheduling: %s', len(dead), sorted(dead))
        for path, recursive in dead.items():
            self._unschedule(path)
            self._poll_instead({path: recursive}, handler)

    def _rebuild_fallback(self, handler) -> None:
        """兜底 observer 自己死了: 重建它.

        它现在是那几个目录的**唯一**监视者, 静默死掉就是把它们变回"没人看"的状态.
        """
        old, self.fallback_observer = self.fallback_observer, None
        if old is not None:
            # 和 _retire_observer 一样要 stop+join: 否则每个轮询线程都留在后台,
            # 每 5s 拍一次全树快照, 而 _signal_handler 再也摸不到它们
            try:
                old.stop()
                old.join(timeout=5)
            except Exception:  # noqa: BLE001 — 回收失败不该阻止重建
                logger.exception('Failed to stop the dead fallback observer')
        paths = dict(self._fallback_paths)
        self._fallback_paths.clear()
        if not paths:
            return
        polled = self._poll_instead(paths, handler)
        if len(polled) < len(paths):
            # 没挂上的目录只能靠日志了 (ERROR 带目录名); 不复原名单, 否则每秒循环会重试刷日志
            logger.error('Could not rebuild polling for: %s', sorted(set(paths) - set(polled)))

    def _resolve_config_paths(self, configured: list[str], recursive: bool):
        """config.toml 声明的目录: 过滤不存在项, 只对 recursive 的子树折叠嵌套.

        非递归时每个目录是独立身份, 不能折叠 (见 AGENTS.md 的 watcher 不变量).
        """
        valid_paths = [p for p in configured if os.path.isdir(p)]
        missing = [p for p in configured if p not in valid_paths]
        if missing:
            logger.warning('%d of %d configured folders do not exist: %s', len(missing), len(configured), missing[:5])

        recursive_paths = [p for p in valid_paths if self._resolver.recursive_for(p, recursive)]
        if recursive_paths:
            collapsed = collapse_nested(recursive_paths)
            if len(collapsed) != len(recursive_paths):
                logger.info('Recursive watch: collapsed %d nested path(s)', len(recursive_paths) - len(collapsed))
            valid_paths = [p for p in valid_paths if p not in recursive_paths] + collapsed
        return configured, valid_paths

    @staticmethod
    def _resolve_watch_paths(folder_path: str, folder_file: str | None, recursive: bool):
        """Resolve --folder-file / -f DIR / the default folder list into watch paths.

        Returns (raw_paths as configured, existing paths to watch, the config file
        being monitored or None). Kept out of core() because core() is the run loop
        orchestrator and this is pure input resolution.
        """
        config_filepath: str | None = None
        if folder_file is not None:
            raw_paths = parse_folder_file(folder_file)
            config_filepath = folder_file
        elif folder_path == CONFIG.MEDIA_FILE_FOLDER:
            watch_file = find_folder_file()
            if watch_file:
                logger.debug('Using watch folder file: %s', watch_file)
                raw_paths = parse_folder_file(watch_file)
                config_filepath = watch_file
            else:
                logger.warning('No folder list found from cwd (%s); nothing configured via -f either.', os.getcwd())
                # 以前这里回落成 [folder_path] (MEDIA_FILE_FOLDER 默认 'samples') ——
                # 不报错、去盯一个相对路径, 用户完全看不出自己没配东西. 现在交给 core() 硬失败.
                raw_paths = []
        else:
            # 单个 -f DIR 模式, 没有配置文件可监控
            raw_paths = [folder_path]

        valid_paths = [p for p in raw_paths if os.path.isdir(p)]
        for p in raw_paths:
            if p not in valid_paths:
                logger.warning('Folder path does not exist, skipping: %s', p)

        # 递归 watch 下子目录已被父目录覆盖, 多一条就多一个 emitter 线程与 FSEvents 流
        if recursive:
            collapsed = collapse_nested(valid_paths)
            if len(collapsed) != len(valid_paths):
                logger.info('Recursive watch: collapsed %d nested path(s)', len(valid_paths) - len(collapsed))
            valid_paths = collapsed

        return raw_paths, valid_paths, config_filepath

    def core(self, **kwargs):
        folder_path = kwargs.get('folder', CONFIG.MEDIA_FILE_FOLDER)
        folder_file = kwargs.get('folder_file', None)
        config_path = kwargs.get('config', None)
        media_type = kwargs.get('type', 'video')
        max_workers = kwargs.get('max_workers', CONFIG.MAX_WORKERS)
        # action = kwargs.get('action', 'compress')  # unused; kept for future extensibility
        recursive = kwargs.get('recursive', False)
        no_scan_existing = kwargs.get('no_scan_existing', False)

        self._ensure_single_instance()

        # 配置非法就让进程 Failed fast: 静默忽略一个写错的 key 比拒绝启动更糟
        settings = load_settings(config_path)
        self._resolver = settings.resolver()
        # CLI -c 优先于 config 里的 watch.cpu_limit 优先于环境/CONFIG
        cpu_limit = kwargs.get('cpu_limit') or settings.watch.cpu_limit

        self._setup_cpu_throttling(cpu_limit)

        if not self._resolver.paths() and find_config_file(config_path) is not None:
            logger.warning(
                'Config file declares no [[watch.folders]]; falling back to --folder-file/-f. '
                'Add folders there, or delete the file to silence this.'
            )
        if self._resolver.paths():
            if folder_file:
                logger.warning('--config wins over --folder-file (%s ignored for the watch set)', folder_file)
            elif folder_path != CONFIG.MEDIA_FILE_FOLDER:
                # 显式 -f 被静默忽略会让人以为在盯自己的目录 (实测踩过): 说清楚
                logger.warning('-f %s is ignored because the config file declares folders', folder_path)
            config_filepath = str(find_config_file(config_path) or '')
            self._config_is_toml = True
            listed = self._resolver.settings.watch.folders_file
            self._folders_file = os.path.normpath(os.path.expanduser(listed)) if listed else None
            self._folders_mtime = self._mtime_of(self._folders_file)
            raw_paths, valid_paths = self._resolve_config_paths(self._resolver.paths(), recursive)
        else:
            # 同一进程内二次 core() 时, 上一次的 TOML 标志必须清掉, 否则热重载会拿纯文本
            # 清单去 TOML 解析
            self._config_is_toml = False
            self._folders_file = None
            self._folders_mtime = None
            raw_paths, valid_paths, config_filepath = self._resolve_watch_paths(folder_path, folder_file, recursive)

        # --- State initialization for dynamic config monitoring ---
        self._watched_paths = set(valid_paths)
        self._media_type = media_type
        self._max_workers = max_workers
        # 只白名单透传 Video.compress 认的参数, watch 模式下 CLI 显式指定时以 CLI 为准
        self._compress_opts = {key: kwargs[key] for key in COMPRESS_OPTS if kwargs.get(key) is not None}
        # self._action = action  # unused; kept for future extensibility
        self._recursive = recursive
        self._config_filepath = config_filepath
        # Initialize mtime if config file exists
        if self._config_filepath and os.path.isfile(self._config_filepath):
            self._config_mtime = os.path.getmtime(self._config_filepath)
            logger.info(
                'Config monitoring: active (file=%s, mtime=%s, poll=%ss)',
                self._config_filepath,
                self._config_mtime,
                self._config_poll_interval,
            )
        else:
            logger.info(
                'Config monitoring: inactive (config file not found at %s)',
                self._config_filepath if self._config_filepath else 'N/A',
            )
        # --- END state initialization ---

        if not valid_paths:
            # 空目录集合不是"没事可做", 是配置错了: 跑一个什么都不盯的守护进程最误导人
            existing = find_config_file(config_path)
            hint = (
                f'{existing} declares no [[watch.folders]] — add one, or set [watch] folders_file'
                if existing
                else f'create {default_config_path()} (e.g. `mediakit --init-config`)'
            )
            raise SystemExit(
                'nothing to watch: no media folders configured.\n'
                f'  {hint}, or\n'
                '  pass --folder-file FILE (one path per line), or\n'
                '  pass -f DIR'
            )

        # 信号先装: backlog 压缩可能持续数小时, 期间 `mediakit stop` 必须能生效
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

        # ★ 先占位再干长活: pid 文件从这一刻起对 `stop` 和单实例守卫可见.
        # 之前写在 backlog 之后, 于是积压压缩期间 stop 说"没有守护进程"、第二个
        # 实例也照常启动, 两个 daemon 会把同一批文件压进同一个输出目录.
        self._hard_exit_allowed = True
        self._adopt_previous_tasks()
        self._write_pid_file()
        try:
            if not no_scan_existing:
                logger.info('Scanning existing media files...')
                for p in valid_paths:
                    if self._stop_event.is_set():
                        # 目录边界是安全的退出点: 当前目录的文件都已处理完
                        logger.info('Stop requested during the startup backlog; stopping before %s', p)
                        break
                    self._feed_existing(
                        p, _processing_media_type(self._resolver.media_type_for(p, media_type)), max_workers
                    )

            if not self._stop_event.is_set():
                if len(valid_paths) == 1:
                    self._setup_observer(
                        valid_paths[0], self._resolver.recursive_for(valid_paths[0], recursive), media_type, max_workers
                    )
                else:
                    self._setup_multi_observer(valid_paths, recursive, media_type, max_workers)
                logger.info('Watch is running. Waiting for file changes...')
                self._run_event_loop()
        finally:
            self._cleanup_pid_file()

        logger.info('Watch session ended.')
