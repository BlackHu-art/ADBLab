"""保存 MobilePerf 采集会话在线程之间共享的运行时状态。

每运行一份：``RuntimeData.begin_run()`` 在 ``StartUp.__init__`` 创建运行级实例，
``RuntimeData.end_run()`` 在 ``stop()`` 收尾后清空，避免跨会话残留（ADR-0004）。
类属性读写经元类代理转发到当前运行实例，因此现有 ``RuntimeData.xxx`` 调用点
无需改动；无活动运行（例如单测直接设置字段）时回退到类属性。
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mobileperf.android.adb_execution import MobilePerfAdbExecutor

_RUNTIME_FIELDS = frozenset(
    {
        "old_pid",
        "packages",
        "package_save_path",
        "start_time",
        "exit_event",
        "top_dir",
        "config_dic",
        "adb_execution",
    }
)


class _RuntimeDataMeta(type):
    """把运行时字段的读写代理到当前运行实例，保持既有调用点兼容。"""

    def __getattribute__(cls, name):
        if name in _RUNTIME_FIELDS:
            instance = type.__getattribute__(cls, "_instance")
            if instance is not None:
                return getattr(instance, name)
        return super().__getattribute__(name)

    def __setattr__(cls, name, value):
        if name in _RUNTIME_FIELDS:
            instance = type.__getattribute__(cls, "_instance")
            if instance is not None:
                setattr(instance, name, value)
                return
        super().__setattr__(name, value)


class RuntimeData(metaclass=_RuntimeDataMeta):
    """集中保存当前采集会话的共享状态（每运行一个实例）。"""

    _instance: RuntimeData | None = None
    _instance_lock = threading.Lock()

    # 无活动运行时的类级回退值。
    old_pid: int | None = None
    packages: list[str] | None = None
    package_save_path: str | None = None
    start_time: str | None = None
    exit_event = threading.Event()
    top_dir: str | None = None
    config_dic = {}
    adb_execution: MobilePerfAdbExecutor | None = None

    def __init__(self) -> None:
        self.old_pid: int | None = None
        self.packages = None
        self.package_save_path = None
        self.start_time = None
        self.exit_event = threading.Event()
        self.top_dir = None
        self.config_dic = {}
        self.adb_execution: MobilePerfAdbExecutor | None = None

    @classmethod
    def require_top_dir(cls) -> str:
        """只有完成运行目录初始化后才能拼接相对配置和默认结果路径。"""
        directory = cls.top_dir
        if not directory:
            raise RuntimeError("性能采集根目录尚未初始化。")
        return directory

    @classmethod
    def require_result_dir(cls) -> str:
        """只允许在本次采集已独占创建的目录中写入或拉取结果。"""
        directory = cls.package_save_path
        if not directory:
            raise RuntimeError("性能采集结果目录尚未创建。")
        return directory

    @classmethod
    def publish_pid(cls, owner: threading.Event, pid: int | None) -> None:
        """仅当前会话能写入或清除 PID，迟到的样本不得修改新会话。"""
        with cls._instance_lock:
            if owner is cls.exit_event and not owner.is_set():
                cls.old_pid = pid

    @classmethod
    def begin_run(cls) -> None:
        """开始一次采集运行：创建全新的运行级实例并切换代理目标。"""
        with cls._instance_lock:
            cls._instance = cls()

    @classmethod
    def end_run(cls) -> None:
        """结束采集运行并丢弃运行级状态，防止跨会话残留。"""
        with cls._instance_lock:
            cls._instance = None
