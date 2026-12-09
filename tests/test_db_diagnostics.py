"""库写失败时必须留下可判案的现场.

2026-12-08 有两次 `sqlite3.OperationalError: unable to open database file`, 但日志里
只有这一句 —— 已排除磁盘满与 fd 泄漏, 首因至今无法确定. 现在失败路径会打印
sqlite 错误名 / 文件是否存在 / 目录是否可写 / 当前 fd 数与上限.
"""

import re
import unittest.mock as mock

import pytest
from sqlalchemy.exc import OperationalError

from utils.db._sqlalchemy import Engine


def _engine(tmp_path) -> Engine:
    return Engine(str(tmp_path / 'db.db'))


def _can_open() -> OperationalError:
    return OperationalError('stmt', {}, Exception('unable to open database file'))


def test_get_session_logs_a_diagnosis_when_the_body_fails(tmp_path):
    engine = _engine(tmp_path)

    with mock.patch.object(engine, '_log_storage_diagnosis') as diagnosis:
        with pytest.raises(Exception):
            with engine.get_session():
                raise _can_open()

    diagnosis.assert_called_once()


def test_diagnosis_reports_the_fields_needed_to_identify_the_cause(tmp_path):
    engine = _engine(tmp_path)

    with mock.patch('utils.db.base.logger') as logger:
        engine._log_storage_diagnosis(_can_open())

    message, *args = logger.warning.call_args[0]
    rendered = message % tuple(args)
    for field in ('Storage diagnosis', 'db.db', 'file exists=', 'dir writable=', 'open_fds='):
        assert field in rendered, f'缺少 {field!r}: {rendered}'
    # limit 必须是真实读数: "limit=unknown" (resource 不可用) 说明 EMFILE 这条线索没拿到
    assert re.search(r'limit=-?\d+/-?\d+', rendered), f'limit 不是真实读数: {rendered}'


def test_a_vanished_row_is_not_reported_as_a_storage_failure(tmp_path):
    """行被删掉 (LookupError) 也走异常路径, 但"目录不可写"是假线索, 不能报."""
    engine = _engine(tmp_path)

    with mock.patch.object(engine, '_log_storage_diagnosis') as diagnosis:
        with pytest.raises(LookupError):
            with engine.get_session():
                raise LookupError('media row gone')

    diagnosis.assert_not_called()


def test_diagnosis_names_a_sqlite_code_when_available(tmp_path):
    engine = _engine(tmp_path)

    class _Orig(Exception):
        sqlite_errorname = 'SQLITE_CANTOPEN'

    err = OperationalError('stmt', {}, _Orig('unable to open database file'))

    with mock.patch('utils.db.base.logger') as logger:
        engine._log_storage_diagnosis(err)

    rendered = logger.warning.call_args[0][0] % tuple(logger.warning.call_args[0][1:])
    assert 'SQLITE_CANTOPEN' in rendered
