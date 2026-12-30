# Windows 应用管理选设备时的原生样式生命周期

2026-12-30，`rust-dev`，基线 `2550d08b`。用户提供的 Windows 现场堆栈和独立进程对照定位到
双视图初始化，覆盖先进入页面再选设备和先选设备再进入。故障模块、相邻控件观察与未验范围见
[风险记录](../../project-knowledge/RISKS_AND_DEBT.md#windows-应用管理退出)。

## 复现与修复

- macOS arm64、Python 3.11.18、PySide6 与 Shiboken 6.9.1、Fluent 1.11.3。
  离屏给真实 TreeView 和 TreeWidget 安装独立、无父对象的 Qt Windows 样式。取 `view.style()`
  时返回 QSS 代理并观察到原样式销毁。旧代码在受控子进程中于 `material.py:42` 收到 SIGSEGV，
  返回码为 -11，父进程保留堆栈。这里使用 macOS 版 Qt 提供的 Windows 控件风格，未运行 Windows DLL。
- 只绕开查询时，销毁宿主未观察到独立样式的销毁信号。最终在
  [AppManagerMaterial](../../../gui/features/app_manager/material.py)中将新建样式绑定到各自的视图，
  非 Windows 平台仅查询共享样式。所有权和插件缺失策略见[界面实现](../../project-knowledge/UI_IMPLEMENTATION.md#应用列表的原生样式)。
  未改动第三方库、全局样式、设备命令、Rust 接口或版本。

## 验证

- [材质回归](../../../tests/test_app_manager_material.py)中宿主底色与选择、末行空白、释放前停止更新
  三个节点共 9 项，macOS 离屏与 Cocoa 125% 缩放分别通过 9 项。另在独立进程中将应用与列表
  都设为 Qt Windows 风格，走新建独立样式的分支，同组 9 项通过。后两组强制 Python 后端。
- 新增 `test_app_list_native_style_lifetime_in_subprocess`，真实页面三轮创建、填充、绘制、换主题和关闭，
  检查双视图、独立样式和共享样式。额外复现独立样式替换与宿主销毁，原样式和新样式各销毁一次。
  子进程完成全部断言并返回 0。Windows 可用 `windowsvista` 时直接检查该插件创建的两个局部样式。
- 强制 Rust 的关联回归共 87 项通过，已含上述 9 项和独立进程。范围包括激活、选择、图标和名称、
  排序、切用户、回收及 Windows 启动诊断。独立进程补齐完成标志与测试分类后又单独通过。
- Cocoa 主窗口使用两个合成设备、每台三个应用，模拟命令回复，走真实选择器、读取线程和页面。
  两种进入顺序各测原生、Qt Windows 风格、插件缺失三种配置，另在 Python 后端各测一次原生配置。
  8 轮均完成异步加载、切换表格与图文、设备往返、选区恢复和会话清理。没有连接真实设备。
- Ruff、中文注释检查通过。两个修改的生产模块在 Darwin、Windows、Linux 的 Pyright 静态检查均无诊断。
  已核对现有打包入口及 QtWidgets 样式插件收集规则，未构建或验证成品。

下一步在原 Windows 环境先运行[离线子进程命令](../../guides/BUILD_AND_RUN.md#启动)，再验两种真实入口、
云母和关闭。Ubuntu 原生窗口亦待验。不要用本机 Qt Windows 风格或静态检查替代 Windows 运行结论。
