"""Turns the Instagram links in ig_found.txt into WhatsApp items in ig_outbox.json.

ig_found.txt is written by the Instagram lookout: one line per post,
"URL | search label | @page | start of caption".
A post is queued only if it was published in the last MAX_AGE_HOURS, the page that
posted it is known, and that page is not one of the official pages. Never queued twice.
Prints todo=yes when something is waiting to be posted to WhatsApp.
"""
import json, os, re, time
from datetime import datetime, timedelta, timezone

FOUND, OUTBOX, POSTED = "ig_found.txt", "ig_outbox.json", "ig_posted.json"
MAX_AGE_HOURS = float(os.environ.get("IG_MAX_AGE_HOURS", "24"))
OFFICIAL = {p.strip().lstrip("@").lower() for p in os.environ.get("IG_OFFICIAL_PAGES", "yourpage").split(",") if p.strip()}
CODE_RE = r"instagram\.com/(?:[^/\s]+/)?(p|reel|reels|tv)/([A-Za-z0-9_-]{5,})"
B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
DUBAI = timezone(timedelta(hours=4))


def load(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def code_time(code):
    """An Instagram link code contains the post's publish time."""
    n = 0
    for c in code[:11]:
        n = n * 64 + B64.index(c)
    return ((n >> 23) + 1314220021721) / 1000


outbox = load(OUTBOX, [])
known = {m.group(2) for m in (re.search(CODE_RE, i.get("url", "")) for i in outbox) if m}
now = time.time()
stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
added = []
try:
    lines = open(FOUND, encoding="utf-8", errors="replace").read().splitlines()
except OSError:
    lines = []
for line in lines:
    m = re.search(CODE_RE, line)
    if not m:
        continue
    code = m.group(2)
    if code in known:
        continue
    parts = [p.strip() for p in line.split("|", 3)]
    label = parts[1] if len(parts) > 1 else ""
    owner = parts[2].lstrip("@").lower() if len(parts) > 2 else ""
    caption = " ".join(parts[3].split()) if len(parts) > 3 else ""
    if not owner or owner in OFFICIAL:          # unknown page, or one of the official pages
        continue
    ts = code_time(code)
    if now - ts > MAX_AGE_HOURS * 3600:
        continue
    when = datetime.fromtimestamp(ts, DUBAI)
    added.append((ts, {
        "found_at": stamp,
        "title": f"@{owner}" + (f": {caption[:140]}" if caption else " posted a mention"),
        "source": f"Instagram · posted {when:%d %b %H:%M} Dubai time" + (f" · found via “{label}”" if label else ""),
        "url": f"https://www.instagram.com/{'reel' if m.group(1).startswith('reel') else 'p'}/{code}/",
        "summary": f"Instagram post by @{owner}",
        "published": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }))
    known.add(code)

if added:
    outbox += [item for _, item in sorted(added, key=lambda x: x[0])]   # oldest first
    with open(OUTBOX, "w", encoding="utf-8") as fh:
        json.dump(outbox[-300:], fh, ensure_ascii=False, indent=1)

posted = set(load(POSTED, []))
cutoff = now - 48 * 3600
todo = False
for item in outbox:
    try:
        found = datetime.strptime(item.get("found_at", ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        found = 0
    if item.get("url") and item["url"] not in posted and found >= cutoff:
        todo = True
if os.environ.get("IG_SEED") == "1":       # start clean: everything found so far counts as posted
    with open(POSTED, "w", encoding="utf-8") as fh:
        json.dump([i["url"] for i in outbox], fh, indent=1)
    todo = False
print("todo=" + ("yes" if todo and os.path.exists("wa_session.enc") else "no"))
