# ADR 0011 · 每会话日志缓存和任务正文查找

状态为已采纳，2026-12-30，适用于 rust-dev 第八阶段批次 6–7。延续 [ADR 0010](0010-required-native-compute.md) 的必需原生依赖和设备所有权约束，调整计算状态的归属及 API 版本。

## 背景

旧接口可以返回未覆盖行，Python 还需要保存完整记录、补做计数和正文查找。相邻的特殊字符块甚至会迫使阅读器同步扫描余下全文。两种搜索的大小写规则不同，直接合并算法会改变用户能找到的内容。

## 决策

- 调整为原生 API 10。以 `android_batch`、`android_levels`、`LogStore`、`LogSnapshot`、`ResultQuery` 和 `result_selection` 取代旧的 `threadtime_headers`、`log_counts`、`log_prefix` 和 `result_find`。分批切换后不再返回需要 Python 重新计算的哨兵值。
- 每个日志页独占一个有界可变缓存。只有页面能提交历史、筛选和索引变化。单调 ID 用于恢复阅读位置，文本或 PID 相同不能代替身份。写文件线程只读导出时选中的原文引用。清空、淘汰和切页均不能篡改已经提交的导出。
- 采集线程根据 Python 取得的设备、用户和代次快照投递。Rust 只根据输入筛选 Android 记录。iOS 的控制行及进程归属继续由独立采集器判断。投递配额、首条确认、回执、停止和资源释放沿用现有所有者。
- 两种搜索共用原文位置转换，分别实现日志 `casefold` 与任务正文的字面 `re.IGNORECASE` 语义。普通文本借用 UTF-8，无法无损传递的文本使用 UTF-32LE 码点。任务查找按块携带前缀，不持有整篇正文。Qt 负责主动让出事件循环与取消旧请求。
- 本次沿用同版 Python 3.11 生成的固定字符表和现有 Rust 依赖。新旧 wheel 不能混用，切换到旧版本须同时恢复对应的解释器扩展。

## 验证

[实施验收](../../reviews/2026-12-30-rust-stage-8-batches-6-7-acceptance.md)记录平台、性能与体积。执行入口见[构建指南](../../guides/BUILD_AND_RUN.md#rust-计算扩展)和[测试指南](../../guides/TESTING_GUIDE.md)。
