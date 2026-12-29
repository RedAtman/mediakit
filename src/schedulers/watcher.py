from collections.abc import Iterable
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
import glob
import logging
import os
import signal
import threading
import time
from typing import Any, Callable

from watchdog.events import FileSystemEventHandler

from config import CONFIG
from folder import Folder, make_media
from src.config_file import Resolver, default_config_path, find_config_file, load_settings
from src.file.debounce import DebounceBuffer
from src.file.paths import collapse_nested, find_folder_file, parse_folder_file
from src.file.pid import daemon_pid_path, read_live_pid
from src.file.stability import FileStabilityTracker
from utils import exceptions
from utils.media import MEDIA_CATEGORIES, guess

from .callbacks import mark_compress_outcome
from .media import COMPRESS_OPTS
from .media import compress as media_compress
from .watch_backend import Backend, WatchdogBackend, create_watch_backend

logger = logging.getLogger()

# 兜底轮询的间隔: 与 DebounceBuffer 的 calm_period 对齐. 被轮询的通常只有 1-2 个目录
# (实测 233 里 2 个), 代价是每目录一个线程 + 每 5s 一次全树快照; 而一个不被监视的
# 目录是完全无声的.
POLLING_FALLBACK_SECONDS = 5.0

# 审计间隔: 与 config 轮询同频. 1-2s 就够发现死流, 没必要更密.
AUDIT_INTERVAL_SECONDS = 5.0

# 启动积压指纹表的硬上限. 每条只是 realpath -> (st_dev, st_ino, mtime_ns, size), 100k 条约十几 MB;
# 超出后按插入顺序淘汰最旧条目 (ponytail: 超大媒体库最老文件的晚到事件会失去去重保护).
STARTUP_HANDLED_MAX = 100_000

# 启动指纹表的保留期 (自积压结束起算). 晚到/排队启动事件在宽限期内仍按指纹去重,
# 过期后惰性清空: 既限制空闲内存, 也避免永久保留的旧指纹吞掉同路径的新事件.
STARTUP_HANDLED_TTL_SECONDS = 300.0


# 每次审计最多降多少个目录到轮询. 单个目录出问题 -> 1 个; 整个 observer 死掉 -> 233 个,
# 而每个轮询线程启动时都要在主线程拍一次全树快照, 全过来会把事件循环卡死.
DEGRADE_BATCH = 8


@dataclass(frozen=True)
class _Watch:
    """一个被监视目录的登记项: watch 本身 / 它的设置 / 它归哪个 observer, 都在这里.

    这些信息以前散在 _path_to_watch / _fallback_paths / _watched_paths 三处, 任何两份
    不一致都是一个真 bug (0.1.21 被评审抓出两个: 删掉的目录被复活, 卸载对错的
    observer). 现在一个目录只有一条记录, 审计也只遍历这份记录.
    """

    watch: object  # watchdog 的 ObservedWatch; None 表示还没挂上
    recursive: bool
    polled: bool = False


def _normalized_path(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError, ValueError:
        return os.path.abspath(path)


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
        # Observer 线程与主线程的积压扫描共享这份状态; 所有读写都在锁内原子切换
        self._startup_lock = threading.Lock()
        self._deferring = False
        # 每次 begin/cancel 都换代号: 在 wait_until_stable 里阻塞的旧 dispatch
        # 醒来后发现代号变了就不再入队 (取消/重启窗口期间的事件不能漏进来)
        self._startup_generation = 0
        self._startup_cancelled = False
        self._pending: dict[str, str] = {}
        # 晚加目录 feed 窗口内, 属于活动 feed root 的事件暂存在这里, 最外层 feed 结束时排空.
        # 其它目录的事件不进这里, 照常进 DebounceBuffer.
        self._feed_pending: dict[str, str] = {}
        # 路径 -> 记录时的 (st_dev, st_ino, mtime_ns, size). 只靠"路径出现过"会把积压期间
        # 被真正改写的文件也吞掉; 带 inode 才能区分"同一份文件"和"删掉后同大小同 mtime
        # 重建的新文件"
        self._startup_handled: dict[str, tuple[int, int, int, int]] = {}
        self._startup_handled_expires_at: float | None = None
        # 巡检期间结束推迟: dispatch 仍把事件放入 _pending, 由 end_startup_deferral
        # 循环收尾, 避免排空期间与并发 dispatch 重复入队
        self._startup_draining = False
        # 晚加/reconcile 目录的 feed 扫描窗口: 每个窗口是一帧, 帧内保存多个 root.
        # 每帧的 root 同时保存 canonical realpath 与 lexical abspath, 兼容符号链接 root/leaf;
        # 只有事件路径落在活动 root 下才暂存, 不推迟其它被监视目录的事件.
        # 最外层帧结束才排空并重新起算 TTL.
        self._feed_frames: list[list[tuple[str, str]]] = []

    def include_categories(self, path: str) -> list[str]:
        return list(self._categories_for(path))

    @staticmethod
    def _fingerprint(path: str) -> tuple[int, int, int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)

    def begin_startup_deferral(self) -> None:
        """在启动积压开始前接管事件, 积压结束后由 end_startup_deferral 一次性放行."""
        with self._startup_lock:
            self._deferring = True
            self._startup_cancelled = False
            self._startup_generation += 1
            self._pending.clear()
            self._startup_handled.clear()
            self._startup_handled_expires_at = None
            self._startup_draining = False

    def _recording_enabled_locked(self) -> bool:
        return not self._startup_cancelled and (self._deferring or bool(self._feed_frames))

    def record_startup_handled(self, path: str | None) -> None:
        """记录启动积压/晚加目录 feed 实际拥有的文件 (路径 + 指纹)."""
        if not path:
            return
        # 先做无文件系统调用的廉价检查: 热重载/reconcile 在窗口外仍会调用这里
        with self._startup_lock:
            if not self._recording_enabled_locked():
                return
            generation = self._startup_generation
        normalized = _normalized_path(path)
        fingerprint = self._fingerprint(normalized)
        # 文件此刻不存在就不能记: 扫描期间新建出来的同名文件必须走延迟事件
        if fingerprint is None:
            return
        with self._startup_lock:
            if generation != self._startup_generation or not self._recording_enabled_locked():
                return
            self._expire_startup_handled_locked()
            if normalized not in self._startup_handled and len(self._startup_handled) >= STARTUP_HANDLED_MAX:
                self._startup_handled.pop(next(iter(self._startup_handled)))
            self._startup_handled[normalized] = fingerprint

    def _expire_startup_handled_locked(self) -> bool:
        deadline = self._startup_handled_expires_at
        if deadline is None or time.monotonic() < deadline:
            return False
        self._startup_handled.clear()
        self._startup_handled_expires_at = None
        return True

    def _arm_startup_handled_ttl_locked(self) -> None:
        """指纹表非空就从现在起算 TTL, 空表清掉 deadline."""
        if self._startup_handled:
            self._startup_handled_expires_at = time.monotonic() + STARTUP_HANDLED_TTL_SECONDS
        else:
            self._startup_handled_expires_at = None

    def _startup_event_suppressed(self, normalized: str, *, generation: int) -> bool:
        """该事件是否应被抑制.

        返回 True: 已取消/代号失效, 或指纹表里未变/已消失的已处理路径.
        返回 False: 无记录, 或指纹已变 (记录被弹出, 事件正常放行).
        stat 在锁外, 锁内只做状态/指纹比较.
        """
        with self._startup_lock:
            if self._startup_cancelled or generation != self._startup_generation:
                return True
            if self._expire_startup_handled_locked():
                return False
            recorded = self._startup_handled.get(normalized)
        if recorded is None:
            # 第一次查无记录时再锁内复查一次: 并发 feed 可能刚把该路径记进去
            with self._startup_lock:
                if self._startup_cancelled or generation != self._startup_generation:
                    return True
                recorded = self._startup_handled.get(normalized)
            if recorded is None:
                return False
        # 并发写入的记录也走同一套指纹比较/墓碑/弹出逻辑, 不能只看到存在就吞掉变更
        current = self._fingerprint(normalized)
        with self._startup_lock:
            if self._startup_cancelled or generation != self._startup_generation:
                return True
            if self._expire_startup_handled_locked():
                return False
            recorded_now = self._startup_handled.get(normalized)
            if recorded_now is None:
                return False
            if current is None:
                # 积压拥有的文件之后被移走/删除: 保留墓碑, 不把晚到事件交给 DebounceBuffer
                # (那只会换来 missing-file 警告); 等宽限期过期或同名文件以不同指纹重建时再放行
                return True
            if current == recorded_now:
                return True
            # 指纹变了 (文件被改写): 记录失效, 后续事件照常放行
            self._startup_handled.pop(normalized, None)
            return False

    def end_startup_deferral(self) -> None:
        """结束推迟并排空待放行事件 (跳过仍被积压拥有的路径).

        排空期间 _deferring=False 但 _startup_draining=True, 新到事件继续进 _pending
        由本循环收尾; 指纹 TTL 起点推迟到排空结束, 大目录排空不会中途放行旧路径.
        """
        with self._startup_lock:
            self._deferring = False
            self._startup_draining = True
            self._startup_handled_expires_at = None
            generation = self._startup_generation
        while True:
            with self._startup_lock:
                if self._startup_cancelled or generation != self._startup_generation:
                    return
                if not self._pending:
                    self._startup_draining = False
                    self._arm_startup_handled_ttl_locked()
                    break
                pending = list(self._pending.values())
                self._pending.clear()
            to_add: list[str] = []
            for path in pending:
                normalized = _normalized_path(path)
                if not self._startup_event_suppressed(normalized, generation=generation):
                    to_add.append(path)
            for path in to_add:
                self.debounce_buffer.add(path)

    def cancel_startup_deferral(self) -> None:
        """停止请求到来时丢弃推迟事件并作废在飞的启动 dispatch."""
        with self._startup_lock:
            self._deferring = False
            self._startup_draining = False
            self._startup_cancelled = True
            self._startup_generation += 1
            self._pending.clear()
            self._startup_handled.clear()
            self._startup_handled_expires_at = None
            self._feed_frames.clear()
            self._feed_pending.clear()

    @staticmethod
    def _path_under_root(path: str, root: str) -> bool:
        root_prefix = root.rstrip(os.sep) + os.sep
        return path == root or path.startswith(root_prefix)

    def _event_under_active_feed_root_locked(self, path: str, normalized: str) -> bool:
        """事件是否落在活动 feed root 下 (锁内调用).

        每帧同时保存 root 的 canonical realpath 与 lexical abspath:
        事件 realpath 对比 canonical root, 事件 abspath 对比 lexical root,
        这样 symlink root (如 macOS /tmp -> /private/tmp) 与 root 下的 symlink leaf 都能匹配.
        """
        lexical = os.path.abspath(path)
        for frame in self._feed_frames:
            for canonical_root, lexical_root in frame:
                if self._path_under_root(normalized, canonical_root):
                    return True
                if self._path_under_root(lexical, lexical_root):
                    return True
        return False

    def _park_event_locked(self, path: str, normalized: str) -> bool:
        """锁内调用: 按当前推迟/feed 窗口暂存事件, 返回是否已暂存."""
        if self._deferring or self._startup_draining:
            self._pending.setdefault(normalized, path)
            return True
        if self._event_under_active_feed_root_locked(path, normalized):
            self._feed_pending.setdefault(normalized, path)
            return True
        return False

    def begin_feed_tracking(self, path: str | Iterable[str] | None = None) -> None:
        """晚加目录扫描期间启用指纹记录; 不触碰启动推迟的代次/待放行状态.

        feed 期间挂起既有 TTL deadline, 但保留未过期的旧记录; 已过期的先清掉.
        path 可给单个 root 或 batch 的多个 root, 一起作为一帧压栈;
        只暂存活动 root 下的竞态事件, 其它目录事件照常放行.
        """
        if path is None:
            paths: list[str] = []
        elif isinstance(path, str):
            paths = [path]
        else:
            paths = list(path)
        roots = [(_normalized_path(p), os.path.abspath(p)) for p in paths]
        with self._startup_lock:
            if not (self._deferring or self._startup_draining):
                self._expire_startup_handled_locked()
                self._startup_handled_expires_at = None
            self._feed_frames.append(roots)

    def end_feed_tracking(self) -> None:
        """最外层 feed 结束时排空 scoped 待放行事件, 排空完成后才重新起算 TTL."""
        pending: list[str] = []
        generation = 0
        drain = False
        with self._startup_lock:
            if self._feed_frames:
                self._feed_frames.pop()
            if not self._feed_frames:
                if self._startup_cancelled:
                    self._feed_pending.clear()
                elif self._deferring or self._startup_draining:
                    # 启动推迟接管事件: 把 scoped 暂存交还 _pending, 由启动排空统一处理
                    self._pending.update(self._feed_pending)
                    self._feed_pending.clear()
                else:
                    pending = list(self._feed_pending.values())
                    self._feed_pending.clear()
                    # 排空期间 deadline 保持 None, 避免大目录排空超过 TTL 时中途放行旧路径
                    self._startup_handled_expires_at = None
                    generation = self._startup_generation
                    drain = True
        if not drain:
            return
        for path in pending:
            normalized = _normalized_path(path)
            if self._startup_event_suppressed(normalized, generation=generation):
                continue
            with self._startup_lock:
                if self._startup_cancelled or generation != self._startup_generation:
                    return
                if self._park_event_locked(path, normalized):
                    continue
            self.debounce_buffer.add(path)
        with self._startup_lock:
            if self._startup_cancelled or generation != self._startup_generation:
                return
            if self._feed_frames or self._deferring or self._startup_draining:
                return
            self._arm_startup_handled_ttl_locked()

    def dispatch(self, event):
        if event.is_directory:
            return
        if event.event_type not in ('created', 'modified', 'moved'):
            return
        if event.event_type == 'moved':
            path = os.fsdecode(event.dest_path)
        else:
            path = os.fsdecode(event.src_path)
        if '/_[' in path or '/.removed/' in path:
            return
        # 扩展名类别闸门: .DS_Store / ._xxx / --type 之外的扩展名在这里就出去.
        # 放行的话它们会先进 FileStabilityTracker (同步轮询阻塞 Observer 事件线程 ~3s),
        # 再进去抖缓冲, 直到 flush 阶段的类型判定才被拒.
        if guess(path) not in self._categories_for(path):
            return
        logger.info(f'File event detected: {event.event_type} {path}')
        with self._startup_lock:
            if self._startup_cancelled:
                return
            generation = self._startup_generation
        if not self.stability_tracker.wait_until_stable(path):
            return
        normalized = _normalized_path(path)
        with self._startup_lock:
            if self._startup_cancelled or generation != self._startup_generation:
                return
            if self._park_event_locked(path, normalized):
                return
        # 积压结束/晚加目录扫描结束后才被派发的迟到/排队事件也要过指纹表;
        # 真正改写过的新内容指纹已变, 会被放行
        if self._startup_event_suppressed(normalized, generation=generation):
            return
        with self._startup_lock:
            if self._startup_cancelled or generation != self._startup_generation:
                return
            if self._park_event_locked(path, normalized):
                return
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
        return _normalized_path(path)

    def __init__(self):
        self._stop_event = threading.Event()
        self.observer: Any = None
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
        self._last_audit: float = 0.0
        # 唯一真相: 配置里每个被监视的目录一条记录 (见 _Watch)
        self._watches: dict[str, _Watch] = {}
        # 配置里声明的完整目录列表 (含启动时还不存在的目录), 用于轮询补齐晚出现的目录
        self._configured_paths: tuple[str, ...] = ()
        # FSEvents 流建不起来时的兜底 observer (见 _audit_watches)
        self.fallback_observer: Any = None
        self._poll_failed: set[str] = set()
        self._liveness_unavailable = False
        self._observer_degraded = False
        # Watcher parameter cache (set during core())
        self._backend: Backend = WatchdogBackend()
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
                                duplicate_policy_for=self._resolver.duplicate_md5_for,
                            )
                            media = folder.MEDIA_CLS(path, duplicate_policy=folder.duplicate_policy_for(path))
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
                        if getattr(media, 'duplicate_skipped', False) is True:
                            with self._processing_lock:
                                self._processing_files.discard(self._normalize_path(path))
                            logger.info('Skipping %s: md5 already exists in database (duplicate_md5=skip)', path)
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
                            # reprocess 已在构造时把终态行重置为 unprocessed; 探测仍不是媒体时
                            # 要落回 ignored 终态, 否则行会永远停在可重试的 -1.
                            from src.schemas import StateChoices

                            state = getattr(getattr(media, 'model', None), 'state', None) or {}
                            if (
                                media.duplicate_policy == 'reprocess'
                                and state.get('compress') == StateChoices.unprocessed
                            ):
                                try:
                                    media.model.update_state('compress', StateChoices.ignored)
                                except Exception as settle_err:
                                    logger.warning('Failed to record ignored state for %s: %s', path, settle_err)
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

    @property
    def _watched_paths(self) -> set[str]:
        """配置里被监视的目录集合 (派生自 _watches, 热重载 diff 用)."""
        return set(self._watches)

    @staticmethod
    def _stop_observer(observer, join: bool = True) -> None:
        """停 (可选 join) 一个 observer; 它下面的 emitter 线程就是这个 observer 的全部 fd/线程.

        join=False 只省掉 observer 调度线程的 join: watchdog 的 stop() 自己会逐个 stop+join
        它的 emitter, 所以退出路径仍可能等在一个正在拍快照的轮询线程上.
        """
        if observer is None:
            return
        try:
            observer.stop()
            if join:
                observer.join(timeout=5)
        except Exception:  # noqa: BLE001 — 回收失败也不该阻止新 watcher 起来
            logger.exception('Failed to stop an observer')

    def _retire_observer(self):
        """停掉当前的 observer (含兜底 observer, 如有).

        不 stop 的话它的 emitter 线程 / kqueue / 目录 fd 会永久留着 (每次热重载漏一份),
        而且它仍在派发同一批事件 —— 同一个文件会被重复入队.

        只能在主循环里调用 (core() 或 _check_config_file_changes): join() 若发生在
        observer 自己的 emitter 线程上会自等.
        """
        fallback, self.fallback_observer = self.fallback_observer, None
        self._stop_observer(fallback)
        old, self.observer = self.observer, None
        self._stop_observer(old)
        # 登记项全部指向已退役的 observer, 不能留着; 失败记录也要清, 否则同一个目录
        # 重新加回来后不会再报一次错
        self._watches.clear()
        self._poll_failed.clear()
        self._liveness_unavailable = False
        self._observer_degraded = False

    def _make_observer(self):
        return self._backend.make_observer()

    def _make_fallback_observer(self):
        return self._backend.make_fallback_observer(POLLING_FALLBACK_SECONDS)

    def _sync_observer(self) -> None:
        if self.observer is not None:
            self._backend.sync_observer(self.observer)

    def _make_handler(self, media_type: str, max_workers: int):
        buffer = DebounceBuffer(
            calm_period=5.0,
            max_flush_interval=60.0,
            callback=partial(self._flush_callback, media_type=media_type, max_workers=max_workers),
        )
        tracker = FileStabilityTracker(sample_interval=1.0, stable_samples=3, timeout=30.0)
        return _WatchEventHandler(
            buffer,
            tracker,
            lambda event_path: _include_categories(self._resolver.media_type_for(event_path, media_type)),
        )

    def _install_handler(self, media_type: str, max_workers: int, defer_startup_events: bool = False):
        handler = self._make_handler(media_type, max_workers)
        self._handler = handler
        if defer_startup_events:
            handler.begin_startup_deferral()
        return handler

    def _setup_observer(
        self, path: str, recursive: bool, media_type: str, max_workers: int, *, defer_startup_events: bool = False
    ):
        handler = self._install_handler(media_type, max_workers, defer_startup_events)

        self._retire_observer()
        self.observer = self._make_observer()
        watch = self.observer.schedule(handler, path, recursive=recursive)
        self._watches[path] = _Watch(watch, recursive)
        self.observer.start()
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

    @staticmethod
    def _running_keys() -> set[str]:
        """正在跑的输入集合 (二次编码闸门): 一次查询, 而不是每条 media 查一遍."""
        from src.tasks import running

        return running.live_keys()

    def _feed_existing(self, path: str, media_type: str, max_workers: int):
        folder = Folder(path, media_type, duplicate_policy_for=self._resolver.duplicate_md5_for)
        scanned = folder.scan_media()
        handler = self._handler
        if handler is not None:
            for media in scanned or ():
                handler.record_startup_handled(getattr(media, 'path', None))
        try:
            rows = folder.compress_row_candidates()
        except Exception as exc:
            # 后台扫描/热重载不能因一次 DB 查询失败把事件循环线程带走
            logger.warning('Failed to query compress candidates for %s: %s: %s', path, type(exc).__name__, exc)
            return
        if rows:
            running_keys = self._running_keys()
            with self._processing_lock:
                medias = []
                for m in rows:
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
                        # 只有真正被积压接管 (解析到磁盘文件并生成任务) 的路径才记指纹;
                        # 缺失的 DB 行路径不记, 否则积压期间新建的文件会被当成已处理吞掉
                        if handler is not None:
                            handler.record_startup_handled(media.path)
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
            # 配置 mtime 没变不代表目录集合没变: 启动时不存在、后来才创建的已配置目录
            # 不会触发 mtime 变化, 必须每轮补查, 否则会一直处于未监控状态.
            logger.debug('Config monitoring: mtime unchanged (%s); reconciling configured paths', self._config_mtime)
            self._reconcile_configured_paths()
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
                if settings.watch.watcher != self._backend.name:
                    logger.warning(
                        'watch.watcher changed to %s; restart the daemon to switch backends (still using %s)',
                        settings.watch.watcher,
                        self._backend.name,
                    )
                self._resolver = settings.resolver()
                raw_paths = self._resolver.paths()
            else:
                raw_paths = parse_folder_file(self._config_filepath)
        except Exception as exc:
            logger.warning('Failed to parse config file %s: %s. Keeping current watches.', self._config_filepath, exc)
            return

        existing = [p for p in raw_paths if os.path.isdir(p)]
        new_valid = set(self._collapse_recursive_paths(existing, self._recursive))
        existing_set = set(existing)
        for p in raw_paths:
            if p not in existing_set:
                logger.warning('New config path does not exist, skipping: %s', p)
        self._configured_paths = tuple(raw_paths)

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
                self._feed_configured_paths(sorted(to_add))
            else:
                logger.info('Config monitoring: observer not initialized and no new valid paths; nothing to do')
            self._config_mtime = current_mtime
            self._folders_mtime = folders_mtime
            return

        for path in to_remove:
            self._forget(path)
            logger.info('Stopped watching (removed from config): %s', path)

        feed_paths = [path for path in to_add if self._schedule_configured_watch(path, new_valid)]
        self._sync_observer()
        if feed_paths:
            self._feed_configured_paths(feed_paths)

        self._config_mtime = current_mtime
        self._folders_mtime = folders_mtime

    def _schedule_configured_watch(self, path: str, desired_paths: set[str]) -> bool:
        """Schedule one newly available configured directory on the main observer.

        Shared by config reload and late-directory reconcile so both paths keep the
        same failure semantics: a schedule error falls back to the polling observer
        (never retrying FSEvents every tick), and recursive parents only evict nested
        children that are not themselves desired.

        Callers schedule a whole batch, sync the shared watch set once, and only then
        feed existing media: files created during the feed must already be watched.
        """
        if not os.path.isdir(path):
            logger.warning('Cannot watch configured path (not a directory): %s', path)
            return False
        path_recursive = self._resolver.recursive_for(path, self._recursive)
        try:
            watch = self.observer.schedule(self._handler, path, recursive=path_recursive)
        except Exception as exc:  # noqa: BLE001 — 单个目录失败不该拖垮事件循环
            logger.warning(
                'Failed to watch configured path %s on FSEvents observer; falling back to polling: %s: %s',
                path,
                type(exc).__name__,
                exc,
            )
            self._poll({path: path_recursive})
            if path not in self._watches:
                # 兜底 observer 也没起来: 保留记录让审计继续处理, 避免每轮重试主 observer
                self._watches[path] = _Watch(None, path_recursive, polled=True)
        else:
            self._watches[path] = _Watch(watch, path_recursive)
            logger.info('Started watching configured path: %s (recursive=%s)', path, path_recursive)
        if path_recursive:
            prefix = path.rstrip(os.sep) + os.sep
            for child in sorted(
                p for p in self._watches if p != path and p.startswith(prefix) and p not in desired_paths
            ):
                self._forget(child)
                logger.info('Stopped watching nested path covered by recursive parent: %s', child)
        return True

    def _feed_configured_paths(self, paths: list[str]) -> None:
        """Batch-feed late-added/reconciled dirs with all roots active for the whole batch.

        Starting/ending one feed root per path lets an event for sibling B be forwarded
        during A's scan before B's feed records it, duplicating work. One frame keeps
        every batch root active until the last feed finishes, then drains once.
        """
        handler = self._handler
        if handler is not None:
            handler.begin_feed_tracking(paths)
        try:
            for path in paths:
                try:
                    self._feed_existing(
                        path,
                        _processing_media_type(self._resolver.media_type_for(path, self._media_type)),
                        self._max_workers,
                    )
                except Exception:  # noqa: BLE001 — 一个目录扫描失败不该带走事件循环
                    logger.exception('Failed to feed existing media for newly watched path %s', path)
        finally:
            if handler is not None:
                handler.end_feed_tracking()

    def _feed_configured_path(self, path: str) -> None:
        self._feed_configured_paths([path])

    def _collapse_recursive_paths(
        self, valid_paths: list[str], recursive: bool, *, log_collapse: bool = True
    ) -> list[str]:
        """Recursive watches cover their subtree; keep one stream per covered tree."""
        recursive_paths = [p for p in valid_paths if self._resolver.recursive_for(p, recursive)]
        if not recursive_paths:
            return valid_paths
        collapsed = collapse_nested(recursive_paths)
        if log_collapse and len(collapsed) != len(recursive_paths):
            logger.info('Recursive watch: collapsed %d nested path(s)', len(recursive_paths) - len(collapsed))
        return [p for p in valid_paths if p not in recursive_paths] + collapsed

    def _reconcile_configured_paths(self) -> None:
        """Watch configured directories that became available after startup/config reload.

        A directory that was missing at startup (Dropbox/network materialization, a late
        mkdir, or a config list loaded before the directory exists) has no mtime event to
        wake the reconciler. Polling the configured list itself closes that gap without
        requiring a config edit or daemon restart.
        """
        if not self._configured_paths or self.observer is None or self._handler is None:
            return
        existing = [p for p in self._configured_paths if os.path.isdir(p)]
        desired = self._collapse_recursive_paths(existing, self._recursive, log_collapse=False)
        to_add = [p for p in desired if p not in self._watches]
        if not to_add:
            return
        if len(to_add) > DEGRADE_BATCH:
            logger.debug(
                'Newly available configured folders: scheduling %d of %d this tick', DEGRADE_BATCH, len(to_add)
            )
            to_add = to_add[:DEGRADE_BATCH]
        desired_set = set(desired)
        feed_paths = [path for path in to_add if self._schedule_configured_watch(path, desired_set)]
        self._sync_observer()
        if feed_paths:
            self._feed_configured_paths(feed_paths)

    def _forget(self, path: str) -> None:
        """把一个目录从登记表里去掉, 并按归属把 watch 从对的 observer 上摘下来.

        归属来自记录本身, 不靠"先试 A 再试 B": 对错的 observer 调 unschedule 在真
        watchdog 里会因为 watch 相等而静默成功 (摘错 emitter), 或者抛 KeyError 把
        事件循环带走.
        """
        rec = self._watches.pop(path, None)
        self._poll_failed.discard(path)
        if rec is None or rec.watch is None:
            return
        owner = self.fallback_observer if rec.polled else self.observer
        with suppress(KeyError):
            owner.unschedule(rec.watch)

    def _run_event_loop(self):
        while not self._stop_event.is_set():
            if self.observer is not None and not self.observer.is_alive():
                # 线程只能 start 一次: 再调 start() 会抛 RuntimeError 把主循环带走.
                # 保留引用 (两个后端在 observer 为 None 时 watch_is_live 都返回 None,
                # 会关掉恢复); 让审计看到 "主人已死" 并把目录逐批降级到轮询 —— 这才是
                # observer 死亡的恢复路径
                if not self._observer_degraded:
                    logger.error('FSEvents observer died; degrading folders to polling in batches')
                    self._observer_degraded = True
            now = time.time()
            if now - self._last_config_check >= self._config_poll_interval:
                self._check_config_file_changes()
                self._last_config_check = now
            if now - self._last_audit >= AUDIT_INTERVAL_SECONDS:
                self._audit_watches()
                self._last_audit = now
            time.sleep(1)

    def _audit_watches(self) -> None:
        """看哪个登记了的目录已经没有人监视, 把它们改挂轮询.

        恢复只有这一种动作: **绝不再调 FSEventStreamCreate**. 0.1.21 试过"先重排一条
        FSEvents 流", 在 231 个 emitter 刚起的当口把两条 SystemError 升级成 FSEvents 内部
        的 malloc trap (SIGTRAP), daemon 直接崩死并被 launchd 拉起 (2026-12-09 三轮实测).

        遍历的是 _watches 而不是 watchdog 的映射: 后者会留着已死的 watch, 拿它做
        "该看谁"的判断会让删掉的目录复活.
        """
        if not self._watches or self._handler is None:
            return
        dead: dict[str, bool] = {}
        unknown = 0
        for path, rec in self._watches.items():
            if rec.watch is None:
                dead[path] = rec.recursive  # 上次没挂上, 再试
                continue
            live = self._backend.watch_is_live(self.fallback_observer if rec.polled else self.observer, rec.watch)
            if live is None:
                unknown += 1
            elif not live:
                dead[path] = rec.recursive
        if unknown:
            # 私有结构不在了: 不猜, 停用恢复 (只提示一次, 不每 5s 刷)
            if not self._liveness_unavailable:
                logger.warning('Cannot inspect watcher liveness for %d folder(s); recovery disabled', unknown)
                self._liveness_unavailable = True
            return
        self._liveness_unavailable = False
        if not dead:
            return
        if len(dead) > DEGRADE_BATCH:
            # 整个 observer 死掉时 233 个目录会同时变死. 每次只降一批: 每个目录的轮询线程
            # 启动时都要在**主线程**上拍一次全树快照, 一批全过来会把事件循环卡掉几分钟.
            logger.warning(
                'Degrading %d of %d dead folder(s) to polling this tick; the rest follow next tick',
                DEGRADE_BATCH,
                len(dead),
            )
            dead = dict(sorted(dead.items())[:DEGRADE_BATCH])

        # 不删登记项: _poll 成功会覆写它, 失败 (比如兜底 observer 起不来) 就留着,
        # 下一轮审计再试. 删掉的话这个目录会同时从 _watches 和 _watched_paths 里消失,
        # 下一次配置变更会把它当新目录, 在主 observer 上重新建一条 FSEvents 流
        # —— 正好回到 0.1.21 的崩溃路径
        polled = self._poll(dead)
        if polled:
            logger.error(
                '%d folder(s) had no live FSEvents stream; polling them every %ss instead: %s',
                len(polled),
                POLLING_FALLBACK_SECONDS,
                sorted(polled),
            )

    def _poll(self, paths: dict[str, bool]) -> list[str]:
        """把这些目录挂到兜底 observer 上, 返回真正挂上的.

        唯一创建兜底 observer 的地方. 句柄只在 start() 成功后才落定: 否则下一次调用会跳过
        start(), emitter 永远不会起.
        """
        # 兜底 observer 自己死了: 先收掉再重建. watchdog 的 schedule() 在 io 线程已死的
        # observer 上不报错, 但也不会 start() 新 emitter —— 那条目录会变成"看上去在轮询"的
        # 静默态, 而每 5s 的审计也看不到它 (emitter 看着是活的)
        if self.fallback_observer is not None and not self.fallback_observer.is_alive():
            logger.warning('Polling observer died; rebuilding it')
            self._stop_observer(self.fallback_observer)
            self.fallback_observer = None
        if self.fallback_observer is None:
            try:
                observer = self._make_fallback_observer()
                observer.start()
                self.fallback_observer = observer
            except Exception:  # noqa: BLE001 — 兜底本身失败只能记下来, 不能拖垮主循环
                logger.exception('Cannot start the polling observer')
                return []
        polled: list[str] = []
        for path, recursive in paths.items():
            try:
                # 已死的轮询 emitter 还留在映射里, 不先 unschedule 就会被 watchdog 认为
                # 已经调度过而复用那个死 emitter (调度成功但永远不出事件)
                previous = self._watches.get(path)
                if previous is not None and previous.polled and previous.watch is not None:
                    with suppress(KeyError):
                        self.fallback_observer.unschedule(previous.watch)
                watch = self.fallback_observer.schedule(self._handler, path, recursive=recursive)
            except Exception:  # noqa: BLE001 — 单个目录失败不该拖垮其它目录
                # 登记保留 (watch=None), 下次审计再试; 日志只报首次, 不每 5s 刷
                self._watches[path] = _Watch(None, recursive, polled=True)
                if path not in self._poll_failed:
                    logger.exception('Cannot poll %s; will retry', path)
                    self._poll_failed.add(path)
                continue
            self._watches[path] = _Watch(watch, recursive, polled=True)
            self._poll_failed.discard(path)
            polled.append(path)
        return polled

    def _signal_handler(self, signum, frame):
        """SIGTERM/SIGINT: 脱手退出 —— 不等在飞批次, 也不杀子进程.

        ffmpeg 已经脱手运行 (进度写文件 + `start_new_session`) 并在 running_task 里
        登记过, 所以本进程退出不再影响它, 下一次启动会收养. 旧实现在这里无限等批次、
        或宽限期后 SIGKILL, 两种都会打断正在编码的文件.
        """
        logger.info(f'Received signal {signum}, detaching and shutting down...')
        self._stop_event.set()
        # 退出路径只 stop 不 join: 不许因为回收而卡在关不掉的线程上
        self._stop_observer(self.fallback_observer, join=False)
        self._stop_observer(self.observer, join=False)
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

    def _setup_multi_observer(
        self,
        paths: list[str],
        recursive: bool,
        media_type: str,
        max_workers: int,
        *,
        defer_startup_events: bool = False,
    ):
        handler = self._install_handler(media_type, max_workers, defer_startup_events)

        # New Observer + clear stale state so the dict matches what this Observer
        # actually schedules (callers may pass a subset when adding late paths).
        self._retire_observer()
        self.observer = self._make_observer()
        for path in paths:
            path_recursive = self._resolver.recursive_for(path, recursive)
            watch = self.observer.schedule(handler, path, recursive=path_recursive)
            self._watches[path] = _Watch(watch, path_recursive)
        self.observer.start()
        logger.info('Watching %d folders (recursive default=%s)', len(paths), recursive)

    def _resolve_config_paths(self, configured: list[str], recursive: bool):
        """config.toml 声明的目录: 过滤不存在项, 只对 recursive 的子树折叠嵌套.

        非递归时每个目录是独立身份, 不能折叠 (见 AGENTS.md 的 watcher 不变量).
        """
        valid_paths = [p for p in configured if os.path.isdir(p)]
        missing = [p for p in configured if p not in valid_paths]
        if missing:
            logger.warning('%d of %d configured folders do not exist: %s', len(missing), len(configured), missing[:5])

        valid_paths = self._collapse_recursive_paths(valid_paths, recursive)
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
        self._backend = create_watch_backend(settings.watch.watcher)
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
            self._configured_paths = tuple(raw_paths)
        else:
            # 同一进程内二次 core() 时, 上一次的 TOML 标志必须清掉, 否则热重载会拿纯文本
            # 清单去 TOML 解析
            self._config_is_toml = False
            self._folders_file = None
            self._folders_mtime = None
            raw_paths, valid_paths, config_filepath = self._resolve_watch_paths(folder_path, folder_file, recursive)
            self._configured_paths = tuple(raw_paths)

        # --- State initialization for dynamic config monitoring ---
        # _watches 由 _setup_observer / _setup_multi_observer 建立 (_watched_paths 是它的投影)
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
        entered_event_loop = False
        defer_startup = not no_scan_existing
        try:
            # 先起监听再扫积压: 扫描期间的新文件不会掉进扫描到监听之间的空窗.
            if len(valid_paths) == 1:
                self._setup_observer(
                    valid_paths[0],
                    self._resolver.recursive_for(valid_paths[0], recursive),
                    media_type,
                    max_workers,
                    defer_startup_events=defer_startup,
                )
            else:
                self._setup_multi_observer(
                    valid_paths, recursive, media_type, max_workers, defer_startup_events=defer_startup
                )

            if defer_startup:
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
                if defer_startup and self._handler is not None:
                    self._handler.end_startup_deferral()
                logger.info('Watch is running. Waiting for file changes...')
                entered_event_loop = True
                self._run_event_loop()
        finally:
            if not entered_event_loop:
                if self._handler is not None:
                    self._handler.cancel_startup_deferral()
                self._retire_observer()
            self._cleanup_pid_file()

        logger.info('Watch session ended.')
