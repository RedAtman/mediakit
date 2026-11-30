"""Repository for `RunningTask`: which long encodes are alive right now.

唯一消费者是"收养"路径 (daemon 重启后接手仍在跑的 ffmpeg) 与"别压两遍"的闸门.
这里只做六件事: 登记 / 列全量 / 活键集合 / 销毁 / 判断"这个 pid 还是当初那个进程吗"
/ 判断进度是否已跑完. 其中 pid 判断是 pid 复用的唯一防线.
"""

from datetime import datetime
import logging

import psutil

from src.models._session import session
from src.models.running_task import Base, RunningTask
from utils.file import read_tail

logger = logging.getLogger()

__all__ = ['all_tasks', 'begin', 'forget', 'is_same_process', 'live_keys', 'progress_finished']

# create_time 的浮点误差容忍 (psutil 给的是秒, 精度到 0.01)
_CREATE_TIME_TOLERANCE = 0.05


def begin(key: str, input_path: str, output_path: str, pid: int, progress_path: str, stderr_path: str) -> None:
    """登记一个刚开始的编码. create_time 当场取: 这是以后认人的唯一凭据."""
    create_time = psutil.Process(pid).create_time()
    with session(Base.metadata) as s:
        s.merge(
            RunningTask(
                key=key,
                input_path=input_path,
                output_path=output_path,
                pid=pid,
                pid_create_time=create_time,
                progress_path=progress_path,
                stderr_path=stderr_path,
                started_at=datetime.utcnow(),
            )
        )
        s.commit()


def all_tasks() -> list[RunningTask]:
    with session(Base.metadata) as s:
        return list(s.query(RunningTask).all())


def forget(key: str) -> None:
    with session(Base.metadata) as s:
        s.query(RunningTask).filter(RunningTask.key == key).delete()
        s.commit()


def is_same_process(task: RunningTask) -> bool:
    """这个 pid 现在还是当初那个进程吗.

    进程已经不在了 -> False; pid 被别的进程复用 -> create_time 不会吻合 -> False.
    """
    try:
        create_time = psutil.Process(task.pid).create_time()
    except psutil.NoSuchProcess:
        return False
    except psutil.Error as err:  # AccessDenied 等: 不能证明是活的, 按不在处理
        logger.debug('Cannot inspect PID %d: %s', task.pid, err)
        return False
    return abs(create_time - task.pid_create_time) <= _CREATE_TIME_TOLERANCE


def live_keys() -> set[str]:
    """所有"正被活着的进程写着"的任务键. 扫描积压时一次取完, 别每条 media 查一次."""
    return {task.key for task in all_tasks() if is_same_process(task)}


def progress_finished(task: RunningTask) -> bool:
    """进度文件里是否出现了 `progress=end`（ffmpeg 正常跑完会写这个终块）.

    非子进程拿不到 waitpid, 这是"它到底成功了吗"的唯一线索; 产物是否可解码由调用方
    再确认一次, 两者都满足才算成功.
    """
    return 'progress=end' in read_tail(task.progress_path)
