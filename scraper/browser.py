"""建立 headless Chrome driver（雲端部署版）。

與單機版 clawpdf.py 的差別：

- 一律 headless：容器裡沒有螢幕，--start-maximized 沒有意義。
- 每個 session 一個獨立的 user-data-dir：網站上會有多個使用者各自用自己的
  帳號登入，共用 profile 會讓 A 拿到 B 的登入狀態。用完即刪。
- 下載路徑改用 CDP 指定：headless 模式下 prefs 的 download.default_directory
  常常不生效，Browser.setDownloadBehavior 才可靠。
"""

import hashlib
import os
import shutil
import tempfile
import threading
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service

# 用 Dockerfile 部署時，Chrome / chromedriver 由 apt 裝在固定路徑，用環境變數
# 指過去就不必讓 Selenium Manager 在執行期上網抓驅動。兩者都沒設時（例如
# Zeabur 自動準備好的環境、或本機開發）就交給 Selenium Manager 自己找。
CHROME_BIN = os.environ.get("CHROME_BIN")
CHROMEDRIVER_PATH = os.environ.get("CHROMEDRIVER_PATH")


# 每個帳號一個固定的瀏覽器資料夾。ISM 的「記住這台裝置」是存在 profile 裡的
# cookie／localStorage，每次都用全新的暫存 profile 就等於每次都是新裝置，
# 所以才會每次登入都要重新輸入郵件驗證碼。
#
# 預設放在系統暫存區：容器重新部署就沒了（那次要重驗一次），可以接受。
# 想跨部署保留的話，在 Zeabur 掛一個 Volume 並把 PROFILE_DIR 指過去。
PROFILE_ROOT = Path(
    os.environ.get("PROFILE_DIR") or (Path(tempfile.gettempdir()) / "ism_profiles")
)

# 同一顆 profile 不能同時被兩個 Chrome 開啟（會壞掉），所以要記錄誰正在用。
_profiles_in_use: set[str] = set()
_profiles_lock = threading.Lock()


def profile_key(username: str) -> str:
    """帳號 → 資料夾名稱。用雜湊，不把帳號原文寫進路徑裡。"""
    return hashlib.sha256(username.strip().lower().encode("utf-8")).hexdigest()[:24]


def acquire_user_profile(username: str) -> tuple[Path, str | None]:
    """借出這個帳號專用的持久 profile。

    回傳 (資料夾, 佔用鍵)。佔用鍵是 None 表示該帳號已經有另一個工作在跑，
    這次改用一次性的暫存 profile —— 兩個 Chrome 共用同一個 user-data-dir 會
    出問題，寧可讓這次多驗一次碼。
    """
    key = profile_key(username)
    with _profiles_lock:
        if key in _profiles_in_use:
            return create_temp_profile_dir(), None
        _profiles_in_use.add(key)

    path = PROFILE_ROOT / key
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        release_user_profile(key)
        return create_temp_profile_dir(), None
    return path, key


def profile_has_state(path: Path) -> bool:
    """這顆 profile 之前用過嗎（裡面有沒有存下登入痕跡）。

    剛建好的空資料夾回 False，用過的回 True。用來在 log 上直接講清楚
    「這次有沒有沿用上次的登入狀態」—— 持久化一旦又失效，看 log 就知道。
    """
    try:
        return any(path.iterdir())
    except OSError:
        return False


def release_user_profile(key: str | None) -> None:
    """把持久 profile 還回去（資料夾保留，下次同一個帳號再用）。"""
    if not key:
        return
    with _profiles_lock:
        _profiles_in_use.discard(key)


def create_temp_profile_dir() -> Path:
    """一次性的暫存 profile（自我檢測、或持久 profile 正被佔用時用）。"""
    return Path(tempfile.mkdtemp(prefix="tigerair_profile_"))


# 舊名字，讓既有呼叫端（/selftest）不用改
create_profile_dir = create_temp_profile_dir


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

    # 容器裡（Zeabur 小機器）記憶體／CPU 吃緊時，headless Chromium 的 renderer
    # 容易沒回應被判「Timed out receiving message from renderer」。新站的登入頁又
    # 很重（光 kendo.all.min.js 就 2MB 多）。下面這組旗標把用不到的背景功能、
    # GPU rasterizer、擴充功能、分頁背景節流全關掉，降低記憶體與 CPU 負擔、
    # 讓 renderer 穩一點。都是純減負、不改任何行為。
    for flag in (
        "--disable-software-rasterizer",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-features=Translate,BackForwardCache,AcceptCHFrame,MediaRouter,OptimizationHints",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
    ):
        options.add_argument(flag)

    # 虎航 ISMS 的伺服器把境外雲端機房的連線直接擋在門外（連 TCP 都握不起來），
    # 所以部署在 Zeabur 之類的雲端會連不到。若公司能提供一個「連得到虎航」的對外
    # 代理（出口是台灣/被虎航接受的 IP），設 HTTPS_PROXY/HTTP_PROXY 環境變數，
    # Chrome 就會走它 —— 跟 requests 走同一個代理，不必改程式。本機或公司網路內
    # 直接跑時不設這個變數，就是直連。
    proxy = (
        os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    )
    if proxy:
        options.add_argument(f"--proxy-server={proxy}")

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


def quit_driver(driver, profile_dir: Path | None = None, delete: bool = True) -> None:
    """關掉瀏覽器；任一步失敗都不該讓呼叫端爆掉。

    delete=False 用在持久 profile —— 那個資料夾就是「記住這台裝置」的憑據，
    刪掉的話下次又要重新驗證碼，等於白做。
    """
    try:
        driver.quit()
    except Exception:
        pass
    if delete and profile_dir is not None:
        shutil.rmtree(profile_dir, ignore_errors=True)
