# XR 的 WDA 续签与输入验证 · 2026-12-23

接续[键盘故障排查](ios-keyboard-and-discovery-memory-2026-12-23.md)。切换网络后，本机 Xcode 已能获取新描述文件。

- 在独立构建目录沿用原有应用标识和签名团队，仅将这份 WDA 的最低部署版本设为 iOS 15。
  构建与签名校验通过，新描述文件有效期至北京时间 2026-12-30 16:33。
- 已在 XR 上更新同一份 WebDriverAgentRunner。用 `services/remote/ios_native/wda_runner.py`
  登记并回读新清单，保留设备端专用端口。清单和对应产物必须一起保留，后续续签见
  [iOS 镜像指南](../../guides/IOS_USB_MIRROR.md)。
- 安装后两次通过 ADBLab 启动，Xcode 均提示手机尚未信任开发者。用户在手机完成信任后，
  从空闲端口启动并建立自有会话，本次用时约 12 秒。

## 真机验证

- macOS 通过 `services/remote/ios_native/touch.py` 的 `TouchSession` 选择 USB HID 触控。
  先预备 WDA，再点选系统设置的空搜索框，用镜像键盘通道输入中英文和数字、单次退格、连续删除。
  每步均通过 WDA 读回核对，已清空测试文字并退出搜索。
- 关闭会话后，设备上无 WDA 进程，专用端口已释放，新清单可回读。
  此次验证覆盖设备输入通道，未通过桌面镜像窗口手动键入，未在 Windows 上复测。
