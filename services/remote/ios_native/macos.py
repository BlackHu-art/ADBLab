"""在独立 Cocoa 进程中选择有线 iOS 屏幕源，预览层直接渲染原生画面。"""

from __future__ import annotations

import ctypes as ct
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from functools import cache
from typing import Any, cast

from . import CaptureError, VideoFrame, capture_uuid, normalize_udid


def select_muxed_device(udid: str, devices):
    """仅接受唯一且完整匹配的采集标识，同名设备及模糊匹配不能获得准入。"""
    key = normalize_udid(udid)
    matches = [device for device in devices
               if key and normalize_udid(str(device.uniqueID())) == key]
    return matches[0] if len(matches) == 1 else None


def match_screen_source(udid: str, devices, binding: str, wired: frozenset[str] | set[str]):
    """只有稳定绑定或唯一 USB 对唯一有线 Apple 屏幕时才接受不透明采集 ID。"""
    matched = select_muxed_device(udid, devices)
    if matched is not None:
        return matched, ''
    sources = [dev for dev in devices if str(dev.modelID()) in {
        'iOS Device', 'iOSScreenCapture', 'iOSScreenCaptureDevice',
    } and str(dev.manufacturer()).strip().casefold() in {'apple', 'apple inc.'}]
    if binding:
        known = [dev for dev in sources if capture_uuid(str(dev.uniqueID())) == binding]
        if len(known) == 1:
            return known[0], binding
    if len(sources) == 1 and wired == {normalize_udid(udid)}:
        alias = capture_uuid(str(sources[0].uniqueID()))
        if alias:
            return sources[0], alias
    return None, ''


@cache
def _delegate_type():
    if sys.platform != 'darwin':
        raise CaptureError('backend_incompatible')
    import AVFoundation  # noqa: F401
    import CoreMedia
    import Foundation
    import objc
    import Quartz

    # PyObjC 在运行时向框架注册类、协议、选择器与 C 函数。
    runtime = cast(Any, objc)
    media = cast(Any, CoreMedia)
    graphics = cast(Any, Quartz)
    ns_object = cast(Any, Foundation).NSObject

    protocol = runtime.protocolNamed('AVCaptureVideoDataOutputSampleBufferDelegate')

    # 协议是 PyObjC 元类的注册参数，回调签名由运行时依据协议生成。
    delegate_options = {"protocols": [protocol]}

    class ADBLabUSBFrameDelegate(ns_object, **delegate_options):
        frame_dimensions = runtime.ivar()
        sample_renderer = runtime.ivar()
        latest_image = runtime.ivar()
        received_image = runtime.ivar(type=runtime._C_NSBOOL)

        def captureOutput_didOutputSampleBuffer_fromConnection_(self, output, sample, connection):
            # 使用当前显示尺寸以计入像素宽高比，整对发布避免转屏时读取到混合尺寸。
            image = media.CMSampleBufferGetImageBuffer(sample)
            if image is None:
                return
            # 首个图像进入回调即结束设备供帧等待，即使渲染器因背压丢弃该帧。
            if not self.received_image:
                self.received_image = True
            renderer = self.sample_renderer
            if renderer is not None:
                if renderer.requiresFlushToResumeDecoding():
                    renderer.flush()
                if not renderer.isReadyForMoreMediaData():
                    return
                # 标记单个视频样本立即上屏，跳过源时间戳排期；采集串行队列不积压旧帧。
                attachments = media.CMSampleBufferGetSampleAttachmentsArray(sample, True)
                attachments[0][media.kCMSampleAttachmentKey_DisplayImmediately] = True
                renderer.enqueueSampleBuffer_(sample)
            # 仅持有最近接纳的一帧；用户复制时才读取像素，不在播放路径做图像转换。
            self.latest_image = image
            size = graphics.CVImageBufferGetDisplaySize(image)
            dimensions = round(size.width), round(size.height)
            if dimensions != self.frame_dimensions:
                self.frame_dimensions = dimensions

    return ADBLabUSBFrameDelegate


def check_frame_delegate() -> bool:
    """验证打包后的回调协议与接收类，无需枚举设备或开启采集会话。"""
    delegate = _delegate_type().alloc().init()
    selector = b"captureOutput:didOutputSampleBuffer:fromConnection:"
    return bool(delegate.respondsToSelector_(selector))


class WiredSourceDiscovery:
    """注册 DAL 设备列表监听并保持到会话退出，触发系统重新发布有线屏幕源。"""

    def __init__(self, constants, lib):
        self.lib = lib
        self.c = constants
        self.system = constants.kCMIOObjectSystemObject
        self.devices = self._address(constants.kCMIOHardwarePropertyDevices)
        self.registered = False
        self.wired_enabled = False
        listener = ct.CFUNCTYPE(ct.c_int32, ct.c_uint32, ct.c_uint32, ct.c_void_p, ct.c_void_p)
        self.listener = listener(lambda *_: 0)
        u32, ptr = ct.c_uint32, ct.c_void_p
        calls = {'CMIOObjectSetPropertyData': [u32, ptr, u32, ptr, u32, ptr],
                 'CMIOObjectAddPropertyListener': [u32, ptr, listener, ptr],
                 'CMIOObjectRemovePropertyListener': [u32, ptr, listener, ptr],
                 'CMIOObjectGetPropertyDataSize': [u32, ptr, u32, ptr, ptr],
                 'CMIOObjectGetPropertyData': [u32, ptr, u32, ptr, u32, ptr, ptr]}
        for name, params in calls.items():
            api = getattr(lib, name)
            api.argtypes = params
            api.restype = ct.c_int32

    def _address(self, selector):
        return (ct.c_uint32 * 3)(selector, self.c.kCMIOObjectPropertyScopeGlobal,
                                 self.c.kCMIOObjectPropertyElementMain)

    def _set(self, selector: int, flag: int) -> int:
        # 此系统调用使用裸 void*；PyObjC 的数组转换不能表示该输入缓冲区。
        return self.lib.CMIOObjectSetPropertyData(
            self.system, self._address(selector), 0, None, 4, ct.byref(ct.c_uint32(flag)),
        )

    def start(self) -> None:
        if self._set(self.c.kCMIOHardwarePropertyAllowWirelessScreenCaptureDevices, 0):
            raise CaptureError('backend_incompatible')
        if self._set(self.c.kCMIOHardwarePropertyAllowScreenCaptureDevices, 1):
            raise CaptureError('backend_incompatible')
        self.wired_enabled = True
        if self.lib.CMIOObjectAddPropertyListener(self.system, self.devices, self.listener, None):
            raise CaptureError('backend_incompatible')
        self.registered = True

    def refresh(self) -> None:
        size = ct.c_uint32()
        rc = self.lib.CMIOObjectGetPropertyDataSize(
            self.system, self.devices, 0, None, ct.byref(size),
        )
        if not rc and 0 < size.value <= 65536:
            buf = ct.create_string_buffer(size.value)
            self.lib.CMIOObjectGetPropertyData(
                self.system, self.devices, 0, None, size.value, ct.byref(size), buf,
            )

    def close(self) -> None:
        if self.registered:
            self.lib.CMIOObjectRemovePropertyListener(
                self.system, self.devices, self.listener, None,
            )
            self.registered = False
        if self.wired_enabled:
            self._set(self.c.kCMIOHardwarePropertyAllowScreenCaptureDevices, 0)
            self.wired_enabled = False


def _load_capture_frameworks() -> tuple[Any, Any, Any, Any, Any]:
    """仅在创建 macOS 采集后端时加载框架，其他平台可以独立使用设备匹配逻辑。"""
    if sys.platform != 'darwin':
        raise CaptureError('backend_incompatible')
    import AVFoundation
    import CoreMediaIO
    import dispatch
    import objc
    import Quartz

    return AVFoundation, CoreMediaIO, dispatch, objc, Quartz


class MacCapture:
    """每个辅助进程只打开一个源；后台启动采集，退出预览事件循环后同步释放。"""

    def __init__(self):
        self.av, cmio, self._dispatch, self._objc, self._graphics = _load_capture_frameworks()
        self.source_monitor = WiredSourceDiscovery(cmio, ct.CDLL(
            '/System/Library/Frameworks/CoreMediaIO.framework/CoreMediaIO',
        ))
        self.discovery: Any = None
        self.binding = ''
        self.confirmed_binding = ''
        self.pending_binding = ''
        self.udid = ''
        self.view = 0
        self.next_scan = 0.0
        self.deadline = 0.0
        self.device = None
        self.session: Any = None
        self.layer = None
        self.output = None
        self.delegate: Any = None
        self.queue = None
        self.start_thread = None
        self.start_failed = threading.Event()
        self.start_done = threading.Event()
        self.stop_requested = threading.Event()
        self.usb_runner = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ios-usb-verify')
        self.usb_probe: Future[frozenset[str] | None] | None = None
        self._image_context: Any = None

    @property
    def frame_size(self) -> tuple[int, int]:
        """返回最近一个解码帧的显示尺寸，尚无图像或已释放时为零。"""
        size = self.delegate.frame_dimensions if self.delegate is not None else None
        return size if size and min(size) > 0 else (0, 0)

    @property
    def waiting_for_device_frame(self) -> bool:
        """已连通的有线采集会话尚待手机输出首个图像样本时为真。"""
        if (self.delegate is None or self.delegate.received_image or self.stop_requested.is_set()
                or not self.start_done.is_set() or self.start_failed.is_set()):
            return False
        if (self.device is None or not self.device.isConnected()
                or self.session is None or not self.session.isRunning()
                or self.layer is None or self.output is None):
            return False
        connection = self.output.connectionWithMediaType_(self.av.AVMediaTypeVideo)
        if connection is None or not connection.isEnabled() or not connection.isActive():
            return False
        renderer = self.delegate.sample_renderer
        return renderer is None or (
            renderer.status() != self.av.AVQueuedSampleBufferRenderingStatusFailed
            and not renderer.requiresFlushToResumeDecoding()
            and bool(renderer.isReadyForMoreMediaData())
        )

    def copy_frame(self) -> VideoFrame:
        """在截图工作线程复制本会话的解码帧；持有源缓冲直到色彩转换结束。"""
        graphics = self._graphics
        with self._objc.autorelease_pool():
            source = self.delegate.latest_image if self.delegate is not None else None
            if source is None:
                raise CaptureError("frame_unavailable")
            width = graphics.CVPixelBufferGetWidth(source)
            height = graphics.CVPixelBufferGetHeight(source)
            VideoFrame.byte_count(width, height, width * 4)
            status, target = graphics.CVPixelBufferCreate(
                None, width, height, graphics.kCVPixelFormatType_32BGRA,
                {graphics.kCVPixelBufferIOSurfacePropertiesKey: {}}, None,
            )
            if status != 0 or target is None:
                raise CaptureError("frame_unavailable")
            if self._image_context is None:
                self._image_context = graphics.CIContext.contextWithOptions_(None)
            image = graphics.CIImage.imageWithCVPixelBuffer_(source)
            color = graphics.CGColorSpaceCreateWithName(graphics.kCGColorSpaceSRGB)
            self._image_context.render_toCVPixelBuffer_bounds_colorSpace_(
                image, target, image.extent(), color,
            )
            stride = graphics.CVPixelBufferGetBytesPerRow(target)
            size = VideoFrame.byte_count(width, height, stride)
            readonly = graphics.kCVPixelBufferLock_ReadOnly
            if graphics.CVPixelBufferLockBaseAddress(target, readonly) != 0:
                raise CaptureError("frame_unavailable")
            try:
                pixels = bytes(graphics.CVPixelBufferGetBaseAddress(target).as_buffer(size))
            finally:
                graphics.CVPixelBufferUnlockBaseAddress(target, readonly)
            return VideoFrame(width, height, stride, pixels)

    def start(self, udid: str, view: int) -> None:
        self.udid = udid
        self.view = view
        access = self.av.AVCaptureDevice.authorizationStatusForMediaType_(self.av.AVMediaTypeVideo)
        if access == self.av.AVAuthorizationStatusNotDetermined:
            # 系统掌管提示；停止请求依旧由事件循环受理。
            self.av.AVCaptureDevice.requestAccessForMediaType_completionHandler_(
                self.av.AVMediaTypeVideo, lambda granted: None,
            )
        elif access != self.av.AVAuthorizationStatusAuthorized:
            raise CaptureError('permission_denied')
        self.source_monitor.start()
        av = self.av
        external = getattr(av, 'AVCaptureDeviceTypeExternal', None)
        external = external or av.AVCaptureDeviceTypeExternalUnknown
        discovery = av.AVCaptureDeviceDiscoverySession
        self.discovery = discovery.discoverySessionWithDeviceTypes_mediaType_position_(
            [external], av.AVMediaTypeMuxed, av.AVCaptureDevicePositionUnspecified,
        )

    def _connect(self, device) -> None:
        runtime = self._objc
        av = self.av
        session = av.AVCaptureSession.alloc().init()
        input_, _ = av.AVCaptureDeviceInput.deviceInputWithDevice_error_(device, None)
        if input_ is None or not session.canAddInput_(input_):
            raise CaptureError('device_unavailable')
        session.addInput_(input_)
        output = av.AVCaptureVideoDataOutput.alloc().init()
        output.setAlwaysDiscardsLateVideoFrames_(True)
        if not session.canAddOutput_(output):
            raise CaptureError('capture_failed')
        session.addOutput_(output)
        self.device = device
        self.session = session
        self.output = output
        self.delegate = _delegate_type().alloc().init()
        self._attach_preview()
        self.queue = self._dispatch.dispatch_queue_create(b'ADBLab.ios.preview', None)
        output.setSampleBufferDelegate_queue_(self.delegate, self.queue)

        def start_session():
            try:
                with runtime.autorelease_pool():
                    session.startRunning()
            except Exception:
                self.start_failed.set()
            finally:
                self.start_done.set()

        self.start_thread = threading.Thread(target=start_session, name='ios-capture-start')
        self.start_thread.start()

    def _attach_preview(self) -> None:
        """在 Cocoa 主线程挂载原生层，macOS 14 起从采集回调直接提交像素缓冲。"""
        graphics = self._graphics
        view = self._objc.objc_object(c_void_p=self.view)
        view.setWantsLayer_(True)
        root = view.layer()
        display = self.av.AVSampleBufferDisplayLayer
        if display.instancesRespondToSelector_(b'sampleBufferRenderer'):
            layer = display.layer()
            self.delegate.sample_renderer = layer.sampleBufferRenderer()
        else:
            # 旧系统没有支持后台入队的独立渲染器，继续由采集会话管理预览。
            layer = self.av.AVCaptureVideoPreviewLayer.layerWithSession_(self.session)
        self.layer = layer
        layer.setVideoGravity_(self.av.AVLayerVideoGravityResizeAspect)
        layer.setFrame_(root.bounds())
        layer.setAutoresizingMask_(graphics.kCALayerWidthSizable | graphics.kCALayerHeightSizable)
        root.addSublayer_(layer)

    def _usb_snapshot(self) -> frozenset[str] | None:
        from services.devices.ios_discovery import list_usb_udids

        if self.usb_probe is None:
            self.usb_probe = self.usb_runner.submit(list_usb_udids, self.stop_requested.is_set)
            return None
        if not self.usb_probe.done():
            return None
        result = self.usb_probe.result()
        self.usb_probe = None
        if result is None or normalize_udid(self.udid) not in result:
            raise CaptureError('device_unavailable')
        return result

    def poll(self) -> bool:
        av = self.av
        if self.session is None:
            now = time.monotonic()
            if now < self.next_scan:
                return False
            self.next_scan = now + 0.4
            status = av.AVCaptureDevice.authorizationStatusForMediaType_(av.AVMediaTypeVideo)
            if status == av.AVAuthorizationStatusNotDetermined:
                return False
            if status != av.AVAuthorizationStatusAuthorized:
                raise CaptureError('permission_denied')
            if not self.deadline:
                self.deadline = now + 22
            # Muxed 仅枚举复合采集源，排除被连续互通相机暴露的 iPhone 摄像头。
            self.source_monitor.refresh()
            devices = self.discovery.devices()
            device = select_muxed_device(self.udid, devices)
            if device is None and devices:
                wired = self._usb_snapshot()
                if wired is None:
                    return False
                device, alias = match_screen_source(self.udid, devices, self.binding, wired)
                if device is None and len(wired) > 1:
                    raise CaptureError('binding_required')
                if alias and alias != self.binding:
                    self.pending_binding = alias
            if device is None:
                if now >= self.deadline:
                    raise CaptureError('device_unavailable')
                return False
            self._connect(device)
        if self.device is not None and not self.device.isConnected():
            raise CaptureError('device_unavailable')
        if self.session is None or self.start_failed.is_set() or (
            self.start_done.is_set() and not self.session.isRunning()
        ):
            raise CaptureError('capture_failed')
        renderer = self.delegate.sample_renderer
        if renderer is not None:
            if renderer.status() == av.AVQueuedSampleBufferRenderingStatusFailed:
                if not renderer.requiresFlushToResumeDecoding():
                    raise CaptureError('capture_failed')
                return False
            ready_for_display = getattr(self.layer, 'isReadyForDisplay', None)
            if ready_for_display is not None and not ready_for_display():
                return False
        if self.frame_size != (0, 0):
            if self.pending_binding:
                wired = self._usb_snapshot()
                if wired is None:
                    return False
                if wired != {normalize_udid(self.udid)}:
                    raise CaptureError('binding_required')
                self.confirmed_binding = self.pending_binding
                self.pending_binding = ''
            return True
        return False

    def close(self) -> None:
        self.stop_requested.set()
        self.usb_runner.shutdown(wait=True, cancel_futures=True)
        if self.start_thread is not None:
            self.start_thread.join()
            self.start_thread = None
        if self.output is not None:
            self.output.setSampleBufferDelegate_queue_(None, None)
        if self.session is not None:
            self.session.stopRunning()
        if self.queue is not None:
            # 解绑后仍可能有一帧正在入队；先排空原串行队列，再移除图层及释放设备。
            self._dispatch.dispatch_sync(self.queue, lambda: None)
        if self.layer is not None:
            self.layer.removeFromSuperlayer()
        self.layer = self.output = self.session = self.device = self.delegate = self.queue = None
        self._image_context = None
        self.discovery = None
        self.source_monitor.close()
