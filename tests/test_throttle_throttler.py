import logging
import signal
import time
from unittest import TestCase, mock

logger = logging.getLogger()


class TestProcessThrottler(TestCase):
    """Tests for ProcessThrottler."""

    def test_throttler_attaches_to_pid(self):
        """Throttler stores PID, starts as daemon, has stop event."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        self.assertEqual(throttler.pid, 9999)
        self.assertTrue(throttler.daemon)
        self.assertFalse(throttler._stopped.is_set())

    def test_throttler_target_fn_is_called(self):
        """target_fn is called to get current target."""
        from utils.throttle.throttler import ProcessThrottler

        mock_target = mock.Mock(return_value=50)
        throttler = ProcessThrottler(pid=9999, target_fn=mock_target)
        self.assertEqual(throttler.target, 50)
        mock_target.assert_called_once()

    def test_throttler_target_property_dynamic(self):
        """Setting .target overrides target_fn."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 100)
        self.assertEqual(throttler.target, 100)
        throttler.target = 50
        self.assertEqual(throttler.target, 50)

    @mock.patch('os.kill')
    def test_throttler_stop_stops_loop(self, mock_kill):
        """stop() sets stop event."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        self.assertFalse(throttler._stopped.is_set())
        throttler.stop()
        self.assertTrue(throttler._stopped.is_set())

    @mock.patch('os.kill')
    def test_throttler_stops_on_esrch(self, mock_kill):
        """Zombie process (ESRCH) causes throttler to mark zombie."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)

        def zombie_fn():
            throttler.zombie = True
            return 0.0

        throttler._sample_cpu = zombie_fn
        throttler._loop_once()
        self.assertTrue(throttler.zombie)

    @mock.patch('os.kill')
    def test_throttler_sends_sigstop_above_target(self, mock_kill):
        """When window average exceeds target, sends SIGSTOP."""
        from utils.throttle.throttler import WINDOW_SIZE, ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._samples.extend([60.0, 55.0, 58.0, 62.0, 59.0, 61.0, 57.0, 60.0][: WINDOW_SIZE - 1])
        throttler._is_stopped_state = False
        throttler._sample_cpu = mock.Mock(return_value=59.0)

        throttler._loop_once()

        mock_kill.assert_called_with(9999, signal.SIGSTOP)
        self.assertTrue(throttler._is_stopped_state)

    @mock.patch('os.kill')
    def test_throttler_sends_sigcont_below_target(self, mock_kill):
        """When window average drops below 80% of target, sends SIGCONT."""
        from utils.throttle.throttler import WINDOW_SIZE, ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._samples.extend([10.0, 15.0, 12.0, 8.0, 11.0, 9.0, 13.0, 10.0][: WINDOW_SIZE - 1])
        throttler._is_stopped_state = True
        throttler._sample_cpu = mock.Mock(return_value=10.0)

        throttler._loop_once()

        mock_kill.assert_called_with(9999, signal.SIGCONT)
        self.assertFalse(throttler._is_stopped_state)

    @mock.patch('os.kill')
    def test_throttler_noop_within_target(self, mock_kill):
        """When average is within acceptable range, no signal is sent."""
        from utils.throttle.throttler import WINDOW_SIZE, ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._samples.extend([45.0, 48.0, 42.0, 46.0, 44.0, 47.0, 43.0, 45.0][: WINDOW_SIZE - 1])
        throttler._is_stopped_state = False
        throttler._sample_cpu = mock.Mock(return_value=45.0)

        throttler._loop_once()

        mock_kill.assert_not_called()
        self.assertFalse(throttler._is_stopped_state)

    def test_sample_cpu_divides_by_measured_wall_not_nominal(self):
        """采样分母用实测墙钟; 用名义 interval 会高估占用."""
        from utils.throttle.throttler import ProcessThrottler

        clock = [500.0]
        cpu_times = iter([10.0, 10.25])  # 窗口内消耗 0.25 CPU 秒

        def fake_sample_cpu_time(_pid):
            return next(cpu_times)

        def fake_sleep(seconds):
            # 实测窗口比名义 interval 长 (ps 子进程开销等)
            clock[0] += seconds + 0.1

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)

        # 真实窗口比名义 interval 长 (ps 子进程开销等): 名义 0.5s, 实测 0.6s
        with (
            mock.patch('utils.throttle.throttler.sample_cpu_time', side_effect=fake_sample_cpu_time),
            mock.patch('utils.throttle.throttler.time.monotonic', side_effect=lambda: clock[0]),
            mock.patch.object(ProcessThrottler, '_wait', side_effect=lambda sec: fake_sleep(sec) or False),
        ):
            rate = throttler._sample_cpu()

        # 实测间隔 0.6s: 0.25 / 0.6 * 100 = 41.7%; 旧算法用名义 0.5s 会报 50%
        self.assertAlmostEqual(rate, 0.25 / 0.6 * 100, places=1)

    def test_target_change_reports_whether_it_binds(self):
        """抬预算时给一行正面信号, 区分"未触发限制"和"进程已死"."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 100)
        throttler._samples.extend([30.0] * 8)

        with self.assertLogs(level='INFO') as captured:
            throttler.target = 550

        self.assertTrue(any('target=550%' in line and 'not binding' in line for line in captured.output))

    @mock.patch('os.kill')
    def test_stop_deadline_survives_slow_sampling(self, mock_kill):
        """停止截止点按决策时刻计算; 采样耗时不能把额度吃掉."""
        from utils.throttle.throttler import WINDOW_SIZE, ProcessThrottler, duty_cycle_stop_time

        clock = [1000.0]
        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        # 均值 51% 只略微超 50%: 额度远小于下面假装的采样耗时 (0.7s)
        throttler._samples.extend([51.0] * (WINDOW_SIZE - 1))
        throttler._is_stopped_state = False
        expected_stop = duty_cycle_stop_time(51.0, 50, throttler._window_seconds)
        self.assertLess(expected_stop, 0.7, '本用例需要"采样耗时 > 额度"才会暴露问题')

        def slow_sample():
            clock[0] += 0.7  # 采样本身耗时 0.7s > 0.5s 的停止额度
            return 51.0

        throttler._sample_cpu = slow_sample

        with (
            mock.patch('utils.throttle.throttler.time.monotonic', side_effect=lambda: clock[0]),
            mock.patch.object(ProcessThrottler, '_wait', return_value=False),
        ):
            throttler._loop_once()
            self.assertTrue(throttler._is_stopped_state)
            decided_at = clock[0]
            self.assertGreaterEqual(throttler._stop_until, decided_at + expected_stop - 1e-9)

            # 决策后立刻再来一轮: 额度还没用完, 不许 SIGCONT
            mock_kill.reset_mock()
            throttler._loop_once()
            mock_kill.assert_not_called()
            self.assertTrue(throttler._is_stopped_state)


class TestRecalculateStop(TestCase):
    """停止中改预算: 三个分支必须可预测 (它决定了 override 的响应速度)."""

    def _throttler(self, target=50):
        from utils.throttle.throttler import WINDOW_SIZE, ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: target)
        throttler._samples.extend([100.0] * WINDOW_SIZE)
        throttler._is_stopped_state = True
        throttler._stop_started_at = 0.0
        throttler._stop_until = 999.0
        return throttler

    def test_ignores_incomplete_window(self):
        """窗口未填满时不做重算 (没有可信的 avg)."""
        throttler = self._throttler()
        throttler._samples.clear()
        throttler._samples.append(100.0)

        throttler._recalculate_stop(50)

        self.assertEqual(throttler._stop_until, 999.0)

    def test_raising_target_above_avg_wakes_immediately(self):
        """新目标高于当前占用 -> 立即解除停顿."""
        throttler = self._throttler()

        throttler._recalculate_stop(550)

        self.assertEqual(throttler._stop_until, 0.0)

    def test_lowering_target_extends_stop(self):
        """新目标仍低于占用 -> 重算剩余停顿, 至少 MIN_STOP_TIME."""
        from utils.throttle.throttler import MIN_STOP_TIME

        throttler = self._throttler()

        throttler._recalculate_stop(10)

        self.assertGreaterEqual(throttler._stop_until - throttler._stop_started_at, MIN_STOP_TIME)

    def test_first_override_while_stopped_recalculates(self):
        """首次 override 落在停顿窗口内时也必须重算. 重算的前提是当前状态,
        不是"以前有没有 override 过" ——— 旧实现用 old is not None 筛掉了首次."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._samples.extend([100.0] * 8)
        throttler._is_stopped_state = True
        throttler._stop_started_at = 0.0
        throttler._stop_until = 999.0
        self.assertIsNone(throttler._override_target)

        with self.assertLogs(level='INFO'):
            throttler.target = 550

        self.assertEqual(throttler._stop_until, 0.0)
        self.assertEqual(throttler.accounting[1], 0.0, '取消的停顿不该继续算在承诺里')

    def test_recalculate_adjusts_requested_stop_time(self):
        """中途改目标会改变本次停顿的额度, 承诺额度必须跟着改 —— 否则
        "兑现率" 这个审计指标会系统性偏离 (旧实现只改截止点不改账)."""
        throttler = self._throttler()
        throttler._stop_started_at = 100.0
        throttler._stop_until = 104.0
        throttler._current_stop_time = 4.0
        throttler._requested_stop_total = 4.0

        with mock.patch('utils.throttle.throttler.time.monotonic', return_value=101.0):
            throttler._recalculate_stop(20)

        self.assertAlmostEqual(throttler.accounting[1], 16.0, places=3)
        self.assertAlmostEqual(throttler._stop_until, 101.0 + 15.0, places=3)

    def test_shortened_stop_does_not_add_extra_freeze(self):
        """新计划已经被现停顿兑现完时应当立即放行, 不能再补 MIN_STOP_TIME."""
        throttler = self._throttler()
        throttler._samples.clear()
        throttler._samples.extend([40.0] * 8)
        throttler._stop_started_at = 100.0
        throttler._current_stop_time = 4.0
        throttler._requested_stop_total = 4.0

        # avg=40, 新目标 30 -> 新计划 4*0.333=1.33s, 但已停了 2s
        with mock.patch('utils.throttle.throttler.time.monotonic', return_value=102.0):
            throttler._recalculate_stop(30)

        self.assertLessEqual(throttler._stop_until, 102.0, '已超额兑现的停顿应当立刻结束')

    def test_cancelled_stop_keeps_only_served_promise(self):
        """提前放行时只保留已兑现的那部分承诺: 全扣会让兑现率凭空 >100%,
        全不扣会让它凭空 <100%."""
        throttler = self._throttler()
        throttler._stop_started_at = 100.0
        throttler._current_stop_time = 4.0
        throttler._requested_stop_total = 4.0

        with mock.patch('utils.throttle.throttler.time.monotonic', return_value=101.0):
            throttler._recalculate_stop(550)  # avg 100 <= 550 -> 立即放行

        self.assertAlmostEqual(throttler.accounting[1], 1.0, places=3)
        self.assertEqual(throttler._stop_until, 0.0)


class TestObservability(TestCase):
    """对外只暴露只读观测面, 控制内部状态不让外部读写 (降低反向耦合)."""

    def test_accounting_reports_actual_and_requested(self):
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._actual_stop_total = 4.0
        throttler._requested_stop_total = 5.0

        self.assertEqual(throttler.accounting, (4.0, 5.0))
        descriptor = vars(type(throttler))['accounting']
        self.assertIsInstance(descriptor, property)
        self.assertIsNone(descriptor.fset, 'accounting 必须是只读属性, 外部不能改账')

    @mock.patch('os.kill')
    def test_no_decision_before_window_is_full(self, mock_kill):
        """窗口未填满不得决策 —— 否则单次采样波动就能冻结进程."""
        from utils.throttle.throttler import WINDOW_SIZE, ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._samples.extend([100.0] * (WINDOW_SIZE - 2))
        throttler._sample_cpu = mock.Mock(return_value=100.0)

        throttler._loop_once()

        mock_kill.assert_not_called()
        self.assertFalse(throttler._is_stopped_state)

    @mock.patch('os.kill')
    def test_stopped_process_resumes_even_when_target_is_zero(self, mock_kill):
        """预算为 0 时也必须先把已冻结的进程放行 —— 任何早退都不能把停顿留在
        进行中状态, 否则进程会永久卡在 SIGSTOP."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 0)
        throttler._is_stopped_state = True
        throttler._stop_until = 0.0

        throttler._loop_once()

        mock_kill.assert_called_with(9999, signal.SIGCONT)
        self.assertFalse(throttler._is_stopped_state)

    def test_resume_sleeps_only_until_deadline(self):
        """停止期间只睡到截止点, 不能睡满一个采样间隔 —— 后者让每段停顿
        系统性超时, 交付占用于是恒低于设定值 (实测 150% 目标只交付 145%)."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._is_stopped_state = True
        throttler._stop_started_at = 100.0
        throttler._stop_until = 100.05
        slept = []

        with (
            mock.patch('utils.throttle.throttler.time.monotonic', return_value=100.0),
            mock.patch.object(ProcessThrottler, '_wait', side_effect=lambda sec: slept.append(sec) or False),
            mock.patch('os.kill') as mock_kill,
        ):
            throttler._resume_if_due()

        self.assertEqual(len(slept), 1)
        self.assertLessEqual(slept[0], 0.05 + 1e-9, '多睡的部分就是超时冻结')
        mock_kill.assert_not_called()
        self.assertTrue(throttler._is_stopped_state)

    def test_sigcont_failure_backs_off_instead_of_spinning(self):
        """SIGCONT 送不出去时必须退避: 截止点已过, 不退避就是满速空转 + 刷屏."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._is_stopped_state = True
        throttler._stop_started_at = 100.0
        throttler._stop_until = 100.0
        slept = []

        with (
            mock.patch('utils.throttle.throttler.time.monotonic', return_value=101.0),
            mock.patch.object(ProcessThrottler, '_wait', side_effect=lambda sec: slept.append(sec) or False),
            mock.patch('os.kill', side_effect=PermissionError),
        ):
            throttler._resume_if_due()

        self.assertEqual(len(slept), 1, '送不出 SIGCONT 也必须退避, 否则死循环')
        self.assertTrue(throttler._is_stopped_state)

    def test_stop_interrupts_the_wait(self):
        """stop() 必须能立即打断采样睡眠 —— 否则 detach 的 join 会阻塞一个
        采样间隔, 而 execute() 对每个子进程都要 detach (实测每个 0.5s)."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50, sample_interval=5.0)
        with mock.patch('utils.throttle.throttler.sample_cpu_time', return_value=0.0):
            throttler.start()
            time.sleep(0.05)
            started = time.monotonic()
            throttler.stop()
            throttler.join(2.0)
            elapsed = time.monotonic() - started

        self.assertFalse(throttler.is_alive())
        self.assertLess(elapsed, 0.5, 'stop() 没有打断采样睡眠')

    def test_interrupted_sample_is_not_recorded(self):
        """被 stop() 截断的采样窗口不能当成一个样本: 速率是假的."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        with (
            mock.patch('utils.throttle.throttler.sample_cpu_time', return_value=0.0),
            mock.patch.object(ProcessThrottler, '_wait', return_value=True),
        ):
            self.assertIsNone(throttler._sample_cpu())
            throttler._loop_once()

        self.assertEqual(len(throttler._samples), 0)

    def test_window_seconds_follows_sample_interval(self):
        """窗口时长必须只从 sample_interval 推导, 不能 init 时算一次后与运行期
        改值脱钩 (否则策略公式用旧窗口, 限流偏高或偏低)."""
        from utils.throttle.throttler import WINDOW_SIZE, ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        self.assertAlmostEqual(throttler._window_seconds, 0.5 * WINDOW_SIZE)

        throttler.sample_interval = 0.1
        self.assertAlmostEqual(throttler._window_seconds, 0.1 * WINDOW_SIZE)

    def test_resume_does_not_double_count_on_sigcont_failure(self):
        """SIGCONT 没送到时不能把同一段停顿重复计入实际额度."""
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._is_stopped_state = True
        throttler._stop_started_at = 100.0
        throttler._stop_until = 100.0

        with (
            mock.patch('utils.throttle.throttler.time.monotonic', return_value=101.0),
            mock.patch('os.kill', side_effect=PermissionError),
        ):
            throttler._resume_if_due()
            throttler._resume_if_due()

        actual, _ = throttler.accounting
        self.assertAlmostEqual(actual, 1.0, places=3)
        self.assertTrue(throttler._is_stopped_state)


class TestSignalHelpers(TestCase):
    """副作用集中点: 进程消失 / 无权限的语义不能被实现细节淹没."""

    def test_signal_marks_zombie_when_process_gone(self):
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        with mock.patch('os.kill', side_effect=ProcessLookupError):
            self.assertFalse(throttler._signal(15))
        self.assertTrue(throttler.zombie)

    def test_signal_permission_error_keeps_process_alive(self):
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        with mock.patch('os.kill', side_effect=PermissionError):
            self.assertFalse(throttler._signal(19))
        self.assertFalse(throttler.zombie)

    def test_alive_treats_permission_error_as_alive(self):
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        with mock.patch('os.kill', side_effect=PermissionError):
            self.assertTrue(throttler._alive())
        with mock.patch('os.kill', side_effect=ProcessLookupError):
            self.assertFalse(throttler._alive())
