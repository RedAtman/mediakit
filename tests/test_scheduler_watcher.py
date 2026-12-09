import os
from pathlib import Path
import signal
import time
from unittest import TestCase, mock

from src.config_file import Settings
from src.file.pid import daemon_pid_path
from utils import exceptions


class TestWatcherScheduler(TestCase):
    def setUp(self):
        self.patchers = [
            mock.patch('src.schedulers.watcher.Observer'),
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
        self.assertTrue(hasattr(s, '_path_to_watch'))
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

    def test_observer_restart_on_death(self):
        scheduler = self.scheduler
        scheduler._setup_observer = mock.Mock()
        scheduler._feed_existing = mock.Mock()
        mock_obs = mock.Mock()
        mock_obs.is_alive.side_effect = [False, True]
        mock_obs.start = mock.Mock()
        scheduler.observer = mock_obs
        scheduler._stop_event = mock.Mock()
        scheduler._stop_event.is_set.side_effect = [False, False, True]
        with mock.patch('logging.Logger.warning'):
            scheduler._run_event_loop()
        self.assertEqual(mock_obs.start.call_count, 1)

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
            scheduler._watched_paths = {'/tmp/reload-cfg/a'}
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

        def folder_factory(dirname, media_type='video'):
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

        def media_cls(path):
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
        scheduler._watched_paths = {'/existing'}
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
        scheduler._watched_paths = {'/olddir', '/keepdir'}
        scheduler.observer = mock.Mock()
        mock_watch_old = mock.Mock()
        mock_watch_keep = mock.Mock()
        scheduler._path_to_watch = {'/olddir': mock_watch_old, '/keepdir': mock_watch_keep}

        with mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0):
            with mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True):
                with mock.patch('src.schedulers.watcher.parse_folder_file', return_value=['/keepdir']):
                    with mock.patch('src.schedulers.watcher.os.path.isdir', side_effect=lambda p: True):
                        scheduler._check_config_file_changes()

        scheduler.observer.unschedule.assert_called_once_with(mock_watch_old)
        self.assertEqual(scheduler._watched_paths, {'/keepdir'})
        self.assertNotIn('/olddir', scheduler._path_to_watch)

    def test_check_config_changes_both_add_and_remove(self):
        scheduler = self.scheduler
        scheduler._config_filepath = '/tmp/fake_folder.sh'
        scheduler._config_mtime = 100.0
        scheduler._watched_paths = {'/removeme', '/keep'}
        scheduler._path_to_watch = {'/removeme': mock.Mock(), '/keep': mock.Mock()}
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
        scheduler._watched_paths = {'/dir'}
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
        scheduler._watched_paths = {'/dir'}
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
        scheduler._watched_paths = {'/dir'}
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
        scheduler._watched_paths = set()
        scheduler._path_to_watch = {}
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
        scheduler._watched_paths = set()
        scheduler._path_to_watch = {}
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
        self.assertEqual(scheduler._watched_paths, {'/now_valid'})
        self.assertEqual(scheduler._config_mtime, 200.0)


class TestWatcherMultiFolder(TestCase):
    def setUp(self):
        self.patchers = [
            mock.patch('src.schedulers.watcher.Observer'),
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
        s._setup_observer.assert_called_once_with('/tmp/media', False, 'video', 2)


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
            mock.patch('src.schedulers.watcher.Observer'),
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
        self.assertNotIn('/tmp/dir1', s._path_to_watch)
        self.assertIn('/tmp/dir2', s._path_to_watch)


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


class _FakeEmitter:
    def __init__(self, alive: bool):
        self._alive = alive

    def is_alive(self):
        return self._alive


def _fake_watch(path: str, recursive: bool = False):
    return mock.Mock(path=path, is_recursive=recursive)


def _observer_with_a_dead_stream(path: str):
    """假 observer: 里面那个目录的 FSEvents 流已经死了.

    unschedule 像真的 watchdog 一样对不存在的 watch 抛 KeyError —— 对错的 observer
    调 unschedule 正是这里要落住的那个 bug.
    """
    observer = mock.MagicMock()
    observer._emitter_for_watch = {}
    dead_watch = _fake_watch(path)
    observer._emitter_for_watch[dead_watch] = _FakeEmitter(False)

    def _unschedule(watch):
        if watch not in observer._emitter_for_watch:
            raise KeyError(watch)
        del observer._emitter_for_watch[watch]

    observer.unschedule.side_effect = _unschedule
    return observer, dead_watch


def test_a_dead_fsevents_stream_is_rescheduled_and_named():
    """实测 233 个目录里死了 2 个流: watchdog 的报错不带路径, 目录就静默不被监视."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler._EMITTER_SETTLE_SECONDS = 0.0
    observer, dead_watch = _observer_with_a_dead_stream('/tmp/a')
    scheduler.observer = observer
    scheduler._path_to_watch = {'/tmp/a': dead_watch}

    def _schedule(handler, path, recursive=False):
        watch = _fake_watch(path, recursive)
        observer._emitter_for_watch[watch] = _FakeEmitter(True)  # 重排成功
        return watch

    observer.schedule.side_effect = _schedule

    with (
        mock.patch.object(watcher_module, 'PollingObserver') as polling_cls,
        mock.patch('src.schedulers.watcher.logger') as logger,
    ):
        scheduler._recover_unwatched(mock.Mock())

    observer.unschedule.assert_called_once_with(dead_watch)
    # 必须是**新**的 watch: 仍拿着旧的 dead_watch 就等于根本没有重排
    assert scheduler._path_to_watch['/tmp/a'] is not dead_watch
    assert observer.schedule.call_count == 1
    polling_cls.assert_not_called()
    assert any('/tmp/a' in str(call) for call in logger.warning.call_args_list), logger.warning.call_args_list


def test_a_stream_that_stays_dead_falls_back_to_polling():
    """重排也救不回来时覆盖率优先: 这几个目录改用轮询, 而不是静默不被监视."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler._EMITTER_SETTLE_SECONDS = 0.0
    observer, dead_watch = _observer_with_a_dead_stream('/tmp/a')
    scheduler.observer = observer
    scheduler._path_to_watch = {'/tmp/a': dead_watch}

    def _schedule(handler, path, recursive=False):
        watch = _fake_watch(path, recursive)
        observer._emitter_for_watch[watch] = _FakeEmitter(False)  # 还是死
        return watch

    observer.schedule.side_effect = _schedule
    handler = mock.Mock()

    with (
        mock.patch.object(watcher_module, 'PollingObserver') as polling_cls,
        mock.patch('src.schedulers.watcher.logger') as logger,
    ):
        scheduler._recover_unwatched(handler)

    polling_cls.return_value.schedule.assert_called_once_with(handler, '/tmp/a', recursive=False)
    polling_cls.return_value.start.assert_called_once()
    assert scheduler.fallback_observer is polling_cls.return_value
    # 归属要记下来: 卸载时靠它选对 observer (否则要么静默失效, 要么 KeyError 带走事件循环)
    assert '/tmp/a' in scheduler._fallback_paths
    assert scheduler._path_to_watch['/tmp/a'] is polling_cls.return_value.schedule.return_value
    assert any('have no FSEvents stream' in str(c) for c in logger.error.call_args_list), logger.error.call_args_list


def test_removing_a_fallback_path_unschedules_the_polling_observer():
    """兜底路径的 watch 不属 self.observer: 卸载时调错 observer 就是静默不生效 + KeyError."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler._EMITTER_SETTLE_SECONDS = 0.0
    observer, dead_watch = _observer_with_a_dead_stream('/tmp/a')
    scheduler.observer = observer
    scheduler._path_to_watch = {'/tmp/a': dead_watch}

    def _still_dead(handler, path, recursive=False):
        watch = _fake_watch(path, recursive)
        observer._emitter_for_watch[watch] = _FakeEmitter(False)  # 重排也死 -> 走兜底
        return watch

    observer.schedule.side_effect = _still_dead

    with (
        mock.patch.object(watcher_module, 'PollingObserver') as polling_cls,
        mock.patch('src.schedulers.watcher.logger'),
    ):
        scheduler._recover_unwatched(mock.Mock())
    polling_watch = scheduler._path_to_watch['/tmp/a']
    assert '/tmp/a' in scheduler._fallback_paths

    observer.unschedule.reset_mock()  # 忽略重排那一次
    scheduler._unschedule('/tmp/a')

    polling_cls.return_value.unschedule.assert_called_once_with(polling_watch)
    # 不能先去试主 observer: 真 watchdog 按 (path, recursive) 等比 watch, 同一个目录的死
    # watch 还在那里, 会静默把错误的 emitter 摘掉
    observer.unschedule.assert_not_called()
    assert '/tmp/a' not in scheduler._fallback_paths
    assert '/tmp/a' not in scheduler._path_to_watch


def test_the_settle_wait_is_what_makes_the_detection_possible():
    """刚起的线程 is_alive() 还是 True: 不等创建落定就看, 永远查不到死掉的流."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    observer = mock.MagicMock()
    observer._emitter_for_watch = {}  # 没有死流 -> 提前返回, 但等待必须已经发生
    scheduler.observer = observer

    with mock.patch.object(watcher_module, 'time') as fake_time:
        scheduler._recover_unwatched(mock.Mock())

    fake_time.sleep.assert_called_once_with(2.0)


def test_polling_uses_the_documented_interval_and_stops_a_replaced_fallback():
    """轮询间隔是 5s (与 calm_period 对齐), 且丢弃兜底 observer 时要连线程一起收."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    with mock.patch.object(watcher_module, 'PollingObserver') as polling_cls:
        scheduler._poll_instead({'/tmp/a': False}, mock.Mock())
    polling_cls.assert_called_once_with(timeout=5.0)

    old, scheduler.fallback_observer = scheduler.fallback_observer, None
    scheduler.fallback_observer = old
    scheduler._fallback_paths = {'/tmp/a': False}
    scheduler.observer = mock.Mock()
    scheduler._retire_observer()
    assert scheduler._fallback_paths == {}


def test_one_unpollable_folder_does_not_stop_the_others():
    """单个目录挂不上 (权限/被删) 时, 其余目录必须照常进入轮询."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    polling = mock.MagicMock()

    def _schedule(handler, path, recursive=False):
        if path == '/tmp/bad':
            raise OSError('permission denied')
        return _fake_watch(path, recursive)

    polling.schedule.side_effect = _schedule
    with mock.patch.object(watcher_module, 'PollingObserver', return_value=polling):
        polled = scheduler._poll_instead({'/tmp/bad': False, '/tmp/good': True}, mock.Mock())

    assert polled == ['/tmp/good']
    assert scheduler._fallback_paths == {'/tmp/good': True}


def test_a_dead_polling_worker_for_one_folder_is_rescheduled():
    """PollingEmitter 遇到一次快照 OSError 会自己 stop(), 而 observer 线程还活着 ——
    不单独查每个目录的话, 那个目录就再次变成静默无人监视."""
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    dead_watch = _fake_watch('/tmp/a')
    fallback = mock.MagicMock()
    fallback._emitter_for_watch = {dead_watch: _FakeEmitter(False)}
    fallback.unschedule.side_effect = lambda w: fallback._emitter_for_watch.pop(w)

    def _schedule(handler, path, recursive=False):
        watch = _fake_watch(path, recursive)
        fallback._emitter_for_watch[watch] = _FakeEmitter(True)
        return watch

    fallback.schedule.side_effect = _schedule
    scheduler.fallback_observer = fallback
    scheduler._path_to_watch = {'/tmp/a': dead_watch}
    scheduler._fallback_paths = {'/tmp/a': False}

    with mock.patch('src.schedulers.watcher.logger') as logger:
        scheduler._recover_pollers(mock.Mock())

    fallback.schedule.assert_called_once_with(mock.ANY, '/tmp/a', recursive=False)
    assert scheduler._fallback_paths == {'/tmp/a': False}
    assert any('Polling stopped for' in str(c) for c in logger.warning.call_args_list), logger.warning.call_args_list


def test_the_event_loop_rebuilds_a_dead_fallback_and_checks_its_workers():
    """循环里两个分支都要在: 整个 observer 死了要重建, 活着的也要查下面的轮询线程."""
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler.observer = mock.Mock()
    scheduler.observer.is_alive.return_value = True
    scheduler.fallback_observer = mock.Mock()
    scheduler.fallback_observer.is_alive.return_value = False

    with (
        mock.patch.object(scheduler, '_rebuild_fallback') as rebuild,
        mock.patch.object(scheduler, '_recover_pollers') as pollers,
        mock.patch.object(scheduler, '_check_config_file_changes'),
        mock.patch.object(scheduler._stop_event, 'is_set', side_effect=[False, True]),
        mock.patch('src.schedulers.watcher.time.sleep'),
    ):
        scheduler._run_event_loop()

    rebuild.assert_called_once()
    pollers.assert_not_called()


def test_the_event_loop_checks_polling_workers_while_the_fallback_is_alive():
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler.observer = mock.Mock()
    scheduler.observer.is_alive.return_value = True
    scheduler.fallback_observer = mock.Mock()
    scheduler.fallback_observer.is_alive.return_value = True

    with (
        mock.patch.object(scheduler, '_rebuild_fallback') as rebuild,
        mock.patch.object(scheduler, '_recover_pollers') as pollers,
        mock.patch.object(scheduler, '_check_config_file_changes'),
        mock.patch.object(scheduler._stop_event, 'is_set', side_effect=[False, True]),
        mock.patch('src.schedulers.watcher.time.sleep'),
    ):
        scheduler._run_event_loop()

    pollers.assert_called_once()
    rebuild.assert_not_called()


def test_a_folder_added_by_config_reload_is_checked_too():
    """热重载新增的目录同样可能流建不起来, 不在启动路径上也要查."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler.observer = mock.Mock()
    scheduler._handler = mock.Mock()
    scheduler._recursive = False
    scheduler._media_type = 'video'
    scheduler._max_workers = 1
    scheduler._watched_paths = set()
    scheduler._config_filepath = '/tmp/config.toml'
    scheduler._config_is_toml = True
    scheduler._config_mtime = 0.0
    scheduler._folders_file = None
    scheduler._folders_mtime = None

    settings = mock.Mock()
    settings.resolver.return_value.paths.return_value = ['/tmp/new-folder']

    with (
        mock.patch.object(scheduler, '_recover_unwatched') as recover,
        mock.patch.object(scheduler, '_feed_existing'),
        mock.patch.object(watcher_module, '_processing_media_type', return_value='video'),
        mock.patch.object(watcher_module, 'load_settings', return_value=settings),
        mock.patch.object(watcher_module.os.path, 'isfile', return_value=True),
        mock.patch.object(watcher_module.os.path, 'isdir', return_value=True),
        mock.patch.object(watcher_module.os.path, 'getmtime', return_value=1.0),
    ):
        scheduler._check_config_file_changes()

    assert recover.call_count == 1, '新增目录也要检查流是否起来了'


def test_a_second_recovery_does_not_resurrect_a_removed_folder():
    """死掉的 FSEvents watch 会一直留在 watchdog 映射里: 不过滤的话, 已从配置删掉的目录
    会被热重载的恢复逻辑重新挂回轮询, 然后因为 _watched_paths 里没有它而再也删不掉."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler._EMITTER_SETTLE_SECONDS = 0.0
    observer, dead_watch = _observer_with_a_dead_stream('/tmp/a')
    scheduler.observer = observer
    scheduler._path_to_watch = {'/tmp/a': dead_watch}

    def _still_dead(handler, path, recursive=False):
        watch = _fake_watch(path, recursive)
        observer._emitter_for_watch[watch] = _FakeEmitter(False)
        return watch

    observer.schedule.side_effect = _still_dead

    with (
        mock.patch.object(watcher_module, 'PollingObserver') as polling_cls,
        mock.patch('src.schedulers.watcher.logger'),
    ):
        scheduler._recover_unwatched(mock.Mock())
        assert polling_cls.return_value.schedule.call_count == 1

        # 配置里删掉这个目录
        scheduler._unschedule('/tmp/a')
        polling_cls.return_value.schedule.reset_mock()

        # 之后任意一次热重载的恢复都不应把它拉回来 (死 watch 还在 observer 的映射里)
        scheduler._recover_unwatched(mock.Mock())

    polling_cls.return_value.schedule.assert_not_called()
    assert '/tmp/a' not in scheduler._path_to_watch
    assert '/tmp/a' not in scheduler._fallback_paths


def test_a_second_recovery_leaves_healthy_polled_folders_alone():
    """已在轮询的目录不能被反复拔插: 那个窗口里它们没人看着."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler._EMITTER_SETTLE_SECONDS = 0.0
    observer, dead_watch = _observer_with_a_dead_stream('/tmp/a')
    scheduler.observer = observer
    scheduler._path_to_watch = {'/tmp/a': dead_watch}

    def _still_dead(handler, path, recursive=False):
        watch = _fake_watch(path, recursive)
        observer._emitter_for_watch[watch] = _FakeEmitter(False)
        return watch

    observer.schedule.side_effect = _still_dead

    with (
        mock.patch.object(watcher_module, 'PollingObserver') as polling_cls,
        mock.patch('src.schedulers.watcher.logger'),
    ):
        scheduler._recover_unwatched(mock.Mock())
        scheduler._recover_unwatched(mock.Mock())

    polling_cls.return_value.schedule.assert_called_once()
    polling_cls.return_value.unschedule.assert_not_called()
    assert scheduler._fallback_paths == {'/tmp/a': False}


def test_a_dead_fallback_observer_is_rebuilt_with_its_paths():
    """兜底 observer 是那几个目录的唯一监视者, 死了必须重建而不是静默丢失."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler.fallback_observer = mock.Mock()
    scheduler._fallback_paths = {'/tmp/deep': True}

    with mock.patch.object(watcher_module, 'PollingObserver') as polling_cls:
        scheduler._rebuild_fallback(mock.Mock())

    assert scheduler.fallback_observer is polling_cls.return_value
    polling_cls.return_value.start.assert_called_once()
    polling_cls.return_value.schedule.assert_called_once_with(mock.ANY, '/tmp/deep', recursive=True)
    assert scheduler._fallback_paths == {'/tmp/deep': True}


def test_a_reschedule_error_still_falls_back_to_polling():
    """重排抛错不能把启动带崩, 也不能让目录静默消失 (它必须进入轮询)."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler._EMITTER_SETTLE_SECONDS = 0.0
    observer, dead_watch = _observer_with_a_dead_stream('/tmp/a')
    scheduler.observer = observer
    scheduler._path_to_watch = {'/tmp/a': dead_watch}
    observer.schedule.side_effect = OSError('cannot reschedule')

    with (
        mock.patch.object(watcher_module, 'PollingObserver') as polling_cls,
        mock.patch('src.schedulers.watcher.logger') as logger,
    ):
        scheduler._recover_unwatched(mock.Mock())  # 不应抛

    polling_cls.return_value.schedule.assert_called_once_with(mock.ANY, '/tmp/a', recursive=False)
    assert any('Cannot reschedule' in str(c) for c in logger.exception.call_args_list), logger.exception.call_args_list


def test_the_fallback_keeps_the_per_path_recursive_flag():
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    scheduler._EMITTER_SETTLE_SECONDS = 0.0
    observer = mock.MagicMock()
    dead = _fake_watch('/tmp/deep', recursive=True)
    observer._emitter_for_watch = {dead: _FakeEmitter(False)}
    observer.unschedule.side_effect = lambda w: observer._emitter_for_watch.pop(w)
    scheduler.observer = observer
    scheduler._path_to_watch = {'/tmp/deep': dead}

    def _still_dead(handler, path, recursive=False):
        watch = _fake_watch(path, recursive)
        observer._emitter_for_watch[watch] = _FakeEmitter(False)
        return watch

    observer.schedule.side_effect = _still_dead

    with (
        mock.patch.object(watcher_module, 'PollingObserver') as polling_cls,
        mock.patch('src.schedulers.watcher.logger'),
    ):
        scheduler._recover_unwatched(mock.Mock())

    polling_cls.return_value.schedule.assert_called_once_with(mock.ANY, '/tmp/deep', recursive=True)


def test_both_setup_paths_verify_the_streams_after_start():
    """单目录和目录列表两条路径都要检查: 删掉任一处调用都应该是测试失败而不是静默."""
    from src.schedulers import watcher as watcher_module
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    with (
        mock.patch.object(watcher_module, 'Observer'),
        mock.patch.object(watcher_module, 'DebounceBuffer'),
        mock.patch.object(watcher_module, 'FileStabilityTracker'),
        mock.patch.object(watcher_module, '_WatchEventHandler'),
        mock.patch.object(watcher_module, '_include_categories', return_value=set()),
        mock.patch.object(scheduler, '_recover_unwatched') as recover,
    ):
        scheduler._setup_observer('/tmp/one', False, 'video', 1)
        assert recover.call_count == 1, '单目录 watch 也必须检查流是否起来了'

        scheduler._setup_multi_observer(['/tmp/a', '/tmp/b'], False, 'video', 1)
        assert recover.call_count == 2


def test_replacing_the_observer_stops_the_fallback_too():
    """兑底 observer 里的线程/fd 也要回收, 否则热重载一次漏一份, 且事件会被重复入队."""
    from src.schedulers.watcher import WatcherScheduler

    scheduler = WatcherScheduler()
    fallback = mock.Mock()
    scheduler.fallback_observer = fallback
    scheduler.observer = mock.Mock()

    scheduler._retire_observer()

    fallback.stop.assert_called_once()
    fallback.join.assert_called_once_with(timeout=5)
    assert scheduler.fallback_observer is None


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
        mock.patch.object(watcher_module, 'Observer', FakeObserver),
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
