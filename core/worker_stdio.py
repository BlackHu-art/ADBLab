"""为专用 worker 恢复 Windows 输出管道，并统一父子进程的 UTF-8 文本协议。"""

from __future__ import annotations

import ctypes
import os
import sys
from typing import TextIO


def _open_windows_pipe(name: str) -> TextIO:
    """只拥有不可继承的副本；分阶段失败时由当前所有者释放资源。"""
    if sys.platform != "win32":
        raise OSError("Windows worker output is unavailable on this platform")
    import _winapi
    import msvcrt

    reading = name == "stdin"
    if reading:
        code = _winapi.STD_INPUT_HANDLE
    else:
        code = _winapi.STD_OUTPUT_HANDLE if name == "stdout" else _winapi.STD_ERROR_HANDLE
    original = _winapi.GetStdHandle(code)
    if original in (None, 0, -1, ctypes.c_void_p(-1).value):
        raise OSError(f"worker {name} pipe is unavailable")
    process = _winapi.GetCurrentProcess()
    duplicate = _winapi.DuplicateHandle(
        process, original, process, 0, False, _winapi.DUPLICATE_SAME_ACCESS,
    )
    try:
        flags = (os.O_RDONLY if reading else os.O_WRONLY) | os.O_BINARY
        descriptor = msvcrt.open_osfhandle(duplicate, flags)
    except BaseException:
        _winapi.CloseHandle(duplicate)
        raise
    try:
        # CRT 已拥有副本；文本层再接管描述符，不能再次 CloseHandle。
        return os.fdopen(descriptor, "r" if reading else "w", buffering=1, encoding="utf-8")
    except BaseException:
        os.close(descriptor)
        raise


def _open_windows_output(name: str) -> TextIO:
    """为安装维护诊断恢复已有外部输出管道。"""
    return _open_windows_pipe(name)


def prepare_worker_stdio(*, with_input: bool = False) -> None:
    """在解析参数和导入日志前准备输出，双向协议可显式恢复 stdin，保留已有注入流。

    windowed Windows worker 缺少 Python 流时必须存在真实标准句柄；缺失或
    无法包装时直接失败，避免采集继续运行却丢失输出。成功安装的流由 sys
    持有至解释器退出，使异常和日志收尾仍可输出；重复调用不创建新的句柄。
    """
    for name in (("stdout", "stderr", "stdin") if with_input else ("stdout", "stderr")):
        stream = getattr(sys, name)
        if stream is None and sys.platform == "win32":
            stream = _open_windows_pipe(name)
            setattr(sys, name, stream)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", line_buffering=True)
