# -*- coding: utf-8 -*-
"""在這台電腦上啟動／停止／查看這個網站（伺服器＋Cloudflare 通道）。

    python service.py start        伺服器沒在跑就開、通道沒在跑就開，印出對外網址
    python service.py status       看現在的狀態
    python service.py restart      重啟伺服器（改完程式用這個；通道不動，對外網址不變）
    python service.py stop         只停伺服器
    python service.py stop --all   連通道一起停（下次再開會換一個新的對外網址）

雙擊 start.bat／stop.bat／status.bat 就是在跑這支。

幾個刻意的決定：

- 伺服器跟通道分開管。Cloudflare 的免費通道（quick tunnel）每次啟動網址都會換，
  而雲端門面上的 ISM_EXTERNAL_URL 寫的就是那個網址 —— 所以平常重啟只動伺服器，
  通道能不碰就不碰。
- 靠「誰在聽那個埠」找伺服器，不靠 pid 檔。pid 檔會過期、會被別的程式重複使用；
  埠上是誰一問就知道。
- 有人正在用的時候不停。停掉會讓對方的登入與進度整個消失，所以先講清楚
  有幾個人在線，要硬停得自己加 --force。
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import buildinfo

ROOT = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "8080"))
LOG_DIR = Path(os.environ.get("LOG_DIR") or (ROOT / "logs"))
TUNNEL_STATE = LOG_DIR / "tunnel.json"
TUNNEL_URL_FILE = LOG_DIR / "tunnel_url.txt"

# cloudflared 的 metrics 埠，/quicktunnel 會回報這條通道的網址。沒指定時
# cloudflared 自己從 20241～20245 挑一個；我們開的一律指定，才知道去哪裡問。
_METRICS_ENV = os.environ.get("TUNNEL_METRICS_PORT")
METRICS_PORT = int(_METRICS_ENV or "20241")
# 不是這支程式開的通道（手動下指令開的）落在預設範圍裡，也認得出來
METRICS_PROBE = [METRICS_PORT] if _METRICS_ENV else [METRICS_PORT, *range(20242, 20246)]

IS_WINDOWS = os.name == "nt"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# 本機的請求不要繞去代理（設了 HTTPS_PROXY 的機器上，urllib 預設會把它也送過去）
_local = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _fix_console() -> None:
    """Windows 終端機預設是 cp950，輸出導向檔案時中文會直接拋 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _get_json(url: str, timeout: float = 3.0):
    try:
        with _local.open(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _run(args: list[str], timeout: float = 60) -> str:
    if IS_WINDOWS:
        # 系統工具用完整路徑叫，不靠 PATH（遇過 PATH 不完整的環境）
        exe = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / f"{args[0]}.exe"
        if exe.exists():
            args = [str(exe), *args[1:]]
    try:
        out = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout,
            errors="replace", creationflags=_NO_WINDOW,
        )
        return out.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


# ---------- 行程 ----------


def listening_pids(port: int) -> list[int]:
    """哪些行程在聽這個埠。"""
    pids: list[int] = []
    if IS_WINDOWS:
        pattern = re.compile(rf"^\s*TCP\s+\S+:{port}\s+\S+\s+LISTENING\s+(\d+)\s*$")
        for line in _run(["netstat", "-ano", "-p", "TCP"]).splitlines():
            m = pattern.match(line)
            if m and int(m.group(1)) not in pids:
                pids.append(int(m.group(1)))
    else:
        for line in _run(["ss", "-ltnpH", f"sport = :{port}"]).splitlines():
            for m in re.finditer(r"pid=(\d+)", line):
                if int(m.group(1)) not in pids:
                    pids.append(int(m.group(1)))
    return pids


def process_name(pid: int) -> str:
    if IS_WINDOWS:
        out = _run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"])
        m = re.match(r'\s*"([^"]+)"', out)
        return m.group(1) if m else ""
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def kill_tree(pid: int) -> None:
    """連同子行程一起結束（伺服器底下掛著 chromedriver 與 Chrome）。"""
    if IS_WINDOWS:
        _run(["taskkill", "/PID", str(pid), "/T", "/F"])
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def find_pids(image: str, contains: str) -> list[int]:
    """照「執行檔名稱＋命令列裡含某段字」找行程（只有 Windows 需要這條路）。"""
    if not IS_WINDOWS:
        return []
    try:
        from scraper import browser   # 用到才載入：它會連帶載入 selenium

        return browser.find_processes((image,), contains)
    except Exception:
        return []


def spawn_detached(args: list[str]) -> subprocess.Popen:
    """開一個不跟著這個視窗走的背景行程（關掉 cmd 視窗它也繼續跑）。"""
    kwargs = dict(
        cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, close_fds=True,
    )
    if not IS_WINDOWS:
        return subprocess.Popen(args, start_new_session=True, **kwargs)
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        # 能脫離父行程所在的 job 就脫離，免得呼叫端結束時被一起收掉
        return subprocess.Popen(
            args, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kwargs
        )
    except OSError:
        return subprocess.Popen(args, creationflags=flags, **kwargs)


# ---------- 伺服器 ----------


def health():
    """這個網站的 /healthz；埠上沒有東西、或回應的不是這個網站，都回 None。"""
    h = _get_json(f"http://127.0.0.1:{PORT}/healthz")
    # 認「長得像我們的回應」，而不是任何一個會回 JSON 的東西：別的程式剛好也佔著
    # 這個埠、也有 /healthz 的話，不能把它當成自己人去重啟或停掉。
    if isinstance(h, dict) and h.get("ok") is True and "active_sessions" in h:
        return h
    return None


def _port_answers() -> bool:
    """埠上有東西在回應 HTTP 嗎（不管是不是這個網站）。"""
    try:
        with _local.open(f"http://127.0.0.1:{PORT}/healthz", timeout=3):
            return True
    except urllib.error.HTTPError:
        return True          # 有回應，只是不是 200
    except Exception:
        return False


def _describe(h: dict) -> str:
    parts = [f"版本 {h.get('version', '?')}"]
    if "active_sessions" in h:
        parts.append(f"虎航報表使用中 {h['active_sessions']} 人")
    if "market_running" in h:
        parts.append(f"同業比價 {h['market_running']} 份在跑")
    if h.get("started"):
        parts.append(f"{h['started'].replace('T', ' ')} 啟動")
    return "，".join(parts)


def _busy(h: dict | None) -> int:
    """現在有幾個人的工作會被打斷。"""
    if not h:
        return 0
    return int(h.get("active_sessions") or 0) + int(h.get("market_running") or 0)


def _server_python() -> str:
    # pythonw 不會跳出黑色視窗；找不到就退回目前這支 python
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    return str(pythonw if IS_WINDOWS and pythonw.exists() else exe)


def _tail(path: Path, lines: int = 15) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def start_server() -> bool:
    h = health()
    if h:
        print(f"伺服器已經在跑了：http://localhost:{PORT}（{_describe(h)}）")
        return True
    pids = listening_pids(PORT)
    if pids:
        who = "、".join(f"{process_name(p) or '?'}（PID {p}）" for p in pids)
        print(f"埠 {PORT} 被占用了：{who}，但它不是正常回應的伺服器。")
        print("先用 python service.py stop 停掉它，再重新 start。")
        return False

    print("正在啟動伺服器 ...")
    spawn_detached([_server_python(), str(ROOT / "app.py")])
    for _ in range(80):
        time.sleep(0.5)
        h = health()
        if h:
            print(f"伺服器已啟動：http://localhost:{PORT}（{_describe(h)}）")
            return True
    print("伺服器沒有在 40 秒內啟動。logs/app.log 最後幾行：")
    print(_tail(LOG_DIR / "app.log") or "（沒有 log）")
    return False


def stop_server(force: bool = False) -> bool:
    pids = listening_pids(PORT)
    if not pids:
        print("伺服器沒有在跑。")
        _sweep()
        return True

    for pid in pids:
        name = process_name(pid)
        if "python" not in name.lower():
            print(f"埠 {PORT} 上的是 {name or '?'}（PID {pid}），不是這個網站，不動它。")
            return False

    h = health()
    if h is None and _port_answers() and not force:
        print(f"埠 {PORT} 上的程式有在回應，但看起來不是這個網站，不動它。")
        print("確定就是它的話請加 --force。")
        return False
    busy = _busy(h)
    if busy and not force:
        print(f"現在有人在用（{_describe(h)}）。")
        print("停掉會讓他們的登入與進度消失。確定要停請加 --force。")
        return False

    for pid in pids:
        kill_tree(pid)
    for _ in range(40):
        if not listening_pids(PORT):
            break
        time.sleep(0.25)
    else:
        print(f"停不掉，埠 {PORT} 上還有行程：{listening_pids(PORT)}")
        return False
    print(f"伺服器已停止（PID {'、'.join(map(str, pids))}）。")
    _sweep()
    return True


def _sweep() -> None:
    """把被強制結束的伺服器留下的 Chrome 與暫存檔收掉。"""
    try:
        from scraper import browser

        removed = browser.sweep_stale_runs()
    except Exception as e:
        print(f"清理暫存資料夾時出錯：{type(e).__name__}: {e}")
        return
    if removed:
        print(f"已清掉 {removed} 個殘留的暫存資料夾（連同背景的 Chrome）。")


# ---------- 通道 ----------


def _tunnel_state() -> dict | None:
    """這支程式上次開通道時記下的 {pid, port, metrics_port}。"""
    try:
        state = json.loads(TUNNEL_STATE.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) and state.get("port") == PORT else None
    except (OSError, ValueError):
        return None


def _tunnel_pids() -> list[int]:
    """連到「這個埠」的 cloudflared 行程。

    比對的是命令列裡的 localhost:<埠>，而且後面不能再接數字 —— 不然 80 會把
    8080 的通道也算進來。
    """
    pattern = re.compile(rf"localhost:{PORT}(?!\d)")
    try:
        from scraper import browser   # 用到才載入：它會連帶載入 selenium

        procs = browser.process_command_lines(("cloudflared.exe",))
    except Exception:
        return []
    return [pid for pid, cmd in procs.items() if pattern.search(cmd)]


def _probe_metrics(port: int) -> str | None:
    info = _get_json(f"http://127.0.0.1:{port}/quicktunnel", timeout=2)
    if isinstance(info, dict) and info.get("hostname"):
        return f"https://{info['hostname']}"
    return None


def tunnel_url() -> str | None:
    """連到這個埠的通道的對外網址；沒有就回 None。"""
    state = _tunnel_state()
    if state:
        url = _probe_metrics(int(state.get("metrics_port") or METRICS_PORT))
        if url:
            return url
    # 不是這支程式開的通道（手動下指令開的）：先確認真的有一條是連到這個埠的，
    # 才去問網址。這台電腦上可能同時有別的通道在跑，不能把別人的網址當成自己的。
    if not _tunnel_pids():
        return None
    for port in METRICS_PROBE:
        url = _probe_metrics(port)
        if url:
            return url
    return None


def _cloudflared() -> str | None:
    env = os.environ.get("CLOUDFLARED")
    if env and Path(env).exists():
        return env
    local = ROOT / ("cloudflared.exe" if IS_WINDOWS else "cloudflared")
    if local.exists():
        return str(local)
    return shutil.which("cloudflared")


def start_tunnel() -> str | None:
    url = tunnel_url()
    if url:
        print(f"通道已經在跑了：{url}")
        _remember_url(url)
        return url

    exe = _cloudflared()
    if not exe:
        print("找不到 cloudflared，沒有開對外通道（同一個區網內仍可用 http://這台電腦的IP:"
              f"{PORT} 連進來）。")
        return None

    print("正在開 Cloudflare 通道 ...")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    proc = spawn_detached([
        exe, "tunnel", "--url", f"http://localhost:{PORT}",
        "--metrics", f"127.0.0.1:{METRICS_PORT}",
        "--logfile", str(LOG_DIR / "cloudflared.log"),
    ])
    try:
        TUNNEL_STATE.write_text(
            json.dumps({"pid": proc.pid, "port": PORT, "metrics_port": METRICS_PORT}),
            encoding="utf-8",
        )
    except OSError:
        pass

    for _ in range(80):
        time.sleep(0.5)
        url = tunnel_url()
        if url:
            break
        if proc.poll() is not None:
            break
    if not url:
        print("通道沒有在 40 秒內建立。logs/cloudflared.log 最後幾行：")
        print(_tail(LOG_DIR / "cloudflared.log") or "（沒有 log）")
        return None

    print(f"通道已建立：{url}")
    print("　※ 這是新的網址。雲端門面（Zeabur）的 ISM_EXTERNAL_URL 要改成這個，")
    print("　　同事手上的舊書籤也要換。")
    _remember_url(url)
    return url


def _remember_url(url: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        TUNNEL_URL_FILE.write_text(url + "\n", encoding="utf-8")
    except OSError:
        pass


def stop_tunnel() -> bool:
    # 照命令列找：連到這個埠的那一條（不管是這支程式開的還是手動開的）
    pids = _tunnel_pids()

    if not pids:
        print("通道沒有在跑。")
        return True
    for pid in pids:
        kill_tree(pid)
    for path in (TUNNEL_STATE, TUNNEL_URL_FILE):
        try:
            path.unlink()
        except OSError:
            pass
    print(f"通道已停止（PID {'、'.join(map(str, pids))}）。下次再開會是新的網址。")
    return True


# ---------- 指令 ----------


def cmd_status(_args) -> int:
    h = health()
    pids = listening_pids(PORT)
    if h:
        who = f"PID {'、'.join(map(str, pids))}" if pids else ""
        print(f"伺服器：執行中　http://localhost:{PORT}　{_describe(h)}　{who}")
        disk = buildinfo.version()
        running = h.get("version")
        if running and disk != "unknown" and running != disk:
            print(f"　※ 資料夾裡的程式是 {disk}，跑著的是 {running} —— "
                  "要 python service.py restart 才會換成新的。")
    elif pids:
        who = "、".join(f"{process_name(p) or '?'}（PID {p}）" for p in pids)
        print(f"伺服器：埠 {PORT} 被 {who} 占著，但沒有正常回應")
    else:
        print("伺服器：沒有在跑")
    if len(pids) > 1:
        print(f"　※ 同一個埠上有 {len(pids)} 份在跑，連線會隨機落到其中一份。"
              "請 stop 之後重新 start。")

    url = tunnel_url()
    print(f"通道　：{url}" if url else "通道　：沒有在跑")
    return 0 if h else 1


def cmd_start(args) -> int:
    if not start_server():
        return 1
    if not args.no_tunnel:
        start_tunnel()
    return 0


def cmd_stop(args) -> int:
    ok = stop_server(force=args.force)
    if ok and args.all:
        ok = stop_tunnel()
    return 0 if ok else 1


def cmd_restart(args) -> int:
    if not stop_server(force=args.force):
        return 1
    if not start_server():
        return 1
    url = tunnel_url()
    if url:
        print(f"通道沒有動，對外網址照舊：{url}")
    elif not args.no_tunnel:
        start_tunnel()
    return 0


def main(argv=None) -> int:
    _fix_console()
    parser = argparse.ArgumentParser(
        prog="python service.py",
        description="啟動／停止／查看這個網站（伺服器＋Cloudflare 通道）。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("start", help="伺服器與通道沒在跑就開起來")
    p.add_argument("--no-tunnel", action="store_true", help="只開伺服器，不開對外通道")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("stop", help="停伺服器（通道留著）")
    p.add_argument("--all", action="store_true", help="連通道一起停")
    p.add_argument("--force", action="store_true", help="有人正在用也照停")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("restart", help="重啟伺服器（通道不動，對外網址不變）")
    p.add_argument("--force", action="store_true", help="有人正在用也照重啟")
    p.add_argument("--no-tunnel", action="store_true", help="通道沒在跑也不要開")
    p.set_defaults(func=cmd_restart)

    p = sub.add_parser("status", help="看現在的狀態")
    p.set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
