# 测试指南

## 基础约定

- 使用 pytest；`pyproject.toml` 把项目根加入 `pythonpath`。
- 使用仓库 `.venv`，诊断导入问题时核实 `sys.executable`、PySide6 和 pytest 的实际来源。
- `tests/test_ci_contracts.py` 的发布标签保留测试会执行工作流中的 `mapfile`。
  macOS 自带 Bash 3.2 缺少该命令，运行这组测试时应让 `PATH` 优先找到 Bash 4 或更高版本。
- 本地模拟 Android 文件命令时，需要支持 `stat -c`、`readlink -f -n` 和 `mv -T` 的工具。
  在 macOS 上可仅为测试进程优先使用 GNU coreutils。APFS 无法创建非法 UTF-8 文件名时，
  保留真实目录命令并在返回字节中还原该名称，仍须断言完整拒绝，不能跳过该用例。
- 检查控件绘制时，按抓取图像的实际缩放比例把逻辑坐标换为像素。给 Qt 子控件临时替换方法时，
  在销毁父窗口前退出 `monkeypatch.context()`，避免测试清理阶段再访问已经释放的原生对象。
- `tests/conftest.py` 按 `ui` marker 或显式 Qt 夹具依赖链，首次需要时创建 session 级 QApplication；
  Qt 用例结束后恢复主题、字体、Timer 和顶层窗口状态。纯逻辑用例不会因全局夹具提前创建 Qt 应用。
- Windows 离屏测试夹具注册系统中已有的中文及常用字体，即使平台能枚举部分字体也补齐，确保
  中文字形和实际字体尺寸参与布局验证；生产应用仍使用正常的 Qt 字体发现机制。
- macOS 的真实 MainFrame、FluentWindow 和 FluentDialog 测试使用 Cocoa，包括应用管理的预设弹窗：
  `QT_QPA_PLATFORM=cocoa .venv/bin/python -m pytest -q <测试节点>`。
  无边框适配会把原生窗口句柄作为 NSView 访问，不能使用 offscreen 的模拟句柄；仅普通 QWidget
  的测试仍可显式选择 offscreen。
- 测试主要使用 monkeypatch、临时目录和轻量 fake/stub，不默认连接真实 Android 设备。
- `ui` 与 `integration` marker 以 `tests/conftest.py` 的集中登记为主：`_UI_TEST_FILES` 标记整份
  Qt 测试文件，`_UI_TEST_FUNCTIONS` 标记混合文件中的 Qt 节点，`_INTEGRATION_TEST_FILES` 标记集成文件；
  收集时也根据 `_QT_FIXTURES` 自动给直接或间接依赖 Qt 夹具的节点加上 `ui`，保留 `integration` 标记。
  少数文件在文件内就地 `pytestmark` 或函数级 `@pytest.mark` 标注；新增 Qt 用例核实实际分类，
  混合文件按节点标记 Qt 用例，不能因为文件名像纯逻辑就漏标。
  两份整文件清单互斥。录屏工具栏测试登记在集成清单中，通过 Qt 夹具自动取得 `ui` 标记，
  可用 `-m "ui and integration"` 选取。
  `unit` marker 已注册但尚未系统分配，不能把 `not ui` 等同为显式 unit 集。
- `not ui` 只改变测试选择，不承诺完全不导入 Qt：全集收集及部分 Controller 模块仍会导入 Qt。
  `test_test_collection.py` 另以禁止 Qt 导入的子进程验证明确的纯逻辑集合，并验证纯逻辑与 Qt
  用例交替执行时的界面、归档存储隔离。显式依赖 `qt_application`、`isolated_ui_state` 或其 probe
  的用例会启用完整 Qt 清理。iOS 自动扫描隔离和背景图替换只在 Qt 夹具内设置。
- `test_architecture_contracts.py` 核对服务层导入、外部进程启动位置和入口参数文档。
  `test_flat_feature_navigation.py` 对照实际挂载的业务路由与[路由表](../project-knowledge/BUSINESS_FLOW.md#workspace-路由目录)。

## 测试域

以下都是用于定位的入口，先找与当前行为对应的函数。不要把同一行或同名前缀当作执行清单。
[按问题定位](../project-knowledge/MODULE_MAP.md#按问题定位)列出界面名称、常见现象和当前实现。

| 测试域 | 代表性入口 | 主要覆盖 |
| --- | --- | --- |
| 执行、配置与存储 | `test_command_outcomes.py`、`test_model_processes.py`、`test_settings_persistence.py`、`test_device_store_concurrency.py` | CommandRunner/ProcessRunner、ADB model、设置迁移、原子写与故障恢复 |
| ADB 执行环境与快速命令 | `test_adb_resolver.py`、`test_adb_clients.py`、`test_adb_runtime.py`、`test_qt_adb_runtime.py`、`test_adb_fast.py` | 客户端候选解析与偏好、只跑 `adb version` 的来源识别与失败分类、能力探测、双后端选择、恢复代次、超时/取消、不重放命令和 Qt 状态投递；业务调用方另选对应 model/service 测试 |
| 原生客户端准入与设备扫描 | `test_adb_client_admission.py`、`test_device_scan_lifecycle.py`、`test_device_scan_cleanup.py`、`test_native_launcher.py` | 排队计入总预算、超时/取消后不启动、失败不伪造空设备快照、自定义服务不被本机恢复替代，以及直接客户端退出与清理未确认的区别 |
| 应用更新检查 | `test_app_update.py`、`test_qt_app_update.py`、`test_settings_typography.py` | 正式版本与链接校验、受控网络响应、超时/限流/关闭、主窗口显式触发和多语言卡片；后两者纳入 `ui` marker，测试不依赖外网 |
| 无线配对 | `test_adb_pairing.py`、`test_native_command_scope.py`、`test_qt_adb_pairing.py`、`test_device_connection.py`、`test_wireless_connection_history.py`、`test_wireless_pairing_layout.py` | 服务使用脚本化命令与时钟，Qt 使用离屏窗口；覆盖精确身份、秘密、预算、取消/关闭、历史保存及三语言布局，不默认连接真实手机 |
| Operation 与 Controller | `test_phase1_operations.py`、`test_device_batch_use_case.py`、`test_phase2_install_batch_use_case.py`、`test_phase2_install_batch_gate.py` | operation 身份、批次状态、取消、晚到结果与路由 |
| Workspace 与任务中心 | `test_workspace_feature_host.py`、`test_task_center.py`、`test_task_timeline.py`、`test_page_scroll_edges.py`、`test_task_history.py` | 深层路由、会话释放、任务卡展开与失败定位、滚动条拖动和边距、兼容历史 |
| 通用操作结果与诊断 | `test_action_results.py`、`test_action_feedback.py`、`test_action_result_presentation.py`、`test_diagnostics.py`、`test_console_log_level.py`、`test_console_colors.py` | 请求身份、链式子命令与设备计数、忙碌和晚到结果、正文/附件可达、字号与窄窗、诊断容量及原子导出；控制台级别白名单、阈值过滤与颜色探测缓存 |
| 测试归档与参数方案 | `test_run_library.py`、`test_run_library_ui.py`、`test_run_library_integration.py` | 跨重启记录、参数复用不自动执行、损坏/未来版本保护、后台写入失败和关闭排空；页内结果另见 `test_run_results.py`、`test_run_results_host.py` |
| UI、主题与响应式 | `test_main_window_layout.py`、`test_responsive_layout_controller.py`、`test_settings_typography.py` | 导航、主题、字体、DPI、断点重排、无障碍与瞬态交互 |
| 快速滚动与卡片复用 | `test_task_timeline.py`、`test_scroll_reflow_efficiency.py` | 首屏空闲预取、未读身份、悬停复用、翻页与局部重排 |
| 镜像输入 | `test_ios_native_preview.py`、`test_ios_preview_geometry.py`、`test_ios_mirror_keyboard.py` | 画面映射、切窗中断、抬指、在途回执、按键与文字队列 |
| Monkey 与性能页交互 | `test_monkey_layout.py`、`test_monkey_preparation.py`、`test_performance_responsive.py` | 分组布局、查询显隐、输入保留、诊断常显与日志结果可达；这些 Qt 用例纳入 `ui` marker |
| 界面语言与材质 | `test_i18n.py`、`test_application_languages.py`、`test_dialog_languages.py`、`test_navigation_rendering.py` | 词库与格式参数、实际主导航及业务页语言、显示标签与设备参数隔离、共享材质及动画中间帧；这些 Qt 用例纳入 `ui` marker |
| App、文件与媒体 | `test_app_manager_selection.py`、`test_file_explorer_service.py`、`test_screenshot_page.py`、`test_screenshot_io.py`、`test_recording_action_admission.py` | 应用管理、路径与传输、截图批次、后台解码、删除快照、页面释放、录屏停止与保存重试 |
| Remote 与 MobilePerf | `test_remote_services.py`、`test_model_mobileperf.py`、`test_mobileperf_runner_concurrency.py` | scrcpy/输入、隔离子进程、报告与并发排空；采样预算与周期共享见 `test_mobileperf_query_budget.py`、`test_mobileperf_sampling.py`，结果图表见 `test_perf_chart_data.py` |
| 远端进程归属与停止 | `test_monkey_process_ownership.py`、`test_monkey_lease_shell.py`、`test_recording_ownership.py`、`test_mobileperf_owned_processes.py`、`test_mobileperf_monkey_lifecycle.py` | 按本次任务的 PID/starttime 和租约停止、取消后保留未确认义务、宿主 worker 退出后的客户端收尾；不把本机进程退出等同于设备任务已释放 |
| 生命周期与探针 | `test_model_shutdown_admission.py`、`test_window_lifecycle.py`、`test_gui_startup.py`、`test_mainframe_startup.py`、`test_startup_splash.py`、`test_startup_process.py`、`test_startup_diagnostics.py`、`live_logcat_close_probe.py` | 关闭准入、启动首帧与历史加载门禁、早期失败诊断与清理错误优先级、父 GUI 阻塞时动画刷新、QObject 晚到回调、线程/进程释放；启动相关 Qt 测试归入 `ui` marker |
| 静态与构建契约 | `test_ci_contracts.py`、`test_comment_language.py`、`test_doc_links.py`、`test_runtime_tools.py` | workflow 权限、注释/文档检查器、资源和打包路径 |

## 执行命令

### 增量验证策略

从 `git rev-parse --show-toplevel` 确认项目根，用仓库解释器运行。macOS 和 Linux 使用
`.venv/bin/python`，Windows 使用 `.venv\Scripts\python.exe`。先核对目标行为、失败条件和调用方。
现有脏文件和历史验证命令不能自动扩大范围。

以任务卡首次跳转为例，先执行单个节点。

```sh
.venv/bin/python -m pytest -q tests/test_task_timeline.py::test_first_archive_jump_after_idle_does_not_build_a_screen_of_new_cards
```

- 指定具体节点或明确同一契约的文件。存在参数化、动态收集或间接启动时，先检查夹具与子进程，
  必要时对目标文件使用 `--collect-only -q`。跨页面关键词、整个目录或模块通配符不能说明相关性。
- 同一问题只在实机出现时，先核对平台、输入方式、窗口焦点与数据。隔离设备操作和用户配置。
  不通过重复执行整组用例代替实窗复现。用户明确限制范围时，遵循该范围。
- 滚动对照保持同一窗口、缩放比例、数据和输入序列。区分首次打开与连续操作，单列未读数量、
  是否带焦点或悬停。记录输入处理时间与实际绘制情况，耗时超过单帧预算的次数不能直接作为丢帧数。

| 本轮修改 | 首先执行 | 何时扩大 |
| --- | --- | --- |
| 纯文档、规则文字或普通注释 | 文档检查、注释检查、`git diff --check` | 注释为 doctest/工具指令，或改了检查器时运行其直接测试 |
| 单函数、单页面或明确缺陷 | 覆盖当前入口与失败行为的节点/文件 | 受影响调用方、同页状态或共享控件的关联测试 |
| 测试替身、断言或收集 marker | 修改文件的直接测试；marker 用 collect-only 核对选择 | 混合文件的 UI/非 UI 边界或相邻契约 |
| Qt 夹具、主题、布局或生命周期 | 直接回归及共享该状态的代表性组合 | 有顺序污染证据时重现原始组合与销毁/晚到回调 |
| 命令、设置、并发或进程边界 | 成功、失败、取消、重复启动、关闭的直接测试 | 实际消费者和调用链，无法界定时才评估全量 |
| 入口、资源、运行时路径或打包 | 对应测试与源码 packaging self-check | 构建和实际产物自检按构建指南及授权范围执行 |

全量 pytest 只由以下任一条件触发，并须等相关生产代码、测试和方案稳定后集中执行：

1. 用户明确要求“全量测试/完整测试套件”；“检查并验证”“完成长任务”不等同于该要求。
2. 当前任务是正式发布验收，或已有明确的合并验收要求指定完整快照。
3. 已沿调用链分析，但共享核心改动的影响范围仍无法可靠界定；说明具体无法界定的边界。
4. 当前任务明确需要完整基线对照。仅距上次执行时间较长不构成触发条件。

Build 和本地 pre-commit 均不运行 pytest。按上述条件选择本地测试，普通局部修改及 dev 推送 main
本身不强制本地全量。

执行全量前记录触发项、关联验证结论和代码已稳定的依据。多 agent 各自只跑直接与关联测试，
主任务合并检查清单并决定一次集成验证，避免每个子任务重复全量。

失败后先定位失败节点和污染组合；修复后先重跑直接及关联集，不能因“上次全量失败”自动再跑
全量。只有上述触发条件仍成立且需要新的完整快照，或关联集仍无法界定影响时才重跑，并记录
新的原因。全量通过后发生局部修改也适用同一规则。

已通过且没有新改动、新失败或未解决疑点的检查不重复执行。报告给出实际命令、结果和本轮验证
范围；历史全量通过仅是历史快照。没有触发全量而未跑全量，不是验证缺失。

### 计算后端与性能对照

先[安装本机扩展](BUILD_AND_RUN.md#rust-计算扩展)，再用相同解释器检查实际加载的模块。
进程表或帧时间计算变更时，按受影响路径选取
[进程候选与后续查询](../../tests/test_mobileperf_sampling_regressions.py)和[帧时间与取消](../../tests/test_mobileperf_metric_compatibility.py)。
要覆盖输入反序、未选中包占用同一 PID、重复窗口与未闭合段、焦点变化，分别核对缺样、有效空表和实际命令次数。
新扩展还需在当前解释器运行[接口用例](../../tests/test_native_metrics.py)，确认旧扩展会被明确拒绝。

API 16 的业务入口要求 Rust，历史 `auto` 和 `rust` 配置都不会自动退回 Python。为复核旧算法，
在独立目录用对应提交与匹配的 wheel 运行相同样本。保留输入摘要、首轮、原始计时和退出状态。
不要在日常虚拟环境反复切换 API 版本。以下命令以 macOS 为例，按改动范围选取相关组。

```sh
.venv/bin/python scripts/build_native.py --verify
cargo fmt --all --manifest-path native/Cargo.toml --check
cargo test --locked --manifest-path native/Cargo.toml -p adblab-core
PYO3_PYTHON="$PWD/.venv/bin/python" cargo clippy --locked --manifest-path native/Cargo.toml --workspace --all-targets -- -D warnings
.venv/bin/python -m pytest -q tests/test_build_native.py tests/test_native_metrics.py tests/test_gui_bootstrap.py
.venv/bin/python -m pytest -q tests/test_app_package_details.py tests/test_app_permissions.py tests/test_app_queries.py tests/test_app_manager_worker_users.py tests/test_monkey_preparation.py tests/test_performance_metadata.py tests/test_apk_analysis_results.py
.venv/bin/python -m pytest -q tests/test_perf_chart_data.py tests/test_performance_result_loading.py
.venv/bin/python -m pytest -q tests/test_mobileperf_output_integrity.py tests/test_mobileperf_metric_semantics.py tests/test_mobileperf_parsers.py tests/test_model_mobileperf.py::test_mobileperf_excel_truncates_long_csv_sheet_names_for_report
.venv/bin/python main.py --mobileperf-worker --self-check-report
.venv/bin/python -m pytest -q tests/test_document_preview.py tests/test_file_explorer_preview.py tests/test_screenshot_page.py tests/test_screenshot_workspace_layout.py
.venv/bin/python -m pytest -q tests/test_directory_snapshot.py tests/test_file_listing_security.py tests/test_file_explorer_population.py tests/test_file_modified_sort.py tests/test_file_explorer_text.py
QT_QPA_PLATFORM=cocoa .venv/bin/python -m pytest -q tests/test_phase2_live_logcat_gate.py tests/test_ios_live_log_worker.py tests/test_live_logcat_render_batches.py tests/test_log_export_ui.py
```

[完整响应](../architecture/adr/0015-native-response-snapshots.md)改动需分别检查未选中行的身份冲突、损坏段边界、未知与零、
批次闭合、原始用户和取消前后交付。采样结果同时核对实际 CSV、曲线及工作簿。iOS 需核对控制行前缀、
跨批续行和冻结导出。接口自检只证明计算可用，不计入桌面或真机验收。

[应用与连续采样](../architecture/adr/0016-native-application-sampling.md)按改动选择清单第二步失败、同级焦点冲突、
帧重复与窗口切换、PID 暂缺与恢复、失败轮次等待和取消。图标检查两个返回次序与旧用户失效，
日志检查脱敏后的等级和导出，文本检查原始字节、粘贴、输入法提交与撤销。
[第十一阶段验收](../reviews/2026-12-31-rust-stage-11-acceptance.md)记录样本与平台边界。

[ADB 回执与流量](../architecture/adr/0017-native-adb-replies.md)改动按入口核对
[命令双通道](../../tests/test_command_outcomes.py)、[模拟器与设备代次](../../tests/test_adb_runtime.py)、
[备份](../../tests/test_app_archives.py)和[流量 CSV](../../tests/test_mobileperf_metric_semantics.py)。
保留空成功、明确拒绝、未确认、取消和不重放对照。变更 ADB 传输文件时检查 scrcpy 独立入口的构建摘要和自检。
[第十二阶段验收](../reviews/2026-12-31-rust-stage-12-acceptance.md)记录实际范围。

缺失扩展、错误架构或版本不符应明确失败。源代码和打包环境分别核对实际导入位置，
用专用自检验证报告子进程和工作簿。安装器和真实目标系统的验证不可用跨目标静态检查替代。

对报告抽查末行公式、超宽表、链接、富文本、空缓存和错误关系，验证旧文件与源 CSV 保留。PDF 翻页确认只传输一次。截图页分别验证工具借还、右侧单列的菜单焦点和待保存目标。
图表检查同时关注缺列、混合时间、跨行字段、中途 I/O 错误、取消和归档。日志检查覆盖
高亮与导出、查询期间追加和淘汰、重复命中、扩展大小写折叠和关闭。任务正文另查原文区间、回绕、连按及取消。
[批次 6–7](../reviews/2026-12-30-rust-stage-8-batches-6-7-acceptance.md)区分两种字符语义及平台结果。Excel 对照检查
单元格的值和类型、宽度、图表缓存及位置，另测特殊单元格重读、缺失图表、CRC 异常、
磁盘写满、封装取消、共享冲突和旧报告保留。按[输入上限](../project-knowledge/DATA_FLOW.md#excel-汇总报告)
分别测等于与超出边界，行数可以缩小上限模拟。多目标 CPU 须区分缺样、零和有效值，覆盖反序及子进程短行。
目录对照先按[基础约定](#基础约定)准备本地命令，检查无效尾部、同名、链接和特殊字符的整份拒绝或保留。
针对目录排序，用 `test_file_explorer_population.py` 核对连续点击、切换目录、关闭和异常时保留原快照，
用 `test_file_modified_sort.py` 核对时间分组。整机内存还要覆盖 `Free RAM` 缺项、零值、部分与全部
进程缺样，核对 `test_mobileperf_metric_semantics.py` 和 `test_mobileperf_output_integrity.py` 的队列与报告断言。

[离线基准](../../scripts/benchmark_hotpaths.py)用合成数据和临时配置目录。每个场景独立启动，
固定同一平台、解释器、Qt 插件及窗口尺寸。默认离屏运行，不启动设备会话。

```sh
for rows in 7200 259200; do
  for task in metrics result; do
    .venv/bin/python -m scripts.benchmark_hotpaths "$task" --rows "$rows" --rounds 20
  done
done
.venv/bin/python -m scripts.benchmark_hotpaths chart --rows 7200 --rounds 20
for rows in 8000 12000 20000 50000; do
  .venv/bin/python -m scripts.benchmark_hotpaths logs --rows "$rows" --rounds 20
done
for task in metrics result; do
  .venv/bin/python -m scripts.benchmark_hotpaths "$task" --wide-csv --quoted-windows adjacent --rows 43200 --rounds 20
done
.venv/bin/python -m scripts.benchmark_hotpaths logs --log-mix fold --rows 50000 --rounds 20
.venv/bin/python -m scripts.benchmark_hotpaths report --sampled-memory --rows 43200 --rounds 20
.venv/bin/python -m scripts.benchmark_hotpaths directory --from-rows 24 --rows 50000 --rounds 20
.venv/bin/python -m scripts.benchmark_hotpaths directory --directory-filter --rows 50000 --rounds 20
for order in unique repeated mixed size size-all type; do
  .venv/bin/python -m scripts.benchmark_hotpaths directory --order "$order" --rows 50000 --rounds 20
done
.venv/bin/python -m scripts.benchmark_hotpaths task-search --rows 32768 --rounds 20
for pattern in same last mixed wrap; do
  .venv/bin/python -m scripts.benchmark_hotpaths log-filter --rows 50000 --pattern "$pattern" --rounds 20
  .venv/bin/python -m scripts.benchmark_hotpaths log-filter --rows 50000 --pattern "$pattern" --rounds 20 --reverse
done
.venv/bin/python -m scripts.benchmark_hotpaths android-intake --keyword-case long --rows 8000 --rounds 20
.venv/bin/python -m scripts.benchmark_hotpaths android-replay --keyword-case long --rows 8000 --rate 20000 --render --rounds 20
.venv/bin/python -m scripts.benchmark_hotpaths report --rows 7200 --rounds 20
for rows in 24 128 129 2048 4096 10000 50000 100000; do
  .venv/bin/python -m scripts.benchmark_hotpaths directory --rows "$rows" --rounds 20
done
.venv/bin/python -m scripts.benchmark_hotpaths android-intake --rows 50000 --rounds 20
for rate in 20000 100000 0; do
  .venv/bin/python -m scripts.benchmark_hotpaths android-replay --rows 8000 --rate "$rate" --rounds 20
  .venv/bin/python -m scripts.benchmark_hotpaths android-replay --rows 8000 --rate "$rate" --render --rounds 20
done
for every in 100 2; do
  .venv/bin/python -m scripts.benchmark_hotpaths ios-filter --rows 50000 --every "$every" --rounds 20
done
for rate in 0 4000; do
  for sample in short long; do
    .venv/bin/python -m scripts.benchmark_hotpaths ios-replay --ios-sample "$sample" --rows 8000 --rate "$rate" --render --rounds 20
  done
done
```

- `metrics` 逐轮检查四份 CSV 的八条曲线。前后版本相同规模的 `curves_sha256` 必须一致。
  `rows` 为每份文件的行数。`chart` 分别测量写入和控件抓图。
- `metrics`、`chart` 和 `result` 可附加 `--wide-csv --rows 43200`。此组按双进程采集的列结构
  生成合成数据，包含内存表的 `datatime`、重复列和流量空值。`--quoted-windows` 控制带逗号的窗口名，
  `none`、`sparse`（默认）、`adjacent` 和 `all` 分别指没有、每万行一处、开头相邻两行和全部记录。
- `result` 使用真实的结果线程、信号和 Qt 图表。耗时从提交结果查询到控件可抓图，
  目录发现用固定结果替代，排除设备采集、Excel 生成和显示器刷新。
- `task-search` 使用 128 字符一行的正文。默认 32,768 行，分开报告英文、中英混排、相邻或间隔块含 K 的查找耗时。
  每轮核对原文命中范围，查找计时不含样本构造及显示。交互另测 `test_action_feedback.py` 和 `test_task_timeline.py`。
- `log-filter` 在 1080×640 页面切换等级。`same` 保留全部，`last` 只改末行，`mixed` 每八行剔除一条，
  `wrap` 另打开软换行。`--reverse` 先恢复再筛选。每个方向分别取就绪、同步追加和事件间隔，
  在计时外核对记录身份和命中数。相同结果还要核对零次清空、追加与搜索索引重建。
  基线、测量方法及限制见[批次 6–7 验收](../reviews/2026-12-30-rust-stage-8-batches-6-7-acceptance.md)。
- `logs` 在末尾安排 32 条命中，交替查找中文和英文，分别验证连续回车与 F3 的逐行定位和回绕。
  `--log-mix arrow` 和 `fold` 每 401 行插入一个箭头或 ß，`dense` 使每一行都有 ß，默认 `plain`。
  大缓存的首次定位包含输入合并等待。全部记录由 Rust 计数。短日志可以在一次界面时间片内完成。
- [目录和实时日志回放](../../scripts/benchmark_live_views.py)在同一台机器交换两组运行顺序，每组
  首轮单列，再测 20 轮。`gap_ms` 是各轮 1 毫秒 Qt 定时器观察到的最长间隔，包含调度开销。
  `backend` 表示扩展可用性，是否调用见[输入边界](../project-knowledge/ARCHITECTURE.md#原生计算边界)。
  - `directory` 交替两组文件名，走目录线程、临时文件、结束标记和原始页面。分别记录解析、
    新首行首次收到绘制事件、允许操作和抓图完成的时间。设备端命令和 USB 传输不计入。
    加 `--from-rows 24 --rows 50000` 模拟从路径栏回车往返，按 `forward` 与 `reverse`
    分别统计两个方向。核对新首尾行、原选区失效和首项真实路径。此选项与排序及筛选互斥。
    加 `--order unique`、`repeated`、`mixed` 或 `size` 时改测互异日期、重复日期、混合格式或大小。
    `--order type` 使用八类扩展名和目录，按原始类型稳定排序，上级入口与目录同组。
    复用 1080×640 页面，每轮恢复同一乱序快照，交替升降序。`ready_ms` 从表头处理开始到重新允许
    文件操作，包含选择恢复。`size-all` 在全选状态下按大小重排。校验完整顺序、上级入口、选中项和当前单元格。
    `--directory-filter` 单独计时精确筛选、切词、清空三次操作，检查隐藏选择和滚动范围。
    建议覆盖 128、129、2,048、4,096 和 50,000 项。
  - `android-intake` 将已解码行分为每批 100 行，分别计时日志头解析和隐藏页接收。
    `android-replay` 使用真实读取线程、协调线程、Qt 投递和回执，并向页面交付采集终态。
    对照旧版时应同步使用相同的两份回放脚本。`--rate 0` 表示不限速突发。
    每轮核对接收次序及数量。`submitted`、`received`、`dropped` 合计包含首轮。
    `after_last_read_ms` 从读取最后一行到本轮就绪，`pending_peak` 为批次交付时采样的最大待绘行数。
    `acknowledged_batches`、`rendered` 分别累计已回执批数和每轮结束时仍在文档中的记录数。
    隐藏页保留记录但不绘制，不能用 `rendered` 判断丢失。
    默认隐藏页面以分离投递成本。`--render` 启用可见页面，记录首批内容的绘制事件，
    等待文档排空并逐字核对保留的全部原文。两种场景的 `ready_ms` 终点不同。
    定速回放应对照首批延迟、丢弃数和进程 CPU 时间，墙钟时间受输入速率约束。
    两者均可加 `--keyword-case long`。`short`、`long`、`ascii`、`mixed`、`fold` 分别生成中文短行、
    中文长行、英文短行、部分和全部含 ß 的长行。每十行有一行两处命中 `render`。设 `--rows 8000` 时，
    `android-intake` 的关键词场景连续处理三轮缓存（24,000 行），核对保留原文、命中与导出，
    `max_batch_ms` 记录最慢的单次同步接收。`android-replay` 仍按指定行数经过读取线程，单独测事件间隔。
  - `ios-filter` 交替按回车切换进程，`--every 100` 和 `--every 2` 分别命中 1% 和 50%。
    分开记录按键处理返回和可见文档构建完成的耗时。该项不含 USB 读取或关键词搜索。
  - `ios-replay` 经 USB 日志线程和 Qt 页面回放合成管道，逐条核对内容、进程、PID、等级、续行和脱敏。
    `--ios-sample short` 和 `long` 分别使用短行和千字长行，加 `-legacy` 改为旧式 40 位标识。
    `--rate 0` 测突发，指定正值按行限速。`--render` 包含可见文档绘制，去掉则只消费和回执。
    先核对 `received` 与 `dropped` 再比较耗时。丢行时整页处理量不同，应比较保留率和首屏，
    不能用少绘制的耗时计算整页加速比。
- `report` 使用双进程六张表，每 600 条采样产生一次 PID 变更。`report_ms` 从进入 `Report`
  到工作簿校验、原子发布和暂存清理完成，排除输入准备、基准脚本的额外核验和 Qt 结果查看。
  `report_cpu_ms` 记录同一过程的进程 CPU 时间。每轮复核 ZIP、表数、图数和 XML 摘要稳定性。
  使用 `--report-values` 指定样本。`integer` 为默认值，`steady` 和 `varied` 分别模拟低波动和
  高变化的内存小数，`gaps` 在两个进程中交错写入缺样与零，`multiline`、`formula` 验证末行兼容。
  例如 `python -m scripts.benchmark_hotpaths report --sampled-memory --report-values steady --rows 43200 --rounds 20`。
  同一输入前后版本的 `charts_sha256` 应相等。另用相同查看器检查打开、图例和绘图位置。
  `--sampled-memory` 只在第 1、10、20 等轮写整机内存，其他高频表保持原采样数。
  对比同一写入器的压缩策略时，核对 `sheets_sha256`、`charts_sha256` 和 `xlsx_bytes`。
  与旧 Python 写入器的字符串存储形式不同，跨写入器需读回比较单元格内容。
  归档前用 [输出完整性用例](../../tests/test_mobileperf_output_integrity.py)核对工作表和图表结构中尚未写入数据行及坐标点。
  归档后解析实际 ZIP 成员，检查行数、横轴和系列值。模拟取消、磁盘满及 CRC 错误时在 ZIP 成员打开或归档关闭处注入，
  以便覆盖流式写入和普通文件两种封装方式。失败时旧报告须保持原样，所有暂存句柄都须已关闭。
  大样本可用 `report --rows 259200 --rounds 0`，只记录首轮，不计算稳态百分位。
- `submit_cpu_ms` 和 `first_hit_cpu_ms` 分别记录报告加载至控件抓取、查找至首次定位的进程 CPU 时间。
  计入同一进程内的多个线程，排除等待，不能解释为系统 CPU 占用率。
- `first` 为单独计时的第一轮，稳态从下一轮计算中位数、最近秩 P95 和最大值。
  `event_gap_ms` 记录每轮处理 Qt 事件之间的最大间隔，不能直接折算成丢帧数。
  `peak_mib` 含解释器、数据准备和 Qt。阈值判断以相同数据、同机完整路径的对照为准。

Windows 在[安装扩展](BUILD_AND_RUN.md#rust-计算扩展)后用 PowerShell 执行下列命令。
旧版本对照使用独立的源码目录和对应解释器。以下命令仍待 Windows 原生复验。

```powershell
.\.venv\Scripts\python.exe scripts/build_native.py --verify
if ($LASTEXITCODE) { throw "native verification failed" }
foreach ($task in 'metrics', 'result') {
    .\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths $task --wide-csv --quoted-windows adjacent --rows 43200 --rounds 20
    if ($LASTEXITCODE) { throw "$task failed" }
}
.\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths logs --log-mix fold --rows 50000 --rounds 20
if ($LASTEXITCODE) { throw "logs failed" }
.\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths report --rows 7200 --rounds 20
if ($LASTEXITCODE) { throw "report failed" }
.\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths report --sampled-memory --rows 43200 --rounds 20
if ($LASTEXITCODE) { throw "sampled report failed" }
.\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths directory --from-rows 24 --rows 50000 --rounds 20
if ($LASTEXITCODE) { throw "directory switching failed" }
foreach ($order in 'unique', 'repeated', 'mixed', 'size', 'size-all', 'type') {
    .\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths directory --order $order --rows 50000 --rounds 20
    if ($LASTEXITCODE) { throw "directory $order failed" }
}
.\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths android-intake --keyword-case long --rows 8000 --rounds 20
if ($LASTEXITCODE) { throw "live keyword intake failed" }
.\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths android-replay --keyword-case long --rows 8000 --rate 20000 --render --rounds 20
if ($LASTEXITCODE) { throw "live keyword replay failed" }
foreach ($task in 'directory', 'android-intake', 'ios-filter') {
    .\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths $task --rows 50000 --rounds 20
    if ($LASTEXITCODE) { throw "$task failed" }
}
foreach ($rate in 20000, 100000, 0) {
    .\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths android-replay --rows 8000 --rate $rate --rounds 20
    if ($LASTEXITCODE) { throw "replay failed" }
    .\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths android-replay --rows 8000 --rate $rate --render --rounds 20
    if ($LASTEXITCODE) { throw "render failed" }
}
```

Windows 启动器只测本机已确认来源的程序。安装版须通过安装身份检查，测量期间持有运行锁。
便携版使用当前版本的 ZIP 解压目录，入口旁须有普通 `_internal` 目录。
下列原生测量待 Windows 主机确认，将 `.\portable` 换为实际解压位置。

```powershell
$tag = .\.venv\Scripts\python.exe -c "from utils.app_metadata import APP_RELEASE_TAG; print(APP_RELEASE_TAG)"
.\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths launcher --app "$env:LOCALAPPDATA\Programs\ADBLab\ADBLab.exe" --rounds 20
.\.venv\Scripts\python.exe -m scripts.benchmark_hotpaths launcher --app ".\portable\ADBLab-win-x64-$tag.exe" --rounds 20
```

此场景交替直启和经 `--adblab-native-launch` 启动同一基础解释器，验证标准输出、标准错误
及退出码 7，在 `launcher_target` 标明 `installed` 或 `portable`，报告每轮配对差值。
首轮不表示系统冷缓存。只有命令耗时符合预期时才进一步核对
`test_native_launcher.py`、`test_native_process.py` 中 Windows 专属的取消和属主退出行为、
安装维护锁、升级交接及 [ADB 执行策略](ADB_FAST.md)。该基准不测试设备或修改启动策略。

### 完整门禁命令

完整门禁只在增量策略列出的触发条件成立时执行：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m pyright
git diff --check
```

`pytest --collect-only` 只用于发现和选择测试，不属于完整门禁：

```powershell
.\.venv\Scripts\python.exe -m pytest --collect-only -q
```

测试数量、耗时和通过结果只属于执行当时的工作树，写入任务/发布记录，不作为长期指南内容。
`not ui` 会选择 integration 和其他未标为 UI 的项目，不能把它等同为显式 unit 集：

```powershell
.\.venv\Scripts\python.exe -m pytest -q -m "not ui"
```

packaging self-check、完整构建和实机测试按实际触及边界另选，见
[BUILD_AND_RUN](BUILD_AND_RUN.md#测试与检查)，不由全量 pytest 自动连带触发。

## 隔离与替身

- 应用管理与文件浏览的普通交互以 `gui/features/` 为入口。
  `test_app_manager_module_compatibility.py` 和 `test_file_explorer_module_compatibility.py`
  专门核实旧导入顺序和替换点。仅改变页面表现时，无需因此启动所有兼容子进程。
- [图标退出检查](../../tests/icon_cleanup_probe.py)分别打开应用表格、应用图标或文件预览，
  用受控数据关闭并再次打开页面，核对窗口销毁、计时器、结束标记及解释器退出码。
  子进程直接运行场景，避免再次启动其他 pytest 文件。排序、元数据和目录浏览仍由各自的行为用例覆盖。

- pytest `monkeypatch` 替换 subprocess、路径解析、设置和 platform/frozen 状态。
- fake process 实现 `poll/terminate/kill/wait/stdout` 等协议，验证 ProcessRunner 和 MobilePerfRunner。
- `tmp_path` 隔离 JSON/YAML/截图/报告/临时配置。
- 需要真实 AppSettings 读写语义时显式使用 `isolated_app_settings`，它隔离配置路径、旧配置路径和
  单例，在路径恢复前对本用例创建的每个 owner 调用 `close()`，排空被替换的 Timer 和同步保存；
  模拟重启须先关闭旧 owner 再切换单例。故意保存失败时 False 仍代表资源已排空，不额外要求落盘成功。
  轻量页面替身仍可按需替换 `AppSettings.instance()`；关闭链替身应提供真实消费的 `close()` 结果协议。
- 全局 `isolated_run_library_storage` 夹具把归档服务及已加载 Qt 协调器的存储入口指向 `tmp_path`；
  第一次 Qt 用例按需加载并隔离协调器，不为纯逻辑测试主动导入 GUI。
  其他设置、设备历史及导出路径仍须由具体测试替换，不能由该夹具推断所有用户数据已隔离。
- Qt 测试直接验证可观察行为，并替换外部 service；不依赖无业务意义的私有字段不存在断言。
  Windows 离屏会话由 `qt_application` 注册系统中已有的中文及常用字体，即使字体库已能枚举
  部分字体也要补齐；原生 Windows 插件和其他平台沿用自身字体发现，不改变生产字体回退。
- fake/stub 必须实现被测边界实际消费的状态与失败语义，不能靠默认成功、随意的 `getattr`
  回退或自动吞错绕过真实协议。断言可以检查必要的调用参数与资源归属，不复制实现步骤。
- UI 隔离夹具通过 [生命周期辅助器](../../tests/ui_lifecycle_helpers.py) 请求窗口 owner 停止资源，
  在有界事件循环内确认后代 `QThread` 已实际 join；未完成启动的主窗口另等待真实启动中止边界。
  辅助器接管自动关闭删除与已排队的 `deleteLater`，只在 GUI 测试 teardown 的安全边界释放对象树。
  超时保留对象树并报告失败，后续清理重试保留对象，不强制终止线程。
  仅调用 `close()` 或 `processEvents()` 不能证明 QObject 已释放；生命周期
  回归同时观察销毁信号、计时器停止和晚到回调。`isolated_ui_state_probe` 夹具记录每个新顶层
  窗口的 `timer_stopped` 与 shutdown 结果，可直接用于这些断言。
- 清理夹具是兜底，不替代测试主体对关闭/取消的断言。仅已销毁 QObject 可被识别后跳过；活对象
  的 shutdown/close 异常必须暴露，失败后仍尽力释放资源，不能用宽泛 `except: pass` 掩盖问题。
  布局测试也须隔离页面激活触发的目录等外部 I/O，保留实际线程和信号链；不能以设置
  `_close_ready` 后关闭窗口作为资源已退出的证据。原生异常调查须保留子进程退出码及致命消息，
  pytest 已打印通过或一次复跑成功都不能证明进程正常退出或竞态已修复。
- 测试工作流 YAML 的关键文本/结构，防止打包模式和发布资产回归。

## 测试代码规范与失效判定

1. 名称描述可观察行为及条件，主体按准备、操作、断言组织；参数化适用于同一契约的边界数据，
   不把不同生命周期路径压成一个难定位的大测试。
2. UI 测试先走实际路由并确认目标控件可见，再验证几何、文本、焦点与点击结果。隐藏旧页面的
   尺寸或已弃用入口返回值不能代表现有界面；大字体测试使用真实字体度量。
3. 异步验证优先信号、Event、Barrier 或有截止时间的条件等待。固定 sleep 只用于测试明确的
   时间行为，不能靠加长等待掩盖竞态；超时必须失败并给出目标状态。
4. 外部命令、真实设备和用户数据用受控替身/临时目录隔离。会写数据的测试不得只替换 UI 显示，
   还要替换真正的配置、服务或进程边界。
5. skip/xfail 只用于明确的平台或外部能力前提，并记录原因和替代验证方式；不以增加跳过、
   放宽断言、吞异常或删除有效用例让测试通过。
6. 清理旧测试前查明其原契约：功能只是换入口时迁移测试；兼容路径仍有消费者时保留覆盖；
   完全重复或只锁定失效内部字段的断言可移除，注明保留的用户行为。测试文件名中的旧阶段编号
   本身不构成无效证据，不做无关批量改名。
7. Ruff 覆盖修改的测试与工具文件。项目未配置 pytest-qt 或测试目录 Pyright 门禁，不把它们
   临时升级为必需工具；也不降低现有检查标准。

## 当前覆盖缺口

活动测试缺口统一维护在 [RISKS_AND_DEBT](../project-knowledge/RISKS_AND_DEBT.md)，本指南不重复
风险清单。新增缺口在风险账本登记后，再在本页补充对应测试域、选择方式或门禁命令。

## 注释与文档风格

### 目标

生产代码中的注释和文档字符串统一使用规范中文，重点记录业务原因、边界条件、失败语义、线程或
进程归属以及资源生命周期。ADB、Qt、API、类名、字段名、命令和协议名称保留原文，不做生硬翻译。

### 编写规则

1. 每个生产模块应提供简短的中文模块文档字符串，说明职责和关键边界。
2. 公共类、公共接口以及涉及线程、进程、取消、超时、危险 ADB 操作、持久化和清理的函数，
   应使用中文文档字符串说明契约。
3. 注释解释"为什么"和"必须满足什么约束"，不复述赋值、分支或界面布局等显然代码。
4. 不保留注释掉的历史代码、无上下文的阶段编号或已经失效的实现说明。
5. 修改注释时必须人工核对相邻实现；禁止脱离调用链批量机械翻译。
6. 用户界面文案、异常消息、协议字段和外部命令输出不属于注释语言治理范围。

以下内容允许保持英文或机器格式：

- shebang、源文件编码声明；
- `noqa`、`type: ignore`、`pylint`、`ruff`、`fmt` 等工具指令；
- URL、许可证和版权声明；
- 可直接执行的 `py`、`python`、`pytest`、`ruff`、`git`、`adb` 等命令；
- 单独出现的技术标识，例如 `OperationState.SUCCEEDED`。

### 渐进门禁

检查器位于 `scripts/check_comment_language.py`，使用 `tokenize` 识别真实注释，使用 AST 识别模块、
类和函数的文档字符串，避免把普通字符串误判为注释。检查器还会独立识别 Unicode 替换符和 `锛`、
`銆`、`鈥` 等常见误解码片段，含乱码的中文不会被当作合规内容。

当前受控范围：`controllers/`、`core/`、`gui/`、`models/`、`services/`、`utils/`、`main.py`、
`mobileperf/common/`、`mobileperf/android/`（包括其中一方 Python 适配代码）。以上一方源码已经
完成人工治理并进入默认门禁。第三方、生成文件、缓存、资源、二进制工具、`mobileperf/extlib/` 和
平台二进制工具始终排除；新增一方源码必须同步纳入受控目录，不得通过扩大排除表规避检查。

运行默认门禁：

```powershell
.\.venv\Scripts\python.exe scripts/check_comment_language.py
```

日常修改显式传入本轮生产路径；审计时可运行默认范围。测试/工具说明须准确清楚，但不把生产
模块 docstring 规则无差别应用到全部测试替身和第三方源码：

```powershell
.\.venv\Scripts\python.exe scripts/check_comment_language.py controllers gui
```

门禁只解决可自动判断的语言一致性问题。注释是否准确、是否提供必要的生命周期和失败语义，仍需
代码评审结合入口、调用链、失败路径和清理路径确认。

## 提交与发布门禁

版本与发布规则只在 [BUILD_AND_RUN](BUILD_AND_RUN.md) 维护。

本地验证只按上面的 [增量验证策略](#增量验证策略) 选择，不因准备提交就扩大范围。
修改 ADB 命令、Remote 或 MobilePerf 时，实机验证需使用授权设备；无法执行时明确列为未验证，
不能用更多离屏测试替代设备结论。打包验证条件见 [BUILD_AND_RUN](BUILD_AND_RUN.md)。

## 质量工具链

除 pytest/ruff 外，`requirements-dev.txt` 提供以下工具（配置随仓库）：

- **pyright**（类型检查）：范围和排除项见 `pyrightconfig.json`；日常对受影响生产路径运行。
- **pytest-cov**（覆盖率）：仅在评估具体覆盖缺口时使用，对已选测试附加 `--cov=<受影响包>`；
  覆盖率数字不能替代失败、取消、清理等行为断言。
- **pytest-xdist**（并行）：仅对已确认隔离的指定测试文件使用 `-n 4`。`not ui` 含 integration，
  不能当作并行安全证明；Qt 与子进程生命周期组合默认串行，避免无界 `-n auto`。
- **文本完整性**：`scripts/check_source_text.py` 只读检查 Git 工作区中的第一方 UTF-8 文本及真实
  NUL 字节，包含生成的翻译 Python 模块；排除第三方副本和平台二进制。无效文本与枚举失败均返回
  非零退出码；它不替代 Python 语法、词库一致性或行为测试。
- **pre-commit**（本地钩子）：`.pre-commit-config.yaml` 已配置文本完整性、ruff、中文注释门禁与
  文档链接校验四个本地钩子；首次使用执行
  `.\.venv\Scripts\python.exe -m pre_commit install`。

当前 pre-commit 钩子使用全目录静态检查且不接收文件名。
[Build 工作流](BUILD_AND_RUN.md#build-工作流)负责打包与产物自检，全部平台成功后才可发布。
Windows 构建不再安装开发依赖或执行应用回归、更新交接演练和安装器生命周期验收。
发布时应分别说明自动打包、本地回归与真实安装的验证结果。
