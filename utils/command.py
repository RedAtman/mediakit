import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from typing import IO, List, Optional, Sequence, Type, Union

from config import CONFIG
from utils.file import read_tail
from utils.logger.text import one_line

from .process.parser import BaseStdoutParser, FollowingFile
from .progress import BaseProgress

logger = logging.getLogger()

MIN_DISK_GB = 1


__all__ = ['CommandExecutor']


def _progress_to_file(command: List[str], progress_path: str) -> List[str]:
    """把 `-progress pipe:1` 改写成写文件. 命令构造方仍照旧声明"逻辑目标=管道".

    换掉而不是新增开关: 管道的存在本身就是"daemon 一退编码就死"的根因, 没有理由
    再保留一条会 EPIPE 的路径.
    """
    rewritten = list(command)
    for index, token in enumerate(rewritten):
        if token == '-progress' and index + 1 < len(rewritten) and rewritten[index + 1] == 'pipe:1':
            rewritten[index + 1] = f'file:{progress_path}'
            break
    return rewritten


class ProgressMonitor:
    # 写进度失败 (磁盘满 / DB 打不开) 会按帧持续发生: 每帧一条会淹没日志, 不打就完全不可见.
    # 限流到每 60 秒一条, 状态挂在实例上 (每个 monitor/任务各自计数).
    _FAILURE_WARN_INTERVAL = 60.0

    def __init__(self, parser_class: Type[BaseStdoutParser], progress_list: Sequence[BaseProgress]) -> None:
        if not issubclass(parser_class, BaseStdoutParser):
            raise TypeError(f'parser_class must be BaseStdoutParser. but got {type(parser_class)}')
        self.parser_class = parser_class
        if not isinstance(progress_list, list):
            raise TypeError(f'progress_list must be list. but got {type(progress_list)}')
        if not all(isinstance(progress, BaseProgress) for progress in progress_list):
            raise TypeError(f'All progress in progress_list must be BaseProgress. but got {progress_list}')
        self.progress_list = progress_list
        self._failure_count = 0
        self._suppressed_count = 0
        self._last_failure_warn_at = -1e9

    def _report_progress_failure(self, progress: BaseProgress, err: BaseException) -> None:
        self._failure_count += 1
        now = time.monotonic()
        if now - self._last_failure_warn_at < self._FAILURE_WARN_INTERVAL:
            self._suppressed_count += 1
            return
        self._last_failure_warn_at = now
        failures, suppressed = self._failure_count, self._suppressed_count
        self._failure_count = 0
        self._suppressed_count = 0
        try:
            logger.warning(
                'Progress update failed for %s (%d failure(s), %d suppressed since last report): %s',
                type(progress).__name__,
                failures,
                suppressed,
                one_line(err),
            )
        except Exception:  # noqa: BLE001 — 日志链路自身也可能在 EMFILE 下失败
            pass

    def run(self, stdout: IO[str]):
        parser = self.parser_class(stdout)
        for current in parser.parse():
            for progress in self.progress_list:
                try:
                    progress.current = current
                except Exception as err:  # noqa: BLE001 — 一个进度后端出错不能杀掉读取循环
                    # 以前这里任何异常都会穿出 monitor.run 终止进度线程 (2026-12-25
                    # EMFILE 冻结 DB 进度数小时, 编码仍在跑); 瞬时故障后下一帧会自然续上.
                    self._report_progress_failure(progress, err)


class CommandExecutor:
    # Optional coordinator for dynamic CPU throttling.
    # Set by src/schedulers/folder.py::coordinator() the first time the task path asks for
    # it; it is also the only thing that scans /tmp/mediakit_cpu_*, so it must always exist.
    coordinator = None
    # 运行中任务登记器 (src.tasks.running 注入). 没注入就不脱手: 无人登记就无人收养.
    task_hooks = None

    @classmethod
    def run(
        cls,
        command: Union[List[str], str],
        monitor: Optional[ProgressMonitor] = None,
        mode='standard',
        timeout: Optional[float] = None,
    ):
        """Run shell command.

        Args:
            command (Union[List[str], str]): _description_
            monitor (Optional[ProgressMonitor], optional): _description_. Defaults to None.
            mode (str, optional): _description_. Defaults to "standard". Options: ["standard", "pipe"]
            timeout (Optional[float], optional): Max seconds to wait. Defaults to None (no timeout).

        Returns:
            _type_: _description_
        """
        if mode == 'pipe':
            return cls.pipe_execute(command)
        return cls.execute(command, monitor, timeout=timeout)

    @staticmethod
    def _check_disk_space(path: str = '.') -> None:
        try:
            usage = shutil.disk_usage(path)
            if usage.free < MIN_DISK_GB * (1024**3):
                raise RuntimeError(
                    f'Insufficient disk space: {usage.free / (1024**3):.1f}GB free (minimum: {MIN_DISK_GB}GB)'
                )
        except OSError:
            pass  # disk_usage may fail on some filesystems — proceed anyway

    @staticmethod
    def execute(
        command: Union[List[str], str], monitor: Optional[ProgressMonitor] = None, timeout: Optional[float] = None
    ):
        """Execute shell command.

        Args:
            command (Union[List[str], str]): [description]
            TODO: Constraint command type to List[str] or str
            progress_bar (Optional[ProgressBar], optional): [description]. Defaults to None.
            timeout (Optional[float], optional): Max seconds to wait for process. Defaults to None (no timeout).

        Raises:
            TypeError: [description]
            subprocess.CalledProcessError: [description]
            TimeoutError: [description]

        Returns:
            [type]: [description]
        """
        if not isinstance(command, (list, str)):
            raise TypeError(f'command must be list or str. but got {type(command)}')

        if isinstance(command, list):
            command = list(filter(lambda x: x != ' ', command))

        logger.info(
            'Process: %s, Thread: %s, Caller: %s:%s:%s, Command: %s',
            os.getpid(),
            threading.current_thread().name,
            # inspect.currentframe().f_code.co_name,
            sys._getframe().f_back.f_code.co_filename,
            sys._getframe().f_back.f_code.co_firstlineno,
            sys._getframe().f_back.f_code.co_name,
            ' '.join(command) if isinstance(command, list) else command,
        )
        coord = getattr(CommandExecutor, 'coordinator', None)

        CommandExecutor._check_disk_space()

        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, shell=isinstance(command, str), encoding='utf-8'
        ) as process:
            if coord:
                coord.attach(process.pid)
            try:
                if monitor and process.stdout:
                    monitor.run(process.stdout)
                _stdout, _stderr = process.communicate(timeout=timeout)
                stdout = _stdout.strip()

                if process.returncode != 0:
                    raise subprocess.CalledProcessError(process.returncode, command, output=stdout, stderr=_stderr)
                return stdout
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise TimeoutError(
                    f"Process '{' '.join(command) if isinstance(command, list) else command}' "
                    f'exceeded timeout of {timeout}s'
                ) from None
            finally:
                if coord:
                    coord.detach(process.pid)

    @staticmethod
    def task_dir() -> str:
        """长任务的进度/错误日志目录 (与 db/logs 同在 STATE_DIR 下)."""
        path = os.path.join(CONFIG.STATE_DIR, 'tasks')
        os.makedirs(path, exist_ok=True)
        return path

    @classmethod
    def run_detached(
        cls,
        command: List[str],
        monitor: Optional[ProgressMonitor],
        key: str,
        input_path: str,
        output_path: str,
        timeout: Optional[float] = None,
    ):
        """跑长任务 (ffmpeg) 而不把它的命脉拴在本进程上.

        与 `execute` 的区别就是三个字: **不建管道**. `-progress` 改成写文件, stderr
        也落文件, 子进程 `start_new_session=True` 自成会话 —— 于是 daemon 退出/重启
        不会再以 EPIPE 的形式把编码带死. 进度改从尾部追随那个文件.

        同时把 "谁在写哪个产出物" 登进 running_task: 这是下次启动能收养它的唯一凭据.
        正常情况下本进程仍会 `wait()` 到结束 (能拿到真实退出码), running_task 在退出时
        删除; 被收养的情形交给收养路径定案.
        """
        hooks = cls.task_hooks
        # 任务键会拼进文件名: 只接受 32 位十六进制 (媒体 md5). 其它情况 (测试替身、
        # 未来换了键的形态) 就退回同步路径, 不冒险把文件写到别处.
        if hooks is None or not (isinstance(key, str) and len(key) == 32 and all(c in '0123456789abcdef' for c in key)):
            # 没人登记运行中任务 = 之后也没人能收养, 那就别脱手, 走原来的同步路径.
            # 回落到公开入口 (而不是 execute), 调用方对 run 的替身/包装才照样生效.
            return cls.run(command, monitor, timeout=timeout)

        CommandExecutor._check_disk_space()
        task_dir = cls.task_dir()
        progress_path = os.path.join(task_dir, f'{key}.progress')
        stderr_path = os.path.join(task_dir, f'{key}.stderr')
        command = _progress_to_file(command, progress_path)
        coord = getattr(CommandExecutor, 'coordinator', None)
        logger.info('Detached task %s: %s', key, ' '.join(command))

        with open(stderr_path, 'wb') as stderr_file:
            with subprocess.Popen(
                command, stdout=subprocess.DEVNULL, stderr=stderr_file, start_new_session=True
            ) as process:
                try:
                    hooks.begin(
                        key=key,
                        input_path=input_path,
                        output_path=output_path,
                        pid=process.pid,
                        progress_path=progress_path,
                        stderr_path=stderr_path,
                    )
                except Exception:
                    # 登记不上就别留一个没人管的编码在后台: 杀掉再抛, 让上层按失败处理
                    process.kill()
                    process.wait()
                    raise
                if coord:
                    coord.attach(process.pid)
                try:
                    if monitor:
                        follower = FollowingFile(progress_path, lambda: process.poll() is None)
                        try:
                            monitor.run(follower)
                        except Exception:  # noqa: BLE001 — 进度坏了也不能把任务带崩
                            # 典型: 磁盘满 -> update_state 抛错 -> 穿透到这里的读取循环.
                            # 本进程仍是父进程, wait() 照样能拿到真实退出码, 所以只需
                            # 放弃"读进度", 继续等进程结束.
                            try:
                                logger.exception(
                                    'Progress monitoring failed for task %s; waiting for the process anyway', key
                                )
                            except Exception:  # noqa: BLE001 — EMFILE 下日志也可能抛; 不能替代/盖过原异常
                                pass
                        finally:
                            follower.close()
                    process.wait(timeout=timeout)
                    if process.returncode != 0:
                        raise subprocess.CalledProcessError(
                            process.returncode, command, output='', stderr=read_tail(stderr_path)
                        )
                    return ''
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise TimeoutError(f'Task {key} exceeded timeout of {timeout}s') from None
                finally:
                    if coord:
                        coord.detach(process.pid)
                    # 只有子进程真的结束了才注销登记: 否则 (例如 monitor 抛异常) 一个
                    # 还活着的编码会失去登记, 既没人收养, 也会被下一轮扫描当成未处理
                    # 再压一遍. 留着登记, 收养路径会接手.
                    if process.poll() is not None:
                        try:
                            hooks.forget(key)
                        except Exception as err:  # noqa: BLE001 — 清理失败不得覆盖任务结果
                            # 存储不可写: 保留登记让下次启动结账, 而不是从 finally 里
                            # 抛出把已完成的任务也判成失败 (与 adoption.settle 同口径).
                            # 这里故意不认具体异常类型: utils 不该知道 src 用 SQLAlchemy.
                            try:
                                logger.warning(
                                    'Cannot clear the registration of task %s (%s); keeping it for the next start',
                                    key,
                                    one_line(err),
                                )
                            except Exception:  # noqa: BLE001 — EMFILE 下日志也可能抛; 不能从 finally 盖过任务结果
                                pass

    @staticmethod
    def pipe_execute(command: Union[List[str], str]):
        """Execute shell command containing `|`."""
        assert '|' in command, f"command must contain '|'. but got {command}"
        if isinstance(command, str):
            command = command.split(' ')
        index = command.index('|')
        command1, command2 = command[:index], command[index + 1 :]
        process1 = subprocess.Popen(command1, stdout=subprocess.PIPE)
        process = subprocess.run(command2, stdin=process1.stdout, stdout=subprocess.PIPE)
        return process.stdout.decode('utf-8').strip()
