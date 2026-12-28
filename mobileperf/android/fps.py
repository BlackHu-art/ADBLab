"""
采集 SurfaceFlinger 或 gfxinfo 帧时间并计算 FPS 与卡顿次数。
"""

import copy
import csv
import datetime
import os
import queue
import re
import threading
import time
import traceback
from collections.abc import Sequence
from typing import Literal, TypedDict

from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.tools.androiddevice import AndroidDevice, _shq, require_local_adb
from mobileperf.common.basemonitor import Monitor
from mobileperf.common.log import logger
from mobileperf.common.utils import TimeUtils


class _SurfaceSample(TypedDict):
    """兼容模式下一次成功读取的全屏帧计数和本地采样时间。"""

    page_flip_count: int
    timestamp: datetime.datetime


_FrameTimes = Sequence[Sequence[float]]
_FrameSample = tuple[float, _FrameTimes, float] | tuple[float, _FrameTimes, float, str | None]
_QueueItem = _SurfaceSample | _FrameSample | Literal["Stop"]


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
        self.last_timestamp = 0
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

        frame_count = len(timestamps)
        if frame_count == 0:
            fps = 0
            jank = 0
        elif frame_count == 1:
            fps = 1
            jank = 0
        elif frame_count == 2 or frame_count == 3 or frame_count == 4:
            seconds = timestamps[-1][1] - timestamps[0][1]
            if seconds > 0:
                fps = int(round((frame_count - 1) / seconds))
                jank = self._calculate_janky(timestamps)
            else:
                fps = 1
                jank = 0
        else:
            seconds = timestamps[-1][1] - timestamps[0][1]
            if seconds > 0:
                fps = int(round((frame_count - 1) / seconds))
                jank = self._calculate_jankey_new(timestamps)
            else:
                fps = 1
                jank = 0
        return fps, jank

    def _calculate_jankey_new(self, timestamps):
        """同时满足以下条件时计为一次卡顿。

        1. Display FrameTime 大于前三帧平均耗时的两倍。
        2. Display FrameTime 大于两帧电影帧耗时，约 83.33 毫秒。
        """

        twofilmstamp = 83.3 / 1000.0
        tempstamp = 0
        # 统计丢帧引起的卡顿。
        jank = 0
        for index, timestamp in enumerate(timestamps):
            # 前四帧缺少完整历史窗口，按固定阈值判断卡顿。
            if (index == 0) or (index == 1) or (index == 2) or (index == 3):
                if tempstamp == 0:
                    tempstamp = timestamp[1]
                    continue
                # 当前绘制帧耗时。
                costtime = timestamp[1] - tempstamp
                # 超过配置阈值时记为一次可感知卡顿。
                if costtime > self.jank_threshold:
                    jank = jank + 1
                tempstamp = timestamp[1]
            elif index > 3:
                currentstamp = timestamps[index][1]
                lastonestamp = timestamps[index - 1][1]
                lasttwostamp = timestamps[index - 2][1]
                lastthreestamp = timestamps[index - 3][1]
                lastfourstamp = timestamps[index - 4][1]
                tempframetime = (
                    (
                        (lastthreestamp - lastfourstamp)
                        + (lasttwostamp - lastthreestamp)
                        + (lastonestamp - lasttwostamp)
                    )
                    / 3
                    * 2
                )
                currentframetime = currentstamp - lastonestamp
                if (currentframetime > tempframetime) and (currentframetime > twofilmstamp):
                    jank = jank + 1
        return jank

    def _calculate_janky(self, timestamps):
        tempstamp = 0
        # 统计丢帧引起的卡顿。
        jank = 0
        for timestamp in timestamps:
            if tempstamp == 0:
                tempstamp = timestamp[1]
                continue
            # 当前绘制帧耗时。
            costtime = timestamp[1] - tempstamp
            # 超过配置阈值时记为一次可感知卡顿。
            if costtime > self.jank_threshold:
                jank = jank + 1
            tempstamp = timestamp[1]
        return jank

    def _legacy_fps(self, sample: _SurfaceSample) -> int | None:
        """首个有效样本、时钟回拨和计数器重置只建立基准，不生成虚假帧率。"""
        previous = self.surface_before
        self.surface_before = sample
        if previous is None:
            return None
        seconds = (sample["timestamp"] - previous["timestamp"]).total_seconds()
        frames = sample["page_flip_count"] - previous["page_flip_count"]
        if seconds <= 0 or frames < 0:
            return None
        return min(60, round(frames / seconds))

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
                    logger.debug(f"FPS:{fps:2}")
                    tmp_list = [data["timestamp"].strftime(TimeUtils.UnderLineFormatter), fps]
                    try:
                        with open(fps_file, "a+", encoding="utf-8") as f:
                            csv.writer(f, lineterminator="\n").writerow(tmp_list)
                    except RuntimeError as e:
                        logger.exception(e)
                else:
                    refresh_period = data[0]
                    timestamps = data[1]
                    collect_time = data[2]
                    fps, jank = self._calculate_results_new(refresh_period, timestamps)
                    logger.debug(f"FPS:{fps:2} Jank:{jank}")
                    # 兼容原三元组；新样本以采集时的窗口为准，避免排队期间焦点切换。
                    window = data[3] if len(data) == 4 else self.focus_window
                    fps_list = [collect_time, window, fps, jank]
                    if self.fps_queue:
                        self.fps_queue.put(fps_list)
                    if not self.fps_queue:  # 未提供上报队列时直接保存本地结果。
                        try:
                            with open(fps_file, "a+", encoding="utf-8") as f:
                                tmp_list = copy.deepcopy(fps_list)
                                tmp_list[0] = TimeUtils.formatTimeStamp(tmp_list[0])
                                csv.writer(f, lineterminator="\n").writerow(tmp_list)
                        except RuntimeError as e:
                            logger.exception(e)
                time_consume = time.time() - before
                delta_inter = self.frequency - time_consume
                if delta_inter > 0:
                    self.stop_event.wait(delta_inter)
            except Exception:
                logger.error("an exception hanpend in fps _calculator_thread ,reason unkown!")
                s = traceback.format_exc()
                logger.debug(s)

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
        is_first = True
        while not self.stop_event.is_set():
            try:
                before = time.time()
                if self.use_legacy_method:
                    surface_state = self._get_surface_stats_legacy()
                    if surface_state:
                        self._put_latest(surface_state)
                    self.stop_event.wait(max(0, self.frequency - (time.time() - before)))
                else:
                    timestamps = []
                    refresh_period, new_timestamps = self._get_surfaceflinger_frame_data()
                    if refresh_period is None or new_timestamps is None:
                        if self.stop_event.is_set():
                            break
                        if self.use_legacy_method:
                            continue
                        # 跨窗口保留去重水位，但不把切换间隔当成新窗口的一帧。
                        cur_focus_window = self.get_focus_activity()
                        if self.focus_window != cur_focus_window:
                            self.focus_window = cur_focus_window
                            is_first = True
                        logger.debug("refresh_period is None or timestamps is None")
                        self._pause_interval()
                        continue
                    if self._awaiting_baseline:
                        # 首份有效快照可能含采集开始前的历史帧，不改写设备上的共享统计。
                        self.last_timestamp = max((frame[1] for frame in new_timestamps), default=0)
                        self._awaiting_baseline = False
                        self._pause_interval()
                        continue
                    # 只保留晚于上次采样点的新帧。
                    timestamps += [
                        timestamp
                        for timestamp in new_timestamps
                        if timestamp[1] > self.last_timestamp
                    ]
                    if len(timestamps):
                        first_timestamp = [[0, self.last_timestamp, 0]]
                        if not is_first:
                            timestamps = first_timestamp + timestamps
                        self.last_timestamp = timestamps[-1][1]
                        is_first = False
                    else:
                        # 无新帧可能是窗口切换后仍返回旧数据，也可能是界面没有刷新。
                        is_first = True
                        if self.stop_event.is_set():
                            break
                        cur_focus_window = self.get_focus_activity()
                        if self.focus_window != cur_focus_window:
                            self.focus_window = cur_focus_window
                            self._pause_interval()
                            continue
                    logger.debug(timestamps)
                    self._put_latest((refresh_period, timestamps, time.time(), self.focus_window))
                    time_consume = time.time() - before
                    delta_inter = self.frequency - time_consume
                    if delta_inter > 0:
                        self.stop_event.wait(delta_inter)
            except Exception:
                logger.error("an exception hanpend in fps _collector_thread , reason unkown!")
                s = traceback.format_exc()
                logger.debug(s)
                # 畸形帧数据会持续抛异常；没有这次等待就退化成高频空转与日志刷屏。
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

    def _get_surfaceflinger_frame_data(self):
        """返回屏幕刷新周期和已完成帧的时间戳列表。

        返回结构为 ``(refresh_period, [[t1, t2, t3], ...])``；应用提前退出或没有
        可用数据时返回 ``(None, None)``。
        """
        # 命令格式：adb -s <DEVICE_SERIAL> shell dumpsys SurfaceFlinger --latency <WINDOW_NAME>
        # 第一行是刷新周期，后续每行是同一帧的三个纳秒时间戳，示例：
        # 16954612
        # 7657467895508     7657482691352     7657493499756
        # 7657484466553     7657499645964     7657511077881
        # 7657500793457     7657516600576     7657527404785
        # 三列依次表示应用开始绘制、SurfaceFlinger 提交前的垂直同步，以及提交完成时间。
        # 第一列与第三列之差是帧延迟；跨越刷新周期的数量可按以下公式计算：
        # 计算公式：ceil((C - A) / refresh-period)
        # 该值持续增大时表示连续发生卡顿，即使平均 FPS 较高也可能不流畅。
        refresh_period = None
        timestamps = []
        nanoseconds_per_second = 1e9
        pending_fence_timestamp = (1 << 63) - 1
        if not self.focus_window or self.stop_event.is_set():
            return (None, None)
        results, self._initial_latency = self._initial_latency, None
        sdk = self.device.adb.get_sdk_version()
        if self.stop_event.is_set() or sdk <= 0:
            return (None, None)
        if results is None:
            results = self._probe_window_latency()
        if self.stop_event.is_set() or not results or not results[0].isdigit():
            return (None, None)
        refresh_period = int(results[0]) / nanoseconds_per_second
        if sdk >= 26:
            results = self.device.adb.run_shell_cmd(
                f"dumpsys gfxinfo {_shq(self.package_name)} framestats"
            )
            timestamps = self._parse_gfxinfo_frame_data(results)
            if timestamps is None:
                return (None, None)
        else:
            # 未完成帧的 fence 会被 SurfaceFlinger 标记为 INT64_MAX，此处只保留已完成帧。

            for line in results[1:]:
                fields = line.split()
                if len(fields) != 3:
                    continue
                timestamp = [int(fields[0]), int(fields[1]), int(fields[2])]
                if timestamp[1] == pending_fence_timestamp:
                    continue
                timestamp = [_timestamp / nanoseconds_per_second for _timestamp in timestamp]
                timestamps.append(timestamp)
        return (refresh_period, timestamps)

    def _parse_gfxinfo_frame_data(self, output):
        """按目标窗口和表头解析已完成帧；缺少窗口或必要字段时返回不可用。"""
        in_window = False
        in_profile = False
        indices = None
        timestamps = []
        has_rows = False
        required = ("Flags", "IntendedVsync", "Vsync", "FrameCompleted")
        pending_timestamp = (1 << 63) - 1
        for line in output.splitlines():
            text = line.strip()
            if text.startswith("Window:"):
                if in_window:
                    break
                window = text.removeprefix("Window:").strip()
                in_window = window == self.focus_window
                continue
            if not in_window:
                continue
            if text == "---PROFILEDATA---":
                if in_profile:
                    break
                in_profile = True
                continue
            if not in_profile or not text:
                continue
            fields = [field.strip() for field in text.split(",")]
            if indices is None:
                if all(fields.count(name) == 1 for name in required):
                    indices = [fields.index(name) for name in required]
                continue
            has_rows = True
            try:
                flags, intended, vsync, completed = [int(fields[index]) for index in indices]
            except (IndexError, ValueError):
                continue
            # 零值、未完成 fence 和逆序时间均不代表可参与 FPS 计算的完成帧。
            if flags != 0 or not 0 < intended <= vsync <= completed < pending_timestamp:
                continue
            timestamps.append([stamp / 1e9 for stamp in (intended, vsync, completed)])
        # 仅空表表示没有刷新；非空表中没有有效完成帧时，帧率仍未知。
        if indices is None or (has_rows and not timestamps):
            return None
        return timestamps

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
