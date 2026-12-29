---
status: current
last_verified: 2026-12-29
related: [PROJECT_OVERVIEW.md, ARCHITECTURE.md, BUSINESS_FLOW.md]
---

# 术语表

本页只解释容易混淆的项目概念；按用户说法找入口和测试见[问题关键词](MODULE_MAP.md#按问题定位)，
外部工具用途见 [DEPENDENCY_MAP](DEPENDENCY_MAP.md)。

## 项目专有概念

| 术语 | 含义 | 对应代码 |
| --- | --- | --- |
| device id / serial | ADB 设备选择标识，可能是 USB serial 或网络地址 | model/controller 的 `device_ip`/`device_id` 参数 |
| MainFrame | 主窗口和 GUI 组合根 | `gui/main_frame.py::MainFrame` |
| NavigationWidth | 主窗口左栏手动切换时协调外扩和贴边过渡，保持左右并排。与设备选择面板 SidePanel 分工不同 | [窗口宽度协调](../../gui/widgets/navigation_width.py) |
| 应用翻译资源 | 以 Qt `.qm` 词库保存并内嵌在 Python 资源模块中的界面译文 | `gui/i18n.py`；生成与验证见 [构建指南](../guides/BUILD_AND_RUN.md) |
| SidePanel | 持有业务概览面板和共享设备状态的兼容门面 | `gui/panels/side_panel.py::SidePanel` |
| DeviceContext | SidePanel 拥有的纯 Python Android 设备状态；保存发现列表、稳定展示顺序、勾选及发现状态，输出不可变快照 | `services/devices/device_context.py::DeviceContext` |
| DeviceContextSnapshot | 当前功能的不可变快照。日志可合并两个平台的目标，`unconfirmed_devices` 保留暂不可选的设备行 | `services/devices/device_context.py`、`services/devices/device_catalog.py` |
| DeviceManager | 隐藏的原设备面板控制器；向共享 DeviceContext 提交选择并投影列表，不拥有单设备会话 registry | `gui/panels/device_manager.py::DeviceManager` |
| DeviceContextBar | 页面堆叠外的设备选择及会话控件；内部管理连接弹层，连接入口锚定设备概览 | `gui/widgets/device_context_bar.py::DeviceContextBar` |
| DeviceHubPage | 设备概览与工作流入口，只显示发现快照，不持有独立选择或设备命令 | `gui/pages/device_hub.py::DeviceHubPage` |
| WorkspaceRoute | 定位业务宿主、功能、可选设备和载荷的路由值对象 | `gui/pages/workspace_features.py::WorkspaceRoute` |
| WorkspaceFeatureHost | 承载 Workspace 路由、设备上下文、内容栈和关闭屏障的宿主 | `gui/pages/workspace_features.py::WorkspaceFeatureHost` |
| CollapsibleTools | 展开/收起容器；当前用于测试参数和性能会话，只管显隐，不拥有业务会话 | `gui/widgets/collapsible_tools.py::CollapsibleTools` |
| AdaptiveNavigation | 在页签与下拉框之间自适应切换的功能选择控件，不拥有业务页面与历史 | `gui/widgets/adaptive_navigation.py::AdaptiveNavigation` |
| AdaptiveCategoryStack | 业务面板内部一次显示一个分类的内容栈 | `gui/widgets/category_stack.py::AdaptiveCategoryStack` |
| 批量操作目标 | 从设备概览或功能页设备栏提交的零台或多台共享目标集合，取自 DeviceContext 的有效选择快照 | `services/devices/device_context.py`、`gui/panels/side_panel.py::SidePanel.selected_devices` |
| 会话设备 | 应用管理、文件、Logcat、性能等功能页绑定的设备；查看会话和批量勾选不是同一概念，已运行任务保持原目标 | `gui/pages/workspace_features.py::WorkspaceFeatureHost` |
| FeatureSessionKey | 由 feature、device_id、generation 组成的不可变页面会话标识 | `gui/features/base.py::FeatureSessionKey` |
| FeatureSessionRegistry | 懒创建并复用内嵌功能页，转发 activate/deactivate/request_dispose 和关闭任务登记 | `gui/features/base.py::FeatureSessionRegistry` |
| ADBController | 把 Qt signals 协调到 ADB models 的多 mixin Controller | `controllers/__init__.py::ADBController` |
| handler map | 合并各 Controller mixin 的 `_handlers` 注册表，按异步 model method 名称选择 `_process_*_result` 处理器 | `controllers/_base.py` |
| `async_command` | 把 model 方法包装成 QRunnable 并发出 `command_finished` | `models/adb_model.py` |
| CommandRunner | 短命令统一执行边界；根据当前 ADB 运行策略选择原生进程或已验证的直连后端，返回 CommandResult | `core/exec.py` |
| CommandResult / CommandOutcome | 命令输出、退出码及结构化终态；outcome 区分成功、失败、取消、超时和过期，stale 设备快照不覆盖当前状态 | `core/exec.py` |
| ProcessRunner | 长生命周期进程注册、停止和全局清理器 | `core/exec.py` |
| NativeCommandScope | 串行原生命令的停止与资源归属；启动中和未确认退出的客户端阻止下一次准入 | `core/native_process.py` |
| NativeBackend | 当前 Python 进程使用的可选计算接口。`ADBLAB_NATIVE_BACKEND` 控制模块加载，设置页的 ADB 执行模式只控制设备命令 | [加载与回退](../../core/native_backend.py)、[计算边界](ARCHITECTURE.md#可选原生计算边界) |
| `API_VERSION` | Python 适配器和 `_adblab_native` 扩展约定的接口版本。它独立于应用版本、扩展包版本和 Python 的稳定 ABI | [PyO3 导出](../../native/crates/adblab-python/src/lib.rs)、[类型声明](../../typings/_adblab_native.pyi) |
| OwnedClientProcess / OwnedWorkerProcess | MobilePerf 异步客户端及 worker 的显式进程归属；本机进程退出与远端清理义务解除分别确认，不拥有独立 ADB Server | `core/owned_process.py` |
| AdbRuntime / QtAdbRuntime | 当前进程的 ADB 能力探测、后端选择和在途请求生命周期；Qt 适配器提供延迟启动及信号投递 | `core/adb_runtime.py`、`gui/adapters/adb_runtime.py` |
| ADBBridge | ADB shell 适配，支持持久输入 session | `core/adb_bridge.py` |
| ADBInputSession | 每设备持久 `adb shell`，用于低延迟 input 命令 | `core/adb_bridge.py` |
| ADB 客户端选择 | 设置页固定的本地 ADB 客户端（`auto` 或命名来源/绝对路径）；未配置的来源不显示，切换后清两层路径缓存并重新检测 | `utils/adb_resolver.py::set_client_preference`、`gui/widgets/adb_client_card.py::AdbClientSettingCard` |
| 客户端探测 | 通过 `adb version` 识别候选，不连接 5037 服务；成功结果可按文件元数据缓存，失败或取消不入缓存 | `services/adb_clients.py::detect_clients` |
| 执行模式 | 本次运行的执行方式三选一（自动选择/手动快速/手动原生），只影响后续命令 | `gui/widgets/adb_client_card.py::AdbEnvironmentSettingCard` |
| DeviceStore | 按 alias 保存含 `ip` 标识和属性的 YAML 元数据存储；历史记录不代表当前在线设备或复选目标 | `models/device_store.py` |
| RunLibrary / RunLibraryController | 跨重启测试结果与参数方案；Qt 控制器串行执行存储操作 | `services/run_library.py`、`gui/run_library.py` |
| TaskCenterPage / TaskTable | 任务中心与卡片时间线。TaskTable 保留旧名称，主窗直接在卡片内阅读结果 | [任务页](../../gui/pages/tasks_page.py)、[时间线](../../gui/widgets/task_table.py) |
| TaskNavigationSnapshot | 任务图标使用的状态快照，区分活动任务、忙碌状态和未读异常。持续镜像可以处于活动状态而无需一直转圈 | [导航按钮](../../gui/widgets/task_navigation.py) |
| TaskHistoryStore | 供未接入测试库的独立任务页使用的进程内终态记录。主窗口时间线的[记录来源与存储期限](DATA_FLOW.md#测试结果与方案)按任务类型区分 | `services/task_history.py`、`gui/pages/tasks_page.py` |
| ActionResults / ActionResult | 通用用户操作的请求登记与不可变结果快照；提交时冻结目标和显示名称，不拥有执行资源、不跨重启保存 | `services/tasks/action_results.py` |
| ActionJob / ActionEnvelope | 异步命令携带的 request/job/target 身份及载荷包装，可与原 OperationMetadata 同时存在 | `services/tasks/action_results.py`、`models/adb_model.py` |
| ActionFeedbackPresenter | 将明确的操作结果交给任务中心和对应提示，不能从日志推断成功 | `gui/action_feedback.py` |
| TaskSupervisor / QtTaskSupervisor | 资源登记、停止、等待与残留快照；不判断业务成功 | `core/tasks/supervision.py`、`core/tasks/qt_supervisor.py` |
| AppSettings | 应用设置单例和 JSON 存储 | `core/settings_manager.py` |
| LogService | 线程安全缓冲、批量向 Qt 发日志信号的服务 | `core/log_service.py` |
| DiagnosticJournal | 当前会话的有界异常摘要，可显式纳入运行时 INFO；负责显示前遮蔽，不持有线程或文件 I/O，落盘交给结果库队列 | `core/diagnostics.py`、`gui/run_library.py` |
| DeviceBatchUseCase | 卸载、清数据、重启、当前 Activity 等多设备批次的状态与汇总用例 | `services/devices/device_batch.py` |
| OperationManager | 管理业务操作身份、状态机、进度、取消意图和结果汇总的纯 Python registry，不拥有线程/进程 | `services/tasks/operations.py` |
| OperationMetadata | `async_command` 为 operation 调用组装的信封：operation/unit/task/target 身份、预期 artifact、owner/generation token | `services/tasks/envelope.py` |
| InstallBatchUseCase | 安装批次 start/complete/fail/cancel/retry、部分失败与失败项重试状态机 | `services/apps/install_batch.py` |
| ResponsiveCoordinator | 响应式布局的度量、重排和溢出收敛入口 | `gui/widgets/responsive_coordinator.py` |
| HID / WDA | iOS 输入的两条路径。HID 模拟输入设备，WDA 通过 WebDriverAgent 执行操作。能看到画面不保证能控制 | [HID](../../services/remote/ios_native/hid.py)、[触控会话](../../services/remote/ios_native/touch.py) |
| Remote | 屏幕镜像功能，含 Android scrcpy 和 iOS USB 镜像；镜像进程保留启动目标，停止不改向当前勾选 | `gui/panels/remote_panel.py`、`services/remote/` |
| MobilePerf | 随项目移植的 Android 性能采集内核 | `mobileperf/` |
| MobilePerfRunner | GUI 到 MobilePerf 子进程的适配器 | `services/mobileperf_runner.py` |
| MobilePerfRunConfig | 运行参数数据类，可写临时 config | `services/mobileperf_runner.py` |
| RuntimeData | MobilePerf 每运行一份的运行时状态；类属性读写经元类代理转发到当前运行实例，调用点保持兼容 | `mobileperf/android/globaldata.py` |
| Monkey | Android 随机事件压力工具；项目有普通测试模式和 MobilePerf 可选 monitor | `models/adb_testing.py`、`mobileperf/android/monkey.py` |
| MonkeyProcessLease | Monkey 单次启动的远端身份与停止契约；按独占目录中的 PID/starttime 核验，确认退出后才释放本次清理义务 | `core/monkey_process.py` |
