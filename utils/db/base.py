import abc
from contextlib import contextmanager
import logging
import os
from typing import Any, Dict, Generator, Type

from sqlalchemy import MetaData, TextClause
from sqlalchemy.engine import Engine
from sqlalchemy.engine.base import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.sql.expression import Update
from sqlalchemy.sql.selectable import Select

logger = logging.getLogger()


def _nofile_limit() -> str:
    """当前进程的 RLIMIT_NOFILE (软/硬), 用于判断瞬时 EMFILE."""
    try:
        import resource  # noqa: PLC0415 — 只在诊断路径上用

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        return f'{soft}/{hard}'
    except ImportError, OSError, ValueError:
        return 'unknown'


class BaseEngine(abc.ABC):
    engine: Engine
    metadata: MetaData
    conn: Connection
    session: Type[Session]

    @abc.abstractmethod
    def query__(self, statement: Select[Any] | Update | str | TextClause, params: Dict[str, Any] = {}):
        pass

    def __init__(self, database: str, metadata: MetaData | None = None):
        self.database: str = database
        # 由调用方注入: utils/ 不该知道 src/ 里有哪些表
        self.metadata = metadata

    @contextmanager
    def get_session(self) -> Generator[Session, None, None]:
        session = self.session()
        if not isinstance(session, Session):
            raise TypeError(f'Expected Session, got {type(session)}')
        try:
            yield session
        except Exception as err:
            logger.warning('session.rollback()')
            session.rollback()
            logger.error(err)
            # 先回滚、再把原错误记下来, 然后才诊断 (诊断只负责补充现场, 不承诺不抛错).
            # 只诊断像存储故障的错误 (SQLAlchemyError/OSError): 行被删掉 (MediaRowMissing,
            # 是 LookupError) 也走这条路径, 那时 "目录不可写" 是假线索. 用类型判断而不是
            # 只看 .orig, 因为连接池等超时 (sqlalchemy.exc.TimeoutError) 没有 .orig.
            if getattr(err, 'orig', None) is not None or isinstance(err, (SQLAlchemyError, OSError)):
                # 只在失败路径执行: 游标卡住的原因 (SQLITE_CANTOPEN? 瞬时 EMFILE? 目录不可写?)
                # 必须能在一次日志里看出来 —— 2026-12-08 的两次 "unable to open database file"
                # 至今没有首因, 就是因为现场什么都没记
                self._log_storage_diagnosis(err)
            raise err
        finally:
            session.close()

    def _log_storage_diagnosis(self, err: BaseException) -> None:
        """把"写不进去为什么"压成一行 WARNING (只在异常路径跑, 常态零开销)."""
        orig = getattr(err, 'orig', None)
        code = getattr(orig, 'sqlite_errorname', None) or type(err).__name__
        try:
            open_fds = len(os.listdir('/dev/fd'))
        except OSError:
            open_fds = -1
        path = self.database.split('sqlite:///', 1)[-1]
        directory = os.path.dirname(os.path.abspath(path))
        logger.warning(
            'Storage diagnosis: %s on %s (file exists=%s, dir writable=%s, open_fds=%d, limit=%s)',
            code,
            path,
            os.path.exists(path),
            os.access(directory, os.W_OK),
            open_fds,
            _nofile_limit(),
        )

    def query(self, statement: Select[Any] | Update | str | TextClause, params: Dict[str, Any] = {}):
        return self.query__(statement, params)
