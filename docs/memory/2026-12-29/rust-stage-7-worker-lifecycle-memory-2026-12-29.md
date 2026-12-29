# 第七阶段应用与目录线程

2026-12-29，`rust-dev`。接续 `1b963f21` 的[文件队列](rust-stage-7-file-queue-memory-2026-12-29.md)。
共享入口为[线程启动复核](../../../gui/adapters/thread_lifecycle.py)。当前行为见
[应用管理](../../project-knowledge/BUSINESS_FLOW.md#3-应用管理与安装批次)与
[文件浏览](../../project-knowledge/BUSINESS_FLOW.md#6-文件浏览与传输)。

- [应用操作](../../../gui/features/app_manager/batch.py)原先捕获启动异常便直接开始下一项。
  先复现发出完成通知但仍无法通过非阻塞等待的情形，改由通过退出检查的回收入口继续批次。
  同步拒绝由调用方循环推进，异步拒绝进入同一回收入口。既有批次测试改用真实登记与回收，
  继续检查每个构造参数、派发次序及只刷新一次。
- [独立详情](../../../gui/features/app_manager/details.py)覆盖快照与权限写入。只允许当前代次报告失败，
  旧代次也要释放引用。[目录](../../../gui/features/file_explorer/list.py)把等待读取与分片建表的状态分开，
  链接无结果退出后也允许再次双击。排序线程启动后抛错不能同时启动备用排序。

## 验证

macOS arm64，Python 3.11.18，Qt 6.9.1。固定模拟线程未启动，80 毫秒后应用批次登记 2 → 0，
详情由持续 loading 转为可重试，目录由禁用恢复为可操作。受控真实 QThread 首项已进入运行函数，
随后让启动入口抛异常，第一项尚未放行时同批在运行的线程数 2 → 1。

分组对照共 304 个通过节点。目录排序、填表和链接 122 个，应用激活、详情、权限、设备准入、
归档取消与选中 182 个。两处离屏失败为 macOS 无边框窗口主动要求 Cocoa，改用原生窗口
`QT_SCALE_FACTOR=1.25` 复验通过，未重复计入总数。入口见
[应用激活](../../../tests/test_app_manager_activation.py)、
[权限](../../../tests/test_app_permission_batch.py)、
[目录排序](../../../tests/test_file_explorer_ordering.py)和
[分片任务](../../../tests/test_file_explorer_population.py)。Ruff、注释语言与修改文件 Pyright 通过。

故障注入不连接设备，不证明 Windows 现场闪退根因。后续应以实际故障模块、线程和应用阶段日志核对。
