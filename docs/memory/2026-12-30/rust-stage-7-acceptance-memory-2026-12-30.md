# Rust 第七阶段验收与复验入口

本轮从 `rust-dev` 的 `78e1d689` 开始，最后一个代码提交是 `9bd6cbc4`。本记录覆盖这之间的
41 个本地提交。没有合并、推送第七阶段或制作发布包。[三路评审](../../reviews/2026-12-29-rust-stage-7.md)
记录实施前的取舍，[三版本基准](../2026-12-29/rust-stage-7-review-memory-2026-12-29.md#计时口径)
分别测了引入 Rust 前的 Python 和第六阶段的两种后端。

## 实施结果

- 稳定性优先。[路径栏与操作目标](../2026-12-29/rust-stage-7-review-memory-2026-12-29.md#路径修复)、
  [上传下载及变更队列](../2026-12-29/rust-stage-7-file-queue-memory-2026-12-29.md)和
  [线程启动与退出](../2026-12-29/rust-stage-7-worker-lifecycle-memory-2026-12-29.md)
  在提交命令前复核会话、目录和目标。[进程采样](../2026-12-29/rust-stage-7-process-sampling-memory-2026-12-29.md)
  拒绝不确定的进程归属。另有[结果窗口退出修复](rust-stage-7-result-exit-memory-2026-12-30.md)。
- [应用列表](../../project-knowledge/BUSINESS_FLOW.md#3-应用管理与安装批次)继续由 Qt 调度名称和图标。
  [详情进度](rust-stage-7-app-detail-progress-memory-2026-12-30.md)以本轮成功返回的名称详情计数，
  图标按需取。修复了[快速退格漏行](rust-stage-7-app-filter-memory-2026-12-30.md)和
  [重连后不再补名称](rust-stage-7-app-reconnect-memory-2026-12-30.md)。
- 使用[原生计算接口第 8 版](../../project-knowledge/ARCHITECTURE.md#可选原生计算边界)。
  Rust 处理长时曲线、目录解析和大小列、日志计数、正文查找与工作簿写出中的计算。
  排序保留 Qt 区域规则，输入映射不确定时按对应契约交回 Python。
  自动模式遇旧 API 7 使用 Python，强制 Rust 时明确报错。切换分支后可按
  [构建指南](../../guides/BUILD_AND_RUN.md#可选-rust-计算扩展)用相同解释器重建。

## 分项实测

macOS arm64、Python 3.11.18、Qt 6.9.1，合成设备响应或本地样本。每行采用该项变更的配对基线，
时间为中位数，单位毫秒。各行输入和起止点不同，不能将比例相乘或推算真机速度。

| 用户动作和测量条件 | 原先 | 修改后 | 数据与限制 |
| --- | ---: | ---: | --- |
| 500 个应用，首个名称 / 当屏图标全部绘制 | 160.70 / 273.38 | 121.22 / 233.04 | [冷启动，首屏 9 行](../2026-12-29/rust-stage-7-app-first-screen-memory-2026-12-29.md) |
| 空闲预取完成后翻一屏 / 跳到未缓存位置 | 215.66 / 216.41 | 7.47 / 181.99 | [停留 260 毫秒，邻屏 30 次、远跳 10 次](../2026-12-29/rust-stage-7-app-icons-memory-2026-12-29.md) |
| 后台刚开始补名称就翻一屏 | 223.45 | 169.24 | [480 项乱序清单](rust-stage-7-adjacent-names-memory-2026-12-30.md) |
| 单次拖动，松开滚动条至当屏图标画完 | 186.19 | 125.42 | [500 项，实际 Qt 滚动条](rust-stage-7-app-handle-memory-2026-12-30.md) |
| 从 5 万项回到 24 项，首帧 | 161.20 | 54.82 | [Qt 列表回收](../2026-12-29/rust-stage-7-directory-views-memory-2026-12-29.md#对照) |
| 24 项切换到可操作，客户端空闲 / 等锁 40 毫秒 | 14.94 / 59.08 | 10.28 / 10.33 | [Cocoa，模拟本机协议帧，无手机扫描](rust-stage-7-directory-client-memory-2026-12-30.md) |
| 5 万项由大小排序切至名称 | 360.87 | 201.53 | [混合文件名，含恢复选区](rust-stage-7-directory-name-order-memory-2026-12-30.md) |
| 5 万行补全稀疏命中的关键词 | 56.05 | 2.58 | [前一索引已完成](rust-stage-7-log-refinement-memory-2026-12-30.md) |
| 5 万行查找 com.android | 50.72 | 48.36 | [旧、新 Rust 含 35 毫秒等待，Python 为 60.17](rust-stage-7-short-log-index-memory-2026-12-30.md) |
| 51,840 轮宽表读取八条曲线 | 48.12 | 27.93 | [在最右目标列停止，正向一组](rust-stage-7-metric-columns-memory-2026-12-30.md) |
| 43,200 轮双进程采样写 Excel | 435.31 | 415.49 | [变化小数，整本工作簿](rust-stage-7-report-text-memory-2026-12-30.md) |

另测 72 小时曲线，[峰谷覆盖](../2026-12-29/rust-stage-7-metric-history-memory-2026-12-29.md#结果对照)
从 98 个峰和 99 个谷提高到各 432 个。5 万行日志整页重绘仍需约 1.1 至 1.2 秒，
[换行阅读](rust-stage-7-log-filter-paint-memory-2026-12-30.md)验证了筛选前后选区和视口。
默认顺序进入大目录、小表名称排序、每行都命中的查询均无稳定提速。

## 未采用的取图策略

[同批返回图文](../2026-12-29/rust-stage-7-app-icons-memory-2026-12-29.md)延迟第一个名称，
图标失败时还可能丢失可用名称。另一原型在滚动条松开时立即打断与新视口不相交的后台名称请求。
以 `8b1d1e11` 的图标和视图源码为基准，在 macOS 离屏环境使用 Qt Windows 样式，480 个应用，
后台每批 30 项。每组去掉一次预热，现状 3 次、原型 2 次，仅用于判断能否无条件采用。

- 模拟清理耗时 140 毫秒。旧请求计划执行 100 毫秒，运行约 15 毫秒时松手，至新屏图标完成
  227.33 → 299.44 毫秒。计划 225 毫秒、已运行约 135 毫秒时为 252.72 → 309.21 毫秒。
- 计划 430 毫秒、已运行约 135 毫秒时为 425.17 → 305.09 毫秒。请求剩余时长无法从旧批次确定。
  保留后台读取中的调度，空闲时松手仍立即检查可见图标。

## 最终组合验证

- `9bd6cbc4` 上项目虚拟环境的 `check_backend()` 返回 `rust`。在同一离屏进程用
  `python -B -m pytest -q -W error::RuntimeWarning` 选取
  [原生接口](../../../tests/test_native_metrics.py)、[应用激活](../../../tests/test_app_manager_activation.py)、
  应用退格和取图、Windows 诊断、[目录身份](../../../tests/test_file_explorer_ordering.py)、
  [选区和延迟操作](../../../tests/test_file_explorer_population.py)、文件变更、日志筛选和查找。
  强制 API 8 通过 125 项。再以实际旧 API 7 和 `auto` 加载，确认回退 Python 后关联 31 项通过。
  两组有重合，未跑全库。剪贴板由进程内 QMimeData 隔离，设备和命令用合成替身。
- `8b1d1e11` 之后 `native/` 和 `core/native_backend.py` 未变化。复核
  Cargo.lock、arm64 和 x86_64 两个 wheel、其中的模块与项目当前 arm64 模块摘要。
  Rust 格式、Clippy 和 22 项测试通过。两种架构各验缺扩展、API 7、API 8 与三种模式，共 18 组。
  x86_64 由 Rosetta 执行。Windows x64 MSVC 交叉检查和静态库入口 `PyInit__adblab_native` 已核对。
  这一步未生成可供 Windows 运行的应用。
- 第七阶段变更的 63 个 Python 文件通过 Ruff 和中文注释检查。35 个手写生产文件分别指定
  Darwin、Windows 和 Linux 做 Pyright 检查，均零错误、零警告。源码文本检查 1,241 个文件。
- [阅读器](rust-stage-7-preview-reuse-memory-2026-12-30.md)的 3 项焦点用例在离屏通过，
  再用 Cocoa 125% 复验仍失败。普通应用策略下测试进程启动、注册后和退出时均未激活，
  `QTest.qWaitForWindowActive` 在查找前超时。保留原断言。应在可激活的 macOS 桌面重验
  `test_result_search_button_and_enter_find_once_and_clear_preserves_output` 两组参数及
  `test_card_find_is_on_demand_and_does_not_filter_tasks`。

## 外部复验

1. 对照[Windows 应用管理退出](../../project-knowledge/RISKS_AND_DEBT.md#windows-应用管理退出)。
   用同一提交分别以 Python 和已确认的 API 8 启动。选设备、切页、收放侧栏、切换设备后退出，
   记录取图状态、退出码和阶段标记。若崩溃，保留故障模块及线程栈，分享前去除本机路径和设备标识。
2. 在可用的授权测试机上分开测 USB、无线和 Root。核对冷启动到首屏、翻一屏和远跳，
   从目录 A 输入 B 尚未提交时确认旧选区操作被阻止。导航失败回 A，成功后以新目录为准。
   用复制路径检查，避免为验证而删除文件。重连后确认名称恢复、日志查找与筛选仍保留选区。
3. 本轮没有在实体 Intel Mac、原生 Windows、Linux 桌面和实际手机上验收，也没有执行发布构建。
