# -*- coding: utf-8 -*-
"""多信息源采集与可信度分级（v3）

设计原则：
1) 主源（AIHOT JSON）负责覆盖面与中文摘要，一手源（官方 RSS / arXiv）负责准确性与可追溯。
2) 每个源独立 try：任一源失败只降级、不中断简报生成。
3) 每条内容带 tier（1 官方一手 / 2 专业媒体 / 3 聚合未知），供 gen_briefing 打分与标注。
4) 抓取结果与健康状态落盘，供页脚展示"本期用了哪些源、各自是否正常"。

用法（被 gen_briefing.py 调用）：
    from sources import fetch_aihot, collect_extra, save_health
"""
import os
import re
import json
import time
import gzip
import datetime
import urllib.request
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

OUTDIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(OUTDIR, ".cache")
BASE = "https://aihot.news/api/v1"
UA = "aihot-api/2.0.0"                      # 2.0.0：1.x 的 UA 会被 410 skill_retired
TIMEOUT = 15
RETRY_HTTP = (429, 500, 502, 503, 504)      # 566/567 是超配额封禁，不重试

BJ = datetime.timezone(datetime.timedelta(hours=8))


# ============ 源分级 ============
# tier1：官方一手（公司博客 / 官方公告 / 预印本 / 期刊）
TIER1_HOSTS = (
    "openai.com", "deepmind.google", "blog.google", "anthropic.com", "ai.meta.com",
    "microsoft.com", "nvidia.com", "qwenlm.github.io", "deepseek.com", "moonshot.cn",
    "arxiv.org", "nature.com", "science.org", "papers.nips.cc", "openreview.net",
    "github.com", "huggingface.co",
)
# tier2：有编辑流程的专业媒体（含国内垂媒）
TIER2_HOSTS = (
    "techcrunch.com", "theverge.com", "venturebeat.com", "wired.com", "arstechnica.com",
    "technologyreview.com", "reuters.com", "bloomberg.com", "ft.com", "wsj.com",
    "qbitai.com", "jiqizhixin.com", "36kr.com", "infoq.cn", "leiphone.com", "huxiu.com",
    "ithome.com", "sina.com.cn", "caixin.com", "21jingji.com", "stcn.com", "cnstock.com",
    "jiemian.com", "geekpark.net", "tmtpost.com", "thepaper.cn", "xinhuanet.com",
    "people.com.cn", "gov.cn", "miit.gov.cn", "cac.gov.cn", "most.gov.cn", "ndrc.gov.cn",
)

TIER_LABEL = {1: "官方一手", 2: "专业媒体", 3: "聚合/未分级"}
TIER_CRED = {1: 1.0, 2: 0.72, 3: 0.45}


def host_of(url):
    try:
        h = urllib.parse.urlparse(url or "").netloc.lower()
    except Exception:
        return ""
    return h[4:] if h.startswith("www.") else h


def _host_match(h, table):
    return any(h == d or h.endswith("." + d) for d in table)


def tier_of(name, url=None):
    """按原始链接域名判级；无链接时退回来源名关键词。"""
    h = host_of(url)
    if h:
        if _host_match(h, TIER1_HOSTS):
            return 1
        if _host_match(h, TIER2_HOSTS):
            return 2
        return 3
    n = (name or "").lower()
    if any(k in n for k in ("openai", "deepmind", "google", "anthropic", "meta", "nvidia",
                            "arxiv", "nature", "science", "官方", "研究院")):
        return 1
    if any(k in n for k in ("techcrunch", "the verge", "venturebeat", "wired", "量子位",
                            "机器之心", "36氪", "infoq", "财新", "新华", "人民", "澎湃")):
        return 2
    return 3


# ============ HTTP ============
def http_get(url, headers=None, want_json=False):
    """带重试 + gzip 的 GET。返回 (status, body_text_or_json, etag, latency_ms)。"""
    hdr = {
        "User-Agent": UA,
        "Accept-Encoding": "gzip",
        "Accept": "application/json" if want_json else "*/*",
    }
    hdr.update(headers or {})
    last = None
    for attempt in range(2):
        t0 = time.time()
        try:
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                raw = r.read()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                ms = int((time.time() - t0) * 1000)
                txt = raw.decode("utf-8", "replace")
                return r.status, (json.loads(txt) if want_json else txt), r.headers.get("ETag"), ms
        except urllib.error.HTTPError as e:
            ms = int((time.time() - t0) * 1000)
            last = f"HTTP {e.code}"
            if e.code == 304:
                return 304, None, None, ms
            if e.code in RETRY_HTTP and attempt == 0:
                wait = 2
                ra = e.headers.get("Retry-After") if e.headers else None
                if ra:
                    try:
                        wait = min(10, max(1, int(ra)))
                    except ValueError:
                        pass
                time.sleep(wait)
                continue
            return e.code, None, None, ms
        except Exception as e:  # 网络 / 超时 / TLS
            ms = int((time.time() - t0) * 1000)
            last = type(e).__name__
            if attempt == 0:
                time.sleep(1)
                continue
            return 0, None, None, ms
    return 0, None, None, 0


# ============ 主源：AIHOT ============
def _cache_path(kind, key):
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, f"{kind}_{key}.json")


def fetch_aihot(mode, window, max_items, health=None):
    """拉 AIHOT 公开池。失败时回退本地缓存（≤48h），并在 health 中标记降级。"""
    key = f"{mode}_{window}"
    etag_path = _cache_path("etag", key + ".txt")
    cache_path = _cache_path("aihot", key)

    etag = None
    if os.path.exists(etag_path):
        try:
            etag = open(etag_path, encoding="utf-8").read().strip() or None
        except OSError:
            etag = None

    out, cursor, status, err, cached_304 = [], None, 0, None, False
    while len(out) < max_items:
        url = f"{BASE}/items?mode={mode}&window={window}&limit=100"
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor, safe="")
        hdr = {"If-None-Match": etag} if (etag and not cursor) else {}
        st, body, new_etag, ms = http_get(url, hdr, want_json=True)
        status = st
        if st == 304:                       # 内容未变更：走缓存，属正常命中
            cached_304 = True
            break
        if st != 200 or not body:
            err = f"HTTP {st}" if st else "请求失败"
            break
        if not cursor and new_etag and new_etag != etag:
            try:
                with open(etag_path, "w", encoding="utf-8") as f:
                    f.write(new_etag)
            except OSError:
                pass
        out.extend(body.get("items") or [])
        pg = body.get("page") or {}
        cursor = pg.get("nextCursor")
        if not pg.get("hasMore") or not cursor:
            break

    if out:
        try:
            json.dump({"fetched_at": datetime.datetime.now(BJ).isoformat(), "items": out[:max_items]},
                      open(cache_path, "w", encoding="utf-8"), ensure_ascii=False)
        except OSError:
            pass
    elif os.path.exists(cache_path):
        # 主源完全失败：用最近缓存兜底（超过 48h 不用，避免旧闻冒充今日）
        try:
            c = json.load(open(cache_path, encoding="utf-8"))
            ts = datetime.datetime.fromisoformat(c["fetched_at"])
            age_h = (datetime.datetime.now(BJ) - ts).total_seconds() / 3600
            if age_h <= 48:
                out = c.get("items") or []
                err = "主源不可用，回退缓存"
        except Exception:
            pass

    if health is not None:
        if out:
            if not err:
                note = "ok"
            elif cached_304:
                note = "ok(未变更)"
            else:
                note = "降级"
        else:
            note = err or "无数据"
        health.append({
            "source": "AIHOT", "role": "主源", "tier": 2,
            "status": status if out else (status or 0), "count": len(out), "note": note,
        })
    return out[:max_items]


# ============ 一手/媒体源：RSS / Atom ============
# 泛科技源过滤：只保留与 AI 相关的条目，避免非 AI 新闻挤占版面
AI_RE = re.compile(
    r"\bai\b|artificial intelligence|machine learning|deep learning|llm|gpt|chatgpt|gemini|"
    r"claude|llama|qwen|deepseek|mistral|openai|anthropic|nvidia|transformer|neural|"
    r"大模型|人工智能|机器学习|深度学习|智能体|多模态|推理模型|算力|芯片|具身|机器人|"
    r"生成式|算法|数据集|训练|微调|开源模型",
    re.I,
)


def _strip_html(s, limit=400):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = (s.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<")
         .replace("&gt;", ">").replace("&quot;", '"').replace("&#39;", "'"))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def _parse_date(s):
    if not s:
        return None
    s = s.strip()
    for fn in (
        lambda x: parsedate_to_datetime(x),
        lambda x: datetime.datetime.fromisoformat(x.replace("Z", "+00:00")),
    ):
        try:
            dt = fn(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt
        except Exception:
            continue
    return None


def _guess_category(title, summary, default=None):
    t = (title + " " + summary).lower()
    if re.search(r"论文|paper|preprint|arxiv|研究|survey|benchmark|实验", t):
        return "paper"
    if re.search(r"发布|上线|推出|开源|release|launch|introduc|announc|available|更新|upgrade", t):
        return "ai-products"
    if re.search(r"模型|model|gpt|gemini|claude|llama|qwen|参数|训练|微调|蒸馏", t):
        return "ai-models"
    if re.search(r"政策|监管|法规|标准|合规|regulation|policy|act\b|law\b", t):
        return "industry"
    return default or "industry"


def fetch_rss(name, url, window_hours=24, default_cat=None, tier=None, health=None,
              ai_only=False):
    """解析 RSS 2.0 / Atom，归一化成与 AIHOT items 同构的 dict。
    ai_only=True 用于泛科技源（如 TechCrunch），只保留 AI 相关条目。"""
    st, txt, _, ms = http_get(url)
    items = []
    if st != 200 or not txt:
        if health is not None:
            health.append({"source": name, "role": "补充", "tier": tier or 1, "status": st,
                           "count": 0, "note": f"HTTP {st}" if st else "请求失败", "ms": ms})
        return items
    try:
        root = ET.fromstring(txt.encode("utf-8"))
    except Exception as e:
        if health is not None:
            health.append({"source": name, "role": "补充", "tier": tier or 1, "status": st,
                           "count": 0, "note": f"XML 解析失败:{type(e).__name__}"})
        return items

    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=window_hours)
    entries = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    for e in entries:
        def g(*tags):
            for t in tags:
                n = e.find(t)
                if n is not None and (n.text or (n.get("href") if t.endswith("link") else None)):
                    return (n.text or n.get("href") or "").strip()
            return ""
        title = g("title", "{http://www.w3.org/2005/Atom}title")
        link = g("link", "{http://www.w3.org/2005/Atom}link")
        if not link:
            ln = e.find("link")
            link = ln.get("href") if ln is not None else ""
        desc = g("description", "summary", "{http://www.w3.org/2005/Atom}summary",
                 "{http://www.w3.org/2005/Atom}content", "content:encoded",
                 "{http://purl.org/rss/1.0/modules/content/}encoded")
        pub = g("pubDate", "published", "updated",
                "{http://www.w3.org/2005/Atom}published", "{http://www.w3.org/2005/Atom}updated")
        dt = _parse_date(pub)
        if dt and dt < cutoff:
            continue
        if not title:
            continue
        summary = _strip_html(desc)
        if ai_only and not AI_RE.search((title + " " + summary).lower()):
            continue
        items.append({
            "id": "ext:" + (link or title)[:80],
            "title": _strip_html(title, 200),
            "summary": summary,
            "source": {"name": name},
            "links": {"original": link, "aihot": None},
            "publishedAt": (dt or datetime.datetime.now(datetime.timezone.utc)).astimezone(
                datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
            "category": _guess_category(title, summary, default_cat),
            "score": 55,
            "selected": True,
            "_ext": True,
            "_tier": tier if tier is not None else tier_of(name, link),
        })
    if health is not None:
        health.append({"source": name, "role": "补充",
                       "tier": tier if tier is not None else 1,
                       "status": st, "count": len(items), "note": "ok", "ms": ms})
    return items


# ============ arXiv（论文一手源） ============
def fetch_arxiv(window_hours=24, max_results=40, health=None):
    q = "cat:cs.AI+OR+cat:cs.LG+OR+cat:stat.ML"
    url = (f"http://export.arxiv.org/api/query?search_query={q}"
           f"&start=0&max_results={max_results}&sortBy=submittedDate&sortOrder=descending")
    st, txt, _, ms = http_get(url)
    items = []
    if st != 200 or not txt:
        if health is not None:
            health.append({"source": "arXiv", "role": "补充", "tier": 1, "status": st,
                           "count": 0, "note": f"HTTP {st}" if st else "请求失败", "ms": ms})
        return items
    try:
        root = ET.fromstring(txt.encode("utf-8"))
    except Exception as e:
        if health is not None:
            health.append({"source": "arXiv", "role": "补充", "tier": 1, "status": st,
                           "count": 0, "note": f"XML 解析失败:{type(e).__name__}"})
        return items
    ns = {"a": "http://www.w3.org/2005/Atom"}
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=window_hours)
    for e in root.findall("a:entry", ns):
        title = (e.findtext("a:title", default="", namespaces=ns) or "").strip()
        summ = (e.findtext("a:summary", default="", namespaces=ns) or "").strip()
        pub = e.findtext("a:published", default="", namespaces=ns)
        link = e.findtext("a:id", default="", namespaces=ns)
        dt = _parse_date(pub)
        if dt and dt < cutoff:
            continue
        if not title:
            continue
        # 标题折行压平
        title = re.sub(r"\s+", " ", title)
        summ = re.sub(r"\s+", " ", summ)
        items.append({
            "id": "arxiv:" + (link or title)[:80],
            "title": title[:200],
            "summary": summ[:400],
            "source": {"name": "arXiv"},
            "links": {"original": link, "aihot": None},
            "publishedAt": (dt or datetime.datetime.now(datetime.timezone.utc)).isoformat().replace("+00:00", "Z"),
            "category": "paper",
            "score": 50,
            "selected": True,
            "_ext": True,
            "_tier": 1,
        })
    if health is not None:
        health.append({"source": "arXiv", "role": "补充", "tier": 1, "status": st,
                       "count": len(items), "note": "ok", "ms": ms})
    return items


# ============ 补充源清单 ============
# 只放实测可达且结构稳定的源；HuggingFace(隧道不通)/机器之心(无有效RSS)/36kr(反爬)/VentureBeat(429) 已剔除
EXTRA_SOURCES = [
    {"name": "OpenAI", "url": "https://openai.com/news/rss.xml", "tier": 1},
    {"name": "Google DeepMind", "url": "https://deepmind.google/blog/rss.xml", "tier": 1},
    {"name": "量子位", "url": "https://www.qbitai.com/feed", "tier": 2},
    {"name": "TechCrunch", "url": "https://techcrunch.com/feed/", "tier": 2, "ai_only": True},
]


def collect_extra(window, health=None):
    """window: '24h' | '7d'。arXiv 论文量大且与日报动线不同，仅周报纳入。"""
    hours = 168 if window == "7d" else 24
    out = []
    for s in EXTRA_SOURCES:
        try:
            out.extend(fetch_rss(s["name"], s["url"], hours, tier=s["tier"],
                                 health=health, ai_only=s.get("ai_only", False)))
        except Exception as e:
            if health is not None:
                health.append({"source": s["name"], "role": "补充", "tier": s["tier"],
                               "status": 0, "count": 0, "note": type(e).__name__})
    if window == "7d":
        try:
            out.extend(fetch_arxiv(hours, 40, health))
        except Exception as e:
            if health is not None:
                health.append({"source": "arXiv", "role": "补充", "tier": 1,
                               "status": 0, "count": 0, "note": type(e).__name__})
    return out


# ============ 健康状态落盘 ============
def save_health(health, mode):
    """写 out/source_health_YYYY-MM-DD.json，供排查与页脚展示。"""
    d = os.path.join(OUTDIR, "out")
    os.makedirs(d, exist_ok=True)
    day = datetime.datetime.now(BJ).date().isoformat()
    p = os.path.join(d, f"source_health_{day}.json")
    try:
        json.dump({"generated_at": datetime.datetime.now(BJ).isoformat(), "mode": mode,
                   "sources": health}, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except OSError:
        pass
    return p


def health_line(health):
    """页脚用：AIHOT ok/128 · OpenAI ok/3 · arXiv 失败 · DeepMind 0 条"""
    parts = []
    for h in health:
        st, n, note = h.get("status"), h.get("count", 0), h.get("note") or ""
        if st in (200, 304) and note in ("ok", "ok(未变更)"):
            tag = "ok" if n else "0 条"
        elif note == "降级":
            tag = "降级"
        elif st in (200, 304):
            tag = "0 条"
        elif st:
            tag = f"HTTP {st}"
        else:
            tag = "失败"
        parts.append(f'{h["source"]} {tag}/{n}' if tag in ("ok", "降级") else f'{h["source"]} {tag}')
    return " · ".join(parts)
