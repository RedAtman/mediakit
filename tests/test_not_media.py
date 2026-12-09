"""探测不到元信息的文件 = 不该被当成媒体: 忽略, 不失败, 不重试.

判据是文件内容 (ffprobe 打不开), 不是扩展名 —— AppleDouble 的 `._foo.mp4` 就借了
`.mp4` 的扩展名, 扩展名只能在入口做粗筛.
"""

import subprocess
from unittest import mock

import pytest

from base.media import BaseMedia
from src.schedulers.callbacks import mark_compress_outcome
from src.schemas import StateChoices
from utils import decorator, exceptions
from utils.response import Result, ResultStatus


class _FakeMedia:
    def __init__(self):
        self.model = mock.Mock()


def test_get_metadata_raises_not_media_when_ffprobe_cannot_open(tmp_path):
    broken = tmp_path / '._clip.mp4'
    broken.write_bytes(b'\x00\x05\x16\x07' + b'x' * 200)
    failure = subprocess.CalledProcessError(1, ['ffprobe'], output='moov atom not found\nInvalid data found')

    with mock.patch('base.media.CommandExecutor.run', side_effect=failure):
        with pytest.raises(exceptions.NotMediaException) as caught:
            BaseMedia.get_metadata(str(broken))

    # 带上 ffprobe 的原话, 否则日志里只剩一个路径, 没法定位为什么打不开
    assert 'moov atom not found' in caught.value.msg
    assert str(broken) in caught.value.msg


def test_get_metadata_keeps_vanished_file_retryable(tmp_path):
    """文件不在 ≠ 不是媒体: 下载改名 / 卷未挂载都走这条, 必须留给 failed 重试."""
    missing = str(tmp_path / 'gone.mp4')
    failure = subprocess.CalledProcessError(1, ['ffprobe'], output='No such file or directory')

    with mock.patch('base.media.CommandExecutor.run', side_effect=failure):
        with pytest.raises(subprocess.CalledProcessError):
            BaseMedia.get_metadata(missing)


def test_get_metadata_keeps_unreadable_file_retryable(tmp_path):
    """文件在但读不了 (ACL / SMB 抖动) 也不是"非媒体".

    用真的 chmod 000 而不是 patch os.access: base.media.os 就是全局 os 模块,
    patch 它会连同其他调用方一起改掉, 而我们要验证的正是 os.access 的判断本身.
    """
    unreadable = tmp_path / 'locked.mp4'
    unreadable.write_bytes(b'x')
    unreadable.chmod(0o000)
    failure = subprocess.CalledProcessError(1, ['ffprobe'], output='Permission denied')

    try:
        with mock.patch('base.media.CommandExecutor.run', side_effect=failure):
            with pytest.raises(subprocess.CalledProcessError):
                BaseMedia.get_metadata(str(unreadable))
    finally:
        unreadable.chmod(0o644)  # 让 tmp_path 清理走得掉


def test_broken_media_warns_with_size(tmp_path):
    """扩展名自称是媒体却打不开 = 损坏, 要进 warning.log 并带上体积."""
    broken = tmp_path / 'clip.mp4'
    broken.write_bytes(b'x' * 4096)
    failure = subprocess.CalledProcessError(1, ['ffprobe'], output='moov atom not found')

    with (
        mock.patch('base.media.CommandExecutor.run', side_effect=failure),
        mock.patch('base.media.logger') as media_logger,
    ):
        with pytest.raises(exceptions.NotMediaException):
            BaseMedia.get_metadata(str(broken))

    media_logger.warning.assert_called_once()
    media_logger.info.assert_not_called()
    assert 'MB' in media_logger.warning.call_args[0][1]


def test_unparsable_output_is_retryable(tmp_path):
    """探测输出完全解析不出 = 探测异常, 不能把文件写进终态 ignored."""
    clip = tmp_path / 'clip.mp4'
    clip.write_bytes(b'x' * 16)

    with mock.patch('base.media.CommandExecutor.run', return_value='garbage'):
        with pytest.raises(RuntimeError):
            BaseMedia.get_metadata(str(clip))


def test_noise_before_json_still_parses(tmp_path):
    """stderr 与 stdout 合流时, 从第一个 '{' 开始仍能解析."""
    clip = tmp_path / 'clip.mp4'
    clip.write_bytes(b'x' * 16)

    with mock.patch('base.media.CommandExecutor.run', return_value='noise: skipped\n{"streams": [], "format": {}}'):
        assert BaseMedia.get_metadata(str(clip)) == {'streams': [], 'format': {}}


def test_exception_decorator_maps_not_media_to_its_own_status():
    # 与 src/schedulers/media.py:_compress 同一种用法: 包住一个绑定方法,
    # 这样 media 能从 __self__ 拿到, 回调才有落状态的对象
    class Video:
        def compress(self):
            raise exceptions.NotMediaException(101, 'Not processable media: /tmp/._clip.mp4')

    video = Video()
    result = decorator.exception(video.compress)()

    assert isinstance(result, Result)
    assert result == ResultStatus.NOT_MEDIA
    assert result.code == 602
    assert result.data['media'] is video


def test_mark_compress_outcome_records_ignored_and_leaves_the_file_alone():
    media = _FakeMedia()
    result = Result(ResultStatus.NOT_MEDIA, data={'media': media}, msg='Not processable media')

    with mock.patch('src.schedulers.callbacks.file.soft_remove') as soft_remove:
        assert mark_compress_outcome(result) is True

    media.model.update_state.assert_called_once_with('compress', StateChoices.ignored)
    # 不是我们的文件, 不该被移进 .removed/
    soft_remove.assert_not_called()


def test_mark_compress_outcome_still_marks_failed_for_real_failures():
    media = _FakeMedia()
    result = Result(1, data={'media': media}, msg='boom')

    mark_compress_outcome(result)

    media.model.update_state.assert_called_once_with('compress', StateChoices.failed)


def test_finished_keeps_the_source_when_the_state_write_fails():
    """状态没写进去时不能 soft_remove.

    否则源文件消失、行还停在中间值, 之后既查不到文件也无法重试 ——
    2026-12-08 就是这样留下两条僵尸行的.
    """
    from src.schedulers.callbacks import mark_compress_outcome

    media = mock.MagicMock()
    media.model.update_state.side_effect = RuntimeError('DetachedInstanceError')

    class _Succeeded:
        data = {'media': media}

        def __eq__(self, other):
            return other == 0

    with (
        mock.patch('src.schedulers.callbacks.file.soft_remove') as soft_remove,
        mock.patch('src.schedulers.callbacks.logger') as logger,
    ):
        mark_compress_outcome(_Succeeded())

    soft_remove.assert_not_called()
    # SQLAlchemy 的错误串是三行; 这条告警必须压成一行, 否则难 grep
    rendered = logger.error.call_args[0][0] % tuple(logger.error.call_args[0][1:])
    assert 'update_state(finished)' in rendered, rendered
    assert '\n' not in rendered, f'告警不应跨行: {rendered!r}'
