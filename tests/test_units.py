# -*- coding: utf-8 -*-
"""不需要瀏覽器、不需要網路的單元測試。

    .venv\\Scripts\\python.exe -m unittest discover -s tests -v

涵蓋：三個比對／彙整工具（合成資料）、同業比價的背景工作（假爬蟲）、四個站
「被對方擋下」的判斷（假的 HTTP 回應）、暫存資料夾的清理、session 的狀態切換、
以及幾條路由。整條虎航流程（要真的 Chrome）在 tests/e2e_isms.py。
"""

import io
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SECRET_KEY", "unit-test-secret")

from openpyxl import Workbook, load_workbook  # noqa: E402

import market  # noqa: E402
from compare import com_tool, kz_tool, tiger_tool  # noqa: E402
from market import base as market_base  # noqa: E402
from market import eva, everrich, jobs, skm, starlux  # noqa: E402
from scraper import browser  # noqa: E402
from scraper.session_manager import Session, SessionManager, State  # noqa: E402


def xlsx(sheets: dict[str, list[list]]) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def sheet_rows(content: bytes, title: str) -> list[tuple]:
    ws = load_workbook(io.BytesIO(content))[title]
    return [tuple(r) for r in ws.iter_rows(values_only=True)]


# ---------- 比對工具 ----------


def tiger_inputs() -> tuple[bytes, bytes]:
    erp = [
        ["庫存明細表"], ["製表日期：2026/07/31"], [],
        ["品號", "品名", "庫別", "庫存數量"],
        ["01-AA00-00039A", "泡麵", "華膳-IT", 7], [None, None, "小計:", 7],
        ["08-NM00-00079A", "香水", "華膳-IT", 3], [None, None, "高廚-IT", 2], [None, None, "小計:", 5],
        ["02-MT00-10356A", "模型機", "華膳-IT", 386], [None, None, "小計:", 386],
        ["02-MT00-10356B", "模型機", "華膳-IT", 281], [None, None, "小計:", 281],
        ["02-MT00-20000B", "贈品-提袋", "華膳-IT", 99], [None, None, "小計:", 99],
        ["05-CI00-C0002", "耳機", "華膳-IT", 10], [None, None, "小計:", 10],
        ["09-XX00-F0042", "雜項", "華膳-IT", 1], [None, None, "小計:", 1],
        ["類別: 合計:", None, None, 791],
    ]
    tiger = [
        ["物料代碼", "品名", "期末量"],
        [39, "泡麵", 7],            # 被 Excel 存成數字，前導 0 掉了
        ["00079", "香水", 5],
        ["10356", "模型機", 666],
        ["C0002", "耳機", 12],
        ["99999", "只有虎航有", 1],
    ]
    return xlsx({"Sheet1": erp}), xlsx({"Sheet1": tiger})


class TigerToolTest(unittest.TestCase):
    def test_compare(self):
        content, rows = tiger_tool.compare(*tiger_inputs())
        self.assertEqual(rows, 4)
        self.assertEqual(sheet_rows(content, "比對結果"), [
            ("品號", "品名", "ERP庫存", "虎航庫存", tiger_tool.DIFF_COLUMN),
            ("00039", "泡麵", 7, 7, 0),          # 數字 39 補回五碼才對得上
            ("00079", "香水", 5, 5, 0),          # 取小計列，不是第一列庫別
            ("10356", "模型機", 667, 666, 1),    # A、B 兩批次相加
            ("C0002", "耳機", 10, 12, -2),
        ])
        erp_codes = [r[1] for r in sheet_rows(content, "ERP庫存")[1:]]
        self.assertNotIn("02-MT00-20000B", erp_codes)   # 贈品略過
        self.assertNotIn("09-XX00-F0042", erp_codes)    # 雜項不在範圍

    def test_negative_diff_is_red(self):
        content, _ = tiger_tool.compare(*tiger_inputs())
        ws = load_workbook(io.BytesIO(content))["比對結果"]
        self.assertEqual(ws["E5"].value, -2)
        self.assertEqual(ws["E5"].font.color.rgb, "FFFF0000")
        self.assertNotEqual(getattr(ws["E4"].font.color, "rgb", None), "FFFF0000")

    def test_missing_subtotal_is_an_error(self):
        erp = xlsx({"S": [["品號", "品名", "庫別", "庫存數量"], ["01-AA00-00039A", "泡麵", "華膳-IT", 7]]})
        with self.assertRaises(tiger_tool.TigerInputError):
            tiger_tool.compare(erp, tiger_inputs()[1])

    def test_swapped_files_are_explained(self):
        erp, tiger = tiger_inputs()
        with self.assertRaises(tiger_tool.TigerInputError) as ctx:
            tiger_tool.compare(tiger, erp)
        self.assertIn("找不到", str(ctx.exception))


def kz_file(code: str, rows: int) -> bytes:
    # 12 個要留的欄位中間夾著要丟掉的欄位
    header = ["SITA_CODE", "PART_NO", "PRE_QTY", "UNIT_PRICE", "RC_QTY", "AL_IN_QTY", "AL_OUT_QTY",
              "AMOUNT", "CS_QTY", "TR_QTY", "END_STO_QTY", "END_FLO_QTY", "END_TTL_QTY", "CTRL", "ENG_NAME"]
    data = [header]
    for i in range(rows):
        data.append([code, f"P{i:03d}", 3.0, 99.5, i, 0, 0, 1234.5, 0, 0, i, 0, i, "x", f"item {i} "])
    data.append([None, None, None, None, None, None, None, None, None, None, None, None, None, None, "雜訊"])
    return xlsx({"Sheet1": data})


class KzToolTest(unittest.TestCase):
    def files(self):
        # 檔名亂取、順序打亂：是哪個倉要看內容
        codes = ["RMQKNCI", "TPEKSCI", "KHHKNCI", "TSAKNCI", "TPEKNCP"]
        return [(f"檔{i}.xlsx", kz_file(c, i + 1)) for i, c in enumerate(codes)]

    def test_merge(self):
        content, total = kz_tool.merge(self.files())
        wb = load_workbook(io.BytesIO(content))
        self.assertEqual(tuple(wb.sheetnames), kz_tool.WAREHOUSES)
        self.assertEqual(total, 1 + 2 + 3 + 4 + 5)
        rows = sheet_rows(content, "TPEKSCI")
        self.assertEqual(rows[0], kz_tool.KEEP_COLUMNS)
        self.assertEqual(len(rows), 1 + 2)                 # 尾端只有別欄有值的雜訊列不進來
        self.assertEqual(rows[1][:3], ("TPEKSCI", "P000", 3))
        self.assertIsInstance(rows[1][2], int)             # 3.0 寫回 3
        self.assertEqual(rows[1][-1], "item 0 ")           # 文字不清空白

    def test_missing_and_duplicate(self):
        files = self.files()
        with self.assertRaises(kz_tool.KzInputError) as ctx:
            kz_tool.merge(files[:4])
        self.assertIn("TPEKNCP", str(ctx.exception))
        with self.assertRaises(kz_tool.KzInputError) as ctx:
            kz_tool.merge(files + [("再一次.xlsx", kz_file("TPEKSCI", 1))])
        self.assertIn("兩次", str(ctx.exception))


class ComToolTest(unittest.TestCase):
    def inputs(self):
        erp = xlsx({"S": [
            ["ERP 庫存表"], [], [],
            ["品號", "庫別", "庫別名稱", "庫存數量"],
            ["01-AA-12345A", "W1", "華膳-CI", 10],
            ["01-AA-12345A", "W2", "CI-松山", 4],
            ["01-AA-67890", "W1", "華膳-CI", 2],
            ["小計", None, None, 16],
        ]})
        mapping = xlsx({"細項": [
            ["TTB code", "CI code"],
            ["12345", "XG0001"],
            ["\n67890", "XG0002"],          # 實際發生過：code 前面黏了換行
        ]})
        kz = xlsx({"總表": [
            ["華航庫存總表"],
            ["CI Code", "TPEKSCI", "TPEKNCP", "TSAKNCI", "KHHKNCI", "RMQKNCI"],
            ["XG0001", 4, 5, 4, 0, 0],
            ["XG0002", 2, 0, 0, 0, 0],
            ["XG0003", 1, 0, 0, 0, 0],      # 只有華航有
        ]})
        return erp, mapping, kz

    def test_compare(self):
        content, rows = com_tool.compare(*self.inputs())
        self.assertEqual(rows, 3)
        result = sheet_rows(content, "比對結果")
        self.assertEqual(result[0][:4], ("CI Code", "華膳-CI", "台北KZ", "差異台北"))
        by_code = {r[0]: r for r in result[1:]}
        self.assertEqual(by_code["XG0001"][1:7], (10, 9, 1, 4, 4, 0))   # 台北＝兩個倉相加
        self.assertEqual(by_code["XG0002"][1:4], (2, 2, 0))             # 換行清掉才對得上
        self.assertEqual(by_code["XG0003"][1:4], (0, 1, -1))            # 單邊有的也要列出來

    def test_missing_column_message(self):
        erp, mapping, kz = self.inputs()
        bad = xlsx({"S": [[], [], [], ["品號", "庫別"], ["01-AA-1A", "W1"]]})
        with self.assertRaises(com_tool.ComInputError) as ctx:
            com_tool.compare(bad, mapping, kz)
        self.assertIn("庫存數量", str(ctx.exception))


# ---------- 同業比價 ----------


def fake_source(key: str, label: str, crawl) -> market.Source:
    return market.Source(key=key, label=label, stem=label, note="", columns=("name", "price"),
                         numeric=("price",), crawl=crawl)


class MarketJobsTest(unittest.TestCase):
    def run_job(self, sources: dict, keys=None, stop_after=None) -> jobs.MarketJob:
        with mock.patch.dict(jobs.SOURCES, sources, clear=True):
            manager = jobs.MarketJobManager(max_jobs=1)
            job = manager.create(keys or list(sources))
            if stop_after is not None:
                time.sleep(stop_after)
                manager.stop(job.jid)
            deadline = time.time() + 10
            while job.state == "running" and time.time() < deadline:
                time.sleep(0.02)
            job.snapshot()        # 快照要在 SOURCES 還是假的時候取
            return job

    def test_sources_run_in_parallel(self):
        running, peak = [0], [0]
        lock = threading.Lock()

        def crawl(rep):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            rep.set_total(1)
            rep.log("　　明細行")
            time.sleep(0.3)
            with lock:
                running[0] -= 1
            rep.step(1)
            return [{"name": "x", "price": "100"}]

        sources = {k: fake_source(k, f"站{k}", crawl) for k in ("a", "b", "c")}
        t0 = time.time()
        job = self.run_job(sources)
        self.assertEqual(job.state, "done")
        self.assertEqual(peak[0], 3)                       # 三個同時在跑
        self.assertLess(time.time() - t0, 0.8)             # 不是 0.3 x 3
        self.assertEqual(len(job.files), 3)
        self.assertTrue(job.zip_bytes)                     # 兩個以上才打包
        self.assertTrue(any(line.startswith("站a｜明細行") for line in job.logs))  # 交錯的明細行標了站名

    def test_single_source_no_zip_and_numeric_price(self):
        job = self.run_job({"a": fake_source("a", "站a", lambda rep: [{"name": "x", "price": "1000"},
                                                                    {"name": "y", "price": ""}])})
        self.assertEqual(job.state, "done")
        self.assertFalse(job.zip_bytes)
        rows = sheet_rows(next(iter(job.files.values())), "站a")
        self.assertEqual(rows[1], ("x", 1000))             # 價格寫成真正的數值
        self.assertIn(rows[2][1], ("", None))              # 沒有價格不補 0

    def test_failures(self):
        def boom(rep):
            raise market_base.SourceError("版型改了")

        job = self.run_job({
            "ok": fake_source("ok", "好站", lambda rep: [{"name": "x", "price": "1"}]),
            "empty": fake_source("empty", "空站", lambda rep: []),
            "bad": fake_source("bad", "壞站", boom),
        })
        self.assertEqual(job.state, "done")
        self.assertEqual({k: s.state for k, s in job.sources.items()},
                         {"ok": "done", "empty": "error", "bad": "error"})
        self.assertEqual(job.sources["bad"].error, "版型改了")      # 給人看的訊息不加型別名稱
        self.assertEqual(len(job.files), 1)                          # 抓到 0 筆不產生空檔

    def test_incomplete_source_is_flagged_not_hidden(self):
        def partial(rep):
            rep.warn("有品牌被對方擋下（HTTP 429）沒抓到，資料不完整")
            return [{"name": "x", "price": "1"}]

        job = self.run_job({"p": fake_source("p", "半站", partial)})
        snap = job.sources["p"]
        self.assertEqual(snap.state, "done")               # 檔案照樣交出去
        self.assertIn("資料不完整", snap.warning)          # 但畫面上要看得到它是殘缺的
        self.assertEqual(len(job.files), 1)
        self.assertTrue(any("半站 的資料不完整" in line for line in job.logs))

    def test_all_fail_and_stop(self):
        job = self.run_job({"empty": fake_source("empty", "空站", lambda rep: [])})
        self.assertEqual(job.state, "error")

        def slow(rep):
            while not rep.should_stop():
                time.sleep(0.02)
            return []

        job = self.run_job({"s": fake_source("s", "慢站", slow)}, stop_after=0.1)
        self.assertEqual(job.state, "stopped")

    def test_one_job_at_a_time(self):
        gate = threading.Event()
        sources = {"a": fake_source("a", "站a", lambda rep: (gate.wait(5), [{"name": "x", "price": "1"}])[1])}
        with mock.patch.dict(jobs.SOURCES, sources, clear=True):
            manager = jobs.MarketJobManager(max_jobs=1)
            manager.create(["a"])
            with self.assertRaises(RuntimeError):
                manager.create(["a"])
            gate.set()


class FakeReporter:
    def __init__(self):
        self.lines = []
        self.warnings = []

    def log(self, message):
        self.lines.append(message)

    def warn(self, message):
        self.warnings.append(message)

    def set_total(self, n):
        pass

    def step(self, rows_added=0):
        pass

    def add_rows(self, n):
        pass

    def should_stop(self):
        return False


class FakeResponse:
    def __init__(self, status=200, text=""):
        self.status_code, self.text = status, text
        self.ok = status < 400

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"{self.status_code} error", response=self)


EVERRICH_PAGE = """<div class="return-category">所有保養商品</div>
<a class="product-info__link" href="/p/1"><span class="brand">B</span><span class="h5 name">N</span>
<span class="price category">NT$ 1,200</span></a>"""


class BlockedTest(unittest.TestCase):
    """四個站被擋時都要講「被擋」，而不是「版型可能已改版」。"""

    def test_everrich_blocked_from_the_start(self):
        with mock.patch("requests.Session.get", return_value=FakeResponse(403)):
            with self.assertRaises(market_base.BlockedError) as ctx:
                everrich.crawl(FakeReporter())
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("擋下了這台伺服器", str(ctx.exception))
        self.assertIn("market.local everrich", str(ctx.exception))

    def test_everrich_blocked_midway_keeps_what_it_got(self):
        calls = []

        def get(self, url, **kw):
            calls.append(url)
            if len(calls) == 1:
                return FakeResponse(200, EVERRICH_PAGE)
            return FakeResponse(429)

        rep = FakeReporter()
        with mock.patch("requests.Session.get", get):
            rows = everrich.crawl(rep)
        self.assertEqual(rows, [{"name": "N", "price": "1200", "url": "/p/1", "category": "保養", "brand": "B"}])
        self.assertEqual(len(calls), 2)                    # 被擋就停手，不再打其餘七個分類
        self.assertTrue(any("被擋下（HTTP 429）" in line for line in rep.lines))
        self.assertEqual(len(rep.warnings), 1)             # 檔案交得出去，但要標成不完整
        self.assertIn("資料不完整", rep.warnings[0])

    def test_everrich_normal_end_of_category(self):
        pages = iter([FakeResponse(200, EVERRICH_PAGE), FakeResponse(200, "<html></html>")] * len(everrich.URLS))
        with mock.patch("requests.Session.get", lambda self, url, **kw: next(pages)):
            rows = everrich.crawl(FakeReporter())
        self.assertEqual(len(rows), len(everrich.URLS))

    def test_eva_blocked(self):
        err = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
        with mock.patch.object(eva, "urlopen", side_effect=err):
            with self.assertRaises(market_base.BlockedError):
                eva.crawl(FakeReporter())

    def test_eva_other_http_error_is_not_blocked(self):
        err = urllib.error.HTTPError("u", 500, "Server Error", {}, None)
        with mock.patch.object(eva, "urlopen", side_effect=err):
            with self.assertRaises(market_base.SourceError) as ctx:
                eva.crawl(FakeReporter())
        self.assertNotIsInstance(ctx.exception, market_base.BlockedError)

    def eva_urlopen(self, blocked_ids):
        """假的長榮 API：六個品牌，blocked_ids 裡的回 429，其餘各一件商品。"""
        import json as _json

        brands = {str(i): {"id": str(i), "name": f"牌{i}", "brandSite": None} for i in range(1, 7)}
        menu = {"landingPageCategories": [{"allBrandDic": {"A": {"byID": brands}, "allLetters": []}}]}
        calls = []

        class Resp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return _json.dumps(self.payload).encode("utf-8")

        def urlopen(req, timeout=None):
            url = req.full_url
            calls.append(url)
            if "main-menu" in url:
                return Resp(menu)
            brand_id = url.split("/api/brand/")[1].split("?")[0]
            if brand_id in blocked_ids:
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
            return Resp({"productFronts": [{"viewProduct": {"prod_Id": brand_id, "prod_Tc_Nm": f"品{brand_id}",
                                                            "price_Twd": 100}}]})

        return urlopen, calls

    def test_eva_single_blocked_brand_is_skipped_and_flagged(self):
        urlopen, calls = self.eva_urlopen({"3"})
        rep = FakeReporter()
        with mock.patch.object(eva, "urlopen", urlopen), mock.patch.object(eva, "DELAY_SEC", 0):
            rows = eva.crawl(rep)
        self.assertEqual(sorted(r["name"] for r in rows), ["品1", "品2", "品4", "品5", "品6"])  # 只少被擋的那一個
        self.assertEqual(len(calls), 7)                    # 清單 1 次＋六個品牌都有問
        self.assertTrue(any("資料不完整" in w for w in rep.warnings))

    def test_eva_stops_after_consecutive_blocks(self):
        urlopen, calls = self.eva_urlopen({"2", "3", "4", "5", "6"})
        rep = FakeReporter()
        with mock.patch.object(eva, "urlopen", urlopen), mock.patch.object(eva, "DELAY_SEC", 0):
            rows = eva.crawl(rep)
        self.assertEqual([r["name"] for r in rows], ["品1"])
        self.assertEqual(len(calls), 1 + 1 + market_base.BLOCK_STREAK_LIMIT)   # 連續三個被擋就收手
        self.assertTrue(rep.warnings)

    def test_starlux_blocked(self):
        with mock.patch("requests.Session.get", return_value=FakeResponse(403)), \
                mock.patch("requests.Session.post", return_value=FakeResponse(403)):
            with self.assertRaises(market_base.BlockedError):
                starlux.crawl(FakeReporter())

    def test_skm_blocked(self):
        with mock.patch("requests.Session.get", return_value=FakeResponse(403)):
            with self.assertRaises(market_base.BlockedError):
                skm.crawl(FakeReporter())


# ---------- 暫存資料夾 ----------


class RuntimeDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ttb_unit_"))
        patcher = mock.patch.object(browser, "RUNTIME_BASE", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: browser.rmtree_retry(self.tmp, attempts=2))
        kill = mock.patch.object(browser, "kill_processes_matching", return_value=0)
        self.kill = kill.start()
        self.addCleanup(kill.stop)

    def make_run(self, name: str, locked: bool, with_lock_file: bool = True):
        d = self.tmp / name
        (d / "s-abc").mkdir(parents=True)
        held = None
        if with_lock_file:
            (d / "owner.lock").touch()
            if locked:
                held = browser._try_lock(d / "owner.lock")
                self.assertIsNotNone(held)
                self.addCleanup(held.close)
        return d

    def test_sweep_removes_only_ownerless_dirs(self):
        alive = self.make_run("run-111-aaaaaaaa", locked=True)
        dead = self.make_run("run-222-bbbbbbbb", locked=False)
        fresh = self.make_run("run-333-cccccccc", locked=False, with_lock_file=False)
        self.assertEqual(browser.sweep_stale_runs(), 1)
        self.assertTrue(alive.exists())      # 主人還握著鎖：不碰
        self.assertFalse(dead.exists())      # 鎖放掉了：收掉
        self.assertTrue(fresh.exists())      # 剛建好還沒上鎖：先不碰
        self.kill.assert_called_once_with("run-222-bbbbbbbb")

    def test_lock_is_exclusive(self):
        d = self.make_run("run-444-dddddddd", locked=True)
        self.assertIsNone(browser._try_lock(d / "owner.lock"))

    def test_short_token_never_kills(self):
        self.kill.stop()
        try:
            with mock.patch.object(browser, "find_processes") as find:
                self.assertEqual(browser.kill_processes_matching("s-"), 0)
                find.assert_not_called()
        finally:
            self.kill.start()


# ---------- session ----------


class SessionTest(unittest.TestCase):
    def test_transition_is_atomic(self):
        sess = Session(sid="x", state=State.NEED_CAPTCHA)
        wins = []

        def attempt():
            if sess.transition({State.NEED_CAPTCHA}, State.VERIFYING):
                wins.append(1)

        threads = [threading.Thread(target=attempt) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(wins), 1)       # 連點再多下也只有一個過得了
        self.assertIs(sess.state, State.VERIFYING)

    def test_no_transition_after_destroy(self):
        sess = Session(sid="x", state=State.DONE)
        sess._stop = True
        self.assertFalse(sess.transition({State.DONE}, State.RUNNING))

    def test_capacity_and_eviction(self):
        tmp = Path(tempfile.mkdtemp(prefix="ttb_unit_"))
        self.addCleanup(lambda: browser.rmtree_retry(tmp, attempts=2))
        dirs = iter(tmp / f"s{i}" for i in range(10))

        def make_dir(tag):
            d = next(dirs)
            d.mkdir()
            return d

        with mock.patch.object(browser, "create_session_dir", make_dir):
            manager = SessionManager(max_sessions=2, idle_timeout=900)
            a, b = manager.create(), manager.create()
            a.state = b.state = State.DONE
            with self.assertRaises(RuntimeError):      # 兩個都剛用過：不讓位
                manager.create()
            a.last_seen -= 1000
            b.state = State.RUNNING
            b.last_seen -= 2000                        # 正在跑的再久也不會被踢
            c = manager.create()
            self.assertIsNone(manager.get(a.sid))
            self.assertIsNotNone(manager.get(b.sid))
            self.assertIsNotNone(manager.get(c.sid))
            manager.shutdown(timeout=5)
            self.assertEqual(manager.count(), 0)


# ---------- service.py 的判斷 ----------


class ServiceTest(unittest.TestCase):
    """只測「怎麼認」的那幾個純判斷，全部用假資料，不會真的去動任何行程。"""

    @classmethod
    def setUpClass(cls):
        import service

        cls.service = service

    def test_tunnel_is_matched_by_exact_port(self):
        procs = {
            1: r".\cloudflared.exe  tunnel --url http://localhost:8080",
            2: r"cloudflared.exe tunnel --url http://localhost:80 --metrics 127.0.0.1:20250",
            3: r"cloudflared.exe tunnel --url http://localhost:18180 --metrics 127.0.0.1:20251",
        }
        with mock.patch.object(browser, "process_command_lines", return_value=procs):
            for port, expected in ((8080, [1]), (80, [2]), (18180, [3]), (808, []), (1818, [])):
                with mock.patch.object(self.service, "PORT", port):
                    self.assertEqual(self.service._tunnel_pids(), expected, port)

    def test_no_tunnel_for_this_port_means_no_url(self):
        # 別的埠的通道在跑、metrics 也問得到網址，但那不是我們的
        with mock.patch.object(self.service, "_tunnel_state", return_value=None), \
                mock.patch.object(self.service, "_tunnel_pids", return_value=[]), \
                mock.patch.object(self.service, "_probe_metrics", return_value="https://someone-else.example"):
            self.assertIsNone(self.service.tunnel_url())
        with mock.patch.object(self.service, "_tunnel_state", return_value=None), \
                mock.patch.object(self.service, "_tunnel_pids", return_value=[7]), \
                mock.patch.object(self.service, "_probe_metrics", return_value="https://ours.example"):
            self.assertEqual(self.service.tunnel_url(), "https://ours.example")

    def test_health_only_accepts_this_app(self):
        for payload, ours in (
            ({"ok": True, "active_sessions": 0}, True),            # 舊版的回應也認得
            ({"ok": True, "active_sessions": 1, "version": "abc1234"}, True),
            ({"status": "ok"}, False),                             # 別的程式的 healthz
            ({"ok": False, "active_sessions": 0}, False),
            (["ok"], False),
            (None, False),
        ):
            with mock.patch.object(self.service, "_get_json", return_value=payload):
                self.assertEqual(self.service.health() is not None, ours, payload)

    def test_netstat_parsing(self):
        out = (
            "  TCP    0.0.0.0:8080           0.0.0.0:0              LISTENING       27148\n"
            "  TCP    0.0.0.0:8080           0.0.0.0:0              LISTENING       6824\n"
            "  TCP    0.0.0.0:18080          0.0.0.0:0              LISTENING       999\n"
            "  TCP    127.0.0.1:8080         127.0.0.1:51000        ESTABLISHED     6824\n"
        )
        with mock.patch.object(self.service, "_run", return_value=out), \
                mock.patch.object(self.service, "IS_WINDOWS", True):
            self.assertEqual(self.service.listening_pids(8080), [27148, 6824])
            self.assertEqual(self.service.listening_pids(80), [])


# ---------- 路由 ----------


class RoutesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module

        cls.app = app_module
        cls.client = app_module.app.test_client()

    def test_pages_and_headers(self):
        for path in ("/", "/purchasing", "/market"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(r.headers["Cache-Control"], "no-store")
        health = self.client.get("/healthz").get_json()
        self.assertTrue(health["ok"])
        self.assertIn("version", health)

    def test_pages_without_session_go_home(self):
        for path in ("/wait", "/captcha", "/progress", "/again", "/files", "/debug", "/download"):
            r = self.client.get(path)
            self.assertEqual((r.status_code, r.headers["Location"]), (302, "/"), path)
        self.assertEqual(self.client.get("/api/status").status_code, 410)

    def test_error_pages(self):
        r = self.client.get("/沒有這一頁")
        self.assertEqual(r.status_code, 404)
        self.assertIn("找不到這個頁面", r.get_data(as_text=True))
        r = self.client.get("/沒有這一頁", headers={"Accept": "application/json"})
        self.assertEqual(r.get_json(), {"error": self.app.ERROR_MESSAGES[404]})

    def test_login_validation(self):
        r = self.client.post("/login", data={"username": "u", "password": "p", "job_type": "sales",
                                             "date_from": "2026-11-10", "date_to": "2026-11-01"},
                             follow_redirects=True)
        self.assertIn("起始日期不能晚於結束日期", r.get_data(as_text=True))
        r = self.client.post("/login", data={"username": "", "password": ""}, follow_redirects=True)
        self.assertIn("請填寫帳號與密碼", r.get_data(as_text=True))
        self.assertEqual(self.app.manager.count(), 0)      # 驗證沒過不會占名額、不會開瀏覽器

    def test_purchasing_tiger(self):
        erp, tiger = tiger_inputs()
        r = self.client.post("/purchasing/tiger", headers={"Accept": "application/json"},
                             data={"erp": (io.BytesIO(erp), "ERP.xlsx"), "tiger": (io.BytesIO(tiger), "t.xlsx")})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["X-Row-Count"], "4")
        self.assertEqual(len(sheet_rows(r.data, "比對結果")), 5)
        r = self.client.post("/purchasing/tiger", headers={"Accept": "application/json"},
                             data={"erp": (io.BytesIO(erp), "ERP.xlsx")})
        self.assertEqual(r.status_code, 400)
        self.assertIn("虎航海關報表", r.get_json()["error"])

    def test_purchasing_kz_filename_has_date(self):
        files = [(io.BytesIO(kz_file(c, 1)), f"{c}.xlsx") for c in kz_tool.WAREHOUSES]
        r = self.client.post("/purchasing/kz", headers={"Accept": "application/json"},
                             data={"files": files, "date": "2026-07-08"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("20260708.xlsx", r.headers["Content-Disposition"])

    def test_market_start_validation(self):
        self.assertEqual(self.client.post("/market/start", json={"sources": "skm"}).status_code, 400)
        self.assertEqual(self.client.post("/market/start", json={"sources": ["不存在"]}).status_code, 400)
        self.assertEqual(self.client.get("/market/status/nope").status_code, 410)


if __name__ == "__main__":
    unittest.main()
