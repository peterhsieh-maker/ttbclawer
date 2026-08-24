"""無互動版爬蟲：改寫自單機版 download_pdf.py / runner.py。

選擇器與流程都沿用單機版（那些是實測過的），主要改三件事：

1. 沒有任何 input() / tkinter：伺服器上 stdin 是空的，input() 會直接 EOFError。
2. 狀態綁在 LoadingListCrawler 實例上，不用模組全域變數 —— 網站上多個使用者
   會同時各跑各的，全域的 TARGET_DATE / DOWNLOAD_DIR 會互相蓋掉。
3. 登入拆成 submit_credentials() / submit_mfa_code() 兩段，中間可以停下來等
   使用者從網頁把郵件驗證碼填進來。
"""

import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    ElementNotInteractableException,
    StaleElementReferenceException,
    TimeoutException,
)

LIST_URL = "https://ism.tigerairtw.com/6757admin16888/flight-loading-list"
MAX_PAGES = 50  # 安全上限：最多往後翻幾頁，避免日期太舊翻不完

# 容器的 CPU 和到 ISM 的網路都比辦公室的電腦慢，等待時間全部可以用環境變數往上調，
# 不必改程式重新部署。
DETAIL_OPEN_TIMEOUT = int(os.environ.get("DETAIL_OPEN_TIMEOUT", "20"))
PDF_BTN_TIMEOUT = int(os.environ.get("PDF_BTN_TIMEOUT", "45"))
DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "120"))

# 出錯時最多留幾張現場截圖給 /debug 看。截圖是 base64 存在記憶體裡，
# 一張 1920x1080 大約 100-200KB，留太多會把容器記憶體吃掉。
MAX_CAPTURES = int(os.environ.get("MAX_CAPTURES", "6"))

# 畫面上出現幾個中文字就算中文介面。實測英文介面下只剩使用者名字之類的
# 零星中文（約 10 個字），中文介面則是幾十上百個。
CJK_THRESHOLD = int(os.environ.get("CJK_THRESHOLD", "25"))

# ---- 選擇器 ----
#
# 這個站有中英文兩套介面，而且是照瀏覽器語言決定的。本機因為 chrome_profile
# 記住了偏好所以一直是中文；容器每次都是全新 profile，預設會變成英文，欄位
# 標題就從「出庫日期」變成「Outbound Date」，全部對不上。
#
# 主要對策是 ensure_chinese_ui() 把介面切回中文，下面的雙語選擇器是備援 ——
# 萬一切不過去，英文介面下也還能動。

_CLICKABLE = "self::button or self::a or contains(@class,'q-btn')"

# 詳情頁的「下載裝載表 PDF 版」按鈕。英文介面的實際字串還不確定，所以除了
# 中文精準比對之外，補一個「按鈕文字裡有 PDF」的寬鬆條件當保險。
PDF_BTN_XPATH = (
    f"//*[({_CLICKABLE})"
    " and (contains(normalize-space(.), '下載裝載表 PDF')"
    "      or contains(normalize-space(.), 'PDF'))]"
)

# 清單上方的「出庫日期」篩選欄位（用底下的 label 文字精準定位那個 q-field）
DATE_FIELD_XPATH = (
    "//label[contains(@class,'q-field')]"
    "[.//div[contains(@class,'q-field__label')"
    " and (normalize-space(text())='出庫日期'"
    " or normalize-space(text())='Outbound Date')]]"
)

# 只認中文的版本 —— 專門用來判斷「介面現在是不是中文」
DATE_FIELD_ZH_XPATH = (
    "//label[contains(@class,'q-field')]"
    "[.//div[contains(@class,'q-field__label') and normalize-space(text())='出庫日期']]"
)

# 語言切換鈕：英文介面下顯示 EN
LANG_BTN_XPATH = (
    f"//*[({_CLICKABLE})]"
    "[normalize-space(.)='EN' or normalize-space(.)='ZH'"
    " or normalize-space(.)='中文' or normalize-space(.)='繁中']"
)

# 語言選單裡的中文選項
LANG_ZH_OPTION_XPATH = (
    "//*[contains(@class,'q-item') or self::li]"
    "[normalize-space(.)='中文' or normalize-space(.)='繁體中文'"
    " or normalize-space(.)='ZH' or normalize-space(.)='TW'"
    " or normalize-space(.)='Chinese']"
)

# 詳情對話框右上角的「關閉(X)」按鈕（icon 是 ti-close）
DIALOG_CLOSE_XPATH = (
    "//*[contains(@class,'q-dialog')]//button[.//i[contains(@class,'ti-close')]]"
)

# Quasar 日曆導覽列的月份 → 數字。中英文都收，因為介面語言可能是英文。
MONTHS = {
    "一月": 1, "二月": 2, "三月": 3, "四月": 4, "五月": 5, "六月": 6,
    "七月": 7, "八月": 8, "九月": 9, "十月": 10, "十一月": 11, "十二月": 12,
    "January": 1, "February": 2, "March": 3, "April": 4, "May": 5, "June": 6,
    "July": 7, "August": 8, "September": 9, "October": 10,
    "November": 11, "December": 12,
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}

# 「出庫日期」欄位顯示的格式跟介面語言有關：中文是 YYYY/MM/DD，英文是
# MM/DD/YYYY。直接比字串會在英文介面下永遠不相等，所以一律解析成 date 再比。
_DATE_FORMATS = ("%Y/%m/%d", "%m/%d/%Y", "%Y-%m-%d", "%d/%m/%Y")


def parse_display_date(text: str):
    """把欄位上顯示的日期文字解析成 date；認不得（含未選日期時的佔位符）回 None。"""
    text = (text or "").strip()
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


class LoginError(RuntimeError):
    """登入流程走不下去（找不到欄位、沒進 MFA 頁等）。"""


class MfaRejected(RuntimeError):
    """驗證碼填了但沒通過 —— 可以讓使用者在同一個 session 再試一次。"""


@dataclass
class RunResult:
    """一次下載任務的進度與結果。

    這個物件在 run() 一開始就建立，過程中持續更新 —— 進度頁是靠讀它來顯示
    XX/YY 的，等跑完才填就沒有進度可言了。
    """

    target_date: str
    total: int = 0        # 該日期總共幾筆（0 = 問不到，前端就不顯示進度條）
    found: int = 0        # 已經處理過幾筆
    downloaded: int = 0
    failed: list[str] = field(default_factory=list)

    @property
    def done(self) -> int:
        return self.downloaded + len(self.failed)


def norm(d: str) -> str:
    """把日期統一成 YYYY-MM-DD 方便比較。"""
    return d.strip().replace("/", "-")


class LoadingListCrawler:
    """一個使用者、一個瀏覽器、一次任務。

    log 是進度回呼：每產生一行進度就丟給呼叫端（網頁靠它顯示即時進度）。
    """

    def __init__(self, driver, download_dir: Path, log: Callable[[str], None]):
        self.driver = driver
        self.download_dir = Path(download_dir)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.log = log
        self.captures: list[dict] = []  # 出錯現場（截圖＋頁面資訊），給 /debug 看
        self.result: RunResult | None = None  # 進度頁即時讀這個，跑的過程中一直在變

    def capture(self, label: str) -> None:
        """把當下頁面的樣子存起來。

        雲端沒有螢幕可以看，出問題時唯一能判斷「網頁到底長什麼樣」的辦法就是
        這個。存截圖、網址、關鍵選擇器命中數、以及所有可見按鈕的文字 ——
        最後一項通常最有用：想點的按鈕如果換了字，一看就知道。
        """
        if len(self.captures) >= MAX_CAPTURES:
            return

        info: dict = {"label": label}
        try:
            info["url"] = self.driver.current_url
            info["title"] = self.driver.title
            info["date_field"] = len(self.driver.find_elements(By.XPATH, DATE_FIELD_XPATH))
            info["table_rows"] = len(
                self.driver.find_elements(By.CSS_SELECTOR, "table.q-table tbody tr.q-tr")
            )
            info["dialogs"] = len(self.driver.find_elements(By.CSS_SELECTOR, ".q-dialog"))
            info["loading_masks"] = len(
                self.driver.find_elements(By.CSS_SELECTOR, ".q-inner-loading")
            )
            info["windows"] = len(self.driver.window_handles)
            info["viewport"] = self.driver.execute_script(
                "return window.innerWidth + 'x' + window.innerHeight"
            )

            texts = []
            for b in self.driver.find_elements(
                By.CSS_SELECTOR, "button, a.q-btn, div.q-btn"
            ):
                try:
                    if b.is_displayed() and b.text.strip():
                        texts.append(b.text.strip().replace("\n", " "))
                except Exception:
                    pass
            info["buttons"] = texts[:40]

            # 每個表單欄位叫什麼、現在顯示什麼、有沒有日曆 icon。
            # 寫選擇器需要的就是這份清單 —— 光看截圖猜不出 class。
            fields = []
            for f in self.driver.find_elements(By.CSS_SELECTOR, "label.q-field, div.q-field"):
                try:
                    if not f.is_displayed():
                        continue
                    label = f.find_elements(By.CSS_SELECTOR, ".q-field__label")
                    native = f.find_elements(By.CSS_SELECTOR, ".q-field__native")
                    icons = [
                        i.get_attribute("class") or ""
                        for i in f.find_elements(By.CSS_SELECTOR, "i")
                    ]
                    fields.append({
                        "label": label[0].text.strip() if label else "",
                        "value": native[0].text.strip()[:60] if native else "",
                        "calendar": any("calendar" in c for c in icons),
                        "icons": " ".join(icons)[:120],
                    })
                except Exception:
                    pass
            info["fields"] = fields[:25]

            # 真正的 <input>：placeholder 常常透露格式（例如 MM/DD/YYYY - MM/DD/YYYY
            # 就代表是「一個欄位選一段區間」而不是兩個獨立欄位）
            inputs = []
            for i in self.driver.find_elements(By.CSS_SELECTOR, "input"):
                try:
                    if not i.is_displayed():
                        continue
                    inputs.append({
                        "type": i.get_attribute("type") or "",
                        "placeholder": i.get_attribute("placeholder") or "",
                        "value": (i.get_attribute("value") or "")[:60],
                        "aria": i.get_attribute("aria-label") or "",
                    })
                except Exception:
                    pass
            info["inputs"] = inputs[:25]

            # 日曆彈窗如果開著，記下它是不是區間模式
            popups = self.driver.find_elements(By.CSS_SELECTOR, ".q-date")
            if popups:
                cls = popups[0].get_attribute("class") or ""
                info["date_popup"] = {
                    "class": cls[:200],
                    "range_mode": "range" in cls,
                    "text": popups[0].text.replace("\n", " ")[:200],
                }

            info["body_text"] = self.driver.find_element(By.TAG_NAME, "body").text[:2000]
            info["screenshot"] = self.driver.get_screenshot_as_base64()
        except Exception as e:
            info["capture_error"] = f"{type(e).__name__}: {e}"

        self.captures.append(info)

    # ---------- 登入 ----------

    def open_list_page(self) -> bool:
        """前往清單頁。已經是登入狀態（表格出得來）回 True。"""
        self.driver.get(LIST_URL)
        return self._table_ready(timeout=8)

    def submit_credentials(self, username: str, password: str) -> bool:
        """在登入頁填帳密並送出。

        回傳 True 表示需要接著填郵件驗證碼；False 表示已直接進入清單頁。
        帳密只在這個函式的參數裡存在，不會被記到實例或紀錄上。
        """
        try:
            password_input = WebDriverWait(self.driver, 20).until(
                EC.visibility_of_element_located(
                    (By.CSS_SELECTOR, "input[type='password']")
                )
            )
        except TimeoutException as exc:
            raise LoginError("開不了登入頁，或頁面上找不到密碼欄位") from exc

        try:
            form = password_input.find_element(By.XPATH, "./ancestor::form[1]")
        except Exception:
            form = self.driver

        account_inputs = form.find_elements(
            By.CSS_SELECTOR, "input[type='text'], input[type='email']"
        )
        account_input = next(
            (field_el for field_el in account_inputs if field_el.is_displayed()), None
        )
        if account_input is None:
            raise LoginError("登入頁上找不到帳號欄位")

        account_input.clear()
        account_input.send_keys(username)
        password_input.clear()
        password_input.send_keys(password)

        submit_button = self._visible_submit(form)
        if submit_button is None:
            raise LoginError("登入頁上找不到登入按鈕")
        submit_button.click()

        # 帳密對的話會進 MFA 頁；有些情況（session 還在）會直接進清單頁。
        try:
            WebDriverWait(self.driver, 30).until(
                lambda d: "/mfa-verify" in d.current_url
                or bool(d.find_elements(By.CSS_SELECTOR, "table.q-table tbody tr.q-tr"))
            )
        except TimeoutException as exc:
            raise LoginError(
                "送出帳號密碼後既沒進驗證碼頁、也沒進清單頁，請確認帳號密碼是否正確"
            ) from exc

        return "/mfa-verify" in self.driver.current_url

    def submit_mfa_code(self, code: str) -> None:
        """把使用者填的郵件驗證碼送出。沒通過就丟 MfaRejected，可重試。"""
        try:
            code_input = WebDriverWait(self.driver, 15).until(
                EC.visibility_of_element_located((By.CSS_SELECTOR, "input[type='text']"))
            )
        except TimeoutException as exc:
            raise LoginError("驗證碼頁上找不到輸入欄位") from exc

        try:
            form = code_input.find_element(By.XPATH, "./ancestor::form[1]")
        except Exception:
            form = self.driver

        code_input.clear()
        code_input.send_keys(code)

        submit_button = self._visible_submit(form)
        if submit_button is None:
            raise LoginError("驗證碼頁上找不到驗證按鈕")
        submit_button.click()

        try:
            WebDriverWait(self.driver, 30).until(
                lambda d: "/mfa-verify" not in d.current_url
                or bool(d.find_elements(By.CSS_SELECTOR, "table.q-table tbody tr.q-tr"))
            )
        except TimeoutException as exc:
            raise MfaRejected("驗證碼不正確或已過期") from exc

    def ensure_list_page(self) -> None:
        """確認停在清單頁；沒有就重載一次。登入後 / 跑到一半掉出去時用。"""
        self.driver.get(LIST_URL)
        if not self._table_ready(timeout=60):
            raise LoginError("登入後仍讀不到清單頁，請確認帳號權限與網路")
        self.ensure_chinese_ui()

    def ui_is_chinese(self) -> bool:
        """判斷目前介面是不是中文。

        不能用「有沒有『出庫日期』欄位」來判斷 —— 那是裝載表清單頁專屬的欄位，
        在銷售報表頁上根本不存在，會讓那一頁永遠被判定成英文。改用整頁的中文字
        數量：英文介面下畫面上只剩使用者名字之類的零星中文（實測約 10 個字），
        中文介面則會有大量欄位標題與按鈕文字。
        """
        try:
            text = self.driver.find_element(By.TAG_NAME, "body").text
        except Exception:
            return True  # 讀不到就別亂動，維持現狀
        if len(text.strip()) < 20:
            # 幾乎空白＝頁面還沒渲染完，不是「英文」。這時去點語言鈕只會
            # 亂按一通，還會留下沒有意義的出錯現場。
            return True
        return sum(1 for ch in text if "一" <= ch <= "鿿") >= CJK_THRESHOLD

    def ensure_chinese_ui(self) -> bool:
        """把介面切成中文。

        容器裡每個 session 都是全新的瀏覽器 profile，這個站會回到預設的英文
        介面（本機之所以一直是中文，是因為 chrome_profile 記住了偏好）。
        英文介面下欄位標題、日期格式、日曆月份全都不一樣 —— 與其把每個選擇器
        都做成雙語，不如先把語言切回來，讓雲端跟本機看到同一個畫面。

        切成功回 True。切不過去回 False，此時雙語選擇器會接手。
        """
        if self.ui_is_chinese():
            return True

        for btn in self.driver.find_elements(By.XPATH, LANG_BTN_XPATH):
            try:
                if not btn.is_displayed():
                    continue
                self.driver.execute_script("arguments[0].click();", btn)
                time.sleep(1.5)

                # 有些是下拉選單，點開後還要再選「中文」
                for opt in self.driver.find_elements(By.XPATH, LANG_ZH_OPTION_XPATH):
                    if opt.is_displayed():
                        self.driver.execute_script("arguments[0].click();", opt)
                        time.sleep(1.5)
                        break

                if self.ui_is_chinese():
                    self.log("　已把介面語言切成中文")
                    return True
            except Exception:
                continue

        self.log("　⚠ 介面是英文且切不過去，改用英文欄位名稱繼續")
        self.capture("介面語言切換失敗")
        return False

    def _visible_submit(self, scope):
        buttons = scope.find_elements(By.CSS_SELECTOR, "button[type='submit']")
        return next(
            (b for b in buttons if b.is_displayed() and b.is_enabled()),
            None,
        )

    def _table_ready(self, timeout: int) -> bool:
        """在 timeout 秒內等清單表格出現。"""
        try:
            WebDriverWait(self.driver, timeout).until(
                EC.presence_of_all_elements_located(
                    (By.CSS_SELECTOR, "table.q-table tbody tr.q-tr")
                )
            )
            return True
        except TimeoutException:
            return False

    # ---------- 清單頁操作 ----------

    def read_rows(self) -> list[tuple[str, str]]:
        """回傳目前頁面每一列的 (裝載表編號, 出庫日期)。"""
        out = []
        rows = self.driver.find_elements(By.CSS_SELECTOR, "table.q-table tbody tr.q-tr")
        for r in rows:
            cells = r.find_elements(By.CSS_SELECTOR, "td.q-td")
            if len(cells) >= 3:
                out.append((cells[1].text.strip(), norm(cells[2].text)))
        return out

    def goto_next_page(self) -> bool:
        """按「下一頁」。成功回 True；已是最後一頁回 False。"""
        for b in self.driver.find_elements(
            By.CSS_SELECTOR, "div.q-table__bottom button"
        ):
            if not b.find_elements(By.CSS_SELECTOR, "i.ti-angle-right"):
                continue
            if b.get_attribute("disabled") or not b.is_enabled():
                return False
            b.click()
            time.sleep(1.2)
            return True
        return False

    def read_total_count(self) -> int:
        """讀分頁列上的總筆數，例如「1-10 之 53」的 53。問不到回 0。

        這是進度條 XX/YY 裡 YY 的來源。只有在日期篩選成功時才有意義 ——
        篩選成功的話這個數字就是「該日期共幾筆」；篩選沒生效時它是全部資料
        的總數（五萬多筆），拿來當分母會很荒謬，所以呼叫端要自己判斷。

        Quasar 的分頁文字會隨語言變（of／之／/），所以用「數字-數字 分隔 數字」
        的形狀去抓，不綁特定字串。
        """
        try:
            bottom = self.driver.find_element(By.CSS_SELECTOR, "div.q-table__bottom")
            text = bottom.text
        except Exception:
            return 0

        m = re.search(r"(\d[\d,]*)\s*[-–—~]\s*(\d[\d,]*)\s*\D{1,6}?(\d[\d,]*)", text)
        if not m:
            return 0
        try:
            return int(m.group(3).replace(",", ""))
        except ValueError:
            return 0

    def on_list_page(self) -> bool:
        """目前是否還停在清單頁（用『出庫日期』篩選欄位是否存在來判斷）。"""
        return bool(self.driver.find_elements(By.XPATH, DATE_FIELD_XPATH))

    def date_field_text(self) -> str:
        """『出庫日期』欄位目前顯示的文字。"""
        field_el = self.driver.find_element(By.XPATH, DATE_FIELD_XPATH)
        return field_el.find_element(By.CSS_SELECTOR, "div.q-field__native").text.strip()

    def visible_date_popup(self):
        """目前畫面上那顆日曆彈窗；沒有回 None。

        一律重抓、不留參照：Quasar 選完日期會重繪，舊參照必定 stale。
        """
        for p in self.driver.find_elements(By.CSS_SELECTOR, ".q-date"):
            try:
                if p.is_displayed():
                    return p
            except Exception:
                continue
        return None

    def wait_date_popup_closed(self, timeout: int = 8) -> None:
        """等日曆彈窗收乾淨再進行下一步。

        設完第一個日期馬上開第二個時，上一顆彈窗還在做退場動畫，這時抓到的
        .q-date 是那顆正在被移除的，接下來每個操作都會 StaleElementReference。
        """
        try:
            WebDriverWait(self.driver, timeout).until(
                lambda _: self.visible_date_popup() is None
            )
        except TimeoutException:
            pass

    def _popup_year_month(self, popup=None) -> tuple[int, int]:
        """讀日曆彈窗導覽列目前顯示的 (年, 月)；沒渲染好會輪詢等。"""
        for _ in range(20):  # 最多等約 4 秒
            fresh = self.visible_date_popup()
            if fresh is None:
                time.sleep(0.2)
                continue
            try:
                labels = [
                    e.text.strip()
                    for e in fresh.find_elements(
                        By.CSS_SELECTOR, ".q-date__navigation button span.block"
                    )
                ]
            except StaleElementReferenceException:
                time.sleep(0.2)
                continue
            month = next((MONTHS[t] for t in labels if t in MONTHS), None)
            year = next((int(t) for t in labels if t.isdigit() and len(t) == 4), None)
            if year is not None and month is not None:
                return year, month
            time.sleep(0.2)
        raise RuntimeError("讀不到日曆的年月（導覽列還沒渲染好）")

    def apply_date_filter(self, target: str) -> bool:
        """用日曆彈窗把『出庫日期』設成 target。

        失敗回 False，呼叫端會退回「逐頁掃描＋日期比對」，結果一樣正確。
        """
        want = datetime.strptime(target, "%Y-%m-%d").date()
        try:
            if parse_display_date(self.date_field_text()) == want:
                return True  # 已經是目標日期，不用再點
        except Exception as e:
            # 這裡失敗通常代表整個篩選區塊沒渲染出來 —— 值得留一份現場，
            # 因為同一個欄位也是 on_list_page() 的判斷依據，會連帶影響後面。
            self.log(f"　⚠ 讀不到「出庫日期」欄位（{type(e).__name__}），改用逐頁掃描")
            self.capture("讀不到出庫日期欄位")
            return False

        try:
            field_el = self.driver.find_element(By.XPATH, DATE_FIELD_XPATH)
        except Exception:
            return False
        if not self.set_date_field(field_el, target, label="出庫日期"):
            return False
        time.sleep(1.2)  # 等表格依新篩選重整
        return True

    def _pick_day_in_open_popup(self, y: int, m: int, d: int, label: str) -> bool:
        """在已經開著的日曆裡導覽到 y/m 並點下 d 號。

        每一步都重抓 popup：Quasar 的日曆換月會重繪，抓著同一個參照走完全程
        必定 StaleElementReference。
        """
        cur_y, cur_m = self._popup_year_month()
        delta = (y - cur_y) * 12 + (m - cur_m)
        for _ in range(abs(delta)):
            popup = self.visible_date_popup()
            if popup is None:
                raise StaleElementReferenceException("換月途中日曆消失了")
            # arrows 順序固定：[上個月, 下個月, 去年, 明年]
            arrows = popup.find_elements(By.CSS_SELECTOR, ".q-date__arrow button")
            (arrows[1] if delta > 0 else arrows[0]).click()
            time.sleep(0.35)

        popup = self.visible_date_popup()
        if popup is None:
            raise StaleElementReferenceException("要選日期時日曆消失了")

        # 只點本月的格子（--in）；--fill 是上/下個月補白，不能點
        for btn in popup.find_elements(
            By.CSS_SELECTOR, ".q-date__calendar-item--in button"
        ):
            if btn.text.strip() == str(d):
                self.driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center'});", btn
                )
                self.driver.execute_script("arguments[0].click();", btn)
                return True

        self.log(f"　⚠ 「{label}」的日曆裡找不到 {d} 號")
        self.capture(f"{label} 日曆找不到 {d} 號")
        return False

    def set_date_field(
        self, field_el, target: str, label: str = "日期", field_xpath: str | None = None
    ) -> bool:
        """把任一個 Quasar 日期欄位設成 target（YYYY-MM-DD）。成功回 True。

        銷售詳情報表要連設「起」「迄」兩個欄位，而 Quasar 選完第一個日期會重繪
        整張表單、彈窗也還在做退場動畫，所以這裡不留任何元素參照：給了
        field_xpath 就每次重新定位，並在開新日曆前先等舊的收乾淨。
        """
        want = datetime.strptime(target, "%Y-%m-%d").date()
        y, m, d = (int(x) for x in target.split("-"))

        def field():
            if field_xpath:
                for e in self.driver.find_elements(By.XPATH, field_xpath):
                    try:
                        if e.is_displayed():
                            return e
                    except Exception:
                        continue
            return field_el

        def shown() -> str:
            try:
                return field().find_element(
                    By.CSS_SELECTOR, "div.q-field__native"
                ).text.strip()
            except Exception:
                return ""

        if parse_display_date(shown()) == want:
            return True  # 已經是目標日期，不用再點

        picked = False
        for attempt in (1, 2):
            # 上一個欄位的日曆可能還在退場，這時開新的會抓到那顆將死的
            self.wait_date_popup_closed()
            try:
                el = field()
                self.driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center'});", el
                )
                el.find_element(By.CSS_SELECTOR, "i.ti-calendar").click()
                WebDriverWait(self.driver, 10).until(
                    lambda _: self.visible_date_popup() is not None
                )
            except Exception:
                if attempt == 1:
                    time.sleep(0.8)
                    continue
                self.log(f"　⚠ 打不開「{label}」的日曆")
                self.capture(f"打不開 {label} 日曆")
                return False

            try:
                if not self._pick_day_in_open_popup(y, m, d, label):
                    return False
                picked = True
                break
            except StaleElementReferenceException:
                if attempt == 1:
                    self.log(f"　（「{label}」的日曆重繪了，重試一次）")
                    time.sleep(1)
                    continue
                self.log(f"　⚠ 「{label}」的日曆一直在重繪，放棄")
                self.capture(f"{label} 日曆重繪")
                return False
            except Exception as e:
                self.log(f"　⚠ 操作「{label}」日曆時出錯（{type(e).__name__}）")
                self.capture(f"操作 {label} 日曆出錯")
                return False

        if not picked:
            return False

        # 點頁面標題（無副作用）把日曆關掉，再等欄位確實更新成目標日期
        try:
            self.driver.find_element(By.CSS_SELECTOR, "div.text-subtitle1").click()
        except Exception:
            pass
        try:
            WebDriverWait(self.driver, 10).until(lambda _: parse_display_date(shown()) == want)
        except TimeoutException:
            self.log(f"　⚠ 已點日期但「{label}」欄位沒更新（目前顯示：{shown() or '空白'}）")
            self.capture(f"{label} 欄位沒更新")
            return False
        self.wait_date_popup_closed()  # 讓下一個欄位有乾淨的起點
        return True

    # ---------- 下載 ----------

    def _wait_loading_done(self, timeout: int = 25) -> None:
        """等轉圈圈遮罩消失；等不到就算了，交給後面的點擊重試。"""
        try:
            WebDriverWait(self.driver, timeout).until(
                lambda d: not d.find_elements(By.CSS_SELECTOR, ".q-inner-loading")
            )
        except TimeoutException:
            pass

    def _close_detail_dialog(self, timeout: int = 8) -> None:
        """關掉詳情對話框。

        「檢視」開的是 persistent 的 Quasar modal，ESC／點遮罩都關不掉，
        只能點右上角的關閉(X)。不關會擋住下一筆的「檢視」。
        """
        gone = lambda d: not d.find_elements(By.XPATH, DIALOG_CLOSE_XPATH)
        if gone(self.driver):
            return

        for _ in range(3):
            btns = self.driver.find_elements(By.XPATH, DIALOG_CLOSE_XPATH)
            if not btns:
                return
            try:
                # 用 JS 點，避免被自己的 ripple/動畫擋到
                self.driver.execute_script("arguments[0].click();", btns[0])
            except Exception:
                pass
            try:
                WebDriverWait(self.driver, timeout).until(gone)
                return
            except TimeoutException:
                continue

        try:  # 最後手段：ESC
            ActionChains(self.driver).send_keys(Keys.ESCAPE).perform()
            WebDriverWait(self.driver, 2).until(gone)
            return
        except TimeoutException:
            pass
        self.log("　⚠ 詳情對話框關不掉，可能影響下一筆")

    def _click_robust(self, el) -> None:
        """點一個元素；被遮罩擋住或還沒可互動，就退回用 JS 強制點。"""
        self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
        try:
            el.click()
        except (ElementClickInterceptedException, ElementNotInteractableException):
            self._wait_loading_done(timeout=10)
            try:
                el.click()
            except (ElementClickInterceptedException, ElementNotInteractableException):
                self.driver.execute_script("arguments[0].click();", el)

    def _wait_for_download(self, before: set[Path], timeout: int = DOWNLOAD_TIMEOUT) -> list[Path]:
        """等下載完成（沒有 .crdownload 暫存檔）。"""
        for _ in range(timeout):
            time.sleep(1)
            new = list(set(self.download_dir.iterdir()) - before)
            if new and not any(f.suffix == ".crdownload" for f in new):
                return new
        return []

    def download_row(self, num: str) -> bool:
        """在目前頁面找到 num 那一列，點檢視 → 下載 PDF。"""
        target_row = None
        for r in self.driver.find_elements(By.CSS_SELECTOR, "table.q-table tbody tr.q-tr"):
            cells = r.find_elements(By.CSS_SELECTOR, "td.q-td")
            if len(cells) >= 2 and cells[1].text.strip() == num:
                target_row = r
                break
        if target_row is None:
            self.log(f"　✗ {num}：在目前頁面找不到，跳過")
            return False

        handles_before = self.driver.window_handles[:]
        view_btn = target_row.find_element(
            By.CSS_SELECTOR, "td.td-controls button:nth-of-type(1)"
        )
        self.driver.execute_script(
            "arguments[0].scrollIntoView({block:'center'});", target_row
        )
        self._close_detail_dialog()  # 確保沒有殘留遮罩擋住「檢視」
        url_before = self.driver.current_url
        try:
            view_btn.click()
        except ElementClickInterceptedException:
            self.driver.execute_script("arguments[0].click();", view_btn)

        # 等詳情真的打開（modal／新分頁／換頁都算），而不是硬睡 1 秒。
        # 容器比本機慢，固定睡 1 秒常常還沒開就往下走。
        try:
            WebDriverWait(self.driver, DETAIL_OPEN_TIMEOUT).until(
                lambda d: bool(d.find_elements(By.CSS_SELECTOR, ".q-dialog"))
                or len(d.window_handles) > len(handles_before)
                or d.current_url != url_before
            )
        except TimeoutException:
            self.log(f"　✗ {num}：點了「檢視」但詳情沒有打開")
            self.capture(f"{num} 檢視沒反應")
            return False

        # 有些站會跳新分頁
        new_tab = len(self.driver.window_handles) > len(handles_before)
        if new_tab:
            new_handle = next(
                h for h in self.driver.window_handles if h not in handles_before
            )
            self.driver.switch_to.window(new_handle)

        ok = False
        try:
            # 先等內容載完，再找按鈕。原本的順序是反的（先等按鈕、找到才等
            # loading），在本機因為夠快看不出差別，但在容器上按鈕還沒渲染就
            # 開始倒數，等於白等一輪逾時。
            self._wait_loading_done(timeout=DETAIL_OPEN_TIMEOUT)
            pdf_btn = WebDriverWait(self.driver, PDF_BTN_TIMEOUT).until(
                EC.element_to_be_clickable((By.XPATH, PDF_BTN_XPATH))
            )
            files_before = set(self.download_dir.iterdir())
            self._click_robust(pdf_btn)
            new_files = self._wait_for_download(files_before)
            if new_files:
                self.log(f"　✓ {num}")
                ok = True
            else:
                self.log(f"　✗ {num}：點了下載但等 {DOWNLOAD_TIMEOUT} 秒沒檔案")
                self.capture(f"{num} 下載沒產生檔案")
        except TimeoutException:
            self.log(f"　✗ {num}：詳情頁找不到「下載裝載表 PDF」按鈕")
            self.capture(f"{num} 找不到PDF按鈕")

        # 收尾：詳情若是新分頁就關分頁；若是 Modal 對話框就關對話框（本站是這種）
        if new_tab:
            self.driver.close()
            self.driver.switch_to.window(handles_before[0])
        else:
            self._close_detail_dialog()
        return ok

    def run(self, target_date: str, should_stop: Callable[[], bool] = lambda: False) -> RunResult:
        """抓 target_date（YYYY-MM-DD）當天的全部裝載表 PDF。

        should_stop 讓呼叫端可以中途喊停（使用者離開、session 逾時）。
        """
        result = RunResult(target_date=target_date)
        self.result = result  # 進度頁即時讀這個物件
        self.log(f"目標出庫日期：{target_date}")

        if self.apply_date_filter(target_date):
            # 篩選成功時，分頁列上的總數就是「這一天共幾筆」，可以當進度分母。
            # 篩選沒生效的話那個數字是全部五萬多筆，當分母毫無意義，所以留 0，
            # 前端會改成只顯示「已處理 N 筆」而不畫進度條。
            result.total = self.read_total_count()
            if result.total:
                self.log(f"　已篩選成 {target_date}，共 {result.total} 筆，開始下載")
            else:
                self.log(f"　已篩選成 {target_date}，但讀不到總筆數，開始下載")
        else:
            self.log("　（日期篩選未生效，改用逐頁掃描＋日期比對，結果仍正確）")

        processed: set[str] = set()
        pages_without_progress = 0
        while not should_stop():
            # 在目前頁面找下一筆「未處理、且出庫日期符合」的
            target = None
            saw_older = False
            for num, row_date in self.read_rows():
                if row_date < target_date:
                    saw_older = True  # 已翻到更舊的日期，後面不會再有符合的
                    break
                if row_date == target_date and num not in processed:
                    target = num
                    break

            if target is None:
                if saw_older:
                    break  # 掃過所有符合的了
                pages_without_progress += 1
                if pages_without_progress > MAX_PAGES:
                    self.log(f"　⚠ 連翻 {MAX_PAGES} 頁都沒有可處理的，停止")
                    break
                if not self.goto_next_page():
                    break  # 已是最後一頁
                continue

            pages_without_progress = 0
            processed.add(target)  # 先標記，不論成敗都不會卡在同一筆
            result.found = len(processed)
            if (self.download_dir / f"{target}.pdf").exists():
                self.log(f"略過 {target}（已下載過）")
                result.downloaded += 1
            else:
                pos = f"{result.done + 1}/{result.total}" if result.total else f"第 {result.done + 1} 筆"
                self.log(f"[{pos}] 處理 {target} ...")
                if self.download_row(target):
                    result.downloaded += 1
                else:
                    result.failed.append(target)

            # 萬一詳情是在同分頁打開（離開了清單頁），重載＋重新篩選回到第 1 頁；
            # processed 會略過已下載的，不會重抓。
            if not self.on_list_page():
                self.log("　（偵測到離開清單頁，重新載入並套用篩選後續跑）")
                self.capture(f"{target} 之後離開清單頁")
                self.ensure_list_page()
                self.apply_date_filter(target_date)

        result.found = len(processed)
        return result
