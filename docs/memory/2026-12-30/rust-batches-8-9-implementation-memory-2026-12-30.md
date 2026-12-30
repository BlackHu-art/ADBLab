# 第八阶段批次 8–9 · 性能数据、预览与桌面交互

2026-12-30 · `rust-dev`。基线 `c599cbd4`，应用仍为 3.3.6。完整对比见[验收记录](../../reviews/2026-12-30-rust-stage-8-batches-8-9-acceptance.md)，
职责见 [ADR 0012](../../architecture/adr/0012-native-metrics-and-report.md)。保留[批次 8–9 提案](../../reviews/2026-12-30-rust-stage-8-batches-8-9.md)的原始测量。

## 接续要点

- 用项目解释器执行 `python scripts/build_native.py --build --install --verify`。本机 Mac arm64 已装 API 11，
  构建标识 `247893c28bd2`。旧 API 10 用于隔离对照，不能混用。没有升版、升级生产依赖或改动用户已有 CI 草稿。
- 两个 P0 来自大文档恢复与重复关闭后的进程占用。[日志窗口](../../../gui/features/logcat/window.py)只在符合条件时分窗。
  Rust 保留显示批次的记录引用，搜索和筛选使用当前有效记录，复制读显示时的原文。不要以视口内容替代全量导出。
  同机恢复 5 万行的最长间隔 P95 为 28.00 → 10.41 毫秒。第 16 轮关闭物理占用 668.5 → 141.4 MiB。
  辅助阅读、自动换行和其他系统的长期内存仍待实测。
- [文件预览](../../../gui/features/file_explorer/view.py)双击进入，右键操作。先核对原始记录、设备、目录和列表代次。
  文本分片完成才可保存。PDF 由后台按页读取，Office 只展示有界的本地内容。截断提示和段内换行也计入上限。
  [截图动作](../../../gui/features/media/command_bar.py)借用原工具，在右侧单列展示。关闭、切换和录屏结束仍走原准入链。
- [应用图标](../../../gui/features/app_manager/icons.py)给输入留出机会，合并快速滚动后的请求。即时跳转和 End 明显改善。
  首屏和延迟 60 毫秒再拖动没有普遍改善。不要以额外取消在途读取或清空缓存换取成绩。
- [曲线服务](../../../services/perf_chart_data.py)和[工作簿适配器](../../../mobileperf/android/excel_stream.py)按块交付 CSV。
  Rust 计算记录、时间、样本、降采样、工作表和图表数据。没有逐记录 Python 续算或整表回读。
  首版 XML 中间文件有长尾，最终由模板字节位置直接合入 ZIP。验证不要只看是否生成文件，
  应同时看[工作簿回归](../../../tests/test_mobileperf_output_integrity.py)、独立报告进程与读回摘要。

## 验证边界

Rust 46 项、性能及原生接口 457 项通过。文件、日志、应用、截图和原生窗口按功能分组复验。
三系统静态检查和四目标 Rust 检查均通过。已在 macOS arm64 验证本地 wheel、源码自检与 Cocoa。
跨平台打包、实际 Windows 与 Ubuntu 桌面、Intel Mac、真机传输和办公软件打开尚未验证。
长单行编辑、Android 长行间隔和个别报告样本的等待保留在验收表。后续优先在目标系统复验这些边界。
