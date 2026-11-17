"""銷售詳情報表下載 —— 虎航新版 ISMS（SMSW0409）。

跟裝載表同一套登入與查詢匯出流程（繼承 TigerCrawler），差別只在這一頁：

- 查詢條件的「裝載站別」有「全部」（值空字串），一次就涵蓋 TPE＋KHH，不必分兩次。
- 日期是「航班日期」的起～迄區間（預設當月一號 ~ 今天，起訖同一天就是單日）。
- 匯出是單一扁平工作表（欄位 Date, FlightNo, ... TWD, USD, ORG），直接拿來用、不合併。
"""

import shutil
from datetime import date
from typing import Callable

from .crawler import SALES_URL, RunResult, TigerCrawler, _date_compact, _fmt_date


def default_range(today: date | None = None) -> tuple[str, str]:
    """預設區間：當月一號 ~ 今天（跟舊系統一致）。"""
    today = today or date.today()
    return today.replace(day=1).isoformat(), today.isoformat()


class SalesCrawler(TigerCrawler):
    """銷售詳情報表。繼承 TigerCrawler 以沿用登入、驗證碼、查詢匯出等共用流程。"""

    def run(self, date_from: str, date_to: str,
            should_stop: Callable[[], bool] = lambda: False) -> RunResult:
        """下載 date_from ~ date_to 的銷售詳情報表（起訖同一天就是單日）。"""
        same_day = date_from == date_to
        label = date_from if same_day else f"{date_from} ~ {date_to}"
        # 兩個步驟：查詢、匯出
        result = RunResult(target_date=label, total=2)
        self.result = result
        self.log(f"銷售詳情報表：{label}")

        if should_stop():
            return result

        result.begin("查詢中 ...")
        y1, m1, d1 = _fmt_date(date_from)
        y2, m2, d2 = _fmt_date(date_to)
        self._open_page(SALES_URL, "btnSearch")
        self._open_search_dialog("btnSearch")
        self._wait_widgets(["ddlLOAD_STATION", "dpkFlightDate_Start", "dpkFlightDate_End"])
        # 裝載站別＝全部（值空字串），日期起迄
        self.driver.execute_script(
            """
            var s=jQuery('#ddlLOAD_STATION').data('kendoDropDownList'); if(s) s.value('');
            jQuery('#dpkFlightDate_Start').data('kendoDatePicker').value(new Date(arguments[0],arguments[1]-1,arguments[2]));
            jQuery('#dpkFlightDate_End').data('kendoDatePicker').value(new Date(arguments[3],arguments[4]-1,arguments[5]));
            """,
            y1, m1, d1, y2, m2, d2,
        )
        self._confirm_dialog()

        total = self._grid_total(which=0)
        if total <= 0:
            self.log("　當日查無資料" if same_day else "　這段期間查無資料")
            result.begin("")
            return result
        result.finish_step()
        self.log(f"　找到 {total} 筆，匯出中 ...")

        result.begin(f"找到 {total} 筆，匯出中 ...")
        path = self._export("btnExport")
        if path is None:
            self.log("　✗ 按了匯出但沒有產生檔案")
            self.capture("銷售詳情報表匯出沒產生檔案")
            result.failed.append("匯出失敗")
            return result

        # 改成帶日期的檔名；跟原始檔同夾時先避開同名
        if same_day:
            out_name = f"銷售詳情報表_{_date_compact(date_from)}.xlsx"
        else:
            out_name = f"銷售詳情報表_{_date_compact(date_from)}-{_date_compact(date_to)}.xlsx"
        out_path = self.download_dir / out_name
        if path != out_path:
            try:
                if out_path.exists():
                    out_path.unlink()
                shutil.move(str(path), str(out_path))
            except OSError:
                out_path = path
        result.found = total
        result.downloaded = 1
        result.finish_step()
        result.begin("")
        self.log(f"完成，已產出 {out_path.name}")
        return result
