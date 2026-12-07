# 关闭主窗时投屏旋钮崩溃 — 2026-12-07

- macOS 两次 PyCharm 崩溃报告均涉及 Android 投屏设置的旋钮。一次在主窗关闭时禁用子控件，另一次在解释器退出时析构控件，均在访问 Qt 辅助功能缓存时终止。
- `gui/widgets/remote_parameter_dial.py` 现在把辅助功能接口的 Python 引用保存在对应旋钮的 Qt 动态属性中。信号回调可先释放，Qt 在控件销毁时仍能清理接口缓存。辅助功能继续读取带单位的真实档位，关联交互见[投屏流程](../../project-knowledge/BUSINESS_FLOW.md#7-remote)。
- `tests/test_remote_parameter_dial.py` 增加独立进程回归，覆盖提前断开 Python 回调、禁用父窗口、销毁旋钮、回收接口及解释器退出。旧实现在相同条件下以 SIGSEGV 退出，修复后通过；macOS Cocoa 旋钮测试 14 项、离屏旋钮及表单关联测试 19 项通过。
- 三个独立应用进程均从 Cocoa 辅助功能读取五个旋钮，切到实时日志后点原生关闭按钮，返回码为 0。另一次通过 USB 连接 XR，采集系统日志并应用前台 App 筛选后直接关闭主窗，后台监督器剩余任务为 0，进程正常退出。Windows 原生窗口未实测。
