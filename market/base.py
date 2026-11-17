"""同業比價爬蟲的共用骨架：進度回報、輸出 xlsx、錯誤型別。

四個站的爬法完全不同（有的解析內嵌 JSON、有的打 API、有的爬 HTML），
但對外都長成同一個樣子：`crawl(rep) -> list[dict]`，過程中用 rep 回報進度。
"""

import io

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter


class SourceError(RuntimeError):
    """來源站台的結構跟預期不合 —— 版型改了、API 換了、或整站掛了。

    跟一般的例外分開，是因為這種錯誤要照原樣講給使用者聽（「昇恆昌的商品
    區塊找不到了」），而不是丟一句 AttributeError 讓人不知道發生什麼事。
    """


# 對方明確把我們擋下來的狀態碼。這幾種跟「解析失敗」是完全不同的兩件事，
# 講錯的代價很實際：報成「版型改版」會讓人去讀 HTML 找選擇器，但真正要
# 處理的是連線來源。
BLOCK_STATUSES = (401, 403, 406, 429)

# 逐一問品牌的那兩站（長榮、星宇）連續被擋幾個就整站收手。單獨一個被擋多半是
# 一時的限流，跳過那個品牌繼續；連續好幾個就是整個來源被擋了，再打只是白等。
BLOCK_STREAK_LIMIT = 3


class BlockedError(SourceError):
    """對方照來源把我們擋下來了（狀態碼在 BLOCK_STATUSES 裡）。

    四個站都用同一套判斷：被擋就立刻停手、不重試、不再打其餘的分類或品牌 ——
    照 IP 擋的話後面只會一路擋到底，多打只是白等，也多惹對方一次。
    """

    def __init__(self, site: str, status: int, key: str = ""):
        super().__init__(blocked_message(site, status, key))
        self.status = status


def http_status(exc) -> int | None:
    """從 requests 的例外裡取出 HTTP 狀態碼；不是 HTTP 錯誤就回 None。"""
    resp = getattr(exc, "response", None)
    return getattr(resp, "status_code", None)


def check_blocked(site: str, status: int | None, key: str = "") -> None:
    """狀態碼屬於「被擋下」那一類就丟 BlockedError，其餘什麼都不做。"""
    if status in BLOCK_STATUSES:
        raise BlockedError(site, status, key)


def blocked_message(site: str, status: int, key: str = "") -> str:
    """被擋時要講的話。

    重點是給一條真的走得通的路。只說「被擋了」等於把問題丟回去 —— 對方是
    照來源 IP 擋的，使用者在網頁上再按幾次都不會變。從公司網路跑本機那支
    才是當下唯一有效的辦法。
    """
    cmd = f"python -m market.local {key}".rstrip()
    return (
        f"{site}擋下了這台伺服器的連線（HTTP {status}）。這不是版型改版 —— "
        "同一支程式從公司網路仍然抓得到，代表對方是依來源 IP 擋的"
        "（雲端機房的 IP 常被列進名單），改 headers、重試都沒有用。"
        f"請改在公司電腦的 web 資料夾裡跑：{cmd}"
    )


class Reporter:
    """爬蟲回報進度用。

    四個站的「一個單位」意思不一樣（新光、昇恆昌是分類，長榮、星宇是品牌），
    但對進度條來說都一樣：總共幾個、跑完幾個、目前累積幾筆。

    state 是外面那個 SourceState，這裡直接寫進去 —— 前端每 2 秒輪詢一次，
    讀到的就是當下的數字，不必等 crawl() 回來。
    """

    def __init__(self, state, log, should_stop):
        self._state = state
        self._log = log
        self._should_stop = should_stop

    def log(self, message: str) -> None:
        self._log(message)

    def warn(self, message: str) -> None:
        """這一站的資料不完整（有分類或品牌沒抓到），但已經到手的照樣會交出去。

        一定要讓使用者在畫面上看得到，不能只留在 log 裡：一個少了一半品牌的
        檔案如果標著「完成」，拿去比價的人不會知道它是殘缺的。
        """
        current = getattr(self._state, "warning", "")
        self._state.warning = f"{current}；{message}" if current else message
        self._log(f"　　⚠ {message}")

    def set_total(self, n: int) -> None:
        self._state.total = n

    def step(self, rows_added: int = 0) -> None:
        """完成一個單位（一個分類／一個品牌）。"""
        self._state.done += 1
        self._state.rows += rows_added

    def add_rows(self, n: int) -> None:
        """單位還沒跑完，但先把已經抓到的筆數算進去（分類內逐頁翻的時候用）。"""
        self._state.rows += n

    def should_stop(self) -> bool:
        """使用者按了停止，或工作已經被回收。爬蟲要在迴圈裡自己看。"""
        return self._should_stop()


def to_xlsx(rows, columns, numeric=(), sheet_title="商品") -> bytes:
    """把 list[dict] 寫成 xlsx bytes。

    numeric 列出哪幾欄要轉成真正的數值。價格留成文字的話，Excel 每一格都會
    掛上「數字以文字形式儲存」的驚嘆號，而且排序會變成字典序 —— 1000 排在
    999 前面，比價時一眼就看錯。其餘欄位一律原樣寫入：商品編號、URL 這種
    東西一轉數值就會掉前導 0。
    """
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title

    ws.append(list(columns))
    for cell in ws[1]:
        cell.font = Font(bold=True)

    numeric = set(numeric)
    for row in rows:
        ws.append([_cell(row.get(c, ""), c in numeric) for c in columns])

    _fit_columns(ws, columns)
    ws.freeze_panes = "A2"  # 幾千列往下捲時，標題列要留在上面

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _cell(value, as_number: bool):
    if not as_number:
        return value
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    # 空字串（站方沒給價）不要變成 0 —— 那會讓「沒有價格」跟「免費」混在一起
    return int(text) if text.isdigit() else text


def _fit_columns(ws, columns) -> None:
    """依內容給個大致的欄寬。URL 那欄放到最寬也沒用，直接壓在上限。"""
    widths = [len(str(c)) for c in columns]
    for row in ws.iter_rows(min_row=2, values_only=True):
        for i, v in enumerate(row):
            if v is not None:
                widths[i] = max(widths[i], len(str(v)))
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = min(max(w + 2, 10), 55)
