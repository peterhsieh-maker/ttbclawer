#!/usr/bin/env python3
"""
EVA Sky Shop 全商品擷取工具
用法: python3 evaskyshop_brands.py
（直接修改下方的 URL 變數）
"""

import csv
import json
import re
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from urllib.error import URLError
from datetime import datetime


URL = "https://www.evaskyshop.com/skyshop/tc/Brands"


HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "identity",
    "X-Requested-With": "XMLHttpRequest",
}


def parse_lang(url: str) -> str:
    match = re.search(r"/skyshop/([a-z]{2})/", url)
    return match.group(1) if match else "tc"


def get_json(api_url: str, referer: str) -> dict:
    req = Request(api_url, headers={**HEADERS, "Referer": referer})
    try:
        with urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except URLError as e:
        print(f"  [錯誤] {api_url} → {e}")
        return {}


def fetch_brands(base_url: str, lang: str) -> list[dict]:
    origin = f"{urlparse(base_url).scheme}://{urlparse(base_url).netloc}"
    api_url = f"{origin}/skyshop/api/common/main-menu?lang={lang}"
    data = get_json(api_url, base_url)

    brands_dic = data["landingPageCategories"][0]["allBrandDic"]
    store_base = f"{origin}/skyshop/{lang}/OfficialStoreAllProduct/"
    brand_base = f"{origin}/skyshop/{lang}/BrandProduct/"

    brands = []
    for letter, letter_data in brands_dic.items():
        if letter == "allLetters":
            continue
        for brand_id, brand in letter_data["byID"].items():
            site = brand.get("brandSite")
            has_store = site is not None and site.get("is_Active") == "Y"
            url = (store_base if has_store else brand_base) + brand["id"]
            brands.append({
                "品牌名稱": brand["name"],
                "品牌ID": brand["id"],
                "URL": url,
                "品牌專館": "是" if has_store else "否",
            })

    brands.sort(key=lambda x: x["品牌名稱"].upper())
    return brands


def fetch_products_from_official_store(origin: str, lang: str, brand_id: str, referer: str) -> list[dict]:
    """品牌專館（OfficialStoreAllProduct）
    API 不分頁，pageIndex 無效，一律回傳全部商品，直接打一次即可。"""
    api = f"{origin}/skyshop/api/brand-site/all-products/{brand_id}?lang={lang}&pageSize=9999&pageIndex=1"
    data = get_json(api, referer)
    return data.get("productFronts", [])


def fetch_products_from_brand(origin: str, lang: str, brand_id: str, referer: str) -> list[dict]:
    """一般品牌（BrandProduct）"""
    api = f"{origin}/skyshop/api/brand/{brand_id}?lang={lang}"
    data = get_json(api, referer)
    return data.get("productFronts", [])


def parse_products(product_fronts: list, origin: str, lang: str, brand_name: str, category: str) -> list[dict]:
    rows = []
    for item in product_fronts:
        vp = item.get("viewProduct", {})
        prod_id = vp.get("prod_Id", "")
        name = vp.get("prod_Tc_Nm", "") if lang == "tc" else vp.get("prod_En_Nm", "")
        price = vp.get("price_Twd", "")
        url = f"{origin}/skyshop/{lang}/ProductDetail/{prod_id}"
        rows.append({
            "name": name,
            "price": price,
            "url": url,
            "category": category,
            "brand": brand_name,
        })
    return rows


def save_products_csv(products: list[dict], output_path: str):
    with open(output_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=["name", "price", "url", "category", "brand"])
        writer.writeheader()
        writer.writerows(products)


def main():
    url = URL
    lang = parse_lang(url)
    origin = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    timestamp = datetime.now().strftime("%Y%m%d")

    print(f"語系：{lang}")
    print("正在取得品牌列表...")
    brands = fetch_brands(url, lang)
    print(f"共取得 {len(brands)} 個品牌\n")

    print("開始逐一擷取各品牌商品...")
    all_products = []
    total = len(brands)
    for i, brand in enumerate(brands, 1):
        brand_id = brand["品牌ID"]
        brand_name = brand["品牌名稱"]
        has_store = brand["品牌專館"] == "是"
        category = "品牌專館" if has_store else "一般品牌"
        referer = brand["URL"]

        print(f"  [{i}/{total}] {brand_name}", end=" ", flush=True)
        try:
            if has_store:
                fronts = fetch_products_from_official_store(origin, lang, brand_id, referer)
            else:
                fronts = fetch_products_from_brand(origin, lang, brand_id, referer)
            rows = parse_products(fronts, origin, lang, brand_name, category)
            all_products.extend(rows)
            print(f"→ {len(rows)} 件")
        except Exception as e:
            print(f"→ 失敗：{e}")
        time.sleep(0.3)

    products_output = f"evaskyshop_products_{timestamp}.csv"
    save_products_csv(all_products, products_output)
    print(f"\n全部完成，共 {len(all_products)} 筆商品，儲存至 {products_output}")


if __name__ == "__main__":
    main()
