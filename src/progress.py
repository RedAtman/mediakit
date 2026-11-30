"""Progress that writes the DB state, as opposed to the display-only progress bars.

Lives in src/ rather than utils/ because it is the one progress implementation
that needs the ORM model: utils/progress.py is a rendering library and should not
depend on src.models. Same reason base/media.py keeps the two apart when it builds
progress_list (TqdmProgress from utils, this from src).
"""

import time

from src.models import Media
from utils.progress import BaseProgress

__all__ = ['MediaStateProgress']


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
        self.model.update_state('compress', min(self.percent, 1.0))
