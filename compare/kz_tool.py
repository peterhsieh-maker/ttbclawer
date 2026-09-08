"""採購物流部：華航庫存彙整。

原本是桌機上的 華航庫存彙整.vbs（原檔留在同一個資料夾當對照）：華航五個倉的
原始 .xls 放進同一個資料夾、雙擊、輸入日期，旁邊生出「華航庫存-日期.xlsx」——
一個檔、五張工作表，每張只留 12 個數量欄，把 19 個金額／單價／管制欄拿掉。
搬上網之後五個檔由使用者上傳、結果直接回傳，伺服器不留檔。

跟 VBS 的差異只有兩處，都不影響數字：

- 欄位改用標題名稱挑，不是寫死第幾欄。VBS 固定取 31 欄裡的第 1、2、3、6、8、
  9、11、15、17、18、19、27 欄；這裡以標題列找同樣那 12 個欄名。華航哪天在
  中間插一欄，VBS 會默默錯位、這裡照樣對；欄位真的不見了就直接說缺哪個。
- 檔案靠內容認，不靠檔名。VBS 要求檔名固定為 TPEKSCI.xls 等五個；這裡看
  SITA_CODE 欄的值判斷是哪個倉（每一列都寫著倉別代碼），檔名叫什麼都可以，
  認不出來時才退回看檔名。
"""

import io
from pathlib import PurePath

import pandas as pd

FILES_LABEL = "華航五個倉的原始檔"
OUTPUT_PREFIX = "華航庫存-"

# 五個倉，同時也是輸出工作表的順序與名稱（跟 com_tool 讀「華航庫存」時認的
# 五個欄名相同 —— 這個工具的輸出就是那個工具的輸入）
WAREHOUSES = ("TPEKSCI", "TPEKNCP", "TSAKNCI", "KHHKNCI", "RMQKNCI")

# 保留的 12 欄，依輸出順序。VBS 的對照：
# 1=SITA_CODE 2=PART_NO 3=PRE_QTY 6=RC_QTY 8=AL_IN_QTY 9=AL_OUT_QTY
# 11=CS_QTY 15=TR_QTY 17=END_STO_QTY 18=END_FLO_QTY 19=END_TTL_QTY 27=ENG_NAME
KEEP_COLUMNS = (
    "SITA_CODE", "PART_NO", "PRE_QTY", "RC_QTY", "AL_IN_QTY", "AL_OUT_QTY",
    "CS_QTY", "TR_QTY", "END_STO_QTY", "END_FLO_QTY", "END_TTL_QTY", "ENG_NAME",
)

# 標題列最多往下找幾列。原始檔的標題就在第 1 列，給到 10 是留餘裕，不是需要
HEADER_SEARCH_ROWS = 10


class KzInputError(Exception):
    """上傳的檔案不符預期。訊息會原樣顯示給使用者，所以要講人話。"""


def output_name(date_str: str) -> str:
    """輸出檔名；date_str 已是 8 碼 YYYYMMDD（由呼叫端驗過）。"""
    return f"{OUTPUT_PREFIX}{date_str}.xlsx"


def _read(data: bytes, what: str) -> pd.DataFrame:
    """整張表以無標題方式讀進來；.xls／.xlsx 由 pandas 依內容自動選引擎。"""
    try:
        return pd.read_excel(io.BytesIO(data), header=None, dtype=object)
    except Exception as e:
        raise KzInputError(f"讀取「{what}」失敗：{e}") from e


def _locate_header(raw: pd.DataFrame, what: str) -> pd.DataFrame:
    """找出標題列、只留 12 個保留欄，回傳標題列以下的資料。"""
    for i in range(min(HEADER_SEARCH_ROWS, len(raw))):
        cells = [str(v).strip() if pd.notna(v) else "" for v in raw.iloc[i]]
        if all(c in cells for c in KEEP_COLUMNS):
            body = raw.iloc[i + 1:].copy()
            body.columns = cells
            # 同名欄位（例如兩個空白欄）只留第一個，避免 body["X"] 拿到 DataFrame
            body = body.loc[:, ~body.columns.duplicated()]
            return body[list(KEEP_COLUMNS)].reset_index(drop=True)
    # 找不到整組時，把離得最近的那一列拿出來講缺了誰，比「找不到標題」有用
    best_missing = list(KEEP_COLUMNS)
    for i in range(min(HEADER_SEARCH_ROWS, len(raw))):
        cells = {str(v).strip() for v in raw.iloc[i] if pd.notna(v)}
        missing = [c for c in KEEP_COLUMNS if c not in cells]
        if len(missing) < len(best_missing):
            best_missing = missing
    raise KzInputError(
        f"「{what}」找不到標題列，缺少欄位：{'、'.join(best_missing)}。"
        "請確認上傳的是華航原始庫存檔。"
    )


def _clip_to_last_code(body: pd.DataFrame) -> pd.DataFrame:
    """只留到 SITA_CODE 最後一個有值的列為止。

    VBS 用第 1 欄（SITA_CODE）往上找最後一列來決定範圍，尾端只有其他欄有
    東西的雜訊列不會進輸出；中間 SITA_CODE 空白的列則照樣保留。這裡照做。
    """
    has_code = body["SITA_CODE"].notna()
    if not has_code.any():
        return body.iloc[0:0]
    return body.iloc[: has_code[has_code].index[-1] + 1]


def _warehouse_of(body: pd.DataFrame, filename: str) -> str:
    """判斷這份檔是哪個倉：先看 SITA_CODE 的值，認不出來再看檔名。"""
    codes = body["SITA_CODE"].dropna()
    first = str(codes.iloc[0]).strip().upper() if len(codes) else ""
    if first in WAREHOUSES:
        return first
    stem = PurePath(filename).stem.strip().upper()
    if stem in WAREHOUSES:
        return stem
    seen = f"SITA_CODE 第一筆是「{first}」" if first else "SITA_CODE 欄是空的"
    raise KzInputError(
        f"「{filename}」認不出是哪個倉：{seen}，檔名也不是 {'／'.join(WAREHOUSES)} 之一。"
    )


def _tidy(v):
    """整數值的浮點數寫回整數（xlrd 讀 .xls 的數字一律是 float，3 會變 3.0）。

    VBS 是 Excel 對 Excel 直接搬值，輸出裡是 3 不是 3.0；這裡對齊。
    文字、空值原樣保留 —— VBS 不清空白也不補值，這裡也不做。
    """
    if isinstance(v, float):
        if pd.isna(v):
            return None
        if v.is_integer():
            return int(v)
    return v


def load(data: bytes, filename: str) -> tuple[str, pd.DataFrame]:
    """讀一份原始檔，回傳 (倉別代碼, 只含 12 欄的資料)。"""
    body = _locate_header(_read(data, filename), filename)
    body = _clip_to_last_code(body)
    code = _warehouse_of(body, filename)
    return code, body.map(_tidy)


def merge(files: list[tuple[str, bytes]]) -> tuple[bytes, int]:
    """五個原始檔 → 一個 xlsx（五張工作表），回傳 (xlsx 內容, 資料總列數)。

    files 是 (檔名, 內容) 的清單，順序不拘；輸出工作表固定照 WAREHOUSES 排。
    """
    if not files:
        raise KzInputError(f"請選擇「{FILES_LABEL}」。")

    frames: dict[str, pd.DataFrame] = {}
    names: dict[str, str] = {}
    for filename, data in files:
        code, body = load(data, filename)
        if code in frames:
            raise KzInputError(
                f"{code} 上傳了兩次（「{names[code]}」與「{filename}」），請確認選到的檔案。"
            )
        frames[code] = body
        names[code] = filename

    missing = [w for w in WAREHOUSES if w not in frames]
    if missing:
        raise KzInputError(
            f"缺少 {len(missing)} 個倉的原始檔：{'、'.join(missing)}。"
            f"五個都要有（已收到：{'、'.join(w for w in WAREHOUSES if w in frames)}）。"
        )

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        for code in WAREHOUSES:
            frames[code].to_excel(writer, sheet_name=code, index=False)

    return buf.getvalue(), sum(len(frames[w]) for w in WAREHOUSES)
