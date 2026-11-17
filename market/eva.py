# -*- coding: utf-8 -*-
"""長榮 EVA Sky Shop www.evaskyshop.com。

改寫自 claw/evaskyshop.py。這站是打 JSON API，不解析 HTML：先要一份品牌
清單，再逐一問每個品牌的商品。維持原本的 urllib 實作 —— 那是實測過的組合，
特別是 Accept-Encoding: identity（站方對 gzip 的回應處理有問題）。

品牌分兩種，要打不同的 API：有「品牌專館」的走 all-products，其餘走 brand。
"""

import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .base import BLOCK_STREAK_LIMIT, BlockedError, SourceError, check_blocked

URL = "https://www.evaskyshop.com/skyshop/tc/Brands"
DELAY_SEC = 0.3
TIMEOUT = 15

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "identity",
    "X-Requested-With": "XMLHttpRequest",
}


def get_json(api_url: str, referer: str, rep=None) -> dict:
    req = Request(api_url, headers={**HEADERS, "Referer": referer})
    try:
        with urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        # 被擋（403 那類）要跟「連線失敗」分開講：照舊回空 dict 的話，品牌清單
        # 會解析失敗、被報成「API 回應格式不符預期，可能已改版」，方向完全錯。
        check_blocked("長榮", e.code, "eva")
        if rep:
            rep.log(f"　　! {api_url} 連線失敗：{e}")
        return {}
    except URLError as e:
        if rep:
            rep.log(f"　　! {api_url} 連線失敗：{e}")
        return {}


def fetch_brands(base_url: str, lang: str, rep=None) -> list[dict]:
    parts = urlparse(base_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    api_url = f"{origin}/skyshop/api/common/main-menu?lang={lang}"
    data = get_json(api_url, base_url, rep)

    try:
        brands_dic = data["landingPageCategories"][0]["allBrandDic"]
    except (KeyError, IndexError, TypeError) as e:
        raise SourceError(
            f"長榮的品牌清單 API 回應格式不符預期（{type(e).__name__}），可能已改版"
        ) from e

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


def fetch_products_from_official_store(origin, lang, brand_id, referer, rep=None) -> list:
    """品牌專館（OfficialStoreAllProduct）
    API 不分頁，pageIndex 無效，一律回傳全部商品，直接打一次即可。"""
    api = (f"{origin}/skyshop/api/brand-site/all-products/{brand_id}"
           f"?lang={lang}&pageSize=9999&pageIndex=1")
    return get_json(api, referer, rep).get("productFronts", [])


def fetch_products_from_brand(origin, lang, brand_id, referer, rep=None) -> list:
    """一般品牌（BrandProduct）。"""
    api = f"{origin}/skyshop/api/brand/{brand_id}?lang={lang}"
    return get_json(api, referer, rep).get("productFronts", [])


def parse_products(product_fronts, origin, lang, brand_name, category) -> list[dict]:
    rows = []
    for item in product_fronts:
        vp = item.get("viewProduct", {})
        prod_id = vp.get("prod_Id", "")
        name = vp.get("prod_Tc_Nm", "") if lang == "tc" else vp.get("prod_En_Nm", "")
        rows.append({
            "name": name,
            "price": vp.get("price_Twd", ""),
            "url": f"{origin}/skyshop/{lang}/ProductDetail/{prod_id}",
            "category": category,
            "brand": brand_name,
        })
    return rows


def crawl(rep) -> list[dict]:
    lang = "tc"
    parts = urlparse(URL)
    origin = f"{parts.scheme}://{parts.netloc}"

    rep.log("長榮：正在取得品牌清單 ...")
    brands = fetch_brands(URL, lang, rep)
    if not brands:
        raise SourceError("長榮的品牌清單是空的，API 可能已改版或暫時不通")

    rep.set_total(len(brands))
    rep.log(f"長榮：共 {len(brands)} 個品牌，開始逐一擷取商品")

    all_rows: list[dict] = []
    failed = 0
    blocked = 0             # 被擋下而沒抓到的品牌數
    streak = 0              # 目前連續被擋幾個
    blocked_status = None
    for brand in brands:
        if rep.should_stop():
            break
        has_store = brand["品牌專館"] == "是"
        category = "品牌專館" if has_store else "一般品牌"
        try:
            fetcher = (fetch_products_from_official_store if has_store
                       else fetch_products_from_brand)
            fronts = fetcher(origin, lang, brand["品牌ID"], brand["URL"], rep)
            rows = parse_products(fronts, origin, lang, brand["品牌名稱"], category)
            streak = 0
        except BlockedError as e:
            # 單獨一個品牌被擋（多半是一時限流）就跳過它繼續；連續好幾個才整站收手
            blocked += 1
            streak += 1
            blocked_status = e.status
            rows = []
            if streak >= BLOCK_STREAK_LIMIT:
                rep.log(f"　　連續 {streak} 個品牌被擋下（HTTP {e.status}），其餘品牌不再嘗試")
                break
            rep.log(f"　　! {brand['品牌名稱']} 被擋下（HTTP {e.status}），先跳過")
        except Exception as e:
            failed += 1
            rep.log(f"　　! {brand['品牌名稱']} 失敗：{type(e).__name__}: {e}")
            rows = []
        all_rows.extend(rows)
        rep.step(len(rows))
        time.sleep(DELAY_SEC)

    if blocked and not all_rows:
        raise BlockedError("長榮", blocked_status, "eva")
    if blocked:
        rep.warn(f"有品牌被對方擋下（HTTP {blocked_status}）沒抓到，資料不完整")
    if failed:
        rep.warn(f"有 {failed} 個品牌抓取失敗，資料不完整")
    rep.log(f"長榮：{len(all_rows)} 件商品" + (f"（{failed} 個品牌失敗）" if failed else ""))
    return all_rows
