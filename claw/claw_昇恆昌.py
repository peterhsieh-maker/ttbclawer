import requests
from bs4 import BeautifulSoup
import re
import time
import pandas as pd
from tqdm import tqdm

name_list = []
prince_list = []
url_list = []
cate_list = []
brand_list = []


urls = ["https://www.everrich.com/tw/38-%E4%BF%9D%E9%A4%8A?page=1&show_count=48",
        "https://www.everrich.com/tw/12-%E5%BD%A9%E5%A6%9D?page=1&show_count=48",
        "https://www.everrich.com/tw/14-%E9%A6%99%E6%B0%9B?page=1&show_count=48",
        "https://www.everrich.com/tw/1306-%E5%A5%B3%E4%BB%95?page=1&show_count=48",
        "https://www.everrich.com/tw/1307-%E7%94%B7%E4%BB%95?page=1&show_count=48",
        "https://www.everrich.com/tw/1698-%E6%95%B8%E4%BD%8D%E5%AE%B6%E9%9B%BB?page=1&show_count=48",
        "https://www.everrich.com/tw/3225-%E7%8E%A9%E5%85%B7?page=1&show_count=48",
        "https://www.everrich.com/tw/1714-%E5%B1%85%E5%AE%B6%E7%94%9F%E6%B4%BB?page=1&show_count=48"
        ]

session = requests.Session()
session.headers.update({"User-Agent": "Mozilla/5.0"})


def text_of(node, cls):
    """找不到節點就回傳空字串，避免 NoneType.text 炸掉"""
    found = node.find(class_=cls)
    return found.text.strip() if found else ""


def fetch(url, retry=3):
    """加上 timeout 與重試，避免單次連線失敗就中斷整批爬取"""
    for attempt in range(retry):
        try:
            return session.get(url, timeout=20)
        except requests.RequestException as e:
            if attempt == retry - 1:
                raise
            tqdm.write(f"[retry {attempt + 1}/{retry}] {url} -> {e}")
            time.sleep(2 * (attempt + 1))


no_url_count = 0

for base_url in tqdm(urls):
    base_url = base_url.split('?')[0]
    for page in tqdm(range(1, 61), leave=False):
        target_url = f"{base_url}?page={page}&show_count=48"

        try:
            html = fetch(target_url)
        except requests.RequestException as e:
            tqdm.write(f"[skip] {target_url} -> {e}")
            break

        soup = BeautifulSoup(html.text, 'html.parser')
        cate = text_of(soup, "return-category").replace("所有", "").replace("商品", "")

        empty = soup.find(class_="table-cell")
        if empty is not None and "您的搜索沒有結果" in empty.text:
            break

        all_product = soup.find_all(class_="product-info__link")
        if not all_product:
            break

        for item in all_product:
            if item.find(class_="price category") is None:
                price = text_of(item, "category")
            else:
                price = text_of(item, "price category")
            price = re.sub(r'[^\d]', '', price)

            name = text_of(item, "h5 name")
            brand = text_of(item, "brand")

            # 部分商品（例如盲盒）站方沒有給連結，href 不存在 -> 補空字串
            url = item.get("href", "")
            if not url:
                no_url_count += 1

            name_list.append(name)
            prince_list.append(price)
            url_list.append(url)
            cate_list.append(cate)
            brand_list.append(brand)


df = pd.DataFrame({
 "name": name_list,
 "price": prince_list,
 "url": url_list,
 "category": cate_list,
 "brand": brand_list
})


print(df.info())
print(f"沒有商品連結的筆數：{no_url_count}")
df.to_csv("everrich昇恆昌.csv", index=False, encoding="utf-8-sig")
