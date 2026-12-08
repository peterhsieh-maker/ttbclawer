"""無互動版爬蟲 —— 虎航新版 ISMS（posisms.tigerairtw.com/P25184W01）。

2026-11 虎航把系統從舊的 ism.tigerairtw.com（Quasar SPA）整個換成這套
Kendo UI（ASP.NET MVC）的 ISMS-銷售管理系統，網址、登入方式、每一個選擇器
全都不一樣，所以這支是照新站實際畫面重寫的，不是改舊的。

跟舊站最大的不同有兩個：

1. **登入改用圖形驗證碼**（不再寄 email 驗證碼）。驗證碼是前端用 jquery-captcha
   當場畫在 <canvas> 上、也在前端比對。我們不繞過它 —— 把那張 canvas 擷成圖片
   交給使用者看、由使用者輸入那 4 個字，其餘自動。登入拆成兩段：
   fill_credentials() 先填帳密並停住等使用者看驗證碼，submit_captcha() 再送出。

2. **報表改成「查詢 → 匯出 Excel」**，不再是逐筆下載 PDF。裝載表的「裝載站別」
   只能單選（TPE／KHH），而匯出會忽略站別、一次給兩站，所以兩站各查一次記下
   裝載表編號、匯出一次，再照編號切成兩張工作表（見 LoadingCrawler）。
   銷售詳情報表的站別有「全部」，一次就涵蓋兩站。

狀態綁在實例上（不是模組全域），因為網站上多個使用者會同時各跑各的。
"""

import os
import time
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from openpyxl import load_workbook
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoAlertPresentException,
    TimeoutException,
    UnexpectedAlertPresentException,
)

# ISMS_BASE_URL 只給自動測試用：把爬蟲指到本機的模擬站台（tests/fake_isms.py），
# 不必真的登入虎航就能把整條流程跑過一遍。正式環境不要設。
BASE_URL = (
    os.environ.get("ISMS_BASE_URL") or "https://posisms.tigerairtw.com/P25184W01"
).rstrip("/")
LOGIN_URL = BASE_URL + "/"
HOME_URL = BASE_URL + "/Home/Index"
LOADING_URL = BASE_URL + "/SMSW0501/Index"   # 裝載表狀態查詢
SALES_URL = BASE_URL + "/SMSW0409/Index"     # 銷售詳情報表

# 容器的 CPU 和到虎航的網路都比辦公室慢，等待時間用環境變數可調，不必改程式重部署。
LOGIN_TIMEOUT = int(os.environ.get("LOGIN_TIMEOUT", "30"))
QUERY_TIMEOUT = int(os.environ.get("QUERY_TIMEOUT", "40"))
DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "120"))

# 出錯時最多留幾張現場（截圖＋頁面資訊）給 /debug 看。一張約 100–200KB，存記憶體。
MAX_CAPTURES = int(os.environ.get("MAX_CAPTURES", "6"))

# 裝載表查詢的固定條件（照使用者需求）：狀態＝有效。
# 「POS是否下載」2026-12-08 起不再指定（使用者要求「都不用選」）：原本固定選
# 「已下載未上傳」，會把未下載、已上傳的裝載表都排除掉。現在完全不去動那個
# 下拉，用的是網站打開查詢對話框時的預設值；實際用到的值會寫進進度紀錄。
DFC_STATUS_VALUE = "0"   # 0=有效 9=無效
STATIONS = ("TPE", "KHH")
# 實際查詢的順序：TPE 放最後。匯出鈕要在「grid 有資料」時按才有反應，而 TPE
# 幾乎每天都有班 —— 最後查它，查完畫面就已經是可以匯出的狀態，不必為了匯出
# 再多查一輪（每輪要重新載入頁面、開對話框、等資料，大約 5～7 秒）。
QUERY_ORDER = ("KHH", "TPE")

# 等匯出檔落地時多久看一次資料夾
DOWNLOAD_POLL_SECONDS = 0.2


class LoginError(RuntimeError):
    """登入流程走不下去（帳密錯、找不到欄位、連不上等）。"""


class SessionExpired(LoginError):
    """虎航那邊的登入已經過期，開報表頁被導回登入頁。這顆瀏覽器不能再沿用了。"""


class CaptchaRejected(RuntimeError):
    """圖形驗證碼填錯 —— 可以讓使用者在同一個 session 換一張再試。"""


@dataclass
class RunResult:
    """一次任務的進度與結果。run() 一開始就建立，過程中持續更新，進度頁即時讀它。"""

    target_date: str
    total: int = 0        # 這份報表總共幾個步驟（進度條的分母）
    step: int = 0         # 做完幾個步驟
    stage: str = ""       # 現在正在做什麼，進度頁直接顯示這句
    found: int = 0        # 找到幾筆資料（裝載表＝兩站的裝載表張數合計）
    downloaded: int = 0   # 產出幾個檔
    failed: list[str] = field(default_factory=list)

    @property
    def done(self) -> int:
        return self.step

    def begin(self, stage: str) -> None:
        """開始做下一個步驟。"""
        self.stage = stage

    def finish_step(self) -> None:
        self.step = min(self.step + 1, self.total) if self.total else self.step + 1


def _fmt_date(target: str) -> tuple[int, int, int]:
    """'YYYY-MM-DD' 或 'YYYYMMDD' → (年, 月, 日)。"""
    s = target.strip().replace("-", "")
    return int(s[:4]), int(s[4:6]), int(s[6:8])


def _date_compact(target: str) -> str:
    """統一成 8 碼 YYYYMMDD（檔名用）。"""
    y, m, d = _fmt_date(target)
    return f"{y:04d}{m:02d}{d:02d}"


class TigerCrawler:
    """登入 + 查詢匯出的共用底盤。一個使用者、一個瀏覽器、一次任務。"""

    def __init__(self, driver, download_dir: Path, log: Callable[[str], None]):
        self.driver = driver
        self.download_dir = Path(download_dir)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.log = log
        self.captures: list[dict] = []
        self.result: Optional[RunResult] = None

    # ---------- 出錯現場 ----------

    def capture(self, label: str) -> None:
        """把當下頁面存起來。雲端沒有螢幕，出問題時這是唯一能看到畫面的辦法。"""
        if len(self.captures) >= MAX_CAPTURES:
            return
        info: dict = {"label": label}
        try:
            info["url"] = self.driver.current_url
            info["title"] = self.driver.title
            texts = []
            for b in self.driver.find_elements(By.CSS_SELECTOR, "button, a.k-button, .btn"):
                try:
                    if b.is_displayed() and b.text.strip():
                        texts.append(b.text.strip().replace("\n", " "))
                except Exception:
                    pass
            info["buttons"] = texts[:40]
            info["grid_total"] = self._grid_total(which=0)
            info["body_text"] = self.driver.find_element(By.TAG_NAME, "body").text[:2000]
            info["screenshot"] = self.driver.get_screenshot_as_base64()
        except Exception as e:
            info["capture_error"] = f"{type(e).__name__}: {e}"
        self.captures.append(info)

    # ---------- 登入 ----------

    def open_login_page(self) -> bool:
        """前往登入頁。

        回傳 True＝需要登入（出現帳密欄位）；False＝其實已經是登入狀態
        （profile 的 cookie 還有效，直接進了首頁），呼叫端可略過驗證碼直接跑。

        容器剛啟動、第一次開這個很重的登入頁時，renderer 偶爾會在資源吃緊下
        沒回應（Timed out receiving message from renderer）。這種是瞬間卡頓，
        重試一次通常就過，所以 driver.get 包一層重試，不要第一下就讓整個登入失敗。
        """
        last_err = None
        for attempt in (1, 2, 3):
            try:
                self.driver.get(LOGIN_URL)
                last_err = None
                break
            except TimeoutException as e:
                last_err = e
                time.sleep(2)
        if last_err is not None:
            raise LoginError(
                "連虎航登入頁時瀏覽器沒有回應（容器資源可能不足）。"
                "稍等再試一次；若常發生，請把部署的記憶體調大。"
            ) from last_err
        try:
            WebDriverWait(self.driver, LOGIN_TIMEOUT).until(
                lambda d: bool(d.find_elements(By.ID, "PW"))
                or "/Home" in d.current_url
                or bool(d.find_elements(By.CSS_SELECTOR, "nav a, .sidebar-menu a"))
            )
        except TimeoutException as exc:
            raise LoginError("連不上虎航登入頁，或頁面載入逾時") from exc
        return bool(self.driver.find_elements(By.ID, "PW"))

    def fill_credentials(self, username: str, password: str) -> None:
        """填帳號與密碼，但不送出（要等使用者輸入驗證碼）。帳密只存在參數裡。"""
        try:
            acc = WebDriverWait(self.driver, LOGIN_TIMEOUT).until(
                EC.visibility_of_element_located((By.ID, "EMPLOYEE_NO"))
            )
        except TimeoutException as exc:
            raise LoginError("登入頁上找不到帳號欄位") from exc
        pw = self.driver.find_element(By.ID, "PW")
        acc.clear()
        acc.send_keys(username)
        pw.clear()
        pw.send_keys(password)

    def captcha_image(self) -> str:
        """把登入頁的驗證碼 canvas 擷成 PNG data URL，交給前端顯示給使用者看。"""
        try:
            WebDriverWait(self.driver, LOGIN_TIMEOUT).until(
                EC.presence_of_element_located((By.ID, "canvas"))
            )
        except TimeoutException as exc:
            raise LoginError("登入頁上找不到驗證碼圖") from exc
        data = self.driver.execute_script(
            "var c=document.getElementById('canvas');"
            "return c && c.toDataURL ? c.toDataURL('image/png') : '';"
        )
        if not data:
            raise LoginError("讀不到驗證碼圖")
        return data

    def refresh_captcha(self) -> str:
        """點一下 canvas 換一張新的驗證碼，回傳新的圖。"""
        try:
            self.driver.execute_script("document.getElementById('canvas').click();")
            time.sleep(0.4)
        except Exception:
            pass
        return self.captcha_image()

    def submit_captcha(self, code: str) -> None:
        """填驗證碼並按登入。

        前端 captcha.valid() 比對失敗會跳 alert 並 return false 擋住送出 ——
        我們偵測到 alert 就當成填錯（CaptchaRejected，可換一張重試）。
        比對通過才會真的送出表單，帳密錯則回到登入頁並顯示訊息（LoginError）。
        """
        try:
            code_input = self.driver.find_element(By.ID, "code")
        except Exception as exc:
            raise LoginError("驗證碼頁上找不到輸入欄位") from exc
        code_input.clear()
        code_input.send_keys(code.strip())

        try:
            self.driver.find_element(By.ID, "LoginBtn").click()
        except ElementClickInterceptedException:
            self.driver.execute_script(
                "document.getElementById('LoginBtn').click();"
            )

        # 驗證碼錯：前端跳 alert。點擊後 alert 可能已經擋住後續，所以先收 alert。
        time.sleep(0.6)
        try:
            alert = self.driver.switch_to.alert
            alert.accept()
            raise CaptchaRejected("圖形驗證碼不正確")
        except NoAlertPresentException:
            pass

        # 驗證碼對 → 表單送出。等進入首頁（側欄選單出現、且密碼欄位消失）；
        # 若回到登入頁並顯示錯誤訊息就是帳密有問題。
        #
        # 不能用「txtErrorMsg 元素存在」當判斷 —— 那個容器在登入頁上一直都在、
        # 只是通常空的，拿它當條件會在還沒登入時就誤判。要看它有沒有「文字」。
        def _logged_in(d) -> bool:
            return (
                "/Home" in d.current_url
                or (bool(d.find_elements(By.CSS_SELECTOR, "nav a, .sidebar-menu a"))
                    and not d.find_elements(By.ID, "PW"))
            )

        def _error_text(d) -> str:
            for e in d.find_elements(By.ID, "txtErrorMsg"):
                t = (e.text or "").strip()
                if t:
                    return t
            return ""

        try:
            WebDriverWait(self.driver, LOGIN_TIMEOUT).until(
                lambda d: _logged_in(d) or bool(_error_text(d))
            )
        except UnexpectedAlertPresentException:
            try:
                self.driver.switch_to.alert.accept()
            except NoAlertPresentException:
                pass
            raise CaptchaRejected("圖形驗證碼不正確")
        except TimeoutException as exc:
            self.capture("送出登入後沒有進入首頁")
            raise LoginError("送出帳密與驗證碼後沒有進入系統，請確認帳號密碼是否正確") from exc

        if not _logged_in(self.driver):
            raise LoginError(_error_text(self.driver) or "帳號或密碼不正確")

    def is_logged_in(self) -> bool:
        return bool(self.driver.find_elements(By.CSS_SELECTOR, "nav a, .sidebar-menu a")) \
            and not self.driver.find_elements(By.ID, "PW")

    # ---------- 查詢頁共用操作 ----------

    def _open_page(self, url: str, search_btn_id: str) -> None:
        """開一個報表頁，等「查詢」按鈕出現並讓頁面的 JS 綁定完成。"""
        self.driver.get(url)
        # 連續抽多份時共用同一次登入；萬一伺服器端 session 已逾時，開報表頁會被
        # 導回登入頁。這時明確告訴使用者要重新登入，而不是丟一個含糊的逾時訊息。
        if self.driver.find_elements(By.ID, "PW"):
            raise SessionExpired("登入階段已逾時，請回首頁重新登入")
        try:
            WebDriverWait(self.driver, QUERY_TIMEOUT).until(
                EC.element_to_be_clickable((By.ID, search_btn_id))
            )
        except TimeoutException as exc:
            if self.driver.find_elements(By.ID, "PW"):
                raise SessionExpired("登入階段已逾時，請回首頁重新登入") from exc
            self.capture("報表頁載入逾時")
            raise LoginError("報表頁載入逾時，請確認帳號是否有這個功能的權限") from exc
        # 等頁面完全就緒：按鈕雖然看得到，但 Kendo 的點擊處理器是在 document.ready
        # 才綁上的，太早點會沒反應。這裡等 readyState 完成再加一點沉澱。
        try:
            WebDriverWait(self.driver, 10).until(
                lambda d: d.execute_script("return document.readyState") == "complete"
            )
        except TimeoutException:
            pass
        time.sleep(0.8)

    def _dialog_open(self) -> bool:
        return any(
            b.is_displayed()
            for b in self.driver.find_elements(By.CSS_SELECTOR, "button.btn-confirm")
        )

    def _open_search_dialog(self, search_btn_id: str) -> None:
        """按「查詢」開出條件對話框，等「確認」鈕出現。

        剛導完頁、或剛匯出完，Kendo 的按鈕點擊處理器可能還沒綁上，這一下點了
        不會有反應。所以用「點一下→等幾秒→沒出現就再點」的重試，而不是點一次
        就死等 —— 後者會白白卡滿整個逾時。

        頭兩下用一般的點擊（跟真人一樣走滑鼠事件），跟一直以來的行為相同。兩下
        都沒反應（已經過了十秒）才開始穿插「直接在頁面裡呼叫按鈕的 click()」：
        headless Chrome 在畫面沒有重繪時會把剛導完頁的滑鼠事件整個吞掉（頁面連
        mousedown 都收不到，實測過），那種情況再點幾次滑鼠都一樣，換一條路才
        過得去。兩種點法觸發的是同一個處理器。

        不一開始就用 JS 點，是因為它不受遮罩阻擋：對話框若只是開得慢，第二下
        一般點擊會被對話框的遮罩擋掉（無害），JS 點擊卻會讓處理器真的再跑一次。
        """
        deadline = time.time() + QUERY_TIMEOUT
        attempt = 0
        while time.time() < deadline:
            if self._dialog_open():
                return
            attempt += 1
            try:
                if attempt < 3 or attempt % 2 == 0:
                    self.driver.find_element(By.ID, search_btn_id).click()
                else:
                    self.driver.execute_script(
                        "var b=document.getElementById(arguments[0]); if(b) b.click();",
                        search_btn_id,
                    )
            except Exception:
                pass
            try:
                WebDriverWait(self.driver, 5).until(lambda _: self._dialog_open())
                return
            except TimeoutException:
                continue
        self.capture("查詢條件對話框沒有出現")
        raise LoginError("查詢條件對話框沒有出現")

    def _wait_widgets(self, ids: list[str]) -> None:
        """等對話框裡指定的 Kendo 元件都初始化好再設值。

        「確認」鈕出現 ≠ 裡面的下拉／日期元件就緒。全新的 headless 瀏覽器比較慢，
        元件還沒 init 時 jQuery('#id').data('kendoXxx') 是 undefined，直接在上面
        呼叫 .value() 會 'Cannot read properties of undefined'。這裡先等它們都在。
        """
        try:
            WebDriverWait(self.driver, QUERY_TIMEOUT).until(
                lambda d: d.execute_script(
                    "return arguments[0].every(function(id){"
                    "  var el=window.jQuery ? jQuery('#'+id) : null;"
                    "  return el && el.length && (el.data('kendoDropDownList')"
                    "    || el.data('kendoDatePicker') || el.data('kendoComboBox'));"
                    "});",
                    ids,
                )
            )
        except TimeoutException:
            self.capture("查詢條件元件載入逾時")
            raise LoginError("查詢條件沒有正常載入，請重試")

    def _confirm_dialog(self) -> None:
        """按對話框的「確認」送出查詢，等對話框收掉、資料載完。"""
        self.driver.find_element(By.CSS_SELECTOR, "button.btn-confirm").click()
        # 等對話框關閉
        try:
            WebDriverWait(self.driver, QUERY_TIMEOUT).until(
                lambda d: not any(
                    b.is_displayed() for b in d.find_elements(By.CSS_SELECTOR, "button.btn-confirm")
                )
            )
        except TimeoutException:
            pass
        self._wait_grid_loaded()

    def _wait_grid_loaded(self) -> None:
        """等 Kendo grid 的載入遮罩消失。"""
        try:
            WebDriverWait(self.driver, QUERY_TIMEOUT).until(
                lambda d: not d.find_elements(By.CSS_SELECTOR, ".k-loading-mask")
            )
        except TimeoutException:
            pass
        time.sleep(1.2)  # 讓 dataSource 填完

    def _grid_total(self, which: int = 0) -> int:
        """讀第 which 個 kendo grid 目前的資料筆數；讀不到回 -1。"""
        try:
            val = self.driver.execute_script(
                "var gs=document.querySelectorAll('.k-grid');"
                "if(!gs.length||arguments[0]>=gs.length) return -1;"
                "var g=window.jQuery ? jQuery(gs[arguments[0]]).data('kendoGrid') : null;"
                "return g ? g.dataSource.total() : -1;",
                which,
            )
            return int(val)
        except Exception:
            return -1

    def _set_download_dir(self) -> None:
        """每次匯出前重申下載資料夾（headless 下 CDP 比 prefs 可靠）。"""
        try:
            self.driver.execute_cdp_cmd(
                "Browser.setDownloadBehavior",
                {"behavior": "allow", "downloadPath": str(self.download_dir)},
            )
        except Exception:
            pass

    def _export(self, export_btn_id: str) -> Optional[Path]:
        """按「匯出」並等 xlsx 落地，回傳檔案路徑；逾時沒檔案回 None。

        「落地」的判斷是：這次新出現的 xlsx、旁邊沒有還在寫的 .crdownload、
        而且連續兩次看到的大小相同且不是 0。只看「檔名出現了」會有極短的空窗
        讀到還沒寫完的檔；多等一輪（0.2 秒）就能確定。
        """
        self._set_download_dir()
        before = set(self.download_dir.iterdir())
        self.driver.find_element(By.ID, export_btn_id).click()

        deadline = time.monotonic() + DOWNLOAD_TIMEOUT
        sizes: dict[Path, int] = {}
        while time.monotonic() < deadline:
            time.sleep(DOWNLOAD_POLL_SECONDS)
            try:
                new = set(self.download_dir.iterdir()) - before
            except OSError:
                continue
            if any(f.name.endswith(".crdownload") for f in new):
                sizes.clear()      # Chrome 還在寫，等它改名成正式檔名
                continue
            for f in sorted(new):
                if f.suffix.lower() != ".xlsx":
                    continue
                try:
                    size = f.stat().st_size
                except OSError:
                    continue
                if size > 0 and sizes.get(f) == size:
                    return f
                sizes[f] = size
        return None


class LoadingCrawler(TigerCrawler):
    """裝載表狀態查詢。

    匯出的檔案本身「沒有站別欄位」，而使用者要分站別的兩張工作表。

    2026-11-02 實測時，網站的「匯出」會忽略「裝載站別」、一次把兩站都給出來，
    所以當時只匯出一次再照裝載表編號切。2026-11-18 前後這個行為變了：匯出開始
    只給畫面上那一站 —— 程式停在 TPE 按匯出，KHH 分頁就整整三個星期都是空的
    （那幾天高雄照樣有班，銷售報表裡看得到）。

    所以現在不再假設匯出含不含另一站，兩種都要對：
      1. 查 KHH，記下它的裝載表編號；有資料就當場匯出。
      2. 查 TPE，同上。若前一個匯出檔已經含有這一站的全部（＝匯出不看站別），
         就沿用那個檔，不再匯出第二次。
      3. 每一站的分頁取自含有它的那個檔，再把屬於另一站的裝載表刪掉。
    """

    # 匯出檔的欄位位置（第 0 欄＝航班起飛日期，第 2 欄＝裝載表編號）
    _COL_DATE = 0
    _COL_DFR = 2

    def _query(self, station: str, target_date: str) -> tuple[int, set[str]]:
        """查某站某天，回傳 (grid 筆數, 該站所有裝載表編號集合)。

        grid 是前端分頁（資料一次全載），所以 dataSource.data() 拿得到全部列，
        不是只有畫面上那一頁。
        """
        y, m, d = _fmt_date(target_date)
        self._open_page(LOADING_URL, "SearchButton")
        self._open_search_dialog("SearchButton")
        self._wait_widgets(["ddlLOAD_STATION", "ddlPOS_STATUS", "ddlDFC_STATUS", "dpkDF_DATE"])
        self.driver.execute_script(
            """
            jQuery('#ddlLOAD_STATION').data('kendoDropDownList').value(arguments[0]);
            jQuery('#ddlDFC_STATUS').data('kendoDropDownList').value(arguments[1]);
            jQuery('#dpkDF_DATE').data('kendoDatePicker').value(new Date(arguments[2],arguments[3]-1,arguments[4]));
            """,
            station, DFC_STATUS_VALUE, y, m, d,
        )
        # 「POS是否下載」不指定。把網站自己的預設值讀回來記著，進度紀錄裡看得到
        # 這次查詢實際是用什麼條件（預設若不是「全部」，從這裡就看得出來）。
        try:
            pos = self.driver.execute_script(
                "var w=jQuery('#ddlPOS_STATUS').data('kendoDropDownList');"
                "if(!w) return null;"
                "var v=w.value(), t=(typeof w.text==='function') ? w.text() : '';"
                "return [v==null ? '' : String(v), t==null ? '' : String(t)];"
            )
        except Exception:
            pos = None
        if pos is not None:
            value, text = pos
            self.pos_filter = text or (f"值 {value}" if value else "未指定（全部）")
        self._confirm_dialog()
        info = self.driver.execute_script(
            "var gs=document.querySelectorAll('.k-grid');"
            "if(!gs.length) return {total:-1, ids:[]};"
            "var g=jQuery(gs[0]).data('kendoGrid');"
            "if(!g) return {total:-1, ids:[]};"
            "return {total:g.dataSource.total(),"
            " ids:g.dataSource.data().map(function(r){return String(r.DFR_ID);})};"
        )
        try:
            total = int(info.get("total", -1))
        except Exception:
            total = -1
        ids = set(info.get("ids") or [])
        return total, ids

    def run(self, target_date: str, should_stop: Callable[[], bool] = lambda: False) -> RunResult:
        """抓 target_date（YYYY-MM-DD）當天 TPE＋KHH 的裝載表，輸出兩張工作表的 xlsx。"""
        # 三個步驟：KHH（查詢＋匯出）、TPE（查詢＋匯出）、整理成兩張工作表
        result = RunResult(target_date=target_date, total=len(QUERY_ORDER) + 1)
        self.result = result
        self.log(f"航班起飛日期：{target_date}")
        datec = _date_compact(target_date)

        station_ids: dict[str, set[str]] = {}
        exports: dict[str, Path] = {}          # 站別 → 含有該站資料的匯出檔
        export_ids: dict[Path, set[str]] = {}  # 匯出檔 → 裡面有哪些裝載表編號
        for station in QUERY_ORDER:
            if should_stop():
                return result
            result.begin(f"查詢 {station} 當天的裝載表 ...")
            try:
                total, ids = self._query(station, target_date)
            except LoginError:
                raise
            except Exception as e:
                self.log(f"　✗ {station} 查詢出錯：{type(e).__name__}: {e}")
                self.capture(f"{station} 查詢出錯")
                result.failed.append(station)
                result.finish_step()
                continue
            station_ids[station] = ids
            if not station_ids.keys() - {station}:
                self.log(f"　查詢條件：狀態＝有效，POS是否下載＝{getattr(self, 'pos_filter', '未指定')}")
            self.log(f"　{station}：當天 {max(total, 0)} 張")
            if not ids:
                result.finish_step()
                continue

            # 前面匯出的檔若已經含有這一站的全部（網站匯出不看站別時就會這樣），
            # 直接沿用，不必再匯出一次。
            reuse = next((p for p, got in export_ids.items() if ids <= got), None)
            if reuse is not None:
                exports[station] = reuse
                result.finish_step()
                continue

            # 畫面現在就是這一站、而且有資料，正是可以按匯出的時候
            result.begin(f"匯出 {station} ...")
            path = self._export("ExportButton")
            if path is None:
                self.log(f"　✗ {station} 按了匯出但等 {DOWNLOAD_TIMEOUT} 秒沒有檔案")
                self.capture(f"{station} 匯出沒產生檔案")
                result.failed.append(f"{station} 匯出失敗")
                result.finish_step()
                continue
            # 兩站匯出的檔名相同，先改名免得互相蓋掉
            raw = self.download_dir / f"_raw_{station}.xlsx"
            try:
                if raw.exists():
                    raw.unlink()
                path = path.rename(raw)
            except OSError:
                pass
            exports[station] = path
            export_ids[path] = self._export_ids(path, datec)
            result.finish_step()

        if not exports:
            if not result.failed:
                self.log("當日兩站都查無資料")
            result.begin("")
            return result
        if should_stop():
            return result

        result.begin("整理成 TPE／KHH 兩張工作表 ...")
        out_path = self.download_dir / f"裝載表_{datec}.xlsx"
        counts, unknown = self._build_workbook(exports, out_path, target_date, station_ids)
        # 整理完就把原始匯出檔刪掉，/files 只留做好的那一個
        for path in set(exports.values()):
            try:
                if path != out_path:
                    path.unlink()
            except OSError:
                pass

        for station in STATIONS:
            self.log(f"　{station} 分頁：{counts.get(station, 0)} 張")
        if unknown:
            self.log(f"　⚠ 有 {len(unknown)} 張判不出站別，留在匯出它的那一站：{'、'.join(unknown)}")
        result.found = sum(counts.values())
        result.downloaded = 1
        result.finish_step()
        result.begin("")
        self.log(f"完成，已產出 {out_path.name}（TPE／KHH 兩張工作表）")
        return result

    # ---------- 匯出檔的整理 ----------

    def _blocks(self, ws, datec: str) -> list[tuple[int, int, str]]:
        """工作表裡每張裝載表的 (起列, 迄列, 裝載表編號)。

        巢狀結構：第 1 列是欄位標題；之後每張裝載表 ＝ 一列主資料（第 0 欄是 8 碼
        日期）＋ 底下若干列車櫃明細（第 0 欄是車櫃號碼之類、不是日期）。
        """
        max_row = ws.max_row
        main_rows = [
            r for r in range(1, max_row + 1)
            if str(ws.cell(row=r, column=self._COL_DATE + 1).value) == datec
        ]
        blocks = []
        for i, start in enumerate(main_rows):
            end = main_rows[i + 1] - 1 if i + 1 < len(main_rows) else max_row
            dfr = ws.cell(row=start, column=self._COL_DFR + 1).value
            blocks.append((start, end, str(dfr) if dfr is not None else ""))
        return blocks

    def _export_ids(self, path: Path, datec: str) -> set[str]:
        try:
            ws = load_workbook(path).worksheets[0]
            return {dfr for _, _, dfr in self._blocks(ws, datec)}
        except Exception:
            return set()

    def _build_workbook(
        self, exports: dict[str, Path], out_path: Path, target_date: str,
        station_ids: dict[str, set[str]],
    ) -> tuple[dict[str, int], list[str]]:
        """把各站的匯出檔做成一個檔、TPE／KHH 兩張工作表，並保留原本格式。

        每一站的分頁來自「含有它的那個匯出檔」，再把屬於另一站的裝載表刪掉。
        所以不管網站的匯出看不看站別都對：看站別時每個檔本來就只有自己那一站，
        沒東西可刪；不看站別時兩站共用同一個檔，各自刪掉對方的。

        做法是「留著整張工作表、刪掉不要的列」，不是把值重搬一遍 —— 字體、
        顏色、欄寬、標題樣式這些格式才會跟著原本的匯出檔一起保留。

        回傳 (各站張數, 判不出站別的編號清單)。
        """
        datec = _date_compact(target_date)
        counts = {s: 0 for s in STATIONS}
        unknown: list[str] = []
        known = {s: station_ids.get(s, set()) for s in STATIONS}

        # 沒有自己匯出檔的站（當天沒班）借另一站的檔來做一張只有標題的分頁
        fallback = next(iter(exports.values()))
        source = {s: exports.get(s, fallback) for s in STATIONS}

        def prune(ws, station: str, keep_unknown: bool) -> None:
            """只留這一站的裝載表。keep_unknown：判不出站別的要不要也留著。"""
            others = set().union(*(known[o] for o in STATIONS if o != station))
            doomed = []
            for start, end, dfr in self._blocks(ws, datec):
                if dfr in known[station]:
                    counts[station] += 1
                elif keep_unknown and dfr not in others:
                    counts[station] += 1
                    if dfr not in unknown:
                        unknown.append(dfr)
                else:
                    doomed.append((start, end))
            # 由下往上刪，列號才不會因為刪除而位移
            for start, end in sorted(doomed, reverse=True):
                ws.delete_rows(start, end - start + 1)

        first, second = STATIONS
        wb = load_workbook(source[first])  # 不開 read_only，才讀得到樣式
        ws_first = wb.worksheets[0]
        ws_first.title = first
        if source[second] == source[first]:
            # 同一個檔：整張複製一份（連樣式、欄寬），兩張各刪各的
            ws_second = wb.copy_worksheet(ws_first)
        else:
            ws_second = wb.create_sheet()
            _copy_sheet(load_workbook(source[second]).worksheets[0], ws_second)
        ws_second.title = second
        # 判不出站別的裝載表留在「匯出它的那個檔」所屬的分頁。兩站共用同一個檔時
        # 只留在第一張（TPE），不要兩邊各出現一次；借別站的檔做空分頁時不留。
        shared = source[second] == source[first]
        prune(ws_first, first, keep_unknown=first in exports or shared)
        prune(ws_second, second, keep_unknown=second in exports and not shared)

        wb.save(out_path)
        return counts, unknown


def _copy_sheet(src, dst) -> None:
    """把另一個活頁簿裡的工作表搬過來，連樣式、欄寬、列高一起。

    openpyxl 的 copy_worksheet 只能在同一個活頁簿裡複製，跨檔要自己搬。
    """
    for (row, col), cell in src._cells.items():
        new = dst.cell(row=row, column=col, value=cell.value)
        if cell.has_style:
            new.font = copy(cell.font)
            new.fill = copy(cell.fill)
            new.border = copy(cell.border)
            new.alignment = copy(cell.alignment)
            new.protection = copy(cell.protection)
            new.number_format = cell.number_format
    for key, dim in src.column_dimensions.items():
        dst.column_dimensions[key].width = dim.width
        dst.column_dimensions[key].hidden = dim.hidden
    for key, dim in src.row_dimensions.items():
        if dim.height is not None:
            dst.row_dimensions[key].height = dim.height

