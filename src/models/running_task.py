"""A long-running ffmpeg the daemon spawned and may later have to adopt.

为什么需要这张表: daemon 重启不该打断正在编码的文件. ffmpeg 是 mediakit 的
子进程, 而进度管道握在 daemon 手里 —— daemon 一退, 子进程下一次写进度就 EPIPE 退出.
要让它活过重启, 就必须在 spawn 时把"谁在写哪个产出物"落盘, 之后由新的 daemon
按 pid + 进程启动时间收养 (只对 pid 会踩到 pid 复用).

表里的一行 = "这个产出物有一个活着的进程在写". 二次编码、收养、完成判定都以它为准.
"""

from datetime import datetime

from sqlalchemy import Column, DateTime, Float, Integer, String

from .media import Base

__all__ = ['RunningTask']


class RunningTask(Base):
    __tablename__ = 'running_task'

    # 输入文件的 md5: 跨重启稳定, 且与 media 行一一对应
    key = Column(String, primary_key=True, nullable=False)
    input_path = Column(String, nullable=False)
    output_path = Column(String, nullable=False)
    pid = Column(Integer, nullable=False)
    # 进程启动时间 (unix 秒). 单靠 pid 收养会在 pid 复用时认错进程
    pid_create_time = Column(Float, nullable=False)
    # ffmpeg -progress 的输出文件; 收养后从 progress_path 续读
    progress_path = Column(String, nullable=False)
    stderr_path = Column(String, nullable=False)
    started_at = Column(DateTime, default=datetime.utcnow)
