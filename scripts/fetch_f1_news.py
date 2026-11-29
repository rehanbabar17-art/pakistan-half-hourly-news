#!/usr/bin/env python3
"""
Separate Formula 1 News Module — triggered alongside the main news workflow.

Collects high-signal Formula 1 news (driver movements, contract extensions,
team principal & senior technical leadership changes, engine/power-unit &
technical regulations, FIA decisions/stewards' verdicts, and driver/team
penalties) from authoritative F1 RSS feeds, extracts full editorial content,
builds a Canonical Story Summary + Event Fingerprint, maintains a dedicated
72-hour Rolling Story Memory Database (`seen_f1_articles.json`) synced with
recent ntfy history, suppresses cross-source duplicates, and delivers only
NEW STORY or SIGNIFICANT UPDATE alerts (always with clickable links) directly
to the F1 ntfy topic.

Usage:
    F1_NTFY_TOPIC=f1-race-alerts-7q4m9x2k8v6p python3 scripts/fetch_f1_news.py

Environment variables:
    F1_NTFY_TOPIC   - ntfy topic to post F1 alerts to (default: f1-race-alerts-7q4m9x2k8v6p)
    NTFY_SERVER     - ntfy server URL                 (default: https://ntfy.sh)
"""

from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import feedparser
import requests

# ─── Configuration ────────────────────────────────────────────────────────────

DEFAULT_F1_NTFY_TOPIC = "f1-race-alerts-7q4m9x2k8v6p"
F1_NTFY_TOPIC = (os.getenv("F1_NTFY_TOPIC") or DEFAULT_F1_NTFY_TOPIC).strip()
NTFY_SERVER = (os.getenv("NTFY_SERVER") or "https://ntfy.sh").strip().rstrip("/")
STATE_FILE = Path(__file__).resolve().parent.parent / "seen_f1_articles.json"

PKT = timezone(timedelta(hours=5))

WINDOW_MINUTES = 6 * 60       # 6 hours for incoming feed items
MAX_PER_RUN = 10              # hard cap per cron/dispatch run
FETCH_TIMEOUT = 12            # seconds per feed — skip slow/hanging feeds
ARTICLE_TIMEOUT = 6           # seconds per article page
ARTICLE_TEXT_LIMIT = 15_000   # bound memory and state size for extracted pages
MAX_ARTICLE_ENRICH = 20       # fetch full article content for candidate items
RUN_DEADLINE = 170            # hard cap for the whole script (s)

# Step 3: 72-Hour Rolling Story Memory retention period
SEEN_SCAN_HOURS = 72

# Step 5: Similarity Thresholds
DUPLICATE_HIGH_THRESHOLD = 0.85
DUPLICATE_LOW_THRESHOLD = 0.70

COSINE_THRESHOLD = 0.40
MIN_SHARED_TOKENS = 3
FINGERPRINT_JACCARD = 0.60
FINGERPRINT_SIZE = 5

# Source priority — lower number wins when two outlets cover the same F1 story
SOURCE_PRIORITY = {
    "Autosport F1": 1,
    "Motorsport.com F1": 2,
    "The Race F1": 3,
    "BBC Sport F1": 4,
    "RaceFans": 5,
    "GNews F1": 6,
}

# ─── Formula 1 RSS Feeds ──────────────────────────────────────────────────────

F1_RSS_FEEDS = [
    {
        "name": "Autosport F1",
        "url": "https://www.autosport.com/rss/f1/news/",
        "dedicated": True,
    },
    {
        "name": "Motorsport.com F1",
        "url": "https://www.motorsport.com/rss/f1/news/",
        "dedicated": True,
    },
    {
        "name": "The Race F1",
        "url": "https://www.the-race.com/category/formula-1/feed/",
        "dedicated": True,
    },
    {
        "name": "BBC Sport F1",
        "url": "https://feeds.bbci.co.uk/sport/formula1/rss.xml",
        "dedicated": True,
    },
    {
        "name": "RaceFans",
        "url": "https://www.racefans.net/feed/",
        "dedicated": True,
    },
    {
        "name": "GNews F1",
        "url": (
            "https://news.google.com/rss/search?"
            "q=(%22Formula+1%22+OR+F1)+(FIA+OR+penalty+OR+penalties+OR+contract+OR+"
            "extension+OR+%22team+principal%22+OR+%22engine+regulations%22+OR+"
            "%22power+unit%22+OR+signs+OR+joins+OR+replaces+OR+disqualified)"
            "&hl=en-GB&gl=GB&ceid=GB:en"
        ),
        "dedicated": False,
    },
]

# ─── Formula 1 Topic Relevance & Noise Filtering ──────────────────────────────

F1_CONTEXT_RE = re.compile(
    r"\b(?:f1|formula\s*1|formula\s*one|grand\s*prix|fia|paddock|"
    r"red\s*bull|ferrari|mercedes|mclaren|aston\s*martin|alpine|williams|"
    r"haas|sauber|audi\s*f1|cadillac\s*f1|racing\s*bulls|vcarb|"
    r"verstappen|hamilton|leclerc|norris|piastri|russell|antonelli|alonso|"
    r"sainz|albon|gasly|ocon|stroll|tsunoda|lawson|bearman|hulkenberg|"
    r"hadjar|bortoleto|colapinto|doohan|perez|bottas|ricciardo|"
    r"horner|wolff|vasseur|stella|vowles|komatsu|briatore|newey|cowell|binotto|"
    r"ben\s*sulayem)\b",
    re.IGNORECASE,
)

NON_F1_SERIES_RE = re.compile(
    r"\b(?:motogp|moto2|moto3|nascar|indycar|formula\s*e|wec|wrc|"
    r"supercars|btcc|dtm|worldsbk|wsbk|isle\s*of\s*man|dakar|imsa)\b",
    re.IGNORECASE,
)

EXPLICIT_F1_RE = re.compile(r"\b(?:f1|formula\s*1|formula\s*one)\b", re.IGNORECASE)

NOISE_FLUFF_RE = re.compile(
    r"\b(?:how\s+to\s+watch|live\s+stream|tv\s+schedule|tv\s+channel|"
    r"what\s+time\s+does|start\s+time|driver\s+of\s+the\s+day|fantasy\s+f1|"
    r"betting\s+odds|power\s+rankings|podcast|quiz|wallpaper|merch|"
    r"watch\s+live|highlights\s+video|photo\s+gallery|rate\s+the\s+race|"
    r"head[-\s]to[-\s]head|goes\s+viral|pay\s+tribute|pays\s+tribute|"
    r"teared\s+up|react\s+to|reaction\s+to|non[-\s]classifications)\b",
    re.IGNORECASE,
)

# Leadership / Team Principal movement pattern (avoids matching routine race quotes)
LEADERSHIP_MOVEMENT_RE = re.compile(
    r"(?:"
    r"\b(?:team\s+principal|team\s+boss|f1\s+boss|technical\s+director|"
    r"chief\s+technical\s+officer|aero\s+chief|head\s+of\s+aerodynamics|"
    r"chief\s+designer|sporting\s+director|managing\s+director|race\s+engineer|"
    r"race\s+director|team\s+ceo|f1\s+ceo|motorsport\s+boss|power\s+unit\s+boss)\b"
    r".{0,80}"
    r"\b(?:leaves?|leaving|left|departs?|departing|departure|exits?|steps?\s+down|"
    r"stepping\s+down|quits?|sacked|fired|axed|ousted|replaces?|replaced|"
    r"replacement|appoints?|appointed|appointment|joins?|joining|hires?|hired|"
    r"poach(?:es|ed|ing)?|gardening\s+leave|reshuffle|signs?|signed|moves?|"
    r"switch(?:es)?|new\s+role|split(?:s)?|parts?\s+ways|promoted|demoted)\b"
    r"|"
    r"\b(?:leaves?|leaving|left|departs?|departing|departure|exits?|steps?\s+down|"
    r"stepping\s+down|quits?|sacked|fired|axed|ousted|replaces?|replaced|"
    r"replacement|appoints?|appointed|appointment|joins?|joining|hires?|hired|"
    r"poach(?:es|ed|ing)?|gardening\s+leave|reshuffle|signs?|signed|moves?|"
    r"switch(?:es)?|new\s+role|promoted|demoted)\b"
    r".{0,80}"
    r"\b(?:team\s+principal|team\s+boss|f1\s+boss|technical\s+director|"
    r"chief\s+technical\s+officer|aero\s+chief|head\s+of\s+aerodynamics|"
    r"chief\s+designer|sporting\s+director|managing\s+director|race\s+engineer|"
    r"race\s+director|team\s+ceo|f1\s+ceo|motorsport\s+boss|power\s+unit\s+boss)\b"
    r")",
    re.IGNORECASE,
)

# Targeted high-signal F1 topic filters requested by user:
# 1. Driver movements / transfers / lineups / seats
# 2. Contract extensions / renewals / deals
# 3. Team principal & senior technical leadership movements (via LEADERSHIP_MOVEMENT_RE)
# 4. Engine / power unit / aero / cost cap regulations & technical directives
# 5. FIA decisions / stewards' verdicts / protests / appeals / disqualifications
# 6. Driver & team penalties (grid drops, time penalties, penalty points, bans, fines)
F1_TOPIC_KEYWORDS = [
    # Driver movements & lineups
    "driver market", "driver lineup", "driver line-up", "line-up", "lineup",
    "f1 seat", "race seat", "2026 seat", "2027 seat", "2028 seat", "vacant seat",
    "reserve driver", "test driver", "third driver", "academy driver", "junior driver",
    "signs for", "signed for", "signs with", "signed with", "joins", "joining",
    "departs", "departing", "departure",
    "dropped by", "axed", "sacked", "fired", "ousted", "replaces", "replaced",
    "replacement", "switch to", "switches to", "move to", "moves to",
    "transfer", "promoted", "promotion", "demoted", "demotion", "free agent",
    "retires from f1", "retiring from f1", "f1 retirement", "comeback",
    "rookie debut", "silly season", "parts ways", "part ways", "retained by",
    "keeps seat", "remain with", "stays with", "to stay at", "leave ferrari",
    "leave mercedes", "leave red bull", "leave mclaren", "leave alpine",
    "leave williams", "leave haas", "leave aston martin", "leave sauber",
    "leave audi", "leave racing bulls",
    # Contract extensions & deals
    "contract", "contracts", "contract extension", "extension", "extends",
    "extended", "renewal", "renews", "renewed", "multi-year", "multiyear",
    "new deal", "long-term deal", "signs deal", "signed deal", "re-signs",
    "release clause", "exit clause", "break clause", "buyout",
    "option triggered", "contract expires",
    # Leadership reshuffles / gardening leave
    "leadership reshuffle", "management reshuffle", "gardening leave",
    # Engine, power unit & technical regulations
    "engine regulation", "engine regulations", "engine rules", "engine rule",
    "power unit", "pu regulations", "pu rules", "engine freeze",
    "engine development freeze", "engine parity", "v8 engine", "v8 engines",
    "v8 return", "v8 turbo", "v10 engine", "v10 engines",
    "equalisation", "equalization", "compression ratio", "mgu-k", "mgu-h",
    "battery rules", "sustainable fuel", "active aero", "aerodynamic rules",
    "technical regulation", "technical regulations", "sporting regulation",
    "sporting regulations", "technical directive", "technical directives",
    "2026 rules", "2026 regulations", "2027 rules", "2027 regulations",
    "2030 rules", "2030 regulations",
    "rule change", "rule changes", "rules change", "regulation change",
    "regulation changes", "new regulations", "new rules", "cost cap", "budget cap",
    "financial regulations", "wind tunnel", "cfd allocation", "homologation",
    "flexi-wing", "flexi wing", "flexible wing", "mini-drs", "bib trick",
    "floor rules", "concorde agreement", "11th team", "new team entry",
    "engine supplier", "works deal", "customer engine", "engine deal",
    "testing restrictions", "drs return", "reintroduce drs",
    # FIA decisions, stewards, protests, appeals
    "fia decision", "fia decisions", "fia ruling", "fia verdict",
    "fia explores", "fia details", "fia approves", "fia bans", "fia clamps",
    "fia introduces", "fia changes", "fia clarifies", "fia investigates",
    "fia probe", "fia summons", "fia appeal", "fia protest", "fia penalty",
    "fia penalties", "fia rewrite", "fia rules", "fia regulations",
    "steward", "stewards", "race control",
    "protest", "protests", "protested", "appeal", "appeals", "appealed",
    "right of review", "summons", "summoned", "hearing", "investigation",
    "under investigation", "investigated", "stewards verdict", "stewards ruling",
    "stewards decision", "clarification",
    "outlawed", "outlaws", "banned", "bans", "illegal", "legality",
    "non-compliant", "technical infringement", "breach", "breached",
    "disqualified", "disqualification", "dsq", "excluded", "exclusion",
    "reinstated", "overturned", "upheld", "dismissed protest", "rejected protest",
    "world motor sport council", "wmsc", "f1 commission",
    # Driver & team penalties
    "penalty", "penalties", "penalised", "penalized", "grid drop",
    "grid penalty", "grid place", "grid places", "time penalty",
    "5-second", "five-second", "10-second", "ten-second", "20-second",
    "drive-through", "stop-and-go", "stop and go", "pit-lane start",
    "pit lane start", "penalty point", "penalty points", "race ban",
    "reprimand", "reprimanded", "fined", "sanction", "sanctioned",
    "unsafe release", "impeding", "track limits", "lap deleted",
    "lap time deleted", "causing a collision", "forcing another driver",
    "jump start", "false start", "speeding in pit lane", "pit lane speeding",
    "gearbox penalty", "engine penalty", "power unit penalty",
    "parc ferme", "parc fermé", "community service",
]


def _build_keyword_regex(keywords: list[str]) -> re.Pattern:
    parts = []
    for kw in keywords:
        if re.fullmatch(r"[\w -]+", kw):
            parts.append(r"\b" + re.escape(kw) + r"\b")
        else:
            parts.append(r"(?:^|\W)" + re.escape(kw) + r"(?:\W|$)")
    return re.compile("|".join(parts), re.IGNORECASE)


F1_TOPIC_RE = _build_keyword_regex(F1_TOPIC_KEYWORDS)

# ─── Tokenisation, F1 Synonym Canonicalisation & Phrase Normalization ─────────

STOP_WORDS = {
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "by", "from", "as", "is", "was", "are", "were", "been",
    "be", "have", "has", "had", "do", "does", "did", "will", "would",
    "could", "should", "may", "might", "shall", "can", "it", "its", "he",
    "she", "they", "we", "you", "i", "me", "my", "his", "her", "their",
    "our", "your", "this", "that", "these", "those", "not", "no", "nor",
    "if", "then", "else", "when", "up", "out", "about", "into", "over",
    "after", "before", "between", "under", "same", "than", "too", "very",
    "just", "also", "says", "said", "say", "new", "one", "two", "three",
    "first", "per", "via", "set", "back", "more", "other", "some",
    "href", "https", "http", "www", "com", "net", "org", "html", "nbsp",
    "font", "color", "div", "span", "rss", "articles", "oc", "target",
    "title", "article", "content", "category", "feed", "google", "news",
    "told", "reuters", "getty", "afp", "ap", "file", "photo", "image",
    "latest", "live", "update", "read", "related", "against", "following",
    "ahead", "amid", "why", "how", "what", "where", "who", "whom", "which",
    "while", "during", "through", "across", "around", "within", "without",
    "upon", "towards", "toward", "regarding", "concerning", "despite",
    "whether", "watch", "info", "f1", "formula", "gp", "grand", "prix",
    "season", "team", "driver", "race", "autosport", "motorsport", "bbc",
    "sport", "racefans", "planetf1", "gpfans", "spotlight", "brief",
    "alongside", "along", "all", "late", "applied", "amended",
}

CANONICAL_SYNONYMS = {
    # Penalties & sanctions
    "penalties": "penalty",
    "penalised": "penalty",
    "penalized": "penalty",
    "penalise": "penalty",
    "penalize": "penalty",
    "sanction": "penalty",
    "sanctions": "penalty",
    "sanctioned": "penalty",
    "punished": "penalty",
    "punishment": "penalty",
    "handed": "penalty",
    "hit": "penalty",
    "given": "penalty",
    "drop": "penalty",
    "drops": "penalty",
    "dropped": "penalty",
    "fined": "fine",
    "fines": "fine",
    "reprimanded": "reprimand",
    "reprimands": "reprimand",
    "disqualified": "dsq",
    "disqualification": "dsq",
    "excluded": "dsq",
    "exclusion": "dsq",
    "thrown": "dsq",
    # FIA / Stewards / Rulings
    "steward": "fia",
    "stewards": "fia",
    "governing": "fia",
    "verdict": "decision",
    "ruling": "decision",
    "rulings": "decision",
    "decisions": "decision",
    "decides": "decision",
    "decided": "decision",
    "rules": "regulation",
    "rule": "regulation",
    "regulations": "regulation",
    "regs": "regulation",
    "directive": "regulation",
    "directives": "regulation",
    "investigated": "investigation",
    "investigating": "investigation",
    "probe": "investigation",
    "probing": "investigation",
    "inquiry": "investigation",
    "summoned": "summons",
    "called": "summons",
    "protests": "protest",
    "protested": "protest",
    "appeals": "appeal",
    "appealed": "appeal",
    "rejects": "reject",
    "rejected": "reject",
    "dismisses": "reject",
    "dismissed": "reject",
    "throws": "reject",
    "upholds": "uphold",
    "upheld": "uphold",
    "overturns": "overturn",
    "overturned": "overturn",
    "bans": "ban",
    "banned": "ban",
    "banning": "ban",
    "outlaws": "ban",
    "outlawed": "ban",
    "clamps": "ban",
    "clampdown": "ban",
    "crackdown": "ban",
    "reintroduce": "return",
    "reintroduces": "return",
    "reintroduced": "return",
    "returns": "return",
    "returning": "return",
    "comeback": "return",
    "explores": "plan",
    "exploring": "plan",
    "planning": "plan",
    "plans": "plan",
    "details": "plan",
    # Contracts & extensions
    "contracts": "contract",
    "extension": "contract",
    "extensions": "contract",
    "extends": "contract",
    "extended": "contract",
    "extending": "contract",
    "renewal": "contract",
    "renews": "contract",
    "renewed": "contract",
    "deal": "contract",
    "deals": "contract",
    "multiyear": "multiyear",
    "resigns": "contract",
    "stays": "contract",
    "staying": "contract",
    "remain": "contract",
    "remains": "contract",
    "retained": "contract",
    "retains": "contract",
    "commits": "contract",
    "committed": "contract",
    # Movements / signings / exits / sackings
    "signs": "join",
    "signed": "join",
    "signing": "join",
    "joins": "join",
    "joined": "join",
    "joining": "join",
    "moves": "join",
    "moving": "join",
    "switches": "join",
    "switch": "join",
    "transfer": "join",
    "hires": "join",
    "hired": "join",
    "appoints": "join",
    "appointed": "join",
    "appointment": "join",
    "recruits": "join",
    "recruited": "join",
    "poaches": "join",
    "poached": "join",
    "leaves": "exit",
    "leaving": "exit",
    "left": "exit",
    "departs": "exit",
    "departing": "exit",
    "departure": "exit",
    "exits": "exit",
    "quits": "exit",
    "axed": "exit",
    "sacked": "exit",
    "fired": "exit",
    "ousted": "exit",
    "dismissal": "exit",
    "splits": "exit",
    "split": "exit",
    "retires": "retire",
    "retiring": "retire",
    "retirement": "retire",
    "replaces": "replace",
    "replaced": "replace",
    "replacing": "replace",
    "replacement": "replace",
    "promoted": "promote",
    "promotion": "promote",
    "demoted": "demote",
    "demotion": "demote",
    # Technical / Engine / Cost cap
    "engines": "engine",
    "motor": "engine",
    "motors": "engine",
    "powertrain": "engine",
    "hybrid": "engine",
    "hybrids": "engine",
    "turbo": "engine",
    "aero": "aerodynamic",
    "aerodynamics": "aerodynamic",
    "wings": "wing",
    "breaches": "breach",
    "breached": "breach",
    "exceeded": "breach",
    "exceeds": "breach",
    "overspent": "breach",
    "overspend": "breach",
    "infringement": "breach",
    "violation": "breach",
    "illegal": "breach",
}

PHRASE_NORMALIZATIONS = [
    (re.compile(r"\bformula\s*(?:1|one)\b", re.I), "f1"),
    (re.compile(r"\bteam\s+(?:principal|boss)\b", re.I), "teamprincipal"),
    (re.compile(r"\btechnical\s+director\b", re.I), "techdirector"),
    (re.compile(r"\bchief\s+technical\s+officer\b", re.I), "techdirector"),
    (re.compile(r"\bpower\s+unit(?:s)?\b", re.I), "engine"),
    (re.compile(r"\bpu\b", re.I), "engine"),
    (re.compile(r"\bengine\s+(?:development\s+)?freeze\b", re.I), "enginefreeze"),
    (re.compile(r"\btechnical\s+directive(?:s)?\b", re.I), "techdirective"),
    (re.compile(r"\b(?:cost|budget)\s+cap\b", re.I), "costcap"),
    (re.compile(r"\b(?:grid\s+drop|grid\s+place\s+penalty|grid\s+penalty|time\s+penalty|penalty\s+points?)\b", re.I), "penalty"),
    (re.compile(r"\b(?:5|five|10|ten|20|twenty)[-\s]second\s+penalty\b", re.I), "penalty"),
    (re.compile(r"\bstarting\s+grid\b", re.I), "startinggrid"),
    (re.compile(r"\bpit[-\s]lane\b", re.I), "pitlane"),
    (re.compile(r"\btrack\s+limits?\b", re.I), "tracklimits"),
    (re.compile(r"\bunsafe\s+release\b", re.I), "unsaferelease"),
    (re.compile(r"\bright\s+of\s+review\b", re.I), "review"),
    (re.compile(r"\brace\s+director\b", re.I), "racedirector"),
    (re.compile(r"\brace\s+ban\b", re.I), "raceban"),
    (re.compile(r"\bmulti[-\s]year\b", re.I), "multiyear"),
    (re.compile(r"\bre[-\s]signs?\b", re.I), "contract"),
    (re.compile(r"\bsteps?\s+down\b", re.I), "exit"),
    (re.compile(r"\bparts?\s+ways\b", re.I), "exit"),
    (re.compile(r"\bred\s+bull(?:\s+racing)?\b", re.I), "redbull"),
    (re.compile(r"\bracing\s+bulls\b", re.I), "racingbulls"),
    (re.compile(r"\bvcarb\b", re.I), "racingbulls"),
    (re.compile(r"\bscuderia\s+ferrari\b", re.I), "ferrari"),
    (re.compile(r"\baston\s+martin\b", re.I), "astonmartin"),
    (re.compile(r"\bmercedes[-\s]amg\b", re.I), "mercedes"),
    (re.compile(r"\b(?:kick|stake)\s+sauber\b", re.I), "sauber"),
    (re.compile(r"\bparc\s+ferm[eé]\b", re.I), "parcferme"),
    (re.compile(r"\bactive\s+aero(?:dynamics)?\b", re.I), "activeaero"),
    (re.compile(r"\bflexi[-\s]wing(?:s)?\b", re.I), "flexiwing"),
    (re.compile(r"\bflexible\s+wing(?:s)?\b", re.I), "flexiwing"),
]

_GNEWS_SUFFIX_RE = re.compile(r"(?:\s+-\s*[^-|]+|\s*\|\s*(?:Formula\s*1|Brief|F1|News))$", re.IGNORECASE)
_GNEWS_FONT_RE = re.compile(r"<font\b[^>]*>.*?</font>", re.IGNORECASE | re.DOTALL)
_SITE_BANNER_RE = re.compile(
    r"(?:\s*-\s*(?:Autosport|Motorsport\.com|The Race|BBC Sport|RaceFans|PlanetF1|GPFans)\b.*$)",
    re.IGNORECASE,
)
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
    cleaned = _SITE_BANNER_RE.sub(" ", cleaned)
    return " ".join(cleaned.split())


def _normalize_phrases(text: str) -> str:
    normalized = text
    for pattern, replacement in PHRASE_NORMALIZATIONS:
        normalized = pattern.sub(replacement, normalized)
    return normalized


def _tokenize(text: str) -> list[str]:
    cleaned = _normalize_phrases(_strip_html(text))
    words = re.findall(r"\b[a-z0-9]{2,}\b", cleaned.lower())
    tokens = []
    for word in words:
        if word.isdigit() and len(word) < 4:
            continue
        if word in CANONICAL_SYNONYMS:
            word = CANONICAL_SYNONYMS[word]
        elif len(word) > 4 and word.endswith("ies"):
            word = word[:-3] + "y"
        elif len(word) > 4 and word.endswith("es") and not word.endswith(("ses", "xes", "zes", "ches", "shes")):
            stem = word[:-1]
            if stem in CANONICAL_SYNONYMS:
                word = CANONICAL_SYNONYMS[stem]
            elif len(word) > 5:
                word = word[:-1]
        elif len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
            word = word[:-1]
        if word in CANONICAL_SYNONYMS:
            word = CANONICAL_SYNONYMS[word]
        if word not in STOP_WORDS:
            tokens.append(word)
    return tokens


def _sim_text(entry: dict) -> str:
    """Title only, URL + Google News source suffix stripped."""
    t = re.sub(r"https?://\S+", "", entry.get("title") or "")
    return _GNEWS_SUFFIX_RE.sub("", t).strip()


def _cosine_sim(s1: set, s2: set) -> float:
    if not s1 or not s2:
        return 0.0
    shared = s1 & s2
    return len(shared) / math.sqrt(len(s1) * len(s2))


def _canonical_url(url: str) -> str:
    """Normalize article URLs, removing fragments and common tracking params."""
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
                "oc", "ceid", "hl", "gl", "at_medium", "at_campaign",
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


def _story_tokens(entry: dict) -> set[str]:
    """Content-bearing title, RSS summary, and fetched-page terms."""
    title = _sim_text(entry)
    summary = _GNEWS_SUFFIX_RE.sub("", _strip_html(entry.get("summary") or "")).strip()
    page = entry.get("article_text") or ""
    return set(_tokenize(f"{title} {summary} {page}"))


# ─── STEP 1: Fetch Full Editorial Content & Strip Boilerplate ─────────────────

class _ArticlePageParser(HTMLParser):
    """Dependency-free extractor for clean editorial article text."""

    _SKIP = {
        "script", "style", "noscript", "svg", "nav", "footer",
        "header", "aside", "form", "iframe", "button", "figure", "figcaption",
    }
    _BOILERPLATE_MARKERS = (
        "all rights reserved",
        "copyright",
        "subscribe to",
        "sign up for",
        "follow us on",
        "read more:",
        "also read:",
        "related stories",
        "advertisement",
        "sponsored content",
        "cookie policy",
        "privacy policy",
        "download the app",
    )

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._title = []
        self._meta = []
        self._paragraphs = []
        self._current = []
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrs_dict = {k.lower(): (v or "") for k, v in attrs}
        if tag in self._SKIP:
            self._skip += 1
        elif tag == "title" and not self._skip:
            self._in_title = True
        elif tag == "meta" and not self._skip:
            key = (attrs_dict.get("name") or attrs_dict.get("property") or "").lower()
            if key in {"description", "og:description", "twitter:description"}:
                content = (attrs_dict.get("content") or "").strip()
                if content and not any(m in content.lower() for m in self._BOILERPLATE_MARKERS):
                    self._meta.append(content)
        elif tag == "p" and not self._skip:
            self._current = []

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "p" and self._current and not self._skip:
            text = " ".join("".join(self._current).split())
            lower_text = text.lower()
            if len(text) >= 40 and not any(m in lower_text for m in self._BOILERPLATE_MARKERS):
                self._paragraphs.append(text)
            self._current = []

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self._title.append(data)
        elif self._current is not None:
            self._current.append(data)

    def text(self) -> str:
        clean_title = _SITE_BANNER_RE.sub("", " ".join("".join(self._title).split())).strip()
        parts = []
        if clean_title:
            parts.append(clean_title)
        parts.extend(self._paragraphs[:100])
        if not self._paragraphs and self._meta:
            parts.extend(self._meta)
        return " ".join(p.strip() for p in parts if p.strip())[:ARTICLE_TEXT_LIMIT]


def _is_google_news_boilerplate(text: str) -> bool:
    normalized = " ".join((text or "").lower().split())
    marker = "comprehensive up-to-date news coverage, aggregated from sources all over the world by google news"
    return normalized.count(marker) >= 1


def _extractive_summary(text: str, limit: int = 320) -> str:
    if _is_google_news_boilerplate(text):
        return ""
    cleaned_text = _SITE_BANNER_RE.sub(" ", text).strip()
    sentences = re.split(r"(?<=[.!?])\s+", cleaned_text)
    chosen = []
    seen_norm = set()
    for sentence in sentences:
        sentence = " ".join(sentence.split())
        norm = re.sub(r"\W+", "", sentence.lower())[:50]
        if len(sentence) >= 40 and norm not in seen_norm:
            seen_norm.add(norm)
            chosen.append(sentence)
        if len(" ".join(chosen)) >= limit:
            break
    summary = " ".join(chosen)
    return summary[:limit].rstrip() + ("…" if len(summary) > limit else "")


def _canonical_summary_100_150_words(title: str, rss_summary: str, article_text: str) -> str:
    clean_title = _GNEWS_SUFFIX_RE.sub("", _strip_html(title or "")).strip()
    clean_rss = _GNEWS_SUFFIX_RE.sub("", _strip_html(rss_summary or "")).strip()
    clean_body = _strip_html(article_text or "").strip()
    if _is_google_news_boilerplate(clean_body):
        clean_body = ""

    if clean_body.lower().startswith(clean_title.lower()):
        clean_body = clean_body[len(clean_title):].lstrip(" .,-—:")

    raw_source = f"{clean_body} {clean_rss}".strip() or clean_title
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", raw_source) if len(s.strip()) >= 30]

    title_norm = re.sub(r"\W+", "", clean_title.lower())[:45]
    seen_sent = {title_norm} if title_norm else set()
    selected = []
    word_count = 0

    for sent in sentences:
        norm = re.sub(r"\W+", "", sent.lower())[:50]
        if norm in seen_sent:
            continue
        seen_sent.add(norm)
        words = sent.split()
        selected.append(sent)
        word_count += len(words)
        if word_count >= 135:
            break

    summary_text = " ".join(selected).strip()
    if not summary_text:
        summary_text = clean_rss if clean_rss and clean_rss != clean_title else clean_title

    words = summary_text.split()
    if len(words) > 150:
        summary_text = " ".join(words[:148]).rstrip(".,;:") + "."
    return summary_text


def _fetch_article_page(url: str) -> tuple[str, str]:
    """Step 1: Open article URL and extract full editorial text + summary."""
    canonical = _canonical_url(url)
    if not canonical:
        return "", ""
    try:
        response = requests.get(
            canonical,
            timeout=(3, ARTICLE_TIMEOUT),
            allow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/122.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        response.raise_for_status()
        parser = _ArticlePageParser()
        parser.feed(response.text)
        text = parser.text()
        if _is_google_news_boilerplate(text):
            print(
                f"    ⚠  Google News wrapper detected; keeping RSS data only: {canonical}",
                file=sys.stderr,
            )
            return "", ""
        return text, _extractive_summary(text)
    except Exception as exc:
        print(f"    ⚠  Article page unavailable ({canonical}): {exc}", file=sys.stderr)
        return "", ""


# ─── STEP 2: F1 Canonical Entities, Event Fingerprint & Embedding ─────────────

KNOWN_F1_PEOPLE = {
    "max verstappen": "Max Verstappen",
    "verstappen": "Max Verstappen",
    "lewis hamilton": "Lewis Hamilton",
    "hamilton": "Lewis Hamilton",
    "charles leclerc": "Charles Leclerc",
    "leclerc": "Charles Leclerc",
    "lando norris": "Lando Norris",
    "norris": "Lando Norris",
    "oscar piastri": "Oscar Piastri",
    "piastri": "Oscar Piastri",
    "george russell": "George Russell",
    "russell": "George Russell",
    "kimi antonelli": "Kimi Antonelli",
    "antonelli": "Kimi Antonelli",
    "fernando alonso": "Fernando Alonso",
    "alonso": "Fernando Alonso",
    "carlos sainz": "Carlos Sainz",
    "sainz": "Carlos Sainz",
    "alex albon": "Alex Albon",
    "albon": "Alex Albon",
    "pierre gasly": "Pierre Gasly",
    "gasly": "Pierre Gasly",
    "esteban ocon": "Esteban Ocon",
    "ocon": "Esteban Ocon",
    "lance stroll": "Lance Stroll",
    "stroll": "Lance Stroll",
    "yuki tsunoda": "Yuki Tsunoda",
    "tsunoda": "Yuki Tsunoda",
    "liam lawson": "Liam Lawson",
    "lawson": "Liam Lawson",
    "oliver bearman": "Oliver Bearman",
    "ollie bearman": "Oliver Bearman",
    "bearman": "Oliver Bearman",
    "nico hulkenberg": "Nico Hulkenberg",
    "hulkenberg": "Nico Hulkenberg",
    "isack hadjar": "Isack Hadjar",
    "hadjar": "Isack Hadjar",
    "gabriel bortoleto": "Gabriel Bortoleto",
    "bortoleto": "Gabriel Bortoleto",
    "franco colapinto": "Franco Colapinto",
    "colapinto": "Franco Colapinto",
    "jack doohan": "Jack Doohan",
    "doohan": "Jack Doohan",
    "sergio perez": "Sergio Perez",
    "perez": "Sergio Perez",
    "valtteri bottas": "Valtteri Bottas",
    "bottas": "Valtteri Bottas",
    "christian horner": "Christian Horner",
    "horner": "Christian Horner",
    "toto wolff": "Toto Wolff",
    "wolff": "Toto Wolff",
    "fred vasseur": "Fred Vasseur",
    "vasseur": "Fred Vasseur",
    "andrea stella": "Andrea Stella",
    "stella": "Andrea Stella",
    "james vowles": "James Vowles",
    "vowles": "James Vowles",
    "ayao komatsu": "Ayao Komatsu",
    "komatsu": "Ayao Komatsu",
    "flavio briatore": "Flavio Briatore",
    "briatore": "Flavio Briatore",
    "adrian newey": "Adrian Newey",
    "newey": "Adrian Newey",
    "andy cowell": "Andy Cowell",
    "mattia binotto": "Mattia Binotto",
    "jonathan wheatley": "Jonathan Wheatley",
    "laurent mekies": "Laurent Mekies",
    "oliver oakes": "Oliver Oakes",
    "mohammed ben sulayem": "Mohammed Ben Sulayem",
    "ben sulayem": "Mohammed Ben Sulayem",
    "stefano domenicali": "Stefano Domenicali",
}

KNOWN_F1_ORGS = {
    "fia": "FIA",
    "red bull": "Red Bull",
    "ferrari": "Ferrari",
    "mercedes": "Mercedes",
    "mclaren": "McLaren",
    "aston martin": "Aston Martin",
    "alpine": "Alpine",
    "williams": "Williams",
    "haas": "Haas",
    "sauber": "Sauber",
    "audi": "Audi",
    "cadillac": "Cadillac",
    "racing bulls": "Racing Bulls",
    "vcarb": "Racing Bulls",
    "honda": "Honda",
    "ford": "Ford",
    "renault": "Renault",
    "pirelli": "Pirelli",
    "formula 1": "Formula 1",
}

KNOWN_F1_EVENTS = {
    "penalty": "Driver/Team Penalty",
    "penalties": "Driver/Team Penalty",
    "grid drop": "Driver/Team Penalty",
    "disqualified": "Disqualification",
    "disqualification": "Disqualification",
    "dsq": "Disqualification",
    "contract": "Contract / Extension",
    "extension": "Contract / Extension",
    "renewal": "Contract / Extension",
    "team principal": "Team Principal / Leadership",
    "technical director": "Team Principal / Leadership",
    "power unit": "Engine / Technical Regulations",
    "engine regulation": "Engine / Technical Regulations",
    "technical directive": "Engine / Technical Regulations",
    "cost cap": "Financial / Cost Cap",
    "budget cap": "Financial / Cost Cap",
    "protest": "FIA Protest / Appeal",
    "appeal": "FIA Protest / Appeal",
    "summons": "FIA Investigation / Hearing",
    "investigation": "FIA Investigation / Hearing",
    "signs": "Driver Movement",
    "joins": "Driver Movement",
    "replaces": "Driver Movement",
    "sacked": "Personnel Exit",
    "leaves": "Personnel Exit",
}


def extract_f1_entities(text: str) -> dict[str, list[str]]:
    clean = _strip_html(text)
    lower = clean.lower()

    people = {
        canon
        for pat, canon in KNOWN_F1_PEOPLE.items()
        if re.search(r"\b" + re.escape(pat) + r"\b", lower)
    }
    orgs = {
        canon
        for pat, canon in KNOWN_F1_ORGS.items()
        if re.search(r"\b" + re.escape(pat) + r"\b", lower)
    }
    events = {
        canon
        for pat, canon in KNOWN_F1_EVENTS.items()
        if re.search(r"\b" + re.escape(pat) + r"\b", lower)
    }
    return {
        "people": sorted(people),
        "organizations": sorted(orgs),
        "events": sorted(events),
    }


def generate_event_fingerprint(title: str, summary: str, article_text: str, entities: dict) -> str:
    combined = f"{_sim_text({'title': title})} {_strip_html(summary)} {_strip_html(article_text)}"
    tokens = _tokenize(combined)
    freq = Counter(tokens)

    for group in entities.values():
        for item in group:
            for t in _tokenize(item):
                freq[t] += 3

    top_terms = [w for w, _ in freq.most_common(10)]
    actors = ", ".join((entities.get("people") or [])[:2] + (entities.get("organizations") or [])[:2])
    evts = ", ".join((entities.get("events") or ["F1 News"])[:2])

    if actors:
        return f"F1[{evts}] involving {actors}: {' '.join(top_terms[:8])}"
    return f"F1[{evts}]: {' '.join(top_terms[:10])}"


def compute_semantic_embedding(text: str, entities: dict | None = None, dim: int = 128) -> list[float]:
    vec = [0.0] * dim
    tokens = _tokenize(text)
    freq = Counter(tokens)

    if entities:
        for group in entities.values():
            for ent in group:
                for tok in _tokenize(ent):
                    freq[tok] += 2

    for tok, weight in freq.items():
        digest = hashlib.md5(tok.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:2], "big") % dim
        sign = 1.0 if (digest[2] & 1) == 0 else -1.0
        vec[idx] += sign * (1.0 + math.log1p(weight))

    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [round(v / norm, 5) for v in vec]
    return vec


def vector_cosine_similarity(v1: list[float], v2: list[float]) -> float:
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    dot = sum(a * b for a, b in zip(v1, v2))
    n1 = math.sqrt(sum(a * a for a in v1))
    n2 = math.sqrt(sum(b * b for b in v2))
    if n1 == 0.0 or n2 == 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (n1 * n2)))


def build_canonical_story(entry: dict, source: str = "") -> dict:
    title = _sim_text(entry) or (entry.get("title") or "Untitled").strip()
    raw_summary = _GNEWS_SUFFIX_RE.sub("", _strip_html(entry.get("summary") or "")).strip()
    article_text = entry.get("article_text") or ""

    full_text = f"{title}. {raw_summary}. {article_text}".strip()
    entities = extract_f1_entities(full_text)
    canonical_summary = _canonical_summary_100_150_words(title, raw_summary, article_text)
    event_fingerprint = generate_event_fingerprint(title, raw_summary, article_text, entities)
    embedding = compute_semantic_embedding(
        f"{event_fingerprint} {title} {canonical_summary}", entities
    )

    return {
        "headline": title,
        "canonical_summary": canonical_summary,
        "entities": entities,
        "event_fingerprint": event_fingerprint,
        "embedding": embedding,
        "source": source or entry.get("source_name", "Unknown"),
    }


# ─── STEP 4, 5 & 6: Duplicate Detection, Thresholds & Story Evolution ────────

def _extract_numbers(text: str) -> set[str]:
    cleaned = _strip_html(text)
    matches = re.findall(r"\b\d+(?:,\d{3})*(?:\.\d+)?\b", cleaned)
    return {m.replace(",", "") for m in matches if len(m.replace(",", "")) >= 2}


UPDATE_SIGNAL_WORDS = {
    "confirms", "confirmed", "official", "officially", "verdict", "disqualified",
    "dsq", "overturned", "upheld", "dismissed", "handed", "fined", "banned",
}


def is_significant_update(new_entry: dict, stored_record: dict) -> bool:
    """Step 6: Detect when an earlier rumor or FIA investigation evolves into an
    official confirmation, verdict, penalty, or disqualification with new facts."""
    if not isinstance(stored_record, dict):
        return False

    old_headline = (stored_record.get("original_headline") or "").strip()
    old_summary = (stored_record.get("canonical_summary") or "").strip()
    if not old_headline:
        return False

    new_headline = (new_entry.get("title") or "").strip()
    if title_key(new_headline) == title_key(old_headline):
        return False

    new_urls = _entry_urls(new_entry)
    old_urls = set(stored_record.get("urls", []))
    if new_urls and old_urls and (new_urls & old_urls):
        return False

    new_text = f"{new_headline} {new_entry.get('summary', '')} {new_entry.get('article_text', '')}"
    old_text = f"{old_headline} {old_summary}"

    new_headline_nums = _extract_numbers(new_headline)
    old_all_nums = _extract_numbers(old_text)
    added_headline_nums = new_headline_nums - old_all_nums

    new_words = set(re.findall(r"\b[a-z]{3,}\b", new_headline.lower()))
    old_words = set(re.findall(r"\b[a-z]{3,}\b", old_text.lower()))
    novel_headline_words = new_words - old_words

    # Case A: An earlier FIA investigation/summons/protest now has a confirmed verdict/penalty/DSQ
    old_was_pending = bool(
        re.search(r"\b(?:summons|summoned|investigation|investigated|probe|protest|hearing|talks|rumour|rumor|linked)\b", old_text, re.I)
    )
    new_is_resolved = bool(
        re.search(r"\b(?:verdict|disqualified|dsq|handed\s+.*penalty|grid\s+drop|grid\s+penalty|time\s+penalty|fined|overturned|upheld|dismissed|officially\s+confirms|confirmed)\b", new_headline, re.I)
    )
    if old_was_pending and new_is_resolved and len(novel_headline_words) >= 2:
        return True

    # Case B: New confirmed figures in headline + explicit update signal
    has_explicit_update_signal = bool(novel_headline_words & UPDATE_SIGNAL_WORDS)
    if added_headline_nums and has_explicit_update_signal and len(novel_headline_words) >= 3:
        return True
    return False


def _semantic_match(
    left_title: set[str],
    left_story: set[str],
    right_title: set[str],
    right_story: set[str],
) -> bool:
    """Multi-tier semantic event similarity check across title and full body tokens."""
    title_shared = len(left_title & right_title)
    if title_shared >= MIN_SHARED_TOKENS and _cosine_sim(left_title, right_title) >= COSINE_THRESHOLD:
        return True

    # Asymmetric title containment: concise headline vs detailed headline
    min_title_len = min(len(left_title), len(right_title))
    if min_title_len >= 3 and title_shared >= 3 and (title_shared / min_title_len) >= 0.65:
        return True

    # Title-to-story containment: short RSS headline vs full scraped article
    if len(left_title) >= 4 and title_shared >= 2 and (len(left_title & right_story) / len(left_title)) >= 0.75:
        return True
    if len(right_title) >= 4 and title_shared >= 2 and (len(right_title & left_story) / len(right_title)) >= 0.75:
        return True

    story_shared = len(left_story & right_story)
    if title_shared >= 2 and story_shared >= 5 and _cosine_sim(left_story, right_story) >= 0.38:
        return True
    return (
        (title_shared >= 1 and story_shared >= 7 and _cosine_sim(left_story, right_story) >= 0.30)
        or (story_shared >= 9 and _cosine_sim(left_story, right_story) >= 0.50)
    )


def _record_tokens(record: dict) -> tuple[set[str], set[str]]:
    right_title = set(record.get("tt", "").split(",")) - {""}
    for field in ("original_headline", "canonical_headline"):
        if record.get(field):
            right_title |= set(_tokenize(_sim_text({"title": record[field]})))

    right_story = set(record.get("st", "").split(",")) - {""}
    right_story |= right_title
    if record.get("canonical_summary"):
        right_story |= set(_tokenize(record["canonical_summary"]))
    return right_title, right_story


def compute_story_similarity(left_entry: dict, right_entry_or_record: dict) -> float:
    if _entry_urls(left_entry) & _entry_urls(right_entry_or_record):
        return 1.0

    left_title = set(_tokenize(_sim_text(left_entry)))
    left_story = _story_tokens(left_entry)

    if (
        "tt" in right_entry_or_record
        or "canonical_summary" in right_entry_or_record
        or "original_headline" in right_entry_or_record
    ):
        right_title, right_story = _record_tokens(right_entry_or_record)
    else:
        right_title = set(_tokenize(_sim_text(right_entry_or_record)))
        right_story = _story_tokens(right_entry_or_record)

    if _semantic_match(left_title, left_story, right_title, right_story):
        raw_cos = max(_cosine_sim(left_title, right_title), _cosine_sim(left_story, right_story))
        return max(0.86, min(1.0, raw_cos + 0.35))

    title_cos = _cosine_sim(left_title, right_title)
    story_cos = _cosine_sim(left_story, right_story)
    shared_story = len(left_story & right_story)

    if shared_story >= 4 and max(title_cos, story_cos) >= 0.32:
        return max(0.72, min(0.84, max(title_cos, story_cos) + 0.35))

    return max(title_cos, story_cos)


def _same_article_entries(left: dict, right: dict) -> bool:
    if _entry_urls(left) & _entry_urls(right):
        return True
    left_title = set(_tokenize(_sim_text(left)))
    left_story = _story_tokens(left)
    right_title = set(_tokenize(_sim_text(right)))
    right_story = _story_tokens(right)
    if _semantic_match(left_title, left_story, right_title, right_story):
        return True

    left_canon = build_canonical_story(left)
    right_canon = build_canonical_story(right)
    fp_left = set(_tokenize(left_canon["event_fingerprint"]))
    fp_right = set(_tokenize(right_canon["event_fingerprint"]))
    if len(fp_left & fp_right) >= 5 and _cosine_sim(fp_left, fp_right) >= 0.62:
        return True
    return False


# ─── STEP 3: 72-Hour Rolling Story Memory Persistence & ntfy Backfill ─────────

def _prune_seen(seen: dict, hours: int = SEEN_SCAN_HOURS) -> dict:
    cutoff = time.time() - hours * 3_600
    return {
        k: v
        for k, v in seen.items()
        if (v.get("ts", 0) if isinstance(v, dict) else 0) >= cutoff
    }


_FETCH_WORKER_SRC = (
    "import sys, requests; "
    "r = requests.get(sys.argv[1], timeout=(6, 10), "
    'headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}); '
    "r.raise_for_status(); "
    "sys.stdout.buffer.write(r.content)"
)


def _fetch_feed(url: str):
    proc = subprocess.Popen(
        [sys.executable, "-c", _FETCH_WORKER_SRC, url],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=FETCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        raise TimeoutError(f"feed timed out after {FETCH_TIMEOUT}s: {url}")
    if proc.returncode != 0:
        err_txt = err.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(f"feed download failed: {(err_txt or ['?'])[-1][:200]}")
    return feedparser.parse(out)


def _sync_seen_from_ntfy(seen: dict) -> dict:
    """Backfill 72-hour rolling memory from recent F1 ntfy topic history so no
    already-delivered story can be resent even if GitHub Actions cache misses."""
    if not F1_NTFY_TOPIC or F1_NTFY_TOPIC == "f1-dedup-test-topic":
        return seen
    poll_url = f"{NTFY_SERVER}/{F1_NTFY_TOPIC}/json?poll=1&since={SEEN_SCAN_HOURS}h"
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
            msg = item.get("message") or ""
            msg_lines = [ln.strip() for ln in msg.splitlines() if ln.strip()]
            headline = (item.get("title") or "").strip()
            if not headline or headline == "Formula 1 News":
                headline = msg_lines[0] if msg_lines else ""
            if not headline:
                continue

            summary_val = ""
            link_val = (item.get("click") or "").strip()
            for ln in msg_lines:
                if ln.startswith("Summary:"):
                    summary_val = ln[len("Summary:"):].strip()
                elif ln.startswith("Link:") and not link_val:
                    link_val = ln[len("Link:"):].strip()

            tk = title_key(headline)
            msg_ts = int(item.get("time") or time.time())
            synthetic = {"title": headline, "summary": summary_val, "link": link_val}
            if tk not in seen:
                rec = build_memory_record(synthetic, "ntfy-history", tk)
                rec["ts"] = msg_ts
                seen[tk] = rec
            else:
                existing = seen[tk]
                if isinstance(existing, dict):
                    rt, rs = _record_tokens(existing)
                    rt |= set(_tokenize(_sim_text(synthetic)))
                    rs |= _story_tokens(synthetic)
                    existing["tt"] = ",".join(sorted(rt))
                    existing["st"] = ",".join(sorted(rs)[:140])
                    if link_val:
                        canon_u = _canonical_url(link_val)
                        if canon_u:
                            urls = set(existing.get("urls", []))
                            urls.add(canon_u)
                            existing["urls"] = sorted(urls)
    except Exception as exc:
        print(f"  ⚠  F1 ntfy history sync skipped: {exc}", file=sys.stderr)
    return seen


def load_seen() -> dict:
    seen = {}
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
        def _ts(v):
            return v.get("ts", 0) if isinstance(v, dict) else int(v)
        keys = sorted(seen, key=_ts, reverse=True)[:5_000]
        seen = {k: seen[k] for k in keys}
    STATE_FILE.write_text(json.dumps(seen, indent=2))


def title_key(title: str) -> str:
    t = " ".join(_tokenize(_GNEWS_SUFFIX_RE.sub("", title or "")))
    return hashlib.sha256(t.encode()).hexdigest()[:16]


def extract_keywords(text: str, n: int = FINGERPRINT_SIZE) -> list[str]:
    freq = Counter(_tokenize(text))
    return [w for w, _ in freq.most_common(n)]


def fingerprint_matches(text: str, seen: dict) -> bool:
    kw = set(extract_keywords(text))
    if not kw:
        return False
    for val in seen.values():
        if isinstance(val, dict) and val.get("kw"):
            seen_kw = set(val["kw"].split(","))
            if seen_kw and len(kw & seen_kw) / len(kw | seen_kw) >= FINGERPRINT_JACCARD:
                return True
    return False


def seen_url_match(entry: dict, seen: dict) -> bool:
    urls = _entry_urls(entry)
    if not urls:
        return False
    for val in seen.values():
        if not isinstance(val, dict):
            continue
        stored = set(val.get("urls", []))
        if isinstance(val.get("url"), str) and val["url"]:
            stored.add(val["url"])
        if urls & stored:
            return True
    return False


def seen_story_match(entry: dict, seen: dict) -> bool:
    title_tokens = set(_tokenize(_sim_text(entry)))
    story_tokens = _story_tokens(entry)
    candidate_canon = None

    for val in seen.values():
        if not isinstance(val, dict):
            continue
        seen_title, seen_story = _record_tokens(val)
        if not seen_story:
            seen_story = seen_title
        if _semantic_match(title_tokens, story_tokens, seen_title, seen_story):
            return True

        if val.get("event_fingerprint") or val.get("embedding"):
            if candidate_canon is None:
                candidate_canon = build_canonical_story(entry)
            if val.get("event_fingerprint"):
                fp_cand = set(_tokenize(candidate_canon["event_fingerprint"]))
                fp_seen = set(_tokenize(val["event_fingerprint"]))
                if len(fp_cand & fp_seen) >= 5 and _cosine_sim(fp_cand, fp_seen) >= 0.62:
                    return True
            if val.get("embedding") and candidate_canon.get("embedding"):
                if vector_cosine_similarity(candidate_canon["embedding"], val["embedding"]) >= DUPLICATE_HIGH_THRESHOLD:
                    return True
    return False


def evaluate_entry_against_memory(entry: dict, seen: dict, source: str = "") -> tuple[str, str | None, float]:
    """Step 4, 5 & 6: Compare incoming F1 article against all stories in 72h memory."""
    tk = title_key(entry.get("title", ""))
    if tk in seen or seen_url_match(entry, seen):
        return "DUPLICATE", tk if tk in seen else None, 1.0

    best_key = None
    best_record = None
    best_sim = 0.0

    for key, val in seen.items():
        if not isinstance(val, dict):
            continue
        sim = compute_story_similarity(entry, val)
        if sim > best_sim:
            best_sim = sim
            best_key = key
            best_record = val

    if best_record is None:
        return "NEW STORY", None, 0.0

    if best_sim >= DUPLICATE_HIGH_THRESHOLD or seen_story_match(entry, {best_key: best_record}):
        if is_significant_update(entry, best_record):
            return "SIGNIFICANT UPDATE", best_key, best_sim
        return "DUPLICATE", best_key, max(best_sim, 0.85)

    if best_sim >= DUPLICATE_LOW_THRESHOLD:
        cand_canon = build_canonical_story(entry, source)
        fp_cand = set(_tokenize(cand_canon["event_fingerprint"]))
        fp_seen = set(_tokenize(best_record.get("event_fingerprint", "")))
        if (fp_seen and _cosine_sim(fp_cand, fp_seen) >= 0.50) or fingerprint_matches(entry_text(entry), {best_key: best_record}):
            if is_significant_update(entry, best_record):
                return "SIGNIFICANT UPDATE", best_key, best_sim
            return "DUPLICATE", best_key, best_sim

    return "NEW STORY", None, best_sim


def build_memory_record(
    entry: dict,
    source: str,
    story_id: str,
    story_type: str = "NEW STORY",
    canonical: dict | None = None,
) -> dict:
    if canonical is None:
        canonical = build_canonical_story(entry, source)
    urls = sorted(_entry_urls(entry))
    title_tokens = sorted(set(_tokenize(_sim_text(entry))))
    story_tokens = sorted(_story_tokens(entry))[:140]

    return {
        "story_id": story_id,
        "original_headline": (entry.get("title") or "").strip(),
        "canonical_headline": canonical["headline"],
        "canonical_summary": canonical["canonical_summary"],
        "entities": canonical["entities"],
        "event_fingerprint": canonical["event_fingerprint"],
        "embedding": canonical["embedding"],
        "story_type": story_type,
        "source": source,
        "ts": int(time.time()),
        "kw": ",".join(extract_keywords(entry_text(entry))),
        "tt": ",".join(title_tokens),
        "st": ",".join(story_tokens),
        "urls": urls,
        "url": urls[0] if urls else (entry.get("link") or ""),
    }


def entry_text(entry: dict) -> str:
    title = entry.get("title") or ""
    summary = _GNEWS_SUFFIX_RE.sub("", _strip_html(entry.get("summary") or "")).strip()
    return f"{title} {summary}"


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


def is_relevant_f1_news(entry: dict, dedicated_f1_feed: bool = True) -> bool:
    """Filter strictly for Formula 1 driver movements, contract extensions,
    team principal / senior leadership changes, engine/technical regulations,
    FIA decisions, and driver/team penalties."""
    title = _strip_html(entry.get("title") or "")
    summary = _strip_html(entry.get("summary") or "")
    combined = f"{title} {summary}"

    # Drop generic broadcast/fluff/clickbait/viral reactions
    if NOISE_FLUFF_RE.search(title):
        return False

    # Reject non-F1 motorsport series headlines (e.g. MotoGP / NASCAR / IndyCar)
    if NON_F1_SERIES_RE.search(title):
        return False

    # Non-dedicated feeds (like Google News) must clearly reference Formula 1 context
    if not dedicated_f1_feed and not (
        F1_CONTEXT_RE.search(title) or EXPLICIT_F1_RE.search(combined)
    ):
        return False

    # Match high-signal F1 topics in headline or explicit leadership movement in headline/summary
    return bool(F1_TOPIC_RE.search(title) or LEADERSHIP_MOVEMENT_RE.search(combined))


# ─── STEP 7: User Delivery Format ─────────────────────────────────────────────

def format_message(
    entry: dict,
    source: str,
    story_type: str = "NEW STORY",
    canonical: dict | None = None,
) -> str:
    """Format F1 alert cleanly (no Key Facts) with Headline, Summary, Source,
    Published timestamp, Story Type, and direct clickable Link."""
    if canonical is None:
        canonical = build_canonical_story(entry, source)

    headline = canonical.get("headline") or (entry.get("title") or "No title").strip()
    summary = entry.get("article_summary") or canonical.get("canonical_summary") or headline
    link = (entry.get("link") or "").strip()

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
        headline,
        "",
        f"Summary: {summary}",
        "",
        f"Source: {source}",
        "",
        f"Published: {ts}",
        "",
        f"Story Type: {story_type}",
        "",
        f"Link: {link}",
    ]
    return "\n".join(lines)


# ─── Collection + Batch Deduplication ─────────────────────────────────────────

def _collect_feed(feed_cfg: dict, seen: dict, now: datetime, run_started: float) -> list[dict]:
    name = feed_cfg["name"]
    url = feed_cfg["url"]
    dedicated = feed_cfg.get("dedicated", True)
    print(f"  ▸ Fetching {name} …", flush=True)
    try:
        parsed = _fetch_feed(url)
    except Exception as exc:
        print(f"    ⚠  Failed to fetch {name}: {exc}", file=sys.stderr)
        return []

    raw: list[dict] = []
    enriched = 0
    for entry in parsed.entries[:40]:
        if time.time() - run_started > RUN_DEADLINE:
            print("  ⚠  Run deadline reached — stopping F1 entry scan.", file=sys.stderr)
            break

        link = (entry.get("link") or "").strip()
        if not link or not link.startswith(("http://", "https://")):
            continue

        if not is_recent(entry, now):
            continue
        if not is_relevant_f1_news(entry, dedicated_f1_feed=dedicated):
            continue

        tk = title_key(entry.get("title", ""))
        if tk in seen:
            continue
        if seen_url_match(entry, seen):
            print(f"    ↯ DUPLICATE (URL match): {name} | {link}")
            continue

        candidate = dict(entry)
        if enriched < MAX_ARTICLE_ENRICH:
            page_text, page_summary = _fetch_article_page(link)
            candidate["article_text"] = page_text
            candidate["article_summary"] = page_summary
            enriched += 1

        classification, matched_key, sim_score = evaluate_entry_against_memory(
            candidate, seen, name
        )
        if classification == "DUPLICATE":
            print(
                f"    ↯ DUPLICATE ({int(sim_score * 100)}% sim): "
                f"source={name} url={link}"
            )
            continue

        final_id = matched_key if (classification == "SIGNIFICANT UPDATE" and matched_key) else tk
        canonical = build_canonical_story(candidate, name)
        title_tokens = set(_tokenize(_sim_text(candidate)))

        raw.append({
            "source": name,
            "entry": candidate,
            "id": final_id,
            "tokens": title_tokens,
            "story_type": classification,
            "canonical": canonical,
        })

    dedup: set[str] = set()
    unique = [a for a in raw if not (a["id"] in dedup or dedup.add(a["id"]))]
    return _semantic_dedup(unique)


def _semantic_dedup(articles: list[dict]) -> list[dict]:
    if len(articles) <= 1:
        return articles

    dropped: set[int] = set()
    for i in range(len(articles)):
        if i in dropped:
            continue
        for j in range(i + 1, len(articles)):
            if j in dropped:
                continue
            if not _same_article_entries(articles[i]["entry"], articles[j]["entry"]):
                continue
            pri_i = SOURCE_PRIORITY.get(articles[i]["source"], 99)
            pri_j = SOURCE_PRIORITY.get(articles[j]["source"], 99)
            if pri_i <= pri_j:
                dropped.add(j)
            else:
                dropped.add(i)
                break

    kept = [a for idx, a in enumerate(articles) if idx not in dropped]
    removed = len(articles) - len(kept)
    if removed:
        print(f"  ↯ F1 semantic dedup: removed {removed} near-duplicate(s)")
    return kept


# ─── Delivery & Main ──────────────────────────────────────────────────────────

def send_to_ntfy(message: str, title: str = "Formula 1 News", link: str = "") -> bool:
    if not link or not link.startswith(("http://", "https://")):
        return False
    url = f"{NTFY_SERVER}/{F1_NTFY_TOPIC}"
    safe_title = title.encode("ascii", "ignore").decode("ascii").strip() or "Formula 1 News"
    headers = {
        "Title": safe_title[:120],
        "Click": link,
        "Tags": "racing_car,checkered_flag,f1",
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
        print(f"  ⚠  F1 ntfy POST failed: {exc}", file=sys.stderr)
        return False


def main() -> None:
    now_pk = datetime.now(PKT).strftime("%b %d, %I:%M %p PKT")
    print(
        f"═══ Formula 1 News Fetcher  |  {now_pk}  |  topic={F1_NTFY_TOPIC}  "
        f"|  retention={SEEN_SCAN_HOURS}h  |  cap={MAX_PER_RUN} ═══\n"
    )

    now = datetime.now(timezone.utc)
    seen = load_seen()
    sent: list[dict] = []
    source_used: Counter = Counter()
    run_started = time.time()

    for feed_cfg in F1_RSS_FEEDS:
        if len(sent) >= MAX_PER_RUN:
            print("  ⚠  F1 per-run cap reached — stopping.", file=sys.stderr)
            break
        if time.time() - run_started > RUN_DEADLINE:
            print("  ⚠  F1 run deadline reached — stopping feed fetches.", file=sys.stderr)
            break

        cands = _collect_feed(feed_cfg, seen, now, run_started)
        if not cands:
            continue

        kept = []
        for c in cands:
            if any(_same_article_entries(c["entry"], prior["entry"]) for prior in sent):
                continue
            kept.append(c)

        if len(kept) < len(cands):
            print(f"  ↯ F1 semantic dedup vs earlier sent: dropped {len(cands) - len(kept)}")

        for art in kept:
            if len(sent) >= MAX_PER_RUN:
                break
            if source_used[art["source"]] >= 4:
                continue
            link = (art["entry"].get("link") or "").strip()
            if not link or not link.startswith(("http://", "https://")):
                continue

            story_type = art.get("story_type", "NEW STORY")
            canonical = art.get("canonical") or build_canonical_story(art["entry"], art["source"])
            body = format_message(
                art["entry"],
                art["source"],
                story_type=story_type,
                canonical=canonical,
            )
            ok = send_to_ntfy(
                body,
                title=canonical.get("headline", "Formula 1 News"),
                link=link,
            )
            if ok:
                sent.append(art)
                source_used[art["source"]] += 1
                seen[art["id"]] = build_memory_record(
                    art["entry"],
                    art["source"],
                    art["id"],
                    story_type=story_type,
                    canonical=canonical,
                )
                save_seen(seen)
            else:
                print(
                    f"  ⚠  Failed to send F1 alert: {art['entry'].get('title', '?')[:60]}",
                    file=sys.stderr,
                )

    if not sent:
        print("No new Formula 1 alerts — done.")
        return
    print(f"\n  ✔ Sent {len(sent)} F1 alert(s) to ntfy topic: {F1_NTFY_TOPIC}")
    print(f"  Queue: {dict(source_used)}")


if __name__ == "__main__":
    main()
