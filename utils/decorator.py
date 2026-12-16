import datetime
import functools
import logging
import os
import threading
import time
from typing import Any, Callable

from utils import exceptions, file
from utils.command import CommandExecutor
from utils.response import Result, ResultStatus

logger = logging.getLogger()

__all__ = ['timer', 'exception', 'execute']


def timer(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrap(self, *args, **kwargs):
        start_time = time.time()
        logger.debug('Task start(%s): %s, %s', fn.__name__, start_time, datetime.datetime.now())
        result = fn(self, *args, **kwargs)
        cost_seconds = time.time() - start_time
        logger.info(
            f'Process: %s, Thread: %s, <Task (%s) finished!!!>. Time cost: %s(s), %s',
            os.getpid(),
            threading.current_thread().name,
            fn.__name__,
            cost_seconds,
            datetime.timedelta(seconds=cost_seconds),
        )
        return result

    return wrap


class exception:
    def __init__(self, fn):
        self.fn = fn

    def __call__(self, *args: Any, **kwargs: Any):
        try:
            data = self.fn(*args, **kwargs)
            result = Result(0, data=data)
            return result
        except KeyboardInterrupt as err:
            logger.exception(err)
            result = Result(ResultStatus.KEYBOARD_INTERRUPT, msg=err)
            return result
        except exceptions.NotMediaException as err:
            # 探测不到元信息 = 这不该被当成媒体: 不是失败, 不重试, 不输出 traceback
            media = getattr(self.fn, '__self__', None)
            data = {'media': media} if media else None
            # 检测点 (BaseMedia.get_metadata) 已按"是否自称媒体"分好级别并打过日志, 这里只留 trace
            logger.debug('Not processable media: %s', err.msg)
            return Result(ResultStatus.NOT_MEDIA, data=data, msg=err.msg)
        except Exception as err:
            logger.exception(err)
            media = getattr(self.fn, '__self__', None)
            data = {'media': media} if media else None
            result = Result(1, data=data, msg=str(err))
            return result

    def __get__(self, obj, obj_type):
        return functools.partial(self.__call__, obj)


def execute(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrap(self, *args, **kwargs):
        timeout = kwargs.pop('timeout', None)
        media, command, new_file_path = fn(self, *args, **kwargs)
        # 任务键取库里已有的 md5: 不额外读文件, 且跨重启稳定 (收养靠它认人).
        media_md5 = getattr(getattr(media, 'model', None), 'md5', None)
        if new_file_path and media_md5:
            # 有产出文件 = 长任务 (压缩/转码/切片): 脱手跑, 这一层负责"怎么投递",
            # 所以管道/文件的差异不外泄到命令构造方 —— `-progress pipe:1` 仍照写,
            # 由 CommandExecutor 改写成文件.
            result = CommandExecutor.run_detached(
                command,
                getattr(self, 'monitor', None),
                key=media_md5,
                input_path=media.path,
                output_path=new_file_path,
                timeout=timeout,
            )
        else:
            result = CommandExecutor.run(command, getattr(self, 'monitor', None), timeout=timeout)
        # 产物是 ffmpeg 新写的文件: Finder 里的 Modified / Where from / 标签 全靠这一步带回
        source_path = getattr(media, 'path', None)
        if new_file_path and source_path and source_path != new_file_path:
            file.preserve_file_metadata(source_path, new_file_path)
        return {'media': media, 'new_file_path': new_file_path, 'result': result}

    return wrap
