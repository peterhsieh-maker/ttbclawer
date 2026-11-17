# -*- coding: utf-8 -*-
"""星宇 BeShopping beshopping.jx-starlux.com。

改寫自 claw/星宇.py。步驟：
1. POST /Home/SetCulture 把語系切到 zh-tw，之後頁面才會是「英文 + 中文」混排
2. 從 /Brand/List 抓所有品牌的 ProductList URL（卡片只有圖片，沒有名稱）
3. 進入每個品牌頁，一次取出品牌名稱（麵包屑最後一項）＋ 該品牌所有商品

欄位刻意跟其他三站不同（brand／product_name／price_twd／product_url），
維持原腳本的輸出格式。
"""

import re
import time
from urllib.parse import urlencode, urljoin, urlparse, urlunparse, parse_qsl

import requests
from bs4 import BeautifulSoup

from .base import (
    BLOCK_STATUSES,
    BLOCK_STREAK_LIMIT,
    BlockedError,
    SourceError,
    check_blocked,
    http_status,
)

BASE = "https://beshopping.jx-starlux.com"
LIST_URL = f"{BASE}/Brand/List"
SET_CULTURE_URL = f"{BASE}/Home/SetCulture"
DELAY_SEC = 0.2
TIMEOUT = 20

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

# 在 zh-tw 模式下「品牌館」「首頁」也要當成導覽列保留字、不能當品牌名
NAV_CRUMB_WORDS = {"brands", "home", "品牌館", "首頁"}

TWD_RE = re.compile(r"TWD\s*([\d,]+)")


def switch_to_zh_tw(session) -> None:
    """先 GET 一次首頁拿 cookies，再 POST SetCulture 切到繁體中文。"""
    session.get(LIST_URL, timeout=TIMEOUT)
    session.post(
        SET_CULTURE_URL,
        data={"culture": "zh-tw", "returnUrl": ""},
        timeout=TIMEOUT,
        allow_redirects=True,
    )


def with_full_list_params(url: str) -> str:
    """加上「瀏覽更多商品」按鈕用的參數，讓品牌頁一次回所有商品。

    實測：classId=（空值）+ sort=PRICE + order=false 三者缺一不可，
    少了任一個就會退回預設的「精選前 6 件」。
    """
    parts = urlparse(url)
    q = dict(parse_qsl(parts.query, keep_blank_values=True))
    q["classId"] = ""
    q["sort"] = "PRICE"
    q["order"] = "false"
    return urlunparse(parts._replace(query=urlencode(q)))


def get_brand_links(session) -> list[tuple[str, str]]:
    """回傳 [(brand_id, brand_url), ...]，從品牌列表頁的卡片區塊抓取。"""
    resp = session.get(LIST_URL, timeout=TIMEOUT)
    # 被擋要講「被擋」，不要讓它變成一句 HTTPError: 403 Client Error
    check_blocked("星宇", resp.status_code, "starlux")
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    seen = set()
    results = []
    # 只取品牌卡片區 (section.area-brand)，避免抓到導覽列那 12 個熱門品牌
    for section in soup.select("section.area-brand"):
        for a in section.select("a[href*='/Brand/ProductList']"):
            href = a.get("href", "").strip()
            if not href:
                continue
            full_url = urljoin(BASE, href)
            m = re.search(r"[?&]id=([^&]+)", full_url)
            brand_id = m.group(1) if m else full_url
            if brand_id in seen:
                continue
            seen.add(brand_id)
            results.append((brand_id, full_url))
    return results


def extract_brand_name(soup) -> str:
    """麵包屑最後一項是品牌名（zh-tw 模式會是「英文 + 中文」），<h1> 當備援。"""
    crumbs = soup.select("li.breadcrumb-item")
    if crumbs:
        name = crumbs[-1].get_text(strip=True)
        if name and name.lower() not in NAV_CRUMB_WORDS:
            return name
    h1 = soup.find("h1")
    return h1.get_text(strip=True) if h1 else ""


def extract_products(soup, brand_name: str) -> list[dict]:
    """從品牌頁解析所有商品卡。

    zh-tw 模式下，每張卡片有兩個 <div class="title">：
        第一個 = 英文名、第二個 = 中文名
    用空白 join 起來放在同一欄。
    """
    products = []
    for a in soup.select("a:has(div.card-product)"):
        href = a.get("href", "").strip()
        card = a.select_one("div.card-product")
        # 只取卡片內 .con > .title，避免吃到其他無關元素
        titles = [
            t.get_text(strip=True)
            for t in card.select(".con .title")
            if t.get_text(strip=True)
        ]

        # 取 TWD 價格：價格區第一個含 "TWD" 的 span
        price_twd = ""
        for span in card.select(".price span"):
            m = TWD_RE.search(span.get_text(" ", strip=True))
            if m:
                price_twd = m.group(1).replace(",", "")
                break

        products.append({
            "brand": brand_name,
            "product_name": " ".join(titles),
            "price_twd": price_twd,
            "product_url": urljoin(BASE, href) if href else "",
        })
    return products


def parse_total_count(soup):
    """抓「Total of N items」/ 中文版類似字樣回傳的數字，找不到回傳 None。

    2026-09 實測站方已經不輸出 .count-num，所以現在一律是 None，底下的
    「抓到的比宣稱的少」檢查等於停用。留著是因為它一旦回來就自動生效。
    """
    el = soup.select_one(".count-num span")
    if el:
        txt = el.get_text(strip=True).replace(",", "")
        if txt.isdigit():
            return int(txt)
    return None


def fetch_brand_page(session, url: str):
    """一次請求拿出品牌名 + 該品牌商品列表。"""
    resp = session.get(with_full_list_params(url), timeout=TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    name = extract_brand_name(soup)
    return name, extract_products(soup, name), parse_total_count(soup)


def crawl(rep) -> list[dict]:
    with requests.Session() as session:
        session.headers.update(HEADERS)

        rep.log("星宇：切換語系到 zh-tw ...")
        switch_to_zh_tw(session)

        rep.log("星宇：正在取得品牌清單 ...")
        brands = get_brand_links(session)
        if not brands:
            raise SourceError(
                "星宇的品牌清單是空的，section.area-brand 版型可能已改版"
            )

        rep.set_total(len(brands))
        rep.log(f"星宇：共 {len(brands)} 個品牌，開始逐一擷取商品")

        all_rows: list[dict] = []
        short = []
        failed = 0
        blocked = 0             # 被擋下而沒抓到的品牌數
        streak = 0              # 目前連續被擋幾個
        blocked_status = None
        for brand_id, url in brands:
            if rep.should_stop():
                break
            try:
                name, products, total = fetch_brand_page(session, url)
                streak = 0
            except Exception as e:
                products, total, name = [], None, ""
                status = http_status(e)
                if status in BLOCK_STATUSES:
                    # 單獨一個品牌被擋（多半是一時限流）就跳過它繼續；
                    # 連續好幾個才整站收手
                    blocked += 1
                    streak += 1
                    blocked_status = status
                    if streak >= BLOCK_STREAK_LIMIT:
                        rep.log(f"　　連續 {streak} 個品牌被擋下（HTTP {status}），其餘品牌不再嘗試")
                        break
                    rep.log(f"　　! {brand_id} 被擋下（HTTP {status}），先跳過")
                else:
                    failed += 1
                    rep.log(f"　　! {brand_id} 失敗：{type(e).__name__}: {e}")
            if total is not None and len(products) < total:
                short.append(f"{name or brand_id}({len(products)}/{total})")
            all_rows.extend(products)
            rep.step(len(products))
            time.sleep(DELAY_SEC)

    if blocked and not all_rows:
        raise BlockedError("星宇", blocked_status, "starlux")
    if blocked:
        rep.warn(f"有品牌被對方擋下（HTTP {blocked_status}）沒抓到，資料不完整")
    if failed:
        rep.warn(f"有 {failed} 個品牌抓取失敗，資料不完整")
    rep.log(f"星宇：{len(all_rows)} 件商品")
    if short:
        rep.log(f"　　以下品牌抓到的比網頁宣稱的少：{', '.join(short[:10])}")
    return all_rows
