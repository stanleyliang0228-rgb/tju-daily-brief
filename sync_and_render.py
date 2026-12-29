#!/usr/bin/env python3
"""抓取公众号文章 -> 完成后立刻生成简报页面。

由主机 cron 调用；WeWe RSS 容器自带 cron 已禁用，避免重复抓取。
"""
import datetime
import fcntl
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:4000"
AUTH = os.environ.get("AUTH_CODE", "CHANGE_ME")
BRIEF_DIR = "/home/azureuser/tjubrief"
STATE = "/home/azureuser/weread-bridge/state.json"
LOCK = os.path.join(BRIEF_DIR, ".sync.lock")
CST = datetime.timezone(datetime.timedelta(hours=8))


def log(msg):
    print("[%s] %s" % (datetime.datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def pick_xid():
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
        for vid in st:
            return str(vid)
    except Exception:
        pass
    return ""


def refresh_articles():
    xid = pick_xid()
    payload = json.dumps({"json": {"mpId": None}}).encode()
    headers = {"Authorization": AUTH, "Content-Type": "application/json"}
    if xid:
        headers["xid"] = xid
    req = urllib.request.Request(BASE + "/trpc/feed.refreshArticles",
                                 data=payload, headers=headers, method="POST")
    t0 = time.time()
    log("refresh start xid=%s" % (xid or "default"))
    try:
        with urllib.request.urlopen(req, timeout=2400) as r:
            status = r.status
            body = r.read().decode("utf-8", "ignore")[:300]
    except urllib.error.HTTPError as e:
        status = e.code
        body = e.read().decode("utf-8", "ignore")[:300]
    except Exception as e:
        status = 0
        body = str(e)[:200]
    log("refresh done http=%s elapsed=%.0fs body=%s"
        % (status, time.time() - t0, body.strip().replace("\n", " ")))
    return status == 200


def main():
    lock_f = open(LOCK, "w")
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another sync is running, exit")
        return
    ok = refresh_articles()
    # 即使刷新失败也生成页面，保证官网活动与 arXiv 照常更新
    log("render start (refresh_ok=%s)" % ok)
    t0 = time.time()
    p = subprocess.run([sys.executable, os.path.join(BRIEF_DIR, "brief.py")],
                       cwd=BRIEF_DIR, capture_output=True, text=True)
    for line in (p.stdout + p.stderr).strip().splitlines()[-8:]:
        log("  " + line)
    log("render done rc=%d elapsed=%.1fs" % (p.returncode, time.time() - t0))
    b = subprocess.run([sys.executable, os.path.join(BRIEF_DIR, "backup.py")],
                       cwd=BRIEF_DIR, capture_output=True, text=True)
    for line in (b.stdout + b.stderr).strip().splitlines()[-3:]:
        log("  " + line)


if __name__ == "__main__":
    main()
