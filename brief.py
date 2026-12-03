# -*- coding: utf-8 -*-
"""
总统报 · 个人专属信息获取系统
每日定时抓取 -> 打分排序 -> 中文摘要 -> 生成 HTML/Word/Markdown -> 发布 GitHub Pages -> 推送微信

用法:
    python brief.py            # 正常生成今天一期
    python brief.py --no-push  # 生成但不推送
    python brief.py --no-upload
"""
import os, sys, re, json, time, hashlib, datetime, traceback, io
import xml.etree.ElementTree as ET

import requests
import lxml.html

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(ROOT, "config.json")
DAILY_DIR = os.path.join(ROOT, "daily")
LOG_DIR = os.path.join(ROOT, "logs")
CARDS_PATH = os.path.join(ROOT, "method_cards.json")
SEEN_PATH = os.path.join(ROOT, "seen.json")
IND_PATH = os.path.join(ROOT, "indicators.json")
os.makedirs(DAILY_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)

TODAY = datetime.date.today()
DATE_STR = TODAY.strftime("%Y-%m-%d")
WEEKDAY = "一二三四五六日"[TODAY.weekday()]
LOG_LINES = []


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg)
    print(line)
    LOG_LINES.append(line)


def load_json(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


CFG = load_json(CFG_PATH)
UA = {"User-Agent": CFG["fetch"]["user_agent"]}

# 云端模式：在 GitHub Actions 里运行（没有本机 token，靠环境变量与 git commit 发布）
CLOUD = os.environ.get("PRESIDENTIAL_CLOUD") == "1"
PUSH_TOKEN = os.environ.get("PUSHPLUS_TOKEN") or ((CFG.get("tokens") or {}).get("pushplus") or "")
PAGES_URL = (((CFG.get("tokens") or {}).get("github") or {}).get("pages_url")
             or os.environ.get("PAGES_URL") or "")


# ---------------------------------------------------------------- 抓取
def http_get(url, timeout=None, retries=None):
    timeout = timeout or CFG["fetch"]["timeout"]
    retries = CFG["fetch"]["retries"] if retries is None else retries
    last = None
    for i in range(retries + 1):
        try:
            r = requests.get(url, headers=UA, timeout=timeout)
            if r.status_code == 200:
                r.encoding = r.apparent_encoding or "utf-8"
                return r.text
            last = "HTTP %s" % r.status_code
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, str(e)[:60])
        if i < retries:
            time.sleep(2)
    raise RuntimeError(last)


def strip_tags(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s or "")).strip()


def _sanitize_xml(text):
    """修复 RSS 中未转义的 & 与 HTML 实体，避免解析直接失败。"""
    text = re.sub(r"&(?!(?:#\d+|#x[0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);)", "&amp;", text)
    return text


def parse_rss(text):
    items = []
    raw = text if isinstance(text, str) else text.decode("utf-8", "ignore")
    root = None
    try:
        root = ET.fromstring(_sanitize_xml(raw).encode("utf-8"))
    except Exception:
        try:
            from lxml import etree as LE
            root = LE.fromstring(raw.encode("utf-8", "ignore"), parser=LE.XMLParser(recover=True))
        except Exception:
            return items
    if root is None:
        return items
    for node in root.iter():
        tag = node.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        title, link, desc, date = "", "", "", ""
        for c in node:
            ct = c.tag.split("}")[-1]
            txt = (c.text or "").strip()
            if ct == "title":
                title = txt
            elif ct == "link":
                link = c.get("href") or txt
            elif ct in ("description", "summary", "content"):
                desc = strip_tags(txt)[:600]
            elif ct in ("pubDate", "published", "updated", "date"):
                date = txt
        if title and link:
            items.append({"title": strip_tags(title), "url": link, "desc": desc, "date": date})
    return items


def parse_html_list(src):
    text = http_get(src["url"])
    doc = lxml.html.fromstring(text)
    inc = re.compile(src["include"]) if src.get("include") else None
    out, seen = [], set()
    for a in doc.xpath("//a[@href]"):
        href = a.get("href") or ""
        title = " ".join(a.text_content().split())
        if href.startswith(("javascript", "#", "mailto")):
            continue
        full = requests.compat.urljoin(src["url"], href)
        if inc and not inc.search(full):
            continue
        if not (8 <= len(title) <= 80):
            continue
        # 排除正文段落被当成标题的情况（含句号或过长从句）
        if title.count("。") >= 1 or title.endswith(("，", "、")):
            continue
        if any(k in title for k in ("更多", "首页", "登录", "English", "网站地图", "ICP备", "公网安备")):
            continue
        key = re.sub(r"\W", "", title)
        if key in seen:
            continue
        seen.add(key)
        out.append({"title": title, "url": full, "desc": "", "date": ""})
    # 芥末堆标题里混了作者与时间，做一次清洗
    for it in out:
        it["title"] = re.sub(r"(\d{1,2}/\d{1,2}/20\d{2}.*)$", "", it["title"]).strip()
        # 部分站点把标题重复了一遍（"标题 标题"），折叠
        m = re.match(r"^(.{8,40}?)\s+\1$", it["title"])
        if m:
            it["title"] = m.group(1)
    return out


def clean_gnews_title(title):
    """Google News 标题形如「标题 - 媒体名」，拆开。"""
    m = re.match(r"^(.*?)\s+-\s+([^-]{2,25})$", title)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return title, ""


def resolve_gnews(url):
    """把 news.google.com 的跳转链接换成原文地址（跳过图片、静态资源）。"""
    bad = ("googleusercontent", "gstatic", "news.google.com", "google.com/images")
    try:
        r = requests.get(url, headers=UA, timeout=12, allow_redirects=True)
        fin = r.url
        ctype = r.headers.get("content-type", "")
        if ctype.startswith("text/html") and not any(b in fin for b in bad):
            return fin
        for m in re.finditer(r'href="(https?://[^"]{20,300})"', r.text):
            cand = m.group(1)
            if any(b in cand for b in bad):
                continue
            if re.search(r"\.(png|jpe?g|gif|svg|ico|css|js|webp)(\?|$)", cand, re.I):
                continue
            return cand
    except Exception:
        pass
    return url


def fetch_source(src):
    t0 = time.time()
    if src["type"] == "rss":
        items = parse_rss(http_get(src["url"]))
    else:
        items = parse_html_list(src)
    if src["name"].startswith("Google News"):
        for it in items:
            it["title"], it["outlet"] = clean_gnews_title(it["title"])
            real = resolve_gnews(it["url"])
            if real != it["url"]:
                it["url"] = real
    # 关键词预过滤（仅对配置了 include 的 RSS 源做标题级过滤）
    if src.get("include"):
        pat = re.compile(src["include"])
        items = [i for i in items if pat.search(i["title"])] or items
    # 主题闸门：综合政务源必须命中教育相关词，避免混进无关条例
    gate = CFG.get("topic_gate") or {}
    if src["name"] in (gate.get("sources") or []):
        kws = gate.get("keywords") or []
        before = len(items)
        filtered = [i for i in items if any(k in i["title"] for k in kws)]
        if len(filtered) != before:
            log("  · %-24s 主题闸门滤掉 %d 条" % (src["name"], before - len(filtered)))
        items = filtered
    items = items[: CFG["fetch"]["max_items_per_source"]]
    for it in items:
        it["source"] = src["name"]
        it["section"] = src["section"]
        it["priority"] = src.get("priority", 5)
    log("  · %-24s %2d 条  %.1fs" % (src["name"], len(items), time.time() - t0))
    return items


def fetch_all():
    srcs = [s for s in CFG["sources"] if s.get("enabled", True)]
    log("抓取 %d 个源" % len(srcs))
    all_items = []
    for s in srcs:
        try:
            all_items.extend(fetch_source(s))
        except Exception as e:
            log("  · %-24s 失败  %s" % (s["name"], e))
    for it in all_items:
        it["pubdate"] = parse_item_date(it)
    log("共抓取 %d 条" % len(all_items))
    return all_items


# ---------------------------------------------------------------- 加工
def norm_title(t):
    return re.sub(r"[\s\W_]+", "", t or "").lower()


def parse_item_date(it):
    """从链接或 RSS 时间字段推断发布日期，拿不到返回 None。"""
    u = it.get("url") or ""
    pats = [r"t(\d{4})(\d{2})(\d{2})_",          # moe/jyb/eol: t20261130_xxx.html
            r"/(\d{4})/(\d{4})/",                # people: /n1/2026/1201/
            r"/(\d{4})-(\d{2})/(\d{2})/",        # gmw: /2026-12/01/
            r"/(\d{4})(\d{2})/content_",         # gov.cn: /202612/content_
            r"/(\d{4})(\d{2})/t\d"]              # /202611/t20261130
    for p in pats:
        m = re.search(p, u)
        if m:
            try:
                g = m.groups()
                if len(g) == 3:
                    y, mo, d = int(g[0]), int(g[1]), int(g[2])
                else:
                    y, mo, d = int(g[0]), int(str(g[1])[:2]), int(str(g[1])[2:])
                if 2000 < y <= TODAY.year + 1 and 1 <= mo <= 12 and 1 <= d <= 31:
                    return datetime.date(y, mo, d)
            except Exception:
                pass
            break
    raw = (it.get("date") or "").strip()
    if raw:
        try:
            from email.utils import parsedate_to_datetime
            return parsedate_to_datetime(raw).date()
        except Exception:
            pass
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", raw)
        if m:
            try:
                return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except Exception:
                pass
    return None


def fingerprint(it):
    return norm_title(it["title"])[:40]


_BOILER = ["中共中央办公厅", "国务院办公厅", "中办", "国办", "国务院", "中共中央",
           "印发", "发布", "出台", "关于", "通知", "联合", "等部门", "办公厅"]


def _core(t):
    s = norm_title(t)
    for w in _BOILER:
        s = s.replace(norm_title(w), "")
    return s


def _grams(t, n=3):
    s = norm_title(t)
    if len(s) <= n:
        return {s}
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def _similar(a, b, thr=0.55):
    ga, gb = _grams(a), _grams(b)
    if not ga or not gb:
        return False
    inter = len(ga & gb)
    return inter / float(len(ga | gb)) >= thr


def dedupe(items):
    out = []
    seen_urls = set()
    for it in items:
        u = re.sub(r"[?#].*$", "", (it.get("url") or "")).rstrip("/")
        if u and u in seen_urls:
            continue
        k = norm_title(it["title"])
        dup = False
        for o in out:
            ok = norm_title(o["title"])
            if not k or not ok:
                continue
            if k == ok or k in ok or ok in k:
                dup = True
                break
            ca, cb = _core(it["title"]), _core(o["title"])
            if len(ca) >= 8 and ca == cb:
                dup = True
                break
            if _similar(k, ok) or (len(ca) >= 8 and len(cb) >= 8 and _similar(ca, cb, 0.5)):
                dup = True
                break
            # 子集判定：短标题的核心词几乎全被长标题包含 → 同一件事
            if len(ca) >= 8 and len(cb) >= 8:
                ga, gb = _grams(ca), _grams(cb)
                small, big = (ga, gb) if len(ga) <= len(gb) else (gb, ga)
                if small and len(small & big) / float(len(small)) >= 0.8:
                    dup = True
                    break
        if not dup:
            out.append(it)
            if u:
                seen_urls.add(u)
    return out


def score(it):
    text = it["title"] + " " + it.get("desc", "")
    s = float(it.get("priority", 5))
    for kw, w in CFG["keywords"].items():
        if kw in text:
            s += w
    if it.get("desc"):
        s += 1
    # 文种加权：政策文件优先，领导活动往后排
    title = it.get("title", "")
    doc_words = {"印发": 6, "发布": 4, "出台": 4, "意见": 4, "规划": 5,
                 "通知": 3, "办法": 3, "条例": 3, "方案": 3, "批复": 2}
    event_words = {"会见": -5, "调研": -3, "出席": -3, "座谈": -2, "致辞": -3,
                   "展演": -4, "运动会": -4, "冬运会": -4, "合唱": -4, "艺术节": -4, "颁奖": -3}
    for w, v in doc_words.items():
        if w in title:
            s += v
    for w, v in event_words.items():
        if w in title:
            s += v
    # 时效加分：越新越靠前
    d = it.get("pubdate")
    if d is not None:
        age = (TODAY - d).days
        if 0 <= age <= 1:
            s += 6
        elif age <= 2:
            s += 4
        elif age <= 4:
            s += 2
        elif age > 7:
            s -= 4
    return s


# ---------------------------------------------------------------- 摘要
_T_CACHE = {}


def translate(text):
    if not text:
        return ""
    key = text[:400]
    if key in _T_CACHE:
        return _T_CACHE[key]
    cfg = CFG.get("translate", {})
    if not cfg.get("enabled", True):
        return ""
    out = ""
    for attempt in range(2):
        try:
            r = requests.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "en", "tl": "zh-CN", "dt": "t", "q": text[:1200]},
                headers=UA, timeout=20)
            data = r.json()
            out = "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()
            if re.search(r"[\u4e00-\u9fff]", out):
                _T_CACHE[key] = out
                return out
        except Exception:
            pass
        time.sleep(1)
    try:
        r = requests.get("https://api.mymemory.translated.net/get",
                         params={"q": text[:480], "langpair": "en|zh-CN"}, headers=UA, timeout=20)
        out = (r.json().get("responseData") or {}).get("translatedText", "").strip()
        if re.search(r"[\u4e00-\u9fff]", out):
            _T_CACHE[key] = out
            return out
    except Exception:
        pass
    return ""


def is_english(s):
    if not s:
        return False
    letters = len(re.findall(r"[A-Za-z]", s))
    return letters > max(20, len(s) * 0.4)


def article_snippet(url):
    """中文页面：取 meta description 或正文首段，作为摘要素材。"""
    if not url.startswith("http") or re.search(r"\.(png|jpe?g|gif|webp|pdf)(\?|$)", url, re.I):
        return ""
    try:
        r = requests.get(url, headers=UA, timeout=15)
        if not r.headers.get("content-type", "").startswith(("text/html", "text/plain")):
            return ""
        r.encoding = r.apparent_encoding or "utf-8"
        text = r.text
    except Exception:
        return ""
    m = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']{20,400})', text, re.I)
    if not m:
        m = re.search(r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']{20,400})', text, re.I)
    if m:
        s = strip_tags(m.group(1))
        if len(s) >= 20 and "ICP" not in s:
            return s
    try:
        doc = lxml.html.fromstring(text)
    except Exception:
        return ""
    for xp in ("//div[@id='content']//p", "//div[contains(@class,'TRS_Editor')]//p",
               "//div[contains(@class,'article')]//p", "//div[contains(@class,'content')]//p",
               "//article//p", "//p"):
        for p in doc.xpath(xp):
            t = " ".join(p.text_content().split())
            if len(t) >= 40 and "ICP" not in t and "版权所有" not in t and "责任编辑" not in t:
                return t[:400]
    return ""


def clean_sd_desc(desc):
    """ScienceDirect RSS 只给出版信息，拼成一句中文，而不是丢给机翻。"""
    if ("Publication date" not in desc) and ("出版日期" not in desc):
        return ""
    labels = r"(Publication date|Source|Author\(s\))"
    segs, keys = {}, []
    for m in re.finditer(labels + r"\s*:\s*", desc):
        start = m.end()
        nxt = re.search(labels + r"\s*:\s*", desc[start:])
        val = (desc[start:start + nxt.start()] if nxt else desc[start:]).strip(" ;,，。")
        segs[m.group(1)] = val
    src = segs.get("Source", "")
    date = segs.get("Publication date", "")
    who = segs.get("Author(s)", "")
    out = []
    if src:
        out.append("载于《%s》" % src.split(",")[0].strip())
    if date:
        months = {"January": "1", "February": "2", "March": "3", "April": "4", "May": "5", "June": "6",
                  "July": "7", "August": "8", "September": "9", "October": "10", "November": "11", "December": "12"}
        for en, num in months.items():
            date = date.replace(en, num + " 月")
        date = re.sub(r"(\d+)\s*月\s*(\d{4})", r"\2 年 \1 月", date)
        out.append("（%s刊）" % date)
    if who:
        out.append("；作者：%s" % who)
    return "".join(out) + "。该刊 RSS 未提供摘要，点标题看原文。"


def build_summary(it):
    """返回 (中文标题, 中文摘要)"""
    title = it["title"]
    if is_english(title):
        sd = clean_sd_desc(it.get("desc", ""))
        zh_title = translate(title)
        body = it.get("desc", "")
        if sd:
            zh_body = sd
        else:
            if not body:
                try:
                    body = article_snippet(it["url"])
                except Exception:
                    body = ""
            zh_body = translate(body[:600]) if body else ""
        it["zh_title"] = zh_title or title
        it["summary"] = zh_body if zh_body else "（英文原文，中文摘要待补）"
    else:
        d = it.get("desc", "")
        # RSS 摘要常常只是「标题 + 媒体名」，没有信息量，视为空
        if d and norm_title(d).startswith(norm_title(title)[:12]):
            d = ""
        if not d:
            try:
                d = article_snippet(it["url"])
            except Exception:
                d = ""
        it["desc"] = d
        it["zh_title"] = title
        it["summary"] = (d[:120] + "…") if len(d) > 120 else (d or "点击标题查看原文。")
    return it


# ---------------------------------------------------------------- 渲染
CSS = """
body{margin:0;background:#f7f6f3;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;color:#1f2328;line-height:1.75}
.wrap{max-width:680px;margin:0 auto;padding:18px 16px 60px}
.head{border-bottom:3px solid #1f2328;padding-bottom:10px;margin-bottom:6px}
.head h1{font-size:24px;margin:0;letter-spacing:2px}
.head .meta{color:#8a8a8a;font-size:13px;margin-top:6px}
.lead{background:#fff;border:1px solid #e6e3dc;border-radius:10px;padding:14px 16px;margin:14px 0}
.lead .k{font-size:12px;color:#b04a2f;letter-spacing:1px}
.lead h2{font-size:17px;margin:6px 0 6px;line-height:1.5}
.lead h2 a{color:#1f2328;text-decoration:none}
.lead p{margin:0;font-size:14px;color:#4a4a4a}
.sec{font-size:13px;letter-spacing:1px;color:#fff;background:#1f2328;display:inline-block;padding:2px 10px;border-radius:4px;margin:20px 0 8px}
.sec.m{background:#1d6b4f}.sec.d{background:#3b5487}
.card{background:#fff;border:1px solid #e6e3dc;border-radius:10px;padding:12px 14px;margin-bottom:10px}
.card h3{font-size:16px;margin:0 0 6px;line-height:1.5}
.card h3 a{color:#0b57d0;text-decoration:none}
.card .sum{font-size:14px;color:#444}
.card .tag{font-size:12px;color:#999;margin-top:8px}
.mcard{background:#f2f8f5;border:1px dashed #1d6b4f;border-radius:10px;padding:14px 16px;margin-bottom:10px}
.mcard .badge{display:inline-block;background:#1d6b4f;color:#fff;font-size:11px;padding:1px 8px;border-radius:10px}
.mcard h3{font-size:16px;margin:8px 0 10px;line-height:1.5;color:#14402f}
.mcard ol{margin:0;padding-left:20px;font-size:14px;color:#2b3a34}
.mcard ol li{margin-bottom:6px}
.mcard .src,.dcard .src{font-size:12px;color:#5b7a6d;margin-top:10px;line-height:1.6}
.dcard{background:#f4f6fb;border:1px solid #d5dcef;border-radius:10px;padding:12px 14px;margin-bottom:10px;overflow-x:auto}
.dcard table{width:100%;border-collapse:collapse;font-size:13.5px}
.dcard th{text-align:left;color:#5a6b96;font-weight:600;padding:6px 4px;border-bottom:1px solid #c9d2e8;white-space:nowrap}
.dcard td{padding:7px 4px;border-bottom:1px dashed #dfe4f2}
.dcard tbody tr:last-child td{border-bottom:none}
.dcard .src{color:#7c87a8}
.foot{margin-top:24px;padding-top:14px;border-top:1px dashed #d8d4cb;font-size:12px;color:#999}
"""


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_html(sections, leads, card, ind, meta):
    parts = ['<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width,initial-scale=1">',
             '<title>总统报 · %s</title><style>%s</style></head><body><div class="wrap">' % (DATE_STR, CSS)]
    parts.append('<div class="head"><h1>总 统 报</h1><div class="meta">%s · 星期%s · 共 %d 条 · 生成于 %s</div></div>'
                 % (DATE_STR, WEEKDAY, meta["total"], meta["gen"]))
    if leads:
        parts.append('<div class="lead"><div class="k">今日三件事</div>')
        for i, it in enumerate(leads, 1):
            parts.append('<h2>%d. <a href="%s">%s</a></h2><p>%s</p>'
                         % (i, esc(it["url"]), esc(it["zh_title"]), esc(it["summary"])))
        parts.append('</div>')
    for sec_name in CFG["sections"]:
        items = sections.get(sec_name) or []
        if not items:
            continue
        parts.append('<div class="sec">%s</div>' % esc(sec_name))
        for it in items:
            parts.append('<div class="card"><h3><a href="%s">%s</a></h3><div class="sum">%s</div>'
                         '<div class="tag">来源：%s</div></div>'
                         % (esc(it["url"]), esc(it["zh_title"]), esc(it["summary"]), esc(it["source"])))
    if card:
        parts.append('<div class="sec m">方法卡片 · 每周一</div><div class="mcard">'
                     '<span class="badge">第 %02d 期</span><h3>%s</h3><ol>' % (card["no"], esc(card["title"])))
        for p in card["points"]:
            parts.append("<li>%s</li>" % p)
        parts.append('</ol><div class="src">本周延伸阅读：<a href="%s">%s</a> ｜ %s</div></div>'
                     % (card["link"], esc(card["link_text"]), esc(card["source"])))
    if ind:
        parts.append('<div class="sec d">数据看板 · 每月</div><div class="dcard">'
                     '<table><thead><tr><th>指标</th><th>口径</th><th>最近值</th></tr></thead><tbody>')
        for row in ind["rows"]:
            parts.append('<tr><td>%s</td><td>%s</td><td>%s</td></tr>' % (esc(row[0]), esc(row[1]), esc(row[2])))
        parts.append('</tbody></table><div class="src">%s</div></div>' % esc(ind["note"]))
    parts.append('<div class="foot">总统报 · 个人专属信息获取系统 · %s<br>'
                 '历史期次：<a href="daily/%s.html">%s</a> ｜ 手机与电脑打开同一地址即可阅读</div>'
                 % (DATE_STR, DATE_STR, DATE_STR))
    parts.append('</div></body></html>')
    return "".join(parts)


def render_md(sections, leads, card, ind, meta):
    L = ["# 总统报 · %s 星期%s" % (DATE_STR, WEEKDAY), "",
         "> 共 %d 条 · 生成于 %s" % (meta["total"], meta["gen"]), ""]
    if leads:
        L.append("## 今日三件事")
        for i, it in enumerate(leads, 1):
            L.append("%d. **[%s](%s)**  \n   %s" % (i, it["zh_title"], it["url"], it["summary"]))
        L.append("")
    for sec in CFG["sections"]:
        items = sections.get(sec) or []
        if not items:
            continue
        L.append("## %s" % sec)
        for it in items:
            L.append("- **[%s](%s)**  \n  %s  \n  <sub>来源：%s</sub>" % (it["zh_title"], it["url"], it["summary"], it["source"]))
        L.append("")
    if card:
        L.append("## 方法卡片 · 第 %02d 期：%s" % (card["no"], card["title"]))
        for i, p in enumerate(card["points"], 1):
            L.append("%d. %s" % (i, p))
        L.append("\n<sub>延伸阅读：%s</sub>\n" % card["link"])
    if ind:
        L.append("## 数据看板")
        L.append("| 指标 | 口径 | 最近值 |")
        L.append("|---|---|---|")
        for row in ind["rows"]:
            L.append("| %s | %s | %s |" % tuple(row))
        L.append("\n<sub>%s</sub>" % ind["note"])
    return "\n".join(L)


def render_docx(sections, leads, card, ind, meta, path):
    from docx import Document
    from docx.shared import Pt, RGBColor, Cm
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn

    doc = Document()
    st = doc.styles["Normal"]
    st.font.name = "宋体"
    st.font.size = Pt(10.5)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")

    h = doc.add_paragraph()
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = h.add_run("总  统  报")
    r.bold = True
    r.font.size = Pt(22)
    r.font.name = "黑体"
    r.element.rPr.rFonts.set(qn("w:eastAsia"), "黑体")

    sub = doc.add_paragraph()
    sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    s = sub.add_run("%s · 星期%s · 共 %d 条" % (DATE_STR, WEEKDAY, meta["total"]))
    s.font.size = Pt(9)
    s.font.color.rgb = RGBColor(0x88, 0x88, 0x88)

    def heading(text):
        p = doc.add_paragraph()
        run = p.add_run(text)
        run.bold = True
        run.font.size = Pt(12)
        run.font.name = "黑体"
        run.element.rPr.rFonts.set(qn("w:eastAsia"), "黑体")
        return p

    def item(it, prefix=""):
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(4)
        run = p.add_run(prefix + it["zh_title"])
        run.bold = True
        run.font.size = Pt(11)
        meta_p = doc.add_paragraph()
        meta_p.add_run("来源：%s ｜ 链接：%s" % (it["source"], it["url"])).font.size = Pt(8)
        meta_p.runs[0].font.color.rgb = RGBColor(0x99, 0x99, 0x99)
        body = doc.add_paragraph()
        body.add_run(it["summary"]).font.size = Pt(10)

    if leads:
        heading("今日三件事")
        for i, it in enumerate(leads, 1):
            item(it, "%d. " % i)

    for sec in CFG["sections"]:
        items = sections.get(sec) or []
        if not items:
            continue
        heading(sec)
        for it in items:
            item(it)

    if card:
        heading("方法卡片 · 第 %02d 期：%s" % (card["no"], card["title"]))
        for i, p in enumerate(card["points"], 1):
            doc.add_paragraph("%d. %s" % (i, p))
        doc.add_paragraph("延伸阅读：%s" % card["link"]).runs[0].font.size = Pt(8)

    if ind:
        heading("数据看板")
        t = doc.add_table(rows=1, cols=3)
        t.style = "Table Grid"
        hdr = t.rows[0].cells
        for i, name in enumerate(["指标", "口径", "最近值"]):
            hdr[i].text = name
        for row in ind["rows"]:
            c = t.add_row().cells
            for i, v in enumerate(row):
                c[i].text = str(v)
        doc.add_paragraph(ind["note"]).runs[0].font.size = Pt(8)

    doc.save(path)


# ---------------------------------------------------------------- 发布
def gh_upload(rel_path, content, cfg):
    h = {"Authorization": "Bearer " + cfg["token"], "Accept": "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28"}
    import base64
    api = "https://api.github.com/repos/%s/%s/contents/%s" % (cfg["user"], cfg["repo"], rel_path)
    r = requests.get(api, headers=h, timeout=20)
    payload = {"message": "update %s %s" % (rel_path, DATE_STR),
               "content": base64.b64encode(content.encode("utf-8")).decode(),
               "branch": cfg.get("branch", "main")}
    if r.status_code == 200:
        payload["sha"] = r.json()["sha"]
    p = requests.put(api, headers=h, json=payload, timeout=30)
    if p.status_code not in (200, 201):
        raise RuntimeError("GitHub %s: %s" % (p.status_code, p.text[:120]))
    return p.status_code


def push_wechat(leads, url, token):
    items = "".join('<p style="margin:8px 0"><a href="%s" style="color:#0b57d0;text-decoration:none">%s</a></p>' %
                    (esc(i["url"]), esc(i["zh_title"])) for i in leads)
    html = ('<div style="font-family:-apple-system,\'PingFang SC\',sans-serif;font-size:15px;line-height:1.7">'
            '<p><b>总统报 · %s 星期%s</b></p>%s'
            '<p style="margin-top:14px"><a href="%s" style="display:inline-block;background:#1f2328;color:#fff;'
            'padding:9px 18px;border-radius:6px;text-decoration:none">阅读完整简报 →</a></p>'
            '<p style="color:#888;font-size:12px">点标题看原文，点按钮看今日全版。</p></div>'
            % (DATE_STR, WEEKDAY, items, url))
    r = requests.post("https://www.pushplus.plus/send",
                      json={"token": token, "title": "总统报 · %s" % DATE_STR,
                            "content": html, "template": "html"}, timeout=25)
    j = r.json()
    if j.get("code") != 200:
        raise RuntimeError("PushPlus: %s" % j)
    return j


# ---------------------------------------------------------------- 主流程
def main():
    t_start = time.time()
    no_push = "--no-push" in sys.argv
    no_upload = "--no-upload" in sys.argv
    log("========== 总统报 %s 开始 ==========" % DATE_STR)

    items = fetch_all()
    items = dedupe(items)
    log("去重后 %d 条" % len(items))

    # —— 时效过滤 + 往期已推送去重（避免同一篇文件连续几天占头条）——
    fresh_cfg = CFG.get("freshness") or {}
    max_age = int(fresh_cfg.get("max_age_days", 7))
    seen_days = int(fresh_cfg.get("seen_days", 10))
    seen = load_json(SEEN_PATH, {}) or {}
    kept, n_old, n_seen = [], 0, 0
    for it in items:
        d = it.get("pubdate")
        if d is not None and (TODAY - d).days > max_age:
            n_old += 1
            continue
        fp = fingerprint(it)
        last = seen.get(fp)
        if last and last < DATE_STR:
            n_seen += 1
            continue
        kept.append(it)
    items = kept
    log("时效过滤掉 %d 条（>%d 天），往期已推送 %d 条，剩余 %d 条" % (n_old, max_age, n_seen, len(items)))

    for it in items:
        it["score"] = score(it)
    items.sort(key=lambda x: -x["score"])
    quota = CFG.get("quota", {})
    sections, per_src = {}, {}
    # 第一轮：同一栏目内单一来源最多 2 条，保证来源多样
    for it in items:
        sec = it["section"]
        if len(sections.get(sec, [])) >= quota.get(sec, 3):
            continue
        key = (sec, it["source"])
        if per_src.get(key, 0) >= 2:
            continue
        sections.setdefault(sec, []).append(it)
        per_src[key] = per_src.get(key, 0) + 1
    # 第二轮：栏目没填满时，放宽来源限制补齐
    taken = {id(i) for lst in sections.values() for i in lst}
    for it in items:
        sec = it["section"]
        if len(sections.get(sec, [])) >= quota.get(sec, 3) or id(it) in taken:
            continue
        sections.setdefault(sec, []).append(it)
        taken.add(id(it))
    items = [i for s in CFG["sections"] for i in sections.get(s, [])]
    log("入选 %d 条（按栏目配额）" % len(items))

    # 记录本期已推送，供明天去重
    for it in items:
        seen[fingerprint(it)] = DATE_STR
    cutoff = (TODAY - datetime.timedelta(days=seen_days)).strftime("%Y-%m-%d")
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    try:
        with open(SEEN_PATH, "w", encoding="utf-8") as f:
            json.dump(seen, f, ensure_ascii=False, indent=1)
    except Exception as e:
        log("写 seen.json 失败: %s" % e)

    # 摘要（只对入选条目抓正文，控制耗时）
    log("生成中文摘要…")
    for it in items:
        try:
            build_summary(it)
        except Exception as e:
            it["zh_title"] = it["title"]
            it["summary"] = "（摘要生成失败：%s）" % e
    log("摘要完成")

    # 今日三件事：政策 1 条 + 学术 1 条 + 国际 1 条，且优先选最近几天的新内容
    leads_max_age = int(fresh_cfg.get("leads_max_age_days", 3))

    def _fresh(it):
        d = it.get("pubdate")
        return d is None or (TODAY - d).days <= leads_max_age

    leads, used = [], set()
    for want in ("政策速递", "学术前沿", "国际瞭望", "智库观点", "产业观察"):
        pool = sections.get(want, [])
        pick = next((x for x in pool if _fresh(x) and id(x) not in used), None)
        if pick is None:
            pick = next((x for x in pool if id(x) not in used), None)
        if pick is not None:
            leads.append(pick)
            used.add(id(pick))
        if len(leads) >= 3:
            break
    for it in sorted(items, key=lambda x: 0 if _fresh(x) else 1):
        if len(leads) >= 3:
            break
        if id(it) not in used:
            leads.append(it)
            used.add(id(it))
    cards = load_json(CARDS_PATH, []) or []
    card = None
    if cards:
        wk = TODAY.isocalendar()[1]
        c = cards[wk % len(cards)]
        card = dict(c)
        card["no"] = wk % len(cards) + 1
        if not card.get("no"):
            card["no"] = 1
    ind = load_json(IND_PATH, None)

    # 方法卡片只在周一完整呈现，其余日子取"简版"（仍显示，避免信息断档）
    meta = {"total": len(items), "gen": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")}
    html = render_html(sections, leads, card, ind, meta)
    md = render_md(sections, leads, card, ind, meta)

    html_path = os.path.join(DAILY_DIR, "%s.html" % DATE_STR)
    md_path = os.path.join(DAILY_DIR, "%s.md" % DATE_STR)
    docx_path = os.path.join(DAILY_DIR, "%s.docx" % DATE_STR)
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md)
    render_docx(sections, leads, card, ind, meta, docx_path)
    log("已生成: %s / .md / .docx" % os.path.basename(html_path))

    gh = (CFG.get("tokens") or {}).get("github") or {}
    pages_url = PAGES_URL or gh.get("pages_url", "")
    if CLOUD:
        # 云端：文件直接写进仓库根目录，由 workflow 负责 commit & push
        try:
            with open(os.path.join(ROOT, "index.html"), "w", encoding="utf-8") as f:
                f.write(html)
            log("已写入 index.html（由 workflow 提交）")
        except Exception as e:
            log("写 index.html 失败: %s" % e)
    elif not no_upload:
        try:
            gh_upload("index.html", html, gh)
            gh_upload("daily/%s.html" % DATE_STR, html, gh)
            log("已发布: %s" % pages_url)
        except Exception as e:
            log("发布失败: %s" % e)
    if not no_push and CFG["push"]["enabled"]:
        if not PUSH_TOKEN:
            log("推送跳过: 未配置 PUSHPLUS_TOKEN")
        else:
            try:
                push_wechat(leads, pages_url, PUSH_TOKEN)
                log("已推送微信")
            except Exception as e:
                log("推送失败: %s" % e)

    # 归档日志
    with open(os.path.join(LOG_DIR, "%s.log" % DATE_STR), "w", encoding="utf-8") as f:
        f.write("\n".join(LOG_LINES))
    log("========== 完成，耗时 %.1fs ==========" % (time.time() - t_start))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("致命错误:\n" + traceback.format_exc())
        with open(os.path.join(LOG_DIR, "error-%s.log" % DATE_STR), "w", encoding="utf-8") as f:
            f.write("\n".join(LOG_LINES) + "\n" + traceback.format_exc())
        sys.exit(1)
