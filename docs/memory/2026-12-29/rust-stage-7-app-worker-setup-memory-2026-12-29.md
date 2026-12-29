# 应用读取线程准备失败

基线 `ac8c93dd`。注入构造异常后，原来的列表和文字可能保持忙碌，图标定时器抛异常或重复派发。
尚无线程对象时不会进入启动检查，不能等待 `finished`。

- [页面](../../../gui/features/app_manager/page.py)统一创建三个只读任务，仅记录操作和异常类型。
  [列表与文字](../../../gui/features/app_manager/views.py)走原失败结算和刷新入口。
  [图标](../../../gui/features/app_manager/icons.py)只将当前可见失败记入本轮错误，预读失败仍可进屏重试。
  已创建的线程继续使用原有启动和清理边界。详见[应用管理](../../project-knowledge/BUSINESS_FLOW.md#3-应用管理与安装批次)。
- [激活与重试](../../../tests/test_app_manager_activation.py)先复现三个构造失败，再与启动失败一同通过。
  激活、名称、图标、建行、用户切换共 114 项。底层替身缺少新工厂，两个查询回归失败，
  [补充真实工厂绑定](../../../tests/test_model_apps.py)后两项通过，另 30 项此前通过。未降低参数和次数断言。
  Ruff、中文注释、生产文件 Pyright、文档检查通过。使用合成设备，未在 Windows 重现真实资源耗尽。
