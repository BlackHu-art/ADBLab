# Windows 主窗口与浅色主题调整 · 2026-12-20

## 本次决定

- `ui-design` 更新至 `d501ed11` 后做多方代码评审。用户要求以 macOS 为准处理 Windows
  标题栏、侧栏、边框、卡片和按钮差异，同时减轻浅色主题的刺眼感。
- `gui/main_frame.py` 与 `gui/styles/material.py` 区分窗口原生材质和正文是否透明。
  主窗只让标题栏和导航透出系统材质，正文固定实色。独立下拉菜单和投屏工具窗保留各自的判断。
  Windows 11 边框随主题更新，最大化时标题栏按键贴顶，避免右上角出现点击空隙。
- `gui/styles/theme.py`、`gui/styles/fluent.py` 调整浅色层次和普通控件底色。
  首页和设置页浅色背景图以 20% 不透明度显示，保留深色原有强度及用户图片。
  具体规则见[材质与颜色](../../project-knowledge/UI_IMPLEMENTATION.md#材质与颜色)。

## 更新评审

- [实时日志保存](../../guides/LOG_EXPORT.md#保存筛选结果)在选路径前冻结匹配行，空结果不覆盖已有文件。
  `services/devices/ios_apps.py` 在查询前台应用时统一设备标识的格式。
- `gui/device_context_coordinator.py` 与 `gui/pages/workspace_features.py` 合并切换日志目标时的
  中间通知，避免旧设备提前收到新请求。空态按实际可选设备决定按钮。
- 更新确认框集中至 `gui/dialogs/fluent_dialog.py`。macOS 无边框窗口创建前检查 Cocoa，
  避免离屏测试把模拟句柄交给原生库。布局探针隔离设备事务，导航探针关闭前等待工作区释放。

## 验证状态

- 暂停前部分日志、iOS、工作区、导航和平台保护用例通过。最后一组 macOS 主窗布局用例已有失败，
  中断前后进程以 139 退出，当时正在构造短屏设备页测试的窗口，原因未定。已同步部分过期的
  卡片数量、截图成功反馈及页面采色预期，尚未复验。
- 用户随后要求暂停测试。新的主题、标题栏和材质改动只做了代码核对，未启动应用或运行这些用例。
  恢复验证时先隔离 `tests/test_main_window_layout.py` 的短屏与导航重排场景，再按
  [测试指南](../../guides/TESTING_GUIDE.md)复核主题和控件。Windows 仍需实窗检查
  深浅切换、云母开关、不同壁纸、缩放和最大化点击。本轮未重新打包。
