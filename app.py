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

import os
import re
import shutil
import threading
from datetime import date, datetime
from pathlib import Path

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

import browser
from crawler import LoginError, MfaRejected
from session_manager import SessionManager, State

app = Flask(__name__)

# 沒設 SECRET_KEY 的話每次重啟都會換一把 —— 重啟後大家等於被登出，
# 對這種短任務系統可以接受，但正式部署還是建議在 Zeabur 設一個固定值。
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32)

manager = SessionManager(
    max_sessions=int(os.environ.get("MAX_SESSIONS", "3")),
    idle_timeout=int(os.environ.get("IDLE_TIMEOUT", "900")),
)

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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
    return render_template("index.html", today=date.today().isoformat())


@app.route("/login", methods=["POST"])
def login():
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    target_date = valid_date(request.form.get("target_date", ""))

    if not username or not password:
        flash("請填寫帳號與密碼")
        return redirect(url_for("index"))
    if target_date is None:
        flash("日期格式不正確，請用 YYYY-MM-DD")
        return redirect(url_for("index"))

    drop_session()
    try:
        sess = manager.create()
    except RuntimeError as e:
        flash(str(e))
        return redirect(url_for("index"))

    session["sid"] = sess.sid
    sess.target_date = target_date

    try:
        sess.crawler.open_list_page()
        needs_mfa = sess.crawler.submit_credentials(username, password)
    except LoginError as e:
        sess.state = State.ERROR
        sess.error = str(e)
        return redirect(url_for("progress"))
    except Exception as e:
        sess.state = State.ERROR
        sess.error = f"登入時發生非預期錯誤：{type(e).__name__}"
        return redirect(url_for("progress"))
    finally:
        del password  # 不留在這個 frame 上，避免出現在 traceback 裡

    if needs_mfa:
        sess.state = State.NEED_MFA
        return redirect(url_for("mfa"))

    start_job(sess)
    return redirect(url_for("progress"))


@app.route("/mfa", methods=["GET", "POST"])
def mfa():
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    if sess.state is not State.NEED_MFA:
        return redirect(url_for("progress"))

    if request.method == "GET":
        return render_template("mfa.html", target_date=sess.target_date)

    code = (request.form.get("code") or "").strip()
    if not code:
        flash("請填寫驗證碼")
        return render_template("mfa.html", target_date=sess.target_date)

    try:
        sess.crawler.submit_mfa_code(code)
    except MfaRejected:
        flash("驗證碼不正確或已過期，請再試一次")
        return render_template("mfa.html", target_date=sess.target_date)
    except LoginError as e:
        sess.state = State.ERROR
        sess.error = str(e)
        return redirect(url_for("progress"))

    start_job(sess)
    return redirect(url_for("progress"))


@app.route("/progress")
def progress():
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    return render_template("progress.html", target_date=sess.target_date)


@app.route("/api/status")
def api_status():
    sess = current_session()
    if sess is None:
        return jsonify({"state": "expired", "logs": [], "error": "連線已逾時"}), 410
    return jsonify(sess.snapshot())


@app.route("/download")
def download():
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    if sess.state is not State.DONE or not sess.zip_path or not sess.zip_path.exists():
        abort(404)
    return send_file(
        sess.zip_path,
        as_attachment=True,
        download_name=f"{sess.target_date}裝載表.zip",
        mimetype="application/zip",
    )


@app.route("/debug")
def debug():
    """出錯現場：雲端沒有螢幕，只能靠這頁看那顆 headless 瀏覽器當時看到什麼。"""
    sess = current_session()
    if sess is None:
        flash("連線已逾時，請重新開始")
        return redirect(url_for("index"))
    captures = sess.crawler.captures if sess.crawler else []
    return render_template("debug.html", captures=captures)


@app.route("/finish", methods=["POST"])
def finish():
    """使用者按「結束並關閉」：立刻收掉瀏覽器，不用等逾時。"""
    drop_session()
    return redirect(url_for("index"))


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "active_sessions": manager.count()})


# ---------- 背景任務 ----------


def start_job(sess) -> None:
    """登入完成後，開一條背景執行緒跑下載，HTTP request 立刻返回。"""
    sess.state = State.RUNNING
    threading.Thread(target=_run_job, args=(sess,), daemon=True).start()


def _run_job(sess) -> None:
    try:
        sess.crawler.ensure_list_page()
        result = sess.crawler.run(sess.target_date, should_stop=sess.should_stop)
        sess.result = result

        if sess.should_stop():
            return  # 已經被回收了，不用再打包

        if result.downloaded > 0:
            base = sess.work_dir / f"{sess.target_date}裝載表"
            archive = shutil.make_archive(
                str(base), "zip", root_dir=str(sess.crawler.download_dir)
            )
            sess.zip_path = Path(archive)
            sess.log(f"已打包 {result.downloaded} 個檔案，可以下載了")
        else:
            sess.log(f"{sess.target_date} 沒有找到任何裝載表")

        sess.state = State.DONE
    except Exception as e:
        sess.state = State.ERROR
        sess.error = f"{type(e).__name__}: {e}"
        sess.log(f"執行中斷：{sess.error}")
    finally:
        # 任務結束就不需要瀏覽器了，先放掉記憶體（一顆約 300-500MB）；
        # zip 還在 work_dir 裡留著給人下載，等 session 回收時才一起刪。
        if sess.driver is not None:
            browser.quit_driver(sess.driver, sess.profile_dir)
            sess.driver = None
            sess.profile_dir = None


if __name__ == "__main__":
    # 本機測試用。正式部署走 gunicorn（見 zbpack.json）。
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), threaded=True)
