"""銷售詳情報表下載。

重要前提：這個頁面我沒有實際看過（需要登入），所以下面的選擇器是依據
「它跟裝載表頁是同一套 Quasar 應用」推測出來的，用的是形狀而不是死字串：
日期欄位靠「有日曆 icon 的 q-field」找、按鈕靠文字關鍵字找。

因此 run() 會在每個關鍵步驟「無條件」擷取頁面結構（不是只在失敗時），
第一次跑完就能從 /debug 看到實際的欄位標題與按鈕文字。萬一推測不中，
那份現場就是把選擇器改對所需要的全部資訊。
"""

import time
from datetime import date

from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import TimeoutException

from crawler import (
    DETAIL_OPEN_TIMEOUT,
    DOWNLOAD_TIMEOUT,
    LoadingListCrawler,
    RunResult,
)

SALES_URL = "https://ism.tigerairtw.com/6757admin16888/sales-report"

# 「銷售詳情報表」這個分頁／選項。中英文都收，字串比對用 contains 放寬。
DETAIL_TAB_XPATH = (
    "//*[self::button or self::a or self::div or self::span or contains(@class,'q-tab')"
    " or contains(@class,'q-item')]"
    "[contains(normalize-space(.), '銷售詳情報表')"
    " or contains(normalize-space(.), '詳情報表')"
    " or contains(translate(normalize-space(.),"
    " 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'sales detail')]"
)

# 有日曆 icon 的日期欄位。銷售報表要設「起」「迄」兩個，取畫面上的前兩個。
DATE_FIELDS_XPATH = "//label[contains(@class,'q-field')][.//i[contains(@class,'ti-calendar')]]"

# 下載／匯出鈕。這個站的裝載表用的是「下載…」，報表類常見「匯出」「Export」。
DOWNLOAD_BTN_XPATH = (
    "//*[(self::button or self::a or contains(@class,'q-btn'))]"
    "[contains(normalize-space(.), '下載') or contains(normalize-space(.), '匯出')"
    " or contains(normalize-space(.), '導出') or contains(normalize-space(.), '輸出')"
    " or contains(translate(normalize-space(.),"
    " 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'download')"
    " or contains(translate(normalize-space(.),"
    " 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'export')]"
)

# 查詢鈕（有些報表要先查詢才會出現下載）
SEARCH_BTN_XPATH = (
    "//*[(self::button or self::a or contains(@class,'q-btn'))]"
    "[normalize-space(.)='查詢' or normalize-space(.)='搜尋'"
    " or normalize-space(.)='Search' or normalize-space(.)='Query']"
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
                lambda d: bool(d.find_elements(By.CSS_SELECTOR, ".q-field, .q-tab, table.q-table"))
            )
        except TimeoutException:
            pass
        time.sleep(2)  # 等 Quasar 把子元件也畫完
        self.ensure_chinese_ui()

    def goto_detail_report(self) -> bool:
        """切到「銷售詳情報表」。已經在該頁或找不到分頁時回 False。"""
        tabs = self._visible(DETAIL_TAB_XPATH)
        if not tabs:
            return False
        # 取文字最短的那個：巢狀元素會讓外層容器也命中，但外層文字包含整個選單
        target = min(tabs, key=lambda e: len(e.text.strip()))
        try:
            self.driver.execute_script("arguments[0].click();", target)
            time.sleep(2)
            self._wait_loading_done(timeout=DETAIL_OPEN_TIMEOUT)
            return True
        except Exception:
            return False

    def set_range(self, date_from: str, date_to: str) -> bool:
        """設定起迄日期。

        兩種可能的介面都試：
        - 兩個獨立的日期欄位（起、迄各一個）
        - 一個欄位配 Quasar 的區間日曆（在同一個日曆裡點起、再點迄）
        """
        fields = self._visible(DATE_FIELDS_XPATH)
        self.log(f"　頁面上有 {len(fields)} 個日期欄位")

        if len(fields) >= 2:
            ok_from = self.set_date_field(fields[0], date_from, label="起始日期")
            # 每次重抓：設完第一個之後 Quasar 常會重繪，舊的參照會 stale
            fields = self._visible(DATE_FIELDS_XPATH)
            ok_to = len(fields) >= 2 and self.set_date_field(
                fields[1], date_to, label="結束日期"
            )
            return ok_from and ok_to

        if len(fields) == 1:
            self.log("　只有一個日期欄位，當成區間選擇器操作")
            return self.set_date_range_in_field(fields[0], date_from, date_to)

        self.log("　⚠ 頁面上找不到任何日期欄位")
        self.capture("找不到日期欄位")
        return False

    def set_date_range_in_field(self, field_el, date_from: str, date_to: str) -> bool:
        """在單一欄位的日曆裡選一段區間：先點起始日，再點結束日。

        Quasar 的 q-date 開 range 模式時就是這個操作方式，欄位最後會顯示成
        「2026/08/01 - 2026/08/10」之類的字串。
        """
        try:
            self.driver.execute_script(
                "arguments[0].scrollIntoView({block:'center'});", field_el
            )
            field_el.find_element(By.CSS_SELECTOR, "i.ti-calendar").click()
            WebDriverWait(self.driver, 10).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, ".q-date"))
            )
        except Exception:
            self.log("　⚠ 打不開日期區間的日曆")
            self.capture("打不開區間日曆")
            return False

        self.capture("區間日曆已開啟")

        for label, target in (("起始日", date_from), ("結束日", date_to)):
            if not self._click_day_in_popup(target, label):
                return False
            time.sleep(0.8)

        # 關掉日曆，讓欄位把選好的區間寫回去
        try:
            self.driver.find_element(By.CSS_SELECTOR, "div.text-subtitle1").click()
        except Exception:
            try:
                self.driver.find_element(By.TAG_NAME, "body").click()
            except Exception:
                pass
        time.sleep(1.2)

        shown = ""
        try:
            shown = field_el.find_element(
                By.CSS_SELECTOR, "div.q-field__native"
            ).text.strip()
        except Exception:
            pass
        self.log(f"　日期欄位現在顯示：{shown or '(讀不到)'}")
        self.capture("設定區間之後")
        return True

    def _click_day_in_popup(self, target: str, label: str) -> bool:
        """在目前開著的日曆裡，導覽到 target 的年月並點下那一天。"""
        y, m, d = (int(x) for x in target.split("-"))
        try:
            popup = self.driver.find_element(By.CSS_SELECTOR, ".q-date")
            cur_y, cur_m = self._popup_year_month(popup)
            delta = (y - cur_y) * 12 + (m - cur_m)
            for _ in range(abs(delta)):
                arrows = popup.find_elements(By.CSS_SELECTOR, ".q-date__arrow button")
                (arrows[1] if delta > 0 else arrows[0]).click()
                time.sleep(0.35)

            for btn in popup.find_elements(
                By.CSS_SELECTOR, ".q-date__calendar-item--in button"
            ):
                if btn.text.strip() == str(d):
                    self.driver.execute_script("arguments[0].click();", btn)
                    self.log(f"　已點選{label} {target}")
                    return True
            self.log(f"　⚠ 日曆裡找不到{label}的 {d} 號")
            self.capture(f"日曆裡找不到 {label}")
            return False
        except Exception as e:
            self.log(f"　⚠ 選{label}時出錯（{type(e).__name__}）")
            self.capture(f"選 {label} 出錯")
            return False

    def click_search(self) -> None:
        """有查詢鈕就按一下；沒有就算了（有些報表選完日期會自己查）。"""
        btns = self._visible(SEARCH_BTN_XPATH)
        if not btns:
            return
        try:
            self.driver.execute_script("arguments[0].click();", btns[0])
            self.log("　已按下查詢")
            time.sleep(2)
            self._wait_loading_done(timeout=DETAIL_OPEN_TIMEOUT)
        except Exception:
            pass

    def click_download(self) -> bool:
        """按下載／匯出並等檔案落地。"""
        btns = self._visible(DOWNLOAD_BTN_XPATH)
        if not btns:
            self.log("　✗ 找不到下載／匯出按鈕")
            self.capture("找不到下載按鈕")
            return False

        target = min(btns, key=lambda e: len(e.text.strip()))
        self.log(f"　按下「{target.text.strip()[:30]}」")
        before = set(self.download_dir.iterdir())
        try:
            self._click_robust(target)
        except Exception:
            self.driver.execute_script("arguments[0].click();", target)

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
        # 無條件留一份現場：這個頁面的結構還沒被實地確認過，第一次跑完
        # 就能從 /debug 看到實際的欄位標題與按鈕文字。
        self.capture("銷售報表頁（初次進入）")

        if self.goto_detail_report():
            self.log("　已切到「銷售詳情報表」")
        else:
            self.log("　（找不到「銷售詳情報表」分頁，直接在目前頁面繼續）")
        self.capture("切換分頁後")

        if should_stop():
            return result

        if not self.set_range(date_from, date_to):
            result.failed.append("日期區間設定失敗")
            self.log("　✗ 起迄日期設不起來，請看「出錯現場」")
            return result
        self.log(f"　已設定區間 {date_from} ~ {date_to}")

        self.click_search()
        self.capture("查詢後（準備下載）")

        if should_stop():
            return result

        if self.click_download():
            result.downloaded = 1
            result.found = 1
        else:
            result.failed.append("下載失敗")
        return result
