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


class TestProgressWriteResilience(TestCase):
    """写库失败不能杀死进度读取线程, 而且必须可见.

    实测事故: 2026-12-01 00:40 磁盘写满 -> sqlite "unable to open database file"
    从 update_state 抛出 -> 穿透 monitor.run -> 读取线程当场死掉 -> 所有在跑的编码
    进度冻结 9.5 小时, 而日志里只有一次 traceback (之后文件日志也因 ENOSPC 停摆).
    """

    def test_write_failure_does_not_propagate(self):
        from sqlalchemy.exc import OperationalError

        from src.progress import MediaStateProgress

        model = mock.MagicMock()
        model.update_state.side_effect = OperationalError('stmt', {}, Exception('unable to open database file'))
        progress = MediaStateProgress(total=100, model=model)

        progress.current = 50  # 不应抛

        self.assertEqual(model.update_state.call_count, 1)

    def test_repeated_failures_warn_once_and_recover(self):
        from sqlalchemy.exc import OperationalError

        from src import progress as progress_module
        from src.progress import MediaStateProgress

        progress_module._failure_count = 0
        progress_module._last_failure_warn_at = -1e9
        err = OperationalError('stmt', {}, Exception('unable to open database file'))
        model = mock.MagicMock()
        model.update_state.side_effect = [err, err, err, None]
        p = MediaStateProgress(total=100, model=model)
        clock = [0.0]

        with (
            mock.patch('src.progress.time.monotonic', side_effect=lambda: clock[0]),
            mock.patch.object(MediaStateProgress, 'EMIT_INTERVAL', 0.0),
        ):
            with self.assertLogs(level='WARNING') as logs:
                p.current = 10  # 失败 #1 -> 告警 (距上次 -inf)
                clock[0] = 30.0
                p.current = 20  # 失败 #2 -> 30s 内, 不告警
                clock[0] = 40.0
                p.current = 30  # 失败 #3 -> 不告警
                clock[0] = 100.0
                p.current = 40  # 成功

        warnings = [line for line in logs.output if 'Storage not writable' in line]
        self.assertEqual(len(warnings), 1, f'应当只告警一次, 实际 {warnings}')
        # "and recover": 第 4 次真的写进去了, 否则测试名字在说谎
        self.assertEqual(model.update_state.call_count, 4)
        self.assertIn('encoding continues', warnings[0])
        # SQLAlchemy 的错误串本身是三行 (摘要 + [SQL: ...] + 文档链接); 告警必须压成一行,
        # 否则一条运维告警淹没日志也难 grep.
        self.assertNotIn('\n', warnings[0].strip(), f'告警不应跨行: {warnings[0]!r}')

    def test_missing_row_is_swallowed_like_a_storage_failure(self):
        """被删掉的行 (LookupError) 也不能把读取线程带死."""
        from src.progress import MediaStateProgress

        model = mock.MagicMock()
        from src.models.media import MediaRowMissing

        model.update_state.side_effect = MediaRowMissing('media row x no longer exists')
        progress = MediaStateProgress(total=100, model=model)

        # 固定发射间隔: 否则是否真的调到 update_state 取决于机器 uptime (实测门槛 15s)
        with mock.patch.object(MediaStateProgress, 'EMIT_INTERVAL', 0.0):
            progress.current = 50  # 不应抛

        self.assertEqual(model.update_state.call_count, 1)
