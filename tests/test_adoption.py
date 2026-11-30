"""收养: daemon 重启后接手上一个会话留下的编码.

两条路径都必须成立:
- 已结束的: 用 progress=end 判定成败并写回 media 行 (否则那行永远停在中间状态);
- 还活着的: 重新挂节流 + 盯着它结束 (否则没人结账).
"""

import os
import tempfile
import time
import unittest
import unittest.mock as mock

from src.models._session import session
from src.models.media import Base, Media
from src.models.running_task import RunningTask
from src.schemas import StateChoices
from src.tasks import adoption, running


class AdoptionTest(unittest.TestCase):
    def setUp(self):
        self.md5 = 'b' * 32
        with session(Base.metadata) as s:
            s.query(Media).delete()
            s.query(RunningTask).delete()
            s.commit()
        self.media = Media(md5=self.md5, title='clip', dirname='/tmp', ext='mp4')
        with session(Base.metadata) as s:
            s.add(self.media)
            s.commit()

        self.progress = tempfile.NamedTemporaryFile('w', suffix='.progress', delete=False)
        self.progress.write('frame=1\n')
        self.progress.close()

    def tearDown(self):
        os.unlink(self.progress.name)

    def _task(self):
        return next((t for t in running.all_tasks() if t.key == self.md5), None)

    def _register(self, pid=None):
        running.begin(
            key=self.md5,
            input_path='/tmp/in.mp4',
            output_path='/tmp/out.mp4',
            pid=pid or os.getpid(),
            progress_path=self.progress.name,
            stderr_path='/tmp/err.log',
        )

    def _state(self):
        with session(Base.metadata) as s:
            return s.query(Media).filter(Media.md5 == self.md5).first().state.get('compress')

    def test_settle_marks_finished_when_progress_ended(self):
        self._register()
        with open(self.progress.name, 'w') as handle:
            handle.write('frame=100\nprogress=end\n')

        with mock.patch('src.tasks.adoption.file.soft_remove') as soft_remove:
            adoption.settle(self._task(), ok=True)

        self.assertEqual(self._state(), StateChoices.finished)
        self.assertIsNone(self._task(), '结账后必须清掉登记')
        soft_remove.assert_called_once_with('/tmp/in.mp4')

    def test_settle_marks_failed_so_the_next_scan_retries(self):
        self._register()

        adoption.settle(self._task(), ok=False)

        self.assertEqual(self._state(), StateChoices.failed)
        self.assertIsNone(self._task())

    def test_settle_without_media_row_still_forgets_the_task(self):
        self._register()
        with session(Base.metadata) as s:
            s.query(Media).delete()
            s.commit()

        adoption.settle(self._task(), ok=False)

        self.assertIsNone(self._task())

    def test_adopt_attaches_live_tasks(self):
        self._register()
        attach = mock.Mock()

        adopted = adoption.adopt_previous_tasks(attach)

        self.assertEqual(adopted, 1)
        attach.assert_called_once_with(os.getpid())
        self.assertIsNotNone(self._task(), '活着的任务不能被提前结账')

    def test_adopt_settles_dead_tasks_without_attaching(self):
        self._register()
        attach = mock.Mock()

        with mock.patch('src.tasks.running.is_same_process', return_value=False):
            adopted = adoption.adopt_previous_tasks(attach)

        self.assertEqual(adopted, 0)
        attach.assert_not_called()
        self.assertIsNone(self._task())
        self.assertEqual(self._state(), StateChoices.failed)

    def test_attach_failure_does_not_lose_the_task(self):
        """节流挂不上不该影响编码本身: 仍然收养, 只是不节流."""
        self._register()

        adopted = adoption.adopt_previous_tasks(mock.Mock(side_effect=RuntimeError('no coordinator')))

        self.assertEqual(adopted, 1)
        self.assertIsNotNone(self._task())

    def test_progress_finished_detects_end_marker(self):
        self._register()
        task = self._task()

        self.assertFalse(running.progress_finished(task))
        with open(self.progress.name, 'w') as handle:
            handle.write('progress=continue\nprogress=end\n')
        self.assertTrue(running.progress_finished(task))

    def test_live_keys_is_the_double_encode_gate(self):
        self.assertEqual(running.live_keys(), set())
        self._register()
        self.assertEqual(running.live_keys(), {self.md5})


class AdoptionProgressTest(unittest.TestCase):
    """收养的任务必须和自己的任务走同一套进度管道.

    根因回归: `_watch` 原来只轮询"进程还在吗", 从不读进度文件, 于是 daemon 一重启,
    正在跑的文件的 state.compress 就停在旧值 (实测一直卡在 0.0), 而进度文件明明在增长.
    """

    MD5 = 'f' * 32
    FRAMES = 100

    def setUp(self):
        with session(Base.metadata) as s:
            s.query(Media).delete()
            s.query(RunningTask).delete()
            s.add(Media(md5=self.MD5, title='clip', dirname='/tmp', ext='mp4'))
            s.commit()

        self.progress = tempfile.NamedTemporaryFile('w', suffix='.progress', delete=False)
        self.progress.write('frame=10\n')
        self.progress.close()
        running.begin(
            key=self.MD5,
            input_path='/tmp/in.mp4',
            output_path='/tmp/out.mp4',
            pid=os.getpid(),
            progress_path=self.progress.name,
            stderr_path='/tmp/err.log',
        )

    def tearDown(self):
        os.unlink(self.progress.name)

    def _monitor(self, _input_path):
        from src.progress import MediaStateProgress
        from utils.command import ProgressMonitor
        from utils.process.parser import FfmpegCurrentFrameStdoutParser

        with session(Base.metadata) as s:
            media = s.query(Media).filter(Media.md5 == self.MD5).first()
            s.expunge(media)
        return ProgressMonitor(FfmpegCurrentFrameStdoutParser, [MediaStateProgress(total=self.FRAMES, model=media)])

    def _state(self):
        with session(Base.metadata) as s:
            return s.query(Media).filter(Media.md5 == self.MD5).first().state

    def test_adoption_follows_the_progress_file_into_the_media_row(self):
        with mock.patch('src.tasks.adoption._ALIVE_POLL_SECONDS', 0.02):
            adoption.adopt_previous_tasks(lambda pid: None, self._monitor)
            with open(self.progress.name, 'a') as handle:  # 进程还在写
                handle.write('frame=60\n')
            for _ in range(100):
                if self._state().get('compress'):
                    break
                time.sleep(0.02)

        self.assertGreater(self._state().get('compress') or 0, 0.0, 'DB 的 compress 值没有被更新')
        self.assertAlmostEqual(float(self._state()['compress']), 60 / self.FRAMES, places=6)

    def test_adoption_settles_when_the_process_disappears(self):
        with open(self.progress.name, 'w') as handle:
            handle.write('frame=10\nframe=100\nprogress=end\n')

        with (
            mock.patch('src.tasks.adoption._ALIVE_POLL_SECONDS', 0.02),
            mock.patch('src.tasks.running.is_same_process', return_value=False),
            mock.patch('src.tasks.adoption.file.soft_remove'),
        ):
            adoption.adopt_previous_tasks(lambda pid: None, self._monitor)

        self.assertEqual([t.key for t in running.all_tasks()], [])
        self.assertEqual(self._state().get('compress'), StateChoices.finished)
