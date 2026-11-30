from concurrent.futures import Future
from functools import partial
import logging
import os as _os
import signal as _signal
from typing import Any

from config import CONFIG
from folder import Folder, make_media
from src.file.pid import daemon_pid_path, read_live_pid
from src.patterns.middleware_context_closure import Context, MiddlewareScheduler
from utils import file, response
from utils.cli import ACTIONS
from utils.command import CommandExecutor
from utils.throttle import CPULimiterCoordinator

from .callbacks import mark_compress_outcome
from .media import compress as media_compress

# CPU 节流协调器是懒建的: import 这个模块不该起监控线程 (真跑任务链时 _config 会先调
# coordinator()). 之前 import 即创建 + 直接改 CommandExecutor 的类属性, 等于让导入
# 时机决定一个后台线程和一个跨层全局状态的生命周期.
_coordinator: CPULimiterCoordinator | None = None


def _kill_process_group(pid: int) -> bool:
    """杀掉 daemon 整个进程组 (启动器 + 应用 + 子进程); 返回是否已经开工.

    进程已消失算成功; 无权限算失败 —— 调用方不能接着报“信号已送达”.

    目标和我们自己同组时 (前台 / 同一 shell 后台起的 daemon) 只能杀它一个:
    killpg 会把调用者所在的组一起杀掉 (实测把启动 stop 的 shell 也带走了).
    """
    try:
        own_group = _os.getpgid(0)
        target_group = _os.getpgid(pid)
        if target_group == own_group:
            logger.warning('PID %d shares our process group; killing only that process', pid)
            _os.kill(pid, _signal.SIGKILL)
            return True
        _os.killpg(target_group, _signal.SIGKILL)
    except ProcessLookupError:
        logger.info('PID %d exited before the kill signal.', pid)
        return True
    except PermissionError:
        logger.warning('Permission denied killing process group of PID %d', pid)
        print(f'Permission denied killing PID {pid}.')
        return False
    return True


def coordinator() -> CPULimiterCoordinator:
    """Return the process-wide CPU throttling coordinator, creating it on first use."""
    global _coordinator
    if _coordinator is None:
        _coordinator = CPULimiterCoordinator(default_limit=CONFIG.CPU_LIMIT, auto_mode=True)
        CommandExecutor.coordinator = _coordinator
        # 长任务脱手前必须有人登记 (同 coordinator 的注入方式): utils/ 不静态依赖 src/
        from src.tasks import running

        CommandExecutor.task_hooks = running
    return _coordinator


__all__ = [
    'compress',
    'scale',
    'change_file_extension',
    'convert_format',
    'save_text',
    'combine',
    'reverse',
    'decode',
    'delete_voice',
    'save_metadata',
    'set_metadata',
    'images_to_video',
    'concat',
    'watch',
    'stop',
    'dedupe',
]


logger = logging.getLogger()


def _scheduler(func):
    """Attach a .core attribute to a plain function so CLI dispatcher can call scheduler.core()."""
    func.core = func
    return func


def _config(*args: Any, ctx: Context, **kwargs: dict[str, Any]):
    cpu_limit = kwargs.pop('cpu_limit', None)
    if isinstance(cpu_limit, str) and cpu_limit.isdigit():
        cpu_limit = int(cpu_limit)
    # 协调器必须无条件建出来: 它同时是 /tmp/mediakit_cpu_* 手动覆盖的扫描者,
    # 而监视线程只在 coord 存在时才会跑. 之前只在 -c 给出时才建,
    # 于是不带 -c 跑的任务里那些 touch 文件根本没人看.
    coord = coordinator()
    if isinstance(cpu_limit, int) and cpu_limit > 0:
        coord.set_manual_override(cpu_limit)
    logger.debug(CONFIG.CPU_LIMIT)
    return ctx.next(*args, **kwargs)


def _scan(*args: Any, ctx: Context, **kwargs: dict[str, Any]):
    _folder = kwargs.get('folder', CONFIG.MEDIA_FILE_FOLDER)
    assert isinstance(_folder, str), 'Expected a string for path, but got %s' % type(_folder).__name__
    try:
        folder = Folder(_folder)
    except FileNotFoundError:
        return
    # 已知取舍: 仍在写入的文件每轮内容 md5 都不同, 于是每轮重新入库一行、各自落 ignored.
    # watch 模式有 FileStabilityTracker 兜着, 一次性扫描 / 启动扫描没有; 下载完成后
    # md5 变化会产生新行并正常处理, 所以这是行数噪音而非数据丢失.
    folder.scan_media()
    kwargs['folder'] = folder
    return ctx.next(*args, **kwargs)


def _query(*args: Any, ctx: Context, folder: Folder, **kwargs: dict[str, Any]):
    QUERY_UNPROCESSED = folder.get_query_statement('QUERY_UNPROCESSED')
    if not isinstance(QUERY_UNPROCESSED, folder.VALID_QUERY_TYPE):
        raise ValueError('Invalid query statement')
    result = folder.query(QUERY_UNPROCESSED)
    assert isinstance(result, response.Result)
    assert result == 0
    assert result == 'Success'
    medias = []
    for media in result.data:
        constructed = make_media(folder, media.path)
        if constructed is not None:
            medias.append(constructed)
    return ctx.next(*args, medias=medias, **kwargs)


def _callback(future: Future, *args, **kwargs):
    logger.debug('_callback entered, args=%s, kwargs=%s', args, kwargs)
    try:
        result = future.result()
        logger.debug(
            '_callback: future.result() type=%s, data=%s, result=%s',
            type(result).__name__,
            result.data if hasattr(result, 'data') else 'N/A',
            result,
        )
    except Exception as exc:
        logger.error('_callback: future.result() raised %s: %s', type(exc).__name__, exc)
        return
    if result.data is None:
        logger.debug('_callback: result.data is None, early return')
        return
    logger.debug(
        '_callback: isinstance Result=%s, result.data keys=%s, result==0=%s',
        isinstance(result, response.Result),
        result.data.keys() if hasattr(result.data, 'keys') else 'N/A',
        result == 0,
    )
    media = result.data.get('media')
    if media is None:
        logger.error("_callback: result.data.get('media') returned None, data=%s", result.data)
        return
    mark_compress_outcome(result)


def _compress(*args, ctx: Context, medias: list = [], **kwargs):
    scheduler = getattr(media_compress, 'core')
    tasks = [partial(scheduler, media) for media in medias]
    result = Folder.run___(*args, tasks=tasks, callback_list=[_callback], **kwargs)
    return result


# Scan to find un-compressed media. Then compress them.
compress = MiddlewareScheduler()
compress.add_middleware(_config)
compress.add_middleware(_scan)
compress.add_middleware(_query)
compress.add_func('core')(_compress)
compress.initialize()


# --- Trivial scheduler replacements (MiddlewareScheduler → _scheduler) ---
# These were MiddlewareScheduler instances wrapping one middleware + identity _core.
# Each middleware did the real work then called ctx.next() → identity returns result.
# Now they call the core logic directly and return the result.


def _run_folder_action(**kwargs):
    """Run a Folder action by extracting relevant kwargs."""
    action = kwargs.pop('action', '')
    folder_path = kwargs.pop('folder', '')
    kwargs.pop('cpu_limit', None)
    return Folder.run_(media_method=action, path=folder_path, **kwargs)


scale = _scheduler(
    lambda **kwargs: Folder.run_(
        media_method=kwargs.get('action', 'scale'),
        path=kwargs.get('folder', ''),
        **{k: v for k, v in kwargs.items() if k not in ('action', 'folder', 'cpu_limit')},
    )
)


change_file_extension = _scheduler(
    lambda **kwargs: file.change_file_extension(
        **{k: v for k, v in kwargs.items() if k in ('old_ext', 'ext', 'folder') and v}
    )
)


convert_format = _scheduler(lambda **kwargs: _run_folder_action(**kwargs))


save_text = _scheduler(
    lambda **kwargs: Folder.run_(
        media_method='save_text',
        path=kwargs.get('folder', ''),
        media_type=kwargs.get('type', 'video'),
        **{k: v for k, v in kwargs.items() if k not in ('action', 'folder', 'cpu_limit', 'type', 'worker')},
    )
)


def _video_action(name):
    """Build a _scheduler running a named Video method over the folder's videos."""
    return _scheduler(
        lambda **kwargs: Folder.run_(
            media_method=name,
            path=kwargs.get('folder', ''),
            media_type='video',
            max_workers=kwargs.get('max_workers', CONFIG.MAX_WORKERS),
        )
    )


combine = _video_action('combine')
reverse = _video_action('reverse')
decode = _video_action('decode')
delete_voice = _video_action('delete_voice')
save_metadata = _video_action('save_metadata')
set_metadata = _video_action('set_metadata')


images_to_video = _scheduler(
    lambda **kwargs: Folder.images_to_video(
        images_path=kwargs.get('images_path', ''),
        image_format=kwargs.get('image_format', 'jpg'),
        bit_rate=kwargs.get('bit_rate', '5000k'),
    )
)

concat = _scheduler(lambda **kwargs: Folder.concat(concat_list=kwargs.get('concat_list', '')))


def _stop(**kwargs):
    force = kwargs.get('force', False)
    # 路径与判活逻辑与守护进程共用一处 (src/file/pid.py), 避免两份定义漂移
    pid_path = daemon_pid_path()

    if not pid_path.exists():
        logger.info('No running daemon found.')
        # 默认 LOG_LEVEL=WARNING 会把 INFO 全部过滤, 于是 `mediakit stop` 一声不吭 ——
        # 它是一次性的操作者命令, 直接给终端反馈
        print('No running daemon found.')
        return

    pid = read_live_pid(pid_path)
    if pid is None:
        logger.info('No running daemon found (stale PID file).')
        pid_path.unlink(missing_ok=True)
        print('No running daemon found (stale PID file).')
        return

    try:
        if force:
            logger.info('Force-stopping daemon PID %d and all child processes...', pid)
            if not _kill_process_group(pid):
                return
        else:
            logger.info('Stopping daemon PID %d gracefully...', pid)
            _os.kill(pid, _signal.SIGTERM)
    except PermissionError:
        # 守护进程属于别的用户: 说清楚, 不要抛栈
        logger.warning('Permission denied signalling PID %d', pid)
        print(f'Permission denied signalling PID {pid}.')
        return
    except ProcessLookupError:
        # 判活与发信号之间它自己退了
        logger.info('No running daemon found (stale PID file).')
        pid_path.unlink(missing_ok=True)
        print('No running daemon found (stale PID file).')
        return

    logger.info('Stop signal sent to PID %d.', pid)
    print(f'Stop signal sent to PID {pid}.')

    # 不等它退出, 也不杀子进程: 在飞的编码已脱手运行并登记在 running_task 里,
    # 下一个 daemon 启动时会收养. 旧实现在这里无限等、或宽限期后 SIGKILL,
    # 两种都会打断正在编码的文件.
    logger.info('Detached tasks keep running; the next start will adopt them.')


from .watcher import WatcherScheduler  # noqa: E402

watch = WatcherScheduler()

stop = _scheduler(_stop)


from .dedupe import dedupe as _dedupe_func  # noqa: E402

dedupe = _scheduler(lambda **kwargs: _dedupe_func(**kwargs))


if __name__ == '__main__':
    result = getattr(compress, 'core')(folder=CONFIG.MEDIA_FILE_FOLDER, type='video', worker=1)
    logger.info(result)


# getattr 派发把 action 名变成了静态分析看不见的裸字符串 (打包时还得手工补
# hiddenimports). 这里在 import 期就把名字绑成对象, 缺一个立刻 KeyError.
SCHEDULERS: dict[str, MiddlewareScheduler] = {name: globals()[name] for name in __all__}

_missing = sorted(set(ACTIONS) - set(SCHEDULERS))
if _missing:
    raise RuntimeError(f'CLI actions without a scheduler: {_missing}')
