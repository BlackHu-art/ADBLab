"""离线验收独立工作进程，禁止为探针初始化设备、采集配置或用户日志。"""

import os
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from core.native_backend import check_backend


def _verify_sheet(directory: Path, backend: str) -> None:
    """核对实际写入器、有效零值和缺样位置，防止仅由可导入性推断运行后端。"""
    from mobileperf.android.report import Report

    numbers = ("", "0", "7", "-0.0", "100.11", "0.00001", "0.0001", "1e16", "100.11")
    (directory / "thread_num.csv").write_text(
        "datatime,thread_num\r\n"
        + "".join(f"10:00:{i:02},{number}\r\n" for i, number in enumerate(numbers, 1)),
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
    if label is None or label.get("t") != ("inlineStr" if backend == "rust" else "s"):
        raise RuntimeError("报告写入器与计算后端不一致")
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
        backend = check_backend()
        frozen_root = getattr(sys, "_MEIPASS", None)
        if backend == "rust" and frozen_root:
            module = sys.modules["_adblab_native._adblab_native"]
            root = Path(frozen_root).resolve()
            if not module.__file__ or not Path(module.__file__).resolve().is_relative_to(root):
                raise RuntimeError("原生扩展不属于当前冻结应用")
        if os.environ.get("ADBLAB_NATIVE_BACKEND") == "python" and "_adblab_native" in sys.modules:
            raise RuntimeError("独立 Python 模式加载了原生扩展")
        with tempfile.TemporaryDirectory(prefix="ADBLab-报告-") as directory:
            _verify_sheet(Path(directory), backend)
    except (ImportError, OSError, LookupError, RuntimeError, TypeError, ValueError,
            ET.ParseError, zipfile.BadZipFile) as exc:
        print(f"mobileperf-report: failed {type(exc).__name__}", file=sys.stderr, flush=True)
        return 1
    print(f"mobileperf-report: {backend} ok", flush=True)
    return 0
