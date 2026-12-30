"""离线验收独立工作进程，禁止为探针初始化设备、采集配置或用户日志。"""

import os
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from core.native_backend import NativeModeError, check_backend


def _verify_sheet(directory: Path) -> None:
    """核对实际写入器、有效零值和缺样位置，防止仅由可导入性推断运行后端。"""
    from mobileperf.android.report import Report

    numbers = ("", "0", "7", "-0.0", "100.11", "0.00001", "0.0001", "1e16", "100.11")
    (directory / "thread_num.csv").write_text(
        "datatime,thread_num,note\r\n"
        + "".join(f"10:00:{i:02},{number},\r\n" for i, number in enumerate(numbers, 1))
        + '10:01:00,,"跨\r\n行"\r\n10:01:01,,=1+2\r\n',
        encoding="utf-8", newline="",
    )
    Report(str(directory))
    book, = directory.glob("summary_*.xlsx")
    with zipfile.ZipFile(book) as archive:
        if archive.testzip() is not None:
            raise RuntimeError("报告 ZIP 校验失败")
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        chart = ET.fromstring(archive.read("xl/charts/chart1.xml"))
    label = sheet.find(".//{*}c[@r='A1']")
    if label is None or label.get("t") != "inlineStr":
        raise RuntimeError("报告写入器与计算后端不一致")
    if (sheet.findtext(".//{*}c[@r='C11']/{*}is/{*}t") != "跨_x000D_\n行"
            or sheet.findtext(".//{*}c[@r='C12']/{*}f") != "1+2"):
        raise RuntimeError("报告跨行记录或公式未完整写入")
    points = chart.findall(".//{*}val/{*}numRef/{*}numCache/{*}pt")
    expected = [(str(i), format(float(x), ".16g")) for i, x in enumerate(numbers) if x]
    if [(p.get("idx"), p.findtext("{*}v")) for p in points] != expected:
        raise RuntimeError("报告曲线与样本不一致")
    cells = {
        c.get("r"): c.findtext("{*}v") for c in sheet.findall(".//{*}c")
        if c.get("r", "").startswith("B") and c.get("r") != "B1"
    }
    if cells != {f"B{int(i) + 2}": value for i, value in expected}:
        raise RuntimeError("报告数字精度或缺样位置不一致")


def check_worker_report() -> int:
    """仅用于独立 CLI。先隔离文件日志，再加载实际的报告模块。"""
    os.environ.pop("MOBILEPERF_LOG_DIR", None)
    try:
        from mobileperf.common.log import logger

        logger.disabled = True
        if check_backend() != "rust":
            raise RuntimeError("报告进程未加载原生计算模块")
        if getattr(sys, "frozen", False):
            frozen_root = getattr(sys, "_MEIPASS", None)
            module = sys.modules["_adblab_native._adblab_native"]
            if not frozen_root or not module.__file__:
                raise RuntimeError("无法确认冻结应用的原生扩展路径")
            root = Path(frozen_root).resolve(strict=True)
            binary = Path(module.__file__).resolve(strict=True)
            if not binary.is_file() or not binary.is_relative_to(root):
                raise RuntimeError("原生扩展不属于当前冻结应用")
        with tempfile.TemporaryDirectory(prefix="ADBLab-报告-") as directory:
            _verify_sheet(Path(directory))
    except NativeModeError:
        # 旧版 CLI 调用者按 ValueError 前缀识别配置错误，管道中只附上固定的恢复提示。
        print("mobileperf-report: failed ValueError (remove ADBLAB_NATIVE_BACKEND)",
              file=sys.stderr, flush=True)
        return 1
    except (ImportError, OSError, LookupError, RuntimeError, TypeError, ValueError,
            ET.ParseError, zipfile.BadZipFile) as exc:
        print(f"mobileperf-report: failed {type(exc).__name__}", file=sys.stderr, flush=True)
        return 1
    print("mobileperf-report: rust ok", flush=True)
    return 0
