from functools import cached_property
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import List, Optional, Type

from config import CONFIG
from src import models
from src.duplicate_policy import DEFAULT_DUPLICATE_MD5, skip_terminal_duplicate
from src.progress import MediaStateProgress
from utils import exceptions
from utils.command import CommandExecutor, ProgressMonitor
from utils.file import calculate_md5
from utils.media import MEDIA_CATEGORIES, guess
from utils.process.parser import FfmpegCurrentFrameStdoutParser
from utils.progress import BaseProgress, TqdmProgress

logger = logging.getLogger()

__all__ = ['BaseMedia']


class BaseMedia:
    """Base media class."""

    _INCLUDE_TYPE = MEDIA_CATEGORIES
    _LOG_LEVEL = CONFIG.LOG_LEVEL.lower()
    _LOCK = threading.Lock()
    # APFS/HFS+ 和 Linux 的单个路径分量上限都是 255 字节, 不是 255 个字符
    NAME_MAX = 255

    _FFMPEG_BIN = (
        os.path.join(CONFIG.FFMPEG_BIN_DIR, 'ffmpeg') if CONFIG.FFMPEG_BIN_DIR else (shutil.which('ffmpeg') or 'ffmpeg')
    )
    _FFPROBE_BIN = (
        os.path.join(CONFIG.FFMPEG_BIN_DIR, 'ffprobe')
        if CONFIG.FFMPEG_BIN_DIR
        else (shutil.which('ffprobe') or 'ffprobe')
    )
    logger.debug('_FFPROBE_BIN: %s', _FFPROBE_BIN)

    _FFMPEG_PREFIX: list[str] = [
        _FFMPEG_BIN,
        '-y',
        '-loglevel',
        _LOG_LEVEL,
        # '-i', self.path,
        # "-threads", "16",
        # "-threads:v",
    ]
    _FFPROBE_PREFIX: list[str] = [_FFPROBE_BIN, '-v', _LOG_LEVEL]
    # logger.debug(("_FFMPEG_PREFIX", _FFMPEG_PREFIX))
    # logger.debug("FFMPEG: %s", " ".join(_FFMPEG_PREFIX))

    # TODO: Type[super]?
    _MEDIA_CLS: Type[models.Media] = models.Media

    @classmethod
    def reject_reason(cls, path: str) -> str | None:
        """Why path is not processable media, or None when it is.

        Single source of truth for the media filter: __init__ rejects on it, folder
        scans skip on it. One copy means the skip list and the raised exception can
        not drift apart.
        """
        if not os.path.isfile(path):
            return f'Path is not a file: {path}'
        if guess(path) not in cls._INCLUDE_TYPE:
            return f'File is not media file: {path}'
        return None

    def __init__(self, path: str, duplicate_policy: str = DEFAULT_DUPLICATE_MD5):
        super().__init__()
        path = path.strip()
        if not os.path.exists(path):
            raise FileNotFoundError(f'File not found at path: {path}')
        reason = self.reject_reason(path)
        if reason is not None:
            raise exceptions.NotMediaException(101, reason)
        logger.info('BaseMedia: %s', path)
        self.path: str = Path(path).absolute().as_posix()
        self.duplicate_policy = duplicate_policy
        self.dirname, self.title, self.ext = self.get_file_info(path)
        # title 必须是去掉扩展名的拆分值, 不能是 basename: 带上扩展名会让
        # Media.path 拼成 'clip.mp4.mp4' (不存在的路径), 那些行在重新扫描时
        # 永远找不到文件. 这里与 scan 注册 (src/mixins/db.py) 用同一套拆分值.
        self.model: models.Media = self._MEDIA_CLS.get_or_create(
            md5=self.md5, title=self.title, dirname=self.dirname, ext=self.ext, duplicate_policy=duplicate_policy
        )
        # 终态重复项 + skip 策略: 调用方 (watch/扫描) 据此不建任务, 行也不动.
        # is True 而不是直接真值: 测试替身 Mock 的属性会返回 truthy Mock.
        terminal = self.model.is_compress_terminal() if hasattr(self.model, 'is_compress_terminal') else False
        self.duplicate_skipped = skip_terminal_duplicate(duplicate_policy) and terminal is True

    def __repr__(self):
        return f'{self.__class__.__name__}({self.path})'

    @property
    def _ffmpeg_prefix(self) -> List[str]:
        return self._FFMPEG_PREFIX

    @cached_property
    def md5(self):
        """Get media file md5.

        Returns:
            [str] -- [md5]
        """
        return calculate_md5(self.path)

    @property
    def progress_list(self) -> List[BaseProgress]:
        return [
            TqdmProgress(total=self.frames_count, title=self.path),
            MediaStateProgress(total=self.frames_count, model=self.model),
        ]

    @property
    def monitor(self):
        return ProgressMonitor(FfmpegCurrentFrameStdoutParser, self.progress_list)

    @cached_property
    def frames_count(self):
        """Number of frames. Only available for video media."""
        raise NotImplementedError(f'{type(self).__name__} does not support frames_count. Use a Video instance.')

    @cached_property
    def metadata(self):
        return self.get_metadata(self.path)

    @classmethod
    def get_metadata(cls, path: str):
        """Get media file metadata.

        Arguments:
            path {[str]} -- [Media file path]

        Returns:
            [type] -- [description]
        """
        # 必须用列表, 不能拼成 shell 字符串: 文件名里的 & ( ) ' 空格会被 shell
        # 当成语法, 导致 ffprobe 以 127/解析错误失败 (见 decodable_audio_indexes)
        target = path.strip()
        command = [
            cls._FFPROBE_BIN,
            # -v error 而不是 -v quiet: 好文件不会有额外输出, 而坏文件的原因
            # (moov atom not found / Permission denied) 才不会被吞掉
            '-v',
            'error',
            '-show_format',
            '-show_streams',
            '-print_format',
            'json',
            target,
        ]
        try:
            metadata = CommandExecutor.run(command)
        except subprocess.CalledProcessError as err:
            # 文件不在了 / 读不了 ≠ "这不是媒体": 下载中途改名 / 外接卷未挂载 / SMB 抖动 /
            # ACL 受限都会走到这里, 那条路径必须保持可重试 (failed), 不能写进终态 ignored.
            # ponytail: os.access 只查权限位, 不验证能否真读 —— SMB/云盘抖动时 access 通过、
            # open 失败, 这些文件会落进 ignored 终态. 恢复路径: 内容变了就是新 md5 新行
            # (下载完成走这条, 自动重新入队); 字节没变只恢复可读性时, 默认 duplicate_md5=skip
            # 会跳过它, 需要 duplicate_md5=reprocess 才会在下一轮扫描/事件重试.
            # 升级路径: 内存里记一轮再落终态 (无需改 schema).
            if not os.path.exists(target) or not os.access(target, os.R_OK):
                raise
            # ffprobe 打不开 = 这不是能处理的媒体. 判据是内容, 不是扩展名: 扩展名只能粗筛.
            # 走到这里的路径必然已过了 reject_reason (扩展名属于某个媒体类别), 所以一律
            # 是"自称是媒体却打不开" = 损坏/截断: 要进 warning.log, 否则 ignored 是终态,
            # 用户再也看不到这个文件. 体积是最快的判别信号 (0 B 是空壳, 666 MB 是断档).
            detail = ' '.join((err.output or '').split())[:200]
            msg = f'Not processable media: {path} ({detail})'
            try:
                msg += f' [{os.path.getsize(target) / 1024**2:.1f} MB]'
            except OSError:
                pass
            logger.warning('%s', msg)
            raise exceptions.NotMediaException(101, msg) from err
        try:
            return json.loads(metadata)
        except json.JSONDecodeError:
            # stderr 可能与 stdout 合流: 从第一个 '{' 再试一次, 而不是直接把文件判死
            try:
                return json.loads(metadata[metadata.find('{') :])
            except json.JSONDecodeError as err:
                # 仍解析不出 = 探测异常, 不是"非媒体": 走可重试的 failed
                raise RuntimeError(f'Unparsable ffprobe output for {target}') from err

    @cached_property
    def width_height(self):
        raise NotImplementedError(f'{type(self).__name__} does not support width_height. Use a Video instance.')

    @cached_property
    def bitrate(self):
        raise NotImplementedError(f'{type(self).__name__} does not support bitrate. Use a Video instance.')

    @cached_property
    def duration(self):
        raise NotImplementedError(f'{type(self).__name__} does not support duration. Use a Video instance.')

    @staticmethod
    def get_file_info(path: str):
        """Get file info.: dirname, title, ext.

        Arguments:
            path {[str]} -- [File path]

        Returns:
            [tuple] -- [dirname, title, ext]
        """
        title, ext = os.path.splitext(os.path.basename(path))
        return os.path.dirname(path), title, ext[1:]

    @cached_property
    def output_path(self):
        """Media output path"""
        return self.get_output_path()

    def get_output_path(self, suffix=''):
        """媒体输出路径(代替 self.output_path)

        Keyword Arguments:
            suffix {str} -- [输出文件名后缀] (default: {''})

        Returns:
            [str] -- [媒体输出路径]
        """
        # suffix or caller function name
        suffix = suffix or sys._getframe().f_back.f_code.co_name
        tail = f'_{suffix}_{time.strftime("%Y%m%d%H%M%S", time.localtime())}.{self.ext}'
        return os.path.join(self.dirname, self.fit_filename(f'_{self.title}', tail))

    @staticmethod
    def fit_filename(title: str, tail: str) -> str:
        """拼 title + tail, 按字节把 title 截到不超过单个路径分量上限.

        素材名本身接近 255 字节时, 再追加 `-[compress.libx265.slow]_1` 会让 ffmpeg
        以 ENAMETOOLONG 退出 (外层只看到 exit status 193), 源文件永远压不了.
        """
        # clamp 到 0: suffix 本身超长时不能退化成负数切片 (那样会把整个 title 留下)
        budget = max(BaseMedia.NAME_MAX - len(tail.encode()), 0)
        if len(title.encode()) <= budget:
            return title + tail
        # 只切到完整 UTF-8 字符边界, 否则名字末尾会留半个汉字
        return title.encode()[:budget].decode('utf-8', 'ignore') + tail

    @classmethod
    def create_file_path(cls, path: str, suffix: str = '', suffix_number: int = 1, ext: Optional[str] = None):
        """Create file path.

        Arguments:
            path {[type]} -- [description]

        Keyword Arguments:
            suffix {str} -- [description] (default: {'suffix'})
            suffix_number {number} -- [description] (default: {1})

        Returns:
            [type] -- [description]
                e.g.: /Users/nut/Downloads/RS/_trim/VIDEO_trim_1.mp4
        """
        dirname, title, _ext = cls.get_file_info(path)
        ext = ext or _ext
        suffix = suffix or sys._getframe().f_back.f_code.co_name
        dirname = os.path.join(dirname, '_' + suffix)
        if not os.path.exists(dirname):
            try:
                os.mkdir(dirname)
            except FileExistsError:
                os.makedirs(dirname)
            except OSError as err:
                logger.exception(err)
                # os.makedirs(self.save_dir)
                raise err
            except Exception as err:
                logger.exception(err)
                raise err

        with cls._LOCK:
            while True:
                file_path = os.path.join(dirname, cls.fit_filename(title, f'-{suffix}_{suffix_number}.{ext}'))
                # file_path = os.path.join(dirname, f"{title}.{ext}")
                if not os.path.exists(file_path):
                    break
                suffix_number += 1
        return file_path
