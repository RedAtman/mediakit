"""The engine's session for a model module, with this metadata attached.

Engine 不 import 具体模型, 所以元数据由模型侧补齐. 两个模型模块 (media /
running_task) 都要用同一套逻辑, 复制两份必然漂移, 因此单独放在这里.
"""

from contextlib import contextmanager
from typing import Generator

from sqlalchemy.orm import Session

from src import db


@contextmanager
def session(metadata) -> Generator[Session, None, None]:
    engine = db.DatabaseEngine.engine()
    if engine.metadata is None:
        engine.metadata = metadata
    with engine.get_session() as session_:
        yield session_
