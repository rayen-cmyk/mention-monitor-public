"""Prints todo=yes when there is something to post to WhatsApp, so Node only starts when needed."""
import json, os, time
from datetime import datetime, timezone

def load(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default

todo = False
if os.path.exists("wa_session.enc"):
    if os.environ.get("WA_NOTE", "").strip():
        todo = True
    elif os.environ.get("WA_TEST", "") in ("1", "true"):
        todo = bool(load("outbox.json", []))
    else:
        posted = set(load("wa_posted.json", []))
        cutoff = time.time() - 48 * 3600
        for item in load("outbox.json", []):
            try:
                found = datetime.strptime(item.get("found_at", ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                found = 0
            if item.get("url") and item["url"] not in posted and found >= cutoff:
                todo = True
print("todo=" + ("yes" if todo else "no"))
