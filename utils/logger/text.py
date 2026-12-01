"""Log-friendly rendering of exception objects.

`str(SQLAlchemyError)` 是三行的: 首行摘要 + `[SQL: ...]` + 一个文档链接. 直接塞进
`logger.warning('...: %s', err)` 会让每条运维告警变成三行, 既难 grep 也淹没日志.
"""

__all__ = ['one_line']


def one_line(err: BaseException, limit: int = 160) -> str:
    """把异常压成一行: 取首行并截断."""
    text = str(err).strip()
    first = text.splitlines()[0] if text else type(err).__name__
    return first if len(first) <= limit else first[: limit - 1] + '…'
