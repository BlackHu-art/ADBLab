# iPhone 与 iPad 的 USB 识别、屏幕镜像和实时日志

ADBLab 可在 Windows x64 和 macOS 的「设备列表」中显示 USB 连接的
iPhone 和 iPad。设备识别、屏幕镜像和实时日志各有独立的准备条件。

## 首次连接

1. 用支持传输数据的 USB 线连接设备，解锁并按设备提示信任电脑。
2. 主机需要能从 ADBLab 的运行环境找到 `idevice_id`、`idevicepair`、`ideviceinfo`。
   Windows 可使用 [MSYS2 UCRT64 的 libimobiledevice 工具](https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-libimobiledevice)，
   将所在的 bin 目录加入启动 ADBLab 的进程 PATH。macOS 可使用 Homebrew 的
   [libimobiledevice](https://formulae.brew.sh/formula/libimobiledevice)，应用也检查标准 Homebrew 安装位置。
3. 在「设备列表」刷新。已信任设备按实际读数显示机型、系统、电量与充电状态、存储容量，
   展开可查看型号标识、构建号、CPU 架构和可用空间。自定义名称保留在标题，未知机型显示设备返回的型号标识。
   找不到 iPhone 或 iPad 时，可将鼠标停在「刷新设备」上检查是否缺少识别工具。没有 iOS 设备记录时，
   缺少可选工具的说明只在刷新入口显示。已有设备的识别异常和 USB 枚举失败仍在列表内提示。
4. 在同一张设备卡上勾选目标，点击「启动投屏」。多台设备可分别启动，卡片上的状态和操作随各自会话更新。

| 运行环境 | 屏幕采集条件 |
| --- | --- |
| macOS | 通过系统 CoreMediaIO 和 AVFoundation 采集有线屏幕源。首次预览时按系统提示授予当前启动程序相机权限；从 PyCharm 启动与从安装的 app 启动可能需要分别授权。可用 QuickTime「新建影片录制」的输入源列表检查系统是否看到手机屏幕。 |
| Windows 10/11 x64 | 识别需要 Apple USB 支持和正常工作的 Apple Mobile Device Service；采集还需要适用于该设备的镜像驱动和 iPhoneMirror 核心库。采用 [v1.8.5-pre7](https://github.com/RayrenSX/iPhoneMirror/releases/tag/v1.8.5-pre7) 原生 ABI 18。按[上游驱动说明](https://github.com/RayrenSX/iPhoneMirror/blob/v1.8.5-pre7/docs/DRIVER_DEPENDENCIES.md)准备驱动。若使用自定义安装位置，在启动 ADBLab 的进程环境将 `ADBLAB_IPHONE_MIRROR_CORE` 设为可信安装中的 `iPhoneMirror.Core.dll` 绝对路径，保留同目录配套 DLL。 |

macOS 若提示只连接一台设备，请保留要校准的 iPhone 或 iPad，点亮屏幕并成功打开一次镜像。
在当前 ADBLab 会话中依次校准其他设备后，可以一起接回。校准只在内存中保存，关闭应用后需要重新确认。
连接两台同名设备时按设备与采集源的对应关系启动。同一台刚停止时再次点启动，应用会在后台短暂等候系统交还屏幕源。
macOS 14 及更高版本直接显示 USB 采集回调交付的视频帧，渲染忙时跳过来不及显示的帧；更早的 macOS 使用系统采集预览层。

Windows 采集由 ADBLab 的辅助进程直接使用原生会话接口。该路径无需启用第三方 HTTP 接口、
配置 API 密钥或开启手机开发者模式。官方安装目录中的 USB 配置辅助程序和 libusb0 需与核心库匹配。ADBLab 会为当前预览准备临时宿主目录，
结束后回收。切回普通 USB 模式时可能需要等待驱动重新枚举或确认供应商的 Windows 授权提示。
Apple 驱动、libimobiledevice 命令行工具及 Windows 采集库由运行环境提供。

Windows 启动镜像时，会向支持该功能的 iPhoneMirror 核心库请求在当前 iPhone 上播放媒体。
`v1.8.5-pre6` 缺少此接口；需要手机播放媒体时请使用上表的 `pre7`。旧库或音频路由请求失败时仍可投屏。

## 读取实时日志

1. 用 USB 连接设备并信任电脑。确保启动 ADBLab 的环境能找到同一套 libimobiledevice 中的
   `idevicesyslog`（Windows 为 `idevicesyslog.exe`）。Windows 需要 Apple USB 支持和正在运行的
   Apple Mobile Device Service。读取日志无需启动投屏、安装镜像驱动或配置 WDA。
2. 打开「实时日志」，在顶部设备栏选择这台 iPhone 或 iPad，点击「开始采集」。
3. 要查看特定 App，可点进程输入框右侧的「选择应用」，按名称、Bundle ID 或进程名搜索；
   也可以先在手机上打开它，再点「当前应用」。
   日志页按应用实际的可执行进程名筛选。也可以手动输入进程名后按 Enter，清空并按 Enter 恢复全部进程。
   可在进程和等级筛选后的日志中[查找关键词](LOG_EXPORT.md#查找和缓存)，定位时保留上下文。
   这里显示设备提供的系统日志，App 自己保存的文件需通过该 App 导出。
4. 再次点击采集按钮可停止并保留当前内容。保存图标将筛选结果导出为 UTF-8 文本，有关键词时只保存命中行。
   要结束这台设备的会话，展开顶部设备列表，在已勾选的当前设备行点「关闭日志会话」。页面留在「实时日志」，
   重新选择设备后即可开始新的采集。

「选择应用」需要主机能找到 `ideviceinstaller`。macOS 可使用 [Homebrew 包](https://formulae.brew.sh/formula/ideviceinstaller)，
Windows 可使用 [MSYS2 UCRT64 包](https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-ideviceinstaller)。
「当前应用」优先通过设备的开发服务读取前台进程，使用[现有 iOS 开发工具环境](#为主机准备可选-hid-工具)。
开发服务不可用时，可通过已在设备专用端口运行的 WDA 查询前台 Bundle ID，再用已安装应用列表解析进程名。
查询不会启动或切换手机上的应用。

## 导出设备报告

在[实时日志工具栏](LOG_EXPORT.md)点击「提取日志」或「崩溃报告」。macOS 和 Windows 使用相同的
libimobiledevice 工具名，Windows 使用对应的 `.exe`。工具优先取当前平台的内置路径，再查询 PATH。
仅安装实时日志工具不保证具备全部能力。

- 系统归档依赖 [idevicesyslog](https://github.com/libimobiledevice/libimobiledevice/blob/master/docs/idevicesyslog.1)
  的 `archive` 子命令。通过 `--start-time` 请求最近 10 分钟的记录。ZIP 内保留工具生成的 TAR，内容和可用时长由设备决定。
- [idevicecrashreport](https://github.com/libimobiledevice/libimobiledevice/blob/master/docs/idevicecrashreport.1)
  必须支持 `--keep`，仅复制设备报告。无法确认该选项时会停止操作，手机原件保留。

提取设备报告无需启动 WDA 或镜像。

## 逐台操作

- 「连接中」表示正在打开所选设备的采集源。收到首帧后会显示「镜像中」，点「查看窗口」可回到该设备的预览。
- macOS 显示「等待画面」时，有线采集已连接，手机还没有送出图像。如果手机熄屏，点亮屏幕即可在同一次投屏中继续等待首帧。已信任的 XR 可以直接显示锁屏画面。等待期间也可从设备行或任务中心停止。
- 可以关闭单个预览窗口，或在任务中心停止对应设备的会话。任务记录的「返回来源」可定位原设备行。
- 设备断开后，对应的自有会话会结束。单次扫描出错时保留上一次发现的设备，恢复后可刷新重试。
- 仅连接 iPhone 或 iPad 时，页面隐藏 Android 投屏设置。同时连接 Android 时，勾选或取消勾选 iOS 设备会保留设置的展开状态和列表位置。画质、帧率、码率、缓冲、方向、录制和启动选项只传给 Android 的 scrcpy。即使 Android 开启「仅录制」，已选择的 iOS 设备也照常打开镜像窗口。
- 使用键盘批量启动时，勾选目标后在设备列表页按 `⌘ Return`（macOS）或 `Ctrl+Enter`（Windows）。

## 在镜像窗口操作 iPhone 或 iPad

macOS 和 Windows 在收到首帧后，先向当前有线设备查询可用触屏。窗口标题显示实际连接的输入方式。
支持多个设备时，每个预览单独选择。连接完成后可以这样操作：

- 用鼠标左键单击、双击，或在目标位置按住后松开。按住后移动相当于用一根手指拖动，快速划过再松开相当于轻扫。
- 工具栏默认贴在投屏窗口右上方，右侧空间不足时优先移到左边，随窗口移动、最小化和恢复。「主页」「音量 +」「音量 −」控制这一台设备。在已识别且没有实体主屏幕按钮的机型上，单击画面底部中央的主屏幕横条也能回到桌面。从这里按住或上拖会继续传递原来的触摸手势。机型未知时，可用侧栏「主页」。
- 点侧栏「复制截图」，或在镜像窗口按 macOS 的 `⌘C`、Windows 的 `Ctrl+C`，可把该设备当前画面作为图片复制到电脑剪贴板。在支持图片的聊天或文档中按 `⌘V` 或 `Ctrl+V` 粘贴。截图使用设备视频帧的原始像素，不含标题栏和侧栏。收到画面后即可复制，触控未连接时也能使用。
- 点击镜像里的手机输入框即可用电脑键盘打字。中文输入法在电脑上选词，确认后才发送。按 `⌘V`（Windows 为 `Ctrl+V`）可粘贴纯文本，每次最多 1024 个字符。按住退格键可连续删除，遇到点按或光标移动时按实际操作顺序处理。`Tab` 切到镜像侧栏，切走窗口会取消还在排队的文字。
- 上下拖动、滚动鼠标滚轮或在触控板上双指滚动可以浏览列表。支持水平滚动的视图也能左右滑动。返回上一级可点击当前页面的返回按钮。
- 输入只作用于视频内容。切换窗口、失去鼠标捕获、离开画面或预览几何变化时会取消当前手势，避免残留触点。
- 隐藏或最小化镜像时，会松开已按下的触点，取消尚未发送的按键和文字。切窗时还没松开的侧栏按钮也会取消。恢复窗口后请重新操作，已经送到手机的操作仍可能生效。

音量键调节设备媒体音量，效果取决于 iOS 当前的音频输出。macOS 原生 USB 镜像期间，在 iPhone XR 上观察到控制中心固定显示 100%，直接拖手机的音量滑块也无法改变读数。关闭这条采集连接后，设备媒体音量可以正常加减。

| 窗口标题 | 启用条件及行为 |
| --- | --- |
| `ADBLab · iOS · USB HID` | 主机已安装可选 HID 工具，设备已配对并开启开发者模式、已挂载匹配的开发者磁盘镜像（DDI）。应用确认对应的内置触摸屏后，按鼠标动作实时发送按下、移动和抬起。长按可在松开前触发。USB 视频继续沿用当前采集方式。 |
| `ADBLab · iOS · WDA` | 无可用 HID 工具、触屏或连接时，自动尝试这台设备的专用 WebDriverAgent。WDA 在松手后提交整段单指轨迹。短点按最多等待 180 毫秒合并为一次双击，系统双击间隔更短时取系统值。单个手势最长回放 4 秒，提交前验证目标会话和画面方向。 |
| 正在连接触控… | 等待触控通道就绪，期间的点按不会排队。若运行中的 HID 断开，只为下一次主动点击准备 WDA，避免重复执行结果未确定的手势。 |

### 为主机准备可选 HID 工具

默认从应用用户数据目录的 `tools/ios-hid` 专用 Python 环境启动工具。下面的命令使用 Python 3.11，
源码版和冻结应用共用这个环境。[pymobiledevice3](https://pypi.org/project/pymobiledevice3/11.68.0/) 版本须与输入协议适配一致。
也可将启动应用的环境变量 `ADBLAB_IOS_HID_PYTHON` 设为已经装好同版本工具的 Python 可执行文件绝对路径。

macOS 使用：

```sh
tool_dir="${XDG_CONFIG_HOME:-$HOME/.config}/ADBLab/tools/ios-hid"
python3.11 -m venv "$tool_dir"
"$tool_dir/bin/python" -m pip install "pymobiledevice3==11.68.0"
```

Windows PowerShell 使用：

```powershell
$toolDir = Join-Path $env:LOCALAPPDATA 'ADBLab/tools/ios-hid'
py -3.11 -m venv $toolDir
& (Join-Path $toolDir 'Scripts/python.exe') -m pip install 'pymobiledevice3==11.68.0'
```

HID 工具只使用已配对设备的有线开发服务。USB 发现、视频和触控各自报告可用性，具体机型及 iOS 版本以实际提供的触屏为准。
首次连接的设备应先在对应开发环境中启用开发者模式并准备 DDI。

### 为键盘文字输入或备用触控准备 WDA

镜像使用设备专用的 WebDriverAgent（WDA）提交文字，鼠标可以同时走 USB HID。首次输入若触发 Mac 启动测试助手，手机前台可能变化。看到「键盘输入通道已就绪」后，重新点选手机里的目标输入框并再输入一次。已在运行的空闲 WDA 可直接接收首段文字。

1. 为目标设备准备已签名且受设备信任的 WebDriverAgentRunner，并配置设备端专用端口 `USE_PORT=18100`。
   运行条件见 [Appium 真机准备说明](https://appium.github.io/appium-xcuitest-driver/latest/guides/run-preinstalled-wda/)。
2. 在 Mac 上，已有签名产物时，从项目根目录运行以下命令登记一次。保留清单和同目录的构建产物，签名须在有效期内。
   多台设备同时连接时可用 `--device` 指定目标。登记后，预览仅在需要 WDA 时启动 Runner，关闭时释放自己的会话和进程。
   Windows 或未登记清单的 Mac 可以连接已在设备端该端口运行的专用 Runner。

   ```sh
   .venv/bin/python scripts/register_ios_touch.py "/path/to/WebDriverAgent.xctestrun"
   ```

3. 若 Mac 提示「WDA 描述文件已过期」，请用 Xcode 更新该 Runner 的签名，在设备上验证信任，
   并用上面的命令登记新清单。ADBLab 只检查本机待启动产物的有效期，不会自动登录开发者账号或续签。
   已在运行的空闲专用 WDA 仍可复用。
4. 按窗口提示处理开发者信任、签名或已有测试会话占用后，单击画面重连。输入通道暂不可用时仍可继续观看。
   若原 WDA 会话中断，下一次输入会尝试重连。新建会话后请按提示重新点选输入框并输入，旧文字不会重发。
   普通预览窗口按首帧和旋转后的画面比例调整大小，提示文字单独占高。

Windows 切换到 QuickTime 采集配置后，某些驱动组合只能由采集组件访问手机。ADBLab 的点击通道
需要系统 Apple 移动设备服务仍能通过 USB 识别同一设备。如果此时只有画面、窗口提示「触控连接不可用」，
请在镜像运行期间检查该设备是否仍出现在 `idevice_id -l`。有关驱动行为，见
[iPhoneMirror 的 USBMux 接口说明](https://github.com/RayrenSX/iPhoneMirror/blob/v1.8.5-pre7/docs/USB_TOUCH_BRIDGE_USAGE.md)。

若设备已显示而预览失败，先检查设备信任状态，再按所在平台检查采集权限、采集源或驱动。
Windows 的 USB 视频使用第三方实现，兼容性需要按具体系统、驱动及 iOS 版本验证。
