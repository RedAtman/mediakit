import logging
import os

import psutil

logger = logging.getLogger()


def get_child_processes(parent_pid):
    parent = psutil.Process(parent_pid)
    children = parent.children(recursive=True)
    return children


def is_process_alive(pid: int) -> bool:
    """信号 0 探活: 只做错误检查, 不投递信号.

    两个容易误判的分支:
    - 权限拒绝算活着 (进程存在, 只是不归我们管);
    - 僵尸进程 (defunct) 也算活着 —— 它还在进程表里, 调用方不是它的父进程,
      无权也不该 reap.

    同一份语义有三个使用者 (pid 文件判活、节流器探活), 复制成三份迟早会漂移.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
