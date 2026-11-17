"""管理每個使用者的瀏覽器 session。

一個使用者從填帳密到下載報表是好幾個 HTTP request，中間那顆 Chrome 必須
一直活著（登入狀態在它身上），所以要有東西替 request 之間保管它 —— 就是這裡。

三件事是這個模組存在的理由：

1. 跨 request 保管 driver，並用狀態機擋住亂序操作（還沒登入就想下載之類）。
2. 限制同時開幾顆 Chrome。每顆大約吃 300–500MB，不設上限會直接把機器打爆。
3. 逾時清理。使用者關掉分頁就不會再回來了，沒人收屍的話 Chrome 會一直堆著。
"""

import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

from . import browser
from .crawler import LoadingCrawler, RunResult, TigerCrawler
from .sales import SalesCrawler

log = logging.getLogger(__name__)

# 名額滿了的時候，跑完超過這麼久沒動靜的 session 可以讓位給新來的人。
# 太短會把「正在看剛下載的檔、等一下還要再抓一份」的人踢掉。
EVICT_IDLE_SECONDS = int(os.environ.get("EVICT_IDLE_SECONDS", "120"))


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


class SessionClosed(RuntimeError):
    """session 已經被收掉了（使用者按結束、回首頁重來、或逾時），背景工作該直接收手。"""


def crawler_class(job_type: str) -> type[TigerCrawler]:
    return SalesCrawler if job_type == "sales" else LoadingCrawler


@dataclass
class Session:
    sid: str
    state: State = State.NEED_LOGIN
    created_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)

    driver: object = None
    base_dir: Optional[Path] = None      # 這個 session 的暫存根目錄，收掉時整個刪
    profile_dir: Optional[Path] = None
    work_dir: Optional[Path] = None
    crawler: Optional[TigerCrawler] = None

    job_type: str = "loading"   # loading（裝載表）或 sales（銷售詳情報表）
    target_date: str = ""       # 顯示用：單日，或「起 ~ 迄」
    date_from: str = ""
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
    # 這顆瀏覽器目前是登入狀態嗎。「再抓一份」只有登入著才有意義 —— 帳密打錯
    # 或虎航那邊的登入過期時，瀏覽器雖然還在，卻什麼都抓不了。
    logged_in: bool = False

    _stop: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)
    # 同一顆瀏覽器一次只能有一條執行緒在操作（Selenium 的 driver 不是 thread-safe）。
    # 登入、送驗證碼、跑報表各自在背景執行緒裡握著它；「換一張驗證碼」是在 request
    # 裡同步做的，也要先拿到它。可重入：登入成功後同一條執行緒接著跑報表。
    driver_lock: threading.RLock = field(default_factory=threading.RLock)

    def log(self, line: str) -> None:
        with self._lock:
            self.logs.append(line)
            # 進度只是給人看的，留最後 500 行就夠，不然長任務會一直長
            if len(self.logs) > 500:
                del self.logs[:-500]

    def transition(self, allowed, new: State) -> bool:
        """目前狀態在 allowed 裡才換成 new，檢查與切換是同一個動作。

        連點兩下送出時，兩個 request 會同時通過「狀態對不對」的檢查、各開一條
        背景執行緒去操作同一顆瀏覽器。把檢查跟切換綁在一起，就只有一個過得了。
        """
        with self._lock:
            if self._stop or self.state not in allowed:
                return False
            self.state = new
            return True

    def fail(self, message: str) -> None:
        """背景工作出錯：記下訊息、把狀態標成 ERROR。"""
        self.error = message
        self.state = State.ERROR

    def snapshot(self) -> dict:
        """給前端輪詢用的狀態快照。刻意不含 driver、帳密之類的東西。"""
        # 狀態一定要最先讀。背景執行緒是「檔案都備好了才把狀態切成 done」，所以
        # 先讀到 done、再去數檔案，數到的一定是齊的；反過來先數檔案再讀狀態，
        # 中間剛好跑完的話就會交出「done 但 0 個檔」—— 進度頁看到 done 就不再
        # 輪詢，那個錯的畫面不會被更正。
        state = self.state
        crawler = self.crawler
        # 跑的過程中要讀 crawler 身上那個一直在變的 result，才有即時進度；
        # self.result 要等 run() 回來才會填，只能當跑完後的備援。
        res = (crawler.result if crawler else None) or self.result
        # 數檔案是磁碟 I/O，別拿著鎖做 —— 爬蟲執行緒每寫一行 log 都要搶
        # 同一把鎖，拿著鎖掃資料夾會讓下載主流程跟著磁碟一起等。
        file_count = self._file_count()
        has_zip = self.zip_path is not None and self.zip_path.exists()
        with self._lock:
            return {
                "state": state.value,
                "job_type": self.job_type,
                "logs": list(self.logs),
                "error": self.error,
                "target_date": self.target_date,
                "total": res.total if res else 0,
                "done": res.done if res else 0,
                "stage": res.stage if res else "",
                "found": res.found if res else 0,
                "downloaded": res.downloaded if res else 0,
                "failed": list(res.failed) if res else [],
                "has_zip": has_zip,
                "downloaded_once": self.downloaded_once,
                "file_count": file_count,
                "captures": len(crawler.captures) if crawler else 0,
                "can_again": self.can_run_again(),
            }

    def can_run_again(self) -> bool:
        """沿用這次登入再抓一份行不行。"""
        return self.logged_in and self.driver is not None and not self._stop

    def _file_count(self) -> int:
        """已下載幾個檔案。

        snapshot() 每秒被輪詢一次，這裡拋出例外會讓整個進度頁掛掉，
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
        self._cleanups: set[threading.Thread] = set()
        self._reaper = threading.Thread(target=self._reap_loop, daemon=True)
        self._reaper.start()

    # ---------- 建立與取得 ----------

    def create(self, job_type: str = "loading") -> Session:
        """占一個名額、備好暫存資料夾。超過同時上限會丟 RuntimeError。

        這裡「不」開瀏覽器 —— 啟動 Chrome 要一兩秒（小機器上更久），放在 HTTP
        request 裡做，使用者按下「開始」後畫面就會卡在那裡。瀏覽器由背景的登入
        執行緒呼叫 start_browser() 來開。
        """
        evicted = None
        with self._lock:
            if len(self._sessions) >= self.max_sessions:
                evicted = self._pick_evictable()
                if evicted is None:
                    raise RuntimeError(
                        f"目前同時有 {len(self._sessions)} 個人在使用（上限 {self.max_sessions}），"
                        "請稍後再試。"
                    )
                del self._sessions[evicted.sid]
            sid = secrets.token_urlsafe(32)
            session = Session(sid=sid, job_type=job_type)
            self._sessions[sid] = session  # 先占位，避免同時湧入時超額

        if evicted is not None:
            log.info("名額已滿，回收閒置中的 session %s 讓位", evicted.sid[:8])
            self._dispose(evicted)

        try:
            # 每個 session 都用全新的暫存 profile（用完即刪）。新版虎航 ISMS 用的是
            # session cookie、沒有「記住這台裝置」，共用 profile 沒有任何好處，
            # 反而會在前一顆瀏覽器還沒收乾淨時鎖住資料夾、害新 Chrome 啟動崩潰。
            session.base_dir = browser.create_session_dir(sid[:12])
            session.profile_dir = session.base_dir / "profile"
            session.work_dir = session.base_dir / "work"
            (session.work_dir / "files").mkdir(parents=True, exist_ok=True)
        except Exception:
            self.destroy(sid)
            raise

        log.info("session %s 建立（%s），目前 %d 個", sid[:8], job_type, self.count())
        return session

    def _pick_evictable(self) -> Optional[Session]:
        """名額滿時找一個可以讓位的：已經跑完、而且閒置最久的那個。呼叫時要拿著鎖。

        跑完的 session 會為了「再抓一份」留著瀏覽器直到逾時（預設 15 分鐘）。
        三個人各抓完一份就關分頁，第四個人會被擋在門外十幾分鐘 —— 其實沒有
        任何人在用。正在登入或正在跑的不會被選中。
        """
        now = time.time()
        idle = [
            s for s in self._sessions.values()
            if s.state in (State.DONE, State.ERROR)
            and now - s.last_seen >= EVICT_IDLE_SECONDS
        ]
        return min(idle, key=lambda s: s.last_seen) if idle else None

    def start_browser(self, sess: Session) -> None:
        """替這個 session 開瀏覽器並掛上對應的爬蟲。在背景執行緒裡呼叫。

        開到一半 session 被收掉（使用者回首頁重來）的話，剛開好的瀏覽器沒有人會
        再去關它，所以開完要再確認一次，不對就自己收掉並丟 SessionClosed。
        """
        download_dir = sess.work_dir / "files"
        driver = browser.create_driver(sess.profile_dir, download_dir)
        with sess._lock:
            closed = sess._stop
            if not closed:
                sess.driver = driver
                # 一開始就建對型別。SalesCrawler 繼承了登入流程，所以登入之後不必
                # 換物件 —— 換掉的話 captures 也會跟著換，出錯現場就斷了。
                sess.crawler = crawler_class(sess.job_type)(driver, download_dir, sess.log)
        if closed:
            browser.quit_driver(driver)
            raise SessionClosed()

    def new_run(self, sess: Session, job_type: str) -> None:
        """在同一個 session（同一顆已登入的瀏覽器）上開一份新報表。

        用在「一次登入、連續抽多份」：驗證碼過了之後瀏覽器留著，使用者可以接著
        換報表種類或換日期再抽，不必重新登入。這裡換上對應型別的爬蟲、給一個全新的
        下載夾，並把上一份的結果狀態清掉。登入狀態在 driver 的 cookie 上，沿用即可。
        """
        download_dir = sess.work_dir / f"files_{int(time.time() * 1000)}"
        download_dir.mkdir(parents=True, exist_ok=True)
        crawler = crawler_class(job_type)(sess.driver, download_dir, sess.log)
        with sess._lock:
            sess.crawler = crawler
            sess.job_type = job_type
            sess.result = None
            sess.zip_path = None
            sess.downloaded_once = False
            sess.error = ""
            sess.notice = ""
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

    def destroy(self, sid: str, wait: bool = False) -> None:
        """把 session 移出管理表，瀏覽器與暫存檔交給背景收掉。重複呼叫是安全的。

        名額在這裡立刻釋放；關瀏覽器（Windows 上將近 3 秒）在背景做，呼叫的
        request 不必等。wait=True 用在程式要結束時，等它真的收完。
        """
        with self._lock:
            session = self._sessions.pop(sid, None)
        if session is None:
            return
        log.info("session %s 結束，剩 %d 個", sid[:8], self.count())
        thread = self._dispose(session)
        if wait:
            thread.join()

    def _dispose(self, session: Session) -> threading.Thread:
        with session._lock:
            session._stop = True
            driver, session.driver = session.driver, None
        thread = threading.Thread(
            target=self._cleanup, args=(driver, session.base_dir), daemon=True
        )
        with self._lock:
            self._cleanups.add(thread)
        thread.start()
        return thread

    def _cleanup(self, driver, base_dir: Optional[Path]) -> None:
        try:
            browser.destroy_session_dir(driver, base_dir)
        except Exception:
            log.exception("收掉 session 的瀏覽器／暫存檔時出錯")
        finally:
            with self._lock:
                self._cleanups.discard(threading.current_thread())

    def count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def shutdown(self, timeout: float = 20.0) -> None:
        """程式要結束了：把所有瀏覽器關掉、暫存檔刪掉，並等它們收完。"""
        with self._lock:
            sids = list(self._sessions)
        for sid in sids:
            self.destroy(sid)
        deadline = time.time() + timeout
        while True:
            with self._lock:
                pending = list(self._cleanups)
            if not pending:
                return
            for t in pending:
                t.join(max(0.0, deadline - time.time()))
            if time.time() >= deadline:
                return

    # ---------- 逾時回收 ----------

    def _reap_loop(self) -> None:
        while True:
            time.sleep(30)
            try:
                self._reap_once()
            except Exception:
                log.exception("回收逾時 session 時出錯")  # 收屍執行緒不能死

    def _reap_once(self) -> None:
        now = time.time()
        with self._lock:
            stale = [
                sid
                for sid, s in self._sessions.items()
                if now - s.last_seen > self.idle_timeout
            ]
        for sid in stale:
            log.info("session %s 閒置逾時", sid[:8])
            self.destroy(sid)
