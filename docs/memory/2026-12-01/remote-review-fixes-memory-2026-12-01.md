# 远控设备和投屏设置的六项检查修复 — 2026-12-01

- [远控表单](../../../gui/panels/remote_panel_form.py)统一按会话状态显示锁定提示。标题空间不足时，编码说明和预设进入展开区；录制说明可换行，长路径从中间省略。[设备列表](https://github.com/BlackHu-art/ADBLab/blob/eeff7b923459293aac6a29cfc0b98d1c42f36209/gui/widgets/remote_devices.py)按宽度为多行空态预留高度，避免展开动画挤动标题。
- 设备详情在首次展开时使用最近快照创建。Tab 导航经过勾选与操作按钮，任务中心仍能程序化定位离线设备行。使用 16 台模拟设备，本机离屏首次建行从约 195 ms 降至 130 ms，每行子控件由 53 个减至 27 个。
- [选项按钮](../../../gui/panels/remote_panel_controls.py)对比用户强调色、未选中笔画和背景，必要时使用已有的主题备用色。浅色主题配黑色强调色、深色主题配白色强调色，均在 Cocoa 窗口核对了开关状态。
- [参数旋钮](../../../gui/widgets/remote_parameter_dial.py)将档位序号映射成辅助技术可读取的实际值，保留单位、命名档位、逐档增减和活动会话锁。macOS 原生辅助功能树读取到滑块值 8 Mbps，系统增档动作将其调整为 12 Mbps。未实测 VoiceOver 语音或 Windows 读屏器。
- 远控回归覆盖宽窄与字号切换、开合动画、快照更新、焦点、会话锁、旋钮读写与销毁。检查使用模拟设备；设备发现和真实投屏速度未测量。另查到截图页既有测试用程序焦点要求显示键盘焦点边框，真实 Tab 可见；该断言位于远控范围之外。
- 已对照 Qt Quick 的 Fusion、Material、Imagine，以及 WebAudio Controls、Apache ECharts、gauge.js 实际渲染效果；新外观为独立参考稿，应用仍使用现有旋钮。当前操作规则见[远控业务流程](../../project-knowledge/BUSINESS_FLOW.md#7-remote)。
