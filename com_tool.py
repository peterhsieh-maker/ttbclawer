"""採購物流部：華航 CI／KZ 庫存比對。

原本是桌機上的 Com.exe —— 把三個 Excel 放在同一個資料夾、雙擊、旁邊生出
CI_KZ比對.xlsx。搬上網之後檔案由使用者上傳、結果直接回傳，伺服器不留檔。

計算過程與 Com.exe 逐行一致（含幾個看起來奇怪但刻意保留的地方，見註解）。
改動有三處：讀寫改成走記憶體；事先檢查欄位、把 KeyError 換成看得懂的中文
訊息（這兩處不影響數字）；以及 code 欄先清掉前後空白／換行再比對 —— 這處
會影響數字，但只在來源檔本身髒掉時：2026-08 對照表混進過「\nXG0375」，
跟華航那邊乾淨的「XG0375」對不起來，同一品項被拆成兩列假差異。
"""

import io

import pandas as pd

ERP_LABEL = "ERP 庫存表"
MAP_LABEL = "TTB code & CI code 對照表格"
KZ_LABEL = "華航庫存"

# ERP 那側的庫別名稱 ←→ 華航庫存(KZ)那側的欄位。四個地點兩兩相減就是差異。
KZ_COLUMNS = ("TPEKSCI", "TPEKNCP", "TSAKNCI", "KHHKNCI", "RMQKNCI")
# (ERP 庫別名稱, KZ 來源欄, 輸出時的 KZ 欄名, 差異欄名)
# 台北那列的欄名在輸出時從「桃園KZ」改叫「台北KZ」—— 沿用 Com.exe 的用字。
LOCATIONS = (
    ("華膳-CI", "桃園KZ", "台北KZ", "差異台北"),
    ("CI-松山", "松山KZ", "松山KZ", "差異松山"),
    ("CI-高雄", "高雄KZ", "高雄KZ", "差異高雄"),
    ("CI-台中", "台中KZ", "台中KZ", "差異台中"),
)

OUTPUT_NAME = "CI_KZ比對.xlsx"


class ComInputError(Exception):
    """上傳的檔案不符預期。訊息會原樣顯示給使用者，所以要講人話。"""


def _read(data: bytes, what: str, **kwargs) -> pd.DataFrame:
    try:
        return pd.read_excel(io.BytesIO(data), **kwargs)
    except Exception as e:
        raise ComInputError(f"讀取「{what}」失敗：{e}") from e


def _strip_codes(s: pd.Series) -> pd.Series:
    """清掉 code 前後的空白／換行（實際發生過：對照表混進「\nXG0375」）。

    只動字串；數字與空值原樣保留，後面靠 NaN 判斷「對不到」的邏輯才不會被
    「nan」字串污染。
    """
    return s.map(lambda v: v.strip() if isinstance(v, str) else v)


def _require(df: pd.DataFrame, columns, what: str, where: str) -> None:
    """缺欄位就直接說缺哪些。

    不先檢查的話，錯誤會以 pandas 的 KeyError 形式在計算中途爆出來，使用者
    看到的是一串英文欄名，分不出是自己上傳錯檔案還是系統壞了。
    """
    missing = [c for c in columns if c not in df.columns]
    if missing:
        raise ComInputError(
            f"「{what}」{where}缺少欄位：{'、'.join(missing)}。請確認上傳的檔案是否正確。"
        )


def compare(erp_bytes: bytes, mapping_bytes: bytes, kz_bytes: bytes) -> tuple[bytes, int]:
    """比對 ERP 與華航庫存，回傳 (xlsx 內容, 比對結果筆數)。"""

    # ---------- 一、ERP 庫存 ----------
    # header=3：前三列是報表抬頭，第四列才是欄位名稱
    df = _read(erp_bytes, ERP_LABEL, header=3)
    _require(df, ["品號", "庫別", "庫別名稱", "庫存數量"], ERP_LABEL, "第 4 列的標題")

    df.dropna(subset=["品號"], inplace=True)
    # 品號尾巴若黏了換行，下面的 endswith／取末碼全會歪掉，先清
    df["品號"] = _strip_codes(df["品號"])
    # 只留品號含「-」的列：那才是商品，其餘是小計、分隔列之類的雜訊
    df = df[df["品號"].astype(str).str.contains("-")].copy()

    # 品號結尾是 A 的話，TTB code 取倒數第 6~2 碼（去掉尾巴那個 A）；否則取末五碼
    ends_with_a = df["品號"].astype(str).str.endswith("A")
    code_ttb = df["品號"].astype(str).str[-6:-1].where(
        ends_with_a, df["品號"].astype(str).str[-5:]
    )
    df.insert(df.columns.get_loc("品號") + 1, "CODE_TTB", code_ttb)
    df.drop(columns=["庫別"], inplace=True)

    # ---------- 二、TTB code ←→ CI code 對照表 ----------
    mapping = _read(
        mapping_bytes, MAP_LABEL,
        sheet_name="細項", header=None, usecols=[0, 1],
        names=["CODE_TTB", "CODE_CI"],
    )
    # 先清空白再過濾：帶換行的 code（如「\n30135」）過不了下面的 regex，
    # 整列會被當雜訊丟掉，品項就悄悄從比對裡消失
    mapping["CODE_TTB"] = _strip_codes(mapping["CODE_TTB"])
    mapping["CODE_CI"] = _strip_codes(mapping["CODE_CI"])
    # 對照表夾雜標題、說明列，只留 code 長得像 code 的
    mapping = mapping[mapping["CODE_TTB"].astype(str).str.match("^[A-Za-z0-9]+$")].copy()
    mapping["CODE_TTB"] = mapping["CODE_TTB"].astype(str)

    df = df.merge(mapping, on="CODE_TTB", how="left")

    # 對得到 CI code 的才進樞紐：CODE_CI × 庫別名稱 → 庫存數量小計
    erp_pivot = (
        df.dropna(subset=["CODE_CI"])
        .groupby(["CODE_CI", "庫別名稱"])["庫存數量"]
        .sum()
        .unstack(fill_value=0)
        .reset_index()
    )
    erp_pivot.columns.name = None
    # 某個庫別這批完全沒有庫存時 unstack 不會生出那一欄，補 0 才不會在下面 KeyError
    for ci_col, _, _, _ in LOCATIONS:
        if ci_col not in erp_pivot.columns:
            erp_pivot[ci_col] = 0

    # ---------- 三、華航庫存（KZ） ----------
    # 讀兩次是刻意的：原樣那份要原封不動寫進輸出的「KZ庫存」分頁，
    # skiprows=1 那份（真正的欄位名稱在第 2 列）才拿來計算。
    df_kz_raw = _read(kz_bytes, KZ_LABEL, sheet_name="總表")
    df_kz = _read(kz_bytes, KZ_LABEL, sheet_name="總表", skiprows=1)
    _require(df_kz, ["CI Code", *KZ_COLUMNS], KZ_LABEL, "「總表」第 2 列的標題")

    df_kz = df_kz[["CI Code", *KZ_COLUMNS]].copy()
    df_kz["CI Code"] = _strip_codes(df_kz["CI Code"])
    df_kz[list(KZ_COLUMNS)] = (
        df_kz[list(KZ_COLUMNS)].apply(pd.to_numeric, errors="coerce").fillna(0)
    )

    df_kz["桃園KZ"] = df_kz["TPEKSCI"] + df_kz["TPEKNCP"]  # 桃園兩個倉要相加
    df_kz["松山KZ"] = df_kz["TSAKNCI"]
    df_kz["高雄KZ"] = df_kz["KHHKNCI"]
    df_kz["台中KZ"] = df_kz["RMQKNCI"]
    df_kz = df_kz[["CI Code", "桃園KZ", "松山KZ", "高雄KZ", "台中KZ"]].rename(
        columns={"CI Code": "CODE_CI"}
    )

    # ---------- 四、比對 ----------
    # outer join：只在其中一邊出現的品項也要看得到（那通常正是要查的差異）
    result = pd.merge(erp_pivot, df_kz, on="CODE_CI", how="outer").fillna(0)

    out = pd.DataFrame()
    out["CI Code"] = result["CODE_CI"]
    for ci_col, kz_src, kz_col, diff_col in LOCATIONS:
        out[ci_col] = result[ci_col].astype(int)
        out[kz_col] = result[kz_src].astype(int)
        out[diff_col] = out[ci_col] - out[kz_col]

    out = out.sort_values("CI Code").reset_index(drop=True)

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="ERP庫存", index=False)
        df_kz_raw.to_excel(writer, sheet_name="KZ庫存", index=False)
        out.to_excel(writer, sheet_name="比對結果", index=False)

    return buf.getvalue(), len(out)
