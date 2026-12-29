# 实时日志采集、筛选和导出定向复验

只复验[单按钮采集和筛选导出](../../../tests/test_log_export_ui.py)中的
`test_one_capture_button_and_filtered_export`。原[离线全量记录](rust-stage-7-offline-gate-memory-2026-12-30.md)
和[任务准入复验](rust-stage-7-fixture-recheck-memory-2026-12-30.md)保持不变。

- 在 `b0cc17e0` 重现入页超时。合成进程送出了两行，回调收到两行，但 `first_record` 为空，
  页面仍在等待首条有效记录，入页数为 0，尚未发起保存。
- [采集线程](../../../gui/features/logcat/worker.py)按 Android 日志行头确认首条记录。
  [页面](../../../gui/features/logcat/stream.py)确认前会忽略无法判定来源的前缀。
  仅给首条未命中的样本加上 `threadtime` 行头，下一行仍是无行头续行 `visible`。
  保留真实批次、筛选、停止与保存路径。语法树核对该用例 10 条断言不变。
- 在 macOS arm64、Qt offscreen、独立临时目录运行
  `python -B -m pytest -q tests/test_log_export_ui.py::test_one_capture_button_and_filtered_export`。
  记录回调和撤掉记录器各通过一次，计为 1 个用例。修复后 `first_record=0`，两条入页，仅续行命中。
  取消保存没有创建导出任务或文件。实际保存的 `filtered.txt` 两次按字节核对都是 UTF-8 的 `visible`，
  共 7 字节，无尾换行。测试夹具退出时另存临时 `settings.json`。
- 合成进程退出码为 0，标准输出关闭。任务、进程登记及辅助线程均为 0，采集和导出引用均已释放。
  Ruff、注释及差异空白检查通过。生产代码未变，未连接设备，未重跑全量。
  原失败中其余 26 项原生窗口和启动图继续待验。
