"""建立 headless Chrome driver（雲端部署版）。

與單機版 clawpdf.py 的差別：

- 一律 headless：容器裡沒有螢幕，--start-maximized 沒有意義。
- 每個 session 一個獨立的 user-data-dir：網站上會有多個使用者各自用自己的
  帳號登入，共用 profile 會讓 A 拿到 B 的登入狀態。用完即刪。
- 下載路徑改用 CDP 指定：headless 模式下 prefs 的 download.default_directory
  常常不生效，Browser.setDownloadBehavior 才可靠。
"""

import os
import shutil
import tempfile
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service

# 用 Dockerfile 部署時，Chrome / chromedriver 由 apt 裝在固定路徑，用環境變數
# 指過去就不必讓 Selenium Manager 在執行期上網抓驅動。兩者都沒設時（例如
# Zeabur 自動準備好的環境、或本機開發）就交給 Selenium Manager 自己找。
CHROME_BIN = os.environ.get("CHROME_BIN")
CHROMEDRIVER_PATH = os.environ.get("CHROMEDRIVER_PATH")


def create_profile_dir() -> Path:
    """開一個這次 session 專用的瀏覽器資料夾（呼叫端負責用完刪掉）。"""
    return Path(tempfile.mkdtemp(prefix="tigerair_profile_"))


def create_driver(profile_dir: Path, download_dir: Path) -> webdriver.Chrome:
    """建立 headless Chrome。

    Args:
        profile_dir: 這次 session 專用的 user-data-dir。
        download_dir: PDF 落地資料夾。
    """
    options = Options()

    # 容器環境必要的旗標：沒有 --no-sandbox 會直接啟動失敗；共享記憶體只有
    # 64MB 時 Chrome 會隨機崩潰，--disable-dev-shm-usage 改用 /tmp 避開。
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    # headless 沒有實體視窗，要明確給尺寸，否則 RWD 會把按鈕收進漢堡選單裡
    options.add_argument("--window-size=1920,1080")

    options.add_argument(f"--user-data-dir={profile_dir}")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])

    # 語言鎖成繁中。容器的預設語系是 en-US，這個站會照瀏覽器語言決定介面，
    # 而所有選擇器都是照中文介面寫的（本機之所以正常，是因為 chrome_profile
    # 記住了偏好）。沒有這行的話整站會是英文，欄位標題全部對不上。
    options.add_argument("--lang=zh-TW")

    download_dir.mkdir(parents=True, exist_ok=True)
    options.add_experimental_option(
        "prefs",
        {
            "download.default_directory": str(download_dir),
            "download.prompt_for_download": False,
            "download.directory_upgrade": True,
            "plugins.always_open_pdf_externally": True,  # PDF 直接下載，不用內建檢視器開
            # 跟 --lang 一起把 Accept-Language 也帶成繁中，兩條路都堵住
            "intl.accept_languages": "zh-TW,zh,en-US,en",
        },
    )

    if CHROME_BIN:
        options.binary_location = CHROME_BIN

    service = Service(executable_path=CHROMEDRIVER_PATH) if CHROMEDRIVER_PATH else None
    driver = webdriver.Chrome(options=options, service=service)
    driver.set_page_load_timeout(60)
    set_download_dir(driver, download_dir)
    return driver


def set_download_dir(driver, folder: Path) -> None:
    """用 CDP 把下載資料夾指到 folder（headless 下比 prefs 可靠）。"""
    folder.mkdir(parents=True, exist_ok=True)
    try:
        driver.execute_cdp_cmd(
            "Browser.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": str(folder)},
        )
    except Exception:  # 舊版 Chrome 退回用 Page 版指令
        driver.execute_cdp_cmd(
            "Page.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": str(folder)},
        )


def quit_driver(driver, profile_dir: Path | None = None) -> None:
    """關掉瀏覽器並清掉暫存 profile；任一步失敗都不該讓呼叫端爆掉。"""
    try:
        driver.quit()
    except Exception:
        pass
    if profile_dir is not None:
        shutil.rmtree(profile_dir, ignore_errors=True)
