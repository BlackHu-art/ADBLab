# 构建与运行

本页只记录当前可执行的安装、运行、检查和构建方式。所有命令默认在项目根目录执行。

## 环境要求

| 项目 | 要求/状态 | 依据 |
| --- | --- | --- |
| Python | 3.11 为 README 与 CI 标准版本 | `README.md`、`Build-exe.yaml` |
| 语法兼容目标 | 静态检查与格式配置目标为 Python 3.10 | `ruff.toml`、`pyproject.toml` |
| 主平台 | Windows；精确版本兼容矩阵待确认 | README；Windows 内置 adb/scrcpy；CI 未覆盖 OS 版本矩阵 |
| GUI | PySide6；精确版本见依赖清单 | `requirements.txt` |
| ADB/scrcpy | Windows/Linux x86_64、macOS x86_64/arm64 提供内置工具；其他架构使用环境工具，具体顺序见下文配置 | `utils/adb_resolver.py`、`services/remote/scrcpy_service.py` |
| APK 解析与可选工具 | Windows/Linux x64 内置 AAPT2，其他平台兼容 PATH 中的 aapt/aapt2，macOS 也识别已有 SDK。Java 用于 chkbugreport JAR | [APK 解析工具](#apk-解析工具)、`models/adb_testing.py` |

## 安装

仓库内开发环境统一命名为 `.venv`。在 Windows PowerShell 中创建环境并安装完整开发工具链：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

依赖按用途逐层包含：

- `requirements.txt`：PySide6、PyYAML、psutil 等应用运行依赖。
- `requirements-build.txt`：包含运行依赖，并增加 PyInstaller。
- `requirements-dev.txt`：包含构建依赖，并增加 pytest、Ruff、coverage、pytest-cov、
  pytest-xdist、pre-commit 和 pyright。
- `constraints.txt`：由 `requirements.txt` 引入，基于 Python 3.11 / Windows 的既有活动依赖
  闭包维护，包括构建 hooks 和开发工具的传递依赖；它只约束版本，不改变三个安装入口的范围。
  Qt 的四个绑定包按运行清单统一固定，以包含 macOS 辅助功能表格缓存的上游修复；对应平台
  验收以实际测试与构建记录为准，不将旧环境验证泛化到升级版本。
  更新依赖时同步更新约束并验证对应安装入口、`pip check` 与受影响测试。该快照不包含制品哈希，
  仅为 Intel Mac 额外约束 PyObjC，未锁定所有平台的完整依赖。

Fluent Widgets 使用同版本的 `[full]` 依赖，提供覆盖导航菜单的 Acrylic 模糊能力；NumPy、
SciPy、Pillow 与 ColorThief 的版本由 `constraints.txt` 固定。安装基础包时上游仍可导入，
但覆盖菜单会退回实色。补齐依赖后须重新启动应用，模块导入时缓存的能力状态才会更新。

只运行源码时可以改装 `requirements.txt`；执行本地打包时安装 `requirements-build.txt`。开发、
测试和提交前检查统一安装 `requirements-dev.txt`。项目没有根级 `setup.py`/`setup.cfg`、
Poetry、PDM 或 npm 构建入口。

虚拟环境提示：若 venv 由 `uv venv`（未加 `--seed`）等工具创建，环境内可能没有 pip 模块，
PyCharm 等 IDE 执行 `pip install -r requirements.txt` 时会报 `No module named pip`。此时运行
`.venv\Scripts\python.exe -m ensurepip --upgrade` 补种 pip 即可。

### 可选 Rust 计算扩展

按上面的 Python 依赖即可运行。要启用[原生计算](../project-knowledge/ARCHITECTURE.md#可选原生计算边界)，请在项目根目录为
**当前 PyCharm 解释器**单独安装本地扩展。构建使用 Rust 2024 edition，工作区声明最低
Rust 1.85，本次构建使用 1.91.1。需要与解释器架构匹配的链接工具。Mac 使用 Xcode
Command Line Tools，Windows x64 使用 MSVC C++ 工具和 Windows SDK。
构建环境参考 [Rust 官方安装说明](https://rust-lang.github.io/rustup/installation/other.html)、
[maturin 配置](https://www.maturin.rs/config.html)和 [PyO3 构建说明](https://pyo3.rs/main/building-and-distribution.html)。
运行已含扩展的应用不需要本机 Rust 工具链。

macOS 在 Apple Silicon 和 Intel 解释器中分别构建。此命令只安装到项目虚拟环境。

```sh
.venv/bin/python -m pip install --no-deps --force-reinstall ./native/crates/adblab-python
ADBLAB_NATIVE_BACKEND=rust .venv/bin/python -c 'from core.native_backend import check_backend; print(check_backend())'
```

Windows x64 PowerShell 对应命令如下，原生环境待确认。先退出正在使用旧扩展的程序。

```powershell
$savedBackend = $env:ADBLAB_NATIVE_BACKEND
try {
    .\.venv\Scripts\python.exe -m pip install --no-deps --force-reinstall .\native\crates\adblab-python
    if ($LASTEXITCODE) { throw "Native extension installation failed" }
    $env:ADBLAB_NATIVE_BACKEND = "rust"
    .\.venv\Scripts\python.exe -c "from core.native_backend import check_backend; print(check_backend())"
    if ($LASTEXITCODE) { throw "Native extension check failed" }
} finally {
    $env:ADBLAB_NATIVE_BACKEND = $savedBackend
}
```

检查成功输出 `rust`。本分支要求扩展接口第 8 版。第 7 版及更早版本的[长时曲线](../project-knowledge/DATA_FLOW.md#性能指标口径)
归并规则不同，自动模式会将所有计算切回 Python。修改 Rust 源文件、从旧分支切入或切回时，
重新构建并重启正在使用该解释器的程序。扩展通过本地路径安装，构建读取 `native/Cargo.lock`。
不要从其他架构复制 `.so` 或 `.pyd`。macOS 沿用工作区的 `strip = "none"`，避免重复剥离后
动态库的 LINKEDIT 字符串表对齐错误。构建后应实际导入并运行上述检查。

| 当前进程的 `ADBLAB_NATIVE_BACKEND` | 用途 |
| --- | --- |
| `auto` 或未设置 | 按需加载，缺少扩展或接口不匹配时继续使用 Python |
| `python` | 不导入扩展，用于对照和回退 |
| `rust` | 要求可用的扩展。GUI 在 Qt 初始化前校验，打包自检失败会返回非零退出码 |

强制模式验证整套接口可用，并可在目标平台验收 Excel 普通行块。安装匹配扩展后，
`auto` 在 macOS arm64 源码运行时采用该路径，其他平台与冻结环境仍用原生字段接口。
小目录、短批次和特殊输入仍按
[兼容边界](../project-knowledge/ARCHITECTURE.md#可选原生计算边界)交由 Python 处理。
MobilePerf 子进程继承该设置。源码运行无需另装 Excel 或工作簿依赖。

若需保留构建证据，在仓库根使用目标架构的项目解释器，每轮指定独立的输出目录。

1. `python -m pip wheel --no-deps --wheel-dir <输出目录> ./native/crates/adblab-python`
2. `python -m pip install --no-index --no-deps --force-reinstall <该轮生成的.whl>`
3. 在同一环境设置 `ADBLAB_NATIVE_BACKEND=rust`，运行
   `python scripts/check_build_artifacts.py native --wheel <该轮生成的.whl>`。

检查器先运行计算样本，再比对当前加载的 `.so` 或 `.pyd` 与 wheel 内成员，输出主机、架构、
解释器、接口版本和三个 SHA-256（模块、wheel、当前源码的 `Cargo.lock`）。同时记录代码提交和工作区差异。
此命令验证的是解释器内扩展，完整应用须另验冻结产物。

现有 PyInstaller 入口可收集构建解释器中的扩展。[发布工作流](#build-工作流)只安装 Python 清单，
尚未自动构建扩展。[资源清单](../../scripts/packaging_manifest.py)始终收集许可文本，
仅发现该文件无法判断程序是否支持 Rust。

验收含扩展的制品时，按 [Windows](#主应用构建)或 [macOS](#macos-工具发现) 示例填写实际入口。
在无源码与开发虚拟环境的隔离目录分别运行两次，完整制品待目标系统确认。

```text
python scripts/check_build_artifacts.py frozen --executable <实际入口> --timeout 60 --report-backend rust
python scripts/check_build_artifacts.py frozen --executable <实际入口> --timeout 60 --report-backend python
```

[检查器](../../scripts/check_build_artifacts.py)只为本组子进程设置指定后端。基础三项验证资源、
工作进程帮助和错误参数的 UTF-8 输出。加 `--report-backend` 后，第四项通过
`--mobileperf-worker --self-check-report` 在临时目录生成[合成报告](../../mobileperf/android/report_check.py)，
核对扩展归属、实际写入器和缺样、零值、正常样本的图表缓存。整个过程无需设备。
Windows 无控制台入口按退出码判断，工作进程还须通过管道返回匹配的后端。
`--self-check packaging` 以独占临时文件测试目录可写性，关闭后只清理本次文件。
若有输出，强制 Rust 时应见 `OK runtime:compute-rust` 和 `OK resource:native-license`。
范围见[风险账本](../project-knowledge/RISKS_AND_DEBT.md)和[对照验证](TESTING_GUIDE.md#计算后端与性能对照)。

### PyCharm 导入与解释器

直接打开仓库根目录，并在 Settings → Python → Interpreter 中选择项目已有的虚拟环境：
Windows 使用 `.venv/Scripts/python.exe`，macOS/Linux 使用 `.venv/bin/python`。
确认 IDE 显示 Python 3.11；macOS 自带的 `/usr/bin/python3` 可能仍为 3.9，不能作为本项目
的基础解释器。已经用错误版本创建的 `.venv` 需要先备份，再用 Python 3.11 重新创建；
仅修改 IDE 中的环境名称不会改变 Python 版本。

macOS/Linux 可在项目根目录核实环境并安装现有开发依赖：

```bash
.venv/bin/python --version
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pip check
```

运行配置使用 `main.py`、项目解释器和仓库根目录作为 Working directory；测试使用 pytest。
重建环境后若 IDE 仍显示旧版本或缺少依赖，通过 Add Interpreter → Add Local Interpreter →
Select existing 重新选择上述 Python 路径，让 IDE 刷新解释器与包索引。

## 配置

- 不需要在仓库内创建普通运行配置。首次读取后，AppSettings 会把旧 `resources/app_settings.json` 迁移到用户配置目录。
- Windows 用户数据根默认是 `%LOCALAPPDATA%\ADBLab`；具体由 `utils/user_data.py` 决定。
- 未配置保存目录或目录不存在时，使用用户主目录下的 `ADBLab`。`AppSettings.save_directory`
  会访问磁盘。仅展示路径时用 `save_directory_candidate()`，后台检查提交时的配置用
  `resolve_save_directory()`。一次目录离线不会改写用户设置。
- MobilePerf 在每次启动时复制并规范化本次输出配置：空值使用 `~/ADBLab/mobileperf`，相对路径
  以 `~/ADBLab` 为基准，绝对路径和完整 UNC 按平台规则保留。不接受 `C:results` 等盘符相对路径、
  不完整根路径或安装资源内部目录；目录不可创建/写入时在 worker 启动前失败。不会改写历史配置
  或调用方对象；临时 INI、结果预测与归档使用同一个绝对路径快照。
- ADB 解析器按平台和架构门控：Windows x64 使用 `runtime-tools/windows-x86_64/adb.exe`，Linux x86_64 使用
  `runtime-tools/linux-x86_64/adb`，macOS x86_64/arm64 分别使用
  `runtime-tools/macos-x86_64/adb` / `runtime-tools/macos-arm64/adb`；依次尝试当前平台内置工具、`ADB_PATH`
  环境变量、Android SDK platform-tools（`ANDROID_HOME`/`ANDROID_SDK_ROOT`/`%LOCALAPPDATA%\Android\Sdk`）、
  再尝试 PATH；macOS 额外尝试 `~/Library/Android/sdk/platform-tools/adb`，随后检查
  `/opt/homebrew/bin/adb` 和 `/usr/local/bin/adb`，当前架构的标准 Homebrew 前缀优先。
  内置包未准备或未提供内置包的架构使用环境工具，不执行其他平台二进制。
- 解析结果在进程内缓存，包含明确缺失结果；应用执行要求可用绝对路径，缺失时直接失败，
  不交给裸命令名重新搜索 PATH。设置页「重新检测」清空解析与执行两层缓存，并作废客户端
  探测缓存；安装或移除 platform-tools 后无需重启应用。重检合并、持久输入退休和子进程
  路径冻结契约见 [ADB_FAST](ADB_FAST.md#应用内自动选择)。
- 普通启动会后台检测默认本机 ADB 服务，为受支持短命令选择执行方式；设置页的执行模式只在
  当前运行生效。支持范围、恢复和自定义服务环境的处理见 [ADB_FAST](ADB_FAST.md#应用内自动选择)。
- 设置页「ADB 维护 → 客户端」可固定使用的 ADB 客户端，配置键 `adb_client` 默认 `auto`
  （按上述解析顺序）；取值也支持命名来源
  （`bundled`/`runtime_cache`/`env`/`PATH`/`homebrew_arm64`/`homebrew_x64`，
  SDK 来源 `sdk_home`/`sdk_root`/`sdk_local`/`sdk_macos` 仍被接受）或绝对路径；
  `bundled` 与 `runtime_cache` 兼容源码和 onefile 间的内置选择，不迁移用户设置。
  界面只列出内置与环境来源，Android SDK 位置仍在自动链里兜底。切换时清空解析与短命令两层
  缓存并重新检测；所选客户端缺失时按选择如实失败，不会静默改用其它 adb。
  客户端摘要显示宿主系统、已选路径的来源与已识别版本；它只说明使用哪个客户端，不代表快速
  后端已通过检测。执行模式、能力探测及失败后的接管条件统一见 [ADB_FAST](ADB_FAST.md#应用内自动选择)。
- Remote 非空 `SCRCPY_PATH` 显式覆盖 scrcpy 路径，支持 `~` 和相对文件路径；该值是单个文件路径，
  不能附加启动参数。无效覆盖会报错，不会静默回退。未配置时优先使用当前平台内置 scrcpy；
  Linux/macOS 内置包未准备时及未提供内置包的平台使用 PATH；macOS 最后检查两个 Homebrew 标准前缀。
  主应用启动 MobilePerf 和 scrcpy 时分别冻结
  `ADB_PATH` / `ADB` 子进程环境；所选 ADB 缺失会在启动前失败，详情见
  [Remote 投屏与输入](ADB_FAST.md#remote-投屏与输入) 与 [MobilePerf 采集进程](ADB_FAST.md#mobileperf-采集进程)。
- 开发控制台的输出级别由 `console_log_level` 控制（默认 `DEBUG` 保留现状，可选
  `INFO`/`WARNING`/`ERROR`/`OFF`）；环境变量 `ADBLAB_CONSOLE_LOG_LEVEL` 优先于配置，
  启动时读取、只影响源码运行的控制台，界面与诊断落盘不受影响。
- Remote 的 `scrcpy_*` 表单键通过 `core/settings_manager.py::SCRCPY_SETTING_DEFAULTS` 白名单
  纳入 `DEFAULTS`，可跨会话保存与恢复；主应用不再读取任何外部服务配置。

## APK 解析工具

本地 APK 信息使用独立 AAPT2，Windows x64 与 Linux x86_64 不需要安装 Android SDK 或修改
系统 PATH。版本、官方 Google Maven 地址和 SHA256 由 `utils/tool_manifest.py` 固定；准备脚本
校验归档后保留可执行文件及完整 `NOTICE`。APK 解析只读文件，不安装或运行 APK，不连接设备。

`utils/apk_tools.py` 优先选择当前平台完整的内置工具；未准备或未提供内置包的平台依次兼容
PATH 中的 `aapt`、`aapt2`。macOS 从 Finder 启动且 PATH 中找不到工具时，依次检查
`ANDROID_HOME`、`ANDROID_SDK_ROOT` 和 `~/Library/Android/sdk`，在每个 SDK 的 `build-tools`
下按版本从高到低选择可执行的稳定版 `aapt2`。不依赖当前工作目录，也不下载工具。
执行失败会返回原始错误，不切换工具重复执行。源码首次运行使用
下方平台工具准备命令；`--aapt2-archive` 可指定离线官方 JAR，已有完整工具可直接复用。
应用运行时不下载工具，缺失时明确提示准备或恢复工具包。

若源码自检报告 `FAIL resource:aapt2.exe` / `FAIL resource:aapt2-NOTICE`（Linux 对应
`aapt2`），先执行 `scripts/prepare_runtime_tools.py --check`。ADB/scrcpy 已就绪不代表独立
AAPT2 目录已准备；运行不带 `--check` 的准备脚本会复用校验通过的工具，并补齐缺失目录。
完成后再次运行 `--check` 和 `main.py --self-check packaging`。不要仅复制可执行文件而遗漏
`NOTICE` 与 `.bundle.json`，也不要通过 PATH 工具掩盖随包资源缺失。

spec 和 CLI 构建共用资源清单，将对应平台 AAPT2 与 `NOTICE` 一起收集。onedir 从资源目录
运行，onefile 复用稳定运行时缓存。`--self-check packaging` 单独检查随包文件、执行权限和
AAPT2 版本，不允许 PATH 掩盖漏打包；版本输出可能在 stderr，校验同时检查双流及退出状态。

### 文件访问策略与解析失败

AAPT2 版本命令成功只证明工具可启动，不能证明它能读取指定 APK。若返回
`failed opening zip: Invalid file`，先保留原始错误并核对 APK 的 ZIP 结构；当应用解释器
可以读取，而原生工具或冻结程序无法读取时，应比较同一文件在不同进程中的长度、文件头与
摘要，并核对文件身份和修改时间，避免把文件访问视图差异误判为 APK 损坏。

受文件加密或访问策略管理的开发环境还可能使 onedir 在 Python 初始化阶段报告
`No module named 'encodings'`。应先确认实际 `base_library.zip` 的位置、成员和字节码版本；
资源存在但冻结进程读到不同内容时，需要管理员按正常授权流程核对主程序、helper 和原生
工具的读取权限。AAPT2 的授权路径需分别覆盖源码/onedir 的资源位置和 onefile 的稳定缓存。
只有确认资源确实遗漏时才调整打包收集，不通过重写文件或更换目录绕过访问策略。处理后
重新验证同一 APK 的源码和实际产物解析；仅有工具版本检查或静态路径测试不能代替验收。

## 启动

### Windows 本地开发

使用项目 Python 3.11 虚拟环境安装依赖后，首次运行或拉取工具清单变更后先准备当前平台工具。准备脚本下载
官方 `scrcpy-win64-v4.1.zip` 和独立 AAPT2 Maven 归档，分别校验固定 SHA256 后安全解压到
`runtime-tools/windows-x86_64/` 与 `runtime-tools/aapt2/windows-x86_64/`；生成目录不进入 Git：

```powershell
./.venv/Scripts/python.exe scripts/prepare_runtime_tools.py
./.venv/Scripts/python.exe main.py
```

Windows 在 PyCharm 或终端启动源码界面时会临时记录操作阶段。若在应用管理选择设备后退出，
按修改时间检查 `%LOCALAPPDATA%\ADBLab\logs\windows-ui-*.log`。先看文件开头的绑定版本、
最后的 `apps.`、`sidebar.` 或 `navigation.` 阶段和控制台退出码。
`-1073741819 (0xC0000005)` 表示访问冲突，仅凭退出码不能确定故障模块。
`fault_log=1` 时，本次进程还尝试将致命异常发生时的 Python 线程栈写入同一文件。
`fault_log=0` 时，已有的故障处理器仍使用原输出位置，或本次启用失败，请同时检查控制台。
正常退出且未发生未捕获异常时清理本次文件。若需分享，先遮盖堆栈里的本地路径和用户名。

如果堆栈落在应用管理的 `AppManagerMaterial` 初始化，开发环境可先运行[双视图子进程回归](../../tests/test_app_manager_material.py)。
它使用模拟设备和真实控件，无需连接手机。下面的 Windows 命令待原机复验，原生窗口与打包版另按
[应用管理退出记录](../project-knowledge/RISKS_AND_DEBT.md#windows-应用管理退出)检查。

```powershell
./.venv/Scripts/python.exe -m pytest -q tests/test_app_manager_material.py::test_app_list_native_style_lifetime_in_subprocess
```

离线准备及只读校验：

```powershell
./.venv/Scripts/python.exe scripts/prepare_runtime_tools.py --archive C:/downloads/scrcpy-win64-v4.1.zip --aapt2-archive C:/downloads/aapt2-9.4.1-15978811-windows.jar
./.venv/Scripts/python.exe scripts/prepare_runtime_tools.py --check
```

Windows 包完整保留 ADB、scrcpy/server、DLL、图标、启动辅助文件与许可证。准备脚本先复用
通过校验的现有目录；此时不读取 `--archive`。复制失败会停止构建，且可能留下部分修复的文件，
不保证整包回滚；工具被占用时关闭相关程序后重试。应用运行时不下载，发行包继续内置完整工具。
如果自定义 ADB 路径仍指向旧的 `scrcpy-win64/`，需在客户端设置中重新选择；命名的「应用自带」
选择会自动使用新目录。独立 helper 的构建与 native 回退见下文 [scrcpy 专用 ADB 入口](#scrcpy-专用-adb-入口)。

### Linux 本地开发

使用 Python 3.11 的项目虚拟环境安装 `requirements.txt`（开发测试使用 `requirements-dev.txt`），
随后准备工具并启动。PyCharm 等 IDE 使用同一 `.venv/bin/python`，不需要修改系统 PATH：

```bash
.venv/bin/python scripts/prepare_runtime_tools.py
.venv/bin/python main.py
```

GUI 启动在 Linux 检测到 `DISPLAY` 且当前 PySide6 的 xcb 插件可加载时，默认使用
X11/XWayland 兼容模式，使投屏侧栏可以随镜像窗口移动、缩放和最小化。
仅调整本应用进程的 Qt 后端选择，不修改系统桌面会话或用户配置；自动模式优先尝试 xcb，
X11 连接不可用时由 Qt 回退到 Wayland，再将实际后端传给子进程。实际使用 xcb 时，启动
scrcpy 会为其子进程补齐 `SDL_VIDEO_DRIVER=x11`（SDL3）与 `SDL_VIDEODRIVER=x11`（SDL2）。
已有 Qt 环境变量或 `-platform` / `--platform` 参数优先；显式 SDL 非 x11 选择或两代变量
冲突也保持原样。缺少可用 xcb 插件时保留 Qt 原有后端选择，不自动安装系统依赖。
这些选择在进程启动时确定，更新后需重启应用。显式原生 Wayland 使用可拖动的便携工具栏，
不会自动贴边；可通过启动环境 `QT_QPA_PLATFORM=wayland` 选择该模式。

准备脚本按共享清单下载官方 `scrcpy-linux-x86_64-v4.1.tar.gz` 与独立 AAPT2 Maven 归档，
分别校验 SHA256 后安全解压。scrcpy 包内为 scrcpy/server 4.1 和 ADB 37.0.0；
文件及准备清单位于 Git 忽略的 `runtime-tools/`，
再次准备会校验已存在文件并复用。可以离线准备或只读校验：

```bash
.venv/bin/python scripts/prepare_runtime_tools.py --archive /path/to/scrcpy-linux-x86_64-v4.1.tar.gz --aapt2-archive /path/to/aapt2-9.4.1-15978811-linux.jar
.venv/bin/python scripts/prepare_runtime_tools.py --check
```

应用启动时不联网下载工具。现有 scrcpy/ADB 二进制已在 Ubuntu 24.04 x86_64 验证版本命令，要求
glibc 2.35 及 libudev 等系统库。固定版本 AAPT2 的 Linux 归档经摘要核对与 ELF 静态分析，
确认为 x86_64，声明的最高 glibc 符号要求为 `GLIBC_2.16`；
[Ubuntu 22.04 的 glibc 2.35](https://packages.ubuntu.com/jammy/libc6) 与
[Ubuntu 24.04 的 glibc 2.39](https://packages.ubuntu.com/noble/libc6) 均满足这项要求。
此结论仅覆盖 AAPT2 的架构和声明的动态依赖，不代表 Linux 实际执行或 APK 解析已验收。
整个 ADBLab 产物还受 Python、Qt 和其他依赖的 ABI 约束，不能沿用 AAPT2 的 glibc 下限；
应在计划支持的最低 Ubuntu 版本上构建并验证产物，参见
[PyInstaller 的 Linux 兼容性说明](https://pyinstaller.org/en/v6.22.2/usage.html#making-gnu-linux-apps-forward-compatible)。
实际桌面显示、USB 权限与设备授权仍需按部署环境验证。Linux ARM
未交付内置包，需要兼容的系统 ADB/scrcpy。Windows 开发环境按上一节准备工具，
macOS 见 [macOS 工具发现](#macos-工具发现)。
完整产物打包与自检可使用：

```bash
.venv/bin/python scripts/build_app.py --name ADBLab-linux-x64 --onefile
.venv/bin/python scripts/check_build_artifacts.py frozen --executable dist/ADBLab-linux-x64 --timeout 60
```

Ubuntu 的 Qt X11 启动需要系统动态库，CI 使用的完整安装清单见 [Build 工作流](#build-工作流)。
其中 Xvfb/xauth 用于没有桌面的验收环境。可分别验证源码与产物，显示依赖缺失会返回失败：

```bash
QT_QPA_PLATFORM=xcb timeout 15s xvfb-run -a .venv/bin/python main.py --self-check gui
QT_QPA_PLATFORM=xcb timeout 15s xvfb-run -a ./dist/ADBLab-linux-x64 --self-check gui
```

`--self-check gui` 创建最小窗口并运行一次事件循环，不加载主窗口、用户设置或设备业务；
不强制离屏模式。它验证 QPA 插件启动，不能代替实际桌面、Wayland、高 DPI 和设备功能验收。

### macOS 工具发现

macOS x64 与 Apple Silicon 发行 ZIP 分别携带原生架构的 `.app`，内置官方 scrcpy 4.1、
ADB 与配套 server；解压后运行完整 `.app`，不需要 Homebrew、Android SDK 或外部 PATH。
不要只复制 `Contents/MacOS` 下的主程序；工具、helper 和许可属于应用包的一部分。
默认优先使用内置工具；显式 `SCRCPY_PATH` 和设置页固定 ADB 客户端的选择仍生效。
内置包未准备的源码环境继续发现 PATH、默认 SDK 与 Homebrew 位置。

源码首次运行和本地构建使用项目虚拟环境；准备脚本只下载当前主机架构的固定官方包，
校验归档 SHA256 后保留完整内容与收据，不修改全局工具配置：

```bash
.venv/bin/python scripts/prepare_runtime_tools.py
.venv/bin/python scripts/prepare_runtime_tools.py --check
.venv/bin/python scripts/build_app.py --name ADBLab --onedir --windowed
.venv/bin/python scripts/check_macos_package.py --app dist/ADBLab.app --machine arm64
env -u ADB_PATH -u ADB -u SCRCPY_PATH PATH=/usr/bin:/bin:/usr/sbin:/sbin \
  .venv/bin/python scripts/check_build_artifacts.py frozen --executable dist/ADBLab.app/Contents/MacOS/ADBLab --timeout 60
```

Intel 主机将检查命令中的 `arm64` 改为 `x86_64`；构建和验收在对应架构的 Python 下执行。
离线准备可用 `--archive <官方 tar.gz>`，摘要与归档根目录仍按共享清单校验。
CLI 在 macOS 固定生成 windowed、onedir `.app`，拒绝 `--onefile`；工具从签名后的应用包运行。
检查器验证主程序、helper、ADB 与 scrcpy 的架构及签名，允许 ADB 包含目标架构的 universal2，
并拒绝 ADB/scrcpy 的非系统动态库依赖。随后冻结自检在受限 PATH 下校验随包资源及版本。
PyInstaller 使用 ad-hoc 签名；当前流程不提供 Developer ID 签名或 Apple 公证。

安装或移除环境 ADB 后可在设置页重新检测；双架构 Homebrew 安装会分别显示来源，
来源标签不代替真实可执行性和版本检查。

从 PyCharm 运行时，如果投屏侧栏停在原地，在 macOS「系统设置 → 隐私与安全性 → 辅助功能」中
启用 PyCharm，然后停止并重新启动镜像。终端启动时选择对应终端，打包运行时选择 ADBLab。
系统提示重开启动程序时，先退出再重新打开。辅助功能授权即可完成跟随。
如果启动程序已有读取外部窗口标题的屏幕录制权限，也可以仅凭窗口元数据自动贴边；
此路径只读取标题、位置和可见性，不采集屏幕图像。两种授权均不可用时显示可拖动的便携工具栏。

GUI 启动命令来自 README，并由 `main.py` 入口确认：

```powershell
.\.venv\Scripts\python.exe main.py
```

内部/诊断子模式：

```powershell
.\.venv\Scripts\python.exe main.py --self-check packaging
.\.venv\Scripts\python.exe main.py --mobileperf-worker --config <由 MobilePerfRunner 生成的配置路径>
```

第二条是内部 worker 入口，正常用户应通过左侧“性能采集”页启动，不应手写含真实设备/包信息的配置并提交到仓库。
另有 `core/native_process.py` 调用的内部 `--adblab-native-launch` 模式，用于隔离原生工具启动环境，
不作为日常运行命令。

设置页手动更新检查的状态和重试规则见
[应用更新检查](../project-knowledge/BUSINESS_FLOW.md#11-应用更新检查)。源码和产物的
`--self-check packaging` 同时检查 QtNetwork 可导入及 TLS 后端可用，保持离线执行；它不能
证明实际 HTTPS 握手、代理或目标网络可达。验收产物时还需从设置页显式检查，并验证检查中关闭。
macOS 自检还会启动独立的 iOS 预览子进程并创建画面接收类，验证 PyObjC 的协议注册。
Intel Mac 使用 PyObjC 12.2.2，直接链接系统 CoreMedia。若在旧环境遇到
`libswiftCoreMedia.dylib` 加载失败，请在项目虚拟环境按上述清单重新安装依赖。
无需调整系统动态库搜索路径。自检不会枚举设备或开启采集，
真机投屏的授权、首帧和停止仍要在连接设备后验证。

同一自检的 `ui:acrylic` 项检查覆盖磨砂的图像依赖是否可用，缺失时返回失败；自检不截取屏幕。
图像模糊及导航绘制由相关 Qt 回归测试验证，实际桌面效果仍需人工检查。
Windows spec 保留 `unittest` 和 `pydoc` 标准库，当前 NumPy/SciPy 图像处理链在运行时会导入
它们；排除会让覆盖磨砂退回实色并导致 `ui:acrylic` 自检失败。
无线配对增加 Segno 运行依赖；同一自检验证导入、内存 PNG 生成及 Qt 解码，并检查随包的
BSD-3-Clause 许可文本。该自检不访问设备；真正的扫码发现、手机授权和无线连接需使用
Android 11+ 手机按[连接流程](../project-knowledge/BUSINESS_FLOW.md#2-连接设备与读取信息)验收。

设置页的“显示缩放”支持跟随系统、100%、125%、150%、175%、200%，写入正式键 `ui_scale`，
重启应用后生效。GUI 入口在创建 QApplication 前应用手动比例；跟随系统保留系统 DPI 和外部启动环境。
自检和 MobilePerf worker 不应用 GUI 比例。窗口内容仍按实际可用宽高重排，缩放不改变屏幕分辨率。
新配置的界面字体与字号默认跟随系统，已有字体和手动字号（pt）继续保留，输出文本字号单独配置。
字体和字号修改即时生效；自动字号与不同屏幕的处理见[字体更新](../project-knowledge/UI_IMPLEMENTATION.md#字体更新)。

设置页的“语言”支持跟随系统、简体中文、繁體中文和 English，保存后重启生效。
在“个性化”中，Windows 11 可即时切换云母效果，macOS 可即时切换窗口磨砂。
两者都只改变主窗口的标题栏和导航，正文保持主题实色。
不支持原生材质的平台使用主题实色。平台材质和系统辅助功能的行为见[材质与颜色](../project-knowledge/UI_IMPLEMENTATION.md#材质与颜色)。

应用翻译源文件在 `resources/i18n/`；历史页面混用中文和英文源文案，简中、繁中、英文均安装
应用词库。修改 `.ts` 后，用项目环境提供的 Qt 工具更新 `.qm` 和静态导入的
`gui/generated/translations_rc.py`：

```powershell
.\.venv\Scripts\pyside6-lrelease.exe resources/i18n/adblab.zh_CN.ts -qm resources/i18n/adblab.zh_CN.qm
.\.venv\Scripts\pyside6-lrelease.exe resources/i18n/adblab.en_US.ts -qm resources/i18n/adblab.en_US.qm
.\.venv\Scripts\pyside6-lrelease.exe resources/i18n/adblab.zh_HK.ts -qm resources/i18n/adblab.zh_HK.qm
.\.venv\Scripts\pyside6-rcc.exe --compress-algo zlib --compress 9 --threshold 0 resources/i18n/translations.qrc -o gui/generated/translations_rc.py
```

资源压缩显式固定为 zlib，避免生成器默认使用 Zstd 后，缺少 Zstd 支持的 Windows Qt 无法解压词库。
资源随 Python 模块进入现有 PyInstaller 构建，无需安装目录可写，也不依赖运行时读取参考项目。
源码与产物的 `--self-check packaging` 同时实际加载三种语言的内嵌词库；词库回归测试核对 `.ts`、编译资源
和格式占位符一致性。语言设置及显示值与业务值的边界见 [DATA_FLOW](../project-knowledge/DATA_FLOW.md#设置字段)。

遇到 `source code string cannot contain null bytes` 或 UTF-8 解码失败时，先运行
`.\.venv\Scripts\python.exe scripts/check_source_text.py` 确认受影响范围。该检查只报告路径和
错误类别，不尝试猜测编码或覆盖文件。翻译生成模块可由有效词库重新生成；其他源码应从确认可读的
版本或备份恢复，并保留原内容用于追溯。

## 测试与检查

日常修复按 [TESTING_GUIDE 的增量验证策略](TESTING_GUIDE.md#增量验证策略) 选择直接和受影响模块
测试；只有测试指南列出的全量触发条件成立时，使用
[完整门禁命令](TESTING_GUIDE.md#完整门禁命令)。dev 推送 main 本身不触发本地全量测试，
`pytest --collect-only` 只用于发现和选择测试。

`compileall` 与 Ruff、测试导入和 Pyright 的职责重复，还会生成 `__pycache__`，不属于默认门禁；
只有排查明确的解释器编译问题时才对具体目标临时运行。`git diff --check` 应在本次修改全部完成后执行。

Ruff 的规则、排除项和逐文件例外只以 `ruff.toml` 为准。

## 本地 PyInstaller 构建

### scrcpy 专用 ADB 入口

源码运行前可用现有构建依赖生成轻量 CLI：

```powershell
.\.venv\Scripts\python.exe scripts/build_scrcpy_adb_bridge.py
& .\build\runtime-helpers\adblab-adb-bridge\adblab-adb-bridge.exe --self-check
```

构建只写项目 `build/`，使用 console onedir 保留标准流并避免逐命令解压；不安装系统工具。
构建脚本通过文件锁拒绝并发执行，在 `build/adb-bridge-staging/` 的独立候选目录生成产物，
自检最多等待 15 秒；自检通过且源码摘要未变化后才发布到正式 `runtime-helpers`。
构建、自检或发布失败保留日志与候选，正式旧产物在发布前保持可用；目录占用时明确失败，
第二次重命名失败会尝试恢复旧目录。失败诊断与备份都在打包收集范围外。
跨平台非空目录采用两次重命名与异常回滚，并非断电安全的单次交换；若进程在切换窗口被强制
终止或回滚也失败，应检查本次候选目录的 `previous` 备份再恢复，不手动伪造 `source.sha256`。
入口源码摘要不匹配或缺少构建时，源码 Remote 选择原生兼容模式。`ADBLab.spec` 自动先构建该入口，
CI 同样先构建再收集整个 `runtime-helpers` 目录。`--self-check packaging` 要求入口存在，
并离线调用其自检确认标准输出与退出码；因此源码执行打包自检前也需先完成此构建。
支持范围与会话清理见 [ADB_FAST](ADB_FAST.md#remote-投屏与输入)。

### 应用图标读取工具

`resources/app-icon-helper.jar` 是随应用携带的应用元数据与图标 DEX 工具，源码位于
`tools/app_icons/Main.java`。设备端通过 `app_process` 临时执行，读取当前 Android 用户下的
应用图标，或通过 `--metadata` 模式批量读取应用名称、版本和缓存身份；不安装 APK，
不要求 root，主机运行应用时也不需要 Java 或 Android SDK。
设备不支持相关框架接口时，图标保留占位；元数据仅在明确不支持时使用有界兼容查询。
两种模式共用临时部署和清理边界，协议、取消与缓存行为见
[应用管理流程](../project-knowledge/BUSINESS_FLOW.md#3-应用管理与安装批次)。

只有修改 Java 源码时才需要重新生成此资源，需要完整 JDK（脚本只校验 `javac`/`java` 是否存在，
不校验 JDK 版本）、Android SDK platform 33 和 build-tools 33.0.2；工具不会自动下载这些开发组件：

```powershell
.\.venv\Scripts\python.exe scripts/build_app_icon_helper.py --sdk <Android-SDK目录> --java-home <JDK目录>
.\.venv\Scripts\python.exe scripts/build_app_icon_helper.py --check
```

`--check` 不需要 JDK/SDK，检查 DEX 和内嵌源码摘要；摘要规范化换行以兼容 Windows 检出。
编译目标为 Android API 23，使用新旧框架共有的用户上下文入口；实际设备覆盖范围以验证记录
为准，不将编译目标视为完整 Android 版本兼容性认证。修改资源收集时更新公共打包清单
`scripts/packaging_manifest.py`，并核对 `main.py --self-check packaging` 的资源验收项。

### 主应用构建

本页提供的 Windows spec 构建命令（`README.md` 只给出启动方式并指向本页）：

```powershell
.\.venv\Scripts\python.exe -m PyInstaller ADBLab.spec --noconfirm --clean
.\.venv\Scripts\python.exe scripts/check_build_artifacts.py frozen --executable dist/ADBLab/ADBLab.exe --timeout 60
```

`ADBLab.spec` 与 CI 的 CLI 入口共用 `scripts/packaging_manifest.py`；以下说明概括收集边界，
具体文件以清单为准：

- 入口为 `main.py`。
- 通过白名单收集图标、首页图片、启动图标、迁移种子、Bugreport JAR、应用图标 DEX 工具、
  捐赠二维码与第三方许可，以及当前平台工具和构建后的 `runtime-helpers` 目录。
- 通过 hidden imports 收集全部 `mobileperf` 与 `qfluentwidgets` 子模块，不再把 `mobileperf/`
  源码目录作为 data 重复打包；运行配置由 `MobilePerfRunner` 临时生成。
- 生成 windowed、onedir 的 `ADBLab`。

完整 PyInstaller 构建会创建 `build/` 和 `dist/`。纯文档或不涉及打包边界的内部修改无需构建或
packaging self-check；触及启动入口、依赖、资源或运行时路径时执行源码自检。修改 spec、资源
收集或产物入口时，在已有打包授权范围内额外构建并验证实际产物。测试全量通过本身不触发构建。

### Windows 安装版与免安装版

Windows 继续生成原 onedir ZIP，同时增加 `ADBLab-win-x64-vX.Y.Z-setup.exe`。安装器使用
已完成冻结检查的 onedir，在独立 staging 中映射稳定入口 `ADBLab.exe`、预置同内容的
`adblab-adb.exe` 并生成载荷摘要清单，不修改原 ZIP 的来源目录。安装版默认面向当前用户，
安装到 `%LOCALAPPDATA%\Programs\ADBLab`，创建开始菜单入口，桌面快捷方式默认不勾选。
不修改 PATH、文件关联、开机启动或系统服务；交互安装完成后可选启动，静默安装不自动启动。

在 Windows 项目虚拟环境内，以下为固定编译器准备和安装器构建接口。先完成上节 onedir
构建与 `frozen` 三项检查；版本只从 `utils/app_metadata.py` 读取，不为打安装包额外升版本：

```powershell
.\.venv\Scripts\python.exe scripts/prepare_inno_setup.py --destination build/tools/inno-6.7.3
.\.venv\Scripts\python.exe scripts/build_windows_installer.py --source-dir dist/ADBLab --entry-name ADBLab.exe --output-dir dist --iscc build/tools/inno-6.7.3/ISCC.exe
```

CI 的输入名称带平台与发布标签，`--entry-name` 必须对应 onedir 内真实 EXE，输出仍统一为
`ADBLab-win-x64-vX.Y.Z-setup.exe`。`build_windows_installer.py --dry-run` 只读校验输入并展示
计划，不探测、执行或下载编译器，不生成 staging 和产物。`--iscc` 可显式指定，默认使用
`INNO_SETUP_ISCC` 或 `build/tools/inno-6.7.3/ISCC.exe`；编译前仍要求签名和引擎版本通过校验。

编译器准备固定官方 Inno Setup 6.7.3 的 URL、SHA256 与 Authenticode 发布者，核实后才执行
官方便携开关；不使用系统任意同名 ISCC 或 latest，不新增 Python 生产依赖。目标仅允许项目
`build/`、`.tmp/` 或显式 runner 临时区中的 `inno-6.7.3` 子目录，拒绝链接和重解析点。
已有非空目录必须通过来源凭据、完整文件摘要、签名与实际编译引擎版本验证；验证失败保留
诊断并要求换干净构建目录，不自动递归删除。准备脚本也支持只读 `--dry-run`。

当前实现未接入应用安装器代码签名。编译器的签名验证不代表 ADBLab setup 已获得发布者认证，
也不保证系统不会显示信誉提示。静态 PE 检查不验证 Inno 压缩载荷或安装效果。

### Windows 安装、升级与恢复边界

当前用户安装使用固定 AppId，主入口为安装根的 `ADBLab.exe`。新目标必须为空、可写且不经过
重解析点，不能覆盖 ZIP 解压目录、系统目录、用户数据根或默认导出根及其危险祖先；既有安装
必须与当前用户注册位置和磁盘身份一致。安装器不扫描、导入、迁移或删除旧便携目录。

Windows 安装版在“设置 → 关于 → 检查更新”发现可信 setup 资产后，可应用内下载并退出交接安装；
源码、免安装 ZIP、其他平台或缺少可信资产时使用“前往下载”，在浏览器打开该版发布页。手动
运行 setup 时，先正常关闭所有安装版实例及相关独立工具，再覆盖已登记位置：较高版本升级、
同版本修复、低版本拒绝。安装器不强杀应用、ADB 或 scrcpy，不安排重启后替换；仍有占用或
权限不足时明确失败，按提示关闭相关程序后重试。

安装期间通过稳定维护锁和安装身份阻止新的 GUI、CLI、worker、自检进入业务；正常 ready
状态仍允许多个应用实例。锁不覆盖 PyInstaller bootloader 更早的装载或独立工具，文件预检
与实际复制/删除之间仍有竞争窗口；中途失败不承诺完整回滚，不能仅凭退出码判断成功。

恢复时按磁盘状态处理，不手工删除或伪造安装控制文件：

| 状态或失败 | 处理边界 |
| --- | --- |
| `installing` 且身份/清单完整 | 仅重新运行原待完成版本、且载荷清单完全一致的安装器修复；先恢复 ready，再升级其他版本 |
| `removing` | 禁止业务启动和直接覆盖安装；旧卸载器及其日志仍完整时可尝试继续卸载，但不能保证所有失败均可重跑 |
| 身份、清单、维护锁损坏/缺失，或卸载器日志已被 Inno 删除 | 关闭相关程序，用户自行保留/改名旧安装目录，再在原登记位置建立空目录重新安装；不运行移走的旧卸载器、不自动接管未知文件 |

卸载先检查受管文件的路径、摘要和占用，再标记 removing 并逐文件删除；仅删除清单中摘要匹配
的载荷和空目录，不递归清空安装根。未知文件保留；升级已经退役的路径后来出现的用户文件
也保留。已改动的受管文件会阻止自动删除。Inno 负责快捷方式、卸载项和自身文件，项目脚本
必须检查载荷与系统集成的后置状态后才能清理控制文件。Inno 在后期失败时可能已删除卸载
`.dat`、返回 0，且卸载器自删除是异步过程，所以验收必须有界等待并检查实际残留，不能承诺
失败后一定保留可重试的完整旧安装或旧卸载器。

同一 Windows 账号当前版本的 ZIP/安装版使用同一 `%LOCALAPPDATA%\ADBLab` 数据目录和配置
schema；卸载不清除此目录、`~/ADBLab`、自定义导出或设备数据。不自动导入只存在于旧便携
目录 `resources` 内的配置；已有自定义 ADB 绝对路径原样保留，目标缺失时通过现有设置重新
选择有效路径。不同版本并存不构成同时写配置兼容性保证。

真实安装/修复/升级/卸载只能在一次性 Windows 环境验收。仅修改 `LOCALAPPDATA` 不能隔离
真实 HKCU 和 Windows known folders；本机编译、冻结探针与不安装产品的原生协议 probe
也不能替代系统集成或实机验收。此前四平台 CI 构建、Windows 独立 A/B/C 升级 fixture 与正式
产品自动安装验收已通过，覆盖稳定入口、安装后 frozen 三探针、维护互斥、修复、卸载/重装
与数据哨兵。标准账户扩展验收进一步核实真实非管理员身份、HKCU/HKU 与 HKLM 边界、默认
位置及桌面/菜单快捷方式目标，并实际执行官方旧应用载荷升级、阶段进程中断/共享冲突和
安装中启动互斥。当前旧载荷固定为[官方 v3.3.4 Windows x64 ZIP](https://github.com/BlackHu-art/ADBLab/releases/tag/v3.3.4)，
按固定大小和 SHA-256 校验。旧应用使用测试安装器封装，不代表历史正式 setup。
原 v3.3.2 Release 已不可下载，更新基线不能改用
`latest`、跳过缺失资产或放宽摘要检查；版本、来源摘要与测试安装器版本须同步维护。
这些自动结果不覆盖物理断电、所有交互取消或实际设备操作。结果与四平台产物下载入口见
[首轮实施记录](../superpowers/plans/2026-10-24-windows-installer.md#验收记录)和
[补充验收记录](../superpowers/plans/2026-10-24-windows-installer-extended-acceptance.md)；本轮使用
`publish=false`，尚未正式发布。应用内交接的实现与本轮验证记录见
[升级实施计划](../superpowers/plans/2026-10-24-windows-installer-update.md)。

### 应用内安装包升级

Windows x64 安装版在“设置 → 关于”中显式检查更新，只有本次正式发布包含匹配版本的
`ADBLab-win-x64-v{version}-setup.exe`，且官方 API 提供有效大小和 SHA-256 时，才开放
“下载安装包”。源码、免安装 ZIP、其他平台及缺少可信安装资产时继续使用“前往下载”。
下载不会阻止使用应用，可以取消；重新检查会撤销旧下载及安装授权。文件位于
`%LOCALAPPDATA%\ADBLab\updates` 的独占任务目录，不改变配置和用户数据 schema。

下载并校验完成后，点击“退出并安装”，确认停止当前实例任务并保存数据。交接准备失败时
窗口仍可继续使用；真正开始关闭后沿用原关闭语义，若任务、设置或结果保存失败，不运行安装器。
关闭失败后的缓存供下次启动、重新检查同一发布并重新校验后复用，不把缓存文件视为永久授权。
其他实例或工具造成的占用仍由安装器拒绝，应用不会为升级结束其他进程。

独立冻结 helper 复制到缓存后运行，先绑定父进程身份，只有收到根入口在清理与释放安装锁后
发送的授权、并看到该进程正常退出，才在文件锁保护下复核大小和 SHA-256，打开交互安装向导。
“已交接”不代表安装完成；安装、取消、修复和维护失败遵守上一节边界。摘要来自同一官方
GitHub 发布响应，提供该信任源下的完整性，当前没有发布者代码签名。

源码与冻结 packaging 自检会检查 Windows helper。下列隔离探针已本地运行，不安装产品，
只在指定目录生成测试 EXE、独立用户缓存及诊断记录：

```powershell
.\.venv\Scripts\python.exe scripts/check_installer_update_handoff.py --helper build/runtime-helpers/adblab-update-handoff/adblab-update-handoff.exe --workspace build/installer-handoff-probe
```

独立交接探针与真实安装验收已从 Build 移出。正式版之间的完整在线升级验证范围见
[风险账本](../project-knowledge/RISKS_AND_DEBT.md)。

## CI/CD

### Build 工作流

`.github/workflows/Build-exe.yaml` 在 `main`、`codex/installer-acceptance-*` push 或手动触发时：

1. 从 `utils.app_metadata.APP_RELEASE_TAG` 读取版本，并确定是否发布：`main` push 自动发布；手动
   `workflow_dispatch` 默认 `publish=false`，只构建和上传 Actions artifacts。手动设为 `publish=true`
   时仅允许 `main`，其他分支明确失败。`codex/installer-acceptance-*` push 固定只构建，不发布，
   可通过 Git 接口启动新提交验收。仅构建允许重复已有版本；发布模式提前拒绝已有远端 tag，
   并校验 `.github/release-notes/<tag>.md`：UTF-8 正文非空，首行为 `# ADBLab <tag>`，
   标题后必须有正文。缺失、空白或版本不符均在构建前失败；仅构建模式不要求发布说明。
2. 使用 Python 3.11 安装 `requirements-build.txt`（包含运行依赖和 PyInstaller）。Linux 在源码自检前
   通过 apt 安装 EGL、udev、X11/xcb 与 Xvfb/xauth 运行库，提供 Qt、设备访问与无桌面 GUI 探针所需环境；
   具体包清单以 [Build-exe.yaml](../../.github/workflows/Build-exe.yaml) 的 Linux 安装步骤为准。
   xcb 除光标库外还依赖 shape、randr、xfixes、ICCCM 和 X11 键盘等库，
   依据见 [Qt 6.8 X11 要求](https://doc.qt.io/qt-6.8/linux-requirements.html)。安装后对当前 Python 的
   `libqxcb.so` 执行 `ldd`，列出依赖并在出现 `not found` 时立即失败；仅安装 Python wheel 无法补齐系统库。
3. 准备当前平台工具并构建 scrcpy ADB 桥接程序。macOS 和 Linux 运行源码打包自检。
   Windows 的更新助手在打包过程中生成，随打包后的程序一并自检。各平台仅安装构建依赖，
   不在 Build 内执行 Ruff、Pyright 或 pytest。开发验证范围见[测试指南](TESTING_GUIDE.md#增量验证策略)。
4. PyInstaller 构建 Windows onedir、macOS onedir `.app`、Linux onefile。macOS 使用 `macos-15-intel` 构建 x64、
   `macos-15` 构建 arm64；Python 显式选择架构并核对 machine，helper 与主程序用 file/lipo 核对架构。
5. 三平台通过 `scripts/check_build_artifacts.py frozen` 显式等待产物退出并校验退出码，避免 Windows
   windowed EXE 被 shell 启动后直接放行。探针依次检查 packaging 自检、worker `--help` 的 `--config`
   输出，以及未知中文参数的 UTF-8 错误输出和退出码 2；每项运行超时为 60 秒，另给清理最多 2 秒，超时会尝试清理进程树，
   清理未确认也判失败。随包工具检查文件、可执行权限及版本命令，系统工具不参与兜底。
   Linux 额外对源码和产物运行有超时保护的 Xvfb/xcb GUI 探针，启用 `QT_DEBUG_PLUGINS` 记录插件加载失败原因；
   macOS 另外运行 `scripts/check_macos_package.py`，验证主程序、helper 和工具的实际架构、
   嵌套签名及工具的系统动态依赖；冻结探针清除 ADB/scrcpy 覆盖变量，并将 PATH 限制为系统目录。
6. Windows 程序自检通过后，使用固定版本的 Inno Setup 编译安装程序并校验 PE 结构，
   然后压缩免安装目录。构建失败时只收集编译器准备日志和编译日志。Build 不实际安装或卸载应用，
   不创建测试账户，也不下载旧版进行升级演练。历史验收范围见
   [Windows 安装版与免安装版](#windows-安装版与免安装版)。
   Windows 只上传指定 ZIP 和 setup，Linux x64、macOS x64 与 arm64 各上传一个归档。
7. 仅发布模式进入 Release job，单独使用 `contents: write`。下载失败即停止；
   `scripts/check_build_artifacts.py release` 要求恰好五个预期版本、路径的产物：原四归档和
   Windows setup。四归档继续检查主入口、ZIP 完整 CRC 与完整 TAR/GZIP 流；setup 检查非空
   普通非重解析文件、DOS/PE/COFF/可选头、节表和区段边界，只证明 PE 静态结构。缺包、多包、
   错误版本或损坏均阻止发布。现存同版本 Release 或远端 tag
   仍会使发布失败，防止直接覆盖。Release 正文由 `gh release create --notes-file` 读取同版本说明，
   不再使用固定占位文案。发布完成后执行 "Retain latest 5 version tags"，仅统计去重后的
   `v主版本.次版本.修订号` tag，不把 annotated tag 的 peeled ref 重复计数，也不清理预发布或
   其他命名的 tag；删除超出最新 5 个的旧版本 tag 及对应 Release。读取列表或实际删除失败时
   中止步骤，无对应 Release 的旧 tag 仍可清理。被保留策略删除的历史版本不再受“存在性检查”
   保护，但仓库版本规则仍禁止复用版本号。

工作流默认权限为 `contents: read`，使用的第三方 Actions 固定到已核验的 40 字符 commit SHA。
全部任务设置 `PYTHONUTF8=1` 和 `PYTHONIOENCODING=utf-8`，避免 Windows runner 的默认代码页使中文日志输出失败。
CI 通过 `scripts/build_app.py` 生成 PyInstaller CLI 参数，和本地 `ADBLab.spec` 共用
`scripts/packaging_manifest.py` 的资源及子模块白名单。平台产物名、onefile/onedir、windowed
由 workflow matrix 决定。macOS 默认用 `resources/app-icon.png` 生成应用包的多尺寸 ICNS，
供 Finder 和程序坞读取。Windows 的 CI 和仓库 spec 使用 `icon.ico`。两者均为原色 A，`--icon` 可指定其他图标。
运行时还会加载 `resources/app-icons/` 下其余五款 PNG，切换色系不会改写包文件与系统快捷方式。
`--dry-run` 只显示命令，不构建或写入产物。
CLI 生成的 spec 位于 `build/app-spec`，资源、入口及图标路径按仓库根解析，避免默认名称
`ADBLab` 覆盖受控的根目录 spec；生成文件不进入版本控制。
CLI 与本地 spec 在构建前运行工具准备脚本，任一准备步骤失败即停止构建。onefile 继续把工具复制到
稳定的用户缓存运行；缓存缺失时补齐文件，丢失可执行权限时修复权限，保留仍在运行的有效工具文件。

`runtime-tools/` 不从 Git checkout 获取，也不要求手工上传；每个构建任务运行
`scripts/prepare_runtime_tools.py`，按 `utils/tool_manifest.py` 的固定下载地址与 SHA256 准备：

| 构建平台 | 工具来源 | 生成目录 |
| --- | --- | --- |
| Windows x64 | Genymobile/scrcpy 的 v4.1 Release：`scrcpy-win64-v4.1.zip`，包含 ADB、scrcpy/server、DLL 与许可 | `runtime-tools/windows-x86_64/` |
| Linux x64 | 同一 Release：`scrcpy-linux-x86_64-v4.1.tar.gz`，包含 ADB、scrcpy/server 与许可 | `runtime-tools/linux-x86_64/` |
| Windows / Linux x64 | Google Maven 的 AAPT2，版本与摘要见 `utils/tool_manifest.py`；包含可执行文件和 `NOTICE` | `runtime-tools/aapt2/windows-x86_64/` 或 `runtime-tools/aapt2/linux-x86_64/` |
| macOS x64 | Genymobile/scrcpy 的 v4.1 Release：`scrcpy-macos-x86_64-v4.1.tar.gz`，包含 ADB、scrcpy/server、许可及图标/手册 | `runtime-tools/macos-x86_64/` |
| macOS arm64 | 同一 Release：`scrcpy-macos-aarch64-v4.1.tar.gz`，包含 ADB、scrcpy/server、许可及图标/手册 | `runtime-tools/macos-arm64/` |

只有校验通过的已有工具目录可复用；网络、摘要或准备过程失败会停止构建。生成目录不进入 Git，
资源收集只带入当前平台工具。应用运行时不联网下载；macOS 安装与发现方式见
[macOS 工具发现](#macos-工具发现)。

发布集合的目录结构由四个 Actions artifact 名称决定，其中 `ADBLab-win-x64/` 同时含 ZIP
和 `ADBLab-win-x64-vX.Y.Z-setup.exe`；其余三个目录各含原归档。下载后可在项目根目录离线核验：

```bash
python3 scripts/check_build_artifacts.py release --directory release_artifacts --version vX.Y.Z
```

将 `vX.Y.Z` 替换为实际版本。该命令只用 Python 标准库，不需要安装应用依赖。`frozen` 检查使用
项目构建环境，并需要其中的 psutil 来清理子进程；它验证启动、打包与标准流，不连接真实设备，
不能代替 Windows/macOS 原生运行、桌面交互及投屏实机验收。

CI 侧只保留 Build（编译发布）与 Retention Audit（手动只读审计）两个工作流。
Build 在依赖安装前检查源码文本完整性，按平台构建并验证产物。实际结果以对应 Actions 记录为准。
pip 缓存按系统与架构隔离，同时考虑 requirements 和 constraints 的变化。

### 提交版本规则

- `utils/app_metadata.py` 是版本号唯一事实来源。
- `APP_VERSION` 仅在准备将 dev 代码推送到 main 分支时递增一次（默认补丁 +1），普通本地与 dev
  提交不主动递增版本号。
- 每次发布随版本提交 `.github/release-notes/<tag>.md`，其中 `<tag>` 为 `APP_RELEASE_TAG`。
  首行写 `# ADBLab <tag>`，后续正文记录实际改动、下载选择及必要的使用限制；使用 UTF-8，
  不把未执行的实机或平台验收写成已通过。说明文件供该版本 Release 使用，后续版本新增对应文件。
- 推送 main 成功后，应将已发布的 main 同步回日常本地开发分支，优先采用快进同步；同步前检查
  工作区，保留已有未提交修改，不得覆盖。本地同步沿用已发布版本，不再次递增版本号。
- 主版本和次版本只按明确的发布计划调整；当前值直接读取 `utils/app_metadata.py`。
- 不允许把多次推送共用一个版本，也不允许只修改 README、工作流或发布标签中的派生版本。
- 推送前应先比较上次推送时的版本，确认本次版本已递增；本地验证继续按增量策略选择，推送 main
  本身不触发本地全量测试。发布验收按完整门禁执行；CI Build 的范围见
  [Build 工作流](#build-工作流)，不能代替完整门禁。

### Auto-Clean 工作流

`.github/workflows/Auto-Clean.yaml` 已改为手动只读的 **Retention Audit**：只列出 workflow runs
和 releases，不带 schedule、不删除 run/release/tag，权限为 `actions: read` 和 `contents: read`。
它不执行保留期删除；发布后的版本 tag/Release 删除由上述 [Build 工作流](#build-工作流) 执行。
若未来给 Retention Audit 增加删除能力，需另行设计审批和保护环境。

## 调试方法

- 启动停顿或主窗出现前失败：先检查 `StartupDiagnostics` 的阶段记录，区分启动画面首帧、
  模块导入与主窗构造。日志服务就绪后记录进入应用诊断；早期失败保存到用户数据目录的
  `logs/startup-diagnostics.log`，无需主窗成功打开。正常启动和 Debug 启动需分别测量，不把
  单次耗时当作固定性能指标；启动时序见 [ARCHITECTURE](../project-knowledge/ARCHITECTURE.md#启动与组合根)。
- 普通 ADB 失败：packaging self-check 可确认依赖与打包资源存在，Windows/Linux 还执行内置工具
  版本命令，无法据此判断设备是否已连接。请在任务中心展开对应的失败卡片，核对错误详情和设置页的 ADB 维护状态。
  实时采集内容保留在对应功能页，归属见 [OPERATION_RESULTS](OPERATION_RESULTS.md)。应用自身异常在设置页导出诊断。
- 设备扫描：检查 `continuous_device_scan` 和 `device_scan_interval_ms`；原生扫描在有活跃
  CommandRunner 命令时跳过本轮，快速扫描不受该忙碌判断阻塞。能力恢复检查在忙碌判断前提交，
  细节见 [ADB_FAST](ADB_FAST.md#应用内自动选择)。
- Remote：观察预检 warning、scrcpy stderr/FPS 状态；先检查显式 `SCRCPY_PATH`，
  再按平台检查内置包、PATH 或 macOS Homebrew；确认工具匹配宿主架构且有执行权限。
- MobilePerf：使用左侧“性能采集”页的日志与结果目录；停止先写 `mobileperf.stop`，默认最多等待
  90 秒供报告收尾，再尝试终止进程；未确认退出时保留运行状态，不能将停止请求视为退出成功。
- 高并发/关闭问题：重点检查功能页 `request_dispose()`、Workspace 会话 registry、TaskSupervisor、
  `ProcessRunner` 全局进程表和 QThread 是否仍运行；瞬态表单再单独检查 `closeEvent`。

## 常见问题

| 问题 | 已确认原因/处理 |
| --- | --- |
| 找不到设备 | ADB 不可用、设备未授权/offline、网络 target 不完整；连接目标必须含 port |
| APK 信息解析失败 | 检查 [APK 解析工具](#apk-解析工具) 是否完整，以及 APK 是否存在且能被工具读取；保留工具返回的实际错误 |
| bugreport 转换失败 | Java 或 JAR 不可用；保留原始输出再排查 |
| Remote 提示 scrcpy 不可用 | 检查 SCRCPY_PATH；Windows/Linux x86_64、macOS x86_64/arm64 检查准备后的工具包，其他架构需兼容的系统工具 |
| Linux 提示无法加载 xcb 插件 | 检查实际缺失的系统库；缺少 libxcb-cursor.so.0 时安装 libxcb-cursor0，再运行 GUI 自检 |
