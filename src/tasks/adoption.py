"""接手上一个 daemon 留下的长任务 (收尾 + 判定).

daemon 只要退出, 在跑的 ffmpeg 就成孤儿: 它自己会跑完 (进度写文件, 不依赖管道), 但
**没有人给它结账** —— media 行停在中间的 progress 值. 这个模块负责:

- 活着的: 重新挂上 CPU 节流, 盯着它结束;
- 已结束的: 用 `progress=end` + 产物存在 判定成败, 写回 media 行并清掉登记.

非子进程拿不到 waitpid, 所以成功/失败只能推断; 判据放在 running.progress_finished,
这里只做"推断结果 -> 行状态"的映射 (与 mark_compress_outcome 同一套 StateChoices).
"""

import logging
import threading
import time

from sqlalchemy.exc import SQLAlchemyError

from src.models._session import session
from src.models.media import Base, Media, MediaRowMissing
from src.schemas import StateChoices
from src.tasks import running
from utils import file
from utils.logger.text import one_line
from utils.process.parser import FollowingFile

logger = logging.getLogger()

__all__ = ['adopt_previous_tasks', 'settle']

# 收养后多久看一次进程是否还在: 编码以分钟计, 没必要更密
_ALIVE_POLL_SECONDS = 2.0


def settle(task, ok: bool):
    """把一个已结束的长任务写回 media 行, 然后清掉登记.

    存储不可写时**不删登记**: 否则这次结账既没写进库里, 又失去了"该结账"的唯一凭据,
    下一个 daemon 也不会再处理它 (实测磁盘满时会这样静默丢账).
    """
    media = None
    dropped = False
    try:
        with session(Base.metadata) as s:
            media = s.query(Media).filter(Media.md5 == task.key).first()
            if media is not None:
                # update_state 自己开 session: 先把这边摘掉, 否则 SQLAlchemy 报
                # "already attached to session"
                s.expunge(media)
        if media is None:
            logger.warning('Adopted task %s has no media row; dropping it', task.key)
            dropped = True
        else:
            media.update_state('compress', StateChoices.finished if ok else StateChoices.failed)
    except MediaRowMissing as err:
        # 行在两次会话之间消失: 重试永远不会成功, 所以和上面 "没有 media 行" 一样丢弃
        # (而不是像存储故障那样保留登记). 不丢弃的话, 每次 daemon 启动都会再告警一次,
        # 并留下一条永远结不掉的 running_task.
        logger.warning('Cannot settle task %s (%s); dropping it', task.key, one_line(err))
        ok = False
        dropped = True
    except (SQLAlchemyError, OSError) as err:
        logger.warning(
            'Cannot settle task %s (%s); keeping the registration for the next start', task.key, one_line(err)
        )
        return

    if ok:
        # 被收养的任务跨过了 daemon 重启: 原进程没来得及拷产物文件的时间戳/xattr
        file.preserve_file_metadata(task.input_path, task.output_path)
        try:
            file.soft_remove(task.input_path)
        except OSError as err:
            logger.warning('soft_remove(%s) failed: %s', task.input_path, err)
    try:
        running.forget(task.key)
    except (SQLAlchemyError, OSError) as err:
        logger.warning('Cannot clear the registration of task %s (%s)', task.key, one_line(err))
    if not dropped:
        logger.info('Settled adopted task %s: %s', task.key, 'finished' if ok else 'failed (will retry)')


class _LivenessProbe:
    """进程是否还在 —— 带缓存.

    FollowingFile 在 EOF 处每 50ms 问一次, 直接查库+psutil 会把 sqlite 打满.
    """

    def __init__(self, task, interval: float | None = None):
        self._task = task
        self._interval = _ALIVE_POLL_SECONDS if interval is None else interval
        self._checked_at = 0.0
        self._alive = True

    def __call__(self) -> bool:
        now = time.monotonic()
        if now - self._checked_at >= self._interval:
            self._alive = running.is_same_process(self._task)
            self._checked_at = now
        return self._alive


def _watch(task, monitor_for) -> None:
    """跟着进度文件一路读到进程结束, 然后结账.

    与 run_detached 共用同一套管道 (FollowingFile -> ProgressMonitor -> tqdm/DB):
    收养的意义就是"和自己跑的一样", 只判活不读进度会让 state.compress 冻在旧值.
    """
    probe = _LivenessProbe(task)
    monitor = None
    if monitor_for is not None:
        try:
            monitor = monitor_for(task)
        except Exception:  # noqa: BLE001 — 进度读不到也要继续盯着进程
            logger.exception('Cannot build a progress monitor for adopted task %s', task.key)

    if monitor is None:
        while probe():
            time.sleep(_ALIVE_POLL_SECONDS)
    else:
        follower = FollowingFile(task.progress_path, probe)
        try:
            monitor.run(follower)
        except Exception:  # noqa: BLE001 — 进度坏了也不能让收养线程消失
            # 典型: 磁盘满 -> update_state 抛错. 线程一死就再没有人给它结账,
            # 而编码还在跑 (实测这样冻了 9.5 小时). 退化成只看存活.
            logger.exception(
                'Progress monitoring failed for adopted task %s; falling back to liveness polling', task.key
            )
            while probe():
                time.sleep(_ALIVE_POLL_SECONDS)
        finally:
            follower.close()
    settle(task, running.progress_finished(task))


def adopt_previous_tasks(attach, monitor_for=None) -> int:
    """定案已死的长任务, 收养还活着的; 返回收养数量.

    `attach(pid)` 与 `monitor_for(task)` 都由调用方注入 (节流协调器 / 进度管道),
    这样这里不依赖调度器或 ffmpeg 细节.
    """
    adopted = 0
    for task in running.all_tasks():
        if running.is_same_process(task):
            try:
                attach(task.pid)
            except Exception:  # noqa: BLE001 — 收养失败也要继续跑, 只是不节流
                logger.exception('Failed to attach throttling to adopted PID %d', task.pid)
            threading.Thread(target=_watch, args=(task, monitor_for), name=f'adopt-{task.key}', daemon=True).start()
            adopted += 1
            logger.info('Adopted running task %s (PID %d)', task.key, task.pid)
        else:
            settle(task, running.progress_finished(task))
    return adopted
