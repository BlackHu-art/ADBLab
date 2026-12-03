"""Windows x64 上按 USB 身份独占采集句柄，渲染交给固定 ABI 的本地实现。"""

from __future__ import annotations

import ctypes as ct
import hashlib
import logging
import os
import platform
from pathlib import Path
from threading import Lock

from . import CaptureError, VideoFrame

_U32 = ct.c_uint32
_I32 = ct.c_int32
_HANDLE = ct.c_uint64
_ABI = 18
_LOGGER = logging.getLogger(__name__)


class CaptureOptions(ct.Structure):
    """上游 v1.8.5-pre7 的版本化参数，保留字段始终初始化为零。"""

    _fields_ = [('size', _U32), ('api', _U32), ('width', _U32), ('height', _U32),
                ('fps', _U32), ('audio', _I32), ('volume', ct.c_float), ('reserved', _U32 * 5)]


class _CaptureStatus(ct.Structure):
    _fields_ = [('size', _U32), ('api', _U32), ('state', _I32), ('width', _U32),
                ('height', _U32), ('fps', ct.c_double), ('latency', ct.c_double),
                ('frames', _HANDLE), ('packets', _HANDLE), ('rate', _U32), ('channels', _U32),
                ('failure', _I32), ('stage', _I32), ('error', _I32), ('message', ct.c_wchar * 192)]


class VideoFrameInfo(ct.Structure):
    """固定 ABI 的解码帧描述；仅在截图时按此描述读取会话的 BGRA 像素。"""

    _fields_ = [('size', _U32), ('api', _U32), ('width', _U32), ('height', _U32),
                ('stride', _U32), ('format', _U32), ('timestamp', ct.c_int64)]

    def validate_bgra(self, size: int) -> None:
        """ABI 18 的此接口只输出紧密排列的 BGRA8，分配前及写入后均校验。"""
        if (self.api != _ABI or self.format != 1 or self.stride != self.width * 4
                or size != VideoFrame.byte_count(self.width, self.height, self.stride)):
            raise CaptureError('frame_unavailable')


def resolve_core_path() -> Path:
    """给启动器和预览子进程提供同一个官方组件绝对路径。"""
    configured = os.environ.get('ADBLAB_IPHONE_MIRROR_CORE')
    if configured:
        candidates = [Path(configured)]
    else:
        candidates = [Path(directory) / subdir / 'iPhoneMirror.Core.dll'
                      for key, subdir in [('ProgramFiles', 'iPhoneMirror'),
                                          ('LOCALAPPDATA', 'Programs/iPhoneMirror')]
                      if (directory := os.environ.get(key))]
    path = next((p for p in candidates if p.is_absolute() and p.is_file()), None)
    if path is None:
        raise CaptureError('backend_missing')
    return path.resolve()


def require_switch_helper(executable: Path, core: Path) -> None:
    """上游按宿主 EXE 定位 USB 切换工具，预检阻止从错误版本的布局启动。"""
    filename = 'iPhoneMirror.UsbConfigurationSwitch.exe'
    staged = executable.parent / filename
    vendored = core.parent / filename
    if not staged.is_file() or not vendored.is_file():
        raise CaptureError('switch_helper_missing')
    if staged.samefile(vendored):
        return
    with staged.open('rb') as left, vendored.open('rb') as right:
        published = hashlib.file_digest(right, 'sha256').digest()
        if hashlib.file_digest(left, 'sha256').digest() != published:
            raise CaptureError('backend_incompatible')


def _kernel():
    return getattr(ct, 'WinDLL')('kernel32', use_last_error=True)


def load_core():
    """校验真实宿主与辅助工具布局，再从本地目录加载 ABI 18 的官方库。"""
    if platform.machine().lower() not in ('amd64', 'x86_64') or ct.sizeof(ct.c_void_p) != 8:
        raise CaptureError('unsupported')
    path = resolve_core_path()
    kernel = _kernel()
    name = ct.create_unicode_buffer(32768)
    module_path = kernel.GetModuleFileNameW
    module_path.argtypes = [ct.c_void_p, ct.c_wchar_p, _U32]
    module_path.restype = _U32
    if not 0 < module_path(None, name, len(name)) < len(name):
        raise CaptureError('backend_incompatible')
    require_switch_helper(Path(name.value), path)
    # 延迟导入的 libusb 库也需要保持同目录；辅助进程拥有该搜索范围直到退出。
    dependency_dir = getattr(os, 'add_dll_directory')(str(path.parent))
    try:
        core = ct.CDLL(str(path), winmode=0x100 | 0x1000)
        setattr(core, '_adblab_dependency_dir', dependency_dir)
        specs = {
            'im_api_version': (_U32, []), 'im_initialize': (_I32, []), 'im_shutdown': (None, []),
            'im_session_create': (_I32, [ct.c_wchar_p, ct.POINTER(CaptureOptions),
                                         ct.POINTER(_HANDLE)]),
            'im_session_attach_preview': (_I32, [_HANDLE, ct.c_void_p]),
            'im_session_detach_preview': (None, [_HANDLE, ct.c_void_p]),
            'im_session_get_status': (_I32, [_HANDLE, ct.POINTER(_CaptureStatus)]),
            'im_session_copy_latest_video_frame': (
                _I32, [_HANDLE, ct.POINTER(VideoFrameInfo), ct.c_void_p,
                       ct.POINTER(_U32), _U32, _U32],
            ),
            'im_session_stop': (_I32, [_HANDLE]), 'im_session_destroy': (None, [_HANDLE]),
        }
        for name, (result, args) in specs.items():
            func = getattr(core, name)
            func.restype = result
            func.argtypes = args
        # pre6 和 pre7 都是 ABI 18；设备端音频路由控制只在后者导出。
        route_audio = getattr(core, 'im_session_set_audio_playback_preferences', None)
        if route_audio is not None:
            route_audio.restype = _I32
            route_audio.argtypes = [_HANDLE, _U32, _I32, _I32]
        return core
    except AttributeError as exc:
        dependency_dir.close()
        raise CaptureError('backend_incompatible') from exc
    except OSError as exc:
        dependency_dir.close()
        raise CaptureError('backend_missing') from exc


def _check(result: int) -> None:
    if result:
        reasons = {-4: 'driver_unavailable', -6: 'device_unavailable', -8: 'busy',
                   -9: 'driver_unavailable', -10: 'driver_unavailable'}
        raise CaptureError(reasons.get(result, 'capture_failed'))


class UsbTransitionGate:
    """串行化本登录会话内 ADBLab 各预览进程的 USB 配置切换及恢复。"""

    def __init__(self):
        self.kernel = _kernel()
        create = self.kernel.CreateMutexW
        create.argtypes = [ct.c_void_p, _I32, ct.c_wchar_p]
        create.restype = ct.c_void_p
        self.mutex = create(None, False, r'Local\ADBLab.iOS.USBTransition')
        if not self.mutex:
            raise CaptureError('backend_incompatible')
        self.kernel.WaitForSingleObject.argtypes = [ct.c_void_p, _U32]
        self.kernel.WaitForSingleObject.restype = _U32
        self.kernel.ReleaseMutex.argtypes = self.kernel.CloseHandle.argtypes = [ct.c_void_p]

    def acquire(self, timeout_ms: int) -> bool:
        status = self.kernel.WaitForSingleObject(self.mutex, timeout_ms)
        if status == 0x102:
            return False
        if status not in (0, 0x80):
            raise CaptureError('capture_failed')
        return True

    def release(self) -> None:
        self.kernel.ReleaseMutex(self.mutex)

    def close(self) -> None:
        self.kernel.CloseHandle(self.mutex)


class WindowsCapture:
    """跟踪本进程创建的唯一会话，即使绑定窗口失败也逐项释放。"""

    def __init__(self, core, gate=None):
        self.core = core
        self.initialized = False
        self.handle = 0
        self.hwnd = 0
        self.device_audio_route_requested = False
        self._frame_size = (0, 0)
        self.gate = gate
        self.gate_owned = False
        self.pending: tuple[str, int] | None = None
        self._frame_lock = Lock()

    @property
    def frame_size(self) -> tuple[int, int]:
        """返回最近轮询到的解码帧尺寸，首帧前和会话结束后均为零。"""
        return self._frame_size

    def start(self, udid: str, view: int) -> None:
        if self.core.im_api_version() != _ABI:
            raise CaptureError('backend_incompatible')
        if self.gate is not None:
            self.pending = udid, view
        else:
            self._open(udid, view)

    def _open(self, udid: str, view: int) -> None:
        _check(self.core.im_initialize())
        self.initialized = True
        options = CaptureOptions(size=ct.sizeof(CaptureOptions), api=_ABI)
        handle = _HANDLE()
        _check(self.core.im_session_create(udid, ct.byref(options), ct.byref(handle)))
        self.handle = handle.value
        # 保留上游默认缓冲和音画同步设置；接受路由请求不代表设备已经切换音频输出。
        route_audio = getattr(self.core, 'im_session_set_audio_playback_preferences', None)
        requested = False
        if route_audio is None:
            _LOGGER.info("iOS USB 音频路由接口不可用，保留默认输出")
        else:
            try:
                requested = route_audio(self.handle, 0, 0, 1) == 0
            except OSError:
                _LOGGER.warning("iOS USB 音频路由调用失败，保留默认输出")
            else:
                if not requested:
                    _LOGGER.warning("iOS USB 音频路由请求未获接受，保留默认输出")
        _check(self.core.im_session_attach_preview(self.handle, view))
        self.hwnd = view
        self.device_audio_route_requested = requested

    def poll(self) -> bool:
        if self.pending and self.gate is not None:
            if not self.gate.acquire(0):
                return False
            self.gate_owned = True
            pending, self.pending = self.pending, None
            self._open(*pending)
        status = _CaptureStatus(size=ct.sizeof(_CaptureStatus), api=_ABI)
        _check(self.core.im_session_get_status(self.handle, ct.byref(status)))
        if status.state in (6, 7):
            reasons = {3: 'driver_unavailable', 8: 'device_unavailable', 10: 'busy'}
            raise CaptureError(reasons.get(status.failure, 'capture_failed'))
        info = VideoFrameInfo(size=ct.sizeof(VideoFrameInfo))
        size = _U32()
        # 轮询仅查询元数据，无需拷贝像素；旋转或分辨率改变后也以最新解码帧为准。
        result = self.core.im_session_copy_latest_video_frame(
            self.handle, ct.byref(info), None, ct.byref(size), 0, 0,
        )
        if result not in (-7, -3, 0):
            _check(result)
        received = result in (-3, 0) and min(info.width, info.height, size.value) > 0
        self._frame_size = (info.width, info.height) if received else (0, 0)
        if received and self.gate_owned and self.gate is not None:
            self.gate.release()
            self.gate_owned = False
        return received

    def copy_frame(self) -> VideoFrame:
        """按当前会话读取设备原始画幅；转屏变大可扩容一次，两次读取均以 DLL 回填为准。"""
        with self._frame_lock:
            if not self.hwnd or not self.handle:
                raise CaptureError('frame_unavailable')
            info = VideoFrameInfo(size=ct.sizeof(VideoFrameInfo))
            size = _U32()
            copy = self.core.im_session_copy_latest_video_frame
            try:
                result = copy(self.handle, ct.byref(info), None, ct.byref(size), 0, 0)
                capacity = 0
                for _ in range(2):
                    if result != -3 or size.value <= capacity:
                        break
                    info.validate_bgra(size.value)
                    capacity = size.value
                    pixels = ct.create_string_buffer(capacity)
                    result = copy(self.handle, ct.byref(info), pixels, ct.byref(size), 0, 0)
                    if result == 0:
                        info.validate_bgra(size.value)
                        if size.value <= capacity:
                            return VideoFrame(info.width, info.height, info.stride,
                                              ct.string_at(pixels, size.value))
                        break
                    del pixels
            except (MemoryError, OSError) as exc:
                raise CaptureError('frame_unavailable') from exc
        raise CaptureError('frame_unavailable')

    def close(self) -> None:
        """等后台截图读完再释放设备句柄；常规帧轮询不争用截图锁。"""
        with self._frame_lock:
            self._frame_size = (0, 0)
            self.device_audio_route_requested = False
            try:
                if self.handle and self.gate is not None and not self.gate_owned:
                    self.gate_owned = self.gate.acquire(50000)
                    if not self.gate_owned:
                        raise CaptureError('cleanup_failed')
                self._release_session()
            finally:
                if self.gate is not None:
                    if self.gate_owned:
                        self.gate.release()
                        self.gate_owned = False
                    self.gate.close()
                    self.gate = None

    def _release_session(self) -> None:
        result = 0
        if self.hwnd:
            self.core.im_session_detach_preview(self.handle, self.hwnd)
            self.hwnd = 0
        if self.handle:
            result = self.core.im_session_stop(self.handle)
            self.core.im_session_destroy(self.handle)
            self.handle = 0
        if self.initialized:
            self.core.im_shutdown()
            self.initialized = False
        if result:
            raise CaptureError('cleanup_failed')
