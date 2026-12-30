# 第八阶段批次 6–7 · 实时日志和任务正文

2026-12-30，`rust-dev`，基于 `53c6e4ff` 的工作区。应用版本仍为 3.3.6。见
[验收与复测](../../reviews/2026-12-30-rust-stage-8-batches-6-7-acceptance.md)和
[ADR 0011](../../architecture/adr/0011-native-log-and-result-search.md)。

- **先处理可复现的问题。** 筛选曾为屏外行同步着色。追加时末端正反向选区会跟着扩大，首批命中先滚到末尾又折返。
  [控件](../../../gui/features/logcat/form.py)、[等级色](../../../gui/features/logcat/highlighter.py)和
  [查找控制器](../../../gui/features/logcat/search.py)保留原视口、选区方向及恢复跟随的规则。
- **一页一份日志。** [原生存储](../../../native/crates/adblab-core/src/logcat/store.rs)管理单调编号、容量、筛选、计数、可见范围和只读导出快照。
  只有超过默认容量才为大队列按上限预留空间。设备归属、收发回执、任务关闭、文件句柄和 Qt 仍由 Python 负责。
  iOS 的控制行和进程判断保留独立入口。导出在打开选择框前冻结，写出时分片检查取消。
- **两种不同的匹配规则。** 日志按 `casefold` 匹配，任务正文遵循 Python 3.11 的字面 `re.IGNORECASE`。
  [任务查找](../../../services/tasks/result_search.py)使用原生查询跨块续算。
  先检查字符与 UTF-16 位置，再检查控件滚动，不能按 UTF-8 字节设置 Qt 选区。
- **环境接续。** 原生契约升级到 API 10。切分支或更换解释器后按[构建指南](../../guides/BUILD_AND_RUN.md#rust-计算扩展)
  用实际启动解释器运行 `python scripts/build_native.py --build --install --verify`。源码匹配且已有扩展时只做 `--verify`。
  不复用旧 API 9 扩展，不在应用启动时编译，不在算法失败后切到另一份实现。
- **范围和限制。** Mac arm64 上原生内核、Python 相关测试、Cocoa 代表用例和合成回放已验证。
  四架构只共享编译检查结果。Windows x64、Intel Mac、Ubuntu x64 的原生启动与交互、全部冻结交付和设备链路仍待验证。
  反复装入 5 万条后，单独的原生队列占用稳定，含 Qt 文档时进程内存仍有增长。保留对照结果，不能以页面已释放推断进程内存稳定。
  批次 8 的 CSV 和性能曲线、批次 9 的 Excel 另行实施。
