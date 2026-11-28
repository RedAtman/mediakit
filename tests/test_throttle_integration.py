import logging
import os
import signal
import tempfile
import time
from unittest import TestCase, mock

logger = logging.getLogger()


class TestFileOverrideIntegration(TestCase):
    """Integration tests for file-based CPU override.

    override 文件路径可注入, 因为默认的 /tmp/mediakit_cpu_* 是进程间共享的:
    其他 CPULimiterCoordinator 实例的监视线程每 2s 会扫描并删除匹配文件,
    测试刚创建的文件可能在断言前就被别人删掉 (CI 上偶发)。
    """

    def test_file_override_detected_and_target_updated(self):
        """File override changes _manual_target and propagates to throttlers."""
        from utils.throttle.coordinator import CPULimiterCoordinator

        override_dir = tempfile.mkdtemp()
        coord = CPULimiterCoordinator(
            default_limit=100, auto_mode=True, file_override_pattern=os.path.join(override_dir, 'mediakit_cpu_*')
        )
        coord._stop_monitor()

        filepath = os.path.join(override_dir, 'mediakit_cpu_7')
        try:
            # Create the file
            open(filepath, 'w').close()
            self.assertTrue(os.path.exists(filepath))

            # Scan should find and process it
            coord._scan_file_override()

            # File should be removed after processing
            self.assertFalse(os.path.exists(filepath))

            # Manual override should be active with target 7
            self.assertTrue(coord._manual_override_active)
            self.assertEqual(coord._manual_target, 7)
        finally:
            if os.path.exists(filepath):
                os.remove(filepath)

    def test_file_override_propagates_to_existing_throttlers(self):
        """File override updates the target of already-running throttlers."""
        from utils.throttle.coordinator import CPULimiterCoordinator

        override_dir = tempfile.mkdtemp()
        coord = CPULimiterCoordinator(
            default_limit=100, auto_mode=False, file_override_pattern=os.path.join(override_dir, 'mediakit_cpu_*')
        )
        coord._stop_monitor()

        # Attach throttlers (simulating ffmpeg start)
        coord.attach(9998)
        coord.attach(9997)
        # Now simulate file override: touch mediakit_cpu_3 in the private dir
        filepath = os.path.join(override_dir, 'mediakit_cpu_3')
        try:
            open(filepath, 'w').close()
            coord._scan_file_override()

            # Manual target should be updated
            self.assertEqual(coord._manual_target, 3)

            # Each throttler should have target = max(int(3/2), 1) = 1
            # (manual override mode: no MIN_PER_WORKER floor)
            info_1 = coord._throttlers[9998]
            info_2 = coord._throttlers[9997]
            self.assertEqual(info_1['throttler'].target, 1)
            self.assertEqual(info_2['throttler'].target, 1)
        finally:
            if os.path.exists(filepath):
                os.remove(filepath)

        coord.detach(9998)
        coord.detach(9997)

    def test_detach_joins_throttler_thread(self):
        """detach 必须等线程真的退出: 否则它睡醒后会给已回收的 PID 发信号,
        日志也会落到测试收尾之后 (全量跑时表现为 I/O on closed file)."""
        from utils.throttle.coordinator import CPULimiterCoordinator

        coord = CPULimiterCoordinator(default_limit=100, auto_mode=True)
        coord._stop_monitor()
        coord.attach(9996)
        thread = coord._throttlers[9996]['throttler']

        coord.detach(9996)

        self.assertFalse(thread.is_alive())

    def test_attach_redistributes_budget_to_existing_workers(self):
        """第二个 worker 进来时, 已有的 worker 必须让出一半预算 —— 否则
        预算 400 / 1 个 worker = 400, 第二个进来后合计 600, 实际占用超出设定."""
        from utils.throttle.coordinator import CPULimiterCoordinator

        coord = CPULimiterCoordinator(default_limit=100, auto_mode=False)
        coord._stop_monitor()
        coord.attach(9988)
        coord.set_manual_override(400)
        self.assertEqual(coord._throttlers[9988]['throttler'].target, 400)

        coord.attach(9989)

        self.assertEqual(coord._throttlers[9988]['throttler'].target, 200, '旧 worker 必须让出一半')
        self.assertEqual(coord._throttlers[9989]['throttler'].target, 200)
        coord.detach(9988)
        coord.detach(9989)

    def test_detach_redistributes_budget_to_survivors(self):
        """一个 worker 结束后, 剩下的必须拿到重新分配的预算. 否则在手动 override
        模式下 (没有 2s 定时推送) 最后一个 worker 会永远困在 预算/N."""
        from utils.throttle.coordinator import CPULimiterCoordinator

        coord = CPULimiterCoordinator(default_limit=100, auto_mode=False)
        coord._stop_monitor()
        coord.attach(9994)
        coord.attach(9995)
        coord.set_manual_override(400)
        self.assertEqual(coord._throttlers[9994]['throttler'].target, 200)
        self.assertEqual(coord._throttlers[9995]['throttler'].target, 200)

        coord.detach(9995)

        self.assertEqual(coord._throttlers[9994]['throttler'].target, 400, '幸存者应该接管全部预算')
        coord.detach(9994)

    def test_zombie_cleanup_redistributes_budget(self):
        """僵尸清理后同样要重新分配, 不能等下一次 override."""
        from utils.throttle.coordinator import CPULimiterCoordinator

        coord = CPULimiterCoordinator(default_limit=100, auto_mode=False)
        coord._stop_monitor()
        coord.attach(9990)
        coord.attach(9991)
        coord.set_manual_override(400)
        coord._throttlers[9991]['throttler'].zombie = True

        coord._cleanup_zombies()

        self.assertNotIn(9991, coord._throttlers)
        self.assertEqual(coord._throttlers[9990]['throttler'].target, 400)
        coord.detach(9990)

    def test_detach_returns_promptly(self):
        """detach 挂在一个活进程的采样中间时也必须立即返回 —— 它挂在
        execute() 的 finally 上, 每个 mv/cp/ffprobe/ffmpeg 都会走一次."""
        import subprocess

        from utils.throttle.coordinator import CPULimiterCoordinator

        coord = CPULimiterCoordinator(default_limit=100, auto_mode=True)
        coord._stop_monitor()
        proc = subprocess.Popen(['/bin/sleep', '5'])
        try:
            coord.attach(proc.pid)
            time.sleep(0.05)  # 让它进入一次采样睡眠
            started = time.monotonic()
            coord.detach(proc.pid)
            elapsed = time.monotonic() - started
        finally:
            proc.kill()

        self.assertLess(elapsed, 0.25, f'detach 阻塞了 {elapsed * 1000:.0f}ms')

    @mock.patch('os.kill')
    def test_throttler_sends_sigstop_after_override_to_low_value(self, mock_kill):
        """Throttler sends SIGSTOP when target drops from 100 to a low value."""
        from utils.throttle.throttler import WINDOW_SIZE, ProcessThrottler

        throttler = ProcessThrottler(pid=9999, target_fn=lambda: 100)

        # 一个完整窗口的 100% 占用: 恰好等于目标, 不该动手
        throttler._samples.extend([100.0] * (WINDOW_SIZE - 1))
        throttler._is_stopped_state = False
        throttler._sample_cpu = mock.Mock(return_value=100.0)

        throttler._loop_once()
        mock_kill.assert_not_called()

        # 模拟 override 把预算压到 1: 同一份样本立刻变成超预算
        throttler.target = 1
        throttler._samples.extend([100.0] * WINDOW_SIZE)

        throttler._loop_once()

        mock_kill.assert_called_with(9999, signal.SIGSTOP)
        self.assertTrue(throttler._is_stopped_state)

    @mock.patch('os.kill')
    def test_config_middleware_sets_manual_override(self, mock_kill):
        """_config middleware sets manual override from the default cpu_limit."""
        from utils.throttle.coordinator import CPULimiterCoordinator

        coord = CPULimiterCoordinator(default_limit=100, auto_mode=True)
        coord._stop_monitor()

        # Simulate what _config does: pop cpu_limit and call set_manual_override
        cpu_limit = 50  # Default from CONFIG.CPU_LIMIT
        if isinstance(cpu_limit, int) and cpu_limit > 0:
            coord.set_manual_override(cpu_limit)

        self.assertTrue(coord._manual_override_active)
        self.assertEqual(coord._manual_target, 50)

        # Now simulate file override from low to high
        filepath = '/tmp/mediakit_cpu_1'
        try:
            open(filepath, 'w').close()
            coord._scan_file_override()
            self.assertEqual(coord._manual_target, 1)
        finally:
            if os.path.exists(filepath):
                os.remove(filepath)


def _install_private_coordinator(monkeypatch, tmp_path):
    """让 folder.coordinator() 造出来的协调器只扫 tmp_path 下的 override 文件.

    默认 /tmp/mediakit_cpu_* 是进程间共享的, 别人的监视线程会抢着删掉测试文件.
    返回被创建过的协调器列表, 供断言 "到底有没有被建出来".
    """
    from src.schedulers import folder as folder_sched
    from utils.command import CommandExecutor
    from utils.throttle.coordinator import CPULimiterCoordinator

    created = []

    def factory(**kwargs):
        coord = CPULimiterCoordinator(file_override_pattern=str(tmp_path / 'mediakit_cpu_*'), **kwargs)
        created.append(coord)
        return coord

    monkeypatch.setattr(folder_sched, '_coordinator', None)
    monkeypatch.setattr(folder_sched, 'CPULimiterCoordinator', factory)
    monkeypatch.setattr(CommandExecutor, 'coordinator', None, raising=False)
    return created


def test_folder_config_creates_coordinator_without_cpu_limit(monkeypatch, tmp_path):
    """不带 -c 时也必须建出协调器, 否则 /tmp/mediakit_cpu_* 根本没人扫. 回归测试."""
    from src.schedulers.folder import _config
    from utils.command import CommandExecutor

    created = _install_private_coordinator(monkeypatch, tmp_path)
    ctx = mock.MagicMock()
    _config(ctx=ctx)
    ctx.next.assert_called_once()

    assert len(created) == 1, 'no -c must still create the coordinator'
    coord = created[0]
    try:
        # 协调器必须挂到 CommandExecutor 上, 否则 attach() 永远不会被调用
        assert CommandExecutor.coordinator is coord
        # 没用 -c 就不该动预算, 保持 auto 模式
        assert coord._manual_override_active is False
        (tmp_path / 'mediakit_cpu_12').touch()
        coord._scan_file_override()
        assert coord._manual_target == 12
        assert not (tmp_path / 'mediakit_cpu_12').exists()
    finally:
        coord._stop_monitor()


def test_folder_config_applies_cpu_limit(monkeypatch, tmp_path):
    """-c 仍然要立刻变成手动预算 (它只是不再是一切的前提)."""
    from src.schedulers.folder import _config

    created = _install_private_coordinator(monkeypatch, tmp_path)
    _config(cpu_limit='40', ctx=mock.MagicMock())

    assert len(created) == 1
    coord = created[0]
    try:
        assert coord._manual_override_active is True
        assert coord._manual_target == 40
    finally:
        coord._stop_monitor()


def test_watcher_setup_creates_coordinator_without_cpu_limit(monkeypatch, tmp_path):
    """watch 模式同样的一条回归: 不带 -c 也要有协调器在盯 override 文件."""
    from src.schedulers.watcher import WatcherScheduler

    created = _install_private_coordinator(monkeypatch, tmp_path)
    WatcherScheduler._setup_cpu_throttling(object.__new__(WatcherScheduler), None)

    assert len(created) == 1, 'watch mode must create the coordinator too'
    coord = created[0]
    # 没有 -c 时也必须真的有监视线程在扫 override 目录, 否则 touch 永远不生效
    assert coord._monitor_thread.is_alive()
    coord._stop_monitor()


def _wait_for(predicate, timeout: float = 6.0, interval: float = 0.02) -> bool:
    """条件轮询而不是固定 sleep: 监视线程 2s 一轮, 用真实线程就必须等条件成立."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_monitor_thread_picks_up_overrides_created_after_start(tmp_path):
    """真监视线程 + 真文件: 这是唯一能证明"touch 之后会被消费"的测试.

    以前的用例统统先 _stop_monitor() 再手调 _scan_file_override(), 于是把
    "监视线程根本没启动" / "pattern 指向别的目录" 这类回归全都放过去了.
    """
    from utils.throttle.coordinator import FILE_OVERRIDE_PATTERN, CPULimiterCoordinator

    assert FILE_OVERRIDE_PATTERN == '/tmp/mediakit_cpu_*'  # 生产默认值

    # 轮询间隔压到毫秒级: 仍然是真的监视线程, 但不必每个用例等 2 秒 (也避免 CI 上 flaky)
    with mock.patch('utils.throttle.coordinator.FILE_SCAN_INTERVAL', 0.02):
        coord = CPULimiterCoordinator(file_override_pattern=str(tmp_path / 'mediakit_cpu_*'))
        try:
            assert coord._monitor_thread.is_alive(), 'monitor thread must run without -c'

            file_25 = tmp_path / 'mediakit_cpu_25'
            file_25.touch()
            assert _wait_for(lambda: coord._manual_target == 25), 'override file was never consumed'
            # 删除发生在 set_manual_override 之后, 所以这里也要等条件而不是立刻断言
            assert _wait_for(lambda: not file_25.exists()), 'override file was not removed'

            # 消费一个文件之后必须继续轮询
            file_10 = tmp_path / 'mediakit_cpu_10'
            file_10.touch()
            assert _wait_for(lambda: coord._manual_target == 10)
            assert _wait_for(lambda: not file_10.exists())
        finally:
            coord._stop_monitor()


def test_override_is_reported_at_warning_level(tmp_path):
    """操作者的显式动作要能在 warning.log 里看到 (INFO 在 daemon 里常常是关掉的)."""
    from utils.throttle.coordinator import CPULimiterCoordinator

    coord = CPULimiterCoordinator(default_limit=100, file_override_pattern=str(tmp_path / 'mediakit_cpu_*'))
    coord._stop_monitor()
    try:
        (tmp_path / 'mediakit_cpu_40').touch()
        with mock.patch('utils.throttle.coordinator.logger') as coord_logger:
            coord._scan_file_override()
        coord_logger.warning.assert_called_once()
        args = coord_logger.warning.call_args[0]
        assert args[1] == 40  # 生效的总预算
        assert args[2] == 40  # 每个 worker 分到的目标
        assert args[3] == 'mediakit_cpu_40'
    finally:
        coord._stop_monitor()
