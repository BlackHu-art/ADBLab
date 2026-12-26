---
status: current
last_verified: 2026-12-26
owner: 待确认
related: [ARCHITECTURE.md, MODULE_MAP.md, DATA_FLOW.md, UI_IMPLEMENTATION.md]
---

# 风险与技术债

本页只保留尚未闭环的事项；已解决问题由 Git 历史、ADR 和
[archive](../archive/README.md) 追溯。状态含义：**Open** 为未处理，**Partial** 为已有保护但仍缺
关键闭环，**待确认** 为需要负责人、真实设备或环境验证。

| 等级 | 未闭环事项 | 当前保护与剩余工作 | 状态 |
| --- | --- | --- | --- |
| Medium | 外部进程在已有文件最终复核与替换之间改写同一目标 | [下载](../../services/file_download.py)和[应用备份](../../services/apps/archives.py)已检查名称、文件身份并防止进程内并发写。已有文件仍未跨进程互斥。新文件独占发布，POSIX 目标卷不支持硬链接时明确提示另选位置。录屏和 APK 校验长度无法识别等长内容损坏 | Partial |
| Medium | Windows 开发环境的进程文件读取视图不一致阻塞 APK 与 onedir 验收 | 已确认同一 APK 和 `base_library.zip` 在开发解释器与冻结进程中长度、文件头和摘要不同，资源中的 `encodings` 成员完整且可由开发解释器导入；需要环境管理员核对原生工具、主程序和 helper 的文件访问授权，再复验指定 APK 与实际产物。处理边界见 [构建指南](../guides/BUILD_AND_RUN.md#文件访问策略与解析失败) | 待确认 |
| Medium | 内置 AAPT2 尚缺 Ubuntu 实际解析验收 | Linux x86_64 官方归档、ELF 依赖与执行权限链已静态核对；仍需目标 Ubuntu 的版本命令、APK 解析及实际冻结产物验证，不能把 AAPT2 的 glibc 符号要求当作整个应用的最低系统版本。兼容范围见 [Linux 本地开发](../guides/BUILD_AND_RUN.md#linux-本地开发) | 待确认 |
| High | Qt 依赖安全升级的验收尚未闭环 | 当前版本以 [运行依赖](../../requirements.txt) 为准；外部图片入口已固定为栅格解码器，内置 SVG 仍用于可信资源。依赖升级仍需核对公告修复范围、最低系统范围并完成 GUI/打包兼容验证，不能仅由版本调整认定风险闭环 | Partial |
| Medium | 无线配对的手机与局域网兼容矩阵尚未实测 | 服务、Qt 交互及本地客户端生命周期使用离线替身验证；仍需 Android 11+ 实机覆盖扫码入口、六位码、mDNS/防火墙/网络隔离、配对与连接端口变化及取消后的信任记录。实现不能保证所有厂商提供二维码扫描入口 | 待确认 |
| High | 打包发布会自动删除保留范围外的 tag/Release，且没有独立的历史版本登记 | [Build](../../.github/workflows/Build-exe.yaml) 拒绝覆盖现存同版本，并仅保留最新 5 个版本 tag 及对应 Release；被删除版本的不可复用登记与发布审批仍需项目决策 | Partial |
| High | PySide6-Fluent-Widgets 的分发许可尚未形成正式项目决策 | 已记录 GPL-3.0/商业许可边界并把第三方说明纳入产物；任何分发前仍需完成法务、开源或商业授权决策 | Open |
| High | 随包 chkbugreport JAR 的分发许可尚未确认，仓库缺少对应官方许可文本 | MANIFEST 标识 `com.sonyericsson.chkbugreport.Main`；对外分发前核对准确上游版本及许可，并补齐官方许可文本和第三方声明 | Open |
| Medium | 少数公共 model 入口依赖 Controller 的业务参数校验 | 主 UI 的 forward/reverse TCP 端口与 geo 经纬度已有校验；直接调用 `ADBNetworkMixin.forward_port_async/reverse_port_async` 或 `ADBSystemMixin.emu_geo_fix_async` 时未重复完整约束。是否收紧直接调用契约需确认；已 quote 的 URI、组件、设置值和文本不再笼统列为注入缺口 | Partial |
| Medium | AppSettings 只在进程内串行保存，多实例并发写入没有文件锁或冲突检测 | [AppSettings](../../core/settings_manager.py) 已有可重入锁、写锁和原子替换；确认是否支持多实例，再补进程间协调或显式单实例约束及测试 | Open |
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
