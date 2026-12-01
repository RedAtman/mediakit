"""轮转失败不能永久丢掉文件日志 (磁盘满时实测静默 9 小时)."""

import logging
from pathlib import Path
import unittest.mock as mock

from utils.logger.handlers import SafeTimedRotatingFileHandler


def _logger(tmp_path: Path, name: str) -> tuple[logging.Logger, SafeTimedRotatingFileHandler]:
    handler = SafeTimedRotatingFileHandler(str(tmp_path / 'app.log'), when='S', interval=1, backupCount=1)
    handler.setFormatter(logging.Formatter('%(message)s'))
    logger = logging.getLogger(name)
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger, handler


def test_rollover_failure_keeps_appending(tmp_path):
    logger, handler = _logger(tmp_path, 'rotate-fail')
    logger.info('before')

    with mock.patch('os.rename', side_effect=OSError(28, 'No space left on device')):
        handler.doRollover()  # 不应抛
        logger.info('after failure')  # 仍必须落盘

    handler.close()
    text = (tmp_path / 'app.log').read_text()
    assert 'before' in text
    assert 'after failure' in text, '轮转失败后日志被丢掉了'


def test_rollover_failure_warns_once_per_window(tmp_path, capsys):
    _logger_obj, handler = _logger(tmp_path, 'rotate-warn')

    with mock.patch('os.rename', side_effect=OSError(28, 'No space left on device')):
        handler.doRollover()
        handler.doRollover()  # 同一窗口内不再重复提示

    handler.close()
    err = capsys.readouterr().err
    assert err.count('rotation of') == 1, f'应当只提示一次, 实际: {err!r}'


def test_every_file_handler_uses_the_safe_variant():
    """配置里每个写文件的 handler 都必须指向 Safe 版.

    这一条同时盯住三件事: dictConfig 的点分类名没写错 (写错会在 import 期就抛)、
    `utils/logger/handlers.py` 没被改名、以及 frozen 包里的 hiddenimports 跟得上
    (点分名字静态分析看不见, 见 mediakit.spec).
    """
    from utils.logger.init import LOG_CONFIG

    file_handlers = {name: cfg for name, cfg in LOG_CONFIG['handlers'].items() if cfg.get('filename')}
    assert file_handlers, '一个有文件输出的 handler 都没找到, 配置写错了?'

    for name, cfg in file_handlers.items():
        assert cfg['class'] == 'utils.logger.handlers.SafeTimedRotatingFileHandler', f'{name}: {cfg["class"]}'
