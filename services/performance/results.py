"""基于运行终态快照发现性能结果，不依赖采集进程运行器。"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Container
from dataclasses import dataclass, field
from pathlib import Path

from services.performance_metadata import MetadataRead, metadata_filename, read_metadata

_RUN_FOLDER = re.compile(
    r"[0-9]{4}(?:_[0-9]{2}){5}_([a-f0-9]{32})(?:_retry-[a-z0-9_]+)?"
)


def path_key(path: Path) -> str:
    """使用绝对路径和平台大小写规则统一运行基线与结果的路径键。"""
    return os.path.normcase(os.path.abspath(str(path)))


def _has_foreign_metadata(folder: Path, run_id: str, finished_at_ns: int) -> bool:
    """冻结时已有其他运行的标记，目录内的 CSV 和报告就无法单独确认归属。"""
    own = metadata_filename(run_id)
    return any(
        path.name != own and re.fullmatch(r"performance_metadata_[a-f0-9]{32}\.json", path.name)
        and path.stat().st_mtime_ns <= finished_at_ns
        for path in folder.glob("performance_metadata_*.json")
    )


@dataclass(frozen=True)
class PerformanceArtifacts:
    """后台验证过的本次结果快照，GUI 不再重复查询文件系统。"""

    result_dir: str = ""
    report_file: str = ""
    error: bool = False
    metadata_file: str = ""
    app_version: str = ""
    metadata_status: str = "legacy"


@dataclass(frozen=True)
class PerformanceResultQuery:
    """在运行终态冻结归属，延迟读取不会借用下一次运行的配置和基线。"""

    root: str
    baseline_dirs: tuple[tuple[str, tuple[int, int]], ...]
    baseline_reports: tuple[tuple[str, tuple[int, int]], ...]
    finished_at_ns: int = field(default_factory=time.time_ns)
    run_id: str = ""

    def _folder_metadata(self, folder: Path, baseline: Container[str]) -> MetadataRead | None:
        """独立目录可在元数据写入失败时证明归属，旧目录须核对元数据中的运行编号。"""
        if not self.run_id:
            return MetadataRead(status="legacy")
        if folder.is_symlink() or path_key(folder.parent) != path_key(Path(self.root)):
            return None
        identity = _RUN_FOLDER.fullmatch(folder.name)
        # 独占目录在启动前就存在时，即使重试复用了运行编号，旧元数据也不能认领它。
        if identity and (identity[1] != self.run_id or path_key(folder) in baseline):
            return None
        metadata = read_metadata(
            folder / metadata_filename(self.run_id), expected_run_id=self.run_id,
            finished_at_ns=self.finished_at_ns,
        )
        if identity:
            return metadata
        if not metadata.path:
            return None
        # 旧版同秒目录可能混入多轮采样，无法把共用的 CSV 与报告归给其中一轮。
        for item in folder.glob("performance_metadata_*.json"):
            if (item.name != Path(metadata.path).name
                    and item.stat().st_mtime_ns <= self.finished_at_ns):
                return None
        return metadata

    def discover(self, *, result_dir: str | None = None) -> PerformanceArtifacts:
        """后台按一次快照查找报告；指定目录时只读该目录，仍须验证运行归属。"""
        directories = dict(self.baseline_dirs)
        reports = dict(self.baseline_reports)
        found: list[tuple[int, str, str, MetadataRead]] = []
        error = False
        try:
            root = Path(self.root)
            if result_dir == "" or (result_dir is None and not root.exists()):
                return PerformanceArtifacts(
                    metadata_status="missing" if self.run_id else "legacy",
                )
            for folder in (root.iterdir() if result_dir is None else (Path(result_dir),)):
                if not folder.is_dir():
                    continue
                try:
                    metadata = self._folder_metadata(folder, directories)
                    if metadata is None:
                        continue
                    folder_stat = folder.stat()
                    signature = folder_stat.st_mtime_ns, folder_stat.st_size
                    current_reports = []
                    for report in folder.glob("summary_*.xlsx"):
                        if self.run_id and report.is_symlink():
                            continue
                        stat = report.stat()
                        if (report.is_file() and stat.st_size > 0
                                and stat.st_mtime_ns <= self.finished_at_ns
                                and (stat.st_mtime_ns, stat.st_size)
                                != reports.get(path_key(report))):
                            current_reports.append((stat.st_mtime_ns, str(report.absolute())))
                    if ((folder_stat.st_mtime_ns <= self.finished_at_ns
                         and signature != directories.get(path_key(folder)))
                            or current_reports or metadata.path):
                        # 无元数据的旧产物仍可按基线识别，明确错配时不能回退认领。
                        if self.run_id and (
                            metadata.status == "mismatch"
                            or _has_foreign_metadata(folder, self.run_id, self.finished_at_ns)
                        ):
                            continue
                        order = (max(current_reports)[0] if current_reports
                                 else folder_stat.st_mtime_ns)
                        found.append((order, str(folder.absolute()),
                                      max(current_reports)[1] if current_reports else "", metadata))
                except OSError:
                    error = True
        except OSError:
            error = True
        if not found:
            return PerformanceArtifacts(
                error=error, metadata_status="missing" if self.run_id else "legacy",
            )
        _, folder, report, metadata = max(found, key=lambda item: item[:3])
        return PerformanceArtifacts(
            folder, report, error, metadata.path, metadata.app_version, metadata.status,
        )
