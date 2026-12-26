# ADBLab 历史设计与验收

这里保留原来的计划、历史链接和当时的验收结论，仅用于追溯。文中的版本、发布状态、待办、
命令和授权只代表写作时点。开发请从[当前知识库](../README.md)和[模块地图](../project-knowledge/MODULE_MAP.md)开始。

## 重构设计与验收索引

- Windows 安装版与免安装版并行交付：[设计](specs/2026-10-24-windows-installer-design.md)、
  [实施与验收记录](plans/2026-10-24-windows-installer.md)。已实现并推送 PyInstaller
  onedir + Inno Setup 双产物构建和维护协议；[构建与恢复指南](../guides/BUILD_AND_RUN.md#windows-安装版与免安装版)
  记录接口和兼容边界。四平台 CI 构建、Windows 独立升级 fixture 与正式产品自动安装验收已通过，
  标准用户、官方旧应用载荷升级、18 个故障阶段及默认位置/快捷方式验收也已通过，详见
  [补充验收记录](plans/2026-10-24-windows-installer-extended-acceptance.md)。产物可从
  记录中的 Actions 链接下载，尚未正式发布；人工向导/设备、物理断电等边界仍保留。
  [应用内安装包升级](plans/2026-10-24-windows-installer-update.md)已实现并通过本地关联及冻结验证，
  使用方式及正式资产验收边界见[构建指南](../guides/BUILD_AND_RUN.md#应用内安装包升级)。
- adblab 按职责合并到现有目录：[逐模块设计](specs/2026-10-24-adblab-responsibility-merge-design.md)、
  [实施与验证记录](plans/2026-10-24-adblab-responsibility-merge.md)。业务、基础设施和 Qt 实现分别归入
  services/core/gui，不新增顶层目录；旧内部命名空间在验证后退役，原 models/GUI 兼容入口与数据保持。
- [重构后目录、架构与兼容性复审](plans/2026-10-24-post-refactor-audit.md)：记录现有入口与调用链复核、APK 关闭取消反馈及测试清理协议修复。
- [字体、布局与 Qt 退出验证记录](plans/2026-10-24-ui-stability.md)：记录重构后遗留失败的根因、兼容修复和独立审阅。
- [全项目持续重构路线图](plans/2026-10-23-project-refactor-roadmap.md)记录前期整体范围、保留依据与阶段验收；后续顶层目录统一由上述职责合并计划单独记录。
  Controller 模型创建与装配已完成并行实施与独立审阅：[设计](specs/2026-10-23-controller-model-composition-design.md)、
  [计划与验收](plans/2026-10-23-controller-model-composition.md)；相关项目目录与功能模块归位亦已完成。
- 服务与 Logcat 功能目录归位：[设计](specs/2026-10-24-feature-directory-boundaries-design.md)、
  [实施计划与验证](plans/2026-10-24-feature-directory-boundaries.md)。应用 helper、性能配置/结果和
  Logcat 页面协作者按职责归包，保留旧公开入口，已完成验证与最终独立审阅。
- FileExplorer、AppManager、Performance 功能包：[设计](specs/2026-10-24-gui-feature-packages-design.md)、
  [实施计划](plans/2026-10-24-gui-feature-packages.md)。已完成并最终审阅，保留旧入口和worker替换点。
- 设置保存生命周期：[设计](specs/2026-10-24-settings-save-lifecycle-design.md)、
  [实施计划](plans/2026-10-24-settings-save-lifecycle.md)。已完成并最终审阅，保存线程与同步写入由owner统一关闭。
- 截图功能包：[设计](specs/2026-10-24-media-feature-package-design.md)、
  [实施计划](plans/2026-10-24-media-feature-package.md)。六份实现已归包并最终审阅，保留旧入口及实际globals。
- 设置规则与历史迁移分包：[设计](specs/2026-10-24-settings-schema-boundaries-design.md)、
  [实施计划](plans/2026-10-24-settings-schema-boundaries.md)。已完成并最终审阅；保持持久化owner和数据协议。
- Remote窗口平台分包：[设计](specs/2026-10-24-remote-windowing-package-design.md)、
  [实施计划](plans/2026-10-24-remote-windowing-package.md)。已完成并最终审阅；保留原跟踪策略和工厂入口。
- 首页与工作区页面分包：[设计](specs/2026-10-24-home-workspace-pages-design.md)、
  [实施计划](plans/2026-10-24-home-workspace-pages.md)。已完成并最终审阅，完整类归位且保留旧导出与设置替换边界。
- 应用查询服务提取：[设计](specs/2026-10-24-apps-query-services-design.md)、
  [实施计划](plans/2026-10-24-apps-query-services.md)。已完成并最终审阅，保留身份、查询预算和信号发布契约。
- Controller媒体职责归包：[设计](specs/2026-10-24-controller-media-boundaries-design.md)、
  [实施计划](plans/2026-10-24-controller-media-boundaries.md)。已完成并最终审阅，保留旧组合入口、注册与安装协议链。
- 设备发现Qt适配器：[设计](specs/2026-10-24-device-discovery-adapter-design.md)、
  [实施计划](plans/2026-10-24-device-discovery-adapter.md)。已完成并最终审阅，窗口保留扫描资源所有权和旧同对象类入口。
- 应用动作与归档服务：[设计](specs/2026-10-24-apps-actions-archives-design.md)、
  [实施计划](plans/2026-10-24-apps-actions-archives.md)。已完成并最终审阅，保留用户核验、写命令、归档格式及通知时序。
- 文件事务服务：[设计](specs/2026-10-24-file-operation-services-design.md)、
  [实施计划](plans/2026-10-24-file-operation-services.md)。已完成并最终审阅，保留原始字节、取消、原子发布及清理归属。
- 应用与文件 Qt worker 目录归位：[设计](specs/2026-10-24-worker-directory-boundaries-design.md)、
  [实施计划](plans/2026-10-24-worker-directory-boundaries.md)。已完成并通过全项目独立终审；保留旧模块身份及页面工厂。
- Controller 的设备连接生命周期依赖收敛：[设计](specs/2026-10-23-device-connection-lifecycle-design.md)与
  [实施计划](plans/2026-10-23-device-connection-lifecycle.md)已完成代码实施与独立审阅；
  无线配对历史准入与 ADB 重启通过生命周期接口接入，保留现有行为和数据兼容。阶段验证及限制见实施计划。
- Controller 的 APK 文件选择依赖收敛：[设计](specs/2026-10-23-controller-apk-picker-design.md)与
  [实施计划](plans/2026-10-23-controller-apk-picker.md)已完成代码实施与独立审阅；
  选择接口与 Qt 适配器已接入 Controller 和主窗口。阶段验证、既有字体测试失败及人工边界见实施计划。
- 设备上下文独立化：[设计](specs/2026-10-22-device-context-design.md)与
  [实施计划](plans/2026-10-22-device-context.md)已完成第一阶段代码迁移、自动回归与
  独立审阅；当前实现见架构与数据流文档，阶段验证记录及人工验收边界见实施计划。

## 保留的历史方案

`superpowers/` 中以下历史设计与计划保留原位置及当时状态，供理解实现缘由，不作为待执行任务或
当前验收要求：

- 无线配对：[设计](specs/2026-09-25-wireless-adb-pairing-design.md)、
  [交互方案](specs/2026-09-25-wireless-adb-pairing-interaction.md)、
  [实施计划](plans/2026-09-25-wireless-adb-pairing.md)。
- 页内连接：[实施计划](plans/2026-09-25-inline-device-connection.md)。

当前连接行为以 [BUSINESS_FLOW](../project-knowledge/BUSINESS_FLOW.md#2-连接设备与读取信息) 为准，
历史验证边界见归档中的[无线配对](../archive/ledgers/2026-09-25-wireless-pairing.md)和
[页内连接](../archive/ledgers/2026-09-25-inline-device-connection.md)验收记录。

### 任务中心旧方案

主窗口已采用[时间线和卡内详情](../guides/OPERATION_RESULTS.md)。下表保留早期列表、抽屉和表格的设计依据，
后续变化见[任务中心接续入口](../memory/README.md#任务中心接续入口)。

| 阶段 | 历史设计 | 实施记录 |
| --- | --- | --- |
| 单页列表 | 设计要点见实施记录 | [列表与行内展开](plans/2026-11-07-task-center-single-page.md) |
| 右侧抽屉 | [布局与导航状态](specs/2026-11-08-task-drawer-design.md) | [共用抽屉](plans/2026-11-08-task-drawer.md) |
| 抽屉交互 | [外侧点击收起](specs/2026-11-08-task-drawer-refinement-design.md) | [焦点与收起](plans/2026-11-08-task-drawer-refinement.md) |
| 结果阅读 | [完整结果与主题](specs/2026-11-08-task-drawer-direct-results-design.md) | [正文与操作区](plans/2026-11-08-task-drawer-direct-results.md) |
| 任务表格 | [当前任务与持续会话](specs/2026-11-08-task-inspector-session-state-design.md) | [表格与运行图标](plans/2026-11-08-task-inspector-session-state.md) |
| 操作反馈 | [成功时不打断操作](specs/2026-11-08-task-feedback-quiet-success-design.md) | [失败时展示侧栏](plans/2026-11-08-task-feedback-quiet-success.md) |
