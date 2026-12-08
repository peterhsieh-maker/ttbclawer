# -*- coding: utf-8 -*-
"""端對端測試：真的 Chrome、真的 Selenium、真的把網站開起來，對著假的虎航站台跑。

    .venv\\Scripts\\python.exe tests\\e2e_isms.py
    .venv\\Scripts\\python.exe tests\\e2e_isms.py --with-tunnel   連 Cloudflare 通道的開關一起測

會在本機開兩個埠（網站 18180、假虎航 18200），跑完自己收掉，不碰正式的 8080。
需要這台電腦有 Chrome。大約 3～4 分鐘。

測的是「我們這一側的流程」：登入兩段式、驗證碼錯了重來、查詢與匯出、切兩張
工作表、再抓一份、連點兩下不會跑兩次、名額滿了的處理、被強制結束後下次啟動
會把殘留的 Chrome 收掉、同一個埠不能開兩份、service.py 的啟動／停止。
虎航真站有沒有改版，這裡測不出來。
"""

import io
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

APP_PORT = 18180
FAKE_PORT = 18200
# 一定要在 import service 之前設好：service 的預設埠是正式的 8080，
# 測試程式裡任何一個沒帶參數的呼叫都不該有機會碰到它。
os.environ["PORT"] = str(APP_PORT)
os.environ["TUNNEL_METRICS_PORT"] = "20250"

import service  # noqa: E402  （借用它「誰在聽這個埠」「照命令列找行程」的工具）
from tests import fake_isms  # noqa: E402
APP = f"http://127.0.0.1:{APP_PORT}"
FAKE = f"http://127.0.0.1:{FAKE_PORT}"
RUNTIME_BASE = Path(tempfile.gettempdir()) / "ttb_web_runtime"

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  —— {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)
    return ok


def section(title: str) -> None:
    print(f"\n== {title}")


# ---------- 網站行程 ----------


class App:
    """python app.py 開起來的那個網站。"""

    def __init__(self, workdir: Path):
        self.env = {
            **os.environ,
            "PORT": str(APP_PORT),
            "ISMS_BASE_URL": f"{FAKE}{fake_isms.BASE}",
            "LOG_DIR": str(workdir / "logs"),
            "SECRET_KEY": "e2e-test-secret-key-not-for-production",
            "MAX_SESSIONS": "2",
            "EVICT_IDLE_SECONDS": "4",
            "DOWNLOAD_TIMEOUT": "6",       # 「匯出沒有檔案下來」那個情境不必真的等兩分鐘
            "TUNNEL_METRICS_PORT": "20250",
        }
        # 正式環境沒有開 UTF-8 模式（pythonw 直接跑），測試也不要開，
        # 不然「少寫一個 encoding=」這種錯在這裡會被蓋掉、到正式環境才爆。
        self.env.pop("PYTHONUTF8", None)
        self.log_dir = workdir / "logs"
        self.proc = None

    def start(self) -> None:
        self.proc = subprocess.Popen([sys.executable, "app.py"], cwd=ROOT, env=self.env)
        deadline = time.time() + 40
        while time.time() < deadline:
            if self.healthy():
                return
            time.sleep(0.3)
        raise RuntimeError("網站沒有在 40 秒內啟動")

    def healthy(self) -> bool:
        try:
            return requests.get(f"{APP}/healthz", timeout=2).ok
        except requests.RequestException:
            return False

    def pid(self) -> int | None:
        # venv 的 python.exe 只是轉接器，真正在聽埠的是它底下那個 process
        pids = service.listening_pids(APP_PORT)
        return pids[0] if pids else None

    def run_dir(self) -> Path | None:
        pid = self.pid()
        found = list(RUNTIME_BASE.glob(f"run-{pid}-*")) if pid else []
        return found[0] if found else None

    def hard_kill(self) -> None:
        """模擬被工作管理員強制結束：只砍網站本身，不砍它底下的 Chrome。"""
        pid = self.pid()
        if pid:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
        self.wait_port_free()

    def stop(self) -> None:
        pid = self.pid()
        if pid:
            service.kill_tree(pid)
        self.wait_port_free()

    def wait_port_free(self) -> None:
        for _ in range(60):
            if not service.listening_pids(APP_PORT):
                return
            time.sleep(0.25)


def chrome_count(token: str) -> int:
    return len(service.find_pids("chrome.exe", token)) + len(service.find_pids("chromedriver.exe", token))


# ---------- 假扮使用者 ----------


class User:
    def __init__(self):
        self.s = requests.Session()
        self.s.trust_env = False
        self.captcha_index = 0   # 假站台的驗證碼照固定順序換，這裡跟著數

    def status(self) -> dict:
        r = self.s.get(f"{APP}/api/status", timeout=10)
        return r.json() | {"_http": r.status_code}

    def wait_state(self, wanted, timeout: float = 90) -> dict:
        deadline = time.time() + timeout
        st = {}
        while time.time() < deadline:
            st = self.status()
            if st.get("state") in wanted:
                return st
            time.sleep(0.3)
        raise TimeoutError(f"等不到 {wanted}，停在 {st.get('state')}：{st.get('error')} / {st.get('logs')}")

    def login(self, job="loading", day="2026-11-17", date_from="", date_to="",
              user=fake_isms.USER, pw=fake_isms.PASSWORD) -> requests.Response:
        self.captcha_index = 0
        data = {"username": user, "password": pw, "job_type": job, "target_date": day,
                "date_from": date_from, "date_to": date_to}
        return self.s.post(f"{APP}/login", data=data, allow_redirects=False, timeout=30)

    def code(self) -> str:
        return fake_isms.CODES[self.captcha_index % len(fake_isms.CODES)]

    def send_captcha(self, code: str) -> None:
        self.s.post(f"{APP}/captcha", data={"code": code}, allow_redirects=False, timeout=30)

    def login_to_done(self, **kw) -> dict:
        self.login(**kw)
        self.wait_state({"need_captcha"})
        self.send_captcha(self.code())
        return self.wait_state({"done", "error"})

    def again(self, job="loading", day="2026-11-17", date_from="", date_to="") -> dict:
        data = {"job_type": job, "target_date": day, "date_from": date_from, "date_to": date_to}
        self.s.post(f"{APP}/again", data=data, allow_redirects=False, timeout=30)
        return self.wait_state({"done", "error"})

    def download(self):
        r = self.s.get(f"{APP}/download", timeout=30)
        return r


def fake_stats() -> dict:
    return requests.get(f"{FAKE}/__stats", timeout=5).json()


def fake_post(path: str) -> None:
    requests.post(f"{FAKE}{path}", timeout=5)


def files_containing(root: Path, needle: str) -> list[str]:
    """root 底下哪些檔案的內容裡有 needle（讀不了的檔略過）。"""
    hits = []
    for variant in (needle.encode("utf-8"), needle.encode("utf-16-le")):
        for f in root.rglob("*"):
            try:
                if f.is_file() and variant in f.read_bytes():
                    hits.append(str(f.relative_to(root)))
            except OSError:
                pass
    return sorted(set(hits))


def blocks(ws) -> list[str]:
    """工作表裡每張裝載表的編號（主資料列第 3 欄）。"""
    return [str(ws.cell(row=r, column=3).value) for r in range(2, ws.max_row + 1)
            if str(ws.cell(row=r, column=1).value or "").isdigit()
            and len(str(ws.cell(row=r, column=1).value)) == 8]


# ---------- 各個情境 ----------


def scenario_password_stays_off_disk(app: App) -> None:
    section("密碼不落地")
    # 這時那顆瀏覽器還開著、剛用這組密碼登入過：是最容易留下痕跡的時刻
    run_dir = app.run_dir()
    hits = files_containing(run_dir, fake_isms.PASSWORD)
    check("瀏覽器的暫存資料夾（profile、chromedriver 的 log）裡找不到密碼", not hits, str(hits))
    hits = files_containing(app.log_dir, fake_isms.PASSWORD)
    check("網站自己的 log 裡找不到密碼", not hits, str(hits))
    check("chromedriver 的 log 檔有在（確認掃到的是對的地方）",
          bool(list(run_dir.glob("s-*/chromedriver.log"))))


def scenario_leave_during_login(app: App) -> None:
    section("瀏覽器還在開、登入頁還在載入時就離開")
    fake_post("/__slow_login?seconds=4")
    u = User()
    u.login(day="2026-11-17")
    time.sleep(1.5)                                   # 這時背景正卡在載入登入頁
    check("狀態是登入中", u.status().get("state") == "logging_in", str(u.status().get("state")))
    r = u.s.get(f"{APP}/", allow_redirects=False, timeout=10)
    check("回首頁就是重新開始", r.status_code == 200)
    run_dir = app.run_dir()
    for _ in range(40):
        if chrome_count(run_dir.name) == 0 and not list(run_dir.glob("s-*")):
            break
        time.sleep(0.5)
    check("那顆開到一半的瀏覽器有被收掉", chrome_count(run_dir.name) == 0, str(chrome_count(run_dir.name)))
    check("名額有還回去", requests.get(f"{APP}/healthz", timeout=5).json()["active_sessions"] == 0)
    check("暫存資料夾沒有留下", not list(run_dir.glob("s-*")), str(list(run_dir.glob("s-*"))))
    fake_post("/__reset")


def scenario_export_timeout(u: User) -> None:
    section("按了匯出但沒有檔案下來")
    fake_post("/__no_export")
    st = u.again(job="loading", day="2026-11-17")
    check("正常結束而不是卡住，並講出是匯出失敗",
          st["state"] == "done" and st["file_count"] == 0 and st["failed"] == ["KHH 匯出失敗", "TPE 匯出失敗"], str(st))
    check("有留下出錯現場", st["captures"] >= 1, str(st["captures"]))
    page = u.s.get(f"{APP}/debug", timeout=30).text
    check("出錯現場頁顯示得出來（截圖、按鈕、表格筆數）",
          "匯出沒產生檔案" in page and "data:image/png;base64," in page and "表格筆數" in page
          and "查詢" in page and " 筆" in page)
    check("登入還在，可以再抓一份", st["can_again"] is True)
    fake_post("/__reset")


def scenario_happy_path(u: User) -> None:
    section("登入兩段式＋驗證碼錯一次＋裝載表")
    fake_post("/__reset")
    r = u.login(day="2026-11-17")
    check("/login 立刻返回（不等瀏覽器啟動）", r.status_code == 302 and r.elapsed.total_seconds() < 1.5,
          f"{r.status_code} {r.elapsed.total_seconds():.2f}s")
    st = u.wait_state({"need_captcha", "error"})
    check("停在等驗證碼", st["state"] == "need_captcha", str(st.get("error")))
    page = u.s.get(f"{APP}/captcha", timeout=10).text
    check("驗證碼頁有擷到圖", 'src="data:image/png;base64,' in page)

    u.send_captcha("ZZZZ")                       # 故意填錯
    st = u.wait_state({"need_captcha", "error", "done"})
    u.captcha_index += 1                         # 填錯之後系統會自動換一張
    check("填錯驗證碼會退回驗證碼頁", st["state"] == "need_captcha", str(st.get("error")))
    check("而且有提示訊息", "圖形驗證碼不正確" in u.s.get(f"{APP}/captcha", timeout=10).text)

    u.s.post(f"{APP}/captcha/refresh", allow_redirects=False, timeout=30)   # 手動換一張
    u.captcha_index += 1
    u.send_captcha(u.code())
    st = u.wait_state({"done", "error"})
    check("登入成功並跑完", st["state"] == "done", str(st.get("error")) + str(st.get("logs")))
    check("進度有走完", st["total"] == 3 and st["done"] == 3, f"{st['done']}/{st['total']}")
    check("找到 7 張裝載表", st["found"] == 7, str(st["found"]))
    check("可以再抓一份", st["can_again"] is True)

    stats = fake_stats()
    stations = [q["station"] for q in stats["loading_queries"]]
    check("只查兩輪：KHH 然後 TPE（少了原本為匯出多查的那一輪）", stations == ["KHH", "TPE"], str(stations))
    q = stats["loading_queries"][-1]
    check("查詢條件：POS是否下載不指定（維持網站預設）、狀態=有效、日期正確",
          (q["pos"], q["status"], q["date"]) == ("null", "0", "2026-11-17"), str(q))
    check("進度紀錄有寫出實際用的查詢條件", any("POS是否下載＝" in line for line in st["logs"]), str(st["logs"]))
    check("匯出只給畫面上那一站時：兩站各匯出一次", stats["exports"] == 2, str(stats["exports"]))

    r = u.download()
    check("下載到 xlsx", r.status_code == 200 and "attachment" in r.headers.get("Content-Disposition", ""),
          str(r.status_code))
    wb = load_workbook(io.BytesIO(r.content))
    check("兩張工作表 TPE／KHH", wb.sheetnames == ["TPE", "KHH"], str(wb.sheetnames))
    ids = fake_isms.loading_ids("2026-11-17")
    check("TPE 分頁剛好是 TPE 的 5 張", sorted(blocks(wb["TPE"])) == sorted(ids["TPE"]), str(blocks(wb["TPE"])))
    check("KHH 分頁剛好是 KHH 的 2 張", sorted(blocks(wb["KHH"])) == sorted(ids["KHH"]), str(blocks(wb["KHH"])))
    check("每張 5 列（主資料＋小標＋3 列明細）、標題 1 列",
          wb["TPE"].max_row == 1 + 5 * 5 and wb["KHH"].max_row == 1 + 2 * 5,
          f"{wb['TPE'].max_row}, {wb['KHH'].max_row}")
    check("原本的格式有保留（標題粗體、欄寬 20）",
          all(wb[s]["A1"].font.b for s in ("TPE", "KHH"))
          and wb["KHH"].column_dimensions["C"].width == 20)
    check("第二次看狀態：已下載過", u.status()["downloaded_once"] is True)


def scenario_again(u: User) -> None:
    section("再抓一份：銷售報表、只有 KHH 有班的日子、兩站都沒有的日子")
    fake_post("/__reset")
    posts_before = fake_stats()["login_posts"]
    st = u.again(job="sales", date_from="2026-11-02", date_to="2026-11-04")
    check("銷售報表跑完", st["state"] == "done" and st["found"] == 9, f"{st['state']} {st.get('found')} {st.get('error')}")
    r = u.download()
    wb = load_workbook(io.BytesIO(r.content))
    check("銷售報表 9 筆＋標題", wb.active.max_row == 10, str(wb.active.max_row))
    check("檔名帶起訖日期", "20261102-20261104" in requests.utils.unquote(r.headers.get("Content-Disposition", "")),
          r.headers.get("Content-Disposition", ""))
    check("沿用登入，沒有再登入一次", fake_stats()["login_posts"] == posts_before)

    fake_post("/__reset")
    st = u.again(job="loading", day="2026-11-13")
    stations = [q["station"] for q in fake_stats()["loading_queries"]]
    check("TPE 沒班：KHH 查完當場匯出，不必回頭重查",
          stations == ["KHH", "TPE"] and fake_stats()["exports"] == 1, str(stations))
    wb = load_workbook(io.BytesIO(u.download().content))
    check("KHH 2 張、TPE 分頁只剩標題",
          len(blocks(wb["KHH"])) == 2 and wb["TPE"].max_row == 1, f"{blocks(wb['KHH'])} {wb['TPE'].max_row}")

    # 網站匯出不看站別、一次給兩站（2026-11-18 以前的行為）：結果要一模一樣
    fake_post("/__reset")
    fake_post("/__export_all")
    st = u.again(job="loading", day="2026-11-17")
    wb = load_workbook(io.BytesIO(u.download().content))
    ids = fake_isms.loading_ids("2026-11-17")
    check("匯出一次就含兩站時：沿用同一個檔、不匯出第二次", fake_stats()["exports"] == 1, str(fake_stats()["exports"]))
    check("而且兩張分頁照樣分得對",
          sorted(blocks(wb["TPE"])) == sorted(ids["TPE"]) and sorted(blocks(wb["KHH"])) == sorted(ids["KHH"])
          and st["found"] == 7, f"{blocks(wb['TPE'])} {blocks(wb['KHH'])}")
    fake_post("/__reset")

    st = u.again(job="loading", day="2026-11-01")
    check("兩站都沒資料：正常結束、沒有檔案", st["state"] == "done" and st["file_count"] == 0, str(st))
    check("沒檔案時 /download 是 404 而不是壞掉", u.download().status_code == 404)

    st = u.again(job="sales", date_from="2026-11-01", date_to="2026-11-01")
    check("銷售報表查無資料：正常結束、沒有檔案", st["state"] == "done" and st["file_count"] == 0, str(st))

    r = u.s.get(f"{APP}/", allow_redirects=False, timeout=10)
    check("登入還有效時回首頁，直接帶去「再抓一份」而不是把瀏覽器關掉",
          r.status_code == 302 and r.headers["Location"].endswith("/again"), r.headers.get("Location", ""))
    check("壞日期被擋下", "日期格式不正確" in u.s.post(f"{APP}/again", data={"job_type": "loading", "target_date": "2026-13-45"}, timeout=10).text)
    r = u.s.get(f"{APP}/file/..%2F..%2Fapp.py", timeout=10)
    check("檔名塞 ../ 讀不到別的檔", r.status_code == 404, str(r.status_code))


def scenario_expired(u: User) -> None:
    section("虎航那邊登入過期")
    fake_post("/__expire")
    st = u.again(job="loading", day="2026-11-17")
    check("講清楚是登入過期", st["state"] == "error" and "登入階段已逾時" in st["error"], str(st.get("error")))
    check("不再提供「再抓一份」", st["can_again"] is False)
    r = u.s.get(f"{APP}/again", allow_redirects=False, timeout=10)
    check("硬進 /again 會被帶回首頁重新登入", r.status_code == 302 and r.headers["Location"].endswith("/"))
    check("那個 session 已經收掉", u.status()["_http"] == 410)
    fake_post("/__reset")


def scenario_double_submit(app: App) -> None:
    section("連點兩下送出")
    fake_post("/__reset")
    u = User()
    u.login(day="2026-11-17")
    u.wait_state({"need_captcha"})
    cookies = u.s.cookies.get_dict()

    def submit():
        requests.post(f"{APP}/captcha", data={"code": u.code()}, cookies=cookies,
                      allow_redirects=False, timeout=30)

    threads = [threading.Thread(target=submit) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    st = u.wait_state({"done", "error"})
    stats = fake_stats()
    check("跑完", st["state"] == "done", str(st.get("error")))
    check("只登入一次", stats["login_posts"] == 1, str(stats["login_posts"]))
    check("報表只跑一次", len(stats["loading_queries"]) == 2 and stats["exports"] == 2,
          f"{len(stats['loading_queries'])} 次查詢、{stats['exports']} 次匯出")

    fake_post("/__reset")
    data = {"job_type": "loading", "target_date": "2026-11-14"}

    def again():
        requests.post(f"{APP}/again", data=data, cookies=cookies, allow_redirects=False, timeout=30)

    threads = [threading.Thread(target=again) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    time.sleep(1)
    st = u.wait_state({"done", "error"})
    stats = fake_stats()
    check("「再抓一份」連點也只跑一次", st["state"] == "done" and stats["exports"] == 1
          and len(stats["loading_queries"]) == 2, f"{stats['exports']} 次匯出、{len(stats['loading_queries'])} 次查詢")

    run_dir = app.run_dir()
    before = len(list(run_dir.glob("s-*")))
    t0 = time.time()
    r = u.s.post(f"{APP}/finish", allow_redirects=False, timeout=30)
    check("按「結束」立刻返回（關瀏覽器在背景做）", r.status_code == 302 and time.time() - t0 < 1.0,
          f"{time.time() - t0:.2f}s")
    for _ in range(40):
        if len(list(run_dir.glob("s-*"))) < before:
            break
        time.sleep(0.5)
    check("結束後瀏覽器的暫存資料夾有刪掉", len(list(run_dir.glob("s-*"))) == before - 1,
          f"{before} -> {len(list(run_dir.glob('s-*')))}")


def scenario_wrong_password() -> None:
    section("密碼打錯")
    u = User()
    st = u.login_to_done(pw="not-the-password")
    check("講出站台給的錯誤訊息", st["state"] == "error" and "帳號或密碼錯誤" in st["error"], str(st.get("error")))
    check("沒登入成功就沒有「再抓一份」", st["can_again"] is False)
    r = u.s.get(f"{APP}/", allow_redirects=False, timeout=10)
    check("回首頁就是重新開始", r.status_code == 200)
    check("session 已收掉", u.status()["_http"] == 410)


def scenario_capacity() -> tuple[User, User]:
    section("同時人數上限（測試環境設 2）與讓位")
    a, b, c = User(), User(), User()
    check("第一個人跑完", a.login_to_done(day="2026-11-14")["state"] == "done")
    check("第二個人跑完", b.login_to_done(day="2026-11-14")["state"] == "done")
    a.status()             # 兩個人都還在看畫面
    b.status()
    r = c.s.post(f"{APP}/login", data={"username": fake_isms.USER, "password": fake_isms.PASSWORD,
                                       "job_type": "loading", "target_date": "2026-11-14"}, timeout=30)
    check("名額滿、而且大家都剛用過：第三個人被擋下並說明原因", "上限 2" in r.text, r.text[-300:])
    time.sleep(5)          # 超過 EVICT_IDLE_SECONDS（測試環境 4 秒）
    b.status()             # b 還在看畫面，a 已經走了
    c.login(day="2026-11-14")
    st = c.wait_state({"need_captcha", "error"})
    check("閒置的那個讓位，第三個人進得來", st["state"] == "need_captcha", str(st.get("error")))
    check("被讓位的是閒置最久的 a", a.status()["_http"] == 410 and b.status()["_http"] == 200)
    return b, c


def scenario_crash_recovery(app: App) -> None:
    section("網站被強制結束 → 下次啟動把殘留的 Chrome 收掉")
    run_dir = app.run_dir()
    token = run_dir.name
    alive = chrome_count(token)
    check("目前有背景瀏覽器在跑", alive > 0, str(alive))
    app.hard_kill()
    check("網站被砍之後 Chrome 還留著（這就是要解決的問題）", chrome_count(token) > 0)
    app.start()
    for _ in range(40):
        if chrome_count(token) == 0 and not run_dir.exists():
            break
        time.sleep(0.5)
    check("重新啟動後殘留的 Chrome 全收掉了", chrome_count(token) == 0, str(chrome_count(token)))
    check("殘留的暫存資料夾也刪掉了", not run_dir.exists())


def scenario_single_instance(app: App) -> None:
    section("同一個埠不能開兩份")
    second = subprocess.Popen([sys.executable, "app.py"], cwd=ROOT, env=app.env)
    try:
        code = second.wait(timeout=30)
    except subprocess.TimeoutExpired:
        second.kill()
        code = None
    check("第二份直接結束（exit 1），不會悄悄並存", code == 1, str(code))
    check("埠上還是只有一份", len(service.listening_pids(APP_PORT)) == 1, str(service.listening_pids(APP_PORT)))
    log = (app.log_dir / "app.log").read_text(encoding="utf-8", errors="replace")
    check("log 裡有寫原因", "已經被占用" in log)
    check("原本那一份照常服務", app.healthy())


def run_service(app: App, *args) -> tuple[int, str]:
    out = subprocess.run([sys.executable, "service.py", *args], cwd=ROOT, env=app.env,
                         capture_output=True, text=True, encoding="utf-8", errors="replace")
    return out.returncode, out.stdout + out.stderr


def scenario_service(app: App) -> None:
    section("service.py：status／stop／start／restart")
    code, out = run_service(app, "status")
    check("status 看得到伺服器在跑", code == 0 and "執行中" in out, out)

    u = User()
    u.login(day="2026-11-14")
    u.wait_state({"need_captcha"})
    code, out = run_service(app, "stop")
    check("有人在用時 stop 會拒絕", code == 1 and "--force" in out, out)
    check("拒絕之後服務還在", app.healthy())

    token = app.run_dir().name
    code, out = run_service(app, "restart", "--force", "--no-tunnel")
    check("restart --force 成功", code == 0 and "伺服器已啟動" in out, out)
    check("重啟後是健康的", app.healthy())
    for _ in range(30):
        if chrome_count(token) == 0:
            break
        time.sleep(0.5)
    check("舊的那份留下的 Chrome 有收掉", chrome_count(token) == 0, str(chrome_count(token)))

    # 現在這一份是照正式的方式起來的：service.py → pythonw、背景獨立執行、沒有
    # console、沒有 UTF-8 模式。前面的情境都是 python.exe 直接跑，這裡補上這一塊。
    p = User()
    st = p.login_to_done(day="2026-11-17")
    check("照正式方式啟動的伺服器上，登入到產出報表整條跑得完",
          st["state"] == "done" and st["found"] == 7, f"{st.get('state')} {st.get('error')} {st.get('logs')}")
    r = p.download()
    check("檔案下載得到、內容是兩張工作表",
          r.status_code == 200 and load_workbook(io.BytesIO(r.content)).sheetnames == ["TPE", "KHH"])
    check("正式方式下密碼一樣不落地",
          not files_containing(app.run_dir(), fake_isms.PASSWORD) and not files_containing(app.log_dir, fake_isms.PASSWORD))
    selftest = requests.get(f"{APP}/selftest", timeout=120).json()
    check("/selftest 每一步都走得完", selftest.get("ok") is True and len(selftest.get("steps", [])) >= 8, str(selftest))
    p.s.post(f"{APP}/finish", allow_redirects=False, timeout=30)
    log = (app.log_dir / "app.log").read_text(encoding="utf-8", errors="replace")
    check("背景執行時有寫 log", "啟動，聽" in log and "session" in log)

    code, out = run_service(app, "start", "--no-tunnel")
    check("已經在跑時 start 不會再開一份", code == 0 and "已經在跑" in out
          and len(service.listening_pids(APP_PORT)) == 1, out)
    code, out = run_service(app, "stop")
    check("stop 成功", code == 0 and "已停止" in out, out)
    check("埠已釋放", not service.listening_pids(APP_PORT))
    code, out = run_service(app, "status")
    check("status 回報沒有在跑", code == 1 and "沒有在跑" in out, out)


def scenario_tunnel(app: App) -> None:
    section("service.py：Cloudflare 通道的開與關（會真的連到 Cloudflare）")
    code, out = run_service(app, "start")
    url_line = next((line for line in out.splitlines() if "trycloudflare.com" in line), "")
    check("start 會把通道開起來並印出網址", code == 0 and bool(url_line), out)
    code, out2 = run_service(app, "status")
    check("status 看得到同一個網址", url_line.split("https://")[-1].split()[0] in out2 if url_line else False, out2)
    code, out3 = run_service(app, "restart", "--force")
    check("restart 不動通道（網址照舊）", "通道沒有動" in out3, out3)
    code, out4 = run_service(app, "stop", "--all")
    check("stop --all 連通道一起停", code == 0 and "通道已停止" in out4, out4)
    time.sleep(1)
    check("通道真的沒了", service._get_json("http://127.0.0.1:20250/quicktunnel", timeout=2) is None)


def main() -> int:
    with_tunnel = "--with-tunnel" in sys.argv
    if service.listening_pids(APP_PORT) or service.listening_pids(FAKE_PORT):
        print(f"埠 {APP_PORT} 或 {FAKE_PORT} 已經有東西在聽，先把上一輪測試收掉再跑。")
        return 2

    workdir = Path(tempfile.mkdtemp(prefix="ttb_e2e_"))
    fake = fake_isms.serve_in_thread(FAKE_PORT)
    app = App(workdir)
    started = time.time()
    try:
        app.start()
        u = User()
        scenario_happy_path(u)
        scenario_password_stays_off_disk(app)
        scenario_again(u)
        scenario_export_timeout(u)
        scenario_expired(u)
        scenario_leave_during_login(app)
        scenario_double_submit(app)
        scenario_wrong_password()
        scenario_capacity()
        scenario_crash_recovery(app)
        scenario_single_instance(app)
        scenario_service(app)
        if with_tunnel:
            scenario_tunnel(app)
    except Exception as e:
        import traceback

        traceback.print_exc()
        failures.append(f"測試中斷：{type(e).__name__}: {e}")
    finally:
        app.stop()
        fake.shutdown()
        try:
            from scraper import browser

            browser.sweep_stale_runs()
        except Exception:
            pass

    print(f"\n{'=' * 60}\n耗時 {time.time() - started:.0f} 秒")
    if failures:
        print(f"{len(failures)} 項沒過：")
        for name in failures:
            print(f"  - {name}")
        print(f"（網站的 log 在 {workdir / 'logs' / 'app.log'}）")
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
