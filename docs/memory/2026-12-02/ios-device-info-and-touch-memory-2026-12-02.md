# iOS 设备信息与镜像窗口点按

- [USB 发现服务](../../../services/devices/ios_discovery.py)在已信任设备上按单键白名单获取系统构建号、CPU 架构、电池和存储。概览和镜像行使用同一份快照，未知机型回退到系统型号标识。当前连接的 iPhone XR 已实测返回这些字段。
- [设备概览](../../../gui/pages/device_hub.py)保留「远程」跳转。[镜像设备列表](https://github.com/BlackHu-art/ADBLab/blob/eeff7b923459293aac6a29cfc0b98d1c42f36209/gui/widgets/remote_devices.py)按平台展示摘要和可展开的详情。有多台设备时使用各行的启动按钮，原批量启动快捷键和运行中的停止入口仍可用。
- [Qt 预览子进程](../../../gui/workers/ios_mirror_preview.py)拥有原生窗口和鼠标事件。按视频实际宽高排除黑边和拖动，将点击投影到设备逻辑坐标。[触控服务](../../../services/remote/ios_native/touch.py)经系统 USBMux 连接该有线设备的专用 WebDriverAgent。每个预览只操作自己创建的会话；停止、拔线或其他程序占用时不能把点按送到另一个目标。设备和平台准备条件见[使用指南](../../guides/IOS_USB_MIRROR.md)。
- 本轮使用 macOS Apple Silicon、真机和模拟快照。Windows USB 模式切换后系统 Apple 移动设备服务是否仍能访问设备，取决于驱动组合，尚无 Windows 真机验收。
- 真机首次尝试遇到旧 WDA 描述文件过期。用户授权后，使用 Xcode 为对应 Runner 更新签名并安装，机主在手机上确认开发者信任。复验取得视频首帧，通过真实预览控件先点入系统「设置」的「通用」，再点返回，两次都从设备端读回目标页面，关闭预览成功。开发者信任与普通 USB 信任是两项独立条件。
- 本机 Xcode 的 DerivedData 中保留私有签名产物、测试清单及该手机专用的启动器。启动器已实测能将设备端 18100 启动至空闲状态，退出后关闭服务。签名材料与本机启动器不随桌面应用分发。
- 最终 Cocoa 发现、设备行、预览、触控、镜像会话和翻译关联测试 226 项通过，离屏专项 53 项通过。Ruff、生产模块 Pyright 和中文注释检查通过。Apple Silicon 冻结应用通过架构、签名、包装与辅助进程自检。
