# 第八阶段批次 10–12 · 2026-12-30

[截图时长与按钮](screenshot-duration-memory-2026-12-30.md)和[本轮提案](../../reviews/2026-12-30-rust-stage-8-batches-10-12.md)
已作为 `411e8d8d` 推送到 `rust-dev`，远端回读一致。以下实现以此为基线，在本地工作区完成。
原有工作流和 CI 测试草稿保持独立。继续工作前先检查当前分支、改动和解释器，不将 API 11 的远端基线与 API 12 的本地扩展混用。

- **接续入口。** 先读[本轮验收](../../reviews/2026-12-30-rust-stage-8-batches-10-12-acceptance.md)。
  [ADR 0013](../../architecture/adr/0013-native-process-table.md)规定原生进程表解析和用户裁定的归属。
  API 12 新增 `SampleMetrics.process_rows`。切换到新版源码后，用运行项目的同一个解释器按[构建指南](../../guides/BUILD_AND_RUN.md#rust-计算扩展)重建和校验。
- **采集。** [设备适配器](../../../mobileperf/android/tools/androiddevice.py)按表头收集候选，坏行不得被忽略后推断唯一 PID。
  [CPU](../../../mobileperf/android/cpu_top.py)复用首份真实采样，不无条件重试。[旧版 UID 统计](../../../mobileperf/android/trafficstats.py)
  仅用首个完整快照建立起点。UID 表和详情查询未引入重复 Rust 实现。
- **页面。** [应用管理](../../../gui/features/app_manager/views.py)保留多行、按包同步选择。首屏因建行超时只交付部分内容时，
  等剩余可见行建好再取名称。不能将此条件下的收益推广到常规冷启动。两段合并查询不能等价取消，未采用。
  [设备行](../../../gui/panels/device_manager_view.py)按变化重设徽标样式。日志换行锚点与分窗、文件长行布局见[界面实现](../../project-knowledge/UI_IMPLEMENTATION.md)。
- **证据。** macOS arm64 原生扩展与 wheel 一致，50 项 Rust 测试和 55 项源码打包自检通过。Cocoa 设备页前后截图一致。
  独立与混合负载下的日志长尾有差异，保留两组。实际使用 LibreOffice 打开跨行小报告。多系统静态检查不等于对应宿主已启动。
- **后续。** [风险账本](../../project-knowledge/RISKS_AND_DEBT.md)列出设备、厂商格式和平台限制。未接入真机或发布，
  完整打包、正式 CI 改动与逐平台原生验证仍要单独处理。下一轮先测真实助手准备、传输、图标响应与取消，再决定是否改变请求方式。
