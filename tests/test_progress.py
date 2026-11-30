import logging
from unittest import TestCase, mock

from src.progress import MediaStateProgress

logger = logging.getLogger()


class TestMediaStateProgress(TestCase):
    def _written_values(self, total: int, current: int):
        """设 current 时 BaseProgress 的 hook 会自动触发 run(), 不要再手动调一次."""
        model = mock.MagicMock()
        progress = MediaStateProgress(total=total, model=model)
        progress.current = current
        return [call.args[1] for call in model.update_state.call_args_list]

    def test_percent_above_one_is_clamped(self):
        """compress 强制 -r 24, 低帧率源的输出帧数会超过源帧数这个分母.

        percent 于是可能 > 1 (10 帧源打出 24 帧 = 2.4), 而 State.compress 的约束是
        ge=-2/le=2, 直接写进去会让 pydantic 抛 ValidationError 把整次压缩弄挂.
        """
        written = self._written_values(total=10, current=24)

        self.assertTrue(written)
        self.assertEqual(max(written), 1.0)

    def test_normal_progress_is_passed_through(self):
        written = self._written_values(total=10, current=5)

        self.assertEqual(written[-1], 0.5)

    def test_writes_are_throttled_by_time_not_only_by_step(self):
        """长片上 0.1% 可能是好几分钟: 落库必须还有时间下限, 否则看起来像卡死."""
        model = mock.MagicMock()
        progress = MediaStateProgress(total=1_000_000, model=model)  # 0.1% = 1000 帧

        clock = [1000.0]
        with mock.patch('src.progress.time.monotonic', side_effect=lambda: clock[0]):
            for tick in range(60):  # 60 次 percent 变化, 每次 1 秒, 帧率低到不跨步
                progress.current = 10 * tick  # 最多 590 帧 < 1000 帧 (一个步进都没有)
                clock[0] += 1.0

        writes = model.update_state.call_count
        # 60 秒里按 15 秒下限应写约 4-5 次; 纯步进则一次都不会写
        self.assertGreaterEqual(writes, 3, f'只有 {writes} 次写入, 时间下限没生效')
        self.assertLessEqual(writes, 6)

    def test_first_change_always_writes(self):
        model = mock.MagicMock()
        progress = MediaStateProgress(total=1_000_000, model=model)

        progress.current = 1

        self.assertEqual(model.update_state.call_count, 1)
