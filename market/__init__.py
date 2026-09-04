"""同業比價爬蟲：新光三越、昇恆昌、長榮 EVA Sky Shop、星宇 BeShopping。

跟 scraper/ 那側完全沒有交集 —— 不開瀏覽器、不用登入、也不佔 MAX_SESSIONS
的名額，只是純 HTTP 抓公開的商品頁。原始腳本留在 claw/ 當對照，這裡是
改寫成可回報進度、回傳資料而不寫檔的版本。

四支爬蟲對外都是同一個形狀：`crawl(rep) -> list[dict]`。
"""

from dataclasses import dataclass
from datetime import date
from typing import Callable

from . import eva, everrich, skm, starlux
from .base import Reporter, SourceError, to_xlsx

# 三個站共用的欄位。星宇刻意不一樣（見下），維持原腳本的輸出格式。
PRODUCT_COLUMNS = ("name", "price", "url", "category", "brand")
STARLUX_COLUMNS = ("brand", "product_name", "price_twd", "product_url")


@dataclass(frozen=True)
class Source:
    key: str                 # 網址與表單用的英文代號
    label: str               # 畫面上顯示的名字
    stem: str                # 檔名前半，例如「長榮」-> 長榮_0904.xlsx
    note: str                # 畫面上那行說明
    columns: tuple           # xlsx 的欄位順序
    numeric: tuple           # 這幾欄要寫成數值（見 base.to_xlsx）
    crawl: Callable          # crawl(rep) -> list[dict]


SOURCES: dict[str, Source] = {
    s.key: s
    for s in (
        Source(
            key="skm",
            label="新光三越",
            stem="新光",
            note="online.skm.com.tw，11 個分類",
            columns=PRODUCT_COLUMNS,
            numeric=("price",),
            crawl=skm.crawl,
        ),
        Source(
            key="everrich",
            label="昇恆昌",
            stem="昇恆昌",
            note="www.everrich.com，8 個分類逐頁翻",
            columns=PRODUCT_COLUMNS,
            numeric=("price",),
            crawl=everrich.crawl,
        ),
        Source(
            key="eva",
            label="長榮",
            stem="長榮",
            note="EVA Sky Shop，約 146 個品牌",
            columns=PRODUCT_COLUMNS,
            numeric=("price",),
            crawl=eva.crawl,
        ),
        Source(
            key="starlux",
            label="星宇",
            stem="星宇",
            note="BeShopping，約 127 個品牌（欄位格式與其他三站不同）",
            columns=STARLUX_COLUMNS,
            numeric=("price_twd",),
            crawl=starlux.crawl,
        ),
    )
}

ALL_KEYS = tuple(SOURCES)


def output_name(source: Source, today: date | None = None) -> str:
    """長榮 -> 長榮_0904.xlsx"""
    return f"{source.stem}_{(today or date.today()):%m%d}.xlsx"


def archive_name(today: date | None = None) -> str:
    return f"同業比價_{(today or date.today()):%m%d}.zip"


# 頁面最下面那個收合區塊的內容，給使用者連同四個 xlsx 一起餵給 AI 用。
#
# 逐字照使用者給的原文，包括斷行與空格 —— 前端用 <pre> 顯示、複製時取
# textContent，兩邊都保留原樣。要改內容改這個字串就好，不必動
# templates/market.html。
ANALYSIS_PROMPT = """請根據我給你 長榮 星宇 新光 跟 昇恆昌 的資料幫我做以下事情

幫我看看給你的檔案裡的品名與品牌

然後 在這個excel新增四個欄位 (長榮 星宇 新光 跟 昇恆昌)

如果品名 有出現在這四個 競品裡面，幫我把它的價格打在對應的欄位上，並且在價格上面塞入超連結，最後再幫我新增一個官網欄位，幫我用web search去看看這個商品的官網或是零售通路上的價格，一樣把超連結放在價格裡面"""


__all__ = [
    "ALL_KEYS",
    "ANALYSIS_PROMPT",
    "PRODUCT_COLUMNS",
    "SOURCES",
    "STARLUX_COLUMNS",
    "Reporter",
    "Source",
    "SourceError",
    "archive_name",
    "output_name",
    "to_xlsx",
]
