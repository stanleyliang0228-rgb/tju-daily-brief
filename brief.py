#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
天津大学 · 每日校园活动简报
聚合星标公众号推文 + arXiv，只展示「写了明确时间」的未过期活动（线上/线下均可）。
仅用 Python 标准库。
"""

import concurrent.futures
import datetime
import difflib
import hashlib
import html
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

CST = datetime.timezone(datetime.timedelta(hours=8))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TODO_FILE = os.path.join(BASE_DIR, "todo.txt")
LINKS_FILE = os.path.join(BASE_DIR, "links.txt")
# 本机 WeWe RSS 服务（见 setup_wewerss.sh），未部署时自动跳过
WEWE_FEED_URL = "http://127.0.0.1:4000/feeds/all.json?limit=1000"
CACHE_FILE = os.path.join(BASE_DIR, "cache.json")
WEB_DIR = "/var/www/html"
IMG_DIR = os.path.join(WEB_DIR, "img")
UA = {"User-Agent": "Mozilla/5.0 (compatible; TJU-Daily-Brief/1.0)"}
TIMEOUT = 12

# 校园通知：行政告知、结果公示、岗位招聘等（不进活动区，单列一栏）
NOTICE_RE = re.compile(
    r"停餐|撤场|闭店|关闭|调整|放假|工资发放|缴费|报销|认定|免修|"
    r"预约|接种|注意事项|公示|获奖名单|中奖结果|赛果|名单公布|"
    r"招聘信息|实习招聘|招聘公告|诚聘|人才引进|校园招聘|公开招聘|校招|"
    r"查处|消防安全|商保"
)

NOTICE_CATS = [
    ("后勤与校园运行", r"停餐|撤场|闭店|关闭|调整|放假|商铺|校门|快线"),
    ("公示与名单", r"公示|获奖名单|中奖结果|赛果|名单公布"),
    ("招聘与实习", r"招聘|诚聘|人才引进|校招|实习生"),
    ("教务与事务", r"免修|认定|报销|工资发放|缴费|商保|体育课程|勤工助学|奖学金"),
    ("安全与健康", r"消防|查处|接种|疫苗|心理|注意事项"),
]


def notice_category(title):
    for cat, pat in NOTICE_CATS:
        if re.search(pat, title):
            return cat
    return "其他通知"

# 只在含活动语境的行里识别明确时间，避开页脚发布日期
_PREFIX = r"(?:凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|晚间|夜间)?"
_CLK_CORE = (
    r"\d{1,2}\s*(?:[:：]\s*\d{2}(?:\s*[-~至到]\s*\d{1,2}\s*[:：]\s*\d{2})?"
    r"|[时点]\s*(?:\d{1,2}\s*分)?)"
)
_CLK_PAT = _PREFIX + r"\s*" + _CLK_CORE
_OPT_CLK = r"(?:\s*" + _CLK_PAT + r")?"

TIME_RE = re.compile(
    r"(20\d{2}\s*[-年/.]\s*\d{1,2}\s*[-月/.]\s*(?:\d{1,2}\s*日?|[上中下]{1,2}旬)" + _OPT_CLK +
    r"|\d{1,2}\s*月\s*(?:\d{1,2}\s*日|[上中下]{1,2}旬)\s*(?:周[一二三四五六日天])?" + _OPT_CLK +
    r"|(?:周|星期)[一二三四五六日天]\s*(?:上午|下午|晚上)?\s*"
    r"\d{1,2}\s*[:：]\s*\d{2}"
    r"|\d{1,2}\s*[:：]\s*\d{2}\s*[-~至到]\s*\d{1,2}\s*[:：]\s*\d{2})"
)
# 「A 至 B」时间段：如「2027年1月28日—2月1日」「2027年1月中上旬至2月19日」「1月25日—28日」
_XUN_PAT = r"[上中下]{1,2}旬"
_DATE_PAT = (
    r"(?:20\d{2}\s*[-年/.]\s*\d{1,2}\s*[-月/.]\s*(?:\d{1,2}\s*日?|" + _XUN_PAT + r")"
    r"|\d{1,2}\s*月\s*(?:\d{1,2}\s*日|" + _XUN_PAT + r")\s*(?:周[一二三四五六日天])?)"
)
DATE_RANGE_RE = re.compile(
    r"(?P<a>" + _DATE_PAT + r"(?:\s*" + _CLK_PAT + r")?)"
    r"\s*(?P<sep>至|到|—|–|―|~|～|-)\s*"
    r"(?P<b>(?:" + _DATE_PAT + r"|\d{1,2}\s*[日号])(?:\s*" + _CLK_PAT + r")?)"
)
TIME_CONTEXT = re.compile(
    r"时间|举办|活动|讲座|报告|宣讲|开始|地点|线上|线下|会议|直播|"
    r"报名|开展|进行|演出|放映|截止|场次|日程|安排"
)
NOISE = re.compile(r"发布|供稿|编辑|审核|浏览|点击|版权|更新时间|上一篇|下一篇")

DEADLINE_CTX = re.compile(
    r"截止|截至|截稿|报名时间|报名日期|报名阶段|报名期|报名时段|报名期限|报名起止|"
    r"征集时间|提交时间|投稿时间|作品提交|即日起至|报名截止|征稿"
)

# 时间点就近语境：判定该时间是「截止」还是「活动开始」
DEADLINE_NEAR = re.compile(
    r"截止|截至|之前|前完成|前提交|前报名|前发送|为止|额满|截稿|"
    r"deadline|结束报名|停止报名|报名结束|开放报名"
)
EVENT_NEAR = re.compile(
    r"举办|举行|开始|活动时间|活动时间|地点|开场|上映|授课|讲课|"
    r"比赛|会议|现场|当天|举行地|举行时间|活动于|将于|即将"
)

# 分类按「具体词加权评分」判定，避免泛词（活动/报名）把不同性质活动吸进兜底类
CATEGORY_RULES = [
    ("学术与科研", ["讲座", "讲堂", "论坛", "报告会", "学术", "研讨", "沙龙", "公开课", "讲坛",
                 "科学家", "教授", "实验室开放", "冬令营", "研学", "科研", "学术训练"]),
    ("竞赛与创新创业", ["竞赛", "大赛", "挑战杯", "双创", "创新创业", "科创", "训练营", "项目实践",
                    "黑客松", "hackathon", "大创", "项目申报", "征稿", "征集", "评选"]),
    ("文艺与文化", ["音乐会", "演出", "相声", "话剧", "合唱", "音乐节", "放映", "电影", "晚会",
                 "阿卡贝拉", "口琴", "吉他", "舞蹈", "歌会", "音赏", "读书会", "书展",
                 "展览", "展演", "诗文"]),
    ("社会实践与志愿公益", ["社会实践", "实践队", "志愿", "公益", "献血", "支教", "助学", "爱心",
                      "服务队", "回校看老师", "三下乡", "寒假实践", "暑期实践", "做实践"]),
    ("实习就业与招聘", ["实习", "招聘", "双选会", "宣讲会", "校招", "选调", "就业", "求职", "扬帆计划"]),
    ("体育与社团", ["体育", "运动会", "球赛", "篮球", "足球", "羽毛球", "社团", "招新", "纳新", "团校"]),
    ("其他校园活动", []),
]


def classify_activity(title):
    t = title.lower()
    best, best_score = "其他校园活动", 0
    for name, keywords in CATEGORY_RULES:
        if not keywords:
            continue
        score = sum(2 if len(k) >= 3 else 1 for k in keywords if k.lower() in t)
        if score > best_score:
            best, best_score = name, score
    return best


def _time_slot(label):
    """从展示时间文本中取当日分钟数（没有时刻按当天最后计）。"""
    m = re.search(r"(\d{1,2})\s*[:：]\s*(\d{2})", label or "")
    return int(m.group(1)) * 60 + int(m.group(2)) if m else 24 * 60


def _time_text(label):
    """从展示时间文本中取具体时刻（如 15:00-16:30 / 23:59）；没有具体时刻返回空串。"""
    m = re.search(
        r"(?:凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|晚间|夜间)?\s*"
        r"\d{1,2}\s*[:：]\s*\d{2}(?:\s*[-~至到]\s*\d{1,2}\s*[:：]\s*\d{2})?",
        label or "")
    return m.group(0).strip() if m else ""


def activity_sort_key(it):
    """活动默认顺序：有截止时间按截止日，否则按活动结束日；同一天再按时刻。"""
    d = it.get("deadline_date") or (it.get("end") or "")[:10]
    return (d or "9999-12-31",
            _time_slot(it.get("deadline") or it.get("time") or ""),
            it.get("title") or "")

ARXIV_QUERY = (
    'all:"flexible electronics" OR all:"wearable sensor" '
    'OR all:"flexible sensor" OR all:"stretchable electronics" '
    'OR all:"electronic skin" OR all:"e-textile" '
    'OR all:"flexible strain sensor" OR all:"stretchable sensor" '
    'OR all:"wearable health monitoring" OR all:"soft sensor" '
    'OR all:"self-powered sensor" OR all:"flexible wearable" '
    'OR all:"conductive hydrogel" OR all:"organic transistor"'
)
ARXIV_URL = (
    "https://export.arxiv.org/api/query?search_query="
    + urllib.parse.quote(ARXIV_QUERY)
    + "&start=0&max_results=12&sortBy=submittedDate&sortOrder=descending"
)


def fetch(url, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    for enc in ("utf-8", "gb18030", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


# ---------------------------------------------------------------- 封面图缓存
# 微信图片 CDN（mmbiz.qpic.cn / wx.qlogo.cn）带 Referer 防盗链：只有当
# Referer 为 mp.weixin.qq.com 时才返回原图，否则只给 2KB 左右的占位图。
# 解决办法：服务器自己带正确 Referer 把图抓下来缓存到本地，页面引用本地文件。
WX_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    "Referer": "https://mp.weixin.qq.com/",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}
IMG_HOSTS = ("mmbiz.qpic.cn", "wx.qlogo.cn", "res.wx.qq.com", "p.qpic.cn",
             "mmbiz.qpic.cn", "wx.qpic.cn")


def _img_local_name(url):
    """按 URL 生成稳定的本地文件名（同一张图只缓存一次）。"""
    host = urllib.parse.urlparse(url).netloc.lower()
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
    path = urllib.parse.urlparse(url).path.lower()
    ext = ".jpg"
    for cand in (".png", ".jpeg", ".jpg", ".gif", ".webp"):
        if path.endswith(cand):
            ext = {".png": ".png", ".gif": ".gif", ".webp": ".webp"}.get(cand, ".jpg")
            break
    return "%s_%s%s" % (host.replace(".", "_"), digest, ext)


def cache_image(url, referer=None):
    """下载并缓存微信图片，返回本地相对路径（如 /img/xxx.jpg）；失败返回空串。"""
    if not url or not url.startswith("http"):
        return ""
    host = urllib.parse.urlparse(url).netloc.lower()
    if host not in IMG_HOSTS:
        return ""
    name = _img_local_name(url)
    dest = os.path.join(IMG_DIR, name)
    rel = "/img/" + name
    try:
        if os.path.exists(dest) and os.path.getsize(dest) > 2048:
            return rel
    except OSError:
        pass
    headers = dict(WX_HEADERS)
    if referer:
        headers["Referer"] = referer
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = resp.read()
    except Exception as exc:
        print("[INFO] 封面下载失败 %s: %s" % (host, exc))
        return ""
    # 防盗链占位图通常只有 2KB 左右，真图远大于此
    if len(data) < 2048:
        return ""
    try:
        os.makedirs(IMG_DIR, exist_ok=True)
        tmp = dest + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except OSError as exc:
        print("[INFO] 封面写入失败: %s" % exc)
        return ""
    return rel


def cache_images(urls, referer=None):
    """批量缓存封面图，返回 {原URL: 本地路径} 映射。"""
    uniq = []
    seen = set()
    for u in urls:
        if u and u.startswith("http") and u not in seen:
            seen.add(u)
            uniq.append(u)
    if not uniq:
        return {}
    out = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for u, local in zip(uniq, pool.map(
                lambda x: cache_image(x, referer), uniq)):
            if local:
                out[u] = local
    return out


def clean_text(s):
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def clean_title(s):
    """清理列表页常见的日期编号、view more 等噪声。"""
    s = re.sub(r"(?i)view\s*more|查看更多|\.\.\.|…$", "", s)
    s = re.sub(r"^\s*\d{1,2}(?=\s*20\d{2}[-/\.])", "", s)
    s = re.sub(r"^\s*20\d{2}[-/\.]\d{1,2}(?:\s|$)", "", s)
    s = re.sub(r"^\s*(?:20\d{2}[-/\.]\s*)?\d{1,2}[-/\.]\d{1,2}\s*", "", s)
    s = re.sub(r"\s*20\d{2}[-/\.]\d{1,2}(?:[-/\.]\d{1,2})?\s*$", "", s)
    s = re.sub(r"\s*\d{1,2}[-/\.]\d{1,2}\s*$", "", s)
    s = re.sub(r"\s*\d{1,2}\s*[:：]\s*\d{2}\s*$", "", s)
    return s.strip()


def norm_title(s):
    return re.sub(r"[\s\W_]+", "", s).lower()


def canonical_url(url):
    """归一化原文链接，去掉查询参数与末尾斜杠，用于识别同一篇文章。"""
    p = urllib.parse.urlsplit(url or "")
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path.rstrip("/"), "", ""))


def canon_event_title(title):
    """去掉常见转载前缀后的标题指纹，用于保守合并同源/转载活动。"""
    s = norm_title(title)
    return re.sub(r"^(帮推|小促帮推|转发|推荐|活动预告|预告|通知|公告|快讯)+", "", s)


def similar_title(a, b):
    """保守近似标题判断：包含关系或高相似度，且长度接近。"""
    if not a or not b or a == b:
        return a == b
    lo, hi = (a, b) if len(a) <= len(b) else (b, a)
    if len(lo) < 10:
        return False
    if lo in hi:
        return True
    if abs(len(a) - len(b)) > max(len(a), len(b)) * 0.25:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.85


def dedup_notices(items):
    """合并同源/转载校园通知，保留全部发布单位；数字不同的周报/公示不合并。"""
    out = []
    for it in items:
        k = canon_event_title(it["title"])
        nums = re.findall(r"\d+", it["title"])
        hit = None
        for o in out:
            ok = canon_event_title(o["title"])
            same = (k == ok or similar_title(k, ok))
            # 标题中的日期/编号不同（如每周中奖公示）视为不同事件
            if same and re.findall(r"\d+", o["title"]) != nums:
                same = False
            if same:
                hit = o
                break
        if hit:
            mp = it.get("mp") or ""
            parts = [p.strip() for p in hit["source"].split(" / ") if p.strip()]
            if mp and mp not in parts and len(parts) < 3:
                hit["source"] = " / ".join(parts + [mp])
        else:
            out.append({
                "title": it["title"], "url": it["url"],
                "source": it.get("mp") or "",
                "date": (it.get("date_modified") or "")[:10],
            })
    return out


def extract_links(page_url, limit=10, err=None):
    try:
        text = fetch(page_url)
    except Exception as exc:
        print("[WARN] 抓取失败 %s: %s" % (page_url, exc))
        if err is not None:
            err.append(str(exc))
        return []
    items = []
    seen = set()
    for href, title in re.findall(
        r"<a\b[^>]*href\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
        text,
        re.S | re.I,
    ):
        title = clean_title(clean_text(title))
        if not (6 <= len(title) <= 90):
            continue
        if not re.search(r"[\u4e00-\u9fa5]", title):
            continue
        href = href.strip()
        if href.startswith(("javascript:", "mailto:", "#")):
            continue
        full = urllib.parse.urljoin(page_url, href)
        if not full.startswith("http") or title in seen:
            continue
        seen.add(title)
        items.append({"title": title, "url": full})
        if len(items) >= limit:
            break
    return items


PAST_WORDS = re.compile(r"成功举办|圆满|落幕|回顾|已结束|顺利举行|日前举行|顺利落幕|活动回顾")


XUN_DAY = {"上": 5, "中": 15, "下": 25}


def xun_day(x):
    """「上/中/下/中上/中下」旬统一折算为该月的一天。"""
    for ch in ("上", "中", "下"):
        if ch in x:
            return XUN_DAY[ch]
    return 15


def _norm_clock(text):
    """把时刻统一成 HH:MM（或 HH:MM-HH:MM）；没有具体时刻返回空串。"""
    if not text:
        return ""
    s = re.sub(r"\s+", "", text)
    pm = bool(re.search(r"下午|傍晚|晚上|晚间|夜间", text))
    m = re.search(r"(\d{1,2})[:：](\d{2})(?:[-~至到](\d{1,2})[:：](\d{2}))?", s)
    if m:
        h1 = int(m.group(1))
        if pm and h1 < 12:
            h1 += 12
        if m.group(3) is not None:
            h2 = int(m.group(3))
            if pm and h2 < 12:
                h2 += 12
            return "%02d:%s-%02d:%s" % (h1, m.group(2), h2, m.group(4))
        return "%02d:%s" % (h1, m.group(2))
    m = re.search(r"(\d{1,2})\s*[时点]\s*(?:(\d{1,2})\s*分)?", s)
    if m:
        h1 = int(m.group(1))
        if pm and h1 < 12:
            h1 += 12
        return "%02d:%02d" % (h1, int(m.group(2) or 0))
    return ""


def _canon_date_text(d, raw=""):
    """统一的日期写法：YYYY年M月D日（旬写法保留为 YYYY年M月X旬）。"""
    if raw and "旬" in raw:
        m = re.search(r"(\d{1,2})\s*月\s*([上中下]{1,2})旬", raw)
        if m:
            return "%d年%d月%s旬" % (d.year, int(m.group(1)), m.group(2))
    return "%d年%d月%d日" % (d.year, d.month, d.day)


def parse_date_from_line(line, default_year):
    """从含时间语境的行里提取 (展示时间, 结束日期 date 或 None表示周期性)。"""
    full_dates = re.findall(
        r"(20\d{2})\s*[-年/.]\s*(\d{1,2})\s*[-月/.]\s*(\d{1,2})", line
    )
    md_dates = re.findall(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日", line)
    ym_xun = re.findall(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*([上中下]{1,2})旬", line)
    md_xun = re.findall(r"(?<!\d)(\d{1,2})\s*月\s*([上中下]{1,2})旬", line)
    slash_dates = re.findall(r"(?<!\d)(\d{1,2})\s*[-/.]\s*(\d{1,2})(?!\d)", line)
    years = [int(y) for y in re.findall(r"(20\d{2})", line)]
    year = years[0] if years else default_year
    parsed = []
    for y, m, d in full_dates:
        try:
            parsed.append((datetime.date(int(y), int(m), int(d)), "%s年%s月%s日" % (y, m, d)))
        except ValueError:
            pass
    for y, m, x in ym_xun:
        try:
            parsed.append((datetime.date(int(y), int(m), xun_day(x)),
                           "%s年%d月%s旬" % (y, int(m), x)))
        except ValueError:
            pass
    for m, d in md_dates:
        try:
            parsed.append((datetime.date(year, int(m), int(d)), "%s月%s日" % (m, d)))
        except ValueError:
            pass
    for m, x in md_xun:
        if any(int(m) == int(ym[1]) and x == ym[2] for ym in ym_xun):
            continue
        try:
            parsed.append((datetime.date(year, int(m), xun_day(x)), "%d月%s旬" % (int(m), x)))
        except ValueError:
            pass
    if not full_dates and not md_dates and not ym_xun and not md_xun:
        for m, d in slash_dates:
            try:
                parsed.append((datetime.date(year, int(m), int(d)), "%s/%s" % (m, d)))
            except ValueError:
                pass
    if not parsed:
        return None
    end_date, display = parsed[-1]
    if full_dates and display.startswith("%s年" % year) is False:
        display = "%s年%s" % (end_date.year, display)
    return display, end_date


def parse_date_range(m, default_year):
    """解析「A 至/到/— B」时间段，返回 (展示文本, 开始日期, 结束日期, 结束展示)。"""
    a, b = m.group("a"), m.group("b")
    pa = parse_date_from_line(a, default_year)
    if not pa:
        return None
    a_date = pa[1]
    pb = parse_date_from_line(b, a_date.year)
    if pb:
        b_date = pb[1]
    else:
        md = re.search(r"(\d{1,2})\s*[日号]", b)
        if not md:
            return None
        try:
            b_date = datetime.date(a_date.year, a_date.month, int(md.group(1)))
        except ValueError:
            return None
    if b_date < a_date:
        # 跨年写法（如「12月30日至1月5日」）：结束日期顺延到下一年
        try:
            b_date = b_date.replace(year=b_date.year + 1)
        except ValueError:
            return None
    # 统一写法：两端都写全「YYYY年M月D日」，时刻有则写、无则不写，区间用「至」连接
    a_disp = _canon_date_text(a_date, a)
    clock_a = _norm_clock(a)
    if clock_a:
        a_disp += " " + clock_a
    b_disp = _canon_date_text(b_date, b)
    clock_b = _norm_clock(b)
    if clock_b:
        b_disp += " " + clock_b
    return a_disp + "至" + b_disp, a_date, b_date, b_disp


def parse_event_from_raw(raw):
    """从详情页 HTML 中解析明确时间、参与形式和结束日期；无明确时间返回 None。"""
    raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    text = re.sub(r"</(p|div|li|tr|br|h\d)>|<br\s*/?>", "\n", raw, flags=re.I)
    lines = [clean_text(line) for line in text.splitlines()]
    full = "\n".join(lines)
    title_m = re.search(r"<title>(.*?)</title>", raw, re.S | re.I)
    title_hint = clean_text(title_m.group(1)) if title_m else ""
    head_lines = [ln for ln in lines[:12] if ln][:5]
    if PAST_WORDS.search(title_hint) or PAST_WORDS.search(" ".join(head_lines)):
        return {"time": None, "mode": None, "deadline": None,
                "end": None, "deadline_date": None}
    today = datetime.datetime.now(CST).date()
    default_year = today.year
    far_limit = today + datetime.timedelta(days=365)

    candidates = []
    dl_cands = []
    line_ctx = [bool(TIME_CONTEXT.search(ln)) for ln in lines]
    for idx, line in enumerate(lines):
        if not line or len(line) > 400 or NOISE.search(line):
            continue
        # 先识别「A 至 B」时间段：区间整体算一个候选，区间内日期不再拆成单点
        range_spans = []
        for rm in DATE_RANGE_RE.finditer(line):
            rr = parse_date_range(rm, default_year)
            if not rr:
                continue
            display, start_date, end_date, end_display = rr
            if end_date < today or end_date > far_limit:
                continue
            pre = line[max(0, rm.start() - 12):rm.start()]
            post = line[rm.end():rm.end() + 12]
            if DEADLINE_NEAR.search(pre) or DEADLINE_NEAR.search(post):
                kind = "deadline"
            elif EVENT_NEAR.search(pre) or EVENT_NEAR.search(post):
                kind = "event"
            elif DEADLINE_CTX.search(line):
                kind = "deadline"
            elif TIME_CONTEXT.search(pre) or TIME_CONTEXT.search(line):
                kind = "event"
            else:
                kind = "unknown"
                lo = max(0, idx - 2)
                hi = min(len(lines), idx + 3)
                if not any(line_ctx[lo:hi]):
                    continue
            range_spans.append((rm.start(), rm.end()))
            if kind == "deadline":
                dl_cands.append((end_date, end_display))
                continue
            score = 0
            if "时间" not in line:
                score += 1
            if re.search(r"报名|截止|提交|领取", line):
                score += 1
            if kind == "unknown":
                score += 2
            candidates.append((score, end_date, display, end_date, start_date))
        # 再扫描行内其余独立的时间点，逐个按就近语境判定是「截止」还是「活动时间」
        for m in TIME_RE.finditer(line):
            if any(s <= m.start() < e for s, e in range_spans):
                continue
            t = m.group(0).strip()
            if not re.search(
                r"\d{1,2}\s*月\s*(?:\d{1,2}\s*日|[上中下]{1,2}旬)"
                r"|\d{1,2}\s*[-/.]\s*\d{1,2}|周[一二三四五六日天]",
                t,
            ):
                continue
            parsed = parse_date_from_line(t, default_year)
            if not parsed:
                if not re.search(r"每\s*(?:周|星期)[一二三四五六日天]", t):
                    continue  # 纯时段（如办公时间 8:30-12:00）不算明确活动时间
                display, end_date = t, None
            else:
                display, end_date = parsed
                if end_date < today:
                    continue  # 已过期的时间点
                if end_date > far_limit:
                    try:
                        end_date = end_date.replace(year=end_date.year - 1)
                    except ValueError:
                        continue
                    if end_date < today:
                        continue
                    display = re.sub(r"20\d{2}", str(end_date.year), display)
                    if not display.startswith(str(end_date.year)):
                        display = "%d年%s" % (end_date.year, display)
            # 统一写法：YYYY年M月D日 + 具体时刻（有则写、无则不写）
            if end_date is not None:
                clock = _norm_clock(t)
                display = _canon_date_text(end_date, t) + ((" " + clock) if clock else "")
            else:
                display = re.sub(r"\s+", " ", t).strip()
            pre = line[max(0, m.start() - 12):m.start()]
            post = line[m.end():m.end() + 12]
            if DEADLINE_NEAR.search(pre) or DEADLINE_NEAR.search(post):
                kind = "deadline"
            elif EVENT_NEAR.search(pre) or EVENT_NEAR.search(post):
                kind = "event"
            elif DEADLINE_CTX.search(line):
                kind = "deadline"
            elif TIME_CONTEXT.search(pre) or TIME_CONTEXT.search(line):
                kind = "event"
            else:
                kind = "unknown"
                lo = max(0, idx - 2)
                hi = min(len(lines), idx + 3)
                if not any(line_ctx[lo:hi]):
                    continue
            if kind == "deadline":
                if end_date is not None:
                    # 多个截止（多批次、多行）一律取最早的那个
                    dl_cands.append((end_date, display))
                continue
            score = 0
            if "时间" not in line:
                score += 1
            if re.search(r"报名|截止|提交|领取", line):
                score += 1
            if kind == "unknown":
                score += 2  # 语境不明确，优先级低
            if end_date is None:
                score += 2
            elif end_date > far_limit:
                score += 10  # 超过一年的日期大概率是笔误或长期有效
            candidates.append((score, end_date or datetime.date.max, display, end_date,
                               end_date))

    if not candidates and not dl_cands:
        # 正文抓到了，但没有明确时间（返回空结果而非 None，便于缓存、不重复抓取）
        return {"time": None, "mode": None, "deadline": None,
                "end": None, "deadline_date": None}
    # 截止时间：有截止语境时，取推文里所有出现时间中最早的那个
    deadline = deadline_date = None
    if dl_cands:
        pool = list(dl_cands)
        for c in candidates:
            d0 = c[4] or c[3]
            if d0:
                pool.append((d0, c[2]))
        deadline_date, deadline = min(pool, key=lambda x: x[0])
    if candidates:
        candidates.sort(key=lambda x: (x[0], -x[1].toordinal()))
        best_score = candidates[0][0]
        top = []
        for c in candidates:
            if c[0] == best_score and all(c[2] != t[2] for t in top):
                top.append(c)
        if len(top) > 1:
            # 一篇文章有多个互不包含的活动时间段（多批次）时，全部列出；
            # 被更长区间覆盖的单个日期不再重复单列
            def _span(c):
                return (c[4], c[3] or c[1])
            kept = []
            for c in top:
                s, e = _span(c)
                covered = False
                for o in top:
                    if o is c:
                        continue
                    os_, oe = _span(o)
                    if None in (s, e, os_, oe):
                        continue
                    if os_ <= s and e <= oe and (os_, oe) != (s, e):
                        covered = True
                        break
                if not covered:
                    kept.append(c)
            if not kept:
                kept = top[:1]
            kept.sort(key=lambda c: (_span(c)[0] or c[1], _span(c)[1] or c[1]))
            display = "；".join(c[2] for c in kept)
            ends = [c[3] for c in kept if c[3]]
            end_date = max(ends) if ends else None
        else:
            _, _, display, end_date, _ = candidates[0]
    else:
        # 只有截止时间：活动以截止时间为准
        display, end_date = deadline, deadline_date
    online = bool(re.search(r"线上|腾讯会议|WPS\s*会议|直播|网络观看|zoom", full, re.I))
    offline = bool(re.search(r"地点|校区|报告厅|教室|图书馆|会堂|大学生活动中心|操场|体育馆", full))
    mode = "线上+线下" if (online and offline) else ("线上" if online else ("线下" if offline else "线上/线下"))
    return {"time": display, "mode": mode,
            "end": end_date.isoformat() if end_date else None,
            "deadline": deadline,
            "deadline_date": deadline_date.isoformat() if deadline_date else None}


def extract_event_time(url):
    """打开活动详情页，解析明确时间与参与形式；无明确时间返回 None。"""
    try:
        # 公众号正文可达数 MB，9 秒常抓不完导致条目被误判为「无时间」
        raw = fetch(url, timeout=20)
    except Exception:
        return None
    return parse_event_from_raw(raw)


def analyze_article(url):
    """读取单篇公众号/网页文章，返回标题与明确时间信息。"""
    try:
        raw = fetch(url, timeout=12)
    except Exception as exc:
        print("[WARN] 文章抓取失败 %s: %s" % (url, exc))
        return {"title": None, "time": None, "mode": None}
    m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', raw)
    if not m:
        m = re.search(r"<title>(.*?)</title>", raw, re.S | re.I)
    title = clean_text(m.group(1)) if m else None
    info = parse_event_from_raw(raw) or {}
    return {"title": title, "time": info.get("time"), "mode": info.get("mode")}


def fetch_arxiv(limit=12):
    try:
        xml_text = fetch(ARXIV_URL, timeout=18)
    except Exception as exc:
        print("[WARN] arXiv 抓取失败: %s" % exc)
        return []
    ns = {"a": "http://www.w3.org/2005/Atom"}
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        print("[WARN] arXiv XML 解析失败: %s" % exc)
        return []
    out = []
    for entry in root.findall("a:entry", ns):
        out.append({
            "title": clean_text(entry.findtext("a:title", "", ns)),
            "url": entry.findtext("a:id", "", ns).strip(),
            "date": entry.findtext("a:published", "", ns)[:10],
            "summary": clean_text(entry.findtext("a:summary", "", ns))[:180],
        })
        if len(out) >= limit:
            break
    return out


def read_lines(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]


def read_links():
    out = []
    for line in read_lines(LINKS_FILE):
        if "|" in line:
            title, url = [x.strip() for x in line.split("|", 1)]
        else:
            url = line
            title = urllib.parse.urlparse(url).netloc or url
        if url.startswith("http"):
            out.append({"title": title, "url": url})
    return out


def load_cache():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_cache(data):
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def esc(s):
    return html.escape(str(s), quote=True)


NOCACHE_META = (
    '<meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">'
    '<meta http-equiv="Pragma" content="no-cache">'
    '<meta http-equiv="Expires" content="0">'
)

COMMON_CSS = """
:root{--bg:#eef3f9;--card:#fff;--ink:#182534;--sub:#6b7b8f;--line:#e6ecf4;
--accent:#1668dc;--accent2:#0fa3a3;--orange:#e67e22;--purple:#7c5cdb;
--shadow:0 2px 10px rgba(22,60,110,.04)}
*{box-sizing:border-box}
body{margin:0;padding:20px 14px 52px;color:var(--ink);line-height:1.62;
font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
background:radial-gradient(1100px 520px at 8% -12%,#dbeaff,transparent 62%),
radial-gradient(900px 460px at 100% -6%,#ddf6f4,transparent 58%),var(--bg)}
.wrap{max-width:880px;margin:0 auto}
header{position:relative;overflow:hidden;background:linear-gradient(128deg,#1255cf 0%,#1668dc 48%,#0fa3a3 100%);
color:#fff;border-radius:18px;padding:26px 24px 22px;margin-bottom:16px;
box-shadow:0 4px 16px rgba(18,85,207,.10)}
header h1{margin:0 0 6px;font-size:23px;font-weight:750;letter-spacing:.3px}
.topbar{display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap}
.topbar p{margin:0;opacity:.92;font-size:13px}
.topnav{display:flex;gap:14px;flex-wrap:wrap}
.topnav a{font-size:13px;color:rgba(255,255,255,.88);text-decoration:none;font-weight:600;
padding:3px 2px;border-radius:4px}
.topnav a:hover{color:#fff;text-decoration:underline;background:rgba(255,255,255,.16)}
.stats{display:flex;gap:16px;flex-wrap:wrap;font-size:12px;color:var(--sub);margin-bottom:14px}
.stat+.stat:before{content:"·";margin-right:16px;color:var(--sub);opacity:.5}
.stat{display:inline;background:none;border:none;padding:0;box-shadow:none}
.stat b{font-size:13px;color:var(--ink);margin-right:3px}
.stat span{font-size:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:15px;
padding:18px 20px;margin-bottom:14px;box-shadow:var(--shadow)}
.card h2{margin:0 0 12px;font-size:16px;font-weight:700;display:flex;align-items:center;gap:9px}
.dot{width:9px;height:9px;border-radius:50%;background:var(--accent);display:inline-block;flex:none}
ul{list-style:none;margin:0;padding:0}
li{padding:9px 2px;border-bottom:1px dashed var(--line);font-size:14px}
li:last-child{border-bottom:none}
a{color:var(--ink);text-decoration:none}
a:hover{color:var(--accent)}
.tag,.mode_tag,.src_tag,.dl_tag{display:inline-block;font-size:10px;line-height:1.5;
border-radius:6px;padding:2px 7px;margin:0 6px 4px 0;vertical-align:1px;white-space:nowrap}
.tag{color:var(--orange);background:#fff3e6;font-weight:650}
.src_tag{color:var(--accent);background:#e8f1ff;font-weight:650}
.mode_tag{color:#0b7a7a;background:#e2f6f5}
.dl_tag{color:#c0392b;background:#fdecea;font-weight:650}
.act_title{display:block;margin-top:1px;font-weight:550}
li:hover .act_title{color:var(--accent)}
.paper .date{font-size:11px;color:var(--accent2);margin-right:7px;font-weight:650}
.empty{color:var(--sub);font-size:13px;padding:6px 0}
footer{text-align:center;color:var(--sub);font-size:11px;margin-top:22px}
@media(max-width:600px){header{padding:20px 18px}.card{padding:15px 15px}
.stats{grid-template-columns:repeat(2,1fr)}
.topbar{align-items:flex-start;flex-direction:column;gap:8px}}
"""


def render(sections, papers, todos, generated, activities=None, mp_count=0,
           notices=None):
    """每日简报首页：活动（搜索/分类筛选/封面）+ arXiv + 各页面入口。"""
    activities = activities or []
    total = sum(len(items) for _, items in sections)

    # 活动默认按时间从早到晚排（不再按分类成块排列），分类只作筛选芯片
    sorted_acts = sorted(activities, key=activity_sort_key)
    cat_counts = {}
    for it in activities:
        cat = classify_activity(it["title"])
        cat_counts[cat] = cat_counts.get(cat, 0) + 1

    chips = ['<button class="chip active" data-cat="">全部</button>']
    for cat, _ in CATEGORY_RULES:
        n = cat_counts.get(cat)
        if n:
            chips.append('<button class="chip" data-cat="%s">%s %d</button>'
                         % (esc(cat), esc(cat), n))

    parts = ["""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">__NOCACHE__
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>天大 · 每日校园活动简报</title>
<style>__CSS__
.toolbar{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 12px}
.toolbar input{flex:1;min-width:200px;padding:9px 12px;border:1px solid var(--line);
border-radius:10px;background:#fff;color:var(--ink);font-size:13px;outline:none}
.toolbar input:focus{border-color:var(--accent)}
.chips{display:flex;gap:7px;flex-wrap:wrap;margin-bottom:10px}
.chip{border:1px solid var(--line);background:#fff;color:var(--sub);font-size:12px;
font-weight:600;padding:4px 10px;border-radius:999px;cursor:pointer;transition:.15s}
.chip:hover{border-color:#c9dcf7;color:var(--accent)}
.chip.active{background:var(--accent);border-color:var(--accent);color:#fff}
.act-card{display:flex;gap:11px;align-items:flex-start;padding:11px 2px}
.act-card .thumbcol{width:72px;flex:none;display:flex;flex-direction:column;align-items:center;gap:4px}
.act-card .thumbwrap{position:relative;width:58px;height:58px}
.act-card .thumb{display:block;width:58px;height:58px;border-radius:10px;object-fit:cover;
border:1px solid var(--line);background:#eef3f9;position:relative;z-index:1}
.act-card .thumbwrap .ph{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
border-radius:10px;background:#e8f1ff;color:var(--accent);font-size:20px;font-weight:700}
.act-card .src{width:100%;font-size:10px;line-height:1.3;color:var(--sub);text-align:center;
word-break:break-all;text-wrap:balance;max-height:26px;overflow:hidden}
.act-card .body{min-width:0;flex:1}
.act-card .meta{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:1px}
@media(max-width:600px){.act-card .thumbcol{width:64px}.act-card .src{font-size:9px}}
.count-hint{color:var(--sub);font-size:12px;margin:0 0 2px}
.notice-row a{display:block;font-size:13px;font-weight:550}
.notice-row .date{display:block;font-size:11px;color:var(--sub);margin-top:1px}
.notice-group{margin-bottom:6px}
.notice-cat{width:100%;display:flex;align-items:center;justify-content:space-between;
border:1px solid var(--line);background:#f8fafc;border-radius:10px;padding:8px 12px;
font-size:13px;font-weight:600;color:var(--ink);cursor:pointer;font-family:inherit;text-align:left}
.notice-cat:hover,.notice-cat.open{border-color:var(--accent);color:var(--accent)}
.notice-cat .cat-num{font-size:11px;font-weight:500;color:var(--sub)}
.notice-list{padding:4px 2px 2px}
</style></head><body><div class="wrap">
<header>
<h1>天大 · 每日校园活动</h1>
<div class="topbar">
<p>__ACTS__ 条活动 · __GEN_SHORT__ 更新</p>
<div class="topnav">
<a href="/calendar.html?v=__V__">日历</a>
<a href="/all.html?v=__V__">全部推文</a>
<a href="/sources.html?v=__V__">来源</a>
<a href="http://YOUR_SERVER_IP:4000" target="_blank" rel="noopener">后台</a>
<a href="/feed.xml">RSS</a>
</div>
</div>
</header>
""".replace("__CSS__", COMMON_CSS).replace("__NOCACHE__", NOCACHE_META).replace("__V__", generated.replace(" ", "-").replace(":", ""))
        .replace("__GENERATED__", esc(generated))
        .replace("__ACTS__", str(len(activities)))
        .replace("__MPS__", str(mp_count))
        .replace("__PAPERS__", str(len(papers)))
        .replace("__GEN_SHORT__", esc(generated.split()[-1] if " " in generated else generated))]

    parts.append(
        '<div class="card"><h2><span class="dot" style="background:var(--orange)"></span>'
        '活动</h2>'
    )
    if activities:
        parts.append('<div class="toolbar"><input id="actSearch" type="search" placeholder="搜索活动…"></div>')
        parts.append('<div class="chips" id="chips">%s</div>' % "".join(chips))
        parts.append('<p class="count-hint" id="actCount" style="display:none"></p>')
        parts.append('<div id="actList"><ul>')
        for it in sorted_acts:
            cat = classify_activity(it["title"])
            # 有截止时间就只显示最早的截止（取推文所有出现时间的最早）；没有截止才显示活动时间
            deadline = it.get("deadline") or ""
            time_txt = it.get("time") or ""
            tags = []
            if deadline:
                tags.append('<span class="dl_tag">截止 %s</span>' % esc(deadline))
            elif time_txt:
                tags.append('<span class="tag">%s</span>' % esc(time_txt))
            img = ('<img class="thumb" src="%s" loading="lazy" alt="" onerror="this.remove()">'
                   % esc(it["cover"])) if it.get("cover") else ""
            src0 = it["source"] or ""
            ph = esc(src0[:1]) if src0 else "·"
            left = ('<div class="thumbcol"><div class="thumbwrap">%s<span class="ph">%s</span></div>'
                    '<div class="src" title="%s">%s</div></div>'
                    % (img, ph, esc(src0), esc(src0)))
            search = (it["title"] + " " + it["source"]).lower()
            parts.append(
                '<li class="act-card" data-cat="%s" data-search="%s">%s'
                '<div class="body">'
                '<div class="meta">%s</div>'
                '<a class="act_title" href="%s" target="_blank" rel="noopener">%s</a></div></li>'
                % (esc(cat), esc(search), left, "".join(tags),
                   esc(it["url"]), esc(it["title"]))
            )
        parts.append("</ul></div>")
        parts.append('</div><div id="noAct" class="empty" style="display:none">没有匹配的活动，换个关键词或分类试试。</div>')
        parts.append("""<script>
(function(){
  var cards=[].slice.call(document.querySelectorAll('#actList .act-card'));
  var chips=[].slice.call(document.querySelectorAll('#chips .chip'));
  var input=document.getElementById('actSearch'), cat='';
  function apply(){
    var q=(input.value||'').trim().toLowerCase(), n=0;
    cards.forEach(function(c){
      var ok=(!cat||c.dataset.cat===cat)&&(!q||c.dataset.search.indexOf(q)>=0);
      c.style.display=ok?'':'none'; if(ok)n++;
    });
    var el=document.getElementById('actCount');
    el.style.display=(q||cat)?'block':'none';
    el.textContent='显示 '+n+' / '+cards.length+' 条';
    document.getElementById('noAct').style.display=n?'none':'block';
  }
  chips.forEach(function(ch){ch.addEventListener('click',function(){
    chips.forEach(function(x){x.classList.remove('active');});
    ch.classList.add('active'); cat=ch.dataset.cat||''; apply();
  });});
  input.addEventListener('input',apply); apply();
})();
</script>""")
    else:
        parts.append(
            '<div class="empty">暂无未过期且写明时间的活动，可查看 <a href="/all.html?v=__V__">全部推文</a>。</div>'
        )
    parts.append("</div>")

    notices = notices or []
    if notices:
        groups = {}
        for it in notices:
            groups.setdefault(notice_category(it["title"]), []).append(it)
        cat_order = [c for c, _ in NOTICE_CATS] + ["其他通知"]
        group_html = []
        for cat in cat_order:
            items = groups.get(cat)
            if not items:
                continue
            lines = []
            for it in items:
                search = (it["title"] + " " + (it.get("source") or "")).lower()
                lines.append(
                    '<li class="notice-row" data-search="%s">'
                    '<a href="%s" target="_blank" rel="noopener">%s</a>'
                    '<span class="date">%s · %s</span></li>'
                    % (esc(search), esc(it["url"]), esc(it["title"]),
                       esc(it.get("date") or ""), esc(it.get("source") or ""))
                )
            group_html.append(
                '<div class="notice-group"><button class="notice-cat" type="button">'
                '%s<span class="cat-num">%d</span></button>'
                '<ul class="notice-list" style="display:none">%s</ul></div>'
                % (esc(cat), len(items), "".join(lines))
            )
        parts.append(
            '<div class="card"><h2><span class="dot" style="background:var(--purple)"></span>'
            '校园通知</h2>'
            '<div class="toolbar"><input id="noticeSearch" type="search" placeholder="搜索通知…"></div>'
            '<p class="count-hint" id="noticeCount">点击分类展开</p>'
            '<div id="noticeGroups">%s</div>'
            '<div id="noticeNone" class="empty" style="display:none">没有匹配的通知</div></div>'
            % "".join(group_html)
        )
        parts.append("""<script>
(function(){
  var TOTAL=%d, box=document.getElementById('noticeGroups');
  var groups=[].slice.call(box.querySelectorAll('.notice-group'));
  var input=document.getElementById('noticeSearch');
  function setOpen(g,open){
    g.querySelector('.notice-list').style.display=open?'block':'none';
    g.querySelector('.notice-cat').classList.toggle('open',open);
  }
  groups.forEach(function(g){
    g.querySelector('.notice-cat').addEventListener('click',function(){
      setOpen(g,g.querySelector('.notice-list').style.display==='none');
    });
  });
  function apply(){
    var q=(input.value||'').trim().toLowerCase(),n=0;
    groups.forEach(function(g){
      var rows=[].slice.call(g.querySelectorAll('.notice-row')),m=0;
      rows.forEach(function(r){
        var ok=!q||r.dataset.search.indexOf(q)>=0;
        r.style.display=ok?'':'none'; if(ok){m++;n++;}
      });
      g.style.display=m?'':'none';
      if(q&&m) setOpen(g,true); else if(!q) setOpen(g,false);
    });
    document.getElementById('noticeCount').textContent=
      q?('显示 '+n+' / '+TOTAL):'点击分类展开';
    document.getElementById('noticeNone').style.display=n?'none':'block';
  }
  input.addEventListener('input',apply); apply();
})();
</script>""" % len(notices))

    parts.append('<div class="card"><h2><span class="dot" style="background:var(--accent2)"></span>arXiv 前沿</h2>')
    if papers:
        parts.append("<ul>")
        for p in papers:
            parts.append(
                '<li class="paper"><span class="date">%s</span>'
                '<a href="%s" target="_blank" rel="noopener">%s</a></li>'
                % (esc(p["date"]), esc(p["url"]), esc(p["title"]))
            )
        parts.append("</ul>")
    else:
        parts.append('<div class="empty">暂未获取到（稍后自动重试）</div>')
    parts.append("</div>")

    parts.append(
        '<footer>活动以学校官方通知为准</footer>'
        "</div></body></html>"
    )
    return "".join(parts), total


def render_calendar_page(activities, generated, mp_count=0):
    """活动日历页：按月展示有明确日期的活动，点击日期查看当天活动。"""
    events = []
    for it in activities:
        # 日历按截止时间落日期；无截止时间则用活动结束日
        date = it.get("deadline_date") or (it.get("end") or "")[:10]
        if not date:
            continue
        events.append({
            "date": date, "title": it["title"], "source": it["source"],
            "time": it["time"], "kind": "dl" if it.get("deadline") else "ev",
            "deadline": it.get("deadline") or "", "url": it["url"],
            "slot": _time_slot(it.get("deadline") or it.get("time") or ""),
            "t": _time_text(it.get("deadline") or it.get("time") or ""),
        })
    events.sort(key=lambda e: (e["date"], e["slot"], e["title"]))
    today = datetime.datetime.now(CST).date()
    this_month = "%04d-%02d" % (today.year, today.month)
    future = sorted(e["date"] for e in events if e["date"] >= str(today))
    if events and not any(e["date"][:7] == this_month for e in events):
        initial = (future[0] if future else max(e["date"] for e in events))[:7]
    else:
        initial = this_month
    ev_json = json.dumps(events, ensure_ascii=False).replace("</", "<\\/")
    page = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">__NOCACHE__
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>活动日历 · 天大简报</title>
<style>__CSS__
.cal-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}
.cal-head h2{margin:0}
.cal-nav{display:flex;gap:6px}
.cal-nav button{border:1px solid var(--line);background:#fff;border-radius:9px;padding:5px 10px;
font-size:13px;color:var(--ink);cursor:pointer}
.cal-nav button:hover{border-color:var(--accent);color:var(--accent)}
.cal{display:grid;grid-template-columns:repeat(7,1fr);gap:6px}
.wd{text-align:center;font-size:11px;color:var(--sub);padding:4px 0;font-weight:700}
.cell{position:relative;min-height:64px;border:1px solid var(--line);border-radius:10px;
padding:6px 7px;background:#fff;cursor:default;transition:.15s}
.cell.empty{border:none;background:transparent}
.cell.has{cursor:pointer;border-color:#bcd6f7;background:#f7fbff}
.cell.has:hover{border-color:var(--accent);transform:translateY(-1px)}
.cell.sel{border-color:var(--accent);box-shadow:0 0 0 2px rgba(22,104,220,.18)}
.cell.today .d{background:var(--accent);color:#fff;border-radius:50%}
.cell .d{display:inline-block;font-size:12px;font-weight:650;width:22px;height:22px;
line-height:22px;text-align:center}
.cell .dots{display:flex;gap:3px;flex-wrap:wrap;margin-top:3px}
.cell .dots i{width:6px;height:6px;border-radius:50%;background:var(--orange)}
.cell .dots i.dl{background:#c0392b}
.cell .mini{font-size:10px;color:var(--accent);margin-top:2px;overflow:hidden;
text-overflow:ellipsis;white-space:nowrap}
.ev{padding:10px 2px;border-bottom:1px dashed var(--line)}
.ev:last-child{border-bottom:none}
.ev .meta{margin-bottom:3px}
.ev .t{font-size:14px;font-weight:600}
.ev .sub{font-size:12px;color:var(--sub);margin-top:2px}
.day-title{font-size:13px;color:var(--accent);font-weight:700;margin:14px 0 4px;padding-bottom:3px;border-bottom:1px solid var(--line)}
</style></head><body><div class="wrap">
<header>
<h1>活动日历</h1>
<div class="topbar">
<p>更新于 __GENERATED__</p>
<div class="topnav">
<a href="/?v=__V__">每日简报</a>
<a href="/all.html?v=__V__">全部推文</a>
<a href="/sources.html?v=__V__">来源</a>
<a href="http://YOUR_SERVER_IP:4000" target="_blank" rel="noopener">后台</a>
</div>
</div>
</header>
<div class="card">
<div class="cal-head"><h2 id="calTitle"></h2>
<div class="cal-nav"><button id="prev">‹ 上月</button><button id="today">本月</button><button id="next">下月 ›</button></div></div>
<div class="cal" id="cal"></div>
</div>
<div class="card">
<h2 id="listTitle">本月活动</h2>
<div id="eventList"></div>
</div>
<footer>红点＝截止日期　橙点＝活动日期</footer>
</div>
<script>
var EVENTS = __EVENTS__;
var state = {y: __INIT_Y__, m: __INIT_M__}, selected = '';
function pad(n){return n<10?'0'+n:''+n;}
function ym(){return state.y+'-'+pad(state.m);}
function evOn(d){return EVENTS.filter(function(e){return e.date===d;});}
function renderCal(){
  var cal=document.getElementById('cal'); cal.innerHTML='';
  document.getElementById('calTitle').textContent=state.y+'年'+state.m+'月';
  ['一','二','三','四','五','六','日'].forEach(function(w){
    var x=document.createElement('div'); x.className='wd'; x.textContent=w; cal.appendChild(x);
  });
  var first=new Date(state.y, state.m-1, 1).getDay(); var offset=(first+6)%7;
  var days=new Date(state.y, state.m, 0).getDate();
  var todayStr='__TODAY__';
  for(var i=0;i<offset;i++){var b=document.createElement('div');b.className='cell empty';cal.appendChild(b);}
  for(var d=1; d<=days; d++){
    var ds=ym()+'-'+pad(d); var evs=evOn(ds);
    var c=document.createElement('div');
    c.className='cell'+(evs.length?' has':'')+(ds===todayStr?' today':'')+(ds===selected?' sel':'');
    c.innerHTML='<span class="d">'+d+'</span>'+(evs.length?'<div class="dots">'+evs.slice(0,4).map(function(e){return '<i class="'+(e.kind==='dl'?'dl':'')+'"></i>';}).join('')+'</div><div class="mini">'+evs[0].title.replace(/</g,'&lt;').slice(0,8)+'</div>':'');
    if(evs.length){(function(day){c.addEventListener('click',function(){selected=day;renderCal();renderList();});})(ds);}
    cal.appendChild(c);
  }
  var tail=(7-(offset+days)%7)%7;
  for(var j=0;j<tail;j++){var e=document.createElement('div');e.className='cell empty';cal.appendChild(e);}
}
function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}
function renderList(){
  var box=document.getElementById('eventList'), title=document.getElementById('listTitle');
  var arr, t;
  if(selected){ arr=evOn(selected); t=selected.slice(5).replace('-','月')+'日'; }
  else { arr=EVENTS.filter(function(e){return e.date.slice(0,7)===ym();})
           .sort(function(a,b){return a.date!==b.date?(a.date<b.date?-1:1):(a.slot-b.slot);}); t='活动'; }
  title.textContent=t+'（'+arr.length+'）';
  if(!arr.length){box.innerHTML='<div class="empty">该时间段暂无活动</div>';return;}
  var groups={}, order=[];
  arr.forEach(function(e){ if(!groups[e.date]){groups[e.date]=[];order.push(e.date);} groups[e.date].push(e); });
  box.innerHTML=order.map(function(d){
    var head=selected?'':'<div class="day-title">'+d.slice(5).replace('-','月')+'日</div>';
    return head+groups[d].map(function(e){
      var isDl=e.kind==='dl', tag='';
      if(isDl){ tag='<span class="dl_tag">截止时间'+(e.t?' '+esc(e.t):'')+'</span>'; }
      else if(e.t){ tag='<span class="tag">活动时间 '+esc(e.t)+'</span>'; }
      return '<div class="ev"><div class="meta">'+tag+
        '<span class="src_tag">'+esc(e.source)+'</span>'+
        '</div>'+
        '<a class="act_title" href="'+esc(e.url)+'" target="_blank" rel="noopener">'+esc(e.title)+'</a></div>';
    }).join('');
  }).join('');
}
document.getElementById('prev').onclick=function(){state.m--;if(state.m<1){state.m=12;state.y--;}selected='';renderCal();renderList();};
document.getElementById('next').onclick=function(){state.m++;if(state.m>12){state.m=1;state.y++;}selected='';renderCal();renderList();};
document.getElementById('today').onclick=function(){var d=new Date();state={y:d.getFullYear(),m:d.getMonth()+1};selected='';renderCal();renderList();};
renderCal(); renderList();
</script></body></html>"""
    page = (page.replace("__CSS__", COMMON_CSS).replace("__NOCACHE__", NOCACHE_META).replace("__V__", generated.replace(" ", "-").replace(":", ""))
                .replace("__GENERATED__", esc(generated))
                .replace("__EVENTS__", ev_json)
                .replace("__TODAY__", str(today))
                .replace("__INIT_Y__", initial[:4])
                .replace("__INIT_M__", str(int(initial[5:7]))))
    return page


def render_sources_page(feeds, wewe_items, generated):
    """来源状态页：各公众号最近同步时间、健康状态与最新推文日期。"""
    latest_by_mp = {}
    for it in wewe_items:
        mp = it.get("mp") or ""
        d = (it.get("date_modified") or "")[:10]
        if mp and d > latest_by_mp.get(mp, ""):
            latest_by_mp[mp] = d
    now = datetime.datetime.now(CST)
    rows = []
    ok = delayed = never = 0
    src = []
    for f in feeds:
        mp = f.get("mpName") or f.get("id") or "未知"
        raw_st = f.get("syncTime")
        st_dt = None
        if raw_st:
            try:
                st_dt = datetime.datetime.fromtimestamp(int(raw_st), CST)
            except Exception:
                st_dt = None
        age = (now - st_dt).total_seconds() / 3600 if st_dt else None
        if age is None:
            status, cls = "从未同步", "warn"; never += 1
        elif age <= 32:
            status, cls = "正常", "ok"; ok += 1
        else:
            status, cls = "延迟", "warn"; delayed += 1
        src.append({
            "mp": mp, "id": f.get("id") or "", "cover": f.get("mpCover") or "",
            "sync": st_dt.strftime("%m-%d %H:%M") if st_dt else "—",
            "sort": raw_st or 0, "status": status, "cls": cls,
            "latest": latest_by_mp.get(mp, "—"),
        })
    src.sort(key=lambda x: x["sort"], reverse=True)
    for r in src:
        av = ('<img class="avatar" src="%s" loading="lazy" alt="" onerror="this.remove()">' % esc(r["cover"])) if r["cover"] else '<span class="avatar ph"></span>'
        rows.append(
            '<li class="src-row">%s<div class="info"><b>%s</b>'
            '<span>最近同步：%s ｜ 最新推文：%s</span></div>'
            '<span class="badge %s">%s</span></li>'
            % (av, esc(r["mp"]), esc(r["sync"]), esc(r["latest"]), r["cls"], esc(r["status"]))
        )
    if not rows:
        rows.append('<li class="empty">暂未获取到来源状态（WeWe RSS 未就绪）</li>')
    acct_html = ""
    try:
        acct = fetch_bridge_account_status()
        if acct:
            chips = []
            for a in acct.get("accounts") or []:
                age = a.get("webSessionAgeSec")
                fresh = a.get("hasWebSession")
                label = "会话正常" if fresh else "会话缺失"
                chips.append(
                    '<span class="acct-chip %s">%s · %s</span>'
                    % ("ok" if fresh else "warn",
                       esc(a.get("name") or a.get("vid") or "账号"),
                       esc(label)))
            if acct.get("circuitOpen"):
                chips.append('<span class="acct-chip warn">限流熔断中</span>')
            if chips:
                acct_html = (
                    '<div class="card"><h2><span class="dot" style="background:var(--accent2)"></span>'
                    '微信读书账号</h2><div class="acct-row">%s</div></div>'
                    % "".join(chips))
    except Exception:
        pass
    page = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">__NOCACHE__
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>来源状态 · 天大简报</title>
<style>__CSS__
.stats .stat b{color:var(--accent)}
.src-row{display:flex;align-items:center;gap:11px;padding:10px 2px;border-bottom:1px dashed var(--line)}
.src-row:last-child{border-bottom:none}
.avatar{width:38px;height:38px;border-radius:10px;object-fit:cover;flex:none;border:1px solid var(--line);background:#eef3f9}
.avatar.ph{display:inline-block}
.info{flex:1;min-width:0}
.info b{display:block;font-size:14px;font-weight:600}
.info span{font-size:11px;color:var(--sub)}
.badge{font-size:11px;font-weight:700;border-radius:999px;padding:3px 9px;white-space:nowrap}
.badge.ok{color:#17734f;background:#e3f7ee}
.badge.warn{color:#b45309;background:#fff3e0}
.acct-row{display:flex;gap:8px;flex-wrap:wrap}
.acct-chip{font-size:12px;font-weight:600;border-radius:999px;padding:5px 12px}
.acct-chip.ok{color:#17734f;background:#e3f7ee}
.acct-chip.warn{color:#b45309;background:#fff3e0}
</style></head><body><div class="wrap">
<header>
<h1>来源状态</h1>
<div class="topbar">
<p>更新于 __GENERATED__ · 超 32 小时标「延迟」</p>
<div class="topnav">
<a href="/?v=__V__">每日简报</a>
<a href="/all.html?v=__V__">全部推文</a>
<a href="/calendar.html?v=__V__">活动日历</a>
<a href="http://YOUR_SERVER_IP:4000" target="_blank" rel="noopener">后台</a>
</div>
</div>
</header>
<div class="stats">
<div class="stat"><b>__TOTAL__</b><span>公众号</span></div>
<div class="stat"><b>__OK__</b><span>正常</span></div>
<div class="stat"><b>__DELAY__</b><span>延迟</span></div>
<div class="stat"><b>__NEVER__</b><span>未同步</span></div>
</div>
<div class="card"><h2><span class="dot"></span>公众号同步情况</h2><ul>__ROWS__</ul></div>
__ACCT__
<footer>每日 05:30 / 17:30 更新</footer>
</div></body></html>"""
    return (page.replace("__CSS__", COMMON_CSS).replace("__NOCACHE__", NOCACHE_META).replace("__V__", generated.replace(" ", "-").replace(":", ""))
                .replace("__GENERATED__", esc(generated))
                .replace("__TOTAL__", str(len(src)))
                .replace("__OK__", str(ok))
                .replace("__DELAY__", str(delayed))
                .replace("__NEVER__", str(never))
                .replace("__ACCT__", acct_html)
                .replace("__ROWS__", "".join(rows)))


def render_rss(activities, generated):
    """把筛选后的活动输出为 RSS 2.0，便于用阅读器订阅。"""
    def cdata(s):
        return "<![CDATA[" + str(s).replace("]]>", "]]]]><![CDATA[>") + "]]>"
    items = []
    for it in activities:
        if it.get("deadline"):
            desc = "截止：%s ｜ 形式：%s ｜ 来源：%s" % (it["deadline"], it["mode"], it["source"])
        else:
            desc = "时间：%s ｜ 形式：%s ｜ 来源：%s" % (it["time"], it["mode"], it["source"])
        items.append(
            "<item><title>%s</title><link>%s</link><guid isPermaLink=\"false\">%s</guid>"
            "<description>%s</description></item>"
            % (cdata(it["title"]), esc(it["url"]), esc(it["url"]), cdata(desc))
        )
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<rss version="2.0"><channel>'
            '<title>天大 · 每日校园活动简报</title>'
            '<link>https://YOUR_DOMAIN/</link>'
            '<description>只收录写明时间且未过期的天津大学校园活动</description>'
            '<language>zh-CN</language>%s</channel></rss>' % "".join(items))


def render_all_page(items, generated, mp_count=0):
    """渲染全部公众号推文页：每条推文后标注来源公众号，支持按公众号筛选与搜索。"""
    mps = sorted({it.get("mp") or "未知公众号" for it in items})
    options = ['<option value="">全部公众号（%d 个）</option>' % mp_count]
    for mp in mps:
        options.append('<option value="%s">%s</option>' % (esc(mp), esc(mp)))
    rows = []
    for it in items:
        mp = it.get("mp") or "未知公众号"
        dt = (it.get("date_modified") or "")[:10]
        thumb = ('<img class="thumb" src="%s" loading="lazy" alt="" onerror="this.remove()">'
                 % esc(it["cover"])) if it.get("cover") else ""
        rows.append(
            '<li class="row" data-mp="%s" data-title="%s">%s'
            '<div class="row_body"><div class="meta"><span class="mp">%s</span>'
            '<span class="date">%s</span></div>'
            '<a class="row_title" href="%s" target="_blank" rel="noopener">%s</a></div></li>'
            % (esc(mp), esc(it["title"].lower()), thumb,
               esc(mp), esc(dt), esc(it["url"]), esc(it["title"]))
        )
    return ("""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">__NOCACHE__
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>全部公众号推文 · 天大简报</title>
<style>__CSS__
.toolbar{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px}
.toolbar select,.toolbar input{flex:1;min-width:180px;padding:9px 12px;border:1px solid var(--line);
border-radius:10px;background:#fff;color:var(--ink);font-size:13px;outline:none}
.toolbar select:focus,.toolbar input:focus{border-color:var(--accent)}
.row{padding:10px 2px;display:flex;gap:12px;align-items:center}
.row .meta{display:flex;align-items:center;gap:9px;margin-bottom:2px}
.row_body{flex:1;min-width:0}
.row .thumb{width:48px;height:48px;border-radius:9px;object-fit:cover;flex:none;
border:1px solid var(--line);background:#eef3f9}
.mp{display:inline-block;font-size:11px;font-weight:700;color:var(--accent);
background:#e8f1ff;border-radius:6px;padding:2px 8px}
.date{font-size:11px;color:var(--sub)}
.row_title{font-size:14px;font-weight:550;display:block}
.row:hover .row_title{color:var(--accent)}
#count{font-size:12px;color:var(--sub);margin:0 0 10px}
</style></head><body><div class="wrap">
<header>
<h1>全部推文</h1>
<div class="topbar">
<p>__TOTAL__ 篇 · 更新于 __GENERATED__</p>
<div class="topnav">
<a href="/?v=__V__">每日简报</a>
<a href="/calendar.html?v=__V__">活动日历</a>
<a href="/sources.html?v=__V__">来源</a>
<a href="http://YOUR_SERVER_IP:4000" target="_blank" rel="noopener">后台</a>
</div>
</div>
</header>
<div class="card">
<div class="toolbar">
<select id="mpFilter">__OPTIONS__</select>
<input id="kw" type="search" placeholder="搜索标题…">
</div>
<p id="count"></p>
<ul id="list">__ROWS__</ul>
<div id="none" class="empty" style="display:none">没有匹配的推文</div>
</div>
</div>
<script>
var rows=Array.prototype.slice.call(document.querySelectorAll('#list .row'));
var sel=document.getElementById('mpFilter'),kw=document.getElementById('kw');
function apply(){var mp=sel.value,q=kw.value.trim().toLowerCase(),n=0;
rows.forEach(function(r){var ok=(!mp||r.dataset.mp===mp)&&(!q||r.dataset.title.indexOf(q)>=0);
r.style.display=ok?'':'none';if(ok)n++;});
document.getElementById('count').textContent=(mp||q)?('显示 '+n+' / '+rows.length+' 条'):'';
document.getElementById('none').style.display=n?'none':'block';}
sel.addEventListener('change',apply);kw.addEventListener('input',apply);apply();
</script></body></html>
""".replace("__CSS__", COMMON_CSS).replace("__NOCACHE__", NOCACHE_META).replace("__V__", generated.replace(" ", "-").replace(":", ""))
        .replace("__MPS__", str(mp_count))
        .replace("__TOTAL__", str(len(items)))
        .replace("__GENERATED__", esc(generated))
        .replace("__OPTIONS__", "".join(options))
        .replace("__ROWS__", "".join(rows)))


def fetch_wewe_items():
    """从本机 WeWe RSS 拉取全部已订阅公众号近 14 天推文（JSON Feed 格式）。"""
    try:
        text = fetch(WEWE_FEED_URL, timeout=25)
    except Exception as exc:
        print("[INFO] WeWe RSS 未就绪或未部署: %s" % exc)
        return []
    try:
        feed = json.loads(text)
    except json.JSONDecodeError as exc:
        print("[WARN] WeWe RSS JSON 解析失败: %s" % exc)
        return []
    today = datetime.datetime.now(CST).date()
    out = []
    for item in feed.get("items", []):
        title = clean_title(clean_text(item.get("title") or ""))
        url = (item.get("url") or "").strip()
        if not title or not url.startswith("http"):
            continue
        dm = item.get("date_modified") or ""
        try:
            pub = datetime.date.fromisoformat(dm[:10])
            if (today - pub).days > 14:
                continue
        except Exception:
            pass
        author = item.get("author")
        mp = (author.get("name") or "") if isinstance(author, dict) else str(author or "")
        out.append({"title": title, "url": url, "date_modified": dm, "mp": mp,
                    "cover": item.get("image") or ""})
    out.sort(key=lambda x: x.get("date_modified") or "", reverse=True)
    return out


def fetch_wewe_feeds():
    """从 WeWe RSS 获取已订阅公众号列表（含同步时间、头像），失败返回空列表。"""
    try:
        url = "http://127.0.0.1:4000/trpc/feed.list?input=" + urllib.parse.quote('{"json":{}}')
        req = urllib.request.Request(url, headers={"Authorization": os.environ.get("AUTH_CODE", "CHANGE_ME")})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
        items = data.get("result", {}).get("data", {}).get("items", [])
        return items if isinstance(items, list) else []
    except Exception:
        return []


def fetch_bridge_account_status():
    """从本机桥接服务读取微信读书账号健康度（Web 会话是否有效）。"""
    try:
        req = urllib.request.Request("http://127.0.0.1:4100/api/v2/account/status")
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return None


def fetch_wewe_mp_count():
    """从 WeWe RSS 获取已订阅公众号总数，失败时回退到推文作者去重数。"""
    return len(fetch_wewe_feeds())


def main():
    cache = load_cache()
    # 清理已下线的官网栏目缓存与状态记录
    for k in list(cache):
        if k not in ("wewe", "arxiv", "event_time", "articles"):
            cache.pop(k, None)
    today = datetime.datetime.now(CST).date().isoformat()

    # WeWe RSS：先分出校园通知，其余推文全部按正文明确时间筛选进活动区
    wewe_items = fetch_wewe_items()
    notices = dedup_notices([it for it in wewe_items if NOTICE_RE.search(it["title"])])
    activity_items = [it for it in wewe_items if not NOTICE_RE.search(it["title"])]
    sections = [("公众号RSS · 星标订阅", activity_items)]

    papers = fetch_arxiv()
    if papers:
        cache["arxiv"] = papers
    else:
        papers = cache.get("arxiv", [])

    candidates = []
    seen_titles = set()
    for name, items in sections:
        short = name.split(" · ")[0]
        for it in items:
            title = it["title"]
            if title in seen_titles:
                continue
            if PAST_WORDS.search(title):
                continue
            seen_titles.add(title)
            candidates.append({
                "title": title, "url": it["url"],
                "source": it.get("mp") or short,
                "cover": it.get("cover") or ""
            })
    candidates = candidates[:400]

    detail_cache = cache.setdefault("event_time", {})
    today_str = today
    need = [c for c in candidates if (
        c["url"] not in detail_cache
        or detail_cache[c["url"]].get("checked") != today_str
    )]

    def check(c):
        res = extract_event_time(c["url"])
        return c["url"], res

    if need:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for url, res in pool.map(check, need):
                if res is None:
                    # 抓取失败不写缓存，留待下次运行重试，避免条目被永久丢弃
                    continue
                detail_cache[url] = {
                    "time": res["time"] if res else None,
                    "mode": res["mode"] if res else None,
                    "deadline": res.get("deadline") if res else None,
                    "deadline_date": res.get("deadline_date") if res else None,
                    "end": res.get("end") if res else None,
                    "checked": today_str,
                }

    activities = []
    seen_acts = set()

    def add_activity(title, url, source, time_str, mode, deadline=None,
                     end=None, cover=None, deadline_date=None):
        key = canon_event_title(title)
        if not key:
            return
        u = canonical_url(url)
        for a in activities:
            ak = canon_event_title(a["title"])
            same_url = bool(u) and canonical_url(a["url"]) == u
            same_title = key == ak
            a_day = (a.get("end") or "")[:10]
            b_day = (end or "")[:10]
            same_day = bool(a_day) and a_day == b_day
            a_tm = (a.get("time") or "")[:8]
            b_tm = (time_str or "")[:8]
            same_time = bool(a_tm) and a_tm == b_tm
            near = similar_title(key, ak) and (same_day or same_time)
            if same_url or same_title or near:
                # 合并来源，不丢任一发布单位；补齐更完整的字段
                parts = [p.strip() for p in a["source"].split(" / ") if p.strip()]
                if source and source not in parts and len(parts) < 3:
                    a["source"] = " / ".join(parts + [source])
                for fld, val in (("deadline", deadline), ("end", end),
                                 ("deadline_date", deadline_date), ("cover", cover)):
                    if val and not a.get(fld):
                        a[fld] = val
                return
        seen_acts.add(key)
        activities.append({
            "title": title, "url": url, "source": source,
            "time": time_str, "mode": mode or "线上/线下",
            "deadline": deadline, "deadline_date": deadline_date,
            "end": end, "cover": cover or "",
        })

    for c in candidates:
        d = detail_cache.get(c["url"])
        if not d:
            continue
        t, dl = d.get("time"), d.get("deadline")
        if not (t or dl):
            continue
        # 结束日或截止日早于今天即视为过期
        marks = [x for x in ((d.get("end") or "")[:10], d.get("deadline_date") or "") if x]
        if marks and min(marks) < today:
            continue
        add_activity(c["title"], c["url"], c["source"], t or dl,
                     d.get("mode"), dl, d.get("end"), c.get("cover"),
                     d.get("deadline_date"))

    # 收藏的公众号文章：自动抓标题与时间，有明确时间的一并进入活动区
    saved = read_links()
    article_cache = cache.setdefault("articles", {})
    need_articles = [s for s in saved if (
        s["url"] not in article_cache
        or article_cache[s["url"]].get("checked") != today_str
    )]
    if need_articles:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for s, info in zip(need_articles, pool.map(lambda x: analyze_article(x["url"]), need_articles)):
                article_cache[s["url"]] = {
                    "title": info["title"], "time": info["time"],
                    "mode": info["mode"], "checked": today_str,
                }
    for s in saved:
        a = article_cache.get(s["url"], {})
        if a.get("title") and (s["title"] == urllib.parse.urlparse(s["url"]).netloc or not s["title"]):
            s["title"] = clean_title(a["title"])
        if a.get("time"):
            add_activity(s["title"], s["url"], "公众号/收藏", a["time"], a.get("mode"))
    activities = activities[:30]

    # 微信封面图带防盗链，直接在页面里引用只会显示占位图；
    # 这里统一由服务器抓取并缓存到 /var/www/html/img，页面改引本地路径。
    feeds = fetch_wewe_feeds()
    all_cover_urls = [it.get("cover") for it in wewe_items if it.get("cover")]
    all_cover_urls += [f.get("mpCover") for f in feeds if f.get("mpCover")]
    img_map = cache_images(all_cover_urls)
    print("[IMG] 缓存封面 %d / %d 张" % (len(img_map), len(set(all_cover_urls))))
    if img_map:
        for it in wewe_items:
            if it.get("cover") in img_map:
                it["cover"] = img_map[it["cover"]]
        for f in feeds:
            if f.get("mpCover") in img_map:
                f["mpCover"] = img_map[f["mpCover"]]
        for c in candidates:
            if c.get("cover") in img_map:
                c["cover"] = img_map[c["cover"]]
        for a in activities:
            if a.get("cover") in img_map:
                a["cover"] = img_map[a["cover"]]

    save_cache(cache)
    generated = datetime.datetime.now(CST).strftime("%Y-%m-%d %H:%M")
    mp_count = len(feeds) or len({i.get("mp") for i in wewe_items if i.get("mp")})
    page, total = render(sections, papers, [], generated, activities,
                         mp_count=mp_count, notices=notices)
    all_page = render_all_page(wewe_items, generated, mp_count=mp_count)
    calendar_page = render_calendar_page(activities, generated, mp_count=mp_count)
    sources_page = render_sources_page(feeds, wewe_items, generated)
    rss_xml = render_rss(activities, generated)

    os.makedirs(WEB_DIR, exist_ok=True)
    for name in ("brief.html", "index.html"):
        with open(os.path.join(WEB_DIR, name), "w", encoding="utf-8") as f:
            f.write(page)
    for name, content in (("all.html", all_page), ("calendar.html", calendar_page),
                          ("sources.html", sources_page), ("feed.xml", rss_xml)):
        with open(os.path.join(WEB_DIR, name), "w", encoding="utf-8") as f:
            f.write(content)

    print(
        "[OK] %s 明确时间活动 %d 条, 公众号 %d 个 / 推文 %d 条, arXiv %d 篇"
        % (generated, len(activities), mp_count, len(wewe_items), len(papers))
    )


if __name__ == "__main__":
    main()
