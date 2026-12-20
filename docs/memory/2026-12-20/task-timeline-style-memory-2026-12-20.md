# 任务时间线视觉校准 · 2026-12-20

## 样式决定

- 用相同的三条“刷新设备”记录对照第三套原型和 macOS 实窗。保留卡内节点及时间、
  无边框和无选中蒙层。替代此前的实心选中标记，淡色提示只出现在空心节点周围。
- `gui/widgets/task_table.py` 让状态图标和文字在同一控件中排版，避免文字挤到图标上。
  对齐标题与说明，按整行调整 macOS 常用系统字号的字重，保留自选字体与字号设置。
- `gui/styles/theme.py` 提供任务卡专用配色。`gui/widgets/task_card_results.py` 和
  `gui/widgets/action_result_view.py` 让设备结果与卡片复用状态颜色和图形。
  交互见[操作反馈](../../guides/OPERATION_RESULTS.md)，布局见[界面实现](../../project-knowledge/UI_IMPLEMENTATION.md)。

## 验证与边界

- macOS Cocoa 下任务中心、任务列表、卡内阅读、主题、窗口布局与安装重试等 187 项通过。
  其中 `tests/test_task_table.py` 和 `tests/test_task_center_records_table.py` 覆盖状态图文间距、
  字重层级及卡片反馈。离屏 100%、125%、150%、200% 各 9 项通过。
- 用合成记录在 macOS 主窗口检查两种主题、悬停、展开收起、设备切换、截图预览、
  重试确认和查找。Ruff、Pyright、中文注释检查通过。未操作真实设备，未验证 Windows 实窗。
  后续在 Windows 实测时可对照小字号和高缩放下的图文间距。
