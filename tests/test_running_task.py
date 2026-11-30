"""运行中任务表: 收养路径的唯一凭据.

这里只钉住三件事: 登记能不能落到库里、进度偏移能不能续、以及**判断 pid 是否是
同一个进程** (pid 复用是收养最危险的失效 —— 认错进程就会去 SIGSTOP 一个无关进程).
"""

import os
import unittest
import unittest.mock

import psutil

from src.models._session import session
from src.models.running_task import Base, RunningTask
from src.tasks import running


class RunningTaskTest(unittest.TestCase):
    def setUp(self):
        self.key = 'deadbeef' * 4
        with session(Base.metadata) as s:
            s.query(RunningTask).delete()

    def _task(self):
        return next((t for t in running.all_tasks() if t.key == self.key), None)

    def _begin(self, pid: int | None = None) -> int:
        pid = pid if pid is not None else os.getpid()
        running.begin(
            key=self.key,
            input_path='/tmp/in.mp4',
            output_path='/tmp/out.mp4',
            pid=pid,
            progress_path='/tmp/progress.log',
            stderr_path='/tmp/ffmpeg.err',
        )
        return pid

    def test_begin_records_a_row_with_process_identity(self):
        pid = self._begin()

        tasks = running.all_tasks()

        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual((task.key, task.pid), (self.key, pid))
        self.assertEqual(task.output_path, '/tmp/out.mp4')
        self.assertAlmostEqual(float(task.pid_create_time), psutil.Process(pid).create_time(), places=2)

    def test_forget_removes_the_row(self):
        self._begin()

        running.forget(self.key)

        self.assertEqual(running.all_tasks(), [])

    def test_same_process_true_for_live_pid(self):
        pid = self._begin()

        self.assertTrue(running.is_same_process(running.all_tasks()[0]))
        self.assertTrue(psutil.pid_exists(pid))

    def test_same_process_false_when_process_gone(self):
        self._begin()
        task = running.all_tasks()[0]

        with unittest.mock.patch('src.tasks.running.psutil.Process', side_effect=psutil.NoSuchProcess(0)):
            self.assertFalse(running.is_same_process(task))

    def test_same_process_false_when_pid_was_reused(self):
        """pid 相同但启动时间不同 = 另一个进程. 这条是收养的安全底线."""
        self._begin()
        task = running.all_tasks()[0]
        task.pid_create_time = float(task.pid_create_time) - 60  # 假装记录来自一个更早的进程

        self.assertFalse(running.is_same_process(task))

    def test_same_process_false_when_uninspectable(self):
        """AccessDenied 之类的错误不能当成"活着"."""
        self._begin()
        task = running.all_tasks()[0]

        with unittest.mock.patch('src.tasks.running.psutil.Process', side_effect=psutil.AccessDenied(0)):
            self.assertFalse(running.is_same_process(task))
