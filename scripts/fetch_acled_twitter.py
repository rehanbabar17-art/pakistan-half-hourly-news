#!/usr/bin/env python3
"""
Dedicated ACLED (@ACLEDINFO) X/Twitter Feed Forwarder Module.

Collects posts from Armed Conflict Location & Event Data Project (@ACLEDINFO)
via robust RSS bridges and Google News RSS searches (site:x.com/ACLEDINFO),
cleans Google News wrapper URLs and publisher boilerplate, maintains a
72-hour rolling deduplication database (`seen_acled_articles.json`) synced with
recent ntfy topic messages, and delivers each unique conflict data update once
(with a direct clickable link) to IncidentUpdatesWarX7B9N2V4C8Z1M5.

Usage:
    ACLED_NTFY_TOPIC=IncidentUpdatesWarX7B9N2V4C8Z1M5 python3 scripts/fetch_acled_twitter.py

Environment variables:
    ACLED_NTFY_TOPIC - destination ntfy topic (default: IncidentUpdatesWarX7B9N2V4C8Z1M5)
    NTFY_SERVER      - ntfy server URL (default: https://ntfy.sh)
"""

from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
from html import unescape
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import feedparser
import requests

# ─── Configuration ────────────────────────────────────────────────────────────

DEFAULT_ACLED_NTFY_TOPIC = "IncidentUpdatesWarX7B9N2V4C8Z1M5"
ACLED_NTFY_TOPIC = (os.getenv("ACLED_NTFY_TOPIC") or DEFAULT_ACLED_NTFY_TOPIC).strip()
NTFY_SERVER = (os.getenv("NTFY_SERVER") or "https://ntfy.sh").strip().rstrip("/")
STATE_FILE = Path(__file__).resolve().parent.parent / "seen_acled_articles.json"

PKT = timezone(timedelta(hours=5))

WINDOW_MINUTES = 6 * 60       # 6 hours lookback for incoming feed items
SEEN_SCAN_HOURS = 72          # 72-hour rolling deduplication retention
MAX_PER_RUN = 12              # safety cap per run
FETCH_TIMEOUT = 12            # seconds per feed fetch
SEMANTIC_DUP_THRESHOLD = 0.82 # catch cross-source reposts of the same ACLED update

STOP_WORDS = {
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "by", "from", "as", "is", "was", "are", "were", "been",
    "be", "have", "has", "had", "do", "does", "did", "will", "would",
    "could", "should", "may", "might", "shall", "can", "it", "its", "he",
    "she", "they", "we", "you", "i", "me", "my", "his", "her", "their",
    "our", "your", "this", "that", "these", "those", "not", "no", "via",
    "https", "http", "com", "x", "twitter", "acled", "acledinfo", "status",
}

# ACLED RSS Feeds (Google News queries targeting @ACLEDINFO)
ACLED_RSS_FEEDS = [
    {
        "name": "Google News X - ACLEDINFO",
        "url": "https://news.google.com/rss/search?q=site:x.com/ACLEDINFO&hl=en-US&gl=US&ceid=US:en",
    },
    {
        "name": "Google News Twitter - ACLEDINFO",
        "url": "https://news.google.com/rss/search?q=site:twitter.com/ACLEDINFO&hl=en-US&gl=US&ceid=US:en",
    },
]

_GNEWS_SUFFIX_RE = re.compile(r"\s+-\s*[^-|]+$")
_GNEWS_FONT_RE = re.compile(r"<font\b[^>]*>.*?</font>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    cleaned = _GNEWS_FONT_RE.sub(" ", raw)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = (
        cleaned.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
        .replace("&apos;", "'")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    return " ".join(cleaned.split())


def _canonical_url(url: str) -> str:
    """Normalize URLs, removing tracking query params and fragments."""
    if not url:
        return ""
    try:
        parts = urlsplit(unquote(url.strip()))
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            return ""
        host = parts.netloc.lower().split(":", 1)[0]
        if host.startswith("www."):
            host = host[4:]
        query = []
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            key_lower = key.lower()
            if key_lower.startswith("utm_") or key_lower in {
                "fbclid", "gclid", "dclid", "mc_cid", "mc_eid",
                "oc", "ceid", "hl", "gl",
            }:
                continue
            query.append((key, value))
        path = re.sub(r"/{2,}", "/", parts.path).rstrip("/") or "/"
        return urlunsplit(("https", host, path, urlencode(sorted(query)), ""))
    except Exception:
        return ""


def _entry_urls(entry: dict) -> set[str]:
    values = [entry.get("link", "")]
    values.extend(
        item.get("href", "")
        for item in entry.get("links", [])
        if isinstance(item, dict)
    )
    return {normalized for value in values if (normalized := _canonical_url(value))}


def _tokenize(text: str) -> set[str]:
    clean = _strip_html(text).lower()
    clean = re.sub(r"https?://\S+", " ", clean)
    words = re.findall(r"\b[a-z0-9]{2,}\b", clean)
    return {w for w in words if w not in STOP_WORDS}


def _cosine_sim(s1: set[str], s2: set[str]) -> float:
    if not s1 or not s2:
        return 0.0
    return len(s1 & s2) / math.sqrt(len(s1) * len(s2))


def _text_hash(text: str) -> str:
    norm = " ".join(sorted(_tokenize(text)))
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


# ─── Step 3: 72-Hour Rolling Memory Persistence & ntfy Sync ───────────────────

def _prune_seen(seen: dict, hours: int = SEEN_SCAN_HOURS) -> dict:
    cutoff = time.time() - hours * 3_600
    return {
        k: v
        for k, v in seen.items()
        if (v.get("ts", 0) if isinstance(v, dict) else 0) >= cutoff
    }


def _sync_seen_from_ntfy(seen: dict) -> dict:
    """Backfill 72-hour rolling memory from recent ACLED ntfy topic history so no
    already-delivered post is ever re-sent."""
    if not ACLED_NTFY_TOPIC or os.getenv("ACLED_TEST_MODE") == "1":
        return seen
    poll_url = f"{NTFY_SERVER}/{ACLED_NTFY_TOPIC}/json?poll=1&since={SEEN_SCAN_HOURS}h"
    try:
        resp = requests.get(poll_url, timeout=(3, 6))
        if resp.status_code != 200:
            return seen
        for line in resp.text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except Exception:
                continue
            if item.get("event") != "message":
                continue

            click_url = (item.get("click") or "").strip()
            msg = item.get("message") or ""
            msg_ts = int(item.get("time") or time.time())
            canon_click = _canonical_url(click_url)

            # Check if it's an ACLED post (either link contains x.com/twitter.com or source mentions ACLED)
            if canon_click or "ACLED" in msg:
                tk = _text_hash(msg)
                if tk not in seen:
                    seen[tk] = {
                        "url": canon_click,
                        "tokens": sorted(_tokenize(msg))[:100],
                        "text_hash": tk,
                        "ts": msg_ts,
                    }
    except Exception as exc:
        print(f"  ⚠  ACLED ntfy history sync skipped: {exc}", file=sys.stderr)
    return seen


def load_seen() -> dict:
    seen: dict = {}
    if STATE_FILE.exists():
        try:
            seen = _prune_seen(json.loads(STATE_FILE.read_text()))
        except Exception:
            seen = {}
    seen = _sync_seen_from_ntfy(seen)
    return _prune_seen(seen)


def save_seen(seen: dict) -> None:
    seen = _prune_seen(seen)
    if len(seen) > 10_000:
        keys = sorted(
            seen,
            key=lambda k: seen[k].get("ts", 0) if isinstance(seen[k], dict) else 0,
            reverse=True,
        )[:5_000]
        seen = {k: seen[k] for k in keys}
    STATE_FILE.write_text(json.dumps(seen, indent=2))


def is_recent(entry: dict, now: datetime) -> bool:
    published = None
    for key in ("published_parsed", "updated_parsed"):
        tp = entry.get(key)
        if tp:
            try:
                published = datetime(*tp[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    if published is None:
        return True
    return (now - published) <= timedelta(minutes=WINDOW_MINUTES)


def is_duplicate_entry(entry: dict, seen: dict) -> bool:
    urls = _entry_urls(entry)
    title = _GNEWS_SUFFIX_RE.sub("", _strip_html(entry.get("title") or ""))
    summary = _strip_html(entry.get("summary") or "")
    full_text = f"{title} {summary}"
    entry_hash = _text_hash(full_text)
    entry_tokens = _tokenize(full_text)

    for rec in seen.values():
        if not isinstance(rec, dict):
            continue
        rec_urls = {rec.get("url", "")} if rec.get("url") else set()
        if urls & rec_urls:
            return True
        if entry_hash and entry_hash == rec.get("text_hash"):
            return True
        rec_tokens = set(rec.get("tokens", []))
        if len(entry_tokens) >= 6 and len(rec_tokens) >= 6:
            if _cosine_sim(entry_tokens, rec_tokens) >= SEMANTIC_DUP_THRESHOLD:
                return True
    return False


def build_seen_record(entry: dict) -> dict:
    urls = sorted(_entry_urls(entry))
    title = _GNEWS_SUFFIX_RE.sub("", _strip_html(entry.get("title") or ""))
    summary = _strip_html(entry.get("summary") or "")
    full_text = f"{title} {summary}"
    return {
        "url": urls[0] if urls else _canonical_url(entry.get("link", "")),
        "tokens": sorted(_tokenize(full_text))[:100],
        "text_hash": _text_hash(full_text),
        "ts": int(time.time()),
    }


# ─── Formatting & Delivery ────────────────────────────────────────────────────

def extract_headline(entry: dict) -> str:
    raw_title = _GNEWS_SUFFIX_RE.sub("", _strip_html(entry.get("title") or ""))
    if not raw_title or raw_title.lower() in ("google news", "top stories", "news"):
        summary = _strip_html(entry.get("summary") or "")
        if summary:
            raw_title = re.split(r"(?<=[.!?])\s+", summary)[0]
    ascii_title = raw_title.encode("ascii", "ignore").decode("ascii")
    ascii_title = re.sub(r"#([A-Za-z0-9_]+)", r"\1", ascii_title)
    ascii_title = re.sub(r"\s+:", ":", " ".join(ascii_title.split())).lstrip(":- ")
    if len(ascii_title) > 115:
        ascii_title = ascii_title[:112].rstrip() + "..."
    return ascii_title or "ACLED Conflict Update"


def format_message(entry: dict) -> str:
    title = _GNEWS_SUFFIX_RE.sub("", _strip_html(entry.get("title") or ""))
    summary = _strip_html(entry.get("summary") or "")
    link = _canonical_url(entry.get("link", ""))

    content = summary if summary and len(summary) > len(title) else title

    ts = datetime.now(PKT).strftime("%b %d, %Y %I:%M %p PKT")
    for key in ("published_parsed", "updated_parsed"):
        tp = entry.get(key)
        if tp:
            try:
                dt = datetime(*tp[:6], tzinfo=timezone.utc)
                ts = dt.astimezone(PKT).strftime("%b %d, %Y %I:%M %p PKT")
            except Exception:
                pass
            break

    lines = [
        content,
        "",
        "Source: X/Twitter (@ACLEDINFO)",
        "",
        f"Published: {ts}",
        "",
        f"Link: {link}",
    ]
    return "\n".join(lines)


def send_to_ntfy(message: str, title: str, link: str) -> bool:
    if not link or not link.startswith(("http://", "https://")):
        return False
    url = f"{NTFY_SERVER}/{ACLED_NTFY_TOPIC}"
    headers = {
        "Title": title[:120],
        "Click": link,
        "Tags": "barchart,world_map,warning",
        "Priority": "default",
    }
    try:
        r = requests.post(
            url,
            data=message.encode("utf-8"),
            headers=headers,
            timeout=15,
        )
        return r.status_code in (200, 201)
    except Exception as exc:
        print(f"  ⚠  ACLED->ntfy POST failed: {exc}", file=sys.stderr)
        return False


def main() -> None:
    now = datetime.now(timezone.utc)
    now_pk = now.astimezone(PKT).strftime("%b %d, %I:%M %p PKT")
    print(
        f"═══ ACLED Feed Fetcher (@ACLEDINFO)  |  {now_pk}  "
        f"|  topic={ACLED_NTFY_TOPIC}  |  retention={SEEN_SCAN_HOURS}h ═══\n"
    )

    seen = load_seen()
    sent_count = 0

    for feed_cfg in ACLED_RSS_FEEDS:
        if sent_count >= MAX_PER_RUN:
            print("  ⚠  Per-run cap reached — stopping.", file=sys.stderr)
            break
        print(f"  ▸ Fetching {feed_cfg['name']} ({feed_cfg['url']}) …", flush=True)
        try:
            parsed = feedparser.parse(feed_cfg["url"])
        except Exception as exc:
            print(f"    ⚠  Failed to fetch {feed_cfg['name']}: {exc}", file=sys.stderr)
            continue

        for entry in parsed.entries[:30]:
            if sent_count >= MAX_PER_RUN:
                break
            link = (entry.get("link") or "").strip()
            if not link or not link.startswith(("http://", "https://")):
                continue
            if not is_recent(entry, now):
                continue
            if is_duplicate_entry(entry, seen):
                continue

            title = extract_headline(entry)
            body = format_message(entry)

            if send_to_ntfy(body, title=title, link=link):
                sent_count += 1
                seen[title_key := _text_hash(f"{entry.get('title','')}{entry.get('summary','')}")] = build_seen_record(entry)
                save_seen(seen)
                print(f"  ✔ Sent ACLED update: {title[:75]}")
            else:
                print(f"  ⚠  Failed to send ACLED entry", file=sys.stderr)

    if sent_count == 0:
        print("No new ACLED posts — done.")
    else:
        print(f"\n  ✔ Sent {sent_count} ACLED post(s) to ntfy topic: {ACLED_NTFY_TOPIC}")


if __name__ == "__main__":
    main()
