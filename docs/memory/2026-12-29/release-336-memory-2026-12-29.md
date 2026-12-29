# ADBLab v3.3.6 发布准备

`main` 从 `d501ed11` 快进到 `ui-design` 的 `82c7d1eb`，未经过 `dev`。
此前的[优化分支合并](../2026-12-28/opt-integration-memory-2026-12-28.md)已包含
`adblab-opt` 的全部提交。本地删除该分支引用，原独立工作树保留在 `b0fac747`，
验收记录与预览包仍保存在原目录。

按[版本规则](../../guides/BUILD_AND_RUN.md#提交版本规则)将
[`APP_VERSION`](../../../utils/app_metadata.py) 从 3.3.5 升至 3.3.6，
补充[发布说明](../../../.github/release-notes/v3.3.6.md)。沿用现有 Build 工作流。

在 macOS 上核对版本、说明标题及五个附件名，发布与产物校验相关 pytest 通过 58 项，
Ruff、项目 Pyright 和源码打包自检通过。此处记录推送前的检查，未验证各平台实际安装。
正式产物以 [Build 工作流](https://github.com/BlackHu-art/ADBLab/actions/workflows/Build-exe.yaml)
与 [v3.3.6 Release](https://github.com/BlackHu-art/ADBLab/releases/tag/v3.3.6) 为准。

## Intel Mac 发布阻塞

[首次构建及失败任务重试](https://github.com/BlackHu-art/ADBLab/actions/runs/52436994646)
都停在 Intel Mac 的 `runtime:ios-frame-delegate`，未生成版本标签。
用 Rosetta 和 x86_64 Python 3.11 复现 PyObjC 13.1 的 CoreMedia 扩展缺少
`@rpath/libswiftCoreMedia.dylib`。该扩展的 arm64 切片没有此依赖。

[镜像进程](../../../gui/workers/ios_mirror.py)仅在 Intel Mac 的预览和离线自检子进程中补充
系统 Swift 库回退路径，保留已有路径。原始命令退出码为 1，修复后两条路径均收到就绪回执。
arm64 源码打包自检及镜像进程、打包相关的 34 项回归通过。未连接设备。
完整应用回归基于首次推送的 `ab35c56b` 隔离快照，后续局部修复按关联用例复验。

[macOS 15 Intel 节点](https://github.com/BlackHu-art/ADBLab/actions/runs/52438105696)
在设置回退路径后仍未收到回执。改为仅给同一子进程设置直接搜索路径，
保留既有路径。自检失败时只输出固定诊断和退出码，避免暴露原始异常中的本机路径。
Rosetta 下再次验证两条入口，arm64 源码自检和 35 项相关用例通过。

[直接路径验证](https://github.com/BlackHu-art/ADBLab/actions/runs/52438682801)
明确返回 `libswiftCoreMedia.dylib` 加载失败。在本机对比 Intel 架构的官方 wheel，
13.0 和 13.1 引用该 Swift 动态库，12.2.2 直接链接系统 CoreMedia。
因此撤去上述两种环境变量处理，在 [constraints.txt](../../../constraints.txt) 仅对
Intel Mac 固定现有的 PyObjC 依赖，保留脱敏诊断。回归改为核对四个平台的版本约束与原生加载。
在隔离的 12.2.2 框架环境下，x86_64 Python 通过采集框架导入、预览入口和独立进程自检，
没有修改动态库路径。arm64 源码自检、关联回归 35 项、Ruff 与改动模块 Pyright 通过。
