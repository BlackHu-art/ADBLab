# 第七阶段文件目标与队列

2026-12-29，`rust-dev`。接续 `b08ea7dd` 的[目录切换](rust-stage-7-directory-views-memory-2026-12-29.md)。
[业务流程](../../project-knowledge/BUSINESS_FLOW.md#6-文件浏览与传输)记录当前规则。

## 复现和处理

- 在 macOS 注入 `ntpath`，原粘贴把 Android 的 `plain.txt` 与 `dir\plain.txt` 交给同一个目标。
  [操作控制器](../../../gui/features/file_explorer/ops.py)和[列表](../../../gui/features/file_explorer/list.py)
  分离远端与宿主规则，先复核整批目标。文件选择框嵌套事件循环期间切换设备、权限或路径不能误提交。
- [传输队列](../../../gui/features/file_explorer/transfers.py)按需建线程。独立复核复现工厂内停止、
  同目录第二批上传漏刷新、搜索或 129 行目录排序后写入未刷新。分开行修订与目录代次，
  写入按原上下文统计，保留各项终态。原 100 项串行断言同时检查活动线程和每一步剩余队列。
- [预览](../../../gui/features/file_explorer/view.py)和 Root 下载共用清理启动检查。未派发的复制不会发出
  删除命令。复制已派发后，后续任务创建失败也要按原路径清理。设备离线或清理无法启动仍可能残留，
  不把释放登记当成设备清理成功。

## 验证

macOS arm64，Qt 6.9.1 离屏，Windows 控件样式。对比 `1bdc6e6c` 与本批的真实 Qt 页面，
拦截设备和进程入口，固定首项，复制 2,048 个名称后取消选择。ABBA 进程顺序，每组预热一次，
两轮各取 10 次。以下为主线程耗时中位数及括号内 P95，单位毫秒。

| 项目 | 之前 | 当前 |
| --- | ---: | ---: |
| 入队 | 33.57 (39.29) | 2.06 (10.04) |
| 取消排队项 | 11.07 (11.41) | 0.87 (0.92) |
| 含活动项的模拟终态 | 11.45 (11.78) | 1.28 (8.98) |

入队构造的线程对象从 2,048 个降为 1 个。8 项的小批入队从 0.245 降至 0.167 毫秒。
只测 GUI 调度，不包含实际复制、启动系统线程或 USB 传输。
[变更](../../../tests/test_file_explorer_mutations.py)、[传输](../../../tests/test_file_explorer_transfers.py)、
[预览](../../../tests/test_file_explorer_preview.py)及相关菜单、排序与设备切换共 138 项通过。
另在 21 项关联场景将 RuntimeWarning 视为错误，复核 57 条第三方弃用提示。Ruff、注释语言、
所改生产文件 Pyright 通过。Windows 原生窗口和设备文件系统未验证。下一步处理目录与应用任务启动失败。
