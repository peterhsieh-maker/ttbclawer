# -*- coding: utf-8 -*-
"""昇恆昌 www.everrich.com。

改寫自 claw/claw_昇恆昌.py。原本整支腳本是模組層級直接跑的（import 就開爬），
在網站上不能這樣，改成 crawl() 函式；tqdm 換成進度回報、pandas 換成直接
回傳 list[dict]（只是為了寫 CSV 而繞道 DataFrame 沒有意義）。

解析邏輯照舊：每個分類逐頁翻，翻到「沒有結果」或抓不到商品區塊就換下一類。
"""

import re
import time

import requests
from bs4 import BeautifulSoup

from .base import BlockedError, SourceError, check_blocked

TIMEOUT = 20
MAX_PAGES = 60      # 安全上限，避免站方一直回同樣的頁時無限翻下去
SHOW_COUNT = 48     # 每頁幾件（網址參數）

URLS = [
    "https://www.everrich.com/tw/38-%E4%BF%9D%E9%A4%8A",
    "https://www.everrich.com/tw/12-%E5%BD%A9%E5%A6%9D",
    "https://www.everrich.com/tw/14-%E9%A6%99%E6%B0%9B",
    "https://www.everrich.com/tw/1306-%E5%A5%B3%E4%BB%95",
    "https://www.everrich.com/tw/1307-%E7%94%B7%E4%BB%95",
    "https://www.everrich.com/tw/1698-%E6%95%B8%E4%BD%8D%E5%AE%B6%E9%9B%BB",
    "https://www.everrich.com/tw/3225-%E7%8E%A9%E5%85%B7",
    "https://www.everrich.com/tw/1714-%E5%B1%85%E5%AE%B6%E7%94%9F%E6%B4%BB",
]

HEADERS = {"User-Agent": "Mozilla/5.0"}


def text_of(node, cls) -> str:
    """找不到節點就回傳空字串，避免 NoneType.text 炸掉。"""
    found = node.find(class_=cls)
    return found.text.strip() if found else ""


def fetch(session: requests.Session, url: str, rep, retry: int = 3):
    """加上 timeout 與重試，避免單次連線失敗就中斷整批爬取。

    被擋下（403 那類）不重試、直接丟 BlockedError。以前這裡不看狀態碼，被擋的
    頁面解析不出商品，就被當成「這一類翻完了」—— 資料悄悄少一截，最後還被報成
    「版型可能已改版」，方向完全錯。
    """
    for attempt in range(retry):
        try:
            resp = session.get(url, timeout=TIMEOUT)
        except requests.RequestException as e:
            if attempt == retry - 1:
                raise
            rep.log(f"　　[重試 {attempt + 1}/{retry}] {e}")
            time.sleep(2 * (attempt + 1))
            continue
        check_blocked("昇恆昌", resp.status_code, "everrich")
        return resp


def parse_page(soup, cate: str) -> list[dict]:
    rows = []
    for item in soup.find_all(class_="product-info__link"):
        if item.find(class_="price category") is None:
            price = text_of(item, "category")
        else:
            price = text_of(item, "price category")
        price = re.sub(r"[^\d]", "", price)

        rows.append({
            "name": text_of(item, "h5 name"),
            "price": price,
            # 部分商品（例如盲盒）站方沒有給連結，href 不存在 -> 補空字串
            "url": item.get("href", ""),
            "category": cate,
            "brand": text_of(item, "brand"),
        })
    return rows


def scrape_category(session: requests.Session, base_url: str, rep) -> tuple[list[dict], int | None]:
    """抓一個分類。回傳 (商品, 被擋時的狀態碼或 None)；被擋之前抓到的照樣回傳。"""
    rows: list[dict] = []
    cate = ""
    blocked = None
    for page in range(1, MAX_PAGES + 1):
        if rep.should_stop():
            break
        target = f"{base_url}?page={page}&show_count={SHOW_COUNT}"
        try:
            html = fetch(session, target, rep)
        except BlockedError as e:
            blocked = e.status
            break
        except requests.RequestException as e:
            rep.log(f"　　! {base_url} 第 {page} 頁連線失敗，跳過這一類：{e}")
            break

        soup = BeautifulSoup(html.text, "html.parser")
        if not cate:
            cate = text_of(soup, "return-category").replace("所有", "").replace("商品", "")

        empty = soup.find(class_="table-cell")
        if empty is not None and "您的搜索沒有結果" in empty.text:
            break

        got = parse_page(soup, cate)
        if not got:
            break        # 商品區塊空了＝這一類翻完了
        rows.extend(got)
        rep.add_rows(len(got))

    rep.log(f"　　{cate or base_url}：{len(rows)} 件")
    return rows, blocked


def crawl(rep) -> list[dict]:
    rep.set_total(len(URLS))
    rep.log(f"昇恆昌：共 {len(URLS)} 個分類（每類逐頁翻，最多 {MAX_PAGES} 頁）")

    all_rows: list[dict] = []
    ok_categories = 0
    blocked = None
    with requests.Session() as session:
        session.headers.update(HEADERS)
        for base_url in URLS:
            if rep.should_stop():
                break
            try:
                got, blocked = scrape_category(session, base_url, rep)
            except Exception as e:
                rep.log(f"　　! {base_url} 失敗：{type(e).__name__}: {e}")
                got = []
            if got:
                ok_categories += 1
            all_rows.extend(got)
            rep.step()
            if blocked:
                rep.log(f"　　被擋下（HTTP {blocked}），其餘分類不再嘗試")
                break

    if blocked and not all_rows:
        raise BlockedError("昇恆昌", blocked, "everrich")
    if blocked:
        rep.warn(f"抓到一半被對方擋下（HTTP {blocked}），後面的分類沒抓到，資料不完整")
    if ok_categories == 0 and not rep.should_stop():
        # 八個分類一件都沒抓到 —— 商品區塊的 class 名稱多半被站方改掉了
        raise SourceError(
            "昇恆昌所有分類都沒有抓到商品，product-info__link 版型可能已改版"
        )
    return all_rows
