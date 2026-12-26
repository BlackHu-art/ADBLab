"""缓存当前设备信息，并仅持久化可用于 IP 连接的历史记录。"""

import copy
import os
import shutil
import tempfile
import time
from concurrent.futures import CancelledError
from datetime import datetime
from threading import Event, RLock
from typing import Literal

import yaml

from core.log_service import LogService
from utils.adb_targets import normalize_adb_connect_target
from utils.resource_path import resource_path
from utils.user_data import user_config_path


class DeviceStore:
    """维护设备信息快照，并以原子替换方式保存 IP 连接历史。

    USB、模拟器等非 IP 设备的属性仅供当前进程展示，不进入连接历史或磁盘文件。
    加载失败时尝试备份损坏的用户文件，并保留已有内存快照；写入失败会清理临时文件并
    将异常交给调用方处理。
    """

    _lock = RLock()
    # 状态锁只保护内存快照；持久化锁串行化慢 I/O，避免 GUI 读取等待 fsync。
    _persist_lock = RLock()
    # 未保全时必须显式重载。只完成备份但未读到内容时，写前可再核实一次正本。
    _protected_paths: dict[str, Literal["blocked", "recheck"]] = {}
    _devices = {}
    _file_path = user_config_path("connected_devices.yaml")
    _legacy_file_path = resource_path("resources/connected_devices.yaml")
    # 端点防护（如火绒企业版）会瞬时锁定或在文件尾部附加扫描块：读取按瞬态
    # 错误重试，写入失败重试一次，避免设备列表因监控拦截被清空。
    _LOAD_RETRIES = 2
    _LOAD_RETRY_DELAY_S = 0.3
    _SAVE_RETRIES = 1
    _SAVE_RETRY_DELAY_S = 0.2

    @classmethod
    def load(cls, cancel_event: Event | None = None):
        """串行化启动加载与保存，并保留启动取消的有界等待语义。"""
        if cancel_event is None:
            cls._persist_lock.acquire()
        else:
            while not cls._persist_lock.acquire(timeout=0.05):
                cls._check_cancelled(cancel_event)
        try:
            cls._load(cancel_event)
        finally:
            cls._persist_lock.release()

    @classmethod
    def _load(cls, cancel_event: Event | None = None):
        """加载用户设备文件；加载失败保留内存快照并备份损坏文件。

        端点防护可能瞬时锁文件或在文件尾部附加扫描块，因此读取失败按瞬态
        错误重试，解析失败先尝试仅取第一个 YAML 文档；所有失败路径都不清
        空已有内存快照，避免打包环境下设备列表被清空。
        可选取消事件只供启动门禁使用；取消时抛出 CancelledError，跳过后续重试、
        修复和快照发布。已进入的系统 I/O 必须自然返回，不强杀线程。
        """
        if cancel_event is None:
            cls._lock.acquire()
        else:
            # 仅启动加载采用有界等锁，关闭时无需等待其他设备操作释放锁。
            cls._check_cancelled(cancel_event)
            while not cls._lock.acquire(timeout=0.05):
                cls._check_cancelled(cancel_event)
        source_path = None
        try:
            cls._check_cancelled(cancel_event)
            # 只有明确缺失才能回退旧文件。属性读取被拒时也要保留主路径写保护。
            for source_path in (cls._file_path, cls._legacy_file_path):
                try:
                    os.stat(source_path)
                except FileNotFoundError:
                    continue
                except OSError as error:
                    cls._protected_paths[os.path.normcase(os.path.abspath(source_path))] = "blocked"
                    cls._check_cancelled(cancel_event)
                    cls._note_load_failure(type(error).__name__)
                    return
                break
            else:
                return
            cls._protected_paths[os.path.normcase(os.path.abspath(source_path))] = "blocked"
            loaded = cls._read_snapshot(source_path, cancel_event)
            if loaded is None:
                return
            history = cls._connection_snapshot(loaded)
            cls._check_cancelled(cancel_event)
            if history != loaded or (source_path != cls._file_path and history):
                try:
                    cls._persist_snapshot(history, cancel_event=cancel_event)
                except OSError:
                    # 清理或迁移失败仍可使用合法地址，后续保存会再次过滤并重试。
                    LogService().log("WARNING", "连接历史清理未能写入，已过滤显示；下次保存时重试")
            cls._check_cancelled(cancel_event)
            cls._devices = history
        except BaseException:
            # 解析后的临时解锁仅供本轮规范化回写；未发布快照就退出时恢复保护，
            # 避免取消后仍由旧内存覆盖文件。持久化锁保证其他保存看不到临时解锁。
            if source_path is not None:
                cls._protected_paths[os.path.normcase(os.path.abspath(source_path))] = "blocked"
            raise
        finally:
            cls._lock.release()

    @staticmethod
    def _check_cancelled(cancel_event: Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("device history startup load cancelled")

    @classmethod
    def _retry_delay(cls, delay: float, cancel_event: Event | None) -> None:
        """默认同步调用保持原重试策略；启动取消可立即唤醒重试等待。"""
        if cancel_event is None:
            time.sleep(delay)
        elif cancel_event.wait(delay):
            cls._check_cancelled(cancel_event)

    @staticmethod
    def _connection_snapshot(snapshot: dict) -> dict:
        """复用连接准入边界筛选 IP:port，保留合法记录的别名及完整元数据。"""
        history = {}
        for alias, info in snapshot.items():
            if not isinstance(info, dict):
                continue
            target, error = normalize_adb_connect_target(str(info.get("ip", "")))
            if not error:
                history[alias] = {**copy.deepcopy(info), "ip": target}
        return history

    @classmethod
    def _read_snapshot(cls, source_path: str, cancel_event: Event | None = None) -> dict | None:
        """读取并解析设备快照；失败返回 None，绝不修改内存快照。"""
        raw = cls._read_text_with_retry(source_path, cancel_event)
        if raw is None:
            return None
        try:
            cls._check_cancelled(cancel_event)
            snapshot = cls._parse_snapshot(raw, strict=True)
            cls._check_cancelled(cancel_event)
            cls._protected_paths.pop(os.path.normcase(os.path.abspath(source_path)), None)
            return snapshot
        except (yaml.YAMLError, ValueError) as exc:
            cls._note_load_failure(type(exc).__name__)
            try:
                tolerant = cls._parse_snapshot(raw, strict=False)
            except (yaml.YAMLError, ValueError):
                tolerant = None
            if tolerant is None:
                cls._check_cancelled(cancel_event)
                if source_path == cls._file_path and os.path.isfile(source_path):
                    cls._backup_corrupt_file(source_path)
                return None
            # 文件尾部带监控附加块但首个文档合法：采用数据并回写规范化文件，
            # 不产生 corrupt 备份，避免干扰反复出现时备份文件堆积。
            cls._check_cancelled(cancel_event)
            cls._protected_paths.pop(os.path.normcase(os.path.abspath(source_path)), None)
            try:
                cls._persist_snapshot(copy.deepcopy(tolerant), cancel_event=cancel_event)
            except OSError:
                pass
            return tolerant

    @classmethod
    def _read_text_with_retry(cls, path: str, cancel_event: Event | None = None) -> str | None:
        """按瞬态错误重试读取文本；持续失败时备份并记录原因。"""
        last_error: BaseException | None = None
        for attempt in range(cls._LOAD_RETRIES + 1):
            cls._check_cancelled(cancel_event)
            try:
                with open(path, encoding="utf-8") as f:
                    return f.read()
            except OSError as exc:
                last_error = exc
                if attempt < cls._LOAD_RETRIES:
                    cls._retry_delay(cls._LOAD_RETRY_DELAY_S, cancel_event)
            except UnicodeDecodeError as exc:
                last_error = exc
                break
        cls._check_cancelled(cancel_event)
        cls._note_load_failure(type(last_error).__name__ if last_error is not None else "Unknown")
        if path == cls._file_path and os.path.isfile(path):
            cls._backup_corrupt_file(path, read_error=isinstance(last_error, OSError))
        return None

    @staticmethod
    def _parse_snapshot(raw: str, *, strict: bool) -> dict:
        """解析设备快照；strict 失败时按非严格模式只取第一个合法文档。"""
        if strict:
            content = yaml.safe_load(raw)
            # 只有空文档代表空快照；列表、布尔值和零仍须经过映射类型校验。
            if content is None:
                content = {}
        else:
            # 端点防护附加的扫描块常以 NUL 字节开始；先截断再按多文档解析，
            # 只采用第一个映射文档，忽略其余内容。
            text = raw.split("\x00", 1)[0]
            content = None
            for doc in yaml.safe_load_all(text):
                if isinstance(doc, dict):
                    content = doc
                    break
            if content is None:
                raise ValueError("no YAML mapping document in device store")
        if not isinstance(content, dict):
            raise ValueError("device store is not a YAML mapping")
        return {
            str(device_id): copy.deepcopy(info)
            for device_id, info in content.items()
            if isinstance(info, dict)
        }

    @classmethod
    def _note_load_failure(cls, error_type: str) -> None:
        """复用应用警告入口；仅服务不可用时兜底，避免重复打印或绕过关闭拒收。"""
        message = f"DeviceStore 加载失败：{error_type}，已保留内存中的设备列表"
        try:
            LogService().log("WARNING", message)
        except Exception:
            LogService.write_developer_console("ERROR", message)

    @classmethod
    def _recheck_history_for_write(cls) -> None:
        """持久化锁内核实当前正本，保留内存中的 USB 属性，不合并过期的 IP 记录。"""
        key = os.path.normcase(os.path.abspath(cls._file_path))
        if cls._protected_paths.get(key) != "recheck":
            return
        try:
            with open(cls._file_path, encoding="utf-8") as file:
                history = cls._connection_snapshot(cls._parse_snapshot(file.read(), strict=True))
        except (OSError, yaml.YAMLError, ValueError) as error:
            # 正本也可能在备份后被替换。仅允许加载流程确认损坏、备份并解除保护。
            raise OSError("设备历史仍不可读，拒绝覆盖；请重新加载后重试") from error
        with cls._lock:
            stale = cls._connection_snapshot(cls._devices)
            live = {alias: info for alias, info in cls._devices.items() if alias not in stale}
            cls._devices = {**live, **history}
            del cls._protected_paths[key]

    @classmethod
    def save(cls):
        """保存 IP 连接历史；落盘期间不持有内存状态锁。"""
        with cls._persist_lock:
            cls._recheck_history_for_write()
            with cls._lock:
                snapshot = copy.deepcopy(cls._devices)
            cls._persist_snapshot(snapshot)

    @classmethod
    def _persist_snapshot(cls, snapshot: dict, *, cancel_event: Event | None = None) -> None:
        """所有写入路径只保存 IP 历史；原子写盘重试后仍失败则向调用方抛出。"""
        cls._check_cancelled(cancel_event)
        if os.path.normcase(os.path.abspath(cls._file_path)) in cls._protected_paths:
            raise OSError("设备历史未安全读取或备份，拒绝覆盖；请重新加载后重试")
        snapshot = cls._connection_snapshot(snapshot)
        for attempt in range(cls._SAVE_RETRIES + 1):
            cls._check_cancelled(cancel_event)
            try:
                if cancel_event is None:
                    cls._write_snapshot_atomic(snapshot)
                else:
                    cls._write_snapshot_atomic(snapshot, cancel_event=cancel_event)
                return
            except OSError:
                if attempt < cls._SAVE_RETRIES:
                    cls._retry_delay(cls._SAVE_RETRY_DELAY_S, cancel_event)
                else:
                    raise

    @classmethod
    def initialize_empty(cls):
        with cls._persist_lock, cls._lock:
            cls._devices = {}

    @classmethod
    def _write_snapshot_atomic(cls, snapshot: dict, *, cancel_event: Event | None = None):
        """写入同目录临时文件并原子替换目标文件，失败时清理临时文件。"""
        directory = os.path.dirname(cls._file_path)
        os.makedirs(directory, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(
            prefix=".connected_devices_",
            suffix=".yaml.tmp",
            dir=directory,
        )
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                yaml.safe_dump(snapshot, f, allow_unicode=True, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            cls._check_cancelled(cancel_event)
            os.replace(tmp_path, cls._file_path)
        except BaseException:
            # 取消迁移抛出的 CancelledError 继承 BaseException；不清理会留下 .tmp 文件。
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

    @classmethod
    def _backup_corrupt_file(cls, path: str, *, read_error: bool = False):
        """保全原文件。读取失败不代表文件损坏，成功复制仍须先验证正本。"""
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
        backup_path = f"{path}.corrupt-{timestamp}"
        try:
            shutil.copy2(path, backup_path)
        except OSError:
            return
        key = os.path.normcase(os.path.abspath(path))
        if read_error:
            cls._protected_paths[key] = "recheck"
        else:
            cls._protected_paths.pop(key, None)

    @classmethod
    def add_device(
        cls,
        alias: str,
        ip: str,
        brand: str = "Unknown",
        model: str = "Unknown",
        android_version: str = "",
    ):
        cls.upsert_devices(
            [
                {
                    "alias": alias,
                    "ip": ip,
                    "Brand": brand,
                    "Model": model,
                    "Aversion": str(android_version),
                }
            ]
        )

    @classmethod
    def upsert_devices(cls, devices: list[dict]):
        """独立的非 IP 属性立即发布；涉及新增或移除 IP 的别名只在落盘成功后发布。"""
        changes = {}
        for device in devices:
            if not isinstance(device, dict):
                continue
            ip = str(device.get("ip", "")).strip()
            if not ip:
                continue
            alias = str(device.get("alias") or f"device_{ip}")
            # 概览查询失败也可能回传占位值，不能据此清掉同一端点的已知属性。
            info = {"ip": ip}
            for key in ("Brand", "Model", "Aversion"):
                value = device.get(key)
                if isinstance(value, str) and value.strip().casefold() not in ("", "unknown"):
                    info[key] = value
            changes[alias] = info
        if not changes:
            return
        with cls._persist_lock:
            with cls._lock:
                # 同一别名从 IP 改为 USB 时，也要删除磁盘中的旧连接地址。
                previous_entries = {alias: cls._devices.get(alias) for alias in changes}
            history_aliases = (
                cls._connection_snapshot(changes).keys()
                | cls._connection_snapshot(previous_entries).keys()
            )
            # 概览会把 USB 和无线设备一起送来。历史重读或写盘失败不能阻断 USB 更新。
            memory_updates = {
                alias: cls._merge_device_info(previous_entries[alias], info)
                for alias, info in changes.items() if alias not in history_aliases
            }
            if memory_updates:
                with cls._lock:
                    cls._devices = {**cls._devices, **memory_updates}
            if not history_aliases:
                return
            cls._recheck_history_for_write()
            with cls._lock:
                snapshot = cls._devices.copy()
                # 重读可能恢复和非 IP 设备同名的旧历史，要基于正本重新应用本次变更。
                for alias, info in changes.items():
                    snapshot[alias] = cls._merge_device_info(snapshot.get(alias), info)
            cls._persist_snapshot(snapshot)
            # 只有成功落盘的 IP 更新才能进入后续保存使用的内存快照。
            with cls._lock:
                cls._devices = snapshot

    @staticmethod
    def _merge_device_info(previous: dict | None, info: dict) -> dict:
        """同一端点保留尚未重新读到的属性；别名换用其他端点时不沿用旧属性。"""
        if isinstance(previous, dict) and previous.get("ip") == info["ip"]:
            return {**previous, **info}
        return {"Brand": "Unknown", "Model": "Unknown", "Aversion": "", **info}

    @classmethod
    def get_all(cls):
        with cls._lock:
            return [(alias, copy.deepcopy(data)) for alias, data in cls._devices.items()]

    @classmethod
    def get_basic_devices_info(cls):
        """返回连接下拉框的 IP 历史；在线 USB 属性仍可通过完整信息接口读取。"""
        with cls._lock:
            return [
                (data.get("Brand", "Unknown"), data.get("Model", "Unknown"), data.get("ip", ""))
                for data in cls._connection_snapshot(cls._devices).values()
                if isinstance(data, dict)
            ]

    @classmethod
    def get_full_devices_info(cls, ip_list: list[str]) -> list[dict]:
        with cls._lock:
            return [
                copy.deepcopy(device)
                for device in cls._devices.values()
                if isinstance(device, dict) and device.get("ip") in ip_list
            ]
