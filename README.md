# 🇵🇰 Half-Hourly Pakistan News via ntfy

Automatically collects **important national (Pakistan) and international news**
every **30 minutes** from Pakistani English-language news websites and global feeds,
runs a **7-Step Canonical Event Deduplication & Story Evolution Pipeline**, and
delivers one notification per real-world event via [ntfy.sh](https://ntfy.sh).

## 🔒 Privacy note

Your ntfy topic lives in a **GitHub Actions secret** (`NTFY_TOPIC`), never in
this repo. To create your own topic, pick any random name (e.g.
`NewsPakistan_` + 10 random chars).

## 📬 Subscribe

1. Install the **ntfy** app ([Android](https://play.google.com/store/apps/details?id=io.ntfy.app) / [iOS](https://apps.apple.com/app/ntfy/id1625396347)) or use the web dashboard at <https://ntfy.sh>.
2. Subscribe on your phone using the topic you created (the same one you set as
   the `NTFY_TOPIC` secret).

Or via CLI:

```bash
curl -s ntfy.sh/<YOUR_TOPIC_NAME>
```

## 🧠 7-Step Canonical Story Deduplication & Evolution Workflow

For every incoming article, `scripts/fetch_news.py` executes:

### Step 1: Fetch Full Content
- Opens the original article URL and extracts the complete editorial body (`<p>` paragraphs), not just the RSS title or snippet.
- Strips navigation elements, advertisements, related links, scripts, and boilerplate wrappers (including Google News aggregator wrappers).

### Step 2: Create Canonical Story Summary & Event Fingerprint
- Generates:
  - **Canonical Headline**
  - **100–150 Word Summary** synthesized from the extracted editorial content
  - **Key Entities**: People, Organizations, Countries/Locations, Products, and Events
  - **Key Facts**: What happened, Where it happened, When it happened, Why it matters, and 3 concise bullet points
  - **One-Sentence Event Fingerprint** describing the underlying real-world event
  - **128-D Semantic Embedding Vector** representation of the story

### Step 3: 72-Hour Rolling Story Memory Database
- Maintains a rolling memory (`seen_articles.json`) containing the Story ID, original headline, canonical summary, key entities, key facts, Event Fingerprint, semantic embedding, and timestamp.
- **Retention period**: Keeps records for **72 hours** (`SEEN_SCAN_HOURS = 72`) and automatically prunes entries older than 72 hours.

### Step 4 & Step 5: Multi-Dimensional Duplicate Detection & Thresholds
Compares each incoming article against all stories stored within the last 72 hours using semantic vector similarity, Event Fingerprint overlap, entity overlap, and fact similarity:
- **Semantic similarity $\ge 85\%$**: Marked as `DUPLICATE`, suppressed, and logged with source and URL only.
- **Semantic similarity $70\text{–}84\%$**: Compares key entities, facts, and Event Fingerprint; if the core event is identical, marked as `DUPLICATE` and suppressed.
- **Semantic similarity $< 70\%$**: Treated as a `NEW STORY`.

### Step 6: Story Evolution Handling (`SIGNIFICANT UPDATE`)
- Distinguishes between redundant duplicates and genuine story updates (e.g., *"Microsoft announces layoffs"* followed later by *"Microsoft confirms 9,000 layoffs and publishes restructuring details"*).
- When a newer article about a stored event introduces substantially new confirmed figures, outcomes, verdicts, or developments:
  - Replaces the stored summary and updates the 72-hour memory record
  - Delivers the updated alert labeled as `SIGNIFICANT UPDATE`

### Step 7: User Delivery Format
Only stories classified as `NEW STORY` or `SIGNIFICANT UPDATE` are delivered:

```text
Headline

Summary: [100-150 word summary]

Source: [source name]

Published: [timestamp]

Story Type: NEW STORY / SIGNIFICANT UPDATE

Link: [url]
```

## 🏎️ Formula 1 News Module (`scripts/fetch_f1_news.py`)

A dedicated Formula 1 news module runs in parallel under the **same GitHub Actions workflow and dispatch link** (`half-hourly-news.yml`) with its own isolated 72-hour rolling memory (`seen_f1_articles.json`) and delivers alerts directly to `f1-race-alerts-7q4m9x2k8v6p` (overridable via `F1_NTFY_TOPIC`).

- **Sources**: Autosport F1, Motorsport.com F1, The Race F1, BBC Sport F1, RaceFans, and Google News F1.
- **Tracked Topics**: Driver movements & lineups, contract extensions & multi-year deals, team principal & senior technical leadership changes, engine/power-unit & technical regulations, FIA decisions/stewards' verdicts/protests/disqualifications, and driver/team penalties.
- **Deduplication**: Full 7-step canonical deduplication (URL canonicalization, F1 phrase & synonym normalization, asymmetric headline/body containment, Event Fingerprints, 128-D embeddings, 72-hour rolling memory, ntfy topic history backfill, and `SIGNIFICANT UPDATE` detection when an investigation evolves into an official verdict/penalty).

## 📊 ACLED (@ACLEDINFO) Twitter Forwarder (`scripts/fetch_acled_twitter.py`)

Reads conflict data posts from Armed Conflict Location & Event Data Project (`@ACLEDINFO`) under the same half-hourly workflow (`half-hourly-news.yml`), maintains an isolated 72-hour rolling deduplication cache (`seen_acled_articles.json`) synced with ntfy topic history, and forwards new updates directly to `IncidentUpdatesWarX7B9N2V4C8Z1M5` (overridable via `ACLED_NTFY_TOPIC`).

## 📈 MCB / iSave MUFAP Daily NAV Watcher (`scripts/fetch_mufap_nav.py`)

Monitors daily NAV updates for funds configured in `tracked_funds.json` (defaulting to the 5 Alhamra / MCB iSave funds) under `half-hourly-news.yml` and sends notifications starting with an `X/<total> funds tracked updated` progress summary directly to `isave-funds-mcb-38keg3pdqgddr37ijhtt7jyn` (overridable via `MUFAP_NTFY_TOPIC`).

- **Schedule Guard (PKT, UTC+5)**: Runs checks **only after 6:00 PM PKT** on **Monday–Friday** (skips Saturday and Sunday), and stops further checks for the day once all tracked funds have published today's NAV.
- **Manage Tracked Funds**: Edit `tracked_funds.json` directly or use CLI flags `--list`, `--add "Fund Name"`, `--update <key> --name "New Name"`, or `--delete <key>` (or point `MUFAP_TRACKED_FUNDS_URL` to a hosted JSON list).

## 🚀 Quick start (local)

```bash
git clone https://github.com/<your-username>/<repo-name>.git
cd <repo-name>
pip install -r requirements.txt
NTFY_TOPIC=your_random_topic_name python scripts/fetch_news.py
F1_NTFY_TOPIC=f1-race-alerts-7q4m9x2k8v6p python scripts/fetch_f1_news.py
TELEGRAM_NTFY_TOPIC=IncidentUpdatesWarX7B9N2V4C8Z1M5 python scripts/fetch_telegram_war_noir.py
ACLED_NTFY_TOPIC=IncidentUpdatesWarX7B9N2V4C8Z1M5 python scripts/fetch_acled_twitter.py
MUFAP_NTFY_TOPIC=isave-funds-mcb-38keg3pdqgddr37ijhtt7jyn python scripts/fetch_mufap_nav.py
```
