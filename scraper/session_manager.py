"""管理每個使用者的瀏覽器 session。

一個使用者從填帳密到下載 zip 是好幾個 HTTP request，中間那顆 Chrome 必須
一直活著（登入狀態在它身上），所以要有東西替 request 之間保管它 —— 就是這裡。

三件事是這個模組存在的理由：

1. 跨 request 保管 driver，並用狀態機擋住亂序操作（還沒登入就想下載之類）。
2. 限制同時開幾顆 Chrome。每顆大約吃 300–500MB，不設上限會直接把容器打爆。
3. 逾時清理。使用者關掉分頁就不會再回來了，沒人收屍的話 Chrome 會一直堆著。
"""

import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

from . import browser
from .crawler import LoadingCrawler, RunResult
from .sales import SalesCrawler


class State(str, Enum):
    """任何會讓使用者等超過幾秒的動作都有自己的狀態。

    原因是這些動作都在背景執行緒跑，HTTP request 立刻返回 —— 否則請求會開著
    好幾十秒，撞上反向代理的逾時被切線，使用者看到的就是永遠轉不完的圈。
    """

    NEED_LOGIN = "need_login"        # 剛建立，等帳密
    LOGGING_IN = "logging_in"        # 背景正在開瀏覽器、填帳密、擷取驗證碼
    NEED_CAPTCHA = "need_captcha"    # 帳密已填，等使用者看圖輸入圖形驗證碼
    VERIFYING = "verifying"          # 背景正在送出驗證碼並登入
    RUNNING = "running"              # 查詢匯出中
    DONE = "done"                    # 跑完，檔案可下載
    ERROR = "error"                  # 出錯，訊息在 error 欄位


@dataclass
class Session:
    sid: str
    state: State = State.NEED_LOGIN
    created_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)

    driver: object = None
    profile_dir: Optional[Path] = None
    profile_key: Optional[str] = None   # 有值＝用的是該帳號的持久 profile
    profile_reused: bool = False        # 這顆 profile 之前存過登入痕跡嗎
    work_dir: Optional[Path] = None
    crawler: Optional[LoadingCrawler] = None

    job_type: str = "loading"   # loading（裝載表）或 sales（銷售詳情報表）
    target_date: str = ""       # 要抓的日期（兩種報表都用單日）
    date_from: str = ""         # 銷售報表的起訖（目前起訖同一天）
    date_to: str = ""
    captcha_img: str = ""       # 驗證碼 canvas 擷下來的 PNG data URL，給前端顯示
    logs: list[str] = field(default_factory=list)
    result: Optional[RunResult] = None
    zip_path: Optional[Path] = None
    # 檔案已經送出過一次了嗎（自動或手動按按鈕都算）。進度頁上那個「別下載
    # 兩次」的旗標是 JS 變數，只要頁面重新載入就歸零 —— 從檔案清單或出錯現場
    # 按「回進度頁」回來時，狀態還是 done，於是又自動下載一次。旗標記在這裡
    # 才跟著這份工作走，重新整理也不會忘。
    downloaded_once: bool = False
    error: str = ""
    # 背景執行緒要傳話給使用者時用（例如「驗證碼不對」）。不能用 flash，
    # 那需要 request context，背景執行緒沒有。
    notice: str = ""

    _stop: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def log(self, line: str) -> None:
        with self._lock:
            self.logs.append(line)
            # 進度只是給人看的，留最後 500 行就夠，不然長任務會一直長
            if len(self.logs) > 500:
                del self.logs[:-500]

    def snapshot(self) -> dict:
        """給前端輪詢用的狀態快照。刻意不含 driver、帳密之類的東西。"""
        # 跑的過程中要讀 crawler 身上那個一直在變的 result，才有即時進度；
        # self.result 要等 run() 回來才會填，只能當跑完後的備援。
        res = (self.crawler.result if self.crawler else None) or self.result
        # 數檔案是磁碟 I/O，別拿著鎖做 —— 爬蟲執行緒每寫一行 log 都要搶
        # 同一把鎖，拿著鎖掃資料夾會讓下載主流程跟著磁碟一起等。
        file_count = self._file_count()
        with self._lock:
            return {
                "state": self.state.value,
                "logs": list(self.logs),
                "error": self.error,
                "target_date": self.target_date,
                "total": res.total if res else 0,
                "done": res.done if res else 0,
                "found": res.found if res else 0,
                "downloaded": res.downloaded if res else 0,
                "failed": list(res.failed) if res else [],
                "has_zip": self.zip_path is not None and self.zip_path.exists(),
                "downloaded_once": self.downloaded_once,
                "file_count": file_count,
                "captures": len(self.crawler.captures) if self.crawler else 0,
            }

    def _file_count(self) -> int:
        """已下載幾個檔案。

        snapshot() 每兩秒被輪詢一次，這裡拋出例外會讓整個進度頁掛掉，
        所以任何意外都吞掉回 0 —— 少顯示一個數字，比讓使用者看到 500 好。
        """
        download_dir = getattr(self.crawler, "download_dir", None)
        if download_dir is None:
            return 0
        try:
            return sum(
                1 for f in download_dir.iterdir()
                if f.is_file() and not f.name.endswith(".crdownload")
            )
        except Exception:
            return 0

    def should_stop(self) -> bool:
        return self._stop


class SessionManager:
    """建立、查詢、回收 session。所有公開方法都是 thread-safe。"""

    def __init__(self, max_sessions: int = 3, idle_timeout: int = 900):
        self.max_sessions = max_sessions
        self.idle_timeout = idle_timeout  # 幾秒沒動靜就回收
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()
        self._reaper = threading.Thread(target=self._reap_loop, daemon=True)
        self._reaper.start()

    # ---------- 建立與取得 ----------

    def create(self, username: str, job_type: str = "loading") -> Session:
        """開一個新 session 並啟動瀏覽器。超過同時上限會丟 RuntimeError。

        瀏覽器用的是這個帳號專屬的持久 profile，這樣 ISM 的「記住這台裝置」
        才留得住，同一個人短時間內再登入就不必重新輸入驗證碼。
        """
        with self._lock:
            if len(self._sessions) >= self.max_sessions:
                raise RuntimeError(
                    f"目前同時有 {len(self._sessions)} 個人在使用（上限 {self.max_sessions}），"
                    "請稍後再試。"
                )
            sid = secrets.token_urlsafe(32)
            session = Session(sid=sid)
            self._sessions[sid] = session  # 先占位，避免同時湧入時超額

        try:
            # 每個 session 都用全新的暫存 profile（用完即刪）。新版虎航 ISMS 用的是
            # session cookie、沒有「記住這台裝置」，所以舊站那套「每帳號持久 profile
            # 以跳過驗證」在這裡完全沒有作用；共用同一個 profile 資料夾反而會在前一顆
            # 瀏覽器還沒收乾淨時被鎖住，導致新 Chrome 啟動崩潰。各開各的就沒這問題。
            session.profile_dir = browser.create_temp_profile_dir()
            session.profile_key = None
            session.profile_reused = False
            session.work_dir = Path(tempfile.gettempdir()) / f"ism_work_{sid[:12]}"
            download_dir = session.work_dir / "files"
            download_dir.mkdir(parents=True, exist_ok=True)

            session.job_type = job_type
            session.driver = browser.create_driver(session.profile_dir, download_dir)
            # 一開始就建對型別。SalesCrawler 繼承了登入流程，所以登入之後不必
            # 換物件 —— 換掉的話 captures 也會跟著換，出錯現場就斷了。
            cls = SalesCrawler if job_type == "sales" else LoadingCrawler
            session.crawler = cls(session.driver, download_dir, session.log)
        except Exception:
            self.destroy(sid)
            raise

        return session

    def new_run(self, sess: "Session", job_type: str) -> None:
        """在同一個 session（同一顆已登入的瀏覽器）上開一份新報表。

        用在「一次登入、連續抽多份」：驗證碼過了之後瀏覽器留著，使用者可以接著
        換報表種類或換日期再抽，不必重新登入。這裡換上對應型別的爬蟲、給一個全新的
        下載夾，並把上一份的結果狀態清掉。登入狀態在 driver 的 cookie 上，沿用即可。
        """
        download_dir = sess.work_dir / f"files_{int(time.time() * 1000)}"
        download_dir.mkdir(parents=True, exist_ok=True)
        cls = SalesCrawler if job_type == "sales" else LoadingCrawler
        sess.crawler = cls(sess.driver, download_dir, sess.log)
        sess.job_type = job_type
        sess.result = None
        sess.zip_path = None
        sess.downloaded_once = False
        sess.error = ""
        with sess._lock:
            sess.logs.clear()

    def get(self, sid: str | None) -> Optional[Session]:
        """取得 session 並更新活躍時間。找不到回 None。"""
        if not sid:
            return None
        with self._lock:
            session = self._sessions.get(sid)
        if session is not None:
            session.last_seen = time.time()
        return session

    def destroy(self, sid: str) -> None:
        """關瀏覽器、刪暫存檔、移出管理表。重複呼叫是安全的。"""
        with self._lock:
            session = self._sessions.pop(sid, None)
        if session is None:
            return

        session._stop = True
        # 持久 profile 不能刪 —— 那個資料夾就是「記住這台裝置」的憑據
        keep = session.profile_key is not None
        if session.driver is not None:
            browser.quit_driver(session.driver, session.profile_dir, delete=not keep)
        elif session.profile_dir is not None and not keep:
            shutil.rmtree(session.profile_dir, ignore_errors=True)
        browser.release_user_profile(session.profile_key)
        if session.work_dir is not None:
            shutil.rmtree(session.work_dir, ignore_errors=True)

    def count(self) -> int:
        with self._lock:
            return len(self._sessions)

    # ---------- 逾時回收 ----------

    def _reap_loop(self) -> None:
        while True:
            time.sleep(30)
            try:
                self._reap_once()
            except Exception:
                pass  # 收屍執行緒不能死

    def _reap_once(self) -> None:
        now = time.time()
        with self._lock:
            stale = [
                sid
                for sid, s in self._sessions.items()
                if now - s.last_seen > self.idle_timeout
            ]
        for sid in stale:
            self.destroy(sid)
