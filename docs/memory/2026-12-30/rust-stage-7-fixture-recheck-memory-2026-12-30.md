# 第七阶段任务准入和控制器退出定向复验

[原全量验收](rust-stage-7-offline-gate-memory-2026-12-30.md)的生产代码冻结在 `2da91643`。
追加检查从 `83eb067a` 开始，只改 5 个测试文件中的替身。原 11,565 项结果和证据保留。

## 契约核对

- [操作反馈](../../../gui/action_feedback.py)按命令键在结果库查找运行中的请求。批量取消、录屏、截图和
  Monkey 测试用简化对象承载分发方法，却缺少 `pending_request`。为这四处绑定生产方法，
  由各自的真实 `ActionResults` 决定是否准入。没有写死查询结果或跳过忙碌分支。
- [控制器](../../../controllers/_base.py)关闭时遍历初始接线保存的句柄。
  未初始化的 Mock 会按属性名生成不可迭代的对象。测试用生产接线方法生成连接集合，
  按原路径执行模型清理、进程停止和执行器退出。另用[已有原生信号用例](../../../tests/test_controller_model_wiring.py)
  检查模型替换、关闭异常及仅断开自有连接。

## 结果

以原全量记录的节点标识选出两版都失败的 33 项，用仓库 `.venv` 的
`python -B -m pytest -q --tb=short` 在不同解释器里执行。临时用户目录、模拟命令和设备，
禁止真实设备及外部服务访问。核对节点清单、执行与清理事件和进程退出码。

| 测试文件 | 修复前失败 | 修复后通过 | Qt 平台 |
| --- | ---: | ---: | --- |
| [批量取消](../../../tests/test_task_batch_cancellation.py) | 17 | 17 | Cocoa |
| [录屏](../../../tests/test_recording_action_admission.py) | 10 | 10 | offscreen |
| [截图](../../../tests/test_screenshot_action_admission.py) | 4 | 4 | offscreen |
| [Monkey](../../../tests/test_monkey_preparation.py) | 1 | 1 | offscreen |
| [控制器退出](../../../tests/test_model_ci_controller.py) | 1 | 1 | offscreen |

另跑真实 Qt 连接释放用例 1 项通过。独立进程从以上 34 项中取 7 项记录调用，均通过，不重复计数。
真实准入查询返回空闲 8 次、已有请求 5 次。任务中心取消路由执行 2 次，包含安装批次取消。
原生信号用例中 8 个连接完成解绑。按语法树核对修改前后 5 个文件的 327 条 `assert` 和
94 处 `assert_*` 调用，数量、顺序和表达式一致。Ruff 和差异空白检查通过。
额外把注释检查扩展到这些测试文件时，`test_model_ci_controller.py` 缺少模块说明的旧提示前后一致。

没有重跑全量。原 60 项失败中另外 27 项和 188 项条件跳过未复测，仍以原记录为准。
本次没有变更业务行为、生产代码或测试断言，未验证 Windows、Linux 或真机。
