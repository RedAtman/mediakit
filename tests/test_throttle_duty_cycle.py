"""限流"是否真的兑现"的护栏测试.

历史上这套限流多次在迭代中悄悄失效: 停止截止点用了过期的循环时间戳, 于是
SIGSTOP 之后几十毫秒就 SIGCONT, 日志照写, 但 17000s 的停止额度只兑现了 3500s.
所以这里不复刻实现细节, 只盯住三个可观测契约:

1. duty_cycle_stop_time 的数学 (给定 avg/target 该停多久);
2. 控制环长时间运行的交付占用必须收敛到 target, 且承诺的停顿要全额兑现;
3. 窗口语义 (resume 之后必须重新积累一整个窗口才能再决策).
"""

from unittest import TestCase, mock

from utils.throttle.throttler import MAX_STOP_TIME, MIN_STOP_TIME, WINDOW_SIZE, ProcessThrottler, duty_cycle_stop_time


class TestDutyCycleStopTime(TestCase):
    """策略公式: W*avg/(W+stop) <= target."""

    def test_halving_rate_needs_one_window(self):
        """占用是目标的 2 倍时需要停一整个窗口."""
        self.assertAlmostEqual(duty_cycle_stop_time(avg=100.0, target=50.0, window_seconds=4.0), 4.0)

    def test_stop_time_clamped_to_min(self):
        """低于调度粒度的需要也至少停一小段 (否则不停与多停都不对)."""
        self.assertEqual(duty_cycle_stop_time(avg=100.005, target=100.0, window_seconds=0.5), MIN_STOP_TIME)

    def test_slightly_over_budget_is_not_over_throttled(self):
        """只略超预算时必须按需停, 不能一律补到旧的下限 0.5s —— 那会把
        150% 的目标交付成 142% (0.5s 曾占 4s 窗口的 12.5%)."""
        self.assertAlmostEqual(duty_cycle_stop_time(avg=160.0, target=150.0, window_seconds=4.0), 0.2667, places=3)

    def test_stop_time_clamped_to_max(self):
        """严重超预算不能无限期冻结进程."""
        self.assertEqual(duty_cycle_stop_time(avg=10_000.0, target=1.0, window_seconds=4.0), MAX_STOP_TIME)

    def test_no_stop_when_within_target(self):
        self.assertEqual(duty_cycle_stop_time(avg=40.0, target=50.0, window_seconds=4.0), 0.0)
        self.assertEqual(duty_cycle_stop_time(avg=50.0, target=50.0, window_seconds=4.0), 0.0)

    def test_no_stop_for_non_positive_target(self):
        """target<=0 表示不限制."""
        self.assertEqual(duty_cycle_stop_time(avg=500.0, target=0, window_seconds=4.0), 0.0)

    def test_delivered_rate_matches_target_by_construction(self):
        """公式自洽: 窗口 W 内的 CPU 摊到 W+stop 后正好等于 target."""
        avg, target, window = 300.0, 120.0, 4.0
        stop = duty_cycle_stop_time(avg, target, window)
        self.assertGreater(stop, MIN_STOP_TIME)
        delivered = (window * avg) / (window + stop)
        self.assertAlmostEqual(delivered, target, places=6)


class TestControlLoopConvergence(TestCase):
    """用确定性时钟驱动真实控制环, 断言交付占用与承诺的停顿."""

    def _run_loop(self, target, seconds=60.0, free_rate=100.0, sample_interval=0.5):
        """返回 (throttler, 交付占用%, 单次最长请求停顿, 实测冻结秒数)."""
        clock = [0.0]
        consumed = [0.0]  # 目标进程累计消耗的 CPU 秒
        frozen = [0.0]  # 独立测量的"真正被冻住"的墙钟秒
        longest_stop = [0.0]
        throttler = ProcessThrottler(pid=9999, target_fn=lambda: target, sample_interval=sample_interval)

        def fake_sample(_pid):
            return consumed[0]

        def fake_sleep(seconds):
            if throttler._is_stopped_state:
                frozen[0] += seconds
            else:
                consumed[0] += free_rate / 100.0 * seconds
            clock[0] += seconds

        with (
            mock.patch('utils.throttle.throttler.sample_cpu_time', side_effect=fake_sample),
            mock.patch('utils.throttle.throttler.time.monotonic', side_effect=lambda: clock[0]),
            mock.patch.object(ProcessThrottler, '_wait', side_effect=lambda sec: fake_sleep(sec) or False),
            mock.patch('os.kill'),
        ):
            while clock[0] < seconds:
                before = throttler._requested_stop_total
                throttler._loop_once()
                longest_stop[0] = max(longest_stop[0], throttler._requested_stop_total - before)
            # 收尾: 把在途停顿跑完并结算, 否则恰好停在周期边界时会有一次
            # "已请求但未兑现" — 那是断言口径问题, 不是控制环问题.
            limit = seconds + MAX_STOP_TIME + 1.0
            while throttler._is_stopped_state and clock[0] < limit:
                throttler._loop_once()
            # 与生产退出路径一致: 在途停顿必须结算, 否则达成率凭空偏低
            throttler._finalize_stop_accounting()

        return throttler, consumed[0] / clock[0] * 100, longest_stop[0], frozen[0]

    def test_delivered_usage_converges_to_target(self):
        """自由运行 100% 时把目标压到 50%, 实际交付必须落在 50% 附近."""
        throttler, delivered, _, _ = self._run_loop(target=50)

        self.assertGreater(throttler.accounting[1], 0.0, '限流从未触发')
        self.assertAlmostEqual(delivered, 50.0, delta=6.0)

    def test_delivered_usage_tracks_target_across_budgets(self):
        """预算不是参考值: 交付必须贴着设定值, 尤其是"刚好略超预算"这段 ——
        曾经由于固定下限 0.5s (占 4s 窗口 12.5%), 150% 只能交付 142%."""
        for free, target in ((200, 150), (160, 150), (120, 100), (105, 100)):
            with self.subTest(free=free, target=target):
                throttler, delivered, _, _ = self._run_loop(target=target, seconds=120.0, free_rate=free)
                actual, requested = throttler.accounting

                self.assertAlmostEqual(delivered, target, delta=2.0)
                self.assertGreaterEqual(actual / requested, 0.98)
                self.assertLessEqual(actual / requested, 1.02)

    def test_recalculation_cannot_promise_less_than_already_frozen(self):
        """重算把计划缩到比已冻结时长还短时, 承诺额度必须停在已冻结时长上;
        否则实际/承诺 = 1034% (对拍里的 126% 就是这个机制)."""
        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._samples.extend([100.0] * WINDOW_SIZE)
        throttler._is_stopped_state = True
        throttler._stop_started_at = 100.0
        throttler._stop_until = 110.0
        throttler._current_stop_time = 10.0
        throttler._requested_stop_total = 10.0

        # avg 100 / 新目标 90 -> 只欠 0.44s, 但已冻结了 5s
        with mock.patch('utils.throttle.throttler.time.monotonic', return_value=105.0):
            throttler._recalculate_stop(90)

        self.assertAlmostEqual(throttler.accounting[1], 5.0, places=3)
        self.assertLessEqual(throttler._stop_until, 105.0, '已超额兑现的停顿应立刻结束')

    def test_override_storm_keeps_accounting_consistent(self):
        """生产里每次 touch override 都会在停顿中途重算额度. 反复重算不能让
        承诺值缩到已冻结时长以下 (对拍曾发现承诺比实际少 26%)."""
        clock = [0.0]
        consumed = [0.0]
        frozen = [0.0]
        schedule = [300, 25, 600, 50, 100, 500, 75]
        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 150)
        step = {'i': 0}

        def fake_sample(_pid):
            return consumed[0]

        def fake_wait(seconds):
            if throttler._is_stopped_state:
                frozen[0] += seconds
            else:
                consumed[0] += 2.0 * seconds  # 自由运行 200%
            clock[0] += seconds
            if throttler._cycles % 5 == 0:
                throttler.target = schedule[step['i'] % len(schedule)]
                step['i'] += 1
            return False

        with (
            mock.patch('utils.throttle.throttler.sample_cpu_time', side_effect=fake_sample),
            mock.patch('utils.throttle.throttler.time.monotonic', side_effect=lambda: clock[0]),
            mock.patch.object(ProcessThrottler, '_wait', side_effect=fake_wait),
            mock.patch('os.kill'),
        ):
            while clock[0] < 240:
                throttler._loop_once()
            limit = clock[0] + MAX_STOP_TIME + 5
            while throttler._is_stopped_state and clock[0] < limit:
                throttler._loop_once()
            throttler._finalize_stop_accounting()

        actual, requested = throttler.accounting
        self.assertLessEqual(actual, requested + 0.6, f'实际 {actual:.1f}s 超过了承诺 {requested:.1f}s')
        self.assertGreaterEqual(requested, 0.0)
        self.assertAlmostEqual(actual, frozen[0], delta=1.5, msg='账目与独立测量的冻结时长不一致')
        self.assertFalse(throttler._is_stopped_state)

    def test_unreachable_warning_ignores_near_miss(self):
        """天花板刚好贴着目标时不应告警 (target=1% / avg=20% -> 天花板 1.25%)."""
        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 1)

        with mock.patch('os.kill'):
            throttler._begin_stop(20.0, 1)

        self.assertFalse(throttler._unreachable_warned)

    def test_low_budget_is_reachable_on_multi_core_process(self):
        """6 核编码器 (600%) 想压到 50%: 需要停 44s, 必须真的能停到 ——
        30s 上限下只交付 70%, 即 -c 50 完全失效 (实测)."""
        throttler, delivered, _, _ = self._run_loop(target=50, seconds=300.0, free_rate=600.0)

        self.assertAlmostEqual(delivered, 50.0, delta=3.0)
        self.assertGreater(throttler.accounting[1], 0.0)

    def test_unreachable_target_is_reported_not_silent(self):
        """预算低于上限能覆盖的范围时要显式警告 (一次), 而不是静默少给."""
        throttler, delivered, _, _ = self._run_loop(target=10, seconds=300.0, free_rate=600.0)

        ceiling = 4.0 * 600.0 / (4.0 + MAX_STOP_TIME)
        self.assertAlmostEqual(delivered, ceiling, delta=3.0)
        self.assertTrue(throttler._unreachable_warned, '达不到的预算必须告警')

    def test_unreachable_warning_fires_once_per_process(self):
        from utils.throttle.throttler import ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 10)
        throttler._samples.extend([600.0] * WINDOW_SIZE)

        with mock.patch('os.kill'), self.assertLogs(level='WARNING') as captured:
            throttler._begin_stop(600.0, 10)
            throttler._begin_stop(600.0, 10)

        warnings = [line for line in captured.output if 'unreachable' in line]
        self.assertEqual(len(warnings), 1)

    def test_promised_stop_time_is_fully_served(self):
        """承诺的停顿必须全额兑现 —— 这里曾经只有 17%."""
        throttler, _, _, _ = self._run_loop(target=50)

        actual, requested = throttler.accounting
        achieved = actual / requested
        self.assertGreaterEqual(achieved, 0.98)
        # 上限防的是反方向的失效: 停下去就不再醒 (进程看起来挂死)
        self.assertLessEqual(achieved, 1.02)

    def test_no_stop_when_target_above_free_rate(self):
        """目标高于实际占用时完全不该冻结进程."""
        throttler, delivered, _, _ = self._run_loop(target=200)

        self.assertEqual(throttler.accounting[1], 0.0)
        self.assertEqual(delivered, 100.0)

    def test_each_stop_stays_within_limits(self):
        """每段停顿都在 [MIN_STOP_TIME, MAX_STOP_TIME] 之内."""
        throttler, _, longest_stop, _ = self._run_loop(target=1, seconds=200.0)

        self.assertGreater(throttler.accounting[1], 0.0)
        self.assertGreaterEqual(longest_stop, MIN_STOP_TIME)
        self.assertLessEqual(longest_stop, MAX_STOP_TIME)

    def test_stop_accounting_matches_measured_frozen_time(self):
        """账上的"实停"必须等于独立测量的冻结时长 —— 截止点一旦被回填,
        账目会自洽地谎报 100%, 只有这条能揭穿."""
        throttler, delivered, _, frozen = self._run_loop(target=50)

        self.assertAlmostEqual(throttler.accounting[0], frozen, delta=1.0)
        self.assertAlmostEqual(delivered, 50.0, delta=6.0)

    def test_fine_grained_polling_keeps_achieved_ratio(self):
        """采样间隔 0.05s 时, 一个间隔的时间戳误差就会把达成率拉出 95%."""
        throttler, _, _, _ = self._run_loop(target=50, seconds=6.0, sample_interval=0.05)

        actual, requested = throttler.accounting
        achieved = actual / requested
        self.assertGreaterEqual(achieved, 0.95)
        self.assertLessEqual(achieved, 1.2)


class TestWindowSemantics(TestCase):
    """resume 之后必须重新积累一整个窗口, 不能用追赶突发直接决策."""

    @mock.patch('os.kill')
    def test_window_refills_after_resume(self, mock_kill):
        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._samples.extend([100.0] * WINDOW_SIZE)
        throttler._is_stopped_state = True
        throttler._stop_until = 0.0
        throttler._sample_cpu = mock.Mock(return_value=100.0)

        throttler._loop_once()  # 额度已用完 -> SIGCONT
        mock_kill.assert_called_with(9999, mock.ANY)
        self.assertFalse(throttler._is_stopped_state)
        self.assertEqual(len(throttler._samples), 0, 'resume 后必须清空窗口')

        mock_kill.reset_mock()
        for _ in range(WINDOW_SIZE - 1):
            throttler._loop_once()
            mock_kill.assert_not_called()

        throttler._loop_once()  # 第 WINDOW_SIZE 个样本到齐才允许决策
        self.assertTrue(throttler._is_stopped_state)


class TestExitSummary(TestCase):
    """退出日志必须自证"承诺 vs 兑现", 这是事后审计的唯一凭据."""

    @mock.patch('os.kill')
    def test_exit_log_reports_achieved_ratio(self, mock_kill):
        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 50)
        throttler._requested_stop_total = 10.0
        throttler._actual_stop_total = 9.5
        throttler._samples.extend([50.0] * WINDOW_SIZE)
        throttler.stop()

        with self.assertLogs(level='INFO') as captured:
            throttler.run()

        summary = [line for line in captured.output if 'ProcessThrottler stopped' in line]
        self.assertEqual(len(summary), 1)
        self.assertIn('stopped=9.5s/10.0s (95%)', summary[0])
