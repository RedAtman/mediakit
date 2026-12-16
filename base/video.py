import functools
import logging
import time
from typing import Any, Dict, List, Optional, Set, Union

from base.media import BaseMedia
from config import CONFIG
from src.mixins.transcriber import MixinMediaTranscriber
from utils import decorator
from utils.command import CommandExecutor
from utils.video import VideoResolution

from .media import BaseMedia

logger = logging.getLogger()
__all__ = ['Video']


def probe_frames(path: str, entry: str = 'nb_frames', count_frames: bool = False) -> Optional[int]:
    """探测视频帧数, 拿不到返回 None.

    只读容器元数据 (nb_frames, 毫秒级); count_frames=True 时才逐帧数 (慢, 只在
    快路径拿不到时用). argv 列表 + 不走 shell: 路径里的 $ ` " \\ 不会被解释.

    单独成函数是因为收养路径也需要帧数, 而它**不能**走 BaseMedia: 那里的 __init__
    会整文件算 md5 —— 对 GB 级输入就是几十秒到几分钟的阻塞 (实测 40~172s).
    """
    command = [Video._FFPROBE_BIN, '-v', 'error']
    if count_frames:
        command.append('-count_frames')
    command += ['-select_streams', 'v:0', '-show_entries', f'stream={entry}']
    command += ['-of', 'default=nokey=1:noprint_wrappers=1', path]
    try:
        result = CommandExecutor.run(command).strip()
    except Exception as err:
        # ffprobe 对坏文件会非零退出, 这里当"没探到"而不是让整条任务失败
        logger.debug('ffprobe %s failed on %s: %s', entry, path, err)
        return None
    return int(result) if result.isdigit() else None


# 文本字幕: 能转成 mp4 里的 mov_text. 位图字幕 (PGS/VobSub/DVB) 是像素图, mp4 装不下
_TEXT_SUBTITLE_CODECS = {'mov_text', 'subrip', 'srt', 'ass', 'ssa', 'webvtt', 'text'}
# mp4 家族: 才认 -movflags use_metadata_tags (mdta 自定义键, 如 iPhone 的 com.apple.quicktime.*)
_MP4_FAMILY_EXTS = {'mp4', 'm4v', 'mov'}

# x265 认的色彩名 (与 ffprobe 的 color_* 值同名, 只白名单确实要透传的)
_X265_COLOUR_VALUES = {
    'bt709',
    'bt470m',
    'bt470bg',
    'smpte170m',
    'smpte240m',
    'film',
    'bt2020',
    'smpte428',
    'smpte431',
    'smpte432',
    'linear',
    'log100',
    'log316',
    'iec61966-2-4',
    'iec61966-2-1',
    'bt1361e',
    'bt2020-10',
    'bt2020-12',
    'smpte2084',
    'arib-std-b67',
    'fcc',
    'ycgco',
    'bt2020nc',
    'bt2020c',
    'gbr',
}


def _rational(value) -> Optional[float]:
    """ffprobe 的 side data 把比例打印成 'num/den' (偶尔直接是数字)."""
    if value is None:
        return None
    try:
        if isinstance(value, str) and '/' in value:
            num, den = value.split('/', 1)
            return float(num) / float(den)
        return float(value)
    except TypeError, ValueError, ZeroDivisionError:
        return None


def _x265_colour_params(stream: dict) -> list[str]:
    """输入视频流的色彩标签 + HDR 静态元数据 -> x265-params 片段.

    实测 (ffmpeg 9.1): `-color_primaries` / `-color_trc` 两个 CLI 开关对 libx265 不生效,
    只有 x265 自己的 colorprim/transfer/colormatrix 才会落到 VUI 上, 否则 Finder 的
    Color profile 就成了 unknown. master-display/max-cll 只在源带 PQ 静态元数据时才写
    (HLG 没有这两项).
    """
    params: list[str] = []
    for key, probed in (
        ('colorprim', 'color_primaries'),
        ('transfer', 'color_transfer'),
        ('colormatrix', 'color_space'),
    ):
        value = (stream.get(probed) or '').lower()
        if value in _X265_COLOUR_VALUES:
            params.append(f'{key}={value}')

    for entry in stream.get('side_data_list') or []:
        kind = entry.get('side_data_type')
        if kind == 'Mastering display metadata':
            coords = [
                _rational(entry.get(k))
                for k in ('green_x', 'green_y', 'blue_x', 'blue_y', 'red_x', 'red_y', 'white_point_x', 'white_point_y')
            ]
            luminance = [_rational(entry.get('max_luminance')), _rational(entry.get('min_luminance'))]
            coords_ok = [v for v in coords if v is not None]
            lum_ok = [v for v in luminance if v is not None]
            if len(coords_ok) != 8 or len(lum_ok) != 2:
                continue
            # x265 的单位: 坐标 0.00002 (x50000), 亮度 0.0001 (x10000)
            c = [round(v * 50000) for v in coords_ok]
            high, low = round(lum_ok[0] * 10000), round(lum_ok[1] * 10000)
            params.append(
                f'master-display=G({c[0]},{c[1]})B({c[2]},{c[3]})R({c[4]},{c[5]})WP({c[6]},{c[7]})L({high},{low})'
            )
        elif kind == 'Content light level metadata':
            max_content, max_average = entry.get('max_content'), entry.get('max_average')
            if max_content is not None and max_average is not None:
                params.append(f'max-cll={int(max_content)},{int(max_average)}')
    return params


def _plan_compress_streams(
    streams: list[dict], decodable_audio: list[int], audio_total: int, path: str, is_mp4: bool
) -> dict:
    """算出要搬哪些流以及各自的 codec 参数.

    靠 ffmpeg 自动映射时, 字幕轨 / 封面图整条丢, 位图字幕 / 数据流也从没人提过.
    - 主视频 -> -c:v (libx265)
    - 可解码音轨 -> -c:a aac (坏音轨丢掉, 至少留一行 WARNING)
    - 文本字幕 -> -c:s mov_text (mp4) / copy (其它容器); ass 会丢样式 -> WARNING
    - 位图字幕 / data (iPhone 的 mebx) / attachment -> 不映射 + WARNING
    - 封面图 -> copy 并保留 attached_pic disposition
    """
    video_stream = next(
        (s for s in streams if s.get('codec_type') == 'video' and not (s.get('disposition') or {}).get('attached_pic')),
        {},
    )
    subtitle_streams = [s for s in streams if s.get('codec_type') == 'subtitle']
    attached_pics = [
        s for s in streams if s.get('codec_type') == 'video' and (s.get('disposition') or {}).get('attached_pic')
    ]
    dropped: list[str] = [
        f'data:{s.get("codec_tag_string") or s.get("codec_name") or "unknown"}'
        for s in streams
        if s.get('codec_type') == 'data'
    ]
    dropped += [
        f'attachment:{s.get("codec_name") or "unknown"}' for s in streams if s.get('codec_type') == 'attachment'
    ]
    # 只映射第一条非封面视频流 (0:V:0); 多余的主视频流以前靠 ffmpeg 自动选流选"最佳", 现在
    # 会丢, 至少要报出来
    dropped += [
        f'video:{s.get("index")}'
        for s in streams
        if s.get('codec_type') == 'video'
        and not (s.get('disposition') or {}).get('attached_pic')
        and s is not video_stream
    ]

    # 流映射: 显式列出要搬的流 (给了 -map 之后 ffmpeg 就不再自动选流)
    mapping = ['-map', '0:V:0?']

    if not decodable_audio:
        # 静默丢音轨会让输出看起来像坏文件, 必须留一行线索
        logger.warning('No decodable audio stream, compressing video only: %s', path)
        audio_args = ['-an']
    else:
        for index in decodable_audio:
            mapping += ['-map', f'0:a:{index}']
        # 音频: AAC 96k 44100Hz (平衡质量与体积)
        audio_args = ['-c:a', 'aac', '-b:a', '96k', '-ar', '44100']
        if audio_total > len(decodable_audio):
            logger.warning('Dropping %d undecodable audio stream(s): %s', audio_total - len(decodable_audio), path)

    subtitle_args: list[str] = []
    text_subtitles = 0
    for sub_index, stream in enumerate(subtitle_streams):
        codec = (stream.get('codec_name') or '').lower()
        if codec in _TEXT_SUBTITLE_CODECS:
            mapping += ['-map', f'0:s:{sub_index}']
            text_subtitles += 1
            if is_mp4 and codec in ('ass', 'ssa'):
                # 只有转 mov_text 才丢样式; 非 mp4 容器是 copy, 样式原样保留
                logger.warning('Converting styled subtitle (%s) to mov_text; styling is lost: %s', codec, path)
        else:
            dropped.append(f'subtitle:{codec or "unknown"}')
    if text_subtitles:
        subtitle_args = ['-c:s', 'mov_text' if is_mp4 else 'copy']

    # 封面图: 按原样 copy (不能被 libx265 重编码, 也不能丢 attached_pic disposition).
    # 没有主视频时 (只有音频+封面的 mp4) 不映射封面: 否则它会变成输出视频流 0 被编码
    cover_args: list[str] = []
    if video_stream:
        for offset, stream in enumerate(attached_pics, start=1):
            mapping += ['-map', f'0:{stream["index"]}']
            cover_args += [f'-c:v:{offset}', 'copy']
    else:
        if attached_pics:
            dropped.append('attached_pic:no-main-video')
        attached_pics = []

    if dropped:
        logger.warning('Dropping stream(s) not mapped (%s): %s', ', '.join(sorted(set(dropped))), path)

    return {
        'video_stream': video_stream,
        'attached_pics': attached_pics,
        'mapping': mapping,
        'audio_args': audio_args,
        'subtitle_args': subtitle_args,
        'cover_args': cover_args,
    }


class Video(BaseMedia, MixinMediaTranscriber):
    _INCLUDE_TYPE = ['video']

    def __init__(
        self,
        *args,
        artist: str = '',
        category: List[str] = [],
        camera: List[str] = [],
        lens: List[str] = [],
        keywords: List[str] = [],
        **kwargs,
    ):
        """
        Keyword Arguments:
            artist {str} -- [Artist] (default: {''})
            category {[str]} -- [description] (default: {None})
            camera {[str]} -- [description] (default: {None})
            lens {[str]} -- [description] (default: {None})
            keywords {[dict{key:list} / list]} -- [Video keywords] (default: {None})
            loglevel {str} -- [Log level] (default: {CONFIG.LOG_LEVEL.lower()})
        """
        super().__init__(*args, **kwargs)
        self.artist: str = artist
        self.album_artist: str = artist
        self.category: List[str] = category
        self.camera: List[str] = camera
        self.lens: List[str] = lens
        self.keywords: List[str] = keywords
        self.keywords_list: Set[str] = set()

    @functools.cached_property
    def order_metadata(self) -> List[str]:
        """生成获取视频元数据的命令行执行order(List); 同时生成 keywords_list;

        Returns:
            [list] -- [命令行执行order]
        """
        meta_key_list = ['title', 'artist', 'album_artist', 'category', 'camera', 'lens', 'keywords']
        order_metadata: List[str] = []
        for key in meta_key_list:
            meta: Union[str, list] = getattr(self, key)
            if not meta:
                continue

            if isinstance(meta, str):
                order_metadata.extend(['-metadata', str(key) + '=' + meta])
                self.keywords_list.add(meta)
            if isinstance(meta, list):
                order_metadata.extend(['-metadata', str(key) + '=' + ','.join(meta)])
                self.keywords_list.update(meta)
            # 若是dict 则拼接values
            if isinstance(meta, dict):

                def concat(a, b):
                    logger.info(('concat', type(a), type(b)))
                    a.extend(b)
                    return a

                meta_concat = functools.reduce(concat, list(meta.values()))

                order_metadata.extend(['-metadata', str(key) + '=' + ','.join(meta_concat)])
                self.keywords_list.update(meta_concat)
        # 延迟导入: utils.translator 会拖进 requests (~4MB 边际), 而只有 save_metadata 用到.
        # watch 守护进程空闲时不该为它付内存; PyInstaller 对函数内 import 同样可见, 不影响打包
        from utils import translator

        keywords_en_list = translator.Translator.translate(self.keywords_list)
        self.keywords_list.update(keywords_en_list)
        self.keywords_list = {i.strip() for i in self.keywords_list}

        order_metadata.extend(['-metadata', 'keywords' + '=' + ','.join(self.keywords_list)])

        return order_metadata

    @decorator.timer
    @decorator.execute
    def save_metadata(self):
        """Save metadata to file(txt)."""
        new_file_path = self.dirname + '/' + self.title + '_metadata.txt'
        command = self._FFMPEG_PREFIX + ['-i', self.path, '-f', 'ffmetadata', new_file_path]
        return self, command, new_file_path

    @decorator.timer
    @decorator.execute
    def set_metadata(self):
        """Set metadata onto the video (stream copy)."""
        new_file_path = self.get_output_path(suffix='set_metadata')
        command = (
            self._FFMPEG_PREFIX
            + ['-i', self.path]
            + self.order_metadata
            + ['-c:a', 'copy', '-c:v', 'copy', new_file_path]
        )
        return self, command, new_file_path

    @property
    def fps(self):
        fps: Dict[str, Any] = self._fps()
        assert isinstance(fps, str), f'fps must be str, but got: {type(fps)}: {fps}'
        assert fps.isdigit(), f'fps must be digit, but got: {type(fps)}: {fps}'
        return float(fps)

    @decorator.timer
    def _fps(self):
        """Get video fps."""
        command = [
            self._FFPROBE_BIN,
            '-v',
            'error',
            '-select_streams',
            'v',
            '-of',
            'default=noprint_wrappers=1:nokey=1',
            '-show_entries',
            'stream=r_frame_rate',
            self.path,
            '|',
            'bc',
            # "-l",
        ]
        return CommandExecutor.run(command, mode='pipe')

    @property
    def resolution(self) -> tuple[int, int]:
        """视频流分辨率. 复用 self.metadata 的 ffprobe 结果, 不再单独 probe 一次."""
        streams = self.metadata.get('streams', [])
        # 排除封面图: 封面可能排在主视频前面且尺寸很小, 拿它的尺寸决定要不要缩放就错了
        video_streams = [
            stream
            for stream in streams
            if stream.get('codec_type') == 'video' and not (stream.get('disposition') or {}).get('attached_pic')
        ]
        if not video_streams:
            raise ValueError('No video streams found')
        return video_streams[0]['width'], video_streams[0]['height']

    @functools.cached_property
    def audio_streams(self) -> list[dict]:
        """所有音轨, 按流顺序."""
        return [stream for stream in self.metadata.get('streams', []) if stream.get('codec_type') == 'audio']

    @functools.cached_property
    def decodable_audio_indexes(self) -> list[int]:
        """能解码的音轨序号 (音轨内从 0 数, 即 -map 0:a:<n> 的 n).

        ffprobe 认不出的 codec tag (例如 AVI 里的 qg[0][0]) 不会出现在 codec_name
        里, ffmpeg 建流时报 "no decoder found for: none" 并以 EINVAL 整个失败
        (exit status 234). 一条好音轨都没有时才只能只处理视频; 有好的就显式 map
        留下它们, 各自丢掉坏的那几条.
        """
        return [index for index, stream in enumerate(self.audio_streams) if stream.get('codec_name')]

    def _probe_frames(self, entry: str, count_frames: bool = False) -> Optional[int]:
        return probe_frames(self.path, entry=entry, count_frames=count_frames)

    @functools.cached_property
    def frames_count(self):
        """视频帧数: 先读容器里的 nb_frames (快), 没有再逐帧数 (慢但准)."""
        for entry, count_frames in (('nb_frames', False), ('nb_read_frames', True)):
            frames = self._probe_frames(entry, count_frames)
            if frames:
                return frames
        default_frames_count = 10000000
        logger.warning(f'Cannot get frames count: {self.path}, set to {default_frames_count}.')
        return default_frames_count

    @functools.cached_property
    def width_height(self):
        width, height = 0, 0
        _format = self.metadata.get('format')
        if _format and _format.get('width') and _format.get('height'):
            width, height = _format.get('width'), _format.get('height')
        else:
            for stream in self.metadata.get('streams'):
                if stream.get('width') and stream.get('height'):
                    width, height = stream.get('width'), stream.get('height')
                    break
        return width, height

    @functools.cached_property
    def bitrate(self):
        bitrate = self.metadata.get('streams')[0].get('bit_rate') or self.metadata.get('format').get('bit_rate')
        return float(bitrate)

    @functools.cached_property
    def duration(self):
        return self.metadata.get('streams')[0].get('duration')

    @decorator.timer
    @decorator.execute
    def reverse(self):
        """Reverse video stream."""
        new_file_path = self.get_output_path(suffix='reverse')
        command = self._FFMPEG_PREFIX + [
            '-i',
            self.path,
            '-vf',
            'reverse',
            # '-aspect', '3:2',
            '-aspect',
            '16:9',
            '-c:v',
            'libx265',
            '-pix_fmt',
            'yuv420p10le',
            # "-threads",
            # "0",
            '-tag:v',
            'hvc1',
            '-x265-params',
            'crf=22',
            '-an',
            # '-metadata', 'creation_time="2020-08-11T21:30:32"',
            '-metadata',
            f'creation_time={time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())}',
            # '-color_primaries', '9',
            # '-colorspace', '9',
            # '-color_range', '2',
            # '-color_trc', '14',
            new_file_path,
        ]
        # command.extend([
        #     '-i', self.path,
        #     '-vf', 'reverse',
        #     '-aspect', '16:9',
        #     '-c:v', 'libx265',
        #     '-pix_fmt', 'yuv420p10le',
        #     '-tag:v', 'hvc1',
        #     '-x265-params',
        #     '-crf', '22',
        #     '-an',
        #     # '-preset', 'veryfast',
        #     # '-c:a', 'copy',
        #     # '-c:v libx264 -c:a -strict experimental',
        #     # '-pix_fmt', 'yuv420p10le',
        #     # '-movflags', '+faststart',
        #     '-color_primaries', '9',
        #     '-colorspace', '9',
        #     '-color_range', '2',
        #     '-color_trc', '14',
        #     new_file_path,
        # ])
        return self, command, new_file_path

    # combine() 的滤镜由三段互不相干的关注点组成, 各自返回片段列表; 拼装留在 combine 里.
    # 之前是边追加边按索引改写 filter_complex[0], 于是"没有 logo 但需要裁剪"会 IndexError,
    # "没有 logo 但有音频"会把音频滤镜整条覆盖掉, 音频流编号也永远写死成 [2:a].

    def _watermark_filters(self, watermark_transparent: float, video_label: str = 'video') -> list[str]:
        """logo 缩放/上色/叠加到视频上."""
        return [
            # ponytail: 前缀 'atempo=2,' 是历史遗留 (atempo 是音频滤镜), 存在视频链时会被整条替换;
            # 保留它只为不改动"只加 logo"那一条 ffmpeg 命令
            f'atempo=2,[1:v][{video_label}]scale2ref=h=ow/mdar:w=iw/9[logo][video]',
            f'[logo]format=argb,colorchannelmixer=aa={watermark_transparent}[logo]',
            '[video][logo] overlay=(main_w-w)*0.7:(main_h-h)*0.7',
        ]

    def _audio_filters(self, fade_duration: float, input_index: int) -> list[str]:
        """背景音轨淡入/淡出并抬 12dB.

        input_index 由额外输入决定: 源视频固定是 0, logo 占 1, 音频排在它们之后.
        """
        duration = float(self.duration)
        return [
            f'[{input_index}:a]afade=t=in:st=0:d={fade_duration}'
            f',afade=t=out:st={duration - 1}:d={fade_duration}'
            ',volume=12dB'
        ]

    def _video_filters(self, crop: Optional[str], crop_y: int, reverse: bool) -> list[str]:
        """裁剪与反转; 顺序敏感, 先缩放并裁到目标尺寸, 再考虑反转."""
        steps: list[str] = []
        resolution_mapper = {'1080p': [1920, 1080], '4k': [4096, 2160]}
        resolution = resolution_mapper.get(crop) if crop else None
        if resolution:
            # crop=width:height:x:y, x:y 是裁剪区左上角; 先把宽度归一到 4096 再裁
            ret = resolution + [0, crop_y]
            steps.append(f'scale=4096:-1[video_step_zero];[video_step_zero]crop={":".join(map(str, ret))}')
        if reverse:
            steps.append('reverse')
        return steps

    @decorator.timer
    @decorator.execute
    def combine(
        self,
        watermark_path='/Users/nut/Dropbox/pic/logo/aQuantum/aQuantum_white.png',
        watermark_transparent=0.3,
        audio_path: Optional[str] = None,
        audio_defer: float = 0,
        fade_duration: float = 1,
        crop: str = '1080p',
        crop_y: int = 0,
        reverse: bool = False,
    ):
        """视频混合处理:
            - 添加logo并设置透明度
            - 添加音频并设置淡入淡出及过度时长
            - 视频剪切尺寸及y轴偏移量
            - 反转视频流

        Keyword Arguments:
            watermark_path {str} -- [logo文件路径]
            watermark_transparent {float} -- [logo透明度 范围: 0-1] (default: {0.3})
            audio_path {str} -- [背景音频文件路径] (default: {None})
            audio_defer {int/float} -- [背景音频文件截取处 单位:秒] (default: {0})
            fade_duration {int/float} -- [淡入淡出过度时长 单位:秒] (default: {1})
            crop {str} -- [视频剪切尺寸 可选: 1080p,4k] (default: {'1080p'})
            crop_y {int} -- [视频剪切y轴偏移量] (default: {0})
            reverse {bool} -- [是否反转视频流] (default: {False})
        """
        command = self._FFMPEG_PREFIX.copy()
        # 源视频必须是第一个输入: 滤镜里 [0:v] 指的就是它, logo/音频依次是 1、2
        command.extend(['-i', self.path])

        # 额外输入的顺序决定滤镜里的流编号: 0=源视频, 1=logo, 2=音频
        watermark_filters: list[str] = []
        if watermark_path:
            command.extend(['-i', watermark_path])
            watermark_filters = self._watermark_filters(watermark_transparent)

        audio_filters: list[str] = []
        if audio_path is not None:
            command.extend(['-ss', str(audio_defer), '-t', str(float(self.duration)), '-i', audio_path])
            audio_filters = self._audio_filters(fade_duration, input_index=2 if watermark_filters else 1)

        video_steps = self._video_filters(crop, crop_y, reverse)
        filter_complex: list[str] = []
        if video_steps:
            # 视频链必须排在 logo 之前, 且 logo 的输入要换成裁剪后的标签
            filter_complex.append('[0:v]' + ','.join(video_steps) + '[video_step_one]')
            if watermark_filters:
                watermark_filters[0] = '[1:v][video_step_one]scale2ref=h=ow/mdar:w=iw/9[logo][video]'
        filter_complex.extend(watermark_filters)
        filter_complex.extend(audio_filters)

        if filter_complex:
            command.extend(['-filter_complex', ';'.join(filter_complex)])

        new_file_path = self.get_output_path(suffix='combine')
        command.extend(
            [
                # 视频质量 1-51, crf=8 接近视觉无损; 之后四项是 BT.2020 色彩标记
                '-x265-params',
                'crf=8',
                '-color_primaries',
                '9',
                '-colorspace',
                '9',
                '-color_trc',
                '14',
                '-color_range',
                '2',
                new_file_path,
            ]
        )
        return self, command, new_file_path

    @decorator.timer
    @decorator.execute
    def delete_voice(self):
        """silence audio."""
        new_file_path = self.get_output_path(suffix='delete_voice')
        command = self._FFMPEG_PREFIX + ['-i', self.path, '-an', '-c:v', 'copy', new_file_path]
        return self, command, new_file_path

    @decorator.timer
    @decorator.execute
    def trim(self, trim_time=(), suffix_number: int = 1):
        """截取视频指定某一段时间

        Keyword Arguments:
            time {tuple} -- {截取时间段} (default: {()})
                e.g.: ("00:26:56", "00:28:36")
            suffix_number {number} -- 1 (default: {1})

        Returns:
            bool -- [description]
        """
        if not isinstance(trim_time, (tuple, list)) or len(trim_time) != 2:
            raise ValueError('参数[time]必须为长度为2的tuple或list')
        ss, to = trim_time
        new_file_path = self.create_file_path(self.path, suffix='trim', suffix_number=suffix_number)
        command = (
            f'{" ".join(self._FFMPEG_PREFIX)} -ss {ss} -to {to} -accurate_seek '
            f'-i {self.path} -c:v copy -c:a copy {new_file_path}'
        )
        return self, command, new_file_path

    @decorator.timer
    @decorator.execute
    def compress(self, ext: str = 'mp4', resolution=None, fps=None):
        """Push the compression lever further by increasing the CRF value — add, say, 4 or 6,
        since a reasonable range for H.265 may be 24 to 30. Note that lower CRF values correspond
        to higher bitrates, and hence produce higher quality videos.

        :param resolution: 目标分辨率, 接受 VideoResolution 成员 / 枚举名 (HD/FHD/UHD...) / '1920x1080';
            None 时取 CONFIG.COMPRESS_RESOLUTION 兜底值
        :param fps: 输出帧率, None 时取 CONFIG.COMPRESS_FPS 兜底值

        -c:v: libx264, libx265, qtrle, libvpx, libvpx-vp9
        hardware acceleration:
        -c:v: hevc_videotoolbox, h264_videotoolbox
        """
        # 兜底值来自 CONFIG (可 env/.env 覆盖), CLI 显式传入时以 CLI 为准
        resolution = VideoResolution.parse(resolution if resolution is not None else CONFIG.COMPRESS_RESOLUTION)
        fps = CONFIG.COMPRESS_FPS if fps is None else int(fps)

        command = self._ffmpeg_prefix + [
            '-progress',
            'pipe:1',
            '-nostats',
            # '-hwaccel', 'auto',
            '-i',
            self.path,
            # # To scale to half size
            # '-vf', "scale=trunc(iw/4)*2:trunc(ih/4)*2",
            # # To scale to One-third size
            # '-vf', "scale=trunc(iw/6)*2:trunc(ih/6)*2",
        ]

        is_mp4 = ext.lower() in _MP4_FAMILY_EXTS

        # 流规划必须在 resolution 之前: 只有音频 + 封面 (没有主视频) 的输入 self.resolution 会抛
        # ValueError, 而那一类要走"不映射封面"的兼容路径, 不能因为读分辨率而失败.
        streams = self.metadata.get('streams') or []
        plan = _plan_compress_streams(streams, self.decodable_audio_indexes, len(self.audio_streams), self.path, is_mp4)
        video_stream = plan['video_stream']

        # Change resolution if needed
        if video_stream:
            width, height = self.resolution
            if resolution.width >= width:
                pass
            elif resolution.pixels >= (width * height):
                pass
            else:
                # 用 scale 保持原始长宽比, 而非 -s 强制目标 WxH (会拉伸/裁剪, 破坏竖屏等非 16:9 视频)
                # force_original_aspect_ratio=decrease 只缩小不放大, 第二个 scale 保证宽高为偶数 (x265 硬性要求)
                # 必须限定在 v:0: 无限定的 -vf 会被挂到封面图那条 copy 流上, ffmpeg 报
                # "Filtering and streamcopy cannot be used together" 整个任务失败 (实测)
                command.extend(
                    [
                        '-filter:v:0',
                        f'scale={resolution.width}:{resolution.height}:'
                        'force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2',
                    ]
                )

        suffix, vcodec, preset = 'compress', 'libx265', 'slow'
        new_file_path = self.create_file_path(self.path, suffix=f'[{suffix}.{vcodec}.{preset}]', ext=ext)

        # 色彩 / HDR 静态元数据: 显式传 x265, 不靠"ffmpeg 会继承"这个默认行为
        x265_params = 'aq-mode=3:no-sao=1'
        colour_params = _x265_colour_params(video_stream)
        if colour_params:
            x265_params += ':' + ':'.join(colour_params)

        # mdta 自定义键 (iPhone 的 location / make / software ...) 要 use_metadata_tags 才写进 mp4;
        # 但 ffmpeg 9.1 的 mp4 muxer 在这个 flag 下会把 attached_pic 整条丢掉 (png/jpg 实测都丢),
        # 所以有封面时宁可留封面
        use_mdta = is_mp4 and not plan['attached_pics']
        if is_mp4 and plan['attached_pics']:
            logger.warning(
                'Cover art present: skipping use_metadata_tags to keep the cover '
                '(custom mdta keys such as com.apple.quicktime.* will be dropped): %s',
                self.path,
            )

        command.extend(
            [
                *plan['mapping'],
                # 元信息: 标签与章节原样搬
                '-map_metadata',
                '0',
                '-map_chapters',
                '0',
                *(['-movflags', '+use_metadata_tags'] if use_mdta else []),
                # Change FPS (限定 v:0: 无限定会被封面 copy 流拒绝)
                '-r:v:0',
                str(fps),
                # 默认 copy, 再按流覆盖 (后面的选项覆盖前面的): 封面/字幕/未动的流不会被 libx265 重编码
                '-c',
                'copy',
                '-c:v',
                vcodec,
                '-preset',
                preset,
                *(['-tag:v:0', 'hvc1'] if is_mp4 else []),
                # 限定 v:0: 同样是因为封面那条 copy 流
                '-pix_fmt:v:0',
                'yuv420p10le',
                # x265 调优参数: 自适应量化 + 关闭 SAO 滤波器 (+ 色彩/HDR)
                '-x265-params',
                x265_params,
                # 音频/字幕/封面参数由 _plan_compress_streams 决定 (见上)
                *plan['audio_args'],
                *plan['subtitle_args'],
                *plan['cover_args'],
                new_file_path,
            ]
        )

        # videotoolbox
        # More faster, more smaller size.
        # command = self._FFMPEG_PREFIX + [
        #     "-i", self.path,
        #     "-c:a", "copy",
        #     "-c:v",
        #     "h264_videotoolbox",
        #     "-q:v",
        #     "50",
        #     new_file_path,
        # ]

        # videotoolbox: H.265 / HEVC (High Efficiency Video Coding), hevc_videotoolbox isn't as good as libx265, \
        # but it is fast
        # More faster, more smaller size.
        # * -hwaccel videotoolbox: Use VideoToolbox hardware acceleration.
        # Use -b:v to control quality. -crf is only for libx264, libx265, libvpx, and libvpx-vp9.
        # It will be ignored by other encoders. It will also ignore -preset.
        # * -q:v 50: Constant quality mode (VBR). Lower values mean better quality, The value should be 1-100, \
        # the higher the number, the better the quality. 65 seems to be acceptable.
        # command = self._FFMPEG_PREFIX + [
        #     "-i", self.path,
        #     "-vcodec", "hevc_videotoolbox", "-tag:v", "hvc1",
        #     "-q:v", "65",
        #     new_file_path,
        # ]
        return self, command, new_file_path

    @decorator.timer
    @decorator.execute
    def decode(self, ext: str = 'mp4'):
        """解码视频"""
        new_file_path = self.dirname + '/' + self.title + '_decode_.' + ext
        command = self._FFMPEG_PREFIX + [
            '-i',
            self.path,
            # 线程(待验证)
            # '-threads', '4',
            # '-avoid_negative_ts', '1',
            new_file_path,
        ]
        return self, command, new_file_path

    @decorator.timer
    @decorator.execute
    def convert_format(self, ext: str = 'mp4', **kwargs):
        """转换视频格式"""
        new_file_path = self.create_file_path(self.path, suffix=f'[convert.{ext}]', ext=ext)
        vcodec = 'copy'
        vcodec = 'libx265'
        command = self._FFMPEG_PREFIX + [
            '-i',
            self.path,
            # '-map', '0', '-c', 'copy',
            '-c:v',
            vcodec,
            '-c:a',
            'copy',
            '-tag:v',
            'hvc1',
            # '-avoid_negative_ts', '1',
            new_file_path,
        ]
        return self, command, new_file_path

    @decorator.timer
    @decorator.execute
    def scale(self, width: int = 1920, height: int = 1080, **kwargs):
        """Scale video resolution."""
        new_file_path = self.create_file_path(self.path, suffix=f'[scale.{width}x{height}]', ext='mp4')
        command = self._FFMPEG_PREFIX + [
            '-i',
            self.path,
            '-vf',
            f'scale={width}:{height}',
            '-c:v',
            'libx265',
            '-tag:v',
            'hvc1',
            new_file_path,
        ]
        return self, command, new_file_path
