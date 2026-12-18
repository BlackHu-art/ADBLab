# 桌面端未提交改动核对 · 2026-12-18

- 对照 `ui-design` 的 `80dcc5e4`，侧栏显隐和实时日志已入库，去掉主题开关的
  `gui/widgets/navigation_theme.py` 和对应测试仍在工作区。两平台共用该控件，展开时保留
  图标和目标主题文字，收起时只显示图标。旧版 Windows 安装包仍需重新构建才能包含更改。
- 同步整理页面留白、连接区展开、GUI 中断退出、程序坞图标和五项依赖约束。
  `.gitignore` 忽略 Finder 的 `.DS_Store`。交互和构建分别见
  [UI 实现](../../project-knowledge/UI_IMPLEMENTATION.md)与[构建指南](../../guides/BUILD_AND_RUN.md)。
- macOS Cocoa 下两组相关测试分别通过 34 项和 114 项。Ruff、中文注释、依赖一致性、
  打包自检和 Windows 目标的 Pyright 通过。macOS 下单独纳入 `main.py` 时，Pyright 在
  第 41、43 行报告 `ctypes.windll`，用 `80dcc5e4` 的入口文件也可复现。
  未跑全量或重新打包。Windows 实窗仍待验证展开侧栏和点击主题行的效果。
