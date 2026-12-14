#!/usr/bin/env python3
"""
Dedicated Telegram Public Channel (@war_noir) -> ntfy Forwarder Module.

Reads recent posts from a public Telegram channel's web preview
(`https://t.me/s/<channel>`), strips HTML/boilerplate cleanly, maintains a
72-hour rolling deduplication database (`seen_telegram_war_noir.json`) synced
against recent ntfy topic messages, and delivers each new post once (with a
clickable Telegram link) to ntfy.sh.

Usage:
    TELEGRAM_NTFY_TOPIC=your_topic python3 scripts/fetch_telegram_war_noir.py

Environment variables:
    TELEGRAM_CHANNEL      - public Telegram channel username (default: war_noir)
    TELEGRAM_NTFY_TOPIC   - destination ntfy topic (falls back to NTFY_TOPIC)
    NTFY_TOPIC            - fallback ntfy topic if TELEGRAM_NTFY_TOPIC is unset
    NTFY_SERVER           - ntfy server URL (default: https://ntfy.sh)
"""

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
from urllib.parse import urlsplit, urlunsplit

import requests

# ─── Configuration ────────────────────────────────────────────────────────────

TELEGRAM_CHANNEL = (os.getenv("TELEGRAM_CHANNEL") or "war_noir").strip().lstrip("@")
NTFY_TOPIC = (os.getenv("TELEGRAM_NTFY_TOPIC") or os.getenv("NTFY_TOPIC") or "").strip()
NTFY_SERVER = (os.getenv("NTFY_SERVER") or "https://ntfy.sh").strip().rstrip("/")
STATE_FILE = Path(__file__).resolve().parent.parent / "seen_telegram_war_noir.json"

if not NTFY_TOPIC and os.getenv("TELEGRAM_TEST_MODE") != "1":
    print(
        "ERROR: TELEGRAM_NTFY_TOPIC (or NTFY_TOPIC) environment variable is not set.",
        file=sys.stderr,
    )
    sys.exit(1)

PKT = timezone(timedelta(hours=5))

WINDOW_MINUTES = 6 * 60       # 6 hours lookback so first run never floods old history
SEEN_SCAN_HOURS = 72          # 72-hour rolling deduplication retention
MAX_PER_RUN = 10              # safety cap per run
FETCH_TIMEOUT = 15            # seconds per Telegram web fetch
SEMANTIC_DUP_THRESHOLD = 0.85 # catch reposts/mirrors of identical text

STOP_WORDS = {
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "by", "from", "as", "is", "was", "are", "were", "been",
    "be", "have", "has", "had", "do", "does", "did", "will", "would",
    "could", "should", "may", "might", "shall", "can", "it", "its", "he",
    "she", "they", "we", "you", "this", "that", "these", "those", "not",
    "no", "via", "https", "http", "com", "status", "war", "noir",
}


# ─── HTML Parsing for https://t.me/s/<channel> ────────────────────────────────

class _TelegramTextParser(HTMLParser):
    """Extract clean readable plain text from Telegram's `.tgme_widget_message_text` HTML."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "br":
            self._parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("p", "div"):
            self._parts.append("\n")

    def handle_data(self, data):
        self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        cleaned_lines: list[str] = []
        prev_blank = False
        for line in lines:
            if not line:
                if cleaned_lines and not prev_blank:
                    cleaned_lines.append("")
                prev_blank = True
            else:
                # Fix spacing around hashtags/punctuation introduced by <a> tags like "( #TTP )"
                fixed = re.sub(r"\(\s+#", "(#", line)
                fixed = re.sub(r"\s+\)", ")", fixed)
                fixed = re.sub(r"\s+([,.;:!?])", r"\1", fixed)
                cleaned_lines.append(fixed)
                prev_blank = False
        return "\n".join(cleaned_lines).strip()


def _extract_div_block(html: str, start_idx: int) -> str:
    """Extract a balanced <div>...</div> block starting at the `<div` index."""
    tag_re = re.compile(r"<(/?)div\b[^>]*>", re.IGNORECASE)
    depth = 0
    for m in tag_re.finditer(html, start_idx):
        if m.group(1) == "/":
            depth -= 1
            if depth == 0:
                return html[start_idx : m.end()]
        else:
            depth += 1
    return html[start_idx:]


def parse_telegram_channel_html(html: str, channel: str = TELEGRAM_CHANNEL) -> list[dict]:
    """Parse posts from `https://t.me/s/<channel>` HTML into structured dictionaries."""
    if not html:
        return []

    wrap_re = re.compile(
        r'<div\b[^>]*class="[^"]*\btgme_widget_message\b[^"]*"[^>]*\bdata-post="([^"]+)"',
        re.IGNORECASE,
    )
    text_marker_re = re.compile(
        r'<div\b[^>]*class="[^"]*\btgme_widget_message_text\b[^"]*"[^>]*>',
        re.IGNORECASE,
    )
    time_re = re.compile(
        r'<a\b[^>]*class="[^"]*\btgme_widget_message_date\b[^"]*"[^>]*href="([^"]+)"[^>]*>.*?'
        r'<time\b[^>]*datetime="([^"]+)"',
        re.IGNORECASE | re.DOTALL,
    )

    posts: list[dict] = []
    seen_ids: set[str] = set()

    for m in wrap_re.finditer(html):
        post_id = m.group(1).strip()
        if not post_id or post_id in seen_ids:
            continue
        seen_ids.add(post_id)

        block = _extract_div_block(html, m.start())

        # Extract message text
        text_match = text_marker_re.search(block)
        text = ""
        if text_match:
            text_div = _extract_div_block(block, text_match.start())
            inner = text_div[text_match.end() - text_match.start() :]
            if inner.lower().endswith("</div>"):
                inner = inner[:-6]
            parser = _TelegramTextParser()
            parser.feed(inner)
            parser.close()
            text = parser.get_text()

        # Skip empty media-only posts with no text/caption
        if not text:
            continue

        # Extract timestamp & canonical Telegram URL
        post_url = f"https://t.me/{post_id}"
        published_dt: datetime | None = None
        tm = time_re.search(block)
        if tm:
            href = unescape(tm.group(1).strip())
            if href.startswith(("http://", "https://")):
                post_url = href
            dt_raw = tm.group(2).strip()
            try:
                published_dt = datetime.fromisoformat(dt_raw.replace("Z", "+00:00"))
                if published_dt.tzinfo is None:
                    published_dt = published_dt.replace(tzinfo=timezone.utc)
            except Exception:
                published_dt = None

        # Extract any referenced X/Twitter or external URL inside text
        ext_urls = re.findall(r"https?://\S+", text)
        body_without_trailing_url = text
        external_link = ""
        if ext_urls:
            last_url = ext_urls[-1].rstrip(").,;")
            if text.rstrip().endswith(ext_urls[-1]):
                external_link = last_url
                body_without_trailing_url = text[: text.rfind(ext_urls[-1])].strip()

        posts.append(
            {
                "post_id": post_id,
                "channel": channel,
                "url": post_url,
                "external_url": external_link,
                "text": body_without_trailing_url or text,
                "raw_text": text,
                "published_dt": published_dt,
            }
        )

    return posts


# ─── Normalization, Deduplication & 72h Memory ────────────────────────────────

def _canonical_url(url: str) -> str:
    if not url:
        return ""
    try:
        parts = urlsplit(url.strip())
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            return ""
        host = parts.netloc.lower().split(":", 1)[0]
        if host.startswith("www."):
            host = host[4:]
        path = re.sub(r"/{2,}", "/", parts.path).rstrip("/") or "/"
        return urlunsplit(("https", host, path, "", ""))
    except Exception:
        return ""


def _tokenize(text: str) -> set[str]:
    clean = re.sub(r"https?://\S+", " ", (text or "").lower())
    words = re.findall(r"\b[a-z0-9]{2,}\b", clean)
    return {w for w in words if w not in STOP_WORDS}


def _cosine_sim(s1: set[str], s2: set[str]) -> float:
    if not s1 or not s2:
        return 0.0
    return len(s1 & s2) / math.sqrt(len(s1) * len(s2))


def _text_hash(text: str) -> str:
    norm = " ".join(sorted(_tokenize(text)))
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def _prune_seen(seen: dict, hours: int = SEEN_SCAN_HOURS) -> dict:
    cutoff = time.time() - hours * 3_600
    return {
        k: v
        for k, v in seen.items()
        if (v.get("ts", 0) if isinstance(v, dict) else 0) >= cutoff
    }


def _sync_seen_from_ntfy(seen: dict) -> dict:
    """Backfill 72h memory from recent ntfy topic history so posts are never re-sent."""
    if not NTFY_TOPIC or os.getenv("TELEGRAM_TEST_MODE") == "1":
        return seen
    poll_url = f"{NTFY_SERVER}/{NTFY_TOPIC}/json?poll=1&since={SEEN_SCAN_HOURS}h"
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

            m_post = re.search(r"t\.me/([A-Za-z0-9_]+/\d+)", f"{click_url}\n{msg}")
            if m_post:
                pid = m_post.group(1)
                if pid not in seen:
                    seen[pid] = {
                        "post_id": pid,
                        "url": _canonical_url(f"https://t.me/{pid}"),
                        "tokens": sorted(_tokenize(msg))[:100],
                        "text_hash": _text_hash(msg),
                        "ts": msg_ts,
                    }
    except Exception as exc:
        print(f"  ⚠  Telegram ntfy history sync skipped: {exc}", file=sys.stderr)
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


def is_recent(post: dict, now: datetime) -> bool:
    dt = post.get("published_dt")
    if dt is None:
        return True
    return (now - dt) <= timedelta(minutes=WINDOW_MINUTES)


def is_duplicate_post(post: dict, seen: dict) -> bool:
    pid = post.get("post_id", "")
    if pid in seen:
        return True

    post_url = _canonical_url(post.get("url", ""))
    ext_url = _canonical_url(post.get("external_url", ""))
    post_tokens = _tokenize(post.get("text", ""))
    post_hash = _text_hash(post.get("text", ""))

    for rec in seen.values():
        if not isinstance(rec, dict):
            continue
        if post_url and post_url == rec.get("url"):
            return True
        if ext_url and ext_url == rec.get("external_url"):
            return True
        if post_hash and post_hash == rec.get("text_hash"):
            return True
        rec_tokens = set(rec.get("tokens", []))
        if len(post_tokens) >= 6 and len(rec_tokens) >= 6:
            if _cosine_sim(post_tokens, rec_tokens) >= SEMANTIC_DUP_THRESHOLD:
                return True
    return False


def build_seen_record(post: dict) -> dict:
    return {
        "post_id": post.get("post_id", ""),
        "url": _canonical_url(post.get("url", "")),
        "external_url": _canonical_url(post.get("external_url", "")),
        "tokens": sorted(_tokenize(post.get("text", "")))[:100],
        "text_hash": _text_hash(post.get("text", "")),
        "ts": int(time.time()),
    }


# ─── Formatting & Delivery ────────────────────────────────────────────────────

def extract_headline(post: dict) -> str:
    """Create a concise ASCII-safe ntfy notification title from the first sentence."""
    first_line = (post.get("text") or "").splitlines()[0].strip()
    clean = re.sub(r"#([A-Za-z0-9_]+)", r"\1", first_line)
    clean = re.split(r"(?<=[.!?])\s+", clean)[0].strip()
    ascii_title = clean.encode("ascii", "ignore").decode("ascii")
    ascii_title = re.sub(r"\s+:", ":", " ".join(ascii_title.split())).lstrip(":- ")
    if len(ascii_title) > 115:
        ascii_title = ascii_title[:112].rstrip() + "..."
    return ascii_title or f"@{post.get('channel', TELEGRAM_CHANNEL)} Update"


def format_message(post: dict) -> str:
    channel = post.get("channel") or TELEGRAM_CHANNEL
    text = (post.get("text") or "").strip()
    link = (post.get("url") or "").strip()
    ext = (post.get("external_url") or "").strip()

    dt = post.get("published_dt")
    if isinstance(dt, datetime):
        ts = dt.astimezone(PKT).strftime("%b %d, %Y %I:%M %p PKT")
    else:
        ts = datetime.now(PKT).strftime("%b %d, %Y %I:%M %p PKT")

    lines = [
        text,
        "",
        f"Source: Telegram (@{channel})",
        "",
        f"Published: {ts}",
        "",
        f"Link: {link}",
    ]
    if ext:
        lines.extend(["", f"Reference: {ext}"])
    return "\n".join(lines)


def send_to_ntfy(message: str, title: str, link: str) -> bool:
    if not link or not link.startswith(("http://", "https://")):
        return False
    url = f"{NTFY_SERVER}/{NTFY_TOPIC}"
    headers = {
        "Title": title[:120],
        "Click": link,
        "Tags": "satellite,newspaper",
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
        print(f"  ⚠  Telegram->ntfy POST failed: {exc}", file=sys.stderr)
        return False


def fetch_channel_html(channel: str = TELEGRAM_CHANNEL) -> str:
    url = f"https://t.me/s/{channel}"
    resp = requests.get(
        url,
        timeout=(5, FETCH_TIMEOUT),
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    resp.raise_for_status()
    return resp.text


def main() -> None:
    now = datetime.now(timezone.utc)
    now_pk = now.astimezone(PKT).strftime("%b %d, %I:%M %p PKT")
    print(
        f"═══ Telegram Channel Fetcher (@{TELEGRAM_CHANNEL})  |  {now_pk}  "
        f"|  topic={NTFY_TOPIC}  |  retention={SEEN_SCAN_HOURS}h ═══\n"
    )

    try:
        html = fetch_channel_html(TELEGRAM_CHANNEL)
    except Exception as exc:
        print(f"  ⚠  Failed to fetch @{TELEGRAM_CHANNEL}: {exc}", file=sys.stderr)
        return

    posts = parse_telegram_channel_html(html, channel=TELEGRAM_CHANNEL)
    print(f"  ▸ Parsed {len(posts)} post(s) from https://t.me/s/{TELEGRAM_CHANNEL}")

    seen = load_seen()
    sent_count = 0

    for post in posts:
        if sent_count >= MAX_PER_RUN:
            print("  ⚠  Per-run cap reached — stopping.", file=sys.stderr)
            break
        if not is_recent(post, now):
            continue
        if is_duplicate_post(post, seen):
            continue

        title = extract_headline(post)
        body = format_message(post)
        link = post["url"]

        if send_to_ntfy(body, title=title, link=link):
            sent_count += 1
            seen[post["post_id"]] = build_seen_record(post)
            save_seen(seen)
            print(f"  ✔ Sent {post['post_id']}: {title[:75]}")
        else:
            print(f"  ⚠  Failed to send {post['post_id']}", file=sys.stderr)

    if sent_count == 0:
        print("No new posts — done.")
    else:
        print(f"\n  ✔ Sent {sent_count} @{TELEGRAM_CHANNEL} post(s) to ntfy topic: {NTFY_TOPIC}")


if __name__ == "__main__":
    main()
