---
status: current
last_verified: 2026-12-31
related: [ARCHITECTURE.md, MODULE_MAP.md, RISKS_AND_DEBT.md]
---

# 依赖地图

## 内部依赖方向

传统设备操作的主要调用链为：

`main` → `gui` → `controllers` → `models` → `core/utils` → 操作系统与设备。

这不是全仓库的严格导入层级：Controller 还组合 `services` 的纯 Python 用例与结果
状态，`gui/adapters` 为运行时服务提供 Qt 适配。`gui/features` 的页面实现和
`gui/panels/remote_panel.py` 会直接依赖专用 Qt 适配器或 `services`；主窗口也
负责组装存储、执行与关闭服务。AppManager、FileExplorer、Logcat、Performance、Media 的实际页面和
协作者位于各自的 `gui/features/` 功能包，旧 `gui/dialogs` 模块保留兼容入口；页面由 Workspace
作为 QWidget 承载，不代表独立窗口边界。首页与工作区容器分别在 `gui/pages/home.py` 和
`workspace_containers.py`，旧 `fluent_pages` 静态导出相同类对象。应用解析、查询、写动作和归档事务在
`services/apps/`，由现有 Qt worker 注入执行/取消及同步通知，worker保留线程、用户准入和翻译。
文件四种读写事务在`services/file_operations.py`，复用原命令/字节协议与注入执行器；Qt worker
只适配信号和取消，TransferWorker继续拥有原长进程生命周期。新事务服务不反向导入worker或GUI。
应用与文件页面直接导入 `gui/workers/` 的两个实现；旧 models worker 路径
通过同模块别名兼容。应用和文件 worker 不导入 models/controllers/qfluentwidgets 或其它 GUI 模块，仍依赖
PySide6、执行基础设施及业务服务；gui/workers 和 gui/adapters 包根不聚合叶子。
连续发现的 `_ScanThread` 与载荷位于 `gui/workers/device_discovery.py`，依赖执行基础设施，
不导入其它 GUI 模块；MainFrame 保留实例生命周期与同对象旧导出。媒体 Controller 按截图、录屏和诊断
归入 `controllers/media/`，旧 `_media` 保留组合入口，模型与执行资源归属不变。
`core` 的 `log_service.py` 和 `tasks/qt_supervisor.py` 显式叶子直接导入 Qt；`core` 与 `core.tasks`
包根和纯取消/监督契约不导入 Qt。设置层错误日志经
`set_error_sink` 注入。`CommandRunner`/`ProcessRunner` 位于 `core/exec.py`，`core` 不反向依赖
`models`。

模块定位及测试入口见 [MODULE_MAP](MODULE_MAP.md)，会话与资源归属见
[ARCHITECTURE](ARCHITECTURE.md)。MobilePerf 内核在独立子进程中维护自己的 ADB 执行边界。

## 原生计算依赖

[Cargo 工作区](../../native/Cargo.toml)通过 [Cargo.lock](../../native/Cargo.lock) 固定依赖。
`adblab-core` 用 chrono 校验日历日期，不读取本机时区。`adblab-native` 通过 PyO3
导出 CPython 3.11 起的稳定 ABI 模块。构建工具版本见
[pyproject.toml](../../native/crates/adblab-python/pyproject.toml)，许可见
[第三方说明](../../THIRD_PARTY_NOTICES.md#rust-计算模块)。Python 侧只有
[适配器](../../core/native_backend.py)加载扩展，类型边界见[接口声明](../../typings/_adblab_native.pyi)。
API 16 在[应用清单与连续采样](../architecture/adr/0016-native-application-sampling.md)基础上增加
[设备清单、概览、应用回执和流量基线](../architecture/adr/0017-native-adb-replies.md)，沿用现有依赖与锁文件。
独立 scrcpy 桥接入口只依赖设备传输协议，不引入原生计算模块。
原有文本计算复用[固定字符表](../../scripts/generate_directory_unicode.py)。目录、日志折叠及任务字面匹配以 Python 3.11 生成的数据为准，不依赖目标系统的 Unicode 版本。仅生成工具读取同版 CPython 正则等价类。安装、源码构建标识和四个目标的校验见[Rust 计算扩展](../guides/BUILD_AND_RUN.md#rust-计算扩展)。

## 第三方 Python 依赖

依赖清单按 `requirements.txt`（运行）、`requirements-build.txt`（构建）、
`requirements-dev.txt`（开发）逐层包含；直接依赖版本以这些文件为准，活动传递依赖由
`constraints.txt` 固定。约束快照的环境范围和更新方式见 [构建指南](../guides/BUILD_AND_RUN.md#安装)。

| 依赖 | 实际用途 | 证据/备注 |
| --- | --- | --- |
| PySide6 / Addons / Essentials / shiboken6 | GUI、线程、信号槽、Qt 对象有效性检查及 QtNetwork 异步 HTTPS | `requirements.txt`、`gui/`、`models/adb_model.py`、`core/log_service.py`、`gui/adapters/app_update.py` |
| PyYAML | DeviceStore YAML | `models/device_store.py` |
| Segno | 内存生成无线 ADB 配对 PNG；固定整数模块尺寸与白色静区，不读写二维码文件 | `services/adb_pairing.py`；版本见运行依赖与约束，BSD-3-Clause 原文随包收集 |
| Pillow | Fluent 的 full 选项引入，参与下拉材质图像处理 | 运行清单引入约束，升级后复核材质、背景图与文件预览 |
| NumPy | 为 Qt Charts 批量提供连续的双精度坐标 | 复用 Fluent 的 full 依赖，缺少时仍能逐点绘制 |
| virtualenv、python-discovery、filelock | pre-commit 的开发环境依赖 | 三者需配套解析，运行清单不会因约束而自动安装它们 |
| PyInstaller、setuptools | 本地/CI 打包 | `requirements-build.txt`、`ADBLab.spec`、workflow |
| psutil | TCP 端口占用查找、进程终止，以及 PID/创建时间组成的进程身份核验 | `core/process_utils.py`、`core/native_process.py`、`core/owned_process.py` |
| PySide6.QtPdf | [PDF 当前页解码](../../gui/features/file_explorer/preview_tasks.py) | 随已锁定的 PySide6 Addons 提供。按需导入，缺失时提示用户。许可与制品检查见[第三方说明](../../THIRD_PARTY_NOTICES.md#qt-pdf) |
| PySide6-Fluent-Widgets (qfluentwidgets) | 窗口、导航、控件、主题和消息 | `requirements.txt`、`gui/`；许可记录见 [THIRD_PARTY_NOTICES](../../THIRD_PARTY_NOTICES.md) |
| PySideSix-Frameless-Window (qframelesswindow) | 项目直接使用的无边框对话框 | `requirements.txt`、`gui/dialogs/fluent_dialog.py`；显式声明，避免依赖 Fluent 的传递安装行为 |
| XlsxWriter 移植副本 | MobilePerf CSV 转 XLSX，工作簿可指定折线图类以接收 [Rust 生成的缓存](DATA_FLOW.md#excel-汇总报告) | [工作簿](../../mobileperf/extlib/xlsxwriter/workbook.py)、[适配](../../mobileperf/android/excel_stream.py) |

更新检查匿名读取 GitHub 公共 Releases API，仓库与 URL 统一来自 `utils/app_metadata.py`；
复用现有 PySide6.QtNetwork 和平台 TLS 后端，不引入独立 HTTP 依赖或客户端令牌。
用户流程见 [BUSINESS_FLOW](BUSINESS_FLOW.md#11-应用更新检查)。

### Fluent 运行时来源边界

- 运行时以 `requirements.txt` 固定的 `PySide6-Fluent-Widgets` 为唯一组件来源，生产代码
  直接 `import qfluentwidgets`；`ADBLab.spec` 也从已安装包收集其子模块。
- Git 不跟踪 `reference/` 上游副本；用户要求拉取时可保留官方 PySide6 分支的本地参考，不能成为运行或打包
  依赖。截图浏览直接引用已安装的 `HorizontalFlipView`、`HorizontalPipsPager` 与 `CommandBar`，示例归属见
  [THIRD_PARTY_NOTICES](../../THIRD_PARTY_NOTICES.md)。查询实际 API 时，先用项目解释器的 `importlib.util.find_spec()` 定位当前 `qfluentwidgets`
  安装路径，再按需查看上游
  [PySide6 分支](https://github.com/zhiyiYo/PyQt-Fluent-Widgets/tree/PySide6)的单个文件。
- 上游仓库默认分支是 PyQt5 变体，不能作为本项目 API 依据。历史 Gallery 页面改写及许可归属记录
  在根目录 `THIRD_PARTY_NOTICES.md`；该记录不构成运行时依赖。

`services` 不导入 GUI、Qt、controllers 或 models。设备服务不依赖 `services.remote`。
iOS 应用查询与镜像共用 `services/devices/ios_usbmux.py` 和 `ios_developer.py`，旧
`services.remote.ios_native.usbmux` 保留同一模块的兼容入口。镜像专用的 HID、WDA 启动和触控仍在
`services/remote/ios_native/`。分层与直接调用 subprocess 的静态检查见
[架构约束测试](../../tests/test_architecture_contracts.py)。

## 外部系统与工具依赖

| 外部依赖 | 用途 | 解析/调用位置 | 缺失行为 |
| --- | --- | --- | --- |
| ADB | Android 设备操作 | `utils/adb_resolver.py` 解析或固定客户端，`services/adb_clients.py` 识别版本，CommandRunner/MobilePerf 执行；平台顺序、缓存与模式见 [ADB_FAST](../guides/ADB_FAST.md#客户端选择与执行模式) | 操作失败，由设置页提示未找到客户端，不阻止窗口启动；支持内置包的平台自检文件、权限和版本命令 |
| scrcpy | Android 投屏和视频流 | `services/remote/scrcpy_service.py`、`utils/tool_manifest.py` | Remote 启动失败；工具准备和平台范围见 [构建指南](../guides/BUILD_AND_RUN.md#linux-本地开发) |
| idevice_id、idevicepair、ideviceinfo | Apple USB 发现、信任与属性 | `services/devices/ios_discovery.py` | 区分无法枚举、未信任和属性缺失，Android 发现独立运行 |
| idevicesyslog、ideviceinstaller | iOS 日志与应用列表 | `gui/features/logcat/ios_worker.py`、`services/devices/ios_apps.py` | 缺少应用列表工具时仍可手动输入进程名 |
| idevicesyslog archive、idevicecrashreport | 最近 10 分钟系统日志归档、保留原件的崩溃报告 | `services/logs/devices.py` | [工具条件与失败处理](../guides/IOS_USB_MIRROR.md#导出设备报告) |
| Apple 开发服务、USBMux / WDA | 可选的输入和前台应用查询 | `services/devices/ios_developer.py`、`ios_usbmux.py` | 触控方式视设备与主机可用能力而定 |
| macOS 的 security、plutil 和 Xcode | 已登记 WDA 的冷启动 | [WDA 运行器](../../services/remote/ios_native/wda_runner.py) | 系统工具仅向应用返回描述文件过期日期。已过期时提示重新签名，日期未知时交给 Xcode 校验。已运行的专用 WDA 和 Windows 无需此检查 |
| macOS CoreMediaIO / AVFoundation，Windows 镜像驱动及 iPhoneMirror.Core.dll | 有线画面 | [iOS 使用指南](../guides/IOS_USB_MIRROR.md) | 缺少采集条件会影响镜像，日志不依赖采集驱动 |
| Android device | 命令执行和数据源 | 各 ADB model | 返回 device not found/offline 等错误 |
| AAPT2 / aapt | 本地 APK 元数据解析 | `utils/apk_tools.py`、`models/adb_app.py`；内置平台与兼容选择见 [APK 解析工具](../guides/BUILD_AND_RUN.md#apk-解析工具) | 返回工具缺失或解析失败，不影响其他设备功能 |
| Java + `resources/chkbugreport-0.5-215.jar` | bugreport 转换 | `models/adb_testing.py` | 转换失败，但原始 bugreport 可能仍存在 |
| Android `app_process` + `resources/app-icon-helper.jar` | 在设备端批量读取应用名称、版本或图标 | `services/app_metadata.py`、`services/app_icons.py`、`tools/app_icons/Main.java` | 图标保留占位；元数据仅在明确不支持时执行有限兼容查询；主机正常运行不依赖 Java/Android SDK，重新生成 helper 的要求见 [BUILD_AND_RUN](../guides/BUILD_AND_RUN.md#应用图标读取工具) |
| Perfetto 网站 | 手动打开性能分析页面 | `PerformancePage.open_perfetto()` | 只影响跳转，不影响采集 |
| GitHub 公共 Releases API | 用户触发的应用更新检查 | `services/app_update.py`、`gui/adapters/app_update.py` | 检查报告网络或服务错误，不影响已有设备功能 |
| GitHub Actions/API | 构建、制品、Release、清理 | `.github/workflows/` | 影响 CI/CD |

## 外部边界与命令接口

ADBLab 不提供 HTTP/REST/WebSocket/RPC 服务。桌面 GUI 由 `main.py` 启动。
`main.py --self-check packaging` 检查依赖、资源及运行时工具，
`main.py --self-check gui` 启动最小窗口检查 Qt 显示后端和事件循环。
`--mobileperf-worker --config <path>` 运行性能采集子进程。单独使用 `--mobileperf-worker --self-check-report`
在临时目录离线验证报告写入器及图表数据，见[制品检查](../guides/BUILD_AND_RUN.md#rust-计算扩展)。
`--startup-splash <server_name>`
运行启动画面子进程，通过 `QLocalServer`/`QLocalSocket` 与主进程通信。
`--ios-mirror-worker` 进入 `gui.workers.ios_mirror_preview.run_worker()`，与主窗口通过标准流交换控制和状态。
在 macOS 上，打包检查通过同一子进程入口追加 `--self-check`，仅创建并验证画面回调对象，
无需设备或输入。源码和冻结程序均要求在限时内收到就绪消息和成功退出码。
打包自检不验证手机信任、驱动、采集授权或 WDA 是否可用。
Windows 冻结程序需要隔离原生工具环境时，由 `core/native_process.py` 调用 `--adblab-native-launch`。
这些进程入口的归属见[启动与组合根](ARCHITECTURE.md#启动与组合根)。

主应用有两条出站 HTTPS 流，均复用 QtNetwork 与平台 TLS 后端且不携带令牌：应用更新检查匿名
读取 `utils/app_metadata.py` 中的 GitHub 公共 Releases API；Windows 安装版用户显式下载安装包时，
仅访问更新检查返回的 GitHub Releases 资产下载地址（`/releases/download/...`）及允许的
`release-assets.githubusercontent.com` 重定向，下载大小和 SHA-256 在交接前再次校验。About 的 GitHub 链接和 Perfetto 链接仍只交给系统浏览器打开。

### ADB 命令接口地图

ADB 是项目实际最重要的外部操作 API。参数通常以数组传给 subprocess，设备 shell 内的复合命令由
service/model 构造。

`CommandRunner` 的受支持短命令可经 `AdbRuntime` 直连默认本机 ADB 服务，命令和失败结果仍通过
现有执行接口交付；自定义 Shell、特殊参数、传输和长期进程保留原生边界。自动选择、取消、
恢复及不重放规则由 [ADB_FAST](../guides/ADB_FAST.md#应用内自动选择) 维护。

| 能力组 | 主要入口 | 典型外部接口 | 输入 | 输出 | 校验/保护 |
| --- | --- | --- | --- | --- | --- |
| 设备发现/连接 | `_ScanThread`、`ADBDevice`、`ADBNetworkMixin` | `adb devices/connect/disconnect/reboot` | device/target | 文本、设备列表 | connect target 由 UI/Controller 校验 IPv4/IPv6+port；既有网络 mixin 的 pair 入口保留兼容 |
| 无线配对 | `services/adb_pairing.py`、`QtAdbPairing` | `adb mdns check/services`、`pair`、`connect`、`devices`、目标 `getprop persist.adb.wifi.guid` | 配对地址、临时口令、精确服务名/GUID | 固定状态与原因、已验证连接地址 | 会话固定客户端与环境；口令仅经 stdin；配对成功不能代替在线身份确认；不向通用连接校验器开放任意服务名 |
| 设备属性 | `ADBDevice.get_device_overview_info` | `getprop`、`dumpsys`、`wm` | device | 概览属性字典 | 分段解析、指标单位规范化；查询失败回退基础属性 |
| 应用生命周期 | `ADBApp`、`ADBSystemMixin` | `pm`、`am`、`monkey` | package/APK/action | CommandResult | 校验以各入口实现为准，不能将单一路径的保护推广到全部 model 接口 |
| 输入控制 | `ADBAdvanced`、`ADBApp`、`ADBBridge` | `input tap/swipe/text/keyevent` | 坐标、文本、key code | 命令结果或写入状态 | Remote 优先已验证直连；原生兼容持久 shell 的成功写入不等于设备执行确认；文本在 ADBApp 中 quote 后执行短命令 |
| 文件与传输 | File Explorer/model | `shell ls/cp/mv/rm/chmod`、`push/pull` | 设备/本地路径 | 列表/文件/状态 | 安全文件名、shell quote；删除校验目标并排除 `..` |
| 网络/端口 | `ADBNetworkMixin`、Controller file mixin | `forward/reverse/tcpip/pair` | host/device port | CommandResult | forward/reverse 的 TCP 端口在 Controller 校验；tcpip/pair 的端口在 model 校验；直接调用 forward/reverse model 不重复校验 |
| 日志与诊断 | `ADBTesting`、LiveLogcat | `logcat`、`bugreport`、ANR pull | package/path | 流、文件、目录 | ZIP 安全解压；部分诊断包名和 dumpsys 服务名经 `utils/adb_values.py` 规范化，LiveLogcat 另有包/PID 过滤边界 |
| 截图/录屏 | `ADBTesting`、`ADBAdvanced` | `exec-out screencap`、`screenrecord`、`pull` | device/path/time/batch_id | PNG/MP4 | 截图在工作线程完整解码 PNG，未取消才原子发布；仅客户端明确不支持 `exec-out` 时兼容回退。录屏启动前校验时长/码率/成对宽高，pull 与远端 cleanup 分离报告，结果携带 `batch_id` |
| 性能采集 | MobilePerf monitor | `top`、`dumpsys meminfo`、SurfaceFlinger、`/proc` | package/device/interval | CSV 采样 | 独立参数/配置解析及 ADB 执行边界，不能假设经过主应用 Controller |
| Shell、Intent 与 Android 设置 | SystemPanel、`ADBAdvanced`、`ADBSystemMixin` | `adb shell ...`、`am start/broadcast`、`settings` | 用户命令或字段 | CommandResult | 自定义 Shell 按用户命令执行；结构化 Intent 的组件/URI/字符串 extras 及设置 namespace/key/value 使用 `shlex.quote` 保持参数边界 |
| Monkey | `ADBTesting`、MobilePerf `Monkey` | `monkey`、`/proc/<pid>/stat`、精确 `kill`；普通测试的应用恢复另用 `am force-stop` | package/events/throttle/flags | 批次结果或采集状态 | 前台探测 fail-closed；`MonkeyProcessLease` 按本次 PID/starttime 确认停止，不按进程名清理外部任务，未确认则保留清理义务 |

### scrcpy 进程接口

`services/remote/scrcpy_args.py` 将 `ScrcpyConfig` 转为参数数组，`ScrcpyService.build_launch_plan()`
检查版本、执行 ADB 预检，并在预检成功时探测编码器。`start_plan()` 再通过 `ProcessRunner.start()`
启动镜像进程。POSIX stdout 通过
私有 PTY 避免子进程缓冲就绪行；Windows stdout 及各平台 stderr 保留 PIPE，均由原 reader
排空，进程归属不变。页面依据当前进程的 Texture 或无窗口录制的 Recording started 识别就绪，
不能用进程存活代替画面就绪；FPS 更新状态，错误与开发诊断统一脱敏。
输出 reader 使用启动计划冻结的设备与工具路径进行脱敏，保留已知路径后的上传统计和错误说明；
scrcpy 的警告、错误和 `Aborted` 进入应用诊断，普通输出保持 DEBUG，不逐行触发 Remote 操作提示。
启动诊断只记录后端和版本，便于区分能力探测通过与本次实际选择的执行路径。
非空 `SCRCPY_PATH` 显式覆盖路径；默认 Windows/Linux x86_64 与 macOS x86_64/arm64 使用内置可执行文件，
环境工具按 PATH/macOS Homebrew 策略发现，详见 [构建与运行](../guides/BUILD_AND_RUN.md#配置)；没有网络服务端暴露。
满足 scrcpy 4.1、已验证快速设备、专用入口与服务端文件可用等条件的 direct 计划，才由
`start_plan()` 通过子进程 `ADB` 指向随包独立 CLI；其他计划保留选定的原生 ADB。专用协议、
会话归属及失败不重放边界见 [ADB_FAST](../guides/ADB_FAST.md#remote-投屏与输入)。
CLI 仅依赖 Python 标准库，构建复用现有 PyInstaller，不新增生产依赖。

### 执行边界约束

参数 quote、外部 ZIP 和受控进程的协作规则见 [AGENTS.md](../../AGENTS.md)；当前执行器与
停止语义见 [ARCHITECTURE](ARCHITECTURE.md#协调与执行边界)。

MobilePerf 的有限超时同步 shell 由单次运行拥有的 `MobilePerfAdbExecutor` 复用核心双后端，保留
采样所需的原始双流和文本转换；异步调用、文件传输、合并输出和无限等待仍使用原生
Popen/ADB（参数数组、`shell=False`）。worker 内的异步客户端另经 `core/owned_process.py`
登记本次进程归属，不能把停止 worker 等同于停止共享 ADB Server。显式服务器启动的 5037
端口清理由 `core.process_utils` 负责；
`get_adb_path()` 的最终回退走 `utils.adb_resolver`。进程环境与收尾准入见
[ADB_FAST](../guides/ADB_FAST.md#mobileperf-采集进程)。
未闭环的执行、平台与许可问题只在 [RISKS_AND_DEBT](RISKS_AND_DEBT.md) 维护。
