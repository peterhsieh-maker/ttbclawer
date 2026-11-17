# -*- coding: utf-8 -*-
"""在自己的電腦上跑同業比價爬蟲，產出跟網站上一模一樣的檔案。

存在的理由只有一個：新光三越會擋雲端機房的 IP（見 README），所以它已經
從網站上拿掉了 —— 但從公司網路跑完全正常，同一支解析程式、同樣四種
header 組合，實測都是 200。**新光現在只有這條路可以抓。**

用的是 market/ 底下同一批爬蟲與同一套 xlsx 輸出，不是另外寫一份，所以
不會出現「網站抓的跟本機抓的不一樣」這種事。

用法（在 web 資料夾裡）：

    .\\.venv\\Scripts\\python.exe -m market.local              全部四站
    .\\.venv\\Scripts\\python.exe -m market.local skm          只跑新光
    .\\.venv\\Scripts\\python.exe -m market.local skm eva      跑指定幾站
    .\\.venv\\Scripts\\python.exe -m market.local -o D:\\報表   指定輸出資料夾
"""

import argparse
import sys
import threading
import time
from datetime import date
from pathlib import Path

from . import ALL_KEYS, SOURCES, WEB_KEYS, Reporter, output_name, to_xlsx
from .jobs import SourceState


def _fix_console() -> None:
    """Windows 終端機預設是 cp950，中文品名會直接讓 print 拋 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


class _Ticker:
    """每兩秒印一行進度。

    長榮／星宇是逐一問 146、127 個品牌，爬蟲本身只在頭尾各記一次 log，
    中間好幾分鐘完全沒有輸出 —— 看起來就像當掉了。
    """

    def __init__(self, label: str, state: SourceState):
        self.label, self.state = label, state
        # \r 只有在真的終端機上才會「原地覆寫」。導向檔案或被別的程式收走時，
        # 每一次更新都會原封不動留下來，跑一輪就是幾百行垃圾。
        self.tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=3)
        if self.tty:
            sys.stdout.write("\r" + " " * 78 + "\r")  # 擦掉進度行，換完成訊息上場
            sys.stdout.flush()

    def _loop(self):
        started = time.monotonic()
        # 不是終端機就別一直刷；隔久一點、各自成行，導向檔案時才讀得下去
        interval = 2 if self.tty else 20
        while not self._stop.wait(interval):
            s = self.state
            elapsed = int(time.monotonic() - started)
            bar = f"{s.done}/{s.total} ({int(s.done / s.total * 100)}%)" if s.total else "準備中"
            line = f"    {self.label}  {bar}　已抓 {s.rows} 筆　{elapsed}s"
            if self.tty:
                sys.stdout.write(f"\r{line}   ")
                sys.stdout.flush()
            else:
                print(line, flush=True)


def run_one(key: str, outdir: Path, day: date) -> tuple[bool, str]:
    """跑一個來源並寫檔。回傳 (成功嗎, 說明)。"""
    src = SOURCES[key]
    state = SourceState(key=key)
    started = time.monotonic()

    print(f"\n=== {src.label} ===")
    rep = Reporter(state, lambda line: print(f"  {line}"), lambda: False)

    try:
        with _Ticker(src.label, state):
            rows = src.crawl(rep)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"

    if not rows:
        return False, "沒有抓到任何商品"

    path = outdir / output_name(src, day)
    path.write_bytes(to_xlsx(rows, src.columns, src.numeric, sheet_title=src.label))
    detail = f"{len(rows)} 筆 -> {path}（{time.monotonic() - started:.0f} 秒）"
    if state.warning:
        # 檔案有產出但資料不完整，要在最後的總結裡看得到
        detail += f"　⚠ 資料不完整：{state.warning}"
    return True, detail


def main(argv=None) -> int:
    _fix_console()
    parser = argparse.ArgumentParser(
        prog="python -m market.local",
        description="在本機跑同業比價爬蟲，產出跟網站上一樣的 xlsx。",
    )
    local_only = [k for k in ALL_KEYS if k not in WEB_KEYS]
    parser.add_argument(
        "sources", nargs="*",
        help=(f"要跑哪幾站，可多選：{'、'.join(ALL_KEYS)}。不指定就全部跑。"
              + (f"（{'、'.join(local_only)} 只能在本機跑）" if local_only else "")),
    )
    parser.add_argument("-o", "--outdir", default=".", help="輸出資料夾（預設為目前位置）")
    args = parser.parse_args(argv)

    unknown = [s for s in args.sources if s not in SOURCES]
    if unknown:
        parser.error(
            f"不認識的來源：{'、'.join(unknown)}。可用的是：{'、'.join(ALL_KEYS)}"
        )
    keys = [k for k in ALL_KEYS if k in args.sources] or list(ALL_KEYS)

    outdir = Path(args.outdir).expanduser().resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    day = date.today()

    print(f"輸出到 {outdir}")
    print(f"要跑：{'、'.join(SOURCES[k].label for k in keys)}")

    results = []
    for key in keys:
        try:
            results.append((key, *run_one(key, outdir, day)))
        except KeyboardInterrupt:
            print("\n已中斷。")
            return 130
        print(f"  {'完成' if results[-1][1] else '失敗'}：{results[-1][2]}")

    print("\n" + "=" * 66)
    for key, ok, detail in results:
        print(f"  {'OK  ' if ok else 'FAIL'}  {SOURCES[key].label:6} {detail}")
    failed = [k for k, ok, _ in results if not ok]
    if failed:
        print(f"\n{len(failed)} 個來源失敗。")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
