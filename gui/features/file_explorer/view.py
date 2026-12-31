"""提供文件浏览器页内预览与查看控制器。"""

import os
import tempfile
import uuid
from dataclasses import dataclass

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QImageReader, QPixmap, QPixmapCache

from core.log_service import LogService
from gui.i18n import tr
from gui.styles.fluent import add_menu_action as add_menu_action
from gui.workers.file_explorer import TextReadWorker
from services import file_explorer as explorer_service
from utils.raster_image import raster_image_reader

from .preview_tasks import (
    DocumentReadWorker,
    PreviewIdentity,
    PreviewImageCache,
    PreviewReadWorker,
)
from .transfers import start_owned_cleanup

MAX_TEXT_VIEW_BYTES = 2 * 1024 * 1024
MAX_IMAGE_PREVIEW_DIMENSION = 2048


@dataclass
class _ImageRequest:
    """一次预览固定设备、权限和临时路径，终态清理不依赖界面结果回调。"""

    request_id: int
    name: str
    identity: PreviewIdentity
    cleanup_token: object
    version: explorer_service.PreviewVersion | None = None
    temporary_path: str = ""
    remote_path: str = ""
    cancelled: bool = False
    finished: bool = False


def _load_image_preview(path: str) -> QPixmap:
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0
    key = f"adblab:explorer:image:{path}:{mtime}"
    cached = QPixmap()
    if QPixmapCache.find(key, cached) and not cached.isNull():
        return cached
    try:
        reader = raster_image_reader(path, QImageReader)
    except OSError:
        return QPixmap()
    native = reader.size()
    if native.isValid() and not native.isEmpty():
        scale = min(1.0, MAX_IMAGE_PREVIEW_DIMENSION / max(native.width(), native.height()))
        if scale < 1.0:
            reader.setScaledSize(
                QSize(max(1, int(native.width() * scale)), max(1, int(native.height() * scale)))
            )
    pixmap = QPixmap.fromImage(reader.read())
    if not pixmap.isNull():
        QPixmapCache.insert(key, pixmap)
    return pixmap


class FileExplorerView:
    """组合进 FileExplorerPage 的预览控制器，通过 ``self._frame`` 访问页面。"""

    def __init__(self, frame):
        self._frame = frame
        self._temporary_files: set[str] = set()
        self._cache = PreviewImageCache()
        self._cache_generation = 0
        self._session_id = uuid.uuid4().hex
        self._request: _ImageRequest | None = None
        self._read_request_id: int | None = None
        self._read_target: PreviewIdentity | None = None
        self.pdf_source: bytes | None = None
        self._pdf_page = 0
        self._pdf_pages = 0

    # ── 双击操作 ────────────────────────────────────────────────────────

    def _view_or_pull(self, name: str):
        row = self._frame.table.currentRow()
        if (self._frame._directory_context() is None or row < 0
                or self._frame._file_name_at(row) != name or self._frame.table.isRowHidden(row)):
            return
        ext = self._frame._ext(name).lower()
        if (ext in self._frame.IMAGE_EXTS or ext in self._frame.TEXT_EXTS
                or ext in self._frame.DOCUMENT_EXTS
                or name.lower() in {"readme", "license", "hosts", "build", "makefile"}):
            self._frame._view_file(name, ext in self._frame.IMAGE_EXTS)
        else:
            self._frame.status_bar.setText(tr("该类型不支持预览，请右键选择操作。"))

    # ── 查看与编辑文件 ──────────────────────────────────────────────────

    def _view_file(self, name: str, is_image: bool = False):
        if not self._frame._can_operate():
            return
        kind = self._frame._ext(name).lower()
        if kind in {"doc", "xls", "ppt", "docm", "xlsm", "pptm"}:
            self._frame.status_bar.setText(tr("该类型不支持预览，请右键选择操作。"))
            return
        full = self._frame._dpath(self._frame.current_path, name)
        if is_image:
            self._view_image(name, full)
        elif kind in self._frame.DOCUMENT_EXTS:
            self._view_document(name, full, kind)
        else:
            generation = self._cache_generation
            target = self._frame.device_ip, full, self._frame.root_cb.isChecked(), generation
            if (self._read_target == target or (
                self._frame._pending_text is not None and self._frame._preview_full_path == full
            ) or self._frame._protect_text_preview()):
                return
            request_id = self._frame._begin_preview_request(name)
            self._read_request_id = request_id
            self._read_target = target
            w = self._frame._track_worker(TextReadWorker(
                self._frame.device_ip, full, self._frame.root_cb.isChecked(), MAX_TEXT_VIEW_BYTES,
            ))
            self._frame._connect_worker_ui(
                w,
                w.decoded_ready,
                lambda decoded: self._show_text_viewer(
                    name,
                    decoded,
                    False,
                    full,
                    request_id=request_id,
                ) if generation == self._cache_generation else None,
            )
            def show_legacy_result(output, error):
                if generation != self._cache_generation:
                    return
                if error:
                    self._show_text_viewer(
                        name, output, True, full, request_id=request_id,
                    )
                elif not getattr(w, "decoded_available", False):
                    # 手动构造/旧 worker 未提供 decoded_ready 时保留字节解码兜底；
                    # 真实 worker 已解码时避免重复处理同一份正文。
                    self._show_text_viewer(
                        name, output, False, full, request_id=request_id,
                    )

            self._frame._connect_worker_ui(w, w.result_ready, show_legacy_result)
            def finished():
                if self._read_request_id == request_id:
                    self._read_request_id = None
                    self._read_target = None
                    if self._frame._preview_request_is_current(request_id):
                        self._frame._show_preview_error(name, tr("Unable to open {value0}").format(
                            value0=name,
                        ))

            self._frame._transfers.enqueue(w, preview=True, on_terminal=finished)

    def turn_page(self, step: int) -> None:
        """下一页始终来自同一快照，页面关闭或换机后不再接受翻页。"""
        page = self._pdf_page + step
        frame = self._frame
        if (self.pdf_source is None or not 0 <= page < self._pdf_pages
                or not frame._can_operate() or frame._preview_suspended):
            return
        name = frame._preview_name
        self._view_document(name, frame._dpath(frame.current_path, name), "pdf",
                            source=self.pdf_source, page=page)

    def _view_document(
        self, name: str, path: str, kind: str, *, source: bytes | None = None, page: int = 0,
    ) -> None:
        frame = self._frame
        target = frame.device_ip, path, frame.root_cb.isChecked(), self._cache_generation
        if self._read_target == target or frame._protect_text_preview():
            return
        request_id = frame._begin_preview_request(name)
        self._read_request_id = request_id
        self._read_target = target
        worker = DocumentReadWorker(*target[:3], kind, source=source, page=page)

        def finished():
            if request_id != self._read_request_id:
                return
            self._read_request_id = self._read_target = None
            if not frame._preview_request_is_current(request_id) or not frame._can_operate():
                return
            if worker.text:
                frame._show_document_text(name, worker.text)
            elif not worker.image.isNull():
                self.pdf_source = worker.source
                self._pdf_page = page
                self._pdf_pages = worker.pages
                frame._show_image_preview(
                    name, QPixmap.fromImage(worker.image), pdf_page=(page + 1, worker.pages),
                )
                frame.preview_previous_btn.setEnabled(page > 0)
                frame.preview_next_btn.setEnabled(page + 1 < worker.pages)
                for button in (frame.preview_previous_btn, frame.preview_next_btn):
                    button.setVisible(worker.pages > 1)
            else:
                message = {
                    "read": tr("文档读取失败，请检查设备连接和访问权限。"),
                    "size": tr("文档超过 16 MiB，请右键下载后查看。"),
                    "password": tr("不支持加密文档预览，请右键下载后查看。"),
                    "module": tr("缺少 Qt PDF 组件，请检查安装或右键下载。"),
                }.get(worker.error, tr("无法预览此文档，请右键下载后查看。"))
                frame._show_preview_error(name, message)

        frame._transfers.enqueue(
            frame._track_worker(worker), preview=True, on_terminal=finished,
        )

    def _view_image(self, name: str, full_path: str):
        if not self._frame._can_operate() or self._frame._protect_text_preview():
            return
        if not explorer_service.safe_name(name):
            self._frame._show_preview_error(
                tr("Invalid file name"),
                tr('Refusing to open image with unsafe name: {value0}').format(value0=name),
            )
            return
        identity = (
            self._frame.device_ip, full_path, self._frame.root_cb.isChecked(),
            self._cache_generation,
        )
        if self._request is not None and self._request.identity == identity:
            return
        request_id = self._frame._begin_preview_request(name)
        request = _ImageRequest(
            request_id, name, identity, self._frame._transfers.hold_cleanup(),
        )
        self._request = request
        if identity[2] or identity in self._cache:
            self._enqueue_stage(request, lambda: self._version_worker(request), self._version_ready)
        else:
            self._prepare_pull(request)

    def _version_worker(self, request: _ImageRequest):
        return self._frame._run_adb(
            "shell", explorer_service.root_command(
                explorer_service.preview_version_command(request.identity[1]), request.identity[2],
            ), timeout=5, _device_ip=request.identity[0],
        )

    def _enqueue_stage(self, request: _ImageRequest, create, continuation, *, copy_path="") -> None:
        """业务结果先存快照；线程和进程终态后才推进，取消无结果也会清理。"""
        try:
            worker = create()
        except (OSError, RuntimeError, TypeError, ValueError, MemoryError) as exc:
            LogService().log("ERROR", f"图片预览任务准备失败：{type(exc).__name__}")
            self._finish_request(request)
            if self._frame._preview_request_is_current(request.request_id):
                self._frame._show_preview_error(request.name, tr("Unable to prepare image preview"))
            return
        if worker is None:
            self._finish_request(request)
            return
        result: list = []
        signal = getattr(worker, "result_ready", None)
        if signal is not None:
            signal.connect(
                lambda *values: result.extend(values), Qt.ConnectionType.QueuedConnection,
            )

        def finished():
            if copy_path and getattr(worker, "_transfer_dispatched", False):
                # 已派发的复制即使没有业务结果，也可能留下文件。排队取消则无需设备清理。
                request.remote_path = copy_path
            if (request.cancelled or not self._frame._can_operate()
                    or not self._frame._preview_request_is_current(request.request_id)):
                self._finish_request(request)
                return
            try:
                continuation(request, worker, result)
            except Exception:
                # 终态之后没有线程再替本步骤收尾，归还原请求并由传输协调器记录异常。
                self._finish_request(request)
                if self._frame._preview_request_is_current(request.request_id):
                    self._frame._show_preview_error(
                        request.name, tr("Unable to prepare image preview"),
                    )
                raise

        self._frame._transfers.enqueue(worker, preview=True, on_terminal=finished)

    def _version_ready(self, request: _ImageRequest, _worker, result: list) -> None:
        request.version = (
            explorer_service.parse_preview_version(result[0])
            if len(result) >= 2 and not result[1] else None
        )
        cached = self._cache.get(request.identity, request.version)
        if not cached.isNull():
            self._frame._show_image_preview(
                request.name, QPixmap.fromImage(cached),
                self._cache.native_size(request.identity, request.version),
            )
            self._finish_request(request)
            return
        self._prepare_pull(request)

    def _prepare_pull(self, request: _ImageRequest) -> None:
        try:
            descriptor, path = tempfile.mkstemp(
                prefix="adblab-preview-", suffix=os.path.splitext(request.name)[1],
            )
            os.close(descriptor)
        except OSError:
            self._frame._show_preview_error(request.name, tr("Unable to prepare image preview"))
            self._finish_request(request)
            return
        request.temporary_path = path
        self._temporary_files.add(path)
        if request.identity[2]:
            copy_path = (
                f"/data/local/tmp/adblab-preview-{self._session_id}-{request.request_id}"
            )
            command = explorer_service.root_command(
                explorer_service.copy_for_root_pull_command(request.identity[1], copy_path), True,
            )
            self._enqueue_stage(
                request, lambda: self._frame._run_adb(
                    "shell", command, timeout=120, _device_ip=request.identity[0],
                ), self._copy_ready, copy_path=copy_path,
            )
        else:
            self._start_pull(request)

    def _copy_ready(self, request: _ImageRequest, _worker, result: list) -> None:
        if len(result) < 2 or result[1]:
            self._frame._show_preview_error(
                request.name, result[0] if result else tr("Unable to prepare image preview"),
            )
            self._finish_request(request)
            return
        self._start_pull(request)

    def _start_pull(self, request: _ImageRequest) -> None:
        def create():
            worker = self._frame._run_transfer(
                "pull", request.remote_path or request.identity[1], request.temporary_path,
                _device_ip=request.identity[0],
            )
            if worker is not None:
                worker.download_file_only = True
                worker.verify_preview = not request.identity[2]
            return worker

        self._enqueue_stage(request, create, self._pull_ready)

    def _pull_ready(self, request: _ImageRequest, worker, result: list) -> None:
        if len(result) < 2 or result[1]:
            self._frame._show_preview_error(
                request.name, result[0] if result else tr("Unable to pull image"),
            )
            self._finish_request(request)
            return
        if not request.identity[2]:
            request.version = worker.preview_version
            self._start_decode(request)
        elif request.version is None:
            self._start_decode(request)
        else:
            self._enqueue_stage(
                request, lambda: self._version_worker(request), self._version_rechecked,
            )

    def _version_rechecked(self, request: _ImageRequest, _worker, result: list) -> None:
        after = (
            explorer_service.parse_preview_version(result[0])
            if len(result) >= 2 and not result[1] else None
        )
        if after != request.version:
            # 下载期间变化的快照可供本次查看，但不能成为下一次打开的缓存。
            request.version = None
        self._start_decode(request)

    def _start_decode(self, request: _ImageRequest) -> None:
        self._enqueue_stage(
            request, lambda: self._frame._track_worker(PreviewReadWorker(request.temporary_path)),
            self._decoded,
        )

    def _decoded(self, request: _ImageRequest, worker: PreviewReadWorker, _result: list) -> None:
        if worker.image.isNull():
            self._frame._show_preview_error(
                request.name, tr("The downloaded image could not be decoded"),
            )
        else:
            self._cache.add(request.identity, request.version, worker.image, worker.native_size)
            self._frame._show_image_preview(
                request.name, QPixmap.fromImage(worker.image), worker.native_size,
            )
        self._finish_request(request)

    def _finish_request(self, request: _ImageRequest) -> None:
        """各阶段真实退出后收尾，远端清理沿原设备和 Root 快照执行一次。"""
        if request.finished:
            return
        request.finished = True
        if self._request is request:
            self._request = None
        if request.temporary_path:
            self._remove_temporary_file(request.temporary_path)
        if not request.remote_path:
            self._frame._transfers.release_cleanup(request.cleanup_token)
            return

        def cleaned(failed):
            if failed:
                LogService().log("WARNING", "图片预览的远端临时文件清理失败，设备可能已离线。")
            self._frame._transfers.release_cleanup(request.cleanup_token)

        start_owned_cleanup(
            self._frame, explorer_service.root_command(
                f"rm -f -- {explorer_service.shell_quote(request.remote_path)}", True,
            ), device=request.identity[0], timeout=10, complete=cleaned,
        )

    def cancel_preview(self) -> None:
        """只请求取消当前预览，资源由终态回调收口，不等待或中止普通传输。"""
        self._read_request_id = None
        self._read_target = None
        self.pdf_source = None
        self._frame.preview_previous_btn.hide()
        self._frame.preview_next_btn.hide()
        if self._request is not None:
            self._request.cancelled = True
            self._request = None
        self._frame._transfers.cancel_preview()

    def invalidate_cache(self) -> None:
        """刷新或连接边界失效缓存，阻止旧请求重新写回这一代像素。"""
        self._cache_generation += 1
        self._cache.clear()
        self.cancel_pending_view()

    def cancel_pending_view(self) -> None:
        """选择、目录或权限改变时，只取消未完成的读取，保留已完成的编辑草稿。"""
        if (self._request is not None or self._read_request_id is not None
                or self._frame._pending_text is not None):
            self._frame._close_preview()

    def _show_image(
        self,
        request_id: int,
        name: str,
        tmp_path: str,
        dev_tmp: str,
        *,
        output: str = "",
        error: bool = False,
    ):
        if dev_tmp:
            self._frame._cleanup_remote_file(dev_tmp)
        try:
            if not self._frame._preview_request_is_current(request_id):
                return
            if error:
                self._frame._show_preview_error(name, output or tr("Unable to pull image"))
                return
            pixmap = _load_image_preview(tmp_path)
            if pixmap.isNull():
                self._frame._show_preview_error(
                    name, tr("The downloaded image could not be decoded")
                )
                return
            self._frame._show_image_preview(name, pixmap)
        finally:
            self._remove_temporary_file(tmp_path)

    def _show_text_viewer(
        self,
        name: str,
        content: bytes | str | explorer_service.TextPreview,
        error: bool,
        full_path: str,
        *,
        request_id: int | None = None,
    ):
        if request_id is not None and not self._frame._preview_request_is_current(request_id):
            return
        if request_id == self._read_request_id:
            self._read_request_id = None
            self._read_target = None
        if error:
            self._frame._show_preview_error(name, str(content))
            return
        if isinstance(content, explorer_service.TextPreview):
            source = content
        else:
            raw = content.encode("utf-8") if isinstance(content, str) else content
            source = explorer_service.decode_text_preview(raw, MAX_TEXT_VIEW_BYTES)
        self._frame._show_text_preview(
            name,
            source.text,
            full_path,
            editable=source.editable,
            source=source,
        )

    def _remove_temporary_file(self, path: str) -> None:
        try:
            os.remove(path)
        except FileNotFoundError:
            self._temporary_files.discard(path)
        except OSError:
            LogService().log("WARNING", "图片预览的本地临时文件暂时无法清理，将在页面关闭时重试。")
        else:
            self._temporary_files.discard(path)

    def dispose(self) -> None:
        """在页面 worker 停止后删除尚未进入完成回调的本地预览文件。"""

        for path in tuple(self._temporary_files):
            self._remove_temporary_file(path)
        self._cache.clear()
        self.pdf_source = None
