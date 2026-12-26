"""提供录屏、输入、性能诊断、Logcat 和文件管理等高级 ADB 操作。

本类直接实现通用高级操作，并通过多重继承复用 ADBNetworkMixin 和 ADBSystemMixin
中的网络及系统能力。
"""

import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from PySide6.QtCore import QCoreApplication, QThreadPool

from core.diagnostics import redact_diagnostic
from core.exec import ProcessRunner
from services.screen_record import RecordingStart
from utils.adb_artifacts import (
    ArtifactError,
    artifact_size_command,
    check_artifact_size,
    validate_pulled_artifact,
)
from utils.atomic_text import atomic_write_text

from .adb_model import ADBModelCore, async_command
from .adb_network import ADBNetworkMixin
from .adb_system import ADBSystemMixin


@dataclass
class _RecordingSession:
    """固定录屏进程与批次归属；停止判定发布后才允许保存完整文件。"""

    proc: subprocess.Popen
    key: str
    batch_id: str
    remote_path: str
    deadline: float
    owner_path: str = ""
    stop_pending: bool = False
    error: str = ""
    # 下载失败的已完成录屏按设备最多保留一份；新录屏可替换，下载在途不可替换。
    save_retryable: bool = False
    pull_pending: bool = False
    # 本批次申请时长；下载预算按它放大，避免长录屏固定 60 秒必然超时。
    duration: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


def _recording_positive_integer(value: object, label: str) -> int:
    """校验录屏数值参数，避免动态值被设备端 shell 再次解释。"""
    text = str(value).strip()
    if not re.fullmatch(r"[0-9]+", text):
        raise ValueError(f"{label} must be a positive integer")
    number = int(text)
    if number <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return number


def _recording_identity_script(remote_path: str) -> str:
    """生成设备端身份核对函数；PID、启动时刻和唯一输出路径必须同时匹配。

    读取 stat 时先去掉括号内的进程名，避免名称中的空格导致 starttime 字段错位。
    检查和发信号仍有操作系统级时隙；绝不以进程名扩大停止范围。
    """
    return """recording_start() {
    record_stat=$(cat "/proc/$1/stat") || return 1
    record_tail=${record_stat##*) }
    set -- $record_tail
    [ "$#" -ge 20 ] || return 1
    shift 19
    case "$1" in ''|*[!0-9]*) return 1 ;; esac
    printf '%s' "$1"
}
recording_owned() {
    case "$pid" in ''|*[!0-9]*) return 1 ;; esac
    case "$started" in ''|*[!0-9]*) return 1 ;; esac
    [ "$pid" -gt 1 ] || return 1
    record_args=$(cat "/proc/$pid/cmdline" | tr '\\000' '\\n') || return 1
    record_exe=${record_args%%'
'*}
    record_output=${record_args##*'
'}
    case "$record_exe" in screenrecord|*/screenrecord) ;; *) return 1 ;; esac
    [ "$record_output" = __ADBLAB_OUTPUT__ ] || return 1
    [ "$(recording_start "$pid")" = "$started" ]
}
""".replace("__ADBLAB_OUTPUT__", shlex.quote(remote_path))


def _recording_launch_script(owner_path: str, remote_path: str) -> str:
    """独占登记设备进程；包装 Shell 等待录屏封口并负责精确清理自己的登记文件。"""
    return _recording_identity_script(remote_path) + f"""
umask 077
owner={shlex.quote(owner_path)}
(set -C; : > "$owner") || exit 1
trap 'rm -f -- "$owner"' EXIT
pid=
started=
recording_interrupt() {{
    trap '' HUP INT TERM
    pid=${{pid:-$!}}
    if [ -n "$pid" ]; then
        [ -n "$started" ] || started=$(recording_start "$pid")
        attempt=0
        while [ "$attempt" -lt 20 ]; do
            if recording_owned; then kill -2 "$pid"; break; fi
            [ -n "$started" ] && [ "$(recording_start "$pid")" = "$started" ] || break
            attempt=$((attempt + 1))
            sleep 0.05
        done
        wait "$pid"
    fi
    exit 130
}}
trap recording_interrupt HUP INT TERM
screenrecord "$@" &
pid=$!
started=$(recording_start "$pid")
if [ -z "$started" ] || ! printf '%s %s\\n' "$pid" "$started" > "$owner"; then
    if recording_owned; then kill -2 "$pid"; fi
    wait "$pid"
    exit 1
fi
wait "$pid"
status=$?
exit "$status"
"""


def _recording_stop_script(owner_path: str, remote_path: str) -> str:
    """只读取本会话登记并定向停止；未登记、格式错误或 PID 复用均拒绝发信号。"""
    return _recording_identity_script(remote_path) + f"""
set -f
attempt=0
while :; do
    owner_record=$(cat {shlex.quote(owner_path)} 2>/dev/null)
    [ -n "$owner_record" ] && break
    attempt=$((attempt + 1))
    [ "$attempt" -ge 20 ] && break
    sleep 0.05
done
set -- $owner_record
if [ "$#" -ne 2 ]; then
    printf '%s\\n' 'Recording ownership unavailable; no device process was signalled' >&2
    exit 1
fi
pid=$1
started=$2
if ! recording_owned; then
    printf '%s\\n' 'Recording ownership changed; no device process was signalled' >&2
    exit 1
fi
kill -2 "$pid"
"""


class ADBAdvanced(ADBModelCore, ADBNetworkMixin, ADBSystemMixin):
    """组合核心、网络和系统级 ADB 操作。"""

    def __init__(self):
        super().__init__()
        self._rec_procs = ProcessRunner()
        self._record_lifecycle_lock = threading.Lock()
        self._record_sessions: dict[str, _RecordingSession] = {}
        # 录屏等待可长达一小时，独立有界池避免阻塞通用传输；额外保存按提交顺序排队。
        self._record_pool = QThreadPool(self)
        self._record_pool.setMaxThreadCount(2)
        self._adb_bridge = None
        self._adb_bridge_lock = threading.Lock()

    # 屏幕录制

    @async_command
    def start_screen_record_async(
        self,
        device_ip: str,
        save_dir: str,
        duration: int = 30,
        width: str = "",
        height: str = "",
        bitrate: str = "8000000",
        batch_id: str = "",
        *,
        launch: RecordingStart | None = None,
    ) -> dict:
        """后台解析保存目录并登记受控录屏，只确认本机进程创建和实际保存位置。"""
        target = {"success": False, "device_ip": device_ip, "batch_id": batch_id}

        def cancelled() -> dict:
            return {**target, "cancelled": True,
                    "error": QCoreApplication.translate("ADBLab", "操作已取消")}

        try:
            duration = _recording_positive_integer(duration, "Recording duration")
            if duration > 3600:
                raise ValueError("Recording duration must be between 1 and 3600 seconds")
            bitrate = str(_recording_positive_integer(bitrate, "Recording bitrate"))
            if width or height:
                width = str(_recording_positive_integer(width, "Recording width"))
                height = str(_recording_positive_integer(height, "Recording height"))
            if launch is not None:
                def stopped() -> bool:
                    return self.is_shutting_down() or launch.cancelled()

                try:
                    save_dir = launch.directory.directory(stopped)
                except (OSError, RuntimeError, ValueError):
                    if stopped():
                        return cancelled()
                    return {**target, "error": QCoreApplication.translate(
                        "ADBLab", "无法创建录屏文件，请检查保存目录和写入权限。",
                    )}
                if not save_dir or stopped():
                    return cancelled()
            sanitized = re.sub(r"\W+", "_", device_ip)
            timestamp = datetime.now().strftime("%H%M%S_%f")
            identity = uuid.uuid4().hex
            filename = f"record_{sanitized}_{timestamp}_{identity[:8]}.mp4"
            remote_path = f"/sdcard/{filename}"
            owner_path = f"/data/local/tmp/adblab-record-{identity}"
            cmd = [
                "adb",
                "-s",
                device_ip,
                "shell",
                "sh", "-c", shlex.quote(_recording_launch_script(owner_path, remote_path)),
                "adblab-record",
                "--time-limit",
                str(duration),
                "--bit-rate",
                bitrate,
            ]
            if width and height:
                cmd.extend(["--size", f"{width}x{height}"])
            cmd.append(remote_path)
            with self._record_lifecycle_lock:
                if self.is_shutting_down():
                    return {
                        "success": False,
                        "cancelled": True,
                        "device_ip": device_ip,
                        "error": "Model is shutting down",
                        "batch_id": batch_id,
                    }
                previous = self._record_sessions.get(device_ip)
                if previous is not None and (not previous.save_retryable or previous.pull_pending):
                    raise RuntimeError("Recording is already active")
                key = f"record_{device_ip}_{batch_id}"
                # 先拿到进程锁再移交启动权，后续停止将直接看到本批次进程或失败事实。
                if launch is not None and not launch.claim():
                    return cancelled()
                proc = self._rec_procs.start(
                    key,
                    cmd,
                    stderr=subprocess.DEVNULL,
                )
                session = _RecordingSession(
                    proc, key, batch_id, remote_path, time.monotonic() + duration + 30,
                    owner_path=owner_path, duration=duration,
                )
                self._record_sessions[device_ip] = session
            if proc.poll() not in (None, 0):
                self._rec_procs.stop(key)
                with self._record_lifecycle_lock:
                    if self._record_sessions.get(device_ip) is session:
                        self._record_sessions.pop(device_ip)
                return {
                    "success": False,
                    "device_ip": device_ip,
                    "error": "screenrecord exited immediately",
                    "batch_id": batch_id,
                }
            return {
                "success": True,
                "device_ip": device_ip,
                "remote_path": remote_path,
                "proc_pid": proc.pid,
                "filename": filename,
                "save_dir": save_dir,
                "duration": duration,
                "batch_id": batch_id,
            }
        except Exception as e:
            error = str(e) if launch is None else QCoreApplication.translate("ADBLab", "启动失败")
            return {**target, "error": error}

    def _wait_recording_complete(self, session: _RecordingSession) -> dict:
        """后台等待所属进程自然退出；超时、关闭或设备停止失败均禁止拉取。"""
        while True:
            if self.is_shutting_down():
                return {"success": False, "cancelled": True, "error": "Model is shutting down"}
            with session.lock:
                if session.error:
                    return {"success": False, "error": session.error}
                code = session.proc.poll()
                if code is not None and not session.stop_pending:
                    if code == 0:
                        return {"success": True}
                    return {"success": False, "error": f"screenrecord exited with code {code}"}
                if time.monotonic() >= session.deadline and not session.stop_pending:
                    session.error = "Recording completion timed out; video completeness is unknown"
                    return {"success": False, "error": session.error}
            self._shutdown_started.wait(0.1)

    def _retain_recording_retry(self, device_ip: str, session: _RecordingSession) -> None:
        """调用方持有生命周期锁。只淘汰最早的待重试记录，保留在途下载与设备端视频。"""
        session.save_retryable = True
        self._record_sessions.pop(device_ip)
        self._record_sessions[device_ip] = session
        failed_devices = [
            device for device, saved in self._record_sessions.items()
            if saved.save_retryable and not saved.pull_pending
        ]
        for expired in failed_devices[:-64]:
            self._record_sessions.pop(expired)

    def _recording_stop_result(
        self, device_ip: str, session: _RecordingSession, *, release_exited: bool,
        success: bool = False, message: str = "",
    ) -> dict:
        """无在途保存时回收已退出进程。只有设备端确认成功才允许重试保存。"""
        exited = session.proc.poll() is not None
        if exited and release_exited:
            with self._record_lifecycle_lock:
                if self._record_sessions.get(device_ip) is session and not session.pull_pending:
                    self._rec_procs.release_finished(session.key, session.proc)
                    if success and not self.is_shutting_down():
                        self._retain_recording_retry(device_ip, session)
                    else:
                        self._record_sessions.pop(device_ip)
        return {
            "success": success, "device_ip": device_ip, "batch_id": session.batch_id,
            "error": session.error, "message": message or session.error, "process_exited": exited,
        }

    @async_command
    def stop_screen_record_async(
        self, device_ip: str, batch_id: str = "", *, wait_for_start: bool = True,
        release_exited: bool = False,
    ) -> dict:
        """停止原批次并等待设备封口。无保存任务托管时由本次停止收回已退出进程。

        兼容旧调用先排队停止、再登记启动的顺序。新入口只在启动权已交给进程时提交停止。
        """
        result = {"success": False, "device_ip": device_ip, "batch_id": batch_id}
        # Stop 可能先于排队中的 Start 执行；只等待同批次登记，不得停止其他批次。
        deadline = time.monotonic() + 30
        while True:
            with self._record_lifecycle_lock:
                session = self._record_sessions.get(device_ip)
            if session is not None or not wait_for_start or not batch_id or self.is_shutting_down():
                break
            if time.monotonic() >= deadline:
                break
            self._shutdown_started.wait(0.1)
        if session is None or session.batch_id != batch_id:
            return {**result, "error": "No matching active recording",
                    "message": "No matching active recording"}
        with session.lock:
            if session.error:
                return self._recording_stop_result(
                    device_ip, session, release_exited=release_exited,
                )
            if session.stop_pending:
                return {**result, "error": "Recording stop is already pending"}
            if session.proc.poll() == 0:
                return self._recording_stop_result(
                    device_ip, session, release_exited=release_exited,
                    success=True, message="Recording already completed",
                )
            session.stop_pending = True
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.is_shutting_down():
                raise RuntimeError("Recording stop cancelled or timed out")
            signal_result = self._run(
                ["adb", "-s", device_ip, "shell",
                 _recording_stop_script(session.owner_path, session.remote_path)],
                timeout=remaining, cancelled=self.is_shutting_down,
            )
            if not signal_result.get("success"):
                raise RuntimeError(signal_result.get("error") or "Device recording stop failed")
            # 成功发信号后继续等待原进程退出，不能用 terminate 的返回值证明设备已封口。
            while session.proc.poll() is None:
                if self.is_shutting_down():
                    raise RuntimeError("Model is shutting down")
                if time.monotonic() >= deadline:
                    raise RuntimeError("Recording stop timed out; video completeness is unknown")
                self._shutdown_started.wait(0.1)
            if session.proc.poll() != 0:
                raise RuntimeError(f"screenrecord exited with code {session.proc.poll()}")
            return self._recording_stop_result(
                device_ip, session, release_exited=release_exited,
                success=True, message="Recording stopped",
            )
        except Exception as exc:
            # 先发布失败事实，再清理本机资源，避免保存线程将强停误判为自然结束。
            with session.lock:
                session.error = redact_diagnostic(str(exc))
            self._rec_procs.stop(session.key)
            return self._recording_stop_result(device_ip, session, release_exited=release_exited)
        finally:
            with session.lock:
                session.stop_pending = False

    @async_command(long_running=True, pool_attribute="_record_pool")
    def pull_recorded_video_async(
        self,
        device_ip: str,
        remote_path: str,
        save_dir: str,
        filename: str,
        batch_id: str = "",
    ) -> dict:
        """等待封口并原子发布视频；失败保留原文件及每设备一份可重试的原批次身份。

        在途下载独占该会话。新录屏可替换已失败的保存状态，但不得复用旧远端路径；
        关闭时只清理本次临时文件，不删除未成功发布的远端视频。
        """
        local_path = os.path.join(save_dir, filename)
        with self._record_lifecycle_lock:
            session = self._record_sessions.get(device_ip)
            if (session is None or session.batch_id != batch_id
                    or session.remote_path != remote_path):
                return {"success": False, "device_ip": device_ip, "batch_id": batch_id,
                        "error": "No matching recording process"}
            if session.pull_pending:
                return {"success": False, "device_ip": device_ip, "batch_id": batch_id,
                        "error": "Recording save is already pending"}
            session.pull_pending = True
        temporary_path = ""
        result = {"success": False, "device_ip": device_ip, "batch_id": batch_id}
        complete = False
        try:
            completion = self._wait_recording_complete(session)
            if not completion["success"]:
                result.update(completion)
                return result
            complete = True
            fd, temporary_path = tempfile.mkstemp(
                prefix=".adblab-record-", suffix=".part", dir=save_dir,
            )
            os.close(fd)
            pull = self._run(
                ["adb", "-s", device_ip, "pull", remote_path, temporary_path],
                timeout=max(60, session.duration * 2 + 60), cancelled=self.is_shutting_down,
            )
            if self.is_shutting_down() or pull.get("cancelled"):
                result.update(cancelled=True, error=pull.get("error") or "Recording save cancelled")
                return result
            if not pull["success"]:
                result["error"] = f"pull failed: {pull.get('error', 'unknown error')}"
                return result
            # 空的暂存文件也可能伴随成功退出码，校验失败必须留下原视频与重试身份。
            size = validate_pulled_artifact(temporary_path, pull.get("output", ""))
            probe = self._run_readonly(
                ["adb", "-s", device_ip, "shell", artifact_size_command(remote_path)],
            )
            if self.is_shutting_down() or probe.get("cancelled"):
                result.update(cancelled=True, error="Recording save cancelled")
                return result
            check_artifact_size(size, probe["success"], probe.get("output", ""))
            os.replace(temporary_path, local_path)
            temporary_path = ""
            result.update(success=True, local_path=local_path)
            cleanup = self._run(["adb", "-s", device_ip, "shell", "rm", shlex.quote(remote_path)])
            if not cleanup["success"]:
                result["cleanup_error"] = cleanup.get("error", "unknown error")
            return result
        except Exception as exc:
            # 发布后仅可能远端清理失败，本地成功事实不能被清理异常改写。
            message = str(exc)
            if isinstance(exc, ArtifactError):
                message = QCoreApplication.translate("ADBLab", message)
            result["cleanup_error" if result["success"] else "error"] = message
            return result
        finally:
            # 只有成功产物交付路径。系统异常和外部命令可能带出用户目录或暂存文件名。
            for field_name in ("error", "cleanup_error"):
                if result.get(field_name):
                    result[field_name] = redact_diagnostic(
                        str(result[field_name]).replace(save_dir, "<path>") if save_dir
                        else str(result[field_name]),
                    )
            if temporary_path:
                try:
                    os.unlink(temporary_path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    result["cleanup_error"] = type(exc).__name__
            # 只释放本次进程跟踪；失败产物的身份随设备保留，关闭及保存成功则释放。
            self._rec_procs.stop(session.key)
            with self._record_lifecycle_lock:
                session.pull_pending = False
                session.save_retryable = (
                    complete and not result["success"] and not self.is_shutting_down()
                )
                result["retryable"] = session.save_retryable
                if session.save_retryable:
                    self._retain_recording_retry(device_ip, session)
                if (not session.save_retryable and self._record_sessions.get(device_ip) is session
                        and session.proc.poll() is not None):
                    self._record_sessions.pop(device_ip)

    # 输入事件

    @async_command
    def input_tap_async(self, device_ip: str, x: int, y: int) -> dict:
        sent, error = self._send_input(device_ip, f"tap {int(x)} {int(y)}")
        result = {"success": sent, "device_ip": device_ip, "x": x, "y": y}
        if error:
            result["error"] = error
        return result

    @async_command
    def input_swipe_async(
        self, device_ip: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300
    ) -> dict:
        sent, error = self._send_input(
            device_ip,
            f"swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration_ms)}",
        )
        result = {
            "success": sent,
            "device_ip": device_ip,
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "duration_ms": duration_ms,
        }
        if error:
            result["error"] = error
        return result

    @async_command
    def input_keyevent_async(self, device_ip: str, keycode: str) -> dict:
        sent, error = self._send_input(device_ip, f"keyevent {int(keycode)}")
        result = {"success": sent, "device_ip": device_ip, "keycode": keycode}
        if error:
            result["error"] = error
        return result

    def _send_input(self, device_ip: str, input_args: str) -> tuple[bool, str]:
        """复用持久 adb shell input 通道；失败时降级为有界同步命令并校验结果。

        返回 (是否成功, 错误信息)；成功时错误信息为空字符串。
        """
        try:
            sent = self._input_bridge().shell_input(input_args, device_id=device_ip)
            return sent, "" if sent else "input command failed"
        except Exception as exc:
            return False, str(exc)

    def _input_bridge(self):
        if self._adb_bridge is None:
            with self._adb_bridge_lock:
                if self._adb_bridge is None:
                    from core.adb_bridge import ADBBridge

                    self._adb_bridge = ADBBridge()
        return self._adb_bridge

    def close_input_sessions(self, device_ip: str | None = None):
        """关闭该模型持有的持久 input shell；device_ip 为空时关闭全部会话。

        ADBBridge 会在全部关闭后重抛首个错误；调用方只能确认已尝试关闭，不能据此把
        会话记为已退出。
        """
        if self._adb_bridge is not None:
            self._adb_bridge.close_input_sessions(device_ip)

    def shutdown(self):
        """关闭高级功能持有的长生命周期进程，防止主窗口退出后残留。"""
        self.begin_shutdown()
        with self._record_lifecycle_lock:
            self._rec_procs.stop_all()
        self.close_input_sessions()

    def wait_for_commands(self) -> None:
        """后台关闭线程同时排空普通命令和录屏专用池，确保模型释放前不留回调。"""
        super().wait_for_commands()
        self._record_pool.waitForDone()
        if self.is_shutting_down():
            with self._record_lifecycle_lock:
                self._record_sessions.clear()

    # 性能诊断

    @async_command
    def dumpsys_meminfo_async(self, device_ip: str, package: str = "") -> dict:
        cmd = ["adb", "-s", device_ip, "shell", "dumpsys", "meminfo"]
        if package:
            cmd.append(shlex.quote(package))
        return self._run_readonly(cmd, timeout=15, device_ip=device_ip, package=package)

    @async_command
    def dumpsys_cpuinfo_async(self, device_ip: str) -> dict:
        return self._run_readonly(
            ["adb", "-s", device_ip, "shell", "dumpsys", "cpuinfo"],
            timeout=15,
            device_ip=device_ip,
        )

    @async_command
    def dumpsys_battery_async(self, device_ip: str) -> dict:
        return self._run_readonly(
            ["adb", "-s", device_ip, "shell", "dumpsys", "battery"],
            timeout=15,
            device_ip=device_ip,
        )

    # Logcat 过滤

    @async_command(long_running=True)
    def logcat_filtered_async(
        self,
        device_ip: str,
        log_path: str,
        buffer: str = "main",
        priority: str = "V",
        tag_filter: str = "",
        regex: str = "",
        max_lines: str = "",
    ) -> dict:
        """导出一次有界 logcat 快照；成功后以临时文件加 os.replace 原子写入 log_path。

        过滤、优先级和行数限制作为 adb logcat 的独立参数传递；失败不发布部分文件。
        """
        cmd = ["adb", "-s", device_ip, "logcat", "-d", "-b", buffer]
        if tag_filter:
            cmd.extend(["-s", tag_filter])
        if priority != "V" and not tag_filter:
            cmd.append(f"*:{priority}")
        if regex:
            cmd.extend(["-e", regex])
        if max_lines:
            cmd.extend(["-m", max_lines])
        r = self._run_readonly(cmd, timeout=30, device_ip=device_ip)
        if r["success"]:
            try:
                atomic_write_text(log_path, r["output"])
            except OSError as exc:
                # 保留设备与目标身份，界面不能因本地写失败显示空设备。
                return {
                    "success": False,
                    "device_ip": device_ip,
                    "log_path": log_path,
                    "error": f"FileError: {exc}",
                }
            return {
                "success": True,
                "device_ip": device_ip,
                "log_path": log_path,
                "line_count": len(r["output"].splitlines()),
            }
        return r

    # 系统设置

    @async_command
    def settings_list_async(self, device_ip: str, namespace: str = "system") -> dict:
        return self._run_readonly(
            ["adb", "-s", device_ip, "shell", "settings", "list", shlex.quote(namespace)],
            timeout=15,
            device_ip=device_ip,
            namespace=namespace,
        )

    @async_command
    def settings_get_async(self, device_ip: str, namespace: str, key: str) -> dict:
        result = self._run_readonly(
            [
                "adb", "-s", device_ip, "shell", "settings", "get",
                shlex.quote(namespace), shlex.quote(key),
            ],
            device_ip=device_ip,
            key=key,
        )
        if result.get("success"):
            result["value"] = result.get("output", "")
        return result

    @async_command
    def settings_put_async(self, device_ip: str, namespace: str, key: str, value: str) -> dict:
        return self._run(
            [
                "adb", "-s", device_ip, "shell", "settings", "put",
                shlex.quote(namespace), shlex.quote(key), shlex.quote(value),
            ],
            device_ip=device_ip,
            key=key,
            value=value,
        )

    # 自定义 Shell 命令

    @async_command
    def run_shell_command_async(self, device_ip: str, command: str, timeout: int = 30) -> dict:
        """自定义命令可能依赖 stdin；在输入语义明确前保留原生执行。"""
        full_cmd = ["adb", "-s", device_ip, "shell", command]
        return self._run(
            full_cmd, timeout=timeout, native_only=True, device_ip=device_ip, command=command,
        )

    # 重启模式

    @async_command
    def reboot_mode_async(self, device_ip: str, mode: str) -> dict:
        """提交模式重启；超时表示结果未知，核实状态前不得自动重发。"""
        cmd = ["adb", "-s", device_ip, "reboot"]
        if mode != "system":
            cmd.append(mode)
        r = self._run(cmd, timeout=30, device_ip=device_ip, mode=mode)
        if r["success"]:
            return {
                "success": True,
                "device_ip": device_ip,
                "mode": mode,
                "requires_refresh": True,
                "output": (
                    f"Reboot request submitted for {mode}; device startup has not been verified"
                ),
            }
        if "timeout" in r.get("error", "").lower():
            return {
                "success": False, "device_ip": device_ip, "mode": mode,
                "requires_refresh": True,
                "error": "Reboot result unknown after timeout; check device status before retrying",
            }
        return {**r, "device_ip": device_ip, "mode": mode, "requires_refresh": False}

    # 文件管理

    @async_command
    def shell_ls_async(self, device_ip: str, path: str = "/sdcard") -> dict:
        return self._run_readonly(
            ["adb", "-s", device_ip, "shell", "ls", "-la", shlex.quote(path)],
            timeout=10,
            device_ip=device_ip,
            path=path,
        )

    @async_command(long_running=True)
    def push_file_async(self, device_ip: str, local_path: str, remote_path: str) -> dict:
        return self._run(
            ["adb", "-s", device_ip, "push", local_path, remote_path],
            timeout=60,
            device_ip=device_ip,
        )

    @async_command(long_running=True)
    def pull_file_async(self, device_ip: str, remote_path: str, local_path: str) -> dict:
        return self._run(
            ["adb", "-s", device_ip, "pull", remote_path, local_path],
            timeout=60,
            device_ip=device_ip,
        )

    # 扩展系统信息

    @async_command
    def get_device_uptime_async(self, device_ip: str) -> dict:
        return self._run_readonly(
            ["adb", "-s", device_ip, "shell", "uptime"],
            device_ip=device_ip,
        )

    @async_command
    def get_cpu_info_async(self, device_ip: str) -> dict:
        return self._run_readonly(
            ["adb", "-s", device_ip, "shell", "cat", "/proc/cpuinfo"],
            device_ip=device_ip,
        )

    @async_command
    def get_kernel_version_async(self, device_ip: str) -> dict:
        return self._run_readonly(
            ["adb", "-s", device_ip, "shell", "cat", "/proc/version"],
            device_ip=device_ip,
        )
