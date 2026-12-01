from logging import LogRecord, StreamHandler
import logging.handlers
from pprint import pformat
import sys
import time
from typing import Any, Callable, Dict, Tuple

__all__ = ['JsonHandler', 'SafeTimedRotatingFileHandler']


class JsonHandler(StreamHandler):
    def __init__(self, *args: Tuple[Any, ...], lexer: Callable[..., Any] = pformat, **kwargs: Dict[str, Any]):
        super().__init__(*args, **kwargs)
        self.lexer: Callable[..., Any] = lexer

    def emit(self, record: LogRecord) -> None:
        if record.msg and isinstance(record.msg, (dict, list)):
            record.msg = self.lexer(record.msg)
        super().emit(record)
        # _dict = {}
        # for attr in filter(lambda attr: not attr.endswith("__"), dir(record)):
        #     _dict[attr] = record.__getattribute__(attr)
        # del _dict["getMessage"]
        # pprint(_dict)


if __name__ == '__main__':
    import logging.config

    logging.config.dictConfig(
        {
            'version': 1,
            'disable_existing_loggers': False,
            'handlers': {
                'json': {
                    'level': 'DEBUG',
                    # "class": "base.__.__getattribute__.JsonHandler",
                    '()': JsonHandler,
                }
            },
            'loggers': {'': {'handlers': ['json'], 'level': 'DEBUG'}},
        }
    )
    logger = logging.getLogger()
    logger.debug('Hello, world!')
    # logger.info("Hello, world!")
    logger.info(logger.__dict__)
    # logger.warning("Hello, world!")
    # logger.error("Hello, world!")
    # logger.critical("Hello, world!")
    # logger.exception("Hello, world!")


class SafeTimedRotatingFileHandler(logging.handlers.TimedRotatingFileHandler):
    """轮转失败 (磁盘满) 时继续写当前文件, 并且只偶尔提醒一次.

    `TimedRotatingFileHandler.doRollover()` 要 rename 当前文件; 卷写满时 os.rename 抛
    `OSError(ENOSPC)`, logging 把它转成 emit 异常, 之后每条记录都丢. 实测 2026-12-01:
    文件日志从 00:40 起静默 9 小时 (只有已打开的 stderr 还在输出), 让存储故障看起来像
    程序卡死. 轮转的下一次 emit 会再次尝试, 空间恢复后自动回到正常轮转, 无需重启.
    """

    _warn_interval = 60.0

    def doRollover(self):
        try:
            super().doRollover()
        except OSError as err:
            # doRollover 在 rename 之前就 close 了 stream; 不重新打开的话, 之后每条
            # 记录都会以 "I/O operation on closed file" 丢掉.
            if self.stream is None:
                self.stream = self._open()
            now = time.monotonic()
            # 直接写 stderr 而不是 logger: 出问题的正是日志输出链路本身, 再走 logging
            # 只会把同一条错误丢在一个已经坏掉的 handler 上.
            if now - getattr(self, '_warned_at', -1e9) >= self._warn_interval:
                self._warned_at = now
                print(
                    f'[logger] rotation of {self.baseFilename} failed ({err}); still appending to the current file',
                    file=sys.stderr,
                )
