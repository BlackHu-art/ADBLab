"""冻结页面数据，按需追加设备诊断，原子发布文本或 ZIP。"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from zipfile import ZIP_DEFLATED, ZipFile

from .devices import CollectionError, LogTarget, collect
from .recording import recorded_lines, redact

if TYPE_CHECKING:
    from _adblab_native import LogSnapshot

TimedRows = tuple[tuple[float, str], ...]
ATTACHMENTS = {
    "history": "系统日志", "crash": "崩溃报告", "screenshot": "截图",
    "anr": "ANR", "bugreport": "Bugreport",
}


def timestamp(value: float) -> str:
    """时间统一用主机本地时间，保留毫秒以便对照复现操作。"""
    return datetime.fromtimestamp(value).isoformat(sep=" ", timespec="milliseconds")


@dataclass(frozen=True)
class ExportRequest:
    """后台任务仅接收不可变快照，不从工作线程回读控件或当前选中的设备。"""

    kind: str
    targets: tuple[LogTarget, ...] = ()
    cache: TimedRows = ()
    visible: tuple[str, ...] = ()
    files: tuple[Path, ...] = ()
    start: float = 0
    end: float = float("inf")
    mask: bool = False
    include_cache: bool = False
    attachments: tuple[str, ...] = ()
    since: int = 0
    application: str = ""
    filters: str = ""
    display_drops: int = 0
    storage_drops: int = 0
    snapshot: LogSnapshot | None = None

    def lines(self, cancelled: Callable[[], bool]) -> Iterable[str]:
        """缓存与持续分卷分别查询，避免重叠记录被拼接两遍。"""
        if self.kind == "visible":
            if self.snapshot is not None:
                return _snapshot_lines(self.snapshot, cancelled)
            return self.visible
        if self.kind == "recorded":
            return recorded_lines(self.files, self.start, self.end, cancelled)
        return (line for t, line in self.cache if self.start <= t <= self.end)


def _snapshot_lines(snapshot: LogSnapshot, cancelled: Callable[[], bool]) -> Iterable[str]:
    """只在写入线程将点击时的原文分批转换为 Python 字符串。"""
    for start in range(0, snapshot.count(), 256):
        _check(cancelled)
        yield from snapshot.lines(start, 256)


def _check(cancelled: Callable[[], bool]) -> None:
    if cancelled():
        raise InterruptedError


def _session(archive: ZipFile, request: ExportRequest) -> None:
    target = request.targets[0]
    mask = redact if request.mask else str
    interval = "无缓存"
    if request.cache:
        interval = f"{timestamp(request.cache[0][0])} 至 {timestamp(request.cache[-1][0])}"
    archive.writestr("设备信息.txt", mask(
        f"{target.tag}\n机型 {target.model or '未知'}\n系统 {target.version or '未知'}"
    ))
    archive.writestr("应用信息.txt", mask(f"当前采集范围 {request.application or '全部应用'}"))
    archive.writestr("采集信息.txt", mask(
        f"主机接收时间 {interval}\n{request.filters}\n"
        f"缓存 {len(request.cache)} 行，匹配 {len(request.visible)} 行\n"
        f"界面限流丢弃 {request.display_drops} 行，持续保存丢弃 {request.storage_drops} 行\n"
        "缓存可能包含本次切换应用前的记录。另选的设备附件保留原始内容。"
    ))
    archive.writestr("筛选日志.txt", mask("\n".join(request.visible)))
    if request.include_cache:
        archive.writestr("实时日志.txt", mask("\n".join(line for _, line in request.cache)))


def _archive(
    request: ExportRequest, path: Path, folder: Path, cancelled: Callable[[], bool],
) -> str:
    if not request.targets:
        raise CollectionError("未选择设备")
    failures: list[str] = []
    successes = 0
    with ZipFile(path, "w", ZIP_DEFLATED, compresslevel=3) as archive:
        if request.kind == "diagnostic":
            _session(archive, request)
        for index, target in enumerate(request.targets, 1):
            prefix = f"{index:02d}_{target.tag}/" if len(request.targets) > 1 else ""
            for kind in request.attachments:
                _check(cancelled)
                subdir = folder / f"{index}_{kind}"
                label = ATTACHMENTS[kind]
                try:
                    paths = collect(target, kind, subdir, request.since, cancelled)
                except InterruptedError:
                    raise
                except (CollectionError, OSError) as exc:
                    message = str(exc) if isinstance(exc, CollectionError) else "无法写入或启动工具"
                    failures.append(f"{target.tag} · {label} · {message}")
                    continue
                for source in paths:
                    name = source.relative_to(subdir).as_posix()
                    if "\\" in name or ":" in name:
                        raise CollectionError("报告文件名不兼容，未生成压缩包")
                    with source.open("rb") as src, archive.open(
                        f"{prefix}{label}/{name}", "w", force_zip64=True,
                    ) as dest:
                        while data := src.read(1024 * 1024):
                            _check(cancelled)
                            dest.write(data)
                successes += 1
        if failures:
            archive.writestr("采集失败.txt", "\n".join(failures))
    if not successes and request.kind != "diagnostic":
        raise CollectionError("\n".join(failures) or "没有可用的设备报告")
    if failures:
        return f"已保存可用内容，{len(failures)} 项失败，详见压缩包内的采集失败.txt"
    return ""


def export(
    request: ExportRequest, output: Path, cancelled: Callable[[], bool],
) -> str:
    """仅在写入成功且未取消时替换目标。批量采集部分失败时保留可用项和失败清单。"""
    _check(cancelled)
    notice = ""
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".adblab_") as directory:
        folder = Path(directory)
        path = folder / "export"
        if request.kind in ("diagnostic", "device"):
            notice = _archive(request, path, folder, cancelled)
        else:
            with path.open("w", encoding="utf-8") as stream:
                count = 0
                for line in request.lines(cancelled):
                    _check(cancelled)
                    if count:
                        stream.write("\n")
                    stream.write(redact(line) if request.mask else line)
                    count += 1
                if not count:
                    raise CollectionError("所选范围没有日志，请调整时间或数据来源")
        _check(cancelled)
        os.replace(path, output)
    return notice
