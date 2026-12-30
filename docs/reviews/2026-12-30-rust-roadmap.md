# ADBLab · Rust 深度迁移与第八阶段实现方案

> 已确认路线，首轮范围为批次 0–5 · 2026-12-30 · rust-dev · 基准提交 0fe3450a · 应用 3.3.6 保持不变
>
> 本文保存批准时的目标与证据。清单是验收要求。批次 0–5 的实测、已交付范围和待验平台见[实施验收](2026-12-30-rust-stage-8-acceptance.md)。日志和任务查找见[批次 6–7 验收](2026-12-30-rust-stage-8-batches-6-7-acceptance.md)。采样、性能曲线、Excel 与桌面操作见[批次 8–9 验收](2026-12-30-rust-stage-8-batches-8-9-acceptance.md)。进程表、桌面操作与交付检查见[批次 10–12 验收](2026-12-30-rust-stage-8-batches-10-12-acceptance.md)。后续进度见[项目记忆](../memory/README.md)。[早期原型](2026-12-30-rust-stage-8.md)单独保留。

**建议采用“必需 Rust 内核、按模块交付、每条规则一个实现”。** 第八阶段先解决能让用户丢稿、不能启动、首屏卡顿的实际问题。后续按依赖关系，让 Rust 连续接管目录、日志、搜索、采样和报告的数据处理。保留现有 PySide6、QFluentWidgets、Java Helper 和设备工具体系。

### 决策摘要

| 需要决定的事 | 建议 | 原因 |
|---|---|---|
| 第八阶段先做多少 | 批次 0–5 作为首个可用里程碑，6–9 完成深度迁移，10 按证据择优，11–12 按同一候选验收 | 把草稿保护、应用图标、目录切换和日志重绘先交付，避免等待 Excel、Unicode 等全部完成 |
| 原生依赖 | 先交付能自举、能校验、能修复安装的工具，再要求 API 9 | 评审时本机虚拟环境 API 8，源码草稿要求 9，顺序颠倒会使 PyCharm 无法进入主界面 |
| Python 回退 | 已迁移的计算在生产中只允许 Rust。每模块一次切换，旧代码只用于隔离差分 | 禁用环境开关只能解决缺扩展时的回退，特殊输入、短输入和平台分叉须逐条消除 |
| 最先迁入 Rust 的业务模型 | 不可变目录快照和排序、筛选视图 | 目标明确，可在合成输入中完整验证，不必先改变设备控制或页面 |
| 日志关键词语义 | 查找、高亮和定位不隐藏其他行。等级和进程控制可见性。导出沿用已有命中行规则 | 保住当前阅读交互，避免把关键词又改为破坏上下文的筛选条件 |
| 体积目标 | 迁移计算模块的 Python 生产代码净减少，整包实测单列 | Qt、保护逻辑、Rust 二进制和压缩比例都会影响最终大小，不能用源文件行数承诺安装包更小 |

**执行依据。** 用户本次提供的 31 节方案、第八阶段评审 `docs/reviews/2026-12-30-rust-stage-8.md`、ADR-0008 与 ADR-0009、当前仓库源码和回归用例。三路复核分为交付与构建、文件与应用、日志与搜索。复核确认了以下阻塞点，尚未批准上线或发布。

### 分批路线与停止条件

| 交付节点 | 依赖与顺序 | 通过后能承诺什么 |
|---|---|---|
| P0 可运行 | 0 只读审计 → 1 工具自举和必需扩展 → 2 预览数据保护 | PyCharm、主程序及采集入口能够识别匹配的扩展。导航和保存不丢稿。暂不宣称所有计算已迁完 |
| P1 首轮体验 | 3 应用图标 → 4A Qt 模型 → 4B Rust 目录 → 5 日志绘制 | 能将 Qt 控件、Rust 快照、解码和文档绘制的收益分别归因 |
| P1 核心数据 | 6 日志存储和索引 → 7 任务正文 → 8 CSV 和统计 → 9 报告 | 每个验收通过的模块只有一套生产计算，对合法特殊输入仍有完整支持 |
| P2 有证据再迁 | 10 高频输出 | 只移动热点解析，设备命令仍由 Python 管理 |
| P0 交付门槛 | 11 重复实现清账 → 12 同一候选四架构验证 | 只有实际完成的平台和制品才能标记通过。构建、回归、清理从首次切换起持续执行 |

建议按一批一个可独立验收的改动单元组织。在开发副本实现和核验候选，当前分支每个可用节点都能跑起来。批准路线和批次 0–5 不包括提交、推送和发布。

## 1. 已确认事实与代码基线

以 `0fe3450af72f11038a9a0a575a491a3a684e2d90` 的独立源码副本作 A 组。该提交已含 Windows 应用列表样式归属修复 `9fe01f00` 和静态启动图标缩小 `f6bdfd38`。历史 2550d08b 的测量只用来说明取舍。暂停前已改动的 29 个受跟踪文件及 1 个新增测试参考文件保留为草稿，未暂存、未提交、未推送。

| 同口径统计 | 已提交 API 8 | 暂停前 API 9 草稿 | 变化 |
|---|---:|---:|---:|
| Python 生产文件 | 415 | 415 | 0 |
| Python 物理行 | 113,760 | 113,775 | +15 |
| Python 排除空行、整行注释 | 99,348 | 99,357 | +9 |
| Rust 文件数 | 7 | 7 | 0 |
| Rust 非测试物理行 | 1,230 | 1,257 | +27 |
| Rust 源内单元测试数 | 22 | 24 | +2 |
| 两种语言生产物理行合计 | 114,990 | 115,032 | +42 |
| Python 第一方模块压缩负载估计 | 3,331,167 B | 3,331,796 B | +629 B |
| macOS arm64 原生动态库，未额外剥离 | 841,480 B | 843,080 B | +1,600 B |
| macOS arm64 wheel | 357,320 B | 360,012 B | +2,692 B |

统计入口为 main.py 和 controllers、core、gui、mobileperf、models、services、utils。排除 gui/generated、mobileperf/extlib、测试、构建脚本和虚拟环境。保留文档字符串。Rust 计算各源文件进入文件尾部测试模块前的行数。Python 压缩负载是 PyInstaller 6.22.2 逐模块 PYZ 条目估计，未计依赖、归档目录和资源。轮子与其中的动态库重叠，不能相加。两份 wheel 均独立按 release、locked、同工具链重建。当前虚拟环境已有二进制未替换。没有制作整包。

草稿的计算代码已有局部下降。曲线服务 320 → 251 行，任务查找 120 → 112 行，Excel 和流式封装合计 446 → 441 行，加载器 127 → 124 行。这四组净减 85 行。文件预览保护四个文件合计增加 91 行，入口和子进程合计增加 9 行。**目前还不能报告总量下降。** 后续对照按业务职责归类，新增拆分文件一并计数。

## 2. 实测决定先后顺序

本次测量使用 macOS arm64、Python 3.11.18、Qt 6.9.1、PySide6-Fluent-Widgets 1.11.3，Qt 离屏运行。原生扩展来自重新构建的 API 8 wheel，并核对实际加载二进制。Rust 1.91.1，Edition 2024，PyO3 0.30.1，Maturin 1.17.3。开发工具版本与 Cargo 工作区声明的最低 Rust 1.85 分开记录。未接真实设备，未把 Qt Windows 控件风格当作 Windows 系统验证。P95 取排序后第 ceil(0.95 × n) 个样本。

### 应用首屏

500 个打乱的合成应用，9 项首屏，12 张合成 PNG。每组 30 个独立进程，按对交替正反序，固定助手和列表等待，完成后核对像素、首屏数量和命令顺序。下表单位为毫秒。

| 指标 | API 8 原实现 P50 / P95 | 已有指定 PNG 原型 P50 / P95 |
|---|---:|---:|
| 首张解码 | 22.68 / 24.42 | 0.31 / 0.35 |
| 图标回包至当屏齐图 | 28.54 / 30.40 | 6.88 / 7.65 |
| 激活至首个名称 | 122.67 / 124.03 | 122.62 / 123.33 |
| 激活至首张真图 | 255.71 / 259.66 | 233.98 / 236.96 |
| 激活至当屏齐图 | 256.21 / 260.11 | 234.58 / 237.52 |
| 激活至齐图的最长事件间隔 | 25.24 / 27.46 | 9.25 / 9.58 |

齐图 P95 改善约 8.7%，未达到单项 10% 目标。最长事件间隔 P95 缩短 17.89 毫秒，首名 P95 没有增加，达到备选目标。该原型只替换隔离进程的解码方式。切入正式 worker 后需重新验收，不将这组数据宣传为 USB 或启动全程提速。

### 目录与日志

1080 × 640 页面，真实路径框回车，固定设备命令替身，每次提供带随机尾标的完整字节。每方向一次预热和 20 次计时，检查只读取一次、首尾项、旧选区清空及新文件目标。首屏计时点为首个对应视口 Paint 事件开始。可操作要求路径框、已提交路径和操作资格同时成立。

| API 8 目录路径 | 首屏起点 P50 / P95 | 可操作 P50 / P95 | 最长事件间隔 P95 |
|---|---:|---:|---:|
| 24 → 50,000 | 45.37 / 46.97 | 186.08 / 192.42 | 20.48 |
| 50,000 → 24 | 52.38 / 56.32 | 54.78 / 59.06 | 7.14 |

进入 5 万项时，Rust 调用含传值 P50 为 7.77 毫秒，全服务解析 P50 为 38.64 毫秒。首屏绘制起点到可操作的逐轮差值 P50 为 140.65 毫秒。优先去掉约 20 万个单元格的分配与回收，再测减少 FileEntry 和跨语言复制的独立收益。

日志使用 5 万行、每行 230 个字符、关键词 render，关闭换行，从全部等级切换至 W。每项预热 1 次，再计 20 次。核对原文、搜索命中、可见行、文档首尾和导出资格。

| API 8 筛选结果 | 回调返回 P50 | 处理完成 P50 / P95 | 同步追加 P50 | 最长事件间隔 P95 |
|---|---:|---:|---:|---:|
| 5 万行全部保留 | 16.63 | 715.65 / 746.89 | 399.52 | 20.31 |
| 仅移除最后一行 | 17.39 | 758.60 / 816.12 | 418.50 | 22.91 |
| 每 8 行去除 1 行 | 16.87 | 647.41 / 710.24 | 358.67 | 22.65 |

三组每轮都清空了文档。第一组重新追加批次数中位数为 124.5。完成时间包含分片和事件处理，不代表界面连续卡死了 747 毫秒。先解决不必要的文档工作，再评估 Rust 对过滤和索引的净贡献。

同版 43,200 轮合成采样，20 次稳态测量。宽表相邻引号场景曲线解析 P50 / P95 为 30.74 / 31.24 毫秒，进程峰值 28.9 MiB。带稀疏内存采样的整数报告为 383.73 / 925.29 毫秒，进程 CPU 时间为 335.19 / 368.87 毫秒，峰值 48.7 MiB，工作簿 10,555,027 B。报告尾部墙钟变化较大，后续分解临时文件、编码、压缩和最终校验，当前数据不足以断定瓶颈在 Rust 或磁盘。

本次为定方向的局部基线。仍需补齐规模矩阵、正反顺序、真实平台、持续写入、对象与原生分配跟踪。独立数据文件中的脚本计时、压缩估算与正式制品分别解释。

## 3. 现有双实现逐项处理

基准源码有 9 个功能侧 `native_backend()` 直接调用点，位于 7 个生产文件。另有加载器和自检调用。AST 对条件表达式的宽口径扫描在基准中命中 24 处，草稿中 13 处，包含校验、状态和嵌套分支，不能当作回退函数数量。下表按可独立替换的业务规则定界，明确 11 项重叠，性能门槛、后端开关和规则重叠分别统计。

| 编号 | Python 现有计算或分派 | 当前 Rust 覆盖 | 交付时唯一实现与阻断用例 |
|---|---|---|---|
| D1 | services/file_explorer.py 的 _directory_rows、parse_directory_listing | directory_listing、directory_with_sizes | Rust 全量 V1 记录校验。去掉 32 KiB 门槛，错误尾部整份拒绝 |
| D2 | _format_bytes 与目录大小显示列 | Listing.size_labels | Rust 统一字节显示，半偶舍入、TB 封顶、最大 i64、目录横线和原始大小均对照 |
| D3 | gui/features/file_explorer/list.py 的 _sorted_entries 与 modified_sort_key | directory_order | 大小和全日期规则归 Rust，去掉 4,096 行门槛。错排列拒绝，Qt 独占显式区域名比较 |
| L1 | gui/features/logcat/worker.py 的 _filtered_batch、首条确认及高亮行头 | threadtime_headers | Rust Android 分类器统一小批和长头，覆盖 brief、无头和无 PID。iOS 独立输入契约 |
| L2 | gui/features/logcat/search.py 的 _count_entry、_match_count、_spans、matching_lines | log_prefix、log_counts | Rust LogQuery 统一计数、位置和导出命中。1、63、64 行以及特殊折叠用同一规则 |
| T1 | services/tasks/result_search.py 的 _mixed_search、_search、find_result | result_find | Rust 正文查找，短文、近端、长词、回绕及 Unicode 全覆盖 |
| M1 | services/perf_chart_data.py 的 _read_prefix、_feed_batch 与 csv.reader | MetricReader.feed | 共享 Rust CSV 解析，处理跨块引号和不完整末行 |
| M2 | _timestamp、_number 和列选择 | metrics 的时间和指标解析 | Rust 单个时间和数值规则。时区、历史列名、零、非有限数和缺样分别验证 |
| M3 | _ExtremaHistory.compact、reduce_extrema | Series.compact 和草稿 reduce_extrema | Rust 保留流式归并和一次性绘图两种操作，二者的选点规则不同 |
| X1 | mobileperf/android/excel.py 的 _checked_rows、_CsvTable.encoded_batches | report_csv_batch | 复用 M1，去掉 use_csv_blocks 与按系统分派，保留报告特有严格读取和范围上限 |
| X2 | Excel._write_table、Excel.is_number 和逐格重写 | report_batch 与 report.rs | Rust 统一数值、行 XML、图表缓存和特殊单元格。Python 只写容器、关系与样式 |

全局还须审查 `core/native_backend.py`、`main.py`、`mobileperf/android/{startup,report_check}.py`、构建脚本、测试替身、类型声明、动态导入和冻结清单。通过函数名搜索只能得到候选。最终回退清零用调用链、故障注入和实际执行的 Rust 方法共同证明。未迁移的 Python 唯一实现单列，不通过更名隐藏重复算法。

### 复审后对旧草稿的取舍

| 已有部分 | 下一步处理 |
|---|---|
| 文件预览保护及曲线独立标尺 | 保留并复核未覆盖的失败、撤销和取消状态。参考实现仅用于测试 |
| API 9、启动及构建草稿 | 保留已验证的错误反例和 wheel 校验，重整加载器、自举与冻结检查，先解决源码不可启动的风险 |
| 正文查找和 Excel 已有改动 | 归回 7、9 两个批次，验证完整语义再交付。暂不混入首个 P0 节点 |
| 日志、目录快照和 PNG 加速 | 未作为完成的产品功能交付。图标性能来自临时原型，模型和日志尚须实现及验证 |
| 旧评审与既有验证记录 | 保留原输入和日期，附上新数据。历史 Windows API 8 和 Mac 离屏结果不代替候选程序验收 |

## 4. 目标架构与共同规则

```text
PySide6 / Fluent 页面与委托
    │ Qt 事件、可见区、原文选择、状态与错误
    ▼
原有 Python 控制器与服务
    ├─ FeatureSessionRegistry / WorkspaceFeatureHost       页面与设备会话
    ├─ OperationManager / TaskSupervisor                    操作准入、取消和回收
    ├─ CommandRunner / ProcessRunner                        命令、外部工具和 I/O
    └─ core.native_backend                                  装载与契约检查
            │ 有界字节块、列、记录 ID、不可变视图
            ▼
        adblab-python                                       PyO3 转换、异常和资源归属
            ▼
        adblab-core                                         目录、日志、搜索、曲线和报告
```

- Python 是设备会话、Android 用户、连接代次、Root、路径、任务准入、文件句柄与最终发布的唯一负责人。Java 继续处理 Android 端应用信息和图标，外部工具沿用原调用链。保留现有 MobilePerf 子进程边界。
- 重用 `native/crates/adblab-core/src` 及 `native/crates/adblab-python/src/lib.rs`。内核保留 `#![forbid(unsafe_code)]`，只存数据。每个有状态对象有一个会话所有者。禁止静态可变设备缓存、Qt 对象、Python 回调或进程句柄进入内核。
- 固定的 Unicode 数据、非敏感常量可以进程共享。快照和过滤结果可以共享只读记录。只有相同会话、相同请求、相同快照的结果可提交。任务取消先阻止结果投递，再跟踪真实释放。后台工作用现有 worker 和监督机制，不常驻新线程池。
- PyO3 每批先完成参数转换，再对纯计算执行 `py.detach`。长任务分批检查取消，重数据处理放 worker。原生只有一次批量取行，Qt 控件对可见缓存逐格取值。异常上抛时不启动新的设备读写，也不换一种语言重算。
- 错误区分缺模块、架构或依赖不匹配、接口不兼容、数据格式、编码、缺尾、超限、溢出、取消、资源和内部错误。合法空目录、未命中、缺样分别是有效结果。输出长度、索引范围、唯一性、累计值单调性须校验。诊断仅记录模块、阶段和类别，不输出设备唯一标识、图片或完整用户内容。

### 五个发布前必须验证的边界

1. 同为 API 9 但扩展来自旧分支或临时原型。构建清单和实际接口均要验证，避免旧扩展通过导入。
2. 保存已发出，用户继续输入、撤销、切换 Root 或失去连接。晚到回执不能把最新内容标成已保存。
3. 排序或过滤过程中保留着旧右键菜单。触发动作时必须重新验证快照、原记录及设备上下文。
4. 两条日志文字完全相同但来自不同批次，或同一个词在两种搜索规则下命中不同。不能共用字符串相等判断和大小写规则。
5. 很宽的报表在末行出现公式或链接，临时输出又遇到磁盘错误。原 CSV 和已有工作簿必须保留，不能重放采集或留下占用中的句柄。

## 5. 批次 0–2 · 可运行和数据保护优先

每批遵循同一流程。先在旧提交固定预期和反例，验证反例确实能检出问题，再做最小实现、差分、真实调用链和独立复核。已通过等价性验证的模块，在同一个交付批次移除旧计算分支。未通过则把原型留在隔离环境，原正式模块仍按未迁移统计。故障恢复采用上一已验证版本的整套源码与匹配扩展，不在应用内重跑旧算法。

### 0 · 固定比较对象与证据

- [ ] 保留当前工作区原样。按 AGENTS.md、知识库、项目记忆、构建与测试指南核对当前规则，记录基线 SHA、草稿差异、虚拟环境实际扩展、Rust 主机和目标三元组、锁文件、解释器与系统架构。独立构建目录隔离不同源码和架构，禁止复用同名旧 wheel。
- [ ] 按第 3 节对每条路径标注完整计算、局部计算、平台适配、结果校验。补查 PyInstaller、动态注册、兼容导出、Qt 信号和 monkeypatch。标出 Python 同功能函数的实际删除清单与仍在使用的调用方，条件命中数不代替删除清单。
- [ ] 复用 `scripts/benchmark_hotpaths.py` 和 `scripts/benchmark_live_views.py`。补充非对称目录切换、样式真实页面、日志重建和跨语言传输统计。固定输入摘要、随机种子、计时点、原始结果和退出状态。正式测量与对象分配跟踪分开运行。
- [ ] 确认后先写计划和决策草案。只有实际完成的内容才能更新为现行架构。此时不把临时 API 9 直接装入日常解释器。

### 1 · 先建立原生构建闭环，再切换必需依赖

**变更位置**  新增 `scripts/build_native.py`，复用 `scripts/check_build_artifacts.py`。调整 `core/native_backend.py`、PyO3 注册、`typings/_adblab_native.pyi`、`main.py` 和 `mobileperf/android/startup.py`、`report_check.py`。经 CI 授权后接入第 12 批的构建入口。

- [ ] 先覆盖无扩展自举、旧 API、同 API 旧源码、错误架构、缺动态库、方法缺失、继承旧环境变量及无控制台启动。缺扩展必须可运行构建工具和帮助，业务入口明确失败且未向设备发命令。
- [ ] 以当前 `sys.executable` 驱动脚本。建议 `--check` 诊断解释器和工具链，`--build` 从固定源码快照以锁定工具链和 Cargo.lock 生成唯一 wheel，`--install --wheel 文件` 只安装显式验证的自有产物，`--verify` 用新解释器验证。组合执行支持 `--build --install --verify`。这些选项为拟新增接口。
- [ ] 构建时记录源码和配置摘要、锁文件、API、工具链、目标、ABI、Git 基线和是否含未提交改动。把构建身份嵌入扩展，wheel 和二进制实际摘要写入外部清单，避免自引用。预验证在临时目录运行，安装父进程不加载旧 .pyd。禁止覆盖正在使用的 Windows 扩展。保留上一可验证产物和恢复步骤。
- [ ] 同一份版本定义产生 Rust API 常量和 Python 期望值，用契约测试核对实际类、方法、签名、类型桩和自检。API 9 草稿未发布，统一沿用 9，配套必需能力及构建身份。后续只有发生已交付的破坏性契约变化才另升 API，应用版本保持 3.3.6。
- [ ] 保留 `native_backend() -> NativeBackend` 作为现有唯一加载入口，按进程缓存。默认、auto、rust 采用相同业务语义。python 和非法模式给出移除设置与重建提示。启动只查来源、API、能力及装载错误。完整样本放进 `check_backend() -> str` 和独立自检，不在每次正常启动执行。过渡期末清理无用模式判断。
- [ ] Windows windowed、macOS Finder 和 Ubuntu 桌面即使没有控制台也能看见简明恢复提示。只初始化必要的错误显示，不创建工作区或设备会话。CLI 保留 stderr、非零退出码、帮助、UTF-8 管道、启动图进程、工具启动器及无关入口。开发自检可以检查源码新旧，应用启动禁止下载、编译或扫描整个仓库。
- [ ] 用同一 Python 分别执行 `tests/test_native_metrics.py`、`test_gui_bootstrap.py`、`test_startup_diagnostics.py`、`test_worker_stdio.py`、`test_build_app.py`、`test_check_build_artifacts.py` 和 `test_ci_contracts.py` 的受影响节点。缺模块不能跳过原生测试。新扩展与当前解释器成套核验后，才能正式切换。

**草稿处置**  现有加载器已拒绝 API 8 和旧 python 模式，13 项针对性用例由失败转为通过。完整样本仍在正常启动执行，缺少统一自举脚本和同 API 旧构建检测。现有环境还存在 scrcpy bridge 摘要落后，原目录自检曾失败 1 项。隔离副本只重建该辅助程序后自检 53 项通过，未更换原辅助程序。源码自检不等于已验证冻结包。

### 2 · 预览草稿和保存回执

**变更位置**  `gui/features/file_explorer/{page,list,ops,view,transfers}.py`、`services/file_explorer.py` 的原文编码契约。继续由 Python 保护数据。

- [ ] 分开管理已提交路径、输入路径、浏览请求、预览、设备已确认内容、当前草稿和保存请求。保存冻结会话、连接代次、Root、完整路径、预览请求、提交修订、提交文本和原始字节。状态用标识表达，不能读取“进行中”等翻译文案反推业务状态。
- [ ] 未保存或在途保存时拦截会替换正文或目标的导航并保留焦点、保存和手动关闭入口。无编辑的普通导航可继续，目标获取失败保留原有已提交目录和预览。恢复历史时不额外压栈，操作资格仍要求路径一致。现有明确关闭规则保持，不新增自动保存和跨设备草稿恢复。
- [ ] 保存成功只推进该请求对应的已确认基线。例子为读入 A、提交 B、继续输入 C，回执后显示 C 且仍为未保存，撤销至 B 恢复干净，再撤回 A 又为未保存。失败保留重试，旧回执只结算原任务。另存为成功不改变设备已确认版本。保留 UTF-8 BOM、原始换行、截断只读和原字节。
- [ ] 草稿新增 19 个回归场景，暂停前一组关联离屏用例报告 134 通过。进一步覆盖本地另存启动异常、嵌套选择框期间换稿、导航拦截后继续输入、撤销、Root 切换、失选恢复和关闭回收。验收 `tests/test_file_explorer_text.py`、`test_file_explorer_preview.py`、`test_file_explorer_ordering.py`、`test_file_explorer_mutations.py`。要求无多发写入、无丢稿、无旧回执污染。

## 6. 批次 3–5 · 让首屏和常用操作先受益

### 3 · Windows 稳定性与应用图标

- [ ] `gui/features/app_manager/{material,form,page,icons,views}.py` 保持两份局部样式分别由所属视图持有。禁止通过 view.style() 取旧代理，缺插件时保留当前样式。先跑 `tests/test_app_manager_material.py::test_app_list_native_style_lifetime_in_subprocess`，观察销毁次数和退出码。Windows 实际系统再覆盖先选设备和进入页面后选设备、双视图互切、换主题、重连及连开连关。
- [ ] 首个改动只替换 `AppManagerIcons._receive` 中的格式探测。对 `services/app_icons.py` 已验证 PNG 使用 QBuffer 和 QImageReader，显式设置格式并关闭自动识别，缓冲区持续到 read 完成。保留 256 KiB 和 256 像素边界、失败占位、指纹、Android 用户、epoch 校验及预取取消。损坏图不清除已到的名称。
- [ ] 隔离验证解码线程。优先在 `gui/workers/app_manager.py` 现有读取线程解码 QImage，GUI 仅转换 QPixmap、QIcon 并装饰。先核对 app_icon_loaded 的字节信号消费者，保留公开信号契约，避免同时长期持有 PNG 和解码图片。分开测“指定格式”与“移到 worker”，不额外开池。保持 Java Helper 先名后图、现有设备调用次数及跨设备隔离。
- [ ] 回归 `test_app_manager_activation.py`、`test_app_manager_icons.py`、`test_app_icons_metadata.py` 和 `test_app_manager_user_context.py`。在 100、500、1,000 个应用下分别测冷启动、热缓存、快速远跳、切用户和断线恢复，逐图校验像素、占位和主线程更新。禁止把名称加载完成当作所有图标已显示。

### 4A · 先分离 Qt 控件成本

- [ ] 独立 A 为原表格和 API 8，B 为按需模型和同一 API 8，C 为同一按需模型和新 Rust 目录快照。A 与 B 放在独立对照副本中，正式分支没有切换旧后端的运行开关。
- [ ] `gui/features/file_explorer/list.py` 的 DirectoryTable 采用现有 Fluent TableView 加 QAbstractTableModel，复用文字、文件图标、选择和行背景委托。保留原表头、列宽、拖动、键盘、多选、上下文菜单、父目录、快捷键、可访问文本、焦点和滚动。表格不为每行四列构造 QTableWidgetItem。
- [ ] 统一模型行到原记录 ID 的映射。刷新后按同目录原始身份恢复，切到新目录必须清空旧选区。菜单弹出时记录快照代次，触发时重新确认。过滤只操作可见记录，多选、Shift、Ctrl、Cmd、全选、隐藏项、右键未选中行逐项检查。操作资格须等到列表、筛选、选区和目标全部一致后开启。
- [ ] `test_file_explorer_population.py` 的旧对象分配和销毁断言改为验证真实模型通知、按页取数上限和旧模型释放，避免模拟空单元格。保留现有行为断言及 `test_file_explorer_ordering.py`、`test_feature_typography.py`、`test_file_app_device_admission.py`、`test_file_modified_sort.py` 相关节点。仅在外观和行为对等后进入 C 组。

### 4B · 目录是第一项有状态 Rust 业务模型

建议在 `native/crates/adblab-core/src/directory.rs` 扩展，规模达到单文件难以审查时再拆成 parser、snapshot 和 ordering。PyO3 仅暴露只读对象，`services/file_explorer.py` 提供原 DirectoryListing 的序列适配，`gui/workers/file_explorer.py` 继续持有取消和交付责任。

```python
snapshot = DirectorySnapshot.parse(payload)
view = snapshot.view(include_parent=path != "/")
view = view.ordered("size", descending=True)
view = view.filtered(query)
rows = view.rows(start, count)
ids = view.record_ids(selection_ranges)
records = snapshot.records(ids)
```

- [ ] `services/file_operations.py` 保留单次设备读取、随机尾标、8 MiB 和取消检查。Rust 只接收去尾后的字节。所有 V1 数据走同一解析器。非法 UTF-8、重复名、空名称、点目录、路径分隔符、文件名中的 CR/LF、截断元数据和溢出整份拒绝。合法空格、中文、软链接目标中的嵌入换行完整保留，只移除 readlink 的一个终止换行。
- [ ] 记录用不可变原始数据和轻量字段区间，视图持有原始行号排列与筛选结果。父项是不可变的合成行，不计入目录统计，不能进入文件写入。建议初始每页 128 行、仅缓存视口和相邻页，比较 64/128/256 后定值。按选区批量取得原始名称，避免逐格 PyO3。禁止长期保留第二份完整 FileEntry 集合。
- [ ] 默认名序按 Python 3.11 的 lower 语义，目录与链接先分组再稳定排序。类型用原始类型名，扩展名按 upper 语义。大小使用原始字节和原有半偶舍入。大小和日期分组为父项、真实目录、其他，链接与默认名序分组不同。完整日期、缺年、未知格式的组序不能随降序颠倒，缺年闰日只用 2000 校验。覆盖全角数字、阿拉伯十进制数、İ、末尾 Sigma、ß 和组合字符。
- [ ] 显式名称排序继续由 `name_order.py` 唯一执行平台区域比较，批量传入原名，把完整排列交给 `view.permuted(indices)`。与原生 QTableWidgetItem 比较器逐项对照后才可替换。排列重复、越界或不完整时保留上一已提交快照、表头和选区，显示失败，禁止重读设备、重新用 Python 排序或在错误目标上操作。
- [ ] 联验 `tests/test_file_listing_security.py`、目录填充、排序、变更、预览、模块兼容和旧操作入口。用 A、B 目录同名文件，模拟排序后右键、筛选后复制、Root 改变、旧请求晚到、设备断开与销毁，直接断言发出的路径和参数。额外核对协议上限前后各 1 字节。旧 ls 传输只保留已确认独立消费者，不作为 V1 失败后的重试。
- [ ] 如果 C 对 B 增益不足，保留已通过的模型改动，测量字符串拷贝、跨语言往返、排序索引与缓存淘汰后调整数据布局。C 未满足契约时不宣称目录模块已彻底迁移。

### 5 · 实时日志先减少重复绘制

- [ ] `gui/features/logcat/stream.py::_rebuild` 先确认新条件、记录身份和顺序。无在途索引、无待写入或淘汰、没有布局变化且完整记录一致时，不清空、不追加、不替换文档。更新实际过滤条件、后续行准入和操作按钮，保留跟随、选区、命中、未读和阅读点。同文不同记录不能命中该优化。
- [ ] 仅在严格同前缀且锚点可恢复的情况下，单独试删尾或补尾。正处于换行切换、头部淘汰、快速连续筛选、离页暂停、手动滚动或交错变化时继续使用统一分片呈现。手动滚动优先于待恢复阅读位置。
- [ ] 连续追加按现有行数、字符数和耗时预算调节。分别记录采集、待绘、已绘、淘汰、明确丢弃和回执数量，持续观察队列上限、停止后的排空耗时与内存。不得用缩小前台批次换取无限积压。
- [ ] `test_live_logcat_render_batches.py` 中切包和滚动两条依靠同等级触发重建的测试加入确实被过滤的记录，保留原断言。另测同结果零 clear、零 append、同文换身份、F3/Shift+F3、Esc、暂停清空以及筛选后立即追加。用 `test_log_export_ui.py::test_save_captures_filter_before_dialog_eviction` 验证保存框期间发生淘汰时仍导出原始行。

**首个交付节点。** 必需依赖和 P0 草稿保护通过，首屏、目录、日志分别提供前后计时，说明尚未迁移的功能。只有已经通过的模块才能标为单实现。第 6–9 批的工作仍属于本次总体路线。

## 7. 批次 6–9 · 完整迁移数据与计算

### 6 · 每个日志会话一个 Rust LogStore

- [ ] 先固定 `gui/features/logcat/{worker,ios_worker,stream,search,highlighter}.py` 及 `services/logs/export.py` 的既有数据语义。选包可能在采集线程丢弃其他 PID 的记录，不能承诺事后恢复从未被接收的数据。Python 继续获取 PID 集和设备身份，Rust 按批次代次和 PID 集做匹配。
- [ ] 在 `native/crates/adblab-core/src/logcat.rs` 先统一 Android 解析。threadtime、brief、缓冲区分隔、无头、长头、非标准空白、Unicode 数字、超过 u32 的 PID 分开验。解析返回等级、进程及首条资格，首条有效日志必须在取得投递配额后确认。iOS 独立处理控制行、进程名、续行、设备标识脱敏和迟到代次，不能复用 Android 判定。
- [ ] 每个页面会话一个 `LogStore(max_lines)`，原始记录用会话内单调 ID 和有界分块存储。只允许一个任务所有者提交变更，读者持有不可变批次或只读视图。先以 `append_batch(records, generation)`、`resize(limit)`、`clear()` 验证容量、次序和淘汰，默认选项继续支持 8,000、12,000、20,000、30,000、50,000 行。
- [ ] `view(levels, process)` 只处理可见范围。单独的 `LogQuery` 生成累计命中数、当前项和可见 UTF-16 区间。增量追加、切词、淘汰、视口高亮、下一项和导出行判定必须共享同一匹配逻辑。关键词不作为隐藏其他日志的条件。保持原文行、软换行显示和命中行三种含义。
- [ ] `export_snapshot(view, query)` 在弹出文件选择前冻结原始命中记录，每行最多一次，包含已接收待绘行。导出任务按块读取，完成、取消或异常归还引用。历史快照只能因活动导出暂存，不无限累积。严格 UTF-8 无法表示孤立代理项时，明确报错并保留旧文件，不丢字也不擅自改变格式。
- [ ] 逐步移除 Python 完整记录队列和重复前缀索引。Python 只留需要提交的批次、可见行 ID、选区与 Qt 必需文档。旧代次、错误行数、累计值倒退必须拒绝。关闭后检验原生快照、队列、线程、导出文件句柄和回执全部释放。
- [ ] 回归 `tests/test_phase2_live_logcat_gate.py`、`test_ios_live_log_worker.py`、`test_live_logcat_render_batches.py`、`test_log_export_ui.py`，含多设备同文、同 PID 切会话、迟到回执、iOS 控制行、过滤中取消和关闭时仍有导出。日志索引移除旧 Python 分派后再删 16 行头解析和 64 行搜索的跨语言选择阈值。新阈值仅可决定原生批大小。

### 6 与 7 共用的字符规则

**必须按语义区分。** 在基线 API 8 上实测，原生 `result_find("K", "k")` 返回未覆盖，当前业务却命中 [0,1)。全角尺寸 １２ 的目录也由旧 Python 得到整数 12。直接删旧路径会丢失原本有效的输入。

| 用例 | 日志查找 | 任务正文 |
|---|---|---|
| ß 查 s、ss | 展开折叠，两个词各只计原字一次 | 单字符忽略大小写语义，二者均不命中 |
| K 查 k、ſ 查 s | 按完整 casefold | 沿用字面量 re.IGNORECASE |
| ı 查 i | 按现有 casefold 不匹配 | 命中 |
| 组合字符、变体选择符、全角字母 | 原文不归一化，折叠后映射回原字符 | 不额外 NFC、NFKC 或去变体 |
| 非 BMP、原始 NUL、孤立代理项、CRLF | 返回原文位置与 Qt UTF-16 范围 | 原文位置用于回绕，预览按 Qt 换行规则定位 |

- [ ] 在批次 4B 就建立需要的 CPython 3.11 字符数据，6–7 共享。当前基线 Unicode 14.0.0。采用离线、可复验的紧凑映射表，固定生成版本、来源、许可和摘要。分别覆盖 lower 的上下文规则、upper、casefold、十进制数字、空白及 Python 字面量忽略大小写等价类。对末尾 Sigma 等有上下文的变换单独验证。不得以 Rust 默认小写近似全部语义。
- [ ] 正常输入走临时 UTF-8 和长度边界，包含代理项的块以 UTF-32LE + surrogatepass 传入无损码点序列，避免显式代理对被合并成单个非 BMP 字符。多行不再依赖 NUL 作为唯一分隔。用原始字符区间维护稀疏映射，避免为所有永久日志再建完整 UTF-16 副本。
- [ ] 用独立旧版结果与固定反例验证单码点、上下文、块边界、无效编码及光标范围。生产模块不导入 Python 参考算法。字符数据新增许可或生产依赖需要单独说明体积和平台影响后再采用。

### 7 · 任务中心与诊断正文查找

- [ ] `native/crates/adblab-core/src/search.rs` 增加 `ResultQuery.find(text, offset) -> span | no_match`，与日志共享位置换算，语义独立。短文、近端 2,048、跨 131,072 字符边界、超过 256 字符的词和混排走同一 Rust 查找。禁止返回不支持再由 Python 正则搜余文。
- [ ] `services/tasks/result_search.py` 只负责编排。当前唯一仓内生产消费者为 `gui/widgets/action_result_view.py`，实际使用 start、end、group，测试还使用 span。原函数标注返回 re.Match。先核验是否存在外部约束。建议仓内改用轻量匹配范围对象，提供 start、end、span、group 原有用法，正文由原始区间切片。先检查对外契约，若外部必须获取真正的 re.Match，则在该批切换前单独确认签名调整，不用 Python 正则再次搜索或纠正 Rust 结果。
- [ ] 预览仍为 64,000 字符，命中前保留 2,048 字符上下文并避免从 CRLF 中间截断。保留原始文本、换行、复制、导出、查找起点、末尾回绕和清空。只延续实际存在的上一项或下一项交互，不新增按钮。超大输入用可取消分块和查询代次，切记录后丢弃迟到结果。
- [ ] 核对 `tests/test_native_metrics.py` 和 `tests/test_action_feedback.py` 中 `test_find_uses_original_offsets_but_qt_line_breaks`、`test_long_text_copy_export_search_and_artifacts_keep_complete_payload` 等节点。差分必须同时验证未命中、命中范围、原文和 Qt 选区。

### 8 · CSV、曲线与性能采样

- [ ] 在 `native/crates/adblab-core/src/metrics.rs` 与 `report.rs` 之间建设一套共享 CSV 逻辑记录读取器。Python 打开文件并提供有界块，Rust 保存跨块引号、双引号转义、CR/LF、BOM 和列状态。普通行和复杂行均由同一规则处理。首行、空字段、超长字段、历史列名 datetime/datatime、重复列和截断文件须按当前业务分别判定。
- [ ] 文件解码与 CSV 计算分层。历史曲线读取以 utf-8-sig 和既有损坏字节策略打开，报告路径保持严格检查。原始 CSV 不修改。不同消费方选择不同坏行处理规则，但都不让 Python 重新解析 CSV。事件取消按块检查，原逐条回调需要的粒度保留，不把 Python 回调存进 Rust。
- [ ] 时间戳兼容数字秒、旧下划线日期、横线时间、带时区 ISO 与跨日。缺样不补零，非有限值不绘制。每列最多 2,000 个显示点，按原始样本区间归并，首尾、峰谷及首个平局保留。共同时间轴取保留样本的最小时间，不因时钟回拨擅自重排。
- [ ] 保留 `services/perf_chart_data.py` 对外函数，`gui/widgets/perf_chart_view.py` 与 `gui/features/performance/result_tasks.py` 保留呈现和取消。一次性绘图与流式归并分别验。18 个等高点、limit=8 的反例中，前者选 [0,1,7,13,17]，按现有流式阈值则选 [0,1,11,17]。两项必须分别对照历史结果。
- [ ] 再迁移 `mobileperf/android/{cpu_top,meminfos,process_status,fps,fd,thread_num,trafficstats}.py` 中有稳定样本的计算。先规范输入字段和缺样，再逐项替换 CPU、PSS、FPS、FD、线程与流量差。Python 保留 PID、Android 用户、所属设备、进程歧义拒绝、采样调度和关闭。设备接口总流量不得改成进程流量。新增分析指标另行评审。
- [ ] 回归 `test_perf_chart_data.py`、`test_performance_result_loading.py`、`test_mobileperf_metric_semantics.py`、`test_model_mobileperf.py`、`test_native_metrics.py`。对 1,999/2,000/2,001 和 3,999/4,000/4,001 点、长采集、取消和 I/O 失败验证全部点与错误状态。取消不显示部分成功，读取中断按原规则保留已确认点。

### 9 · Excel 的数据生成彻底归 Rust

- [ ] 先按 `report.rs::needs_compatibility` 列出现有拒绝输入。基线实测公式单元格返回 None，带引号和逗号的物理行消费数为 0。当前 `excel_stream.write_sheet` 还会在图表缓存列超过 64 或第 0 列作为系列时退回整表重读。不能把取消 use_csv_blocks 当成报告已迁移。
- [ ] Rust 复用第 8 批 CSV 读取器。产出有界行 XML、坐标、类型、有效数值、缺样、图表缓存、系列名和关系请求。完整覆盖普通字符串、公式和数组公式、超链接、富文本标记、_xNNNN_、控制字符、Unicode 数字与带下划线数值。特殊表不再 seek 到开头逐格重写。
- [ ] 由 Python 现有工作簿登记表名、样式、链接关系、图表对象、文件位置和句柄。宽表保留有限打开句柄，采用按列分段暂存或有界句柄复用，不能简单把 64 提到无限。先完成一张表的校验再注册，关闭所有句柄后验证 ZIP、XML、单元格、关系和图表再原子发布。
- [ ] 移除 `mobileperf/android/excel.py` 中普通行按平台分派、Python CSV 接续、同功能逐格写入及失效的写入器选择。保留 `excel_stream.py`、`report.py` 和 `report_check.py` 的编排、封装、清理与验证。不要修改内置第三方源码。
- [ ] 测试真实工作簿数值、16 位有效数字对应格式、零与空样本、图表缓存和全量点、列宽和超长表名。上限 1,048,576 行、16,384 列、32,767 字符分别覆盖临界和超限。模拟写满、读取失败和占用，旧文件及 CSV 不变。运行 `test_mobileperf_output_integrity.py` 和独立报告进程，另用目标办公软件实际打开样本。

## 8. 批次 10–12 · 清理与交付

### 10 · 高频 ADB 输出按收益选择

- [ ] 对 `top`、`ps`、`dumpsys meminfo` 和 `pm list packages` 优先采集脱敏样本分布。再看 package、battery、activity、window、getprop、df。把命令等待、输出传输、解析时间和 UI 消费分开，不能根据文本长度直接决定迁移。
- [ ] 优先复用第 8 批已经验证的解析器。只有高频、数据量大或存在重复规则且格式覆盖充分的场景才新增 `adblab-core` 解析函数。低收益路径保留单一 Python 实现。命令权限、Root、设备选择、超时、进程、重试和任何设备写入继续由既有 Python 服务控制。
- [ ] 使用不同 Android 输出版本、重复 PID、跨用户同名包、缺表头、局部缺列与取消样本验证。必须证明实际服务耗时或重复实现维护成本改善。该批不是前面确定性缺陷修复的前置条件。

### 11 · 按模块清账，再做一次全局审计

- [ ] 每批切换后立即删除已被覆盖的生产函数、开关、无用导入、旧版本探测和类型声明。先查调用者、信号槽、重写、动态加载、兼容导出、冻结清单和测试替身。保留真实用户仍在使用的接口与历史文件格式。
- [ ] 最终对第 3 节逐项给出“唯一实现、旧入口去向、正式调用点、负面用例、性能、平台、阻塞”。已迁移模块生产 Python 同功能重算入口数必须为 0。输入阈值不再选择语言，异常不产生设备命令重放。确认打包中没有 tests、旧参考实现、整棵 native/target、编译器或多架构轮子。
- [ ] 故障注入覆盖缺扩展、缺 API、同版本旧制品、返回值错位、非法行号、异常、取消、超限、极端输入和关闭。强制 Python 模式只用于旧提交隔离基准或新版本的拒绝测试。禁止以条件跳过替代必需原生测试。
- [ ] 统计 Python 生产物理行、排除空行与整行注释后的行数、Rust 非测试行、两者合计与测试增量。按计算、平台适配、UI、设备保护、构建和测试拆列，移动文件不计减少。迁移数据模块 Python 行数净减才通过精简要求，整包变大需给组成和原因。

### 12 · 四个产物目标、五个原生运行环境

| 目标 | 构建与交付形态 | 不能被交叉检查替代的验收 |
|---|---|---|
| Windows x64 | x86_64-pc-windows-msvc，onedir、ZIP、Inno Setup | MSVC、SDK、.pyd 和 DLL，中文及空格路径、PyCharm、无控制台错误、Mica、应用管理设备选择、安装维护、更新与卸载 |
| macOS Apple Silicon | aarch64-apple-darwin，.app、ZIP | Cocoa、架构、动态依赖、包内来源、签名有效性、原生材质、退出 |
| macOS Intel | x86_64-apple-darwin，.app、ZIP | 真 Intel 机器原生运行。Rosetta 数据独立列出 |
| Ubuntu 22.04 x64 | x86_64-unknown-linux-gnu，候选 onefile、tar.gz | 整包 glibc、libstdc++、Qt xcb、临时解压执行权限和桌面启动 |
| Ubuntu 24.04 x64 | 原生构建验证，另复验同一份 22.04 候选 | 验证原生 wheel、源码、旧基线整包、xcb，条件允许再验 Wayland。不新增 Linux 发布资产 |

- [ ] 第 1 批完成构建脚本设计，经授权接入 `.github/workflows/Build-exe.yaml`、`ADBLab.spec`、`scripts/build_app.py`。沿用 `scripts/packaging_manifest.py` 的许可收集。当前 ubuntu-latest 不能代表两个指定版本。先验证目标环境和整个依赖集合，再确定最低支持版本。保留已有版本检查、触发条件、标签和发布资产。
- [ ] 每目标准备当前解释器、Rust 1.91.1、Maturin 1.17.3 和平台链接器。先执行 Rust 测试，独立目录按 Cargo.lock 构建，验证架构和 wheel 身份，安装后开新进程验证已加载二进制及真实计算，再执行 PyInstaller。缓存至少区分 OS、架构、工具链、锁文件、原生配置和 ABI。普通用户运行不需要 Rust、Cargo 或系统 Python。
- [ ] `scripts/check_build_artifacts.py native --wheel <wheel>` 核对 wheel、自有扩展、当前源码与加载文件。冻结程序必须在无开发路径、无后端强制开关下验证。模块来自包内，许可可读，主程序及独立 MobilePerf 子进程真实执行，工作簿可解析。旧版安装升级夹具仅在检查真实旧载荷时保留旧自检集合，现版安装器验收不能漏掉报告。
- [ ] `scripts/check_macos_package.py` 核对 Mach-O、依赖及签名。保留 release profile 的 strip 约束，禁止破坏 LINKEDIT。安装前 wheel 对应二进制做精确比对，重新签名后核对嵌入身份、架构、来源及签名，不错误要求签名前后整文件哈希一致。
- [ ] `scripts/build_windows_installer.py` 和 `scripts/check_windows_installer.py` 验证 ZIP、正常安装与升级链。有企业访问策略时分开定位 base_library.zip、encodings、APK 和 DLL 的实际可读性，不关闭防护，不绕过策略。
- [ ] 真实完整打包、CI/CD 变更、新增生产依赖、系统安装、真实设备受限操作、上传、提交、推送、签名发布和 Release 按项目授权边界单独处理。**确认这份方向不自动授权这些操作。**

## 9. 统一验收标准

### 性能与资源

| 场景 | 样本和方法 | 是否接受 |
|---|---|---|
| 应用图标 | 100 / 500 / 1,000 个应用，基线和候选各至少 30 个独立冷进程，按对交替，另测热启动 | 齐图 P95 降低至少 10%，或最长事件间隔 P95 降低至少 10 毫秒且齐图不变慢。首名 P95 最多延迟 5 毫秒，像素相同 |
| 目录切换 | 24 / 2,048 / 4,096 / 10,000 / 50,000 / 100,000 以及实际 8 MiB 边界。每个方向至少 20 次，含有序、乱序、混合和长名 | 进入大目录 P95 降低至少 25%，小目录额外开销不超过 2 毫秒。C 对 B 在 24 → 5 万与 5 万 → 5 万再降至少 10%，5 万 → 24 无明显退化 |
| 日志 | 8,000 / 12,000 / 50,000，正反顺序各至少 20 次。相同、增尾、删尾、交错、换行、连续写、淘汰与切词分开 | 相同结果零清空零重复写入。交错就绪 P95 和高频长行前台最长事件间隔 P95 各降低至少 15%。短日志、后台和换行退化不超过 5%，不增加丢失与积压 |
| 任务查找 | 近端、跨块、正文预览边界、超长词、不同字符语义、正反向和未命中 | 命中数、原文位置、回绕、光标一致。短文本无明显退化，大文本首次与连续查找耗时持平或改善 |
| 曲线与报告 | 短时、43,200 / 51,840 轮，按采样间隔生成 72 小时等量样本，窄表、宽表、特殊输入 | 样本和图表数据准确、取消可回收、尾延迟可解释。合成回放与真实连续 72 小时运行分别标识 |
| 启动和释放 | 冷启动、热启动、反复开关、切换设备与页面、断连重连、退出 | 无新增静默退出、无错设备操作、无持续增长的队列、句柄、线程或快照，性能退化需定位后再决定 |

对照使用同机、同输入、同一计时点、同工具链和构建参数。各组保留首次、P50、P95、最大值、事件间隔、首屏和可操作时间、CPU 时间与利用率、进程峰值 RSS 或工作集、Python 分配和对象、原生对象/容量及退出后残留、PyO3 调用数和双向传输字节。Python 分配跟踪不能替代进程或 Rust 内存。计时与侵入式内存分析分组进行。

单列动态库、wheel、第一方 PYZ 估算、实际安装目录、压缩包、Windows 安装器及相同内容工作簿的体积。没有完成正式制品时，该列写“待测”。若当前同机基线成立，24 → 5 万的首个 P95 目标约 144.31 毫秒，交错日志约 603.70 毫秒。正式比较以配对复验的基线乘目标比例为准。

### 运行与回归

- [ ] 具体变更对应具体 pytest 节点，按服务、GUI、子进程和打包的调用链扩展。最后冻结同一 SHA，按项目测试指南分批做必要离线全量回归。按唯一节点记录通过、断言失败、准备错误、条件跳过、崩溃和超时。历史第七阶段 11,565 项记录属于旧提交，后来的定向修复不追改原报告，也不计入本版通过数。
- [ ] 原生相关基础命令如下。解释器必须是对应目标实际使用的项目 Python。未安装扩展的环境也应能运行诊断脚本。

```bash
cargo fmt --all --manifest-path native/Cargo.toml --check
cargo test --locked --manifest-path native/Cargo.toml -p adblab-core
cargo clippy --locked --manifest-path native/Cargo.toml --workspace --all-targets -- -D warnings
python -m pytest -q tests/test_native_metrics.py
python main.py --self-check packaging
python main.py --mobileperf-worker --self-check-report
python -m ruff check .
python -m pyright
python scripts/check_source_text.py
python scripts/check_comment_language.py
python scripts/check_doc_links.py
```

- [ ] 复核测试条件、设备替身和真实 GUI 的差异。离屏用于可重复的控件行为，Windows、macOS Cocoa、Ubuntu 原生窗口各自验收。覆盖亮暗和系统主题、简繁与英文、默认与大字号、100/125/150/175/200% 缩放、窄窗和最大化、键盘与无障碍、空闲、加载、失败、取消和关闭。
- [ ] 功能冒烟覆盖设备发现、应用管理、文件、实时日志、性能、任务中心、APK、Android 和 iOS 已支持能力、投屏与独立遥控器。合成设备只说明程序行为，真实设备另列授权与结果。不通过删除断言、放宽预期、降级跳过或把故障重试成成功来放行。
- [ ] 每批都出一份短记录。说明基线/候选身份、文件和接口变化、生产增减行与重复实现删除数、真实方法调用、性能和体积、命令及结果、失败归因、未测平台、回收状态与下一步。评审者需核对测试断言能否识别旧错误。

## 10. 确认后的项目文档与权限

| 文档 | 写入时点与内容 |
|---|---|
| docs/reviews/2026-12-30-rust-stage-8.md | 保留原始数据，补充新路线入口及批准状态，避免覆盖旧评审 |
| docs/architecture/adr/0010-required-native-compute.md | 当前编号空闲。说明哪些决策取代 0008 和 0009，保留旧记录。记录唯一实现、数据归属、接口、错误与交付 |
| docs/project-knowledge/PROJECT_OVERVIEW.md、ARCHITECTURE.md、MODULE_MAP.md、DEPENDENCY_MAP.md | 按落地进度更新实际职责、版本来源、原生入口、调用链和依赖，不提前写成全部完成 |
| BUSINESS_FLOW.md、DATA_FLOW.md、UI_IMPLEMENTATION.md、RISKS_AND_DEBT.md | 分别维护流程、数据口径、Qt 呈现约束和已知限制。风险条目只写一份 |
| docs/guides/BUILD_AND_RUN.md、TESTING_GUIDE.md | 仅把已通过的命令列为可用，单列未验证平台和故障恢复。更新可选扩展及旧双后端指引 |
| docs/README.md、docs/memory/README.md、日期记忆和第三方说明 | 增加索引、证据和残余事项，校对链接、术语与许可。保留历史事实，不改写旧记忆 |

AGENTS.md 现有 Python/Qt、工具执行和权限约束继续有效。建议仅在正式切换后补充“业务入口要求同架构 Rust 原生模块，计算规则只保留一套生产实现”。不扩大任何写入、设备或发布权限。

**立项时状态。** 旧计划下产生的本地草稿仍在，尚未通过新方案的完整验收。评审时 Mac 项目 .venv 为 API 8，工作区草稿要求 API 9，直接从该解释器启动将被拦截。临时 API 9 仅用于前置验证。Windows 的 API 8 记录属于用户提供的历史证据。五个原生环境的最终源码、GUI、冻结包、安装及真机验证仍待执行。后续按批次登记完成项和未验证环境。
