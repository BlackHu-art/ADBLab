"""
采集 SurfaceFlinger 或 gfxinfo 帧时间并计算 FPS 与卡顿次数。
"""

import csv
import datetime
import os
import queue
import re
import threading
import time
from collections.abc import Sequence
from typing import Literal, NamedTuple, TypedDict

from core.native_backend import native_backend
from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.tools.androiddevice import AndroidDevice, _shq, require_local_adb
from mobileperf.common.basemonitor import Monitor
from mobileperf.common.log import logger
from mobileperf.common.utils import TimeUtils


class _SurfaceSample(TypedDict):
    """兼容模式下一次成功读取的全屏帧计数和本地采样时间。"""

    page_flip_count: int
    timestamp: datetime.datetime


class _MeasuredFrame(NamedTuple):
    """绑定采集时的窗口，延迟写入时不再访问当前焦点。"""

    fps: int
    jank: int
    collected: float
    window: str


_FrameTimes = Sequence[Sequence[float]]
_FrameSample = tuple[float, _FrameTimes, float] | tuple[float, _FrameTimes, float, str | None]
_QueueItem = _SurfaceSample | _MeasuredFrame | _FrameSample | Literal["Stop"]


class SurfaceStatsCollector:
    """从 SurfaceFlinger 输出中采集当前 Surface 的帧统计数据。"""

    def __init__(
        self, device, frequency, package_name, fps_queue, jank_threshold, use_legacy=False
    ):
        self.device = device
        self.frequency = frequency
        self.package_name = package_name
        self.jank_threshold = jank_threshold / 1000.0  # 内部时间戳以秒为单位。
        self.use_legacy_method = use_legacy
        self.surface_before: _SurfaceSample | None = None
        self.last_timestamp = 0.0
        self.data_queue: queue.Queue[_QueueItem] = queue.Queue(maxsize=1)
        self.stop_event = threading.Event()
        self.collector_thread: threading.Thread | None = None
        self.calculator_thread: threading.Thread | None = None
        self.focus_window = None
        self._initial_latency: list[str] | None = None
        self._awaiting_baseline = False
        # 该队列用于向上层采集线程报告结果。
        self.fps_queue = fps_queue

    def start(self, start_time):
        """启动 Surface 统计数据采集和计算线程。"""
        directory = RuntimeData.require_result_dir()
        if self.stop_event.is_set():
            return
        if not self.use_legacy_method:
            self.focus_window = self.get_focus_activity()
            self._awaiting_baseline = True
            if self.focus_window and not self.stop_event.is_set():
                # 首次只读探测交给采集线程复用。断连、无焦点和空输出不能触发全屏回退。
                self._initial_latency = self._probe_window_latency()
        if self.use_legacy_method and not self.stop_event.is_set():
            self.surface_before = self._get_surface_stats_legacy()
        if self.stop_event.is_set():
            return
        self.collector_thread = threading.Thread(target=self._collector_thread, daemon=True)
        self.collector_thread.start()
        self.calculator_thread = threading.Thread(
            target=self._calculator_thread, args=(start_time, directory), daemon=True
        )
        self.calculator_thread.start()

    def stop(self):
        """停止 Surface 统计数据采集线程。"""
        self.stop_event.set()
        producer = self.collector_thread
        if producer is not None:
            if producer.is_alive():
                producer.join(timeout=2)
            if not producer.is_alive():
                self.collector_thread = None
        # 补发停止哨兵唤醒等待中的计算线程，已有样本时让它落盘后再退出。
        self._put_latest("Stop")
        calculator = self.calculator_thread
        if calculator is not None:
            if calculator.is_alive():
                calculator.join(timeout=2)
            if not calculator.is_alive():
                self.calculator_thread = None

    def get_focus_activity(self):
        """只接收目标应用的完整组件名，避免把其他前台应用的帧率计入报告。"""
        window = self.device.adb.get_focus_activity()
        return window if window and window.startswith(f"{self.package_name}/") else ""

    def _calculate_results_new(self, refresh_period, timestamps):
        """根据帧数量选择对应算法计算 FPS 和卡顿次数。"""

        return native_backend().samples.frames(
            [stamp[1] for stamp in timestamps], self.jank_threshold
        )

    def _legacy_fps(self, sample: _SurfaceSample) -> int | None:
        """首个有效样本、时钟回拨和计数器重置只建立基准，不生成虚假帧率。"""
        previous = self.surface_before
        self.surface_before = sample
        if previous is None:
            return None
        seconds = (sample["timestamp"] - previous["timestamp"]).total_seconds()
        frames = sample["page_flip_count"] - previous["page_flip_count"]
        return native_backend().samples.legacy_fps(frames, seconds)

    def _calculator_thread(self, start_time, directory: str | None = None):
        """消费 SurfaceFlinger 数据并将 FPS 结果写入文件或上报队列。"""
        fps_file = os.path.join(directory or RuntimeData.require_result_dir(), "fps.csv")
        header_written = False
        while not self.stop_event.is_set() or not self.data_queue.empty():
            try:
                data = self.data_queue.get()
                if data == "Stop":
                    break
                before = time.time()
                if not header_written:
                    # 首次获得目标窗口前仍可能切换到兼容模式，列结构以首份样本为准。
                    title = (["datetime", "fps"] if isinstance(data, dict) else
                             ["datetime", "activity window", "fps", "jank"])
                    with open(fps_file, "a", encoding="utf-8", newline="") as stream:
                        csv.writer(stream, lineterminator="\n").writerow(title)
                    header_written = True
                    if self.fps_queue:
                        self.fps_queue.put({"fps_file": fps_file})
                if isinstance(data, dict):
                    fps = self._legacy_fps(data)
                    if fps is None:
                        continue
                    row = [data["timestamp"].strftime(TimeUtils.UnderLineFormatter), fps]
                else:
                    if isinstance(data, _MeasuredFrame):
                        fps, jank, collect_time, window = data
                    else:
                        # 兼容已排入的三元组和带窗口的四元组，计算规则仍只在原生层。
                        fps, jank = self._calculate_results_new(data[0], data[1])
                        collect_time = data[2]
                        window = data[3] if len(data) == 4 else self.focus_window
                    if self.fps_queue:
                        self.fps_queue.put([collect_time, window, fps, jank])
                        row = None
                    else:
                        row = [TimeUtils.formatTimeStamp(collect_time), window, fps, jank]
                if row is not None:
                    with open(fps_file, "a+", encoding="utf-8") as stream:
                        csv.writer(stream, lineterminator="\n").writerow(row)
                time_consume = time.time() - before
                delta_inter = self.frequency - time_consume
                if delta_inter > 0:
                    self.stop_event.wait(delta_inter)
            except Exception:
                logger.exception("帧率样本写入失败")

    def _pause_interval(self) -> None:
        """按采样间隔等待；stop_event 置位时立即返回，停止不因此变慢。"""

        self.stop_event.wait(self.frequency)

    def _put_latest(self, data: _QueueItem) -> None:
        """只保留最新采样或停止信号，避免计算线程落后时无限积压。"""
        while True:
            try:
                self.data_queue.put_nowait(data)
                return
            except queue.Full:
                # 计算线程可能还未取得运行时间，短采集只有这一帧。它排空后会检查停止事件。
                if data == "Stop" and self.calculator_thread is not None:
                    return
                try:
                    self.data_queue.get_nowait()
                except queue.Empty:
                    pass

    def _collector_thread(self):
        """循环采集帧数据。

        兼容模式通过 ``service call SurfaceFlinger 1013`` 获取帧数，可能需要 root；
        常规模式使用 ``dumpsys SurfaceFlinger --latency``。Android 8.0 及以上版本
        改用 ``dumpsys gfxinfo <package> framestats`` 补充帧时间数据。
        """
        bridge = False
        while not self.stop_event.is_set():
            before = time.monotonic()
            try:
                if self.use_legacy_method:
                    surface_state = self._get_surface_stats_legacy()
                    if surface_state:
                        self._put_latest(surface_state)
                else:
                    window = self.focus_window
                    source = self._window_payload(window)
                    batch = None
                    if source is not None:
                        _, raw, profile = source
                        batch = native_backend().samples.frame_batch(
                            raw, profile, self.last_timestamp, self._awaiting_baseline,
                            bridge, self.jank_threshold,
                        )
                    if self.stop_event.is_set():
                        break
                    if self.use_legacy_method:
                        continue
                    if window != self.focus_window:
                        bridge = False
                        self._pause_interval()
                        continue
                    if not window or batch is None or batch[0] == "empty":
                        # 换窗只保留防重水位。缺样不能报 0，同窗有效空表才报 0。
                        bridge = False
                        current = self.get_focus_activity()
                        if self.stop_event.is_set():
                            break
                        if self.focus_window == window:
                            self.focus_window = current
                        if not window or batch is None or window != self.focus_window:
                            self._pause_interval()
                            continue
                    status, watermark, _, fps, jank = batch
                    bridge = status == "sample"
                    if status == "conflict":
                        logger.warning("新帧同步时间冲突，本轮缺样")
                        self._pause_interval()
                        continue
                    self.last_timestamp = watermark
                    if status == "baseline":
                        self._awaiting_baseline = False
                        self._pause_interval()
                        continue
                    self._put_latest(_MeasuredFrame(fps, jank, time.time(), window))
                self.stop_event.wait(max(0, self.frequency - (time.monotonic() - before)))
            except Exception:
                bridge = False
                logger.exception("采集帧时间失败")
                self._pause_interval()
        self._put_latest("Stop")

    def _probe_window_latency(self) -> list[str]:
        """只查询目标窗口。建立帧基线之前，设备明确拒绝该选项时可切到兼容模式。"""
        if not self.focus_window:
            return []
        # 保留内部类名中的 $，仅在这里对远端参数引用一次。
        lines = self.device.adb.run_shell_cmd(
            f"dumpsys SurfaceFlinger --latency {_shq(self.focus_window)}"
        ).splitlines()
        if self._awaiting_baseline and lines and re.search(
            r"unknown (?:option|argument)|unrecognized option|unsupported option",
            lines[0], re.IGNORECASE,
        ):
            logger.warning("设备不支持窗口延迟查询，使用兼容全屏帧率。")
            self.use_legacy_method = True
        return lines

    def _window_payload(self, window: str | None) -> tuple[float, str, str | None] | None:
        """读取当前窗口。Android 8 之前使用延迟表，之后由帧表的窗口标记限定数据。"""
        if not window or self.stop_event.is_set():
            return None
        results, self._initial_latency = self._initial_latency, None
        sdk = self.device.adb.get_sdk_version()
        if self.stop_event.is_set() or sdk <= 0:
            return None
        if results is None:
            results = self._probe_window_latency()
        if (self.stop_event.is_set() or self.focus_window != window
                or not results or not results[0].isdigit()):
            return None
        refresh_period = int(results[0]) / 1e9
        if sdk >= 26:
            cmd = f"dumpsys gfxinfo {_shq(self.package_name)} framestats"
            raw = self.device.adb.run_shell_cmd(cmd)
            if self.stop_event.is_set() or self.focus_window != window:
                return None
        else:
            raw = "\n".join(results[1:])
        return refresh_period, raw, window if sdk >= 26 else None

    def _get_surfaceflinger_frame_data(self):
        """独立诊断仍按设备原顺序返回秒数帧表，采集线程只请求统计值。"""
        window = self.focus_window
        source = self._window_payload(window)
        if source is None:
            return None, None
        period, raw, profile = source
        frames = native_backend().samples.gfxinfo_frames(raw, profile)
        if frames is None or self.stop_event.is_set() or self.focus_window != window:
            return None, None
        return period, frames

    def _get_surface_stats_legacy(self) -> _SurfaceSample | None:
        """返回 JellyBean 之前兼容路径的 Surface 索引和时间戳。

        该路径通过一段时间内 SurfaceFlinger 返回的索引差计算 FPS。
        """
        timestamp = datetime.datetime.now()
        # 该命令可能需要 root 权限。
        ret = self.device.adb.run_shell_cmd("service call SurfaceFlinger 1013")
        if not ret:
            return None
        match = re.search(r"^Result: Parcel\(([0-9a-fA-F]+)\b", ret)
        if match:
            cur_surface = int(match.group(1), 16)
            return {"page_flip_count": cur_surface, "timestamp": timestamp}
        return None


class FPSMonitor(Monitor):
    """管理 FPS 采集器及其结果目录。"""

    def __init__(
        self,
        device_id,
        package_name=None,
        frequency=1.0,
        timeout=24 * 60 * 60,
        fps_queue=None,
        jank_threshold=166,
        use_legacy=False,
    ):
        """初始化 FPS 监控器。

        :param str device_id: 设备标识。
        :param float frequency: 帧率统计间隔，默认一秒。
        :param int jank_threshold: 卡顿阈值，单位为毫秒。
        :param bool use_legacy: 为 True 时使用 page_flip 统计全屏刷新帧率；否则统计
            当前焦点 Activity 的刷新帧率。
        """
        self.use_legacy = use_legacy
        self.frequency = frequency  # 采样频率
        self.jank_threshold = jank_threshold
        self.device = AndroidDevice(device_id)
        adb = require_local_adb(self.device)
        self.timeout = timeout
        if not package_name:
            package_name = adb.get_foreground_process()
        self.package = package_name
        self.fpscollector = SurfaceStatsCollector(
            self.device,
            self.frequency,
            package_name,
            fps_queue,
            self.jank_threshold,
            self.use_legacy,
        )

    def start(self, start_time):
        """启动 FPS 监控器。"""
        if not RuntimeData.package_save_path:
            RuntimeData.package_save_path = os.path.join(
                os.path.abspath(os.path.join(os.getcwd(), "../..")),
                "results",
                self.package,
                start_time,
            )
            if not os.path.exists(RuntimeData.package_save_path):
                os.makedirs(RuntimeData.package_save_path)
        self.start_time = start_time
        self.fpscollector.start(start_time)
        logger.debug("FPS monitor has start!")

    def stop(self):
        """停止 FPS 监控器。"""
        self.fpscollector.stop()
        logger.debug("FPS monitor has stop!")

    def save(self):
        pass
