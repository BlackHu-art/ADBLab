# 第七阶段设备端目录枚举

## 变更依据

基线 `0d24ad51`。进入目录只发一次 ADB 读取，但原有 `find` 在组内每项单独启动 `stat`。
在[命令生成器](../../../services/file_explorer.py)中直接减少设备端进程。
[传输和完成标记](../../../services/file_operations.py)、V1 字节格式、Python / Rust 解析入口和界面不变。
详见[文件浏览与传输](../../project-knowledge/BUSINESS_FLOW.md#6-文件浏览与传输)。

- 每组至少六项时先用两个固定路径探测多参数原样输出和格式重复能力。探测失败、长路径及小组走逐项脚本。
  正式采集比对每条完整原路径，检查记录数、退出状态和尾部。普通条目每 32 项写一次，链接目标单独写。
- 即使中间子命令失败后 `find` 返回成功，错误组的连续空字段也会使整份结果无效，不追加第二轮读取。
  [回归](../../../tests/test_file_listing_security.py)控制首末组成功、中间组失败，避免依赖各系统的分组大小。
- 按两次引用后路径的字节数选择短脚本。旧脚本 176 字节，带失败保护的新脚本 175 字节。
  两组原始命令的 `exec:`、完成标记和终止符总计刚好 4,096 字节，新版均为 4,095。
  此处是保留旧路径的空间，不保证任意长的路径都可传输。
  参考 [ADB 旧协议载荷](https://android.googlesource.com/platform/packages/modules/adb/+/refs/heads/main/adb.h#38)、
  [Android find](https://android.googlesource.com/platform/external/toybox/+/refs/heads/main/toys/posix/find.c#584)、
  [Toybox stat](https://github.com/landley/toybox/blob/master/toys/other/stat.c#L164-L183)
  与 [Android printf](https://android.googlesource.com/platform/external/toybox/+/refs/heads/main/toys/posix/printf.c#88)。

## 证据

macOS arm64，Python 3.11.18，GNU stat 和 readlink 9.13，本地合成目录。
同一目录预热后正反各五次，逐字节比较 V1 与完成标记。下表包括生成命令、启动本地 shell、采集和解析。
单位为毫秒，十次的 P95 按最近秩取最大值。原生解析阈值下的小目录走 Python。

| 普通条目 | 中位数，旧 → 新 | P95，旧 → 新 |
| ---: | ---: | ---: |
| 0 | 4.76 → 4.69 | 5.06 → 5.26 |
| 1 | 9.21 → 9.43 | 9.98 → 9.80 |
| 5 | 16.89 → 17.05 | 17.43 → 19.74 |
| 6 | 18.21 → 13.37 | 18.96 → 13.96 |
| 32 | 64.26 → 16.76 | 65.14 → 17.36 |
| 64 | 120.34 → 21.06 | 127.39 → 21.48 |
| 256 | 461.48 → 39.43 | 474.33 → 40.32 |

- 另用 Bash 禁用内建 `printf` 模拟每次输出需要启动进程的情况，正反各三次。
  64 项中位数 370.60 → 23.99 毫秒。小组无确定加速。
- 1,024 和 5,000 项混合目录原始输出分别为 83,427 和 411,607 字节。新旧字节相同，
  Python 与接口第 8 版 Rust 解析结果完全一致，包括顺序及 10、49 个链接目标。
  5,000 项单次旧命令 9.36 秒，新命令两次 0.64 和 0.63 秒，仅作大目录冒烟。
  同份数据预热后解析 15 次，中位数 Python 7.53、Rust 5.04 毫秒。
- `sh`、`dash`、`ksh` 和 `bash` 分别验证 17 个正常、15 个失败场景。
  Root 使用本地参数转发替身。按改动分批覆盖目录身份 50 项，操作、适配器、预览和下载 150 项。
  其中两个原始名字案例因沙箱阻止创建无效字节文件，另在本机临时目录通过。Ruff、中文注释和 Pyright 通过。
- 上述时间不含 USB、真实 Android 工具、Windows 或列表绘制。仍需要真机对照旧设备、
  普通和 Root、运行中删除、拒绝访问与大目录取消。未在设备安装工具。
