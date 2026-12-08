# -*- coding: utf-8 -*-
"""模擬的虎航 ISMS 站台，給端對端測試用（tests/e2e_isms.py）。

真的 ISMS 登入要人填圖形驗證碼，沒辦法自動測。這支照著爬蟲實際會碰到的東西
做了一個假的：同樣的元素 id、同樣的「前端比對驗證碼、錯了跳 alert」、同樣的
jQuery(...).data('kendoXxx') 介面、同樣「匯出忽略站別、一次給兩站」的行為、
同樣的巢狀匯出格式。這樣整條流程（真的 Chrome、真的 Selenium、真的下載）
可以在沒有虎航帳號的情況下從頭跑到尾。

它不能證明「虎航的網站沒改版」—— 那只有真的登入才知道。它能證明的是我們
自己這一側的流程沒有被改壞。

驗證碼是固定順序的：第一張 A1B2，每點一次 canvas 換下一張。測試程式照這個
順序就知道現在該填什麼。
"""

import io
import threading
from datetime import date, timedelta

from flask import Flask, jsonify, make_response, redirect, request, send_file
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

BASE = "/P25184W01"
USER = "tester"
# 密碼刻意取一個不可能在別處出現的字串：測試會掃整個暫存資料夾，確認它沒有
# 被任何東西（瀏覽器 profile、chromedriver 的 log、我們自己的 log）寫到磁碟上。
PASSWORD = "pw-7Kq2-ZXv9"
USERS = {USER: PASSWORD}
CODES = ["A1B2", "C3D4", "E5F6", "G7H8", "J9K0", "L1M2"]

# 特別安排的日期；其餘日期一律 TPE 3 張、KHH 1 張
LOADING = {
    "2026-11-17": {"TPE": 5, "KHH": 2},
    "2026-11-14": {"TPE": 2, "KHH": 0},
    "2026-11-13": {"TPE": 0, "KHH": 2},   # 只有 KHH 有班：最後查的 TPE 沒資料，要重查
    "2026-11-01": {"TPE": 0, "KHH": 0},   # 兩站都沒有
}
NO_SALES_DAYS = {"2026-11-01"}


def loading_ids(day: str) -> dict[str, list[str]]:
    counts = LOADING.get(day, {"TPE": 3, "KHH": 1})
    tag = day.replace("-", "")[-4:]
    return {
        "TPE": [f"BB{tag}1{i:03d}" for i in range(1, counts["TPE"] + 1)],
        "KHH": [f"BB{tag}2{i:03d}" for i in range(1, counts["KHH"] + 1)],
    }


def sales_rows(date_from: str, date_to: str) -> list[list]:
    start, end = date.fromisoformat(date_from), date.fromisoformat(date_to)
    rows = []
    day = start
    while day <= end:
        if day.isoformat() not in NO_SALES_DAYS:
            for i in range(3):
                rows.append([day.strftime("%Y/%m/%d"), f"IT{200 + i}", "TPE", "NRT",
                             f"B00{i}", f"商品{i}", 100 + i])
        day += timedelta(days=1)
    return rows


LOGIN_PAGE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><title>ISMS 登入</title></head>
<body>
<form id="loginForm" method="post" action="__BASE__/Account/Login">
  <input id="EMPLOYEE_NO" name="EMPLOYEE_NO">
  <input id="PW" name="PW" type="password">
  <canvas id="canvas" width="198" height="60"></canvas>
  <input id="code" name="code">
  <button type="button" id="LoginBtn">登入</button>
  <div id="txtErrorMsg">__ERROR__</div>
</form>
<script>
var CODES = __CODES__;
var idx = 0;
function draw() {
  var c = document.getElementById('canvas'), ctx = c.getContext('2d');
  ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, c.width, c.height);
  ctx.fillStyle = '#000'; ctx.font = '32px sans-serif';
  window.__captcha = CODES[idx % CODES.length];
  ctx.fillText(window.__captcha, 40, 42);
}
document.getElementById('canvas').addEventListener('click', function () { idx++; draw(); });
draw();
document.getElementById('LoginBtn').addEventListener('click', function () {
  // 跟真的站一樣：前端比對，錯了跳 alert 並擋住送出
  if (document.getElementById('code').value !== window.__captcha) { alert('驗證碼錯誤'); return false; }
  document.getElementById('loginForm').submit();
});
</script>
</body></html>"""

# 一個一直在轉的小方塊。真站的頁面隨時都在重繪（動畫、載入遮罩），而完全靜態的
# 頁面在 headless Chrome 裡不會產生新的畫面 —— 實測這種情況下剛導完頁的原生
# 點擊會被整個吞掉（頁面連 mousedown 都收不到）。放一個動畫讓假站台的行為
# 貼近真站，測到的才是我們的流程，而不是 headless 的這個特性。
REPAINT = (
    '<div style="width:8px;height:8px;background:#ccc;animation:fakespin 1s linear infinite"></div>'
    "<style>@keyframes fakespin{to{transform:rotate(360deg)}}</style>"
)

# 假的 jQuery＋Kendo：只做爬蟲會呼叫到的那幾個介面。元件刻意晚一點才初始化、
# 按鈕的處理器也晚一點才綁上，模擬真站「按鈕看得到但還不能點」的那段空窗。
KENDO_STUB = """
(function () {
  var store = new WeakMap();
  window.jQuery = function (sel) {
    var els = (typeof sel === 'string')
      ? Array.prototype.slice.call(document.querySelectorAll(sel)) : [sel];
    return { length: els.length, data: function (k) {
      if (!els.length) return undefined;
      var d = store.get(els[0]); return d ? d[k] : undefined; } };
  };
  window.__kendo = function (id, kind, obj) {
    var el = document.getElementById(id), d = store.get(el) || {};
    d[kind] = obj; store.set(el, d);
  };
})();
function widget() { var v = null; return { value: function (x) { if (arguments.length) v = x; return v; } }; }
function ymd(d) { function p(n) { return (n < 10 ? '0' : '') + n; }
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()); }
var rows = [];
var grid = { dataSource: { total: function () { return rows.length; }, data: function () { return rows; } } };
function loadRows(url) {
  var mask = document.createElement('div'); mask.className = 'k-loading-mask'; document.body.appendChild(mask);
  fetch(url).then(function (r) { return r.json(); }).then(function (j) {
    setTimeout(function () { rows = j.rows; mask.remove(); }, 150);
  });
}
"""

LOADING_PAGE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><title>裝載表狀態查詢</title></head>
<body>
<nav><a href="__BASE__/Home/Index">首頁</a></nav>
<button id="SearchButton">查詢</button> <button id="ExportButton">匯出</button>
<div id="dlg" style="display:none">
  <input id="ddlLOAD_STATION"><input id="ddlPOS_STATUS"><input id="ddlDFC_STATUS"><input id="dpkDF_DATE">
  <button class="btn-confirm">確認</button>
</div>
<div class="k-grid" id="grid"></div>
<script>
__KENDO__
var last = null;
setTimeout(function () {
  __kendo('ddlLOAD_STATION', 'kendoDropDownList', widget());
  __kendo('ddlPOS_STATUS', 'kendoDropDownList', widget());
  __kendo('ddlDFC_STATUS', 'kendoDropDownList', widget());
  __kendo('dpkDF_DATE', 'kendoDatePicker', widget());
  __kendo('grid', 'kendoGrid', grid);
}, 250);
setTimeout(function () {
  document.getElementById('SearchButton').addEventListener('click', function () {
    document.getElementById('dlg').style.display = 'block';
  });
  document.querySelector('.btn-confirm').addEventListener('click', function () {
    document.getElementById('dlg').style.display = 'none';
    last = {
      station: jQuery('#ddlLOAD_STATION').data('kendoDropDownList').value(),
      pos: jQuery('#ddlPOS_STATUS').data('kendoDropDownList').value(),
      status: jQuery('#ddlDFC_STATUS').data('kendoDropDownList').value(),
      date: ymd(jQuery('#dpkDF_DATE').data('kendoDatePicker').value())
    };
    loadRows('__BASE__/api/loading?station=' + last.station + '&date=' + last.date +
             '&pos=' + last.pos + '&status=' + last.status);
  });
  document.getElementById('ExportButton').addEventListener('click', function () {
    if (!rows.length) return;   // 跟真站一樣：grid 沒資料時匯出鈕沒有反應
    window.location = '__BASE__/SMSW0501/Export?date=' + last.date + '&station=' + last.station;
  });
}, 400);
</script>
</body></html>"""

SALES_PAGE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><title>銷售詳情報表</title></head>
<body>
<nav><a href="__BASE__/Home/Index">首頁</a></nav>
<button id="btnSearch">查詢</button> <button id="btnExport">匯出</button>
<div id="dlg" style="display:none">
  <input id="ddlLOAD_STATION"><input id="dpkFlightDate_Start"><input id="dpkFlightDate_End">
  <button class="btn-confirm">確認</button>
</div>
<div class="k-grid" id="grid"></div>
<script>
__KENDO__
var last = null;
setTimeout(function () {
  __kendo('ddlLOAD_STATION', 'kendoDropDownList', widget());
  __kendo('dpkFlightDate_Start', 'kendoDatePicker', widget());
  __kendo('dpkFlightDate_End', 'kendoDatePicker', widget());
  __kendo('grid', 'kendoGrid', grid);
}, 250);
setTimeout(function () {
  document.getElementById('btnSearch').addEventListener('click', function () {
    document.getElementById('dlg').style.display = 'block';
  });
  document.querySelector('.btn-confirm').addEventListener('click', function () {
    document.getElementById('dlg').style.display = 'none';
    last = { from: ymd(jQuery('#dpkFlightDate_Start').data('kendoDatePicker').value()),
             to: ymd(jQuery('#dpkFlightDate_End').data('kendoDatePicker').value()) };
    loadRows('__BASE__/api/sales?from=' + last.from + '&to=' + last.to);
  });
  document.getElementById('btnExport').addEventListener('click', function () {
    if (!rows.length) return;
    window.location = '__BASE__/SMSW0409/Export?from=' + last.from + '&to=' + last.to;
  });
}, 400);
</script>
</body></html>"""


def _page(template: str, **extra) -> str:
    html = template.replace("__KENDO__", KENDO_STUB).replace("__BASE__", BASE)
    html = html.replace("<body>", "<body>" + REPAINT, 1)
    for key, value in extra.items():
        html = html.replace(f"__{key}__", value)
    return html


def loading_workbook(day: str, station: str | None = None) -> bytes:
    """巢狀匯出：每張裝載表一列主資料＋小標題列＋車櫃明細，沒有站別欄。

    station 給了就只含那一站（真站 2026-11-18 之後的行為）；None 是兩站混在
    一起（之前的行為）。
    """
    ids = loading_ids(day)
    station_of = {i: st for st, lst in ids.items() for i in lst if station in (None, st)}
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    header = ["航班起飛日期", "航班編號", "裝載表編號", "裝載版本",
              "POS下載時間", "POS上傳時間", "POS是否下載", "狀態"]
    ws.append(header)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DDEBF7")
    for letter in "ABCDEFGH":
        ws.column_dimensions[letter].width = 20
    datec = day.replace("-", "")
    # 照編號排，兩站的區塊會交錯（TPE 的 1xxx、KHH 的 2xxx 依數字排其實不交錯，
    # 所以把 KHH 的插到中間，確保切分要處理「不連續的區塊」）
    order = sorted(station_of)
    khh = [i for i in order if station_of[i] == "KHH"]
    tpe = [i for i in order if station_of[i] == "TPE"]
    mixed = tpe[:1] + khh[:1] + tpe[1:] + khh[1:]
    for n, dfr in enumerate(mixed):
        ws.append([datec, f"IT{700 + n}", dfr, "BOB", f"{datec} 12:{n:02d}", None,
                   "已下載未上傳", "有效"])
        ws.append(["車櫃號碼", "抽屜代號", "商品料號", "數量"])
        cart = "523" if station_of[dfr] == "TPE" else "524A"
        for k in range(3):
            ws.append([cart, f"G0{k + 1}", f"B{n:02d}{k:02d}", k + 1])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def sales_workbook(date_from: str, date_to: str) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "銷售詳情報表"
    ws.append(["Date", "FlightNo", "From", "To", "SKU no", "SKU title", "TWD"])
    for row in sales_rows(date_from, date_to):
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def create_app() -> Flask:
    app = Flask(__name__)
    lock = threading.Lock()
    # 測試程式用來確認「到底打了幾次」的計數器，以及模擬登入過期的開關
    stats = {"login_posts": 0, "loading_queries": [], "sales_queries": 0, "exports": 0}
    # export_all：匯出不看站別、一次給兩站（真站 2026-11-18 以前的行為）
    state = {"expired": False, "login_delay": 0.0, "no_export": False, "export_all": False}

    def authed() -> bool:
        return request.cookies.get("fake_isms_auth") == "1" and not state["expired"]

    def xlsx(content: bytes, name: str):
        return send_file(
            io.BytesIO(content), as_attachment=True, download_name=name,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.route(BASE + "/")
    def login_page():
        if state["login_delay"]:
            import time
            time.sleep(state["login_delay"])
        if authed():
            return redirect(BASE + "/Home/Index")
        return _page(LOGIN_PAGE, ERROR="", CODES=str(CODES))

    @app.route(BASE + "/Account/Login", methods=["POST"])
    def do_login():
        with lock:
            stats["login_posts"] += 1
        user, pw = request.form.get("EMPLOYEE_NO", ""), request.form.get("PW", "")
        if USERS.get(user) == pw:
            state["expired"] = False
            resp = make_response(redirect(BASE + "/Home/Index"))
            resp.set_cookie("fake_isms_auth", "1")   # session cookie，跟真站一樣
            return resp
        return _page(LOGIN_PAGE, ERROR="帳號或密碼錯誤", CODES=str(CODES))

    @app.route(BASE + "/Home/Index")
    def home():
        if not authed():
            return redirect(BASE + "/")
        return f'<!doctype html><meta charset="utf-8"><nav><a href="{BASE}/SMSW0501/Index">裝載表狀態查詢</a></nav>'

    @app.route(BASE + "/SMSW0501/Index")
    def loading_page():
        if not authed():
            return redirect(BASE + "/")
        return _page(LOADING_PAGE)

    @app.route(BASE + "/SMSW0409/Index")
    def sales_page():
        if not authed():
            return redirect(BASE + "/")
        return _page(SALES_PAGE)

    @app.route(BASE + "/api/loading")
    def api_loading():
        station, day = request.args.get("station", ""), request.args.get("date", "")
        with lock:
            stats["loading_queries"].append({
                "station": station, "date": day,
                "pos": request.args.get("pos"), "status": request.args.get("status"),
            })
        return jsonify({"rows": [{"DFR_ID": i} for i in loading_ids(day).get(station, [])]})

    @app.route(BASE + "/api/sales")
    def api_sales():
        with lock:
            stats["sales_queries"] += 1
        rows = sales_rows(request.args.get("from", ""), request.args.get("to", ""))
        return jsonify({"rows": [{"n": i} for i in range(len(rows))]})

    @app.route(BASE + "/SMSW0501/Export")
    def export_loading():
        with lock:
            stats["exports"] += 1
        if state["no_export"]:
            return "", 204       # 按了匯出但什麼都沒下載下來
        station = None if state["export_all"] else request.args.get("station")
        return xlsx(loading_workbook(request.args.get("date", ""), station), "裝載表狀態查詢.xlsx")

    @app.route(BASE + "/SMSW0409/Export")
    def export_sales():
        with lock:
            stats["exports"] += 1
        return xlsx(
            sales_workbook(request.args.get("from", ""), request.args.get("to", "")),
            "銷售詳情報表.xlsx",
        )

    # ---- 以下是給測試程式用的後門，真站沒有 ----

    @app.route("/__stats")
    def get_stats():
        with lock:
            return jsonify(stats)

    @app.route("/__reset", methods=["POST"])
    def reset_stats():
        with lock:
            stats.update(login_posts=0, loading_queries=[], sales_queries=0, exports=0)
        state.update(expired=False, login_delay=0.0, no_export=False, export_all=False)
        return jsonify({"ok": True})

    @app.route("/__export_all", methods=["POST"])
    def export_all():
        state["export_all"] = True   # 之後匯出不看站別
        return jsonify({"ok": True})

    @app.route("/__no_export", methods=["POST"])
    def no_export():
        state["no_export"] = True   # 之後按匯出都不會有檔案下來
        return jsonify({"ok": True})

    @app.route("/__expire", methods=["POST"])
    def expire():
        state["expired"] = True   # 之後每個需要登入的頁面都會被導回登入頁
        return jsonify({"ok": True})

    @app.route("/__slow_login", methods=["POST"])
    def slow_login():
        state["login_delay"] = float(request.args.get("seconds", "3"))
        return jsonify({"ok": True})

    return app


def serve_in_thread(port: int):
    """在背景執行緒把假站台開起來，回傳 server 物件（.shutdown() 可關）。"""
    from werkzeug.serving import make_server

    server = make_server("127.0.0.1", port, create_app(), threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    import sys

    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18200
    print(f"fake ISMS on http://127.0.0.1:{port}{BASE}/  （帳號 {USER}／密碼 {PASSWORD}）")
    create_app().run(host="127.0.0.1", port=port, threaded=True)
