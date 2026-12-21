# 实时日志查找与缓存行数 · 2026-12-21

## 变更与决策

- 在 150 行合成日志上复现了关键词误用显示筛选的问题。输入命中词后只剩一行，零命中时正文为空。
  `gui/features/logcat/search.py` 负责 Android 和 iOS 页内查找、计数、定位和可见区域高亮。
  `stream.py` 只按应用或进程及等级限定显示范围，导出仍按点击时的关键词保存命中行。
  详见[实时日志的保存与设备操作](../../guides/LOG_EXPORT.md)。
- `core/settings/schema.py` 单独保存 `logcat_max_lines`，默认和最低均为 8,000 行。
  `gui/pages/fluent_pages.py` 在输出字号同一行提供五档选择。`gui/workspace_builder.py`
  将变更送到各设备会话。调小上限按记录身份淘汰，保留仍存在的阅读位置及命中，避免重建后跳回第一处。
  性能采集的 `log_max_lines` 独立生效。见[数据流](../../project-knowledge/DATA_FLOW.md)。

## 实际验证

- macOS Cocoa 下实时日志、导出、设置及翻译相关测试 311 项通过。另用隔离配置在主窗口验证两个模拟设备
  会话及新开的第三个会话都能使用 50,000 行并切回 8,000 行。使用合成数据复测零命中、跨批次跳转、
  横向滚动、窄窗口以及 9,010 行降至 8,000 行后阅读位置保持。
- Ruff、Pyright、中文注释、源码文本、文档链接与 frontmatter、打包自检及差异空白检查通过。
  未实测 Windows 或真机，未重新打包。后续可在 Windows 高 DPI 环境用长时间采集复查最大档内存占用。
