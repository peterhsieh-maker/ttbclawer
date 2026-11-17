"""虎航報表下載系統 —— Web 版入口。

同一個 Flask app 上有三塊互不相干的功能：

    虎航 ISMS 報表     /  /login  /wait  /captcha  /progress  /download  /again
    採購物流部的工具    /purchasing ...
    同業比價爬蟲       /market ...

虎航報表的流程（每一步都是一個 HTTP request，中間那顆 Chrome 由 SessionManager 保管）：

    /            填自己的帳號、密碼、要抓的報表與日期
    /wait        背景開瀏覽器、填帳密、擷取圖形驗證碼
    /captcha     把虎航登入頁的圖形驗證碼顯示出來，由使用者輸入
    /progress    背景查詢並匯出，前端每秒輪詢一次進度，完成後自動下載
    /again       沿用這次登入再抓一份，不必重打驗證碼

關於帳號密碼：只在 /login 這個 request 裡當區域變數傳給 Selenium，不寫檔、
不進 log、不存進 session 物件。使用者按「結束」或閒置逾時，整顆瀏覽器連同
登入狀態一起銷毀。
"""

import atexit
import io
import json
import logging
import os
import re
import shutil
import socket
import sys
import threading
import time
from datetime import date, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests

from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.exceptions import HTTPException

import buildinfo
from compare import com_tool, kz_tool, tiger_tool
from market import ANALYSIS_PROMPT, SOURCES, WEB_KEYS
from market import diag as market_diag
from market.jobs import MarketJobManager
from scraper import browser
from scraper.crawler import LOGIN_URL, CaptchaRejected, LoginError, SessionExpired
from scraper.sales import default_range as sales_default_range
from scraper.session_manager import SessionClosed, SessionManager, State

ROOT = Path(__file__).resolve().parent
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
log = logging.getLogger("app")


def _configure_logging() -> None:
    """沒有人設過 logging 的話，把 INFO 以上印到 stderr（容器平台會收走）。

    本機用 pythonw 跑時沒有 stderr，那種情況由 main() 另外掛檔案 log。
    """
    root = logging.getLogger()
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    if sys.stderr is not None:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
        root.addHandler(handler)


_configure_logging()
# 啟動當下的程式版本，從 /healthz 報出去。改完程式忘了重啟的話，跑著的版本
# 跟資料夾裡的對不上，service.py status 一眼就看得出來。
APP_VERSION = buildinfo.version()
STARTED_AT = datetime.now().isoformat(timespec="seconds")

app = Flask(__name__)

# 採購物流部那頁一次最多收五個 Excel。報表通常只有幾百 KB 到一兩 MB，給到
# 32 MB 已經很寬鬆，但還是要設上限：不設的話 Flask 會把任意大小的 body 全讀進記憶體。
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024
# cookie 只在同站請求帶上。別的網站上的表單對這裡送 POST 時不會帶到登入中的
# session，也就沒辦法替使用者按下「結束」或「再抓一份」。
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_HTTPONLY"] = True


def _secret_key() -> bytes:
    """SECRET_KEY 沒設固定值時，第一次啟動生一把、存檔後沿用。

    每次啟動都換新 key 的話，所有人的 cookie 立刻失效 —— 正在跑的任務會
    整批斷線找不回來。存在 PROFILE_ROOT 裡：那個位置掛了 Volume 的話，
    連重新部署都不會把使用者踢出去。
    """
    env = os.environ.get("SECRET_KEY")
    if env:
        return env.encode("utf-8")
    keyfile = browser.PROFILE_ROOT / ".flask_secret_key"
    try:
        key = keyfile.read_bytes()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    key = os.urandom(32)
    try:
        keyfile.parent.mkdir(parents=True, exist_ok=True)
        keyfile.write_bytes(key)
    except OSError:
        pass  # 寫不進去就跟原本一樣：單次隨機，重啟才會換
    return key


app.secret_key = _secret_key()

manager = SessionManager(
    max_sessions=int(os.environ.get("MAX_SESSIONS", "3")),
    idle_timeout=int(os.environ.get("IDLE_TIMEOUT", "900")),
)
# 程式正常結束時把瀏覽器都關掉、暫存檔刪掉。被強制結束的話這裡不會跑，
# 那種情況由下次啟動時的 browser.sweep_stale_runs() 收拾。
atexit.register(manager.shutdown)

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
JOB_LABELS = {"loading": "裝載表", "sales": "銷售詳情報表"}

# 虎航 ISMS 擋境外雲端 IP，部署在雲端（Zeabur）連不到虎航。這個變數設了就代表
# 「這一台是連不到虎航的雲端門面」：首頁會把虎航報表功能導到這個對外網址（通常是
# 公司網路機器上的 Cloudflare Tunnel 網址），同時把同樣擋雲端的新光三越藏起來。
# 本機／公司網路那台不設這個變數，就一切照常直接跑。
ISM_EXTERNAL_URL = os.environ.get("ISM_EXTERNAL_URL", "").strip()


def _visible_market_keys() -> tuple[str, ...]:
    """同業比價在這一台能跑的來源。雲端門面（有設 ISM_EXTERNAL_URL）連不到新光，藏起來。"""
    return tuple(k for k in WEB_KEYS if not (ISM_EXTERNAL_URL and k == "skm"))


def current_session():
    return manager.get(session.get("sid"))


def drop_session() -> None:
    sid = session.pop("sid", None)
    if sid:
        manager.destroy(sid)


def valid_date(s: str) -> str | None:
    """檢查並回傳 YYYY-MM-DD；格式不對回 None。"""
    s = (s or "").strip()
    if not DATE_RE.match(s):
        return None
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return None
    return s


def _parse_job(form) -> tuple[str, str, str, str]:
    """表單 → (報表種類, 顯示用的日期, 起, 迄)。格式不對丟 ValueError，訊息給使用者看。

    登入頁與「再抓一份」頁送來的是同一組欄位，檢查也是同一套。
    """
    job_type = form.get("job_type") or "loading"
    if job_type not in JOB_LABELS:
        job_type = "loading"

    if job_type == "sales":
        # 銷售詳情報表：起訖區間（預設當月一號~今天，跟舊系統一致）
        date_from = valid_date(form.get("date_from", ""))
        date_to = valid_date(form.get("date_to", ""))
        if date_from is None or date_to is None:
            raise ValueError("日期格式不正確，請用 YYYY-MM-DD")
        if date_from > date_to:
            raise ValueError("起始日期不能晚於結束日期")
        label = date_from if date_from == date_to else f"{date_from} ~ {date_to}"
        return job_type, label, date_from, date_to

    # 裝載表：單日
    target = valid_date(form.get("target_date", ""))
    if target is None:
        raise ValueError("日期格式不正確，請用 YYYY-MM-DD")
    return job_type, target, target, target


def _date_defaults() -> dict:
    today = date.today()
    month_start, month_end = sales_default_range(today)
    return {"today": today.isoformat(), "month_start": month_start, "month_end": month_end}


@app.after_request
def _response_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    # 進度頁用同源的隱藏 iframe 觸發下載，所以是 SAMEORIGIN 而不是 DENY
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    # 頁面內容都跟當下的工作狀態綁在一起（驗證碼圖、進度），不該被瀏覽器留著
    if resp.mimetype in ("text/html", "application/json"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


# ---------- 頁面 ----------


@app.route("/")
def index():
    sess = current_session()
    if sess is not None:
        # 登入還有效的話別把瀏覽器關掉 —— 那等於逼使用者再打一次驗證碼。
        # 直接帶去「再抓一份」；真的要重來，那一頁有「結束並回首頁」。
        if sess.state is State.RUNNING:
            return redirect(url_for("progress"))
        if sess.state in (State.DONE, State.ERROR) and sess.can_run_again():
            return redirect(url_for("again"))
        drop_session()  # 還沒登入成功的（或已經失效的）就當作重新開始
    return render_template("index.html", external_ism_url=ISM_EXTERNAL_URL, **_date_defaults())


@app.route("/login", methods=["POST"])
def login():
    # 雲端門面連不到虎航，首頁已把登入表單藏起來、只留導向連結；這裡再擋一層，
    # 萬一有人用舊書籤直接 POST 進來，也導回去而不是白開一顆連不到虎航的瀏覽器。
    if ISM_EXTERNAL_URL:
        flash("虎航報表功能請改用公司網路的網址（見首頁連結）")
        return redirect(url_for("index"))

    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    if not username or not password:
        flash("請填寫帳號與密碼")
        return redirect(url_for("index"))
    try:
        job_type, target_date, date_from, date_to = _parse_job(request.form)
    except ValueError as e:
        flash(str(e))
        return redirect(url_for("index"))

    drop_session()
    try:
        sess = manager.create(job_type)
    except RuntimeError as e:
        flash(str(e))
        return redirect(url_for("index"))
    except Exception:
        log.exception("建立 session 失敗")
        flash("系統暫時無法開始新的工作，請稍後再試")
        return redirect(url_for("index"))

    session["sid"] = sess.sid
    sess.target_date = target_date
    sess.date_from, sess.date_to = date_from, date_to
    sess.state = State.LOGGING_IN

    # 開瀏覽器、連 ISMS、填帳密，十幾秒跑不完。這段一定要在背景做：讓 HTTP
    # request 開著等，會撞上反向代理的逾時被切線，使用者看到的就是永遠轉不完
    # 的圈 —— 後端其實還在跑，只是答案回不去了。
    try:
        threading.Thread(
            target=_do_login, args=(sess, username, password), daemon=True
        ).start()
    except Exception:
        log.exception("無法開始登入（session %s）", sess.sid[:8])
        drop_session()   # 沒有執行緒會去跑它，名額要還回去
        flash("系統暫時無法開始新的工作，請稍後再試")
        return redirect(url_for("index"))
    return redirect(url_for("wait"))


def _do_login(sess, username: str, password: str) -> None:
    """背景執行：開瀏覽器、連上虎航、填好帳密、擷取驗證碼圖，然後停下來等使用者輸入。

    帳密只以參數形式存在於這個執行緒的 frame，不會寫到 session 物件上。
    """
    try:
        with sess.driver_lock:
            sess.log("正在開啟瀏覽器 ...")
            manager.start_browser(sess)
            sess.log("正在連線到虎航 ISMS ...")
            if not sess.crawler.open_login_page():
                # 直接進了首頁（瀏覽器身上已經有有效的登入）。全新的 profile 理論上
                # 不會走到這裡，但萬一走到了，照樣能繼續而不是卡住。
                sess.logged_in = True
                sess.log("登入狀態仍有效，不需要重新登入")
                sess.state = State.RUNNING
                _run_job(sess)
                return
            sess.crawler.fill_credentials(username, password)
            sess.captcha_img = sess.crawler.captcha_image()
            sess.log("已填好帳號密碼，請看畫面上的圖形驗證碼並輸入")
            sess.state = State.NEED_CAPTCHA
    except SessionClosed:
        pass  # 使用者在瀏覽器開好之前就離開了，沒有人在等這個結果
    except LoginError as e:
        sess.fail(str(e))
    except Exception as e:
        if sess.should_stop():
            return  # 使用者中途離開，瀏覽器被收掉才出的錯，不算數
        log.exception("登入流程出錯（session %s）", sess.sid[:8])
        sess.fail(f"登入時發生非預期錯誤：{type(e).__name__}: {e}")
    finally:
        del password  # 不留在 frame 上，避免出現在 traceback 裡


@app.route("/captcha", methods=["GET", "POST"])
def captcha():
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    if sess.state is not State.NEED_CAPTCHA:
        return redirect(url_for("wait"))

    if request.method == "GET":
        notice, sess.notice = sess.notice, ""  # 顯示一次就清掉
        if notice:
            flash(notice)
        return render_template(
            "captcha.html", target_date=sess.target_date, captcha_img=sess.captcha_img,
            job_label=JOB_LABELS[sess.job_type],
        )

    code = (request.form.get("code") or "").strip()
    if not code:
        flash("請填寫驗證碼")
        return render_template(
            "captcha.html", target_date=sess.target_date, captcha_img=sess.captcha_img,
            job_label=JOB_LABELS[sess.job_type],
        )

    # 檢查狀態與切換狀態是同一個動作：連點兩下「送出」只有第一下會真的送，
    # 不會有兩條執行緒同時操作同一顆瀏覽器。
    if sess.transition({State.NEED_CAPTCHA}, State.VERIFYING):
        try:
            # 送出驗證碼＋登入要等虎航反應，一樣丟背景，理由跟 /login 相同
            threading.Thread(target=_do_captcha, args=(sess, code), daemon=True).start()
        except Exception as e:
            # 執行緒沒開成的話要把狀態收尾，否則會永遠停在「驗證中」
            log.exception("送出驗證碼時無法開始（session %s）", sess.sid[:8])
            sess.fail(f"無法開始：{type(e).__name__}: {e}")
    return redirect(url_for("wait"))


@app.route("/captcha/refresh", methods=["POST"])
def captcha_refresh():
    """換一張驗證碼。點 canvas 重畫、重新擷圖，很快，直接同步做。"""
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    # 瀏覽器正被別的執行緒用著（例如剛好按了送出）就不換了，原圖照樣能用
    if sess.state is State.NEED_CAPTCHA and sess.driver_lock.acquire(timeout=3):
        try:
            if sess.state is State.NEED_CAPTCHA and sess.crawler is not None:
                sess.captcha_img = sess.crawler.refresh_captcha()
        except Exception:
            log.warning("換驗證碼失敗（session %s）", sess.sid[:8], exc_info=True)
        finally:
            sess.driver_lock.release()
    return redirect(url_for("captcha"))


def _do_captcha(sess, code: str) -> None:
    """背景執行：送出圖形驗證碼並登入，通過就直接開始跑報表。"""
    with sess.driver_lock:
        try:
            sess.log("正在送出驗證碼並登入 ...")
            sess.crawler.submit_captcha(code)
        except CaptchaRejected:
            sess.notice = "圖形驗證碼不正確，已換一張，請重新輸入"
            try:
                sess.captcha_img = sess.crawler.refresh_captcha()
            except Exception:
                log.warning("換驗證碼失敗（session %s）", sess.sid[:8], exc_info=True)
            sess.state = State.NEED_CAPTCHA  # 退回驗證碼頁，同一個 session 可以重試
            return
        except LoginError as e:
            sess.fail(str(e))
            return
        except Exception as e:
            if sess.should_stop():
                return
            log.exception("送出驗證碼時出錯（session %s）", sess.sid[:8])
            sess.fail(f"登入時發生非預期錯誤：{type(e).__name__}: {e}")
            return

        sess.logged_in = True
        sess.log("登入成功")
        sess.state = State.RUNNING
        _run_job(sess)


@app.route("/wait")
def wait():
    """等待頁：背景在跑登入或驗證，這頁輪詢狀態並在完成時自動轉走。"""
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    if sess.state is State.NEED_CAPTCHA:
        return redirect(url_for("captcha"))
    if sess.state in (State.RUNNING, State.DONE, State.ERROR):
        return redirect(url_for("progress"))
    return render_template("wait.html", state=sess.state.value)


@app.route("/progress")
def progress():
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    # 還在登入／驗證階段就進來的話（例如按了上一頁），送回對應的頁面
    if sess.state in (State.LOGGING_IN, State.VERIFYING):
        return redirect(url_for("wait"))
    if sess.state is State.NEED_CAPTCHA:
        return redirect(url_for("captcha"))
    return render_template(
        "progress.html", target_date=sess.target_date, job_label=JOB_LABELS[sess.job_type]
    )


@app.route("/api/status")
def api_status():
    sess = current_session()
    if sess is None:
        return jsonify({"state": "expired", "logs": [], "error": "連線已逾時"}), 410
    return jsonify(sess.snapshot())


def _archive_name(sess) -> str:
    return f"{sess.target_date}{JOB_LABELS[sess.job_type]}"


def _result_files(sess) -> list[Path]:
    """這次任務下載到的檔案（依檔名排序）。"""
    if sess.crawler is None:
        return []
    try:
        return sorted(
            f for f in sess.crawler.download_dir.iterdir()
            if f.is_file() and not f.name.endswith(".crdownload")
        )
    except OSError:
        return []


@app.route("/download")
def download():
    """下載打包好的 zip；只有一個檔案時直接給那個檔案。"""
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    if sess.state is not State.DONE:
        abort(404)

    # 只在真的送得出東西時才標記 —— 下面兩條 abort(404) 的路徑什麼都沒給，
    # 標了的話進度頁會以為使用者拿到檔案了，反而不再自動下載。
    if sess.zip_path and sess.zip_path.exists():
        sess.downloaded_once = True
        return send_file(
            sess.zip_path,
            as_attachment=True,
            download_name=f"{_archive_name(sess)}.zip",
            mimetype="application/zip",
        )

    files = _result_files(sess)
    if len(files) == 1:
        sess.downloaded_once = True
        return send_file(files[0], as_attachment=True, download_name=files[0].name)
    abort(404)


@app.route("/files")
def files():
    """檔案清單，可以一個一個點開下載。

    使用者想要的是「直接給我一個資料夾」，但 HTTP 沒有辦法傳資料夾 ——
    一個回應就是一個檔案。這頁是最接近的替代：不想解壓縮的人可以逐一下載。
    """
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    listing = [{"name": f.name, "kb": max(1, f.stat().st_size // 1024)}
               for f in _result_files(sess)]
    return render_template(
        "files.html", files=listing, title=_archive_name(sess),
        has_zip=bool(sess.zip_path and sess.zip_path.exists()),
    )


@app.route("/file/<path:name>")
def single_file(name: str):
    """下載清單裡的某一個檔案。"""
    sess = current_session()
    if sess is None:
        abort(410)
    if sess.crawler is None:
        abort(404)

    target = (sess.crawler.download_dir / name).resolve()
    # 檔名是使用者可控的路徑片段，必須確認解析後仍落在下載夾內，
    # 否則 ../.. 就能把伺服器上任何檔案讀走
    if sess.crawler.download_dir.resolve() not in target.parents or not target.is_file():
        abort(404)
    return send_file(target, as_attachment=True, download_name=target.name)


@app.route("/debug")
def debug():
    """出錯現場：雲端沒有螢幕，只能靠這頁看那顆 headless 瀏覽器當時看到什麼。"""
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    captures = sess.crawler.captures if sess.crawler else []
    return render_template("debug.html", captures=captures)


@app.route("/again", methods=["GET", "POST"])
def again():
    """一次登入、連續抽多份：沿用同一顆已登入的瀏覽器再抽一份報表，不必重新驗證。"""
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    if sess.state in (State.LOGGING_IN, State.VERIFYING):
        return redirect(url_for("wait"))
    if sess.state is State.NEED_CAPTCHA:
        return redirect(url_for("captcha"))
    if sess.state is State.RUNNING:
        return redirect(url_for("progress"))
    # 瀏覽器還在、而且還是登入狀態才用得了這條路
    if not sess.can_run_again():
        drop_session()
        flash("登入狀態已結束，請重新登入")
        return redirect(url_for("index"))

    if request.method == "GET":
        return render_template("again.html", job_type=sess.job_type, **_date_defaults())

    try:
        job_type, target_date, date_from, date_to = _parse_job(request.form)
    except ValueError as e:
        flash(str(e))
        return redirect(url_for("again"))

    # 連點兩下「開始」只有第一下會真的開跑（理由同 /captcha）
    if sess.transition({State.DONE, State.ERROR}, State.RUNNING):
        try:
            manager.new_run(sess, job_type)
            sess.target_date = target_date
            sess.date_from, sess.date_to = date_from, date_to
            threading.Thread(target=_run_job, args=(sess,), daemon=True).start()
        except Exception as e:
            # 狀態已經切成 RUNNING 了。這裡不收尾的話沒有任何執行緒會把它切回來，
            # 進度頁會一直顯示「進行中」、也沒有結束鈕可按，名額就被卡住。
            log.exception("開始再抓一份時出錯（session %s）", sess.sid[:8])
            sess.fail(f"無法開始：{type(e).__name__}: {e}")
    return redirect(url_for("progress"))


@app.route("/finish", methods=["POST"])
def finish():
    """使用者按「結束並回首頁」：立刻收掉瀏覽器，不用等逾時。"""
    drop_session()
    return redirect(url_for("index"))


@app.route("/healthz")
def healthz():
    return jsonify({
        "ok": True,
        "version": APP_VERSION,
        "started": STARTED_AT,
        "active_sessions": manager.count(),
        "market_running": market_jobs.count_running(),
    })


@app.route("/netcheck")
def netcheck():
    """不透過 Chrome，直接用 HTTP 測這台機器能不能連到虎航，並回報出口 IP。

    用來分辨「Chrome 載不動」到底是 Chrome 的問題，還是根本連不到／被虎航擋
    （雲端機房 IP 常被 WAF 擋，就像同業比價的新光三越那樣）。出口 IP 也是萬一要
    請虎航放行名單時要給對方的東西。
    """
    out: dict = {}
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
        )
    }
    t0 = time.monotonic()
    try:
        r = requests.get(LOGIN_URL, headers=headers, timeout=25)
        out["tigerair"] = {
            "ok": True,
            "status": r.status_code,
            "bytes": len(r.content),
            "seconds": round(time.monotonic() - t0, 1),
            "has_login_form": ('id="PW"' in r.text) or ("EMPLOYEE_NO" in r.text),
            "server": r.headers.get("Server", ""),
        }
    except Exception as e:
        out["tigerair"] = {
            "ok": False,
            "error": f"{type(e).__name__}: {e}"[:300],
            "seconds": round(time.monotonic() - t0, 1),
        }
    for name, url in (("egress_ip", "https://api.ipify.org"), ("egress_ip_alt", "https://ifconfig.me/ip")):
        try:
            out[name] = requests.get(url, timeout=10).text.strip()[:60]
            break
        except Exception as e:
            out[name] = f"err: {type(e).__name__}"
    return app.response_class(
        json.dumps(out, ensure_ascii=False, indent=2),
        mimetype="application/json; charset=utf-8",
    )


_selftest_lock = threading.Lock()


@app.route("/selftest")
def selftest():
    """實地跑一次登入前的每一步，回報各花多久、卡在哪。

    /login 沒有回應時，使用者只看得到一直轉圈，但成因可能是 Chrome 根本起不來、
    也可能是這台機器連不到 ISMS，處理方式完全不同。這頁把兩者分開。

    只走到登入頁為止，不送出任何帳號密碼。
    """
    if not _selftest_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "已有一個自我檢測在跑，請稍候"}), 429

    steps: list[dict] = []
    driver = None
    base = None

    def step(name, fn, report=True):
        """跑一步並記錄耗時。

        report=False 表示回傳值不放進 JSON —— WebDriver 之類的物件不可序列化，
        放進去會讓整個回應在 jsonify 時爆掉（變成 500，反而看不到任何診斷）。
        """
        t0 = time.monotonic()
        try:
            value = fn()
            entry = {"step": name, "ok": True, "seconds": round(time.monotonic() - t0, 1)}
            if report:
                entry["value"] = value
            steps.append(entry)
            return value
        except Exception as e:
            steps.append(
                {"step": name, "ok": False, "seconds": round(time.monotonic() - t0, 1),
                 "error": f"{type(e).__name__}: {e}"[:400]}
            )
            raise

    started = time.monotonic()
    try:
        base = step("建立暫存資料夾", lambda: browser.create_session_dir("selftest"), report=False)
        driver = step(
            "啟動 headless Chrome",
            lambda: browser.create_driver(base / "profile", base / "dl"),
            report=False,  # WebDriver 物件不可 JSON 序列化
        )
        step("Chrome 版本", lambda: driver.capabilities.get("browserVersion"))
        step("瀏覽器語言", lambda: driver.execute_script("return navigator.languages"))
        step("連線到虎航登入頁", lambda: driver.get(LOGIN_URL) or "已載入")
        step("最終網址", lambda: driver.current_url)
        step("頁面標題", lambda: driver.title)
        step(
            "等待登入頁出現密碼欄位",
            lambda: WebDriverWait(driver, 30)
            .until(
                EC.presence_of_element_located(
                    (By.CSS_SELECTOR, "input[type='password']")
                )
            )
            and "已出現",
        )
        step(
            "頁面文字（判斷中英文）",
            lambda: driver.find_element(By.TAG_NAME, "body").text[:160],
        )
        ok = True
    except Exception:
        ok = False
    finally:
        # 關瀏覽器要好幾秒，丟背景做，診斷結果先回去
        threading.Thread(
            target=browser.destroy_session_dir, args=(driver, base), daemon=True
        ).start()
        _selftest_lock.release()

    return jsonify(
        {
            "ok": ok,
            "total_seconds": round(time.monotonic() - started, 1),
            "max_sessions": manager.max_sessions,
            "active_sessions": manager.count(),
            "steps": steps,
        }
    )


# ---------- 背景任務 ----------


def _run_job(sess) -> None:
    """跑一份報表（背景執行緒）。呼叫之前狀態已經切到 RUNNING。

    跑完「不」關瀏覽器 —— 那顆已登入的 Chrome 要留著讓下一份報表沿用（/again），
    不必重打驗證碼。瀏覽器會在使用者按「結束」或閒置逾時（SessionManager 回收）
    時才連同登入狀態一起銷毀。代價是記憶體會一直佔著（一顆約 300–500MB）。
    """
    try:
        with sess.driver_lock:
            if sess.job_type == "sales":
                result = sess.crawler.run(
                    sess.date_from, sess.date_to, should_stop=sess.should_stop
                )
            else:
                result = sess.crawler.run(sess.target_date, should_stop=sess.should_stop)
        sess.result = result

        if sess.should_stop():
            return  # 已經被回收了，不用再打包

        files = _result_files(sess)
        # 只有一個檔案時不打包 —— 為了一個檔案還要解壓縮很沒道理
        if len(files) > 1:
            base = sess.work_dir / _archive_name(sess)
            archive = shutil.make_archive(
                str(base), "zip", root_dir=str(sess.crawler.download_dir)
            )
            sess.zip_path = Path(archive)
            sess.log(f"已打包 {len(files)} 個檔案，可以下載了")
        elif files:
            sess.log("完成，可以下載了")
        else:
            sess.log(f"{sess.target_date} 沒有找到任何資料")

        sess.state = State.DONE
    except SessionExpired as e:
        # 虎航那邊的登入過期了，這顆瀏覽器不能再沿用，「再抓一份」也要跟著收起來
        sess.logged_in = False
        sess.log(f"執行中斷：{e}")
        sess.fail(str(e))
    except LoginError as e:
        # 爬蟲自己判斷出來、已經寫成人話的錯誤（報表頁載入逾時、查詢條件沒出現）
        sess.log(f"執行中斷：{e}")
        sess.fail(str(e))
    except Exception as e:
        if sess.should_stop():
            return  # 使用者中途離開，瀏覽器被收掉才出的錯，不算數
        log.exception("報表任務出錯（session %s）", sess.sid[:8])
        sess.log(f"執行中斷：{type(e).__name__}: {e}")
        sess.fail(f"{type(e).__name__}: {e}")


# ---------- 採購物流部 ----------
#
# 跟上面的爬蟲流程沒有交集：不開瀏覽器、不用登入、也不佔 SessionManager 的名額。
# 檔案上傳進來、算完直接回傳，全程在記憶體裡，伺服器不留任何檔案。
# 三個工具（華航 CI/KZ 比對、虎航海關比對、華航庫存彙整）同一頁、同一套流程，
# 只差在收幾個檔、呼叫誰。

COM_FIELDS = (
    ("erp", com_tool.ERP_LABEL),
    ("mapping", com_tool.MAP_LABEL),
    ("kz", com_tool.KZ_LABEL),
)
TIGER_FIELDS = (
    ("erp", tiger_tool.ERP_LABEL),
    ("tiger", tiger_tool.TIGER_LABEL),
)

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _wants_json() -> bool:
    """這個 request 是前端的 fetch（要 JSON）還是一般的頁面瀏覽。"""
    accept = request.accept_mimetypes
    return bool(accept.accept_json and not accept.accept_html)


def _com_error(message: str, status: int = 400):
    """比對失敗。前端是 fetch，回 JSON；沒有 JS 時退回 flash + 導回原頁。"""
    if _wants_json():
        return jsonify({"error": message}), status
    flash(message)
    return redirect(url_for("purchasing"))


def _run_tool(tool, args, input_error, output_name: str, what: str):
    """跑一個工具函式、把它回傳的 xlsx 當附件送出去。

    tool(*args) 要回 (xlsx 內容, 筆數)；input_error 是它用來說「上傳的檔不對」
    的例外型別，訊息會原樣給使用者看。
    """
    try:
        content, rows = tool(*args)
    except input_error as e:
        return _com_error(str(e))
    except Exception as e:
        # 欄位齊全但內容不對（例如庫存數量欄混進文字）會走到這裡。堆疊留在
        # 伺服器 log，使用者只會看到型別和訊息 —— 足夠回報，又不外洩路徑。
        log.exception("%s 失敗", what)
        return _com_error(f"計算時發生非預期錯誤：{type(e).__name__}: {e}")

    resp = send_file(
        io.BytesIO(content),
        as_attachment=True,
        download_name=output_name,
        mimetype=XLSX_MIME,
    )
    # 下載本身不會告訴前端算了幾筆，靠這個 header 帶回去顯示
    resp.headers["X-Row-Count"] = str(rows)
    return resp


def _run_compare(fields, compare, input_error, output_name: str, what: str):
    """收齊固定幾個上傳欄位（一欄一檔）、跑比對、回傳 xlsx。"""
    uploads = []
    for field, label in fields:
        f = request.files.get(field)
        if f is None or not f.filename:
            return _com_error(f"請選擇「{label}」")
        uploads.append(f.read())
    return _run_tool(compare, uploads, input_error, output_name, what)


KZ_DATE_FORMATS = ("%Y-%m-%d", "%Y%m%d")


def _kz_date(s: str) -> str | None:
    """彙整檔名用的資料日期，回傳 8 碼 YYYYMMDD；格式不對回 None。

    網頁的日期欄送出來是 YYYY-MM-DD；直接打 8 碼（原本 VBS 的格式）也收。
    """
    s = (s or "").strip()
    for fmt in KZ_DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).strftime("%Y%m%d")
        except ValueError:
            continue
    return None


@app.route("/purchasing")
def purchasing():
    return render_template("purchasing.html", today=date.today().isoformat())


@app.route("/purchasing/compare", methods=["POST"])
def purchasing_compare():
    return _run_compare(
        COM_FIELDS, com_tool.compare, com_tool.ComInputError, com_tool.OUTPUT_NAME, "CI/KZ"
    )


@app.route("/purchasing/tiger", methods=["POST"])
def purchasing_tiger():
    return _run_compare(
        TIGER_FIELDS, tiger_tool.compare, tiger_tool.TigerInputError, tiger_tool.OUTPUT_NAME, "虎航海關"
    )


@app.route("/purchasing/kz", methods=["POST"])
def purchasing_kz():
    """華航庫存彙整：一個欄位收五個檔（順序、檔名不拘），外加一個日期。"""
    files = [
        (f.filename, f.read())
        for f in request.files.getlist("files")
        if f is not None and f.filename
    ]
    if not files:
        return _com_error(f"請選擇「{kz_tool.FILES_LABEL}」")
    date_str = _kz_date(request.form.get("date", ""))
    if date_str is None:
        return _com_error("資料日期格式不正確，請用 YYYY-MM-DD 或 8 碼 YYYYMMDD")
    return _run_tool(
        kz_tool.merge, [files], kz_tool.KzInputError, kz_tool.output_name(date_str), "華航庫存彙整"
    )


# ---------- 同業比價 ----------
#
# 跟上面兩塊都沒有交集：不開瀏覽器、不用登入、也不佔 SessionManager 的名額。
# 但跟比對工具不同的是它要跑好幾分鐘，所以得像爬蟲那樣丟背景執行緒 + 輪詢進度。
# 結果（xlsx／zip）全部放在記憶體裡，跟比對工具一樣伺服器不留檔。

market_jobs = MarketJobManager()


@app.route("/market")
def market():
    # 重新整理或關掉分頁再回來時，接回還在跑的那份工作
    job = market_jobs.get(session.get("market_jid"))
    return render_template(
        "market.html",
        sources=[SOURCES[k] for k in _visible_market_keys()],
        active_jid=job.jid if job else "",
        prompt=ANALYSIS_PROMPT,
    )


@app.route("/market/start", methods=["POST"])
def market_start():
    data = request.get_json(silent=True) or {}
    wanted = data.get("sources")
    if not isinstance(wanted, list):
        return jsonify({"error": "參數格式不正確"}), 400
    # 照可見來源過一遍：同時完成「擋掉不認識的值」與「固定執行順序」。
    # 只能在本機跑的來源（雲端門面上的新光）不在裡面，從這裡送進來也會被濾掉。
    keys = [k for k in _visible_market_keys() if k in wanted]
    if not keys:
        return jsonify({"error": "請至少選一個來源"}), 400

    try:
        job = market_jobs.create(keys)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 409

    session["market_jid"] = job.jid
    return jsonify({"jid": job.jid})


@app.route("/market/status/<jid>")
def market_status(jid: str):
    job = market_jobs.get(jid)
    if job is None:
        return jsonify({"state": "expired", "error": "這份爬取已經過期或不存在"}), 410
    return jsonify(job.snapshot())


@app.route("/market/stop/<jid>", methods=["POST"])
def market_stop(jid: str):
    market_jobs.stop(jid)
    return jsonify({"ok": True})


@app.route("/market/file/<jid>/<path:name>")
def market_file(jid: str, name: str):
    """下載某一個 xlsx。

    檔案是記憶體裡的一個 dict，這裡只做鍵值查詢、從頭到尾不碰檔案系統，
    所以檔名就算被塞了 ../.. 也只會查無此鍵回 404。
    """
    job = market_jobs.get(jid)
    if job is None:
        abort(410)
    content = job.get_file(name)
    if content is None:
        abort(404)
    return send_file(
        io.BytesIO(content), as_attachment=True, download_name=name, mimetype=XLSX_MIME
    )


_market_diag_lock = threading.Lock()


@app.route("/market/selftest")
def market_selftest():
    """從伺服器這一端實地打四個站，回報誰擋了、以及這台機器的出口 IP。

    本機抓得到、雲端回 403 的時候，錯誤訊息本身分不出是「程式要改」還是
    「連線來源要換」。這頁把兩者分開 —— 出口 IP 與所屬機房正是對方 WAF
    判斷的依據，也是唯一能解釋「同一支程式兩種結果」的變數。
    """
    if not _market_diag_lock.acquire(blocking=False):
        return jsonify({"error": "已有一個診斷在跑，請稍候"}), 429
    try:
        report = market_diag.run()
    except Exception as e:
        # 這頁是別的東西壞掉時最後的觀測手段，它自己絕不能變成 500 ——
        # 那樣就從「看得到現場」退回「什麼都不知道」。
        log.exception("同業比價連線診斷失敗")
        report = {"verdict": f"診斷本身出錯：{type(e).__name__}: {e}"}
    finally:
        _market_diag_lock.release()

    # 這份報告是要給人讀、直接複製貼出來的。jsonify 預設 ensure_ascii=True，
    # 會把所有中文變成 \uXXXX，整頁等於不能讀，所以自己輸出 UTF-8 並縮排。
    return app.response_class(
        json.dumps(report, ensure_ascii=False, indent=2),
        mimetype="application/json; charset=utf-8",
    )


@app.route("/market/zip/<jid>")
def market_zip(jid: str):
    job = market_jobs.get(jid)
    if job is None:
        abort(410)
    if not job.zip_bytes:
        abort(404)
    return send_file(
        io.BytesIO(job.zip_bytes),
        as_attachment=True,
        download_name=job.zip_name,
        mimetype="application/zip",
    )


# ---------- 錯誤頁 ----------

ERROR_MESSAGES = {
    404: "找不到這個頁面或檔案。",
    405: "這個網址不能這樣用，請從首頁重新開始。",
    410: "這份檔案已經過期被回收了，請重新抓一次。",
    500: "系統發生錯誤，請稍後再試；持續發生的話請通知管理者。",
}


@app.errorhandler(413)
def too_large(e):
    return _com_error("檔案太大（單次上傳上限 32 MB），請確認選到的是報表檔", 413)


@app.errorhandler(HTTPException)
def http_error(e):
    """404／410／500 之類：給一頁看得懂的中文說明，而不是瀏覽器預設的英文錯誤頁。"""
    code = e.code or 500
    message = ERROR_MESSAGES.get(code, f"發生錯誤（{code}）。")
    if _wants_json():
        return jsonify({"error": message}), code
    return render_template("error.html", code=code, message=message), code


# ---------- 啟動 ----------


def _add_file_log() -> None:
    """把 log 寫進 logs/app.log（會自動輪替）。

    本機是用 pythonw 在背景跑的，沒有視窗、stderr 也不存在 —— 不寫檔的話，
    出了事完全沒有紀錄可以查。
    """
    log_dir = Path(os.environ.get("LOG_DIR") or (ROOT / "logs"))
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_dir / "app.log", maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
    except OSError:
        return  # 寫不了檔就算了，不能因為 log 讓網站起不來
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)


def _listen_socket(host: str, port: int) -> socket.socket:
    """綁好要聽的埠，並保證同一個埠上只會有這一份服務。

    Windows 的 SO_REUSEADDR 允許兩個 process 同時聽同一個埠，連線會隨機落到
    其中一個 —— 而 session 存在各自的記憶體裡，表現出來就是「剛登入、下一步
    卻說連線已逾時」。2026-11 實際發生過（不小心啟動了兩次）。用
    SO_EXCLUSIVEADDRUSE 綁，第二份啟動時會直接失敗，而不是悄悄並存。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    return sock


def main() -> int:
    """本機／公司電腦上的啟動點（python app.py）。容器裡走 gunicorn，不經過這裡。"""
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    _add_file_log()

    try:
        sock = _listen_socket(host, port)
    except OSError as e:
        log.error("埠 %d 已經被占用，這一份不啟動（%s）。多半是服務已經在跑了。", port, e)
        return 1

    # 上一次若是被強制結束的，瀏覽器跟暫存檔會留在原地；開工前先收乾淨。
    # 放背景做：要呼叫系統指令找殘留行程，不該拖住開始服務的時間。
    threading.Thread(target=browser.sweep_stale_runs, daemon=True).start()

    try:
        from waitress import create_server
    except ImportError:
        # 沒裝 waitress 就退回 Flask 內建的開發用伺服器（單人測試夠用）。
        # 它要自己綁埠，所以先把剛剛占住的放掉。
        sock.close()
        log.warning("沒有安裝 waitress，改用 Flask 內建伺服器（pip install waitress 可改善）")
        app.run(host=host, port=port, threaded=True)
        return 0

    # 同時在線的請求大多是每秒一次的進度輪詢（很快），但比對工具與診斷頁會
    # 佔住執行緒好幾秒，給寬一點才不會互相排隊。
    server = create_server(
        app,
        sockets=[sock],
        threads=int(os.environ.get("WEB_THREADS", "16")),
        ident="ttb-web",
    )
    log.info("版本 %s 啟動，聽 %s:%d（pid %d）", APP_VERSION, host, port, os.getpid())
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        log.info("服務結束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
