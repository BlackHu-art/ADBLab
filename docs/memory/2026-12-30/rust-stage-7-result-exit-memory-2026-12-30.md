# 第七阶段结果页提前退出

接续[搜索验收时的异常退出](../2026-12-29/rust-stage-7-search-memory-2026-12-29.md)。
`0453bfe3`，macOS arm64、PySide6 6.9.1、Python 3.11.18，独立离屏子进程。
结果页仍可见时直接结束解释器或 `app.exit(7)` 后退出，空白、带正文、嵌入父窗口都收到
SIGSEGV。正常关闭、隐藏和 `app.quit()` 通过。普通窗口、折叠控件单独使用也正常。

- Python 最后停在 `ContentReveal.event` 转发事件。隔离进程的原生栈显示 Qt 调用
  `QLayoutWrapper::eventFilter` 时触发 Shiboken 的异常处理。跟踪证实 Fluent 流式布局接收
  `WindowDeactivate` 时两个 `QWidgetItem` 都已经失效。只绕开事件过滤器仍会在测高时出错。
- 两个按钮的最小对照中，把流式布局挂到父布局后再添加按钮即可恢复。
  [结果页](../../../gui/widgets/action_result_view.py)只调整命令栏挂载顺序，保留复制、导出、
  交互保护与折叠控件。未修改第三方库或安装退出钩子。
- [子进程回归](../../../tests/test_diagnostic_reveal_scroll.py)验证事件循环返回时按钮仍可见，
  并核对整个进程退出成功。修复前失败，修复后通过。三种结果页各四种退出路径均返回 0。
  结果、展开与历史交互 58 项离屏通过，另有主窗口和焦点 2 项在 Cocoa 通过。
  125% 缩放、420 和 900 宽、深浅主题，四组几何与像素摘要相同。
- 该故障不限于 Rust。Windows 选择设备仍待[现场栈与复核](../../project-knowledge/RISKS_AND_DEBT.md#windows-应用管理退出)。
