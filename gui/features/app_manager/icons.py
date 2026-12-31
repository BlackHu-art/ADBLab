"""应用图标的可见区加载与会话缓存；后台仅返回 PNG，Qt 图像归 GUI 线程所有。"""

import re
from collections import OrderedDict
from typing import TYPE_CHECKING

from PySide6.QtCore import QBuffer, QElapsedTimer, QEvent, QIODevice, QObject, Qt, QTimer, Slot
from PySide6.QtGui import QIcon, QImage, QImageReader, QPixmap

from core.startup_diagnostics import record_ui_phase
from gui.dialogs.lifecycle import is_qobject_alive
from gui.i18n import tr
from gui.styles.fluent import _fluent_scroll_delegate
from services.app_icons import MAX_PNG_BYTES

from .rows import refresh_row_description
from .views import _visible_row_indexes

if TYPE_CHECKING:
    from gui.workers.app_manager import AppManagerWorker


def _decode_icon_png(data: bytes) -> QImage:
    """服务已校验 PNG 块和像素流，界面只用 PNG 解码器并在分配前限制画布。"""
    if not data or len(data) > MAX_PNG_BYTES:
        return QImage()
    buffer = QBuffer()
    buffer.setData(data)
    if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
        return QImage()
    reader = QImageReader(buffer, b"png")
    reader.setAutoDetectImageFormat(False)
    size = reader.size()
    if size.isEmpty() or size.width() > 256 or size.height() > 256:
        return QImage()
    return reader.read()


def _safe_failure_reason(error: str) -> str:
    """只翻译服务已定义的固定分类；原始执行错误不能进入页面或会话缓存。"""
    diagnostic = re.fullmatch(
        r"应用图标渲染失败 \[(METADATA|LOAD|DRAW|ENCODE)/"
        r"(SECURITY|ARGUMENT|STATE|RESOURCE|MEMORY|OTHER)\]", error,
    )
    if diagnostic:
        return tr("应用图标渲染失败") + f" [{diagnostic[1]}/{diagnostic[2]}]"
    return {
        "当前用户未安装此应用": tr("当前用户未安装此应用"),
        "设备不支持读取应用图标": tr("设备不支持读取应用图标"),
        "应用图标渲染失败": tr("应用图标渲染失败"),
        "应用图标超过大小限制": tr("应用图标超过大小限制"),
        "设备用户已切换，请刷新应用列表": tr("设备用户已切换，请刷新应用列表"),
        "应用或设备配置已变化，请刷新应用列表": tr("应用或设备配置已变化，请刷新应用列表"),
        "应用图标组件缺失": tr("应用图标组件缺失"),
        "应用图标组件传输失败": tr("应用图标组件传输失败"),
        "应用图标临时文件清理失败": tr("清理失败"),
        "设备图标响应无效": tr("应用图标数据无效"),
        "应用图标数据无效": tr("应用图标数据无效"),
        "应用缓存身份无效，请刷新应用列表": tr("应用图标数据无效"),
        "包名格式无效": tr("包名无效"),
    }.get(error, tr("查询失败"))


class AppManagerIcons(QObject):
    """每个设备页面独立持有缓存与代次，刷新或关闭后拒绝旧 worker 结果。"""

    BATCH_SIZE = 12
    CACHE_LIMIT = 512

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.cache: OrderedDict[str, QIcon] = OrderedDict()
        self._fingerprints: dict[str, str] = {}
        self._verified: set[str] = set()
        self.failures: set[str] = set()
        self._failure_reasons: dict[str, str] = {}
        self._pending: set[str] = set()
        self._worker: AppManagerWorker | None = None
        self._cancelled = False
        self._resume_names = False
        self._epoch = 0
        self._cold_request = 0
        self._awaiting_names: dict[str, tuple[bytes, str, str]] = {}
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._load_visible)
        self._idle = QTimer(self)
        self._idle.setSingleShot(True)
        self._idle.timeout.connect(self._prefetch)
        self._prefetching = False
        self._prefetch_misses: set[str] = set()
        self._jumps = QElapsedTimer()
        self._moved = False
        self._after_paint = False
        self._down = True
        self._hidden = False
        page.icon_list.installEventFilter(self)
        page.icon_list.viewport().installEventFilter(self)
        vertical = page.icon_list.verticalScrollBar()
        self._position = vertical.value()
        vertical.valueChanged.connect(self._scrolled)
        vertical.sliderReleased.connect(self._settled)
        # Fluent 覆盖条只同步位置，松手信号不会转发给底层 QScrollBar。
        delegate = _fluent_scroll_delegate(page.icon_list)
        if delegate is not None and delegate.vScrollBar is not vertical:
            delegate.vScrollBar.sliderReleased.connect(self._settled)
        page.icon_list.horizontalScrollBar().valueChanged.connect(self.schedule)

    def _allowed(self) -> bool:
        return bool(
            self.page._active and self.page._view_mode and not self.page._closing
            and self.page._can_operate() and not self.page._load_in_progress
            and not self.page._views_controller.populating
            and not self._hidden and self.page.icon_list.isVisibleTo(self.page)
            and self.page.load_state != "error"
        )

    def eventFilter(self, watched, event):
        if watched is self.page.icon_list:
            if (event.type() == QEvent.Type.KeyRelease and self._moved
                    and not event.isAutoRepeat() and event.key() in (
                        Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown,
                    )):
                self._settled()
            return False
        if self._after_paint and event.type() == QEvent.Type.Paint:
            self._after_paint = False
            # 绘制未结束就启动设备线程，会再次抢在滑块的首个输入事件前。
            # 已经开始绘制时留半帧给输入，不推迟先前排好的任务。
            timer = self.page._detail_timer
            delay = max(1, timer.interval() // 2)
            if timer.remainingTime() > delay:
                timer.start(delay)
        elif (event.type() == QEvent.Type.Paint and self._moved
              and self._jumps.isValid() and self._timer.remainingTime() > 16):
            # 回到已核验的缓存屏无需等整个跳转窗口。绘制时行映射已稳定，
            # 只检查当前视口，下一次滚动仍可在派发前合并掉这次补全。
            visible = self._viewport_packages()
            if visible and self._verified.issuperset(visible):
                self._timer.start(8)
        elif event.type() == QEvent.Type.Show:
            self._hidden = False
            self.schedule()
        elif event.type() == QEvent.Type.Resize:
            self.schedule()
        elif event.type() == QEvent.Type.Hide:
            self._hidden = True
            self.pause()
        return super().eventFilter(watched, event)

    def schedule(self, *_args, immediate: bool = False) -> None:
        """合并切换、筛选和滚动产生的请求，表格视图与后台页面不发起图标 I/O。"""
        self._idle.stop()
        if self._allowed():
            if (immediate and not self._jumps.isValid()) or not self._timer.isActive():
                self._timer.start(0 if immediate else 24)
        else:
            self._timer.stop()
            self._jumps.invalidate()

    def _scrolled(self, position: int) -> None:
        """整屏跳转等候停稳，连续小幅滚动仍然按时读取当时的可见区。"""
        self._resume_names = False
        distance = position - self._position
        self._position = position
        self._down = distance > 0
        if not self._allowed():
            return
        self._idle.stop()
        # 详情计时器也接收 valueChanged。跳转时撤销尚未发出的屏外补全，
        # 已经发出的批次仍按原有的取消预算结算，不能在松手时多发清理命令。
        self._moved = not self.busy and not self.page._detail_worker_running
        self._after_paint = False
        if self._moved:
            self.page._detail_timer.stop()
        if abs(distance) >= max(1, self.page.icon_list.verticalScrollBar().pageStep()):
            if not self._jumps.isValid():
                self._jumps.start()
            self._timer.start(max(0, min(64, 320 - self._jumps.elapsed())))
        else:
            self.schedule()

    def _settled(self) -> None:
        self._jumps.invalidate()
        self.schedule(immediate=True)

    def merge_pending_jump(self) -> bool:
        """若详情交付和筛选发生在两次跳转之间，由已有的滚动定时器接手。"""
        if (not self._jumps.isValid() or not self._timer.isActive()
                or self.busy or self.page._detail_worker_running
                or self._cancelled or not self._allowed()):
            return False
        self.page._detail_timer.stop()
        self._moved = True
        return True

    def prioritize_visible(self, *, missing_names: bool = False) -> bool:
        """仅可见列表可抢占后台读取。缺少文字时先补文字，再读图标。"""
        if not self._allowed():
            return False
        if missing_names:
            return True
        if self._worker is not None or self._visible_packages():
            self.schedule()
            return True
        return False

    @property
    def busy(self) -> bool:
        """取消后仍占用设备查询预算，只有 finished 才能归还。"""
        return self._worker is not None

    def pause(self) -> None:
        """停止继续加载，已接收的图标保留；在途 worker 由页面原有关闭屏障管理。"""
        self._awaiting_names.clear()
        self._resume_names = False
        self._moved = False
        self._after_paint = False
        self._timer.stop()
        self._idle.stop()
        self._jumps.invalidate()
        if self._worker is not None and not self._cancelled:
            self._cancelled = True
            self._worker.abort()

    def reset(self, *, preserve_cache: bool = False) -> None:
        """刷新暂存候选像素，验证指纹前只显示占位图；关闭时释放全部缓存。"""
        self.pause()
        self._epoch += 1
        self._down = True
        self._prefetch_misses.clear()
        for package in self.cache:
            self._restore_placeholder(package)
        if not preserve_cache:
            self.cache.clear()
            self._fingerprints.clear()
        self._verified.clear()
        self._forget_failures(set(self.failures))
        self._pending.clear()

    def retain_packages(self, packages: set[str]) -> None:
        """新快照中已卸载的包不再持有像素及其身份信息。"""
        for package in set(self.cache) - packages:
            self.cache.pop(package)
        self._fingerprints = {
            package: value for package, value in self._fingerprints.items()
            if package in packages
        }
        self._verified.intersection_update(packages)
        self._prefetch_misses.intersection_update(packages)
        self._forget_failures(self.failures - packages)

    def _forget_failures(self, packages: set[str]) -> None:
        """刷新、卸载或关闭撤销旧提示，已显示的占位行也不能残留上轮原因。"""
        for package in packages:
            self.failures.discard(package)
            self._failure_reasons.pop(package, None)
            for item in self.page._views_controller.icon_items(package):
                refresh_row_description(item)

    def _record_failure(self, package: str, error: str = "") -> None:
        self.failures.add(package)
        self._failure_reasons[package] = _safe_failure_reason(error)

    def validate_metadata(self, package: str, fingerprint: str) -> None:
        """只有非空且相同的设备元数据指纹允许跨刷新复用原图标。"""
        if fingerprint and fingerprint == self._fingerprints.get(package):
            if package in self.cache:
                self._verified.add(package)
        else:
            self.cache.pop(package, None)
            self._verified.discard(package)
            self._prefetch_misses.discard(package)
            self._restore_placeholder(package)
        if fingerprint:
            self._fingerprints[package] = fingerprint
        else:
            self._fingerprints.pop(package, None)
        pending = self._awaiting_names.pop(package, None)
        if pending is not None:
            self._publish(package, *pending)

    def decorate(self, package: str) -> None:
        """只更新现有项目的图标与失败提示，保留选择、排序和详情数据。"""
        if package in self.cache and package in self._verified:
            for item in self.page._views_controller.icon_items(package):
                item.setIcon(0, self.cache[package])
            self.cache.move_to_end(package)
        elif package in self.failures:
            # 名称和版本由视图更新。只有追加失败原因前才需恢复基础描述，避免重复提示。
            message = (tr("\n图标未读取，点击刷新重试。") + "\n"
                       + self._failure_reasons.get(package, tr("查询失败")))
            for item in self.page._views_controller.icon_items(package):
                refresh_row_description(item)
                for column in range(4):
                    item.setToolTip(column, item.toolTip(column) + message)
                    description = item.data(column, Qt.ItemDataRole.AccessibleDescriptionRole)
                    item.setData(column, Qt.ItemDataRole.AccessibleDescriptionRole,
                                 description + message)

    def _restore_placeholder(self, package: str) -> None:
        """LRU 淘汰同时归还行项目的真实像素引用，缓存上限覆盖两个持有者。"""
        for item in self.page._views_controller.icon_items(package):
            item.setData(0, Qt.ItemDataRole.DecorationRole, None)

    def _viewport_packages(self) -> list[str]:
        packages = []
        for index in _visible_row_indexes(self.page.icon_list):
            package = index.siblingAtColumn(0).data(Qt.ItemDataRole.UserRole)
            if package and package not in packages:
                packages.append(package)
        return packages

    def _visible_packages(self) -> list[str]:
        packages = []
        for package in self._viewport_packages():
            if (
                package not in self.page._loaded_detail_packages
                and package not in self.page._failed_detail_packages
            ):
                continue
            if package in self.cache and package in self._verified:
                self.cache.move_to_end(package)
            elif package and package not in self.failures and package not in self._pending:
                packages.append(package)
                if len(packages) >= self.BATCH_SIZE:
                    break
        return packages

    def _load_visible(self) -> None:
        self._jumps.invalidate()
        moved, self._moved = self._moved, False
        if not self._allowed():
            return
        if self._worker is not None:
            # 预读本来就在屏外。只在当前屏确有新需求且完全错开时撤销旧批次。
            waiting = not self._pending.isdisjoint(self._viewport_packages())
            if self._pending and not waiting:
                needs_names = bool(self.page._visible_detail_packages())
                if needs_names or self._visible_packages():
                    self.pause()
                    # 此次视口已等过滚动合并。再次滚动、离页或切换设备会撤销这次续读。
                    self._resume_names = needs_names
            self.page._views_controller.update_loaded_summary(loading_icons=waiting)
            return
        if self.page._detail_worker_running:
            self._overlap_first_screen()
            return
        if self.page._visible_detail_packages():
            # 移动已由图标调度合并，最后一屏不再叠加详情的 120 ms 等待。
            self.page._schedule_visible_detail_load(delay_ms=0 if moved else 120)
            return
        packages = self._visible_packages()
        if not packages:
            self.page._views_controller.update_loaded_summary()
            if not self.page._has_unloaded_details():
                self._idle.start(90)
            elif moved:
                self.page._schedule_visible_detail_load(delay_ms=0)
            return
        self._start_batch(packages, prefetch=False)

    def _overlap_first_screen(self) -> None:
        """仅冷首屏复用已排队的视口检查。先启动名称，列表稳定后才读同批图标。"""
        page = self.page
        names = page._detail_worker
        if (
            not page._active_load_request or self._cold_request == page._active_load_request
            or not page._android_user_ready or page._android_user_id is None or page._batch_workers
            or page._load_refresh_pending or page._load_waiting_for_target
            or page.search_input.text()
            or self.cache or self.failures or page._loaded_detail_packages or page._detail_cache
            or names is None or not is_qobject_alive(names)
            or names._app_detail_cancelled or names._app_background_details
            or names._app_load_request_id != page._active_load_request
            or names.user_id != page._android_user_id or not names.isRunning()
        ):
            return
        packages = self._viewport_packages()[:self.BATCH_SIZE]
        if packages and page._pending_detail_packages.issuperset(packages):
            self._cold_request = page._active_load_request
            self._start_batch(packages, prefetch=False, cold=True)

    def adjacent_packages(self) -> list[str]:
        """沿浏览方向取相邻一屏，文字补全和图标预读共用筛选后的可见顺序。"""
        if not self._allowed():
            return []
        view = self.page.icon_list
        visible = list(_visible_row_indexes(view))
        if not visible:
            return []
        index = visible[-1] if self._down else visible[0]
        advance = view.indexBelow if self._down else view.indexAbove
        adjacent = []
        for _ in range(min(len(visible), self.BATCH_SIZE)):
            index = advance(index)
            if not index.isValid():
                break
            adjacent.append(index.siblingAtColumn(0).data(Qt.ItemDataRole.UserRole))
        return list(dict.fromkeys(adjacent))

    def _prefetch(self) -> None:
        """设备空闲后沿浏览方向预读相邻一屏。只读已有身份的行，禁止失败后循环派发。"""
        if (
            not self._allowed() or self.busy or self._timer.isActive()
            or self.page._detail_worker_running or self.page._batch_workers
            or self.page._has_unloaded_details() or self._visible_packages()
        ):
            return
        packages = [
            pkg for pkg in self.adjacent_packages() if pkg in self._fingerprints
            and pkg not in self._verified and pkg not in self.failures
            and pkg not in self._prefetch_misses
        ]
        if packages:
            self._start_batch(packages, prefetch=True)

    def _start_batch(self, packages: list[str], *, prefetch: bool, cold: bool = False) -> None:
        expected = {
            package: self._fingerprints[package]
            for package in packages if package in self._fingerprints
        }
        worker = self.page._create_read_worker(
            "load_icon_batch", packages=packages,
            expected_fingerprints=expected, user_id=self.page._android_user_id,
        )
        self._prefetching = prefetch
        self._cancelled = False
        self._pending = set(packages)
        if worker is None:
            self._settle_batch(replaced=False)
            return
        worker.icon_identities = {} if cold else None
        worker.setProperty("iconEpoch", self._epoch)
        self._worker = worker
        worker.app_icon_loaded.connect(self._receive, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        record_ui_phase("apps.icons", count=len(packages))
        if not prefetch:
            self.page._views_controller.update_loaded_summary(loading_icons=True)
        self.page._start_read_worker(worker, lambda: self._finish(worker))

    @Slot(str, bytes, str)  # type: ignore[reportArgumentType]  # PySide6 多参数 Slot 的桩类型不完整。
    def _receive(self, package: str, data: bytes, error: str) -> None:
        worker = self.sender()
        if (
            self.page._closing or self._worker is None or worker is not self._worker
            or worker.property("iconEpoch") != self._epoch or package not in self._pending
            or self._cancelled
        ):
            return
        self._pending.discard(package)
        observed = self._worker.icon_identities
        identity = observed.get(package, "") if observed is not None else None
        if observed is not None and package in self.page._pending_detail_packages:
            self._awaiting_names[package] = (data, error, identity or "")
            return
        self._publish(package, data, error, identity)
        self.decorate(package)

    def _publish(self, package: str, data: bytes, error: str, identity: str | None) -> None:
        if identity is not None and not error and (
            not identity or identity != self._fingerprints.get(package)
        ):
            error = "应用或设备配置已变化，请刷新应用列表"
        image = QImage() if error else _decode_icon_png(data)
        if image.isNull():
            if self._prefetching:
                self._prefetch_misses.add(package)
                return
            self._record_failure(package, error or "应用图标数据无效")
        else:
            self.cache[package] = QIcon(QPixmap.fromImage(image))
            self._verified.add(package)
            while len(self.cache) > self.CACHE_LIMIT:
                evicted, _icon = self.cache.popitem(last=False)
                self._verified.discard(evicted)
                self._restore_placeholder(evicted)

    @Slot()
    def _finished(self) -> None:
        self._finish(self.sender())

    def _finish(self, worker) -> None:
        if worker is None or worker is not self._worker:
            return
        record_ui_phase("apps.icons.finished", count=len(self._pending))
        self._settle_batch(replaced=worker.property("iconEpoch") != self._epoch)

    def _settle_batch(self, *, replaced: bool) -> None:
        """未创建、未启动和已结束的读取共用收尾，预读失败留到可见时重试。"""
        current = not self._cancelled and not replaced
        if not self.page._closing and current:
            if self._prefetching:
                self._prefetch_misses.update(self._pending)
            else:
                for package in self._pending:
                    self._record_failure(package)
                    self.decorate(package)
        self._pending.clear()
        self._worker = None
        if not self.page._closing and not replaced:
            self.page._views_controller.update_loaded_summary()
        displayed = current and not self._prefetching
        self._prefetching = False
        self.schedule(immediate=current)
        resume_names = (
            self._resume_names and self._allowed() and bool(self.page._visible_detail_packages())
        )
        self._resume_names = False
        if not self.page._closing:
            if (displayed and self._allowed() and not self.page._visible_detail_packages()
                    and self.page._has_unloaded_details()):
                # 先等可见区重绘。若窗口被遮住或图标未变化，至多让出一个刷新周期。
                self._after_paint = True
                screen = self.page.icon_list.screen()
                refresh = screen.refreshRate() if screen is not None else 60
                self.page._detail_timer.stop()
                self.page._schedule_visible_detail_load(
                    delay_ms=max(8, round(1000 / max(30, refresh))),
                )
                return
            immediate = current or replaced or resume_names
            self.page._schedule_visible_detail_load(delay_ms=0 if immediate else 120)
