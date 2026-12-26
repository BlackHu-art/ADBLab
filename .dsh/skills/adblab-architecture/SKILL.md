---
name: adblab-architecture
description: 定位 ADBLab 的页面路由、设备选择、业务结果、资源所有权、工作线程、持久化和关闭流程。
whenToUse: 需要判断 ADBLab 中状态归谁维护，或修改共享接口、取消、迟到回调、退出与恢复行为时使用。
---

# 先追踪一次完整操作

1. 从[模块地图](../../../docs/project-knowledge/MODULE_MAP.md)找用户入口，沿信号、协调器、
   用例、模型和执行器追到返回点。确认是普通命令、批次操作、长期会话还是已经结束的记录。
   只在[调用链](../../../docs/project-knowledge/BUSINESS_FLOW.md)实际经过的层修改。
2. 当前功能页位于 `gui/features/`，工作区与任务页位于 `gui/pages/`。旧导出可能与现行模块
   指向同一对象。修改前核对导入、信号连接、动态注册和已有替换点。
3. 设备选择查 [DeviceContext](../../../services/devices/device_context.py) 与设备目录。
   区分当前勾选、页面会话和提交时冻结的目标。切页、断线、重连不能把旧任务改发到新设备。
   [会话登记](../../../gui/features/base.py)按功能、设备和代次识别实例，旧回调不能更新新实例。
4. [业务操作](../../../services/tasks/operations.py)负责操作状态，
   [通用结果](../../../services/tasks/action_results.py)按请求与目标归并，
   [资源监督](../../../core/tasks/supervision.py)负责停止与残留。分别核实业务结果和释放结果。
   服务与基础设施保持已有依赖方向，Qt 适配留在明确的 Qt 模块。
5. 对异步任务核实拒绝、超时、失败、取消、重复启动、迟到回调和关闭。
   页面异步释放时等待 `dispose_ready`。沿[关闭流程](../../../gui/close_controller.py)确认
   停止准入、资源登记、原生退出、最后落盘和残留报告。时间预算耗尽不能视为已释放。

接口或数据变化时对照[架构](../../../docs/project-knowledge/ARCHITECTURE.md)和
[数据流](../../../docs/project-knowledge/DATA_FLOW.md)，检查旧数据、失败恢复及关闭时写入。
