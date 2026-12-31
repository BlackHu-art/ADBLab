---
status: current
last_verified: 2026-12-31
related: [BUSINESS_FLOW.md, DEPENDENCY_MAP.md, RISKS_AND_DEBT.md]
---

# 数据流

## 核心数据对象

任务卡片只为当前可见的截图请求预览。`RunLibraryController` 的文件队列合并待处理的预览请求，
只读取本地常规 PNG 文件，排除符号链接。超过 64 MiB、单边 16384 像素或总计 3200 万像素
时保留原文件入口，不解码预览。返回的缩略图长边最多 192 像素。切换或收起卡片后原请求失效，
迟到的结果不更新界面。预览不写入测试库，也不修改相册和原文件。

| 数据对象 | 来源 | 转换/处理 | 存储/去向 | 生命周期 |
| --- | --- | --- | --- | --- |
| iOS USB 设备快照 | libimobiledevice | 重新确认信任，分阶段读属性 | 设备列表、投屏与日志页 | 窗口内存，公开展示不使用实际 USB 标识 |
| Android 设备标识与状态 | `adb devices`、用户输入的 IP:port | `utils.adb_targets` 校验；`ADBDevice` 只解析 `device` 状态行；SidePanel 统一提交 scanning/ready/empty/unavailable | DeviceManager、全局设备栏、设备概览/工作区上下文、Qt signals；属性缓存于 DeviceStore | 成功扫描才替换在线列表；查询失败保留旧快照；仅 IP 连接元数据跨会话保存 |
| `CommandResult` | subprocess 返回码/stdout/stderr/timeout | CommandRunner 规范化；model 转 dict；Controller handler 分派 | 日志、UI、批次状态 | 单次命令 |
| 无线配对请求与续连快照 | 本轮随机二维码口令或用户六位码、已明确配对的 GUID | 固定客户端/环境与请求代次；秘密经 stdin，原始命令输出仅在服务内部解析；UI 只接收状态/原因 | 请求与 PNG 仅在内存；`PairedOnly` 续连快照只有 GUID 和原环境，不含口令 | 工作线程结束释放请求；取消、收起、离页、关窗或环境失效撤销续连；不将二维码、配对码或配对端口写入历史 |
| AppSettings | 默认值、旧 resources JSON、用户设置及运行时 UI 更新 | 加载按白名单合并；加载/更新共用已知字段规范化；RLock 内更新、500ms 防抖、写锁后取最新快照并原子替换 | 用户配置 `app_settings.json` | 跨会话；批量更新只调度一次保存；运行时未知键不等于可跨重启保留的正式键 |
| DeviceStore 字典 | 旧 resources YAML、ADB 属性 | 锁内 upsert/快照、筛选 IP 历史后原子写入 | 当前进程缓存与用户配置 `connected_devices.yaml` | IP 历史跨会话，非 IP 属性仅在当前进程 |
| `WorkspaceRoute` | 首页快捷入口、左侧一级功能导航、设备卡和功能页动作 | section/feature/device 构成稳定语义位置；`payload` 只作为一次性激活参数 | MainFrame 当前导航位置、WorkspaceAreaPage 当前路由、WorkspaceFeatureHost 待恢复路由 | 稳定位置跨页面切换保留但不含 `payload`；等待设备时 `payload` 保留到首次实际激活后消费 |
| 应用翻译资源 | `resources/i18n/*.qm` 经静态 `translations_rc` 注册 | GUI 启动安装应用翻译器，缺失词条回退源文案 | Qt 资源系统、`QTranslator`、界面显示文案 | 翻译器由 QApplication 持有并保留到事件循环退出；生成与验证见 [构建指南](../guides/BUILD_AND_RUN.md) |
| Workspace 功能会话 | 分区/功能路由、选中设备、会话代次 | `WorkspaceRoute` 解析；`FeatureSessionRegistry` 以 feature/device/generation 建键并转发生命周期 | MainFrame 子树中的 QWidget、会话 registry | 显式关闭或应用关闭前跨导航保留；旧代次释放后不可复用 |
| 包/权限/进程信息 | pm/dumpsys/ps 等 ADB 输出 | Python 查询服务和 [Rust 包快照](../../native/crates/adblab-core/src/package.rs)、进程表解析器 | 应用管理 UI、日志、预设 JSON | 查询结果通常只在内存；预设跨会话 |
| 应用管理用户快照 | 每轮列表 worker 读取的当前 Android 用户及同用户列表结果 | 用户编号与成功列表同代接收；后续 worker 显式携带该编号，详情和权限队列保留同一归属 | 固定设备页面的内存状态；不写配置、不向用户展示设备用户标识 | 刷新开始撤销写入资格，成功快照恢复；用户变化隔离旧选择、缓存和详情，准入规则见 [应用管理流程](BUSINESS_FLOW.md#3-应用管理与安装批次) |
| 应用权限列表 | 单包 dumpsys 的活动包及可确认的共享 UID 块 | `services/app_permissions.py` 按小节和快照用户解析，统一校验权限标识 | 详情页声明、请求和运行时权限列表；提交时保留原始权限名 | 随详情查询代次更新；未知用户或冲突状态不推断授权 |
| 应用列表元数据 | 设备端 `app_process` 临时 helper 的 PackageManager；明确不支持时有限 dumpsys 兼容 | `services/app_metadata.py` 校验有界 Base64/UTF-8 JSON；每批最多 30 包；向 GUI 仅交付名称、版本、安装日期和缓存身份摘要 | 应用管理页面的文字缓存与本轮成功集合；不持久化 | 首屏可重叠读取，图标先到时等待身份确认；刷新可暂时显示旧文字，但只有本轮成功响应才能标记已验证；用户、版本、更新时间、路径与资源配置参与缓存身份 |
| 应用图标 | 同一临时 DEX helper 读取原生 Drawable | service 校验有界 PNG 字节及同次渲染的元数据身份；GUI 线程解码并创建 QIcon；每批最多 12 个 | `AppManagerIcons` 的逐设备页面缓存，最多 512 项 | 只在当前页面会话；刷新隔离旧代次，元数据验证身份相同才复用图标；远端 helper 按本批次精确路径清理，不写主机图标缓存文件 |
| 文件列表选择与当前项 | 当前目录表格的原始文件名、当前列和多选集合 | Rust 不可变快照提供行序，Qt 模型按页取数。排序、筛选及原名恢复完成后再开放操作 | File Explorer 页面的 Qt 选择模型与上一份完整快照；不持久化 | 归当前目录所有；刷新、导航及失败处理见 [文件管理流程](BUSINESS_FLOW.md#6-文件浏览与传输) |
| 截图/录屏 | 设备 screencap/screenrecord | 截图二进制流写同目录临时文件，完整 PNG 解码后原子发布；录屏先拉取到目标同目录临时文件再原子发布，失败保留每设备一份原批次身份供重试（最多 64 份）；截图批次后台追加到既有媒体会话 | 用户保存目录、ScreenshotPage | 截图文件持续存在直到用户单张或全部删除，删除失败项保留；设备端录屏只在保存成功后删除，下载失败不删除；重试身份只存在于内存、不跨重启；页面数据持续到会话关闭 |
| 实时日志 | adb logcat、idevicesyslog | 应用、进程和等级筛选，关键词查找定位 | 每会话按设置保留最近的原始记录，默认 8,000 条 | 有关键词时只导出命中行，用户选择保存位置 |
| 日志诊断 | 当前已勾选的在线设备 | Android 复用应用与诊断的任务，iOS 按设备导出原件 | Android 任务产物或 iOS ZIP | [保存和清理范围](../guides/LOG_EXPORT.md)。Android Bugreport 仍安全解压并可转换 HTML |
| MobilePerf 配置 | PerformancePage | dataclass 校验/归一化、临时 config | 临时目录、worker 子进程环境 | 确认进程、reader 和清理义务全部释放后才清理；停止未确认时保留临时目录 |
| MobilePerf 指标 | dumpsys/proc/SurfaceFlinger/流量等 | 多 monitor 采样、CSV、Report 汇总 | 结果目录 CSV/XLSX/设备信息/heapdump | 运行期间累积，结果持久化 |
| `OperationMetadata` | Controller/use case 提交时构造 | `async_command` 组装信封，owner/generation token 校验响应归属与代次 | `command_finished(method, result)` 回 Controller；批次终态经 `InstallBatchUseCase` 汇总 | 单次操作；晚到/错代结果被丢弃 |
| 操作结果 | 用户入口、异步命令原始返回、已验证 Operation 单元 | ActionResults 固定请求与目标，完成全部命令后汇总。正文不依赖日志截断 | 任务中心按请求更新快照，展开卡片查看逐台结果。报告和诊断另有专用入口 | 当前会话有界保留，导出才写入用户指定文件 |
| 持续会话投影 | 性能采集、实时日志和镜像的原会话 | SessionTaskRegistry 读取公开快照。停止前复核原会话的 key 和 revision，资源占用由 resource_owned 表示 | 时间线卡片展示状态、停止和返回来源入口，导航图标统计活动数量 | 仅保存在内存中。停止受理、离线或取消勾选后仍计入活动，直到原会话释放资源。完整日志留在来源页 |
| 测试结果与方案 | Monkey 设备终态、性能采集退出快照、用户保存的参数 | `RunRecord` / `RunPreset` 经 `RunLibraryController` 后台串行校验和原子写入；Qt 信号更新页面 | 用户配置 `test_runs.json`、任务中心测试结果、两页方案栏 | 跨重启；索引有界，原始产物由用户保管；不自动绑定或执行历史设备 |
| 运行时工具缓存 | PyInstaller onefile bundle | 按版本校验并复制，普通工具与 scrcpy 桥接使用不同校验深度，见下方文件型存储表 | 平台 cache 目录 `runtime/<version>` | 跨进程复用；开发/onedir 不复制 |

## 设备发现与元数据流

[ADB 回执](../../core/adb_reply.py)从单次命令获取原始证据，严格校验后按用途交付。
[设备清单](../../native/crates/adblab-core/src/adb.rs)接受合法标题和扩展列，拒绝冲突状态、传输身份或损坏编码。
失败保留上次可信列表并阻止依赖新快照的操作，只有完整空表才能清空。扫描恢复后即使名单相同也重发。
[运行时](../../core/adb_runtime.py)在锁外解析，在锁内复核代次后提交。`observe_devices` 兼容无标题的显式观察。
设备概览的六项基本属性按原槽位读取，空值不借用下一行。

### 设备目录与 Apple USB

[iOS 应用清单](../../services/devices/ios_apps.py)以 bundle 和可执行文件共同校验进程归属。
同一 bundle 存在不同可执行文件时不作为当前应用的唯一映射，后续重复记录不能解除冲突。

`IOSDiscoveryMonitor` 串行启动扫描，合并重复的手动刷新。每轮先枚举 USB 名单，最多并行查询三台设备，
重新确认信任、名称、机型和系统版本。名单完整后，有受信任设备且信息变化时先交付基础快照，
再交付硬件详情。两次都按枚举顺序发布，避免把慢设备当成已断开。相邻成功轮次中，同一受信任设备的
机型和系统版本均非空且未变时复用 CPU 架构与构建号。电池和容量每轮重读，读取失败清空对应值。
停止后封闭结果投递，等待本轮查询池退出。

`device_catalog.ios_log_context()` 仅纳入具有有效目标的受信任记录。日志目标未指定时跟随概览勾选，
明确清空时保留空选择。日志页通过 `combined_context()` 合并两个平台，对发现失败的平台保留缓存行，
用 `DeviceContextSnapshot.unconfirmed_devices` 标出暂不可选的目标。设备栏只统计已确认在线的设备，提交入口再次核对目标。
平台恢复后按成功名单更新，原会话的停止仍指向启动时的设备。Apple 选择不写入 Android 的批量目标。

### Android 发现与缓存

连续扫描线程及带代次的列表/状态载荷实现在 `gui/workers/device_discovery.py`。
`gui/main_frame.py` 保留同一类对象的旧导出；MainFrame 继续拥有线程、连接信号、防抖和关闭，
适配器不反向导入主窗口，不新增状态存储或设备查询。

```mermaid
sequenceDiagram
    participant Scan as "_ScanThread"
    participant PR as "AdbRuntime / ProcessRunner"
    participant ADB as "adb devices / getprop"
    participant Frame as "MainFrame"
    participant C as "ADBController"
    participant DS as "DeviceStore"
    participant UI as "SidePanel / DeviceManager / 全局设备栏"

    Scan->>PR: 请求能力恢复检查，按策略查询 adb devices
    PR->>ADB: 直连本地服务，或启动可停止的原生客户端
    ADB-->>Scan: stdout 与退出状态
    Scan-->>Frame: devices_changed（仅成功快照）
    Frame->>C: 防抖后 publish_detected_devices
    C-->>Frame: devices_updated（先发布在线标识）
    Frame-->>UI: 更新列表、发现状态与设备上下文
    Note over Scan,UI: 查询失败只发布 unavailable，保留最后成功列表
    loop 当前拓扑的每台设备
        C->>ADB: Executor 读取 getprop/屏幕/内存/存储/电池
        ADB-->>C: 受控解析的属性与带单位指标
        C-->>Frame: device_info_updated（单台完成即发布，失败发空快照）
        Frame-->>UI: 更新名称与属性显示，清除本轮缺失的动态指标
    end
    C->>DS: upsert_devices()（批次末统一更新成功记录）
    DS-->>DS: 更新内存缓存，仅 IP 历史写用户 YAML
    Note over C,UI: 每台查询前后检查拓扑 generation 和关闭状态，丢弃晚到结果
```

手动刷新由 `ADBController.refresh_devices()` 调用异步 `ADBDevice.get_connected_devices_async()`，
经 CommandRunner 返回成功列表后复用同一发布链路；不会把定时扫描已取得的列表再查询一次。
连续扫描在查询前捕获 Controller 的发现代次，列表与失败状态携带同一代次穿过 Qt 队列与防抖。
手动刷新起止使旧代次失效，手动刷新在途时拒收连续扫描结果，避免旧快照覆盖较新的刷新。
每次手动刷新另有唯一请求身份，成功、失败和提交异常都只结算一次；并发手动刷新只允许最新
请求发布结果，旧请求先返回不能清除新请求的扫描状态。
单台元数据返回只刷新该设备的完整快照。Android 卡片分开显示品牌与机型，按完整设备名称判断
是否重名，不把任务标签写回设备别名。同名关系变化时同步其他卡的编号和辅助文案，
拓扑和选择上下文不重复广播到全部页面。
同拓扑并发刷新合并为一个活动任务及一次待处理刷新；概览和兼容补查共用截止时间与关闭信号。
同一 Controller 的设备概览查询最多三台并行，不同拓扑代次共享并发额度；每台返回即发布，
慢设备不阻塞其他设备的显示。批次拥有子查询池，父任务等待子池退出，关闭后排队项不再查询。
全部查询汇合后仍按原设备顺序写入缓存。
概览写盘由仅后台使用的写锁串行，并在锁内重查拓扑代次，防止旧查询晚写覆盖新结果。
无线配对确认后的历史写入复用 Controller 后台执行器和概览写锁：先校验当前配对结果身份，
取得锁及读取缓存后再校验环境代次与关闭状态。只保存已验证的连接 IP:port，并从当前 transport
缓存与同端点历史合并有效品牌、型号、系统版本，保留历史别名；不为落盘额外查询 ADB。
无法获得合法连接端点时只刷新设备列表；历史保存失败记录固定诊断，不撤销已确认的连接。
DeviceStore 缓存当前设备属性，仅保存 IP 连接历史；发现列表与批量目标保存在 DeviceContext，
不从历史恢复选择。对象归属见[架构说明](ARCHITECTURE.md#启动与组合根)。全局栏、DeviceHubPage
和旧设备列表均由 DeviceManager 适配器向同一上下文提交，再投影视图并发布原选择信号；
程序投影使用 QSignalBlocker，避免作为用户输入重复提交。
上下文将最近成功发现顺序与稳定展示顺序分别保存：存续行及勾选维持原顺序，新设备追加且不自动
勾选，离线后重连不恢复已移除的勾选。成功列表更新先提交列表与勾选、渲染并通知选择，再发布
ready/empty；仅状态变化时发送发现状态通知。选择信号保留原勾选载荷，消费者通过 SidePanel
快照读取有效目标；unavailable 屏蔽有效目标但保留列表与勾选，scanning 保留最近目标，各功能
继续执行原有准入规则。成功空列表才清除在线与勾选，单独设置 empty 不替代一次列表提交。
手动刷新在上下文中保存刷新前状态；Qt 适配先发布 scanning 再发送请求，重复刷新不再提交。
被取代时仅恢复仍在 scanning 的旧状态，新终态会清除恢复信息；扫描身份及关闭准入仍由原链路校验。
会话身份与操作目标分别保存；页内列表单选通过 `MainFrame._select_operation_devices()` 一次同步二者，
清空目标保留原会话缓存和停止入口，不能改变在途任务的设备归属。交互规则见
[统一操作设备入口](../guides/OPERATION_RESULTS.md#统一操作设备入口)。
展开状态只属于当前设备栏的界面状态，不持久化，也不增加设备选择或任务状态的可写副本。
DeviceContextBar 在进程内分配固定显示编号，组合根向 Monkey、性能列表及 ActionResults
投影设备名称。概览直接消费缓存元数据，显示规则见
[统一操作设备入口](../guides/OPERATION_RESULTS.md#统一操作设备入口)。操作提交将名称冻结进
结果快照；编号映射不持久化，也不参与准入或命令选路。

## 路由与命令状态

页面会话、一次性路由载荷、operation 信封和关闭屏障由
[ARCHITECTURE](ARCHITECTURE.md#功能会话与路由)维护；安装、截图和取消路径见
[BUSINESS_FLOW](BUSINESS_FLOW.md)。这些状态保存在进程内，不从历史配置或测试结果恢复运行。

应用写动作与备份/恢复事务由`services/apps/actions.py`、`archives.py`执行，Qt worker同步转发原通知。
恢复每次安装前复核原用户，已安装数量不回滚。备份先核对设备文件长度、暂存文件和 ZIP 成员，
提交前复查取消状态和目标身份。另一应用的同名备份、大小写别名、占用或中途变化的目标都会阻止覆盖。
新文件使用[独占发布](../../utils/adb_artifacts.py)，已有同应用备份通过检查后才原子替换。
目录读取由 [目录服务](../../services/file_explorer.py)校验指令结果与本次随机尾标。去掉尾标后，
V1 正文上限为 8 MiB。完整解析才交付不可变原始记录与当前行序，任何一条非法都拒绝整个目录。
[页面模型](../../gui/features/file_explorer/list.py)只保留当前视图，用原始记录定位操作目标。
刷新、重排和换设备会使旧菜单失效。正常浏览按需缓存至多三页，每页 128 行。

[文件读写事务](../../services/file_operations.py)持有暂存文件和远端清理列表。编辑保存的请求固定
设备上下文、原路径、Root、草稿修订和提交字节。回执只结算原请求，提交后新增的文字仍可继续编辑。
原始编码、BOM、换行以及发布和清理顺序不变。服务不新增持久化状态或数据迁移。

## 设置与设备存储生命周期

默认值和字段规范化由 [schema](../../core/settings/schema.py) 维护，版本识别、字典迁移和未知键清理由
[migrations](../../core/settings/migrations.py) 维护。两者不读取设置文件或创建设置实例；迁移诊断由调用方
显式传入。`core/settings_manager.py` 保留同对象兼容出口，并独占路径、错误sink、状态与保存生命周期。

AppSettings 以可重入锁保护读取、更新、计时器引用和写盘快照。`update()`/`set_many()` 将一组字段
合并为一次内存更新并只安排一个防抖保存；进程内保存回调再由独立写锁串行，并在取得写锁后
获取最新快照，避免旧写覆盖新值。跨进程仍没有文件锁，不能视为数据库事务。
实例登记全部未退出 Timer 和已准入同步保存；取消被替换 Timer 不撤销其资源归属。
后台 `close()` 封闭准入、冻结最后已接受状态，等待线程真正退出及同步保存排空，再原子写入。
成功后重复关闭不再写；落盘失败只重试同一冻结快照。冻结本身失败也先排空，再返回 False，
没有有效快照时不从已封闭的可变数据重新取值。False 不表示仍有未等待的保存任务。
关闭后的修改接口抛 RuntimeError，普通及 deferred 保存返回 False，只读接口继续有效。
此阻塞屏障不在 GUI 线程调用；应用关闭截止时间由现有 finalizer 监督，超时不等于资源已退出。
GUI 首次加载可选择延后旧版本/旧路径设置的迁移回写，内存规范化和缩放读取保持同步；图标
首帧后的后台阶段使用相同写锁保存最新快照。普通调用仍立即回写；延后保存失败记录错误、
保留待写状态，后续正常保存成功才清除，不改变 schema 或文件格式。
读取主设置文件属性时，只有明确的文件不存在才允许查找旧路径。权限或读盘故障期间保护正本。
界面恢复默认值使用 `reset(deferred=True)`，内存立即生效，写盘沿用正常保存队列与关闭屏障。
DeviceStore 使用持久化锁串行化加载与保存，内存状态由独立可重入锁保护；写盘使用临时文件、
`fsync` 和 `os.replace`，慢写盘不持有内存状态锁。
连接下拉框和磁盘记录仅保留通过 `normalize_adb_connect_target` 校验的 IPv4:port 或 [IPv6]:port，
合法记录保留品牌、型号等元数据。USB 序列号、模拟器和其他非 IP 标识仅缓存在当前进程。
同批无线历史写入失败时，独立的 USB 设备仍能显示新型号。涉及 IP 增删或连接方式切换的同名
记录须等持久化成功后才发布。旧文件加载时清理非 IP 条目并原子回写。清理写入失败时保留磁盘原文件，
界面仍过滤无效条目并提示后续保存重试；在线设备属性查询与显示继续使用内存缓存。
空 YAML 文档与空映射表示空快照；列表、布尔值、数值和字符串根节点属于损坏数据，加载失败时
保留已有内存快照并尝试备份原文件，不能因为值为空或为零而清空设备信息。
读取会重试瞬态 I/O 错误；尾部附加内容可恢复出合法映射文档时采用该快照并尝试规范化回写。
设备历史按来源路径保留写保护。文件属性查询出错、未能完成备份或加载中断时，须重新加载。
已确认格式损坏且原文备份成功时可恢复写入。若只是读取故障，即使备份成功，保存前仍须重新
读取并严格解析正本，再以正本中的连接历史为准应用本次修改，保留进程内的非 IP 设备。
复查失败抛出 OSError。切换路径或清空内存不会解除其他路径的保护。故障期间的旧编辑不自动重放。
进程首次加载时若没有历史内存快照且文件持续不可读，仍无法凭空恢复其中的元数据；在线设备
发现由独立扫描链路提供。

设置加载和更新共用字段规范化规则。`device_scan_interval_ms` 小于三秒的正值提升到三秒，
无效值、非正值或超出有符号 32 位毫秒范围时回到十五秒。`log_max_lines` 必须是正整数。`save_directory`
必须是字符串，保留合法路径的首尾空白；`monkey_params` 补全已知字段并规范整型/布尔类型，
兼容旧版带 `ms` 后缀的 throttle。无效值回退字段默认值，Monkey 比例合计和执行范围仍在启动时
校验；这些规则不改变配置 schema，也不改变未来版本未知字段的既有保留策略。
`update()` 会接纳未知键，`schema_version` 除外；它不是加载白名单接口。受支持版本在下次加载
时会剔除未知键，因此需要跨重启保留的正式设置必须登记在 `DEFAULTS` 中。

## 文件型存储与设置字段

应用使用 JSON、YAML 与结果文件持久化，没有数据库或跨文件事务。用户配置根目录由
`utils/user_data.py` 决定（Windows 为 `%LOCALAPPDATA%\ADBLab`，非 Windows 为
`$XDG_CONFIG_HOME/ADBLab` 或 `~/.config/ADBLab`），应用设置、设备历史和测试结果文件都存放在
其 `config/` 子目录。

### 文件型存储

| 存储 | 类型/位置 | 数据结构 | 主要读写入口 | 一致性机制 | 风险 |
| --- | --- | --- | --- | --- | --- |
| 应用设置 | JSON；用户配置目录 `app_settings.json` | `core.settings_manager.DEFAULTS` 白名单键，顶层携带 `schema_version`（当前 3） | `AppSettings._load/_save_atomic/get/set/update/set_many/reset` | RLock 保护数据、计时器和快照；写锁串行保存并在锁后取最新快照；批量更新只安排一次 500ms 防抖保存；独立临时文件 + `os.replace` | 跨进程没有文件锁；`get()` 不复制嵌套可变值；`schema_version` 由加载/保存托管，`update()` 写入被忽略；受支持版本的未知键加载时剔除并记录 WARNING；未来版本在加载时不立即改写，未知字段经 `_future_extra` 在保存时合并回写 |
| 旧应用设置 | `resources/app_settings.json` | 首次安装兼容种子；字体族和界面字号已与当前系统默认模式对齐，仍含主题和窗口尺寸等旧默认值 | AppSettings 首次迁移 | 只在用户文件不存在时读取；已知键经当前规则规范化后原子写入用户目录 | 部分字段仍与 `DEFAULTS` 存在差异，修改默认值时需同步评估首次安装行为 |
| IP 连接历史 | YAML；用户配置目录 `connected_devices.yaml` | alias → 含 `ip`、`Brand`、`Model`、`Aversion` 的属性字典；默认 alias 为 `device_<ip>` | `DeviceStore.load/save/upsert_devices` | 持久化锁串行加载／保存，独立内存锁；临时文件 + fsync + `os.replace`；未读未备份文件写保护 | 地址属敏感元数据；无 schema/version；历史条目不代表当前在线或已选中 |
| 旧设备元数据 | `resources/connected_devices.yaml` | 空映射占位（ADR-0006 清空当前种子文件中的设备标识） | DeviceStore 首次迁移 | 无用户文件时加载；空快照不写用户文件 | 当前种子不含设备记录；这一事实不等于日志、结果文件或 Git 历史已完成隐私审计 |
| 启动失败诊断 | 用户数据根目录 `logs/startup-diagnostics.log` | 最近一次失败启动的阶段、耗时和错误类型；最多 200 条脱敏摘要 | `core/startup_diagnostics.py`、`main.py` | 退出时以临时文件和 `os.replace` 原子替换；写入失败保留原始启动异常 | 成功启动不覆盖上次失败；正常启动诊断复用现有 application-diagnostics 日志，不含启动器及 onefile 解包时间 |
| Windows 源码界面诊断 | 用户数据根目录 `logs/windows-ui-*.log` | Python 与 Qt 绑定版本、侧栏和切页阶段、应用查询批次及耗时位置 | [启动诊断](../../core/startup_diagnostics.py)、[启动入口](../../main.py) | 每次进程独立按行写入，正常退出且无未捕获异常时仅清理本次文件 | 不记包名、设备值或命令。若启用故障处理器，Python 线程栈可能含本地源码路径，分享前应遮盖。仅本地保存 |
| 页面背景图 | 用户配置目录 `banner.png` | 首页和设置页共用的本地栅格图像 | [用户头图存储](../../utils/banner_image.py) | 导入 PNG、JPEG、BMP 或 WebP，源文件限 32 MiB、2400 万像素；按图像方向转正、等比缩至最长边 2560 像素，以 PNG 原子替换 | 只保存应用自己的副本；恢复默认时清理副本，文件缺失或损坏时显示内置图 |
| App Manager 预设 | 用户选择的 JSON | name/author/description/selected_packages | `AppManagerPage._create_preset/_load_preset` | UTF-8 读写、结构校验和异常提示 | 无独立 schema，使用 `atomic_write_text` 原子替换 |
| 测试结果与命名方案 | JSON；用户配置目录 `test_runs.json` | version=1、runs、presets；结果包含类型、包、可用版本与型号、起止时间、终态、参数和显式本地附件路径；参数顶层拒绝 `device_id`/`device_ip`/`serialnum`/`serial_number` 四个身份键 | `services/run_library.py`、`gui/run_library.py` | 实例内后台串行；跨进程锁内读取最新快照并应用单次操作；临时文件 + fsync + os.replace，成功后发布快照 | 最近 200 条结果、50 个方案、单文件 4 MiB、参数 16 KiB；损坏或未来版本只读保护；跨实例协调边界见下文；淘汰索引不删除产物 |
| MobilePerf 临时配置 | 临时目录 `mobileperf_run.conf`，同目录 `mobileperf.stop`、`mobileperf.adb-mode` 与 `clients/` 归属记录 | INI sections/values；停止文件只作退出信号；模式文件仅为 auto/fast/native；归属记录保存本次进程身份与未释放远端义务 | `MobilePerfRunConfig.write_config`、`MobilePerfRunner`、`StartUp.parse_data_from_config`、`MobilePerfAdbExecutor`、`core.owned_process` | 每次运行独立临时目录；模式和客户端记录通过同目录临时文件原子发布 | 进程、reader、模式线程与清理义务确认释放后清理；停止未确认保留目录，详见 [进程归属](ARCHITECTURE.md#运行时并发模型)；配置包含设备/包/路径，模式不进入用户设置 |
| MobilePerf 结果 | 用户结果目录 | CSV/XLSX/txt/log/heapdump | 各 monitor、`Report`、`StartUp.pull_*` | CSV 等文件独立写入；XLSX 完整关闭后原子发布，失败保留原报告 | 可能包含设备和业务敏感数据；无保留/加密策略 |
| 截图/视频/诊断 | 用户保存目录 | PNG/MP4/ZIP/txt/目录 | ADBTesting/Advanced、Controller、功能页 | 单文件/目录操作 | 无统一配额、保留或访问控制 |
| 运行时工具缓存 | Windows：`LOCALAPPDATA/<APP>/runtime/<version>`；非 Windows：`XDG_CACHE_HOME` 或 `~/.cache` 下的应用缓存目录 | adb/scrcpy bundle | `utils.runtime_tools.bundled_tool_path` | 仅 frozen onefile 解压场景使用；版本化目录；默认按第一层条目类型和文件大小校验，scrcpy 桥接使用 `verify_tree` 递归比较大小与 SHA-256 内容摘要；失配时覆盖复制；不复用 `user_data_root()` 的配置目录语义；开发模式和 onedir 直接返回资源路径 | 完整性/签名只依赖打包来源；清理策略待确认 |

### 测试结果与方案

测试方案与旧 `monkey_params` 设置分别维护，不修改 AppSettings schema，也不迁移应用管理的包名预设。
方案同类型同名保存为更新，其他名称另存；方案与历史参数均不携带设备身份、worker 或会话代次。
独立 Monkey 的随机模式在每台设备启动前确定实际种子，历史参数以固定模式保留真实种子和原模式，
从方案重复启动则继续遵守所选随机/固定模式。相同种子不保证不同设备状态下重现相同结果。
性能参数保留基础输出目录，实际设备后缀由当前会话重新生成。记录只收录新运行，不自动扫描旧目录。
记录附件使用本地绝对路径；打开前在后台检查，文件被移动或删除时明确提示，不从消息文本猜测路径。
容量淘汰只删除结果索引；方案达到 50 个时拒绝新增，仍可更新同类型同名方案或显式删除旧方案。
加载失败、格式损坏或不支持的版本会使本次库实例进入只读保护；须处理原文件并重启后再保存，
不会自动清空重建。写入失败保留原磁盘文件与已发布的内存快照。

多个新版实例共享固定的 `.test_runs.json.lock` 旁文件，后台最多等待 2 秒取得 OS 文件锁。
持锁期间重新读取并校验磁盘快照，再按运行 ID 或方案名称应用本次操作，最后原子替换；
方案删除只作用于目标 ID，旧实例快照不能恢复已经删除的方案。锁文件保留，句柄关闭或进程
退出由 OS 释放锁；超时不写入、不发布新快照。JSON 仍为版本 1，不迁移格式或删除原始产物。
此协调只适用于使用同一锁协议的实例，不能与仍在写入的旧版本混用；页面不实时订阅其他实例，
在本实例下一次读取或成功保存时接收合并后的快照。

主窗口的普通操作由 `ActionResults` 保留当次请求；Monkey 和性能结果由 `RunLibrary` 持久化。
`TaskHistoryStore` 仅供未注入 `RunLibrary` 的任务中心兼容分支使用；主窗口虽然仍构造并传入该
对象，`_on_operation_completed()` 已不向其中追加历史，不能将它视为正式跨会话记录链路。

### 设置字段

当前 `DEFAULTS` 的核心键包括：

| 分类 | 配置键 | 使用位置 |
| --- | --- | --- |
| 外观 | `theme`、`accent_color`、`mica_enabled`、`font_family`、`ui_font_size`、`log_font_size` | BaseStyles、qfluentwidgets、MainFrame、SettingsPage、日志/功能页/瞬态对话框；主题为 System/Light/Dark，强调色沿用 `#RRGGBB`，同时匹配[应用图标预设](../../utils/app_icon.py)，旧版自定义色保留至用户主动切换，窗口材质首选项为布尔值（Windows 云母、macOS 主窗口磨砂）；空字体族表示系统默认，UI 字号为 Auto 或 8–22 整数，日志字号为 7–16 整数 |
| 显示缩放 | `ui_scale` | GUI 创建 QApplication 前读取；Auto 保留系统/外部环境，数值接受 1、1.25、1.5、1.75、2，无效值回退 Auto；设置后重启生效，不修改 schema v3 |
| 界面语言 | `language` | Auto、zh_CN、zh_HK、en_US；无效值回退 Auto。设置页保存后提示重启，恢复默认回填 Auto；启动时按系统中文脚本/地区选择简繁中文，其他系统语言回退英文。只增加正式默认键，沿用 schema v3 |
| 窗口 | `window_width`、`window_height`、`always_on_top`；旧分栏键仅在设置层保留 | MainFrame、SettingsPage；默认 1250×700、设计最小 860×500；屏幕工作区不足时由 `gui/window_layout.py` 下调实际最小尺寸 |
| 行为 | `continuous_device_scan`、`device_scan_interval_ms`、`confirm_dangerous_ops`（兼容保留，不再驱动弹窗） | MainFrame/SettingsPage；其中 `device_scan_interval_ms` 仅由 MainFrame 读取，`confirm_dangerous_ops` 无生产消费者 |
| ADB 客户端 | `adb_client` | 设置页「ADB 维护 → 客户端」选定的本地 ADB 客户端：`auto`（默认，按内置 → `ADB_PATH` → Android SDK → PATH）或命名来源/绝对路径；启动时注入 `utils/adb_resolver.set_client_preference()`，切换时清空解析与短命令两层缓存并重新检测 |
| 控制台日志 | `console_log_level` | 源码运行时的开发控制台阈值：DEBUG（默认，保留现状）/INFO/WARNING/ERROR/OFF；环境变量 `ADBLAB_CONSOLE_LOG_LEVEL` 优先于配置，启动时读取；只过滤控制台显示层，界面缓冲、诊断摘要、诊断落盘与采集日志不受影响 |
| 实时日志 | `logcat_max_lines` | [设置规范](../../core/settings/schema.py)中的 `LOGCAT_LINE_OPTIONS` 限定可选行数。缺省和无效值使用最低档。每个设备会话的 `LogStore` 独立限额，缩小时淘汰最旧记录并更新查找与导出范围，已冻结的导出不变 |
| 日志/性能 | `log_max_lines`、`performance_log_threshold_ms` | 前者由设置页写入并限制性能采集文本缓冲，后者用于 `core.exec`/Controller 的慢操作诊断；通用任务正文容量由 [OPERATION_RESULTS](../guides/OPERATION_RESULTS.md#状态与资源边界) 单独维护 |
| 文件 | `save_directory` | 截图、日志、备份、MobilePerf、文件浏览器 |
| Monkey | `monkey_params` | AppPanel/Controller |
| 旧分栏兼容 | `panel_split_ratio`、`left_panel_width`、`right_panel_width`、`device_log_split_ratio` | 仅为旧配置 schema 兼容保留；新 FluentWindow 运行时不创建 splitter，也不再写入这些键 |
| Remote | `scrcpy_preset`、`scrcpy_maxsize`、`scrcpy_fps`、`scrcpy_codec`、`scrcpy_buffer`、`scrcpy_bitrate`、`scrcpy_orientation` | RemotePanel；这些键由 `SCRCPY_SETTING_DEFAULTS` 白名单纳入 `DEFAULTS`，运行时可写且重启可载入 |

新配置及恢复默认保存空字体族和 `ui_font_size="Auto"`，日志默认仍为 9pt。
Auto 持久化的是选择模式，实际系统 pt 只在字体层解析，不回写为固定数字；旧配置中的字体名和
数字字号均保持，缺失字段使用当前默认。Auto 大小写与首尾空白规范化；无效手动字号仍安全回退
12，原有数字范围校验保持。此为既有字段的模式扩展，沿用 schema v3；显示解析见
[字体更新](UI_IMPLEMENTATION.md#字体更新)。

正式配置键及默认值以 `core/settings/schema.py::DEFAULTS` 为准，旧manager出口引用同一对象。Remote 键经字符串
规范化后保存；未知运行时键不会因此自动进入加载白名单。`AppSettings.reset()` 深复制默认值，
取消防抖计时器并立即保存，不与默认嵌套对象共享可变状态。

语言只转换显示文案，路由、枚举、设备参数和排序字段仍使用稳定值；设备名称、包名、路径、
用户输入与命令原始输出保留原文。翻译资源及生成命令见
[BUILD_AND_RUN](../guides/BUILD_AND_RUN.md#启动)。

## MobilePerf 数据生命周期

### 性能指标口径

- 结果页由 [Python 读取器](../../services/perf_chart_data.py)管理文件、解码与取消，[Rust 内核](../../native/crates/adblab-core/src/metrics.rs)从任意分块中解析完整 CSV 记录，按列处理时间、有效样本和峰谷。每列最多展示 2,000 点，首末独立保留。未满 4,000 点时沿用单次抽稀，
  到达 4,000 点时首次归并内部样本，每 5 点保留首次出现的最低和最高值，按原序写回。
  之后按原始有效样本数决定区间宽度，容量不足时将宽度翻倍，合并相邻区间。
  未满的尾段继续吸收本列后续样本。时间戳不重排，缺样不占位。共享起点取保留点中的最小时间，
  时钟回拨时可能不同于整个原始文件中的最早时间。原始 CSV 和工作簿不使用此显示摘要。
- [采集入口](../../mobileperf/android/startup.py)先验证全部进程名和首个主包，再保留每个完整目标首次出现的位置。
  大小写和进程后缀参与区分。采样、汇总和报告共用这份顺序，配置文件保持原样。
- [异常采集](../../mobileperf/android/logcat.py)只对完整的默认词组 `fatal exception` 和 `has died` 忽略大小写。
  配置只保存词列表，显式填写同一列表也适用该规则。其他自定义词仍按原文匹配。
  同秒同名堆栈在本机独占创建，依次尝试原名及 `_1` 至 `_99`。重名不重复查询设备，失败只清理本次新建且仍能确认身份的文件。
- [同一份响应内的归属](../../native/crates/adblab-core/src/metrics/snapshot.rs)在目标投影前检查所有完整身份，包括未选择的进程和读数损坏的行。
  同一 PID 对应不同名称或用户时，冲突目标均缺样，独立目标照常计入。各次命令重新判断，不跨响应排斥 PID 复用。
- [CPU 采集器](../../mobileperf/android/cpu_top.py)按 `top` 表头定位指标，按完整进程名匹配独立记录，
  依照请求顺序输出进程名、PID 和 `pid_cpu%`。短行、缺失进程和非有限 CPU 值不借用其他记录。
  整机汇总只读表头前的汇总区。每行按最近表头取值，`ARGS`、`CMDLINE` 等列的参数不参与匹配。
  已识别表头缺少可用名称列时拒绝猜测。无头旧格式仍可读末列，完全相同的 CPU 行只记录一次。当前配置未携带 Android 用户身份，
  同一轮同名进程出现不同 PID、用户列或 CPU 读数时留空。独立的 `:子进程` 仍可参与合计。
  多目标的 `total_pid_cpu%` 只汇总有效值。全部缺样时合计留空，实际测得的零仍写入 CSV 和工作簿。
  创建采集器不发起探测。首轮直接读 `top -b`，仅当设备明确报告不支持 `-b` 时，
  才在同一轮剩余时间内改用旧命令。取消和超时不再发起查询，新会话重新判断。
- [进程表](../architecture/adr/0014-native-sample-identity.md)按表头校验整批输出，保留全部同名候选。
  采样时若同一 PID 在整表中对应不同用户或进程名，涉及的目标整轮缺样。即使另一行不在目标集合里也计入冲突。
  不能从命令参数匹配包名，也不能先丢弃异常行再断言目标唯一。
- [FD 和线程数](../../mobileperf/android/process_status.py)只对本轮 `ps` 中身份唯一的目标查询进程状态。
  状态中的 `Pid` 存在时须与查询一致，`FDSize` 和 `Threads` 独立校验完整数字和字段唯一性。
  两个采集器共用轮次调度。失败轮也按原采样周期可中断地等待，等待不超过本次剩余时限。
  两个计数均无效时丢弃本次状态。FD 采集器缺失状态时清除本次运行供异常日志使用的旧 PID。
- [整机内存采集](../../mobileperf/android/meminfos.py)只在 `Total RAM` 有效时写入 `meminfo.csv`。
  `Free RAM` 在字段所在行取值，兼容无缩进、空格和 Tab，缺样留空。进程 PSS 优先限定在
  `Total PSS by process` 段，兼容无标题的旧格式。单数值和双数值记录均取第一列 PSS，排除 RSS 与 OOM 分组。同名重复 PSS 行不累加。
  多目标合计只累加实际命中的进程，全部缺样时留空，真实零保留。单目标不新增合计列。
  队列、CSV、曲线和工作簿沿用同一口径。旧 CSV 中已写入的零保持原值。
  `memory_sample` 按本次目标顺序给出内存列及 PID 身份。首见正数记录初值，之后逐目标比较数值，
  缺样留空且保留上次有效身份。恢复到原 PID 或只有前导零变化不产生新事件。原始内存行独立保存。
  同一轮多个受关注进程真正变更时，只拉取一次同一异常日志目录。
- 同一采集器的 `MemInfoPackage` 单独写入 `pss_*.csv`。有段头时只采纳唯一匹配的段，损坏段头也会结束上一段。
  只有进程 `TOTAL` 有效且非零才记录样本。
  `Java Heap`、`Native Heap`、`System` 分别取所在行首个完整数值。缺失或损坏时该列留空，
  实际零参与绘图，后续列和下一行的数值不能补位。文件名和列序沿用原格式。
- Android 10 以前的 [UID 统计](../../mobileperf/android/trafficstats.py)每次采集重新确认 UID，
  只接受当前包唯一的 `userId`。`appId` 仅可佐证，不能推算工作资料的 UID。仅累计该 UID 的 `0x0` 默认标签。UID 缺失、无匹配、目标索引重复或计数损坏时跳过本次采样，不建立或覆盖起点。
  首份完整快照作为本次采集的起点，真实零值有效。计数下降沿用现有非负差值规则。
- Android 10 及以上的 `traffic.csv` 保留设备接口的接收、发送和总流量增量。
  支持的 `wlanN`、`rmnetN` 和 `rmnet_dataN` 在一次响应中必须各自唯一，收发计数须为无符号十进制。
  [采样内核](../../native/crates/adblab-core/src/metrics/traffic.rs)的 `device_step` 在重复接口、夹带诊断或无效计数时保留累计值，打断连续区间，下一份有效快照重新建立基线。
  `uid_step` 和 `device_step` 的状态由不同采集轮次独立持有，不在设备间共享。
  [流量采集器](../../mobileperf/android/trafficstats.py)在取得有效设备快照后按轮查询一次进程表，
  不跨轮复用。查不到唯一 PID、查询失败或被取消时，保留已测设备流量，相关 PID 留空。
  `/proc/<pid>/net/dev` 表示所属网络命名空间的接口统计，不能作为进程独有流量；因此保留
  原有 CSV 列结构，`pid_rx(KB)`、`pid_tx(KB)`、`pid_total(KB)` 及多目标的
  `total_proc_traffic(kB)` 留空，表示不可用而非零流量。Android 10 以下继续使用 UID 统计。
  页面流量图只读取 `device_*` 列，不依赖进程流量列。
  设备接口统计包含 `wlanN`、`rmnetN`、`rmnet_dataN`，不叠加 VPN、回环或堆叠虚拟接口；
  没有识别到受支持接口，或任一受支持接口计数不完整时，整份设备总量表示不可用，
  不输出伪造的零流量或用部分总量作为增量基线。
  累计值按每个接口的连续采样区间相加；新增接口、计数回退、消失后返回及缺样恢复先建立
  新基线，避免负流量或把接口已有累计值计入本次采集。
- [gfxinfo](../../native/crates/adblab-core/src/metrics/gfxinfo.rs)只接受唯一精确匹配的窗口及一对闭合的 `---PROFILEDATA---` 标记。
  必需列各出现一次，按表头定位 `Flags`、`IntendedVsync`、`Vsync`、`FrameCompleted`，
  不依赖 Android 版本之间变化的固定列号；缺列、目标窗口缺失、仅有损坏记录时表示不可用，
  仅有未完成帧、时间倒序或标志异常的表也不可用。表头有效且无帧时才按空表处理。
  `frame_batch` 先剔除不晚于上次水位的帧，仅对乱序输入排序。起始、Vsync 和完成时间都相同的帧合并。
  新帧的 Vsync 相同但另外两项有差异时记为缺样，不前移水位，下一轮不跨缺样计算间隔。
  查询或解析期间焦点变化或采集停止时丢弃晚到结果。窗口模式只读取目标包的焦点窗口，用首次有效快照建立时间基线，不清空设备的共享帧统计。
  未知 SDK、临时无焦点或空响应不会消耗基线。样本记录采集时的窗口和时间，切换窗口时
  保留去重时间戳，但不将切换间隔拼为一帧。显式请求兼容模式，或建立基线前检测到设备
  明确不支持窗口延迟选项时，使用全屏帧计数。首份样本确定 CSV 列结构。
- `launch_logcat.csv` 记录设备的 Activity 启动事件。Android 的 `wm_activity_launch_time` 和
  单耗时 `am_activity_launch_time` 只填本次耗时，未报告的总耗时留空。保留旧双耗时事件和
  `am_activity_fully_drawn_time` 记录。时间戳沿用主机接收时间，耗时采用秒。
- 结果图同时接受 ISO 时间与采集器既有的 `YYYY_MM_DD_HH_MM_SS` 时间，按完整日期计算跨度，
  不把下划线时间当作数值时间戳。

子进程 PSS 文件以完整进程身份编码冒号和大写字母，避免 Windows 非法文件名、同尾段及
大小写不敏感文件系统碰撞；主进程既有文件名保留。报告读取复用同一命名规则。

### Excel 汇总报告

[Report](../../mobileperf/android/report.py)只汇总已配置的 CPU、内存、线程数、PID 变更和各进程
PSS 明细。FPS 和流量仍是结果页数据。[报告内核](../../native/crates/adblab-core/src/report.rs)按表头确定
指标列和系列顺序，使用各进程列首次出现的非空名称。表格和图表使用 CSV 记录，不使用界面抽稀结果。
空行保留行号，空指标不补点，有限数字使用 16 位有效数字。是否发布沿用[采集结束规则](BUSINESS_FLOW.md)。

每表最多 1,048,576 行（含表头和空行），每行最多 16,384 列，每个单元格最多 32,767 个字符。
[Python](../../mobileperf/android/excel.py) 按 64 Ki 字符顺序交付原文并传入 `csv.field_size_limit()`。
[原生计算](ARCHITECTURE.md#原生计算边界)保留未闭合的逻辑记录，表头、字段和每个进程列的首个有效名称只扫描一次。
每批最多 1,024 行，按每个字段的字符数加 16 计入预算，达到 256 × 1,024 后交付，单条完整记录可以超过预算。

Rust 生成数值、内联文字、公式、链接数据、图表分类和数值缓存。第 0 列也作指标时单独保留数值缓存。
Python 的[工作簿适配器](../../mobileperf/android/excel_stream.py)持有文件句柄和临时目录。
列片段最多常开 48 个句柄，超出部分按批次打开并关闭。空列仍创建空缓存并保留点数。
确认已写行数与读取器终态一致且关闭全部片段写句柄后才登记工作表。
工作簿先生成结构 XML 并记录行与图表缓存的 UTF-8 字节偏移。封装时按偏移把结构与片段直接写入同一 ZIP 成员，
不再落盘第二份完整工作表或图表。同一图表的多条曲线可共用时间轴，成员关闭后才释放这些片段。
仅含普通流式表的工作簿使用 DEFLATE 等级 2。含公式或链接时保留工作簿库默认压缩等级。

[报告发布](../../mobileperf/android/report.py)在同一输出目录中暂存。封装关闭后核实必要成员、ZIP CRC、
工作簿索引及工作表到绘图、绘图到图表的内部关系，再原子替换目标。大表逐格比对和图表全量缓存检查在测试时执行。
超限、读写错误、取消或关系不完整时清理本次暂存，保留 CSV 和原报告。详见 [ADR 0012](../architecture/adr/0012-native-metrics-and-report.md)。

### 性能运行元数据

`MobilePerfRunner.start()` 深复制配置并生成随机 `MOBILEPERF_RUN_ID`。采集进程独占创建
`<保存位置>/<首个包名>/<起始时间>_<32 位运行编号>`，同一秒启动的同包任务各用自己的目录。
若同秒重试复用了同一运行编号，采集进程另建带 `_retry-<随机后缀>` 的独占目录。
结果查询按启动时的目录快照排除已有的编号目录，只接收本轮附件。
新目录和重试目录缺少元数据时仍可核对编号。
兼容旧时间目录时，带编号的查询必须找到本次有效元数据，且结束时目录中没有其他轮的元数据。
各监控器启动前写入 `performance_metadata_<run_id>.json`。结构化附件使用独立 schema 1，
包含采集时间、ADBLab 版本、品牌/型号、Android/API/ABI、各目标进程的包版本及采样与 Monkey 参数。
仅保存白名单字段，不写设备序列号、连接地址、文件路径或原始 dumpsys 输出；旧
`device_test_info.txt` 的格式和内容边界保留。

查询复用采集执行器，单项最多三秒、总预算十五秒并响应停止，同包多个进程复用一次版本查询。
缺失字段显式为未知，不阻止正常指标采集；写入使用同目录临时文件、fsync 和原子替换。
结果发现线程以冻结的运行标识和完成时间验证附件，读取最多 64 KiB + 1 字节并复核 schema 与
字段，拒绝错配、损坏、过大、未来格式或晚到文件；GUI 只接收验证后的附件和版本摘要。
冻结时已存在其他运行标记的目录，其 CSV 和报告不能归给本次采集。没有运行标记的旧格式
仍按启动基线与完成时间查找。诊断输出对多目标配置同时遮蔽整串、各进程名、主包名和编码后的进程文件名。

版本摘要填入现有 `RunRecord.app_version`；单目标未知或摘要超过既有 200 字符上限时保留为空，
多目标局部未知使用“—”，完整详情仍在附件中。旧记录继续显示未知版本，不迁移或改变
`test_runs.json` schema。元数据状态与性能报告、进程退出状态分别判断，不能单凭附件存在宣告
采集成功。

```mermaid
flowchart TD
    Form["PerformancePage 表单"] --> Config["MobilePerfRunConfig"]
    Config --> Temp["临时 mobileperf_run.conf"]
    Temp --> Worker["独立 Python/ADBLab worker 进程"]
    Mode["主窗口选择模式"] --> ModeFile["后台原子发布本次运行的临时模式文件"]
    ModeFile --> Worker
    Worker --> Monitors["CPU / Mem / Traffic / FPS / FD / Threads / Monkey / Logcat"]
    Monitors --> Device["Android ADB 数据源"]
    Device --> CSV["各指标 CSV / 原始日志"]
    CSV --> Report["Report + Excel"]
    Report --> Result["包名/时间戳与运行编号组成的独立目录及 XLSX"]
    Stop["超时 / exit event / stop 文件"] --> Worker
    Worker --> Pull["拉取 heapdump 和配置的设备日志路径"]
    Pull --> Result
    Worker --> Cleanup["结构化收口；适配层清理临时配置"]
```

结果目录包含设备型号、系统版本、包版本、指标和可能的设备日志/heapdump，可能含个人或业务敏感信息；当前未见加密、自动保留期或访问控制。连续运行配置在 `StartUp` 读取时逐层剥离 Unicode/历史字节序标记（`_CONFIG_BOM_PREFIXES`），并保持输入文件只读。

## 数据保留与删除

- 通用结果正文、显示预览及应用异常的容量、导出和保存位置统一见
  [操作结果与应用诊断](../guides/OPERATION_RESULTS.md#状态与资源边界)。日志技术缓冲见
  [日志架构](ARCHITECTURE.md#主题字体与日志)。
- AppSettings 当前使用 schema v3；DeviceStore 没有 schema/version，两者都没有保留期策略。
- 截图、视频、bugreport、备份、MobilePerf 报告由用户选择目录，应用不会统一清理。
- MobilePerf 在建立本次结果目录后才调用 `StartUp.clear_heapdump()`，仅处理该目录归属清单中
  匹配设备及任务命名空间、已成功拉取且超过 3 天的条目。采集收尾同样按清单中的精确路径清理；
  没有清单、归属不符或尚未成功归档的设备文件保留，不按包名模糊删除历史文件。
- CI 制品与版本保留规则见 [BUILD_AND_RUN](../guides/BUILD_AND_RUN.md#cicd)。
- 未决的数据保护与保留要求见 [RISKS_AND_DEBT](RISKS_AND_DEBT.md)。
