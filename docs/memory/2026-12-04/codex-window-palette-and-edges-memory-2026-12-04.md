# Codex 窗口配色与圆角 — 2026-12-04

- 参照本机 Codex 客户端，主窗口浅色正文使用 `#FFFFFF`，深色正文使用 `#181818`。macOS 标题栏和侧栏使用同色的半透明衬底。配色入口在 `gui/styles/theme.py`，材质约定见[材质与颜色](../../project-knowledge/UI_IMPLEMENTATION.md#材质与颜色)。
- `gui/macos_window_material.py` 将原生窗口外观与应用主题同步，避免浅色主题在深色系统上出现黑边。外轮廓由 AppKit 绘制，`gui/widgets/workspace_edge.py` 统一绘制正文左上圆角和半个逻辑像素的内分界线。
- 已在 macOS 实窗核对深浅主题下的外框、正文圆角及滚动后的边缘，并用自选背景图复验。窗口材质及正文绘制的直接测试通过。Windows 原生窗口本轮未实测。
