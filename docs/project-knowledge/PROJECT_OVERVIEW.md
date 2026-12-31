---
status: current
last_verified: 2026-12-31
related: [glossary.md, ARCHITECTURE.md, BUSINESS_FLOW.md, RISKS_AND_DEBT.md]
---

# 项目概览

## 项目目标

ADBLab 是面向 Android 设备调试、应用测试和性能诊断的 PySide6 桌面工具。它把 ADB、scrcpy、
logcat、dumpsys、Monkey 和移植版 MobilePerf 组织成图形化工作台。macOS 和 Windows 还支持 USB 连接的
iPhone 和 iPad，提供设备发现、投屏和实时日志。主入口为
`main.py::_run_gui()`；版本只以 `utils/app_metadata.py::APP_VERSION` 为准。

## 主要业务能力

1. 设备发现与连接：轮询 `adb devices`，连接/断开 TCP 设备，缓存设备属性；仅 IP 连接历史及其元数据
   跨会话保存，范围见 [DATA_FLOW](DATA_FLOW.md#设备发现与元数据流)。全局设备栏管理操作目标，
   固定设备功能使用独立会话。连接面板提供扫码、配对码和 IP 三个入口；配对、续连及取消边界
   见 [无线连接流程](BUSINESS_FLOW.md#2-连接设备与读取信息)。
2. 应用管理：安装、卸载、启停、清数据、权限操作、备份/恢复、批量安装、当前前台应用检测、
   APK 信息解析和设备端原生应用图标。
3. 测试与诊断：Monkey、截图、录屏、logcat、bugreport、ANR、进程/电池/系统信息。
4. 文件操作：浏览设备文件、上传/下载、编辑、复制/移动/删除、权限修改、APK 安装和脚本执行。
5. 设备列表内逐台启动投屏。Android 使用 scrcpy，iOS 使用平台采集服务。iOS 日志支持按进程筛选与导出，
   各项依赖见 [iOS 使用指南](../guides/IOS_USB_MIRROR.md)。
6. MobilePerf：在隔离子进程中采集 CPU、内存、流量、FPS、FD、线程数和可选 Monkey，输出
   CSV/XLSX 与设备信息，采集结束后展示静态结果图表。
7. 界面与环境设置：主题、云母效果、字体、显示缩放、窗口适配与多语言，支持查看 ADB 自动适配状态、固定本地 ADB 客户端，
   并选择本次运行的执行模式（自动/手动快速/手动原生）；具体生效时机见 [BUILD_AND_RUN](../guides/BUILD_AND_RUN.md#启动)
   与 [ADB_FAST](../guides/ADB_FAST.md)。
8. 任务中心按日期排列本次操作、投屏和实时日志等持续会话，以及已归档的 Monkey 和性能测试。
   展开卡片可查看逐台结果、正文与附件。失败提示可定位到对应卡片。
   归档报告和命名方案支持跨重启回填参数，载入后由用户决定何时开始测试。
   应用诊断可在设置页导出。详见[操作结果指南](../guides/OPERATION_RESULTS.md)。

当前主界面是 qfluentwidgets `FluentWindow` 工作台；长期功能内嵌，纯消息在窗口内提示，
输入与系统文件选择保留瞬态交互。完整页面路由与设备选择规则见
[BUSINESS_FLOW](BUSINESS_FLOW.md#workspace-路由目录)，组件与会话边界见 [ARCHITECTURE](ARCHITECTURE.md)。

## 应用类型与边界

- 类型：Qt 桌面应用；MobilePerf、scrcpy、logcat、Monkey 等长任务会派生受控外部进程或线程。
- 对外接口：没有面向外部调用方的 Web/HTTP API 或消息队列消费者。启动显示子进程使用
  `QLocalServer`/`QLocalSocket` 进行本机 IPC，ADB/scrcpy 另有本地协议与子进程边界，见
  [ARCHITECTURE](ARCHITECTURE.md#启动与组合根) 和 [DEPENDENCY_MAP](DEPENDENCY_MAP.md#外部边界与命令接口)。
- 数据库：没有关系型/文档数据库和 ORM；持久化使用 JSON、YAML 与结果文件。
- 主要外部边界：Android ADB server/device、scrcpy、Apple USB 服务、libimobiledevice、APK 解析工具 AAPT2/aapt、Java/JAR、Perfetto 网站（浏览器打开）、本地文件系统，以及两条匿名 HTTPS 只读流：应用更新检查访问 GitHub 公共 Releases API；Windows 安装版在用户显式下载安装包时访问 Releases 资产下载地址（/releases/download/...）和允许的 release-assets 重定向。
- 主要平台：Windows 是主支持目标；Windows/Linux x64 与 macOS x64/arm64 发行包随当前平台工具清单
  提供 ADB/scrcpy。macOS 使用 onedir `.app`，工具准备与兼容发现规则见构建指南。
  仓库没有各桌面系统版本的完整兼容矩阵；完整功能状态仍待目标环境实机确认。

## 技术栈

| 类别 | 技术 | 证据 |
| --- | --- | --- |
| 语言 | Python 负责应用和业务流程，必需的 Rust API 16 扩展管理目录快照、日志记录和搜索，解析设备清单、概览、应用回执、应用清单、焦点、APK 与权限、进程表，计算流量基线、跨轮采样、帧时间、性能曲线及 Excel 数据，设备端应用元数据和图标 helper 使用 Java | [计算边界](ARCHITECTURE.md#原生计算边界)、[Cargo 工作区](../../native/Cargo.toml)、`tools/app_icons/Main.java` |
| GUI | PySide6 提供 Qt 组件与线程模型；通用控件、导航和主题使用 PySide6-Fluent-Widgets | `requirements.txt`、`gui/`、`models/adb_model.py` |
| 配置与构建 | 运行配置使用 JSON 和 PyYAML，工具与构建还使用 TOML、PowerShell 和 Bash | `core/settings_manager.py`、`models/device_store.py`、`pyproject.toml`、`.github/workflows/Build-exe.yaml` |
| 外部命令 | ADB、scrcpy、libimobiledevice、AAPT2/aapt、Java | `core/exec.py`、`core/adb_bridge.py`、`utils/apk_tools.py`、`services/remote/`、`models/adb_testing.py` |
| 性能采集 | 移植版 MobilePerf、CSV、内置 XlsxWriter 与可选流式编码 | `services/mobileperf_runner.py`、[Excel 汇总报告](DATA_FLOW.md#excel-汇总报告) |
| 测试与静态检查 | pytest、Ruff、Pyright，另用 `cargo test`、rustfmt 和 Clippy 验证扩展 | `requirements-dev.txt`、`ruff.toml`、`pyproject.toml`、`tests/`、[对照验证](../guides/TESTING_GUIDE.md#计算后端与性能对照) |
| 打包/发布 | PyInstaller、GitHub Actions、GitHub Release | `requirements-build.txt`、`ADBLab.spec`、`.github/workflows/Build-exe.yaml` |

## 运行环境入口

Python 与平台支持、环境安装和打包方法见 [BUILD_AND_RUN](../guides/BUILD_AND_RUN.md)。
配置与结果进入平台用户目录；资源定位和 onefile 工具缓存见 [DATA_FLOW](DATA_FLOW.md#文件型存储)。

当前页面和设备选择规则见 [BUSINESS_FLOW](BUSINESS_FLOW.md)，未闭环事项见
[RISKS_AND_DEBT](RISKS_AND_DEBT.md)。
