# -*- coding: utf-8 -*-

import csv
import json
import math
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

BASE = "https://online.skm.com.tw"
OUTPUT_CSV = "smk_新光三越.csv"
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


def fetch_page(session: requests.Session, classify_url: str, page: int) -> str:
    sep = "&" if "?" in classify_url else "?"
    url = f"{classify_url}{sep}page={page}"
    resp = session.get(url, timeout=TIMEOUT, headers=HEADERS)
    resp.raise_for_status()
    return resp.text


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


def scrape_classify(session: requests.Session, classify_url: str) -> list[dict]:
    """抓單一分類所有頁的商品。"""
    print(f"[+] 分類 {classify_url}")

    html = fetch_page(session, classify_url, 1)
    total = parse_int(RE_TOTAL_RCNT, html)
    per_page = parse_int(RE_PAGE_RCNT, html, default=48)
    category = parse_main_title(html) or "未知"

    if total == 0:
        print(f"    分類無商品")
        return []

    n_pages = math.ceil(total / per_page) if per_page > 0 else 1
    print(f"    分類={category}  總共 {total} 件  每頁 {per_page} 件  共 {n_pages} 頁")

    rows = [product_to_row(p, category) for p in parse_product_list(html)]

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
                    print(f"    ! page={page_no} 失敗：{e}")
                    continue
                rows.extend(
                    product_to_row(p, category) for p in parse_product_list(html_p)
                )

    print(f"    -> 抓到 {len(rows)} 件")
    return rows


def main():
    with requests.Session() as session:
        session.headers.update(HEADERS)
        all_rows = []
        for url in LINKS:
            try:
                all_rows.extend(scrape_classify(session, url))
            except Exception as e:
                print(f"[!] {url} 失敗：{e}", file=sys.stderr)

    # 去重（同分類間有可能商品互相重複，但同一品項在不同 main category 出現算合理）
    # 這裡比照原版不做去重，需要的話可以加：
    # seen = set(); all_rows = [r for r in all_rows if (k:=(r["url"], r["category"])) not in seen and not seen.add(k)]

    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f, fieldnames=["name", "price", "url", "category", "brand"]
        )
        writer.writeheader()
        writer.writerows(all_rows)

    print(f"\n完成！共 {len(all_rows)} 筆，已寫入 {OUTPUT_CSV}")


if __name__ == "__main__":
    main()
