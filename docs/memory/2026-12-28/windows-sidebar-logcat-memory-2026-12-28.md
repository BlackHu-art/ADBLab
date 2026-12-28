# Windows 侧栏、日志停止与采集重试

基于 `ui-design` 的合并提交 `28438fca`。本轮验证使用隔离的代码副本和模拟任务。

- `gui/widgets/navigation_width.py` 在 Windows 保持外框不动，正文只提交最终布局，
  过渡时在窗口内部裁切临时画面。其他平台保留原有边界策略。见[主窗口组合](../../project-knowledge/UI_IMPLEMENTATION.md#1-主窗口与页面组合)。
- `gui/features/logcat/` 只在同一任务明确停止失败且采集尚未终止时开放重试。
  宽窗内省去同一布局下的重复测量，跨断点仍在绘制前换行。见[日志操作](../../guides/LOG_EXPORT.md)。
- `mobileperf/android/startup.py` 和 `services/performance/results.py` 共同识别独占重试目录，
  排除启动前已有的编号目录。见[性能运行元数据](../../project-knowledge/DATA_FLOW.md#性能运行元数据)。

## 验证与限制

在 macOS 的 Qt 实窗中模拟 Windows 平台决策，宽 900 的普通窗口左侧留有余量。
每个方向采七个动画位置，一次往返触发的主窗尺寸事件从 11 次降到 0 次，正文每方向调整一次。
100%、125%、150%、200% 下正文参照色块相对左边缘的位置和右侧底色均稳定。
离屏日志页从 1100 连续缩至 800 像素，命令栏重排从 300 次降至 19 次。

关联 pytest 按最终节点去重 485 项通过，5 项需 Windows 原生窗口。两项 Cocoa 悬停用例在组合运行时
等待鼠标进入超时，单独复验及所在文件 44 项复验均通过。修改文件的 Ruff、中文注释及 Windows、Darwin 目标 Pyright 通过。
未操作真机。仍需在 Windows 原生环境复核普通窗、贴边与最大化时的云母合成和连续开合。
