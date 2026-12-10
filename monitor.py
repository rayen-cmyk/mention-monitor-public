#!/usr/bin/env python3
"""Mention monitor: finds new articles that really mention a person and sends them to Telegram.

Sources: Google News RSS, Bing News RSS, Google Alerts RSS feeds, GDELT.
Each candidate is opened and checked: the name must appear in the headline, the page
description or the article text itself (not only in "read more" / related links).
Delivery: Telegram Bot API, with the article's thumbnail when the page has one.
Uses only the Python standard library.
"""

import base64
import hashlib
import html as htmllib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

# ----------------------------------------------------------------------------
# Settings (override with environment variables / GitHub secrets)
# ----------------------------------------------------------------------------

# What to search for.
DEFAULT_NAMES = [
    "Your Name", "Your Brand",
]
# What must actually appear in the article for it to count (compared after normalising
# case, Arabic letter forms and spacing).
DEFAULT_MATCH_TERMS = [
    "your name", "your brand",
]

NAMES = [n.strip() for n in os.environ.get("NAMES", "").split("|") if n.strip()] or DEFAULT_NAMES
MATCH_TERMS = [n.strip() for n in os.environ.get("MATCH_TERMS", "").split("|") if n.strip()] or DEFAULT_MATCH_TERMS
ALERT_FEEDS = [u.strip() for u in re.split(r"[,\n]", os.environ.get("GOOGLE_ALERT_FEEDS", "")) if u.strip()]
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()   # optional: found automatically
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"

SEEN_FILE = os.environ.get("SEEN_FILE", "seen.json")
OUTBOX_FILE = os.environ.get("OUTBOX_FILE", "outbox.json")   # last sent items, for other channels (WhatsApp)
OUTBOX_ONLY = os.environ.get("OUTBOX_ONLY", "") in ("1", "true")   # record items without sending to Telegram
# Only articles published TODAY are sent. "Today" is the calendar day in this time zone (Dubai = +4).
LOCAL_UTC_OFFSET_HOURS = float(os.environ.get("LOCAL_UTC_OFFSET_HOURS", "4"))
GRACE_HOURS = float(os.environ.get("GRACE_HOURS", "6"))       # also accept the last few hours across midnight
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "10"))       # Telegram messages per run
MAX_CHECKS_PER_RUN = int(os.environ.get("MAX_CHECKS_PER_RUN", "30"))   # pages opened per run
KEEP_SEEN_DAYS = 90

USER_AGENT = "Mozilla/5.0 (compatible; mention-monitor/1.0; personal media monitoring)"
ATOM = "{http://www.w3.org/2005/Atom}"


def log(*args):
    print(*args, file=sys.stderr, flush=True)


def fetch(url, timeout=30, data=None, limit=None):
    body = urllib.parse.urlencode(data).encode("utf-8") if data else None
    req = urllib.request.Request(url, data=body, headers={
        "User-Agent": USER_AGENT, "Accept-Language": "en,ar;q=0.8", "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(limit) if limit else resp.read()


# ----------------------------------------------------------------------------
# Text helpers
# ----------------------------------------------------------------------------

def strip_html(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", htmllib.unescape(text)).strip()


_ARABIC_MAP = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ؤ": "و", "ئ": "ي", "ـ": None})


def norm(text):
    """Lower-case, unify Arabic letter forms, drop diacritics and punctuation, collapse spaces."""
    text = htmllib.unescape(text or "").lower().translate(_ARABIC_MAP)
    text = re.sub(r"[ً-ٰٟ]", "", text)              # Arabic diacritics
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    return " " + re.sub(r"\s+", " ", text).strip() + " "


def _term(t):
    # Arabic words take prefixes (و، لـ، بـ), so match them anywhere; Latin terms need whole words.
    n = norm(t)
    return n.strip() if re.search(r"[\u0600-\u06FF]", n) else n


NORM_TERMS = sorted({_term(t) for t in MATCH_TERMS}, key=len, reverse=True)


def mentions(text):
    n = norm(text)
    return any(term in n for term in NORM_TERMS)


_NAME_WORDS = {w for t in NORM_TERMS for w in t.split()}


def story_words(title):
    """Meaningful words of a headline, without the person's own name."""
    return {w for w in norm(title).split() if len(w) > 2 and w not in _NAME_WORDS}


def same_story(title_a, title_b):
    """True when two headlines are nearly the same (the same story syndicated by another outlet)."""
    a, b = story_words(title_a), story_words(title_b)
    shared = a & b
    return len(shared) >= 3 and len(shared) / max(1, len(a | b)) >= 0.6


def clean_url(url):
    """Unwrap Google / Bing redirect links and drop tracking parameters."""
    url = htmllib.unescape((url or "").strip())
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parts.query)
    if parts.netloc.endswith("google.com") and parts.path == "/url":
        target = query.get("url") or query.get("q")
        if target:
            return clean_url(target[0])
    if parts.netloc.endswith("bing.com") and "apiclick" in parts.path and query.get("url"):
        return clean_url(query["url"][0])
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query)
            if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid", "oc")]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"),
                                    urllib.parse.urlencode(kept), ""))


def host_of(url):
    return urllib.parse.urlsplit(url).netloc.replace("www.", "")


def url_key(url):
    return hashlib.sha1(clean_url(url).encode("utf-8")).hexdigest()


def title_key(title):
    base = re.sub(r"\s+[-|–]\s+[^-|–]{2,40}$", "", title or "")      # drop trailing " - Outlet"
    base = re.sub(r"[\W_]+", "", base.lower(), flags=re.UNICODE)
    return hashlib.sha1(base.encode("utf-8")).hexdigest() if len(base) >= 12 else ""


def parse_date(text):
    text = (text or "").strip()
    if not text:
        return None
    try:
        if re.match(r"^\d{8}T\d{6}Z$", text):                        # GDELT: 20261207T063000Z
            return datetime.strptime(text, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", text):     # Atom / ISO, with T or a space
            text = re.sub(r"\.\d+", "", text.replace(" ", "T", 1).replace("Z", "+00:00"))
            text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)          # +0200 -> +02:00
            dt = datetime.fromisoformat(text)
        elif re.match(r"^\d{4}-\d{2}-\d{2}$", text):                 # date only
            dt = datetime.fromisoformat(text + "T12:00:00")
        else:                                                         # RSS / RFC 822
            dt = parsedate_to_datetime(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def is_today(dt):
    """Published on today's date in the local time zone, or within the last few hours."""
    if not dt:
        return False
    now = datetime.now(timezone.utc)
    if dt > now + timedelta(hours=2):                               # a date in the future is not trustworthy
        return False
    local = timezone(timedelta(hours=LOCAL_UTC_OFFSET_HOURS))
    return dt.astimezone(local).date() == now.astimezone(local).date() or now - dt <= timedelta(hours=GRACE_HOURS)


def page_date(page):
    """The publish date the article states about itself (not the date a search index saw it)."""
    for value in (meta(page, "article:published_time", "og:article:published_time", "datePublished",
                       "pubdate", "publish-date", "publishdate", "date", "DC.date.issued", "parsely-pub-date"),):
        found = parse_date(value)
        if found:
            return found
    for pattern in (r'"datePublished"\s*:\s*"([^"]+)"',
                    r'itemprop=["\']datePublished["\'][^>]*?(?:content|datetime)=["\']([^"\']+)["\']',
                    r'<time[^>]+datetime=["\']([^"\']+)["\']'):
        found = re.search(pattern, page, flags=re.I)
        if found and parse_date(found.group(1)):
            return parse_date(found.group(1))
    return None


def item(title, url, source, published, origin, snippet="", image=""):
    title, source = strip_html(title), strip_html(source)
    if source and title.endswith(" - " + source):                    # Google News adds the outlet
        title = title[: -len(" - " + source)].strip()
    return {"title": title, "url": clean_url(url), "source": source, "published": parse_date(published),
            "origin": origin, "snippet": strip_html(snippet), "image": (image or "").strip(), "where": ""}


# ----------------------------------------------------------------------------
# Sources
# ----------------------------------------------------------------------------

def google_news(name):
    out = []
    arabic = bool(re.search(r"[؀-ۿ]", name))
    editions = [("ar", "AE", "AE:ar")] if arabic else [("en-US", "US", "US:en")]
    for hl, gl, ceid in editions:
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": '"%s" when:3d' % name, "hl": hl, "gl": gl, "ceid": ceid})
        root = ET.fromstring(fetch(url))
        for it in root.iter("item"):
            src = it.find("source")
            out.append(item(it.findtext("title"), it.findtext("link"),
                            src.text if src is not None else "", it.findtext("pubDate"), "Google News"))
    return out


def bing_news(name):
    out = []
    url = "https://www.bing.com/news/search?" + urllib.parse.urlencode(
        {"q": '"%s"' % name, "format": "rss"})
    try:
        root = ET.fromstring(fetch(url))
    except ET.ParseError:                      # Bing sometimes answers with a web page; try once more
        time.sleep(3)
        root = ET.fromstring(fetch(url))
    for it in root.iter("item"):
        source = image = ""
        for child in it:
            if child.tag.endswith("}Source") or child.tag == "source":
                source = child.text or ""
            if child.tag.endswith("}Image"):
                image = htmllib.unescape(child.text or "")
        out.append(item(it.findtext("title"), it.findtext("link"), source, it.findtext("pubDate"),
                        "Bing News", it.findtext("description"), image))
    return out


def google_alerts(feed_url):
    out = []
    root = ET.fromstring(fetch(feed_url))
    for entry in root.iter(ATOM + "entry"):
        link = entry.find(ATOM + "link")
        href = link.get("href") if link is not None else ""
        out.append(item(entry.findtext(ATOM + "title"), href, host_of(clean_url(href)),
                        entry.findtext(ATOM + "published") or entry.findtext(ATOM + "updated"),
                        "Google Alerts", entry.findtext(ATOM + "content")))
    return out


def gdelt(names):
    """One request for all names together, because GDELT rate-limits shared servers hard."""
    query = "(" + " OR ".join('"%s"' % n for n in names) + ")" if len(names) > 1 else '"%s"' % names[0]
    url = "https://api.gdeltproject.org/api/v2/doc/doc?" + urllib.parse.urlencode(
        {"query": query, "mode": "ArtList", "format": "json",
         "timespan": "3d", "maxrecords": "75", "sort": "DateDesc"})
    raw = fetch(url).decode("utf-8", "replace").strip()
    if not raw.startswith("{"):          # GDELT answers with plain text on errors / rate limits
        raise RuntimeError("GDELT: " + raw[:120])
    return [item(a.get("title"), a.get("url"), a.get("domain"), a.get("seendate"), "GDELT")
            for a in json.loads(raw).get("articles", [])]


def collect():
    jobs = [("Google News / " + n, google_news, n) for n in NAMES]
    jobs += [("Bing News / " + n, bing_news, n) for n in NAMES]
    jobs += [("GDELT / all names", gdelt, NAMES)]
    jobs += [("Google Alerts feed %d" % (i + 1), google_alerts, u) for i, u in enumerate(ALERT_FEEDS)]
    items, errors = [], []
    for label, fn, arg in jobs:
        try:
            got = fn(arg)
            log("%-40s %d items" % (label, len(got)))
            items += got
        except Exception as exc:                                     # one bad source must not stop the run
            log("%-40s FAILED: %s" % (label, exc))
            errors.append("%s: %s" % (label, exc))
        time.sleep(5 if fn is google_news else 0.5)                # Google answers 429 when asked too fast
    return items, errors


# ----------------------------------------------------------------------------
# Opening the article: real link, thumbnail, description, and the relevance check
# ----------------------------------------------------------------------------

def resolve_google_news(url):
    """Turn a news.google.com/rss/articles/... link into the publisher's own link."""
    parts = urllib.parse.urlsplit(url)
    if "news.google.com" not in parts.netloc or "/articles/" not in parts.path:
        return url
    art_id = parts.path.rsplit("/", 1)[-1]
    try:                                                              # old style: the link is inside the id
        raw = base64.urlsafe_b64decode(art_id + "=" * (-len(art_id) % 4))
        found = re.search(rb"https?://[^\x00-\x20\xd2\"<>]+", raw)
        if found and b"AU_yqL" not in raw:
            return found.group(0).decode("utf-8", "ignore")
    except Exception:
        pass
    page = fetch("https://news.google.com/rss/articles/" + art_id, timeout=20).decode("utf-8", "replace")
    sig = re.search(r'data-n-a-sg="([^"]+)"', page)
    ts = re.search(r'data-n-a-ts="([^"]+)"', page)
    if not (sig and ts):
        return url
    inner = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
             '"X","X",1,[1,1,1],1,1,null,0,0,null,0],"%s",%s,"%s"]' % (art_id, ts.group(1), sig.group(1)))
    answer = fetch("https://news.google.com/_/DotsSplashUi/data/batchexecute", timeout=20,
                   data={"f.req": json.dumps([[["Fbv4je", inner]]])}).decode("utf-8", "replace")
    for chunk in answer.split("\n\n")[1:]:
        try:
            for row in json.loads(chunk):
                if isinstance(row, list) and len(row) > 2 and row[2]:
                    real = json.loads(row[2])[1]
                    if isinstance(real, str) and real.startswith("http"):
                        return real
        except (ValueError, IndexError, TypeError):
            continue
    return url


def meta(page, *names):
    for name in names:
        for pattern in (r'<meta[^>]+(?:property|name)=["\']%s["\'][^>]*?content=["\']([^"\']*)["\']',
                        r'<meta[^>]+content=["\']([^"\']*)["\'][^>]*?(?:property|name)=["\']%s["\']'):
            found = re.search(pattern % re.escape(name), page, flags=re.I)
            if found and found.group(1).strip():
                return htmllib.unescape(found.group(1)).strip()
    return ""


def article_text(page):
    """The article's own words: no menus, sidebars, scripts, and no long link texts
    (those are 'read more' / related-story headlines)."""
    page = re.sub(r"(?is)<(script|style|noscript|nav|header|footer|aside|form|svg|iframe)\b.*?</\1>", " ", page)
    blocks = re.findall(r"(?is)<article\b.*?</article>", page)
    body = max(blocks, key=len) if blocks else page

    def drop_long_links(match):
        words = strip_html(match.group(1)).split()
        return " ".join(words) if len(words) <= 4 else " "           # keep short links (a linked name)

    body = re.sub(r"(?is)<a\b[^>]*>(.*?)</a>", drop_long_links, body)
    paragraphs = re.findall(r"(?is)<(?:p|h1|h2|h3|blockquote|figcaption)\b[^>]*>(.*?)</(?:p|h1|h2|h3|blockquote|figcaption)>", body)
    return strip_html(" ".join(paragraphs)) if paragraphs else strip_html(body)


def check(it):
    """Open the article. Returns 'yes', 'no' or 'unknown' and fills in link, image, snippet."""
    try:
        it["url"] = clean_url(resolve_google_news(it["url"]))
    except Exception as exc:
        log("   could not resolve Google link (%s)" % type(exc).__name__)
    resolved = "news.google.com" not in it["url"]
    if resolved and not it["source"]:
        it["source"] = host_of(it["url"])

    page = ""
    if resolved:
        try:
            raw = fetch(it["url"], timeout=20, limit=2_000_000)
            charset = re.search(rb'charset=["\']?([\w-]+)', raw[:3000])
            page = raw.decode(charset.group(1).decode("ascii", "ignore") if charset else "utf-8", "replace")
        except Exception as exc:                 # the site does not allow automated readers: respect that
            log("   could not open %s (%s)" % (host_of(it["url"]), type(exc).__name__))

    if page:
        stated = page_date(page)
        if stated:
            it["published"] = stated                                # the article's own date wins
        found_image = meta(page, "og:image", "og:image:secure_url", "twitter:image", "twitter:image:src")
        if found_image:
            it["image"] = urllib.parse.urljoin(it["url"], found_image)
        description = meta(page, "og:description", "description", "twitter:description")
        page_title = meta(page, "og:title") or strip_html((re.search(r"(?is)<title[^>]*>(.*?)</title>", page) or [0, ""])[1])
        if description:
            it["snippet"] = strip_html(description)
        if mentions(it["title"]) or mentions(page_title):
            it["where"] = "headline"
        elif mentions(description):
            it["where"] = "summary"
        elif mentions(article_text(page)):
            it["where"] = "article text"
        return "yes" if it["where"] else "no"

    # Page not readable: decide from what the source itself gave us.
    if mentions(it["title"]):
        it["where"] = "headline"
        return "yes"
    if mentions(it["snippet"]):
        it["where"] = "summary"
        return "yes"
    return "unknown"


# ----------------------------------------------------------------------------
# State
# ----------------------------------------------------------------------------

def load_seen():
    if not os.path.exists(SEEN_FILE):
        return None
    with open(SEEN_FILE, encoding="utf-8") as fh:
        data = json.load(fh)
    return {"urls": data.get("urls", {}), "titles": data.get("titles", {}), "chat_id": data.get("chat_id", "")}


def save_seen(seen):
    cutoff = time.time() - KEEP_SEEN_DAYS * 86400
    for bucket in ("urls", "titles"):
        seen[bucket] = {k: v for k, v in seen[bucket].items() if v >= cutoff}
    with open(SEEN_FILE, "w", encoding="utf-8") as fh:
        json.dump(seen, fh, indent=0, sort_keys=True)


def keys_of(it, *extra_urls):
    keys = {url_key(u) for u in (it["url"],) + extra_urls if u}
    return keys, title_key(it["title"])


def is_seen(seen, it):
    urls, tk = keys_of(it)
    return bool(urls & set(seen["urls"])) or (tk and tk in seen["titles"])


def mark_seen(seen, it, *extra_urls):
    now = int(time.time())
    urls, tk = keys_of(it, *extra_urls)
    for key in urls:
        seen["urls"][key] = now
    if tk:
        seen["titles"][tk] = now


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------

def telegram(method, params=None):
    url = "https://api.telegram.org/bot%s/%s" % (TELEGRAM_BOT_TOKEN, method)
    try:
        return json.loads(fetch(url, timeout=60, data=params).decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            return {"ok": False, "description": "HTTP %s" % exc.code}


def find_chat_id(seen):
    """Chat to send to: the secret if set, else the saved one, else whoever pressed Start on the bot."""
    if TELEGRAM_CHAT_ID:
        return TELEGRAM_CHAT_ID
    if seen.get("chat_id"):
        return str(seen["chat_id"])
    answer = telegram("getUpdates")
    if not answer.get("ok"):
        log("Telegram refused the bot token:", answer.get("description"))
        return ""
    for update in reversed(answer.get("result", [])):
        chat = (update.get("message") or {}).get("chat") or {}
        if chat.get("type") == "private":
            seen["chat_id"] = str(chat["id"])
            log("Telegram chat found and saved.")
            return seen["chat_id"]
    log("No chat yet: open your bot in Telegram, press Start, then run this again.")
    return ""


CHAT_ID = ""


def tg_call(method, params):
    for attempt in range(3):
        try:
            answer = telegram(method, params)
            if answer.get("ok"):
                return True
            wait = (answer.get("parameters") or {}).get("retry_after")
            if not wait:
                log("   Telegram %s failed: %s" % (method, answer.get("description")))
                return False
            time.sleep(int(wait) + 1)
        except Exception as exc:
            log("   Telegram %s failed (%s), attempt %d" % (method, type(exc).__name__, attempt + 1))
            time.sleep(5 * (attempt + 1))
    return False


def send_text(text):
    if DRY_RUN:
        print("--- Telegram (dry run) ---\n" + text + "\n")
        return True
    return tg_call("sendMessage", {"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"})


def esc(text):
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def shorten(text, size):
    text = (text or "").strip()
    return text if len(text) <= size else text[: size - 1].rsplit(" ", 1)[0] + "…"


def format_item(it):
    lines = ["📰 <b>%s</b>" % esc(shorten(it["title"], 250))]
    meta_line = [m for m in (it["source"], it["published"].strftime("%d %b %Y %H:%M UTC") if it["published"] else "") if m]
    if meta_line:
        lines.append(esc(" · ".join(meta_line)))
    if it["snippet"] and norm(it["snippet"]) != norm(it["title"]):
        lines.append("")
        lines.append(esc(shorten(it["snippet"], 350)))
    lines.append("")
    if it["where"]:
        lines.append("🔎 Mentioned in the %s" % it["where"])
    lines.append('🔗 <a href="%s">Open on %s</a>' % (esc(it["url"]).replace('"', "%22"), esc(host_of(it["url"]) or "site")))
    return "\n".join(lines)


def record_outbox(sent_items):
    if not sent_items:
        return
    try:
        with open(OUTBOX_FILE, encoding="utf-8") as fh:
            box = json.load(fh)
    except (OSError, ValueError):
        box = []
    known = {b.get("url") for b in box}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for it in sent_items:
        if it["url"] not in known:
            box.append({"found_at": now, "title": it["title"], "source": it["source"], "url": it["url"],
                        "summary": shorten(it["snippet"], 350), "mentioned_in": it["where"],
                        "image": it["image"] if it["image"].startswith("http") else "",
                        "published": it["published"].strftime("%Y-%m-%dT%H:%M:%SZ") if it["published"] else ""})
    with open(OUTBOX_FILE, "w", encoding="utf-8") as fh:
        json.dump(box[-50:], fh, ensure_ascii=False, indent=1)


def send_item(it):
    """Photo with caption when the page has a thumbnail; plain message (with link preview) otherwise."""
    text = format_item(it)
    if OUTBOX_ONLY:
        return True
    if DRY_RUN:
        print("--- Telegram (dry run)%s ---\n%s\n" % (" + photo " + it["image"] if it["image"] else "", text))
        return True
    if it["image"].startswith("http") and len(text) <= 1000:
        if tg_call("sendPhoto", {"chat_id": CHAT_ID, "photo": it["image"], "caption": text, "parse_mode": "HTML"}):
            return True
    return send_text(text)


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------

def main():
    global CHAT_ID
    if not DRY_RUN and not TELEGRAM_BOT_TOKEN:
        log("Missing TELEGRAM_BOT_TOKEN. Set it, or run with DRY_RUN=1 to test.")
        return 2

    seen = load_seen()
    first_run = seen is None
    if first_run:
        seen = {"urls": {}, "titles": {}, "chat_id": ""}
    if not DRY_RUN:
        CHAT_ID = find_chat_id(seen)
        if not CHAT_ID:
            return 2

    items, errors = collect()
    if not items and errors:
        log("Every source failed; nothing sent.")
        return 1

    # Drop articles the source already dates before today, and duplicates inside this run.
    fresh, run_keys = [], set()
    for it in sorted(items, key=lambda i: i["published"] or datetime.now(timezone.utc), reverse=True):
        if not it["title"] or not it["url"] or (it["published"] and not is_today(it["published"])):
            continue
        keys = {url_key(it["url"]), title_key(it["title"])} - {""}
        if keys & run_keys:
            continue
        run_keys |= keys
        fresh.append(it)

    if os.environ.get("IGNORE_SEEN", "") in ("1", "true"):          # manual "send again" run
        seen["urls"], seen["titles"] = {}, {}
    new = [it for it in fresh if not is_seen(seen, it)]
    log("%d collected, %d recent and unique, %d new" % (len(items), len(fresh), len(new)))

    sent = dropped = unknown = repeats = old = 0
    delivered = []
    try:
        with open(OUTBOX_FILE, encoding="utf-8") as fh:
            recent_titles = [b.get("title", "") for b in json.load(fh)[-30:]]
    except (OSError, ValueError):
        recent_titles = []
    limit = 3 if first_run else MAX_PER_RUN          # first run: do not flood the phone with the backlog
    if first_run and not send_text(esc("✅ Mention monitor is live. Latest mentions:")):
        return 1

    for it in new[:MAX_CHECKS_PER_RUN]:
        if sent >= limit and not first_run:
            break                                    # the rest waits for the next run
        original_url = it["url"]
        verdict = check(it)
        if verdict != "yes":
            dropped += verdict == "no"
            unknown += verdict == "unknown"
            log("   skipped (%s): %s" % ("name only in related links / not in article" if verdict == "no"
                                           else "page unreadable and name not in headline", it["title"][:80]))
            mark_seen(seen, it, original_url)
            continue
        if not is_today(it["published"]):            # checked again with the article's own date
            old += 1
            log("   skipped (%s): %s" % ("published %s, not today" % it["published"].strftime("%d %b %Y") if it["published"]
                                           else "no publish date could be confirmed", it["title"][:80]))
            mark_seen(seen, it, original_url)
            continue
        if is_seen(seen, it):                        # same article already sent under its real link
            mark_seen(seen, it, original_url)
            continue
        if any(same_story(it["title"], t) for t in recent_titles):
            repeats += 1
            log("   skipped (same story already sent from another outlet): %s" % it["title"][:80])
            mark_seen(seen, it, original_url)
            continue
        if sent < limit:
            log("   sending (%s, via %s, %s): %s" % (it["where"], it["origin"], host_of(it["url"]), it["title"][:60]))
            if not send_item(it):
                break                                # keep it for the next run
            sent += 1
            delivered.append(it)
            recent_titles.append(it["title"])
            time.sleep(2)
        mark_seen(seen, it, original_url)

    save_seen(seen)
    record_outbox(delivered)
    log("Sent %d, skipped %d as not about the person, %d unreadable, %d repeats of a sent story, %d not from today"
        % (sent, dropped, unknown, repeats, old))
    return 0


if __name__ == "__main__":
    sys.exit(main())
