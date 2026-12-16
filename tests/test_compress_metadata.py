"""压缩时保住源文件的元信息 (容器标签 / 章节 / 字幕 / 封面 / 色彩 / HDR).

策略:
- 容器标签: -map_metadata 0; mdta 自定义键 (iPhone 的 com.apple.quicktime.*) 还要
  -movflags use_metadata_tags. 章节: -map_chapters 0.
- 流: 主视频 + 可解码音轨 + 文本字幕 (mp4 转 mov_text, 其它容器 copy) + 封面图 (copy).
  位图字幕 / 数据流 (mebx) / 附件 / 多余的非封面视频流 -> 丢弃并记一行 WARNING.
- 色彩与 HDR 静态元数据: 走 x265-params (本机 ffmpeg 9.1 的 -color_primaries/-color_trc 开关
  对 libx265 不生效).
- 文件系统层 (mtime + xattr 白名单) 见 utils/file.py::preserve_file_metadata.
"""

import json
import os
import shutil
import subprocess
import sys
from unittest import TestCase, mock

import pytest

from base.media import BaseMedia
from base.video import Video, _x265_colour_params

VIDEO = {'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'width': 640, 'height': 480}
AUDIO = {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'}


def _command(streams, ext='mp4', **kwargs):
    video = object.__new__(Video)
    video.path = '/tmp/src.mp4'
    metadata = {'streams': streams}
    with (
        # 不 mock resolution: 走真实的属性, 没有主视频的输入如果误读分辨率会真的报错
        mock.patch.object(BaseMedia, 'metadata', new_callable=mock.PropertyMock, return_value=metadata),
        mock.patch.object(Video, 'create_file_path', return_value=f'/tmp/out.{ext}'),
        mock.patch('utils.decorator.CommandExecutor.run', return_value='') as run,
    ):
        video.compress(ext=ext, **kwargs)
    return run.call_args[0][0]


def _flag_value(command, flag):
    return command[command.index(flag) + 1]


class TestMetadataFlags(TestCase):
    def test_container_tags_and_chapters_are_copied(self):
        command = _command([VIDEO, AUDIO])
        # 没 -map_metadata 0 时 ffmpeg 会丢 creation_time 与自定义键 (实测)
        assert _flag_value(command, '-map_metadata') == '0'
        assert _flag_value(command, '-map_chapters') == '0'
        assert _flag_value(command, '-movflags') == '+use_metadata_tags'

    def test_no_mdta_flag_for_non_mp4_containers(self):
        command = _command([VIDEO, AUDIO], ext='mkv')
        assert '-movflags' not in command
        # mkv 不需要也不该带 hvc1 tag
        assert '-tag:v:0' not in command

    def test_non_mp4_keeps_text_subtitle_by_copying(self):
        command = _command([VIDEO, AUDIO, {'index': 2, 'codec_type': 'subtitle', 'codec_name': 'subrip'}], ext='mkv')
        assert _flag_value(command, '-c:s') == 'copy'

    def test_filter_fps_and_pix_fmt_are_pinned_to_the_main_video(self):
        """无限定的 -vf 会挂到封面 copy 流上, ffmpeg 报 Filtering and streamcopy cannot be used together."""
        command = _command([VIDEO, AUDIO], resolution='QVGA', fps=24)
        assert '-filter:v:0' in command and '-vf' not in command
        assert '-r:v:0' in command and '-r' not in command
        assert '-pix_fmt:v:0' in command and '-pix_fmt' not in command

    def test_copy_default_precedes_every_per_stream_override(self):
        command = _command([VIDEO, AUDIO, {'index': 2, 'codec_type': 'subtitle', 'codec_name': 'subrip'}])
        copy_at = command.index('-c')
        for flag in ('-c:v', '-c:a', '-c:s'):
            assert copy_at < command.index(flag), f'-c copy 必须在 {flag} 之前 (后者才算覆盖)'

    def test_text_subtitle_kept_and_converted_to_mov_text(self):
        command = _command(
            [
                VIDEO,
                AUDIO,
                {'index': 2, 'codec_type': 'subtitle', 'codec_name': 'subrip'},
                {'index': 3, 'codec_type': 'subtitle', 'codec_name': 'mov_text'},
            ]
        )
        maps = [command[i + 1] for i, part in enumerate(command) if part == '-map']
        assert maps == ['0:V:0?', '0:a:0', '0:s:0', '0:s:1']
        assert _flag_value(command, '-c:s') == 'mov_text'

    def test_bitmap_subtitle_and_data_streams_are_dropped_with_one_warning(self):
        with mock.patch('base.video.logger') as logger:
            command = _command(
                [
                    VIDEO,
                    AUDIO,
                    {'index': 2, 'codec_type': 'subtitle', 'codec_name': 'hdmv_pgs_subtitle'},
                    {'index': 3, 'codec_type': 'data', 'codec_tag_string': 'mebx'},
                ]
            )
        maps = [command[i + 1] for i, part in enumerate(command) if part == '-map']
        assert maps == ['0:V:0?', '0:a:0'], '位图字幕与数据流不能进 mp4'
        assert '-c:s' not in command
        messages = [str(c) for c in logger.warning.call_args_list]
        assert any('subtitle:hdmv_pgs_subtitle' in m and 'data:mebx' in m for m in messages), messages

    def test_ass_subtitle_warns_about_lost_styling(self):
        with mock.patch('base.video.logger') as logger:
            _command([VIDEO, AUDIO, {'index': 2, 'codec_type': 'subtitle', 'codec_name': 'ass'}])
        assert any('styling is lost' in str(c) for c in logger.warning.call_args_list)

    def test_cover_art_is_copied_and_disables_use_metadata_tags(self):
        """ffmpeg 9.1 的 mp4 muxer 在 use_metadata_tags 下会把 attached_pic 整条丢掉."""
        cover = {'index': 2, 'codec_type': 'video', 'codec_name': 'mjpeg', 'disposition': {'attached_pic': 1}}
        with mock.patch('base.video.logger') as logger:
            command = _command([VIDEO, AUDIO, cover])
        maps = [command[i + 1] for i, part in enumerate(command) if part == '-map']
        assert maps == ['0:V:0?', '0:a:0', '0:2']
        # 封面必须 copy, 不能被 libx265 重编码
        assert '-c:v:1' in command and _flag_value(command, '-c:v:1') == 'copy'
        assert '-movflags' not in command
        assert any('use_metadata_tags' in str(c) for c in logger.warning.call_args_list)

    def test_colour_comes_from_the_main_video_even_when_the_cover_is_listed_first(self):
        cover = {'index': 0, 'codec_type': 'video', 'codec_name': 'mjpeg', 'disposition': {'attached_pic': 1}}
        main = {**VIDEO, 'index': 1, 'color_primaries': 'bt2020', 'color_transfer': 'arib-std-b67'}
        audio = {**AUDIO, 'index': 2}
        with mock.patch('base.video.logger'):
            command = _command([cover, main, audio])
        x265 = _flag_value(command, '-x265-params')
        assert 'colorprim=bt2020' in x265 and 'transfer=arib-std-b67' in x265
        # 封面用输入绝对流号映射, 并排在主视频之后 (输出 v:1)
        maps = [command[i + 1] for i, part in enumerate(command) if part == '-map']
        assert maps == ['0:V:0?', '0:a:0', '0:0']

    def test_without_a_main_video_covers_are_not_mapped(self):
        """只有音频 + 封面的 mp4: 映射封面会让它变成视频流 0 而被 libx265 重编码."""
        cover = {'index': 1, 'codec_type': 'video', 'codec_name': 'mjpeg', 'disposition': {'attached_pic': 1}}
        command = _command([AUDIO, cover])
        assert '-map' in command
        maps = [command[i + 1] for i, part in enumerate(command) if part == '-map']
        assert maps == ['0:V:0?', '0:a:0']
        assert '-c:v:1' not in command

    def test_ass_warning_only_when_converting_to_mov_text(self):
        with mock.patch('base.video.logger') as logger:
            _command([VIDEO, AUDIO, {'index': 2, 'codec_type': 'subtitle', 'codec_name': 'ass'}], ext='mkv')
        assert not any('styling is lost' in str(c) for c in logger.warning.call_args_list)

    def test_no_main_video_cover_is_reported_as_dropped(self):
        cover = {'index': 1, 'codec_type': 'video', 'codec_name': 'mjpeg', 'disposition': {'attached_pic': 1}}
        with mock.patch('base.video.logger') as logger:
            command = _command([AUDIO, cover])  # 真实 resolution 会抛错, 能跑到这里就证明没误读
        assert '-filter:v:0' not in command
        assert any('attached_pic:no-main-video' in str(c) for c in logger.warning.call_args_list)

    def test_second_main_video_stream_is_reported_as_dropped(self):
        other = {**VIDEO, 'index': 2}
        with mock.patch('base.video.logger') as logger:
            command = _command([VIDEO, other, AUDIO])
        maps = [command[i + 1] for i, part in enumerate(command) if part == '-map']
        assert maps == ['0:V:0?', '0:a:0']
        msgs = [str(c) for c in logger.warning.call_args_list]
        assert any('video:2' in m and 'not mapped' in m for m in msgs), msgs

    def test_attachment_and_other_text_subtitle_codecs_are_handled(self):
        with mock.patch('base.video.logger') as logger:
            command = _command(
                [
                    VIDEO,
                    AUDIO,
                    {'index': 2, 'codec_type': 'subtitle', 'codec_name': 'ssa'},
                    {'index': 3, 'codec_type': 'subtitle', 'codec_name': 'webvtt'},
                    {'index': 4, 'codec_type': 'attachment', 'codec_name': 'ttf'},
                ]
            )
        maps = [command[i + 1] for i, part in enumerate(command) if part == '-map']
        assert maps == ['0:V:0?', '0:a:0', '0:s:0', '0:s:1']
        msgs = [str(c) for c in logger.warning.call_args_list]
        assert any('attachment:ttf' in m for m in msgs), msgs

    def test_mov_and_m4v_extensions_are_treated_as_mp4_family(self):
        for ext in ('mov', 'm4v'):
            command = _command([VIDEO, AUDIO], ext=ext)
            assert _flag_value(command, '-movflags') == '+use_metadata_tags'
            assert _flag_value(command, '-tag:v:0') == 'hvc1'

    def test_resolution_ignores_cover_art_before_the_main_video(self):
        """封面可能排在主视频前面且尺寸很小, 拿它算缩放就会错."""
        cover = {
            'index': 0,
            'codec_type': 'video',
            'codec_name': 'mjpeg',
            'width': 64,
            'height': 64,
            'disposition': {'attached_pic': 1},
        }
        main = {**VIDEO, 'index': 1, 'width': 640, 'height': 480}
        video = object.__new__(Video)
        video.path = '/tmp/src.mp4'
        with mock.patch.object(
            BaseMedia, 'metadata', new_callable=mock.PropertyMock, return_value={'streams': [cover, main]}
        ):
            assert video.resolution == (640, 480)

    def test_default_copy_is_overridden_for_video_audio_and_subtitles(self):
        command = _command([VIDEO, AUDIO, {'index': 2, 'codec_type': 'subtitle', 'codec_name': 'subrip'}])
        assert _flag_value(command, '-c') == 'copy'
        assert _flag_value(command, '-c:v') == 'libx265'
        assert _flag_value(command, '-c:a') == 'aac'
        # hvc1 tag 只能给主视频 (封面若带 hvc1 会被 mp4 muxer 拒绝)
        assert _flag_value(command, '-tag:v:0') == 'hvc1'


class TestColourAndHdrParams(TestCase):
    def test_hlg_colour_tags_go_to_x265_params(self):
        stream = {
            'codec_type': 'video',
            'color_primaries': 'bt2020',
            'color_transfer': 'arib-std-b67',
            'color_space': 'bt2020nc',
        }
        params = _x265_colour_params(stream)
        assert params == ['colorprim=bt2020', 'transfer=arib-std-b67', 'colormatrix=bt2020nc']
        command = _command([{**VIDEO, **stream}, AUDIO])
        x265 = _flag_value(command, '-x265-params')
        assert 'aq-mode=3:no-sao=1' in x265
        assert 'colorprim=bt2020' in x265 and 'transfer=arib-std-b67' in x265

    def test_pq_static_metadata_becomes_master_display_and_max_cll(self):
        stream = {
            'codec_type': 'video',
            'color_primaries': 'bt2020',
            'color_transfer': 'smpte2084',
            'color_space': 'bt2020nc',
            'side_data_list': [
                {
                    'side_data_type': 'Mastering display metadata',
                    'green_x': '13250/50000',
                    'green_y': '34500/50000',
                    'blue_x': '7500/50000',
                    'blue_y': '3000/50000',
                    'red_x': '34000/50000',
                    'red_y': '16000/50000',
                    'white_point_x': '15635/50000',
                    'white_point_y': '16450/50000',
                    'max_luminance': '10000000/10000',
                    'min_luminance': '1/10000',
                },
                {'side_data_type': 'Content light level metadata', 'max_content': 1000, 'max_average': 400},
            ],
        }
        params = _x265_colour_params(stream)
        assert 'master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)' in params
        assert 'max-cll=1000,400' in params

    def test_unknown_colour_values_are_skipped(self):
        assert _x265_colour_params({'color_primaries': 'unknown', 'color_transfer': 'unknown'}) == []


def test_preserve_file_metadata_copies_mtime_and_whitelisted_xattrs(tmp_path):
    import os

    from utils.file import _LINUX_XATTR_WHITELIST, _MACOS_XATTR_WHITELIST, preserve_file_metadata

    source = tmp_path / 'src.mp4'
    target = tmp_path / 'out.mp4'
    source.write_bytes(b's')
    target.write_bytes(b'o')

    old = 1_600_000_000
    os.utime(source, (old, old))
    linux_xattr_ready = False
    if sys.platform == 'darwin':
        # FinderInfo 必须是 32 字节; 三个属性统一用 32 字节 hex
        for name in _MACOS_XATTR_WHITELIST:
            subprocess.run(['/usr/bin/xattr', '-wx', name, 'ab' * 32, str(source)], check=True)
        subprocess.run(['/usr/bin/xattr', '-wx', 'com.apple.quarantine', '716e', str(source)], check=True)
    elif sys.platform.startswith('linux'):
        try:
            for name in _LINUX_XATTR_WHITELIST:
                os.setxattr(source, name, b'origin')
            os.setxattr(source, 'user.not_whitelisted', b'x')
        except OSError:
            pass  # 文件系统不支持 user xattr (如部分 tmpfs) -> 只验证 mtime
        else:
            linux_xattr_ready = True

    preserve_file_metadata(str(source), str(target))

    assert int(target.stat().st_mtime) == old
    if sys.platform == 'darwin':
        for name in _MACOS_XATTR_WHITELIST:
            got = subprocess.run(['/usr/bin/xattr', '-px', name, str(target)], capture_output=True, text=True)
            assert got.returncode == 0, f'白名单属性 {name} 没拷过去'
            assert ''.join(got.stdout.split()).lower() == 'ab' * 32
        # 绝不拷 quarantine / dropbox 属性
        assert subprocess.run(['/usr/bin/xattr', '-px', 'com.apple.quarantine', str(target)]).returncode != 0
    elif linux_xattr_ready:
        for name in _LINUX_XATTR_WHITELIST:
            assert os.getxattr(target, name) == b'origin'
        # 非白名的 user.* 不拷
        assert 'user.not_whitelisted' not in os.listxattr(target)


def test_linux_branch_copies_user_xdg_whitelist_via_os_xattr(tmp_path, monkeypatch):
    """在 macOS 上也能验证 Linux 分支: 只拷 user.xdg.* 白名单, 用 os.getxattr/os.setxattr."""
    from utils import file as file_mod

    source = tmp_path / 'src'
    target = tmp_path / 'out'
    source.write_bytes(b's')
    target.write_bytes(b'o')
    os.utime(source, (1_600_000_000, 1_600_000_000))

    attrs = {'user.xdg.origin.url': b'https://example.com', 'user.xdg.tags': b'tag', 'user.not_whitelisted': b'x'}
    written = {}

    def fake_getxattr(_path, name):
        if name not in attrs:
            raise OSError('no data')
        return attrs[name]

    monkeypatch.setattr(file_mod.sys, 'platform', 'linux')
    monkeypatch.setattr(file_mod.os, 'getxattr', fake_getxattr, raising=False)
    monkeypatch.setattr(
        file_mod.os, 'setxattr', lambda _path, name, value: written.__setitem__(name, value), raising=False
    )

    file_mod.preserve_file_metadata(str(source), str(target))

    assert written == {'user.xdg.origin.url': b'https://example.com', 'user.xdg.tags': b'tag'}
    assert int(target.stat().st_mtime) == 1_600_000_000


def test_other_platforms_only_copy_mtime(tmp_path, monkeypatch):
    """Windows 没有 POSIX xattr: 不崩溃, 也不碰 xattr, 只拷 mtime."""
    from utils import file as file_mod

    source = tmp_path / 'src'
    target = tmp_path / 'out'
    source.write_bytes(b's')
    target.write_bytes(b'o')
    os.utime(source, (1_600_000_000, 1_600_000_000))

    called = []
    monkeypatch.setattr(file_mod.sys, 'platform', 'win32')
    monkeypatch.setattr(file_mod.subprocess, 'run', lambda *a, **k: called.append('subprocess'))
    monkeypatch.setattr(file_mod.os, 'getxattr', lambda *a, **k: called.append('getxattr'), raising=False)
    monkeypatch.setattr(file_mod.os, 'setxattr', lambda *a, **k: called.append('setxattr'), raising=False)

    file_mod.preserve_file_metadata(str(source), str(target))

    assert int(target.stat().st_mtime) == 1_600_000_000
    assert called == []


def test_execute_copies_file_metadata_after_a_successful_run(tmp_path):
    """utils/decorator.py::execute 是 CLI/watch 路径拿到 mtime/xattr 的唯一保证."""
    import os

    from utils import decorator

    source = tmp_path / 'src.bin'
    target = tmp_path / 'out.bin'
    source.write_bytes(b'a')
    target.write_bytes(b'b')
    os.utime(source, (1_500_000_000, 1_500_000_000))

    class _Media:
        path = str(source)

    def action(_self):
        return _Media(), ['true'], str(target)

    wrapped = decorator.execute(action)
    with mock.patch('utils.decorator.CommandExecutor.run', return_value=''):
        wrapped(object())

    assert int(target.stat().st_mtime) == 1_500_000_000


def _ffmpeg_available() -> bool:
    """跳过的依据必须是命令真正要调用的那些二进制 (BaseMedia._FFMPEG_BIN / _FFPROBE_BIN)."""
    return shutil.which(BaseMedia._FFMPEG_BIN) is not None and shutil.which(BaseMedia._FFPROBE_BIN) is not None


@pytest.mark.skipif(not _ffmpeg_available(), reason='ffmpeg/ffprobe not installed')
def test_real_ffmpeg_keeps_tags_chapters_subtitles_and_colour(tmp_path):
    """真的跑一遍: 源带 title / 自定义 mdta 键 / 章节 / 文本字幕 / HLG 色彩 -> 产物全在."""
    ffmpeg, ffprobe = shutil.which(BaseMedia._FFMPEG_BIN), shutil.which(BaseMedia._FFPROBE_BIN)
    assert ffmpeg and ffprobe
    src = tmp_path / 'in.mp4'
    srt = tmp_path / 's.srt'
    srt.write_text('1\n00:00:00,000 --> 00:00:01,000\nhi\n')
    chapters = tmp_path / 'chapters.txt'
    chapters.write_text(';FFMETADATA1\ntitle=Chap\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=2000\ntitle=One\n')
    subprocess.run(
        [
            ffmpeg,
            '-v',
            'error',
            '-y',
            '-f',
            'lavfi',
            '-i',
            'testsrc2=s=320x240:d=2',
            '-f',
            'lavfi',
            '-i',
            'sine=f=440:d=2',
            '-i',
            str(srt),
            '-i',
            str(chapters),
            '-map',
            '0:v',
            '-map',
            '1:a',
            '-map',
            '2:s',
            '-map_metadata',
            '0',
            '-map_chapters',
            '3',
            '-c:v',
            'libx265',
            '-preset',
            'ultrafast',
            '-x265-params',
            'colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc',
            '-c:a',
            'aac',
            '-c:s',
            'mov_text',
            '-metadata',
            'title=Test Title',
            '-metadata',
            'comment=Orig Comment',
            '-metadata',
            'creation_time=2020-01-02T03:04:05Z',
            '-movflags',
            'use_metadata_tags',
            '-metadata',
            'custom_key=keep-me',
            str(src),
        ],
        check=True,
    )
    SRC = str(src)
    probed_src = Video.get_metadata(SRC)
    video = object.__new__(Video)
    video.path = SRC
    out = tmp_path / 'out.mp4'
    with (
        mock.patch.object(BaseMedia, 'metadata', new_callable=mock.PropertyMock, return_value=probed_src),
        mock.patch.object(Video, 'create_file_path', return_value=str(out)),
        mock.patch('utils.decorator.CommandExecutor.run', return_value='') as run,
    ):
        video.compress(resolution='HD', fps=24)
    command = run.call_args[0][0]
    # 让真实 ffmpeg 跑这条命令 (测试里去掉 -progress 噪声不影响)
    subprocess.run(command, check=True)

    probed = json.loads(
        subprocess.run(
            [ffprobe, '-v', 'error', '-show_format', '-show_streams', '-show_chapters', '-of', 'json', str(out)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    tags = {k.lower(): v for k, v in probed['format'].get('tags', {}).items()}
    assert tags.get('title') == 'Test Title'
    assert tags.get('comment') == 'Orig Comment'
    assert tags.get('custom_key') == 'keep-me'
    assert 'creation_time' in tags
    assert probed['chapters'], '章节应保留'
    kinds = [(s['codec_type'], s.get('codec_name')) for s in probed['streams']]
    assert ('subtitle', 'mov_text') in kinds, kinds
    video_out = next(s for s in probed['streams'] if s['codec_type'] == 'video')
    assert video_out['codec_name'] == 'hevc'
    assert video_out.get('color_primaries') == 'bt2020'
    assert video_out.get('color_transfer') == 'arib-std-b67'


@pytest.mark.skipif(not _ffmpeg_available(), reason='ffmpeg/ffprobe not installed')
def test_real_ffmpeg_scales_with_cover_art_present(tmp_path):
    """源带封面且需要缩小时不能报 Filtering and streamcopy cannot be used together."""
    ffmpeg, ffprobe = shutil.which(BaseMedia._FFMPEG_BIN), shutil.which(BaseMedia._FFPROBE_BIN)
    assert ffmpeg and ffprobe
    src = tmp_path / 'in.mp4'
    cover = tmp_path / 'cover.png'
    subprocess.run(
        [ffmpeg, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=red:s=64x64', '-frames:v', '1', str(cover)],
        check=True,
    )
    subprocess.run(
        [
            ffmpeg,
            '-v',
            'error',
            '-y',
            '-f',
            'lavfi',
            '-i',
            'testsrc2=s=640x480:d=1',
            '-f',
            'lavfi',
            '-i',
            'sine=f=440:d=1',
            '-i',
            str(cover),
            '-map',
            '0:v',
            '-map',
            '1:a',
            '-map',
            '2:v',
            '-c:v:0',
            'libx264',
            '-preset',
            'ultrafast',
            '-c:a',
            'aac',
            '-c:v:1',
            'png',
            '-disposition:v:1',
            'attached_pic',
            str(src),
        ],
        check=True,
    )
    probed_src = Video.get_metadata(str(src))
    video = object.__new__(Video)
    video.path = str(src)
    out = tmp_path / 'out.mp4'
    with (
        mock.patch.object(BaseMedia, 'metadata', new_callable=mock.PropertyMock, return_value=probed_src),
        mock.patch.object(Video, 'create_file_path', return_value=str(out)),
        mock.patch('utils.decorator.CommandExecutor.run', return_value='') as run,
    ):
        video.compress(resolution='QVGA', fps=24)
    command = run.call_args[0][0]
    assert '-filter:v:0' in command
    subprocess.run(command, check=True)

    probed = json.loads(
        subprocess.run(
            [ffprobe, '-v', 'error', '-show_streams', '-of', 'json', str(out)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    streams = probed['streams']
    main = next(
        s for s in streams if s['codec_type'] == 'video' and not (s.get('disposition') or {}).get('attached_pic')
    )
    assert (main['codec_name'], main['width'], main['height']) == ('hevc', 320, 240)
    cover_out = next(s for s in streams if (s.get('disposition') or {}).get('attached_pic'))
    assert cover_out['codec_name'] == 'png'


@pytest.mark.skipif(not _ffmpeg_available(), reason='ffmpeg/ffprobe not installed')
def test_real_ffmpeg_accepts_pq_mastering_display_and_max_cll(tmp_path):
    """PQ HDR10 的 master-display / max-cll 必须真的被 x265 接受: 光比对字符串证明不了."""
    ffmpeg, ffprobe = shutil.which(BaseMedia._FFMPEG_BIN), shutil.which(BaseMedia._FFPROBE_BIN)
    assert ffmpeg and ffprobe
    src = tmp_path / 'pq.mp4'
    subprocess.run(
        [
            ffmpeg,
            '-v',
            'error',
            '-y',
            '-f',
            'lavfi',
            '-i',
            'testsrc2=s=160x120:d=1',
            '-c:v',
            'libx265',
            '-preset',
            'ultrafast',
            '-pix_fmt',
            'yuv420p10le',
            '-x265-params',
            'colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc',
            str(src),
        ],
        check=True,
    )
    metadata = Video.get_metadata(str(src))
    main = next(s for s in metadata['streams'] if s['codec_type'] == 'video')
    main['side_data_list'] = [
        {
            'side_data_type': 'Mastering display metadata',
            'green_x': '13250/50000',
            'green_y': '34500/50000',
            'blue_x': '7500/50000',
            'blue_y': '3000/50000',
            'red_x': '34000/50000',
            'red_y': '16000/50000',
            'white_point_x': '15635/50000',
            'white_point_y': '16450/50000',
            'max_luminance': '10000000/10000',
            'min_luminance': '1/10000',
        },
        {'side_data_type': 'Content light level metadata', 'max_content': 1000, 'max_average': 400},
    ]
    video = object.__new__(Video)
    video.path = str(src)
    out = tmp_path / 'out.mp4'
    with (
        mock.patch.object(BaseMedia, 'metadata', new_callable=mock.PropertyMock, return_value=metadata),
        mock.patch.object(Video, 'create_file_path', return_value=str(out)),
        mock.patch('utils.decorator.CommandExecutor.run', return_value='') as run,
    ):
        video.compress(resolution='HD', fps=24)
    command = run.call_args[0][0]
    x265 = command[command.index('-x265-params') + 1]
    assert 'master-display=' in x265 and 'max-cll=1000,400' in x265
    subprocess.run(command, check=True)  # x265 不认这些参数就会非零退出, 测试变红
    probed = json.loads(
        subprocess.run(
            [ffprobe, '-v', 'error', '-show_streams', '-of', 'json', str(out)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    v = next(s for s in probed['streams'] if s['codec_type'] == 'video')
    assert v.get('color_transfer') == 'smpte2084'
    assert v.get('color_primaries') == 'bt2020'
