# ADBLab

ADBLab 是一款基于 Python 3.11、PySide6 和 PySide6-Fluent-Widgets 的 Android
设备管理、自动化测试与性能诊断桌面应用，主要面向 Windows。项目将 ADB、scrcpy、
logcat、dumpsys、Monkey、文件管理和性能采集能力整合到统一界面，并对长任务、外部进程、
配置写入和窗口关闭进行集中管理。macOS 和 Windows 也支持 USB 连接的 iPhone、iPad
识别、投屏与实时日志，具体条件见 [iOS 使用指南](docs/guides/IOS_USB_MIRROR.md)。

应用版本以 [`utils/app_metadata.py`](utils/app_metadata.py) 为唯一来源。

![项目预览](resources/PreView.gif)

## 界面与功能

主窗口左侧直接选择具体功能，页面内不再重复展示功能页签，主要工具在窗口内运行：

- **设备列表 / 文件管理**：在设备卡上勾选目标、启动或停止投屏，或打开设备工具。顶部「Android 投屏设置」可展开调整画质、帧率和录制选项。
- **应用管理 / 应用与诊断 / 截图与屏幕**：应用管理显示单设备应用列表；应用与诊断集中包管理、APK 工具、文本输入、Monkey 和报告；截图与屏幕提供截图、录屏和截图浏览。
- **系统工具 / 实时日志 / 性能采集** 支持 Android Logcat 和 USB 连接的 iPhone、iPad 系统日志。应用与等级决定显示范围，关键词高亮并定位命中，保留上下文。导出范围见[保存与设备日志](docs/guides/LOG_EXPORT.md)，iOS 连接条件见[使用指南](docs/guides/IOS_USB_MIRROR.md#读取实时日志)。
- **操作结果**在任务中心按日期排列。展开卡片即可查看状态、正文、附件及归档的 Monkey 和性能测试结果。失败提示可直接定位到对应卡片。设置页提供应用诊断导出。
- **设置**：界面语言、主题、字体、显示缩放、窗口、路径、日志、设备扫描配置及 ADB 执行环境维护；About 信息也位于设置页。

连接、断开和刷新入口位于设备列表；业务页设备栏按功能选择单台或多台目标。文件管理、应用列表
和实时日志按设备维护会话；性能采集支持多设备并行。Monkey 与性能采集支持参数方案及跨重启
归档，回填参数后由用户明确启动。页面入口和会话关闭方式见
[业务流程](docs/project-knowledge/BUSINESS_FLOW.md#workspace-路由目录)，语言、字体与显示缩放的
生效时机见 [运行指南](docs/guides/BUILD_AND_RUN.md#启动)。

主要能力包括：

- USB 与 TCP/IP 设备发现、连接、断开、重启和设备信息读取。
- 应用安装、卸载、启停、清理、备份恢复、权限与包信息管理。
- Monkey、Bugreport、ANR、meminfo、gfxinfo、wakelock、netstats 等测试与诊断。
- 设备文件浏览、搜索、推送、拉取、重命名、删除、预览和脚本执行。
- 基于 scrcpy 的投屏、录制、编码参数和 ADB 按键/手势控制。
- 隔离子进程运行的 MobilePerf 采集与报告生成。

## 快速启动

源码版先按[原生构建指南](docs/guides/BUILD_AND_RUN.md#rust-计算扩展)准备工具链。已有匹配的 wheel 和清单可直接安装，发行包用户无需准备编译环境。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip install maturin==1.17.3
.\.venv\Scripts\python.exe scripts/build_native.py --build --install --verify
if ($LASTEXITCODE) { throw "Native extension setup failed" }
.\.venv\Scripts\python.exe main.py
```

依赖按用途分层：

- `requirements.txt`：运行依赖。
- `requirements-build.txt`：运行依赖和 PyInstaller。
- `requirements-dev.txt`：构建、测试、Lint、类型检查和 pre-commit 工具。

开发时直接调用 `.venv\Scripts\python.exe`，避免把依赖安装到系统 Python。
新检出的仓库不包含 `runtime-tools/`；首次使用设备功能前，Windows/Linux x64 与 macOS x64/arm64 需按
[平台启动说明](docs/guides/BUILD_AND_RUN.md#启动)准备 ADB/scrcpy 工具；scrcpy 专用 helper
供快速投屏与打包自检使用，未构建时源码投屏采用原生兼容模式。
上述平台的发行包内置 Android 所需的 ADB/scrcpy，macOS 使用 onedir `.app`。iOS 各项功能的主机依赖需另行准备。

切换分支后用当前项目解释器运行 `python scripts/build_native.py --verify`，检查扩展接口和源码是否匹配。PyCharm 应选择同一 `.venv`。

## 项目结构

| 路径 | 职责 |
| --- | --- |
| `main.py` | GUI、打包自检和 MobilePerf worker 入口 |
| `gui/` | 页面、工作区宿主、主题、Qt 控件、适配器及 worker |
| `controllers/` | 信号路由与用例协调 |
| `models/` | ADB 模型、设备存储及原 worker 兼容入口 |
| `services/` | 应用用例、业务操作状态、文件、Remote、MobilePerf 等服务 |
| `core/` | 命令、进程、设置、日志和任务资源监督基础设施 |
| `native/` | [Rust 计算内核与 PyO3 绑定](docs/project-knowledge/ARCHITECTURE.md#原生计算边界)，负责进程采样、包信息与权限、性能曲线、Excel 数据编码、目录快照、Android 和 iOS 日志解析、筛选及任务正文查找 |
| `mobileperf/` | 随项目移植的 MobilePerf 内核 |
| `resources/` | 运行所需配置、图标及辅助工具 |
| `tests/` | 单元、UI、集成及生命周期回归测试 |
| `docs/` | 当前知识、架构决策、指南与历史归档 |

模块职责、完整业务路由和依赖方向不在本页重复维护，请从
[`docs/README.md`](docs/README.md) 进入项目知识库。

## 开发约束

协作、修改、清理和授权边界统一维护在 [`AGENTS.md`](AGENTS.md)，
各类约束的索引见 [`docs/README.md`](docs/README.md#按任务查阅)。实现契约见
[`ARCHITECTURE.md`](docs/project-knowledge/ARCHITECTURE.md) 和
[`DEPENDENCY_MAP.md`](docs/project-knowledge/DEPENDENCY_MAP.md)。

## 测试与打包

先运行直接相关测试，再按调用链扩大范围。测试分层、完整门禁和 Qt 平台设置统一维护在
[`TESTING_GUIDE.md`](docs/guides/TESTING_GUIDE.md)。构建和 PyInstaller 流程见
[`BUILD_AND_RUN.md`](docs/guides/BUILD_AND_RUN.md)。

## 第三方代码与许可

项目运行时依赖 PySide6-Fluent-Widgets，并包含经适配的 MobilePerf、XlsxWriter 及平台工具。
来源、修改边界和许可要求见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) 及各组件随附的
许可文件。对外分发前必须完成相应许可核验。

Copyright (c) 2026 Frankie Hu
