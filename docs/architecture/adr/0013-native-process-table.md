# ADR 0013 · Android 进程表和用户归属

2026-12-30 已采纳，适用 `rust-dev` 第八阶段批次 10–12。沿用 [ADR 0010](0010-required-native-compute.md)
的必需依赖和 [ADR 0012](0012-native-metrics-and-report.md) 的采样职责边界。

## 原因

同一系统也可能输出多种 `ps` 表头。按总字段数或最后一个参数猜进程名会把命令参数识别成目标，
或遗漏工作资料里携带启动参数的同名进程。下游无法从残缺候选中可靠确定该读取哪个 PID。

## 决策

- 原生接口升级为 **API 12**。[SampleMetrics.process_rows](../../../native/crates/adblab-python/src/samples.rs)
  接收整批文本及可选的精确目标名称集合。一次调用释放 GIL，[解析器](../../../native/crates/adblab-core/src/metrics/process.rs)
  先按表头定位列，逐行校验，按原始顺序返回用户、PID、PPID、状态和命令名。保留重复行与同名候选。
  省略名称参数时返回全表，空集合返回零候选。命令参数不参与匹配。
- 空行可跳过。表头或数据行损坏时整批失败，即使该行不在目标集合内。绑定抛出只含行号的
  `ValueError`。[设备适配器](../../../mobileperf/android/tools/androiddevice.py)记录原因并向原有列表调用方交付无候选，
  不打印设备输出、不重读、不切换到 Python 解析。没有候选时采集器保留缺样。
- Python 决定命令、设备、用户和任务生命周期。[进程状态采集](../../../mobileperf/android/process_status.py)
  仅在目标身份唯一时继续读取。同一名称有其他用户或 PID 时不猜测主用户。Rust 不缓存跨轮、跨设备或跨用户的 PID。
- [加载器](../../../core/native_backend.py)和[类型声明](../../../typings/_adblab_native.pyi)同步，完整自检包含一条名称相同的命令参数反例。
  工具链、应用版本和依赖不变。更新源码后须按[构建指南](../../guides/BUILD_AND_RUN.md#rust-计算扩展)重建当前平台扩展。

## 影响

删除 Python 侧按字段数拆表的生产实现。仍保留采集对象转换和面向调用方的选择规则。
旧版 UID 表和应用详情保留各自的唯一实现，见[本轮对照和取舍](../../reviews/2026-12-30-rust-stage-8-batches-10-12-acceptance.md)。
新增厂商表头时应以脱敏样本补齐[解析](../../../tests/test_mobileperf_parsers.py)及[后续命令](../../../tests/test_mobileperf_sampling_regressions.py)两侧回归。
