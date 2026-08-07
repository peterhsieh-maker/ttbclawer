# 裝載表下載系統（Web 版）

單機版（上一層資料夾）是每個人在自己電腦上雙擊 .bat 跑。這個版本改成放在網路上，
同事開網頁、用自己的 ISM 帳號登入、填郵件驗證碼，抓完直接下載 zip。

**這套東西完全自成一個資料夾**：所有檔案都在 `web/` 之內，上一層單機版的檔案
一個都沒有動到，也不依賴它們（爬蟲邏輯是複製過來改寫的，不是 import 上層模組）。
兩邊可以各自獨立運作、各自修改，互不影響。

## 使用流程

1. `/` — 填 ISM 帳號、密碼、要抓的出庫日期
2. `/mfa` — 系統已幫忙送出帳密，把信箱收到的驗證碼填進來
3. `/progress` — 背景執行下載，每 2 秒更新一次進度
4. `/download` — 抓完打包成 `YYYY-MM-DD裝載表.zip`

## 檔案

| 檔案 | 做什麼 |
| --- | --- |
| `app.py` | Flask 路由、背景任務、zip 打包 |
| `session_manager.py` | 跨 request 保管瀏覽器、同時人數上限、逾時回收 |
| `crawler.py` | 爬蟲本體（改寫自單機版 `download_pdf.py` / `runner.py`） |
| `browser.py` | headless Chrome 設定 |
| `templates/` | 三個頁面 |

## 和單機版的差異

改動不只是「拿掉 input()」，有三個結構性的問題必須處理：

**1. 模組全域變數換成實例狀態。** 單機版的 `download_pdf.py` 把 `TARGET_DATE`、
`DOWNLOAD_DIR` 放在模組層級，`download_row()` 直接讀那個全域值。網站上多個
使用者同時跑的話，A 的下載路徑會被 B 蓋掉，兩個人拿到混在一起的檔案。Web 版
把這些狀態綁在 `LoadingListCrawler` 實例上。

**2. 每個 session 一個獨立的瀏覽器 profile。** 單機版共用固定的 `chrome_profile`
來保存登入狀態，那是單人單機才成立的前提。Web 版每個 session 開一個暫存
profile，用完刪掉，否則 A 會直接拿到 B 的登入身分。

**3. 登入拆成兩段。** `submit_credentials()` 送出帳密後就返回，讓 HTTP request
先結束；使用者把驗證碼填回來時再呼叫 `submit_mfa_code()`。中間那顆 Chrome
由 `SessionManager` 保管著。

## 帳號密碼怎麼處理

密碼只在 `/login` 這個 request 裡當區域變數傳給 Selenium，用完就 `del`。
不寫檔、不進 log、不存進 session 物件、不放進 cookie。使用者按「結束」或閒置
逾時，整顆瀏覽器連同登入狀態一起銷毀。

上一層的 `credentials.json` 只有單機版在用，已經寫進 `.gitignore`，不會進 repo。

## 本機測試

```powershell
cd web
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

開 http://localhost:8080 。本機測試走 `python app.py`（Flask 內建 server，
`threaded=True`），不是 gunicorn — gunicorn 不支援 Windows。

本機會用你電腦上已安裝的 Chrome，selenium 4 的 Selenium Manager 會自動處理驅動。
想看瀏覽器實際在做什麼，把 `browser.py` 裡的 `--headless=new` 那行註解掉。

## 部署到 Zeabur

**repo 的範圍就是 `web/` 這個資料夾**，在這一層 `git init`，不要在上一層。

```powershell
# 就在 web/ 裡面執行
git init
git add .
git commit -m "裝載表下載系統"
```

這樣切的好處是安全邊界很乾淨：上一層單機版的 `credentials.json`（裡面是真的
帳號密碼）、`chrome_profile/`（含登入 cookie）、55MB 的「給同事.zip」全部在
repo 之外，不是「靠 .gitignore 擋住」，而是根本不在範圍內，沒有寫錯一行規則
就外洩帳密的可能。

推上 GitHub 後，Zeabur 建 service 時 **Root Directory 保持預設（`/`）** 即可。

### 方式 A：用 Dockerfile（建議）

`web/Dockerfile` 已經寫好，Zeabur 偵測到就會直接用。這條路的重點是
`gunicorn -w 1`：session 狀態存在 process 記憶體，多開一個 worker 就會出現
「在 A 登入，進度輪詢打到 B」→ 使用者看到莫名其妙的「連線已逾時」。

### 方式 B：讓 Zeabur 自動偵測

Zeabur 看到 `requirements.txt` 有 `selenium` 就會自動備好 Chrome 環境，
也會自動認得 `app.py` 這個進入點，可以不要 Dockerfile。但這樣就無法確定
gunicorn 開幾個 worker，**一定要另外設這兩個環境變數**把它壓成單 worker：

```
WEB_CONCURRENCY=1
GUNICORN_CMD_ARGS=--workers 1 --threads 8 --timeout 300
```

不確定要選哪個就用方式 A，行為是確定的。

### 環境變數

| 變數 | 預設 | 說明 |
| --- | --- | --- |
| `SECRET_KEY` | 每次啟動隨機 | Flask cookie 簽章。**建議設固定值**，否則每次重新部署所有人等於被登出 |
| `MAX_SESSIONS` | `3` | 同時最多幾個人在跑。每顆 Chrome 約吃 300–500MB，照方案記憶體調 |
| `IDLE_TIMEOUT` | `900` | 幾秒沒動靜就回收瀏覽器（預設 15 分鐘） |
| `PORT` | `8080` | Zeabur 會自動注入 |

`MAX_SESSIONS` 要保守。1GB 記憶體的方案設 `2` 大概就是上限了，設太高會在
第三個人進來時整個容器被 OOM 砍掉，正在跑的人一起陪葬。

## 已知限制

- **不能水平擴展。** Session 在記憶體裡，只能單一 instance、單一 worker。
  真要多開，得把 session 狀態搬到 Redis、並讓瀏覽器跟 session 綁在同一台。
- **zip 存在容器暫存空間。** 重新部署或重啟就沒了。這個系統的定位是「抓完馬上
  下載」，不是保存區，所以沒有掛 Volume。
- **驗證碼還是要人工填。** 這是照你的需求設計的。若之後想全自動，方向是接
  IMAP 自動收信抓驗證碼。
- **PDF 轉 Excel 沒有包進來。** 上一層的 `PDF_EXC/pdf_to_excel.py` 有寫死的
  `all_records.xlsx`、`downloads_union/` 路徑，要上線得先改掉。目前系統只給 PDF。
