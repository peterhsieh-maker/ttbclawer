"""採購物流部：虎航海關報表 vs ERP 庫存比對。

兩份報表上傳進來、在記憶體裡算完直接回傳 xlsx，伺服器不留檔（跟 com_tool 一樣）。

ERP 的品號要先換成虎航那邊的「物料代碼」才對得起來，規則有三種：
    末尾是 A  → A 前面那五碼          08-NM00-00079A → 00079（前導 0 要保住）
    末尾是 B  → B 前面那五碼          02-MT00-10356B → 10356，但品名寫「贈品」的不算
    末尾 C+四碼 → 原樣                05-CI00-C0002  → C0002
其餘（F0042 之類的雜項）不在比對範圍，直接略過。
A 跟 B 是同一品項的兩個批次（10356A＋10356B 才等於虎航的 10356），轉成同一碼後
在比對時加總。

數量取 ERP 報表裡每個品號底下的「小計:」列 —— 一個品號可能有兩列庫別
（華膳-IT、高廚-IT），小計才是加總後的數。
"""

import io
import re

import pandas as pd
from openpyxl.styles import Font

ERP_LABEL = "ERP 庫存表"
TIGER_LABEL = "虎航海關報表"
OUTPUT_NAME = "虎航ERP比對.xlsx"
DIFF_COLUMN = "差異(ERP－虎航)"

RED = Font(color="FFFF0000")

ERP_COLUMNS = ("品號", "品名", "庫別", "庫存數量")
TIGER_COLUMNS = ("物料代碼", "品名", "期末量")

# 標題列最多往下找幾列。ERP 報表的抬頭佔三列，給到 30 是留餘裕，不是需要
HEADER_SEARCH_ROWS = 30


class TigerInputError(Exception):
    """上傳的檔案不符預期。訊息會原樣顯示給使用者，所以要講人話。"""


def _read(data: bytes, what: str) -> pd.DataFrame:
    """整張表以無標題方式讀進來；.xls／.xlsx 由 pandas 依內容自動選引擎。"""
    try:
        return pd.read_excel(io.BytesIO(data), header=None, dtype=object)
    except Exception as e:
        raise TigerInputError(f"讀取「{what}」失敗：{e}") from e


def _locate_header(raw: pd.DataFrame, columns, what: str) -> pd.DataFrame:
    """找出標題列、把它設成欄名，回傳標題列以下的資料。

    不寫死「第 4 列」：報表抬頭多一列少一列都不該讓整個比對壞掉。
    找不到就直接說缺哪些欄位，比 KeyError 有用得多。
    """
    for i in range(min(HEADER_SEARCH_ROWS, len(raw))):
        cells = [str(v).strip() if pd.notna(v) else "" for v in raw.iloc[i]]
        if all(c in cells for c in columns):
            body = raw.iloc[i + 1:].copy()
            body.columns = cells
            # 同名欄位（例如兩個空白欄）只留第一個，避免後面 df["品名"] 拿到 DataFrame
            body = body.loc[:, ~body.columns.duplicated()]
            return body.reset_index(drop=True)
    raise TigerInputError(
        f"「{what}」前 {HEADER_SEARCH_ROWS} 列找不到同時含有 "
        f"{'、'.join(columns)} 的標題列。請確認上傳的檔案是否正確。"
    )


def _clean_text(v):
    return v.strip() if isinstance(v, str) else v


def _material_code(v) -> str | None:
    """虎航的物料代碼正規化成字串。

    原始 .xls 裡是文字「00039」；但若有人先用 Excel 另存成 xlsx，這欄很容易被
    轉成數字 39，前導 0 就掉了。這裡把整數型的值補回五碼，不然整批對不到。
    """
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    if isinstance(v, str):
        s = v.strip()
        return s or None
    if isinstance(v, (int, float)) and float(v).is_integer():
        return str(int(v)).zfill(5)
    return str(v).strip() or None


def _ttb_code(code: str, name) -> str | None:
    """ERP 品號 → 虎航物料代碼；不屬於 A／B／C 三型的回 None。"""
    tail = code.rsplit("-", 1)[-1]
    if code.endswith("A"):
        return code[-6:-1]
    if code.endswith("B"):
        # 贈品（品名裡就這樣寫）不在海關報表裡，算進去只會製造假差異
        return None if "贈品" in str(name) else code[-6:-1]
    if re.fullmatch(r"C\d{4}", tail):
        return tail
    return None


def _to_int(s: pd.Series, what: str, column: str) -> pd.Series:
    num = pd.to_numeric(s, errors="coerce")
    bad = s[num.isna()]
    if len(bad):
        sample = "、".join(str(v) for v in bad.head(3))
        raise TigerInputError(
            f"「{what}」的「{column}」有 {len(bad)} 筆不是數字（例如：{sample}）。"
        )
    return num.astype(int)


# ---------- ERP ----------


def load_erp(data: bytes) -> pd.DataFrame:
    """回傳欄位：品號（轉換後）、原品號、品名、庫存數量。只含 A／B／C 三型。"""
    df = _locate_header(_read(data, ERP_LABEL), ERP_COLUMNS, ERP_LABEL)

    df["品號"] = df["品號"].map(_clean_text)
    df["庫別"] = df["庫別"].map(_clean_text)

    # 品項列的品號含「-」；小計列品號是空的、庫別欄寫「小計:」。
    # 把品號、品名往下填，小計列就會帶著它上面那個品項的品號 ——
    # 「類別: … 合計:」那種列也會被填到，但它們不是小計列，下一步就被篩掉。
    is_item = df["品號"].astype(str).str.contains("-", regex=False) & df["品號"].notna()
    is_subtotal = df["庫別"].astype(str).str.startswith("小計")
    filled = df[["品號", "品名"]].where(is_item).ffill()

    subtotals = df[is_subtotal].copy()
    subtotals["品號"] = filled.loc[is_subtotal, "品號"]
    subtotals["品名"] = filled.loc[is_subtotal, "品名"]

    # 每個品項都必須有自己的小計列，否則那個品項會無聲消失在結果裡。
    # 這是報表格式改了的訊號，要停下來講，不能將就。
    item_codes = set(df.loc[is_item, "品號"])
    subtotal_codes = set(subtotals["品號"].dropna())
    missing = sorted(item_codes - subtotal_codes)
    if missing:
        raise TigerInputError(
            f"「{ERP_LABEL}」有 {len(missing)} 個品號底下找不到「小計:」列"
            f"（例如：{'、'.join(missing[:3])}）。請確認報表格式沒有變。"
        )
    orphan = subtotals["品號"].isna() | ~subtotals["品號"].astype(str).str.contains("-", regex=False)
    if orphan.any():
        raise TigerInputError(f"「{ERP_LABEL}」有 {int(orphan.sum())} 列「小計:」找不到對應的品號。")

    subtotals["庫存數量"] = _to_int(subtotals["庫存數量"], ERP_LABEL, "庫存數量（小計列）")

    out = pd.DataFrame(
        {
            "品號": [
                _ttb_code(c, n) for c, n in zip(subtotals["品號"], subtotals["品名"])
            ],
            "原品號": subtotals["品號"],
            "品名": subtotals["品名"],
            "庫存數量": subtotals["庫存數量"],
        }
    )
    return out.dropna(subset=["品號"]).reset_index(drop=True)


# ---------- 虎航 ----------


def load_tiger(data: bytes) -> pd.DataFrame:
    """回傳欄位：物料代碼、品名、期末量。"""
    df = _locate_header(_read(data, TIGER_LABEL), TIGER_COLUMNS, TIGER_LABEL)
    df["物料代碼"] = df["物料代碼"].map(_material_code)
    df = df.dropna(subset=["物料代碼"]).copy()  # 報表尾端的空白列
    df["期末量"] = _to_int(df["期末量"], TIGER_LABEL, "期末量")
    return df[list(TIGER_COLUMNS)].reset_index(drop=True)


# ---------- 比對 ----------


def compare(erp_bytes: bytes, tiger_bytes: bytes) -> tuple[bytes, int]:
    """比對 ERP 與虎航海關報表，回傳 (xlsx 內容, 比對結果筆數)。"""
    erp = load_erp(erp_bytes)
    tiger = load_tiger(tiger_bytes)

    # 同一個物料代碼在單邊出現不只一次時（10356A 與 10356B 就是），數量相加、
    # 品名取第一個 —— 比對的單位是物料代碼，加總才是那個代碼真正的庫存。
    erp_sum = (
        erp.groupby("品號", sort=False)
        .agg(品名=("品名", "first"), ERP庫存=("庫存數量", "sum"))
        .reset_index()
    )
    tiger_sum = (
        tiger.groupby("物料代碼", sort=False)["期末量"].sum().rename("虎航庫存").reset_index()
    )

    # inner join：只列兩邊都有的品項（這是使用者定的範圍）
    result = erp_sum.merge(tiger_sum, left_on="品號", right_on="物料代碼", how="inner")
    result[DIFF_COLUMN] = result["ERP庫存"] - result["虎航庫存"]
    result = (
        result[["品號", "品名", "ERP庫存", "虎航庫存", DIFF_COLUMN]]
        .sort_values("品號")
        .reset_index(drop=True)
    )

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        erp.to_excel(writer, sheet_name="ERP庫存", index=False)
        tiger.to_excel(writer, sheet_name="虎航庫存", index=False)
        result.to_excel(writer, sheet_name="比對結果", index=False)
        _paint_negative(writer.sheets["比對結果"], result.columns.get_loc(DIFF_COLUMN) + 1)

    return buf.getvalue(), len(result)


def _paint_negative(ws, column: int) -> None:
    """差異欄小於 0 的儲存格字體改紅色（ERP 比虎航少的，一眼就要看到）。

    第 1 列是標題，資料從第 2 列起。用字體顏色而不是數字格式的 [Red]：
    使用者要的是「字是紅的」，字體顏色在任何 Excel／試算表軟體開起來都一樣。
    """
    for row in range(2, ws.max_row + 1):
        cell = ws.cell(row=row, column=column)
        if isinstance(cell.value, (int, float)) and cell.value < 0:
            cell.font = RED
