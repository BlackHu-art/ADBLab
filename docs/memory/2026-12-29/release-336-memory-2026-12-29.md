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
