"""Single owner for the duplicate-md5 policy vocabulary and terminal-state rule."""

from typing import Literal

__all__ = ['DEFAULT_DUPLICATE_MD5', 'DuplicateMd5Policy', 'skip_terminal_duplicate']

DuplicateMd5Policy = Literal['skip', 'reprocess']
DEFAULT_DUPLICATE_MD5: DuplicateMd5Policy = 'skip'


def skip_terminal_duplicate(policy: str) -> bool:
    """Whether a terminal (finished/ignored) duplicate row must be skipped."""
    return policy != 'reprocess'
