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

## 补充验证

- [首次构建](https://github.com/BlackHu-art/ADBLab/actions/runs/50290741837)的 Windows
  Pyright 报 24 项缺少 PyObjC 框架。仅指定 Windows 目标仍能访问本机已安装的 macOS 包。
  已在窗口材质、镜像工具栏、窗口跟随与采集后端按平台隔离原生导入，保留 PyInstaller 静态收集。
- 在隔离上述框架的临时环境中复现 24 个导入错误。修正后 Windows 目标全项目检查及 macOS
  变更文件检查均为零错误，Cocoa 相关测试 36 项及打包自检 50 项通过。此次构建未生成版本标签。
- [第二次构建](https://github.com/BlackHu-art/ADBLab/actions/runs/50291493758)通过 Windows 静态检查及
  Linux、macOS 两种架构的打包。Windows 非 UI 测试有 2 项失败，发布步骤跳过。
  本机分别模拟缺少 `AF_UNIX` 及不接受负时间戳的环境，复现并修正两项问题。触控测试为
  模拟的 macOS 连接补齐并校验地址族，日志分卷从 UTC 时刻转为本地时间，避免回探到纪元之前。
  两个测试文件合计 59 项通过，未跳过用例或更改发布条件。
- [第三次构建](https://github.com/BlackHu-art/ADBLab/actions/runs/50292890539)的 Windows 非 UI 测试
  仅剩 iOS 触控重连用例失败。在较快点按间隔下复现，提示隐藏后下一帧才调整窗口，触发
  Resize 取消首个 WDA 点按。改为重连前同步恢复画幅。快速重现脚本连续 3 次通过，保留已有
  手势与取消断言。Cocoa 预览与几何测试 51 项通过，另 1 项横屏键盘焦点超时，单独复测
  通过。离屏重连及横屏焦点 3 项通过。未连接真机。
- [第四次构建](https://github.com/BlackHu-art/ADBLab/actions/runs/50294194647)通过 Windows
  非 UI 测试（4,570 项通过、90 项跳过）、打包及基础安装检查。普通用户升级验证下载固定的
  v3.3.2 ZIP 时返回 404。按[升级验证要求](../../guides/BUILD_AND_RUN.md)同步测试封装、来源
  与严格断言至官方 v3.3.4 Windows x64 ZIP。本机核对标签、资产 ID、大小、SHA-256，实际解压、
  暂存并验证清单共 2,025 个文件。关联测试 179 项通过、1 项跳过。未修改工作流或发布权限，
  未在本机执行 Windows 程序。普通用户升级与正式发布结果以修正后的 Actions 为准。
