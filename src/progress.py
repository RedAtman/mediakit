"""Progress that writes the DB state, as opposed to the display-only progress bars.

Lives in src/ rather than utils/ because it is the one progress implementation
that needs the ORM model: utils/progress.py is a rendering library and should not
depend on src.models. Same reason base/media.py keeps the two apart when it builds
progress_list (TqdmProgress from utils, this from src).
"""

import logging
import time

from sqlalchemy.exc import SQLAlchemyError

from src.models import Media
from src.models.media import MediaRowMissing
from utils.logger.text import one_line
from utils.progress import BaseProgress

logger = logging.getLogger()

__all__ = ['MediaStateProgress']

# 写库失败 (磁盘满 / DB 打不开) 会持续发生: 每条都打会淹没日志, 不打就完全不可见.
# 限流到每 60 秒一条, 并带上累计次数 —— 这条 WARNING 在默认 LOG_LEVEL=WARNING 下可见.
_FAILURE_WARN_INTERVAL = 60.0
_failure_count = 0
_last_failure_warn_at = -1e9


def _report_write_failure(err: BaseException) -> None:
    global _failure_count, _last_failure_warn_at
    _failure_count += 1
    now = time.monotonic()
    if now - _last_failure_warn_at < _FAILURE_WARN_INTERVAL:
        return
    _last_failure_warn_at = now
    try:
        logger.warning(
            'Storage not writable (%d failure(s) since last report): %s; progress updates paused, encoding continues',
            _failure_count,
            one_line(err),
        )
    except Exception:  # noqa: BLE001 — 上报失败 (如 EMFILE 下日志 filter/handler 抛错) 不得杀死监视线程
        return
    _failure_count = 0


class MediaStateProgress(BaseProgress):
    """把进度写进 media 行; 落库节奏由**时间**兜底, 不只靠 0.1% 步进.

    步进粒度对长片太粗: 总帧 270486 的片子, 0.1% 是 271 帧, 而输出只有 0.66fps ->
    两次写入间隔 ~7 分钟. 观测者 (以及 `mediakit` 的命令行查询) 会认为进度卡死.
    """

    # 再长的片子也至少这么久落一次库
    EMIT_INTERVAL = 15.0

    def __init__(self, total: int, model: Media):
        super().__init__(total)
        self.model = model
        self._last_emit_at = 0.0

    def __after_percent_change__(self, value: float):
        now = time.monotonic()
        if now - self._last_emit_at >= self.EMIT_INTERVAL:
            self._last_emit_at = now
            self.run()

    def __after_percent_step__(self):
        # 走时间节流就够了; 留着空实现是因为基类在步进时会调它
        pass

    def run(self):
        # percent = 当前帧 / 源帧数; 而 compress 会强制 -r 24, 低帧率源(如 10fps 延时)
        # 的输出帧数会超过分母, 算出 >1 的比值. 这里夹到 [0,1] 而不是让
        # State.compress (ge=-2, le=2) 抛 ValidationError 把整次压缩弄挂.
        try:
            self.model.update_state('compress', min(self.percent, 1.0))
        except (SQLAlchemyError, OSError, MediaRowMissing) as err:
            # 磁盘满 / DB 打不开 / 行已被删 (MediaRowMissing): 让读取循环继续跑,
            # 下一次写入成功时进度自然续上.
            # 抛出去会穿透 monitor.run 杀死读取线程 —— 实测冻结 9.5 小时且不可见.
            _report_write_failure(err)
