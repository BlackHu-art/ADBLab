# 实时日志保存、诊断包与依赖修复 · 2026-12-17

## 本轮变更

- 在 `constraints.txt` 统一升级 Pillow、setuptools、filelock、python-discovery 和 virtualenv。
  三份 requirements 共用约束，依赖用途见[依赖地图](../../project-knowledge/DEPENDENCY_MAP.md)。
  本地约束已更新，远端默认分支尚未应用，不能据此判定告警关闭。
- 日志页保留单击导出，更多操作、分卷和标记见[使用说明](../../guides/LOG_EXPORT.md)。
  `gui/features/logcat/` 冻结页面快照，`gui/workers/log_export.py` 复用现有导出关闭监督。
  `services/logs/` 负责分卷、时间查询、脱敏、设备采集与原子发布。写入在显示限流前接收批次，
  停止时排空队列。批量选择只在当前对话框生效，保存前重新核对设备。
- 诊断包默认遮蔽生成文本中的常见敏感字段。设备原件按需勾选，不承诺附件脱敏。
  iOS 复制崩溃报告前检查工具保留原件的能力，详见[iOS 使用指南](../../guides/IOS_USB_MIRROR.md#导出设备报告)。

## 验证与接续

- 相关离屏回归 362 项通过，另 4 项主窗口测试在 Cocoa 通过。补充引号字段脱敏和批量文件名用例后，
  27 项导出与分卷测试及 4 项主窗路由、退出测试在 Cocoa 通过。采集、磁盘失败、取消和部分成功使用合成数据。
  图片、菜单及设置相关 65 项通过。Ruff、Pyright、中文注释、源码文本检查和 pip check 通过。
- macOS arm64 独立临时目录构建、本地签名、架构检查及源码和包内各 45 项打包自检通过。
  PyInstaller 对 SciPy、平台动态库和 CoreMedia 有解析警告。验证 virtualenv 时该工具自动收紧当前用户缓存目录权限至 0700。
- 已核对 Python 3.11 Windows x64 的五项安装包解析和 .exe 工具参数，未运行 Windows 桌面或连接真实手机。
  接续可在两平台分别用授权 Android 和受信任 iPhone 核对系统报告、截图、断线取消与原件保留。
  本轮未提交、推送或发布。
