# -*- coding: utf-8 -*-
"""
爬取星宇航空 BeShopping 所有品牌與其商品（中英文版本）。
來源：https://beshopping.jx-starlux.com/Brand/List

步驟：
1. 用 POST /Home/SetCulture 把語系切到 zh-tw，之後所有頁面就會是「英文 + 中文」混排
2. 從 /Brand/List 抓所有品牌的 ProductList URL（卡片只有圖片，沒有名稱，用 URL 帶的 id）
3. 進入每個品牌頁（加 &sort=PRICE&order=false 一次拉完整列表，避免預設只顯示前 6 件），
   一次取出：品牌名稱（麵包屑最後一項）＋ 該品牌所有商品
4. 輸出：
   - 星宇商品.csv  : brand, product_name, price_twd, product_url
"""

import csv
import re
import time
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import requests
from bs4 import BeautifulSoup

BASE = "https://beshopping.jx-starlux.com"
LIST_URL = f"{BASE}/Brand/List"
SET_CULTURE_URL = f"{BASE}/Home/SetCulture"
PRODUCT_CSV = "星宇商品.csv"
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


def switch_to_zh_tw(session):
    """先 GET 一次首頁拿 cookies，再 POST SetCulture 切到繁體中文。"""
    session.get(LIST_URL, timeout=TIMEOUT)
    session.post(
        SET_CULTURE_URL,
        data={"culture": "zh-tw", "returnUrl": ""},
        timeout=TIMEOUT,
        allow_redirects=True,
    )


def with_full_list_params(url):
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


def get_brand_links(session):
    """回傳 [(brand_id, brand_url), ...]，從品牌列表頁的卡片區塊抓取。"""
    resp = session.get(LIST_URL, timeout=TIMEOUT)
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


def extract_brand_name(soup):
    """麵包屑最後一項是品牌名（zh-tw 模式會是「英文 + 中文」），<h1> 當備援。"""
    crumbs = soup.select("li.breadcrumb-item")
    if crumbs:
        name = crumbs[-1].get_text(strip=True)
        if name and name.lower() not in NAV_CRUMB_WORDS:
            return name
    h1 = soup.find("h1")
    return h1.get_text(strip=True) if h1 else ""


def extract_products(soup, brand_name):
    """從品牌頁解析所有商品卡。

    zh-tw 模式下，每張卡片有兩個 <div class="title">：
        第一個 = 英文名、第二個 = 中文名
    用空白 join 起來放在同一欄。
    """
    products = []
    for a in soup.select("a:has(div.card-product)"):
        href = a.get("href", "").strip()
        product_url = urljoin(BASE, href) if href else ""

        card = a.select_one("div.card-product")
        # 只取卡片內 .con > .title，避免吃到其他無關元素
        titles = [
            t.get_text(strip=True)
            for t in card.select(".con .title")
            if t.get_text(strip=True)
        ]
        product_name = " ".join(titles)

        # 取 TWD 價格：價格區第一個含 "TWD" 的 span
        price_twd = ""
        for span in card.select(".price span"):
            m = TWD_RE.search(span.get_text(" ", strip=True))
            if m:
                price_twd = m.group(1).replace(",", "")
                break

        products.append({
            "brand": brand_name,
            "product_name": product_name,
            "price_twd": price_twd,
            "product_url": product_url,
        })
    return products


def parse_total_count(soup):
    """抓「Total of N items」/ 中文版類似字樣回傳的數字，找不到回傳 None。"""
    el = soup.select_one(".count-num span")
    if el:
        txt = el.get_text(strip=True).replace(",", "")
        if txt.isdigit():
            return int(txt)
    return None


def fetch_brand_page(session, url):
    """一次請求拿出品牌名 + 該品牌商品列表。"""
    full_url = with_full_list_params(url)
    resp = session.get(full_url, timeout=TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    name = extract_brand_name(soup)
    products = extract_products(soup, name)
    total = parse_total_count(soup)
    return name, products, total


def main():
    with requests.Session() as session:
        session.headers.update(HEADERS)

        print("[0/2] 切換語系到 zh-tw...")
        switch_to_zh_tw(session)

        print(f"[1/2] 抓取品牌列表：{LIST_URL}")
        brands = get_brand_links(session)
        print(f"     共找到 {len(brands)} 個品牌")

        print("[2/2] 逐一抓取品牌頁（名稱 + 商品）...")
        product_rows = []
        warnings = []
        for i, (brand_id, url) in enumerate(brands, 1):
            try:
                name, products, total = fetch_brand_page(session, url)
            except Exception as e:
                print(f"  ! {brand_id} 失敗：{e}")
                name, products, total = "", [], None

            mismatch = ""
            if total is not None and len(products) < total:
                mismatch = f"  [WARN 只抓到 {len(products)}/{total}]"
                warnings.append((brand_id, name, len(products), total))

            print(f"  ({i}/{len(brands)}) {brand_id}  {name}  -> {len(products)} 件商品{mismatch}")
            product_rows.extend(products)
            time.sleep(DELAY_SEC)

        # utf-8-sig 讓 Excel 開啟不亂碼
        with open(PRODUCT_CSV, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(
                f,
                fieldnames=["brand", "product_name", "price_twd", "product_url"],
            )
            w.writeheader()
            w.writerows(product_rows)

        print(
            f"\n完成！"
            f"\n  商品：{PRODUCT_CSV}（{len(product_rows)} 筆）"
        )
        if warnings:
            print("\n以下品牌抓到的件數比網頁顯示的少，可能還有更深的分頁需要處理：")
            for bid, name, got, total in warnings:
                print(f"  - {bid} {name}: 抓到 {got} / 總計 {total}")


if __name__ == "__main__":
    main()
