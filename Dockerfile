# 自己裝 Chrome 的版本。比起讓 Zeabur 自動偵測 selenium 幫你備環境，這樣多幾行，
# 但換到「gunicorn 一定只開 1 個 worker」這件事的保證 —— session 存在 process
# 記憶體裡，多開一個 worker 就會出現「在 A 登入、進度打到 B」的靈異逾時。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CHROME_BIN=/usr/bin/chromium \
    CHROMEDRIVER_PATH=/usr/bin/chromedriver

# chromium-driver 版本由 Debian 保證與 chromium 相符，不必在執行期上網抓驅動。
# fonts-noto-cjk 是必要的：少了它，headless Chrome 裡的中文會變成一堆方框，
# 而這個站的表格欄位（裝載表編號、出庫日期）就是靠讀文字比對的。
RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        chromium-driver \
        fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8080

# -w 1：session 狀態在記憶體，只能有一個 worker。
# --threads 8：讓多個使用者同時操作（實際同時開幾顆 Chrome 由 MAX_SESSIONS 控制）。
# --timeout 300：登入那幾個 request 會等 Selenium，預設 30 秒會被砍掉。
CMD ["sh", "-c", "gunicorn -w 1 --threads 8 --timeout 300 -b 0.0.0.0:${PORT:-8080} app:app"]
