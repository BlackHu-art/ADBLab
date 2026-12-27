# 采集隔离、日志查询与 Mac APK 解析 · 2026-12-27

接续[第二轮验收](adblab-opt-followup-memory-2026-12-27.md)。独立分支 `adblab-opt`
从 `2196e321` 更新至生产代码 `768db38e`。3.3.5 的本地 arm64 预览 `ADBLab-Opt3.app`
使用该代码，未改变原工作树、版本、依赖或发布流程。

- MobilePerf 固定采集目录和运行身份，停止或切换会话后不再覆盖新 PID、发起前台切换或写错目录。
  Monkey 写入 204 行合成日志时，额外的音量按键从两次降为零。Excel 排除无效指标，保留零值。
- Android 实时日志不再让旧前台查询覆盖手动或导航选择。见[业务流程](../../project-knowledge/BUSINESS_FLOW.md)。
- macOS 的 PATH 无工具时可读取已有稳定版 Android SDK。空 PATH 样例由原先找不到工具变为
  实际解析成功。见[APK 解析工具](../../guides/BUILD_AND_RUN.md#apk-解析工具)。
- 关联测试 518 通过、3 条条件跳过。上轮原 iOS 补丁副本同步上述代码后另测 127 项全部通过。
  按最新收尾要求未重跑首轮全量。三平台定向 Pyright 覆盖 MobilePerf 自有 Android 与共用模块、
  APK 查找和日志页变更，均无诊断。第三方内嵌 XlsxWriter 源码未改，不计入自有模块检查。
- 五条源码 Cocoa 合成路径通过。预览包另测启动退出、签名、架构、打包和 worker。未原生验证
  Windows 或 Linux，未操作真机或 WDA。原 `ui-design` 的 18 个改动与 2 个未跟踪文件未纳入提交
  或预览。未推送、合入或发布。
