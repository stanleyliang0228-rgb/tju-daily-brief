#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
weread-bridge v2 —— 微信读书官方接口兼容层（替代已下线的 weread.111965.xyz）

严格对齐 WeWe RSS (cooderl/wewe-rss-sqlite) 的 4 个 PLATFORM_URL 接口：

  GET  /api/v2/login/platform              -> {"uuid": ..., "scanUrl": ...}
  GET  /api/v2/login/platform/{uuid}       -> 服务端长轮询扫码，成功返回 {"vid","token","username"}
  POST /api/v2/platform/wxs2mp  {"url":..} -> [{"id":"MP_WXS_...","name","cover","intro","updateTime"}]
  GET  /api/v2/platform/mps/{mpId}/articles?page=N -> [{"id","title","picUrl","publishTime"}]

认证链路（微信读书/微信开放平台官方接口，参考 Acorn2/wechrss）：
  1. GET  i.weread.qq.com/wxticket?nonceStr=weread        -> signature, timeStamp
  2. GET  open.weixin.qq.com/connect/sdk/qrconnect        -> uuid
  3. scanUrl = https://open.weixin.qq.com/connect/confirm?uuid=<uuid>
  4. GET  long.open.weixin.qq.com/connect/l/qrconnect     -> wx_code (wx_errcode=405)
  5. POST i.weread.qq.com/login  (eink 设备画像 + SHA256 签名) -> vid/accessToken/refreshToken
  6. GET  i.weread.qq.com/mp/chapters?bookId=MP_WXS_...   -> 公众号文章列表
  7. GET  i.weread.qq.com/book/info?bookId=MP_WXS_...     -> 公众号信息

仅标准库实现，无第三方依赖。
"""

import base64
import hashlib
import html as html_module
import http.server
import json
import os
import random
import re
import secrets
import socketserver
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------- 常量

WEREAD = "https://i.weread.qq.com"
WX_APPID = "wxab9b71ad2b90ff34"
WX_SCOPE = "snsapi_userinfo,snsapi_timeline,snsapi_friend"
DEVICE_NAME = "BOOX"
DEVICE_TYPE = 3
VERSION_HEADERS = {
    "baseapi": "30",
    "appver": "2.1.2.10245900",
    "basever": "2.1.2.10245900",
    "osver": "11",
    "channelId": "900",
    "User-Agent": ("WeRead/2.1.2 WRBrand/Onyx wr_eink Dalvik/2.1.0 "
                   "(Linux; U; Android 11; BOOX Build/onyx)"),
}
MOBILE_HEADERS = {
    "User-Agent": ("WeRead/9.2.3 WRBrand/huawei Dalvik/2.1.0 "
                   "(Linux; U; Android 12; BRA-AL00 Build/W528JS)"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
# Web 通道使用桌面浏览器 UA（参考 wechat-rss-minimal 的稳定方案）
DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

PORT = int(os.environ.get("BRIDGE_PORT", "4100"))
STATE_FILE = os.environ.get("BRIDGE_STATE", "/opt/weread-bridge/state.json")
WEWE_DB = os.environ.get("BRIDGE_WEWE_DB", "/opt/wewe-rss/data/wewe-rss.db")

CREDS = {}       # vid -> credentials dict
QR_SESSIONS = {} # uuid -> {"device_id": ..., "created": ...}
LAST_SYNC = {}   # vid -> 上次 mobileSync 激活时间
URL_CACHE = {}   # reviewId -> 真实 mp.weixin.qq.com 链接
SHORTLINK_BY_TITLE = {}  # "公众号|标题" -> 历史短链 token
LOCK = threading.Lock()
THROTTLE_LOCK = threading.Lock()
SERIAL_LOCK = threading.Lock()
LAST_CALL = [0.0]
MIN_INTERVAL = 2.0
SYNC_TTL = 1800

# ------------------------------------------------------------------ 风控策略
# 参考 wechat-rss-minimal / we-mp-rss 的做法：
#   1) 请求间隔随机抖动（固定间隔是机器人最明显的特征）；
#   2) 每若干个号插入一次长暂停，打散过于规律的节奏；
#   3) 一旦命中限流立即「熔断」，中止当前批次而不是逐个重试
#      （重试只会把额度继续打光，让封禁时间更长）。
JITTER_MIN = float(os.environ.get("BRIDGE_JITTER_MIN", "1"))
JITTER_MAX = float(os.environ.get("BRIDGE_JITTER_MAX", "3"))
LONG_PAUSE_EVERY_MIN = int(os.environ.get("BRIDGE_LONG_PAUSE_EVERY_MIN", "8"))
LONG_PAUSE_EVERY_MAX = int(os.environ.get("BRIDGE_LONG_PAUSE_EVERY_MAX", "12"))
LONG_PAUSE_MIN = float(os.environ.get("BRIDGE_LONG_PAUSE_MIN", "6"))
LONG_PAUSE_MAX = float(os.environ.get("BRIDGE_LONG_PAUSE_MAX", "12"))
CIRCUIT_TTL = float(os.environ.get("BRIDGE_CIRCUIT_TTL", "1800"))
KEEPALIVE_INTERVAL = float(os.environ.get("BRIDGE_KEEPALIVE_INTERVAL", "1800"))
# wr_skey 有效期约 1.5 小时（5400 秒），留出余量提前续期
WEB_SESSION_TTL = float(os.environ.get("BRIDGE_WEB_SESSION_TTL", "3600"))
# Web 通道遇到服务端 5xx 时的重试次数（带退避）
WEB_RETRY = int(os.environ.get("BRIDGE_WEB_RETRY", "3"))

_CIRCUIT = {"open_until": 0.0, "reason": ""}
_CIRCUIT_LOCK = threading.Lock()
_CALL_SEQ = [0]


def circuit_open():
    """限流熔断是否处于开启状态。"""
    with _CIRCUIT_LOCK:
        return time.time() < _CIRCUIT["open_until"]


def circuit_reason():
    with _CIRCUIT_LOCK:
        return _CIRCUIT["reason"]


def circuit_trip(reason):
    """触发熔断：接下来 CIRCUIT_TTL 秒内不再发起任何请求。"""
    with _CIRCUIT_LOCK:
        _CIRCUIT["open_until"] = time.time() + CIRCUIT_TTL
        _CIRCUIT["reason"] = reason
    log("CIRCUIT OPEN for %ds (%s)" % (int(CIRCUIT_TTL), reason))


def circuit_reset():
    with _CIRCUIT_LOCK:
        _CIRCUIT["open_until"] = 0.0
        _CIRCUIT["reason"] = ""


def _random_pause():
    """按策略随机等待，并在合适时机插入一次长暂停。

    等待发生在请求发出之前，而 WeWe RSS 的 axios 超时是 15 秒，
    等待时间会被算进这次调用的耗时里。所以这里把单次等待压到 1-3 秒，
    长暂停只在确实需要时插入，避免把容器请求拖到超时。
    """
    with _CIRCUIT_LOCK:
        _CALL_SEQ[0] += 1
        seq = _CALL_SEQ[0]
    every = random.randint(LONG_PAUSE_EVERY_MIN, LONG_PAUSE_EVERY_MAX)
    if every > 0 and seq % every == 0:
        wait = random.uniform(LONG_PAUSE_MIN, LONG_PAUSE_MAX)
        log("long pause %.0fs (after %d calls)" % (wait, seq))
        time.sleep(wait)
        return
    time.sleep(random.uniform(JITTER_MIN, JITTER_MAX))

# 对齐官方 AppService.mobileSync：激活终端在线同步态，解除 /mp/chapters 的 499 (-2041)
MOBILE_SYNC_PAYLOAD = {
    "shelf": 0, "booklist": 0, "shelfLecture": 0, "notifications": 0,
    "config": 0, "gift": 0, "payItem": 0, "balance": 0.0, "reviewTimeline": 0,
    "follower": 0, "readingExchange": 0, "chat": 0, "chatRemovedSynckey": 0,
    "wechatFriend": 0, "inBackground": 0, "refluxSynckey": 0, "following": 0,
    "applyList": 0, "mcard": 0, "discoverFeedSynckey": 0, "rateSynckey": 0,
    "browse": 0, "medal": 0, "medalUrl": 0, "regionResource": 0,
    "discoverColumnSynckey": 0, "friendReviewSynckey": 0, "wehearSyncKey": 0,
    "preferTab": 1, "localBrowseTab": "", "localCommunityTab": "",
}


def log(*a):
    print("[bridge]", *a, flush=True)


def throttle():
    """请求间隔控制：固定最小间隔 + 随机抖动 + 周期性长暂停。

    固定节奏是机器人最容易被识别的特征，这里在最小间隔之上叠加随机抖动，
    并在每若干次调用后插入一次长暂停，打散整体请求节奏。

    注意：WeWe RSS 的 axios 超时是 15 秒，等待时间会被算进本次调用耗时。
    因此这里只做很短的等待（上限 3 秒），真正的大间隔交给容器自身的
    UPDATE_DELAY_TIME 承担，避免把容器请求拖到超时。
    """
    with THROTTLE_LOCK:
        wait = MIN_INTERVAL - (time.time() - LAST_CALL[0])
        if wait > 0:
            time.sleep(min(wait, 3.0))
        LAST_CALL[0] = time.time()
    _random_pause()


def serialize():
    """全局串行化：同一时刻只允许一个出站请求。

    WeWe RSS 会并发调用本桥接，若多个请求同时打向微信读书，
    服务端会返回 500（过载），而容器对 500 会重试 4 次，
    迅速把请求量放大 4 倍并触发风控。串行化可从根上避免。
    """
    with SERIAL_LOCK:
        pass


def http_json(url, headers=None, data=None, method=None, timeout=20,
              do_throttle=True):
    """请求并解析 JSON，返回 (status, dict/raw_text)。

    所有出站请求串行执行，避免并发打爆微信读书（并发过载会返回 500，
    而 WeWe RSS 对 500 会重试 4 倍，直接放大成风控）。
    """
    with SERIAL_LOCK:
        if do_throttle:
            throttle()
        h = dict(MOBILE_HEADERS)
        if headers:
            h.update(headers)
        body = None
        if data is not None:
            body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            h["Content-Type"] = "application/json; charset=UTF-8"
        req = urllib.request.Request(url, data=body, headers=h,
                                     method=method or ("POST" if body else "GET"))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "ignore")
                st = r.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "ignore")
            st = e.code
        except Exception as e:
            return 0, {"error": str(e)}
    try:
        return st, json.loads(raw)
    except Exception:
        return st, {"raw": raw[:400]}


def refresh_web_session(creds):
    """把移动端会话（vid/accessToken/refreshToken）兑换成 Web 会话 Cookie。

    微信读书移动端 /login 响应里不带 webCookie，但 Web 端提供了
    /web/login/session/init：传入 vid + accessToken(as skey) + refreshToken(as rt)
    + pf，服务端会通过 Set-Cookie 下发 wr_vid / wr_skey / wr_rt，
    有效期较长（wr_skey 约 1.5 小时，可用 wr_rt 续期）。

    这是当前唯一能稳定拿到 Web 会话的途径：移动端 /mp/chapters 对单账号
    极易触发 -2041 风控，而 Web 通道 /web/mp/articles 的风控宽松得多。
    """
    vid = str(creds.get("vid") or "")
    token = str(creds.get("accessToken") or "")
    rt = str(creds.get("refreshToken") or "")
    pf = str(creds.get("pf") or "")
    if not (vid and token):
        return False
    if not pf:
        # pf 是设备标识，缺失时无法兑换会话
        return False

    payload = {"vid": vid, "skey": token, "rt": rt, "pf": pf, "ql": "1"}
    headers = {
        "User-Agent": DESKTOP_UA,
        "Content-Type": "application/json",
        "Referer": "https://weread.qq.com/",
        "Origin": "https://weread.qq.com",
        "Accept": "application/json, text/plain, */*",
    }
    req = urllib.request.Request(
        "https://weread.qq.com/web/login/session/init",
        data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            set_cookies = r.headers.get_all("Set-Cookie") or []
            raw = r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        log("web session init http=%s" % e.code)
        return False
    except Exception as exc:
        log("web session init failed: %s" % exc)
        return False

    jar = {}
    for sc in set_cookies:
        part = sc.split(";")[0].strip()
        if "=" not in part:
            continue
        k, _, v = part.partition("=")
        v = urllib.parse.unquote(v)
        if v:
            jar[k.strip()] = v
    if "wr_skey" not in jar or "wr_vid" not in jar:
        log("web session init: no wr_skey in cookie (%s)" % raw[:120])
        return False

    order = ["wr_vid", "wr_skey", "wr_pf", "wr_rt", "wr_ql"]
    parts = []
    for k in order:
        if k in jar:
            parts.append("%s=%s" % (k, jar[k]))
    for k, v in jar.items():
        if k not in order:
            parts.append("%s=%s" % (k, v))
    creds["webCookie"] = "; ".join(parts)
    creds["skey"] = jar["wr_skey"]
    creds["webInitAt"] = int(time.time())
    with LOCK:
        CREDS[creds["vid"]] = creds
    save_state()
    log("web session init ok vid=%s (skey=%s...)" % (vid, jar["wr_skey"][:6]))
    return True


def keepalive_web_session(creds):
    """用 wr_rt 续期已建立的 Web 会话（wr_skey 只有约 1.5 小时有效期）。

    /web/login/session/init 可以重复调用，用新的 accessToken 换新的 wr_skey。
    """
    if not str(creds.get("refreshToken") or ""):
        return False
    try:
        return refresh_web_session(creds)
    except Exception as exc:
        log("web session renewal failed: %s" % exc)
        return False


def web_skey_from_cookie(cookie):
    """从完整 Cookie 串中提取 wr_skey。

    注意：微信读书移动端登录响应里的 "skey" 字段其实等于 accessToken，
    并不是 Web 端需要的 wr_skey，直接使用会导致 Web 通道 401。
    """
    if not cookie:
        return ""
    for part in re.split(r"[;\s]+", cookie):
        part = part.strip()
        if part.startswith("wr_skey="):
            return urllib.parse.unquote(part[len("wr_skey="):].strip())
    return ""


def web_cookie_for(creds):
    """组装 Web 通道使用的 Cookie 串（优先用完整 webCookie）。"""
    full = str(creds.get("webCookie") or "")
    skey = web_skey_from_cookie(full) or str(creds.get("skey") or "")
    vid = str(creds.get("vid") or "")
    if full and skey and vid:
        return full
    if not (vid and skey):
        return ""
    return "wr_vid=%s; wr_skey=%s" % (vid, skey)


def err_code(payload):
    try:
        return int(payload.get("errcode", payload.get("errCode", 0)) or 0)
    except Exception:
        return 0


def http_text(url, headers=None, timeout=30, do_throttle=True):
    """请求纯文本/HTML，返回 (status, text)。"""
    with SERIAL_LOCK:
        if do_throttle:
            throttle()
        h = dict(MOBILE_HEADERS)
        if headers:
            h.update(headers)
        req = urllib.request.Request(url, headers=h, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "ignore")
        except Exception as e:
            return 0, "ERR " + str(e)[:120]


def digits(n):
    return "".join(str(secrets.randbelow(10)) for _ in range(n))


def new_device_id():
    return "eink334691225" + str(secrets.randbits(63)).zfill(19)


def new_install_id():
    return "eink31" + digits(26)


def signature(timestamp_ms, device_id, random_value):
    raw = f"{timestamp_ms}{device_id}{random_value}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def auth_headers(creds):
    h = dict(VERSION_HEADERS)
    h.update({"vid": str(creds["vid"]), "accessToken": creds["accessToken"]})
    return h


def activate_session(creds, force=False):
    """POST /mobileSync 激活终端在线同步态；未激活时 /mp/chapters 会返回 499 (-2041)。"""
    vid = str(creds["vid"])
    now = time.time()
    if not force and now - LAST_SYNC.get(vid, 0) < SYNC_TTL:
        return True
    st, j = http_json(WEREAD + "/mobileSync", headers=auth_headers(creds),
                      data=MOBILE_SYNC_PAYLOAD)
    ok = (st == 200 and isinstance(j, dict) and "serverTimeStamp" in j)
    if ok:
        LAST_SYNC[vid] = now
        log("mobileSync activated vid=%s" % vid)
    else:
        log("mobileSync failed vid=%s http=%s %s" % (vid, st, str(j)[:150]))
    return ok


# ---------------------------------------------------------------- 持久化

def save_state():
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(CREDS, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        log("save state failed:", e)


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            CREDS.update(data)
            log("loaded %d credential(s)" % len(CREDS))
    except Exception:
        pass


# ---------------------------------------------------------------- 扫码登录

def request_qr():
    """生成微信读书登录二维码，返回 (uuid, scanUrl, device_id)。"""
    st, ticket = http_json(WEREAD + "/wxticket?nonceStr=weread",
                           headers=VERSION_HEADERS, do_throttle=False)
    if st != 200 or not ticket.get("signature") or ticket.get("timeStamp") is None:
        raise RuntimeError("wxticket 失败: %s %s" % (st, str(ticket)[:200]))

    params = urllib.parse.urlencode({
        "appid": WX_APPID,
        "noncestr": "weread",
        "timestamp": str(ticket["timeStamp"]),
        "scope": WX_SCOPE,
        "signature": ticket["signature"],
    })
    st, j = http_json("https://open.weixin.qq.com/connect/sdk/qrconnect?" + params,
                      headers={"User-Agent": VERSION_HEADERS["User-Agent"]},
                      do_throttle=False)
    uuid = j.get("uuid") if isinstance(j, dict) else None
    if st != 200 or not isinstance(uuid, str) or not uuid:
        raise RuntimeError("qrconnect 失败: %s %s" % (st, str(j)[:200]))
    scan_url = "https://open.weixin.qq.com/connect/confirm?uuid=" + urllib.parse.quote(uuid, safe="")
    return uuid, scan_url, new_device_id()


def poll_qr(uuid, last=None):
    """单次轮询扫码状态 -> (status, wx_code, errcode)。"""
    params = {"f": "json", "uuid": uuid}
    if last is not None:
        params["last"] = str(last)
    st, j = http_json("https://long.open.weixin.qq.com/connect/l/qrconnect?"
                      + urllib.parse.urlencode(params),
                      headers={"User-Agent": "Mozilla/5.0"},
                      timeout=22, do_throttle=False)
    if not isinstance(j, dict):
        return "waiting", "", 408
    try:
        code = int(j.get("wx_errcode", 0))
    except Exception:
        code = 0
    wx_code = str(j.get("wx_code") or "")
    if code == 405:
        return ("confirmed" if wx_code else "error"), wx_code, code
    if code == 404:
        return "scanned", "", code
    if code == 408:
        return "waiting", "", code
    if code == 402:
        return "expired", "", code
    if code == 403:
        return "declined", "", code
    return "waiting", "", code


def exchange_qr(wx_code, device_id):
    """用 wx_code 换取微信读书凭证。"""
    ts = int(time.time() * 1000)
    rnd = secrets.randbelow(1000)
    body = {
        "appFirstInstall": 1,
        "code": wx_code,
        "deviceId": device_id,
        "deviceName": DEVICE_NAME,
        "installId": new_install_id(),
        "isAutoLogout": 0,
        "isFromQrcode": 1,
        "random": rnd,
        "signature": signature(ts, device_id, rnd),
        "timestamp": ts,
        "trackId": "",
        "deviceType": DEVICE_TYPE,
    }
    st, j = http_json(WEREAD + "/login", headers=VERSION_HEADERS, data=body)
    token = str(j.get("accessToken") or "")
    vid = str(j.get("vid") or "")
    if st != 200 or not token or not vid.isdigit():
        raise RuntimeError("微信读书登录失败: %s %s" % (st, str(j)[:250]))
    user = j.get("user") if isinstance(j.get("user"), dict) else {}
    creds = {
        "vid": vid,
        "accessToken": token,
        "refreshToken": str(j.get("refreshToken") or ""),
        "pf": str(j.get("pf") or ""),
        "skey": web_skey_from_cookie(str(j.get("webCookie") or "")
                                     or str(j.get("cookie") or "")),
        "webCookie": str(j.get("webCookie") or j.get("cookie") or ""),
        "deviceId": device_id,
        "deviceName": DEVICE_NAME,
        "name": str(user.get("name") or ""),
        "updatedAt": int(time.time()),
    }
    with LOCK:
        CREDS[vid] = creds
    save_state()
    activate_session(creds, force=True)
    # 登录成功后立刻兑换一条 Web 会话，之后的抓取直接走 Web 通道
    try:
        refresh_web_session(creds)
    except Exception as exc:
        log("initial web session failed: %s" % exc)
    log("login success vid=%s name=%s" % (vid, creds["name"]))
    return creds


def refresh_creds(creds):
    """凭证过期时用 refreshToken 续期。"""
    rt = creds.get("refreshToken")
    did = creds.get("deviceId")
    if not rt or not did:
        return None
    ts = int(time.time() * 1000)
    rnd = secrets.randbelow(1000) + 1
    body = {
        "deviceId": did,
        "deviceName": creds.get("deviceName") or DEVICE_NAME,
        "inBackground": 0,
        "kickType": 1,
        "random": rnd,
        "refCgi": "",
        "refreshToken": rt,
        "signature": signature(ts, did, rnd),
        "timestamp": ts,
        "trackId": "",
        "deviceType": DEVICE_TYPE,
    }
    st, j = http_json(WEREAD + "/login", headers=VERSION_HEADERS, data=body)
    token = str(j.get("accessToken") or "")
    if st != 200 or not token:
        return None
    if str(j.get("vid") or creds["vid"]) != creds["vid"]:
        return None
    creds["accessToken"] = token
    if j.get("refreshToken"):
        creds["refreshToken"] = str(j["refreshToken"])
    if j.get("skey"):
        creds["skey"] = str(j["skey"])
    ws = web_skey_from_cookie(str(j.get("webCookie") or "") or str(creds.get("webCookie") or ""))
    if ws:
        creds["skey"] = ws
    if j.get("webCookie"):
        creds["webCookie"] = str(j["webCookie"])
    if j.get("pf"):
        creds["pf"] = str(j["pf"])
    creds["updatedAt"] = int(time.time())
    with LOCK:
        CREDS[creds["vid"]] = creds
    save_state()
    activate_session(creds, force=True)
    log("refreshed token for vid=%s" % creds["vid"])
    return creds


def find_session(vid=None, token=None):
    """按 xid(vid) / Bearer token 找会话，找不到则取最新一个。"""
    with LOCK:
        items = list(CREDS.values())
    if not items:
        return None
    if vid:
        for c in items:
            if str(c.get("vid")) == str(vid):
                return c
    if token:
        for c in items:
            if c.get("accessToken") == token:
                return c
    items.sort(key=lambda c: c.get("updatedAt", 0), reverse=True)
    return items[0]


# ---------------------------------------------------------------- 公众号解析与拉取

MP_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) "
         "AppleWebKit/605.1.15 (KHTML, like Gecko) "
         "Version/15.0 Mobile/15E148 Safari/604.1 MicroMessenger/8.0")


def fetch_page_biz(url):
    req = urllib.request.Request(url, headers={"User-Agent": MP_UA,
                                               "Accept-Language": "zh-CN,zh;q=0.9"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read().decode("utf-8", "ignore")
    m = re.search(r"""var\s+biz\s*=\s*["']([A-Za-z0-9+/=]+)["']""", raw)
    if not m:
        m = re.search(r"""["']?biz["']?\s*[:=]\s*["']([A-Za-z0-9+/=]{10,})["']""", raw)
    return m.group(1) if m else None


def wxs_to_mpid(url):
    """微信文章分享链接 -> MP_WXS_<数字公众号ID>。"""
    url = (url or "").strip()
    if not url:
        raise ValueError("empty url")
    biz = None
    m = re.search(r"[?&](?:__biz|biz)=([A-Za-z0-9+/=_-]+)", url)
    if m:
        biz = m.group(1)
    else:
        try:
            biz = fetch_page_biz(url)
        except Exception as e:
            log("fetch biz failed:", e)
    if biz:
        clean = biz.replace("-", "+").replace("_", "/")
        for pad in ("", "=", "==", "==="):
            try:
                dec = base64.b64decode(clean + pad).decode("utf-8")
                if dec.isdigit():
                    return "MP_WXS_" + dec
            except Exception:
                pass
    m = re.search(r"(MP_WXS_\d+)", url)
    if m:
        return m.group(1)
    raise ValueError("无法从链接解析公众号 ID: %s" % url[:120])


def get_mp_info(mpid, creds):
    """拉取公众号信息，返回 WeWe RSS 期望的单个对象。"""
    st, j = http_json(WEREAD + "/book/info?bookId=" + urllib.parse.quote(mpid),
                      headers=auth_headers(creds))
    code = err_code(j)
    if code == -2012 and refresh_creds(creds):
        return get_mp_info(mpid, creds)
    if st != 200 or code:
        # 兜底：从文章列表里提取公众号名
        try:
            arts = get_articles(mpid, 1, creds)
            if arts:
                return {"id": mpid, "name": mpid, "cover": "",
                        "intro": "", "updateTime": arts[0]["publishTime"]}
        except Exception:
            pass
        raise RuntimeError("book/info 失败: %s %s" % (code, str(j)[:200]))
    name = (j.get("title") or j.get("name") or j.get("mpName") or mpid)
    cover = (j.get("cover") or j.get("picUrl") or j.get("pic_url")
             or j.get("imgUrl") or "")
    intro = (j.get("intro") or j.get("description") or "")
    ut = (j.get("updateTime") or j.get("latestArticleTime")
          or j.get("time") or int(time.time()))
    try:
        ut = int(ut)
    except Exception:
        ut = int(time.time())
    if ut > 10_000_000_000:
        ut //= 1000
    return {"id": mpid, "name": name, "cover": cover,
            "intro": intro, "updateTime": ut}


def article_url_from_mpinfo(mp_info, review):
    for k in ("doc_url", "docUrl", "url"):
        v = mp_info.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return v
    orig = str(mp_info.get("originalId") or "").strip()
    if orig.startswith("http"):
        return orig
    if orig.startswith("/s"):
        return "https://mp.weixin.qq.com" + orig
    if "__biz=" in orig or orig.startswith("?"):
        return "https://mp.weixin.qq.com/s?" + orig.lstrip("?")
    if orig:
        return "https://mp.weixin.qq.com/s/" + urllib.parse.quote(orig, safe="._~-")
    return ""


def pick_creds(exclude_vid=None):
    """从已登录的账号里挑一个「当前可用」的。

    微信读书的风控是账号级的：某个账号被限流后，其它账号仍可正常工作。
    这里按「最近成功过 + 最久没用」排序轮换，实现多账号分摊，
    避免单账号被打满。返回 None 表示没有可用账号。
    """
    now = time.time()
    candidates = []
    for vid, c in CREDS.items():
        if vid == exclude_vid:
            continue
        ok_until = c.get("cooldownUntil") or 0
        if ok_until > now:
            continue
        last_ok = c.get("lastOkAt") or 0
        candidates.append((last_ok, vid, c))
    if not candidates:
        return None
    # 最久没成功过的优先，保证轮换公平
    candidates.sort()
    return candidates[0][2]


def mark_creds_result(creds, success=True, cooldown=1800):
    """记录账号的成败状态：成功则清冷却，失败则进入冷却期。"""
    vid = str(creds.get("vid") or "")
    if not vid:
        return
    with LOCK:
        if success:
            creds["lastOkAt"] = int(time.time())
            creds["cooldownUntil"] = 0
        else:
            creds["cooldownUntil"] = int(time.time() + cooldown)
            creds["failCount"] = int(creds.get("failCount") or 0) + 1
        CREDS[vid] = creds
    save_state()


def get_articles(mpid, page, creds, retry=True):
    """拉取公众号文章列表 -> [{"id","title","picUrl","publishTime"}]。

    双通道策略（参考 wechat-rss-minimal 的实测结论）：
      · Web 通道  —— weread.qq.com + 桌面 UA + wr_vid/wr_skey Cookie，
        走 /web/mp/articles，服务端不校验终端同步态，受移动端风控影响小；
      · 移动端通道 —— i.weread.qq.com + accessToken + mobileSync，
        作为 Web 通道不可用时的备选。

    优先使用 Web 通道。只有在「确实没有可用 Web 会话」时才回退移动端：
    移动端接口对单账号极易触发 -2041 风控，一旦命中就说明账号已被限流，
    此时继续打移动端只会让封禁时间更长。
    """
    if web_credentials_ready(creds) or ensure_web_session(creds):
        try:
            out = get_articles_web(mpid, page, creds)
            mark_creds_result(creds, True)
            return out
        except WeReadError as exc:
            log("web channel failed: %s" % exc)
            msg = str(exc)
            # 限流/熔断/服务端错误：都不要回退移动端。
            # 移动端接口对单账号极易触发 -2041 风控，一旦命中就说明账号已被限流，
            # 此时继续打移动端只会让封禁时间更长。
            if ("429" in msg or "熔断" in msg or "限频" in msg
                    or "-2041" in msg or "500" in msg or "过载" in msg):
                mark_creds_result(creds, False)
                raise
            if "登录失效" in msg or "会话" in msg:
                mark_creds_result(creds, False)
    try:
        out = get_articles_mobile(mpid, page, creds, retry)
        mark_creds_result(creds, True)
        return out
    except WeReadError:
        mark_creds_result(creds, False)
        raise


def web_credentials_ready(creds):
    """Web 通道需要 wr_vid + wr_skey 两者齐备。"""
    return bool(web_skey_from_cookie(str(creds.get("webCookie") or ""))
                or creds.get("skey")) and bool(creds.get("vid"))


def ensure_web_session(creds):
    """确保有一条可用的 Web 会话；必要时用移动端凭证自动兑换。

    wr_skey 有效期约 1.5 小时，过期后 /web/mp/articles 会返回 -2012。
    这里在会话缺失或即将过期时，用 vid + accessToken + refreshToken + pf
    重新调用 /web/login/session/init 换取新会话。
    """
    if not creds.get("vid"):
        return False
    # 缺少 pf（设备标识）时无法兑换，先用移动端刷新补齐
    if not creds.get("pf"):
        if not creds.get("accessToken"):
            return False
        try:
            refresh_creds(creds)
        except Exception as exc:
            log("ensure_web_session: refresh failed: %s" % exc)
    if not creds.get("pf"):
        return False

    init_at = int(creds.get("webInitAt") or 0)
    fresh = init_at and (time.time() - init_at) < WEB_SESSION_TTL
    if fresh and web_credentials_ready(creds):
        return True
    return refresh_web_session(creds)


def web_headers(creds):
    return {
        "User-Agent": DESKTOP_UA,
        "Cookie": web_cookie_for(creds),
        "Referer": "https://weread.qq.com/",
        "Origin": "https://weread.qq.com",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }


def get_articles_web(mpid, page, creds):
    """Web 通道：GET /web/mp/articles?bookId=&offset= ，返回文章列表。

    Web 通道返回的 mpInfo.originalId 是 WR 开头的长标识，无法直接拼成
    mp.weixin.qq.com 短链。可靠做法是再请求一次 /web/mp/content，
    从正文中提取真实的 __biz 长链（该格式同样可以正常打开）。
    为控制请求量，只在确实需要转链时调用；命中缓存则不再请求。
    """
    if circuit_open():
        raise WeReadError(429, "WeReadError429: 熔断中，稍后重试 (%s)"
                          % circuit_reason())
    page = max(1, int(page or 1))
    count = 20
    offset = (page - 1) * count

    # Web 会话缺失或过期时，先用移动端凭证自动兑换一条新会话
    if not ensure_web_session(creds):
        raise WeReadError(401, "WeReadError401: 未能建立 Web 会话")

    url = "https://weread.qq.com/web/mp/articles?bookId=%s&offset=%d" % (
        urllib.parse.quote(mpid), offset)

    # 服务端偶发 500（过载）。在桥接层做带退避的短重试，
    # 避免把 500 直接抛给容器——容器会对每次失败重试 4 次，
    # 请求量瞬间放大 4 倍，反而更容易触发风控。
    st, j = 0, {}
    for attempt in range(WEB_RETRY):
        st, j = http_json(url, headers=web_headers(creds), do_throttle=True)
        if st == 200 and isinstance(j, dict):
            break
        if st in (429, 401, 403):
            break
        if st >= 500 and attempt < WEB_RETRY - 1:
            wait = random.uniform(4, 9) * (attempt + 1)
            log("web channel http=%s, retry in %.0fs (attempt %d)"
                % (st, wait, attempt + 1))
            time.sleep(wait)
    if st == 429:
        circuit_trip("web channel http=429")
        raise WeReadError(429, "WeReadError429: Web 通道限频")
    if st in (401, 403):
        raise WeReadError(401, "WeReadError401: Web 会话失效 (%s)" % st)
    if st != 200 or not isinstance(j, dict):
        raise WeReadError(400, "WeReadError400: Web 拉取失败 http=%s" % st)

    # 会话过期（-2012）：重新兑换一条 Web 会话，再重试一次
    if err_code(j) in (-2012, -2010):
        log("web session expired, re-issuing web session")
        if refresh_web_session(creds):
            st2, j2 = http_json(url, headers=web_headers(creds), do_throttle=True)
            if st2 == 200 and isinstance(j2, dict) and not err_code(j2):
                j = j2
            else:
                raise WeReadError(401, "WeReadError401: Web 会话续期失败")
        else:
            raise WeReadError(401, "WeReadError401: Web 会话已过期，请重新扫码")

    groups = j.get("reviews") or []
    rows = []
    missing = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        for sub in (group.get("subReviews") or []):
            if not isinstance(sub, dict):
                continue
            review = sub.get("review") if isinstance(sub.get("review"), dict) else sub
            mp_info = review.get("mpInfo") if isinstance(review.get("mpInfo"), dict) else {}
            title = mp_info.get("title") or review.get("title") or ""
            if not title:
                continue
            ts = mp_info.get("time") or review.get("createTime") or 0
            try:
                ts = int(ts)
            except (TypeError, ValueError):
                ts = 0
            rid = str(sub.get("reviewId") or review.get("reviewId") or "")
            mp_name = mp_info.get("mp_name") or ""
            # 优先复用历史短链：同一公众号同一标题的文章之前已入库，
            # 直接用旧短链，避免多余的转链请求。
            key = "%s|%s" % (mp_name, title)
            with LOCK:
                short = SHORTLINK_BY_TITLE.get(key)
            row = {
                "id": short or "",
                "title": title,
                "picUrl": mp_info.get("pic_url") or "",
                "publishTime": ts,
                "mpName": mp_name,
                "reviewId": rid,
            }
            rows.append(row)
            if not short:
                missing.append(row)

    if missing:
        # Web 通道的 reviewId（MP_WXS_..._WR...）不是微信短链 token，
        # 直接拼成 /s/<id> 会报「参数错误」。仅在出现新文章时回退一次
        # 移动端列表按标题补齐真短链；移动端受限时安全跳过，不写坏链接。
        try:
            mob = get_articles_mobile(mpid, page, creds, retry=False)
            mob_map = {a["title"]: a["id"] for a in mob
                       if a.get("id") and not str(a["id"]).startswith("MP_WXS_")}
            for row in missing:
                tok = mob_map.get(row["title"])
                if tok:
                    row["id"] = str(tok).replace("~", "_")
        except Exception as exc:
            log("mobile shortlink fallback failed mpid=%s: %s" % (mpid, exc))

    out = [r for r in rows if r["id"]]
    for r in rows:
        if not r["id"]:
            log("skip article without real shortlink: %s" % r["title"][:40])
    circuit_reset()
    log("web channel ok mpid=%s page=%d items=%d" % (mpid, page, len(out)))
    return out


MSG_LINK_PATTERNS = [
    re.compile(r'var\s+msg_link\s*=\s*["\']([^"\']+)'),
    re.compile(r'var\s+msg_source_url\s*=\s*["\']([^"\']+)'),
    re.compile(r'property=["\']og:url["\'][^>]*content=["\']([^"\']+)'),
    re.compile(r'(https://mp\.weixin\.qq\.com/s\?__biz=[^"\'<>\\ ]+)'),
]


def resolve_wechat_url(review_id, creds):
    """通过 /web/mp/content 正文提取真实的 mp.weixin.qq.com 链接。

    返回可直接打开的 URL；失败时回退到微信读书站内链接。
    """
    if not review_id:
        return ""
    with LOCK:
        hit = URL_CACHE.get(review_id)
    if hit:
        return hit
    url = ("https://weread.qq.com/web/mp/content?reviewId=%s"
           % urllib.parse.quote(review_id))
    st, raw = http_text(url, headers=web_headers(creds))
    if st != 200 or not raw:
        return ""
    for pat in MSG_LINK_PATTERNS:
        m = pat.search(raw)
        if not m:
            continue
        candidate = m.group(1) if m.groups() else m.group(0)
        candidate = html_module.unescape(candidate).replace("\\/", "/").strip()
        if candidate.startswith("https://mp.weixin.qq.com/s"):
            with LOCK:
                URL_CACHE[review_id] = candidate
            return candidate
    return ""


def short_id_from_wechat_url(url):
    """从 https://mp.weixin.qq.com/s/<token> 提取 token；__biz 长链返回空串。"""
    m = re.search(r"mp\.weixin\.qq\.com/s/([A-Za-z0-9_~-]+)", url or "")
    token = m.group(1) if m else ""
    # MP_WXS_... 是微信读书 reviewId，不是微信短链 token
    if token.startswith("MP_WXS_"):
        return ""
    return token.replace("~", "_")


def load_shortlink_map():
    """从 WeWe RSS 的 SQLite 里读取「历史文章 id -> 微信链接」映射。

    旧数据里存的是 MP_WXS_<biz>_<短链token>，其中短链 token 才是可用链接；
    Web 通道给出的 WR 长标识与之不同，无法直接复用，所以这里只取历史
    短链表供「同一篇文章」匹配使用（按标题+公众号匹配）。
    """
    global SHORTLINK_BY_TITLE
    try:
        import sqlite3
        if not os.path.exists(WEWE_DB):
            return
        conn = sqlite3.connect("file:%s?mode=ro" % WEWE_DB, uri=True, timeout=5)
        rows = conn.execute(
            "select a.title, a.id, f.mp_name from articles a "
            "left join feeds f on f.id = a.mp_id"
        ).fetchall()
        out = {}
        for title, aid, mp in rows:
            if not aid or aid.startswith("MP_WXS_"):
                continue
            out[("%s|%s" % (mp or "", title or ""))] = aid
        conn.close()
        with LOCK:
            SHORTLINK_BY_TITLE = out
        log("shortlink map loaded: %d entries" % len(out))
    except Exception as exc:
        log("load shortlink map failed: %s" % exc)


def get_articles_mobile(mpid, page, creds, retry=True):
    """移动端通道：GET /mp/chapters?bookId=&count=&synckey= / offset= 。"""
    page = max(1, int(page or 1))
    count = 20
    if page == 1:
        url = "%s/mp/chapters?bookId=%s&count=%d&synckey=0" % (
            WEREAD, urllib.parse.quote(mpid), count)
    else:
        url = "%s/mp/chapters?bookId=%s&count=%d&offset=%d" % (
            WEREAD, urllib.parse.quote(mpid), count, (page - 1) * count)

    if circuit_open():
        raise WeReadError(429, "WeReadError429: 熔断中，稍后重试 (%s)"
                          % circuit_reason())

    activate_session(creds)
    st, j = http_json(url, headers=auth_headers(creds))
    code = err_code(j)
    if code in (-2041, -2014) and retry:
        log("chapters blocked (%s), re-activating session" % code)
        activate_session(creds, force=True)
        return get_articles_mobile(mpid, page, creds, retry=False)
    if code == -2012 and refresh_creds(creds):
        return get_articles_mobile(mpid, page, creds, retry=False)
    if st in (401, 403) or code == -2012:
        raise WeReadError(401, "WeReadError401: 登录失效，请重新扫码 (%s)" % code)
    if st == 429 or code in (-2041, -2010, -2014):
        # 命中限流：立刻熔断整批，不再继续消耗剩余额度的请求
        circuit_trip("rate limit code=%s http=%s" % (code, st))
        raise WeReadError(429, "WeReadError429: 触发风控/限频 (%s)" % code)
    if st != 200 or code:
        raise WeReadError(400, "WeReadError400: 拉取失败 http=%s code=%s" % (st, code))

    circuit_reset()

    entries = j.get("data")
    if not isinstance(entries, list):
        entries = []
        for group in (j.get("reviews") or []):
            for sub in (group.get("subReviews") or []):
                entries.append(sub.get("review") or sub)
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        review = entry.get("review") if isinstance(entry.get("review"), dict) else entry
        mp_info = review.get("mpInfo") if isinstance(review.get("mpInfo"), dict) else {}
        title = review.get("title") or mp_info.get("title") or ""
        rid = str(review.get("reviewId") or "")
        if not title:
            continue
        full_url = article_url_from_mpinfo(mp_info, review)
        token = str(mp_info.get("originalId") or "").strip()
        if full_url.startswith("https://mp.weixin.qq.com/s/"):
            token = full_url.rsplit("/s/", 1)[-1].split("?")[0]
        elif not token:
            m = re.search(r"/s/([A-Za-z0-9_~-]+)", full_url)
            token = m.group(1) if m else ""
        # /mp/chapters 的 reviewId 形如 MP_WXS_<biz>_<微信短链token>
        if not token or token.startswith("MP_WXS_"):
            if rid.startswith("MP_WXS_") and "_" in rid[len("MP_WXS_"):]:
                token = rid[len("MP_WXS_"):].split("_", 1)[1]
        token = token or rid
        # 微信读书 reviewId 会把原始微信短链 token 中的 '_' 编码成 '~'，需还原
        token = token.replace("~", "_")
        ts = mp_info.get("time") or review.get("createTime") or entry.get("createTime") or 0
        try:
            ts = int(ts)
        except Exception:
            ts = 0
        if ts > 10_000_000_000:
            ts //= 1000
        out.append({
            "id": token or rid,
            "title": title,
            "picUrl": mp_info.get("pic_url") or mp_info.get("picUrl") or "",
            "publishTime": ts,
        })
    out.sort(key=lambda x: x["publishTime"], reverse=True)
    return out


class WeReadError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------- HTTP 服务

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _err(self, e):
        if isinstance(e, WeReadError):
            return self._send({"message": e.message}, e.status)
        log("handler error:", repr(e))
        return self._send({"message": "WeReadError500: %s" % e}, 500)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        q = urllib.parse.parse_qs(u.query)
        auth = self.headers.get("Authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        xid = self.headers.get("xid") or ""

        try:
            # 1. 生成登录二维码
            if path == "/api/v2/login/platform":
                uid, scan_url, did = request_qr()
                with LOCK:
                    QR_SESSIONS[uid] = {"device_id": did, "created": time.time()}
                log("new qr uuid=%s" % uid)
                return self._send({"uuid": uid, "scanUrl": scan_url})

            # 2. 长轮询扫码结果（WeWe RSS 前端只调用一次，必须在这里等到扫码完成）
            m = re.match(r"^/api/v2/login/platform/([^/]+)$", path)
            if m:
                uid = urllib.parse.unquote(m.group(1))
                with LOCK:
                    qs = QR_SESSIONS.get(uid, {})
                did = qs.get("device_id") or new_device_id()
                deadline = time.time() + 95
                last = None
                while time.time() < deadline:
                    try:
                        state, wx_code, code = poll_qr(uid, last=last)
                    except Exception as e:
                        log("poll transient:", e)
                        time.sleep(1)
                        continue
                    last = code
                    if state == "confirmed":
                        creds = exchange_qr(wx_code, did)
                        return self._send({
                            "vid": int(creds["vid"]) if creds["vid"].isdigit() else creds["vid"],
                            "token": creds["accessToken"],
                            "username": creds["name"] or ("微信读书用户" + creds["vid"]),
                        })
                    if state in ("expired", "declined"):
                        return self._send({"message": "二维码已过期或已取消，请重新生成"})
                    if state == "error":
                        return self._send({"message": "扫码状态异常，请重新生成"})
                # 超时不返回 message，避免前端弹出误导性错误
                return self._send({})

            # 3. 拉取公众号文章列表
            m = re.match(r"^/api/v2/platform/mps/([^/]+)/articles$", path)
            if m:
                mpid = urllib.parse.unquote(m.group(1))
                page = int((q.get("page") or ["1"])[0])
                creds = find_session(vid=xid, token=token)
                if not creds:
                    return self._send({"message": "WeReadError401: 尚未登录微信读书"}, 401)
                # 账号被风控时（冷却中），换用其它已登录账号分摊请求
                if (creds.get("cooldownUntil") or 0) > time.time():
                    alt = pick_creds(exclude_vid=str(creds.get("vid") or ""))
                    if alt:
                        log("account %s in cooldown, switching to %s"
                            % (creds.get("vid"), alt.get("vid")))
                        creds = alt
                arts = get_articles(mpid, page, creds)
                # Web 通道拿到的 reviewId 是 WR 长标识（MP_WXS_<biz>_WR...），
                # 不能直接当短链用；逐篇请求正文成本高，因此优先复用历史短链，
                # 只有确实缺链接的新文章才去 /web/mp/content 转链。
                for art in arts:
                    aid = str(art.get("id") or "")
                    if not aid.startswith("MP_WXS_"):
                        continue
                    rid = art.get("reviewId") or aid
                    real = resolve_wechat_url(rid, creds)
                    if real:
                        tok = short_id_from_wechat_url(real)
                        # 短链 token 直接作为 id；只有 __biz 长链时才保留原 id，
                        # 并把真实链接放在 url 里，由调用方自行判断。
                        art["id"] = tok or aid
                        art["url"] = real
                return self._send(arts)

            if path in ("/health", "/api/v2/health"):
                return self._send({"ok": True, "sessions": len(CREDS),
                                   "time": int(time.time())})

            # 账号健康度：便于确认单账号下 Web 会话是否正常
            if path == "/api/v2/account/status":
                with LOCK:
                    items = list(CREDS.values())
                out = []
                for c in items:
                    skey = web_skey_from_cookie(str(c.get("webCookie") or ""))
                    init_at = int(c.get("webInitAt") or 0)
                    out.append({
                        "vid": str(c.get("vid") or ""),
                        "name": c.get("name") or "",
                        "hasWebSession": bool(skey),
                        "webSessionAgeSec": int(time.time() - init_at) if init_at else None,
                        "webSessionTtlSec": int(WEB_SESSION_TTL),
                        "hasPf": bool(c.get("pf")),
                        "hasToken": bool(c.get("accessToken")),
                        "lastOkAt": c.get("lastOkAt") or 0,
                        "cooldownUntil": c.get("cooldownUntil") or 0,
                        "failCount": int(c.get("failCount") or 0),
                    })
                return self._send({"accounts": out,
                                   "circuitOpen": circuit_open(),
                                   "circuitReason": circuit_reason()})

            return self._send({"message": "not found", "path": path}, 404)
        except Exception as e:
            return self._err(e)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        ln = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(ln) if ln else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            data = {}
        auth = self.headers.get("Authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        xid = self.headers.get("xid") or ""

        try:
            # 4. 分享链接 -> 公众号信息
            if path == "/api/v2/platform/wxs2mp":
                creds = find_session(vid=xid, token=token)
                if not creds:
                    return self._send({"message": "WeReadError401: 尚未登录微信读书"}, 401)
                mpid = wxs_to_mpid(data.get("url") or data.get("link") or "")
                info = get_mp_info(mpid, creds)
                log("wxs2mp:", mpid, info.get("name"))
                return self._send([info])

            return self._send({"message": "not found", "path": path}, 404)
        except WeReadError as e:
            return self._err(e)
        except Exception as e:
            log("wxs2mp error:", repr(e))
            return self._send({"message": "WeReadError400: %s" % e}, 400)


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def keepalive_loop():
    """后台定时保活：周期性兑换/续期 Web 会话。

    wr_skey 有效期约 1.5 小时，且移动端 accessToken 本身也会过期。
    这里每隔 KEEPALIVE_INTERVAL 秒用 refreshToken 刷新凭证并重新兑换
    Web 会话，保证下次拉取时始终有可用会话。
    """
    while True:
        try:
            time.sleep(KEEPALIVE_INTERVAL)
            if circuit_open():
                continue
            for vid, creds in list(CREDS.items()):
                try:
                    if not creds.get("accessToken") and creds.get("refreshToken"):
                        refresh_creds(creds)
                    ensure_web_session(creds)
                except Exception as exc:
                    log("keepalive error vid=%s: %s" % (vid, exc))
        except Exception:
            pass


def main():
    load_state()
    load_shortlink_map()
    srv = ThreadedServer(("0.0.0.0", PORT), Handler)
    log("weread-bridge v2 listening on 0.0.0.0:%d" % PORT)
    ka = threading.Thread(target=keepalive_loop, daemon=True)
    ka.start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
