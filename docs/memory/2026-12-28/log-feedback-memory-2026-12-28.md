# 实时日志的保存与设备操作反馈

## 原因与处理

Android 报告命令已有任务中心记录，日志页没有跟踪发起的请求。文本保存缺少写入中提示，
文本与 iOS 归档成功后都只改状态栏。操作说明见[实时日志指南](../../guides/LOG_EXPORT.md#查看操作结果)
和[任务反馈规则](../../guides/OPERATION_RESULTS.md)。

- `gui/workspace_builder.py` 接入任务结果和原有文件夹打开队列。`gui/action_feedback.py`
  复用同类命令的准入判断。其他入口已有任务时给出查看进度的提示。
- `gui/features/logcat/export.py` 在提交期间按命令和设备接收首条运行状态，之后只认原请求编号。
  失败沿用任务中心提示。清理确认期间保留提示，超时恢复最新状态。
- `gui/features/logcat/stream.py` 统一文本和 iOS 归档的开始与成功反馈。重复保存替换旧回调，
  `page.py` 离开或关闭页面时收起本页成功提示，后台报告仍按原请求执行。

## 验证与边界

macOS 原生 Qt 隔离窗口，用合成设备和临时文件验证。直接回归见
`tests/test_log_export_ui.py` 和 `tests/test_action_feedback.py` 的两条 `test_logcat_` 用例。
结合主窗口路由、采集启停、导出线程回收、筛选、窄窗口、多语言及任务中心反馈，共 71 条不同用例通过。
Ruff、生产改动的 Pyright 和中文注释检查通过。未连接真机，未在 Windows 运行。
跨平台复核可连续保存到两个目录，点击最新提示核对位置，再在提取期间切换设备检查任务归属。
