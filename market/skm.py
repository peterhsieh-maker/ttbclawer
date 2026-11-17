# -*- coding: utf-8 -*-
"""新光三越 online.skm.com.tw。

改寫自 claw/claw_新光.py：print 換成進度回報、不寫 CSV 改成回傳資料、
加上中途停止的判斷。解析邏輯（內嵌 JS 變數那段）原封不動。

站方把商品塞在 HTML 裡的 `var product_list = [...]`，不是打 API，所以
一頁就是一次 GET。同一分類的第 2 頁以後彼此無關，併發抓。
"""

import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from .base import BLOCK_STATUSES, BlockedError, SourceError, http_status

BASE = "https://online.skm.com.tw"
MAX_WORKERS = 8          # 同時併發數
TIMEOUT = 30

LINKS = [
    "https://online.skm.com.tw/product_classify/1",
    "https://online.skm.com.tw/product_classify/149",
    "https://online.skm.com.tw/product_classify/18",
    "https://online.skm.com.tw/product_classify/188",
    "https://online.skm.com.tw/product_classify/74",
    "https://online.skm.com.tw/product_classify/222",
    "https://online.skm.com.tw/product_classify/93",
    "https://online.skm.com.tw/product_classify/236",
    "https://online.skm.com.tw/product_classify/104",
    "https://online.skm.com.tw/product_classify/237",
    "https://online.skm.com.tw/product_classify/124",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

# 拆 HTML 中內嵌的 JS 變數
RE_PRODUCT_LIST = re.compile(r"var\s+product_list\s*=\s*", re.DOTALL)
RE_TOTAL_RCNT = re.compile(r'page_total_rcnt\s*=\s*"(\d+)"')
RE_PAGE_RCNT = re.compile(r'page_rcnt\s*=\s*"(\d+)"')
# page_main_title 是 unicode escape (名品)，直接用 json 解碼
RE_MAIN_TITLE = re.compile(r'page_main_title\s*=\s*"((?:[^"\\]|\\.)*)"')


def parse_product_list(html: str) -> list[dict]:
    """從 HTML 取出內嵌的 `var product_list = [...]` 並回傳 list of dict。"""
    m = RE_PRODUCT_LIST.search(html)
    if not m:
        return []
    # JSONDecoder.raw_decode 會從 [ 開始消化到匹配的 ] 為止，不怕內容含 ] 字元
    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(html[m.end():])
    return obj if isinstance(obj, list) else []


def parse_int(pattern: re.Pattern, html: str, default: int = 0) -> int:
    m = pattern.search(html)
    return int(m.group(1)) if m else default


def parse_main_title(html: str) -> str:
    m = RE_MAIN_TITLE.search(html)
    if not m:
        return ""
    # JS string 的 \uXXXX 可以直接用 json 解碼
    return json.loads(f'"{m.group(1)}"')


def fetch_page(session: requests.Session, classify_url: str, page: int,
               retry: int = 3) -> str:
    """抓一頁，連線問題與 5xx 會重試。

    被擋下（403 那類）刻意不重試：對方是照來源 IP 擋的，再打幾次不會變成
    200，只是讓使用者多等、也多惹對方一次。
    """
    sep = "&" if "?" in classify_url else "?"
    url = f"{classify_url}{sep}page={page}"
    for attempt in range(retry):
        try:
            resp = session.get(url, timeout=TIMEOUT, headers=HEADERS)
            resp.raise_for_status()
            return resp.text
        except requests.HTTPError as e:
            if http_status(e) in BLOCK_STATUSES or attempt == retry - 1:
                raise
        except requests.RequestException:
            if attempt == retry - 1:
                raise
        time.sleep(1.5 * (attempt + 1))


def product_to_row(p: dict, category: str) -> dict:
    brand = (p.get("brandName") or "").strip() or "無品牌"
    name = (p.get("productName") or "").strip()
    # 價格優先用折扣價，沒有就用原價
    raw_price = p.get("discounted_price") or p.get("price") or ""
    price = re.sub(r"[^\d]", "", str(raw_price))
    product_code = p.get("product_code") or ""
    url = f"{BASE}/product/{product_code}" if product_code else ""
    return {
        "name": name,
        "price": price,
        "url": url,
        "category": category,
        "brand": brand,
    }


def scrape_classify(session: requests.Session, classify_url: str, rep) -> list[dict]:
    """抓單一分類所有頁的商品。"""
    html = fetch_page(session, classify_url, 1)
    total = parse_int(RE_TOTAL_RCNT, html)
    per_page = parse_int(RE_PAGE_RCNT, html, default=48)
    category = parse_main_title(html) or "未知"

    if total == 0:
        rep.log(f"　　{category or classify_url}：沒有商品")
        return []

    n_pages = math.ceil(total / per_page) if per_page > 0 else 1
    rows = [product_to_row(p, category) for p in parse_product_list(html)]
    rep.add_rows(len(rows))

    failed_pages = 0
    if n_pages > 1:
        # 第 2 ~ n 頁併發抓
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {
                pool.submit(fetch_page, session, classify_url, p): p
                for p in range(2, n_pages + 1)
            }
            for fut in as_completed(futures):
                page_no = futures[fut]
                try:
                    html_p = fut.result()
                except Exception as e:
                    failed_pages += 1
                    rep.log(f"　　! {category} 第 {page_no} 頁失敗：{e}")
                    continue
                more = [product_to_row(p, category) for p in parse_product_list(html_p)]
                rows.extend(more)
                rep.add_rows(len(more))

    if failed_pages:
        rep.warn(f"「{category}」有 {failed_pages} 頁沒抓到，資料不完整")
    rep.log(f"　　{category}：{len(rows)} 件（站方標示 {total} 件、共 {n_pages} 頁）")
    return rows


def crawl(rep) -> list[dict]:
    rep.set_total(len(LINKS))
    rep.log(f"新光三越：共 {len(LINKS)} 個分類")

    all_rows: list[dict] = []
    failed = 0
    blocked = None
    with requests.Session() as session:
        session.headers.update(HEADERS)
        for url in LINKS:
            if rep.should_stop():
                break
            try:
                got = scrape_classify(session, url, rep)
            except Exception as e:
                failed += 1
                got = []
                status = http_status(e)
                if status in BLOCK_STATUSES:
                    # 照 IP 擋的話 11 個分類會一路擋到底，剩下 10 次請求純屬白打
                    blocked = status
                    rep.log(f"　　被擋下（HTTP {status}），其餘分類不再嘗試")
                    break
                rep.log(f"　　! {url} 失敗：{type(e).__name__}: {e}")
            all_rows.extend(got)
            # rows 已經在 scrape_classify 裡逐頁加過了，這裡只推進分類進度
            rep.step()

    if blocked and not all_rows:
        raise BlockedError("新光三越", blocked, "skm")
    if failed == len(LINKS):
        # 全部分類都失敗、又不是被擋 —— 那就真的是站台結構變了
        raise SourceError("新光三越所有分類都抓取失敗，站台結構可能已改版")
    if blocked:
        rep.warn(f"抓到一半被對方擋下（HTTP {blocked}），後面的分類沒抓到，資料不完整")
    elif failed:
        rep.warn(f"有 {failed} 個分類抓取失敗，資料不完整")
    return all_rows
