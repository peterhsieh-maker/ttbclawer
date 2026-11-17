"""同業比價爬蟲的背景任務管理。

跟 scraper/session_manager.py 是兩回事：那邊要跨 request 保管一顆 Chrome，
這裡沒有瀏覽器可保管，只是「一個會跑好幾分鐘的工作」加上它的進度與結果。

三件事是這個模組存在的理由：

1. 爬完四個站要好幾分鐘，HTTP request 不可能開著等，得丟背景執行緒。
2. 結果全部放記憶體（跟 compare/ 一樣不落地），要有人保管到使用者按下下載。
3. 這些請求是打到別人家的網站上。同時跑好幾份等於對人家灌流量，還很容易
   被擋 IP，所以預設全站同時只允許一個工作在跑。
"""

import io
import logging
import os
import secrets
import threading
import time
import zipfile
from dataclasses import dataclass, field
from datetime import date

from . import SOURCES, Reporter, SourceError, archive_name, output_name, to_xlsx

log = logging.getLogger(__name__)

MAX_JOBS = int(os.environ.get("MARKET_MAX_JOBS", "1"))
JOB_TTL = int(os.environ.get("MARKET_JOB_TTL", "1800"))     # 跑完後沒人理會就回收（秒）
MAX_RUNTIME = int(os.environ.get("MARKET_MAX_RUNTIME", "1800"))  # 單一工作跑太久就叫停


@dataclass
class SourceState:
    """單一來源站的進度。前端每 2 秒讀一次。"""

    key: str
    state: str = "pending"   # pending / running / done / error / stopped
    total: int = 0           # 總共幾個單位（分類數或品牌數）
    done: int = 0            # 跑完幾個
    rows: int = 0            # 目前累積幾筆商品
    error: str = ""
    warning: str = ""        # 有檔案但資料不完整時的說明（見 Reporter.warn）
    filename: str = ""       # 完成後的 xlsx 檔名

    def snapshot(self) -> dict:
        src = SOURCES[self.key]
        return {
            "key": self.key,
            "label": src.label,
            "note": src.note,
            "state": self.state,
            "total": self.total,
            "done": self.done,
            "rows": self.rows,
            "error": self.error,
            "warning": self.warning,
            "filename": self.filename,
        }


@dataclass
class MarketJob:
    jid: str
    keys: list[str]
    day: date
    state: str = "running"   # running / done / error / stopped
    error: str = ""
    created_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)

    sources: dict[str, SourceState] = field(default_factory=dict)
    logs: list[str] = field(default_factory=list)
    # 檔名 -> xlsx bytes。全部放記憶體，跟 compare/ 一樣伺服器不留檔。
    files: dict[str, bytes] = field(default_factory=dict)
    zip_name: str = ""
    zip_bytes: bytes = b""

    _stop: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def log(self, line: str) -> None:
        with self._lock:
            self.logs.append(line)
            if len(self.logs) > 500:   # 進度只是給人看的，留最後 500 行就夠
                del self.logs[:-500]

    def should_stop(self) -> bool:
        return self._stop

    def add_file(self, name: str, content: bytes) -> None:
        # 一定要在鎖裡面寫。前端每 2 秒輪詢一次，snapshot() 正在迭代 files 時
        # 這裡插入一筆，會讓那邊拋 "dictionary changed size during iteration"
        # —— 進度頁在最不該壞的那一刻（剛跑完某一站）壞掉。
        with self._lock:
            self.files[name] = content

    def file_names(self) -> list[str]:
        with self._lock:
            return list(self.files)

    def get_file(self, name: str) -> bytes | None:
        with self._lock:
            return self.files.get(name)

    def snapshot(self) -> dict:
        with self._lock:
            logs = list(self.logs)
            files = [
                {"name": n, "kb": max(1, len(b) // 1024)}
                for n, b in self.files.items()
            ]
            zip_info = (
                {"name": self.zip_name, "kb": max(1, len(self.zip_bytes) // 1024)}
                if self.zip_bytes else None
            )
        return {
            "jid": self.jid,
            "state": self.state,
            "error": self.error,
            "logs": logs,
            "sources": [self.sources[k].snapshot() for k in self.keys],
            "files": files,
            "zip": zip_info,
        }


class MarketJobManager:
    """建立、查詢、回收爬蟲工作。所有公開方法都是 thread-safe。"""

    def __init__(self, max_jobs: int = MAX_JOBS, ttl: int = JOB_TTL):
        self.max_jobs = max_jobs
        self.ttl = ttl
        self._jobs: dict[str, MarketJob] = {}
        self._lock = threading.Lock()
        threading.Thread(target=self._reap_loop, daemon=True).start()

    def create(self, keys: list[str]) -> MarketJob:
        """開一個新工作並立刻在背景跑。同時上限滿了會丟 RuntimeError。"""
        for k in keys:
            if k not in SOURCES:
                raise RuntimeError(f"未知的來源：{k}")
        if not keys:
            raise RuntimeError("請至少選一個來源")

        with self._lock:
            running = sum(1 for j in self._jobs.values() if j.state == "running")
            if running >= self.max_jobs:
                raise RuntimeError(
                    "目前已經有一份爬取正在進行。這些請求是打到對方網站上的，"
                    "同時跑好幾份容易被擋，請等前一份跑完再試。"
                )
            job = MarketJob(jid=secrets.token_urlsafe(24), keys=list(keys), day=date.today())
            job.sources = {k: SourceState(key=k) for k in keys}
            self._jobs[job.jid] = job

        threading.Thread(target=self._run, args=(job,), daemon=True).start()
        return job

    def get(self, jid: str | None) -> MarketJob | None:
        if not jid:
            return None
        with self._lock:
            job = self._jobs.get(jid)
        if job is not None:
            job.last_seen = time.time()
        return job

    def stop(self, jid: str) -> None:
        job = self.get(jid)
        if job is not None:
            job._stop = True

    def destroy(self, jid: str) -> None:
        with self._lock:
            job = self._jobs.pop(jid, None)
        if job is not None:
            job._stop = True

    def count_running(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.state == "running")

    # ---------- 背景執行 ----------

    def _run(self, job: MarketJob) -> None:
        # 各站同時跑。四個站是四家不同的網站，彼此不相干 —— 一起跑不會讓任何
        # 一家多收到一個請求（每一站自己的節奏、間隔都沒變），但總時間從
        # 「四站加起來」變成「最慢的那一站」：實測四站依序約 10 分鐘，一起跑
        # 約 5 分半（新光那 328 秒）。「同時只允許一份工作」的限制不變，那個
        # 擋的是同一家網站被打兩份流量。
        if len(job.keys) > 1:
            job.log(f"{len(job.keys)} 個來源同時開始。")
        threads = [
            threading.Thread(target=self._run_one, args=(job, key), daemon=True)
            for key in job.keys
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        if job.should_stop():
            job.state = "stopped"
            job.log("已停止。")
            return

        ok = [k for k in job.keys if job.sources[k].state == "done"]
        if not ok:
            job.state = "error"
            job.error = "所有來源都失敗了，沒有產生任何檔案。"
        else:
            # 兩個以上才打包 —— 為了一個檔案還要解壓縮很沒道理
            names = job.file_names()
            if len(names) > 1:
                job.zip_name = archive_name(job.day)
                job.zip_bytes = _zip({n: job.get_file(n) for n in names})
                job.log(f"已打包 {len(names)} 個檔案：{job.zip_name}")
            job.state = "done"
            failed = len(job.keys) - len(ok)
            partial = [SOURCES[k].label for k in ok if job.sources[k].warning]
            job.log(
                "完成。"
                + (f"（{failed} 個來源失敗）" if failed else "")
                + (f"（{'、'.join(partial)} 的資料不完整）" if partial else "")
            )

    def _run_one(self, job: MarketJob, key: str) -> None:
        src = SOURCES[key]
        state = job.sources[key]
        state.state = "running"
        started = time.monotonic()

        def source_log(line: str) -> None:
            # 各站同時跑，log 會交錯。「　　名品：1234 件」這種縮排的明細行單獨看
            # 分不出是哪一站的，所以不是以站名開頭的行都補上站名。
            text = line.strip()
            job.log(text if text.startswith(src.label) else f"{src.label}｜{text}")

        try:
            rep = Reporter(state, source_log, job.should_stop)
            rows = src.crawl(rep)

            if job.should_stop():
                state.state = "stopped"
                return

            state.rows = len(rows)
            if not rows:
                # 沒抓到東西不算成功：產一個空檔案給使用者只會讓人以為對方沒商品
                state.state = "error"
                state.error = "沒有抓到任何商品"
                job.log(f"{src.label}：沒有抓到任何商品，不產生檔案")
                return

            state.filename = output_name(src, job.day)
            job.add_file(
                state.filename,
                to_xlsx(rows, src.columns, src.numeric, sheet_title=src.label),
            )
            state.state = "done"
            job.log(
                f"{src.label}：完成，{len(rows)} 筆 -> {state.filename}"
                f"（{time.monotonic() - started:.0f} 秒）"
            )
        except SourceError as e:
            # 這種是寫給使用者看的訊息（被擋、版型改了），原樣講，不加型別名稱
            state.state = "error"
            state.error = str(e)
            job.log(f"{src.label}：失敗 —— {state.error}")
        except Exception as e:
            state.state = "error"
            state.error = f"{type(e).__name__}: {e}"
            job.log(f"{src.label}：失敗 —— {state.error}")
            log.exception("同業比價 %s 爬取失敗", key)

    # ---------- 逾時回收 ----------

    def _reap_loop(self) -> None:
        while True:
            time.sleep(60)
            try:
                self._reap_once()
            except Exception:
                log.exception("回收同業比價工作時出錯")  # 收屍執行緒不能死

    def _reap_once(self) -> None:
        now = time.time()
        with self._lock:
            jobs = list(self._jobs.items())

        for jid, job in jobs:
            if job.state == "running":
                # 卡住的工作要叫它收手。max_jobs 預設是 1，一個永遠不結束的
                # 工作會把所有人擋在門外 —— 對方站台掛在半開連線上就會這樣。
                if now - job.created_at > MAX_RUNTIME:
                    job._stop = True
                    job.log(f"超過 {MAX_RUNTIME // 60} 分鐘仍未完成，已要求停止。")
                continue
            # 跑完的才回收；使用者可能只是把分頁切走了，last_seen 才是依據
            if now - job.last_seen > self.ttl:
                with self._lock:
                    self._jobs.pop(jid, None)


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in files.items():
            z.writestr(name, content)
    return buf.getvalue()
