"""Per-process CPU throttler using SIGSTOP/SIGCONT duty cycle."""

from collections import deque
import logging
import os
import signal
import threading
import time
from typing import Callable, Optional

from .sampling import sample_cpu_time

logger = logging.getLogger()

__all__ = ['ProcessThrottler', 'duty_cycle_stop_time']

# 采样窗口 8 x 0.5s = 4 秒, 必须远大于一次 stop/resume 周期: 窗口与周期同量级时
# SIGCONT 瞬间的线程追赶突发会被当成稳态占用, 控制器于是追着自己制造的突发放大.
DEFAULT_SAMPLE_INTERVAL = 0.5
WINDOW_SIZE = 8
ZOMBIE_CHECK_INTERVAL = 25  # ~12.5s at 0.5s per iteration
# 停顿下限只要盖住内核调度粒度即可. 曾经是 0.5s, 占 4s 窗口的 12.5%:
# "只略微超预算" 时会被过度限流 (实测 avg 160% / target 150% 只交付 142%).
# 现在 resume 只睡到截止点, 50ms 的停顿也能精确兑现.
MIN_STOP_TIME = 0.05  # minimum seconds to keep process stopped
# 上限防的是"停顿看起来像挂死", 代价是低预算端有天花板:
# 可达下限 ≈ W*free/(W+MAX_STOP_TIME) = 4/(4+60) ≈ 6% 的自由占用率.
# 60s 而不是 30s: 6 核编码器 (600%) 想压到 50% 需要停 44s, 30s 上限下
# 只能交付 70%, 即 -c 50 完全失效 (实测).
MAX_STOP_TIME = 60.0  # maximum seconds to keep process stopped


def duty_cycle_stop_time(avg: float, target: float, window_seconds: float) -> float:
    """窗口平均占用回落到 target 需要停多久 (秒), 结果已钳到 [MIN_STOP_TIME, MAX_STOP_TIME].

    W 秒窗口里消耗 W*avg 的 CPU; 摊到 (W + stop) 秒后不超 target 即
    W*avg/(W+stop) <= target, 解出 stop >= W*(avg/target - 1).
    太短的停顿没有意义 (调度抖动就能吃掉), 太长会让进程看起来像挂死, 故两端钳住.
    """
    if target <= 0 or avg <= target:
        return 0.0
    return max(MIN_STOP_TIME, min(MAX_STOP_TIME, window_seconds * (avg / target - 1)))


class ProcessThrottler(threading.Thread):
    """Monitors a single process's CPU and sends SIGSTOP/SIGCONT to keep its
    measured CPU throughput near the target percentage.

    The target can be changed at runtime via the target property or
    by updating the value returned by target_fn.

    Runs as a daemon thread. Automatically stops when the target
    process exits (detected via ESRCH on sample).
    """

    def __init__(self, pid: int, target_fn: Callable[[], int], sample_interval: float = DEFAULT_SAMPLE_INTERVAL):
        super().__init__(daemon=True)
        self.pid = pid
        self._target_fn = target_fn
        self._override_target: Optional[int] = None
        self.sample_interval = sample_interval
        self._samples: deque = deque(maxlen=WINDOW_SIZE)
        self._stopped = threading.Event()
        self._is_stopped_state = False
        self.zombie = False
        self._cycles = 0
        self._stop_until = 0.0
        self._stop_started_at = 0.0
        # 当前这段停顿的额度, 中途改目标时要拿它做增量, 否则承诺总额会漂.
        self._current_stop_time = 0.0
        self._started_at = time.monotonic()
        # 累计"要求停多久 / 实际停多久", 退出时打印达成率 —— 这是限流有没有
        # 真正生效的唯一可观测证据 (曾经 17000s 的额度只兑现了 3500s).
        self._requested_stop_total = 0.0
        self._actual_stop_total = 0.0
        # 预算低于上限能覆盖的范围时只警告一次, 不要每次停顿都刷屏
        self._unreachable_warned = False

    @property
    def target(self) -> int:
        """Current CPU target percentage."""
        if self._override_target is not None:
            return self._override_target
        return self._target_fn()

    @target.setter
    def target(self, value: int):
        old = self._override_target
        self._override_target = value
        if value == old:
            return
        if self._samples:
            # 抬预算后如果不再触发限制, 循环就一行日志都不会写, 用户只能看到
            # "日志停了", 无法区分"未触发限制"和"进程已死". 这里给一行正面信号.
            avg = self._window_average()
            verdict = 'not binding' if avg <= value else 'binding'
            logger.info('PID %d target=%d%% window_avg=%.1f%% -> %s', self.pid, value, avg, verdict)
        # 重算的前提是当前状态, 而不是"以前有没有 override 过": 首次 override
        # 落在停顿窗口内时同样要重算, 否则要白等一整个旧额度.
        if self._is_stopped_state:
            self._recalculate_stop(value)

    @property
    def accounting(self) -> tuple[float, float]:
        """(实际停住秒数, 承诺停住秒数) —— 限流是否兑现的唯一凭据.

        只读面: 生产日志、运维审计、单测断言都读这一份, 避免两处各算一遍.
        """
        return self._actual_stop_total, self._requested_stop_total

    def stop(self):
        """Signal the throttler to stop its sampling loop."""
        self._stopped.set()

    # --- 观测与信号: 副作用集中在这几个帮助函数, 控制流只表达决策 ---

    @property
    def _window_seconds(self) -> float:
        """一个窗口的总时长. 从 sample_interval 现算: 它是可改的公开属性,
        缓存在 __init__ 里会让策略公式继续用旧采样率算出的窗口."""
        return self.sample_interval * WINDOW_SIZE

    def _window_average(self) -> float:
        """当前窗口的平均占用 (%), 空窗口记 0."""
        return sum(self._samples) / len(self._samples) if self._samples else 0.0

    def _window_ready(self) -> bool:
        """窗口是否填满 —— 未填满时平均占用没有统计意义, 不能据此决策."""
        return len(self._samples) >= WINDOW_SIZE

    def _achieved_ratio(self) -> float:
        """承诺的停顿实际兑现了百分之多少 (无停顿请求记 100)."""
        actual, requested = self.accounting
        return actual / requested * 100.0 if requested > 0 else 100.0

    def _alive(self) -> bool:
        """进程是否还在 (信号 0 只做错误检查, 不投递)."""
        try:
            os.kill(self.pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _signal(self, sig: int) -> bool:
        """给目标进程发信号并报告是否送达; 进程消失时标记 zombie."""
        try:
            os.kill(self.pid, sig)
            return True
        except ProcessLookupError:
            self.zombie = True
            return False
        except PermissionError:
            logger.warning('No permission to send signal %d to PID %d', sig, self.pid)
            return False

    def _wait(self, seconds: float) -> bool:
        """等一段时间; 被要求停止时立即返回 True.

        必须用 Event.wait 而不是 time.sleep: execute() 的 finally 会对每个子进程
        调 detach(), 而 detach 现在要 join 线程 —— 不可打断的 sleep 会让每个
        mv/cp/ffprobe/ffmpeg 都多等满一个采样间隔 (实测 0.5s).
        """
        return self._stopped.wait(seconds)

    def _sample_cpu(self) -> Optional[float]:
        """Sample current CPU usage percentage for the tracked process.

        Returns None when the sleep between the two samples was cut short by
        stop(): a truncated window would report a meaningless rate.
        If sampling fails (transient error), returns 0.0 and continues.
        Genuine process death is detected by periodic os.kill(pid, 0)
        checks in _loop_once(), not by single-sample failures.
        """
        try:
            t1 = sample_cpu_time(self.pid)
            started = time.monotonic()
            if self._wait(self.sample_interval):
                return None
            t2 = sample_cpu_time(self.pid)
        except ProcessLookupError, OSError:
            logger.debug('PID %d sample failed, continuing', self.pid)
            return 0.0

        # 分母必须用实测墙钟: ps 子进程本身要 10-200ms, 按名义 interval 换算会
        # 系统性高估占用 (macOS 上实测 +9.5%).
        wall = time.monotonic() - started
        if wall <= 0 or t2 < t1:
            return 0.0

        return ((t2 - t1) / wall) * 100.0

    # --- 控制环: 每次只做一件事 ---

    def _recalculate_stop(self, new_target: int):
        """Recalculate stop duration when target changes mid-stop.

        Uses the last sample window average to compute a new stop_time.
        If the new target is at or above the average, wakes the process
        immediately. Otherwise adjusts _stop_until proportionally based
        on elapsed stop time.
        """
        if not self._window_ready():
            return

        avg = self._window_average()
        now = time.monotonic()
        served = max(0.0, now - self._stop_started_at)

        if avg <= new_target:
            # 提前放行: 只保留已经兑现的那部分承诺. 全扣会让兑现率凭空 >100%
            # (已冻结的时间仍然入账), 全不扣会让它凭空 <100%.
            unserved = max(0.0, self._current_stop_time - served)
            self._requested_stop_total = max(0.0, self._requested_stop_total - unserved)
            self._current_stop_time = max(self._current_stop_time - unserved, served)
            self._stop_until = 0.0
            logger.info('PID %d target raised to %d%% >= avg %.1f%% — waking immediately', self.pid, new_target, avg)
            return

        # 已经冻结掉的时间退不回去: 本次周期的承诺额度不能小于已服务时长,
        # 否则反复重算会让承诺值低于实际冻结 (对拍里最高差 26%).
        new_stop_time = max(duty_cycle_stop_time(avg, new_target, self._window_seconds), served)
        # 新计划已被现停顿兑现完时 remaining=0: 立即放行, 不再补 MIN_STOP_TIME
        remaining = max(0.0, new_stop_time - served)
        # 承诺额度跟着新计划走: 只改截止点不改账, 兑现率这个审计指标会系统性偏离
        self._requested_stop_total += new_stop_time - self._current_stop_time
        self._current_stop_time = new_stop_time
        self._stop_until = now + remaining

        logger.info(
            'PID %d target changed to %d%% mid-stop: avg=%.1f%% stop_time=%.1fs elapsed=%.1fs remaining=%.1fs',
            self.pid,
            new_target,
            avg,
            new_stop_time,
            served,
            remaining,
        )

    def _resume_if_due(self):
        """停止额度用完就放行, 否则只睡到截止点."""
        now = time.monotonic()
        remaining = self._stop_until - now
        if remaining > 0:
            # 只能睡到截止点: 睡满一个采样间隔会让每段停顿系统性超时 (0.5s 轮询
            # 遇上 1.3s 的停顿就是 +37%), 交付占用于是恒低于设定值.
            self._wait(min(self.sample_interval, max(remaining, 0.02)))
            return

        self._settle_stop()
        logger.info('PID %d stop time elapsed, sending SIGCONT', self.pid)
        if self._signal(signal.SIGCONT):
            self._is_stopped_state = False
            # 清空窗口: 否则恢复瞬间的追赶突发会成为下一次决策的唯一依据
            self._samples.clear()
        else:
            # 送不出去也别空转: 截止点已过, 不退避这个线程会烧掉一个核并刷屏
            self._wait(self.sample_interval)

    def _begin_stop(self, avg: float, target: int):
        """超预算: 按 duty-cycle 公式冻结进程."""
        stop_time = duty_cycle_stop_time(avg, target, self._window_seconds)
        if target > 0:
            ideal = self._window_seconds * (avg / target - 1)
            achievable = self._window_seconds * avg / (self._window_seconds + MAX_STOP_TIME)
            # 只有天花板真的明显高于目标时才告警: 刚好贴着目标时是狼来了
            # (例: target=1% avg=20% 天花板 1.25%, 实际上是可用的)
            near_miss = achievable <= target * 1.05 + 0.5
            if ideal > MAX_STOP_TIME and not near_miss and not self._unreachable_warned:
                # 静默给出达不到设定的交付值是真正的 bug: 说清楚能到多少.
                self._unreachable_warned = True
                logger.warning(
                    'PID %d target=%d%% unreachable: avg=%.0f%% needs a %.0fs stop, capped at %.0fs '
                    '(delivering ~%.1f%%). Raise MAX_STOP_TIME in utils/throttle/throttler.py to honour it.',
                    self.pid,
                    target,
                    avg,
                    ideal,
                    MAX_STOP_TIME,
                    achievable,
                )
        # 截止点必须在做决定的这一刻现取: _sample_cpu() 刚睡掉一个完整窗口, 用
        # 循环开头的时间戳会把截止点推到过去, 于是 SIGSTOP 后立刻 SIGCONT,
        # 限流退化成抖动 (实测只兑现了 17% 的停止额度).
        decided_at = time.monotonic()
        logger.info('PID %d avg=%.1f%% > target=%d%%, stopping for %.1fs', self.pid, avg, target, stop_time)
        if self._signal(signal.SIGSTOP):
            self._is_stopped_state = True
            self._stop_started_at = decided_at
            self._stop_until = decided_at + stop_time
            self._current_stop_time = stop_time
            self._requested_stop_total += stop_time

    def _settle_stop(self) -> bool:
        """把"上次结算到现在"的冻结时长记进实际额度; 返回是否结算了一次.

        幂等: 结算后推进起点, 所以重复调用不会重复计入 —— SIGCONT 送不出去时
        循环会反复回到这里, 退出与断言"承诺 vs 兑现"前也要结算一次.
        """
        if not self._is_stopped_state:
            return False
        now = time.monotonic()
        self._actual_stop_total += max(0.0, now - self._stop_started_at)
        self._stop_started_at = now
        return True

    def _finalize_stop_accounting(self) -> bool:
        """把还在进行中的停顿结算完并退出冻结状态; 返回是否从冻结态收尾."""
        if not self._settle_stop():
            return False
        self._is_stopped_state = False
        return True

    def _loop_once(self):
        """Single iteration of the throttler control loop."""
        self._cycles += 1
        if self._cycles % ZOMBIE_CHECK_INTERVAL == 0 and not self._alive():
            self.zombie = True
            logger.info('PID %d no longer exists, marking zombie', self.pid)
            return

        current_target = self.target
        if self._is_stopped_state:
            # 先处理放行, 再考虑预算: 任何后续早退都不能把进程留在 SIGSTOP 里
            self._resume_if_due()
            return

        if current_target <= 0:
            return

        cpu = self._sample_cpu()
        if cpu is None:
            # 采样窗口被 stop() 截断: 不把被截断的速率塞进窗口
            return
        self._samples.append(cpu)
        if not self._window_ready():
            return
        avg = self._window_average()
        if avg > current_target:
            self._begin_stop(avg, current_target)

    def run(self):
        """Main control loop: sample CPU and adjust duty cycle."""
        logger.info('ProcessThrottler started for PID %d', self.pid)
        try:
            while not self._stopped.is_set() and not self.zombie:
                self._loop_once()
        except Exception:
            logger.exception('ProcessThrottler[PID=%d] crashed', self.pid)
        finally:
            if self._finalize_stop_accounting():
                self._signal(signal.SIGCONT)
            self._log_exit_summary()

    def _log_exit_summary(self):
        """退出时自证"承诺 vs 兑现": 事后审计完全靠这一行."""
        actual, requested = self.accounting
        logger.info(
            'ProcessThrottler stopped for PID %d: cycles=%d stopped=%.1fs/%.1fs (%.0f%%) avg=%.1f%%',
            self.pid,
            self._cycles,
            actual,
            requested,
            self._achieved_ratio(),
            self._window_average(),
        )
