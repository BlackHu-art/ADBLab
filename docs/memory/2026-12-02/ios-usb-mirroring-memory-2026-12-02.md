# iOS USB 设备与逐台屏幕镜像

设备概览和屏幕镜像接入独立的 Apple USB 发现、信任检查和元数据查询。Apple 设备选择属于镜像页，
Android 全局操作目标继续交给原 DeviceContext。远控单台或混合批量启动、独立窗口、首帧状态、
任务中心定位与停止、断开和应用退出共享既有交互。平台配置见 [使用指南](../../guides/IOS_USB_MIRROR.md)。

- [发现服务](../../../services/devices/ios_discovery.py)按成功枚举与失败分别处理。USB 身份保留在进程内和本地通信管道，设备行和任务不展示该标识。
- [会话协调](../../../gui/panels/remote_panel_ios.py)和[进程归属](../../../gui/workers/ios_mirror.py)按设备保留启动代次、停止结果和资源归属，跨平台专用入口为 `main.py --ios-mirror-worker`。
- macOS 实机上的采集源给出独立 UUID。首次单设备校准同时复核 USB 名单与有线 Apple 屏幕源，首帧后才把对应关系记在当前远控页。立即重开时过早启动的新进程可能始终枚举不到源，同一设备改为后台等待 4 秒。Windows 固定 ABI 18，临时宿主携带配套 USB 切换工具，停止时给驱动恢复单独预留时间。
- 实机观察到一台已信任设备的基础信息。从真实 RemotePanel 设备行连续两次启动、观测视频首帧、触发查看窗口并从原任务停止，都确认资源已交还。开发阶段的冻结辅助程序也验证了同一台设备的首帧和停止。最终 Apple Silicon 应用已构建，架构与签名、冻结包装/GUI 自检和 iOS 双向协议入口均通过。
- 最终离屏发现、镜像、进程、构建、翻译、Android 会话、任务与退出回归为 256 项通过，1 项 Windows 原生 pythonw 管道测试按平台跳过。Cocoa 主窗/退出/页面入口专项 14 项通过。扩大到设备卡片、旧主窗和关闭的 Cocoa 组合为 163 项通过、23 项失败；同一环境下未修改的 HEAD 为 162 项通过、24 项失败，剩余失败节点均可在基线复现。macOS Pyright 对 `main.py` 的两处 `ctypes.windll` 提示也与 HEAD 相同，Windows 平台模型对应检查通过。
- 本轮没有 Windows 物理主机、第二台 iOS 设备或 Mac Intel 验收机。Windows 安装版及便携版实机采集、驱动切换与多机恢复、两台同名真机同时投屏仍待验收。无线 AirPlay 与 iOS 输入控制属于后续范围。
