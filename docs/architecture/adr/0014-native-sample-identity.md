# ADR 0014 · 采样身份、进程冲突与帧时间

2026-12-31 已采纳，适用 `rust-dev` 第九阶段。扩展 [ADR 0013](0013-native-process-table.md)，
保留 [ADR 0010](0010-required-native-compute.md) 的必需原生依赖约束。

## 原因

只投影目标包会让其他名称共用同一 PID 的证据消失。反过来，把整张进程表交给 Python 复核会为大量无关行构造对象。
按第一个匹配窗口读取帧数据也可能采信重复窗口或被截断的帧段。两类判断都需要同一轮的完整输入。

## 决策

API 13 沿用 `SampleMetrics`，由[绑定层](../../../native/crates/adblab-python/src/samples.rs)逐批接收整段输出。
纯计算期间释放 GIL。结果只归发起本轮采样的调用方，Rust 不持有设备、窗口、进程、Python 回调或跨轮缓存。

- [进程解析器](../../../native/crates/adblab-core/src/metrics/process.rs)保留普通查询的 `process_rows`。
  采样入口 `process_candidates(raw, names)` 在同一份原文核对所有 PID 的用户和进程名，
  返回目标记录与涉及目标的冲突 PID。少量名称直接匹配，16 个起构建本次调用的集合。任何坏行仍拒绝整份表。
  [唯一性判定](../../../mobileperf/android/process_target.py)结合冲突集合和全部同名记录决定能否查询。
  不会跳过冲突 PID 再从剩余行挑选，不会对冲突结果补发命令。已有全表设备适配器继续交付原始行。
- [帧解析器](../../../native/crates/adblab-core/src/metrics/gfxinfo.rs)通过 `gfxinfo_frames(raw, window)`
  区分有效帧、有效空表 `[]` 和缺样 `None`。匹配完整窗口名，要求唯一、闭合的帧数据段和无歧义的必要列。
  按整数纳秒排除未完成和倒序的记录后才换算秒。[采集器](../../../mobileperf/android/fps.py)保留刷新周期、
  查询、焦点变化、停止和水位控制。旧设备使用的 SurfaceFlinger 协议保留独立入口。

## 影响与验收

两条计算路径都没有 Python 重算分支。[加载器](../../../core/native_backend.py)同时检查版本、方法与构建标识，
完整自检才运行冲突与帧样本。更新源码后按[构建指南](../../guides/BUILD_AND_RUN.md)为当前解释器和架构重建。
回滚时源码与 wheel 一起回滚。应用版本、第三方依赖、结果格式与 GUI 交互不变。

性能比较同时保留旧版结果和具有完整归属校验的对照。将目标投影前后的 CPU 时间、返回行数和设备等待分开。
用户或窗口归属不明时优先缺样。[本轮验收](../../reviews/2026-12-31-rust-stage-9-acceptance.md)
记录差分用例与测量范围，跨系统实际运行条件见[待验项](../../project-knowledge/RISKS_AND_DEBT.md#api-13-交付与复验)。
