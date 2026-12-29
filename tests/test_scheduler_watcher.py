import os
from pathlib import Path
import signal
import time
from unittest import TestCase, mock

from src.config_file import Settings
from src.file.pid import daemon_pid_path
from src.schedulers.watcher import _Watch
from utils import exceptions


class TestWatcherScheduler(TestCase):
    def setUp(self):
        self.patchers = [
            mock.patch('src.schedulers.watch_backend.Observer'),
            mock.patch('src.schedulers.watcher.DebounceBuffer'),
            mock.patch('src.schedulers.watcher.FileStabilityTracker'),
            mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True),
        ]
        for p in self.patchers:
            p.start()
        from src.schedulers.watcher import WatcherScheduler

        self.scheduler = WatcherScheduler()

    def tearDown(self):
        for p in self.patchers:
            p.stop()

    def test_init_has_config_state_attributes(self):
        s = self.scheduler
        self.assertTrue(hasattr(s, '_handler'))
        self.assertTrue(hasattr(s, '_config_filepath'))
        self.assertTrue(hasattr(s, '_config_mtime'))
        self.assertTrue(hasattr(s, '_config_poll_interval'))
        self.assertTrue(hasattr(s, '_last_config_check'))
        self.assertTrue(hasattr(s, '_watched_paths'))
        self.assertTrue(hasattr(s, '_watches'))
        self.assertTrue(hasattr(s, 'fallback_observer'))
        self.assertTrue(hasattr(s, '_recursive'))
        self.assertTrue(hasattr(s, '_media_type'))
        self.assertTrue(hasattr(s, '_max_workers'))
        # self._action commented out in source; test removed

    def test_core_attribute_exists(self):
        self.assertTrue(hasattr(self.scheduler, 'core'))
        self.assertTrue(callable(self.scheduler.core))

    def test_setup_observer_passes_correct_constructor_args(self):
        scheduler = self.scheduler
        scheduler._setup_observer('/tmp/media', False, 'video', 2)
        import src.schedulers.watcher as watcher_module

        watcher_module.DebounceBuffer.assert_called_once_with(
            calm_period=5.0, max_flush_interval=60.0, callback=mock.ANY
        )
        watcher_module.FileStabilityTracker.assert_called_once_with(sample_interval=1.0, stable_samples=3, timeout=30.0)

    def test_setup_observer_stores_handler(self):
        scheduler = self.scheduler
        scheduler._setup_observer('/tmp/media', False, 'video', 2)
        self.assertIsNotNone(scheduler._handler)

    def test_observer_created_with_path_and_recursive(self):
        scheduler = self.scheduler
        scheduler._setup_observer('/tmp/media', False, 'video', 2)
        self.scheduler.observer.schedule.assert_called_once()
        args, kwargs = self.scheduler.observer.schedule.call_args
        handler = args[0]
        watched_path = args[1]
        recursive = kwargs.get('recursive')
        self.assertEqual(watched_path, '/tmp/media')
        self.assertFalse(recursive)
        self.assertTrue(hasattr(handler, 'on_created'))

    def test_core_stores_config_state_after_setup(self):
        scheduler = self.scheduler
        scheduler._feed_existing = mock.Mock()
        scheduler._run_event_loop = mock.Mock()
        with (
            mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=1000.0),
            mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True),
            mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/tmp/media']),
            # 本用例验的是 legacy folder-file 的状态簿记, 把 TOML 配置读取隔离掉:
            # os.path.isfile 是全局 patch, 否则 config 发现会以为 ~/.config 下真有文件
            mock.patch('src.schedulers.watcher.load_settings', return_value=Settings()),
        ):
            scheduler.core(
                folder_file='/tmp/config', type='video', max_workers=2, cpu_limit=None, no_scan_existing=True
            )
        self.assertEqual(scheduler._config_mtime, 1000.0)
        self.assertEqual(scheduler._watched_paths, {'/tmp/media'})
        self.assertEqual(scheduler._media_type, 'video')
        self.assertEqual(scheduler._max_workers, 2)

    def test_core_calls_setup_observer(self):
        scheduler = self.scheduler
        scheduler._setup_observer = mock.Mock()
        scheduler._feed_existing = mock.Mock()
        scheduler._run_event_loop = mock.Mock()
        scheduler.core(folder='/tmp/media', type='video', max_workers=2, cpu_limit=None)
        call_args = scheduler._setup_observer.call_args
        self.assertEqual(call_args[0][0], '/tmp/media')
        self.assertEqual(call_args[0][1], False)
        self.assertEqual(len(call_args[0]), 4)
        scheduler._run_event_loop.assert_called_once()

    def test_core_calls_feed_existing_by_default(self):
        scheduler = self.scheduler
        scheduler._setup_observer = mock.Mock()
        scheduler._feed_existing = mock.Mock()
        scheduler._run_event_loop = mock.Mock()
        scheduler.core(folder='/tmp/media', no_scan_existing=False, type='video', max_workers=2, cpu_limit=None)
        scheduler._feed_existing.assert_called_once()

    def test_core_skips_feed_existing_with_flag(self):
        scheduler = self.scheduler
        scheduler._setup_observer = mock.Mock()
        scheduler._feed_existing = mock.Mock()
        scheduler._run_event_loop = mock.Mock()
        scheduler.core(folder='/tmp/media', no_scan_existing=True, type='video', max_workers=2, cpu_limit=None)
        scheduler._feed_existing.assert_not_called()

    def test_observer_is_alive_check_called_in_loop(self):
        scheduler = self.scheduler
        scheduler._setup_observer = mock.Mock()
        scheduler._feed_existing = mock.Mock()
        mock_obs = mock.Mock()
        mock_obs.is_alive.return_value = True
        scheduler.observer = mock_obs
        scheduler._stop_event = mock.Mock()
        scheduler._stop_event.is_set.side_effect = [False, True]
        scheduler._run_event_loop()
        self.assertTrue(mock_obs.is_alive.called)

    def test_observer_death_does_not_restart_the_thread(self):
        scheduler = self.scheduler
        scheduler._setup_observer = mock.Mock()
        scheduler._feed_existing = mock.Mock()
        mock_obs = mock.Mock()
        mock_obs.is_alive.side_effect = [False, True]
        mock_obs.start = mock.Mock()
        scheduler.observer = mock_obs
        scheduler._stop_event = mock.Mock()
        scheduler._stop_event.is_set.side_effect = [False, False, True]
        with mock.patch('logging.Logger.error'):
            scheduler._run_event_loop()
        # 线程只能 start 一次: 再 start() 会抛 RuntimeError 带走主循环, 只能降级
        mock_obs.start.assert_not_called()

    def test_signal_handler_sets_stop_event(self):
        scheduler = self.scheduler
        scheduler._stop_event = mock.Mock()
        scheduler.observer = mock.Mock()
        scheduler.task_manager = mock.Mock()
        scheduler._signal_handler(signal.SIGINT, None)
        scheduler._stop_event.set.assert_called_once()

    def test_core_refuses_a_second_instance(self):
        """已有 daemon 存活时必须拒绝启动 (删掉 watcher_.sh 的 pgrep 后由应用自己守)."""
        scheduler = self.scheduler
        pid_path = daemon_pid_path()
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text('424242')
        if True:
            with mock.patch('src.schedulers.watcher.os.kill') as kill:  # 存活
                with self.assertRaises(SystemExit) as caught:
                    scheduler.core(folder_file='/tmp/x', type='video', max_workers=1, no_scan_existing=True)
            kill.assert_called_once_with(424242, 0)
        self.assertIn('424242', str(caught.exception))

    def test_core_ignores_a_stale_pid_file(self):
        """陈旧 pid 文件 (进程已不在) 不能挡住启动, 且会被覆盖成当前进程."""
        scheduler = self.scheduler
        scheduler._feed_existing = mock.Mock()
        observed = {}
        pid_path = daemon_pid_path()
        # core() 正常退出时会清理 pid 文件, 所以在"运行中"这一刻取值
        scheduler._run_event_loop = mock.Mock(side_effect=lambda: observed.update(pid=pid_path.read_text().strip()))
        if True:
            pid_path.parent.mkdir(parents=True, exist_ok=True)
            pid_path.write_text('424242')

            # 不 patch os.path.isfile: Python 3.14 里 Path.is_file() 会走它,
            # 一旦全局返回 True, 配置发现就会以为 ~/.config 下真有配置文件.
            with mock.patch('src.schedulers.watcher.os.kill', side_effect=ProcessLookupError):
                scheduler.core(folder='/tmp/media', type='video', max_workers=1, no_scan_existing=True)
            self.assertEqual(observed['pid'], str(os.getpid()))

    def test_check_config_file_changes_tracks_folders_file(self):
        """TOML 只引用 folders_file 时, 改清单本身也必须触发 reconcile.

        回归: 早期实现只轮询 config.toml 的 mtime, 于是编辑清单 (最常见的日常操作)
        要重启 daemon 才生效.
        """
        scheduler = self.scheduler
        scheduler._feed_existing = mock.Mock()
        cfg = Path('/tmp/reload-cfg/config.toml')
        listing = Path('/tmp/reload-cfg/folders.txt')
        with (
            mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True),
            mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True),
            mock.patch('src.schedulers.watcher.load_settings') as load,
        ):
            from src.config_file import Settings

            # 这里只关心"清单 mtime 变化是否触发 reconcile", 所以直接给条目,
            # 不经过 folders_file 的读盘展开
            load.return_value = Settings(
                watch={'folders': [{'path': '/tmp/reload-cfg/a'}, {'path': '/tmp/reload-cfg/b'}]}
            )
            scheduler._config_is_toml = True
            scheduler._config_filepath = str(cfg)
            scheduler._folders_file = str(listing)
            scheduler._config_mtime = 100.0
            scheduler._folders_mtime = 100.0
            scheduler._watches = {'/tmp/reload-cfg/a': _Watch(mock.Mock(), False)}
            scheduler.observer = mock.Mock()

            def fake_mtime(path):
                # TOML 没变, 清单变了
                return 100.0 if str(path) == str(cfg) else 200.0

            with mock.patch('src.schedulers.watcher.os.path.getmtime', side_effect=fake_mtime):
                scheduler._check_config_file_changes()

        # resolver 与 watch 集合都用 realpath (macOS /tmp -> /private/tmp)
        self.assertIn(os.path.realpath('/tmp/reload-cfg/b'), scheduler._watched_paths)
        self.assertEqual(scheduler._folders_mtime, 200.0)

    def test_core_fails_fast_when_nothing_is_configured(self):
        """没有可看的目录 = 配置错, 不能去跑一个什么都不盯的守护进程."""
        scheduler = self.scheduler
        scheduler._run_event_loop = mock.Mock()
        with (
            mock.patch('src.schedulers.watcher.os.path.isdir', return_value=False),
            mock.patch('src.schedulers.watcher.find_config_file', return_value=None),
        ):
            with self.assertRaises(SystemExit) as caught:
                scheduler.core(folder='/tmp/nothing-here', type='video', max_workers=1, no_scan_existing=True)
        message = str(caught.exception)
        self.assertIn('nothing to watch', message)
        self.assertIn('--init-config', message)
        scheduler._run_event_loop.assert_not_called()

    def test_core_names_the_config_when_it_declares_no_folders(self):
        scheduler = self.scheduler
        scheduler._run_event_loop = mock.Mock()
        with (
            mock.patch('src.schedulers.watcher.os.path.isdir', return_value=False),
            mock.patch('src.schedulers.watcher.find_config_file', return_value=Path('/tmp/cfg/config.toml')),
        ):
            with self.assertRaises(SystemExit) as caught:
                scheduler.core(folder='/tmp/nothing', type='video', max_workers=1, no_scan_existing=True)
        self.assertIn('declares no [[watch.folders]]', str(caught.exception))

    def test_event_handler_filters_directories(self):
        from src.schedulers.watcher import _WatchEventHandler

        handler = _WatchEventHandler(mock.Mock(), mock.Mock())
        handler.debounce_buffer = mock.Mock()
        handler.stability_tracker = mock.Mock()
        handler.stability_tracker.wait_until_stable.return_value = True
        dir_event = self._make_event('/tmp/media/subdir', 'created', is_directory=True)
        handler.dispatch(dir_event)
        handler.debounce_buffer.add.assert_not_called()

    def _make_event(self, path, event_type='created', is_directory=False):
        from watchdog.events import FileSystemEvent

        event = FileSystemEvent(path)
        event.is_directory = is_directory
        event.event_type = event_type
        return event

    def test_on_created_processes_file(self):
        from src.schedulers.watcher import _WatchEventHandler

        handler = _WatchEventHandler(mock.Mock(), mock.Mock())
        handler.debounce_buffer = mock.Mock()
        handler.stability_tracker = mock.Mock()
        handler.stability_tracker.wait_until_stable.return_value = True
        event = self._make_event('/tmp/media/file.mp4', 'created')
        handler.dispatch(event)
        handler.stability_tracker.wait_until_stable.assert_called_once_with('/tmp/media/file.mp4')
        handler.debounce_buffer.add.assert_called_once_with('/tmp/media/file.mp4')

    def test_on_modified_processes_file(self):
        from src.schedulers.watcher import _WatchEventHandler

        handler = _WatchEventHandler(mock.Mock(), mock.Mock())
        handler.debounce_buffer = mock.Mock()
        handler.stability_tracker = mock.Mock()
        handler.stability_tracker.wait_until_stable.return_value = True
        event = self._make_event('/tmp/media/file.mp4', 'modified')
        handler.dispatch(event)
        handler.stability_tracker.wait_until_stable.assert_called_once_with('/tmp/media/file.mp4')
        handler.debounce_buffer.add.assert_called_once_with('/tmp/media/file.mp4')

    def test_on_moved_uses_dest_path(self):
        from watchdog.events import FileMovedEvent

        from src.schedulers.watcher import _WatchEventHandler

        handler = _WatchEventHandler(mock.Mock(), mock.Mock())
        handler.debounce_buffer = mock.Mock()
        handler.stability_tracker = mock.Mock()
        handler.stability_tracker.wait_until_stable.return_value = True
        event = FileMovedEvent('/tmp/temp.mp4', '/tmp/media/file.mp4')
        handler.dispatch(event)
        handler.stability_tracker.wait_until_stable.assert_called_once_with('/tmp/media/file.mp4')
        handler.debounce_buffer.add.assert_called_once_with('/tmp/media/file.mp4')

    def test_skips_output_subdirectory(self):
        from watchdog.events import FileSystemEvent

        from src.schedulers.watcher import _WatchEventHandler

        handler = _WatchEventHandler(mock.Mock(), mock.Mock())
        handler.debounce_buffer = mock.Mock()
        handler.stability_tracker = mock.Mock()
        file_event = FileSystemEvent('/tmp/media/_[compress.libx265.slow]/file.mp4')
        file_event.is_directory = False
        file_event.event_type = 'created'
        handler.dispatch(file_event)
        handler.debounce_buffer.add.assert_not_called()

    def test_skips_removed_directory(self):
        from watchdog.events import FileSystemEvent

        from src.schedulers.watcher import _WatchEventHandler

        handler = _WatchEventHandler(mock.Mock(), mock.Mock())
        handler.debounce_buffer = mock.Mock()
        handler.stability_tracker = mock.Mock()
        file_event = FileSystemEvent('/tmp/media/.removed/file.mp4')
        file_event.is_directory = False
        file_event.event_type = 'created'
        handler.dispatch(file_event)
        handler.debounce_buffer.add.assert_not_called()

    def _handler_with_categories(self, categories):
        from src.schedulers.watcher import _WatchEventHandler

        tracker = mock.Mock()
        tracker.wait_until_stable.return_value = True
        buffer = mock.Mock()
        # categories 现在按路径查询 (不同目录可有不同 --type)
        return _WatchEventHandler(buffer, tracker, lambda _path: categories), tracker, buffer

    @mock.patch('src.schedulers.watcher.logger')
    def test_drops_ds_store_before_stability_and_logging(self, watcher_logger):
        """扩展名认不出类别就不该进管道.

        回归: 以前 .DS_Store 会先被 FileStabilityTracker 同步轮询阻塞 Observer
        线程 3 秒, 再去抖, 最后才在 flush 阶段报 WARNING, 同时刷一条 INFO.
        """
        handler, tracker, buffer = self._handler_with_categories(['video'])
        handler.dispatch(self._make_event('/tmp/media/Max Betancur/.DS_Store', 'created'))

        tracker.wait_until_stable.assert_not_called()
        buffer.add.assert_not_called()
        watcher_logger.info.assert_not_called()

    def test_drops_media_of_another_type(self):
        handler, tracker, buffer = self._handler_with_categories(['video'])
        handler.dispatch(self._make_event('/tmp/media/song.mp3', 'created'))
        handler.dispatch(self._make_event('/tmp/media/cover.jpg', 'created'))

        tracker.wait_until_stable.assert_not_called()
        buffer.add.assert_not_called()

    def test_explicit_empty_categories_accepts_nothing(self):
        """显式的空列表是"什么都不收", 不能被 `or` 吞成"放过所有类别"."""
        handler, tracker, buffer = self._handler_with_categories([])
        handler.dispatch(self._make_event('/tmp/media/clip.mp4', 'created'))

        tracker.wait_until_stable.assert_not_called()
        buffer.add.assert_not_called()

    def test_all_type_keeps_every_media_category(self):
        from src.schedulers.watcher import _include_categories

        handler, tracker, buffer = self._handler_with_categories(_include_categories('all'))
        for path in ('/tmp/media/clip.mp4', '/tmp/media/song.mp3', '/tmp/media/cover.jpg'):
            handler.dispatch(self._make_event(path, 'created'))
        handler.dispatch(self._make_event('/tmp/media/.DS_Store', 'created'))

        assert buffer.add.call_count == 3
        tracker.wait_until_stable.assert_any_call('/tmp/media/clip.mp4')

    def test_type_string_maps_to_categories(self):
        from src.schedulers.watcher import _include_categories
        from utils.media import MEDIA_CATEGORIES

        assert _include_categories('video') == ['video']
        assert _include_categories('audio') == ['audio']
        # all / 未来的未知类型都放过所有媒体类别, 闸门宁可漏不可误杀
        assert _include_categories('all') == list(MEDIA_CATEGORIES)
        assert _include_categories('image') == ['image']

    def test_batch_callback_soft_removes_on_success(self):
        from concurrent.futures import Future

        from utils import response

        future = Future()
        result_data = {'media': mock.Mock(path='/tmp/file.mp4')}
        future.set_result(response.Result(0, data=result_data))
        with mock.patch('src.schedulers.callbacks.file.soft_remove') as mock_remove:
            self.scheduler._batch_callback(future)
            mock_remove.assert_called_once_with('/tmp/file.mp4')

    def test_batch_callback_does_not_remove_on_failure(self):
        from concurrent.futures import Future

        from utils import response

        scheduler = self.scheduler
        scheduler._processing_files.add(os.path.realpath('/tmp/file.mp4'))
        future = Future()
        result_data = {'media': mock.Mock(path=os.path.realpath('/tmp/file.mp4'))}
        future.set_result(response.Result(1, data=result_data))
        with mock.patch('src.schedulers.callbacks.file.soft_remove') as mock_remove:
            scheduler._batch_callback(future)
            mock_remove.assert_not_called()
        self.assertNotIn(os.path.realpath('/tmp/file.mp4'), scheduler._processing_files)

    def test_run_event_loop_calls_config_check(self):
        scheduler = self.scheduler
        scheduler._config_filepath = '/tmp/fake_folder.sh'
        scheduler._check_config_file_changes = mock.Mock()
        scheduler.observer = mock.Mock()
        scheduler.observer.is_alive.return_value = True
        scheduler._stop_event = mock.Mock()
        scheduler._stop_event.is_set.side_effect = [False, True]

        scheduler._run_event_loop()

        self.assertEqual(scheduler._check_config_file_changes.call_count, 1)

    def test_run_event_loop_rates_limited_config_check(self):
        scheduler = self.scheduler
        scheduler._config_filepath = '/tmp/fake_folder.sh'
        real_time = time.time
        try:
            call_count = [0]

            def advancing_time():
                call_count[0] += 1
                if call_count[0] <= 1:
                    return 100.0  # First iter: triggers check (100 - 0 >= 5)
                return 102.0  # Second iter: rate-limited (102 - 100 < 5)

            time.time = advancing_time

            scheduler._check_config_file_changes = mock.Mock()
            scheduler.observer = mock.Mock()
            scheduler.observer.is_alive.return_value = True
            scheduler._stop_event = mock.Mock()
            scheduler._stop_event.is_set.side_effect = [False, False, True]

            scheduler._run_event_loop()
        finally:
            time.time = real_time

        self.assertEqual(scheduler._check_config_file_changes.call_count, 1)

    def test_batch_callback_skips_result_without_data(self):
        from concurrent.futures import Future

        from utils import response

        future = Future()
        future.set_result(response.Result(0, data=None))
        with mock.patch('src.schedulers.callbacks.file.soft_remove') as mock_remove:
            self.scheduler._batch_callback(future)
            mock_remove.assert_not_called()

    def test_flush_callback_skips_already_processing_file(self):
        scheduler = self.scheduler
        scheduler._processing_files.add(os.path.realpath('/tmp/media/file.mp4'))

        with mock.patch.object(scheduler, '_batch_callback') as mock_callback:
            scheduler._flush_callback(['/tmp/media/file.mp4'], 'video', 1)
            mock_callback.assert_not_called()
        self.assertIn(os.path.realpath('/tmp/media/file.mp4'), scheduler._processing_files)

    def test_flush_callback_submits_new_file_and_tracks_it(self):
        scheduler = self.scheduler
        mock_media = mock.Mock()

        with mock.patch('src.schedulers.watcher.Folder') as mock_folder_cls:
            mock_folder = mock.Mock()
            mock_folder.MEDIA_CLS.return_value = mock_media
            mock_folder_cls.return_value = mock_folder
            with mock.patch('src.schedulers.watcher.Folder.run___') as mock_run:
                scheduler._flush_callback(['/tmp/media/file.mp4'], 'video', 1)
                self.assertEqual(mock_run.call_count, 1)
                callback_list = mock_run.call_args.kwargs['callback_list']
                self.assertEqual(len(callback_list), 1)
        self.assertNotIn(os.path.realpath('/tmp/media/file.mp4'), scheduler._processing_files)

    def test_batch_callback_removes_file_from_processing_set(self):
        from concurrent.futures import Future

        from utils import response

        scheduler = self.scheduler
        scheduler._processing_files.add(os.path.realpath('/tmp/file.mp4'))
        future = Future()
        result_data = {'media': mock.Mock(path=os.path.realpath('/tmp/file.mp4'))}
        future.set_result(response.Result(0, data=result_data))
        with mock.patch('src.schedulers.callbacks.file.soft_remove'):
            scheduler._batch_callback(future)
        self.assertNotIn(os.path.realpath('/tmp/file.mp4'), scheduler._processing_files)

    def test_batch_callback_removes_file_on_future_exception(self):
        from concurrent.futures import Future

        import src.schedulers.watcher as watcher_module

        scheduler = self.scheduler
        scheduler._processing_files.add(os.path.realpath('/tmp/file.mp4'))
        future = Future()
        future.set_exception(RuntimeError('task failed'))
        watcher_module._thread_context.current_path = os.path.realpath('/tmp/file.mp4')
        try:
            with mock.patch('src.schedulers.watcher.logger'):
                scheduler._batch_callback(future)
        finally:
            watcher_module._thread_context.current_path = None
        self.assertNotIn(os.path.realpath('/tmp/file.mp4'), scheduler._processing_files)

    def test_batch_callback_exception_with_none_current_path_leaves_path_in_set(self):
        """Known limitation: if task never executed, callback cannot identify path."""
        from concurrent.futures import Future

        scheduler = self.scheduler
        scheduler._processing_files.add(os.path.realpath('/tmp/file.mp4'))
        future = Future()
        future.set_exception(RuntimeError('task failed'))
        with mock.patch('src.schedulers.watcher.logger'):
            scheduler._batch_callback(future)
        # Path remains because current_path was never set (task never ran)
        self.assertIn(os.path.realpath('/tmp/file.mp4'), scheduler._processing_files)

    def test_batch_callback_removes_file_when_data_is_none(self):
        from concurrent.futures import Future

        import src.schedulers.watcher as watcher_module
        from utils import response

        scheduler = self.scheduler
        scheduler._processing_files.add(os.path.realpath('/tmp/file.mp4'))
        future = Future()
        future.set_result(response.Result(0, data=None))
        watcher_module._thread_context.current_path = os.path.realpath('/tmp/file.mp4')
        try:
            with mock.patch('src.schedulers.watcher.logger'):
                scheduler._batch_callback(future)
        finally:
            watcher_module._thread_context.current_path = None
        self.assertNotIn(os.path.realpath('/tmp/file.mp4'), scheduler._processing_files)

    def test_batch_callback_removes_file_when_media_is_none(self):
        from concurrent.futures import Future

        import src.schedulers.watcher as watcher_module
        from utils import response

        scheduler = self.scheduler
        scheduler._processing_files.add(os.path.realpath('/tmp/file.mp4'))
        future = Future()
        future.set_result(response.Result(0, data={}))
        watcher_module._thread_context.current_path = os.path.realpath('/tmp/file.mp4')
        try:
            with mock.patch('src.schedulers.watcher.logger'):
                scheduler._batch_callback(future)
        finally:
            watcher_module._thread_context.current_path = None
        self.assertNotIn(os.path.realpath('/tmp/file.mp4'), scheduler._processing_files)

    def test_batch_callback_resets_thread_context_on_success(self):
        from concurrent.futures import Future

        import src.schedulers.watcher as watcher_module
        from utils import response

        scheduler = self.scheduler
        future = Future()
        result_data = {'media': mock.Mock(path='/tmp/file.mp4')}
        future.set_result(response.Result(0, data=result_data))
        watcher_module._thread_context.current_path = '/tmp/file.mp4'
        try:
            with mock.patch('src.schedulers.watcher.logger'):
                with mock.patch('src.schedulers.callbacks.file.soft_remove'):
                    scheduler._batch_callback(future)
            self.assertIsNone(getattr(watcher_module._thread_context, 'current_path', None))
        finally:
            watcher_module._thread_context.current_path = None

    def test_flush_callback_skips_path_whose_folder_vanished(self):
        """目录在事件与 flush 之间消失 (Folder 构造失败) 只跳过这一条."""
        scheduler = self.scheduler
        with (
            mock.patch('src.schedulers.watcher.Folder', side_effect=FileNotFoundError('gone')),
            mock.patch('src.schedulers.watcher.Folder.run___') as mock_run,
            mock.patch('src.schedulers.watcher.logger') as watcher_logger,
        ):
            scheduler._flush_callback(['/tmp/media/gone/file.mp4'], 'video', 1)

        mock_run.assert_not_called()
        watcher_logger.warning.assert_called_once()
        self.assertIn('Cannot build media', watcher_logger.warning.call_args[0][0])
        self.assertNotIn(os.path.realpath('/tmp/media/gone/file.mp4'), scheduler._processing_files)

    def test_flush_callback_isolates_folder_construction_failure(self):
        """一条路径的目录消失不能连累同批其他文件 (回归: Folder 曾在 per-path try 之外)."""
        scheduler = self.scheduler
        mock_media = mock.Mock()
        type(mock_media).metadata = mock.PropertyMock(return_value={'streams': []})
        calls = {'n': 0}

        def folder_factory(dirname, media_type='video', duplicate_policy_for=None):
            calls['n'] += 1
            if calls['n'] == 1:
                raise FileNotFoundError(f'File not found at path: {dirname}')
            folder = mock.Mock()
            folder.MEDIA_CLS.return_value = mock_media
            return folder

        with (
            mock.patch('src.schedulers.watcher.Folder', side_effect=folder_factory),
            mock.patch('src.schedulers.watcher.Folder.run___') as mock_run,
            mock.patch('src.schedulers.watcher._make_watched_task') as make_task,
        ):
            scheduler._flush_callback(['/tmp/media/gone/a.mp4', '/tmp/media/ok/b.mp4'], 'video', 1)

        mock_run.assert_called_once()
        make_task.assert_called_once()

    def test_flush_callback_cleans_up_when_run_raises(self):
        """批任务执行本身抛异常时, _processing_files 仍要清理干净."""
        scheduler = self.scheduler
        mock_media = mock.Mock()
        type(mock_media).metadata = mock.PropertyMock(return_value={'streams': []})
        with (
            mock.patch('src.schedulers.watcher.Folder') as mock_folder_cls,
            mock.patch('src.schedulers.watcher.Folder.run___', side_effect=RuntimeError('boom')),
        ):
            mock_folder_cls.return_value.MEDIA_CLS.return_value = mock_media
            with self.assertRaises(RuntimeError):
                scheduler._flush_callback(['/tmp/media/file.mp4'], 'video', 1)
        self.assertNotIn(os.path.realpath('/tmp/media/file.mp4'), scheduler._processing_files)

    def test_flush_callback_passes_bound_batch_callback(self):
        scheduler = self.scheduler
        mock_media = mock.Mock()

        with mock.patch('src.schedulers.watcher.Folder') as mock_folder_cls:
            mock_folder = mock.Mock()
            mock_folder.MEDIA_CLS.return_value = mock_media
            mock_folder_cls.return_value = mock_folder
            with mock.patch('src.schedulers.watcher.Folder.run___') as mock_run:
                scheduler._flush_callback(['/tmp/media/file.mp4'], 'video', 1)
                self.assertEqual(mock_run.call_count, 1)
                callback_list = mock_run.call_args.kwargs['callback_list']
                self.assertEqual(len(callback_list), 1)
                self.assertEqual(callback_list[0], scheduler._batch_callback)

    def test_flush_callback_cleans_up_not_media_exception(self):
        scheduler = self.scheduler
        with mock.patch('src.schedulers.watcher.Folder') as mock_folder_cls:
            mock_folder = mock.Mock()
            mock_folder.MEDIA_CLS.side_effect = exceptions.NotMediaException(101)
            mock_folder_cls.return_value = mock_folder
            scheduler._flush_callback(['/tmp/media/file.mp4'], 'video', 1)
        self.assertNotIn(os.path.realpath('/tmp/media/file.mp4'), scheduler._processing_files)

    def test_flush_callback_ignores_probe_failure_before_scheduling(self):
        """扩展名过了但 ffprobe 打不开 (如 AppleDouble 的 ._clip.mp4) 就不该建任务.

        回归: 以前它会跑完一整条 compress 才失败, 每轮扫描再重试.
        """
        scheduler = self.scheduler
        mock_media = mock.Mock()
        type(mock_media).metadata = mock.PropertyMock(side_effect=exceptions.NotMediaException(101, 'Not processable'))

        with mock.patch('src.schedulers.watcher.Folder') as mock_folder_cls:
            mock_folder = mock.Mock()
            mock_folder.MEDIA_CLS.return_value = mock_media
            mock_folder_cls.return_value = mock_folder
            with (
                mock.patch('src.schedulers.watcher.Folder.run___') as mock_run,
                mock.patch('src.schedulers.watcher.logger') as watcher_logger,
            ):
                scheduler._flush_callback(['/tmp/media/._clip.mp4'], 'video', 1)

        mock_run.assert_not_called()
        # 级别与原因由 get_metadata 打过了, 这里只留 trace
        watcher_logger.debug.assert_called_once()
        watcher_logger.info.assert_not_called()
        watcher_logger.warning.assert_not_called()
        self.assertNotIn(os.path.realpath('/tmp/media/._clip.mp4'), scheduler._processing_files)

    def test_flush_callback_isolates_unexpected_probe_errors(self):
        """一条探测异常不能连累同批其他文件.

        回归: 解析失败改成 RuntimeError 之后, flush 循环只捕获 NotMediaException,
        异常会冲出循环, 而 DebounceBuffer 在此之前已 clear(), 整批路径静默丢失.
        """
        scheduler = self.scheduler
        bad, good = mock.Mock(), mock.Mock()
        type(bad).metadata = mock.PropertyMock(side_effect=RuntimeError('Unparsable ffprobe output'))
        type(good).metadata = mock.PropertyMock(return_value={'streams': []})

        def media_cls(path, duplicate_policy='skip'):
            return bad if path.endswith('bad.mp4') else good

        with mock.patch('src.schedulers.watcher.Folder') as mock_folder_cls:
            mock_folder_cls.return_value.MEDIA_CLS.side_effect = media_cls
            with (
                mock.patch('src.schedulers.watcher.Folder.run___') as mock_run,
                mock.patch('src.schedulers.watcher._make_watched_task') as make_task,
                mock.patch('src.schedulers.watcher.logger') as watcher_logger,
            ):
                scheduler._flush_callback(['/tmp/media/bad.mp4', '/tmp/media/good.mp4'], 'video', 1)

        # good 仍然被排进任务, bad 只是本轮跳过
        mock_run.assert_called_once()
        make_task.assert_called_once()
        self.assertIs(make_task.call_args[0][1], good)
        watcher_logger.warning.assert_called_once()
        self.assertIn('Probe failed', watcher_logger.warning.call_args[0][0])
        self.assertNotIn(os.path.realpath('/tmp/media/bad.mp4'), scheduler._processing_files)
        self.assertNotIn(os.path.realpath('/tmp/media/good.mp4'), scheduler._processing_files)

    def test_flush_callback_applies_per_path_compress_opts(self):
        """不同目录各自的分辨率/帧率要跟着任务走, 而不是整轮一份."""
        from src.config_file import Resolver, Settings

        scheduler = self.scheduler
        scheduler._resolver = Resolver(
            Settings(
                watch={
                    'folders': [
                        {'path': '/tmp/media/hd', 'compress': {'resolution': 'HD'}},
                        {'path': '/tmp/media/fhd', 'compress': {'resolution': 'FHD', 'fps': 60}},
                    ]
                },
                compress={'fps': 24},
            )
        )
        mock_media = mock.Mock()
        type(mock_media).metadata = mock.PropertyMock(return_value={'streams': []})

        with mock.patch('src.schedulers.watcher.Folder') as mock_folder_cls:
            mock_folder_cls.return_value.MEDIA_CLS.return_value = mock_media
            with (
                mock.patch('src.schedulers.watcher.Folder.run___'),
                mock.patch('src.schedulers.watcher._make_watched_task') as make_task,
            ):
                scheduler._flush_callback(['/tmp/media/hd/a.mp4', '/tmp/media/fhd/b.mp4'], 'video', 1)

        # 两条路径共用同一份 mock media, 所以按调用顺序断言 (flush 按 new_paths 顺序建任务)
        self.assertEqual(
            [call[0][2] for call in make_task.call_args_list],
            [{'resolution': 'HD', 'fps': 24}, {'resolution': 'FHD', 'fps': 60}],
        )

    def test_setup_multi_observer_uses_per_path_recursive(self):
        """recursive 是 per-path 的: 配置里标了 recursive 的目录要按递归 schedule."""
        from src.config_file import Resolver, Settings

        scheduler = self.scheduler
        scheduler._resolver = Resolver(Settings(watch={'folders': [{'path': '/tmp/media/deep', 'recursive': True}]}))
        scheduler._setup_multi_observer(
            ['/tmp/media/deep', '/tmp/media/flat'], recursive=False, media_type='video', max_workers=1
        )

        calls = {call[0][1]: call[1]['recursive'] for call in scheduler.observer.schedule.call_args_list}
        self.assertTrue(calls['/tmp/media/deep'])
        self.assertFalse(calls['/tmp/media/flat'])

    def test_flush_callback_reuses_the_probed_instance(self):
        """探过的实例必须原样交给任务, 否则 cached_property 的"不重复 probe"契约就断了."""
        import functools

        scheduler = self.scheduler
        calls = []

        class _Media:
            # 用真的 cached_property 模拟 BaseMedia.metadata
            @functools.cached_property
            def metadata(self):
                calls.append(1)
                return {'streams': []}

        media = _Media()
        with mock.patch('src.schedulers.watcher.Folder') as mock_folder_cls:
            mock_folder_cls.return_value.MEDIA_CLS.return_value = media
            with (
                mock.patch('src.schedulers.watcher.Folder.run___'),
                mock.patch('src.schedulers.watcher._make_watched_task') as make_task,
            ):
                scheduler._flush_callback(['/tmp/media/clip.mp4'], 'video', 1)

        make_task.assert_called_once()
        self.assertIs(make_task.call_args[0][1], media)
        media.metadata  # 任务侧 (compress) 再读一次也只走缓存
        self.assertEqual(len(calls), 1)

    def test_flush_callback_cleans_up_even_when_callback_cannot_identify_path(self):
        """Batch-level finally guarantees cleanup even if callback can't identify path."""
        scheduler = self.scheduler
        mock_media = mock.Mock()

        with mock.patch('src.schedulers.watcher.Folder') as mock_folder_cls:
            mock_folder = mock.Mock()
            mock_folder.MEDIA_CLS.return_value = mock_media
            mock_folder_cls.return_value = mock_folder
            with mock.patch('src.schedulers.watcher.Folder.run___'):
                scheduler._flush_callback(['/tmp/media/file.mp4'], 'video', 1)
        self.assertNotIn(os.path.realpath('/tmp/media/file.mp4'), scheduler._processing_files)

    def test_check_config_changes_detects_added_path(self):
        scheduler = self.scheduler
        scheduler._config_filepath = '/tmp/fake_folder.sh'
        scheduler._config_mtime = 100.0
        scheduler._watches = {'/existing': _Watch(mock.Mock(), False)}
        scheduler.observer = mock.Mock()
        scheduler._feed_existing = mock.Mock()

        with mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0):
            with mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True):
                with mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/existing', '/newdir']):
                    with mock.patch('src.schedulers.watcher.os.path.isdir', side_effect=lambda p: True):
                        scheduler._check_config_file_changes()

        scheduler.observer.schedule.assert_called_once()
        args, _ = scheduler.observer.schedule.call_args
        self.assertEqual(args[1], '/newdir')

    def test_check_config_changes_detects_removed_path(self):
        scheduler = self.scheduler
        scheduler._config_filepath = '/tmp/fake_folder.sh'
        scheduler._config_mtime = 100.0
        scheduler.observer = mock.Mock()
        mock_watch_old = mock.Mock()
        mock_watch_keep = mock.Mock()
        scheduler._watches = {'/olddir': _Watch(mock_watch_old, False), '/keepdir': _Watch(mock_watch_keep, False)}

        with mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0):
            with mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True):
                with mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/keepdir']):
                    with mock.patch('src.schedulers.watcher.os.path.isdir', side_effect=lambda p: True):
                        scheduler._check_config_file_changes()

        scheduler.observer.unschedule.assert_called_once_with(mock_watch_old)
        self.assertEqual(scheduler._watched_paths, {'/keepdir'})
        self.assertNotIn('/olddir', scheduler._watches)

    def test_check_config_changes_both_add_and_remove(self):
        scheduler = self.scheduler
        scheduler._config_filepath = '/tmp/fake_folder.sh'
        scheduler._config_mtime = 100.0
        scheduler._watches = {'/removeme': _Watch(mock.Mock(), False), '/keep': _Watch(mock.Mock(), False)}
        scheduler.observer = mock.Mock()
        scheduler._feed_existing = mock.Mock()

        with mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0):
            with mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True):
                with mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/keep', '/newdir']):
                    with mock.patch('src.schedulers.watcher.os.path.isdir', side_effect=lambda p: True):
                        scheduler._check_config_file_changes()

        scheduler.observer.unschedule.assert_called_once()
        scheduler.observer.schedule.assert_called_once()
        args, _ = scheduler.observer.schedule.call_args
        self.assertEqual(args[1], '/newdir')
        self.assertEqual(scheduler._watched_paths, {'/keep', '/newdir'})

    def test_check_config_changes_noop_when_mtime_unchanged(self):
        scheduler = self.scheduler
        scheduler._config_filepath = '/tmp/fake_folder.sh'
        scheduler._config_mtime = 100.0
        scheduler._watches = {'/dir': _Watch(mock.Mock(), False)}
        scheduler.observer = mock.Mock()

        with mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=100.0):
            with mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True):
                scheduler._check_config_file_changes()

        scheduler.observer.schedule.assert_not_called()
        scheduler.observer.unschedule.assert_not_called()

    def test_check_config_changes_missing_file(self):
        scheduler = self.scheduler
        scheduler._config_filepath = '/tmp/nonexistent.sh'
        scheduler._config_mtime = 100.0
        scheduler._watches = {'/dir': _Watch(mock.Mock(), False)}
        scheduler.observer = mock.Mock()

        with mock.patch('src.schedulers.watcher.os.path.isfile', return_value=False):
            with mock.patch('src.schedulers.watcher.logger.info') as mock_info:
                scheduler._check_config_file_changes()

        scheduler.observer.schedule.assert_not_called()
        scheduler.observer.unschedule.assert_not_called()
        self.assertEqual(scheduler._watched_paths, {'/dir'})
        mock_info.assert_any_call('Config file missing (was it deleted?): %s', '/tmp/nonexistent.sh')

    def test_check_config_changes_invalid_content(self):
        scheduler = self.scheduler
        scheduler._config_filepath = '/tmp/fake_folder.sh'
        scheduler._config_mtime = 100.0
        scheduler._watches = {'/dir': _Watch(mock.Mock(), False)}
        scheduler.observer = mock.Mock()

        with mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0):
            with mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True):
                with mock.patch(
                    'src.schedulers.watcher.parse_folder_file',
                    side_effect=UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid'),
                ):
                    with mock.patch('src.schedulers.watcher.logger.warning') as mock_warn:
                        scheduler._check_config_file_changes()

        scheduler.observer.schedule.assert_not_called()
        scheduler.observer.unschedule.assert_not_called()
        self.assertEqual(scheduler._watched_paths, {'/dir'})
        mock_warn.assert_called_once()

    def test_check_config_changes_new_path_not_directory(self):
        scheduler = self.scheduler
        scheduler._config_filepath = '/tmp/fake_folder.sh'
        scheduler._config_mtime = 100.0
        scheduler._watches = {}
        scheduler._watches = {}
        scheduler.observer = mock.Mock()

        with mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0):
            with mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True):
                with mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/nonexistent']):
                    with mock.patch('src.schedulers.watcher.os.path.isdir', return_value=False):
                        with mock.patch('src.schedulers.watcher.logger.warning') as mock_warn:
                            scheduler._check_config_file_changes()

        scheduler.observer.schedule.assert_not_called()
        mock_warn.assert_any_call('New config path does not exist, skipping: %s', '/nonexistent')

    def test_check_config_changes_noop_when_no_config_file(self):
        scheduler = self.scheduler
        scheduler._config_filepath = None
        scheduler._check_config_file_changes()

    def test_check_config_changes_installs_observer_when_observer_was_none_at_startup(self):
        # Regression: at startup no path was valid (e.g. all paths missing), so
        # observer was never installed. When mtime changes and a path now exists,
        # the watcher must install the observer and feed existing files instead
        # of silently dropping the new path.
        scheduler = self.scheduler
        scheduler._config_filepath = '/tmp/fake_folder.sh'
        scheduler._config_mtime = 100.0
        scheduler._watches = {}
        scheduler._watches = {}
        scheduler.observer = None  # never installed at startup
        scheduler._recursive = False
        scheduler._media_type = 'video'
        scheduler._max_workers = 1

        with mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0):
            with mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True):
                with mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/now_valid']):
                    with mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True):
                        with mock.patch.object(scheduler, '_setup_multi_observer') as mock_setup:
                            with mock.patch.object(scheduler, '_feed_existing') as mock_feed:
                                scheduler._check_config_file_changes()

        mock_setup.assert_called_once()
        mock_feed.assert_called_once_with('/now_valid', 'video', 1)
        # 登记项由 _setup_multi_observer 建立 (这里被 mock, 所以集合仍为空);
        # 它自己的簿记由 TestWatcherMultiFolder 断言.
        self.assertEqual(scheduler._config_mtime, 200.0)


class TestWatcherMultiFolder(TestCase):
    def setUp(self):
        self.patchers = [
            mock.patch('src.schedulers.watch_backend.Observer'),
            mock.patch('src.schedulers.watcher.DebounceBuffer'),
            mock.patch('src.schedulers.watcher.FileStabilityTracker'),
        ]
        for p in self.patchers:
            p.start()
        from src.schedulers.watcher import WatcherScheduler

        self.scheduler = WatcherScheduler()

    def tearDown(self):
        for p in self.patchers:
            p.stop()

    @mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True)
    def test_multi_observer_schedules_each_path(self, mock_isdir):
        s = self.scheduler
        s._setup_multi_observer(['/a', '/b'], False, 'video', 2)
        s.observer.schedule.assert_has_calls(
            [mock.call(mock.ANY, '/a', recursive=False), mock.call(mock.ANY, '/b', recursive=False)]
        )
        self.assertEqual(s.observer.schedule.call_count, 2)

    @mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True)
    def test_core_with_folder_file_calls_multi_observer(self, mock_isdir):
        s = self.scheduler
        s._feed_existing = mock.Mock()
        s._run_event_loop = mock.Mock()
        with mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/a', '/b']):
            s.core(
                folder_file='/p.txt', type='video', max_workers=2, cpu_limit=None, no_scan_existing=True, recursive=True
            )
        s.observer.schedule.assert_has_calls(
            [mock.call(mock.ANY, '/a', recursive=True), mock.call(mock.ANY, '/b', recursive=True)]
        )
        self.assertEqual(s.observer.schedule.call_count, 2)

    @mock.patch('src.schedulers.watcher.os.path.isdir', side_effect=lambda p: p == '/a')
    def test_nonexistent_paths_skipped_with_warning(self, mock_isdir):
        s = self.scheduler
        s._run_event_loop = mock.Mock()
        with mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/a', '/nonexistent']):
            with mock.patch('src.schedulers.watcher.logger.warning') as mock_warn:
                s.core(
                    folder_file='/p.txt',
                    type='video',
                    max_workers=2,
                    cpu_limit=None,
                    no_scan_existing=True,
                    recursive=False,
                )
                mock_warn.assert_called_once()
                self.assertIn('/nonexistent', mock_warn.call_args[0][1])
        s.observer.schedule.assert_called_once_with(mock.ANY, '/a', recursive=False)

    @mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True)
    def test_core_uses_single_setup_when_no_folder_file(self, mock_isdir):
        s = self.scheduler
        s._setup_observer = mock.Mock()
        s._feed_existing = mock.Mock()
        s._run_event_loop = mock.Mock()
        s.core(folder='/tmp/media', type='video', max_workers=2, cpu_limit=None, no_scan_existing=True)
        s._setup_observer.assert_called_once_with('/tmp/media', False, 'video', 2, defer_startup_events=False)


class TestParseFolderFile(TestCase):
    def _write_tmp(self, content):
        import tempfile

        f = tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False)
        f.write(content)
        f.close()
        return f.name

    def test_skips_comments_and_blanks(self):
        from src.file.paths import parse_folder_file

        path = self._write_tmp('# comment\n/media/videos\n\n/photos\n  \n')
        try:
            self.assertEqual(parse_folder_file(path), ['/media/videos', '/photos'])
        finally:
            os.unlink(path)

    def test_strips_whitespace(self):
        from src.file.paths import parse_folder_file

        path = self._write_tmp('  /media/videos  \n\t/photos\n')
        try:
            self.assertEqual(parse_folder_file(path), ['/media/videos', '/photos'])
        finally:
            os.unlink(path)

    def test_normalizes_and_dedupes(self):
        """每个重复条目在 watch 模式下都是一个多余的 emitter 线程."""
        from src.file.paths import parse_folder_file

        path = self._write_tmp('/media/videos/\n/media//videos\n/media/videos\n/media/videos/../videos\n')
        try:
            self.assertEqual(parse_folder_file(path), ['/media/videos'])
        finally:
            os.unlink(path)

    def test_expands_home(self):
        from src.file.paths import parse_folder_file

        path = self._write_tmp('~/Movies\n')
        try:
            self.assertEqual(parse_folder_file(path), [os.path.expanduser('~/Movies')])
        finally:
            os.unlink(path)

    def test_collapse_nested_only_when_recursive_is_safe_to_apply(self):
        from src.file.paths import collapse_nested

        paths = ['/a', '/a/b', '/a/b/c', '/a2', '/a2/b']
        # 子目录被父目录覆盖, 递归 watch 下是冗余条目
        self.assertEqual(collapse_nested(paths), ['/a', '/a2'])
        # 前缀相似但不是目录包含关系, 不能误伤
        self.assertEqual(collapse_nested(['/a', '/ab']), ['/a', '/ab'])

    def test_all_comments_returns_empty(self):
        from src.file.paths import parse_folder_file

        path = self._write_tmp('# a\n# b\n')
        try:
            self.assertEqual(parse_folder_file(path), [])
        finally:
            os.unlink(path)

    def test_empty_file_returns_empty(self):
        from src.file.paths import parse_folder_file

        path = self._write_tmp('')
        try:
            self.assertEqual(parse_folder_file(path), [])
        finally:
            os.unlink(path)


class TestDynamicConfigIntegration(TestCase):
    def setUp(self):
        import tempfile

        self.tmp_config = tempfile.NamedTemporaryFile(mode='w', suffix='.sh', delete=False)
        self.tmp_config.write('/tmp/dir1\n')
        self.tmp_config.close()

        self.patchers = [
            mock.patch('src.schedulers.watch_backend.Observer'),
            mock.patch('src.schedulers.watcher.DebounceBuffer'),
            mock.patch('src.schedulers.watcher.FileStabilityTracker'),
        ]
        for p in self.patchers:
            p.start()
        from src.schedulers.watcher import WatcherScheduler

        self.scheduler = WatcherScheduler()

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        os.unlink(self.tmp_config.name)

    @mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True)
    def test_dynamic_config_add_remove_cycle(self, mock_isdir):
        s = self.scheduler
        s._feed_existing = mock.Mock()
        s._run_event_loop = mock.Mock()

        s.core(folder_file=self.tmp_config.name, type='video', max_workers=2, cpu_limit=None, no_scan_existing=True)

        initial_paths = s._watched_paths.copy()
        self.assertEqual(initial_paths, {'/tmp/dir1'})

        with open(self.tmp_config.name, 'w') as f:
            f.write('/tmp/dir2\n')

        old_mtime = s._config_mtime
        with mock.patch(
            'src.schedulers.watcher.os.path.getmtime', return_value=(old_mtime + 100) if old_mtime else 200.0
        ):
            with mock.patch(
                'src.schedulers.watcher.os.path.isdir', side_effect=lambda p: p in ('/tmp/dir1', '/tmp/dir2')
            ):
                s._check_config_file_changes()

        self.assertNotIn('/tmp/dir1', s._watched_paths)
        self.assertIn('/tmp/dir2', s._watched_paths)
        self.assertNotIn('/tmp/dir1', s._watches)
        self.assertIn('/tmp/dir2', s._watches)

    def test_core_keeps_missing_configured_paths_for_late_reconcile(self):
        """A configured directory missing at startup must be added when it appears later."""
        s = self.scheduler
        s._feed_existing = mock.Mock()
        s._run_event_loop = mock.Mock()
        with open(self.tmp_config.name, 'w') as f:
            f.write('/tmp/present\n/tmp/late\n')

        with mock.patch('src.schedulers.watcher.os.path.isdir', side_effect=lambda p: p == '/tmp/present'):
            s.core(folder_file=self.tmp_config.name, type='video', max_workers=2, cpu_limit=None, no_scan_existing=True)

        self.assertEqual(s._configured_paths, ('/tmp/present', '/tmp/late'))
        self.assertEqual(set(s._watches), {'/tmp/present'})
        s._feed_existing.reset_mock()

        # Same config/folders mtimes: only the directory becoming available is the trigger.
        with mock.patch(
            'src.schedulers.watcher.os.path.isdir', side_effect=lambda p: p in ('/tmp/present', '/tmp/late')
        ):
            s._check_config_file_changes()

        self.assertIn('/tmp/late', s._watches)
        s._feed_existing.assert_called_once_with('/tmp/late', 'video', 2)

    def test_core_toml_keeps_missing_configured_paths_for_late_reconcile(self):
        """TOML branch must retain missing configured paths too (not just --folder-file)."""
        import tempfile

        s = self.scheduler
        s._feed_existing = mock.Mock()
        s._run_event_loop = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            present = os.path.join(tmp, 'present')
            late = os.path.join(tmp, 'late')
            os.mkdir(present)
            cfg = Path(tmp) / 'config.toml'
            cfg.write_text('')
            settings = Settings(watch={'folders': [{'path': present}, {'path': late}]})
            with (
                mock.patch('src.schedulers.watcher.load_settings', return_value=settings),
                mock.patch('src.schedulers.watcher.find_config_file', return_value=cfg),
            ):
                s.core(config=str(cfg), type='video', max_workers=2, cpu_limit=None, no_scan_existing=True)

        self.assertEqual(s._configured_paths, tuple(s._resolver.paths()))
        self.assertIn(os.path.realpath(late), s._configured_paths)
        self.assertEqual(set(s._watches), {os.path.realpath(present)})


class TestLateConfiguredPathReconcile(TestCase):
    def _scheduler(self, configured, watches=None, recursive=False, resolver=None):
        from src.schedulers.watcher import WatcherScheduler

        s = WatcherScheduler()
        s._config_filepath = '/tmp/fake_config.toml'
        s._config_mtime = 100.0
        s._folders_file = None
        s._folders_mtime = None
        s._configured_paths = tuple(configured)
        s._recursive = recursive
        s._media_type = 'video'
        s._max_workers = 1
        s.observer = mock.Mock()
        s._handler = mock.Mock()
        s._watches = watches if watches is not None else {}
        s._feed_existing = mock.Mock()
        if resolver is not None:
            s._resolver = resolver
        return s

    def _poll(self, s, isdir):
        with (
            mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True),
            mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=100.0),
            mock.patch('src.schedulers.watcher.os.path.isdir', side_effect=isdir),
        ):
            s._check_config_file_changes()

    def test_late_appearing_path_is_watched_and_fed(self):
        from src.schedulers.watcher import _Watch

        existing_watch = mock.Mock(name='existing_watch')
        s = self._scheduler(['/existing', '/appeared'], watches={'/existing': _Watch(existing_watch, False)})
        self._poll(s, lambda p: p in ('/existing', '/appeared'))

        s.observer.schedule.assert_called_once()
        self.assertEqual(s.observer.schedule.call_args[0][1], '/appeared')
        self.assertIn('/appeared', s._watches)
        s._feed_existing.assert_called_once_with('/appeared', 'video', 1)

    def test_still_missing_path_is_not_watched(self):
        s = self._scheduler(['/missing'])
        self._poll(s, lambda _p: False)
        s.observer.schedule.assert_not_called()
        s._feed_existing.assert_not_called()

    def test_late_paths_are_added_in_bounded_batches(self):
        from src.schedulers.watcher import DEGRADE_BATCH

        paths = [f'/late{i}' for i in range(DEGRADE_BATCH + 3)]
        s = self._scheduler(paths)
        self._poll(s, lambda _p: True)
        self.assertEqual(s.observer.schedule.call_count, DEGRADE_BATCH)
        self.assertEqual(len(s._watches), DEGRADE_BATCH)

        self._poll(s, lambda _p: True)
        self.assertEqual(s.observer.schedule.call_count, len(paths))
        self.assertEqual(len(s._watches), len(paths))

    def test_late_recursive_parent_preserves_explicit_non_recursive_child(self):
        from src.config_file import Resolver

        child_watch = mock.Mock(name='child_watch')
        s = self._scheduler(
            ['/parent', '/parent/child'], watches={'/parent/child': _Watch(child_watch, False)}, recursive=False
        )
        s._resolver = Resolver(
            Settings(
                watch={
                    'folders': [{'path': '/parent', 'recursive': True}, {'path': '/parent/child', 'recursive': False}]
                }
            )
        )
        self._poll(s, lambda _p: True)

        s.observer.schedule.assert_called_once()
        args, kwargs = s.observer.schedule.call_args
        self.assertEqual(args[1], '/parent')
        self.assertTrue(kwargs['recursive'])
        self.assertIn('/parent', s._watches)
        self.assertIn('/parent/child', s._watches)
        s.observer.unschedule.assert_not_called()

    def test_late_recursive_parent_removes_collapsed_child_watch(self):
        from src.schedulers.watcher import _Watch

        child_watch = mock.Mock(name='child_watch')
        s = self._scheduler(
            ['/parent', '/parent/child'], watches={'/parent/child': _Watch(child_watch, False)}, recursive=True
        )
        self._poll(s, lambda _p: True)

        s.observer.schedule.assert_called_once()
        self.assertEqual(s.observer.schedule.call_args[0][1], '/parent')
        self.assertIn('/parent', s._watches)
        self.assertNotIn('/parent/child', s._watches)
        s.observer.unschedule.assert_called_once_with(child_watch)

    def test_reconcile_uses_per_path_recursive_flag_and_collapse(self):
        from src.config_file import Resolver

        resolver = Resolver(Settings(watch={'folders': [{'path': '/parent', 'recursive': True}]}))
        s = self._scheduler(['/parent', '/parent/child'], recursive=False, resolver=resolver)
        self._poll(s, lambda _p: True)

        s.observer.schedule.assert_called_once()
        args, kwargs = s.observer.schedule.call_args
        self.assertEqual(args[1], '/parent')
        self.assertTrue(kwargs['recursive'])
        self.assertNotIn('/parent/child', s._watches)

    def test_reconcile_does_not_repeat_collapse_info_log(self):
        from src.config_file import Resolver
        from src.schedulers import watcher as watcher_module

        resolver = Resolver(Settings(watch={'folders': [{'path': '/parent', 'recursive': True}]}))
        s = self._scheduler(['/parent', '/parent/child'], recursive=False, resolver=resolver)
        with mock.patch.object(watcher_module.logger, 'info') as info:
            self._poll(s, lambda _p: True)
        self.assertFalse(any(call.args and 'collapsed' in str(call.args[0]) for call in info.call_args_list))

    def test_reload_collapses_nested_paths_under_recursive_parent(self):
        s = self._scheduler([], recursive=True)
        s._config_is_toml = True
        settings = Settings(watch={'folders': [{'path': '/parent'}, {'path': '/parent/child'}]})
        with (
            mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True),
            mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0),
            mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True),
            mock.patch('src.schedulers.watcher.load_settings', return_value=settings),
        ):
            s._check_config_file_changes()

        s.observer.schedule.assert_called_once()
        args, kwargs = s.observer.schedule.call_args
        self.assertEqual(args[1], '/parent')
        self.assertTrue(kwargs['recursive'])
        self.assertEqual(set(s._watches), {'/parent'})

    def test_schedule_failure_falls_back_to_polling_and_does_not_retry_fsevents(self):
        from src.schedulers import watcher as watcher_module

        s = self._scheduler(['/late'])
        s.observer.schedule.side_effect = RuntimeError('fsevents failed')
        fake_polling = mock.Mock()
        fake_polling.schedule.return_value = mock.Mock(name='poll_watch')
        with (
            mock.patch('src.schedulers.watch_backend.PollingObserver', return_value=fake_polling),
            mock.patch.object(watcher_module.logger, 'warning') as warn,
        ):
            self._poll(s, lambda _p: True)
            self._poll(s, lambda _p: True)

        s.observer.schedule.assert_called_once()
        fake_polling.start.assert_called_once()
        fake_polling.schedule.assert_called_once()
        s._feed_existing.assert_called_once_with('/late', 'video', 1)
        self.assertIn('/late', s._watches)
        self.assertTrue(s._watches['/late'].polled)
        self.assertIs(s._watches['/late'].watch, fake_polling.schedule.return_value)
        self.assertEqual(warn.call_count, 1)

    def test_schedule_failure_fallback_evicts_collapsed_child(self):

        child_watch = mock.Mock(name='child_watch')
        s = self._scheduler(
            ['/parent', '/parent/child'], watches={'/parent/child': _Watch(child_watch, False)}, recursive=True
        )
        s.observer.schedule.side_effect = RuntimeError('fsevents failed')
        fake_polling = mock.Mock()
        fake_polling.schedule.return_value = mock.Mock(name='poll_watch')
        with mock.patch('src.schedulers.watch_backend.PollingObserver', return_value=fake_polling):
            self._poll(s, lambda _p: True)

        s.observer.schedule.assert_called_once()
        fake_polling.schedule.assert_called_once()
        args, kwargs = fake_polling.schedule.call_args
        self.assertEqual(args[1], '/parent')
        self.assertTrue(kwargs['recursive'])
        self.assertIn('/parent', s._watches)
        self.assertTrue(s._watches['/parent'].polled)
        self.assertNotIn('/parent/child', s._watches)
        s.observer.unschedule.assert_called_once_with(child_watch)
        s._feed_existing.assert_called_once_with('/parent', 'video', 1)

    def test_reload_recursive_parent_evicts_existing_collapsed_child(self):
        child_watch = mock.Mock(name='child_watch')
        s = self._scheduler([], watches={'/parent/child': _Watch(child_watch, False)}, recursive=True)
        with (
            mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True),
            mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0),
            mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True),
            mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/parent', '/parent/child']),
        ):
            s._check_config_file_changes()

        s.observer.schedule.assert_called_once()
        args, kwargs = s.observer.schedule.call_args
        self.assertEqual(args[1], '/parent')
        self.assertTrue(kwargs['recursive'])
        self.assertIn('/parent', s._watches)
        self.assertNotIn('/parent/child', s._watches)
        s.observer.unschedule.assert_called_once_with(child_watch)
        s._feed_existing.assert_called_once_with('/parent', 'video', 1)

    def test_reload_feed_failure_does_not_drop_other_new_paths(self):
        s = self._scheduler([])
        s._feed_existing.side_effect = RuntimeError('feed failed')
        with (
            mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True),
            mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0),
            mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True),
            mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/a', '/b']),
            mock.patch('src.schedulers.watcher.logger.exception') as log_exc,
        ):
            s._check_config_file_changes()

        self.assertEqual(set(s._watches), {'/a', '/b'})
        self.assertEqual(s.observer.schedule.call_count, 2)
        self.assertEqual(log_exc.call_count, 2)

    def test_reload_removed_path_is_not_resurrected_by_unchanged_mtime_reconcile(self):
        watch_a = mock.Mock(name='watch_a')
        watch_b = mock.Mock(name='watch_b')
        s = self._scheduler(['/a', '/b'], watches={'/a': _Watch(watch_a, False), '/b': _Watch(watch_b, False)})
        with (
            mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True),
            mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0),
            mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True),
            mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/a']),
        ):
            s._check_config_file_changes()

        self.assertEqual(s._configured_paths, ('/a',))
        self.assertNotIn('/b', s._watches)
        s.observer.unschedule.assert_called_once_with(watch_b)
        self.assertEqual(s._config_mtime, 200.0)

        with (
            mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True),
            mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0),
            mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True),
        ):
            s._check_config_file_changes()

        s.observer.schedule.assert_not_called()
        self.assertNotIn('/b', s._watches)


def test_signal_handler_detaches_instead_of_waiting():
    """SIGTERM 必须立即脱手: 不等在飞批次 (旧实现无限等 -> 进程不退 -> 单实例守卫
    挡住新版本), 也不杀子进程 (它们在 running_task 里登记过, 由下一个 daemon 收养)."""
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler._inflight_batch.set()
    scheduler._hard_exit_allowed = True  # 只有 core() 跑起来的进程才硬退

    with (
        mock.patch.object(scheduler._inflight_batch, 'wait') as waited,
        mock.patch.object(WatcherScheduler, '_shutdown_cpu_throttling') as release,
        mock.patch.object(WatcherScheduler, '_cleanup_pid_file') as cleanup,
        mock.patch.object(WatcherScheduler, '_exit_now') as exit_now,
    ):
        scheduler._signal_handler(signal.SIGTERM, None)

    waited.assert_not_called()
    assert scheduler._stop_event.is_set()
    release.assert_called_once()
    cleanup.assert_called_once()
    exit_now.assert_called_once()


def test_exit_now_bypasses_interpreter_shutdown():
    """线程池是非 daemon 线程: 正常返回会被 atexit 一直拖到编码结束, 所以必须硬退."""
    from src.schedulers.watcher import WatcherScheduler

    with (
        mock.patch('src.schedulers.watcher.os._exit') as hard_exit,
        mock.patch('src.schedulers.watcher.logging.shutdown'),
    ):
        WatcherScheduler._exit_now()

    hard_exit.assert_called_once_with(0)


def test_shutdown_cpu_throttling_calls_coordinator_shutdown():
    from src.schedulers.watcher import WatcherScheduler

    fake = mock.Mock()
    with mock.patch('src.schedulers.folder.coordinator', return_value=fake):
        WatcherScheduler._shutdown_cpu_throttling()

    fake.shutdown.assert_called_once()


def test_shutdown_cpu_throttling_never_raises():
    """节流子系统自己的异常不能把关闭路径带崩 —— 那会让 daemon 卡在信号里."""
    from src.schedulers.watcher import WatcherScheduler

    with mock.patch('src.schedulers.folder.coordinator', side_effect=RuntimeError('boom')):
        WatcherScheduler._shutdown_cpu_throttling()  # 不抛


def test_replacing_the_observer_stops_the_old_one():
    """换 observer 必须先回收旧的: 否则 emitter 线程/kqueue/目录 fd 永久泄漏,
    而且旧 observer 还在派发同一批事件 (同一文件被重复入队)."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    created = []

    class FakeObserver:
        def __init__(self):
            self.stop = mock.Mock()
            self.join = mock.Mock()
            self.start = mock.Mock()
            self.schedule = mock.Mock(return_value=object())
            created.append(self)

    scheduler = WatcherScheduler()
    with (
        mock.patch('src.schedulers.watch_backend.Observer', FakeObserver),
        mock.patch.object(watcher_module, 'DebounceBuffer'),
        mock.patch.object(watcher_module, 'FileStabilityTracker'),
        mock.patch.object(watcher_module, '_WatchEventHandler'),
        mock.patch.object(watcher_module, '_include_categories', return_value=set()),
    ):
        scheduler._setup_multi_observer(['/tmp/a'], False, 'video', 1)
        scheduler._setup_multi_observer(['/tmp/b'], False, 'video', 1)

    assert len(created) == 2
    created[0].stop.assert_called_once()
    created[0].join.assert_called_once_with(timeout=5)
    created[1].stop.assert_not_called()
    assert scheduler.observer is created[1]


# ---------------------------------------------------------------------------
# 流丢失的审计 (设计: docs/design/2026-12-09-watcher-stream-loss.md §7.1)
#
# 这些测试只用公开接缝: 审计通过 backend.watch_is_live(observer, watch) 判活, 测试把它
# 替换成一个纯 dict 查询. 不 mock watchdog 的私有 _emitter_for_watch —— 0.1.21 的假对象
# 用身份比较, 恰好掩盖了"对错的 observer 静默成功"那个 bug.
# ---------------------------------------------------------------------------


def _scheduler_with_watches(paths_recursive: dict[str, bool]):
    from src.schedulers.watcher import WatcherScheduler, _Watch

    scheduler = WatcherScheduler()
    scheduler._handler = mock.Mock()
    scheduler.observer = mock.Mock()
    scheduler._watches = {path: _Watch(mock.Mock(name=f'watch{path}'), rec) for path, rec in paths_recursive.items()}
    return scheduler


def test_audit_moves_a_dead_stream_to_polling_and_never_touches_fsevents():
    """核心不变量: 恢复路径绝不再调 FSEventStreamCreate.

    0.1.21 在 231 个 emitter 刚起的当口重排一条流, 把 SystemError 升级成 FSEvents
    内部的 malloc trap, daemon 直接崩死 (2026-12-09 三次实测).
    """

    scheduler = _scheduler_with_watches({'/dead': True, '/alive': False})
    alive = {rec.watch: path != '/dead' for path, rec in scheduler._watches.items()}

    with (
        mock.patch.object(scheduler._backend, 'watch_is_live', side_effect=lambda _obs, w: alive[w]),
        mock.patch('src.schedulers.watch_backend.PollingObserver') as polling_cls,
    ):
        scheduler._audit_watches()

    polling_cls.assert_called_once_with(timeout=5.0)
    polling_cls.return_value.schedule.assert_called_once()
    args, kwargs = polling_cls.return_value.schedule.call_args
    assert args[1] == '/dead'
    assert kwargs['recursive'] is True, 'per-path recursive 不能被降级'
    # 主 observer 全程只读: 一次 schedule/unschedule 都不许有
    scheduler.observer.schedule.assert_not_called()
    scheduler.observer.unschedule.assert_not_called()
    assert scheduler._watches['/dead'].polled is True


def test_audit_leaves_a_healthy_setup_completely_alone():

    scheduler = _scheduler_with_watches({'/a': False, '/b': False})

    with (
        mock.patch.object(scheduler._backend, 'watch_is_live', return_value=True),
        mock.patch('src.schedulers.watch_backend.PollingObserver') as polling_cls,
    ):
        scheduler._audit_watches()

    polling_cls.assert_not_called()
    scheduler.observer.unschedule.assert_not_called()


def test_audit_does_not_re_schedule_an_already_polled_folder():
    """已在轮询的目录不能被反复拔插: 那个窗口里它们没人看着."""

    scheduler = _scheduler_with_watches({'/a': False})
    with (
        mock.patch.object(scheduler._backend, 'watch_is_live', return_value=True),
        mock.patch('src.schedulers.watch_backend.PollingObserver') as polling_cls,
    ):
        scheduler._poll({'/a': False})
        polling_cls.return_value.schedule.reset_mock()
        scheduler._audit_watches()

    polling_cls.return_value.schedule.assert_not_called()
    assert scheduler._watches['/a'].polled is True


def test_audit_does_not_resurrect_a_path_removed_from_the_config():
    """审计遍历的是我们自己的登记表, 不是 watchdog 的映射 —— 删掉的目录不可能复活."""

    scheduler = _scheduler_with_watches({'/gone': False})
    with (
        mock.patch.object(scheduler._backend, 'watch_is_live', return_value=False),
        mock.patch('src.schedulers.watch_backend.PollingObserver') as polling_cls,
    ):
        scheduler._audit_watches()  # 死 -> 轮询
        assert scheduler._watches['/gone'].polled is True

        scheduler._forget('/gone')  # 配置里删掉
        polling_cls.return_value.schedule.reset_mock()
        scheduler._audit_watches()

    polling_cls.return_value.schedule.assert_not_called()
    assert '/gone' not in scheduler._watches


def test_audit_disables_recovery_when_liveness_cannot_be_read():
    """私有结构不在了: 不猜, 停用恢复, 且只提示一次."""
    from src.schedulers import watcher as watcher_module

    scheduler = _scheduler_with_watches({'/a': False})
    with (
        mock.patch.object(scheduler._backend, 'watch_is_live', return_value=None),
        mock.patch('src.schedulers.watch_backend.PollingObserver') as polling_cls,
        mock.patch.object(watcher_module, 'logger') as logger,
    ):
        scheduler._audit_watches()
        scheduler._audit_watches()

    polling_cls.assert_not_called()
    assert logger.warning.call_count == 1, logger.warning.call_args_list


def test_one_unpollable_folder_does_not_stop_the_others():

    scheduler = _scheduler_with_watches({})
    polling = mock.MagicMock()

    def _schedule(handler, path, recursive=False):
        if path == '/bad':
            raise OSError('permission denied')
        return mock.Mock(name=path)

    polling.schedule.side_effect = _schedule
    with mock.patch('src.schedulers.watch_backend.PollingObserver', return_value=polling):
        polled = scheduler._poll({'/bad': False, '/good': True})

    assert polled == ['/good']
    assert scheduler._watches['/good'].polled is True
    # 挂不上的目录留着登记 (watch=None), 下一次审计会再试, 不会静默消失
    assert scheduler._watches['/bad'].watch is None
    assert '/bad' in scheduler._poll_failed


def test_forget_unschedules_on_the_owning_observer():
    """归属来自登记项: 对错的 observer 调 unschedule 会静默摘错 emitter 或抛 KeyError."""

    scheduler = _scheduler_with_watches({'/polled': False, '/streamed': False})
    with mock.patch('src.schedulers.watch_backend.PollingObserver') as polling_cls:
        scheduler._poll({'/polled': False})
    fallback_watch = scheduler._watches['/polled'].watch
    streamed_watch = scheduler._watches['/streamed'].watch

    scheduler._forget('/polled')
    scheduler._forget('/streamed')

    polling_cls.return_value.unschedule.assert_called_once_with(fallback_watch)
    scheduler.observer.unschedule.assert_called_once_with(streamed_watch)
    assert scheduler._watches == {}


def test_retiring_the_observer_stops_both_and_clears_records():

    scheduler = _scheduler_with_watches({'/a': False})
    with mock.patch('src.schedulers.watch_backend.PollingObserver'):
        scheduler._poll({'/a': False})
    scheduler._stop_observer = mock.Mock()

    scheduler._retire_observer()

    stopped = [call.args[0] for call in scheduler._stop_observer.call_args_list]
    assert scheduler.observer is None
    assert len(stopped) == 2, stopped  # 兜底 + 主
    assert scheduler._watches == {}, '登记项不能指向已退役的 observer'


def test_setup_records_every_path_with_its_recursive_flag():
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    with (
        mock.patch('src.schedulers.watch_backend.Observer') as observer_cls,
        mock.patch.object(watcher_module, 'DebounceBuffer'),
        mock.patch.object(watcher_module, 'FileStabilityTracker'),
        mock.patch.object(watcher_module, '_WatchEventHandler'),
        mock.patch.object(watcher_module, '_include_categories', return_value=set()),
    ):
        scheduler._setup_multi_observer(['/tmp/deep', '/tmp/flat'], False, 'video', 1)

    assert scheduler._watches['/tmp/deep'].recursive == scheduler._resolver.recursive_for('/tmp/deep', False)
    assert scheduler._watches['/tmp/flat'].recursive is False
    assert set(scheduler._watched_paths) == {'/tmp/deep', '/tmp/flat'}
    observer_cls.return_value.schedule.assert_called()


# --- 这些是评审抓出来的覆盖缺口, 每一条都对应一个真 bug 类 ---------------------


def test_audit_is_wired_into_the_event_loop():
    """审计必须真的被主循环调用: 三行接线删掉, 整套测试曾经全绿."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler.observer = mock.Mock()
    scheduler.observer.is_alive.return_value = True
    scheduler._last_audit = 0.0

    with (
        mock.patch.object(scheduler, '_audit_watches') as audit,
        mock.patch.object(scheduler, '_check_config_file_changes'),
        mock.patch.object(scheduler._stop_event, 'is_set', side_effect=[False, True]),
        mock.patch.object(watcher_module.time, 'sleep'),
    ):
        scheduler._run_event_loop()

    assert audit.call_count == 1, '审计没有被主循环调用, 整套恢复逻辑等于不存在'


def test_a_poll_start_failure_keeps_the_record_for_the_next_audit():
    """兜底 observer 起不来时不能把登记项删掉.

    删掉的话路径同时从 _watches 和 _watched_paths 消失, 下一次配置变更会把它当新目录,
    在主 observer 上重新建一条 FSEvents 流 —— 正好回到 0.1.21 的崩溃路径.
    """

    scheduler = _scheduler_with_watches({'/dead': False})
    with (
        mock.patch.object(scheduler._backend, 'watch_is_live', return_value=False),
        mock.patch('src.schedulers.watch_backend.PollingObserver', side_effect=RuntimeError("can't start new thread")),
    ):
        scheduler._audit_watches()  # 不应抛

    assert '/dead' in scheduler._watches, '起不来也不能丢登记项'
    assert scheduler._watches['/dead'].polled is False, '还没挂到轮询上'
    assert '/dead' in scheduler._watched_paths, '配置集合也不能少'


def test_a_dead_polling_observer_is_rebuilt_before_scheduling():
    """watchdog 在 io 线程已死的 observer 上 schedule() 不报错也不启动 emitter —— 必须重建."""

    scheduler = _scheduler_with_watches({})
    dead_poller = mock.Mock()
    dead_poller.is_alive.return_value = False
    scheduler.fallback_observer = dead_poller

    with mock.patch('src.schedulers.watch_backend.PollingObserver') as polling_cls:
        polled = scheduler._poll({'/a': True})

    assert polled == ['/a']
    dead_poller.stop.assert_called_once()
    polling_cls.return_value.start.assert_called_once()
    assert scheduler.fallback_observer is polling_cls.return_value


def test_a_dead_polling_emitter_is_unscheduled_before_rescheduling():
    """死 emitter 还在映射里: 不先 unschedule, watchdog 会认为已调度而复用它."""

    scheduler = _scheduler_with_watches({'/a': False})
    with mock.patch('src.schedulers.watch_backend.PollingObserver') as polling_cls:
        scheduler._poll({'/a': False})
        first_watch = scheduler._watches['/a'].watch
        polling_cls.return_value.schedule.reset_mock()

        # 轮询线程自己停了 (挂载点消失之类), 审计再救一次
        scheduler._poll({'/a': False})

    polling_cls.return_value.unschedule.assert_called_once_with(first_watch)
    assert polling_cls.return_value.schedule.call_args[0][1] == '/a'


def test_watchdog_backend_watch_is_live_tri_state():
    """三种事实不能混淆: 否则一条怪记录会关掉全部恢复."""
    from src.schedulers.watch_backend import WatchdogBackend

    backend = WatchdogBackend()
    watch = object()
    emitter_alive = mock.Mock()
    emitter_alive.is_alive.return_value = True
    emitter_dead = mock.Mock()
    emitter_dead.is_alive.return_value = False

    live_observer = mock.Mock()
    live_observer.is_alive.return_value = True
    live_observer._emitter_for_watch = {watch: emitter_alive}
    assert backend.watch_is_live(live_observer, watch) is True

    live_observer._emitter_for_watch = {watch: emitter_dead}
    assert backend.watch_is_live(live_observer, watch) is False

    # watch 不在映射里 = 没有 emitter = 没人看
    assert backend.watch_is_live(live_observer, object()) is False

    # observer 线程死了 = 也放不出事件, 哪怕 emitter 看着还活着
    dead_observer = mock.Mock()
    dead_observer.is_alive.return_value = False
    dead_observer._emitter_for_watch = {watch: emitter_alive}
    assert backend.watch_is_live(dead_observer, watch) is False

    # 私有结构整个不存在/形状不对 = 判断不了
    anonymous = mock.Mock(spec=['is_alive'])
    assert backend.watch_is_live(anonymous, watch) is None
    malformed = mock.Mock()
    malformed.is_alive.return_value = True
    malformed._emitter_for_watch = []
    assert backend.watch_is_live(malformed, watch) is None


def test_audit_asks_liveness_of_the_owning_observer():
    """归属选错在真 watchdog 里会返回 False, 于是已轮询的目录被反复重挂."""

    scheduler = _scheduler_with_watches({'/polled': False})
    with mock.patch('src.schedulers.watch_backend.PollingObserver') as polling_cls:
        scheduler._poll({'/polled': False})

    seen = []

    def fake_is_live(observer, watch):
        seen.append(observer)
        return True

    with mock.patch.object(scheduler._backend, 'watch_is_live', side_effect=fake_is_live):
        scheduler._audit_watches()

    assert seen == [polling_cls.return_value], '轮询目录必须去问兜底 observer'


def test_the_exit_path_does_not_join_the_observers():
    """SIGTERM 不许因为回收而卡住: 两个 observer 都只用 stop(), 不等 join."""
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler._hard_exit_allowed = False
    scheduler.observer = mock.Mock()
    scheduler.fallback_observer = mock.Mock()

    with (
        mock.patch.object(WatcherScheduler, '_shutdown_cpu_throttling'),
        mock.patch.object(WatcherScheduler, '_cleanup_pid_file'),
    ):
        scheduler._signal_handler(signal.SIGTERM, None)

    scheduler.observer.stop.assert_called_once()
    scheduler.fallback_observer.stop.assert_called_once()
    scheduler.observer.join.assert_not_called()
    scheduler.fallback_observer.join.assert_not_called()


def test_a_dead_main_observer_degrades_instead_of_starting_again():
    """死线程不能 start() 第二次: 会抛 RuntimeError 把主循环带走, 抢在审计前面.

    正确行为: 保留引用 (置 None 会让 watch_is_live 返回 None 而关掉恢复), 记一条 error,
    让审计把目录降级到轮询.
    """
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    dead = mock.Mock()
    dead.is_alive.return_value = False
    scheduler.observer = dead

    with (
        mock.patch.object(scheduler._stop_event, 'is_set', side_effect=[False, True]),
        mock.patch.object(scheduler, '_audit_watches'),
        mock.patch.object(scheduler, '_check_config_file_changes'),
        mock.patch.object(watcher_module.time, 'sleep'),
        mock.patch.object(watcher_module, 'logger') as logger,
    ):
        scheduler._run_event_loop()  # 不应抛

    dead.start.assert_not_called()
    assert scheduler.observer is dead, '不能置 None, 否则 watch_is_live 返回 None 会关掉恢复'
    assert scheduler._observer_degraded is True
    assert any('degrading' in str(c).lower() for c in logger.error.call_args_list), logger.error.call_args_list


def test_a_mass_death_degrades_in_batches_to_keep_the_loop_alive():
    """每个轮询线程启动时都在主线程拍一次全树快照: 233 个同时转会把事件循环卡死."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import DEGRADE_BATCH, WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler._handler = mock.Mock()
    scheduler.observer = mock.Mock()
    scheduler._watches = {
        f'/dir{i:03d}': __import__('src.schedulers.watcher', fromlist=['_Watch'])._Watch(mock.Mock(), False)
        for i in range(DEGRADE_BATCH * 2)
    }

    with (
        mock.patch.object(scheduler._backend, 'watch_is_live', return_value=False),
        mock.patch('src.schedulers.watch_backend.PollingObserver') as polling_cls,
        mock.patch.object(watcher_module, 'logger') as logger,
    ):
        scheduler._audit_watches()

    assert polling_cls.return_value.schedule.call_count == DEGRADE_BATCH
    assert any('Degrading' in str(c) for c in logger.warning.call_args_list), logger.warning.call_args_list
    still_streamed = [p for p, r in scheduler._watches.items() if not r.polled]
    assert len(still_streamed) == DEGRADE_BATCH, '其余目录应当保留到下一轮'


class _StartupFakeObserver:
    instances = []
    order = []

    def __init__(self):
        self.start = mock.Mock(side_effect=lambda: _StartupFakeObserver.order.append('start'))
        self.stop = mock.Mock(side_effect=lambda: _StartupFakeObserver.order.append('stop'))
        self.join = mock.Mock(side_effect=lambda timeout=None: _StartupFakeObserver.order.append('join'))
        self.handler = None
        self.schedule = mock.Mock(side_effect=self._schedule)
        _StartupFakeObserver.instances.append(self)

    @classmethod
    def reset(cls):
        cls.instances = []
        cls.order = []

    def _schedule(self, handler, path, *, recursive=False):
        _StartupFakeObserver.order.append('schedule')
        self.handler = handler
        return mock.Mock(name=f'watch:{path}')


class _StartupDebounce:
    def __init__(self, *args, **kwargs):
        self.added = []

    def add(self, path):
        self.added.append(path)


class _StartupTracker:
    def __init__(self, *args, **kwargs):
        pass

    def wait_until_stable(self, path):
        return True


def _startup_core_patches(debounce):
    from src.config_file import Settings
    from src.schedulers import watcher as watcher_module

    _StartupFakeObserver.reset()
    patchers = [
        mock.patch('src.schedulers.watch_backend.Observer', _StartupFakeObserver),
        mock.patch.object(watcher_module, 'DebounceBuffer', return_value=debounce),
        mock.patch.object(watcher_module, 'FileStabilityTracker', _StartupTracker),
        mock.patch.object(watcher_module, 'load_settings', return_value=Settings()),
        mock.patch.object(watcher_module.signal, 'signal'),
    ]
    for patcher in patchers:
        patcher.start()
    return patchers


def _stop_patchers(patchers):
    for patcher in reversed(patchers):
        patcher.stop()


def test_core_starts_watcher_before_backlog_and_defers_until_drain(tmp_path):
    import threading

    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import WatcherScheduler

    debounce = _StartupDebounce()
    patchers = _startup_core_patches(debounce)
    scheduler = WatcherScheduler()
    scheduler._run_event_loop = mock.Mock()
    feed_entered = threading.Event()
    release_feed = threading.Event()
    errors = []

    def fake_feed(*args, **kwargs):
        feed_entered.set()
        assert release_feed.wait(5.0), 'test did not release the blocked backlog'
        handled = tmp_path / 'handled.mp4'
        handled.write_bytes(b'handled')
        scheduler._handler.record_startup_handled(str(handled))

    scheduler._feed_existing = mock.Mock(side_effect=fake_feed)

    def run_core():
        try:
            scheduler.core(folder=str(tmp_path), type='video', max_workers=1, cpu_limit=None)
        except BaseException as exc:  # noqa: BLE001 - surface worker failures in the test
            errors.append(exc)

    worker = threading.Thread(target=run_core, daemon=True)
    worker.start()
    try:
        assert feed_entered.wait(5.0), 'backlog never started'
        assert _StartupFakeObserver.order[:2] == ['schedule', 'start'], (
            'watcher must be scheduled and started before the startup backlog'
        )
        handler = _StartupFakeObserver.instances[0].handler
        handler.dispatch(FileCreatedEvent(str(tmp_path / 'handled.mp4')))
        handler.dispatch(FileCreatedEvent(str(tmp_path / 'fresh.mp4')))
        assert debounce.added == [], 'startup events must not enter debounce while backlog runs'
    finally:
        release_feed.set()
        worker.join(timeout=5.0)
        _stop_patchers(patchers)

    assert not worker.is_alive(), 'core did not finish after backlog release'
    assert not errors, errors
    assert debounce.added == [str(tmp_path / 'fresh.mp4')], 'drain must skip backlog-handled paths'
    scheduler._run_event_loop.assert_called_once()


def test_core_starts_multi_watcher_before_backlog(tmp_path):
    from src.schedulers.watcher import WatcherScheduler

    d1 = tmp_path / 'd1'
    d2 = tmp_path / 'd2'
    d1.mkdir()
    d2.mkdir()
    debounce = _StartupDebounce()
    patchers = _startup_core_patches(debounce)
    scheduler = WatcherScheduler()
    scheduler._run_event_loop = mock.Mock()
    feed_order = []

    def fake_feed(*args, **kwargs):
        feed_order.append((len(_StartupFakeObserver.order), list(_StartupFakeObserver.order), args[0]))

    scheduler._feed_existing = mock.Mock(side_effect=fake_feed)
    resolved = ([str(d1), str(d2)], [str(d1), str(d2)], None)
    try:
        with mock.patch.object(scheduler, '_resolve_watch_paths', return_value=resolved):
            scheduler.core(folder=str(d1), type='video', max_workers=1, cpu_limit=None)
    finally:
        _stop_patchers(patchers)

    assert _StartupFakeObserver.order[:3] == ['schedule', 'schedule', 'start']
    assert [call[2] for call in feed_order] == [str(d1), str(d2)]
    assert all(order[:3] == ['schedule', 'schedule', 'start'] for _, order, _ in feed_order)


def test_core_no_scan_existing_still_starts_watcher(tmp_path):
    from src.schedulers.watcher import WatcherScheduler

    debounce = _StartupDebounce()
    patchers = _startup_core_patches(debounce)
    scheduler = WatcherScheduler()
    scheduler._run_event_loop = mock.Mock()
    scheduler._feed_existing = mock.Mock()
    try:
        scheduler.core(folder=str(tmp_path), type='video', max_workers=1, cpu_limit=None, no_scan_existing=True)
    finally:
        _stop_patchers(patchers)

    scheduler._feed_existing.assert_not_called()
    assert _StartupFakeObserver.order[:2] == ['schedule', 'start']
    assert _StartupFakeObserver.instances[0].handler is not None
    scheduler._run_event_loop.assert_called_once()


def test_stop_during_backlog_does_not_drain_and_retires_observer(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import WatcherScheduler

    debounce = _StartupDebounce()
    patchers = _startup_core_patches(debounce)
    scheduler = WatcherScheduler()
    scheduler._run_event_loop = mock.Mock()

    def fake_feed(*args, **kwargs):
        scheduler._handler.dispatch(FileCreatedEvent(str(tmp_path / 'pending.mp4')))
        scheduler._stop_event.set()

    scheduler._feed_existing = mock.Mock(side_effect=fake_feed)
    try:
        scheduler.core(folder=str(tmp_path), type='video', max_workers=1, cpu_limit=None)
    finally:
        _stop_patchers(patchers)

    assert debounce.added == [], 'stop during backlog must not drain pending events'
    scheduler._run_event_loop.assert_not_called()
    observer = _StartupFakeObserver.instances[0]
    observer.stop.assert_called()
    observer.join.assert_called_once_with(timeout=5)
    assert scheduler.observer is None


def test_exception_during_backlog_retires_observer(tmp_path):
    from src.schedulers.watcher import WatcherScheduler

    debounce = _StartupDebounce()
    patchers = _startup_core_patches(debounce)
    scheduler = WatcherScheduler()
    scheduler._run_event_loop = mock.Mock()
    scheduler._feed_existing = mock.Mock(side_effect=RuntimeError('backlog failed'))
    try:
        with mock.patch('src.schedulers.watcher.logger'):
            try:
                scheduler.core(folder=str(tmp_path), type='video', max_workers=1, cpu_limit=None)
            except RuntimeError:
                pass
            else:
                raise AssertionError('backlog exception was swallowed')
    finally:
        _stop_patchers(patchers)

    observer = _StartupFakeObserver.instances[0]
    observer.stop.assert_called()
    observer.join.assert_called_once_with(timeout=5)
    assert scheduler.observer is None


def test_cancel_startup_deferral_discards_inflight_dispatch(tmp_path):
    import threading

    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import _WatchEventHandler

    entered = threading.Event()
    release = threading.Event()

    class BlockingTracker:
        def wait_until_stable(self, path):
            entered.set()
            assert release.wait(5.0), 'test did not release the blocked tracker'
            return True

    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, BlockingTracker())
    handler.begin_startup_deferral()
    worker = threading.Thread(
        target=handler.dispatch, args=(FileCreatedEvent(str(tmp_path / 'inflight.mp4')),), daemon=True
    )
    worker.start()
    try:
        assert entered.wait(5.0), 'dispatch never reached stability wait'
        handler.cancel_startup_deferral()
    finally:
        release.set()
        worker.join(timeout=5.0)

    assert not worker.is_alive()
    assert buffer.added == [], 'cancelled in-flight startup dispatch must not reach debounce'
    handler.dispatch(FileCreatedEvent(str(tmp_path / 'late.mp4')))
    assert buffer.added == [], 'dispatches arriving after cancellation must stay suppressed'


def test_inflight_startup_dispatch_overlapping_end_is_deduped(tmp_path):
    import threading

    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import _WatchEventHandler

    handled = tmp_path / 'handled.mp4'
    handled.write_bytes(b'handled')
    entered = threading.Event()
    release = threading.Event()

    class BlockingTracker:
        def wait_until_stable(self, path):
            entered.set()
            assert release.wait(5.0), 'test did not release the blocked tracker'
            return True

    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, BlockingTracker())
    handler.begin_startup_deferral()
    handler.record_startup_handled(str(handled))
    worker = threading.Thread(target=handler.dispatch, args=(FileCreatedEvent(str(handled)),), daemon=True)
    worker.start()
    try:
        assert entered.wait(5.0), 'dispatch never reached stability wait'
        handler.end_startup_deferral()
    finally:
        release.set()
        worker.join(timeout=5.0)

    assert not worker.is_alive()
    assert buffer.added == [], 'in-flight startup dispatch must still be skipped after deferral ends'


def test_late_startup_event_skips_unchanged_but_processes_modified(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import _WatchEventHandler

    path = tmp_path / 'media.mp4'
    path.write_bytes(b'one')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())

    handler.begin_startup_deferral()
    handler.record_startup_handled(str(path))
    handler.dispatch(FileCreatedEvent(str(path)))
    handler.end_startup_deferral()
    assert buffer.added == [], 'pending event for backlog-handled unchanged path must be skipped'

    handler.dispatch(FileCreatedEvent(str(path)))
    assert buffer.added == [], 'late queued event for unchanged path must be skipped'

    path.write_bytes(b'changed-content')
    handler.dispatch(FileCreatedEvent(str(path)))
    assert buffer.added == [str(path)], 'modified file after backlog must still be processed'


def test_feed_existing_does_not_record_unresolved_row_path(tmp_path):
    from types import SimpleNamespace

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    missing = tmp_path / 'missing.mp4'
    row = SimpleNamespace(path=str(missing), dirname=str(tmp_path), title='missing', md5='md5-missing')

    class FakeFolder:
        def __init__(self, *args, **kwargs):
            pass

        def scan_media(self):
            return []

        def compress_row_candidates(self):
            return [row]

        @staticmethod
        def run___(**kwargs):
            pass

    handler = mock.Mock()
    scheduler = WatcherScheduler()
    scheduler._handler = handler
    with (
        mock.patch.object(watcher_module, 'Folder', FakeFolder),
        mock.patch.object(scheduler, '_running_keys', return_value=set()),
    ):
        scheduler._feed_existing(str(tmp_path), 'video', 1)
    handler.record_startup_handled.assert_not_called()


def test_feed_existing_missing_row_stays_pending_when_file_appears_during_backlog(tmp_path):
    from types import SimpleNamespace

    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler, _WatchEventHandler

    late = tmp_path / 'late.mp4'
    row = SimpleNamespace(path=str(late), dirname=str(tmp_path), title='late', md5='md5-late')

    class FakeFolder:
        def __init__(self, *args, **kwargs):
            pass

        def scan_media(self):
            return []

        def compress_row_candidates(self):
            return [row]

        @staticmethod
        def run___(**kwargs):
            pass

    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    scheduler = WatcherScheduler()
    scheduler._handler = handler

    handler.begin_startup_deferral()
    with (
        mock.patch.object(watcher_module, 'Folder', FakeFolder),
        mock.patch.object(scheduler, '_running_keys', return_value=set()),
    ):
        scheduler._feed_existing(str(tmp_path), 'video', 1)
        late.write_bytes(b'late')
        handler.dispatch(FileCreatedEvent(str(late)))
        assert buffer.added == []
        handler.end_startup_deferral()

    assert buffer.added == [str(late)], 'missing row path created during backlog must not be treated as handled'


def test_startup_handled_vanished_file_stays_skipped_until_recreated(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import _WatchEventHandler

    path = tmp_path / 'moved.mp4'
    path.write_bytes(b'one')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())

    handler.begin_startup_deferral()
    handler.record_startup_handled(str(path))
    handler.dispatch(FileCreatedEvent(str(path)))
    path.unlink()
    handler.end_startup_deferral()
    assert buffer.added == [], 'vanished backlog-handled path must not reach debounce'

    handler.dispatch(FileCreatedEvent(str(path)))
    assert buffer.added == [], 'late event while tombstoned path is missing stays suppressed'

    path.write_bytes(b'different-content')
    handler.dispatch(FileCreatedEvent(str(path)))
    assert buffer.added == [str(path)], 'recreated path with a different fingerprint must process'


def test_startup_handled_recreated_same_mtime_size_still_processes(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import _WatchEventHandler

    path = tmp_path / 'media.mp4'
    path.write_bytes(b'one')
    original = path.stat()
    replacement = tmp_path / 'replacement.mp4'
    replacement.write_bytes(b'two')
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())

    handler.begin_startup_deferral()
    handler.record_startup_handled(str(path))
    handler.dispatch(FileCreatedEvent(str(path)))
    path.unlink()
    handler.end_startup_deferral()
    assert buffer.added == []

    # Same mtime/size but a new inode: replacement file is a different content identity.
    os.replace(replacement, path)
    assert path.stat().st_mtime_ns == original.st_mtime_ns
    assert path.stat().st_size == original.st_size
    handler.dispatch(FileCreatedEvent(str(path)))
    assert buffer.added == [str(path)], 'recreated same-mtime/size file with a new inode must process'


def test_startup_handled_expires_after_ttl(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import _WatchEventHandler

    path = tmp_path / 'media.mp4'
    path.write_bytes(b'one')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    clock = 1000.0

    with mock.patch.object(watcher_module.time, 'monotonic', side_effect=lambda: clock):
        handler.begin_startup_deferral()
        handler.record_startup_handled(str(path))
        handler.end_startup_deferral()
        clock += watcher_module.STARTUP_HANDLED_TTL_SECONDS - 1
        handler.dispatch(FileCreatedEvent(str(path)))
        assert buffer.added == [], 'late event inside grace window stays skipped'
        clock += 2
        handler.dispatch(FileCreatedEvent(str(path)))
        assert buffer.added == [str(path)], 'expired fingerprint entry must not suppress later events'


def test_ttl_does_not_expire_handled_paths_mid_drain(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import _WatchEventHandler

    path = tmp_path / 'media.mp4'
    path.write_bytes(b'one')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    clock = 1000.0
    advanced = False
    draining = False
    original_normalized = watcher_module._normalized_path

    def monotonic():
        return clock

    def normalized_advancing_clock(path_arg):
        nonlocal advanced, clock
        # Advance fake time inside the pending drain only, without global call counts.
        if draining and not advanced:
            clock += watcher_module.STARTUP_HANDLED_TTL_SECONDS + 1
            advanced = True
        return original_normalized(path_arg)

    handler.begin_startup_deferral()
    handler.record_startup_handled(str(path))
    with (
        mock.patch.object(watcher_module.time, 'monotonic', side_effect=monotonic),
        mock.patch.object(watcher_module, '_normalized_path', side_effect=normalized_advancing_clock),
    ):
        handler.dispatch(FileCreatedEvent(str(path)))
        draining = True
        handler.end_startup_deferral()
        draining = False
        assert advanced, 'pending drain must have advanced the fake clock past the TTL window'
        assert buffer.added == [], 'handled path must survive a drain longer than TTL'
        assert handler._startup_handled_expires_at == clock + watcher_module.STARTUP_HANDLED_TTL_SECONDS
        handler.dispatch(FileCreatedEvent(str(path)))
        assert buffer.added == [], 'deadline starts after drain, so the path stays suppressed'
        clock = handler._startup_handled_expires_at + 1
        handler.dispatch(FileCreatedEvent(str(path)))
        assert buffer.added == [str(path)], 'TTL starts after drain and expires later'


def test_record_startup_handled_inactive_skips_filesystem_work(tmp_path):
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import _WatchEventHandler

    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    with (
        mock.patch.object(watcher_module, '_normalized_path') as normalized,
        mock.patch.object(handler, '_fingerprint') as fingerprint,
    ):
        handler.record_startup_handled(str(tmp_path / 'media.mp4'))
    normalized.assert_not_called()
    fingerprint.assert_not_called()
    assert handler._startup_handled == {}


def test_record_startup_handled_evicts_oldest_at_capacity(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import _WatchEventHandler

    paths = []
    for i in range(3):
        p = tmp_path / f'f{i}.mp4'
        p.write_bytes(b'x')
        paths.append(p)
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())

    with mock.patch.object(watcher_module, 'STARTUP_HANDLED_MAX', 2):
        handler.begin_startup_deferral()
        for p in paths:
            handler.record_startup_handled(str(p))
    assert len(handler._startup_handled) == 2
    assert os.path.realpath(str(paths[0])) not in handler._startup_handled
    assert os.path.realpath(str(paths[2])) in handler._startup_handled
    handler.end_startup_deferral()
    handler.dispatch(FileCreatedEvent(str(paths[0])))
    assert buffer.added == [str(paths[0])], 'evicted oldest path must no longer be treated as handled'


def test_restarted_startup_deferral_invalidates_inflight_dispatch(tmp_path):
    import threading

    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import _WatchEventHandler

    entered = threading.Event()
    release = threading.Event()

    class BlockingTracker:
        def wait_until_stable(self, path):
            entered.set()
            assert release.wait(5.0), 'test did not release the blocked tracker'
            return True

    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, BlockingTracker())
    handler.begin_startup_deferral()
    worker = threading.Thread(
        target=handler.dispatch, args=(FileCreatedEvent(str(tmp_path / 'inflight.mp4')),), daemon=True
    )
    worker.start()
    try:
        assert entered.wait(5.0), 'dispatch never reached stability wait'
        handler.begin_startup_deferral()
    finally:
        release.set()
        worker.join(timeout=5.0)

    assert not worker.is_alive()
    handler.end_startup_deferral()
    assert buffer.added == [], 'stale-generation dispatch must be dropped, not queued as pending'


def test_feed_existing_records_scanned_and_scheduled_paths(tmp_path):
    from types import SimpleNamespace

    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler, _WatchEventHandler

    scanned_path = tmp_path / 'scanned.mp4'
    row_path = tmp_path / 'scheduled.mp4'
    scanned_path.write_bytes(b'scanned')
    row_path.write_bytes(b'scheduled')
    row = SimpleNamespace(path=str(row_path), dirname=str(tmp_path), title='scheduled', md5='md5-scheduled')

    class FakeFolder:
        def __init__(self, *args, **kwargs):
            pass

        def scan_media(self):
            return iter([SimpleNamespace(path=str(scanned_path))])

        def compress_row_candidates(self):
            return [row]

        @staticmethod
        def run___(**kwargs):
            pass

    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    scheduler = WatcherScheduler()
    scheduler._handler = handler
    handler.begin_startup_deferral()
    with (
        mock.patch.object(watcher_module, 'Folder', FakeFolder),
        mock.patch.object(watcher_module, 'make_media', return_value=SimpleNamespace(path=str(row_path))),
        mock.patch.object(scheduler, '_running_keys', return_value=set()),
    ):
        scheduler._feed_existing(str(tmp_path), 'video', 1)

    handled = {os.path.realpath(p) for p in handler._startup_handled}
    assert handled == {os.path.realpath(str(scanned_path)), os.path.realpath(str(row_path))}
    handler.dispatch(FileCreatedEvent(str(scanned_path)))
    handler.dispatch(FileCreatedEvent(str(row_path)))
    handler.end_startup_deferral()
    assert buffer.added == []


def test_feed_configured_path_records_handled_and_dedupes_racing_events(tmp_path):
    from types import SimpleNamespace

    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler, _WatchEventHandler

    feed_dir = tmp_path / 'feed'
    feed_dir.mkdir()
    other_dir = tmp_path / 'other'
    other_dir.mkdir()
    scanned_path = feed_dir / 'scanned.mp4'
    row_path = feed_dir / 'row.mp4'
    other_path = other_dir / 'other.mp4'
    new_path = feed_dir / 'created-during-feed.mp4'
    scanned_path.write_bytes(b'scanned')
    row_path.write_bytes(b'row')
    other_path.write_bytes(b'other')
    row = SimpleNamespace(path=str(row_path), dirname=str(feed_dir), title='row', md5='md5-row')
    forwarded_during_feed = []

    class FakeFolder:
        def __init__(self, *args, **kwargs):
            pass

        def scan_media(self):
            return iter([SimpleNamespace(path=str(scanned_path))])

        def compress_row_candidates(self):
            new_path.write_bytes(b'new')
            handler.dispatch(FileCreatedEvent(str(other_path)))
            forwarded_during_feed.append(list(buffer.added))
            return [row]

        @staticmethod
        def run___(**kwargs):
            pass

    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    scheduler = WatcherScheduler()
    scheduler._handler = handler
    with (
        mock.patch.object(watcher_module, 'Folder', FakeFolder),
        mock.patch.object(watcher_module, 'make_media', return_value=SimpleNamespace(path=str(row_path))),
        mock.patch.object(scheduler, '_running_keys', return_value=set()),
    ):
        scheduler._feed_configured_path(str(feed_dir))

    assert forwarded_during_feed == [[str(other_path)]], 'events outside the active feed root must not be deferred'
    handled = {os.path.realpath(p) for p in handler._startup_handled}
    assert handled == {os.path.realpath(str(scanned_path)), os.path.realpath(str(row_path))}
    assert handler._startup_handled_expires_at is not None

    handler.dispatch(FileCreatedEvent(str(scanned_path)))
    handler.dispatch(FileCreatedEvent(str(row_path)))
    assert buffer.added == [str(other_path)], 'unchanged scanned/scheduled paths must be deduped after feed'

    handler.dispatch(FileCreatedEvent(str(new_path)))
    assert buffer.added[-1] == str(new_path), 'file created during feed but never recorded must process'

    scanned_path.write_bytes(b'changed-content')
    handler.dispatch(FileCreatedEvent(str(scanned_path)))
    assert buffer.added[-1] == str(scanned_path), 'changed file after feed must process'

    row_path.unlink()
    handler.dispatch(FileCreatedEvent(str(row_path)))
    assert str(row_path) not in buffer.added, 'vanished recorded path must stay skipped'
    row_path.write_bytes(b'recreated')
    handler.dispatch(FileCreatedEvent(str(row_path)))
    assert buffer.added[-1] == str(row_path), 'recreated path with a new fingerprint must process'


def test_feed_tracking_ttl_skips_delayed_event_and_expires(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import _WatchEventHandler

    path = tmp_path / 'media.mp4'
    path.write_bytes(b'one')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    clock = 1000.0

    with mock.patch.object(watcher_module.time, 'monotonic', side_effect=lambda: clock):
        handler.begin_feed_tracking()
        handler.record_startup_handled(str(path))
        handler.end_feed_tracking()
        assert handler._startup_handled_expires_at == clock + watcher_module.STARTUP_HANDLED_TTL_SECONDS
        clock += watcher_module.STARTUP_HANDLED_TTL_SECONDS - 1
        handler.dispatch(FileCreatedEvent(str(path)))
        assert buffer.added == [], 'delayed event inside feed TTL stays skipped'
        clock += 2
        handler.dispatch(FileCreatedEvent(str(path)))
        assert buffer.added == [str(path)], 'expired feed fingerprint must not suppress later events'


def test_feed_tracking_does_not_clobber_startup_deferral_or_restart_after_cancel(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import _WatchEventHandler

    handled = tmp_path / 'handled.mp4'
    handled.write_bytes(b'handled')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    clock = 1000.0

    with mock.patch.object(watcher_module.time, 'monotonic', side_effect=lambda: clock):
        handler.begin_startup_deferral()
        generation = handler._startup_generation
        handler.record_startup_handled(str(handled))
        handler.begin_feed_tracking()
        handler.end_feed_tracking()
        assert handler._startup_generation == generation
        assert handler._startup_handled_expires_at is None, 'feed end must not start TTL during startup deferral'
        assert os.path.realpath(str(handled)) in handler._startup_handled
        handler.end_startup_deferral()
        assert handler._startup_handled_expires_at == clock + watcher_module.STARTUP_HANDLED_TTL_SECONDS
        handler.dispatch(FileCreatedEvent(str(handled)))
        assert buffer.added == []

        handler.cancel_startup_deferral()
        handler.begin_feed_tracking()
        handler.record_startup_handled(str(handled))
        handler.end_feed_tracking()
        assert handler._startup_handled == {}, 'recording must stay disabled while cancelled'
        handler.dispatch(FileCreatedEvent(str(handled)))
        assert buffer.added == [], 'cancelled handler must stay suppressed'


def test_feed_tracking_begin_suspends_deadline_and_end_arms_fresh_ttl(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import _WatchEventHandler

    old_path = tmp_path / 'old.mp4'
    new_path = tmp_path / 'new.mp4'
    old_path.write_bytes(b'old')
    new_path.write_bytes(b'new')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    clock = [1000.0]
    ttl = watcher_module.STARTUP_HANDLED_TTL_SECONDS

    with mock.patch.object(watcher_module.time, 'monotonic', side_effect=lambda: clock[0]):
        handler.begin_feed_tracking()
        handler.record_startup_handled(str(old_path))
        handler.end_feed_tracking()
        assert handler._startup_handled_expires_at == 1000.0 + ttl

        # 第二次 feed 在旧 deadline 之前开始: deadline 挂起但不能丢旧记录
        clock[0] = 1250.0
        handler.begin_feed_tracking()
        assert handler._startup_handled_expires_at is None
        handler.record_startup_handled(str(new_path))
        # 跨过旧 deadline: 旧 deadline 已挂起, 不能把当前 feed 记录清掉
        clock[0] = 1350.0
        handler.end_feed_tracking()
        assert handler._startup_handled_expires_at == 1350.0 + ttl
        expected = {os.path.realpath(str(old_path)), os.path.realpath(str(new_path))}
        assert set(handler._startup_handled) == expected

        handler.dispatch(FileCreatedEvent(str(new_path)))
        assert buffer.added == [], 'delayed event for new feed record stays skipped'

        # 真正过期的旧记录在下次 feed 开始时清掉, 空表不设 deadline
        clock[0] = 2000.0
        handler.begin_feed_tracking()
        assert handler._startup_handled == {}
        assert handler._startup_handled_expires_at is None
        handler.end_feed_tracking()
        assert handler._startup_handled_expires_at is None


def test_nested_feed_tracking_only_arms_ttl_when_outermost_ends(tmp_path):
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import _WatchEventHandler

    path = tmp_path / 'nested.mp4'
    path.write_bytes(b'nested')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    clock = [1000.0]

    with mock.patch.object(watcher_module.time, 'monotonic', side_effect=lambda: clock[0]):
        handler.begin_feed_tracking()
        handler.begin_feed_tracking()
        handler.record_startup_handled(str(path))
        handler.end_feed_tracking()
        assert handler._startup_handled_expires_at is None
        handler.end_feed_tracking()
        assert handler._startup_handled_expires_at == 1000.0 + watcher_module.STARTUP_HANDLED_TTL_SECONDS


def test_startup_event_suppressed_rechecks_after_first_miss(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import _WatchEventHandler

    path = tmp_path / 'race.mp4'
    path.write_bytes(b'race')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    fingerprint = _WatchEventHandler._fingerprint(str(path))

    class RacingHandled(dict):
        def get(self, key, default=None):
            value = super().get(key, default)
            if value is None and key not in self:
                # 模拟第一次锁内查无记录后, 并发 feed 在第二次锁内复查前记入该路径
                self[key] = fingerprint
            return value

    handler._startup_handled = RacingHandled()
    handler.dispatch(FileCreatedEvent(str(path)))
    assert buffer.added == [], 'concurrent feed record discovered on second locked lookup must suppress'


def test_startup_event_suppressed_recheck_compares_fingerprint_and_pops_stale(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import _WatchEventHandler

    path = tmp_path / 'stale-race.mp4'
    path.write_bytes(b'one')
    stale_fingerprint = _WatchEventHandler._fingerprint(str(path))
    path.write_bytes(b'changed-content')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    normalized = os.path.realpath(str(path))

    class RacingStaleHandled(dict):
        def get(self, key, default=None):
            value = super().get(key, default)
            if value is None and key not in self:
                # 模拟第一次查无记录后, 并发 feed 记下变更前的旧指纹
                self[key] = stale_fingerprint
            return value

    handler._startup_handled = RacingStaleHandled()
    handler.dispatch(FileCreatedEvent(str(path)))
    assert buffer.added == [str(path)], 'concurrent stale record must not suppress a changed file'
    assert normalized not in handler._startup_handled, 'stale record must be popped when fingerprint differs'


def test_late_feed_defers_existing_file_event_during_scan_until_skipped(tmp_path):
    from types import SimpleNamespace

    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler, _WatchEventHandler

    scanned_path = tmp_path / 'scanned.mp4'
    scanned_path.write_bytes(b'scanned')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    scheduler = WatcherScheduler()
    scheduler._handler = handler
    during_scan = []

    class FakeFolder:
        def __init__(self, *args, **kwargs):
            pass

        def scan_media(self):
            handler.dispatch(FileCreatedEvent(str(scanned_path)))
            during_scan.append(list(buffer.added))
            return iter([SimpleNamespace(path=str(scanned_path))])

        def compress_row_candidates(self):
            return []

        @staticmethod
        def run___(**kwargs):
            pass

    with mock.patch.object(watcher_module, 'Folder', FakeFolder):
        scheduler._feed_configured_path(str(tmp_path))

    assert during_scan == [[]], 'event during scan must be deferred while its feed root is active'
    assert buffer.added == [], 'scanned file recorded after the event must be skipped when feed ends'


def test_late_feed_defers_and_processes_new_file_event_created_during_scan(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler, _WatchEventHandler

    new_path = tmp_path / 'new.mp4'
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    scheduler = WatcherScheduler()
    scheduler._handler = handler
    during_scan = []

    class FakeFolder:
        def __init__(self, *args, **kwargs):
            pass

        def scan_media(self):
            new_path.write_bytes(b'new')
            handler.dispatch(FileCreatedEvent(str(new_path)))
            during_scan.append(list(buffer.added))
            return []

        def compress_row_candidates(self):
            return []

        @staticmethod
        def run___(**kwargs):
            pass

    with mock.patch.object(watcher_module, 'Folder', FakeFolder):
        scheduler._feed_configured_path(str(tmp_path))

    assert during_scan == [[]], 'new file event during scan must be deferred'
    assert buffer.added == [str(new_path)], 'new file created during scan must process after feed drains'


def test_late_feed_forwards_event_for_other_watched_directory(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler, _WatchEventHandler

    feed_dir = tmp_path / 'feed'
    feed_dir.mkdir()
    other_path = tmp_path / 'other' / 'other.mp4'
    other_path.parent.mkdir()
    other_path.write_bytes(b'other')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    scheduler = WatcherScheduler()
    scheduler._handler = handler
    during_scan = []

    class FakeFolder:
        def __init__(self, *args, **kwargs):
            pass

        def scan_media(self):
            handler.dispatch(FileCreatedEvent(str(other_path)))
            during_scan.append(list(buffer.added))
            return []

        def compress_row_candidates(self):
            return []

        @staticmethod
        def run___(**kwargs):
            pass

    with mock.patch.object(watcher_module, 'Folder', FakeFolder):
        scheduler._feed_configured_path(str(feed_dir))

    assert during_scan == [[str(other_path)]], 'event outside the active feed root must not be deferred'
    assert buffer.added == [str(other_path)]


def test_late_feed_exception_still_drains_deferred_new_files(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler, _WatchEventHandler

    new_path = tmp_path / 'new.mp4'
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    scheduler = WatcherScheduler()
    scheduler._handler = handler

    class FakeFolder:
        def __init__(self, *args, **kwargs):
            pass

        def scan_media(self):
            new_path.write_bytes(b'new')
            handler.dispatch(FileCreatedEvent(str(new_path)))
            raise RuntimeError('scan failed')

        def compress_row_candidates(self):
            return []

    with mock.patch.object(watcher_module, 'Folder', FakeFolder), mock.patch.object(watcher_module.logger, 'exception'):
        scheduler._feed_configured_path(str(tmp_path))

    assert buffer.added == [str(new_path)], 'feed exception must still drain deferred new files in finally'


def test_cancel_feed_tracking_drops_deferred_events(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import _WatchEventHandler

    path = tmp_path / 'pending.mp4'
    path.write_bytes(b'pending')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())

    handler.begin_feed_tracking(str(tmp_path))
    handler.dispatch(FileCreatedEvent(str(path)))
    assert buffer.added == []
    handler.cancel_startup_deferral()
    handler.end_feed_tracking()
    assert buffer.added == [], 'cancelled feed must drop deferred events safely'


def test_feed_ttl_does_not_expire_handled_paths_mid_drain(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import _WatchEventHandler

    root = tmp_path / 'feed'
    root.mkdir()
    handled = root / 'handled.mp4'
    modified = root / 'modified.mp4'
    new_path = root / 'new.mp4'
    handled.write_bytes(b'handled')
    modified.write_bytes(b'old')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    clock = [1000.0]
    advanced = False
    draining = False
    deadline_during_drain = []
    original_normalized = watcher_module._normalized_path

    def normalized_advancing_clock(path_arg):
        nonlocal advanced
        if draining and not advanced:
            deadline_during_drain.append(handler._startup_handled_expires_at)
            clock[0] += watcher_module.STARTUP_HANDLED_TTL_SECONDS + 1
            advanced = True
        return original_normalized(path_arg)

    with (
        mock.patch.object(watcher_module.time, 'monotonic', side_effect=lambda: clock[0]),
        mock.patch.object(watcher_module, '_normalized_path', side_effect=normalized_advancing_clock),
    ):
        handler.begin_feed_tracking(str(root))
        handler.record_startup_handled(str(handled))
        handler.record_startup_handled(str(modified))
        modified.write_bytes(b'changed')
        handler.dispatch(FileCreatedEvent(str(handled)))
        handler.dispatch(FileCreatedEvent(str(modified)))
        handler.dispatch(FileCreatedEvent(str(new_path)))
        assert buffer.added == []
        draining = True
        handler.end_feed_tracking()
        draining = False
        assert advanced, 'feed-pending drain must have advanced the fake clock past the TTL window'
        assert deadline_during_drain == [None], 'feed drain must not arm TTL before draining pending events'
        assert buffer.added == [str(modified), str(new_path)], (
            'unchanged handled path stays skipped while modified/new paths forward'
        )
        assert handler._startup_handled_expires_at == clock[0] + watcher_module.STARTUP_HANDLED_TTL_SECONDS
        handler.dispatch(FileCreatedEvent(str(handled)))
        assert buffer.added == [str(modified), str(new_path)], (
            'deadline starts after drain, so handled path stays skipped'
        )
        clock[0] = handler._startup_handled_expires_at + 1
        handler.dispatch(FileCreatedEvent(str(handled)))
        assert buffer.added[-1] == str(handled), 'TTL starts after drain and expires later'


def test_batch_late_feed_defers_sibling_event_until_whole_batch_drains(tmp_path):
    from types import SimpleNamespace

    from watchdog.events import FileCreatedEvent

    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler, _WatchEventHandler

    dir_a = tmp_path / 'a'
    dir_b = tmp_path / 'b'
    dir_out = tmp_path / 'out'
    for directory in (dir_a, dir_b, dir_out):
        directory.mkdir()
    existing_b = dir_b / 'existing.mp4'
    existing_b.write_bytes(b'existing')
    new_b = dir_b / 'new.mp4'
    outside = dir_out / 'outside.mp4'
    outside.write_bytes(b'outside')
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())
    scheduler = WatcherScheduler()
    scheduler._handler = handler
    during_scan_a = []

    class FakeFolder:
        def __init__(self, path, *args, **kwargs):
            self.path = path

        def scan_media(self):
            if os.path.realpath(self.path) == os.path.realpath(str(dir_a)):
                new_b.write_bytes(b'new')
                handler.dispatch(FileCreatedEvent(str(existing_b)))
                handler.dispatch(FileCreatedEvent(str(new_b)))
                handler.dispatch(FileCreatedEvent(str(outside)))
                during_scan_a.append(list(buffer.added))
                return []
            return iter([SimpleNamespace(path=str(existing_b))])

        def compress_row_candidates(self):
            return []

        @staticmethod
        def run___(**kwargs):
            pass

    class Resolver:
        def media_type_for(self, path, fallback):
            return fallback

        def duplicate_md5_for(self, path):
            return 'skip'

    scheduler._resolver = Resolver()
    with mock.patch.object(watcher_module, 'Folder', FakeFolder):
        scheduler._feed_configured_paths([str(dir_a), str(dir_b)])

    assert during_scan_a == [[str(outside)]], 'sibling B events must be deferred; outside-watched events stay immediate'
    assert buffer.added == [str(outside), str(new_b)], (
        'existing B event skipped after B feed records it; genuinely new B event forwarded once'
    )


def test_feed_tracking_matches_symlinked_root_and_leaf(tmp_path):
    from watchdog.events import FileCreatedEvent

    from src.schedulers.watcher import _WatchEventHandler

    real_root = tmp_path / 'real_root'
    real_root.mkdir()
    link_root = tmp_path / 'link_root'
    os.symlink(real_root, link_root, target_is_directory=True)
    leaf_target = tmp_path / 'leaf_target.mp4'
    leaf_target.write_bytes(b'leaf')
    leaf_link = link_root / 'leaf.mp4'
    os.symlink(leaf_target, leaf_link)
    new_target = tmp_path / 'new_target.mp4'
    new_target.write_bytes(b'new')
    new_link = link_root / 'new.mp4'
    os.symlink(new_target, new_link)
    buffer = _StartupDebounce()
    handler = _WatchEventHandler(buffer, _StartupTracker())

    handler.begin_feed_tracking(str(link_root))
    handler.record_startup_handled(str(leaf_link))
    handler.dispatch(FileCreatedEvent(str(leaf_link)))
    handler.dispatch(FileCreatedEvent(str(new_link)))
    assert buffer.added == [], 'symlinked leaf events under a symlinked root must be deferred'
    handler.end_feed_tracking()
    assert buffer.added == [str(new_link)], 'recorded symlink leaf skipped, genuinely new symlink leaf forwarded'
