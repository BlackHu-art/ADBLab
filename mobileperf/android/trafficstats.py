"""采集应用 UID 或设备网络流量，无法可靠归属的进程指标保留为空。"""

import csv
import os
import subprocess
import threading
import time

from core.native_backend import native_backend
from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.process_target import unique_process_pids
from mobileperf.android.tools.androiddevice import ADB, AndroidDevice, _shq
from mobileperf.common.log import logger
from mobileperf.common.utils import TimeUtils


class TrafficUtils:
    @staticmethod
    def getUID(device, pkg):
        """仅接受完整且唯一的 UID，查询失败时不能用空身份匹配计数。"""
        out = device.adb.run_shell_cmd(f"dumpsys package {_shq(pkg)}")
        snapshot = native_backend().package_snapshot.parse(out or "", pkg)
        return snapshot.uid or None

    @staticmethod
    def byte2kb(value):
        return round(value / 1024.0, 2)


# UID 统计可获得总体收发流量，但厂商网络接口命名不同，无法可靠区分 Wi-Fi 和移动网络。


class TrafficSnapshot:
    """解析 ``/proc/net/xt_qtaguid/stats`` 中从设备启动起累计的 UID 流量。"""

    def __init__(self, source, packagename, uid):
        self.source = source
        self.uid = uid
        self.packagename = packagename
        # 只发布完整快照，仍保留可解析的原始计数用于诊断。
        self.available, fields = native_backend().samples.uid_traffic(source, uid or "")
        (self.rx_uid_bytes, self.rx_uid_packets, self.tx_uid_bytes, self.tx_uid_packets,
         self.fg_bytes, self.bg_bytes, self.lo_uid_bytes) = fields
        self.total_uid_bytes = self.tx_uid_bytes + self.rx_uid_bytes
        self.total_uid_packets = self.tx_uid_packets + self.rx_uid_packets

    def __repr__(self):
        return (
            "TrafficSnapshot, "
            + "package: "
            + str(self.packagename)
            + " uid bytes: "
            + str(self.total_uid_bytes)
            + " uid pcket byte: "
            + str(self.total_uid_packets)
        )


class NetDevInfo:
    """解析 ``/proc/net/dev`` 或 ``/proc/<pid>/net/dev`` 的接口统计。

    输出遵循 ``接口名: 接收字段... 发送字段...`` 格式，例如
    ``wlan0: <rx_bytes> ... <tx_bytes> ...``。只汇总明确支持的 Wi-Fi 与蜂窝
    接口族；回环、VPN、叠加接口和未知接口不纳入，避免同一流量重复统计。
    ``available`` 区分有效零流量与缺失或不完整的受支持接口统计。
    """

    def __init__(self, source):
        self.source = source
        self.available, rows, totals = native_backend().samples.device_traffic(source)
        self.interfaces = dict(rows)
        self.wifi_rx, self.wifi_tx, self.mobile_rx, self.mobile_tx = totals
        self.wifi_total = self.wifi_rx + self.wifi_tx
        self.mobile_total = self.mobile_rx + self.mobile_tx
        self.rx = self.wifi_rx + self.mobile_rx
        self.tx = self.wifi_tx + self.mobile_tx
        self.total = self.rx + self.tx

    def __repr__(self):
        return "NetDevInfo "


class TrafficCollecor:
    def __init__(self, device, packages, interval=1.0, timeout=24 * 60 * 60, traffic_queue=None):
        self.device = device
        self.packages = packages
        self._interval = interval
        self._timeout = timeout
        self._stop_event = threading.Event()
        self._run_event: threading.Event | None = None
        self._result_dir: str | None = None
        self.collect_traffic_thread: threading.Thread | None = None
        self.traffic_queue = traffic_queue
        self.sdk_version = self.device.adb.get_sdk_version()

    def start(self, start_time):
        logger.debug("INFO: TrafficCollecor  start...")
        if self.collect_traffic_thread is not None and self.collect_traffic_thread.is_alive():
            raise RuntimeError("上一轮流量采集线程尚未退出")
        if self._run_event is not None:
            self._stop_event.clear()
        self._run_event = RuntimeData.exit_event
        self._result_dir = RuntimeData.require_result_dir()
        self.collect_traffic_thread = threading.Thread(
            target=self._collect_traffic_thread, args=(start_time,), daemon=True
        )
        self.collect_traffic_thread.start()

    def _collect_traffic_thread(self, start_time):
        # Android 10 之前从 /proc/net/xt_qtaguid/stats 读取 UID 流量。
        if self.sdk_version < 29:
            self.get_traffic_with_stats()
        else:
            # Android 10 起只从 /proc/net/dev 读取设备流量，进程流量标记为不可用。
            self.get_traffic_with_dev()

    def _cancelled(self) -> bool:
        owner = self._run_event
        return self._stop_event.is_set() or (
            owner is not None and (owner.is_set() or owner is not RuntimeData.exit_event)
        )

    def _wait_for_next_sample(self, delay, end_time):
        """失败和慢命令也至少短暂等待，并允许停止信号立即打断。"""
        remaining = max(0, end_time - time.time())
        if remaining and not self._cancelled():
            self._stop_event.wait(min(max(0.01, delay), remaining))

    def get_traffic_with_stats(self):
        """旧版 Android 按首次完整 UID 计数求差，队列首项仍通知写入方文件位置。"""
        title = [
            "datetime", "packagename", "uid", "uid_total(KB)", "uid_total_packets",
            "rx(KB)", "rx_packets", "tx(KB)", "tx_packets", "fg(KB)", "bg(KB)", "lo(KB)",
        ]
        self._collect("traffics_uid.csv", title, by_uid=True)

    def get_traffic_with_dev(self):
        """Android 10 起同一网络命名空间的字节数不能归属单个进程，保留空列。"""
        title = ["datetime", "device_total(KB)", "device_receive(KB)", "device_transport(KB)"]
        for _ in self.packages:
            title.extend(["package", "pid", "pid_rx(KB)", "pid_tx(KB)", "pid_total(KB)"])
        if len(self.packages) > 1:
            title.append("total_proc_traffic(kB)")
        self._collect("traffic.csv", title, by_uid=False)

    def _collect(self, filename, title, *, by_uid):
        """基线只归本次采集。两种口径共享文件和节拍，不共享缺样处理或停止时的交付规则。"""
        self._run_event = self._run_event or RuntimeData.exit_event
        if self._cancelled():
            return
        directory = self._result_dir or RuntimeData.require_result_dir()
        end_time = time.time() + self._timeout
        path = os.path.join(directory, filename)
        self._write_row(path, title)
        if by_uid and self.traffic_queue:
            self.traffic_queue.put({"traffic_file": path})

        samples = native_backend().samples
        uid = uid_base = device_base = None
        kb = TrafficUtils.byte2kb
        while not self._cancelled() and time.time() < end_time:
            before = time.time()
            delay = self._interval
            try:
                if by_uid:
                    package = self.packages[0]
                    if uid is None:
                        uid = TrafficUtils.getUID(self.device, package)
                        if self._cancelled() or time.time() >= end_time:
                            return
                        if uid is None:
                            continue
                    raw = self.device.adb.run_shell_cmd("cat /proc/net/xt_qtaguid/stats")
                    if self._cancelled():
                        return
                    sample = samples.uid_step(raw or "", uid, uid_base)
                    if self._cancelled():
                        return
                    if sample is None:
                        continue
                    uid_base, (total, packets, rx, rp, tx, tp, fg, bg, lo) = sample
                    row = [time.time(), package, uid, kb(total), packets, kb(rx), rp,
                           kb(tx), tp, kb(fg), kb(bg), kb(lo)]
                else:
                    try:
                        raw = self.device.adb.run_shell_cmd("cat /proc/net/dev")
                        device_base, counts = samples.device_step(raw or "", device_base)
                    except Exception:
                        # 读取抛错等同缺样。累计字节仍在，不能跨越中断计算下一轮的差值。
                        device_base, _ = samples.device_step("", device_base)
                        raise
                    if counts is None:
                        continue
                    row = [time.time(), *map(kb, counts)]
                    # 数值已取得，PID 补查被取消时保留实值和尚能确定的身份。
                    pids = self._snapshot_pids(end_time)
                    for package in self.packages:
                        row.extend([package, pids.get(package, ""), "", "", ""])
                    if len(self.packages) > 1:
                        row.append("")

                if self._run_event is not RuntimeData.exit_event:
                    return
                if self.traffic_queue:
                    self.traffic_queue.put(row)
                else:
                    row[0] = TimeUtils.formatTimeStamp(row[0])
                    self._write_row(path, row)
                delay -= time.time() - before
            except (
                OSError, RuntimeError, ValueError, OverflowError, subprocess.SubprocessError,
            ) as exc:
                logger.error("流量采样失败，等待下一轮 %s", type(exc).__name__)
            finally:
                self._wait_for_next_sample(delay, end_time)

    @staticmethod
    def _write_row(path, values):
        with open(path, "a", encoding="utf-8") as stream:
            csv.writer(stream, lineterminator="\n").writerow(values)

    def _snapshot_pids(self, end_time):
        """一轮流量只读取一份进程列表。无法确定身份时保留已测的设备增量。"""
        adb = self.device.adb
        remaining = end_time - time.time()
        if self._cancelled() or remaining <= 0 or not self.packages:
            return {}
        try:
            list_process = getattr(type(adb), "list_process", None)
            if callable(list_process):
                # 旧适配器可能把额外参数原样发给设备，只对内置解析器限定返回的候选。
                conflicts: set[int] = set()
                scope = (
                    {"names": list(self.packages), "_conflicts": conflicts}
                    if list_process is ADB.list_process else {}
                )
                rows = adb.list_process(
                    timeout=min(10, remaining), cancelled=self._cancelled, **scope,
                )
                if self._cancelled():
                    return {}
                return unique_process_pids(self.packages, rows, conflicts=conflicts)

            # 兼容仅提供单包查询的旧设备适配器。停止前已完成的列仍按原顺序交付。
            pids = {}
            for package in self.packages:
                if self._cancelled() or time.time() >= end_time:
                    break
                pid = adb.get_pid_from_pck(package)
                if pid is not None:
                    pids[package] = pid
            return pids
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            logger.warning("流量采样未能获取进程身份：%s", type(exc).__name__)
            return {}

    def stop(self):
        logger.debug("INFO: TrafficCollecor  stop...")
        self._stop_event.set()
        worker = self.collect_traffic_thread
        if worker is not None:
            if worker.is_alive():
                worker.join(timeout=1)
            if not worker.is_alive():
                self.collect_traffic_thread = None


class TrafficMonitor:
    def __init__(self, device_id, packages, interval=1.0, timeout=10 * 60, traffic_queue=None):
        self.device = AndroidDevice(device_id)
        self.stop_event = threading.Event()
        self.packages = packages
        self.traffic_colloctor = TrafficCollecor(
            self.device, self.packages, interval, timeout, traffic_queue
        )

    def start(self, start_time):
        if not RuntimeData.package_save_path:
            RuntimeData.package_save_path = os.path.join(
                os.path.abspath(os.path.join(os.getcwd(), "../..")),
                "results",
                self.packages[0],
                start_time,
            )
            if not os.path.exists(RuntimeData.package_save_path):
                os.makedirs(RuntimeData.package_save_path)
        self.start_time = start_time
        self.traffic_colloctor.start(start_time)
        logger.debug("INFO: TrafficMonitor has started...")

    def stop(self):
        self.traffic_colloctor.stop()
        logger.debug("INFO: TrafficMonitor has stopped...")

    def _get_traffic_collector(self):
        return self.traffic_colloctor

    def save(self):
        """保留旧 Monitor 接口；流量采集过程已经实时写入结果文件。"""
        pass


if __name__ == "__main__":
    monitor = TrafficMonitor("UYT5T18615007121", ["com.taobao.taobao"], 2)
    monitor.start(TimeUtils.getCurrentTime())
    time.sleep(60)
    monitor.stop()
