"""銷售詳情報表下載。

選擇器依實際頁面的 DOM 寫成（從瀏覽器存下來的 HTML 確認過），不是推測：

    報表類型   div[role=radio][aria-label=...]  —— Quasar q-option-group，不是分頁
    日期範圍   兩個 label.q-field，標題是「訂單確認日期起」「訂單確認日期迄」
    下載       form 裡的 button[type=submit]
    重設       button[type=reset]  ← 絕對不能誤點

有一個關鍵順序：**日期欄位會隨報表類型改變**。預設的「每日銷售報表」只有一個
「訂單成立日期」，選到「銷售詳情報表」之後才會換成起、迄兩個欄位。所以一定要
先確認 radio 真的選中了，再去找日期欄位。
"""

import time
from datetime import date

from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import TimeoutException

from .crawler import DETAIL_OPEN_TIMEOUT, DOWNLOAD_TIMEOUT, LoadingListCrawler, RunResult

SALES_URL = "https://ism.tigerairtw.com/6757admin16888/sales-report"

REPORT_TYPE = "銷售詳情報表"

# 有日曆 icon 的日期欄位（不分標題）—— 找不到指定標題時的退路
DATE_FIELDS_XPATH = (
    "//label[contains(@class,'q-field')][.//i[contains(@class,'ti-calendar')]]"
)


def _radio_xpath(label: str) -> str:
    return f"//*[@role='radio'][@aria-label='{label}']"


def _date_field_xpath(keyword: str) -> str:
    """標題含指定關鍵字、且有日曆 icon 的欄位。"""
    return (
        "//label[contains(@class,'q-field')]"
        "[.//i[contains(@class,'ti-calendar')]]"
        "[.//div[contains(@class,'q-field__label')"
        f" and contains(normalize-space(.), '{keyword}')]]"
    )


def default_range(today: date | None = None) -> tuple[str, str]:
    """預設區間：當月一號 ~ 今天。"""
    today = today or date.today()
    return today.replace(day=1).isoformat(), today.isoformat()


class SalesReportCrawler(LoadingListCrawler):
    """銷售詳情報表。

    繼承 LoadingListCrawler 是為了沿用已經驗證過的登入流程、語言切換、
    日期欄位操作與出錯現場擷取 —— 這些跟報表種類無關。只有 run() 不同。
    """

    def _visible(self, xpath: str) -> list:
        out = []
        for el in self.driver.find_elements(By.XPATH, xpath):
            try:
                if el.is_displayed():
                    out.append(el)
            except Exception:
                pass
        return out

    def open_sales_page(self) -> None:
        self.driver.get(SALES_URL)
        try:
            WebDriverWait(self.driver, 40).until(
                lambda d: bool(d.find_elements(By.CSS_SELECTOR, ".q-option-group, .q-field"))
            )
        except TimeoutException:
            pass
        time.sleep(1.5)  # 等 Quasar 把子元件也畫完
        self.ensure_chinese_ui()

    def select_report_type(self, label: str = REPORT_TYPE) -> bool:
        """選取報表類型的 radio，並確認它真的被選中。

        這裡一定要驗證 aria-checked，不能點完就當作成功 —— 之前就是誤以為
        點到了，結果一直停在預設的「每日銷售報表」，看到的自然是它那個
        單一「訂單成立日期」欄位。
        """
        radios = self._visible(_radio_xpath(label))
        if not radios:
            self.log(f"　✗ 找不到「{label}」這個報表類型")
            self.capture(f"找不到報表類型 {label}")
            return False

        radio = radios[0]
        if radio.get_attribute("aria-checked") == "true":
            self.log(f"　「{label}」已經是選取狀態")
            return True

        self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", radio)
        try:
            radio.click()
        except Exception:
            self.driver.execute_script("arguments[0].click();", radio)

        try:
            WebDriverWait(self.driver, 15).until(
                lambda d: any(
                    r.get_attribute("aria-checked") == "true"
                    for r in d.find_elements(By.XPATH, _radio_xpath(label))
                )
            )
        except TimeoutException:
            self.log(f"　✗ 點了「{label}」但沒有被選取")
            self.capture(f"{label} 沒被選取")
            return False

        self.log(f"　已選取報表類型「{label}」")
        self._wait_loading_done(timeout=DETAIL_OPEN_TIMEOUT)
        return True

    def find_range_fields(self):
        """回傳 (起始欄位, 結束欄位)；找不到回 (None, None)。

        報表類型換掉之後表單會重畫，所以要等「起」「迄」兩個欄位出現，
        而不是立刻去抓。
        """
        try:
            WebDriverWait(self.driver, 20).until(
                lambda d: bool(d.find_elements(By.XPATH, _date_field_xpath("起")))
                and bool(d.find_elements(By.XPATH, _date_field_xpath("迄")))
            )
        except TimeoutException:
            pass

        starts = self._visible(_date_field_xpath("起"))
        ends = self._visible(_date_field_xpath("迄"))
        if starts and ends:
            return starts[0], ends[0]

        # 退路：標題若改了字，就用畫面上前兩個有日曆的欄位
        fields = self._visible(DATE_FIELDS_XPATH)
        if len(fields) >= 2:
            self.log("　（用不到「起／迄」標題，改用畫面上前兩個日期欄位）")
            return fields[0], fields[1]

        self.log(f"　✗ 找不到起迄日期欄位（畫面上有 {len(fields)} 個日期欄位）")
        self.capture(f"日期欄位只有 {len(fields)} 個")
        return None, None

    def set_range(self, date_from: str, date_to: str) -> bool:
        start_el, end_el = self.find_range_fields()
        if start_el is None:
            return False

        # 把 xpath 一併交給 set_date_field：選完起始日之後整張表單會重繪，
        # 元素參照必定 stale，有 xpath 才能每次重新定位。
        if not self.set_date_field(
            start_el, date_from, label="訂單確認日期起",
            field_xpath=_date_field_xpath("起"),
        ):
            return False

        _, end_el = self.find_range_fields()
        if end_el is None:
            return False
        return self.set_date_field(
            end_el, date_to, label="訂單確認日期迄",
            field_xpath=_date_field_xpath("迄"),
        )

    def click_download(self) -> bool:
        """按下載並等檔案落地。

        下載鈕就是表單的 submit。務必用 type 定位而不是文字 —— 旁邊那顆
        「重設」長得幾乎一樣，點錯會把剛填好的日期全部清掉。
        """
        btns = self._visible("//form//button[@type='submit']")
        if not btns:
            btns = [
                b for b in self._visible(
                    "//button[contains(normalize-space(.), '下載')"
                    " or contains(normalize-space(.), '匯出')]"
                )
                if (b.get_attribute("type") or "") != "reset"
            ]
        if not btns:
            self.log("　✗ 找不到下載按鈕")
            self.capture("找不到下載按鈕")
            return False

        before = set(self.download_dir.iterdir())
        self.log("　按下下載 ...")
        try:
            self._click_robust(btns[0])
        except Exception:
            self.driver.execute_script("arguments[0].click();", btns[0])

        new_files = self._wait_for_download(before, timeout=DOWNLOAD_TIMEOUT)
        if not new_files:
            self.log(f"　✗ 點了下載但等 {DOWNLOAD_TIMEOUT} 秒沒檔案")
            self.capture("下載沒產生檔案")
            return False
        for f in new_files:
            self.log(f"　✓ {f.name}")
        return True

    def run(self, date_from: str, date_to: str, should_stop=lambda: False) -> RunResult:
        """下載 date_from ~ date_to 的銷售詳情報表。"""
        result = RunResult(target_date=f"{date_from} ~ {date_to}", total=1)
        self.result = result

        self.log(f"銷售詳情報表：{date_from} ~ {date_to}")
        self.log("正在開啟銷售報表頁 ...")
        self.open_sales_page()

        if not self.select_report_type():
            result.failed.append("報表類型選不到")
            return result

        if should_stop():
            return result

        if not self.set_range(date_from, date_to):
            result.failed.append("日期區間設定失敗")
            self.log("　✗ 起迄日期設不起來，請看「出錯現場」")
            return result
        self.log(f"　已設定 {date_from} ~ {date_to}")

        if should_stop():
            return result

        if self.click_download():
            result.downloaded = 1
            result.found = 1
        else:
            result.failed.append("下載失敗")
        return result
