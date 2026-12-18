# 滚动条明暗反馈与依赖告警核对 · 2026-12-18

## 滑块反馈

- `gui/styles/fluent.py` 在共享滚动入口安装 `gui/widgets/settings_scroll.py` 中的
  `ScrollHandleFeedback`。Fluent 复用滑块自身的透明度动画，滚动、悬停、拖动时提高对比度，
  停止后延迟淡回。隐藏时取消计时，实时日志横条继续由原有悬停规则控制。
  Android 和 iOS 投屏共用 `gui/widgets/remote_toolbar.py` 的颜色规则。见 [UI 实现](../../project-knowledge/UI_IMPLEMENTATION.md#6-滚动动画与绘制开销)。
- macOS 下 35 项相关用例分组通过。33 项滚动、主窗与投屏用例使用 Cocoa。日志横条的两项
  悬停测试在 Cocoa 连跑时受真实鼠标移动干扰，保留原断言，在离屏环境复核通过。深浅主题均在
  Cocoa 取样核对静止、滚动、悬停、拖动和离开后的滑块颜色。未在 Windows 或手机实机复测，
  未打包或跑全量。

## 默认分支告警

- 检查时 GitHub 默认分支为 `main@574f0d2b`，五项依赖更新 `106c5848` 仅在
  `origin/ui-design@5e7bdd96`。逐页核对 231 条开放告警，按包名与标题归并为 77 组，
  Pillow、virtualenv、filelock、setuptools 分别为 43、19、13、2 组，每组关联三份清单。
  运行、构建与开发的实际用途见[依赖地图](../../project-knowledge/DEPENDENCY_MAP.md)。
- 四个包在 ui-design 均达到告警页建议版本，python-discovery 是配套更新。未修改默认分支或处置告警。
  后续可单独将五项约束同步至 main，保留该分支的 PySide6 配套版本，验证解析及构建后复核 GitHub 重扫。

核对的清单快照如下，标识为 Git blob SHA-1。

| 文件 | main | ui-design |
| --- | --- | --- |
| `constraints.txt` | `54f6c7d1518ee70cc054cf8617cf6cd846bc08fa` | `bfc614e046ddc289f79b20e380f8c2a55f7f82c2` |
| `requirements.txt` | `b62159aab6781d513879ca18e612b85a033486cf` | `4d0faddb487ded479ec8f8ede543f903b6ba1f63` |
| `requirements-build.txt` | `0985d5290dc578b161a9253186a037c3853f380c` | 同 main |
| `requirements-dev.txt` | `43f13237b5f66b881596e0e4afc34892551320f5` | 同 main |

## 随后单独同步依赖

- 按用户要求向 `main` 推送 `bb6b2218`。仅 `constraints.txt` 的五条版本约束改变，
  新 Git blob 为 `4e7a679294d7ba4c630a2bd86171f6ae59c95957`。保留原来的 PySide6 6.8.1.1、
  三份安装清单和 v3.3.4 标签，未合入界面变更。
- 在该提交的独立 Python 3.11 环境安装开发清单，`pip check`、PNG 读写、文件锁与虚拟环境
  创建通过。按构建指南生成 scrcpy 助手后，源码打包自检 32 项、下拉菜单 6 项通过。
  Windows x64 仅验证了这五项的安装包解析。推送时 GitHub 仍回显旧数量，后续状态以
  [Dependabot 告警页](https://github.com/BlackHu-art/ADBLab/security/dependabot)为准。
