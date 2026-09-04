# -*- coding: utf-8 -*-
"""從伺服器這一端診斷對外連線。

存在的理由跟 app.py 的 /selftest 一樣：本機抓得到、雲端抓不到的時候，
光看錯誤訊息分不出是「程式要改」還是「連線來源要換」，而這兩件事的
處理方式完全不同。

新光三越 2026-09-04 在 Zeabur 上回 403、在本機四種 header 組合全部 200，
就是這種情況。所以這裡除了打四個站，還會報出這台伺服器的出口 IP 與所屬
機房 —— 那正是對方 WAF 判斷的依據，也是唯一能解釋「同一支程式兩種結果」
的變數。
"""

import time

import requests

from . import SOURCES
from .base import BLOCK_STATUSES
from .everrich import HEADERS as EVERRICH_HEADERS
from .everrich import URLS as EVERRICH_URLS
from .eva import HEADERS as EVA_HEADERS
from .skm import HEADERS as SKM_HEADERS
from .skm import LINKS as SKM_LINKS
from .skm import parse_product_list
from .starlux import HEADERS as STARLUX_HEADERS
from .starlux import LIST_URL as STARLUX_LIST_URL

TIMEOUT = 20

# 回應標頭裡會透露擋你的是誰。AWS WAF／CloudFront、Cloudflare、Akamai
# 各有各的指紋，知道是哪一家才知道要怎麼談（或該不該放棄）。
WAF_HINT_HEADERS = (
    "server", "via", "x-cache", "x-amz-cf-id", "x-amzn-requestid",
    "x-amzn-errortype", "cf-ray", "cf-mitigated", "x-akamai-transformed",
    "x-served-by", "x-iinfo",
)


def _probe(label: str, url: str, headers: dict, check=None) -> dict:
    """打一次，回報狀態碼、耗時、WAF 指紋與（可選的）解析結果。"""
    entry = {"target": label, "url": url}
    t0 = time.monotonic()
    try:
        resp = requests.get(url, headers=headers, timeout=TIMEOUT)
    except Exception as e:
        entry.update(ok=False, error=f"{type(e).__name__}: {e}"[:300],
                     seconds=round(time.monotonic() - t0, 1))
        return entry

    entry["seconds"] = round(time.monotonic() - t0, 1)
    entry["status"] = resp.status_code
    entry["ok"] = resp.ok
    entry["blocked"] = resp.status_code in BLOCK_STATUSES
    try:
        entry["hints"] = {
            h: str(resp.headers[h]) for h in WAF_HINT_HEADERS if h in resp.headers
        }
    except Exception:
        entry["hints"] = {}

    if not resp.ok:
        # 被擋的頁面通常會講是誰擋的（AWS WAF 會回一段固定的 HTML）。
        # resp.text 會解碼，遇到壞掉的編碼或亂七八糟的 body 也可能拋 ——
        # 這一頁存在的意義就是「別的東西都壞了還能看」，它自己不能倒。
        try:
            entry["body"] = " ".join(resp.text[:400].split())
        except Exception as e:
            entry["body"] = f"（內容讀不出來：{type(e).__name__}）"
    elif check is not None:
        try:
            entry["parsed"] = check(resp)
        except Exception as e:
            entry["parsed"] = f"解析失敗：{type(e).__name__}: {e}"[:200]
    return entry


def _safe_probe(label: str, url: str, headers: dict, check=None) -> dict:
    """_probe 本身出事也要留下一行紀錄，不能讓整頁變成 500。"""
    try:
        return _probe(label, url, headers, check)
    except Exception as e:
        return {"target": label, "url": url, "ok": False,
                "error": f"診斷本身出錯：{type(e).__name__}: {e}"[:300]}


def _safe_identity() -> dict:
    try:
        return outbound_identity()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"[:200]}


def outbound_identity() -> dict:
    """這台伺服器對外看起來是誰。

    org／機房才是重點：對方擋的是「這個 IP 屬於雲端機房」，不是擋你這個人。
    兩個服務都問，是因為其中一個也可能連不出去。
    """
    out = {}
    try:
        r = requests.get("https://ipinfo.io/json", timeout=10)
        if r.ok:
            d = r.json()
            out.update(
                ip=d.get("ip"), country=d.get("country"),
                region=d.get("region"), city=d.get("city"), org=d.get("org"),
            )
    except Exception as e:
        out["ipinfo_error"] = f"{type(e).__name__}: {e}"[:150]

    if not out.get("ip"):
        try:
            r = requests.get("https://api.ipify.org?format=json", timeout=10)
            if r.ok:
                out["ip"] = r.json().get("ip")
        except Exception as e:
            out["ipify_error"] = f"{type(e).__name__}: {e}"[:150]
    return out


def run() -> dict:
    started = time.monotonic()

    everrich_url = f"{EVERRICH_URLS[0]}?page=1&show_count=48"
    probes = [
        # 新光是出問題的那個，多打一次首頁：分辨「整個網域擋你」還是
        # 「只有商品分類那條路徑擋你」
        _safe_probe("新光三越 分類頁", f"{SKM_LINKS[0]}?page=1", SKM_HEADERS,
               check=lambda r: f"解析到 {len(parse_product_list(r.text))} 件商品"),
        _safe_probe("新光三越 首頁", "https://online.skm.com.tw/", SKM_HEADERS),
        _safe_probe("昇恆昌 分類頁", everrich_url, EVERRICH_HEADERS,
               check=lambda r: f"HTML {len(r.text)} 字元"),
        _safe_probe("長榮 品牌 API",
               "https://www.evaskyshop.com/skyshop/api/common/main-menu?lang=tc",
               EVA_HEADERS,
               check=lambda r: f"{len(r.json().get('landingPageCategories', []))} 個分類節點"),
        _safe_probe("星宇 品牌列表", STARLUX_LIST_URL, STARLUX_HEADERS,
               check=lambda r: f"HTML {len(r.text)} 字元"),
    ]

    blocked = [p["target"] for p in probes if p.get("blocked")]
    reachable = [p["target"] for p in probes if p.get("ok")]

    if blocked and reachable:
        verdict = (
            f"部分站台擋下這台伺服器（{'、'.join(blocked)}）。"
            "其餘站台正常，所以不是網路不通、也不是程式問題 —— "
            "是那幾家依來源 IP 擋。看下面的 outbound.org 是不是雲端機房。"
        )
    elif blocked:
        verdict = "四個站全部擋下這台伺服器，出口 IP 應該整段被列入名單了。"
    elif reachable and len(reachable) == len(probes):
        verdict = "四個站從這台伺服器都連得到，抓不到資料的話就不是連線問題。"
    else:
        verdict = "有站台連不上（不是被擋，是連線本身失敗），看各項的 error。"

    return {
        "verdict": verdict,
        "outbound": _safe_identity(),
        "sources": {k: s.label for k, s in SOURCES.items()},
        "total_seconds": round(time.monotonic() - started, 1),
        "probes": probes,
    }
