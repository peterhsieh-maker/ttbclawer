# -*- coding: utf-8 -*-
"""用一顆真的瀏覽器把畫面從頭點到尾：頁面上的 JavaScript 有沒有壞，只有這樣才看得出來。

    .venv\\Scripts\\python.exe tests\\e2e_ui.py [截圖要放的資料夾]

tests/e2e_isms.py 是用 HTTP 直接打後端，頁面裡的 JS（輪詢、自動下載、分頁切換、
拖曳上傳）它一行都不會執行。這支補上那一段：像同事一樣填表、看驗證碼、等進度、
確認檔案真的自動存下來了，並檢查瀏覽器 console 沒有錯誤。虎航那一側一樣是
tests/fake_isms.py 的假站台。
"""

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

APP_PORT = 18181
FAKE_PORT = 18202
os.environ["ISMS_BASE_URL"] = f"http://127.0.0.1:{FAKE_PORT}/P25184W01"
os.environ.setdefault("SECRET_KEY", "ui-test-secret")

from selenium.webdriver.common.by import By  # noqa: E402
from selenium.webdriver.support.ui import WebDriverWait  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

import app as app_module  # noqa: E402
from scraper import browser  # noqa: E402
from tests import fake_isms  # noqa: E402
from tests.test_units import tiger_inputs  # noqa: E402

APP = f"http://127.0.0.1:{APP_PORT}"
failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  —— {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


class Walker:
    def __init__(self, shots: Path):
        self.base = Path(tempfile.mkdtemp(prefix="ttb_ui_"))
        self.downloads = self.base / "dl"
        self.shots = shots
        self.d = browser.create_driver(self.base / "profile", self.downloads)
        self.n = 0

    def shot(self, name: str) -> None:
        self.n += 1
        self.d.save_screenshot(str(self.shots / f"{self.n:02d}_{name}.png"))

    def wait(self, cond, timeout: float = 60, what: str = ""):
        try:
            return WebDriverWait(self.d, timeout, poll_frequency=0.2).until(cond)
        except Exception:
            self.shot("timeout")
            raise TimeoutError(f"等不到：{what}（現在在 {self.d.current_url}）")

    def text(self, css: str) -> str:
        return self.d.find_element(By.CSS_SELECTOR, css).text

    def visible(self, css: str) -> bool:
        els = self.d.find_elements(By.CSS_SELECTOR, css)
        return bool(els) and els[0].is_displayed()

    def console_errors(self) -> list[str]:
        return [e["message"] for e in self.d.get_log("browser")
                if e["level"] == "SEVERE" and "favicon" not in e["message"]]

    def set_date(self, element_id: str, value: str) -> None:
        self.d.execute_script(
            "var e=document.getElementById(arguments[0]); e.value=arguments[1];"
            "e.dispatchEvent(new Event('change', {bubbles:true}));", element_id, value)

    def downloaded(self, name: str, timeout: float = 20) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if (self.downloads / name).exists():
                return True
            time.sleep(0.2)
        return False

    def close(self) -> None:
        browser.destroy_session_dir(self.d, self.base)


def walk(w: Walker) -> None:
    d = w.d
    print("\n== 首頁與分頁切換")
    d.get(APP + "/")
    check("首頁標題", d.title == "虎航報表下載", d.title)
    check("預設在裝載表分頁", w.visible("#pane-loading") and not w.visible("#pane-sales"))
    d.find_element(By.CSS_SELECTOR, '.tab[data-job="sales"]').click()
    check("切到銷售詳情報表：日期區間出現、單日欄位收起",
          w.visible("#pane-sales") and not w.visible("#pane-loading")
          and d.find_element(By.ID, "job_type").get_attribute("value") == "sales")
    check("收起來的欄位有一起停用", not d.find_element(By.ID, "target_date").is_enabled())
    w.shot("index_sales_tab")
    d.find_element(By.CSS_SELECTOR, '.tab[data-job="loading"]').click()

    print("\n== 登入 → 等待頁 → 驗證碼頁")
    d.find_element(By.ID, "username").send_keys(fake_isms.USER)
    d.find_element(By.ID, "password").send_keys(fake_isms.PASSWORD)
    check("「記住帳號」預設不勾（要使用者自己選）", not d.find_element(By.ID, "remember").is_selected())
    d.find_element(By.ID, "remember").click()
    w.set_date("target_date", "2026-11-17")
    w.shot("index_filled")
    d.find_element(By.ID, "submit-btn").click()
    w.wait(lambda x: "/captcha" in x.current_url or "/progress" in x.current_url, what="驗證碼頁")
    check("等待頁自己轉到驗證碼頁", "/captcha" in d.current_url, d.current_url)
    check("驗證碼圖有顯示",
          d.execute_script("var i=document.querySelector('img.captcha-img'); return !!(i && i.naturalWidth > 0);"))
    w.shot("captcha")

    d.find_element(By.ID, "refresh-btn").click()       # 換一張 → 假站台換成第二組
    w.wait(lambda x: x.find_elements(By.ID, "code"), what="換一張之後的驗證碼頁")
    d.find_element(By.ID, "code").send_keys(fake_isms.CODES[1])
    d.find_element(By.ID, "captcha-btn").click()

    print("\n== 進度頁：即時進度、完成後自動下載")
    w.wait(lambda x: "/progress" in x.current_url, what="進度頁")
    w.wait(lambda x: x.find_element(By.ID, "heading").text == "完成", timeout=90, what="跑完")
    check("自動下載真的把檔案存下來了", w.downloaded("裝載表_20261117.xlsx"))
    check("總結文字", "共 7 張裝載表" in w.text("#summary"), w.text("#summary"))
    check("進度條走到 100%", w.text("#progress-pct") == "100%", w.text("#progress-pct"))
    check("log 有內容", "TPE：當天 5 張" in w.text("#log"), w.text("#log"))
    check("下載鈕變成「重新下載」", w.text("#download-btn") == "重新下載", w.text("#download-btn"))
    check("有「再抓一份」，沒有「結束並回首頁」", w.visible("#again-form button") and not w.visible("#finish-form"))
    check("只有一個檔，不顯示「逐一下載」", not w.visible("#files-form"))
    w.shot("progress_done")

    d.refresh()
    w.wait(lambda x: x.find_element(By.ID, "heading").text == "完成", what="重新整理後的進度頁")
    time.sleep(1.5)
    check("重新整理不會再自動下載一次",
          len(list(w.downloads.glob("裝載表_20261117*.xlsx"))) == 1
          and "已經下載過了" in w.text("#subtitle"), w.text("#subtitle"))

    print("\n== 再抓一份：銷售詳情報表")
    d.find_element(By.CSS_SELECTOR, "#again-form button").click()
    w.wait(lambda x: "/again" in x.current_url, what="再抓一份頁")
    check("記得上一份是裝載表", w.visible("#pane-loading"))
    d.find_element(By.CSS_SELECTOR, '.tab[data-job="sales"]').click()
    w.set_date("date_from", "2026-11-02")
    w.set_date("date_to", "2026-11-04")
    w.shot("again_sales")
    d.find_element(By.ID, "submit-btn").click()
    w.wait(lambda x: "/progress" in x.current_url, what="進度頁")
    check("標題跟著報表種類走", "銷售詳情報表" in w.text("#heading") or w.text("#heading") == "完成", w.text("#heading"))
    w.wait(lambda x: x.find_element(By.ID, "heading").text == "完成", timeout=90, what="銷售報表跑完")
    check("銷售報表自動存下來了", w.downloaded("銷售詳情報表_20261102-20261104.xlsx"))
    check("銷售報表的總結文字", "共 9 筆銷售明細" in w.text("#summary"), w.text("#summary"))

    print("\n== 查無資料")
    d.find_element(By.CSS_SELECTOR, "#again-form button").click()
    w.wait(lambda x: "/again" in x.current_url, what="再抓一份頁")
    d.find_element(By.CSS_SELECTOR, '.tab[data-job="loading"]').click()
    w.set_date("target_date", "2026-11-01")
    d.find_element(By.ID, "submit-btn").click()
    w.wait(lambda x: "/progress" in x.current_url, what="進度頁")
    w.wait(lambda x: x.find_element(By.ID, "heading").text == "完成", timeout=90, what="查無資料那份跑完")
    check("查無資料講清楚、不顯示下載鈕",
          "查無資料" in w.text("#summary") and not w.visible("#download-form"), w.text("#summary"))
    w.shot("progress_nodata")

    print("\n== 結束")
    # 畫面上沒有「結束」鈕（使用者要求拿掉），平常靠閒置逾時登出；測試裡直接叫後端結束
    d.execute_script("return fetch('/finish', {method: 'POST'}).then(function () { return true; });")
    d.get(APP + "/")
    w.wait(lambda x: x.find_elements(By.ID, "login-form"), what="回到首頁")
    check("結束後回到登入表單", w.visible("#login-form"))
    check("勾了「記住帳號」：帳號有帶回來、報表種類也記得",
          d.find_element(By.ID, "username").get_attribute("value") == fake_isms.USER and w.visible("#pane-loading"))
    check("虎航流程全程 console 沒有錯誤", not w.console_errors(), str(w.console_errors()))

    print("\n== 密碼打錯")
    d.find_element(By.ID, "password").send_keys("wrong")
    w.set_date("target_date", "2026-11-17")
    d.find_element(By.ID, "submit-btn").click()
    w.wait(lambda x: x.find_elements(By.ID, "code"), what="驗證碼頁")
    d.find_element(By.ID, "code").send_keys(fake_isms.CODES[0])
    d.find_element(By.ID, "captcha-btn").click()
    w.wait(lambda x: "/progress" in x.current_url, what="進度頁")
    w.wait(lambda x: x.find_element(By.ID, "heading").text == "執行中斷", what="錯誤畫面")
    check("顯示站台的錯誤訊息", "帳號或密碼錯誤" in w.text("#summary"), w.text("#summary"))
    check("沒登入成功：不給「再抓一份」，只有回首頁", not w.visible("#again-form") and w.visible("#finish-form button"))
    w.shot("progress_error")
    d.find_element(By.CSS_SELECTOR, "#finish-form button").click()
    w.wait(lambda x: x.find_elements(By.ID, "login-form"), what="回到首頁")

    print("\n== 採購物流部：上傳、計算、下載")
    erp, tiger = tiger_inputs()
    (w.base / "ERP.xlsx").write_bytes(erp)
    (w.base / "tiger.xlsx").write_bytes(tiger)
    d.get(APP + "/purchasing")
    d.find_element(By.ID, "tiger-erp").send_keys(str(w.base / "ERP.xlsx"))
    d.find_element(By.ID, "tiger-tiger").send_keys(str(w.base / "tiger.xlsx"))
    check("選好檔案後框裡顯示檔名", "ERP.xlsx" in d.find_element(By.ID, "tiger-erp").find_element(By.XPATH, "..").text)
    form = d.find_element(By.CSS_SELECTOR, 'form[data-filename="虎航ERP比對.xlsx"]')
    form.find_element(By.CSS_SELECTOR, "button[type=submit]").click()
    w.wait(lambda x: form.find_element(By.CSS_SELECTOR, ".result").is_displayed(), what="比對結果")
    check("顯示筆數", "共 4 筆" in form.find_element(By.CSS_SELECTOR, ".result").text,
          form.find_element(By.CSS_SELECTOR, ".result").text)
    check("比對結果存下來了", w.downloaded("虎航ERP比對.xlsx"))
    w.shot("purchasing")

    # 上傳顛倒：錯誤訊息要顯示在頁面上，而不是整頁壞掉
    d.get(APP + "/purchasing")
    d.find_element(By.ID, "tiger-erp").send_keys(str(w.base / "tiger.xlsx"))
    d.find_element(By.ID, "tiger-tiger").send_keys(str(w.base / "ERP.xlsx"))
    form = d.find_element(By.CSS_SELECTOR, 'form[data-filename="虎航ERP比對.xlsx"]')
    form.find_element(By.CSS_SELECTOR, "button[type=submit]").click()
    w.wait(lambda x: form.find_element(By.CSS_SELECTOR, ".result").is_displayed(), what="錯誤訊息")
    check("檔案傳錯會講原因", "找不到" in form.find_element(By.CSS_SELECTOR, ".result").text)
    # 上傳錯檔時伺服器回 400，瀏覽器會在 console 記一筆「資源載入失敗」，那是預期的
    d.get_log("browser")

    print("\n== 同業比價：全部一起跑（四個站換成假的爬蟲，不打別人家的網站）")
    d.get(APP + "/market")
    check("四個來源都列出來", len(d.find_elements(By.CSS_SELECTOR, ".src")) == 4)
    d.find_element(By.ID, "run-all").click()
    w.wait(lambda x: len([c for c in x.find_elements(By.CSS_SELECTOR, ".chip.running") if c.is_displayed()]) >= 2,
           timeout=10, what="兩個以上的來源同時在跑")
    check("各站是同時跑的，而且跑的時候按鈕鎖住",
          not d.find_element(By.ID, "run-all").is_enabled() and w.visible("#stop-btn"))
    w.wait(lambda x: "完成" in x.find_element(By.ID, "notice").text, timeout=30, what="同業比價跑完")

    def chip(key: str) -> str:
        return w.text(f'.src[data-key="{key}"] .chip')

    def stat(key: str) -> str:
        return w.text(f'.src[data-key="{key}"] .src-stat')

    check("正常的站標「完成」", chip("skm") == "完成" and chip("starlux") == "完成", f"{chip('skm')} {chip('starlux')}")
    check("資料不完整的站標「完成（不完整）」並寫出原因",
          chip("everrich") == "完成（不完整）" and "有品牌被對方擋下" in stat("everrich"), f"{chip('everrich')} {stat('everrich')}")
    check("沒抓到東西的站標「失敗」", chip("eva") == "失敗" and "沒有抓到任何商品" in stat("eva"), f"{chip('eva')} {stat('eva')}")
    notice = w.text("#notice")
    check("總結講清楚哪個失敗、哪個不完整", "長榮 失敗" in notice and "昇恆昌 的資料不完整" in notice, notice)
    links = d.find_elements(By.CSS_SELECTOR, "#downloads a")
    check("列出打包檔＋三個站的檔案（失敗的那站沒有檔）", len(links) == 4, str([a.text for a in links]))
    check("跑完按鈕解鎖、停止鈕收起", d.find_element(By.ID, "run-all").is_enabled() and not w.visible("#stop-btn"))
    target = next(a for a in links if a.text.startswith("昇恆昌_"))
    name = target.text.split(".xlsx")[0] + ".xlsx"
    target.click()
    check("點檔名就下載得到", w.downloaded(name), name)
    w.shot("market_done")

    d.refresh()
    w.wait(lambda x: "完成" in x.find_element(By.ID, "notice").text, timeout=15, what="重新整理後接回結果")
    check("重新整理後結果還在", len(d.find_elements(By.CSS_SELECTOR, "#downloads a")) == 4)

    d.find_element(By.CSS_SELECTOR, '.src[data-key="starlux"] button.run').click()
    w.wait(lambda x: "全部完成" in x.find_element(By.ID, "notice").text, timeout=30, what="單跑一站")
    check("只跑一站：只有一個檔、不打包，別站的舊狀態清掉",
          len(d.find_elements(By.CSS_SELECTOR, "#downloads a")) == 1 and not w.visible('.src[data-key="eva"] .chip'))

    print("\n== 分析 Prompt 與錯誤頁")
    d.find_element(By.CSS_SELECTOR, "#prompt-box summary").click()
    check("分析 Prompt 展得開", w.visible("#prompt-text"))
    w.shot("market")
    d.get(APP + "/沒有這一頁")
    check("404 是中文說明頁", "找不到這個頁面" in w.text("h1"), w.text("h1"))
    w.shot("404")
    check("這幾頁 console 沒有錯誤",
          not [m for m in w.console_errors() if "404" not in m], str(w.console_errors()))


def use_fake_market_sources() -> None:
    """把四個站的爬蟲換成假的：各跑一秒左右，一個正常、一個資料不完整、一個抓不到東西。

    這支測的是頁面（輪詢、進度條、狀態標籤、下載連結），不是爬蟲本身，
    沒有理由為了測畫面去打別人家的網站。
    """
    import dataclasses

    import market

    def crawl(rows: int, warn: str = ""):
        def run(rep):
            rep.set_total(4)
            for _ in range(4):
                time.sleep(0.3)
                rep.step(rows // 4)
            if warn:
                rep.warn(warn)
            return [{"name": f"商品{i}", "price": "100", "product_name": f"商品{i}", "price_twd": "100"}
                    for i in range(rows)]
        return run

    fakes = {
        "skm": crawl(8),
        "everrich": crawl(4, warn="有品牌被對方擋下（HTTP 429）沒抓到，資料不完整"),
        "eva": crawl(0),
        "starlux": crawl(4),
    }
    for key, fn in fakes.items():
        market.SOURCES[key] = dataclasses.replace(market.SOURCES[key], crawl=fn)


def main() -> int:
    shots = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="ttb_ui_shots_"))
    shots.mkdir(parents=True, exist_ok=True)
    use_fake_market_sources()
    fake = fake_isms.serve_in_thread(FAKE_PORT)
    server = make_server("127.0.0.1", APP_PORT, app_module.app, threaded=True)
    import threading

    threading.Thread(target=server.serve_forever, daemon=True).start()
    w = Walker(shots)
    started = time.time()
    try:
        walk(w)
    except Exception as e:
        import traceback

        traceback.print_exc()
        failures.append(f"測試中斷：{type(e).__name__}: {e}")
    finally:
        w.close()
        app_module.manager.shutdown()
        server.shutdown()
        fake.shutdown()

    print(f"\n{'=' * 60}\n耗時 {time.time() - started:.0f} 秒，截圖在 {shots}")
    if failures:
        print(f"{len(failures)} 項沒過：")
        for name in failures:
            print(f"  - {name}")
        return 1
    print("全部通過。")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    sys.exit(main())
