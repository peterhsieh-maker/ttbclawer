# 裝載表下載系統（Web 版）

單機版（上一層資料夾）是每個人在自己電腦上雙擊 .bat 跑。這個版本改成放在網路上，
同事開網頁、用自己的 ISM 帳號登入、填郵件驗證碼，抓完直接下載 zip。

**這套東西完全自成一個資料夾**：所有檔案都在 `web/` 之內，上一層單機版的檔案
一個都沒有動到，也不依賴它們（爬蟲邏輯是複製過來改寫的，不是 import 上層模組）。
兩邊可以各自獨立運作、各自修改，互不影響。

## 兩種報表

| 分頁 | 抓什麼 | 參數 |
| --- | --- | --- |
| 裝載表 PDF | 某一天全部的裝載表 PDF | 單一出庫日期 |
| 銷售詳情報表 | 銷售報表 → 銷售詳情報表 | 起迄日期，預設當月一號 ~ 今天 |

## 使用流程

1. `/` — 選報表種類，填 ISM 帳號、密碼、日期
2. `/wait` — 背景登入中（登入狀態還在的話會直接跳過這步和下一步）
3. `/mfa` — 把信箱收到的驗證碼填進來
4. `/progress` — 背景執行下載，每 2 秒更新一次進度
5. `/download` — 多個檔案給 zip，單一檔案直接給原檔
6. `/files` — 檔案清單，可以一個一個點開下載

**關於「直接給我一個資料夾」**：HTTP 一個回應就是一個檔案，沒辦法傳資料夾，
這是協定的限制不是實作偷懶。`/files` 是最接近的替代 —— 不想解壓縮的人可以
逐一下載；另外單一檔案時本來就不打包，直接給原檔。

## 採購物流部：華航 CI／KZ 庫存比對

`/purchasing`，首頁右上角的「採購物流部」進得去。跟上面的爬蟲流程完全沒有交集
—— 不開瀏覽器、不用登入、也不佔 `MAX_SESSIONS` 的名額。

原本是桌機上的 `Com.exe`（PyInstaller 打包的 pandas 腳本）：三個 Excel 放進同一個
資料夾、雙擊、旁邊生出 `CI_KZ比對.xlsx`。搬上網之後改成使用者上傳三個檔案、算完
直接回傳，全程在記憶體裡，伺服器不留檔。

| 上傳 | 讀什麼 |
| --- | --- |
| ERP 庫存表 | 欄位名稱在第 4 列，要有 品號、庫別、庫別名稱、庫存數量 |
| TTB code & CI code 對照表格 | 「細項」工作表，第一欄 TTB code、第二欄 CI code |
| 華航庫存 | 「總表」工作表，欄位名稱在第 2 列，要有 CI Code 與 TPEKSCI／TPEKNCP／TSAKNCI／KHHKNCI／RMQKNCI |

輸出的 `CI_KZ比對.xlsx` 有三個工作表：`ERP庫存`（整理後的明細）、`KZ庫存`（華航
原始總表）、`比對結果`（四個地點的 ERP 數量、KZ 數量、差異）。台北那欄的 KZ 數量
是 TPEKSCI ＋ TPEKNCP 兩個倉相加；差異 ＝ ERP － KZ。

**計算邏輯是把 Com.exe 反組譯後逐行還原的**，不是照印象重寫。驗證方式是拿同一批
測試檔分別餵給 `Com.exe` 和 `com_tool.py`，三個工作表逐格比對 —— 完全一致。測試檔
刻意踩過每個分支：品號結尾有無 `A`、小計列、對照不到的品項、某個庫別整欄不存在、
只有單邊有的品項、數量欄混進文字。

唯一刻意偏離 exe 的地方：三個來源檔的 code 欄（品號、TTB／CI 對照、CI Code）在
比對前會先清掉前後空白與換行。2026-08 對照表混進過 `\nXG0375`，跟華航那邊乾淨的
`XG0375` 對不起來，同一品項被拆成兩列假差異；來源檔乾淨時結果與 exe 仍完全一致。

也因為要跟 exe 的結果對齊，`requirements.txt` 把 pandas 鎖在 `<3.1` —— pandas 的
大版本改過 groupby／dtype 的預設行為，放著讓它自己升級，某天數字就會悄悄變掉。

`Com.exe` 本身沒有進 repo：它是建置產物，網站已經不需要它，30MB 進了 image 只是
讓每次部署多拉一份沒人會執行的東西。

## 採購物流部：虎航海關報表 vs ERP 庫存比對

同一頁 `/purchasing` 往下捲的第二個區塊，邏輯在 `compare/tiger_tool.py`。上傳兩個檔、
算完直接下載 `虎航ERP比對.xlsx`，同樣全程在記憶體裡不留檔。

| 上傳 | 讀什麼 |
| --- | --- |
| ERP 庫存表 | 庫存明細表（如 `ERP0731.XLSX`）。標題列自動找（不寫死第 4 列），要有 品號、品名、庫別、庫存數量；每個品號底下要有「小計:」列 |
| 虎航海關報表 | 原本的 `.xls`（舊版 BIFF，靠 `xlrd` 讀），要有 物料代碼、品名、期末量 |

ERP 品號要先換成虎航的物料代碼才對得起來，**只取三型**，其餘（`F0042` 之類的
雜項）不在比對範圍：

| 型 | 規則 | 例子 |
| --- | --- | --- |
| A | 末尾 `A`，取 A 前面五碼（前導 0 保住） | `08-NM00-00079A` → `00079` |
| B | 末尾 `B`，取 B 前面五碼；**品名寫「贈品」的略過** | `02-MT00-10356B` → `10356` |
| C | `C`＋四碼，原樣 | `05-CI00-C0002` → `C0002` |

A 與 B 是同一品項的兩個批次，轉成同一碼後在比對時加總（`10356A` 386 ＋ `10356B`
281 ＝ 667，才對得上虎航的 666）。B 型也會產生 `B0008` 這種虎航沒有的碼
（飲料、泡麵那些），inner join 自然不會列出。

ERP 數量取「小計:」那一列（一個品號可能有華膳-IT、高廚-IT 兩列庫別，小計才是
加總）；虎航數量取「期末量」。

輸出三個工作表：`ERP庫存`（品號、原品號、品名、庫存數量，只含 A／B／C 型）、
`虎航庫存`（物料代碼、品名、期末量）、`比對結果`（品號、品名、ERP庫存、虎航庫存、
差異(ERP－虎航)，負數紅字）。**比對結果是 inner join** —— 只列兩邊都有的品號，這是使用者
定的範圍；2026-07-31 那批資料 ERP 單邊 19 筆、虎航單邊 23 筆不會出現在結果裡。

幾個刻意的防呆：

- 某個品號底下找不到「小計:」列會直接報錯而不是無聲略過 —— 那是報表格式變了的訊號。
- 虎航物料代碼若被存成數字（有人先用 Excel 另存成 xlsx，`00039` 就會變 `39`），會補回五碼。
- 同一個物料代碼在單邊出現不只一次時數量相加（A／B 兩批次就是這種情況）。

驗證方式：拿 2026-07-31 的真實報表跑一次（ERP 404 筆 A／B／C 型、虎航 356 筆、
對到 333 筆），再用 openpyxl／xlrd 逐列掃描獨立重算一份，`比對結果` 333 列逐格
一致。另外用合成檔踩過：抬頭列數不同、兩列庫別的小計、贈品與雜項被略過、A／B
同 key 加總、物料代碼是數字、缺小計、兩個檔上傳顛倒、數量欄混進文字。

## 檔案

依「爬蟲」與「比對工具」分成兩個資料夾，入口的 `app.py` 留在根目錄
（gunicorn 的 `app:app` 跟 Zeabur 的自動偵測都認這個位置）：

| 檔案 | 做什麼 |
| --- | --- |
| `app.py` | Flask 路由、背景任務、打包與檔案下載 |
| `compare/com_tool.py` | 採購物流部的 CI／KZ 庫存比對（原 `Com.exe` 的邏輯） |
| `compare/tiger_tool.py` | 採購物流部的虎航海關報表 vs ERP 庫存比對 |
| `scraper/session_manager.py` | 跨 request 保管瀏覽器、同時人數上限、逾時回收 |
| `scraper/crawler.py` | 登入流程 ＋ 裝載表爬蟲（改寫自單機版 `download_pdf.py`） |
| `scraper/sales.py` | 銷售詳情報表（繼承 `crawler.py` 的登入與日期欄位操作） |
| `scraper/browser.py` | headless Chrome 設定、各帳號的持久 profile |
| `templates/` | 首頁、等待、驗證碼、進度、檔案清單、出錯現場、採購物流部 |

## 銷售詳情報表的選擇器還沒實地確認

那個頁面需要登入才看得到，開發時沒有實際跑過，所以 `scraper/sales.py` 的選擇器是
依據「它跟裝載表頁是同一套 Quasar 應用」推測的 —— 用形狀而不是死字串：
日期欄位靠「有日曆 icon 的 q-field」找、按鈕靠文字關鍵字（下載／匯出／
Export…）找。

因此 `run()` 會在每個關鍵步驟**無條件**擷取頁面結構（不是只在失敗時），
跑完一次就能從 `/debug` 看到實際的欄位標題與按鈕文字。萬一推測不中，那份
現場就是把選擇器改對所需要的全部資訊。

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
想看瀏覽器實際在做什麼，把 `scraper/browser.py` 裡的 `--headless=new` 那行註解掉。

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
| `SECRET_KEY` | 自動生成並存檔 | Flask cookie 簽章。沒設的話第一次啟動會生一把存進 `PROFILE_DIR` 沿用；`PROFILE_DIR` 沒掛 Volume 時重新部署仍會換 key（＝所有人被登出），要避免就設固定值 |
| `MAX_SESSIONS` | `3` | 同時最多幾個人在跑。每顆 Chrome 約吃 300–500MB，照方案記憶體調 |
| `IDLE_TIMEOUT` | `900` | 幾秒沒動靜就回收瀏覽器（預設 15 分鐘） |
| `PROFILE_DIR` | 系統暫存區 | 各帳號的瀏覽器 profile 放哪。**掛 Volume 指到這裡**，重新部署後就不必再驗一次碼 |
| `PORT` | `8080` | Zeabur 會自動注入 |

## 為什麼不會一直要求輸入驗證碼

ISM 的「記住這台裝置」存在瀏覽器 profile 的 cookie／localStorage 裡。早期版本
每個 session 都開全新的暫存 profile、用完刪掉，等於每次都是一台新裝置，所以
每次都要重新驗證。

現在改成**每個帳號一個持久 profile**，資料夾名稱是帳號的 SHA-256 前 24 碼
（不把帳號原文寫進路徑）。同一個人再登入就沿用自己那顆，ISM 認得就不再問。

兩個必要的限制：

- **不同帳號絕不共用**，否則 A 會直接拿到 B 的登入身分。
- **同一個帳號同時只能有一個工作**在用那顆 profile。兩個 Chrome 共開同一個
  user-data-dir 會壞掉，所以第二個同時進來的工作會退回用暫存 profile
  （那次要重驗一次碼，但不會弄壞任何東西）。

profile 預設放在系統暫存區，容器重新部署就沒了（部署後第一次要重驗）。
想跨部署保留就掛 Volume 並設 `PROFILE_DIR`。

**這是安全性上的取捨**：伺服器磁碟上會留著使用者的 ISM 登入 cookie。密碼
仍然不落地，但拿到那個資料夾的人可以冒用該帳號的登入狀態。用 Volume 保存
時尤其要留意這點。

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
