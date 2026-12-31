# ADBLab 项目知识库

本知识库描述当前实现。代码、配置与可执行测试是事实来源；实机、许可或部署条件无法从仓库
确认时标记为“待确认”。历史 ADR 和验收记录只供追溯，不作为当前实现或门禁要求。

## 按任务查阅

先用[问题关键词](project-knowledge/MODULE_MAP.md#按问题定位)定位当前实现。
[项目提示词](../AGENTS.md#按任务选择提示词)按架构、界面、设备和验证分工。只读当前任务对应章节。

| 需要了解或修改 | 文档与维护边界 |
| --- | --- |
| 项目用途与能力 | [PROJECT_OVERVIEW](project-knowledge/PROJECT_OVERVIEW.md) |
| 功能在哪、从哪里测试 | [MODULE_MAP](project-knowledge/MODULE_MAP.md) |
| 分层、对象归属、并发与关闭 | [ARCHITECTURE](project-knowledge/ARCHITECTURE.md) |
| UI 组合、材质字体、控件、布局与滚动动画 | [UI_IMPLEMENTATION](project-knowledge/UI_IMPLEMENTATION.md) |
| 导航、设备目标、业务成功/失败/取消路径 | [BUSINESS_FLOW](project-knowledge/BUSINESS_FLOW.md) |
| 数据对象、配置字段、存储与保留 | [DATA_FLOW](project-knowledge/DATA_FLOW.md) |
| 依赖、外部工具及命令边界 | [DEPENDENCY_MAP](project-knowledge/DEPENDENCY_MAP.md) |
| 未闭环问题与验证缺口 | [RISKS_AND_DEBT](project-knowledge/RISKS_AND_DEBT.md) |
| UI 尚未统一的实现与候选优化 | [UI 优化账本](project-knowledge/RISKS_AND_DEBT.md#ui-一致性与体验优化) |
| 项目专有术语 | [glossary](project-knowledge/glossary.md) |
| 环境、运行、翻译资源、打包与版本 | [BUILD_AND_RUN](guides/BUILD_AND_RUN.md) |
| Rust 必需扩展、PyCharm 启动检查和离线性能对照 | [扩展安装](guides/BUILD_AND_RUN.md#rust-计算扩展) · [对照验证](guides/TESTING_GUIDE.md#计算后端与性能对照) |
| Rust 接入范围和阶段结果 | [第十二阶段验收](reviews/2026-12-31-rust-stage-12-acceptance.md) · [第十一阶段验收](reviews/2026-12-31-rust-stage-11-acceptance.md) · [第十阶段验收](reviews/2026-12-31-rust-stage-10-acceptance.md) · [当前计算边界](project-knowledge/ARCHITECTURE.md#原生计算边界) · [第八阶段批次 0–5 验收](reviews/2026-12-30-rust-stage-8-acceptance.md) · [批次 6–7 验收](reviews/2026-12-30-rust-stage-8-batches-6-7-acceptance.md) · [第八阶段实施路线](reviews/2026-12-30-rust-roadmap.md) · [第八阶段初步评审](reviews/2026-12-30-rust-stage-8.md) · [第七阶段实测](memory/2026-12-30/rust-stage-7-acceptance-memory-2026-12-30.md) · [全量门禁](memory/2026-12-30/rust-stage-7-offline-gate-memory-2026-12-30.md) · [第七阶段评审](reviews/2026-12-29-rust-stage-7.md) · [图标和目录基准](memory/2026-12-29/rust-stage-7-review-memory-2026-12-29.md#计时口径) · [第六阶段实测](memory/2026-12-29/rust-stage-6-implementation-memory-2026-12-29.md) |
| ADB 执行环境自动适配与独立快速命令 | [ADB_FAST](guides/ADB_FAST.md) |
| 实时日志、保存筛选结果和提取设备报告 | [实时日志的保存与设备操作](guides/LOG_EXPORT.md) |
| iPhone、iPad 的 USB 识别、逐台镜像与实时日志 | [iOS 设备使用指南](guides/IOS_USB_MIRROR.md) |
| 任务中心时间线、卡内详情、失败提示、附件与应用诊断 | [操作反馈与任务记录](guides/OPERATION_RESULTS.md) |
| 测试选择、隔离、质量工具与注释规范 | [TESTING_GUIDE](guides/TESTING_GUIDE.md) |
| 协作、授权与修改范围 | [AGENTS.md](../AGENTS.md) |
| 文档组织、事实核实与清理 | [CONTRIBUTING_DOCS](CONTRIBUTING_DOCS.md) |
| 新会话接续、开发记忆与验证快照 | [项目记忆索引](memory/README.md)；读取与更新约定以根 AGENTS.md 为准 |

快速入门先读概览和模块地图；修改具体行为时再读对应流程、架构或数据章节，沿代码调用链
核对失败、取消和清理路径。分层、CLI 入口和页面路由的自动检查见[测试指南](guides/TESTING_GUIDE.md#基础约定)。仅阅读知识库或修改文档不触发全量测试，验证按测试指南选择。

## 分区

| 分区 | 内容与更新方式 |
| --- | --- |
| `project-knowledge/` | 当前事实；与代码同步，带核实日期 |
| `guides/` | 运行和维护方法；命令及规则变化时更新 |
| `architecture/adr/` | 决策缘由；保留历史，不维护当前进度 |
| `reviews/` | 按日期保留评审依据、候选方案与取舍。尚未实施的建议不作为当前行为或发布要求 |
| `archive/` | 有追溯价值的阶段材料；不回改正文 |
| `memory/` | 按日期追加的开发记忆与接续索引；记录当时证据，不代替当前代码或知识库 |

每项事实只在一处展开，其他页面链接引用；界面局部排版和已修复问题不逐条堆入架构页。
未闭环事项集中在风险账本，临时分支、测试数量和验收结果不进入现状文档。

## 决策索引

- [0001 增量迁移](architecture/adr/0001-incremental-vnext.md)
- [0002 Operation 契约](architecture/adr/0002-operation-contract.md)
- [0003 项目结构](architecture/adr/0003-project-structure.md)
- [0004 Services 与 MobilePerf 隔离](architecture/adr/0004-services-package.md)
- [0005 命令/进程执行接口](architecture/adr/0005-exec-interface.md)
- [0006 设置 schema](architecture/adr/0006-appsettings-schema.md)
- [0007 按职责统一目录](architecture/adr/0007-responsibility-directory-consolidation.md)
- [0008 保留 Qt 与任务归属，分批调用 Rust 计算](architecture/adr/0008-native-compute-boundary.md)
- [0009 用 Rust 分批生成 Excel 行和图表缓存](architecture/adr/0009-report-xml-streaming.md)

- [0010 必需的 Rust 计算内核与分批迁移](architecture/adr/0010-required-native-compute.md)
- [0011 每会话日志缓存和任务正文查找](architecture/adr/0011-native-log-and-result-search.md)
- [0012 性能曲线与 Excel 共用原生 CSV 读取器](architecture/adr/0012-native-metrics-and-report.md)
- [0013 Android 进程表和用户归属](architecture/adr/0013-native-process-table.md)
- [0014 采样身份、进程冲突与帧时间](architecture/adr/0014-native-sample-identity.md)
- [0015 整份响应的归属、计算与交付](architecture/adr/0015-native-response-snapshots.md)
- [0016 应用查询与连续采样](architecture/adr/0016-native-application-sampling.md)

历史阶段与验收索引见 [archive/README](archive/README.md)。

## 重构设计与验收索引

[第十二阶段实现与验收](reviews/2026-12-31-rust-stage-12-acceptance.md)记录 [API 16](architecture/adr/0017-native-adb-replies.md) 的回执、设备、流量与预览修复，含基线和实测范围。

[第十二阶段提案](reviews/2026-12-31-rust-stage-12.md)记录命令回执、设备清单、流量基线与文本分片的离线证据、三路评审和实施条件。

[第十一阶段实现与验收](reviews/2026-12-31-rust-stage-11-acceptance.md)记录 API 15 的应用归属、连续采样、文件保真、首屏与日志对照。

[第十阶段实现与验收](reviews/2026-12-31-rust-stage-10-acceptance.md)记录 API 14 的完整输入迁移、应用排序、预览、采样回放和代码体积对照。

[第九阶段实现与验收](reviews/2026-12-31-rust-stage-9-acceptance.md)记录 API 13、采样与权限修复、日志跟随、应用图标、文件预览、体积和跨平台边界。

[第九阶段提案](reviews/2026-12-30-rust-stage-9.md)记录 API 12 复核后的采样与应用归属、日志跟随、图标与预览遗留，以及进程、帧时间和日志原型的取舍。
[第八阶段批次 10–12 验收](reviews/2026-12-30-rust-stage-8-batches-10-12-acceptance.md)记录 API 12、采样与选区修复、桌面响应、体积和各目标的实际验证范围。
[第八阶段批次 10–12 提案](reviews/2026-12-30-rust-stage-8-batches-10-12.md)列出采样和选区修正、应用冷启动、Rust 解析对照、桌面遗留与跨平台交付条件。
[第八阶段批次 8–9 验收](reviews/2026-12-30-rust-stage-8-batches-8-9-acceptance.md)汇总 API 11、性能曲线、Excel、预览、截图单列、图标调度与日志专项。
[第八阶段批次 8–9 与桌面操作提案](reviews/2026-12-30-rust-stage-8-batches-8-9.md)列出曲线与报告的实测、双击预览、截图单栏、应用调度和日志遗留。
[第八阶段批次 6–7 验收](reviews/2026-12-30-rust-stage-8-batches-6-7-acceptance.md)汇总 API 10、字符差分、渲染性能、体积和待验平台。
[第八阶段批次 6–7 提案](reviews/2026-12-30-rust-stage-8-batches-6-7.md)列出日志交错筛选、任务正文查找的实测耗时、复现输入和建议验收线。

[历史设计与阶段验收](superpowers/README.md)收录重构、安装与平台验证材料。当前行为从上面的
业务流程和指南查起。旧命令仅供复盘。

## 保留的历史方案

[无线配对与页内连接](superpowers/README.md#保留的历史方案)等早期方案保留在原目录。

### 任务中心旧方案

需要理解旧列表、抽屉或表格时再查[历史索引](superpowers/README.md#任务中心旧方案)。
主窗口使用[时间线与卡内详情](guides/OPERATION_RESULTS.md)。

## 文档验证

使用仓库解释器运行 `scripts/check_doc_links.py`，再用 Git 运行 `git diff --check`。
[文档约定](CONTRIBUTING_DOCS.md)说明如何核对正文、链接和历史材料。
