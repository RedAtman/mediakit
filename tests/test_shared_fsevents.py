import os
import threading
import time
from unittest import mock

import pytest
from watchdog.events import DirCreatedEvent, FileCreatedEvent, FileMovedEvent
from watchdog.utils.dirsnapshot import DirectorySnapshotDiff

from src.config_file import ConfigError, Resolver, Settings, load_settings
from src.schedulers.shared_fsevents import shared_fsevents_available
from src.schedulers.watch_backend import SharedFSEventsBackend


def _shared():
    import importlib

    return importlib.import_module('src.schedulers.shared_fsevents')


class _FakeEmitter:
    def __init__(self, event_queue, paths, matches, timeout):
        self.event_queue = event_queue
        self.paths = list(paths)
        self.matches = matches
        self.timeout = timeout
        self.alive = False
        self.stopped = False

    def start(self):
        self.alive = True

    def stop(self):
        self.stopped = True
        self.alive = False

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return self.alive


class _Collector:
    def __init__(self):
        self.events = []
        self.lock = threading.Lock()

    def dispatch(self, event):
        with self.lock:
            self.events.append(event)

    def paths(self):
        with self.lock:
            return [e.src_path for e in self.events if getattr(e, 'event_type', None) in ('created', 'modified')]

    def snapshot(self):
        with self.lock:
            return list(self.events)


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class TestWatcherBackendConfig:
    def test_default_is_watchdog(self):
        assert Settings().watch.watcher == 'watchdog'

    def test_shared_value_is_valid(self):
        assert Settings(watch={'watcher': 'shared-fsevents'}).watch.watcher == 'shared-fsevents'

    def test_invalid_value_raises_config_error_naming_field_and_value(self, tmp_path):
        cfg = tmp_path / 'config.toml'
        cfg.write_text('[watch]\nwatcher = "bogus"\n', encoding='utf-8')
        with pytest.raises(ConfigError) as caught:
            load_settings(cfg)
        message = str(caught.value)
        assert 'watcher' in message and 'bogus' in message

    def test_docs_and_example_document_watcher(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        example = open(os.path.join(root, 'config.toml.example'), encoding='utf-8').read()
        readme = open(os.path.join(root, 'README.md'), encoding='utf-8').read()
        agents = open(os.path.join(root, 'AGENTS.md'), encoding='utf-8').read()
        assert 'watcher = "watchdog"' in example
        assert 'shared-fsevents' in example
        assert '[watch] watcher' in readme and 'shared-fsevents' in readme
        assert 'shared-fsevents' in agents and 'TECH_DEBT.md' in agents
        assert 'docs/design/tech-debt.md' not in readme
        assert 'docs/design/tech-debt.md' not in agents

    def test_shared_backend_fails_fast_when_unavailable(self):
        from src.schedulers.watcher import WatcherScheduler

        scheduler = WatcherScheduler()
        scheduler._ensure_single_instance = mock.Mock()
        with (
            mock.patch(
                'src.schedulers.watcher.load_settings', return_value=Settings(watch={'watcher': 'shared-fsevents'})
            ),
            mock.patch('src.schedulers.shared_fsevents.shared_fsevents_available', return_value=False),
        ):
            with pytest.raises(ConfigError, match='shared-fsevents'):
                scheduler.core(folder='/tmp', no_scan_existing=True)

    def test_backend_factories_and_watchdog_default(self):
        from watchdog.observers.polling import PollingObserver

        from src.schedulers.watch_backend import SharedFSEventsBackend, WatchdogBackend
        from src.schedulers.watcher import WatcherScheduler

        scheduler = WatcherScheduler()
        scheduler._backend = WatchdogBackend()
        with (
            mock.patch('src.schedulers.watch_backend.Observer') as observer_cls,
            mock.patch(
                'src.schedulers.watch_backend.PollingObserver', return_value=mock.Mock(spec=PollingObserver)
            ) as poll_cls,
        ):
            assert scheduler._make_observer() is observer_cls.return_value
            assert scheduler._make_fallback_observer() is poll_cls.return_value

        scheduler._backend = SharedFSEventsBackend()
        assert type(scheduler._make_observer()).__name__ == 'SharedFSEventsObserver'
        assert type(scheduler._make_fallback_observer()).__name__ == 'SharedPollingObserver'


class TestSharedEventRouting:
    def test_nonrecursive_direct_only_and_recursive_subtree(self, tmp_path):
        recursive = tmp_path / 'rec'
        plain = tmp_path / 'plain'
        observer = _shared().SharedFSEventsObserver()
        observer.schedule(object(), str(recursive), recursive=True)
        observer.schedule(object(), str(plain), recursive=False)

        assert observer.matches_path(str(recursive / 'sub' / 'x.mp4'))
        assert observer.matches_path(str(plain / 'x.mp4'))
        assert not observer.matches_path(str(plain / 'sub' / 'x.mp4'))
        assert not observer.matches_path(str(tmp_path / 'other.mp4'))

    def test_event_filter_drops_directories_and_moved_out(self, tmp_path):
        recursive = tmp_path / 'rec'
        plain = tmp_path / 'plain'
        observer = _shared().SharedFSEventsObserver()
        observer.schedule(object(), str(recursive), recursive=True)
        observer.schedule(object(), str(plain), recursive=False)

        direct = FileCreatedEvent(str(recursive / 'sub' / 'new.mp4'))
        assert _shared().event_allowed(direct, observer.matches_path)
        assert not _shared().event_allowed(FileCreatedEvent(str(plain / 'sub' / 'new.mp4')), observer.matches_path)
        assert not _shared().event_allowed(DirCreatedEvent(str(recursive / 'sub')), observer.matches_path)
        moved_in = FileMovedEvent(str(tmp_path / 'outside.mp4'), str(plain / 'in.mp4'))
        assert _shared().event_allowed(moved_in, observer.matches_path)
        moved_out = FileMovedEvent(str(plain / 'in.mp4'), str(tmp_path / 'outside.mp4'))
        assert not _shared().event_allowed(moved_out, observer.matches_path)

    def test_symlink_leaf_inside_watch_stays_addressable(self, tmp_path):
        module = _shared()
        watch_dir = tmp_path / 'watch'
        nested_dir = watch_dir / 'sub'
        nested_dir.mkdir(parents=True)
        outside = tmp_path / 'outside.mp4'
        outside.write_text('x', encoding='utf-8')
        direct_link = watch_dir / 'link.mp4'
        direct_link.symlink_to(outside)
        nested_link = nested_dir / 'nested_link.mp4'
        nested_link.symlink_to(outside)

        recursive = module.SharedFSEventsObserver()
        plain = module.SharedFSEventsObserver()
        recursive.schedule(_Collector(), str(watch_dir), recursive=True)
        plain.schedule(_Collector(), str(watch_dir), recursive=False)

        assert recursive.matches_path(str(direct_link))
        assert recursive.matches_path(str(nested_link))
        assert plain.matches_path(str(direct_link))
        assert not plain.matches_path(str(nested_link))
        assert module.event_allowed(FileCreatedEvent(str(direct_link)), plain.matches_path)
        assert not module.event_allowed(FileCreatedEvent(str(nested_link)), plain.matches_path)

        watch_root = os.path.realpath(str(watch_dir))
        assert module._path_matches(str(direct_link), False, watch_root)
        assert module._path_matches(str(nested_link), True, watch_root)
        assert not module._path_matches(str(nested_link), False, watch_root)

    def test_symlink_leaf_event_dispatches_to_watch_handler(self, tmp_path):
        watch_dir = tmp_path / 'watch'
        watch_dir.mkdir()
        outside = tmp_path / 'outside.mp4'
        outside.write_text('x', encoding='utf-8')
        link = watch_dir / 'link.mp4'
        link.symlink_to(outside)
        collector = _Collector()
        observer = _shared().SharedFSEventsObserver()
        observer.schedule(collector, str(watch_dir), recursive=False)
        observer._start_dispatcher()
        try:
            observer._event_queue.put(FileCreatedEvent(str(link)))
            assert _wait_for(lambda: len(collector.snapshot()) == 1)
            assert collector.snapshot()[0].src_path == str(link)
        finally:
            observer._stop_dispatcher()


class TestSharedFSEventsObserver:
    def test_one_emitter_for_many_paths_and_one_rebuild_for_batch_change(self):
        observer = _shared().SharedFSEventsObserver()
        handler = object()
        written = []

        def factory(event_queue, paths, matches, timeout):
            emitter = _FakeEmitter(event_queue, paths, matches, timeout)
            written.append(emitter)
            return emitter

        with mock.patch.object(_shared(), '_make_shared_emitter', side_effect=factory):
            watches = [observer.schedule(handler, f'/tmp/shared-{i}', recursive=bool(i % 2)) for i in range(12)]
            observer.start()
            assert len(written) == 1
            assert len(written[0].paths) == 12
            assert not hasattr(observer, '_emitter_for_watch')
            assert all(observer.watch_is_live(w) for w in watches)

            observer.schedule(handler, '/tmp/shared-new', recursive=False)
            observer.rebuild_if_dirty()
            assert len(written) == 2
            assert written[0].stopped
            assert len(written[1].paths) == 13

            observer.unschedule(watches[0])
            observer.rebuild_if_dirty()
            assert len(written) == 3
            assert len(written[2].paths) == 12
            assert '/tmp/shared-0' not in written[2].paths
            observer.stop()

    def test_shared_observer_zero_watch_is_alive(self):
        observer = _shared().SharedFSEventsObserver()
        assert observer.is_alive() is False
        observer.start()
        try:
            assert observer._emitter is None
            assert observer.is_alive() is True, 'running zero-watch shared observer is healthy'
        finally:
            observer.stop()
            observer.join(timeout=2.0)
        assert observer.is_alive() is False

    def test_shared_observer_removing_last_watch_stays_alive(self):
        observer = _shared().SharedFSEventsObserver()
        created = []

        def factory(event_queue, paths, matches, timeout):
            emitter = _FakeEmitter(event_queue, paths, matches, timeout)
            created.append(emitter)
            return emitter

        with mock.patch.object(_shared(), '_make_shared_emitter', side_effect=factory):
            watch = observer.schedule(object(), '/tmp/shared-last', recursive=False)
            observer.start()
            try:
                observer.unschedule(watch)
                observer.rebuild_if_dirty()
                assert len(created) == 1, 'zero-watch rebuild must not create a new emitter'
                assert created[0].stopped
                assert observer._emitter is None
                assert observer._dispatcher is not None and observer._dispatcher.is_alive()
                assert observer.is_alive() is True, 'removing the last watch must not report the observer dead'
            finally:
                observer.stop()
                observer.join(timeout=2.0)

    def test_shared_observer_active_watch_without_emitter_is_not_alive(self):
        observer = _shared().SharedFSEventsObserver()
        with mock.patch.object(_shared(), '_make_shared_emitter', side_effect=lambda *args: _FakeEmitter(*args)):
            observer.schedule(object(), '/tmp/shared-active', recursive=False)
            observer.start()
            try:
                assert observer.is_alive() is True
                observer._emitter = None
                assert observer.is_alive() is False, 'active watch requires a live emitter'
            finally:
                observer.stop()
                observer.join(timeout=2.0)

    def test_shared_observer_watch_is_live_tracks_handlers_and_emitter(self, tmp_path):
        observer = _shared().SharedFSEventsObserver()
        created = []

        def factory(event_queue, paths, matches, timeout):
            emitter = _FakeEmitter(event_queue, paths, matches, timeout)
            created.append(emitter)
            return emitter

        d1 = tmp_path / 'one'
        d2 = tmp_path / 'two'
        d1.mkdir()
        d2.mkdir()
        with mock.patch.object(_shared(), '_make_shared_emitter', side_effect=factory):
            w1 = observer.schedule(object(), str(d1), recursive=False)
            w2 = observer.schedule(object(), str(d2), recursive=False)
            assert observer.watch_is_live(w1) is False, 'not started yet'
            observer.start()
            try:
                assert observer.watch_is_live(w1) is True
                assert observer.watch_is_live(w2) is True
                observer.handle_root_changed(str(d1))
                assert observer.watch_is_live(w1) is False, 'detached watch must not report live'
                assert observer.watch_is_live(w2) is True, 'other watches stay live after root change'
                created[0].alive = False
                assert observer.watch_is_live(w2) is False, 'dead emitter is not live'
            finally:
                observer.stop()

    def test_shared_polling_observer_watch_is_live(self, tmp_path):
        observer = _shared().SharedPollingObserver(timeout=0.05)
        collector = _Collector()
        watch = observer.schedule(collector, str(tmp_path), recursive=False)
        other_dir = tmp_path / 'other'
        other_dir.mkdir()
        other_watch = observer.schedule(collector, str(other_dir), recursive=False)
        assert observer.watch_is_live(watch) is False
        observer.start()
        try:
            assert observer.watch_is_live(watch) is True
            assert observer.watch_is_live(other_watch) is True
            observer.unschedule(watch)
            assert observer._emitter is not None and observer._emitter.is_alive()
            assert observer.watch_is_live(watch) is False, 'unscheduled watch must not stay live'
            assert observer.watch_is_live(other_watch) is True, 'scheduled watch stays live'
            emitter = observer._emitter
            emitter._stop_event.set()
            emitter._thread.join(timeout=2.0)
            assert observer.watch_is_live(other_watch) is False, (
                'dead polling emitter is not live even while watch is still scheduled'
            )
            assert observer.is_alive() is False
        finally:
            observer.stop()
            observer.join(timeout=2.0)

    def test_shared_backend_sync_uses_explicit_rebuild_contract(self):
        backend = SharedFSEventsBackend()
        observer = mock.Mock()
        backend.sync_observer(observer)
        observer.rebuild_if_dirty.assert_called_once_with()

        broken = mock.Mock()
        broken.rebuild_if_dirty.side_effect = RuntimeError('boom')
        module_logger = SharedFSEventsBackend.sync_observer.__globals__['logger']
        with mock.patch.object(module_logger, 'warning') as warning:
            backend.sync_observer(broken)
        warning.assert_called_once()

        missing = object()
        with mock.patch.object(module_logger, 'warning') as warning:
            backend.sync_observer(missing)
        warning.assert_called_once()
        assert warning.call_args.args[1] == 'AttributeError'

        assert backend.watch_is_live(None, object()) is None

    def test_recovery_never_recreates_fsevents_when_emitter_is_dead(self):
        observer = _shared().SharedFSEventsObserver()
        handler = object()
        created = []

        def factory(event_queue, paths, matches, timeout):
            emitter = _FakeEmitter(event_queue, paths, matches, timeout)
            created.append(emitter)
            return emitter

        with mock.patch.object(_shared(), '_make_shared_emitter', side_effect=factory):
            observer.schedule(handler, '/tmp/shared-recover', recursive=False)
            observer.start()
            created[0].alive = False
            observer.schedule(handler, '/tmp/shared-recover-2', recursive=False)
            observer.rebuild_if_dirty()
            assert len(created) == 1
            assert '/tmp/shared-recover-2' in {w.path for w in observer._handlers}
            observer.stop()

    def test_mixed_relative_and_absolute_paths_are_normalized_before_stream(self, tmp_path):
        observer = _shared().SharedFSEventsObserver()
        handler = object()
        created = []

        def factory(event_queue, paths, matches, timeout):
            os.path.commonpath(paths)
            emitter = _FakeEmitter(event_queue, paths, matches, timeout)
            created.append(emitter)
            return emitter

        with mock.patch.object(_shared(), '_make_shared_emitter', side_effect=factory):
            observer.schedule(handler, 'relative/media', recursive=False)
            observer.schedule(handler, str(tmp_path), recursive=False)
            observer.start()
            try:
                assert len(created) == 1
                assert all(os.path.isabs(path) for path in created[0].paths)
            finally:
                observer.stop()

    def test_rebuild_stops_old_emitter_without_holding_observer_lock(self):
        observer = _shared().SharedFSEventsObserver()
        handler = object()
        created = []

        class _ProbeEmitter(_FakeEmitter):
            def join(self, timeout=None):
                results = []
                probe = threading.Thread(target=lambda: results.append(observer.matches_path('/tmp/probe/x.mp4')))
                probe.start()
                probe.join(timeout=1.0)
                assert not probe.is_alive(), 'rebuild held observer lock while joining old emitter'
                assert results == [True]

        def factory(event_queue, paths, matches, timeout):
            emitter = _ProbeEmitter(event_queue, paths, matches, timeout)
            created.append(emitter)
            return emitter

        with mock.patch.object(_shared(), '_make_shared_emitter', side_effect=factory):
            observer.schedule(handler, '/tmp/probe', recursive=False)
            observer.start()
            observer.schedule(handler, '/tmp/probe-2', recursive=False)
            observer.rebuild_if_dirty()
            assert len(created) == 2
            observer.stop()

    def test_matches_path_canonicalizes_event_once_for_many_rules(self, tmp_path):
        module = _shared()
        observer = module.SharedFSEventsObserver()
        paths = [str(tmp_path / f'dir{i}') for i in range(50)]
        for path in paths:
            observer.schedule(object(), path, recursive=False)
        calls = []
        original = module._canonical

        def counting(path):
            calls.append(path)
            return original(path)

        with mock.patch.object(module, '_canonical', side_effect=counting):
            assert observer.matches_path(os.path.join(paths[-1], 'file.mp4'))
        assert len(calls) == 1

    def test_dispatch_handler_runs_once_for_shared_watch(self, tmp_path):
        collector = _Collector()
        observer = _shared().SharedFSEventsObserver()
        observer.schedule(collector, str(tmp_path), recursive=True)
        observer.schedule(collector, str(tmp_path), recursive=False)
        observer._start_dispatcher()
        try:
            observer._event_queue.put(FileCreatedEvent(str(tmp_path / 'x.mp4')))
            assert _wait_for(lambda: len(collector.events) == 1)
        finally:
            observer._stop_dispatcher()


class TestSharedPollingObserver:
    def test_schedule_does_not_overwrite_a_newer_poller_baseline(self, tmp_path):
        module = _shared()
        watch_dir = tmp_path / 'watch'
        watch_dir.mkdir()
        collector = _Collector()
        observer = module.SharedPollingObserver(timeout=3600)
        observer.schedule(collector, str(watch_dir), recursive=False)
        observer.start()
        entered = threading.Event()
        release = threading.Event()
        real_snapshot = module.DirectorySnapshot

        def delayed_snapshot(path, recursive=False):
            old = real_snapshot(path, recursive=recursive)
            entered.set()
            assert release.wait(2.0)
            return old

        try:
            with mock.patch.object(module, 'DirectorySnapshot', side_effect=delayed_snapshot):
                scheduled = []
                worker = threading.Thread(
                    target=lambda: scheduled.append(observer.schedule(collector, str(watch_dir), recursive=False))
                )
                worker.start()
                assert entered.wait(2.0)
                (watch_dir / 'new.mp4').write_text('x', encoding='utf-8')
                newer = real_snapshot(str(watch_dir), recursive=False)
                with observer._lock:
                    watch = next(iter(observer._handlers))
                    observer._snapshots[watch] = newer
                release.set()
                worker.join(2.0)
                assert not worker.is_alive()

            with observer._lock:
                baseline = observer._snapshots[watch]
            assert baseline is newer
            diff = DirectorySnapshotDiff(baseline, newer)
            assert diff.files_created == []
            assert diff.files_modified == []
            assert diff.files_deleted == []
            assert diff.files_moved == []
        finally:
            release.set()
            observer.stop()
            observer.join(timeout=2.0)

    def test_poller_older_snapshot_cannot_overwrite_newer_schedule_baseline(self, tmp_path):
        module = _shared()
        watch_dir = tmp_path / 'watch'
        watch_dir.mkdir()
        (watch_dir / 'old.mp4').write_text('old', encoding='utf-8')
        collector = _Collector()
        observer = module.SharedPollingObserver(timeout=0.05)
        entered = threading.Event()
        release = threading.Event()
        next_scan = threading.Event()
        next_release = threading.Event()
        real_snapshot = module.DirectorySnapshot
        poller_snapshots = []

        def gated_snapshot(path, recursive=False):
            if threading.current_thread().name == 'shared-polling':
                captured = real_snapshot(path, recursive=recursive)
                poller_snapshots.append(captured)
                if len(poller_snapshots) == 1:
                    entered.set()
                    assert release.wait(2.0)
                else:
                    next_scan.set()
                    assert next_release.wait(2.0)
                return captured
            return real_snapshot(path, recursive=recursive)

        try:
            with mock.patch.object(module, 'DirectorySnapshot', side_effect=gated_snapshot):
                observer.schedule(collector, str(watch_dir), recursive=False)
                observer.start()
                assert entered.wait(2.0)
                (watch_dir / 'old.mp4').unlink()
                (watch_dir / 'new.mp4').write_text('new', encoding='utf-8')
                with observer._lock:
                    old_watch = next(iter(observer._handlers))
                observer.unschedule(old_watch)
                replacement = observer.schedule(collector, str(watch_dir), recursive=False)
                with observer._lock:
                    schedule_baseline = observer._snapshots[replacement]
                release.set()
                assert next_scan.wait(2.0)

                with observer._lock:
                    baseline = observer._snapshots[replacement]
                assert baseline is schedule_baseline
                old_snapshot = poller_snapshots[0]
                new_path = str(watch_dir / 'new.mp4')
                assert new_path in schedule_baseline.paths
                assert new_path not in old_snapshot.paths
                assert collector.snapshot() == []
        finally:
            release.set()
            next_release.set()
            observer.stop()
            observer.join(timeout=2.0)

    def test_polling_emits_created_symlink_leaf(self, tmp_path):
        collector = _Collector()
        observer = _shared().SharedPollingObserver(timeout=0.05)
        watch_dir = tmp_path / 'watch'
        watch_dir.mkdir()
        outside = tmp_path / 'outside.mp4'
        outside.write_text('x', encoding='utf-8')
        observer.schedule(collector, str(watch_dir), recursive=False)
        observer.start()
        try:
            link = watch_dir / 'link.mp4'
            link.symlink_to(outside)
            assert _wait_for(lambda: any(os.path.basename(p) == 'link.mp4' for p in collector.paths()))
        finally:
            observer.stop()
            observer.join(timeout=5.0)

    def test_stop_stops_polling_thread_and_join_reaps_it(self, tmp_path):
        collector = _Collector()
        observer = _shared().SharedPollingObserver(timeout=3600)
        watch_dir = tmp_path / 'watch'
        watch_dir.mkdir()
        observer.schedule(collector, str(watch_dir), recursive=False)
        observer.start()
        try:
            polling = [thread for thread in threading.enumerate() if thread.name == 'shared-polling']
            assert len(polling) == 1
            thread = polling[0]
            assert thread.is_alive()
            observer.stop()
            observer.join(timeout=2.0)
            assert not thread.is_alive()
            assert not any(t.name == 'shared-polling' for t in threading.enumerate())
            assert observer._emitter is not None and not observer._emitter.is_alive()
            assert not observer.is_alive()
        finally:
            observer.stop()
            observer.join(timeout=2.0)

    def test_one_polling_thread_emits_changes_and_dedupes_overlapping_watches(self, tmp_path):
        collector = _Collector()
        observer = _shared().SharedPollingObserver(timeout=0.1)
        watch_dir = tmp_path / 'watch'
        watch_dir.mkdir()
        observer.schedule(collector, str(watch_dir), recursive=True)
        observer.schedule(collector, str(watch_dir), recursive=False)
        observer.start()
        try:
            assert len([t for t in threading.enumerate() if t.name == 'shared-polling']) == 1
            (watch_dir / 'new.mp4').write_text('x', encoding='utf-8')
            assert _wait_for(lambda: any(os.path.basename(p) == 'new.mp4' for p in collector.paths()))
            paths = [os.path.realpath(p) for p in collector.paths()]
            assert paths.count(os.path.realpath(str(watch_dir / 'new.mp4'))) == 1
        finally:
            observer.stop()
            observer.join()

    def test_nonrecursive_polling_ignores_nested_files(self, tmp_path):
        collector = _Collector()
        observer = _shared().SharedPollingObserver(timeout=0.1)
        watch_dir = tmp_path / 'plain'
        (watch_dir / 'sub').mkdir(parents=True)
        observer.schedule(collector, str(watch_dir), recursive=False)
        observer.start()
        try:
            (watch_dir / 'direct.mp4').write_text('x', encoding='utf-8')
            (watch_dir / 'sub' / 'nested.mp4').write_text('y', encoding='utf-8')
            assert _wait_for(lambda: any('direct.mp4' in p for p in collector.paths()))
            paths = collector.paths()
            assert any('direct.mp4' in p for p in paths)
            assert not any('nested.mp4' in p for p in paths)
        finally:
            observer.stop()
            observer.join()


class TestWatcherSharedBackend:
    def test_reconcile_adds_path_and_syncs_once(self, tmp_path):
        from src.schedulers.watcher import WatcherScheduler, _Watch

        d1 = tmp_path / 'd1'
        d2 = tmp_path / 'd2'
        d1.mkdir()
        d2.mkdir()
        created = []

        def factory(event_queue, paths, matches, timeout):
            emitter = _FakeEmitter(event_queue, paths, matches, timeout)
            created.append(emitter)
            return emitter

        scheduler = WatcherScheduler()
        scheduler._backend = SharedFSEventsBackend()
        scheduler._handler = mock.Mock()
        scheduler._resolver = Resolver()
        scheduler._recursive = False
        scheduler._media_type = 'video'
        scheduler._max_workers = 1
        feed_order = []
        scheduler._feed_existing = mock.Mock(side_effect=lambda *args: feed_order.append(len(created)))
        scheduler._configured_paths = (str(d1), str(d2))
        observer = _shared().SharedFSEventsObserver()
        scheduler.observer = observer
        watch1 = observer.schedule(scheduler._handler, str(d1), recursive=False)
        scheduler._watches[str(d1)] = _Watch(watch1, False)
        with (
            mock.patch.object(_shared(), '_make_shared_emitter', side_effect=factory),
            mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True),
        ):
            observer.start()
            scheduler._reconcile_configured_paths()
            try:
                assert len(created) == 2
                assert set(created[1].paths) == {str(d1), str(d2)}
                scheduler._feed_existing.assert_called_once_with(str(d2), 'video', 1)
                assert str(d2) in scheduler._watches
                assert feed_order == [2], 'shared stream must be rebuilt before feeding existing media'
            finally:
                observer.stop()

    def test_reload_removal_rebuilds_once_and_removed_path_is_not_watched(self, tmp_path):
        from src.schedulers.watcher import WatcherScheduler, _Watch

        d1 = tmp_path / 'd1'
        d2 = tmp_path / 'd2'
        d1.mkdir()
        d2.mkdir()
        created = []

        def factory(event_queue, paths, matches, timeout):
            emitter = _FakeEmitter(event_queue, paths, matches, timeout)
            created.append(emitter)
            return emitter

        scheduler = WatcherScheduler()
        scheduler._backend = SharedFSEventsBackend()
        scheduler._handler = mock.Mock()
        scheduler._resolver = Resolver()
        scheduler._recursive = False
        scheduler._media_type = 'video'
        scheduler._max_workers = 1
        scheduler._feed_existing = mock.Mock()
        scheduler._config_filepath = str(tmp_path / 'folders.txt')
        scheduler._config_is_toml = False
        scheduler._config_mtime = 100.0
        scheduler._folders_file = None
        scheduler._folders_mtime = None
        scheduler._configured_paths = (str(d1), str(d2))
        observer = _shared().SharedFSEventsObserver()
        scheduler.observer = observer
        scheduler._watches = {
            str(d1): _Watch(observer.schedule(scheduler._handler, str(d1), recursive=False), False),
            str(d2): _Watch(observer.schedule(scheduler._handler, str(d2), recursive=False), False),
        }
        with (
            mock.patch.object(_shared(), '_make_shared_emitter', side_effect=factory),
            mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True),
            mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0),
            mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True),
            mock.patch('src.schedulers.watcher.parse_folder_file', return_value=[str(d1)]),
        ):
            observer.start()
            scheduler._check_config_file_changes()
            try:
                assert len(created) == 2
                assert set(created[1].paths) == {str(d1)}
                assert str(d2) not in scheduler._watches
            finally:
                observer.stop()

    def test_audit_dead_shared_stream_falls_back_to_one_shared_poller(self, tmp_path):
        from src.schedulers.watcher import WatcherScheduler, _Watch

        d1 = tmp_path / 'a'
        d2 = tmp_path / 'b'
        d1.mkdir()
        d2.mkdir()
        created = []

        def factory(event_queue, paths, matches, timeout):
            emitter = _FakeEmitter(event_queue, paths, matches, timeout)
            created.append(emitter)
            return emitter

        scheduler = WatcherScheduler()
        scheduler._backend = SharedFSEventsBackend()
        scheduler._handler = mock.Mock()
        scheduler._resolver = Resolver()
        scheduler._recursive = False
        scheduler._media_type = 'video'
        scheduler._max_workers = 1
        observer = _shared().SharedFSEventsObserver()
        scheduler.observer = observer
        watch1 = observer.schedule(scheduler._handler, str(d1), recursive=False)
        watch2 = observer.schedule(scheduler._handler, str(d2), recursive=False)
        scheduler._watches = {str(d1): _Watch(watch1, False), str(d2): _Watch(watch2, False)}
        with mock.patch.object(_shared(), '_make_shared_emitter', side_effect=factory):
            observer.start()
            created[0].alive = False
            scheduler._audit_watches()
            try:
                assert len(created) == 1
                assert type(scheduler.fallback_observer).__name__ == 'SharedPollingObserver'
                assert scheduler._watches[str(d1)].polled
                assert scheduler._watches[str(d2)].polled
                fallback = scheduler.fallback_observer
                assert not hasattr(fallback, '_emitter_for_watch')
                assert fallback.watch_is_live(scheduler._watches[str(d1)].watch)
                assert fallback.watch_is_live(scheduler._watches[str(d2)].watch)
                assert len([t for t in threading.enumerate() if t.name == 'shared-polling']) == 1

                d3 = tmp_path / 'c'
                d3.mkdir()
                observer.schedule(scheduler._handler, str(d3), recursive=False)
                scheduler._sync_observer()
                assert len(created) == 1
            finally:
                scheduler._retire_observer()


@pytest.mark.skipif(not shared_fsevents_available(), reason='macOS FSEvents binding required')
def test_real_shared_fsevents_stream_routes_recursive_and_nonrecursive(tmp_path):
    recursive = tmp_path / 'recursive'
    plain = tmp_path / 'plain'
    (recursive / 'sub').mkdir(parents=True)
    (plain / 'sub').mkdir(parents=True)
    collector = _Collector()
    observer = _shared().SharedFSEventsObserver()
    observer.schedule(collector, str(recursive), recursive=True)
    observer.schedule(collector, str(plain), recursive=False)
    observer.start()
    try:
        assert _wait_for(lambda: observer._emitter is not None and observer._emitter.is_alive(), timeout=3.0)
        (recursive / 'direct.mp4').write_text('a', encoding='utf-8')
        (recursive / 'sub' / 'nested.mp4').write_text('b', encoding='utf-8')
        (plain / 'direct.mp4').write_text('c', encoding='utf-8')
        (plain / 'sub' / 'nested.mp4').write_text('d', encoding='utf-8')
        expected = {
            os.path.realpath(str(recursive / 'direct.mp4')),
            os.path.realpath(str(recursive / 'sub' / 'nested.mp4')),
            os.path.realpath(str(plain / 'direct.mp4')),
        }
        assert _wait_for(lambda: expected.issubset({os.path.realpath(p) for p in collector.paths()}), timeout=5.0)
        delivered = {os.path.realpath(p) for p in collector.paths()}
        assert os.path.realpath(str(plain / 'sub' / 'nested.mp4')) not in delivered

        direct = recursive / 'direct.mp4'
        with open(direct, 'a', encoding='utf-8') as handle:
            handle.write('changed')
        assert _wait_for(
            lambda: any(
                e.event_type == 'modified' and os.path.realpath(e.src_path) == os.path.realpath(str(direct))
                for e in collector.snapshot()
            ),
            timeout=5.0,
        )
        renamed = recursive / 'renamed.mp4'
        os.rename(direct, renamed)
        assert _wait_for(
            lambda: any(
                e.event_type == 'moved' and os.path.realpath(e.dest_path) == os.path.realpath(str(renamed))
                for e in collector.snapshot()
            ),
            timeout=5.0,
        )
    finally:
        observer.stop()
        observer.join()


class TestSharedObserverRoutesAndShutdown:
    def test_routing_delivers_only_to_matching_watch_and_honors_event_filter(self, tmp_path):
        module = _shared()
        d1 = tmp_path / 'one'
        d2 = tmp_path / 'two'
        d1.mkdir()
        d2.mkdir()
        c1 = _Collector()
        c2 = _Collector()
        moved_only = _Collector()
        observer = module.SharedFSEventsObserver()
        observer.schedule(c1, str(d1))
        observer.schedule(c2, str(d2))
        observer.schedule(moved_only, str(d1), event_filter=[FileMovedEvent])
        observer._start_dispatcher()
        try:
            observer._event_queue.put(FileCreatedEvent(str(d1 / 'a.mp4')))
            observer._event_queue.put(FileCreatedEvent(str(d2 / 'b.mp4')))
            assert _wait_for(lambda: len(c1.snapshot()) == 1 and len(c2.snapshot()) == 1)
            assert moved_only.snapshot() == []
            assert os.path.basename(c1.snapshot()[0].src_path) == 'a.mp4'
            assert os.path.basename(c2.snapshot()[0].src_path) == 'b.mp4'

            observer._event_queue.put(FileMovedEvent(str(d1 / 'a.mp4'), str(d1 / 'c.mp4')))
            assert _wait_for(lambda: len(moved_only.snapshot()) == 1 and len(c1.snapshot()) == 2)
            assert len(c2.snapshot()) == 1
            assert c2.snapshot()[0].src_path.endswith('b.mp4')
        finally:
            observer._stop_dispatcher()

    def test_overlapping_watches_deliver_once_to_same_handler(self, tmp_path):
        module = _shared()
        parent = tmp_path / 'parent'
        child = parent / 'child'
        child.mkdir(parents=True)
        collector = _Collector()
        observer = module.SharedFSEventsObserver()
        observer.schedule(collector, str(parent), recursive=True)
        observer.schedule(collector, str(child), recursive=False)
        observer._start_dispatcher()
        try:
            observer._event_queue.put(FileCreatedEvent(str(child / 'x.mp4')))
            assert _wait_for(lambda: len(collector.snapshot()) == 1)
            time.sleep(0.1)
            assert len(collector.snapshot()) == 1
        finally:
            observer._stop_dispatcher()

    def test_unscheduled_watch_stops_delivery(self, tmp_path):
        collector = _Collector()
        observer = _shared().SharedFSEventsObserver()
        watch = observer.schedule(collector, str(tmp_path))
        observer._start_dispatcher()
        try:
            observer._event_queue.put(FileCreatedEvent(str(tmp_path / 'one.mp4')))
            assert _wait_for(lambda: len(collector.snapshot()) == 1)
            observer.unschedule(watch)
            observer._event_queue.put(FileCreatedEvent(str(tmp_path / 'two.mp4')))
            time.sleep(0.2)
            assert len(collector.snapshot()) == 1
        finally:
            observer._stop_dispatcher()

    def test_stop_returns_while_join_blocks_and_join_reaps_both(self):
        module = _shared()
        created = []

        class _BlockingJoinEmitter(_FakeEmitter):
            def __init__(self, event_queue, paths, matches, timeout):
                super().__init__(event_queue, paths, matches, timeout)
                self.join_calls = []
                self.release = threading.Event()

            def join(self, timeout=None):
                self.join_calls.append(timeout)
                self.release.wait(5.0 if timeout is None else timeout)

        def factory(event_queue, paths, matches, timeout):
            emitter = _BlockingJoinEmitter(event_queue, paths, matches, timeout)
            created.append(emitter)
            return emitter

        observer = module.SharedFSEventsObserver()
        with mock.patch.object(module, '_make_shared_emitter', side_effect=factory):
            observer.schedule(object(), '/tmp/stop-me')
            observer.start()
            emitter = created[0]
            started = time.monotonic()
            observer.stop()
            assert time.monotonic() - started < 0.5
            assert emitter.join_calls == [], 'stop() must not join the emitter'
            emitter.release.set()
            observer.join(timeout=1.0)
            assert len(emitter.join_calls) == 1, 'join() must reap the emitter'
            assert observer._dispatcher is not None and not observer._dispatcher.is_alive()

    def test_root_changed_detaches_only_affected_watch(self, tmp_path):
        module = _shared()
        d1 = tmp_path / 'a'
        d2 = tmp_path / 'b'
        d1.mkdir()
        d2.mkdir()
        observer = module.SharedFSEventsObserver()
        w1 = observer.schedule(_Collector(), str(d1))
        w2 = observer.schedule(_Collector(), str(d2))

        observer.handle_root_changed(str(d1))

        assert w1 not in observer._handlers
        assert w2 in observer._handlers
        assert observer.watch_is_live(w1) is False
        assert observer.watch_is_live(w2) is False, 'never started, so no live emitter yet'
        assert not hasattr(observer, '_emitter_for_watch')
        assert not observer.matches_path(str(d1 / 'x.mp4'))
        assert observer.matches_path(str(d2 / 'x.mp4'))
        assert observer._dirty is True

    def test_polling_emits_modified_and_moved_events(self, tmp_path):
        collector = _Collector()
        observer = _shared().SharedPollingObserver(timeout=0.05)
        watch_dir = tmp_path / 'watch'
        watch_dir.mkdir()
        target = watch_dir / 'clip.mp4'
        target.write_text('a', encoding='utf-8')
        observer.schedule(collector, str(watch_dir), recursive=False)
        observer.start()
        try:
            target.write_text('changed', encoding='utf-8')
            assert _wait_for(
                lambda: any(
                    e.event_type == 'modified' and os.path.realpath(e.src_path) == os.path.realpath(str(target))
                    for e in collector.snapshot()
                ),
                timeout=5.0,
            )
            renamed = watch_dir / 'renamed.mp4'
            os.rename(target, renamed)
            assert _wait_for(
                lambda: any(
                    e.event_type == 'moved'
                    and os.path.realpath(e.src_path) == os.path.realpath(str(target))
                    and os.path.realpath(e.dest_path) == os.path.realpath(str(renamed))
                    for e in collector.snapshot()
                ),
                timeout=5.0,
            )
        finally:
            observer.stop()
            observer.join(timeout=5.0)


def test_reload_schedules_and_syncs_before_feeding_new_path(tmp_path):
    from src.schedulers.watcher import WatcherScheduler, _Watch

    d1 = tmp_path / 'd1'
    d2 = tmp_path / 'd2'
    d1.mkdir()
    d2.mkdir()
    created = []

    def factory(event_queue, paths, matches, timeout):
        emitter = _FakeEmitter(event_queue, paths, matches, timeout)
        created.append(emitter)
        return emitter

    scheduler = WatcherScheduler()
    scheduler._backend = SharedFSEventsBackend()
    scheduler._handler = mock.Mock()
    scheduler._resolver = Resolver()
    scheduler._recursive = False
    scheduler._media_type = 'video'
    scheduler._max_workers = 1
    feed_order = []
    scheduler._feed_existing = mock.Mock(side_effect=lambda *args: feed_order.append(len(created)))
    scheduler._config_filepath = str(tmp_path / 'folders.txt')
    scheduler._config_is_toml = False
    scheduler._config_mtime = 100.0
    scheduler._folders_file = None
    scheduler._folders_mtime = None
    scheduler._configured_paths = (str(d1),)
    observer = _shared().SharedFSEventsObserver()
    scheduler.observer = observer
    scheduler._watches = {str(d1): _Watch(observer.schedule(scheduler._handler, str(d1), recursive=False), False)}
    with (
        mock.patch.object(_shared(), '_make_shared_emitter', side_effect=factory),
        mock.patch('src.schedulers.watcher.os.path.isfile', return_value=True),
        mock.patch('src.schedulers.watcher.os.path.getmtime', return_value=200.0),
        mock.patch('src.schedulers.watcher.os.path.isdir', return_value=True),
        mock.patch('src.schedulers.watcher.parse_folder_file', return_value=[str(d1), str(d2)]),
    ):
        observer.start()
        scheduler._check_config_file_changes()
        try:
            assert len(created) == 2
            assert set(created[1].paths) == {str(d1), str(d2)}
            scheduler._feed_existing.assert_called_once_with(str(d2), 'video', 1)
            assert feed_order == [2], 'shared stream rebuild must precede feeding new path'
        finally:
            observer.stop()


@pytest.mark.skipif(not shared_fsevents_available(), reason='macOS FSEvents binding required')
def test_real_shared_fsevents_root_change_keeps_other_dirs_watched(tmp_path):
    d1 = tmp_path / 'one'
    d2 = tmp_path / 'two'
    d1.mkdir()
    d2.mkdir()
    c1 = _Collector()
    c2 = _Collector()
    observer = _shared().SharedFSEventsObserver()
    w1 = observer.schedule(c1, str(d1))
    w2 = observer.schedule(c2, str(d2))
    observer.start()
    try:
        assert _wait_for(lambda: observer._emitter is not None and observer._emitter.is_alive(), timeout=3.0)
        emitter = observer._emitter
        os.rename(str(d1), str(tmp_path / 'one-renamed'))
        assert _wait_for(lambda: w1 not in observer._handlers, timeout=5.0), 'renamed root did not detach its watch'
        assert emitter.is_alive()
        assert w2 in observer._handlers
        (d2 / 'after.mp4').write_text('x', encoding='utf-8')
        assert _wait_for(lambda: any(os.path.basename(p) == 'after.mp4' for p in c2.paths()), timeout=5.0)
        assert emitter.is_alive()
    finally:
        observer.stop()
        observer.join(timeout=5.0)
