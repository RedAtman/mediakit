from datetime import datetime
import logging
from typing import Union, Unpack

from sqlalchemy import Column, DateTime, String
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects.sqlite import JSON
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import declarative_base

from src import schemas
from src.duplicate_policy import DEFAULT_DUPLICATE_MD5, skip_terminal_duplicate
from src.models._session import session as model_session
from src.models._type import MediaParams
from utils import response

logger = logging.getLogger()

__all__ = ['Base', 'Media', 'MediaRowMissing']

Base = declarative_base()


class MediaRowMissing(LookupError):
    """状态要写的行已经不存在 (被删除或被清理).

    单独一个类型而不是直接用 LookupError: 后者还覆盖 KeyError/IndexError/
    StopIteration, 拿它当"存储故障"会吞掉我们自己代码里的编程错误.
    """


class Media(Base):
    md5 = Column(String, primary_key=True, nullable=False)
    title = Column(String, nullable=False)
    ext = Column(String, nullable=False, default='')
    dirname = Column(String, nullable=False)
    # created_at = Column(DateTime, default=datetime.utcnow, read_only=True)
    _created_at = Column('created_at', DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=None, nullable=True)
    # 新行不带任何 action 的 key: 只有真跑过的 action 才会写进来
    state = Column(JSON, default=dict, nullable=False)

    @hybrid_property
    def created_at(self):
        """Make created_at read-only"""
        return self._created_at

    __tablename__ = 'media'

    __table_args__ = (
        # UniqueConstraint('id', 'name', name='uix_id_name'),
        # Index('ix_id_name', 'name', 'email'),
    )

    def __str__(self) -> str:
        return f'<{self.__class__.__name__}({self.__dict__})>'

    # def model_dump_json(self):
    #     return schemas.Media(**self.model_dump()).json()

    @property
    def path(self):
        if self.ext:
            return f'{self.dirname}/{self.title}.{self.ext}'
        return f'{self.dirname}/{self.title}'

    @classmethod
    def get(cls, **kwargs: Unpack[MediaParams]):
        with model_session(Base.metadata) as session:
            instance = session.query(cls).filter_by(**kwargs).first()
            return instance

    def is_compress_terminal(self) -> bool:
        """True when compress reached a terminal state: finished or ignored."""
        return (self.state or {}).get('compress') in (schemas.StateChoices.finished, schemas.StateChoices.ignored)

    @classmethod
    def get_or_create(cls, duplicate_policy: str = DEFAULT_DUPLICATE_MD5, **kwargs: Unpack[MediaParams]):
        md5 = kwargs.get('md5')
        if not md5:
            raise ValueError('md5 is required for get_or_create')
        with model_session(Base.metadata) as session:
            instance = session.query(cls).filter_by(md5=md5).first()
            if instance:
                terminal = instance.is_compress_terminal()
                if terminal and skip_terminal_duplicate(duplicate_policy):
                    # skip: 终态重复项不得改动行 (title/dirname/ext 保持指向原文件)
                    return instance
                changed = False
                for key in ('title', 'dirname', 'ext'):
                    if key in kwargs and getattr(instance, key) != kwargs[key]:
                        setattr(instance, key, kwargs[key])
                        changed = True
                if terminal:
                    # reprocess: 搬迁行位置的同时重置状态, 避免元数据探测失败/任务未建时
                    # 留下一个指向未压缩新文件的终态行.
                    state = dict(instance.state or {})
                    state['compress'] = schemas.StateChoices.unprocessed
                    instance.state = schemas.State(**state).dump()
                    changed = True
                if changed:
                    instance.updated_at = datetime.utcnow()
                    session.add(instance)
                    session.commit()
            else:
                instance = cls(**kwargs)
                session.add(instance)
                try:
                    session.commit()
                except Exception as exc:
                    logger.error(f'{exc}, MD5: {md5}')
                    session.rollback()
            return instance

    def update_state(self, key: str, val: Union[int, float]):
        """把一个 action 的状态写进这一行.

        **不读 self 的任何属性**: 调用方手里的对象可能早已 detached + expired ——
        任何时候一次写库失败, `get_session()` 的 rollback 就会把该会话里对象的属性
        全部 expire, 而这个对象要一直活到任务结束. 实测 (2026-12-08) 一次
        "unable to open database file" 之后, 同一个任务连续 4 小时 161 次写库全部抛
        DetachedInstanceError, 进度永远冻结, 终态也写不进去. 主键从实例身份里取,
        不需要 refresh, 其余全在会话内按主键重新取行.
        """
        identity = sa_inspect(self).identity
        md5 = identity[0] if identity else self.md5

        with model_session(Base.metadata) as session:
            row = session.get(Media, md5)
            if row is None:
                raise MediaRowMissing(f'media row {md5} no longer exists')
            state: dict = dict(row.state or {})
            state[key] = val
            row.state = schemas.State(**state).dump()
            session.commit()
            # 赋值不会触发 refresh, 让调用方手里的对象跟上最新值
            self.state = row.state
            logger.debug('update_state: committed, md5=%s, state=%s', md5, row.state)
            return response.Result(code=0, data={'media': row})

    def delete(self):
        with model_session(Base.metadata) as session:
            session.delete(self)
            session.commit()
            return response.Result(code=0, data={'media': self})
