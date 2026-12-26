import logging
import operator as _operator
import os
from pprint import pformat
import sys
from typing import Any, Callable

from .formatters import Color, LevelColor

__all__ = ['RelativePathFilter', 'RelPathFilter', 'JsonFilter', 'ColorFilter', 'LevelMatchFilter']


logger = logging.getLogger(__name__)

# 模块加载时缓存 cwd: EMFILE 下 os.getcwd() 在 macOS 上要 open('.') 占一个 fd,
# 每次写日志都临时取 cwd 会把日志链路变成 fd 耗尽时的二次故障源.
# cwd 已删除/不可访问时模块导入也不能崩, 退回 None (绝对路径只原样输出).
try:
    _CWD: str | None = os.getcwd()
except OSError:
    _CWD = None


class RelativePathFilter(logging.Filter):
    def filter(self, record):
        pathname = record.pathname
        record.relativepath = None
        abs_sys_paths = map(os.path.abspath, sys.path)
        for path in sorted(abs_sys_paths, key=len, reverse=True):
            if not path.endswith(os.sep):
                path += os.sep
            if pathname.startswith(path):
                record.relativepath = os.path.relpath(pathname, path)
                break
        return True


class RelPathFilter(logging.Filter):
    def filter(self, record: logging.LogRecord):
        pathname = record.pathname
        try:
            # frozen bundle 里的 co_filename 可能是相对路径; 直接调
            # os.path.relpath(pathname) 会对相对路径调 abspath -> os.getcwd(),
            # 在 fd 耗尽时让这次日志自己抛 OSError, 把真正的错误上报全部吞掉.
            if os.path.isabs(pathname):
                record.relpath = pathname if _CWD is None else os.path.relpath(pathname, _CWD)
            else:
                record.relpath = os.path.normpath(pathname)
        except OSError, ValueError:
            record.relpath = pathname
        return True


class JsonFilter(logging.Filter):
    def __init__(self, *args, lexer: Callable[..., Any] = pformat, **kwargs):
        super().__init__(*args, **kwargs)
        self.lexer: Callable[..., Any] = lexer

    def filter(self, record: logging.LogRecord):
        if record.msg and isinstance(record.msg, (dict, list)):
            record.msg = self.lexer(record.msg)
        return True


class ColorFilter(logging.Filter):
    # TODO: Currently, configuration is only supported in one formatter.

    FORMAT_PATTERN = f'[%(levelname)s]%(pathname)s:%(lineno)d: %(funcName)s: %(message)s'

    def __init__(self, *args, lexer: Callable[..., Any] = pformat, **kwargs):
        super().__init__(*args, **kwargs)
        self.lexer: Callable[..., Any] = lexer

    def filter(self, record: logging.LogRecord) -> bool:
        level_color_num = getattr(LevelColor, record.levelname, LevelColor.DEFAULT)
        record.levelname = Color(level_color_num).format(record.levelname, bold=True)
        record.pathname = Color.GREY_OK.format(record.pathname)
        # if record.msg and isinstance(record.msg, (dict, list)):
        #     record.msg = "\n" + self.lexer(record.msg)
        # else:
        #     record.msg = Color(level_color_num).format(record.msg)
        record.msg = Color(level_color_num).format(record.msg)
        return True


class LevelMatchFilter(logging.Filter):
    def __init__(self, level: str, operator: str):
        self.level: str = level
        self.levelno: int = logging.getLevelName(level.upper())
        # Comparison Operations: eq, ne, lt, le, gt, ge
        operator_fuc = getattr(_operator, operator)
        if not operator_fuc:
            raise ValueError(f'Invalid operator: {operator}, must be one of: eq, ne, lt, le, gt, ge')
        assert isinstance(operator_fuc, type(_operator.eq))
        self.operator = operator_fuc

    def filter(self, record: logging.LogRecord):
        if self.operator(record.levelno, self.levelno):
            return True
        return False


if __name__ == '__main__':
    import logging.config

    LOGGING_CONFIG = {
        'version': 1,
        'disable_existing_loggers': True,
        'formatters': {'simple': {'format': '%(asctime)s - %(name)s - %(levelname)s - %(message)s'}},
        'filters': {
            'debug': {'()': LevelMatchFilter, 'level': 'debug', 'operator': 'eq'},
            'info': {'()': LevelMatchFilter, 'level': 'info', 'operator': 'eq'},
            'warning': {'()': LevelMatchFilter, 'level': 'warning', 'operator': 'eq'},
        },
        'handlers': {
            'debug': {
                'class': 'logging.FileHandler',
                'filename': 'debug.log',
                'level': 'DEBUG',
                'filters': ['debug'],
                'formatter': 'simple',
            },
            'info': {
                'class': 'logging.FileHandler',
                'filename': 'info.log',
                'level': 'INFO',
                'filters': ['info'],
                'formatter': 'simple',
            },
            'warning': {
                'class': 'logging.FileHandler',
                'filename': 'warning.log',
                'level': 'WARNING',
                'filters': ['warning'],
                'formatter': 'simple',
            },
        },
        'root': {'handlers': ['debug', 'info', 'warning'], 'level': 'DEBUG'},
    }

    logging.config.dictConfig(LOGGING_CONFIG)
    logger = logging.getLogger('test')
    logger = logging.getLogger(__name__)
    logger.debug('This is a debug message')
    logger.info('This is an info message')
    logger.warning('This is a warning message')
    logger.error('This is an error message')
    logger.critical('This is a critical message')
