import glob
import hashlib
import logging
import os
import shutil
import subprocess
import sys
from typing import Any

__all__ = ['calculate_md5', 'change_file_extension', 'preserve_file_metadata', 'read_tail', 'soft_remove']

logger = logging.getLogger()

# macOS 上 Finder 的 "Where from" / 标签 来自文件系统 xattr, 不在文件内容里.
# 只拷白名单; 绝不拷 com.apple.quarantine (会重新给产物打隔离属性) 或 com.dropbox.attrs
# (Dropbox 自己的同步元数据).
_MACOS_XATTR_WHITELIST = (
    'com.apple.metadata:kMDItemWhereFroms',
    'com.apple.metadata:_kMDItemUserTags',
    'com.apple.FinderInfo',
)

# Linux 上对应的用户元信息是 user.* 命名空间里的 xdg 约定项 (浏览器/wget 给下载文件
# 打的来源 URL 等). 只拷白名单: security.* / system.* 之类权限与安全标记不碰.
_LINUX_XATTR_WHITELIST = ('user.xdg.origin.url', 'user.xdg.referrer.url', 'user.xdg.comment', 'user.xdg.tags')


# 1 MiB 分块: 整文件 read() 会让扫描期峰值 RSS 等于最大文件尺寸
# (实测 512MB 文件把峰值从 19MB 抬到 532MB, 真实媒体库上看到过 9.4GB)
MD5_CHUNK_SIZE = 1024 * 1024


def calculate_md5(file_path: str) -> str:
    """Calculate the MD5 sum of a file, streaming it in chunks."""
    md5 = hashlib.md5()
    with open(file_path, 'rb') as file:
        for chunk in iter(lambda: file.read(MD5_CHUNK_SIZE), b''):
            md5.update(chunk)
    return md5.hexdigest()


def change_file_extension(folder: str | None = None, old_ext: str | None = None, ext: str | None = None, **kwargs: Any):
    if not folder or not old_ext or not ext:
        raise ValueError('folder, old_ext, ext must be provided')
    # Create a case-insensitive glob pattern: samples/*.[mM][pP][44]
    old_ext_pattern = ''.join([f'[{c.lower()}{c.upper()}]' for c in old_ext])
    pathname_pattern: str = os.path.join(folder, f'*.{old_ext_pattern}')
    result: dict[str, Any] = {}
    for filename in glob.glob(pathname_pattern):
        base = os.path.splitext(filename)[0]
        os.rename(filename, base + f'.{ext}')
        result[filename] = base + f'.{ext}'
    return result


def preserve_file_metadata(source: str, target: str) -> None:
    """把源文件的 mtime 与白名单 xattr 拷到产物上.

    ffmpeg 写出的是一个全新文件: Finder 里的 Modified / Where from / 标签 都会消失.
    这些是"文件层"信息, 容器标签带不过去. birthtime (Created) 没有标准 API 可设,
    所以只能保 mtime.
    """
    if not source or not target or not os.path.exists(source) or not os.path.exists(target):
        return
    try:
        stat = os.stat(source)
        os.utime(target, (stat.st_atime, stat.st_mtime))
    except OSError as err:
        logger.warning('Cannot copy timestamps from %s to %s: %s', source, target, err)
    if sys.platform not in ('darwin',) and not sys.platform.startswith('linux'):
        # Windows 没有 POSIX xattr (NTFS 的 Zone.Identifier 是"来自互联网"的安全标记,
        # 和 macOS quarantine 一样故意不拷); 只保 mtime.
        return
    # 整个 xattr 段都要自己吞异常: 调用方在编码成功路径上, 拷不上属性不应该把任务变成失败
    try:
        _copy_xattrs(source, target)
    except OSError as err:
        logger.warning('Cannot copy xattrs from %s to %s: %s', source, target, err)


def _copy_xattrs(source: str, target: str) -> None:
    """按平台拷白名单 xattr.

    macOS 的 Python 没有 os.getxattr/os.setxattr, 走 /usr/bin/xattr CLI (hex 传输);
    Linux 有 os.getxattr/os.setxattr, 直接用, 不支持 user xattr 的文件系统静默跳过.
    其他平台 (Windows 无 POSIX xattr) 什么也不做.
    """
    if sys.platform == 'darwin':
        for name in _MACOS_XATTR_WHITELIST:
            read = subprocess.run(['/usr/bin/xattr', '-px', name, source], capture_output=True, text=True, check=False)
            if read.returncode != 0:  # 源文件没有这个属性
                continue
            # -px 输出的是用空格/换行分隔的 hex, -wx 不认这些空白
            value = ''.join(read.stdout.split())
            if not value:
                continue
            written = subprocess.run(
                ['/usr/bin/xattr', '-wx', name, value, target], capture_output=True, text=True, check=False
            )
            if written.returncode != 0:
                logger.warning('Cannot copy xattr %s from %s to %s: %s', name, source, target, written.stderr)
        return
    if not sys.platform.startswith('linux'):
        return
    getxattr = getattr(os, 'getxattr', None)
    setxattr = getattr(os, 'setxattr', None)
    if getxattr is None or setxattr is None:
        return
    for name in _LINUX_XATTR_WHITELIST:
        try:
            value = getxattr(source, name)
        except OSError:
            continue  # 源文件没有这个属性 (或该文件系统不支持 user xattr)
        try:
            setxattr(target, name, value)
        except OSError as err:
            logger.warning('Cannot copy xattr %s from %s to %s: %s', name, source, target, err)


def soft_remove(file_path: str) -> None:
    basedir, filename = os.path.split(file_path)
    remove_folder = os.path.join(basedir, '.removed')
    if not os.path.exists(remove_folder):
        os.makedirs(remove_folder)
    shutil.move(file_path, os.path.join(remove_folder, filename))


if __name__ == '__main__':
    # change_file_extension(folder="samples", old_ext="mp4", ext="avi")
    # soft_remove("samples/zh.mp4")
    print(calculate_md5('README.md'))


def read_tail(path: str, limit: int = 4096) -> str:
    """读文件末尾 limit 字节 (容错: 文件不存在返回空串).

    用途都是"看现场": ffmpeg 的错误现场在 stderr 末尾, 是否跑完的凭据在 progress 末尾.
    整文件读进来纯属浪费, 媒体日志动辄几十 MB.
    """
    try:
        with open(path, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            return handle.read().decode('utf-8', errors='replace')
    except OSError:
        return ''
