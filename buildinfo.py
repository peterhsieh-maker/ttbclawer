"""目前這個資料夾裡的程式是哪一版（git commit 前 7 碼）。

app.py 啟動時記下來、從 /healthz 報出去；service.py 拿資料夾裡的版本去比。
兩邊對不上，就是「改完程式忘了重啟」。不呼叫 git 指令（這台機器的 git 不在
PATH 上），直接讀 .git 裡的檔案。
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _git_dir(root: Path) -> Path | None:
    git = root / ".git"
    if git.is_dir():
        return git
    if git.is_file():
        # worktree：.git 是一個寫著「gitdir: <實際位置>」的檔案
        text = git.read_text(encoding="utf-8").strip()
        if text.startswith("gitdir:"):
            return Path(text.split(":", 1)[1].strip())
    return None


def version(root: Path = ROOT) -> str:
    for name in ("APP_VERSION", "ZEABUR_GIT_COMMIT_SHA", "GIT_COMMIT"):
        if os.environ.get(name):
            return os.environ[name][:7]
    try:
        git = _git_dir(root)
        if git is None:
            return "unknown"
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref:"):
            return head[:7]
        ref = head.split(" ", 1)[1].strip()
        # worktree 的分支 ref 放在主 repo 的 .git 底下（commondir 指過去）
        bases = [git]
        common = git / "commondir"
        if common.is_file():
            bases.append((git / common.read_text(encoding="utf-8").strip()).resolve())
        for base in bases:
            ref_file = base / ref
            if ref_file.is_file():
                return ref_file.read_text(encoding="utf-8").strip()[:7]
        for base in bases:
            packed = base / "packed-refs"
            if packed.is_file():
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if line.endswith(" " + ref):
                        return line.split(" ", 1)[0][:7]
    except OSError:
        pass
    return "unknown"
