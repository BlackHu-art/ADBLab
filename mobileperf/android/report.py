"""把 MobilePerf 生成的 CSV 指标文件汇总为 Excel 报告。"""

import os
import tempfile
import zipfile

from mobileperf.android.excel import Excel
from mobileperf.android.process_target import process_file_segment
from mobileperf.common.log import logger
from mobileperf.common.utils import TimeUtils


class ReportError(RuntimeError):
    """表示采集数据已保留，但最终报告无法完整发布。"""


def _verify_workbook(path: str, sheets: int, charts: int) -> None:
    """替换旧报告前确认所有工作表和图表均已封装，分块校验 ZIP 成员，避免整表回读到内存。"""
    required = {"[Content_Types].xml", "xl/workbook.xml", "xl/_rels/workbook.xml.rels"}
    required.update(f"xl/worksheets/sheet{i}.xml" for i in range(1, sheets + 1))
    for i in range(1, charts + 1):
        required.update((f"xl/charts/chart{i}.xml", f"xl/drawings/drawing{i}.xml"))
    try:
        with zipfile.ZipFile(path) as book:
            members = {part.filename for part in book.infolist() if part.file_size}
            if not required.issubset(members) or book.testzip() is not None:
                raise ReportError("性能报告内容不完整，已保留采集数据和原报告。")
    except zipfile.BadZipFile as error:
        raise ReportError("性能报告文件损坏，已保留采集数据和原报告。") from error


class Report:
    """筛选可汇总的指标文件，并生成带曲线的 Excel 工作簿。"""

    def __init__(self, csv_dir, packages=[]):
        self.csv_dir = csv_dir
        # 不切换进程工作目录：报告与 CSV 路径一律显式拼接（ADR-0004）。
        # 仅下列 CSV 指标需要生成汇总曲线。
        self.summary_csf_file = {
            "cpuinfo.csv": {
                "table_name": "pid_cpu",
                "x_axis": "datatime",
                "y_axis": "%",
                "values": ["pid_cpu%", "total_pid_cpu%"],
            },
            "meminfo.csv": {
                "table_name": "pid_pss",
                "x_axis": "datatime",
                "y_axis": "mem(MB)",
                "values": ["pid_pss(MB)", "total_pss(MB)"],
            },
            "thread_num.csv": {
                "table_name": "thread_num",
                "x_axis": "datatime",
                "y_axis": "thread_num",
                "values": ["thread_num"],
            },
            "pid_change.csv": {
                "table_name": "pid",
                "x_axis": "datatime",
                "y_axis": "pid_num",
                "values": ["pid"],
            },
        }
        self.packages = packages
        if len(self.packages) > 0:
            for package in self.packages:
                pss_detail_dic = {
                    "table_name": "pss_detail",
                    "x_axis": "datatime",
                    "y_axis": "mem(MB)",
                    "values": ["pss", "java_heap", "native_heap", "system"],
                }
                self.summary_csf_file[f"pss_{process_file_segment(package)}.csv"] = pss_detail_dic
        logger.debug(self.packages)
        logger.debug(self.summary_csf_file)
        logger.info(f"create report for {csv_dir}")
        file_names = self.filter_file_names(csv_dir)
        logger.debug(f"{file_names}")
        if file_names:
            book_name = f"summary_{TimeUtils.getCurrentTimeUnderline()}.xlsx"
            # 报告与内部 XML 临时文件共用作用域；完整关闭后才发布，失败保留旧报告。
            with tempfile.TemporaryDirectory(prefix=".summary-", dir=csv_dir) as temporary:
                staged = os.path.join(temporary, "report.xlsx")
                with open(staged, "w+b") as stream:
                    excel = Excel(stream, temp_directory=temporary)
                    for file_name in file_names:
                        logger.debug(f"get csv {file_name} to excel")
                        values = self.summary_csf_file[file_name]
                        excel.csv_to_xlsx(
                            os.path.join(csv_dir, file_name),
                            values["table_name"],
                            values["x_axis"],
                            values["y_axis"],
                            values["values"],
                        )
                    logger.info(f"wait to save {book_name}")
                    excel.save()
                if not excel.has_samples:
                    # 临时工作簿仍须完整关闭，不能让空表被任务中心识别为本次采集成功。
                    logger.warning("未采集到可汇总的数据，保留原始 CSV。")
                    return
                _verify_workbook(staged, len(file_names), len(excel.workbook.charts))
                os.replace(staged, os.path.join(csv_dir, book_name))

    def filter_file_names(self, device):
        """返回目录中存在且已配置汇总规则的 CSV 文件名。"""
        csv_files = []
        logger.debug(device)
        for f in os.listdir(device):
            if (
                os.path.isfile(os.path.join(device, f))
                and os.path.basename(f) in self.summary_csf_file.keys()
            ):
                logger.debug(os.path.join(device, f))
                csv_files.append(f)
        return csv_files


if __name__ == "__main__":
    # 根据 CSV 生成 Excel 汇总文件。
    from mobileperf.android.globaldata import RuntimeData

    RuntimeData.packages = [
        "com.alibaba.ailabs.genie.smartapp",
        "com.alibaba.ailabs.genie.smartapp:core",
        "com.alibaba.ailabs.genie.smartapp:business",
    ]
    RuntimeData.package_save_path = (
        "/Users/look/Downloads/mobileperf-turandot-shicun-2-13/results/"
        "com.alibaba.ailabs.genie.smartapp/2020_02_13_22_58_14"
    )
    report = Report(RuntimeData.package_save_path, RuntimeData.packages)
    report.filter_file_names(RuntimeData.package_save_path)
