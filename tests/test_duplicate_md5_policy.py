"""Duplicate md5 policy: config, model, one-shot scan, watch events, backlog and hot reload."""

import argparse
import os
from pathlib import Path
from unittest import mock

import pytest

from base.video import Video
from folder import Folder
from src import models
from src.config_file import ConfigError, Resolver, Settings, load_settings
from src.schedulers import folder as scheduler_folder
from src.schedulers.watcher import WatcherScheduler, _Watch
from src.schemas import StateChoices
from utils import exceptions, response
from utils.file import calculate_md5

REPO_ROOT = Path(__file__).resolve().parent.parent


def _media_file(tmp_path: Path, name: str = 'clip.mp4', content: bytes = b'video-bytes') -> Path:
    path = tmp_path / name
    path.write_bytes(content)
    return path


def _terminal_row(
    md5: str, state: StateChoices | float = StateChoices.finished, title: str = 'old', dirname: str = '/old'
) -> models.Media:
    row = models.Media.get_or_create(md5=md5, title=title, dirname=dirname, ext='mp4')
    row.update_state('compress', state)
    return row


def _scheduler(resolver: Resolver) -> WatcherScheduler:
    scheduler = WatcherScheduler()
    scheduler._resolver = resolver
    scheduler._compress_opts = {}
    return scheduler


class TestConfig:
    def test_default_policy_is_skip(self, tmp_path):
        path = tmp_path / 'config.toml'
        path.write_text('[compress]\nfps = 24\n', encoding='utf-8')
        settings = load_settings(path)
        assert settings.compress.duplicate_md5 is None
        assert settings.resolver().duplicate_md5_for('/any/file.mp4') == 'skip'

    def test_resolver_layers_global_and_per_folder(self):
        settings = Settings(
            compress={'duplicate_md5': 'skip'},
            watch={
                'folders': [
                    {'path': '/a/b', 'compress': {'duplicate_md5': 'reprocess'}},
                    {'path': '/a/b/c', 'compress': {'resolution': 'HD'}},
                ]
            },
        )
        resolver = Resolver(settings)
        assert resolver.duplicate_md5_for('/a/b/x.mp4') == 'reprocess'
        assert resolver.duplicate_md5_for('/a/b/c/x.mp4') == 'skip'
        assert resolver.duplicate_md5_for('/other/x.mp4') == 'skip'

        settings = Settings(
            compress={'duplicate_md5': 'reprocess'},
            watch={'folders': [{'path': '/a/b', 'compress': {'duplicate_md5': 'skip'}}]},
        )
        resolver = Resolver(settings)
        assert resolver.duplicate_md5_for('/a/b/x.mp4') == 'skip'
        assert resolver.duplicate_md5_for('/other/x.mp4') == 'reprocess'

    def test_invalid_value_is_rejected_with_field_and_value(self, tmp_path):
        path = tmp_path / 'config.toml'
        path.write_text('[compress]\nduplicate_md5 = "overwrite"\n', encoding='utf-8')
        with pytest.raises(ConfigError) as caught:
            load_settings(path)
        message = str(caught.value)
        assert 'duplicate_md5' in message
        assert 'overwrite' in message

    def test_example_config_and_readme_document_the_option(self):
        settings = load_settings(REPO_ROOT / 'config.toml.example')
        assert settings.compress.duplicate_md5 is None
        assert 'duplicate_md5' in (REPO_ROOT / 'README.md').read_text(encoding='utf-8')


class TestMediaModel:
    @pytest.mark.parametrize('state', [StateChoices.finished, StateChoices.ignored])
    def test_terminal_skip_leaves_row_untouched(self, state):
        _terminal_row('md5-a', state=state, title='old', dirname='/old')
        before = models.Media.get(md5='md5-a').updated_at
        got = models.Media.get_or_create(duplicate_policy='skip', md5='md5-a', title='new', dirname='/new', ext='mp4')
        assert got.title == 'old'
        assert got.dirname == '/old'
        assert got.updated_at == before
        assert models.Media.get(md5='md5-a').state == {'compress': state}

    @pytest.mark.parametrize('state', [StateChoices.finished, StateChoices.ignored])
    def test_terminal_reprocess_updates_location(self, state):
        _terminal_row('md5-b', state=state, title='old', dirname='/old')
        got = models.Media.get_or_create(
            duplicate_policy='reprocess', md5='md5-b', title='new', dirname='/new', ext='mp4'
        )
        assert got.title == 'new'
        assert got.dirname == '/new'
        assert got.state == {'compress': StateChoices.unprocessed}
        assert got.updated_at is not None

    def test_failed_row_still_updates_location_under_skip(self):
        _terminal_row('md5-c', state=StateChoices.failed, title='old', dirname='/old')
        got = models.Media.get_or_create(duplicate_policy='skip', md5='md5-c', title='retry', dirname='/new', ext='mp4')
        assert got.title == 'retry'
        assert got.dirname == '/new'


class TestBaseMedia:
    def test_skip_and_reprocess_flags(self, tmp_path):
        path = _media_file(tmp_path)
        md5 = calculate_md5(str(path))
        _terminal_row(md5, title='old', dirname='/old')

        skipped = Video(str(path), duplicate_policy='skip')
        assert skipped.duplicate_skipped is True
        assert skipped.model.dirname == '/old'

        reprocessed = Video(str(path), duplicate_policy='reprocess')
        assert reprocessed.duplicate_skipped is False
        assert reprocessed.model.dirname == os.path.realpath(str(tmp_path))

    def test_failed_row_is_not_skipped(self, tmp_path):
        path = _media_file(tmp_path)
        md5 = calculate_md5(str(path))
        _terminal_row(md5, state=StateChoices.failed, dirname='/old')
        media = Video(str(path), duplicate_policy='skip')
        assert media.duplicate_skipped is False


class TestOneShotCompress:
    def _run(self, tmp_path, resolver):
        calls = {}

        def fake_run(*args, **kwargs):
            calls['tasks'] = kwargs.get('tasks', [])
            return []

        with (
            mock.patch.object(scheduler_folder, 'coordinator', return_value=mock.Mock()),
            mock.patch.object(scheduler_folder.Folder, 'run___', side_effect=fake_run),
        ):
            scheduler_folder.compress.core(
                folder=str(tmp_path), type='video', max_workers=1, _duplicate_resolver=resolver
            )
        return calls.get('tasks', [])

    def test_skip_terminal_duplicate(self, tmp_path):
        original = _media_file(tmp_path, 'original.mp4')
        _media_file(tmp_path, 'dup.mp4')
        md5 = calculate_md5(str(original))
        folder_dir = os.path.abspath(str(tmp_path))
        _terminal_row(md5, title='original', dirname=folder_dir)
        resolver = Resolver(Settings(compress={'duplicate_md5': 'skip'}))
        tasks = self._run(tmp_path, resolver)
        assert tasks == []
        row = models.Media.get(md5=md5)
        assert row.dirname == folder_dir
        assert row.title == 'original'

    def test_reprocess_terminal_duplicate_with_per_folder_override(self, tmp_path):
        path = _media_file(tmp_path)
        md5 = calculate_md5(str(path))
        _terminal_row(md5, title='old', dirname='/old')
        resolver = Resolver(
            Settings(
                compress={'duplicate_md5': 'skip'},
                watch={'folders': [{'path': str(tmp_path), 'compress': {'duplicate_md5': 'reprocess'}}]},
            )
        )
        tasks = self._run(tmp_path, resolver)
        assert len(tasks) == 1
        row = models.Media.get(md5=md5)
        assert row.dirname == os.path.realpath(str(tmp_path))
        assert row.title == 'clip'
        assert row.state.get('compress') == StateChoices.unprocessed

    def test_failed_row_still_scheduled_under_skip(self, tmp_path):
        path = _media_file(tmp_path)
        md5 = calculate_md5(str(path))
        _terminal_row(md5, state=StateChoices.failed, dirname='/old')
        resolver = Resolver(Settings(compress={'duplicate_md5': 'skip'}))
        tasks = self._run(tmp_path, resolver)
        assert len(tasks) == 1

    def test_interrupted_progress_row_still_scheduled_under_skip(self, tmp_path):
        path = _media_file(tmp_path)
        md5 = calculate_md5(str(path))
        _terminal_row(md5, state=0.68, dirname='/old')
        resolver = Resolver(Settings(compress={'duplicate_md5': 'skip'}))
        tasks = self._run(tmp_path, resolver)
        assert len(tasks) == 1

    def test_query_failure_is_not_silently_empty(self, tmp_path):
        folder = Folder(str(tmp_path))
        failed = response.Result(code=response.ResultStatus.DATABASE_ERROR, msg='db down')
        with mock.patch.object(folder, 'query', return_value=failed):
            with pytest.raises(RuntimeError, match='db down'):
                folder.compress_row_candidates()


class TestWatchEvent:
    def _flush(self, tmp_path, path, policy, folder_override=None):
        folders = [{'path': str(tmp_path)}]
        if folder_override is not None:
            folders[0]['compress'] = {'duplicate_md5': folder_override}
        resolver = Resolver(Settings(compress={'duplicate_md5': policy}, watch={'folders': folders}))
        scheduler = _scheduler(resolver)
        with (
            mock.patch('base.media.BaseMedia.get_metadata', return_value={'streams': []}),
            mock.patch('src.schedulers.watcher.Folder.run___') as run,
        ):
            scheduler._flush_callback([str(path)], 'video', 1)
        return run

    @pytest.mark.parametrize('state', [StateChoices.finished, StateChoices.ignored])
    def test_skip_terminal_duplicate(self, tmp_path, state):
        original = _media_file(tmp_path, 'original.mp4')
        dup = _media_file(tmp_path, 'dup.mp4')
        md5 = calculate_md5(str(original))
        folder_dir = os.path.abspath(str(tmp_path))
        _terminal_row(md5, state=state, title='original', dirname=folder_dir)
        run = self._flush(tmp_path, dup, 'skip')
        run.assert_not_called()
        row = models.Media.get(md5=md5)
        assert row.dirname == folder_dir
        assert row.title == 'original'
        assert row.state.get('compress') == state

    @pytest.mark.parametrize('state', [StateChoices.finished, StateChoices.ignored])
    def test_reprocess_terminal_duplicate(self, tmp_path, state):
        path = _media_file(tmp_path)
        md5 = calculate_md5(str(path))
        _terminal_row(md5, state=state, title='old', dirname='/old')
        run = self._flush(tmp_path, path, 'reprocess')
        run.assert_called_once()
        assert len(run.call_args.kwargs['tasks']) == 1
        row = models.Media.get(md5=md5)
        assert row.dirname == os.path.realpath(str(tmp_path))
        assert row.title == 'clip'
        assert row.state.get('compress') == StateChoices.unprocessed

    def test_per_folder_override_wins_over_global(self, tmp_path):
        path = _media_file(tmp_path)
        md5 = calculate_md5(str(path))
        _terminal_row(md5, title='old', dirname='/old')
        run = self._flush(tmp_path, path, 'skip', folder_override='reprocess')
        run.assert_called_once()

    def test_failed_row_still_scheduled_under_skip(self, tmp_path):
        path = _media_file(tmp_path)
        md5 = calculate_md5(str(path))
        _terminal_row(md5, state=StateChoices.failed, dirname='/old')
        run = self._flush(tmp_path, path, 'skip')
        run.assert_called_once()

    def test_reprocess_probe_failure_settles_back_to_ignored(self, tmp_path):
        path = _media_file(tmp_path)
        md5 = calculate_md5(str(path))
        _terminal_row(md5, state=StateChoices.ignored, title='old', dirname='/old')
        resolver = Resolver(
            Settings(compress={'duplicate_md5': 'reprocess'}, watch={'folders': [{'path': str(tmp_path)}]})
        )
        scheduler = _scheduler(resolver)
        with (
            mock.patch('base.media.BaseMedia.get_metadata', side_effect=exceptions.NotMediaException(101, 'bad')),
            mock.patch('src.schedulers.watcher.Folder.run___') as run,
        ):
            scheduler._flush_callback([str(path)], 'video', 1)
        run.assert_not_called()
        row = models.Media.get(md5=md5)
        assert row.state.get('compress') == StateChoices.ignored
        assert row.dirname == os.path.realpath(str(tmp_path))


class TestWatchBacklog:
    def _feed(self, tmp_path, policy, folder_override=None):
        folders = [{'path': str(tmp_path)}]
        if folder_override is not None:
            folders[0]['compress'] = {'duplicate_md5': folder_override}
        scheduler = _scheduler(Resolver(Settings(compress={'duplicate_md5': policy}, watch={'folders': folders})))
        with mock.patch('src.schedulers.watcher.Folder.run___') as run:
            scheduler._feed_existing(str(tmp_path), 'video', 1)
        return run

    def test_skip_terminal_duplicate(self, tmp_path):
        original = _media_file(tmp_path, 'original.mp4')
        _media_file(tmp_path, 'dup.mp4')
        md5 = calculate_md5(str(original))
        folder_dir = os.path.abspath(str(tmp_path))
        _terminal_row(md5, title='original', dirname=folder_dir)
        run = self._feed(tmp_path, 'skip')
        run.assert_not_called()
        row = models.Media.get(md5=md5)
        assert row.dirname == folder_dir
        assert row.title == 'original'

    def test_reprocess_terminal_duplicate(self, tmp_path):
        path = _media_file(tmp_path)
        md5 = calculate_md5(str(path))
        _terminal_row(md5, title='old', dirname='/old')
        run = self._feed(tmp_path, 'reprocess')
        run.assert_called_once()
        assert len(run.call_args.kwargs['tasks']) == 1
        row = models.Media.get(md5=md5)
        assert row.dirname == os.path.realpath(str(tmp_path))
        assert row.title == 'clip'
        assert row.state.get('compress') == StateChoices.unprocessed

    def test_query_failure_does_not_kill_backlog(self, tmp_path):
        scheduler = _scheduler(
            Resolver(Settings(compress={'duplicate_md5': 'skip'}, watch={'folders': [{'path': str(tmp_path)}]}))
        )
        with (
            mock.patch('src.schedulers.watcher.Folder') as folder_cls,
            mock.patch('src.schedulers.watcher.logger.warning') as warn,
        ):
            folder_cls.return_value.compress_row_candidates.side_effect = RuntimeError('db down')
            scheduler._feed_existing(str(tmp_path), 'video', 1)
        warn.assert_called_once()
        assert 'db down' in str(warn.call_args[0])


@pytest.mark.parametrize(('policy', 'expected'), [('skip', 'QUERY_UNPROCESSED'), ('reprocess', 'QUERY_BY_FOLDER')])
def test_compress_row_candidates_chooses_sql_by_policy(tmp_path, policy, expected):
    folder = Folder(str(tmp_path), duplicate_policy_for=lambda _path: policy)
    with (
        mock.patch.object(folder, 'get_query_statement', wraps=folder.get_query_statement) as get_statement,
        mock.patch.object(folder, 'query', return_value=response.Result(0, data=[])),
    ):
        assert folder.compress_row_candidates() == []
    assert get_statement.call_args[0][0] == expected


def test_hot_reload_updates_duplicate_policy(tmp_path):
    folder = tmp_path / 'watched'
    folder.mkdir()
    cfg = tmp_path / 'config.toml'

    def write(policy: str):
        cfg.write_text(
            f'[watch]\n\n[[watch.folders]]\npath = "{folder.as_posix()}"\n\n[compress]\nduplicate_md5 = "{policy}"\n',
            encoding='utf-8',
        )

    write('skip')
    scheduler = WatcherScheduler()
    scheduler._config_is_toml = True
    scheduler._config_filepath = str(cfg)
    scheduler._config_mtime = 0.0
    scheduler._folders_file = None
    scheduler._folders_mtime = None
    scheduler._watches = {os.path.realpath(str(folder)): _Watch(mock.Mock(), False)}
    scheduler.observer = mock.Mock()

    scheduler._check_config_file_changes()
    assert scheduler._resolver.duplicate_md5_for(str(folder / 'x.mp4')) == 'skip'

    write('reprocess')
    scheduler._config_mtime = 0.0
    scheduler._check_config_file_changes()
    assert scheduler._resolver.duplicate_md5_for(str(folder / 'x.mp4')) == 'reprocess'


def test_cli_passes_duplicate_resolver_to_one_shot_compress(tmp_path):
    import cli

    cfg = tmp_path / 'config.toml'
    cfg.write_text('[compress]\nduplicate_md5 = "reprocess"\n', encoding='utf-8')
    args = argparse.Namespace(action='compress', watch=False, config=str(cfg), init_config=False, check_config=False)
    parser = mock.Mock()
    parser.parse_args.return_value = args
    core = mock.Mock(return_value='ok')
    with (
        mock.patch('cli.create_parser', return_value=parser),
        mock.patch('src.config_file.apply_database_path'),
        mock.patch.dict('src.schedulers.folder.SCHEDULERS', {'compress': mock.Mock(core=core)}),
    ):
        cli.main()
    resolver = core.call_args.kwargs['_duplicate_resolver']
    assert resolver.duplicate_md5_for('/any/file.mp4') == 'reprocess'
