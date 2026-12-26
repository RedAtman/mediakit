"""长任务脱手: 进度落文件、登记运行中任务、stop 不再打断编码.

为什么必须钉住:
- `-progress pipe:1` 的管道握在 daemon 手里, daemon 一退子进程下一次写进度就 EPIPE;
- 登记缺失 = 之后无人收养, 也就不能脱手;
- 任务键会拼进文件名, 必须严格校验, 否则能写到任意位置.
"""

import os
import tempfile
import unittest
import unittest.mock as mock

from utils.command import CommandExecutor, _progress_to_file
from utils.process.parser import FollowingFile


class ProgressRedirectTest(unittest.TestCase):
    def test_rewrites_pipe_target_to_file(self):
        command = ['ffmpeg', '-y', '-progress', 'pipe:1', '-nostats', '-i', 'in.mp4']

        rewritten = _progress_to_file(command, '/tmp/tasks/x.progress')

        self.assertEqual(
            rewritten, ['ffmpeg', '-y', '-progress', 'file:/tmp/tasks/x.progress', '-nostats', '-i', 'in.mp4']
        )
        self.assertEqual(command[3], 'pipe:1', '原命令不能被就地改写')

    def test_leaves_commands_without_progress_untouched(self):
        command = ['mv', 'a', 'b']

        self.assertEqual(_progress_to_file(command, '/tmp/p'), command)


class RunDetachedTest(unittest.TestCase):
    KEY = 'a' * 32

    def setUp(self):
        CommandExecutor.task_hooks = None
        CommandExecutor.coordinator = None

    def tearDown(self):
        CommandExecutor.task_hooks = None
        CommandExecutor.coordinator = None

    def test_falls_back_to_run_when_nobody_registers_tasks(self):
        """没人登记 = 今后没人收养, 就不该脱手."""
        with mock.patch.object(CommandExecutor, 'run', return_value='ok') as run:
            result = CommandExecutor.run_detached(['/bin/true'], None, self.KEY, '/tmp/in', '/tmp/out')

        self.assertEqual(result, 'ok')
        run.assert_called_once()

    def test_rejects_a_key_that_is_not_a_media_md5(self):
        """键会进文件名: 只接受 32 位十六进制, 其它一律退回同步路径."""
        CommandExecutor.task_hooks = mock.Mock()
        with mock.patch.object(CommandExecutor, 'run', return_value='ok') as run:
            result = CommandExecutor.run_detached(['/bin/true'], None, '../../etc/passwd', '/tmp/in', '/tmp/out')

        self.assertEqual(result, 'ok')
        run.assert_called_once()
        CommandExecutor.task_hooks.begin.assert_not_called()

    def test_registers_the_running_task_and_forgets_it_afterwards(self):
        hooks = mock.Mock()
        CommandExecutor.task_hooks = hooks
        monitor = mock.Mock()
        seen = {}

        def fake_dir():
            seen['dir'] = tempfile.mkdtemp()
            return seen['dir']

        with mock.patch.object(CommandExecutor, 'task_dir', side_effect=fake_dir):
            CommandExecutor.run_detached(
                ['/bin/sh', '-c', 'echo frame=1'], monitor, self.KEY, '/tmp/in.mp4', '/tmp/out.mp4'
            )

        begin_kwargs = hooks.begin.call_args.kwargs
        self.assertEqual(begin_kwargs['key'], self.KEY)
        self.assertEqual(begin_kwargs['output_path'], '/tmp/out.mp4')
        self.assertEqual(begin_kwargs['progress_path'], os.path.join(seen['dir'], f'{self.KEY}.progress'))
        self.assertTrue(os.path.exists(begin_kwargs['stderr_path']), 'stderr 必须落在文件里, 不能接管道')
        hooks.forget.assert_called_once_with(self.KEY)
        # 进度源: 文件追随器 (不是管道)
        self.assertIsInstance(monitor.run.call_args.args[0], FollowingFile)


class DetachedJournalTest(unittest.TestCase):
    KEY = 'd' * 32

    def setUp(self):
        CommandExecutor.coordinator = None

    def tearDown(self):
        CommandExecutor.task_hooks = None

    # monitor 崩掉现在不再抛错 (见 MonitorFailureFallbackTest): 进程仍被 wait() 到结束,
    # 所以"子进程还活着却没人管"这条路径已经不存在了.

    def test_kills_the_child_when_registration_fails(self):
        """登记失败还留着进程 = 一个没人收养、又会被二次编码的孤儿."""
        hooks = mock.Mock()
        hooks.begin.side_effect = RuntimeError('db down')
        CommandExecutor.task_hooks = hooks

        with mock.patch.object(CommandExecutor, 'task_dir', side_effect=tempfile.mkdtemp):
            with self.assertRaises(RuntimeError):
                CommandExecutor.run_detached(['/bin/sh', '-c', 'sleep 5'], None, self.KEY, '/tmp/i', '/tmp/o')

        hooks.forget.assert_not_called()

    def test_forgets_the_row_after_the_child_finishes(self):
        hooks = mock.Mock()
        CommandExecutor.task_hooks = hooks

        with mock.patch.object(CommandExecutor, 'task_dir', side_effect=tempfile.mkdtemp):
            CommandExecutor.run_detached(['/bin/sh', '-c', 'true'], None, self.KEY, '/tmp/i', '/tmp/o')

        hooks.forget.assert_called_once_with(self.KEY)


class FollowingFileTest(unittest.TestCase):
    def test_reads_growing_file_then_stops_when_process_is_gone(self):
        tmp = tempfile.NamedTemporaryFile('w', suffix='.progress', delete=False)
        tmp.write('frame=1\nframe=2\n')
        tmp.close()
        follower = FollowingFile(tmp.name, is_running=lambda: False)

        try:
            lines = []
            while True:
                line = follower.readline()
                if not line:
                    break
                lines.append(line)
        finally:
            follower.close()
            os.unlink(tmp.name)

        self.assertEqual(lines, ['frame=1\n', 'frame=2\n'])


class MonitorFailureFallbackTest(unittest.TestCase):
    """进度读取崩了也不能把任务/线程带死 (磁盘满就是这样冻了 9.5 小时)."""

    KEY = 'f' * 32

    def setUp(self):
        CommandExecutor.coordinator = None

    def tearDown(self):
        CommandExecutor.task_hooks = None

    def test_run_detached_survives_a_monitor_crash(self):
        hooks = mock.Mock()
        CommandExecutor.task_hooks = hooks
        monitor = mock.Mock()
        monitor.run.side_effect = RuntimeError('update_state exploded')

        with mock.patch.object(CommandExecutor, 'task_dir', side_effect=tempfile.mkdtemp):
            result = CommandExecutor.run_detached(['/bin/sh', '-c', 'true'], monitor, self.KEY, '/tmp/i', '/tmp/o')

        self.assertEqual(result, '')
        hooks.forget.assert_called_once_with(self.KEY)


class ForgetFailureTest(unittest.TestCase):
    """注销登记失败 (存储不可写) 不能从 finally 抛出: 那会覆盖原始异常,
    并把一个已经完成的编码判成失败."""

    KEY = 'e' * 32

    def setUp(self):
        CommandExecutor.coordinator = None

    def tearDown(self):
        CommandExecutor.task_hooks = None

    def test_forget_failure_is_swallowed_and_keeps_the_row(self):
        from sqlalchemy.exc import OperationalError

        hooks = mock.Mock()
        hooks.forget.side_effect = OperationalError('stmt', {}, Exception('unable to open database file'))
        CommandExecutor.task_hooks = hooks

        with mock.patch.object(CommandExecutor, 'task_dir', side_effect=tempfile.mkdtemp):
            result = CommandExecutor.run_detached(['/bin/sh', '-c', 'true'], None, self.KEY, '/tmp/i', '/tmp/o')

        self.assertEqual(result, '', '任务本身应当正常返回 (returncode 0)')
        hooks.forget.assert_called_once_with(self.KEY)

    def test_forget_and_logging_failure_are_both_swallowed(self):
        hooks = mock.Mock()
        hooks.forget.side_effect = OSError(24, 'Too many open files')
        CommandExecutor.task_hooks = hooks

        with (
            mock.patch.object(CommandExecutor, 'task_dir', side_effect=tempfile.mkdtemp),
            mock.patch('utils.command.logger.warning', side_effect=OSError(24, 'Too many open files')),
        ):
            result = CommandExecutor.run_detached(['/bin/sh', '-c', 'true'], None, self.KEY, '/tmp/i', '/tmp/o')

        self.assertEqual(result, '')
        hooks.forget.assert_called_once_with(self.KEY)
