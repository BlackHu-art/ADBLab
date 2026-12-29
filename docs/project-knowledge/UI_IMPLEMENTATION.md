---
status: current
last_verified: 2026-12-29
related: [ARCHITECTURE.md, MODULE_MAP.md, BUSINESS_FLOW.md, RISKS_AND_DEBT.md, ../guides/OPERATION_RESULTS.md, ../guides/TESTING_GUIDE.md]
---

# UI 实现与接入方式

本页记录当前 Python / PySide6 Widgets / PySide6-Fluent-Widgets 界面的构成、共享呈现机制和
接入边界。页面主要由 Python 构造 QWidget 与 Qt 布局，局部使用 QSS 和 QPainter 定制绘制。
它不是新的视觉设计稿，也不把所有页面描述为已经完全统一。

可见功能、设备目标与业务流程以 [BUSINESS_FLOW](BUSINESS_FLOW.md#workspace-路由目录) 为准；
对象归属、线程和关闭以 [ARCHITECTURE](ARCHITECTURE.md) 为准；尚未统一的实现只在
[UI 优化账本](RISKS_AND_DEBT.md#ui-一致性与体验优化)维护。库版本及来源规则见
[DEPENDENCY_MAP](DEPENDENCY_MAP.md#fluent-运行时来源边界)。

## 1. 主窗口与页面组合

[MainFrame](../../gui/main_frame.py) 继承 FluentWindow。`_init_panels_steps()` 将全局设备栏与
`stackedWidget` 放入同一个 `workspaceSurface`，共用内容材质；页面外壳不再各自填一层不透明底色。
左栏使用语义路由，不能由左栏项目数推断物理 QWidget 页数。MainFrame 中宿主内部的功能导航隐藏，
独立使用宿主时仍保留这些接口。

标题栏高 36px，左上角的侧栏开关始终可用，右侧 ADBLab 固定为 12pt，保留系统缩放、拖动和双击。
顶部开关隐藏或恢复整列，隐藏时正文占满窗口宽度。下方三横线独立切换 42px 图标栏与图文栏。
图文栏从 152px 起按字体和译文扩展，始终与正文并排，切页时保持展开。
未手动切换时，窗口达到 1120px 默认展开，较窄时显示图标栏。手动选择在当前窗口内保留。
主题入口展开时显示图标和将要切换到的「浅色」或「深色」，收起时保留图标，整行可点击。
主窗各页标题、操作行和正文共用 [WORKSPACE_INSET](../../gui/styles/tokens.py) 的 20px 水平留白。
首页横幅内的常用工具距顶部 16px。

[NavigationWidth](../../gui/widgets/navigation_width.py) 在 Windows 上固定主窗口的位置和尺寸，
图文栏开合只改变窗口内部占宽。过渡时按原始像素裁切较宽一侧的正文画面，避免逐帧缩放文字和图标。
其他平台手动切换时，普通窗口左侧空间足够且允许定位才向外展开，保持右边缘和正文位置。
收起只归还实际增加的宽度。只拖高、最小化或最大化不会改写原宽度，手动改宽或恢复尺寸采用新值。
贴边、最大化、全屏或 Wayland 下也保持窗口边界不动。正文控件按最终宽度排版一次。
临时画面只在内存中保留，结束、中断、切页、换主题或隐藏时释放。
超大画面、样式禁用动画或无法取得画面时沿用实时布局。

macOS 从源码运行时，主窗每次最小化都会取一次当前页面预览，在程序坞缩略图的右下角显示
当前配色的 A 图标。还原时释放自定义预览。打包启动时由 macOS 管理窗口缩略图。

```mermaid
flowchart TD
    Main[MainFrame] --> Nav[Fluent 左栏与当前路由]
    Main --> Surface[workspaceSurface 共用材质面]
    Surface --> Bar[DeviceContextBar 页面标题和设备入口]
    Surface --> Stack[stackedWidget]
    Stack --> Fixed[Home / Tasks / Settings]
    Stack --> Hosts[Devices / Apps / System 宿主]
    Hosts --> Overview[概览与复用业务面板]
    Hosts --> Registry[FeatureSessionRegistry]
    Registry --> Pages[按设备和代次缓存的内嵌功能页]
```

页面名称、设备模式不在这里另建路由表；下面仅说明渲染与容器的实现分工。

| 页面组 | 主要实现 | 容器与内容组织 |
| --- | --- | --- |
| 首页 | [HomePage](../../gui/pages/home.py)、[HomeBanner](../../gui/widgets/home_banner.py) | ScrollArea 中放功能入口与摘要；不显示操作设备选择区 |
| 设备列表 | [DeviceHubPage](../../gui/pages/device_hub.py)、[DeviceConnectionPanel](../../gui/widgets/device_connection.py) | 同一滚动区承载设备卡、连接区与投屏设置；页头的设置和连接按钮在卡片上方展开内容 |
| 应用与诊断、系统工具 | [AppPanel](../../gui/panels/app_panel.py)、[SystemPanel](../../gui/panels/system_panel.py)、[AdaptiveCategoryStack](../../gui/widgets/category_stack.py) | BasePanel 工厂和开放内容分区组成表单；主宿主负责页面滚动与宽度 |
| 设备列表内的投屏 | [RemotePanel](../../gui/panels/remote_panel.py)、[设置表单](../../gui/panels/remote_panel_form.py)、[参数旋钮](../../gui/widgets/remote_parameter_dial.py)、[投屏侧栏](../../gui/panels/remote_panel_dock.py) | 主页面常显逐台镜像操作，设置可折叠；设备按键与手势由对应投屏侧栏或便携工具栏提供；不进入按设备创建的 registry |
| 应用管理、文件管理 | [AppManagerPage](../../gui/features/app_manager/page.py)、[FileExplorerPage](../../gui/features/file_explorer/page.py) | 工具栏与主列表；列表保留自身滚动、选择、右键和传输/批次反馈 |
| 实时日志 | [LiveLogcatPage](../../gui/features/logcat/page.py)、[表单与日志视口](../../gui/features/logcat/form.py) | Android 按包名筛选，iOS 可选择已安装应用、读取前台应用或手输进程。两者共用等级筛选、关键词查找、换行、跟随和空态。采集按钮原位切换状态。保存图标导出筛选结果，有关键词时仅保存命中行。[设备操作](../guides/LOG_EXPORT.md)与五个图标同排，窄窗先隐藏按钮文字，再用原生溢出菜单 |
| 性能采集 | [PerformancePage](../../gui/features/performance/page.py)、[采集状态](../../gui/widgets/performance_sessions.py) | 配置、当前设备会话、指标/输出与归档入口分别组织；多选目标不等于自动批量启动 |
| 截图与屏幕 | [ScreenshotPage](../../gui/features/media/__init__.py)、[查看器](../../gui/features/media/ui.py) | 顶部复用截图/录屏工具，图片操作栏位于伸展画布下方；释放时归还共用工具及其原内距。文本输入位于应用与诊断页 |
| 任务中心 | [TaskCenterPage](../../gui/pages/tasks_page.py)、[时间线](../../gui/widgets/task_table.py)、[协调器](../../gui/task_feedback.py) | 按日期分组，用真实控件增量更新卡片。页头只提供文字搜索，卡内展开共享结果 |
| 设置与关于 | [SettingsPage](../../gui/pages/fluent_pages.py)、[About](../../gui/features/about.py)、[ADB 设置卡](../../gui/widgets/adb_client_card.py) | 设置卡组置于页面滚动区；字体、主题和运行时探测各走自己的更新入口 |

`gui/features/` 是内嵌功能的公开入口。实现放在 `gui/dialogs/` 并不意味着它会打开独立 QDialog；
真实 QWidget 类型、父对象和会话工厂决定窗口形态。功能页创建与重挂需先明确 parent/隐藏状态，
再交给宿主显示，避免第一次选择设备时短暂成为顶层窗口。

主窗口通过 `TaskFeedbackCoordinator` 连接失败提示、任务定位、会话来源与导航图标。
`TaskCenterPage` 自身持有唯一的 ActionResultView 和 RunResultsWidget。阅读器挂在选中的卡片内，
切换任务或移除卡片前归还控件，不随卡片销毁。主窗口不创建右侧覆盖层或注册外侧点击拦截。
只有显式传入 `external_details=True` 的独立宿主保留外部阅读器接口。

导航状态由
[TaskNavigationButton](../../gui/widgets/task_navigation.py) 在原导航图标区域绘制，保留父控件的
选择、背景、字体及紧凑模式。活动数来自任务页的未筛选投影，包含尚未释放的持续会话。
普通短操作、启动、停止及收尾显示旋转环；镜像批次全部就绪且准备排空、Logcat 或性能采集稳定
运行时，图标显示完整静态强调色环和活动数。混合批次仍有准备、连接或实际排空时继续旋转。
隐藏、最小化及关闭会停止呈现时钟。状态动画只刷新图标、环及角标区域，相同快照不触发
重复绘制；主题和字体变化仍刷新完整导航项。

任务中心的短提示复用 [show_toast](../../gui/notifications.py)，用稳定请求身份定位。
主窗口切换页面、隐藏、最小化或关闭时清理该提示。
阅读器的可选宿主动作门禁不更改业务
enabled 状态，也不拦截后台记录、选择或正文更新；独立使用阅读器时保留原动作入口。
按钮同时核验按下与激活资格，关闭会撤销未完成的激活；阅读身份切换也使旧正文动作与菜单
失效。正文菜单沿用 Fluent 选择复制，关闭时收起并撤销旧菜单动作，重新展开不会恢复它们。

卡片使用 `enable_full_results()` 直接展示正文。普通操作按提交时间、耗时与会话范围展示元信息。
[逐项结果](../../gui/widgets/task_card_results.py)按作业身份切换当前输出，窄窗自动改为单列。
查找、复制全文与导出图标位于正文上方。点击放大镜才显示查找框，正文中的回车和方向键
不触发卡片开关或跨卡片导航，查找框中的 Esc 优先结束查找。
图标复用原按钮及手势校验，支持提示、辅助技术和键盘操作。短正文按实际换行收紧，长正文在
有界文本视口内滚动。宿主正文采用局部文档表面，去掉重复输入框底板和边线；退出宿主模式或
恢复可编辑状态时交还原材质，不改变文档、选区和滚动位置。已保存的参数和生成文件就地可见，
默认参数的归档仍可载入。
独立、诊断与兼容行内阅读器沿用各自默认呈现。状态徽标、工具焦点及自身底板随主题与强调色
原位刷新；界面、日志正文及参数分别沿用 UI、LOG、MONO 字体角色。
宿主阅读器的重复信息收敛规则见[操作反馈](../guides/OPERATION_RESULTS.md#通知规则)。

## 2. 材质、主题、强调色与字体

### 材质与颜色

- [BaseStyles / ThemeMixin](../../gui/styles/theme.py) 管明暗主题、强调色和应用色板；
  [tokens](../../gui/styles/tokens.py) 提供尺寸等基础值。页面使用语义颜色，不把一次计算的颜色
  当成永久状态。主题、强调色、字体是不同更新来源。主题切换在 Fluent 重建前公布目标明暗，
  暂缓顶层窗口绘制，完成 QSS、应用色板和项目回调后恢复，异常出口同样恢复原绘制状态。
  这避免原生 PaletteChange 回调重申旧的云母明暗；全量 QSS 重建本身仍有计算耗时。
- 「设置 → 个性化 → 主题色系」通过[六款 A 图标](../../gui/widgets/theme_presets.py)直接单选。
  图标保持透明，选中项下方显示同色圆点，卡片说明显示名称。连续点选只应用最后一次选择。
  主题色系同步更新强调色、运行中的应用图标和主窗口图标，下次启动显示对应静态 A。
  旧版自定义色继续生效，沿用原色图标且不勾选预设。恢复默认设置后选中原色。
- [window_effects](../../gui/window_effects.py) 管 Windows 窗口材质；
  [material](../../gui/styles/material.py) 根据实际宿主同步控件材质，覆盖延迟创建和重挂。
  主窗口类约定正文始终使用实色，卡片和[阅读框](../../gui/styles/reading_surface.py)无需在
  每次窗口重绘前重新查询材质。主题与强调色走各自的信号，重挂至可变宿主后恢复宿主检查。
  设置中启用云母不等于每个平台、每个窗口都已启用原生云母。
- [主窗口](../../gui/main_frame.py)只在标题栏和导航显示系统材质。Windows 11 使用云母，
  macOS 使用[原生窗后磨砂](../../gui/macos_window_material.py)，两者都叠加 65% 正文色。
  关闭或无法应用材质时使用窗口实色。macOS 遵循系统「减少透明度」设置。
  macOS 的关闭、最小化和缩放沿用系统按钮。窗口显示、缩放和状态改变后，按当前标题栏中线
  换算原生坐标，校正按钮所在视图和悬停范围，保留系统点击行为。
  Windows 11 外边框跟随应用主题，标题栏按键在普通窗口居中，最大化或全屏时贴顶。
- 主窗口设备栏和页面共用实色 `CONTENT_BG`，浅色为 `#F3F5F8`，深色为 `#181818`。
  浅色窗口底色略深，面板和输入框略亮。普通按钮和未聚焦的可编辑单行输入框使用浅色交互底色，
  强调色、危险操作、键盘焦点和禁用反馈各自保留。[内容区边缘](../../gui/widgets/workspace_edge.py)
  在页面上方绘制左下、左上、右上三个等半径圆弧，用半逻辑像素的细线连接顶部和左侧边缘，滚动时轮廓固定。
- [普通卡片和设置卡](../../gui/widgets/material_card.py)在主窗口沿用 Fluent 的原生底板和交互态。
  仅允许正文透出材质的独立云母窗口使用 `CARD_MICA_*`。独立菜单按宿主的原生云母状态判断。
  [首页横幅](../../gui/widgets/home_banner.py)和设置页在浅色主题以 20% 不透明度绘制背景图，
  包括用户自选图。深色主题保留原有绘制强度。主题切换时复用原图和卡片，保留焦点与操作目标。
- 文件管理、应用管理、实时日志和性能采集的未选设备空态共用
  [\_NoDevicePage](../../gui/pages/workspace_features.py)，以透明容器直接承接共享内容面，不再叠加
  卡片底色和边框。居中的操作按钮按在线候选显示“选择设备”或“前往设备列表”，与提示文字一起保留在功能页内。
  会话关闭后的设备选择见[统一操作设备入口](../guides/OPERATION_RESULTS.md#统一操作设备入口)。
- 主导航显示时在窗口布局中占位，沿用外框的材质与圆角，不再叠加窄窗浮层。
  关闭额外 Acrylic 截图模糊，云母不可用时按宿主实际材质回退。`test_navigation_rendering.py` 覆盖深浅主题往返、菜单文字与背景
  实际绘制、Mica 回退及禁止重复模糊，离屏像素检查不能代替原生 DWM 验收。
- 投屏侧栏和更多面板通过
  [RemoteToolbarMaterial](../../gui/widgets/remote_toolbar_material.py) 独立申请 DWM 背景，
  跟随主宿主实际云母开关及深浅主题；原生调用成功后才让 Qt 表面透出材质。
  不支持或应用失败时保留主题底板。工具窗继续不抢焦点，DWM 可按非激活状态显示实色后备，
  不通过伪造激活状态维持纹理；材质切换不重建按键或改变会话目标。
  [工具栏表面](../../gui/widgets/remote_toolbar.py) 在云母下保留约 1/255 的非零透明度，
  避免 Windows 分层窗口把完全透明的按键空白区当作鼠标穿透区域；不能用纯透明 QSS 替代。
  命中验证使用真实原生窗口及 `WindowFromPoint`，不能只向 Qt 控件直接投递点击。
  Android 与 [iOS 预览](../../gui/workers/ios_mirror_preview.py)共用侧栏的圆角表面、按钮样式和贴边位置计算。
  iOS 工具窗由本机预览窗口直接拥有。在 macOS 上两窗同时交给 AppKit 建立父子关系，由系统同步移动；
  Qt 负责首次定位。后续换边、改高与工作区限位使用同一贴边规则，按原生屏幕坐标校正。
  侧栏默认与镜像顶部对齐、零间隙贴边，右侧不足时切到左侧。
  按钮沿用主窗口 `FontRole.UI` 和 `BaseStyles.control_height()`，图标为 16 个逻辑像素；
  字号变化会重算侧栏和已打开的更多面板，恢复字号后可缩回，DPI 仅由 Qt 换算。
  附着模式控件保留原有 Tab 焦点资格，鼠标不转移宿主焦点，避免菜单关闭或应用切回时
  Qt 尝试激活拒绝焦点的工具窗；便携模式保留正常的鼠标及键盘焦点。
- [ContentSection](../../gui/widgets/content_section.py) 保留 HeaderCardWidget 的布局接口，
  绕过结构卡片底板和边框绘制，使用标题与留白组织内容。它不要求子按钮、输入框也全部透明，
  也不替代需要常驻边界的交互卡片；章节之间的分割线由消费页面布局决定。
- [reading_surface](../../gui/styles/reading_surface.py) 管只读正文和详情。文档模式或允许正文
  透出云母的宿主使用透明底板，其他场景沿用普通 Fluent 表面。切换材质保留选区和阅读位置。可编辑输入
  保留输入底板。应用主列表和 Logcat 另有局部材质控制器，不宜用整页 QSS 覆盖它们。
- [combo_menu](../../gui/styles/combo_menu.py) 只在适用宿主给普通参数下拉选项使用 Acrylic 底板；
  能力不足时使用原菜单，背景处理失败时同一菜单回退为可操作的实色底板。设备选择使用页内
  QWidget，与普通参数下拉菜单是两类交互。
  普通和材质菜单共用 [combo_menu_motion](../../gui/widgets/combo_menu_motion.py)：沿用原弹出方向、
  终点及裁剪，首帧绘制后使用局部时钟推进。标准选项的蓝条随悬停或键盘候选滑动，确认前不提交值；
  滚动时蓝条跟随内容坐标，关闭、隐藏和最小化停止时钟。禁用动画时直接落实终点，自定义绘制保持原样。

### 字体更新

[TypographyManager](../../gui/styles/typography.py) 是字体配置的唯一状态源，提供
`UI / UI_SMALL / TITLE / MONO / LOG` 角色。`apply()` 更新 QApplication 默认字体，再按变化发送
`ui_font_changed`、`log_font_changed` 和 `fonts_changed`；字体设置字段见
[DATA_FLOW](DATA_FLOW.md#设置字段)。

默认界面字体取自 Qt 系统建议，用户指定字体不可用时回退到系统字体。中西文回退列表只加入
当前已安装的字体，避免 macOS 请求缺失的 Windows 字体或反向请求。应用字体生效时同步
Fluent 的字体族配置，使其显式 QFont 和 QSS 使用相同列表；同步只修改进程内状态，不另写配置。

界面字号选择 Auto 时，从 Qt `GeneralFont` 读取系统 pt；系统只提供像素字号时用 `QFontInfo`
解析为 pt。自动结果在支持的 8–22pt 内保留小数，无有效系统字号时回退 12pt；手动整数与输出
字号保持原规则。`QFont.setPointSizeF()` 及兼容字体工厂均保留小数，标题加 4pt、次级说明减
1pt 并沿用角色边界。Auto 在启动或重新应用设置时解析，不从已覆盖的 QApplication 字体反推。
设置原始模式与旧值保留规则见[设置字段](DATA_FLOW.md#设置字段)。

字号始终使用逻辑 pt，不额外乘 DPR 或 `ui_scale`。Qt 负责跨屏像素换算，主窗已有的屏幕切换、
逻辑 DPI、可用区域及响应式 DPR 事件重新规划实际控件度量；不因跨屏覆盖用户保存的字号或
首选窗口尺寸。真实多显示器效果仍需在对应平台实机核对。

应用默认字体负责未显式设置控件的继承。已经调用 `setFont()`、设置字号 QSS 或自行绘制文字的
控件，需要在相应信号中重新应用角色，同时刷新字体度量相关的行高、列宽或省略位置；不能仅靠
一次构造时 `setFont()` 宣称支持热更新。通用入口为
[apply_font_role / apply_label_role / set_fluent_font_rule](../../gui/styles/fluent.py)；
`apply_font_role()` 只执行当次设置，不自动为控件订阅字体变更信号。
侧栏和性能页在一次字体刷新中按用途各解析一次字体。下次设置变化重新解析，隐藏页面、
已移到工作区的控件和可见页面同步更新。局部加粗、字号等调整只作用于控件自己的字体副本。
`control_height()` 根据实际字体度量计算最小高度，避免字号改变后仍锁死原高度。

主导航由 [MainFrame._sync_navigation_typography](../../gui/main_frame.py) 同步显式设置字体的
Fluent 叶子控件及主题入口。字体改变、导航形态提交和动画结束时重新度量行高、展开宽度；
展开动画中改字号同步更新动画终点，收起仍保留紧凑宽度。沿用原导航项、路由和选中状态。

文件管理的路径标签使用 UI、底部状态使用 UI_SMALL；文本预览的两个保存按钮在初建和字体变更时
同步角色字体与最小高度。刷新保留当前目录、手动列宽、列表选择以及预览文档、修改状态和光标位置。

字体 QSS 通过 `adblabFontQss` 与焦点、危险态、禁用材质合成。单独覆盖控件全部 QSS 可能丢失另一个
机制，现有页面刷新时应复用这些合成入口。语言与显示缩放需重启生效，字体、主题和强调色的更新
不应通过销毁持有任务的页面实现；语言资源安装见 [i18n](../../gui/i18n.py)。

## 3. 按钮、输入、图标与焦点

| 场景 | 现有公共入口 | 调用方仍需负责 |
| --- | --- | --- |
| 普通/透明/主按钮 | [configure_button](../../gui/styles/fluent.py)、[BasePanel 控件工厂](../../gui/panels/base_panel.py) | 选择合适按钮种类，投影业务 enabled/checked 状态；配置函数不接管业务状态机 |
| 输入、参数下拉框 | `configure_fluent_control()`、[StrictIntComboBox / StrictIntLineEdit](../../gui/widgets/preset_spin_box.py) | 标签和输入关联、合法值检查、可操作错误提示及提交时再次校验 |
| 无文字按钮 | `set_function_tooltip()`、`configure_button()` | 提供明确的 accessibleName 和动作提示；不能只依赖图标形状 |
| 鼠标无蓝框、键盘有焦点 | `apply_focus_indicator(..., keyboard_only=True)` | 仅给需要该交互的控件显式接入；不能以 NoFocus 或全局删除焦点样式替代 |
| 功能图标 | [get_fluent_icon / ResourceIcon](../../gui/styles/icon_loader.py)、[cached_icon](../../gui/styles/cached_icon.py) | 使用已有语义图标；颜色或功能状态改变时更新图标，不在每次 paint 中重新解析 SVG |
| 临时右键菜单 | [create_transient_menu](../../gui/styles/fluent.py)、[transient_menu](../../gui/widgets/transient_menu.py) | 菜单关闭后释放，但共享 QAction 仍归原页面所有 |
| 命令栏的「更多」菜单 | [WorkspaceCommandBar](../../gui/widgets/transient_menu.py) | 截图、应用管理、文件和实时日志复用原动作。切页或重开时关闭旧菜单，解除临时行的同步并交还焦点，随后释放菜单 |

键盘焦点观察器区分 Tab、反向 Tab、快捷键和鼠标来源，并预留相同边宽，避免焦点框出现时挤动
文案。普通按钮仍有自己的默认焦点策略，不能把设备选择区的 `keyboard_only` 描述为全应用默认。

文件表格也接入公共键盘焦点规则，强调色通过主窗口的后代刷新链更新；点击表格视口时取消键盘
外框，Tab、反向 Tab 或按键操作恢复提示。观察器归表格所有，并同时观察表格视口。对 item view
重新应用已合成的 QSS，不手动调用原生样式的 `unpolish()`，避开 Windows Fluent 表格的样式崩溃路径。

BasePanel 的必填字段通过控件持有的反馈对象使用 Fluent `setError()`，首次用户编辑或提交后才
显示错误，不让初始空字段泛红。非法整数/小数提示范围与精度，必填文本提示补全内容；原因通过该
字段的 tooltip 与 accessibleDescription 提供，不弹出新窗口或改变表单高度。修正输入后恢复原提示，
动态范围变化重新校验，禁用时隐藏错误、重新启用后按当前值恢复。提交仍重新校验所有必填字段，
只聚焦首个错误项；错误反馈不放宽设备准入或发送业务信号。Intent 调试保留自身的校验反馈。

图标缓存按来源、主题色和属性区分，GUI 线程复用有界 SVG 解析器，后台绘图独立解析；保留当前
painter 的缩放、旋转和透明度，不缓存整页云母背景，不替换未知图标或库的全局绘制函数。
应用与主窗口图标通过 [load_app_icon](../../utils/app_icon.py) 选择匹配的高清 PNG，由 Qt 按请求尺寸
和 DPR 缩放；PNG 缺失或无法解码时回退 ICO。加载器不依赖 Fluent，保持启动首帧前的导入边界。
文件浏览器是有意保留的例外：[file_explorer_icon](../../gui/features/file_explorer/list.py) 使用 Qt
原生 SVG 图标，避免 Windows 退出阶段的 Python QIconEngine 生命周期问题；主题变化时由页面
`_refresh_icons()` 重绑定，不应为统一缓存而移除该兼容路径。
Logcat 的“跟随/换行”使用 [LogcatReadingButton](../../gui/dialogs/live_logcat_controls.py) 局部绘制：
QAction 保存状态，开启时图标使用应用强调色，文字和底色沿用普通工具按钮，不绘制底部指示线。

## 4. 页面边界与响应式布局

[WorkspaceSectionPage / GalleryPage](../../gui/pages/workspace_containers.py) 将滚动容器铺到内容区边界，
阅读留白由内部 wrapper 承担。主列表、日志和图片画布保留专用滚动边界；不能为对齐文字同时把
滚动轨道向内缩，也不能把横向溢出简单统一为始终隐藏。

普通正文页、任务中心和设置统一使用 8px 顶部留白。任务中心不显示设备栏，固定页头的
字体与左右边界沿用设备任务页头。窄窗或大字号将搜索框移至标题下方。仅有搜索词且存在匹配时
显示记录统计。没有匹配时提供清除搜索入口，空列表使用居中图标、标题和说明。
任务较多时由时间线独立滚动，轨道贴齐工作区右边缘，卡片与页头搜索框右对齐。
如果窗口过矮，连统计和最小列表高度都放不下，外层也需要滚动。此时将卡片右侧留白移到
列表外侧，使两根滑块各自可拖动。恢复高度后，时间线轨道重新贴边。
时间线使用单列真实控件，避免创建原生表格的行列辅助对象。左侧节点和连线独占一列，
与卡片分离，展开时连线延伸至详情底部，跨日断开。任务名称和时间在卡内并排显示。
搜索和定位使用完整任务顺序。时间线用各行的测量高度计算滚动范围，只为视口附近的任务
保留一组有界的卡片控件。快速翻页时，测试归档和已确认成功的普通操作可复用闲置卡头。
实时任务、可取消或停止的记录、未读异常、展开项、选中项和正在交互的控件保留原身份。
换绑前丢弃旧输入，菜单打开时暂停复用。
Tab 按当前记录顺序穿过卡头和展开内容。页面隐藏时不批量创建卡片。
后台新增记录时，优先保持正在阅读的展开项、焦点项或首张可见卡片的位置。停在顶部仍能看到
最新记录，拖动滑块时由用户控制位置。修改搜索词从第一条匹配开始，清空搜索也回到顶部。
卡头时间标签接收悬停提示，点击仍交给卡片。普通操作和归档报告的完整时间段由
`TaskCenterPage._dated` 生成，供悬停、辅助说明和日期搜索使用。卡内详情保留耗时，
独立报告和外部阅读器保留时间段与状态。
展开区沿用卡头已有的底部留白，详情分组之间留 4 个逻辑像素。设备结果按有无错误说明
为一行或两行文字分配空间，同排卡片等高。归档摘要和参数随实际内容和字体收紧，
超过原有高度上限时在正文内滚动。收起时的卡头、独立报告页和外部阅读器的间距不变。
任务卡复用首页 `MaterialCard` 的背景、悬停动画和圆角。任务与设备卡均无描边。
选中时只强调左侧的空心时间线节点，卡片底色保持不变。
当前设备用图标和名称强调，键盘焦点有额外提示。时间线节点、任务状态和设备结果共用状态图形和配色。
任务状态控件为图标和文字分别划定绘制区域。图标占 15 个逻辑像素，与文字间隔 5 个逻辑像素。
文字省略和裁切共用同一区域，不依赖标签的内容边距。
标题和说明沿用 UI 与 UI_SMALL 字体角色。macOS 系统字体在常用字号下整行减轻一档字重。
长名称保留完整提示与可访问名称，窄窗将状态及停止动作换行。卡片内部的取消和停止按钮沿用
按下时的原任务身份与运行版本。选择卡片后按需滚动，收起时将阅读器内的焦点交还标题。
主窗口业务宿主与设备栏底部不再叠加留白。
首页头图保持贴顶，设备列表工具栏与设备列表之间保留 4px 间距。勾选框、摘要、详情、分隔线和空态沿用页头左右边界。
连接表单、投屏设置与设备行的分隔线共用正文全宽。边缘按钮按外框对齐，保留 Fluent 按钮两侧的文字内距。

主窗口首次显示时，先同步导航占宽，再通过与切页相同的布局收敛入口提交当前页的真实几何。
导航和首页卡片均在首帧前完成排布，不依赖零延时回调在绘制后修正；后续缩放仍沿用响应式协调。

应用管理和文件管理嵌入工作区时，主列表的右边界与主窗口内容区对齐；筛选、路径、命令和状态
行单独保留阅读留白。应用主列表的左边缘、文件管理的首个可见图标、表头文字及状态文本与标题在
20px 处对齐。文件页为按钮点击区和表格内距向左预留 10px，表头跟随数据列左对齐。
视口和表头右侧保留 20px，右侧轨道继续贴边。局部样式由应用列表材质、文件列表焦点入口合成，主题和字体刷新
不覆盖内容留白。两页嵌入内容的上下外距统一为 8px，底部保留适度留白，其余高度交还列表。
独立页面沿用原有边距，详情或预览打开后，列表滚动条仍归属自身分栏。
可见 Fluent 覆盖轨道保留组件自身的边缘间隔，不能用隐藏的原生滚动条几何替代对齐检查。
文件列表不再为类型、名称和修改时间弹出重复内容提示；类型的无障碍描述、排序以及工具按钮、
预览按钮和目录读取错误提示仍保留。

截图页同样使用左右 20px、上下 8px 阅读留白。借入截图/录屏卡时暂时清除卡片内距和标题分隔，
避免顶部重复留白；画布使用剩余高度，添加图片等操作位于底部。画布和圆点分页仅在键盘操作时
显示焦点边框，分页高度包含边框以保持圆点完整。侧栏收起重挂控件前，主窗口按导航实际输入来源
移交焦点，避免鼠标切页被 Qt 的自动 Tab 焦点误画为键盘操作；正常 Tab/反向 Tab 提示保留。

响应式表单沿用三层实现：

1. [responsive_layout](../../gui/widgets/responsive_layout.py) 用 `LayoutContext / ItemMetric /
   WidthPolicy / GridMode` 做纯布局规划；实际字体、可用宽度和控件语义决定换行与列数。
2. [ResponsiveGridBinding](../../gui/widgets/responsive_binding.py) 度量真实 QWidget，缓存最近规划；
   位置与列数不变时原位更新尺寸和 stretch，避免重复摘除、重挂控件。
3. [ResponsiveCoordinator](../../gui/widgets/responsive_coordinator.py) 合并事件并在有界轮次内收敛。
   [layout_settle](../../gui/widgets/layout_settle.py) 在页面成为当前页、首帧绘制前，同步落实宿主
   几何及共享响应式计划；剩余变化由协调器继续有界收敛。展开过渡期间暂停相关响应式重排，
   结束后再处理积累的变化，避免动画与布局相互触发。

[window_layout](../../gui/window_layout.py) 与 [ScreenAdapter](../../gui/screen_adapter.py) 分离用户
首选窗口尺寸和当前屏幕约束。临时受限屏幕的裁剪不应覆盖用户首选尺寸。
[FramelessResizeController](../../gui/widgets/frameless_resize.py) 为可见覆盖滚动条让出输入热区，
并合并滚动条及祖先几何事件的遮罩计算。

[设置页](../../gui/pages/fluent_pages.py)将[背景图](../../gui/widgets/home_banner.py)固定在滚动视口底层，
默认图和渐变贴顶绘制，高度取同宽首页「常用工具」横幅的布局测量值。各分组的半透明设置卡沿用原有字号、
间距与自适应布局，在背景上滚动。背景不接收鼠标或键盘输入。
在「设置 → 个性化 → 页面背景图」选择本地图片后，首页和设置页共用这张图。自选图等比居中裁切，
在设置页铺满整个可视区域。点击「恢复默认」切回顶部横幅。[用户图片存储](DATA_FLOW.md#文件型存储)
使原图片移动后仍可使用。
[配色预览](../../gui/widgets/theme_presets.py)先显示可选择的主题色样。共享线程池按顺序读取六张
内置图片并缓存 256px 缩略图，界面线程接收后替换对应色样。单张读取失败时沿用原图标回退，
关闭时取消后续解码并忽略排队结果。应用、启动窗和打包资源仍使用高清原图。

设置页记录最近布局的实际视口宽度，纯高度变化不再遍历
普通设置卡。实际宽度变化和文案、字体、主题等显式刷新仍执行重排，不能只按宽度缓存所有内容变化。
版本检查卡按说明中实际回退字体的单行高度预留四行空间，避免未换行的状态文字因末行字形不同
改变卡高和按钮位置；窄列的自然换行高度仍保留。
[设置卡布局](../../gui/widgets/setting_card_layout.py) 在测量标签前完成 `ensurePolished()`，让新建
路径标签首次使用最终字体度量，避免展开诊断或二维码后才改变原始卡片高度。
正文容器由卡片和滚动视口约束，不再额外扣除窗口安全区；避免 macOS 为视口外正文加入
超过卡高的底部边距，导致首次滚入时标题和说明重叠。外层窗口安全区仍由宿主管理。
「支持作者」由独立标题行和下方二维码裁剪区组成，展开、收起沿用平滑高度动画。二维码的专用
高度回调先同步本卡、关于分组及页面滚动范围，不按旧卡高提前激活祖先布局，避免 macOS 原生
窗口漏画整个关于分组；其他设置卡不参与逐帧重排。二维码从现有收款图片裁出码区并补白色静区，
不展示装饰框或收款页文字。

[应用管理顶部区域](../../gui/features/app_manager/form.py) 按共享网格列及跨列控件的最小宽度
选择行数；极窄视口中摘要独占一行。选择计数的最小宽度改变时重新规划，保持计数、筛选与刷新入口可达。

## 5. 设备选择、连接与展开

[DeviceContextBar / DevicePicker](../../gui/widgets/device_context_bar.py) 消费现有设备与会话快照，
不重新建立设备状态源，也不为展示字段额外执行 ADB。候选行复用同一布局，采用共享列宽、单行
省略和右侧状态/操作区域；单选、多选、五行高度及极短窗口上限的准确规则统一见
[操作设备入口](../guides/OPERATION_RESULTS.md#统一操作设备入口)。
设备栏移入工作区后，以当前宿主的尺寸变化重新计算展开高度。页头自身调整尺寸时只处理横向
压缩，避免在同一轮父布局内重复分配高度，导致缩小窗口后正文消失。

设备选择、[连接面板](../../gui/widgets/device_connection.py)、
[Android 投屏设置](../../gui/panels/remote_panel_form.py)和[设备详情](../../gui/pages/device_hub.py)
分别持有自己的裁切动画。内容保持自然布局，外层改变可见高度。快速反向从当前位置继续，
收起后的可交互性与焦点链必须同步。MainFrame 聚合这些过渡和导航宽度动画，最后一个结束后
才恢复工作区规划。设备列表展开期间只更新局部高度和滚动范围，保留阅读位置，不自动跟随底部。
关闭期间晚到的导航动画状态只更新记录，不重新启动已停止的布局计时器。

按下连接按钮时排队准备隐藏的表单，只有确认点击才展开和启动扫码。移出按钮取消点击时不会发起配对。
连接区首次展开按完整布局测量页签和表单高度，历史未改变时复用已有地址行。
扫码失败时，原因和重试操作替换扫码步骤，沿用相同
宽度与字号下的正常扫码高度。较长的提示和续连表单按实际内容增高。IP 连接历史按按钮完整高度计算
滚动范围，最后一行滚到底时可完整点击。连接操作按钮点击后获得焦点，仅键盘聚焦显示焦点框。

视觉动画不承担业务取消：收起连接区即使仍在播放动画，也要立即失效请求、清理秘密并请求取消。
扫码、配对码和 IP 的成功/失败/取消状态与高度策略见
[连接设备流程](BUSINESS_FLOW.md#2-连接设备与读取信息)。

[性能采集表单](../../gui/features/performance/form.py)优先按自然宽度将文字与选项同行摆放。
空间不足时标签独占一行，仍超宽时按原字号换行。操作和复选框按完整点击区域重新分配空间，
不重建控件，保留键盘焦点与勾选状态。

Monkey 参数使用同一局部动画时钟平滑改变
外层裁切高度，开关下方的留白也归裁切内容所有，首尾显隐不额外增删布局间距。
内部字段保持自然布局；快速反向从当前高度继续。收起立即禁用字段并移出编辑焦点，
保留输入及校验状态；页面隐藏、停用或关闭时停止动画并提交开关对应的终态。
参数帧同步激活到页面边界的祖先布局；页面通过 `workspace_geometry_changed` 通知宿主在同一帧
更新当前页的滚动范围与叠页尺寸，避免旧高度暂时挤压字段。隐藏会话和关闭中的宿主不处理该通知。
窗口变宽或变窄时，采集字段先按新列宽判断是否换行。结果栏按标题、视图切换和两个按钮的
自然宽度一起排布。页面在同一轮布局中更新操作区与结果栏高度，展开的最后一项不会被挤到容器外。

## 6. 滚动、动画与绘制开销

切页淡入期间，正文和滑轨先参与父层合成，采集表单暂时关闭自己的特效，设备勾选框按自身坐标绘制。
否则可能停在暗色首帧或出现控件偏移。淡入结束或中断后，只有能填满底色的区域才声明不透明。
绘制依据见 Qt 的[不透明绘制约定](https://doc.qt.io/qt-6/qwidget.html#transparency-and-double-buffering)
和[特效取图坐标](https://doc.qt.io/qt-6/qgraphicseffect.html#sourcePixmap)。

| 对象 | 当前机制 | 保留边界 |
| --- | --- | --- |
| 普通页面、主导航、像素列表与表格、投屏工具及图表滚动区 | [use_smooth_scroll](../../gui/styles/fluent.py) 停用旧 Fluent 缓动并安装局部 [SettingsWheelScroll](../../gui/widgets/settings_scroll.py)，重复安装复用同一控制器 | 纵向触控板手势按系统像素位移直接滚动，含系统惯性。横向和带修饰键输入保留原处理 |
| 设备列表与内嵌性能采集 | [WorkspaceScrollSurface](../../gui/widgets/workspace_scroll.py) 将正文与右侧轨道分别画在实色背景上。淡入期间允许父层逐帧合成，结束或取消后恢复像素复用。分数像素比下停稳后统一补齐背景和悬停反馈 | 保留原始位移，正文左右各留 20 像素。切出性能页恢复共享滚动区的尺寸与轨道背景 |
| [设备卡片](../../gui/pages/device_hub.py)跨屏显示 | 单行文字按原文、简写、可用宽度和字体复用省略结果。页内共用相同的 Android 禁用操作行。在整像素起点还可复用设备图标、连接图标与未勾选的静止复选框 | 半像素起点和复选框交互态按原控件绘制。设备名、状态、详情、可用按钮和 iOS 操作独立更新 |
| [性能监控](../../gui/features/performance/form.py)分数缩放 | 内嵌页仅复用采集计划和结果工具栏的稳定画面，带上工作区底色再直接复制。编辑、换值、交互和布局变化时重新绘制。空日志提示用界面字体族和日志字号，避免首次翻页时等宽字体临时查找中文字形 | 不缓存实时进度、日志正文和图表。单块预计超过 16 MiB 时直接绘制，离页释放缓存。空提示不写入日志 |
| Fluent 纵向滑块 | 从按下点到当前位置计算总位移，按实际可滑动长度映射到滚动范围。外部定位时同步滚轮目标 | 轨道点击、上下箭头及原生滚动条保留原有行为 |
| 滚动条明暗反馈 | [ScrollHandleFeedback](../../gui/widgets/settings_scroll.py) 让滑块在静止时保持低对比度且可见，滚动、悬停或拖动时提高对比度。停止约半秒后，Fluent 滑块淡回，投屏侧栏切回静止色。淡回中途续滚时正文先移动，下一轮事件再从当前亮度渐亮 | 隐藏后放弃旧反馈。保持原有命中区域和输入步长。实时日志横条仍只在悬停时显示 |
| 普通滚轮续接 | 无回弹阻尼，同向续接位置、速度与时钟；反向清除旧余速，待执行距离限制在一页内 | 外部定位、拖动、范围变化、隐藏和关闭取消旧目标 |
| QPlainTextEdit 和按项滚动视图 | 关闭旧缓动后保留原生步长 | 日志滚条可能使用行单位，不应直接套像素动画；跟随、选区、换行由专用阅读代码维护 |
| 图片画布、菜单及兼容横向工具条 | 使用各自输入与导航规则 | 图片滚轮缩放/翻页不是页面纵向滚动，不强制统一 |
| 主导航与工作区功能切换 | [PageTransition](../../gui/widgets/page_transition.py) 合并同步路由、设备栏与布局提交；关闭 Fluent 位移动画，内容在最终几何上以 320ms OutQuad 从 0.15 淡入到 1 | 共用材质和设备栏不参与淡入，不截取云母背景；重复路由不重播，快速导航从统一起点替换前次过渡 |
| 可选正文与明细展开 | [ContentReveal](../../gui/widgets/collapsible_tools.py) 保持内容完整布局，默认以 240ms InOutSine 改变裁剪高度；中途反向按剩余距离续接 | 性能 Monkey、Intent 高级参数、Monkey 设备明细、投屏设置、远控原因、结果详情、截图信息、二维码和通用折叠区共用；焦点进入时提前展开，收起不清空输入 |
| 设备选择、连接、投屏设置、详情、两张 ADB 设置卡与滚轮缓动 | [FrameAnimation](../../gui/widgets/frame_animation.py) 使用 PreciseTimer 和真实经过时间。QVariantAnimation 仅用于停止态插值 | 屏幕刷新率只决定近似采样间隔，不代表垂直同步或实测帧率。跨屏不重置进度 |

FrameAnimation 停止后撤下对外层窗口和屏幕的监听，下次启动按当前宿主重新绑定。
暂停时保留监听，隐藏、最小化和关闭时停止，终态几何由控件提交。它只弱引用
祖先窗口，不延长外层窗口寿命。没有替换 Qt 或 Fluent 的全局动画，因此不能把“局部高刷时钟已接入”
表述为“所有第三方控件动画已适配高刷”。

页面淡入也复用 FrameAnimation，先暂停在起始透明度，首帧绘制返回事件循环后再推进计时，
避免首帧耗时压缩可见过渡。等待首帧时仍属未结束状态；替换、隐藏、尺寸变化、主题切换和关闭
同时撤销待启动计时器并恢复不透明显示，结束后禁用透明度特效。绘制批次不泵事件、不延迟业务
激活，异常也恢复原绘制权限。Qt 样式禁用动画时直接
提交终态。离屏几何与像素检查不代表 Windows DWM 云母、真实设备负载或高 DPI 实机表现。

当前绘制减负包括静态 SVG 缓存、响应式规划缓存、任务行按快照增量更新、应用列表局部绘制，以及
隐藏性能页暂存日志后在激活时刷新。日志保留、批次渲染和阅读位置由各页面实现，不用减少业务采样
或丢弃有效数据冒充绘制优化。相关消费者分别在
[任务中心](../../gui/pages/tasks_page.py)、[应用行](../../gui/features/app_manager/rows.py)、
[性能日志](../../gui/features/performance/log.py)和
[Logcat 数据流](../../gui/dialogs/live_logcat_stream.py)。

[任务时间线](../../gui/widgets/task_table.py) 在视口宽度相同的记录更新中仅重测变更的卡头。
视口停在顶部时，分次准备可复用的卡片，滚动、隐藏、最小化和关闭时停止准备。缓存按可见行数、
近期操作和额外会话数设上限，离屏回收仍须保护焦点、菜单、未读异常及正在操作的记录。

应用管理的 [AppManagerViews](../../gui/features/app_manager/views.py) 对超过 128 项的快照分批
构建表格及图标视图，每批最多 64 项或约 6 ms；小列表即时完成。每批核对设备及加载请求，离页
暂停、返回继续，关闭或替换快照取消旧批次。筛选和选择仍可更新，完整交付前维持加载忙碌状态，
worker 结束不提前发布成功。行委托读取视图字体，字号变化不逐格写入字体。
应用和文件列表共用单元格样式初始化，保留模型指定的颜色。搜索条件不变时，详情回填只重查
名称变化的图标行。没有搜索词时跳过名称筛选，输入或切换类型仍对两种视图应用完整条件。
[应用搜索框](../../gui/features/app_manager/form.py)点击搜索时只提交已确认的文字，清掉仍由输入法
保管的草稿，防止下次回车追加到词尾。正常选词和键盘输入保留原处理。首字立即筛选，连续追加
输入合并处理，明确提交、清空或关闭页面后取消待执行的搜索。详情回填已经应用最新条件时不再重复扫描。

[性能图表](../../gui/widgets/perf_chart_view.py)按曲线批量写入 `QLineSeries`，使用同一份
抽稀数据计算时间范围及同单位的纵轴范围。序列顺序、图例和主题沿用 Qt Charts。
当前绑定无法批量写入时清除未完成的点，再按原顺序逐点写入。

实时日志的关键词输入框接在「当前应用」之后，空间不足时占下一行。
[页内查找](../../gui/features/logcat/search.py)对已绘制和待绘制记录按行计数，保留上下文，
只在可见区域绘制命中选区。输入关键词或切换命中时才请求定位。切换等级或进程后，
若原记录仍在范围内，则保留命中位置和手动选区。
超过 12,000 行时合并 35 毫秒内的输入，后续按约 3 毫秒分批计数。行数较少但字符匹配
开销较大时，首批约 8 毫秒后也会让出事件循环。新关键词替换旧计数，上一处和下一处的
操作在本轮索引就绪后生效。大小写转换改变字符长度时，命中位置仍按原文定位。
每行保存累计命中数，通过二分查找定位目标行。淘汰旧行时移动起点，定期收回旧前缀。
大批查找每块最多 512 行，文本合计不超过 128 Ki 字符。超长单行、特殊大小写折叠、
内嵌分隔符和待恢复原记录身份的部分沿用 Python 计数。
[应用筛选与关键词](BUSINESS_FLOW.md#5-实时日志)互不覆盖。Android 切换应用时按记录身份移除
旧采集批次中已取消的待显示行，保留正在分批重绘的历史和仍有效的当前命中。
单条记录中的段落分隔符只在显示时转为软换行，确保查找、淘汰与原始记录逐条对应。

Logcat 积压追加、头部淘汰和筛选重建共用分批渲染，每片最多 256 行或 256 Ki 字符，后续片段
经页面计时器交还事件循环。超长单行完整保留，可能单独占用较长时间。
「输出文本字号」卡片同时提供缓存行数。卡片变窄时先收紧间距，再根据实际字体宽度分行，
保留完整标签和下拉箭头。
重建按记录身份恢复阅读点和选区，用户主动滚动或选择优先；历史重绘不计入新日志数。清空、重启、
过滤边界和关闭使旧批次失效，离页暂停显示但继续接收日志。导出从已绘制和待绘制的逻辑可见队列
读取完整结果，不把分批中的半份文档当作完整导出；有待绘制记录时不闪现暂无日志提示。

上述预算限制连续 UI 工作量，不保证单次 Qt 绘制、Python 垃圾回收或超长单行低于目标帧时；
分批也可能增加总完成时间。性能验收应同时记录最长连续片段、总耗时和数据完整性。

## 7. 交互状态、反馈与资源归属

`WorkspaceFeatureHost` 负责无设备/关闭中占位和可见页切换，`FeatureSessionRegistry` 负责按功能、
设备和代次复用页面。`deactivate()` 表示离页，不等于停止后台任务；`request_dispose()` 需要等待
资源释放，停止动作始终绑定原任务设备。契约和关闭信号见
[功能会话与路由](ARCHITECTURE.md#功能会话与路由)，不能用动画结束代替资源退出。

通用操作通过 ActionResults 和 ActionFeedbackPresenter 投影到任务中心的时间线卡片；
Logcat、性能采集、文件列表、截图等页面保留自己的业务内容。提示分级、任务正文、附件和
通知保留规则只在 [操作反馈指南](../guides/OPERATION_RESULTS.md) 展开。

Logcat 空态由采集状态和缓冲区共同决定，在视口内绘制提示，不向日志文档插入占位文字。
清空显示、停止采集和暂无匹配日志是不同状态；按钮与提示不能各自推断一套采集状态。
实现入口为 [LiveLogcatStream](../../gui/dialogs/live_logcat_stream.py) 与
[_LogcatOutput](../../gui/dialogs/live_logcat_form.py)。
空态标题、操作提示及采集状态通过内嵌的简中、繁中、英文词库翻译；日志正文和原始错误不由
界面词库改写。修改提示时同时更新三语言词库及生成资源，并用实际页面验证等待应用、启停、
断开、失败和清空后的提示，不能只检查 `.ts` 中存在字符串。

## 8. 按现有体系接入与验证

新增或调整 UI 时，沿现有调用链选择宿主和组件：先明确设备目标及会话归属，再使用公共控件工厂，
接入字体/主题/材质变化，最后处理几何、滚动和隐藏/关闭。仅当已有机制不能表达业务时再增加局部实现。
固定尺寸并非一律错误：图标、预留候选行与受控工具按钮可以有明确约束，文本可读性仍需用真实字体
度量验证。不能以全局禁用焦点、整页填底色或强制重建页面来解决局部外观问题。

以下是可选的直接验证入口，不表示本页维护时执行过全套 UI 测试；测试选择规则见
[TESTING_GUIDE](../guides/TESTING_GUIDE.md#增量验证策略)。

| 修改边界 | 代表性测试（位于 `tests/`） |
| --- | --- |
| 材质与窗口边界 | `test_navigation_rendering.py`、`test_reading_surface.py`、`test_scrollbar_resize_hit.py` |
| 字体与主题状态 | `test_typography_core.py`、`test_feature_typography.py`、`test_settings_typography.py`、`test_navigation_theme.py` |
| 按钮与键盘 | `test_accessibility_contract.py`、`test_button_tooltips.py`、`test_device_context_bar_presentation.py`、`test_file_explorer_focus.py` |
| 表单错误与原因翻译 | `test_responsive_panels.py`、`test_global_device_context.py`、`test_i18n.py` |
| 设备选择与连接 | `test_inline_device_selector.py`、`test_device_selector_animation.py`、`test_connection_expansion_animation.py`、`test_wireless_pairing_layout.py` |
| 详情与设置展开 | `test_device_details_animation.py`、`test_settings_expand_animation.py` |
| 响应式与滚动 | `test_responsive_layout_controller.py`、`test_page_scroll_integration.py`、`test_page_scroll_edges.py`、`test_app_manager_scroll_edge.py`、`test_file_explorer_scroll_edge.py`、`test_scroll_reflow_efficiency.py` |
| 动画与缓存 | `test_frame_animation.py`、`test_settings_scroll.py`、`test_cached_icons.py`、`test_ui_incremental_updates.py` |
| 会话与空态 | `test_feature_contracts.py`、`test_workspace_feature_host.py`、`test_live_logcat_empty_state.py` |
| 分批交付与取消 | `test_app_manager_population.py`、`test_live_logcat_render_batches.py` |
| 导航字体与同宽布局 | `test_main_window_layout.py`、`test_settings_reflow_efficiency.py` |
| 投屏工具窗原生命中 | `test_remote_toolbar_material.py`、`test_remote_dock_native.py` |

离屏验证适合字段对齐、事件顺序、缓存复用和终态几何；原生云母观感、不同显示器的实际滚动帧时、
触控板输入及真实设备下的交互负载仍需目标环境验证。文档链接检查只证明引用与元数据有效，
不能代替上述行为验证。
