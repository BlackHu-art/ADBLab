# ADR 0016 · 应用查询与连续采样的原生计算边界

2026-12-31 已采纳，适用 `rust-dev` 第十一阶段。延续 [ADR 0015](0015-native-response-snapshots.md)
的完整响应校验。运行时要求 API 15，继续通过[统一构建入口](../../guides/BUILD_AND_RUN.md#rust-计算扩展)校验扩展。

## 背景

一次成功退出的命令也可能只返回了半份应用清单。多窗口转储中先出现的包可能属于隐藏任务。
连续采样中，重复帧能放大 FPS，某个进程短暂缺样也会让整行 PID 看起来发生了变化。
这些判定都用得到记录之间的关系。Python 应当能在两次命令之间检查取消，也应当能丢弃过期采样。

## 决策

- [应用清单](../../../native/crates/adblab-core/src/package/installed.rs)采用两步只读投影。
  `InstalledApps.scan` 核对包与安装路径。查询服务在两次命令之间复查取消，首步失败即停止。
  `finish` 再用同一用户的禁用清单补齐状态。对象只持有这一批的包和分类，不能启动设备操作。
- [焦点](../../../native/crates/adblab-core/src/package/focus.rs)按明确系统字段返回证据等级和目标。
  同级冲突只允许由更强的证据消解。一般调用取包名，MobilePerf 只取当前窗口的完整组件。
  设备、探测顺序、剩余时间和操作准入归 Python。[APK 摘要](../../../native/crates/adblab-core/src/package/badging.rs)
  按 AAPT2 记录归属字段，控制器保留原始输出、提示和完成信号。
- [帧批次](../../../native/crates/adblab-core/src/metrics/gfxinfo.rs)接收本次响应、上次有效时间与是否连续，
  返回状态、候选水位、帧数、FPS 和卡顿数。先排除历史，再整理新帧。相同三元组只算一次，
  新增区间内同一 Vsync 的冲突记录按缺样处理。调用方确认窗口、运行状态和停止标志后才能采用结果。
- [内存采样](../../../native/crates/adblab-core/src/metrics/meminfo.rs)按目标顺序返回整机和进程读数、
  下一轮比较基线、可选 PID 行与变化下标。采集器保存本轮运行的状态，决定何时写文件及是否拉取异常日志。
  Rust 无全局设备状态，缺失值不清除上次已确认的身份。
- [日志存储](../../../native/crates/adblab-core/src/logcat/store.rs)直接按 Qt UTF-16 单位限制显示片段，
  并按同一可见顺序提供等级。Qt 负责选区、颜色、换行和绘制。已脱敏的显示文本不能代替原始等级。

## 兼容性与成本

保留既有命令入口、原始帧查询、CSV 列、工作簿和导出格式。新增接口复用 `PackageSnapshot`、
`SampleMetrics` 和 `LogStore`，只有两次查询之间需要持有数据的清单新增独立类型。
没有引入运行时依赖、设备命令重放或 Python 重算分支。旧扩展须与对应源码成套使用。
新增原生规则与绑定会增大动态库，按[本阶段验收](../../reviews/2026-12-31-rust-stage-11-acceptance.md)分别核算
核心迁移、界面适配和编译产物。厂商帧表与多用户实机输入仍需复核。
