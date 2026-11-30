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

from src.models._session import session
from src.models.media import Base, Media
from src.schemas import StateChoices
from src.tasks import running
from utils import file

logger = logging.getLogger()

__all__ = ['adopt_previous_tasks', 'settle']

# 收养后多久看一次进程是否还在: 编码以分钟计, 没必要更密
_ALIVE_POLL_SECONDS = 2.0


def settle(task, ok: bool):
    """把一个已结束的长任务写回 media 行, 然后清掉登记."""
    media = None
    with session(Base.metadata) as s:
        media = s.query(Media).filter(Media.md5 == task.key).first()
        if media is not None:
            # update_state 自己开 session: 先把这边摘掉, 否则 SQLAlchemy 报
            # "already attached to session"
            s.expunge(media)
    if media is None:
        logger.warning('Adopted task %s has no media row; dropping it', task.key)
    else:
        media.update_state('compress', StateChoices.finished if ok else StateChoices.failed)
    if ok:
        try:
            file.soft_remove(task.input_path)
        except OSError as err:
            logger.warning('soft_remove(%s) failed: %s', task.input_path, err)
    running.forget(task.key)
    logger.info('Settled adopted task %s: %s', task.key, 'finished' if ok else 'failed (will retry)')


def _watch(task) -> None:
    while running.is_same_process(task):
        time.sleep(_ALIVE_POLL_SECONDS)
    settle(task, running.progress_finished(task))


def adopt_previous_tasks(attach) -> int:
    """定案已死的长任务, 收养还活着的; 返回收养数量.

    `attach(pid)` 由调用方提供 (通常是 CPU 节流协调器), 这样这里不依赖调度器/节流层.
    """
    adopted = 0
    for task in running.all_tasks():
        if running.is_same_process(task):
            try:
                attach(task.pid)
            except Exception:  # noqa: BLE001 — 收养失败也要继续跑, 只是不节流
                logger.exception('Failed to attach throttling to adopted PID %d', task.pid)
            threading.Thread(target=_watch, args=(task,), name=f'adopt-{task.key}', daemon=True).start()
            adopted += 1
            logger.info('Adopted running task %s (PID %d)', task.key, task.pid)
        else:
            settle(task, running.progress_finished(task))
    return adopted
