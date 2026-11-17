"""建立 headless Chrome driver，並看管這個 process 用到的暫存資料夾。

三件事：

- 一律 headless、每個 session 一個獨立的 user-data-dir：網站上會有多個使用者各自用
  自己的帳號登入，共用 profile 會讓 A 拿到 B 的登入狀態。
- 下載路徑用 CDP 指定：headless 模式下 prefs 的 download.default_directory 常常
  不生效，Browser.setDownloadBehavior 才可靠。
- 暫存資料夾有主人。每個 process 一個 run 資料夾並握著它的鎖；process 被強制結束
  時 Chrome 不會跟著走（Windows 不會連帶砍子行程），下次啟動時看到「鎖放掉了的
  run 資料夾」就知道是孤兒，連同還掛在上面的 Chrome 一起收掉。2026-11 實際發生過：
  一顆沒人管的 headless Chrome 佔著 380MB 記憶體跑了兩個星期，暫存區堆了 600MB。
"""

import logging
import os
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service

log = logging.getLogger(__name__)

# 用 Dockerfile 部署時，Chrome / chromedriver 由 apt 裝在固定路徑，用環境變數
# 指過去就不必讓 Selenium Manager 在執行期上網抓驅動。兩者都沒設時（例如
# Zeabur 自動準備好的環境、或本機開發）就交給 Selenium Manager 自己找。
CHROME_BIN = os.environ.get("CHROME_BIN")
CHROMEDRIVER_PATH = os.environ.get("CHROMEDRIVER_PATH")

# SECRET_KEY 檔放的位置（見 app._secret_key）。新版虎航 ISMS 沒有「記住這台裝置」，
# 瀏覽器 profile 不再放這裡 —— 每個 session 用完即刪的那份在下面的 run 資料夾裡。
PROFILE_ROOT = Path(
    os.environ.get("PROFILE_DIR") or (Path(tempfile.gettempdir()) / "ism_profiles")
)

# 所有 process 的 run 資料夾都放在這底下，一個 process 一個 run-<pid>-<亂數>。
RUNTIME_BASE = Path(tempfile.gettempdir()) / "ttb_web_runtime"
_LOCK_NAME = "owner.lock"
# 沒有鎖檔的 run 資料夾可能是別的 process 剛建好、還來不及上鎖；這麼新的先不碰。
_FRESH_SECONDS = 120

_run_dir: Path | None = None
_run_lock = None            # 握著鎖的檔案物件；放掉（或 process 結束）＝解鎖
_run_guard = threading.Lock()

# Selenium Manager 找到的 chromedriver 路徑。每開一顆瀏覽器都重找一次要多花
# 0.3～1.5 秒（實測），而答案在 Chrome 更新之前都不會變，所以記下來沿用。
_driver_path_cache: str | None = None


# ---------- 暫存資料夾與它的主人 ----------


def _try_lock(path: Path):
    """對 path 取得獨占鎖。拿到回傳檔案物件（要一直留著），拿不到回 None。

    用作業系統的檔案鎖而不是「寫一個 pid 進去」：process 不管怎麼死，鎖都會被
    系統放掉，也不會有 pid 被別人重複使用而誤判的問題。
    """
    try:
        f = open(path, "a+b")
    except OSError:
        return None
    try:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def run_dir() -> Path:
    """這個 process 專用的暫存根目錄。第一次用到才建，並握住它的鎖直到結束。"""
    global _run_dir, _run_lock
    with _run_guard:
        if _run_dir is None:
            RUNTIME_BASE.mkdir(parents=True, exist_ok=True)
            d = RUNTIME_BASE / f"run-{os.getpid()}-{secrets.token_hex(4)}"
            d.mkdir()
            _run_lock = _try_lock(d / _LOCK_NAME)
            _run_dir = d
        return _run_dir


def create_session_dir(tag: str) -> Path:
    """替一個 session 開一個全新的資料夾（profile、下載檔都放裡面，用完整個刪）。"""
    d = run_dir() / f"s-{tag}-{secrets.token_hex(3)}"
    d.mkdir(parents=True)
    return d


def rmtree_retry(path: Path | None, attempts: int = 6, delay: float = 0.4) -> bool:
    """刪資料夾，刪不掉就等一下再試。回傳最後有沒有刪乾淨。

    Windows 上 Chrome 剛關掉的那一瞬間，profile 裡的檔案還被握著，馬上刪會漏。
    """
    if path is None:
        return True
    for i in range(attempts):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return True
        time.sleep(delay * (i + 1))
    return not path.exists()


def kill_processes_matching(token: str) -> int:
    """砍掉命令列裡含有 token 的 chrome／chromedriver，回傳砍了幾個。

    token 是暫存資料夾的名字（含亂數，夠獨特）：我們開的 Chrome 命令列裡一定有
    --user-data-dir=<那個資料夾>，chromedriver 則有 --log-path。不靠 pid ——
    主人已經死了，pid 無從得知，而且可能早被別的程式拿去用。
    """
    if not token or len(token) < 8:
        return 0   # 太短的字串可能誤中別人的行程，寧可不砍
    try:
        pids = find_processes(BROWSER_IMAGES, token)
        if not pids:
            return 0
        if os.name == "nt":
            args = [str(_system32("taskkill.exe")), "/F"]
            for pid in pids:
                args += ["/PID", str(pid)]
            subprocess.run(args, capture_output=True, timeout=60, creationflags=_NO_WINDOW)
        else:
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        return len(pids)
    except Exception:
        log.exception("清理殘留的 Chrome 時出錯（token=%s）", token)
        return 0


BROWSER_IMAGES = ("chrome.exe", "chromedriver.exe")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _system32(name: str) -> Path:
    """系統工具的完整路徑。不靠 PATH：實際遇過 PATH 裡沒有 PowerShell 資料夾的環境。"""
    root = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32"
    return root / name


def _powershell() -> str:
    exe = _system32(r"WindowsPowerShell\v1.0\powershell.exe")
    return str(exe) if exe.exists() else (shutil.which("powershell") or shutil.which("pwsh") or "powershell")


def process_command_lines(images: tuple[str, ...]) -> dict[int, str]:
    """列出 images 這幾種執行檔目前在跑的行程：pid → 完整命令列。

    images 寫 Windows 的檔名（chrome.exe）。Linux 上沒有副檔名、Chrome 也可能叫
    chromium，所以改用名稱的前五個字去比對命令列（chrom、cloud）。
    """
    if os.name != "nt":
        stems = {name.split(".")[0][:5] for name in images}
        found: dict[int, str] = {}
        me = os.getpid()
        for entry in Path("/proc").glob("[0-9]*"):
            try:
                pid = int(entry.name)
                if pid == me:
                    continue
                cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            except (OSError, ValueError):
                continue
            if any(stem in cmd for stem in stems):
                found[pid] = cmd
        return found

    names = " OR ".join(f"Name='{n}'" for n in images)
    script = (
        f"Get-CimInstance Win32_Process -Filter \"{names}\" | "
        "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"
    )
    out = subprocess.run(
        [_powershell(), "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, errors="replace", timeout=90, creationflags=_NO_WINDOW,
    )
    found = {}
    for line in (out.stdout or "").splitlines():
        pid, _, cmd = line.partition("\t")
        if pid.strip().isdigit():
            found[int(pid)] = cmd
    return found


def find_processes(images: tuple[str, ...], token: str) -> list[int]:
    """找出命令列含有 token 的行程（限定在 images 這幾種執行檔）。"""
    return [pid for pid, cmd in process_command_lines(images).items() if token in cmd]


def sweep_stale_runs() -> int:
    """把「主人已經不在」的 run 資料夾收掉，連同還掛在上面的 Chrome。回傳收了幾個。

    啟動時跑一次。別的 process 還握著鎖的資料夾一律不碰，所以同一台機器上
    開兩份（例如正式的跟測試的）也不會互砍。
    """
    removed = 0
    try:
        candidates = [d for d in RUNTIME_BASE.glob("run-*") if d.is_dir()]
    except OSError:
        return 0
    for d in candidates:
        if d == _run_dir:
            continue
        lock_path = d / _LOCK_NAME
        try:
            if not lock_path.exists():
                if time.time() - d.stat().st_mtime < _FRESH_SECONDS:
                    continue
            else:
                held = _try_lock(lock_path)
                if held is None:
                    continue          # 主人還活著
                held.close()          # 先放手，不然 Windows 上刪不掉這個檔
        except OSError:
            continue
        killed = kill_processes_matching(d.name)
        ok = rmtree_retry(d)
        removed += 1
        log.info("清掉沒人管的暫存資料夾 %s（砍掉 %d 個殘留行程，%s）",
                 d.name, killed, "已刪除" if ok else "還有檔案刪不掉")
    return removed


# ---------- 瀏覽器 ----------


def _options(profile_dir: Path, download_dir: Path) -> Options:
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
    # 而所有選擇器都是照中文介面寫的。沒有這行的話整站會是英文，欄位標題全部對不上。
    options.add_argument("--lang=zh-TW")

    options.add_experimental_option(
        "prefs",
        {
            "download.default_directory": str(download_dir),
            "download.prompt_for_download": False,
            "download.directory_upgrade": True,
            "plugins.always_open_pdf_externally": True,
            # 跟 --lang 一起把 Accept-Language 也帶成繁中，兩條路都堵住
            "intl.accept_languages": "zh-TW,zh,en-US,en",
        },
    )

    if CHROME_BIN:
        options.binary_location = CHROME_BIN
    return options


def _service(profile_dir: Path, driver_path: str | None) -> Service:
    # --log-path 有兩個用處：Chrome 起不來時有 log 可看；更重要的是讓 chromedriver
    # 的命令列裡也帶著這個 session 的資料夾名字，主人死掉時收得到它（見 sweep）。
    #
    # --log-level=WARNING 一定要跟著給，不是可有可無：chromedriver 只要指定了
    # --log-path 就會自動把等級拉到 INFO，而 INFO 會把每一個指令連內容記下來 ——
    # 包括 send_keys 打進去的帳號、密碼、驗證碼。實測過：少了這個旗標，密碼就以
    # 明文躺在暫存資料夾的 chromedriver.log 裡，直接違反「密碼不落地」。
    # tests/e2e_isms.py 每次都會掃整個暫存資料夾確認找不到密碼。
    args = [
        f"--log-path={profile_dir.parent / 'chromedriver.log'}",
        "--log-level=WARNING",
    ]
    if driver_path:
        return Service(executable_path=driver_path, service_args=args)
    return Service(service_args=args)


def create_driver(profile_dir: Path, download_dir: Path) -> webdriver.Chrome:
    """建立 headless Chrome。

    Args:
        profile_dir: 這次 session 專用的 user-data-dir。
        download_dir: 匯出檔落地的資料夾。
    """
    global _driver_path_cache
    profile_dir.mkdir(parents=True, exist_ok=True)
    download_dir.mkdir(parents=True, exist_ok=True)

    cached = None if CHROMEDRIVER_PATH else _driver_path_cache
    try:
        driver = webdriver.Chrome(
            options=_options(profile_dir, download_dir),
            service=_service(profile_dir, CHROMEDRIVER_PATH or cached),
        )
    except WebDriverException:
        if not cached:
            raise
        # 記下來的 chromedriver 不能用了 —— 最常見是 Chrome 自動更新過、版本對不上。
        # 忘掉它，讓 Selenium Manager 重新找一次相符的。
        log.warning("沿用的 chromedriver 啟動失敗，改讓 Selenium Manager 重新找", exc_info=True)
        _driver_path_cache = None
        driver = webdriver.Chrome(
            options=_options(profile_dir, download_dir),
            service=_service(profile_dir, None),
        )

    if not CHROMEDRIVER_PATH:
        path = getattr(driver.service, "path", None)
        if path and os.path.isfile(path):
            _driver_path_cache = path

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


def quit_driver(driver) -> bool:
    """關掉瀏覽器；任一步失敗都不該讓呼叫端爆掉。回傳有沒有正常關掉。

    注意這一步在 Windows 上要將近 3 秒（Selenium 會等 chromedriver 的埠真的關閉），
    所以呼叫端一律放在背景執行緒做，不要卡在 HTTP request 裡。
    """
    if driver is None:
        return True
    try:
        driver.quit()
        return True
    except Exception:
        log.warning("關閉瀏覽器時出錯", exc_info=True)
        return False


def destroy_session_dir(driver, session_dir: Path | None) -> None:
    """關瀏覽器、刪掉這個 session 的整個資料夾。正常關不掉就直接砍行程再刪。"""
    clean = quit_driver(driver)
    if session_dir is None:
        return
    if os.name != "nt":
        # Linux 上「刪不刪得掉資料夾」看不出瀏覽器還在不在（檔案被開著照樣刪得掉），
        # 而 Selenium 的 quit() 出錯也不會講。掃一次 /proc 很便宜，所以一律照
        # 資料夾名字確認沒有殘留的行程，不等出問題才找。
        kill_processes_matching(session_dir.name)
        if not rmtree_retry(session_dir, attempts=3):
            log.warning("暫存資料夾刪不乾淨：%s", session_dir)
        return
    if clean and rmtree_retry(session_dir, attempts=4):
        return
    # 走到這裡表示瀏覽器沒有乖乖關掉（當掉、或 chromedriver 已經不在），
    # 檔案還被握著。照資料夾名字把殘留的行程找出來砍掉，再刪一次。
    killed = kill_processes_matching(session_dir.name)
    if not rmtree_retry(session_dir):
        log.warning("暫存資料夾刪不乾淨：%s（已砍 %d 個殘留行程）", session_dir, killed)
