import functools
import json
import logging
import os
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, Generator, List, Type

from base.audio import Audio
from base.folder import BaseFolder
from base.media import BaseMedia
from base.video import Video
from config import CONFIG
from src.duplicate_policy import DEFAULT_DUPLICATE_MD5, skip_terminal_duplicate
from src.mixins.db import SqlAlchemyFolderMixin
from utils import decorator, exceptions, executor, response
from utils.command import CommandExecutor
from utils.tools import Dict2Obj

logger = logging.getLogger()

# 唯一能把 --type 字符串映射到实现的地方. 换成静态表是因为 import_module(f'base.{media_type}')
# 让 PyInstaller 之类的静态分析看不见, 只能靠手工维护 hiddenimports
MEDIA_CLASSES: Dict[str, Type[BaseMedia]] = {'video': Video, 'audio': Audio}


def _default_duplicate_policy(_path: str) -> str:
    return DEFAULT_DUPLICATE_MD5


def make_media(folder, path):
    """Construct media for a path, or None if the file is unprocessable (missing/not media)."""
    policy_for = getattr(folder, 'duplicate_policy_for', None) or _default_duplicate_policy
    try:
        return folder.MEDIA_CLS(path, duplicate_policy=policy_for(path))
    except (exceptions.NotMediaException, OSError) as exc:
        # 文件不在 (被移走 / 卷未挂载) 不等于"坏媒体": 这是可能恢复的, 不该每轮扫描刷
        # WARNING. 真正不可处理 (目录、扩展名不对) 仍然告警.
        if not os.path.exists(path):
            logger.debug('Skipping missing media: %s: %s', path, exc)
        else:
            logger.warning('Skipping unprocessable media: %s: %s', path, exc)
        return None


class Folder(BaseFolder, SqlAlchemyFolderMixin):
    def __init__(self, path: str, media_type: str = 'video', duplicate_policy_for: Callable[[str], str] | None = None):
        super().__init__(path)
        self.media_type: str = media_type
        self.MEDIA_CLS: Type[BaseMedia] = self.media_cls(media_type)
        self.duplicate_policy_for: Callable[[str], str] = duplicate_policy_for or _default_duplicate_policy

    @staticmethod
    def media_cls(media_type: str = 'video'):
        # 静态表而不是 import_module(f'base.{media_type}'): --type 是运行期字符串,
        # 动态导入静态分析看不见, PyInstaller 得手工补 hiddenimports.
        try:
            return MEDIA_CLASSES[media_type]
        except KeyError:
            raise NotImplementedError(f'{media_type} is not in base.')

    @functools.cached_property
    def medias(self):
        return self.medias_(
            self.path, media_type=self.MEDIA_CLS.__name__.lower(), duplicate_policy_for=self.duplicate_policy_for
        )

    @classmethod
    # @functools.cache
    def medias_(
        cls, path: str, media_type: str = 'video', duplicate_policy_for: Callable[[str], str] | None = None
    ) -> Generator[BaseMedia, Any, None]:
        MEDIA_CLS: Type[BaseMedia] = cls.media_cls(media_type)
        folder = SimpleNamespace(
            MEDIA_CLS=MEDIA_CLS, duplicate_policy_for=duplicate_policy_for or _default_duplicate_policy
        )
        for file in cls.get_files(path):
            if MEDIA_CLS.reject_reason(file) is not None:
                continue
            media = make_media(folder, file)
            if media is not None:
                yield media

    def compress_row_candidates(self):
        """Rows in this folder eligible for compress under the duplicate-md5 policy.

        skip keeps SQL filtering (QUERY_UNPROCESSED); reprocess needs terminal rows
        too, so it selects all rows in the folder. The policy is uniform for direct
        files of one folder because resolver entries are directory prefixes.
        """
        policy = self.duplicate_policy_for(self.abspath)
        query_key = 'QUERY_UNPROCESSED' if skip_terminal_duplicate(policy) else 'QUERY_BY_FOLDER'
        query = self.get_query_statement(query_key)
        if not isinstance(query, self.VALID_QUERY_TYPE):
            raise ValueError('Invalid query statement')
        result = self.query(query)
        assert isinstance(result, response.Result)
        if result.code != response.ResultStatus.SUCCESS:
            raise RuntimeError(f'Failed to query compress candidates: {result.msg}')
        return list(result.data or [])

    def run(self, media_method: str):
        return self.run_(media_method, path=self.path, media_type=self.media_type)

    @classmethod
    def run_(
        cls,
        media_method: str,
        *args: Any,
        path: str = CONFIG.MEDIA_FILE_FOLDER,
        media_type: str = 'video',
        max_workers: int = CONFIG.MAX_WORKERS,
        callback_list: List[Callable[..., Any]] = [],
        **kwargs: Dict[str, Any],
    ):
        """Run the specified method of all media in the folder.

        Arguments:
            media_method {str} -- [media method name]
            path {str} -- [folder path] (default: {CONFIG.MEDIA_FILE_FOLDER})
            media_type {str} -- [media type] (default: {'video'})
            max_workers {int} -- [max_workers] (default: {CONFIG.MAX_WORKERS})
            callback_list {List[Callable[..., Any]]} -- [callback function list] (default: {[]})

        Returns:
            [list] -- [The return value of each media method]
            e.g.: [
                {
                    code: <ResultStatus.SUCCESS: 200>,
                    msg: 'Success',
                    data: {},
                },
            ]

        Usage:
        e.g.:
            Folder.run_(
                'compress',
                *args,
                callback_list=[callback, ],
                **kwargs,
            )
        """
        MEDIA_CLS: Type[BaseMedia] = cls.media_cls(media_type)
        _media_method = getattr(MEDIA_CLS, media_method, None)
        if _media_method is None:
            raise NotImplementedError(f'{MEDIA_CLS} has not implemented {media_method} method.')
        if not isinstance(_media_method, Callable):
            raise TypeError(f'{MEDIA_CLS} has not implemented {_media_method} method.')
        tasks = [getattr(media, media_method) for media in cls.medias_(path, media_type)]
        logger.debug(('run_', MEDIA_CLS, tasks, type(tasks), path, media_type, callback_list))
        return cls.run___(*args, tasks=tasks, max_workers=max_workers, callback_list=callback_list, **kwargs)

    @staticmethod
    def run___(
        *args: Any,
        tasks: List[Callable] = [],
        max_workers: int = CONFIG.MAX_WORKERS,
        callback_list: List[Callable[..., Any]] = [],
        **kwargs: Dict[str, Any],
    ):
        task_manager = executor.TaskManager(max_workers)
        task_manager.submit_all(tasks, *args, callback_list=callback_list, **kwargs)
        # 结果按完成顺序收集, 每个 Future 消费完即释放 (见 TaskManager.results)
        return list(task_manager.results())

    @property
    def meta(self):
        return Dict2Obj(self.read_meta(self.path))

    @staticmethod
    def read_meta(path: str) -> Dict[str, str]:
        """Read media meta from meta.json under the folder.

        Arguments:
            path {str} -- [folder path]

        Returns:
            [dict] -- [media meta]
            e.g.: {
                "video": {
                    "path": "20210831_ProRes-444_BT2020L_OriRes_25_UHQ_mb05.mov",
                    "title": "20210831_中国北京天坛祈年殿",
                    "artist": "aQuantum,一枚量子",
                    "category": "time_lapse",
                    "camera": "sony_a7r2",
                    "lens": "laowa_12mm_f2.8",
                    "keywords": "天坛,祈年殿,北京,中国,中国北京,中国"
                },
                "resolution": "4k",
                "reverse": False,
                "crop": {
                    "w": 4096,
                    "h": 2160,
                    "x": 0,
                    "y": 100
                },
                "audio": {
                    "path": "/Users/nut/Downloads/Illuminate (Trailer Music) - Dirk Leupolz.mp3",
                    "defer": 15.3,
                    "fade_duration": 1
                },
                "watermark": {
                    "path": "/Users/nut/Dropbox/pic/logo/aQuantum/aQuantum_white.png",
                    "transparent": 0.3
                }
            }
        """
        if not os.listdir(path).count('meta.json'):
            raise FileNotFoundError(f'File not found: {path}/meta.json')
        try:
            with open(os.path.join(path, 'meta.json'), 'r', encoding='utf-8') as fd:
                content = fd.read()
                return json.loads(content).get('video', {})
        except Exception as err:
            logger.exception(err)
            raise err

    @decorator.timer
    def trim(
        self,
        files: List[Dict[str, Any]],
        callback_list: List[Callable[..., Any]] = [],
        max_workers: int = CONFIG.MAX_WORKERS,
    ):
        self._trim(files, callback_list, max_workers)

    @classmethod
    def _trim(
        cls,
        files: List[Dict[str, Any]] = [],
        callback_list: List[Callable[..., Any]] = [],
        max_workers: int = CONFIG.MAX_WORKERS,
    ):
        """Multi-process batch file trim.

        Arguments:
            files {[list]} -- [A list of dictionaries containing the path and trim_times of the file to be trimmed]
                e.g.: [
                    {
                        'path': '/usr/media/1.mp4',
                        'trim_times': (
                            ("00:50:22", "01:03:27"),
                            ("01:19:39", "01:37:04"), ...
                        )
                    },
                ]
            callback_list {[list]} -- [A list of callback function names after the file is trimmed] (default: {None})
        """
        callback_list = callback_list or []
        task_manager = executor.TaskManager(max_workers)
        # TODO: use task_manager.submit_all
        with task_manager.executor:
            for file in files:
                suffix_number = 0
                for _time in file.get('trim_times'):
                    suffix_number += 1
                    try:
                        media = cls(file.get('path'))
                        task_manager.submit(getattr(media, 'trim'), time=_time, suffix_number=suffix_number)
                    except exceptions.NotMediaException as err:
                        logger.error(err)
                        continue
                    except Exception as err:
                        logger.exception(err)
            logger.info('Waiting for all subprocesses done...')

    @classmethod
    def images_to_video(cls, images_path: str, image_format: str, bit_rate='5000k'):
        create_time = time.strftime('%Y_%m_%d_%H_%M_%S', time.localtime())
        new_file_path = f'{images_path}/output_{bit_rate}_1920_{create_time}.mp4'
        command = BaseMedia._FFMPEG_PREFIX + [
            # 关闭每帧都提醒是否overwrite
            '-pattern_type',
            'glob',
            # 设置帧率
            '-r',
            '24',
            # 设置images文件路径,
            '-i',
            images_path + '/*.' + image_format,
            # 码率
            # '-b:v', bit_rate,
            # 线程(待验证)
            # '-threads', '4',
            # 画面缩放比率
            '-vf',
            'scale=1920:-1',
            # 对video类型文件设置编码类型
            # '-c:v', 'libx264',
            # '-c:v', 'libx265',
            # 时长取最短的media
            # '-shortest',
            new_file_path,
        ]
        CommandExecutor.run(command)
        return cls, command, new_file_path

    @classmethod
    def concat(cls, concat_list: str):
        """Concatenate media listed in a concat demuxer file (folder-level)."""
        output = os.path.join(os.path.dirname(concat_list), 'concat_output.mov')
        command = BaseMedia._FFMPEG_PREFIX + ['-f', 'concat', '-safe', '0', '-i', concat_list, '-c', 'copy', output]
        CommandExecutor.run(command)
        return cls, command, output
