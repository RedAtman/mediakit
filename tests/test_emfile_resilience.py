"""EMFILE (fd 耗尽) 下的自保回归: 日志/诊断不得二次抛错, 进度线程不得被单次异常杀掉.

2026-12-25 事故: daemon 持有 2554 fd (232 个 FSEvents watch, 软限 2560) -> SQLite
unable to open database file -> 日志 RelPathFilter 的 getcwd 在 EMFILE 下抛错 ->
rollback/诊断被跳过 -> 异常穿透 ProgressMonitor.run, 监视线程终止, DB 进度冻结数小时.
"""

import logging
import os
import unittest.mock as mock

import pytest
from sqlalchemy.orm import Session

import cli
import src.progress as progress
from utils.command import ProgressMonitor
from utils.db.base import BaseEngine
from utils.logger.filters import RelPathFilter
from utils.process.parser import BaseStdoutParser
from utils.progress import BaseProgress


class _Engine(BaseEngine):
    def query__(self, statement, params={}):
        pass


def test_relpath_filter_does_not_call_getcwd_for_relative_paths():
    record = logging.LogRecord('x', logging.ERROR, './utils//logger/filters.py', 1, 'msg', (), None)
    with mock.patch('os.getcwd', side_effect=OSError(24, 'Too many open files')):
        assert RelPathFilter().filter(record) is True
    assert getattr(record, 'relpath') == os.path.join('utils', 'logger', 'filters.py')


def test_relpath_filter_falls_back_when_cwd_was_unavailable(monkeypatch):
    abs_path = os.path.join(os.getcwd(), 'src', 'progress.py')
    record = logging.LogRecord('x', logging.ERROR, abs_path, 1, 'msg', (), None)
    monkeypatch.setattr('utils.logger.filters._CWD', None)
    with mock.patch('os.getcwd', side_effect=OSError(24, 'Too many open files')):
        assert RelPathFilter().filter(record) is True
    assert getattr(record, 'relpath') == abs_path


def test_relpath_filter_does_not_call_getcwd_for_absolute_paths():
    abs_path = os.path.join(os.getcwd(), 'src', 'progress.py')
    record = logging.LogRecord('x', logging.ERROR, abs_path, 1, 'msg', (), None)
    with mock.patch('os.getcwd', side_effect=OSError(24, 'Too many open files')):
        assert RelPathFilter().filter(record) is True
    assert getattr(record, 'relpath') == os.path.join('src', 'progress.py')


def test_report_write_failure_survives_a_failing_logger():
    progress._failure_count = 0
    progress._last_failure_warn_at = -1e9
    err = OSError(24, 'Too many open files')
    with mock.patch.object(progress.logger, 'warning', side_effect=err):
        progress._report_write_failure(err)  # must not raise
    progress._failure_count = 0
    progress._last_failure_warn_at = -1e9


class _FakeParser(BaseStdoutParser):
    def parse(self):
        yield from (10, 20, 30)


class _BoomOnceProgress(BaseProgress):
    def __init__(self):
        super().__init__(total=100)
        self.seen: list[float] = []
        self.fail_first = True

    def __after_percent_change__(self, value: float):
        self.seen.append(value)
        if self.fail_first:
            self.fail_first = False
            raise OSError(24, 'Too many open files')


class _AlwaysFailProgress(BaseProgress):
    def __init__(self):
        super().__init__(total=100)

    def __after_percent_change__(self, value: float):
        raise OSError(24, 'Too many open files')


def test_progress_monitor_throttles_failure_warnings():
    p = _AlwaysFailProgress()
    monitor = ProgressMonitor(_FakeParser, [p])
    with mock.patch('utils.command.logger.warning') as warning:
        monitor.run(mock.Mock())
    assert warning.call_count == 1
    assert '_AlwaysFailProgress' in str(warning.call_args)


def test_progress_monitor_keeps_reading_after_a_backend_error():
    p = _BoomOnceProgress()
    monitor = ProgressMonitor(_FakeParser, [p])
    with mock.patch('utils.command.logger.warning', side_effect=OSError(24, 'Too many open files')):
        monitor.run(mock.Mock())
    assert p.seen == [pytest.approx(0.1), pytest.approx(0.2), pytest.approx(0.3)]


def test_get_session_rolls_back_even_when_logging_raises():
    engine = _Engine('sqlite:///x.db')
    session = mock.Mock(spec=Session)
    boom = OSError(24, 'Too many open files')
    with (
        mock.patch.object(engine, 'session', return_value=session, create=True),
        mock.patch('utils.db.base.logger.warning', side_effect=boom),
        mock.patch('utils.db.base.logger.error', side_effect=boom),
    ):
        with pytest.raises(RuntimeError, match='boom'):
            with engine.get_session():
                raise RuntimeError('boom')
    session.rollback.assert_called_once()
    session.close.assert_called_once()


def test_get_session_reraises_original_when_rollback_raises():
    engine = _Engine('sqlite:///x.db')
    session = mock.Mock(spec=Session)
    session.rollback.side_effect = OSError(24, 'Too many open files')
    with (
        mock.patch.object(engine, 'session', return_value=session, create=True),
        mock.patch('utils.db.base.logger.warning'),
        mock.patch('utils.db.base.logger.error'),
    ):
        with pytest.raises(RuntimeError, match='boom'):
            with engine.get_session():
                raise RuntimeError('boom')
    session.rollback.assert_called_once()
    session.close.assert_called_once()


def test_get_session_reraises_original_when_diagnosis_raises():
    engine = _Engine('sqlite:///x.db')
    session = mock.Mock(spec=Session)
    original = OSError(24, 'Too many open files')
    with (
        mock.patch.object(engine, 'session', return_value=session, create=True),
        mock.patch('utils.db.base.logger.warning'),
        mock.patch('utils.db.base.logger.error'),
        mock.patch.object(engine, '_log_storage_diagnosis', side_effect=OSError(24, 'diagnosis failed')),
    ):
        with pytest.raises(OSError, match='Too many open files') as excinfo:
            with engine.get_session():
                raise original
    assert excinfo.value is original
    session.close.assert_called_once()


def test_storage_diagnosis_does_not_need_getcwd(tmp_path):
    engine = _Engine(str(tmp_path / 'db.db'))
    with (
        mock.patch('os.getcwd', side_effect=OSError(24, 'Too many open files')),
        mock.patch('utils.db.base.logger.warning') as warn,
    ):
        engine._log_storage_diagnosis(OSError(24, 'Too many open files'))
    warn.assert_called_once()


def test_raise_nofile_limit_bumps_a_low_soft_limit():
    try:
        import resource
    except ImportError:
        pytest.skip('resource module unavailable')
    with (
        mock.patch('resource.getrlimit', return_value=(2560, resource.RLIM_INFINITY)),
        mock.patch('resource.setrlimit') as setrlimit,
    ):
        cli._raise_nofile_limit(10240)
    setrlimit.assert_called_once_with(resource.RLIMIT_NOFILE, (10240, resource.RLIM_INFINITY))


def test_raise_nofile_limit_never_lowers_an_existing_limit():
    try:
        import resource
    except ImportError:
        pytest.skip('resource module unavailable')
    with (
        mock.patch('resource.getrlimit', return_value=(65536, resource.RLIM_INFINITY)),
        mock.patch('resource.setrlimit') as setrlimit,
    ):
        cli._raise_nofile_limit(10240)
    setrlimit.assert_not_called()


def test_raise_nofile_limit_clamps_to_a_finite_hard_limit():
    try:
        import resource
    except ImportError:
        pytest.skip('resource module unavailable')
    with mock.patch('resource.getrlimit', return_value=(256, 1024)), mock.patch('resource.setrlimit') as setrlimit:
        cli._raise_nofile_limit(10240)
    setrlimit.assert_called_once_with(resource.RLIMIT_NOFILE, (1024, 1024))


def test_raise_nofile_limit_does_nothing_when_soft_limit_is_unlimited():
    try:
        import resource
    except ImportError:
        pytest.skip('resource module unavailable')
    with (
        mock.patch('resource.getrlimit', return_value=(resource.RLIM_INFINITY, resource.RLIM_INFINITY)),
        mock.patch('resource.setrlimit') as setrlimit,
    ):
        cli._raise_nofile_limit(10240)
    setrlimit.assert_not_called()


def test_main_raises_nofile_limit_before_dispatch():
    args = mock.Mock(init_config=False, check_config=False, action=None)
    with (
        mock.patch.object(cli, '_raise_nofile_limit') as raise_limit,
        mock.patch.object(cli, 'create_parser') as create_parser,
    ):
        create_parser.return_value.parse_args.return_value = args
        with pytest.raises(SystemExit):
            cli.main()
    raise_limit.assert_called_once()
