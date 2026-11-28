"""Central coordinator for dynamic CPU throttling."""

import glob
import logging
import os
import platform
import signal
import threading
import time
from typing import Optional

from .sampling import system_cpu_load
from .throttler import ProcessThrottler

logger = logging.getLogger()

__all__ = ['CPULimiterCoordinator']

MIN_PER_WORKER = 1
PROFILES = [None, 100, 50, 25]
FILE_SCAN_INTERVAL = 2.0
FILE_OVERRIDE_PATTERN = '/tmp/mediakit_cpu_*'
# sampling.py 只实现了 Linux/Darwin; 其他平台不报错, 只是不启用节流
SUPPORTED_PLATFORMS = ('Linux', 'Darwin')


class CPULimiterCoordinator:
    """Central coordinator for CPU throttling.

    Manages per-process throttlers, distributes CPU budget across
    workers, and handles manual overrides via SIGUSR1 and files.
    """

    def __init__(
        self, default_limit: int = 100, auto_mode: bool = True, file_override_pattern: str = FILE_OVERRIDE_PATTERN
    ):
        self.default_limit = default_limit
        self.auto_mode = auto_mode
        # 可注入: 测试用私有目录, 否则 /tmp 上其他 coordinator 实例的监视线程
        # 会每 2s 扫描并删掉测试刚创建的 override 文件
        self._file_override_pattern = file_override_pattern
        self._lock = threading.RLock()
        self._throttlers: dict[int, dict] = {}
        self._manual_override_active = False
        self._manual_target: Optional[int] = None
        self._profile_index = 0
        self._monitor_stop = threading.Event()
        try:
            signal.signal(signal.SIGUSR1, self._handle_sigusr1)
        except (ValueError, AttributeError) as err:
            logger.warning('Cannot register SIGUSR1 handler: %s', err)
        # Windows 上 sample_cpu_time/system_cpu_load 会抛 NotImplementedError,
        # 监控线程每 2s 打一次栈就变成噪音, 所以直接不启用
        self.supported = platform.system() in SUPPORTED_PLATFORMS
        if not self.supported:
            logger.warning('CPU throttling is not implemented on %s: running unthrottled', platform.system())
        self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        if self.supported:
            self._monitor_thread.start()

    def _stop_monitor(self):
        """Stop the background monitor thread and wait for it to finish.

        join 是必须的: 只 set event 的话线程可能正处在本轮扫描中, 于是它会继续
        删僵尸 PID / 抢着消费 override 文件, 和测试(或 shutdown)形成竞态 —— CI 上
        就出现过 "KeyError: 9997" 和"同一条 override 被消费两次".
        """
        self._monitor_stop.set()
        thread = self._monitor_thread
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)

    def _handle_sigusr1(self, signum, frame):
        """SIGUSR1 handler: cycle to next CPU profile."""
        logger.info('Received SIGUSR1, cycling CPU profile')
        self._next_profile()

    def _next_profile(self):
        """Cycle to the next CPU profile from the PROFILES list.

        PROFILES = [None, 100, 50, 25] where None = no limit (auto mode).
        This is used by both SIGUSR1 handler and programmatic calls.
        """
        with self._lock:
            self._profile_index = (self._profile_index + 1) % len(PROFILES)
            profile_value = PROFILES[self._profile_index]

            if profile_value is None:
                self._manual_override_active = False
                self._manual_target = None
                logger.info('CPU profile: unlimited (auto mode)')
            else:
                self._manual_override_active = True
                self._manual_target = profile_value
                logger.info('CPU profile: %d%%', profile_value)

            self._apply_target_to_all()

    def _apply_target_to_all(self):
        """Push current target to all active throttlers."""
        with self._lock:
            if not self._throttlers:
                return
            per_worker = self._calculate_per_process_target()
            for pid, info in self._throttlers.items():
                info['throttler'].target = per_worker

    def attach(self, pid: int):
        """Register a new process for throttling."""
        if not self.supported:
            return
        with self._lock:
            if pid in self._throttlers:
                logger.debug('PID %d already attached', pid)
                return

            def target_fn():
                return self._calculate_per_process_target()

            throttler = ProcessThrottler(pid=pid, target_fn=target_fn)
            self._throttlers[pid] = {'throttler': throttler, 'started_at': time.time()}
            # 线程在锁外 start: 它的第一次采样就会调 target_fn (要拿同一把锁)
            throttler.start()
            logger.info('Attached throttler for PID %d', pid)
        # 新 worker 进来必须重分预算, 否则已有 worker 继续按旧的除数拿超额:
        # 预算 400 时 1 个 worker 拿 400, 第二个进来后旧的仍是 400 (合计 600).
        self._apply_target_to_all()

    @staticmethod
    def _stop_and_join(pid: int, info: dict):
        """停线程并等它真的退出.

        只 stop() 不 join 的话, 线程可能正停在 _sample_cpu 的 sleep 里: 醒来后
        还会给一个已经被回收的 PID 发 SIGSTOP/SIGCONT, 并在测试收尾后才写日志.
        """
        throttler = info['throttler']
        throttler.stop()
        if throttler.is_alive() and throttler is not threading.current_thread():
            throttler.join(timeout=5.0)

    def detach(self, pid: int):
        """Unregister a process and stop its throttler."""
        with self._lock:
            info = self._throttlers.pop(pid, None)
        if info:
            self._stop_and_join(pid, info)
            logger.info('Detached throttler for PID %d', pid)
            # 预算要按活跃 worker 数重分: 手动 override 模式下没有定时推送,
            # 不重分的话最后一个 worker 会永远困在 预算/N.
            self._apply_target_to_all()

    def set_manual_override(self, target: int):
        """Set a manual CPU budget (total, distributed across workers)."""
        with self._lock:
            self._manual_override_active = True
            self._manual_target = target
            # Set profile index to the target's position in PROFILES,
            # so the first SIGUSR1 gives the next lower profile (not a no-op).
            try:
                self._profile_index = PROFILES.index(target)
            except ValueError:
                self._profile_index = 0
            logger.info('Manual override set: total budget = %d%%', target)
            self._apply_target_to_all()

    def clear_manual_override(self):
        """Clear manual override and return to auto mode."""
        with self._lock:
            self._manual_override_active = False
            self._manual_target = None
            self._profile_index = 0
            logger.info('Manual override cleared, returning to auto mode')
            self._apply_target_to_all()

    def _calculate_per_process_target(self) -> int:
        """Calculate target CPU percentage for each worker."""
        with self._lock:
            active_count = max(len(self._throttlers), 1)

            if self._manual_override_active and self._manual_target is not None:
                total_budget = float(self._manual_target)
            elif self.auto_mode:
                total_budget = float(self.default_limit)
            else:
                total_budget = 100.0 * (self.default_limit / 100.0)

            per_worker = int(total_budget / active_count)
            logger.debug(
                'Target calc: mode=%s budget=%.1f workers=%d per=%d',
                'manual' if self._manual_override_active else 'auto',
                total_budget,
                active_count,
                per_worker,
            )
            if self._manual_override_active:
                return max(per_worker, 1)
            return max(per_worker, MIN_PER_WORKER)

    def _get_system_load_ratio(self) -> float:
        """Get current system load as a percentage (0-100+)."""
        try:
            return system_cpu_load()
        except (NotImplementedError, OSError) as err:
            logger.debug('system_cpu_load failed: %s', err)
            return 0.0

    def _scan_file_override(self):
        """Check for file-based override commands."""
        files = glob.glob(self._file_override_pattern)
        if not files:
            return

        for filepath in sorted(files):
            try:
                basename = os.path.basename(filepath)
                parts = basename.rsplit('_', 1)
                if len(parts) == 2 and parts[1].isdigit():
                    target = int(parts[1])
                    self.set_manual_override(target)
                    os.remove(filepath)
                    # WARNING 而不是 INFO: 这是操作者的显式动作, 必须能在 `cli logs` 里看到.
                    # daemon 常常以 WARNING 级运行, INFO 级的"已生效"等于没写.
                    logger.warning(
                        'CPU budget override: %d%% total (~%d%%/worker) from %s',
                        target,
                        self._calculate_per_process_target(),
                        basename,
                    )
                    return
            except (OSError, ValueError) as err:
                logger.warning('Failed to process override file %s: %s', filepath, err)

    def _cleanup_zombies(self):
        """Remove zombie throttlers."""
        with self._lock:
            zombies = [pid for pid, info in self._throttlers.items() if info['throttler'].zombie]
            dropped = [(pid, self._throttlers.pop(pid)) for pid in zombies]
        # join 放在锁外: 线程可能还要跑完一次采样, 不该阻塞 monitor 的其它工作
        for pid, info in dropped:
            self._stop_and_join(pid, info)
            logger.info('Cleaned up zombie throttler for PID %d', pid)
        if dropped:
            # 同 detach: 少了一个 worker, 剩下的应该接管它的预算
            self._apply_target_to_all()

    def _monitor_loop(self):
        """Background monitor loop: load, file overrides, cleanup."""
        logger.info('CPULimiterCoordinator monitor started')
        while not self._monitor_stop.is_set():
            try:
                self._scan_file_override()
                self._cleanup_zombies()
                if self.auto_mode and not self._manual_override_active:
                    self._apply_target_to_all()
                # wait() 而不是 sleep(): 停止时立刻醒来, join 不必等一个完整周期
                if self._monitor_stop.wait(FILE_SCAN_INTERVAL):
                    break
            except Exception:
                logger.exception('CPULimiterCoordinator monitor error')
        logger.info('CPULimiterCoordinator monitor stopped')

    def shutdown(self):
        """Stop the coordinator and all throttlers."""
        logger.info('Shutting down CPULimiterCoordinator')
        self._monitor_stop.set()
        with self._lock:
            for pid, info in list(self._throttlers.items()):
                info['throttler'].stop()
            self._throttlers.clear()
