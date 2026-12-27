"""What a finished compress task means for the media row.

Both the folder scheduler (one-shot batch) and the watcher (per-file) run
compress through the same middleware, then each had its own copy of "result == 0
-> finished + soft_remove, otherwise failed". Two copies of a state machine drift;
the DB row is the thing that cannot be allowed to disagree with itself, so the
decision lives here.
"""

import logging

from src.schemas import StateChoices
from utils import file
from utils.logger.text import one_line
from utils.response import ResultStatus

logger = logging.getLogger()

__all__ = ['mark_compress_outcome']


def mark_compress_outcome(result) -> bool:
    """Apply one compress task's result to its media row.

    Returns True when the result carried a media row, False when there was nothing
    to settle (the caller usually does its own bookkeeping either way).
    """
    media = result.data.get('media') if getattr(result, 'data', None) else None
    if media is None:
        return False

    if result == 0:
        try:
            media.model.update_state('compress', StateChoices.finished)
        except Exception as exc:
            # 状态没写进去就**不能**动源文件: 否则源文件消失了、状态还停在中间值,
            # 那一行再也查不到对应文件 (实测 2026-12-08 留下两条这样的僵尸行).
            logger.error(
                'update_state(finished) raised %s: %s; leaving %s in place so the row stays retryable',
                type(exc).__name__,
                # SQLAlchemy 的错误串本身是三行; 这里的 exc 基本就是它 -> 压成一行给运维 grep
                one_line(exc),
                media.path,
            )
            return True
        try:
            # 压缩产物已重命名, 原始文件移到 .removed/ 以便回滚
            file.soft_remove(media.path)
        except Exception as exc:
            logger.error('soft_remove(%s) raised %s: %s', media.path, type(exc).__name__, exc)
    elif result == ResultStatus.NOT_MEDIA:
        # ffprobe 打不开: 终态 ignored; 默认 skip 策略下下一轮扫描/事件都会跳过它 (文件原地留着),
        # 只有 duplicate_md5="reprocess" 才会在下一轮重新调度并再次探测
        try:
            media.model.update_state('compress', StateChoices.ignored)
        except Exception as exc:
            logger.error('update_state(ignored) raised %s: %s', type(exc).__name__, exc)
    else:
        try:
            media.model.update_state('compress', StateChoices.failed)
        except Exception as exc:
            logger.error('update_state(failed) raised %s: %s', type(exc).__name__, exc)
    return True
