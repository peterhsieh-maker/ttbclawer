"""裝載表下載系統 —— Web 版入口。

流程（每一步都是一個 HTTP request，中間那顆 Chrome 由 SessionManager 保管）：

    /            填自己的帳號、密碼、要抓的出庫日期
    /mfa         系統已幫你送出帳密，把信箱收到的驗證碼填進來
    /progress    背景執行緒在跑下載，前端每 2 秒輪詢一次進度
    /download    打包好的 zip

關於帳號密碼：只在 /login 這個 request 裡當區域變數傳給 Selenium，不寫檔、
不進 log、不存進 session 物件。使用者關掉分頁或閒置逾時，整顆瀏覽器連同
登入狀態一起銷毀。
"""

import io
import json
import os
import re
import shutil
import threading
import time
from datetime import date, datetime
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

from compare import com_tool, kz_tool, tiger_tool
from market import ANALYSIS_PROMPT, SOURCES, WEB_KEYS
from market import diag as market_diag
from market.jobs import MarketJobManager
from scraper import browser
from scraper.crawler import LOGIN_URL, CaptchaRejected, LoginError
from scraper.sales import default_range as sales_default_range
from scraper.session_manager import SessionManager, State

app = Flask(__name__)

# 採購物流部那頁一次最多收五個 Excel。報表通常只有幾百 KB 到一兩 MB，給到
# 32 MB 已經很寬鬆，但還是要設上限：不設的話 Flask 會把任意大小的 body 全讀進記憶體。
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024

def _secret_key() -> bytes:
    """SECRET_KEY 沒設固定值時，第一次啟動生一把、存檔後沿用。

    每次啟動都換新 key 的話，所有人的 cookie 立刻失效 —— 正在跑的任務會
    整批斷線找不回來。存在 PROFILE_ROOT 裡：那個位置掛了 Volume 的話
    （README 建議的部署方式），連重新部署都不會把使用者踢出去。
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

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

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


# ---------- 頁面 ----------


@app.route("/")
def index():
    drop_session()  # 回首頁就當作重新開始，順手把上一輪的瀏覽器收掉
    today = date.today()
    month_start, month_end = sales_default_range(today)
    return render_template(
        "index.html",
        today=today.isoformat(),
        month_start=month_start,
        month_end=month_end,
        external_ism_url=ISM_EXTERNAL_URL,
    )


@app.route("/login", methods=["POST"])
def login():
    # 雲端門面連不到虎航，首頁已把登入表單藏起來、只留導向連結；這裡再擋一層，
    # 萬一有人用舊書籤直接 POST 進來，也導回去而不是白開一顆連不到虎航的瀏覽器。
    if ISM_EXTERNAL_URL:
        flash("虎航報表功能請改用公司網路的網址（見首頁連結）")
        return redirect(url_for("index"))

    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    job_type = request.form.get("job_type") or "loading"
    if job_type not in ("loading", "sales"):
        job_type = "loading"

    if not username or not password:
        flash("請填寫帳號與密碼")
        return redirect(url_for("index"))

    if job_type == "sales":
        # 銷售詳情報表：起訖區間（預設當月一號~今天，跟舊系統一致）
        date_from = valid_date(request.form.get("date_from", ""))
        date_to = valid_date(request.form.get("date_to", ""))
        if date_from is None or date_to is None:
            flash("日期格式不正確，請用 YYYY-MM-DD")
            return redirect(url_for("index"))
        if date_from > date_to:
            flash("起始日期不能晚於結束日期")
            return redirect(url_for("index"))
        target_date = f"{date_from} ~ {date_to}" if date_from != date_to else date_from
    else:
        # 裝載表：單日
        target_date = valid_date(request.form.get("target_date", ""))
        if target_date is None:
            flash("日期格式不正確，請用 YYYY-MM-DD")
            return redirect(url_for("index"))
        date_from = date_to = target_date

    drop_session()
    try:
        sess = manager.create(username, job_type)
    except RuntimeError as e:
        flash(str(e))
        return redirect(url_for("index"))

    session["sid"] = sess.sid
    sess.job_type = job_type
    sess.target_date = target_date
    sess.date_from, sess.date_to = date_from, date_to
    sess.state = State.LOGGING_IN

    # 登入要開瀏覽器、連 ISM、送出帳密，二三十秒跑不完。這段一定要在背景做：
    # 讓 HTTP request 開著等，會撞上反向代理的逾時被切線，使用者看到的就是
    # 永遠轉不完的圈 —— 後端其實還在跑，只是答案回不去了。
    threading.Thread(
        target=_do_login, args=(sess, username, password), daemon=True
    ).start()
    return redirect(url_for("wait"))


def _do_login(sess, username: str, password: str) -> None:
    """背景執行：連上虎航、填好帳密、擷取驗證碼圖，然後停下來等使用者輸入。

    帳密只以參數形式存在於這個執行緒的 frame，不會寫到 session 物件上。
    """
    try:
        sess.log("正在開啟瀏覽器並連線到虎航 ISMS ...")
        # profile 的 cookie 若還有效會直接進首頁，那就不必再登入。
        if not sess.crawler.open_login_page():
            sess.log("登入狀態仍有效，不需要重新登入")
            start_job(sess)
            return
        sess.crawler.fill_credentials(username, password)
        sess.captcha_img = sess.crawler.captcha_image()
        sess.log("已填好帳號密碼，請看畫面上的圖形驗證碼並輸入")
        sess.state = State.NEED_CAPTCHA
    except LoginError as e:
        sess.state = State.ERROR
        sess.error = str(e)
    except Exception as e:
        sess.state = State.ERROR
        sess.error = f"登入時發生非預期錯誤：{type(e).__name__}: {e}"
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
            "captcha.html", target_date=sess.target_date, captcha_img=sess.captcha_img
        )

    code = (request.form.get("code") or "").strip()
    if not code:
        flash("請填寫驗證碼")
        return render_template(
            "captcha.html", target_date=sess.target_date, captcha_img=sess.captcha_img
        )

    # 送出驗證碼＋登入要等虎航反應，一樣丟背景，理由跟 /login 相同
    sess.state = State.VERIFYING
    threading.Thread(target=_do_captcha, args=(sess, code), daemon=True).start()
    return redirect(url_for("wait"))


@app.route("/captcha/refresh", methods=["POST"])
def captcha_refresh():
    """換一張驗證碼。點 canvas 重畫、重新擷圖，很快，直接同步做。"""
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    if sess.state is State.NEED_CAPTCHA and sess.crawler is not None:
        try:
            sess.captcha_img = sess.crawler.refresh_captcha()
        except Exception:
            pass  # 換不成就維持原圖，使用者還是可以按原來那張輸入
    return redirect(url_for("captcha"))


def _do_captcha(sess, code: str) -> None:
    """背景執行：送出圖形驗證碼並登入，通過就直接開始跑報表。"""
    try:
        sess.log("正在送出驗證碼並登入 ...")
        sess.crawler.submit_captcha(code)
    except CaptchaRejected:
        sess.notice = "圖形驗證碼不正確，已換一張，請重新輸入"
        try:
            sess.captcha_img = sess.crawler.refresh_captcha()
        except Exception:
            pass
        sess.state = State.NEED_CAPTCHA  # 退回驗證碼頁，同一個 session 可以重試
        return
    except LoginError as e:
        sess.state = State.ERROR
        sess.error = str(e)
        return
    except Exception as e:
        sess.state = State.ERROR
        sess.error = f"登入時發生非預期錯誤：{type(e).__name__}: {e}"
        return

    sess.log("登入成功")
    start_job(sess)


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
    return render_template("progress.html", target_date=sess.target_date)


@app.route("/api/status")
def api_status():
    sess = current_session()
    if sess is None:
        return jsonify({"state": "expired", "logs": [], "error": "連線已逾時"}), 410
    return jsonify(sess.snapshot())


def _archive_name(sess) -> str:
    if sess.job_type == "sales":
        return f"{sess.target_date}銷售詳情報表"
    return f"{sess.target_date}裝載表"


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
    # 瀏覽器還在（登入狀態還在）才用得了這條路
    if sess.driver is None or sess.crawler is None:
        flash("登入狀態已結束，請重新登入")
        return redirect(url_for("index"))
    if sess.state in (State.LOGGING_IN, State.VERIFYING, State.RUNNING):
        return redirect(url_for("progress"))
    if sess.state is State.NEED_CAPTCHA:
        return redirect(url_for("captcha"))

    if request.method == "GET":
        today = date.today()
        month_start, month_end = sales_default_range(today)
        return render_template(
            "again.html",
            today=today.isoformat(),
            month_start=month_start,
            month_end=month_end,
            job_type=sess.job_type,
        )

    job_type = request.form.get("job_type") or "loading"
    if job_type not in ("loading", "sales"):
        job_type = "loading"
    if job_type == "sales":
        date_from = valid_date(request.form.get("date_from", ""))
        date_to = valid_date(request.form.get("date_to", ""))
        if date_from is None or date_to is None:
            flash("日期格式不正確，請用 YYYY-MM-DD")
            return redirect(url_for("again"))
        if date_from > date_to:
            flash("起始日期不能晚於結束日期")
            return redirect(url_for("again"))
        target_date = f"{date_from} ~ {date_to}" if date_from != date_to else date_from
    else:
        target_date = valid_date(request.form.get("target_date", ""))
        if target_date is None:
            flash("日期格式不正確，請用 YYYY-MM-DD")
            return redirect(url_for("again"))
        date_from = date_to = target_date

    manager.new_run(sess, job_type)
    sess.target_date = target_date
    sess.date_from, sess.date_to = date_from, date_to
    start_job(sess)
    return redirect(url_for("progress"))


@app.route("/finish", methods=["POST"])
def finish():
    """使用者按「結束並關閉」：立刻收掉瀏覽器，不用等逾時。"""
    drop_session()
    return redirect(url_for("index"))


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "active_sessions": manager.count()})


@app.route("/netcheck")
def netcheck():
    """不透過 Chrome，直接用 HTTP 測容器能不能連到虎航，並回報出口 IP。

    用來分辨「Chrome 載不動」到底是 Chrome 的問題，還是容器根本連不到／被虎航擋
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
    """在容器裡實地跑一次登入前的每一步，回報各花多久、卡在哪。

    /login 沒有回應時，使用者只看得到一直轉圈，但成因可能是 Chrome 根本起不來、
    也可能是容器連不到 ISM，處理方式完全不同。這頁把兩者分開。

    只走到登入頁為止，不送出任何帳號密碼。
    """
    if not _selftest_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "已有一個自我檢測在跑，請稍候"}), 429

    steps: list[dict] = []
    driver = None
    profile = None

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
        profile = step("建立暫存 profile", lambda: str(browser.create_profile_dir()))
        profile = Path(profile)
        dl = profile.parent / "selftest_dl"

        driver = step(
            "啟動 headless Chrome",
            lambda: browser.create_driver(profile, dl),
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
        if driver is not None:
            # 自我檢測用的是一次性的暫存 profile，該刪。這裡明寫出來，是因為
            # 「忘記帶 delete、吃到預設值」正是持久 profile 失效過的原因。
            browser.quit_driver(driver, profile, delete=True)
        elif profile is not None:
            shutil.rmtree(profile, ignore_errors=True)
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


def start_job(sess) -> None:
    """登入完成後，開一條背景執行緒跑下載，HTTP request 立刻返回。"""
    sess.state = State.RUNNING
    threading.Thread(target=_run_job, args=(sess,), daemon=True).start()


def _run_job(sess) -> None:
    try:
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
    except Exception as e:
        sess.state = State.ERROR
        sess.error = f"{type(e).__name__}: {e}"
        sess.log(f"執行中斷：{sess.error}")
    # 跑完「不」關瀏覽器 —— 使用者選了「一次登入、連續抽多份」，那顆已登入的
    # Chrome 要留著讓下一份報表沿用（/again），不必重打驗證碼。瀏覽器會在使用者
    # 按「結束」或閒置逾時（SessionManager 回收）時才連同登入狀態一起銷毀。
    # 代價是記憶體會一直佔著（一顆約 300-500MB），這是這個選項本來的取捨。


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


def _com_error(message: str, status: int = 400):
    """比對失敗。前端是 fetch，回 JSON；沒有 JS 時退回 flash + 導回原頁。"""
    if request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html:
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
        app.logger.exception("%s 失敗", what)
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
        app.logger.exception("同業比價連線診斷失敗")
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


@app.errorhandler(413)
def too_large(e):
    return _com_error("檔案太大（單次上傳上限 32 MB），請確認選到的是報表檔", 413)


if __name__ == "__main__":
    # 本機測試用。正式部署走 gunicorn（見 Dockerfile 的 CMD）。
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), threaded=True)
