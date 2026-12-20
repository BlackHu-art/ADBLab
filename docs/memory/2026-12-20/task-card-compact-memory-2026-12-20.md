# 任务卡展开区收紧 · 2026-12-20

## 变更

- `gui/widgets/task_table.py`、`gui/pages/tasks_page.py` 和 `gui/widgets/action_result_view.py`
  减少卡头和正文之间的重复留白，收紧设备结果、输出工具栏、正文和来源入口的间距。
  不改变收起状态、字体、查找和操作按钮大小。
- `gui/widgets/task_card_results.py` 按设备有无错误说明计算行高。`gui/widgets/run_results.py`
  的卡内归档摘要与参数按实际文字高度收紧，长文仍有滚动上限。独立报告保持原布局。
  见[界面实现](../../project-knowledge/UI_IMPLEMENTATION.md)。

## 实际验证

- 使用隔离配置和模拟任务在 macOS 主窗口测量。相同窗口和字号下，批量安装展开区从
  265 缩至 199 个逻辑像素，无缩略图的截图任务从 125 缩至 93，卡头始终为 61。
  另检查了缩略图、归档、确认重试、切换设备、查找、深浅主题和 Esc 收起。
- `tests/test_task_timeline.py` 新增短输出、不同设备行高和归档长短内容切换验证。
  Cocoa 关联测试 297 项通过。离屏缩放 100%、125%、150%、200% 各 5 项通过。
  Ruff、Pyright、中文注释检查通过。未使用真实设备，未实测 Windows。
  后续跨平台复测可关注大字号下的摘要换行和设备错误说明。
