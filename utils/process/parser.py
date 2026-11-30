import abc
import logging
import os
import re
import time
from typing import IO, Callable

logger = logging.getLogger()


class BaseStdoutParser:
    def __init__(self, stdout: IO[str]):
        self.stdout: IO[str] = stdout

    def parse(self):
        while self.stdout.readable():
            line = self.stdout.readline()
            if not line:
                break
            # logger.debug(line)
            # sys.stdout.write(line)
            # sys.stdout.flush()
            current = self.parse_stdout_line(line)
            if current:
                yield int(current)

    @abc.abstractmethod
    def parse_stdout_line(self, stdout_line: str) -> int:
        raise NotImplementedError


class FfmpegCurrentFrameStdoutParser(BaseStdoutParser):
    def parse_stdout_line(self, stdout_line: str):
        current = re.findall(r'frame=\s*(\d+)', stdout_line)
        if current:
            return current[-1]


class FollowingFile:
    """把一个**还在增长**的文件当成可读流, 接口与 `IO[str]` 对齐到 parser 需要的程度.

    为什么需要: daemon 重启不该打断正在编码的 ffmpeg, 所以 `-progress pipe:1` 改成
    `-progress file:<path>` —— 管道握在 daemon 手里, daemon 一退, 子进程下一次写进度
    就 EPIPE. 文件没这个问题, 但 `BaseStdoutParser` 只会 `readline()`, 到 EOF 就停,
    所以这里在 EOF 处阻塞到"有下一行"或"进程已结束且已追平".
    """

    def __init__(self, path: str, is_running: Callable[[], bool], poll_interval: float = 0.05):
        self.path = path
        self._is_running = is_running
        self._poll_interval = poll_interval
        self._fh: IO[str] | None = None

    def readable(self) -> bool:
        return True

    def readline(self) -> str:
        if self._fh is None:
            self._open()
        while True:
            line = self._fh.readline()
            if line:
                return line
            if not self._is_running():
                # 进程退出后仍可能有尾巴没读完
                rest = self._fh.read()
                return rest
            time.sleep(self._poll_interval)

    def _open(self) -> None:
        # 文件可能还没被 ffmpeg 创建出来: 等它出现, 但进程死了就不再等
        while True:
            try:
                self._fh = open(self.path, encoding='utf-8', errors='replace')
                return
            except FileNotFoundError:
                if not self._is_running():
                    self._fh = open(os.devnull, encoding='utf-8')
                    return
                time.sleep(self._poll_interval)

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
