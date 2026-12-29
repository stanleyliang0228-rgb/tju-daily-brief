#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据备份：WeWe RSS 数据库（在线安全备份）+ 本地图片缓存 + 简报缓存。"""
import datetime
import os
import sqlite3
import tarfile
import tempfile

BACKUP_DIR = "/home/azureuser/backups"
DB = "/opt/wewe-rss/data/wewe-rss.db"
IMG_DIR = "/var/www/html/img"
CACHE = "/home/azureuser/tjubrief/cache.json"
KEEP = 14  # 早晚各一次，约保留 7 天


def main():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    out = os.path.join(BACKUP_DIR, "tjubrief-%s.tar.gz" % stamp)
    with tempfile.TemporaryDirectory() as tmp:
        db_copy = os.path.join(tmp, "wewe-rss.db")
        src = sqlite3.connect(DB)
        dst = sqlite3.connect(db_copy)
        src.backup(dst)
        dst.close()
        src.close()
        with tarfile.open(out, "w:gz", compresslevel=1) as tar:
            tar.add(db_copy, arcname="wewe-rss.db")
            if os.path.isfile(CACHE):
                tar.add(CACHE, arcname="cache.json")
            if os.path.isdir(IMG_DIR):
                tar.add(IMG_DIR, arcname="img")
    files = sorted(f for f in os.listdir(BACKUP_DIR)
                   if f.startswith("tjubrief-") and f.endswith(".tar.gz"))
    for f in files[:-KEEP]:
        os.remove(os.path.join(BACKUP_DIR, f))
    size_mb = os.path.getsize(out) // 1024 // 1024
    print("[BACKUP] %s (%d MB, 共保留 %d 份)"
          % (os.path.basename(out), size_mb, min(len(files) + 1, KEEP)))


if __name__ == "__main__":
    main()
