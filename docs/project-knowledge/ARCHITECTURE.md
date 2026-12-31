---
status: current
last_verified: 2026-12-31
related: [MODULE_MAP.md, BUSINESS_FLOW.md, DATA_FLOW.md, DEPENDENCY_MAP.md, UI_IMPLEMENTATION.md]
---

# 架构说明

本页维护分层、对象归属、线程和资源生命周期。功能入口与代表性测试见
[MODULE_MAP](MODULE_MAP.md)，设备选择和业务行为见 [BUSINESS_FLOW](BUSINESS_FLOW.md)，
持久化见 [DATA_FLOW](DATA_FLOW.md)。界面呈现机制与共享组件接入见
[UI_IMPLEMENTATION](UI_IMPLEMENTATION.md)，具体尺寸、颜色和排版以组件实现及对应 Qt 测试为准。

## 总体架构

ADBLab 通过 Qt Signal/Slot 连接桌面界面与异步设备操作。普通面板走 Controller/model；
应用管理、文件、Logcat、性能和 Remote 等复杂功能也直接使用专用 worker/service，并非严格 MVC。

应用用例按业务归入 `services`：`tasks/` 管理操作身份和结果，`devices/` 管理设备上下文与批次，
`apps/` 承载安装及文件选择接口。`core/tasks/` 管理取消和资源监督，Qt 监督器是显式叶子，纯包根不加载 Qt。
运行时 Qt 适配在 `gui/adapters/`，线程适配在 `gui/workers/`；窗口和页面仍负责实例、接线与关闭。
旧内部 `adblab.*` 导入路径退役，源码按新路径导入；数据与原 models/GUI 兼容入口保持。
目录合并依据见 [ADR-0007](../architecture/adr/0007-responsibility-directory-consolidation.md)。

设置规则位于 `core/settings/schema.py`，历史字典变换位于 `core/settings/migrations.py`，后者显式接收诊断回调。
`core/settings_manager.py` 仍是唯一持久化与线程资源owner；`gui/i18n.py` 直接消费纯语言规则，无需加载该owner。

Remote窗口契约和Win32/X11/macOS/事件订阅实现位于 `services/remote/windowing/`；原 `window_tracking.py` 保留实际
跟踪策略和平台工厂。平台模块只依赖契约，不反向导入策略；旧X11和事件入口保留相同类/资源集合的兼容导出。
macOS 后端只在 cocoa 界面线程创建，使用现有 PyObjC 的辅助功能接口验证会话窗口，AppKit
仅定位本进程的侧栏。辅助功能未授权时，若系统已允许读取窗口标题，则按进程树、精确标题与
CG 窗口编号核验归属，按 60ms 轮询几何和可见性。两种权限均不可用时保留便携工具栏。
辅助功能路径通过主 RunLoop 的 AXObserver 通知几何与状态变化，绑定的 CG 窗口编号和 PID
用于轻量几何刷新。macOS 空闲以 60ms 检查几何，移动期间按屏幕刷新率合并采样，静止后
降频；独立的 250ms 生命周期检查和每次设备输入仍完整核验 AX 身份。状态通知使下一次
几何刷新先核验身份；订阅暂时失败可节流重试。关闭先作废回调、移除 RunLoop source 和
通知，再释放窗口引用；不新增后台线程或系统权限请求。

```mermaid
flowchart LR
    Main["main.py"] --> GUI["MainFrame / 面板 / 内嵌功能页"]
    GUI --> Controller["ADBController / 应用用例"]
    Controller --> Model["ADB models"]
    GUI --> Service["专用 worker / service"]
    Model --> Exec["CommandRunner / ProcessRunner / ADBBridge"]
    Service --> Exec
    Exec --> Device["ADB / Android / scrcpy"]
    Exec --> USB["libimobiledevice / Apple USB"]
    GUI --> Mirror["iOS 镜像子进程"]
    Mirror --> USB
    Service --> MP["MobilePerf 隔离子进程"]
    MP --> Device
    Service -->|曲线解析、目录解析与排序、日志头| Compute["core.native_backend"]
    GUI -->|会话日志缓存、查找与正文定位| Compute
    MP -->|汇总工作簿| Compute
    Compute -->|API 16 校验通过| Binding["PyO3 参数与结果转换"]
    Binding --> Kernel["adblab-core 纯计算"]
    Compute -->|缺失或不兼容| Failure["提示重建或重装，终止当前业务入口"]
    GUI --> Store["设置 / 设备元数据 / 测试结果库 / 日志"]
    Controller --> Store
```

<a id="可选原生计算边界"></a>

## 原生计算边界

[适配器](../../core/native_backend.py)要求 [API 16](../architecture/adr/0017-native-adb-replies.md)，按进程缓存当前解释器或当前应用包里的扩展。`API_VERSION` 由加载器定义，[构建时](../../native/crates/adblab-python/build.rs)读入同一字面量。正常启动只检查来源、API、构建标识和必需方法及包快照字段。`check_backend()` 在完整自检时另外执行设备清单、应用回执、应用清单、前台焦点、APK 摘要、连续采样、流量、应用详情与权限、进程冲突、有效帧、曲线、查找、报告、目录和日志样本。源码同 API 的过期安装由[原生构建脚本](../../scripts/build_native.py)比对源码、目标与构建标识。

[主窗口](../../main.py)与 MobilePerf 采集进程分别校验，不共享解析状态。失败时主入口先保存故障阶段，提供重建或重装提示，命令行子进程通过管道返回错误而不弹窗。帮助、独立启动图和工具启动器不触发业务初始化。安装方法见[构建指南](../guides/BUILD_AND_RUN.md#rust-计算扩展)。

[绑定](../../native/crates/adblab-python/src/lib.rs)在纯计算期间释放 GIL，
[内核](../../native/crates/adblab-core/src/lib.rs)不持有 Python 对象、Qt 控件、路径或进程。
计算使用调用方当前线程，不新增线程池、进程或常驻服务。

| 调用位置 | 传入和返回 | Python 保留的职责 |
| --- | --- | --- |
| [结果线程](../../services/perf_chart_data.py) | `MetricReader.feed` 接受任意字符分块，`summary` 返回有效列与起点，`take` 交付坐标 | 打开文件、取消检查、错误标注、跨文件共同原点与界面交付 |
| [日志页面](../../gui/features/logcat/search.py) | `LogStore` 按记录 ID 管理历史、视图、命中索引和只读 `LogSnapshot` | 会话归属、绘制、选区、导出任务和文件写入 |
| [任务与诊断正文](../../services/tasks/result_search.py) | `ResultQuery.scan` 交付原文半开区间，`result_selection` 换算段落和 UTF-16 | 分片调度、回绕、预览、高亮与取消 |
| [进程表](../../native/crates/adblab-core/src/metrics/process.rs) | `SampleMetrics.process_rows` 校验整表，`process_candidates` 同时返回投影前识别的冲突 PID | 指定设备和用户、判定唯一性、决定能否继续读取进程状态 |
| [帧时间](../../native/crates/adblab-core/src/metrics/gfxinfo.rs) | `frame_batch` 整理本轮新增帧，交付候选水位、FPS 和卡顿数。`gfxinfo_frames` 仍可查询原始有效帧 | 复查焦点与停止，按窗口提交水位及样本 |
| [整份采样](../../native/crates/adblab-core/src/metrics/snapshot.rs) | `top_sample`、`device_meminfo`、`process_meminfo` 分别核对整份输入，交付整机字段、目标读数或对应明细 | 选定采集目标，轮次、时间戳、采样文件、进程控制 |
| [设备协议](../../native/crates/adblab-core/src/adb.rs) | `DeviceListing` 提供在线、原始行、拓扑、端口、连接回显和概览投影 | 解码、会话、操作准入、锁内复核、显示格式及重连后的失效处理 |
| [应用回执](../../native/crates/adblab-core/src/package/reply.rs) | `InstalledApps.receipt` 区分确认、拒绝、清数据权限错误与未知，`names` 和 `paths` 校验整份查询 | 设备与用户复核、取消、下一步准入、宿主文件检查与交付 |
| [流量快照](../../native/crates/adblab-core/src/metrics/traffic.rs) | `uid_step` 和 `device_step` 分别计算 UID 起点与整机连续增量，交付不可变后续状态 | 选择 SDK 路径、复核包归属、随采集会话持有基线及输出 |
| [应用清单](../../native/crates/adblab-core/src/package/installed.rs) | `InstalledApps.scan` 和 `finish` 分步校验并合并包与状态。`PackageSnapshot.focus` 评估前台证据，`badging` 解析独立 APK 字段 | 选择用户、分步发令、取消、决定可信目标和交付结果 |
| [内存采样](../../native/crates/adblab-core/src/metrics/meminfo.rs) | `memory_sample` 按目标给出内存列、下一轮 PID、变更行和变化下标 | 保存本次采集的基线、写文件、合并异常日志拉取 |
| [包查询](../../services/apps/queries.py) | `PackageSnapshot.sections` 拆分闭合片段，`parse` 核对活动包、版本、用户和按需读取的[权限](../../native/crates/adblab-core/src/package/permissions.rs) | 发送命令及标记、管理超时和取消、判定补查资格、复核设备和操作权限 |
| [采样计算](../../native/crates/adblab-core/src/metrics/sample.rs) | `SampleMetrics` 计算 CPU、PSS、FD、线程、帧时和流量差值 | 采集时机、PID 和用户归属、命令、会话状态与输出文件 |
| [采集子进程](../../mobileperf/android/excel_stream.py) | `ReportReader` 输出类型化行 XML、系列、图表缓存和链接关系 | 文件、句柄、工作表登记、样式、封装、校验和发布 |
| [目录服务](../../services/file_explorer.py) | `DirectorySnapshot.parse` 接收完整 V1 数据。`DirectoryRows` 按页取七个显示与身份字段，并可批量提取原名 | 命令、尾标、会话归属、状态提交、列表选区和设备操作 |
| [目录排序线程](../../gui/workers/file_explorer.py) | `ordered` 重排共享快照，`permuted` 校验 Qt 提供的原行号，`filtered_indices` 返回可见位置 | 区域化名称比较、线程取消和交付、操作目标复验 |
| [iOS 日志线程](../../gui/features/logcat/ios_worker.py) | `IOSLogDecoder.feed` 按真实批次解析、关联同代续行并脱敏，`header` 复用同一头规则 | 独占解码器，校验 USB 目标及连接事件，按代次交付和结算回执 |
| [Android 日志协调线程](../../gui/features/logcat/worker.py) | `android_batch` 返回本代次通过 PID 条件的原行、等级、PID 和首条候选位置 | 采集、筛选代次、获取 PID、投递配额、首次确认与停止 |

主程序要求原生扩展。目录、应用转储、日志、任务查找、性能指标解析与报告数据生成各自只有一套生产计算实现。
磁盘故障、取消和已经提交的副作用沿原调用路径处理，不通过重复执行设备命令恢复。

- 曲线和工作簿共用 [CSV 逻辑记录解析器](../../native/crates/adblab-core/src/csv.rs)。
  表头、引号内换行、转义、字段上限和跨块状态均由同一内核处理。Python 打开文件，保留原始换行，
  按 `utf-8-sig` 解码。曲线用替代字符标记无效字节，工作簿遇到非法编码停止生成。
- 结果线程按文件新建[曲线解析器](../../native/crates/adblab-core/src/metrics.rs)，每块最多 256 Ki 字符。
  只保留到所需的最右列，尾列仍检查引号和长度。Rust 处理时间、数值和[峰谷区间](DATA_FLOW.md#性能指标口径)。
  `Event` 在块间检查。逐记录取消回调只在当前调用中生效，原生对象不保留 Python 回调。
  I/O 或 CSV 错误保留已消费的采样并标注原因。主动取消丢弃部分曲线，归档与代次由[结果加载器](../../gui/features/performance/result_tasks.py)确认。
- 每页创建独立的[日志缓存](../../native/crates/adblab-core/src/logcat/store.rs)。原行只保存一次，队首淘汰时移动起点，
  可见行号与单调记录 ID 分开。等级和 iOS 进程决定可见序列，关键词只改变命中前缀和导航。
  同一查询下，已有计数跟随原记录复用。导出按点击时的命中记录冻结只读引用，选文件期间的淘汰或清空不改变内容。
  大日志不换行且没有启用辅助阅读时，[阅读窗口](../../gui/features/logcat/window.py)依照已交付记录维护 Qt 段落。
  `sync_display` 固定这一帧的引用，`display_text` 按区间取得正文。切换筛选、清空和关页释放相应引用。
  [分片预算](UI_IMPLEMENTATION.md)由 Qt 控制，释放 GIL 不会自动让出 GUI 线程。
- [查找内核](../../native/crates/adblab-core/src/search.rs)共享[字符表](../../scripts/generate_directory_unicode.py)及
  [原文坐标](../../native/crates/adblab-core/src/search/body.rs)。日志按 `casefold` 逐原字符查找，部分命中 ß 后也跳过完整原字符。
  任务正文沿用 `re.IGNORECASE` 单字符等价类，ß 不匹配 ss。孤立代理码按原码点传递，内嵌空字符不拆行。
- [结果阅读器](../../gui/widgets/action_result_view.py)按原文交付首块 4,096 字符、后续每块最多 131,072 字符。
  `ResultQuery` 只保留词和跨块前缀，单块未命中返回 `None`，由同一个原生查询继续。
  回绕覆盖跨过起点的候选。`find_result` 的项目内调用保留 `start()`、`end()`、`span()` 和 `group()`。
  视图只加载 64,000 字符预览，命中前保留最多 2,048 字符上下文，避开 CRLF 中间的切点。
  连按 Enter 顺序推进。改词、换正文、撤销交互或隐藏时取消未完成查找。原文复制与导出不依赖预览长度。
- MobilePerf 按表使用独立的[报告内核](../../native/crates/adblab-core/src/report.rs)。每块最多 64 Ki 字符，
  输出批次由完整逻辑记录组成。公式、链接、内联字符串和超宽表沿用同一入口，所有目标架构使用同一规则。
  首列采集时间和最近的普通字符串可快速复用，数字按相同精度编码。低波动小数的结果缓存每批最多 128 项。
  句柄上限、临时文件和原子发布见[数据流](DATA_FLOW.md#excel-汇总报告)。
- [目录解析器](../../native/crates/adblab-core/src/directory.rs)接收已经核对本次随机尾标的完整 V1 字节，最多 8 MiB。小目录和大目录执行相同校验，拒绝非法 UTF-8、重名、危险路径、元数据残缺、溢出及链接字段不一致。交付后保留不可变字节和字段区间，每个排列持有独立的行号索引。父项为合成记录，不计入统计。目录失败既不重读设备也不改用 `ls`。
  默认按原名小写值稳定排序，目录和链接在前。大小、日期将父项和真实目录排在前面，链接按文件处理。完整日期、缺年、未知组序不随方向反转。类型按未翻译的字符串排序。显式名称交给 [Qt 区域比较](../../gui/features/file_explorer/name_order.py)。[固定字符表](../../scripts/generate_directory_unicode.py)由项目 Python 3.11 生成，避免系统 Unicode 版本差异。大小按 1,024 进位，先选单位再保留一位小数，最高到 TB。计算和排序都无设备控制权。

- [日志头解析器](../../native/crates/adblab-core/src/logcat.rs)按实际批次识别 Android 的 `threadtime`、`brief` 和行内等级。
  未知 PID 不能进入指定应用。行内等级只影响颜色，首条确认还要求有效行头和投递配额。
  iOS 的控制行、续行与进程识别仍在
  [USB 日志线程](../../gui/features/logcat/ios_worker.py)按已到达的小批顺序处理，
  在控制行和筛选代次处分段。交接、终态及回执见[实时日志](BUSINESS_FLOW.md#5-实时日志)。

现行决策见 [ADR-0013](../architecture/adr/0013-native-process-table.md)、[ADR-0012](../architecture/adr/0012-native-metrics-and-report.md)、[ADR-0010](../architecture/adr/0010-required-native-compute.md) 和 [ADR-0011](../architecture/adr/0011-native-log-and-result-search.md)。历史取舍见 [ADR-0008](../architecture/adr/0008-native-compute-boundary.md) 和
[ADR-0009](../architecture/adr/0009-report-xml-streaming.md)。

## 启动与组合根

- `main.py::_dispatch_cli()` 分派打包自检、MobilePerf worker、
  iOS 镜像预览 `--ios-mirror-worker` 和内部原生工具启动器
  `--adblab-native-launch`，以及启动图标显示入口 `--startup-splash`；普通启动进入 `_run_gui()`。
  GUI 在创建 QApplication 前加载设置、应用缩放并缓冲诊断；先显示纯 Qt 的透明启动图标，
  首次绘制后才加载 Fluent、安装翻译器、初始化 LogService、转交诊断并加载主题。翻译器保持到
  事件循环结束，页面始终在翻译、字体和主题就绪后创建。
  自检模式与翻译资源构建见 [构建与运行](../guides/BUILD_AND_RUN.md)。
- `gui/startup.py::StartupController` 在 GUI 线程逐阶段推进隐藏的 MainFrame，各阶段完成后
  返回事件循环。启动窗只绘制选中配色的静态 A，阶段通知保留单调进度，不驱动重绘。
  主窗完成首次绘制后在下一轮事件循环交接，不设最短展示时间，
  ADB 检测和客户端预热不计入启动完成条件。
  `MainFrame(deferred_startup=True)` 使用同一构建序列分步初始化，默认构造仍同步完成。
  `gui/startup_stages.py` 统一主窗阶段位置及诊断名称，任务内容、任务页面外壳、设置和首页
  分别让出事件循环；进度表示已完成的逻辑阶段，不估算剩余时间。
  分步模式在首显时才调度设备检测；部分构建期间拒绝导航，所有已建控件都有 Qt 父对象。
  ADB 客户端卡片构造只建立静态选项，候选枚举及版本探测由同一后台任务完成，避免工具缓存
  复制、SDK/PATH 扫描阻塞页面构建；已选来源在候选返回前保留占位，关闭后拒收晚到结果。
  失败或提前退出停止后续阶段，并沿用应用关闭屏障等待已建资源收尾，再释放窗口和退出。
- GUI 在主题和 LogService 就绪后，通过 `gui/startup_task.py::StartupTask` 后台完成设置迁移
  回写，再加载连接历史；设置读取及缩放应用仍先于 QApplication，数据语义见
  [设置生命周期](DATA_FLOW.md#设置与设备存储生命周期)。连接历史加载
  完成信号到达后才创建 MainFrame、设备下拉框和 ADBController，避免 GUI 等待 DeviceStore
  的读写锁。组合根显式跳过 Controller 的重复加载；直接构造的默认同步契约保持不变。
  设置回写或历史加载发生普通异常时，记录警告并继续使用内存快照；阶段构建异常则进入启动
  中止。后台准备任务的完成只表示线程已退出，是否降级由入口阶段生成器决定。
  取消会中断历史锁等待、唤醒读取重试、阻止后续快照发布，并等待任务实际退出；已进入的
  系统 I/O 需自然返回。
  GUI 会话收到默认的 `SIGINT` 时，由主线程在当前 Qt 回调返回后处理。启动中取消启动，
  窗口交接后请求关闭主窗，让设备扫描和其他后台任务走同一套关闭流程。宿主自行注册的信号处理器保持有效。
- `core/startup_diagnostics.py` 在设置加载前缓冲有界脱敏摘要，记录入口模块就绪至图标首帧、
  图标首帧至主窗首帧，以及组件导入、历史加载、侧面板、控制器和页面构建耗时。
  LogService 就绪后转交现有诊断持久化链；早期失败在退出收尾时独立原子保存最近一次报告，
  位置及保留规则见 [数据流](DATA_FLOW.md#文件型存储)。父端记录显示进程发起、连接及收到首帧
  通知的里程碑；显示进程降级记录原因、错误枚举和退出码，
  不采集原始 stderr 或命令路径。退出收尾逐项尝试清理，并保留原始启动异常。
- `gui/startup_process.py::StartupSplashProcess` 拥有独立 Qt 显示进程，通过当前用户可访问的
  本地 socket 传送真实阶段。主进程从设置匹配图标预设，通过子进程专用环境变量
  `ADBLAB_STARTUP_ACCENT` 传递预设色。子进程在首帧前从内置列表解析图片，不加载设置、
  Fluent 或设备业务。首帧通知只放行一次，连接断开即关闭子窗口，
  启动失败、超时或异常退出时回退到相同配色的本地启动图标。用户取消时先关闭图标，再异步排空通知，
  有界等待后仍通过专用退出码保留取消原因；父端不会把该退出误判为需要降级的故障。
  主窗交接时异步关闭并回收显示进程，
  应用事件循环退出后用有界等待兜底终止；冻结运行复用当前解包环境和缩放配置。
  macOS Cocoa 显示子进程在创建 QApplication 前设为 Accessory，并禁用 Qt 的前台应用
  自动转换，避免启动时多出 Python Dock 图标；只作用于该子进程，主程序策略不变。
  Windows、Linux 和不含 Cocoa 的显式后端候选不加载此原生配置；Cocoa 候选回退也受保护。
  配置失败沿用现有本地启动图标降级。
- `MainFrame` 组合 SidePanel、ADBController、QtTaskSupervisor、RunLibraryController 和页面树。
  六个物理页面为 Home、Devices/Apps/System 三个业务宿主、Tasks、Settings；可见左栏功能通过
  `WorkspaceRoute` 映射到宿主，具体目录只在 [路由表](BUSINESS_FLOW.md#workspace-路由目录)维护。
  页面、信号入口和关闭顺序归主窗口所有。分段装配在 `gui/workspace_builder.py`，路由与别名在
  `gui/workspace_router.py`，发现结果与选择同步在 `gui/device_context_coordinator.py`，
  当前会话、设备栏与任务来源协调在 `gui/session_coordinator.py`。各模块使用窗口实例，不共享窗口状态。
- `SidePanel` 是隐藏的兼容协调器，拥有 Android 的纯 Python `DeviceContext` 和业务面板控制器；可见内容
  由业务宿主持有。它在构建控件前创建上下文并注入 DeviceManager，列表、顶部栏与设备概览
  都经同一适配入口提交选择；列表复选只投影状态，不再作为查询真源。独立构造的 DeviceManager
  可拥有自己的上下文，窗口之间不共享状态。上下文不依赖 Qt，不管理扫描、元数据或持久化，
  由主线程串行提交，具体数据与信号顺序见[设备数据流](DATA_FLOW.md#设备发现与元数据流)。
  MainFrame 通过 `device_context_snapshot()` 读取不可变选择、在线列表和发现状态，通过
  `set_selected_devices()` 提交选择；连接历史返回值副本。公开的面板属性及
  `take_overview_content()` 明确组合与视觉归属，不再由主窗口穿透内部设备控件和缓存。
  协调器和 Remote 控制器按 QObject 父子关系随窗口/视图释放，不能仅靠 Python 引用管理寿命。
- Apple USB 发现和投屏选择独立于 ADB。设备目录、准入判断和目标选择分别在
  `services/devices/device_catalog.py`、`device_capabilities.py`、`device_selection.py`。
  实时日志页按平台合并只读快照。一次扫描失败只冻结对应平台的缓存行，成功枚举后再确认离线。
- `DeviceContextBar` 在页面堆叠外提供页面标题及当前任务所需的设备入口，不拥有会话或运行锁。
  批量页显示选择数量，固定设备页显示当前设备；已有入口共用普通 QWidget 承载的页内
  `DevicePicker`，与正文共用材质面，展开时由布局分配高度，不创建设备选择浮窗。
  单选页选择目标时同时切换对应会话，多选页保留全部目标。Android 选择经 DeviceManager 提交，
  iOS 日志目标单独保存在当前窗口，不覆盖 Android 勾选或 iOS 投屏目标。
  具体页面范围、单行布局和关闭动作归属见[设备入口](../guides/OPERATION_RESULTS.md#统一操作设备入口)。
  会话设备编号在当前运行内固定，组合根向结果和采集区域投影显示名称；必要状态和原关闭动作
  只从当前宿主投影，选择器不建立新的任务状态源。
  `DeviceHubPage` 消费主窗口缓存快照并经信号请求操作，入口与详情呈现见
  [设备概览流程](BUSINESS_FLOW.md#workspace-路由目录)。
  设备详情由各卡片持有裁切动画，概览聚合多卡活动状态；`MainFrame` 合并详情、连接区和
  设备选择区的过渡，最后一个结束后才恢复响应式规划。异步关闭前先停止这些动画与反馈计时器。
  概览的连接入口由 `MainFrame` 按需创建 `DeviceConnectionPanel`，挂在设备摘要与列表之间，
  默认隐藏且不占布局空间。面板提供扫码、配对码和 IP 连接；收起或离开概览立即清除秘密并取消，
  视图仍由设备页持有，协调器等待配对资源归零后才允许新轮次。
  主窗口启用连接区裁切动画：表单按自然高度布局，外层可见高度及尾部间距同步变化；
  `MainFrame` 逐帧只同步概览滚动高度，响应式工作区在过渡结束后合并布局。
  视觉收起不延迟业务取消，离页及退出立即结束过渡；二维码显示确认等待完全展开。
  它不另建连接历史或设备选择状态源。`DeviceContextBar` 的旧连接弹层仅保留兼容调用。
- `MainFrame` 统一拥有页面外边界及材质面；页面级滚动区铺满内容边界，阅读留白由滚动内容
  承担。页面宿主负责内容滚动和可见会话尺寸，列表、日志与画布保留各自内部滚动；窗口缩放
  热区避开可见 Fluent 滚动条的交互范围。具体布局与控件呈现由页面实现及相关 Qt 测试维护。
- 纯消息使用 `gui/notifications.py` 的窗口内 InfoBar，非阻塞返回；兼容
  `FluentMessageBox.information/warning/critical` 返回 `None`。文本输入、短表单及系统文件选择器
  保留确认/取消语义。同步输入读取结果后再 `deleteLater()`，不承担长期任务。

## 功能会话与路由

`WorkspaceFeatureHost` 承载路由、设备上下文、空态和关闭屏障；`FeatureSessionRegistry` 按
`(feature, device_id, generation)` 懒创建和复用 QWidget 页面。

```mermaid
flowchart LR
    Route["路由请求"] --> Ready{"设备上下文明确"}
    Ready -->|"否"| Pending["空态 / pending route"]
    Pending -->|"前台明确选择"| Active["创建或激活会话"]
    Ready -->|"是或无需设备"| Active
    Active -->|"切页"| Inactive["停用页面约定的瞬态工作，保留资源"]
    Inactive -->|"返回"| Active
    Active -->|"显式关闭"| Dispose["request_dispose / 等待资源"]
    Dispose -->|"归零"| Removed["移除旧代次"]
```

- 主窗只记录当前 section/feature/device 的稳定位置，侧栏显隐不触发路由或重放 `payload`。
  等待设备时保留完整 pending route，后台宿主不能提前消费；前台激活后才交给页面。
- 切页调用 `deactivate()`，返回调用 `activate()`；切页不等于停止后台任务。设备离线或取消选择
  时保留缓存，新的设备操作由页面准入边界拒绝，停止仍绑定原任务。自动候选和准入条件见
  [设备目标规则](BUSINESS_FLOW.md#workspace-路由目录)。
- 显式关闭调用 `request_dispose()`；worker 与 supervisor owner 未归零前保留关闭屏障，旧代次
  不得重激活。宿主拥有延迟尺寸刷新 QTimer，页面销毁后不能再收到尺寸回调。
  registry 通过 `gui/features/contracts.py::optional_callback()` 在发布会话前校验可选生命周期
  及设备准入回调；未声明或 `None` 保持兼容，显式声明
  必须可调用。异步释放必须提供可连接的 `dispose_ready`；缺少完成信号时报告契约错误并保留
  关闭屏障，不能把未知资源状态视为成功。裸 QWidget 和同步释放页面仍可使用原工厂入口。
- App Manager、File Explorer、Live Logcat、Performance、Screenshot 为内嵌功能页，公开入口在
  `gui/features/`；应用管理、文件浏览、Logcat 和性能页的页面与协作者分别归于
  `app_manager/`、`file_explorer/`、`logcat/`、`performance/` 功能包，包入口延迟加载页面。
  截图页面与五个协作者归入 `gui/features/media/`；页面保留包入口中的真实定义和原 eager 导入，
  使公开模块的 worker/关闭任务替换仍作用于真实 globals，旧 screenshot dialogs 同身份兼容。
  对应旧 `gui.dialogs` 路径指向同一实现模块，保留原替换点和静态类型导出；新实现内部使用
  功能包内导入，AppManager 的页面 worker 晚绑定和详情页独立绑定保持不变。
  共享瞬态对话框和生命周期工具仍在 `gui/dialogs/`，文件名不代表 QDialog 契约。
  Remote 复用 RemotePanel，不进入 registry；About 随 Settings 创建和销毁。
- AppPanel 持有共用包名及媒体工具，列表会话关闭不释放这些控件；截图页释放前将媒体工具归还
  AppPanel，重建时再挂载。宿主承接深层功能的滚动范围，隐藏会话不参与当前尺寸计算，
  包括 Qt 的 `hasHeightForWidth()` / `heightForWidth()` 测量，避免隐藏长页撑大当前输出区。

代码入口：`gui/pages/workspace_features.py`、`gui/features/base.py`、`gui/main_frame.py`。
首页及其卡片实际位于 `gui/pages/home.py`，Gallery/分类/工作区容器位于
`gui/pages/workspace_containers.py`。旧 `fluent_pages` 静态导出同一类对象；设置及其辅助类继续在
旧模块定义，保留已有依赖替换边界。MainFrame 仍负责页面构造与回调装配。
验证入口：`test_workspace_feature_host.py`、`test_workspace_route_payload.py`、
`test_workspace_device_recovery.py`、`test_session_device_admission.py`（均在 `tests/`）。

## 协调与执行边界

- `services/apps/helper.py` 持有应用查询临时 helper 的传输、取消和精确路径清理；图标与元数据
  服务分别依赖此边界，helper 不反向依赖业务解析器。`services.app_icons` 保留公开 helper
  入口与结果类型的同对象导出；私有传输依赖归 helper 模块所有。
- `services/apps/package_details.py` 拥有包信息纯解析，`queries.py` 拥有用户核验、列表、单次快照、
  批量详情及元数据兼容查询的完整事务。执行器、取消、时钟、预算和loader由调用方显式注入，
  查询服务保持原截止时间与发布门禁。`actions.py` 拥有四种应用写动作，`archives.py` 拥有备份/恢复
  完整事务；同步回调保留原通知、取消和清理位置。`AppManagerWorker` 仍拥有线程、Signal、用户准入
  和延迟翻译；恢复在每次安装前通过其窄适配复核固定用户，不复制用户政策或强中断已开始的写命令。
  这些服务及fake注入执行不依赖Qt；真实CommandRunner的日志链仍可能加载Qt，不承诺真实执行器无Qt。
- `services/file_operations.py` 拥有目录读取、正文读取、远端保存及本地保存事务；执行器、Event取消与
  同步值/日志回调由原Qt worker注入。命令/字节协议仍在`file_explorer.py`，安全下载仍在`file_download.py`。
  worker保留构造期marker/命令、Signal及decoded标志；事务拥有局部暂存和远端清理列表，清理按原逆序执行。
  `ADBWorker`和`TransferWorker`保持原短命令/进程生命周期，不引入新的线程或传输监督器。
- 应用与文件 Qt worker 的真实实现位于 `gui/workers/app_manager.py` 和
  `file_explorer.py`；旧 `models/*_worker.py` 指向同一模块对象，保留类身份和实际全局依赖替换。
  GUI 从新路径导入，但页面本地工厂、QObject 父对象、信号接线和关闭监督仍由原页面拥有。
  新包入口不聚合 worker；新实现不反向加载 models 或其它 GUI 模块。旧入口仍经过 models 的聚合导入，
  模块位置与类的 `__module__` 反映真实新目录，不伪装旧位置，也不宣称测得启动提速。
- `services/performance/config.py` 保存运行配置及序列化，`results.py` 保存冻结结果与文件发现。
  两者不加载进程运行器；`services/mobileperf_runner.py` 保留旧公开对象导出、worker 启动位置和
  进程/reader/代次生命周期，结果路径规则通过纯函数共享。
- `controllers.ADBController` 组合设备、输入、媒体、应用、文件、系统 mixin 与 `_ADBControllerBase`。
  基类按 MRO 合并 `_handlers`，根据 `command_finished(method, result)` 分派结果处理器。
  媒体协调分别由 `controllers/media/screenshot.py`、`recording.py`、`diagnostics.py` 承载；
  旧 `_media.ADBMediaMixin` 只组合这三个职责。各职责保留自己的处理器表，组合类不重复声明；
  截图 operation 校验与安装 mixin 继续沿原 cooperative super 链执行，不新增模型或资源 owner。
- 四模型创建集中在 `controllers/model_dependencies.py`；公开 Controller 可注入无参 `model_factory`，
  默认工厂按原顺序创建独占模型。base 在设置读取后调用一次，保存到既有四个模型属性，再建立用例和
  信号连接。模型集合只传递构造结果，不缓存模型或接管关闭；业务与 shutdown 仍读取原属性。
  控制器保存初始化时的结果与进度连接句柄。后台关闭依次排空模型并核验清理，即使某一步失败，
  也按原始句柄解绑自己的连接，保留外部订阅。已排队的回调仍由关闭状态和结果准入拦截。
- APK 文件选择通过纯 Python `ApkFilePicker` 接口注入；MainFrame 创建 `QtApkFilePicker`，
  公开 Controller 构造器为旧调用提供相同 Qt 实现，选择时才读取父窗口。安装与解析入口保留原
  同步任务作用域、取消反馈及目标快照；业务 mixin 不直接调用文件框。GUI 关闭入口同步封闭
  `ActionResults` 后才调度后台停止；安装入口在选择返回后、发出取消反馈或创建批次前复核
  Controller 关闭状态和结果准入，解析入口在非空返回后使用相同复核。这样既阻止模态事件循环
  结束后续发任务，也阻止关闭后的取消反馈；复核不访问窗口，资源清理仍由原关闭屏障负责。
- 无线历史准入与 ADB 重启通知通过 `DeviceConnectionLifecycle` 注入；MainFrame 创建窗口专属
  `QtDeviceConnectionLifecycle`，公开 Controller 构造为旧调用提供同一惰性适配器。适配器封装
  窗口和配对协调器访问；`WirelessHistoryGuard` 动态复核 owner/pairing 身份、环境代次及窗口关闭，
  Controller 另保留自身 shutdown 检查与原历史任务复核点。后台只读 Python 引用/标量，不调用
  GUI 准入或控件；普通取消和已开始写入仍按原边界处理，持久化语义见[数据流](DATA_FLOW.md#设备发现与元数据流)。
  重启仍先失效配对再提交模型，成功后通知运行时与扫描，随后由 Controller 安排延迟刷新。
  `window_owner` 保留用于后绑定、更换窗口及默认 APK 选择兼容，业务设备 mixin 不再穿透窗口结构；
  适配器不拥有新的线程、Timer 或关闭流程。
- `models/adb_model.py::async_command` 将普通命令放入全局 QThreadPool，长任务放入每模型
  `long_pool`。operation 关键字参数转成 `OperationMetadata`，不传入底层方法；owner/generation
  用来拒绝错代或晚到结果。关闭时先封闭新任务准入，尚未执行的方法体返回取消结果。
  可选的结果上下文固定请求代次和批次单元身份，执行失败、提交失败及排队取消也带回同一身份；
  调用方按身份幂等结算，旧批次结果不能结束随后启动的新批次。
  明确只读查询通过 `_run_readonly()` 把模型关闭传递到执行器；后台关闭线程等待 Executor
  和模型线程池真正退出，活动短命令也纳入监督，超时保留 residual。
  `pool_attribute` 可为指定方法选择模型拥有的独立池；录屏等待及保存使用 `ADBAdvanced` 的
  双槽 `_record_pool`，由其 `wait_for_commands()` 纳入关闭等待，避免占满通用传输长任务池。
- 通用操作结果另以 `ActionJob` 固定 request/job/target 身份，`ActionEnvelope` 在原载荷外包装返回；
  它与 `OperationMetadata` 可以同时存在。Controller 先校验结果准入，在原请求作用域内处理业务
  返回和续发命令，再归并 `ActionResults`；已接入 Operation 的单元以校验后的业务终态为准。
  批次摘要只发兼容信号和日志，不记入最后完成设备的 ActionJob，避免整批失败污染成功单元。
  `bind_action_operation` 将同一请求关联到可停止的批次。界面展示一条操作记录，停止按批次身份路由。
  `OperationUnitGate` 在排队、取得执行机会和真正发送前复查取消，已发送的单元按返回结果结算。
  结果呈现与保留范围见 [操作结果](../guides/OPERATION_RESULTS.md)。
- `CommandRunner` 返回统一 `CommandResult`，以 `outcome` 明确区分成功、失败、取消、超时和
  过期结果；`success/output/error/returncode/stale` 保持兼容。执行器产生的状态不随诊断文本改变，
  旧构造只在创建时归一；旧适配结果的兼容判断集中在 `command_outcome()`。超时不向调用者抛出
  `subprocess.TimeoutExpired`。`ProcessRunner` 管长进程、同键替换、停止和全局兜底；只有确认
  退出才移除 tracking，停止失败或并发启动冲突产生的残留仍需登记。
  对有副作用的短命令，`cancel_before_start` 的最后检查位于原生客户端创建或直接协议发送前。
  发送后丢失回执、超时或清理失败可能留下未知结果。`result_unknown` 与命令终态分别传递，
  调用方须提示核对设备，禁止把未知结果作为明确失败自动重试或换通道重放。
  `native_capture` 的取消或超时另有最多 0.5 秒清理预算；普通及冻结启动的 `run_native` 在异常或
  超时后共用最多 2 秒清理预算，用于确认自有客户端退出和排空管道；
  无法确认客户端退出时返回执行失败。独立服务后代持有输出管道不能让调用无限等待；Windows
  正在读取的线程暂时持有流，待写端关闭后自行释放，不为取得 EOF 终止独立 ADB 服务。
  可选 `input_bytes`、`env` 和 `command_scope` 保留原生命令路径并拒绝 shell 模式；唯一只读例外是
  显式允许快速执行、无输入且携带冻结环境的两种 mDNS 查询，边界见 [ADB 自动适配](../guides/ADB_FAST.md)。
  默认调用保持原路由。`NativeCommandScope` 在 spawn 前登记资源义务，只拥有本次客户端；停止请求
  不阻塞调用线程，后台等待覆盖启动竞态与未确认退出的句柄。输入只在首次 communicate 发送，
  轮询、超时与取消不会重放。未传作用域的 `native_capture` 和默认 `run_native` 为每条命令建立
  独立归属，交还时仍未释放的客户端转交 `core/native_process.py` 的应用级清理集合；
  `CommandRunner.active_count()` 和 `wait_for_idle()` 纳入
  这些残留，只有确认退出才报告空闲。显式作用域仍由原 owner 监督，不被全局等待接管。
- GUI 在事件循环中安装 `AdbRuntime`；默认本机设备列表和已验证的指定设备 shell 可通过
  `adb_transport` 直接访问已有服务。后台探测与业务调用分离，原生和快速路径共用结果转换。
  未安装运行实例的工具仍走原生。能力、回退范围和设置入口见 [ADB 自动适配](../guides/ADB_FAST.md)。
  探测引导、原生基准和 MobilePerf 同步回退通过 `AdbRuntime.run_native()` 登记实例作用域；
  登记到启动之间及失败清理后的资源均纳入该实例关闭屏障，不等待其他实例的客户端。
  `prepare_shutdown()` 停止已有请求但允许后续必要清理；`close()` 封闭准入并再次停止这些清理请求。
- `ADBBridge` 对已验证设备使用可取消直连输入，原生兼容路径为每台设备维护持久输入 shell；
  持久 shell 成功写入不代表设备执行已确认，写入失败不重放。客户端变化与重检先永久封闭旧
  会话准入，再由受监督的 Remote 队列释放；缺失路径和子进程冻结契约见
  [ADB 自动适配](../guides/ADB_FAST.md#remote-投屏与输入)。
  外部命令与参数校验边界见 [DEPENDENCY_MAP](DEPENDENCY_MAP.md#外部边界与命令接口)。
- OperationManager 管业务身份、进度、终态与取消意图，不拥有线程/进程；TaskSupervisor 管资源
  停止、等待及 residual，不判断业务成功。`QtTaskSupervisor` 将停止工作转交后台并通过信号
  回到 GUI；进入应用关闭后拒绝新的 owner 级清理，调用方改等应用级完成信号，不能继续等待
  不会发出的 owner 完成信号。任务中心的取消覆盖见
  [任务中心](BUSINESS_FLOW.md#9-任务中心)。
- 无线配对由 `services/adb_pairing.py` 执行不依赖 Qt 的单轮协议，`QtAdbPairing` 拥有一个 QThread、
  固定客户端/环境快照、请求编号和环境代次。进度只交付固定状态，二维码以 PNG 在内存传递；
  GUI 确认图像显示后才开始扫码预算。配对结果到达、线程实际 join 和客户端退出分别确认，全部
  资源归零后才开放下一轮；owner 清理和应用整体关闭共享 TaskSupervisor 屏障。客户端更换、
  重检或重启提交前撤销在途回调与续连资格，普通设备发现和执行模式变化不作废配对。
  `finished` 信号或 `isRunning() == False` 不替代 `QThread.wait()` 成功；尚未 join 时保留资源，
  由后台继续等待，不能提前销毁线程或开放下一轮。
- `services/monkey_batch.py::MonkeyBatchCoordinator` 集中保存 Monkey 业务批次、参数
  快照、运行终态与停止确认，校验代次并只交付一次归档。Controller 保留参数校验、模型调用和
  信号投递；模型继续拥有取消条件、进程与资源锁，业务协调器不启动或等待外部进程。
  独立 Monkey 与性能采集的 Monkey 共用 `MonkeyProcessLease`，远端以本次随机目录中的
  PID/starttime 确认身份，再停止对应任务；不按进程名称终止其他会话。取消先于远端启动到达
  时保留取消标记，晚到启动不得继续执行；设备不可达或退出未确认时保留归属，不能报告清理成功。

## 运行时并发模型

| 执行单元 | 用途与收口 |
| --- | --- |
| Qt 主线程 | 控件、信号槽和渲染；后台结果经 Qt 信号回主线程 |
| StartupTask / 启动显示子进程 | 设置回写和连接历史各用一个单次 QThread，先后执行；协调器等待线程退出后继续阶段或取消。独立 Qt 进程承担启动图标绘制，交接后异步回收，退出时有界兜底 |
| 全局池与每模型 long_pool | 异步 ADB 命令；关闭栅栏拒绝新任务，已开始命令仍依赖各执行边界的超时/停止能力 |
| `ADBAdvanced._record_pool` | 双槽池等待录屏完成并保存，超过槽位的保存请求排队；模型关闭同时等待运行与排队任务收口 |
| `gui.workers.device_discovery._ScanThread` | 主窗口拥有实例并接线、停止与等待；快速查询走可取消的 CommandRunner，原生查询走 ProcessRunner，保留 15 秒超时和 100ms 停止检查；旧 MainFrame 模块导出同一类对象，快照和防抖契约不变 |
| `QtAdbRuntime` / `AdbRuntime` | 窗口拥有 Qt 适配器；唯一后台线程检测服务和设备能力，活动快速请求独占短连接；后台通知抵达 GUI 后读取最新快照，模式与实际能力分别投影；关闭先取消探测和在途请求，清理后最终封闭 |
| IOSDiscoveryMonitor / IOSDiscoveryThread | 窗口拥有，单轮限并发，扫描期间的多次手动刷新合并为一次后续扫描。关闭封闭投递、取消命令并等待工作线程退出 |
| IOSMirrorProcess | 每台设备单独管理预览子进程，停止与回收由镜像会话负责 |
| 功能页 QThread/worker | 页面与 TaskSupervisor 协作释放。收到 finished 后，通过 `gui/adapters/thread_lifecycle.py` 的非阻塞 `wait(0)` 确认原生线程退出。未退出时延后释放，保留所有权 |
| FileTransferCoordinator / 文件预览线程 | 页面按批次登记终态，队首按需创建线程，预览优先排队但不抢占当前项。动态监督 worker、子进程及清理义务，后台等待实际 join 和进程退出。图片线程交付 QImage，GUI 拥有有界像素缓存。文本读取保留原始字节，保存和另存为也由后台任务执行。见[文件浏览与传输](BUSINESS_FLOW.md#6-文件浏览与传输) |
| 截图校验/读取/删除 QThread | 页面独占有界像素缓存；只通过信号向 GUI 交付 QImage，当前图先显示；本地图校验、快照删除与读取均由 TaskSupervisor 监督，停止后以非阻塞 join 确认释放 |
| QtTaskSupervisor cleanup QThreadPool | 执行单资源及 owner 级停止和等待，与普通命令全局池分离 |
| 应用关闭与 finalizer 独立线程 | 应用整体停止和最终落盘分别使用独立通道，避免排在 owner 清理任务之后；共用关闭截止时间 |
| Controller ThreadPoolExecutor | 设备信息等后台查询；概览批次拥有最多三槽子查询池并等待其退出，Controller.shutdown() 收口；代次与并发额度见 [设备数据流](DATA_FLOW.md) |
| Remote executor / warmup / readers | 停止输入准入，先终止持久输入进程解除管道背压，再等待执行器及预热生产者；启动中及终止失败的会话仍计入残留资源 |
| Remote 启动协调器 / scrcpy helper | 单个可追加 QThread 最多并发三台预检，逐台信号交回 GUI 启动；每台独立进程与会话，自然退出按进程身份解除跟踪，reader 退出时关闭自有流；helper 父进程监测、文件锁租约及后台端口清理纳入停止屏障 |
| RunLibraryController 串行线程 | 测试库读写、正文原子导出、诊断快照写入及附件探测，空闲退出；结果库在后台有界等待跨进程锁并应用单次变更，协调范围见 [结果库数据流](DATA_FLOW.md#测试结果与方案)；系统关联程序回到 GUI 线程打开，关闭时排空最后提交记录 |
| PerformanceResultLoader / 结果读取 QThread | 按运行快照后台发现附件并单次解析 CSV；新图表代次不覆盖旧运行归档，线程退出、实际 join 和 GUI 归档交付均确认后才释放页面义务 |
| MobilePerf 子进程与内部线程 | 每次运行独立配置、RuntimeData 与 MobilePerfAdbExecutor；父进程的逐运行后台线程原子同步模式，同步短查询在准入时应用并独立验证能力；采集取消与报告收尾分阶段准入；stop 文件、报告等待及必要时强停，完成通知与线程实际退出分别确认；本机进程结束与远端清理义务分别确认 |

POSIX 上的 scrcpy 长进程使用私有 PTY 交付 stdout，避免 C stdio 将画面就绪日志缓存到退出；
Windows 的 stdout 和各平台 stderr 保留 PIPE。启动计划仍返回同一个 ProcessRunner 进程句柄，
两个 reader 分别关闭自有流；PTY 的 EOF/EIO 仅表示输出结束，不替代真实 Texture/录制就绪证据，
也不表示进程和 helper 资源已经释放。输出尚未交付 reader 时，由原停止与后台清理路径回收。

MobilePerf 的 `has_active_resources()` 覆盖所有代次的进程、stdout/stderr reader、模式同步线程及
远端清理义务，`wait()` 在同一预算内确认这些资源。业务用的 `is_running()` 保留原模式线程与
进程判定；不能用它代替资源归零。`is_current_run_complete()` 只判断最近一次运行的完成通知、
进程退出与全部本地线程实际退出；旧代次残留不阻塞新报告交付，但仍阻止页面释放。
完成回调可能早于最后线程返回，页面继续轮询，确认后才解锁配置并交付报告。

实时日志页的 Android 报告按钮通过 `gui/workspace_builder.py` 转发给「应用与诊断」已有信号。
转发前复核该会话目标是否已选中并在线，仅发送当前设备。多设备操作仍由原入口负责。
筛选文本和 iOS 设备报告共用导出 QThread，启动前登记到页面 owner。文件选择器返回后重新核对
关闭和忙碌状态，设备请求还需复核目标、信任和在线状态。`services/logs/` 负责文件写入和 iOS 报告采集。
导出结果由页面 QObject 槽在 GUI 线程处理，只有实际 `wait(0)` 成功才解除线程归属；
业务完成信号不等于页面可以销毁。

File Explorer 的传输协调器由页面持有，文件删除、复制和移动与传输共用单槽队列，排队项取消
也交付生命周期终态。Root 单文件准备前调用 `hold_cleanup()` 登记归还义务，清理回调完成后
释放；停止监督每次读取动态集合，避免
关闭快照遗漏准备结束后才产生的远端清理 worker。GUI 只发停止请求，受监督后台执行等待
和必要强停；即使业务完成信号已经发出，线程或子进程仍存活也不能注销资源。像素缓存仅由
页面主线程读写，关闭预览释放控件当前像素，页面关闭再清空缓存；业务新鲜度与下载归属见
[文件浏览与传输](BUSINESS_FLOW.md#6-文件浏览与传输)。

MobilePerf 的异步 ADB 客户端显式加入 `core/owned_process.py` 管理的本次临时作用域，由轻量
helper 持有直接进程和 PID/创建时间身份。worker 退出后 helper 仍确认客户端停止，不向独立
ADB 服务扩散终止。`OwnedWorkerProcess.poll()` 在本机资源集合退出后返回业务退出码；
`resources_released()` 另行确认远端租约，不能用 `poll()` 已返回代替清理完成。
同步采样沿用短命令预算与取消，不为每次查询创建 helper。未释放的远端 Monkey 租约在同一
作用域保留标记：本机集合结束后可以交付失败终态，但 `ProcessRunner` 仍保留清理义务及
临时目录，并拒绝在原 Runner 上覆盖启动；应用关闭不能把它报告为资源归零。

## 应用关闭

`MainFrame` 拥有 `QtAppUpdate` 及其 Qt 网络对象和定时器，设置页只发出显式检查信号并呈现
不可变快照。它不创建业务 worker 或外部进程；关闭时在 GUI 阶段停止定时器，先清空请求身份
再调用 `abort()` 和 `deleteLater()`，同步取消信号及晚到结果均不能更新界面。对象随主窗口
QObject 树释放，不把 Qt 网络对象交给后台等待线程操作。

设置页的 ADB 客户端卡由关闭协调器显式调用 `prepare_shutdown()`，停止探测计时器、作废结果
代次并封闭再次识别；不能依赖子控件自身的 `closeEvent()`。后台探测在候选枚举和命令探测前
检查取消，线程池仍由现有 Controller 关闭屏障等待；父对象直接销毁也会设置独立停止标记。

`gui/close_controller.py::CloseController` 实现分阶段异步关闭（停止 → 收尾）：

1. 拒绝新任务、停止界面定时器和晚到回调；向扫描、业务面板、会话及 Controller 广播停止。
   会话逐页隔离注册和释放异常，全部尝试后汇总；关闭准备失败进入最终停止结果，不能误报
   全部资源已停止，也不阻断其他宿主的停止请求。
2. TaskSupervisor 在共享 deadline 内后台等待，保留超时或失败资源快照；GUI 不串行阻塞等待。
   IP 连接与断开每条命令独占 `NativeCommandScope`；设备模型保留清理失败的客户端，线程池
   排空后共用 0.5 秒预算补充回收。Controller 等所有模型完成等待后统一核验连接与测试进程，
   未确认退出时记录关闭失败，不能仅凭短命令已返回就报告资源归零。
3. 停止阶段返回后在 GUI 线程尝试补交 Monkey/性能终态，保留资源残留及单页归档失败事实；
   `LogService.shutdown()` 在 GUI 线程刷新诊断并冻结字符串快照，再由后台 finalizer 保存应用设置。
   finalizer 调用 `AppSettings.close()` 封闭准入并等待全部设置 Timer 和已准入同步保存，再保存冻结快照。
   设置冻结或落盘失败返回 False 时资源已排空，并向尚未关闭的诊断队列补交无隐私的失败摘要；
   磁盘失败保留原文件及冻结快照供重试，冻结失败不重新读取关闭后的可变数据。阻塞 I/O 仍由
   finalizer 的存活状态受监督，不以内层超时提前撤销归属。关闭中的窗口忽略晚到主题通知。
   最后排空测试记录及诊断写入队列。某页归档或设置保存失败仍继续其他收尾，失败不能报告为成功。
4. 汇总收尾结果；超时返回不表示资源全部退出。若主窗口 QObject 树仍持有未完成实际 join 的
   QThread，使用 GUI 定时回调继续非阻塞等待，禁止销毁其父对象。不可合作的原生线程可能让
   窗口持续处于关闭状态；不强杀线程，也不抹掉此前失败或残留。普通 Python 线程和进程残留
   保留既有截止时间处理；升级交接仍须通过原失败／残留门禁才可授权。

验证入口：`tests/test_phase2_mainframe_shutdown_gate.py`、`tests/test_window_lifecycle.py`、
`tests/test_model_shutdown_admission.py`、`tests/test_run_library_integration.py`。

## 主题、字体与日志

- 主窗口统一拥有内容材质面与页面外边界；BaseStyles、TypographyManager、窗口材质控制器
  分别维护主题/强调色、字体和实际宿主材质。页面负责订阅对应变化及刷新自己的显式字体和度量，
  不能通过重建任务页面切换外观。控件工厂、QSS 合成、图标例外、滚动/动画与响应式接入细则集中在
  [UI 实现](UI_IMPLEMENTATION.md)，未统一项集中在 [UI 优化账本](RISKS_AND_DEBT.md#ui-一致性与体验优化)。
- 页面标题由全局设备栏消费可访问名称，会话状态从当前 WorkspaceFeatureHost 投影；
  侧栏主题入口只更新外观与设置，不改变当前导航位置。
- UI 的绘制状态不替代任务状态。切页停用各页面约定的瞬态工作，保留仍在运行的任务与资源；
  局部动画只负责视觉过渡，业务取消、晚到结果拦截与资源释放仍走原生命周期。
- 通用操作由 `ActionResults` 管理请求身份与不可变结果，`ActionEnvelope` 穿过原异步模型边界；
  `ActionFeedbackPresenter` 订阅 `action_result_changed` 并将快照投影到任务中心时间线，
  同时驱动失败提示、报告文件入口及诊断正文阅读器，
  不把过程日志解释为终态；普通功能页不设置通用操作结果面板。
  资源与取消仍由既有 OperationManager、use case 和 supervisor 管理，详见
  [操作结果](../guides/OPERATION_RESULTS.md)。
- `TaskFeedbackCoordinator` 由主窗口拥有，组合卡片内阅读器、失败提示和导航状态控件。
  隐藏任务页仍以 UI 线程节拍读取内存快照；可见页保留自身轮询。图标只消费不可变活动／未读／
  实时成功事件投影，不读取 Controller 或操作资源；应用关闭先停止这些呈现时钟，再走原资源屏障。
- 持续会话通过 `gui/session_tasks.py` 的不可变快照与弱路由纳入任务中心。性能、Logcat、RemotePanel
  公开资源 owner 快照与版本化停止入口；MainFrame 只枚举已有 registry 页面及唯一镜像面板，
  协调器沿原刷新节拍投影。镜像面板通过 `task_snapshots()` 公开逐台快照，注册表兼容原单会话
  接口；逐台停止复核 key 与 revision，批次级清理仍由原面板拥有。
  显示状态与 `resource_owned` 独立，停止请求不改变原释放屏障，
  隐藏或失选不迁移资源所有权；仅显示元数据进入内存，不复制日志或新增持久化格式。
  镜像快照只读原面板的进程归属和服务的编码器登记；准备线程交还的客户端由既有后台队列
  核对退出，展示与停止前的版本复核均不访问原生进程。性能页承担所有代次尚未交付并退出的归档。
- 主窗口向任务中心注入 `RunLibraryController`，时间线从测试库读取归档记录。
  只有未接入测试库的独立任务页才从 `TaskHistoryStore` 读取兼容历史。
  [数据流](DATA_FLOW.md#测试结果与方案)说明了各类记录的保留范围。
- `LogService` 跨线程缓冲技术日志；警告/错误进入有界 `DiagnosticJournal`，设置页显示摘要，
  文件队列在后台保存并在关闭时排空。运行时环境检测经对象所属 GUI 线程的专用入口记录 INFO，
  同样有界保存，但不计入异常摘要或触发异常 Toast。既有 `log(level, message, *args)`
  调用的各级别消息在受理时向源码控制台输出一次，保留 `%` 参数格式化；输出前按
  `console_log_level`（环境变量 `ADBLAB_CONSOLE_LOG_LEVEL` 优先）过滤，该阈值只作用于
  控制台显示层，界面缓冲与诊断摘要不受影响；控制台复用
  诊断摘要的设备身份、凭据和路径遮蔽，界面原文不变，DEBUG 不进入界面或诊断文件。
  源码开发控制台按级别分流：
  DEBUG/INFO/SUCCESS 进入 stdout，WARNING/ERROR/CRITICAL 进入 stderr；frozen 或对应流
  不可用时不输出。最终显示通过 `utils/console_colors.py` 按灰、青、绿、黄、红、紫红
  区分六级日志，并在每条记录末尾复位；仅 PyCharm 控制台管道及支持 ANSI 的终端启用，
  文件、内存捕获、`NO_COLOR` 或 `TERM=dumb` 保留纯文本。运行时诊断的文件留存不依赖控制台。
  控制台阈值在输出专用格式化与脱敏前判断，被过滤的输出不做这些工作；UI 与诊断的准入及
  留存契约不变。跨线程日志仅在待处理缓冲从空转为非空时唤醒 GUI，GUI 后续仍按原批次规则
  排空；溢出提示也属于待处理状态，不因合并唤醒丢失。
  `shutdown()` 保留停止态单例并拒绝晚到消息。MobilePerf 继续独立排空 stdout/stderr，
  按代次接收并遮蔽其运行值，仅父进程的最终控制台显示复用明确级别的颜色，不改变子进程
  日志协议、文件或界面 RAW 原文；摘要遮蔽不等于采集附件已经脱敏。

架构决策缘由保留在 [ADR 目录](../README.md)，尚未闭环事项见
[RISKS_AND_DEBT](RISKS_AND_DEBT.md)。
