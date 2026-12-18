# ADBLab v3.3.5 发布准备 · 2026-12-18

- `main@c855003e` 已合入 `ui-design@38e75a7b`，文件树相同。GitHub 依赖图更新后，
  Dependabot 从 231 项开放告警降至 0 项。已有 v3.3.4 标签阻止了重复发布。
- 在 `utils/app_metadata.py` 将补丁版本提升到 3.3.5，新增[版本说明](../../../.github/release-notes/v3.3.5.md)。
  按[构建指南](../../guides/BUILD_AND_RUN.md#提交版本规则)由 main 的 Build 工作流生成标签及五个附件。
- 修正文件传输兼容模块中的过期类型导入，明确卡片布局和材质引用、usbmuxd 地址、WDA 文件锁与
  scrcpy 伪终端的平台边界。打包契约补入图标目录与 HID 助手，ADB 和 MobilePerf 预算测试
  使用固定测试时钟，保留精确断言。未调整 CI 或发布权限。
- 推送前，Windows 目标 Pyright、Ruff、源码打包自检通过。发布相关回归和两项计时用例合计
  134 项通过、1 项跳过。macOS 本机 Pyright 对 Windows 专用接口仍报告 43 项错误。
  Cocoa 全量测试在应用列表用例退出时发生段错误。拆分的非 UI 测试有 29 项失败，
  包含模拟 Windows 及 Linux 工具行为的用例，部分已单独复测。未完成全量验收。
  该记录只描述提交前状态，实际发布需核对 [Actions](https://github.com/BlackHu-art/ADBLab/actions)
  和 [Release](https://github.com/BlackHu-art/ADBLab/releases/tag/v3.3.5)。
