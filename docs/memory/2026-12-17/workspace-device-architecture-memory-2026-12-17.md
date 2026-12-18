# 工作区与设备生命周期整理 · 2026-12-17

## 范围与决定

- 保持主窗样式、交互和八个业务入口。主窗持有页面与 Qt 槽，装配、导航、设备同步和会话协调拆到
  `gui/workspace_builder.py`、`workspace_router.py`、`device_context_coordinator.py`、`session_coordinator.py`。
  启动失败注入测试改在实际装配模块替换构造器，保留逐阶段取消与对象归属检查。
- Android 与 iOS 发现独立。日志页合并缓存和可用目标，失败平台不计入在线数，也不能通过晚到请求选中。
  同名关系变化时，只调整其他设备的编号和辅助提示。设备层共用 USBMux 与开发工具定位，兼容旧导入和 worker 资源路径。
- Apple USB 发现先提交完整基础名单，再补详情，按设备限并发。统一非阻塞退出判断，避免收到 finished 后提前释放线程。
- 纯逻辑夹具不加载 iOS 扫描或背景图组件。收集期补齐 Qt 标记，新增服务依赖、命令入口文档和实际路由检查。
  参见[架构](../../project-knowledge/ARCHITECTURE.md)、[数据流](../../project-knowledge/DATA_FLOW.md)、
  [依赖地图](../../project-knowledge/DEPENDENCY_MAP.md)与[测试指南](../../guides/TESTING_GUIDE.md)。

## 验证与后续

- macOS Cocoa 环境的主窗、路由和组件回归组通过 152 项。iOS 相关组通过 183 项，分层与测试隔离组通过 16 项。
  最后复查跨平台计数、选择、会话关闭、导航与分层的 22 项通过。各组有交集，不累计计数。
- `pytest --collect-only -m 'not ui'` 收集 4,641 项，直接或间接依赖登记 Qt 夹具的节点为零。
  变更范围 Ruff、生产文件 Pyright、中文注释检查、源码打包自检通过。
- 扩展检查中，替换回原分支对应模块同样可复现 8 项失败。设备卡单行布局和连接按钮焦点各两项，
  主窗置顶时最大化状态两项，应用管理的大字体布局与预设弹窗各一项。后续单独核对 Cocoa 原生窗口和布局。
  macOS 的无边框窗口测试须使用 Cocoa，离屏平台的模拟句柄不适用于这些用例。
- 未跑全量、构建发行包、Windows 或真机验收。未提交，保留任务开始前已有的本地修改。
