---
status: current
last_verified: 2026-12-31
owner: 待确认
related: [ARCHITECTURE.md, MODULE_MAP.md, DATA_FLOW.md, UI_IMPLEMENTATION.md]
---

# 风险与技术债

本页只保留尚未闭环的事项；已解决问题由 Git 历史、ADR 和
[archive](../archive/README.md) 追溯。状态含义：**Open** 为未处理，**Partial** 为已有保护但仍缺
关键闭环，**待确认** 为需要负责人、真实设备或环境验证。

| 等级 | 未闭环事项 | 当前保护与剩余工作 | 状态 |
| --- | --- | --- | --- |
| Medium | 大日志的完整 Qt 文档仍占用较多内存 | [分窗](UI_IMPLEMENTATION.md)覆盖不换行的普通阅读。开启换行或辅助阅读、极端单行文本需在实际平台监控峰值、事件间隔和清理后占用 | Partial |
| Medium | PDF 冻结包与桌面文档兼容性 | 发布前确认 PySide6.QtPdf、Qt PDF 和对应许可已收集，逐系统用真实冻结包打开、翻页、关闭，检查 Office 样本字符与生成报告。详见[批次 8–9](../reviews/2026-12-30-rust-stage-8-batches-8-9-acceptance.md) | 待验证 |
| Medium | 必需 Rust 扩展缺少全平台冻结验收 | [强制自检](../guides/BUILD_AND_RUN.md#rust-计算扩展)会运行[计算样本](ARCHITECTURE.md#原生计算边界)并检查随包许可。批次 10–12 基线提交中的发布流程尚未构建原生扩展，独立 CI 草稿也未接入统一构建身份和清单验证。发布前需经授权接入、逐架构安装、在完整冻结程序运行强制自检，并在 Windows 复核性能、Excel 打开与清理、原生工具启动路径。交叉检查和 Rosetta 不能替代目标系统验收 | Partial |
| Medium | 外部进程在已有文件最终复核与替换之间改写同一目标 | [下载](../../services/file_download.py)和[应用备份](../../services/apps/archives.py)已检查名称、文件身份并防止进程内并发写。已有文件仍未跨进程互斥。新文件独占发布，POSIX 目标卷不支持硬链接时明确提示另选位置。录屏和 APK 校验长度无法识别等长内容损坏 | Partial |
| Medium | Windows 开发环境的进程文件读取视图不一致阻塞 APK 与 onedir 验收 | 已确认同一 APK 和 `base_library.zip` 在开发解释器与冻结进程中长度、文件头和摘要不同，资源中的 `encodings` 成员完整且可由开发解释器导入；需要环境管理员核对原生工具、主程序和 helper 的文件访问授权，再复验指定 APK 与实际产物。处理边界见 [构建指南](../guides/BUILD_AND_RUN.md#文件访问策略与解析失败) | 待确认 |
| Medium | 内置 AAPT2 尚缺 Ubuntu 实际解析验收 | Linux x86_64 官方归档、ELF 依赖与执行权限链已静态核对；仍需目标 Ubuntu 的版本命令、APK 解析及实际冻结产物验证，不能把 AAPT2 的 glibc 符号要求当作整个应用的最低系统版本。兼容范围见 [Linux 本地开发](../guides/BUILD_AND_RUN.md#linux-本地开发) | 待确认 |
| High | Qt 依赖安全升级的验收尚未闭环 | 当前版本以 [运行依赖](../../requirements.txt) 为准；外部图片入口已固定为栅格解码器，内置 SVG 仍用于可信资源。依赖升级仍需核对公告修复范围、最低系统范围并完成 GUI/打包兼容验证，不能仅由版本调整认定风险闭环 | Partial |
| Medium | 无线配对的手机与局域网兼容矩阵尚未实测 | 服务、Qt 交互及本地客户端生命周期使用离线替身验证；仍需 Android 11+ 实机覆盖扫码入口、六位码、mDNS/防火墙/网络隔离、配对与连接端口变化及取消后的信任记录。实现不能保证所有厂商提供二维码扫描入口 | 待确认 |
| High | 推送 main 可能触发发布并清理旧版本 | [Build](../../.github/workflows/Build-exe.yaml) 在 main 推送构建成功后自动发布，只保留最高 5 个版本的 tag 和对应 Release。[协作约定](../../AGENTS.md#必须先确认)与[版本规则](../guides/BUILD_AND_RUN.md#提交版本规则)应在推送前明确这两项后果。建议分开授权发布、清理，并登记已发布版本以防删除后复用 | Partial |
| High | PySide6-Fluent-Widgets 的分发许可尚未形成正式项目决策 | 已记录 GPL-3.0/商业许可边界并把第三方说明纳入产物；任何分发前仍需完成法务、开源或商业授权决策 | Open |
| High | 随包 chkbugreport JAR 的分发许可尚未确认，仓库缺少对应官方许可文本 | MANIFEST 标识 `com.sonyericsson.chkbugreport.Main`；对外分发前核对准确上游版本及许可，并补齐官方许可文本和第三方声明 | Open |
| Medium | 少数公共 model 入口依赖 Controller 的业务参数校验 | 主 UI 的 forward/reverse TCP 端口与 geo 经纬度已有校验；直接调用 `ADBNetworkMixin.forward_port_async/reverse_port_async` 或 `ADBSystemMixin.emu_geo_fix_async` 时未重复完整约束。是否收紧直接调用契约需确认；已 quote 的 URI、组件、设置值和文本不再笼统列为注入缺口 | Partial |
| Medium | 多实例并发保存设置可能覆盖另一窗口已保存的字段 | [AppSettings](../../core/settings_manager.py) 在进程内串行写入并原子替换文件。若支持多实例，可参考[结果库](../../services/run_library.py)在跨进程锁内重新读取并合并本次改动。用两个实例分别调整主题、输出路径，交换退出顺序核对两项设置 | Partial |
| Medium | App Manager 备份/恢复缺少 manifest、hash 与新版 Android 实机闭环 | [AppManagerWorker](../../models/app_manager_worker.py) 校验关键 CommandResult 和拉取 APK 数量，先暂存再原子发布 ZIP；恢复使用安全解压，取消后不启动后续安装或发布完整成功；页面业务批次串行，仍需完整性元数据和授权恢复测试 | Partial |
| Medium | 文件重命名与设备侧外部程序并发改写目标之间没有原子无覆盖保证 | [重命名命令](../../services/file_explorer.py) 拒绝检查时已有文件、目录和链接，并用 `mv -nT` 及后置检查防止常规覆盖、移入目录和跳过误报；Toybox 的检查与 rename 之间仍有竞争窗口。本地 GNU mv 测试不能替代 Android 工具版本及并发场景实测；不支持选项时明确失败，不回退到可覆盖命令 | Partial |
| Low | App Manager 批量元数据与图标补全缺少 Android 版本、厂商和多用户实机耗时矩阵 | [临时 helper](../../tools/app_icons/Main.java) 保留用户校验和退出保护；协议与页面测试覆盖文字优先、精确缓存失效、取消和晚到结果。仍需测量首屏名称/图标时间，并验证设备用户切换、语言变化与应用升级后的刷新 | 待确认 |
| Medium | 写操作、传输和部分长任务仍不能按 operation 统一中止；设备离线时远端 Monkey 退出无法自动确认 | MobilePerf 异步客户端使用本次临时作用域及 helper 显式归属，worker 强停后仍监督直接客户端，不终止独立 ADB 服务；远端 Monkey 按 PID/starttime 停止，未确认义务保留为残留，不允许覆盖后重启。只读查询与采样等待支持取消；仍需实机验证 worker 强停、设备拔线后人工处理及平台差异下的收尾 | Partial |
| Medium | 跨平台真实功能验证与依赖闭包仍不完整 | Build 已配置 macOS x64/arm64 架构校验、三平台 packaging 自检和 Linux xcb GUI 探针；Windows 打包只验证产物，不覆盖业务回归与实际安装升级。仍需对应平台实际运行、Windows windowed MobilePerf 管道、macOS Finder 启动、授权设备投屏与断线验收，不能把构建或路径模拟通过视为功能验收 | Partial |
| Medium | 诊断、日志、bugreport、heapdump、截图和报告没有统一保留/清理策略 | 输出写入用户选择目录或用户数据目录；仍需数据分类、默认保留期、访问控制和可选清理 | 待确认 |
| Low | Remote、MobilePerf 和录屏的长跑、断线、清理及 Android 厂商差异缺少授权实机矩阵 | 单元与故障注入覆盖主要状态机；建立可选硬件验收清单，不把离屏测试当作实机结论 | 待确认 |
| Low | scrcpy 端口移交与 ADB 映射删除缺少跨应用原子操作 | 已为应用内会话保留独立端口并在删除前核对 scid；探测端口到 scrcpy 绑定、核对映射到删除之间仍可能被外部 ADB 客户端改写，不应视为跨应用独占保证 | Partial |
| Medium | 稳态能力健康检查只保留一次 1 秒尝试，本机服务引导也只在运行实例首次初始化做一次 | 已评估「稳态重试」与「冷却期重试引导」，但会改变 `test_adb_runtime` 固定的行为与 [ADB_FAST](../guides/ADB_FAST.md) 语义，需先做产品决策；当前失败后按 `CHECK_INTERVAL` 在下一轮用完整能力预算恢复 | 待确认 |
| Low | 设备面板与设置页各有一个「重启 ADB」入口 | 两个入口复用同一 `restart_adb_requested` 信号和同一结果处理器，重启后都会作废能力并重测；是否删除隐藏面板按钮需产品决策 | Open |
| Low | ADB 客户端冷启动耗时缺少不同主机的验证矩阵 | 当前识别已有后台串行探测、逐项回填与动态等待预算，失败不入缓存；准确预算见 [客户端选择与执行模式](../guides/ADB_FAST.md#客户端选择与执行模式)。仍需测量不同主机和安全软件环境下的首次识别，不能把单机结果当作固定性能 | 待确认 |
| Low | 历史 Qt 原生退出缺少当时的致命消息及线程堆栈，无法唯一归因 | 已用合成线程复现并修复布局测试销毁活动 QThread 的清理缺口；该机制与历史 fast-fail 一致，但不证明历史唯一触发。后续异常需同时保留 Qt 致命消息、测试阶段及真实进程退出码，不能由单次复跑通过宣布所有原生退出问题消失 | 历史证据边界，当前缺口已有回归 |

本地修复及剩余平台验收另见[审查修复执行记录](../reviews/2026-10-28-full-audit/IMPLEMENTATION.md)。
其中原生退出探针只覆盖受控 Windows 离屏场景，不证明历史退出异常的唯一原因，也不替代
真实磁盘阻塞、Linux/macOS 窗口管理器和真实安装交接验收。已有 UI 断言及类型检查基线失败
仍未闭环，准确节点与基线对照见[修复验证记录](../reviews/2026-10-28-full-audit/REMEDIATION_VALIDATION.md)。
2026-11-08 的镜像关联测试另复现 9 项既有失败，逐项 HEAD 对照及本轮验证范围见
[UI 修复验证记录](../reviews/2026-11-08-ui-refinements-validation.md#既有失败与基线对照)。

<a id="api-11-离线复现待修项"></a>

<a id="api-13-交付与复验"></a>

<a id="api-14-交付与复验"></a>

## API 16 交付与复验

[第十二阶段验收](../reviews/2026-12-31-rust-stage-12-acceptance.md)覆盖 macOS arm64 源码、离屏控件、模拟回执和离线报告。
其它架构的交叉检查不覆盖 Windows MSVC 动态加载、原生 Intel 桌面、Ubuntu 22.04 / 24.04 运行库或安装产物。
待实测厂商应用回显、真实断连和工作资料切换、设备 UID 与网卡计数、iOS 日志应用及原生预览关闭。
陌生写回执保持待确认。不得以自动重试确认结果。新接口与重建步骤见[构建指南](../guides/BUILD_AND_RUN.md#rust-计算扩展)。

## API 15 交付与复验

[第十一阶段验收](../reviews/2026-12-31-rust-stage-11-acceptance.md)区分主机计算、模拟往返和实际系统运行。
厂商窗口名、同一 Vsync 的多条有效记录和并发 helper 的设备负载仍缺实机证据。
出现焦点冲突时不会自动选取历史活动。帧时间冲突按缺样处理。首屏图标的本轮身份无法核对时保留占位。
合成 iOS 长日志的最长绘制间隔仍会超过一帧。

[第十阶段验收](../reviews/2026-12-31-rust-stage-10-acceptance.md)记录主机和覆盖范围。
[第九阶段](../reviews/2026-12-31-rust-stage-9-acceptance.md)的数据仅用于追溯。
实际 Android 厂商输出、工作资料和共享 UID、iOS USB 断连与长日志，以及真机取图耗时仍需现场核对。
合成回放可以核实数据及命令次数，不能代替设备和传输实测。
[前后台交付](../reviews/2026-12-31-rust-stage-10-acceptance.md#实时日志交付与容量)仍有长行绘制超时风险。
应同时核对过载丢弃、积压、最后绘制和阅读位置。iOS 批量入库提速不能代表界面延迟已达标。

原生模块需要按目标架构重建，旧 API 不能与新源码混用。已提交的构建流程尚未覆盖本轮完整的原生构建身份核验，
需在发布前分别检查 Windows x64、macOS Intel、macOS ARM64 和 Ubuntu x64 的实际冻结包。
源码自检与交叉类型检查不能证明目标机安装、图形界面、动态依赖或 USB 和无线链路可用。

## API 12 实机与平台待验项

[原始反例](../reviews/2026-12-30-rust-stage-8-batches-10-12.md)和[批次 10–12 验收](../reviews/2026-12-30-rust-stage-8-batches-10-12-acceptance.md)
分别保留修订前后的条件。离线用例已覆盖误选进程、UID 缺样、重复包选区、读取位置和首片预算。

- **进程身份与流量，Partial。** [进程表](../architecture/adr/0013-native-process-table.md)对未知表头或异常行拒绝整批。
  需用实际厂商表头核查缺样率。Android 10 以前的 UID 计数下降可能是重置或接口消失，目前沿用非负差值。
  需要能证明接口连续性的样本，不能把下降直接解释为发生了新流量。
- **应用管理，待验证。** 尚需真实 USB 和无线的冷屏、快速跳转和用户切换对照，以及 Windows 原生窗口重复选设备及退出。
  [两次查询](../../services/apps/queries.py)之间保留取消边界，尚不能保证已发出的合并命令在第一段完成后立即停下。
- **长行和阅读位置，Partial。** iOS 密集长行的最长事件间隔仍有长尾。[文件预览](../../gui/features/file_explorer/page.py)
  对单段极长文本的完整布局和编辑仍可能阻塞。原生读屏、不同平台的等宽字体与复杂文字输入需分别验证。

### API 12 补充反例

[第九阶段复核](../reviews/2026-12-30-rust-stage-9.md)在旧版本的合成样本中确认下列边界。
第九阶段已修复进程与窗口归属、重复采样、异常文件覆盖、应用快照和换行跟随。过载下仍采用有界等待及显式丢弃计数，尚无实机发生率。

- **进程与证据。** 先按名称过滤会丢掉同一 PID 的异名冲突依据。重复完整进程名可重复汇总并写入报告。
  同名帧窗口会取到第一段。默认崩溃词可能漏大写，同一秒的堆栈文件可能被覆盖。
- **应用快照。** 已绑定 Android 用户仍需核对活动包身份。明确返回其他包或带旧字段前缀时，可能交付错误的详情或权限。
  离线复核只验证读取与信号，未执行设备写入。
- **跟随和积压。** 仅首屏校准不能覆盖开启换行后的后续追加。Android 高速混合长行可触发在途上限丢弃，
  需要分别核对已接收、已绘制、过载丢弃和历史淘汰。不能用队列排空证明全部记录已到达。

## 性能数据完整性

### 跨用户进程和长时曲线

- **跨用户同名进程，Partial。** [采样反例](../memory/2026-12-29/rust-stage-7-review-memory-2026-12-29.md#采样与曲线)
  中按行序选错进程的问题已修复。CPU、进程状态及 Android 10 起的流量 PID
  按[采样口径](DATA_FLOW.md#性能指标口径)处理歧义。现有配置和预检仍未传递 Android 用户身份，
  无法指定采集某一份工作资料。单条记录也只说明本轮查询可见一个候选，不能证明其所属资料。
- **历史峰谷，已修正。** 原来反复压缩历史点，导致前段样本逐渐消失。两端现按
  [原始样本区间](DATA_FLOW.md#性能指标口径)归并，已对照[独立参考与实际图表](../memory/2026-12-29/rust-stage-7-metric-history-memory-2026-12-29.md)。
  显示上限仍为每列 2,000 点，同一区间内的多个局部峰值不一定全部可见，需要逐个采样时查看原始 CSV。

### 多段进程输出与带 BOM 的报告

2026-12-29 [离线复核](../memory/2026-12-29/rust-stage-6-review-memory-2026-12-29.md#复现的边界)
发现的两项均已修正。设备实际返回多段的频率尚未确定。

- [进程采集](../../mobileperf/android/meminfos.py)按完整进程名选出本轮唯一可确认的段。
  损坏的进程头也会截断前段，同名歧义拒绝采样。单 CR 保留换行，缺失或非有限的明细留空。
- [曲线读取](../../services/perf_chart_data.py)在流起点识别 UTF-8 BOM，仍验证时间列。
  两种后端、取消和逐行回调的对照见[曲线回归](../../tests/test_perf_chart_data.py)。

### 已处理的数据问题

为保留历史引用，下列入口指向现行规则与回归。

#### 进程内存明细

[进程采集器](../../mobileperf/android/meminfos.py)按行读取 Java Heap、Native Heap 和 System，
缺失写空，真实零保留。[采集和图表读回](../../tests/test_mobileperf_output_integrity.py)覆盖全缺及交错缺项。
旧文件中误写的零无法与真实采样区分，不追溯修改。

#### 整机内存缺样写成零

[内存缺样反例](../memory/2026-12-29/rust-stage-4-review-memory-2026-12-29.md#内存采集)已在采集端处理。
见[缺样、部分命中和零值](DATA_FLOW.md#性能指标口径)、[进程口径](../../tests/test_mobileperf_metric_semantics.py)
与[曲线和工作簿回归](../../tests/test_mobileperf_output_integrity.py)。历史 CSV 的零无法可靠还原。

#### 多进程 CPU 缺列串值

见[独立记录与缺样合计](DATA_FLOW.md#性能指标口径)和[多进程反例](../../tests/test_mobileperf_parsers.py)。

#### Excel 超限时仍可能发布不完整数据

见[工作簿输入限制](DATA_FLOW.md#excel-汇总报告)和[发布完整性回归](../../tests/test_mobileperf_output_integrity.py)。

## 交互、功能与架构复核

2026-12-27 按风险排序，2026-12-29 补充日志与任务查找反例。除注明已复现的场景外，下列是静态核对得到的
触发条件和验收建议。所列测试是后续补测入口。先保护可能丢失的数据，再处理归属、退出和等待问题。

### 日志操作与任务查找

- [查询与导出](../../gui/features/logcat/stream.py)区分未启动和快速结束。已启动的线程继续等待退出。
  采集与查询的接收对象各自随工作对象释放，避免 Qt 复用旧地址后把排队的日志和结束通知交给新会话。
  见[切换与回收回归](../../tests/test_live_logcat_feedback.py)。
- [Android 行头](../../native/crates/adblab-core/src/logcat.rs)识别的 `A` 记录按 `F` 的级别过滤并着色，导出仍保留原文。
  具体设备是否产生此类日志取决于其日志工具。
- [任务阅读器](../../gui/widgets/action_result_view.py)在当前预览片段内换算 CRLF 与 UTF-16 位置。
  复制和保存仍使用完整原文，大小写规则与实时日志不同。
- [5 万行反复建页](../reviews/2026-12-30-rust-stage-8-batches-6-7-acceptance.md)在 macOS arm64 离屏环境中仍会增加进程内存。
  页面包装对象和活跃堆已释放，单独用 Qt 分片写入和清空也能复现。不能只根据 Python 快照或单次 RSS 宣称不存在泄漏。
  原生桌面还要对照相同容量下的长时间切换、增量淘汰和空闲回收。避免为了降低读数在 GUI 线程一次性重写全部正文。
- 超长单行会独占一个日志索引或绘制批次。活动导出可以保留已淘汰原行的引用。评估内存时分开记录活动、导出结束和关闭后的进程占用。

### Windows 应用管理退出

**Partial，已修正样式生命周期，待原 Windows 环境复验。** 用户提供的三次现场记录均为
`Qt6Widgets.dll` 6.9.1.0 偏移 `0x3F5EF0` 的 `0xC0000005`。两种进入顺序都在 `apps.create` 后、
`apps.created` 前中断。基线 `2550d08b` 的 `material.py:42` 查询了 Fluent 列表的样式，
返回的 QSS 代理仍会访问已销毁的原生样式。此时尚未启动应用读取。
[局部样式归属](UI_IMPLEMENTATION.md#应用列表的原生样式)和[隔离回归记录](../memory/2026-12-30/windows-app-manager-style-memory-2026-12-30.md)
覆盖这一触发点。Windows 需按[启动说明](../guides/BUILD_AND_RUN.md#启动)分别在源码和打包程序中验证
先进入再选设备、先选设备再进入，切换双视图、主题、设备与侧栏并关闭会话，检查云母效果及进程退出。

**同类控件，待确认。** [文件列表](../../gui/features/file_explorer/list.py)、[实时日志](../../gui/features/logcat/form.py)
和[性能日志](../../gui/features/performance/form.py)使用 Fluent 控件。macOS 离屏人为安装独立 Qt Windows 样式后，
销毁宿主时未设父对象的样式均未观察到 `destroyed` 信号，设父对象后均观察到一次。
未发现这些页面初始化时有同样的查询，也未证实 Windows 崩溃或泄漏。原机复验前保留现有行为。

另有[结果页提前退出](../memory/2026-12-30/rust-stage-7-result-exit-memory-2026-12-30.md)
在 macOS 离屏进程复现并修复。触发条件为可见结果窗口先退出事件循环，随后布局处理窗口失活。
当前没有证据表明它与 Windows 选择设备时的异常同源。

### 应用与文件会话

- **编辑中导航和保存结算，离线已修复。** [预览](../../gui/features/file_explorer/page.py)保留已确认基线和当前草稿。未保存及在途提交时阻止替换正文或目标，普通导航仅在目标成功后移交。设备晚到回执只推进原文件基线。另存副本不改变设备状态。[回归](../../tests/test_file_explorer_text.py)覆盖连续键入、撤销、空格、BOM、Root 和连接代次。原生系统选择框、真实输入法及设备写入仍待验证。

- **远端文件身份，已处理。** [文件操作](../../gui/features/file_explorer/ops.py)已分开处理 Android 和宿主路径。
  [队列与目标回归](../../tests/test_file_explorer_mutations.py)覆盖 Windows 路径规则模拟、冲突阻止、
  选择框返回复核、失选、取消与重叠写入。Windows 原生文件选择框和设备实际挂载卷仍待现场验证。
- **线程启动不完整，已处理。** [启动复核](../../gui/adapters/thread_lifecycle.py)覆盖应用批次、详情与权限、
  目录读取、排序、链接、文件变更与临时文件清理。[故障回放](../memory/2026-12-29/rust-stage-7-worker-lifecycle-memory-2026-12-29.md)
  区分从未启动、已运行后抛错和完成信号先于实际退出。[Windows 应用管理退出](#windows-应用管理退出)发生在线程启动前。
- **应用加载提示，已处理。** [详情完成](../../gui/features/app_manager/views.py)与当前屏图标分开报告。
  [预读](../../gui/features/app_manager/icons.py)只覆盖相邻一屏，远跳仍需设备响应。
  首屏图文合并会推迟首个名称，图片出错也可能丢失文字，继续保留先字后图的顺序。

### 优先保护用户数据

| 场景 | 当前路径与影响 | 建议与验收 | 状态 |
| --- | --- | --- | --- |
| 文件预览切换 | [预览页](../../gui/features/file_explorer/page.py)关闭或换文件时放弃原稿来源，打开 B 会覆盖 A 的编辑内容。[目录请求](../../gui/features/file_explorer/list.py)在加载成功前已收起预览。[保存回调](../../gui/features/file_explorer/ops.py)按当前预览代次过滤，切走后也可能漏记写入失败 | 有修改时先保留草稿或提供保存、放弃、取消。把写入结果绑定提交时的设备与文件，只限制过期结果改动新正文。[覆盖](../../tests/test_file_explorer_text.py)换文件、目录加载失败、保存失败晚到 | Open |
| 粘贴同名文件或目录 | [粘贴](../../gui/features/file_explorer/ops.py)跳过源、目标相同的项，其余交给[复制或移动](../../services/file_explorer.py)。已有同名目标时可能覆盖文件或多嵌一层目录，与重命名的保护不同 | 建议默认跳过冲突并保留未完成项。设备侧写入前再核对，覆盖同名目录、混合批次和中途新增目标。[回归入口](../../tests/test_file_explorer_mutations.py) | Open |
| 搜索后批量卸载 | [列表](../../gui/features/app_manager/views.py)有意保留隐藏项的选择，[批量操作](../../gui/features/app_manager/batch.py)提交全部勾选项。[现行流程](BUSINESS_FLOW.md)没有二次确认，用户很难核对屏外目标 | 保留跨搜索选择，提交前显示隐藏数量、应用名和目标用户。先确定高影响操作的确认方式，再验证勾选 A、搜索 B、追加 B、取消及提交的实际范围。[选择约定](../../tests/test_app_manager_visual.py) | 待确认 |
| 图库删除同名新文件 | [图库](../../gui/features/media/__init__.py)能识别应用内部换代，[删除线程](../../gui/features/media/tasks.py)仍按路径删除。预览后若外部替换同名文件，用户看到的旧图可能与删除对象不同 | 在读取时记录[文件身份](../../services/screenshot.py)，删除前复核，变化则跳过并提示。补测外部替换、已移走与批次取消，记录最后一次复核与删除间的并发边界。[回归入口](../../tests/test_screenshot_io.py) | Partial |
| 日志重新启动失败 | [交接流程](BUSINESS_FLOW.md#5-实时日志)等当前代次首条有效记录后才替换旧内容 | [失败与重试](../../tests/test_live_logcat_feedback.py)、[空态](../../tests/test_live_logcat_empty_state.py) | 已修复 |
| iOS 日志终态 | [USB 解析器](../../gui/features/logcat/ios_worker.py)先交付已确认记录，拒绝终态后的内容 | [同批错误目标、断连、回执和关闭](../../tests/test_ios_live_log_worker.py)已离线验证。真机与不同版本工具输出仍待复核 | 已修复 |

### 任务归属和响应速度

macOS 上反复灌入并清空大批长日志时，分配器保留的空闲大块会增加会话期间的物理内存占用。
[41 轮合成回放](../memory/2026-12-29/rust-stage-5-implementation-memory-2026-12-29.md#ios-实时日志)
中页面关闭后占用回落。后续在目标机区分存活对象、空闲大块和文档绘制，保持现有日志容量及按行导出。

| 场景 | 当前路径与影响 | 建议与验收 | 状态 |
| --- | --- | --- | --- |
| 多台镜像并行 | [输入](../../gui/panels/remote_panel_input.py)已绑定会话，但失败消息只带级别和文本。[任务反馈](../../gui/panels/remote_panel_form.py)再取[首个活动进程](../../gui/panels/remote_panel_scrcpy.py)的设备，B 的失败可能记到 A。同型号 iPhone 的[会话](../../gui/panels/remote_panel_ios.py)也可能只有相同显示名 | 从提交到反馈保留设备和会话代次，界面使用稳定的脱敏编号。验证 B 失败时 A 不受影响，交换连接顺序、旧回调晚到及两台同名设备时仍能分辨 | Partial |
| 批量镜像准备期间单台离线 | [设备变更](../../gui/device_context_coordinator.py)可触发[撤回整个准备队列](../../gui/panels/remote_panel.py)。它能保护过期请求，也可能打断仍有资格的目标 | 先决定是否在可信扫描结果下按台撤回。显式停止、扫描不可信及取消选择仍须撤回旧操作，已运行会话保持原约定。[回归入口](../../tests/test_remote_sessions.py) | 待确认 |
| 关闭时前台包名查询仍未退出 | [性能](../../gui/features/performance/page.py)与[日志](../../gui/features/logcat/stream.py)保留独立查询线程。页面有停止与等待逻辑，但[超时后的最终复核](../../gui/close_controller.py)枚举 Qt 子线程并单独补扫描线程，可能遗漏无 Qt 父对象的查询线程。未证实与历史退出异常有关 | 将未回收线程纳入统一复核。用延迟退出的替身跨过停止期限，确认窗口等到线程真正结束、收尾只执行一次 | 待确认 |
| 慢输出目录拖住操作 | [压力测试](../../controllers/_app_monkey.py)、[诊断与 ANR](../../controllers/_app.py)提交时会同步[创建输出目录](../../controllers/_base.py)。断开的共享盘可能阻塞界面 | 每批只固定一次路径，按[媒体目录](../../services/media_directory.py)的方式后台检查，覆盖路径改变、拒绝访问、取消和多设备批次回收 | Open |
| 预览排队影响保存 | [结果库队列](../../gui/run_library.py)会合并等待中的预览，但正在读取的慢附件与归档写入仍共用队列，也影响退出时排空 | 先测慢读取对最后一条保存的影响。若显著，保留单个写队列，限制预览并发且只交付最新请求。验证关闭时等待写入、过期预览不更新新卡片 | Partial |
| 隐藏任务中心仍整理整页 | [后台刷新](../../gui/task_feedback.py)每秒读取会话。[会话变更](../../gui/pages/tasks_page.py)已主动刷新，隐藏页仍可能再次整理操作和归档 | 先计数，再合并同一轮更新。无变化时只更新导航需要的数据，保留未关联操作、跨日分组、异常未读与重新打开后的顺序 | Partial |

### 界面、辅助操作和项目指引

- **键盘操作，待确认。** [任务行](../../gui/widgets/task_table.py)会保留离开视口的焦点行。
  Tab 已处理重入，回车仍可触发停止。用滚轮移走有焦点的停止按钮，检查首次激活能否先定位。
  [首页](../../gui/pages/home.py)还需验证焦点可见性和长按回车重复打开终端，建议忽略自动重复事件。
- **配色和语言，Open。** [主题色圆点](../../gui/widgets/theme_presets.py)检查设置模式，
  跟随系统深色时应对照[实际主题](../../gui/styles/theme.py)。[日志状态](../../gui/features/logcat/stream.py)
  的完整提示包含动态进程数，建议翻译模板后填值，核对英文和繁体的悬停文字及辅助描述。
- **启动文档，待确认。** 复核[构建指南](../guides/BUILD_AND_RUN.md#macos-工具发现)对 macOS
  源码启动、完整打包和 Windows 独立更新助手的说明。目录自检已覆盖
  [同名文件、并发与失败清理](../../tests/test_gui_bootstrap.py)。
- **代理验证范围，Open。** [增量验证策略](../guides/TESTING_GUIDE.md#增量验证策略)把文档与
  普通注释放在同一行。[注释检查器](../../scripts/check_comment_language.py)会把显式文件当作
  Python 解析，无参数则检查默认目录。建议分开列出纯文档与 Python 注释的命令，避免文档改动扩大测试。

## 应用内升级验收边界

- 内置下载与独立交接已实现。标准账户的[旧版升级验证](../guides/BUILD_AND_RUN.md)使用官方
  ZIP 和测试封装，未覆盖从已安装正式版触发的完整在线升级。正式发布后须在一次性
  Windows 标准账户完成真实 GitHub/TLS 下载、退出、交互安装、重新启动与数据保留检查。
- 本轮不新增签名服务，资产摘要依赖固定 GitHub/TLS 元数据，不等于发布者代码签名。
  原有系统集成、旧 ZIP 载荷封装和故障注入验收是此前双产物的证据，不替代新交接的正式版本验证。
- 关闭已经开始时业务对象不可逆封闭；清理、落盘失败拒绝安装，缓存保留到下次显式检查后重试。
  helper 只记录交接结果，安装器取消、维护失败和物理断电仍遵守既有安装恢复边界。

## UI 一致性与体验优化

以下以 [当前 UI 实现](UI_IMPLEMENTATION.md) 为参照。**已确认**表示代码路径或隔离探针已有证据；
**待测量**表示存在可量化的重复工作，但还没有证实它造成实机卡顿；**产品决策**不等同于实现错误。
已闭环的 UI-01（文件页字体）、UI-02（表格强调色焦点）、UI-03（表单错误反馈）、UI-04（设置页
纯高度变化的重复重排）、UI-08（导航材质测试契约）、UI-09（应用状态区共享列预算与选择计数）、
UI-10（设置卡首次字体度量）移出活动清单；当前机制与回归入口见
[UI 实现](UI_IMPLEMENTATION.md)。
设置页仍在宽度或文案、字体、主题变化时重排，保留内容可读性。以下仅保留待优化项。

| 编号 / 优先级 | 差异与证据 | 最小优化方向及验收入口 | 状态 |
| --- | --- | --- | --- |
| UI-05 / 后续 | [文件列表](../../gui/features/file_explorer/list.py) 已按快照分段计算排序键、合并结果并恢复选择。全选或大范围改选时仍有一次提交给 Qt 的开销 | 保留文件身份、列排序方向和完整选择。继续检查十万条以上目录、全选和慢速主机的滚动间隔。见[排序](../../tests/test_file_explorer_ordering.py)、[筛选](../../tests/test_file_explorer_search.py)和[分批呈现](../../tests/test_file_explorer_population.py) | Partial |
| UI-06 / 可选 | 局部动效没有统一减少动画偏好。设备选择和连接区有调用级动画参数，设备详情、滚轮和 [FrameAnimation](../../gui/widgets/frame_animation.py) 未共同消费系统/应用级减少动画决策。这不是已有设置失效，也不表示当前高刷时钟无效 | 先决定是否提供偏好，再统一决策入口；不能仅把时长归零而遗漏终帧、焦点、布局门禁和二维码显示确认。后续覆盖 [时钟](../../tests/test_frame_animation.py)、[滚轮](../../tests/test_settings_scroll.py)、三类设备展开测试 | 产品决策，待确认 |
| UI-07 / 可选 | 表格列宽与排序分组规则尚未统一。文件/应用主列表支持手动列宽；[归档结果](../../gui/widgets/run_results.py) 和 [多设备采集状态](../../gui/widgets/performance_sessions.py) 仍采用自动列宽。文件列表大小/时间排序固定父目录及目录分组，名称/类型排序使用普通文本排序 | 先决定哪些表格需要手动调整以及目录置顶规则，不能仅为外观一致替换现有排序和宽度策略；按对应表格测试验证大字号、长文本、过滤与排序后选择 | 产品决策，待确认 |

离屏 Qt 回归使用隔离设置和合成内容；字体、焦点与错误状态的验证不替代 Windows 云母、真实
屏幕绘制和打包后的视觉验收。
没有把 `gui/dialogs` 命名、文件页原生图标、Logcat 原生按行滚动、性能页单台查看、多选设备入口或
截图借用媒体控件列为缺陷，这些均有现行契约和消费者。

新增问题和测试缺口只在本页登记；实现事实放入相应主题文档，测试选择与门禁命令见
[TESTING_GUIDE](../guides/TESTING_GUIDE.md)。
