# 六款主题色与静态 A 图标 · 2026-12-17

## 本次变化

- 设置页个性化沿用原有卡片。用六个无框折带 A 取代颜色选择器，名称和圆点指示当前选择。
  `gui/widgets/theme_presets.py` 复用设置页的字体、可用宽度和单选逻辑。保留明暗模式入口。
- `utils/app_icon.py` 统一从既有 `accent_color` 匹配六款高清图片，兼容旧版自定义色。
  `main.py` 和 `gui/main_frame.py` 同步应用、主窗图标和运行中的 Dock 图标。
- `gui/startup_process.py` 为启动子进程传入预设色，本地降级也使用同一款。
  `gui/widgets/startup_splash.py` 去掉液体遮罩和动画，主窗绘制后下一轮交接。
  `scripts/packaging_manifest.py` 包含其余五款，安装文件图标使用原色 A。
  详见[外观和图标](../../project-knowledge/UI_IMPLEMENTATION.md#2-材质主题强调色与字体)、
  [启动流程](../../project-knowledge/ARCHITECTURE.md#启动与组合根)。

## 验证与边界

- macOS Cocoa 运行设置、图标、启动窗、显示进程及主窗联动相关 pytest，覆盖旧色、重置、
  窄窗、首绘、取消、异常回退和多档 DPR。主窗点选薄荷青和鸢尾紫后，AppKit 读回对应的 Dock 图标。
- 源码 packaging 自检、翻译、Ruff、中文注释与 Windows 目标的修改模块 Pyright 检查通过。
  macOS 下项目内模块通过，单独扩展到入口时，`main.py` 的两处原有 Windows `ctypes.windll`
  仍有平台类型提示。
- 没有重打安装包或在 Windows 实机验收。下次构建时可核对安装后启动图标、任务栏与固定快捷方式。
  运行时切换不会改写安装文件。
