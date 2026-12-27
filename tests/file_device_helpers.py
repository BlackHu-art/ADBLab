"""在不接触设备的情况下保留设备文件名原始字节。"""

import errno
import os
from pathlib import Path

from models.file_explorer_worker import CommandRunner


def create_device_file(monkeypatch, raw_path: bytes, content: bytes) -> bytes:
    """优先创建原始名称。APFS 拒绝非法 UTF-8 时只在设备输出边界替换该名称。"""
    try:
        stream = open(raw_path, "xb")
    except OSError as exc:
        if exc.errno != errno.EILSEQ or not raw_path.endswith(b"\xff"):
            raise
    else:
        with stream:
            stream.write(content)
        return raw_path

    local_path = raw_path[:-1] + b"-raw-byte-fixture"
    with open(local_path, "xb") as stream:
        stream.write(content)
    capture = CommandRunner.run_to_file

    def capture_device_bytes(argv, output_path, **kwargs):
        result = capture(argv, output_path, **kwargs)
        assert result.success
        output = Path(output_path)
        data = output.read_bytes()
        local_name = os.path.basename(local_path)
        assert data.count(local_name) == 1
        output.write_bytes(data.replace(local_name, os.path.basename(raw_path)))
        return result

    monkeypatch.setattr(CommandRunner, "run_to_file", capture_device_bytes)
    return local_path
