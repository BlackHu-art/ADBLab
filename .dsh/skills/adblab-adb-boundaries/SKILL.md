---
name: adblab-adb-boundaries
description: 检查 ADBLab 的 Android ADB、scrcpy、iOS USB 镜像和触控、设备日志、文件传输、录屏与进程停止。
whenToUse: 修改设备指令、输入转发、工具发现、文件操作或外部进程，或定位多设备与断线异常时使用。
---

# 区分平台、目标和进程

- 先确认主机系统、设备平台、操作目标和当前会话。用合成数据隔离设备和配置。
  真实设备仅在授权范围内操作，日志与截图隐藏标识、凭据、原始命令参数及不必要的路径。
- Android 客户端选择与执行后端分别查[解析器](../../../utils/adb_resolver.py)和
  [执行环境](../../../docs/guides/ADB_FAST.md)。短命令经 [CommandRunner](../../../core/exec.py)
  传参数数组，沿用取消和剩余预算。回退前核实指令是否已送出，禁止重复执行已发命令。
- 设备 shell 动态值按语义使用[值校验](../../../utils/adb_values.py)和
  [文件服务](../../../services/file_explorer.py)的路径与引用接口。核实源、目标、覆盖、
  取消和临时文件发布。外部压缩包只走 [safe_extract_zip](../../../utils/archive.py)。
- 长任务经 ProcessRunner 跟踪真实进程。核对启动未完成、主动停止、自然退出和停止失败。
  远端进程、输出文件、端口、租约和清理义务跟随原目标。录屏停止确认后才拉取，
  保存失败重试见[媒体流程](../../../docs/project-knowledge/BUSINESS_FLOW.md#4-monkey截图录屏与诊断)。
- Android 镜像查 [scrcpy 会话](../../../services/remote/scrcpy_service.py)。
  iOS 先区分[识别、视频、触控和键盘](../../../docs/guides/IOS_USB_MIRROR.md)。
  [输入](../../../gui/workers/ios_mirror_input.py)和[预览窗口](../../../gui/workers/ios_mirror_preview.py)
  要检查画面坐标、失焦、最小化、抬指、按键队列和已发送回执。HID 与 WDA 属于不同输入路径。
  模拟回执只证明本地处理，真机可用性需另列证据。
